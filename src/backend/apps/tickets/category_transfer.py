"""Correct a single ticket without editing company routing rules."""
from django.db import connection, transaction

from apps.assignment import repository as routes
from apps.assignment.services import refill_team, schedule_reassignment_refill
from config.http import DeskError
from . import actions, action_repository


def options(cur, actor, ticket_id, current):
    items, _ = routes.routing_options(cur, actor["company_id"])
    cur.execute("""
        SELECT t.category_id, t.is_category_manual AND t.category_id IS NULL
               AND t.category_status='succeeded', t.updated_at
        FROM ticket t WHERE t.company_id=%s AND t.ticket_id=%s
    """, (actor["company_id"], ticket_id))
    category, other, updated = cur.fetchone()
    current["other"] = other
    current["version"] = updated.isoformat()
    current["choices"] = [c for c in items if c["category_id"] != category or other]
    if other:
        cur.execute("""
            SELECT e.transfer_reason, e.detail_json->>'suggested_name'
            FROM ticket_event e JOIN event_type et USING(event_type_id)
            WHERE ticket_id=%s AND et.code='ticket_category_changed'
              AND e.detail_json->>'destination'='other'
            ORDER BY created_at DESC LIMIT 1
        """, (ticket_id,))
        row = cur.fetchone()
        if row:
            current["reason"], current["suggested"] = row


def refill_destination(company, team):
    with transaction.atomic(), connection.cursor() as cur:
        refill_team(cur, company, team)


def move(token, ticket_id, category, reason, expected_team, version):
    with actions.write_ticket(token, ticket_id) as (cur, actor, before):
        cid = actor["company_id"]
        if before["processing_status"] not in ("신규", "재문의"):
            raise DeskError(409, "NOT_ACTIVE", "미처리 문의만 이관할 수 있습니다.")
        cur.execute("SELECT updated_at FROM ticket WHERE ticket_id=%s", (ticket_id,))
        if cur.fetchone()[0].isoformat() != version:
            raise DeskError(409, "STALE_TICKET", "티켓이 변경되었습니다. 새로고침 후 다시 확인하세요.")
        ticket = routes.read_ticket(cur, cid, ticket_id)
        other = ticket["is_category_manual"] and not ticket["category_id"] and ticket["category_status"] == "succeeded"
        if not (other and actor["is_company_admin"]):
            actions.require_assignee(actor, before)
        if action_repository.has_unsettled_reply(cur, ticket_id):
            raise DeskError(409, "DELIVERY_UNCERTAIN", "답변 발송 결과를 먼저 확인하세요.")
        cur.execute("SELECT 1 FROM collab_request WHERE ticket_id=%s AND request_type='transfer' AND status='pending'", (ticket_id,))
        if cur.fetchone():
            raise DeskError(409, "TRANSFER_PENDING", "수락 대기 중인 이관이 있습니다.")
        # Serialize with both the individual and team route editors.
        cur.execute("SELECT 1 FROM company WHERE company_id=%s FOR SHARE", (cid,))
        team = name = None
        if category:
            items, _ = routes.routing_options(cur, cid)
            target = next((c for c in items if str(c["category_id"]) == str(category)), None)
            if not target or str(category) == str(ticket["category_id"]):
                raise DeskError(422, "INVALID_CATEGORY", "변경할 카테고리를 다시 선택하세요.")
            team, name = target["team_id"], target["name"]
        if str(team or "") != expected_team:
            raise DeskError(409, "STALE_ROUTE", "담당 팀이 변경되었습니다. 새로고침 후 다시 확인하세요.")
        if not team and (other or not reason):
            raise DeskError(422, "OTHER_REASON", "기타 문의는 사유가 필요하며 재분류 시 담당 팀을 지정해야 합니다.")
        # A manual successful classification without a label is the review inbox.
        # Pending AI results are not manual and automatic filling requires a label.
        routes.save_manual_category(cur, ticket_id, category if team else None)
        routes.reassign_team(cur, ticket_id, team)
        details = {
            "category_before": ticket["category_id"], "category_after": category if team else None,
            "team_before": ticket["assigned_team_id"], "team_after": team,
            "assignee_before": ticket["assignee_id"], "assignee_after": None,
            "destination": "team" if team else "other", "suggested_name": name,
            "suggested_id": category, "source": "category_mismatch",
        }
        routes.record_event(cur, ticket_id, "ticket_category_changed", actor=actor["staff_user_id"],
                            reason=reason, details=details)
        if reason:
            from .repository import add_memo
            add_memo(cur, cid, actor["staff_user_id"], ticket_id, reason)
        schedule_reassignment_refill(cid, before)
        if team:
            transaction.on_commit(lambda: refill_destination(cid, team), robust=True)
        return details["destination"]


def is_other(ticket):
    return ticket["is_category_manual"] and ticket["category_id"] is None and ticket["category_status"] == "succeeded"


def check_route(cur, ticket, version, category, expected_team):
    from apps.assignment import repository as routes

    ticket_id = ticket["ticket_id"]
    cur.execute("SELECT updated_at FROM ticket WHERE ticket_id=%s", (ticket_id,))
    if cur.fetchone()[0].isoformat() != version:
        raise DeskError(409, "STALE_TICKET", "티켓이 변경되었습니다. 새로고침 후 다시 확인하세요.")
    cur.execute("SELECT 1 FROM collab_request WHERE ticket_id=%s AND request_type='transfer' AND status='pending'", (ticket_id,))
    if cur.fetchone():
        raise DeskError(409, "TRANSFER_PENDING", "수락 대기 중인 이관이 있습니다.")
    if category:
        # Both company route editors lock this row before updating a mapping.
        cur.execute("SELECT 1 FROM company WHERE company_id=%s FOR SHARE", (ticket["company_id"],))
        route = routes.category_team(cur, ticket, category)
        if not route:
            raise DeskError(422, "INVALID_CATEGORY", "변경할 카테고리를 다시 선택하세요.")
        if route[0] != expected_team:
            raise DeskError(409, "STALE_ROUTE", "담당 팀이 변경되었습니다. 새로고침 후 다시 확인하세요.")
