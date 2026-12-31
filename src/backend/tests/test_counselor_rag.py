"""Staff API, revision isolation and per-claim grounding."""
import json
from contextlib import nullcontext
from unittest.mock import Mock, patch

from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import resolve

from apps.rag.counselor import service
from apps.rag.counselor.lexical import Index, StaffIndexes
from apps.skills.policy import agent, retrieval
from config.http import DeskError


class CounselorTests(SimpleTestCase):
    def setUp(self):
        self.staff = {"company_id": "a", "staff_user_id": "alice", "can_lookup_policy": True,
                      "restricted_menu_codes": ["lineage"]}
        self.auth = self.enterContext(patch.object(service, "current_actor", return_value=self.staff))
        self.enterContext(patch.object(service, "read_snapshot", side_effect=lambda: nullcontext(None)))
        self.rag = service.CounselorRAG("session")

    def post(self, route, **data):
        req = RequestFactory().post(route, data, content_type="application/json")
        req.COOKIES["voc_desk_session"] = "session"
        return json.loads(resolve(route).func(req).content)

    @override_settings(VOC_POLICY_ROUTING="legacy")
    def test_session_only_scope_and_compatible_routes(self):
        with patch.object(service, "answer_events", side_effect=lambda *a, **kw: iter([
                {"result": {"answer": "안내", "quotes": [{"id": 1}]}}])) as events:
            for path in ("/api/policies/answer", "/api/v1/rag/counselor/answer"):
                data = self.post(path, question="상담?", company_id="b", role="admin")
                self.assertEqual(data["answer"], "안내")
                self.assertEqual(events.call_args.args, ("session", "a", "상담?"))
            self.assertEqual(self.rag.answer("상담?"), data)
            self.post("/api/v1/rag/counselor/answer", question="상담?", mode="detailed")
            self.assertEqual(events.call_args.kwargs["mode"], "detailed")
            self.rag.answer("신청 방법을 자세히 알려 주세요.")
            self.assertEqual(events.call_args.kwargs["mode"], "detailed")
            self.rag.answer("상세 안내", mode="standard")
            self.assertEqual(events.call_args.kwargs["mode"], "standard")
            with self.assertRaises(DeskError):
                self.rag.answer("상담?", mode="any")

    @override_settings(VOC_POLICY_ROUTING="legacy")
    def test_display_uses_staff_identity_and_preserves_answer_and_quotes(self):
        self.staff["name"] = "김상담"
        text = "환불은 구매일부터 7일 이내 신청한다. 배송비 3,000원은 제외된다."
        original = {"answer": text, "quotes": [{"id": 1, "text": text}]}
        cases = (("자세히", "detailed"), ("상세히", "detailed"), ("상세하게", "detailed"),
                 ("상세 안내", "detailed"), ("상세안내", "detailed"), ("예외까지", "detailed"),
                 ("알려줘", "standard"))
        for keyword, expected in cases:
            question = f"환불 기준 {keyword}"
            with self.subTest(keyword=keyword), patch.object(
                    service, "answer_events", return_value=[{"result": original}]) as events:
                data = self.post("/api/policies/answer", question=question, name="가짜")
                self.assertEqual(events.call_args.kwargs["mode"], expected)
                self.assertEqual(data["display_answer"],
                                 "안녕하세요, 김상담님.\n"
                                 "환불은 구매일부터 7일 이내 신청합니다.\n배송비 3,000원은 제외됩니다.")
                self.assertEqual(data["answer"], text)
                self.assertEqual(data["quotes"][0]["text"], text)
                self.assertNotIn("display_answer", original)

    def test_display_preserves_dates_negation_and_polite_sentences(self):
        self.staff["name"] = "이상담님"
        text = ("신청은 2026. 12. 31.까지 가능하다.환불 수수료는 1,000원이다.\n"
                "환불 비율은 50%다. 결제 방식에 따라 다르다. 연장할 수 없다. 취소는 불가능합니다. 위험이 크다.")
        result = {"answer": text, "quotes": [{"id": 2, "text": text}]}
        with patch.object(service, "answer_events", return_value=[{"result": result}]):
            data = self.rag.answer("신청 기한", mode="detailed")
        self.assertEqual(data["display_answer"].splitlines(), [
            "안녕하세요, 이상담님.",
            "신청은 2026. 12. 31.까지 가능합니다.", "환불 수수료는 1,000원입니다.",
            "환불 비율은 50%입니다.", "결제 방식에 따라 다릅니다.", "연장할 수 없습니다.", "취소는 불가능합니다.",
            "규정에는 “위험이 크다.”라고 명시되어 있습니다.",
        ])

    def test_compound_greeting_once_catalog_titles_and_missing_evidence(self):
        catalog = {"answer": "안녕하세요. 목록입니다.\n\n1. 신규 규정이다.", "quotes": [], "candidate_method": "catalog"}
        missing = {"answer": "조건이 무엇인가요?", "quotes": []}
        reply = {"answer": "2026. 12. 1. 이후에는 3.5%이다. 면제되지 않는다.",
                 "quotes": [{"id": 1, "section_id": "s1", "location": "1행", "text": "3.5%"}]}
        combined = agent.combine_answers({"목록": catalog, "금액": reply, "기한": missing})
        with patch.object(service, "answer_events", return_value=[{"result": combined}]):
            data = self.rag.answer("목록과 금액, 기한")
        self.assertTrue(data["greeting"].startswith("안녕하세요, 상담사님."))
        self.assertEqual([p["display_answer"] for p in data["parts"]],
                         ["목록입니다.\n\n1. 신규 규정이다.", "2026. 12. 1. 이후에는 3.5%입니다.\n면제되지 않습니다.",
                          missing["answer"]])
        with patch.object(service, "answer_events", return_value=[{"result": missing}]):
            self.assertNotIn("display_answer", self.rag.answer("기한"))

    def test_disallow_revoked_and_changed_session_before_result(self):
        for changed in ({"company_id": "b"}, {"can_lookup_policy": False}, {"staff_user_id": "bob"}):
            self.auth.side_effect = [self.staff, {**self.staff, **changed}]
            with patch.object(service, "answer_events", return_value=[{"result": {}}]), self.assertRaises(DeskError):
                self.rag.answer("규정")

    def test_retrieval_never_generates_or_returns_withdrawn_items(self):
        hits = [{"section_id": x} for x in "abc"]
        with (patch.object(service, "policy_matches", return_value={"규정": (hits, [{"raw": "private"}], "hybrid")}),
              patch.object(service.repository, "active_ids", return_value={"b", "c"}),
              patch.object(service, "plan_question", side_effect=AssertionError),
              patch.object(service, "safe_answer", side_effect=AssertionError)):
            self.assertEqual(self.post("/api/v1/rag/counselor/retrieve", question="규정", top_k=1),
                             {"items": [{"section_id": "b"}], "candidate_method": "hybrid"})
            self.auth.side_effect = [self.staff, {**self.staff, "company_id": "b"}]
            with self.assertRaises(DeskError):
                self.rag.retrieve("규정")

    def test_invalid_parameters_and_missing_permission(self):
        for invalid in (0, 7, True):
            with self.assertRaises(DeskError):
                self.rag.retrieve("규정", top_k=invalid)
        for invalid in ("   ", None, "가"*401, "질문\x00"):
            with self.assertRaises(DeskError):
                self.rag.answer(invalid)
        self.auth.return_value = {**self.staff, "can_lookup_policy": False}
        for call in (self.rag.retrieve, self.rag.answer, self.rag.stream):
            with self.assertRaises(DeskError):
                call("규정")


class LexicalTests(SimpleTestCase):
    def test_equivalent_to_reference_including_ties_and_multiple_chunks(self):
        rows = [(str(i), str(i//2), text) for i, text in enumerate(
            ["월별 정산", "주말 환불", "환불", "공휴일 환불 금지", "결제 금액", "", "월별 정산"])]
        index = Index(rows)
        for q in ["주말 환불", "공휴일", "결제", "월별", "?", "금지", "불일치"]:
            for limit in (1, 3, 12):
                self.assertEqual(index.search(q, limit), retrieval.bm25_chunks(q, rows, limit))

    def test_split_scores_and_ties_match_whole_index_across_local_positions(self):
        shared = [("z", "one", "환불"), ("d", "two", "환불"), ("x", "three", "")]
        staff = [("a", "one", "환불"), ("c", "four", "환불"), ("e", "five", "환불 금액 확인 절차")]
        whole = Index(shared + staff)
        left, right = Index(shared), Index(staff)
        for query in ("환불", "환불 금액", "절차", "?"):
            for limit in (1, 2, 12):
                expected = whole.search(query, limit, include_scores=True)
                for first, second in ((left, right), (right, left), (Index([]), whole)):
                    scored = first.search(query, limit, other=second, include_scores=True)
                    self.assertEqual(list(scored.items()), list(expected.items()))
                    self.assertEqual(first.search(query, limit, other=second), list(expected))
        self.assertEqual(left.search("환불", 2, other=right), ["a", "c"])

    def test_cache_isolation_revision_and_eviction(self):
        cache = StaffIndexes()
        load = Mock(return_value=[("id", "sec", "반품 조건")])
        initial = cache.get("a", b"1", load)
        cache.budget = cache.size
        self.assertIs(cache.get("a", b"1", load), initial)
        self.assertIsNot(cache.get("a", b"2", load), initial)
        cache.get("b", b"2", load)
        self.assertEqual(list(cache.entries), ["b"])
        self.assertEqual(load.call_count, 3)
        self.assertNotIn("반품 조건", repr(initial.postings))
        cache.budget = 0
        cache.get("other", b"2", load)
        self.assertNotIn("other", cache.entries)

    def test_compound_revision_is_shared_only_inside_one_snapshot(self):
        cursor = Mock()
        cursor.fetchone.side_effect = [(b"v1",), (None,)]
        cursor.__iter__ = Mock(return_value=iter([("a", "1", "환불"), ("b", "2", "발송")]))
        with patch("apps.rag.counselor.lexical.indexes", StaffIndexes()):
            def batch():
                return service.repository.lexical_batch(cursor, "tenant", ["환불", "발송"],
                                                        "2026-12-29", "model", "rev", 6, include_scores=True)
            results = batch()
            self.assertEqual([list(v) for v in results.values()], [["a"], ["b"]])
            self.assertEqual(cursor.fetchone.call_count, 1)
            self.assertEqual(batch(), {"환불": {}, "발송": {}})
            self.assertEqual(cursor.fetchone.call_count, 2)

    def test_staff_index_skips_body_read_until_catalog_changes(self):
        cursor = Mock()
        cursor.fetchone.side_effect = [(b"r1",), (b"r1",), (b"r2",), (None,)]
        cursor.__iter__ = Mock(side_effect=[iter([("a", "one", "가격")]), iter([("b", "two", "가격")])])
        with patch("apps.rag.counselor.lexical.indexes", StaffIndexes()):
            def search():
                return service.repository.lexical_chunks(cursor, "tenant", "가격", "2026-12-29", "model", "rev", 6)
            self.assertEqual([search(), search(), search(), search()], [["a"], ["a"], ["b"], []])
            self.assertEqual(cursor.__iter__.call_count, 2)


class ClaimTests(SimpleTestCase):
    def respond(self, verdict):
        facts = ["교환은 고객센터에서 신청합니다.", "다만 파손 상품은 사진을 첨부합니다."]
        evidence = {n: {"text": text, "section_id": "s", "title": "안내", "heading_path": "교환",
                        "location": str(n)} for n, text in enumerate(facts, 1)}
        draft = {"claims": [{"text": text, "lines": [n]} for n, text in enumerate(facts, 1)]}
        with (patch.object(agent, "collect_evidence", return_value=evidence),
              patch.object(agent, "run_skill", side_effect=[draft, verdict]) as model):
            result = agent.single_answer("교환 방법과 파손시 예외는?", [], detailed=True)
            self.assertEqual([c.args[0].name for c in model.call_args_list], ["detailed.md", "verify_claims.md"])
            self.assertEqual(model.call_args.args[1]["claim_2"]["자료"][0]["번호"], 1)
            return result

    def test_single_batch_verifies_multiple_claims_and_citations(self):
        result = self.respond({"claim_1": {"lines": [1]}, "claim_2": {"lines": [1]}})
        self.assertEqual([d["quote_ids"] for d in result["details"]], [[1], [2]])
        self.assertIn("사진", result["answer"])
        first = {"answer": "처음", "quotes": [dict(result["quotes"][0], section_id="other")]}
        combined = agent.combine_answers({"처음": first, "다음": result})
        self.assertEqual(combined["parts"][1]["details"][1]["quote_ids"], [3])

    def test_never_drop_an_unverified_exception_and_keep_the_conclusion(self):
        for verdict in ({"claim_1": {"lines": [1]}, "claim_2": {"lines": []}}, {"claim_1": {"lines": [1]}}):
            self.assertFalse(self.respond(verdict)["quotes"])
