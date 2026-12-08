"""Collect public proxy candidates for PocketLib."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import ipaddress
import json
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from urllib.request import urlopen


OUT = Path("proxy-candidates.json")
SOURCES = {
    "monosans": ("https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/all.txt",),
    "litport": (
        "https://raw.githubusercontent.com/litportnet/free-proxy-list/live/proxies/https.txt",
        "https://litport.net/api/free-proxy?list=https&limit=32&format=txt-proto",
    ),
    "freeharbor": ("https://raw.githubusercontent.com/Leechuihui/FreeHarbor/main/sub/verified.txt",),
}


def candidates(body, name):
    found = {}
    for address in body.splitlines():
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
    return list(found)[:64]


def fetch(name):
    for address in SOURCES[name]:
        try:
            with urlopen(address, timeout=12) as response:
                body = response.read(2 * 1024 * 1024 + 1)
            if len(body) <= 2 * 1024 * 1024 and (entries := candidates(body.decode("utf-8-sig"), name)):
                return entries
        except (OSError, ValueError):
            continue
    return []


def main():
    old = json.loads(OUT.read_bytes()) if OUT.exists() else {}
    feeds = old.get("feeds", {})
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with ThreadPoolExecutor(max_workers=len(SOURCES)) as pool:
        results = dict(zip(SOURCES, pool.map(fetch, SOURCES)))
    if not any(results.values()):
        raise SystemExit("All sources unavailable. Last published file retained.")
    for name, entries in results.items():
        if entries:
            feeds[name] = {"checked_at": now, "candidates": entries}
        print(f"{name}: {len(entries)} fresh candidates")
    pending = OUT.with_suffix(".tmp")
    pending.write_text(json.dumps({"version": 1, "feeds": feeds}, indent=2) + "\n", encoding="utf-8")
    pending.replace(OUT)


if __name__ == "__main__":
    main()
