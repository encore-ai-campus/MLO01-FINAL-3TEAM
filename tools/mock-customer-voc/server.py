"""Local fixture server for Ticketz's MCP and REST collection tests (#287)."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from hmac import compare_digest
from typing import Annotated, Literal

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route


Channel = Literal["discord", "gmail", "notion", "rest"]
PageSize = Annotated[int, Field(ge=1, le=100)]
MCP_CHANNELS = ("discord", "gmail", "notion")
DEFAULT_PAGE_SIZE = 2
PAGE_SIZE_ADAPTER = TypeAdapter(PageSize)


class VoC(BaseModel, frozen=True):
    source_id: str
    channel: Channel
    collected_at: datetime
    body: str


class VoCPage(BaseModel):
    items: tuple[VoC, ...]
    next_cursor: str
    has_more: bool


class CursorStatus(BaseModel):
    channel: Channel
    initial_cursor: str
    latest_cursor: str
    total_count: int


SAMPLE_BODIES: dict[Channel, tuple[str, ...]] = {
    "discord": ("알림이 두 번 왔어요.", "첨부 이미지가 열리지 않아요.", "문의 채널에 글을 남겼어요."),
    "gmail": ("배송 상태를 확인해 주세요.", "영수증을 다시 보내 주세요.", "주문을 취소하고 싶어요."),
    "notion": ("FAQ 링크가 깨져 있어요.", "교환 정책을 추가해 주세요.", "제품 안내 문구가 달라요."),
    "rest": ("계정 설정이 저장되지 않아요.", "결제 내역을 보고 싶어요.", "문의 답변을 확인했어요."),
}
RECORDS: dict[Channel, tuple[VoC, ...]] = {
    channel: tuple(
        VoC(
            source_id=f"{channel}-{index:03}",
            channel=channel,
            collected_at=datetime(2026, 1, 1, 9, index, tzinfo=timezone.utc),
            body=body,
        )
        for index, body in enumerate(bodies, start=1)
    )
    for channel, bodies in SAMPLE_BODIES.items()
}
CURSORS = {
    channel: tuple(f"{channel}:{offset}" for offset in range(len(records) + 1))
    for channel, records in RECORDS.items()
}


def read_page(channel: Channel, cursor: str | None, limit: int) -> VoCPage:
    records = RECORDS[channel]
    cursors = CURSORS[channel]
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


def request_channel(ctx: Context) -> Channel:
    # Starlette appends the matched channel mount to this request's root path.
    mount = ctx.request_context.request.scope["root_path"]
    return mount.rsplit("/", 1)[-1]


def create_mcp_server() -> FastMCP:
    server = FastMCP(
        "Mock customer VoC",
        stateless_http=True,
        json_response=True,
    )

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def collect_voc(
        ctx: Context, cursor: str | None = None, limit: PageSize = DEFAULT_PAGE_SIZE
    ) -> VoCPage:
        """Read a page of preloaded VoC. Save next_cursor to resume after this page."""
        return read_page(request_channel(ctx), cursor, limit)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def get_cursor(ctx: Context) -> CursorStatus:
        """Return the first and latest available cursor for this channel."""
        channel = request_channel(ctx)
        cursors = CURSORS[channel]
        return CursorStatus(
            channel=channel,
            initial_cursor=cursors[0],
            latest_cursor=cursors[-1],
            total_count=len(RECORDS[channel]),
        )

    return server


def create_app() -> Starlette:
    api_key = os.environ.get("MOCK_VOC_API_KEY")
    if not api_key or not all("!" <= character <= "~" for character in api_key):
        raise ValueError("Set MOCK_VOC_API_KEY to a nonempty printable ASCII token without spaces.")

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
            page = read_page("rest", request.query_params.get("cursor"), limit)
        except ValueError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(page.model_dump(mode="json"))

    server = create_mcp_server()
    mcp_app = server.streamable_http_app()
    mcp_routes = [Mount(f"/{channel}", app=mcp_app) for channel in MCP_CHANNELS]

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with server.session_manager.run():
            yield

    return Starlette(
        routes=[Route("/rest/voc", rest_voc, methods=["GET"]), *mcp_routes],
        lifespan=lifespan,
    )
