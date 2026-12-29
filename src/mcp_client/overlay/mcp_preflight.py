"""Validate mounted #419 configuration before cutover. Never initializes a cursor."""
import argparse
import asyncio
import json
import os
from pathlib import Path

from .capture_owner import bindings, preflight
from .mcp_client import call_tool, connect
from .mcp_discord_forms import ROOT_TOOL, TEAM, readonly
from .mcp_source import read_sources
from .spool import connect_db


async def inspect_discord(source):
    async with connect(source.endpoint) as client:
        await readonly(client, source.tool)
        tool = await readonly(client, ROOT_TOOL)
        result = await call_tool(client, tool, {})
        if tuple(result.get(k) for k in ("company", "guild", "parent")) != TEAM:
            raise ValueError("unexpected Discord source")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("/config/mcp-sources.json"))
    parser.add_argument("--discord-read", action="store_true")
    args = parser.parse_args()
    sources = read_sources(args.config)
    policy = json.loads(args.config.with_name("policy.json").read_text(encoding="utf-8"))
    leases = bindings(sources, policy)
    with connect_db() as db, db.transaction():
        preflight(db, os.environ["MCP_CHANNEL"])
    for source in sources:
        if args.discord_read:
            if not source.discord_forms:
                raise ValueError("Discord-only probe")
            asyncio.run(inspect_discord(source))
        lease = leases[source.scope]
        print(json.dumps({"source_key": lease.key, "approved_config": lease.approved,
                          "generation": lease.generation}))


if __name__ == "__main__":
    main()
