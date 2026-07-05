CREATE TABLE uploader.raw_import_data (
    id BIGSERIAL PRIMARY KEY,
    file_id UUID NOT NULL REFERENCES uploader.files(file_id) ON DELETE CASCADE,
    content_type VARCHAR(32) NOT NULL,
    row_index INTEGER NOT NULL,
    payload JSONB NOT NULL,
    extracted_at TIMESTAMP NOT NULL
);
CREATE INDEX ix_raw_import_file ON uploader.raw_import_data(file_id);
CREATE INDEX ix_raw_import_content_type ON uploader.raw_import_data(content_type);

CREATE TABLE uploader.processing_logs (
    id BIGSERIAL PRIMARY KEY,
    file_id UUID NOT NULL REFERENCES uploader.files(file_id) ON DELETE CASCADE,
    stage VARCHAR(32) NOT NULL,
    status VARCHAR(16) NOT NULL,
    message TEXT,
    details JSONB,
    created_at TIMESTAMP NOT NULL
);
CREATE INDEX ix_proc_logs_file_created ON uploader.processing_logs(file_id, created_at);

UPDATE uploader.alembic_version SET version_num = '69537960f67a';