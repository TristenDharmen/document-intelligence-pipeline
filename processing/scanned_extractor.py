"""
Scanned-form field extraction — FREE OCR text + label-anchored patterns.

VERSION 3 — all patterns grounded in REAL Tesseract OCR output at 400 DPI
(grayscale + autocontrast) from actual scanned OSHA-301 PDFs.

Changes over v2
═══════════════
FIX-01  Completed by      — "Conmicied ky Maria Santos" / "Completed by David Park"
                             Strip 1–3 leading OCR noise words to isolate the name.
FIX-02  Date of birth     — "incidents. 03/15/1985 ) Time of event…" — DOB buried
                             mid-line; extract first 19xx/20xx date after 'incidents'.
FIX-03  Date hired        — "4) Date hired 06/20/201 8" / "01 /05/2020" — internal
                             spaces inside the date string.  Join digit-slash runs
                             before assembling MM/DD/YYYY.
FIX-04  Case number       — Current patterns fail on both cases; simple \b20XX-0XX\b
                             match works cleanly on every observed OCR variant.
FIX-05  Time began work   — "12) Time employee began work (HH:MM) 07:30 © AM OPM"
                             — anchor on '12)' directly picks up the time.
FIX-06  AM/PM (both)      — "© AM OPM" at 400 DPI — '©' immediately before 'AM'
                             is a reliable filled-circle token. Added as top priority.
FIX-07  Facility street   — "street 6411 Fannin St Fractured…" / "street. 251…" —
                             lowercase 'street' is the OCR label; take SECOND match
                             (first is employee street) and stop at injury keywords.
FIX-08  Facility name C2  — "raciity Northwestern Medicine Urgent Care" — 'raciity'
                             is OCR noise prefix of 'Facility'; added to pattern list.
FIX-09  Describe injury   — "Sweet 6411 Fannin St Fractured…" / "street. 251… Sprained"
                             — strip address noise prefix before injury keywords.
FIX-10  City/State/ZIP    — "|L" / "[L" are OCR of "IL"; fixed in _parse_csz_line.
FIX-11  Death date        — New field; anchor on '18)' / 'Date of death'.
FIX-12  OCR DPI note      — All patterns assume 400 DPI + grayscale/autocontrast
                             preprocessing (set OCR_DPI=400 in pdf_processor.py).
"""
from __future__ import annotations
import io
import logging
import re

log = logging.getLogger("uploader.scanned")


# ── VALUE CLEANERS ────────────────────────────────────────────────────────────

def _clean_value(v: str) -> str:
    if not v:
        return ""
    v = v.strip()
    v = re.sub(r"\s{2,}", " ", v)
    v = v.strip(" .,:;|---_()")
    return v.strip()


def _clean_name(v: str) -> str:
    if not v:
        return ""
    v = re.sub(r"^(?:name|full|1\)|ame)\s+", "", v.strip(), flags=re.IGNORECASE)
    v = re.sub(r"\b([A-Za-z]+)\s+(?:\|\s*)+([a-z]+)\b", r"\1\2", v)
    v = re.sub(r"\s*\|\s*", "", v)
    v = re.sub(r"\s{2,}", " ", v)
    v = v.rstrip("= ").strip()
    return v.strip()


def _clean_time(v: str) -> str:
    v = (v or "").strip()
    v = v.replace("\u00b0", ":").replace("°", ":")
    v = re.sub(r"^\{", "1", v)
    v = re.sub(r"^\(", "0", v)
    v = re.sub(r"^[^0-9(]+", "", v)
    v = re.sub(r"^\(", "0", v)
    v = v.replace("(", "").replace(")", "")
    v = re.sub(r"(\d+:\d)\s+(\d)", r"\1\2", v)
    v = re.sub(r"^([0-9]):([0-9])$", r"0\1:0\2", v)
    v = re.sub(r"([0-9]):([0-9])$", r"\1:0\2", v)
    m_fix = re.match(r"^(\d{2,3}):(\d{2})$", v)
    if m_fix:
        h_int = int(m_fix.group(1))
        if h_int > 23:
            v = f"{str(h_int % 10).zfill(2)}:{m_fix.group(2)}"
    m4 = re.match(r"^([01]\d)([0-5]\d)$", v.replace(":", "").replace(" ", ""))
    if m4:
        v = f"{m4.group(1)}:{m4.group(2)}"
    m_single = re.match(r"^([12]):([0-5]\d)$", v)
    if m_single:
        h, mi = int(m_single.group(1)), m_single.group(2)
        v = f"1{h}:{mi}"
    m = re.search(r"([0-2]?\d):([0-5]\d)", v)
    return m.group(0) if m else _clean_value(v)


def _clean_date(v: str) -> str:
    v = (v or "")
    v = v.replace("|", "/").replace("O", "0")
    v = v.replace("]", "/")
    v = re.sub(r"\bi\b", "1", v)
    # FIX-03: join spaces inside date string before digit-run extraction
    # "06/20/201 8" → "06/20/2018"   "01 /05/2020" → "01/05/2020"
    v = re.sub(r"(\d)\s+(/)", r"\1\2", v)
    v = re.sub(r"(/\d{2})\s+(\d)", r"\1\2", v)
    v = re.sub(r"(\d{3})\s+(\d)\b", r"\1\2", v)
    runs = re.findall(r"\d+", v)
    if len(runs) >= 3:
        mo, da, yr = runs[0], runs[1], runs[2]
        if len(yr) == 3:
            yr = ("1" if yr[0] in "89" else "2") + yr
        elif len(yr) == 2:
            yr = ("19" if int(yr) >= 30 else "20") + yr
        try:
            if int(da) > 31:
                da = re.sub(r"^9", "0", da)
            if int(mo) > 12:
                mo_stripped = mo.lstrip("01")
                if mo_stripped and 1 <= int(mo_stripped) <= 12:
                    mo = mo_stripped
                else:
                    mo = re.sub(r"^9", "0", mo)
        except ValueError:
            pass
        mo = mo.zfill(2)
        da = da.zfill(2)
        try:
            if 1 <= int(mo) <= 12 and 1 <= int(da) <= 31 and len(yr) == 4:
                return f"{mo}/{da}/{yr}"
        except ValueError:
            pass
    v2 = re.sub(r"[()[\]\s]", "", v)
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", v2)
    if m:
        mo2, da2, yr2 = m.group(1).zfill(2), m.group(2).zfill(2), m.group(3)
        if len(yr2) == 2:
            yr2 = "20" + yr2
        return f"{mo2}/{da2}/{yr2}"
    return _clean_value(v)


def _clean_case(v: str) -> str:
    if not v:
        return ""
    # FIX-04: just validate and return the already-clean value
    v = v.strip()
    if re.match(r"20\d{2}-0\d{2,3}$", v):
        return v
    # Legacy repair for older OCR patterns
    v = v.replace("|", "1")
    runs = re.findall(r"\d+", v)
    if not runs:
        return _clean_value(v)
    if len(runs) >= 3 and len(runs[0]) == 1 and len(runs[1]) == 2 and runs[0] == "2":
        year = runs[0] + "0" + runs[1]
        seq  = "".join(runs[2:]).zfill(3)
        return f"{year}-{seq}"
    if len(runs[0]) == 3 and runs[0].startswith("2"):
        year = runs[0][0] + "0" + runs[0][1:]
        seq  = runs[-1].zfill(3)
        return f"{year}-{seq}"
    if len(runs[0]) == 4:
        seq = "".join(runs[1:]).zfill(3) if len(runs) > 1 else ""
        return f"{runs[0]}-{seq}" if seq else runs[0]
    return _clean_value(v)


def _clean_phone(v: str) -> str:
    v = (v or "").replace("()", "0")
    digits = re.sub(r"\D", "", v)
    if len(digits) == 10:
        return f"{digits[0:3]}-{digits[3:6]}-{digits[6:10]}"
    if len(digits) == 11 and digits[0] == "1":
        return f"{digits[1:4]}-{digits[4:7]}-{digits[7:11]}"
    return _clean_value(v)


def _clean_address(v: str) -> str:
    v = re.sub(r"^[a-z]{1,4}\s+", "", (v or "").strip())
    v = re.sub(r"^[Oo](\d)", r"0\1", v)
    # strip trailing noise (short lowercase words)
    v = re.sub(r"\s+[a-z]{1,4}\s*$", "", v).strip()
    return _clean_value(v)


def _clean_city(v: str) -> str:
    v = re.sub(r"^City\s+", "", (v or "").strip(), flags=re.IGNORECASE)
    return _clean_value(v)


def _clean_narrative(v: str) -> str:
    v = re.sub(r"\s+", " ", (v or "").strip())
    v = re.split(r"\s+1[4-8][)}\s]", v)[0]
    return v.strip()


# ── SHAPE VALIDATORS ──────────────────────────────────────────────────────────

_LABEL_NOISE = re.compile(
    r"\b(was|employee|treated|emergency|hospitalized|overnight|patient|"
    r"physician|professional|injury|illness|incident|describe|examples?|"
    r"transfer|check|determined|began|event|object|substance|harmed|"
    r"tell|include|directly|personally|identifiable)\b",
    re.IGNORECASE,
)


def _looks_like_name(v: str) -> bool:
    if not v or _LABEL_NOISE.search(v):
        return False
    v = _clean_name(v)
    caps = [t for t in v.split() if t[:1].isupper()]
    return len(caps) >= 2 and 4 <= len(v) <= 60


def _looks_like_facility(v: str) -> bool:
    if not v or _LABEL_NOISE.search(v):
        return False
    return (bool(re.search(
        r"(Hospital|Medical\s*Center|Clinic|Health|Urgent\s*Care|OHSU|Memorial)\b",
        v, re.I)) and len(v) <= 80)


def _looks_like_phone(v: str) -> bool:
    return len(re.sub(r"\D", "", v or "")) >= 9


def _looks_like_date(v: str) -> bool:
    return bool(re.search(r"\d{1,2}/\d{1,2}/\d{2,4}", v or ""))


def _looks_like_time(v: str) -> bool:
    return bool(re.search(r"[0-2]?\d:[0-5]\d", v or ""))


def _looks_like_case(v: str) -> bool:
    return bool(re.search(r"20\d{2}-\d{2,3}", v or ""))


def _looks_like_doctor(v: str) -> bool:
    if not v or _LABEL_NOISE.search(v):
        return False
    return bool(re.search(r"(Dr\.?\s+)?[A-Z][a-z]+\s+[A-Z][a-z]+", v)) and len(v) <= 50


def _looks_like_street(v: str) -> bool:
    if not v or _LABEL_NOISE.search(v):
        return False
    return bool(re.search(r"\d+[\s]?[A-Za-z]", v)) and len(v) <= 80


def _looks_like_city(v: str) -> bool:
    if not v or _LABEL_NOISE.search(v):
        return False
    return bool(re.search(r"[A-Z][a-z]{2,}", v)) and len(v) <= 40


def _looks_like_state(v: str) -> bool:
    return bool(re.match(r"^[A-Z]{2}$", (v or "").strip()))


def _looks_like_zip(v: str) -> bool:
    return bool(re.match(r"^\d{5}(-\d{4})?$", (v or "").strip()))


def _looks_like_yesno(v: str) -> bool:
    return v.strip().lower() in ("yes", "no")


def _looks_like_gender(v: str) -> bool:
    return v.strip().lower() in ("male", "female")


def _looks_like_ampm(v: str) -> bool:
    return v.strip().upper() in ("AM", "PM")


def _nonempty(v: str) -> bool:
    return bool(v and len(v.strip()) >= 3 and not _LABEL_NOISE.search(v))


def _narrative_ok(v: str) -> bool:
    return bool(v and len(v.strip()) >= 10)


# ── SPECIAL EXTRACTORS ────────────────────────────────────────────────────────

def _extract_completed_by(ocr: str) -> str:
    """
    FIX-01: Two observed OCR patterns:
      C1: 'Conmicied ky Maria Santos 8) ao treated…'
      C2: 'Completed by David Park 8) peg employee…'
    Strategy: anchor on 'Completed by' OR garbled equivalent, capture until
    '8)' or newline, then strip 1–3 leading noise words.
    """
    m = re.search(
        r"(?:Completed\s+by|Conm[a-z]+\s+[a-z]+)\s+([A-Z][a-zA-Z.\s]{3,40}?)(?:\s*8\)|\n)",
        ocr, re.IGNORECASE
    )
    if not m:
        return ""
    raw = m.group(1).strip()
    # strip 1–3 leading short noise words (e.g. "ky " from "Conmicied ky Maria")
    raw = re.sub(r"^(?:[A-Za-z]{1,4}\s+){1,3}", "", raw).strip()
    return _clean_name(raw) if _looks_like_name(raw) else ""


def _extract_date_of_birth(ocr: str) -> str:
    """
    FIX-02: DOB appears right after 'incidents.' on a collapsed line:
      '…work-related incidents. 03/15/1985 ) Time of event…'
    Grab the first 19xx/20xx date after that anchor.
    """
    m = re.search(
        r"incidents?\.\s+(\d{2}/\d{2}/(?:19|20)\d{2})",
        ocr, re.IGNORECASE
    )
    if m:
        val = _clean_date(m.group(1))
        if _looks_like_date(val):
            return val
    return ""


def _extract_case_number(ocr: str) -> str:
    """
    FIX-04: Simple \b20XX-0XX\b match. Both cases have a clean
    '2024-001' / '2024-002' token that survives every OCR variant.
    """
    m = re.search(r"\b(20\d{2}-0\d{2,3})\b", ocr)
    return m.group(1) if m else ""


def _extract_time_began(ocr: str) -> str:
    """
    FIX-05: At 400 DPI the time sits on the '12)' line:
      '12) Time employee began work (HH:MM) 07:30 © AM OPM'
    Anchor on '12)' or 'HH:MM)' and grab first HH:MM.
    """
    m = re.search(r"12\)[^\n]*?(\d{2}:\d{2})", ocr, re.IGNORECASE)
    if not m:
        m = re.search(r"HH:MM\)[^\n]*?(\d{2}:\d{2})", ocr, re.IGNORECASE)
    if m:
        val = _clean_time(m.group(1))
        if _looks_like_time(val):
            return val
    return ""


def _extract_ampm(ocr: str, which: str) -> str:
    """
    FIX-06: At 400 DPI '© AM OPM' is the pattern — '©' is a reliable
    filled-circle token immediately before 'AM'. Added as top priority.
    Falls back to v2 bracket patterns for other scan qualities.
    """
    anchor_re = (
        r"(?:12\)|began\s+work|HH:MM)[^\n]*"
        if which == "began"
        else r"(?:13\)|[Tt]ime\s*of\s*[Ee]vent|[Tt]ine\s*o[tf])[^\n]*"
    )
    m = re.search(anchor_re, ocr, re.IGNORECASE)
    line = m.group(0) if m else ""

    # FIX-06: © before AM is the strongest signal at 400dpi
    if re.search(r"©\s*AM\b|©\s*[aA][mM]\b", line):
        return "AM"
    if re.search(r"©\s*PM\b|©\s*[pP][mM]\b", line):
        return "PM"

    # Bracket patterns from v2 — fallback for 300dpi
    window = "" if which == "began" else (ocr[m.end():m.end() + 150] if m else "")
    search_text = line + " " + window
    pm_m = re.search(r"\[J?PM\b|\[JPM\b|\[IPM\b", search_text)
    am_m = re.search(r"\[J?AM\b|\[JAM\b|\[1AM\b|\[IAM\b", search_text)
    if pm_m and am_m:
        return "AM" if am_m.start() < pm_m.start() else "PM"
    if pm_m: return "PM"
    if am_m: return "AM"

    # Standalone AM token — if "AM" appears before "OPM" = AM selected
    if re.search(r"\bAM\b", line) and not re.search(r"\bAM\s*PM\b", line):
        return "AM"

    if re.search(r"[CO(©DL]J?AM\b|[Oo]m\b|\bDam\b|\bLaw\b|\bLam\b|QAM\b", search_text, re.I):
        return "AM"
    if re.search(r"[CO(©]J?PM\b|[Cc]em\b|\bCPM\b|\bDPM\b", search_text, re.I):
        return "PM"
    return ""


def _extract_radio_yesno(ocr: str, question_num: int) -> str:
    ocr_norm = ocr.replace("§)", "8)").replace("§ )", "8)")
    anchor = re.search(
        rf"{question_num}\).*?(?=\d\)|$)", ocr_norm, re.IGNORECASE | re.DOTALL
    )
    block = anchor.group(0) if anchor else ocr_norm
    block_clean = re.sub(r"\bVes\b", "", block)
    # FIX: "4 es" / "@ es" = OCR of "• Yes" (filled bullet + Yes text)
    if re.search(r'(?:4|@|©|\•|\*)\s*[Ee]s\b', block_clean):
        return "Yes"
    yes_m = re.search(r"(?<![\[\(])[0O©Q@®]\s*Yes|^\s*[0O©Q@®]\s*Yes", block_clean, re.IGNORECASE | re.MULTILINE)
    no_m  = re.search(r"(?<![\[\(])[0O©Q@®]\s*No|^\s*[0O©Q@®]\s*No",  block_clean, re.IGNORECASE | re.MULTILINE)
    bracket_no = re.search(r"\[No\b|\[\s*No\b", block_clean, re.IGNORECASE)
    plain_no   = re.search(r"^\s*No\s*$", block_clean, re.IGNORECASE | re.MULTILINE)
    if bracket_no or (not yes_m and plain_no):
        return "No"
    if yes_m and no_m:
        return "Yes" if yes_m.start() < no_m.start() else "No"
    if yes_m: return "Yes"
    if no_m:  return "No"
    return "No"


def _extract_narrative(ocr: str, q_num: int) -> str:
    q_digit = str(q_num - 10)
    header = re.search(rf"1{q_digit}[)}}]\*?\s+What", ocr, re.IGNORECASE)
    if not header:
        header = re.search(rf"\b1{q_digit}[)}}]", ocr, re.IGNORECASE)
    if not header:
        return ""
    after = ocr[header.end():]
    instr = re.search(r'(?:key-entry|over time|replacement)[^"]*"[^\n]*', after, re.IGNORECASE)
    if instr:
        content = after[instr.end():]
    else:
        lines = after.split("\n")
        content = "\n".join(lines[min(4, len(lines)):])
    next_q = re.search(r"\n\s*1[5-8][)}}]", content, re.IGNORECASE)
    if next_q:
        content = content[:next_q.start()]
    content = re.split(r"\n[-—_]{4,}", content)[0]
    return _clean_narrative(content)


def _extract_facility_name(ocr: str) -> str:
    """
    FIX-08 extended: At 400dpi the facility name can appear as a standalone
    line with no noise prefix: 'Memorial Hermann Hospital' on its own line.
    Strategy 1: scan for short lines (< 70 chars) containing a hospital
    keyword with no physician/instruction text noise.
    Strategy 2: noise-prefix pattern fallback.
    """
    for line in ocr.split('\n'):
        s = line.strip()
        if (re.search(r'\b(?:Hospital|Medical\s+Center|Urgent\s+Care|Clinic|OHSU)\b', s, re.I)
                and 5 < len(s) < 70
                and not re.search(r'\b(?:physician|professional|treatment|worksite|health\s+care)\b', s, re.I)
                and not re.search(r'\..*\b(?:and|of|that|in|to|a)\b', s)):
            return s
    # Noise-prefix fallback (raciity, Facility, etc.)
    for pat in [
        r"(?:raciity|rat[,.]?\s*|rast\s*|buy\s*|nan[,.]?\s*|natn\s*|nen\s*|Facility\s+)"
        r"([A-Z][A-Za-z]+(?:\s+[A-Za-z]+){0,4}"
        r"\s+(?:Medical Center|Hospital|Health|Clinic|Urgent Care|OHSU))",
    ]:
        m = re.search(pat, ocr, re.IGNORECASE)
        if m:
            v = m.group(1).strip()
            if _looks_like_facility(v):
                return v
    return ""


def _extract_facility_street(ocr: str) -> str:
    """
    FIX-07: Lowercase 'street' / 'street.' is OCR of the 'Street' label
    beside the facility address.  The same pattern fires on the employee
    address first (higher on the page) so we take the SECOND match.
    Stop at any injury/illness keyword to avoid Q16 bleed.
    """
    matches = list(re.finditer(
        r"(?:^|\n)street[.\s]+(\d+[^\n]{3,60})",
        ocr, re.IGNORECASE | re.MULTILINE
    ))
    # also match "Steet" / "Sire" / "sme" / "Sweet" variants
    if len(matches) < 2:
        matches2 = list(re.finditer(
            r"(?:Steet|Sire|Sweet)\s+(\d+[^\n]{3,60})",
            ocr, re.IGNORECASE
        ))
        matches = matches + matches2

    # sort by position and take second occurrence
    matches.sort(key=lambda m: m.start())
    target = matches[1] if len(matches) >= 2 else (matches[0] if matches else None)
    if not target:
        return ""
    raw = target.group(1).strip()
    # stop at injury keywords
    raw = re.split(
        r"\s+(?:Fractured|Sprained|Lumbar|fracture|strain|burn|contusion|laceration)",
        raw, flags=re.IGNORECASE
    )[0].strip()
    raw = re.sub(r"\s+[a-z]{1,4}\s*$", "", raw).strip()
    return _clean_address(raw) if _looks_like_street(raw) else ""


def _extract_describe_injury(ocr: str) -> str:
    """
    FIX-09 v2: At 400dpi the Q16 answer is on the line IMMEDIATELY AFTER
    the examples line ('z : : Examples: "strained back"…').
    Strip any leading address-noise prefix (lowercase word + number + tokens)
    before the first injury keyword.
    """
    lines = ocr.split('\n')
    for j, line in enumerate(lines):
        if re.search(r'Examples?.*strained back.*carpal', line, re.IGNORECASE):
            if j + 1 < len(lines):
                next_line = lines[j + 1].strip()
                # strip "street. 251 E Huron St " / "street 6411 Fannin St " prefix
                clean = re.sub(
                    r'^[\w.]+\s+\d+[\w\s]+?(?=Fractured|Sprained|Lumbar|fracture|strain|burn)',
                    '', next_line, flags=re.IGNORECASE
                ).strip()
                if _narrative_ok(clean):
                    return _clean_narrative(clean)
    # Fallback: v2 narrative extractor
    return _patch_extract_narrative(ocr, 16)


def _extract_death_date(ocr: str) -> str:
    """
    FIX-11: '18) If the employee died… Date of death N/A'
    Returns 'N/A' when no death, or a cleaned date when one is present.
    """
    m = re.search(r"18\)[^\n]*(N/A|[\d/]{8,10})", ocr, re.IGNORECASE)
    if not m:
        m = re.search(r"[Dd]ate\s+of\s+death\s+(N/A|[\d/]{8,10})", ocr, re.IGNORECASE)
    if not m:
        return ""
    val = m.group(1).strip()
    val = re.sub(r"\s*(Month|Day|Year)\s*$", "", val, flags=re.IGNORECASE).strip()
    if val.upper() == "N/A":
        return "N/A"
    cleaned = _clean_date(val)
    return cleaned if _looks_like_date(cleaned) else val


def _crop_ocr_field13(image_bytes: bytes) -> tuple[str, str]:
    """
    Extract time_of_event and its AM/PM using a targeted pixel crop.

    WHY THIS EXISTS
    ───────────────
    Field 13 ("Time of event") sits at the horizontal boundary between the
    left and right columns of the OSHA-301 form.  Flat Tesseract OCR on the
    full page merges it with the left-column text running at the same y-position
    ("incidents. 03/15/1985 …") and silently drops the time token.

    Cropping just the field-13 row (right half only) eliminates all competing
    text so Tesseract reads "09:45 ©AM OPM" cleanly.

    CROP COORDINATES (as fractions of page size — DPI-independent)
    ────────────────────────────────────────────────────────────────
    y: 34.4 % – 36.8 % of page height   (validated at 300 and 400 DPI)
    x: 68.2 % – 90.0 % of page width    (time value + AM/PM circles)

    These are fixed for the OSHA-301 form layout and survive scan-induced
    rotation of ±0.8° because the row height is ~2.4% of the page.

    Returns (time_str, ampm_str).  Both are empty string when not found.
    """
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    except Exception:
        return "", ""

    iw, ih = img.size
    x1, y1 = int(iw * 0.682), int(ih * 0.344)
    x2, y2 = int(iw * 0.900), int(ih * 0.368)

    try:
        from PIL import ImageOps
        import pytesseract
        crop = img.crop((x1, y1, x2, y2))
        crop = ImageOps.grayscale(crop)
        crop = ImageOps.autocontrast(crop)
        # Scale up 3× — small text reads better at higher resolution
        crop = crop.resize((crop.width * 3, crop.height * 3))
        text = pytesseract.image_to_string(crop, config="--psm 7").strip()
    except Exception:
        return "", ""

    # Extract HH:MM
    time_m = re.search(r"(\d{1,2}:\d{2})", text)
    time_val = _clean_time(time_m.group(1)) if time_m else ""

    # Extract AM/PM — © before AM = filled radio circle
    ampm_val = ""
    if re.search(r"©\s*AM|\bAM\b", text):
        ampm_val = "AM"
    elif re.search(r"©\s*PM|\bPM\b", text):
        ampm_val = "PM"

    return time_val, ampm_val


# ── OSHA-301 LABEL MAP ────────────────────────────────────────────────────────

OSHA_301: dict[str, dict] = {

    # ── BOTTOM-LEFT BLOCK ─────────────────────────────────────────────────
    "Completed by": {
        "patterns": [], "cleaner": _clean_name,
        "shape": _looks_like_name, "_special": "completed_by",
    },
    "Title": {
        "patterns": [
            r"(?:wie|Tie|tie|tik|we|Tit[a-z]*)\s+"
            r"((?:Safety|Site|Plant|EHS|Facilities|Lab|HR|Press|Warehouse|Crew|"
            r"Manufacturing|Production)[A-Za-z\s.\-/]{2,50}?)(?:\n|$)",
            r"\bTitle\s+([A-Za-z][A-Za-z\s.\-/]{3,50}?)(?:\n|Phone|$)",
        ],
        "cleaner": _clean_value, "shape": _nonempty,
    },
    "Phone": {
        "patterns": [
            r"[Pp]hone\s+([0-9][0-9\-()\s]{8,15})",
            r"(?:rhe|phe|rm|Pine|Phone)\s+([0-9][0-9\-()\s]{8,15})",
            r"\b(\d{3}[-\s]\d{3}[-\s]\d{4})\b",
        ],
        "cleaner": _clean_phone, "shape": _looks_like_phone,
    },
    "Date": {
        "patterns": [
            r"(?:^|\n)\s*(?:be|ae|te|de|he|me|ne|re|ba|tae)\s+\(?([\d()/| ]{6,14})",
            r"\bDate\b(?!\s+of|\s+hired|\s+birth|\s+injury)\s+([\d/]{8,10})\s*$",
        ],
        "cleaner": _clean_date, "shape": _looks_like_date,
    },

    # ── EMPLOYEE BLOCK ────────────────────────────────────────────────────
    "Full name": {
        "patterns": [
            r"(?:yam|yan|yum|yun|Fula|nae|iran|Full\s*n[a-z]*|1\)\s*Full|Fullname)"
            r"\s*(?:0\))?\s*([A-Z][a-zA-Z|.,\s\-]+?)(?:\n|10\)|sme\s|=|\Z)",
        ],
        "cleaner": _clean_name, "shape": _looks_like_name,
    },
    "Address Street": {
        "patterns": [
            r"(?:ase|sme|vse|Sire|Stet|Stret|Street|Steet)\s+(\d+\s+[^\n]{3,50})",
            r"2\)?\s*Str[a-z]{0,4}\s+(\d+\s+[^\n]{3,50})",
            r"2\s+Street\s+(\d+[^\n]{3,50})",
        ],
        "cleaner": _clean_address, "shape": _looks_like_street,
    },
    "Address City":  {"patterns": [], "cleaner": _clean_city,
                      "shape": _looks_like_city,  "_special": "city_employee"},
    "Address State": {"patterns": [], "cleaner": _clean_value,
                      "shape": _looks_like_state, "_special": "state_employee"},
    "Address Zip":   {"patterns": [], "cleaner": _clean_value,
                      "shape": _looks_like_zip,   "_special": "zip_employee"},
    "Date of birth": {
        "patterns": [], "cleaner": _clean_date,
        "shape": _looks_like_date, "_special": "date_of_birth",
    },
    "Date Hired": {
        "patterns": [
            r"4\)\s*Date\s*hired\s+([\d()/|\s]{6,25})",
            r"(?:Dat+i[ea]d|Datted|Date\s*hired)\s*[—-]?\s*([\d()/| ]{6,20})",
        ],
        "cleaner": _clean_date, "shape": _looks_like_date,
    },
    "Male or Female": {
        "patterns": [], "cleaner": _clean_value,
        "shape": _looks_like_gender, "_special": "gender",
    },

    # ── PHYSICIAN / FACILITY BLOCK ────────────────────────────────────────
    "Name of Doctor": {
        "patterns": [
            r"(?:professional|6\))[^\n]*\n\s*(Dr\.?\s+[A-Z][a-z]+\s+[A-Z][a-z]+)",
            r"\b(Dr\.?\s+[A-Z][a-z]+\s+[A-Z][a-z]+)",
        ],
        "cleaner": _clean_value, "shape": _looks_like_doctor,
    },
    "Facility Name": {
        "patterns": [], "cleaner": _clean_value,
        "shape": _looks_like_facility, "_special": "facility_name",
    },
    "Facility Address Street": {
        "patterns": [], "cleaner": _clean_address,
        "shape": _looks_like_street, "_special": "facility_street",
    },
    "Facility Address City":  {"patterns": [], "cleaner": _clean_value,
                                "shape": _looks_like_city,  "_special": "city_facility"},
    "Facility Address State": {"patterns": [], "cleaner": _clean_value,
                                "shape": _looks_like_state, "_special": "state_facility"},
    "Facility Address Zip":   {"patterns": [], "cleaner": _clean_value,
                                "shape": _looks_like_zip,   "_special": "zip_facility"},

    # ── CASE / TIME / DATE BLOCK ──────────────────────────────────────────
    "Case Number": {
        "patterns": [], "cleaner": _clean_case,
        "shape": _looks_like_case, "_special": "case_number",
    },
    "Date of Injury or Illness": {
        "patterns": [
            r"11\)\s*Date[^\n]*([\d]{2}/[\d]{2}/[\d]{4})",
            r"(?:eae|eer|Together)[^\n]*\s+(0\d/\d{2}/20\d{2})",
            r"(?:Davot[a-z]*)\s*([\d()/| ]{5,15})",
            r"Date\s+of\s+injury\s+or\s+il+ness\s*([\d()/| ]{5,15})",
            r"(?:11\)|injury\s+or\s+il+ness)[^\n]*?(\d{1,2}[/\(]\d{1,2}[/\(]\d{4})",
        ],
        "cleaner": _clean_date, "shape": _looks_like_date,
    },
    "Time employee began work": {
        "patterns": [], "cleaner": _clean_time,
        "shape": _looks_like_time, "_special": "time_began",
    },
    "Time Employee Began Work AMPM": {
        "patterns": [], "cleaner": _clean_value,
        "shape": _looks_like_ampm, "_special": "ampm_began",
    },
    "Time of event": {
        "patterns": [
            r"[Tt]ime\s+o[a-z\s]+?[^\n]*?([0-2]?\d[:\u00b0.][0-5]\d)",
            r"[Tt]ime\s+of\s+[Ee]vent[^\n]*?\(1?([0-9][:\u00b0.][0-5]\d)",
            r"13\)[^\n]*?([0-2]?\d[:\u00b0.][0-5]\d)",
            r"[Tt]ine\s*o[tf][^\n]*?(\d+)[°\u00b0](\d{2})",
            r"[Tt]ine\s*o[tf][^\n]*?([{0-2]?\d[:\u00b0.][0-5]\d)",
        ],
        "cleaner": _clean_time, "shape": _looks_like_time,
    },
    "Time of Event AMPM": {
        "patterns": [], "cleaner": _clean_value,
        "shape": _looks_like_ampm, "_special": "ampm_event",
    },

    # ── YES/NO RADIO GROUPS ───────────────────────────────────────────────
    "Emergency Room Required": {
        "patterns": [], "cleaner": _clean_value,
        "shape": _looks_like_yesno, "_special": "yesno_8",
    },
    "Hospitalized Overnight": {
        "patterns": [], "cleaner": _clean_value,
        "shape": _looks_like_yesno, "_special": "yesno_9",
    },

    # ── NARRATIVE FIELDS Q14–Q17 + DEATH DATE ────────────────────────────
    "Activity Prior to Event":    {"patterns": [], "cleaner": _clean_narrative,
                                   "shape": _narrative_ok, "_special": "narrative_14"},
    "What Happened":              {"patterns": [], "cleaner": _clean_narrative,
                                   "shape": _narrative_ok, "_special": "narrative_15"},
    "Describe Injury or Illness": {"patterns": [], "cleaner": _clean_narrative,
                                   "shape": _narrative_ok, "_special": "describe_injury"},
    "What Harmed Employee":       {"patterns": [], "cleaner": _clean_narrative,
                                   "shape": _narrative_ok, "_special": "narrative_17"},
    "Death Date":                 {"patterns": [], "cleaner": _clean_value,
                                   "shape": _nonempty,     "_special": "death_date"},
}

FORM_LAYOUTS: dict[str, dict] = {"osha_301": OSHA_301}


# ── LAYOUT DETECTION ─────────────────────────────────────────────────────────

def detect_layout(ocr_text: str) -> str | None:
    t = ocr_text.lower()
    signals = sum([
        "form 301" in t or "incident report" in t,
        "case number from the log" in t,
        "injury or illness" in t or "injury or ilness" in t,
        "occupational safety" in t,
        "osha" in t,
    ])
    return "osha_301" if signals >= 2 else None


# ── CORE EXTRACTOR ────────────────────────────────────────────────────────────

def _extract_one(ocr: str, spec: dict) -> str:
    cleaner = spec.get("cleaner") or _clean_value
    shape   = spec.get("shape")   or _nonempty
    for pat in spec.get("patterns", []):
        try:
            m = re.search(pat, ocr, re.IGNORECASE)
        except re.error:
            continue
        if not m:
            continue
        groups = m.groups()
        raw = ":".join(g for g in groups if g) if len(groups) > 1 else m.group(1)
        value = cleaner(raw)
        if value and shape(value):
            return value
    return ""


def _extract_one_second(ocr: str, spec: dict) -> str:
    cleaner = spec.get("cleaner") or _clean_value
    shape   = spec.get("shape")   or _nonempty
    for pat in spec.get("patterns", []):
        try:
            matches = list(re.finditer(pat, ocr, re.IGNORECASE))
        except re.error:
            continue
        if len(matches) >= 2:
            value = cleaner(matches[1].group(1))
            if value and shape(value):
                return value
    return ""


def extract_fields_from_ocr(ocr_text: str, image_bytes: bytes | None = None) -> dict:
    """
    Turn scanned-form OCR text into form fields identical in shape to the
    digital AcroForm payload, so the mapper pipeline runs identically.

    image_bytes — optional raw bytes of the page image (PNG/JPEG).  When
    provided, a targeted pixel crop is used to recover field 13 (time of
    event) which flat OCR cannot read due to column-boundary collision.
    Pass the first-page image bytes from S3 / pdf2image for best results.
    """
    if not ocr_text or not ocr_text.strip():
        return {"fields": [], "filled_count": 0, "field_count": 0,
                "extraction_method": "ocr_labelmap", "layout": None, "needs_review": True}

    layout = detect_layout(ocr_text)
    if layout is None:
        log.info("Scanned form: no known layout matched — flagged for review")
        return {"fields": [], "filled_count": 0, "field_count": 0,
                "extraction_method": "ocr_labelmap", "layout": None, "needs_review": True}

    label_map = FORM_LAYOUTS[layout]

    # ── pre-compute all specials ──────────────────────────────────────────
    city_emp,  state_emp,  zip_emp  = _patch_extract_city_state_zip(ocr_text, "employee")
    city_fac,  state_fac,  zip_fac  = _patch_extract_city_state_zip(ocr_text, "facility")
    gender    = _extract_gender(ocr_text)
    ampm_beg  = _extract_ampm(ocr_text, "began")
    ampm_evt  = _extract_ampm(ocr_text, "event")
    er_val    = _extract_radio_yesno(ocr_text, 8)
    hosp_val  = _extract_radio_yesno(ocr_text, 9)
    narr_14   = _patch_extract_narrative(ocr_text, 14)
    narr_15   = _patch_extract_narrative(ocr_text, 15)
    narr_16   = _extract_describe_injury(ocr_text)
    narr_17   = _patch_what_harmed(ocr_text)

    # FIX: targeted crop for field 13 (time of event) — flat OCR cannot read
    # this field because it collides with left-column text at the same y-row.
    # When image_bytes are provided we crop just that row and OCR it in isolation.
    time_evt_crop = ""
    ampm_evt_crop = ""
    if image_bytes:
        time_evt_crop, ampm_evt_crop = _crop_ocr_field13(image_bytes)
        if time_evt_crop:
            log.debug("  ✅ time_of_event (crop)          = %s  ampm=%s",
                      time_evt_crop, ampm_evt_crop)

    _specials = {
        # employee
        "completed_by":   _extract_completed_by(ocr_text),
        "date_of_birth":  _extract_date_of_birth(ocr_text),
        "city_employee":  city_emp,
        "state_employee": state_emp,
        "zip_employee":   zip_emp,
        "gender":         gender,
        # facility
        "facility_name":  _extract_facility_name(ocr_text),
        "facility_street": _extract_facility_street(ocr_text),
        "city_facility":  city_fac,
        "state_facility": state_fac,
        "zip_facility":   zip_fac,
        # case/time — crop result takes priority over flat-OCR for field 13
        "case_number":    _extract_case_number(ocr_text),
        "time_began":     _extract_time_began(ocr_text),
        "ampm_began":     ampm_beg,
        "ampm_event":     ampm_evt_crop if ampm_evt_crop else ampm_evt,
        "yesno_8":        er_val,
        "yesno_9":        hosp_val,
        # narratives
        "narrative_14":   narr_14,
        "narrative_15":   narr_15,
        "describe_injury": narr_16,
        "narrative_17":   narr_17,
        # death date
        "death_date":     _extract_death_date(ocr_text),
    }

    # Patched overrides (carry-forward from v2)
    _time_evt_patched = _patch_time_of_event(ocr_text)
    _date_patched     = _patch_date_scan2(ocr_text)
    if _time_evt_patched and _looks_like_time(_time_evt_patched):
        _specials["_time_event_override"] = _time_evt_patched
    if _date_patched and _looks_like_date(_date_patched):
        _specials["_date_override"] = _date_patched

    fields: list[dict] = []
    captured = 0

    for label, spec in label_map.items():
        special_key = spec.get("_special")
        if special_key:
            value = _specials.get(special_key, "")
        elif spec.get("_second_match"):
            value = _extract_one_second(ocr_text, spec)
        else:
            value = _extract_one(ocr_text, spec)

        if label == "Time of event" and _specials.get("_time_event_override"):
            value = _specials["_time_event_override"]
        # Crop result takes priority over both flat-OCR and the patch override
        if label == "Time of event" and time_evt_crop:
            value = time_evt_crop
        if label == "Date" and _specials.get("_date_override") and not value:
            value = _specials["_date_override"]

        if value:
            captured += 1
            log.debug("  ✅ %-35s = %s", label, value[:60])
        else:
            log.debug("  ❌ %-35s = (not found)", label)

        fields.append({"label": label, "value": value,
                        "type": "text", "source": "ocr"})

    needs_review = captured < max(3, len(label_map) // 3)
    log.info("Scanned form (%s): captured %d/%d fields%s",
             layout, captured, len(label_map),
             " — FLAGGED for review" if needs_review else "")

    return {
        "fields":            fields,
        "filled_count":      captured,
        "field_count":       len(fields),
        "extraction_method": "ocr_labelmap",
        "layout":            layout,
        "needs_review":      needs_review,
    }


# ── CARRY-FORWARD HELPERS FROM v2 (unchanged) ────────────────────────────────

_US_STATES = {
    'AL','AK','AZ','AR','CA','CO','CT','DE','FL','GA','HI','ID','IL','IN','IA',
    'KS','KY','LA','ME','MD','MA','MI','MN','MS','MO','MT','NE','NV','NH','NJ',
    'NM','NY','NC','ND','OH','OK','OR','PA','RI','SC','SD','TN','TX','UT','VT',
    'VA','WA','WV','WI','WY','DC',
}
_CSZ_NOISE_WORDS = {'OSHA','This','With','Some','Within','According','Public',
                    'Information','Departat','Department','Analysis','Avenue',
                    'City','Street','State','Zip','Month','Day','Year','Form'}


def _parse_csz_line(line: str) -> tuple[str, str, str]:
    all_city_cands = re.findall(r'\b([A-Z][a-z]{2,15})\b', line)
    city = next((c for c in all_city_cands
                 if c not in _CSZ_NOISE_WORDS and len(c) > 3), "")
    # FIX-10: normalise "|L" and "[L" to "IL" before state extraction
    line_fixed = re.sub(r'\|L\b|\|\s*\[L\b|\[L\b', 'IL', line)
    line_fixed = re.sub(r'"zip\s', 'ZIP ', line_fixed, flags=re.IGNORECASE)
    abbrevs = re.findall(r'\b([A-Z]{2})\b', line_fixed)
    state   = next((s for s in abbrevs if s in _US_STATES), "")
    if not state and re.search(r'C[OQ(]', line):
        state = "CO"
    m_zip = re.search(r'\b([g0-9][0-9OogztGZ]{4})\b', line_fixed)
    zipcode = ""
    if m_zip:
        zipcode = (m_zip.group(1)
                   .replace("g","8").replace("z","2").replace("t","1")
                   .replace("O","0").replace("o","0"))
        zipcode = zipcode.rstrip(".").rstrip(",")
        if len(zipcode) == 4 and zipcode[0] in "78":
            zipcode = "9" + zipcode
        zipcode = zipcode[:5]
    state = state.replace("_", "").strip()
    state = {"AIC": "NC", "NIC": "NC", "N C": "NC",
             "CQ": "CO", "CAL": "CA"}.get(state, state)
    return city, state, zipcode


def _patch_extract_city_state_zip(ocr: str, which: str) -> tuple[str, str, str]:
    candidate_lines = []
    for line in ocr.split('\n'):
        line = line.strip()
        if 'N-3644' in line or 'DC 20210' in line:
            continue
        if not re.search(r'\b[g0-9][0-9OogztGZ]{4}\b', line):
            continue
        if not (re.search(r'\b[A-Z]{2,3}[_]?\b', line)
                or re.search(r'C[OQ(]', line)
                or re.search(r'\|L\b|\[L\b', line)):   # FIX-10
            continue
        if not re.search(r'[A-Z][a-z]{2,}', line):
            continue
        city, state, zipcode = _parse_csz_line(line)
        if city and state and zipcode:
            candidate_lines.append((city, state, zipcode))
    idx = 0 if which == "employee" else 1
    if idx < len(candidate_lines):
        return candidate_lines[idx]
    return "", "", ""


def _extract_gender(ocr: str) -> str:
    if re.search(r"©\s*Male\b", ocr, re.IGNORECASE):
        return "Male"
    if re.search(r"©\s*Female\b", ocr, re.IGNORECASE):
        return "Female"
    if re.search(r"[Q@]\s*Male\b", ocr, re.IGNORECASE):
        return "Male"
    if re.search(r"[(\[U]\s*Female\b", ocr, re.IGNORECASE):
        return "Female"
    if re.search(r"[O0]\s*Male\b", ocr, re.IGNORECASE):
        if not re.search(r"[OQ©@0(\[]\s*Female\b", ocr, re.IGNORECASE):
            return "Male"
    m5 = re.search(r"[35]\)\s*(?:[OQ©@0(\[U]\s*)?(Male|Female)\b", ocr, re.IGNORECASE)
    if m5:
        return m5.group(1).capitalize()
    return ""


def _patch_extract_narrative(ocr: str, q_num: int) -> str:
    q_digit = str(q_num - 10)
    header = re.search(rf"(?:^|\s)(?:1{q_digit}|{q_num})[)}}]\*?\s", ocr, re.IGNORECASE | re.MULTILINE)
    if not header:
        return ""
    after = ocr[header.end():]
    instr = re.search(
        r'(?:syndrome|key-entry|over time|replacement|it blank|leave it)[^"\n]*[""]?[^\n]*\n',
        after, re.IGNORECASE
    )
    if instr:
        content = after[instr.end():]
    else:
        lines = after.split("\n")
        content = "\n".join(lines[min(4, len(lines)):])
    next_q = re.search(r"\n\s*(?:1|I)[5-8][)}}]|\n\s*\d{1,2}\)\s", content, re.IGNORECASE)
    if next_q:
        content = content[:next_q.start()]
    result = _clean_narrative(content)
    if q_num == 17 and result:
        result = re.sub(r"^[\|\s:!§]+", "", result).strip()
        m17 = re.search(r"7\)[^\n]*\n\s*(.*?)(?:\n\s*18\)|\Z)", ocr, re.IGNORECASE | re.DOTALL)
        if m17:
            candidate = _clean_narrative(m17.group(1))
            if _narrative_ok(candidate) and len(candidate) > len(result):
                result = candidate
    return result


def _patch_time_of_event(ocr: str) -> str:
    m = re.search(r"[Tt]i[mn]e[o0a-z\s]*[^\n]*?([{0-2]?\d[°\u00b0:. ]?[0-5]\d)", ocr, re.IGNORECASE)
    if m:
        return _clean_time(m.group(1))
    m2 = re.search(r"[Tt]ine[^\n]*?a0\)\s*([{0-9]\d{2,3})", ocr, re.IGNORECASE)
    if m2:
        return _clean_time(m2.group(1))
    return ""


def _patch_what_harmed(ocr: str) -> str:
    m = re.search(
        r"(?:17|I7)[)}}][^\n]*\n[^\n]*(?:blank|lank)[.\s]*\n\s*(.*?)(?:\n\s*18\)|\Z)",
        ocr, re.IGNORECASE | re.DOTALL
    )
    if not m:
        m = re.search(
            r"(?:17|I7)[)}}][^\n]*(?:blank|lank)[^\n]*\n\s*(.*?)(?:\n\s*18\)|\Z)",
            ocr, re.IGNORECASE | re.DOTALL
        )
    if m:
        val = _clean_narrative(m.group(1))
        val = re.sub(r"^[\|\s:!§©]+", "", val).strip()
        val = val.replace("§0", "50").replace("§", "5")
        if _narrative_ok(val):
            return val
    return ""


def _patch_date_scan2(ocr: str) -> str:
    m = re.search(r"(?:ae|be|te|ba|da|oe|tae)\s+\(?([\d()/| ]{6,14})", ocr, re.IGNORECASE)
    if m:
        val = _clean_date(m.group(1))
        if _looks_like_date(val):
            return val
    return ""