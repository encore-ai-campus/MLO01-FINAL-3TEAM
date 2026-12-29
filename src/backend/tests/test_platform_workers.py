import asyncio
from threading import Event
from unittest.mock import AsyncMock, patch

from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from apps.chat import pdf_imports
from apps.skills import ollama, runpod
from apps.tickets.management.commands import run_platform_worker as worker
from config import asgi


class PlatformWorkers(SimpleTestCase):
    @override_settings(EMBEDDING_POLICY_QUERY_URL="http://unused", EMBEDDING_QUERY_TOKENIZER_FILE="query")
    def test_query_warmup_reuses_online_tokenizer_and_retries_load_errors(self):
        from apps.semantic.chunking import load_tokenizer, query_text

        load_tokenizer.cache_clear()
        self.addCleanup(load_tokenizer.cache_clear)
        with patch("apps.semantic.chunking.Tokenizer") as api:
            tokenizer = api.from_file.return_value
            tokenizer.encode.return_value.ids = [1]
            api.from_file.side_effect = [OSError(), tokenizer]
            with self.assertLogs(asgi.__name__, level="WARNING"):
                asgi.warm_query_tokenizer()
            self.assertEqual(load_tokenizer.cache_info().currsize, 0)
            asgi.warm_query_tokenizer()
            self.assertEqual(query_text("배송", "ticket"), "배송")
            self.assertEqual(api.from_file.call_count, 2)
            api.from_file.assert_called_with("query")
            self.assertEqual(load_tokenizer.cache_info().hits, 1)

    @override_settings(EMBEDDING_POLICY_QUERY_URL="", EMBEDDING_TICKET_QUERY_URL="")
    def test_no_embedding_no_warmup(self):
        with patch("apps.semantic.chunking.query_text") as query:
            asgi.warm_query_tokenizer()
            query.assert_not_called()

    @override_settings(VOC_SPLIT_WEB_WORKERS=True, CANARY_KUBE_API_URL="configured",
                       CANARY_KUBE_TOKEN="configured", ARGO_CD_APPLICATION="configured")
    async def test_two_web_lifespans_have_no_consumers(self):
        with (patch.object(asgi, "check_schema") as preflight,
              patch.object(asgi, "warm_query_tokenizer") as warmup,
              patch.object(asgi, "monitor_skill_worker") as skill,
              patch.object(asgi, "record_canary_promotions") as promotion,
              patch.object(runpod, "configured", return_value=True),
              patch.object(pdf_imports, "monitor") as pdf):
            for _ in range(2):
                receive = AsyncMock(side_effect=[{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])
                send = AsyncMock()
                await asgi.application({"type": "lifespan"}, receive, send)
                self.assertEqual([call.args[0]["type"] for call in send.await_args_list],
                                 ["lifespan.startup.complete", "lifespan.shutdown.complete"])
            self.assertEqual(preflight.call_count, 2)
            self.assertEqual(warmup.call_count, 2)
            for job in (skill, promotion, pdf):
                job.assert_not_called()

    @override_settings(VOC_SPLIT_WEB_WORKERS=True)
    def test_cold_web_requires_a_fresh_lease(self):
        with (patch.object(runpod, "configured", return_value=True),
              patch.object(ollama.aws_gpu, "enabled", return_value=False),
              patch.object(runpod, "readiness", runpod.Readiness()),
              patch.object(runpod, "active_worker_count", side_effect=[1, 0, TimeoutError()])):
            self.assertTrue(ollama.SkillRoute().remote)
            self.assertFalse(runpod.readiness.confirm())
            self.assertFalse(ollama.SkillRoute().remote)

    @override_settings(VOC_SPLIT_WEB_WORKERS=True, VOC_LLM_PROVIDER="aws_gpu")
    def test_aws_never_polls_runpod(self):
        with patch.object(runpod.readiness, "refresh") as refresh:
            ollama.SkillRoute()
            refresh.assert_not_called()

    @override_settings(CANARY_KUBE_API_URL="configured", CANARY_KUBE_TOKEN="configured",
                       ARGO_CD_APPLICATION="configured")
    async def test_manager_runs_each_monitor_once_and_stops_both(self):
        stop = Event()
        entered, exited = [], []

        async def monitor(name):
            entered.append(name)
            if len(entered) == 2:
                stop.set()
            try:
                await asyncio.Event().wait()
            finally:
                exited.append(name)

        with (patch.object(worker, "READY"), patch.object(runpod, "configured", return_value=True),
              patch.object(worker, "monitor_skill_worker", lambda: monitor("skills")),
              patch.object(worker, "record_canary_promotions", lambda: monitor("canary"))):
            await asyncio.wait_for(worker.manage(stop), 2)
        self.assertCountEqual(entered, ["skills", "canary"])
        self.assertCountEqual(exited, entered)

    @override_settings(CANARY_KUBE_API_URL="")
    async def test_unconfigured_manager_does_not_start_external_work(self):
        stop = Event()
        stop.set()
        with (patch.object(worker, "READY"), patch.object(runpod, "configured", return_value=False),
              patch.object(worker, "monitor_skill_worker") as skill,
              patch.object(worker, "record_canary_promotions") as promotion):
            await worker.manage(stop)
            skill.assert_not_called()
            promotion.assert_not_called()

    def test_pdf_drains_inflight_import_before_exit(self):
        stop = Event()

        def finish_job(cancel):
            self.assertIsNone(cancel)
            stop.set()
            return True

        with (patch.object(pdf_imports, "connection") as db, patch.object(pdf_imports, "_cleanup"),
              patch.object(worker, "check_pdf"), patch.object(worker, "READY"),
              patch.object(pdf_imports, "run_one", side_effect=finish_job) as job):
            worker.consume_pdf(stop)
            job.assert_called_once_with(None)
            db.close.assert_called_once()

    def test_pdf_refuses_missing_runtime(self):
        with (patch.dict(worker.os.environ, {"VOC_POLICY_PDF_RUNTIME": ""}),
              patch.object(worker, "READY") as ready,
              self.assertRaises(CommandError)):
            worker.consume_pdf(Event())
        ready.touch.assert_not_called()
