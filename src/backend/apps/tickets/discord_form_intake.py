"""Accept signed submissions from the team's Discord form bot."""
import json
import re
import time
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from django.db import connection, transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from config.http import DeskError

GUILD_ID = "1567812692176019546"
CHANNEL_ID = "1574583810085879871"
# Only the public verification key is deployed. The signing key stays on the form bot's Mac.
PUBLIC_KEY = bytes.fromhex("45fe0af2708becf4a5ec399876f7f5f3c025a9b18c0cdb73da654ef792b78fdd")
CATEGORIES = frozenset({"배송", "결제"})
MAX_REQUEST_BYTES = 16384
MAX_CLOCK_SKEW = 120


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value) is not None


def authenticate(request, body):
    stamp = request.headers.get("X-Voc-Form-Time", "")
    signature = request.headers.get("X-Voc-Form-Signature", "")
    try:
        if not re.fullmatch(r"[0-9]{10}", stamp) or abs(time.time() - int(stamp)) > MAX_CLOCK_SKEW:
            raise ValueError
        if not re.fullmatch(r"[0-9a-f]{128}", signature):
            raise ValueError
        verifier = Ed25519PublicKey.from_public_bytes(PUBLIC_KEY)
        verifier.verify(bytes.fromhex(signature), b"voc-discord-form-v1\n" + stamp.encode("ascii") + b"\n" + body)
    except (ValueError, InvalidSignature):
        raise DeskError(401, "INVALID_FORM_SIGNATURE", "접수 요청의 서명을 확인할 수 없습니다.") from None


def parse_submission(body):
    try:
        data = json.loads(body)
        if isinstance(data, dict) and data.get("event") == "thread_delete":
            if (set(data) != {"event", "guild", "parent", "thread", "root", "actor"}
                    or data["guild"] != GUILD_ID or data["parent"] != CHANNEL_ID
                    or data["thread"] == CHANNEL_ID
                    or not all(valid_id(data[key]) for key in ("thread", "root", "actor"))):
                raise ValueError
            return data
        if isinstance(data, dict) and "attachment_ids" in data:
            ids = data["attachment_ids"]
            if (not isinstance(ids, list) or not 1 <= len(ids) <= 10
                    or not all(valid_id(item) for item in ids) or len(set(ids)) != len(ids)):
                raise ValueError
        if not isinstance(data, dict) or set(data) - {"attachment_ids"} != {
            "guild", "parent", "thread", "root", "message", "sender", "name",
            "category", "title", "content", "occurred_at",
        }:
            raise ValueError
        if data["guild"] != GUILD_ID or data["parent"] != CHANNEL_ID:
            raise ValueError
        if not all(valid_id(data[key]) for key in ("thread", "root", "message", "sender")):
            raise ValueError
        if data["thread"] == CHANNEL_ID or data["category"] not in CATEGORIES:
            raise ValueError
        initial = data["root"] == data["message"]
        for key, limit, required in (("name", 100, True), ("title", 50, initial), ("content", 1800 if initial else 4000, not data.get("attachment_ids"))):
            value = data[key]
            if not isinstance(value, str) or len(value) > limit or "\0" in value or (required and not value.strip()):
                raise ValueError
            value.encode("utf-8")
        if not initial and data["title"]:
            raise ValueError
        raw_date = data["occurred_at"]
        if not isinstance(raw_date, str) or len(raw_date) > 40:
            raise ValueError
        moment = datetime.fromisoformat(raw_date)
        if moment.tzinfo is None:
            raise ValueError
        data["occurred_at"] = moment.astimezone(timezone.utc).isoformat()
        return data
    except (ValueError, TypeError, OverflowError):
        raise DeskError(422, "INVALID_FORM_SUBMISSION", "문의 폼 데이터의 형식을 확인해 주세요.") from None


def source_event_id(source_company, message):
    identity = json.dumps([source_company, "discord", GUILD_ID, message], separators=(",", ":"))
    return str(uuid5(NAMESPACE_URL, identity))


def record_deletion(cursor, source_company, data):
    source_id = f"thread-delete-{data['thread']}"
    event_id = source_event_id(source_company, source_id)
    raw = {"target_id": data["thread"], "user_id": data["actor"], "action_type": 112}
    cursor.execute("""
        WITH root AS (
            SELECT source_company_id,source_channel_type,source_connection_id,source_message_id,context_json
            FROM voc.bronze_message
            WHERE event_id=%s AND source_message_id=%s AND context_json->>'form_root'=source_message_id
              AND context_json->>'channel_id'=%s AND context_json->>'form_parent'=%s
              AND context_json->>'form_requester'=%s
        ), saved AS (INSERT INTO voc.bronze_message (
            event_id,source_company_id,source_channel_type,source_connection_id,source_message_id,
            origin,received_at,context_json,raw_payload_json)
        SELECT %s,source_company_id,source_channel_type,source_connection_id,%s,
               'discord_form_thread_delete',clock_timestamp(),
               jsonb_build_object('channel_id',context_json->>'channel_id',
                                  'form_parent',context_json->>'form_parent',
                                  'form_root',source_message_id),%s::jsonb
        FROM root ON CONFLICT (event_id) DO NOTHING)
        SELECT EXISTS(SELECT FROM root)
        """, (source_event_id(source_company, data["root"]), data["root"], data["thread"], CHANNEL_ID,
              data["actor"], event_id, source_id, json.dumps(raw)))
    if not cursor.fetchone()[0]:
        raise DeskError(409, "FORM_THREAD_UNAVAILABLE", "최초 폼 접수와 문의 스레드를 확인해 주세요.")
    return event_id


@transaction.atomic
def queue_submission(data):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT r.source_company_id, c.domain_id
            FROM voc.ticket_source_connection r JOIN public.company c USING (company_id)
            WHERE r.source_channel_type='discord'
              AND (r.source_connection_id,r.source_channel_id)=(%s,%s)
            LIMIT 2
            """, (GUILD_ID, CHANNEL_ID))
        routes = cursor.fetchall()
        if len(routes) != 1:
            raise DeskError(409, "FORM_ROUTE_UNAVAILABLE", "팀 Discord 접수 경로를 확인해 주세요.")
        source_company, domain = routes[0]
        if data.get("event") == "thread_delete":
            return record_deletion(cursor, source_company, data)
        cursor.execute("""
            SELECT enabled FROM voc.mcp_stream WHERE source_company_id=%s AND route_type='discord'
              AND route_connection=%s AND route_channel=%s FOR SHARE
            """, (source_company, GUILD_ID, CHANNEL_ID))
        if cursor.fetchone() == (False,):
            raise DeskError(409, "FORM_PAUSED", "현재 문의 접수가 중지되었습니다.")
        initial = data["root"] == data["message"]
        if initial:
            cursor.execute("""
                SELECT category_id::text FROM public.category
                WHERE domain_id=%s AND name=%s LIMIT 2
                """, (domain, data["category"]))
            categories = cursor.fetchall()
            if len(categories) != 1:
                raise DeskError(409, "FORM_CATEGORY_UNAVAILABLE", "팀 DB의 문의 유형을 확인해 주세요.")
            category = categories[0][0]
        else:
            cursor.execute("""
                SELECT context_json->>'form_category_id' FROM voc.bronze_message
                WHERE event_id=%s AND context_json->>'channel_id'=%s
                  AND context_json->>'form_requester'=%s AND context_json->>'form_parent'=%s
                  AND context_json->>'form_root'=%s AND context_json ? 'form_title'
                """, (source_event_id(source_company, data["root"]), data["thread"],
                      data["sender"], CHANNEL_ID, data["root"]))
            row = cursor.fetchone()
            if not row or not row[0]:
                raise DeskError(409, "FORM_THREAD_UNAVAILABLE", "최초 폼 접수와 문의 스레드를 확인해 주세요.")
            category = row[0]
        context = {
            "channel_id": data["thread"], "channel_name": "voc-수집채널", "is_thread": True,
            "form_parent": CHANNEL_ID, "form_root": data["root"], "form_requester": data["sender"],
            "form_category_id": category,
        }
        if initial:
            context.update(form_title=data["title"], form_requester_name=data["name"])
        message = {
            "id": data["message"], "guild_id": GUILD_ID, "channel_id": data["thread"],
            "type": 0, "timestamp": data["occurred_at"], "content": data["content"],
            "author": {"id": data["sender"], "username": data["name"], "bot": False},
        }
        if data.get("attachment_ids"):
            context["attachment_ids"] = data["attachment_ids"]
            message["attachments"] = [{"id": ident} for ident in data["attachment_ids"]]
            if not data["content"].strip():
                context["attachment_only"] = True
        event_id = source_event_id(source_company, data["message"])
        cursor.execute("""
            WITH saved AS (
                INSERT INTO voc.bronze_message (
                    event_id,source_company_id,source_channel_type,source_connection_id,source_message_id,
                    origin,received_at,context_json,raw_payload_json)
                VALUES (%s,%s,'discord',%s,%s,'discord_form_bridge',clock_timestamp(),%s,%s)
                ON CONFLICT (event_id) DO NOTHING RETURNING event_id
            )
            INSERT INTO voc.standardize_outbox(event_id,target_schema_version,verified_message_kind)
            SELECT event_id,4,'customer_inquiry' FROM saved
            """, (event_id, source_company, GUILD_ID, data["message"], json.dumps(context), json.dumps(message)))
        if not cursor.rowcount:
            # Discord account names can change between delivery attempts.
            cursor.execute("""
                SELECT EXISTS (
                    SELECT FROM voc.bronze_message
                    WHERE event_id=%s AND context_json - 'form_requester_name' = %s::jsonb - 'form_requester_name'
                      AND raw_payload_json->>'content'=%s
                )
                """, (event_id, json.dumps(context), message["content"]))
            if not cursor.fetchone()[0]:
                raise DeskError(409, "FORM_EVENT_CONFLICT", "같은 Discord 메시지가 다른 내용으로 접수됐습니다.")
    return event_id


@csrf_exempt
@require_POST
def discord_form_intake(request):
    length = request.META.get("CONTENT_LENGTH", "")
    if not length.isdecimal() or not 0 < int(length) <= MAX_REQUEST_BYTES:
        raise DeskError(413, "FORM_REQUEST_SIZE", "접수 요청 크기를 확인해 주세요.")
    body = request.body
    if len(body) > MAX_REQUEST_BYTES:
        raise DeskError(413, "FORM_REQUEST_SIZE", "접수 요청 크기를 확인해 주세요.")
    authenticate(request, body)
    event_id = queue_submission(parse_submission(body))
    return JsonResponse({"event_id": event_id}, status=202)
