import gzip
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import requests

import fantlab_catalog as catalog


def book(wid):
    return {"source_work_id": wid, "id": catalog.ID_OFFSET + wid, "fantlab_edition_id": 20 + wid,
            "rating_count": 3, "genres": [], "fantlab_tags": {"31": 900}}


class RefreshRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.source = Mock()
        self.source.popular.side_effect = lambda tag: [{"work_id": i} for i in ([1, 2, 3] if tag == 31 else [4])]
        self.previous = {"books": [book(99)], "lane_ids": {"horror": [99]}, "genre_counts": {"horror": 1}}
        self.lanes = {}
        for key, value in [("GENRES", {"horror": 31, "fantasy": 19}), ("DISCOVERY", {}),
                           ("CORE_GENRES", set())]:
            patcher = patch.object(catalog, key, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_refresh(self, lookup, save=lambda: None, previous=None):
        with patch.object(catalog, "candidate_book", side_effect=lookup):
            return catalog.refresh(self.source, previous or self.previous, None, self.lanes, save)

    def test_card_failure_preserves_previous_and_resumes_only_error(self):
        def fail_one(source, item, *args):
            if item["work_id"] == 2:
                raise requests.Timeout("card")
            return book(item["work_id"])
        first, errors = self.run_refresh(fail_one)
        self.assertEqual(len(errors), 1)
        self.assertEqual(first["lane_ids"], {"horror": [99], "fantasy": [4]})
        self.assertEqual(set(self.lanes["horror"]["results"]), {"1", "3"})
        seen = []
        def retry(source, item, *args):
            seen.append(item["work_id"])
            return book(item["work_id"])
        second, errors = self.run_refresh(retry, previous=first)
        self.assertFalse(errors)
        self.assertEqual(seen, [2])
        self.assertEqual(second["lane_ids"]["horror"], [1, 2, 3])

    def test_interrupted_worker_resumes_from_serialized_checkpoint(self):
        saved = []
        def stop():
            saved.append(json.dumps(self.lanes))
            if "1" in self.lanes["horror"]["results"]:
                raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.run_refresh(lambda source, item, *args: book(item["work_id"]), stop)
        self.lanes = json.loads(saved[-1])
        seen = []
        def retry(source, item, *args):
            seen.append(item["work_id"])
            return book(item["work_id"])
        _, errors = self.run_refresh(retry)
        self.assertFalse(errors)
        self.assertEqual(seen, [2, 3, 4])

    def test_listing_failure_does_not_block_other_genres(self):
        self.source.popular.side_effect = [ValueError("expired session"), [{"work_id": 4}]]
        snapshot, errors = self.run_refresh(lambda source, item, *args: book(item["work_id"]))
        self.assertEqual(snapshot["lane_ids"], {"horror": [99], "fantasy": [4]})
        self.assertEqual(errors, ["horror: expired session"])

    def test_main_resumes_atomic_journal_after_interrupt(self):
        seen = []
        def lookup(source, item, *args):
            wid = item["work_id"]
            seen.append(wid)
            if seen == [1, 2]:
                raise KeyboardInterrupt
            return book(wid)
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "native.gz"
            args = ["fantlab_catalog.py", "--output", str(output), "--cache", temp]
            with patch.object(sys, "argv", args), patch.object(catalog.FantLab, "popular", self.source.popular), \
                    patch.object(catalog, "candidate_book", side_effect=lookup):
                with self.assertRaises(KeyboardInterrupt):
                    catalog.main()
                journal = Path(temp) / "fantlab-progress.json.gz"
                partial = json.loads(gzip.decompress(journal.read_bytes()))
                self.assertEqual(list(partial["lanes"]["horror"]["results"]), ["1"])
                self.assertEqual(catalog.main(), 0)
                self.assertEqual(seen, [1, 2, 2, 3, 4])
                self.assertEqual(json.loads(gzip.decompress(journal.read_bytes())), {})
                result = json.loads(gzip.decompress(output.read_bytes()))
                self.assertEqual(result["lane_ids"], {"horror": [1, 2, 3], "fantasy": [4]})
