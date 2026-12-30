"""Optional, process-local Discord notifications for MCP connectivity changes."""
import asyncio
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import time


HOOK = re.compile(r"https://discord\.com/api/(?:v[0-9]+/)?webhooks/[0-9]{15,22}/[A-Za-z0-9_.-]{20,200}")


class Alerts:
    def __init__(self, path):
        self.path = path
        self.pending = asyncio.Queue(maxsize=256)
        self.started = {}
        self.subscribed = set()

    def transition(self, source, kind, down, reason=""):
        subscription = kind == "subscription"
        key = (source.company, source.connection, source.stream if subscription else None)
        now = time.monotonic()
        if down:
            if key in self.started:
                return
            self.started[key] = now
            title = "🟠 MCP 구독 중단 · 폴링 전환" if subscription else "🔴 MCP 연결 실패 · 재시도 중"
            detail = f"원인 분류 {reason}"
        else:
            start = self.started.pop(key, None)
            if start is None:
                return
            title = "🟢 MCP 구독 재등록" if subscription else "🟢 MCP 연결 복구 · 조회 성공"
            detail = f"감지 후 {int(now - start)}초"
        target = f"{source.company} / {source.connection}"
        if subscription:
            target += f" / {source.stream}"
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        message = f"{title}\n{source.provider or source.connection_type} · {target}\n{detail} · {stamp}"
        try:
            self.pending.put_nowait(message)
        except asyncio.QueueFull:
            print("MCP alert queue full; notification dropped", flush=True)

    def forget(self, source, *, connection=False):
        self.subscribed.discard(source.scope)
        self.started.pop((source.company, source.connection, None if connection else source.stream), None)

    def subscription(self, source, accepted, error=None):
        if accepted:
            self.subscribed.add(source.scope)
            self.transition(source, "subscription", False)
        elif error or source.scope in self.subscribed:
            self.transition(source, "subscription", True, error or "subscription_unavailable")

    async def post(self, session, message):
        url = (await asyncio.to_thread(Path(self.path).read_text, encoding="utf-8")).strip()
        if not HOOK.fullmatch(url):
            raise ValueError("Invalid Discord webhook file")
        payload = {"content": message, "allowed_mentions": {"parse": []}}
        async with session.post(url, json=payload, allow_redirects=False) as response:
            if 200 <= response.status < 300:
                return 0
            if response.status == 429:
                return max(1, float(response.headers.get("Retry-After", "5")))
            if 400 <= response.status < 500:
                print(f"MCP alert rejected: HTTP {response.status}", flush=True)
                return 0
            raise ConnectionError

    async def deliver(self, session):
        while True:
            message = await self.pending.get()
            delay = 1
            while True:
                try:
                    retry = await self.post(session, message)
                    if not retry:
                        break
                except Exception as error:
                    # Never log the exception message, request URL or response body.
                    print(f"MCP alert unavailable: {type(error).__name__}", flush=True)
                    retry = delay
                    delay = min(delay * 2, 60)
                await asyncio.sleep(retry)
            self.pending.task_done()

    async def run(self):
        try:
            import aiohttp
        except ImportError:
            print("MCP alerts disabled: aiohttp missing", flush=True)
            return
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
            await self.deliver(session)


def configured_alerts():
    path = os.getenv("MCP_DISCORD_ALERT_WEBHOOK_FILE")
    return Alerts(path) if path else None
