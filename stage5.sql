-- ============================================================================
-- Stage 5 migration: Universal Document Mapping
--
-- Adds 3 tables that capture structure from ANY PDF (not just CFR regulations).
-- Coexists with Stage 4 regulations tables — high-confidence CFR PDFs get
-- mapped to BOTH `documents` AND `regulations`.
--
--   1. documents          — one row per any document (regulation/invoice/paper/etc.)
--   2. document_sections  — structured sections regardless of doc type
--   3. document_tables    — typed table copies
--
-- All tables in `uploader` schema with CASCADE delete on file_id.
-- Idempotent: safe to re-run.
-- ============================================================================

-- ───────────────────────────────────────────────────────────────────────────
-- 1. documents: one row per any document (universal — not just regulations)
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS uploader.documents (
    document_id      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    file_id          UUID NOT NULL REFERENCES uploader.files(file_id) ON DELETE CASCADE,

    -- Classification result
    doc_type         VARCHAR(32) NOT NULL,    -- 'regulation' | 'invoice' | 'contract'
                                              -- | 'scientific_paper' | 'article'
                                              -- | 'report' | 'unknown'
    doc_type_reasons JSONB,                   -- which rules fired during classification

    -- Universal fields (extracted via rules — see mapper docs)
    title            TEXT,
    document_date    DATE,
    main_entity      TEXT,                    -- agency / vendor / author / etc.
    language         VARCHAR(8) DEFAULT 'en',

    -- Stats
    total_pages      INTEGER,
    total_sections   INTEGER DEFAULT 0,
    total_tables     INTEGER DEFAULT 0,

    -- Quality scoring
    confidence       VARCHAR(16),             -- 'high' | 'medium' | 'low' | 'needs_review'
    notes            JSONB,                   -- list of rule-fire messages

    created_at       TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMP NOT NULL DEFAULT NOW(),

    -- One document per file (re-mapping deletes & reinserts)
    CONSTRAINT uq_documents_file UNIQUE (file_id)
);

CREATE INDEX IF NOT EXISTS ix_documents_file_id    ON uploader.documents(file_id);
CREATE INDEX IF NOT EXISTS ix_documents_doc_type   ON uploader.documents(doc_type);
CREATE INDEX IF NOT EXISTS ix_documents_date       ON uploader.documents(document_date);
CREATE INDEX IF NOT EXISTS ix_documents_main_ent   ON uploader.documents(main_entity);


-- ───────────────────────────────────────────────────────────────────────────
-- 2. document_sections: structured sections (any document)
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS uploader.document_sections (
    id              BIGSERIAL PRIMARY KEY,
    document_id     UUID NOT NULL REFERENCES uploader.documents(document_id) ON DELETE CASCADE,
    file_id         UUID NOT NULL REFERENCES uploader.files(file_id) ON DELETE CASCADE,

    section_id      VARCHAR(255) NOT NULL,    -- "(a)(1)", "Section 3.2", "Abstract", "page_5"
    text            TEXT NOT NULL,
    page            INTEGER,
    char_count      INTEGER,
    depth           INTEGER DEFAULT 1,        -- nesting depth
    section_type    VARCHAR(32),              -- 'numbered' | 'heading' | 'cfr_marker'
                                              -- | 'page_fallback'

    created_at      TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_doc_sections_document ON uploader.document_sections(document_id);
CREATE INDEX IF NOT EXISTS ix_doc_sections_file     ON uploader.document_sections(file_id);
CREATE INDEX IF NOT EXISTS ix_doc_sections_section  ON uploader.document_sections(section_id);

-- Full-text search index on section text (powerful for cross-document search)
CREATE INDEX IF NOT EXISTS ix_doc_sections_fts
    ON uploader.document_sections USING GIN (to_tsvector('english', text));


-- ───────────────────────────────────────────────────────────────────────────
-- 3. document_tables: typed tables from any document
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS uploader.document_tables (
    id              BIGSERIAL PRIMARY KEY,
    document_id     UUID NOT NULL REFERENCES uploader.documents(document_id) ON DELETE CASCADE,
    file_id         UUID NOT NULL REFERENCES uploader.files(file_id) ON DELETE CASCADE,

    table_index     INTEGER NOT NULL,
    headers         JSONB NOT NULL,
    rows            JSONB NOT NULL,
    page            INTEGER,
    row_count       INTEGER,
    table_label     TEXT,
    caption         TEXT,

    created_at      TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_doc_tables_document ON uploader.document_tables(document_id);
CREATE INDEX IF NOT EXISTS ix_doc_tables_file     ON uploader.document_tables(file_id);
CREATE INDEX IF NOT EXISTS ix_doc_tables_page     ON uploader.document_tables(page);


-- Bump alembic version (idempotent — won't duplicate)
INSERT INTO uploader.alembic_version (version_num)
VALUES ('b8d2c1f7a5e3')
ON CONFLICT DO NOTHING;

UPDATE uploader.alembic_version SET version_num = 'b8d2c1f7a5e3';
