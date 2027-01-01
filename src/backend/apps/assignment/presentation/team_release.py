"""Company-wide managers can release a team's queue in one operation."""
import json

from django.core import signing
from django.db import connection, transaction
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from apps.accounts.presentation.views import session_token
from apps.accounts.services import current_actor
from config.database import fetch_rows
from config.http import DeskError

from .workload import manager, release_and_refill


def candidates(cur, cid, team, lock):
    # Scope by the ticket's assigned team, including rows without an owner.
    cur.execute("""
        SELECT t.ticket_id, t.assignee_id, t.assigned_team_id, t.category_id, t.updated_at,
               r.team_id AS destination
        FROM ticket t
        LEFT JOIN ticket_category_team_route r
          ON (r.company_id,r.domain_id,r.category_id)=(t.company_id,t.domain_id,t.category_id)
        WHERE t.company_id=%s AND t.assigned_team_id=%s
          AND t.status='미처리' AND t.manually_closed_at IS NULL
          AND (t.agent_state IS NULL OR t.agent_state='HANDOFF')
          AND (t.agent_closed_at IS NULL OR t.agent_closed_at>now())
          AND coalesce(t.inquiry_state,'standalone')='standalone'
          AND t.category_status='succeeded' AND t.category_id IS NOT NULL
          AND (t.category_review_reason IS NULL OR t.category_review_reason='no_team_mapping')
          AND EXISTS (SELECT FROM visible_ticket v WHERE v.ticket_id=t.ticket_id)
          AND NOT EXISTS (SELECT FROM ticket_message m
                          WHERE (m.ticket_id=t.ticket_id OR m.linked_ticket_id=t.ticket_id)
                            AND m.delivery_status IN ('sending','unknown'))
        ORDER BY t.ticket_id
    """ + (" FOR UPDATE OF t" if lock else ""), (cid, team))
    return fetch_rows(cur)


@never_cache
@require_http_methods(["GET", "POST"])
def team_release(request, team_id):
    saving = request.method == "POST"
    try:
        with transaction.atomic(), connection.cursor() as cur:
            actor = current_actor(session_token(request), cur)
            if not actor["is_company_admin"] or not manager(cur, actor):
                raise DeskError(403, "SCOPE", "팀 전체 배정 해제 권한이 없습니다.")
            cid = actor["company_id"]
            cur.execute("SELECT name FROM team WHERE company_id=%s AND team_id=%s", (cid, team_id))
            team = cur.fetchone()
            if not team:
                raise DeskError(404, "TEAM", "소속 회사의 팀을 확인하세요.")
            rows = candidates(cur, cid, team_id, saving)
            signer = signing.Signer(salt="assignment.team-release")
            stamp = signer.signature(json.dumps([cid, actor["staff_user_id"], team_id, rows], default=str))
            waiting = sum(r["assignee_id"] is None for r in rows)
            if not saving:
                return JsonResponse({"team": team[0], "count": len(rows), "waiting": waiting, "stamp": stamp})
            if not rows or stamp != request.POST.get("stamp"):
                raise DeskError(409, "STALE", "대상이나 배정 설정이 변경됐습니다. 다시 확인해 주세요.")
            release_and_refill(cur, actor, rows, team_release=True)
            cur.execute("""
                SELECT coalesce(tm.name,'담당 팀 미지정') AS name, count(*) AS total,
                       count(t.assignee_id) AS assigned
                FROM ticket t LEFT JOIN team tm ON (tm.company_id,tm.team_id)=(t.company_id,t.assigned_team_id)
                WHERE t.company_id=%s AND t.ticket_id=ANY(%s::uuid[])
                GROUP BY tm.team_id,tm.name ORDER BY tm.name
            """, (cid, [str(r["ticket_id"]) for r in rows]))
            return JsonResponse({"count": len(rows), "waiting": waiting, "teams": fetch_rows(cur)})
    except DeskError as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)
