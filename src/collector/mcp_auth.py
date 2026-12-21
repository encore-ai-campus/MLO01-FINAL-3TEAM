"""Load externally approved credentials. No interactive login inside a polling worker."""
import json
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import urlsplit

import httpx2

from .mcp_client import MCPContractError, validate_endpoint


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


async def access_token(source):
    if source.token_file:
        return Path(source.token_file).read_text(encoding="utf-8").strip()
    if not source.oauth_file:
        return None
    path = Path(source.oauth_file)
    data = json.loads(path.read_text(encoding="utf-8"))
    if (data.get("company") != source.company or data.get("connection") != source.connection
            or data.get("endpoint") != source.endpoint):
        raise MCPContractError("OAuth credentials do not match this connection")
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
    async with httpx2.AsyncClient(timeout=15, trust_env=False, follow_redirects=False) as http:
        response = await http.post(url, data=form)
        if response.status_code != 200:
            raise MCPContractError("OAuth refresh failed")
        result = response.json()
    ttl = result.get("expires_in")
    if (not _valid(result.get("access_token")) or type(ttl) is not int or ttl <= 0
            or str(result.get("token_type", "")).lower() != "bearer"
            or not _valid(result.get("refresh_token", data["refresh_token"]))):
        raise MCPContractError("unexpected OAuth response")
    data.update(access_token=result["access_token"], expires_at=int(time.time()) + ttl,
                refresh_token=result.get("refresh_token", data["refresh_token"]))
    _save(path, data)
    return data["access_token"]
