CREATE INDEX IF NOT EXISTS ticket_notion_delivery_lookup ON public.ticket_message
    (delivery_mailbox, provider_thread_id, delivery_recipient)
    WHERE delivery_route='notion_gmail_send' AND delivery_status IN ('sent','sending','unknown');

CREATE OR REPLACE VIEW voc.notion_gmail_delivery AS
SELECT t.ticket_id,t.company_id,b.source_company_id,m.delivery_mailbox,m.delivery_recipient,
       m.provider_thread_id,m.provider_message_id,m.delivery_status,m.sent_at
FROM public.ticket_message m
JOIN public.ticket t ON t.ticket_id=m.ticket_id AND t.source_event_id=m.reply_source_event_id
JOIN voc.bronze_message b ON b.event_id=t.source_event_id
WHERE m.sender_type='staff' AND m.message_type='reply' AND m.delivery_route='notion_gmail_send'
  AND m.delivery_status IN ('sent','sending','unknown')
  AND b.source_channel_type='mcp' AND b.origin='mcp_tool' AND b.context_json->>'provider'='notion'
  AND b.context_json->>'external_id'=b.context_json#>>'{mapped,conversation_id}';

-- Collectors need only the registered thread IDs, never the staff message body or recipient.
CREATE OR REPLACE VIEW voc.notion_gmail_thread AS
SELECT DISTINCT d.source_company_id,d.delivery_mailbox,d.provider_thread_id
FROM voc.notion_gmail_delivery d JOIN voc.ticket_source_connection r
  ON (r.company_id,r.source_company_id,r.source_channel_type,r.source_connection_id,r.source_channel_id)
    =(d.company_id,d.source_company_id,'gmail',d.delivery_mailbox,'')
WHERE d.delivery_status='sent' AND d.sent_at IS NOT NULL AND d.provider_message_id<>''
  AND d.provider_thread_id<>'' AND d.delivery_recipient<>'';
CREATE OR REPLACE FUNCTION voc.project_ticket(source_id uuid) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    s voc.silver_message%ROWTYPE;
    destination record;
    projected_ticket_id uuid;
    owner_id uuid;
    projected_customer_id uuid;
    external_id text;
    issue text;
    capture jsonb;
    intake_room text;
    form_category uuid;
    team_form boolean;
    pending_reply uuid;
    form_closed boolean;
    matches uuid[];
    waiting boolean;
    outbound boolean;
BEGIN
    SELECT * INTO STRICT s FROM voc.silver_message WHERE event_id=source_id AND schema_version=4;
    -- A route can be registered concurrently with the arrival of its first message.
    -- A fresh statement after the lock sees the winning transaction in READ COMMITTED.
    PERFORM pg_advisory_xact_lock(hashtextextended('ticket-route:' || s.source_company_id, 0));
    -- Re-read after the lock so backfills never publish a superseded message kind or version.
    SELECT * INTO STRICT s FROM voc.silver_message WHERE event_id=source_id AND schema_version=4;
    IF s.message_kind <> 'customer_inquiry' THEN
        DELETE FROM voc.ticket_projection_issue WHERE event_id=source_id;
        DELETE FROM voc.ticket_analysis_outbox WHERE event_id=source_id AND published_at IS NULL;
        RETURN;
    END IF;
    SELECT context_json INTO STRICT capture FROM voc.bronze_message WHERE event_id=source_id;
    intake_room := voc.source_intake_room(s.source_channel_id,capture);
    team_form := s.source_channel_type='discord' AND intake_room<>s.source_channel_id
                 AND voc.is_team_discord_room(s.source_connection_id,intake_room);
    SELECT ticket_id,company_id INTO projected_ticket_id,owner_id FROM public.ticket WHERE source_event_id=source_id;
    IF projected_ticket_id IS NULL THEN
        -- Ignore parent chat already in flight when the collector switches to forms.
        IF s.source_channel_type='discord' AND voc.is_team_discord_room(s.source_connection_id,s.source_channel_id) THEN
            RETURN;
        END IF;
        SELECT c.company_id, c.domain_id, r.channel_id INTO destination
        FROM voc.ticket_source_connection r JOIN public.company c USING(company_id)
        WHERE (r.source_company_id,r.source_channel_type,r.source_connection_id,r.source_channel_id) =
              (s.source_company_id,s.source_channel_type,s.source_connection_id,intake_room);
        issue := CASE WHEN NOT FOUND THEN 'unregistered_source'
                      WHEN destination.domain_id IS NULL THEN 'missing_company_domain'
                      WHEN nullif(btrim(s.sender_ref),'') IS NULL THEN 'missing_sender' END;
        IF issue IS NULL AND s.source_channel_type='discord' AND intake_room <> s.source_channel_id THEN
            IF s.sender_ref IS DISTINCT FROM capture->>'form_requester' THEN
                issue := 'invalid_discord_form_requester';
            ELSIF capture ? 'form_category_id' OR NOT team_form THEN
                SELECT c.category_id INTO form_category FROM public.category c
                WHERE c.domain_id=destination.domain_id AND c.category_id::text=capture->>'form_category_id';
                IF NOT FOUND THEN
                    issue := 'invalid_discord_form_category';
                END IF;
            ELSIF capture->>'form_root'=s.source_message_id AND nullif(btrim(capture->>'form_title'),'') IS NULL THEN
                issue := 'invalid_discord_form_title';
            END IF;
        END IF;
        IF issue IS NULL AND s.source_channel_type='gmail'
           AND to_regclass('voc.notion_gmail_delivery') IS NOT NULL THEN
            -- Replays keep the original decision, including after a route or contact change.
            SELECT m.ticket_id INTO projected_ticket_id FROM public.ticket_message m
            JOIN public.ticket t USING(ticket_id)
            WHERE m.source_event_id=source_id AND t.company_id=destination.company_id;
            IF NOT FOUND THEN
                SELECT array_agg(DISTINCT d.ticket_id) FILTER (WHERE d.delivery_status='sent'
                           AND d.sent_at IS NOT NULL AND d.provider_message_id<>''
                           AND d.provider_message_id<>s.source_message_id
                           AND d.provider_thread_id=s.source_conversation_id),
                       bool_or(d.delivery_status IN ('sending','unknown')),
                       bool_or(d.provider_message_id=s.source_message_id)
                INTO matches,waiting,outbound FROM voc.notion_gmail_delivery d
                WHERE d.company_id=destination.company_id AND d.source_company_id=s.source_company_id
                  AND d.delivery_mailbox=s.source_connection_id AND d.delivery_recipient=s.sender_ref
                  AND (d.provider_thread_id=s.source_conversation_id OR d.provider_thread_id IS NULL);
                IF outbound OR s.source_metadata_json->'label_ids' ?| ARRAY['SENT','DRAFT','SPAM','TRASH','CHAT'] THEN
                    RETURN;
                ELSIF cardinality(matches)>1 THEN
                    issue := 'notion_gmail_ambiguous';
                ELSIF cardinality(matches)=1 THEN
                    SELECT t.ticket_id INTO projected_ticket_id FROM public.ticket t
                    WHERE t.ticket_id=matches[1] AND t.company_id=destination.company_id FOR UPDATE;
                ELSIF waiting THEN
                    issue := 'notion_gmail_pending';
                END IF;
            END IF;
        END IF;
        IF issue IS NULL AND team_form AND capture->>'form_root'<>s.source_message_id THEN
            SELECT t.ticket_id,
                (t.manually_closed_at IS NOT NULL OR t.inquiry_state IS NOT DISTINCT FROM 'linked'
                 OR t.agent_state IN ('CLOSED','EXPIRED')
                 OR s.received_at>=t.agent_deadline_at
                 OR ((t.agent_state IS NULL OR t.agent_state='HANDOFF') AND t.status='답변완료' AND EXISTS (
                    SELECT FROM public.ticket_message m WHERE m.ticket_id=t.ticket_id
                    AND m.sender_type='staff' AND m.message_type='reply' AND m.delivery_status='sent' AND m.linked_ticket_id IS NULL
                    GROUP BY m.ticket_id HAVING max(m.sent_at)+interval '72 hours'<=now()
                 )))
            INTO projected_ticket_id,form_closed
            FROM voc.bronze_message root
            JOIN public.ticket t ON t.source_event_id=root.event_id
            WHERE (root.source_company_id,root.source_channel_type,root.source_connection_id,root.source_message_id)
                  =(s.source_company_id,'discord',s.source_connection_id,capture->>'form_root')
              AND (root.context_json->>'form_root',root.context_json->>'channel_id',root.context_json->>'form_requester',
                   voc.source_intake_room(root.context_json->>'channel_id',root.context_json))
                  =(root.source_message_id,s.source_channel_id,s.sender_ref,intake_room)
              AND (t.company_id,t.channel_id)=(destination.company_id,destination.channel_id)
            FOR UPDATE OF t;
            IF NOT FOUND THEN
                issue := 'discord_form_root_pending';
            END IF;
        END IF;
        IF issue IS NULL AND projected_ticket_id IS NOT NULL THEN
            IF form_closed AND NOT EXISTS (SELECT FROM public.ticket_message WHERE source_event_id=source_id) THEN
                INSERT INTO voc.ticket_projection_issue(event_id,reason) VALUES (source_id,'discord_form_closed')
                ON CONFLICT (event_id) DO UPDATE SET reason=excluded.reason
                WHERE voc.ticket_projection_issue.reason IS DISTINCT FROM excluded.reason;
                RETURN;
            END IF;
            INSERT INTO public.ticket_message(ticket_id,source_event_id,body,body_version,sender_type,message_type,created_at)
            VALUES (projected_ticket_id,source_id,s.body_text,s.body_version,'customer','inquiry',coalesce(s.occurred_at,s.received_at))
            ON CONFLICT(source_event_id) DO NOTHING;
            IF FOUND THEN
                UPDATE public.ticket SET status='미처리',recontact_pending_at=clock_timestamp(),updated_at=clock_timestamp()
                WHERE ticket_id=projected_ticket_id AND manually_closed_at IS NULL AND (agent_state IS NULL OR agent_state='HANDOFF');
            ELSE
                UPDATE public.ticket_message SET body=s.body_text,body_version=s.body_version
                WHERE source_event_id=source_id AND body_version<s.body_version;
            END IF;
            IF EXISTS (SELECT FROM public.ticket WHERE ticket_id=projected_ticket_id
                       AND agent_state IS NOT NULL AND agent_state<>'HANDOFF') THEN
                DELETE FROM voc.ticket_projection_issue WHERE event_id=source_id;
                RETURN;
            END IF;
            INSERT INTO voc.model_text_history(company_id,event_id,preprocess_version,body_version,silver_schema_version,model_text)
            VALUES(destination.company_id,source_id,1,s.body_version,s.schema_version,s.body_text) ON CONFLICT DO NOTHING;
            -- The handoff already enqueued the root vector for its entire input set.
            -- A later staff-side followup inserts fresh history and needs its own refresh.
            IF FOUND OR EXISTS (SELECT FROM public.ticket WHERE ticket_id=projected_ticket_id AND agent_state IS NULL) THEN
                INSERT INTO voc.ticket_analysis_outbox(company_id,event_id,preprocess_version,body_version,analysis_kind)
                VALUES(destination.company_id,source_id,1,s.body_version,'embedding') ON CONFLICT DO NOTHING;
            END IF;
            DELETE FROM voc.ticket_projection_issue WHERE event_id=source_id;
            RETURN;
        END IF;
        IF issue IS NOT NULL THEN
            INSERT INTO voc.ticket_projection_issue(event_id,reason) VALUES (source_id,issue)
            ON CONFLICT (event_id) DO UPDATE SET reason=excluded.reason
            WHERE voc.ticket_projection_issue.reason IS DISTINCT FROM excluded.reason;
            RETURN;
        END IF;
        owner_id := destination.company_id;
        external_id := CASE WHEN s.source_channel_type='gmail' THEN lower(s.sender_ref) ELSE s.sender_ref END;
        INSERT INTO public.customer(company_id,source_type,external_customer_id,name,email)
        VALUES (owner_id,s.source_channel_type,external_id,s.sender_display_name,CASE WHEN s.source_channel_type='gmail' THEN s.sender_ref END)
        ON CONFLICT(company_id,source_type,external_customer_id) DO UPDATE SET name=coalesce(customer.name,excluded.name)
        RETURNING customer_id INTO projected_customer_id;
        INSERT INTO public.ticket(source_event_id,company_id,domain_id,channel_id,customer_id,
                                  ticket_number,title,created_at,updated_at,category_id,category_status,is_category_manual)
        VALUES (source_id,owner_id,destination.domain_id,destination.channel_id,projected_customer_id,
                voc.next_ticket_number(owner_id),
                voc.ticket_display_title(
                    CASE WHEN (team_form OR form_category IS NOT NULL) AND capture->>'form_root'=s.source_message_id
                         THEN capture->>'form_title' ELSE s.title END, s.body_text),
                s.received_at,s.received_at,form_category,
                CASE WHEN form_category IS NULL THEN 'pending' ELSE 'succeeded' END,form_category IS NOT NULL)
        RETURNING ticket_id INTO projected_ticket_id;
    END IF;
    DELETE FROM voc.ticket_projection_issue WHERE event_id=source_id;
    INSERT INTO public.ticket_message(ticket_id,source_event_id,body,body_version,sender_type,message_type,created_at)
    VALUES (projected_ticket_id,source_id,s.body_text,s.body_version,'customer','inquiry',coalesce(s.occurred_at,s.received_at))
    ON CONFLICT(source_event_id) DO UPDATE SET body=excluded.body,body_version=excluded.body_version
    WHERE ticket_message.body_version < excluded.body_version;
    IF team_form AND capture->>'form_root'=s.source_message_id THEN
        FOR pending_reply IN
            SELECT b.event_id FROM voc.ticket_projection_issue i JOIN voc.bronze_message b USING(event_id)
            WHERE i.reason='discord_form_root_pending'
              AND (b.source_company_id,b.source_channel_type,b.source_connection_id) =
                  (s.source_company_id,'discord',s.source_connection_id)
              AND (b.context_json->>'form_root',b.context_json->>'channel_id')=(s.source_message_id,s.source_channel_id)
            ORDER BY b.received_at,b.event_id
        LOOP
            PERFORM voc.project_ticket(pending_reply);
        END LOOP;
    END IF;
    IF EXISTS (SELECT FROM public.ticket WHERE ticket_id=projected_ticket_id
               AND agent_state IS NOT NULL AND agent_state<>'HANDOFF') THEN
        DELETE FROM voc.ticket_projection_issue WHERE event_id=source_id;
        RETURN;
    END IF;
    INSERT INTO voc.model_text_history(company_id,event_id,preprocess_version,body_version,silver_schema_version,model_text)
    VALUES(owner_id,source_id,1,s.body_version,s.schema_version,s.body_text) ON CONFLICT DO NOTHING;
    INSERT INTO voc.ticket_analysis_outbox(company_id,event_id,preprocess_version,body_version,analysis_kind)
    SELECT owner_id,source_id,1,s.body_version,kind
    FROM (VALUES ('sentiment'),('category'),('embedding')) AS analyses(kind)
    WHERE kind<>'category' OR NOT EXISTS (
        SELECT FROM public.ticket WHERE ticket_id=projected_ticket_id AND is_category_manual
          AND s.source_channel_type='discord' AND intake_room <> s.source_channel_id
    )
    ON CONFLICT DO NOTHING;
END $$;

-- A reply can be standardized before the sender commits the provider IDs.
CREATE OR REPLACE FUNCTION voc.retry_notion_gmail_pending() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE tenant text; incoming uuid;
BEGIN
    SELECT source_company_id INTO tenant FROM voc.bronze_message WHERE event_id=NEW.reply_source_event_id;
    PERFORM pg_advisory_xact_lock(hashtextextended('ticket-route:' || tenant, 0));
    FOR incoming IN
        SELECT i.event_id FROM voc.ticket_projection_issue i JOIN voc.silver_message s USING(event_id)
        WHERE i.reason='notion_gmail_pending' AND s.schema_version=4 AND s.source_channel_type='gmail'
          AND s.source_company_id=tenant AND s.source_connection_id=NEW.delivery_mailbox
          AND s.sender_ref=NEW.delivery_recipient
        ORDER BY s.received_at,i.event_id
    LOOP
        PERFORM voc.project_ticket(incoming);
    END LOOP;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER retry_notion_gmail_pending
    AFTER INSERT OR UPDATE OF delivery_status,provider_thread_id,provider_message_id ON public.ticket_message
    FOR EACH ROW WHEN (NEW.delivery_route='notion_gmail_send' AND NEW.delivery_status IN ('sent','failed'))
    EXECUTE FUNCTION voc.retry_notion_gmail_pending();
