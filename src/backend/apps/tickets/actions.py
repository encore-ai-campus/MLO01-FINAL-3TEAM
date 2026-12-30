import base64
from contextlib import contextmanager

from django.utils import timezone
from django.db import connection, transaction

from apps.accounts.services import TICKET_HANDLE, current_actor, require_work_permission
from apps.assignment.capacity import manual_snapshot
from apps.assignment.services import refill_after_completion, schedule_reassignment_refill
from config.database import fetch_rows, read_snapshot
from config.http import DeskError

from .status import PROCESSING_STATUS_SQL
from . import action_repository as repo, delivery, reply_grants, repository


def require_conduct(actor, cursor):
    if not actor["can_read"]:
        raise DeskError(403, "TICKET_READ_FORBIDDEN", "티켓 조회 권한이 없습니다.")
    require_work_permission(cursor, actor, TICKET_HANDLE)


def can_act_on_ticket(actor, ticket, *, allow_super_admin=True):
    return ticket["assignee_id"] == actor["staff_user_id"] or (allow_super_admin and actor.get("is_super_admin"))


def require_assignee(actor, ticket, *, allow_super_admin=True):
    if not can_act_on_ticket(actor, ticket, allow_super_admin=allow_super_admin):
        raise DeskError(403, "TICKET_ASSIGNEE_REQUIRED", "현재 담당 상담사만 이 작업을 할 수 있습니다.")


def require_writable_conversation(cursor, actor, ticket):
    if ticket["channel"] == "discord" and repository.customer_deleted_discord_thread(
        cursor, actor["company_id"], ticket["ticket_id"],
    ):
        raise DeskError(409, "CUSTOMER_DELETED_INQUIRY", "고객이 삭제한 문의입니다.")


@contextmanager
def write_ticket(token, ticket_id):
    with transaction.atomic(), connection.cursor() as cursor:
        actor = current_actor(token, cursor)
        require_conduct(actor, cursor)
        ticket = repo.lock_ticket(cursor, actor, ticket_id)
        if ticket is None:
            raise DeskError(404, "TICKET_NOT_FOUND", "티켓을 찾을 수 없습니다.")
        if ticket["inquiry_state"] == "linked":
            raise DeskError(409, "INQUIRY_ALREADY_LINKED", "기존 티켓에 연결된 문의입니다.")
        if ticket["status"] == "문의 종료":
            raise DeskError(409, "TICKET_CLOSED", "종료된 문의는 처리할 수 없습니다.")
        yield cursor, actor, ticket


def close_ticket(token, ticket_id):
    with write_ticket(token, ticket_id) as (cursor, actor, ticket):
        require_assignee(actor, ticket)
        if repo.has_unsettled_reply(cursor, ticket_id):
            raise DeskError(409, "DELIVERY_UNCERTAIN", "답변 발송 결과를 확인한 뒤 티켓을 종료해 주세요.")
        cursor.execute("""
            UPDATE ticket SET manually_closed_at=now(),updated_at=now()
            WHERE ticket_id=%s
        """, (ticket_id,))
        cursor.execute("""
            INSERT INTO event_type(code) VALUES ('ticket_manually_closed') ON CONFLICT (code) DO NOTHING
        """)
        repo.add_event(cursor, ticket_id, actor, "ticket_manually_closed",
                       from_status=ticket["processing_status"], to_status="해결")
        transaction.on_commit(lambda: refill_after_completion(ticket_id), robust=True)


def complete_ticket(token, ticket_id):
    with write_ticket(token, ticket_id) as (cursor, actor, ticket):
        require_assignee(actor, ticket)
        if ticket["csv_import_kind"] is None and ticket["channel"] in ("gmail", "discord"):
            raise DeskError(409, "MANUAL_COMPLETION_DISABLED", "답변을 발송하면 자동 종료 기한이 시작됩니다.")
        if ticket["status"] == "답변완료":
            return
        cursor.execute("""
            INSERT INTO event_type(code) VALUES ('ticket_manually_completed') ON CONFLICT (code) DO NOTHING
        """)
        repo.add_event(cursor, ticket_id, actor, "ticket_manually_completed",
                       from_status=ticket["status"], to_status="답변완료")
        cursor.execute("UPDATE ticket SET status='답변완료',recontact_pending_at=NULL,updated_at=now() WHERE ticket_id=%s", (ticket_id,))
        transaction.on_commit(lambda: refill_after_completion(ticket_id), robust=True)


def assign(token, ticket_id, recipient=None, *, expected_assignee=None, reason=None):
    with write_ticket(token, ticket_id) as (cursor, actor, ticket):
        self_assignment = recipient is None
        previous_assignee = ticket["assignee_id"]
        if self_assignment:
            recipient = actor["staff_user_id"]
            if previous_assignee not in (expected_assignee, recipient):
                raise DeskError(409, "TICKET_ASSIGNEE_CHANGED", "담당자가 변경되었습니다. 화면을 새로고침한 뒤 다시 확인해 주세요.")
        elif ticket["inquiry_state"] in ("classifying", "review"):
            if recipient != actor["staff_user_id"] or ticket["assignee_id"] not in (None, recipient):
                raise DeskError(403, "INQUIRY_SELF_ASSIGN_ONLY", "검토 중인 미배정 문의는 내게 할당할 수 있습니다.")
        elif not actor["is_company_admin"]:
            require_assignee(actor, ticket)
        if repo.has_unsettled_reply(cursor, ticket_id):
            raise DeskError(409, "DELIVERY_UNCERTAIN", "답변 발송 결과를 확인한 뒤 담당자를 변경해 주세요.")
        super_admin_self_assignment = actor.get("is_super_admin", False) and recipient == actor["staff_user_id"]
        cursor.execute(f"""
            SELECT s.team_id FROM staff_user s
            WHERE s.staff_user_id=%s AND s.company_id=%s AND (%s OR {repo.CONDUCT})
            FOR KEY SHARE OF s
        """, (recipient, actor["company_id"], super_admin_self_assignment))
        candidate = cursor.fetchone()
        if candidate is None:
            raise DeskError(422, "INVALID_RECIPIENT", "상담 권한이 있는 담당자를 선택해 주세요.")
        if previous_assignee == recipient:
            return
        audit = manual_snapshot(cursor, actor, ticket, recipient, "self" if self_assignment else "detail")
        cursor.execute("""
            UPDATE ticket SET assignee_id=%s, assigned_team_id=%s, updated_at=now()
            WHERE ticket_id=%s
        """, (recipient, candidate[0], ticket_id))
        cursor.execute("""
            INSERT INTO event_type(code) VALUES ('ticket_manually_assigned') ON CONFLICT (code) DO NOTHING
        """)
        repo.add_event(cursor, ticket_id, actor, "ticket_manually_assigned", recipient=recipient, reason=reason, capacity=audit)
        schedule_reassignment_refill(actor["company_id"], ticket)
        if self_assignment and previous_assignee is not None:
            cursor.execute("""
                INSERT INTO event_type(code) VALUES ('ticket_self_assignment_notice') ON CONFLICT (code) DO NOTHING
            """)
            repo.add_event(cursor, ticket_id, actor, "ticket_self_assignment_notice",
                           recipient=previous_assignee, reason=reason)


def transfer(token, ticket_id, recipient, reason, attached_reply, *, immediate=False, files=()):
    with write_ticket(token, ticket_id) as (cursor, actor, ticket):
        require_assignee(actor, ticket)
        if recipient == actor["staff_user_id"]:
            raise DeskError(422, "INVALID_RECIPIENT", "이관할 새 상담사를 선택해 주세요.")
        cursor.execute(f"""
            SELECT s.team_id FROM staff_user s
            WHERE s.staff_user_id=%s AND s.company_id=%s AND {repo.CONDUCT}
            FOR KEY SHARE OF s
        """, (recipient, actor["company_id"]))
        candidate = cursor.fetchone()
        if candidate is None:
            raise DeskError(422, "INVALID_RECIPIENT", "이관할 새 상담사를 선택해 주세요.")
        if immediate and repo.has_unsettled_reply(cursor, ticket_id):
            raise DeskError(409, "DELIVERY_UNCERTAIN", "발송 결과를 확인한 뒤 이관해 주세요.")
        cursor.execute("""
            SELECT 1 FROM collab_request WHERE ticket_id=%s AND requester_id=%s
              AND request_type='transfer' AND status='pending' LIMIT 1
        """, (ticket_id, actor["staff_user_id"]))
        if cursor.fetchone() is not None:
            raise DeskError(409, "TRANSFER_PENDING", "이미 수락을 기다리는 이관 요청이 있습니다.")
        if immediate:
            audit = manual_snapshot(cursor, actor, ticket, recipient, "transfer")
        status = "accepted" if immediate else "pending"
        request = repo.add_request(cursor, ticket_id, actor, recipient, "transfer", status, reason)
        if attached_reply:
            repo.add_attachment(cursor, request, {"content_type": "text/plain", "content": attached_reply})
        for attachment in files:
            repo.add_attachment(cursor, request, attachment)
        if immediate:
            cursor.execute("""
                UPDATE ticket SET assignee_id=%s, assigned_team_id=%s, updated_at=now()
                WHERE ticket_id=%s
            """, (recipient, candidate[0], ticket_id))
            repo.add_event(cursor, ticket_id, actor, "ticket_transfer", request=request,
                           recipient=recipient, reason=reason, capacity=audit)
            schedule_reassignment_refill(actor["company_id"], ticket)
    return {"transfer_request_uuid": request, "status": status}


def accept_transfer(token, ticket_id, request_uuid):
    with write_ticket(token, ticket_id) as (cursor, actor, ticket):
        recipient = actor["staff_user_id"]
        cursor.execute("""
            SELECT requester_id,status,memo FROM collab_request
            WHERE ticket_id=%s AND collab_request_id=%s AND recipient_id=%s AND request_type='transfer'
            FOR UPDATE
        """, (ticket_id, request_uuid, recipient))
        request = cursor.fetchone()
        if request is None:
            raise DeskError(404, "TRANSFER_NOT_FOUND", "이관 요청을 찾을 수 없습니다.")
        requester, status, reason = request
        if status == "accepted":
            return
        if status != "pending" or requester != ticket["assignee_id"]:
            raise DeskError(409, "TRANSFER_NOT_AVAILABLE", "담당자가 변경됐거나 이미 처리된 요청입니다.")
        if repo.has_unsettled_reply(cursor, ticket_id):
            raise DeskError(409, "DELIVERY_UNCERTAIN", "기존 답변의 발송 결과를 확인한 뒤 이관을 수락해 주세요.")
        audit = manual_snapshot(cursor, actor, ticket, recipient, "accept")
        cursor.execute("""
            UPDATE ticket SET assignee_id=%s,assigned_team_id=%s,updated_at=now() WHERE ticket_id=%s
        """, (recipient, actor["team_id"], ticket_id))
        cursor.execute("""
            UPDATE collab_request SET status='accepted',decided_at=now(),read_at=coalesce(read_at, now())
            WHERE collab_request_id=%s
        """, (request_uuid,))
        repo.add_event(cursor, ticket_id, actor, "ticket_transfer", request=request_uuid,
                       recipient=recipient, reason=reason, capacity=audit)
        schedule_reassignment_refill(actor["company_id"], ticket)


def request_review(token, ticket_id, channel, memo, attachment):
    with write_ticket(token, ticket_id) as (cursor, actor, _):
        cursor.execute(f"""
            SELECT s.staff_user_id FROM ticket_review_channel_member m
            JOIN staff_user s USING (company_id,staff_user_id)
            WHERE m.company_id=%s AND m.review_channel_id=%s AND s.staff_user_id<>%s AND {repo.CONDUCT}
            ORDER BY s.staff_user_id
            FOR KEY SHARE OF s
        """, (actor["company_id"], channel, actor["staff_user_id"]))
        recipients = cursor.fetchall()
        if not recipients:
            raise DeskError(422, "INVALID_REVIEW_CHANNEL", "검토를 받을 상담사가 있는 공유 채널을 선택해 주세요.")
        requests = []
        for recipient, in recipients:
            request = repo.add_request(cursor, ticket_id, actor, recipient, "review", "pending", memo, channel)
            if attachment:
                repo.add_attachment(cursor, request, attachment)
            repo.add_event(cursor, ticket_id, actor, "ticket_review_requested", request=request, recipient=recipient)
            requests.append(request)
    return {"review_request_uuid": requests[0], "recipient_count": len(requests)}


def request_staff_review(token, ticket_id, recipient, memo, attachment, *, files=()):
    with write_ticket(token, ticket_id) as (cursor, actor, _):
        cursor.execute(f"""
            SELECT 1 FROM staff_user s
            WHERE s.staff_user_id=%s AND s.company_id=%s
              AND s.staff_user_id<>%s AND {repo.CONDUCT}
            FOR KEY SHARE OF s
        """, (recipient, actor["company_id"], actor["staff_user_id"]))
        if cursor.fetchone() is None:
            raise DeskError(422, "INVALID_RECIPIENT", "검토를 받을 상담사를 선택해 주세요.")
        request = repo.add_request(cursor, ticket_id, actor, recipient, "review", "pending", memo)
        if attachment:
            repo.add_attachment(cursor, request, attachment)
        for file in files:
            repo.add_attachment(cursor, request, file)
        repo.add_event(cursor, ticket_id, actor, "ticket_review_requested", request=request, recipient=recipient)
    return {"review_request_uuid": request, "recipient_count": 1}


def received_requests(token, kind=None):
    with read_snapshot() as cursor:
        actor = current_actor(token, cursor)
        require_conduct(actor, cursor)
        return repo.inbox(cursor, actor, kind)


def request_attachment(token, action_uuid, attachment_id=None):
    with read_snapshot() as cursor:
        actor = current_actor(token, cursor)
        if not actor["can_read"]:
            raise DeskError(403, "TICKET_READ_FORBIDDEN", "티켓 조회 권한이 없습니다.")
        attachment = repo.request_attachment(cursor, actor, action_uuid, attachment_id)
        if attachment is None:
            raise DeskError(404, "ATTACHMENT_NOT_FOUND", "첨부 자료를 찾을 수 없습니다.")
        return attachment


def reply_route(ticket, mcp_provider):
    channel = ticket["channel"]
    if channel == "mcp":
        if mcp_provider == "gmail":
            return "gmail_mcp"
        if mcp_provider == "notion_gmail":
            return "notion_gmail_send"
        raise DeskError(409, "REPLY_ROUTE_UNAVAILABLE", "Notion 문의의 Gmail 발송 설정을 확인해 주세요.")
    if mcp_provider is not None and reply_grants.PROVIDERS.get(channel) == mcp_provider:
        return f"{mcp_provider}_mcp"
    if mcp_provider is None and channel in ("gmail", "discord"):
        return f"{channel}_direct"
    raise DeskError(409, "REPLY_ROUTE_UNAVAILABLE", "원본 문의와 발송 경로를 확인해 주세요.")


def claim_reply(cursor, actor, ticket, ticket_message_id, *, mcp_provider=None):
    """Use inside write_ticket. Roll back the claim on any error, commit before delivery."""
    require_assignee(actor, ticket, allow_super_admin=False)
    if ticket["csv_import_kind"] == "migration" or ticket["inquiry_state"] in ("classifying", "review"):
        raise DeskError(409, "REPLY_NOT_APPROVED", "외부로 발송할 수 없는 답변입니다.")
    ticket_id = ticket["ticket_id"]
    if repo.has_unsettled_reply(cursor, ticket_id):
        raise DeskError(409, "DELIVERY_UNCERTAIN", "기존 답변의 발송 결과를 확인해 주세요.")
    route = reply_route(ticket, mcp_provider)
    if route == "notion_gmail_send" and repo.first_email_reserved(cursor, ticket_id):
        raise DeskError(409, "REPLY_ALREADY_SENT", "이미 최초 답변을 발송했습니다.")
    message = repo.claim_approved_reply(cursor, ticket_id, actor["staff_user_id"], ticket_message_id, route)
    if not message or not message["body"].strip():
        raise DeskError(409, "REPLY_NOT_APPROVED", "전송이 확정된 상담사 답변을 확인해 주세요.")

    event_id = message.pop("reply_source_event_id")
    source = repo.reply_source(cursor, ticket_id, event_id)
    required = ("source_company_id", "connection_id", "source_message_id", "source_conversation_id")
    if ticket["channel"] == "discord":
        required += ("source_channel_id", "reply_address")
    followup = ticket["channel"] == "mcp" and route == "gmail_mcp"
    if ticket["channel"] == "mcp" and not followup:
        required += ("source_channel_id", "notion_requester")
    if (not source or source["company_id"] != actor["company_id"]
            or source["source_event_id"] != event_id
            or (not source["notion_followup"] if followup else source["source_kind"] != ticket["channel"])
            or source["source_kind"] not in ("gmail", "discord", "mcp")
            or not all((source.get(key) or "").strip() for key in required)):
        raise DeskError(409, "REPLY_ROUTE_UNAVAILABLE", "원본 문의와 회신 경로를 확인해 주세요.")
    return message, source


def store_message(token, ticket_id, message_type, body, request_key, *, files=(), retry_message=None,
                  reuse_retry_files=True, expected_source=None, expected_recipient=None, require_preview=False):
    """Only the server selects a route and resolves credentials for the pinned inquiry."""
    provider = None
    with write_ticket(token, ticket_id) as (cursor, actor, ticket):
        if message_type == "reply":
            require_assignee(actor, ticket, allow_super_admin=False)
            if ticket["inquiry_state"] in ("classifying", "review"):
                raise DeskError(409, "INQUIRY_DECISION_REQUIRED", "연결 여부를 결정한 뒤 답변을 보내 주세요.")
        cursor.execute(f"SELECT {repo.MESSAGE_FIELDS} FROM ticket_message WHERE ticket_id=%s AND request_key=%s",
                       (ticket_id, request_key))
        existing = next(iter(fetch_rows(cursor)), None)
        if existing:
            if (existing["staff_user_id"], existing["message_type"], existing["body"]) != (
                actor["staff_user_id"], message_type, body
            ):
                raise DeskError(409, "REQUEST_KEY_REUSED", "요청 키가 이미 다른 메시지에 사용됐습니다.")
            return {"message": existing, "ticket_status": ticket["processing_status"]}

        require_writable_conversation(cursor, actor, ticket)
        files = [dict(file, content=base64.b64decode(file["content"])) for file in files]
        if message_type == "reply" and ticket["csv_import_kind"] != "migration":
            try:
                provider = reply_grants.configured_provider(ticket["channel"])
            except ValueError:
                raise DeskError(409, "REPLY_ROUTE_UNAVAILABLE", "회신 채널 설정을 확인해 주세요.") from None
        pinned_source = None
        if retry_message and message_type == "reply":
            cursor.execute("""
                SELECT reply_source_event_id,delivery_route FROM ticket_message m
                WHERE ticket_message_id=%s AND ticket_id=%s AND staff_user_id=%s
                  AND sender_type='staff' AND message_type='reply' AND delivery_status='failed'
                  AND linked_ticket_id IS NULL AND sent_at IS NULL AND provider_message_id IS NULL
                  AND reply_source_event_id IS NOT NULL AND request_key IS NOT NULL
                  AND NOT EXISTS (SELECT FROM ticket_message r WHERE r.retry_of_message_id=m.ticket_message_id)
            """, (retry_message, ticket_id, actor["staff_user_id"]))
            retry = cursor.fetchone()
            if retry is None:
                raise DeskError(422, "INVALID_RETRY_MESSAGE", "재전송할 답변을 확인해 주세요.")
            pinned_source = retry[0]
            if reuse_retry_files:
                files = repo.retry_attachments(cursor, ticket_id, actor["staff_user_id"], retry_message) + files
        if sum(len(file["content"]) for file in files) > 10 * 1024 * 1024:
            raise DeskError(422, "FILE_LIMIT_EXCEEDED", "첨부파일의 전체 크기는 10 MiB까지 허용됩니다.")

        source, status = None, None
        if message_type == "reply":
            if ticket["csv_import_kind"] == "migration":
                status = "internal_only"
            else:
                source = repo.reply_source(cursor, ticket_id, pinned_source)
                if source is None:
                    message = ("Discord 회신 경로를 확인할 수 없습니다. 팀 문의는 접수된 스레드에서만 답변할 수 있습니다."
                               if ticket["channel"] == "discord" else "고객 회신 경로를 확인해 주세요.")
                    raise DeskError(409, "REPLY_ROUTE_UNAVAILABLE", message)
                if ticket["channel"] == "mcp":
                    if provider != "notion_gmail":
                        raise DeskError(409, "REPLY_ROUTE_UNAVAILABLE", "Gmail 발송 설정을 확인해 주세요.")
                    if source["notion_followup"]:
                        provider = "gmail"
                    require_preview = True
                if retry_message and (retry[1] or f"{ticket['channel']}_direct") != reply_route(ticket, provider):
                    raise DeskError(422, "INVALID_RETRY_MESSAGE", "재전송할 답변을 확인해 주세요.")
                if source["source_kind"] in ("gmail", "mcp") and (
                    ((require_preview or expected_source is not None) and str(expected_source) != str(source["source_event_id"]))
                    or ((require_preview or expected_recipient is not None) and expected_recipient != source["reply_address"])
                ):
                    raise DeskError(409, "GMAIL_REPLY_CHANGED", "회신 대상이 변경되었습니다. 화면을 새로고침해 받는 주소를 확인해 주세요.")
                # Only the confirmed staff action creates this transient state.
                status = "approved"
        cursor.execute(f"""
            INSERT INTO ticket_message
                (ticket_id,staff_user_id,body,sender_type,message_type,delivery_status,created_at,request_key,
                 reviewed_feature_snapshot_id,reply_source_event_id,retry_of_message_id)
            VALUES (%s,%s,%s,'staff',%s,%s,clock_timestamp(),%s,
                    CASE WHEN %s THEN voc.ticket_feature_uuid(%s) END,%s,%s) RETURNING {repo.MESSAGE_FIELDS}
        """, (ticket_id, actor["staff_user_id"], body, message_type, status, request_key,
              status == "approved", ticket_id, source and source["source_event_id"],
              retry_message if status == "approved" else None))
        message = fetch_rows(cursor)[0]
        if status == "approved":
            message, claimed_source = claim_reply(cursor, actor, ticket, message["ticket_message_id"], mcp_provider=provider)
            if claimed_source != source:
                raise DeskError(409, "REPLY_ROUTE_CHANGED", "회신 대상이 변경되었습니다. 다시 확인해 주세요.")
            if provider == "notion_gmail":
                try:
                    source["gmail_mailbox"] = reply_grants.initial_mailbox(source)
                except (OSError, ValueError, TypeError, KeyError):
                    raise DeskError(409, "REPLY_ROUTE_UNAVAILABLE", "Gmail 발송 설정을 확인해 주세요.")
            if provider in ("notion_gmail", "gmail"):
                repo.bind_gmail_delivery(cursor, message["ticket_message_id"], source)
        for file in files:
            repo.save_message_attachment(cursor, message["ticket_message_id"], file)
        if status == "approved" and repo.sent_via_other_route(cursor, message["ticket_message_id"]):
            raise DeskError(409, "REPLY_ALREADY_SENT", "같은 문의에 다른 경로로 이미 발송한 답변입니다.")
        cursor.execute("UPDATE ticket SET updated_at=now() WHERE ticket_id=%s", (ticket_id,))

    if message["delivery_status"] != "sending":
        return {"message": message, "ticket_status": ticket["processing_status"]}

    try:
        grant = reply_grants.build_grant(provider, source) if provider else None
        if ticket["channel"] == "mcp":
            with connection.cursor() as cursor:
                current = repo.reply_source(cursor, ticket_id, pinned_source)
            if current != claimed_source or current["reply_address"] != expected_recipient:
                raise ValueError("Recipient changed during authorization")
    except (OSError, KeyError, TypeError, ValueError, delivery.DeliveryError):
        # No write has been attempted. Never retry through the direct API or log secrets.
        result = delivery.ReplyResult("failed")
    else:
        result = delivery.dispatch_reply(message, source, files, grant=grant)
    status = result.status
    acknowledged_at = timezone.now() if status == "sent" else None

    # The unique active-delivery record survives timeouts and prevents an unsafe retry.
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT status,recontact_pending_at FROM ticket WHERE ticket_id=%s FOR UPDATE", (ticket_id,))
        ticket_status, recontact_pending_at = cursor.fetchone()
        message = repo.record_reply_result(cursor, ticket_id, message["ticket_message_id"],
                                           message["delivery_route"], result, acknowledged_at)
        if message is None:
            raise DeskError(409, "DELIVERY_STATE_CHANGED", "발송 기록이 변경되었습니다. 결과를 확인해 주세요.")
        has_newer_inquiry = False
        if status == "sent":
            cursor.execute("""
                SELECT EXISTS (
                    SELECT FROM ticket_message m JOIN voc.silver_message s ON s.event_id=m.source_event_id
                    WHERE m.ticket_id=%s AND m.sender_type='customer' AND s.schema_version=4
                      AND coalesce(s.occurred_at,s.received_at)>%s
                )
            """, (ticket_id, acknowledged_at))
            has_newer_inquiry = cursor.fetchone()[0] or (
                recontact_pending_at is not None and recontact_pending_at > message["created_at"]
            )
        if status == "sent" and not has_newer_inquiry and ticket_status != "답변완료":
            repo.add_event(cursor, ticket_id, actor, "ticket_reply_completed",
                           from_status=ticket_status, to_status="답변완료")
            ticket_status = "답변완료"
            transaction.on_commit(lambda: refill_after_completion(ticket_id), robust=True)
        cursor.execute("""
            UPDATE ticket SET status=%s,updated_at=now(),
                recontact_pending_at=CASE WHEN %s THEN NULL ELSE recontact_pending_at END
            WHERE ticket_id=%s
        """, (ticket_status, status == "sent" and not has_newer_inquiry, ticket_id))
        cursor.execute(f"SELECT {PROCESSING_STATUS_SQL} FROM ticket t WHERE t.ticket_id=%s", (ticket_id,))
        processing_status = cursor.fetchone()[0]
    return {"message": message, "ticket_status": processing_status}
