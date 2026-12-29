import json
import logging
import os
import re

from django.db import connection

from config.database import fetch_rows

from . import delivery
from .status import STATUS_SQL

logger = logging.getLogger(__name__)
NOTICE = "문의가 종료되었습니다."
CHANNELS_URL = "https://discord.com/api/v10/channels"


def claim():
    company = os.getenv("VOC_DISCORD_REPLY_SOURCE_COMPANY")
    parent = os.getenv("VOC_DISCORD_REPLY_PARENT_ID")
    if not company or not parent:
        return None
    with connection.cursor() as cursor:
        cursor.execute(f"""
            WITH candidate AS (
                SELECT t.ticket_id,t.company_id,b.source_company_id,b.source_connection_id AS connection_id,
                       b.context_json->>'channel_id' AS thread_id,b.context_json->>'form_parent' AS parent_id,
                       t.discord_close_notice_id,t.agent_state
                FROM public.ticket t JOIN voc.bronze_message b ON b.event_id=t.source_event_id
                JOIN voc.ticket_source_connection r ON (
                    b.source_company_id,b.source_channel_type,b.source_connection_id,b.context_json->>'form_parent',
                    t.company_id,t.channel_id
                )=(r.source_company_id,r.source_channel_type,r.source_connection_id,r.source_channel_id,r.company_id,r.channel_id)
                WHERE b.source_channel_type='discord' AND b.source_company_id=%s AND r.source_channel_id=%s
                  AND voc.is_team_discord_room(b.source_connection_id,r.source_channel_id)
                  AND voc.source_intake_room(b.context_json->>'channel_id',b.context_json)=r.source_channel_id
                  AND b.context_json->>'channel_id'<>r.source_channel_id
                  AND b.context_json->>'form_root'=b.source_message_id
                  AND t.discord_closed_sync_at IS NULL
                  AND (t.discord_close_retry_at IS NULL OR t.discord_close_retry_at<=now())
                  AND ({STATUS_SQL})='문의 종료'
                ORDER BY t.discord_close_retry_at NULLS FIRST,t.created_at DESC,t.ticket_id
                LIMIT 1 FOR UPDATE OF t SKIP LOCKED
            )
            UPDATE public.ticket t SET discord_close_retry_at=clock_timestamp()+interval '2 minutes'
            FROM candidate c WHERE t.ticket_id=c.ticket_id RETURNING c.*
        """, (company, parent))
        return next(iter(fetch_rows(cursor)), None)


def save_notice(ticket_id, message_id):
    with connection.cursor() as cursor:
        cursor.execute("UPDATE public.ticket SET discord_close_notice_id=%s WHERE ticket_id=%s",
                       (message_id, ticket_id))


def finish(ticket_id):
    with connection.cursor() as cursor:
        cursor.execute("""
            UPDATE public.ticket SET discord_closed_sync_at=clock_timestamp(),discord_close_retry_at=NULL
            WHERE ticket_id=%s
        """, (ticket_id,))


def close_thread(job):
    thread_id = job["thread_id"]
    if not re.fullmatch(r"[1-9][0-9]{0,19}", thread_id or ""):
        raise delivery.DeliveryError("failed")
    url = f"{CHANNELS_URL}/{thread_id}"
    source = dict(source_kind="discord", company_id=job["company_id"], connection_id=job["connection_id"],
                  source_company_id=job["source_company_id"], intake_channel_id=job["parent_id"],
                  team_discord_route=True, matches_form_thread=True)
    authorization = f"Bot {delivery.discord_bot_token(source)}"
    try:
        thread = delivery.request_json(url, authorization=authorization)
    except delivery.DeliveryError as exc:
        if exc.http_status == 404:
            return
        raise
    if (thread.get("type"), thread.get("id"), thread.get("guild_id"), thread.get("parent_id")) != (
        12, thread_id, job["connection_id"], job["parent_id"]
    ):
        raise delivery.DeliveryError("failed")

    state = thread["thread_metadata"]
    notice_sent = bool(job["discord_close_notice_id"])
    if state["archived"] and state["locked"] and notice_sent:
        return
    if state["archived"]:
        delivery.request_json(url, b'{"archived":false}', "application/json", authorization, method="PATCH")

    try:
        if not notice_sent:
            result = delivery.request_json(f"{url}/messages", json.dumps({
                "content": ("72시간 동안 답변이 없어 문의가 만료되었습니다." if job.get("agent_state") == "EXPIRED" else NOTICE), "nonce": thread_id, "enforce_nonce": True, "allowed_mentions": {"parse": []},
            }).encode(), "application/json", authorization)
            if result.get("channel_id") != thread_id or not result.get("id"):
                raise delivery.DeliveryError("unknown")
            save_notice(job["ticket_id"], result["id"])
    finally:
        closed = delivery.request_json(url, b'{"locked":true,"archived":true}', "application/json",
                                       authorization, method="PATCH")
        state = closed.get("thread_metadata") or {}
        if not (state.get("locked") and state.get("archived")):
            raise delivery.DeliveryError("unknown")


def process_one():
    job = claim()
    if job is None:
        return False
    try:
        close_thread(job)
    except (delivery.DeliveryError, KeyError, OSError, ValueError) as exc:
        logger.warning("Discord thread closure will retry for ticket %s (%s)", job["ticket_id"], type(exc).__name__)
    else:
        finish(job["ticket_id"])
    return True
