from contextlib import nullcontext
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.rag.counselor import routing, service


def evidence(sid, text="신청 기한은 7일입니다."):
    return {"section_id": sid, "version_id": "v", "heading_path": "환불 기한", "body_text": text,
            "source_positions": ["1행"]}


def hits(scores=(.76, .75, .72), order="bac"):
    return ([{"kind": "semantic", "section_id": sid, "score": score}
             for sid, score in zip("abc", scores)]
            + [{"kind": "bm25", "section_id": sid, "score": 10} for sid in order])


class RetrievalRoutingTests(SimpleTestCase):
    def test_score_gap_is_not_confidence_and_needs_independent_support(self):
        sources = [evidence("a"), evidence("b")]
        for ranking in (hits(order="abc"), hits(order="bxy"), hits((.94, .76, .75)),
                        hits((None, .75, .74)), hits(order="")):
            decision = routing.decide("기한", sources, ranking, strategy="active")
            self.assertEqual(decision["selected_mode"], "standard")
        choice = routing.decide("기한", sources, hits(order="bax"), strategy="active")
        self.assertAlmostEqual(choice["rank_agreement"], .5)
        self.assertAlmostEqual(choice["score_gap"], .01)
        self.assertEqual((choice["document_count"], choice["section_count"]), (1, 2))
        self.assertEqual(choice["selected_mode"], "detailed")
        self.assertNotIn("section_id", choice)

    def test_only_leading_exception_and_authorized_sources_count(self):
        exception = evidence("b", "단, 사용 후 취소할 수 없습니다.")
        for first, expected in ((True, "detailed"), (False, "standard")):
            sources = [exception, evidence("a")][::1 if first else -1]
            choice = routing.decide("취소", sources, hits(order="abc"), strategy="active")
            self.assertEqual(choice["recommended_mode"], expected)
        limited = routing.decide("취소", [evidence("a")], hits(), strategy="active")
        self.assertEqual(limited["selected_mode"], "standard")

    def test_close_ranks_do_not_import_example_dates_or_prices(self):
        for example in ("3월 22일 월요일 14:30부터 조사합니다.", "상품 15,000원에서 2,000원을 빼면 13,000원입니다."):
            sources = [evidence("a"), evidence("b", example)]
            choice = routing.decide("문의", sources, hits(), strategy="active")
            self.assertEqual(choice["selected_mode"], "standard")
            self.assertIn("WORKED_CASES", choice["reason_codes"])
            explicit = routing.decide("자세히 설명", sources, hits(), strategy="active")
            self.assertEqual(explicit["selected_mode"], "detailed")

    def test_no_evidence_review_and_degraded_search(self):
        decision = routing.decide("상세 안내", [], [], strategy="active")
        self.assertEqual(decision["recommended_mode"], "abstain")
        for review, expected in [(True, "abstain"), (False, "standard")]:
            d = routing.decide("설명", [evidence("s")], [], strategy="active", review=review)
            self.assertIsNone(d["rank_agreement"])
            self.assertEqual(d["recommended_mode"], expected)
        d = routing.decide("예외까지", [evidence("s")], [], strategy="shadow")
        self.assertEqual(d["selected_mode"], "detailed")
        routing.finish(d, {"answer": "언제인가요?", "quotes": []})
        self.assertEqual(d["outcome"], "clarify")

    def run_question(self, strategy, mode="auto", *, valid=True):
        actor = {"company_id": "one", "staff_user_id": "u", "can_lookup_policy": True,
                 "restricted_menu_codes": []}
        def matched(session, company, clauses, audit):
            audit["환불"]["search"] = hits()
            sources = [evidence("a"), evidence("b")]
            return {"환불": ([{"section_id": s["section_id"]} for s in sources], sources, "hybrid")}

        reply = {"answer": "7일입니다.", "quotes": [{"text": "7일입니다."}]}
        with (override_settings(VOC_POLICY_ROUTING=strategy),
              patch.object(service, "current_actor", return_value=actor),
              patch.object(service.aws_gpu, "enabled", return_value=False),
              patch.object(service, "read_snapshot", side_effect=lambda: nullcontext(None)),
              patch.object(service, "plan_question", return_value={"환불": "policy"}),
              patch.object(service, "policy_matches", side_effect=matched) as search,
              patch.object(service.repository, "active_ids", return_value={"a", "b"} if valid else set()),
              patch.object(service, "safe_answer", return_value=reply) as generate,
              patch.object(service, "trace_result", side_effect=lambda a, q, r, audit: r) as trace):
            result = service.CounselorRAG("test").answer("환불", mode=mode)
        search.assert_called_once()
        generate.assert_called_once()
        self.assertNotIn("routing", result)
        self.assertNotIn("search", result)
        return generate.call_args.kwargs["detailed"], trace.call_args.args[3]["환불"].get("routing"), result

    def test_shadow_uses_one_search_and_the_legacy_answer(self):
        used, recorded, result = self.run_question("shadow")
        self.assertFalse(used)
        self.assertEqual(recorded["recommended_mode"], "detailed")
        self.assertEqual(recorded["selected_mode"], "standard")
        self.assertEqual(recorded["outcome"], "answered")
        for setting in ("legacy", "unknown"):
            self.assertEqual(self.run_question(setting), (False, None, result))

    def test_manual_modes_win_and_revoked_clauses_are_withheld(self):
        for mode in ("standard", "detailed"):
            used, recorded, _ = self.run_question("active", mode)
            self.assertEqual(used, mode == "detailed")
            self.assertIsNone(recorded)
        used, recorded, result = self.run_question("active", valid=False)
        self.assertTrue(used)
        self.assertTrue(result["unavailable"])
        self.assertFalse(result["quotes"])
        self.assertEqual(recorded["outcome"], "abstain")

    def test_comparison_strategy_only_overrides_for_valid_peers(self):
        def choice(question="기한", **options):
            return routing.decide(question, [evidence("a"), evidence("b")], hits(),
                                  strategy="comparison", **options)

        self.assertEqual(choice()["recommended_mode"], "detailed")
        self.assertEqual(choice()["selected_mode"], "standard")
        self.assertEqual(choice("비교 가능한가요?")["selected_mode"], "standard")
        self.assertEqual(choice("상세히")["selected_mode"], "detailed")
        self.assertEqual(choice(peer="교환 기한")["selected_mode"], "detailed")
        self.assertEqual(choice(peer="교환 기한", review=True)["recommended_mode"], "abstain")
        self.assertEqual(choice(peer="교환 기한", review=True)["selected_mode"], "standard")
        self.assertEqual(routing.decide("기한", [], [], strategy="comparison", peer="교환")["selected_mode"],
                         "standard")
        exception = routing.decide("환불", [evidence("a", "다만, 환불이 제한됩니다.")], hits(),
                                   strategy="comparison")
        self.assertEqual(exception["recommended_mode"], "detailed")
        self.assertEqual(exception["selected_mode"], "standard")
        used, recorded, _ = self.run_question("comparison")
        self.assertFalse(used)
        self.assertEqual(recorded["strategy"], "comparison")
        for mode in ("standard", "detailed"):
            used, recorded, _ = self.run_question("comparison", mode)
            self.assertEqual(used, mode == "detailed")
            self.assertIsNone(recorded)
