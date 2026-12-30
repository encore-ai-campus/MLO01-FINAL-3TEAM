"""Deliver committed category decisions to the assignment service, in the same database."""
import time
from uuid import UUID

from django.core.management.base import BaseCommand
from django.db import close_old_connections, connection, transaction

from apps.assignment import repository as repo
from apps.assignment.repository import ASSIGNABLE_INQUIRY
from apps.assignment.workload_cache import workload_changed
from apps.assignment.services import apply_category_result, refill_team


def assign_next(company, version):
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(f"""
            SELECT j.request_id,j.event_id,j.preprocess_version,j.body_version,p.value::uuid,p.request_id
            FROM voc.classification_job j
            LEFT JOIN voc.classification_projection p ON p.request_id=j.request_id AND p.status='succeeded'
            WHERE j.company_id=%s AND j.model_version=%s AND j.analysis_kind='category'
              AND j.state='succeeded' AND j.applied AND j.assignment_checked_at IS NULL
              AND EXISTS (SELECT FROM visible_ticket t WHERE t.company_id=j.company_id AND t.source_event_id=j.event_id
                          AND {ASSIGNABLE_INQUIRY})
            ORDER BY j.finished_at,j.request_id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
        """, (company, version))
        row = cursor.fetchone()
        if row is None:
            return False
        request_id, event, preprocess, body, category, current_projection = row
        if current_projection:
            apply_category_result(company_id=company, event_id=event, preprocess_version=preprocess,
                                  body_version=body, category_id=category)
        cursor.execute("UPDATE voc.classification_job SET assignment_checked_at=clock_timestamp() WHERE request_id=%s",
                       (request_id,))
        return True


def assign_form_tickets(company):
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(f"""
            SELECT 1 FROM ticket t WHERE ({repo.UNMAPPED_WAITING}) OR ({repo.FORM_WAITING} AND (
                (t.assigned_team_id IS NOT NULL AND t.assignee_id IS NULL) OR
                (t.assigned_team_id IS NULL AND EXISTS (
                    SELECT FROM ticket_category_team_route r
                    WHERE (r.company_id,r.domain_id,r.category_id)=(t.company_id,t.domain_id,t.category_id)))))
            LIMIT 1
        """, (company, company))
        if not cursor.fetchone():
            return False
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended('ticket-recontact:' || %s,0))", (str(company),))
        recovered = repo.route_recovered(cursor, company)
        for ticket_id, team_id, category in recovered:
            repo.record_event(cursor, ticket_id, "ticket_category_changed", details={
                "category_after": category, "team_after": team_id, "source": "mapping_restored",
            })
        for team_id in sorted({row[1] for row in recovered}):
            refill_team(cursor, company, team_id)
        routed = repo.route_waiting_forms(cursor, company)
        for ticket_id, team_id, category in routed:
            repo.record_event(cursor, ticket_id, "ticket_category_changed", details={
                "category_after": category, "team_after": team_id, "source": "discord_form",
            })
        if recovered or routed:
            workload_changed(company)
        assigned = refill_team(cursor, company, None)
        return bool(recovered or routed or assigned)


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument("--company", required=True, type=UUID)
        parser.add_argument("--model-version", required=True)
        parser.add_argument("--once", action="store_true", help="Drain available decisions and exit")

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            forms = assign_form_tickets(options["company"])
            classified = assign_next(options["company"], options["model_version"])
            if not forms and not classified:
                if options["once"]:
                    return
                time.sleep(0.5)
