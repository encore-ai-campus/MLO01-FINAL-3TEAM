import json

from apps.accounts.roles import VOC_ROLES

from .workload_cache import workload_changed


def sync(cur, cid, target=None, override=None):
    """Resolve per-field overrides into the columns used by the existing allocator."""
    workload_changed(cid)
    cur.execute(
        """
        WITH candidates AS (
            SELECT s.company_id, s.staff_user_id, coalesce(c.assignment_defaults,'{"enabled":false,"batch_size":1,"refill_mode":"after_all"}'::jsonb) AS defaults,
                   coalesce(t.assignment_overrides,'{}'::jsonb) AS team_rule,
                   coalesce(%s::jsonb,p.assignment_overrides,
                        CASE WHEN p.staff_user_id IS NOT NULL THEN jsonb_build_object(
                            'enabled',p.is_enabled,'batch_size',p.batch_size,'refill_mode',p.refill_mode) END,'{}'::jsonb) AS personal
            FROM staff_user s JOIN company c USING(company_id)
            LEFT JOIN team t ON (t.company_id,t.team_id)=(s.company_id,s.team_id)
            LEFT JOIN staff_assignment_policy p ON (p.company_id,p.staff_user_id)=(s.company_id,s.staff_user_id)
            WHERE s.company_id=%s AND coalesce(s.role,'agent')=ANY(%s)
              AND (%s::uuid IS NULL OR s.staff_user_id=%s)
        ), effective AS (
            SELECT *,defaults || team_rule || personal AS rule FROM candidates
        )
        INSERT INTO staff_assignment_policy AS old
          (company_id,staff_user_id,is_enabled,batch_size,refill_mode,assignment_overrides)
        SELECT company_id,staff_user_id,(rule->>'enabled')::boolean,(rule->>'batch_size')::integer,
               CASE WHEN (rule->>'batch_size')::integer=2147483647 THEN 'immediate'
                    ELSE rule->>'refill_mode' END,personal
        FROM effective ORDER BY staff_user_id
        ON CONFLICT (company_id,staff_user_id) DO UPDATE SET
           is_enabled=excluded.is_enabled,batch_size=excluded.batch_size,
           refill_mode=excluded.refill_mode,assignment_overrides=excluded.assignment_overrides
        WHERE (old.is_enabled,old.batch_size,old.refill_mode,old.assignment_overrides)
          IS DISTINCT FROM (excluded.is_enabled,excluded.batch_size,excluded.refill_mode,excluded.assignment_overrides)
    """,
        (json.dumps(override) if override is not None else None, cid, list(VOC_ROLES), target, target),
    )


def account_changed(cur, cid, uid, role):
    cur.execute(
        "SELECT assignment_defaults IS NOT NULL FROM company WHERE company_id=%s FOR NO KEY UPDATE", (cid,)
    )
    if not cur.fetchone()[0]:
        workload_changed(cid)
        return
    sync(cur, cid, uid, {"enabled": False} if role == "admin" else {})


def adopt_defaults(cur, cid, rule):
    # A legacy row contains effective values, not the origin of each setting.
    cur.execute(
        """
        UPDATE staff_assignment_policy SET assignment_overrides=jsonb_strip_nulls(
            jsonb_build_object('enabled',CASE WHEN NOT is_enabled OR is_enabled<>%s THEN is_enabled END,
                               'batch_size',nullif(batch_size,%s),'refill_mode',nullif(refill_mode,%s)))
        WHERE company_id=%s AND assignment_overrides IS NULL
    """,
        (rule["enabled"], rule["batch_size"], rule["refill_mode"], cid),
    )
    cur.execute(
        """INSERT INTO staff_assignment_policy
        (company_id,staff_user_id,is_enabled,batch_size,refill_mode,assignment_overrides)
        SELECT company_id,staff_user_id,false,1,'after_all','{"enabled":false}' FROM staff_user
        WHERE company_id=%s AND role='admin' ON CONFLICT DO NOTHING""",
        (cid,),
    )
