"""Read reply routing fields that Google's MCP get_thread does not expose."""
import asyncio

import httpx2

from .mcp_auth import connection_token
from .mcp_client import MCPContractError


FIELDS = ("Message-ID", "References", "In-Reply-To", "Reply-To")


async def attach_headers(source, pending, *, check_enabled=None):
    if not pending:
        return
    token = await connection_token(source)
    async with httpx2.AsyncClient(timeout=15, follow_redirects=False, trust_env=False,
                                  headers={"Authorization": f"Bearer {token}"}) as http:
        for event in pending:
            if check_enabled:
                await asyncio.to_thread(check_enabled)
            raw = event["raw"]
            response = await http.get(
                "https://gmail.googleapis.com/gmail/v1/users/me/messages/" + raw["id"],
                params={"format": "metadata", "metadataHeaders": list(FIELDS),
                        "fields": "id,threadId,payload(headers)"})
            response.raise_for_status()
            data = response.json()
            if data.get("id") != raw["id"] or data.get("threadId") != raw["threadId"]:
                raise MCPContractError("Gmail reply metadata identity mismatch")
            # Keep duplicates for the backend's fail-closed address validation.
            headers = data.get("payload", {}).get("headers", [])
            raw["payload"]["headers"].extend(
                h for h in headers if h["name"].lower() in {f.lower() for f in FIELDS})
