"""Integration fixture for a newly bootstrapped disposable loopback DB only."""
import os
from unittest.mock import patch
from uuid import UUID

import psycopg

from evaluation.agent.src.collector.policy import Policy
from evaluation.agent.src.collector.collector import collect
from evaluation.agent.src.dataset import AgentInput
from evaluation.agent.tests.fixtures import NOW, QUESTION, RULE, model


def main():
    def connect(user="qa_policy"):
        return psycopg.connect(host="127.0.0.1", port=int(os.environ["PGPORT"]),
                               user=user, dbname="vip_eval_ci", password="fixture")

    company = str(UUID(int=1))
    with connect("postgres") as db:
        def scalar(query, *args):
            return db.execute(query, args).fetchone()[0]

        for n in (1, 2):
            tenant = UUID(int=n)
            domain = scalar("INSERT INTO domain(name) VALUES(%s) RETURNING domain_id", f"fixture{n}")
            db.execute("INSERT INTO company(company_id,domain_id,email_domain) VALUES(%s,%s,%s)",
                       (tenant, domain, f"fixture{n}.invalid"))
            staff = scalar("""INSERT INTO staff_user(company_id,email,password_hash)
                VALUES(%s,%s,'unused') RETURNING staff_user_id""", tenant, f"qa{n}@example.invalid")
            for kind in ("internal", "customer"):
                doc = scalar("""INSERT INTO knowledge.document(company_id,title,document_kind)
                    VALUES(%s,'환불',%s) RETURNING document_id""", tenant, kind)
                version = scalar("""INSERT INTO knowledge.document_version(company_id,document_id,
                    version_no,effective_from,published_at,original_name,original_file,file_sha256,uploaded_by)
                    VALUES(%s,%s,2,'2024-01-01','2024-01-01','hidden.docx','',repeat('1',64),%s)
                    RETURNING version_id""", tenant, doc, staff)
                visible = n == 1 and kind == "customer"
                section = scalar("""INSERT INTO knowledge.section(version_id,section_order,heading_path,
                    body_text,source_locator,source_positions) VALUES(%s,1,'환불 조건',%s,'본문',ARRAY['본문'])
                    RETURNING section_id""", version, RULE if visible else "환불 PRIVATE")
                if visible:
                    allowed, ref = version, (str(version), str(section))

    def index(query, tenant, mode, *, versions):
        assert tenant == company and list(map(str, versions)) == [str(allowed)]
        return [str(UUID(int=77))]

    policy = Policy(company, connect, index, {ref: "Q1"})
    with policy.snapshot() as cursor:
        cursor.execute("SELECT section_id FROM evaluation_policy.agent_sections")
        assert [str(r[0]) for r in cursor] == [ref[1]]

    try:
        with policy.snapshot() as cursor:
            cursor.execute("SELECT * FROM knowledge.agent_sections")
    except psycopg.errors.InsufficientPrivilege:
        pass
    else:
        raise AssertionError("unrestricted view access")

    def provider(payload, timeout):
        assert "PRIVATE" not in str(payload) and "hidden.docx" not in str(payload)
        return model(payload, timeout)

    with patch("workers.agent.runtime.ENDPOINT", aws=False) as ep:
        ep.resolve_model.return_value = "fixture"
        result = collect(AgentInput((), QUESTION), policy=policy, now=NOW, model=provider)
    assert result["final"]["action"] == "ANSWER", result
    trace, = result["retrieval"]
    assert trace["hits"][0]["faq"] == "Q1" and trace["candidates"] and RULE in str(trace["generation"])
    with connect("postgres") as db:
        assert scalar("SELECT count(*) FROM ticket_message") == scalar("SELECT count(*) FROM voc.agent_run") == 0
        db.execute("UPDATE knowledge.document_version SET published_at=NULL WHERE version_id=%s", (allowed,))
    assert not policy.allowed(company, trace["hits"])
    print("PASS tenant, customer-only, ANSWER, evidence, no writes, revocation")


if __name__ == "__main__":
    main()
