-- ============================================================================
-- Stage 4 migration: regulatory mapping tables
--
-- Creates 3 typed tables that turn raw_import_data into queryable data:
--   1. regulations          — one row per regulation document
--   2. regulation_paragraphs — one row per identified paragraph/subsection
--   3. regulation_tables     — one row per extracted table
--
-- All tables live in the `uploader` schema (search_path is set by app).
-- All have CASCADE delete on file_id so DELETE /files/{id} cleans up everything.
--
-- Idempotent: safe to re-run (uses CREATE TABLE IF NOT EXISTS).
-- ============================================================================

-- ───────────────────────────────────────────────────────────────────────────
-- 1. regulations: one row per regulation document
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS uploader.regulations (
    regulation_id   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    file_id         UUID NOT NULL REFERENCES uploader.files(file_id) ON DELETE CASCADE,

    -- Identifiers extracted from the document
    cfr_title       VARCHAR(16),       -- e.g. "29"
    cfr_part        VARCHAR(16),       -- e.g. "1910"
    section_number  VARCHAR(64),       -- e.g. "1910.1000"
    section_title   TEXT,              -- e.g. "Air contaminants"

    -- Provenance / context
    agency          VARCHAR(255),      -- e.g. "OSHA" or "FDA"
    chapter         TEXT,              -- e.g. "Chapter XVII"
    subtitle        TEXT,              -- e.g. "Subtitle B—Regulations Relating to Labor"
    effective_date  DATE,              -- best-effort detection from text
    source_url      TEXT,              -- copied from files.source_url

    -- Stats
    total_pages     INTEGER,
    total_paragraphs INTEGER DEFAULT 0,
    total_tables     INTEGER DEFAULT 0,

    -- Mapping quality
    mapping_confidence VARCHAR(16),    -- "high" | "medium" | "low" | "needs_review"
    mapping_notes      TEXT,           -- human-readable explanation

    created_at      TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMP NOT NULL DEFAULT NOW(),

    -- One regulation per file (re-mapping deletes & reinserts)
    CONSTRAINT uq_regulations_file UNIQUE (file_id)
);

CREATE INDEX IF NOT EXISTS ix_regulations_file_id ON uploader.regulations(file_id);
CREATE INDEX IF NOT EXISTS ix_regulations_section ON uploader.regulations(section_number);
CREATE INDEX IF NOT EXISTS ix_regulations_agency  ON uploader.regulations(agency);


-- ───────────────────────────────────────────────────────────────────────────
-- 2. regulation_paragraphs: one row per paragraph identifier found in text
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS uploader.regulation_paragraphs (
    id              BIGSERIAL PRIMARY KEY,
    regulation_id   UUID NOT NULL REFERENCES uploader.regulations(regulation_id) ON DELETE CASCADE,
    file_id         UUID NOT NULL REFERENCES uploader.files(file_id) ON DELETE CASCADE,

    paragraph_id    VARCHAR(128) NOT NULL,  -- e.g. "1910.1000(a)(1)(i)"
    text            TEXT NOT NULL,
    page            INTEGER,
    char_count      INTEGER,
    depth           INTEGER,                -- hierarchy depth: (a)=1, (a)(1)=2, (a)(1)(i)=3

    created_at      TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_paragraphs_regulation ON uploader.regulation_paragraphs(regulation_id);
CREATE INDEX IF NOT EXISTS ix_paragraphs_file       ON uploader.regulation_paragraphs(file_id);
CREATE INDEX IF NOT EXISTS ix_paragraphs_paragraph  ON uploader.regulation_paragraphs(paragraph_id);


-- ───────────────────────────────────────────────────────────────────────────
-- 3. regulation_tables: one row per table extracted from the PDF
-- ───────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS uploader.regulation_tables (
    id              BIGSERIAL PRIMARY KEY,
    regulation_id   UUID NOT NULL REFERENCES uploader.regulations(regulation_id) ON DELETE CASCADE,
    file_id         UUID NOT NULL REFERENCES uploader.files(file_id) ON DELETE CASCADE,

    table_index     INTEGER NOT NULL,       -- 0-based order within the document
    headers         JSONB NOT NULL,         -- ["CAS No.", "Substance", "TWA", ...]
    rows            JSONB NOT NULL,         -- array of arrays of cell values
    page            INTEGER,
    row_count       INTEGER,
    table_label     TEXT,                   -- e.g. "Table Z-1" if detected
    caption         TEXT,                   -- optional caption text

    created_at      TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_reg_tables_regulation ON uploader.regulation_tables(regulation_id);
CREATE INDEX IF NOT EXISTS ix_reg_tables_file       ON uploader.regulation_tables(file_id);
CREATE INDEX IF NOT EXISTS ix_reg_tables_page       ON uploader.regulation_tables(page);


-- Mark this migration as applied so Alembic stays in sync.
-- (Migration revision IDs follow the pattern from earlier stages.)
INSERT INTO uploader.alembic_version (version_num)
VALUES ('a7b3c2d1e4f5')
ON CONFLICT DO NOTHING;

UPDATE uploader.alembic_version SET version_num = 'a7b3c2d1e4f5';
