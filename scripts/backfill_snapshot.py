"""Standalone classification pass. Only its progress and report files are writable."""
import gzip
import json
import time
import os
import subprocess
from collections import Counter
from pathlib import Path

from fantlab_backfill import capture
from update import CATALOGUE_ERRORS, catalogue_json, find_fantlab_work


def read(name):
    data = Path(name).read_bytes()
    return json.loads(gzip.decompress(data) if name.endswith(".gz") else data)


def write(name, obj):
    path = Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    data = json.dumps(obj, ensure_ascii=False, indent=2).encode()
    temp.write_bytes(gzip.compress(data, mtime=0) if name.endswith(".gz") else data)
    temp.replace(path)


def main():
    snapshot = read("mood-sync/index.json")["full"]
    books = read("hardcover-mood.json.gz")["books"]
    cache = {b["id"]-10**9: b for b in read("data/fantlab-curated.json") if b.get("fantlab_tags")}
    cache.update({b["source_work_id"]: b for b in read("data/fantlab-native.json.gz")["books"] if b.get("fantlab_tags")})
    name = "data/classification-progress.json.gz"
    state = read(name) if Path(name).exists() else {"revision": snapshot, "results": {}}
    current = {b["id"]: b for b in books}
    # IDs are stable within each provider. Never reuse a conflicting work link.
    archive = {}
    for key, rec in state["results"].items():
        book = current.get(int(key))
        if not book or rec["status"] == "error":
            continue
        if book.get("fantlab_work_id") and book["fantlab_work_id"] != rec.get("fantlab_work_id"):
            continue
        if state["revision"] != snapshot and rec["status"] not in ("found", "cached"):
            continue
        archive[int(key)] = rec
    queue = []
    for b in books:
        key = b["id"]
        if key in archive:
            continue
        wid = b.get("fantlab_work_id")
        known = cache.get(wid, {})
        if known.get("fantlab_tag_votes"):
            archive[key] = dict(status="cached", fantlab_work_id=wid, fantlab_tags=known["fantlab_tags"], fantlab_tag_votes=known["fantlab_tag_votes"])
        elif not wid and not b.get("authors"):
            archive[key] = dict(status="missing_author")
        else:
            queue.append(b)
    queue.sort(key=lambda b: not b.get("fantlab_work_id"))

    def save(status):
        counts = Counter(r["status"] for r in archive.values())
        summary = dict(status=status, total=len(books), pending=len(books)-len(archive), counts=dict(counts), updated=time.strftime("%Y-%m-%d %H:%M:%S"))
        write(name, dict(revision=snapshot, results=archive))
        write("reports/classification-report.json", summary)
        print(summary, flush=True)
        if os.getenv("PUBLISH_CLASSIFICATIONS") == "1" and status != "starting":
            subprocess.run(["bash", "scripts/publish-charts.sh", name], check=True)

    save("starting")
    failures = 0
    for i, b in enumerate(queue, 1):
        wid = b.get("fantlab_work_id")
        rec = {"fantlab_work_id": wid} if wid else {}
        try:
            work = (catalogue_json("https://api.fantlab.ru", f"/work/{int(wid)}/extended") if wid
                    else find_fantlab_work(b, b.get("isbns") or [], b["authors"]))
            if work:
                capture(rec, work)
                rec["status"] = rec.pop("checks")["fantlab_classes"]["status"]
                rec["title"] = work.get("work_name")
                rec["original"] = work.get("work_name_orig")
            else:
                rec["status"] = "unmatched"
            failures = 0
        except CATALOGUE_ERRORS as exc:
            rec.update(status="error", reason=type(exc).__name__, http=getattr(getattr(exc, "response", None), "status_code", None))
            failures += 1
            print(i, b["id"], rec["reason"], rec["http"], flush=True)
        archive[b["id"]] = rec
        if i % 20 == 0:
            save("running")
        if failures >= 3:
            save("paused")
            raise SystemExit("Three consecutive FantLab errors. Restart to resume.")
        time.sleep(.3)
    if any(r["status"] == "error" for r in archive.values()):
        save("completed_with_errors")
        raise SystemExit("Some requests failed. Restart to retry only errors.")
    save("completed")


if __name__ == "__main__":
    main()
