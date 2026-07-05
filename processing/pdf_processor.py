"""
PDF processing with dynamic per-page routing.

For EACH page:
  - if the page has a real text layer  → extract with pdfplumber (fast, free, accurate)
  - if the page is an image (scanned)   → render to image + OCR with Tesseract

Tables are extracted with MULTIPLE strategies per page, and the strategy
that produces the most data rows wins. This handles both ruled tables
(default lines strategy) and whitespace-aligned tables (text strategy).

FILLED FORMS:
  If the PDF has an AcroForm (fillable form) layer with entered values, those
  fields are read DIRECTLY from the form layer (not guessed from text position)
  and emitted as a single 'pdf_form_fields' record. Each field is captured as
  an enriched dict:
      {label, raw_name, type, value, [options], [checked]}
  where type ∈ text|radio|checkbox|choice|signature. This is generic to ANY
  fillable PDF (tax forms, intake sheets, applications, OSHA forms, ...).
  Blank/flattened/scanned forms simply have no AcroForm and this step yields
  nothing, so normal text/table extraction still applies.

CHANGES FROM PREVIOUS VERSION:
  - Multi-strategy table extraction (lines, text, mixed)
  - Per-page strategy selection: pick the strategy that captures the most rows
  - extraction_strategy tag on each table payload (so you can see in DB)
  - Better filtering: skip "tables" that are obviously headers-only
  - AcroForm form-field extraction for filled PDF forms, now enriched with:
      * field TYPE detection (text / radio / checkbox / choice / signature)
      * available OPTIONS for radio/choice groups
      * checkbox normalised to Yes/No (+ `checked` bool) so an unchecked box
        reads as an answered 'No', not a blank
      * label resolution prefers the human TU (tooltip) over the raw field name
      * radio/checkbox export values decoded from pdfminer name objects
      * pushbuttons (Reset/Submit/Print) dropped structurally
      * junk filter (meta-/counters) keyed on the internal NAME, not the label
  - OCR quality bump (scanned pages only): render at 400 DPI (measurably beats
    300 on real scans; 600 gave no further gain) + gentle grayscale+autocontrast
    before OCR. Aggressive binarize/deskew was tested and HURT some scans, so it
    is deliberately NOT used. Digital pages never call OCR, so this is scanned-only.
  - FIX: raw_name no longer wraps _decode_pdf_str() in str() — prevents
    "b'field name'" corruption when pdfminer returns bytes /T keys.
  - FIX: AcroForm field traversal now recurses into Kids groups so nested
    field groups (common in OSHA package PDFs) are fully resolved.
"""
import logging
import os
import re
import shutil

import pdfplumber

log = logging.getLogger("uploader.pdf")

PAGE_TEXT_THRESHOLD = 20
OCR_DPI = 400   # 400 measurably beats 300 on real scans; 600 gave no further gain

# ──────────────────────────────────────────────────────
# Table extraction strategies — tried in order, best wins
# ──────────────────────────────────────────────────────
TABLE_STRATEGIES = [
    ("lines_default", None),
    ("text_aligned", {
        "vertical_strategy": "text",
        "horizontal_strategy": "text",
        "snap_tolerance": 3,
        "join_tolerance": 3,
        "edge_min_length": 3,
        "min_words_vertical": 2,
        "min_words_horizontal": 1,
    }),
    ("text_v_lines_h", {
        "vertical_strategy": "text",
        "horizontal_strategy": "lines",
        "snap_tolerance": 3,
        "min_words_vertical": 2,
    }),
]


# ══════════════════════════════════════════════════════
# AcroForm (filled form) field extraction — generic
# ══════════════════════════════════════════════════════

# Button field-flag bits (PDF spec 12.7.4.2)
BTN_PUSHBUTTON = 1 << 16   # 65536 — Reset/Submit/Print: actions, not data
BTN_RADIO      = 1 << 15   # 32768

_RE_LEAD_TOKEN = re.compile(r"^\s*\d{2,4}[\s\-]+")
_RE_META_JUNK = re.compile(
    r"^(meta-|total\d+$|reset(\s*form)?$|submit$|print$)", re.IGNORECASE)


def _decode_pdf_str(x) -> str:
    """
    Decode a PDF string object (bytes UTF-16/Latin-1) to a Python str.

    IMPORTANT: always returns str, never bytes. Do NOT wrap the return value
    in str() — that produces "b'...'" for bytes inputs instead of the actual
    decoded string.
    """
    if isinstance(x, (bytes, bytearray)):
        if x[:2] == b"\xfe\xff":
            try:
                return x.decode("utf-16")
            except Exception:
                pass
        try:
            return x.decode("latin-1")
        except Exception:
            # Last resort — use repr to avoid crashing, but flag it
            return x.decode("latin-1", errors="replace")
    if x is None:
        return ""
    return str(x)


def _clean_form_value(v) -> str:
    # Radio/checkbox export values arrive as pdfminer name objects (PSLiteral).
    if v is not None and v.__class__.__name__ == "PSLiteral":
        try:
            from pdfminer.pdftypes import literal_name
            v = literal_name(v)
        except Exception:
            v = getattr(v, "name", str(v))
    v = _decode_pdf_str(v)
    if not v:
        return ""
    if v.startswith("/"):
        v = v[1:]
    if v == "Off":
        return ""
    return v.strip()


def _clean_form_label(name) -> str:
    name = _decode_pdf_str(name)
    name = _RE_LEAD_TOKEN.sub("", name)   # drop leading "301 " etc.
    return name.strip()


def _field_type(f) -> str:
    """Classify an AcroForm field from /FT and the button flag bits."""
    ft = f.get("FT")
    ftn = getattr(ft, "name", ft)
    ff = f.get("Ff") or 0
    if ftn == "Tx":  return "text"
    if ftn == "Ch":  return "choice"
    if ftn == "Sig": return "signature"
    if ftn == "Btn":
        if ff & BTN_PUSHBUTTON: return "button"
        if ff & BTN_RADIO:      return "radio"
        return "checkbox"
    return "text"


def _field_options(f, resolve1) -> list:
    """Available export values: /Opt (choice) or kids' /AP /N states (radio)."""
    opt = resolve1(f.get("Opt")) if f.get("Opt") is not None else None
    if opt:
        out = []
        for o in opt:
            o = resolve1(o)
            out.append(_clean_form_value(o[-1] if isinstance(o, (list, tuple)) and o else o))
        return [x for x in out if x]
    states = set()
    kids = resolve1(f.get("Kids")) if f.get("Kids") is not None else None
    for k in (kids or []):
        k = resolve1(k)
        if not isinstance(k, dict):
            continue
        ap = resolve1(k.get("AP")) if k.get("AP") is not None else None
        n = resolve1(ap.get("N")) if isinstance(ap, dict) and ap.get("N") is not None else None
        if isinstance(n, dict):
            states.update(key for key in n.keys() if key != "Off")
    return sorted(states)


def _walk_acroform_fields(field_list, resolve1, out: list, depth: int = 0) -> None:
    """
    Recursively walk AcroForm field tree, collecting leaf fields.

    The official OSHA package PDFs nest fields inside group nodes (/Kids
    without /T = non-terminal). This recursion ensures all leaf fields are
    captured regardless of nesting depth. Without this, only top-level fields
    are seen — which is fine for simple forms but misses nested groups.

    A node is a leaf if it has a /T key (field name) and no /Kids, OR if it
    has both /T and /Kids (terminal group with value). We emit it as a field
    if it has /FT (field type) — that distinguishes data fields from pure
    container nodes.
    """
    for ref in (field_list or []):
        try:
            f = resolve1(ref)
        except Exception:
            continue
        if not isinstance(f, dict):
            continue

        raw_t = f.get("T")
        kids  = f.get("Kids")
        has_ft = f.get("FT") is not None

        if kids and not has_ft:
            # Pure container node — recurse into children
            _walk_acroform_fields(resolve1(kids), resolve1, out, depth + 1)
            continue

        if raw_t is None:
            # No field name — skip (widget annotation without field dict)
            if kids:
                _walk_acroform_fields(resolve1(kids), resolve1, out, depth + 1)
            continue

        # Leaf field — decode name and emit
        # CRITICAL: use _decode_pdf_str directly, never wrap in str().
        # str(bytes) produces "b'field name'" — a corrupt raw_name that breaks
        # all downstream signature matching in detect_osha_form_types().
        raw_name = _decode_pdf_str(raw_t)

        ftype = _field_type(f)
        if ftype == "button":
            continue

        if _RE_META_JUNK.match(raw_name):
            continue

        tu = f.get("TU")
        label = (_decode_pdf_str(tu).strip() if tu else "") or raw_name
        label = _clean_form_label(label)
        if not label:
            continue

        value = _clean_form_value(f.get("V"))
        rec = {"label": label, "raw_name": raw_name, "type": ftype, "value": value}
        if ftype in ("radio", "choice"):
            rec["options"] = _field_options(f, resolve1)
            if value in ("", "Off"):
                rec["value"] = ""
        elif ftype == "checkbox":
            rec["checked"] = value not in ("", "Off")
            rec["value"] = "Yes" if rec["checked"] else "No"
        out.append(rec)

        # Some terminal groups also have Kids (radio button groups)
        if kids:
            _walk_acroform_fields(resolve1(kids), resolve1, out, depth + 1)


def extract_form_fields(pdf_path: str) -> list[dict]:
    """
    Read filled AcroForm fields as enriched dicts:
        {label, raw_name, type, value, [options], [checked]}
    type ∈ text|radio|checkbox|choice|signature. Pushbuttons (Reset/Submit)
    are dropped structurally. Checkbox value is normalised to Yes/No (+ a
    `checked` bool) so an unchecked box reads as an answered 'No', not blank.

    Fully recurses into nested Kids groups so all fields are captured
    regardless of nesting depth. raw_name is always a clean str — never
    the "b'...'" corruption from str(bytes).

    Returns [] if the PDF has no AcroForm layer (blank/scanned/flattened).
    Never raises — form extraction must not break the pipeline.
    """
    try:
        from pdfminer.pdftypes import resolve1
    except Exception as e:
        log.debug("pdfminer resolve1 unavailable: %s", e)
        return []

    out: list[dict] = []
    try:
        with pdfplumber.open(pdf_path) as pdf:
            catalog = resolve1(pdf.doc.catalog) if pdf.doc else None
            acro = resolve1(catalog.get("AcroForm")) if catalog else None
            if not acro:
                return []
            fields = resolve1(acro.get("Fields")) or []
            _walk_acroform_fields(fields, resolve1, out)

    except Exception as e:
        log.warning("AcroForm extraction failed for %s: %s", pdf_path, e)
        return []

    log.debug("AcroForm: extracted %d leaf fields from %s", len(out), pdf_path)
    return out


# ──────────────────────────────────────────────────────
# OCR availability check
# ──────────────────────────────────────────────────────
def check_ocr_available() -> dict:
    result = {"tesseract": False, "poppler": False, "tesseract_version": None}
    try:
        import pytesseract
        tcmd = os.getenv("TESSERACT_CMD")
        if tcmd:
            pytesseract.pytesseract.tesseract_cmd = tcmd
        version = pytesseract.get_tesseract_version()
        result["tesseract"] = True
        result["tesseract_version"] = str(version)
    except Exception as e:
        log.warning("Tesseract not available: %s", e)

    poppler_path = os.getenv("POPPLER_PATH")
    if poppler_path and os.path.isdir(poppler_path):
        result["poppler"] = True
    elif shutil.which("pdftoppm"):
        result["poppler"] = True
    else:
        log.warning("Poppler (pdftoppm) not found on PATH")
    return result


# ──────────────────────────────────────────────────────
# Classification
# ──────────────────────────────────────────────────────
def classify_pdf(pdf_path: str) -> dict:
    with pdfplumber.open(pdf_path) as pdf:
        page_count = len(pdf.pages)
        pages_with_text = 0
        for page in pdf.pages:
            text = page.extract_text() or ""
            if len(text.strip()) >= PAGE_TEXT_THRESHOLD:
                pages_with_text += 1

    pages_needing_ocr = page_count - pages_with_text
    if pages_with_text == page_count:
        subtype = "digital"
    elif pages_with_text == 0:
        subtype = "scanned"
    else:
        subtype = "mixed"

    log.info("Classified: subtype=%s, pages=%d, text=%d, ocr_needed=%d",
             subtype, page_count, pages_with_text, pages_needing_ocr)
    return {
        "subtype": subtype,
        "page_count": page_count,
        "pages_with_text": pages_with_text,
        "pages_needing_ocr": pages_needing_ocr,
    }


# ──────────────────────────────────────────────────────
# OCR a single page  (scanned pages only — digital never calls this)
# ──────────────────────────────────────────────────────
def ocr_page(pdf_path: str, page_number: int) -> dict:
    import pytesseract
    from pdf2image import convert_from_path

    tcmd = os.getenv("TESSERACT_CMD")
    if tcmd:
        pytesseract.pytesseract.tesseract_cmd = tcmd
    poppler_path = os.getenv("POPPLER_PATH") or None

    images = convert_from_path(
        pdf_path, dpi=OCR_DPI, first_page=page_number,
        last_page=page_number, poppler_path=poppler_path,
    )
    if not images:
        return {"text": "", "confidence": 0.0}

    image = images[0]

    try:
        from PIL import ImageOps
        prepped = ImageOps.autocontrast(ImageOps.grayscale(image), cutoff=1)
    except Exception as e:
        log.debug("OCR preprocessing skipped (%s); using raw image", e)
        prepped = image

    text = pytesseract.image_to_string(prepped)
    try:
        data = pytesseract.image_to_data(prepped, output_type=pytesseract.Output.DICT)
        confs = [int(c) for c in data.get("conf", []) if c not in ("-1", "", None)]
        confidence = round(sum(confs) / len(confs) / 100, 3) if confs else 0.0
    except Exception:
        confidence = 0.0
    return {"text": text.strip(), "confidence": confidence}


# ──────────────────────────────────────────────────────
# Helper: clean a table cell
# ──────────────────────────────────────────────────────
def _clean_cell(c):
    if c is None:
        return ""
    if not isinstance(c, str):
        return c
    return c.strip().replace("\n", " ").replace("\r", " ")


def _clean_table(table):
    return [[_clean_cell(c) for c in row] for row in table]


def _is_empty_row(row):
    return all((c is None or (isinstance(c, str) and not c.strip())) for c in row)


def _score_table(table):
    if not table or len(table) < 2:
        return 0
    non_empty_rows = [r for r in table[1:] if not _is_empty_row(r)]
    if not non_empty_rows:
        return 0
    if not table[0] or len(table[0]) < 2:
        return 0
    return len(non_empty_rows)


# ──────────────────────────────────────────────────────
# Multi-strategy table extraction for ONE page
# ──────────────────────────────────────────────────────
def _extract_tables_best_strategy(page, page_num: int) -> list[dict]:
    best_strategy_name = None
    best_tables_cleaned: list = []
    best_total_rows = 0

    for strategy_name, settings in TABLE_STRATEGIES:
        try:
            if settings is None:
                tables = page.extract_tables()
            else:
                tables = page.extract_tables(table_settings=settings)
        except Exception as e:
            log.debug("Page %d strategy '%s' raised: %s", page_num, strategy_name, e)
            continue

        if not tables:
            continue

        cleaned = []
        total_rows = 0
        for t in tables:
            ct = _clean_table(t)
            score = _score_table(ct)
            if score > 0:
                cleaned.append(ct)
                total_rows += score

        if total_rows > best_total_rows:
            best_strategy_name = strategy_name
            best_tables_cleaned = cleaned
            best_total_rows = total_rows

    if not best_tables_cleaned:
        return []

    out = []
    for t_idx, ct in enumerate(best_tables_cleaned):
        headers = ct[0]
        data_rows = [r for r in ct[1:] if not _is_empty_row(r)]
        out.append({
            "strategy": best_strategy_name,
            "table_index": t_idx,
            "headers": headers,
            "rows": data_rows,
            "row_count": len(data_rows),
        })

    log.debug("Page %d: strategy '%s' produced %d tables with %d total rows",
              page_num, best_strategy_name, len(out), best_total_rows)
    return out


# ──────────────────────────────────────────────────────
# Main extraction: per-page dynamic routing
# ──────────────────────────────────────────────────────
def extract_pdf(pdf_path: str, ocr_enabled: bool = True) -> list[dict]:
    """
    Extract content from a PDF.

    For each page:
      - has text layer → pdfplumber + multi-strategy table extraction
      - no text layer  → OCR

    PLUS: if the PDF is a filled AcroForm, one 'pdf_form_fields' record with
    enriched field dicts is emitted (document-level, not per page).

    Returns a list of records ready for raw_import_data.
    """
    records: list[dict] = []
    strategy_stats: dict = {}

    # ── Filled-form fields (document-level, generic to any AcroForm PDF) ──
    form_fields = extract_form_fields(pdf_path)
    filled = [
        f for f in form_fields
        if (f.get("value") or "").strip()
        and not (f.get("type") == "checkbox" and not f.get("checked"))
    ]
    if form_fields:
        # Count surface-level widgets via fitz — this is the reliable discriminator
        # between Form 300 (217 surface widgets) and Form 300A (25 surface widgets).
        # pdfminer's deep walk returns 300+ for both due to nested AcroForm groups.
        try:
            import fitz as _fitz  # type: ignore
            _fdoc = _fitz.open(pdf_path)
            surface_field_count = sum(1 for _p in _fdoc for _ in (_p.widgets() or []))
            _fdoc.close()
        except Exception as _fitz_err:
            log.warning("fitz surface_field_count failed: %s -- falling back", _fitz_err)
            surface_field_count = len(form_fields)

        records.append({
            "content_type": "pdf_form_fields",
            "payload": {
                "fields": form_fields,
                "filled_count": len(filled),
                "field_count": len(form_fields),
                "surface_field_count": surface_field_count,
                "extraction_method": "acroform",
            },
        })
        log.info("AcroForm: %d fields (%d filled, %d surface widgets)",
                 len(form_fields), len(filled), surface_field_count)

    with pdfplumber.open(pdf_path) as pdf:
        for page_num, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""

            if len(text.strip()) >= PAGE_TEXT_THRESHOLD:
                records.append({
                    "content_type": "pdf_page",
                    "payload": {
                        "page": page_num,
                        "text": text,
                        "char_count": len(text),
                        "extraction_method": "text",
                        "confidence": 1.0,
                    },
                })

                table_results = _extract_tables_best_strategy(page, page_num)
                for tr in table_results:
                    strategy_stats[tr["strategy"]] = strategy_stats.get(tr["strategy"], 0) + 1
                    records.append({
                        "content_type": "pdf_table",
                        "payload": {
                            "page": page_num,
                            "table_index": tr["table_index"],
                            "headers": tr["headers"],
                            "rows": tr["rows"],
                            "row_count": tr["row_count"],
                            "extraction_method": "text",
                            "extraction_strategy": tr["strategy"],
                        },
                    })

            else:
                if ocr_enabled:
                    ocr_result = ocr_page(pdf_path, page_num)
                    records.append({
                        "content_type": "pdf_page",
                        "payload": {
                            "page": page_num,
                            "text": ocr_result["text"],
                            "char_count": len(ocr_result["text"]),
                            "extraction_method": "ocr",
                            "confidence": ocr_result["confidence"],
                        },
                    })
                else:
                    records.append({
                        "content_type": "pdf_page",
                        "payload": {
                            "page": page_num,
                            "text": "",
                            "char_count": 0,
                            "extraction_method": "skipped_no_ocr",
                            "confidence": 0.0,
                        },
                    })

    methods = {}
    for r in records:
        m = r["payload"].get("extraction_method", "?")
        methods[m] = methods.get(m, 0) + 1
    log.info("Extracted %d records (methods: %s)", len(records), methods)
    if strategy_stats:
        log.info("Table extraction strategies used: %s", strategy_stats)

    return records
