"""Small, reusable reader snapshots for the prepared book charts."""

from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from contextvars import ContextVar
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, DecimalException, ROUND_HALF_UP
from html import unescape
import json
import re
import time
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
LL_INSTANCE = re.compile(r'"type":"(art_works|art_editions)","instance":(\{"id":\d+,.*?"stats":\{[^{}]*\})')
LL_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,("(?:\\.|[^"\\])*")\]\)')
LL_PATH = re.compile(r"/(work|book)/(\d{1,12})(-[\w-]+)?", re.ASCII)
GR_PATH = re.compile(r"/book/show/\d{1,12}(?:[-.][^/?#]*)?", re.ASCII)
GR_BOOK_PATH = re.compile(r"(?:/en)?/book/show/(\d{1,12})(?:[-.][^/?#]*)?", re.ASCII)
MAX_GOODREADS_CANDIDATES = 6
RATING_TTL = REVIEWS_TTL = 20 * 3600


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


def fetch(url, *, partial=False, expected_book=None):
    started = time.monotonic()
    size, http_status = 0, None
    status = "OK"
    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; PocketLib)",
                                       "Accept": "*/*"})
        with urlopen(request, timeout=6) as response:
            http_status = response.status
            if expected_book is not None and goodreads_book_id(response.geturl()) != expected_book:
                status = "REDIRECT_ID_MISMATCH"
                return ""
            limit = 2 << 20
            if not partial:
                data = response.read(limit + 1)
                size = len(data)
                if size > limit:
                    status = "TRUNCATED"
                    return ""
            else:
                data = bytearray()
                try:
                    while len(data) < limit and (chunk := response.read1(min(64 << 10, limit - len(data)))):
                        data.extend(chunk)
                except (OSError, IncompleteRead):
                    status = "TRUNCATED"
                    return ""
                size = len(data)
                if size == limit:
                    status = "TRUNCATED"
                    # A complete review may already be present in the prefix.
            return data.decode("utf-8", errors="replace")
    except HTTPError as error:
        http_status, status = error.code, f"HTTP_{error.code}"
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
               http_status=http_status, bytes=size, elapsed_ms=round((time.monotonic()-started)*1000))
    return ""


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


def fantlab_identity(titles, authors):
    wanted = {title_key(title) for title in titles}
    for query in titles:
        hits = fetch_json(f"{FANTLAB}/search-works?q={quote_plus(query)}&onlymatches=1")
        if not isinstance(hits, list):
            continue
        ids = {h.get("doc") for h in hits if h.get("name_eng") not in {"cycle", "review", "article"} and
               wanted.intersection(title_key(h.get(k)) for k in ("name", "rusname", "altname")) and
               authors.intersection(author_key(h.get(k)) for k in ("all_autor_name", "all_autor_rusname"))}
        if len(ids) != 1:
            if ids:
                return None
            continue
        work_id = next(iter(ids))
        if not isinstance(work_id, int) or work_id <= 0:
            continue
        work = fetch_json(f"{FANTLAB}/work/{work_id}/extended")
        if not isinstance(work, dict) or work.get("work_id") != work_id:
            continue
        form = title_key(work.get("work_type"))
        if "цикл" in form or form in {"cycle", "серия", "роман эпопея"}:
            return None
        names = work_author_keys(work)
        if names & authors and wanted & {title_key(work.get("work_name")), title_key(work.get("work_name_orig"))}:
            return work
    return None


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
    rows = []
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
        if not spoiler and (not letters or (russian * 2 >= len(letters)) != (language == "ru")):
            continue
        item = review(source, language, text, spoiler=spoiler)
        if item and all(r["text"] != item["text"] for r in rows):
            rows.append(item)
        if len(rows) == 2:
            break
    return rows


def livelib_feedback(titles, authors, *, want_rating=True, want_reviews=True, saved=None):
    def reviews(path):
        url = f"https://beta.livelib.ru/{path[1]}/{path[2]}/reviews{path[3] or ''}"
        return html_reviews(fetch(url, partial=True), "LiveLib") or None

    if not want_rating and saved and (path := LL_PATH.fullmatch(saved.get("path") or "")):
        return Feedback(f"{path[1]}:{path[2]}", path[0], reviews=reviews(path))
    for title in titles:
        body = fetch(f"{LIVELIB}/search?q={quote_plus(title)}")
        chunks = LL_CHUNK.findall(body)
        if chunks:
            body = "".join(json.loads(chunk) for chunk in chunks)
        hits = []
        for kind, payload in LL_INSTANCE.findall(body)[:40]:
            try:
                row = json.loads(payload + "}")
            except ValueError:
                continue
            names = " ".join(a.get("full_name") or "" for a in row.get("authors") or [])
            if title_key(row.get("title")) != title_key(title) or author_key(names) not in authors:
                continue
            path = LL_PATH.fullmatch(row.get("url") or "")
            stats = row.get("stats") or {}
            if path and (entry := rating("LiveLib", stats.get("rating"), stats.get("marks_count"), path[0], scale=10)):
                hits.append((kind == "art_works", entry["vote_count"], entry, path))
        if hits:
            _, _, entry, path = max(hits, key=lambda hit: hit[:2])
            return Feedback(f"{path[1]}:{path[2]}", path[0], entry, True, reviews(path) if want_reviews else None)
    return None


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
        if (book.get("__typename") != "Book" or book.get("legacyId") != book_id or
                title_key(book.get("title")) not in titles or not author_matches or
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
    if saved and (saved.get("key") or "").startswith("work:") and saved.get("path"):
        path = saved["path"]
        page = goodreads_page(path, wanted, authors)
        if page is None:
            return None
        if f"work:{page[0]}" != saved["key"]:
            return Feedback("")
    else:
        candidates = {}
        for title in titles:
            data = fetch_json(f"{GOODREADS}/book/auto_complete?format=json&q={quote_plus(title)}")
            if not isinstance(data, list):
                return None
            for row in data:
                if not isinstance(row, dict) or title_key(row.get("bookTitleBare")) not in wanted:
                    continue
                if author_key((row.get("author") or {}).get("name")) not in authors:
                    continue
                url = row.get("bookUrl") or ""
                book_id = goodreads_book_id(url)
                if book_id:
                    candidates.setdefault(book_id, re.sub(r"^/en/", "/", urlsplit(url).path))
        if not candidates or len(candidates) > MAX_GOODREADS_CANDIDATES:
            return None
        matches = {}
        for path in candidates.values():
            page = goodreads_page(path, wanted, authors)
            if page is None:
                return None
            matches.setdefault(page[0], (path, page))
            if len(matches) > 1:
                return Feedback("")
        path, page = next(iter(matches.values()))
    work_id, stats, review_connection, soup = page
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
                    for t in (v.get("rating_at", 0), v.get("reviews_at", 0))), default=0)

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
        if not (checks.get("Goodreads", {}).get("key") or "").startswith("work:"):
            ratings.pop("Goodreads", None)
            reviews.pop("Goodreads", None)
            checks.pop("Goodreads", None)

        def due_for(source):
            current = checks.get(source, {})
            return (now - current.get("rating_at", 0) >= RATING_TTL,
                    now - current.get("reviews_at", 0) >= REVIEWS_TTL)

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
                titles = list(dict.fromkeys(t for t in (work.get("work_name"), work.get("work_name_orig"), *titles) if t))
            authors |= {author_key(n) for n in data.get("work_authors", [])} - {()}
            for source in SOURCES:
                want_rating, want_reviews = due[source]
                if not (want_rating or want_reviews):
                    if events is not None:
                        events.append({"source": source, "stage": "cache", "status": "CACHE_HIT"})
                    continue
                current = checks.get(source, {})
                token = _trace.set((events, source) if events is not None else None)
                try:
                    if source == "ФантЛаб":
                        if not work:
                            continue
                        result = fantlab_feedback(work, want_rating=want_rating, want_reviews=want_reviews)
                    else:
                        lookup = livelib_feedback if source == "LiveLib" else goodreads_feedback
                        result = lookup(titles if source == "LiveLib" else titles[::-1], authors,
                                        want_rating=want_rating, want_reviews=want_reviews, saved=current)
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
                if result.key != current.get("key"):
                    ratings.pop(source, None)
                    reviews.pop(source, None)
                    checks.pop(source, None)
                    current = {}
                if not result.key:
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

    with ThreadPoolExecutor(max_workers=4) as workers:
        return [event for rows in workers.map(build, books) for event in rows]
