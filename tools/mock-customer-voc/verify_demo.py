"""Compare the running demo's single MCP connection with the local SQLite file."""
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


async def verify():
    path = Path(os.getenv("MOCK_CUSTOMER_DB", Path(__file__).with_name("customer.sqlite3")))
    url = "http://127.0.0.1:8787/mcp"
    print(f"SQLite: {path.resolve()}\nMCP: {url}")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        async with streamable_http_client(url) as (reader, writer, _):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                total = 0
                print("Channel  SQLite  MCP  Matched  End replay  Last ID")
                for channel in CHANNELS:
                    expected = [dict(row) for row in db.execute(
                        "SELECT source_id, channel, collected_at, body FROM voc "
                        "WHERE channel=? ORDER BY seq", (channel,)
                    )]
                    status = await call(client, "get_cursor", channel=channel)
                    cursor = status["initial_cursor"]
                    records = []
                    for _ in range(5):
                        page = await call(client, "collect_voc", channel=channel, cursor=cursor, limit=10)
                        records.extend(page["items"])
                        cursor = page["next_cursor"]
                    tail = await call(client, "collect_voc", channel=channel, cursor=cursor)
                    if len(expected) != 50 or records != expected or status["total_count"] != 50:
                        raise ValueError(f"{channel}: expected 50 matching records")
                    if cursor != status["latest_cursor"] or tail != {
                        "items": [], "next_cursor": cursor, "has_more": False,
                    }:
                        raise ValueError(f"{channel}: invalid end cursor")
                    total += len(records)
                    print(f"{channel:8} {len(expected):6} {len(records):4} {len(records):8} "
                          f"{len(tail['items']):11}  {records[-1]['source_id']}")
                print(f"PASS: {total} records matched in one MCP ClientSession")


if __name__ == "__main__":
    asyncio.run(verify())
