-- Run on a disposable database after collector/schema.sql and collector/ticket_schema.sql.
\set ON_ERROR_STOP on
BEGIN;
-- Legacy Gmail routing must remain unaffected even when new Agent intake is enabled.
DO $$ BEGIN
    IF to_regclass('voc.agent_watch') IS NOT NULL THEN
        INSERT INTO voc.agent_watch(service,enabled_at,last_checked_at)
        VALUES('discord-agent','2020-01-01',now()) ON CONFLICT DO NOTHING;
    END IF;
END $$;
SET LOCAL plpgsql.check_asserts=on;
CREATE FUNCTION pg_temp.test_mail(company text, mailbox text, source text, kind text, sender text) RETURNS uuid
LANGUAGE plpgsql AS $$
DECLARE event uuid:=gen_random_uuid();
BEGIN
    INSERT INTO voc.bronze_message VALUES(event,company,'gmail',mailbox,source,'gmail_api',
        '2026-01-02T03:04:05Z','{}','{}');
    INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,source_message_id,
        source_conversation_id,message_kind,sender_ref,sender_display_name,title,body_text,body_version,
        occurred_at,received_at,source_metadata_json)
    VALUES(4,event,company,'gmail',mailbox,source,'shared-thread',kind,sender,'시험 고객',NULL,
        E'\n  배송 문의!\n다음 줄',1,NULL,'2026-01-02T03:04:05Z','{"label_ids":[],"to_addresses":[]}');
    RETURN event;
END $$;

DO $$
DECLARE
    company_one uuid; company_two uuid; test_domain_id uuid; channel_one uuid; channel_two uuid;
    registered_mailbox constant text := 'helpdesk@example.invalid';
    customer_mail constant text := 'client@example.invalid';
    e1 uuid; e2 uuid; e3 uuid; e_other uuid; missing uuid; original public.ticket%ROWTYPE;
    discord_event uuid:=gen_random_uuid(); discord_ticket uuid; discord_channel uuid;
BEGIN
    INSERT INTO public.domain(name) VALUES('테스트 도메인') RETURNING domain_id INTO test_domain_id;
    INSERT INTO public.company(name,email_domain,domain_id) VALUES('테스트 회사 1','qa1.invalid',test_domain_id)
        RETURNING company_id INTO company_one;
    INSERT INTO public.company(name,email_domain,domain_id) VALUES('테스트 회사 2','qa2.invalid',test_domain_id)
        RETURNING company_id INTO company_two;
    INSERT INTO public.channel(company_id,name,type) VALUES(company_one,'테스트 메일함','gmail') RETURNING channel_id INTO channel_one;
    INSERT INTO public.channel(company_id,name,type) VALUES(company_two,'테스트 메일함','gmail') RETURNING channel_id INTO channel_two;

    e1 := pg_temp.test_mail('fixture-a',registered_mailbox,'original','unknown',customer_mail);
    ASSERT NOT EXISTS(SELECT FROM public.ticket WHERE source_event_id=e1);
    UPDATE voc.silver_message SET message_kind='customer_inquiry' WHERE event_id=e1;
    ASSERT (SELECT reason='unregistered_source' FROM voc.ticket_projection_issue WHERE event_id=e1);

    INSERT INTO voc.ticket_source_connection VALUES('fixture-a','gmail',registered_mailbox,'',company_one,channel_one);
    SELECT * INTO STRICT original FROM public.visible_ticket WHERE source_event_id=e1;
    ASSERT original.company_id=company_one AND original.ticket_number='00000001';
    ASSERT original.status='미처리' AND original.title='배송 문의' AND original.assignee_id IS NULL;
    ASSERT original.sentiment_status='pending' AND original.category_status='pending';
    ASSERT original.created_at=original.updated_at AND original.created_at='2026-01-02T03:04:05Z';
    ASSERT NOT EXISTS(SELECT FROM voc.ticket_projection_issue WHERE event_id=e1);
    ASSERT (SELECT body=E'\n  배송 문의!\n다음 줄' AND created_at=original.created_at
            FROM public.ticket_message WHERE source_event_id=e1);
    ASSERT (SELECT array_agg(analysis_kind ORDER BY analysis_kind)=ARRAY['category','embedding','sentiment']
            FROM voc.ticket_analysis_outbox WHERE event_id=e1);

    -- Replays and role corrections preserve independent staff workflow and the first number.
    UPDATE public.ticket SET status='보류' WHERE ticket_id=original.ticket_id;
    PERFORM voc.project_ticket(e1);
    UPDATE voc.silver_message SET message_kind='unknown' WHERE event_id=e1;
    ASSERT NOT EXISTS(SELECT FROM public.visible_ticket WHERE source_event_id=e1);
    ASSERT NOT EXISTS(SELECT FROM voc.ticket_analysis_outbox WHERE event_id=e1);
    UPDATE voc.silver_message SET message_kind='customer_inquiry' WHERE event_id=e1;
    ASSERT (SELECT ticket_id=original.ticket_id AND ticket_number='00000001' AND status='보류'
            FROM public.visible_ticket WHERE source_event_id=e1);
    ASSERT (SELECT count(*)=1 FROM public.ticket_message WHERE source_event_id=e1);
    ASSERT (SELECT count(*)=3 FROM voc.ticket_analysis_outbox WHERE event_id=e1);

    UPDATE voc.silver_message SET body_version=2, body_text='승인된 본문 정정' WHERE event_id=e1;
    ASSERT (SELECT body_version=2 AND body='승인된 본문 정정' FROM public.ticket_message WHERE source_event_id=e1);
    ASSERT (SELECT array_agg(model_text ORDER BY body_version)=ARRAY[E'\n  배송 문의!\n다음 줄','승인된 본문 정정']
            FROM voc.model_text_history WHERE event_id=e1);
    ASSERT (SELECT count(*)=6 FROM voc.ticket_analysis_outbox WHERE event_id=e1);

    e2 := pg_temp.test_mail('fixture-a',registered_mailbox,'second','customer_inquiry',upper(customer_mail));
    ASSERT (SELECT customer_id=original.customer_id AND ticket_number='00000002' FROM public.visible_ticket WHERE source_event_id=e2);
    e_other := pg_temp.test_mail('fixture-a',registered_mailbox,'staff','staff_reply',customer_mail);
    ASSERT NOT EXISTS(SELECT FROM public.ticket WHERE source_event_id=e_other);
    missing := pg_temp.test_mail('fixture-a',registered_mailbox,'no-sender','customer_inquiry',NULL);
    ASSERT (SELECT reason='missing_sender' FROM voc.ticket_projection_issue WHERE event_id=missing);
    ASSERT NOT EXISTS(SELECT FROM public.ticket WHERE source_event_id=missing);

    INSERT INTO voc.ticket_source_connection VALUES('fixture-b','gmail',registered_mailbox,'',company_two,channel_two);
    e3 := pg_temp.test_mail('fixture-b',registered_mailbox,'other-tenant','customer_inquiry',customer_mail);
    ASSERT (SELECT customer_id<>original.customer_id AND company_id=company_two AND ticket_number='00000001'
            FROM public.visible_ticket WHERE source_event_id=e3);
    INSERT INTO public.channel(company_id,name,type) VALUES(company_one,'테스트 디스코드','discord')
        RETURNING channel_id INTO discord_channel;
    INSERT INTO voc.ticket_source_connection VALUES('fixture-a','discord','server','room',company_one,discord_channel);
    INSERT INTO voc.bronze_message VALUES(discord_event,'fixture-a','discord','server','message','discord_history',
        now(),'{}','{}');
    INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,source_message_id,
        source_channel_id,source_conversation_id,message_kind,sender_ref,body_text,body_version,received_at,source_metadata_json)
    VALUES(4,discord_event,'fixture-a','discord','server','message','room','message','customer_inquiry',
           'user','배송 문의',1,now(),'{}');
    SELECT ticket_id INTO STRICT discord_ticket FROM public.visible_ticket WHERE source_event_id=discord_event;
    INSERT INTO public.ticket_duplicate_candidate VALUES(discord_ticket,original.ticket_id) ON CONFLICT DO NOTHING;
    INSERT INTO public.ticket_duplicate_candidate VALUES(original.ticket_id,discord_ticket) ON CONFLICT DO NOTHING;
    ASSERT (SELECT count(*)=1 FROM public.ticket_duplicate_candidate
            WHERE ticket_id=least(original.ticket_id,discord_ticket) AND candidate_ticket_id=greatest(original.ticket_id,discord_ticket));
    BEGIN
        INSERT INTO public.ticket_duplicate_candidate SELECT original.ticket_id,ticket_id FROM public.ticket WHERE source_event_id=e2;
        RAISE EXCEPTION 'same-channel candidate accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        INSERT INTO public.ticket_duplicate_candidate SELECT discord_ticket,ticket_id FROM public.ticket WHERE source_event_id=e3;
        RAISE EXCEPTION 'cross-company candidate accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        UPDATE public.ticket SET channel_id=channel_two WHERE ticket_id=original.ticket_id;
        RAISE EXCEPTION 'cross-company channel assignment accepted';
    EXCEPTION WHEN foreign_key_violation THEN NULL;
    END;
    ASSERT length(voc.ticket_display_title(repeat('긴',70),'본문'))=50;
    ASSERT length(voc.ticket_display_title(NULL,repeat('긴',70)))=40;
    ASSERT voc.ticket_display_title(NULL,'!!!')='문의';
    UPDATE public.ticket SET embedding='[1,0]'::vector,embedding_model='fixture'
    WHERE ticket_id=original.ticket_id RETURNING * INTO original;
    INSERT INTO public.ticket_message(ticket_id,body,sender_type,message_type,created_at)
    VALUES(original.ticket_id,'사내 메모','staff','memo',now());
    ASSERT (SELECT embedding_revision=original.embedding_revision AND embedding IS NOT NULL
            FROM public.ticket WHERE ticket_id=original.ticket_id);
    UPDATE public.ticket_message SET body='고객이 수정한 문의 원문' WHERE source_event_id=e1;
    ASSERT (SELECT embedding IS NULL AND embedding_model IS NULL AND embedding_revision>original.embedding_revision
            FROM public.ticket WHERE ticket_id=original.ticket_id);
    ASSERT position('고객이 수정한 문의 원문' in voc.ticket_embedding_text(original.ticket_id))>0;
    ASSERT position('사내 메모' in voc.ticket_embedding_text(original.ticket_id))=0;
    UPDATE public.ticket SET embedding='[1,0]'::vector,embedding_model='fixture'
    WHERE ticket_id=original.ticket_id AND embedding_revision=original.embedding_revision;
    ASSERT NOT FOUND;
END $$;
DO $$ BEGIN
    IF to_regclass('voc.agent_watch') IS NOT NULL THEN
        ASSERT NOT EXISTS (SELECT FROM ticket t JOIN voc.bronze_message b ON b.event_id=t.source_event_id
                           WHERE b.source_channel_type='gmail' AND t.agent_state IS NOT NULL);
    END IF;
END $$;
ROLLBACK;
