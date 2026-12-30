from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.rag.counselor import routing
from apps.skills.policy import agent


@override_settings(VOC_POLICY_GROUNDING=True, VOC_POLICY_COMPLETENESS=True)
class CounselorGuardTests(SimpleTestCase):
    def setUp(self):
        self.question = "할부 수수료를 돌려받을 수 있나요?"
        self.source = {"title": "결제", "heading_path": "취소", "body_text": "취소 수수료는 없습니다.",
                       "section_id": "s1", "source_positions": ["1행"], "version_no": 1}

    def test_missing_fee_blocks_generation_and_records_reason(self):
        audit = {"routing": {"reason_codes": []}}
        with patch.object(agent, "run_skill") as generate:
            result = agent.safe_answer(self.question, [self.source], audit=audit)
        generate.assert_not_called()
        self.assertEqual(result["answer"], agent.UNSUPPORTED)
        routing.finish(audit["routing"], result)
        self.assertEqual(audit["routing"]["outcome"], "abstain")
        self.assertEqual(audit["routing"]["reason_codes"], ["UNSUPPORTED_TARGET"])

    def test_check_the_final_citation_even_if_another_source_mentions_the_fee(self):
        result = {"answer": "수수료가 없습니다.", "quotes": [{"text": "취소 수수료는 없습니다."}]}
        with patch.object(agent, "single_answer", return_value=result):
            self.assertEqual(agent.safe_answer(self.question, [])["quotes"], [])
            with self.settings(VOC_POLICY_GROUNDING=False):
                self.assertEqual(agent.safe_answer(self.question, []), result)

    def test_customer_generator_bypasses_counselor_checks(self):
        with patch("apps.rag.counselor.grounding.unsupported_request") as guard, \
                patch("apps.rag.counselor.completeness.bind_passages") as bind:
            replies = iter([{"claims": []}, {"question": ""}])
            agent.single_answer(self.question, [self.source], generate=lambda *args: next(replies))
        guard.assert_not_called()
        bind.assert_not_called()

    def test_document_review_has_precedence(self):
        with patch.object(agent, "needs_review", return_value=True):
            response = agent.safe_answer(self.question, [self.source])
        self.assertEqual(response["answer"], agent.REVIEW_MESSAGE)

    def test_restored_scan_origin_must_pass_independent_review(self):
        body = "마지막 이동 스캔부터 36시간 동안 움직임이 없으면 조사한다."
        source = {**self.source, "title": "배송", "heading_path": "조회", "body_text": body}
        question = "이동이 멈추면 언제 확인하나요?"
        draft = {"claims": [{"lines": [1], "text": "36시간입니다."}]}
        for detailed in (False, True):
            with self.subTest(detailed=detailed), patch.object(
                agent, "run_skill", side_effect=[draft, {"lines": []}]
            ) as invoke:
                response = agent.safe_answer(question, [source], detailed=detailed)
                self.assertEqual(invoke.call_args.args[0], agent.VERIFY)
                self.assertEqual(invoke.call_args.args[1]["답변"], body)
                self.assertFalse(response["quotes"])
                self.assertEqual(response["answer"], agent.UNSUPPORTED)
