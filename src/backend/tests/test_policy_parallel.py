from contextlib import contextmanager
from threading import Event, get_ident
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.rag.counselor import service
from config.http import DeskError


class ParallelPolicyTests(SimpleTestCase):
    def setUp(self):
        self.active = False
        self.main = get_ident()
        self.enterContext(patch.object(service, "read_snapshot", self.snapshot))
        self.auth = self.enterContext(patch.object(service, "counselor", return_value={"company_id": "a"}))
        self.enterContext(patch.object(service.semantic, "enabled", return_value=True))
        self.versions = self.enterContext(patch.object(service.repository, "active_versions", return_value=["v1"]))
        self.bm25 = self.enterContext(patch.object(service.repository, "lexical_chunks", return_value=["b1"]))
        self.dense = self.enterContext(patch.object(service.semantic, "search", return_value=["d1"]))
        self.candidates = self.enterContext(patch.object(service.repository, "answer_candidates", return_value=([], [], "keyword")))

    @contextmanager
    def snapshot(self):
        self.assertEqual(get_ident(), self.main)
        self.active = True
        try:
            yield object()
        finally:
            self.active = False

    def run_search(self):
        return service.policy_matches(None, "a", ["문의"], None)

    def test_concurrent_http_and_lexical_search_no_transaction_wait(self):
        started, released = Event(), Event()
        def dense(*args, **kwargs):
            self.assertNotEqual(get_ident(), self.main)
            started.set()
            self.assertTrue(released.wait(3))
            return ["d1"]
        def lexical(*args, include_scores=False):
            self.assertFalse(include_scores)
            self.assertEqual(get_ident(), self.main)
            self.assertTrue(started.wait(3))
            released.set()
            return []
        self.dense.side_effect = dense
        self.bm25.side_effect = lexical
        self.run_search()
        self.assertEqual(self.candidates.call_args.args[4], ["d1"])
        self.assertEqual(self.candidates.call_args.kwargs["staff_lexical_hits"], [])
        self.assertEqual(self.auth.call_count, 2)

    def test_changed_staff_or_revision_prevents_materialization(self):
        self.versions.side_effect = [["v1"], ["v2"]]
        with self.assertRaises(DeskError):
            self.run_search()
        self.versions.side_effect = None
        self.auth.side_effect = [{"company_id": "a"}, {"company_id": "b"}]
        with self.assertRaises(DeskError):
            self.run_search()
        self.candidates.assert_not_called()

    def test_outage_falls_back_and_saturation_runs_sequentially(self):
        self.dense.side_effect = service.semantic.Unavailable()
        self.run_search()
        self.assertEqual(self.candidates.call_args.args[4], [])
        self.bm25.reset_mock()
        def inline(*args, **kwargs):
            self.assertEqual(self.main, get_ident())
            self.assertFalse(self.active)
            return ["d2"]
        self.dense.side_effect = inline
        with patch.object(service._search_slots, "acquire", return_value=False):
            self.run_search()
        self.bm25.assert_not_called()
        self.assertIsNone(self.candidates.call_args.kwargs["staff_lexical_hits"])

    def test_no_active_version_never_calls_vector_api(self):
        self.versions.return_value = []
        self.run_search()
        self.dense.assert_not_called()
        self.bm25.assert_not_called()
