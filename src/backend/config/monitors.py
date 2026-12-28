"""Shared by the dedicated manager and legacy single-process installations."""
import asyncio
import logging

from apps.skills import runpod
from config.http import DeskError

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


async def monitor_skill_worker():
    while True:
        await asyncio.to_thread(runpod.readiness.refresh)
        await asyncio.sleep(runpod.CONFIG_INTERVAL)
