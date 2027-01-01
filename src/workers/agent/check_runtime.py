"""Only run on test_agent_schema.sh's disposable database."""
import os
import sys
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

import psycopg

from apps.chat import customer_policy, repository
from apps.semantic import client as semantic
from .check_delivery import set_published
from .runtime import Runner


def main(host, name):
    assert host.startswith("/tmp/") and name in ("fresh", "legacy")
    dsn = psycopg.conninfo.make_conninfo(host=host, dbname=name, user="postgres")

    @contextmanager
    def connect():
        with psycopg.connect(dsn) as db:
            db.execute("SET LOCAL ROLE voc_agent_worker")
            yield db

    with psycopg.connect(dsn, autocommit=True) as db:
        def scalar(query, *args):
            return db.execute(query, args).fetchone()[0]

        def clock(hour):
            assert hour in (14,18)
            db.execute(f"""CREATE OR REPLACE FUNCTION voc.agent_now() RETURNS timestamptz LANGUAGE sql VOLATILE
                          AS $$ SELECT '2025-12-22 {hour}:00+09'::timestamptz $$""")

        from pathlib import Path
        fixture = (Path(__file__).resolve().parents[2] / "collector/test_agent_intake.sql").read_text()
        db.execute(fixture[fixture.index("CREATE FUNCTION pg_temp.intake"):fixture.index("DO $$")])
        clock(14)
        company = scalar("SELECT company_id FROM company WHERE email_domain='discord-closure.test'")
        staff = scalar("""INSERT INTO staff_user(company_id,email,password_hash)
                          VALUES(%s,'worker@test.invalid','unused') RETURNING staff_user_id""", company)
        for n, text in enumerate(("미사용 상품은 구매 후 7일 이내에 환불할 수 있습니다.", "내부전용 환불 999일"),1):
            doc = scalar("INSERT INTO knowledge.document(company_id,title,document_kind) VALUES(%s,'환불',%s) RETURNING document_id",
                         company, "customer" if n==1 else "internal")
            v = scalar("""INSERT INTO knowledge.document_version(company_id,document_id,version_no,effective_from,
                       published_at,original_name,original_file,file_sha256,uploaded_by)
                       VALUES(%s,%s,%s,'2024-01-01','2024-01-01','secret.docx','',repeat('1',64),%s)
                       RETURNING version_id""",company,doc,n,staff)
            db.execute("""INSERT INTO knowledge.section(version_id,section_order,heading_path,body_text,source_locator,source_positions)
                          VALUES(%s,1,'환불 조건',%s,'본문',ARRAY['본문'])""",(v,text))
            if n==1:
                public = v
        db.execute("INSERT INTO voc.agent_watch(service,enabled_at,last_checked_at) VALUES('discord-agent','2025-01-01',now())")
        question = "어제 구매한 미사용 상품의 환불 규정이 궁금해요."

        def submit(root, message, body=question):
            event = scalar("SELECT pg_temp.intake(%s,%s,'2025-12-22 13:59+09',%s)",root,message,body)
            return scalar("SELECT ticket_id FROM ticket_message WHERE source_event_id=%s",event)

        def model(payload, timeout):
            import json
            assert timeout<=300 and "내부전용" not in str(payload) and "secret.docx" not in str(payload)
            if payload.get("tools"):
                return {"name":"SEARCH","arguments":{"query":question, "tool_reason_code":"POLICY_LOOKUP",
                        "decision_context":{"policy_topic":"REFUND"}}}, {}
            data = json.loads(payload["messages"][-1]["content"])
            key, = payload["structured_outputs"]["json"]["required"]
            output = {"complete": True, "parts":[{"question":question}], "evidence":[1], "lines":[1],
                      "claims":[{"text":"미사용 상품은 구매 후 7일 이내에 환불할 수 있습니다.","lines":[1]}]}
            return {key:output[key]}, {}

        a,b = (Runner(connect,"fixture",model=model,tick=.02) for _ in range(2))
        from .check_notice import exercise as notices
        notices(db, scalar, submit, a)
        # Real intake, LangGraph, worker ACLs and watch. Only the provider is synthetic.
        from .maintenance import deadlines
        def finish(payload, timeout):
            assert payload.get("tools")
            return {"name": "END", "arguments": {"tool_reason_code": "CUSTOMER_ACKNOWLEDGEMENT",
                    "decision_context": {"closing_type": "ACKNOWLEDGEMENT"}}}, {}

        closer = Runner(connect, "fixture", model=finish, tick=.02)
        ticket = submit("5980", "5980", "해결했어요.")
        stamp = scalar("SELECT '2025-12-22 13:59:30+09'::timestamptz")
        event = scalar("SELECT pg_temp.intake('5980','5981',%s,'감사합니다.')", stamp)
        db.execute("INSERT INTO voc.agent_receipt VALUES(%s,%s,%s) ON CONFLICT DO NOTHING", (event,ticket,stamp))
        assert closer.once() == "END"
        assert closer.step("END", "CUSTOMER_ACKNOWLEDGEMENT") == "STALE"
        assert scalar("""SELECT agent_state='ANSWERED' AND status='답변완료' AND agent_question_count=0
                         AND agent_deadline_at=%s+interval '72 hours' FROM ticket WHERE ticket_id=%s""", stamp,ticket)
        assert db.execute("""SELECT tool_name,tool_reason_code,context_value,decide_result,commit_result
                             FROM voc_monitor.agent_decisions_calls WHERE ticket_id=%s""", (ticket,)).fetchall() == [
            ("END","CUSTOMER_ACKNOWLEDGEMENT","ACKNOWLEDGEMENT","END","END")]
        assert not scalar("SELECT count(*) FROM voc.agent_outbox WHERE ticket_id=%s",ticket)
        assert not scalar("SELECT count(*) FROM voc.agent_handoff WHERE ticket_id=%s",ticket)
        assert not scalar("SELECT count(*) FROM ticket_message WHERE ticket_id=%s AND sender_type='agent'",ticket)
        from datetime import timedelta
        expiry = stamp + timedelta(hours=72)
        with db.transaction():
            db.execute("SET LOCAL ROLE voc_agent_watch")
            deadlines(db, expiry-timedelta(microseconds=1))
            assert scalar("SELECT agent_state FROM ticket WHERE ticket_id=%s",ticket) == "ANSWERED"
            deadlines(db, expiry)
            assert scalar("SELECT agent_state FROM ticket WHERE ticket_id=%s",ticket) == "CLOSED"
        ticket = submit("5982","5982","감사합니다.")
        assert closer.once()=="END"
        assert submit("5982","5983","추가 문의가 있어요.") == ticket
        assert closer.claim().ticket == str(ticket)
        submit("5982","5984","상담사 연결해주세요.")
        assert closer.step("END","CONVERSATION_CLOSED") == "STALE"
        assert a.claim().ticket == str(ticket) and a.step("HANDOFF","CUSTOMER_REQUEST") == "HANDOFF"
        print("OK silent END, audit, expiry, duplicate, follow-up and stale END",flush=True)
        capped = submit("5990","5990")
        db.execute("UPDATE ticket SET agent_question_count=10 WHERE ticket_id=%s",(capped,))
        assert a.claim().ticket == str(capped)
        assert a.step("ASK","한 번 더 물어볼까요?") == "HANDOFF"
        assert db.execute("SELECT question_count,reason_code FROM voc.agent_handoff WHERE ticket_id=%s",
                          (capped,)).fetchone() == (10,"MAX_QUESTIONS")
        print("OK eleventh ASK blocked and ten questions preserved",flush=True)
        locked = submit("6000","6000")
        other = submit("6010","6010")
        with db.transaction():
            db.execute("SELECT 1 FROM voc.agent_outbox WHERE ticket_id=%s FOR UPDATE",(locked,))
            with connect() as check:
                check.execute("SET LOCAL statement_timeout='2s'")
                item = check.execute("SELECT * FROM voc.agent_claim(%s,'fixture','test')",(a.worker,)).fetchone()
                assert item[1]==other
        assert b.claim().ticket==str(locked)
        assert b.step("HANDOFF","CUSTOMER_REQUEST")=="HANDOFF"
        assert scalar("SELECT voc.handoff_agent(%s,%s,1,'UNRESOLVED')",company,other)
        target = submit("6100","6100")
        barrier = Barrier(2,timeout=5)

        def race(runner):
            barrier.wait()
            return runner.claim()

        with ThreadPoolExecutor(2) as pool:
            jobs = list(pool.map(race,[a,b]))
        assert jobs.count(None)==1
        if jobs[0] is None:
            a,b=b,a
        db.execute("UPDATE voc.agent_outbox SET lease_until=now()-interval '1 second' WHERE ticket_id=%s",(target,))
        assert b.claim() and a.step("ASK","오래된 답변")=="STALE"
        submit("6100","6101","추가 발화")
        assert b.step("ASK","예전 버전")=="STALE"
        assert a.claim() and len(a.input.turns)==2
        assert a.step("HANDOFF","CUSTOMER_REQUEST")=="HANDOFF"
        print("OK claim, lease recovery, old token, new revision",flush=True)

        # The real chat adapter must stop before generation even when RAG
        # pushes an initially valid conversation over the limit.
        from io import BytesIO
        from unittest.mock import patch
        from .runtime import CLIENT, chat

        def oversized_evidence(payload, timeout):
            if "tools" in payload or "parts" in payload["structured_outputs"]["json"]["required"]:
                return model(payload, timeout)
            return chat(payload, timeout)

        for key, provider, stage in (("6105", chat, "intent"), ("6106", oversized_evidence, "compose.md")):
            target = submit(key, key)
            limited = Runner(connect, "budget", model=provider)
            count = BytesIO(b'{"count":3585,"max_model_len":4096}')
            with patch.object(CLIENT, "open", return_value=count) as send:
                assert limited.once()=="HANDOFF"
                send.assert_called_once()
                assert send.call_args.args[0].full_url.endswith("/tokenize")
            expected = "HANDOFF" if stage == "intent" else "SEARCH"
            assert scalar("SELECT decide_result FROM voc.agent_run WHERE run_id=%s", limited.run_id) == expected
            assert scalar("SELECT reason_code FROM voc.agent_handoff WHERE ticket_id=%s",target)=="CONTEXT_LIMIT"
            assert scalar("SELECT result_code FROM voc.agent_call WHERE run_id=%s AND stage=%s",
                          limited.run_id,stage)=="CONTEXT_LIMIT"
            assert not scalar("SELECT count(*) FROM ticket_message WHERE ticket_id=%s AND sender_type='agent'",target)
        print("OK D03 E07 context limit before generation",flush=True)

        # An HTTP success is not evidence of a valid tool decision.
        invalid = [
            {"name":"UNKNOWN","arguments":{}},
            {"name":"ASK","arguments":{}},
            {"name":"SEARCH","arguments":{"query":"환불","company":"other"}},
            {"name":"ANSWER","arguments":{"answer":"네"}},
        ]
        for i, response in enumerate(invalid):
            key = str(6110+i)
            target = submit(key,key)
            rejected = Runner(connect,"invalid-tool",model=lambda *_args, value=response: (value,{}))
            assert rejected.once()=="HANDOFF"
            codes = db.execute("SELECT result_code FROM voc.agent_call WHERE run_id=%s",
                               (rejected.run_id,)).fetchall()
            assert codes == [("INVALID_TOOL",), ("INVALID_TOOL",)]
            expected = response["name"] if response["name"] in ("ASK", "SEARCH") else "UNKNOWN"
            trace = db.execute("""SELECT tools, invalid_calls, decide_result, decide_reason, commit_result
                                  FROM voc_monitor.agent_decisions WHERE run_id=%s""",
                               (rejected.run_id,)).fetchone()
            assert trace == (f"{expected} → {expected}", 2, "HANDOFF", "INFERENCE_FAILED", "HANDOFF"), trace
            assert not scalar("SELECT count(tool_arguments) FROM voc.agent_call WHERE run_id=%s", rejected.run_id)
            assert scalar("SELECT count(*) FROM voc.agent_handoff WHERE ticket_id=%s",target)==1
            assert not scalar("SELECT count(*) FROM ticket_message WHERE ticket_id=%s AND sender_type='agent'",target)
        print("OK D07 invalid tools rejected and recorded",flush=True)

        # Fail the actual policy SELECT. Its transaction must close before handoff.
        db.execute("REVOKE SELECT ON knowledge.agent_sections FROM voc_agent_worker")
        try:
            failed = submit("6180","6180")
            assert a.once()=="HANDOFF"
            assert scalar("SELECT reason_code FROM voc.agent_handoff WHERE ticket_id=%s",failed)=="INSUFFICIENT_EVIDENCE"
            retry = submit("6190","6190")
            db.execute("ALTER TABLE voc.agent_handoff ADD CONSTRAINT fixture_fail CHECK(false) NOT VALID")
            try:
                try:
                    a.once()
                except psycopg.errors.CheckViolation:
                    pass
                else:
                    raise AssertionError("handoff should fail")
            finally:
                db.execute("ALTER TABLE voc.agent_handoff DROP CONSTRAINT fixture_fail")
            assert scalar("SELECT count(*) FROM voc.agent_outbox WHERE ticket_id=%s",retry)==1
            db.execute("UPDATE voc.agent_outbox SET lease_until=now()-interval '1 second' WHERE ticket_id=%s",(retry,))
            assert b.once()=="HANDOFF"
            assert scalar("SELECT count(*) FROM voc.agent_handoff WHERE ticket_id=%s",retry)==1
        finally:
            db.execute("GRANT SELECT ON knowledge.agent_sections TO voc_agent_worker")
        print("OK policy SQL failure, handoff rollback and lease retry",flush=True)

        # Simulate an index returning a higher-ranked internal chunk. SQL,
        # BM25, fusion, generation and the send gate run with the real worker role.
        hits = []
        for version in (v, public):
            item = scalar("""UPDATE voc.embedding_item i SET encoded_generation=generation
                             FROM knowledge.section s WHERE i.section_id=s.section_id
                             AND s.version_id=%s RETURNING item_id""", version)
            hits.append(str(scalar("""INSERT INTO voc.embedding_chunk
                (item_id,model_name,model_revision,embedding,input_hash,chunk_no,start_line,end_line,start_char,end_char)
                VALUES(%s,%s,'fixture',array_fill(0.01::real,ARRAY[1024])::vector,'test',0,1,1,0,15)
                RETURNING chunk_id""", item, semantic.MODEL)))
        target = submit("6200","6200")
        with (patch.object(semantic, "search", return_value=hits) as index,
              patch.object(semantic, "query_revision", return_value="fixture"),
              patch.object(repository, "hybrid_candidates", wraps=repository.hybrid_candidates) as fusion):
            assert a.once()=="ANSWER",a.outcome
            assert scalar("SELECT tool_arguments FROM voc.agent_call WHERE run_id=%s AND stage='intent'",
                          a.run_id) == {"query": question}
            with db.transaction():
                db.execute("SET LOCAL ROLE voc_monitor_reader")
                trace = db.execute("""SELECT tools, argument_keys, decide_result, commit_result
                                      FROM voc_monitor.agent_decisions WHERE run_id=%s""", (a.run_id,)).fetchone()
                assert trace == ("SEARCH", "query", "SEARCH", "ANSWER"), trace
            assert not scalar("SELECT has_column_privilege('voc_monitor_reader','voc.agent_call','tool_arguments','SELECT')")
            with db.transaction():
                db.execute("SET LOCAL ROLE voc_monitor_reader")
                calls = db.execute("""SELECT ticket_id, tool_reason_code, tool_reason, context_value,
                                      elapsed_ms >= 0, decide_result, commit_result
                                      FROM voc_monitor.agent_decisions_calls WHERE run_id=%s""",
                                   (a.run_id,)).fetchall()
                assert calls == [(target, "POLICY_LOOKUP", "정책 확인에 필요한 정보가 충분함",
                                  "REFUND", True, "SEARCH", "ANSWER")], calls
            assert list(map(str,index.call_args.kwargs["versions"])) == [str(public)]
            dense, lexical = fusion.call_args.args
            for rows in (dense, lexical):
                assert [str(row["chunk_id"]) for row in rows] == [hits[1]]
        print("OK restricted worker hybrid search excludes internal hit from both rankings", flush=True)
        assert scalar("SELECT count(*) FROM voc.agent_call WHERE run_id=%s AND result_code='OK'",a.run_id)>=4
        submit("6250","6250","환불과 교환 비용을 알려주세요.")
        partial = Runner(connect, "partial", model=model)
        assert partial.once()=="HANDOFF"
        request = scalar("SELECT request_key FROM ticket_message WHERE agent_run_id=%s",a.run_id)
        check="SELECT voc.agent_delivery_ready(%s,%s,%s)"
        assert scalar(check,company,target,request)
        db.execute("UPDATE knowledge.document SET document_kind='internal' WHERE document_id="
                   "(SELECT document_id FROM knowledge.document_version WHERE version_id=%s)", (public,))
        assert not scalar(check,company,target,request)
        assert scalar("SELECT agent_state FROM ticket WHERE ticket_id=%s",target)=="HANDOFF"
        db.execute("UPDATE knowledge.document SET document_kind='customer' WHERE document_id="
                   "(SELECT document_id FROM knowledge.document_version WHERE version_id=%s)", (public,))
        # Keep single_answer, LangGraph, persistence and delivery real. Stub only
        # the model, index and the Discord boundary.
        import json
        from .delivery import dispatch, delivery
        inquiry = "어제 구매한 상품을 환불할 수 있나요?"
        ask = "상품을 사용하셨나요?"

        def ask_model(payload, timeout):
            if payload.get("tools"):
                return {"name":"SEARCH","arguments":{"query":inquiry}}, {}
            key, = payload["structured_outputs"]["json"]["required"]
            return {key: {"parts":[{"question": inquiry}], "evidence":[1], "claims":[],
                          "question": ask, "needed": True}[key]}, {}

        parent = "1574583810085879871"
        sent = []

        def send(url, data=None, *args, **kwargs):
            if not data:
                return dict(id=url.split("/")[-1], type=12, guild_id="1567812692176019546", parent_id=parent)
            body = json.loads(data)
            sent.append(body["content"])
            return dict(id=str(910000+len(sent)), channel_id=url.split("/")[-2], nonce=body["nonce"],
                        author={"id":"67"}, timestamp=scalar("SELECT clock_timestamp()").isoformat())

        with (patch.object(semantic, "search", return_value=hits),
              patch.object(semantic, "query_revision", return_value="fixture"),
              patch.dict(os.environ, VOC_DISCORD_REPLY_SOURCE_COMPANY="discord-closure",
                         VOC_DISCORD_REPLY_PARENT_ID=parent),
              patch.object(delivery, "discord_bot_token", return_value="fixture")):
            pending = submit("6260","6260",inquiry)
            first = Runner(connect,"fixture",model=ask_model)
            assert first.once()=="ASK", first.outcome
            assert db.execute("SELECT decide_result,outcome FROM voc.agent_run WHERE run_id=%s",
                              (first.run_id,)).fetchone()==("SEARCH","ASK")
            assert dispatch(db,"67",send)=="sent" and sent==[ask]
            assert scalar("SELECT agent_question_count FROM ticket WHERE ticket_id=%s",pending)==1
            assert submit("6260","6261","미사용입니다.")==pending
            assert a.once()=="ANSWER", a.outcome
            assert any(text==ask for _,text in a.input.turns)
            assert dispatch(db,"67",send)=="sent" and "7일" in sent[-1]
            from .maintenance import deadlines
            assert deadlines(db,scalar("SELECT agent_deadline_at FROM ticket WHERE ticket_id=%s",pending))==1
            assert scalar("SELECT agent_state FROM ticket WHERE ticket_id=%s",pending)=="CLOSED"
        print("OK policy SEARCH -> ASK -> customer reply -> SEARCH -> ANSWER",flush=True)
        submit("6290","6290")
        with patch.object(semantic, "search", side_effect=semantic.Unavailable("offline")), \
             patch.object(repository, "search") as fallback:
            assert a.once()=="HANDOFF"
            fallback.assert_not_called()
        set_published(db, public, False)
        submit("6300","6300")
        assert a.once()=="HANDOFF"
        print("OK public evidence, citations, pre-send revocation and private-only fallback",flush=True)

        target = submit("6400","6400")
        started, finish = Event(), Event()

        def slow(payload, timeout):
            started.set()
            assert finish.wait(5)
            return {"name":"ASK","arguments":{"question":"제품을 사용하셨나요?"}}, {}

        b.model=slow
        with ThreadPoolExecutor(1) as pool:
            task=pool.submit(b.once)
            assert started.wait(5)
            initial=scalar("SELECT heartbeat_at FROM voc.agent_worker WHERE worker_id=%s",b.worker)
            time.sleep(.09)
            assert scalar("SELECT heartbeat_at FROM voc.agent_worker WHERE worker_id=%s",b.worker)>initial
            clock(18)
            finish.set()
            assert task.result(timeout=3)=="ASK"
        assert scalar("SELECT agent_state FROM ticket WHERE ticket_id=%s",target)=="SENDING"
        assert not scalar("SELECT EXISTS(SELECT FROM voc.agent_handoff WHERE ticket_id=%s)",target)
        # A new customer message supersedes the queued question.
        submit("6400","6401","상담사 연결 부탁드립니다.")
        request = scalar("SELECT request_key FROM ticket_message WHERE agent_run_id=%s",b.run_id)
        assert not scalar(check,company,target,request)
        assert b.claim().ticket==str(target)
        assert b.step("HANDOFF","CUSTOMER_REQUEST")=="HANDOFF"
        clock(14)
        target = submit("6500","6500")
        attempts=[]
        def fail(payload, timeout):
            attempts.append(timeout)
            raise TimeoutError
        b.model=fail
        assert b.once()=="HANDOFF" and len(attempts)==2
        assert scalar("SELECT reason_code FROM voc.agent_handoff WHERE ticket_id=%s",target)=="MODEL_RESPONSE_TIMEOUT"
        print("OK live heartbeat, question across 18:00, retry budget",flush=True)
        from .check_delivery import exercise
        exercise(db,scalar,submit,a,company,public,staff)
        if os.getenv("AGENT_LOAD_TEST")=="1" and name=="fresh":
            from .check_load import measure
            measure(db)
        if os.getenv("AGENT_COMPOSE_TEST")=="1" and name=="fresh":
            from .check_compose import exercise as failover
            failover(db,scalar,submit)
        if os.getenv("AGENT_MONITOR_TEST")=="1" and name=="fresh":
            from .check_monitor import verify
            verify(db)
        if (os.getenv("AGENT_FOCUS") in ("handoff","limit","correction") and os.getenv("AGENT_ACCEPTANCE")=="1"
                and os.getenv("AGENT_TEST_LOCAL_GPU")=="1" and name=="fresh"):
            from .acceptance import acceptance
            acceptance(db,connect,scalar,company,public,staff)
        elif os.getenv("AGENT_TEST_LOCAL_GPU")=="1" and name=="fresh":
            set_published(db, public, True)
            target = submit("6600","6600")
            runner = Runner(connect,"local-gpu",compare=True)
            result=runner.once()
            print("GPU",result,db.execute("SELECT stage,result_code,round(extract(epoch FROM finished_at-started_at)*1000) FROM voc.agent_call WHERE run_id=%s ORDER BY ordinal",(runner.run_id,)).fetchall())
            assert result=="ANSWER" and "7일" in scalar("SELECT body FROM ticket_message WHERE agent_run_id=%s",runner.run_id)
            request = scalar("SELECT request_key FROM ticket_message WHERE agent_run_id=%s",runner.run_id)
            set_published(db, public, False)
            assert not scalar(check,company,target,request)
            set_published(db, public, True)
            submit("6700","6700","어제 샀고 미사용입니다. 환불 가능 여부와 배송비 부담을 알려 주세요.")
            result = runner.once()
            print("GPU Q10 revoked, Q11",result,db.execute("SELECT stage,result_code FROM voc.agent_call WHERE run_id=%s ORDER BY ordinal",(runner.run_id,)).fetchall())
            assert result=="HANDOFF"
            import subprocess
            target = submit("6800","6800","사람 상담사와 직접 대화하고 싶어요.")
            command = [sys.executable, "-m", "workers.agent.runtime", "--once", "--compare",
                       "--build", "cli-test", "--socket",host,"--database",name]
            output = subprocess.check_output(command,env=dict(os.environ,PGUSER="postgres"),text=True,timeout=190)
            assert output.strip()=="HANDOFF"
            assert scalar("SELECT reason_code FROM voc.agent_handoff WHERE ticket_id=%s",target)=="CUSTOMER_REQUEST"
            print("OK local GPU CLI CUSTOMER_REQUEST")
            if os.getenv("AGENT_ACCEPTANCE")=="1":
                from .acceptance import acceptance
                acceptance(db,connect,scalar,company,public,staff)


if __name__=="__main__":
    main(*sys.argv[1:])
