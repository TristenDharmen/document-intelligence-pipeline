# Stage 4 + 5 Combined Setup Guide

This installs **both mapping layers** at once:
- **Stage 4** — CFR-specific deep mapping (regulations, paragraphs, tables)
- **Stage 5** — Universal mapping for any PDF type (documents, sections, tables)

After setup you'll have **10 tables** in `uploader` and **both 🗂 CFR Map + 🌐 Universal Map** buttons in your dashboard.

---

## Files in this bundle

```
📦 stage-4-and-5-bundle/
├── main.py                              ← REPLACE existing main.py
├── stage4.sql                           ← NEW SQL migration
├── stage5.sql                           ← NEW SQL migration
├── db/
│   └── models.py                        ← REPLACE existing models.py
└── processing/
    ├── mapper.py                        ← NEW (Stage 4 CFR mapper)
    └── universal_mapper.py              ← NEW (Stage 5 universal mapper)
```

**Files you're NOT touching** (these stay as-is in your project):
- `db/session.py`
- `db/verify.py`
- `processing/pdf_processor.py`
- `.env`
- `alembic/`
- `requirements.txt`

---

## SETUP — DO THESE IN ORDER

### Step 1 — Stop uvicorn

In **Terminal 1** (where uvicorn is running): press **Ctrl + C**

You should see the shutdown message and return to the prompt.

---

### Step 2 — Place the files

Unzip `stage-4-and-5-bundle.zip` somewhere (e.g. Downloads). Then in **Terminal 2** (PowerShell with venv active, in your project folder):

```powershell
# Replace these with where you actually unzipped the bundle
$src = "$env:USERPROFILE\Downloads\stage-4-and-5-bundle"
$dest = "F:\stage-3-ocr-uploader\simple-uploader"

# Copy each file to its right place
Copy-Item -Force "$src\main.py"                                  "$dest\main.py"
Copy-Item -Force "$src\stage4.sql"                               "$dest\stage4.sql"
Copy-Item -Force "$src\stage5.sql"                               "$dest\stage5.sql"
Copy-Item -Force "$src\db\models.py"                             "$dest\db\models.py"
Copy-Item -Force "$src\processing\mapper.py"                     "$dest\processing\mapper.py"
Copy-Item -Force "$src\processing\universal_mapper.py"           "$dest\processing\universal_mapper.py"
```

Or just drag/drop in Windows Explorer if that's easier — same effect.

Verify the files are there:

```powershell
ls $dest\main.py, $dest\stage4.sql, $dest\stage5.sql, $dest\db\models.py, $dest\processing\mapper.py, $dest\processing\universal_mapper.py
```

You should see 6 files listed with their sizes.

---

### Step 3 — Enable the `pgcrypto` extension in Postgres

This is needed by `gen_random_uuid()` which generates UUIDs in the new tables.

```powershell
psql -U postgres -h localhost -d compliease -c "CREATE EXTENSION IF NOT EXISTS pgcrypto;"
```

Expected output:
```
CREATE EXTENSION
```
(Or `NOTICE:  extension "pgcrypto" already exists, skipping` — also fine.)

---

### Step 4 — Run Stage 4 migration (CFR tables)

```powershell
psql -U postgres -h localhost -d compliease -f stage4.sql
```

Expected output (approximately):
```
CREATE TABLE
CREATE INDEX
CREATE INDEX
CREATE INDEX
CREATE TABLE
CREATE INDEX
CREATE INDEX
CREATE INDEX
CREATE TABLE
CREATE INDEX
CREATE INDEX
CREATE INDEX
INSERT 0 1
UPDATE 1
```

That's 3 tables + 9 indexes + 2 alembic-related rows. All ✅.

---

### Step 5 — Run Stage 5 migration (Universal tables)

```powershell
psql -U postgres -h localhost -d compliease -f stage5.sql
```

Expected output:
```
CREATE TABLE
CREATE INDEX
CREATE INDEX
CREATE INDEX
CREATE INDEX
CREATE TABLE
CREATE INDEX
CREATE INDEX
CREATE INDEX
CREATE INDEX
CREATE TABLE
CREATE INDEX
CREATE INDEX
CREATE INDEX
INSERT 0 1
UPDATE 1
```

3 more tables + 10 indexes (including a GIN index for full-text search).

---

### Step 6 — Verify all 10 tables exist

```powershell
psql -U postgres -h localhost -d compliease -c "\dt uploader.*"
```

You should see exactly these 10 tables:

```
  Schema  |          Name           | Type  |  Owner   
----------+-------------------------+-------+----------
 uploader | alembic_version         | table | postgres
 uploader | document_sections       | table | postgres   ← Stage 5 NEW
 uploader | document_tables         | table | postgres   ← Stage 5 NEW
 uploader | documents               | table | postgres   ← Stage 5 NEW
 uploader | files                   | table | postgres
 uploader | processing_logs         | table | postgres
 uploader | raw_import_data         | table | postgres
 uploader | regulation_paragraphs   | table | postgres   ← Stage 4 NEW
 uploader | regulation_tables       | table | postgres   ← Stage 4 NEW
 uploader | regulations             | table | postgres   ← Stage 4 NEW
(10 rows)
```

**Confirm `complidata` is untouched:**

```powershell
psql -U postgres -h localhost -d compliease -c "\dt complidata.*"
```

All your existing `complidata` tables (regulations, rules, cfr_change_log, etc.) should still be there, identical to before.

---

### Step 7 — Restart uvicorn

In **Terminal 1**:

```powershell
uvicorn main:app --reload
```

You should see:

```
============================================================
🚀 Starting File Uploader (Stage 5 — Universal Mapping)
============================================================
✅ Configuration loaded
✅ S3 connected
✅ Database connected
   Tables    : files (N rows)
✅ OCR ready
✅ All systems ready — API listening
   Browser UI : http://localhost:8000
   API docs   : http://localhost:8000/docs
============================================================
```

If you see any ❌ — stop and let me know what the error message says.

---

### Step 8 — Hard-refresh the dashboard

In your browser at **http://localhost:8000** — press **Ctrl + Shift + R** to do a hard refresh (force-reload the JS).

You should now see new buttons on each processed PDF row:

- ▶ **Process**
- 🗂 **CFR Map** (orange) ← Stage 4 NEW
- 🌐 **Universal Map** (purple) ← Stage 5 NEW
- 📄 **Data**
- 📚 **Document** ← Stage 5 NEW (view universal mapping)
- ⚖️ **Regulation** ← Stage 4 NEW (view CFR mapping)
- 📋 **Logs**
- 🗑 **Delete**

---

## TEST IT — DO BOTH MAPPINGS

### Test A: CFR mapping on your CFR file (Stage 4)

1. Find your `29 CFR 1910.1000` PDF row in the dashboard
2. Click **🗂 CFR Map**
3. Watch Terminal 1 — you'll see:
   ```
   🗂  Mapping file_id=... (29 CFR 1910.1000 ...)
      📥 Loaded 79 pages + 76 tables
      ℹ️  Section detected: 29 CFR 1910.1000
      ℹ️  Title detected: 'Air contaminants'
      ℹ️  Agency detected: OSHA
      ℹ️  Effective date: 2026-05-21
      📑 Inserted N paragraphs
      📊 Inserted 76 tables
      ✅ Status → mapped (confidence: high)
   ```
4. The status should flip to **mapped**
5. Click **⚖️ Regulation** to see the CFR mapping result

### Test B: Universal mapping on the SAME file (Stage 5)

6. On the same CFR file, click **🌐 Universal Map**
7. Watch Terminal 1:
   ```
   🌐 Universal-mapping file_id=... (29 CFR 1910.1000 ...)
      📥 Loaded 79 pages + 76 tables
      🏷️  Classified as: regulation
      ℹ️  Title: 'Air contaminants'
      ℹ️  Date: 2026-05-21
      ℹ️  Main entity: 'OSHA'
      📑 Inserted N sections (cfr_marker type)
      📊 Inserted 76 tables
      ✅ Confidence: high
   ```
8. Click **📚 Document** to see the universal mapping result

**Both mappings now exist for the same file** — that's the parallel design.

### Test C: Universal mapping on a non-CFR file (Stage 5 shines)

9. Click **🌐 Universal Map** on one of your invoice PDFs
10. Should see classification as `invoice` with date and entity extracted

---

## VERIFY THE DATA

In pgAdmin or psql, run these to see your new data:

```sql
-- Stage 4 result: CFR-specific
SELECT section_number, section_title, agency, effective_date, 
       total_paragraphs, total_tables, mapping_confidence
FROM uploader.regulations;

-- Stage 5 result: universal classification
SELECT doc_type, title, document_date, main_entity, 
       total_sections, total_tables, confidence
FROM uploader.documents;

-- Both should have a row for your CFR PDF
```

---

## COMMON ISSUES

### "function gen_random_uuid() does not exist"
You skipped Step 3. Run:
```powershell
psql -U postgres -h localhost -d compliease -c "CREATE EXTENSION IF NOT EXISTS pgcrypto;"
```
Then re-run the SQL migrations.

### Stage 5 SQL fails because alembic version conflict
Both SQL files write the alembic version. Run them in order: Stage 4 first, then Stage 5.

### uvicorn won't restart cleanly
Sometimes Windows holds onto the port. Try:
```powershell
# Kill any stuck uvicorn
Get-Process | Where-Object {$_.Name -eq "python"} | Stop-Process -Force
# Then restart
uvicorn main:app --reload
```

### Dashboard doesn't show new buttons
Make sure you hard-refreshed (Ctrl+Shift+R). If still missing, check that `main.py` was actually replaced — run:
```powershell
Get-Content main.py | Select-String "Universal Map"
```
Should find matches. If not, the file wasn't replaced.

---

## SUMMARY — what just happened

```
Before                          After
──────                          ─────
4 tables in uploader            10 tables in uploader
1 mapping path (none yet!)      2 mapping paths working in parallel
                                
Pipeline:                       Pipeline:
upload → process                upload → process → 🗂 CFR Map (deep CFR)
                                                 → 🌐 Universal Map (any PDF)
```

Your enterprise pipeline is complete. 🎯







Remove-Item -Recurse -Force "F:\stage-3-ocr-uploader\simple-uploader\processing\__pycache__"