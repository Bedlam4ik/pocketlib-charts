"""Collect public proxy candidates for PocketLib."""
from bisect import bisect_right
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import ipaddress
from itertools import zip_longest
import json
import os
from pathlib import Path
from time import sleep
from urllib.parse import parse_qs, parse_qsl, unquote, urlsplit
from urllib.request import urlopen


OUT = Path("proxy-candidates.json")
PUBLISH_LIMIT = 64
MIN_CANDIDATES = 4
BASELINE_AGE = timedelta(hours=6)  # The reader ignores older parts of the feed.
PREFERRED_COUNTRIES = ("NL", "DE", "FI", "SE")
COUNTRY_ZONES = "https://www.ipdeny.com/ipblocks/data/aggregated/"
COUNTRY_FALLBACK = "https://raw.githubusercontent.com/ipverse/geo-ip-blocks/master/country/"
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
    duplicates: int = 0


def candidates(lines, name):
    found = {}
    duplicates = 0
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
            key = (url.scheme, url.hostname, url.port)
            if name == "freeharbor":
                # Stable sorting keeps the original order of repeated values.
                params = tuple(sorted(parse_qsl(url.query, keep_blank_values=True), key=lambda pair: pair[0]))
                key += (unquote(url.username), params)
            if key in found:
                duplicates += 1
            else:
                found[key] = address if name == "freeharbor" else f"{url.scheme}://{url.hostname}:{url.port}"
        except ValueError:
            continue
    return list(found.values()), duplicates


def fetch(name, minimum):
    best = SourceResult(0, [])
    for address in SOURCES[name]:
        try:
            with urlopen(address, timeout=12) as response:
                body = response.read(2 * 1024 * 1024 + 1)
            if len(body) > 2 * 1024 * 1024:
                continue
            lines = [line for line in body.decode("utf-8-sig").splitlines() if line.strip()]
            entries, duplicates = candidates(lines, name)
            result = SourceResult(len(lines), entries, duplicates)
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


def load_country_ranges():
    ranges = {}
    for index, country in enumerate(PREFERRED_COUNTRIES):
        if index:
            sleep(0.5)  # IPdeny asks clients to space zone downloads.
        code = country.lower()
        for source in (f"{COUNTRY_ZONES}{code}-aggregated.zone", f"{COUNTRY_FALLBACK}{code}/{code}-ipv4.txt"):
            try:
                with urlopen(source, timeout=5) as response:
                    body = response.read(512 * 1024 + 1)
                if len(body) > 512 * 1024:
                    continue
                lines = [line.strip() for line in body.decode("utf-8").splitlines()]
                networks = [ipaddress.IPv4Network(line) for line in lines if line and not line.startswith("#")]
                if networks:
                    ranges[country] = [
                        (int(network.network_address), int(network.broadcast_address))
                        for network in ipaddress.collapse_addresses(networks)
                    ]
                    break
            except (OSError, ValueError):
                continue
    return ranges


def candidate_country(address, ranges):
    try:
        ip = int(ipaddress.IPv4Address(urlsplit(address).hostname))
    except ValueError:
        return ""
    for country, blocks in ranges.items():
        index = bisect_right(blocks, (ip, 2**32 - 1)) - 1
        if index >= 0 and ip <= blocks[index][1]:
            return country
    return ""


def select_candidates(entries, ranges, previous=()):
    if not ranges:
        available = dict.fromkeys(entries)
        selected = [address for address in dict.fromkeys(previous) if address in available]
        for address in selected:
            available.pop(address)
        return (selected + list(available))[:PUBLISH_LIMIT], Counter()
    groups = {country: [] for country in ranges}
    reserve = deque()
    for address in entries:
        country = candidate_country(address, ranges)
        if country:
            groups[country].append((address, country))
        else:
            reserve.append(address)
    preferred = deque(pair for group in zip_longest(*groups.values()) for pair in group if pair is not None)
    counts = Counter()
    selected = []
    for index in range(min(PUBLISH_LIMIT, len(entries))):
        if preferred and (index % 4 != 3 or not reserve):
            address, country = preferred.popleft()
            counts[country] += 1
        else:
            address = reserve.popleft()
        selected.append(address)
    return selected, counts


def report(rows):
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as out:
            out.write("## Сбор прокси PocketLib\n\n")
            out.write("| Источник | Получено | Валидных уникальных | Порог | В файле | Дубли | Приоритетные страны в обновлении | Последнее обновление списка (UTC) | Результат |\n")
            out.write("| --- | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |\n")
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
    with ThreadPoolExecutor(max_workers=len(SOURCES) + 1) as pool:
        country_lookup = pool.submit(load_country_ranges)
        results = list(pool.map(fetch, SOURCES, minimums.values()))
        ranges = country_lookup.result()
    print("Country zones: " + (", ".join(ranges) or "unavailable; preserving published order for still-listed candidates"))
    updated = False
    rows = []
    for (name, minimum), result in zip(minimums.items(), results):
        previous = feeds.get(name, {})
        countries = "—"
        if len(result.candidates) >= minimum:
            selected, counts = select_candidates(result.candidates, ranges, previous.get("candidates", []))
            feeds[name] = {"checked_at": stamp, "candidates": selected}
            if ranges:
                countries = ", ".join(f"{country} {counts[country]}" for country in ranges)
            updated = True
            status = "Обновлён"
        else:
            reason = "нет валидных записей" if not result.candidates else "ниже порога"
            status = f"Сохранён прежний список ({reason})" if previous else f"Список отсутствует ({reason})"
        part = feeds.get(name, {})
        rows.append((name, result.received, len(result.candidates), minimum,
                     len(part.get("candidates", [])), result.duplicates, countries, part.get("checked_at", "—"), status))
    report(rows)
    if not updated:
        raise SystemExit("No source passed the quality check. Last published file retained.")
    pending = OUT.with_suffix(".tmp")
    pending.write_text(json.dumps({"version": 1, "feeds": feeds}, indent=2) + "\n", encoding="utf-8")
    pending.replace(OUT)


if __name__ == "__main__":
    main()
