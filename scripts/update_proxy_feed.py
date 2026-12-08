"""Collect public proxy candidates for PocketLib."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import os
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from urllib.request import urlopen


OUT = Path("proxy-candidates.json")
PUBLISH_LIMIT = 64
MIN_CANDIDATES = 4
BASELINE_AGE = timedelta(hours=6)  # The reader ignores older parts of the feed.
SOURCES = {
    "monosans": ("https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/all.txt",),
    "litport": (
        "https://raw.githubusercontent.com/litportnet/free-proxy-list/live/proxies/https.txt",
        "https://litport.net/api/free-proxy?list=https&limit=32&format=txt-proto",
    ),
    "freeharbor": ("https://raw.githubusercontent.com/Leechuihui/FreeHarbor/main/sub/verified.txt",),
}


@dataclass(frozen=True)
class SourceResult:
    received: int
    candidates: list[str]


def candidates(lines, name):
    found = {}
    for address in lines:
        address = address.strip()
        if not address or len(address) >= 4096:
            continue
        if name == "litport" and "://" not in address:
            address = "http://" + address
        try:
            url = urlsplit(address)
            if not url.hostname or not url.port:
                continue
            if name == "freeharbor":
                query = parse_qs(url.query)
                kind = query.get("type", [""])[0]
                security = query.get("security", [""])[0]
                if url.scheme != "vless" or not url.username or url.password or not (
                    security == "reality" and kind in ("", "raw", "tcp") or
                    security == "tls" and kind == "xhttp"
                ):
                    continue
                try:
                    if not ipaddress.IPv4Address(url.hostname).is_global:
                        continue
                except ipaddress.AddressValueError:
                    if "." not in url.hostname or ":" in url.hostname:
                        continue
                address = url._replace(fragment="").geturl()
            elif url.scheme not in ("http", "socks5") or url.username or url.path or url.query or url.fragment or (
                not ipaddress.IPv4Address(url.hostname).is_global
            ):
                continue
            found.setdefault(address, None)
        except ValueError:
            continue
    return list(found)


def fetch(name, minimum):
    best = SourceResult(0, [])
    for address in SOURCES[name]:
        try:
            with urlopen(address, timeout=12) as response:
                body = response.read(2 * 1024 * 1024 + 1)
            if len(body) > 2 * 1024 * 1024:
                continue
            lines = [line for line in body.decode("utf-8-sig").splitlines() if line.strip()]
            result = SourceResult(len(lines), candidates(lines, name))
            if len(result.candidates) >= minimum:
                return result
            if (len(result.candidates), result.received) > (len(best.candidates), best.received):
                best = result
        except (OSError, ValueError):
            continue
    return best


def minimum_candidates(part, now):
    try:
        previous = datetime.fromisoformat(part.get("checked_at", ""))
        age = now - previous
    except (TypeError, ValueError):
        return MIN_CANDIDATES
    if not timedelta() <= age < BASELINE_AGE:
        return MIN_CANDIDATES
    previous_count = len(part.get("candidates", []))
    return max(MIN_CANDIDATES, (previous_count * 3 + 4) // 5)


def report(rows):
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as out:
            out.write("## Сбор прокси PocketLib\n\n")
            out.write("| Источник | Получено | Валидных уникальных | Порог | В файле | Последнее обновление списка (UTC) | Результат |\n")
            out.write("| --- | ---: | ---: | ---: | ---: | --- | --- |\n")
            for row in rows:
                out.write("| " + " | ".join(map(str, row)) + " |\n")
    for row in rows:
        print(" · ".join(map(str, row)))


def main():
    old = json.loads(OUT.read_bytes()) if OUT.exists() else {}
    feeds = old.get("feeds", {})
    now = datetime.now(timezone.utc)
    stamp = now.isoformat(timespec="seconds")
    minimums = {name: minimum_candidates(feeds.get(name, {}), now) for name in SOURCES}
    with ThreadPoolExecutor(max_workers=len(SOURCES)) as pool:
        results = list(pool.map(fetch, SOURCES, minimums.values()))
    updated = False
    rows = []
    for (name, minimum), result in zip(minimums.items(), results):
        previous = feeds.get(name, {})
        if len(result.candidates) >= minimum:
            feeds[name] = {"checked_at": stamp, "candidates": result.candidates[:PUBLISH_LIMIT]}
            updated = True
            status = "Обновлён"
        else:
            reason = "нет валидных записей" if not result.candidates else "ниже порога"
            status = f"Сохранён прежний список ({reason})" if previous else f"Список отсутствует ({reason})"
        part = feeds.get(name, {})
        rows.append((name, result.received, len(result.candidates), minimum,
                     len(part.get("candidates", [])), part.get("checked_at", "—"), status))
    report(rows)
    if not updated:
        raise SystemExit("No source passed the quality check. Last published file retained.")
    pending = OUT.with_suffix(".tmp")
    pending.write_text(json.dumps({"version": 1, "feeds": feeds}, indent=2) + "\n", encoding="utf-8")
    pending.replace(OUT)


if __name__ == "__main__":
    main()
