-- Gmail/Discord intake decisions are kept on the original numbered ticket.
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS inquiry_state text
    CHECK (inquiry_state IN ('classifying','review','standalone','linked'));
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS inquiry_target_id uuid REFERENCES public.ticket;
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS previous_ticket_id uuid REFERENCES public.ticket;
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS inquiry_decided_by uuid REFERENCES public.staff_user;
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS inquiry_decided_at timestamptz;
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS inquiry_late boolean NOT NULL DEFAULT false;
ALTER TABLE public.ticket_message ADD COLUMN IF NOT EXISTS reply_source_event_id uuid REFERENCES voc.bronze_message;
ALTER TABLE public.ticket_message ADD COLUMN IF NOT EXISTS linked_ticket_id uuid REFERENCES public.ticket;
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

CREATE INDEX IF NOT EXISTS ticket_link_reference ON public.ticket_message(linked_ticket_id)
    WHERE linked_ticket_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ticket_inquiry_pending ON public.ticket(company_id, created_at, ticket_id)
    WHERE inquiry_state='classifying';

CREATE OR REPLACE VIEW public.visible_ticket AS
SELECT t.* FROM public.ticket t LEFT JOIN voc.silver_message s
    ON s.event_id=t.source_event_id AND s.schema_version=4
WHERE s.message_kind='customer_inquiry' OR t.csv_import_kind IS NOT NULL;

-- Recover pending recontacts from moved inquiries and successful manual merges.
WITH link_events AS (
    SELECT m.ticket_id, source.inquiry_decided_at AS linked_at
    FROM public.ticket_message m
    JOIN public.ticket source ON source.source_event_id=m.source_event_id
        AND source.inquiry_state='linked' AND source.inquiry_target_id=m.ticket_id
    WHERE m.sender_type='customer' AND m.message_type='inquiry'
    UNION ALL
    SELECT memo.ticket_id, source.inquiry_decided_at
    FROM public.ticket_message memo
    JOIN public.ticket source ON source.ticket_id=memo.linked_ticket_id
        AND source.inquiry_state='linked' AND source.inquiry_target_id=memo.ticket_id
    WHERE memo.message_type='memo' AND EXISTS (
        SELECT FROM public.ticket_message reply WHERE reply.ticket_id=memo.ticket_id
          AND reply.message_type='reply' AND reply.delivery_status='sent'
          AND reply.linked_ticket_id IS NULL AND reply.sent_at < source.inquiry_decided_at
    )
), pending AS (
    SELECT e.ticket_id, max(e.linked_at) AS linked_at
    FROM link_events e JOIN public.ticket target ON target.ticket_id=e.ticket_id
    WHERE target.status='미처리' AND target.recontact_pending_at IS NULL
      AND target.inquiry_state IS DISTINCT FROM 'linked' AND e.linked_at IS NOT NULL
      AND NOT EXISTS (
          SELECT FROM public.ticket_message reply WHERE reply.ticket_id=target.ticket_id
            AND reply.message_type='reply' AND reply.delivery_status='sent'
            AND reply.linked_ticket_id IS NULL AND reply.sent_at >= e.linked_at
      )
    GROUP BY e.ticket_id
)
UPDATE public.ticket t SET recontact_pending_at=p.linked_at
FROM pending p WHERE t.ticket_id=p.ticket_id AND t.status='미처리' AND t.recontact_pending_at IS NULL;

CREATE OR REPLACE FUNCTION voc.mark_inquiry_intake() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- Each team form submission explicitly opens a separate inquiry, even for a returning sender.
    IF EXISTS (
        SELECT FROM voc.bronze_message b WHERE b.event_id=NEW.source_event_id AND b.source_channel_type='discord'
          AND voc.is_team_discord_room(b.source_connection_id,voc.source_intake_room(b.context_json->>'channel_id',b.context_json))
          AND b.context_json->>'form_root'=b.source_message_id
    ) THEN
        NEW.inquiry_state := 'standalone';
        RETURN NEW;
    END IF;
    IF NEW.inquiry_state IS NULL AND NEW.csv_import_kind IS NULL AND EXISTS (
        SELECT FROM voc.silver_message s WHERE s.event_id=NEW.source_event_id AND s.schema_version=4
          AND s.source_channel_type IN ('gmail','discord') AND s.message_kind='customer_inquiry'
    ) AND EXISTS (
        SELECT FROM public.visible_ticket peer WHERE peer.company_id=NEW.company_id
          AND (peer.agent_state IS NULL OR peer.agent_state='HANDOFF')
          AND peer.customer_id=NEW.customer_id AND peer.channel_id=NEW.channel_id
          AND peer.inquiry_state IS DISTINCT FROM 'linked'
    ) THEN
        NEW.inquiry_state := 'classifying';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION voc.ticket_close_due(target uuid) RETURNS timestamptz LANGUAGE sql STABLE AS $$
    SELECT max(sent_at) + interval '72 hours'
    FROM public.ticket_message
    WHERE ticket_id=target AND message_type='reply' AND delivery_status='sent'
$$;

CREATE OR REPLACE FUNCTION voc.inquiry_candidates(intake uuid)
RETURNS TABLE(ticket_id uuid, same_thread boolean, same_category boolean, received_at timestamptz, due_at timestamptz)
LANGUAGE sql STABLE AS $$
    SELECT peer.ticket_id, threads.same_thread,
           coalesce(peer.category_id=current_ticket.category_id,false) AS same_category,
           coalesce(incoming.occurred_at,incoming.received_at),
           CASE WHEN peer.inquiry_state='linked' THEN peer.inquiry_decided_at
                WHEN peer.manually_closed_at IS NOT NULL THEN peer.manually_closed_at
                WHEN peer.status='답변완료' THEN voc.ticket_close_due(peer.ticket_id) END
    FROM public.visible_ticket current_ticket
    JOIN voc.silver_message incoming ON incoming.event_id=current_ticket.source_event_id AND incoming.schema_version=4
    JOIN public.visible_ticket peer ON peer.company_id=current_ticket.company_id
        AND peer.channel_id=current_ticket.channel_id AND peer.customer_id=current_ticket.customer_id
        AND peer.ticket_id<>current_ticket.ticket_id
        AND (peer.agent_state IS NULL OR peer.agent_state='HANDOFF')
        AND (coalesce(peer.inquiry_state,'standalone')='standalone' OR (
            peer.inquiry_state='linked' AND EXISTS (
                SELECT FROM public.ticket_message notice WHERE notice.ticket_id=peer.ticket_id
                  AND notice.linked_ticket_id=peer.inquiry_target_id AND notice.delivery_status='sent'
            )
        ))
    JOIN voc.silver_message original ON original.event_id=peer.source_event_id AND original.schema_version=4
        AND (original.source_company_id,original.source_channel_type,original.source_connection_id,coalesce(original.source_channel_id,'')) =
            (incoming.source_company_id,incoming.source_channel_type,incoming.source_connection_id,coalesce(incoming.source_channel_id,''))
    CROSS JOIN LATERAL (
        SELECT EXISTS (
            SELECT FROM public.ticket_message m JOIN voc.silver_message s ON s.event_id=m.source_event_id AND s.schema_version=4
            WHERE m.ticket_id=peer.ticket_id AND m.sender_type='customer' AND m.message_type='inquiry'
              AND s.message_kind='customer_inquiry'
              AND (s.source_conversation_id=incoming.source_conversation_id
                   OR (incoming.source_channel_type='discord' AND s.source_message_id=incoming.reply_to_message_id))
              AND (s.source_company_id,s.source_channel_type,s.source_connection_id,coalesce(s.source_channel_id,'')) =
                  (incoming.source_company_id,incoming.source_channel_type,incoming.source_connection_id,coalesce(incoming.source_channel_id,''))
        ) AS same_thread
    ) threads
    WHERE current_ticket.ticket_id=intake
      AND (threads.same_thread OR peer.category_id=current_ticket.category_id)
      AND (peer.created_at,peer.ticket_number)<(current_ticket.created_at,current_ticket.ticket_number)
$$;

-- Both intake resolution and user decisions take the company lock before ticket locks.
CREATE OR REPLACE FUNCTION voc.link_inquiry(intake uuid, target uuid, decided_by uuid)
RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE source record;
BEGIN
    SELECT company_id,source_event_id,inquiry_state,inquiry_target_id,manually_closed_at,inquiry_late
    INTO source FROM public.ticket WHERE ticket_id=intake FOR UPDATE;
    IF source.inquiry_state='linked' AND source.inquiry_target_id=target THEN RETURN true; END IF;
    IF source.manually_closed_at IS NOT NULL OR source.inquiry_state IS NULL
       OR source.inquiry_state NOT IN ('review','classifying') OR source.inquiry_late THEN RETURN false; END IF;
    PERFORM 1 FROM public.ticket WHERE ticket_id=target AND company_id=source.company_id FOR UPDATE;
    IF NOT FOUND OR EXISTS (
        SELECT FROM public.ticket_message m WHERE m.linked_ticket_id IS NOT NULL
          AND m.delivery_status IN ('sending','unknown')
          AND (m.ticket_id IN (intake,target) OR m.linked_ticket_id IN (intake,target))
    ) OR NOT EXISTS (
        SELECT FROM voc.inquiry_candidates(intake) c WHERE c.ticket_id=target
          AND (c.due_at IS NULL OR (c.due_at>clock_timestamp() AND c.received_at<c.due_at))
    ) THEN RETURN false; END IF;
    UPDATE public.ticket_message SET ticket_id=target
    WHERE ticket_id=intake AND source_event_id=source.source_event_id AND sender_type='customer';
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE public.ticket SET status='미처리',recontact_pending_at=clock_timestamp(),
        updated_at=clock_timestamp() WHERE ticket_id=target;
    UPDATE public.ticket SET inquiry_state='linked',inquiry_target_id=target,
        inquiry_decided_by=decided_by,inquiry_decided_at=clock_timestamp(),updated_at=clock_timestamp()
    WHERE ticket_id=intake;
    PERFORM voc.refresh_ticket_sentiment(intake);
    PERFORM voc.refresh_ticket_sentiment(target);
    RETURN true;
END $$;

CREATE OR REPLACE FUNCTION voc.resolve_inquiry(owner_id uuid, chosen uuid DEFAULT NULL)
RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE intake_id uuid;
        open_count integer;
        automatic_target uuid;
        previous_target uuid;
        was_late boolean;
BEGIN
    IF NOT EXISTS (
        SELECT FROM public.visible_ticket WHERE company_id=owner_id AND inquiry_state='classifying'
          AND manually_closed_at IS NULL
          AND category_status IN ('succeeded','failed')
          AND (chosen IS NULL OR ticket_id=chosen)
    ) THEN RETURN false; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('ticket-recontact:' || owner_id::text,0));
    SELECT t.ticket_id INTO intake_id FROM public.ticket t
    WHERE t.company_id=owner_id AND t.inquiry_state='classifying'
      AND t.manually_closed_at IS NULL
      AND t.category_status IN ('succeeded','failed')
      AND (chosen IS NULL OR t.ticket_id=chosen)
      AND NOT EXISTS (
          SELECT FROM public.ticket_message m WHERE m.linked_ticket_id IS NOT NULL
            AND m.delivery_status IN ('sending','unknown')
            AND (m.ticket_id=t.ticket_id OR m.linked_ticket_id=t.ticket_id)
      )
      AND EXISTS (SELECT FROM public.visible_ticket v WHERE v.ticket_id=t.ticket_id)
    ORDER BY t.created_at,t.ticket_number LIMIT 1 FOR UPDATE OF t SKIP LOCKED;
    IF NOT FOUND THEN RETURN false; END IF;

    SELECT count(*), max(c.ticket_id::text) FILTER (WHERE c.same_thread AND c.same_category)::uuid
    INTO open_count, automatic_target
    FROM voc.inquiry_candidates(intake_id) c
    WHERE c.due_at IS NULL OR (c.due_at>clock_timestamp() AND c.received_at<c.due_at);

    SELECT c.ticket_id, c.received_at<c.due_at INTO previous_target, was_late
    FROM voc.inquiry_candidates(intake_id) c JOIN public.ticket t USING(ticket_id)
    WHERE c.same_thread AND c.due_at<=clock_timestamp()
    ORDER BY t.created_at DESC,t.ticket_number DESC LIMIT 1;

    IF coalesce(was_late,false) THEN
        UPDATE public.ticket SET inquiry_state='review',inquiry_late=true,previous_ticket_id=previous_target
        WHERE ticket_id=intake_id;
    ELSIF previous_target IS NOT NULL
       AND NOT EXISTS (
           SELECT FROM voc.inquiry_candidates(intake_id) c WHERE c.same_thread
             AND (c.due_at IS NULL OR c.due_at>clock_timestamp())
       ) THEN
        UPDATE public.ticket SET inquiry_state='standalone',previous_ticket_id=previous_target,
            inquiry_decided_at=clock_timestamp() WHERE ticket_id=intake_id;
    ELSIF open_count=1 AND automatic_target IS NOT NULL THEN
        IF NOT voc.link_inquiry(intake_id,automatic_target,NULL) THEN
            UPDATE public.ticket SET inquiry_state='review' WHERE ticket_id=intake_id;
        END IF;
    ELSE
        UPDATE public.ticket SET inquiry_state=CASE WHEN open_count>0 THEN 'review' ELSE 'standalone' END,
            inquiry_decided_at=CASE WHEN open_count=0 THEN clock_timestamp() END
        WHERE ticket_id=intake_id;
    END IF;
    RETURN true;
END $$;
