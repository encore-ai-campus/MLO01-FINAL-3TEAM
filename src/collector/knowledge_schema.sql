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
    UNIQUE (company_id, document_id)
);

-- Publication and effective dates control shared visibility. Existing documents stay internal.
-- Same-named categories and documents may be managed independently in each library.
DO $$
DECLARE
    previous_key name;
BEGIN
    ALTER TABLE knowledge.document ADD COLUMN IF NOT EXISTS document_kind text
        NOT NULL DEFAULT 'internal' CHECK (document_kind IN ('internal','customer'));
    -- Identify the legacy key by its columns, including installations that renamed it.
    FOR previous_key IN
        SELECT conname FROM pg_constraint c
        WHERE c.conrelid = 'knowledge.document'::regclass AND c.contype = 'u'
          AND ARRAY(SELECT a.attname::text FROM pg_attribute a
                    WHERE a.attrelid=c.conrelid AND a.attnum=ANY(c.conkey)
                    ORDER BY a.attname) = ARRAY['category','company_id','title']
    LOOP
        EXECUTE format('ALTER TABLE knowledge.document DROP CONSTRAINT %I', previous_key);
    END LOOP;
    IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='knowledge.document'::regclass
                   AND conname='document_company_kind_category_title_key') THEN
        ALTER TABLE knowledge.document ADD CONSTRAINT document_company_kind_category_title_key
            UNIQUE (company_id, document_kind, category, title);
    END IF;
END $$;

-- Only successfully parsed uploads enter the draft/published life cycle.
CREATE TABLE IF NOT EXISTS knowledge.document_version (
    version_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL,
    document_id uuid NOT NULL,
    version_no integer NOT NULL CHECK (version_no > 0),
    effective_from date NOT NULL,
    effective_to date CHECK (effective_to >= effective_from),
    original_name text NOT NULL,
    original_file bytea NOT NULL,
    file_sha256 text NOT NULL CHECK (length(file_sha256) = 64),
    uploaded_by uuid NOT NULL,
    uploaded_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz,
    FOREIGN KEY (company_id, document_id) REFERENCES knowledge.document(company_id, document_id),
    FOREIGN KEY (company_id, uploaded_by) REFERENCES public.staff_user(company_id, staff_user_id),
    UNIQUE (document_id, version_no)
);
-- A file can be any supported document. Rename in place to retain bytes and grants.
-- Coordinate this change with the web and PDF worker release.
DO $original_file$
DECLARE
    legacy boolean;
    current_file boolean;
BEGIN
    SELECT bool_or(attname = 'original_docx'), bool_or(attname = 'original_file')
      INTO legacy, current_file
      FROM pg_attribute
     WHERE attrelid = 'knowledge.document_version'::regclass
       AND attnum > 0 AND NOT attisdropped;
    IF legacy AND NOT current_file THEN
        ALTER TABLE knowledge.document_version RENAME COLUMN original_docx TO original_file;
    ELSIF legacy OR NOT current_file THEN
        RAISE EXCEPTION 'Expected exactly one original file column in knowledge.document_version';
    END IF;
END $original_file$;

-- Older releases used an inline CHECK or document_version_supported_format.
-- Replace either atomically under the table lock acquired by ALTER TABLE.
DO $$
BEGIN
    ALTER TABLE knowledge.document_version ADD COLUMN IF NOT EXISTS source_format text NOT NULL DEFAULT 'docx';
    IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid = 'knowledge.document_version'::regclass
                   AND conname = 'document_version_format_pdf_check'
                   AND strpos(pg_get_constraintdef(oid), 'webp') > 0) THEN
        ALTER TABLE knowledge.document_version
            DROP CONSTRAINT IF EXISTS document_version_source_format_check,
            DROP CONSTRAINT IF EXISTS document_version_supported_format,
            DROP CONSTRAINT IF EXISTS document_version_format_pdf_check,
            ADD CONSTRAINT document_version_format_pdf_check
                CHECK (source_format IN ('docx', 'hwpx', 'xlsx', 'xlsm', 'pptx', 'pdf', 'png', 'jpg', 'jpeg', 'webp'));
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
ALTER TABLE knowledge.pdf_import_job ADD COLUMN IF NOT EXISTS document_kind text
    NOT NULL DEFAULT 'internal' CHECK (document_kind IN ('internal','customer'));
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
-- Existing deployments add this through V0002. NULL marks an unsplit legacy name.
ALTER TABLE knowledge.category ADD COLUMN IF NOT EXISTS customer_active boolean;
-- NULL keeps same-titled documents from different deleted folders independent.
ALTER TABLE knowledge.document ALTER COLUMN category DROP NOT NULL;
INSERT INTO knowledge.category(company_id, name, active, customer_active)
SELECT company_id, category, bool_or(document_kind='internal'), bool_or(document_kind='customer')
FROM knowledge.document WHERE category IS NOT NULL GROUP BY company_id, category
ON CONFLICT DO NOTHING;

-- Earlier releases only deactivated the category. Detach those documents once.
UPDATE knowledge.document d SET category = NULL
FROM knowledge.category c
WHERE d.company_id = c.company_id AND d.category = c.name
  AND NOT CASE WHEN d.document_kind='customer' THEN COALESCE(c.customer_active, c.active) ELSE c.active END;
