from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.skills import aws_gpu
from apps.tickets import services, summary
from config.http import DeskError


@override_settings(VOC_LLM_PROVIDER="aws_gpu")
class TicketSummaryTests(SimpleTestCase):
    @patch.object(summary.aws_gpu, "generate")
    def test_short_text_can_be_reworded_and_mail_history_is_omitted(self, send):
        body = "카드에 핑구 말고 다른 캐릭터가 들어가면 좋을 것 같아요\n> 예전 메일"
        send.return_value = {"summary": "카드 캐릭터 교체 요청"}
        self.assertEqual(summary.summarize_inquiry(body, "gmail"),
                         {"mode": "summary", "text": "카드 캐릭터 교체 요청", "partial": False})
        messages, schema = send.call_args.args
        self.assertEqual(schema, summary.TITLE_FORMAT)
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[1:], [{"role": "user", "content": body.splitlines()[0]}])

    @patch.object(summary.aws_gpu, "generate")
    def test_retries_invented_amount_without_returning_raw_input(self, send):
        send.side_effect = [{"summary": "5,000원 환불 요청"}, {"summary": "반품 가능 여부 문의"}]
        data = summary.summarize_inquiry("반품이 가능한가요?", "discord")
        self.assertEqual(data["text"], "반품 가능 여부 문의")
        self.assertEqual(send.call_count, 2)

    @patch.object(summary, "request_title", return_value="강의 자막 크기 조절 요청")
    def test_how_question_keeps_its_topic_and_intent(self, generate):
        data = summary.summarize_inquiry("강의 자막을 더 크게 보는 방법이 있을까요?", "discord")
        self.assertEqual(data["text"], "강의 자막 크기 조절 방법 문의")
        generate.assert_called_once()

    @patch.object(summary, "request_title")
    def test_long_inquiry_includes_the_middle_and_yields_one_title(self, generate):
        background = [f"접수 경과 {n}번을 첨부합니다." for n in range(230)]
        background.insert(114, "교통카드 환불 방법을 알려 주세요.")
        body = " ".join(background)
        generate.return_value = "교통카드 환불 방법 문의"
        data = summary.summarize_inquiry(body, "discord")
        self.assertEqual(data, {"mode": "summary", "text": "교통카드 환불 방법 문의", "partial": False})
        self.assertGreater(generate.call_count, 2)
        self.assertIn("교통카드 환불 방법을 알려 주세요.", generate.call_args.args[0][0]["content"])

    @patch.object(summary, "request_title", return_value="배송 현황 문의")
    def test_exceptionally_large_text_discloses_partial_coverage(self, generate):
        data = summary.summarize_inquiry("배송 현황 " * 3000, "discord")
        self.assertTrue(data["partial"])
        self.assertEqual(generate.call_count, summary.MAX_CHUNKS + 1)

    @override_settings(VOC_LLM_PROVIDER="runpod")
    @patch.object(summary.aws_gpu, "generate")
    def test_title_requires_gpu_provider(self, generate):
        with self.assertRaisesRegex(aws_gpu.Unavailable, "gpu_not_configured"):
            summary.summarize_inquiry("환불 요청", "discord")
        generate.assert_not_called()

    @patch.object(summary.aws_gpu, "generate")
    def test_explicit_deadline_retry_keeps_the_same_provider(self, generate):
        generate.side_effect = [{"summary": "환불 요청"}, {"summary": "내일까지 환불 요청"}]
        value = summary.summarize_inquiry("내일까지 환불해 주세요.", "discord")
        self.assertEqual(value["text"], "내일까지 환불 요청")
        self.assertEqual(generate.call_count, 2)
        self.assertIn("내일까지", generate.call_args.args[0][-1]["content"])

    @patch.object(services, "open_desk")
    def test_title_availability_and_notices(self, opened):
        desk = opened.return_value.__enter__.return_value
        desk.summary_source.return_value = {"body": "배송 문의", "channel": "discord"}
        with patch.object(aws_gpu, "in_service_hours", return_value=False), patch.object(aws_gpu.runpod.CLIENT, "open") as post:
            with self.assertRaises(DeskError) as caught:
                services.summarize_ticket("session", 10)
            post.assert_not_called()
            self.assertEqual(caught.exception.message, aws_gpu.HOURS)
        with patch.object(aws_gpu, "generate", side_effect=aws_gpu.Unavailable("gpu_unavailable")) as generate:
            with self.assertRaises(DeskError) as caught:
                services.summarize_ticket("session", 10)
            self.assertEqual(caught.exception.status, 503)
            self.assertEqual(caught.exception.code, "SUMMARY_UNAVAILABLE")
            self.assertEqual(caught.exception.message, aws_gpu.UNAVAILABLE)
            generate.assert_called_once()
