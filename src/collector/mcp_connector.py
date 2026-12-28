"""Connector contract for a configured read-only tool. No credentials, I/O or DB access."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from typing import TYPE_CHECKING

from .events import make_event
from .mcp_client import MCPContractError

if TYPE_CHECKING:
    from .mcp_source import Source


FIELDS = {"id", "body", "sender", "title", "sender_name", "occurred_at", "conversation_id"}
REQUIRED_FIELDS = {"id", "body", "sender"}


def valid_path(path):
    return isinstance(path, str) and all(part.strip() for part in path.split("."))


def response_value(data, path):
    # Prefer an exact property name to keep legacy, literal field mappings working.
    if isinstance(data, dict) and path in data:
        return data[path]
    for key in path.split("."):
        if not isinstance(data, dict) or key not in data:
            return None
        data = data[key]
    return data


def source_message_id(source, external_id):
    return sha256(json.dumps([source.stream, external_id], ensure_ascii=True).encode()).hexdigest()


def mapped_event(source, item):
    if not isinstance(item, dict):
        raise MCPContractError("MCP page items must be objects")
    mapped = {}
    for name, key in source.fields.items():
        value = response_value(item, key)
        if name in {"id", "sender", "conversation_id"} and type(value) is int:
            value = str(value)
        if value is None and name not in REQUIRED_FIELDS:
            continue
        if not isinstance(value, str) or not value.strip() or chr(0) in value:
            raise MCPContractError(f"invalid MCP field: {name}")
        mapped[name] = value if name in {"id", "sender", "conversation_id"} else value.strip()

    if "occurred_at" in mapped:
        try:
            occurred_at = datetime.fromisoformat(mapped["occurred_at"])
            if occurred_at.utcoffset() is None:
                raise ValueError
            mapped["occurred_at"] = occurred_at.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError):
            raise MCPContractError("MCP occurred_at must include a time zone") from None

    if source.customer_mock and item.get("channel") != source.provider:
        raise MCPContractError("unexpected channel in mock VoC response")

    external_id = mapped.pop("id")
    safe_id = source_message_id(source, external_id)
    external_sender = mapped.pop("sender", None)
    sender = external_sender if external_sender is not None else f"fixture-{source.provider}"
    mapped["sender"] = f"{source.connection}:{sender}"
    return make_event(
        "mcp", source.connection, safe_id, "mcp_tool", item, company=source.company,
        stream_id=source.stream, external_id=external_id, external_sender=external_sender,
        connection_type=source.connection_type, tool=source.tool, mapping_version=source.mapping_version, mapped=mapped,
        **({"provider": source.provider} if source.provider is not None else {}),
    )


@dataclass(frozen=True)
class Connector:
    """Default JSON connector. Override request or response handling for a specific contract."""

    source: "Source"

    def status_request(self):
        """Return an optional tool name and arguments for a cheap position check."""
        return None

    def at_latest(self, info, position):
        return False

    def arguments(self, position):
        args = dict(self.source.arguments)
        if self.source.cursor_argument and position:
            args[self.source.cursor_argument] = position
        return args

    def parse_page(self, page, position):
        source = self.source
        items = response_value(page, source.items_path)
        next_cursor = response_value(page, source.next_cursor_path)
        has_more = (response_value(page, source.has_more_path)
                    if source.has_more_path is not None else None)
        if has_more is None:
            # For providers without an explicit flag, an empty response may echo the checkpoint.
            has_more = (source.has_more_path is None and next_cursor is not None
                        and (next_cursor != position or bool(items)))
        if not isinstance(items, list) or len(items) > 500 or type(has_more) is not bool:
            raise MCPContractError("invalid or oversized MCP VoC page")
        if next_cursor is not None and (not isinstance(next_cursor, str) or not next_cursor.strip()):
            raise MCPContractError("invalid MCP data cursor")
        if source.cursor_argument is None and (has_more or next_cursor is not None):
            raise MCPContractError("snapshot MCP tool returned a paginated result")
        if source.cursor_argument and (items or has_more) and next_cursor is None:
            raise MCPContractError("MCP page is missing its durable continuation cursor")
        return items, next_cursor, has_more

    def event(self, item):
        return mapped_event(self.source, item)


class CustomerMockConnector(Connector):
    """Only the #311 fixture promises channel-qualified cursors and records."""

    def status_request(self):
        return "get_cursor", {"channel": self.source.provider}

    def validate_cursor(self, cursor):
        if not isinstance(cursor, str) or not cursor.startswith(self.source.provider + ":"):
            raise MCPContractError("unexpected channel in mock cursor")
        offset = cursor.split(":", 1)[1]
        if not offset.isascii() or not offset.isdecimal():
            raise MCPContractError("invalid mock cursor offset")

    def at_latest(self, info, position):
        if info.get("channel") != self.source.provider:
            raise MCPContractError("invalid customer cursor response")
        self.validate_cursor(info.get("latest_cursor"))
        if position:
            self.validate_cursor(position)
        return position == info["latest_cursor"]

    def parse_page(self, page, position):
        items, cursor, more = super().parse_page(page, position)
        self.validate_cursor(cursor)
        return items, cursor, more


def connector_for(source):
    return CustomerMockConnector(source) if source.customer_mock else Connector(source)
