import random

from django.db import connection, transaction

from apps.tickets.action_repository import has_unsettled_reply
from config.database import fetch_rows
from config.http import DeskError

from . import repository as repo
from .capacity import UNLIMITED
from .sentiment import negative_history


def get_policy(cursor, company_id, staff_uuid):
    """Task 10 can read the policy with its assignment transaction cursor."""
    cursor.execute("""
        SELECT coalesce(p.is_enabled,false) AS enabled, coalesce(p.batch_size,1) AS batch_size,
               coalesce(p.refill_mode,'after_all') AS refill_mode
        FROM staff_user s LEFT JOIN staff_assignment_policy p USING(company_id,staff_user_id)
        WHERE s.company_id=%s AND s.staff_user_id=%s
    """, (company_id, staff_uuid))
    return next(iter(fetch_rows(cursor)), None)


def save_policy(cursor, company_id, staff_uuid, policy):
    cursor.execute("""
        INSERT INTO staff_assignment_policy(company_id,staff_user_id,is_enabled,batch_size,refill_mode)
        VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT (company_id,staff_user_id) DO UPDATE SET
            is_enabled=excluded.is_enabled,batch_size=excluded.batch_size,refill_mode=excluded.refill_mode
    """, (company_id, staff_uuid, policy["enabled"], policy["batch_size"], policy["refill_mode"]))


def _next_owner(eligible, negative_counts=None):
    """Update the locked workload snapshot before choosing for the next ticket."""
    candidates = eligible
    if negative_counts is not None:
        fewest = min(negative_counts[p["staff_user_id"]] for p in eligible)
        candidates = [p for p in eligible if negative_counts[p["staff_user_id"]] == fewest]
    minimum = min(p["active_count"] for p in candidates)
    tied = [p for p in candidates if p["active_count"] == minimum]
    owner = tied[0] if len(tied) == 1 else random.choice(tied)
    owner["active_count"] += 1
    if owner["batch_size"] != UNLIMITED and owner["active_count"] >= owner["batch_size"]:
        eligible.remove(owner)
    return owner["staff_user_id"]


def refill_team(cursor, company_id, team_id):
    """Select per ticket, persist in groups under the existing team/staff locks."""
    policies = repo.team_policies(cursor, company_id, team_id)
    # after_all gates entry to this refill, not every pick within it.
    eligible = [
        p for p in policies
        if (p["refill_mode"] == "immediate" or not p["active_count"])
        and (p["batch_size"] == UNLIMITED or p["active_count"] < p["batch_size"])
    ]
    finite_slots = sum(p["batch_size"] - p["active_count"] for p in eligible if p["batch_size"] != UNLIMITED)
    # Bound one transaction by the original total capacity, even during continuous intake.
    budget = finite_slots + (50 if any(p["batch_size"] == UNLIMITED for p in eligible) else 0)
    enabled = bool(eligible and eligible[0].get("sentiment_enabled"))
    counts = None
    total = 0
    while eligible and total < budget:
        limit = min(100, budget - total)
        if enabled:
            rows = repo.lock_waiting(cursor, company_id, team_id, limit, with_labels=True)
            tickets = [ticket for ticket, _ in rows]
        else:
            tickets = repo.lock_waiting(cursor, company_id, team_id, limit)
        if not tickets:
            break
        if enabled:
            owners = []
            for ticket, negative in rows:
                if negative and counts is None:
                    counts, seen = negative_history(cursor, company_id, [p["staff_user_id"] for p in eligible])
                owner = _next_owner(eligible, counts if negative else None)
                owners.append(owner)
                if negative and (owner, ticket) not in seen:
                    counts[owner] += 1
                    seen.add((owner, ticket))
        else:
            owners = [_next_owner(eligible) for _ in tickets]
        repo.assign_locked(cursor, company_id, tickets, owners)
        total += len(tickets)
        if len(tickets) < limit:
            break
    return total


def _refill_previous_owner(company_id, staff_id):
    # The ticket may now belong to another team. Route by the former owner.
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            SELECT team_id FROM staff_user
            WHERE company_id=%s AND staff_user_id=%s
        """, (company_id, staff_id))
        row = cursor.fetchone()
        if row:
            refill_team(cursor, company_id, row[0])


def schedule_reassignment_refill(company_id, before):
    """Only a change of owner on a counted ticket can release capacity."""
    staff_id = before["assignee_id"]
    if staff_id is not None and before["processing_status"] in ("신규", "재문의"):
        transaction.on_commit(lambda: _refill_previous_owner(company_id, staff_id), robust=True)


def refill_after_completion(ticket_id):
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            SELECT company_id,assigned_team_id FROM visible_ticket
            WHERE ticket_id=%s AND (status='답변완료' OR manually_closed_at IS NOT NULL)
        """, (ticket_id,))
        team = cursor.fetchone()
        if team and team[1] is not None:
            refill_team(cursor, *team)


def assignment_result(ticket, outcome):
    return {
        "outcome": outcome,
        "ticket_id": ticket["ticket_id"],
        "category_id": ticket["category_id"],
        "assigned_team_id": ticket["assigned_team_id"],
        "assignee_id": ticket["assignee_id"],
        "review_reason": ticket["category_review_reason"],
    }


def resolve_team(cursor, ticket, category_id):
    if category_id is None:
        return None, "classification_abstained"
    route = repo.category_team(cursor, ticket, category_id)
    if route is None:
        raise DeskError(422, "CATEGORY_OUTSIDE_TICKET_DOMAIN", "티켓 도메인에 속한 카테고리를 선택해 주세요.")
    return route[0], None if route[0] else "no_team_mapping"


def apply_category_result(*, company_id, event_id, preprocess_version, body_version, category_id):
    """The classification worker calls this after mapping its category label to a UUID."""
    version = (body_version, preprocess_version)
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended('ticket-recontact:' || %s,0))",
                       (str(company_id),))
        # The Silver trigger can touch the ticket while projecting a new body version.
        current_version = repo.latest_category_version(cursor, company_id, event_id)
        ticket = repo.lock_result_ticket(cursor, company_id, event_id)
        if ticket is None:
            raise DeskError(404, "TICKET_NOT_FOUND", "티켓을 찾을 수 없습니다.")
        # A counselor may have linked the ticket after the worker selected its job.
        if ticket["inquiry_state"] == "linked":
            return assignment_result(ticket, "linked")
        if ticket["is_category_manual"]:
            return assignment_result(ticket, "manual_preserved")
        if current_version != version:
            return assignment_result(ticket, "stale_result")
        applied = (ticket["category_applied_body_version"], ticket["category_applied_preprocess_version"])
        if applied == version:
            if ticket["category_id"] != category_id:
                raise DeskError(409, "CATEGORY_RESULT_CONFLICT", "같은 본문 버전의 카테고리 결과가 이미 저장됐습니다.")
            return assignment_result(ticket, "already_applied")

        team_id, review_reason = resolve_team(cursor, ticket, category_id)
        can_assign = (ticket["manually_closed_at"] is None and ticket["status"] == "미처리" and ticket["assigned_team_id"] is None
                      and ticket["assignee_id"] is None)
        new_team = team_id if can_assign else ticket["assigned_team_id"]
        ticket_id = ticket["ticket_id"]
        repo.update_category(cursor, ticket_id, category_id, new_team, ticket["assignee_id"],
                             review_reason, version)
        cursor.execute("SELECT voc.resolve_inquiry(%s,%s)", (company_id, ticket_id))
        repo.record_event(cursor, ticket_id, "ticket_category_changed", details={
            "category_before": ticket["category_id"], "category_after": category_id,
            "team_before": ticket["assigned_team_id"], "team_after": new_team,
            "review_reason": review_reason, "body_version": body_version, "preprocess_version": preprocess_version,
        })
        if can_assign and new_team is not None:
            refill_team(cursor, company_id, None if ticket["team_form"] else new_team)
        elif can_assign and review_reason == "no_team_mapping":
            refill_team(cursor, company_id, None)
        current = repo.read_ticket(cursor, company_id, ticket_id)
        return assignment_result(current, "review_required" if current["category_review_reason"] else "applied")


def _refill_destination(company_id, team_id):
    with transaction.atomic(), connection.cursor() as cursor:
        refill_team(cursor, company_id, team_id)


def change_analysis(token, ticket_id, *, category_id=None, sentiment=None, team_id=None, reason="",
                    feature_snapshot_id=None, is_urgent=None, route_version=None,
                    expected_team=None, to_other=False):
    from apps.tickets.category_transfer import check_route, is_other
    from apps.tickets.actions import require_assignee, write_ticket

    with write_ticket(token, ticket_id) as (cursor, actor, locked_ticket):
        company_id = actor["company_id"]
        ticket = repo.read_ticket(cursor, company_id, ticket_id)
        resolving = route_version is not None and is_other(ticket)
        if not (resolving and actor["is_company_admin"]):
            require_assignee(actor, locked_ticket)
        if resolving and (not category_id or not team_id):
            raise DeskError(422, "MISSING_DESTINATION", "기타 문의 재분류 시 카테고리와 담당 부서를 선택하세요.")
        if to_other and (not reason.strip() or team_id or category_id):
            raise DeskError(422, "OTHER_REASON", "기타 문의는 담당 부서 없이 사유를 입력하세요.")
        team_changed = to_other or (team_id is not None and team_id != ticket["assigned_team_id"])
        active = locked_ticket["processing_status"] in ("신규", "재문의")
        if (to_other or resolving) and not active:
            raise DeskError(409, "NOT_ACTIVE", "미처리 문의만 이관할 수 있습니다.")
        if team_id and team_id not in {t["team_id"] for t in repo.team_choices(cursor, company_id)}:
            raise DeskError(422, "INVALID_TEAM", "소속 회사의 부서를 선택해 주세요.")
        if route_version is not None and (category_id or team_changed):
            check_route(cursor, ticket, route_version, category_id, expected_team)
        if team_changed and has_unsettled_reply(cursor, ticket_id):
            raise DeskError(409, "DELIVERY_UNCERTAIN", "답변 발송 결과를 먼저 확인하세요.")

        category_changed = to_other or category_id is not None and (
            ticket["category_id"] != category_id or not ticket["is_category_manual"]
            or ticket["category_review_reason"] is not None
        )
        if category_changed and not to_other:
            categories = repo.category_choices(cursor, ticket["domain_id"], company_id)
            if category_id not in {category["category_id"] for category in categories}:
                raise DeskError(422, "CATEGORY_OUTSIDE_TICKET_DOMAIN", "티켓 도메인에 속한 카테고리를 선택해 주세요.")
        if category_changed:
            repo.save_manual_category(cursor, ticket_id, category_id)

        sentiment_changed = bool(sentiment) and (
            sentiment != ticket["sentiment"]
            or (sentiment in ("긍정", "중립") and sentiment != ticket["displayed_sentiment"])
        )
        if sentiment_changed:
            repo.save_manual_sentiment(cursor, ticket_id, sentiment)
        if team_changed:
            repo.reassign_team(cursor, ticket_id, team_id)
            schedule_reassignment_refill(company_id, locked_ticket)
            if team_id and active:
                transaction.on_commit(lambda: _refill_destination(company_id, team_id), robust=True)
        if not (category_changed or sentiment_changed or team_changed or is_urgent is not None):
            return assignment_result(ticket, "already_applied")
        result = repo.read_ticket(cursor, company_id, ticket_id)
        actor_id = actor["staff_user_id"]
        assignment_changes = {
            "team_before": ticket["assigned_team_id"], "team_after": result["assigned_team_id"],
            "assignee_before": ticket["assignee_id"], "assignee_after": result["assignee_id"],
        }
        if feature_snapshot_id and (category_changed or sentiment_changed or is_urgent is not None):
            cursor.execute("SELECT voc.ticket_feature_uuid(%s)", (ticket_id,))
            current_feature = cursor.fetchone()[0]
            if str(current_feature) != str(feature_snapshot_id):
                feature_snapshot_id = None
        if is_urgent is not None:
            if not feature_snapshot_id:
                raise DeskError(409, "STALE_REVIEW_FEATURE", "입력 버전이 바뀌었습니다. 검수 화면을 다시 열어 주세요.")
            if not reason.strip():
                raise DeskError(422, "REVIEW_REASON_REQUIRED", "긴급 여부를 기록할 때는 검수 사유를 적어 주세요.")
            evidence = repo.record_manual_event(
                cursor, ticket_id, "ticket_training_reviewed", actor=actor_id, reason=reason,
                details={"feature_uuid": feature_snapshot_id, "is_urgent": is_urgent},
            )
            repo.record_training_review(
                cursor, feature_snapshot_id, actor_id, sentiment=sentiment if sentiment_changed else None,
                category_id=category_id if category_id != ticket["category_id"] else None,
                urgent=is_urgent, evidence=evidence,
            )
        destination = "other" if to_other else "team" if team_changed and active else None
        if category_changed:
            repo.record_event(cursor, ticket_id, "ticket_category_changed", actor=actor_id, reason=reason, details={
                **assignment_changes, "feature_uuid": feature_snapshot_id,
                "destination": destination, "source": "analysis_edit",
                "category_before": ticket["category_id"], "category_after": category_id,
                "review_reason": result["category_review_reason"],
            })
        if sentiment_changed:
            repo.record_manual_event(cursor, ticket_id, "ticket_sentiment_changed",
                                     actor=actor_id, reason=reason, details={
                                         "feature_uuid": feature_snapshot_id,
                                         "sentiment_before": ticket["sentiment"], "sentiment_after": sentiment,
                                         "sentiment_base_before": ticket["sentiment_base"],
                                     })
        if team_changed:
            repo.record_manual_event(cursor, ticket_id, "ticket_team_reassigned",
                                     actor=actor_id, reason=reason, details=assignment_changes)
        if destination and reason:
            from apps.tickets.repository import add_memo
            add_memo(cursor, company_id, actor_id, ticket_id, reason)
        return {**assignment_result(result, "applied"), "destination": destination}
