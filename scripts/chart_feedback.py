"""Small, reusable reader snapshots for the prepared book charts."""

from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, DecimalException, ROUND_HALF_UP
from email.utils import parsedate_to_datetime
from html import unescape
import json
import random
import re
import time
from threading import BoundedSemaphore, Lock
from urllib.parse import quote_plus, urlsplit
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup


FANTLAB = "https://api.fantlab.ru"
LIVELIB = "https://www.livelib.ru"
GOODREADS = "https://www.goodreads.com"
SOURCES = ("ФантЛаб", "LiveLib", "Goodreads")
SPOILER = re.compile(r"\\*\[\s*(/?)\s*spoiler\s*(?:=[^\]\r\n]*)?\]", re.I)
SPOILER_START = re.compile(r"\\*\[\s*/?\s*spoiler\b", re.I)
SPOILER_LABEL = "[Спойлер скрыт]"
SPOILER_MARK = re.compile(r"spoiler|спойлер", re.I)
LL_INSTANCE = re.compile(r'"type"\s*:\s*"(art_works|art_editions)"\s*,\s*"instance"\s*:\s*(?=\{)')
LL_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,("(?:\\.|[^"\\])*")\]\)')
LL_PATH = re.compile(r"/(work|book)/(\d{1,12})(-[\w-]+)?", re.ASCII)
GR_PATH = re.compile(r"/book/show/\d{1,12}(?:[-.][^/?#]*)?", re.ASCII)
GR_BOOK_PATH = re.compile(r"(?:/en)?/book/show/(\d{1,12})(?:[-.][^/?#]*)?", re.ASCII)
MAX_GOODREADS_CANDIDATES = 6
RATING_TTL = 20 * 3600
REVIEWS_TTL = 7 * 24 * 3600


@dataclass
class Feedback:
    key: str
    path: str = ""
    rating: dict | None = None
    rating_checked: bool = False
    reviews: list | None = None


def goodreads_book_id(url):
    parts = urlsplit(url)
    if parts.netloc and (parts.scheme != "https" or parts.netloc != "www.goodreads.com"):
        return None
    match = GR_BOOK_PATH.fullmatch(parts.path)
    return int(match[1]) if match else None


_trace = ContextVar("feedback_trace", default=None)


def report(stage, status, **details):
    trace = _trace.get()
    if trace is not None:
        events, source = trace
        events.append({"source": source, "stage": stage, "status": status, **details})


REQUEST_TIMEOUT = 6
BOOK_REQUEST_BUDGET = 45
MAX_ATTEMPTS = 3
MAX_INLINE_WAIT = 2
RETRYABLE = {"TIMEOUT", "NETWORK_ERROR", *(f"HTTP_{code}" for code in (429, 500, 502, 503, 504))}

_deadline = ContextVar("feedback_request_deadline", default=None)
_source_limits = {domain: BoundedSemaphore(2) for domain in
                  ("fantlab.ru", "livelib.ru", "goodreads.com", "yandex.ru")}
_cooldowns = {}
_cooldown_lock = Lock()


@contextmanager
def book_request_budget(seconds=BOOK_REQUEST_BUDGET):
    token = _deadline.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _deadline.reset(token)


def retry_after(value):
    if not value:
        return None
    value = value.strip()
    try:
        if re.fullmatch(r"[0-9]{1,12}", value):
            return int(value)
        stamp = parsedate_to_datetime(value)
        return max(0, stamp.timestamp() - time.time()) if stamp.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None


def fetch(url, *, partial=False, expected_book=None, expected_livelib=None, limit=2 << 20):
    parts = urlsplit(url)
    host = parts.hostname or ""
    source = next((domain for domain in _source_limits if host == domain or host.endswith("." + domain)), host)
    slot = _source_limits.get(source)
    deadline = _deadline.get()
    if deadline is None:
        deadline = time.monotonic() + REQUEST_TIMEOUT * MAX_ATTEMPTS
    not_before = 0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        while True:
            now = time.monotonic()
            with _cooldown_lock:
                wait = max(not_before, _cooldowns.get(source, 0)) - now
            if now >= deadline:
                report("transport", "BOOK_BUDGET_EXHAUSTED", host=host, path=parts.path)
                return ""
            if wait > MAX_INLINE_WAIT or now + wait >= deadline:
                report("transport", "RETRY_DEFERRED", host=host, path=parts.path, retry_in=round(wait, 3))
                return ""
            if wait > 0:
                time.sleep(wait)
                continue
            if slot is not None and not slot.acquire(timeout=deadline - now):
                report("transport", "BOOK_BUDGET_EXHAUSTED", host=host, path=parts.path)
                return ""
            with _cooldown_lock:
                cooling_down = _cooldowns.get(source, 0) > time.monotonic()
            if not cooling_down:
                break
            if slot is not None:
                slot.release()

        try:
            body, status, after = fetch_once(url, partial, expected_book, expected_livelib, limit, deadline, attempt)
            wait = max(after or 0, random.uniform(0.2, 0.4) * 2 ** (attempt - 1))
            if status == "HTTP_429" or (status in RETRYABLE and after is not None):
                with _cooldown_lock:
                    _cooldowns[source] = max(_cooldowns.get(source, 0), time.monotonic() + wait)
        finally:
            if slot is not None:
                slot.release()
        if body or status not in RETRYABLE:
            return body
        not_before = time.monotonic() + wait
    return ""


def fetch_once(url, partial, expected_book, expected_livelib, limit, deadline, attempt):
    started = time.monotonic()
    deadline = min(deadline, started + REQUEST_TIMEOUT)
    size, http_status = 0, None
    status = "OK"
    after = None
    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; PocketLib)",
                                       "Accept": "*/*"})
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            status = "BOOK_BUDGET_EXHAUSTED"
            return "", status, after
        with urlopen(request, timeout=min(REQUEST_TIMEOUT, remaining)) as response:
            http_status = response.status
            if expected_book is not None and goodreads_book_id(response.geturl()) != expected_book:
                status = "REDIRECT_ID_MISMATCH"
                return "", status, after
            if expected_livelib is not None:
                landing = urlsplit(response.geturl())
                path = LL_PATH.fullmatch(re.sub(r"/reviews(?=-|/|$)", "", landing.path, count=1).rstrip("/"))
                if landing.scheme != "https" or landing.hostname not in {"beta.livelib.ru", "www.livelib.ru", "livelib.ru"} or not path or path.group(1, 2) != expected_livelib:
                    status = "REDIRECT_ID_MISMATCH"
                    return "", status, after
            data = bytearray()
            maximum = limit if partial else limit + 1
            while len(data) < maximum:
                if time.monotonic() >= deadline:
                    status = "TIMEOUT"
                    return "", status, after
                chunk = response.read1(min(64 << 10, maximum - len(data)))
                if not chunk:
                    if getattr(response, "length", None):
                        status = "TRUNCATED"
                        return "", status, after
                    break
                data.extend(chunk)
                size = len(data)
            if time.monotonic() >= deadline:
                status = "TIMEOUT"
                return "", status, after
            if size > limit or partial and size == limit:
                status = "TRUNCATED"
                if not partial:
                    return "", status, after
                # A complete review may already be present in the prefix.
            return data.decode("utf-8", errors="replace"), status, after
    except HTTPError as error:
        http_status, status = error.code, f"HTTP_{error.code}"
        after = retry_after(error.headers.get("Retry-After")) if error.headers is not None else None
        error.close()
    except IncompleteRead:
        status = "TRUNCATED"
    except TimeoutError:
        status = "TIMEOUT"
    except URLError as error:
        status = "TIMEOUT" if isinstance(error.reason, TimeoutError) else "NETWORK_ERROR"
    except OSError:
        status = "NETWORK_ERROR"
    finally:
        report("transport", status, host=urlsplit(url).hostname, path=urlsplit(url).path,
               http_status=http_status, bytes=size, attempt=attempt, retry_after=after, elapsed_ms=round((time.monotonic()-started)*1000))
    return "", status, after


def fetch_json(url):
    body = fetch(url)
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        report("parse", "INVALID_JSON", path=urlsplit(url).path)
        return None


def title_key(value):
    return " ".join(re.findall(r"[^\W_]+", (value or "").casefold().replace("ё", "е")))


def author_key(value):
    return tuple(sorted(title_key(value).split()))


def names_for(book):
    names = book.get("authors") or [book.get("author", "")]
    return {author_key(", ".join(names))} - {()}


def title_variants(book):
    return list(dict.fromkeys(s for s in [book.get("title"), book.get("original_title")] if s))


def author_matches(candidate, expected, *, russian_variants=False):
    if candidate in expected:
        return True
    if not russian_variants or len(candidate) != 2 or not all(
            re.fullmatch(r"[а-я]{3,}", token) for token in candidate):
        return False

    # Transliterated names may use е/э after a soft sign or before a soft L following I.
    # Require the other name component to match exactly.
    def variant(token):
        return re.sub(r"(?<=ь)э|(?<=и)э(?=ль)", "е", token)
    normalized = sorted(map(variant, candidate))
    return any(len(name) == 2 and set(candidate).intersection(name) and
               sorted(map(variant, name)) == normalized for name in expected)


def split_title_aliases(value):
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, str)]
    return re.split(r"\s*;\s*", value) if isinstance(value, str) else []


def fantlab_titles(work):
    return [name for name in (*split_title_aliases(work.get("work_name_alts")),
                              work.get("work_name"), work.get("work_name_orig"),
                              *split_title_aliases(work.get("work_name_alt"))) if name]


def fantlab_identity(titles, authors):
    wanted = {title_key(title) for title in titles}
    ids = set()
    complete = True
    for query in titles:
        hits = fetch_json(f"{FANTLAB}/search-works?q={quote_plus(query)}&onlymatches=1")
        if not isinstance(hits, list):
            complete = False
            continue
        for hit in hits:
            if not isinstance(hit, dict) or hit.get("name_eng") in {"cycle", "review", "article"}:
                continue
            hit_titles = [hit.get("name"), hit.get("rusname"), *split_title_aliases(hit.get("altname"))]
            if not wanted.intersection(title_key(name) for name in hit_titles):
                continue
            if not any(author_matches(author_key(hit.get(k)), authors, russian_variants=True)
                       for k in ("all_autor_name", "all_autor_rusname")):
                report("identity", "AUTHOR_MISMATCH", candidate_id=hit.get("doc"))
                continue
            identifier = hit.get("doc")
            if type(identifier) is int and identifier > 0:
                ids.add(identifier)
        if len(ids) > 6:
            report("identity", "CANDIDATE_LIMIT", candidates=len(ids))
            return None
    if not ids:
        report("discovery", "NO_CANDIDATES" if complete else "INCOMPLETE_DISCOVERY")
        return None
    matches = {}
    for work_id in sorted(ids):
        work = fetch_json(f"{FANTLAB}/work/{work_id}/extended")
        if not isinstance(work, dict) or work.get("work_id") != work_id:
            complete = False
            report("identity", "UNRESOLVED_CANDIDATE", candidate_id=work_id)
            continue
        form = title_key(work.get("work_type"))
        if ("цикл" in form or form in {"cycle", "серия", "роман эпопея", "статья", "рецензия"} or
                work.get("work_type_name") in {"cycle", "review", "article"}):
            continue
        if not wanted.intersection(title_key(name) for name in fantlab_titles(work)):
            report("identity", "TITLE_MISMATCH", candidate_id=work_id)
            continue
        if not any(author_matches(name, authors, russian_variants=True) for name in work_author_keys(work)):
            report("identity", "AUTHOR_MISMATCH", candidate_id=work_id)
            continue
        matches[work_id] = work
    if len(matches) != 1 or not complete:
        report("identity", "MULTIPLE_WORKS" if len(matches) > 1 else
               "INCOMPLETE_DISCOVERY" if not complete else "NO_VERIFIED_CANDIDATE",
               candidate_ids=sorted(ids))
        return None
    identifier, work = next(iter(matches.items()))
    report("identity", "VERIFIED", work_id=identifier)
    return work


def work_author_names(work):
    authors = [a for a in work.get("authors", []) if a.get("type") == "autor"]
    names = [", ".join(a[field] for a in authors) for field in ("name", "name_orig")
             if authors and all(a.get(field) for a in authors)]
    if len(authors) == 1 and isinstance(authors[0].get("id"), int):
        marker = re.compile(rf'\[autor={authors[0]["id"]}\]([^\[]+)\[/autor\]', re.I)
        for block in (work.get("editions_blocks") or {}).values():
            for edition in block.get("list") or []:
                names.extend(marker.findall(edition.get("autors") or ""))
    return list(dict.fromkeys(n.strip() for n in names if n.strip()))


def work_author_keys(work):
    return {author_key(n) for n in work_author_names(work)} - {()}


def rating_label(name, stars):
    label = f"{Decimal(stars).scaleb(-2):.2f}".rstrip("0").rstrip(".").replace(".", ",")
    return f"{label} {name}"


def rating(name, score, count, path="", *, scale=5):
    try:
        score, count = Decimal(str(score)), Decimal(str(count))
        if not (score.is_finite() and 0 < score <= scale and count.is_finite() and
                0 < count == count.to_integral_value()):
            return None
        stars = int((score * (500 // scale)).to_integral_value(rounding=ROUND_HALF_UP))
    except (DecimalException, TypeError, ValueError, OverflowError):
        return None
    return {"label": rating_label(name, stars), "vote_count": int(count), "stars": stars, "source_url": path}


def redact_bbcode(text):
    text = unescape(text)
    tags = list(SPOILER.finditer(text))
    if not tags and not SPOILER_START.search(text):
        return text, False
    if len(tags) != len(SPOILER_START.findall(text)):
        return SPOILER_LABEL, True
    depth, end = 0, 0
    visible = []
    for tag in tags:
        if depth == 0:
            visible.append(text[end:tag.start()])
        if tag[1]:
            if depth == 0:
                return SPOILER_LABEL, True
            depth -= 1
        else:
            if depth == 0:
                visible.append(" " + SPOILER_LABEL + " ")
            depth += 1
        end = tag.end()
    if depth == 0:
        visible.append(text[end:])
    return "".join(visible), True


def review(source, language, text, *, author="", spoiler=False):
    def short(value):
        value = " ".join(value.split())
        words = re.findall(r"\[Спойлер скрыт\]|\S+", value)
        cut = " ".join(words[:22])[:320].rstrip()
        marker = cut.rfind("[")
        if marker >= 0 and cut[marker:] != SPOILER_LABEL and SPOILER_LABEL.startswith(cut[marker:]):
            cut = cut[:marker].rstrip()
        return cut + ("…" if len(cut) < len(value) else "")
    visible, marked = redact_bbcode(text)
    if spoiler:
        visible = SPOILER_LABEL
    spoiler = spoiler or marked
    if not spoiler and len(visible.strip()) < 15:
        return None
    preview = short(visible)
    row = {"source": source, "language": language, "author": author[:90], "text": preview,
           "spoiler": spoiler, "safe_text": preview if spoiler else "", "prepared": True}
    if spoiler:
        row["spoiler_redacted"] = True
    return row


def cached_review(row):
    # Previous versions kept the complete text in the public entry. Only reuse
    # a marked preview if this collector already published the redacted text.
    source, language = row["source"], row.get("language", "")
    author = row.get("author") or ""
    text = row.get("text") or ""
    if row.get("spoiler"):
        if row.get("spoiler_redacted") is True and text and text == row.get("safe_text"):
            return row
        return review(source, language, "", author=author, spoiler=True)
    if redact_bbcode(text)[1]:
        return review(source, language, text, author=author)
    return row


def fantlab_feedback(work, *, want_rating=True, want_reviews=True):
    result = Feedback(f'work:{work["work_id"]}')
    if want_rating:
        current = work.get("rating") or {}
        if isinstance(current, dict):
            result.rating = rating("ФантЛаб", current.get("rating"), current.get("voters"), scale=10)
            result.rating_checked = result.rating is not None or current.get("voters") == 0
    if not want_reviews:
        return result
    data = fetch_json(f'{FANTLAB}/work/{work["work_id"]}/responses?sort=rating')
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return result
    rows = []
    for row in items:
        if not isinstance(row, dict) or row.get("work_id") != work["work_id"]:
            continue
        raw, author = row.get("response_text"), row.get("user_name") or ""
        if not isinstance(raw, str) or not isinstance(author, str):
            continue
        html = BeautifulSoup(unescape(raw), "html.parser")
        marked_html = any(spoiler_marker(node) for node in html.find_all(True))
        item = review("ФантЛаб", "ru", html.get_text(" ", strip=True), author=author, spoiler=marked_html)
        if item:
            rows.append(item)
        if len(rows) == 2:
            break
    if rows or not items:
        result.reviews = rows
    return result


def spoiler_marker(node):
    if not getattr(node, "name", None):
        return False
    if node.name == "spoiler":
        return True
    for key, value in (node.attrs or {}).items():
        value = " ".join(value) if isinstance(value, list) else str(value)
        if key.startswith("data-") and SPOILER_MARK.search(key) and value.casefold() not in {"false", "0", "no"}:
            return True
        if (key == "class" or key == "title" or key.startswith(("aria-", "data-"))) and SPOILER_MARK.search(value):
            return True
    return (node.name in {"button", "summary"} or node.get("role") == "button") and bool(
        SPOILER_MARK.search(node.get_text(" ", strip=True)))


def html_review_has_spoiler(node):
    if spoiler_marker(node) or node.has_attr("hidden") or node.get("aria-hidden") == "true":
        return True
    if any(spoiler_marker(child) for child in node.find_all(True)):
        return True
    for level, ancestor in enumerate(node.parents):
        if ancestor.name in {"html", "body", "[document]"}:
            break
        if spoiler_marker(ancestor) or ancestor.has_attr("hidden") or ancestor.get("aria-hidden") == "true":
            return True
        if level < 3 and adjacent_spoiler_control(ancestor):
            return True
    return adjacent_spoiler_control(node)


def adjacent_spoiler_control(node):
    return any(spoiler_marker(sibling) or any(spoiler_marker(control) for control in sibling.select("button, summary, [role=button]"))
               for sibling in (node.find_previous_sibling(), node.find_next_sibling()) if sibling is not None)


def html_reviews(body, source):
    soup = body if isinstance(body, BeautifulSoup) else BeautifulSoup(body, "html.parser")
    rows, english = [], []
    for node in soup.find_all(["div", "section"]):
        if node.attrs is None:
            continue
        classes = node.get("class", [])
        if source == "LiveLib":
            if not any(c.endswith("_ReviewTextContent") for c in classes) and node.get("itemprop") != "reviewBody":
                continue
            language = "ru"
        elif "ReviewText__content" in classes:
            language = "en"
        else:
            continue
        spoiler = html_review_has_spoiler(node)
        for hidden in node.select('button, script, style, [hidden], [aria-hidden="true"]'):
            if hidden.attrs is None:
                continue
            hidden.decompose()
        text = node.get_text(" ", strip=True)
        letters = [c for c in text if c.isalpha()]
        russian = sum("а" <= c.lower() <= "я" or c in "Ёё" for c in letters)
        if not spoiler:
            latin = sum("a" <= c.lower() <= "z" for c in letters)
            if source == "Goodreads" and russian and russian * 2 >= len(letters):
                language = "ru"
            elif not letters or (russian * 2 >= len(letters)) != (language == "ru") or (
                    source == "Goodreads" and latin * 2 < len(letters)):
                continue
        item = review(source, language, text, spoiler=spoiler)
        preferred = rows if source != "Goodreads" or language == "ru" else english
        if item and len(preferred) < 2 and all(r["text"] != item["text"] for r in preferred):
            preferred.append(item)
        if len(rows) == 2:
            break
    return (rows + english)[:2]


def isbns(value):
    if isinstance(value, list):
        return {n for entry in value for n in isbns(entry)}
    numbers = set()
    if isinstance(value, str):
        for raw in re.split(r"[,;|]", value):
            digits = re.sub(r"[-\s]", "", raw)
            if re.fullmatch(r"97[89][0-9]{10}", digits) and sum(
                    int(digit) * (1 if index % 2 == 0 else 3)
                    for index, digit in enumerate(digits)) % 10 == 0:
                numbers.add(digits)
    return numbers


def livelib_edition_isbns(path, title):
    body = fetch("https://beta.livelib.ru" + path[0], expected_livelib=path.group(1, 2))
    if not body:
        return None
    page = BeautifulSoup(body, "html.parser")
    heading = page.find("h1")
    if not heading or title_key(heading.get_text(" ", strip=True)) != title:
        return None
    numbers = set()
    for label in page.select('p[class*="_DetailedInfoRowValue"]'):
        if not re.fullmatch(r"ISBN(?:-13)?\s*:?\s*", label.get_text(" ", strip=True), re.I):
            continue
        value = label.find_next_sibling("p")
        if value:
            numbers.update(isbns(value.get_text(" ", strip=True)))
    return numbers


def livelib_has_no_reviews(path, titles):
    body = fetch("https://beta.livelib.ru" + path[0], expected_livelib=path.group(1, 2))
    if not body:
        return False
    chunks = LL_CHUNK.findall(body)
    if not chunks:
        return False
    state = "".join(json.loads(chunk) for chunk in chunks)
    decoder = json.JSONDecoder()
    counts = set()
    for match in re.finditer(r'"payload"\s*:\s*\{\s*"data"\s*:\s*(?=\{)', state):
        try:
            row, _ = decoder.raw_decode(state, match.end())
        except ValueError:
            continue
        if row.get("id") != int(path[2]) or title_key(row.get("title")) not in titles:
            continue
        stats = row.get("stats")
        count = stats.get("reviews_count") if isinstance(stats, dict) else None
        if type(count) is int and count >= 0:
            counts.add(count)
    return counts == {0}


def livelib_feedback(titles, authors, *, want_rating=True, want_reviews=True, saved=None, trusted_isbns=(), verified_edition_title=""):
    wanted = {title_key(title) for title in titles}
    matches = {}
    isbn_candidates = {}
    decoder = json.JSONDecoder()
    complete = True
    def queries():
        yield from ((title, False) for title in titles)
        if len(trusted_isbns) == 1 and not matches and not isbn_candidates:
            yield next(iter(trusted_isbns)), True

    for query, by_isbn in queries():
        body = fetch(f"{LIVELIB}/search?q={quote_plus(query)}")
        if not body:
            complete = False
            continue
        chunks = LL_CHUNK.findall(body)
        if chunks:
            body = "".join(json.loads(chunk) for chunk in chunks)
        rows = list(LL_INSTANCE.finditer(body))
        if not rows:
            report("discovery", "NO_CANDIDATES")
        if len(rows) > 40:
            report("discovery", "CANDIDATE_LIMIT", candidates=len(rows))
        for match in rows[:40]:
            try:
                row, _ = decoder.raw_decode(body, match.end())
            except ValueError:
                complete = False
                report("parse", "SCHEMA_CHANGED")
                continue
            if title_key(row.get("title")) not in wanted:
                continue
            path = LL_PATH.fullmatch(row.get("url") or "")
            if not path or (match[1] == "art_works") != (path[1] == "work"):
                continue
            names = author_key(" ".join(a.get("full_name") or "" for a in row.get("authors") or []))
            if by_isbn and path[1] != "book":
                continue
            key = path.group(1, 2)
            art_id = row.get("art_id")
            if type(art_id) is not int or art_id <= 0:
                art_id = None
            record = (path, row.get("stats"), False, art_id)
            if path[1] == "book" and len(trusted_isbns) == 1 and (
                    not names or names in authors or title_key(row["title"]) == verified_edition_title):
                numbers = isbns(row.get("isbn")) | isbns(row.get("isbns"))
                if numbers == set(trusted_isbns) and (not names or names in authors):
                    record = (path, row.get("stats"), True, art_id)
                elif not numbers or numbers == set(trusted_isbns):
                    isbn_candidates[key] = (record, title_key(row["title"]))
            if (by_isbn or names not in authors) and not record[2]:
                report("identity", "ISBN_UNVERIFIED" if by_isbn else
                       "AUTHOR_MISMATCH" if names else "MISSING_AUTHORS", candidate_id=path[2])
                continue
            matches[key] = record

    if isbn_candidates and len(isbn_candidates) <= 3:
        edition_matches = {}
        for key, (record, title) in isbn_candidates.items():
            path, stats, _, art_id = record
            numbers = livelib_edition_isbns(path, title)
            if numbers is None:
                break
            if numbers == set(trusted_isbns):
                edition_matches[key] = (path, stats, True, art_id)
        else:
            matches.update(edition_matches)

    saved_key = (saved or {}).get("key")
    chosen = [m for key, m in matches.items() if ":".join(key) == saved_key]
    if not chosen:
        chosen = [m for m in matches.values() if m[2]]
    if not chosen and complete:
        chosen = list(matches.values())
        works = [match for match in chosen if match[0][1] == "work"]
        if len(chosen) > 1 and len(works) == 1 and works[0][3] and all(
                match[3] == works[0][3] for match in chosen):
            chosen = works
            report("identity", "SHARED_ART_ID", art_id=works[0][3])
    if len(chosen) != 1:
        report("identity", "MULTIPLE_WORKS" if len(chosen) > 1 else
               "INCOMPLETE_DISCOVERY" if not complete else "NO_VERIFIED_CANDIDATE",
               candidate_ids=[":".join(key) for key in matches])
        return None
    path, stats, verified_isbn, _ = chosen[0]
    if verified_isbn:
        report("identity", "VERIFIED_ISBN", candidate_id=path[2])
    if saved_key and saved_key != f"{path[1]}:{path[2]}":
        report("identity", "SAVED_ID_MISMATCH", candidate_id=path[2])
        return None
    report("identity", "VERIFIED", entity=path[1], candidate_id=path[2])
    result = Feedback(f"{path[1]}:{path[2]}", path[0])
    if want_rating and isinstance(stats, dict):
        result.rating = rating("LiveLib", stats.get("rating"), stats.get("marks_count"), path[0], scale=10)
        result.rating_checked = result.rating is not None or stats.get("marks_count") == 0
    if want_reviews:
        url = f"https://beta.livelib.ru/{path[1]}/{path[2]}/reviews{path[3] or ''}"
        body = fetch(url, partial=True, expected_livelib=path.group(1, 2))
        if body:
            result.reviews = html_reviews(body, "LiveLib") or None
        elif livelib_has_no_reviews(path, wanted):
            result.reviews = []
    return result


def goodreads_page(path, titles, authors):
    book_id = goodreads_book_id(path)
    if not book_id or not GR_PATH.fullmatch(path):
        return None
    body = fetch(GOODREADS + "/en" + path, expected_book=book_id)
    soup = BeautifulSoup(body, "html.parser")
    canonical = soup.find("link", rel="canonical")
    script = soup.find("script", id="__NEXT_DATA__")
    canonical_id = goodreads_book_id(canonical.get("href") or "") if canonical else None
    if not canonical_id or not script or not script.string:
        if body:
            report("parse", "SCHEMA_CHANGED", candidate_id=book_id)
        return None
    try:
        state = json.loads(script.string)["props"]["pageProps"]["apolloState"]

        def resolve(ref):
            return state[ref["__ref"]]

        root = state["ROOT_QUERY"]
        book = resolve(root[f'getBookByLegacyId({{"legacyId":"{book_id}"}})'])
        work = resolve(book["work"])
        edges = [book["primaryContributorEdge"], *book.get("secondaryContributorEdges", [])]
        names = [resolve(edge["node"])["name"] for edge in edges if edge["role"] == "Author"]
        author_matches = author_key(", ".join(names)) in authors or (
            bool(names) and all(author_key(name) in authors for name in names)
        )
        if title_key(book.get("title")) not in titles:
            report("identity", "TITLE_MISMATCH", candidate_id=book_id)
            return None
        if not author_matches:
            report("identity", "AUTHOR_MISMATCH", candidate_id=book_id)
            return None
        if (book.get("__typename") != "Book" or book.get("legacyId") != book_id or
                work.get("__typename") != "Work" or type(work.get("legacyId")) is not int or work["legacyId"] <= 0):
            return None
        if canonical_id != book_id:
            best_book = resolve(work["bestBook"])
            if best_book.get("__typename") != "Book" or best_book.get("legacyId") != canonical_id:
                return None
        return work["legacyId"], work.get("stats") or {}, root.get("getReviews"), soup
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def goodreads_feedback(titles, authors, *, want_rating=True, want_reviews=True, saved=None):
    wanted = {title_key(title) for title in titles}
    saved_key = (saved or {}).get("key") or ""
    path = (saved or {}).get("path") if saved_key.startswith("work:") else None
    page = goodreads_page(path, wanted, authors) if path else None
    if page is not None and f"work:{page[0]}" != saved_key:
        report("identity", "SAVED_ID_MISMATCH", candidate_id=goodreads_book_id(path))
        return None
    if page is None:
        candidates = {}
        for title in titles:
            data = fetch_json(f"{GOODREADS}/book/auto_complete?format=json&q={quote_plus(title)}")
            if not isinstance(data, list):
                report("discovery", "INCOMPLETE_DISCOVERY")
                return None
            for row in data:
                if not isinstance(row, dict) or title_key(row.get("bookTitleBare")) not in wanted:
                    continue
                if author_key((row.get("author") or {}).get("name")) not in authors:
                    report("identity", "AUTHOR_MISMATCH", candidate_id=goodreads_book_id(row.get("bookUrl") or ""))
                    continue
                url = row.get("bookUrl") or ""
                book_id = goodreads_book_id(url)
                if book_id:
                    candidates.setdefault(book_id, re.sub(r"^/en/", "/", urlsplit(url).path))
        if not candidates or len(candidates) > MAX_GOODREADS_CANDIDATES:
            report("discovery", "CANDIDATE_LIMIT" if candidates else "NO_CANDIDATES", candidates=len(candidates))
            return None
        matches = {}
        for path in candidates.values():
            page = goodreads_page(path, wanted, authors)
            if page is None:
                report("identity", "UNRESOLVED_CANDIDATE", candidate_id=goodreads_book_id(path))
                if saved_key.startswith("work:"):
                    continue
                return None
            if saved_key.startswith("work:") and f"work:{page[0]}" != saved_key:
                continue
            matches.setdefault(page[0], (path, page))
            if len(matches) > 1:
                report("identity", "MULTIPLE_WORKS", candidate_ids=sorted(matches))
                return None
        if not matches:
            return None
        path, page = next(iter(matches.values()))
    work_id, stats, review_connection, soup = page
    report("identity", "VERIFIED", work_id=work_id, book_id=goodreads_book_id(path))
    result = Feedback(f"work:{work_id}", path)
    if want_rating:
        result.rating = rating("Goodreads", stats.get("averageRating"), stats.get("ratingsCount"), path)
        result.rating_checked = result.rating is not None or stats.get("ratingsCount") == 0
        if result.rating:
            result.rating.update(source_work_id=work_id, source_book_id=goodreads_book_id(path), scope="work")
    if want_reviews:
        if stats.get("textReviewsCount") == 0:
            result.reviews = []
        elif isinstance(review_connection, dict) and review_connection.get("edges"):
            result.reviews = html_reviews(soup, "Goodreads") or None
    return result


def fantlab_exact_edition_isbns(work, book):
    if not work or book.get("edition_relation") == "contents":
        return set()
    title = title_key(book.get("title"))
    if not title or title != title_key(work.get("work_name")):
        return set()
    return {isbn for block in (work.get("editions_blocks") or {}).values()
            for edition in block.get("list") or []
            if edition.get("lang_code") == "ru" and title_key(edition.get("name")) == title
            for isbn in isbns(edition.get("isbn"))}


def known_metadata(work, book):
    year = work.get("work_year")
    result = {"fantlab_work_id": work["work_id"], "work_authors": work_author_names(work)[:24]}
    if (work.get("work_preparing") or 0) > 0 or work.get("work_published") == 0:
        return result

    def genre_labels(nodes):
        for node in nodes:
            label = (node.get("label") or "").strip()
            if label:
                yield label
            yield from genre_labels(node.get("genre") or [])

    groups = (work.get("classificatory") or {}).get("genre_group") or []
    labels = (label for group in groups if group.get("genre_group_id") == 1
              for label in genre_labels(group.get("genre") or []))
    result["genres"] = " · ".join(dict.fromkeys(labels))
    synopsis = BeautifulSoup(unescape(work.get("work_description") or ""), "html.parser").get_text(" ", strip=True)
    if synopsis:
        result["description"] = synopsis if len(synopsis) <= 2300 else synopsis[:2299].rstrip() + "…"
    if isinstance(year, int) and 1000 <= year <= date.today().year:
        result["first_publication_year"] = str(year)
    edition_numbers = {re.sub(r"[^0-9X]", "", n.upper()) for n in book.get("russian_isbns") or [] if isinstance(n, str)}
    edition_years, edition_ids = set(), set()
    titles = {title_key(t) for t in (*title_variants(book), work.get("work_name"), work.get("work_name_orig")) if t}
    if edition_numbers:
        for block in (work.get("editions_blocks") or {}).values():
            for edition in block.get("list") or []:
                numbers = {re.sub(r"[^0-9X]", "", s.upper()) for s in re.split(r"[,;|]", edition.get("isbn") or "")}
                edition_year = edition.get("year")
                if not numbers & edition_numbers or edition.get("lang_code") not in (None, "", "ru", "rus"):
                    continue
                if isinstance(edition_year, int) and 1000 <= edition_year <= date.today().year:
                    edition_years.add(edition_year)
                edition_id = edition.get("edition_id")
                if isinstance(edition_id, int) and edition_id > 0 and (not edition.get("name") or title_key(edition["name"]) in titles):
                    edition_ids.add((edition_id, tuple(sorted(numbers & edition_numbers))))
    if len(edition_years) == 1:
        result["edition_year"] = str(next(iter(edition_years)))
    ids = {identifier for identifier, _ in edition_ids}
    if len(ids) == 1 and book.get("edition_relation") != "contents":
        identifier = ids.pop()
        result["russian_edition"] = {"id": identifier, "source": "ФантЛаб",
                                     "url": f"https://fantlab.ru/edition{identifier}",
                                     "isbns": sorted({isbn for _, numbers in edition_ids for isbn in numbers})}
    return result


def identity(book):
    if book.get("id"):
        return "id", book["id"]
    if book.get("url"):
        return "url", book["url"]
    return tuple(title_key(t) for t in title_variants(book)), frozenset(names_for(book))


def enrich_charts(books, previous=(), *, chart=""):
    def newest_check(book):
        saved = book.get("feedback") or {}
        return max((t for v in (saved.get("source_checks") or {}).values()
                    for t in (v.get("rating_at", 0), v.get("reviews_at", 0),
                              v.get("reviews_attempt_at", 0))), default=0)

    books, previous = list(books), list(previous)
    occurrences = Counter(identity(book) for book in books)
    prior_occurrences = Counter(identity(book) for book in previous)
    previous = {identity(b): b for b in sorted(previous, key=newest_check)
                if isinstance(identity(b)[0], str) or prior_occurrences[identity(b)] == 1}
    now = int(time.time())

    def build(book):
        events = [] if chart else None
        key = identity(book)
        earlier = previous.get(key, {}) if occurrences[key] == 1 else {}
        saved = earlier.get("feedback") or {}
        if saved and (title_key(book.get("title")) != title_key(earlier.get("title")) or
                      names_for(book) != names_for(earlier)):
            saved = {}
            if events is not None:
                events.append({"source": "", "stage": "cache", "status": "IDENTITY_CHANGED"})
        ratings = {}
        for row in saved.get("ratings", []):
            name = (row.get("label") or "").partition(" ")[2]
            stars = row.get("stars")
            if name in SOURCES and type(stars) is int and 0 <= stars <= 500:
                ratings[name] = dict(row, label=rating_label(name, stars))
        reviews = {source: [] for source in SOURCES}
        for row in saved.get("reviews", []):
            source = row.get("source")
            if source in reviews and (preview := cached_review(row)):
                reviews[source].append(preview)
        checks = {s: dict(v) for s, v in (saved.get("source_checks") or {}).items() if s in SOURCES}
        # Legacy Goodreads ratings were accepted without resolving the work ID.
        goodreads_check = checks.get("Goodreads", {})
        goodreads_key = goodreads_check.get("key") or ""
        if not goodreads_key.startswith("work:"):
            ratings.pop("Goodreads", None)
            reviews.pop("Goodreads", None)
            if goodreads_key:
                checks.pop("Goodreads", None)

        def due_for(source):
            current = checks.get(source, {})
            reviewed = max(current.get("reviews_at", 0), current.get("reviews_attempt_at", 0))
            return (now - current.get("rating_at", 0) >= RATING_TTL,
                    not reviewed or now - reviewed >= REVIEWS_TTL)

        metadata_keys = ("first_publication_year", "edition_year", "genres", "description", "fantlab_work_id", "work_authors", "russian_edition")
        data = {k: saved[k] for k in metadata_keys if k in saved}
        if set(book.get("russian_isbns") or []) != set(earlier.get("russian_isbns") or []):
            data.pop("edition_year", None)
            data.pop("russian_edition", None)
        due = {source: due_for(source) for source in SOURCES}
        titles, authors = title_variants(book), names_for(book)
        if any(any(parts) for parts in due.values()) and titles and authors:
            work = None
            if not data.get("fantlab_work_id") or due["ФантЛаб"][0]:
                token = _trace.set((events, "ФантЛаб") if events is not None else None)
                try:
                    work = fantlab_identity(titles, authors)
                except (ValueError, TypeError, KeyError, AttributeError):
                    report("identity", "SCHEMA_CHANGED")
                    work = None
                finally:
                    _trace.reset(token)
            elif due["ФантЛаб"][1]:
                work = {"work_id": data["fantlab_work_id"]}
            if work and "work_name" in work:
                if data.get("fantlab_work_id") not in (None, work["work_id"]):
                    ratings, reviews, checks = {}, {}, {}
                    due = dict.fromkeys(SOURCES, (True, True))
                data = known_metadata(work, book)
                titles = list(dict.fromkeys(t for t in (*titles, work.get("work_name"), work.get("work_name_orig")) if t))[:4]
            authors |= {author_key(n) for n in data.get("work_authors", [])} - {()}
            for source in SOURCES:
                want_rating, want_reviews = due[source]
                if not (want_rating or want_reviews):
                    if events is not None:
                        events.append({"source": source, "stage": "cache", "status": "CACHE_HIT"})
                    continue
                current = checks.setdefault(source, {}) if want_reviews else checks.get(source, {})
                if want_reviews:
                    current["reviews_attempt_at"] = now
                token = _trace.set((events, source) if events is not None else None)
                try:
                    if source == "ФантЛаб":
                        if not work:
                            continue
                        result = fantlab_feedback(work, want_rating=want_rating, want_reviews=want_reviews)
                    else:
                        lookup = livelib_feedback if source == "LiveLib" else goodreads_feedback
                        options = {"want_rating": want_rating, "want_reviews": want_reviews, "saved": current}
                        if source == "LiveLib":
                            trusted = isbns(book.get("russian_isbns"))
                            if not trusted:
                                trusted = fantlab_exact_edition_isbns(work, book)
                                if len(trusted) == 1:
                                    options["verified_edition_title"] = title_key(book.get("title"))
                            if trusted:
                                options["trusted_isbns"] = trusted
                        result = lookup(titles if source == "LiveLib" else titles[::-1], authors, **options)
                    if result is None:
                        report("feedback", "UNRESOLVED")
                    else:
                        if want_rating:
                            report("rating", "VERIFIED_RATING" if result.rating else
                                   "VERIFIED_EMPTY" if result.rating_checked else "UNRESOLVED", key=result.key)
                        if want_reviews:
                            report("reviews", "VERIFIED_REVIEWS" if result.reviews else
                                   "VERIFIED_EMPTY" if result.reviews == [] else "UNRESOLVED", key=result.key)
                except (ValueError, TypeError, KeyError, AttributeError):
                    report("parse", "SCHEMA_CHANGED")
                    continue
                finally:
                    _trace.reset(token)
                if result is None:
                    continue
                if not result.key and not current.get("key"):
                    continue
                if result.key != current.get("key"):
                    ratings.pop(source, None)
                    reviews.pop(source, None)
                    checks.pop(source, None)
                    attempt = current.get("reviews_attempt_at") if want_reviews or not current.get("key") else None
                    current = {}
                    if attempt is not None:
                        current["reviews_attempt_at"] = attempt
                if not result.key:
                    if want_reviews:
                        checks[source] = current
                    continue
                current.update(key=result.key, path=result.path)
                if result.rating_checked:
                    current["rating_at"] = now
                    if result.rating is not None:
                        ratings[source] = result.rating
                    else:
                        ratings.pop(source, None)
                if result.reviews is not None:
                    current["reviews_at"] = now
                    reviews[source] = result.reviews
                checks[source] = current
        if ratings or any(reviews.values()) or data or checks:
            checked = {s: min(v["rating_at"], v["reviews_at"]) for s, v in checks.items()
                       if v.get("rating_at") and v.get("reviews_at")}
            book["feedback"] = {**data, "ratings": [ratings[s] for s in SOURCES if s in ratings],
                "reviews": [r for s in SOURCES for r in reviews.get(s, [])], "checked_at": checked,
                "source_checks": checks}
        else:
            book.pop("feedback", None)

        if events is not None:
            if not titles or not authors:
                events.append({"source": "", "stage": "identity", "status": "MISSING_METADATA"})
            return [dict(event, chart=chart, book_url=book.get("url"), title=book.get("title"))
                    for event in events]
        return []

    def build_with_budget(book):
        with book_request_budget():
            return build(book)

    with ThreadPoolExecutor(max_workers=4) as workers:
        return [event for rows in workers.map(build_with_budget, books) for event in rows]
