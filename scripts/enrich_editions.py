"""Resume filling missing fields of confirmed editions, independently of translation discovery."""

import argparse
import concurrent.futures as cf
import copy
import gzip
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

import requests

from edition_archive import load_archive
from isbn_sources import google, google_index, norm, number, publisher
from mood_sync import publish_mood

SITES = ("ast", "eksmo", "azbooka")
LABEL = {"ast": "АСТ", "eksmo": "Эксмо", "azbooka": "Азбука", "google": "Google Books", "archive": "Архив", "fantlab": "Фантлаб"}
DAY = 86400


def identifiers(row):
    return sorted({n for value in row.get("russian_isbns", []) if (n := number(value))})


def identity(row):
    return [
        norm(row["title"]),
        norm(row.get("original_title") or ""),
        sorted(norm(a) for a in row["authors"]),
        identifiers(row),
    ]


class Store:
    """Small atomic shards bound write cost and retain completed checks across runs."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.shards = {}

    @contextmanager
    def writer(self):
        # OS-owned locks are released even if an interrupted run never reaches cleanup.
        lock_path = self.directory.parent / ("." + self.directory.name + ".lock")
        with lock_path.open("a+b") as handle:
            if os.name == "nt":
                import msvcrt

                if not handle.tell():
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def shard(self, work):
        key = f"{int(work) % 32:02d}"
        path = self.directory / (key + ".json.gz")
        if key not in self.shards:
            self.shards[key] = json.loads(gzip.decompress(path.read_bytes())) if path.exists() else {}
        return path, self.shards[key]

    def record(self, row):
        _, shard = self.shard(row["id"])
        old = shard.get(str(row["id"]), {})
        sig = identity(row)
        return (
            copy.deepcopy(old)
            if old.get("identity") == sig
            else {"identity": sig, "fields": {}, "checks": {}}
        )

    def save(self, row, record):
        path, shard = self.shard(row["id"])
        shard[str(row["id"])] = copy.deepcopy(record)
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(
            gzip.compress(
                json.dumps(shard, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(),
                compresslevel=3,
                mtime=0,
            )
        )
        os.replace(tmp, path)


def remember(record, source, isbn, result):
    check = {k: v for k, v in result.items() if k not in ("cover", "description")}
    check["at"] = int(time.time())
    record["checks"][source + ":" + isbn] = check
    for field in ("description", "cover"):
        if not result.get(field) or field in record["fields"]:
            continue
        if record.get("selected_isbn", isbn) != isbn:
            continue
        record["selected_isbn"] = isbn
        record["fields"][field] = {
            "value": result[field],
            "source": source,
            "isbn": isbn,
            "url": result.get("url", ""),
        }


def seed(store, rows, filename):
    by_id = {r["id"]: r for r in rows}
    for b in json.loads(Path(filename).read_text(encoding="utf8"))["books"]:
        row = by_id.get(b["id"])
        if not row or identity(row) != identity(dict(b, russian_isbns=b["isbns"])):
            raise ValueError(f"Pilot edition has changed: {b['id']}")
        rec = store.record(row)
        if rec.get("pilot"):
            continue
        for site in (*SITES, "google"):
            obs = b["sources"][site]
            for isbn in identifiers(row):
                match = next((m for m in obs["candidates"] if number(m.get("isbn")) == isbn), {})
                status = match.get("verdict") or ("error" if obs["errors"] else "not_found")
                result = {"status": status, "url": match.get("url", "")}
                if status == "accepted":
                    result.update(description=match["description"], cover=match["cover"])
                elif match:
                    result.update(title=match.get("display_title", ""), detail=match.get("reason", ""))
                remember(rec, site, isbn, result)
        rec["pilot"] = True
        store.save(row, rec)


def missing(row, rec):
    return {
        field
        for field, present in (
            ("description", row.get("description")),
            ("cover", row.get("russian_cover") and row.get("cover_url")),
        )
        if not present and field not in rec["fields"]
    }


def due(rec, site, isbn, retry_errors=False):
    chk = rec["checks"].get(site + ":" + isbn)
    if not chk:
        return True
    if chk["status"] in ("accepted", "review", "conflict"):
        return False
    if retry_errors and chk["status"] == "error" and time.time() - chk.get("retry_at", 0) >= DAY:
        return True
    interval = DAY if chk["status"] == "error" else 30 * DAY
    return time.time() - chk["at"] >= interval


def apply_fields(row, rec):
    for field, item in rec["fields"].items():
        if field == "description" and not row.get("description"):
            row.update(
                description=item["value"],
                description_language="ru",
                description_source=LABEL[item["source"]],
                description_source_url=item["url"],
            )
        elif field == "cover" and not row.get("russian_cover"):
            row.update(cover_url=item["value"], russian_cover=True, cover_source_url=item["url"])


def apply_to_charts(store, directory=Path(".")):
    for period in ("month", "year"):
        path = directory / f"hardcover-{period}.json"
        if not path.exists():
            continue
        original = path.read_text(encoding="utf8")
        feed = json.loads(original)
        changed = False
        for row in feed["books"]:
            if row.get("edition_status") == "russian_found" and row.get("russian_isbns"):
                before = row.copy()
                apply_fields(row, store.record(row))
                changed |= before != row
        if changed:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(feed, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
            os.replace(tmp, path)


def primary(isbn):
    if isbn.startswith(("978517", "9785271")):
        return "ast"
    if isbn.startswith(("978504", "9785699")):
        return "eksmo"
    return "azbooka"


def process(rows, store, archive, workers, retry_errors=False):
    pending = []
    for row in rows:
        if row.get("edition_status") != "russian_found" or not row.get("russian_isbns"):
            continue
        rec = store.record(row)
        if not identifiers(row):
            if not row.get("description") and rec.get("invalid_isbns") != row["russian_isbns"]:
                rec["invalid_isbns"] = row["russian_isbns"]
                store.save(row, rec)
            continue
        if row.get("description") and row.get("russian_cover") and not rec["checks"]:
            continue
        old = archive.get(row["id"], {})
        nums = identifiers(row)
        if (
            len(nums) == 1
            and nums[0] not in rec.get("excluded_isbns", {})
            and identifiers(old) == nums
            and norm(old.get("title", "")) == norm(row["title"])
        ):
            available = missing(row, rec)
            desc = old.get("description", "") if old.get("description_language") == "ru" else ""
            img = old.get("cover_url", "") if old.get("russian_cover") else ""
            if ("description" in available and desc) or ("cover" in available and img):
                remember(
                    rec,
                    "archive",
                    nums[0],
                    {
                        "status": "matched",
                        "description": desc if "description" in available else "",
                        "cover": img if "cover" in available else "",
                        "url": old.get("edition_source_url") or "",
                    },
                )
                store.save(row, rec)
        pending.append((row, rec))
    for phase in ("primary", "fantlab", "google", "others"):
        jobs = []
        for row, rec in pending:
            fields = missing(row, rec)
            if not fields:
                continue
            for isbn in identifiers(row):
                if isbn in rec.get("excluded_isbns", {}) or rec.get("selected_isbn", isbn) != isbn:
                    continue
                first = primary(isbn)
                sites = (
                    [first]
                    if phase == "primary"
                    else [phase]
                    if phase in ("google", "fantlab")
                    else [s for s in SITES if s != first]
                )
                for site in sites:
                    if due(rec, site, isbn, retry_errors):
                        jobs.append((row, rec, isbn, site))
        print(f"{phase}: {len(jobs)} source/ISBN checks due", flush=True)
        hits = {}
        if phase == "google":
            numbers = list(dict.fromkeys(j[2] for j in jobs))
            for start in range(0, len(numbers), 32):
                batch = numbers[start : start + 32]
                try:
                    hits.update(google_index(batch))
                except (requests.RequestException, ValueError) as exc:
                    for n in batch:
                        hits[n] = exc
                    if getattr(getattr(exc, "response", None), "status_code", 0) in (403, 429):
                        hits.update(dict.fromkeys(numbers[start:], exc))
                        break
        # Parallelize across works. A single work resolves sources and ISBNs in
        # priority order, so a slower response can never replace a preferred one.
        grouped = {}
        for job in jobs:
            grouped.setdefault(job[0]["id"], []).append(job)

        def resolve(items, hits):
            row, rec = items[0][:2]
            for _, _, isbn, site in items:
                fields = missing(row, rec)
                if not fields or rec.get("selected_isbn", isbn) != isbn:
                    continue
                try:
                    if site == "google":
                        if isinstance(hits[isbn], Exception):
                            raise hits[isbn]
                        hit = google(row, isbn, hits[isbn], fields)
                    else:
                        hit = publisher(site, row, isbn, fields)
                except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                    hit = {"status": "error", "detail": str(exc)[:220]}
                key = site + ":" + isbn
                retrying = retry_errors and rec["checks"].get(key, {}).get("status") == "error"
                remember(rec, site, isbn, hit)
                if retrying:
                    rec["checks"][key]["retry_at"] = int(time.time())
            return row, rec

        with cf.ThreadPoolExecutor(workers) as ex:
            futures = [ex.submit(resolve, items, hits) for items in grouped.values()]
            for i, future in enumerate(cf.as_completed(futures), 1):
                row, rec = future.result()
                store.save(row, rec)
                if i % 50 == 0 or i == len(futures):
                    print(f"{phase}: {i}/{len(futures)} works saved", flush=True)
    for row, rec in pending:
        apply_fields(row, rec)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed-pilot")
    parser.add_argument("--apply-only", action="store_true")
    parser.add_argument("--retry-errors-once", action="store_true")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    store = Store("data/edition-enrichment")
    with store.writer():
        rows = json.loads(gzip.decompress(Path("hardcover-mood.json.gz").read_bytes()))["books"]
        if args.seed_pilot:
            seed(store, rows, args.seed_pilot)
        if args.apply_only:
            for row in rows:
                if row.get("edition_status") == "russian_found":
                    apply_fields(row, store.record(row))
        else:
            process(rows, store, load_archive(), args.workers, args.retry_errors_once)
        publish_mood(rows)
        apply_to_charts(store)


if __name__ == "__main__":
    main()
