"""One-second, open-loop Silver intake stages. No LLM or customer traffic."""
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from statistics import mean
from unittest.mock import patch
from uuid import uuid4

import psycopg

from .delivery import delivery, dispatch


def measure(db):
    assert db.info.host.startswith("/tmp/") and db.info.dbname=="fresh"
    fixture=(Path(__file__).resolve().parents[2]/"collector/test_agent_intake.sql").read_text()
    local=threading.local()
    connections=[]
    accepted=set()

    def init():
        conn=psycopg.connect(db.info.dsn,autocommit=True)
        connections.append(conn)
        conn.execute(fixture[fixture.index("CREATE FUNCTION pg_temp.intake"):fixture.index("DO $$")])
        local.db=conn

    def emit(key,scheduled):
        local.db.execute("SELECT pg_temp.intake(%s,%s,'2025-12-22 13:00+09','가상 문의')",(key,key))
        return (time.monotonic()-scheduled)*1000

    def mock(url,data=None,*args,**kwargs):
        if data is None:
            return dict(id=url.split("/")[-1],type=12,guild_id="1567812692176019546",parent_id="1574583810085879871")
        nonce=json.loads(data)["nonce"]
        assert nonce not in accepted
        accepted.add(nonce)
        return dict(id=str(9500000+len(accepted)),channel_id=url.split("/")[-2],nonce=nonce,
                    author={"id":"67"},timestamp=db.execute("SELECT clock_timestamp()").fetchone()[0].isoformat())

    owner=uuid4()
    def drain():
        with db.transaction():
            job=db.execute("SELECT * FROM voc.agent_claim(%s,'load','mock')",(owner,)).fetchone()
            if not job:
                return False
            assert db.execute("SELECT voc.agent_step(%s,%s,%s,%s,%s,%s,'ASK','구매일을 알려주시겠어요?')",
                              (owner,*job[:5])).fetchone()[0]=="ASK"
        assert dispatch(db,"67",mock)=="sent"
        return True

    with ExitStack() as stack:
        stack.callback(lambda: [c.close() for c in connections])
        pool=stack.enter_context(ThreadPoolExecutor(8,initializer=init))
        stack.enter_context(patch.dict(os.environ,VOC_DISCORD_REPLY_SOURCE_COMPANY="discord-closure",
                                       VOC_DISCORD_REPLY_PARENT_ID="1574583810085879871"))
        stack.enter_context(patch.object(delivery,"discord_bot_token",return_value="fixture"))
        for rate in (1,10,50,100,200,400,600):
            jobs=[]
            base=100000000+rate*1000
            start=time.monotonic()
            for i in range(rate):
                scheduled=start+i/rate
                time.sleep(max(0,scheduled-time.monotonic()))
                jobs.append(pool.submit(emit,str(base+i),scheduled))
            lat=sorted(j.result() for j in jobs)
            elapsed=time.monotonic()-start
            rows=db.execute("""SELECT count(distinct s.event_id),count(distinct t.ticket_id)
                FROM voc.silver_message s JOIN ticket t ON t.source_event_id=s.event_id
                WHERE s.source_company_id='discord-closure' AND s.source_message_id BETWEEN %s AND %s
                AND length(s.source_message_id)=9 AND t.agent_state='PENDING'""",(str(base),str(base+rate-1))).fetchone()
            assert rows==(rate,rate)
            count=0
            while drain():
                count+=1
            assert count==rate
            print("LOAD",json.dumps(dict(target=rate,silver=rows[0],pending=rows[1],sent=count,
                  completed_rps=round(rate/max(1,elapsed),2),drain_s=round(time.monotonic()-start-elapsed,3),
                  mean_ms=round(mean(lat),2),max_ms=round(max(lat),2),
                  **{f"p{p}_ms":round(lat[(rate*p-1)//100],2) for p in (50,95,99)})),flush=True)
    assert len(accepted)==1361
    print("OK L02 Silver to mock delivery",len(accepted),flush=True)
