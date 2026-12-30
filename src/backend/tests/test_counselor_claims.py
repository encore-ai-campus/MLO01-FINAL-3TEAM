from unittest.mock import patch

from django.test import SimpleTestCase

from apps.skills.policy import agent


class CounselorClaimTests(SimpleTestCase):
    question = "첫 집하 기록이 없을 때 언제 누구에게 확인하고 도착일은 어떻게 안내하나요?"
    deadline = "첫 집하 기록이 없으면 송장 발급 시각부터 18시간이 지난 뒤 물류팀에 확인을 요청합니다."
    restriction = "집하 확인 전에는 도착일을 확정하지 않습니다."
    source = {"section_id": "s", "title": "배송 규정", "heading_path": "첫 집하 전", "version_no": 1,
              "source_positions": ["1행", "2행"], "body_text": deadline + "\n" + restriction}

    def answer(self, *, detailed, joined=False, reject=False):
        def generate(path, payload, schema):
            if path.name in ("detailed.md", "compose.md"):
                self.assertEqual(schema["properties"]["claims"]["maxItems"], 3 if detailed else 2)
                lines = {row["원문"]: row["번호"] for row in payload["자료"]}
                if joined:
                    text = self.deadline[:-4] + "하며, " + self.restriction
                    return {"claims": [{"text": text, "lines": [lines[self.deadline], lines[self.restriction]]}]}
                return {"claims": [{"text": text, "lines": [lines[text]]} for text in (self.deadline, self.restriction)]}
            if joined:
                self.assertEqual(path, agent.VERIFY)
                texts = [r["원문"] for r in payload["자료"]]
                self.assertCountEqual(texts, [self.deadline, self.restriction])
                return {"lines": [texts.index(self.deadline) + 1] if reject else [1, 2]}
            self.assertEqual(path.name, "verify_claims.md")
            self.assertEqual(payload["claim_1"]["자료"][0]["원문"], self.deadline)
            self.assertEqual(payload["claim_2"]["자료"][0]["원문"], self.restriction)
            return {"claim_1": {"lines": [1]}, "claim_2": {"lines": [] if reject else [1]}}

        with patch.object(agent, "run_skill", side_effect=generate) as model:
            result = agent.single_answer(self.question, [self.source], detailed=detailed)
            self.assertEqual(model.call_count, 2)
            return result

    def test_both_modes_verify_independent_claims_together(self):
        for detailed in (True, False):
            with self.subTest(detailed=detailed):
                result = self.answer(detailed=detailed)
                self.assertEqual(result["answer"], self.deadline + "\n" + self.restriction)
                self.assertEqual([d["quote_ids"] for d in result["details"]],
                                 [[quote["id"]] for quote in result["quotes"]])
                self.assertEqual(len(result["quotes"]), 2)
                self.assertFalse(self.answer(detailed=detailed, reject=True)["quotes"])

    def test_numeric_anchor_does_not_remove_the_other_instruction(self):
        result = self.answer(detailed=True, joined=True)
        self.assertCountEqual([q["text"] for q in result["quotes"]], [self.deadline, self.restriction])
        self.assertFalse(self.answer(detailed=True, joined=True, reject=True)["quotes"])

    def test_excerpt_marker_cannot_hide_an_additional_claim(self):
        with patch.object(agent, "run_skill", return_value={"claims": [
            {"text": "원문", "lines": [1]}, {"text": self.restriction, "lines": [2]}
        ]}) as model:
            self.assertFalse(agent.single_answer(self.question, [self.source])["quotes"])
            model.assert_called_once()

    def test_simple_request_has_one_claim_even_when_several_passages_match(self):
        draft = {"claims": [{"text": "확인합니다.", "lines": [1]}, {"text": "요청합니다.", "lines": [2]}]}
        with patch.object(agent, "run_skill", return_value=draft) as model:
            with self.assertRaisesRegex(ValueError, "invalid_policy_claims"):
                agent.single_answer("첫 집하 확인 기한은?", [self.source])
            self.assertEqual(model.call_args.args[2]["properties"]["claims"]["maxItems"], 1)
            model.assert_called_once()
