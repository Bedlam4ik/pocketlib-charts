"""Publish ordered Hardcover charts suitable for PocketLib."""
from concurrent.futures import ThreadPoolExecutor
from edition_archive import GoodreadsDeferred, due, load_archive, mark, remember, save_archive
from reviewed_editions import rejected
from html import unescape
from http.client import HTTPException
from http.cookiejar import CookieJar
import json
import re
import os
import sys
import socket
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen


BOOKS = """
query Books($ids: [Int!]!, $russian: Int!) {
  books(where: {id: {_in: $ids}}) {
    id slug title description release_date rating ratings_count cached_contributors cached_image
    default_physical_edition { isbn_10 isbn_13 }
    default_ebook_edition { isbn_10 isbn_13 }
    editions(where: {language_id: {_eq: $russian}}, order_by: [{users_count: desc}, {id: asc}], limit: 8) {
      id title isbn_10 isbn_13 cached_image
    }
  }
}
"""

# Cross-catalogue links verified against the work or publisher, keyed by Hardcover work ID.
FANTLAB_WORKS = {356467: 9633, 379760: 9632, 498097: 731357}
FANTLAB_COVERS = {356467: 327417}
VERIFIED_COVERS = {
    # The larger Hardcover image is a Coming Soon placeholder for this work.
    328491: "https://assets.hardcover.app/edition/12295826/e51fb38d185340f42f1b3f6eea1b6866991a8818.jpeg",
    379760: "https://fantlab.ru/images/editions/big/315021",
}
# Hardcover edition 33199127 mixes an unrelated title with Orwell metadata.
REJECTED_HARDCOVER_EDITION_IDS = {33199127}
CORRECTED_EDITIONS = {379760: ("1984", "9785041118655")}
PUBLISHED_RUSSIAN_EDITIONS = {
    524963: ("Переломный момент", "https://heatedrivalry.kz/product/moment"),
    524964: ("Заклятые соперники", "https://heatedrivalry.kz/product/soperniki"),
}
PUBLISHER_EDITIONS = {
    266084: ("АСТ", "https://ast.ru/book/postoronniy-858196/", "9785171373238"),
    385491: ("Азбука", "https://azbooka.ru/books/ubiytsa-voyn", "9785389201804"),
    386401: ("АСТ", "https://ast.ru/book/grozovoy-pereval-852785/", "9785171272951"),
    469783: ("АСТ", "https://ast.ru/book/prestuplenie-i-nakazanie-034017/", "9785170619276"),
}
LITRES_EDITIONS = {
    446681: ("karl-obhodchik-podzemeliy-67643834", "Карл – обходчик подземелий", None),
    446730: ("povarennaya-kniga-anarhista-podzemelya-70208305", "Поваренная книга анархиста Подземелья", "9785222420287"),
    446722: ("vrata-dikih-bogov-70208311", "Врата Диких Богов", "9785222420294"),
}
RULIT_TRANSLATIONS = {
    818989: ("oko-nevesty-bedlama-download-1148010", "Око Невесты Бедлама", "Динниман"),
    1464466: ("etot-neotvratimyj-krah-download-1151434", "Этот неотвратимый крах", "Динниман"),
    1817542: ("parad-uzhasov-download-1154379", "Парад ужасов", "Динниман"),
    436502: ("korotkoe-prebyvanie-v-adu-download-1137434", "Короткое пребывание в аду", "Пек"),
}
CATALOGUE_ERRORS = (OSError, HTTPException, ValueError, KeyError, TypeError)


def graphql(query, variables=None):
    request = Request(
        "https://api.hardcover.app/v1/graphql",
        data=json.dumps({"query": query, "variables": variables or {}}).encode(),
        headers={
            "Authorization": "Bearer " + os.environ["HARDCOVER_TOKEN"],
            "Content-Type": "application/json",
            "User-Agent": "PocketLib",
        },
    )
    with urlopen(request, timeout=25) as response:
        result = json.load(response)
    if result.get("errors") or not result.get("data"):
        raise ValueError("Hardcover rejected the GraphQL request")
    return result["data"]


def cover(record):
    image = (record or {}).get("cached_image") or {}
    url = image.get("url") if isinstance(image, dict) else None
    return url if isinstance(url, str) and url.startswith("https://") else None


def isbns(record):
    return [record[field] for field in ("isbn_13", "isbn_10") if record and record.get(field)]


def russian_text(value):
    letters = [char for char in (value or "") if char.isalpha()]
    return bool(letters and sum("А" <= char <= "я" or char in "Ёё" for char in letters) * 2 >= len(letters))


def book_authors(book):
    contributors = book.get("cached_contributors") or []
    authors = [entry["author"]["name"] for entry in contributors
               if isinstance(entry, dict) and isinstance(entry.get("author"), dict)
               and entry["author"].get("name") and not entry.get("contribution")]
    if not authors:
        authors = [entry["author"]["name"] for entry in contributors
                   if isinstance(entry, dict) and isinstance(entry.get("author"), dict)
                   and entry["author"].get("name")][:1]
    return list(dict.fromkeys(authors))


def compact(value):
    return "".join(char for char in (value or "").casefold() if char.isalnum())


def author_key(value):
    return tuple(sorted(re.findall(r"[^\W_]+", value.casefold()))) if isinstance(value, str) else ()


def isbn_keys(values):
    keys = list(dict.fromkeys(re.sub(r"[-\s]", "", value.upper()) for value in values))
    return [key for key in keys if re.fullmatch(r"[0-9]{13}|[0-9]{9}[0-9X]", key)]


def catalogue_json(host, path, query=None):
    from publisher_search import get

    response = get(host + path, params=query, headers={"Accept": "application/json"})
    return response.json()


def find_fantlab_work(book, original_isbns, authors):
    host = "https://api.fantlab.ru"
    names = {author_key(author) for author in authors}
    known_id = FANTLAB_WORKS.get(book.get("id"))
    if known_id:
        try:
            work = catalogue_json(host, f"/work/{known_id}/extended")
            if str(work.get("work_id")) == str(known_id):
                return work
        except CATALOGUE_ERRORS:
            pass
    title = book.get("original_title") or book["title"]
    parts = title.split(": ")
    # In multipart titles the last subtitle identifies the individual volume.
    queries = list(dict.fromkeys([title, parts[-1] if len(parts) > 2 else short_title(title)]))
    candidates = {}
    for query in queries:
        hits = catalogue_json(host, "/search-works", {"q": query, "onlymatches": "1"})
        for hit in (hits or [])[:16]:
            if author_key(hit.get("all_autor_name") or "") in names:
                candidates[hit["doc"]] = hit
    verified = []
    for work_id in candidates:
        work = catalogue_json(host, f"/work/{int(work_id)}/extended")
        alternatives = [work.get("work_name_orig"), work.get("work_name"), *(work.get("work_name_alts") or [])]
        alternatives = [t for t in alternatives if isinstance(t, str)]
        catalogued_isbns = set(isbn_keys((work.get("editions_info") or {}).get("isbn_list", "").split("||")))
        matches_isbn = bool(set(original_isbns) & catalogued_isbns)
        if len(parts) > 2:
            title_match = any(compact(t.split(": ")[-1]) == compact(parts[-1])
                              and compact(t).startswith(compact(parts[0])) for t in alternatives)
        else:
            title_match = any(compact(t) == compact(title) or compact(t) == compact(short_title(title))
                              for t in alternatives)
        if not (matches_isbn or title_match):
            continue
        if not any(names & {author_key(author.get(field) or "") for field in ("name_orig", "name", "real_name", "pseudoname")}
                   for author in work.get("authors") or []):
            continue
        verified.append((matches_isbn, work))
    exact_isbn = [work for matches_isbn, work in verified if matches_isbn]
    if len(exact_isbn) == 1:
        return exact_isbn[0]
    if exact_isbn:
        return None
    screenplay = bool(re.search(r"screenplay|film script|киносценарий", title, re.I))
    if not screenplay:
        screenplay = "screenplay" in (book.get("genres") or [])
    suitable = [work for _, work in verified if (work.get("work_type_name") == "scenario") == screenplay]
    return suitable[0] if len(suitable) == 1 else None


def checked_fantlab_work(book, numbers, authors, record):
    # The edition check controls when to retry. Keep the resolved work even
    # when its Russian edition is missing or the edition parser fails.
    def lookup():
        known = (record or {}).get("fantlab_work_id")
        if known:
            work = catalogue_json("https://api.fantlab.ru", f"/work/{known}/extended")
            if str(work.get("work_id")) != str(known):
                raise ValueError("Unexpected FantLab work ID")
        else:
            work = find_fantlab_work(book, numbers, authors)
        if work and record is not None:
            from fantlab_catalog import classifier_fields
            record["fantlab_work_id"] = int(work["work_id"])
            if "classificatory" in work:
                record.update(classifier_fields(work))
        return work

    return cached_lookup(record, "fantlab", lookup, lambda work: bool(fantlab_russian_edition(work)))


def fantlab_russian_edition(work):
    if not work:
        return None
    titles = list(dict.fromkeys(
        entry["title"]
        for group in work.get("translations") or [] if group.get("lang_code") == "ru"
        for translation in group.get("translations") or []
        for entry in translation.get("titles") or []
        if entry.get("count", 0) and (entry.get("title") or "").strip()
    ))
    if not titles:
        return None
    title = titles[0]
    title_keys = {compact(value) for value in titles}
    editions = [
        row for group in (work.get("editions_blocks") or {}).values()
        for row in group.get("list") or []
        if row.get("lang_code") == "ru" and compact(row.get("name")) in title_keys
    ]
    edition = next((row for row in editions if compact(row.get("name")) == compact(title)), None)
    if not edition:
        containers = [item for block in (work.get("editions_blocks") or {}).values()
                      for item in block.get("list") or [] if item.get("lang_code") == "ru" and item.get("isbn")]
        for item in containers[:3]:
            details = catalogue_json("https://api.fantlab.ru", f"/edition/{int(item['edition_id'])}/extended")
            target = f'href="/work{int(work["work_id"])}"'
            if details.get("lang_code") == "ru" and any(target in line for line in details.get("content") or []):
                edition = item
                break
    numbers = isbn_keys(((edition or {}).get("isbn") or "").split(","))
    image = fantlab_cover(edition)
    description = work.get("work_description")
    return {"title": title, "isbns": numbers, "cover": image, "editions": editions,
            "description": description if russian_text(description) else None,
            "url": f"https://fantlab.ru/edition{edition['edition_id']}" if edition else None}


def fantlab_cover(edition):
    if edition and edition.get("pic_num") and str(edition.get("edition_id")).isdigit():
        return f'https://fantlab.ru/images/editions/big/{edition["edition_id"]}'
    return None


def open_library_russian_edition(original_isbns, title, authors):
    host = "https://openlibrary.org"
    works = []
    if original_isbns:
        result = catalogue_json(host, "/search.json",
                                {"q": "isbn:(" + " OR ".join(original_isbns) + ")", "fields": "key", "limit": "2"})
        works = result.get("docs") or []
    isbn_verified = len(works) == 1
    if not isbn_verified and authors:
        result = catalogue_json(host, "/search.json", {
            "title": title, "author": authors[0],
            "fields": "key,title,author_name", "limit": "12",
        })
        names = {author_key(author) for author in authors}
        works = [row for row in result.get("docs") or []
                 if compact(row.get("title")) == compact(title)
                 and {author_key(name) for name in row.get("author_name") or []} == names]
    if len(works) != 1:
        return None, False
    work_key = works[0].get("key", "")
    if not re.fullmatch(r"/works/OL[0-9]+W", work_key):
        return None, False
    result = catalogue_json(host, "/search.json", {
        "q": f'key:"{work_key}" AND language:rus', "lang": "ru",
        "fields": "key,editions,editions.title,editions.language,editions.isbn", "limit": "1",
    })
    for work in result.get("docs") or []:
        if work.get("key") != work_key:
            continue
        for edition in (work.get("editions") or {}).get("docs") or []:
            title = edition.get("title")
            if "rus" in edition.get("language", []) and (title or "").strip():
                return {"title": title, "isbns": edition.get("isbn") or []}, True
    return None, isbn_verified and not result.get("docs")


def open_library_description(russian_isbns):
    keys = [f"ISBN:{isbn}" for isbn in russian_isbns]
    response = catalogue_json("https://openlibrary.org", "/api/books",
                              {"bibkeys": ",".join(keys), "jscmd": "details", "format": "json"})
    for key in keys:
        record = (response.get(key) or {}).get("details") or {}
        description = record.get("description")
        if isinstance(description, dict):
            description = description.get("value")
        if russian_text(description):
            return description
    return None


def catalogue_html(url):
    request = Request(url, headers={"User-Agent": "PocketLib Hardcover Feed"})
    with urlopen(request, timeout=7) as response:
        return response.read(4 << 20).decode("utf-8", errors="replace")


def labirint_description(russian_isbns):
    for isbn in russian_isbns:
        try:
            search = catalogue_html(f"https://www.labirint.ru/search/{isbn}/")
            links = re.findall(r'<a\s+href="(/books/\d+/)"\s+class="product-card__img"', search)
            for path in list(dict.fromkeys(links))[:3]:
                page = catalogue_html("https://www.labirint.ru" + path)
                identifiers = re.findall(r'<meta\b[^>]*itemprop="isbn"\s+content="([0-9Xx-]+)"', page)
                if isbn not in {value.replace("-", "").upper() for value in identifiers}:
                    continue
                annotation = re.search(
                    r'id="annotation".*?<div class="_content_[^"]*">(?:\s*<div[^>]*>)+(.+?)</div>',
                    page, re.DOTALL,
                )
                if annotation:
                    description = plain_description(annotation[1])
                    if russian_text(description):
                        return description
        except (OSError, HTTPException):
            continue
    return None


def plain_description(value):
    value = re.sub(r"<br\s*/?>|</p>", "\n", unescape(value), flags=re.IGNORECASE)
    return unescape(re.sub(r"<[^>]+>", "", value)).strip()


def publisher_description(book_id):
    if book_id in LITRES_EDITIONS:
        slug, title, isbn = LITRES_EDITIONS[book_id]
        try:
            page = catalogue_html(f"https://www.litres.ru/book/mett-dinniman/{slug}/")
        except (OSError, HTTPException):
            return None, None
        heading = re.search(r"<h1\b[^>]*>(.*?)</h1>", page, re.I | re.S)
        if not heading or compact(plain_description(heading[1])) != compact(title):
            return None, None
        if isbn:
            identifier = re.search(r'<span\b[^>]*itemprop="isbn"[^>]*>([^<]+)<', page, re.I)
            if not identifier or isbn not in isbn_keys([identifier[1]]):
                return None, None
        elif "мэттдинниман" not in compact(page):
            return None, None
        match = re.search(r'<div\b[^>]*data-testid="book-description__wrapper"[^>]*>(.*?)</div>', page, re.I | re.S)
        description = plain_description(match[1]) if match else ""
        return (description, "Литрес") if russian_text(description) else (None, None)
    edition = PUBLISHER_EDITIONS.get(book_id)
    if not edition:
        return None, None
    source, url, isbn = edition
    try:
        page = catalogue_html(url)
    except (OSError, HTTPException):
        return None, None
    page_isbns = re.findall(r"(?:[0-9][- ]?){12}[0-9]", page)
    if isbn not in isbn_keys(page_isbns):
        return None, None
    if source == "Азбука":
        match = re.search(r'<div\b[^>]*itemprop="description"[^>]*>(.*?)</div>', page, re.I | re.S)
    else:
        match = re.search(r'<h2\b[^>]*>\s*Аннотация\s*</h2>.*?<div class="text">\s*(.*?)</div>', page, re.I | re.S)
        if not match:
            match = re.search(r'<meta\s+property="og:description"\s+content="([^"]+)"', page, re.I)
    description = plain_description(match[1]) if match else ""
    return (description, source) if russian_text(description) else (None, None)


def boys_and_books_description(url):
    try:
        page = catalogue_html(url)
    except (OSError, HTTPException):
        return None
    match = re.search(r'<div class="product__description-content static-text">\s*(<p>.*?)</div>', page, re.I | re.S)
    description = plain_description(match[1]) if match else ""
    return description if russian_text(description) else None


def rulit_translation(book_id):
    slug, title, surname = RULIT_TRANSLATIONS[book_id]
    url = f"https://www.rulit.me/books/{slug}.html"
    try:
        page = catalogue_html(url)
    except (OSError, HTTPException):
        return None
    headings = re.findall(r"<h2\b[^>]*>(.*?)</h2>", page, re.I | re.S)
    if not any(compact(plain_description(value)) == compact(title) for value in headings):
        return None
    author = re.search(r'Автор:\s*<a\b[^>]*>(.*?)</a>', page, re.I | re.S)
    if not author or surname.casefold() not in plain_description(author[1]).casefold().split():
        return None
    if not re.search(r'Язык:\s*<span\b[^>]*>русский\s*</span>', page, re.I):
        return None
    kind = "fan" if re.search(r'/genre/fan-translation["\']\s+class="post-cat"', page) else "unofficial"
    annotation = re.search(r'<div class="annotation">\s*<h4>Аннотация</h4>(.*?)</div>', page, re.S)
    description = plain_description(annotation[1]) if annotation else None
    return {"title": title, "kind": kind, "url": url, "description": description}


def cover_dimensions(url):
    if urlparse(url).hostname not in {"assets.hardcover.app", "fantlab.ru"}:
        return 0, 0
    request = Request(url, headers={"User-Agent": "PocketLib Hardcover Feed", "Range": "bytes=0-65535"})
    try:
        with urlopen(request, timeout=4) as response:
            data = response.read(65536)
    except (OSError, HTTPException):
        return 0, 0
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if len(data) >= 30 and data[:4] == b"RIFF" and data[8:16] == b"WEBPVP8X":
        return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
    if not data.startswith(b"\xff\xd8"):
        return 0, 0
    offset = 2
    while offset + 9 < len(data) and data[offset] == 255:
        marker = data[offset + 1]
        if marker == 255:
            offset += 1
            continue
        if marker in (192, 193, 194, 195, 197, 198, 199, 201, 202, 203, 205, 206, 207):
            return int.from_bytes(data[offset+7:offset+9], "big"), int.from_bytes(data[offset+5:offset+7], "big")
        length = int.from_bytes(data[offset+2:offset+4], "big")
        if marker in (217, 218) or length < 2:
            break
        offset += 2 + length
    return 0, 0


def better_cover(current, alternatives):
    def resolution(url):
        width, height = cover_dimensions(url)
        if not (0 < width <= 6000 and 0 < height <= 6000 and width * height <= 12000000):
            return 0
        return min(width * 3, height * 2)

    score = resolution(current) if current else 0
    if score >= 1296:
        return current
    for url in list(dict.fromkeys(url for url in alternatives if url and url != current))[:5]:
        candidate = resolution(url)
        # An unreadable current size is not evidence that a small replacement is better.
        if candidate > score and (not current or score or candidate >= 1296):
            current, score = url, candidate
        if score >= 1296:
            break
    return current


def hardcover_russian_editions(book, work):
    titles_by_isbn = {}
    for group in ((work or {}).get("editions_blocks") or {}).values():
        for row in group.get("list") or []:
            title = compact(row.get("name"))
            if title and row.get("lang_code") == "ru":
                for isbn in isbn_keys((row.get("isbn") or "").split(",")):
                    titles_by_isbn.setdefault(isbn, set()).add(title)

    editions = []
    for row in book["editions"]:
        title = compact(row.get("title"))
        if rejected(book.get("id"), isbns(row)) or not title or row.get("id") in REJECTED_HARDCOVER_EDITION_IDS:
            continue
        catalogue_titles = set().union(*(titles_by_isbn.get(isbn, set()) for isbn in isbn_keys(isbns(row))))
        if not catalogue_titles or title in catalogue_titles:
            editions.append(row)
    return editions


# Verified translations also provide useful search terms when catalogues index only Russian.
VERIFIED_LOCAL_TITLES = {
    375699: ("Бесцветный", "Тревор Ной", "9785040906994", "Эксмо"),
    95871: ("Птица за птицей", "Энн Ламотт", None, "МИФ"),
    386744: ("Призрак в Сети. Мемуары величайшего хакера", "Кевин Митник", "9785699582563", "Эксмо"),
    1082663: ("Вкус. Кулинарные мемуары", "Стэнли Туччи", "9785001315421", "Литрес"),
}


def short_title(title):
    return re.split(r":\s+|\s+[—–]\s+", title, maxsplit=1)[0].strip()


def litres_edition(book, numbers, authors):
    import requests
    from publisher_search import get

    known = VERIFIED_LOCAL_TITLES.get(book["id"])
    base = short_title(book["title"])
    if not authors or not base:
        return None
    query = f"{known[0]} {known[1]}" if known else f"{base} {authors[0]}"
    host = "https://api.litres.ru"
    hits = catalogue_json(host, "/foundation/api/search", {"q": query, "types": "text_book", "limit": 5})
    candidates = hits["payload"]["data"]
    if not candidates and not known and len(base.split()) >= 2:
        hits = catalogue_json(host, "/foundation/api/search", {"q": base, "types": "text_book", "limit": 5})
        candidates = hits["payload"]["data"]
    error = None
    for hit in candidates:
        row = hit.get("instance") or {}
        if row.get("language_code") != "ru" or not row.get("title") or row.get("is_draft"):
            continue
        try:
            data = catalogue_json(host, f"/foundation/api/arts/{int(row['id'])}")["payload"]["data"]
        except requests.RequestException as exc:
            if exc.response is None or exc.response.status_code not in (404, 410):
                error = exc
            continue
        if data.get("language_code") != "ru":
            continue
        identifiers = isbn_keys(re.split(r"[,;]", data.get("isbn") or ""))
        author_names = {author_key(p.get("full_name")) for p in data.get("persons", []) if p.get("role") == "author"}
        if known:
            verified = (known[2] in identifiers if known[2] else False) or (
                author_key(known[1]) in author_names and compact(data["title"]) == compact(known[0]))
        else:
            verified = bool(set(numbers).intersection(identifiers))
            path = data.get("url") or ""
            if not verified and re.fullmatch(r"/book/[\w-]+/[\w-]+/", path):
                try:
                    sample = get("https://www.litres.ru" + path + "chitat-onlayn/").text
                except requests.RequestException as exc:
                    if exc.response is None or exc.response.status_code not in (404, 410):
                        error = exc
                    continue
                article = re.search(r"<article\b[^>]*>(.*?)</article>", sample, re.I | re.S)
                if article:
                    text = plain_description(article[1])
                    # Look for the original title and author together in the sample's front matter.
                    front = compact(text[:5000])
                    name = compact(base)
                    pos = front.find(name)
                    verified = pos >= 0 and any(compact(a) in front[max(0,pos-220):pos+len(name)+220] for a in authors)
        if verified:
            return data["title"], identifiers, "Литрес", plain_description(data.get("html_annotation") or "")
    if error:
        raise error


def lookup_with_network_retry(lookup):
    """Give a failed source check one recovery attempt; its normal cache policy then applies."""
    try:
        return lookup()
    except OSError as error:
        from requests.exceptions import ConnectionError as RequestConnectionError, SSLError, Timeout
        cause = error.__cause__ or error
        reason = getattr(cause, "reason", cause)
        response = getattr(cause, "response", None)
        status = getattr(response, "status_code", None) or getattr(cause, "code", None)
        if status is not None:
            if status not in (408, 500, 502, 503, 504):
                raise
            headers = response.headers if response is not None else getattr(cause, "headers", None)
            if headers and headers.get("Retry-After"):
                raise  # Leave a server-requested cooldown to a later scheduled check.
        elif isinstance(reason, SSLError) or not isinstance(reason, (
            TimeoutError, ConnectionError, Timeout, RequestConnectionError, socket.gaierror
        )):
            raise
        time.sleep(10)
    return lookup()


def cached_lookup(record, source, lookup, matched=bool):
    if record is not None and not due(record, source):
        return None
    started = time.monotonic()
    try:
        try:
            result = lookup_with_network_retry(lookup)
        except GoodreadsDeferred:
            if record is not None:
                from publisher_search import goodreads_gate
                mark(record, source, "deferred")
                record["checks"][source]["retry_after"] = time.time() + max(0, goodreads_gate.until - time.monotonic())
            return None
        except CATALOGUE_ERRORS as exc:
            if record is not None:
                mark(record, source, "error")
                cause = exc.__cause__ or exc
                reason = getattr(cause, "reason", cause)
                request_url = getattr(getattr(cause, "request", None), "url", "") or getattr(cause, "url", "")
                record["checks"][source]["detail"] = {
                    "type": type(reason).__name__, "message": str(reason)[:250],
                    "host": urlparse(request_url).hostname,
                    "http": getattr(getattr(cause, "response", None), "status_code", None) or getattr(cause, "code", None),
                }
            return None
        if record is not None:
            mark(record, source, "found" if matched(result) else "not_found")
        return result
    finally:
        if record is not None and source in record.get("checks", {}):
            record["checks"][source]["elapsed_ms"] = round((time.monotonic() - started) * 1000)



def restore_goodreads_pause(archive):
    from publisher_search import goodreads_gate
    delays = [r.get("checks", {}).get("goodreads_editions", {}).get("retry_after", 0)
              for r in archive.values()]
    if any(delays):
        goodreads_gate.until = time.monotonic() + max(0, max(delays) - time.time())


def retry_deferred_goodreads(rows, archive, wait=True):
    from publisher_search import goodreads_edition, goodreads_gate
    pending = [row for row in rows if row.get("edition_status") != "russian_found"
               and archive[row["id"]].get("edition_status") != "russian_found"
               and archive[row["id"]].get("checks", {}).get("goodreads_editions", {}).get("status") == "deferred"]
    if pending and wait:
        time.sleep(max(0, goodreads_gate.until - time.monotonic()))
    for row in pending:
        if goodreads_gate.until > time.monotonic():
            break
        record = archive[row["id"]]
        result = cached_lookup(record, "goodreads_editions",
                               lambda: goodreads_edition(row.get("isbns") or [], row.get("authors") or []))
        if result and not rejected(row["id"], result[1]):
            title, numbers, url = result
            row.update(title=title, russian_isbns=numbers, edition_status="russian_found",
                       edition_source="Goodreads", fallback_source="Goodreads", edition_source_url=url)
            remember(archive, row)


def catalogue_fallback(book, numbers, authors, record=None):
    found = cached_lookup(record, "litres", lambda: litres_edition(book, numbers, authors))
    if found and not rejected(book["id"], found[1]):
        return found
    known = VERIFIED_LOCAL_TITLES.get(book["id"])
    if known:
        return known[0], [known[2]] if known[2] else [], known[3], None
    if not authors:
        return None
    from publisher_search import goodreads_edition, azbooka_edition
    original = book.get("original_title") or book["title"]
    for key, label, lookup in (
        ("goodreads_editions", "Goodreads", lambda: goodreads_edition(numbers, authors)),
        ("azbooka", "Азбука", lambda: azbooka_edition(original, authors)),
    ):
        edition = cached_lookup(record, key, lookup)
        if edition and not rejected(book["id"], edition[1]):
            title, identifiers, url = edition
            if record is not None:
                record["edition_source_url"] = url
            return title, identifiers, label, None
    # Daily charts import the shared text helpers and do not need the weekly dependencies.
    from publisher_search import discover, LABELS

    for stage in ("title", "author"):
        for site in ("eksmo", "rsl", "ast", "corpus"):
            key = site + ("_title_search" if stage == "title" else "_work_search")
            result = cached_lookup(record, key, lambda: discover(site, original, authors[0], stage=stage, isbns=numbers))
            if result and not rejected(book["id"], [result[1]]):
                title, isbn, relation, url = result
                if record is not None:
                    record.update(edition_source_url=url, edition_relation=relation)
                source = "РГБ" if urlparse(url).hostname == "search.rsl.ru" else LABELS[site]
                return title, [isbn], source, None


def storygraph_edition(numbers, title, authors, *, raise_errors=False):
    host = "https://app.thestorygraph.com"
    session = build_opener(HTTPCookieProcessor(CookieJar()))
    def fetch(path, **headers):
        for attempt in range(2):
            try:
                with session.open(Request(host + path, headers={"User-Agent": "PocketLib Hardcover Feed", **headers}), timeout=6) as response:
                    return response.geturl(), response.read(2_000_000).decode("utf8", "replace")
            except HTTPError as error:
                if error.code < 500 or attempt:
                    raise
            except (OSError, HTTPException):
                if attempt:
                    raise
            time.sleep(1)

    book_path = r"/books/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    def plain(value):
        return " ".join(unescape(re.sub(r"<[^>]+>", " ", value)).split())

    def russian_edition(path):
        params = urlencode({"book_id": path.split("/")[-1], "languages[]": "russian", "commit": "Filter"})
        _, result = fetch("/filter-editions?" + params, Referer=host + path + "/editions",
                          Accept="text/javascript, application/javascript",
                          **{"X-Requested-With": "XMLHttpRequest"})
        result = result.replace(r'\"', '"').replace(r"\/", "/").replace(r"\n", " ")
        choices = []
        for pane in re.split(r'id="book_[0-9a-f-]+"', result)[1:]:
            title = re.search(r'<h3\b[^>]*>(?:\s*<span\b[^>]*>\s*</span>)?\s*<a\b[^>]*href="' + book_path + r'"[^>]*>(.*?)</a>', pane, re.S)
            details = plain(pane)
            number = re.search(r"\bISBN/UID:\s*(97[89]\d{10}|\d{9}[\dX])\b", details)
            fmt = re.search(r"\bFormat:\s*(Digital|Hardcover|Paperback)\b", details, re.I)
            if title and number and fmt and re.search(r"\bLanguage:\s*Russian\b", details):
                local_title = plain(title[1])
                if re.search(r"[іїєґүөђћљњџ]|ът\b", local_title, re.I):
                    continue
                choices.append((fmt[1].lower() != "digital", local_title, number[1]))
        if choices:
            _, title, number = min(choices, key=lambda row: row[0])
            return title, [number]

    try:
        # Start a guest session on a public editions page before using the search form.
        # Its book ID is used only for session setup, never as a search result.
        try:
            fetch("/books/27d226e8-2dde-42a2-93d0-f4e523307e97/editions")
        except CATALOGUE_ERRORS:
            pass
        checked = set()
        if title and authors:
            base = short_title(title)
            wanted_authors = {author_key(name) for name in authors}
            for term in dict.fromkeys((title, base)):
                params = urlencode({"search_term": f"{term} {authors[0]}", "turbo_frame": "search_results"})
                _, page = fetch("/search?" + params, Referer=host + "/", **{"Turbo-Frame": "search_results"})
                exact, shorter = [], []
                for path, pane in re.findall(r'<a\b[^>]*href="(' + book_path + r')"[^>]*>(.*?)</a>', page, re.S):
                    fields = re.findall(r"<p\b[^>]*>(.*?)</p>", pane, re.S)
                    if len(fields) < 2 or author_key(plain(fields[1])) not in wanted_authors:
                        continue
                    candidate = plain(fields[0])
                    if compact(candidate) == compact(title):
                        exact.append(path)
                    elif (len(base.split()) >= 2 and
                          not re.search(r"\b(?:book|part|volume|vol|tome)\s*[\divx]+\b|#\d", title + " " + candidate, re.I) and
                          (compact(candidate) == compact(base) or compact(short_title(candidate)) == compact(title))):
                        shorter.append(path)
                matches = exact or (shorter if len(set(shorter)) == 1 else [])
                for path in dict.fromkeys(matches):
                    if path not in checked:
                        checked.add(path)
                        edition = russian_edition(path)
                        if edition:
                            return edition
        for isbn in isbn_keys(numbers)[:2]:
            url, page = fetch("/browse?" + urlencode({"search_term": isbn}))
            paths = ([urlparse(url).path] if re.fullmatch(book_path, urlparse(url).path) else
                     list(dict.fromkeys(re.findall(r'href="(' + book_path + r')"', page)))[:3])
            for path in paths:
                if path in checked:
                    continue
                detail = page if url == host + path else fetch(path)[1]
                if re.search(r"\bISBN/UID:\s*" + isbn + r"\b", plain(detail)):
                    checked.add(path)
                    edition = russian_edition(path)
                    if edition:
                        return edition
    except CATALOGUE_ERRORS:
        if raise_errors:
            raise
    return None


def card(book, previous=None, record=None):
    authors = book_authors(book)
    original_isbns = isbn_keys(isbns(book.get("default_physical_edition")) +
                              isbns(book.get("default_ebook_edition")))
    corrected_edition = CORRECTED_EDITIONS.get(book["id"])
    work = checked_fantlab_work(book, original_isbns, authors, record)
    russian_editions = hardcover_russian_editions(book, work)
    edition = next(iter(russian_editions), None)
    description = book.get("description")
    localized_title = edition["title"] if edition else None
    localized_isbns = isbns(edition)
    localized_cover = cover(edition)
    status = "russian_found" if edition else "unconfirmed"
    edition_source = "Hardcover" if edition else None
    description_source = "Hardcover" if russian_text(description) else None
    fantlab_checked = False
    match = None
    matched_edition_url = None
    if corrected_edition and not edition:
        # Keep the verified edition available if Hardcover has no usable result.
        localized_title, isbn = corrected_edition
        localized_isbns = [isbn]
        status, edition_source = "russian_found", "Фантлаб"
    if not localized_title and not corrected_edition and previous and previous.get("edition_status") == "russian_found":
        localized_title = previous["title"]
        localized_isbns = previous.get("russian_isbns") or []
        localized_cover = previous.get("cover_url") if previous.get("russian_cover") else None
        status, edition_source = "russian_found", previous.get("edition_source") or previous.get("fallback_source")
    if not localized_title:
        storygraph = cached_lookup(record, "storygraph", lambda: storygraph_edition(original_isbns, book["title"], authors, raise_errors=True))
        if storygraph and not rejected(book["id"], storygraph[1]):
            localized_title, localized_isbns = storygraph
            status, edition_source = "russian_found", "The StoryGraph"
    try:
        match = fantlab_russian_edition(work)
        if corrected_edition and work and not description_source and russian_text(work.get("work_description")):
            description, description_source = work["work_description"], "Фантлаб"
        if match:
            if not localized_title:
                localized_title, localized_isbns, localized_cover = match["title"], match["isbns"], match["cover"]
                status, edition_source = "russian_found", "Фантлаб"
                matched_edition_url = match["url"]
            if not description_source and match["description"]:
                description, description_source = match["description"], "Фантлаб"
        elif work and not localized_title:
            fantlab_checked = bool((work.get("editions_info") or {}).get("isbn_list"))
    except CATALOGUE_ERRORS:
        pass
    try:
        if not localized_title:
            library, checked = cached_lookup(record, "open_library", lambda: open_library_russian_edition(
                original_isbns, book["title"], authors), lambda result: bool(result[0])) or (None, False)
            if library:
                localized_title, localized_isbns = library["title"], library["isbns"]
                status, edition_source = "russian_found", "Open Library"
            elif checked and fantlab_checked:
                status = "no_russian_in_catalog"
    except CATALOGUE_ERRORS:
        pass
    publisher_edition = PUBLISHED_RUSSIAN_EDITIONS.get(book["id"])
    if publisher_edition and not localized_title:
        localized_title = publisher_edition[0]
        status, edition_source = "russian_found", "Boys&Books"
    previous = {} if corrected_edition else previous or {}
    if previous.get("edition_status") == "russian_found":
        if not localized_title:
            localized_title = previous["title"]
            edition_source, status = previous.get("edition_source"), "russian_found"
        if not localized_isbns and compact(localized_title) == compact(previous.get("title")):
            localized_isbns = previous.get("russian_isbns") or []
        if not description_source and previous.get("description_language") == "ru" and compact(previous.get("title")) == compact(localized_title) and (not localized_isbns or not previous.get("russian_isbns") or set(localized_isbns).intersection(previous["russian_isbns"])):
            description, description_source = previous.get("description"), previous.get("description_source") or previous.get("edition_source") or previous.get("fallback_source") or "Каталог"
            if description_source == "АСТ" and (description or "").rstrip().endswith(("...", "…")):
                full_description, source = publisher_description(book["id"])
                if full_description and len(full_description) > len(description):
                    description, description_source = full_description, source
    extra_source = False
    if not localized_title:
        extra = catalogue_fallback(book, original_isbns, authors, record)
        if extra:
            extra_source = True
            localized_title, localized_isbns, edition_source, annotation = extra
            status = "russian_found"
            if russian_text(annotation):
                description, description_source = annotation, edition_source
    other_editions = (match or {}).get("editions") or []
    if localized_title and not description_source:
        numbers = localized_isbns
        numbers = isbn_keys(numbers)[:16]
        if publisher_edition:
            description_from_publisher, publisher = boys_and_books_description(publisher_edition[1]), "Boys&Books"
        else:
            description_from_publisher, publisher = publisher_description(book["id"])
        if description_from_publisher:
            description, description_source = description_from_publisher, publisher
        elif numbers:
            try:
                found = open_library_description(numbers)
            except CATALOGUE_ERRORS:
                found = None
            if found:
                description, description_source = found, "Open Library"
            else:
                found = labirint_description(numbers[:8])
                if found:
                    description, description_source = found, "Лабиринт"
    if status == "russian_found" and not description_source:
        description = None
    if localized_title and book["id"] in VERIFIED_COVERS and (not corrected_edition or not edition):
        localized_cover = VERIFIED_COVERS[book["id"]]
    elif localized_title:
        previous_cover = previous.get("cover_url") if previous.get("russian_cover") else None
        other_editions = sorted(other_editions, key=lambda row: (
            not bool(set(isbn_keys((row.get("isbn") or "").split(","))) & set(isbn_keys(localized_isbns))),
            compact(row.get("name")) != compact(localized_title),
        ))
        preferred_cover = FANTLAB_COVERS.get(book["id"])
        alternatives = [cover(row) for row in russian_editions]
        if preferred_cover:
            alternatives.insert(0, f"https://fantlab.ru/images/editions/big/{preferred_cover}")
        alternatives.extend(fantlab_cover(row) for row in other_editions)
        localized_cover = previous_cover or better_cover(localized_cover, [localized_cover, *alternatives])
    if status == "unconfirmed":
        description = None
    translation = None
    if not localized_title and book["id"] in RULIT_TRANSLATIONS:
        translation = rulit_translation(book["id"])
        if not translation and previous.get("translation_kind") and previous.get("translation_url"):
            translation = {"title": previous["title"], "kind": previous["translation_kind"],
                           "url": previous["translation_url"], "description": previous.get("description")}
        if translation and russian_text(translation["description"]):
            description, description_source = translation["description"], "RuLit"
    return {
        "id": book["id"],
        "url": "https://hardcover.app/books/" + book["slug"],
        "title": localized_title or (translation or {}).get("title") or book["title"],
        "original_title": book["title"],
        "authors": list(dict.fromkeys(authors)),
        "published": book.get("release_date"),
        "rating": book.get("rating"),
        "rating_count": book.get("ratings_count"),
        "isbns": original_isbns,
        "russian_edition_id": edition["id"] if edition else previous.get("russian_edition_id"),
        "russian_isbns": localized_isbns,
        "cover_url": localized_cover or (cover(book) if status != "unconfirmed" else None),
        "russian_cover": bool(localized_cover),
        "edition_status": status,
        "edition_relation": (record or {}).get("edition_relation") if extra_source else None,
        "edition_source_url": (record or {}).get("edition_source_url") if extra_source else matched_edition_url,
        "translation_kind": (translation or {}).get("kind"),
        "translation_url": (translation or {}).get("url"),
        "edition_source": edition_source,
        "description_source": description_source,
        "description": description,
        "description_language": "ru" if russian_text(description) else None,
    }


def chart_card(book, record):
    confirmed = record.get("edition_status") == "russian_found"
    corrected = CORRECTED_EDITIONS.get(book["id"])
    same = not corrected or compact(corrected[0]) == compact(record.get("title"))
    if confirmed and same:
        # Fill available Hardcover metadata from this week's work response without external requests.
        edition = next((ed for ed in hardcover_russian_editions(book, None)
                        if compact(ed.get("title")) == compact(record["title"])), {})
        if not record.get("russian_isbns") and isbns(edition):
            record["russian_isbns"] = isbns(edition)
        if not record.get("russian_cover") and cover(edition):
            record.update(cover_url=cover(edition), russian_cover=True)
        if not record.get("description") and russian_text(book.get("description")):
            record.update(description=book["description"], description_source="Hardcover", description_language="ru")
        if record.get("russian_isbns") or (record.get("russian_cover") and record.get("description_language") == "ru") or not due(record, "metadata"):
            return {
                "id": book["id"], "url": "https://hardcover.app/books/" + book["slug"],
                "original_title": book["title"], "authors": book_authors(book), "published": book.get("release_date"),
                "rating": book.get("rating"), "rating_count": book.get("ratings_count"),
                "isbns": isbn_keys(isbns(book.get("default_physical_edition")) + isbns(book.get("default_ebook_edition"))),
                "cover_url": record.get("cover_url") or cover(book),
                **{k: record.get(k) for k in ("title", "edition_status", "russian_edition_id", "russian_cover",
                                               "description", "description_source", "description_language",
                                               "edition_source_url", "translation_url", "translation_kind", "edition_relation", "collection_title")},
                "edition_source": record.get("edition_source") or record.get("fallback_source"),
                "russian_isbns": record.get("russian_isbns") or [],
            }
    result = card(book, record, record)
    if record.get("title") == result.get("title") and record.get("edition_source_url"):
        result["edition_source_url"] = record["edition_source_url"]
    if result["edition_status"] == "russian_found":
        mark(record, "metadata", "found" if result["russian_cover"] and result.get("description_language") == "ru"
             else "not_found")
    return result


def main():
    # Resolve the language identifier from Hardcover's own catalogue.
    lists = graphql('''{
      month: books_trending(duration: month, limit: 30) { ids error }
      year: books_trending(duration: one_year, limit: 100) { ids error }
      languages(where: {language: {_eq: "Russian"}}) { id }
    }''')
    languages = lists["languages"]
    if len(languages) != 1:
        raise ValueError("Could not resolve the Russian language in Hardcover")
    for period, expected in (("month", 30), ("year", 100)):
        chart = lists[period]
        if chart["error"] or len(chart["ids"] or []) != expected or len(set(chart["ids"])) != expected:
            raise ValueError(f"Hardcover did not return a complete {period} chart")

    ids = list(dict.fromkeys(lists["month"]["ids"] + lists["year"]["ids"]))
    books = {}
    for offset in range(0, len(ids), 25):
        batch = graphql(BOOKS, {"ids": ids[offset:offset + 25], "russian": languages[0]["id"]})
        books.update({book["id"]: book for book in batch["books"]})
    if any(book_id not in books or not books[book_id].get("title") or
           not books[book_id].get("slug") for book_id in ids):
        raise ValueError("Hardcover returned incomplete book records")

    archive = load_archive()
    restore_goodreads_pause(archive)
    already_archived = set(archive)
    previous_cards = []
    for period in ("year", "month"):
        path = Path(f"hardcover-{period}.json")
        if path.exists():
            for row in json.loads(path.read_text(encoding="utf-8"))["books"]:
                previous_cards.append(row)
                if row["id"] not in already_archived:
                    remember(archive, row)

    def build(book_id):
        book = books[book_id]
        record = archive.setdefault(book_id, {"id": book_id})
        result = chart_card(book, record)
        remember(archive, result)
        return result

    with ThreadPoolExecutor(max_workers=4) as workers:
        cards = dict(zip(ids, workers.map(build, ids)))
    retry_deferred_goodreads(cards.values(), archive)
    save_archive(archive)
    from chart_feedback import enrich_charts
    enrich_charts(cards.values(), previous_cards)

    for period in ("month", "year"):
        data = {
            "schema_version": 1,
            "source": "Hardcover",
            "period": period,
            "books": [dict(cards[book_id], rank=rank)
                      for rank, book_id in enumerate(lists[period]["ids"], 1)],
        }
        path = Path(f"hardcover-{period}.json")
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        if not path.exists() or path.read_text(encoding="utf-8") != payload:
            path.write_text(payload, encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except HTTPError as error:
        sys.exit(f"Hardcover HTTP {error.code}")
    except (URLError, ValueError, KeyError, TimeoutError) as error:
        sys.exit(f"Hardcover refresh failed: {error}")
