"""Read-only boundary for a single company's customer-facing policy projections."""
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable
from uuid import UUID

from apps.chat import customer_policy


class PolicyDenied(Exception):
    """Never retry a revoked policy via counselor or unrestricted tables."""


class Tables:
    documents = "evaluation_policy.agent_documents"
    versions = "evaluation_policy.agent_versions"
    sections = """(SELECT version_id,section_id,section_order,heading_path,body_text,
                          source_positions,source_locator FROM evaluation_policy.agent_sections)"""
    items = "evaluation_policy.agent_items"
    chunks = "evaluation_policy.agent_chunks"


@dataclass(frozen=True)
class Policy:
    company: str
    connect: Callable
    index: Callable
    faq_sections: dict

    def __post_init__(self):
        if str(UUID(self.company)) != self.company or not callable(self.index):
            raise ValueError("fixed tenant and scoped index required")

    @contextmanager
    def snapshot(self):
        with self.connect() as db, db.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cur.execute("""SELECT current_setting('transaction_read_only')='on'
                AND (SELECT company_id FROM evaluation_policy.scope)=%s::uuid
                AND NOT EXISTS (
                    SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname='knowledge' AND c.relkind IN ('r','v','p','m')
                    AND has_any_column_privilege(c.oid,'SELECT'))""", (self.company,))
            if cur.fetchone() != (True,):
                raise PolicyDenied
            yield cur

    def check(self, company):
        if company != self.company:
            raise PolicyDenied

    def search(self, company, part, trace):
        self.check(company)
        audit = {}
        sources = customer_policy.search(company, part, worker_snapshot=self.snapshot,
                                         worker_tables=Tables, index=self.index, audit=audit)
        if not sources:
            trace.update(status="EMPTY", hits=[], generation=[])
            return []
        versions = {str(s["version_id"]) for s in sources}
        with self.snapshot() as cur:
            cur.execute("""SELECT version_id,document_id FROM evaluation_policy.agent_versions
                           WHERE company_id=%s AND version_id=ANY(%s::uuid[])""",
                        (company, sorted(versions)))
            docs = {str(v): str(d) for v, d in cur}
        if versions != docs.keys():
            raise PolicyDenied
        trace["method"] = audit.get("method")
        trace["candidates"] = [
            dict(kind=h["kind"], rank=h["rank"], section_id=str(h["section_id"]),
                 chunk_id=str(h["chunk_id"]) if h.get("chunk_id") else None)
            for h in audit.get("search", [])
        ]
        trace["hits"] = [
            dict(company_id=company, document_id=docs[str(s["version_id"])],
                 version_id=str(s["version_id"]), version_no=s["version_no"],
                 section_id=str(s["section_id"]), rank=rank,
                 faq=self.faq_sections.get((str(s["version_id"]), str(s["section_id"]))))
            for rank, s in enumerate(sources, 1)
        ]
        trace["status"] = "OK" if audit.get("search") else "MISSING"
        return sources

    def allowed(self, company, refs):
        self.check(company)
        if not refs or any(r.get("company_id") != company or not all(
                r.get(k) for k in ("document_id", "version_id", "section_id")) for r in refs):
            return False
        with self.snapshot() as cur:
            cur.execute("""SELECT document_id,version_id FROM evaluation_policy.agent_versions
                           WHERE company_id=%s AND version_id=ANY(%s::uuid[])""",
                        (company, [r["version_id"] for r in refs]))
            pairs = {(str(d), str(v)) for d, v in cur}
        return (all((r["document_id"], r["version_id"]) in pairs for r in refs)
                and customer_policy.still_allowed(company, refs, worker_snapshot=self.snapshot,
                                                  worker_tables=Tables))
