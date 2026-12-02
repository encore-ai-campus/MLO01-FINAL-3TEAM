import asyncio
from contextlib import suppress
import logging
import os

from django.conf import settings
from django.core.asgi import get_asgi_application

from config.http import DeskError

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django_application = get_asgi_application()
logger = logging.getLogger(__name__)


async def record_canary_promotions():
    from apps.preferences.canary import Deployment

    while True:
        try:
            if await asyncio.to_thread(Deployment.record_promotion):
                logger.info("승격된 모델을 Stable 설정에 기록했습니다.")
        except DeskError as error:
            if error.status != 409:
                logger.warning("Stable 승격 기록을 다시 시도합니다. code=%s", error.code)
        await asyncio.sleep(5)


async def application(scope, receive, send):
    if scope["type"] != "lifespan":
        return await django_application(scope, receive, send)
    await receive()
    watcher = None
    if settings.CANARY_KUBE_API_URL and settings.CANARY_KUBE_TOKEN and settings.ARGO_CD_APPLICATION:
        watcher = asyncio.create_task(record_canary_promotions())
    try:
        await send({"type": "lifespan.startup.complete"})
        await receive()
    finally:
        if watcher is not None:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher
    await send({"type": "lifespan.shutdown.complete"})
