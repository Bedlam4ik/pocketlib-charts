import unittest
from unittest.mock import patch

from publisher_search import detail, links
from update import fantlab_russian_edition


class PublisherSearchTest(unittest.TestCase):
    def test_rsl_card_reused_by_url_and_isbn(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from publisher_search import card_html, isbn_records
        page = '<td itemprop="name">Book</td><td itemprop="isbn">ISBN 5-94145-147-4</td><table id="marc-rec"><tr><td>245</td></tr></table>'
        url = "https://search.rsl.ru/ru/record/123"
        with TemporaryDirectory() as folder, patch("publisher_search.RSL_CACHE", Path(folder)/"cache.db"), patch("publisher_search.get", return_value=SimpleNamespace(text=page)) as http:
            self.assertEqual(card_html("rsl", url), card_html("rsl", url))
            with patch("publisher_search.results", side_effect=AssertionError):
                self.assertEqual(next(isbn_records("5941451474", [])), url)
            http.assert_called_once_with(url)

    def test_quick_publisher_matches_before_deep_search(self):
        from update import catalogue_fallback
        attempted = []
        def find(site, title, author, *, stage, isbns):
            attempted.append((stage, site))
            if site == "corpus" and stage == "title":
                return "Title", "5941451474", "title", "https://www.corpus.ru/example"
        book = {"id": -5, "title": "Work"}
        with patch("update.litres_edition"), patch("publisher_search.goodreads_edition"), patch("publisher_search.azbooka_edition"), patch("publisher_search.discover", side_effect=find), patch("update.cached_lookup", side_effect=lambda r,k,fn: fn() if k.endswith("_search") else None):
            self.assertIsNotNone(catalogue_fallback(book, [], ["First Last"]))
        self.assertEqual(attempted, [("title", site) for site in ("eksmo", "rsl", "ast", "corpus")])

    def test_series_alternate_and_volume_number(self):
        page = """<td itemprop="name">Серия. Второй том = Второй том</td><td itemprop="author">Автор Книги</td>
        <td itemprop="isbn">ISBN 5-94145-147-4</td><td itemprop="inLanguage">Русский</td>
        <table id="marc-rec"><tr><td>246</td><td>$a Второй том</td></tr>
        <tr><td>490</td><td>$a Серия</td></tr><tr><td>534</td><td>$t Series. Second story</td></tr></table>"""
        self.assertIsNone(detail("rsl", page, ["Серия", "Series"], ["Автор Книги"]))
        self.assertTrue(detail("rsl", page, ["Series. Second story"], ["Автор Книги"]))
        numbered = page.replace("</table>", "<tr><td>245</td><td>$n Т. 2</td></tr></table>")
        self.assertIsNone(detail("rsl", numbered, ["Series. Second story", "Book 1"], ["Автор Книги"]))
        self.assertTrue(detail("rsl", numbered, ["Series. Second story", "Book 2"], ["Автор Книги"]))

    def test_author_search_forms(self):
        from publisher_search import author_queries
        self.assertEqual(author_queries("Senor  Dan; Singer"), ["Dan Senor"])
        self.assertEqual(author_queries("William Strunk Jr."), ["William Strunk Jr.", "William Strunk"])
        self.assertEqual(author_queries("Hope Nicholson"), ["Hope Nicholson"])

    def test_network_retry_is_bounded_and_keeps_source_status(self):
        from unittest.mock import Mock
        from requests import ReadTimeout, HTTPError, Response
        from update import cached_lookup
        forbidden = Response()
        forbidden.status_code = 403
        for outcomes, calls, status in (
            ([ReadTimeout(), "match"], 2, "found"),
            ([ReadTimeout(), ReadTimeout()], 2, "error"),
            ([HTTPError(response=forbidden)], 1, "error"),
            ([None], 1, "not_found"),
        ):
            record = {}
            lookup = Mock(side_effect=outcomes)
            with patch("update.time.sleep") as sleep:
                cached_lookup(record, "test_source", lookup)
                cached_lookup(record, "test_source", lookup)
            self.assertEqual(lookup.call_count, calls)
            self.assertEqual(sleep.call_count, calls - 1)
            self.assertEqual(record["checks"]["test_source"]["status"], status)

    def test_goodreads_challenge_and_single_recovery_probe(self):
        from publisher_search import GoodreadsGate, GoodreadsDeferred, goodreads_get
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        import requests
        page = requests.Response()
        page.status_code = 202
        page.headers["x-amzn-waf-action"] = "challenge"
        gate = GoodreadsGate(5)
        entered, release = Event(), Event()
        def probe():
            entered.set()
            return release.wait(2)
        with patch("publisher_search.goodreads_gate", gate), patch("publisher_search.get", return_value=page) as http, \
             patch("publisher_search.time.monotonic", return_value=20) as now:
            with self.assertRaises(GoodreadsDeferred):
                gate.run(lambda: goodreads_get("https://www.goodreads.com/search"))
            with self.assertRaises(GoodreadsDeferred):
                gate.run(self.fail)
            self.assertEqual(http.call_count, 1)
            now.return_value = 25
            with ThreadPoolExecutor(1) as pool:
                job = pool.submit(gate.run, probe)
                self.assertTrue(entered.wait(2))
                with self.assertRaises(GoodreadsDeferred):
                    gate.run(self.fail)
                release.set()
                self.assertTrue(job.result())
            self.assertEqual(gate.run(lambda: "recovered"), "recovered")
            del page.headers["x-amzn-waf-action"]
            self.assertIs(gate.run(lambda: goodreads_get("url")), page)

    def test_recovery_only_rechecks_unconfirmed_deferred_rows(self):
        from update import retry_deferred_goodreads
        rows = [{"id": i, "edition_status": "russian_found" if i==2 else "unconfirmed",
                 "isbns": [str(i)], "authors": ["Author"]} for i in range(4)]
        archive = {i: {"checks": {"goodreads_editions": {"at": 1, "status": "not_found" if i==3 else "deferred"}}}
                   for i in range(4)}
        archive[1]["edition_status"] = "russian_found"
        with patch("publisher_search.goodreads_edition", return_value=("Книга", [], "url")) as lookup:
            retry_deferred_goodreads(rows, archive, wait=False)
        lookup.assert_called_once_with(["0"], ["Author"])
        self.assertEqual(rows[0]["edition_status"], "russian_found")

    def test_translated_name_accepts_both_orders_and_requires_library_evidence(self):
        from publisher_search import translated_author_edition, same_name
        from types import SimpleNamespace
        publisher = """<div class="book-detail"><h1>Ночной поезд</h1>
            <a href="/authors/p/">Петрова, Анна</a> ISBN: 5-94145-147-4</div>"""
        library = """<td itemprop="name">Ночной поезд</td><td itemprop="author">Анна Петрова</td>
            <td itemprop="inLanguage">Русский</td><td itemprop="isbn">ISBN 5-94145-147-4</td>
            <table id="marc-rec"><tr><td>041</td><td>$a rus $h eng</td></tr></table>"""
        for author in ("Anna Petrova", "Petrova Anna"):
            self.assertTrue(same_name(author, "Petrova, Anna"))
            for ref, expected in [(library, True), (library.replace("Анна", "Алла"), False),
                                  (library.replace("eng", "ger"), False)]:
                with patch("publisher_search.card_html", return_value=ref), \
                     patch("publisher_search.isbn_records", return_value=["rsl"]), \
                     patch("publisher_search.russian_query", side_effect=["Анна Петрова", "Ночной поезд"]), \
                     patch("publisher_search.results", side_effect=lambda site, *a, **kw: [site]), \
                     patch("publisher_search.get", side_effect=lambda site: SimpleNamespace(text=publisher if site=="ast" else ref)):
                    self.assertEqual(bool(translated_author_edition("ast", "Night Train", author, [], [author])), expected)

    def test_rsl_local_title_with_parallel_title_requires_field_confirmation(self):
        page = """<td itemprop="name">Книга. Liber = Liber</td><td itemprop="author">Имя Фамилия</td>
        <td itemprop="isbn">ISBN 5-94145-147-4</td><td itemprop="inLanguage">Русский</td>
        <table id="marc-rec"><tr><td>246</td><td>$a Liber</td></tr></table>"""
        self.assertTrue(detail("rsl", page, ["Книга"], ["Имя Фамилия"]))
        self.assertIsNone(detail("rsl", page.replace("$a Liber", "$a Other"), ["Книга"], ["Имя Фамилия"]))

    def test_goodreads_empty_accepted_page_is_an_error(self):
        import requests
        from publisher_search import goodreads_book
        page = requests.Response()
        page.status_code = 202
        page.url = "https://www.goodreads.com/search"
        with self.assertRaises(requests.HTTPError):
            goodreads_book(page)

    def test_eponymous_autobiography_requires_translated_text_and_autobiography_subtitle(self):
        page = """<td itemprop="name">Имя Фамилия</td><td itemprop="author">Фамилия, Имя</td>
        <td itemprop="isbn">ISBN 5-94145-147-4</td><td itemprop="inLanguage">Русский</td>
        <table id="marc-rec"><tr><td>041</td><td>$a rus $h eng</td></tr>
        <tr><td>100</td><td>$a Фамилия, Имя</td></tr>
        <tr><td>245</td><td>$a Имя Фамилия $b автобиография</td></tr></table>"""
        def match(html):
            return detail("rsl", html, ["Surname: The Autobiography"], ["Name Surname", "Имя Фамилия"])
        self.assertTrue(match(page))
        self.assertIsNone(match(page.replace("автобиография", "биография")))
        self.assertIsNone(match(page.replace("$h eng", "$h ger")))

    def test_goodreads_rechecks_edition_work_and_language(self):
        from types import SimpleNamespace
        from publisher_search import goodreads_edition
        html = """<select name="filter_by_language"></select><div class="elementList">
        <div class="dataTitle">Edition language:</div><div>Russian</div>
        <a class="bookTitle" href="/book/show/456">Книга</a></div>"""
        metadata = {"format": "Hardcover", "publisher": "Издатель", "publicationTime": 123,
                    "language": {"name": "Russian"}}
        for lang, work, expected in [("Russian", 12, True), ("Ukrainian", 12, False), ("Russian", 13, False)]:
            gr = [({"details": {"isbn":"5941451474"}}, 12, "Author Name"),
                  ({"title":"Книга", "details":dict(metadata,language={"name":lang})}, work, "Author Name")]
            with patch("publisher_search.goodreads_book", side_effect=gr), \
                 patch("publisher_search.goodreads_get", return_value=SimpleNamespace(text=html)):
                self.assertEqual(bool(goodreads_edition(["5941451474"], ["Author Name"])), expected)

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
    def test_resolved_fantlab_identity_survives_missing_edition(self):
        from update import checked_fantlab_work
        node = {"genre_id": 233, "percent": 1, "votes": 2}
        work = {"work_id": 17, "classificatory": {"genre_group": [{"genre": [node]}]}}
        record = {}
        with patch("update.find_fantlab_work", return_value=work) as search:
            checked_fantlab_work({}, [], [], record)
            self.assertEqual(record["fantlab_work_id"], 17)
            self.assertEqual(record["fantlab_tag_votes"], {"233": 2})
            self.assertEqual(record["checks"]["fantlab"]["status"], "not_found")
            self.assertIsNone(checked_fantlab_work({}, [], [], record))
            record["checks"]["fantlab"]["at"] = 0
            with patch("update.catalogue_json", return_value=work) as fetch:
                checked_fantlab_work({}, [], [], record)
                fetch.assert_called_once_with("https://api.fantlab.ru", "/work/17/extended")
            search.assert_called_once()

    def test_text_and_screenplay_with_same_author(self):
        from update import find_fantlab_work
        novel = {"work_id": 1, "work_name_orig": "One Title", "work_type_name": "novel",
                 "authors": [{"name_orig": "The Author"}]}
        script = dict(novel, work_id=2, work_type_name="scenario")
        def query(host, path, params=None):
            if params:
                return [{"all_autor_name": "The Author", "doc": n} for n in (1, 2)]
            return novel if "/1/" in path else script
        with patch("update.catalogue_json", side_effect=query):
            self.assertEqual(find_fantlab_work({"title":"One Title"}, [], ["The Author"]), novel)
            self.assertEqual(find_fantlab_work({"title":"One Title", "genres":["screenplay"]}, [], ["The Author"]), script)

    def test_older_text_edition_and_author_credit(self):
        html = '<div class="book-page__card"><h1>Футбольная горячка</h1><a href="/authors/h/">Ник Хорнби</a>ISBN: 5-94145-147-4</div>'
        self.assertEqual(detail("eksmo", html, ["Футбольная горячка"], ["Хорнби Ник"])[1], "5941451474")

    def test_author_search_reaches_seventh_title_before_next_page(self):
        from publisher_search import discover
        def listing(site, query, names, by_author=False):
            if by_author:
                yield from map(str, range(7))
                raise AssertionError("Requested another page after finding the edition")
        def read(site, html, titles, names, possible_isbns):
            if html == "6":
                return ("Книга", "5941451474", "title")
        from types import SimpleNamespace
        with patch("publisher_search.identities", return_value=(["Title"], ["Author Name"])), \
             patch("publisher_search.results", side_effect=listing), \
             patch("publisher_search.get", side_effect=lambda url: SimpleNamespace(text=url)), \
             patch("publisher_search.detail", side_effect=read):
            self.assertEqual(discover("eksmo", "Title", "Author Name")[-1], "6")

    def test_transient_request_retries_and_decodes_utf8(self):
        import requests
        from publisher_search import get
        response = requests.Response()
        response.status_code = 200
        response.encoding = "ISO-8859-1"
        response._content = "Джулия Чайлд".encode()
        with patch("publisher_search.session") as session, patch("publisher_search.time.sleep"):
            session.return_value.request.side_effect = [requests.Timeout("timeout"), response]
            self.assertEqual(get("https://example.org").text, "Джулия Чайлд")
            self.assertEqual(session.return_value.request.call_count, 2)

    def test_litres_missing_preview_does_not_hide_later_result(self):
        import requests
        from update import litres_edition
        from types import SimpleNamespace
        hits = [{"instance": {"language_code": "ru", "title": "Книга", "id": i}} for i in (1, 2)]
        data = {"language_code": "ru", "url": "/book/author/book/", "title": "Книга"}
        page = requests.Response()
        page.status_code = 404
        with patch("update.catalogue_json", side_effect=[{"payload": {"data": d}} for d in (hits, data, data)]), \
             patch("publisher_search.get", side_effect=[requests.HTTPError(response=page),
                   SimpleNamespace(text="<article>The Author. Original Title</article>")]):
            result = litres_edition({"id": 0, "title": "Original Title"}, [], ["The Author"])
            self.assertEqual(result[0], "Книга")
