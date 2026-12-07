import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from enrich_editions import Store, apply_fields, process, remember
from isbn_sources import author_matches, number, title_matches


class EditionQueueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name))
        self.row = {
            "id": 1,
            "title": "Лабиринты",
            "original_title": "Labyrinths",
            "authors": ["Jorge Borges"],
            "russian_isbns": ["978-5-17-097308-8"],
            "edition_status": "russian_found",
        }

    def test_resume_and_edition_change(self):
        hit = {
            "status": "matched",
            "url": "https://ast.ru/book/test",
            "description": "Текст",
            "cover": "image",
        }
        with (
            patch("enrich_editions.publisher", return_value=hit) as fetch,
            patch("enrich_editions.google_index") as google,
        ):
            process([self.row.copy()], self.store, {}, 1)
            row = self.row.copy()
            process([row], Store(self.store.directory), {}, 1)
            self.assertEqual(fetch.call_count, 1)
            google.assert_not_called()
            self.assertEqual(row["description"], "Текст")
            self.assertTrue(row["russian_cover"])
        row = dict(self.row, russian_isbns=["9785170801152"])
        apply_fields(row, self.store.record(row))
        self.assertNotIn("description", row)

    def test_one_edition_per_pair_of_fields(self):
        rec = self.store.record(self.row)
        remember(rec, "ast", "9785170973088", {"status": "matched", "description": "Текст"})
        remember(rec, "google", "9785170801152", {"status": "matched", "cover": "wrong"})
        self.assertNotIn("cover", rec["fields"])

    def test_exact_titles_credits_and_isbn(self):
        self.assertTrue(title_matches("Бойня номер пять", "Бойня №5"))
        self.assertTrue(title_matches("Коралина", "Коралина с иллюстрациями Криса Ридделла"))
        self.assertFalse(title_matches("Дом №2", "Дом №3"))
        self.assertTrue(author_matches(["Кинг С."], "С. Кинг"))
        self.assertTrue(author_matches(["Stephen King"], "Кинг Стивен"))
        self.assertFalse(author_matches(["Fonda Lee"], "Яна Жексембинова"))
        self.assertFalse(title_matches("Дневник слабака", "Дневник слабака. Книга 2"))
        self.assertFalse(title_matches("Итан Фром", "Итан Фром: сборник"))
        self.assertEqual(number("0141036141"), "9780141036144")
        self.assertFalse(number("9785170129"))

    def test_excluded_edition_stays_out_of_archive_and_web_lookups(self):
        rec = self.store.record(self.row)
        rec["excluded_isbns"] = {"9785170973088": "This ISBN is an anthology."}
        self.store.save(self.row, rec)
        archive_row = dict(self.row, description_language="ru", description="Описание сборника")
        with patch("enrich_editions.publisher") as lookup, patch("enrich_editions.google_index") as index:
            process([self.row], self.store, {self.row["id"]: archive_row}, 1)
            lookup.assert_not_called()
            index.assert_not_called()
            self.assertNotIn("description", self.row)

    def test_no_network_on_fresh_negative(self):
        with (
            patch("enrich_editions.publisher", return_value={"status": "not_found"}) as fetch,
            patch("enrich_editions.google_index", return_value={"9785170973088": None}) as google,
        ):
            process([self.row], self.store, {}, 1)
            first = fetch.call_count, google.call_count
            process([self.row], Store(self.store.directory), {}, 1)
            self.assertEqual(first, (fetch.call_count, google.call_count))
            self.assertEqual(first, (4, 1))

    def test_retry_only_failed_source_once(self):
        rec = self.store.record(self.row)
        for site in ("ast", "eksmo", "azbooka", "google", "fantlab"):
            remember(rec, site, "9785170973088", {"status": "error" if site == "ast" else "not_found"})
        self.store.save(self.row, rec)
        with (
            patch("enrich_editions.publisher", return_value={"status": "error"}) as lookup,
            patch("enrich_editions.google_index") as google,
        ):
            for _ in range(2):
                process([self.row], self.store, {}, 1, retry_errors=True)
            self.assertEqual(lookup.call_count, 1)
            self.assertEqual(lookup.call_args.args[0], "ast")
            google.assert_not_called()
