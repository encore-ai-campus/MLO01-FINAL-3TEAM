-- PostgreSQL owns one dense vector per chunk. The external search index is disposable.
CREATE TABLE IF NOT EXISTS voc.embedding_item (
    item_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ticket_id uuid UNIQUE REFERENCES public.ticket ON DELETE CASCADE,
    section_id uuid UNIQUE REFERENCES knowledge.section ON DELETE CASCADE,
    generation bigint NOT NULL DEFAULT 1,
    encoded_generation bigint NOT NULL DEFAULT 0 CHECK (encoded_generation<=generation),
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','ready')),
    model_revision text,
    input_hash text,
    attempts integer NOT NULL DEFAULT 0,
    available_at timestamptz NOT NULL DEFAULT now(),
    lease_id uuid,
    last_error text,
    CHECK (num_nonnulls(ticket_id,section_id)=1),
    CHECK (state <> 'ready' OR (input_hash IS NOT NULL AND model_revision IS NOT NULL AND lease_id IS NULL))
);
CREATE INDEX IF NOT EXISTS embedding_item_pending ON voc.embedding_item(available_at,item_id) WHERE state='pending';

CREATE TABLE IF NOT EXISTS voc.embedding_chunk (
    chunk_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    item_id uuid NOT NULL REFERENCES voc.embedding_item ON DELETE CASCADE,
    model_name text NOT NULL,
    model_revision text NOT NULL,
    embedding vector(1024) NOT NULL,
    input_hash text NOT NULL,
    chunk_no integer NOT NULL CHECK (chunk_no>=0),
    start_line integer NOT NULL CHECK (start_line>0),
    end_line integer NOT NULL CHECK (end_line>=start_line),
    start_char integer NOT NULL CHECK (start_char>=0),
    end_char integer NOT NULL CHECK (end_char>=start_char),
    UNIQUE (item_id,model_name,model_revision,chunk_no)
);
-- Tombstones must survive deletion of the source. Chunk IDs are never reused.
CREATE TABLE IF NOT EXISTS voc.embedding_index_outbox (
    chunk_id uuid PRIMARY KEY,
    operation text NOT NULL CHECK (operation IN ('upsert','delete')),
    attempts integer NOT NULL DEFAULT 0,
    available_at timestamptz NOT NULL DEFAULT now(),
    last_error text
);
CREATE INDEX IF NOT EXISTS embedding_index_due ON voc.embedding_index_outbox(available_at,chunk_id);

CREATE OR REPLACE FUNCTION voc.queue_index_chunk() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='DELETE' THEN
        INSERT INTO voc.embedding_index_outbox(chunk_id,operation) VALUES (OLD.chunk_id,'delete')
        ON CONFLICT(chunk_id) DO UPDATE SET operation='delete',available_at=now(),attempts=0,last_error=NULL;
    ELSE
        INSERT INTO voc.embedding_index_outbox(chunk_id,operation) VALUES (NEW.chunk_id,'upsert');
    END IF;
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER queue_embedding_chunk AFTER INSERT OR DELETE ON voc.embedding_chunk
FOR EACH ROW EXECUTE FUNCTION voc.queue_index_chunk();

CREATE OR REPLACE FUNCTION voc.queue_ticket_embedding(id uuid) RETURNS void LANGUAGE sql AS $$
    INSERT INTO voc.embedding_item(ticket_id)
    SELECT ticket_id FROM public.ticket WHERE ticket_id=id
    ON CONFLICT(ticket_id) DO UPDATE SET state='pending',generation=embedding_item.generation+1,
        available_at=now(),lease_id=NULL,attempts=0,last_error=NULL
$$;

CREATE OR REPLACE FUNCTION voc.embedding_ticket_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM voc.queue_ticket_embedding(NEW.ticket_id);
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER embed_new_ticket AFTER INSERT ON public.ticket
FOR EACH ROW EXECUTE FUNCTION voc.embedding_ticket_changed();
CREATE OR REPLACE TRIGGER embed_ticket_title AFTER UPDATE OF title,company_id ON public.ticket
FOR EACH ROW WHEN ((NEW.title,NEW.company_id) IS DISTINCT FROM (OLD.title,OLD.company_id))
EXECUTE FUNCTION voc.embedding_ticket_changed();

-- Silver role corrections can hide or reveal an existing projection without editing its ticket.
CREATE OR REPLACE FUNCTION voc.embedding_silver_visibility_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM voc.queue_ticket_embedding(t.ticket_id) FROM public.ticket t WHERE t.source_event_id=NEW.event_id;
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER embed_silver_visibility AFTER UPDATE OF message_kind ON voc.silver_message
FOR EACH ROW WHEN (NEW.schema_version=4 AND NEW.message_kind IS DISTINCT FROM OLD.message_kind
                   AND ('customer_inquiry' IN (OLD.message_kind,NEW.message_kind)))
EXECUTE FUNCTION voc.embedding_silver_visibility_changed();

CREATE OR REPLACE FUNCTION voc.embedding_message_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' AND (OLD.sender_type,OLD.message_type)=('customer','inquiry') THEN
        PERFORM voc.queue_ticket_embedding(OLD.ticket_id);
    END IF;
    IF TG_OP <> 'DELETE' AND (NEW.sender_type,NEW.message_type)=('customer','inquiry') AND
       (TG_OP='INSERT' OR NEW.ticket_id<>OLD.ticket_id OR (OLD.sender_type,OLD.message_type)<>('customer','inquiry')) THEN
        PERFORM voc.queue_ticket_embedding(NEW.ticket_id);
    END IF;
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER embed_ticket_message AFTER INSERT OR DELETE OR UPDATE OF
    body,ticket_id,created_at,sender_type,message_type ON public.ticket_message
FOR EACH ROW EXECUTE FUNCTION voc.embedding_message_changed();

CREATE OR REPLACE FUNCTION voc.embedding_section_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO voc.embedding_item(section_id) VALUES (NEW.section_id)
    ON CONFLICT(section_id) DO UPDATE SET state='pending',generation=embedding_item.generation+1,
        available_at=now(),lease_id=NULL,attempts=0,last_error=NULL;
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER embed_policy_section AFTER INSERT OR UPDATE OF body_text,heading_path,version_id
ON knowledge.section FOR EACH ROW EXECUTE FUNCTION voc.embedding_section_changed();

-- Backfill adds only queue entries. No model call or vector generation occurs during migration.
INSERT INTO voc.embedding_item(ticket_id) SELECT ticket_id FROM public.visible_ticket ON CONFLICT(ticket_id) DO NOTHING;
INSERT INTO voc.embedding_item(section_id) SELECT section_id FROM knowledge.section ON CONFLICT(section_id) DO NOTHING;

-- Notifications are only wakeups. Rows, leases and retries remain durable in PostgreSQL.
CREATE OR REPLACE FUNCTION voc.wake_embedding_worker() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('voc_embedding_work', '');
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER wake_embedding_item AFTER INSERT OR UPDATE OF generation, state
ON voc.embedding_item FOR EACH ROW WHEN (NEW.state='pending') EXECUTE FUNCTION voc.wake_embedding_worker();
CREATE OR REPLACE TRIGGER wake_embedding_index AFTER INSERT ON voc.embedding_index_outbox
FOR EACH STATEMENT EXECUTE FUNCTION voc.wake_embedding_worker();
