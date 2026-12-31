import json
from datetime import datetime
from io import BytesIO
from unittest.mock import patch

from django.conf import settings
from django.template.loader import render_to_string
from django.test import SimpleTestCase, override_settings

from apps.rag.counselor import service
from apps.skills import aws_gpu, ollama, runpod
from apps.skills.policy.planning import PLAN
from apps.tickets import softening


@override_settings(VOC_LLM_PROVIDER="aws_gpu", VOC_AWS_GPU_HOST="vip-l4.test.ts.net",
                   VOC_AWS_GPU_API_KEY="fixture", VOC_RUNPOD_API_KEY="also-configured",
                   VOC_RUNPOD_ENDPOINT_ID="test")
class GpuOnlyTests(SimpleTestCase):
    def setUp(self):
        for target, name in [(runpod, "generate"), (runpod.readiness, "available"),
                             (softening, "local_rewrite"), (softening, "canary_rewrite"),
                             (ollama.CLIENT, "open")]:
            self.enterContext(patch.object(target, name, side_effect=AssertionError(name)))
        self.slot = self.enterContext(patch.object(ollama, "policy_slot"))
        self.http = self.enterContext(patch.object(runpod.CLIENT, "open"))
        self.clock = self.enterContext(patch.object(aws_gpu, "datetime"))
        self.clock.now.return_value = datetime(2026, 12, 18, 13, tzinfo=aws_gpu.SEOUL)

    def response(self, content, finish="stop"):
        return BytesIO(json.dumps({"model": settings.VOC_AWS_GPU_MODEL, "choices": [
            {"finish_reason": finish, "message": {"content": json.dumps(content)}}
        ]}).encode())

    def test_daily_window(self):
        for day, hour, minute, expected in [
            (18, 8, 59, False), (18, 9, 0, True), (18, 17, 59, True), (18, 18, 0, False),
            (19, 9, 0, True), (20, 17, 59, True), (20, 18, 0, False),
        ]:
            self.clock.now.return_value = datetime(2026,12,day,hour,minute,tzinfo=aws_gpu.SEOUL)
            self.assertEqual(aws_gpu.in_service_hours(), expected)
            self.clock.now.assert_called_with(aws_gpu.SEOUL)

    def test_no_runpod_even_with_existing_credentials(self):
        self.assertFalse(runpod.configured())
        with self.assertRaises(runpod.InvalidResponse):
            runpod.active_worker_count()
        with self.assertRaises(runpod.ActiveWorkersUnavailable):
            runpod.request("health", timeout=1)
        self.http.assert_not_called()

    def test_private_vllm(self):
        self.http.return_value = self.response({"answer": "OK"})
        with ollama.skill_request():
            result = ollama.run_skill(PLAN, {}, {"type": "object"})
            self.assertEqual(ollama.skill_metadata(PLAN)["provider"], "AWS GPU")
        self.slot.assert_called_once_with()
        self.assertEqual(result["answer"], "OK")
        request = self.http.call_args.args[0]
        self.assertEqual(request.full_url, "https://vip-l4.test.ts.net/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer fixture")
        self.assertEqual(json.loads(request.data)["max_tokens"], 320)

    def test_counselor_restarts_only_truncated_draft_with_same_evidence(self):
        schema = {"type": "object", "required": ["claims"]}
        complete = {"claims": [{"text": "제주 추가 운임은 3,000원입니다.", "lines": [1]}]}
        for name in ("compose.md", "compact.md", "detailed.md"):
            with self.subTest(name=name), ollama.skill_request():
                self.http.reset_mock()
                self.slot.reset_mock()
                self.http.side_effect = [self.response({"claims": ["discard me"]}, "length"),
                                         self.response(complete)]
                result = ollama.run_skill(PLAN.parent / "counselor" / name, {"자료": ["제주 3,000원"]}, schema)
                self.assertEqual(result, complete)
                self.assertIsNone(ollama.current_route.get().gpu_notice)
                self.slot.assert_called_once_with()
                first, second = [json.loads(call.args[0].data) for call in self.http.call_args_list]
                self.assertEqual((first["max_tokens"], second["max_tokens"]), (320, 512))
                self.assertEqual(first["response_format"], second["response_format"])
                self.assertEqual(first["messages"][1:], second["messages"][1:])
                self.assertTrue(second["messages"][0]["content"].startswith(first["messages"][0]["content"]))
                self.assertNotIn("discard me", json.dumps(second))

    def test_counselor_stops_after_second_limit_and_validates_retry(self):
        for finish, reason in [("length", "output_limit"), ("stop", "gpu_unavailable")]:
            with self.subTest(reason=reason), ollama.skill_request():
                self.http.reset_mock()
                self.http.side_effect = [self.response({}, "length"), self.response({}, finish)]
                with self.assertRaisesRegex(aws_gpu.Unavailable, reason):
                    ollama.run_skill(PLAN.parent / "counselor/compose.md", {}, {"required": ["claims"]})
                self.assertEqual(self.http.call_count, 2)
                notice = ollama.current_route.get().gpu_notice
                if finish == "length":
                    self.assertIn("질문을 나누어", notice)
                else:
                    self.assertEqual(notice, aws_gpu.UNAVAILABLE)

    def test_no_retry_for_non_drafts_or_unrelated_errors(self):
        for path, response in [
            (PLAN, self.response({}, "length")),
            (PLAN.parent / "compose.md", self.response({}, "length")),
            (PLAN.parent / "counselor/verify_claims.md", self.response({}, "length")),
            (PLAN.parent / "counselor/compose.md", TimeoutError()),
            (PLAN.parent / "counselor/compose.md", self.response({}, "content_filter")),
            (PLAN.parent / "counselor/compose.md", self.response([])),
        ]:
            with self.subTest(path=path), ollama.skill_request():
                self.http.reset_mock()
                self.http.side_effect = [response]
                with self.assertRaises(aws_gpu.Unavailable):
                    ollama.run_skill(path, {}, {"type": "object"})
                self.assertEqual(self.http.call_count, 1)

    def test_policy_coordination_failure_does_not_submit_or_fall_back(self):
        self.slot.side_effect = aws_gpu.Unavailable("policy_gpu_coordination")
        with ollama.skill_request():
            with self.assertRaises(aws_gpu.Unavailable):
                ollama.run_skill(PLAN, {}, {})
            self.assertEqual(ollama.current_route.get().gpu_notice, aws_gpu.UNAVAILABLE)
        self.http.assert_not_called()

    def test_softening_success(self):
        self.http.return_value = self.response({"body": "배송 일정을 확인해 주세요."})
        trace = {}
        result = softening.request_softening(None, "배송 일정을 알려 줘.", trace=trace)
        self.assertIn("배송", result["body"])
        self.assertEqual(trace["route"], "aws_gpu")
        self.assertNotIn("max_tokens", json.loads(self.http.call_args.args[0].data))

    def test_gpu_title_constraints_leave_body_and_numbered_titles_intact(self):
        for title in ("배송 지연", "배송 3건"):
            with self.subTest(title=title):
                self.http.return_value = self.response({"title": title, "body": "7일 지연"})
                softening.request_softening(title, "7일 지연")
                request = json.loads(self.http.call_args.args[0].data)
                fields = request["response_format"]["json_schema"]["schema"]["properties"]
                self.assertNotIn("pattern", fields["body"])
                self.assertEqual("pattern" in fields["title"], title == "배송 지연")

    def test_gpu_title_still_rejects_new_digits(self):
        self.http.return_value = self.response({"title": "배송 지연 7일", "body": "7일 지연"})
        with self.assertRaises(aws_gpu.Unavailable) as caught:
            softening.request_softening("배송 지연", "7일 지연")
        self.assertEqual(str(caught.exception.__cause__), "response_schema")
        with patch.object(aws_gpu, "generate", return_value={"title": "배송 지연 7일", "body": "7일 지연"}):
            with self.assertRaisesRegex(softening.RewriteError, "number_added"):
                softening.request_softening("배송 지연", "7일 지연")

    def test_off_hours_no_requests(self):
        self.clock.now.return_value = datetime(2026,12,18,18,tzinfo=aws_gpu.SEOUL)
        result = list(service.answer_events(None, 1, "배송 규정은?"))[-1]["result"]
        self.assertEqual(result["answer"], aws_gpu.HOURS)
        with self.assertRaisesRegex(aws_gpu.Unavailable, "outside_hours"):
            softening.request_softening(None, "배송 확인")
        self.http.assert_not_called()

    def test_outage(self):
        self.http.side_effect = TimeoutError()
        # A single question now reaches the GPU for the first time at composition.
        row = {"section_id": "s", "title": "배송", "heading_path": "기한", "version_no": 1,
               "source_positions": ["1행"], "body_text": "배송은 2일 이내입니다."}
        with patch.object(service, "policy_matches", return_value={"배송은 며칠 걸리나요?": ([], [row], "keyword")}):
            result = list(service.answer_events(None, 1, "배송은 며칠 걸리나요?"))[-1]["result"]
        self.assertEqual(result["answer"], aws_gpu.UNAVAILABLE)
        self.assertEqual(self.http.call_count, 1)
        with self.assertRaises(aws_gpu.Unavailable):
            softening.request_softening(None, "배송 확인")

    def test_planner_outage_on_compound_question(self):
        self.http.side_effect = TimeoutError()
        result = list(service.answer_events(None, 1, "배송 기한과 환불 기한을 비교해줘"))[-1]["result"]
        self.assertEqual(result["answer"], aws_gpu.UNAVAILABLE)
        self.assertEqual(self.http.call_count, 1)

    def test_no_silent_completion(self):
        for response in (self.response({}, "length"), self.response([]), BytesIO(b"{}")):
            self.http.return_value = response
            with self.assertRaises(aws_gpu.Unavailable):
                ollama.run_skill(PLAN, {}, {"type": "object"})

    def test_no_key_or_non_tailnet(self):
        for config in ({"VOC_AWS_GPU_API_KEY": ""}, {"VOC_AWS_GPU_HOST":"public.example.org"}):
            with self.settings(**config), self.assertRaises(aws_gpu.Unavailable):
                ollama.run_skill(PLAN, {}, {})
        self.http.assert_not_called()

    def test_failure_shows_notice_and_retains_original_button(self):
        html = render_to_string("tickets/includes/inquiry_controls.html",
                                {"state":"순화 실패", "gpu_hours":aws_gpu.HOURS, "mark_softened":True})
        self.assertIn(aws_gpu.HOURS, html)
        self.assertIn("원문보기", html)
        self.assertNotIn('data-gpu-notice role="status" hidden', html)

    def test_worker_stops_after_outage_and_records_reason(self):
        job = dict(title=None, body="배송 확인", company_id=1, event_id=2, preprocess_version=4,
                   body_version=1, softening_attempt_count=1, softening_attempt_base=0)
        self.http.side_effect = TimeoutError()
        with (patch.object(softening, "claim", return_value=(True, job)),
              patch.object(softening, "transaction"), patch.object(softening, "connection") as db):
            self.assertTrue(softening.process_one())
        params = db.cursor.return_value.__enter__.return_value.execute.call_args.args[1]
        self.assertEqual(params[0], "failed")
        self.assertEqual(json.loads(params[3])["error"]["reason"], "gpu_unavailable")
        self.http.assert_called_once()

    def test_deadline_checked_before_each_skill(self):
        self.http.return_value = self.response({"answer": "OK"})
        with ollama.skill_request():
            ollama.run_skill(PLAN, {}, {})
            self.clock.now.return_value = datetime(2026, 12, 18, 18, tzinfo=aws_gpu.SEOUL)
            with self.assertRaisesRegex(aws_gpu.Unavailable, "outside_hours"):
                ollama.run_skill(PLAN, {}, {})
        self.http.assert_called_once()

class PrivateTransportTest(SimpleTestCase):
    def setUp(self):
        aws_gpu._pool.cache_clear()
        self.addCleanup(aws_gpu._pool.cache_clear)

    @patch.object(aws_gpu, "HTTPSConnectionPool")
    def test_reuse_only_with_matching_ca_and_no_post_retry(self, factory):
        pool = factory.return_value
        pool.urlopen.return_value.status = 200
        pool.urlopen.return_value.data = b'{"ok":true}'
        for _ in range(2):
            self.assertEqual(aws_gpu._private_completion("gpu.test.ts.net", __file__, "fake", b"{}"), {"ok": True})
        factory.assert_called_once()
        self.assertEqual(factory.call_args.kwargs["cert_reqs"], "CERT_REQUIRED")
        self.assertFalse(pool.urlopen.call_args.kwargs["redirect"])
        self.assertFalse(pool.urlopen.call_args.kwargs["retries"])
        pool.urlopen.return_value.status = 307
        with self.assertRaises(aws_gpu.Unavailable):
            aws_gpu._private_completion("gpu.test.ts.net", __file__, "fake", b"{}")
        self.assertEqual(pool.urlopen.call_count, 3)
        aws_gpu._pool("gpu.test.ts.net", __file__, (1, 2, 3))
        self.assertEqual(factory.call_count, 2)
