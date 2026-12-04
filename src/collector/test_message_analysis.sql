\set ON_ERROR_STOP on
BEGIN;
SET LOCAL plpgsql.check_asserts=on;

-- TC-F01, TC-D01, TC-D04, TC-D08, TC-D09.
DO $$
DECLARE
    shop uuid;
    shop_domain uuid;
    room uuid;
    start_at timestamptz := clock_timestamp()-interval '1 hour';
    sample record;
    root_id uuid;
    event uuid;
    followup_id uuid;
    first_id uuid;
BEGIN
    INSERT INTO public.domain(name) VALUES ('Discord softening test') RETURNING domain_id INTO shop_domain;
    INSERT INTO public.company(email_domain,name,domain_id) VALUES ('softening.test','Softening test',shop_domain)
    RETURNING company_id INTO shop;
    INSERT INTO public.channel(company_id,name,type) VALUES (shop,'문의하기','discord') RETURNING channel_id INTO room;
    INSERT INTO voc.ticket_source_connection (
        source_company_id,source_channel_type,source_connection_id,source_channel_id,company_id,channel_id,
        discord_message_analysis_from
    ) VALUES ('softening-test','discord','1567812692176019546','1574583810085879871',shop,room,start_at);

    FOR sample IN SELECT * FROM (VALUES
        ('100','100','900',start_at-interval '1 second',false),
        ('101','100','900',start_at,true),
        ('200','200','901',NULL::timestamptz,true)
    ) AS cases(message,root,thread,occurred,enabled) LOOP
        event := gen_random_uuid();
        INSERT INTO voc.bronze_message(event_id,source_company_id,source_channel_type,source_connection_id,
            source_message_id,origin,received_at,context_json,raw_payload_json)
        VALUES (event,'softening-test','discord','1567812692176019546',sample.message,'discord_history',clock_timestamp(),
            jsonb_build_object('channel_id',sample.thread,'is_thread',true,'form_parent','1574583810085879871',
                'form_root',sample.root,'form_requester','42','form_title','문의 원제목'),'{}');
        INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,
            source_message_id,source_conversation_id,source_channel_id,message_kind,sender_ref,
            body_text,body_version,occurred_at,received_at,source_metadata_json)
        VALUES (4,event,'softening-test','discord','1567812692176019546',sample.message,sample.thread,sample.thread,
            'customer_inquiry','42','문의 원본문',1,sample.occurred,clock_timestamp(),'{}');
        PERFORM voc.project_ticket(event);
        ASSERT (SELECT count(*) FROM voc.ticket_message_analysis a WHERE a.event_id=event)
            = CASE WHEN sample.enabled THEN 1 ELSE 0 END;
        ASSERT (SELECT count(*) FROM voc.ticket_analysis_outbox o WHERE o.event_id=event AND analysis_kind='sentiment')=1;
        IF sample.message='100' THEN
            SELECT ticket_id INTO STRICT root_id FROM public.ticket WHERE source_event_id=event;
            UPDATE public.ticket SET sentiment='매우 부정',sentiment_status='succeeded' WHERE ticket_id=root_id;
            ASSERT (SELECT sentiment='부정' FROM voc.ticket_display WHERE ticket_id=root_id);
            UPDATE public.ticket SET sentiment='긍정' WHERE ticket_id=root_id;
        ELSIF sample.message='101' THEN
            followup_id := event;
        ELSE
            first_id := event;
        END IF;
    END LOOP;
    ASSERT (SELECT count(*)=2 FROM public.ticket WHERE company_id=shop);
    ASSERT (SELECT count(*)=2 FROM public.ticket_message WHERE ticket_id=root_id);
    ASSERT (SELECT body='감성 분석 중' FROM voc.ticket_message_display WHERE source_event_id=followup_id);
    ASSERT (SELECT t.title='감성 분석 중' FROM voc.ticket_display t
            JOIN public.ticket original USING(ticket_id) WHERE original.source_event_id=first_id);
    UPDATE voc.ticket_message_analysis SET sentiment_state='succeeded',sentiment='부정',softening_state='pending'
        WHERE event_id=followup_id;
    ASSERT (SELECT sentiment='부정' FROM voc.ticket_display WHERE ticket_id=root_id);
    ASSERT (SELECT body='순화 중' FROM voc.ticket_message_display WHERE source_event_id=followup_id);
    UPDATE voc.ticket_message_analysis SET softening_state='succeeded',softened_body='표시할 순화 본문'
        WHERE event_id=followup_id;
    ASSERT (SELECT body='표시할 순화 본문' FROM voc.ticket_message_display WHERE source_event_id=followup_id);
    ASSERT (SELECT body='문의 원본문' FROM public.ticket_message WHERE source_event_id=followup_id);
    UPDATE voc.silver_message SET body_version=2,body_text='새로운 문의 본문' WHERE event_id=followup_id;
    ASSERT (SELECT body='감성 분석 중' FROM voc.ticket_message_display WHERE source_event_id=followup_id);
    ASSERT (SELECT sentiment='긍정' FROM voc.ticket_display WHERE ticket_id=root_id);
END $$;

ROLLBACK;
