"""Called only by the disposable PostgreSQL integration fixture."""
import json
import os
from datetime import timedelta
from unittest.mock import patch

from .delivery import dispatch, delivery
from .maintenance import deadlines, watch


def set_published(db, version, active):
    db.execute("""UPDATE knowledge.document_version SET published_at=CASE WHEN %s THEN now() END
                  WHERE version_id=%s""",(active,version))


def exercise(db, scalar, submit, runner, company, public, staff):
    def publish(value):
        set_published(db, public, value)

    def prepare(root, kind="ASK", count=0):
        target = submit(root, root)
        db.execute("UPDATE ticket SET agent_question_count=%s WHERE ticket_id=%s",(count,target))
        assert runner.claim().ticket == str(target)
        if kind == "ANSWER":
            runner.versions.add(public)
        assert runner.step(kind,"확인 부탁드립니다.") == kind
        return target

    def state(target):
        return scalar("SELECT agent_state FROM ticket WHERE ticket_id=%s",target)

    def due(target):
        db.execute("UPDATE voc.agent_outbox SET delivery_due_at=now() WHERE ticket_id=%s",(target,))

    posts = []
    parent = "1574583810085879871"

    def attempt(result="sent"):
        history = []
        def mock(url, data=None, *args, **kwargs):
            if kwargs.get("expect_list"):
                return history
            if not data:
                return dict(id=url.split("/")[-1], type=12, guild_id="1567812692176019546", parent_id=parent)
            payload = json.loads(data)
            assert payload["enforce_nonce"] and payload["allowed_mentions"] == {"parse":[]}
            posts.append(payload["nonce"])
            if result == "arrives":
                submit("7920","7921","추가 정정")
                result_status = "sent"
            else:
                result_status = result
            if result == "correct":
                submit("7221","7222","주문 번호를 정정합니다.")
                raise delivery.DeliveryError("failed")
            if result == "lost":
                history.append(dict(id="81927",channel_id=url.split("/")[-2], nonce=posts[-1],
                                    author={"id":"67"},content=payload["content"],
                                    timestamp=scalar("SELECT clock_timestamp()").isoformat()))
                raise delivery.DeliveryError("unknown")
            if result_status != "sent":
                raise delivery.DeliveryError(result, retry_after=37)
            return dict(id=str(700000+len(posts)), channel_id=url.split("/")[-2], nonce=posts[-1],
                        author={"id":"67"},timestamp=scalar("SELECT clock_timestamp()").isoformat())
        with patch.dict(os.environ, VOC_DISCORD_REPLY_SOURCE_COMPANY="discord-closure",
                        VOC_DISCORD_REPLY_PARENT_ID=parent), patch.object(delivery,"discord_bot_token",return_value="test"):
            return dispatch(db,"67",mock)

    retries = "SELECT value FROM voc.agent_metrics WHERE metric='retries'"
    baseline = scalar(retries)
    count = "SELECT agent_question_count FROM ticket WHERE ticket_id=%s"
    target = prepare("7111",count=9)
    assert attempt("failed")=="RETRY" and scalar(count,target)==9
    assert scalar("SELECT delivery_due_at>now()+interval '30 seconds' FROM voc.agent_outbox WHERE ticket_id=%s",target)
    due(target)
    assert attempt()=="sent" and scalar(count,target)==10 and posts[0]==posts[1]
    assert attempt()=="IDLE"
    expiry = scalar("SELECT agent_deadline_at FROM ticket WHERE ticket_id=%s",target)
    assert deadlines(db,expiry-timedelta(milliseconds=1))==0
    assert deadlines(db,expiry)==1 and state(target)=="EXPIRED"
    assert deadlines(db,expiry)==0
    # Drive the existing closure worker, without touching a real channel.
    from apps.tickets import discord_closure as closure
    db.execute("UPDATE ticket SET discord_close_retry_at=now()+interval '1 day' WHERE ticket_id<>%s",(target,))
    db.execute("UPDATE ticket SET agent_closed_at=now() WHERE ticket_id=%s",(target,))
    thread = dict(id="71110",type=12,guild_id="1567812692176019546",parent_id=parent,
                  thread_metadata=dict(archived=False,locked=False))
    locked = dict(thread_metadata=dict(archived=True,locked=True))
    with patch.dict(os.environ,VOC_DISCORD_REPLY_SOURCE_COMPANY="discord-closure",
                    VOC_DISCORD_REPLY_PARENT_ID=parent), patch.object(closure,"connection",db), \
            patch.object(delivery,"discord_bot_token",return_value="test"), \
            patch.object(delivery,"request_json",side_effect=[
                thread,delivery.DeliveryError("failed"),locked,thread,dict(channel_id="71110",id="97"),locked
            ]) as http:
        assert closure.process_one() and state(target)=="EXPIRED"
        assert "만료" in json.loads(http.call_args_list[1].args[1])["content"]
        assert not closure.process_one()
        db.execute("UPDATE ticket SET discord_close_retry_at=now() WHERE ticket_id=%s",(target,))
        assert closure.process_one() and state(target)=="EXPIRED"
        assert scalar("SELECT discord_closed_sync_at IS NOT NULL FROM ticket WHERE ticket_id=%s",target)
        assert not closure.process_one()
    print("OK F12 expired state retained, notice retry and thread lock",flush=True)
    failed = prepare("7121")
    for step in range(4):
        due(failed)
        assert attempt("failed")==("HANDOFF" if step==3 else "RETRY")
    assert len(set(posts[-4:]))==1 and scalar(count,failed)==0
    assert scalar("SELECT reason_code FROM voc.agent_handoff WHERE ticket_id=%s",failed)=="DELIVERY_FAILED"
    publish(True)
    revoked = prepare("7131","ANSWER")
    assert attempt("failed")=="RETRY"
    publish(False)
    due(revoked)
    assert attempt()=="CANCELLED" and state(revoked)=="HANDOFF" and len(posts)==7
    publish(True)
    first = prepare("7141","ANSWER")
    publish(False)
    assert attempt()=="CANCELLED" and state(first)=="HANDOFF" and len(posts)==7
    publish(True)
    normal = prepare("7151","ANSWER")
    assert attempt()=="sent" and state(normal)=="ANSWERED"
    assert deadlines(db,scalar("SELECT agent_deadline_at FROM ticket WHERE ticket_id=%s",normal))==1
    assert state(normal)=="CLOSED"
    follow = prepare("7161","ANSWER")
    assert attempt()=="sent"
    assert submit("7161","7162")==follow and state(follow)=="PENDING"
    assert runner.claim() and runner.step("ASK","추가 질문")=="ASK"
    assert attempt("unknown")=="unknown" and attempt()=="IDLE" and scalar(count,follow)==0
    print("OK E04 E05 E06 E15 retries, policy withdrawal, expiry, reopen, hold",flush=True)

    waiting = prepare("7171")
    assert attempt("lost")=="sent" and scalar(count,waiting)==1
    assert attempt()=="IDLE"
    running = submit("7181","7181")
    assert runner.claim()
    pending = submit("7191","7191")
    now = scalar("SELECT voc.agent_now()")-timedelta(minutes=7)
    db.execute("UPDATE voc.agent_worker SET heartbeat_at=%s",(now,))
    assert watch(db,now+timedelta(seconds=299))==0
    db.execute("UPDATE voc.agent_worker SET heartbeat_at=%s WHERE worker_id=%s",
               (now+timedelta(seconds=299),runner.worker))
    assert watch(db,now+timedelta(seconds=300))==0 and state(running)=="PROCESSING"
    db.execute("UPDATE voc.agent_worker SET heartbeat_at=%s",(now,))
    assert watch(db,now+timedelta(seconds=300))==2
    assert state(waiting)=="WAITING_CUSTOMER" and state(follow)=="SENDING"
    assert state(pending)==state(running)=="HANDOFF" and runner.step("ASK","late")=="STALE"
    during = scalar("SELECT pg_temp.intake('7211','7211',%s)",now+timedelta(seconds=300))
    assert scalar("SELECT agent_state FROM ticket WHERE source_event_id=%s",during)=="HANDOFF"
    assert watch(db,now+timedelta(seconds=301))==0
    assert runner.claim() is None
    recovered = now+timedelta(seconds=350)
    db.execute("UPDATE voc.agent_worker SET heartbeat_at=%s",(recovered,))
    assert watch(db,recovered)==0
    assert scalar("SELECT unavailable_since FROM voc.agent_watch") is None
    corrected = prepare("7221")
    for _ in range(3):
        assert attempt("failed")=="RETRY"
        due(corrected)
    assert attempt("correct")=="STALE" and state(corrected)=="PENDING"
    assert runner.claim() and runner.input.turns[-1][1]=="주문 번호를 정정합니다."
    assert runner.step("HANDOFF","CUSTOMER_REQUEST")=="HANDOFF"
    print("OK I05 final rejection with concurrent correction",flush=True)
    publish(False)
    assert scalar(retries) - baseline == 7  # 1 successful and two sets of 3 rejected retries
    assert scalar("SELECT count(*) FROM voc.agent_metrics WHERE label='delivery:p95'")==1
    print("OK E12 F02 F03 one live, 299s recovery, 300s outage, new and stale",flush=True)

    def intake(root, index, offset, body):
        return scalar("""SELECT pg_temp.intake(%s,%s,'2025-12-22 13:30+09'::timestamptz
                          + %s*interval '1 millisecond',%s)""",root,str(int(root)+index),offset,body)

    def queue(event):
        return db.execute("""SELECT o.ticket_id,o.pending_count,o.latest_revision,
                          extract(epoch FROM o.due_at-'2025-12-22 13:30+09'::timestamptz)*1000
                          FROM ticket t JOIN voc.agent_outbox o USING(ticket_id)
                          WHERE t.source_event_id=%s""",(event,)).fetchone()

    left=intake("7600",0,0,"가0")
    intake("7600",1,100,"가1")
    right=intake("7700",0,500,"나0")
    for i in range(2,14):
        intake("7600",i,i*100,f"가{i}")
    assert queue(left)[1:]==(14,14,3300)
    intake("7600",14,1400,"가14")
    assert queue(left)[1:]==(15,15,1400) and queue(right)[1:]==(1,1,2500)
    extra=intake("7600",15,1500,"가15")
    db.execute("SELECT voc.project_ticket(%s)",(extra,))
    assert queue(left)[1:]==(15,16,1400)
    for event, expected in ((left,[f"가{i}" for i in range(16)]),(right,["나0"])):
        t=queue(event)[0]
        assert runner.claim().ticket==str(t)
        assert [text for _,text in runner.input.turns]==expected
        assert runner.step("ASK","구매 시점이 언제인가요?")=="ASK" and attempt()=="sent"
        assert state(t)=="WAITING_CUSTOMER"
    boundary=intake("7800",0,0,"a")
    intake("7800",1,1000,"b")
    intake("7800",2,2000,"c")
    assert 3999 < queue(boundary)[3] == 4000
    for i in range(3,10):
        intake("7800",i,i*1000,f"d{i}")
    assert queue(boundary)[3]==10000
    assert runner.claim() and runner.step("HANDOFF","CUSTOMER_REQUEST")=="HANDOFF"
    assert state(queue(right)[0])=="WAITING_CUSTOMER"
    scalar("SELECT pg_temp.intake('7700','7701','2025-12-22 18:00+09','저녁 문의')")
    assert state(queue(left)[0])=="WAITING_CUSTOMER"
    assert state(queue(right)[0])=="PENDING"
    db.execute("""CREATE OR REPLACE FUNCTION voc.agent_now() RETURNS timestamptz LANGUAGE sql VOLATILE
                  AS $$ SELECT '2025-12-22 18:01+09'::timestamptz $$""")
    assert runner.claim().ticket==str(queue(right)[0])
    assert runner.step("ASK","구매일이 언제인가요?")=="ASK" and attempt()=="sent"
    assert state(queue(right)[0])=="WAITING_CUSTOMER"
    print("OK E02 D01 D02 D06 interleaved, sixteenth, replay and evening follow-up",flush=True)

    active=prepare("7900")
    # Switch off new intake only. In-flight replies must still settle.
    db.execute("DELETE FROM voc.agent_watch")
    existing=submit("7910","7910")
    assert state(existing) is None and attempt()=="sent" and state(active)=="WAITING_CUSTOMER"
    db.execute("""INSERT INTO voc.agent_watch(service,enabled_at,last_checked_at)
                  VALUES('discord-agent','2025-01-01',now())""")
    assert submit("7910","7911")==existing and state(existing) is None
    assert submit("7900","7901")==active and runner.claim().ticket==str(active)
    assert runner.step("HANDOFF","CUSTOMER_REQUEST")=="HANDOFF"
    print("OK E01 intake stop, active delivery, old ticket remains legacy",flush=True)

    current=prepare("7920")
    assert attempt("arrives")=="sent" and state(current)=="PENDING"
    assert scalar(count,current)==1 and runner.claim().ticket==str(current)
    assert runner.step("ASK","사용하셨나요?")=="ASK"
    assert attempt("failed")=="RETRY"
    assert submit("7920","7922","정정합니다.")==current
    due(current)
    assert attempt()=="CANCELLED" and runner.claim().ticket==str(current)
    assert runner.step("HANDOFF","CUSTOMER_REQUEST")=="HANDOFF"
    assert scalar(count,current)==1
    print("OK I05 new turn during success and before retry",flush=True)

    db.execute("UPDATE voc.agent_watch SET unavailable_since=NULL")
    new=submit("7930","7930")
    scalar("""SELECT pg_temp.intake('7930','7931','2025-12-22 14:00+09','[첨부파일]',
              '{"attachment_only":true}')""")
    assert state(new)=="HANDOFF"
    assert scalar("SELECT reason_code FROM voc.agent_handoff WHERE ticket_id=%s",new)=="ATTACHMENT_REQUIRED"
    assert scalar("SELECT count(*) FROM voc.agent_run WHERE ticket_id=%s",new)==0
    print("OK I09 attachment followup no model",flush=True)

    import psycopg
    interrupted=submit("7940","7940")
    assert runner.claim().ticket==str(interrupted)
    bad=psycopg.connect(db.info.dsn)
    bad.close()
    from contextlib import nullcontext
    with patch.object(runner,"connect",return_value=nullcontext(bad)):
        try:
            runner.step("ASK","발송 금지")
        except psycopg.OperationalError:
            pass
        else:
            raise AssertionError("disconnected reservation")
    assert scalar("SELECT count(*) FROM ticket_message WHERE ticket_id=%s AND sender_type='agent'",interrupted)==0
    db.execute("UPDATE voc.agent_outbox SET lease_until=now()-interval '1 second' WHERE ticket_id=%s",(interrupted,))
    assert runner.claim().ticket==str(interrupted) and runner.step("ASK","복구 확인?")=="ASK"
    assert attempt()=="sent" and attempt()=="IDLE" and scalar(count,interrupted)==1
    # check_recovery repurposes legacy ticket 881, which already had a snapshot.
    snapshots=db.execute("""SELECT b.source_message_id FROM voc.feature_snapshot f JOIN ticket t USING(ticket_id)
                            JOIN voc.bronze_message b ON b.event_id=t.source_event_id
                            WHERE t.agent_state IN ('EXPIRED','CLOSED','WAITING_CUSTOMER','ANSWERED')""").fetchall()
    assert snapshots==[("881",)], snapshots
    print("OK F06 disconnected reservation and recovery, no closed or waiting training features",flush=True)

    # Recover between batches. A locked PROCESSING ticket must survive even a
    # fresh watcher connection, and its old inference result must be rejected.
    import psycopg
    locked = submit("86000","86000")
    assert runner.claim().ticket == str(locked)
    targets = [locked] + [submit(str(i),str(i)) for i in range(86001,86202)]
    start = scalar("SELECT voc.agent_now()") - timedelta(minutes=25)
    db.execute("UPDATE voc.agent_worker SET heartbeat_at=%s",(start,))
    left = "SELECT count(*) FROM voc.agent_outage_target WHERE started_at=%s"
    with psycopg.connect(db.info.dsn) as blocker:
        blocker.execute("SELECT FROM ticket WHERE ticket_id=%s FOR UPDATE",(locked,))
        assert watch(db,start+timedelta(seconds=300)) == 200
        assert scalar(left,start) == 2
        recovery = start+timedelta(seconds=310)
        db.execute("UPDATE voc.agent_worker SET heartbeat_at=%s",(recovery,))
        with psycopg.connect(db.info.dsn,autocommit=True) as restarted:
            assert watch(restarted,recovery) == 1
        assert scalar(left,start) == 1
        assert scalar("""SELECT recovered_at IS NOT NULL AND completed_at IS NULL
                         FROM voc.agent_outage WHERE started_at=%s""",start)
    assert runner.step("ASK","늦은 결과") == "STALE"
    db.execute("UPDATE voc.agent_outbox SET lease_until=now()-interval '1 second' WHERE ticket_id=%s",(locked,))
    assert runner.claim() is None
    delayed = scalar("SELECT pg_temp.intake('86300','86300',%s)",recovery-timedelta(seconds=1))
    assert scalar("SELECT agent_state FROM ticket WHERE source_event_id=%s",delayed) == "HANDOFF"
    fresh = scalar("SELECT pg_temp.intake('86301','86301',%s)",recovery)
    assert runner.claim().ticket == str(scalar("SELECT ticket_id FROM ticket WHERE source_event_id=%s",fresh))
    assert runner.step("HANDOFF","CUSTOMER_REQUEST") == "HANDOFF"
    assert watch(db,recovery+timedelta(seconds=1)) == 1
    assert watch(db,recovery+timedelta(seconds=2)) == 0 and scalar(left,start) == 0
    assert scalar("SELECT completed_at IS NOT NULL FROM voc.agent_outage WHERE started_at=%s",start)
    assert scalar("""SELECT count(*) FROM voc.agent_handoff WHERE ticket_id=ANY(%s)
                     AND reason_code='AGENT_WORKER_UNAVAILABLE'""",targets) == len(targets)
    print("OK F03 202 targets, locked row, restart, recovery, stale result and delayed intake",flush=True)
