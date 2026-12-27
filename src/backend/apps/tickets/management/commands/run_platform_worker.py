"""Foreground entry points for independent single-replica deployments."""
import asyncio
import os
from pathlib import Path
import signal
from threading import Event

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.chat import pdf_imports
from apps.skills import runpod
from config.schema_preflight import SchemaError, check_schema
from config.monitors import monitor_skill_worker, record_canary_promotions

READY = Path("/tmp/platform-worker-ready")


def check_pdf():
    root = Path(os.environ.get("VOC_POLICY_PDF_RUNTIME", ""))
    if not (root.is_absolute() and os.access(root / "env/bin/python", os.X_OK)
            and (root / "models").is_dir() and any((root / "models").iterdir())):
        raise CommandError("PDF runtime or models missing")
    try:
        check_schema()
    except SchemaError as exc:
        raise CommandError(str(exc)) from None


def consume_pdf(stop):
    # Drain a claimed document on SIGTERM. Do not abandon its 90-second lease.
    check_pdf()
    READY.touch()
    pdf_imports.consume(stop, drain=True)


async def manage(stop):
    jobs = []
    if settings.CANARY_KUBE_API_URL and settings.CANARY_KUBE_TOKEN and settings.ARGO_CD_APPLICATION:
        jobs.append(asyncio.create_task(record_canary_promotions()))
    if runpod.configured():
        jobs.append(asyncio.create_task(monitor_skill_worker()))
    try:
        READY.touch()
        while not stop.is_set():
            for job in jobs:
                if job.done():
                    job.result()
                    raise CommandError("Background monitor stopped unexpectedly")
            await asyncio.sleep(0.5)
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)


class Command(BaseCommand):
    help = "Run the PDF import queue or the Canary and RunPod monitors."

    def add_arguments(self, parser):
        parser.add_argument("role", choices=("pdf", "management"))

    def handle(self, *args, **options):
        READY.unlink(missing_ok=True)
        stop = Event()
        previous = {sig: signal.signal(sig, lambda *_: stop.set())
                    for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            if options["role"] == "pdf":
                consume_pdf(stop)
            else:
                asyncio.run(manage(stop))
        finally:
            READY.unlink(missing_ok=True)
            for sig, handler in previous.items():
                signal.signal(sig, handler)
