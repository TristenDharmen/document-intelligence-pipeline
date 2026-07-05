# File Uploader Service (Stages 1–5)

A FastAPI service that ingests PDF documents, stores them in Amazon S3, extracts
their text, tables, and form fields (native parsing, local OCR, **and AWS
Textract**), and maps the results into a structured PostgreSQL schema. It's built
as a staged pipeline — each stage is independently runnable, and every table
lives in an isolated `uploader` schema so the rest of the database is untouched.

---

## Pipeline overview

| Stage | What it does | Destination tables (`uploader` schema) |
|-------|--------------|----------------------------------------|
| **1** | Upload file to S3 | *(stored on S3; tracked in Stage 2)* |
| **2** | Track metadata + de-duplicate by SHA-256 | `files` |
| **3** | Extract raw text + tables from PDFs | `raw_import_data`, `processing_logs` |
| **4** | CFR-specific regulatory mapping | `regulations`, `regulation_paragraphs`, `regulation_tables` |
| **5** | Universal document mapping (any PDF) + scanned-form field extraction | `documents`, `document_sections`, `document_tables` |
| **6** | *(experimental)* Wide per-form table | `form_submissions`, `form_field_labels` |

High-confidence CFR PDFs are mapped to **both** the Stage 4 (`regulations`) and
Stage 5 (`documents`) tables.

---

## Extraction engines

The pipeline picks the right engine automatically based on the document:

- **Native text — `pdfplumber`.** Digital PDFs that already contain a text layer.
  Fast, no external services.
- **Tesseract OCR — `pytesseract` + `pdf2image`.** Scanned PDFs with no text
  layer; produces page text during Stage 3. Requires the Tesseract and Poppler
  system binaries.
- **AWS Textract — `processing/coordinate_extractor.py`.** Scanned OSHA-style
  forms (300 / 300A / 301). Runs a **FORMS + QUERIES** analysis (plus a **TABLES**
  pass for Form 300) to pull structured key–value fields that flat OCR can't
  reliably read, then maps them to canonical columns via `universal_mapper.py`.
  Textract reads the file **directly from S3**, so the file must be uploaded
  (Stage 1) first. Cost: ~$0.065 per page.

---

## Tech stack

- **API:** FastAPI + Uvicorn
- **Database:** PostgreSQL, accessed with SQLAlchemy 2.0 (synchronous) + `psycopg2`
- **Migrations:** Alembic
- **Storage:** Amazon S3 via `boto3`
- **Extraction:** `pdfplumber` (native text + tables), `pytesseract` + `pdf2image`
  (local OCR) backed by **Tesseract** and **Poppler**, and **AWS Textract**
  (scanned form fields/tables) via `boto3`
- **Config:** `python-dotenv`
- **Python:** 3.12

---

## Prerequisites

Install these before running the app:

- **Python 3.12+**
- **PostgreSQL** — a running instance with a database you can connect to
- **Tesseract OCR** — the local OCR engine ([install guide](https://tesseract-ocr.github.io/tessdoc/Installation.html))
- **Poppler** — required by `pdf2image` for PDF-to-image conversion
  (Windows builds: <https://github.com/oschwartz10612/poppler-windows/releases>)
- **An AWS account** with:
  - an **S3 bucket** (used both for uploads and as the source Textract reads from), and
  - **Amazon Textract** available in your region
- **AWS credentials** with permissions for **both S3 and Textract**

> `pip install` handles the Python packages but **cannot** install Tesseract or
> Poppler — those are system binaries. Point `TESSERACT_CMD` and `POPPLER_PATH`
> in your `.env` at the installed locations. Textract needs no installation — it's
> an AWS API reached through `boto3` using the same credentials as S3.

---

## Setup

The commands below use PowerShell (Windows). On macOS/Linux, swap the
virtual-environment activation line for `source .venv/bin/activate`.

```powershell
# 1. Clone
git clone https://github.com/<your-username>/<repo-name>.git
cd <repo-name>

# 2. Create and activate a virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 3. Install Python dependencies
pip install -r requirements.txt

# 4. Create your local config from the template, then edit it
copy .env.example .env
# ...open .env and fill in real values (see Configuration below)

# 5. Create the database tables
alembic upgrade head          # creates files, raw_import_data, processing_logs

# then run the stage scripts for the mapping tables (idempotent):
#   psql "<your DATABASE_URL>" -f stage4.sql
#   psql "<your DATABASE_URL>" -f stage5.sql
#   psql "<your DATABASE_URL>" -f stage6.sql   # optional (wide form table)

# 6. Run the server
uvicorn main:app --reload
```

Once running:

- **Web UI:** <http://127.0.0.1:8000/>
- **Interactive API docs (Swagger):** <http://127.0.0.1:8000/docs>
- **Health check:** <http://127.0.0.1:8000/health>

---

## Configuration

All configuration is read from a `.env` file in the project root. Copy
`.env.example` to `.env` and fill in your values. **Never commit `.env`** — it's
git-ignored by default.

| Variable | Required | Description |
|----------|----------|-------------|
| `APP_ENV` | no | `development` or `production` (default `development`) |
| `LOG_LEVEL` | no | Logging level, e.g. `INFO`, `DEBUG` (default `INFO`) |
| `AWS_ACCESS_KEY_ID` | yes | AWS access key (needs S3 + Textract permissions) |
| `AWS_SECRET_ACCESS_KEY` | yes | AWS secret key |
| `AWS_SESSION_TOKEN` | no | Only needed for temporary (STS) credentials |
| `AWS_REGION` | yes | AWS region, e.g. `us-east-1` |
| `AWS_DEFAULT_REGION` | no | Region for Textract; if unset, falls back to `AWS_REGION` |
| `S3_BUCKET` | **yes** | Target S3 bucket (uploads + Textract source) |
| `S3_ENDPOINT_URL` | no | Custom S3 endpoint (leave blank for standard AWS) |
| `DATABASE_URL` | **yes** | `postgresql+psycopg2://USER:PASSWORD@HOST:PORT/DBNAME` |
| `TESSERACT_CMD` | yes* | Full path to the `tesseract` executable |
| `POPPLER_PATH` | yes* | Path to Poppler's `bin` directory |
| `MAX_UPLOAD_MB` | no | Max upload size in MB (default `100`) |

\* Required for the local OCR path (scanned page text). Native-text PDFs and the
Textract form path work without them, though Textract still requires valid AWS
credentials and an S3 bucket.

The app validates that `S3_BUCKET` and `DATABASE_URL` are set on startup and
will refuse to boot if either is missing.

---

## API endpoints

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/` | Upload UI |
| `GET` | `/health` | Health check |
| `POST` | `/upload-file` | Upload a file to S3 + record metadata (Stages 1–2) |
| `GET` | `/files` | List uploaded files |
| `GET` | `/files/{file_id}` | Get one file's metadata |
| `DELETE` | `/files/{file_id}` | Delete a file (cascades to all mapped data) |
| `POST` | `/process-file/{file_id}` | Extract text + tables (Stage 3) |
| `GET` | `/files/{file_id}/data` | Get extracted raw data |
| `GET` | `/files/{file_id}/logs` | Get processing logs |
| `POST` | `/map-file/{file_id}` | CFR regulatory mapping (Stage 4) |
| `GET` | `/files/{file_id}/regulation` | Get mapped regulation |
| `GET` | `/regulations` | List regulations |
| `POST` | `/universal-map-file/{file_id}` | Universal mapping + Textract form extraction (Stage 5) |
| `GET` | `/files/{file_id}/document` | Get mapped document |
| `GET` | `/documents` | List documents |
| `GET` | `/documents/search` | Search documents |

---

## Project structure

```
simple-uploader/
├── main.py                       # FastAPI app: all routes + the 5-stage pipeline
├── requirements.txt
├── alembic.ini
├── alembic/                      # database migrations
│   ├── env.py
│   └── versions/
├── db/
│   ├── models.py                 # SQLAlchemy models (uploader schema)
│   ├── session.py                # engine + session (search_path pinned to uploader)
│   └── verify.py
├── processing/
│   ├── pdf_processor.py          # native text/table extraction + Tesseract OCR
│   ├── coordinate_extractor.py   # AWS Textract scanned-form extractor (FORMS/QUERIES/TABLES)
│   ├── scanned_extractor.py      # (currently unused)
│   ├── mapper.py                 # Stage 4 CFR regulatory mapping
│   └── universal_mapper.py       # Stage 5 universal mapping; routes scanned PDFs to Textract
├── stage3.sql                    # raw_import_data + processing_logs DDL
├── stage4.sql                    # regulations tables DDL
├── stage5.sql                    # documents tables DDL
├── stage6.sql                    # wide form_submissions DDL (experimental)
├── STAGE_2_GUIDE.md              # detailed per-stage notes
├── STAGE_3_GUIDE.md
└── STAGE_4_AND_5_GUIDE.md
```

---

## Notes

- **Schema isolation:** every model and table lives in the `uploader` schema. The
  search path is set at connect time (`db/session.py`), so no other schema is
  affected.
- **Config load order:** `load_dotenv()` runs *before* any database import,
  because `db/session.py` reads `DATABASE_URL` at import time. This is already
  handled in `main.py` and `alembic/env.py` — keep that ordering if you refactor.
- **Textract needs S3:** the Textract form-extraction path analyses the file from
  S3, so a document must be uploaded (Stage 1) before it can be extracted. Budget
  ~$0.065 per page.
- **Cascade deletes:** deleting a file via `DELETE /files/{id}` cascades to all of
  its extracted and mapped rows.
- **Credentials:** if your `.env` uses temporary AWS credentials (with
  `AWS_SESSION_TOKEN`), they expire — regenerate them as needed. Real secrets
  belong only in your local `.env`, never in the repo.
