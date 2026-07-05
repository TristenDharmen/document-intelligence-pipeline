# 📄 Stage 3: PDF Processing & Extraction (with OCR)

Handles **any PDF, dynamically**:
- **Digital** pages → pdfplumber (fast, free, accurate)
- **Scanned** pages → Tesseract OCR (reads images of text)
- **Mixed** PDFs → each page routed to the right tool automatically

## What's new vs Stage 2
- `POST /process-file/{file_id}` — process a PDF
- Dynamic per-page extraction (text OR OCR, decided per page)
- Two new tables: `raw_import_data`, `processing_logs`
- New endpoints: `GET /files/{id}/data`, `GET /files/{id}/logs`
- Status flow: `uploaded → processing → processed` (or `failed` / `needs_ocr` if Tesseract missing)

---

## ⚙️ PART A — Install Tesseract + Poppler (Windows)

OCR needs two external programs. One-time setup.

### A1. Install Tesseract OCR

1. Download the Windows installer from the official UB-Mannheim build:
   **https://github.com/UB-Mannheim/tesseract/wiki**
   (Pick the 64-bit `.exe`, e.g. `tesseract-ocr-w64-setup-5.x.x.exe`)
2. Run the installer. **Note the install path** — default is:
   ```
   C:\Program Files\Tesseract-OCR\
   ```
3. During install, you can leave defaults. Finish.

### A2. Install Poppler (needed to turn PDF pages into images)

1. Download Poppler for Windows from:
   **https://github.com/oschwartz10612/poppler-windows/releases**
   (Download the latest `Release-xx.x.x-0.zip`)
2. Unzip it somewhere stable, e.g.:
   ```
   C:\poppler\
   ```
3. Inside, find the `bin` folder. The full path will be something like:
   ```
   C:\poppler\poppler-24.08.0\Library\bin
   ```
   (the exact version folder name varies — note YOUR actual path)

### A3. Tell the app where they are (in `.env`)

Add these two lines to your `.env`, using YOUR actual paths:

```bash
TESSERACT_CMD=C:\Program Files\Tesseract-OCR\tesseract.exe
POPPLER_PATH=C:\poppler\poppler-24.08.0\Library\bin
```

⚠️ Use the real version folder name you saw in step A2 for POPPLER_PATH.

### A4. (Optional) Verify Tesseract from a terminal

```powershell
& "C:\Program Files\Tesseract-OCR\tesseract.exe" --version
```
Should print `tesseract 5.x.x`. If it does, you're set.

---

## 🚀 PART B — Set up the project

### B1. Install Python dependencies

```powershell
pip install -r requirements.txt
```
Adds: `pdfplumber`, `pytesseract`, `pdf2image`, `Pillow`.

### B2. Generate the migration for the two new tables

```powershell
alembic revision --autogenerate -m "add raw_import_data and processing_logs tables"
```

⚠️ **CRITICAL CHECK:** the output should show ONLY:
```
Detected added table 'uploader.raw_import_data'
Detected added table 'uploader.processing_logs'
Detected added index ...
```
If you see ANY `Detected removed table`, STOP and do not apply.

### B3. Inspect the migration file

```powershell
ls alembic/versions/
code alembic/versions/<new-file>.py
```
Confirm `upgrade()` only has `create_table` / `create_index` — no `drop_table`.

### B4. Apply it

```powershell
alembic upgrade head
```

### B5. Verify 4 tables exist

```powershell
psql -U postgres -h localhost -d compliease -c "\dt uploader.*"
```
Expect: `alembic_version`, `files`, `processing_logs`, `raw_import_data`.

### B6. Confirm complidata is untouched

```powershell
psql -U postgres -h localhost -d compliease -c "\dt complidata.*"
```

### B7. Run the app

```powershell
uvicorn main:app --reload
```

You should now see an OCR section in the startup logs:
```
⏳ Checking OCR engine (Tesseract)...
✅ OCR ready
   Tesseract  : 5.3.4
   Poppler    : found
   → Scanned & mixed PDFs WILL be processed
```

If instead you see `⚠️ OCR NOT fully available`, your TESSERACT_CMD or POPPLER_PATH
in `.env` is wrong — fix the paths and restart. (Digital PDFs still work meanwhile.)

---

## 🧪 PART C — Test it

### C1. Upload a PDF
Browser → http://localhost:8000 → upload a PDF → note the `file_id`.

### C2. Process it
```powershell
curl -X POST http://localhost:8000/process-file/<file_id>
```

Watch the terminal:
```
🔧 Processing file_id=...
   ⬇️  Downloaded 459.0 KB from S3
   🔍 Classified: digital, 5 pages
   📄 Extracted 5 pages (0 via OCR), 2 tables
   💾 Stored 7 rows in raw_import_data
✅ Processed file_id=...
```

For a SCANNED PDF you'll instead see e.g. `Classified: scanned` and `5 pages (5 via OCR)`.
For a MIXED PDF: `Classified: mixed` and `(2 via OCR)`.

### C3. View extracted content
```powershell
curl http://localhost:8000/files/<file_id>/data
```
Each row shows `extraction_method` ("text" or "ocr") and a `confidence` score.

### C4. View processing logs
```powershell
curl http://localhost:8000/files/<file_id>/logs
```

### C5. Check the database
```powershell
psql -U postgres -h localhost -d compliease -c "SELECT content_type, payload->>'extraction_method' AS method, payload->>'confidence' AS conf FROM uploader.raw_import_data WHERE file_id='<file_id>';"
```

---

## 📊 How each PDF type is handled

| PDF type | Per-page routing | extraction_method | Speed |
|----------|------------------|-------------------|-------|
| Digital  | all pages → pdfplumber | "text" | fast |
| Scanned  | all pages → OCR | "ocr" | slower |
| Mixed    | text pages → pdfplumber, image pages → OCR | both | medium |

The decision is **per page**, based on whether that page has a real text layer
(≥20 characters). You never tell it the type — it figures it out.

---

## 📦 Status meanings

| Status | Meaning |
|--------|---------|
| uploaded | in S3 + DB, not processed |
| processing | extraction running now |
| processed | done — content in raw_import_data |
| needs_ocr | scanned pages found but Tesseract not installed |
| failed | something broke — see error_message + logs |

---

## 🚨 Troubleshooting

| Problem | Fix |
|---|---|
| `⚠️ OCR NOT fully available` at startup | Fix TESSERACT_CMD / POPPLER_PATH in `.env`, restart |
| Scanned PDF returns `needs_ocr` | Tesseract/Poppler not found — check the two paths |
| OCR text looks garbled | Low scan quality. Raise OCR_DPI in pdf_processor.py, or use a clearer scan |
| `pdf2image ... poppler` error | POPPLER_PATH points to the wrong folder — must be the `...\Library\bin` |
| Tables empty on scanned pages | Expected — OCR gets text, not table structure. Refinement for later. |
| `Detected removed table` in migration | STOP — schema filter issue, tell me |

---

## ✅ Stage 3 is done when
- [ ] Tesseract + Poppler installed, paths in `.env`
- [ ] Startup shows `✅ OCR ready`
- [ ] Migration added both tables (no drops); 4 tables in `uploader`
- [ ] complidata untouched
- [ ] Digital PDF → processed, method="text"
- [ ] Scanned PDF → processed, method="ocr" (OCR text appears)
- [ ] `GET /files/{id}/data` shows content + extraction_method + confidence
- [ ] `GET /files/{id}/logs` shows the audit trail

## 🔮 Next: Stage 4 — map raw_import_data → typed regulatory tables
