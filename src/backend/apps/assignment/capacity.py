"""Shared active workload for automatic admission and manual assignment history."""

UNLIMITED = 2_147_483_647
ACTIVE = """t.status<>'답변완료' AND t.inquiry_state IS DISTINCT FROM 'linked'
            AND t.manually_closed_at IS NULL"""


def lock_recipients(cur, company, *, team=None, person=None):
    # Count in a separate READ COMMITTED statement after any competing writer commits.
    condition, args = "", [company]
    if person is not None:
        condition = " AND s.staff_user_id=%s"
        args.append(person)
    elif team is not None:
        condition = " AND s.team_id=%s"
        args.append(team)
    cur.execute("""SELECT s.staff_user_id FROM staff_user s
                   WHERE s.company_id=%s""" + condition +
                " ORDER BY s.staff_user_id FOR NO KEY UPDATE OF s", args)
    cur.fetchall()


def manual_snapshot(cur, actor, ticket, recipient, route):
    """Serialize with automatic refill, but never gate a manual action on workload."""
    company = actor["company_id"]
    lock_recipients(cur, company, person=recipient)
    cur.execute(f"""
        SELECT coalesce(p.batch_size,1),
               (SELECT count(*) FROM visible_ticket t WHERE t.company_id=s.company_id
                AND t.assignee_id=s.staff_user_id AND {ACTIVE})
        FROM staff_user s LEFT JOIN staff_assignment_policy p USING(company_id,staff_user_id)
        WHERE s.company_id=%s AND s.staff_user_id=%s
    """, (company, recipient))
    cap, held = cur.fetchone()
    increment = int(ticket["status"] != "답변완료" and str(ticket["assignee_id"]) != str(recipient))
    return dict(route=route, held_before=held, held_after=held+increment,
                capacity=None if cap == UNLIMITED else cap)
