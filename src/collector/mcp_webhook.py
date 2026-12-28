"""Optional Notion signal receiver. Never accept tool arguments or credentials from a request."""
from collections import OrderedDict
from contextlib import AsyncExitStack, asynccontextmanager
import hashlib
import hmac
import json
import os
import time
from pathlib import Path


class NotionHook:
    def __init__(self, key, workspace, subscription, wake):
        if not all(isinstance(v, str) and v.strip() for v in (key, workspace, subscription)):
            raise ValueError("Missing Notion webhook configuration")
        self.key = key.encode()
        self.workspace = workspace
        self.subscription = subscription
        self.wake = wake
        self.seen = OrderedDict()

    def accept(self, raw, signature):
        expected = "sha256=" + hmac.new(self.key, raw, hashlib.sha256).hexdigest()
        if not signature.isascii() or not hmac.compare_digest(expected, signature):
            return False
        try:
            event = json.loads(raw)
        except (ValueError, RecursionError):
            return False
        if (not isinstance(event, dict) or event.get("workspace_id") != self.workspace
                or event.get("subscription_id") != self.subscription
                or not isinstance(event.get("id"), str) or not event["id"]):
            return False
        if event.get("type") in ("page.created", "page.properties_updated", "page.content_updated",
                                 "page.deleted", "page.undeleted") and event["id"] not in self.seen:
            self.seen[event["id"]] = None
            if len(self.seen) > 4096:
                self.seen.popitem(last=False)
            self.wake.set()
        return True


class Enrollment:
    """One short-lived, operator-enabled challenge. Never activate an incoming key."""
    def __init__(self, path):
        self.path = path
        self.expires = time.monotonic() + 600

    def accept(self, raw, signature):
        if signature or self.path.exists() or time.monotonic() >= self.expires:
            return False
        try:
            data = json.loads(raw)
            key = data.get("verification_token") if isinstance(data, dict) else None
            if not isinstance(key, str) or not (16 <= len(key) <= 512 and key.isascii()
                                               and key.isprintable() and key.strip() == key):
                return False
            fd = os.open(str(self.path) + ".pending", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as out:
                out.write(key)
            return True
        except (OSError, ValueError, RecursionError):
            return False


@asynccontextmanager
async def receiver(sources, signals):
    async with AsyncExitStack() as stack:
        try:
            active = await stack.enter_async_context(_serve(sources, signals))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            print(json.dumps({"event": "notion_hook_disabled", "reason": type(error).__name__}), flush=True)
            active = set()
        yield active


@asynccontextmanager
async def _serve(sources, signals):
    config = os.getenv("MCP_NOTION_HOOKS")
    if not config:
        yield set()
        return

    from aiohttp import web
    hooks = {}
    active = set()
    for row in json.loads(Path(config).read_text(encoding="utf-8")):
        source, = [s for s in sources if s.notion_view and
                   (s.company, s.connection, s.stream) == (row["company"], row["connection"], row["stream"])]
        route = row["route"]
        if not route.isascii() or not route.isalnum() or route in hooks:
            raise ValueError("Invalid Notion route")
        if row.get("enrollment") is True:
            if len(route) < 32:
                raise ValueError("Use an unpredictable enrollment route of at least 32 characters")
            hooks[route] = Enrollment(Path(row["secret_file"]))
            continue
        hooks[route] = NotionHook(Path(row["secret_file"]).read_text().strip(), row["workspace_id"],
                                  row["subscription_id"], signals[source.scope])
        active.add(source.scope)

    async def receive(request):
        hook = hooks.get(request.match_info["route"])
        if not hook or request.headers.get("Content-Encoding"):
            raise web.HTTPForbidden()
        if not hook.accept(await request.read(), request.headers.get("X-Notion-Signature", "")):
            raise web.HTTPForbidden()
        return web.Response(status=200)

    app = web.Application(client_max_size=65536)
    app.router.add_post("/hooks/notion/{route}", receive)
    runner = web.AppRunner(app, access_log=None, auto_decompress=False)
    await runner.setup()
    try:
        await web.TCPSite(runner, os.getenv("MCP_HOOK_BIND", "127.0.0.1"), 18768).start()
        yield active
    finally:
        await runner.cleanup()
