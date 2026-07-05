"""
File Uploader API — Stages 1 through 5
======================================

Stage 1: Upload files to S3
Stage 2: Track metadata + dedup in PostgreSQL (uploader.files)
Stage 3: Process PDFs → extract text + tables (raw_import_data + processing_logs)
Stage 4: CFR-specific regulatory mapping (regulations + paragraphs + tables)
Stage 5: UNIVERSAL document mapping (documents + sections + tables)
         Works on ANY PDF — invoices, papers, contracts, articles, regulations.

All tables live in the `uploader` schema. `complidata` schema is untouched.
"""
import hashlib
import logging
import os
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

import boto3
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    NoCredentialsError,
)
from dotenv import load_dotenv
from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

# CRITICAL: load_dotenv MUST run before any db imports because
# db/session.py reads DATABASE_URL at import time.
load_dotenv()

from db.models import (
    Document,
    DocumentSection,
    DocumentTable,
    File as FileModel,
    ProcessingLog,
    RawImportData,
    Regulation,
    RegulationParagraph,
    RegulationTable,
)
from db.session import SessionLocal, engine, get_db
from db.verify import verify_db_connection
from processing.mapper import map_file
from processing.pdf_processor import (
    check_ocr_available,
    classify_pdf,
    extract_pdf,
)
from processing.universal_mapper import universal_map_file


# ─────────────────────────────────────────────────────────────────────────
# CONFIG / LOGGING
# ─────────────────────────────────────────────────────────────────────────
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s | %(levelname)-8s | %(name)-20s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("uploader")

APP_ENV = os.getenv("APP_ENV", "development")
AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
S3_BUCKET = os.getenv("S3_BUCKET")
S3_ENDPOINT_URL = os.getenv("S3_ENDPOINT_URL") or None
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "100"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
ALLOWED_EXTS = {"pdf", "csv", "xlsx", "xls"}


# ─────────────────────────────────────────────────────────────────────────
# S3 client
# ─────────────────────────────────────────────────────────────────────────
def build_s3_client():
    """Create an S3 client. Honors temp credentials via env (boto3 default chain)."""
    kwargs = {"region_name": AWS_REGION}
    if S3_ENDPOINT_URL:
        kwargs["endpoint_url"] = S3_ENDPOINT_URL
    return boto3.client("s3", **kwargs)


def verify_s3_connection(client) -> dict:
    """Confirm bucket is accessible."""
    try:
        client.head_bucket(Bucket=S3_BUCKET)
        return {"ok": True, "bucket": S3_BUCKET, "region": AWS_REGION}
    except (ClientError, EndpointConnectionError, NoCredentialsError) as e:
        return {"ok": False, "error": str(e)}


s3_client = None
ocr_state: dict = {"available": False, "tesseract": None, "poppler": None}


# ─────────────────────────────────────────────────────────────────────────
# Lifespan: startup checks
# ─────────────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    global s3_client, ocr_state

    print("=" * 60)
    print("🚀 Starting File Uploader (Stages 1-5)")
    print("=" * 60)
    print(f"   Environment   : {APP_ENV}")
    print(f"   Log level     : {LOG_LEVEL}")
    print(f"   Python        : {sys.version.split()[0]}")

    # 1. Config check
    print("⏳ Checking configuration...")
    missing = [k for k in ("S3_BUCKET", "DATABASE_URL") if not os.getenv(k)]
    if missing:
        print(f"❌ Missing required env vars: {', '.join(missing)}")
        sys.exit(1)
    print("✅ Configuration loaded")
    print(f"   AWS region    : {AWS_REGION}")
    print(f"   S3 bucket     : {S3_BUCKET}")

    # 2. S3
    print("⏳ Connecting to S3...")
    s3_client = build_s3_client()
    s3_status = verify_s3_connection(s3_client)
    if not s3_status["ok"]:
        print(f"❌ S3 connection FAILED: {s3_status['error']}")
        sys.exit(1)
    print("✅ S3 connected")

    # 3. DB
    print("⏳ Connecting to PostgreSQL...")
    db_status = verify_db_connection(engine)
    if not db_status["ok"]:
        print(f"❌ Database FAILED: {db_status['error']}")
        sys.exit(1)
    print("✅ Database connected")
    if db_status.get("host"):
        print(f"   Host       : {db_status['host']}")
    if db_status.get("database"):
        print(f"   Database   : {db_status['database']}")
    if db_status.get("tables_msg"):
        print(f"   Tables     : {db_status['tables_msg']}")

    # 4. OCR check — defensive: handle any return shape from check_ocr_available()
    print("⏳ Checking OCR engine (Tesseract)...")
    raw_ocr_check = check_ocr_available()
    if isinstance(raw_ocr_check, dict):
        # Your existing check_ocr_available() returns:
        #   {"tesseract": True/False, "poppler": True/False, "tesseract_version": "..."}
        tesseract_ok = bool(raw_ocr_check.get("tesseract"))
        poppler_ok = bool(raw_ocr_check.get("poppler"))
        ocr_state = {
            "available": tesseract_ok and poppler_ok,
            "tesseract": raw_ocr_check.get("tesseract_version")
                         or ("found" if tesseract_ok else "not found"),
            "poppler": "found" if poppler_ok else "not found",
            "error": raw_ocr_check.get("error"),
        }
    else:
        # If the function returns bool, build a minimal state
        ocr_state = {
            "available": bool(raw_ocr_check),
            "tesseract": "?",
            "poppler": "?",
        }

    if ocr_state["available"]:
        print(f"✅ OCR ready (Tesseract: {ocr_state['tesseract']})")
    else:
        print("⚠️  OCR NOT available — scanned PDFs will be marked needs_ocr")
        if ocr_state.get("error"):
            print(f"   Reason     : {ocr_state['error']}")

    print("=" * 60)
    print("✅ All systems ready — API listening")
    print("   Browser UI : http://localhost:8000")
    print("   API docs   : http://localhost:8000/docs")
    print("=" * 60)
    yield
    print("=" * 60)
    print("👋 Shutting down")
    print("=" * 60)


app = FastAPI(title="File Uploader (Stages 1-5)", lifespan=lifespan)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    start = time.time()
    response = await call_next(request)
    ms = (time.time() - start) * 1000
    log.info(
        "%s %s %s → %d (%.1fms)",
        request.client.host if request.client else "?",
        request.method,
        request.url.path,
        response.status_code,
        ms,
    )
    return response


# ═════════════════════════════════════════════════════════════════════════
# DASHBOARD HOMEPAGE
# ═════════════════════════════════════════════════════════════════════════
@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def home():
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>📤 File Uploader Dashboard</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         background: #f4f6f8; color: #222; margin: 0; padding: 20px; }}
  .container {{ max-width: 1300px; margin: 0 auto; }}
  h1 {{ color: #2563eb; margin: 0 0 6px 0; }}
  .subtitle {{ color: #666; margin-bottom: 24px; font-size: 14px; }}
  .card {{ background: white; border-radius: 8px; padding: 20px; margin-bottom: 20px;
           box-shadow: 0 2px 4px rgba(0,0,0,0.06); border: 1px solid #e5e7eb; }}
  .card h2 {{ margin-top: 0; color: #1f2937; font-size: 18px; }}
  .row {{ display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }}
  input[type="file"], input[type="text"] {{ padding: 8px; border: 1px solid #d1d5db;
           border-radius: 4px; font-size: 14px; flex: 1; min-width: 200px; }}
  button {{ background: #2563eb; color: white; border: none; padding: 10px 20px;
            border-radius: 4px; cursor: pointer; font-size: 14px; font-weight: 500; }}
  button:hover {{ background: #1d4ed8; }}
  button:disabled {{ background: #9ca3af; cursor: not-allowed; }}
  button.secondary {{ background: #6b7280; }}
  button.secondary:hover {{ background: #4b5563; }}
  button.success {{ background: #059669; }}
  button.success:hover {{ background: #047857; }}
  button.warn {{ background: #d97706; }}
  button.warn:hover {{ background: #b45309; }}
  button.purple {{ background: #7c3aed; }}
  button.purple:hover {{ background: #6d28d9; }}
  button.danger {{ background: #dc2626; }}
  button.danger:hover {{ background: #b91c1c; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ text-align: left; padding: 8px; border-bottom: 1px solid #e5e7eb; }}
  th {{ background: #f9fafb; font-weight: 600; color: #374151; }}
  .status-uploaded {{ color: #2563eb; }}
  .status-processing, .status-mapping {{ color: #d97706; }}
  .status-processed {{ color: #059669; }}
  .status-mapped {{ color: #047857; font-weight: 600; }}
  .status-failed {{ color: #dc2626; }}
  .status-needs_review, .status-needs_ocr {{ color: #d97706; }}
  pre {{ background: #1f2937; color: #e5e7eb; padding: 12px; border-radius: 4px;
         overflow-x: auto; font-size: 12px; max-height: 500px; overflow-y: auto;
         white-space: pre-wrap; }}
  .file-id {{ font-family: monospace; font-size: 11px; color: #6b7280; }}
  .action-btns {{ display: flex; gap: 6px; flex-wrap: wrap; }}
  .action-btns button {{ padding: 4px 10px; font-size: 12px; }}
  #toast {{ position: fixed; bottom: 20px; right: 20px; background: #1f2937; color: white;
            padding: 12px 20px; border-radius: 4px; display: none; z-index: 1000; }}
  #toast.success {{ background: #059669; }}
  #toast.error {{ background: #dc2626; }}
  .stats {{ display: flex; gap: 12px; margin-bottom: 14px; flex-wrap: wrap; }}
  .stat {{ background: #eff6ff; padding: 10px 14px; border-radius: 6px;
           border-left: 3px solid #2563eb; min-width: 100px; }}
  .stat.green {{ background: #ecfdf5; border-left-color: #059669; }}
  .stat.purple {{ background: #f5f3ff; border-left-color: #7c3aed; }}
  .stat.amber {{ background: #fef3c7; border-left-color: #d97706; }}
  .stat .label {{ font-size: 10px; color: #6b7280; text-transform: uppercase; }}
  .stat .value {{ font-size: 18px; font-weight: 600; color: #1f2937; }}
  .empty {{ text-align: center; color: #9ca3af; padding: 30px; font-style: italic; }}
</style>
</head>
<body>
<div class="container">
  <h1>📤 File Uploader Dashboard <span style="font-size:14px;color:#6b7280">Stages 1-5</span></h1>
  <p class="subtitle">
    Bucket: <code>{S3_BUCKET}</code> &nbsp;|&nbsp; DB: <code>compliease</code> &nbsp;|&nbsp;
    <a href="/docs">API docs</a> &nbsp;|&nbsp; <a href="/health">Health</a>
  </p>

  <div class="card">
    <h2>1️⃣ Upload a file</h2>
    <p style="color:#6b7280; font-size:13px;">PDF, CSV, or Excel — up to {MAX_UPLOAD_MB} MB</p>
    <div class="row">
      <input type="file" id="fileInput" accept=".pdf,.csv,.xlsx,.xls">
      <input type="text" id="sourceUrl" placeholder="Source URL (optional)">
      <button onclick="uploadFile()" id="uploadBtn">Upload</button>
    </div>
    <pre id="uploadResult" style="display:none; margin-top:14px;"></pre>
  </div>

  <div class="card">
    <h2>2️⃣ Your files</h2>
    <div class="stats" id="stats"></div>
    <button onclick="refreshFiles()" class="secondary" style="margin-bottom:10px;">🔄 Refresh</button>
    <div id="filesContainer"><div class="empty">Loading…</div></div>
  </div>

  <div class="card" id="inspectorCard" style="display:none;">
    <h2>3️⃣ Inspector</h2>
    <div id="inspectorContent"></div>
  </div>
</div>

<div id="toast"></div>

<script>
const API = "";

function showToast(msg, type) {{
  const t = document.getElementById("toast");
  t.textContent = msg; t.className = type || "";
  t.style.display = "block";
  setTimeout(() => t.style.display = "none", 4000);
}}

async function uploadFile() {{
  const fi = document.getElementById("fileInput");
  if (!fi.files.length) return showToast("Pick a file first", "error");
  const btn = document.getElementById("uploadBtn");
  btn.disabled = true; btn.textContent = "Uploading…";
  const fd = new FormData();
  fd.append("file", fi.files[0]);
  const url = document.getElementById("sourceUrl").value;
  if (url) fd.append("source_url", url);
  try {{
    const r = await fetch(API + "/upload-file", {{ method: "POST", body: fd }});
    const j = await r.json();
    const out = document.getElementById("uploadResult");
    out.style.display = "block"; out.textContent = JSON.stringify(j, null, 2);
    if (r.ok) {{ showToast(j.duplicate ? "Already uploaded" : "Uploaded", "success"); refreshFiles(); }}
    else showToast("Upload failed: " + (j.detail || "unknown"), "error");
  }} catch (e) {{ showToast("Network error: " + e.message, "error"); }}
  btn.disabled = false; btn.textContent = "Upload";
}}

async function refreshFiles() {{
  try {{
    const r = await fetch(API + "/files?limit=100");
    const j = await r.json();
    renderStats(j.files);
    renderFiles(j.files);
  }} catch (e) {{ showToast("Couldn't load files: " + e.message, "error"); }}
}}

function renderStats(files) {{
  const counts = {{}};
  files.forEach(f => counts[f.status] = (counts[f.status] || 0) + 1);
  document.getElementById("stats").innerHTML = `
    <div class="stat"><div class="label">Total</div><div class="value">${{files.length}}</div></div>
    <div class="stat"><div class="label">Uploaded</div><div class="value">${{counts.uploaded || 0}}</div></div>
    <div class="stat green"><div class="label">Processed</div><div class="value">${{counts.processed || 0}}</div></div>
    <div class="stat green"><div class="label">Mapped</div><div class="value">${{counts.mapped || 0}}</div></div>
    <div class="stat amber"><div class="label">Needs Review</div><div class="value">${{counts.needs_review || 0}}</div></div>
    <div class="stat amber"><div class="label">Failed</div><div class="value">${{counts.failed || 0}}</div></div>
  `;
}}

function renderFiles(files) {{
  const c = document.getElementById("filesContainer");
  if (!files.length) {{ c.innerHTML = '<div class="empty">No files yet. Upload one above ⬆️</div>'; return; }}
  const rows = files.map(f => {{
    const isPdf = f.file_type === 'pdf';
    const canProcess = isPdf && f.status === 'uploaded';
    const canDoMapping = isPdf && (f.status === 'processed' || f.status === 'mapped' || f.status === 'needs_review');
    const canViewData = ['processed','mapped','needs_review'].includes(f.status);
    return `
      <tr>
        <td>
          <div>${{escapeHtml(f.filename)}}</div>
          <div class="file-id">${{f.file_id}}</div>
        </td>
        <td>${{f.file_type.toUpperCase()}}</td>
        <td>${{(f.size_bytes / 1024).toFixed(1)}} KB</td>
        <td class="status-${{f.status}}">${{f.status}}${{f.pdf_subtype ? ' (' + f.pdf_subtype + ')' : ''}}</td>
        <td>${{f.page_count || '—'}}</td>
        <td>
          <div class="action-btns">
            ${{canProcess ? `<button class="success" onclick="processFile('${{f.file_id}}')">▶ Process</button>` : ''}}
            ${{canDoMapping ? `<button class="warn" onclick="mapFile('${{f.file_id}}')" title="Stage 4: CFR-specific mapping">🗂 CFR Map</button>` : ''}}
            ${{canDoMapping ? `<button class="purple" onclick="universalMapFile('${{f.file_id}}')" title="Stage 5: works on any PDF">🌐 Universal Map</button>` : ''}}
            ${{canViewData ? `<button onclick="viewData('${{f.file_id}}', '${{escapeHtml(f.filename)}}')">📄 Data</button>` : ''}}
            ${{canDoMapping ? `<button class="secondary" onclick="viewDocument('${{f.file_id}}', '${{escapeHtml(f.filename)}}')">📚 Document</button>` : ''}}
            ${{canDoMapping ? `<button class="secondary" onclick="viewRegulation('${{f.file_id}}', '${{escapeHtml(f.filename)}}')">⚖️ Regulation</button>` : ''}}
            <button class="secondary" onclick="viewLogs('${{f.file_id}}', '${{escapeHtml(f.filename)}}')">📋 Logs</button>
            <button class="danger" onclick="deleteFile('${{f.file_id}}', '${{escapeHtml(f.filename)}}')">🗑</button>
          </div>
        </td>
      </tr>`;
  }}).join("");
  c.innerHTML = `<table><thead><tr><th>File</th><th>Type</th><th>Size</th><th>Status</th><th>Pages</th><th>Actions</th></tr></thead><tbody>${{rows}}</tbody></table>`;
}}

async function processFile(id) {{
  showToast("Processing… watch the uvicorn terminal", "");
  try {{
    const r = await fetch(API + "/process-file/" + id, {{ method: "POST" }});
    const j = await r.json();
    if (r.ok) {{
      showToast(`Processed: ${{j.pages || 0}} pages, ${{j.ocr_pages || 0}} OCR, ${{j.tables || 0}} tables`, "success");
      showInspector("Processing result", JSON.stringify(j, null, 2));
    }} else showToast("Process failed: " + (j.detail || "unknown"), "error");
    refreshFiles();
  }} catch (e) {{ showToast("Network error: " + e.message, "error"); }}
}}

async function mapFile(id) {{
  showToast("CFR mapping… (Stage 4)", "");
  try {{
    const r = await fetch(API + "/map-file/" + id, {{ method: "POST" }});
    const j = await r.json();
    if (r.ok) {{
      showToast(`CFR mapped (${{j.confidence}}): ${{j.paragraph_count}} paras, ${{j.table_count}} tables`, "success");
      showInspector("CFR Mapping result", JSON.stringify(j, null, 2));
    }} else showToast("CFR mapping failed: " + (j.detail || "unknown"), "error");
    refreshFiles();
  }} catch (e) {{ showToast("Network error: " + e.message, "error"); }}
}}

async function universalMapFile(id) {{
  showToast("Universal mapping… (Stage 5)", "");
  try {{
    const r = await fetch(API + "/universal-map-file/" + id, {{ method: "POST" }});
    const j = await r.json();
    if (r.ok) {{
      showToast(`Universal mapped: ${{j.doc_type}} (${{j.confidence}}) — ${{j.section_count}} sections, ${{j.table_count}} tables`, "success");
      showInspector("Universal Mapping result", JSON.stringify(j, null, 2));
    }} else showToast("Universal mapping failed: " + (j.detail || "unknown"), "error");
    refreshFiles();
  }} catch (e) {{ showToast("Network error: " + e.message, "error"); }}
}}

async function viewData(id, filename) {{
  try {{
    const r = await fetch(API + "/files/" + id + "/data");
    const j = await r.json();
    showInspector(`Extracted raw content from "${{filename}}" (${{j.total}} rows)`, JSON.stringify(j, null, 2));
  }} catch (e) {{ showToast("Couldn't load data: " + e.message, "error"); }}
}}

async function viewDocument(id, filename) {{
  try {{
    const r = await fetch(API + "/files/" + id + "/document");
    const j = await r.json();
    if (r.ok) showInspector(`Universal mapping for "${{filename}}"`, JSON.stringify(j, null, 2));
    else showToast(j.detail || "No universal mapping yet — click 🌐 Universal Map", "error");
  }} catch (e) {{ showToast("Couldn't load document: " + e.message, "error"); }}
}}

async function viewRegulation(id, filename) {{
  try {{
    const r = await fetch(API + "/files/" + id + "/regulation");
    const j = await r.json();
    if (r.ok) showInspector(`CFR regulation mapping for "${{filename}}"`, JSON.stringify(j, null, 2));
    else showToast(j.detail || "No CFR mapping yet — click 🗂 CFR Map", "error");
  }} catch (e) {{ showToast("Couldn't load regulation: " + e.message, "error"); }}
}}

async function viewLogs(id, filename) {{
  try {{
    const r = await fetch(API + "/files/" + id + "/logs");
    const j = await r.json();
    showInspector(`Processing logs for "${{filename}}" (${{j.count}} entries)`, JSON.stringify(j, null, 2));
  }} catch (e) {{ showToast("Couldn't load logs: " + e.message, "error"); }}
}}

async function deleteFile(id, filename) {{
  if (!confirm(`Delete "${{filename}}"? Removes from S3 AND database.`)) return;
  try {{
    const r = await fetch(API + "/files/" + id, {{ method: "DELETE" }});
    if (r.ok) {{ showToast("Deleted", "success"); refreshFiles();
                 document.getElementById("inspectorCard").style.display = "none"; }}
    else {{ const j = await r.json(); showToast("Delete failed: " + (j.detail || "unknown"), "error"); }}
  }} catch (e) {{ showToast("Network error: " + e.message, "error"); }}
}}

function showInspector(title, content) {{
  document.getElementById("inspectorCard").style.display = "block";
  document.getElementById("inspectorContent").innerHTML =
    `<h3 style="margin-top:0; color:#374151;">${{escapeHtml(title)}}</h3><pre>${{escapeHtml(content)}}</pre>`;
  document.getElementById("inspectorCard").scrollIntoView({{ behavior: "smooth" }});
}}

function escapeHtml(s) {{
  return String(s).replace(/[&<>"']/g, c => ({{
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }}[c]));
}}

refreshFiles();
setInterval(refreshFiles, 5000);
</script>
</body>
</html>"""


# ═════════════════════════════════════════════════════════════════════════
# HEALTH
# ═════════════════════════════════════════════════════════════════════════
@app.get("/health")
def health():
    s3 = verify_s3_connection(s3_client)
    db = verify_db_connection(engine)
    return {
        "status": "healthy" if (s3["ok"] and db["ok"]) else "unhealthy",
        "checks": {
            "s3": "ok" if s3["ok"] else f"failed: {s3.get('error')}",
            "postgres": "ok" if db["ok"] else f"failed: {db.get('error')}",
            "ocr": "ok" if ocr_state.get("available") else "not available",
        },
    }


# ═════════════════════════════════════════════════════════════════════════
# STAGE 1+2: UPLOAD / LIST / DELETE
# ═════════════════════════════════════════════════════════════════════════
@app.post("/upload-file")
async def upload_file(
    file: UploadFile = File(...),
    source_url: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    if not file.filename:
        raise HTTPException(400, "No filename provided")

    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if ext not in ALLOWED_EXTS:
        raise HTTPException(
            400,
            f"Disallowed file type '.{ext}'. Allowed: {', '.join(sorted(ALLOWED_EXTS))}",
        )

    content = await file.read()
    size = len(content)
    if size > MAX_UPLOAD_BYTES:
        raise HTTPException(
            413,
            f"File too large: {size / 1024 / 1024:.1f} MB > {MAX_UPLOAD_MB} MB",
        )
    if size == 0:
        raise HTTPException(400, "Empty file")

    checksum = hashlib.sha256(content).hexdigest()
    log.info(
        "📥 Upload: %s (%.1f KB, checksum %s...)",
        file.filename, size / 1024, checksum[:12],
    )

    # Dedup with self-heal
    existing = db.query(FileModel).filter(
        FileModel.checksum_sha256 == checksum
    ).first()
    if existing:
        try:
            s3_client.head_object(Bucket=existing.s3_bucket, Key=existing.s3_key)
            d = existing.to_dict()
            d["duplicate"] = True
            d["message"] = "File already uploaded — returning existing file_id"
            return JSONResponse(content=d)
        except ClientError:
            log.warning("🩹 Self-heal: stale DB row (S3 missing) — clearing")
            db.delete(existing)
            db.commit()

    # Upload to S3
    s3_key = file.filename
    try:
        s3_client.put_object(
            Bucket=S3_BUCKET,
            Key=s3_key,
            Body=content,
            ContentType=file.content_type or "application/octet-stream",
        )
    except (ClientError, NoCredentialsError) as e:
        log.error("S3 upload failed: %s", e)
        raise HTTPException(500, f"S3 upload failed: {e}")

    # Persist metadata
    rec = FileModel(
        filename=file.filename,
        file_type=ext,
        size_bytes=size,
        checksum_sha256=checksum,
        s3_bucket=S3_BUCKET,
        s3_key=s3_key,
        status="uploaded",
        source_url=source_url,
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)

    d = rec.to_dict()
    d["duplicate"] = False
    return JSONResponse(content=d)


@app.get("/files")
def list_files(
    limit: int = 100,
    offset: int = 0,
    status: Optional[str] = None,
    db: Session = Depends(get_db),
):
    q = db.query(FileModel)
    if status:
        q = q.filter(FileModel.status == status)
    total = q.count()
    rows = (
        q.order_by(FileModel.uploaded_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "files": [r.to_dict() for r in rows],
    }


@app.get("/files/{file_id}")
def get_file(file_id: str, db: Session = Depends(get_db)):
    r = db.query(FileModel).filter(FileModel.file_id == file_id).first()
    if not r:
        raise HTTPException(404, f"file_id {file_id} not found")
    return r.to_dict()


@app.delete("/files/{file_id}")
def delete_file(file_id: str, db: Session = Depends(get_db)):
    r = db.query(FileModel).filter(FileModel.file_id == file_id).first()
    if not r:
        raise HTTPException(404, f"file_id {file_id} not found")
    try:
        s3_client.delete_object(Bucket=r.s3_bucket, Key=r.s3_key)
    except ClientError as e:
        log.warning("S3 delete failed (continuing with DB delete): %s", e)
    db.delete(r)
    db.commit()
    return {"file_id": file_id, "deleted": True}


# ═════════════════════════════════════════════════════════════════════════
# STAGE 3: PROCESS (download + classify + extract + store)
# ═════════════════════════════════════════════════════════════════════════
@app.post("/process-file/{file_id}")
def process_file(file_id: str, db: Session = Depends(get_db)):
    """
    Process a PDF:
      1. Download from S3
      2. Classify (digital / scanned / mixed) using classify_pdf()
      3. Extract pages + tables using extract_pdf() — returns list[dict]
      4. Store records in raw_import_data
      5. Mark file 'processed' (or 'needs_ocr' / 'failed')
    """
    rec = db.query(FileModel).filter(FileModel.file_id == file_id).first()
    if not rec:
        raise HTTPException(404, f"file_id {file_id} not found")
    if rec.status == "processing":
        raise HTTPException(409, "File is already being processed")
    if rec.file_type != "pdf":
        raise HTTPException(
            400, f"File type '{rec.file_type}' is not yet supported for processing"
        )

    log.info("🔧 Processing file_id=%s (%s)", file_id, rec.filename)
    rec.status = "processing"
    rec.error_message = None
    db.commit()
    db.add(ProcessingLog(
        file_id=file_id, stage="start", status="started",
        message=f"Processing {rec.filename}",
    ))
    db.commit()

    # ─── 1. Download from S3 ─────────────────────────────────────────────
    t0 = time.time()
    try:
        obj = s3_client.get_object(Bucket=rec.s3_bucket, Key=rec.s3_key)
        body = obj["Body"].read()
    except ClientError as e:
        rec.status = "failed"
        rec.error_message = f"S3 download failed: {e}"
        db.add(ProcessingLog(
            file_id=file_id, stage="download", status="failed", message=str(e),
        ))
        db.commit()
        raise HTTPException(500, f"S3 download failed: {e}")
    dl_ms = int((time.time() - t0) * 1000)
    log.info("   ⬇️  Downloaded %.1f KB from S3", len(body) / 1024)
    db.add(ProcessingLog(
        file_id=file_id, stage="download", status="success",
        message=f"Downloaded {len(body)/1024:.1f} KB", details={"ms": dl_ms},
    ))
    db.commit()

    # ─── 2. Write to temp file ───────────────────────────────────────────
    with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
        tmp.write(body)
        tmp_path = Path(tmp.name)

    try:
        # ─── 3. Classify ─────────────────────────────────────────────────
        # classify_pdf() returns: {"subtype", "page_count",
        # "pages_with_text", "pages_needing_ocr"}
        cls = classify_pdf(tmp_path)
        # Defensive: accept both "subtype" (current) and "pdf_subtype" (legacy)
        pdf_subtype = cls.get("subtype") or cls.get("pdf_subtype") or "unknown"
        page_count = cls.get("page_count") or 0
        pages_with_text = cls.get("pages_with_text") or 0
        pages_needing_ocr = cls.get("pages_needing_ocr") or 0
        log.info(
            "   🔍 Classified: %s, %d pages (text=%d, ocr_needed=%d)",
            pdf_subtype, page_count, pages_with_text, pages_needing_ocr,
        )

        rec.pdf_subtype = pdf_subtype
        rec.page_count = page_count
        db.add(ProcessingLog(
            file_id=file_id, stage="classify", status="success",
            message=f"{pdf_subtype} PDF, {page_count} pages",
            details={
                "subtype": pdf_subtype,
                "pages_with_text": pages_with_text,
                "pages_needing_ocr": pages_needing_ocr,
            },
        ))
        db.commit()

        # ─── 4. If OCR needed but unavailable → park file ───────────────
        if pdf_subtype in ("scanned", "mixed") and not ocr_state.get("available"):
            rec.status = "needs_ocr"
            rec.error_message = "OCR required but Tesseract not available"
            db.add(ProcessingLog(
                file_id=file_id, stage="extract", status="skipped",
                message="OCR unavailable; file parked",
            ))
            db.commit()
            return {
                "file_id": file_id,
                "status": "needs_ocr",
                "pdf_subtype": pdf_subtype,
                "page_count": page_count,
            }

        # ─── 5. Extract ─────────────────────────────────────────────────
        # extract_pdf() returns list[dict], each: {"content_type": ..., "payload": ...}
        t1 = time.time()
        records = extract_pdf(
            tmp_path, ocr_enabled=ocr_state.get("available", False),
        )
        ex_ms = int((time.time() - t1) * 1000)

        # Split records by content_type to count pages and tables
        page_records = [
            r for r in records if r.get("content_type") == "pdf_page"
        ]
        table_records = [
            r for r in records if r.get("content_type") == "pdf_table"
        ]
        ocr_pages = sum(
            1 for r in page_records
            if (r.get("payload") or {}).get("extraction_method") == "ocr"
        )

        log.info(
            "   📄 Extracted %d pages (%d via OCR), %d tables in %dms",
            len(page_records), ocr_pages, len(table_records), ex_ms,
        )
        db.add(ProcessingLog(
            file_id=file_id, stage="extract", status="success",
            message=(
                f"Extracted {len(page_records)} pages "
                f"({ocr_pages} OCR), {len(table_records)} tables"
            ),
            details={
                "ms": ex_ms,
                "pages": len(page_records),
                "ocr_pages": ocr_pages,
                "tables": len(table_records),
            },
        ))
        db.commit()

       # ─── 6. Insert each record into raw_import_data ─────────────────
        page_idx = 0
        table_idx = 0
        form_idx = 0
        other_idx = 0
        for r in records:
            content_type = r.get("content_type")
            payload = r.get("payload") or {}
            if content_type == "pdf_page":
                db.add(RawImportData(
                    file_id=file_id, content_type="pdf_page",
                    row_index=page_idx, payload=payload,
                ))
                page_idx += 1
            elif content_type == "pdf_table":
                db.add(RawImportData(
                    file_id=file_id, content_type="pdf_table",
                    row_index=table_idx, payload=payload,
                ))
                table_idx += 1
            elif content_type == "pdf_form_fields":
                db.add(RawImportData(
                    file_id=file_id, content_type="pdf_form_fields",
                    row_index=form_idx, payload=payload,
                ))
                form_idx += 1
            elif content_type:
                # Future-proof: persist any other record type instead of
                # dropping it. extract_pdf currently emits only the three
                # types above, so this is a safety net — it changes nothing
                # for existing CFR/page/table files.
                db.add(RawImportData(
                    file_id=file_id, content_type=content_type,
                    row_index=other_idx, payload=payload,
                ))
                other_idx += 1

        total_rows = page_idx + table_idx + form_idx + other_idx
        db.add(ProcessingLog(
            file_id=file_id, stage="store", status="success",
            message=f"Inserted {total_rows} rows into raw_import_data",
            details={
                "page_rows": page_idx,
                "table_rows": table_idx,
                "form_rows": form_idx,
                "other_rows": other_idx,
            },
        ))
        db.commit()

        # ─── 7. Mark file as processed ──────────────────────────────────
        rec.status = "processed"
        rec.processed_at = datetime.utcnow()
        rec.error_message = None
        db.add(ProcessingLog(
            file_id=file_id, stage="complete", status="success",
            message="Processing finished successfully",
        ))
        db.commit()

        log.info(
            "✅ Processed file_id=%s: %d pages, %d tables, %d rows",
            file_id, len(page_records), len(table_records), total_rows,
        )

        return {
            "file_id": file_id,
            "status": "processed",
            "pdf_subtype": pdf_subtype,
            "page_count": page_count,
            "rows_extracted": total_rows,
            "pages": len(page_records),
            "ocr_pages": ocr_pages,
            "tables": len(table_records),
        }

    except Exception as e:
        # Rollback any pending DB state, mark file failed, log error
        db.rollback()
        log.exception("Processing failed for file_id=%s", file_id)
        rec_after = db.query(FileModel).filter(
            FileModel.file_id == file_id
        ).first()
        if rec_after:
            rec_after.status = "failed"
            rec_after.error_message = str(e)[:500]
            db.add(ProcessingLog(
                file_id=file_id, stage="error", status="failed",
                message=str(e)[:500],
            ))
            db.commit()
        raise HTTPException(500, f"Processing failed: {e}")

    finally:
        # Always clean up temp file
        try:
            tmp_path.unlink()
        except Exception:
            pass


@app.get("/files/{file_id}/data")
def get_file_data(
    file_id: str,
    content_type: Optional[str] = None,
    limit: int = 200,
    db: Session = Depends(get_db),
):
    rec = db.query(FileModel).filter(FileModel.file_id == file_id).first()
    if not rec:
        raise HTTPException(404, f"file_id {file_id} not found")
    q = db.query(RawImportData).filter(RawImportData.file_id == file_id)
    if content_type:
        q = q.filter(RawImportData.content_type == content_type)
    rows = q.order_by(RawImportData.row_index).limit(limit).all()
    total = q.count()
    return {
        "file_id": file_id,
        "filename": rec.filename,
        "status": rec.status,
        "total": total,
        "returned": len(rows),
        "rows": [r.to_dict() for r in rows],
    }


@app.get("/files/{file_id}/logs")
def get_file_logs(file_id: str, db: Session = Depends(get_db)):
    rec = db.query(FileModel).filter(FileModel.file_id == file_id).first()
    if not rec:
        raise HTTPException(404, f"file_id {file_id} not found")
    logs = (
        db.query(ProcessingLog)
        .filter(ProcessingLog.file_id == file_id)
        .order_by(ProcessingLog.created_at)
        .all()
    )
    return {
        "file_id": file_id,
        "filename": rec.filename,
        "current_status": rec.status,
        "count": len(logs),
        "logs": [l.to_dict() for l in logs],
    }


# ═════════════════════════════════════════════════════════════════════════
# STAGE 4: CFR-SPECIFIC MAPPING
# ═════════════════════════════════════════════════════════════════════════
@app.post("/map-file/{file_id}")
def map_file_endpoint(file_id: str, db: Session = Depends(get_db)):
    """Map a processed CFR PDF into regulations/paragraphs/tables tables."""
    rec = db.query(FileModel).filter(FileModel.file_id == file_id).first()
    if not rec:
        raise HTTPException(404, f"file_id {file_id} not found")
    if rec.status not in ("processed", "mapped", "needs_review"):
        raise HTTPException(
            400,
            f"Cannot map file with status '{rec.status}'. "
            "Must be 'processed', 'mapped', or 'needs_review'.",
        )
    if rec.file_type != "pdf":
        raise HTTPException(400, "Mapping is currently PDF-only")

    rec.status = "mapping"
    db.commit()

    try:
        result = map_file(db, file_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        db.rollback()
        log.exception("CFR mapping crashed for %s", file_id)
        rec_after = db.query(FileModel).filter(
            FileModel.file_id == file_id
        ).first()
        if rec_after:
            rec_after.status = "failed"
            rec_after.error_message = f"CFR mapping crashed: {str(e)[:400]}"
            db.add(ProcessingLog(
                file_id=file_id, stage="map_error", status="failed",
                message=str(e)[:500],
            ))
            db.commit()
        raise HTTPException(500, f"Mapping failed: {e}")

    return {
        "file_id": file_id,
        "regulation_id": result.regulation_id,
        "section_number": result.section_number,
        "section_title": result.section_title,
        "agency": result.agency,
        "cfr_title": result.cfr_title,
        "cfr_part": result.cfr_part,
        "effective_date": (
            result.effective_date.isoformat() if result.effective_date else None
        ),
        "paragraph_count": result.paragraph_count,
        "table_count": result.table_count,
        "total_pages": result.total_pages,
        "confidence": result.confidence,
        "notes": result.notes,
    }


@app.get("/files/{file_id}/regulation")
def get_regulation_for_file(file_id: str, db: Session = Depends(get_db)):
    rec = db.query(FileModel).filter(FileModel.file_id == file_id).first()
    if not rec:
        raise HTTPException(404, f"file_id {file_id} not found")
    reg = db.query(Regulation).filter(Regulation.file_id == file_id).first()
    if not reg:
        raise HTTPException(
            404, "No CFR mapping exists. Click 🗂 CFR Map first."
        )
    paragraphs = (
        db.query(RegulationParagraph)
        .filter(RegulationParagraph.regulation_id == reg.regulation_id)
        .order_by(RegulationParagraph.id)
        .all()
    )
    tables = (
        db.query(RegulationTable)
        .filter(RegulationTable.regulation_id == reg.regulation_id)
        .order_by(RegulationTable.table_index)
        .all()
    )
    return {
        "file_id": file_id,
        "filename": rec.filename,
        "regulation": reg.to_dict(),
        "paragraphs": {
            "count": len(paragraphs),
            "items": [p.to_dict() for p in paragraphs[:200]],
            "truncated": len(paragraphs) > 200,
        },
        "tables": {
            "count": len(tables),
            "items": [t.to_dict() for t in tables[:50]],
            "truncated": len(tables) > 50,
        },
    }


@app.get("/regulations")
def list_regulations(
    agency: Optional[str] = None,
    section: Optional[str] = None,
    confidence: Optional[str] = None,
    limit: int = 100,
    db: Session = Depends(get_db),
):
    q = db.query(Regulation)
    if agency:
        q = q.filter(Regulation.agency == agency)
    if section:
        q = q.filter(Regulation.section_number == section)
    if confidence:
        q = q.filter(Regulation.mapping_confidence == confidence)
    total = q.count()
    rows = q.order_by(Regulation.created_at.desc()).limit(limit).all()
    return {
        "total": total,
        "returned": len(rows),
        "regulations": [r.to_dict() for r in rows],
    }


# ═════════════════════════════════════════════════════════════════════════
# STAGE 5: UNIVERSAL MAPPING (any PDF type)
# ═════════════════════════════════════════════════════════════════════════
@app.post("/universal-map-file/{file_id}")
def universal_map_endpoint(file_id: str, db: Session = Depends(get_db)):
    """
    Map ANY PDF (regulation/invoice/paper/article/contract/etc.) into the
    universal documents tables. Additive — does NOT change file.status.
    """
    rec = db.query(FileModel).filter(FileModel.file_id == file_id).first()
    if not rec:
        raise HTTPException(404, f"file_id {file_id} not found")
    if rec.status not in ("processed", "mapped", "needs_review"):
        raise HTTPException(
            400, f"Cannot map file with status '{rec.status}'"
        )
    if rec.file_type != "pdf":
        raise HTTPException(400, "Universal mapping is currently PDF-only")

    try:
        result = universal_map_file(db, file_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        db.rollback()
        log.exception("Universal mapping crashed for %s", file_id)
        db.add(ProcessingLog(
            file_id=file_id, stage="umap_error", status="failed",
            message=str(e)[:500],
        ))
        db.commit()
        raise HTTPException(500, f"Universal mapping failed: {e}")

    return {
        "file_id": file_id,
        "document_id": result.document_id,
        "doc_type": result.doc_type,
        "doc_type_reasons": result.doc_type_reasons,
        "title": result.title,
        "document_date": (
            result.document_date.isoformat() if result.document_date else None
        ),
        "main_entity": result.main_entity,
        "language": result.language,
        "section_count": result.section_count,
        "table_count": result.table_count,
        "total_pages": result.total_pages,
        "confidence": result.confidence,
        "notes": result.notes,
    }


@app.get("/files/{file_id}/document")
def get_document_for_file(file_id: str, db: Session = Depends(get_db)):
    rec = db.query(FileModel).filter(FileModel.file_id == file_id).first()
    if not rec:
        raise HTTPException(404, f"file_id {file_id} not found")
    doc = db.query(Document).filter(Document.file_id == file_id).first()
    if not doc:
        raise HTTPException(
            404, "No universal mapping exists. Click 🌐 Universal Map first."
        )
    sections = (
        db.query(DocumentSection)
        .filter(DocumentSection.document_id == doc.document_id)
        .order_by(DocumentSection.id)
        .all()
    )
    tables = (
        db.query(DocumentTable)
        .filter(DocumentTable.document_id == doc.document_id)
        .order_by(DocumentTable.table_index)
        .all()
    )
    return {
        "file_id": file_id,
        "filename": rec.filename,
        "document": doc.to_dict(),
        "sections": {
            "count": len(sections),
            "items": [s.to_dict() for s in sections[:200]],
            "truncated": len(sections) > 200,
        },
        "tables": {
            "count": len(tables),
            "items": [t.to_dict() for t in tables[:50]],
            "truncated": len(tables) > 50,
        },
    }


@app.get("/documents")
def list_documents(
    doc_type: Optional[str] = None,
    confidence: Optional[str] = None,
    main_entity: Optional[str] = None,
    limit: int = 100,
    db: Session = Depends(get_db),
):
    q = db.query(Document)
    if doc_type:
        q = q.filter(Document.doc_type == doc_type)
    if confidence:
        q = q.filter(Document.confidence == confidence)
    if main_entity:
        q = q.filter(Document.main_entity.ilike(f"%{main_entity}%"))
    total = q.count()
    rows = q.order_by(Document.created_at.desc()).limit(limit).all()
    return {
        "total": total,
        "returned": len(rows),
        "documents": [r.to_dict() for r in rows],
    }


@app.get("/documents/search")
def search_documents(q: str, limit: int = 50, db: Session = Depends(get_db)):
    """Full-text search across all document sections (uses GIN index)."""
    sql = text("""
        SELECT
          d.document_id, d.file_id, d.doc_type, d.title, d.main_entity,
          ds.section_id, ds.page,
          ts_headline('english', ds.text, plainto_tsquery('english', :q),
                      'MaxFragments=2, MaxWords=15, MinWords=5') AS snippet,
          ts_rank(to_tsvector('english', ds.text),
                  plainto_tsquery('english', :q)) AS rank
        FROM uploader.document_sections ds
        JOIN uploader.documents d ON ds.document_id = d.document_id
        WHERE to_tsvector('english', ds.text) @@ plainto_tsquery('english', :q)
        ORDER BY rank DESC
        LIMIT :limit
    """)
    rows = db.execute(sql, {"q": q, "limit": limit}).mappings().all()
    return {
        "query": q,
        "matches": len(rows),
        "results": [
            {
                "document_id": str(r["document_id"]),
                "file_id": str(r["file_id"]),
                "doc_type": r["doc_type"],
                "title": r["title"],
                "main_entity": r["main_entity"],
                "section_id": r["section_id"],
                "page": r["page"],
                "snippet": r["snippet"],
                "rank": float(r["rank"]),
            }
            for r in rows
        ],
    }