"""Staff-only retrieval signals must preserve ranking, evidence and fallback behavior."""
import math
from datetime import date
from unittest.mock import Mock, patch
from uuid import uuid4

from django.test import SimpleTestCase

from apps.chat import repository
from apps.rag.counselor.lexical import Index
from apps.semantic import client
from apps.skills.policy.retrieval import hybrid_candidates


class RoutingScoreTests(SimpleTestCase):
    def test_qdrant_rank_unchanged_and_unavailable_scores_are_not_zero(self):
        hits = [{"id": str(uuid4()), "score": s} for s in (0.875, 0.0, -0.3, float("nan"), True, "0.4", 42)]
        hits.append({"id": str(uuid4())})
        results = {"result": {"groups": [{"hits": [h]} for h in hits]}}
        with (patch.object(client, "index_request", return_value=results),
              patch.object(client, "query_revision", return_value="rev")):
            default = client.search_index([], "a", "policy")
            scored = client.search_index([], "a", "policy", include_scores=True)
        self.assertEqual(default, [h["id"] for h in hits])
        self.assertEqual(list(scored), default)
        self.assertEqual(list(scored.values()), [0.875, 0.0, -0.3, None, None, None, None, None])

    def test_bm25_record_only_best_chunk_per_section(self):
        index = Index([("a", 1, "연차 연차"), ("b", 1, "연차 신청"), ("c", 2, "연차 휴가")])
        scored = index.search("연차", 12, include_scores=True)
        self.assertEqual(list(scored), ["a", "c"])
        self.assertEqual(index.search("연차", 12), list(scored))
        self.assertAlmostEqual(scored["a"], math.log1p(.5 / 3.5) * 2 * 2.2 / 3.2)
        self.assertEqual(index.search("환불", 12, include_scores=True), {})

    def test_rrf_is_raw_score_before_heading_priority(self):
        rows = [{"section_id": i} for i in range(3)]
        scores = {}
        ranked = hybrid_candidates(rows, rows[1:], rrf_scores=scores)
        self.assertEqual(ranked, hybrid_candidates(rows, rows[1:]))
        self.assertEqual(scores, {0: 1 / 61, 1: 1 / 62 + 1 / 61, 2: 1 / 63 + 1 / 62})

    def test_keyword_fallback_has_no_vector_or_rrf_signal(self):
        audit = {}
        with (patch.object(repository, "search", return_value=[{"section_id": 7}]),
              patch.object(repository, "active_sections", return_value=[])):
            items, _, method = repository.answer_candidates(
                Mock(), "a", "계약", date.today(), {}, "model", "rev", 12, audit=audit)
        self.assertEqual(method, "keyword")
        self.assertEqual(items, [{"section_id": 7}])
        self.assertIsNone(audit["search"][0]["score"])
        self.assertIsNone(audit["search"][0]["rrf_score"])
