BEGIN;
SET LOCAL plpgsql.check_asserts=on;
CREATE FUNCTION pg_temp.intake(root text,msg text,stamp timestamptz,body text DEFAULT '문의',
                               extra jsonb DEFAULT '{}') RETURNS uuid LANGUAGE plpgsql AS $$
DECLARE
    event uuid := gen_random_uuid();
    room text := root||'0';
    guild text := '1567812692176019546';
BEGIN
    INSERT INTO voc.bronze_message(event_id,source_company_id,source_channel_type,source_connection_id,
            source_message_id,origin,received_at,context_json,raw_payload_json)
    VALUES (event,'discord-closure','discord',guild,msg,'discord_history',stamp,
            jsonb_build_object('channel_id',room,'is_thread',true,'form_parent','1574583810085879871',
                'form_requester','500','form_root',root,'form_title','문의')||extra,'{}');
    INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,
        source_message_id,source_conversation_id,source_channel_id,message_kind,sender_ref,body_text,body_version,
        received_at,source_metadata_json)
    VALUES (4,event,'discord-closure','discord',guild,msg,room,room,'customer_inquiry','500',body,1,stamp,'{}');
    RETURN event;
END $$;
DO $$
DECLARE
    stamp timestamptz := '2025-12-22 13:00+09';
    t uuid;
    owner uuid;
    root uuid;
    e uuid;
    category uuid;
    txt text;
BEGIN
    INSERT INTO voc.agent_watch(service,enabled_at,last_checked_at) VALUES('discord-agent',stamp,stamp);
    -- Older Delivery images must still be able to send during a rolling update.
    ASSERT (SELECT bool_and(voc.agent_open_at(hour)) FROM
            generate_series(stamp,stamp+interval '7 days',interval '1 hour') hour);
    e:=pg_temp.intake('900','900',stamp-interval '1 ms');
    PERFORM pg_temp.intake('900','901',stamp);
    ASSERT (SELECT agent_state IS NULL FROM ticket WHERE source_event_id=e);
    root:=pg_temp.intake('910','910',stamp,'첫 질문');
    SELECT ticket_id,company_id INTO STRICT t,owner FROM ticket WHERE source_event_id=root;
    PERFORM voc.project_ticket(root);
    ASSERT (SELECT pending_count=1 AND due_at=stamp+interval '2 sec' FROM voc.agent_outbox WHERE ticket_id=t);
    FOR i IN 1..4 LOOP
        e:=pg_temp.intake('910',(910+i)::text,stamp+i*interval '1 sec',repeat(i::text,4000));
        IF i=1 THEN
            ASSERT (SELECT due_at=stamp+interval '3 sec' FROM voc.agent_outbox WHERE ticket_id=t);
        END IF;
    END LOOP;
    ASSERT (SELECT pending_count=5 AND latest_revision=5 AND due_at=stamp+interval '6 sec'
            FROM voc.agent_outbox WHERE ticket_id=t);
    PERFORM voc.queue_ticket_embedding(t);
    ASSERT NOT EXISTS(SELECT FROM voc.embedding_item WHERE ticket_id=t);
    ASSERT NOT EXISTS(SELECT FROM voc.model_text_history h JOIN ticket_message m ON m.source_event_id=h.event_id
                      WHERE m.ticket_id=t);
    ASSERT NOT EXISTS(SELECT FROM voc.feature_snapshot WHERE ticket_id=t);
    ASSERT NOT voc.handoff_agent(owner,t,4,'CUSTOMER_REQUEST');
    BEGIN
        PERFORM voc.handoff_agent(owner,t,5,'CUSTOMER_REQUEST');
        RAISE EXCEPTION 'rollback check';
    EXCEPTION WHEN raise_exception THEN
        ASSERT SQLERRM='rollback check';
    END;
    ASSERT (SELECT agent_state='PENDING' FROM ticket WHERE ticket_id=t);
    ASSERT NOT EXISTS(SELECT FROM voc.agent_handoff WHERE ticket_id=t);
    ASSERT voc.handoff_agent(owner,t,5,'CUSTOMER_REQUEST');
    ASSERT NOT voc.handoff_agent(owner,t,5,'CUSTOMER_REQUEST');
    ASSERT NOT EXISTS(SELECT FROM voc.agent_outbox WHERE ticket_id=t);
    ASSERT (SELECT jsonb_array_length(customer_inputs)=5 FROM voc.agent_handoff WHERE ticket_id=t);
    SELECT body INTO STRICT txt FROM voc.agent_category_input WHERE source_event_id=root;
    ASSERT length(txt)>16000 AND right(txt,4)='4444' AND txt=voc.ticket_customer_text(t);
    ASSERT right(voc.ticket_embedding_text(t),4)='4444';
    ASSERT (SELECT count(*)=7 FROM voc.ticket_analysis_outbox a JOIN ticket_message m ON a.event_id=m.source_event_id
            WHERE m.ticket_id=t);
    ASSERT (SELECT count(*)=5 FROM voc.ticket_message_analysis a JOIN ticket_message m ON a.event_id=m.source_event_id
            WHERE m.ticket_id=t);
    ASSERT EXISTS(SELECT FROM voc.embedding_item WHERE ticket_id=t);
    PERFORM pg_temp.intake('910','915',stamp+interval '6 sec');
    ASSERT (SELECT customer_message_revision=5 AND agent_state='HANDOFF' FROM ticket WHERE ticket_id=t);
    ASSERT (SELECT body=txt FROM voc.agent_category_input WHERE source_event_id=root);
    ASSERT EXISTS (SELECT FROM voc.ticket_analysis_outbox a JOIN voc.bronze_message b USING(event_id)
                   WHERE b.source_company_id='discord-closure' AND b.source_message_id='915' AND a.analysis_kind='embedding');
    INSERT INTO category(domain_id,name) SELECT domain_id,'수동' FROM company WHERE company_id=owner
        RETURNING category_id INTO category;
    e:=pg_temp.intake('920','920',stamp+interval '5 hours','저녁',jsonb_build_object('form_category_id',category));
    ASSERT EXISTS(SELECT FROM ticket JOIN voc.agent_outbox USING(ticket_id)
                  WHERE source_event_id=e AND agent_state='PENDING' AND category_id=category);
    ASSERT voc.handoff_agent(owner,(SELECT ticket_id FROM ticket WHERE source_event_id=e),1,'CUSTOMER_REQUEST');
    ASSERT NOT EXISTS(SELECT FROM voc.ticket_analysis_outbox WHERE event_id=e AND analysis_kind='category');
    e:=pg_temp.intake('921','921','2025-12-27 00:00+09','주말 자정 문의');
    ASSERT EXISTS(SELECT FROM ticket JOIN voc.agent_outbox USING(ticket_id)
                  WHERE source_event_id=e AND agent_state='PENDING' AND pending_count=1);
    e:=pg_temp.intake('925','925',stamp);
    PERFORM pg_temp.intake('925','926',stamp+interval '9 seconds');
    ASSERT (SELECT due_at=stamp+interval '10 seconds' FROM ticket JOIN voc.agent_outbox USING(ticket_id)
            WHERE source_event_id=e);
    UPDATE voc.silver_message SET body_text='수정',body_version=2 WHERE event_id=e;
    ASSERT (SELECT customer_message_revision=2 FROM ticket WHERE source_event_id=e);
    e:=pg_temp.intake('930','930',stamp,'[첨부파일]','{"attachment_only":true}');
    ASSERT (SELECT reason_code='ATTACHMENT_REQUIRED' FROM ticket JOIN voc.agent_handoff USING(ticket_id) WHERE source_event_id=e);
    UPDATE voc.agent_watch SET unavailable_since=stamp;
    e:=pg_temp.intake('940','940',stamp+interval '299 seconds');
    ASSERT (SELECT agent_state='PENDING' FROM ticket WHERE source_event_id=e);
    PERFORM pg_temp.intake('940','941',stamp+interval '300 seconds');
    ASSERT (SELECT reason_code='AGENT_WORKER_UNAVAILABLE' FROM ticket JOIN voc.agent_handoff USING(ticket_id) WHERE source_event_id=e);
    -- A followup that causes handoff belongs to the root embedding batch, even on replay.
    PERFORM voc.project_ticket((SELECT event_id FROM voc.bronze_message WHERE source_company_id='discord-closure' AND source_message_id='941'));
    ASSERT (SELECT count(*)=1 FROM voc.ticket_analysis_outbox a JOIN ticket_message m ON a.event_id=m.source_event_id
            JOIN ticket q USING(ticket_id) WHERE q.source_event_id=e AND a.analysis_kind='embedding');
    UPDATE voc.agent_watch SET unavailable_since=NULL;
    PERFORM pg_temp.intake('950','951',stamp+interval '1 second');
    e:=pg_temp.intake('950','950',stamp);
    SELECT ticket_id INTO STRICT t FROM ticket WHERE source_event_id=e;
    ASSERT (SELECT customer_message_revision=2 FROM ticket WHERE ticket_id=t);
    UPDATE ticket SET agent_state='WAITING_CUSTOMER',agent_deadline_at=stamp+interval '72 hours' WHERE ticket_id=t;
    e:=pg_temp.intake('950','952',stamp+interval '72 hours');
    ASSERT NOT EXISTS(SELECT FROM ticket_message WHERE source_event_id=e);
END $$;
ROLLBACK;
