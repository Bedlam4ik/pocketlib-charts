"""Check the age of each published proxy list."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path

from update_proxy_feed import BASELINE_AGE, OUT, SOURCES


RETRY_AGE = timedelta(hours=3)


def source_age(part, now):
    if not isinstance(part, dict):
        return None
    try:
        age = now - datetime.fromisoformat(part["checked_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return age if timedelta(minutes=-10) <= age else None


def source_health(part, now):
    age = source_age(part, now)
    if age is None or age >= BASELINE_AGE or not part.get("candidates"):
        return "expired"
    return "retry" if age >= RETRY_AGE else "fresh"


def main():
    now = datetime.now(timezone.utc)
    try:
        published = json.loads(OUT.read_bytes())
    except (FileNotFoundError, ValueError):
        published = {}
    feeds = published.get("feeds", {}) if isinstance(published, dict) and published.get("version") == 1 else {}
    if not isinstance(feeds, dict):
        feeds = {}
    rows = ["## Свежесть списков прокси", "", "| Источник | Возраст списка | Статус |",
            "| --- | ---: | --- |"]
    retry = False
    for name in SOURCES:
        part = feeds.get(name, {})
        health = source_health(part, now)
        age = source_age(part, now)
        age_label = "—" if age is None else f"{max(0, int(age.total_seconds()) // 60)} мин."
        status = {"fresh": "Свежий", "retry": "Нужно обновить", "expired": "Просрочен или отсутствует"}[health]
        rows.append(f"| {name} | {age_label} | {status} |")
        if health == "expired":
            print(f"::warning::{name} has no usable published proxy list")
        retry |= health != "fresh"
    print("\n".join(rows))
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as out:
        out.write("\n".join(rows) + "\n")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
        out.write(f"retry={'true' if retry else 'false'}\n")


if __name__ == "__main__":
    main()
