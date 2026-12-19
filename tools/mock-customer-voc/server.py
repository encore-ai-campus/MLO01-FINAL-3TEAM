"""Local fixture server for Ticketz's MCP and REST collection tests (#287)."""

import os
from datetime import datetime, timezone
from hmac import compare_digest
from pathlib import Path
from typing import Annotated, Literal, get_args

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse


MCPChannel = Literal["discord", "gmail", "notion"]
Channel = Literal[MCPChannel, "rest"]
PageSize = Annotated[int, Field(ge=1, le=100)]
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


class CustomerChannelClient:
    """A customer-side collector backed by one simulated external channel."""

    def __init__(self, channel: MCPChannel, messages: tuple[str, ...]):
        self.channel = channel
        self.records = sample_records(channel, messages)

    def collect(self, cursor: str | None, limit: int) -> VoCPage:
        return read_page(self.channel, self.records, cursor, limit)

    def cursor_status(self) -> CursorStatus:
        count = len(self.records)
        return CursorStatus(
            channel=self.channel,
            initial_cursor=f"{self.channel}:0",
            latest_cursor=f"{self.channel}:{count}",
            total_count=count,
        )


class ChannelFixture(BaseModel, extra="forbid"):
    messages: tuple[str, ...] = Field(min_length=1)


def create_mcp_server() -> FastMCP:
    path = Path(__file__).with_name("customer-clients.json")
    fixtures = TypeAdapter(dict[MCPChannel, ChannelFixture]).validate_json(path.read_bytes())
    if set(fixtures) != set(get_args(MCPChannel)):
        raise ValueError("Configure a fixture for discord, gmail and notion.")
    clients = {
        channel: CustomerChannelClient(channel, fixture.messages)
        for channel, fixture in fixtures.items()
    }
    server = FastMCP("Mock customer VoC", stateless_http=True, json_response=True)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def collect_voc(
        channel: MCPChannel, cursor: str | None = None, limit: PageSize = DEFAULT_PAGE_SIZE
    ) -> VoCPage:
        """Read one channel's VoC and resume using its next_cursor."""
        return clients[channel].collect(cursor, limit)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def get_cursor(channel: MCPChannel) -> CursorStatus:
        """Return this channel's initial and latest available cursors."""
        return clients[channel].cursor_status()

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

    return server.streamable_http_app()
