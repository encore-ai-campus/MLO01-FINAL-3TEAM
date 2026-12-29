from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import patch

from apps.skills.policy import retrieval


class TermCacheTests(TestCase):
    def test_warm_ranking_respects_the_current_permission_scope_and_document_changes(self):
        cache = retrieval.TermCache()
        rows = [("1", "a", "휴일 반품 접수"), ("2", "b", "반품 기간"), ("3", "c", "공휴일 반품")]
        with patch.object(retrieval, "_documents", cache):
            for scope in (rows, rows[:1], rows[1:], [], [("1", "a", "열차 도착")], rows):
                expected = retrieval.bm25_chunks("공휴일 반품", scope, 12)
                self.assertEqual(retrieval.bm25_chunks("공휴일 반품", scope, 12, company="a"), expected)
            self.assertEqual(len(cache.entries), 4)
            retrieval.bm25_chunks("공휴일", rows, 12, company="b")
            self.assertEqual(len(cache.entries), 7)
            self.assertNotIn("휴일 반품 접수", repr(cache.entries))

    def test_reuse_eviction_and_large_entries(self):
        cache = retrieval.TermCache()
        first = cache.get("a", "1", "반품")
        cache.budget = cache.size
        with patch.object(retrieval, "terms", side_effect=AssertionError("retokenized")):
            self.assertIs(cache.get("a", "1", "반품"), first)
        cache.get("a", "2", "반품")
        self.assertEqual(len(cache.entries), 1)
        self.assertIsNot(cache.get("a", "1", "반품"), first)
        self.assertTrue(cache.get("a", "big", " ".join(map(str, range(200))))[1])
        self.assertEqual(cache.size, cache.budget)

    def test_concurrent_misses_share_one_accounted_entry(self):
        cache = retrieval.TermCache()
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: cache.get("a", "1", "환불 기간"), range(32)))
        self.assertTrue(all(row == results[0] for row in results))
        self.assertEqual(len(cache.entries), 1)
        self.assertEqual(cache.size, next(iter(cache.entries.values()))[1])

    def test_counts_bind_items_to_units_before_the_candidate_cutoff(self):
        rows = [(i, i, f"핀 {i}개 받침 {5-i}개") for i in range(1, 5)]
        for scope in (None, "test"):
            for text in ("핀 네 개 받침 한 개", "받침 1개 핀 4개"):
                self.assertEqual(retrieval.bm25_chunks(text, rows, 1, company=scope), [4])
        self.assertEqual(list(retrieval.count_terms("네 개와 제품 네 개월")), [])
        self.assertNotEqual(list(retrieval.count_terms("핀 한 세트")),
                            list(retrieval.count_terms("핀 한 개")))
        text = rows[0][2]
        self.assertEqual(retrieval._term_counts(text)[1], len(list(retrieval.terms(text))))
