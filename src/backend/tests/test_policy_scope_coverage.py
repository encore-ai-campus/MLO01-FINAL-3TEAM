"""Adaptive staff search. No model credentials needed."""
from contextlib import nullcontext
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from apps.chat import repository
from apps.rag.counselor import coverage, service
from apps.rag.counselor.lexical import Index
from config.http import DeskError


def row(key):
    return {"section_id": key, "chunk_id": key, "shared_version": "f" if key.startswith("f") else None}


class CoverageTests(SimpleTestCase):
    def setUp(self):
        self.shared = [("f1", "a", "수령 장소"), ("f2", "b", "지정 장소에 수령"), ("f3", "c", "주문")]
        self.internal = [("s1", "d", "반품 장소 지정"), ("s2", "e", "장소 지정 수령")]
        self.index = coverage.SplitIndex([(*r, True) for r in self.shared] + [(*r, False) for r in self.internal])
        self.query = "장소 지정 수령"
        self.candidates = self.index.search(self.query, 12)

    def test_full_corpus_bm25_unchanged(self):
        for query in (self.query, "주문", "취소"):
            result = self.index.search(query, 12)
            baseline = Index(self.shared + self.internal).search(query, 12, include_scores=True)
            self.assertEqual(list(result.overall.items()), list(baseline.items()))

    def test_balanced_or_single_scope_does_not_need_more_work(self):
        ranked = list(map(row, ("f1", "s2", "f2", "s1", "f3", "f4")))
        self.assertIsNone(self.candidates.missing(ranked))
        self.assertIsNone(self.candidates.missing([row("s1"), row("f1")]))
        self.assertEqual(self.candidates.missing([row("f1")]), "internal")
        self.assertEqual(self.candidates.missing([row("s1")]), "customer")
        only = coverage.SplitIndex([(*r, True) for r in self.shared])
        self.assertIsNone(only.search(self.query, 12).missing([row("f1")]))

    def test_only_the_missing_side_is_rescored(self):
        ranked = list(map(row, ("f1", "f2", "s1", "f3", "f4", "f5")))
        kind = self.candidates.missing(ranked)
        self.assertEqual(kind, "internal")
        self.assertEqual(self.candidates.missing([row("s1"), row("s2")]), "customer")
        with patch.object(self.index.shared, "search", side_effect=AssertionError("sufficient")):
            self.assertCountEqual(self.candidates.branch(kind), ["s1", "s2"])

    def test_filtered_ids_are_deduplicated_and_preserve_first_two(self):
        ranked = [row("f" + str(i)) for i in range(6)]
        lookup = Mock(return_value=[row("s1"), row("s2")])
        result = coverage.supplement(ranked, "internal", ["s1", "s2"], ["s2"], "", lookup)
        lookup.assert_called_once_with(["s1", "s2"])
        self.assertEqual(result[:4], ranked[:4])
        self.assertEqual({r["section_id"] for r in result[4:]}, {"s1", "s2"})
        self.assertEqual(len({r["section_id"] for r in result}), 6)

    def test_stale_wrong_kind_and_duplicate_section_cannot_force_a_replacement(self):
        ranked = list(map(row, ("f1", "f2", "s1", "f3", "f4", "f5")))
        for extra in ([], [dict(row("s1"), chunk_id="s2")], [dict(row("s2"), shared_version="changed")]):
            result = coverage.supplement(ranked, "internal", ["s2"], [], "", lambda keys: extra)
            self.assertEqual(result, ranked)

    def test_saturation_empty_scope_and_outage_do_not_block_the_primary_result(self):
        with patch.object(service.semantic, "search", side_effect=service.semantic.Unavailable()) as search:
            with patch.object(service._scope_slots, "acquire", return_value=False):
                self.assertIsNone(service.supplement_hits("문의", "a", self.candidates, "internal", ["v"]))
            self.assertIsNone(service.supplement_hits("문의", "a", self.candidates, "internal", []))
            self.assertIsNone(service.supplement_hits("문의", "a", self.candidates, "internal", ["v"]))
        search.assert_called_once_with("문의", "a", "policy", versions=["v"], include_scores=False)

    @override_settings(VOC_POLICY_SCOPE_COVERAGE=True)
    def test_rechecks_visibility_after_extra_http_call(self):
        def insufficient(*args, pending, **kwargs):
            pending["문의"] = (self.candidates, "internal")
            return [], [], "hybrid"

        with (patch.object(service, "read_snapshot", side_effect=lambda: nullcontext(None)),
              patch.object(service, "check_scope") as auth,
              patch.object(service.semantic, "enabled", return_value=True),
              patch.object(repository, "active_versions", side_effect=[["a", "b"], ["a", "b"], ["a"]]),
              patch.object(repository, "scope_versions", return_value=["b"]),
              patch.object(service, "_start_dense", return_value=None),
              patch.object(service.semantic, "search", return_value=["s1"]) as search,
              patch.object(repository, "answer_candidates", side_effect=insufficient) as lookup):
            with self.assertRaises(DeskError):
                service.policy_matches(None, "a", ["문의"], None)
            self.assertEqual(auth.call_count, 3)
            self.assertEqual(search.call_count, 2)
            lookup.assert_called_once()

    @override_settings(VOC_POLICY_SCOPE_COVERAGE=True)
    def test_balanced_never_requests_a_second_search(self):
        with (patch.object(service, "read_snapshot", side_effect=lambda: nullcontext(None)),
              patch.object(service, "check_scope"),
              patch.object(service.semantic, "enabled", return_value=True),
              patch.object(repository, "active_versions", return_value=["a", "b"]),
              patch.object(repository, "scope_versions") as scopes,
              patch.object(service, "_start_dense", return_value=None),
              patch.object(service.semantic, "search", return_value=["s1"]) as search,
              patch.object(repository, "answer_candidates", return_value=([], [], "hybrid"))):
            service.policy_matches(None, "a", ["문의"], None)
            search.assert_called_once()
            scopes.assert_not_called()
