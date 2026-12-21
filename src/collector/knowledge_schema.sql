CREATE SCHEMA IF NOT EXISTS knowledge;

CREATE TABLE IF NOT EXISTS knowledge.answer_trace (
    run_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL REFERENCES public.company(company_id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    version_ids uuid[] NOT NULL,
    payload jsonb NOT NULL
);

CREATE INDEX IF NOT EXISTS knowledge_answer_trace_company
    ON knowledge.answer_trace(company_id, created_at DESC, run_id DESC);

CREATE TABLE IF NOT EXISTS knowledge.document (
    document_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL REFERENCES public.company(company_id),
    title text NOT NULL CHECK (btrim(title) <> ''),
    category text CHECK (btrim(category) <> ''),
    UNIQUE (company_id, category, title),
    UNIQUE (company_id, document_id)
);

-- Only successfully parsed uploads enter the draft/published life cycle.
CREATE TABLE IF NOT EXISTS knowledge.document_version (
    version_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL,
    document_id uuid NOT NULL,
    version_no integer NOT NULL CHECK (version_no > 0),
    effective_from date NOT NULL,
    effective_to date CHECK (effective_to >= effective_from),
    original_name text NOT NULL,
    original_docx bytea NOT NULL,
    file_sha256 text NOT NULL CHECK (length(file_sha256) = 64),
    uploaded_by uuid NOT NULL,
    uploaded_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz,
    FOREIGN KEY (company_id, document_id) REFERENCES knowledge.document(company_id, document_id),
    FOREIGN KEY (company_id, uploaded_by) REFERENCES public.staff_user(company_id, staff_user_id),
    UNIQUE (document_id, version_no)
);
-- Older releases used an inline CHECK or document_version_supported_format.
-- Replace either atomically under the table lock acquired by ALTER TABLE.
DO $$
BEGIN
    ALTER TABLE knowledge.document_version ADD COLUMN IF NOT EXISTS source_format text NOT NULL DEFAULT 'docx';
    IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid = 'knowledge.document_version'::regclass
                   AND conname = 'document_version_format_pdf_check') THEN
        ALTER TABLE knowledge.document_version
            DROP CONSTRAINT IF EXISTS document_version_source_format_check,
            DROP CONSTRAINT IF EXISTS document_version_supported_format,
            ADD CONSTRAINT document_version_format_pdf_check
                CHECK (source_format IN ('docx', 'hwpx', 'xlsx', 'xlsm', 'pptx', 'pdf'));
    END IF;
END $$;
-- Explicit revisions may intentionally reuse the original on the same effective date.
ALTER TABLE knowledge.document_version DROP CONSTRAINT IF EXISTS document_version_document_id_file_sha256_effective_from_key;
CREATE INDEX IF NOT EXISTS knowledge_published_dates ON knowledge.document_version
    (company_id, effective_from, effective_to) WHERE published_at IS NOT NULL;

-- Keep uploads out of the document library until parsing and draft creation succeed.
CREATE TABLE IF NOT EXISTS knowledge.pdf_import_job (
    job_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL,
    staff_user_id uuid NOT NULL,
    document_id uuid,
    expected integer,
    title text NOT NULL,
    category text NOT NULL,
    effective_from date NOT NULL,
    original_name text NOT NULL,
    content bytea,
    state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'processing', 'completed', 'failed')),
    processed_pages integer NOT NULL DEFAULT 0,
    total_pages integer NOT NULL DEFAULT 0,
    attempt integer NOT NULL DEFAULT 0 CHECK (attempt BETWEEN 0 AND 2),
    version_id uuid REFERENCES knowledge.document_version(version_id) ON DELETE CASCADE,
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (company_id, staff_user_id) REFERENCES public.staff_user(company_id, staff_user_id) ON DELETE CASCADE,
    FOREIGN KEY (company_id, document_id) REFERENCES knowledge.document(company_id, document_id) ON DELETE CASCADE,
    CHECK ((document_id IS NULL AND expected IS NULL) OR (document_id IS NOT NULL AND expected IS NOT NULL AND expected >= 2)),
    CHECK (processed_pages BETWEEN 0 AND total_pages),
    CHECK ((state IN ('queued', 'processing')) = (content IS NOT NULL)),
    CHECK ((state = 'completed') = (version_id IS NOT NULL)),
    CHECK ((state = 'failed') = (error IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS knowledge_pdf_import_queue ON knowledge.pdf_import_job (created_at)
    WHERE state IN ('queued', 'processing');
CREATE INDEX IF NOT EXISTS knowledge_pdf_import_owner ON knowledge.pdf_import_job (company_id, staff_user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS knowledge.section (
    section_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    version_id uuid NOT NULL REFERENCES knowledge.document_version(version_id) ON DELETE CASCADE,
    section_order integer NOT NULL CHECK (section_order > 0),
    heading_path text NOT NULL,
    body_text text NOT NULL CHECK (btrim(body_text) <> ''),
    source_locator text NOT NULL,
    source_positions text[] NOT NULL CHECK (cardinality(source_positions) = cardinality(string_to_array(body_text, E'\n'))),
    UNIQUE (version_id, section_order)
);

CREATE TABLE IF NOT EXISTS knowledge.category (
    company_id uuid NOT NULL REFERENCES public.company(company_id),
    name text NOT NULL CHECK (btrim(name) <> ''),
    active boolean NOT NULL DEFAULT true,
    PRIMARY KEY (company_id, name)
);
-- NULL keeps same-titled documents from different deleted folders independent.
ALTER TABLE knowledge.document ALTER COLUMN category DROP NOT NULL;
INSERT INTO knowledge.category(company_id, name)
SELECT DISTINCT company_id, category FROM knowledge.document WHERE category IS NOT NULL
ON CONFLICT DO NOTHING;

-- Earlier releases only deactivated the category. Detach those documents once.
UPDATE knowledge.document d SET category = NULL
FROM knowledge.category c
WHERE d.company_id = c.company_id AND d.category = c.name AND NOT c.active;

ALTER TABLE knowledge.pdf_import_job ADD COLUMN IF NOT EXISTS is_customer_visible boolean NOT NULL DEFAULT false;
-- Publication and customer visibility are independent. New revisions start private.
ALTER TABLE knowledge.document_version
  ADD COLUMN IF NOT EXISTS is_customer_visible boolean NOT NULL DEFAULT false;

-- Retain the audit trail even after the policy is deleted. Never copy document content.
CREATE TABLE IF NOT EXISTS knowledge.document_visibility_history (
    change_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id uuid NOT NULL,
    version_id uuid NOT NULL,
    changed_by uuid NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    was_visible boolean NOT NULL,
    is_visible boolean NOT NULL,
    CHECK (was_visible <> is_visible)
);
CREATE INDEX IF NOT EXISTS document_visibility_changes
    ON knowledge.document_visibility_history(company_id,version_id,change_id);

-- The caller authorizes the policy manager. Bind the actor and version to the same tenant.
CREATE OR REPLACE FUNCTION knowledge.set_customer_visibility(
    tenant uuid, target uuid, actor uuid, visible boolean
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE
    previous boolean;
BEGIN
    IF visible IS NULL OR NOT EXISTS (
        SELECT FROM public.staff_user WHERE company_id=tenant AND staff_user_id=actor
    ) THEN
        RAISE EXCEPTION 'Invalid visibility change' USING ERRCODE='42501';
    END IF;
    SELECT is_customer_visible INTO STRICT previous FROM knowledge.document_version
    WHERE company_id=tenant AND version_id=target FOR UPDATE;
    IF previous=visible THEN RETURN false; END IF;
    UPDATE knowledge.document_version SET is_customer_visible=visible
    WHERE company_id=tenant AND version_id=target;
    INSERT INTO knowledge.document_visibility_history
        (company_id,version_id,changed_by,was_visible,is_visible)
        VALUES (tenant,target,actor,previous,visible);
    RETURN true;
END $$;

-- No file data or internal URLs. The caller supplies the same business date as staff RAG.
CREATE OR REPLACE FUNCTION knowledge.customer_policy_ids(tenant uuid, as_of date)
RETURNS SETOF uuid LANGUAGE sql STABLE SECURITY INVOKER AS $$
    SELECT version_id FROM knowledge.document_version
    WHERE company_id=tenant AND is_customer_visible AND published_at IS NOT NULL
      AND effective_from<=as_of AND (effective_to IS NULL OR effective_to>as_of)
$$;
