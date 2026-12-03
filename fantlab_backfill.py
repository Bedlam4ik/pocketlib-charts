"""Independent FantLab classification pass. Never changes edition metadata."""
import time
from collections import Counter

from edition_archive import DAY, MONTH, mark, save_archive

SOURCE = "fantlab_classes"


def capture(record, work):
    from fantlab_catalog import classifier_fields

    if not isinstance(work, dict):
        raise ValueError("Malformed FantLab work")
    work_id = int(work["work_id"])
    if work_id <= 0 or record.get("fantlab_work_id", work_id) != work_id:
        raise ValueError("Unexpected FantLab work ID")
    record["fantlab_work_id"] = work_id
    if "classificatory" not in work:
        raise ValueError("Incomplete FantLab work")
    try:
        fields = classifier_fields(work)
    except (AttributeError, OverflowError) as exc:
        raise ValueError("Malformed FantLab classifier") from exc
    if fields["fantlab_tags"]:
        record.update(fields)
        mark(record, SOURCE, "found")
    else:
        # A temporarily empty response must not erase an earlier classification.
        mark(record, SOURCE, "empty")


def backfill(rows, archive, *, limit=100, seconds=180, checkpoint=save_archive):
    from update import CATALOGUE_ERRORS, catalogue_json, find_fantlab_work

    now = time.time()
    queue, stats = [], Counter()
    by_work = {r["fantlab_work_id"]: r for r in archive.values()
               if r.get("fantlab_work_id") and r.get("fantlab_tags")}
    for row in rows:
        if row.get("source") == "FantLab" or not row.get("original_title"):
            continue
        rec = archive.setdefault(row["id"], {"id": row["id"]})
        if rec.get("fantlab_tags"):
            continue
        checks = rec.get("checks", {})
        check = checks.get(SOURCE, {})
        known = rec.get("fantlab_work_id")
        if known in by_work:
            source = by_work[known]
            rec["fantlab_tags"] = source["fantlab_tags"]
            rec["fantlab_tag_votes"] = source.get("fantlab_tag_votes", {})
            mark(rec, SOURCE, "found")
            stats["reused"] += 1
            continue
        if not known and not check:
            check = checks.get("fantlab", {})
        at = check.get("at", 0)
        if now - at < (DAY if check.get("status") == "error" else MONTH):
            continue
        queue.append((not bool(known), at, row["id"], row, rec))
    deadline = time.monotonic() + seconds
    attempts = failures = 0
    for _, _, _, row, rec in sorted(queue, key=lambda x: x[:3])[:limit]:
        if time.monotonic() >= deadline or failures >= 3:
            break
        known = rec.get("fantlab_work_id")
        try:
            if known:
                work = catalogue_json("https://api.fantlab.ru", f"/work/{int(known)}/extended")
                if not work:
                    raise ValueError("Missing work by ID")
            else:
                work = find_fantlab_work(row, row.get("isbns") or [], row.get("authors") or [])
            if work:
                capture(rec, work)
            else:
                mark(rec, SOURCE, "unmatched")
            failures = 0
        except CATALOGUE_ERRORS as exc:
            mark(rec, SOURCE, "error")
            rec["checks"][SOURCE]["reason"] = type(exc).__name__
            failures += 1
        stats[rec["checks"][SOURCE]["status"]] += 1
        attempts += 1
        if attempts % 20 == 0:
            checkpoint(archive)
    if attempts % 20 or stats["reused"]:
        checkpoint(archive)
    stats["pending"] = len(queue) - attempts
    print("FantLab classification:", dict(stats), flush=True)
    return stats
