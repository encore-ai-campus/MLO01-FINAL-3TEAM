"""Synthetic fixtures and storage-based measurements."""
import json
from base64 import urlsafe_b64encode
from functools import lru_cache
from hashlib import sha256
from math import ceil
from uuid import UUID

from .events import COMPANY, event_id, make_event

SIZES = (100, 1000, 5000, 40000, 100000, 300000)
MODES = ("kafka", "postgres")
BODIES = ("배송 상태를 알려주세요.", "결제 내역을 확인해 주세요.", "주문을 변경하고 싶습니다.")
MAILBOX = "help@example.test"


def timeout_seconds(count):
    return max(1200, (count + 3) // 4)


def fixture_identity(run_id, count, slot):
    if slot % 2:
        return "gmail", MAILBOX, f"{run_id.hex}-{slot}"
    # Retain the existing IDs for small, possibly interrupted runs.
    if count <= 1000:
        message_id = 10**18 + run_id.int % 10**15 * 1000 + slot
    elif count <= 100000:
        message_id = 2 * 10**18 + run_id.int % 10**13 * 100000 + slot
    else:
        message_id = 3 * 10**18 + run_id.int % 10**12 * 1000000 + slot
    return "discord", "555", str(message_id)


@lru_cache(maxsize=1)
def fixture_ids(run_id, count):
    run_id = UUID(str(run_id))
    return [event_id(COMPANY, *fixture_identity(run_id, count, slot)) for slot in range(count)]


def fixtures(run_id, count, *, start=0, stop=None):
    run_id = UUID(str(run_id))
    for slot in range(start, count if stop is None else stop):
        body = BODIES[slot % len(BODIES)]
        channel, connection, message_id = fixture_identity(run_id, count, slot)
        if channel == "discord":
            message = {"id": message_id, "channel_id": "444", "guild_id": "555", "type": 0,
                       "content": body, "author": {"id": "777", "username": "synthetic"},
                       "timestamp": "2026-11-24T10:02:00+09:00"}
            yield make_event(channel, connection, message_id, "discord_gateway",
                             {"op": 0, "t": "MESSAGE_CREATE", "d": message},
                             is_thread=False, channel_name="실험 문의")
        else:
            raw = {"id": message_id, "threadId": f"fixture-thread-{slot}", "labelIds": ["VOC"],
                   "internalDate": "1795482120000",
                   "payload": {"mimeType": "text/plain",
                               "headers": [{"name": "From", "value": "buyer@example.test"},
                                           {"name": "To", "value": MAILBOX},
                                           {"name": "Subject", "value": "합성 문의"}],
                               "body": {"data": urlsafe_b64encode(body.encode()).decode()}}}
            yield make_event(channel, connection, message_id, "gmail_api", raw, label="VOC")


def summarize(ids, captured, silver, reviews, duplicates):
    start = min(captured.values(), default=None)
    end = max((value[0] for value in silver.values()), default=start)
    elapsed = max(0, end - start) if start is not None else None
    latencies = sorted(max(0, stored - captured[key]) for key, (stored, _) in silver.items() if key in captured)
    # Hash the same JSON representation without building a second copy of all results.
    digest = sha256(b"[")
    for index, key in enumerate(ids):
        if index:
            digest.update(b", ")
        outcome = (["silver", silver[key][1]] if key in silver else
                   ["review", reviews[key][1]] if key in reviews else None)
        digest.update(json.dumps(outcome, sort_keys=True, ensure_ascii=False).encode())
    digest.update(b"]")
    return {"captured": len(captured), "silver": len(silver), "review": len(reviews),
            "missing": len(ids) - len(silver.keys() | reviews.keys()), "duplicates": duplicates,
            "elapsed_s": round(elapsed, 3) if elapsed is not None and silver else None,
            "silver_per_s": round(len(silver) / elapsed, 3) if elapsed else None,
            "p95_ms": round(latencies[ceil(len(latencies) * .95) - 1] * 1000, 2) if latencies else None,
            "digest": digest.hexdigest()}
