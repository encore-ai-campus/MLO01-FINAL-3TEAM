"""Only mounted by the disposable K3s test. No real tokens or outbound provider requests."""
import asyncio
import os
import time
import psycopg
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

from mcp.server import MCPServer
from mcp.server.subscriptions import InMemorySubscriptionBus
from mcp.types import ToolAnnotations

from collector import mcp_runtime, mcp_client, mcp_auth
from collector.discord_forms import DiscordForms
from collector.mcp_discord_forms import GUILD, PARENT, create_form_server
from collector.mcp_source import run_mcp
from collector.mcp_tls import serve
from collector.spool import CaptureStore


def batch():
    with psycopg.connect("postgresql://fixture:lab419@postgres/voc_queue") as db:
        return db.execute("SELECT size, fault FROM lab_load").fetchone()


async def discord():
    forms = DiscordForms(Mock(), CaptureStore(Path("/tmp")), int(PARENT), via_mcp=True)
    forms.guild_id = GUILD
    forms.client.user.id = 9
    forms.parent = Mock()
    forms.parent.name = "test"
    forms.threads = {"100": ("10000", "2002", None)}

    async def history(room, limit, after):
        size, fault = await asyncio.to_thread(batch)
        if fault == "delay":
            await asyncio.sleep(3)
        if fault == "429":
            import discord as sdk
            raise sdk.HTTPException(Mock(status=429, reason="limited"), "limited")
        messages = [10001, 10002] if Path("/tmp/after-reply").is_file() else [10001]
        messages.extend(range(10101, 10101 + size))
        return [dict(id=str(i), author={"id": "2002"}, content="", channel_id="100", guild_id=GUILD,
                     timestamp="2026-12-01T00:00:00Z", attachments=[{"id": str(i), "filename": "test.png"}])
                for i in messages if i > after][:100]

    forms.client.http.logs_from = AsyncMock(side_effect=history)
    await serve(create_form_server(forms, InMemorySubscriptionBus()))


async def vendor():
    server = MCPServer("Synthetic read-only tools")
    readonly = ToolAnnotations(read_only_hint=True)

    @server.tool(annotations=readonly, structured_output=True)
    def list_labels() -> dict[str, Any]:
        return {"labels": [{"name": "VOC", "labelId": "voc"}]}

    @server.tool(annotations=readonly, structured_output=True)
    def search_threads(view: str, pageSize: int, includeTrash: bool, query: str = "") -> dict[str, Any]:
        return {"threads": [{"id": "thread1"}]}

    @server.tool(annotations=readonly, structured_output=True)
    def get_thread(threadId: str, messageFormat: str) -> dict[str, Any]:
        size, _ = batch()
        initial = dict(id="mail1", threadId=threadId, internalDate="1796083200000",
                       labelIds=["voc"], sender="alice@example.invalid", subject="Example", plaintextBody="Question")
        return dict(id=threadId, messages=[initial]+[dict(initial, id=f"load{i}", sender=f"load{i}@example.invalid",
                    internalDate=str(int(time.time()*1000))) for i in range(1, size+1)])

    @server.tool(name="notion-query-data-sources", annotations=readonly, structured_output=True)
    def view(data: dict[str, Any]) -> dict[str, Any]:
        size, _ = batch()
        initial = {"url": "https://www.notion.so/"+"1"*32, "문의 제목": "샘플",
                              "문의 내용": "테스트", "문의자": "tester", "생성 시각": "2026-12-01T00:00:00Z",
                   "수정 시각": "2026-12-01T00:00:00Z"}
        rows = [initial] + [dict(initial, url=f"https://www.notion.so/{i:032x}", 문의자=f"load{i}")
                            for i in range(1, size+1)]
        offset = int(data.get("start_cursor", 0))
        end = offset + data["page_size"]
        return dict(results=rows[offset:end], has_more=end < len(rows),
                    next_cursor=str(end) if end < len(rows) else None)

    await server.run_streamable_http_async(host="127.0.0.1", port=18768, stateless_http=True)


async def client():
    # Substitute only the provider transport and OAuth at the boundary.
    if os.environ["MCP_CHANNEL"] != "discord":
        async def token(source):
            if source.provider == "notion" and (await asyncio.to_thread(batch))[1] == "auth":
                raise mcp_auth.NotionReauthorizationRequired()
            return None
        mcp_runtime.connection_token = mcp_runtime.access_token = token
        mcp_runtime.connect = lambda *a, **kw: mcp_client.connect("http://127.0.0.1:18768/mcp")
    await run_mcp(Path("/config/mcp-sources.json"))


if __name__ == "__main__":
    import sys
    asyncio.run({"vendor": vendor, "bot": discord, "client": client}[sys.argv[1]]())
