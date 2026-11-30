import unittest
from unittest.mock import patch

from publisher_search import detail, links
from update import fantlab_russian_edition


class PublisherSearchTest(unittest.TestCase):
    def test_ebook_author_and_original_are_independent(self):
        listing = '<div class="books__item"><a href="/ebook/book-ITDA42/">Книга</a></div>'
        self.assertEqual(links("eksmo", listing), ["https://eksmo.ru/ebook/book-ITDA42/"])
        page = """<div class="book-page__card"><h1>Гастрономическое путешествие по Франции</h1>
          <a href="/authors/child/">Джулия Чайлд</a><div><span>Название на языке оригинала:</span>
          My life in France</div>ISBN: 978-5-699-56478-1</div>"""
        self.assertEqual(detail("eksmo", page, ["My Life in France"], ["Чайлд, Джулия"])[1], "9785699564781")
        self.assertIsNone(detail("eksmo", page, ["My Life in France"], ["Другая Чайлд"]))
        self.assertIsNone(detail("eksmo", page, ["Another book"], ["Джулия Чайлд"]))

    def test_collection_requires_actual_work_link(self):
        edition = {"edition_id": 10, "name": "Сборник", "lang_code": "ru", "isbn": "9785170802500"}
        work = {"work_id": 11, "translations": [{"lang_code":"ru","translations":[{"titles":[
            {"title":"Часть первая","count":1}]}]}], "editions_blocks":{"1":{"list":[edition]}}}
        for linked, expected in [(12, []), (11, ["9785170802500"])]:
            result = {"lang_code":"ru", "content":[f'<a href="/work{linked}">Часть</a>']}
            with patch("update.catalogue_json", return_value=result):
                self.assertEqual(fantlab_russian_edition(work)["isbns"], expected)

    def test_rsl_matches_only_bibliographic_fields(self):
        page = """<table><tr><td itemprop="name">Красная книга</td><td itemprop="author">Юнг, Карл Густав</td>
        <td itemprop="inLanguage">Русский</td><td itemprop="isbn">ISBN 978-5-6048402-0-7</td></tr></table>
        <div id="marc-rec"><table><tr><td>246</td><td>$a Liber Novus</td></tr></table></div>"""
        self.assertTrue(detail("rsl", page, ["Liber Novus"], ["Карл Густав Юнг"]))
        self.assertIsNone(detail("rsl", page.replace("Русский","Английский"), ["Liber Novus"], ["Карл Густав Юнг"]))
        self.assertIsNone(detail("rsl", page.replace("246","520"), ["Liber Novus"], ["Карл Густав Юнг"]))

    def test_rsl_records_source_title_and_latin_author_in_marc_534(self):
        page = """<table><tr><td itemprop="name">Мясо с кровью</td><td itemprop="author">Бурден, Энтони</td>
        <td itemprop="inLanguage">Русский</td><td itemprop="isbn">ISBN 978-5-271-43461-7</td></tr></table>
        <div id="marc-rec"><table><tr><td>534</td><td>$p Пер.: $a Bourdain, Anthony $t Medium Raw</td>
        </tr></table></div>"""
        self.assertEqual(detail("rsl", page, ["Medium Raw"], ["Anthony Bourdain"])[1], "9785271434617")
        self.assertIsNone(detail("rsl", page, ["Kitchen Confidential"], ["Anthony Bourdain"]))
