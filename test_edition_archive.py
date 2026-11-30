import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from edition_archive import DAY, FILENAME, MONTH, due, load_archive, remember, save_archive
from update import cached_lookup, chart_card
from update_mood import cards, enrich_missing, tag_aliases


class EditionArchiveTest(unittest.TestCase):
    def test_reappearing_work_uses_archive_but_current_rating_and_genres(self):
        work = {"id": 1, "title": "Book", "slug": "book", "rating": 4.7, "editions": [],
                "users_count": 80, "cached_tags": {"Genre": [{"tagSlug": "fantasy", "count": 10}]}}
        row = {"id": 1, "title": "Книга", "original_title": "Book", "edition_status": "russian_found",
               "edition_source_url": "https://publisher.example/edition", "description": "Русская аннотация",
               "description_language": "ru", "russian_cover": True, "cover_url": "https://publisher.example/cover"}
        archive = {}
        remember(archive, row)
        remember(archive, {"id": 1, "title": "Book", "edition_status": "unconfirmed"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            save_archive(archive, path)
            stamp = (path / FILENAME).stat().st_mtime_ns
            save_archive(archive, path)
            self.assertEqual(stamp, (path / FILENAME).stat().st_mtime_ns)
            archive = load_archive(path)
        with patch("update.card", side_effect=AssertionError("repeated network lookup")):
            chart = chart_card(work, archive[1])
        mood = list(cards([work], tag_aliases(), archive))
        enrich_missing(mood, archive)
        self.assertEqual(mood[0]["genres"], ["fantasy"])
        for card in [chart, mood[0]]:
            self.assertEqual(card["rating"], 4.7)
            for key in ("title", "description", "cover_url", "edition_source_url"):
                self.assertEqual(card[key], row[key])

    def test_failed_source_retries_independently_and_force_is_single_pass(self):
        record = {}
        lookup = Mock(return_value=None)
        error = Mock(side_effect=TimeoutError)
        now = 100 * DAY
        with patch("edition_archive.time.time", return_value=now):
            cached_lookup(record, "litres", error)
            cached_lookup(record, "eksmo", lookup)
        self.assertEqual(record["checks"]["litres"]["status"], "error")
        self.assertEqual(record["checks"]["eksmo"]["status"], "not_found")
        with patch("edition_archive.time.time", return_value=now + DAY):
            self.assertTrue(due(record, "litres"))
            self.assertFalse(due(record, "eksmo"))
            with patch.dict(os.environ, {"FORCE_MISSING_SINCE": str(now + DAY)}):
                cached_lookup(record, "eksmo", lookup)
                cached_lookup(record, "eksmo", lookup)
                self.assertEqual(lookup.call_count, 2)
                self.assertFalse(due(dict(record, edition_status="russian_found"), "eksmo"))
        with patch("edition_archive.time.time", return_value=now + MONTH + DAY):
            self.assertTrue(due(record, "eksmo"))


if __name__ == "__main__":
    unittest.main()
