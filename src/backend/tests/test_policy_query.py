from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.semantic import client
from apps.skills.policy.retrieval import hybrid_candidates


@override_settings(EMBEDDING_QUERY_REVISION="test", EMBEDDING_POLICY_QUERY_URL="http://test",
                   EMBEDDING_TICKET_QUERY_FORMAT="legacy", EMBEDDING_INDEX_URL="http://test")
class ConcurrentPolicyTests(SimpleTestCase):
    def setUp(self):
        client._queries.clear()
        self.addCleanup(client._queries.clear)

    def pair(self, *, fail=False):
        joined = Event()
        started = Event()
        release = Event()

        class Shared(Future):
            def result(self, timeout=None):
                joined.set()
                return super().result(timeout=3)

        def encode(mode, batch, **kwargs):
            if not started.is_set():
                started.set()
                self.assertTrue(release.wait(5))
                if fail:
                    raise client.Unavailable("offline")
            return [[1.0]]

        with patch.object(client, "Future", Shared), patch.object(client, "encode", side_effect=encode) as api, \
                ThreadPoolExecutor(max_workers=2) as pool:
            try:
                first = pool.submit(client.cached_query, "text", "policy", "a")
                self.assertTrue(started.wait(3))
                second = pool.submit(client.cached_query, "text", "policy", "a")
                self.assertTrue(joined.wait(3))
                self.assertEqual(api.call_count, 1)
                client.cached_query("text", "policy", "b")
                with override_settings(EMBEDDING_QUERY_REVISION="v2"):
                    client.cached_query("text", "policy", "a")
                self.assertEqual(api.call_count, 3)
            finally:
                release.set()
            if fail:
                for job in (first, second):
                    with self.assertRaises(client.Unavailable):
                        job.result(3)
            else:
                first.result(3).clear()
                self.assertEqual(second.result(3), [1.0])
            self.assertFalse(client._policy_pending)
            self.assertEqual(client.cached_query("text", "policy", "a"), [1.0])
            self.assertEqual(api.call_count, 4 if fail else 3)

    def test_one_request_per_company_revision_and_query(self):
        self.pair()

    def test_failure_releases_waiter_and_allows_retry(self):
        self.pair(fail=True)

    @patch.object(client, "query_text", return_value="prepared")
    def test_shared_vector_does_not_share_allowed_versions(self, prepare):
        with patch.object(client, "encode", return_value=[[1.0]]) as api, \
                patch.object(client, "search_index", return_value=[]) as index:
            for version in ("staff", "approved"):
                client.search("문의", "a", "policy", versions=[version])
            self.assertEqual(api.call_count, 1)
            self.assertEqual([call.kwargs["versions"] for call in index.call_args_list], [["staff"], ["approved"]])


class HeadingTests(SimpleTestCase):
    def test_only_reorder_visible_candidates_and_keep_protected_rows(self):
        dense = [dict(section_id=i, heading_path=f"기타 문서 규정 {i}") for i in range(10)]
        exact = dict(section_id=20, heading_path="결제 취소 및 반품 절차")
        lexical = [exact, *dense]
        old = hybrid_candidates(dense, lexical)
        new = hybrid_candidates(dense, lexical, question="결제 취소 및 반품 절차 관련 안내")
        self.assertEqual(new, [exact, *[row for row in old if row != exact]])
        self.assertCountEqual(new, old)

    def test_ambiguous_short_and_partial_matches_do_not_change_ranking(self):
        for title, question in [("환불", "환불 안내"), ("반품 규정 상세 1", "반품 규정 상세 10"),
                                ("반품 규정 상세 안내", "반품 규정 상세 안내")]:
            titles = ["기타", title, title if title == question else "관련 조항"]
            rows = [dict(section_id=i, heading_path=heading) for i, heading in enumerate(titles)]
            self.assertEqual(hybrid_candidates(rows, rows, question=question), rows)
