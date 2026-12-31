import hashlib
import json
from secrets import token_urlsafe

from django.db import connection, transaction

from apps.assignment.policy import account_changed
from apps.preferences.repository import company_teams
from config.database import fetch_rows

from .department_policy import effective_restrictions, stored_restrictions

SESSION_SECONDS = 8 * 60 * 60
DASHBOARD_READ = "analytics.read"
DEFAULT_VOC_GRANTS = {
    "admin": ("ticket.read", "ticket.handle", DASHBOARD_READ, "quick_reply.team.edit"),
    "agent": ("ticket.read", "ticket.handle"),
}

TICKET_READ = """
    to_jsonb(s)->>'deactivated_at' IS NULL
    AND coalesce(to_jsonb(s)->>'role','agent') IN ('admin','agent','leader','team_lead','counselor')
    AND EXISTS (
        SELECT FROM staff_permission sp JOIN permission p USING(permission_id)
        WHERE sp.staff_user_id=s.staff_user_id AND p.code='ticket.read'
    )
"""


def token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def find_password_hash(email):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT s.password_hash, c.email_domain
            FROM staff_user s JOIN company c USING(company_id)
            WHERE lower(s.email) = %s AND to_jsonb(s)->>'deactivated_at' IS NULL LIMIT 2
        """, (email,))
        rows = cursor.fetchall()
    if len(rows) == 1:
        password_hash, domain = rows[0]
        if domain and domain.lower() == email.split("@", 1)[1] and (password_hash or "").startswith("$argon2id$"):
            return password_hash
    return None


def issue_session(email, password_hash):
    token = token_urlsafe(32)
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("DELETE FROM staff_session WHERE expires_at <= now()")
        cursor.execute("""
            WITH accounts AS (
                SELECT s.staff_user_id, s.password_hash, c.email_domain
                FROM staff_user s JOIN company c USING(company_id)
                WHERE lower(s.email)=%s AND to_jsonb(s)->>'deactivated_at' IS NULL LIMIT 2 FOR SHARE OF s
            )
            INSERT INTO staff_session(token_hash, staff_user_id, expires_at)
            SELECT %s, staff_user_id, now() + %s * interval '1 second' FROM accounts
            WHERE (SELECT count(*) FROM accounts)=1 AND password_hash=%s AND lower(email_domain)=%s
        """, (email, token_digest(token), SESSION_SECONDS, password_hash, email.split("@", 1)[1]))
        return token if cursor.rowcount == 1 else None


def find_staff(cursor, token, *, include_password=False, lock=False):
    cursor.execute(f"""
        SELECT s.staff_user_id, s.company_id, lower(s.email) AS email,
               {"s.password_hash," if include_password else ""}
               coalesce(s.name, s.email) AS name,
               coalesce(nullif(btrim(to_jsonb(c)->>'name'), ''), c.email_domain) AS company_name,
               to_jsonb(s)->>'role' AS role,
               to_jsonb(s)->>'display_preferences_json' AS display_preferences_json,
               to_jsonb(s)->>'team_id' AS team_id,
               coalesce(to_jsonb(t)->>'restricted_menu_codes', '[]') AS restricted_menu_codes,
               {TICKET_READ} AS can_read,
               EXISTS (SELECT FROM staff_permission sp JOIN permission p USING(permission_id)
                       WHERE sp.staff_user_id=s.staff_user_id AND p.code='ticket.read.all') AS all_categories,
               EXISTS (SELECT FROM staff_permission sp JOIN permission p USING(permission_id)
                       WHERE sp.staff_user_id=s.staff_user_id AND p.code='assignment.team.read')
                   AS team_workload,
               EXISTS (SELECT FROM staff_permission sp JOIN permission p USING(permission_id)
                       WHERE sp.staff_user_id=s.staff_user_id AND p.code IN ('ticket.handle','chat.handle'))
                   AS can_lookup_policy,
               -- Before settings setup the permission does not exist and admins have dashboard access.
               CASE WHEN dashboard.permission_id IS NULL THEN coalesce(to_jsonb(s)->>'role' = 'admin', false)
                    ELSE dashboard_grant.staff_user_id IS NOT NULL END AS can_read_dashboard
        FROM staff_session ses JOIN staff_user s USING(staff_user_id)
        JOIN company c ON c.company_id=s.company_id
        LEFT JOIN team t ON t.company_id=s.company_id AND t.team_id=(to_jsonb(s)->>'team_id')::uuid
        LEFT JOIN permission dashboard ON dashboard.code=%s
        LEFT JOIN staff_permission dashboard_grant ON dashboard_grant.permission_id=dashboard.permission_id
            AND dashboard_grant.staff_user_id=s.staff_user_id
        WHERE ses.token_hash=%s AND ses.expires_at > now()
          AND lower(c.email_domain)=lower(split_part(s.email,'@',2))
          AND to_jsonb(s)->>'deactivated_at' IS NULL
    """ + (" FOR SHARE OF s, ses" if lock else ""), (DASHBOARD_READ, token_digest(token)))
    actor = next(iter(fetch_rows(cursor)), None)
    if actor:
        actor["display_preferences_json"] = json.loads(actor["display_preferences_json"] or "{}")
        actor["restricted_menu_codes"] = effective_restrictions(json.loads(actor["restricted_menu_codes"]))
    return actor


def staff_team_name(cursor, actor):
    cursor.execute("SELECT name FROM team WHERE company_id=%s AND team_id=%s",
                   (actor["company_id"], actor["team_id"]))
    row = cursor.fetchone()
    return row[0] if row else None


def lock_password(cursor, actor):
    cursor.execute("""
        SELECT password_hash FROM staff_user WHERE company_id=%s AND staff_user_id=%s FOR UPDATE
    """, (actor["company_id"], actor["staff_user_id"]))
    row = cursor.fetchone()
    return row[0] if row else None


def session_is_active(cursor, actor, token):
    cursor.execute("""
        SELECT 1 FROM staff_session WHERE staff_user_id=%s AND token_hash=%s AND expires_at > now()
    """, (actor["staff_user_id"], token_digest(token)))
    return cursor.fetchone() is not None


def update_password(cursor, actor, token, password_hash):
    cursor.execute("""
        UPDATE staff_user SET password_hash=%s WHERE company_id=%s AND staff_user_id=%s
    """, (password_hash, actor["company_id"], actor["staff_user_id"]))
    cursor.execute("""
        DELETE FROM staff_session WHERE staff_user_id=%s AND token_hash<>%s
    """, (actor["staff_user_id"], token_digest(token)))


def company_staff(cursor, company_id, *, roles=None, staff_uuid=None, lock=False):
    query = """
        SELECT s.staff_user_id, coalesce(s.name,s.email) AS name, s.email, t.name AS team, to_jsonb(s)->>'role' AS role
        FROM staff_user s LEFT JOIN team t ON t.company_id=s.company_id AND t.team_id=s.team_id
        WHERE s.company_id=%s AND to_jsonb(s)->>'deactivated_at' IS NULL
    """
    params = [company_id]
    if roles is not None:
        query += " AND coalesce(s.role,'agent')=ANY(%s)"
        params.append(list(roles))
    if staff_uuid is not None:
        query += " AND s.staff_user_id=%s"
        params.append(staff_uuid)
    query += " ORDER BY name,s.staff_user_id"
    if lock:
        query += " FOR UPDATE OF s"
    cursor.execute(query, params)
    return fetch_rows(cursor)


def company_employee(cursor, company_id, staff_uuid, *, lock=False):
    query = """
        SELECT staff_user_id, coalesce(name,email) AS name, email, role, team_id
        FROM staff_user AS s WHERE company_id=%s AND staff_user_id=%s
          AND to_jsonb(s)->>'deactivated_at' IS NULL
    """
    cursor.execute(query + (" FOR UPDATE" if lock else ""), (company_id, staff_uuid))
    return next(iter(fetch_rows(cursor)), None)


def account_options(cursor, company_id):
    cursor.execute("SELECT email_domain FROM company WHERE company_id=%s", (company_id,))
    domain = cursor.fetchone()[0]
    return domain, [(str(key), name) for key, name in company_teams(cursor, company_id)]


def department_overview(cursor, company_id, *, team_id=None):
    cursor.execute("""
        SELECT t.team_id, t.name, count(s.staff_user_id) AS member_count
        FROM team t
        LEFT JOIN staff_user s ON s.company_id=t.company_id AND s.team_id=t.team_id
        WHERE t.company_id=%s AND (%s::uuid IS NULL OR t.team_id=%s)
        GROUP BY t.team_id, t.name
        ORDER BY t.name, t.team_id
    """, (company_id, team_id, team_id))
    return list(fetch_rows(cursor))


def department_restrictions(cursor, company_id, team_id):
    cursor.execute("""
        SELECT coalesce(to_jsonb(team)->>'restricted_menu_codes', '[]')
        FROM team WHERE company_id=%s AND team_id=%s
    """, (company_id, team_id))
    return effective_restrictions(json.loads(cursor.fetchone()[0]))


def save_department_restrictions(cursor, company_id, team_id, codes):
    cursor.execute("""
        UPDATE team SET restricted_menu_codes=%s::jsonb WHERE company_id=%s AND team_id=%s
    """, (json.dumps(stored_restrictions(codes)), company_id, team_id))


def company_department(cursor, company_id, team_id, *, lock=False):
    query = "SELECT name FROM team WHERE company_id=%s AND team_id=%s"
    cursor.execute(query + (" FOR UPDATE" if lock else ""), (company_id, team_id))
    row = cursor.fetchone()
    return row[0] if row else None


def save_department(cursor, company_id, team_id, name):
    cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended('team:' || %s::text, 0))", (company_id,))
    cursor.execute("""
        SELECT 1 FROM team
        WHERE company_id=%s AND lower(trim(name))=lower(%s)
          AND team_id IS DISTINCT FROM %s::uuid
    """, (company_id, name, team_id))
    if cursor.fetchone():
        return False
    if team_id is None:
        cursor.execute("INSERT INTO team(company_id,name) VALUES (%s,%s)", (company_id, name))
    else:
        cursor.execute("UPDATE team SET name=%s WHERE company_id=%s AND team_id=%s", (name, company_id, team_id))
    return True


def delete_department(cursor, company_id, team_id):
    cursor.execute("SELECT 1 FROM staff_user WHERE company_id=%s AND team_id=%s LIMIT 1",
                   (company_id, team_id))
    if cursor.fetchone():
        return False
    # These company-owned records would otherwise be removed by cascading foreign keys.
    for table in ("ticket_category_team_route", "quick_reply", "messenger_destination"):
        cursor.execute("SELECT to_regclass(%s)", (table,))
        if cursor.fetchone()[0]:
            cursor.execute(f"SELECT 1 FROM {table} WHERE company_id=%s AND team_id=%s LIMIT 1", (company_id, team_id))
            if cursor.fetchone():
                return False
    cursor.execute("DELETE FROM team WHERE company_id=%s AND team_id=%s", (company_id, team_id))
    return True


def account_email_available(cursor, email, exclude_id=None):
    cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (email,))
    cursor.execute("""
        SELECT 1 FROM staff_user AS s WHERE lower(email)=%s AND deactivated_at IS NULL
          AND staff_user_id IS DISTINCT FROM %s::uuid
    """, (email, exclude_id))
    return cursor.fetchone() is None


def create_company_account(cursor, actor, data, password_hash):
    company_id = actor["company_id"]
    cursor.execute("""
        INSERT INTO staff_user(company_id,team_id,email,name,password_hash,role)
        VALUES (%s,%s,%s,%s,%s,%s) RETURNING staff_user_id
    """, (company_id, data["team_id"] or None, data["email"], data["name"], password_hash, data["role"]))
    staff_id = cursor.fetchone()[0]
    account_changed(cursor, company_id, staff_id, data["role"])
    codes = DEFAULT_VOC_GRANTS.get(data["role"], ())
    return not codes or set_work_permissions(cursor, company_id, staff_id, codes, codes)


def update_company_account(cursor, company_id, target, data):
    staff_id = target["staff_user_id"]
    old_role = target["role"]
    role = data.get("role", old_role)
    cursor.execute("""
        UPDATE staff_user SET email=%s, name=%s, team_id=%s, role=%s
        WHERE company_id=%s AND staff_user_id=%s AND deactivated_at IS NULL
    """, (data["email"], data["name"], data["team_id"] or None, role, company_id, staff_id))
    if str(target["team_id"] or "") != str(data["team_id"] or "") or role != old_role:
        account_changed(cursor, company_id, staff_id, role)
    if role != old_role:
        codes = DEFAULT_VOC_GRANTS.get(role, ())
        managed = (*DEFAULT_VOC_GRANTS["admin"], "chat.handle")
        if not set_work_permissions(cursor, company_id, staff_id, managed, codes):
            return False
    if role != old_role or data["email"] != target["email"]:
        cursor.execute("DELETE FROM staff_session WHERE staff_user_id=%s", (staff_id,))
    return True


def deactivate_company_account(cursor, company_id, staff_id):
    cursor.execute("""
        UPDATE staff_user SET deactivated_at=now() WHERE company_id=%s AND staff_user_id=%s
    """, (company_id, staff_id))
    cursor.execute("DELETE FROM staff_session WHERE staff_user_id=%s", (staff_id,))


def has_pending_work(cursor, company_id, staff_id):
    cursor.execute("""
        SELECT EXISTS (
            SELECT FROM ticket
            WHERE company_id=%s AND assignee_id=%s AND status<>'답변완료' AND inquiry_state IS DISTINCT FROM 'linked'
              AND manually_closed_at IS NULL
        ) OR EXISTS (
            SELECT FROM collab_request r JOIN ticket t USING(ticket_id)
            WHERE t.company_id=%s AND r.recipient_id=%s
              AND (r.status='pending' OR (r.request_type='review' AND r.status='accepted'))
        )
    """, (company_id, staff_id, company_id, staff_id))
    return cursor.fetchone()[0]


def work_permissions(cursor, company_id, staff_uuid, codes):
    cursor.execute("""
        SELECT p.code FROM permission p
        JOIN staff_permission sp USING(permission_id)
        JOIN staff_user s USING(staff_user_id)
        WHERE s.company_id=%s AND s.staff_user_id=%s AND p.code=ANY(%s)
        ORDER BY p.code
    """, (company_id, staff_uuid, list(codes)))
    return [row[0] for row in cursor.fetchall()]


def set_work_permissions(cursor, company_id, staff_uuid, managed_codes, granted_codes):
    cursor.execute("SELECT code FROM permission WHERE code=ANY(%s) FOR KEY SHARE", (list(managed_codes),))
    if len(cursor.fetchall()) != len(managed_codes):
        return False
    cursor.execute("""
        DELETE FROM staff_permission sp USING permission p, staff_user s
        WHERE sp.permission_id=p.permission_id AND sp.staff_user_id=s.staff_user_id
          AND s.company_id=%s AND s.staff_user_id=%s
          AND p.code=ANY(%s) AND NOT (p.code=ANY(%s))
    """, (company_id, staff_uuid, list(managed_codes), list(granted_codes)))
    cursor.execute("""
        INSERT INTO staff_permission(staff_user_id,permission_id)
        SELECT s.staff_user_id,p.permission_id FROM staff_user s CROSS JOIN permission p
        WHERE s.company_id=%s AND s.staff_user_id=%s AND p.code=ANY(%s)
        ON CONFLICT DO NOTHING
    """, (company_id, staff_uuid, list(granted_codes)))
    return True


def revoke(token):
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM staff_session WHERE token_hash=%s", (token_digest(token),))
