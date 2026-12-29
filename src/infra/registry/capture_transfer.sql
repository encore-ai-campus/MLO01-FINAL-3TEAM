-- DBA only. Install before MCP preflight. Collectors may only SELECT ownership.
CREATE TABLE IF NOT EXISTS voc.capture_owner (
    source_key text PRIMARY KEY,
    generation bigint NOT NULL,
    writer text NOT NULL CHECK (writer IN ('legacy','mcp','stopped')),
    approved_config text
);
-- A generation can never be reused, including during rollback.
CREATE OR REPLACE FUNCTION voc.check_capture_transfer() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.generation <= 0 OR (NEW.writer = 'mcp' AND
       (NEW.approved_config IS NULL OR NEW.approved_config !~ '^[0-9a-f]{64}$')) THEN
        RAISE EXCEPTION 'Invalid capture generation or approval';
    END IF;
    IF TG_OP = 'INSERT' THEN RETURN NEW; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(OLD.source_key,419));
    IF NEW.source_key <> OLD.source_key OR NEW.generation <> OLD.generation + 1
       OR (OLD.writer <> 'stopped' AND NEW.writer <> 'stopped') THEN
        RAISE EXCEPTION 'Stop and drain capture before transfer';
    END IF;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER capture_transfer BEFORE INSERT OR UPDATE ON voc.capture_owner
    FOR EACH ROW EXECUTE FUNCTION voc.check_capture_transfer();
