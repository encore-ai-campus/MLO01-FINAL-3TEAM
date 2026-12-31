"""Discovery and work scope. Direct, read-only links use the company-scoped desk."""
from config.http import DeskError


def allowed_categories(cur, actor):
    if actor["all_categories"]:
        return None
    cur.execute("""
        SELECT category_id FROM ticket_category_team_route
        WHERE company_id=%s AND team_id=%s
    """, (actor["company_id"], actor["team_id"]))
    return [str(row[0]) for row in cur.fetchall()]


def scoped_ids(cur, actor, ids):
    """A personal assignment grants access to that ticket only, never its whole category."""
    cur.execute("""
        SELECT t.ticket_id FROM visible_ticket t
        WHERE t.company_id=%s AND t.ticket_id=ANY(%s::uuid[])
          AND (t.assignee_id=%s OR EXISTS (
              SELECT 1 FROM ticket_category_team_route r
              WHERE r.company_id=t.company_id AND r.category_id=t.category_id AND r.team_id=%s
          ))
    """, (actor["company_id"], ids, actor["staff_user_id"], actor["team_id"]))
    return {str(row[0]) for row in cur.fetchall()}


def in_scope(cur, actor, ticket_id):
    return actor["all_categories"] or bool(scoped_ids(cur, actor, [str(ticket_id)]))


def require_ticket(cur, actor, ticket_id):
    if not in_scope(cur, actor, ticket_id):
        raise DeskError(404, "TICKET_NOT_FOUND", "티켓을 찾을 수 없습니다.")


def visible_rows(cur, actor, rows):
    if not rows or actor["all_categories"]:
        return rows
    allowed = scoped_ids(cur, actor, [str(row["ticket_id"]) for row in rows])
    return [row for row in rows if str(row["ticket_id"]) in allowed]
