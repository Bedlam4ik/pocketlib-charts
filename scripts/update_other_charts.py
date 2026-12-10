"""Publish the prepared weekly Yandex book ranking."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
import json
import re
from urllib.parse import urljoin, urlparse

from update import CATALOGUE_ERRORS, plain_description, russian_text
from chart_feedback import book_request_budget, enrich_charts, fetch, isbns, title_key


YANDEX = "https://books.yandex.ru/section/all/popular-dn8StcVb"
YANDEX_ALIAS = "https://books.yandex.ru/books/s-popular"
VOID_TAGS = set("area base br col embed hr img input link meta param source track wbr".split())



def catalogue_html(url):
    body = fetch(url, limit=4 << 20)
    if not body:
        raise OSError("Yandex did not return a complete page")
    return body

class Page(HTMLParser):
    def __init__(self, raw):
        super().__init__()
        self.nodes = []
        self.stack = []
        self.feed(raw)

    def handle_starttag(self, tag, attrs):
        node = (tag, dict(attrs), [])
        (self.stack[-1][2] if self.stack else self.nodes).append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if self.stack:
            self.stack[-1][2].append(data)


def nodes(tree):
    for node in tree:
        if isinstance(node, tuple):
            yield node
            yield from nodes(node[2])


def has_class(node, name):
    return name in (node[1].get("class") or "").split()


def node_text(node):
    def pieces(children):
        for child in children:
            if isinstance(child, str):
                yield child
            elif child[0] not in {"button", "script", "style"}:
                yield from pieces(child[2])
    return " ".join(" ".join(pieces(node[2])).split()) if node else ""


def source_link(base, raw, domain, prefix="/"):
    if not raw:
        return ""
    url = urljoin(base, raw)
    parts = urlparse(url)
    host = parts.hostname or ""
    if (parts.scheme == "https" and not parts.username and not parts.password
            and (host == domain or host.endswith("." + domain)) and parts.path.startswith(prefix)):
        return url
    return ""


def yandex_reactions(page):
    def emotion_class(node, part):
        return any(value.startswith("Emotion-module__") and value.endswith("__" + part)
                   for value in (node[1].get("class") or "").split())

    reactions = {}
    for node in nodes(page.nodes):
        if not emotion_class(node, "emotion"):
            continue
        info = next((n for n in nodes(node[2]) if emotion_class(n, "info")), None)
        if not info:
            continue
        counter = next((n for n in nodes(info[2]) if emotion_class(n, "count")), None)
        raw = node_text(counter)
        number = raw.replace(" ", "")
        if not re.fullmatch(r"[0-9]+", number):
            continue
        for child in info[2]:
            if not isinstance(child, tuple) or child[0] != "span" or child is counter:
                continue
            label = node_text(child)
            if russian_text(label):
                reactions.setdefault(label, int(number))
                break
    return reactions


def preview_isbn(book_url, title):
    # The public excerpt exposes the publisher's printed ISBN in its front matter.
    slug = urlparse(book_url).path.rsplit("/", 1)[-1]
    identifier = slug.rsplit("-", 1)[-1]
    if not re.fullmatch(r"[A-Za-z0-9]+", identifier):
        return []
    try:
        preview = Page(catalogue_html(f"https://books.yandex.ru/books/{identifier}/read-online"))
    except CATALOGUE_ERRORS:
        return []
    canonical = next((n[1].get("href", "") for n in nodes(preview.nodes)
                      if n[0] == "link" and n[1].get("rel") == "canonical"), "")
    final = urlparse(canonical)
    if (final.scheme != "https" or final.netloc != "books.yandex.ru" or
            final.path not in {f"/books/{slug}/read-online", f"/books/{identifier}/read-online"}):
        return []
    heading = next((n for n in nodes(preview.nodes)
                    if n[0] == "h1" and n[1].get("data-test-id") == "CONTENT_TITLE"), None)
    if not heading or not any(n[0] == "span" and title_key(node_text(n)) == title_key(title)
                              for n in nodes(heading[2])):
        return []
    numbers = set()
    for n in nodes(preview.nodes):
        if n[0] == "span" and "data-read-online-cfi" in n[1]:
            match = re.fullmatch(r"ISBN(?:-13)?\s*:?\s*([0-9 -]+)", node_text(n), re.I)
            if match:
                numbers.update(isbns(match[1]))
    return sorted(numbers) if len(numbers) == 1 else []


def book_metadata(url, title):
    try:
        page = Page(catalogue_html(url))
    except CATALOGUE_ERRORS:
        return "", {}, []
    annotation = next((n for n in nodes(page.nodes) if n[1].get("data-test-id") == "EXPANDABLE_TEXT"), None)
    editions = set()
    for node in nodes(page.nodes):
        if node[0] != "script" or node[1].get("type") != "application/ld+json":
            continue
        try:
            value = json.loads("".join(part for part in node[2] if isinstance(part, str)))
        except ValueError:
            continue
        candidates = value if isinstance(value, list) else [value]
        for entry in candidates:
            if (isinstance(entry, dict) and entry.get("@type") == "Book" and
                    isinstance(entry.get("name"), str) and title_key(entry["name"]) == title_key(title)):
                editions.update(isbns(entry.get("isbn")))
    # Multiple distinct ISBNs can describe different editions.
    if not editions:
        editions = preview_isbn(url, title)
    return node_text(annotation), yandex_reactions(page), sorted(editions) if len(editions) == 1 else []


def yandex_chart():
    flight = re.compile(r'^self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)$')
    annotation = re.compile(r'"uuid":"([a-zA-Z0-9]+)","initUuid":"[a-zA-Z0-9]+","annotation":("(?:[^"\\]|\\.)*")')
    diagnostics = []
    for url in (YANDEX, YANDEX_ALIAS, YANDEX):
        try:
            page = Page(catalogue_html(url))
        except CATALOGUE_ERRORS as error:
            diagnostics.append(f"{url}: {error}")
            continue
        books, descriptions = [], {}
        for node in nodes(page.nodes):
            if node[0] != "script" or not node[2] or not isinstance(node[2][0], str):
                continue
            script = node[2][0].strip().rstrip(";")
            if node[1].get("type") == "application/ld+json":
                for group in json.loads(script).get("@graph", []):
                    if group.get("@type") != "ItemList" or "за неделю" not in group.get("name", "").lower():
                        continue
                    for entry in group.get("itemListElement", []):
                        b = entry.get("item", {})
                        title = b.get("name", "")
                        link = source_link(url, b.get("url"), "books.yandex.ru", ("/books/", "/serials/"))
                        if b.get("@type") == "Book" and link and russian_text(title):
                            cover = source_link(url, b.get("image"), "bookmate.ru")
                            books.append({"title": title, "original_title": title, "url": link,
                                          "cover_url": cover, "author": ", ".join(a["name"] for a in b.get("author", []))})
            elif match := flight.fullmatch(script):
                for book_id, description in annotation.findall(json.loads(match[1])):
                    descriptions[book_id] = plain_description(json.loads(description))
        if len(books) >= 10:
            for book in books:
                book_id = urlparse(book["url"]).path.rstrip("/").split("/")[-1]
                book["description"] = descriptions.get(book_id, "")
            return books, ""
        diagnostics.append(f"{url}: {len(books)} valid entries")
    raise ValueError("Incomplete Yandex weekly chart: " + "; ".join(diagnostics))


def publish():
    source = "yandex-week"
    filename = Path(f"{source}.json")
    previous = json.loads(filename.read_text(encoding="utf-8")) if filename.exists() else {}
    books, revision = yandex_chart()
    if revision and revision < previous.get("revision", ""):
        return
    old = {b["url"]: b for b in previous.get("books", [])}

    def prepare(book):
        site = "Яндекс Книги"
        description_source = site
        text = book["description"]
        saved = old.get(book["url"], {})
        missing_description = not text or text.endswith(("...", "…"))
        previous_description = saved.get("description", "")
        previous_complete = previous_description and not previous_description.endswith(("...", "…"))
        with book_request_budget(15):
            description, reactions, editions = book_metadata(book["url"], book["title"])
        if editions:
            book["russian_isbns"] = editions
        counts = [{"label": label, "count": count} for label, count in reactions.items()]
        book["reaction_counts"] = counts or saved.get("reaction_counts", [])
        if reactions:
            fields = {"Советую": "recommend", "Не советую": "do_not_recommend"}
            book["reactions"] = {fields[label]: count for label, count in reactions.items() if label in fields}
        else:
            book["reactions"] = saved.get("reactions", {})
        if missing_description:
            if previous_complete:
                book["description"] = previous_description
                description_source = saved.get("description_source") or description_source
            current = book["description"]
            complete = description and not description.endswith(("...", "…"))
            if description and (not current or (complete and current.endswith(("...", "…"))) or
                                (complete and len(description) > len(current) and description.startswith(current))):
                book["description"] = description
                description_source = site
        if book["description"]:
            book["description_source"] = description_source

    with ThreadPoolExecutor(max_workers=5) as workers:
        list(workers.map(prepare, books))
    if len({book["url"] for book in books}) != len(books):
        raise ValueError(f"Duplicate books in the {source} chart")
    collect_feedback(books, previous.get("books", []))
    feed = {"schema_version": 1, "source": source, "revision": revision, "books": books}
    filename.write_text(json.dumps(feed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Published {source}: {len(books)} books")


def collect_feedback(books, previous=()):
    events = enrich_charts(books, previous, chart="yandex-week")
    Path("yandex-feedback-diagnostics.jsonl").write_text(
        "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events), encoding="utf-8")
    rated = sum(bool((book.get("feedback") or {}).get("ratings")) for book in books)
    reviewed = sum(bool((book.get("feedback") or {}).get("reviews")) for book in books)
    print(f"Yandex feedback: {rated}/{len(books)} with ratings, {reviewed}/{len(books)} with reviews")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--diagnostics-only", action="store_true")
    if parser.parse_args().diagnostics_only:
        books = json.loads(Path("yandex-week.json").read_text(encoding="utf-8"))["books"]
        def refresh_for_diagnostics(book):
            book.pop("feedback", None)
            book.pop("russian_isbns", None)
            with book_request_budget(15):
                _, _, editions = book_metadata(book["url"], book["title"])
            if editions:
                book["russian_isbns"] = editions

        with ThreadPoolExecutor(max_workers=5) as workers:
            list(workers.map(refresh_for_diagnostics, books))
        collect_feedback(books)
    else:
        publish()
