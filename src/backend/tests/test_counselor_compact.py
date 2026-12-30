from copy import deepcopy
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from apps.skills.policy import agent
from apps.skills.policy.compact import compact_materials


@override_settings(VOC_POLICY_COMPACT_EVIDENCE=True)
class CompactCounselorTests(SimpleTestCase):
    sentence = "카드 환불은 취소 승인일부터 3영업일 후에 반영됩니다."
    question = "카드 환불은 언제 반영되나요?"

    def source(self):
        return {"title": "카드 환불", "heading_path": "환불 기준", "body_text": self.sentence,
                "section_id": "a", "source_positions": ["1행"], "version_no": 1}

    def candidates(self):
        return [self.source(), {**self.source(), "section_id": "b", "heading_path": "접수 확인",
                               "body_text": "접수한 내역은 보관함에서 조회합니다."}]

    def test_single_source_and_mixed_table_keep_flat_conditions(self):
        table = {**self.source(), "section_id": "t", "heading_path": "승인 취소",
                 "body_text": "적용 조건 · 승인 전 | 처리 · 신청 철회"}
        dated = {**self.source(), "section_id": "d", "body_text": "3월 20일 토요일 13:25에 처리한 사례입니다."}
        for rows in ([self.source()], [table, self.source()], [self.source(), table], [self.source(), dated]):
            with patch.object(agent, "run_skill", side_effect=OSError) as invoke, self.assertRaises(OSError):
                agent.single_answer(self.question, rows)
            self.assertEqual(invoke.call_args.args[0].name, "compose.md")
            self.assertNotIn("근거", invoke.call_args.args[1]["자료"][0])

    def test_same_heading_does_not_join_distinct_sources_or_change_citation_numbers(self):
        texts = [self.sentence, "단, 해외 카드는 제외합니다.", "별도 기준", "다른 조항", self.sentence]
        rows = [{"번호": n, "문서명": "환불", "조항": "신청", "원문": t}
                for n, t in enumerate(texts, 1)]
        rows[0]["발췌 가능"] = True
        rows[3]["조항"] = "상세"
        original = deepcopy(rows)
        groups = compact_materials(rows, ["a", "a", "b", "b", "a"])
        self.assertEqual([len(item["근거"]) for item in groups], [2, 1, 1, 1])
        self.assertEqual([dict(문서명=g["문서명"], 조항=g["조항"], **line)
                          for g in groups for line in g["근거"]], original)
        self.assertEqual(rows, original)
        with self.assertRaises(ValueError):
            compact_materials(rows, ["a"])

    def test_only_draft_is_grouped_and_verifier_sees_original_context(self):
        audit = {}
        draft = {"claims": [{"text": "원문", "lines": [1]}]}
        with patch.object(agent, "run_skill", side_effect=[draft, {"lines": [1]}]) as invoke:
            reply = agent.single_answer(self.question, self.candidates(), audit=audit)
        first, second = invoke.call_args_list
        self.assertEqual(first.args[0].name, "compact.md")
        self.assertTrue(first.args[1]["자료"][0]["근거"][0]["발췌 가능"])
        self.assertEqual(second.args[0], agent.VERIFY)
        self.assertEqual(second.args[1]["답변"], self.sentence)
        self.assertEqual(second.args[1]["자료"][0]["원문"], self.sentence)
        self.assertNotIn("근거", second.args[1]["자료"][0])
        self.assertEqual(audit["generation"][0]["location"], "1행")
        self.assertEqual(reply["quotes"][0]["section_id"], "a")

    def test_unverified_claim_is_not_returned(self):
        draft = {"claims": [{"text": "원문", "lines": [1]}]}
        with patch.object(agent, "run_skill", side_effect=[draft, {"lines": []}]):
            reply = agent.single_answer(self.question, self.candidates())
        self.assertFalse(reply["quotes"])

    def test_clarification_sees_unmodified_payload(self):
        with patch.object(agent, "run_skill", side_effect=[{"claims": []}, {"question": ""}]) as invoke:
            agent.single_answer(self.question, self.candidates())
        request = invoke.call_args
        self.assertEqual(request.args[0].name, "clarify.md")
        self.assertEqual(request.args[1]["자료"][0]["원문"], self.sentence)

    def test_explicit_detail_and_customer_use_original_prompts(self):
        for is_customer in (False, True):
            invoke = Mock(side_effect=OSError)
            with patch.object(agent, "run_skill", invoke), self.assertRaises(OSError):
                agent.single_answer(self.question, [self.source()], detailed=not is_customer,
                                    generate=invoke if is_customer else None)
            self.assertEqual(invoke.call_args.args[0].name, "compose.md" if is_customer else "detailed.md")
            self.assertNotIn("근거", invoke.call_args.args[1]["자료"][0])

    @override_settings(VOC_POLICY_COMPACT_EVIDENCE=False)
    def test_rollback_preserves_standard_mode(self):
        with patch.object(agent, "run_skill", side_effect=OSError) as invoke, self.assertRaises(OSError):
            agent.single_answer(self.question, self.candidates())
        self.assertEqual(invoke.call_args.args[0].name, "compose.md")
        self.assertEqual(invoke.call_args.args[1]["자료"][0]["원문"], self.sentence)

    def test_comparison_uses_standard_payload(self):
        with patch.object(agent, "run_skill", side_effect=OSError) as invoke, self.assertRaises(OSError):
            agent.single_answer(self.question, self.candidates(), peer="현금 환불 기한은 어떻게 되나요?")
        self.assertEqual(invoke.call_args.args[0].name, "compose.md")
        self.assertEqual(invoke.call_args.args[1]["자료"][0]["원문"], self.sentence)

    def test_nonfirst_reference_resolves_to_original_row(self):
        body = "신청한 날부터 진행 상태를 확인할 수 있습니다."
        rows = {n: {**self.source(), "text": text, "location": f"{n}행"}
                for n, text in enumerate((body, self.sentence), 1)}
        draft = {"claims": [{"text": "원문", "lines": [2]}]}
        with (patch.object(agent, "collect_evidence", return_value=rows),
              patch.object(agent, "run_skill", side_effect=[draft, {"lines": [1]}]) as invoke):
            reply = agent.single_answer(self.question, self.candidates())
        self.assertEqual(invoke.call_args_list[0].args[1]["자료"][0]["근거"][1]["번호"], 2)
        self.assertEqual(invoke.call_args_list[1].args[1]["자료"][0]["원문"], self.sentence)
        self.assertEqual(reply["quotes"][0]["location"], "2행")
