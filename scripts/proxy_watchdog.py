"""Check publication age and avoid duplicating active proxy collector runs."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from time import sleep

from update_proxy_feed import BASELINE_AGE, OUT, RETRY_AGE, SOURCES, load_feed, source_age, valid_candidates


def source_health(part, now):
    if part is None:
        return "missing"
    age = source_age(part, now)
    if age is None or not valid_candidates(part):
        return "invalid"
    if age >= BASELINE_AGE:
        return "expired"
    return "retry" if age >= RETRY_AGE else "fresh"


def publication_health(path, now):
    feeds, root = load_feed(path)
    health = {}
    for name in SOURCES:
        part = feeds.get(name)
        status = source_health(part, now)
        if status == "missing" and (root == "invalid" or name in feeds):
            status = "invalid"
        health[name] = status, source_age(part, now)
    return health


def active_runs(repo):
    runs = []
    for status in ("queued", "in_progress", "pending", "requested", "waiting"):
        command = [
            "gh", "api", "--paginate", "--slurp",
            f"repos/{repo}/actions/workflows/proxy-candidates.yml/runs?branch=main&status={status}&per_page=100",
        ]
        for attempt in range(3):
            try:
                pages = json.loads(subprocess.check_output(command, timeout=12))
                entries = [run for page in pages for run in page["workflow_runs"]]
                if any(not isinstance(run, dict) or type(run.get("id")) is not int for run in entries):
                    raise ValueError("invalid workflow run")
                runs.extend(entries)
                break
            except (subprocess.SubprocessError, ValueError, KeyError, TypeError):
                if attempt == 2:
                    raise SystemExit(f"Could not determine collector status ({status}).")
                sleep(attempt + 1)
    return runs


def run_state(run, now):
    running = run["status"] == "in_progress"
    timestamp = run.get("run_started_at") if running else run.get("created_at")
    age = source_age({"checked_at": timestamp}, now)
    if age is None:
        return "unknown"
    return "stuck" if age >= timedelta(minutes=15 if running else 30) else "active"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collector-idle", action="store_true")
    parser.add_argument("--post-publish", action="store_true")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    if args.collector_idle:
        runs = active_runs(os.environ["GITHUB_REPOSITORY"])
        for run in runs:
            state = run_state(run, now)
            level = "warning" if state != "active" else "notice"
            print(f"::{level}::Collector run {run['id']}: {run['status']} ({state}).")
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
            out.write(f"idle={'false' if runs else 'true'}\n")
        return

    statuses = publication_health(OUT, now)
    rows = ["## Свежесть списков прокси", "",
            "| Источник | Возраст, с | Осталось до TTL, с | Статус |",
            "| --- | ---: | ---: | --- |"]
    for name, (health, age) in statuses.items():
        seconds = int(age.total_seconds()) if age is not None else None
        remaining = max(0, int((BASELINE_AGE - age).total_seconds())) if age is not None else None
        rows.append(f"| {name} | {seconds if seconds is not None else '—'} | "
                    f"{remaining if remaining is not None else '—'} | {health} |")
        if health not in ("fresh", "retry"):
            print(f"::warning::{name} has no usable published proxy list ({health}).")
    print(f"UTC {now.isoformat(timespec='seconds')}, run {os.environ.get('GITHUB_RUN_ID', 'local')}")
    print("\n".join(rows))
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as out:
            out.write("\n".join(rows) + "\n")
    retry = any(health != "fresh" for health, _ in statuses.values())
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as out:
            out.write(f"retry={'true' if retry else 'false'}\n")
    if args.post_publish and any(health not in ("fresh", "retry") for health, _ in statuses.values()):
        raise SystemExit("Published the useful updates, but at least one source still has no usable list.")


if __name__ == "__main__":
    main()
