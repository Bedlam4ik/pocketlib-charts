"""Durable, work-ID keyed bibliographic metadata shared by the weekly builders."""
import gzip
import json
import os
import re
from reviewed_editions import review
import tempfile
import time
from pathlib import Path

FILENAME = "data/russian-editions.json.gz"
MONTH = 30 * 86400
DAY = 86400


def load_archive(directory=Path(".")):
    path = Path(directory) / FILENAME
    if not path.exists():
        return {}
    with gzip.open(path, "rt", encoding="utf-8") as source:
        data = json.load(source)
    if data["schema_version"] != 1:
        raise ValueError("Unsupported Russian edition archive schema")
    return {row["id"]: row for row in data["books"]}


def save_archive(archive, directory=Path(".")):
    path = Path(directory) / FILENAME
    data = {"schema_version": 1, "books": [archive[key] for key in sorted(archive)]}
    payload = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    if path.exists() and gzip.decompress(path.read_bytes()) == payload:
        return
    blob = gzip.compress(payload, mtime=0)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temporary = out.name
        out.write(blob)
    try:
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def remember(archive, row):
    record = archive.setdefault(row["id"], {"id": row["id"]})
    review(record)
    review(row)
    for key in ("original_title", "authors"):
        if row.get(key):
            record[key] = row[key]
    if row.get("fallback_checked"):
        record["fallback_checked"] = max(record.get("fallback_checked", 0), row["fallback_checked"])
    if row.get("edition_status") != "russian_found":
        if row.get("translation_kind") and row.get("translation_url") and record.get("edition_status") != "russian_found":
            for key in ("title", "translation_kind", "translation_url", "description", "description_language"):
                if row.get(key):
                    record[key] = row[key]
        return
    if not row.get("title"):
        return
    if record.get("title") and (record["title"] != row["title"] or (row.get("russian_isbns") and record.get("russian_isbns") and set(row["russian_isbns"]).isdisjoint(record["russian_isbns"]))):
        # Keep metadata belonging to the selected edition together.
        for key in ("edition_relation", "collection_title", "russian_isbns", "russian_edition_id", "cover_url", "russian_cover", "edition_source",
                    "edition_source_url", "fallback_source", "translation_kind", "translation_url", "cover_source_url",
                    "description","description_language","description_source","description_source_url"):
            record.pop(key, None)
    record.update(title=row["title"], edition_status="russian_found")
    for key in ("edition_relation", "collection_title", "russian_isbns", "russian_edition_id", "edition_source", "edition_source_url", "fallback_source"):
        if row.get(key):
            record[key] = row[key]
    if row.get("cover_source_url"):
        record["cover_source_url"] = row["cover_source_url"]
    if row.get("russian_cover") and row.get("cover_url"):
        record.update(cover_url=row["cover_url"], russian_cover=True)
    desc = row.get("description")
    if desc and (row.get("description_language") == "ru" or
                 ("description_language" not in row and len(re.findall("[А-Яа-яЁё]", desc)) > len(desc) / 3)):
        record.update(description=desc, description_language="ru")
        if row.get("description_source_url"):
            record["description_source_url"] = row["description_source_url"]
        if row.get("description_source"):
            record["description_source"] = row["description_source"]


class GoodreadsDeferred(Exception):
    """A Goodreads check should resume after the source becomes available."""


def due(record, source):
    check = record.get("checks", {}).get(source)
    if check and check["status"] == "deferred":
        return record.get("edition_status") != "russian_found"
    last_checked = check["at"] if check else record.get("fallback_checked", 0)
    force_since = int(os.getenv("FORCE_MISSING_SINCE") or 0)
    if source != "metadata" and record.get("edition_status") != "russian_found" and last_checked < force_since:
        return True
    if check:
        return time.time() - check["at"] >= (DAY if check["status"] == "error" else MONTH)
    # Older snapshots contain one timestamp for the entire fallback chain.
    return not record.get("fallback_checked") or time.time() - record["fallback_checked"] >= MONTH


def mark(record, source, status):
    record.setdefault("checks", {})[source] = {"status": status, "at": int(time.time())}
