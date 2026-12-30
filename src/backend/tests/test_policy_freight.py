from django.test import SimpleTestCase, override_settings

from apps.rag.counselor.lexical import Index, query_for_index
from apps.skills.policy.retrieval import dense_search_text, search_text


class FreightVocabularyTests(SimpleTestCase):
    @override_settings(VOC_POLICY_FREIGHT_SYNONYMS=True)
    def test_expand_staff_lexical_query_without_changing_dense_question(self):
        for query in ("산간 배송 운임은?", "택배 운송료가 궁금합니다.", "섬 지역 운송비"):
            with self.subTest(query=query):
                self.assertEqual(query_for_index(query), search_text(query) + " 배송 요금 배송비")
                self.assertEqual(dense_search_text(query), query)

    @override_settings(VOC_POLICY_FREIGHT_SYNONYMS=True)
    def test_keep_other_fees_separate(self):
        for query in ("철도 운임은?", "배송비와 택배 운임", "반품 택배 운송료", "착불 배송 운임",
                      "배송 요금은?", "교환 택배 운임", "오배송 회수 운송료", "재배송 운임"):
            self.assertEqual(query_for_index(query), search_text(query))

    def test_same_postings_support_rollback(self):
        question = "도서산간 택배 운임"
        index = Index([("a", "1", "기본 배송비 외의 추가 요금"), ("b", "2", "수령인의 연락처")])
        with override_settings(VOC_POLICY_FREIGHT_SYNONYMS=False):
            original = index.search(query_for_index(question), 2)
        with override_settings(VOC_POLICY_FREIGHT_SYNONYMS=True):
            self.assertEqual(index.search(query_for_index(question), 2), ["a"])
        with override_settings(VOC_POLICY_FREIGHT_SYNONYMS=False):
            self.assertEqual(index.search(query_for_index(question), 2), original)
            self.assertEqual(query_for_index(question), search_text(question))
