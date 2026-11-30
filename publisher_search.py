"""Discover Russian text editions from independent work and author metadata."""
import re
from functools import lru_cache
from threading import local
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

UA = {"User-Agent": "PocketLib/1.0 (https://github.com/Bedlam4ik/pocketlib-charts)"}
_sessions = local()

SITES = {
    "eksmo": ("https://eksmo.ru", "/search/", "q", r"/(?:book|ebook)/[\w-]+-ITDA?\d+/"),
    "ast": ("https://ast.ru", "/search/", "q", r"/book/[\w-]+-\d+/"),
    "corpus": ("https://www.corpus.ru", "/search_results/", "params[search_text]", r"/products/[\w-]+\.htm"),
    "rsl": ("https://search.rsl.ru", "/ru/search", "search", r"/ru/record/\d+"),
}
LABELS = {"eksmo": "Эксмо", "ast": "АСТ", "corpus": "Corpus", "rsl": "РГБ"}


def get(url, **kwargs):
    r = requests.get(url, headers=UA, timeout=8, **kwargs)
    r.raise_for_status()
    return r


def soup(html):
    return BeautifulSoup(html, "html.parser")


def norm(s):
    return " ".join(re.findall(r"[^\W_]+", s.casefold().replace("ё", "е")))


def same_name(a, b):
    return sorted(norm(a).split()) == sorted(norm(b).split()) and len(norm(a).split()) >= 2


def base(title):
    return re.split(r":\s|\s[—–]\s", title, maxsplit=1)[0].strip()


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
             main+" ("+surname+")", main.removeprefix("The ")+" ("+surname+")"]
    result = get("https://en.wikipedia.org/w/api.php", params=dict(action="query", titles="|".join(pages),
                 redirects=1, prop="pageprops", ppprop="wikibase_item", format="json")).json()["query"]
    redirects = {x["from"]: x["to"] for x in result.get("redirects", [])+result.get("normalized", [])}
    qids = {x["title"]: x.get("pageprops", {}).get("wikibase_item") for x in result["pages"].values()}
    def entity_id(name):
        for _ in range(4):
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
    for work in entities.values():
        if part or not author_id or not any(x.get("id") == author_id for x in values(work, "P50")):
            continue
        for lang in ("en","ru"):
            titles.extend(labels(work, lang))
        titles.extend(v["text"] for v in values(work, "P1476") if isinstance(v, dict) and v.get("text"))
    return list(dict.fromkeys(titles)), list(dict.fromkeys(names))


def links(site, html, names=()):
    host, _, _, pattern = SITES[site]
    out = []
    doc = soup(html)
    selector = {"eksmo": ".books__item a[href]", "ast": ".card a[href]"}.get(site, "a[href]")
    for a in doc.select(selector):
        if site == "eksmo" and names:
            card = a.find_parent(class_="books__item")
            credit = card.select_one(".book__author")
            if credit and not any(same_name(text(credit), n) for n in names):
                continue
        u = urlsplit(urljoin(host, a["href"]))
        if u.netloc == urlsplit(host).netloc and re.fullmatch(pattern, u.path):
            out.append(host + u.path)
    return list(dict.fromkeys(out))


def results(site, query, names):
    host, path, param, _ = SITES[site]
    if site != "rsl":
        return links(site, get(host+path, params={param:query}).text, names)
    if not hasattr(_sessions, "rsl"):
        session = requests.Session()
        session.headers.update(UA)
        start = session.get(host+path, timeout=8)
        start.raise_for_status()
        token = soup(start.text).select_one('meta[name="csrf-token"]')
        if not token:
            raise ValueError("Missing RSL search form")
        _sessions.rsl = session, token["content"]
    session, token = _sessions.rsl
    reply = session.post(host+"/site/ajax-search?language=ru", timeout=10,
                         headers={"Referer": host+path, "X-Requested-With": "XMLHttpRequest"},
                         data={"_csrf": token, "SearchFilterForm[search]": query,
                               "SearchFilterForm[languages][]": "570", "SearchFilterForm[page]": 1})
    if reply.status_code in (400, 403):
        del _sessions.rsl
    reply.raise_for_status()
    return links(site, reply.json()["content"])



def text(node):
    return node.get_text(" ", strip=True) if node else ""


def marc(doc, tags, fields):
    out = []
    for tr in doc.select("#marc-rec tr"):
        cells = tr.select("td")
        if len(cells) == 2 and text(cells[0]) in tags:
            out.extend(v.strip() for k,v in re.findall(r"\$(\w)\s+([^$]+)",text(cells[1])) if k in fields)
    return out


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
    local = norm(base(title)) in allowed and bool(re.search("[а-яА-ЯёЁ]", title))
    original = any(norm(base(s)) in allowed or norm(s) in allowed for s in originals)
    parts = {norm(piece) for line in contents for piece in re.split(r"\s*;\s*|\s+--\s+",line)}
    included = bool(parts & allowed)
    match = re.search(r"(?:ISBN\s*:?\s*)(97[89](?:[-\s]?\d){10})(?!\d)",isbn_text,re.I)
    if not match:
        return
    isbn = re.sub(r"\D","",match[1])
    if sum(int(v)*(3 if i%2 else 1) for i,v in enumerate(isbn)) % 10:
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
    return title, isbn, "title"


def discover(site, title, author):
    error = None
    try:
        titles, names = identities(title,author)
    except (requests.RequestException, ValueError, KeyError) as exc:
        error = exc
        titles, names = [title], [author]
        if title.count(":") < 2:
            titles.append(base(title))
    ru_name = next((n for n in names if re.search("[а-яА-Я]",n)),author)
    local = next((t for t in titles if re.search("[а-яА-Я]",t)),None)
    alternates = [t for t in titles if t not in (title, base(title), local)]
    queries = [local or base(title), ru_name, *alternates[:1]]
    if site == "rsl":
        def with_author(value):
            return '"' + value.replace('"', '') + '" ' + ru_name
        queries = [with_author(local or base(title)), ru_name]
        queries.extend(with_author(a) for a in alternates[:1])
    seen = set()
    possible_isbns = []
    for q in dict.fromkeys(queries):
        try:
            candidates = results(site,q,names)
        except (requests.RequestException,ValueError,KeyError) as exc:
            error = exc
            continue
        for url in [u for u in candidates if u not in seen][:5]:
            seen.add(url)
            try:
                result = detail(site, get(url).text, titles, names, possible_isbns)
            except (requests.RequestException,ValueError) as exc:
                error = exc
                continue
            if result:
                return (*result,url)
    # A publisher may omit the original title. MARC 534 can identify it by this edition's ISBN.
    for isbn in list(dict.fromkeys(possible_isbns))[:2]:
        try:
            for url in results("rsl", "isbn:" + isbn, names)[:2]:
                result = detail("rsl", get(url).text, titles, names)
                if result and result[1] == isbn:
                    return (*result, url)
        except (requests.RequestException, ValueError, KeyError) as exc:
            error = exc
    if error:
        raise OSError(f"{site}: incomplete search") from error
