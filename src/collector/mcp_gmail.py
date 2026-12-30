"""Read-only Gmail DIRECT collection through Google's MCP tools."""

import asyncio
import base64
import time

from .mcp_client import MCPContractError, call_tool, discover_tool, listed_tools
from .mcp_connector import connector_for
from .mcp_profiles import PROVIDERS
from .spool import Checkpoint
from .events import make_event


EXCLUDED = {"SENT", "DRAFT", "SPAM", "TRASH", "CHAT", "CATEGORY_PROMOTIONS", "CATEGORY_UPDATES"}


class GmailCache:
    """One worker and its audits share discovery, never across OAuth sessions."""
    def __init__(self):
        self.lock = asyncio.Lock()
        self.invalidate()

    def invalidate(self):
        self.expires = 0
        self.tools = {}
        self.labels = {}

    async def resolve(self, client, source):
        async with self.lock:
            try:
                if time.monotonic() >= self.expires:
                    self.invalidate()
                    self.tools = {tool.name: tool async for tool in listed_tools(client)}
                    self.expires = time.monotonic() + 3600
                search = checked_tool(self.tools.get("search_threads"))
                detail = checked_tool(self.tools.get(source.tool))
                name = source.gmail_label
                if name and name not in self.labels:
                    tool = checked_tool(self.tools.get("list_labels"))
                    self.labels[name] = await label_id_for(client, tool, name)
                return self.labels.get(name), search, detail
            except Exception:
                self.invalidate()
                raise


def checked_tool(tool):
    if tool is None:
        raise MCPContractError("configured Gmail tool was not found")
    if not tool.annotations or tool.annotations.read_only_hint is not True:
        raise MCPContractError("Gmail tool is not declared read-only")
    return tool


async def read_tool(client, name):
    return checked_tool(await discover_tool(client, name))


async def resolve_label(client, name):
    if name is None:
        return None
    tool = await read_tool(client, "list_labels")
    return await label_id_for(client, tool, name)


async def label_id_for(client, tool, name):
    result = await call_tool(client, tool, {})
    matches = [row.get("labelId") for row in result.get("labels", []) if row.get("name") == name]
    if len(matches) != 1 or not isinstance(matches[0], str) or not matches[0]:
        raise MCPContractError("configured Gmail label was not resolved")
    return matches[0]


def message_event(connector, message):
    # Keep the unmodified provider response even when a body or subject is empty.
    normalized = dict(message)
    subject = message.get("subject")
    body = message.get("plaintextBody")
    if not (isinstance(subject, str) or subject is None) or not (isinstance(body, str) or body is None):
        raise MCPContractError("invalid Gmail content")
    if not (subject or "").strip():
        normalized.pop("subject", None)
    if not (body or "").strip():
        normalized["plaintextBody"] = normalized.get("subject") or "본문 없음"
    event = connector.event(normalized)
    event["raw"] = message
    return event


def legacy_event(source, message):
    """Supply the Gmail API fields consumed by MailBody while retaining the MCP response."""
    sender = message.get("sender")
    subject = message.get("subject") or ""
    body = message.get("plaintextBody") or ""
    if (not isinstance(sender, str) or not sender.strip() or not isinstance(subject, str)
            or not isinstance(body, str) or not isinstance(message.get("id"), str)):
        raise MCPContractError("Invalid Gmail migration message")
    headers = [{"name": "From", "value": sender}, {"name": "Subject", "value": subject}]
    raw = {key: message[key] for key in ("id", "threadId", "internalDate", "labelIds")}
    raw["mcp_message"] = message
    raw["payload"] = {"mimeType": "text/plain", "headers": headers,
                      "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()}}
    return make_event("gmail", source.gmail_legacy_mailbox, raw["id"], "gmail_api", raw,
                      company=source.company, label=source.gmail_label, transport="mcp")


async def thread_pages(client, search, query):
    # A pageToken belongs only to this exact search. Never persist it as a watermark.
    args = {"view": "THREAD_VIEW_IDS_ONLY", "pageSize": 50, "includeTrash": False}
    if query:
        args["query"] = query
    seen = set()
    while True:
        page = await call_tool(client, search, args.copy())
        if page.get("omittedContent"):
            raise MCPContractError("Gmail returned an incomplete search page")
        threads = page.get("threads", [])
        if (not isinstance(threads, list) or (not threads and page.get("resultCountEstimate"))
                or (page and not {"threads", "resultCountEstimate", "nextPageToken"}.intersection(page))):
            raise MCPContractError("invalid Gmail thread list")
        token = page.get("nextPageToken")
        if token is not None and (not isinstance(token, str) or not token.strip() or token in seen):
            raise MCPContractError("invalid or repeated Gmail page token")
        yield threads, token is None
        if token is None:
            return
        seen.add(token)
        args["pageToken"] = token


async def intake_pages(client, search, query, mailbox, registered):
    # Search by label first. The second scan returns IDs only; do not open
    # unrelated conversations. Only its final page may advance the watermark.
    primary = f"label:VOC {query or ''}".strip() if mailbox else query
    async for rows, last in thread_pages(client, search, primary):
        yield rows, last, False
    if registered:
        async for rows, last in thread_pages(client, search, query):
            yield rows, last, True


async def thread_messages(client, detail, thread_id):
    if not isinstance(thread_id, str) or not thread_id:
        raise MCPContractError("invalid Gmail thread ID")
    result = await call_tool(client, detail, {"threadId": thread_id, "messageFormat": "PLAIN_TEXT"})
    return parse_thread(result, thread_id)


def parse_thread(result, thread_id):
    messages = result.get("messages")
    if (result.get("id") != thread_id or not isinstance(messages, list)
            or result.get("messageCount", len(messages)) != len(messages) or result.get("omittedContent")):
        raise MCPContractError("incomplete Gmail thread")
    for message in messages:
        if not isinstance(message, dict) or message.get("threadId") != thread_id:
            raise MCPContractError("unexpected Gmail thread membership")
    return messages


def eligible(message, label_id, since_ms, *, legacy=False):
    labels = message.get("labelIds", [])
    if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
        raise MCPContractError("invalid Gmail labels")
    # Read and archived messages may have no system labels at all.
    excluded = {"SENT", "DRAFT", "SPAM", "TRASH", "CHAT"} if legacy else EXCLUDED
    if excluded.intersection(labels) or (label_id is not None and label_id not in labels):
        return False
    received = message.get("internalDate")
    if not isinstance(received, str) or not received.isascii() or not received.isdigit():
        raise MCPContractError("missing Gmail receipt timestamp")
    return int(received) >= since_ms


def validate_gmail(source):
    if (source.endpoint != PROVIDERS["gmail"] or source.tool != "get_thread"
            or source.arguments or source.cursor_argument or source.initial_cursor
            or source.fields.get("id") != "id" or source.fields.get("conversation_id") != "threadId"):
        raise MCPContractError("use the official Gmail DIRECT settings in mcp-gmail.example.json")


class DenseWindow(Exception):
    """The first ID page has more results. Narrow the range before fetching bodies."""


async def sync_gmail(source, store, client, *, repair_minutes=None, window=None, stats=None):
    """Commit pages independently, but advance the durable watermark only on the last page."""
    validate_gmail(source)
    state = await asyncio.to_thread(store.initialize, source.scope, Checkpoint(""))
    # Use scan start, never the newest Date header or the time pagination finished.
    started = int(time.time())
    if state.position and (not state.position.isascii() or not state.position.isdigit()
                           or int(state.position) > started):
        raise MCPContractError("invalid Gmail checkpoint")
    since = max(0, int(state.position or 0) - 60 * (repair_minutes or source.gmail_overlap_minutes))
    # Gmail after: is second-granular. Include the boundary second, then check internalDate.
    query = f"after:{since - 1}" if since else None
    if window:
        since, until = window
        query = f"before:{until}" + (f" after:{since - 1}" if since else "")
    registered = set()
    if source.gmail_legacy_mailbox:
        registered = await asyncio.to_thread(store.notion_gmail_threads, source.company, source.gmail_legacy_mailbox)
    cache = getattr(client, "gmail_cache", None)
    if isinstance(cache, GmailCache):
        label_id, search, detail = await cache.resolve(client, source)
    else:
        label_id = await resolve_label(client, source.gmail_label)
        search = await read_tool(client, "search_threads")
        detail = await read_tool(client, source.tool)
    connector = connector_for(source)
    count = 0
    seen_threads = set()
    pages = intake_pages(client, search, query, source.gmail_legacy_mailbox, registered)
    async for threads, end_of_search, registered_only in pages:
        last = end_of_search and (registered_only or not registered)
        events = {}
        if stats is not None:
            # Size history windows by scanned IDs, including discarded results.
            if stats.get("split") and not end_of_search and until - since > 1 and not stats.get("threads"):
                raise DenseWindow
            stats["threads"] = stats.get("threads", 0) + len(threads)
        for row in threads:
            if not isinstance(row, dict):
                raise MCPContractError("invalid Gmail thread summary")
            # IDs alone cannot prove a conversation stayed unchanged across scans.
            thread_id = row.get("id")
            if not isinstance(thread_id, str) or not thread_id:
                raise MCPContractError("invalid Gmail thread ID")
            if thread_id in seen_threads or (registered_only and thread_id not in registered):
                continue
            messages = await thread_messages(client, detail, thread_id)
            seen_threads.add(thread_id)
            required_label = None if thread_id in registered else label_id
            for message in messages:
                if eligible(message, required_label, since * 1000, legacy=bool(source.gmail_legacy_mailbox)):
                    if window and int(message["internalDate"]) >= until * 1000:
                        continue
                    event = (legacy_event(source, message) if source.gmail_legacy_mailbox
                             else message_event(connector, message))
                    events.setdefault(event["event_id"], event)
        if not events and not last:
            continue
        if source.gmail_legacy_mailbox:
            existing = await asyncio.to_thread(store.existing_gmail_events, source.company,
                                               source.gmail_legacy_mailbox, list(events))
        else:
            existing = await asyncio.to_thread(store.existing_mcp_events, source.scope, list(events))
        pending = [event for key, event in events.items() if key not in existing]
        if window:
            if pending:
                count += await asyncio.to_thread(store.save_repair, source.scope, pending)
        elif pending or last:
            advance = Checkpoint(str(started)) if last and not repair_minutes else None
            saved = await asyncio.to_thread(store.save_page, source.scope, state, pending, advance=advance)
            if not saved:
                raise MCPContractError("concurrent Gmail checkpoint change")
            count += len(pending)
    return count
