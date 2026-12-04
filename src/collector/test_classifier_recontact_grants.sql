BEGIN;

-- Recreate the worker's pre-migration column access for the resolution path.
-- The schema manifest must supply the new timestamp on both relations.
GRANT USAGE ON SCHEMA voc TO voc_live_classifier;
GRANT SELECT (ticket_id, source_event_id, company_id, channel_id, customer_id, ticket_number,
              status, category_id, category_status, created_at, inquiry_state, inquiry_target_id,
              inquiry_decided_at) ON public.visible_ticket TO voc_live_classifier;
GRANT SELECT (ticket_id, source_event_id, company_id, domain_id, channel_id, customer_id,
              ticket_number, title, status, assigned_team_id, assignee_id, category_id, sentiment,
              embedding, sentiment_status, category_status, created_at, updated_at, csv_import_kind,
              is_category_manual, category_review_reason, category_applied_body_version,
              category_applied_preprocess_version, inquiry_state, inquiry_target_id, previous_ticket_id,
              inquiry_decided_by, inquiry_decided_at, inquiry_late, recontact_pending_at,
              embedding_model, embedding_revision),
      UPDATE (inquiry_state, inquiry_decided_at, inquiry_late, previous_ticket_id)
      ON public.ticket TO voc_live_classifier;
GRANT SELECT (ticket_id, source_event_id, sender_type, message_type, delivery_status, sent_at,
              linked_ticket_id) ON public.ticket_message TO voc_live_classifier;
GRANT SELECT (schema_version, event_id, source_company_id, source_channel_type, source_connection_id,
              source_message_id, source_conversation_id, source_channel_id, reply_to_message_id,
              message_kind, body_version, occurred_at, received_at) ON voc.silver_message TO voc_live_classifier;

DO $$
DECLARE
    company uuid;
    domain uuid;
    channel uuid;
    customer uuid;
    closed_ticket uuid;
    open_ticket uuid;
    inquiry uuid := gen_random_uuid();
    relation regclass;
BEGIN
    INSERT INTO public.domain(name) VALUES ('fixture') RETURNING domain_id INTO domain;
    INSERT INTO public.company(email_domain,domain_id) VALUES ('fixture.invalid',domain) RETURNING company_id INTO company;
    INSERT INTO public.channel(company_id,name,type) VALUES (company,'fixture','gmail') RETURNING channel_id INTO channel;
    INSERT INTO public.customer(company_id,source_type,external_customer_id)
        VALUES (company,'gmail','fixture') RETURNING customer_id INTO customer;
    INSERT INTO public.ticket(company_id,domain_id,channel_id,customer_id,title,csv_import_kind,
                              category_status,inquiry_state,created_at,updated_at,manually_closed_at)
        VALUES (company,domain,channel,customer,'closed','migration','succeeded','classifying',now(),now(),now())
        RETURNING ticket_id INTO closed_ticket;
    INSERT INTO public.ticket(company_id,domain_id,channel_id,customer_id,title,csv_import_kind,
                              category_status,inquiry_state,created_at,updated_at)
        VALUES (company,domain,channel,customer,'open','migration','succeeded','classifying',now(),now())
        RETURNING ticket_id INTO open_ticket;

    INSERT INTO voc.bronze_message(event_id,source_company_id,source_channel_type,source_connection_id,
                                   source_message_id,origin,received_at,context_json,raw_payload_json)
        VALUES (inquiry,'fixture','discord','555','42','discord_gateway',now(),'{}','{}');
    INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,
                                   source_message_id,source_conversation_id,source_channel_id,message_kind,sender_ref,
                                   body_text,body_version,received_at,source_metadata_json)
        VALUES (4,inquiry,'fixture','discord','555','42','888','888','customer_inquiry','7','fixture body',1,now(),'{}');
    INSERT INTO public.ticket_message(ticket_id,source_event_id,body,body_version,sender_type,message_type,created_at)
        VALUES (open_ticket,inquiry,'fixture body',1,'customer','inquiry',now());
    INSERT INTO voc.model_text_history(company_id,event_id,preprocess_version,body_version,silver_schema_version,model_text)
        VALUES (company,inquiry,1,1,4,'fixture body');
    INSERT INTO voc.ticket_message_analysis(company_id,event_id,preprocess_version,body_version)
        VALUES (company,inquiry,1,1);

    SET LOCAL ROLE voc_live_classifier;
    ASSERT NOT voc.resolve_inquiry(company, closed_ticket), 'manually closed ticket was processed';
    ASSERT voc.resolve_inquiry(company, open_ticket), 'open ticket was skipped';
    ASSERT (SELECT inquiry_state='standalone' FROM public.visible_ticket WHERE ticket_id=open_ticket);
    UPDATE voc.ticket_message_analysis SET sentiment_state='succeeded',sentiment='부정',
        softening_state='pending',softening_ready_at=clock_timestamp()
    WHERE event_id=inquiry AND sentiment_reviewed_at IS NULL;
    ASSERT (SELECT sentiment='부정' FROM public.ticket WHERE ticket_id=open_ticket);
    ASSERT NOT has_column_privilege(current_user,'voc.ticket_message_analysis','softened_body','UPDATE');
    FOREACH relation IN ARRAY ARRAY['public.ticket'::regclass, 'public.visible_ticket'::regclass] LOOP
        ASSERT has_column_privilege(current_user, relation, 'manually_closed_at', 'SELECT');
        ASSERT NOT has_column_privilege(current_user, relation, 'manually_closed_at', 'UPDATE');
        ASSERT NOT has_table_privilege(current_user, relation, 'SELECT');
    END LOOP;
END $$;

ROLLBACK;
