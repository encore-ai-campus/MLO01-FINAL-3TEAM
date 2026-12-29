import asyncio
from contextlib import suppress
import os

from django.conf import settings
from django.core.asgi import get_asgi_application

from django.template.loader import get_template
from django.urls import resolve

from apps.skills import runpod
from config.timing import timed_http
from config.schema_preflight import SchemaError, check_schema
from config.monitors import monitor_skill_worker, record_canary_promotions

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django_application = get_asgi_application()


def warm_login():
    resolve("/login/")
    get_template("accounts/login.html")


def warm_policy_tokenizer():
    from apps.semantic import Unavailable, client
    from apps.semantic.chunking import query_text

    if client.enabled("policy"):
        try:
            query_text("규정", "policy")
        except Unavailable:
            # Preserve keyword-only fallback if the tokenizer cannot be loaded.
            import logging
            logging.getLogger(__name__).warning("Policy tokenizer warmup unavailable")


async def application(scope, receive, send):
    if scope["type"] == "http":
        return await timed_http(django_application, scope, receive, send)
    if scope["type"] != "lifespan":
        return await django_application(scope, receive, send)
    from apps.chat import pdf_imports

    await receive()
    await asyncio.to_thread(warm_login)
    await asyncio.to_thread(warm_policy_tokenizer)
    if settings.VOC_SPLIT_WEB_WORKERS:
        try:
            await asyncio.to_thread(check_schema)
        except Exception as exc:
            # Uvicorn "auto" may treat an unhandled lifespan error as unsupported.
            message = str(exc) if isinstance(exc, SchemaError) else "DB schema preflight failed"
            await send({"type": "lifespan.startup.failed", "message": message})
            return
        await send({"type": "lifespan.startup.complete"})
        await receive()
        await send({"type": "lifespan.shutdown.complete"})
        return
    watchers = [asyncio.create_task(pdf_imports.monitor())]
    if settings.CANARY_KUBE_API_URL and settings.CANARY_KUBE_TOKEN and settings.ARGO_CD_APPLICATION:
        watchers.append(asyncio.create_task(record_canary_promotions()))
    if runpod.configured():
        watchers.append(asyncio.create_task(monitor_skill_worker()))
    try:
        await send({"type": "lifespan.startup.complete"})
        await receive()
    finally:
        for watcher in watchers:
            watcher.cancel()
        for watcher in watchers:
            with suppress(asyncio.CancelledError):
                await watcher
    await send({"type": "lifespan.shutdown.complete"})
