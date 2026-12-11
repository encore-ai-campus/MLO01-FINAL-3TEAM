from unittest import TestCase
from unittest.mock import patch

from apps.skills.handover.scripts import summarize as skill
from apps.skills.handover.scripts.korean import korean_prose
from apps.tickets import services
from config.http import DeskError


def message(body, source_id="c", role="customer"):
    return {"body": body, "source_id": source_id, "role": role}


def result(text, sources=(1,), topic=""):
    return {"topic": topic, "summary": text, "sources": list(sources)}


class KoreanHandoverTest(TestCase):
    def test_direct_korean_answer_for_different_languages_and_short_inputs(self):
        for body, expected in (
            ("Can I get a refund?", "환불 가능 여부를 문의했다."),
            ("返金？", "환불 가능 여부를 문의했다."),
            ("我的订单到哪里了？", "주문 배송 현황을 문의했다."),
            ("¿Pueden enviarme la factura?", "청구서 발송을 요청했다."),
            ("Где мой заказ?", "주문 배송 현황을 문의했다."),
            ("أين طلبي؟", "주문 배송 현황을 문의했다."),
            ("iPhone 15 결제가 실패했어요. Can you help?", "iPhone 15 결제 실패로 도움을 요청했다."),
        ):
            with self.subTest(body=body), patch.object(skill, "run_skill", return_value=result(expected)) as model:
                summary = skill.summarize([message(body)], "discord")
                self.assertEqual(summary, {"mode": "summary", "text": expected, "partial": False, "evidence": ["c"]})
                self.assertEqual(model.call_args.args[1]["출력 언어"], "한국어")
                model.assert_called_once()

    def test_foreign_output_is_retried_with_translated_numbered_evidence(self):
        body = "商品がまだ届きません。配送状況を確認してもらえますか？"
        translated = "상품이 아직 도착하지 않았습니다. 배송 상태를 확인해 주실 수 있나요?"
        with patch.object(skill, "run_skill", side_effect=[result(body), {"1": translated}, result(translated)]) as model:
            output = skill.summarize([message(body)], "gmail")
        self.assertEqual(output["text"], "상품이 아직 도착하지 않았고, 배송 상태를 확인할 수 있는지 문의했다.")
        self.assertEqual(output["evidence"], ["c"])
        first, translation, retry = model.call_args_list
        self.assertEqual([c.args[0] for c in (first, translation, retry)], [skill.SKILL, skill.TRANSLATION, skill.SKILL])
        self.assertEqual(translation.args[1], {"1": body})
        self.assertEqual(retry.args[1]["상담 자료"][0]["내용"], translated)

    def test_foreign_source_never_becomes_the_summary_after_failures(self):
        for body in ("Need a refund?", "退款可以吗？", "Remboursement possible ?", "환불 요청. Please reply in English."):
            with self.subTest(body=body), patch.object(skill, "run_skill", return_value=result(body)):
                with self.assertRaises(ValueError):
                    skill.summarize([message(body)], "discord")

    def test_foreign_declarative_request_uses_translated_evidence_first(self):
        body = "Je souhaite recevoir la facture par e-mail."
        translated = "청구서를 이메일로 받고 싶습니다."
        with patch.object(skill, "run_skill", side_effect=[
            {"1": translated}, result("청구서 발송을 이메일로 요청했다."),
        ]) as model:
            summary = skill.summarize([message(body)], "gmail")
        self.assertEqual(summary["text"], "청구서 발송을 이메일로 요청했다.")
        self.assertEqual(model.call_args_list[0].args[0], skill.TRANSLATION)

    def test_customer_question_does_not_become_an_unmade_staff_promise(self):
        with patch.object(skill, "run_skill", side_effect=[
            result("주문의 위치를 확인해 드리겠습니다."), {"1": "제 주문은 어디 있나요?"},
            result("주문의 위치를 문의했다."),
        ]) as model:
            summary = skill.summarize([message("أين طلبي؟")], "discord")
        self.assertEqual(summary["text"], "주문의 위치를 문의했다.")
        self.assertEqual(model.call_count, 3)

    def test_each_sentence_and_foreign_quotes_are_checked_but_grounded_identifiers_are_allowed(self):
        for text in ("Refund please.", "환불이 필요하다. Refund please.", "고객은 ‘Please help’라고 했다.",
                     "배송이 늦어 退款を希望했다.", "Please 도와주세요.", "HELP ME PLEASE라고 말했다."):
            with self.subTest(text=text):
                self.assertFalse(korean_prose(text, text))
        text = "iPhone 15의 USB 오류로 AB-204 주문을 문의했다."
        self.assertTrue(korean_prose(text, "iPhone 15, USB, AB-204"))
        self.assertFalse(korean_prose(text, "iPhone 15, USB, AB-205"))

    def test_bad_translation_is_not_used_as_evidence(self):
        body = "Was order AB-204 charged $25?"
        for invalid in ({"3": "결제 여부를 문의했다."}, {"1": "주문 AB-204에서 52달러가 결제됐나요?"},
                        {"1": "주문 AB-204에서 25원이 결제됐나요?"}, {"1": "204 주문에서 25달러가 결제됐나요?"},
                        {"1": "Were you charged $25?"}):
            with self.subTest(invalid=invalid), patch.object(skill, "run_skill",
                    side_effect=[result(body), invalid, result("없는 주문 XY-800의 결제를 문의했다.")]) as model:
                with self.assertRaises(ValueError):
                    skill.summarize([message(body)], "discord")
                self.assertEqual(model.call_args.args[1]["상담 자료"][0]["내용"], body)
        with patch.object(skill, "run_skill", return_value=result("AB-204 주문의 25달러 결제 여부를 문의했다.")):
            self.assertIn("25달러", skill.summarize([message(body)], "discord")["text"])

    def test_foreign_topics_and_staff_quotes_cannot_leak_from_postprocessing(self):
        with patch.object(skill, "run_skill", return_value=result("배송비 환불을 요청했다.", (1, 2), "Late Delivery")):
            rows = [message("Late Delivery", "a"), message("배송비 환불을 요청합니다.", "b")]
            self.assertEqual(skill.summarize(rows, "discord")["text"], "배송비 환불을 요청했다.")
        rows = [message("처음에 안내받은 설명을 읽고 다시 확인했습니다. " * 8 + "청구서를 보내 주세요."),
                message("We will send it by mail.", "s", "staff")]
        with patch.object(skill, "run_skill", return_value=result("not valid", (99,))):
            summary = skill.summarize(rows, "gmail")
        self.assertNotIn("mail", summary["text"])
        self.assertEqual(summary["evidence"], ["c"])

    def test_validated_translation_preserves_amount_omitted_by_model(self):
        body = "Was order AB-204 charged $25 twice? Can one charge be refunded?"
        translation = "AB-204 주문에 $25가 두 번 청구됐습니다. 한 건을 환불할 수 있나요?"
        with patch.object(skill, "run_skill", side_effect=[
            result(body), {"1": translation}, result("AB-204 주문의 환불 여부를 문의했다."),
        ]):
            summary = skill.summarize([message(body)], "discord")
        self.assertEqual(summary["text"], "AB-204 주문에 $25가 두 번 청구됐고, 한 건을 환불할 수 있는지 문의했다.")
        self.assertEqual(summary["evidence"], ["c"])

    def test_translation_limit_marks_partial_and_preserves_the_latest_source_id(self):
        rows = [message("Where is my order?", f"c{i}") for i in range(8)]
        def infer(path, data, schema):
            if path == skill.TRANSLATION:
                self.assertEqual(len(data), 6)
                self.assertTrue({"1", "8"} <= set(data))
                return dict.fromkeys(data, "주문 배송 현황을 알려 주세요.")
            return result("주문 배송 현황을 문의했다." if "다시 쓰기" in data else "Order whereabouts?", [8])
        with patch.object(skill, "run_skill", side_effect=infer):
            summary = skill.summarize(rows, "discord")
        self.assertTrue(summary["partial"])
        self.assertEqual(summary["evidence"], ["c7"])

    def test_web_service_returns_korean_retry_message_on_exhaustion(self):
        with patch.object(services, "open_desk") as desk, patch.object(skill, "run_skill", return_value=result("Refund?")):
            desk.return_value.__enter__.return_value.summary_source.return_value = {
                "messages": [message("Refund?")], "channel": "discord"}
            with self.assertRaises(DeskError) as caught:
                services.summarize_ticket("fixture", "fixture", handover=True)
        self.assertEqual((caught.exception.status, caught.exception.code), (502, "SUMMARY_INVALID"))
        self.assertIn("한국어 요약", caught.exception.message)
        self.assertIn("다시 시도", caught.exception.message)
