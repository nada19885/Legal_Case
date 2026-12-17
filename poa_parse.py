"""
Reading a Najiz POA (وثيقة وكالة) from its page text into structured facts.
Location: lib/python/legal_platform/poa_parse.py

Rules first, model only as a fallback:
  - header      رقم / حالة / مصدر الوكالة, issue and expiry dates (Hijri + Gregorian)
  - parties     the الأطراف table (role, name, nationality, ID type, ID number, capacity)
  - scope       النطاق lines: delegation (توكيل الغير), inheritance (الإرث), a country (وذلك في ...)
  - items       البنود: every Najiz option found, with its values (catalogue matching)
  - bank scope  all banks / our bank named with its official name / another or unclear name

Every value keeps `evidence`: the page number and the exact text it came from
(as it appears in the page text), so the verdict and the screens can quote the
POA word for word. Nothing is "corrected": a value that looks wrong is flagged
for the employee on the Confirm-reading step instead.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Optional

from . import poa_catalogue as catalogue
from .config import POA_PARSE_LLM_ID

ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

# Labels are matched loosely: the reader sometimes writes الوكيلة for الوكالة.
_WEKALA = r"(?:ال)?وك\S{0,3}ة"
HEADER_LABELS = {
    "poa_number": rf"رقم\s*{_WEKALA}",
    "poa_status": rf"حال[ةه]\s*{_WEKALA}",
    "poa_source": rf"مصدر\s*{_WEKALA}",
    "issue_date": rf"تاريخ\s*[إا]صدار\s*{_WEKALA}",
    "expiry_date": rf"تاريخ\s*[إا]نتهاء\s*{_WEKALA}",
}
# Section titles, tolerant of markdown (#, **, |) and of text on the same line
# ("البنود : البنوك والمصارف ..."). Group 1 = anything after the title.
_TITLE = r"^[\s#*_|>\-]*{}[\s*_|]*[:：]?[\s*_|]*(.*)$"
SECTION_PARTIES = re.compile(_TITLE.format(r"(?:ال[أا]طراف|[أا]طراف\s+الوكالة)"))
SECTION_SCOPE = re.compile(_TITLE.format(r"(?:النطاق|نطاق\s+الوكالة)"))
SECTION_ITEMS = re.compile(_TITLE.format(r"(?:البنود|البند|بنود\s+الوكالة)"))
ITEM_GROUP_TITLES = {"البنوك والمصارف"}
FOOTER_HINTS = ("نموذج تجريبي", "للتحقق من", "رمز التحقق", "هذه الوثيقة", "صفحة ")

ACTIVE_STATUSES = {"معتمدة", "سارية", "فعالة", "نشطة"}
ROLE_WORDS = {"موكل": "principal", "الموكل": "principal", "وكيل": "agent", "الوكيل": "agent"}
PARTY_COLUMNS = {
    "الطرف": "role_ar", "الاسم": "name", "الجنسية": "nationality",
    "نوع الهوية": "id_type", "رقم الهوية": "id_number", "الصفة": "capacity", "#": "index",
}

DELEGATION = re.compile(r"(يحق\s+للوكيل\s+توكيل\s+الغير|(?:وله|له)\s+حق\s+توكيل\s+غيره|توكيل\s+الغير)")
INHERITANCE = re.compile(r"(?:ال)?[إا]رث\s+العائد\s+(?:له\s+)?من\s*([^\-\n|]*)")
COUNTRY = re.compile(r"وذلك\s+في\s+([^\-\n|]+)")
KSA_WORDS = ("المملكة العربية السعودية", "السعودية", "المملكة")


# -----------------------------------------------------------------------------
# Small helpers
# -----------------------------------------------------------------------------
def _digits(text: str) -> str:
    return str(text or "").translate(ARABIC_DIGITS)


def _flag(code: str, severity: str, en: str, ar: str, evidence: Optional[dict] = None) -> dict:
    return {"code": code, "severity": severity, "message_en": en, "message_ar": ar, "evidence": evidence or {}}


def _evidence(page: int, quote: str) -> dict:
    return {"page": page, "quote": str(quote or "").strip()}


_STRETCH = re.compile(r"[\u0640\u064B-\u065F\u0670]")      # tatweel (حالــة) and diacritics


def _plain(line: str) -> str:
    """The line without tatweel or diacritics, for matching labels."""
    return _STRETCH.sub("", line)


def _lines(pages: list[dict]) -> list[tuple[int, str]]:
    out = []
    for page in pages:
        number = int(float(page.get("page_number") or 0) or 0)
        for line in str(page.get("page_text") or "").splitlines():
            if line.strip():
                out.append((number, line.rstrip()))
    return out


# -----------------------------------------------------------------------------
# Dates (Hijri + Gregorian, either order, Arabic or Western digits)
# -----------------------------------------------------------------------------
_DATE = re.compile(r"(\d{1,4})\s*/\s*(\d{1,2})\s*/\s*(\d{1,4})")


def _ymd(match: re.Match) -> Optional[tuple[int, int, int]]:
    a, b, c = (int(x) for x in match.groups())
    if a > 31:
        return a, b, c          # YYYY/MM/DD
    if c > 31:
        return c, b, a          # DD/MM/YYYY
    return None


def _hijri_to_gregorian(year: int, month: int, day: int) -> Optional[date]:
    """Arithmetic (tabular) Islamic calendar. Umm al-Qura can differ by a day
    or two, so this is only used to catch large mismatches."""
    try:
        jd = day + int((29.5 * (month - 1)) + 0.99) + (year - 1) * 354 + int((3 + 11 * year) / 30) + 1948439 - 1
        l = jd + 68569
        n = (4 * l) // 146097
        l = l - (146097 * n + 3) // 4
        i = (4000 * (l + 1)) // 1461001
        l = l - (1461 * i) // 4 + 31
        j = (80 * l) // 2447
        d = l - (2447 * j) // 80
        l = j // 11
        m = j + 2 - 12 * l
        y = 100 * (n - 49) + i + l
        return date(y, m, d)
    except (ValueError, OverflowError):
        return None


def parse_date_pair(text: str) -> dict:
    """'١٤٤٨/٠٤/١٥ هـ | ٢٠٢٦/٠٩/٢٦ م' -> {hijri: '1448-04-15', gregorian: '2026-09-26', consistent: bool}"""
    plain = _digits(text)
    found = [(m, _ymd(m)) for m in _DATE.finditer(plain)]
    hijri = gregorian = None
    for match, ymd in found:
        if not ymd:
            continue
        if ymd[0] < 1600 and hijri is None:
            hijri = ymd
        elif ymd[0] >= 1900 and gregorian is None:
            gregorian = ymd
    result = {"hijri": "-".join(f"{x:02d}" for x in hijri) if hijri else "",
              "gregorian": "-".join(f"{x:02d}" for x in gregorian) if gregorian else "",
              "consistent": None}
    if hijri and gregorian:
        converted = _hijri_to_gregorian(*hijri)
        try:
            stated = date(*gregorian)
            result["consistent"] = bool(converted) and abs((converted - stated).days) <= 3
        except ValueError:
            result["consistent"] = False
    return result


# -----------------------------------------------------------------------------
# Sections
# -----------------------------------------------------------------------------
def _split_sections(lines: list[tuple[int, str]]) -> dict:
    sections = {"header": [], "parties": [], "scope": [], "items": []}
    current = "header"
    for page, line in lines:
        stripped = _plain(line.strip())
        for name, pattern in (("parties", SECTION_PARTIES), ("scope", SECTION_SCOPE), ("items", SECTION_ITEMS)):
            match = pattern.match(stripped)
            if match:
                current = name
                rest = match.group(1).strip(" *_|")
                if rest:                      # title and content on one line
                    sections[current].append((page, rest))
                break
        else:
            sections[current].append((page, line))
    return sections


def _parse_header(lines: list[tuple[int, str]]) -> tuple[dict, dict]:
    header, evidence = {}, {}
    for field, label in HEADER_LABELS.items():
        pattern = re.compile(rf"{label}\s*[:：]\s*(.*)$")
        for page, line in lines:
            match = pattern.search(_plain(line))
            if match:
                value = match.group(1).strip()
                evidence[field] = _evidence(page, line.strip())
                if field in ("issue_date", "expiry_date"):
                    header[field] = parse_date_pair(value)
                    header[field]["as_written"] = value
                elif field == "poa_number":
                    header[field] = re.sub(r"\D", "", _digits(value))
                else:
                    header[field] = value
                break
    return header, evidence


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _parse_parties_table(lines: list[tuple[int, str]]) -> list[dict]:
    """Markdown-style table (how the page reader writes tables)."""
    columns, parties = None, []
    for page, line in lines:
        if "|" not in line:
            continue
        cells = _cells(line)
        if all(re.fullmatch(r":?-{2,}:?", c or "--") for c in cells):
            continue
        if columns is None and any(c in PARTY_COLUMNS for c in cells):
            columns = [PARTY_COLUMNS.get(c, "") for c in cells]
            continue
        if columns is None:
            continue
        row = {key: cells[i] for i, key in enumerate(columns) if key and i < len(cells)}
        role = ROLE_WORDS.get(row.get("role_ar", "").strip())
        if not row.get("name"):
            continue
        parties.append({
            "index": _digits(row.get("index", "")),
            "role": role or "other",
            "role_ar": row.get("role_ar", ""),
            "name": row.get("name", ""),
            "nationality": row.get("nationality", ""),
            "id_type": row.get("id_type", ""),
            "id_number": _digits(row.get("id_number", "")).replace(" ", ""),
            "capacity": row.get("capacity", ""),
            "evidence": _evidence(page, line.strip()),
        })
    return parties


PARTIES_PROMPT = """You read the parties table (الأطراف) of a Saudi Najiz power of attorney.
Return JSON only: {"parties": [{"role_ar": "", "name": "", "nationality": "", "id_type": "",
"id_number": "", "capacity": "", "source_line": ""}]}
- role_ar is exactly the word in the الطرف column (e.g. موكل or وكيل).
- Copy every value exactly as written in the text. Do not translate, correct or guess.
- source_line is the line (or lines) of the given text where that party appears, copied exactly.
- If a value is not in the text, use "". Return {"parties": []} if there is no parties table."""


def _parse_parties_llm(lines: list[tuple[int, str]]) -> list[dict]:
    from .llm import complete_json
    text = "\n".join(line for _, line in lines)[:6000]
    if not text.strip():
        return []
    answer = complete_json(PARTIES_PROMPT, {"parties_section_text": text}, llm_id=POA_PARSE_LLM_ID,
                           temperature=0.0, expect_keys=("parties",))
    page = lines[0][0] if lines else 1
    full = "\n".join(line for _, line in lines)
    parties = []
    for item in answer.get("parties") or []:
        name = str(item.get("name") or "").strip()
        if not name or name not in full:          # a name not in the text is never accepted
            continue
        role_ar = str(item.get("role_ar") or "").strip()
        parties.append({
            "index": str(len(parties) + 1),
            "role": ROLE_WORDS.get(role_ar, "other"),
            "role_ar": role_ar,
            "name": name,
            "nationality": str(item.get("nationality") or "").strip(),
            "id_type": str(item.get("id_type") or "").strip(),
            "id_number": _digits(str(item.get("id_number") or "")).replace(" ", ""),
            "capacity": str(item.get("capacity") or "").strip(),
            "evidence": _evidence(page, item.get("source_line") or name),
        })
    return parties


def _parse_scope(lines: list[tuple[int, str]]) -> dict:
    text_lines = [(p, l.strip().lstrip("-•").strip()) for p, l in lines if l.strip().lstrip("-•").strip()]
    full = " - ".join(l for _, l in text_lines)
    scope = {"lines": [l for _, l in text_lines], "delegation_allowed": False, "inheritance_from": "",
             "country": "", "country_is_ksa": None, "evidence": {}}
    for page, line in text_lines:
        if DELEGATION.search(line):
            scope["delegation_allowed"] = True
            scope["evidence"]["delegation"] = _evidence(page, line)
        match = INHERITANCE.search(line)
        if match:
            scope["inheritance_from"] = match.group(1).strip(" .،,")
            scope["evidence"]["inheritance"] = _evidence(page, line)
        match = COUNTRY.search(line)
        if match and not re.match(r"^(?:ال)?[إا]رث", match.group(1).strip()):   # "وذلك في الإرث ..." is inheritance
            scope["country"] = match.group(1).strip(" .،,")
            scope["country_is_ksa"] = any(w in scope["country"] for w in KSA_WORDS)
            scope["evidence"]["country"] = _evidence(page, line)
    scope["text"] = full
    return scope


def _items_text(lines: list[tuple[int, str]]) -> tuple[str, list[str], int]:
    """The البنود text as one line (the reader wraps it across lines), the
    group titles seen, and the page it starts on."""
    groups, parts, page = [], [], (lines[0][0] if lines else 1)
    for _, line in lines:
        stripped = line.strip()
        if any(h in stripped for h in FOOTER_HINTS):
            break
        bare = stripped.strip(" #*_|:：")
        if bare in ITEM_GROUP_TITLES:
            groups.append(bare)
            continue
        for title in ITEM_GROUP_TITLES:                  # "البنوك والمصارف: مراجعة بنك ..."
            if bare.startswith(title + ":") or bare.startswith(title + " :") or bare.startswith(title + "："):
                groups.append(title)
                stripped = bare[len(title):].lstrip(" :：")
                break
        parts.append(stripped)
    joined = " ".join(parts)
    joined = re.sub(r"\s*-\s*$", "", joined)
    joined = re.sub(r"\s+-\s+|\s+-(?=\S)|(?<=\S)-\s+", " - ", joined)
    return re.sub(r"\s+", " ", joined).strip(), groups, page


def _items_anywhere(lines: list[tuple[int, str]]) -> tuple[str, list[str], int]:
    """Fallback when no البنود title was recognised: the run of lines that
    contains several Najiz options (after the group title, if present)."""
    best, best_hits, best_page, start_index = "", 0, 1, None
    for i, (page, line) in enumerate(lines):
        if _plain(line).strip(" #*_|:：") in ITEM_GROUP_TITLES:
            start_index = i + 1
            break
    candidates = [lines[start_index:]] if start_index is not None else [[x] for x in lines]
    for block in candidates:
        text, groups, page = _items_text(block)
        hits = sum(1 for f in catalogue.find_options(text) if f["option_id"]) if text else 0
        if hits > best_hits:
            best, best_hits, best_page = text, hits, page
    return (best, ["البنوك والمصارف"] if start_index is not None else [], best_page) if best_hits >= 3 else ("", [], 1)


def _bank_scope(found: list[dict]) -> dict:
    all_banks = any(f["option_id"] == "G04" for f in found)
    named = []
    for f in found:
        bank = (f.get("values") or {}).get("bank", "")
        if bank:
            status = catalogue.bank_name_status(bank)
            named.append({"option_id": f["option_id"], "name": bank, "status": status["status"]})
    special_bank = next((n for n in named if n["option_id"] == "S11"), None)
    general_named = [n for n in named if n["option_id"] != "S11"]
    home_named = any(n["status"] == "home_bank" for n in general_named)
    general_ops = [f for f in found if f["option_group"] == "general" and f["option_id"] not in ("G01", "G02", "G03", "G04")]
    if not general_ops and not all_banks and not home_named:
        general = "none"                     # only "visit a bank" items: nothing general to cover
    elif all_banks or home_named:
        general = "covered"
    elif any(n["status"] == "unrecognised" for n in general_named):
        general = "unclear"
    elif general_named:
        general = "other_bank"
    else:
        general = "not_stated"
    has_special = any(f["option_group"] == "special" and f["option_id"] != "S11" for f in found)
    if not has_special:
        special = "none"
    elif not special_bank:
        special = "not_stated"
    else:
        special = {"home_bank": "covered", "unrecognised": "unclear", "other": "other_bank"}.get(
            special_bank["status"], "unclear")
    return {"all_banks": all_banks, "named_banks": named, "general_options": general,
            "special_options": special}


# -----------------------------------------------------------------------------
# Main entry
# -----------------------------------------------------------------------------
def parse_poa(pages: list[dict], use_llm_fallback: bool = True, today: Optional[date] = None) -> dict:
    """pages: rows from poa_document_pages (page_number, page_text).
    Returns the structured POA with evidence and flags for the employee."""
    today = today or date.today()
    lines = _lines(pages)
    sections = _split_sections(lines)
    method = "rules"

    header, header_evidence = _parse_header(sections["header"])
    parties = _parse_parties_table(sections["parties"])
    if not parties and use_llm_fallback and sections["parties"]:
        parties = _parse_parties_llm(sections["parties"])
        method = "rules+llm"
    scope = _parse_scope(sections["scope"])
    items_text, groups, items_page = _items_text(sections["items"])
    if not items_text:
        items_text, groups, items_page = _items_anywhere(lines)
        if items_text:
            method = method + "+items-search"
    found = catalogue.find_options(items_text) if items_text else []
    bank_scope = _bank_scope(found)

    flags = []
    if not header.get("poa_number"):
        flags.append(_flag("missing_poa_number", "review", "The POA number could not be read.",
                           "تعذرت قراءة رقم الوكالة.", header_evidence.get("poa_number")))
    status = header.get("poa_status", "")
    if not status:
        flags.append(_flag("missing_status", "review", "The POA status could not be read.",
                           "تعذرت قراءة حالة الوكالة."))
    elif status not in ACTIVE_STATUSES:
        flags.append(_flag("status_not_active", "blocking", f"The POA status is '{status}'.",
                           f"حالة الوكالة: {status}.", header_evidence.get("poa_status")))
    for field, en, ar in (("issue_date", "issue", "الإصدار"), ("expiry_date", "expiry", "الانتهاء")):
        value = header.get(field) or {}
        if not value.get("hijri") and not value.get("gregorian"):
            flags.append(_flag(f"missing_{field}", "review", f"The {en} date could not be read.",
                               f"تعذرت قراءة تاريخ {ar}.", header_evidence.get(field)))
        elif value.get("consistent") is False:
            flags.append(_flag(f"{field}_mismatch", "review",
                               f"The Hijri and Gregorian {en} dates do not match.",
                               f"التاريخان الهجري والميلادي لتاريخ {ar} غير متطابقين.", header_evidence.get(field)))
    expiry = (header.get("expiry_date") or {}).get("gregorian")
    if expiry:
        try:
            if date.fromisoformat(expiry) < today:
                flags.append(_flag("expired", "blocking", "The POA has expired.", "الوكالة منتهية.",
                                   header_evidence.get("expiry_date")))
        except ValueError:
            pass
    if not any(p["role"] == "principal" for p in parties):
        flags.append(_flag("no_principal", "review", "No principal (موكل) was found.", "لم يتم العثور على الموكل."))
    if not any(p["role"] == "agent" for p in parties):
        flags.append(_flag("no_agent", "review", "No agent (وكيل) was found.", "لم يتم العثور على الوكيل."))
    if scope["country"] and scope["country_is_ksa"] is False:
        flags.append(_flag("outside_ksa", "blocking", f"The POA is limited to: {scope['country']}.",
                           f"الوكالة مقيدة بـ: {scope['country']}.", scope["evidence"].get("country")))
    if not items_text:
        flags.append(_flag("no_items", "review", "No POA items (البنود) were found.", "لم يتم العثور على البنود."))
    if bank_scope["general_options"] in ("unclear", "not_stated") and found:
        flags.append(_flag("bank_unclear", "review",
                           "The bank in the POA is not written as our official name.",
                           "اسم البنك في الوكالة غير مكتوب بالاسم الرسمي.",
                           _evidence(items_page, items_text[:200])))
    for named in bank_scope["named_banks"]:
        if named["status"] == "unrecognised" and bank_scope["general_options"] == "covered":
            flags.append(_flag("named_bank_unclear", "info",
                               f"A bank is named as '{named['name']}' (not the official name); "
                               "all banks are covered anyway.",
                               f"ورد اسم بنك بصيغة '{named['name']}' (ليست الاسم الرسمي)، والوكالة تشمل جميع البنوك.",
                               _evidence(items_page, items_text[:200])))
    if bank_scope["general_options"] == "other_bank":
        flags.append(_flag("other_bank", "blocking", "The POA names another bank only.",
                           "الوكالة تخص بنكاً آخر فقط.", _evidence(items_page, items_text[:200])))
    if bank_scope["special_options"] in ("unclear", "not_stated", "other_bank"):
        flags.append(_flag("special_bank_" + bank_scope["special_options"], "review",
                           "The bank for the account-specific items (لدى) is not our official name.",
                           "البنك المذكور بعد (لدى) للبنود الخاصة غير مكتوب بالاسم الرسمي."))
    for f in found:
        if f["match"] == "none":
            flags.append(_flag("unmatched_item", "review", f"An item does not match the Najiz list: {f['segment']}",
                               f"بند غير مطابق لقائمة ناجز: {f['segment']}", _evidence(items_page, f["segment"])))
        elif f["match"] == "fuzzy":
            flags.append(_flag("approximate_item", "info",
                               f"'{f['segment']}' was read as '{f['label_ar']}'.",
                               f"تمت قراءة '{f['segment']}' على أنه '{f['label_ar']}'.",
                               _evidence(items_page, f["segment"])))

    return {
        "parse_method": method,
        "header": header,
        "parties": parties,
        "scope": scope,
        "items": {"groups": groups, "text": items_text, "page": items_page,
                  "options": [f for f in found if f["option_id"]],
                  "unmatched": [f["segment"] for f in found if not f["option_id"]]},
        "bank_scope": bank_scope,
        "flags": flags,
        "evidence": header_evidence,
        "blocking": any(f["severity"] == "blocking" for f in flags),
    }
