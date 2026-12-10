"""Recover a missed daily or weekly schedule once per UTC slot."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
from urllib.parse import urlencode


GRACE = timedelta(minutes=90)
TARGETS = {
    "daily-charts.yml": (False, ()),
    "hardcover.yml": (True, ("hardcover-charts.yml", "pick-menu.yml")),
}
ACTIVE_STATUSES = ("queued", "in_progress", "pending", "requested", "waiting")


def scheduled_slot(now, weekly=False):
    slot = now.replace(hour=8, minute=11, second=0, microsecond=0)
    period = timedelta(days=7 if weekly else 1)
    if weekly:
        slot -= timedelta(days=now.weekday())
    return slot if now >= slot else slot - period


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def runs(repo, workflow, **filters):
    query = urlencode({"branch": "main", "per_page": 100, **filters})
    raw = subprocess.check_output(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/actions/workflows/{workflow}/runs?{query}"],
        timeout=10,
    )
    pages = json.loads(raw)
    if not isinstance(pages, list) or not pages:
        raise ValueError("Missing workflow run pages")
    rows = []
    for page in pages:
        entries = page["workflow_runs"]
        if not isinstance(entries, list) or any(
                not isinstance(row, dict) or type(row.get("id")) is not int for row in entries):
            raise ValueError("Invalid workflow runs")
        rows.extend(entries)
    return rows


def published_catalogues(repo, run_id, weekly):
    required = ({"Publish FantLab progress before starting other sources", "Publish Hardcover data"}
                if weekly else {"Publish Yandex data"})
    raw = subprocess.check_output(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"],
        timeout=10,
    )
    pages = json.loads(raw)
    if not isinstance(pages, list) or not pages or any(not isinstance(p["jobs"], list) for p in pages):
        raise ValueError("Invalid workflow jobs")
    succeeded = {step["name"] for page in pages for job in page["jobs"] for step in job["steps"]
                 if step.get("conclusion") == "success"}
    return required <= succeeded


def check(repo, workflow, weekly, shared, now):
    slot = scheduled_slot(now, weekly)
    if now - slot < GRACE:
        return slot, "waiting for the scheduled run", False

    # GitHub does not expose the intended cron time per run. A scheduled run
    # created in this slot's interval counts, even if it ultimately fails.
    rows = runs(repo, workflow, created=f">={stamp(slot)}")
    marker = f"Catalogue watchdog {stamp(slot)}"
    for row in rows:
        if row.get("event") == "schedule" or (
                row.get("event") == "workflow_dispatch" and row.get("display_title") == marker):
            state = row.get("conclusion") or row["status"]
            return slot, f"slot already covered by run {row['id']} ({state})", False

    for row in rows:
        if (row.get("event") in {"push", "workflow_dispatch"} and row.get("conclusion") == "success"
                and published_catalogues(repo, row["id"], weekly)):
            return slot, f"catalogues already refreshed by run {row['id']}", False

    for candidate in (workflow, *shared):
        for status in ACTIVE_STATUSES:
            active = runs(repo, candidate, status=status)
            if active:
                return slot, f"{candidate} already active (run {active[0]['id']})", False
    return slot, "scheduled run missing", True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dispatch", action="store_true")
    args = parser.parse_args()
    repo = os.environ["GITHUB_REPOSITORY"]
    now = datetime.now(timezone.utc)
    failed = False
    for workflow, (weekly, shared) in TARGETS.items():
        try:
            slot, reason, missing = check(repo, workflow, weekly, shared, now)
            print(f"{workflow} [{stamp(slot)}]: {reason}", flush=True)
            if missing and args.dispatch:
                subprocess.run(
                    ["gh", "workflow", "run", workflow, "--repo", repo, "--ref", "main",
                     "-f", f"watchdog_slot={stamp(slot)}"], check=True, timeout=15)
            elif missing:
                print(f"{workflow}: dry run, would request recovery.", flush=True)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
            print(f"::error::{workflow}: could not verify or recover the schedule ({error}).", flush=True)
            failed = True
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
