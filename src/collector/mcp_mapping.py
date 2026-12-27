"""Offline, untrusted mapping proposals. Only Ticketz supplies Source, policy and gold data."""
from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields, replace
import json
import math
import re

from jsonschema.exceptions import SchemaError
from referencing.exceptions import Unresolvable

from .mcp_client import MCPContractError, validate_arguments
from .mcp_connector import connector_for, response_value
from .mcp_source import Source


def require(ok, reason):
    if not ok:
        raise MCPContractError(reason)


def unique_object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate_key")
    return obj


def check_tree(value, depth=0):
    require(depth <= 12, "too_deep")
    if isinstance(value, dict):
        for key, item in value.items():
            check_tree(key, depth + 1)
            check_tree(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            check_tree(item, depth + 1)
    elif isinstance(value, float):
        require(math.isfinite(value), "nonfinite")
    elif isinstance(value, str):
        value.encode("utf8")


def path_ok(path):
    return (isinstance(path, str) and 0 < len(path) <= 256 and path.count(".") < 12
            and all(part == part.strip() and re.fullmatch(r"[\w -]+", part)
                    for part in path.split(".")))


@dataclass(frozen=True)
class MappingPlan:
    tool: str
    fields: dict
    arguments: dict = field(default_factory=dict, repr=False)
    items_path: str = "items"
    next_cursor_path: str = "next_cursor"
    has_more_path: str | None = "has_more"
    cursor_argument: str | None = None

    @classmethod
    def from_source(cls, source):
        return cls(**{f.name: deepcopy(getattr(source, f.name)) for f in fields(cls)})

    @classmethod
    def from_json(cls, text):
        require(isinstance(text, str) and len(text) <= 32768 and len(text.encode()) <= 32768, "size")
        obj = json.loads(text, object_pairs_hook=unique_object)
        check_tree(obj)
        require(isinstance(obj, dict) and obj.keys() <= {f.name for f in fields(cls)}, "unknown_key")
        plan = cls(**obj)
        require(isinstance(plan.tool, str) and isinstance(plan.fields, dict)
                and isinstance(plan.arguments, dict), "invalid_type")
        paths = [plan.items_path, plan.next_cursor_path, *plan.fields.values()]
        if plan.has_more_path is not None:
            paths.append(plan.has_more_path)
        require(all(map(path_ok, paths)), "invalid_path")
        return plan


def canonical(obj):
    return json.dumps(obj, sort_keys=True, allow_nan=False)


@dataclass(frozen=True)
class ToolPolicy:
    """One approved VoC read operation per source. Never construct from a proposal."""
    source: Source = field(repr=False)
    input_schema: dict = field(repr=False)
    description: str = ""
    max_limit: int | None = None

    def __post_init__(self):
        object.__setattr__(self, "source", deepcopy(self.source))
        object.__setattr__(self, "input_schema", deepcopy(self.input_schema))

    def _candidate(self, source, plan, schema, read_only):
        require(canonical(asdict(source)) == canonical(asdict(self.source)) and plan.tool == source.tool,
                "unapproved_tool_or_scope")
        require(read_only is None or read_only is True, "writable_tool")
        require(canonical(schema) == canonical(self.input_schema), "schema_changed")
        require(not (source.discord_forms or source.gmail_legacy_mailbox), "native_route")
        # Dedicated providers depend on specific normalized keys and recovery algorithms.
        fixed = source.gmail_direct or source.notion_view or source.customer_mock or source.provider == "discord"
        if fixed:
            require(canonical(asdict(plan)) == canonical(asdict(MappingPlan.from_source(source))),
                    "fixed_contract")
        approved = deepcopy(source.arguments)
        if not fixed and self.max_limit is not None and "limit" in plan.arguments:
            limit = plan.arguments["limit"]
            require(type(limit) is int and 1 <= limit <= self.max_limit, "limit")
            approved["limit"] = limit
        require(canonical(plan.arguments) == canonical(approved), "argument_scope")
        require(plan.cursor_argument == source.cursor_argument, "cursor_argument")
        return replace(deepcopy(source), **asdict(plan))


@dataclass(frozen=True)
class Result:
    status: str
    reason: str
    count: int = 0
    candidate: Source | None = field(default=None, repr=False)


def convert(source, page, schema, read_only):
    connector = connector_for(source)
    if source.gmail_direct:
        from .mcp_gmail import message_event, parse_thread, validate_gmail
        validate_gmail(source)
        thread = page.get("id")
        require(read_only is True and isinstance(thread, str) and thread.strip(), "gmail_contract")
        validate_arguments(schema, {"threadId": thread, "messageFormat": "PLAIN_TEXT"})
        rows = parse_thread(page, thread)
        require(len(rows) <= 500, "large_thread")
        events = [message_event(connector, row) for row in rows]
    elif source.notion_view:
        from .mcp_notion import map_row, parse_view_page, view_settings
        require(read_only is True and {"conversation_id", "occurred_at"} <= source.fields.keys(),
                "notion_contract")
        data, size = view_settings(source)
        validate_arguments(schema, source.arguments)
        rows, cursor, more = parse_view_page(source, page, size, set())
        if more:
            validate_arguments(schema, {**source.arguments, "data": {**data, "start_cursor": cursor}})
        events = [map_row(connector, row)[2] for row in rows]
    else:
        position = source.initial_cursor or ""
        validate_arguments(schema, connector.arguments(position))
        rows, cursor, more = connector.parse_page(page, position)
        require(cursor != position, "repeated_cursor")
        if source.cursor_argument and cursor:
            validate_arguments(schema, connector.arguments(cursor))
        if source.has_more_path and source.cursor_argument:
            require(type(response_value(page, source.has_more_path)) is bool, "missing_flag")
        events = [connector.event(row) for row in rows]
    require(rows and len(rows) <= 500, "empty_or_large_sample")
    require(len({e["event_id"] for e in events}) == len(rows), "duplicate_id")
    for path in source.fields.values():
        require(any(response_value(row, path) is not None for row in rows), "missing_path")
    for row, event in zip(rows, events):
        require(row == event["raw"], "raw_changed")
        if "conversation_id" in source.fields:
            require(event["context"]["mapped"].get("conversation_id"), "conversation_lost")
    return events


def dry_run(source, policy, proposal, sample, *, schema, read_only=None, expected=None):
    """Validate one synthetic page. Never return payloads, credentials or an unapproved Source."""
    try:
        plan = MappingPlan.from_json(proposal)
        candidate = policy._candidate(source, plan, schema, read_only)
        require(isinstance(sample, dict), "sample_type")
        page = deepcopy(sample)
        events = convert(candidate, page, schema, read_only)
        require(page == sample, "sample_changed")
        actual = [{key: e["context"][key] for key in ("external_id", "external_sender", "mapped")}
                  for e in events]
        if expected is not None:
            require(canonical(actual) == canonical(expected), "gold_mismatch")
        if (plan.fields["id"] != source.fields["id"] or
                plan.fields.get("sender") != source.fields.get("sender") or
                plan.fields.get("conversation_id") != source.fields.get("conversation_id") or
                (plan.items_path, plan.next_cursor_path, plan.has_more_path) !=
                (source.items_path, source.next_cursor_path, source.has_more_path)):
            return Result("REVIEW_REQUIRED", "identity_or_pagination", len(events))
        if expected is None:
            return Result("REVIEW_REQUIRED", "missing_gold", len(events))
        return Result("VALID", "matched", len(events), candidate)
    except MCPContractError as error:
        return Result("INVALID", str(error))
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError, SchemaError, Unresolvable):
        return Result("INVALID", "invalid_json_or_contract")
