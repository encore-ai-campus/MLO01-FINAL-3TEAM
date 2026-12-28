"""Local fixture server for Ticketz's MCP and REST collection tests (#287)."""

import os
from datetime import datetime, timezone
from hmac import compare_digest
from typing import Annotated, Literal

import asyncio
from contextlib import asynccontextmanager

LIVE = os.getenv("MOCK_MCP_SUBSCRIPTIONS") == "1"
if LIVE:
    from mcp.server import MCPServer as FastMCP
    from mcp.server.subscriptions import InMemorySubscriptionBus, ResourceUpdated
else:
    from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from voc_store import Inbox


ExternalChannel = Literal["discord", "gmail", "notion"]
WebsiteChannel = Literal["website"]
Channel = Literal[ExternalChannel, WebsiteChannel, "rest"]
PageSize = Annotated[int, Field(ge=1, le=100)]
DEFAULT_PAGE_SIZE = 2
PAGE_SIZE_ADAPTER = TypeAdapter(PageSize)


class VoC(BaseModel, frozen=True):
    source_id: str
    channel: Channel
    collected_at: datetime
    body: str


class Reference(BaseModel, frozen=True):
    source_id: str
    channel: Channel


class VoCPage(BaseModel):
    items: tuple[VoC | Reference, ...]
    next_cursor: str
    has_more: bool


class CursorStatus(BaseModel):
    channel: Channel
    initial_cursor: str
    latest_cursor: str
    total_count: int


def sample_records(channel: Channel, bodies: tuple[str, ...]) -> tuple[VoC, ...]:
    return tuple(
        VoC(
            source_id=f"{channel}-{index:03}",
            channel=channel,
            collected_at=datetime(2026, 1, 1, 9, index, tzinfo=timezone.utc),
            body=body,
        )
        for index, body in enumerate(bodies, start=1)
    )


REST_RECORDS = sample_records(
    "rest", ("계정 설정이 저장되지 않아요.", "결제 내역을 보고 싶어요.", "문의 답변을 확인했어요.")
)


def read_page(
    channel: Channel, records: tuple[VoC, ...], cursor: str | None, limit: int
) -> VoCPage:
    cursors = [f"{channel}:{offset}" for offset in range(len(records) + 1)]
    try:
        start = 0 if cursor is None else cursors.index(cursor)
    except ValueError:
        raise ValueError(f"Invalid cursor for channel {channel}.") from None
    end = min(start + limit, len(records))
    return VoCPage(
        items=records[start:end],
        next_cursor=cursors[end],
        has_more=end < len(records),
    )


def live_server(inbox, channels):
    bus = InMemorySubscriptionBus()

    @asynccontextmanager
    async def lifespan(app):
        async def monitor():
            previous = {}
            while True:
                for channel in channels:
                    count = await asyncio.to_thread(inbox.count, channel)
                    if count != previous.get(channel, count):
                        await bus.publish(ResourceUpdated(f"voc://customer/{channel}"))
                    previous[channel] = count
                await asyncio.sleep(1)

        async with asyncio.TaskGroup() as tasks:
            watcher = tasks.create_task(monitor())
            try:
                yield {}
            finally:
                watcher.cancel()

    server = FastMCP("Mock customer VoC", subscriptions=bus, lifespan=lifespan)
    for channel in channels:
        @server.resource(f"voc://customer/{channel}")
        def changes() -> str:
            return "Use collect_voc for changes."
    return server


def create_mcp_server() -> FastMCP:
    mode = os.getenv("MOCK_VOC_MODE", "legacy")
    if mode not in ("legacy", "website"):
        raise ValueError("MOCK_VOC_MODE must be legacy or website")
    # FastMCP uses the selected Literal for both tool discovery and input validation.
    AllowedChannel = WebsiteChannel if mode == "website" else ExternalChannel
    inbox = Inbox()
    if LIVE:
        from typing import get_args
        server = live_server(inbox, get_args(AllowedChannel))
    else:
        server = FastMCP("Mock customer VoC", stateless_http=True, json_response=True)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def collect_voc(
        channel: AllowedChannel, cursor: str | None = None, limit: PageSize = DEFAULT_PAGE_SIZE,
        ids_only: bool = False, source_ids: list[str] | None = None,
    ) -> VoCPage:
        """Read one channel's VoC and resume using its next_cursor."""
        offset = 0
        if cursor is not None:
            prefix, _, digits = cursor.partition(":")
            if (prefix != channel or not digits.isascii() or not digits.isdecimal()
                    or len(digits) > 18 or str(int(digits)) != digits):
                raise ValueError("Invalid cursor")
            offset = int(digits)
        if source_ids is not None:
            if ids_only or cursor is not None or not 1 <= len(source_ids) <= 100:
                raise ValueError("Use 1-100 IDs without a cursor")
            records = inbox.by_ids(channel, source_ids)
            return VoCPage(items=tuple(VoC(**row) for row in records),
                           next_cursor=f"{channel}:0", has_more=False)
        records, more = inbox.page(channel, offset, limit, ids_only)
        model = Reference if ids_only else VoC
        return VoCPage(items=tuple(model(**row) for row in records),
                       next_cursor=f"{channel}:{offset+len(records)}", has_more=more)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def get_cursor(channel: AllowedChannel) -> CursorStatus:
        """Return this channel's initial and latest available cursors."""
        count = inbox.count(channel)
        return CursorStatus(
            channel=channel, initial_cursor=f"{channel}:0",
            latest_cursor=f"{channel}:{count}", total_count=count,
        )

    return server


def create_app() -> Starlette:
    api_key = os.environ.get("MOCK_VOC_API_KEY")
    if not api_key or not all("!" <= character <= "~" for character in api_key):
        raise ValueError("Set MOCK_VOC_API_KEY to a nonempty printable ASCII token without spaces.")

    server = create_mcp_server()

    @server.custom_route("/rest/voc", methods=["GET"])
    async def rest_voc(request: Request) -> JSONResponse:
        provided_key = request.headers.get("X-API-Key", "")
        if not compare_digest(provided_key.encode("latin-1"), api_key.encode("ascii")):
            return JSONResponse({"error": "Missing or invalid API key."}, status_code=401)
        try:
            limit = PAGE_SIZE_ADAPTER.validate_python(
                request.query_params.get("limit", DEFAULT_PAGE_SIZE)
            )
        except ValidationError:
            return JSONResponse({"error": "limit must be an integer from 1 to 100."}, status_code=400)
        try:
            page = read_page("rest", REST_RECORDS, request.query_params.get("cursor"), limit)
        except ValueError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(page.model_dump(mode="json"))

    if LIVE:
        return server.streamable_http_app(stateless_http=True, json_response=False)
    return server.streamable_http_app()
