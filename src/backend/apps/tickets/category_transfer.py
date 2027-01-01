"""Correct a single ticket without editing company routing rules."""
from config.http import DeskError


def is_other(ticket):
    return ticket["is_category_manual"] and ticket["category_id"] is None and ticket["category_status"] == "succeeded"


def review_info(cur, actor, ticket_id, current):
    cur.execute("""
        SELECT is_category_manual AND category_id IS NULL AND category_status='succeeded'
        FROM ticket WHERE company_id=%s AND ticket_id=%s
    """, (actor["company_id"], ticket_id))
    other = current["other"] = cur.fetchone()[0]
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
