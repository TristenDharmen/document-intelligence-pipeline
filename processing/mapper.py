"""
Stage 4 — CFR Mapper (fixed version)

CHANGES from previous version:
  1. Accepts file_row.status == "mapping" (main.py sets this before calling us).
  2. Adds print(..., flush=True) progress markers for direct stdout visibility.
  3. Progress logs every N paragraphs/tables instead of just at the end.
  4. If anything fails mid-mapping, file.status is reset to 'processed' so
     the user can retry — no more files stuck at 'mapping' forever.
  5. Wraps the whole pipeline in try/except with cleanup.

TABLE FIXES (this revision) — all mapper-side, no re-extraction needed:
  A. table_index: re-derived from document order (table_rows arrive ordered
     by row_index). The stored payload table_index was a per-PAGE counter, so
     it was 0 for nearly every table. We ignore it.
  B. table_label: re-derived from the SOURCE PAGE TEXT (where the "Table Z-1"
     caption actually lives) instead of the table's own column headers (where
     it does not).
  C. multi-page stitching: consecutive tables that share the same header
     signature are merged into ONE logical table. Table Z-1, split across ~67
     pages, collapses into a single table with all its rows.
"""
from __future__ import annotations

import logging
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy.orm import Session

from db.models import (
    File,
    ProcessingLog,
    RawImportData,
    Regulation,
    RegulationParagraph,
    RegulationTable,
)

log = logging.getLogger("uploader")


def _p(msg: str) -> None:
    """Visible stdout progress marker — bypasses logging buffer issues."""
    print(f"[mapper] {msg}", flush=True)


# ───────────────────────────────────────────────────────────────────────────
# Regex patterns (unchanged)
# ───────────────────────────────────────────────────────────────────────────
RE_CFR_CITATION = re.compile(
    r"\b(\d{1,3})\s*CFR\s*(\d+)\.(\d+[a-zA-Z]?)", re.IGNORECASE,
)
RE_SUBTITLE = re.compile(r"Subtitle\s+([A-Z])\s*[—\-–]\s*([^\n]+?)(?=\n|$)")
RE_CHAPTER = re.compile(r"Chapter\s+([IVXLCDM]+|\d+)\s*[—\-–]\s*([^\n]+?)(?=\n|$)")
RE_DATE_SLASH = re.compile(r"as of\s+(\d{1,2}/\d{1,2}/\d{2,4})", re.IGNORECASE)
RE_DATE_TEXT = re.compile(
    r"\((January|February|March|April|May|June|July|August|"
    r"September|October|November|December)\s+(\d{1,2}),\s+(\d{4})\)",
    re.IGNORECASE,
)
RE_DATE_ISO = re.compile(r"[Ee]ffective[:\s]+(\d{4}-\d{2}-\d{2})")
RE_PARA_MARKER = re.compile(
    r"^\s*(\([a-z0-9]+\)(?:\([a-z0-9]+\))*)\s*", re.MULTILINE,
)
RE_HEADER_PARAGRAPH = re.compile(
    r"\b\d+\s*CFR\s*\d+\.\d+([a-zA-Z]?)((?:\([a-z0-9]+\))+)", re.IGNORECASE,
)
RE_TABLE_LABEL = re.compile(r"\bTABLE\s+([A-Z]?-?\d+[A-Z]?)\b", re.IGNORECASE)

AGENCIES = [
    ("OSHA", ["Occupational Safety and Health Administration", "OSHA"]),
    ("FDA", ["Food and Drug Administration", "FDA"]),
    ("EPA", ["Environmental Protection Agency", "EPA"]),
    ("DOT", ["Department of Transportation", "DOT"]),
    ("FMCSA", ["Federal Motor Carrier Safety Administration", "FMCSA"]),
    ("FAA", ["Federal Aviation Administration", "FAA"]),
    ("SEC", ["Securities and Exchange Commission", "SEC"]),
    ("FTC", ["Federal Trade Commission", "FTC"]),
    ("FCC", ["Federal Communications Commission", "FCC"]),
    ("USDA", ["Department of Agriculture", "USDA"]),
    ("CDC", ["Centers for Disease Control", "CDC"]),
    ("NIH", ["National Institutes of Health", "NIH"]),
    ("DOL", ["Department of Labor", "DOL"]),
]
MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
    "december": 12,
}


# ───────────────────────────────────────────────────────────────────────────
# Result container
# ───────────────────────────────────────────────────────────────────────────
@dataclass
class MappingResult:
    regulation_id: str | None = None
    section_number: str | None = None
    section_title: str | None = None
    agency: str | None = None
    cfr_title: str | None = None
    cfr_part: str | None = None
    effective_date: date | None = None
    paragraph_count: int = 0
    table_count: int = 0
    total_pages: int = 0
    confidence: str = "needs_review"
    notes: list[str] = field(default_factory=list)

    def add_note(self, msg: str) -> None:
        self.notes.append(msg)
        _p(f"   note: {msg}")


# ───────────────────────────────────────────────────────────────────────────
# Detectors (unchanged from working version)
# ───────────────────────────────────────────────────────────────────────────
def detect_section(text):
    m = RE_CFR_CITATION.search(text)
    if not m:
        return None, None, None
    return m.group(1), m.group(2), f"{m.group(2)}.{m.group(3)}"


def detect_title(text, section_number):
    if not text:
        return None
    boilerplate_starts = (
        "Title ", "Subtitle ", "Chapter ", "Part ", "Authority", "Source",
        "29 CFR", "This content is",
    )
    for raw_line in text.splitlines()[:30]:
        line = raw_line.strip().rstrip(".")
        if not line or len(line) > 120 or len(line) < 4:
            continue
        if line.startswith(boilerplate_starts):
            continue
        if section_number and section_number in line:
            continue
        if RE_CFR_CITATION.search(line):
            continue
        if any(ch.isalpha() for ch in line):
            return line
    return None


def detect_agency(text, source_url):
    haystack_parts = []
    if source_url:
        haystack_parts.append(source_url.lower())
    haystack_parts.append(text[:5000].lower())
    haystack = " ".join(haystack_parts)
    for code, keywords in AGENCIES:
        for kw in keywords:
            if kw.lower() in haystack:
                return code
    return None


def detect_chapter_subtitle(text):
    chapter = None
    subtitle = None
    m = RE_CHAPTER.search(text)
    if m:
        chapter = f"Chapter {m.group(1).strip()}—{m.group(2).strip()}"
    m = RE_SUBTITLE.search(text)
    if m:
        subtitle = f"Subtitle {m.group(1).strip()}—{m.group(2).strip()}"
    return chapter, subtitle


def detect_effective_date(text):
    m = RE_DATE_SLASH.search(text)
    if m:
        for fmt in ("%m/%d/%Y", "%m/%d/%y"):
            try:
                return datetime.strptime(m.group(1), fmt).date()
            except ValueError:
                continue
    m = RE_DATE_TEXT.search(text)
    if m:
        month_name, day, year = m.group(1).lower(), int(m.group(2)), int(m.group(3))
        if month_name in MONTHS:
            try:
                return date(year, MONTHS[month_name], day)
            except ValueError:
                pass
    m = RE_DATE_ISO.search(text)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            pass
    return None


def extract_paragraphs(pages, section_number):
    results = []
    for page_obj in pages:
        page_num = page_obj.get("page")
        text = page_obj.get("text") or ""
        if not text.strip():
            continue
        markers = list(RE_PARA_MARKER.finditer(text))
        if not markers:
            m = RE_HEADER_PARAGRAPH.search(text[:300])
            if m and section_number:
                results.append({
                    "paragraph_id": f"{section_number}{m.group(2)}",
                    "text": text.strip()[:5000],
                    "page": page_num,
                    "char_count": len(text),
                    "depth": m.group(2).count("("),
                })
            continue
        for i, m in enumerate(markers):
            marker = m.group(1)
            start = m.end()
            end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
            body = text[start:end].strip()
            if not body:
                continue
            paragraph_id = (
                f"{section_number}{marker}" if section_number else marker
            )
            results.append({
                "paragraph_id": paragraph_id,
                "text": body[:5000],
                "page": page_num,
                "char_count": len(body),
                "depth": marker.count("("),
            })
    return results


# ═══════════════════════════════════════════════════════════════════════════
# Table mapping — GENERIC CORE + PLUGGABLE TYPE-HANDLER REGISTRY
# ═══════════════════════════════════════════════════════════════════════════
# Design goals (why this is structured the way it is):
#
#   * The CORE makes NO assumptions about any document's table schema. It works
#     for OSHA, EPA, FDA, DOT, or an arbitrary CFR part. It only does things
#     that are true for *every* eCFR export: assign a document-order index,
#     read a "Table N" label from page text if one exists, strip the generic
#     eCFR running-header boilerplate, and conservatively stitch continuation
#     pages when there is real evidence they belong together.
#
#   * SCHEMA-SPECIFIC behaviour lives in TYPE HANDLERS, registered in
#     TYPE_HANDLERS. A handler recognises a family of tables (e.g. chemical
#     exposure-limit tables, by CAS number), and supplies: row cleaning,
#     canonical column names, and a content-based stitch key. CAS is just the
#     first registered handler — add EPA/FDA/etc. by appending to the registry,
#     with zero changes to the core.
#
#   * If NO handler matches a table, the core falls back to generic header /
#     label stitching and preserves the rows as-is (minus boilerplate). It
#     never fabricates a label or guess-deletes data it doesn't understand.
# ═══════════════════════════════════════════════════════════════════════════


def _normalize_header_sig(headers):
    """Canonical signature of a header row for generic header-based stitching."""
    return tuple(
        re.sub(r"\s+", " ", str(h).strip().lower())
        for h in (headers or [])
    )


def _detect_label_from_text(page_text):
    """
    Find a table's label from a real HEADING line in the page text, e.g.
    'TABLE Z-1-LIMITS FOR AIR CONTAMINANTS' -> 'Table Z-1'.

    Critically, this matches only an uppercase 'TABLE' heading, NOT mixed-case
    inline references like 'see Table Z-2' that appear in footnotes. In eCFR
    docs the heading is set in caps ('TABLE Z-1') and appears once, on the
    table's first page; footnotes cite other tables in title case ('Table
    Z-2'). Matching the caps heading avoids mislabeling Z-1 continuation pages
    as Z-2 just because a footnote mentions Z-2. Continuation pages have no
    heading, so they return None and the stitch propagates the started label.

    Generic across CFR docs: any 'TABLE <id>' caps heading is recognised.
    """
    if not page_text:
        return None
    for line in page_text.splitlines():
        s = line.strip()
        if not s:
            continue
        # Heading line begins with caps TABLE (allow a leading number/section).
        m = re.match(r"^TABLE\s+([A-Z]?-?\d+[A-Z]?)\b", s)
        if m:
            return f"Table {m.group(1).upper()}"
    return None


# ── Generic eCFR boilerplate stripping ──────────────────────────────────────
# Every eCFR export carries a running page header like:
#   "29 CFR 1910.1000 (up to date as of 5/21/2026)"
#   "29 CFR 1910.1000 (May 21, 2026)"
# pdfplumber fragments this across a varying number of cells and frequently
# captures it as a table's first ("header") row. A row is boilerplate if its
# joined text contains a CFR citation AND a freshness marker (an 'up to date'
# phrase or a date). Real data rows never match this, so stripping is safe
# and generic to ALL CFR documents — not OSHA-specific.
RE_ECFR_FRESHNESS = re.compile(
    r"(up\s*to\s*date|\b\d{1,2}/\d{1,2}/\d{2,4}\b|"
    r"\b(?:January|February|March|April|May|June|July|August|September|"
    r"October|November|December)\s+\d{1,2},\s*\d{4})",
    re.IGNORECASE,
)


def _row_text(cells):
    """Join a row's cells into one whitespace-normalised string."""
    return re.sub(r"\s+", " ", " ".join(str(c) for c in cells if c)).strip()


def _is_ecfr_boilerplate(cells):
    """True if this row is the eCFR running-header (citation + freshness)."""
    blob = _row_text(cells)
    if not blob:
        return False
    return bool(RE_CFR_CITATION.search(blob) and RE_ECFR_FRESHNESS.search(blob))


def _strip_boilerplate(rows):
    """Drop eCFR running-header rows. Generic; applied to every table."""
    return [r for r in rows if not _is_ecfr_boilerplate(r)]


# ═══════════════════════════════════════════════════════════════════════════
# Type-handler registry
# ═══════════════════════════════════════════════════════════════════════════
# A handler is any object exposing:
#   .name                              -> str, for logging
#   .detect(headers, rows)             -> bool, does this table START one of mine?
#                                          (deliberately strict — needs enough
#                                          rows to be confident)
#   .columns()                         -> list[str], canonical header names
#   .clean(rows)                       -> list[list], filtered/reconstructed rows
#   .can_continue(headers, rows)       -> bool, does a (possibly short) tail
#                                          page extend an already-open table of
#                                          this type? (lenient — one row is ok)
# The core treats handlers as opaque plugins and never inspects their internals.


class CASChemicalHandler:
    """
    Handler for chemical exposure-limit tables (OSHA Z-tables, and any CFR
    table keyed by CAS Registry Number). Recognises tables by the presence of
    CAS numbers, reconstructs clean Substance/CAS/ppm/mg-m3/Skin rows by
    anchoring on the CAS cell, and provides a constant stitch key so the table
    merges across pages despite unstable extracted headers.

    This is a PLUGIN: removing it from TYPE_HANDLERS disables all CAS-specific
    behaviour and the core still maps these tables generically (just without
    the typed column reconstruction).
    """

    name = "cas_chemical"

    # CAS Registry Number: 2-7 digits / 2 digits / 1 digit, e.g. 75-07-0.
    RE_CAS = re.compile(r"\b\d{2,7}-\d{2}-\d\b")
    COLUMNS = ["Substance", "CAS No.", "ppm", "mg/m3", "Skin"]
    MIN_ROWS = 3          # rows needed to START a table (avoids stray matches)

    def _cas_index(self, cells):
        for i, c in enumerate(cells):
            if c and self.RE_CAS.search(str(c)):
                return i
        return -1

    def _reconstruct(self, cells):
        ci = self._cas_index(cells)
        if ci < 0:
            return None
        cas = self.RE_CAS.search(str(cells[ci])).group(0)
        substance = " ".join(
            str(c).strip() for c in cells[:ci] if c and str(c).strip()
        ).strip()
        tail = [str(c).strip() for c in cells[ci + 1:]]
        skin = "X" if any(t.upper() == "X" for t in tail) else ""
        vals = [t for t in tail if t.upper() != "X"]
        ppm = vals[0] if len(vals) > 0 else ""
        mgm3 = vals[1] if len(vals) > 1 else ""
        return [substance, cas, ppm, mgm3, skin]

    def clean(self, rows):
        out = []
        for r in rows:
            rec = self._reconstruct(r)
            if rec and rec[0]:        # require a substance name
                out.append(rec)
        return out

    def columns(self):
        return list(self.COLUMNS)

    def detect(self, headers, rows):
        return len(self.clean(rows)) >= self.MIN_ROWS

    def can_continue(self, headers, rows):
        # A continuation page need only contribute one CAS row.
        return len(self.clean(rows)) >= 1


class ExposureNoCASHandler:
    """
    Structural handler for exposure-limit tables that have NO CAS column —
    e.g. OSHA Table Z-2 (8-hr TWA / ceiling / peak) and Table Z-3 (mineral
    dusts, mppcf / mg-m3). These cannot be CAS-anchored, and their extracted
    cells are badly fragmented, so this handler does NOT claim to clean them.

    Its ONLY job is to STITCH the page-fragments into one logical table and
    let the heading label attach — turning 3 mislabeled fragments into one
    correctly-labelled table. It declares low_confidence=True so the table is
    flagged for review rather than trusted as clean.

    It recognises these tables by structure, generically: rows that pair a
    text label (substance/dust name) with a concentration-style value
    (ppm / mg/m3 / ug/m3 / mppcf / a bare number), and crucially WITHOUT a CAS
    number (so it never competes with CASChemicalHandler or eats prose).
    """

    name = "exposure_no_cas"
    low_confidence = True          # tables from this handler are review-flagged

    RE_CAS = re.compile(r"\b\d{2,7}-\d{2}-\d\b")
    RE_CONC = re.compile(
        r"\b\d+(\.\d+)?\s*(ppm|mg/?m3|µg/?m3|ug/?m3|mppcf|minutes?|mg/10m3)\b",
        re.IGNORECASE,
    )
    # Words that signal this is one of these exposure tables (not arbitrary).
    RE_STRUCT = re.compile(
        r"(8-?hour|time\s*weighted|ceiling|mppcf|respirable|total dust|"
        r"acceptable|maximum peak)",
        re.IGNORECASE,
    )
    COLUMNS = ["Substance", "Value 1", "Value 2", "Value 3", "Notes"]
    MIN_ROWS = 4          # need a clear run of structured rows to START

    def _is_data_row(self, cells):
        blob = " ".join(str(c) for c in cells if c)
        if self.RE_CAS.search(blob):
            return False                      # CAS rows belong to the CAS handler
        has_text = any(
            c and re.search(r"[A-Za-z]", str(c)) and len(str(c).strip()) > 2
            for c in cells
        )
        has_value = bool(self.RE_CONC.search(blob)) or any(
            re.fullmatch(r"\(?[Cc]?\)?\s*\d+(\.\d+)?[a-z]?", str(c).strip())
            for c in cells if c
        )
        return has_text and has_value

    def _structured_rows(self, rows):
        return [r for r in rows if self._is_data_row(r)]

    def clean(self, rows):
        # Preserve row content as-extracted (NOT faking clean columns). Drop
        # only empty rows; keep everything else so no data is lost.
        out = []
        for r in self._structured_rows(rows):
            cells = [str(c).strip() for c in r if c and str(c).strip()]
            if cells:
                out.append(cells)
        return out

    def columns(self):
        return list(self.COLUMNS)

    def detect(self, headers, rows):
        # STRICTLY defer to the CAS handler: if a table has enough CAS rows to
        # be a chemical table, it is NOT ours. This prevents stealing Z-1.
        if len([r for r in rows if self.RE_CAS.search(" ".join(str(c) for c in r if c))]) >= CASChemicalHandler.MIN_ROWS:
            return False
        struct = self._structured_rows(rows)
        blob = " ".join(str(c) for r in rows for c in r if c)
        return len(struct) >= self.MIN_ROWS and bool(self.RE_STRUCT.search(blob))

    def can_continue(self, headers, rows):
        # Do not continue across a page that is really a CAS chemical page.
        if len([r for r in rows if self.RE_CAS.search(" ".join(str(c) for c in r if c))]) >= CASChemicalHandler.MIN_ROWS:
            return False
        return len(self._structured_rows(rows)) >= 1


# The registry. Order matters: first matching handler wins — CAS first, so
# chemical tables are cleaned; the no-CAS exposure handler only catches what
# CAS leaves behind (Z-2/Z-3). Append new families here (EpaWasteCodeHandler…).
TYPE_HANDLERS = [
    CASChemicalHandler(),
    ExposureNoCASHandler(),
]


def _match_handler(headers, rows):
    """Return the first registered handler that claims this table, else None."""
    for h in TYPE_HANDLERS:
        try:
            if h.detect(headers, rows):
                return h
        except Exception as e:               # a buggy plugin must not break core
            log.debug("handler %s.detect raised: %s", h.name, e)
    return None


# ═══════════════════════════════════════════════════════════════════════════
# Core: build physical tables, then stitch
# ═══════════════════════════════════════════════════════════════════════════
def build_physical_tables(table_rows, page_text_by_num):
    """
    Build physical-table dicts in document order. Generic for all CFR docs:

      - table_index: document-order sequence (table_rows are ordered by
        row_index, so seq == true position). The stored per-page payload index
        was 0 almost everywhere, so we ignore it.
      - boilerplate: eCFR running-header rows stripped from every table.
      - table_label: read from page text if present, else None (never faked).

    Handler matching is deliberately NOT done here — it happens during
    stitching, where "start a typed table" (needs enough rows) can be told
    apart from "continue an open one" (a short tail page is enough).
    """
    physical = []
    for seq, r in enumerate(table_rows):
        payload = r.payload or {}
        raw_rows = payload.get("rows") or []
        headers = payload.get("headers") or []
        page = payload.get("page")

        rows = _strip_boilerplate(raw_rows)        # generic de-noise
        header_is_boiler = _is_ecfr_boilerplate(headers)
        clean_headers = [] if header_is_boiler else headers

        label = _detect_label_from_text(page_text_by_num.get(page, ""))

        physical.append({
            "table_index": seq,
            "headers": clean_headers,
            "rows": rows,
            "page": page,
            "row_count": payload.get("row_count", len(rows)),
            "table_label": label,
            "caption": payload.get("caption"),
            "strategy": payload.get("extraction_strategy"),
        })
    return physical


def stitch_tables(physical):
    """
    Merge consecutive physical tables into logical tables.

    Per table, in priority order:

      1. CONTINUE an open typed run: if the previous logical table was claimed
         by a handler and that handler's can_continue() accepts this page
         (a short tail page with even one row qualifies), append its cleaned
         rows. Content-based — survives unstable extracted headers.

      2. START a typed table: if a registered handler detect()s this table
         (needs enough rows to be confident), open a new typed table using the
         handler's canonical columns and cleaned rows.

      3. GENERIC untyped: merge only on real evidence — a shared non-empty
         header signature or a shared detected label. With neither, keep the
         table separate rather than risk a wrong merge. Rows preserved as-is.

    A run always breaks when two tables carry different *known* labels, so
    distinctly-labelled tables (Z-1 vs Z-2) never fuse.
    """
    logical = []
    for pt in physical:
        prev = logical[-1] if logical else None
        labels_differ = bool(
            prev and prev.get("table_label") and pt["table_label"]
            and prev["table_label"] != pt["table_label"]
        )

        # ── 1. Continue an open typed run ────────────────────────────────
        if (
            prev and prev.get("_handler_obj") is not None
            and not labels_differ
            and prev["_handler_obj"].can_continue(pt["headers"], pt["rows"])
        ):
            h = prev["_handler_obj"]
            prev["rows"].extend(h.clean(pt["rows"]))
            prev["page_end"] = pt["page"] or prev["page_end"]
            prev["_merged"] += 1
            if not prev["table_label"] and pt["table_label"]:
                prev["table_label"] = pt["table_label"]
            continue

        # ── 2. Start a typed table ───────────────────────────────────────
        handler = _match_handler(pt["headers"], pt["rows"])
        if handler is not None:
            logical.append({
                "_handler_obj": handler,
                "_handler_name": handler.name,
                "_low_conf": getattr(handler, "low_confidence", False),
                "_sig": None,
                "_merged": 1,
                "headers": handler.columns(),
                "rows": list(handler.clean(pt["rows"])),
                "page_start": pt["page"],
                "page_end": pt["page"],
                "table_label": pt["table_label"],
                "caption": pt["caption"],
            })
            continue

        # ── 3. Generic untyped path ──────────────────────────────────────
        sig = _normalize_header_sig(pt["headers"])
        mergeable = bool(
            prev and prev.get("_handler_obj") is None
            and not labels_differ
            and (
                (any(sig) and prev.get("_sig") == sig)
                or (
                    pt["table_label"]
                    and prev.get("table_label") == pt["table_label"]
                )
            )
        )
        if mergeable:
            prev["rows"].extend(pt["rows"])
            prev["page_end"] = pt["page"] or prev["page_end"]
            prev["_merged"] += 1
        else:
            logical.append({
                "_handler_obj": None,
                "_handler_name": None,
                "_sig": sig,
                "_merged": 1,
                "headers": pt["headers"],
                "rows": list(pt["rows"]),
                "page_start": pt["page"],
                "page_end": pt["page"],
                "table_label": pt["table_label"],
                "caption": pt["caption"],
            })

    # ── Fill-only label propagation ─────────────────────────────────────
    # Carry a detected heading label forward to later tables that have no
    # label of their own, until a NEW heading appears. This labels the Z-2/Z-3
    # continuation chunks. It is FILL-ONLY: a table that already has its own
    # detected label is never overwritten, so a missed heading degrades to
    # "unlabeled", never to "confidently wrong".
    current_label = None
    for lt in logical:
        if lt["table_label"]:
            current_label = lt["table_label"]      # a real heading: adopt + carry
        elif current_label and lt["_handler_obj"] is None:
            # untyped, unlabeled continuation -> inherit (do not invent)
            lt["table_label"] = current_label
            lt["_label_inherited"] = True

    # ── Finalise: sequential index, page-span caption, JUNK FLAG ────────
    # A table is FLAGGED (not deleted) as needs-review when it has no label,
    # no type handler claimed it, and its header is pure eCFR boilerplate or
    # empty — i.e. it is almost certainly front-matter prose misread as a
    # table. The rows are still emitted; the flag goes in the caption as a
    # structured prefix so NOTHING is lost and no DB migration is needed.
    out = []
    for i, lt in enumerate(logical):
        label = lt["table_label"]          # may be inherited, never fabricated
        rows = lt["rows"]

        header_blob = _row_text(lt["headers"])
        # Front-matter prose (Authority/Source/Title blocks) gets misread as a
        # table: untyped, unlabeled, and its rows are mostly CFR-prose lines
        # rather than data. Detect by the FRACTION of rows that look like prose
        # (contain a CFR citation or Authority/Source keywords) — generic, not
        # keyed to any specific document.
        def _is_prose_row(r):
            blob = _row_text(r)
            return bool(
                RE_CFR_CITATION.search(blob)
                or re.search(r"\b(Authority|Source|Subtitle|Chapter|U\.S\.C\.|"
                             r"Secretary of Labor|FR \d)\b", blob, re.IGNORECASE)
            )
        prose_frac = (
            sum(1 for r in rows if _is_prose_row(r)) / len(rows)
            if rows else 0.0
        )
        is_junk = (
            not label
            and lt["_handler_obj"] is None
            and (
                not header_blob
                or _is_ecfr_boilerplate(lt["headers"])
                or prose_frac >= 0.5     # majority CFR-prose -> front-matter
            )
        )

        caption = lt["caption"]
        if not caption and label:
            if (
                lt["page_start"] and lt["page_end"]
                and lt["page_end"] != lt["page_start"]
            ):
                caption = f"{label} (pages {lt['page_start']}-{lt['page_end']})"
            else:
                caption = label
        if is_junk:
            # Flag, don't delete. Queries select WHERE caption NOT LIKE '[REVIEW]%'.
            caption = "[REVIEW] front-matter/boilerplate misread as table"

        # Low-confidence typed tables (e.g. Z-2/Z-3 via ExposureNoCASHandler):
        # stitched + labelled, but cells are NOT cleanly reconstructable from
        # this extraction, so mark for review while KEEPING all rows.
        low_conf = lt.get("_low_conf", False)
        needs_review = is_junk or low_conf
        if low_conf and not is_junk:
            tag = "[REVIEW] stitched; columns need verification"
            caption = f"{tag} — {caption}" if caption else tag

        out.append({
            "table_index": i,
            "headers": lt["headers"],
            "rows": rows,
            "page": lt["page_start"],
            "row_count": len(rows),
            "table_label": label,
            "caption": caption,
            "needs_review": needs_review,
            "label_inherited": lt.get("_label_inherited", False),
            "_merged_from": lt["_merged"],
            "_handler": lt["_handler_name"],
        })
    return out


def score_confidence(result):
    if not result.section_number:
        return "needs_review"
    if (
        result.section_title
        and result.agency
        and result.paragraph_count >= 1
    ):
        return "high"
    if result.section_title or result.agency:
        return "medium"
    return "low"


def _log_step(db, file_id, stage, status, message, details=None):
    entry = ProcessingLog(
        file_id=file_id, stage=stage, status=status,
        message=message, details=details,
    )
    db.add(entry)
    db.flush()


# ───────────────────────────────────────────────────────────────────────────
# Main entry point — REWRITTEN with robust error handling
# ───────────────────────────────────────────────────────────────────────────
def map_file(db: Session, file_id: str) -> MappingResult:
    """
    Map a processed CFR PDF into regulations/paragraphs/tables.

    Robust against being called with file.status='mapping' (which is what
    main.py sets before calling us). On any error, resets status to
    'processed' so the user can retry.
    """
    _p(f"START map_file file_id={file_id}")

    # ── 1. Load file row ────────────────────────────────────────────────
    file_row = db.query(File).filter(File.file_id == file_id).one_or_none()
    if not file_row:
        raise ValueError(f"file_id {file_id} not found")

    # Accept 'mapping' (main.py just set it) AND the original valid states.
    valid_statuses = ("processed", "mapped", "needs_review", "mapping")
    if file_row.status not in valid_statuses:
        raise ValueError(
            f"file_id {file_id} has status '{file_row.status}'; "
            f"must be one of {valid_statuses} to map."
        )

    _p(f"   file loaded: {file_row.filename} (status={file_row.status})")
    log.info("🗂  Mapping file_id=%s (%s)", file_id, file_row.filename)
    _log_step(
        db, file_id, "map_start", "started",
        f"Mapping {file_row.filename}", None,
    )

    try:
        # ── 2. Idempotency: clear any prior mapping ─────────────────────
        existing = (
            db.query(Regulation)
            .filter(Regulation.file_id == file_id)
            .one_or_none()
        )
        if existing:
            _p(f"   clearing prior mapping (regulation_id={existing.regulation_id})")
            db.delete(existing)
            db.flush()
            _log_step(
                db, file_id, "map_clear", "success",
                "Cleared previous mapping for re-mapping", None,
            )

        # ── 3. Pull raw_import_data rows ────────────────────────────────
        _p("   loading raw_import_data rows...")
        raw_rows = (
            db.query(RawImportData)
            .filter(RawImportData.file_id == file_id)
            .order_by(RawImportData.row_index)
            .all()
        )
        page_rows = [r for r in raw_rows if r.content_type == "pdf_page"]
        table_rows = [r for r in raw_rows if r.content_type == "pdf_table"]

        if not page_rows:
            _log_step(
                db, file_id, "map_load", "failed",
                "No pdf_page rows in raw_import_data — nothing to map", None,
            )
            file_row.status = "needs_review"
            file_row.error_message = "Stage 4: no extracted pages to map from"
            db.commit()
            raise ValueError("No pdf_page rows in raw_import_data for this file")

        pages = [r.payload for r in page_rows if r.payload]
        _p(f"   loaded {len(pages)} pages + {len(table_rows)} tables")
        _log_step(
            db, file_id, "map_load", "success",
            f"Loaded {len(pages)} pages and {len(table_rows)} tables",
            {"pages": len(pages), "tables": len(table_rows)},
        )

        # ── 4. Build head text for top-level detection ──────────────────
        head_text = "\n".join((p.get("text") or "") for p in pages[:3])
        _p(f"   head_text len={len(head_text)} chars")

        # ── 5. Detect document-level fields ─────────────────────────────
        _p("   running detectors...")
        result = MappingResult(total_pages=len(pages))

        cfr_title, cfr_part, section_number = detect_section(head_text)
        result.cfr_title = cfr_title
        result.cfr_part = cfr_part
        result.section_number = section_number
        if section_number:
            result.add_note(f"Section: {cfr_title} CFR {section_number}")
        else:
            result.add_note("Section NOT detected — flagging needs_review")

        result.section_title = detect_title(head_text, section_number)
        if result.section_title:
            result.add_note(f"Title: '{result.section_title}'")

        result.agency = detect_agency(head_text, file_row.source_url)
        if result.agency:
            result.add_note(f"Agency: {result.agency}")

        chapter, subtitle = detect_chapter_subtitle(head_text)
        result.effective_date = detect_effective_date(head_text)
        if result.effective_date:
            result.add_note(f"Effective: {result.effective_date.isoformat()}")

        _log_step(
            db, file_id, "map_detect", "success",
            "Detected document-level fields",
            {
                "section_number": result.section_number,
                "section_title": result.section_title,
                "agency": result.agency,
                "cfr_title": result.cfr_title,
                "effective_date": (
                    result.effective_date.isoformat()
                    if result.effective_date else None
                ),
            },
        )

        # ── 6. Insert regulation row ────────────────────────────────────
        _p("   inserting regulation row...")
        regulation = Regulation(
            file_id=file_id,
            cfr_title=cfr_title,
            cfr_part=cfr_part,
            section_number=section_number,
            section_title=result.section_title,
            agency=result.agency,
            chapter=chapter,
            subtitle=subtitle,
            effective_date=result.effective_date,
            source_url=file_row.source_url,
            total_pages=len(pages),
            total_paragraphs=0,
            total_tables=0,
            mapping_confidence="needs_review",
            mapping_notes=None,
        )
        db.add(regulation)
        db.flush()
        result.regulation_id = str(regulation.regulation_id)
        _p(f"   regulation_id={result.regulation_id}")

        # ── 7. Insert paragraphs (with progress every 50) ───────────────
        _p("   extracting paragraphs...")
        paragraphs_data = extract_paragraphs(pages, section_number)
        _p(f"   found {len(paragraphs_data)} paragraphs — inserting...")
        for i, p in enumerate(paragraphs_data, 1):
            db.add(RegulationParagraph(
                regulation_id=regulation.regulation_id,
                file_id=file_id,
                paragraph_id=p["paragraph_id"],
                text=p["text"],
                page=p["page"],
                char_count=p["char_count"],
                depth=p["depth"],
            ))
            if i % 50 == 0:
                _p(f"      ...{i}/{len(paragraphs_data)} paragraphs queued")
        result.paragraph_count = len(paragraphs_data)
        _p(f"   ✓ {result.paragraph_count} paragraphs queued")
        _log_step(
            db, file_id, "map_paragraphs", "success",
            f"Inserted {result.paragraph_count} paragraphs",
            {"count": result.paragraph_count},
        )

        # ── 8. Map + STITCH tables, then insert ─────────────────────────
        # Build a {page_number: page_text} lookup so labels can be read from
        # the page text where the caption actually lives.
        page_text_by_num = {
            p.get("page"): (p.get("text") or "") for p in pages
        }
        _p("   building physical tables (fixing index + labels)...")
        physical_tables = build_physical_tables(table_rows, page_text_by_num)
        _p(f"   {len(physical_tables)} physical tables")
        tables_data = stitch_tables(physical_tables)
        _p(
            f"   stitched {len(physical_tables)} physical "
            f"-> {len(tables_data)} logical tables"
        )
        _p(f"   inserting {len(tables_data)} tables...")
        for i, t in enumerate(tables_data, 1):
            db.add(RegulationTable(
                regulation_id=regulation.regulation_id,
                file_id=file_id,
                table_index=t["table_index"],
                headers=t["headers"],
                rows=t["rows"],
                page=t["page"],
                row_count=t["row_count"],
                table_label=t["table_label"],
                caption=t["caption"],
            ))
            merged = t.get("_merged_from", 1)
            note = f" (merged from {merged} pages)" if merged > 1 else ""
            _p(
                f"      table {t['table_index']}: "
                f"label={t['table_label']} handler={t.get('_handler')} "
                f"page={t['page']} rows={t['row_count']}{note}"
            )
        result.table_count = len(tables_data)
        _p(f"   ✓ {result.table_count} tables queued")
        _log_step(
            db, file_id, "map_tables", "success",
            f"Inserted {result.table_count} logical tables "
            f"(from {len(physical_tables)} physical)",
            {
                "logical": result.table_count,
                "physical": len(physical_tables),
            },
        )

        # ── 9. Finalise + set file status ───────────────────────────────
        result.confidence = score_confidence(result)
        regulation.total_paragraphs = result.paragraph_count
        regulation.total_tables = result.table_count
        regulation.mapping_confidence = result.confidence
        regulation.mapping_notes = (
            "\n".join(result.notes) if result.notes else None
        )
        regulation.updated_at = datetime.utcnow()

        if result.confidence == "needs_review":
            file_row.status = "needs_review"
            file_row.error_message = "Stage 4: could not detect section number"
        else:
            file_row.status = "mapped"
            file_row.error_message = None

        _log_step(
            db, file_id, "map_complete", "success",
            f"Mapping finished (confidence: {result.confidence})",
            {
                "regulation_id": result.regulation_id,
                "paragraph_count": result.paragraph_count,
                "table_count": result.table_count,
                "confidence": result.confidence,
            },
        )

        _p("   committing to DB...")
        db.commit()
        _p(
            f"✓ DONE map_file file_id={file_id} "
            f"({result.paragraph_count} paras, "
            f"{result.table_count} tables, {result.confidence})"
        )
        log.info(
            "✅ Mapped file_id=%s — regulation_id=%s",
            file_id, result.regulation_id,
        )
        return result

    except Exception as e:
        # ── ANY error: reset status so user can retry, then re-raise ────
        _p(f"❌ ERROR in map_file: {e!r}")
        log.exception("Mapper crashed for file_id=%s", file_id)
        try:
            db.rollback()
            # Re-fetch file row from a clean session state
            fresh = db.query(File).filter(File.file_id == file_id).first()
            if fresh and fresh.status == "mapping":
                fresh.status = "processed"
                fresh.error_message = f"Stage 4 failed: {str(e)[:400]}"
                db.add(ProcessingLog(
                    file_id=file_id, stage="map_error", status="failed",
                    message=str(e)[:500],
                ))
                db.commit()
                _p(f"   status reset to 'processed' for retry")
        except Exception as cleanup_err:
            _p(f"   cleanup also failed: {cleanup_err!r}")
        raise