-- Disposable DB after schema, ticket_schema, mcp_schema and ticket_recontact_schema.
BEGIN;
SET LOCAL plpgsql.check_asserts=on;
CREATE FUNCTION pg_temp.receive_mail_test(mid text, thread text, sender text, account text DEFAULT 'desk@example.test')
RETURNS uuid LANGUAGE plpgsql AS $$
DECLARE eid uuid := gen_random_uuid(); form boolean := account='notion';
BEGIN
    INSERT INTO voc.bronze_message VALUES
        (eid,'test450',CASE WHEN form THEN 'mcp' ELSE 'gmail' END,account,mid,
         CASE WHEN form THEN 'mcp_tool' ELSE 'gmail_api' END,now(),
         CASE WHEN form THEN jsonb_build_object('provider','notion','stream_id','forms','external_id',thread,
                   'mapped',jsonb_build_object('conversation_id',thread)) ELSE '{"label":"VOC"}'::jsonb END,'{}');
    INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,
        source_message_id,source_conversation_id,source_channel_id,message_kind,sender_ref,title,body_text,
        body_version,received_at,source_metadata_json)
    VALUES (4,eid,'test450',CASE WHEN form THEN 'mcp' ELSE 'gmail' END,account,mid,thread,
        CASE WHEN form THEN 'forms' END,'customer_inquiry',sender,'same title',mid,1,now(),
        CASE WHEN form THEN '{}'::jsonb ELSE '{"label_ids":[],"to_addresses":[]}'::jsonb END);
    RETURN eid;
END $$;

DO $$
DECLARE domain_key uuid; company_key uuid; other_company uuid; root uuid; original uuid; incoming uuid; second_root uuid;
BEGIN
    INSERT INTO public.domain(name) VALUES ('notion450') RETURNING domain_id INTO domain_key;
    INSERT INTO public.company(email_domain,domain_id) VALUES ('test450.invalid',domain_key) RETURNING company_id INTO company_key;
    INSERT INTO public.channel(company_id,name,type) VALUES (company_key,'form','mcp'),(company_key,'mail','gmail');
    INSERT INTO voc.ticket_source_connection(source_company_id,source_channel_type,source_connection_id,source_channel_id,company_id,channel_id)
        SELECT 'test450',type,CASE type WHEN 'gmail' THEN 'desk@example.test' ELSE 'notion' END,
               CASE type WHEN 'gmail' THEN '' ELSE 'forms' END,company_id,channel_id
        FROM public.channel WHERE company_id=company_key;
    root := pg_temp.receive_mail_test('first','page1','notion:QA','notion');
    SELECT ticket_id INTO STRICT original FROM public.ticket WHERE source_event_id=root;
    INSERT INTO public.ticket_message(ticket_id,reply_source_event_id,body,sender_type,message_type,created_at,
        delivery_route,delivery_status,delivery_mailbox,delivery_recipient)
    VALUES (original,root,'answer','staff','reply',now(),'notion_gmail_send','sending','desk@example.test','a@example.test');
    incoming := pg_temp.receive_mail_test('early','thread1','a@example.test');
    ASSERT EXISTS (SELECT FROM voc.ticket_projection_issue WHERE event_id=incoming AND reason='notion_gmail_pending');
    UPDATE public.ticket_message SET delivery_status='sent',sent_at=now(),provider_message_id='sent1',provider_thread_id='thread1'
        WHERE reply_source_event_id=root;
    ASSERT EXISTS (SELECT FROM voc.notion_gmail_thread WHERE provider_thread_id='thread1');
    ASSERT EXISTS (SELECT FROM public.ticket_message WHERE ticket_id=original AND source_event_id=incoming);
    ASSERT NOT EXISTS (SELECT FROM voc.ticket_projection_issue WHERE event_id=incoming);
    INSERT INTO voc.notion_form_contact VALUES (root,now(),'changed@example.test');
    UPDATE public.ticket SET status='답변완료' WHERE ticket_id=original;
    incoming := pg_temp.receive_mail_test('followup','thread1','a@example.test');
    PERFORM voc.project_ticket(incoming);
    ASSERT (SELECT count(*) FROM public.ticket_message WHERE ticket_id=original AND source_event_id=incoming)=1;
    ASSERT (SELECT count(*) FROM public.ticket WHERE company_id=company_key)=1;
    ASSERT EXISTS (SELECT FROM public.ticket WHERE ticket_id=original AND source_event_id=root
                   AND status='미처리' AND recontact_pending_at IS NOT NULL);
    incoming := pg_temp.receive_mail_test('sent1','thread1','a@example.test');
    ASSERT NOT EXISTS (SELECT FROM public.ticket_message WHERE source_event_id=incoming);
    incoming := pg_temp.receive_mail_test('other-sender','thread1','b@example.test');
    ASSERT EXISTS (SELECT FROM public.ticket WHERE source_event_id=incoming AND ticket_id<>original);
    incoming := pg_temp.receive_mail_test('other-thread','thread2','a@example.test');
    ASSERT EXISTS (SELECT FROM public.ticket WHERE source_event_id=incoming AND ticket_id<>original);
    incoming := pg_temp.receive_mail_test('other-both','thread3','c@example.test');
    ASSERT EXISTS (SELECT FROM public.ticket WHERE source_event_id=incoming AND ticket_id<>original);
    ASSERT NOT EXISTS (
        SELECT FROM public.ticket t JOIN public.ticket_message m USING(ticket_id)
        WHERE t.company_id=company_key AND t.ticket_id<>original
          AND (m.sender_type='staff' OR m.source_event_id IS DISTINCT FROM t.source_event_id)
    );
    incoming := pg_temp.receive_mail_test('unknown-account','thread1','a@example.test','other@example.test');
    ASSERT NOT EXISTS (SELECT FROM public.ticket_message WHERE source_event_id=incoming);
    INSERT INTO public.company(email_domain,domain_id) VALUES ('other450.invalid',domain_key) RETURNING company_id INTO other_company;
    INSERT INTO public.channel(company_id,name,type) VALUES (other_company,'mail','gmail');
    INSERT INTO voc.ticket_source_connection(source_company_id,source_channel_type,source_connection_id,source_channel_id,company_id,channel_id)
        SELECT 'test450','gmail','other@example.test','',company_id,channel_id FROM public.channel WHERE company_id=other_company;
    ASSERT EXISTS (SELECT FROM public.ticket WHERE source_event_id=incoming AND company_id=other_company);
    ASSERT NOT EXISTS (SELECT FROM public.ticket_message WHERE source_event_id=incoming AND ticket_id=original);
    second_root := pg_temp.receive_mail_test('second','page2','notion:QA','notion');
    INSERT INTO public.ticket_message(ticket_id,reply_source_event_id,body,sender_type,message_type,created_at,
        delivery_route,delivery_status,delivery_mailbox,delivery_recipient,sent_at,provider_message_id,provider_thread_id)
    SELECT ticket_id,second_root,'answer','staff','reply',now(),'notion_gmail_send','sent','desk@example.test',
        'a@example.test',now(),'sent2','thread1' FROM public.ticket WHERE source_event_id=second_root;
    incoming := pg_temp.receive_mail_test('ambiguous','thread1','a@example.test');
    ASSERT EXISTS (SELECT FROM voc.ticket_projection_issue WHERE event_id=incoming AND reason='notion_gmail_ambiguous');
    ASSERT NOT EXISTS (SELECT FROM public.ticket_message WHERE source_event_id=incoming);
END $$;
ROLLBACK;
