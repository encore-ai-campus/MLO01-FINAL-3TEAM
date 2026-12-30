"""Ticketz access to approved tools on a remote MCP endpoint."""

import json
import ssl
from contextlib import asynccontextmanager
from types import MappingProxyType
from urllib.parse import urlsplit

import httpx2
from jsonschema import ValidationError, validate
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from referencing import Registry


REPLY_TOOLS = MappingProxyType({
    "gmail": "reply",
    "notion_gmail": "send_message",
    "discord": "send_voc_reply",
})


class MCPContractError(ValueError):
    """A payload-free configuration or tool-contract error."""


def validate_endpoint(endpoint):
    url = urlsplit(endpoint)
    local = url.hostname in {"localhost", "127.0.0.1", "::1"}
    if (not url.hostname or (url.scheme != "https" and not (local and url.scheme == "http"))
            or url.username is not None or url.password is not None or url.query or url.fragment):
        raise MCPContractError("MCP endpoint must use HTTPS or loopback HTTP")


class MCPThrottle(Exception):
    def __init__(self, quota, retry):
        super().__init__("quota" if quota else "rate_limit")
        self.quota = quota
        self.retry = retry


async def check_limit(response):
    # The SDK replaces non-JSON-RPC HTTP failures with a generic MCPError.
    if response.status_code != 429 or response.request.method != "POST":
        return
    value = response.headers.get("Retry-After", "")
    retry = int(value) if value.isdecimal() and len(value) <= 9 else 60
    quota = False
    if "application/json" in response.headers.get("content-type", "").lower():
        await response.aread()
        try:
            error = response.json().get("error", {})
            quota = (error.get("status") == "RESOURCE_EXHAUSTED"
                     or "quota" in str(error.get("message", "")).lower())
        except (ValueError, AttributeError):
            pass
    raise MCPThrottle(quota, retry)


@asynccontextmanager
async def connect(endpoint, *, token=None, timeout=15.0, tls_context=None):
    validate_endpoint(endpoint)
    if tls_context is not None and (not isinstance(tls_context, ssl.SSLContext)
                                    or tls_context.verify_mode != ssl.CERT_REQUIRED or not tls_context.check_hostname):
        raise MCPContractError("MCP requires certificate and hostname verification")
    headers = {}
    if token is not None:
        if urlsplit(endpoint).scheme != "https" or not token or any(char.isspace() for char in token):
            raise MCPContractError("invalid MCP Bearer authentication configuration")
        headers["Authorization"] = f"Bearer {token}"

    async with httpx2.AsyncClient(headers=headers, timeout=timeout, trust_env=False,
                                 verify=tls_context if tls_context is not None else True) as http:
        http.event_hooks["response"].append(check_limit)
        transport = streamable_http_client(endpoint, http_client=http)
        async with Client(transport, read_timeout_seconds=timeout, cache=None) as client:
            yield client


async def listed_tools(client):
    cursor = None
    seen = set()
    for _ in range(20):
        page = await client.list_tools(cursor=cursor)
        for tool in page.tools:
            yield tool
        cursor = page.next_cursor
        if cursor is None:
            return
        if cursor in seen:
            raise MCPContractError("MCP tool discovery cursor repeated")
        seen.add(cursor)
    raise MCPContractError("MCP tool discovery page limit exceeded")


def require_collection_tool(tool):
    if (tool.name in REPLY_TOOLS.values() or tool.name == "notion-create-comment"
            or (tool.annotations and tool.annotations.read_only_hint is False)):
        raise MCPContractError("configured MCP tool is marked as writable or reserved for replies")


async def discover_tool(client, name):
    async for tool in listed_tools(client):
        if tool.name == name:
            require_collection_tool(tool)
            return tool
    raise MCPContractError("configured MCP tool was not found")


def validate_arguments(schema, arguments):
    try:
        validate(arguments, schema, registry=Registry())
    except ValidationError:
        raise MCPContractError("MCP arguments do not match the tool input schema") from None


async def call_tool(client, tool, arguments):
    require_collection_tool(tool)
    validate_arguments(tool.input_schema, arguments)
    return tool_payload(await client.call_tool(tool.name, arguments))


def tool_payload(result):
    if result.is_error:
        raise MCPContractError("MCP tool returned an error")
    if isinstance(result.structured_content, dict):
        return result.structured_content
    if result.structured_content is None and len(result.content) == 1 and result.content[0].type == "text":
        try:
            payload = json.loads(result.content[0].text)
        except ValueError:
            pass
        else:
            if isinstance(payload, dict):
                return payload
    raise MCPContractError("MCP tool did not return a JSON object")
