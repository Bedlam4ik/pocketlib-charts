from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
from ipaddress import IPv4Address
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import update_proxy_feed as collector
from proxy_watchdog import source_health


class ProxyFeedTests(unittest.TestCase):
    def test_watchdog_checks_each_publication_age(self):
        now = datetime.now(timezone.utc)
        for hours, expected in ((0, "fresh"), (2.99, "fresh"), (3, "retry"), (6, "expired"), (-1, "expired")):
            with self.subTest(hours=hours):
                part = {"checked_at": (now - timedelta(hours=hours)).isoformat(), "candidates": ["proxy"]}
                self.assertEqual(source_health(part, now), expected)
        self.assertEqual(source_health({"checked_at": now.isoformat(), "candidates": []}, now), "expired")
        self.assertEqual(source_health({}, now), "expired")

    def test_canonical_proxy_identity_preserves_transport_parameters(self):
        root = "vless://example-user@one.example:443?"
        first = root + "security=tls&type=xhttp&path=%2Fbooks#First"
        equivalent = root + "type=xhttp&path=/books&security=tls#Second"
        different = root + "type=xhttp&path=/catalog&security=tls"
        entries, duplicates = collector.candidates([first, equivalent, different], "freeharbor")
        self.assertEqual(entries, [first.split("#")[0], different])
        self.assertEqual(duplicates, 1)
        entries, duplicates = collector.candidates(
            ["http://93.184.216.1:080", "93.184.216.1:80", "socks5://93.184.216.1:80"], "litport"
        )
        self.assertEqual(entries, ["http://93.184.216.1:80", "socks5://93.184.216.1:80"])
        self.assertEqual(duplicates, 1)

    def test_minimum_uses_recent_published_count(self):
        now = datetime.now(timezone.utc)
        previous = {"checked_at": now.isoformat(), "candidates": ["candidate"] * 64}
        self.assertEqual(collector.minimum_candidates(previous, now), 39)
        self.assertEqual(collector.minimum_candidates(previous, now + timedelta(hours=6)), 4)
        self.assertEqual(collector.minimum_candidates({}, now), 4)

    def test_low_count_tries_the_fallback(self):
        first = BytesIO(b"93.184.216.1:8080\n93.184.216.1:8080\nbad\n")
        fallback = BytesIO(b"\n".join(f"93.184.216.{i}:8080".encode() for i in range(1, 5)))
        with patch.object(collector, "urlopen", side_effect=[first, fallback]) as open_url:
            result = collector.fetch("litport", 4)
        self.assertEqual(open_url.call_count, 2)
        self.assertEqual(result.received, 4)
        self.assertEqual(len(result.candidates), 4)

    def test_geographic_priority_rotates_countries_and_keeps_reserve(self):
        def bounds(first, last):
            return (int(IPv4Address(first)), int(IPv4Address(last)))

        ranges = {"NL": [bounds("192.0.2.1", "192.0.2.254")],
                  "DE": [bounds("198.51.100.1", "198.51.100.254")]}
        nl = [f"http://192.0.2.{i}:80" for i in range(1, 65)]
        de = [f"http://198.51.100.{i}:80" for i in range(1, 9)]
        reserve = ["vless://example.invalid:443"] + [f"http://203.0.113.{i}:80" for i in range(1, 64)]
        entries = reserve + nl + de
        chosen, counts = collector.select_candidates(entries, ranges)
        self.assertEqual(chosen[:4], [nl[0], de[0], nl[1], reserve[0]])
        self.assertEqual(chosen[3::4], reserve[:16])
        self.assertEqual(counts, {"NL": 40, "DE": 8})
        self.assertEqual(len(chosen), 64)
        self.assertEqual(len(set(chosen)), 64)
        self.assertEqual(collector.select_candidates(entries, {})[0], reserve)
        self.assertEqual(collector.select_candidates(nl + de, ranges)[1].total(), 64)
        selected, _ = collector.select_candidates(reserve, {}, ["expired", reserve[2], reserve[1]])
        self.assertEqual(selected[:3], [reserve[2], reserve[1], reserve[0]])
        self.assertEqual(len(selected), 64)

    def test_country_zones_use_secondary_source_on_timeout(self):
        with (patch.object(collector, "PREFERRED_COUNTRIES", ("NL",)),
              patch.object(collector, "urlopen", side_effect=[TimeoutError(), BytesIO(b"# header\n192.0.2.0/24\n")])):
            zones = collector.load_country_ranges()
        self.assertEqual(collector.candidate_country("http://192.0.2.44:80", zones), "NL")

    def test_partial_update_preserves_old_lists_and_reports_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "proxy-candidates.json"
            summary = Path(directory) / "summary.md"
            previous = {"checked_at": datetime.now(timezone.utc).isoformat(), "candidates": ["old"] * 64}
            path.write_text(json.dumps({"version": 1, "feeds": {"monosans": previous, "litport": previous}}))
            new = [f"new-{i}" for i in range(70)]
            results = [
                collector.SourceResult(10, ["weak"]),
                collector.SourceResult(100, new),
                collector.SourceResult(0, []),
            ]
            with (
                patch.object(collector, "OUT", path),
                patch.object(collector, "load_country_ranges", return_value={}),
                patch.object(collector, "fetch", side_effect=lambda name, _: results[list(collector.SOURCES).index(name)]),
                patch.dict(collector.os.environ, GITHUB_STEP_SUMMARY=str(summary)),
                patch("sys.stdout", new_callable=StringIO),
            ):
                collector.main()
            published = json.loads(path.read_bytes())["feeds"]
            self.assertEqual(published["monosans"], previous)
            self.assertEqual(published["litport"]["candidates"], new[:64])
            self.assertNotEqual(published["litport"]["checked_at"], previous["checked_at"])
            self.assertNotIn("freeharbor", published)
            report = summary.read_text(encoding="utf-8")
            self.assertIn("| monosans | 10 | 1 | 39 | 64 |", report)
            self.assertIn("| litport | 100 | 70 | 39 | 64 |", report)
            self.assertIn("ниже порога", report)

    def test_no_accepted_source_leaves_the_file_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "proxy-candidates.json"
            summary = Path(directory) / "summary.md"
            original = b'{"version": 1, "feeds": {}}'
            path.write_bytes(original)
            with (
                patch.object(collector, "OUT", path),
                patch.object(collector, "load_country_ranges", return_value={}),
                patch.object(collector, "fetch", return_value=collector.SourceResult(1, ["weak"])),
                patch.dict(collector.os.environ, GITHUB_STEP_SUMMARY=str(summary)),
                patch("sys.stdout", new_callable=StringIO),
                self.assertRaises(SystemExit),
            ):
                collector.main()
            self.assertEqual(path.read_bytes(), original)
            self.assertIn("Список отсутствует", summary.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
