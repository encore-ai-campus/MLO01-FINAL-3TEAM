-- Run once after V0002 while category and document writes are paused.
-- Replays skip names already split. Do not replay the bootstrap on a live DB.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30s';
LOCK TABLE knowledge.category, knowledge.document, knowledge.pdf_import_job IN SHARE ROW EXCLUSIVE MODE;
WITH used AS (
    SELECT company_id, category AS name, document_kind
    FROM knowledge.document WHERE category IS NOT NULL
    UNION
    SELECT company_id, category, document_kind FROM knowledge.pdf_import_job
    WHERE state IN ('queued', 'processing') AND document_id IS NULL
), membership AS (
    SELECT company_id, name, bool_or(document_kind = 'customer') AS common,
           bool_or(document_kind = 'internal') AS staff
    FROM used GROUP BY company_id, name
)
UPDATE knowledge.category c
SET customer_active = c.active AND m.common, active = c.active AND m.staff
FROM membership m
WHERE c.company_id=m.company_id AND c.name=m.name AND c.customer_active IS NULL;
-- Empty names stay internal. Disabled names stay disabled in both libraries.
UPDATE knowledge.category SET customer_active=false WHERE customer_active IS NULL;
COMMIT;
