"""Load externally approved credentials. No interactive login inside a polling worker."""
import asyncio
import json
from contextlib import contextmanager
from datetime import timezone
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import urlsplit

import httpx2

from .mcp_client import MCPContractError, validate_endpoint
from .mcp_profiles import PROVIDERS

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
NOTION_TOKEN_URL = "https://mcp.notion.com/token"


class NotionReauthorizationRequired(MCPContractError):
    """The operator must run notion-oauth again."""


@contextmanager
def notion_lock(path):
    # Linux collector container. Lock a stable sibling because _save replaces the file.
    import fcntl

    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _save(path, credentials):
    # Keep rotated refresh tokens together with the new access token.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as out:
        temporary = Path(out.name)
        try:
            json.dump(credentials, out)
            out.flush()
            os.fsync(out.fileno())
        except Exception:
            out.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _valid(value):
    return isinstance(value, str) and bool(value) and not any(c.isspace() for c in value)


def save_gmail_oauth(path, creds, company, connection):
    if (creds.token_uri != GOOGLE_TOKEN_URL or not creds.expiry
            or not all(_valid(v) for v in (creds.token, creds.refresh_token, creds.client_id,
                                           creds.client_secret, company, connection))):
        raise MCPContractError("Gmail offline authorization required")
    expiry = creds.expiry
    if expiry.tzinfo is None:  # google-auth returns a naive UTC datetime.
        expiry = expiry.replace(tzinfo=timezone.utc)
    _save(path, {
        "company": company, "connection": connection, "endpoint": PROVIDERS["gmail"],
        "token_url": GOOGLE_TOKEN_URL, "client_id": creds.client_id,
        "client_secret": creds.client_secret, "access_token": creds.token,
        "refresh_token": creds.refresh_token, "expires_at": int(expiry.timestamp()),
    })


async def connection_token(source):
    token = await access_token(source)
    if source.gmail_legacy_mailbox:
        # Verify the very token used for MCP. A recipient alias cannot identify its owner.
        async with httpx2.AsyncClient(timeout=15, trust_env=False, follow_redirects=False) as http:
            response = await http.get("https://gmail.googleapis.com/gmail/v1/users/me/profile",
                                      headers={"Authorization": f"Bearer {token}"})
            response.raise_for_status()
            if response.json().get("emailAddress", "").casefold() != source.gmail_legacy_mailbox:
                raise MCPContractError("Gmail OAuth mailbox mismatch")
    return token


async def access_token(source):
    if source.token_file:
        return Path(source.token_file).read_text(encoding="utf-8").strip()
    if not source.oauth_file:
        return None
    path = Path(source.oauth_file)
    if source.endpoint == PROVIDERS["notion"]:
        for _ in range(200):
            try:
                with notion_lock(path):
                    return await refresh_if_needed(source, path)
            except BlockingIOError:
                await asyncio.sleep(0.1)
        raise MCPContractError("Notion OAuth connection busy")
    return await refresh_if_needed(source, path)


async def refresh_if_needed(source, path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if (data.get("company") != source.company or data.get("connection") != source.connection
            or data.get("endpoint") != source.endpoint):
        raise MCPContractError("OAuth credentials do not match this connection")
    if source.endpoint == PROVIDERS["gmail"] and data.get("token_url") != GOOGLE_TOKEN_URL:
        raise MCPContractError("unexpected Gmail refresh endpoint")
    notion = source.endpoint == PROVIDERS["notion"]
    if notion:
        if data.get("token_url") != NOTION_TOKEN_URL or "client_secret" in data:
            raise MCPContractError("unexpected Notion OAuth configuration")
        if data.get("reauthorize"):
            raise NotionReauthorizationRequired()
    if data.get("expires_at", 0) > time.time() + 60 and _valid(data.get("access_token")):
        return data["access_token"]
    url = data["token_url"]
    validate_endpoint(url)
    if urlsplit(url).scheme != "https" or not all(_valid(data.get(k)) for k in ("refresh_token", "client_id")):
        raise MCPContractError("invalid OAuth refresh configuration")
    form = {"grant_type": "refresh_token", "refresh_token": data["refresh_token"],
            "client_id": data["client_id"]}
    if "client_secret" in data:
        form["client_secret"] = data["client_secret"]
    if notion:
        form["resource"] = source.endpoint
    async with httpx2.AsyncClient(timeout=15, trust_env=False, follow_redirects=False) as http:
        response = await http.post(url, data=form)
        if response.status_code != 200:
            if notion and response.status_code in (400, 401) and response.json().get("error") == "invalid_grant":
                for key in ("access_token", "refresh_token", "expires_at"):
                    data.pop(key, None)
                _save(path, dict(data, reauthorize=True))
                raise NotionReauthorizationRequired()
            raise MCPContractError("OAuth refresh failed")
        result = response.json()
    ttl = result.get("expires_in")
    if notion and (not _valid(result.get("refresh_token")) or result["refresh_token"] == data["refresh_token"]):
        raise MCPContractError("missing Notion token rotation")
    if (not _valid(result.get("access_token")) or type(ttl) is not int or ttl <= 0
            or str(result.get("token_type", "")).lower() != "bearer"
            or not _valid(result.get("refresh_token", data["refresh_token"]))):
        raise MCPContractError("unexpected OAuth response")
    data.update(access_token=result["access_token"], expires_at=int(time.time()) + ttl,
                refresh_token=result.get("refresh_token", data["refresh_token"]))
    _save(path, data)
    return data["access_token"]
