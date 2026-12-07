import unittest
from unittest.mock import Mock
from fantlab_catalog import choose_edition, member_ranking

class DiscoveryTest(unittest.TestCase):
    def test_exact_work_in_russian_collection(self):
        row = {"edition_id": 88, "type": 11, "year": 2020, "lang_code": "ru", "name": "Сборник"}
        work = {"work_id": 123, "work_name": "Роман", "editions_blocks": {"10": {"block":"paper","list":[row]}}}
        card = {"lang_code":"ru","edition_type":"авторский сборник","edition_name":"Сборник"}
        source = Mock()
        source.card.return_value = card
        for line in ['<a href="/work1234">Роман</a>', '<a href="/work123">Роман</a> (отрывок)']:
            card["content"] = [line]
            self.assertIsNone(choose_edition(source, work, {88}))
        card["content"] = ['<a href="/work123">Роман</a> (перевод), стр. 7–149']
        self.assertEqual(choose_edition(source, work, {88}), (88,"Роман",[],"","Сборник"))

    def test_member_second_page_and_truncated_guest(self):
        def page(start, end, link=""):
            rows = "".join(f'<tr><td><span class="hidden-numbers">{i}.</span><a href="/work{i}">Книга</a>'
                           f'</td><td><nobr>7.0 (9)</nobr></td></tr>' for i in range(start,end+1))
            return (f'<table><tr><th>Найденные произведения (51 шт.)</th></tr>{rows}</table>{link}').encode()
        source = Mock()
        source.request.return_value = page(51,51)
        self.assertEqual(len(member_ranking(source,page(1,50,'<a href="/bygenre?page=2">2</a>'),"example")),51)
        with self.assertRaises(ValueError):
            member_ranking(source,page(1,50),"example")
