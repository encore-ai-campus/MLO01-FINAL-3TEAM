import argparse
import asyncio
import sys
from datetime import datetime, timezone
import json
from pathlib import Path
from .events import ROOT, status
from .pipeline import init, migrate_capture, publish_spool, run_db
from .sources import run_discord, run_gmail
from . import postgres_queue


def health(role):
    try:
        row = json.loads((ROOT / "status" / (role + ".json")).read_text())
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row["at"])
        return row["state"] == "ready" and age.total_seconds() < 150
    except (OSError, KeyError, ValueError):
        return False


def authorize_gmail():
    from google_auth_oauthlib.flow import InstalledAppFlow
    from infra.channel_probe.artifacts import write_json

    base = Path("/oauth")
    flow = InstalledAppFlow.from_client_secrets_file(
        str(base / "credentials.json"), ["https://www.googleapis.com/auth/gmail.readonly"],
        autogenerate_code_verifier=True)
    creds = flow.run_local_server(host="127.0.0.1", bind_addr="0.0.0.0", port=18765,
                                  open_browser=False, timeout_seconds=300, prompt="consent",
                                  authorization_prompt_message="호스트 브라우저에서 승인하세요.\n{url}")
    write_json(base / "token.json", json.loads(creds.to_json()))
    print("Gmail 읽기 전용 token.json 저장 완료")


def main():
    parser = argparse.ArgumentParser(description="Encore VOC collection pipeline")
    parser.add_argument("role", choices=["discord","gmail","mcp","mcp-probe","init","publish","db","init-postgres","postgres-queue","gmail-oauth","capture-migrate","health"])
    parser.add_argument("source", nargs="?", choices=["discord","gmail"])
    parser.add_argument("--mcp-config", type=Path)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--connection-type", choices=["DIRECT", "CUSTOMER_MCP"], default="DIRECT")
    parser.add_argument("--provider")
    parser.add_argument("--endpoint")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--mock", action="store_true")
    args = parser.parse_args()
    role = args.role
    if role == "mcp-probe" and (args.connection_type == "DIRECT" or args.mock) and not args.provider:
        parser.error("mcp-probe requires --provider")
    if role == "health":
        if args.source is None:
            parser.error("health requires discord or gmail")
        raise SystemExit(0 if health(args.source) else 1)
    try:
        if role == "discord":
            asyncio.run(run_discord())
        elif role == "mcp":
            from .mcp_source import run_mcp

            asyncio.run(run_mcp(args.mcp_config, once=args.once))
        elif role == "mcp-probe":
            from .mcp_profiles import probe_provider

            asyncio.run(probe_provider(
                args.provider, connection_type=args.connection_type, endpoint=args.endpoint, token_file=args.token_file, mock=args.mock,
            ))
        else:
            {"gmail": run_gmail, "gmail-oauth": authorize_gmail,
             "init": init, "init-postgres": postgres_queue.initialize, "postgres-queue": postgres_queue.run,
             "capture-migrate": migrate_capture, "publish": publish_spool, "db": run_db}[role]()
    except Exception as exc:
        if role in ("discord","gmail"):
            status(role,"error",error=type(exc).__name__)
        # HTTP errors can contain message IDs or tokens. Log only the exception class.
        print(f"{role} stopped: {type(exc).__name__}",file=sys.stderr,flush=True)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
