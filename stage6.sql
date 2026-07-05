-- ============================================================================
-- Stage 6 (WIDE) — form_submissions destination table
-- ============================================================================
-- One row per uploaded FORM. Each field label becomes its own snake_case
-- column (added automatically as new form types arrive — Option 1). The value
-- goes in that column; columns a given form doesn't have stay NULL/blank.
--
--   * raw_json          — lossless {label: value} backstop (safety net)
--   * form_field_labels — remembers the original human label for each column
--                         so the snake_cased headers stay readable
--
-- This REPLACES the JSON-style form_submissions from the earlier step.
-- ============================================================================

DROP TABLE IF EXISTS uploader.form_submissions CASCADE;

CREATE TABLE uploader.form_submissions (
    id               BIGSERIAL PRIMARY KEY,
    file_id          UUID        NOT NULL,
    document_id      UUID,
    doc_type         TEXT,
    form_title       TEXT,
    source_filename  TEXT,
    field_count      INTEGER     NOT NULL DEFAULT 0,
    raw_json         JSONB       NOT NULL DEFAULT '{}'::jsonb,  -- lossless backstop
    created_at       TIMESTAMP   NOT NULL DEFAULT now(),
    updated_at       TIMESTAMP   NOT NULL DEFAULT now()
    -- NOTE: field columns (full_name, case_number, ...) are added at runtime
    --       by the mapper via ALTER TABLE ADD COLUMN.
);

-- one row per uploaded file
CREATE UNIQUE INDEX IF NOT EXISTS uq_form_submissions_file
    ON uploader.form_submissions (file_id);
CREATE INDEX IF NOT EXISTS ix_form_submissions_doc_type
    ON uploader.form_submissions (doc_type);

-- column_name -> original human label (keeps the snake_cased headers readable)
CREATE TABLE IF NOT EXISTS uploader.form_field_labels (
    column_name  TEXT PRIMARY KEY,
    label        TEXT NOT NULL,
    first_seen   TIMESTAMP NOT NULL DEFAULT now()
);