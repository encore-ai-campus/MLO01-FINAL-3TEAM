"""Read a saved Notion view through the official MCP query tool."""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit
from uuid import UUID

from .mcp_client import MCPContractError, call_tool, discover_tool
from .mcp_connector import connector_for, response_value
from .mcp_profiles import PROVIDERS
from .spool import Checkpoint


@dataclass
class ViewResult:
    events: list = field(default_factory=list, repr=False)
    content_changed: int = 0
    other_edits: int = 0
    unchanged: int = 0

    @property
    def new(self):
        return len(self.events)


def notion_url(value):
    if not isinstance(value, str):
        raise MCPContractError("Missing Notion URL")
    url = urlsplit(value)
    if url.scheme != "https" or url.netloc not in {"app.notion.com", "www.notion.so", "notion.so"}:
        raise MCPContractError("Unexpected Notion URL")
    return url


def page_id(value):
    path = notion_url(value).path.rstrip("/")
    match = re.search(r"(?:/|-)([0-9a-f]{32}|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})$", path, re.I)
    if not match:
        raise MCPContractError("Missing Notion page ID")
    return UUID(match[1]).hex


def utc_time(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.utcoffset() is not None:
                return parsed.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError):
            pass
    raise MCPContractError("Invalid Notion timestamp")


def view_settings(source):
    data = dict(source.arguments["data"])
    notion_url(data.get("view_url"))
    size = data.get("page_size", 50)
    if (source.endpoint != PROVIDERS["notion"] or source.cursor_argument or "start_cursor" in data
            or type(size) is not int or not 1 <= size <= 100):
        raise MCPContractError("Invalid Notion view configuration")
    return data, size


def parse_view_page(source, page, size, seen):
    rows = response_value(page, source.items_path)
    more = response_value(page, source.has_more_path) if source.has_more_path else None
    cursor = response_value(page, source.next_cursor_path)
    if not isinstance(rows, list) or len(rows) > size or type(more) is not bool:
        raise MCPContractError("Invalid Notion view result")
    if more:
        if not isinstance(cursor, str) or not cursor.strip() or cursor in seen:
            raise MCPContractError("Notion page cursor missing or repeated")
    elif cursor:
        raise MCPContractError("Inconsistent Notion pagination")
    return rows, cursor, more


async def view_pages(source, client):
    data, size = view_settings(source)
    tool = await discover_tool(client, source.tool)
    if not tool.annotations or tool.annotations.read_only_hint is not True:
        raise MCPContractError("Notion query tool must be read-only")
    seen = set()
    while True:
        args = {**source.arguments, "data": data.copy()}
        page = await call_tool(client, tool, args)
        rows, cursor, more = parse_view_page(source, page, size, seen)
        if more:
            seen.add(cursor)
            data["start_cursor"] = cursor
        yield rows
        if not more:
            return


def submitted_email(value):
    """Accept one plain mailbox, never a display name, list or header."""
    if not isinstance(value, str):
        return None
    address = value.strip(" ")
    local, _, domain = address.partition("@")
    if len(address) > 254 or len(local) > 64 or "." not in domain:
        return None
    if not all(re.fullmatch(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+", atom) for atom in local.split(".")):
        return None
    if not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
               for label in domain.split(".")):
        return None
    return address


def map_row(connector, row):
    if not isinstance(row, dict):
        raise MCPContractError("Invalid Notion row")
    source = connector.source
    fields = source.fields
    ident = page_id(response_value(row, fields["id"]))
    edited = utc_time(response_value(row, source.notion_edited_path))
    values = {name: response_value(row, path) for name, path in fields.items()}
    utc_time(values.get("occurred_at"))
    title, body = values.get("title"), values["body"]
    if any(value is not None and not isinstance(value, str) for value in (title, body)):
        raise MCPContractError("Invalid Notion title or body")
    normalized = dict(row)
    normalized[fields["id"]] = ident
    normalized[fields["conversation_id"]] = ident
    if "title" in fields and not (title or "").strip():
        normalized[fields["title"]] = None
    if not (body or "").strip():
        normalized[fields["body"]] = (title or "").strip() or "본문 없음"
    event = connector.event(normalized)
    event["raw"] = row
    email = submitted_email(response_value(row, source.notion_email_path or "이메일"))
    if email:
        event["context"]["notion_form"] = {"submitted_email": email}
    digest = sha256(json.dumps([title, body], ensure_ascii=True).encode()).hexdigest()
    # Page-scoped fingerprint also detects changes within the same edit timestamp.
    contact = sha256(f"{ident}:{email or ''}".encode()).hexdigest()
    return ident, (edited, digest, contact), event


def decode_snapshot(position):
    if not position:
        return {}
    try:
        rows = json.loads(position)
    except ValueError:
        raise MCPContractError("Invalid Notion checkpoint") from None
    if not isinstance(rows, dict):
        raise MCPContractError("Invalid Notion checkpoint")
    for ident, revision in rows.items():
        if (not re.fullmatch("[0-9a-f]{32}", ident) or not isinstance(revision, list)
                or len(revision) not in (2, 3)
                or not all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in revision[1:])):
            raise MCPContractError("Invalid Notion revision")
        revision[0] = utc_time(revision[0])
    return rows


async def sync_notion(source, store, client, *, reconcile=False):
    """Commit a complete view and its revision baseline together, never a page cursor."""
    if not {"conversation_id", "occurred_at"} <= source.fields.keys():
        raise MCPContractError("Notion view requires page identity and creation time")
    state = await asyncio.to_thread(store.initialize, source.scope, Checkpoint(""))
    previous = decode_snapshot(state.position)
    connector = connector_for(source)
    current = {}
    result = ViewResult()
    contacts = []
    async for rows in view_pages(source, client):
        for row in rows:
            ident, revision, event = map_row(connector, row)
            if ident in current:
                if current[ident] != revision:
                    raise MCPContractError("Notion page changed during pagination")
                continue
            old = previous.get(ident)
            if old and datetime.fromisoformat(revision[0]) < datetime.fromisoformat(old[0]):
                continue
            contact_changed = not old or len(old) == 2 or old[2] != revision[2]
            # A checkpoint cannot prove the contact still exists. During repair
            # the store filters candidates against live rows under the cursor lock.
            if contact_changed or reconcile:
                contacts.append((event["event_id"], revision[0],
                                 event["context"].get("notion_form", {}).get("submitted_email")))
            current[ident] = revision
            if reconcile and old is not None:
                result.events.append(event)
            if old is None:
                result.events.append(event)
            elif old[1] != revision[1]:
                result.content_changed += 1
            elif old[0] != revision[0] or contact_changed:
                result.other_edits += 1
            else:
                result.unchanged += 1

    # A replay after a reset may encounter IDs already committed to the outbox.
    if result.events:
        ids = [event["event_id"] for event in result.events]
        known = await asyncio.to_thread(store.existing_mcp_events, source.scope, ids)
        result.events = [event for event in result.events if event["event_id"] not in known]
        result.unchanged += len(ids) - result.new
    # Retain IDs hidden by filters. Only ID, edit time and digest belong in the checkpoint.
    previous.update(current)
    position = json.dumps(previous, sort_keys=True, separators=(",", ":"))
    if position != state.position or result.events or contacts:
        saved = await asyncio.to_thread(store.save_page, source.scope, state, result.events,
                                        notion_contacts=contacts,
                                        advance=Checkpoint(position))
        if not saved:
            raise MCPContractError("Concurrent Notion checkpoint update")
    print(f"Notion view: {source.company}/{source.connection}/{source.stream} "
          f"new={result.new} content_changed={result.content_changed} "
          f"other_edits={result.other_edits} unchanged={result.unchanged}", flush=True)
    return result
