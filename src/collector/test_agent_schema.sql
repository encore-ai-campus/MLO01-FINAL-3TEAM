-- Disposable PostgreSQL only. Seed with the existing Discord form fixture.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL plpgsql.check_asserts=on;
DO $$
DECLARE
  t uuid;
  other uuid;
  r uuid;
BEGIN
  SELECT ticket_id INTO STRICT t FROM public.visible_ticket WHERE title='배송 문의' LIMIT 1;
  SELECT ticket_id INTO STRICT other FROM public.visible_ticket WHERE ticket_id<>t LIMIT 1;
  ASSERT NOT EXISTS (SELECT FROM public.ticket WHERE agent_state IS NOT NULL);
  ASSERT NOT EXISTS (SELECT FROM voc.agent_watch);
  ASSERT NOT EXISTS (SELECT FROM voc.agent_outbox);
  ASSERT has_column_privilege('voc_agent_worker','public.visible_ticket','agent_state','SELECT');
  ASSERT NOT has_column_privilege('voc_agent_worker','public.ticket','agent_state','UPDATE');
  ASSERT NOT has_table_privilege('voc_live_classifier','voc.agent_run','INSERT');
  ASSERT has_column_privilege('voc_live_classifier','public.visible_ticket','agent_state','SELECT');
  UPDATE public.ticket SET agent_state='PROCESSING',customer_message_revision=1 WHERE ticket_id=t;
  INSERT INTO voc.agent_run(ticket_id,revision,worker_id,build_revision)
    VALUES(t,1,gen_random_uuid(),'fixture') RETURNING run_id INTO r;
  BEGIN
    UPDATE public.ticket SET agent_question_count=6 WHERE ticket_id=t;
    RAISE EXCEPTION 'accepted six questions';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
  BEGIN
    UPDATE public.ticket SET agent_state='WAITING_CUSTOMER' WHERE ticket_id=t;
    RAISE EXCEPTION 'accepted missing deadline';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
  BEGIN
    INSERT INTO voc.agent_outbox(ticket_id,latest_revision,pending_count,active_run_id)
      VALUES(other,1,0,r);
    RAISE EXCEPTION 'accepted another ticket run';
  EXCEPTION WHEN foreign_key_violation THEN NULL;
  END;
  INSERT INTO public.ticket_message(ticket_id,body,sender_type,message_type,delivery_status,
                                    created_at,agent_run_id,agent_kind,request_key)
    VALUES(t,'fixture','agent','reply','sending',now(),r,'ASK',gen_random_uuid());
  BEGIN
    UPDATE public.ticket_message SET delivery_status='sent',sent_at=now() WHERE agent_run_id=r;
    RAISE EXCEPTION 'accepted missing provider id';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
  BEGIN
    UPDATE public.ticket_message SET agent_attempts=5 WHERE agent_run_id=r;
    RAISE EXCEPTION 'accepted fifth attempt';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
  UPDATE public.ticket_message SET delivery_status='sent',sent_at=now(),
    provider_message_id='123',agent_attempts=1 WHERE agent_run_id=r;
  INSERT INTO voc.agent_handoff(ticket_id,run_id,revision,reason_code,question_count,customer_inputs)
    SELECT t,r,1,'CUSTOMER_REQUEST',1,jsonb_agg(jsonb_build_object('id',ticket_message_id))
    FROM public.ticket_message WHERE ticket_id=t AND sender_type='customer';
  BEGIN
    INSERT INTO voc.agent_handoff SELECT * FROM voc.agent_handoff WHERE ticket_id=t;
    RAISE EXCEPTION 'accepted duplicate handoff';
  EXCEPTION WHEN unique_violation THEN NULL;
  END;
END $$;
DO $$
DECLARE
    tenant uuid;
    actor uuid;
    doc uuid;
    v uuid;
    next_v uuid;
BEGIN
    SELECT company_id INTO STRICT tenant FROM public.company WHERE email_domain='discord-form.test';
    INSERT INTO public.staff_user(company_id,email,password_hash)
        VALUES(tenant,'policy@test.invalid','unused') RETURNING staff_user_id INTO actor;
    INSERT INTO knowledge.document(company_id,title) VALUES(tenant,'가상 환불 정책') RETURNING document_id INTO doc;
    INSERT INTO knowledge.document_version(company_id,document_id,version_no,effective_from,effective_to,
        original_name,original_docx,file_sha256,uploaded_by)
        VALUES(tenant,doc,1,current_date,current_date+1,'test.docx','',repeat('0',64),actor)
        RETURNING version_id INTO v;
    ASSERT NOT (SELECT is_customer_visible FROM knowledge.document_version WHERE version_id=v);
    ASSERT knowledge.set_customer_visibility(tenant,v,actor,true);
    ASSERT NOT knowledge.set_customer_visibility(tenant,v,actor,true);
    ASSERT NOT EXISTS (SELECT FROM knowledge.customer_policy_ids(tenant,current_date));
    UPDATE knowledge.document_version SET published_at=now() WHERE version_id=v;
    ASSERT v IN (SELECT knowledge.customer_policy_ids(tenant,current_date));
    ASSERT NOT EXISTS (SELECT FROM knowledge.customer_policy_ids(gen_random_uuid(),current_date));
    ASSERT NOT EXISTS (SELECT FROM knowledge.customer_policy_ids(tenant,current_date+1));
    ASSERT NOT EXISTS (SELECT FROM knowledge.customer_policy_ids(tenant,current_date-1));
    INSERT INTO knowledge.document_version(company_id,document_id,version_no,effective_from,
        original_name,original_docx,file_sha256,uploaded_by)
        VALUES(tenant,doc,2,current_date+1,'test.docx','',repeat('1',64),actor)
        RETURNING version_id INTO next_v;
    ASSERT NOT (SELECT is_customer_visible FROM knowledge.document_version WHERE version_id=next_v);
    BEGIN
        PERFORM knowledge.set_customer_visibility(tenant,v,gen_random_uuid(),false);
        RAISE EXCEPTION 'accepted unrelated actor';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    ASSERT knowledge.set_customer_visibility(tenant,v,actor,false);
    ASSERT NOT EXISTS (SELECT FROM knowledge.customer_policy_ids(tenant,current_date));
    ASSERT (SELECT count(*)=2 FROM knowledge.document_visibility_history
            WHERE version_id=v AND changed_by=actor AND company_id=tenant);
    ASSERT (SELECT published_at IS NOT NULL FROM knowledge.document_version WHERE version_id=v);
END $$;
ROLLBACK;
