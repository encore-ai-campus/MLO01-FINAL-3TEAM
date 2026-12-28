"""Low-priority reconciliation. Only documented ordered sources use numeric bounds."""
import asyncio
import time

from .mcp_client import MCPContractError, call_tool, discover_tool
from .mcp_connector import connector_for, source_message_id
from .events import event_id


class RangeUnavailable(MCPContractError):
    """The provider no longer exposes the entire requested window."""


def range_label(kind, start, stop):
    # Never persist arbitrary cursor values in diagnostics.
    if kind == "discord":
        start, stop = ((v >> 22) // 1000 + 1420070400 for v in (start, stop))
        kind = "unix"
    return f"{kind}:{start}..{stop}"


async def run_window(s, store, scope, lane, kind, floor, ceiling, overlap, read):
    """Read a bounded part of a frozen range. Retry from the same start on failure."""
    from .mcp_runtime import failure, log
    progress = await asyncio.to_thread(store.audit_progress, scope, lane)
    if lane == "history":
        start = progress.get("next", floor)
        stop = progress.get("end", ceiling)
    else:
        start = progress.get("next", max(floor, progress.get("verified", ceiling) - overlap))
        stop = ceiling
    label = range_label(kind, start, stop)
    try:
        if stop < start or stop > ceiling or progress.get("verified", 0) > ceiling:
            raise RangeUnavailable("source watermark regressed")
        count, end = await read(start, stop)
        if end < start or (end == start and start < stop):
            raise MCPContractError("incomplete historical range")
    except Exception as error:
        reason = getattr(error, "reason", None) or failure(error, 0)[0]
        # A first failed recent scan must not slide forward with the live cursor.
        if lane == "recent":
            progress.setdefault("next", start)
        else:
            progress.update(next=start, end=stop)
        unavailable = isinstance(error, RangeUnavailable) or reason == "history_unavailable"
        if unavailable:
            reason = "history_unavailable"
        await asyncio.to_thread(store.save_audit, scope, lane, progress, "unknown" if unavailable else "retry",
                                ("audit_" + reason, lane + ":" + label))
        log(s, "audit_range_failed", lane=lane, bounds=label, reason=reason)
        raise
    complete = end >= stop
    if lane == "history":
        progress = {} if complete else {"next": end, "end": stop}
    else:
        progress = {"verified": stop} if complete else {"next": end}
    status = "complete" if complete else "partial"
    await asyncio.to_thread(store.save_audit, scope, lane, progress, status)
    log(s, "audit_range", lane=lane, bounds=label, status=status, count=count)
    return count


async def gmail_window(s, store, client, lane, upper):
    from .mcp_gmail import DenseWindow, sync_gmail
    from .mcp_runtime import failure, log, seconds
    overlap = max(s.gmail_overlap_minutes, seconds("MCP_GMAIL_REPAIR_MINUTES", 60)) * 60

    stats = {"split": lane == "history"}

    async def read(start, stop):
        count = await sync_gmail(s, store, client, window=(start, stop), stats=stats)
        return count, stop

    if lane == "recent":
        return await run_window(s, store, s.scope, lane, "unix", 0, upper, overlap, read)
    # Search backwards, never reuse a Gmail pageToken outside its original query.
    state = await asyncio.to_thread(store.audit_progress, s.scope, lane)
    stop = state.get("before", upper)
    width = state.get("width", 86400)
    try:
        while True:
            start = max(0, stop - width)
            label = range_label("unix", start, stop)
            try:
                count, _ = await read(start, stop)
                break
            except DenseWindow:
                # Discard only a search result, never half of a committed page.
                width = max(1, width // 2)
    except Exception as exc:
        reason = failure(exc, 0)[0]
        await asyncio.to_thread(store.save_audit, s.scope, lane, {"before": stop, "width": width},
                                "retry", ("audit_" + reason, lane + ":" + label))
        log(s, "audit_range_failed", lane=lane, bounds=label, reason=reason)
        raise
    # Page tokens are transient. A failed interval is replayed in full.
    if not stats.get("threads"):
        width = min(366 * 86400, width * 2)
    else:
        width = max(1, min(86400, width * 50 // stats["threads"]))
    progress = {"before": start, "width": width} if start else {}
    status = "partial" if start else "complete"
    await asyncio.to_thread(store.save_audit, s.scope, lane, progress, status)
    log(s, "audit_range", lane=lane, bounds=label, status=status, count=count)
    return count


async def missing_rows(s, store, client, tool, refs):
    ids = {}
    for ref in refs:
        key = ref.get("source_id") if isinstance(ref, dict) else None
        if not isinstance(key, str) or not key.strip() or key in ids or ref.get("channel") != s.provider:
            raise MCPContractError("Invalid source identity page")
        ids[key] = event_id(s.company, "mcp", s.connection, source_message_id(s, key))
    known = await asyncio.to_thread(store.existing_mcp_events, s.scope, list(ids.values()))
    wanted = [k for k, ident in ids.items() if ident not in known]
    if not wanted:
        return []
    page = await call_tool(client, tool, {"channel": s.provider, "source_ids": wanted})
    rows = page.get("items")
    if (page.get("has_more") is not False or not isinstance(rows, list) or len(rows) != len(wanted)
            or {r.get("source_id") for r in rows} != set(wanted)):
        raise RangeUnavailable("Incomplete historical lookup")
    return rows


async def reconcile(s, store, client, lane="recent"):
    from .mcp_runtime import log
    from .mcp_source import repair_pages
    if s.discord_forms:
        from .mcp_discord_forms import sync_threads
        return await sync_threads(s, store, client, repair=True)
    if s.notion_view:
        from .mcp_notion import sync_notion
        return (await sync_notion(s, store, client, reconcile=True)).new
    if s.gmail_direct:
        return await gmail_window(s, store, client, lane, int(time.time()))
    direct = s.provider == "discord" and s.tool == "list_voc_messages"
    if not s.customer_mock and not direct:
        if not s.cursor_argument:
            return await repair_pages(s, store, client, "")
        # No supplier-defined rewind contract. Don't infer offsets from an opaque token.
        await asyncio.to_thread(store.save_audit, s.scope, lane, {}, "unknown",
                                ("historical_range_unavailable", "unknown..unknown"))
        log(s, "historical_range_unavailable", lane=lane, bounds="unknown..unknown")
        return None
    state = await asyncio.to_thread(store.checkpoint, s.scope)
    if not state or not state.position:
        return 0
    connector = connector_for(s)
    if direct:
        kind, ceiling = "discord", int(state.position)
        overlap = 3600000 << 22
    else:
        connector.validate_cursor(state.position)
        kind, ceiling, overlap = "offset", int(state.position.split(":")[1]), 100

    async def read(start, stop):
        tool = await discover_tool(client, s.tool)
        properties = tool.input_schema.get("properties", {})
        indexed = s.customer_mock and {"ids_only", "source_ids"} <= properties.keys()
        pos = start
        count = 0
        for _ in range(10):
            if pos >= stop:
                break
            cursor = str(pos) if direct else f"{s.provider}:{pos}"
            args = connector.arguments(cursor)
            if s.customer_mock:
                args["limit"] = min(100, stop - pos)
            if indexed:
                args["ids_only"] = True
            page = await call_tool(client, tool, args)
            rows, token, more = connector.parse_page(page, cursor)
            end = int(token if direct else token.split(":")[1])
            if end <= pos or (not more and end < stop):
                raise RangeUnavailable("source no longer covers the audit range")
            if s.customer_mock and end - pos != len(rows):
                raise MCPContractError("Skipped source positions")
            if indexed:
                rows = await missing_rows(s, store, client, tool, rows)
            events = [connector.event(row) for row in rows
                      if not direct or int(row["message"]["id"]) <= stop]
            missing = events
            if events and not indexed:
                known = await asyncio.to_thread(store.existing_mcp_events, s.scope,
                                                [e["event_id"] for e in events])
                missing = [e for e in events if e["event_id"] not in known]
            if missing:
                count += await asyncio.to_thread(store.save_repair, s.scope, missing)
            pos = end
        return count, pos

    return await run_window(s, store, s.scope, lane, kind, 1 if direct else 0, ceiling, overlap, read)
