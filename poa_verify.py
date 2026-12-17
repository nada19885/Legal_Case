"""
The verdict for each requested action: checked against the POA and the SAMA
Bank Accounts Rules, which are the only source a verdict may rely on.
Location: lib/python/legal_platform/poa_verify.py

Per action:
  1. POA coverage, by code: is the action among the POA's Najiz items, for the
     right account and our bank? (typed actions without a Najiz option: the
     model reads the POA wording instead.)
  2. The model gets the facts, the coverage result, the POA text and the SAMA
     chunks retrieved for the action, and answers:
       outcome  allowed | not_allowed | needs_review | refer (legal | compliance)
       reasons  each with the SAMA chunk id, an exact SAMA sentence, and (when
                about the POA) the exact POA wording
       missing_facts
  3. Code guards (the model's answer is never taken on trust):
       - a reason counts only if its chunk was retrieved and its SAMA quote is
         really in that chunk; a POA quote must really be in the POA text;
       - allowed / not_allowed need at least one verified SAMA reason;
       - allowed needs the POA to cover the action (code) or, for a typed
         action with no Najiz option, a verified POA quote;
       - allowed with missing facts, or with a POA-level problem (expired,
         not active, outside KSA, another bank), becomes needs_review.
     Every downgrade is recorded in `guard_notes`.
  4. One row per action in poa_checks, with a consistency hash of everything
     that went into it.
"""

from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Optional

from . import poa_catalogue as catalogue
from . import poa_retrieval
from . import poa_wording
from .audit import audit
from .config import (
    POA_CHECKS_DATASET,
    POA_LLM_MAX_ATTEMPTS,
    POA_OUTCOMES,
    POA_REFER_TO,
    POA_VERIFY_LLM_ID,
    POA_VERIFY_MAX_WORKERS,
    POA_VERIFY_TEMPERATURE,
)
from .ids import random_id
from .storage import append_rows

PROMPT_VERSION = "poa-verify-2026-11-03c"
MIN_QUOTE_CHARS = 12

# A special (account-specific) option and the general option that covers it for every account.
SPECIAL_TO_GENERAL = {"S01": "G05", "S02": "G07", "S03": "G08", "S04": "G12", "S05": "G46", "S06": "G14",
                      "S07": "G33", "S08": "G32", "S09": "G36", "S10": "G30"}
GENERAL_TO_SPECIAL = {v: k for k, v in SPECIAL_TO_GENERAL.items()}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm(text) -> str:
    """For quote checks: same letters, ignoring diacritics, letter variants,
    punctuation and spacing (catalogue.normalise)."""
    return catalogue.normalise(text)


def quote_in(quote: str, text: str) -> bool:
    """The quote appears in the text as whole words (a quote that stops in the
    middle of a word, e.g. "عليه" for "عليهم", does not count)."""
    q, t = _norm(quote), _norm(text)
    return bool(q) and f" {q} " in f" {t} "


def _is_saudi(nationality: str) -> Optional[bool]:
    value = str(nationality or "").strip()
    if not value:
        return None
    return value.startswith("سعودي") or value.lower().startswith("saudi")


GCC_WORDS = ("كويتي", "إماراتي", "اماراتي", "بحريني", "قطري", "عماني", "خليجي",
             "kuwait", "emirat", "bahrain", "qatar", "oman")


def nationality_group(nationality: str) -> str:
    """saudi | gcc | other | unknown (who-may-authorise-whom rules depend on it)."""
    value = str(nationality or "").strip()
    if not value:
        return "unknown"
    if _is_saudi(value):
        return "saudi"
    if any(w in value.lower() for w in GCC_WORDS):
        return "gcc"
    return "other"


def situation(request: dict) -> str:
    """A plain description of who authorises whom, so the model looks for the
    SAMA rule about that situation first."""
    principal = nationality_group((request.get("principal") or {}).get("nationality", ""))
    agent = nationality_group((request.get("counter_party") or {}).get("nationality", ""))
    words = {"saudi": "a Saudi citizen", "gcc": "a GCC citizen (non-Saudi)", "other": "a non-Saudi, non-GCC person",
             "unknown": "a person of unknown nationality"}
    text = f"{words[principal]} authorises {words[agent]}"
    relation = request.get("relationship", "")
    if relation == "not_related":
        text += " who is not related to the principal"
    elif relation == "self":
        text = f"{words[principal]} acts in person"
    elif relation:
        text += f" who is the principal's {str(request.get('relationship_en', relation)).lower()}"
    return text + "."


# -----------------------------------------------------------------------------
# 1. POA coverage (code)
# -----------------------------------------------------------------------------
def poa_coverage(action: dict, parsed_poa: dict) -> dict:
    """{status: covered | partial | not_covered | unknown, bank_ok, option_ids, poa_quote, note, note_ar}

    The main option decides first (general / special / account). Then its sub-options:
    every requested extension must be in the POA too; a qualifier is covered when the POA
    has the main option with no qualifier (it covers them all) or lists that qualifier."""
    coverage = _main_coverage(action, parsed_poa)
    if coverage["status"] not in ("covered", "partial") or not coverage.get("option_ids"):
        return coverage
    found = {f["option_id"]: f for f in (parsed_poa.get("items") or {}).get("options") or []}
    main = coverage["option_ids"][0]
    requested = list(action.get("extensions") or [])
    subs = {o["option_id"]: o["child_kind"] for o in catalogue.sub_options(main)}

    def present(option_id):
        twin = catalogue.TWIN_EXTENSIONS.get(option_id, "")
        return option_id if option_id in found else (twin if twin in found else "")

    def lab(option_id, language="en"):
        return catalogue.label(option_id, language)

    # Extensions: each one adds authority, so each one must be written in the POA.
    for ext in [x for x in requested if catalogue.child_kind(x) == "extension"]:
        if not present(ext):
            return dict(coverage, status="not_covered",
                        note=f"The POA allows «{lab(main)}» but not «{lab(ext)}».",
                        note_ar=f"الوكالة تشمل «{lab(main, 'ar')}» ولا تشمل «{lab(ext, 'ar')}».")
        coverage = dict(coverage, option_ids=coverage["option_ids"] + [present(ext)])

    # Qualifiers: the main option alone covers them all; listed qualifiers limit it.
    poa_qualifiers = [q for q, kind in subs.items() if kind == "qualifier" and present(q)]
    wanted = [x for x in requested if catalogue.child_kind(x) == "qualifier"]
    if poa_qualifiers:
        limits_en = ", ".join(f"«{lab(q)}»" for q in poa_qualifiers)
        limits_ar = "، ".join(f"«{lab(q, 'ar')}»" for q in poa_qualifiers)
        missing = [q for q in wanted if q not in poa_qualifiers]
        if missing:
            return dict(coverage, status="not_covered",
                        note=f"The POA allows «{lab(main)}» only {limits_en}, not «{lab(missing[0])}».",
                        note_ar=f"الوكالة تشمل «{lab(main, 'ar')}» {limits_ar} فقط، وليس «{lab(missing[0], 'ar')}».")
        if not wanted:
            return dict(coverage, status="partial",
                        note=f"The POA allows «{lab(main)}» only {limits_en}; the request does not say which.",
                        note_ar=f"الوكالة تشمل «{lab(main, 'ar')}» {limits_ar} فقط؛ ولم يحدد الطلب ذلك.")
        coverage = dict(coverage, option_ids=coverage["option_ids"] + wanted)
    return coverage


def _main_coverage(action: dict, parsed_poa: dict) -> dict:
    options = (parsed_poa.get("items") or {}).get("options") or []
    by_id: dict[str, list[dict]] = {}
    for found in options:
        by_id.setdefault(found["option_id"], []).append(found)
    bank = parsed_poa.get("bank_scope") or {}
    wanted = action.get("option_id") or ""
    account = str(action.get("account_number") or "")

    if not wanted:
        return {"status": "unknown", "bank_ok": bank.get("general_options") == "covered", "option_ids": [],
                "poa_quote": "", "note": "Typed action without a Najiz option: coverage is read from the POA wording."}

    def accounts(option_id):
        return [n for f in by_id.get(option_id, []) for n in (f.get("values") or {}).get("numbers", [])]

    def quote(option_id):
        return (by_id.get(option_id) or [{}])[0].get("segment", "")

    general = wanted if wanted.startswith("G") else SPECIAL_TO_GENERAL.get(wanted, "")
    special = wanted if wanted.startswith("S") else GENERAL_TO_SPECIAL.get(wanted, "")
    general_bank_ok = bank.get("general_options") == "covered"
    special_bank_ok = bank.get("special_options") == "covered"

    # The general option covers every account at the banks in scope.
    if general and general in by_id:
        return {"status": "covered", "bank_ok": general_bank_ok, "option_ids": [general],
                "poa_quote": quote(general), "note": ""}
    # The special option covers only the accounts it lists.
    if special and special in by_id:
        listed = accounts(special)
        if account and account in listed:
            return {"status": "covered", "bank_ok": special_bank_ok, "option_ids": [special],
                    "poa_quote": quote(special), "note": f"Account {account} is listed in the POA."}
        if account and listed:
            return {"status": "not_covered", "bank_ok": special_bank_ok, "option_ids": [special],
                    "poa_quote": quote(special),
                    "note": f"The POA allows this only for account(s) {', '.join(listed)}, not {account}."}
        return {"status": "partial", "bank_ok": special_bank_ok, "option_ids": [special],
                "poa_quote": quote(special),
                "note": "The POA allows this only for specific account(s); the account must be confirmed."}
    if wanted in by_id:
        return {"status": "covered", "bank_ok": general_bank_ok if wanted.startswith("G") else special_bank_ok,
                "option_ids": [wanted], "poa_quote": quote(wanted), "note": ""}
    return {"status": "not_covered", "bank_ok": general_bank_ok, "option_ids": [], "poa_quote": "",
            "note": f"'{catalogue.label(wanted)}' is not among the POA items."}


# -----------------------------------------------------------------------------
# 2. The model
# -----------------------------------------------------------------------------
SYSTEM_PROMPT = """You are a compliance assistant at a Saudi bank. An agent (الوكيل) presents a power of attorney
(وكالة) from Najiz and asks the bank to do one action on the principal's (الموكل) accounts. Decide whether
the bank may do it.

GROUND TRUTH: the SAMA Bank Accounts Rules excerpts given to you (sama_excerpts) are the only rules you may
rely on. SAMA overrides the POA. Do not use any other knowledge, practice or assumption.

The POA decides WHAT the agent was authorised to do; SAMA decides WHETHER the bank may accept it.
`poa_coverage` is the bank's own reading of the POA items for this action (covered / partial /
not_covered / bank_not_covered / unknown); treat it as correct unless the POA text clearly shows otherwise.
bank_not_covered means the action is in the POA but the POA does not cover OUR bank (it names another bank,
or a name that is not our official name): the action cannot be "allowed" on this POA.

OUTCOMES
- allowed: the POA authorises this action and nothing in the SAMA excerpts prevents it with these facts.
- not_allowed: the POA does not authorise it, or a SAMA rule in the excerpts prohibits it with these facts.
- needs_review: a fact needed to decide is missing or unclear, or the excerpts do not settle it.
- refer: a specialist must decide - "legal" (meaning of the POA wording, inheritance, court matters) or
  "compliance" (final exit, frozen/dormant accounts, suspicious or unusual situations).

WHICH RULE TO CITE
Look first for the excerpt that governs THIS situation (facts.situation): who may authorise whom to
operate accounts, given the nationalities of the principal and the agent, their relationship, residency
(iqama) and final exit; then any rule about the action itself (e.g. closing, dormant accounts). Cite the
most specific sentence for the situation. General rules (e.g. identity documents) only support it and are
never the main reason when a more specific rule applies.
Use only the facts given. Never infer a relationship, nationality or residency from names; the
relationship is facts.person_at_counter.relationship_to_principal.
If facts.poa.problems_found_when_reading shows a problem with the POA itself (expired, cancelled, another
bank, another country), cite the SAMA sentence about how an authorisation is created, how long it stays
valid or when it ends - not a rule about identity documents.

REASONS - every reason must be checkable:
- sama_chunk_id: the id in square brackets of the excerpt you rely on, e.g. "SAMA_BANK_ACCOUNTS_RULES_2024-S184-01".
- sama_quote: ONE sentence copied EXACTLY, character for character, from that excerpt. No paraphrase,
  no joining of separate sentences, no "...".
- poa_quote: when the reason is about what the POA says, the exact words from poa_text; else "".
- reason_ar / reason_en: one or two plain sentences for the bank employee.
  """ + poa_wording.PROMPT_RULE + """
Give 1 to 3 reasons, most important first. If you cannot quote SAMA for a conclusion, the outcome is
needs_review.
missing_facts: facts the employee should obtain (in English), [] if none.

Return JSON only:
{"outcome": "allowed|not_allowed|needs_review|refer", "refer_to": "legal|compliance|null",
 "reasons": [{"reason_ar": "", "reason_en": "", "sama_chunk_id": "", "sama_quote": "", "poa_quote": ""}],
 "missing_facts": []}"""


def facts_block(parsed_poa: dict, request: dict) -> dict:
    header = parsed_poa.get("header") or {}
    scope = parsed_poa.get("scope") or {}
    counter = request.get("counter_party") or {}
    principal = request.get("principal") or {}
    return {
        "poa": {
            "number": header.get("poa_number", ""),
            "status": header.get("poa_status", ""),
            "issue_date": (header.get("issue_date") or {}).get("gregorian", ""),
            "expiry_date": (header.get("expiry_date") or {}).get("gregorian", ""),
            "delegation_to_others_allowed": scope.get("delegation_allowed", False),
            "limited_to_inheritance_from": scope.get("inheritance_from", ""),
            "limited_to_country": scope.get("country", ""),
            "bank_scope": parsed_poa.get("bank_scope") or {},
            "problems_found_when_reading": [f["message_en"] for f in parsed_poa.get("flags") or []
                                            if f.get("severity") in ("blocking", "review")],
        },
        "situation": situation(request),
        "principal": {"name": principal.get("name", ""), "nationality": principal.get("nationality", ""),
                      "nationality_group": nationality_group(principal.get("nationality", "")),
                      "is_saudi": _is_saudi(principal.get("nationality", "")),
                      "has_left_on_final_exit": bool(request.get("principal_final_exit"))},
        "person_at_counter": {"name": counter.get("name", ""), "role_in_poa": counter.get("role", ""),
                              "nationality": counter.get("nationality", ""),
                              "is_saudi": _is_saudi(counter.get("nationality", "")),
                              "nationality_group": nationality_group(counter.get("nationality", "")),
                              "relationship_to_principal": request.get("relationship_en", ""),
                              "relationship_proof_seen": bool(request.get("relationship_proof_seen")),
                              "iqama_valid": request.get("agent_iqama_valid")},
        "employee_note": request.get("employee_note", ""),
    }


def poa_text(pages: list[dict]) -> str:
    return "\n".join(str(p.get("page_text") or "") for p in pages)


def _ask_model(action: dict, facts: dict, coverage: dict, poa_full_text: str, chunks: list[dict]) -> dict:
    from .llm import complete_json

    payload = {
        "action": {"text_ar": action.get("action_text_ar", ""), "text_en": action.get("action_text_en", ""),
                   "najiz_option": catalogue.choice_label(action["option_id"], action.get("extensions"))
                   if action.get("option_id") else "",
                   "account_number": action.get("account_number", ""),
                   "dormant_account": bool(action.get("dormant_account")),
                   "note": action.get("note", ""), "employee_original_words": action.get("typed_text", "")},
        "facts": facts,
        "poa_coverage": {k: coverage[k] for k in ("status", "bank_ok", "note")},
        "poa_text": poa_full_text[:6000],
        "sama_excerpts": poa_retrieval.format_context(chunks),
    }
    last_error = None
    for _ in range(max(1, POA_LLM_MAX_ATTEMPTS)):
        try:
            return complete_json(SYSTEM_PROMPT, payload, llm_id=POA_VERIFY_LLM_ID,
                                 temperature=POA_VERIFY_TEMPERATURE, expect_keys=("outcome",))
        except Exception as error:      # unreadable answer twice: try once more, then give up
            last_error = error
    raise RuntimeError(f"The model did not return a usable verdict: {last_error}")


# -----------------------------------------------------------------------------
# 3. Guards
# -----------------------------------------------------------------------------
_ELLIPSIS = re.compile(r"(\.\.\.|…)")


def _clean_quote(value) -> str:
    """Strip quotation marks and a leading/trailing "..." the model may add.
    An ellipsis in the middle means joined fragments: the quote is rejected
    here (match_quote can still recover its longest fragment)."""
    quote = _strip_quote(value)
    return "" if _ELLIPSIS.search(quote) else quote


def _strip_quote(value) -> str:
    quote = str(value or "").strip().strip('"«»“”\'').strip()
    return re.sub(r"^(\.\.\.|…)\s*|\s*(\.\.\.|…)$", "", quote).strip()


_SENTENCE_SPLIT = re.compile(r"(?<=[.؛;:])\s+|\n+|\s+-\s+")


def match_quote(raw_quote, text: str) -> tuple[str, str]:
    """(quote as it appears in `text`, note) or ("", reason). The model often
    quotes SAMA almost exactly (a letter or word changed, two list items joined
    with "..."). Instead of losing the reason, the quote is replaced by the real
    SAMA sentence when one clearly matches - so what is shown is always SAMA's
    own wording."""
    quote = _strip_quote(raw_quote)
    if len(quote) < MIN_QUOTE_CHARS:
        return "", "quote too short"
    if not _ELLIPSIS.search(quote) and quote_in(quote, text):
        return quote, ""
    # Fragments joined with "...": keep the longest one that is really there
    fragments = [f.strip() for f in _ELLIPSIS.split(quote) if f.strip() and not _ELLIPSIS.fullmatch(f.strip())]
    present = [f for f in fragments if len(f) >= MIN_QUOTE_CHARS and quote_in(f, text)]
    if present:
        first = present[0] if len(present[0]) >= 30 else max(present, key=len)   # the opening is usually the rule
        return first, "kept the exact part of a quote that joined several passages"
    # Near-exact: the closest SAMA sentence
    import difflib
    target = _norm(quote.replace("…", " ").replace("...", " "))
    best, best_ratio = "", 0.0
    for sentence in _SENTENCE_SPLIT.split(text):
        sentence = sentence.strip()
        if len(sentence) < MIN_QUOTE_CHARS:
            continue
        ratio = difflib.SequenceMatcher(None, target, _norm(sentence)).ratio()
        if ratio > best_ratio:
            best, best_ratio = sentence, ratio
    if best and best_ratio >= 0.85:
        return best, f"quote replaced by the matching SAMA sentence ({best_ratio:.0%} similar)"
    return "", f"not found in SAMA (closest sentence {best_ratio:.0%} similar)"

def apply_guards(answer: dict, action: dict, coverage: dict, parsed_poa: dict, poa_full_text: str,
                 chunks: list[dict]) -> dict:
    notes = []
    outcome = str(answer.get("outcome") or "").strip().lower()
    if outcome not in POA_OUTCOMES:
        notes.append(f"Unknown outcome '{outcome}' from the model.")
        outcome = "needs_review"
    refer_to = str(answer.get("refer_to") or "").strip().lower()
    refer_to = refer_to if refer_to in POA_REFER_TO else ""
    if outcome == "refer" and not refer_to:
        refer_to = "legal"

    by_id = {c["chunk_id"]: c for c in chunks}
    poa_norm = _norm(poa_full_text)
    reasons, dropped = [], 0
    for reason in (answer.get("reasons") or [])[:5]:
        chunk_id = str(reason.get("sama_chunk_id") or "").strip()
        chunk = by_id.get(chunk_id)
        if not chunk and reason.get("sama_quote"):
            # A wrong or shortened id: look for the quote in every retrieved chunk
            chunk = next((c for c in chunks if match_quote(reason.get("sama_quote"), c["chunk_text"])[0]), None)
            if chunk:
                notes.append(f"Chunk id '{chunk_id}' corrected to {chunk['chunk_id']}.")
        sama_quote, how = (match_quote(reason.get("sama_quote"), chunk["chunk_text"]) if chunk
                           else ("", "the cited chunk was not among the retrieved SAMA text"))
        if how and sama_quote:
            notes.append(f"SAMA quote: {how}.")
        sama_ok = bool(sama_quote)
        poa_quote = _clean_quote(reason.get("poa_quote"))
        poa_ok = (not poa_quote) or quote_in(poa_quote, poa_full_text)
        if not sama_ok and not (poa_quote and poa_ok and outcome == "not_allowed"):
            dropped += 1
            notes.append("Removed reason \"{}\": {} (quoted: «{}»).".format(
                str(reason.get("reason_en") or "")[:120], how, _strip_quote(reason.get("sama_quote"))[:160]))
            continue
        reasons.append({
            "reason_ar": str(reason.get("reason_ar") or "").strip(),
            "reason_en": str(reason.get("reason_en") or "").strip(),
            "sama_chunk_id": chunk["chunk_id"] if sama_ok else "",
            "sama_quote": sama_quote if sama_ok else "",
            "sama_reference": chunk["heading_path"] if sama_ok else "",
            "sama_pages": [chunk["start_page"], chunk["end_page"]] if sama_ok else [],
            "poa_quote": poa_quote if poa_ok else "",
        })
    reasons.sort(key=lambda r: 0 if r["sama_quote"] else 1)      # reasons with a SAMA quote first
    unique, seen = [], set()
    for reason in reasons:                                       # one card entry per SAMA sentence
        key = (reason["sama_chunk_id"], _norm(reason["sama_quote"])) if reason["sama_quote"] else None
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        unique.append(reason)
    reasons = unique
    if dropped:
        notes.append(f"{dropped} reason(s) removed: their quote was not found in SAMA or the POA.")
    has_sama = any(r["sama_quote"] for r in reasons)
    has_poa = any(r["poa_quote"] for r in reasons)
    missing = [str(m).strip() for m in (answer.get("missing_facts") or []) if str(m).strip()]

    def downgrade(note):
        nonlocal outcome
        notes.append(note)
        outcome = "needs_review"

    if outcome in ("allowed", "not_allowed") and not has_sama:
        downgrade(f"'{outcome}' had no verified SAMA quote.")
    if outcome == "allowed":
        if coverage["status"] in ("not_covered", "partial", "bank_not_covered"):
            downgrade(f"The POA coverage check says '{coverage['status']}': {coverage['note']}")
        elif coverage["status"] == "unknown" and not has_poa:
            downgrade("Typed action: no verified POA wording shows it is authorised.")
        if outcome == "allowed" and not coverage.get("bank_ok"):
            downgrade("The POA does not clearly cover our bank (official name).")
        if outcome == "allowed" and missing:
            downgrade("Facts are missing: " + "; ".join(missing))
        if outcome == "allowed" and parsed_poa.get("blocking"):
            downgrade("The POA itself has a problem: " + "; ".join(
                f["message_en"] for f in parsed_poa.get("flags") or [] if f.get("severity") == "blocking"))
    # A problem with the POA itself (expired, cancelled, another bank, another
    # country) is always shown first, with the POA wording it comes from.
    poa_problems = []
    for flag in parsed_poa.get("flags") or []:
        if flag.get("severity") != "blocking":
            continue
        quote = str((flag.get("evidence") or {}).get("quote") or "")
        poa_problems.append({"reason_ar": flag.get("message_ar", ""), "reason_en": flag.get("message_en", ""),
                             "sama_chunk_id": "", "sama_quote": "", "sama_reference": "", "sama_pages": [],
                             "poa_quote": quote if quote and quote_in(quote, poa_full_text) else "",
                             "kind": "poa_problem"})
    if poa_problems and outcome == "allowed":
        outcome = "needs_review"
    return {"outcome": outcome, "refer_to": refer_to if outcome == "refer" else "", "reasons": poa_problems + reasons,
            "missing_facts": missing, "guard_notes": notes}


# -----------------------------------------------------------------------------
# 4. Running and saving
# -----------------------------------------------------------------------------
def consistency_hash(request: dict, parsed_poa: dict, action: dict, chunks: list[dict]) -> str:
    blob = json.dumps({
        "prompt": PROMPT_VERSION, "model": POA_VERIFY_LLM_ID, "request": request.get("request_hash"),
        "action": {k: action.get(k) for k in ("option_id", "extensions", "action_text_ar", "account_number",
                                               "dormant_account", "note")},
        "poa": {k: parsed_poa.get(k) for k in ("header", "parties", "items", "bank_scope")},
        "chunks": [c["chunk_id"] for c in chunks],
    }, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# SAMA's own sentence that an authorisation to operate an account is created
# through a POA: the basis when the POA does not authorise the action.
AUTHORITY_PHRASE = "ينشأ التفويض بتشغيل الحساب"


def _authority_reason(chunks: list[dict]) -> Optional[dict]:
    by_id, _ = poa_retrieval.load_chunks()
    candidates = list(chunks) + [c for c in by_id.values() if c not in chunks]
    for chunk in candidates:
        text = chunk["chunk_text"]
        index = text.find(AUTHORITY_PHRASE)
        if index < 0:
            continue
        start = max(text.rfind(".", 0, index), text.rfind("،", 0, index), text.rfind("\n", 0, index)) + 1
        end = text.find(".", index)
        sentence = text[start:(end + 1 if end > 0 else len(text))].strip()
        return {"sama_chunk_id": chunk["chunk_id"], "sama_quote": sentence, "sama_reference": chunk["heading_path"],
                "sama_pages": [chunk["start_page"], chunk["end_page"]]}
    return None


DECEASED_PHRASE = "لإدارة حسابات المتوفى"
VALIDITY_PHRASE = "ويظل التفويض صالحاً"


def _sentence_with(phrase: str, chunks: list[dict]) -> Optional[dict]:
    """The SAMA sentence containing `phrase` (retrieved chunks first, then all)."""
    by_id, _ = poa_retrieval.load_chunks()
    for chunk in list(chunks) + [c for c in by_id.values() if c not in chunks]:
        text = chunk["chunk_text"]
        index = text.find(phrase)
        if index < 0:
            continue
        if phrase == VALIDITY_PHRASE:
            start, end = index, text.find(".", index)
            sentence = text[start:(end + 1 if end > 0 else len(text))].strip()
        else:
            start = max(text.rfind("\n", 0, index), text.rfind(". ", 0, index)) + 1
            end = text.find("\n", index)
            sentence = text[start:(end if end > 0 else len(text))].strip(" -")
        return {"sama_chunk_id": chunk["chunk_id"], "sama_quote": sentence, "sama_reference": chunk["heading_path"],
                "sama_pages": [chunk["start_page"], chunk["end_page"]]}
    return None


def decided_by_code(coverage: dict, parsed_poa: dict, chunks: list[dict], poa_full_text: str) -> Optional[dict]:
    """Cases the POA itself decides, answered the same way every time (no model):
      - the POA has a blocking problem (expired, cancelled, another bank/country) -> needs_review
      - the action is not in the POA                                              -> not_allowed
      - the action is in the POA but not for our bank                             -> needs_review
      - the POA allows it only for listed accounts and the account is not given   -> needs_review"""
    def poa_reason(en, ar, quote=""):
        return {"reason_en": en, "reason_ar": ar, "sama_chunk_id": "", "sama_quote": "", "sama_reference": "",
                "sama_pages": [], "poa_quote": quote if quote and quote_in(quote, poa_full_text) else "",
                "kind": "poa"}

    authority = _authority_reason(chunks)
    sama = [dict(authority, reason_en="An authorisation to operate an account is created only through the POA "
                                     "(or a bank form), so the bank can act only within what the POA grants.",
                 reason_ar="ينشأ التفويض بتشغيل الحساب عن طريق الوكالة الشرعية، فلا يتصرف البنك إلا في حدود ما تمنحه الوكالة.",
                 poa_quote="", kind="sama")] if authority else []
    if parsed_poa.get("blocking"):
        codes = {f["code"] for f in parsed_poa.get("flags") or [] if f.get("severity") == "blocking"}
        basis = sama
        if codes & {"expired", "status_not_active"}:
            validity = _sentence_with(VALIDITY_PHRASE, chunks)
            if validity:
                basis = [dict(validity, reason_en="An authorisation stays valid only until it is cancelled or its term "
                                                  "ends; this POA is no longer in force.",
                              reason_ar="يظل التفويض صالحاً حتى إلغائه أو انتهاء مدته، وهذه الوكالة لم تعد سارية.",
                              poa_quote="", kind="sama")]
        return {"outcome": "needs_review", "reasons": basis, "notes": ["Decided from the POA itself (POA problem)."]}
    status = coverage["status"]
    inheritance = str((parsed_poa.get("scope") or {}).get("inheritance_from") or "").strip()
    if inheritance and status in ("covered", "unknown"):
        quote = str(((parsed_poa.get("scope") or {}).get("evidence") or {}).get("inheritance", {}).get("quote") or "")
        deceased = _sentence_with(DECEASED_PHRASE, chunks)
        extra = [dict(deceased, reason_en="SAMA sets specific conditions for operating a deceased person's accounts "
                                          "(heirs, inheritance deed); Legal must confirm how they apply.",
                      reason_ar="تحدد قواعد البنك المركزي شروطاً خاصة لإدارة حسابات المتوفى (الورثة وصك حصر الإرث)، "
                                "وتؤكد الشؤون القانونية كيفية تطبيقها.", poa_quote="", kind="sama")] if deceased else []
        return {"outcome": "refer", "refer_to": "legal",
                "reasons": [poa_reason(f"The POA is limited to the inheritance from {inheritance}: it covers the "
                                       "estate's matters, not the principal's own accounts in general.",
                                       f"الوكالة مقيدة بالإرث العائد من {inheritance}: تشمل شؤون التركة وليس حسابات الموكل عموماً.",
                                       quote)] + extra + sama,
                "notes": ["Decided from the POA scope (limited to an inheritance): referred to Legal."]}
    if status == "not_covered":
        return {"outcome": "not_allowed" if sama else "needs_review",
                "reasons": [poa_reason(coverage["note"] or "The action is not among the POA items.",
                                       coverage.get("note_ar") or "الإجراء غير مذكور ضمن بنود الوكالة.",
                                       coverage.get("poa_quote", ""))] + sama,
                "notes": ["Decided from the POA items (action not covered)."]}
    if status == "bank_not_covered":
        bank_segments = [f.get("segment", "") for f in (parsed_poa.get("items") or {}).get("options") or []
                         if (f.get("values") or {}).get("bank")]
        if bank_segments:
            coverage = dict(coverage, poa_quote=bank_segments[-1])
        written = [str((f.get("values") or {}).get("bank") or "") for f in (parsed_poa.get("items") or {}).get("options") or []
                   if (f.get("values") or {}).get("bank")]
        name = written[-1] if written else ""
        return {"outcome": "needs_review",
                "reasons": [poa_reason(
                    (f"For review: the bank is written in the POA as «{name}», not as our full official name "
                     f"(البنك السعودي الفرنسي), and the POA is not for all banks. Please review whether this POA "
                     f"can be accepted for our bank.") if name else
                    ("For review: the POA does not name a bank for these items and is not for all banks. "
                     "Please review whether this POA can be accepted for our bank."),
                    (f"للمراجعة: اسم البنك مكتوب في الوكالة «{name}» وليس بالاسم الرسمي الكامل (البنك السعودي الفرنسي)، "
                     f"والوكالة لا تشمل جميع البنوك. يرجى مراجعة مدى قبول الوكالة لدى بنكنا.") if name else
                    ("للمراجعة: لا تذكر الوكالة بنكاً لهذه البنود ولا تشمل جميع البنوك. يرجى مراجعة مدى قبولها لدى بنكنا."),
                    coverage.get("poa_quote", ""))],
                "notes": ["Left to the employee: the bank name in the POA needs a human review."]}
    if status == "partial":
        return {"outcome": "needs_review",
                "reasons": [poa_reason(coverage["note"],
                                       coverage.get("note_ar") or "الوكالة تسمح بهذا الإجراء لحسابات محددة فقط؛ يلزم تحديد رقم الحساب.",
                                       coverage.get("poa_quote", ""))] + sama,
                "notes": ["Decided from the POA items (the POA limits this action; the request does not say which)."]}
    return None


AUTHORITY_PROMPT = """You are a compliance assistant at a Saudi bank. Decide ONE question only: do the SAMA Bank Accounts
Rules excerpts given to you (sama_excerpts) allow the bank to accept THIS principal (الموكل) authorising THIS agent
(الوكيل) to operate the principal's accounts, given the facts (nationalities, relationship, residency/iqama, final
exit)? Do not judge individual banking actions and do not judge what the POA items cover.

The excerpts are the only rules you may rely on. Use only the facts given; never infer a relationship or a
nationality from names. A rule that prohibits something "except" listed cases allows ONLY those listed cases:
check whether the facts fall within an exception before answering.

OUTCOMES
- allowed: the excerpts permit this principal to authorise this agent (directly, or the facts fall within an
  exception).
- not_allowed: the excerpts prohibit it and the facts do not fall within any exception.
- needs_review: a fact needed to decide is missing or unclear, or the excerpts do not settle it.

REASONS: each with sama_chunk_id (the id in square brackets), sama_quote (ONE sentence copied exactly from that
excerpt) and reason_ar / reason_en (one or two plain sentences). Cite first the rule about who may authorise
whom for this situation. missing_facts: facts the employee should obtain, [] if none.
""" + poa_wording.PROMPT_RULE + """

Return JSON only:
{"outcome": "allowed|not_allowed|needs_review", "reasons": [{"reason_ar": "", "reason_en": "",
 "sama_chunk_id": "", "sama_quote": ""}], "missing_facts": []}"""


def check_authority(parsed_poa: dict, request: dict, pages: list[dict]) -> dict:
    """Who may authorise whom - asked once per verification, so every action of the
    request gets the same answer. Same quote checks as the action verdicts."""
    from .llm import complete_json

    query_action = {"action_text_ar": poa_retrieval.authority_query(request), "source": "picked"}
    shared = poa_retrieval._search(poa_retrieval.authority_query(request))
    chunks = poa_retrieval.retrieve_for_action(query_action, shared).get("chunks") or []
    facts = facts_block(parsed_poa, request)
    payload = {"facts": {k: facts[k] for k in ("situation", "principal", "person_at_counter")},
               "sama_excerpts": poa_retrieval.format_context(chunks)}
    full_text = poa_text(pages)
    dummy_coverage = {"status": "covered", "bank_ok": True, "note": ""}
    clean_poa = dict(parsed_poa, flags=[], blocking=False)
    try:
        answer = complete_json(AUTHORITY_PROMPT, payload, llm_id=POA_VERIFY_LLM_ID,
                               temperature=POA_VERIFY_TEMPERATURE, expect_keys=("outcome",))
        if str(answer.get("outcome") or "") not in ("allowed", "not_allowed", "needs_review"):
            answer["outcome"] = "needs_review"
        verdict = apply_guards(answer, {}, dummy_coverage, clean_poa, full_text, chunks)
    except Exception as exc:
        verdict = {"outcome": "needs_review", "reasons": [], "missing_facts": [],
                   "guard_notes": [f"The authority check could not be completed: {exc}"]}
    for reason in verdict.get("reasons") or []:
        reason["kind"] = "authority"
    verdict["chunk_ids"] = [c["chunk_id"] for c in chunks]
    return verdict


def _with_edits(result: dict, parsed_poa: dict) -> dict:
    """Changes the employee made to the reading are not shown as reasons. A
    change that can affect a verdict (status, dates, nationality, role, items,
    bank, accounts, scope) still stops an automatic "allowed"; that is explained
    under "Why this verdict was adjusted". Fixing a POA number, a name or an ID
    number changes nothing."""
    informational = ("poa_number", " name", " id_number", " id_type")
    decisive = [e for e in parsed_poa.get("employee_edits") or []
                if not any(e["field"].endswith(k) or e["field"] == k.strip() for k in informational)]
    if not decisive or result.get("outcome") != "allowed":
        return result
    listing = "; ".join(f"{e['field']}: «{e['from']}» → «{e['to']}»" for e in decisive[:8])
    return dict(result, outcome="needs_review", guard_notes=list(result.get("guard_notes") or []) + [
        f"Not allowed automatically: the verdict depends on values changed on the Confirm step ({listing})."])


def verify_action(action: dict, parsed_poa: dict, request: dict, pages: list[dict], retrieval: dict,
                  authority: Optional[dict] = None) -> dict:
    result = _with_edits(_verify_action(action, parsed_poa, request, pages, retrieval, authority), parsed_poa)
    result["reasons"] = poa_wording.clean_reasons(result.get("reasons"))
    result["missing_facts"] = [poa_wording.clean(x, "en") for x in result.get("missing_facts") or []]
    return result


def _verify_action(action: dict, parsed_poa: dict, request: dict, pages: list[dict], retrieval: dict,
                   authority: Optional[dict] = None) -> dict:
    chunks = retrieval.get("chunks") or []
    coverage = poa_coverage(action, parsed_poa)
    if coverage["status"] in ("covered", "partial") and not coverage.get("bank_ok"):
        coverage = dict(coverage, status="bank_not_covered",
                        note=(coverage.get("note", "") + " The POA does not clearly cover our bank "
                              "(not named with its official name, and not 'all banks').").strip())
    full_text = poa_text(pages)
    if parsed_poa.get("blocking") and coverage["status"] in ("covered", "partial", "unknown"):
        coverage = dict(coverage, status="poa_unusable")
    fixed = decided_by_code(coverage, parsed_poa, chunks, full_text)
    if fixed is not None:
        verdict = apply_guards({"outcome": fixed["outcome"], "reasons": [], "missing_facts": []},
                               action, coverage, parsed_poa, full_text, chunks)
        problems = [r for r in verdict["reasons"] if r.get("kind") == "poa_problem"]
        verdict.update(outcome=fixed["outcome"], refer_to=fixed.get("refer_to", ""),
                       reasons=problems + fixed["reasons"], guard_notes=fixed["notes"])
        return {"action": action, "coverage": coverage, **verdict, "error": "",
                "retrieved_chunk_ids": [c["chunk_id"] for c in chunks],
                "consistency_hash": consistency_hash(request, parsed_poa, action, chunks)}
    # Who may authorise whom is decided once for the whole request
    if authority and authority.get("outcome") in ("not_allowed", "needs_review"):
        outcome = authority["outcome"]
        notes = ["Decided by the authority check (who may authorise whom), the same for every action."]
        if outcome == "needs_review" and authority.get("missing_facts"):
            notes.append("Missing: " + "; ".join(authority["missing_facts"]))
        return {"action": action, "coverage": coverage, "outcome": outcome, "refer_to": "",
                "reasons": list(authority.get("reasons") or []), "missing_facts": authority.get("missing_facts") or [],
                "guard_notes": notes + list(authority.get("guard_notes") or []), "error": "",
                "retrieved_chunk_ids": authority.get("chunk_ids") or [c["chunk_id"] for c in chunks],
                "consistency_hash": consistency_hash(request, parsed_poa, action, chunks)}
    try:
        facts = facts_block(parsed_poa, request)
        if authority:
            facts["authority_check"] = {"outcome": "allowed", "note": "Already decided for this request: SAMA allows "
                                        "this principal to authorise this agent. Judge only this action."}
        answer = _ask_model(action, facts, coverage, full_text, chunks)
        verdict = apply_guards(answer, action, coverage, parsed_poa, full_text, chunks)
        if authority and verdict["outcome"] == "allowed":
            verdict["reasons"] = list(authority.get("reasons") or [])[:1] + verdict["reasons"]
            seen, unique = set(), []
            for r in verdict["reasons"]:
                key = (r.get("sama_chunk_id"), _norm(r.get("sama_quote", ""))) if r.get("sama_quote") else id(r)
                if key not in seen:
                    seen.add(key)
                    unique.append(r)
            verdict["reasons"] = unique
        error = ""
    except Exception as exc:
        verdict = {"outcome": "needs_review", "refer_to": "", "reasons": [], "missing_facts": [],
                   "guard_notes": [f"The check could not be completed: {exc}"]}
        error = str(exc)
    return {"action": action, "coverage": coverage, **verdict, "error": error,
            "retrieved_chunk_ids": [c["chunk_id"] for c in chunks],
            "consistency_hash": consistency_hash(request, parsed_poa, action, chunks)}


def verify_request(verification_id: str, parsed_poa: dict, request: dict, pages: list[dict], user: str,
                   save: bool = True) -> list[dict]:
    """Every action of the request, checked in parallel; one poa_checks row each."""
    retrievals = poa_retrieval.retrieve_for_request(request)
    actions = request.get("actions") or []
    authority = None
    needs_model = any(poa_coverage(a, parsed_poa)["status"] in ("covered", "unknown") for a in actions)
    if needs_model and not parsed_poa.get("blocking"):
        authority = check_authority(parsed_poa, request, pages)
    with ThreadPoolExecutor(max_workers=max(1, min(POA_VERIFY_MAX_WORKERS, len(actions)))) as pool:
        results = list(pool.map(lambda a: verify_action(a, parsed_poa, request, pages,
                                                         retrievals.get(a["action_id"], {}), authority), actions))
    if save:
        now = utc_now()
        rows = []
        for result in results:
            action = result["action"]
            rows.append({
                "check_id": random_id("PCHK"),
                "verification_id": verification_id,
                "action_index": int(action.get("index") or 0),
                "action_source": action.get("source", ""),
                "option_id": action.get("option_id", ""),
                "action_text": action.get("action_text_ar", ""),
                "typed_text": action.get("typed_text", ""),
                "account_number": action.get("account_number", ""),
                "outcome": result["outcome"],
                "refer_to": result["refer_to"],
                "reasons_json": json.dumps({"reasons": result["reasons"], "coverage": result["coverage"],
                                            "guard_notes": result["guard_notes"], "action": action,
                                            "error": result["error"]}, ensure_ascii=False, default=str),
                "missing_facts_json": json.dumps(result["missing_facts"], ensure_ascii=False),
                "sama_node_ids": ",".join(r["sama_chunk_id"] for r in result["reasons"] if r["sama_chunk_id"]),
                "retrieved_node_ids": ",".join(result["retrieved_chunk_ids"]),
                "consistency_hash": result["consistency_hash"],
                "model_id": POA_VERIFY_LLM_ID,
                "checked_at": now,
                "checked_by": user,
                "employee_decision": "",
                "decision_note": "",
                "decided_by": "",
                "decided_at": "",
            })
            result["check_id"] = rows[-1]["check_id"]
        append_rows(POA_CHECKS_DATASET, rows)
        audit(verification_id, "poa_check", verification_id, "checked", user,
              new_value={"request_hash": request.get("request_hash"),
                         "outcomes": {str(r["action"].get("index")): r["outcome"] for r in results}})
    return results


def summary(results: list[dict]) -> dict:
    counts = {outcome: 0 for outcome in POA_OUTCOMES}
    for result in results:
        counts[result["outcome"]] = counts.get(result["outcome"], 0) + 1
    return counts
