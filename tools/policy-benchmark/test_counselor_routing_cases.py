import unittest

from counselor_routing_cases import cases, missing


class RoutingCasesTests(unittest.TestCase):
    def test_inventory(self):
        rows = cases()
        self.assertEqual(len(rows), 24)
        for key in ("question", "id"):
            self.assertEqual(len({r[key] for r in rows}), len(rows))
        for row in rows:
            self.assertTrue(row["criterion"].strip())
            expected = 2 if row["id"].startswith("복수") else 1
            self.assertEqual(len(set(map(tuple, row["required"]))), expected)
            self.assertEqual(len(row["required"]), expected)

    def test_all_articles_must_be_cited_by_the_right_document(self):
        case = {"required": [["배송", "제2조"], ["배송", "제3조"]]}
        quotes = [("배송", "배송 › 제2조 (집하)", "원문")]
        for bad in [("배송", "제3조의2", "다른 조항"), ("다른 문서", "제3조", "동일 번호"),
                    ("배송", "제30조", "본문"), ("배송", "제3조", " ")]:
            self.assertEqual(missing(case, quotes + [bad]), [["배송", "제3조"]])
        self.assertFalse(missing(case, quotes + [("배송", "제3조 (이동)", "원문")]))
