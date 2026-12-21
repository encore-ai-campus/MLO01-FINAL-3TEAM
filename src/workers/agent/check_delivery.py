"""Called only by the disposable PostgreSQL integration fixture."""
import json
import os
from datetime import timedelta
from unittest.mock import patch

from .delivery import dispatch, delivery
from .maintenance import deadlines, watch


def exercise(db, scalar, submit, runner, company, public, staff):
    def publish(value):
        scalar("SELECT knowledge.set_customer_visibility(%s,%s,%s,%s)",company,public,staff,value)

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
            if result == "correct":
                submit("7221","7222","주문 번호를 정정합니다.")
                raise delivery.DeliveryError("failed")
            if result == "lost":
                history.append(dict(id="81927",channel_id=url.split("/")[-2], nonce=posts[-1],
                                    author={"id":"67"},content=payload["content"],
                                    timestamp=scalar("SELECT clock_timestamp()").isoformat()))
                raise delivery.DeliveryError("unknown")
            if result != "sent":
                raise delivery.DeliveryError(result, retry_after=37)
            return dict(id=str(700000+len(posts)), channel_id=url.split("/")[-2], nonce=posts[-1],
                        author={"id":"67"},timestamp=scalar("SELECT clock_timestamp()").isoformat())
        with patch.dict(os.environ, VOC_DISCORD_REPLY_SOURCE_COMPANY="discord-closure",
                        VOC_DISCORD_REPLY_PARENT_ID=parent), patch.object(delivery,"discord_bot_token",return_value="test"):
            return dispatch(db,"67",mock)

    retries = "SELECT value FROM voc.agent_metrics WHERE metric='retries'"
    baseline = scalar(retries)
    count = "SELECT agent_question_count FROM ticket WHERE ticket_id=%s"
    target = prepare("7111",count=4)
    assert attempt("failed")=="RETRY" and scalar(count,target)==4
    assert scalar("SELECT delivery_due_at>now()+interval '30 seconds' FROM voc.agent_outbox WHERE ticket_id=%s",target)
    due(target)
    assert attempt()=="sent" and scalar(count,target)==5 and posts[0]==posts[1]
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
    assert state(submit("7211","7211"))=="HANDOFF"
    assert watch(db,now+timedelta(seconds=301))==0
    assert runner.claim() is None
    assert watch(db,scalar("SELECT clock_timestamp()"))==0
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
