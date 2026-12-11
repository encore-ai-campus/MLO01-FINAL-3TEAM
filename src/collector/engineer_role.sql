BEGIN;

DO $role$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'engineer') THEN
        CREATE ROLE engineer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
    END IF;
END
$role$;

REVOKE ALL PRIVILEGES ON TABLE public.ticket FROM engineer;

DO $check$
BEGIN
    IF EXISTS (
        SELECT FROM pg_roles granted
        WHERE pg_has_role('engineer', granted.oid, 'MEMBER')
          AND (
              granted.rolsuper OR granted.rolcreaterole
              OR has_table_privilege(granted.oid, 'public.ticket',
                                     'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
              OR has_any_column_privilege(granted.oid, 'public.ticket', 'SELECT, INSERT, UPDATE, REFERENCES')
          )
    ) THEN
        RAISE EXCEPTION 'engineer can still reach public.ticket through ownership, PUBLIC, or a role membership';
    END IF;
END
$check$;

COMMIT;
