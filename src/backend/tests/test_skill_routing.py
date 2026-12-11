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

from apps.chat import views
from apps.skills import ollama, runpod
from apps.skills.handover.scripts import summarize as handover
from apps.skills.policy.scripts import answer as policy
from config import asgi


def chat(content, finish="stop"):
    return {"choices": [{"finish_reason": finish, "message": {"content": content}}]}


class RunpodWireTests(SimpleTestCase):
    @override_settings(VOC_RUNPOD_ENDPOINT_ID="fixture", VOC_RUNPOD_API_KEY="fixture-key",
                       VOC_RUNPOD_MODEL="google/gemma-4-e4b-it")
    def test_full_http_roundtrip_with_an_isolated_queue_and_vllm_worker(self):
        received = []
        results = {}

        class Gateway(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, data):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def do_GET(self):
                if self.path.endswith("/health"):
                    self.reply({"workers": {"running": 1}})
                else:
                    job_id = self.path.rsplit("/", 1)[1]
                    self.reply({"id": job_id, "status": "COMPLETED", "output": [results[job_id]]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, self.headers["Authorization"], body))
                job_id = f"test-{len(received)}"
                if body["input"]["openai_route"] == "/v1/models":
                    results[job_id] = {"data": [{"id": "google/gemma-4-e4b-it"}]}
                else:
                    results[job_id] = chat('{"evidence":[1]}')
                self.reply({"id": job_id, "status": "IN_QUEUE"})

        with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
            worker = Thread(target=server.serve_forever)
            worker.start()
            local_http = build_opener(ProxyHandler({}))

            def loopback(req, *, timeout):
                self.assertTrue(req.full_url.startswith("https://api.runpod.ai/v2/fixture/"))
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
        self.assertEqual(len(received), 2)
        for path, auth, body in received:
            self.assertEqual((path, auth), ("/v2/fixture/run", "Bearer fixture-key"))
            self.assertIs(body["policy"]["lowPriority"], True)
        self.assertEqual(received[-1][2]["input"]["openai_input"]["model"], "google/gemma-4-e4b-it")


@override_settings(VOC_RUNPOD_ENDPOINT_ID="fixture", VOC_RUNPOD_API_KEY="test-key",
                   VOC_RUNPOD_MODEL="google/gemma-4-e4b-it")
class SkillRoutingTests(SimpleTestCase):
    def setUp(self):
        self.state = runpod.Readiness()
        self.enterContext(patch.object(runpod, "readiness", self.state))
        self.api = self.enterContext(patch.object(runpod, "request"))
        self.local = self.enterContext(patch.object(ollama.CLIENT, "open"))
        self.models = {"data": [{"id": "google/gemma-4-e4b-it"}]}
        self.schema = {"type": "object", "required": ["evidence"], "properties": {
            "evidence": {"type": "array", "items": {"type": "integer"}}}}

    def warm(self):
        self.api.side_effect = [
            {"workers": {"running": 1, "ready": 0}},
            {"id": "probe", "status": "COMPLETED", "output": [self.models]},
        ]
        self.state.refresh()
        probe = self.api.call_args.kwargs["body"]
        self.assertTrue(probe["policy"]["lowPriority"])
        self.assertEqual(probe["input"], {"openai_route": "/v1/models"})
        self.assertTrue(self.state.available())
        self.api.reset_mock(side_effect=True)

    def local_answer(self, data):
        self.local.side_effect = lambda *args, **kwargs: BytesIO(json.dumps({
            "done_reason": "stop", "message": {"content": json.dumps(data)},
        }).encode())

    def invoke(self):
        return ollama.run_skill(policy.SKILL, {"질문": "배송비는?"}, self.schema)

    def test_scaled_down_worker_with_flashboot_cache_goes_local_without_network_wait(self):
        self.api.return_value = {"workers": {"ready": 1, "running": 0}}
        self.state.refresh()
        self.assertEqual(self.api.call_count, 1)
        self.api.reset_mock()
        self.local_answer({"evidence": [1]})
        self.assertEqual(self.invoke(), {"evidence": [1]})
        self.api.assert_not_called()
        self.assertEqual(json.loads(self.local.call_args.args[0].data)["model"], ollama.MODEL)

    def test_inflight_health_lookup_cannot_block_a_counselor(self):
        entered, resume = Event(), Event()

        def health(*args, **kwargs):
            entered.set()
            resume.wait(4)
            return {"workers": {"running": 0}}

        self.api.side_effect = health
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

    def test_min_changes_need_no_web_restart_or_keepalive_model_jobs(self):
        self.warm()
        self.api.side_effect = [{"workers": {"running": 1}}, {"workers": {"running": 0, "ready": 1}}]
        self.state.refresh()
        self.assertTrue(self.state.available())
        self.state.refresh()
        self.assertFalse(self.state.available())
        self.assertEqual([c.args for c in self.api.call_args_list], [("health",), ("health",)])
        self.warm()

    def test_cold_start_or_wrong_model_cannot_pass_the_model_probe(self):
        for answer in ({"id": "j", "status": "FAILED"}, {"id": "j", "status": "COMPLETED",
                                                         "output": [{"data": [{"id": "another-model"}]}]}):
            with self.subTest(answer=answer):
                state = runpod.Readiness()
                self.api.side_effect = [{"workers": {"running": 1, "ready": 1}}, answer]
                state.refresh()
                self.assertFalse(state.available())

    def test_background_probe_survives_delayed_worker_admission(self):
        clock = [100.0]

        def gateway(path, **kwargs):
            if path == "health":
                return {"workers": {"running": 1}}
            if path == "run":
                policy = kwargs["body"]["policy"]
                self.assertTrue(policy["lowPriority"])
                self.assertGreaterEqual(policy["ttl"], (runpod.MODEL_PROBE_TIMEOUT + runpod.INFERENCE_TIMEOUT) * 1000)
            else:
                self.assertEqual(path, "status/probe")
            if clock[0] < 124:
                self.assertFalse(self.state.available())
                return {"status": "IN_QUEUE", "id": "probe"}
            return {"status": "COMPLETED", "id": "probe", "output": [self.models]}

        self.api.side_effect = gateway
        with patch.object(runpod, "monotonic", side_effect=lambda: clock[0]), patch.object(
            runpod, "sleep", side_effect=lambda interval: clock.__setitem__(0, clock[0] + interval)
        ):
            self.state.refresh()
            self.assertTrue(self.state.available())

    def test_missing_probe_updates_expire_and_concurrent_failure_wins(self):
        self.warm()
        with patch.object(runpod, "monotonic", return_value=self.state.expires + 1):
            self.assertFalse(self.state.available())

        def active(*args, **kwargs):
            self.state.invalidate()
            return {"workers": {"running": 1}}

        self.api.side_effect = active
        self.state.refresh()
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
                self.state.retry_at = 0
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
                self.assertFalse(self.state.available())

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

            with self.settings(VOC_RUNPOD_API_KEY=key), patch.object(asgi, "monitor_skill_worker", monitor):
                receive = AsyncMock(side_effect=[{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])
                await asgi.application({"type": "lifespan"}, receive, send)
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

        self.enterContext(patch.object(views, "plan_question", side_effect=plan))
        self.enterContext(patch.object(views, "read_snapshot"))
        self.enterContext(patch.object(views, "counselor", return_value={"company_id": "a"}))
        self.enterContext(patch.object(views, "policy_hits", return_value=[]))
        self.enterContext(patch.object(views.repository, "answer_candidates", return_value=([], [], "keyword")))
        self.enterContext(patch.object(views, "safe_answer", side_effect=compose))
        events = views.answer_events(None, "a", "질문")
        self.assertEqual(next(events)["stage"], "plan")
        self.assertEqual(copy_context().run(next, events)["stage"], "search")
        self.state.retry_at = 0
        self.warm()  # Another question can use Gemma again.
        self.assertEqual(copy_context().run(next, events)["stage"], "compose")
        copy_context().run(next, events)
        self.assertIs(routes[0], routes[1])
        self.assertIsNone(ollama.current_route.get())
        self.api.assert_not_called()
        with ollama.skill_request():
            self.assertTrue(ollama.current_route.get().remote)
