import unittest

from fantlab_signals import apply_signals


class FantlabSignalsTest(unittest.TestCase):
    def test_real_classifier_examples(self):
        # Reduced snapshots of https://api.fantlab.ru/work/{id}/extended.
        # Weights are round(1000 * votes / classificatory.total_count).
        samples = (
            (49854, {"48": 932, "107": 844}, "childrens", 844, "funny"),
            (4080, {"19": 997, "52": 837}, "fantasy", 997, "adventurous"),
            (39652, {"34": 1000, "52": 957}, "mystery", 1000, "mysterious"),
            (569, {"1": 1000, "47": 862, "52": 735}, "science-fiction", 1000, "reflective"),
            (31722, {"31": 984, "232": 853}, "horror", 984, "p-fear"),
        )
        for work_id, tags, genre, weight, preset in samples:
            with self.subTest(work_id=work_id):
                row = apply_signals({"fantlab_tags": tags})
                self.assertEqual([genre], row["fantlab_genres"])
                self.assertEqual(weight, dict(zip(row["genres"], row["genre_weights"]))[genre])
                self.assertIn(preset, row["fantlab_presets"])
                self.assertFalse(row.get("intense_score"))

    def test_practical_preset_requirements(self):
        terror = apply_signals({"fantlab_tags": {"37": 787, "31": 753, "30": 678, "52": 867, "108": 770}})
        self.assertEqual(["horror"], terror["fantlab_genres"])
        self.assertEqual(["adventurous", "dark", "p-fear", "p-period"], terror["fantlab_presets"])
        self.assertIn("historical-fiction", terror["genres"])
        self.assertFalse(terror.get("intense"))

        home = apply_signals({"fantlab_tags": {"31": 1000, "233": 957}})
        self.assertEqual(957, home["intense_score"])
        self.assertTrue(home["intense"])
        self.assertIn("p-intense", home["fantlab_presets"])

        thin = apply_signals({"fantlab_tags": {"31": 1000, "233": 699, "108": 1000, "110": 1000}})
        self.assertFalse(thin.get("intense"))
        self.assertNotIn("p-intense", thin["fantlab_presets"])

    def test_pedagogical_and_audience_tags_do_not_overreach(self):
        row = apply_signals({"fantlab_tags": {"1": 1000, "52": 852, "277": 795, "107": 700, "239": 1000}})
        self.assertEqual(["adventurous", "informative"], row["moods"])
        self.assertNotIn("nonfiction", row["genres"])
        self.assertNotIn("p-warm", row["fantlab_presets"])
        self.assertNotIn("p-uplift", row["fantlab_presets"])
        cheerful = apply_signals({"fantlab_tags": {"239": 800, "48": 900}})
        dark = apply_signals({"fantlab_tags": {"239": 800, "48": 900, "23": 750}})
        self.assertIn("p-uplift", cheerful["fantlab_presets"])
        self.assertNotIn("p-uplift", dark["fantlab_presets"])

    def test_preserves_legacy_fields_and_is_idempotent(self):
        row = {
            "title": "Existing book", "genres": ["nonfiction", "horror"], "genre_weights": [450, 980],
            "moods": ["funny", "cozy"], "top_moods": ["cozy"], "mood_weights": [600],
            "intense": True, "intense_score": 990, "fantlab_tags": {"31": 800, "48": 700, "233": 900},
        }
        self.assertIs(row, apply_signals(row))
        self.assertEqual(["nonfiction", "horror", "humor"], row["genres"])
        self.assertEqual([450, 980, 700], row["genre_weights"])
        self.assertEqual(["funny", "cozy", "dark"], row["moods"])
        self.assertEqual([700, 0, 800], row["mood_weights"])
        self.assertEqual(["cozy", "dark", "funny"], row["top_moods"])
        self.assertEqual(990, row["intense_score"])
        self.assertEqual("Existing book", row["title"])
        before = dict(row)
        self.assertEqual(before, apply_signals(row))

    def test_ignores_missing_invalid_and_weak_tags(self):
        legacy = {"genres": ["horror"], "intense": True}
        self.assertEqual(dict(legacy), apply_signals(legacy))
        row = apply_signals({"fantlab_tags": {"19": "900", "31": 1001, "34": 599, "107": True, "233": 920}})
        self.assertEqual([], row["fantlab_genres"])
        self.assertEqual([], row["fantlab_presets"])
        self.assertFalse(row.get("intense"))
