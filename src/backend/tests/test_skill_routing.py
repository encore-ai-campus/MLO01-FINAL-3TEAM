import asyncio
import json
from contextvars import copy_context
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from threading import Event, Thread
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from django.test import SimpleTestCase, override_settings

from apps.rag.counselor import service
from apps.skills import ollama, runpod
from apps.skills.handover.scripts import summarize as handover
from apps.skills.policy.scripts import answer as policy
from config import asgi


def chat(content, finish="stop"):
    return {"choices": [{"finish_reason": finish, "message": {"content": content}}]}


class RunpodWireTests(SimpleTestCase):
    @override_settings(VOC_RUNPOD_ENDPOINT_ID="fixture", VOC_RUNPOD_API_KEY="test-key",
                       VOC_RUNPOD_READ_API_KEY="read-only")
    def test_only_use_the_minimum_of_the_requested_endpoint(self):
        def read(rows, **extra):
            body = {"data": {"myself": {"endpoints": rows}}, **extra}
            with patch.object(runpod.CLIENT, "open", return_value=BytesIO(json.dumps(body).encode())) as http:
                value = runpod.active_worker_count()
                req = http.call_args.args[0]
                self.assertEqual(req.get_header("Authorization"), "Bearer read-only")
                self.assertEqual(req.full_url, "https://api.runpod.io/graphql")
                self.assertIn("workersMin", json.loads(req.data)["query"])
                return value

        item = {"id": "fixture", "workersMin": 1}
        for count in (0, 1, 3):
            self.assertEqual(read([{"id": "other", "workersMin": 7}, dict(item, workersMin=count)]), count)
        for rows in (None, {}, [], [item, item], [{"id": "wrong", "workersMin": 1}],
                     [{"id": "fixture"}], *([dict(item, workersMin=x)] for x in [True, None, -1, "1", 0.5])):
            with self.subTest(rows=rows), self.assertRaises(runpod.InvalidResponse):
                read(rows)
        with self.assertRaises(runpod.InvalidResponse):
            read([item], errors=[{"message": "partial result"}])
        with self.settings(VOC_RUNPOD_READ_API_KEY=""), self.assertRaises(runpod.InvalidResponse):
            read([item])

    @override_settings(VOC_RUNPOD_ENDPOINT_ID="fixture", VOC_RUNPOD_API_KEY="fixture-key",
                       VOC_RUNPOD_READ_API_KEY="read-only", VOC_RUNPOD_TRANSPORT="queue",
                       VOC_RUNPOD_MODEL="google/gemma-4-e4b-it")
    def test_full_http_roundtrip_with_an_isolated_queue_and_vllm_worker(self):
        received = []
        reads = []
        results = {}

        class Gateway(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, data):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def do_GET(self):
                job_id = self.path.rsplit("/", 1)[1]
                self.reply({"id": job_id, "status": "COMPLETED", "output": [results[job_id]]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/graphql":
                    reads.append(self.headers["Authorization"])
                    self.reply({"data": {"myself": {"endpoints": [{"id": "fixture", "workersMin": 1}]}}})
                    return
                received.append((self.path, self.headers["Authorization"], body))
                job_id = f"test-{len(received)}"
                results[job_id] = chat('{"evidence":[1]}')
                self.reply({"id": job_id, "status": "IN_QUEUE"})

        with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
            worker = Thread(target=server.serve_forever)
            worker.start()
            local_http = build_opener(ProxyHandler({}))

            def loopback(req, *, timeout):
                if req.full_url == "https://api.runpod.io/graphql":
                    self.assertEqual(req.get_method(), "POST")
                else:
                    self.assertTrue(req.full_url.startswith("https://api.runpod.ai/v2/fixture/"))
                    self.assertEqual(req.get_header("Authorization"), "Bearer fixture-key")
                target = f"http://127.0.0.1:{server.server_port}{req.selector}"
                return local_http.open(Request(target, data=req.data, headers=dict(req.header_items())),
                                       timeout=timeout)

            try:
                with patch.object(runpod.CLIENT, "open", side_effect=loopback), patch.object(
                    runpod, "readiness", runpod.Readiness()
                ), patch.object(ollama.CLIENT, "open") as local:
                    runpod.readiness.refresh()
                    answer = policy.answer("시험 기한은?", "기한은 7일이다.", ["제1조"])
                    self.assertEqual(answer["quotes"], [{"text": "기한은 7일이다.", "location": "제1조"}])
                    local.assert_not_called()
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual(reads, ["Bearer read-only"] * 2)
        self.assertEqual(len(received), 1)
        for path, auth, body in received:
            self.assertEqual((path, auth), ("/v2/fixture/run", "Bearer fixture-key"))
            self.assertIs(body["policy"]["lowPriority"], True)
        self.assertEqual(received[-1][2]["input"]["openai_input"]["model"], "google/gemma-4-e4b-it")


@override_settings(VOC_RUNPOD_ENDPOINT_ID="fixture", VOC_RUNPOD_API_KEY="test-key",
                   VOC_RUNPOD_MODEL="google/gemma-4-e4b-it", VOC_RUNPOD_TRANSPORT="queue")
class SkillRoutingTests(SimpleTestCase):
    def setUp(self):
        self.state = runpod.Readiness()
        self.enterContext(patch.object(runpod, "readiness", self.state))
        self.api = self.enterContext(patch.object(runpod, "request"))
        self.local = self.enterContext(patch.object(ollama.CLIENT, "open"))
        self.minimum = self.enterContext(patch.object(runpod, "active_worker_count", return_value=1))
        self.schema = {"type": "object", "required": ["evidence"], "properties": {
            "evidence": {"type": "array", "items": {"type": "integer"}}}}

    def warm(self):
        self.state.refresh()
        self.assertTrue(self.state.available())
        self.api.reset_mock(side_effect=True)

    def local_answer(self, data):
        self.local.side_effect = lambda *args, **kwargs: BytesIO(json.dumps({
            "done_reason": "stop", "message": {"content": json.dumps(data)},
        }).encode())

    def invoke(self):
        return ollama.run_skill(policy.SKILL, {"질문": "배송비는?"}, self.schema)

    def test_zero_minimum_goes_local_even_with_a_running_flex_worker(self):
        self.minimum.return_value = 0
        self.api.return_value = {"workers": {"ready": 1, "running": 1}}
        self.state.refresh()
        self.local_answer({"evidence": [1]})
        self.assertEqual(self.invoke(), {"evidence": [1]})
        self.api.assert_not_called()
        self.assertEqual(json.loads(self.local.call_args.args[0].data)["model"], ollama.MODEL)

    def test_inflight_config_lookup_cannot_block_a_counselor_when_inactive(self):
        entered, resume = Event(), Event()

        def read():
            entered.set()
            resume.wait(4)
            return 0

        self.minimum.side_effect = read
        monitor = Thread(target=self.state.refresh)
        monitor.start()
        try:
            self.assertTrue(entered.wait(1))
            self.local_answer({"evidence": []})
            self.invoke()
            self.assertTrue(monitor.is_alive())
            self.local.assert_called_once()
        finally:
            resume.set()
            monitor.join()

    def test_warm_gemma_handles_real_skill1_and_selected_policy_entry_points(self):
        self.warm()
        line = "환불 가능 여부를 문의했다."
        data = [{"summary": line, "topic": "", "sources": [1]}, {"evidence": [1]}]
        self.api.side_effect = [{"id": "job", "status": "COMPLETED", "output": [chat(json.dumps(item))]}
                                for item in data]
        audit = {}
        result = handover.summarize([{"role": "customer", "body": "지난주 결제했는데 환불이 가능한지 궁금합니다.",
                                      "source_id": "source"}], "discord", audit=audit)
        self.assertEqual(result["text"], line)
        self.assertEqual(audit["result_model"]["model"], "google/gemma-4-e4b-it")
        self.assertEqual(audit["result_model"]["provider"], "Runpod")
        result = policy.answer("환불 기한은?", "신청 기한은 7일이다.", ["제1조"])
        self.assertEqual(result["quotes"], [{"text": "신청 기한은 7일이다.", "location": "제1조"}])
        for call in self.api.call_args_list:
            body = call.kwargs["body"]
            self.assertTrue(body["policy"]["lowPriority"])
            self.assertEqual(body["input"]["openai_route"], "/v1/chat/completions")
            payload = body["input"]["openai_input"]
            self.assertEqual(payload["model"], "google/gemma-4-e4b-it")
            self.assertEqual([m["role"] for m in payload["messages"]], ["system", "user"])
            self.assertEqual(payload["response_format"]["type"], "json_schema")
        self.local.assert_not_called()

    @override_settings(VOC_RUNPOD_TRANSPORT="openai")
    def test_live_zero_one_zero_switch_with_a_final_check_before_submission(self):
        self.local_answer({"evidence": []})
        self.minimum.return_value = 0
        self.state.refresh()
        self.assertEqual(self.invoke(), {"evidence": []})
        self.minimum.return_value = 1
        self.state.refresh()
        self.api.return_value = chat('{"evidence":[1]}') | {"model": "google/gemma-4-e4b-it"}
        self.assertEqual(self.invoke(), {"evidence": [1]})
        self.minimum.return_value = 0  # The monitor still has a positive lease.
        self.assertEqual(self.invoke(), {"evidence": []})
        self.assertFalse(self.state.available())
        self.assertEqual(self.local.call_count, 2)
        self.api.assert_called_once()
        self.assertEqual(self.api.call_args.args, ("openai/v1/chat/completions",))

    @override_settings(VOC_RUNPOD_TRANSPORT="openai")
    def test_transient_failure_retries_only_the_config_read_and_never_renews_stale_permission(self):
        self.warm()
        expires = self.state.expires
        self.minimum.side_effect = [TimeoutError(), HTTPError("", 503, "", {}, None), 1]
        self.state.refresh()
        self.assertTrue(self.state.available())
        self.assertEqual(self.state.expires, expires)
        self.api.return_value = chat('{"evidence":[1]}') | {"model": "google/gemma-4-e4b-it"}
        self.assertEqual(self.invoke(), {"evidence": [1]})
        self.api.assert_called_once()
        self.local_answer({"evidence": []})
        self.minimum.side_effect = [TimeoutError(), TimeoutError()]
        self.assertEqual(self.invoke(), {"evidence": []})
        self.api.assert_called_once()
        with patch.object(runpod, "monotonic", return_value=self.state.expires + 1):
            self.assertFalse(self.state.available())

    def test_permission_denied_or_invalid_config_immediately_closes_both_transports(self):
        self.local_answer({"evidence": []})
        for transport in ("queue", "openai"):
            for error in (HTTPError("", 403, "secret", {}, None), ValueError("secret")):
                with self.subTest(transport=transport, error=type(error)), self.settings(VOC_RUNPOD_TRANSPORT=transport):
                    self.minimum.side_effect = [1, error]
                    self.warm()
                    with self.assertLogs(runpod.logger, "WARNING") as captured:
                        self.assertEqual(self.invoke(), {"evidence": []})
                    self.assertNotIn("secret", str(captured.output))
                    self.api.assert_not_called()
                    self.assertFalse(self.state.available())

    def test_inflight_positive_cannot_undo_explicit_zero(self):
        self.warm()
        entered, resume = Event(), Event()

        def delayed_read():
            entered.set()
            resume.wait(3)
            return 1

        self.minimum.side_effect = delayed_read
        monitor = Thread(target=self.state.refresh)
        monitor.start()
        try:
            self.assertTrue(entered.wait(1))
            self.minimum.side_effect = None
            self.minimum.return_value = 0
            self.state.refresh()
        finally:
            resume.set()
            monitor.join()
        self.assertFalse(self.state.available())

    def test_transport_and_invalid_structured_responses_fall_back_for_same_input(self):
        bad = [TimeoutError(), HTTPError("https://example.invalid", 502, "gateway", {}, None),
               {"id": "j", "status": "FAILED"}, {"id": "j", "status": "CANCELLED"},
               {"id": "j", "status": "COMPLETED", "output": [{"error": "upstream"}]}]
        for response in (chat("{}"), chat("not-json"), chat('{"evidence": ["string"]}'), chat("{}", "length")):
            bad.append({"id": "j", "status": "COMPLETED", "output": [response]})
        self.local_answer({"evidence": [1]})
        for failure in bad:
            with self.subTest(failure=failure):
                self.warm()
                self.api.side_effect = [failure]
                with ollama.skill_request():
                    self.assertEqual(self.invoke(), {"evidence": [1]})
                    local = json.loads(self.local.call_args.args[0].data)
                    remote = self.api.call_args.kwargs["body"]["input"]["openai_input"]
                    self.assertEqual(local["messages"], remote["messages"])
                    calls = self.api.call_count
                    self.invoke()
                    self.assertEqual(self.api.call_count, calls)
                self.assertTrue(self.state.available())  # Other tickets still get Gemma.

    def test_queued_job_is_cancelled_on_short_admission_deadline(self):
        clock = [0.0]
        calls = []

        def queued(path, **kwargs):
            calls.append(path)
            if path == "run":
                self.assertTrue(kwargs["body"]["policy"]["lowPriority"])
            return {"status": "IN_QUEUE", "id": "queued-1"}

        self.api.side_effect = queued
        with patch.object(runpod, "monotonic", side_effect=lambda: clock[0]), patch.object(
            runpod, "sleep", side_effect=lambda interval: clock.__setitem__(0, clock[0] + interval)
        ):
            with self.assertRaises(TimeoutError):
                runpod.job("/v1/chat/completions", {})
        self.assertLessEqual(clock[0], runpod.ADMISSION_TIMEOUT)
        self.assertIn("status/queued-1", calls)
        self.assertEqual(calls[-1], "cancel/queued-1")
        self.assertEqual(calls.count("run"), 1)

    def test_remote_job_polling_accepts_in_progress_then_completed(self):
        self.warm()
        self.api.side_effect = [{"status": "IN_QUEUE", "id": "j"}, {"status": "IN_PROGRESS", "id": "j"},
                                {"status": "COMPLETED", "id": "j", "output": [chat('{"evidence":[]}')]}]
        with patch.object(runpod, "sleep"):
            self.assertEqual(runpod.generate([], self.schema), {"evidence": []})
        self.assertEqual([c.args[0] for c in self.api.call_args_list], ["run", "status/j", "status/j"])

    def test_in_progress_without_completion_has_a_deadline_and_cancels_once(self):
        clock = [0.0]
        self.api.return_value = {"id": "running", "status": "IN_PROGRESS"}
        with patch.object(runpod, "monotonic", side_effect=lambda: clock[0]), patch.object(
            runpod, "sleep", side_effect=lambda interval: clock.__setitem__(0, clock[0] + interval)
        ):
            with self.assertRaises(TimeoutError):
                runpod.job("/v1/chat/completions", {})
        self.assertLessEqual(clock[0], runpod.INFERENCE_TIMEOUT)
        self.assertEqual(self.api.call_args.args[0], "cancel/running")

    async def test_asgi_starts_monitor_only_for_configured_endpoint_and_stops_it(self):
        for key in ("", "test-key"):
            entered = asyncio.Event()
            stopped = asyncio.Event()

            async def monitor():
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()

            async def send(event):
                if event["type"] == "lifespan.startup.complete" and key:
                    await asyncio.wait_for(entered.wait(), 1)

            with (self.settings(VOC_RUNPOD_API_KEY=key), patch.object(asgi, "monitor_skill_worker", monitor),
                  patch("apps.chat.pdf_imports.monitor") as pdf_monitor):
                receive = AsyncMock(side_effect=[{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])
                await asgi.application({"type": "lifespan"}, receive, send)
            pdf_monitor.assert_called_once_with()
            self.assertEqual(entered.is_set(), bool(key))
            self.assertEqual(stopped.is_set(), bool(key))

    def test_streaming_policy_keeps_local_choice_across_frames_and_other_questions(self):
        self.warm()
        self.local_answer({"evidence": []})
        self.api.side_effect = TimeoutError()
        routes = []

        def plan(question):
            routes.append(ollama.current_route.get())
            self.invoke()
            return {question: "policy"}

        def compose(*args, **kwargs):
            routes.append(ollama.current_route.get())
            self.invoke()
            return {"answer": "답변", "quotes": [], "items": []}

        self.enterContext(patch.object(service, "plan_question", side_effect=plan))
        self.enterContext(patch.object(service, "read_snapshot"))
        self.enterContext(patch.object(service, "counselor", return_value={"company_id": "a"}))
        self.enterContext(patch.object(service, "policy_hits", return_value=[]))
        self.enterContext(patch.object(service.repository, "answer_candidates", return_value=([], [], "keyword")))
        self.enterContext(patch.object(service, "safe_answer", side_effect=compose))
        events = service.answer_events(None, "a", "질문")
        self.assertEqual(next(events)["stage"], "plan")
        self.assertEqual(copy_context().run(next, events)["stage"], "search")
        self.warm()  # Another question can use Gemma again.
        self.assertEqual(copy_context().run(next, events)["stage"], "compose")
        copy_context().run(next, events)
        self.assertIs(routes[0], routes[1])
        self.assertIsNone(ollama.current_route.get())
        self.api.assert_not_called()
        with ollama.skill_request():
            self.assertTrue(ollama.current_route.get().remote)
