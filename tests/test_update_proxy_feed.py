from datetime import datetime, timedelta, timezone
from email.message import Message
from io import BytesIO, StringIO
from ipaddress import IPv4Address
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import update_proxy_feed as collector
import proxy_watchdog as watchdog


class ProxyFeedTests(unittest.TestCase):
    def test_watchdog_checks_each_publication_age(self):
        now = datetime.now(timezone.utc)
        for seconds, expected in ((0, "fresh"), (5399, "fresh"), (5400, "retry"),
                                  (5401, "retry"), (178 * 60, "retry"), (21599, "retry"),
                                  (21600, "expired"), (21601, "expired"), (-1, "invalid")):
            with self.subTest(seconds=seconds):
                part = {"checked_at": (now - timedelta(seconds=seconds)).isoformat(), "candidates": ["proxy"]}
                self.assertEqual(watchdog.source_health(part, now), expected)
        for value in ([], "", "proxy", None, [None], ["  "]):
            self.assertEqual(watchdog.source_health({"checked_at": now.isoformat(), "candidates": value}, now), "invalid")
        self.assertEqual(watchdog.source_health({}, now), "invalid")
        self.assertEqual(watchdog.source_health(None, now), "missing")
        naive = {"checked_at": now.replace(tzinfo=None).isoformat(), "candidates": ["proxy"]}
        self.assertEqual(watchdog.source_health(naive, now), "invalid")

    def test_malformed_feed_fails_cleanly_and_is_not_overwritten_on_outage(self):
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "proxy-candidates.json"
            self.assertEqual({status for status, _ in watchdog.publication_health(path, now).values()}, {"missing"})
            for payload in (b"bad-json", b"[]", b'{"version":true,"feeds":{}}', b'{"version":1,"feeds":null}'):
                path.write_bytes(payload)
                self.assertEqual({status for status, _ in watchdog.publication_health(path, now).values()}, {"invalid"})
                with (patch.object(collector, "OUT", path),
                      patch.object(collector, "load_country_ranges", return_value={}),
                      patch.object(collector, "fetch", return_value=collector.SourceResult(0, [])),
                      patch("sys.stdout", new_callable=StringIO), self.assertRaises(SystemExit)):
                    collector.main()
                self.assertEqual(path.read_bytes(), payload)

    def test_active_run_api_paginates_and_fails_closed(self):
        first, second = {"id": 1}, {"id": 2}
        pages = json.dumps([{"workflow_runs": [first]}, {"workflow_runs": [second]}])
        empty = '[{"workflow_runs":[]}]'
        with patch.object(watchdog.subprocess, "check_output", side_effect=[pages, empty, empty, empty, empty]) as api:
            self.assertEqual(watchdog.active_runs("owner/repo"), [first, second])
            self.assertTrue(all("--paginate" in call.args[0] for call in api.call_args_list))
        with (patch.object(watchdog.subprocess, "check_output", return_value="invalid") as api,
              patch.object(watchdog, "sleep"), self.assertRaises(SystemExit)):
            watchdog.active_runs("owner/repo")
        self.assertEqual(api.call_count, 3)

    def test_active_run_old_enough_to_warn(self):
        now = datetime.now(timezone.utc)
        for status, key, threshold in (("in_progress", "run_started_at", 15), ("queued", "created_at", 30)):
            for offset, expected in ((-1, "active"), (0, "stuck")):
                timestamp = now - timedelta(seconds=threshold * 60 + offset)
                self.assertEqual(watchdog.run_state({"status": status, key: timestamp.isoformat()}, now), expected)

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

    def test_fetch_retries_transient_errors_and_delays_one_endpoint(self):
        lines = b"\n".join(f"http://93.184.216.{i}:80".encode() for i in range(1, 5))
        for code in (429, 503, None):
            with self.subTest(code=code):
                headers = Message()
                headers["Retry-After"] = "2"
                error = HTTPError("https://example.test", code, "", headers, None) if code else TimeoutError()
                with (patch.object(collector, "urlopen", side_effect=[error, BytesIO(lines)]) as request,
                      patch.object(collector, "sleep") as sleep, patch.object(collector, "uniform", return_value=0.3),
                      patch("sys.stdout", new_callable=StringIO)):
                    result = collector.fetch("monosans", 4)
                self.assertEqual(len(result.candidates), 4)
                self.assertEqual(request.call_count, 2)
                sleep.assert_called_once_with(2 if code else 0.3)

    def test_fetch_does_not_retry_permanent_or_long_failures(self):
        headers = Message()
        headers["Retry-After"] = "60"
        for failure in (HTTPError("https://example.test", 404, "", headers, None),
                        HTTPError("https://example.test", 429, "", headers, None),
                        BytesIO(b"\xff"), BytesIO(b"a" * (2 * 1024 * 1024 + 1))):
            with (patch.object(collector, "urlopen") as request,
                  patch.object(collector, "sleep") as sleep, patch("sys.stdout", new_callable=StringIO)):
                if isinstance(failure, Exception):
                    request.side_effect = failure
                else:
                    request.return_value = failure
                self.assertEqual(collector.fetch("monosans", 4).candidates, [])
                request.assert_called_once()
                sleep.assert_not_called()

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
            accepted = datetime.now(timezone.utc).replace(microsecond=0)
            previous = {"checked_at": (accepted - timedelta(hours=1)).isoformat(), "candidates": ["old"] * 64}
            path.write_text(json.dumps({"version": 1, "feeds": {"monosans": previous, "litport": previous}}))
            new = [f"new-{i}" for i in range(70)]
            results = [
                collector.SourceResult(10, ["weak"]),
                collector.SourceResult(100, new, checked_at=accepted),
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
            self.assertEqual(published["litport"]["checked_at"], accepted.isoformat())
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
