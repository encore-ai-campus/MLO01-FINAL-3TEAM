-- Optional DBA provisioning template, never executed by the evaluator or PreSync.
-- psql -v company_id=<uuid> -v policy_role=<dedicated read-only login>
\set ON_ERROR_STOP on
BEGIN;
CREATE SCHEMA evaluation_policy;
REVOKE ALL ON SCHEMA evaluation_policy FROM PUBLIC;
CREATE VIEW evaluation_policy.scope WITH (security_barrier=true) AS
SELECT :'company_id'::uuid AS company_id;
CREATE VIEW evaluation_policy.agent_documents WITH (security_barrier=true) AS
SELECT d.* FROM knowledge.agent_documents d JOIN evaluation_policy.scope USING (company_id);
CREATE VIEW evaluation_policy.agent_versions WITH (security_barrier=true) AS
SELECT v.* FROM knowledge.agent_versions v JOIN evaluation_policy.agent_documents USING (company_id,document_id);
CREATE VIEW evaluation_policy.agent_sections WITH (security_barrier=true) AS
SELECT s.* FROM knowledge.agent_sections s JOIN evaluation_policy.agent_versions USING (company_id,version_id);
CREATE VIEW evaluation_policy.agent_items WITH (security_barrier=true) AS
SELECT i.* FROM knowledge.agent_items i JOIN evaluation_policy.agent_sections USING (section_id);
CREATE VIEW evaluation_policy.agent_chunks WITH (security_barrier=true) AS
SELECT c.* FROM knowledge.agent_chunks c JOIN evaluation_policy.agent_items USING (item_id);
GRANT USAGE ON SCHEMA evaluation_policy TO :"policy_role";
GRANT SELECT ON ALL TABLES IN SCHEMA evaluation_policy TO :"policy_role";
COMMIT;
