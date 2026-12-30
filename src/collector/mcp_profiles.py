"""Supported providers for the shared Ticketz MCP client."""

from pathlib import Path
from urllib.parse import urlsplit

from .mcp_client import MCPContractError, connect, listed_tools, validate_endpoint


PROVIDERS = {
    "gmail": "https://gmailmcp.googleapis.com/mcp/v1self",
    "discord": None,  # Operator-managed Discord bot MCP server.
    "notion": "https://mcp.notion.com/mcp",
    "zendesk": None,  # URL from Zendesk Bridge's external AI connection.
    "slack": "https://mcp.slack.com/mcp",
    "intercom": "https://mcp.intercom.com/mcp",
    "hubspot": "https://mcp.hubspot.com",
    "linear": "https://mcp.linear.app/mcp",
}


DIRECT = "DIRECT"
CUSTOMER_MCP = "CUSTOMER_MCP"

# Local contracts for simulated external channels, not vendor API schemas.
DIRECT_MOCKS = {
    "gmail": ("search_mail", "messages", "body", "from.id", "created_at"),
    "discord": ("read_messages", "items", "content", "author.id", "timestamp"),
    "notion": ("list_feedback", "data.pages", "text", "creator.id", "created_time"),
}


def validate_mock_provider(mode, provider):
    if mode == CUSTOMER_MCP and provider == "website":
        return
    if mode not in (DIRECT, CUSTOMER_MCP) or provider not in DIRECT_MOCKS:
        raise MCPContractError("unsupported mock channel")


def mock_settings(mode, provider):
    validate_mock_provider(mode, provider)
    if mode == CUSTOMER_MCP:
        return dict(tool="collect_voc", arguments={"channel": provider}, cursor_argument="cursor",
                    fields={"id": "source_id", "body": "body", "occurred_at": "collected_at"})
    tool, items, body, sender, timestamp = DIRECT_MOCKS[provider]
    prefix = "data." if provider == "notion" else ""
    return dict(tool=tool, cursor_argument="cursor", items_path=items,
                next_cursor_path=prefix + "next_cursor", has_more_path=prefix + "has_more",
                fields={"id": "id", "body": body, "sender": sender, "occurred_at": timestamp})


def provider_endpoint(provider, endpoint, *, mock=False, connection_type=DIRECT):
    if connection_type not in (DIRECT, CUSTOMER_MCP):
        raise MCPContractError("unknown MCP connection type")
    direct = connection_type == DIRECT
    if direct and (not isinstance(provider, str) or provider not in PROVIDERS):
        raise MCPContractError("unknown MCP provider")
    if mock:
        validate_mock_provider(connection_type, provider)
        path = f"/{provider}/mcp" if direct else "/mcp"
        port = 8788 if direct else 8787
        endpoint = endpoint or f"http://127.0.0.1:{port}{path}"
        url = urlsplit(endpoint)
        if url.hostname not in {"localhost", "127.0.0.1", "::1"} or url.path != path:
            raise MCPContractError("unexpected mock MCP endpoint")
    elif direct and endpoint is None:
        endpoint = PROVIDERS[provider]
    if direct and not mock and provider == "gmail" and endpoint != PROVIDERS["gmail"]:
        raise MCPContractError("Gmail collection requires the read-only MCP endpoint")
    if not isinstance(endpoint, str) or not endpoint:
        raise MCPContractError("MCP endpoint is required for this connection")
    validate_endpoint(endpoint)
    return endpoint


async def probe_provider(provider, *, endpoint=None, token_file=None, mock=False, connection_type=DIRECT):
    """Inspect the provider's advertised tools without reading or writing any VoC."""
    url = provider_endpoint(provider, endpoint, mock=mock, connection_type=connection_type)
    if mock and token_file:
        raise MCPContractError("mock MCP sources do not use credentials")
    token = Path(token_file).read_text(encoding="utf-8").strip() if token_file else None
    async with connect(url, token=token) as client:
        async for tool in listed_tools(client):
            hint = tool.annotations.read_only_hint if tool.annotations else None
            label = {True: "read-only", False: "writable", None: "not declared"}[hint]
            print(f"{tool.name} [{label}]", flush=True)
