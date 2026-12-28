"""Run from host with Docker Compose. All writes go to a disposable internal network."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import uuid


def isolated():
    project = "mapping324-" + uuid.uuid4().hex[:12]
    worker = os.getenv("MAPPING_WORKER_IMAGE", "encore-voc-collector:local")
    flink = os.getenv("MAPPING_FLINK_IMAGE", "encore-voc-flink:local")
    src = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory() as folder:
        password = Path(folder, "password")
        password.write_text(uuid.uuid4().hex)
        secret = ["postgres_password"]
        common = dict(image=worker, secrets=secret, working_dir="/app/src",
                      volumes=[dict(type="bind", source=str(src), target="/app/src", read_only=True)])
        engine = dict(image=flink, secrets=secret, environment=dict(
            VOC_QUEUE_MODE="production", VOC_FLINK_POLL_MS="100",
            FLINK_PROPERTIES="jobmanager.rpc.address: jobmanager\nparallelism.default: 1\ntaskmanager.numberOfTaskSlots: 2\n"))
        services = dict(
            postgres=dict(image="pgvector/pgvector:pg16", secrets=secret,
                          environment=dict(POSTGRES_USER="voc", POSTGRES_DB="voc",
                                           POSTGRES_PASSWORD_FILE="/run/secrets/postgres_password"),
                          healthcheck=dict(test=["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "voc"],
                                           interval="1s", retries=40)),
            worker=dict(**common, command=["postgres-queue"]),
            jobmanager=dict(**engine, command=["standalone-job", "--job-classname", "voc.PostgresQueueJob"]),
            taskmanager=dict(**engine, command=["taskmanager"]),
            check=dict(**common, entrypoint=["python", "-B", "-m", "collector.test_mcp_mapping_integration"],
                       environment=dict(MAPPING_ISOLATED=project)))
        manifest = Path(folder, "compose.json")
        manifest.write_text(json.dumps(dict(services=services, networks={"default": {"internal": True}},
                                            secrets={"postgres_password": {"file": str(password)}})))
        compose = ["docker", "compose", "--env-file", os.devnull, "-p", project, "-f", str(manifest)]
        def run(*args):
            subprocess.run([*compose, *args], check=True, timeout=180)
        try:
            run("up", "-d", "--wait", "postgres")
            run("run", "--rm", "check", "seed")
            run("up", "-d", "jobmanager", "taskmanager", "worker")
            run("run", "--rm", "check", "verify")
        finally:
            run("down", "-v", "--timeout", "3")


def inside(stage):
    from .pipeline import db, init_schema
    from .mcp_source import sync_source
    from .spool import CaptureStore
    from .test_mcp_mapping import website

    if not os.getenv("MAPPING_ISOLATED", "").startswith("mapping324-") or os.getenv("DATABASE_URL"):
        raise RuntimeError("requires disposable compose project")
    source, policy, proposal, sample, gold = website()
    from .mcp_mapping import dry_run
    with db("postgresql://voc@postgres/voc") as cn:
        if stage == "seed":
            init_schema(cn)
            domain = cn.execute("INSERT INTO public.domain(name) VALUES ('QA') RETURNING domain_id").fetchone()
            company = cn.execute("""INSERT INTO public.company(name,email_domain,domain_id)
                VALUES ('Mapping QA','mapping.example.test',%s) RETURNING company_id""",
                                 (domain["domain_id"],)).fetchone()["company_id"]
            channel = cn.execute("""INSERT INTO public.channel(company_id,name,type)
                VALUES (%s,'Website','mcp') RETURNING channel_id""", (company,)).fetchone()["channel_id"]
            cn.execute("""INSERT INTO voc.ticket_source_connection
                (source_company_id,source_channel_type,source_connection_id,source_channel_id,
                 company_id,channel_id,auto_customer_start_at) VALUES (%s,'mcp',%s,%s,%s,%s,now())""",
                       (source.company, source.connection, source.stream, company, channel))
            return

        def counts():
            return tuple(cn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] for table in (
                "voc.capture_outbox", "voc.collector_checkpoint", "voc.bronze_message", "voc.silver_message",
                "public.customer", "public.ticket", "public.ticket_message", "voc.ticket_projection_issue"))

        assert counts() == (0,) * 8
        result = dry_run(source, policy, proposal, sample, schema=policy.input_schema, expected=gold)
        assert result.status == "VALID", result.reason
        assert counts() == (0,) * 8
        print("dry run", counts())
        store = CaptureStore(Path("/tmp"), "postgresql://voc@postgres/voc")

        class SyntheticClient:
            async def list_tools(self, *, cursor):
                tool = SimpleNamespace(name=source.tool, annotations=None, input_schema=policy.input_schema)
                return SimpleNamespace(tools=[tool], next_cursor=None)

            async def call_tool(self, name, arguments):
                assert name == source.tool and arguments["limit"] == 100
                return SimpleNamespace(is_error=False, structured_content=sample)

        for i, cursor in enumerate(("c1", "c2", "c3"), 1):
            data = sample["data"]
            data["next_cursor"] = cursor
            if i == 3:
                data["items"][0]["inquiry_no"] = "VOC-002"
            if i == 2:
                before = counts(), store.checkpoint(source.scope)
                for proposal_text, status in ((proposal, "VALID"), ("{}", "INVALID")):
                    check = dry_run(source, policy, proposal_text, sample, schema=policy.input_schema, expected=gold)
                    assert check.status == status
                    assert (counts(), store.checkpoint(source.scope)) == before
                print("populated dry run: queue unchanged, checkpoint c1")
            received = asyncio.run(sync_source(result.candidate, store, SyntheticClient()))
            assert received == 1
            n = 1 if i < 3 else 2
            deadline = time.monotonic() + 100
            while counts()[5] < n and time.monotonic() < deadline:
                time.sleep(.5)
            print(cursor, counts(), flush=True)
            assert counts() == (n, 1, n, n, 1, n, n, 0)
            assert store.checkpoint(source.scope).position == cursor
            rows = cn.execute("""SELECT b.raw_payload_json,b.context_json,s.body_text,s.sender_ref,
                s.message_kind,s.source_channel_id,t.title,m.body FROM voc.bronze_message b
                JOIN voc.silver_message s USING(event_id)
                JOIN public.ticket t ON t.source_event_id=s.event_id
                JOIN public.ticket_message m ON m.source_event_id=s.event_id AND m.ticket_id=t.ticket_id
                WHERE s.schema_version=4 AND s.source_channel_type='mcp'""").fetchall()
            assert len(rows) == n
            expected_ids = {"VOC-001", "VOC-002"} if n == 2 else {"VOC-001"}
            assert {row["context_json"]["external_id"] for row in rows} == expected_ids
            assert any(row["raw_payload_json"] == data["items"][0] for row in rows)
            for row in rows:
                assert row["message_kind"] == "customer_inquiry" and row["source_channel_id"] == source.stream
                assert row["context_json"]["mapping_version"] == source.mapping_version
                assert row["body_text"] == row["body"] == gold[0]["mapped"]["body"]
                assert row["sender_ref"] == gold[0]["mapped"]["sender"]
                assert row["title"] == gold[0]["mapped"]["title"]


if __name__ == "__main__":
    if len(sys.argv) == 1:
        isolated()
    else:
        inside(sys.argv[1])
