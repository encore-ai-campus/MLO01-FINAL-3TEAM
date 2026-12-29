"""Disposable Compose failover. No internet, model or Discord connection."""
import os
import subprocess
import time
from pathlib import Path
from uuid import uuid4


def exercise(db, scalar, submit):
    assert db.info.dbname=="fresh" and db.info.host.startswith("/tmp/")
    spec = Path(__file__).with_name("compose.local.yaml").read_text().replace(
        "voc-agent:local",os.getenv("AGENT_TEST_IMAGE","voc-agent:integration-322")).replace("agent_test","fresh").replace("network_mode: host","network_mode: none")
    project="w17-"+uuid4().hex[:10]

    def compose(*args):
        return subprocess.check_output(["docker","compose","-p",project,"-f","-",*args],input=spec,text=True,
            env=dict(os.environ,TEST_SOCKET=db.info.host,TEST_AGENT_USER="postgres",TEST_WATCH_USER="postgres"),
            timeout=50).strip()

    def wait(test):
        for i in range(140):
            if test():
                return
            time.sleep(.15)
        raise AssertionError(compose("logs","--tail","8"))

    def live():
        return scalar("SELECT count(*) FROM voc.agent_worker WHERE heartbeat_at>now()-interval '3 seconds'")

    # Existing synthetic workers no longer send heartbeats.
    db.execute("UPDATE voc.agent_worker SET heartbeat_at=now()-interval '1 minute'")
    try:
        compose("up","-d","--scale","worker=1")
        wait(lambda:live()==1)
        first=compose("ps","-q","worker")

        # Block the first model call after the durable ownership reservation.
        import psycopg
        with psycopg.connect(db.info.dsn) as block:
            block.execute("LOCK TABLE voc.agent_call IN ACCESS EXCLUSIVE MODE")
            target=submit("8821","8821")
            wait(lambda:scalar("SELECT agent_state FROM ticket WHERE ticket_id=%s",target)=="PROCESSING")
            compose("up","-d","--scale","worker=2")
            wait(lambda:live()==2)
            subprocess.run(["docker","kill",first],check=True,timeout=15)
            db.execute("UPDATE voc.agent_outbox SET lease_until=now()-interval '1 second' WHERE ticket_id=%s",(target,))
            wait(lambda:scalar("SELECT count(*) FROM voc.agent_run WHERE ticket_id=%s",target)==2)
        wait(lambda:scalar("SELECT agent_state FROM ticket WHERE ticket_id=%s",target)=="HANDOFF")
        assert scalar("SELECT count(*) FROM voc.agent_run WHERE ticket_id=%s AND outcome='ABANDONED'",target)==1
        assert scalar("SELECT count(*) FROM voc.agent_handoff WHERE ticket_id=%s",target)==1
        compose("stop","-t","1","worker")
        pending=submit("8831","8831")
        db.execute("UPDATE voc.agent_worker SET heartbeat_at=now()-interval '295 seconds'")
        wait(lambda:scalar("SELECT unavailable_since IS NOT NULL FROM voc.agent_watch"))
        assert scalar("SELECT agent_state FROM ticket WHERE ticket_id=%s",pending)=="PENDING"
        db.execute("UPDATE voc.agent_worker SET heartbeat_at=now()-interval '301 seconds'")
        db.execute("UPDATE voc.agent_watch SET unavailable_since=now()-interval '301 seconds'")
        wait(lambda:scalar("SELECT agent_state FROM ticket WHERE ticket_id=%s",pending)=="HANDOFF")
        assert scalar("SELECT reason_code FROM voc.agent_handoff WHERE ticket_id=%s",pending)=="AGENT_WORKER_UNAVAILABLE"
        compose("up","-d")
        wait(lambda:live()==2 and scalar("SELECT unavailable_since IS NULL FROM voc.agent_watch"))
        assert scalar("SELECT count(*) FROM voc.agent_handoff WHERE ticket_id=%s",pending)==1
        print("OK Compose two workers, forced loss, reclaimed lease, independent outage and restart",flush=True)
    finally:
        compose("down","-t","1")
