"""Build the PocketLib FantLab catalogue from popular books and verified editions."""

import argparse
import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from fantlab_signals import intense_comedy


SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
SITE = "https://fantlab.ru"
API = "https://api.fantlab.ru"
GENRES = {"horror": 31, "fantasy": 19, "mystery": 34, "science-fiction": 1,
          "childrens": 107, "humor": 48, "adventure": 52, "historical-fiction": 37,
          "dystopian": 18, "paranormal": 30, "romance": 36, "thriller": 225}
CORE_GENRES = set(GENRES) - {"dystopian", "paranormal", "romance", "thriller"}
DISCOVERY = {"popular-science": 277, "lyrical": 239, "splatterpunk": 233}
EXCLUDED_FORMS = {"Цикл", "Условный цикл", "Межавторский цикл", "Сборник", "Антология", "Отрывок"}
MEDIA = {"paper", "digital", "ebook"}
ID_OFFSET = 1_000_000_000
TARGET = 10


def atomic_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        stream.write(data)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def read_json(path):
    return json.loads(path.read_bytes())


class FantLab:
    def __init__(self, cache, seed=None):
        self.cache = cache
        self.seed = seed
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "PocketLib/1.0 (https://github.com/Bedlam4ik/pocketlib-charts)"
        self.next_request = 0.0

    def request(self, url, params=None, headers=None):
        for attempt in range(2):
            time.sleep(max(0, self.next_request - time.monotonic()))
            self.next_request = time.monotonic() + 0.55
            try:
                response = self.session.get(url, params=params, headers=headers, timeout=(5, 12))
                response.raise_for_status()
                return response.content
            except requests.RequestException as error:
                status = error.response.status_code if error.response is not None else None
                if attempt or (status is not None and status < 500):
                    raise
                time.sleep(0.8)

    def cached(self, path, max_age):
        file = self.cache / path
        if file.is_file() and time.time() - file.stat().st_mtime <= max_age * 86400:
            return read_json(file)
        return None

    def popular(self, tag):
        tags = {18: (1, 18), 233: (31, 233)}.get(tag, (tag,))
        if tag == 233:
            # Keep the guest page and a member result in separate caches.
            cookie = os.environ.get("FANTLAB_SITE_COOKIE", "").strip()
            path = "splatter-member.json" if cookie else "splatter-guest.json"
            if (data := self.cached(path, 6)) is not None:
                return data
            raw = self.request(f"{SITE}/bygenre", {**{f"wg{k}": "on" for k in tags}, "sort": "marks"},
                               headers={"Cookie": cookie} if cookie else None)
            rows = member_ranking(self, raw, cookie) if cookie else parse_popular(raw)
            atomic_bytes(self.cache / path, encode(rows))
            return rows
        path = "rank-" + "-".join(map(str, tags)) + ".json"
        if (data := self.cached(path, 6)) is not None:
            return data
        seed_key = "_".join(f"wg{key}" for key in tags)
        source = self.seed / "fl-http" / f"{seed_key}_sort.html.gz" if self.seed else None
        raw = gzip.decompress(source.read_bytes()) if source and source.is_file() else self.request(
            f"{SITE}/bygenre", {**{f"wg{key}": "on" for key in tags}, "sort": "marks"})
        rows = parse_popular(raw)
        atomic_bytes(self.cache / path, encode(rows))
        return rows

    def card(self, resource, identifier, local_only=False):
        path = f"{resource}-{identifier}.json"
        if (data := self.cached(path, 21)) is not None:
            return data
        seed = self.seed / "fl-work" / f"{identifier}.json" if self.seed and resource == "work" else None
        if local_only and not (seed and seed.is_file()):
            return None
        data = read_json(seed) if seed and seed.is_file() else json.loads(
            self.request(f"{API}/{resource}/{identifier}/extended"))
        if int(data[f"{resource}_id"]) != identifier:
            raise ValueError(f"Unexpected FantLab {resource} ID for {identifier}")
        if resource == "work" and not {"authors", "classificatory", "editions_blocks", "work_name", "work_type"} <= data.keys():
            raise ValueError(f"Incomplete FantLab work card {identifier}")
        if resource == "edition" and not {"content", "edition_name", "edition_type", "lang_code"} <= data.keys():
            raise ValueError(f"Incomplete FantLab edition card {identifier}")
        atomic_bytes(self.cache / path, encode(data))
        return data


def member_ranking(source, raw, cookie):
    rows = []
    seen_pages = set()
    while True:
        page, total, table = ranking_table(raw)
        start = len(rows) + 1
        if total == 0 and not rows and not page:
            return []
        if not page or [r["rank"] for r in page] != list(range(start, start + len(page))):
            raise ValueError("Incomplete member ranking or expired FantLab session")
        rows.extend(page)
        if len(rows) == total:
            if len({r["work_id"] for r in rows}) != total:
                raise ValueError("Duplicate FantLab work in member ranking")
            return rows
        next_page = len(seen_pages) + 2
        for link in table.find_all("a", href=True):
            href = urljoin(SITE, link["href"])
            dest = urlsplit(href)
            if (dest.scheme != "https" or dest.netloc != "fantlab.ru" or dest.path != "/bygenre"
                    or href in seen_pages):
                continue
            query = parse_qs(dest.query)
            if (query.get("page") == [str(next_page)] or link.get_text(strip=True) == str(next_page)):
                seen_pages.add(href)
                raw = source.request(href, headers={"Cookie": cookie})
                break
        else:
            raise ValueError("FantLab member ranking is incomplete; check FANTLAB_SITE_COOKIE")


def parse_popular(raw):
    rows, count, _ = ranking_table(raw)
    if [r["rank"] for r in rows] != list(range(1, (count if len(rows) > 50 else min(50, count)) + 1)):
        raise ValueError("FantLab ranking page is incomplete")
    return rows


def ranking_table(raw):
    doc = BeautifulSoup(raw, "html.parser", from_encoding="utf-8")
    header = doc.find(string=re.compile(r"Найденные произведения \(\d+\s+шт\.\)"))
    if not header:
        raise ValueError("FantLab returned no ranked works table")
    count = int(re.search(r"\((\d+)", header)[1])
    table = header.find_parent("table")
    rows = []
    for row in table.select("tr"):
        link = row.find("a", href=re.compile(r"^/work\d+$"))
        rank = row.select_one("span.hidden-numbers")
        if not link or not rank:
            continue
        score = row.find("nobr")
        rating = re.fullmatch(r"([\d.]+)\s+\(([\d\s]+)\)", score.get_text(" ", strip=True)) if score else None
        if not rating:
            raise ValueError("FantLab ranking row lacks rating count")
        meta = link.find_parent("td").find("font", color="gray")
        form = meta.get_text(" ", strip=True).strip("()") if meta else ""
        form = re.sub(r",\s*\d{4}\s*г\.$", "", form)
        rows.append({"work_id": int(link["href"][5:]), "form": form,
                     "rank": int(rank.get_text(strip=True).rstrip(".")),
                     "votes": int("".join(rating[2].split())), "rating": float(rating[1])})
    votes = [r["votes"] for r in rows]
    if votes != sorted(votes, reverse=True) or len({r["work_id"] for r in rows}) != len(rows):
        raise ValueError("Unexpected FantLab popularity order or duplicate work")
    return rows, count, doc


def norm(value):
    return "".join(c for c in (value or "").casefold().replace("ё", "е") if c.isalnum())


def title_keys(work):
    keys = {norm(value) for value in (work["work_name"], work.get("work_name_orig"), *(work.get("work_name_alts") or [])) if value}
    for language in work.get("translations") or []:
        if language.get("lang_code") == "ru":
            keys.update(norm(t["title"]) for translation in language.get("translations") or []
                        for t in translation.get("titles") or [] if t.get("title"))
    return keys


def valid_isbn(raw):
    value = re.sub(r"[^0-9Xx]", "", raw).upper()
    if re.fullmatch(r"\d{13}", value) and value.startswith(("978", "979")):
        check = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(value))
        return value if check % 10 == 0 else None
    if re.fullmatch(r"\d{9}[\dX]", value):
        check = sum((10 - i) * (10 if d == "X" else int(d)) for i, d in enumerate(value))
        return value if check % 11 == 0 else None
    return None


def published_editions(work, collections=False):
    keys = title_keys(work)
    editions = {}
    for block in (work.get("editions_blocks") or {}).values():
        if not isinstance(block, dict) or block.get("block") not in MEDIA:
            continue
        for row in block.get("list") or []:
            if (row.get("lang_code") != "ru" or int(row.get("samizdat") or 0)
                    or not 0 < int(row.get("year") or 0) <= time.gmtime().tm_year):
                continue
            standalone = int(row.get("type") or 0) == 10 and norm(row.get("name")) in keys
            if standalone == collections:
                continue
            # A planned release can carry a year before it reaches print.
            if row.get("plandate") or row.get("plandate_txt"):
                continue
            editions[int(row["edition_id"])] = row
    return sorted(editions.values(), key=lambda row: (not bool(row.get("pic_num")), not bool(row.get("isbn")),
                                                     -int(row["year"]), int(row["edition_id"])))


def edition_contains_work(card, work):
    if card.get("lang_code") != "ru" or card.get("edition_type") != "авторская книга":
        return False
    contents = " ".join(card.get("content") or [])
    links = {int(value) for value in re.findall(r'''href=["'](?:https://fantlab\.ru)?/work(\d+)["']''', contents)}
    work_id = int(work["work_id"])
    children = {int(child["work_id"]) for child in work.get("children") or [] if child.get("work_id")}
    return work_id in links and links <= {work_id, *children}


def cover_url(value):
    link = urljoin(SITE, value or "")
    target = urlsplit(link)
    return link if target.scheme == "https" and target.netloc == "fantlab.ru" and target.path.startswith("/images/editions/") else ""


def choose_edition(source, work, trusted, local_only=False):
    candidates = published_editions(work)
    preferred = norm(work["work_name"])
    for row in sorted(candidates, key=lambda candidate: (int(candidate["edition_id"]) not in trusted,
                                                           norm(candidate["name"]) != preferred))[:5]:
        eid = int(row["edition_id"])
        if eid in trusted:
            cover = cover_url(f"/images/editions/big/{eid}") if row.get("pic_num") else ""
            raw_isbns = re.split(r"[,;|]", row.get("isbn") or "")
            return eid, row["name"], sorted({n for isbn in raw_isbns if (n := valid_isbn(isbn))}), cover, None
        edition = source.card("edition", eid, local_only=local_only)
        if edition and edition_contains_work(edition, work):
            raw_isbns = edition.get("isbns") or []
            return eid, edition["edition_name"], sorted({n for isbn in raw_isbns if (n := valid_isbn(isbn))}), cover_url(edition.get("image")), None
    for row in published_editions(work, collections=True):
        eid = int(row["edition_id"])
        card = source.card("edition", eid, local_only=local_only)
        if not card or card.get("lang_code") != "ru" or card.get("edition_type") not in {
                "авторский сборник", "антология", "сборник"}:
            continue
        for line in card.get("content") or []:
            if re.search(r"\b(?:отрывок|фрагмент|в сокращении)\b", BeautifulSoup(line, "html.parser").get_text(" "), re.I):
                continue
            doc = BeautifulSoup(line, "html.parser")
            for link in doc.find_all("a", href=True):
                if link["href"] not in (f"/work{work['work_id']}", f"{SITE}/work{work['work_id']}"):
                    continue
                title = link.get_text(" ", strip=True)
                if not title or not card.get("edition_name"):
                    continue
                # The collection's cover/ISBN identify the container, not this work.
                return eid, title, [], "", card["edition_name"]
    return None


def classifier_fields(work):
    weights, votes = {}, {}
    pending = [node for group in (work.get("classificatory") or {}).get("genre_group") or []
               for node in group.get("genre") or []]
    while pending:
        node = pending.pop()
        pending.extend(node.get("genre") or [])
        if node.get("genre_id") is not None and node.get("percent") is not None:
            key = str(int(node["genre_id"]))
            weight = min(1000, max(0, round(float(node["percent"]) * 1000)))
            if key not in weights or weight >= weights[key]:
                weights[key] = weight
                if node.get("votes") is not None:
                    votes[key] = int(node["votes"])
    return {"fantlab_tags": weights, "fantlab_tag_votes": votes}


def series_id(work):
    work_id = int(work["work_id"])
    roots = work.get("work_root_saga") or []
    if isinstance(roots, dict):
        roots = [roots]
    paths = (work.get("parents") or {}).get("cycles") or []
    nearest = [parent for path in paths for parent in reversed(path)]
    for parent in [*roots, work.get("work_parent"), *nearest]:
        if not isinstance(parent, dict) or "цикл" not in (parent.get("work_type") or "").casefold():
            continue
        candidate = str(parent.get("work_id") or "")
        if candidate.isdigit() and 0 < int(candidate) != work_id:
            return int(candidate)
    return None


def make_book(work, edition, candidate):
    eid, title, isbns, cover, collection = edition
    work_id = int(work["work_id"])
    work_url = f"{SITE}/work{work_id}"
    description = BeautifulSoup(work.get("work_description") or "", "html.parser").get_text(" ", strip=True)
    authors = list(dict.fromkeys(a["name"] for a in work.get("authors") or [] if a.get("name") and a.get("type") == "autor"))
    original_authors = list(dict.fromkeys(a.get("name_orig") or a["name"] for a in work.get("authors") or []
                                         if a.get("name") and a.get("type") == "autor"))
    year = int(work.get("work_year") or 0)
    series = series_id(work)
    return {"id": ID_OFFSET + work_id, "source": "FantLab", "source_work_id": work_id,
            **({"fantlab_series_id": series} if series else {}),
            **({"edition_relation": "contents", "collection_title": collection} if collection else {}),
            "fantlab_edition_id": eid, "fantlab_form": work["work_type"], **classifier_fields(work),
            "url": work_url, "title": title, "original_title": work.get("work_name_orig") or work["work_name"],
            "authors": authors, "original_authors": original_authors, "published": f"{year:04}-01-01" if year else None,
            "rating": round(candidate["rating"] / 2, 3), "rating_count": candidate["votes"],
            "edition_status": "russian_found", "edition_source": "FantLab", "edition_source_url": f"{SITE}/edition{eid}",
            "isbns": [], "russian_isbns": isbns, "cover_url": cover, "russian_cover": bool(cover),
            "cover_source_url": f"{SITE}/edition{eid}" if cover else None,
            "description": description or None, "description_language": "ru" if description else None,
            "description_source": "FantLab" if description else None,
            "description_source_url": work_url if description else None,
            "genres": [], "genre_weights": [], "moods": [], "top_moods": [], "mood_weights": [],
            "intense": False, "intense_score": 0}


def reviewed_editions(previous, seed):
    trusted = {book["source_work_id"]: {book["fantlab_edition_id"]} for book in previous.get("books", []) if book.get("edition_relation") != "contents"}
    if seed:
        for file in ("pop-fl.json", "aligned.json"):
            for shelf in read_json(seed / file)["genres"].values():
                if shelf["complete"]:
                    for work in shelf["books"]:
                        trusted.setdefault(work["id"], set()).update(e["id"] for e in work["russian_editions"])
    return trusted


def reviewed_hardcover_ids(previous, seed):
    result = {int(book["source_work_id"]): int(book["hardcover_id"]) for book in previous.get("books", []) if book.get("hardcover_id")}
    if seed:
        for i, card in read_json(seed / "details.json").items():
            if card.get("source_level") != "full" or card.get("match_state") != "matched":
                continue
            candidates = card.get("matches") or []
            if len(candidates) == 1 and candidates[0].get("author_evidence") == "all" and candidates[0].get("titles_matched"):
                result[int(i)] = int(candidates[0]["id"])
        for shelf in read_json(seed / "pop-fl.json")["genres"].values():
            for work in shelf.get("books") or []:
                candidates = work.get("hardcover_matches") or []
                if (work.get("hardcover_match_state") == "matched" and len(candidates) == 1
                        and candidates[0].get("author_evidence") == "all" and candidates[0].get("titles_matched")):
                    result[int(work["id"])] = int(candidates[0]["id"])
    owners = {}
    for work_id, hardcover_id in result.items():
        owners.setdefault(hardcover_id, []).append(work_id)
    return {work_id: hardcover_id for work_id, hardcover_id in result.items() if len(owners[hardcover_id]) == 1}


CATALOG_ERRORS = (requests.RequestException, OSError, EOFError, KeyError, TypeError, ValueError)


def lane_candidates(source, genre, tag, previous):
    listing = list(source.popular(tag))
    if genre == "splatterpunk":
        known = {b["source_work_id"] for b in previous.get("books", [])
                 if b.get("fantlab_tags", {}).get("233", 0) >= 700}
        known.update(read_json(ROOT / "data/fantlab-splatter-candidates.json"))
        listed = {item["work_id"] for item in listing}
        listing.extend({"work_id": wid} for wid in sorted(known - listed))
    return listing


def candidate_book(source, candidate, genre, trusted, hardcover_ids, local_only):
    if candidate.get("form") in EXCLUDED_FORMS:
        return None
    wid = candidate["work_id"]
    work = source.card("work", wid, local_only=local_only)
    if (not work or work["work_type"] in EXCLUDED_FORMS or not int(work.get("work_published") or 0)
            or int(work.get("work_preparing") or 0)):
        return None
    if genre == "splatterpunk":
        signals = classifier_fields(work)
        if (signals["fantlab_tags"].get("233", 0) < 700 or signals["fantlab_tags"].get("31", 0) < 600
                or intense_comedy(signals)):
            return None
    edition = choose_edition(source, work, trusted.get(wid, set()), local_only=local_only)
    if edition is None:
        return None
    if "rating" not in candidate:
        rating = work.get("rating") or {}
        candidate = {"votes": int(rating.get("voters") or 0), "rating": float(rating.get("rating") or 0)}
    book = make_book(work, edition, candidate)
    if wid in hardcover_ids:
        book["hardcover_id"] = hardcover_ids[wid]
    return book


def refresh(source, previous, seed, lanes, save):
    trusted = reviewed_editions(previous, seed)
    hardcover_ids = reviewed_hardcover_ids(previous, seed)
    previous_books = {b["source_work_id"]: b for b in previous.get("books", [])}
    members = {}
    books = {}
    errors = []
    counts = {}
    discovery_counts = {}
    legacy_discovery_failed = False
    for genre, tag in (GENRES | DISCOVERY).items():
        state = lanes.setdefault(genre, {"results": {}})
        if state.get("finished_at") and time.time() - state["finished_at"] > 6 * 86400:
            state = lanes[genre] = {"results": {}}
        selected = []
        initial_errors = len(errors)
        try:
            if "listing" not in state:
                state["listing"] = lane_candidates(source, genre, tag, previous)
                save()
            for candidate in state["listing"]:
                key = str(candidate["work_id"])
                if key not in state["results"]:
                    try:
                        book = candidate_book(source, candidate, genre, trusted, hardcover_ids,
                                              bool(seed and genre not in CORE_GENRES))
                    except CATALOG_ERRORS as error:
                        errors.append(f"{genre} work {key}: {error}")
                        continue
                    state["results"][key] = book
                    save()
                if state["results"][key] is not None:
                    selected.append(state["results"][key])
                if genre != "splatterpunk" and len(selected) == TARGET:
                    break
            if genre in CORE_GENRES and len(selected) < TARGET:
                raise ValueError(f"only {len(selected)} verified works")
        except CATALOG_ERRORS as error:
            errors.append(f"{genre}: {error}")
        # Keep last published membership for a partial lane. New confirmed
        # candidates stay in the journal until this lane is complete.
        failed = len(errors) > initial_errors
        if failed:
            ids = previous.get("lane_ids", {}).get(genre)
            if ids is None:
                # Older snapshots stored explicit genres but no discovery membership.
                legacy_discovery_failed |= genre in DISCOVERY
                ids = [wid for wid, book in previous_books.items() if
                       (genre in (book.get("genres") or []) if genre in GENRES else
                        str(tag) in (book.get("fantlab_tags") or {}))]
            members[genre] = ids
            for wid in ids:
                books.setdefault(wid, previous_books[wid])
        else:
            if "finished_at" not in state:
                state["finished_at"] = time.time()
                save()
            members[genre] = [book["source_work_id"] for book in selected]
            books.update((book["source_work_id"], book) for book in selected)
        target = counts if genre in GENRES else discovery_counts
        old_counts = "genre_counts" if genre in GENRES else "discovery_counts"
        target[genre] = previous.get(old_counts, {}).get(genre, len(members[genre])) if failed else len(members[genre])
    if legacy_discovery_failed:
        for wid, book in previous_books.items():
            books.setdefault(wid, book)
    output = []
    for wid, book in books.items():
        genres = [g for g in GENRES if wid in members[g]]
        output.append(dict(book, genres=genres, genre_weights=[book["fantlab_tags"].get(str(GENRES[g]), 0)
                                                               for g in genres]))
    output.sort(key=lambda book: (-book["rating_count"], book["id"]))
    # Do not advertise inferred discovery membership as exact on legacy recovery.
    recorded = {k: ids for k, ids in members.items() if not (
        legacy_discovery_failed and k in DISCOVERY and k not in previous.get("lane_ids", {})
        and any(e.startswith((k + ":", k + " work ")) for e in errors))}
    return {"version": 1, "source": "FantLab", "books": output, "lane_ids": recorded,
            "genre_counts": counts, "discovery_counts": discovery_counts}, errors


def build(source, previous, seed=None):
    snapshot, errors = refresh(source, previous, seed, {}, lambda: None)
    if errors:
        raise ValueError("; ".join(errors))
    return snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "data/fantlab-native.json.gz")
    parser.add_argument("--cache", type=Path, default=ROOT / ".rsl-cache" / "fantlab-native")
    parser.add_argument("--seed-from", type=Path, help="Reuse reviewed local FantLab comparison data")
    parser.add_argument("--publish-checkpoints", action="store_true",
                        help="Back up the journal to the workflow branch during a refresh")
    args = parser.parse_args()
    journal = args.output.with_name("fantlab-progress.json.gz")
    # A changed parser must revalidate old decisions. Separate guest, member and seed input.
    version = hashlib.sha256(b"".join(path.read_bytes() for path in (
        SCRIPTS / "fantlab_catalog.py", SCRIPTS / "fantlab_signals.py", ROOT / "data/fantlab-splatter-candidates.json"
    ))).hexdigest()
    mode = [bool(os.environ.get("FANTLAB_SITE_COOKIE")), str(args.seed_from or "")]
    last_backup = time.monotonic()
    dirty = False

    def backup():
        nonlocal dirty, last_backup
        if args.publish_checkpoints and dirty:
            subprocess.run(["bash", str(SCRIPTS / "publish-charts.sh"), str(journal.resolve())], cwd=ROOT, check=True)
            last_backup = time.monotonic()
            dirty = False

    def save():
        nonlocal dirty
        atomic_bytes(journal, gzip.compress(encode(progress), compresslevel=1, mtime=0))
        dirty = True
        if time.monotonic() - last_backup >= 120:
            backup()

    try:
        previous = json.loads(gzip.decompress(args.output.read_bytes())) if args.output.is_file() else {}
        source = FantLab(args.cache, args.seed_from)
        try:
            progress = json.loads(gzip.decompress(journal.read_bytes())) if journal.is_file() else {}
        except (gzip.BadGzipFile, EOFError, ValueError) as error:
            print(f"Unreadable FantLab journal, using last published catalogue: {error}", file=sys.stderr)
            progress = {}
        if progress.get("version") != version or progress.get("mode") != mode:
            progress = {"version": version, "mode": mode, "started": time.time(), "lanes": {}}
        try:
            with source.session:
                snapshot, errors = refresh(source, previous, args.seed_from, progress["lanes"], save)
        except BaseException:
            backup()
            raise
        if snapshot["books"]:
            atomic_bytes(args.output, gzip.compress(encode(snapshot), mtime=0))
        if errors:
            summary = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary:
                with open(summary, "a", encoding="utf8") as report:
                    report.write("### FantLab: incomplete refresh\n\n")
                    for failure in errors:
                        report.write(f"- {failure}\n")
            for msg in errors:
                print(f"FantLab partial refresh: {msg}", file=sys.stderr)
            return 1
        # Publish the completed catalogue and cleared journal together.
        atomic_bytes(journal, gzip.compress(encode({}), mtime=0))
    except (requests.RequestException, OSError, EOFError, KeyError, TypeError, ValueError) as error:
        print(f"FantLab refresh failed for {args.output.name}: {error}", file=sys.stderr)
        return 1
    print(f"Saved {len(snapshot['books'])} FantLab works: {snapshot['genre_counts']}; discovery: {snapshot['discovery_counts']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
