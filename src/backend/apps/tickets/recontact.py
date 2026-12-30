from django.db import connection, transaction
from django.utils import timezone

from apps.accounts.services import current_actor
from apps.assignment.services import refill_team
from apps.assignment.workload_cache import workload_changed
from config.database import fetch_rows
from config.http import DeskError

from . import action_repository as repo, delivery, gmail_reply
from .actions import can_act_on_ticket, require_conduct
from .status import PROCESSING_STATUS_SQL


def can_decide(actor, ticket):
    return can_act_on_ticket(actor, ticket) or (
        actor["role"] in ("team_lead", "leader")
        and bool(actor["team_id"])
        and str(ticket["assigned_team_id"]) == str(actor["team_id"])
    )


def visible_reference(cursor, company_id, ticket_id):
    if ticket_id is None:
        return None
    cursor.execute("""
        SELECT t.ticket_id,t.ticket_number,display.title FROM visible_ticket t
        JOIN voc.ticket_display display USING(ticket_id) WHERE t.company_id=%s AND t.ticket_id=%s
    """, (company_id, ticket_id))
    return next(iter(fetch_rows(cursor)), None)


def candidates(cursor, company_id, intake):
    cursor.execute(f"""
        SELECT t.ticket_id,t.ticket_number,display.title,coalesce(cn.name,cat.name) AS category,{PROCESSING_STATUS_SQL} AS status,
               candidate.same_thread,original.body AS original_body,recent.body AS recent_body,
               recent.message_type AS recent_type
        FROM voc.inquiry_candidates(%s) candidate
        JOIN visible_ticket t USING(ticket_id)
        JOIN voc.ticket_display display USING(ticket_id)
        LEFT JOIN category cat ON cat.category_id=t.category_id AND cat.domain_id=t.domain_id
        LEFT JOIN company_category_name cn ON cn.category_id=cat.category_id AND cn.company_id=t.company_id
        LEFT JOIN LATERAL (
            SELECT left(d.body,1200) AS body FROM ticket_message m JOIN voc.ticket_message_display d USING(ticket_message_id)
            WHERE m.ticket_id=t.ticket_id AND m.source_event_id=t.source_event_id AND m.sender_type='customer'
        ) original ON true
        LEFT JOIN LATERAL (
            SELECT left(d.body,1200) AS body,m.message_type FROM ticket_message m
            JOIN voc.ticket_message_display d USING(ticket_message_id) WHERE m.ticket_id=t.ticket_id AND
              (m.sender_type='customer' OR (m.message_type='reply' AND m.delivery_status='sent'))
            ORDER BY m.created_at DESC,m.ticket_message_id DESC LIMIT 1
        ) recent ON true
        WHERE t.company_id=%s AND (candidate.due_at IS NULL
          OR (candidate.due_at>now() AND candidate.received_at<candidate.due_at))
        ORDER BY candidate.same_thread DESC,t.created_at DESC,t.ticket_number DESC
    """, (intake, company_id))
    return fetch_rows(cursor)


def decide(token, ticket_id, target):
    with transaction.atomic(), connection.cursor() as cursor:
        actor = current_actor(token, cursor)
        require_conduct(actor, cursor)
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended('ticket-recontact:' || %s,0))",
                       (str(actor["company_id"]),))
        ticket = repo.lock_ticket(cursor, actor, ticket_id)
        if ticket is None:
            raise DeskError(404, "TICKET_NOT_FOUND", "티켓을 찾을 수 없습니다.")
        if not can_decide(actor, ticket):
            raise DeskError(403, "INQUIRY_DECISION_FORBIDDEN", "담당 상담사 또는 해당 팀장이 결정할 수 있습니다.")

        state = ticket["inquiry_state"]
        if state == "linked" and target is not None and str(ticket["inquiry_target_id"]) == str(target):
            return {"state": state, "target_id": target}
        if state == "standalone" and target is None:
            return {"state": state, "target_id": None}
        if ticket["status"] == "문의 종료":
            raise DeskError(409, "TICKET_CLOSED", "종료된 티켓은 연결할 수 없습니다.")
        if state not in ("review", "classifying"):
            raise DeskError(409, "INQUIRY_DECIDED", "이미 결정됐거나 연결 검토 대상이 아닌 문의입니다.")

        if target is not None:
            if target == ticket_id or not visible_reference(cursor, actor["company_id"], target):
                raise DeskError(404, "TICKET_NOT_FOUND", "티켓을 찾을 수 없습니다.")
            cursor.execute("SELECT voc.link_inquiry(%s,%s,%s)", (ticket_id, target, actor["staff_user_id"]))
            if not cursor.fetchone()[0]:
                raise DeskError(409, "INQUIRY_CANDIDATE_UNAVAILABLE", "현재 연결할 수 있는 후보인지 다시 확인해 주세요.")
            workload_changed(actor["company_id"])
            if ticket["assignee_id"] and ticket["assigned_team_id"]:
                refill_team(cursor, actor["company_id"], ticket["assigned_team_id"])
            return {"state": "linked", "target_id": target}

        cursor.execute("""
            UPDATE ticket SET inquiry_state='standalone', inquiry_decided_by=%s,
                inquiry_decided_at=clock_timestamp(),updated_at=clock_timestamp()
            WHERE ticket_id=%s
        """, (actor["staff_user_id"], ticket_id))
        workload_changed(actor["company_id"])
        if ticket["assigned_team_id"] and ticket["assignee_id"] is None:
            refill_team(cursor, actor["company_id"], ticket["assigned_team_id"])
        return {"state": "standalone", "target_id": None}



def merge_into(token, destination_id, source_id):
    if str(destination_id) == str(source_id):
        raise DeskError(409, "TICKET_LINK_SELF", "현재 티켓은 연결할 수 없습니다.")

    with transaction.atomic(), connection.cursor() as cursor:
        actor = current_actor(token, cursor)
        require_conduct(actor, cursor)
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended('ticket-recontact:' || %s,0))",
                       (str(actor["company_id"]),))
        destination = repo.lock_ticket(cursor, actor, destination_id)
        source = repo.lock_ticket(cursor, actor, source_id)
        if destination is None or source is None or (
            source["customer_id"], source["channel_id"]
        ) != (destination["customer_id"], destination["channel_id"]):
            raise DeskError(404, "TICKET_NOT_FOUND", "연결할 티켓을 찾을 수 없습니다.")
        if not can_decide(actor, destination):
            raise DeskError(403, "INQUIRY_DECISION_FORBIDDEN", "현재 티켓 담당 상담사 또는 해당 팀장이 연결할 수 있습니다.")
        if source["inquiry_state"] == "linked" and str(source["inquiry_target_id"]) == str(destination_id):
            return {"state": "linked", "target_id": destination_id}
        if "문의 종료" in (source["status"], destination["status"]):
            raise DeskError(409, "TICKET_CLOSED", "종료된 티켓은 연결할 수 없습니다.")
        if source["channel"] not in ("gmail", "discord") or source["csv_import_kind"] or destination["csv_import_kind"]:
            raise DeskError(409, "REPLY_ROUTE_UNAVAILABLE", "Gmail 또는 Discord에서 접수한 티켓을 연결할 수 있습니다.")
        if source["inquiry_late"] or destination["inquiry_late"]:
            raise DeskError(409, "INQUIRY_LATE", "종료 뒤 수집된 문의는 연결할 수 없습니다.")
        if repo.has_unsettled_reply(cursor, source_id) or repo.has_unsettled_reply(cursor, destination_id):
            raise DeskError(409, "DELIVERY_UNCERTAIN", "기존 안내 또는 답변의 발송 결과를 먼저 확인해 주세요.")

        route = repo.reply_source(cursor, source_id)
        if not route:
            raise DeskError(409, "REPLY_ROUTE_UNAVAILABLE", "고객 안내를 발송할 경로를 확인해 주세요.")
        if route["source_kind"] == "gmail":
            try:
                gmail_reply.prepare(route, notice=True)
            except ValueError as exc:
                raise DeskError(409, "GMAIL_NOTICE_UNAVAILABLE", str(exc)) from None
        notice = f"이 문의는 #{destination['ticket_number']}에서 답변드리겠습니다."
        cursor.execute("""
            INSERT INTO ticket_message(ticket_id,staff_user_id,body,sender_type,message_type,delivery_status,
                created_at,reply_source_event_id,linked_ticket_id)
            VALUES (%s,%s,%s,'staff','reply','sending',clock_timestamp(),%s,%s)
            RETURNING ticket_message_id
        """, (source_id, actor["staff_user_id"], notice, route["source_event_id"], destination_id))
        notice_id = cursor.fetchone()[0]

    try:
        if route["source_kind"] == "gmail":
            route["outbound_id"] = notice_id
            provider_id = delivery.send_reply(route, notice, link_notice=True)
        else:
            provider_id = delivery.send_reply(route, notice)
        delivery_status = "sent"
    except delivery.DeliveryError as error:
        provider_id, delivery_status = None, error.status

    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended('ticket-recontact:' || %s,0))",
                       (str(actor["company_id"]),))
        repo.lock_ticket(cursor, actor, destination_id)
        source = repo.lock_ticket(cursor, actor, source_id)
        cursor.execute("""
            UPDATE ticket_message SET delivery_status=%s,provider_message_id=%s,sent_at=%s
            WHERE ticket_message_id=%s
        """, (delivery_status, provider_id, timezone.now() if delivery_status == "sent" else None, notice_id))
        if delivery_status == "sent":
            cursor.execute("""
                UPDATE ticket SET inquiry_state='linked',inquiry_target_id=%s,inquiry_decided_by=%s,
                  inquiry_decided_at=clock_timestamp(),updated_at=clock_timestamp()
                WHERE ticket_id=%s
            """, (destination_id, actor["staff_user_id"], source_id))
            cursor.execute("""
                UPDATE ticket SET status='미처리',
                  recontact_pending_at=CASE WHEN status='답변완료' THEN clock_timestamp() ELSE recontact_pending_at END,
                  inquiry_state=CASE WHEN inquiry_state IN ('classifying','review') THEN 'standalone' ELSE inquiry_state END,
                  updated_at=clock_timestamp()
                WHERE ticket_id=%s
            """, (destination_id,))
            cursor.execute("""
                INSERT INTO ticket_message(ticket_id,staff_user_id,body,sender_type,message_type,created_at,linked_ticket_id)
                VALUES (%s,%s,%s,'staff','memo',clock_timestamp(),%s)
            """, (destination_id, actor["staff_user_id"], f"#{source['ticket_number']}가 연결되었습니다.", source_id))
            workload_changed(actor["company_id"])
            if source["assignee_id"] and source["assigned_team_id"]:
                refill_team(cursor, actor["company_id"], source["assigned_team_id"])

    if delivery_status != "sent":
        if delivery_status == "failed":
            raise DeskError(502, "TICKET_NOTICE_FAILED", "고객 안내 발송에 실패했습니다. 티켓은 그대로 유지됩니다.")
        raise DeskError(409, "DELIVERY_UNCERTAIN", "고객 안내의 발송 결과를 확인할 수 없어 티켓 연결을 보류했습니다.")
    return {"state": "linked", "target_id": destination_id}
