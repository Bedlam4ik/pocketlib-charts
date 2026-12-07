"""Compare this refresh with its published input, retaining evidence for review."""
import json
from collections import Counter
from pathlib import Path


def write_report(before, rows, archive):
    current = {r["id"]: r for r in rows}
    audit = []
    gains = Counter()
    sources = Counter()
    for key, row in current.items():
        old = before.get(key, {})
        if row.get("description") and not old.get("description"):
            gains["descriptions"] += 1
            sources[row.get("description_source") or "unspecified"] += 1
        if row.get("russian_cover") and not old.get("russian_cover"):
            gains["edition_covers"] += 1
    for key, old in before.items():
        if old.get("edition_status") != "unconfirmed":
            continue
        row = current.get(key, {})
        record = archive.get(key, {})
        audit.append({"id":key, "original":old.get("original_title"),"authors":old.get("authors"),
                      "result":{f:row.get(f) for f in ("edition_status","title","russian_isbns","edition_source","edition_source_url","cover_url","description")},
                      "checks":record.get("checks",{})})
    summary = {"previously_unconfirmed":len(audit),
               "confirmed":sum(a["result"]["edition_status"]=="russian_found" for a in audit),
               "new_works":len(current.keys()-before.keys()),"fields_gained":dict(gains),
               "description_sources":dict(sources), "source_errors":dict(Counter(
                   name for a in audit for name,c in a["checks"].items() if c["status"]=="error"))}
    report = Path("reports/refresh-review.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({"summary":summary,"books":audit},ensure_ascii=False,indent=2),encoding="utf8")
    print(json.dumps(summary,ensure_ascii=False),flush=True)
