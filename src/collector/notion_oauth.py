"""Interactive Notion MCP authorization for the local Ticketz collector."""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import requests
from requests_oauthlib import OAuth2Session

from .mcp_auth import _save, _valid
from .mcp_client import MCPContractError
from .mcp_profiles import PROVIDERS


ISSUER = "https://mcp.notion.com"
REDIRECT_URI = "http://127.0.0.1:18766/callback"
RESOURCE = PROVIDERS["notion"]


def load_or_register_client(http, directory):
    path = directory / "client.json"
    if path.exists():
        registration = json.loads(path.read_text(encoding="utf-8"))
        if (registration.get("issuer") != ISSUER or registration.get("redirect_uri") != REDIRECT_URI
                or not _valid(registration.get("client_id"))):
            raise MCPContractError("invalid Notion client registration")
        return registration["client_id"]

    response = http.post(ISSUER + "/register", json={
        "client_name": "Ticketz", "redirect_uris": [REDIRECT_URI],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none",
    }, timeout=15, allow_redirects=False)
    if response.status_code not in (200, 201):
        raise MCPContractError("Notion registration failed")
    data = response.json()
    if not _valid(data.get("client_id")) or data.get("token_endpoint_auth_method", "none") != "none":
        raise MCPContractError("expected a public Notion client")
    _save(path, dict(issuer=ISSUER, redirect_uri=REDIRECT_URI, client_id=data["client_id"]))
    return data["client_id"]


def wait_for_callback(url, state):
    code = None
    deadline = time.monotonic() + 300

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # The callback query contains a single-use authorization code.

        def do_GET(self):
            nonlocal code
            uri = urlsplit(self.path)
            params = parse_qs(uri.query)
            states = params.get("state", [])
            if (self.headers.get("Host") != urlsplit(REDIRECT_URI).netloc
                    or uri.path != "/callback" or len(states) != 1
                    or not states[0].isascii() or not secrets.compare_digest(states[0], state)):
                self.send_error(400)
                return
            values = params.get("code", [])
            code = values[0] if len(values) == 1 and "error" not in params else ""
            self.send_response(200 if code else 400)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(b"Return to the Ticketz terminal to check authorization.")

    # Docker publishes this port only on the host loopback address.
    with HTTPServer(("0.0.0.0", 18766), Callback) as server:
        print("테스트 워크스페이스를 선택하고 5분 안에 승인하세요.", url, sep="\n", flush=True)
        while code is None and time.monotonic() < deadline:
            server.timeout = max(0, deadline - time.monotonic())
            server.handle_request()
    if not _valid(code):
        raise MCPContractError("Notion approval denied or timed out")
    return code


def authorize_notion(company, connection):
    directory = Path("/oauth/notion") / company / connection
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with requests.Session() as http:
        http.trust_env = False
        client_id = load_or_register_client(http, directory)
    with OAuth2Session(client_id, redirect_uri=REDIRECT_URI, scope=["default"], pkce="S256") as session:
        session.trust_env = False
        url, state = session.authorization_url(ISSUER + "/authorize", resource=RESOURCE)
        code = wait_for_callback(url, state)
        session.register_compliance_hook("access_token_request", disable_redirects)
        tokens = session.fetch_token(ISSUER + "/token", code=code, include_client_id=True,
                                     resource=RESOURCE, timeout=15)
    ttl = tokens.get("expires_in")
    if (type(ttl) is not int or ttl <= 0 or str(tokens.get("token_type")).lower() != "bearer"
            or not all(_valid(tokens.get(k)) for k in ("access_token", "refresh_token"))):
        raise MCPContractError("invalid Notion OAuth tokens")
    _save(directory / "token.json", dict(
        company=company, connection=connection, endpoint=RESOURCE, client_id=client_id,
        token_url=ISSUER + "/token", access_token=tokens["access_token"],
        refresh_token=tokens["refresh_token"], expires_at=int(time.time()) + ttl,
    ))
    print("Notion MCP 인증정보 저장 완료")


def disable_redirects(url, headers, kwargs):
    kwargs["allow_redirects"] = False
    return url, headers, kwargs
