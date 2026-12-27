-- Only with old application code and all document readers and writers paused.
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE knowledge.document_version RENAME COLUMN original_file TO original_docx;
COMMIT;
