import unittest

from fantlab_curated import OFFSET, add_curated, seed_confirmed


class FantlabMergeTest(unittest.TestCase):
    def setUp(self):
        self.native = {"id": OFFSET + 3, "source": "FantLab", "title": "Загадка", "authors": ["Писатель"],
                       "hardcover_id": 7, "fantlab_tags": {"34": 820}, "fantlab_series_id": 800,
                       "russian_isbns": ["9785171199203"], "edition_status": "russian_found",
                       "edition_source_url": "https://fantlab.ru/edition3"}

    def test_resolves_before_lookup_and_keeps_id(self):
        hc = dict(id=7, original_title="Mystery", title="Mystery", authors=["Writer"],
                  edition_status="unconfirmed", cover_url="foreign", description="foreign")
        seed_confirmed([hc], [self.native])
        self.assertEqual(hc["edition_status"], "russian_found")
        self.assertNotIn("cover_url", hc)
        merged = add_curated([hc], [self.native], [])
        self.assertEqual([b["id"] for b in merged], [7])
        self.assertEqual(hc["fantlab_series_id"], 800)
        self.assertIn("mysterious", hc["fantlab_presets"])

    def test_different_editions_keep_exact_isbn_and_metadata(self):
        hc = dict(id=7, title="Перевод", authors=["Writer"], edition_status="russian_found",
                  russian_isbns=["9785041137878"], description="Своё описание",
                  genres=["history"], genre_weights=[701])
        merged = add_curated([hc], [self.native], [])
        self.assertEqual(merged[0]["description"], "Своё описание")
        self.assertEqual(hc["russian_isbns"], ["9785041137878"])
        self.assertEqual(dict(zip(hc["genres"], hc["genre_weights"])), {"history": 701, "mystery": 820})

    def test_native_and_curated_same_work_keep_reviewed_intensity(self):
        old = dict(self.native, intense=True, genres=["horror"])
        rows = add_curated([dict(old)], [self.native], [old])
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["intense"])
        self.assertNotIn("fantlab_tags", rows[0])
        self.assertEqual(rows[0]["fantlab_work_id"], 3)
