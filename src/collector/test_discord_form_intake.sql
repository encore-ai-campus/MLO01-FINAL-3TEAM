-- Run on a disposable DB after collector/schema-order.txt.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL plpgsql.check_asserts=on;
DO $$
DECLARE
    shop uuid;
    shop_domain uuid;
    other_domain uuid;
    channel uuid;
    shipping uuid;
    payment uuid;
    other_category uuid;
    original uuid;
    received uuid;
    moment timestamptz;
    sample record;
BEGIN
    INSERT INTO public.domain(name) VALUES ('Discord form test') RETURNING domain_id INTO shop_domain;
    INSERT INTO public.domain(name) VALUES ('Other form domain') RETURNING domain_id INTO other_domain;
    INSERT INTO public.company(email_domain,name,domain_id) VALUES ('discord-form.test','Discord form test',shop_domain)
        RETURNING company_id INTO shop;
    INSERT INTO public.channel(company_id,name,type) VALUES (shop,'문의접수','discord') RETURNING channel_id INTO channel;
    INSERT INTO public.category(domain_id,name) VALUES (shop_domain,'배송') RETURNING category_id INTO shipping;
    INSERT INTO public.category(domain_id,name) VALUES (shop_domain,'결제') RETURNING category_id INTO payment;
    INSERT INTO public.category(domain_id,name) VALUES (other_domain,'결제') RETURNING category_id INTO other_category;
    INSERT INTO voc.ticket_source_connection(source_company_id,source_channel_type,source_connection_id,source_channel_id,
                                              company_id,channel_id,auto_customer_start_at)
    VALUES ('discord-form','discord','100','200',shop,channel,clock_timestamp()-interval '1 hour');

    FOR sample IN SELECT * FROM (VALUES
        ('300','300','400','200',shipping,'배송 문의',true),
        ('301','300','400','200',shipping,'배송 후속 문의',true),
        ('302','302','401','200',payment,'결제 문의',true),
        ('303','303','402','200',other_category,'다른 도메인',true),
        ('304','304','403','201',shipping,'다른 접수 채널',false)
    ) AS cases(message_id,root_id,thread_id,parent_id,category_id,title,confirmed)
    LOOP
        received := gen_random_uuid();
        moment := clock_timestamp();
        INSERT INTO voc.bronze_message(event_id,source_company_id,source_channel_type,source_connection_id,
            source_message_id,origin,received_at,context_json,raw_payload_json)
        VALUES (received,'discord-form','discord','100',sample.message_id,'discord_history',moment,
                jsonb_build_object('channel_id',sample.thread_id,'is_thread',true,'form_parent',sample.parent_id,
                    'form_requester','500','form_root',sample.root_id,'form_title',sample.title,
                    'form_category_id',sample.category_id), '{}');
        INSERT INTO voc.standardize_outbox(event_id) VALUES (received);
        INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,
            source_message_id,source_conversation_id,source_channel_id,message_kind,sender_ref,body_text,body_version,
            received_at,source_metadata_json)
        VALUES (4,received,'discord-form','discord','100',sample.message_id,sample.thread_id,sample.thread_id,
                'unknown','500','문의 본문',1,moment,'{}');
        ASSERT (SELECT (verified_message_kind='customer_inquiry') IS TRUE FROM voc.standardize_outbox WHERE event_id=received)
               = sample.confirmed;
        IF NOT sample.confirmed THEN CONTINUE; END IF;
        UPDATE voc.silver_message SET message_kind='customer_inquiry' WHERE event_id=received;
        IF sample.category_id=other_category THEN
            ASSERT NOT EXISTS(SELECT FROM public.ticket WHERE source_event_id=received);
            ASSERT (SELECT reason='invalid_discord_form_category' FROM voc.ticket_projection_issue WHERE event_id=received);
            CONTINUE;
        END IF;
        ASSERT (SELECT category_id=sample.category_id AND category_status='succeeded' AND is_category_manual
                FROM public.ticket WHERE source_event_id=received);
        ASSERT (SELECT array_agg(analysis_kind ORDER BY analysis_kind)=ARRAY['embedding','sentiment']
                FROM voc.ticket_analysis_outbox WHERE event_id=received);
        IF sample.message_id='300' THEN
            SELECT ticket_id INTO STRICT original FROM public.ticket WHERE source_event_id=received AND title='배송 문의';
        ELSIF sample.message_id='301' THEN
            ASSERT voc.resolve_inquiry(shop);
            ASSERT (SELECT inquiry_target_id=original AND inquiry_state='linked' FROM public.ticket WHERE source_event_id=received);
            ASSERT (SELECT ticket_id=original FROM public.ticket_message WHERE source_event_id=received);
            -- Projection replay must leave the linked message on the original ticket.
            PERFORM voc.project_ticket(received);
            ASSERT (SELECT count(*)=2 FROM public.ticket_message WHERE ticket_id=original);
        END IF;
    END LOOP;
    ASSERT (SELECT count(*)=3 FROM public.ticket WHERE company_id=shop);
END $$;

DO $$
DECLARE
    guild constant text := '1567812692176019546';
    parent constant text := '1574583810085879871';
    shop uuid;
    shop_domain uuid;
    channel uuid;
    event uuid;
    target uuid;
    sample record;
BEGIN
    INSERT INTO public.domain(name) VALUES ('Discord closure test') RETURNING domain_id INTO shop_domain;
    INSERT INTO public.company(email_domain,name,domain_id) VALUES ('discord-closure.test','Closure test',shop_domain)
        RETURNING company_id INTO shop;
    INSERT INTO public.channel(company_id,name,type) VALUES (shop,'문의하기','discord') RETURNING channel_id INTO channel;
    INSERT INTO voc.ticket_source_connection(source_company_id,source_channel_type,source_connection_id,source_channel_id,
                                              company_id,channel_id,auto_customer_start_at)
    VALUES ('discord-closure','discord',guild,parent,shop,channel,clock_timestamp()-interval '1 hour');

    FOR sample IN SELECT * FROM (VALUES
        ('699','700','710','early'), ('700','700','710','root'), ('701','700','710','open'), ('702','700','710','manual'),
        ('800','800','810','root'), ('801','800','810','expired')
    ) AS cases(message_id,root_id,thread_id,closure)
    LOOP
        IF sample.closure='manual' THEN
            UPDATE public.ticket SET manually_closed_at=now() WHERE ticket_id=target;
        ELSIF sample.closure='expired' THEN
            INSERT INTO public.ticket_message(ticket_id,body,sender_type,message_type,delivery_status,sent_at,created_at)
            VALUES (target,'이전 답변','staff','reply','sent',now()-interval '73 hours',now()-interval '73 hours');
            UPDATE public.ticket SET status='답변완료' WHERE ticket_id=target;
        END IF;
        event := gen_random_uuid();
        INSERT INTO voc.bronze_message(event_id,source_company_id,source_channel_type,source_connection_id,
            source_message_id,origin,received_at,context_json,raw_payload_json)
        VALUES (event,'discord-closure','discord',guild,sample.message_id,'discord_history',now(),
            jsonb_build_object('channel_id',sample.thread_id,'is_thread',true,'form_parent',parent,
                'form_requester','500','form_root',sample.root_id,'form_title','종료 시연'), '{}');
        INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,
            source_message_id,source_conversation_id,source_channel_id,message_kind,sender_ref,body_text,body_version,
            received_at,source_metadata_json)
        VALUES (4,event,'discord-closure','discord',guild,sample.message_id,sample.thread_id,sample.thread_id,
                'customer_inquiry','500','문의 본문',1,now(),'{}');
        IF sample.closure='early' THEN
            ASSERT EXISTS(SELECT FROM voc.ticket_projection_issue
                          WHERE event_id=event AND reason='discord_form_root_pending');
        ELSIF sample.closure='root' THEN
            SELECT ticket_id INTO STRICT target FROM public.ticket WHERE source_event_id=event;
            IF sample.root_id='700' THEN
                ASSERT EXISTS(SELECT FROM public.ticket_message m JOIN voc.bronze_message b ON b.event_id=m.source_event_id
                              WHERE m.ticket_id=target AND b.source_message_id='699');
                ASSERT (SELECT count(*)=1 FROM public.ticket WHERE company_id=shop);
                ASSERT (SELECT recontact_pending_at IS NOT NULL FROM public.ticket WHERE ticket_id=target);
            END IF;
        ELSIF sample.closure='open' THEN
            ASSERT (SELECT ticket_id=target FROM public.ticket_message WHERE source_event_id=event);
        ELSE
            ASSERT NOT EXISTS(SELECT FROM public.ticket_message WHERE source_event_id=event);
            ASSERT NOT EXISTS(SELECT FROM public.ticket WHERE source_event_id=event);
            ASSERT EXISTS(SELECT FROM voc.ticket_projection_issue WHERE event_id=event AND reason='discord_form_closed');
        END IF;
    END LOOP;
END $$;
ROLLBACK;
