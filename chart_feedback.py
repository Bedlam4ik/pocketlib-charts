"""Small, reusable reader snapshots for the prepared book charts."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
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
SPOILER = re.compile(r"\[(/?)spoiler(?:=[^\]]*)?\]", re.I)
LL_INSTANCE = re.compile(r'"type":"(art_works|art_editions)","instance":(\{"id":\d+,.*?"stats":\{[^{}]*\})')
LL_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,("(?:\\.|[^"\\])*")\]\)')
LL_PATH = re.compile(r"/(work|book)/(\d{1,12})(-[\w-]+)?", re.ASCII)
GR_PATH = re.compile(r"/book/show/\d{1,12}(?:[-.][^/?#]*)?", re.ASCII)


def fetch(url, *, partial=False):
    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; PocketLib)",
                                       "Accept": "*/*"})
        with urlopen(request, timeout=6) as response:
            if not partial:
                return response.read(2 << 20).decode("utf-8", errors="replace")
            data = bytearray()
            try:
                while len(data) < 2 << 20 and (chunk := response.read1(64 << 10)):
                    data.extend(chunk)
            except OSError:
                if not data:
                    raise
            return data.decode("utf-8", errors="replace")
    except OSError:
        return ""


def fetch_json(url):
    try:
        return json.loads(fetch(url))
    except ValueError:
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


def rating(name, score, count, path=""):
    try:
        score, count = float(score), int(count)
        if not (0 < score <= 5 and count > 0):
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    label = f"{score:.2f}".rstrip("0").rstrip(".").replace(".", ",")
    return {"label": f"{label} {name}", "vote_count": count, "stars": round(100 * score), "source_url": path}


def review(source, language, text, *, author="", spoiler=False, safe=""):
    def short(value):
        value = " ".join(value.split())
        cut = " ".join(value.split()[:22])[:320].rstrip()
        return cut + ("…" if len(cut) < len(value) else "")
    if len(text.strip()) < 15:
        return None
    return {"source": source, "language": language, "author": author[:90], "text": short(text),
            "spoiler": spoiler, "safe_text": short(safe), "prepared": True}


def fantlab_feedback(work):
    current = work.get("rating") or {}
    score = current.get("rating")
    entry = rating("ФантЛаб", float(score or 0) / 2, current.get("voters"))
    data = fetch_json(f'{FANTLAB}/work/{work["work_id"]}/responses?sort=rating') or {}
    rows = []
    for row in data.get("items", []):
        if row.get("work_id") != work["work_id"]:
            continue
        raw = row.get("response_text") or ""
        first = SPOILER.search(raw)
        plain = lambda value: BeautifulSoup(unescape(value), "html.parser").get_text(" ", strip=True)
        safe = plain(raw[:first.start()]) + " [Спойлер скрыт]" if first and not first[1] else ""
        item = review("ФантЛаб", "ru", plain(SPOILER.sub("", raw)), author=row.get("user_name") or "",
                      spoiler=bool(first), safe=safe)
        if item:
            rows.append(item)
        if len(rows) == 2:
            break
    return entry, rows


def html_reviews(body, source):
    soup = BeautifulSoup(body, "html.parser")
    rows = []
    for node in soup.find_all(["div", "section"]):
        classes = node.get("class", [])
        if source == "LiveLib":
            if not any(c.endswith("_ReviewTextContent") for c in classes) and node.get("itemprop") != "reviewBody":
                continue
            language = "ru"
        elif "ReviewText__content" in classes:
            language = "en"
        else:
            continue
        spoiler = any("spoiler" in c.casefold() for p in (node, *node.parents) for c in p.get("class", []))
        for hidden in node.select('button, script, style, [class*="spoiler" i]'):
            if hidden.attrs is None:
                continue
            spoiler |= any("spoiler" in c.casefold() for c in hidden.get("class", []))
            hidden.decompose()
        text = node.get_text(" ", strip=True)
        letters = [c for c in text if c.isalpha()]
        russian = sum("а" <= c.lower() <= "я" or c in "Ёё" for c in letters)
        if not letters or (russian * 2 >= len(letters)) != (language == "ru"):
            continue
        item = review(source, language, text, spoiler=spoiler)
        if item and all(r["text"] != item["text"] for r in rows):
            rows.append(item)
        if len(rows) == 2:
            break
    return rows


def livelib_feedback(titles, authors):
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
            if path and (entry := rating("LiveLib", float(stats.get("rating") or 0) / 2, stats.get("marks_count"), path[0])):
                hits.append((kind == "art_works", entry["vote_count"], entry, path))
        if hits:
            _, _, entry, path = max(hits, key=lambda hit: hit[:2])
            url = f"https://beta.livelib.ru/{path[1]}/{path[2]}/reviews{path[3] or ''}"
            return entry, html_reviews(fetch(url, partial=True), "LiveLib")
    return None, []


def goodreads_feedback(titles, authors):
    for title in titles:
        data = fetch_json(f"{GOODREADS}/book/auto_complete?format=json&q={quote_plus(title)}")
        if not isinstance(data, list):
            continue
        hits = []
        for row in data:
            if title_key(row.get("bookTitleBare")) != title_key(title) or author_key((row.get("author") or {}).get("name")) not in authors:
                continue
            path = urlsplit(row.get("bookUrl") or "").path
            if GR_PATH.fullmatch(path) and (entry := rating("Goodreads", row.get("avgRating"), row.get("ratingsCount"), path)):
                hits.append(entry)
        if hits:
            entry = max(hits, key=lambda item: item["vote_count"])
            return entry, html_reviews(fetch(GOODREADS + entry["source_url"], partial=True), "Goodreads")
    return None, []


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
    return tuple(title_key(t) for t in title_variants(book)), frozenset(names_for(book))


def enrich_charts(books, previous=()):
    previous = {identity(b): b for b in previous}
    now = int(time.time())

    def build(book):
        earlier = previous.get(identity(book), {})
        saved = earlier.get("feedback") or {}
        ratings = {r["label"].split(" ", 1)[-1]: r for r in saved.get("ratings", [])}
        reviews = {source: [r for r in saved.get("reviews", []) if r.get("source") == source] for source in SOURCES}
        checked = dict(saved.get("checked_at") or {})
        metadata_keys = ("first_publication_year", "edition_year", "genres", "description", "fantlab_work_id", "work_authors", "russian_edition")
        data = {k: saved[k] for k in metadata_keys if k in saved}
        if set(book.get("russian_isbns") or []) != set(earlier.get("russian_isbns") or []):
            data.pop("edition_year", None)
            data.pop("russian_edition", None)
        due = {s for s in SOURCES if now - checked.get(s, 0) >= 20 * 3600}
        titles, authors = title_variants(book), names_for(book)
        if due and titles and authors:
            work = fantlab_identity(titles, authors)
            if work:
                if data.get("fantlab_work_id") not in (None, work["work_id"]):
                    ratings, reviews, checked = {}, {}, {}
                    due = set(SOURCES)
                data = known_metadata(work, book)
                titles = list(dict.fromkeys(t for t in (work.get("work_name"), work.get("work_name_orig"), *titles) if t))
                authors |= work_author_keys(work)
            jobs = {"LiveLib": lambda: livelib_feedback(titles, authors), "Goodreads": lambda: goodreads_feedback(titles[::-1], authors)}
            if work:
                jobs["ФантЛаб"] = lambda: fantlab_feedback(work)
            for source in SOURCES:
                if source not in due or source not in jobs:
                    continue
                try:
                    entry, rows = jobs[source]()
                except (ValueError, TypeError, KeyError, AttributeError):
                    continue
                if entry:
                    ratings[source] = entry
                if rows:
                    reviews[source] = rows
                if entry and rows:
                    checked[source] = now
        if ratings or any(reviews.values()) or data:
            book["feedback"] = {**data, "ratings": [ratings[s] for s in SOURCES if s in ratings],
                "reviews": [r for s in SOURCES for r in reviews.get(s, [])], "checked_at": checked}

    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(build, books))
