import unittest
from reviewed_editions import review
from isbn_sources import collection_only
from edition_archive import remember


class ReviewedEditionTest(unittest.TestCase):
    def test_reviewed_contents_and_title(self):
        for work, isbn, old, expected in (
            (427560, "5041137870", "Стратегия отхода", "Нестандартный протокол"),
            (432448, "9785041137878", "Стратегия отхода", "Стратегия отхода"),
            (228175, "9785041019822", "Black Edition", "Сюита Апокалипсиса"),
            (689711, "9785041932725", "Пятый постулат", "Неуловимая подача"),
        ):
            row = dict(id=work, title=old, russian_isbns=[isbn], description="old")
            archive = {}
            remember(archive, row)
            self.assertEqual(expected, archive[work]["title"])
            self.assertEqual(work != 689711, archive[work]["edition_relation"] == "contents")
            if old != expected:
                self.assertNotIn("description", row)
            copy = dict(row)
            review(row)
            self.assertEqual(copy, row)

    def test_reject_only_the_reviewed_pair(self):
        for work, isbn in [(448474,"9785437001776"),(178957,"9785818907895"),(430559,"9785389115859")]:
            row = dict(id=work, title="Wrong", original_title="Original", russian_isbns=[isbn], edition_status="russian_found")
            archive = {work: dict(row)}
            remember(archive, row)
            self.assertEqual("unconfirmed", archive[work]["edition_status"])
            row.update(edition_status="russian_found", title="Another", russian_isbns=["9785171199203"])
            remember(archive, row)
            self.assertEqual("Another", archive[work]["title"])

    def test_collection_annotation(self):
        self.assertTrue(collection_only({"title":"Стратегия отхода"}, "Два романа цикла о Киллерботе под одной обложкой"))
