from uuid import UUID

from config.database import fetch_rows, read_snapshot
from config.http import DeskError
from django.db import connection, transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from apps.accounts.presentation.views import session_token
from apps.assignment.sentiment import negative_history
from apps.accounts.repository import work_permissions
from apps.accounts.roles import VOC_ROLES
from apps.accounts.services import current_actor
from apps.assignment.services import UNLIMITED, schedule_reassignment_refill
from apps.tickets import action_repository as repo
from apps.tickets.actions import write_ticket
from apps.tickets.repository import TICKET_COLUMNS, TICKET_FROM

from ..capacity import ACTIVE, manual_snapshot

ROOT = "/settings/workload/"


def metrics(members):
    held = sum(p["held"] for p in members)
    unlimited = any(p["cap"] == UNLIMITED for p in members)
    cap = sum(p["cap"] for p in members)
    return dict(
        held=held,
        count=len(members),
        enabled=sum(p["auto"] for p in members),
        full=sum(p["held"] >= p["cap"] for p in members if p["cap"] != UNLIMITED),
        limit="무제한" if unlimited else cap,
        pct=None if unlimited or not cap else min(100, round(held * 100 / cap, 1)),
    )


@never_cache
@require_GET
def workload(request):
    with connection.cursor() as cur:
        actor = current_actor(session_token(request), cur)
        admin = actor["is_company_admin"]
        own = actor["team_id"]
        if (
            not actor["can_read"]
            or {"tickets", "operations"}.intersection(actor["restricted_menu_codes"])
            or not (admin or (own and actor["team_workload"]))
        ):
            raise DeskError(403, "WORKLOAD_DENIED", "업무 현황을 조회할 권한이 없습니다.")
        cid = actor["company_id"]
        key = request.GET.get("team", "") if admin else own
        if not admin and request.GET.get("team", own) != own:
            raise DeskError(403, "WORKLOAD_TEAM", "소속 팀만 조회할 수 있습니다.")
        can_manage = manager(cur, actor)

    scope = None if admin else own
    waiting = request.GET.get("waiting") == "1"
    person = "" if waiting else request.GET.get("staff", "")
    data = _load_workload(cid, scope, key, person, waiting)
    template = "assignment/workload_rows.html" if request.GET.get("fragment") == "1" else "assignment/workload.html"
    return render(request, template, dict(
        data, actor=actor, admin=admin, active="settings", management_section="work",
        management_tab="workload", can_manage=can_manage, waiting=waiting,
        root=ROOT, now=timezone.localtime(),
    ))


def _load_workload(cid, scope, key, person, waiting):
    with read_snapshot() as cur:
        cur.execute(
            """SELECT team_id,name FROM team WHERE company_id=%s
                       AND (%s::uuid IS NULL OR team_id=%s) ORDER BY name,team_id""",
            (cid, scope, scope),
        )
        teams = {str(t["team_id"]): dict(t, people=[], waiting=0) for t in fetch_rows(cur)}
        cur.execute(
            f"""SELECT s.staff_user_id, s.team_id,coalesce(s.name,s.email) AS name,s.email,
                    coalesce(p.batch_size,1) AS cap,coalesce(p.is_enabled,false) AS auto,
                    count(t.ticket_id) AS held
                FROM staff_user s LEFT JOIN staff_assignment_policy p USING(company_id,staff_user_id)
                LEFT JOIN visible_ticket t ON t.company_id=s.company_id AND t.assignee_id=s.staff_user_id
                  AND {ACTIVE}
                WHERE s.company_id=%s AND (%s::uuid IS NULL OR s.team_id=%s)
                   AND s.deactivated_at IS NULL AND coalesce(s.role,'agent')=ANY(%s)
                GROUP BY s.staff_user_id,p.batch_size,p.is_enabled
                HAVING coalesce(s.role,'agent')!='admin' OR p.is_enabled OR count(t.ticket_id)>0
                ORDER BY name,s.staff_user_id""",
            (cid, scope, scope, list(VOC_ROLES)),
        )
        for p in fetch_rows(cur):
            k = str(p["team_id"] or "none")
            if k == "none":
                teams.setdefault(k, dict(name="소속 팀 없음", people=[], waiting=0))
            if k in teams:
                p.update(metrics([p]))
                p["over"] = p["cap"] != UNLIMITED and p["held"] > p["cap"]
                teams[k]["people"].append(p)
        cur.execute(
            f"""SELECT assigned_team_id,count(*) AS n FROM visible_ticket t WHERE company_id=%s
              AND assignee_id IS NULL AND {ACTIVE} AND (agent_state IS NULL OR agent_state='HANDOFF')
              AND (%s::uuid IS NULL OR assigned_team_id=%s) GROUP BY assigned_team_id""",
            (cid, scope, scope),
        )
        for tid, n in cur.fetchall():
            k = str(tid or "none")
            if k == "none":
                teams.setdefault(k, dict(name="소속 팀 없음", people=[], waiting=0))
            if k in teams:
                teams[k]["waiting"] = n
        for k, t in teams.items():
            t.update(metrics(t["people"]), key=k)
        selected = teams.get(key)
        if key and not selected:
            raise DeskError(404, "WORKLOAD_MISSING", "팀을 찾을 수 없습니다.")
        groups = [selected] if selected else list(teams.values())
        members = [p for t in groups for p in t["people"]]
        member = None
        tickets = []
        if waiting:
            where = ""
            args = [cid]
            if selected:
                where = " AND t.assigned_team_id IS NOT DISTINCT FROM %s::uuid"
                args.append(selected.get("team_id"))
            cur.execute(
                "SELECT "
                + TICKET_COLUMNS
                + TICKET_FROM
                + f"""
                WHERE t.company_id=%s AND t.assignee_id IS NULL AND {ACTIVE}
                AND (t.agent_state IS NULL OR t.agent_state='HANDOFF') {where}
                ORDER BY t.created_at,t.ticket_number""",
                args,
            )
            tickets = fetch_rows(cur)
        elif person:
            member = next((p for p in members if str(p["staff_user_id"]) == person), None)
            if not selected or not member:
                raise DeskError(404, "WORKLOAD_MISSING", "팀원을 찾을 수 없습니다.")
            cur.execute(
                "SELECT "
                + TICKET_COLUMNS
                + TICKET_FROM
                + f"""
                WHERE t.company_id=%s AND t.assignee_id=%s AND {ACTIVE}
                ORDER BY t.created_at,t.ticket_number""",
                (cid, person),
            )
            tickets = fetch_rows(cur)
        if selected and not waiting and members:
            counts, _ = negative_history(cur, cid, [p["staff_user_id"] for p in members])
            for p in members:
                p["negative_today"] = counts.get(p["staff_user_id"], 0)
        summary = metrics(members)
        summary["waiting"] = sum(t["waiting"] for t in groups)
    return dict(
        teams=groups, selected=selected, member=member, tickets=tickets,
        summary=summary,
    )


def manager(cur, actor):
    if not actor["can_read"] or {"tickets", "operations"}.intersection(actor["restricted_menu_codes"]):
        return False
    if not actor["is_company_admin"]:
        if not (
            actor["team_id"]
            and actor["team_workload"]
            and work_permissions(cur, actor["company_id"], actor["staff_user_id"], ["assignment.team.manage"])
        ):
            return False
    return repo.can_conduct(cur, actor)


def validate_change(cur, actor, ticket):
    cid = actor["company_id"]
    team = ticket["assigned_team_id"]
    previous = ticket["assignee_id"]
    if previous and not actor["is_company_admin"]:
        cur.execute(
            "SELECT 1 FROM staff_user WHERE company_id=%s AND staff_user_id=%s AND team_id=%s FOR SHARE",
            (cid, previous, team),
        )
        if not cur.fetchone():
            raise DeskError(403, "SCOPE", "현재 담당자가 다른 팀 소속입니다.")
    if ticket["processing_status"] not in ("신규", "재문의") or ticket["inquiry_state"] in (
        "review",
        "classifying",
    ):
        raise DeskError(
            409, "STATE", "처리 상태를 확인해 주세요. 검토 중이거나 완료된 문의는 변경할 수 없습니다."
        )
    if repo.has_unsettled_reply(cur, ticket["ticket_id"]):
        raise DeskError(409, "REPLY", "답변 발송 결과를 확인한 뒤 변경해 주세요.")


def eligible(cur, actor, ticket, recipient=None):
    cid = actor["company_id"]
    team = ticket["assigned_team_id"]
    previous = ticket["assignee_id"]
    validate_change(cur, actor, ticket)
    if recipient:
        cur.execute(
            "SELECT 1 FROM staff_user WHERE company_id=%s AND staff_user_id=%s FOR UPDATE", (cid, recipient)
        )
        if not cur.fetchone():
            raise DeskError(422, "RECIPIENT", "담당자를 다시 선택해 주세요.")
    cur.execute(
        f"""SELECT s.staff_user_id AS id, coalesce(s.name,s.email) AS name, s.email,
            s.team_id, tm.name AS team, coalesce(p.batch_size,1) AS cap,
            (SELECT count(*) FROM visible_ticket t WHERE t.company_id=s.company_id
             AND t.assignee_id=s.staff_user_id AND {ACTIVE}) AS held
        FROM staff_user s LEFT JOIN team tm ON tm.company_id=s.company_id AND tm.team_id=s.team_id
        LEFT JOIN staff_assignment_policy p ON p.company_id=s.company_id AND p.staff_user_id=s.staff_user_id
        WHERE s.company_id=%s AND {repo.CONDUCT}
          AND (%s::uuid IS NULL OR s.team_id=%s) AND s.staff_user_id IS DISTINCT FROM %s::uuid
          AND (%s::uuid IS NULL OR s.staff_user_id=%s)
        ORDER BY tm.name,name,s.staff_user_id""",
        (cid, team, team, previous, recipient, recipient),
    )
    return fetch_rows(cur)


@never_cache
@require_http_methods(["GET", "POST"])
def manage_ticket(request, ticket_id):
    saving = request.method == "POST"
    data = request.POST if saving else request.GET
    try:
        with write_ticket(session_token(request), ticket_id) as (cur, actor, ticket):
            if not manager(cur, actor) or (
                not actor["is_company_admin"] and str(ticket["assigned_team_id"]) != actor["team_id"]
            ):
                raise DeskError(403, "SCOPE", "이 팀의 담당자를 변경할 권한이 없습니다.")
            if str(ticket["assignee_id"] or "") != data.get("expected"):
                raise DeskError(409, "CHANGED", "담당자가 이미 변경됐습니다. 목록을 새로고침해 주세요.")
            if not saving:
                return JsonResponse({"choices": eligible(cur, actor, ticket)})

            try:
                recipient = UUID(data.get("recipient", ""))
            except ValueError:
                raise DeskError(422, "RECIPIENT", "담당자를 선택해 주세요.")
            options = eligible(cur, actor, ticket, recipient)
            if not options:
                raise DeskError(422, "RECIPIENT", "같은 팀에서 상담 권한이 있는 다른 팀원을 선택해 주세요.")
            target = options[0]
            audit = manual_snapshot(cur, actor, ticket, recipient, "workload")
            reason = request.POST.get("reason", "").strip()
            if len(reason) > 500:
                raise DeskError(422, "REASON", "사유는 500자까지 입력해 주세요.")
            cur.execute(
                """UPDATE ticket SET assignee_id=%s,assigned_team_id=%s,updated_at=now()
                WHERE ticket_id=%s AND company_id=%s""",
                (recipient, target["team_id"], ticket_id, actor["company_id"]),
            )
            cur.execute(
                "INSERT INTO event_type(code) VALUES ('ticket_manually_assigned') ON CONFLICT (code) DO NOTHING"
            )
            repo.add_event(
                cur, ticket_id, actor, "ticket_manually_assigned", recipient=recipient, reason=reason or None, capacity=audit
            )
            schedule_reassignment_refill(actor["company_id"], ticket)
            return JsonResponse({"name": target["name"], "number": ticket["ticket_number"]})
    except DeskError as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)

def release_and_refill(cur, actor, rows, *, team_release=False):
    from ..repository import route_released
    from ..services import refill_team

    cid = actor["company_id"]
    ids = [str(r["ticket_id"]) for r in rows]
    owners = [str(r["assignee_id"]) for r in rows if r["assignee_id"]]
    cur.execute("SELECT DISTINCT team_id FROM staff_user WHERE company_id=%s AND staff_user_id=ANY(%s::uuid[])",
                (cid, owners))
    teams = {team for team, in cur.fetchall() if team}
    cur.execute("""
        UPDATE ticket SET assignee_id=NULL, updated_at=clock_timestamp()
        WHERE company_id=%s AND ticket_id=ANY(%s::uuid[])
    """, (cid, ids))
    routes = route_released(cur, cid, ids)
    if team_release and any(routes.get(r["ticket_id"]) != r["destination"] for r in rows):
        raise DeskError(409, "STALE", "담당 팀 설정이 변경됐습니다. 다시 확인해 주세요.")
    teams.update(team for team in routes.values() if team)
    cur.execute("INSERT INTO event_type(code) VALUES ('ticket_unassigned') ON CONFLICT (code) DO NOTHING")
    cur.execute("""
        INSERT INTO ticket_event(ticket_id,event_type_id,actor_id,detail_json,created_at)
        SELECT t.ticket_id,e.event_type_id,%s,
               jsonb_build_object('previous_owner',b.owner,'team_before',b.team,
                                  'team_after',t.assigned_team_id,'team_release',%s::boolean),clock_timestamp()
        FROM unnest(%s::uuid[],%s::uuid[],%s::uuid[]) AS b(id,owner,team)
        JOIN ticket t ON t.ticket_id=b.id CROSS JOIN event_type e
        WHERE t.company_id=%s AND e.code='ticket_unassigned'
    """, (actor["staff_user_id"], team_release, ids, [r["assignee_id"] for r in rows],
          [r["assigned_team_id"] for r in rows], cid))
    # Release the whole batch before checking FIFO, limits and after-all eligibility.
    for team in sorted(teams, key=str):
        refill_team(cur, cid, team)
    refill_team(cur, cid, None)


@never_cache
@require_http_methods(["POST"])
def release_tickets(request):
    try:
        ids = sorted({UUID(v) for v in request.POST.getlist("ticket")})
        expected = UUID(request.POST.get("expected", ""))
        if not 1 <= len(ids) <= 100:
            raise ValueError
    except ValueError:
        return JsonResponse({"error": "담당자와 선택한 티켓(1~100건)을 확인하세요."}, status=422)

    rows = []
    try:
        with transaction.atomic(), connection.cursor() as cur:
            actor = current_actor(session_token(request), cur)
            cid = actor["company_id"]
            if not manager(cur, actor):
                raise DeskError(403, "SCOPE", "배정을 해제할 권한이 없습니다.")
            for tid in ids:
                ticket = repo.lock_ticket(cur, actor, tid)
                if ticket is None:
                    raise DeskError(404, "MISSING", "티켓을 찾을 수 없습니다.")
                team = ticket["assigned_team_id"]
                if not actor["is_company_admin"] and str(team) != actor["team_id"]:
                    raise DeskError(403, "SCOPE", "이 팀의 배정을 해제할 권한이 없습니다.")
                if str(ticket["assignee_id"]) != str(expected):
                    raise DeskError(409, "CHANGED", "담당자가 변경됐습니다. 새로고침해 주세요.")
                validate_change(cur, actor, ticket)
                rows.append(ticket)
            release_and_refill(cur, actor, rows)
            cur.execute("""
                SELECT count(assignee_id),count(*) FILTER (WHERE assignee_id=%s)
                FROM ticket WHERE company_id=%s AND ticket_id=ANY(%s::uuid[])
            """, (expected, cid, [str(tid) for tid in ids]))
            assigned, returned = cur.fetchone()
        return JsonResponse({"count": len(ids), "assigned": assigned, "returned": returned})
    except DeskError as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)
