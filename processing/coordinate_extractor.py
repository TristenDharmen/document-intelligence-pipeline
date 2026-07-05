"""
Textract FORMS + QUERIES scanned form extractor — fully dynamic.

Flow per scanned PDF:
  1. FORMS call  → reads all key-value pairs automatically
  2. QUERIES call → 15 specific questions for fields FORMS misses
  3. Merge        → QUERIES wins on conflict
  4. Time fields  → HH:MM extracted cleanly, AMPM extracted separately

Cost: $0.065 per page (one FORMS+QUERIES call for detection + extraction).
"""
from __future__ import annotations
import logging
import os
import re

log = logging.getLogger("uploader.textract")


# ── NOISE FILTER ─────────────────────────────────────────────────────────────
_NOISE_LABELS = {
    'month', 'day', 'year',
    'am', 'pm', 'yes', 'no',
    'rev', 'attention', 'note',
    'add_a_form_page', 'reset',
    'check_if_time_cannot_be_determined',
    'omb_no', 'omb_no_1218_0176', '1218_0176', 'form_approved_omb_no',
    'information_about_the_employee',
    'information_about_the_case',
    'information_about_the_physician_or_other_health_care_professional',
    're_fields_14_to_17',
    '',
}

_DUPLICATE_LABELS = {'street', 'city', 'state', 'zip'}


def _is_noise(snake_key: str) -> bool:
    if snake_key in _NOISE_LABELS:
        return True
    if len(snake_key) <= 1:
        return True
    if snake_key.isdigit():
        return True
    return False


# ── FORM QUERY REGISTRY ───────────────────────────────────────────────────────
_FORM_QUERIES: dict[str, list[list[dict]]] = {

    "osha_301": [[
        {"Text": "What city does the employee live in?",                    "Alias": "City"},
        {"Text": "What state does the employee live in?",                   "Alias": "State"},
        {"Text": "What is the employee ZIP code?",                          "Alias": "ZIP"},
        {"Text": "What city is the facility in?",                           "Alias": "Facility City"},
        {"Text": "What state is the facility in?",                          "Alias": "Facility State"},
        {"Text": "What is the date the employee was hired?",                "Alias": "Date hired"},
        {"Text": "What is the employee date of birth?",                     "Alias": "Date of birth"},
        {"Text": "What is the date of injury or illness?",                  "Alias": "Date of injury or illness"},
        {"Text": "What is the date written in the Completed by block?",     "Alias": "Date"},
        {"Text": "What time did the employee begin work? Include AM or PM.", "Alias": "Time employee began work"},
        {"Text": "What is the time shown in field 13 Time of event?",       "Alias": "Time of event"},
        {"Text": "Is field 12 Time employee began work AM or PM?",          "Alias": "Time Employee Began Work AMPM"},
        {"Text": "Is field 13 Time of event AM or PM?",                     "Alias": "Time of Event AMPM"},
        {"Text": "Was the employee treated in an emergency room?",          "Alias": "Was employee treated in an emergency room"},
        {"Text": "Was the employee hospitalized overnight?",                "Alias": "Was employee hospitalized overnight as an in-patient"},
    ]],

    # Form 300 — 6 comprehensive query batches covering ALL text fields
    # for all 10 incident rows. Used as fallback when TABLES misses fields.
    # TABLES still handles radio circles (Step 3 outcome, Step 5 illness).
    "osha_300": [
        [
            {"Text": "What is the establishment name?",                          "Alias": "Log of Injury/Illness Establishment name"},
            {"Text": "What city is the establishment in?",                       "Alias": "Log of Injury/Illness City"},
            {"Text": "What state is the establishment in?",                      "Alias": "Log of Injury/Illness State"},
            {"Text": "What 4-digit year is on this form? It appears after 'Year 20' in the top right.", "Alias": "Log of Injury/Illness Year"},
            {"Text": "What is the full name of the employee in row 1?",          "Alias": "Employee's Name 1"},
            {"Text": "What is the full name of the employee in row 2?",          "Alias": "Employee's Name 2"},
            {"Text": "What is the full name of the employee in row 3?",          "Alias": "Employee's Name 3"},
            {"Text": "What is the full name of the employee in row 4?",          "Alias": "Employee's Name 4"},
            {"Text": "What is the full name of the employee in row 5?",          "Alias": "Employee's Name 5"},
            {"Text": "What is the job title of the employee in row 1?",          "Alias": "Job Title 1"},
            {"Text": "What is the job title of the employee in row 2?",          "Alias": "Job Title 2"},
            {"Text": "What is the job title of the employee in row 3?",          "Alias": "Job Title 3"},
            {"Text": "What is the job title of the employee in row 4?",          "Alias": "Job Title 4"},
            {"Text": "What is the job title of the employee in row 5?",          "Alias": "Job Title 5"},
        ],
        [
            {"Text": "What is the full name of the employee in row 6?",          "Alias": "Employee's Name 6"},
            {"Text": "What is the full name of the employee in row 7?",          "Alias": "Employee's Name 7"},
            {"Text": "What is the full name of the employee in row 8?",          "Alias": "Employee's Name 8"},
            {"Text": "What is the full name of the employee in row 9?",          "Alias": "Employee's Name 9"},
            {"Text": "What is the full name of the employee in row 10?",         "Alias": "Employee's Name 10"},
            {"Text": "What is the job title of the employee in row 6?",          "Alias": "Job Title 6"},
            {"Text": "What is the job title of the employee in row 7?",          "Alias": "Job Title 7"},
            {"Text": "What is the job title of the employee in row 8?",          "Alias": "Job Title 8"},
            {"Text": "What is the job title of the employee in row 9?",          "Alias": "Job Title 9"},
            {"Text": "What is the job title of the employee in row 10?",         "Alias": "Job Title 10"},
            {"Text": "What is the date of injury for row 1? Give the month number and day number.", "Alias": "Date of injury or onset of illness month/day 1"},
            {"Text": "What is the date of injury for row 2? Give the month number and day number.", "Alias": "Date of injury or onset of illness month/day 2"},
            {"Text": "What is the date of injury for row 3? Give the month number and day number.", "Alias": "Date of injury or onset of illness month/day 3"},
            {"Text": "What is the date of injury for row 4? Give the month number and day number.", "Alias": "Date of injury or onset of illness month/day 4"},
        ],
        [
            {"Text": "What is the date of injury for row 5? Give the month number and day number.", "Alias": "Date of injury or onset of illness month/day 5"},
            {"Text": "What is the date of injury for row 6? Give the month number and day number.", "Alias": "Date of injury or onset of illness month/day 6"},
            {"Text": "What is the date of injury for row 7? Give the month number and day number.", "Alias": "Date of injury or onset of illness month/day 7"},
            {"Text": "What is the date of injury for row 8? Give the month number and day number.", "Alias": "Date of injury or onset of illness month/day 8"},
            {"Text": "What is the date of injury for row 9? Give the month number and day number.", "Alias": "Date of injury or onset of illness month/day 9"},
            {"Text": "What is the date of injury for row 10? Give the month number and day number.", "Alias": "Date of injury or onset of illness month/day 10"},
            {"Text": "Where did the event occur for row 1?",                     "Alias": "Where the Event Occurred 1"},
            {"Text": "Where did the event occur for row 2?",                     "Alias": "Where the Event Occurred 2"},
            {"Text": "Where did the event occur for row 3?",                     "Alias": "Where the Event Occurred 3"},
            {"Text": "Where did the event occur for row 4?",                     "Alias": "Where the Event Occurred 4"},
            {"Text": "Where did the event occur for row 5?",                     "Alias": "Where the Event Occurred 5"},
            {"Text": "Where did the event occur for row 6?",                     "Alias": "Where the Event Occurred 6"},
            {"Text": "Where did the event occur for row 7?",                     "Alias": "Where the Event Occurred 7"},
            {"Text": "Where did the event occur for row 8?",                     "Alias": "Where the Event Occurred 8"},
        ],
        [
            {"Text": "Where did the event occur for row 9?",                     "Alias": "Where the Event Occurred 9"},
            {"Text": "Where did the event occur for row 10?",                    "Alias": "Where the Event Occurred 10"},
            {"Text": "Describe the injury or illness for row 1.",                "Alias": "Injury or Illness Description 1"},
            {"Text": "Describe the injury or illness for row 2.",                "Alias": "Injury or Illness Description 2"},
            {"Text": "Describe the injury or illness for row 3.",                "Alias": "Injury or Illness Description 3"},
            {"Text": "Describe the injury or illness for row 4.",                "Alias": "Injury or Illness Description 4"},
            {"Text": "Describe the injury or illness for row 5.",                "Alias": "Injury or Illness Description 5"},
            {"Text": "Describe the injury or illness for row 6.",                "Alias": "Injury or Illness Description 6"},
            {"Text": "Describe the injury or illness for row 7.",                "Alias": "Injury or Illness Description 7"},
            {"Text": "Describe the injury or illness for row 8.",                "Alias": "Injury or Illness Description 8"},
            {"Text": "Describe the injury or illness for row 9.",                "Alias": "Injury or Illness Description 9"},
            {"Text": "Describe the injury or illness for row 10.",               "Alias": "Injury or Illness Description 10"},
            {"Text": "How many days away from work for row 1?",                  "Alias": "Number of days injured or ill away from work 1"},
            {"Text": "How many days away from work for row 2?",                  "Alias": "Number of days injured or ill away from work 2"},
        ],
        [
            {"Text": "How many days away from work for row 3?",                  "Alias": "Number of days injured or ill away from work 3"},
            {"Text": "How many days away from work for row 4?",                  "Alias": "Number of days injured or ill away from work 4"},
            {"Text": "How many days away from work for row 5?",                  "Alias": "Number of days injured or ill away from work 5"},
            {"Text": "How many days away from work for row 6?",                  "Alias": "Number of days injured or ill away from work 6"},
            {"Text": "How many days away from work for row 7?",                  "Alias": "Number of days injured or ill away from work 7"},
            {"Text": "How many days away from work for row 8?",                  "Alias": "Number of days injured or ill away from work 8"},
            {"Text": "How many days away from work for row 9?",                  "Alias": "Number of days injured or ill away from work 9"},
            {"Text": "How many days away from work for row 10?",                 "Alias": "Number of days injured or ill away from work 10"},
            {"Text": "How many days on job transfer or restriction for row 1?",  "Alias": "On job transfer or restriction 1"},
            {"Text": "How many days on job transfer or restriction for row 2?",  "Alias": "On job transfer or restriction 2"},
            {"Text": "How many days on job transfer or restriction for row 3?",  "Alias": "On job transfer or restriction 3"},
            {"Text": "How many days on job transfer or restriction for row 4?",  "Alias": "On job transfer or restriction 4"},
            {"Text": "How many days on job transfer or restriction for row 5?",  "Alias": "On job transfer or restriction 5"},
            {"Text": "How many days on job transfer or restriction for row 6?",  "Alias": "On job transfer or restriction 6"},
        ],
        [
            {"Text": "How many days on job transfer or restriction for row 7?",  "Alias": "On job transfer or restriction 7"},
            {"Text": "How many days on job transfer or restriction for row 8?",  "Alias": "On job transfer or restriction 8"},
            {"Text": "How many days on job transfer or restriction for row 9?",  "Alias": "On job transfer or restriction 9"},
            {"Text": "How many days on job transfer or restriction for row 10?", "Alias": "On job transfer or restriction 10"},
            {"Text": "What is the case number in column A for row 1?",           "Alias": "Case No. 1"},
            {"Text": "What is the case number in column A for row 2?",           "Alias": "Case No. 2"},
            {"Text": "What is the case number in column A for row 3?",           "Alias": "Case No. 3"},
            {"Text": "What is the case number in column A for row 4?",           "Alias": "Case No. 4"},
            {"Text": "What is the case number in column A for row 5?",           "Alias": "Case No. 5"},
            {"Text": "What is the case number in column A for row 6?",           "Alias": "Case No. 6"},
            {"Text": "What is the case number in column A for row 7?",           "Alias": "Case No. 7"},
            {"Text": "What is the case number in column A for row 8?",           "Alias": "Case No. 8"},
            {"Text": "What is the case number in column A for row 9?",           "Alias": "Case No. 9"},
            {"Text": "What is the case number in column A for row 10?",          "Alias": "Case No. 10"},
        ],
    ],

    # Form 300A — 2 query batches
    "osha_300a": [
        [
            {"Text": "What is the establishment name?",                         "Alias": "Summary of Injury/Illness Establishment Name"},
            {"Text": "What is the establishment street address?",               "Alias": "Summary of Injury/Illness Street"},
            {"Text": "What city is the establishment in?",                      "Alias": "Summary of Injury/Illness City"},
            {"Text": "What state is the establishment in?",                     "Alias": "Summary of Injury/Illness State"},
            {"Text": "What is the ZIP code?",                                   "Alias": "Summary of Injury/Illness Zip"},
            {"Text": "What is the industry description?",                       "Alias": "Summary of Injury/Illness Industry description"},
            {"Text": "What is the NAICS code?",                                 "Alias": "Summary of Injury/Illness NAICS"},
            {"Text": "What is the annual average number of employees?",         "Alias": "Summary of Injury/Illness Annual avg num of employees"},
            {"Text": "What is the total hours worked by all employees last year?", "Alias": "Summary of Injury/Illness Total hours worked by all employees last year"},
            {"Text": "What is the total number of cases with days away from work (H)?", "Alias": "Days away from work Summary"},
            {"Text": "What is the total number of cases with job transfer or restriction (I)?", "Alias": "Job transfer or restriction Summary"},
            {"Text": "What is the total number of days away from work (K)?",    "Alias": "Number of days injured or ill away from work Summary"},
            {"Text": "What is the total number of days of job transfer or restriction (L)?", "Alias": "On job transfer or restriction Summary"},
            {"Text": "What is the phone number?",                               "Alias": "Summary of Injury/Illness Phone"},
            {"Text": "What is the date signed?",                                "Alias": "Summary of Injury/Illness Date"},
        ],
        [
            {"Text": "What is the total number of injuries (M1)?",              "Alias": "Injury Summary"},
            {"Text": "What is the total number of skin disorders (M2)?",        "Alias": "Skin Disorder Summary"},
            {"Text": "What is the total number of respiratory conditions (M3)?", "Alias": "Respiratory Cond Summary"},
            {"Text": "What is the total number of poisonings (M4)?",            "Alias": "Poisoning Summary"},
            {"Text": "What is the total number of hearing loss cases (M5)?",    "Alias": "Hearing Loss Summary"},
            {"Text": "What is the total number of all other illnesses (M6)?",   "Alias": "All other Summary"},
            {"Text": "What is the 4-digit year on this form? It appears after the text Year 20.", "Alias": "Summary of Injury/Illness Year"},
            {"Text": "What is the total number of deaths (G)?",                 "Alias": "Deaths Summary"},
            {"Text": "What is the total number of other recordable cases (J)?", "Alias": "Other recordable cases Summary"},
        ],
    ],
}

_DEFAULT_QUERIES: list[list[dict]] = []


# ── LABEL CLEANING ────────────────────────────────────────────────────────────

def _clean_label(raw: str) -> str:
    s = raw.strip()
    s = re.sub(r"^\d{1,2}\)\*?\s*", "", s)
    s = re.sub(r"\?\s*[Ee]xamples?:.*$", "", s).strip()
    s = re.sub(r"\s*\([^)]{0,80}\).*$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _to_snake(label: str) -> str:
    s = label.lower()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    if not s:
        s = "field"
    if s[0].isdigit():
        s = "f_" + s
    return s[:63]


# ── VALUE HELPERS ─────────────────────────────────────────────────────────────

def _clean(v: str) -> str:
    v = re.sub(r"\s{2,}", " ", (v or "").strip()).strip()
    v = re.sub(r"\s+(Month|Day|Year)\s*$", "", v, flags=re.IGNORECASE).strip()
    if re.match(r"^(Month|Day|Year)$", v, re.IGNORECASE):
        return ""
    return v


def _split_time_ampm(value: str) -> tuple[str, str]:
    m = re.search(r"([0-2]?\d:[0-5]\d)\s*(AM|PM)?", value, re.IGNORECASE)
    if m:
        return m.group(1), (m.group(2) or "").upper()
    return value, ""


def _is_time_label(label: str) -> bool:
    low = label.lower()
    return "time" in low and "over" not in low and "date" not in low


def _gender_from_key(raw_key: str) -> str | None:
    low = raw_key.lower()
    if "female" in low:
        return "Female"
    if "male" in low:
        return "Male"
    return None


# ── FORM TYPE DETECTION ───────────────────────────────────────────────────────

def _detect_form_type(blocks: list[dict], block_map: dict) -> str:
    words = " ".join(
        b.get("Text", "").lower()
        for b in blocks
        if b.get("BlockType") == "WORD"
    )

    score_300a = sum(1 for sig in [
        "summary of work-related injuries",
        "form 300a",
        "number of cases",
        "total number of deaths",
        "employment information",
        "annual average number of employees",
    ] if sig in words)

    score_300 = sum(1 for sig in [
        "log of work-related injuries",
        "step 1. identify the person",
        "step 2. describe the case",
        "step 3. classify the case",
        "select only one circle",
    ] if sig in words)
    if "what was the employee doing" in words:
        score_300 -= 2
    if "case number from the log" in words:
        score_300 -= 2

    score_301 = sum(1 for sig in [
        "injury and illness incident report",
        "case number from the log",
        "what was the employee doing just before",
        "what happened? tell us how",
        "what was the injury or illness?",
        "what object or substance directly harmed",
        "if the employee died",
    ] if sig in words)
    if "step 1. identify the person" in words and "step 3. classify the case" in words:
        score_301 -= 3

    log.info("  Form scores: 300a=%d 300=%d 301=%d",
             score_300a, score_300, score_301)

    best_score = max(score_300a, score_300, score_301)
    if best_score < 1:
        log.info("  Form type: unknown — no signals matched")
        return "unknown"

    if score_300a >= score_300 and score_300a >= score_301 and score_300a >= 2:
        log.info("  Form type detected: osha_300a (score=%d)", score_300a)
        return "osha_300a"

    if score_300 >= score_301 and score_300 >= 2:
        log.info("  Form type detected: osha_300 (score=%d)", score_300)
        return "osha_300"

    if score_301 >= 2:
        log.info("  Form type detected: osha_301 (score=%d)", score_301)
        return "osha_301"

    log.info("  Form type: unknown (300a=%d 300=%d 301=%d) — FORMS only",
             score_300a, score_300, score_301)
    return "unknown"


# ── TEXTRACT BLOCK PARSERS ────────────────────────────────────────────────────

def _get_text(block: dict, block_map: dict) -> str:
    parts: list[str] = []
    for rel in block.get("Relationships", []):
        if rel["Type"] != "CHILD":
            continue
        for cid in rel["Ids"]:
            child = block_map.get(cid, {})
            btype = child.get("BlockType", "")
            if btype == "WORD":
                parts.append(child.get("Text", ""))
            elif btype == "SELECTION_ELEMENT":
                parts.append(
                    "Yes" if child.get("SelectionStatus") == "SELECTED" else "No"
                )
    return " ".join(parts).strip()


def _get_top(block: dict) -> float:
    geo = block.get("Geometry", {}).get("BoundingBox", {})
    return geo.get("Top", 0.5) + geo.get("Height", 0) / 2


def _parse_forms_blocks(blocks: list[dict]) -> dict[str, str]:
    block_map = {b["Id"]: b for b in blocks}
    raw_pairs: list[tuple[str, str, float]] = []

    for block in blocks:
        if block.get("BlockType") != "KEY_VALUE_SET":
            continue
        if "KEY" not in block.get("EntityTypes", []):
            continue
        if block.get("Confidence", 100) < 30:
            continue

        key_raw = _get_text(block, block_map).strip()
        if not key_raw:
            continue

        key_clean = _clean_label(key_raw)
        if not key_clean:
            continue

        snake = _to_snake(key_clean)
        if _is_noise(snake):
            continue

        value_raw = ""
        for rel in block.get("Relationships", []):
            if rel["Type"] == "VALUE":
                for vid in rel["Ids"]:
                    vblock = block_map.get(vid, {})
                    value_raw = _get_text(vblock, block_map)
                    break

        value = _clean(value_raw)
        if not value:
            continue

        y_pos = _get_top(block)
        raw_pairs.append((key_clean, value, y_pos))

    raw_pairs.sort(key=lambda x: x[2])

    result: dict[str, str] = {}
    seen_dupes: dict[str, int] = {}

    for key_clean, value, y_pos in raw_pairs:
        gender = _gender_from_key(key_clean)
        if gender is not None:
            if value == "Yes":
                result["Male or Female"] = gender
            continue

        snake = _to_snake(key_clean)
        if snake in _DUPLICATE_LABELS:
            count = seen_dupes.get(snake, 0)
            seen_dupes[snake] = count + 1
            if count >= 1:
                key_clean = "Facility " + key_clean

        if _is_time_label(key_clean) and not key_clean.upper().endswith("AMPM"):
            t, ap = _split_time_ampm(value)
            result[key_clean] = t
            if ap:
                result[key_clean + " AMPM"] = ap
            continue

        if key_clean not in result or len(value) > len(result[key_clean]):
            result[key_clean] = value

    return result


def _parse_queries_blocks(blocks: list[dict]) -> dict[str, str]:
    block_map = {b["Id"]: b for b in blocks}
    result: dict[str, str] = {}

    for block in blocks:
        if block.get("BlockType") != "QUERY":
            continue

        alias = (block.get("Query", {}).get("Alias") or "").strip()
        if not alias:
            continue

        for rel in block.get("Relationships", []):
            if rel.get("Type") != "ANSWER":
                continue
            for rid in rel.get("Ids", []):
                ans = block_map.get(rid, {})
                if ans.get("BlockType") == "QUERY_RESULT":
                    val = _clean(ans.get("Text", ""))
                    if val and float(ans.get("Confidence", 0)) >= 40:
                        if _is_time_label(alias) and not alias.upper().endswith("AMPM"):
                            t, ap = _split_time_ampm(val)
                            result[alias] = t
                            if ap and alias + " AMPM" not in result:
                                result[alias + " AMPM"] = ap
                        elif alias.upper().endswith("AMPM"):
                            m_ap = re.search(r"\b(AM|PM)\b", val, re.IGNORECASE)
                            result[alias] = m_ap.group(1).upper() if m_ap else val
                        else:
                            result[alias] = val
                        log.debug("  QUERY %-45s = %s", alias[:45], val[:50])

    return result


# ── QUERY BATCH RUNNER ───────────────────────────────────────────────────────

def _run_query_batch(textract, s3_bucket: str, s3_key: str,
                     queries: list[dict]) -> dict[str, str]:
    try:
        resp = textract.analyze_document(
            Document={"S3Object": {"Bucket": s3_bucket, "Name": s3_key}},
            FeatureTypes=["FORMS", "QUERIES"],
            QueriesConfig={"Queries": queries},
        )
        return _parse_queries_blocks(resp.get("Blocks", []))
    except Exception as exc:
        log.warning("  QUERIES batch failed: %s", exc)
        return {}


# ── TEXTRACT TABLES PARSER (for Form 300 scanned) ────────────────────────────
# Form 300 has a 10-row grid layout — QUERIES can't reliably address rows by
# number. TABLES reads the actual cell grid (row/col indexed).
# Cheaper than 5 QUERY batches ($0.13 vs $0.39 per upload).

_300_COL_MAP: dict[int, str] = {
    1:  "Case No.",
    2:  "Employee's Name",
    3:  "Job Title",
    # Col 4 = date cell "MM / DD" — split into month + day separately
    5:  "Where the Event Occurred",
    6:  "Injury or Illness Description",
    # Step 4 — number of days
    11: "Number of days injured or ill away from work",
    12: "On job transfer or restriction",
}

# Step 3 — outcome classification (G/H/I/J radio circles)
# Maps Textract column index → the TEXT VALUE to store in outcome_classification
# Instead of 4 sparse Yes/NULL columns, one column holds the outcome as readable text.
_300_OUTCOME_COL_MAP: dict[int, str] = {
    7:  "Death",
    8:  "Days Away from Work",
    9:  "Job Transfer or Restriction",
    10: "Other Recordable",
}

# Step 5 — illness/injury type radio circles
# Maps Textract column index → the TEXT VALUE to store in illness_or_injury_type.
#
# IMPORTANT — Textract grid reality for scanned Form 300:
# The M-type circles are narrow and Textract merges col 13 for both M1 (Injury)
# and M2 (Skin Disorder) — they cannot be distinguished at the grid level.
# Cols 14+ are shifted relative to the printed M-label headers:
#   col 12 → Injury (M1 fallback — row 1 alignment quirk: Textract places
#             the first data row's M1 circle one column left of rows 2-10)
#   col 13 → Injury (M1 for rows 2-10; also catches M2 due to merged cells)
#   col 14 → Respiratory Condition (M3)
#   col 15 → Hearing Loss (M5)
#   col 16 → All Other Illnesses (M6)
# Verified against Great Lakes scanned PDF.
_300_ILLNESS_COL_MAP: dict[int, str] = {
    12: "Injury",
    13: "Injury",
    14: "Respiratory Condition",
    15: "Hearing Loss",
    16: "All Other Illnesses",
}
_300_DATE_COL = 4
# Header rows to skip — Form 300 always has 3 header rows before data
_300_HEADER_ROWS = 3


def _get_cell_text(cell: dict, block_map: dict) -> str:
    parts = []
    for rel in cell.get("Relationships", []):
        if rel.get("Type") != "CHILD":
            continue
        for cid in rel.get("Ids", []):
            child = block_map.get(cid, {})
            if child.get("BlockType") == "WORD":
                parts.append(child.get("Text", ""))
            elif child.get("BlockType") == "SELECTION_ELEMENT":
                if child.get("SelectionStatus") == "SELECTED":
                    parts.append("Yes")
    return " ".join(parts).strip()


def _parse_300_table_blocks(blocks: list[dict],
                             header_fields: dict[str, str]) -> list[dict]:
    """
    Parse Textract TABLE blocks for Form 300.
    Returns acro_fields-compatible dicts with numbered suffixes matching
    split_form_300_rows() — same column names as digital AcroForm path.
    Date cell is split into separate month + day fields.
    """
    import re as _re
    block_map = {b["Id"]: b for b in blocks}

    tables = [b for b in blocks if b.get("BlockType") == "TABLE"]
    if not tables:
        log.warning("  TABLES: no TABLE blocks found")
        return []

    def cell_count(tbl):
        return sum(
            1 for rel in tbl.get("Relationships", [])
            if rel.get("Type") == "CHILD"
            for _ in rel.get("Ids", [])
        )
    main_table = max(tables, key=cell_count)
    log.info("  TABLES: found %d tables, using largest (%d cells)",
             len(tables), cell_count(main_table))

    cells: dict[tuple[int, int], str] = {}
    max_row = 0
    for rel in main_table.get("Relationships", []):
        if rel.get("Type") != "CHILD":
            continue
        for cid in rel.get("Ids", []):
            cell = block_map.get(cid, {})
            if cell.get("BlockType") not in ("CELL", "MERGED_CELL"):
                continue
            row_idx = cell.get("RowIndex", 0)
            col_idx = cell.get("ColumnIndex", 0)
            text = _get_cell_text(cell, block_map)
            cells[(row_idx, col_idx)] = text
            max_row = max(max_row, row_idx)

    log.info("  TABLES: %d cells, %d rows", len(cells), max_row)

    data_start_row = _300_HEADER_ROWS + 1
    for row_idx in range(1, min(6, max_row + 1)):
        name_cell = cells.get((row_idx, 2), "").strip()
        if (name_cell and len(name_cell) > 4 and " " in name_cell
                and not any(kw in name_cell.lower() for kw in [
                    "employee", "name", "case", "step", "identify",
                    "example", "welder", "(b)", "person"
                ])):
            data_start_row = row_idx
            break

    log.info("  TABLES: data starts at row %d", data_start_row)

    # Extract year from any cell in first 3 rows if not in header_fields
    if "Log of Injury/Illness Year" not in header_fields:
        import re as _rey2
        _max_col = max((c for _, c in cells.keys()), default=20)
        header_row_cells: dict[tuple[int,int], str] = {
            (r, c): cells.get((r, c), "").strip()
            for r in range(1, 4)
            for c in range(1, _max_col + 1)
            if cells.get((r, c), "").strip()
        }
        found_year = None
        # Pass 1: look for full 4-digit year in any cell
        for (r, c), val in header_row_cells.items():
            yr = _rey2.search(r"20\d{2}", val)
            if yr:
                found_year = yr.group(0)
                log.info("  TABLES: full year in cell (%d,%d): %s", r, c, found_year)
                break
        # Pass 2: look for a cell ending in "20" + 2-digit suffix in the next cell.
        # Handles: cell = "20", "Year 20", "20 " — all end with "20".
        # The suffix can be ANY 2-digit value including "20" (= year 2020).
        # We only skip if the cell itself already contains a full 4-digit year
        # (caught by Pass 1) — the endswith("20") + no 20XX guard handles that.
        if not found_year:
            for (r, c), val in header_row_cells.items():
                if val.strip().endswith("20") and not _rey2.search(r"20\d{2}", val):
                    next_val = header_row_cells.get((r, c + 1), "").strip()
                    if _rey2.match(r"^\d{2}$", next_val):
                        found_year = "20" + next_val
                        log.info("  TABLES: year joined from cells (%d,%d)+(%d,%d): %s",
                                 r, c, r, c + 1, found_year)
                        break
                    next_val2 = header_row_cells.get((r, c + 2), "").strip()
                    if _rey2.match(r"^\d{2}$", next_val2):
                        found_year = "20" + next_val2
                        log.info("  TABLES: year joined from cells (%d,%d)+(%d,%d): %s",
                                 r, c, r, c + 2, found_year)
                        break
        # Pass 3: scan ALL cells in the entire table (not just header rows)
        # for a 4-digit year — handles forms where Textract places the year
        # further down or in an unexpected merged cell.
        if not found_year:
            _max_col_all = max((c for _, c in cells.keys()), default=20)
            for search_row in range(1, min(8, max_row + 1)):
                for search_col in range(1, _max_col_all + 1):
                    val = cells.get((search_row, search_col), "").strip()
                    yr = _rey2.search(r"20\d{2}", val)
                    if yr:
                        found_year = yr.group(0)
                        log.info("  TABLES: year found in wider scan cell (%d,%d): %s",
                                 search_row, search_col, found_year)
                        break
                if found_year:
                    break
        if found_year:
            header_fields["Log of Injury/Illness Year"] = found_year

    # Start with header fields from FORMS
    fields = []
    for label, value in header_fields.items():
        if value.strip():
            fields.append({
                "label": label, "raw_name": label,
                "value": value, "type": "text",
                "source": "textract_forms",
            })

    # Process each incident row
    incident_num = 0
    for row_idx in range(data_start_row, max_row + 1):
        name = cells.get((row_idx, 2), "").strip()
        if not name or len(name) < 3:
            continue
        if any(kw in name.lower() for kw in [
            "employee", "example", "second degree", "acetylene",
            "welder", "(b)", "person", "name"
        ]):
            continue

        incident_num += 1
        suffix = f" {incident_num}"

        # Date cell — col 4 is the date column on OSHA Form 300.
        # Primary: col 4 of the current row.
        # Fallback: col 4 of the next row — handles wrapped job titles where
        # Textract splits one physical row into two table rows.
        # Only use next row if col 2 is empty (true continuation, not next person).
        date_raw = cells.get((row_idx, _300_DATE_COL), "").strip()
        _next_name = cells.get((row_idx + 1, 2), "").strip()
        log.info("  ROW %d col2=%r col4=%r next_col2=%r next_col4=%r",
                 row_idx,
                 cells.get((row_idx, 2), ""),
                 cells.get((row_idx, _300_DATE_COL), ""),
                 _next_name,
                 cells.get((row_idx + 1, _300_DATE_COL), ""))
        if not date_raw:
            if not _next_name:
                date_raw = cells.get((row_idx + 1, _300_DATE_COL), "").strip()
        if date_raw:
            date_parts = _re.findall(r"\d+", date_raw)
            if len(date_parts) >= 2:
                m_lbl = f"Date of injury or Illness month{suffix}"
                d_lbl = f"Date of injury or illness day{suffix}"
                fields.append({"label": m_lbl, "raw_name": m_lbl,
                               "value": date_parts[0].zfill(2),
                               "type": "text", "source": "textract_tables"})
                fields.append({"label": d_lbl, "raw_name": d_lbl,
                               "value": date_parts[1].zfill(2),
                               "type": "text", "source": "textract_tables"})

        # Step 3 — outcome classification        # Step 3 — outcome classification: find which circle is selected,
        # emit single field "Outcome Classification" with readable text value.
        # Only one circle should be selected per row — first match wins.
        for col_idx, outcome_text in _300_OUTCOME_COL_MAP.items():
            cell_val = cells.get((row_idx, col_idx), "").strip()
            if cell_val == "Yes":
                lbl = f"Outcome Classification{suffix}"
                fields.append({"label": lbl, "raw_name": lbl,
                               "value": outcome_text, "type": "text",
                               "source": "textract_tables"})
                break  # only one outcome per row

        # Step 5 — illness/injury type: find which circle is selected,
        # emit single field "Illness or Injury Type" with readable text value.
        for col_idx, illness_text in _300_ILLNESS_COL_MAP.items():
            cell_val = cells.get((row_idx, col_idx), "").strip()
            if cell_val == "Yes":
                lbl = f"Illness or Injury Type{suffix}"
                fields.append({"label": lbl, "raw_name": lbl,
                               "value": illness_text, "type": "text",
                               "source": "textract_tables"})
                break  # only one illness type per row

        # All other mapped columns (name, job title, where, description, days)
        for col_idx, field_name in _300_COL_MAP.items():
            value = cells.get((row_idx, col_idx), "").strip()
            if not value:
                continue
            if "acetylene torch" in value.lower():
                continue
            if col_idx == 5 and "loading dock north end" in value.lower():
                continue
            # Days columns — strip " days" suffix, keep only numeric value
            if field_name in ("Number of days injured or ill away from work",
                              "On job transfer or restriction"):
                import re as _re3
                num = _re3.search(r"\d+", value)
                if num:
                    value = num.group(0)
                else:
                    continue
            # Case No. — Textract sometimes reads the adjacent "Reset" button
            # label together with the number (e.g. "Reset 201").
            # Strip "Reset" and any leading/trailing whitespace.
            if field_name == "Case No.":
                import re as _re_case
                value = _re_case.sub(r"(?i)reset\s*", "", value).strip()
                if not value:
                    continue
            label = f"{field_name}{suffix}"
            fields.append({"label": label, "raw_name": label,
                           "value": value, "type": "text",
                           "source": "textract_tables"})

    log.info("  TABLES: extracted %d incident rows \u2192 %d fields",
             incident_num, len(fields) - len(header_fields))


    return fields

def extract_fields_hybrid(s3_bucket: str, s3_key: str, dpi: int = 300) -> dict:
    """
    Extract form fields using Textract FORMS + QUERIES.
    Two API calls: FORMS (detect type + base fields) + FORMS+QUERIES (full extraction).
    QUERIES wins over FORMS on conflict — more precise.
    """
    try:
        import boto3
        region = (
            os.getenv("AWS_DEFAULT_REGION")
            or os.getenv("AWS_REGION")
            or "us-east-1"
        )
        textract = boto3.client("textract", region_name=region)
    except Exception as exc:
        log.warning("Textract unavailable (%s) — returning empty", exc)
        return _empty()

    log.info("Textract: analysing s3://%s/%s", s3_bucket, s3_key)

    # Single call with FORMS + TABLES together.
    # Using one call instead of two avoids throttling and reduces cost.
    # FORMS blocks detect form type and extract header fields.
    # TABLES blocks extract the 10-row grid for osha_300.
    try:
        detect_resp = textract.analyze_document(
            Document={"S3Object": {"Bucket": s3_bucket, "Name": s3_key}},
            FeatureTypes=["FORMS", "TABLES"],
        )
    except Exception as exc:
        log.warning("Textract FORMS+TABLES call failed: %s", exc)
        return _empty()

    blocks    = detect_resp.get("Blocks", [])
    block_map = {b["Id"]: b for b in blocks}
    form_type = _detect_form_type(blocks, block_map)
    query_batches = _FORM_QUERIES.get(form_type, _DEFAULT_QUERIES)

    forms_fields = _parse_forms_blocks(blocks)
    log.info("  FORMS: %d key-value pairs (form_type=%s)", len(forms_fields), form_type)

    # For osha_300: parse TABLES blocks from same response — no second API call needed
    if form_type == "osha_300":
        try:
            tables_resp = detect_resp  # reuse same response
            raw_header_map = {
                "Establishment name": "Log of Injury/Illness Establishment name",
                "City":               "Log of Injury/Illness City",
                "State":              "Log of Injury/Illness State",
            }
            header_fields = {}
            for k, v in forms_fields.items():
                if k.startswith("Log of Injury/Illness"):
                    header_fields[k] = v
                elif k in raw_header_map:
                    header_fields[raw_header_map[k]] = v
                elif any(x in k.lower() for x in ["year", "20"]):
                    import re as _rey
                    combined = k + (v or "")
                    yr = _rey.search(r"20\d{2}", combined)
                    if yr:
                        header_fields["Log of Injury/Illness Year"] = yr.group(0)
                    else:
                        k_stripped = k.strip()
                        v_stripped = (v or "").strip()
                        if k_stripped.endswith("20") and _rey.match(r"^\d{2}$", v_stripped):
                            header_fields["Log of Injury/Illness Year"] = "20" + v_stripped
                            log.info("  FORMS: year joined from key+value: 20+%s=20%s",
                                     v_stripped, v_stripped)

            # TABLES: extracts radio circles (Step 3/5) and grid structure
            table_fields = _parse_300_table_blocks(
                tables_resp.get("Blocks", []), header_fields
            )

            # If year still not found from FORMS or TABLES, run one targeted QUERY.
            year_field = next(
                (f for f in table_fields
                 if f.get("label") == "Log of Injury/Illness Year" and f.get("value")),
                None,
            )
            if not year_field:
                log.info("  Year not found in FORMS/TABLES — running targeted QUERY")
                year_query = [{
                    "Text": (
                        "What 4-digit year is shown on this form? "
                        "It appears in the top right corner after the text 'Year 20'."
                    ),
                    "Alias": "Log of Injury/Illness Year",
                }]
                year_result = _run_query_batch(textract, s3_bucket, s3_key, year_query)
                raw_yr = (year_result.get("Log of Injury/Illness Year") or "").strip()
                if raw_yr:
                    import re as _rey3
                    found = None
                    raw_yr_nospace = re.sub(r"\s+", "", raw_yr)
                    yr_match = _rey3.search(r"20\d{2}", raw_yr_nospace)
                    if yr_match:
                        found = yr_match.group(0)
                    elif _rey3.match(r"^\d{2}$", raw_yr_nospace):
                        found = "20" + raw_yr_nospace
                    if found:
                        log.info("  QUERY: year found = %s", found)
                        table_fields.append({
                            "label": "Log of Injury/Illness Year",
                            "raw_name": "Log of Injury/Illness Year",
                            "value": found, "type": "text",
                            "source": "textract_query",
                        })

            if table_fields:
                log.info("  TABLES: returning %d fields for osha_300", len(table_fields))
                filled = len([f for f in table_fields if f.get("value")])
                return {
                    "fields":            table_fields,
                    "filled_count":      filled,
                    "field_count":       filled,
                    "extraction_method": "textract_tables",
                    "layout":            form_type,
                    "needs_review":      filled < 5,
                    "surface_field_count": 0,
                }
        except Exception as exc:
            log.warning("  TABLES call failed for osha_300: %s — falling back to QUERIES", exc)

    # Run query batches for 301, 300A, unknown
    all_query_fields: dict[str, str] = {}
    for i, batch in enumerate(query_batches):
        batch_result = _run_query_batch(textract, s3_bucket, s3_key, batch)
        log.info("  QUERIES batch %d/%d: %d answers", i+1, len(query_batches), len(batch_result))
        all_query_fields.update(batch_result)

    # Merge: QUERIES wins on conflict
    merged: dict[str, str] = dict(forms_fields)
    for alias, value in all_query_fields.items():
        if value.strip():
            merged[alias] = value

    if form_type == "osha_301":
        death_alias = "If the employee died when did death occur"
        if not merged.get(death_alias, "").strip():
            merged[death_alias] = "N/A"
            log.debug("  death_date defaulted to N/A (not found by Textract)")

    log.info("  Merged: %d total fields", len(merged))

    fields = [
        {"label": label, "raw_name": label, "value": value, "type": "text", "source": "textract"}
        for label, value in merged.items()
        if value.strip()
    ]

    filled = len(fields)
    for f in fields:
        log.debug("  ✅ %-40s = %s", f["label"], f["value"][:60])

    return {
        "fields":            fields,
        "filled_count":      filled,
        "field_count":       filled,
        "extraction_method": "textract",
        "layout":            form_type,
        "needs_review":      filled < 5,
        "surface_field_count": 0,
    }


def _empty() -> dict:
    return {
        "fields": [], "filled_count": 0, "field_count": 0,
        "extraction_method": "textract", "layout": None, "needs_review": True,
        "surface_field_count": 0,
    }
