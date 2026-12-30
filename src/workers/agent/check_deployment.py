"""Exercise the actual CLI commands against a disposable database. No real HTTP."""
import os
from pathlib import Path
import subprocess
import sys

import psycopg

# Install the fakes before delivery binds its request defaults. Each invocation
# starts a new process with a separate login, just as a restarted pod would.
FAKE = """
import io, json, os, sys, runpy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from apps.tickets import delivery
from workers.agent import probe_local
def model(request, **kw):
    body = json.loads(request.data)
    if request.full_url.endswith('/tokenize'):
        reply = dict(count=10, max_model_len=4096)
    else:
        text = body['messages'][-1]['content']
        fun = dict(name='ASK', arguments=json.dumps(dict(question=text+'?')))
        reply = dict(choices=[dict(finish_reason='tool_calls',message=dict(tool_calls=[dict(function=fun)]))],usage={})
    return io.BytesIO(json.dumps(reply).encode())
def discord(url, data=None, *args, **kw):
    room = url.split('/channels/')[1].split('/')[0]
    assert room == os.environ['EXPECTED_ROOM'], room
    if not data:
        return dict(id=room, type=12, guild_id='1567812692176019546', parent_id='1574583810085879871')
    msg = json.loads(data)
    if os.environ['EXPECTED_BODY']:
        assert msg['content'] == os.environ['EXPECTED_BODY']
    assert msg['allowed_mentions']=={'parse':[]} and msg['enforce_nonce']
    return dict(id='88'+room, channel_id=room, author=dict(id='77'), nonce=msg['nonce'],
                timestamp=datetime.now(timezone.utc).isoformat())
probe_local.CLIENT.open = model
delivery.request_json = discord
delivery.TEAM_DISCORD_TOKEN = Path('/tmp/fake-agent-token')
read = Path.read_text
with patch.object(Path, 'read_text', lambda path,*a,**kw:'fixture' if path == delivery.TEAM_DISCORD_TOKEN else read(path,*a,**kw)) as _:
    module = sys.argv.pop(1)
    runpy.run_module(module,run_name='__main__')
"""


def exercise(host):
    assert host.startswith("/tmp/") and host.endswith("/socket")
    image = os.environ.get("AGENT_TEST_IMAGE")
    with psycopg.connect(host=host, dbname="worker_test", user="postgres", autocommit=True) as db:
        def scalar(sql, *params):
            return db.execute(sql, params).fetchone()[0]

        def cli(mode, room="", body=""):
            module = ["workers.agent.runtime"] if mode == "worker" else ["workers.agent.maintenance", mode]
            login = "test_" + mode
            env = dict(DATABASE_URL=psycopg.conninfo.make_conninfo(
                host="/socket" if image else host, user=login, dbname="worker_test"),
                VOC_LLM_PROVIDER="local", OPENAI_BASE_URL="http://127.0.0.1:18317/v1",
                VOC_AGENT_BOT_ID="77", VOC_DISCORD_REPLY_SOURCE_COMPANY="discord-closure",
                VOC_DISCORD_REPLY_PARENT_ID="1574583810085879871", EXPECTED_ROOM=room, EXPECTED_BODY=body)
            if image:
                env["AGENT_DEPLOYED"] = "1"
                cmd = ["docker","run","--rm","--pull=never","--network=none","--read-only","--tmpfs","/tmp",
                       "--cap-drop=ALL","-v",host+":/socket:ro"]
                for key in env:
                    cmd.extend(["-e",key])
                cmd.extend([image,"python"])
            else:
                cmd = [sys.executable]
            return subprocess.check_output([*cmd,"-c",FAKE,*module,"--once"],env={**os.environ,**env},
                                           text=True,timeout=40).strip()

        for mode in ("worker","delivery","watch"):
            db.execute(f"CREATE ROLE test_{mode} LOGIN IN ROLE voc_agent_{mode}")
            assert not scalar("SELECT has_table_privilege(%s,'knowledge.document_version','SELECT')", "test_"+mode)
        fixture = Path("collector/test_agent_intake.sql").read_text()
        db.execute(fixture[fixture.index("CREATE FUNCTION pg_temp.intake"):fixture.index("DO $$")])
        db.execute("""CREATE OR REPLACE FUNCTION voc.agent_now() RETURNS timestamptz LANGUAGE sql VOLATILE
                      AS $$ SELECT '2025-12-28 03:00+09'::timestamptz $$""")

        def submit(root):
            event = scalar("SELECT pg_temp.intake(%s,%s,'2025-12-28 02:59+09',%s)",root,root,root)
            return scalar("SELECT ticket_id FROM ticket WHERE source_event_id=%s",event)

        assert cli("worker") == "IDLE"
        assert cli("delivery") == "IDLE"
        cli("watch")
        before = submit("9710")
        assert scalar("SELECT agent_state FROM ticket WHERE ticket_id=%s",before) is None
        db.execute("INSERT INTO voc.agent_watch VALUES ('discord-agent','2025-01-01',NULL,now())")
        for root in ("9711","9712"):
            target = submit(root)
            assert cli("worker") == "ASK"
            assert cli("delivery",root+"0",root+"?") == "sent"
            assert cli("delivery") == "IDLE"
            assert scalar("SELECT provider_message_id FROM ticket_message WHERE ticket_id=%s AND sender_type='agent'",
                          target) == "88"+root+"0"
        db.execute("UPDATE ticket SET agent_deadline_at=now()-interval '1 second' WHERE ticket_id=%s",(target,))
        cli("watch")
        assert scalar("SELECT agent_state FROM ticket WHERE ticket_id=%s", target)=="EXPIRED"
        target = submit("9713")
        db.execute("UPDATE voc.agent_watch SET intake_enabled=false")
        paused = submit("9714")
        assert scalar("SELECT agent_state FROM ticket WHERE ticket_id=%s",paused) is None
        assert not scalar("SELECT has_column_privilege('test_watch','voc.agent_watch','intake_enabled','UPDATE')")
        db.execute("UPDATE voc.agent_worker SET heartbeat_at=now()-interval '6 minutes'")
        cli("watch")
        assert scalar("SELECT agent_state FROM ticket WHERE ticket_id=%s", target)=="HANDOFF"
        assert cli("delivery","97130")=="sent"
        assert cli("delivery")=="IDLE"
        print("OK DATABASE_URL isolated roles, disabled intake, two private threads, expiry, outage and notice")


if __name__ == "__main__":
    exercise(sys.argv[1])
