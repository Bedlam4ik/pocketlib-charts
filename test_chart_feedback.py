import json
import unittest
from unittest.mock import patch

import chart_feedback as feedback


class ChartFeedbackTest(unittest.TestCase):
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
            patch.object(feedback, "livelib_feedback", return_value=(None, [])),
            patch.object(feedback, "goodreads_feedback", return_value=(None, [])),
        ):
            feedback.enrich_charts([book], [previous])
        self.assertEqual(book["feedback"]["ratings"], previous["feedback"]["ratings"])
        self.assertEqual(book["feedback"]["reviews"], previous["feedback"]["reviews"])

    def test_previews_are_bounded_and_preserve_spoilers(self):
        text = " ".join(["Длинное описание сюжета"] * 20)
        payload = {"items": [{"work_id": 1, "response_text": "[spoiler]" + text + "[/spoiler]"} for _ in range(5)]}
        with patch.object(feedback, "fetch_json", return_value=payload):
            rating, reviews = feedback.fantlab_feedback({"work_id": 1, "rating": {"rating": 8, "voters": 120}})
        self.assertEqual(rating["vote_count"], 120)
        self.assertEqual(len(reviews), 2)
        self.assertTrue(all(r["spoiler"] and r["prepared"] and "сюжета" not in r["safe_text"] for r in reviews))
        self.assertLess(len(json.dumps(reviews, ensure_ascii=False).encode()), 1600)


if __name__ == "__main__":
    unittest.main()
