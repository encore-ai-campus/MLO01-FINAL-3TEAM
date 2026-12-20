"""Compare the running demo's single MCP connection with the local SQLite file."""
import argparse
import asyncio
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from collector import CHANNELS


async def call(client, name, **arguments):
    response = await client.call_tool(name, arguments)
    if response.isError or response.structuredContent is None:
        raise RuntimeError(response.content)
    return response.structuredContent


async def verify(mode="legacy"):
    website = mode == "website"
    channels = ("website",) if website else CHANNELS
    blocked = CHANNELS if website else ("website",)
    count = 3 if website else 50
    limit = 2 if website else 10
    path = Path(os.getenv("MOCK_CUSTOMER_DB", Path(__file__).with_name("customer.sqlite3")))
    url = "http://127.0.0.1:8787/mcp"
    print(f"SQLite: {path.resolve()}\nMCP: {url}")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        async with streamable_http_client(url) as (reader, writer, _):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                for tool in ("get_cursor", "collect_voc"):
                    for denied in (*blocked, "unregistered"):
                        result = await client.call_tool(tool, {"channel": denied})
                        if not result.isError:
                            raise ValueError(f"{tool} exposed {denied} in {mode} mode")
                print(f"PASS: {mode} mode, both tools rejected out-of-scope channels")
                total = 0
                print("Channel  SQLite  MCP  Matched  End replay  Last ID")
                for channel in channels:
                    expected = [dict(row) for row in db.execute(
                        "SELECT source_id, channel, collected_at, body FROM voc "
                        "WHERE channel=? ORDER BY seq", (channel,)
                    )]
                    status = await call(client, "get_cursor", channel=channel)
                    cursor = status["initial_cursor"]
                    records = []
                    for offset in range(0, count, limit):
                        page = await call(client, "collect_voc", channel=channel, cursor=cursor, limit=limit)
                        if page["has_more"] != (offset + limit < count):
                            raise ValueError(f"{channel}: incorrect page boundary")
                        records.extend(page["items"])
                        cursor = page["next_cursor"]
                    tail = await call(client, "collect_voc", channel=channel, cursor=cursor)
                    if len(expected) != count or records != expected or status["total_count"] != count:
                        raise ValueError(f"{channel}: expected {count} matching records")
                    if cursor != status["latest_cursor"] or tail != {
                        "items": [], "next_cursor": cursor, "has_more": False,
                    }:
                        raise ValueError(f"{channel}: invalid end cursor")
                    total += len(records)
                    print(f"{channel:8} {len(expected):6} {len(records):4} {len(records):8} "
                          f"{len(tail['items']):11}  {records[-1]['source_id']}")
                print(f"PASS: {total} records matched in one MCP ClientSession")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("legacy", "website"), default="legacy")
    asyncio.run(verify(parser.parse_args().mode))
