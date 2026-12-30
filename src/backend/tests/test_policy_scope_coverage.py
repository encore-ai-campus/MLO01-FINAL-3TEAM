"""Regression tests for opt-in staff retrieval. No model credentials needed."""
from contextlib import nullcontext
from threading import Barrier
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from apps.chat import repository
from apps.rag.counselor import coverage, service
from apps.rag.counselor.lexical import Index
from config.http import DeskError


def row(key):
    return {"section_id": key, "chunk_id": key, "shared_version": "f" if key.startswith("f") else None}


class CoverageTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch.object(service.semantic, "query_text", return_value="prepared"))
        self.scopes = coverage.Scopes(["a", "b"], ["a"], ["b"])

    def test_overall_and_branch_bm25_equal_independent_indexes(self):
        shared = [("a", "A", "수령 장소"), ("b", "A", "지정 장소에 수령"), ("c", "C", "주문")]
        internal = [("d", "D", "반품 장소 지정"), ("e", "E", "장소 지정 수령")]
        split = coverage.SplitIndex([(*r, True) for r in shared] + [(*r, False) for r in internal])
        for query in ("장소 지정 수령", "주문", "취소"):
            result = split.search(query, 12)
            for chunks, ranking in zip((shared + internal, shared, internal), (result.overall, *result.groups)):
                self.assertEqual(list(ranking.items()), list(Index(chunks).search(query, 12, include_scores=True).items()))

    def test_preserves_first_two_and_both_branches_once(self):
        original = [row("f" + str(i)) for i in range(6)]
        groups = [[row("f2"), row("f3")], [row("s0"), row("s1")]]
        result = coverage.preserve(original, groups, [[], []], "조회")
        self.assertEqual(result[:2], original[:2])
        self.assertEqual({r["section_id"] for r in result}, {"f0", "f1", "f2", "f3", "s0", "s1"})
        self.assertEqual(coverage.preserve(original, [[], groups[1]], [[], []], ""), original)

    def test_stale_and_misclassified_ids_do_not_enter_scope_lists(self):
        rankings = coverage.Rankings({"s": .8, "old": .7}, ({"s": .8, "f": .5}, {"old": .7, "s": .6}))
        def fetch(ids, limit):
            self.assertEqual((ids, limit), (["s", "old", "f"], 3))
            return [row("s"), row("f")]
        overall, groups = coverage.materialize(rankings, fetch)
        self.assertEqual(overall, [row("s")])
        self.assertEqual(groups, [[row("f")], [row("s")]])

    def test_partition_fails_closed_on_missing_kind_or_incomplete_scope(self):
        cursor = MagicMock()
        for rows in ([("a", "customer")], [("a", "customer"), ("b", "unknown")],
                     [("a", "internal"), ("b", "internal")]):
            cursor.__iter__.return_value = rows
            self.assertIsNone(repository.staff_scopes(cursor, "tenant", ["a", "b"]))
        cursor.__iter__.return_value = [("a", "customer"), ("b", "internal")]
        self.assertEqual(repository.staff_scopes(cursor, "tenant", ["a", "b"]), self.scopes)
        self.assertEqual(cursor.execute.call_args.args[1], ("tenant", ["a", "b"]))

    def test_parallel_one_embedding_authoritative_unified_order(self):
        barrier = Barrier(3)
        def lookup(vector, company, kind, *, versions, include_scores):
            self.assertEqual((vector, company, kind, include_scores), ([1], "tenant", "policy", True))
            barrier.wait(3)
            return {"ab": {"s": .5, "f": .5}, "a": {"f": .5}, "b": {"s": .5}}["".join(versions)]
        with (patch.object(service.semantic, "cached_query", return_value=[1]) as embed,
              patch.object(service.semantic, "search_index", side_effect=lookup)):
            result = service.policy_hits("문의", "tenant", self.scopes)
        embed.assert_called_once()
        self.assertEqual(list(result.overall), ["s", "f"])
        self.assertEqual(result.groups, ({"f": .5}, {"s": .5}))

    def test_optional_error_and_saturation_use_original_search(self):
        def lookup(*args, versions, **kwargs):
            if versions == ["b"]:
                raise service.semantic.Unavailable()
            return {"f": .6}
        with (patch.object(service.semantic, "cached_query", return_value=[1]),
              patch.object(service.semantic, "search_index", side_effect=lookup)):
            self.assertEqual(service.policy_hits("조회", "tenant", self.scopes), ["f"])
        with (patch.object(coverage._slots, "acquire", return_value=False),
              patch.object(service.semantic, "search", return_value=["f"]) as old):
            self.assertEqual(service.policy_hits("조회", "tenant", self.scopes), ["f"])
            self.assertEqual(old.call_args.kwargs["versions"], ["a", "b"])

    @override_settings(VOC_POLICY_SCOPE_COVERAGE=True)
    def test_version_change_aborts_before_materialization(self):
        with (patch.object(service, "read_snapshot", side_effect=lambda: nullcontext(None)),
              patch.object(service, "check_scope") as auth,
              patch.object(service.semantic, "enabled", return_value=True),
              patch.object(repository, "active_versions", side_effect=[["a", "b"], ["a"]]),
              patch.object(repository, "staff_scopes", return_value=self.scopes),
              patch.object(service, "_start_dense", return_value=None),
              patch.object(service, "policy_hits", return_value=[]),
              patch.object(repository, "answer_candidates") as lookup):
            with self.assertRaises(DeskError):
                service.policy_matches(None, "tenant", ["조회"], None)
            self.assertEqual(auth.call_count, 2)
            lookup.assert_not_called()
