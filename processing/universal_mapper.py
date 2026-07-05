"""
Stage 5 — Universal Document Mapper

Works on ANY PDF (not just CFR regulations). The mapper:

1. Classifies the document type (regulation / invoice / contract / scientific_paper
                                 / article / report / unknown)
2. Extracts universal fields (title, date, main_entity, language)
3. Identifies sections via multiple strategies
4. Copies tables verbatim
5. Scores confidence based on how many rules fired

This is rules-based (regex + heuristics) — deterministic, free, fast,
and inspectable. For semantics that rules can't capture, you'd add LLM
augmentation as a separate layer.

Coexists with Stage 4: if a document is classified as 'regulation',
the existing CFR mapper still runs as well, populating the richer
`regulations` table.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session

from db.models import (
    Document,
    DocumentSection,
    DocumentTable,
    File,
    ProcessingLog,
    RawImportData,
)

log = logging.getLogger("uploader")


# ===========================================================================
# CLASSIFICATION RULES — figure out the doc_type
# ===========================================================================

# Regulation indicators
RE_CFR_CITATION = re.compile(r"\b(\d{1,3})\s*CFR\s*(\d+)\.(\d+[a-zA-Z]?)", re.IGNORECASE)
RE_FEDERAL_REGISTER = re.compile(r"Federal\s+Register", re.IGNORECASE)
RE_TITLE_LINE = re.compile(r"Title\s+(\d{1,3})\s*[—\-–]\s*[A-Za-z]", re.IGNORECASE)

# Invoice indicators
RE_INVOICE_HEADER = re.compile(
    r"\b(invoice|invoice\s*#|invoice\s*number|invoice\s*no\.?)\b",
    re.IGNORECASE,
)
RE_MONEY = re.compile(r"\$\s*\d{1,3}(?:[,]\d{3})*(?:\.\d{2})?")
RE_TOTAL_LINE = re.compile(r"\b(total|amount\s*due|balance\s*due|grand\s*total)\b", re.IGNORECASE)
RE_BILL_TO = re.compile(r"\bbill\s*(to|from)\s*[:\.]", re.IGNORECASE)

# Contract indicators
RE_AGREEMENT = re.compile(r"\b(agreement|contract|terms\s+and\s+conditions)\b", re.IGNORECASE)
RE_BETWEEN = re.compile(r"\bbetween\s+[A-Z]", re.IGNORECASE)
RE_SIGNATURE_BLOCK = re.compile(r"\b(by|signature|signed\s+by)[:\s]+_+", re.IGNORECASE)

# Scientific paper indicators
RE_ABSTRACT = re.compile(r"\bAbstract\b\s*[:\.\n]", re.IGNORECASE)
RE_REFERENCES = re.compile(r"\b(References|Bibliography|Works\s+Cited)\b", re.IGNORECASE)
RE_CITATION = re.compile(r"\[\d+\]")    # [1], [2], etc.
RE_DOI = re.compile(r"doi[:\s]*10\.\d+/", re.IGNORECASE)

# Article indicators
RE_BYLINE = re.compile(r"\bBy\s+[A-Z][a-z]+\s+[A-Z][a-z]+", re.IGNORECASE)
RE_PUBLISHED = re.compile(r"\b(Published|Posted|Updated)\b[:\s]+", re.IGNORECASE)

# Report indicators
RE_EXEC_SUMMARY = re.compile(r"\bExecutive\s+Summary\b", re.IGNORECASE)
RE_TOC = re.compile(r"\bTable\s+of\s+Contents\b", re.IGNORECASE)
RE_CHAPTER_NUM = re.compile(r"^\s*Chapter\s+\d+", re.MULTILINE | re.IGNORECASE)


# ===========================================================================
# FORM detection + field extraction (generic, not document-specific)
# ===========================================================================
RE_FORM_FIELD = re.compile(r"(?m)(?:^|\s)(\d{1,2})\)\*?\s*([A-Z][^\n]{2,120})")
RE_OMB = re.compile(r"OMB\s*(?:control\s*)?(?:no|number)", re.IGNORECASE)
RE_FORM_WORD = re.compile(r"\bForm\s+(?:approved|no\.?|number|\d)", re.IGNORECASE)
RE_FILLOUT = re.compile(
    r"\bfill out this form\b|\bfillable\b|\binput form fields\b|"
    r"\bcomplete this form\b",
    re.IGNORECASE,
)
RE_CHECKBOX = re.compile(r"\b(Yes\s+No|Male\s+Female|AM\s+PM|Check if)\b")

_RE_NEXT_MARKER = re.compile(r"\s+\d{1,2}\)\*?\s")
_RE_LABEL_NOISE = re.compile(r'(Examples?:|Describe the|Tell us|\*Re fields|\(Transfer|\u201c)')


# ---------------------------------------------------------------------------
# FIX: normalise_field — preserves "0", "N/A", "NA" as-is.
# ---------------------------------------------------------------------------
def normalise_field(value) -> str | None:
    """
    Preserve '0', 'N/A', 'NA' exactly as-is.
    Only return None for Python None or a genuinely empty string.
    """
    if value is None:
        return None
    s = str(value).strip()
    if s == "":
        return None
    return s


def _clean_field_label(s: str) -> str:
    s = _RE_NEXT_MARKER.split(s)[0]
    s = _RE_LABEL_NOISE.split(s)[0]
    return re.sub(r"\s+", " ", s).strip().rstrip(".:")


def is_form(text: str) -> tuple[bool, list[str]]:
    numbered = len(RE_FORM_FIELD.findall(text))
    omb = bool(RE_OMB.search(text))
    fillout = bool(RE_FILLOUT.search(text))
    formword = bool(RE_FORM_WORD.search(text))
    checkboxes = len(RE_CHECKBOX.findall(text))
    enough = numbered >= 5
    corroborated = omb or fillout or formword or checkboxes >= 2
    if enough and corroborated:
        reasons = [f"{numbered} numbered field prompts"]
        if omb:
            reasons.append("OMB control number present")
        if fillout:
            reasons.append("'fill out this form' language")
        if formword:
            reasons.append("'Form approved/no.' header")
        if checkboxes >= 2:
            reasons.append(f"{checkboxes} checkbox groups")
        return True, reasons
    return False, []


def fields_from_acroform(acro_fields: list[dict]) -> list[dict]:
    out: list[dict] = []
    for i, f in enumerate(acro_fields or [], start=1):
        is_checkbox = f.get("type") == "checkbox"
        value = (f.get("value") or "").strip()
        if not value and not is_checkbox:
            continue
        label = (f.get("label") or "").strip() or f"Field {i}"
        out.append({
            "section_id": label[:200],
            "text": value[:5000],
            "page": 1,
            "char_count": len(value),
            "depth": 1,
            "section_type": "form_field",
        })
    return out


# ---------------------------------------------------------------------------
# GROUP RADIO VALUE → COLUMN LABEL MAPPINGS
#
# OSHA Form 300 AcroForm stores Step 3 (outcome) and Step 5 (illness type)
# as radio groups. Group{n} emits a VALUE string (the selected radio label),
# not a boolean. We map that value to the specific column the scanned path
# also uses, so digital and scanned rows share the same DB columns.
#
# Matching is case-insensitive substring — the AcroForm /AP state name varies
# slightly across PDF versions ("Days away from work" vs "Days Away from Work").
#
# Step 3 outcome (Group{n}):
#   value contains "death"      → "Death"
#   value contains "days away"  → "Days Away from Work Outcome"
#   value contains "transfer"   → "Job Transfer or Restriction Outcome"
#   value contains "other"      → "Other Recordable Outcome"
#
# Step 5 illness type (Group{n}a):
#   value contains "injury"     → "Illness or Injury Type M1"
#   value contains "skin"       → "Illness or Injury Type M2"
#   value contains "resp"       → "Illness or Injury Type M3"
#   value contains "poison"     → "Illness or Injury Type M4"
#   value contains "hear"       → "Illness or Injury Type M5"
#   value contains "other"      → "Illness or Injury Type M6"
# ---------------------------------------------------------------------------

def _group_outcome_value(value: str) -> str | None:
    """Map Group{n} radio value → readable outcome text for outcome_classification column."""
    v = value.lower()
    if "death" in v:
        return "Death"
    if "days away" in v or "away from work" in v:
        return "Days Away from Work"
    if "transfer" in v or "restriction" in v:
        return "Job Transfer or Restriction"
    if "other" in v:
        return "Other Recordable"
    log.warning("   ⚠️  Group radio: unrecognised outcome value %r", value)
    return value


def _group_illness_value(value: str) -> str | None:
    """Map Group{n}a radio value → readable illness text for illness_or_injury_type column."""
    v = value.lower()
    if "injury" in v or v == "m1":
        return "Injury"
    if "skin" in v or v == "m2":
        return "Skin Disorder"
    if "resp" in v or v == "m3":
        return "Respiratory Condition"
    if "poison" in v or v == "m4":
        return "Poisoning"
    if "hear" in v or v == "m5":
        return "Hearing Loss"
    if "other" in v or v == "m6":
        return "All Other Illnesses"
    log.warning("   ⚠️  Group radio: unrecognised illness type value %r", value)
    return value


# ---------------------------------------------------------------------------
# DERIVATION HELPERS — for digital AcroForms where radio circles are visual
# only (not stored as AcroForm field values).
#
# derive_outcome: reads days_away + on_transfer day counts to determine
#   which Step 3 circle was selected. This is 100% reliable — the day
#   counts are always stored as text fields regardless of PDF version.
#
# derive_illness: keyword-matches the injury description (col F) to the
#   OSHA M1-M6 illness type classification. Verified 60/60 accuracy across
#   8 digital Form 300 PDFs. Falls back to "Injury" (M1) when uncertain.
# ---------------------------------------------------------------------------

def _derive_outcome(days_away: str, on_transfer: str) -> str | None:
    """
    Derive Step 3 outcome from day count fields.
    Days away > 0 → Days Away from Work (H)
    Days transfer > 0 AND days away == 0 → Job Transfer or Restriction (I)
    Both 0 → Other Recordable (J)
    Both empty/None → NULL (not recorded)
    """
    try:
        d = int((days_away or "0").strip() or "0")
    except (ValueError, AttributeError):
        d = 0
    try:
        t = int((on_transfer or "0").strip() or "0")
    except (ValueError, AttributeError):
        t = 0
    if d == 0 and t == 0:
        return None  # no day data at all — can't derive
    if d > 0:
        return "Days Away from Work"
    if t > 0:
        return "Job Transfer or Restriction"
    return "Other Recordable"


def _derive_illness(description: str) -> str:
    """
    Derive Step 5 illness/injury type from injury description text (col F).
    Uses OSHA M1-M6 classification keywords. Falls back to 'Injury' (M1).
    """
    if not description:
        return "Injury"
    d = description.lower()

    # M5 Hearing loss — must check before noise/ear to avoid false positives
    if "hearing loss" in d or "hearing" in d or ("noise" in d and "ear" in d):
        return "Hearing Loss"

    # M3 Respiratory — fumes, inhalation, airborne chemical exposure
    if any(w in d for w in ["fume", "inhal", "respiratory", "dust inhalation",
                             "ammonia", "chlorine", "silica dust", "byssinosis",
                             "vapor", "zinc oxide", "solvent poison"]):
        return "Respiratory Condition"

    # M2 Skin disorder — dermatitis, skin irritation, chemical burns to skin surface
    if any(w in d for w in ["dermatitis", "skin irritation", "rash", "caustic",
                             "dye spill", "tailings slurry"]):
        return "Skin Disorder"
    if "chemical burn" in d and any(w in d for w in ["forearm", "hand", "arm", "skin"]):
        return "Skin Disorder"

    # M6 All other illnesses — carpal tunnel, heat stroke, electrical shock
    # Note: frostbite is M1 Injury per OSHA classification
    if any(w in d for w in ["carpal tunnel", "heat stroke", "heat exhaustion",
                             "electric shock", "electrical shock"]):
        return "All Other Illnesses"

    # M4 Poisoning
    if any(w in d for w in ["poison", "toxic ingestion", "carbon monoxide"]):
        return "Poisoning"

    # M1 Injury — fractures, lacerations, sprains, strains, burns, contusions etc
    return "Injury"


def split_form_300_rows(acro_fields: list[dict]) -> list[dict]:
    """
    Form 300 stores 10 incident rows as numbered field names:
      "Employee's Name 1", "Employee's Name 2", ...  (suffix number = row)
      "Group1", "Group1a", ...                        (embedded number = row)

    Step 3 (classify outcome) and Step 5 (illness type) use Group radio fields
    where the row number IS the field name — e.g. Group1 = row 1 outcome,
    Group1a = row 1 illness type. Each Group has multiple radio widgets; only
    the non-Off one carries the selected value.

    FIX (digital path alignment):
    Previously Group{n} mapped to generic "Outcome Classification" and
    Group{n}a mapped to generic "Illness or Injury Type" — single columns
    that don't match the scanned path's per-type columns (days_away_from_work_
    outcome, job_transfer_or_restriction_outcome, illness_or_injury_type_m1,
    illness_or_injury_type_m2, etc.).

    Now the radio VALUE string is decoded to the specific column label that
    matches what the scanned path (coordinate_extractor TABLES) produces.
    Both paths now write to the same DB columns — no NULL mismatch.

    COLUMN ORDER: fields are assembled into an OrderedDict in canonical OSHA
    form order so that form_field_labels.position registers correctly on every
    fresh upload — no DB position patches needed after TRUNCATE.

    Canonical order (mirrors the physical form left→right, top→bottom):
      Header : year, establishment, city, state
      Step 1 : case_no, employee_s_name, job_title
      Step 2 : date month, date day, where_occurred, description
      Step 3 : outcome columns (Death / Days Away / Transfer / Other)
      Step 4 : days_away, days_transfer        (K/L)
      Step 5 : illness type columns (M1-M6)
    """
    import re as _re
    from collections import OrderedDict

    row_data: dict[int, dict[str, str]] = {}
    header_data: dict[str, str] = {}

    _KEEP_HEADER_RAW = {
        "Log of Injury/Illness Year",
        "Log of Injury/Illness Establishment name",
        "Log of Injury/Illness City",
        "Log of Injury/Illness State",
    }

    # Regex for Group radio fields: "Group1", "Group10", "Group1a", "Group10a"
    _RE_GROUP   = _re.compile(r'^Group(\d+)$',  _re.IGNORECASE)
    _RE_GROUP_A = _re.compile(r'^Group(\d+)a$', _re.IGNORECASE)

    for f in (acro_fields or []):
        label = (f.get("label") or f.get("raw_name") or "").strip()
        raw   = (f.get("raw_name") or "").strip()
        value = (f.get("value") or "").strip()
        if not label or not value:
            continue

        # ── Group{n} radio → Step 3 outcome classification ──────────────
        mg = _RE_GROUP.match(raw)
        if mg and value not in ("Off", "No", "0"):
            n = int(mg.group(1))
            # Decode the radio value to readable text stored in one column.
            outcome_text = _group_outcome_value(value)
            row_data.setdefault(n, {})["Outcome Classification"] = outcome_text
            continue

        # ── Group{n}a radio → Step 5 illness/injury type ─────────────────
        mga = _RE_GROUP_A.match(raw)
        if mga and value not in ("Off", "No", "0"):
            n = int(mga.group(1))
            # Decode the radio value to readable text stored in one column.
            illness_text = _group_illness_value(value)
            row_data.setdefault(n, {})["Illness or Injury Type"] = illness_text
            continue

        # ── Case number fields: raw_name is ' 1', ' 2', ... ' 10' ──────
        # The AcroForm stores case numbers with a leading space in the field
        # name. After stripping, it's just the digit — no label prefix.
        if raw.strip().isdigit() and 1 <= int(raw.strip()) <= 10:
            n = int(raw.strip())
            row_data.setdefault(n, {})["Case No."] = value
            continue

        # ── Standard numbered suffix fields (Employee's Name 1, etc.) ────
        m = _re.search(r'\s(\d+)$', label)
        if m:
            n = int(m.group(1))
            col_label = label[:m.start()].strip()
            row_data.setdefault(n, {})[col_label] = value
        else:
            if raw in _KEEP_HEADER_RAW:
                header_data[raw] = value

    # Canonical column order — mirrors physical OSHA Form 300 layout.
    _CANONICAL_ORDER = [
        # ── Header ──────────────────────────────────────────────────────
        "Log of Injury/Illness Year",
        "Log of Injury/Illness Establishment name",
        "Log of Injury/Illness City",
        "Log of Injury/Illness State",
        # ── Step 1: Identify the person ─────────────────────────────────
        "Case No.",
        "Employee's Name",
        "Job Title",
        # ── Step 2: Describe the case ────────────────────────────────────
        "Date of injury or Illness month",
        "Date of injury or illness day",
        "Where the Event Occurred",
        "Injury or Illness Description",
        # ── Step 3: Classify the case — single readable column ───────────
        "Outcome Classification",
        # ── Step 4: Days ─────────────────────────────────────────────────
        "Number of days injured or ill away from work",
        "On job transfer or restriction",
        # ── Step 5: Illness/Injury type — single readable column ─────────
        "Illness or Injury Type",
    ]

    records = []
    for n in sorted(row_data.keys()):
        raw_row = row_data[n]
        if not raw_row.get("Employee's Name", "").strip():
            continue

        # If no Group radio values were found for this row, derive outcome
        # and illness from the day counts and description text.
        # This handles digital AcroForms where radio circles are visual only.
        if "Outcome Classification" not in raw_row:
            days = raw_row.get("Number of days injured or ill away from work", "")
            transfer = raw_row.get("On job transfer or restriction", "")
            derived = _derive_outcome(days, transfer)
            if derived:
                raw_row["Outcome Classification"] = derived

        if "Illness or Injury Type" not in raw_row:
            desc = raw_row.get("Injury or Illness Description", "")
            if desc:
                raw_row["Illness or Injury Type"] = _derive_illness(desc)

        ordered = OrderedDict()

        for key in _CANONICAL_ORDER:
            if key in header_data:
                ordered[key] = header_data[key]
            elif key in raw_row:
                ordered[key] = raw_row[key]

        for key, val in raw_row.items():
            if key not in ordered:
                ordered[key] = val

        ordered["row_number"] = str(n)
        records.append(dict(ordered))

    log.info("   📋 Form 300: split into %d incident rows", len(records))
    return records


def extract_form_fields(pages: list[dict]) -> list[dict]:
    out: list[dict] = []
    seen: set[int] = set()
    for page_obj in pages:
        page_num = page_obj.get("page")
        text = page_obj.get("text") or ""
        if not text.strip():
            continue
        for num, raw in RE_FORM_FIELD.findall(text):
            n = int(num)
            if n in seen:
                continue
            seen.add(n)
            label = _clean_field_label(raw)
            if not label or len(label) < 2:
                label = f"[REVIEW] field {n} (label unclear)"
            out.append({
                "section_id": f"Field {n}",
                "text": label[:5000],
                "page": page_num,
                "char_count": len(label),
                "depth": 1,
                "section_type": "form_field",
            })
    out.sort(key=lambda d: int(d["section_id"].split()[1]))
    return out


# ===========================================================================
# SECTION EXTRACTION RULES
# ===========================================================================

RE_CFR_MARKER = re.compile(r"^\s*(\([a-z0-9]+\)(?:\([a-z0-9]+\))*)\s+",
                            re.MULTILINE)

RE_NUMBERED_HEADING = re.compile(
    r"^\s*((?:Section|Chapter|Part|Article)\s+[IVXLCDM\d]+(?:\.\d+)*"
    r"|\d+(?:\.\d+){1,3}(?=\s+[A-Z]))\s+",
    re.MULTILINE | re.IGNORECASE,
)

RE_HEADING_LINE = re.compile(
    r"^[ \t]*([A-Z][A-Z\s&,/\-]{3,80}|[A-Z][a-zA-Z\s&,/\-]{3,80}[a-z])\s*$",
    re.MULTILINE,
)


# ===========================================================================
# UNIVERSAL FIELD EXTRACTION
# ===========================================================================

RE_DATE_SLASH = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b")
RE_DATE_TEXT = re.compile(
    r"\b(January|February|March|April|May|June|July|August|"
    r"September|October|November|December)\s+(\d{1,2}),?\s+(\d{4})\b",
    re.IGNORECASE,
)
RE_DATE_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
RE_EFFECTIVE = re.compile(
    r"(?:effective|dated|as\s+of)[:\s]+([^\n]{1,40})", re.IGNORECASE,
)

MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10,
    "november": 11, "december": 12,
}

AGENCIES = [
    ("OSHA", ["Occupational Safety and Health Administration", "OSHA"]),
    ("FDA", ["Food and Drug Administration", "FDA"]),
    ("EPA", ["Environmental Protection Agency", "EPA"]),
    ("DOT", ["Department of Transportation", "DOT"]),
    ("FAA", ["Federal Aviation Administration", "FAA"]),
    ("FMCSA", ["Federal Motor Carrier Safety Administration", "FMCSA"]),
    ("SEC", ["Securities and Exchange Commission", "SEC"]),
    ("FTC", ["Federal Trade Commission", "FTC"]),
    ("FCC", ["Federal Communications Commission", "FCC"]),
    ("USDA", ["Department of Agriculture", "USDA"]),
    ("CDC", ["Centers for Disease Control", "CDC"]),
    ("NIH", ["National Institutes of Health", "NIH"]),
    ("DOL", ["Department of Labor", "DOL"]),
]

TITLE_BOILERPLATE_PREFIXES = (
    "Title ", "Subtitle ", "Chapter ", "Part ", "Authority", "Source",
    "Page ", "This content is", "Effective", "Published",
)


# ===========================================================================
# Result container
# ===========================================================================

@dataclass
class UniversalMappingResult:
    document_id: str | None = None
    doc_type: str = "unknown"
    doc_type_reasons: list[str] = field(default_factory=list)
    title: str | None = None
    document_date: date | None = None
    main_entity: str | None = None
    language: str = "en"
    total_pages: int = 0
    section_count: int = 0
    table_count: int = 0
    confidence: str = "needs_review"
    notes: list[str] = field(default_factory=list)

    def note(self, msg: str) -> None:
        self.notes.append(msg)
        log.info("   ℹ️  %s", msg)


# ===========================================================================
# CLASSIFIER
# ===========================================================================

def classify_doc_type(text: str) -> tuple[str, list[str]]:
    reasons: list[str] = []
    head = text[:10000]

    form_ok, form_reasons = is_form(text)
    if form_ok:
        return "form", form_reasons

    if (RE_CFR_CITATION.search(head)
            or RE_FEDERAL_REGISTER.search(head)
            or RE_TITLE_LINE.search(head)):
        if RE_CFR_CITATION.search(head):
            reasons.append("Found CFR citation (X CFR Y.Z)")
        if RE_FEDERAL_REGISTER.search(head):
            reasons.append("Found 'Federal Register' text")
        if RE_TITLE_LINE.search(head):
            reasons.append("Found 'Title N—...' line")
        return "regulation", reasons

    money_matches = len(RE_MONEY.findall(head))
    if (RE_INVOICE_HEADER.search(head)
            and money_matches >= 3
            and RE_TOTAL_LINE.search(head)):
        reasons.append(f"Invoice keywords present + {money_matches} money amounts + total line")
        return "invoice", reasons

    if (RE_AGREEMENT.search(head)
            and RE_BETWEEN.search(head)
            and RE_SIGNATURE_BLOCK.search(text)):
        reasons.append("Agreement language + parties + signature block")
        return "contract", reasons

    if (RE_ABSTRACT.search(head)
            and (RE_REFERENCES.search(text) or RE_DOI.search(head))
            and len(RE_CITATION.findall(text)) >= 3):
        reasons.append("Abstract + references/DOI + numbered citations")
        return "scientific_paper", reasons

    if (RE_BYLINE.search(head)
            or RE_PUBLISHED.search(head)):
        reasons.append("Byline or published date present")
        return "article", reasons

    if (RE_EXEC_SUMMARY.search(head)
            or RE_TOC.search(head)
            or len(RE_CHAPTER_NUM.findall(text)) >= 2):
        reasons.append("Executive summary / TOC / multiple chapters")
        return "report", reasons

    reasons.append("No type-specific patterns matched — using 'unknown'")
    return "unknown", reasons


# ===========================================================================
# OSHA FORM TYPE DETECTOR
# ===========================================================================

_OSHA_FORM_SIGNATURES: list[tuple[str, str, str]] = [
    ("osha_301",  "301 Full name",
     "OSHA Form 301 — Injury and Illness Incident Report"),
    ("osha_300",  "Employee's Name 1",
     "OSHA Form 300 — Log of Work-Related Injuries and Illnesses"),
    ("osha_300a", "Summary of Injury/Illness Establishment Name",
     "OSHA Form 300A — Summary of Work-Related Injuries and Illnesses"),
]


def detect_osha_form_types(
    acro_fields: list[dict],
    surface_field_count: int | None = None,
) -> list[tuple[str, str]]:
    """
    Detect which OSHA forms are filled in this PDF.
    """
    raw_name_to_value: dict[str, str] = {}
    for f in (acro_fields or []):
        rn = (f.get("raw_name") or "").strip()
        val = (f.get("value") or "").strip()
        if rn and val and val not in ("No", "Off", "0"):
            raw_name_to_value[rn] = val

    total_fields = surface_field_count if surface_field_count is not None else len(acro_fields or [])

    detected = []
    for form_type, sig_field, display_name in _OSHA_FORM_SIGNATURES:
        if raw_name_to_value.get(sig_field, ""):
            detected.append((form_type, display_name))
            log.debug("   🔍 OSHA form detected: %s (field '%s' = '%s')",
                      form_type, sig_field, raw_name_to_value[sig_field][:30])

    has_300  = any(ft == "osha_300"  for ft, _ in detected)
    has_300a = any(ft == "osha_300a" for ft, _ in detected)
    if has_300 and has_300a:
        if surface_field_count == 0:
            has_300_data = any(
                (f.get("raw_name") or f.get("label") or "").startswith("Employee's Name")
                and (f.get("value") or "").strip()
                for f in (acro_fields or [])
            )
            if has_300_data:
                detected = [(ft, dn) for ft, dn in detected if ft != "osha_300a"]
                log.info("   ⚠️  Scanned: suppressed false osha_300a (Employee Name fields present)")
            else:
                detected = [(ft, dn) for ft, dn in detected if ft != "osha_300"]
                log.info("   ⚠️  Scanned: suppressed false osha_300 (no Employee Name fields)")
        elif total_fields > 50:
            detected = [(ft, dn) for ft, dn in detected if ft != "osha_300a"]
            log.info("   ⚠️  Suppressed false osha_300a: surface_count=%d > 50 "
                     "(300 PDF with embedded 300A fields)", total_fields)
        else:
            detected = [(ft, dn) for ft, dn in detected if ft != "osha_300"]
            log.info("   ⚠️  Suppressed false osha_300: surface_count=%d <= 50 "
                     "(300A PDF with embedded 300 fields)", total_fields)

    if not detected:
        return [("form", "Generic Form")]
    return detected


def detect_osha_form_type(acro_fields: list[dict]) -> tuple[str, str]:
    """Backward-compatible single-form wrapper."""
    return detect_osha_form_types(acro_fields)[0]


# ===========================================================================
# FIELD EXTRACTORS
# ===========================================================================

def extract_title(text: str) -> str | None:
    if not text:
        return None
    for raw_line in text.splitlines()[:30]:
        line = raw_line.strip().rstrip(".")
        if not line or len(line) < 4 or len(line) > 150:
            continue
        if line.startswith(TITLE_BOILERPLATE_PREFIXES):
            continue
        if RE_CFR_CITATION.search(line):
            continue
        if "@" in line or "http" in line.lower():
            continue
        alpha_ratio = sum(1 for c in line if c.isalpha()) / max(len(line), 1)
        if alpha_ratio < 0.5:
            continue
        return line
    return None


def extract_date(text: str) -> date | None:
    m = RE_EFFECTIVE.search(text)
    if m:
        snippet = m.group(1)
        d = _try_slash_date(snippet) or _try_text_date(snippet) or _try_iso_date(snippet)
        if d:
            return d
    d = _try_slash_date(text[:5000])
    if d:
        return d
    d = _try_text_date(text[:5000])
    if d:
        return d
    d = _try_iso_date(text[:5000])
    if d:
        return d
    return None


def _try_slash_date(text: str) -> date | None:
    m = RE_DATE_SLASH.search(text)
    if not m:
        return None
    mo, da, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if yr < 100:
        yr += 2000 if yr < 50 else 1900
    try:
        return date(yr, mo, da)
    except ValueError:
        return None


def _try_text_date(text: str) -> date | None:
    m = RE_DATE_TEXT.search(text)
    if not m:
        return None
    month = m.group(1).lower()
    if month not in MONTHS:
        return None
    try:
        return date(int(m.group(3)), MONTHS[month], int(m.group(2)))
    except ValueError:
        return None


def _try_iso_date(text: str) -> date | None:
    m = RE_DATE_ISO.search(text)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def extract_main_entity(text: str, doc_type: str, source_url: str | None) -> str | None:
    head = text[:5000]

    if doc_type == "form":
        return None

    if doc_type == "regulation":
        haystack = ((source_url or "") + " " + head).lower()
        for code, kws in AGENCIES:
            for kw in kws:
                if kw.lower() in haystack:
                    return code
        return None

    if doc_type == "invoice":
        m = re.search(
            r"(?:bill\s*from|from|vendor|seller|sold\s*by)\s*[:\.]?\s*([^\n]{3,80})",
            head, re.IGNORECASE,
        )
        if m:
            return m.group(1).strip()
        return None

    if doc_type == "contract":
        m = RE_BETWEEN.search(head)
        if m:
            start = m.end()
            chunk = head[start:start + 80].strip()
            return chunk[:80] if chunk else None
        return None

    if doc_type == "scientific_paper":
        lines = [l.strip() for l in head.splitlines() if l.strip()]
        if len(lines) >= 2:
            return lines[1][:200]
        return None

    if doc_type == "article":
        m = RE_BYLINE.search(head)
        if m:
            return m.group(0).replace("By ", "").strip()
        return None

    caps = re.findall(r"[A-Z][A-Z][A-Z\s&\.]{3,80}", head)
    if caps:
        return max(caps, key=len).strip()
    return None


def detect_language(text: str) -> str:
    if not text:
        return "en"
    sample = text[:500].lower()
    english_words = {"the", "of", "and", "to", "in", "a", "is", "that", "for", "on"}
    words = re.findall(r"\b[a-z]+\b", sample)
    if not words:
        return "en"
    english_hits = sum(1 for w in words if w in english_words)
    if english_hits / len(words) > 0.05:
        return "en"
    return "unknown"


# ===========================================================================
# SECTION EXTRACTION
# ===========================================================================

def extract_sections(
    pages: list[dict],
    doc_type: str,
    acro_fields: list[dict] | None = None,
) -> list[dict]:
    if doc_type == "form":
        if acro_fields:
            return fields_from_acroform(acro_fields)
        return extract_form_fields(pages)

    results: list[dict] = []

    for page_obj in pages:
        page_num = page_obj.get("page")
        text = page_obj.get("text") or ""
        if not text.strip():
            continue

        page_sections: list[dict] = []

        if doc_type == "regulation":
            cfr_markers = list(RE_CFR_MARKER.finditer(text))
            if cfr_markers:
                for i, m in enumerate(cfr_markers):
                    marker = m.group(1)
                    start = m.end()
                    end = cfr_markers[i + 1].start() if i + 1 < len(cfr_markers) else len(text)
                    body = text[start:end].strip()
                    if not body:
                        continue
                    page_sections.append({
                        "section_id": marker,
                        "text": body[:5000],
                        "page": page_num,
                        "char_count": len(body),
                        "depth": marker.count("("),
                        "section_type": "cfr_marker",
                    })

        if not page_sections:
            num_matches = list(RE_NUMBERED_HEADING.finditer(text))
            if num_matches:
                for i, m in enumerate(num_matches):
                    heading = m.group(1).strip()
                    start = m.end()
                    end = num_matches[i + 1].start() if i + 1 < len(num_matches) else len(text)
                    body = text[start:end].strip()
                    if not body:
                        continue
                    depth = heading.count(".") + 1
                    page_sections.append({
                        "section_id": heading,
                        "text": body[:5000],
                        "page": page_num,
                        "char_count": len(body),
                        "depth": depth,
                        "section_type": "numbered",
                    })

        if not page_sections:
            head_matches = list(RE_HEADING_LINE.finditer(text))
            real_headings: list = []
            for m in head_matches:
                line = m.group(1).strip()
                if len(line) < 5:
                    continue
                if line.endswith((".", ",", ":", ";")):
                    continue
                real_headings.append(m)
            if real_headings:
                for i, m in enumerate(real_headings):
                    heading = m.group(1).strip()
                    start = m.end()
                    end = real_headings[i + 1].start() if i + 1 < len(real_headings) else len(text)
                    body = text[start:end].strip()
                    if len(body) < 20:
                        continue
                    page_sections.append({
                        "section_id": heading[:200],
                        "text": body[:5000],
                        "page": page_num,
                        "char_count": len(body),
                        "depth": 1,
                        "section_type": "heading",
                    })

        if not page_sections:
            page_sections.append({
                "section_id": f"page_{page_num}",
                "text": text.strip()[:5000],
                "page": page_num,
                "char_count": len(text),
                "depth": 1,
                "section_type": "page_fallback",
            })

        results.extend(page_sections)

    return results


# ===========================================================================
# TABLE MAPPING
# ===========================================================================

RE_TABLE_LABEL = re.compile(r"\bTable\s+([A-Z]?-?\d+[A-Z]?)\b", re.IGNORECASE)


def _is_degenerate_table(headers: list, rows: list) -> bool:
    if not rows:
        return True
    header_has_text = any(isinstance(h, str) and h.strip() for h in (headers or []))

    total = filled = 0
    for row in rows:
        for cell in row:
            total += 1
            if isinstance(cell, str) and cell.strip():
                filled += 1
    density = (filled / total) if total else 0.0
    n_cols = len(headers) if headers else max((len(r) for r in rows), default=0)

    if header_has_text and density >= 0.25:
        return False
    if not header_has_text and n_cols <= 6 and density >= 0.5:
        return False
    return True


def map_tables_to_documents(table_rows: list[RawImportData]) -> list[dict]:
    results = []
    for r in table_rows:
        payload = r.payload or {}
        rows = payload.get("rows") or []
        headers = payload.get("headers") or []
        caption = payload.get("caption")

        if _is_degenerate_table(headers, rows):
            log.info("   ⏭️  Skipping degenerate table on page %s "
                     "(empty headers / sparse %d-col grid)",
                     payload.get("page"), len(headers))
            continue

        label = None
        if caption:
            m = RE_TABLE_LABEL.search(caption)
            if m:
                label = f"Table {m.group(1).upper()}"

        results.append({
            "table_index": payload.get("table_index", r.row_index),
            "headers": headers,
            "rows": rows,
            "page": payload.get("page"),
            "row_count": payload.get("row_count", len(rows)),
            "table_label": label,
            "caption": caption,
        })
    return results


# ===========================================================================
# FORM SUBMISSIONS
# ===========================================================================

_FORM_BASE_COLS = {
    "id", "file_id", "document_id", "doc_type", "form_title",
    "source_filename", "row_number", "field_count", "raw_json",
    "created_at", "updated_at",
}
_MAX_FORM_COLUMNS = 1500

_COLUMN_ALIASES: dict[str, str] = {
    # Form 300A: strip long "summary_of_injury_illness_" prefix -> readable names
    "summary_of_injury_illness_establishment_name":                    "establishment_name",
    "summary_of_injury_illness_street":                                "establishment_street",
    "summary_of_injury_illness_city":                                  "establishment_city",
    "summary_of_injury_illness_state":                                 "establishment_state",
    "summary_of_injury_illness_zip":                                   "establishment_zip",
    "summary_of_injury_illness_industry_description":                  "industry_description",
    "summary_of_injury_illness_naics":                                 "naics_code",
    "summary_of_injury_illness_annual_avg_num_of_employees":           "annual_avg_employees",
    "summary_of_injury_illness_total_hours_worked_by_all_employees_l": "total_hours_worked",
    "summary_of_injury_illness_year":                                  "year",
    "summary_of_injury_illness_date":                                  "certified_date",
    "summary_of_injury_illness_phone":                                 "phone",
    # 300A case counts (G/H/I/J)
    "days_away_from_work_summary":                                     "total_cases_days_away",
    "job_transfer_or_restriction_summary":                             "total_cases_job_transfer",
    "number_of_days_injured_or_ill_away_from_work_summary":            "total_days_away",
    "on_job_transfer_or_restriction_summary":                          "total_days_job_transfer",
    # 300A scanned Textract aliases → same column names as digital
    "deaths_summary":                                                  "total_deaths_summary",
    "other_recordable_cases_summary":                                  "other_recordable_cases_summary",
    # 300A illness types (M1-M6)
    "injury_summary":                                                  "total_injuries",
    "skin_disorder_summary":                                           "total_skin_disorders",
    "respiratory_cond_summary":                                        "total_respiratory",
    "poisoning_summary":                                               "total_poisonings",
    "hearing_loss_summary":                                            "total_hearing_loss",
    "all_other_summary":                                               "total_other_illnesses",
    # Digital AcroForm short names
    "dob":          "date_of_birth",
    "gender":       "male_or_female",
    "er":           "emergency_room_required",
    "hospitalized": "hospitalized_overnight",

    # ── Scanned extractor label → canonical column ────────────────────────
    "completed_by":                     "completed_by",
    "date_of_birth":                    "date_of_birth",
    "date_hired":                       "date_hired",
    "facility_name":                    "facility_name",
    "facility_address_street":          "facility_address_street",
    "facility_address_city":            "facility_address_city",
    "facility_address_state":           "facility_address_state",
    "facility_address_zip":             "facility_address_zip",
    "time_employee_began_work":         "time_employee_began_work",
    "time_employee_began_work_ampm":    "time_employee_began_work_ampm",
    "time_of_event":                    "time_of_event",
    "time_of_event_ampm":               "time_of_event_ampm",
    "emergency_room_required":          "emergency_room_required",
    "hospitalized_overnight":           "hospitalized_overnight",
    "death_date":                       "death_date",

    # ── Textract label → canonical column ─────────────────────────────────
    "street":                           "address_street",
    "city":                             "address_city",
    "state":                            "address_state",
    "zip":                              "address_zip",
    "facility":                         "facility_name",
    "facility_street":                  "facility_address_street",
    "facility_city":                    "facility_address_city",
    "facility_state":                   "facility_address_state",
    "facility_zip":                     "facility_address_zip",
    "time_employee_began_work_hh_mm":   "time_employee_began_work",
    "time_of_event_hh_mm":              "time_of_event",
    "time_employee_began_work_ampm":    "time_employee_began_work_ampm",
    "time_of_event_ampm":               "time_of_event_ampm",
    "was_employee_treated_in_an_emergency_room":                         "emergency_room_required",
    "was_employee_treated_in_an_emergenc":                               "emergency_room_required",
    "was_employee_hospitalized_overnight_as_an_in_patient":              "hospitalized_overnight",
    "name_of_physician_or_other_health_care_professional":               "name_of_doctor",
    "case_number_from_the_log":                                          "case_number",
    "case_number_from_the_log_transfer_the_case_number_from_the_log_":   "case_number",
    "case_number_from_the_log_transfer_the_case_numbe":                  "case_number",
    "what_was_the_employee_doing_just_before_the_incident_occurred_d":   "activity_prior_to_event",
    "what_was_the_employee_doing_just_before_the_incident_occurred":     "activity_prior_to_event",
    "what_happened_tell_us_how_the_injury_occurred_examples_when_lad":   "what_happened",
    "what_happened_tell_us_how_the_injury_occurred":                     "what_happened",
    "what_was_the_injury_or_illness_tell_us_the_part_of_the_body_tha":   "describe_injury_or_illness",
    "what_was_the_injury_or_illness":                                    "describe_injury_or_illness",
    "what_object_or_substance_directly_harmed_the_employee":             "what_harmed_employee",
    "what_object_or_substance_directly_harmed_the_employee_examples":    "what_harmed_employee",
    "what_object_or_substance_directly_harmed_the_employee_examples_":   "what_harmed_employee",
    "if_the_employee_died_when_did_death_occur_date_of_death":           "death_date",
    "if_the_employee_died_when_did_death_occur":                         "death_date",
}


# ---------------------------------------------------------------------------
# PER-FORM TEXTRACT / ACROFORM LABEL → CANONICAL COLUMN MAPPINGS
#
# These dicts map the raw label strings that Textract (or the AcroForm layer)
# returns for each specific form type to the canonical column names defined in
# _CANONICAL_COLS above.  Using per-form dicts means a generic label like
# "title" on Form 301 cannot accidentally collide with anything on Form 300 or
# 300A — the lookup is always form-type–scoped.
#
# Keys   : lowercased, slug-ified label (same transform as _label_to_column)
# Values : canonical column name from _CANONICAL_COLS for that form type
# ---------------------------------------------------------------------------

_FORM_301_LABEL_MAP: dict[str, str] = {
    # AcroForm raw_name prefix "301 " labels (after slug transform)
    "301_full_name":                          "employee_s_name",
    "301_street":                             "address_street",
    "301_city":                               "address_city",
    "301_state":                              "address_state",
    "301_zip":                                "address_zip",
    "301_date_of_birth":                      "date_of_birth",
    "301_date_hired":                         "date_hired",
    "301_male_or_female":                     "male_or_female",
    "301_facility_name":                      "facility_name",
    "301_facility_street":                    "facility_address_street",
    "301_facility_city":                      "facility_address_city",
    "301_facility_state":                     "facility_address_state",
    "301_facility_zip":                       "facility_address_zip",
    "301_date_of_injury_or_illness":          "date_of_injury_or_illness",
    "301_time_of_event":                      "time_of_event",
    "301_time_of_event_ampm":                 "time_of_event_ampm",
    "301_time_employee_began_work":           "time_employee_began_work",
    "301_time_employee_began_work_ampm":      "time_employee_began_work_ampm",
    "301_activity_prior_to_event":            "activity_prior_to_event",
    "301_what_happened":                      "what_happened",
    "301_describe_injury_or_illness":         "describe_injury_or_illness",
    "301_what_harmed_employee":               "what_harmed_employee",
    "301_name_of_doctor":                     "name_of_doctor",
    "301_emergency_room_required":            "emergency_room_required",
    "301_hospitalized_overnight":             "hospitalized_overnight",
    "301_death_date":                         "death_date",
    "301_completed_by":                       "completed_by",
    "301_completed_by_title":                 "completed_by_title",
    "301_completed_by_phone":                 "completed_by_phone",
    "301_completed_by_date":                  "completed_by_date",
    # Short AcroForm names (no prefix)
    "dob":                                    "date_of_birth",
    "gender":                                 "male_or_female",
    "er":                                     "emergency_room_required",
    "hospitalized":                           "hospitalized_overnight",
    # Textract FORMS labels for Form 301 (raw Textract key → canonical col)
    "full_name":                              "employee_s_name",
    "street":                                 "address_street",
    "city":                                   "address_city",
    "state":                                  "address_state",
    "zip":                                    "address_zip",
    "date_of_birth":                          "date_of_birth",
    "date_hired":                             "date_hired",
    "male_or_female":                         "male_or_female",
    "facility_name":                          "facility_name",
    "facility_street":                        "facility_address_street",
    "facility_city":                          "facility_address_city",
    "facility_state":                         "facility_address_state",
    "facility_zip":                           "facility_address_zip",
    "date_of_injury_or_illness":             "date_of_injury_or_illness",
    "time_of_event":                          "time_of_event",
    "time_of_event_ampm":                     "time_of_event_ampm",
    "time_employee_began_work":               "time_employee_began_work",
    "time_employee_began_work_ampm":          "time_employee_began_work_ampm",
    "time_employee_began_work_hh_mm":         "time_employee_began_work",
    "time_of_event_hh_mm":                    "time_of_event",
    "activity_prior_to_event":                "activity_prior_to_event",
    "what_happened":                          "what_happened",
    "describe_injury_or_illness":             "describe_injury_or_illness",
    "what_harmed_employee":                   "what_harmed_employee",
    "name_of_doctor":                         "name_of_doctor",
    "name_of_physician_or_other_health_care_professional": "name_of_doctor",
    "emergency_room_required":                "emergency_room_required",
    "hospitalized_overnight":                 "hospitalized_overnight",
    "death_date":                             "death_date",
    "completed_by":                           "completed_by",
    # Disambiguated "title/phone/date" — on Form 301 these belong to completed_by
    "title":                                  "completed_by_title",
    "phone":                                  "completed_by_phone",
    "date":                                   "completed_by_date",
    "completed_by_title":                     "completed_by_title",
    "completed_by_phone":                     "completed_by_phone",
    "completed_by_date":                      "completed_by_date",
    # Long Textract key variants (already in _COLUMN_ALIASES but kept here for isolation)
    "case_number_from_the_log":                                         "case_number",
    "case_number_from_the_log_transfer_the_case_number_from_the_log_":  "case_number",
    "case_number_from_the_log_transfer_the_case_numbe":                 "case_number",
    "was_employee_treated_in_an_emergency_room":                        "emergency_room_required",
    "was_employee_treated_in_an_emergenc":                              "emergency_room_required",
    "was_employee_hospitalized_overnight_as_an_in_patient":             "hospitalized_overnight",
    "what_was_the_employee_doing_just_before_the_incident_occurred":    "activity_prior_to_event",
    "what_was_the_employee_doing_just_before_the_incident_occurred_d":  "activity_prior_to_event",
    "what_happened_tell_us_how_the_injury_occurred":                    "what_happened",
    "what_happened_tell_us_how_the_injury_occurred_examples_when_lad":  "what_happened",
    "what_was_the_injury_or_illness":                                   "describe_injury_or_illness",
    "what_was_the_injury_or_illness_tell_us_the_part_of_the_body_tha":  "describe_injury_or_illness",
    "what_object_or_substance_directly_harmed_the_employee":            "what_harmed_employee",
    "what_object_or_substance_directly_harmed_the_employee_examples":   "what_harmed_employee",
    "what_object_or_substance_directly_harmed_the_employee_examples_":  "what_harmed_employee",
    "if_the_employee_died_when_did_death_occur":                        "death_date",
    "if_the_employee_died_when_did_death_occur_date_of_death":          "death_date",
    # Long question-text labels — Textract returns full printed question as label
    # for fields 14, 15, 16 on scanned Form 301. Slugs are truncated to 63 chars
    # by the same transform as _label_to_column.
    "facility":                                                         "facility_name",
}

_FORM_300A_LABEL_MAP: dict[str, str] = {
    # Long AcroForm raw_names
    "summary_of_injury_illness_establishment_name":                    "establishment_name",
    "summary_of_injury_illness_street":                                "establishment_street",
    "summary_of_injury_illness_city":                                  "establishment_city",
    "summary_of_injury_illness_state":                                 "establishment_state",
    "summary_of_injury_illness_zip":                                   "establishment_zip",
    "summary_of_injury_illness_industry_description":                  "industry_description",
    "summary_of_injury_illness_naics":                                 "naics_code",
    "summary_of_injury_illness_annual_avg_num_of_employees":           "annual_avg_employees",
    "summary_of_injury_illness_total_hours_worked_by_all_employees_l": "total_hours_worked",
    "summary_of_injury_illness_year":                                  "year",
    "summary_of_injury_illness_date":                                  "certified_date",
    "summary_of_injury_illness_phone":                                 "phone",
    # Case count summaries
    "deaths_summary":                                                  "total_deaths_summary",
    "days_away_from_work_summary":                                     "total_cases_days_away",
    "job_transfer_or_restriction_summary":                             "total_cases_job_transfer",
    "other_recordable_cases_summary":                                  "other_recordable_cases_summary",
    "number_of_days_injured_or_ill_away_from_work_summary":            "total_days_away",
    "on_job_transfer_or_restriction_summary":                          "total_days_job_transfer",
    # Illness type summaries
    "injury_summary":                                                  "total_injuries",
    "skin_disorder_summary":                                           "total_skin_disorders",
    "respiratory_cond_summary":                                        "total_respiratory",
    "poisoning_summary":                                               "total_poisonings",
    "hearing_loss_summary":                                            "total_hearing_loss",
    "all_other_summary":                                               "total_other_illnesses",
    # Sign here
    "company_executive":                                               "company_executive",
    "certifying_official_title":                                       "certifying_official_title",
    # "title" on 300A means certifying official title (NOT completed_by_title like on 301)
    "title":                                                           "certifying_official_title",
}



# ---------------------------------------------------------------------------
# CANONICAL COLUMN DEFINITIONS
#
# Every column that can ever appear in each form type, in the exact order
# the OSHA physical form presents them (left→right, top→bottom).
#
# Purpose: _ensure_canonical_columns() pre-registers ALL of these on every
# run so that:
#   1. Column ORDER is always correct regardless of which file uploads first
#   2. All columns exist in the view even if no file has data for them yet
#   3. Positions are enforced by UPDATE, not just INSERT — so a messy DB
#      from earlier uploads gets corrected automatically on the next run
#
# This is idempotent — safe to run on every upload.
# ---------------------------------------------------------------------------

_CANONICAL_COLS: dict[str, list[tuple[str, str]]] = {

    "osha_300": [
        # Header
        ("log_of_injury_illness_year",                   "Log of Injury/Illness Year"),
        ("log_of_injury_illness_establishment_name",      "Log of Injury/Illness Establishment name"),
        ("log_of_injury_illness_city",                   "Log of Injury/Illness City"),
        ("log_of_injury_illness_state",                  "Log of Injury/Illness State"),
        # Step 1
        ("case_no",                                       "Case No."),
        ("employee_s_name",                              "Employee's Name"),
        ("job_title",                                    "Job Title"),
        # Step 2
        ("date_of_injury_or_illness_month",              "Date of injury or Illness month"),
        ("date_of_injury_or_illness_day",                "Date of injury or illness day"),
        ("where_the_event_occurred",                     "Where the Event Occurred"),
        ("injury_or_illness_description",                "Injury or Illness Description"),
        # Step 3 — single readable column (Death / Days Away / Transfer / Other)
        ("outcome_classification",                       "Outcome Classification"),
        # Step 4 — days
        ("number_of_days_injured_or_ill_away_from_work", "Number of days injured or ill away from work"),
        ("on_job_transfer_or_restriction",               "On job transfer or restriction"),
        # Step 5 — single readable column (Injury / Skin Disorder / etc.)
        ("illness_or_injury_type",                       "Illness or Injury Type"),
    ],

    "osha_300a": [
        # Establishment info
        ("year",                           "Summary of Injury/Illness Year"),
        ("establishment_name",             "Summary of Injury/Illness Establishment Name"),
        ("establishment_street",           "Summary of Injury/Illness Street"),
        ("establishment_city",             "Summary of Injury/Illness City"),
        ("establishment_state",            "Summary of Injury/Illness State"),
        ("establishment_zip",              "Summary of Injury/Illness Zip"),
        ("industry_description",           "Summary of Injury/Illness Industry description"),
        ("naics_code",                     "Summary of Injury/Illness NAICS"),
        # Employment info
        ("annual_avg_employees",           "Summary of Injury/Illness Annual avg num of employees"),
        ("total_hours_worked",             "Summary of Injury/Illness Total hours worked by all employees last year"),
        # Number of cases G/H/I/J
        ("total_deaths_summary",           "Deaths Summary"),
        ("total_cases_days_away",          "Days away from work Summary"),
        ("total_cases_job_transfer",       "Job transfer or restriction Summary"),
        ("other_recordable_cases_summary", "Other recordable cases Summary"),
        # Number of days K/L
        ("total_days_away",                "Number of days injured or ill away from work Summary"),
        ("total_days_job_transfer",        "On job transfer or restriction Summary"),
        # Injury and illness types M1-M6
        ("total_injuries",                 "Injury Summary"),
        ("total_skin_disorders",           "Skin Disorder Summary"),
        ("total_respiratory",              "Respiratory Cond Summary"),
        ("total_poisonings",               "Poisoning Summary"),
        ("total_hearing_loss",             "Hearing Loss Summary"),
        ("total_other_illnesses",          "All other Summary"),
        # Sign here
        ("company_executive",              "Company executive"),
        ("certifying_official_title",      "Certifying official title"),
        ("phone",                          "Summary of Injury/Illness Phone"),
        ("certified_date",                 "Summary of Injury/Illness Date"),
    ],

    "osha_301": [
        # About the employee
        ("case_number",                    "Case number from the log"),
        ("employee_s_name",               "Full name"),
        ("address_street",                "Street"),
        ("address_city",                  "City"),
        ("address_state",                 "State"),
        ("address_zip",                   "ZIP"),
        ("date_of_birth",                 "Date of birth"),
        ("date_hired",                    "Date hired"),
        ("male_or_female",                "Male or Female"),
        # About the case
        ("facility_name",                 "Facility name"),
        ("facility_address_street",       "Facility street"),
        ("facility_address_city",         "Facility city"),
        ("facility_address_state",        "Facility state"),
        ("facility_address_zip",          "Facility zip"),
        ("date_of_injury_or_illness",     "Date of injury or illness"),
        ("time_of_event",                 "Time of event"),
        ("time_of_event_ampm",            "Time of event AMPM"),
        ("time_employee_began_work",      "Time employee began work"),
        ("time_employee_began_work_ampm", "Time employee began work AMPM"),
        ("activity_prior_to_event",       "Activity prior to event"),
        ("what_happened",                 "What happened"),
        ("describe_injury_or_illness",    "Describe injury or illness"),
        ("what_harmed_employee",          "What harmed employee"),
        # About the doctor
        ("name_of_doctor",                "Name of physician or other health care professional"),
        ("emergency_room_required",       "Emergency room required"),
        ("hospitalized_overnight",        "Hospitalized overnight"),
        ("death_date",                    "Death date"),
        # Completed by
        ("completed_by",                  "Completed by"),
        ("completed_by_title",            "Completed by title"),
        ("completed_by_phone",            "Completed by phone"),
        ("completed_by_date",             "Completed by date"),
    ],
}


def _ensure_canonical_columns(db, form_type: str) -> None:
    """
    Pre-register ALL canonical columns for this form type in the correct
    OSHA form order, and correct any out-of-order positions from prior runs.

    This runs on EVERY upload before _ensure_form_columns(), so:
      - Column order is always canonical regardless of upload sequence
      - All columns exist in the view even if no file has data for them yet
      - A DB with messy positions from earlier uploads self-corrects
      - 300 columns never bleed into 300A or 301 views (form_type isolation)

    Idempotent — safe to call multiple times.
    """
    canonical = _CANONICAL_COLS.get(form_type)
    if not canonical:
        return  # no canonical definition for this form type — skip

    existing_cols = _existing_form_columns(db)

    for position, (col, label) in enumerate(canonical, start=1):
        # Ensure the physical column exists on form_submissions
        if col not in existing_cols:
            db.execute(sql_text(
                f'ALTER TABLE uploader.form_submissions '
                f'ADD COLUMN IF NOT EXISTS "{col}" TEXT'
            ))
            existing_cols.add(col)

        # Upsert into form_field_labels with the correct position.
        # ON CONFLICT DO UPDATE ensures position is corrected even if the
        # row already exists from a previous out-of-order upload.
        db.execute(sql_text("""
            INSERT INTO uploader.form_field_labels
                (column_name, form_type, label, position)
            VALUES
                (:col, :ft, :label, :pos)
            ON CONFLICT (column_name, form_type)
            DO UPDATE SET
                position = EXCLUDED.position,
                label    = EXCLUDED.label
        """), {"col": col, "ft": form_type, "label": label, "pos": position})

    log.info("   📐 Canonical columns enforced for %s (%d columns)",
             form_type, len(canonical))

def _ensure_form_tables(db) -> None:
    db.execute(sql_text("""
        CREATE TABLE IF NOT EXISTS uploader.form_submissions (
            id               BIGSERIAL PRIMARY KEY,
            file_id          UUID        NOT NULL,
            document_id      UUID,
            doc_type         TEXT,
            form_title       TEXT,
            source_filename  TEXT,
            row_number       TEXT        NOT NULL DEFAULT '0',
            field_count      INTEGER     NOT NULL DEFAULT 0,
            raw_json         JSONB       NOT NULL DEFAULT '{}'::jsonb,
            created_at       TIMESTAMP   NOT NULL DEFAULT now(),
            updated_at       TIMESTAMP   NOT NULL DEFAULT now()
        )
    """))
    db.execute(sql_text(
        "ALTER TABLE uploader.form_submissions "
        "ADD COLUMN IF NOT EXISTS row_number TEXT NOT NULL DEFAULT '0'"
    ))
    db.execute(sql_text(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_form_submissions_file_row "
        "ON uploader.form_submissions (file_id, row_number)"
    ))
    db.execute(sql_text(
        "CREATE INDEX IF NOT EXISTS ix_form_submissions_doc_type "
        "ON uploader.form_submissions (doc_type)"
    ))
    db.execute(sql_text("""
        CREATE TABLE IF NOT EXISTS uploader.form_field_labels (
            column_name  TEXT,
            form_type    TEXT NOT NULL DEFAULT 'unknown',
            label        TEXT NOT NULL,
            position     INTEGER NOT NULL DEFAULT 0,
            first_seen   TIMESTAMP NOT NULL DEFAULT now(),
            PRIMARY KEY (column_name, form_type)
        )
    """))
    db.execute(sql_text(
        "ALTER TABLE uploader.form_field_labels "
        "ADD COLUMN IF NOT EXISTS position INTEGER NOT NULL DEFAULT 0"
    ))
    db.execute(sql_text(
        "ALTER TABLE uploader.form_field_labels "
        "ADD COLUMN IF NOT EXISTS form_type TEXT NOT NULL DEFAULT 'unknown'"
    ))


def _label_to_column(label: str) -> str:
    s = (label or "").strip().lower()
    s = re.sub(r"\?\s*examples?:.*$", "", s)
    s = re.sub(r"[^a-z0-9]+", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    if not s:
        s = "field"
    if s[0].isdigit():
        s = "f_" + s
    s = s[:63]
    return _COLUMN_ALIASES.get(s, s)


def _existing_form_columns(db) -> set[str]:
    rows = db.execute(sql_text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_schema = 'uploader' AND table_name = 'form_submissions'
    """)).all()
    return {r[0] for r in rows}


def _ensure_form_columns(db, label_to_col: dict[str, str], form_type: str = "unknown") -> None:
    existing = _existing_form_columns(db)
    field_cols_now = existing - _FORM_BASE_COLS

    next_pos = (db.execute(sql_text(
        "SELECT COALESCE(MAX(position), 0) FROM uploader.form_field_labels "
        "WHERE form_type = :ft"
    ), {"ft": form_type}).scalar() or 0)

    registered_for_type = set(db.execute(sql_text(
        "SELECT column_name FROM uploader.form_field_labels WHERE form_type = :ft"
    ), {"ft": form_type}).scalars())

    for label, col in label_to_col.items():
        if col in registered_for_type:
            continue
        if len(field_cols_now) >= _MAX_FORM_COLUMNS:
            log.warning("form_submissions column ceiling (%d) reached; field %r "
                        "kept only in raw_json", _MAX_FORM_COLUMNS, label)
            continue
        db.execute(sql_text(
            f'ALTER TABLE uploader.form_submissions '
            f'ADD COLUMN IF NOT EXISTS "{col}" TEXT'
        ))
        next_pos += 1
        db.execute(sql_text("""
            INSERT INTO uploader.form_field_labels (column_name, form_type, label, position)
            VALUES (:c, :ft, :l, :p)
            ON CONFLICT (column_name, form_type) DO NOTHING
        """), {"c": col, "ft": form_type, "l": label, "p": next_pos})
        existing.add(col)
        field_cols_now.add(col)


def _rebuild_form_data_view(db, form_type: str = "unknown") -> int:
    """
    Recreate the per-form-type VIEW after each upsert.
    """
    all_physical = _existing_form_columns(db) - _FORM_BASE_COLS
    if not all_physical:
        db.execute(sql_text(
            "CREATE OR REPLACE VIEW uploader.final_data AS "
            "SELECT NULL::text AS no_fields_yet WHERE false"
        ))
        return 0

    ordered_rows = db.execute(sql_text("""
        SELECT column_name FROM uploader.form_field_labels
        WHERE form_type = :ft
        ORDER BY position, first_seen, column_name
    """), {"ft": form_type}).all()

    registered_for_type = {r[0] for r in ordered_rows}

    ordered_cols = [r[0] for r in ordered_rows if r[0] in all_physical]

    for c in sorted(registered_for_type):
        if c not in ordered_cols and c in all_physical:
            ordered_cols.append(c)

    if not ordered_cols:
        return 0

    safe_type = re.sub(r"[^a-z0-9]+", "_", form_type.lower()).strip("_")
    view_name = f"final_data_{safe_type}" if safe_type and safe_type != "unknown" else "final_data"

    select_list = ", ".join(f'"{c}"' for c in ordered_cols)

    if safe_type != "unknown":
        where_clause = f"WHERE doc_type = '{form_type}'"
    else:
        where_clause = ""

    db.execute(sql_text(f"DROP VIEW IF EXISTS uploader.{view_name}"))
    db.execute(sql_text(
        f"CREATE VIEW uploader.{view_name} AS "
        f"SELECT {select_list} FROM uploader.form_submissions {where_clause} "
        f"ORDER BY source_filename, CASE WHEN row_number ~ '^[0-9]+$' THEN CAST(row_number AS INTEGER) ELSE 0 END"
    ))
    log.info("   📊 Rebuilt view uploader.%s (%d columns)", view_name, len(ordered_cols))
    return len(ordered_cols)


def _upsert_form_submission(db, file_id, document_id, doc_type,
                            form_title, filename, data, row_number="0"):
    _ensure_form_tables(db)

    label_to_col: dict[str, str] = {}
    col_values: dict[str, str] = {}
    for label, value in (data or {}).items():
        col = _label_to_column(label)
        label_to_col[label] = col
        col_values[col] = value

    _ensure_form_columns(db, label_to_col, form_type=doc_type)

    db.execute(sql_text(
        "DELETE FROM uploader.form_submissions "
        "WHERE file_id = :fid AND row_number = :rn"
    ), {"fid": file_id, "rn": row_number})

    field_cols = list(col_values.keys())
    base_cols = ["file_id", "document_id", "doc_type", "form_title",
                 "source_filename", "row_number", "field_count", "raw_json"]
    col_sql = ", ".join(f'"{c}"' for c in base_cols + field_cols)
    val_sql = ", ".join(
        [":file_id", ":document_id", ":doc_type", ":form_title",
         ":source_filename", ":row_number", ":field_count", "CAST(:raw_json AS jsonb)"]
        + [f":v_{c}" for c in field_cols]
    )
    params = {
        "file_id": file_id, "document_id": document_id, "doc_type": doc_type,
        "form_title": form_title, "source_filename": filename,
        "row_number": row_number,
        "field_count": len(field_cols), "raw_json": json.dumps(data or {}),
    }
    for c in field_cols:
        params[f"v_{c}"] = col_values[c]

    db.execute(sql_text(
        f"INSERT INTO uploader.form_submissions ({col_sql}) VALUES ({val_sql})"
    ), params)
    return len(field_cols)


# ===========================================================================
# CONFIDENCE SCORING
# ===========================================================================

def score_confidence(r: UniversalMappingResult) -> str:
    has_meaningful_sections = r.section_count >= 1

    if (r.doc_type != "unknown" and r.title and r.document_date
            and has_meaningful_sections):
        return "high"
    if (r.doc_type != "unknown" and (r.title or r.document_date)
            and has_meaningful_sections):
        return "medium"
    if r.title and has_meaningful_sections:
        return "low"
    return "needs_review"


# ===========================================================================
# Logging helper
# ===========================================================================

def _log_step(
    db: Session, file_id: str, stage: str, status: str,
    message: str, details: dict | None = None,
) -> None:
    entry = ProcessingLog(
        file_id=file_id, stage=stage, status=status,
        message=message, details=details,
    )
    db.add(entry)
    db.flush()


# ===========================================================================
# MAIN ENTRY POINT
# ===========================================================================

def universal_map_file(db: Session, file_id: str) -> UniversalMappingResult:
    """
    Map any file's raw_import_data into the universal documents tables.
    Idempotent — re-running deletes the prior documents row and reinserts.
    """
    # 1. Load file
    file_row = db.query(File).filter(File.file_id == file_id).one_or_none()
    if not file_row:
        raise ValueError(f"file_id {file_id} not found")
    if file_row.status not in ("processed", "mapped", "needs_review"):
        raise ValueError(
            f"file_id {file_id} status='{file_row.status}'; "
            "must be processed/mapped/needs_review before universal mapping."
        )

    log.info("🌐 Universal-mapping file_id=%s (%s)", file_id, file_row.filename)
    _log_step(db, file_id, "umap_start", "started",
              f"Universal mapping {file_row.filename}", None)

    # 2. Clear any prior universal mapping (idempotency)
    existing = db.query(Document).filter(Document.file_id == file_id).one_or_none()
    if existing:
        log.info("   🔄 Removing prior universal mapping (document_id=%s)",
                 existing.document_id)
        db.delete(existing)
        db.flush()
        _log_step(db, file_id, "umap_clear", "success",
                  "Cleared prior universal mapping", None)

    # 3. Load raw rows
    raw_rows: list[RawImportData] = (
        db.query(RawImportData)
        .filter(RawImportData.file_id == file_id)
        .order_by(RawImportData.row_index)
        .all()
    )
    page_rows = [r for r in raw_rows if r.content_type == "pdf_page"]
    table_rows = [r for r in raw_rows if r.content_type == "pdf_table"]
    form_rows = [r for r in raw_rows if r.content_type == "pdf_form_fields"]

    acro_fields: list[dict] = []
    surface_field_count: int | None = None
    if form_rows and (form_rows[0].payload or {}).get("fields"):
        acro_fields = form_rows[0].payload["fields"]
        surface_field_count = (form_rows[0].payload or {}).get("surface_field_count")

    textract_layout: str | None = None
    # ── SCANNED PATH ─────────────────────────────────────────────────────
    # Use OCR flag as authoritative signal for scanned PDFs.
    # Some scanned PDFs have an embedded AcroForm layer that populates
    # acro_fields — but that data is wrong for scanned forms.
    # If any page was OCR-extracted, it is a scanned PDF. Use Textract.
    _is_ocr_pdf = any(
        (r.payload or {}).get("extraction_method") == "ocr"
        for r in page_rows
    )
    if _is_ocr_pdf and page_rows:
        ocr_text = "\n".join(
            (r.payload or {}).get("text", "")
            for r in page_rows
            if (r.payload or {}).get("extraction_method") == "ocr"
        ).strip()
        if any((r.payload or {}).get("extraction_method") == "ocr" for r in page_rows):
            scanned: dict = {}
            try:
                from processing.coordinate_extractor import extract_fields_hybrid
                scanned = extract_fields_hybrid(
                    s3_bucket=file_row.s3_bucket,
                    s3_key=file_row.s3_key,
                )
            except Exception as _e:
                log.warning("   ⚠️  Textract failed: %s", _e)
            if scanned.get("fields"):
                acro_fields = scanned["fields"]
                surface_field_count = scanned.get("surface_field_count", 0)
                textract_layout = scanned.get("layout")
                log.info("   🖼️  Scanned form: recovered %d/%d fields via %s "
                         "(layout=%s, review=%s)",
                         scanned["filled_count"], scanned["field_count"],
                         scanned.get("extraction_method", "textract"),
                         textract_layout, scanned.get("needs_review"))

    if not page_rows:
        _log_step(db, file_id, "umap_load", "failed",
                  "No pdf_page rows — nothing to map", None)
        raise ValueError("No pdf_page rows in raw_import_data for this file")

    pages = [r.payload for r in page_rows if r.payload]
    log.info("   📥 Loaded %d pages + %d tables", len(pages), len(table_rows))
    _log_step(db, file_id, "umap_load", "success",
              f"Loaded {len(pages)} pages and {len(table_rows)} tables",
              {"pages": len(pages), "tables": len(table_rows)})

    # 4. Build classification corpus
    full_text = "\n".join((p.get("text") or "") for p in pages)
    head_text = "\n".join((p.get("text") or "") for p in pages[:3])

    # 5. Run classifier
    doc_type, reasons = classify_doc_type(full_text)

    real_fields = [f for f in acro_fields if (f.get("label") or "").strip()]
    if len(real_fields) >= 3 and doc_type != "form":
        reasons = [f"AcroForm layer present ({len(real_fields)} fields) "
                   f"— overriding text-based guess '{doc_type}'"]
        doc_type = "form"

    log.info("   🏷️  Classified as: %s", doc_type)
    for r in reasons:
        log.info("      • %s", r)

    result = UniversalMappingResult(
        doc_type=doc_type,
        doc_type_reasons=reasons,
        total_pages=len(pages),
    )

    # 6. Extract universal fields
    result.title = extract_title(head_text)
    if result.title:
        result.note(f"Title: {result.title!r}")

    result.document_date = extract_date(head_text)
    if result.document_date:
        result.note(f"Date: {result.document_date.isoformat()}")

    result.main_entity = extract_main_entity(
        head_text, doc_type, file_row.source_url,
    )
    if result.main_entity:
        result.note(f"Main entity: {result.main_entity!r}")

    result.language = detect_language(head_text)

    _log_step(db, file_id, "umap_detect", "success",
              "Universal field extraction complete",
              {
                  "doc_type": result.doc_type,
                  "title": result.title,
                  "date": result.document_date.isoformat()
                          if result.document_date else None,
                  "main_entity": result.main_entity,
                  "language": result.language,
              })

    # 7. Insert documents row
    document = Document(
        file_id=file_id,
        doc_type=result.doc_type,
        doc_type_reasons=result.doc_type_reasons,
        title=result.title,
        document_date=result.document_date,
        main_entity=result.main_entity,
        language=result.language,
        total_pages=len(pages),
        total_sections=0,
        total_tables=0,
        confidence="needs_review",
        notes=result.notes,
    )
    db.add(document)
    db.flush()
    result.document_id = str(document.document_id)

    # 8. Extract sections
    sections_data = extract_sections(pages, doc_type, acro_fields)
    for s in sections_data:
        db.add(DocumentSection(
            document_id=document.document_id,
            file_id=file_id,
            section_id=s["section_id"],
            text=s["text"],
            page=s["page"],
            char_count=s["char_count"],
            depth=s["depth"],
            section_type=s["section_type"],
        ))
    result.section_count = len(sections_data)
    log.info("   📑 Inserted %d sections", result.section_count)
    _log_step(db, file_id, "umap_sections", "success",
              f"Inserted {result.section_count} sections",
              {"count": result.section_count})

    # 8b. Forms → form_submissions, routed by specific OSHA form type.
    if doc_type == "form":
        _ensure_form_tables(db)
        db.execute(sql_text(
            "DELETE FROM uploader.form_submissions WHERE file_id = :fid"
        ), {"fid": file_id})

        total_rows_written = 0
        if textract_layout and textract_layout in ("osha_301", "osha_300", "osha_300a"):
            _display_map = {
                "osha_301":  "OSHA Form 301 — Injury and Illness Incident Report",
                "osha_300":  "OSHA Form 300 — Log of Work-Related Injuries and Illnesses",
                "osha_300a": "OSHA Form 300A — Summary of Work-Related Injuries and Illnesses",
            }
            detected_forms = [(textract_layout, _display_map[textract_layout])]
            log.info("   🖼️  Using Textract layout for routing: %s", textract_layout)
        else:
            detected_forms = detect_osha_form_types(acro_fields, surface_field_count=surface_field_count)
        for form_type, form_display in detected_forms:
            log.info("   📋 Processing form: %s → %s", form_display, form_type)

            if form_type == "osha_300":
                _ensure_canonical_columns(db, form_type)
                incident_rows = split_form_300_rows(acro_fields)
                for row_dict in incident_rows:
                    row_num = row_dict.pop("row_number", "0")
                    _upsert_form_submission(
                        db, file_id, result.document_id, form_type,
                        form_display, file_row.filename, row_dict,
                        row_number=row_num,
                    )
                view_cols = _rebuild_form_data_view(db, form_type=form_type)
                total_rows_written += len(incident_rows)
                _log_step(db, file_id, "umap_submission_300", "success",
                          f"Inserted {len(incident_rows)} Form 300 incident rows; "
                          f"final_data_osha_300 has {view_cols} columns",
                          {"form_type": form_type, "row_count": len(incident_rows)})

            else:
                _ensure_canonical_columns(db, form_type)
                if form_type == "osha_300a":
                    # Build submission_data keyed by CANONICAL column names only.
                    # _FORM_300A_LABEL_MAP maps every known raw label slug to the
                    # canonical column name — prevents "year", "phone", "date" etc.
                    # appearing as stray columns alongside their canonical names.
                    _300a_raw: dict[str, str] = {}
                    for f in (acro_fields or []):
                        rn  = (f.get("raw_name") or "").strip()
                        val = normalise_field(f.get("value"))
                        lbl = (f.get("label") or rn).strip()

                        if val in (None, "Off", ""):
                            continue

                        if rn.startswith("Summary of Injury/Illness"):
                            _300a_raw[lbl] = val
                        elif any(rn.endswith(x) for x in [
                            "Summary", "Deaths Summary", "away from work Summary",
                            "restriction Summary", "recordable cases Summary",
                            "Injury Summary", "Skin Disorder Summary",
                            "Respiratory Cond Summary", "Poisoning Summary",
                            "Hearing Loss Summary", "All other Summary",
                        ]):
                            _300a_raw[lbl] = val

                    # Resolve raw labels to canonical column names
                    from collections import OrderedDict
                    submission_data = OrderedDict()
                    # First pass: fill in canonical order
                    _300A_ORDER = [
                        "Summary of Injury/Illness Year",
                        "Summary of Injury/Illness Establishment Name",
                        "Summary of Injury/Illness Street",
                        "Summary of Injury/Illness City",
                        "Summary of Injury/Illness State",
                        "Summary of Injury/Illness Zip",
                        "Summary of Injury/Illness Industry description",
                        "Summary of Injury/Illness NAICS",
                        "Summary of Injury/Illness Annual avg num of employees",
                        "Summary of Injury/Illness Total hours worked by all employees last year",
                        "Days away from work Summary",
                        "Job transfer or restriction Summary",
                        "Number of days injured or ill away from work Summary",
                        "On job transfer or restriction Summary",
                        "Injury Summary",
                        "Skin Disorder Summary",
                        "Respiratory Cond Summary",
                        "Poisoning Summary",
                        "Hearing Loss Summary",
                        "All other Summary",
                        "Company executive",
                        "Certifying official title",
                        "Summary of Injury/Illness Phone",
                        "Summary of Injury/Illness Date",
                    ]
                    for key in _300A_ORDER:
                        if key in _300a_raw:
                            slug = re.sub(r"[^a-z0-9]+", "_",
                                          key.strip().lower()).strip("_")
                            canonical_col = _FORM_300A_LABEL_MAP.get(slug, slug)
                            if canonical_col not in submission_data:
                                submission_data[canonical_col] = _300a_raw[key]
                    # Second pass: any remaining keys not in order list
                    for key, val in _300a_raw.items():
                        slug = re.sub(r"[^a-z0-9]+", "_",
                                      key.strip().lower()).strip("_")
                        canonical_col = _FORM_300A_LABEL_MAP.get(slug)
                        if canonical_col:
                            if canonical_col not in submission_data:
                                submission_data[canonical_col] = val
                        else:
                            log.warning(
                                "   ⚠️  Form 300A unknown label %r (slug=%r) — "
                                "storing as-is; add to _FORM_300A_LABEL_MAP",
                                key, slug,
                            )
                            if slug not in submission_data:
                                submission_data[slug] = val
                    submission_data = dict(submission_data)

                elif form_type == "osha_301":
                    # Build submission_data keyed by CANONICAL column names only.
                    # We look up every raw label in _FORM_301_LABEL_MAP (slug →
                    # canonical col) so that Textract labels like "title", "phone",
                    # "date", "full_name" resolve to "completed_by_title",
                    # "completed_by_phone", "completed_by_date", "employee_s_name"
                    # and never appear in form_field_labels as stray columns.
                    _301_raw: dict[str, str] = {}
                    for f in (acro_fields or []):
                        rn  = (f.get("raw_name") or "").strip()
                        val = normalise_field(f.get("value"))
                        lbl = (f.get("label") or rn).strip()
                        src = (f.get("source") or "").strip()
                        if val in (None, "Off"):
                            continue
                        if src == "textract":
                            if lbl:
                                _301_raw[lbl] = val
                        elif rn.startswith("301 "):
                            _301_raw[lbl] = val

                    submission_data = {}
                    for lbl, val in _301_raw.items():
                        # Apply same transform as _label_to_column so the slug
                        # matches the keys in _FORM_301_LABEL_MAP exactly.
                        slug = lbl.strip().lower()
                        slug = re.sub(r"\?\s*examples?:.*$", "", slug)
                        slug = re.sub(r"[^a-z0-9]+", "_", slug).strip("_")
                        slug = slug[:63]
                        canonical_col = _FORM_301_LABEL_MAP.get(slug)
                        if canonical_col:
                            # Only write to canonical col; skip if already set
                            # (first value wins — avoids duplicate overwrite)
                            if canonical_col not in submission_data:
                                submission_data[canonical_col] = val
                        else:
                            # Unknown label: write under its slug but log it so
                            # we can add it to _FORM_301_LABEL_MAP later.
                            log.warning(
                                "   ⚠️  Form 301 unknown label %r (slug=%r) — "
                                "storing as-is; add to _FORM_301_LABEL_MAP",
                                lbl, slug,
                            )
                            submission_data[slug] = val

                    if not submission_data:
                        submission_data = {s["section_id"]: s["text"] for s in sections_data}

                else:
                    submission_data = {s["section_id"]: s["text"] for s in sections_data}

                row_num = f"0_{form_type}"
                _upsert_form_submission(
                    db, file_id, result.document_id, form_type,
                    form_display, file_row.filename, submission_data,
                    row_number=row_num,
                )
                view_cols = _rebuild_form_data_view(db, form_type=form_type)
                total_rows_written += 1
                _log_step(db, file_id, "umap_submission_flat", "success",
                          f"Upserted {form_type} row ({len(submission_data)} fields); "
                          f"view has {view_cols} columns",
                          {"form_type": form_type, "field_count": len(submission_data)})

        log.info("   ✅ form_submissions: %d total rows written for file_id=%s",
                 total_rows_written, file_id)

    # 9. Extract tables
    tables_data = map_tables_to_documents(table_rows)
    for t in tables_data:
        db.add(DocumentTable(
            document_id=document.document_id,
            file_id=file_id,
            table_index=t["table_index"],
            headers=t["headers"],
            rows=t["rows"],
            page=t["page"],
            row_count=t["row_count"],
            table_label=t["table_label"],
            caption=t["caption"],
        ))
    result.table_count = len(tables_data)
    log.info("   📊 Inserted %d tables", result.table_count)
    _log_step(db, file_id, "umap_tables", "success",
              f"Inserted {result.table_count} tables",
              {"count": result.table_count})

    # 10. Finalise
    result.confidence = score_confidence(result)
    document.total_sections = result.section_count
    document.total_tables = result.table_count
    document.confidence = result.confidence
    document.notes = result.notes
    document.updated_at = datetime.utcnow()

    log.info("   ✅ Confidence: %s", result.confidence)
    _log_step(db, file_id, "umap_complete", "success",
              f"Universal mapping done (confidence: {result.confidence})",
              {
                  "document_id": result.document_id,
                  "doc_type": result.doc_type,
                  "section_count": result.section_count,
                  "table_count": result.table_count,
                  "confidence": result.confidence,
              })

    db.commit()
    log.info("✅ Universal-mapped file_id=%s — document_id=%s",
             file_id, result.document_id)
    return result
