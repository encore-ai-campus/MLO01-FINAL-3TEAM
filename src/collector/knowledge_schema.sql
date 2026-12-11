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
    category text NOT NULL CHECK (btrim(category) <> ''),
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
INSERT INTO knowledge.category(company_id, name)
SELECT DISTINCT company_id, category FROM knowledge.document
ON CONFLICT DO NOTHING;
