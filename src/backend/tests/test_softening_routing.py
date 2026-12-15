import json
from io import BytesIO
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.skills import ollama, runpod
from apps.tickets import softening


@override_settings(VOC_RUNPOD_ENDPOINT_ID="fixture", VOC_RUNPOD_API_KEY="testing",
                   VOC_RUNPOD_MODEL="google/gemma-4-e4b-it", VOC_OLLAMA_URL="http://local.test",
                   VOC_RUNPOD_TRANSPORT="queue")
class SofteningRoutingTests(SimpleTestCase):
    original = {"title": "QA-42 중복 결제", "body": "주문 QA-42 결제가 5,000원씩 두 번 됐습니다. 한 건만 내일까지 취소하세요."}
    polite = {"title": "QA-42 중복 결제", "body": "주문 QA-42 결제가 5,000원씩 두 번 됐습니다. 한 건만 내일까지 취소해 주세요."}

    def setUp(self):
        state = runpod.Readiness()
        self.enterContext(patch.object(runpod, "readiness", state))
        self.minimum = self.enterContext(patch.object(runpod, "active_worker_count", return_value=1))
        state.refresh()
        self.api = self.enterContext(patch.object(runpod, "request"))
        self.local = self.enterContext(patch.object(ollama.CLIENT, "open"))

    def disable(self):
        self.minimum.return_value = 0
        runpod.readiness.refresh()

    def local_reply(self, data, finish="stop", model=None):
        content = {"done_reason": finish, "message": {"content": json.dumps(data, ensure_ascii=False)}, "model": model}
        self.local.return_value = BytesIO(json.dumps(content, ensure_ascii=False).encode())

    def completed(self, data):
        completion = {"finish_reason": "stop", "message": {"content": json.dumps(data, ensure_ascii=False)}}
        return {"status": "COMPLETED", "id": "sample", "output": [{"choices": [completion]}]}

    def use_virtual_clock(self):
        self.now = 0

        def advance(interval):
            self.now += interval
            if self.now % runpod.CONFIG_INTERVAL == 0:
                runpod.readiness.refresh()

        self.enterContext(patch.object(runpod, "monotonic", side_effect=lambda: self.now))
        self.enterContext(patch.object(runpod, "sleep", side_effect=advance))

    @override_settings(VOC_RUNPOD_TRANSPORT="openai")
    def test_direct_runpod_chat_preserves_schema_and_skips_the_async_job_api(self):
        answer = self.completed(self.polite)["output"][0]
        answer["model"] = "google/gemma-4-e4b-it"
        self.api.return_value = answer
        trace = {}
        self.assertEqual(softening.request_softening(**self.original, trace=trace), self.polite)
        self.assertEqual((trace["route"], trace["model"], trace["requested_model"]),
                         ("gemma", answer["model"], answer["model"]))
        self.local.assert_not_called()
        self.assertEqual([call.args[0] for call in self.api.call_args_list], ["openai/v1/chat/completions"])
        payload = self.api.call_args.kwargs["body"]
        self.assertEqual(json.loads(payload["messages"][1]["content"]), self.original)
        self.assertEqual(payload["response_format"]["type"], "json_schema")

    @override_settings(VOC_RUNPOD_TRANSPORT="openai")
    def test_direct_failure_uses_only_local_fallback(self):
        for result in (TimeoutError(), {"model": "wrong-model"}, {"model": "google/gemma-4-e4b-it", "choices": []}):
            with self.subTest(result=result):
                self.api.reset_mock()
                self.local.reset_mock()
                self.api.side_effect = [result]
                self.local_reply(self.polite)
                self.assertEqual(softening.request_softening(**self.original), self.polite)
                self.local.assert_called_once()
                self.assertEqual([call.args[0] for call in self.api.call_args_list], ["openai/v1/chat/completions"])
                self.assertEqual(self.api.call_args.kwargs["timeout"], 12)

    @override_settings(VOC_RUNPOD_TRANSPORT="openai", VOC_SOFTENING_CANARY_URL="https://canary.test/v1/chat/completions",
                       VOC_SOFTENING_CANARY_MODEL="rewrite-v1")
    def test_direct_route_rechecks_minimum_and_goes_local_on_zero(self):
        self.minimum.return_value = 0
        self.local_reply(self.polite)
        trace = {}
        with patch.object(runpod.CLIENT, "open") as canary:
            self.assertEqual(softening.request_softening(**self.original, trace=trace), self.polite)
            canary.assert_not_called()
        self.assertEqual(trace["fallbacks"][0]["reason"], "active_workers_zero")
        self.assertEqual(trace["route"], "qwen")
        self.api.assert_not_called()
        self.local.assert_called_once()

    @override_settings(VOC_SOFTENING_CANARY_URL="https://canary.test/v1/chat/completions",
                       VOC_SOFTENING_CANARY_MODEL="rewrite-v1")
    def test_failed_recheck_cannot_route_via_canary_while_lease_is_cached(self):
        self.minimum.side_effect = TimeoutError()
        self.local_reply(self.polite)
        trace = {}
        with patch.object(runpod.CLIENT, "open") as canary:
            softening.request_softening(**self.original, trace=trace)
            canary.assert_not_called()
        self.assertEqual(trace["route"], "qwen")
        self.api.assert_not_called()

    def test_warm_worker_finishes_delayed_softening_in_one_job(self):
        self.use_virtual_clock()

        def gateway(path, **kwargs):
            if path == "run":
                return {"status": "IN_QUEUE", "id": "sample"}
            self.assertEqual(path, "status/sample")
            if self.now < 52:
                return {"status": "IN_QUEUE", "id": "sample"}
            if self.now < 62:
                return {"status": "IN_PROGRESS", "id": "sample"}
            return self.completed(self.polite)

        self.api.side_effect = gateway
        trace = {}
        self.assertEqual(softening.request_softening(**self.original, trace=trace), self.polite)
        self.assertEqual((trace["route"], trace["model"], trace["requested_model"]),
                         ("gemma", None, "google/gemma-4-e4b-it"))
        self.local.assert_not_called()
        body = self.api.call_args_list[0].kwargs["body"]
        self.assertIs(body["policy"]["lowPriority"], True)
        self.assertEqual(body["policy"]["executionTimeout"], 12000)
        self.assertGreaterEqual(body["policy"]["ttl"], 72000)
        self.assertEqual(body["input"]["openai_route"], "/v1/chat/completions")
        payload = body["input"]["openai_input"]
        self.assertEqual(payload["model"], "google/gemma-4-e4b-it")
        # The served model's context includes both the input and the completion.
        self.assertNotIn("max_tokens", payload)
        self.assertEqual(json.loads(payload["messages"][1]["content"]), self.original)

    def test_cold_worker_sends_followup_without_title_directly_to_qwen(self):
        self.disable()
        message = {"body": "Please refund my order by tomorrow."}
        self.local_reply(message)
        self.assertEqual(softening.request_softening(None, message["body"]), message)
        self.api.assert_not_called()
        self.local.assert_called_once()
        req = self.local.call_args.args[0]
        self.assertEqual(req.full_url, "http://local.test/api/chat")
        payload = json.loads(req.data)
        self.assertEqual(json.loads(payload["messages"][1]["content"]), message)
        self.assertEqual(payload["format"]["required"], ["body"])
        self.assertEqual(payload["messages"][0]["content"], softening.INSTRUCTIONS)

    def test_remote_failures_send_original_messages_and_schema_to_qwen_once(self):
        failures = [
            TimeoutError(),
            self.completed({"title": self.polite["title"]}),
            self.completed({**self.polite, "body": self.polite["body"].replace("5,000", "50,000")}),
            self.completed({**self.polite, "body": self.polite["body"].replace("내일", "오늘")}),
        ]
        for response in failures:
            with self.subTest(response=response):
                self.api.reset_mock()
                self.local.reset_mock()
                self.api.side_effect = [response]
                self.local_reply(self.polite)
                self.assertEqual(softening.request_softening(**self.original), self.polite)
                self.api.assert_called_once()
                self.local.assert_called_once()
                remote = self.api.call_args.kwargs["body"]["input"]["openai_input"]
                local = json.loads(self.local.call_args.args[0].data)
                self.assertEqual(local["messages"], remote["messages"])
                self.assertEqual(json.loads(local["messages"][1]["content"]), self.original)
                self.assertEqual(local["format"], remote["response_format"]["json_schema"]["schema"])
                self.assertEqual(local["model"], ollama.MODEL)
                self.assertEqual(local["options"], {"num_ctx": 16384, "num_predict": 8192, "temperature": 0})
                self.assertEqual(self.local.call_args.kwargs["timeout"], 60)

    @override_settings(VOC_SOFTENING_CANARY_URL="https://canary.test/v1/chat/completions",
                       VOC_SOFTENING_CANARY_MODEL="rewrite-v1", VOC_SOFTENING_CANARY_API_KEY="fixture")
    def test_gemma_timeout_uses_verified_canary_and_records_route(self):
        self.api.side_effect = TimeoutError()
        reply = self.completed(self.polite)["output"][0] | {"model": "rewrite-v1"}
        payload = BytesIO(json.dumps(reply).encode())
        with patch.object(runpod.CLIENT, "open", return_value=payload) as canary:
            trace = {}
            self.assertEqual(softening.request_softening(**self.original, trace=trace), self.polite)
        self.local.assert_not_called()
        self.assertEqual(trace["route"], "canary")
        self.assertEqual(trace["model"], "rewrite-v1")
        self.assertEqual(trace["requested_model"], "rewrite-v1")
        self.assertEqual(trace["fallbacks"], [{"route": "gemma", "reason": "timeout", "field": "-"}])
        canary.assert_called_once()
        request = canary.call_args.args[0]
        self.assertEqual(request.full_url, "https://canary.test/v1/chat/completions")
        self.assertEqual(json.loads(request.data)["response_format"]["type"], "json_schema")

    @override_settings(VOC_SOFTENING_CANARY_URL="https://canary.test/v1/chat/completions",
                       VOC_SOFTENING_CANARY_MODEL="rewrite-v1")
    def test_wrong_canary_model_uses_qwen_without_claiming_canary_success(self):
        self.api.side_effect = TimeoutError()
        self.local_reply(self.polite, model="qwen3:4b-resolved")
        wrong_model = BytesIO(json.dumps({"model": "unapproved-model"}).encode())
        with patch.object(runpod.CLIENT, "open", return_value=wrong_model) as canary:
            trace = {}
            self.assertEqual(softening.request_softening(**self.original, trace=trace), self.polite)
        canary.assert_called_once()
        self.local.assert_called_once()
        self.assertEqual((trace["route"], trace["model"], trace["requested_model"]),
                         ("qwen", "qwen3:4b-resolved", ollama.MODEL))
        self.assertEqual(trace["fallbacks"][-1], {"route": "canary", "reason": "model_mismatch", "field": "-"})

    def test_qwen_response_without_model_keeps_requested_model_separate(self):
        self.disable()
        self.local_reply(self.polite)
        trace = {}
        self.assertEqual(softening.request_softening(**self.original, trace=trace), self.polite)
        self.assertEqual((trace["route"], trace["model"], trace["requested_model"]), ("qwen", None, ollama.MODEL))

    def test_worker_lost_while_queued_cancels_and_switches_to_qwen(self):
        def gateway(path, **kwargs):
            if path == "run":
                self.disable()
            if path == "cancel/sample":
                return {"id": "sample", "status": "CANCELLED"}
            return {"id": "sample", "status": "IN_QUEUE"}

        self.api.side_effect = gateway
        self.local_reply(self.polite)
        self.use_virtual_clock()
        self.assertEqual(softening.request_softening(**self.original), self.polite)
        self.assertLess(self.now, 3)
        paths = [call.args[0] for call in self.api.call_args_list]
        self.assertEqual(paths.count("run"), 1)
        self.assertEqual(paths.count("cancel/sample"), 1)
        self.local.assert_called_once()

    def test_stuck_job_is_cancelled_once_and_local_model_completes_same_attempt(self):
        self.use_virtual_clock()
        for state, timeout in (("IN_QUEUE", 60), ("IN_PROGRESS", 12)):
            with self.subTest(state=state):
                self.now = 0
                self.api.reset_mock()
                self.local.reset_mock()
                self.api.return_value = {"id": "stuck", "status": state}
                self.local_reply(self.polite)
                self.assertEqual(softening.request_softening(**self.original), self.polite)
                self.assertLessEqual(self.now, timeout)
                self.assertGreaterEqual(self.now, timeout - 1)
                paths = [call.args[0] for call in self.api.call_args_list]
                self.assertEqual(paths.count("run"), 1)
                self.assertEqual(paths.count("cancel/stuck"), 1)
                self.local.assert_called_once()

    def test_invalid_local_response_propagates_to_queue_retry(self):
        self.api.side_effect = TimeoutError()
        self.local_reply(self.polite, finish="length")
        with self.assertRaisesRegex(softening.RewriteError, "incomplete_completion"):
            softening.request_softening(**self.original)
        self.local.assert_called_once()

    def test_keeps_numbered_counts_in_their_own_field_on_the_first_runpod_call(self):
        source = {"title": "접수 9번", "body": "17번 문의하고 1,200회 확인했어요."}
        reply = {**source, "body": "17 번 문의하고 1200회 확인했습니다."}
        self.api.return_value = self.completed(reply)
        self.assertEqual(softening.request_softening(**source), reply)
        self.local.assert_not_called()
        self.api.assert_called_once()
        messages = self.api.call_args.kwargs["body"]["input"]["openai_input"]["messages"]
        self.assertIn("17번, 1,200회", messages[0]["content"])
        self.assertIn("9번", messages[0]["content"])
        self.assertEqual(json.loads(messages[1]["content"]), source)

    def test_rejection_logs_only_the_reason_field_and_event(self):
        source = {"title": "기밀 제목", "body": "비공개 고객 메모 QA-47. 오늘 17번 문의하고 17번 확인했어요."}
        for change, reason in (
            ({"body": source["body"].replace("17번 문의하고 ", "")}, "number_missing"),
            ({"body": source["body"].replace("17번", "18번")}, "number_changed"),
            ({"body": source["body"] + " 81"}, "number_added"),
            ({"body": source["body"].replace("17번", "17원")}, "count_unit_changed"),
            ({"body": source["body"].replace("QA-", "AB-")}, "reference_changed"),
            ({"body": source["body"].replace("오늘", "내일")}, "deadline_changed"),
            ({"title": "Private"}, "language_changed"),
        ):
            with self.subTest(reason=reason):
                self.api.return_value = self.completed(source | change)
                self.local_reply(source)
                with self.assertLogs(softening.LOGGER, "WARNING") as captured:
                    self.assertEqual(softening.request_softening(**source, event_id="test-event"), source)
                field = next(iter(change))
                self.assertEqual(captured.records[0].getMessage(),
                                 f"Discord softening fallback provider=runpod reason={reason} field={field} event=test-event")

    def test_invalid_provider_output_cannot_leak_content_into_diagnostics(self):
        self.api.side_effect = [ValueError("private customer text"), self.completed({"unexpected": "private output"})]
        for reason in ("unexpected_response", "response_schema"):
            self.local_reply(self.polite)
            with self.assertLogs(softening.LOGGER, "WARNING") as captured:
                softening.request_softening(**self.original)
            self.assertEqual(captured.records[0].getMessage(),
                             f"Discord softening fallback provider=runpod reason={reason} field=- event=None")
