"""Capture pages from configured read-only MCP tools into the PostgreSQL outbox."""

import asyncio
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re

from .events import ROOT
from .mcp_connector import FIELDS, REQUIRED_FIELDS, connector_for, valid_path
from .mcp_client import MCPContractError, call_tool, connect, discover_tool, validate_endpoint
from .mcp_profiles import CUSTOMER_MCP, DIRECT, mock_settings, provider_endpoint
from .mcp_auth import connection_token
from .spool import CaptureStore, Checkpoint, Scope


@dataclass(frozen=True)
class Source:
    company: str
    connection: str
    stream: str
    endpoint: str = field(repr=False)
    tool: str
    fields: dict
    arguments: dict = field(default_factory=dict, repr=False)
    token_file: str | None = field(default=None, repr=False)
    cursor_argument: str | None = None
    initial_cursor: str | None = field(default=None, repr=False)
    mapping_version: str = "1"
    provider: str | None = None
    connection_type: str = CUSTOMER_MCP
    oauth_file: str | None = field(default=None, repr=False)
    mock: bool = False
    items_path: str = "items"
    next_cursor_path: str = "next_cursor"
    has_more_path: str | None = "has_more"
    gmail_label: str | None = None
    gmail_legacy_mailbox: str | None = field(default=None, repr=False)
    gmail_overlap_minutes: int = 10
    change_uri: str | None = None
    poll_seconds: int | None = None
    reconcile_seconds: int | None = None
    notion_edited_path: str | None = None
    notion_email_path: str | None = None

    @property
    def discord_forms(self):
        return self.provider == "discord" and self.tool == "list_voc_thread_messages"

    @property
    def notion_view(self):
        return (self.provider == "notion" and self.connection_type == DIRECT and not self.mock
                and self.tool == "notion-query-data-sources" and isinstance(self.arguments, dict)
                and isinstance(self.arguments.get("data"), dict) and self.arguments["data"].get("mode") == "view")

    @property
    def gmail_direct(self):
        return self.provider == "gmail" and self.connection_type == DIRECT and not self.mock

    def __post_init__(self):
        for name in ("company", "connection", "stream", "mapping_version"):
            value = getattr(self, name)
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
                raise MCPContractError(f"invalid MCP source setting: {name}")
        if not isinstance(self.endpoint, str) or not isinstance(self.tool, str) or not self.tool.strip():
            raise MCPContractError("invalid MCP endpoint or tool")
        validate_endpoint(self.endpoint)
        if self.discord_forms:
            from .mcp_discord_forms import validate_source
            validate_source(self)
        for period in (self.poll_seconds, self.reconcile_seconds):
            if period is not None and (type(period) is not int or period < 1):
                raise MCPContractError("invalid collection interval")
        if self.change_uri is not None and (not isinstance(self.change_uri, str)
                or not self.change_uri.strip() or self.gmail_direct):
            raise MCPContractError("invalid change resource")
        if type(self.mock) is not bool or (self.mock and self.provider is None):
            raise MCPContractError("invalid MCP mock mode")
        if self.provider is not None and (not isinstance(self.provider, str) or
                                          not re.fullmatch(r"[a-z0-9_-]{1,100}", self.provider)):
            raise MCPContractError("invalid provider")
        provider_endpoint(self.provider, self.endpoint, mock=self.mock, connection_type=self.connection_type)
        if self.gmail_label is not None and (not self.gmail_direct or not isinstance(self.gmail_label, str)
                                             or not self.gmail_label.strip()):
            raise MCPContractError("gmail_label requires a Gmail DIRECT connection and a label name")
        if self.gmail_legacy_mailbox is not None:
            from .events import COMPANY, GMAIL_LABEL
            mailbox = self.gmail_legacy_mailbox
            if (not self.gmail_direct or not self.oauth_file or self.company != COMPANY
                    or self.gmail_label != "VOC" or GMAIL_LABEL != "VOC"
                    or not isinstance(mailbox, str) or mailbox != mailbox.casefold()
                    or not re.fullmatch(r"[^@\s]+@[^@\s]+", mailbox)):
                raise MCPContractError("Gmail migration requires the existing company, mailbox, OAuth and VOC label")
        if type(self.gmail_overlap_minutes) is not int or self.gmail_overlap_minutes < 0:
            raise MCPContractError("gmail_overlap_minutes must be a nonnegative integer")
        if self.notion_email_path is not None and (not self.notion_view or not valid_path(self.notion_email_path)):
            raise MCPContractError("notion_email_path requires a Notion DIRECT view")
        if self.notion_edited_path is not None and (not self.notion_view or not valid_path(self.notion_edited_path)):
            raise MCPContractError("notion_edited_path requires a Notion DIRECT view")
        if self.notion_view and not self.notion_edited_path:
            raise MCPContractError("Notion views require a last-edited property")
        required = REQUIRED_FIELDS - {"sender"} if self.customer_mock else REQUIRED_FIELDS
        if (not isinstance(self.fields, dict) or not required <= self.fields.keys() <= FIELDS
                or not all(valid_path(path) for path in self.fields.values())):
            raise MCPContractError("invalid MCP field mapping")
        if not (valid_path(self.items_path) and valid_path(self.next_cursor_path)
                and (self.has_more_path is None or valid_path(self.has_more_path))):
            raise MCPContractError("invalid MCP response path")
        if not isinstance(self.arguments, dict):
            raise MCPContractError("MCP tool arguments must be a JSON object")
        if self.customer_mock and self.arguments.get("channel") != self.provider:
            raise MCPContractError("customer mock channel mismatch")
        files = [value for value in (self.token_file, self.oauth_file) if value is not None]
        if files and (self.mock or len(files) != 1 or not self.endpoint.startswith("https://")
                      or not isinstance(files[0], str) or not Path(files[0]).is_absolute()):
            raise MCPContractError("set exactly one absolute credential path for HTTPS only")
        if self.cursor_argument is None and self.initial_cursor is not None:
            raise MCPContractError("an initial cursor requires a cursor argument")
        if self.cursor_argument is not None and (not isinstance(self.cursor_argument, str)
                or not self.cursor_argument.strip() or self.cursor_argument in self.arguments):
            raise MCPContractError("invalid or duplicate MCP cursor argument")
        if self.initial_cursor is not None and (
            not isinstance(self.initial_cursor, str) or not self.initial_cursor.strip()
        ):
            raise MCPContractError("invalid MCP initial cursor")

    @property
    def customer_mock(self):
        return self.mock and self.connection_type == CUSTOMER_MCP

    @property
    def scope(self):
        if self.gmail_legacy_mailbox:
            return Scope(self.company, "mcp", self.connection, f"{self.stream}:{self.gmail_legacy_mailbox}")
        return Scope(self.company, "mcp", self.connection, self.stream)


def configured_source(row):
    if not isinstance(row, dict):
        raise MCPContractError("MCP source must be a JSON object")
    settings = dict(row)
    provider = settings.get("provider")
    mock = settings.get("mock", False)
    if type(mock) is not bool or (mock and provider is None):
        raise MCPContractError("invalid MCP mock mode")
    # Old mock rows always referred to the customer fixture.
    mode = settings.setdefault("connection_type", CUSTOMER_MCP if mock or provider is None else DIRECT)
    if provider is not None and not isinstance(provider, str):
        raise MCPContractError("invalid provider")
    settings["endpoint"] = provider_endpoint(provider, settings.get("endpoint"),
                                             mock=mock, connection_type=mode)
    if mock:
        settings = {**mock_settings(mode, provider), **settings}
    return Source(**settings)


async def sync_source(source, store, client):
    if source.discord_forms:
        from .mcp_discord_forms import sync_threads
        return await sync_threads(source, store, client)
    if source.notion_view:
        from .mcp_notion import sync_notion
        return await sync_notion(source, store, client)

    if source.gmail_direct:
        from .mcp_gmail import sync_gmail
        return await sync_gmail(source, store, client)

    state = await asyncio.to_thread(store.initialize, source.scope, Checkpoint(source.initial_cursor or ""))
    connector = connector_for(source)
    request = connector.status_request()
    if request is not None:
        name, arguments = request
        status = await discover_tool(client, name)
        info = await call_tool(client, status, arguments)
        if connector.at_latest(info, state.position):
            return 0
    # Only explicitly configured tools and mappings may reach the capture pipeline.
    tool = await discover_tool(client, source.tool)
    print(f"MCP tool ready: {source.company}/{source.connection}/{source.stream}", flush=True)
    return await collect_pages(source, store, client, connector, tool, state)


async def repair_pages(source, store, client, start):
    state = await asyncio.to_thread(store.initialize, source.scope, Checkpoint(source.initial_cursor or ""))
    tool = await discover_tool(client, source.tool)
    return await collect_pages(source, store, client, connector_for(source), tool, state, repair=start)


async def collect_pages(source, store, client, connector, tool, state, *, repair=None):
    position = state.position if repair is None else repair
    seen = {position}
    total = 0
    for _ in range(1000):
        page = await call_tool(client, tool, connector.arguments(position))
        items, next_cursor, has_more = connector.parse_page(page, position)
        if next_cursor is not None and next_cursor in seen:
            # A polled stream may explicitly echo the current position when it is empty.
            if next_cursor == position and not items and not has_more:
                return total
            raise MCPContractError("MCP data cursor repeated")
        events = [connector.event(item) for item in items]
        advance = Checkpoint(next_cursor) if next_cursor is not None else None
        if repair is not None:
            known = await asyncio.to_thread(store.existing_mcp_events, source.scope,
                                            [e["event_id"] for e in events])
            events = [e for e in events if e["event_id"] not in known]
            advance = None
        if events or advance:
            saved = await asyncio.to_thread(store.save_page, source.scope, state, events, advance=advance)
            if not saved:
                raise MCPContractError("concurrent checkpoint change")
            total += len(events)
            print(f"MCP page committed: {source.company}/{source.connection}/{source.stream}, "
                  f"{len(events)} items received", flush=True)
        if not has_more:
            return total
        if advance:
            state = advance
        position = next_cursor
        seen.add(position)
    raise MCPContractError("page budget exceeded")


def read_sources(path=None):
    path = Path(path or os.environ.get("MCP_SOURCES_FILE", "/config/mcp-sources.json"))
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not rows:
        raise MCPContractError("MCP source configuration must be a nonempty list")
    sources = [configured_source(row) for row in rows]
    if len({source.scope for source in sources}) != len(sources):
        raise MCPContractError("duplicate MCP source scope")
    if sum(s.discord_forms for s in sources) > 1:
        raise MCPContractError("Only one collector may own the team form threads")
    for source in sources:
        if source.gmail_legacy_mailbox and any(
                other is not source and other.gmail_direct and other.company == source.company
                and (other.oauth_file == source.oauth_file or other.gmail_legacy_mailbox == source.gmail_legacy_mailbox)
                for other in sources):
            raise MCPContractError("Duplicate Gmail migration source")
    groups_for(sources)
    return sources


def groups_for(sources):
    groups = {}
    for source in sources:
        key = (source.company, source.connection)
        group = groups.setdefault(key, [])
        if group:
            first = group[0]
            if (first.connection_type != source.connection_type or first.endpoint != source.endpoint
                    or first.token_file != source.token_file or first.oauth_file != source.oauth_file
                    or first.mock != source.mock or first.gmail_legacy_mailbox != source.gmail_legacy_mailbox
                    or (source.connection_type == DIRECT and first.provider != source.provider)):
                raise MCPContractError("inconsistent MCP settings for one customer connection")
        group.append(source)
    return groups.values()


async def sync_group(group, store, *, once):
    first = group[0]
    token = await connection_token(first)
    async with connect(first.endpoint, token=token) as client:
        results = await asyncio.gather(*(sync_source(s, store[s.scope] if isinstance(store, dict) else store, client)
                                     for s in group),
                                       return_exceptions=True)
        for source, result in zip(group, results):
            if isinstance(result, BaseException):
                if once:
                    raise result
                print(f"MCP stream failed: {source.company}/{source.connection}/{source.stream}, "
                      f"{type(result).__name__}", flush=True)


async def run_mcp(path=None, *, once=False):
    sources = read_sources(path)
    store = CaptureStore(ROOT)
    groups = list(groups_for(sources))
    if not once:
        from .mcp_runtime import run_hybrid
        return await run_hybrid(groups, store)
    from .mcp_control import control_group
    signals = {s.scope: asyncio.Event() for s in sources}
    results = await asyncio.gather(*(control_group(group, store, signals, set(), None, None, once=True)
                                     for group in groups),
                                   return_exceptions=True)
    for group, result in zip(groups, results):
        if isinstance(result, BaseException):
            print(f"MCP connection failed: {group[0].company}/{group[0].connection} "
                  f"{type(result).__name__}", flush=True)
    if any(isinstance(result, BaseException) for result in results):
        raise MCPContractError("one or more MCP connections failed")
