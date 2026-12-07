"""Blind regression run on audited work IDs. Run from the feed checkout."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
from pathlib import Path

from update import FANTLAB_WORKS, VERIFIED_LOCAL_TITLES
from update_mood import enrich_missing, VERIFIED_MOOD_EDITIONS


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--misses-from", type=Path)
    args = cli.parse_args()
    audit = json.loads(Path("tests/fixtures/biographies-edition-audit.json").read_bytes())
    cohort = {a["id"]: a for a in audit if a["status"] == "confirmed"}
    if args.misses_from:
        misses = {r["id"] for r in json.loads(args.misses_from.read_bytes()) if not r["found"]}
        cohort = {k:v for k,v in cohort.items() if k in misses}
    assert not (set(cohort) & (VERIFIED_LOCAL_TITLES.keys() | VERIFIED_MOOD_EDITIONS.keys() | FANTLAB_WORKS.keys()))
    feed = json.loads(gzip.decompress(Path("hardcover-mood.json.gz").read_bytes()))["books"]
    rows = [{"id": b["id"], "title": b["original_title"], "original_title": b["original_title"],
             "authors": b["authors"], "isbns": b["isbns"], "edition_status": "unconfirmed"}
            for b in feed if b["id"] in cohort]
    if set(cohort) != {b["id"] for b in rows}:
        raise ValueError("The feed no longer covers the audit cohort; use the original feed snapshot")

    def lookup(row):
        archive = {}
        enrich_missing([row], archive)
        expected = cohort[row["id"]]
        predicted = row.get("russian_isbns", [])
        result = {"id": row["id"], "original": row["original_title"], "found": row.get("title") if
                  row["edition_status"] == "russian_found" else None, "isbns": predicted,
                  "source": row.get("edition_source"), "url": row.get("edition_source_url"),
                  "expected_isbn": expected["isbn"], "expected_url": expected["url"],
                  "exact_isbn": str(expected["isbn"]).replace("-", "") in predicted,
                  "checks": {k:v["status"] for k,v in archive[row["id"]].get("checks", {}).items()},
                  "errors": {k:v["detail"] for k,v in archive[row["id"]].get("checks", {}).items() if "detail" in v}}
        print(row["id"], result["found"] or "-", flush=True)
        return result

    with ThreadPoolExecutor(5) as pool:
        results = list(pool.map(lookup,rows))
    args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2)+"\n", encoding="utf8")


if __name__ == "__main__":
    main()
