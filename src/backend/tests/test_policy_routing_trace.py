from django.template.loader import render_to_string
from django.test import SimpleTestCase

from apps.chat import trace


class RoutingTraceTests(SimpleTestCase):
    def render(self, stage, parts):
        run = {"question": "환불 조건", "answer": "기존 답변", "parts": parts}
        trace.prepare(run)
        return render_to_string("preferences/lineage_ai.html", {
            "ai_kind": "policy", "ai_stage": stage, "ai_run": run, "ai_title": dict(trace.STAGES)[stage],
        })

    def test_old_runs_hide_routing_and_score_controls(self):
        part = {"method": "keyword", "search": [{"heading_path": "환불", "source_locator": "1행", "excerpt": "원문"}]}
        for stage in ("answer", "search"):
            html = self.render(stage, {"기한": part})
            self.assertNotIn("ai-routing", html)
            self.assertNotIn("ai-search-scores", html)
            self.assertIn("기존 답변" if stage == "answer" else "원문", html)

    def test_shadow_shows_recommendation_separately_from_actual_selection(self):
        route = {"strategy": "shadow", "requested_mode": "auto", "selected_mode": "standard",
                 "recommended_mode": "detailed", "reason_codes": ["MULTIPLE_EVIDENCE", "UNKNOWN_REASON"],
                 "outcome": "answered", "score_gap": 0, "top1_score": None, "latency_ms": 0.014}
        html = self.render("answer", {"기한": {"routing": route}, "대상": {}})
        for value in ("기존 답변", "기한", "실제 적용 일반", "추천 상세", "비교 기록", "답변 완료",
                      "두 검색 방식에서 여러 후보 조항이 겹침", "0.0000", "0.0140 ms", "<dd>—</dd>"):
            self.assertIn(value, html)
        self.assertEqual(html.count('class="ai-routing"'), 1)
        self.assertNotIn("UNKNOWN_REASON", html)
        self.assertNotIn("None", html)

    def test_per_part_decisions_and_scores_on_search(self):
        route = {"strategy": "active", "requested_mode": "auto", "selected_mode": "detailed",
                 "recommended_mode": "clarify", "reason_codes": ["NEEDS_CONDITION"], "section_count": 4,
                 "rank_agreement": 0.5, "document_count": 2}
        row = {"rank": 1, "chunk_id": "abc", "chunk_text": "<script>", "source_locator": "1쪽"}
        parts = {"기한": {"routing": route, "search": [
            {**row, "kind": "semantic", "score": 0.0, "rrf_score": 0.03252},
            {**row, "kind": "bm25", "score": 4.2},
        ]}, "대상": {"routing": {**route, "recommended_mode": "abstain", "reason_codes": ["NO_EVIDENCE"]}}}
        html = self.render("search", parts)
        self.assertEqual(html.count('class="ai-routing" open'), 2)
        for label in ("추천 추가 질문", "추천 답변 보류", "운영 적용", "코사인 유사도 0.0000", "BM25 4.2000",
                      "RRF 0.032520", "0.500", "최종 후보 조항 수</dt><dd>4", "문서 버전 수</dt><dd>2", "&lt;script&gt;"):
            self.assertIn(label, html)
        self.assertNotIn("비교용", html)
