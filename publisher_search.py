"""Discover Russian text editions from independent work and author metadata."""
import json
import sqlite3
import zlib
from pathlib import Path
from contextlib import closing
from itertools import islice
import re
import time
from functools import lru_cache
from threading import Lock, get_ident, local
from urllib.parse import urljoin, urlsplit
from html import unescape

import requests
from bs4 import BeautifulSoup
from edition_archive import GoodreadsDeferred

UA = {"User-Agent": "PocketLib/1.0 (https://github.com/Bedlam4ik/pocketlib-charts)"}
_sessions = local()

SITES = {
    "eksmo": ("https://eksmo.ru", "/search/", "q", r"/(?:book|ebook)/[\w-]+-ITDA?\d+/"),
    "ast": ("https://ast.ru", "/search/", "q", r"/book/[\w-]+-\d+/"),
    "corpus": ("https://www.corpus.ru", "/search_results/", "params[search_text]", r"/products/[\w-]+\.htm"),
    "rsl": ("https://search.rsl.ru", "/ru/search", "search", r"/ru/record/\d+"),
}
LABELS = {"eksmo": "Эксмо", "ast": "АСТ", "corpus": "Corpus", "rsl": "РГБ"}


def session():
    if not hasattr(_sessions, "client"):
        _sessions.client = requests.Session()
        _sessions.client.headers.update(UA)
    return _sessions.client


def request(method, url, **kwargs):
    # POST here is the library's read-only search form.
    for attempt in range(2):
        try:
            timeout = (10, 25) if urlsplit(url).hostname == "search.rsl.ru" else (5, 12)
            response = session().request(method, url, timeout=timeout, **kwargs)
        except (requests.Timeout, requests.ConnectionError):
            if attempt:
                raise
            time.sleep(1)
            continue
        if not attempt and response.status_code in (429, 502, 503, 504):
            delay = response.headers.get("Retry-After", "1")
            if delay.isdigit() and int(delay) <= 5:
                time.sleep(int(delay))
                continue
        response.raise_for_status()
        # Requests defaults text/html without charset to Latin-1, even on UTF-8 sites.
        if (response.encoding or "").lower() in ("", "iso-8859-1"):
            try:
                response.content.decode("utf-8")
                response.encoding = "utf-8"
            except UnicodeDecodeError:
                pass
        return response


def get(url, **kwargs):
    return request("GET", url, **kwargs)


def soup(html):
    return BeautifulSoup(html, "html.parser")


def norm(s):
    return " ".join(re.findall(r"[^\W_]+", s.casefold().replace("ё", "е")))


def same_name(a, b):
    return sorted(norm(a).split()) == sorted(norm(b).split()) and len(norm(a).split()) >= 2


def author_queries(credit):
    variants = []
    for name in credit.split(";"):
        name = name.strip()
        # Catalogue exports use comma or a doubled space for inverted credits.
        parts = re.split(r",\s*|\s{2,}", name, maxsplit=1)
        if len(parts) == 2 and not re.fullmatch(r"(?:Jr|Sr)\.?", parts[1], re.I):
            name = " ".join(reversed(parts))
        if len(norm(name).split()) < 2:
            continue
        variants.append(name)
        variants.append(re.sub(r",?\s+(?:Jr|Sr)\.?$", "", name, flags=re.I))
    return list(dict.fromkeys(variants))


@lru_cache(maxsize=512)
def russian_query(value):
    """Translate a short search term; the result alone is never edition evidence."""
    if not re.search("[a-z]", value, re.I) or len(value.encode("utf8")) > 500:
        return ""
    payload = get("https://api.mymemory.translated.net/get",
                  params={"q": value, "langpair": "en|ru"}).json()
    if str(payload.get("responseStatus")) != "200" or payload.get("quotaFinished"):
        raise ValueError("MyMemory: translation unavailable")
    result = unescape(payload["responseData"]["translatedText"]).strip()
    if re.search("[А-Яа-яЁё]", result):
        return result
    return ""


def translated_author_edition(site, title, author, titles, names):
    if not re.search("[A-Za-z]", title) or not author.strip():
        return
    local_name = next((n for n in names if re.search("[А-Яа-яЁё]", n)), "") or russian_query(author)
    if len(norm(local_name).split()) < 2:
        return
    local_title = next((t for t in titles if re.search("[А-Яа-яЁё]", t)), "") or russian_query(base(title))
    if not local_title:
        return
    credits = [*names, local_name]
    seen = set()
    for query in dict.fromkeys((local_name, local_title)):
        for url in results(site, query, credits, by_author=query == local_name):
            if url in seen:
                continue
            if len(seen) >= 20:
                return
            seen.add(url)
            candidate = detail(site, get(url).text, [local_title], credits)
            if not candidate:
                continue
            name, isbn, _ = candidate
            for record in isbn_records(isbn, credits):
                html = card_html("rsl", record)
                confirmed = detail("rsl", html, [local_title], credits)
                if confirmed and confirmed[1] == isbn:
                    doc = soup(html)
                    translated = ("eng" in marc(doc, {"041"}, {"h"}) or any(
                        re.search(r"пер(?:евод|\.)?\s+с\s+англ", field, re.I)
                        for field in marc(doc, {"245"}, {"c"})))
                    if translated:
                        return name, isbn, "title", url


def base(title):
    return re.split(r":\s|\s[—–]\s", title, maxsplit=1)[0].strip()


def goodreads_book(response):
    if response.status_code != 200:
        raise requests.HTTPError(f"Goodreads returned HTTP {response.status_code} without a book page",
                                 response=response, request=response.request)
    book_id = re.match(r"/book/show/(\d+)", urlsplit(response.url).path)
    if not book_id:
        if not soup(response.text).select_one("title"):
            raise ValueError("Goodreads search returned no page")
        return None
    data = soup(response.text).select_one("script#__NEXT_DATA__")
    if not data:
        raise ValueError("Goodreads book page missing edition metadata")
    state = json.loads(data.string)["props"]["pageProps"]["apolloState"]
    book = next((v for v in state.values() if v.get("__typename") == "Book"
                 and str(v.get("legacyId")) == book_id[1]), None)
    if not book:
        raise ValueError("Goodreads missing current book")
    work = state[book["work"]["__ref"]]
    author = state[book["primaryContributorEdge"]["node"]["__ref"]]
    return book, work["legacyId"], author["name"]


class GoodreadsChallenge(GoodreadsDeferred):
    pass

class GoodreadsGate:
    def __init__(self, cooldown=300):
        self.cooldown = cooldown
        self.until = 0
        self.lock = Lock()
        self.probing = None

    def run(self, lookup):
        with self.lock:
            if self.probing or time.monotonic() < self.until:
                raise GoodreadsDeferred()
            probe = bool(self.until)
            deadline = self.until
            if probe:
                self.probing = get_ident()
        try:
            result = lookup()
        except Exception as exc:
            with self.lock:
                if probe or isinstance(exc, GoodreadsChallenge):
                    self.until = time.monotonic() + self.cooldown
                if probe:
                    self.probing = None
            if probe and not isinstance(exc, GoodreadsDeferred):
                raise GoodreadsDeferred() from exc
            raise
        if probe:
            with self.lock:
                if self.until == deadline:
                    self.until = 0
                self.probing = None
        return result


goodreads_gate = GoodreadsGate()


def goodreads_get(url, **kwargs):
    # An in-flight lookup must also stop before its next editions/detail request.
    with goodreads_gate.lock:
        if goodreads_gate.until and goodreads_gate.probing != get_ident():
            raise GoodreadsDeferred()
    response = get(url, **kwargs)
    if response.status_code == 202 and response.headers.get("x-amzn-waf-action", "").lower() == "challenge":
        raise GoodreadsChallenge()
    return response


def goodreads_edition(numbers, authors):
    if numbers and authors:
        return goodreads_gate.run(lambda: _goodreads_edition(numbers, authors))


def _goodreads_edition(numbers, authors):
    host = "https://www.goodreads.com"
    for number in numbers[:3]:
        original = goodreads_book(goodreads_get(host + "/search", params={"q": number}))
        if not original:
            continue
        book, work_id, author = original
        metadata = book["details"]
        if not {metadata.get("isbn13"), metadata.get("isbn")} & set(numbers):
            continue
        if not any(same_name(author, name) for name in authors):
            if not authors or not any(same_name(author, n) for n in identities(book["title"], authors[0])[1]):
                continue
        page = goodreads_get(f"{host}/work/editions/{int(work_id)}", params={"filter_by_language": "rus"})
        listing = soup(page.text)
        if not listing.select_one('select[name="filter_by_language"]'):
            raise ValueError("Goodreads missing editions list")
        for card in listing.select(".elementList")[:8]:
            language = next((x.find_next_sibling() for x in card.select(".dataTitle")
                             if text(x) == "Edition language:"), None)
            if text(language) != "Russian":
                continue
            link = card.select_one("a.bookTitle[href]")
            if not link:
                continue
            path = urlsplit(link["href"]).path
            if not re.match(r"^/book/show/\d+", path):
                continue
            edition = goodreads_book(goodreads_get(host + path))
            if not edition:
                continue
            local, local_work, _ = edition
            fields = local["details"]
            title = local.get("title") or ""
            if (local_work != work_id or (fields.get("language") or {}).get("name") != "Russian"
                    or not re.search("[А-Яа-яЁё]", title) or re.search("[іїєґ]", title, re.I)
                    or not fields.get("format") or re.search(r"audio|cassette|компакт.диск", fields["format"], re.I)):
                continue
            isbns = [str(n) for n in (fields.get("isbn13"), fields.get("isbn")) if n and valid_isbn(str(n))]
            if isbns or (fields.get("publisher") and fields.get("publicationTime")):
                return title, isbns, host + path
        break


def valid_isbn(isbn):
    if re.fullmatch(r"97[89]\d{10}", isbn):
        return sum(int(v)*(3 if i%2 else 1) for i,v in enumerate(isbn)) % 10 == 0
    return bool(re.fullmatch(r"\d{9}[\dX]", isbn)) and sum(
        (10 if v == "X" else int(v))*(10-i) for i,v in enumerate(isbn)) % 11 == 0


def azbooka_edition(title, authors):
    listing = get("https://api.azbooka.ru/api/v3/search/books", params={"q": base(title)}).json()
    for item in listing["items"][:5]:
        slug = item.get("slug") or ""
        if not re.fullmatch(r"[\w-]+", slug):
            continue
        url = "https://azbooka.ru/books/" + slug
        page = soup(get(url).text)
        script = next((s.string for s in page.select("script") if
                       (s.string or "").strip().startswith("window.__INITIAL_DATA__ =")), None)
        if not script:
            raise ValueError("Azbooka missing edition metadata")
        state = json.JSONDecoder().raw_decode(script.split("=", 1)[1].lstrip())[0]
        book = state["bookCard"]["bookExtend"]["data"]["book"]
        native = book.get("nativename") or ""
        isbn = re.sub(r"[-\s]", "", book.get("isbn") or "")
        if (norm(native) in {norm(title), norm(base(title))} and valid_isbn(isbn)
                and re.search("[А-Яа-яЁё]", book.get("name") or "") and book.get("translators")
                and any(same_name(a, person.get("native") or "") for person in book.get("authors") or [] for a in authors)):
            return book["name"], [isbn], url


def values(entity, prop):
    return [c["mainsnak"]["datavalue"]["value"] for c in entity.get("claims", {}).get(prop, [])
            if c["mainsnak"].get("snaktype") == "value"]


@lru_cache(maxsize=256)
def identities(title, author):
    """Names from linked work records only. A volume never inherits its series' titles."""
    main = base(title)
    part = bool(re.search(r"\b(?i:vol(?:ume)?\.?|part|book)\s+(?:\d+|[IVXLCDM]+)\b|\b(?:II|III|IV)\b", title)) or title.count(":") > 1
    titles = [title] if part else list(dict.fromkeys((main, title)))
    names = [author]
    # The title of a Wikipedia article alone is ambiguous; verify Wikidata authorship.
    surname = author.split()[-1]
    pages = [author, main, main+" (book)", main+" (memoir)", main+" (autobiography)",
             main+" ("+surname+")", main+" ("+surname+" book)", main.removeprefix("The ")+" ("+surname+")"]
    result = get("https://en.wikipedia.org/w/api.php", params=dict(action="query", titles="|".join(pages),
                 redirects=1, prop="pageprops", ppprop="wikibase_item", format="json")).json()["query"]
    redirects = {x["from"]: x["to"] for x in result.get("redirects", [])+result.get("normalized", [])}
    qids = {x["title"]: x.get("pageprops", {}).get("wikibase_item") for x in result["pages"].values()}
    section_redirects = {x["from"] for x in result.get("redirects", []) if x.get("tofragment")}
    def entity_id(name):
        for _ in range(4):
            if name in section_redirects:
                return None
            name = redirects.get(name, name)
        return qids.get(name)
    author_id = entity_id(author)
    ids = [x for x in qids.values() if x]
    if not ids:
        return titles, names
    entities = get("https://www.wikidata.org/w/api.php", params=dict(action="wbgetentities", ids="|".join(ids),
                   languages="en|ru", props="labels|aliases|claims", format="json")).json()["entities"]
    def labels(e, lang):
        return [x["value"] for x in [e.get("labels", {}).get(lang), *e.get("aliases", {}).get(lang, [])] if x]
    person = entities.get(author_id, {})
    if any(x.get("id") == "Q5" for x in values(person, "P31")):
        names.extend(labels(person, "ru"))
        names.extend(labels(person, "en"))
    work_ids = {entity_id(page) for page in pages[1:]}
    for qid, work in entities.items():
        if qid not in work_ids or any(v.get("id") == "Q277759" for v in values(work, "P31")):
            continue
        if part or not author_id or not any(x.get("id") == author_id for x in values(work, "P50")):
            continue
        for lang in ("en","ru"):
            titles.extend(labels(work, lang))
        titles.extend(v["text"] for v in values(work, "P1476") if isinstance(v, dict) and v.get("text"))
    return list(dict.fromkeys(titles)), list(dict.fromkeys(names))


def links(site, html, names=(), author_page=False):
    host, _, _, pattern = SITES[site]
    out = []
    doc = soup(html)
    selector = {"eksmo": ".books__item a[href]", "ast": ".card a[href]"}.get(site, "a[href]")
    for a in doc.select("a[href]" if author_page else selector):
        if site == "eksmo" and names:
            card = a.find_parent(class_="books__item")
            credit = card.select_one(".book__author") if card else None
            if credit and not any(same_name(text(credit), n) for n in names):
                continue
        u = urlsplit(urljoin(host, a["href"]))
        if u.netloc == urlsplit(host).netloc and re.fullmatch(pattern, u.path):
            out.append(host + u.path)
    return list(dict.fromkeys(out))


def author_links(site, html, names):
    host = SITES[site][0]
    for a in soup(html).select('a[href*="/authors/"]'):
        u = urlsplit(urljoin(host, a["href"]))
        if (u.netloc == urlsplit(host).netloc and re.fullmatch(r"/authors/[\w.-]+/?", u.path)
                and any(same_name(text(a), n) for n in names)):
            yield host + u.path


def results(site, query, names, by_author=False):
    host, path, param, _ = SITES[site]
    if site != "rsl":
        response = get(host+path, params={param: query})
        if by_author:
            for url in list(dict.fromkeys(author_links(site, response.text, names)))[:1]:
                try:
                    page = get(url)
                except requests.RequestException as exc:
                    yield from links(site, response.text, names)
                    if not isinstance(exc, requests.HTTPError) or exc.response.status_code not in (404, 410):
                        raise
                    return
                # Publisher author pages include out-of-print books omitted from search.
                yield from links(site, page.text, author_page=True)
        yield from links(site, response.text, names)
        return
    for page in range(1, 3 if by_author else 2):
        for attempt in range(2):
            if not hasattr(_sessions, "rsl_token"):
                start = get(host+path)
                token = soup(start.text).select_one('meta[name="csrf-token"]')
                if not token:
                    raise ValueError("RSL: missing search form")
                _sessions.rsl_token = token["content"]
            try:
                reply = request("POST", host+"/site/ajax-search?language=ru",
                                headers={"Referer": host+path, "X-Requested-With": "XMLHttpRequest"},
                                data={"_csrf": _sessions.rsl_token, "SearchFilterForm[search]": query,
                                      "SearchFilterForm[languages][]": "570", "SearchFilterForm[page]": page})
                break
            except requests.HTTPError as exc:
                if exc.response.status_code != 400 or attempt:
                    raise
                del _sessions.rsl_token
        payload = reply.json()
        yield from links(site, payload["content"])
        if int(payload.get("MaxPage") or 0) <= page:
            break


def text(node):
    return node.get_text(" ", strip=True) if node else ""


def marc(doc, tags, fields):
    out = []
    for tr in doc.select("#marc-rec tr"):
        cells = tr.select("td")
        if len(cells) == 2 and text(cells[0]) in tags:
            out.extend(v.strip() for k,v in re.findall(r"\$(\w)\s+([^$]+)",text(cells[1])) if k in fields)
    return out


RSL_CACHE = Path(".rsl-cache/cards.sqlite3")


def card_db():
    RSL_CACHE.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(RSL_CACHE, timeout=30)
    db.execute("CREATE TABLE IF NOT EXISTS cards (url TEXT PRIMARY KEY, html BLOB NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS identifiers (isbn TEXT, url TEXT, PRIMARY KEY(isbn,url))")
    return db


def card_html(site, url):
    if site != "rsl":
        return get(url).text
    with closing(card_db()) as db:
        row = db.execute("SELECT html FROM cards WHERE url=?", (url,)).fetchone()
    if row:
        return zlib.decompress(row[0]).decode("utf8")
    html = get(url).text
    doc = soup(html)
    marc_record = doc.select_one("#marc-rec")
    name = doc.select_one('td[itemprop="name"]')
    if not marc_record or not name:
        return html
    fields = doc.select("td[itemprop]")
    compact = "".join(str(node) for node in [*fields, marc_record])
    identifiers = [text(field) for field in doc.select('td[itemprop="isbn"]')]
    with closing(card_db()) as db, db:
        db.execute("INSERT OR IGNORE INTO cards VALUES (?,?)",
                   (url, zlib.compress(compact.encode("utf8"))))
        for field in identifiers:
            for token in re.findall(r"(?:97[89](?:[- ]?\d){10}|\d(?:[- ]?\d){8}[- ]?[0-9X])(?![0-9X])", field):
                isbn = re.sub(r"[- ]", "", token)
                if valid_isbn(isbn):
                    db.execute("INSERT OR IGNORE INTO identifiers VALUES (?,?)", (isbn,url))
    return compact


def isbn_records(isbn, names):
    with closing(card_db()) as db:
        saved = [r[0] for r in db.execute("SELECT url FROM identifiers WHERE isbn=?", (isbn,))]
    yield from saved
    for url in results("rsl", "isbn:" + isbn, names):
        if url not in saved:
            yield url


def detail(site, html, titles, names, possible_isbns=None):
    doc = soup(html)
    heading = doc.select_one("h1")
    if site == "rsl":
        title = text(doc.select_one('td[itemprop="name"]')).split(" = ")[0]
        authors = [text(doc.select_one('td[itemprop="author"]'))]
        authors.extend(re.sub(r"\s*\(.*", "", a) for a in marc(doc, {"534", "765"}, {"a"}))
        if any(re.search(r"звукозапись|аудиокнига", value, re.I) for value in marc(doc, {"245"}, {"h"})):
            return
        if norm(text(doc.select_one('td[itemprop="inLanguage"]'))) != "русский":
            return
        isbn_text = text(doc.select_one('td[itemprop="isbn"]'))
        originals = marc(doc, {"240","246"}, {"a"}) + marc(doc, {"765", "534"}, {"t"})
        contents = marc(doc, {"505"}, {"a","t"})
    else:
        if not heading:
            return
        scope = doc.select_one(".book-page__card, .book-detail, .productzoom, [itemtype$='/Book']") or doc
        title = text(heading)
        authors = [text(x) for x in scope.select('a[href*="/authors/"], [itemprop="author"]')]
        isbn_field = doc.select_one('meta[property="books:isbn"], [itemprop="isbn"]')
        isbn_text = ("ISBN " + (isbn_field.get("content") or text(isbn_field))) if isbn_field else text(scope)
        lang = doc.select_one('meta[property="books:language"]')
        if lang and lang.get("content", "").lower().split("_")[0] not in {"ru", "rus"}:
            return
        originals, contents = [], []
        for label in scope.find_all(string=re.compile(r"название на языке оригинала|оригинальное название",re.I)):
            originals.append(re.split(r"оригинала\s*:?|название\s*:",text(label.parent.parent),flags=re.I)[-1].strip())
    if not title or re.search(r"краткое содержание|саммари|аудиокнига|summary|workbook",title,re.I):
        return
    if not any(same_name(a,b) for a in authors for b in names):
        return
    allowed = {norm(t) for t in titles}
    originals = [s for s in originals if s]
    local = norm(title) in allowed and bool(re.search("[а-яА-ЯёЁ]", title))
    if site == "rsl" and not local:
        # MARC 245 may append the parallel title to the translated main title.
        head, sep, suffix = title.rpartition(". ")
        local = bool(sep and re.search("[A-Za-z]", suffix) and re.search("[а-яА-ЯёЁ]", head) and norm(head) in allowed
                     and norm(suffix) in {norm(s) for s in originals})
    original = any(norm(s) in allowed for s in originals)
    if site == "rsl":
        # A series title or alternate title (246) cannot overrule a different
        # part named in the original-edition record (534/765).
        volume_numbers = set(re.findall(r"(?:\b(?:vol(?:ume)?|book|part|том|книга|часть)\.?\s*|#)(\d+)\b",
                                        " ".join(titles), re.I))
        for number in marc(doc, {"245"}, {"n"}):
            numbers = set(re.findall(r"\b\d+\b", number))
            if numbers and numbers.isdisjoint(volume_numbers):
                return
        for full in marc(doc, {"534", "765"}, {"t"}):
            if norm(full) not in allowed and any(norm(full).startswith(t + " ") for t in allowed if t):
                if marc(doc, {"490", "830"}, {"a"}) or marc(doc, {"245"}, {"n", "p"}):
                    return
    # An explicitly composite original cannot confirm an individual work by the local title alone.
    if site != "rsl" and not original and any(re.search(r"\bomnibus\b|\s\+\s", name, re.I) for name in originals):
        return
    if site == "rsl" and not original:
        # Some MARC records omit the parallel title but preserve both parts of
        # an eponymous autobiography plus the language of the translated text.
        primary = marc(doc, {"245"}, {"a"})
        subtitle = marc(doc, {"245"}, {"b"})
        credit = marc(doc, {"100"}, {"a"})
        personal_titles = {norm(n) for n in names} | {norm(n).split()[-1] for n in names if norm(n)}
        eponymous = any(norm(base(t)) in personal_titles and
                        re.fullmatch(r"(?:the |an )?autobiography", norm(t.partition(":")[2])) for t in titles)
        original = (eponymous and "eng" in marc(doc, {"041"}, {"h"})
                    and any(norm(s) == "автобиография" for s in subtitle)
                    and any(same_name(t, a) for t in primary for a in credit))
    parts = {norm(piece) for line in contents for piece in re.split(r"\s*;\s*|\s+--\s+",line)}
    included = bool(parts & allowed)
    match = re.search(r"ISBN\s*:?\s*((?:97[89](?:[-\s]?\d){10}|\d(?:[-\s]?\d){8}[-\s]?[0-9X]))(?![\dX])", isbn_text, re.I)
    if not match:
        return
    isbn = re.sub(r"[-\s]", "", match[1]).upper()
    if not valid_isbn(isbn):
        return
    # Domestic catalogues also sell foreign-language editions.
    if site != "rsl" and not re.search("[а-яА-ЯёЁ]",title) and not re.search(r"язык.{0,12}русский",text(scope),re.I):
        return
    if not (local or original or included):
        if possible_isbns is not None and site != "rsl":
            possible_isbns.append(isbn)
        return
    if included and not (local or original):
        matched = next((piece.strip() for line in contents for piece in re.split(r"\s*;\s*|\s+--\s+", line)
                        if norm(piece) in allowed and re.search("[а-яА-ЯёЁ]", piece)), None)
        if not matched:
            return
        return matched, isbn, "contents"
    if site == "rsl":
        # MARC 245$a is the display title. The catalogue heading also contains
        # physical-format notes, age ratings and statements of responsibility.
        main_titles = marc(doc, {"245"}, {"a"})
        if main_titles:
            title = main_titles[0].rstrip(" /:;=")
            subtitle = marc(doc, {"245"}, {"b"})
            if subtitle and norm(subtitle[0]) == "автобиография":
                title += ". " + subtitle[0].strip(" /:;=").capitalize()
    return title, isbn, "title"


def discover(site, title, author, *, stage="both", isbns=()):
    error = None
    if not author.strip():
        return
    variants = author_queries(author)
    if not variants:
        variants = [author]
    author = variants[0]
    try:
        titles, names = identities(title,author)
    except (requests.RequestException, ValueError, KeyError) as exc:
        error = exc
        titles, names = [title], [author]
        if title.count(":") < 2:
            titles.append(base(title))
    names = list(dict.fromkeys([*names, *variants]))
    ru_name = next((n for n in names if re.search("[а-яА-Я]",n)),author)
    local = next((t for t in titles if re.search("[а-яА-Я]",t)),None)
    alternates = [t for t in titles if t not in (title, base(title), local)]
    queries = [local or base(title), *alternates[:1]]
    if site == "rsl":
        def with_author(value):
            return '"' + value.replace('"', '') + '" ' + ru_name
        queries = [with_author(local or base(title))]
        if local:
            queries.insert(0, f"title:({norm(local)}) AND author:({norm(ru_name)})")
        queries.extend(with_author(a) for a in alternates[:1])
    extra_authors = [n for n in variants if n != ru_name]
    # Search by surname as well when the credited form yields no candidates.
    surname = re.sub(r",?\s+(?:Jr|Sr)\.?$", "", author, flags=re.I).split()[-1]
    extra_authors.append(surname)
    author_terms = [ru_name, *extra_authors]
    title_terms = [*queries]
    if site == "rsl":
        title_terms[:0] = ["isbn:" + n for n in dict.fromkeys(isbns) if valid_isbn(n)][:1]
    queries = ([(q, False) for q in title_terms] if stage != "author" else [])
    if stage != "title":
        queries.extend((q, True) for q in author_terms)
    seen = set()
    possible_isbns = []
    for q, by_author in dict.fromkeys(queries):
        candidates = (isbn_records(q[5:], names) if site == "rsl" and q.startswith("isbn:")
                      else iter(results(site, q, names, by_author=by_author)))
        checked = 0
        while checked < (20 if by_author else 5):
            try:
                url = next(candidates)
            except StopIteration:
                break
            except (requests.RequestException, ValueError, KeyError) as exc:
                error = exc
                break
            if url in seen:
                continue
            checked += 1
            seen.add(url)
            try:
                result = detail(site, card_html(site, url), titles, names, possible_isbns)
            except (requests.RequestException,ValueError) as exc:
                if isinstance(exc, requests.HTTPError) and exc.response.status_code in (404, 410):
                    continue
                error = exc
                continue
            if result:
                return (*result,url)
    # A publisher may omit the original title. MARC 534 can identify it by this edition's ISBN.
    for isbn in list(dict.fromkeys(possible_isbns))[:2]:
        try:
            for url in islice(isbn_records(isbn, names), 2):
                result = detail("rsl", card_html("rsl", url), titles, names)
                if result and result[1] == isbn:
                    return (*result, url)
        except (requests.RequestException, ValueError, KeyError) as exc:
            error = exc
    if site == "ast" and stage != "title":
        result = translated_author_edition(site, title, author, titles, names)
        if result:
            return result
    if error:
        raise OSError(f"{site}: incomplete search") from error
