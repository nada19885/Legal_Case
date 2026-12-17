"""
The request step: what the agent (الوكيل) asks the bank to do, and the facts
the employee confirms at the counter.
Location: lib/python/legal_platform/poa_request.py

Two ways to add an action:
  - picked: the employee chooses a Najiz option (same list as the POA items);
  - typed:  the employee writes the customer's request in their own words
            (Arabic or English). The model rewrites it as one or more clear
            actions and suggests a Najiz option when one means the same thing,
            or "" when none does. Nothing is used until the employee confirms.
The original typed text is always kept next to the confirmed action.

Counter facts (entered by the employee, never guessed):
  - which party in the POA is the person at the counter (normally the agent),
  - the agent's relationship to the principal (الموكل),
  - whether the principal has left on final exit (خروج نهائي),
  - whether proof of the relationship was seen.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Optional

from . import poa_catalogue as catalogue
from .config import POA_REQUEST_LLM_ID
from .ids import random_id

RELATIONSHIPS = {
    "self": ("Self (the principal in person)", "الموكل نفسه"),
    "son": ("Son", "ابن"),
    "daughter": ("Daughter", "ابنة"),
    "father": ("Father", "أب"),
    "mother": ("Mother", "أم"),
    "husband": ("Husband", "زوج"),
    "wife": ("Wife", "زوجة"),
    "brother": ("Brother", "أخ"),
    "sister": ("Sister", "أخت"),
    "other_relative": ("Other relative", "قريب آخر"),
    "not_related": ("Not related", "لا توجد قرابة"),
}
ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
MAX_ACTIONS = 15
MAX_TYPED_CHARS = 1500


def _digits_only(value) -> str:
    return re.sub(r"\D", "", str(value or "").translate(ARABIC_DIGITS))


# -----------------------------------------------------------------------------
# Actions
# -----------------------------------------------------------------------------
def picked_action(option_id: str, account_number: str = "", dormant: bool = False, extensions=None) -> dict:
    """An action picked from the Najiz list: a main option plus any of its sub-options
    (e.g. "إصدار بطاقات صراف آلي" + "استلامها واستلام الأرقام السرية وإدخالها")."""
    option_id, extensions = catalogue.normalise_choice(option_id, extensions)
    if not catalogue.is_request_option(option_id):
        raise ValueError(f"Choose a main Najiz option (not a sub-option or a bank): {option_id}")
    return {
        "action_id": random_id("ACT"),
        "source": "picked",
        "option_id": option_id,
        "extensions": extensions,
        "action_text_ar": catalogue.choice_label(option_id, extensions, "ar"),
        "action_text_en": catalogue.choice_label(option_id, extensions, "en"),
        "typed_text": "",
        "account_number": _digits_only(account_number),
        "dormant_account": bool(dormant),
        "confirmed": True,            # picking from the list is itself the confirmation
    }


def _najiz_menu() -> list[dict]:
    """Main options with their sub-options nested, as the model sees them."""
    menu = []
    for o in catalogue.load_catalogue():
        if not catalogue.is_request_option(o["option_id"]):
            continue
        entry = {"id": o["option_id"], "ar": o["label_ar"], "en": o["label_en"]}
        subs = catalogue.sub_options(o["option_id"])
        if subs:
            entry["sub_options"] = [{"id": c["option_id"], "ar": c["label_ar"], "en": c["label_en"],
                                     "kind": c["child_kind"]} for c in subs]
        menu.append(entry)
    return menu


INTERPRET_PROMPT = """You help a Saudi bank employee record what a customer's agent (الوكيل) wants to do,
before it is checked against a power of attorney.

Input: the employee's note (Arabic or English) and the Najiz list of bank options (id, Arabic, English).
Split the note into separate banking actions: ONE action per banking operation. Never merge two
operations into one action, even when they are in the same sentence. Example:
"يبي يقفل حسابه رقم 123 ويحول الرصيد لحساب ولده" is TWO actions:
  1) close account 123 (option for closing an account),
  2) transfer the balance to his son's account (transfer option; note: destination is his son's account).
Keep details such as the destination, amount or currency in `note`, never drop them.
For each action return:
- action_text_ar: one short, clear Arabic sentence describing only that action (no names, no opinions).
- action_text_en: the same in English.
- option_id: the id of the main Najiz option that means the SAME action, or "" if none does.
  Do not pick an option that is only related or broader/narrower. When unsure, use "".
- sub_option_ids: ids from that option's sub_options that the note asks for, else [].
  kind "qualifier" narrows the option: "تحويل بالعملة المحلية" is the transfer option with the
  local-currency qualifier; a transfer with no currency written gets no qualifier.
  kind "extension" adds to the option: "يطلع له بطاقة صراف ويستلمها ويستلم الرقم السري" is the ATM
  card option with its receive/PIN extension; "يطلع له بطاقة صراف" alone gets no extension.
  Never put a sub-option id in option_id.
- account_number: digits of an account number only if they are written in the note; otherwise "".
- note: anything in the employee's note about this action that the check should know
  (e.g. the account is dormant, the amount, the destination), else "".
Do not decide whether the action is allowed. Do not add actions that are not in the note.

Return JSON only: {"actions": [{"action_text_ar": "", "action_text_en": "", "option_id": "",
"sub_option_ids": [], "account_number": "", "note": ""}]}"""


def interpret_typed_request(typed_text: str) -> list[dict]:
    """Proposed actions for a typed request. Every proposal is unconfirmed."""
    from .llm import complete_json

    text = str(typed_text or "").strip()[:MAX_TYPED_CHARS]
    if not text:
        raise ValueError("Write what the customer wants first.")
    options = catalogue.load_catalogue()
    payload = {"employee_note": text, "najiz_options": _najiz_menu()}
    answer = complete_json(INTERPRET_PROMPT, payload, llm_id=POA_REQUEST_LLM_ID, temperature=0.0,
                           expect_keys=("actions",))
    valid_ids = {o["option_id"] for o in options}
    note_digits = _digits_only(text)
    proposals = []
    for item in (answer.get("actions") or [])[:MAX_ACTIONS]:
        action_ar = str(item.get("action_text_ar") or "").strip()
        action_en = str(item.get("action_text_en") or "").strip()
        if not action_ar and not action_en:
            continue
        option_id, extensions = catalogue.normalise_choice(item.get("option_id"), item.get("sub_option_ids"))
        if option_id not in valid_ids or not catalogue.is_request_option(option_id):
            option_id, extensions = "", []
        account = _digits_only(item.get("account_number"))
        if account and account not in note_digits:      # never accept a number the employee did not write
            account = ""
        proposals.append({
            "action_id": random_id("ACT"),
            "source": "typed",
            "option_id": option_id,
            "extensions": extensions,
            "action_text_ar": action_ar or action_en,
            "action_text_en": action_en or action_ar,
            "typed_text": text,
            "account_number": account,
            "proposed_account_number": account,   # what was read from the employee's words; never edited
            "dormant_account": False,
            "note": str(item.get("note") or "").strip(),
            "suggestions": [] if option_id else catalogue.suggest(action_ar or action_en),
            "confirmed": False,
        })
    if not proposals:
        # The model returned nothing usable: keep the note itself as one action.
        proposals.append({
            "action_id": random_id("ACT"), "source": "typed", "option_id": "", "extensions": [],
            "action_text_ar": text, "action_text_en": text, "typed_text": text,
            "account_number": "", "dormant_account": False, "note": "",
            "suggestions": catalogue.suggest(text), "confirmed": False,
        })
    return proposals


def confirm_action(action: dict, edits: Optional[dict] = None) -> dict:
    """The employee accepts a proposal, optionally after editing it."""
    confirmed = dict(action)
    for key in ("action_text_ar", "action_text_en", "option_id", "extensions", "account_number",
                "dormant_account", "note"):
        if edits and key in edits:
            confirmed[key] = edits[key]
    if confirmed.get("option_id"):
        if not catalogue.get_option(confirmed["option_id"]):
            raise ValueError(f"Unknown Najiz option: {confirmed['option_id']}")
        confirmed["option_id"], confirmed["extensions"] = catalogue.normalise_choice(
            confirmed["option_id"], confirmed.get("extensions"))
        if not catalogue.is_request_option(confirmed["option_id"]):
            raise ValueError("Choose a main Najiz option, not a bank or a sub-option.")
    else:
        confirmed["extensions"] = []
    confirmed["account_number"] = _digits_only(confirmed.get("account_number"))
    confirmed["dormant_account"] = bool(confirmed.get("dormant_account"))
    if not str(confirmed.get("action_text_ar") or confirmed.get("action_text_en") or "").strip():
        raise ValueError("An action needs a description.")
    confirmed["confirmed"] = True
    confirmed.pop("suggestions", None)
    return confirmed


# -----------------------------------------------------------------------------
# The whole request
# -----------------------------------------------------------------------------
_NUMBER_RUN = re.compile(r"[0-9\u0660-\u0669][0-9\u0660-\u0669\s-]*[0-9\u0660-\u0669]|[0-9\u0660-\u0669]")


def _replace_number(text: str, old: str, new: str) -> str:
    """Replace every written form of the account number `old` with `new`."""
    def swap(match):
        return new if _digits_only(match.group(0)) == old else match.group(0)
    return _NUMBER_RUN.sub(swap, str(text or ""))


def _sync_account(action: dict) -> dict:
    """The Account no. field is the employee's final word. When it was changed after the
    typed words were read, the old number is replaced everywhere the check reads it, so the
    description, the note and the employee's words can never contradict the field."""
    action = dict(action)
    old = _digits_only(action.get("proposed_account_number"))
    new = _digits_only(action.get("account_number"))
    if old and new != old:
        if "typed_text_original" not in action:
            action["typed_text_original"] = action.get("typed_text", "")
        for key in ("action_text_ar", "action_text_en", "note", "typed_text"):
            if action.get(key):
                action[key] = _replace_number(action[key], old, new) if new else \
                    _replace_number(action[key], old, "").replace("  ", " ").strip()
        action["proposed_account_number"] = new
    return action


def build_request(parsed_poa: dict, counter_party_index: str, relationship: str, actions: list[dict],
                  principal_final_exit: bool = False, relationship_proof_seen: bool = False,
                  agent_iqama_valid: Optional[bool] = None, employee_note: str = "") -> dict:
    """Validate and freeze the request. Raises ValueError with a message for the screen."""
    parties = parsed_poa.get("parties") or []
    wanted = _digits_only(counter_party_index)
    party = next((p for p in parties if _digits_only(p.get("index")) == wanted and wanted), None)
    if party is None:
        raise ValueError("Choose who is at the counter from the POA parties.")
    if relationship not in RELATIONSHIPS:
        raise ValueError("Choose the agent's relationship to the principal.")
    if not actions:
        raise ValueError("Add at least one action.")
    if len(actions) > MAX_ACTIONS:
        raise ValueError(f"At most {MAX_ACTIONS} actions per verification.")
    unconfirmed = [a for a in actions if not a.get("confirmed")]
    if unconfirmed:
        raise ValueError("Confirm every typed action before running the checks.")

    principal = next((p for p in parties if p.get("role") == "principal"), {})
    request = {
        "counter_party": {k: party.get(k, "") for k in ("index", "role", "role_ar", "name", "nationality",
                                                         "id_type", "id_number")},
        "principal": {k: principal.get(k, "") for k in ("name", "nationality", "id_type", "id_number")},
        "relationship": relationship,
        "relationship_en": RELATIONSHIPS[relationship][0],
        "relationship_ar": RELATIONSHIPS[relationship][1],
        "relationship_proof_seen": bool(relationship_proof_seen),
        "principal_final_exit": bool(principal_final_exit),
        "agent_iqama_valid": agent_iqama_valid,
        "employee_note": str(employee_note or "").strip()[:MAX_TYPED_CHARS],
        "actions": [dict(_sync_account(a), index=i + 1) for i, a in enumerate(actions)],
    }
    request["request_hash"] = request_hash(request)
    return request


def request_hash(request: dict) -> str:
    """Changes whenever anything that affects a verdict changes (used to mark
    old verdicts as stale)."""
    relevant = {k: v for k, v in request.items() if k != "request_hash"}
    blob = json.dumps(relevant, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def relationship_choices(language: str = "ar") -> list[dict]:
    return [{"value": k, "label": v[1] if language == "ar" else v[0]} for k, v in RELATIONSHIPS.items()]
