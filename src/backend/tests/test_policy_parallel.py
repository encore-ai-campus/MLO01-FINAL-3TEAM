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
        self.batch = self.enterContext(patch.object(service.repository, "lexical_batch",
                                                     return_value={"0": ["b0"], "1": ["b1"]}))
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

    def test_two_authorized_queries_overlap_only_outside_snapshot(self):
        from config.timing import Queries, current, policy_stage

        both = [Event(), Event()]
        state = Queries(policy={})
        self.addCleanup(current.reset, current.set(state))

        def dense(question, company, kind, **options):
            self.assertFalse(self.active)
            self.assertEqual((company, kind, options["versions"]), ("a", "policy", ["v1"]))
            index = int(question)
            with policy_stage("vector"):
                current.get().embedding_traces.append(question)
                both[index].set()
                self.assertTrue(both[1 - index].wait(3))
            return [question]

        self.dense.side_effect = dense
        with self.settings(VOC_POLICY_PARALLEL_SEARCH=True):
            matches = service.policy_matches(None, "a", ["0", "1"], None)
        self.assertEqual(list(matches), ["0", "1"])
        self.batch.assert_called_once()
        self.assertEqual(self.batch.call_args.args[2], ["0", "1"])
        self.assertEqual([c.kwargs["staff_lexical_hits"] for c in self.candidates.call_args_list], [["b0"], ["b1"]])
        self.assertEqual([c.args[4] for c in self.candidates.call_args_list], [["0"], ["1"]])
        self.assertEqual(state.policy["vector"]["calls"], 2)
        self.assertCountEqual(state.embedding_traces, ["0", "1"])
        self.assertEqual(self.auth.call_count, 2)

    def test_repeated_part_uses_one_embedding_and_one_candidate_lookup(self):
        with self.settings(VOC_POLICY_PARALLEL_SEARCH=True):
            service.policy_matches(None, "a", ["반품", "반품"], None)
        self.dense.assert_called_once()
        self.candidates.assert_called_once()
        self.batch.assert_not_called()

    def test_compound_search_rechecks_authorization_and_version(self):
        for changed in ("company", "version"):
            self.versions.side_effect = [["v1"], ["v2"]] if changed == "version" else None
            self.auth.side_effect = [{"company_id": "a"}, {"company_id": "b"}] if changed == "company" else None
            with self.settings(VOC_POLICY_PARALLEL_SEARCH=True), self.assertRaises(DeskError):
                service.policy_matches(None, "a", ["첫 질문", "다음 질문"], None)
        self.candidates.assert_not_called()
        self.batch.assert_not_called()

    def test_compound_search_falls_back_for_busy_pool_and_single_outage(self):
        def lookup(part, *args, **kwargs):
            self.assertEqual(get_ident(), self.main)
            self.assertFalse(self.active)
            if part == "두 번째":
                raise service.semantic.Unavailable()
            return [part]

        self.dense.side_effect = lookup
        with self.settings(VOC_POLICY_PARALLEL_SEARCH=True), patch.object(service._search_slots, "acquire", return_value=False):
            service.policy_matches(None, "a", ["첫 번째", "두 번째", "세 번째"], None)
        self.assertEqual([c.args[4] for c in self.candidates.call_args_list], [["첫 번째"], [], ["세 번째"]])

    def test_unexpected_errors_join_worker_and_preserve_caller_failure(self):
        finished = Event()

        def lookup(part, *args, **kwargs):
            if part == "첫 번째":
                finished.set()
                raise ValueError("worker")
            raise RuntimeError("caller")

        self.dense.side_effect = lookup
        with self.settings(VOC_POLICY_PARALLEL_SEARCH=True), self.assertRaisesRegex(RuntimeError, "caller"):
            service.policy_matches(None, "a", ["첫 번째", "두 번째"], None)
        self.assertTrue(finished.is_set())
        self.candidates.assert_not_called()

    def test_inline_and_worker_share_capacity_even_on_error(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        gate = Barrier(5)
        release = Event()

        def hold(*args, **kwargs):
            gate.wait(timeout=5)
            if not release.wait(5):
                raise AssertionError("blocked search")
            raise service.semantic.Unavailable()

        self.dense.side_effect = hold
        with self.settings(VOC_POLICY_PARALLEL_SEARCH=True), ThreadPoolExecutor(4) as pool:
            workers = [pool.submit(service.policy_hits, str(i), "a", ["v1"]) for i in range(4)]
            try:
                gate.wait(timeout=5)
                self.assertFalse(service._dense_capacity.acquire(blocking=False))
            finally:
                release.set()
            self.assertEqual([job.result() for job in workers], [[]] * 4)
            self.dense.side_effect = None
            self.assertEqual(service.policy_hits("retry", "a", ["v1"]), ["d1"])

    def test_saturated_capacity_skips_dense_search_only_when_enabled(self):
        with patch.object(service, "_dense_capacity") as cap:
            cap.acquire.return_value = False
            with self.settings(VOC_POLICY_PARALLEL_SEARCH=True):
                self.assertEqual(service.policy_hits("x", "a", ["v1"]), [])
                self.assertIsNone(service.supplement_hits("x", "a", None, "staff", ["v1"]))
            self.dense.assert_not_called()
            cap.acquire.assert_called_with(timeout=4)
            with self.settings(VOC_POLICY_PARALLEL_SEARCH=False):
                self.assertEqual(service.policy_hits("x", "a", ["v1"]), ["d1"])
            self.assertEqual(cap.acquire.call_count, 2)
            cap.release.assert_not_called()
