"""Run only inside a disposable, network-disabled Linux container."""
import asyncio
from datetime import datetime, timedelta, timezone
from dataclasses import replace
import json
import os
from pathlib import Path
import secrets
import ssl
import subprocess
from unittest.mock import Mock, patch

import httpx2
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from apps.tickets import reply_grants
from collector import mcp_discord_forms, mcp_reply, mcp_tls
from collector.mcp_client import MCPContractError, connect, listed_tools
from collector.test_mcp_reply import COMPANY, GUILD, PARENT, DiscordExecution, probe


def issue(folder, name):
    folder.mkdir(parents=True)
    now = datetime.now(timezone.utc)
    ca = ec.generate_private_key(ec.SECP256R1())
    key = ec.generate_private_key(ec.SECP256R1())
    issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name + " lab CA")])
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    pem = serialization.Encoding.PEM
    builder = (x509.CertificateBuilder().issuer_name(issuer).not_valid_before(now - timedelta(minutes=1))
               .not_valid_after(now + timedelta(hours=1)))
    root = (builder.serial_number(x509.random_serial_number()).subject_name(issuer).public_key(ca.public_key())
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True).sign(ca, hashes.SHA256()))
    leaf = (builder.serial_number(x509.random_serial_number()).subject_name(subject).public_key(key.public_key())
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False).sign(ca, hashes.SHA256()))
    (folder / "tls.crt").write_bytes(leaf.public_bytes(pem))
    (folder / "tls.key").write_bytes(key.private_bytes(pem, serialization.PrivateFormat.PKCS8,
                                                        serialization.NoEncryption()))
    (folder / "ca.crt").write_bytes(root.public_bytes(pem))


async def check(case):
    endpoint = "https://discord-reply-mcp:8443/mcp"
    token = secrets.token_urlsafe(32)
    reply_grants.SECRET_DIR.mkdir(parents=True)
    Path("/run/secrets/discord_mcp_reply_token").write_text(token)
    ca = Path("/run/secrets/discord-reply-ca")
    ca.mkdir()
    (ca / "ca.crt").write_bytes(Path("/reply-tls/ca.crt").read_bytes())
    os.environ.update(DISCORD_MCP_NAMESPACE="reply-lab", DISCORD_MCP_REPLY_COMPANY_ID=case.company,
                      DISCORD_MCP_REPLY_CA_FILE=str(ca / "ca.crt"))
    assert reply_grants.configured_provider("discord") is None
    account = dict(source_company_id=COMPANY, parent_id=PARENT, endpoint=endpoint, token=token)
    (reply_grants.SECRET_DIR / (case.company + ".json")).write_text(json.dumps(
        dict(company_id=case.company, discord={GUILD: account})))
    source = dict(company_id=case.company, connection_id=GUILD, source_kind="discord", source_company_id=COMPANY,
                  team_discord_ticket=True, matches_form_thread=True, intake_channel_id=PARENT)
    grant = reply_grants.build_grant("discord", source)
    servers = []
    server_class = uvicorn.Server

    def start(config):
        server = server_class(config)
        servers.append(server)
        return server

    with patch.object(uvicorn, "Server", start):
        task = asyncio.create_task(mcp_discord_forms.serve_forms(case.forms, Mock()))
        await asyncio.sleep(0)
    try:
        async with httpx2.AsyncClient(verify=ssl.create_default_context(cafile=str(ca / "ca.crt")),
                                     trust_env=False) as client:
            for _ in range(60):
                if task.done():
                    task.result()
                try:
                    if (await client.post(endpoint)).status_code == 401:
                        break
                except httpx2.ConnectError:
                    pass
                await asyncio.sleep(.1)
            else:
                raise AssertionError("proxy or gateway not ready")
            assert (await client.post(endpoint, headers={"Authorization": "Bearer incorrect"})).status_code == 401
            assert (await client.get(endpoint + "/other")).status_code == 404
        async with httpx2.AsyncClient(verify=ssl.create_default_context(cafile="/tls/ca.crt"),
                                     trust_env=False) as client:
            try:
                await client.post(endpoint)
            except httpx2.ConnectError as exc:
                assert "CERTIFICATE_VERIFY_FAILED" in str(exc)
            else:
                raise AssertionError("collector CA trusted by reply proxy")
        print("PASS TLS isolation, missing and incorrect tokens, path restriction")
        async with connect(mcp_tls.form_url(), tls_context=mcp_tls.verification(mcp_tls.form_url())) as client:
            assert {t.name async for t in listed_tools(client)} == {"list_voc_form_intakes", "list_voc_thread_messages"}
        async with connect(endpoint, token=token, tls_context=ssl.create_default_context(
                cafile=str(ca / "ca.crt"))) as client:
            assert [t.name async for t in listed_tools(client)] == ["send_voc_reply"]
        try:
            await probe(replace(grant, endpoint="https://other.invalid/mcp"))
        except MCPContractError:
            pass
        else:
            raise AssertionError("unexpected reply hostname accepted")
        assert (await probe(grant)).name == "send_voc_reply"
        case.http.send_message.assert_not_awaited()
        result = await mcp_reply.discord_reply(grant, company=case.company, connection=GUILD, source_company=COMPANY,
            parent_id=PARENT, thread_id="101", requester_id="2002", message_id="1002",
            ticket_message_id=case.args["ticket_message_id"])
        assert result == "1003"
        case.http.send_message.assert_awaited_once()
        assert case.http.send_message.await_args.kwargs["params"].payload["message_reference"]["message_id"] == "1002"
        print("PASS separate collection mTLS, reply discovery, one mock reply to original message")
    finally:
        for server in servers:
            server.should_exit = True
        await asyncio.wait_for(task, timeout=5)


if __name__ == "__main__":
    assert set(os.listdir("/sys/class/net")) == {"lo"} and not Path("/run/secrets").exists()
    issue(Path("/reply-tls"), "discord-reply-mcp")
    issue(Path("/tls"), "discord-forms-mcp.reply-lab.svc")
    fixture = DiscordExecution()
    fixture.setUp()
    Path("/data").mkdir()
    os.chown("/data", 10001, 10001)
    proxy = subprocess.Popen(["caddy", "run", "--config", "/lab/component/Caddyfile"],
                             env=dict(os.environ, XDG_DATA_HOME="/data"), user=10001, group=10001)
    try:
        asyncio.run(check(fixture))
    finally:
        proxy.terminate()
        proxy.wait(timeout=5)
