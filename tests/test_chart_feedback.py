import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from threading import Event, Lock
from urllib.error import HTTPError
from unittest.mock import patch

import chart_feedback as feedback
from update_other_charts import preview_isbn


class ChartFeedbackTest(unittest.TestCase):
    def test_retry_after_seconds_and_http_date(self):
        with patch.object(feedback.time, "time", return_value=0):
            self.assertEqual(feedback.retry_after("1"), 1)
            self.assertEqual(feedback.retry_after("Thu, 01 Jan 1970 00:00:09 GMT"), 9)
            self.assertIsNone(feedback.retry_after("invalid"))

    def test_retries_honor_cooldown_and_do_not_retry_forbidden(self):
        elapsed = [100.0]
        sleeps = []

        def sleep(delay):
            sleeps.append(delay)
            elapsed[0] += delay

        url = feedback.LIVELIB + "/search"
        cases = [
            (("", "HTTP_429", 1), ("{}", "OK", None), "{}", [1]),
            (("", "HTTP_503", 1), ("{}", "OK", None), "{}", [1]),
            (("", "HTTP_403", None), None, "", []),
            (("", "TIMEOUT", None), ("{}", "OK", None), "{}", [0.25]),
        ]
        for initial, following, expected, delays in cases:
            sleeps.clear()
            responses = [initial, following] if following else [initial]
            with (self.subTest(status=initial[1]), patch.object(feedback, "_cooldowns", {}),
                  patch.object(feedback.time, "monotonic", side_effect=lambda: elapsed[0]),
                  patch.object(feedback.time, "sleep", side_effect=sleep),
                  patch.object(feedback.random, "uniform", return_value=0.25),
                  patch.object(feedback, "fetch_once", side_effect=responses) as request):
                self.assertEqual(feedback.fetch(url), expected)
                self.assertEqual(request.call_count, len(responses))
                self.assertEqual(sleeps, delays)

    def test_source_slots_cover_www_and_beta_hosts(self):
        occupied, release = Event(), Event()
        started = Event()
        active = 0
        lock = Lock()
        main = feedback.LIVELIB + "/search"
        beta = "https://beta.livelib.ru/book/1"

        def response(*args):
            nonlocal active
            with lock:
                active += 1
                if active == 2:
                    occupied.set()
                self.assertLessEqual(active, 2)
            try:
                self.assertTrue(release.wait(3))
                return "{}", "OK", None
            finally:
                with lock:
                    active -= 1

        def queued():
            started.set()
            return feedback.fetch(beta)

        with (patch.object(feedback, "_cooldowns", {}), patch.object(feedback, "fetch_once", side_effect=response) as request,
              ThreadPoolExecutor(max_workers=3) as workers):
            first = [workers.submit(feedback.fetch, url) for url in (main, beta)]
            try:
                self.assertTrue(occupied.wait(2))
                third = workers.submit(queued)
                self.assertTrue(started.wait(2))
                self.assertEqual(request.call_count, 2)
            finally:
                release.set()
            self.assertEqual([f.result() for f in (*first, third)], ["{}", "{}", "{}"])

    def test_expired_book_budget_stops_network(self):
        with patch.object(feedback, "urlopen") as request:
            token = feedback._deadline.set(feedback.time.monotonic() - 1)
            try:
                self.assertEqual(feedback.fetch(feedback.GOODREADS), "")
            finally:
                feedback._deadline.reset(token)
            request.assert_not_called()

    def test_transient_errors_keep_verified_ratings_reviews_and_checks(self):
        book = {"title": "Example Book", "author": "Example Author", "url": "https://example.com/book"}
        confirmed = feedback.rating("LiveLib", "4.0", 15, "/book/11")
        preview = feedback.review("LiveLib", "ru", "This review was verified by the previous run.")
        check = {"key": "book:11", "path": "/book/11", "rating_at": 1, "reviews_at": 2}
        saved = dict(book, feedback={"ratings": [confirmed], "reviews": [preview],
                                     "source_checks": {"LiveLib": check}})
        headers = Message()
        headers["Retry-After"] = "120"

        for fault in ("HTTP_429", "TIMEOUT"):
            elapsed = [100.0]

            def sleep(delay):
                elapsed[0] += delay

            def unavailable(request, **kwargs):
                if fault == "HTTP_429" and "livelib.ru" in request.full_url:
                    raise HTTPError(request.full_url, 429, "Too Many Requests", headers, None)
                raise TimeoutError()

            with (self.subTest(fault=fault), patch.object(feedback, "_cooldowns", {}),
                  patch.object(feedback.time, "time", return_value=1_000_000),
                  patch.object(feedback.time, "sleep", side_effect=sleep),
                  patch.object(feedback.time, "monotonic", side_effect=lambda: elapsed[0]),
                  patch.object(feedback, "urlopen", side_effect=unavailable) as request):
                events = feedback.enrich_charts([book], [saved], chart="test")
                self.assertEqual(book["feedback"]["ratings"], [confirmed])
                self.assertEqual(book["feedback"]["reviews"], [preview])
                self.assertEqual(book["feedback"]["source_checks"]["LiveLib"],
                                 dict(check, reviews_attempt_at=1_000_000))
                statuses = {event["status"] for event in events if event["source"] == "LiveLib"}
                self.assertIn(fault, statuses)
                total = sum("livelib.ru" in call.args[0].full_url for call in request.call_args_list)
                if fault == "HTTP_429":
                    self.assertIn("RETRY_DEFERRED", statuses)
                    self.assertEqual(total, 1)
                else:
                    self.assertEqual(total, feedback.MAX_ATTEMPTS)


    def test_fantlab_verifies_alternate_title_and_name_variant(self):
        titles = ["Пример романа"]
        authors = {feedback.author_key("Мюриэль Барбери")}
        hit = {"doc": 12, "rusname": "Другое название", "altname": "Пример романа; Ещё один вариант",
               "all_autor_rusname": "Мюриель Барбери"}
        author = {"type": "autor", "name": "Мюриель Барбери", "name_orig": "Muriel Barbery"}
        work = {"work_id": 12, "work_name": "Другое название", "work_name_alts": titles,
                "work_name_orig": "Original title", "authors": [author]}
        with patch.object(feedback, "fetch_json", side_effect=[[hit], work]):
            self.assertEqual(feedback.fantlab_identity(titles, authors), work)
        with patch.object(feedback, "fetch_json", side_effect=[[hit], dict(work, work_name_alts=[])]):
            self.assertIsNone(feedback.fantlab_identity(titles, authors))
        with patch.object(feedback, "fetch_json", side_effect=[[hit, dict(hit, doc=33)], work, dict(work, work_id=33)]):
            self.assertIsNone(feedback.fantlab_identity(titles, authors))

    def test_livelib_verified_edition_and_explicit_zero(self):
        row = {"id": 12, "title": "Антология", "url": "/book/12", "isbn": "978-5-00250-999-7",
               "authors": [], "stats": {"marks_count": 0}}
        body = json.dumps({"type": "art_editions", "instance": row}, ensure_ascii=False)
        authors = {feedback.author_key("Иван Петров, Пётр Сидоров")}
        with patch.object(feedback, "fetch", return_value=body):
            self.assertIsNone(feedback.livelib_feedback(["Антология"], authors, want_reviews=False))
            got = feedback.livelib_feedback(["Антология"], authors, want_reviews=False,
                                           trusted_isbns={"9785002509997"})
        self.assertEqual(got.key, "book:12")
        self.assertTrue(got.rating_checked)
        self.assertIsNone(got.rating)

        with patch.object(feedback, "fetch", side_effect=[body, "", ""]) as fetch:
            feedback.livelib_feedback([row["title"]], authors, trusted_isbns={"9785002509997"})
        fetch.assert_any_call("https://beta.livelib.ru/book/12/reviews", partial=True,
                                 expected_livelib=("book", "12"))

    def test_livelib_checks_explicit_zero_on_the_same_card(self):
        row = {"id": 12, "url": "/book/12", "title": "Example",
               "authors": [{"full_name": "Example Author"}]}
        search = json.dumps({"type": "art_editions", "instance": row})
        for book_id, title, count, expected in [
            (12, "Example", 0, []), (13, "Example", 0, None),
            (12, "Other", 0, None), (12, "Example", 3, None),
            (12, "Example", None, None), (12, "Example", False, None),
        ]:
            with self.subTest(book_id=book_id, title=title, count=count):
                entry = {"id": book_id, "title": title, "stats": {"reviews_count": count}}
                state = json.dumps({"payload": {"data": entry}})
                page = f"<script>self.__next_f.push([1,{json.dumps(state)}])</script>"
                with patch.object(feedback, "fetch", side_effect=[search, "", page]) as fetch:
                    result = feedback.livelib_feedback(["Example"], {feedback.author_key("Example Author")})
                self.assertEqual(result.reviews, expected)
                fetch.assert_called_with("https://beta.livelib.ru/book/12", expected_livelib=("book", "12"))

    def test_livelib_combines_only_layers_of_one_work(self):
        authors = {feedback.author_key("Example Author")}
        work = {"title": "Same Title", "url": "/work/11", "art_id": 21,
                "authors": [{"full_name": "Example Author"}]}
        edition = dict(work, url="/book/12")
        for candidate, expected in [(edition, "work:11"), (dict(edition, art_id=22), None),
                                    (dict(edition, art_id=None), None)]:
            with self.subTest(candidate=candidate):
                body = json.dumps([{"type": "art_works", "instance": work},
                                   {"type": "art_editions", "instance": candidate}])
                with patch.object(feedback, "fetch", return_value=body):
                    result = feedback.livelib_feedback(["Same Title"], authors, want_reviews=False)
                self.assertEqual(result.key if result else None, expected)

    def test_livelib_checks_isbn_on_matching_edition_page(self):
        authors = {feedback.author_key("Example Author, Second Author")}
        row = {"url": "/book/12", "title": "Collection", "authors": None,
               "stats": {"rating": 8, "marks_count": 50}}
        work = dict(row, url="/work/13", authors=[{"full_name": "Example Author"}])
        wrong_author = dict(row, url="/book/14", authors=[{"full_name": "Different Author"}],
                            isbn="9785002509997")
        rows = [{"type": "art_editions", "instance": row},
                {"type": "art_works", "instance": work},
                {"type": "art_editions", "instance": wrong_author}]
        template = ('<h1>{}</h1><div><p class="A_DetailedInfoRowValue">ISBN: </p>'
                    '<p>{}</p></div>')
        cases = [(template.format("Collection", "978-5-00250-999-7"), "book:12"),
                 (template.format("A Different Collection", "978-5-00250-999-7"), None),
                 (template.format("Collection", "978-5-04-101261-8"), None),
                 ("<h1>Collection</h1><p>978-5-00250-999-7</p>", None)]
        for page, expected in cases:
            with self.subTest(page=page), patch.object(feedback, "fetch", side_effect=[json.dumps(rows), page]) as fetch:
                result = feedback.livelib_feedback(["Collection"], authors, want_reviews=False,
                                                   trusted_isbns={"9785002509997"})
                self.assertEqual(result.key if result else None, expected)
                fetch.assert_called_with("https://beta.livelib.ru/book/12", expected_livelib=("book", "12"))

    def test_livelib_searches_by_isbn_only_when_title_has_no_match(self):
        title = "Short Title"
        isbn = "9785389359437"
        names = {feedback.author_key("Example Author")}
        row = {"url": "/book/15", "title": title, "authors": [{"full_name": "Example Author"}]}
        search = json.dumps({"type": "art_editions", "instance": row})
        for actual, expected in (({isbn}, "book:15"), ({"9785002509997"}, None)):
            with (self.subTest(actual=actual), patch.object(feedback, "fetch", side_effect=["unrelated", search]) as fetch,
                  patch.object(feedback, "livelib_edition_isbns", return_value=actual)):
                result = feedback.livelib_feedback([title], names, want_reviews=False, trusted_isbns={isbn})
                self.assertEqual(result.key if result else None, expected)
                self.assertEqual(fetch.call_args.args[0], f"{feedback.LIVELIB}/search?q={isbn}")

    def test_fantlab_edition_isbn_requires_exact_work_and_volume(self):
        title = "Example. Volume 1"
        book = {"title": title}
        edition = {"name": title, "lang_code": "ru", "isbn": "9785353123248"}
        work = {"work_name": title, "editions_blocks": {"1": {"list": [edition]}}}
        self.assertEqual(feedback.fantlab_exact_edition_isbns(work, book), {"9785353123248"})
        self.assertEqual(feedback.fantlab_exact_edition_isbns(dict(work, work_name="Example"), book), set())
        self.assertEqual(feedback.fantlab_exact_edition_isbns(work, {"title": "Example. Volume 2"}), set())
        self.assertEqual(feedback.fantlab_exact_edition_isbns(work, dict(book, edition_relation="contents")), set())

    def test_livelib_author_variant_requires_isbn_on_edition_page(self):
        title = "Example. Volume 1"
        isbn = "9785353123248"
        authors = {feedback.author_key("Original Name")}
        row = {"url": "/book/15", "title": title, "authors": [{"full_name": "Localized Author"}]}
        search = json.dumps({"type": "art_editions", "instance": row})
        for verified, expected in (({isbn}, "book:15"), ({"9785002509997"}, None)):
            with (self.subTest(verified=verified),
                  patch.object(feedback, "fetch", side_effect=["unrelated", search]),
                  patch.object(feedback, "livelib_edition_isbns", return_value=verified)):
                result = feedback.livelib_feedback([title], authors, want_reviews=False, trusted_isbns={isbn},
                                                   verified_edition_title=feedback.title_key(title))
            self.assertEqual(result.key if result else None, expected)

    def test_yandex_preview_uses_matching_page_and_unique_isbn(self):
        book = "https://books.yandex.ru/books/collection-Ab12"
        template = ('<link rel="canonical" href="{}/read-online">'
                    '<h1 data-test-id="CONTENT_TITLE"><span>{}</span></h1>{}')
        isbn = '<span data-read-online-cfi="example">ISBN: 978-5-00250-999-7</span>'
        cases = [(template.format(book, "Collection", isbn), ["9785002509997"]),
                 (template.format(book, "Different title", isbn), []),
                 (template.format(book + "X", "Collection", isbn), []),
                 (template.format(book, "Collection", isbn + isbn.replace("5-00250-999-7", "5-04-101261-8")), [])]
        for html, expected in cases:
            with self.subTest(expected=expected), patch("update_other_charts.catalogue_html", return_value=html):
                self.assertEqual(preview_isbn(book, "Collection"), expected)

    def test_livelib_multiple_verified_results_do_not_rank_by_votes(self):
        row = {"id": 12, "title": "Книга", "url": "/work/12", "authors": [{"full_name": "Иван Петров"}],
               "stats": {"rating": 8, "marks_count": 900}}
        other = dict(row, id=13, url="/work/13", stats={"rating": 9, "marks_count": 100})
        body = json.dumps([{"type": "art_works", "instance": value} for value in (row, other)], ensure_ascii=False)
        with patch.object(feedback, "fetch", return_value=body):
            self.assertIsNone(feedback.livelib_feedback(["Книга"], {feedback.author_key("Иван Петров")}, want_reviews=False))

    def test_ambiguous_cycle_does_not_replace_novel(self):
        hit = {"name": "The Hunger Games", "rusname": "Голодные игры", "all_autor_name": "Suzanne Collins"}
        work = {"work_id": 214575, "work_name": "Голодные игры", "work_name_orig": "The Hunger Games",
                "work_type": "роман", "work_year": 2008,
                "authors": [{"id": 11592, "type": "autor", "name": "Сьюзен Коллинз", "name_orig": "Suzanne Collins"}],
                "editions_blocks": {"10": {"list": [
                    {"isbn": "978-5-17-133867-1", "year": 2020, "edition_id": 42, "lang_code": "ru"},
                    {"isbn": "978-5-17-133868-8", "year": 2022, "edition_id": 77, "lang_code": "ru"},
                ]}}}
        hits = [dict(hit, doc=214574, name_eng="cycle"), dict(hit, doc=214575, name_eng="novel")]
        with patch.object(feedback, "fetch_json", side_effect=[hits, work]) as request:
            found = feedback.fantlab_identity(["Голодные игры"], {feedback.author_key("Suzanne Collins")})
        self.assertEqual(found["work_id"], 214575)
        self.assertTrue(request.call_args.args[0].endswith("/214575/extended"))
        metadata = feedback.known_metadata(found, {"russian_isbns": ["9785171338671"]})
        self.assertEqual(metadata["edition_year"], "2020")
        self.assertEqual(metadata["russian_edition"], {"id": 42, "source": "ФантЛаб",
                         "url": "https://fantlab.ru/edition42", "isbns": ["9785171338671"]})
        self.assertNotIn("russian_edition", feedback.known_metadata(found, {
            "russian_isbns": ["9785171338671", "9785171338688"],
        }))
        self.assertNotIn("russian_edition", feedback.known_metadata(found, {
            "russian_isbns": ["9785171338671"], "edition_relation": "contents",
        }))
        self.assertNotIn("edition_year", feedback.known_metadata(found, {"russian_isbns": ["0000000000000"]}))

    def test_previous_feedback_survives_unavailable_providers(self):
        book = {"title": "Голодные игры", "original_title": "The Hunger Games", "author": "Suzanne Collins"}
        previous = dict(book, feedback={
            "ratings": [feedback.rating("LiveLib", "4.4", 1200)],
            "reviews": [feedback.review("LiveLib", "ru", "Это отзыв, сохранённый при предыдущей подготовке.")],
        })
        with (
            patch.object(feedback, "fantlab_identity", return_value=None),
            patch.object(feedback, "livelib_feedback", return_value=None),
            patch.object(feedback, "goodreads_feedback", return_value=None),
        ):
            feedback.enrich_charts([book], [previous])
        self.assertEqual(book["feedback"]["ratings"], previous["feedback"]["ratings"])
        self.assertEqual(book["feedback"]["reviews"], previous["feedback"]["reviews"])

    def test_previews_are_bounded_and_preserve_spoilers(self):
        text = " ".join(["Длинное описание сюжета"] * 20)
        payload = {"items": [{"work_id": 1, "response_text": "[spoiler]" + text + "[/spoiler]"} for _ in range(5)]}
        with patch.object(feedback, "fetch_json", return_value=payload):
            result = feedback.fantlab_feedback({"work_id": 1, "rating": {"rating": 8, "voters": 120}})
        reviews = result.reviews
        self.assertEqual(result.rating["vote_count"], 120)
        self.assertEqual(len(reviews), 2)
        self.assertTrue(all(r["spoiler"] and r["prepared"] and "сюжета" not in r["safe_text"] for r in reviews))
        self.assertTrue(all(r["text"] == r["safe_text"] and "сюжета" not in json.dumps(r, ensure_ascii=False) for r in reviews))
        self.assertLess(len(json.dumps(reviews, ensure_ascii=False).encode()), 1600)

    def test_labels_use_the_same_decimal_rounding_as_stars(self):
        for score, scale, label, stars in [("6.67", 10, "3,34", 334), ("7.31", 10, "3,66", 366),
                                           ("4.405", 5, "4,41", 441)]:
            with self.subTest(score=score):
                result = feedback.rating("Fixture", score, 10, scale=scale)
                self.assertEqual(result["label"], label + " Fixture")
                self.assertEqual(result["stars"], stars)
        for count in [True, 1.5, -1, "NaN", "Infinity"]:
            self.assertIsNone(feedback.rating("Fixture", 4.5, count))
        for score in ["NaN", "Infinity", True, 10.01]:
            self.assertIsNone(feedback.rating("Fixture", score, 5, scale=10))

    def test_fantlab_preview_redacts_nested_multiple_unclosed_and_escaped_spoilers(self):
        cases = (
            ("Intro [spoiler]SECRET_A [spoiler=inner]SECRET_NESTED[/spoiler] SECRET_B[/spoiler] End [spoiler]SECRET_C[/spoiler] Tail", "Tail"),
            ("Intro [spoiler]SECRET_UNCLOSED", "Intro"),
            (r"Intro \[spoiler]SECRET_ESCAPED\[/spoiler] Tail", "Tail"),
            ("Intro &lbrack;spoiler&rbrack;SECRET_ENCODED&lbrack;/spoiler&rbrack; Tail", "Tail"),
            ("SECRET_UNMATCHED[/spoiler] Tail", "[Спойлер скрыт]"),
            ("Intro [spoiler SECRET_MALFORMED", "[Спойлер скрыт]"),
        )
        for text, allowed in cases:
            with self.subTest(text=text), patch.object(feedback, "fetch_json", return_value={"items": [
                {"work_id": 1, "response_text": text},
            ]}):
                row, = feedback.fantlab_feedback({"work_id": 1}, want_rating=False).reviews
                self.assertTrue(row["spoiler"])
                self.assertEqual(row["text"], row["safe_text"])
                self.assertIn(allowed, row["text"])
                self.assertNotIn("SECRET", json.dumps(row))

    def test_goodreads_reviews_keep_russian_and_english_previews(self):
        body = '<div class="ReviewText__content">{}</div>'
        texts = [
            "这是一部非常有意思而且引人入胜的小说作品。",
            "Мне понравился сюжет этой книги.",
            "The plot was captivating throughout the novel.",
        ]
        reviews = feedback.html_reviews("".join(body.format(text) for text in texts), "Goodreads")
        self.assertEqual([row["language"] for row in reviews], ["ru", "en"])
        english_first = [texts[2], "This book has an unexpected ending.", *texts[:2]]
        reviews = feedback.html_reviews("".join(body.format(text) for text in english_first), "Goodreads")
        self.assertEqual([row["language"] for row in reviews], ["ru", "en"])

    def test_html_preview_drops_text_marked_by_ancestor_child_or_neighboring_button(self):
        for body in (
            '<article data-spoiler="true"><div class="ReviewText__content">SECRET_ON_ANCESTOR</div></article>',
            '<article aria-hidden="true"><div class="ReviewText__content">SECRET_IN_HIDDEN_CONTAINER</div></article>',
            '<div class="ReviewText__content">An opening line <span class="spoilerText">SECRET_IN_CHILD</span></div>',
            '<article><div class="ReviewText__content">SECRET_NEAR_BUTTON</div><div><button aria-label="Show spoiler">Show</button></div></article>',
        ):
            with self.subTest(body=body):
                row, = feedback.html_reviews(body, "Goodreads")
                self.assertTrue(row["spoiler"])
                self.assertEqual(row["text"], "[Спойлер скрыт]")
                self.assertNotIn("SECRET", json.dumps(row))
        row, = feedback.html_reviews('<div class="ReviewText__content">An ordinary review with <span hidden>SECRET_HIDDEN</span>safe text.</div>', "Goodreads")
        self.assertEqual(row["text"], "An ordinary review with safe text.")

    def test_republishing_old_cards_repairs_rating_labels_and_removes_cached_spoilers(self):
        book = {"id": 47, "title": "Fixture", "author": "A Writer"}
        cached = dict(book, feedback={"ratings": [
            {"label": "3,33 ФантЛаб", "stars": 334, "vote_count": 3},
            {"label": "3,65 LiveLib", "stars": 366, "vote_count": 42},
        ], "reviews": [{"source": "ФантЛаб", "language": "ru", "spoiler": True,
                        "safe_text": "SECRET_FROM_MALFORMED_OLD_TAG", "text": "SECRET_IN_OLD_PREVIEW"}]})
        with (patch.object(feedback, "fantlab_identity", return_value=None),
              patch.object(feedback, "livelib_feedback", return_value=None),
              patch.object(feedback, "goodreads_feedback", return_value=None)):
            feedback.enrich_charts([book], [cached])
        result = book["feedback"]
        self.assertEqual([r["label"] for r in result["ratings"]], ["3,34 ФантЛаб", "3,66 LiveLib"])
        self.assertEqual(result["reviews"][0]["text"], "[Спойлер скрыт]")
        self.assertNotIn("SECRET", json.dumps(result))


    def goodreads_fixture(self, book_id, work_id, *, title="Threshing Day", author="Rebecca Yarros", votes=530930,
                          canonical_id=None, best_book_id=None, alias=None):
        query_key = f'getBookByLegacyId({{"legacyId":"{book_id}"}})'
        apollo = {
            "ROOT_QUERY": {query_key: {"__ref": "Book:current"}, "getReviews": {"edges": []}},
            "Book:current": {"__typename": "Book", "legacyId": book_id, "title": title,
                             "primaryContributorEdge": {"role": "Author", "node": {"__ref": "Contributor:author"}},
                             "work": {"__ref": "Work:current"}},
            "Work:current": {"__typename": "Work", "legacyId": work_id,
                             "stats": {"averageRating": 4.4, "ratingsCount": votes, "textReviewsCount": 0}},
            "Contributor:author": {"name": author},
            "Work:related": {"legacyId": 99, "stats": {"averageRating": 5, "ratingsCount": 9000000}},
        }
        if best_book_id:
            apollo["Work:current"]["bestBook"] = {"__ref": "Book:best"}
            apollo["Book:best"] = {"__typename": "Book", "legacyId": best_book_id}
        if alias:
            apollo["Book:current"]["secondaryContributorEdges"] = [
                {"role": "Author", "node": {"__ref": "Contributor:alias"}},
            ]
            apollo["Contributor:alias"] = {"name": alias}
        canonical = f'{feedback.GOODREADS}/book/show/{canonical_id or book_id}-fixture'
        return (f'<link rel="canonical" href="{canonical}"><script id="__NEXT_DATA__">'
                + json.dumps({"props": {"pageProps": {"apolloState": apollo}}}) + '</script>')

    def test_goodreads_uses_confirmed_work_stats_across_editions(self):
        hits = [{"bookTitleBare": "Threshing Day", "author": {"name": "Rebecca Yarros"},
                 "bookUrl": f"/book/show/{book_id}-threshing-day", "ratingsCount": i}
                for i, book_id in enumerate([251172932, 259999240])]
        with (patch.object(feedback, "fetch_json", return_value=hits),
              patch.object(feedback, "fetch", side_effect=lambda url, **k: self.goodreads_fixture(k["expected_book"], 289536331))):
            result = feedback.goodreads_feedback(["Threshing Day"], {feedback.author_key("Rebecca Yarros")})
        self.assertEqual(result.key, "work:289536331")
        self.assertEqual(result.rating["source_book_id"], 251172932)
        self.assertEqual(result.rating["vote_count"], 530930)
        self.assertEqual(result.reviews, [])

    def test_goodreads_refuses_identical_names_with_different_works(self):
        title, author = "Same title", "Same author"
        hits = [{"bookTitleBare": title, "author": {"name": author}, "bookUrl": f"/book/show/{i}-same-title",
                 "ratingsCount": votes} for i, votes in ((11, 10), (22, 1000000))]
        with (patch.object(feedback, "fetch_json") as discovery,
              patch.object(feedback, "fetch", side_effect=lambda url, **k: self.goodreads_fixture(
                  k["expected_book"], 100+k["expected_book"], title=title, author=author))):
            for ordering in (hits, hits[::-1]):
                discovery.return_value = ordering
                result = feedback.goodreads_feedback([title], {feedback.author_key(author)})
                self.assertIsNone(result)

    def test_goodreads_accepts_canonical_book_only_when_linked_by_the_work(self):
        titles = {feedback.title_key("Голодные игры")}
        authors = {feedback.author_key(name) for name in ("Suzanne Collins", "Сьюзен Коллинз")}
        for best_book_id in (22, 33, None):
            with self.subTest(best_book_id=best_book_id), patch.object(feedback, "fetch", return_value=self.goodreads_fixture(
                11, 123, title="Голодные игры", author="Suzanne Collins", alias="Сьюзен Коллинз",
                canonical_id=22, best_book_id=best_book_id,
            )):
                result = feedback.goodreads_page("/book/show/11-fixture", titles, authors)
                self.assertEqual(result[0] if result else None, 123 if best_book_id == 22 else None)

    def test_components_refresh_independently_and_old_work_reviews_are_removed(self):
        book = {"id": 1, "title": "A title", "author": "An author"}
        path = "/book/show/11-title"
        entry = feedback.rating("Goodreads", "4.4", 30, path)
        prior_review = feedback.review("Goodreads", "en", "A review for an independently verified work.")
        fresh = dict(book, feedback={"ratings": [entry], "reviews": [prior_review], "source_checks": {
            "Goodreads": {"key": "work:21", "path": path, "rating_at": 100000}}})
        with (patch.object(feedback.time, "time", return_value=100001),
              patch.object(feedback, "fantlab_identity", return_value=None),
              patch.object(feedback, "livelib_feedback", return_value=None),
              patch.object(feedback, "goodreads_feedback") as lookup):
            lookup.return_value = feedback.Feedback("work:21", path)
            feedback.enrich_charts([book], [fresh])
            self.assertFalse(lookup.call_args.kwargs["want_rating"])
            self.assertTrue(lookup.call_args.kwargs["want_reviews"])
            self.assertEqual(book["feedback"]["ratings"], [entry])
            self.assertEqual(book["feedback"]["reviews"], [prior_review])
            lookup.return_value = feedback.Feedback("work:21", path, reviews=[])
            with patch.object(feedback.time, "time", return_value=100001 + feedback.REVIEWS_TTL):
                feedback.enrich_charts([book], [dict(book)])
            checks = book["feedback"]["source_checks"]["Goodreads"]
            self.assertEqual((checks["rating_at"], checks["reviews_at"]), (100000, 100001 + feedback.REVIEWS_TTL))
            self.assertEqual(book["feedback"]["reviews"], [])
            older = dict(fresh, feedback={**fresh["feedback"], "source_checks": {"Goodreads": {"key": "work:21", "path": path}}})
            lookup.return_value = feedback.Feedback("work:22", path, rating=entry, rating_checked=True)
            feedback.enrich_charts([book], [older])
            self.assertEqual(book["feedback"]["reviews"], [])
            self.assertNotIn("reviews_at", book["feedback"]["source_checks"]["Goodreads"])

    def test_review_attempts_are_weekly_even_without_a_review_or_match(self):
        now = 1_000_000
        week = 7 * 24 * 3600
        path = "/book/show/11-title"
        book = {"id": 1, "title": "A title", "author": "An author"}
        entry = feedback.rating("Goodreads", "4.4", 30, path)
        english = feedback.review("Goodreads", "en", "A review for an independently verified work.")
        for result in (None, feedback.Feedback("work:21", path), feedback.Feedback("work:21", path, reviews=[]),
                       feedback.Feedback("work:21", path, reviews=[english])):
            with (self.subTest(result=result),
                  patch.object(feedback.time, "time") as clock,
                  patch.object(feedback, "fantlab_identity", return_value=None),
                  patch.object(feedback, "livelib_feedback", return_value=None),
                  patch.object(feedback, "goodreads_feedback", return_value=result) as lookup):
                current = dict(book)
                clock.return_value = now
                feedback.enrich_charts([current])
                self.assertTrue(lookup.call_args.kwargs["want_reviews"])
                lookup.return_value = feedback.Feedback("work:21", path, rating=entry, rating_checked=True)
                for delay in (24 * 3600, week - 1):
                    clock.return_value = now + delay
                    feedback.enrich_charts([current], [dict(current)])
                    self.assertTrue(lookup.call_args.kwargs["want_rating"])
                    self.assertFalse(lookup.call_args.kwargs["want_reviews"])
                self.assertEqual(current["feedback"]["reviews"], [english] if result and result.reviews else [])
                clock.return_value = now + week
                feedback.enrich_charts([current], [dict(current)])
                self.assertFalse(lookup.call_args.kwargs["want_rating"])
                self.assertTrue(lookup.call_args.kwargs["want_reviews"])


if __name__ == "__main__":
    unittest.main()
