"""
How texts shown to the employee name the rules and the regulator.
Location: lib/python/legal_platform/poa_wording.py

Used by poa_verify (verdict reasons) and poa_discuss (chat answers), after the model answers:
  - internal excerpt ids such as "[SAMA_BANK_ACCOUNTS_RULES_2024-S184-01]" are replaced by the
    official name of the rules and the page ("Bank Accounts Rules, p. 78");
  - in Arabic, "ساما" / "السما" / "سما" is replaced by "البنك المركزي".
The ids themselves are kept in the data (sama_chunk_id) for evidence and audit; only the text changes.
"""

from __future__ import annotations

import re

RULES_NAME_AR = "قواعد الحسابات البنكية"
RULES_NAME_EN = "Rules for Bank Accounts"
REGULATOR_AR = "البنك المركزي"

_AR_LETTER = "\u0621-\u064A\u066E-\u06D3"   # Arabic letters only (not ، ؛ ؟)
_ID_CORE = r"(?:SAMA_[A-Z0-9_]+?_\d{4}-)?(S\d{3})(?:-(\d{2}))?"
# [SAMA_BANK_ACCOUNTS_RULES_2024-S184-01], (S184-01), or the id on its own (brackets only in pairs)
_ID = re.compile(rf"\[\s*{_ID_CORE}\s*\]|\(\s*{_ID_CORE}\s*\)|(?<![A-Za-z0-9_]){_ID_CORE}(?![A-Za-z0-9_])")
# ساما / السما / الساما / سما as a whole word, with و / ف and ب / ل / ك in front
_SAMA_AR = re.compile(rf"(?<![{_AR_LETTER}])([وف]?)([بلك]?)(?:ا?ل)?سا?ما(?![{_AR_LETTER}])")


def reference(chunk: dict, language: str = "en") -> str:
    """"the Bank Accounts Rules, p. 78" / "قواعد الحسابات البنكية، ص 78"."""
    start, end = (chunk or {}).get("start_page") or 0, (chunk or {}).get("end_page") or 0
    pages = "" if not start else (str(start) if not end or end == start else f"{start}–{end}")
    if language == "ar":
        return f"{RULES_NAME_AR} (ص {pages})" if pages else RULES_NAME_AR
    return f"the {RULES_NAME_EN} (p. {pages})" if pages else f"the {RULES_NAME_EN}"


def _find_chunk(section: str, part: str = "") -> dict:
    from . import poa_retrieval
    try:
        by_id, by_section = poa_retrieval.load_chunks()
    except Exception:
        return {}
    chunks = by_section.get(section) or []
    if part:
        exact = next((c for c in chunks if c["chunk_id"].endswith(f"{section}-{part}")), None)
        if exact:
            return exact
    return chunks[0] if chunks else {}


def _replace_ids(text: str, language: str) -> str:
    def swap(match):
        groups = [g for g in match.groups()]
        section = next((groups[i] for i in (0, 2, 4) if groups[i]), "")
        part = next((groups[i + 1] for i in (0, 2, 4) if groups[i]), "") or ""
        chunk = _find_chunk(section, part)
        return reference(chunk, language) if chunk else match.group(0)
    return _ID.sub(swap, text)


def arabic_regulator(text: str) -> str:
    """ساما / السما → البنك المركزي (وساما → والبنك المركزي، لساما → للبنك المركزي، بالسما → بالبنك المركزي)."""
    def swap(match):
        lead, prep = match.group(1), match.group(2)
        article = {"ب": "بال", "ل": "لل", "ك": "كال"}.get(prep, "ال")
        return lead + article + "بنك المركزي"
    return _SAMA_AR.sub(swap, str(text or ""))


def clean(text, language: str = "en") -> str:
    """Text for the employee: no internal ids, and the regulator named properly in Arabic."""
    value = str(text or "")
    if not value:
        return value
    value = _replace_ids(value, language)
    if language == "ar" or re.search(rf"[{_AR_LETTER}]", value):
        value = arabic_regulator(value)
    value = re.sub(r"\bthe the\b", "the", value, flags=re.I)
    value = re.sub(r"(^|[.!?]\s+)the " + RULES_NAME_EN, lambda m: m.group(1) + "The " + RULES_NAME_EN, value)
    return re.sub(r"[ \t]{2,}", " ", value).strip()


def clean_reasons(reasons: list[dict]) -> list[dict]:
    out = []
    for r in reasons or []:
        r = dict(r)
        if r.get("reason_en"):
            r["reason_en"] = clean(r["reason_en"], "en")
        if r.get("reason_ar"):
            r["reason_ar"] = clean(r["reason_ar"], "ar")
        out.append(r)
    return out


PROMPT_RULE = (
    f"When you name the rules in reason or answer text, call them \"the {RULES_NAME_EN}\" in English and "
    f"\"{RULES_NAME_AR}\" in Arabic, with the page if useful. Never write excerpt ids (such as "
    f"SAMA_BANK_ACCOUNTS_RULES_2024-S184-01) in that text; ids go only in sama_chunk_id. "
    f"In Arabic, call the regulator \"{REGULATOR_AR}\", never \"ساما\" or \"السما\".")
