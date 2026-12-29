"""I10. Only invoked inside test_agent_schema.sh's disposable database."""
import json
import os
from unittest.mock import patch

from . import maintenance
from .notice import dispatch_notice, delivery


def exercise(db, scalar, submit, runner):
    parent = "1574583810085879871"
    posts = []
    mode = "failed"

    def mock(url, data=None, *args, **kwargs):
        if not data:
            return dict(id=url.split("/")[-1], type=12, guild_id="1567812692176019546",
                        parent_id="1" if mode=="wrong" else parent)
        payload = json.loads(data)
        assert payload["content"] == "문의 내용을 담당 상담사에게 전달했습니다. 담당자가 확인 후 답변드리겠습니다."
        assert payload["enforce_nonce"] and payload["allowed_mentions"] == {"parse":[]}
        posts.append(payload)
        if mode != "sent":
            raise delivery.DeliveryError(mode, retry_after=37)
        assert dispatch_notice(db,"67",mock)=="IDLE"
        return dict(id="82312",channel_id=url.split("/")[-2],nonce=payload["nonce"],author={"id":"67"})

    def receipt(ticket):
        return db.execute("""SELECT t.agent_state,h.handed_at,h.reason_code,h.question_count,
                            h.customer_inputs,t.agent_deadline_at,t.assignee_id
                            FROM ticket t JOIN voc.agent_handoff h USING(ticket_id)
                            WHERE ticket_id=%s""",(ticket,)).fetchone()

    def due(ticket):
        db.execute("UPDATE voc.agent_handoff_notice SET due_at=now() WHERE ticket_id=%s",(ticket,))

    def new(root):
        target=submit(root,root,"상담사와 대화하고 싶어요.")
        assert runner.claim().ticket==str(target)
        assert runner.step("HANDOFF","CUSTOMER_REQUEST")=="HANDOFF"
        return target

    with patch.dict(os.environ, VOC_DISCORD_REPLY_SOURCE_COMPANY="discord-closure",
                    VOC_DISCORD_REPLY_PARENT_ID=parent,VOC_AGENT_BOT_ID="67"), \
            patch.object(delivery,"discord_bot_token",return_value="test"), \
            patch.object(delivery,"request_json",side_effect=mock):
        target=new("5901")
        before=receipt(target)
        assert before[:3:2]==("HANDOFF","CUSTOMER_REQUEST")
        assert dispatch_notice(db,"67")=="pending"
        assert scalar("SELECT due_at>now()+interval '30 seconds' FROM voc.agent_handoff_notice WHERE ticket_id=%s",target)
        assert dispatch_notice(db,"67")=="IDLE" and receipt(target)==before
        due(target)
        mode="sent"
        with patch("sys.argv",["maintenance","delivery","--once"]), \
                patch.object(maintenance.psycopg,"connect",return_value=type(db).connect(db.info.dsn,autocommit=True)):
            maintenance.main()
        assert len(posts)==2 and posts[0]==posts[1]
        assert scalar("SELECT state FROM voc.agent_handoff_notice WHERE ticket_id=%s",target)=="sent"
        assert receipt(target)==before and dispatch_notice(db,"67")=="IDLE"
        for root,mode,expected in [("5902","failed","failed"),("5903","unknown","unknown"),("5904","wrong","failed")]:
            t=new(root)
            before=receipt(t)
            count=len(posts)
            for _ in range(1 if mode=="unknown" else 4):
                due(t)
                result=dispatch_notice(db,"67")
            assert result==expected and dispatch_notice(db,"67")=="IDLE"
            assert len(posts)-count=={"wrong":0,"unknown":1,"failed":4}[mode]
            assert receipt(t)==before and not runner.claim()
            assert scalar("SELECT count(*) FROM voc.agent_handoff WHERE ticket_id=%s",t)==1
            assert not scalar("SELECT count(*) FROM ticket_message WHERE ticket_id=%s AND sender_type='agent'",t)
        print("OK I10 rejection, retry, one receipt, unknown hold, wrong route, delivery CLI",flush=True)
