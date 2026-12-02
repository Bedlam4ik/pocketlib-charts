"""Look up metadata of one selected Russian edition. Never search for a download."""

import json
import re
import time
from collections import defaultdict
from difflib import SequenceMatcher
from io import BytesIO
from threading import BoundedSemaphore, Lock
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from PIL import Image
from requests import RequestException
from text_unidecode import unidecode

from publisher_search import norm, session, valid_isbn


def number(value):
    isbn = re.sub(r"[-\s]", "", value or "").upper()
    if not valid_isbn(isbn):
        return ""
    if len(isbn) == 10:
        start = "978" + isbn[:9]
        return start + str(-sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(start)) % 10)
    return isbn


locks = defaultdict(lambda: BoundedSemaphore(3))
lock = Lock()
paused_until = {}


def fetch(url, **kwargs):
    host = urlsplit(url).hostname
    with lock:
        gate = locks[host]
    with gate:
        with lock:
            if paused_until.get(host, 0) > time.monotonic():
                raise RequestException(f"{host}: source temporarily paused")
        response = session().get(url, timeout=(6, 14), **kwargs)
        if response.status_code in (403, 429):
            wait = response.headers.get("Retry-After", "")
            delay = max(60, int(wait)) if wait.isdecimal() else 300
            with lock:
                paused_until[host] = time.monotonic() + delay
        response.raise_for_status()
        return response


def page(response):
    html = (
        response.text if "charset=" in response.headers.get("Content-Type", "").lower() else response.content
    )
    return BeautifulSoup(html, "html.parser")


def meta(doc, key):
    tag = doc.find("meta", property=key)
    return tag.get("content", "") if tag else ""


def author_tokens(value):
    # Initials can be printed on either side of a surname.
    value = norm(unidecode(value)).replace("dzh", "j").replace("kh", "h")
    return value.split()


def author_matches(authors, credit):
    words = author_tokens(credit)
    for name in authors:
        parts = author_tokens(name)
        if not parts:
            continue
        # A type-set name can be in either order. Allow transliteration differences
        # in a surname and require a second matching initial when available.
        surnames = {parts[-1]}
        if "," in name or "  " in name or (len(parts) == 2 and len(parts[-1]) == 1):
            surnames.add(parts[0])
        for surname in surnames:
            for pos, word in enumerate(words):
                if word != surname and (
                    min(len(word), len(surname)) < 4 or SequenceMatcher(None, word, surname).ratio() < 0.80
                ):
                    continue
                if len(parts) == 1 or any(
                    other.startswith(part[0])
                    for j, other in enumerate(words)
                    if j != pos
                    for part in parts
                    if part != surname
                ):
                    return True
    return False


def title_matches(wanted, found):
    def normalized(title):
        digits = {"один":"1","два":"2","три":"3","четыре":"4","пять":"5","шесть":"6","семь":"7","восемь":"8","девять":"9","десять":"10"}
        title = re.sub(r"\bномер\s+(" + "|".join(digits) + r")\b", lambda m: digits[m[1].lower()], title, flags=re.I)
        return norm(re.sub(r"(?:№|\bномер|\bNo\.?)\s*(?=\d)", " ", title, flags=re.I))

    expected, actual = normalized(wanted), normalized(found)
    illustrated = re.fullmatch(r"(.+?)\s+с иллюстрациями\s+([А-ЯЁ][а-яё-]+(?:\s+[А-ЯЁ][а-яё-]+){1,2})", found)
    if illustrated and normalized(illustrated[1]) == expected:
        return True
    if not expected or not actual:
        return False
    if expected == actual:
        return True
    # Accept a matching main title with differing subtitle, but never discard
    # a numbered volume, companion, collection or adaptation qualifier.
    qualifiers = r"\b(?:том|книга|часть|сборник|антология|сценарий|пересказ|саммари)\b"
    if re.search(qualifiers, expected + " " + actual):
        return False
    main = lambda title: norm(re.split(r"[:(\[]|\.\s", title, maxsplit=1)[0])
    return main(wanted) == main(found) and len(main(found)) >= 5


def description(value):
    value = BeautifulSoup(value or "", "html.parser").get_text(" ", strip=True)
    value = re.sub(r"^НЕЗАКОННОЕ ПОТРЕБЛЕНИЕ[^.]+ОТВЕТСТВЕННОСТЬ\.\s*", "", value)
    letters = [c for c in value if c.isalpha()]
    ru = len(re.findall(r"[а-яё]", value, re.IGNORECASE))
    if ru < 25 or ru * 2 < len(letters) or re.match(r"купить книгу|читать онлайн", value, re.IGNORECASE):
        return ""
    return value


def collection_only(row, annotation):
    anthology = re.search(
        r"в (?:этот )?(?:сборник|сборник также) (?:вошли|включены)|в книгу вошл[аи].{0,140}(?:и рассказы|а также)"
        r"|в (?:данное |настоящее |это )?издание вошли(?:,? помимо| (?:две|три|четыре|пять) (?:книги|книг|романа|романов|повести))"
        r"|(?:два романа|две повести|три романа)[^.]{0,60}под одной обложкой",
        annotation or "",
        re.IGNORECASE,
    )
    collection_work = re.search(
        r"сборник|антология|collection|stories|anthology|quartet|omnibus|complete trilogy|тетралогия|трилогия",
        row["title"] + " " + (row.get("original_title") or ""),
        re.IGNORECASE,
    )
    return bool(anthology and not collection_work)


def collect(row, isbn, url, title, author, annotation, artwork, needed):
    if (
        not title_matches(row["title"], title)
        or not author_matches(row["authors"], author)
        or collection_only(row, annotation)
    ):
        return {"status": "review", "url": url, "title": title, "credit": author}
    result = {"url": url, "status": "matched", "title": title, "credit": author}
    if "description" in needed and (desc := description(annotation)):
        result["description"] = desc
    if (
        "cover" in needed
        and artwork
        and not re.search("placeholder|nocover|no.cover|noimage", artwork, re.IGNORECASE)
    ):
        image = urljoin(url, artwork)
        try:
            with Image.open(BytesIO(fetch(image).content)) as im:
                if im.width >= 48 and im.height >= 64:
                    im.verify()
                    result["cover"] = image
        except (OSError, ValueError, RequestException) as exc:
            result["status"] = "error"
            result["detail"] = str(exc)[:180]
    return result


def publisher(site, row, isbn, needed):
    if site == "fantlab":
        from fantlab_isbn import lookup
        return lookup(row, isbn, needed)
    if site == "azbooka":
        hits = fetch("https://api.azbooka.ru/api/v3/search/books", params={"q": isbn}).json()["items"]
        for hit in hits[:4]:
            url = "https://azbooka.ru/books/" + hit["slug"]
            doc = page(fetch(url))
            data = next(
                (
                    s.string
                    for s in doc.select("script")
                    if (s.string or "").strip().startswith("window.__INITIAL_DATA__")
                ),
                None,
            )
            if not data:
                raise ValueError("Azbooka book state missing")
            state = json.JSONDecoder().raw_decode(data.split("=", 1)[1].lstrip())[0]
            book = state["bookCard"]["bookExtend"]["data"]["book"]
            if number(book.get("isbn")) == isbn:
                credits = " ".join(
                    str(a.get(k) or "") for a in book.get("authors", []) for k in ("name", "native")
                )
                return collect(
                    row, isbn, url, book["name"], credits, book.get("text"), meta(doc, "og:image"), needed
                )
        return {"status": "not_found"}
    host = "https://" + site + ".ru"
    query = isbn
    if site == "ast" and isbn.startswith("978517"):
        query = f"978-5-17-{isbn[6:-1]}-{isbn[-1]}"
    if site == "ast" and isbn.startswith("9785271"):
        query = f"978-5-271-{isbn[7:-1]}-{isbn[-1]}"
    response = fetch(host + "/search/", params={"q": query})
    doc = page(response)
    if re.match(r"/(?:e?book)/", urlsplit(response.url).path):
        links = [response.url]
    else:
        selector = ".search-results .card a[href]" if site == "ast" else ".books__item a[href]"
        words = set(norm(row["title"]).split())
        links = [
            urljoin(host, a["href"])
            for a in doc.select(selector)
            if re.match(r"^/(?:e?book)/[\w-]+/", a["href"])
            and any(len(w) > 2 for w in words.intersection(norm(a.get_text(" ", strip=True)).split()))
        ]
    for url in list(dict.fromkeys(links))[:3]:
        detail = doc if url == response.url else page(fetch(url))
        codes = [meta(detail, "books:isbn"), meta(detail, "og:book:isbn")]
        codes += re.findall(r"ISBN\s*:?\s*(97[89](?:[-\s]?\d){10})", meta(detail, "og:title"), re.IGNORECASE)
        if isbn not in {number(c) for c in codes}:
            continue
        heading = detail.select_one("h1")
        if not heading:
            raise ValueError("Publisher title missing")
        title = heading.get_text(" ", strip=True)
        if site == "ast":
            section = next(
                (
                    h.find_parent("section")
                    for h in detail.select("h2")
                    if h.get_text(strip=True) == "Аннотация"
                ),
                None,
            )
            desc = section.select_one(".drop-list__content-body") if section else None
            credit = meta(detail, "books:author")
        else:
            desc = detail.select_one(".book-page__card-description-text")
            by = detail.select(".book-page__card a[href*='/authors/']")
            credit = " ".join(a.get_text(" ", strip=True) for a in by)
            if not credit:
                credit = meta(detail, "og:title").partition(title)[2].split(" - ")[0]
        return collect(
            row,
            isbn,
            url,
            title,
            credit,
            desc.get_text(" ", strip=True) if desc else "",
            meta(detail, "og:image"),
            needed,
        )
    return {"status": "not_found"}


def google_index(numbers):
    response = fetch(
        "https://books.google.com/books",
        params={"jscmd": "viewapi", "bibkeys": ",".join("ISBN:" + n for n in numbers)},
    )
    raw = response.text.partition("=")[2].strip().rstrip(";")
    data = json.loads(raw)
    return {n: data.get("ISBN:" + n) for n in numbers}


def google(row, isbn, hit, needed):
    if not hit:
        return {"status": "not_found"}
    response = fetch(hit["info_url"], params={"hl": "ru"})
    doc = page(response)
    table = {}
    for tr in doc.select("tr"):
        cells = tr.find_all("td", recursive=False)
        if len(cells) == 2:
            table[cells[0].get_text(strip=True)] = cells[1].get_text(" ", strip=True)
    codes = re.findall(r"(?<!\d)(?:97[89]\d{10}|\d{9}[\dX])(?!\d)", table.get("ISBN", ""))
    if isbn not in {number(c) for c in codes}:
        return {"status": "review", "url": response.url, "detail": "detail ISBN differs or missing"}
    heading = doc.select_one("h1") or doc.find("meta", attrs={"name": "title"})
    title = (heading.get("content") or heading.get_text(" ", strip=True)) if heading else ""
    by = table.get("Автор") or table.get("Авторы") or table.get("Author") or table.get("Authors") or ""
    if not by and doc.title:
        by = " ".join(doc.title.get_text(strip=True).split(" - ")[1:-1])
    node = doc.select_one("#synopsistext, #book_summary")
    return collect(
        row,
        isbn,
        response.url,
        title,
        by,
        node.get_text(" ", strip=True) if node else "",
        hit.get("thumbnail_url"),
        needed,
    )
