# 🗄️ Stage 2: Add PostgreSQL Metadata Tracking

This stage adds a PostgreSQL database that tracks every file you upload.

**What changes from Stage 1:**
- Every upload now creates a row in the `files` table with metadata
- SHA-256 checksum for deduplication (same file twice = same `file_id`)
- New endpoints: list files, get one file, delete file
- Optional `source_url` field (great for tracking eCFR/regulatory documents)
- Renamed: `POST /upload` → `POST /upload-file`

---

## 📁 New files added

```
simple-uploader/
├── main.py                          ← updated
├── requirements.txt                 ← updated (+sqlalchemy, +psycopg2-binary, +alembic)
├── .env                             ← updated (+ DATABASE_URL)
├── .env.example                     ← updated
├── db/                              ← NEW directory
│   ├── __init__.py
│   ├── session.py                   ← SQLAlchemy engine + session
│   ├── models.py                    ← The `files` table model
│   └── verify.py                    ← Startup DB check
├── alembic/                         ← NEW: migrations
│   ├── env.py
│   ├── script.py.mako
│   └── versions/                    ← (Alembic puts migration files here)
└── alembic.ini                      ← Alembic config
```

---

## 🎯 Your Postgres connection details

- **Host:** `localhost`
- **Port:** `5432`
- **Database:** `compliease`
- **User:** `postgres`
- **Password:** *(in your `.env` only)*

---

## 🚀 Step-by-step setup

### Step 1: Make sure your local PostgreSQL is running

Open PowerShell:

```powershell
Get-Service postgresql*
```

You should see status `Running`. If not, start it:

```powershell
Start-Service postgresql-x64-16
```

(Adjust the version number — could be 15, 16, etc.)

### Step 2: Make sure the `compliease` database exists

Open **pgAdmin** (if you have it) or use **psql** to verify.

**Option A — pgAdmin:**
1. Open pgAdmin
2. Expand: Servers → PostgreSQL → Databases
3. Look for `compliease`
4. If it's missing, right-click "Databases" → Create → Database → name it `compliease`

**Option B — psql command line:**

```powershell
psql -U postgres -h localhost
```

It'll ask for your password.

Then inside psql:

```sql
\l
```

You should see `compliease` in the list. If not, create it:

```sql
CREATE DATABASE compliease;
\q
```

### Step 3: Activate your venv and install new requirements

In your project terminal (PowerShell, with `(.venv)` in the prompt):

```powershell
pip install -r requirements.txt
```

This installs three new libraries:
- `sqlalchemy` — talks to Postgres
- `psycopg2-binary` — the Postgres driver
- `alembic` — manages database migrations

### Step 4: Update your `.env` file

Open `.env`:

```powershell
code .env
```

**Add this new line** (anywhere in the file):

```bash
DATABASE_URL=postgresql+psycopg2://postgres:<your-password>@localhost:5432/compliease
```

Replace `<your-password>` with your actual Postgres password.

**Important:** if your password contains special characters (`@`, `#`, `&`, etc.), URL-encode them. For example, `mypass@123` becomes `mypass%40123`. Most passwords don't need this, but if connection fails with "invalid URL", check special characters.

Save (Ctrl+S).

### Step 5: Generate the first migration

This step looks at your `db/models.py` and creates SQL to make matching tables.

```powershell
alembic revision --autogenerate -m "create files table"
```

You should see something like:

```
INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.
INFO  [alembic.autogenerate.compare] Detected added table 'files'
INFO  [alembic.autogenerate.compare] Detected added index ix_files_status on 'files'
INFO  [alembic.autogenerate.compare] Detected added index ix_files_uploaded_at on 'files'
Generating ...alembic/versions/abc123_create_files_table.py ... done
```

This creates a file in `alembic/versions/` — that's the migration script.

### Step 6: Apply the migration (creates the table)

```powershell
alembic upgrade head
```

You should see:

```
INFO  [alembic.runtime.migration] Running upgrade  -> abc123, create files table
```

### Step 7: Verify the table exists

**Option A — pgAdmin:**
1. Expand: Servers → PostgreSQL → Databases → compliease → Schemas → public → Tables
2. You should see: `files` and `alembic_version`

**Option B — psql:**

```powershell
psql -U postgres -h localhost -d compliease -c "\dt"
```

Should show:
```
              List of relations
 Schema |      Name        | Type  |  Owner   
--------+------------------+-------+----------
 public | alembic_version  | table | postgres
 public | files            | table | postgres
```

### Step 8: Start the app

```powershell
uvicorn main:app --reload
```

You should see startup logs with **three sections of ✅** now:

```
✅ Configuration loaded
   AWS region         : us-east-1
   S3 bucket          : fastapi-data-connection-test
   ...

⏳ Connecting to S3...
✅ S3 connected
   Endpoint   : https://s3.us-east-1.amazonaws.com
   Bucket     : fastapi-data-connection-test (region: us-east-1)

⏳ Connecting to PostgreSQL...
✅ Database connected
   Host       : localhost:5432
   Database   : compliease
   User       : postgres
   Tables     : files (0 rows)

✅ All systems ready — API listening
```

If all three are ✅, Stage 2 is fully working! 🎉

---

## 🧪 Testing it

### Test 1: Upload a file

Go to http://localhost:8000

Pick a file, optionally fill in a Source URL (e.g., `https://www.ecfr.gov/...`), click Upload.

Response should be:
```json
{
  "file_id": "a3f45b6c-...",
  "filename": "CFR 1910.1000.pdf",
  "file_type": "pdf",
  "size_bytes": 459648,
  "checksum_sha256": "e3b0c44298fc...",
  "s3_bucket": "fastapi-data-connection-test",
  "s3_key": "CFR 1910.1000.pdf",
  "status": "uploaded",
  "source_url": "https://www.ecfr.gov/...",
  "uploaded_at": "2026-05-26T19:30:15",
  "duplicate": false
}
```

### Test 2: Upload the same file again (deduplication)

Upload the exact same file. Response:
```json
{
  "file_id": "a3f45b6c-...",      ← same as before
  "duplicate": true,
  "message": "File already uploaded — returning existing file_id"
}
```

Same `file_id` returned. No second copy in S3. ✅

### Test 3: List all files

```powershell
curl http://localhost:8000/files
```

Or in browser: http://localhost:8000/files

You'll see all your uploads with status, timestamps, etc.

### Test 4: Filter by status

```powershell
curl "http://localhost:8000/files?status=uploaded"
```

### Test 5: Get one file

```powershell
curl http://localhost:8000/files/a3f45b6c-...
```

### Test 6: Verify it's in Postgres

```powershell
psql -U postgres -h localhost -d compliease -c "SELECT filename, status, uploaded_at FROM files;"
```

### Test 7: Delete a file (from S3 and DB)

```powershell
curl -X DELETE http://localhost:8000/files/a3f45b6c-...
```

---

## 🚨 Troubleshooting

| Error | Fix |
|---|---|
| `Cannot reach Postgres at localhost:5432` | PostgreSQL service not running. Start it with `Start-Service postgresql-x64-16` |
| `password authentication failed` | Wrong password in `DATABASE_URL`. Double-check `.env` |
| `Database 'compliease' does not exist` | Create it: `CREATE DATABASE compliease;` in psql |
| `⚠️ Migrations NOT applied yet` in startup logs | Run `alembic upgrade head` |
| `No such file or directory: 'alembic'` | Are you in the right folder? `cd` to the project root |
| Special characters in password fail | URL-encode them (e.g., `@` → `%40`, `#` → `%23`) |
| `relation "files" already exists` when running migrations | The table exists from a previous run. That's fine — Alembic detects and skips |

---

## 📊 What's in the `files` table

After a few uploads, here's what you can do:

```sql
-- All files uploaded today
SELECT filename, size_bytes, status
FROM files
WHERE uploaded_at::date = CURRENT_DATE;

-- Files by source URL (e.g., all eCFR files)
SELECT filename, source_url
FROM files
WHERE source_url LIKE '%ecfr.gov%';

-- Count of files by status
SELECT status, COUNT(*) FROM files GROUP BY status;

-- Total storage used
SELECT pg_size_pretty(SUM(size_bytes)::bigint) AS total
FROM files;
```

---

## ✅ Stage 2 is "done" when

- [ ] PostgreSQL is running and `compliease` database exists
- [ ] `alembic upgrade head` ran successfully
- [ ] Startup logs show all three ✅ (config, S3, database)
- [ ] You can upload a file at http://localhost:8000
- [ ] Response includes a `file_id`
- [ ] `GET /files` returns the file you uploaded
- [ ] Re-uploading the same file returns `duplicate: true`
- [ ] The file is visible in pgAdmin / psql

When all that works, we're ready for **Stage 3: PDF extraction**.

---

## 🔮 What's next (Stage 3 preview)

Stage 3 adds:
- New endpoint: `POST /process-file/{file_id}`
- PDF classifier (digital vs scanned)
- PDF extraction with `pdfplumber`
- New table: `raw_import_data` (parsed content as JSONB)
- New table: `processing_logs` (audit trail)
- New S3 prefix: `extracted/` for JSON outputs
- Status transitions: `uploaded` → `processing` → `processed`

You'll be able to upload an eCFR PDF and see its text/tables extracted into queryable Postgres rows. 🚀
