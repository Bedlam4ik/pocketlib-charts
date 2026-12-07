"""Merge native FantLab recommendations without changing existing PocketLib work IDs."""
import gzip
import json
from pathlib import Path

from fantlab_signals import apply_signals, intense_comedy

DATA = Path(__file__).resolve().parent.parent / "data"
OFFSET = 1_000_000_000
EDITION_FIELDS = (
    "title", "russian_isbns", "edition_status", "edition_source", "edition_source_url",
    "russian_cover", "cover_url", "cover_source_url", "description", "description_source",
    "description_language", "description_source_url", "edition_relation", "collection_title",
)


def native_books():
    with gzip.open(DATA / "fantlab-native.json.gz", "rt", encoding="utf8") as src:
        rows = {b["id"]: b for b in json.load(src)["books"]}
    for reviewed in json.loads((DATA / "fantlab-reviewed-works.json").read_bytes())["books"]:
        row = rows.setdefault(reviewed["id"], dict(reviewed))
        row["reviewed_genres"] = reviewed["reviewed_genres"]
        if reviewed.get("hardcover_id"):
            row.setdefault("hardcover_id", reviewed["hardcover_id"])
    return list(rows.values())


def use_confirmed_edition(row, native):
    if row.get("edition_status") == "russian_found" or native.get("edition_status") != "russian_found":
        return
    for key in (*EDITION_FIELDS, "russian_edition_id", "fallback_source", "translation_kind", "translation_url"):
        row.pop(key, None)
    row.update({key: native[key] for key in EDITION_FIELDS if key in native})
    row.setdefault("edition_source", "Фантлаб")
    row.setdefault("russian_isbns", [])


def seed_confirmed(rows, native):
    """Resolve trusted cross-source links before scheduling external edition lookups."""
    by_id = {b["hardcover_id"]: b for b in native if b.get("hardcover_id")}
    for row in rows:
        if row["id"] in by_id:
            use_confirmed_edition(row, by_id[row["id"]])


def merge_weights(target, other, keys, weights):
    scores = {}
    for row in (target, other):
        values = row.get(weights) or []
        for i, key in enumerate(row.get(keys) or []):
            weight = values[i] if i < len(values) else 0
            scores[key] = max(weight, scores.get(key, 0))
    if scores:
        target[keys], target[weights] = list(scores), list(scores.values())


def merge_signals(row, book):
    if intense_comedy(row) or intense_comedy(book):
        row["intense_excluded_humor"] = True
    merge_weights(row, book, "genres", "genre_weights")
    merge_weights(row, book, "moods", "mood_weights")
    for key in ("top_moods", "fantlab_genres", "fantlab_presets"):
        if book.get(key):
            row[key] = list(dict.fromkeys((row.get(key) or []) + book[key]))
    if book.get("intense"):
        row["intense"] = True
        row["intense_score"] = max(row.get("intense_score") or 0, book.get("intense_score") or 1)


def work_key(row):
    return row["title"].strip().casefold(), tuple(sorted(a.strip().casefold() for a in row["authors"]))


def add_curated(rows, native=None, curated=None):
    if native is None:
        native = native_books()
    if curated is None:
        curated = json.loads((DATA / "fantlab-curated.json").read_bytes())
    rows = [row for row in rows if row.get("source") != "FantLab"]
    by_id = {row["id"]: row for row in rows}
    by_work = {r["fantlab_work_id"]: r for r in rows if r.get("fantlab_work_id")}
    by_key = {}
    for row in rows:
        by_key.setdefault(work_key(row), []).append(row)
    by_edition = {}
    for row in rows:
        if row.get("edition_relation") != "contents":
            for isbn in row.get("russian_isbns") or []:
                by_edition.setdefault((isbn, row["title"].casefold()), set()).add(row["id"])
    native_rows = {b["id"]: dict(b) for b in native}
    for old in curated:
        current = native_rows.get(old["id"])
        if current is None:
            native_rows[old["id"]] = dict(old)
        else:
            merge_signals(current, old)
    for book in native_rows.values():
        apply_signals(book)
        reviewed = book.pop("reviewed_genres", [])
        book.pop("review_evidence", None)
        if reviewed:
            labels = ["memoir" if g == "biography-memoir" else g for g in reviewed]
            merge_weights(book, {"genres": labels, "genre_weights": [1000] * len(labels)},
                          "genres", "genre_weights")
            book["fantlab_genres"] = sorted(set(book.get("fantlab_genres", [])) | set(reviewed))
        book["fantlab_work_id"] = book["id"] - OFFSET
        candidates = by_key.get(work_key(book), [])
        matched = by_id.get(book.get("hardcover_id")) or by_work.get(book["fantlab_work_id"])
        if matched is None and not book.get("hardcover_id") and len(candidates) == 1:
            matched = candidates[0]
        if matched is None and not book.get("hardcover_id") and book.get("edition_relation") != "contents":
            owners = set().union(*(by_edition.get((isbn, book["title"].casefold()), set())
                                   for isbn in book.get("russian_isbns") or []))
            if len(owners) == 1:
                candidate = by_id[next(iter(owners))]
                authors = {name.casefold() for name in book.get("original_authors") or []}
                if authors and authors == {name.casefold() for name in candidate["authors"]}:
                    matched = candidate
        if matched is not None and matched.get("fantlab_work_id", book["fantlab_work_id"]) == book["fantlab_work_id"]:
            use_confirmed_edition(matched, book)
            merge_signals(matched, book)
            if book.get("fantlab_tag_votes"):
                matched["fantlab_tag_votes"] = book["fantlab_tag_votes"]
            matched["fantlab_work_id"] = book["fantlab_work_id"]
            if book.get("fantlab_series_id"):
                matched["fantlab_series_id"] = book["fantlab_series_id"]
        else:
            for key in ("fantlab_tags", "hardcover_id", "source_work_id"):
                book.pop(key, None)
            rows.append(book)
    for row in rows:
        if intense_comedy(row):
            row["intense_excluded_humor"] = True
            row["intense"] = False
            row["intense_score"] = 0
            if "p-intense" in (row.get("fantlab_presets") or []):
                row["fantlab_presets"].remove("p-intense")
    return rows
