"""
POA verification workbench: the one module the webapp calls.
Location: lib/python/legal_platform/poa_workbench.py

Steps (one screen each):
  1. upload      create a verification, store and read the POA, parse it
  2. confirm     the employee checks the parsed POA against the page images,
                 edits what was misread, and confirms
  3. request     who is at the counter, relationship, final exit, the actions
                 (picked from Najiz or typed and confirmed)
  4. check       verdict per action with SAMA evidence; the employee approves or
                 rejects each one; chat about the verdicts

State: one JSON per verification in POA_DOCUMENTS
    /verifications/<id>/state.json
holding the parsed POA, the employee's edits, the request, the latest results
and decisions. When the confirmed POA or the request changes after a check,
the results are marked stale and must be run again.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from datetime import datetime, timezone
from typing import Callable, Optional

from . import poa_catalogue as catalogue
from . import poa_discuss, poa_evidence, poa_intake, poa_parse, poa_request, poa_verify
from .audit import audit
from .config import POA_CHECKS_DATASET, POA_DOCUMENT_FOLDER_ID
from .ids import random_id
from .storage import append_rows

STATE_VERSION = 1
_LOCKS: dict = {}
_LOCKS_GUARD = threading.Lock()
EDITABLE_HEADER = ("poa_number", "poa_status", "poa_source")
EDITABLE_PARTY = ("role", "role_ar", "name", "nationality", "id_type", "id_number", "capacity")
DECISIONS = ("approved", "rejected")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _lock(verification_id: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(verification_id, threading.Lock())


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
                          .encode("utf-8")).hexdigest()[:16]


# -----------------------------------------------------------------------------
# State file
# -----------------------------------------------------------------------------
def _state_path(verification_id: str) -> str:
    return f"{poa_intake.POA_ROOT}/{verification_id}/state.json"


def blank_state(verification_id: str) -> dict:
    return {"version": STATE_VERSION, "verification_id": verification_id, "parsed": None, "confirmed": None,
            "confirmed_at": "", "confirmed_by": "", "poa_hash": "", "request": None, "results": None,
            "results_poa_hash": "", "results_request_hash": "", "decisions": {}, "updated_at": utc_now()}


def load_state(verification_id: str) -> dict:
    import dataiku
    try:
        with dataiku.Folder(POA_DOCUMENT_FOLDER_ID).get_download_stream(_state_path(verification_id)) as stream:
            state = json.loads(stream.read().decode("utf-8"))
        if isinstance(state, dict):
            return state
    except Exception:
        pass
    return blank_state(verification_id)


def save_state(state: dict) -> dict:
    import dataiku
    state["updated_at"] = utc_now()
    dataiku.Folder(POA_DOCUMENT_FOLDER_ID).upload_data(
        _state_path(state["verification_id"]), json.dumps(state, ensure_ascii=False, default=str).encode("utf-8"))
    return state


def is_stale(state: dict) -> bool:
    if not state.get("results"):
        return False
    request = state.get("request") or {}
    return (state.get("results_poa_hash") != state.get("poa_hash")
            or state.get("results_request_hash") != request.get("request_hash"))


# -----------------------------------------------------------------------------
# 1. Create, upload, read, parse
# -----------------------------------------------------------------------------
def create(user: str) -> dict:
    row = poa_intake.create_verification(user)
    save_state(blank_state(row["verification_id"]))
    return row


def upload(verification_id: str, filename: str, payload: bytes, user: str, mime_type: str = "",
           progress: Optional[Callable[[int, int, int, str], None]] = None) -> dict:
    """Store the PDF, read its pages and parse them (run as a background job)."""
    with _lock(verification_id):
        state = load_state(verification_id)
        if state.get("confirmed"):
            raise ValueError("This POA is already confirmed. Start a new verification for another POA.")
    document_row, _ = poa_intake.upload_and_read(verification_id, filename, payload, user, mime_type,
                                                 progress_callback=progress)
    pages = poa_intake.verification_pages(verification_id)
    parsed = poa_parse.parse_poa(pages)
    if _reading_incomplete(parsed):
        # The page reader does not always write a page the same way; a second
        # reading usually fixes an incomplete one (what a re-upload would do).
        print(f"[poa] {verification_id}: reading incomplete ({_missing(parsed)}), reading the POA once more")
        poa_intake.read_poa_document(verification_id, document_row, payload, user, progress_callback=progress)
        second = poa_parse.parse_poa(poa_intake.verification_pages(verification_id))
        if _score(second) >= _score(parsed):
            parsed = second
        parsed.setdefault("notes", []).append("The POA was read twice because the first reading was incomplete.")
        audit(verification_id, "poa_parse", verification_id, "reread", user, new_value={"missing": _missing(parsed)})
    with _lock(verification_id):
        state = load_state(verification_id)
        state.update(parsed=parsed, confirmed=None, poa_hash="")
        save_state(state)
    poa_intake.update_verification(verification_id, user, status="parsed",
                                   poa_number=(parsed.get("header") or {}).get("poa_number", ""),
                                   poa_status=(parsed.get("header") or {}).get("poa_status", ""))
    audit(verification_id, "poa_parse", verification_id, "parsed", user,
          new_value={"method": parsed.get("parse_method"), "flags": [f["code"] for f in parsed.get("flags") or []]})
    return parsed


def _missing(parsed: dict) -> list[str]:
    missing = []
    if not (parsed.get("items") or {}).get("options"):
        missing.append("items")
    if not any(p.get("role") == "principal" for p in parsed.get("parties") or []):
        missing.append("principal")
    if not any(p.get("role") == "agent" for p in parsed.get("parties") or []):
        missing.append("agent")
    if not (parsed.get("header") or {}).get("poa_status"):
        missing.append("status")
    return missing


def _reading_incomplete(parsed: dict) -> bool:
    return bool(_missing(parsed))


def _score(parsed: dict) -> int:
    return (len((parsed.get("items") or {}).get("options") or []) + 5 * len(parsed.get("parties") or [])
            - 10 * len(_missing(parsed)))


# -----------------------------------------------------------------------------
# 2. Confirm the reading (with the employee's corrections)
# -----------------------------------------------------------------------------
def _apply_edits(parsed: dict, edits: dict) -> dict:
    """edits = {"header": {field: value}, "parties": [party, ...] (full list),
                "items": [{"option_id", "numbers": [], "bank": ""}, ...] (full list),
                "scope": {"delegation_allowed", "inheritance_from", "country"}}"""
    result = copy.deepcopy(parsed)
    header_edits = (edits or {}).get("header") or {}
    for field in EDITABLE_HEADER:
        if field in header_edits:
            result.setdefault("header", {})[field] = str(header_edits[field] or "").strip()
    for field in ("issue_date", "expiry_date"):
        if field in header_edits and isinstance(header_edits[field], dict):
            date = dict(result.get("header", {}).get(field) or {})
            date.update({k: str(v or "").strip() for k, v in header_edits[field].items()
                         if k in ("hijri", "gregorian")})
            date["consistent"] = None
            result["header"][field] = date
    if isinstance((edits or {}).get("parties"), list):
        old = {str(p.get("index")): p for p in result.get("parties") or []}
        parties = []
        for i, party in enumerate(edits["parties"], 1):
            base = dict(old.get(str(party.get("index")), {}))
            base.update({k: str(party.get(k) or "").strip() for k in EDITABLE_PARTY if k in party})
            base["index"] = str(party.get("index") or i)
            base["edited"] = True
            parties.append(base)
        result["parties"] = parties
    if isinstance((edits or {}).get("items"), list):
        options = []
        for item in edits["items"]:
            option = catalogue.get_option(str(item.get("option_id") or ""))
            if not option:
                continue
            values = {}
            if item.get("numbers"):
                values["numbers"] = [str(n) for n in item["numbers"] if str(n).strip()]
            if item.get("bank"):
                values["bank"] = str(item["bank"]).strip()
            options.append({"option_id": option["option_id"], "label_ar": option["label_ar"],
                            "option_group": option["option_group"],
                            "segment": item.get("segment") or option["label_ar"], "match": "employee",
                            "score": 100, "values": values})
        result.setdefault("items", {})["options"] = options
        result["bank_scope"] = poa_parse._bank_scope(options)
    scope_edits = (edits or {}).get("scope") or {}
    for field in ("delegation_allowed", "inheritance_from", "country"):
        if field in scope_edits:
            result.setdefault("scope", {})[field] = scope_edits[field]
    if "country" in scope_edits:
        country = str(scope_edits["country"] or "")
        result["scope"]["country_is_ksa"] = (None if not country else
                                             any(w in country for w in poa_parse.KSA_WORDS))
    return result


def reading_changes(parsed: dict, confirmed: dict) -> list[dict]:
    """Every value the employee changed from what was read in the POA. A change
    is allowed (to fix a misreading) but never silent: it is shown on every
    verdict, and a verdict that depends on changed values cannot be "allowed"."""
    changes = []

    def add(field, before, after):
        before, after = str(before or "").strip(), str(after or "").strip()
        if before != after:
            changes.append({"field": field, "from": before, "to": after})

    ph, ch = parsed.get("header") or {}, confirmed.get("header") or {}
    for key in ("poa_number", "poa_status"):
        add(key, ph.get(key), ch.get(key))
    for key in ("issue_date", "expiry_date"):
        for part in ("hijri", "gregorian"):
            add(f"{key}.{part}", (ph.get(key) or {}).get(part), (ch.get(key) or {}).get(part))
    old_parties = {str(p.get("index")): p for p in parsed.get("parties") or []}
    for party in confirmed.get("parties") or []:
        before = old_parties.get(str(party.get("index")), {})
        for key in ("role", "name", "nationality", "id_type", "id_number"):
            add(f"party {party.get('index')} {key}", before.get(key), party.get(key))
    ps, cs = parsed.get("scope") or {}, confirmed.get("scope") or {}
    for key in ("delegation_allowed", "inheritance_from", "country"):
        add(f"scope {key}", ps.get(key), cs.get(key))

    def items(p):
        return {(o["option_id"], ",".join((o.get("values") or {}).get("numbers") or []),
                 (o.get("values") or {}).get("bank", "")) for o in (p.get("items") or {}).get("options") or []}
    for removed in sorted(items(parsed) - items(confirmed)):
        add("item removed", f"{removed[0]} {removed[1]} {removed[2]}".strip(), "")
    for added in sorted(items(confirmed) - items(parsed)):
        add("item added/changed", "", f"{added[0]} {added[1]} {added[2]}".strip())
    return changes


def confirm_reading(verification_id: str, user: str, edits: Optional[dict] = None) -> dict:
    with _lock(verification_id):
        state = load_state(verification_id)
        if not state.get("parsed"):
            raise ValueError("Upload and read the POA first.")
        confirmed = _apply_edits(state["parsed"], edits or {})
        # Flags are recomputed from the confirmed facts (an edit can clear or raise one)
        blocking_codes = {"status_not_active", "expired", "outside_ksa", "other_bank"}
        header = confirmed.get("header") or {}
        flags = [f for f in confirmed.get("flags") or [] if f["code"] not in blocking_codes
                 and not (f["code"] == "missing_poa_number" and header.get("poa_number"))]
        # Re-raised from the confirmed facts, keeping the wording and POA evidence of
        # the original reading when it still applies.
        original = {f["code"]: f for f in state["parsed"].get("flags") or []}
        evidence = confirmed.get("evidence") or {}
        scope = confirmed.get("scope") or {}
        items_quote = {"page": (confirmed.get("items") or {}).get("page", 1),
                       "quote": ((confirmed.get("items") or {}).get("text") or "")[:200]}

        def raise_flag(code, en, ar, ev=None):
            flags.append(original.get(code) or poa_parse._flag(code, "blocking", en, ar, ev))

        status = header.get("poa_status", "")
        if status and status not in poa_parse.ACTIVE_STATUSES:
            raise_flag("status_not_active", f"The POA status is '{status}'.", f"حالة الوكالة: {status}.",
                       evidence.get("poa_status"))
        expiry = (header.get("expiry_date") or {}).get("gregorian", "")
        if expiry and expiry < utc_now()[:10]:
            raise_flag("expired", f"The POA expired on {expiry}.", f"الوكالة منتهية بتاريخ {expiry}.",
                       evidence.get("expiry_date"))
        if scope.get("country_is_ksa") is False:
            country = scope.get("country", "")
            raise_flag("outside_ksa", f"The POA is limited to: {country}.", f"الوكالة مقيدة بـ: {country}.",
                       (scope.get("evidence") or {}).get("country"))
        if (confirmed.get("bank_scope") or {}).get("general_options") == "other_bank":
            raise_flag("other_bank", "The POA names another bank only.", "الوكالة تخص بنكاً آخر فقط.", items_quote)
        bank = confirmed.get("bank_scope") or {}
        if bank.get("general_options") == "covered":
            flags = [f for f in flags if f["code"] not in ("bank_unclear", "named_bank_unclear")]
        if bank.get("special_options") in ("covered", "none"):
            flags = [f for f in flags if not f["code"].startswith("special_bank_")]
        confirmed["flags"] = flags
        confirmed["blocking"] = any(f["severity"] == "blocking" for f in flags)
        confirmed["employee_edits"] = reading_changes(state["parsed"], confirmed)
        state.update(confirmed=confirmed, confirmed_at=utc_now(), confirmed_by=user,
                     poa_hash=_hash({k: confirmed.get(k) for k in ("header", "parties", "items", "scope",
                                                                     "bank_scope")}))
        save_state(state)
    principal = next((p for p in confirmed.get("parties") or [] if p.get("role") == "principal"), {})
    agent = next((p for p in confirmed.get("parties") or [] if p.get("role") == "agent"), {})
    poa_intake.update_verification(verification_id, user, status="confirmed",
                                   poa_number=header.get("poa_number", ""), poa_status=header.get("poa_status", ""),
                                   principal_name=principal.get("name", ""), agent_name=agent.get("name", ""))
    audit(verification_id, "poa_reading", verification_id, "confirmed", user, new_value={"edits": edits or {}})
    return confirmed


# -----------------------------------------------------------------------------
# 3. The request
# -----------------------------------------------------------------------------
def interpret(verification_id: str, typed_text: str) -> list[dict]:
    return poa_request.interpret_typed_request(typed_text)


def set_request(verification_id: str, user: str, body: dict) -> dict:
    """body = {"counter_party_index", "relationship", "principal_final_exit", "relationship_proof_seen",
               "agent_iqama_valid", "employee_note",
               "actions": [{"source": "picked", "option_id", "extensions", "account_number", "dormant_account"} |
                           {"source": "typed", ...confirmed proposal...}]}"""
    with _lock(verification_id):
        state = load_state(verification_id)
        if not state.get("confirmed"):
            raise ValueError("Confirm the POA reading first.")
        actions = []
        for item in body.get("actions") or []:
            if item.get("source") == "typed":
                actions.append(poa_request.confirm_action(item) if item.get("confirmed") else item)
            else:
                actions.append(poa_request.picked_action(item.get("option_id", ""), item.get("account_number", ""),
                                                         bool(item.get("dormant_account")),
                                                         extensions=item.get("extensions") or []))
        request = poa_request.build_request(
            state["confirmed"], body.get("counter_party_index", ""), body.get("relationship", ""), actions,
            principal_final_exit=bool(body.get("principal_final_exit")),
            relationship_proof_seen=bool(body.get("relationship_proof_seen")),
            agent_iqama_valid=body.get("agent_iqama_valid"), employee_note=body.get("employee_note", ""))
        state["request"] = request
        save_state(state)
    audit(verification_id, "poa_request", verification_id, "saved", user,
          new_value={"request_hash": request["request_hash"],
                     "actions": [{k: a.get(k) for k in ("index", "source", "option_id", "action_text_ar",
                                                        "typed_text", "account_number")}
                                 for a in request["actions"]]})
    return request


# -----------------------------------------------------------------------------
# 4. Check, decide, discuss
# -----------------------------------------------------------------------------
def run_check(verification_id: str, user: str) -> dict:
    """Verdicts for every action (run as a background job, ~15-45 s)."""
    with _lock(verification_id):
        state = load_state(verification_id)
        if not state.get("confirmed") or not state.get("request"):
            raise ValueError("Confirm the POA and the request first.")
        confirmed, request = state["confirmed"], state["request"]
    pages = poa_intake.verification_pages(verification_id)
    results = poa_verify.verify_request(verification_id, confirmed, request, pages, user)
    results = [poa_evidence.attach_evidence(r, pages) for r in results]
    with _lock(verification_id):
        state = load_state(verification_id)
        state.update(results=results, results_poa_hash=state.get("poa_hash"),
                     results_request_hash=(state.get("request") or {}).get("request_hash"), decisions={})
        save_state(state)
    poa_intake.update_verification(verification_id, user, status="checked", decision="", decided_by="",
                                   decided_at="")
    return {"results": results, "summary": poa_verify.summary(results)}


def decide(verification_id: str, user: str, action_index: int, decision: str, note: str = "") -> dict:
    """The employee's decision on one verdict. The employee may disagree with the
    verdict, but must then give a note."""
    if decision not in DECISIONS:
        raise ValueError("The decision must be approved or rejected.")
    with _lock(verification_id):
        state = load_state(verification_id)
        if not state.get("results"):
            raise ValueError("Run the check first.")
        if is_stale(state):
            raise ValueError("The POA or the request changed after the check. Run the check again.")
        result = next((r for r in state["results"] if int(r["action"].get("index") or 0) == int(action_index)), None)
        if result is None:
            raise KeyError("Action not found.")
        disagrees = ((result["outcome"] == "allowed" and decision == "rejected")
                     or (result["outcome"] != "allowed" and decision == "approved"))
        if disagrees and not str(note or "").strip():
            raise ValueError("Add a note explaining why your decision differs from the verdict.")
        entry = {"decision": decision, "note": str(note or "").strip(), "decided_by": user, "decided_at": utc_now(),
                 "verdict": result["outcome"], "differs_from_verdict": disagrees}
        state["decisions"][str(action_index)] = entry
        save_state(state)
        all_decided = len(state["decisions"]) == len(state["results"])
    action = result["action"]
    append_rows(POA_CHECKS_DATASET, [{
        "check_id": result.get("check_id") or random_id("PCHK"), "verification_id": verification_id,
        "action_index": int(action_index), "action_source": action.get("source", ""),
        "option_id": action.get("option_id", ""), "action_text": action.get("action_text_ar", ""),
        "typed_text": action.get("typed_text", ""), "account_number": action.get("account_number", ""),
        "outcome": result["outcome"], "refer_to": result.get("refer_to", ""), "reasons_json": "",
        "missing_facts_json": "", "sama_node_ids": "", "retrieved_node_ids": "",
        "consistency_hash": result.get("consistency_hash", ""), "model_id": "", "checked_at": "", "checked_by": "",
        "employee_decision": decision, "decision_note": entry["note"], "decided_by": user,
        "decided_at": entry["decided_at"]}])
    audit(verification_id, "poa_decision", str(action_index), decision, user, new_value=entry)
    if all_decided:
        approved = sum(1 for d in state["decisions"].values() if d["decision"] == "approved")
        poa_intake.update_verification(verification_id, user, status="decided",
                                       decision=f"{approved}/{len(state['results'])} approved",
                                       decided_by=user, decided_at=entry["decided_at"])
    return entry


def discuss(verification_id: str, user: str, question: str, language: str = "ar") -> dict:
    state = load_state(verification_id)
    if not state.get("results"):
        raise ValueError("Run the check first.")
    pages = poa_intake.verification_pages(verification_id)
    full_text = "\n".join(str(p.get("page_text") or "") for p in pages)
    return poa_discuss.ask(verification_id, question, user, state["results"], state["confirmed"],
                           state["request"], full_text, language)


# -----------------------------------------------------------------------------
# What the screens need
# -----------------------------------------------------------------------------
def snapshot(verification_id: str) -> dict:
    """Everything one verification's screens show (no page images: those are
    fetched one by one through page_image)."""
    state = load_state(verification_id)
    pages = poa_intake.verification_pages(verification_id)
    step = ("upload" if not state.get("parsed") else "confirm" if not state.get("confirmed")
            else "request" if not state.get("request") else "check")
    return {
        "verification": poa_intake.get_verification(verification_id),
        "documents": poa_intake.verification_documents(verification_id),
        "pages": [{"page_id": p["page_id"], "page_number": p["page_number"]} for p in pages],
        "parsed": state.get("parsed"),
        "confirmed": state.get("confirmed"),
        "request": state.get("request"),
        "results": state.get("results"),
        "summary": poa_verify.summary(state["results"]) if state.get("results") else None,
        "decisions": state.get("decisions") or {},
        "stale": is_stale(state),
        "step": step,
        "messages": poa_discuss.history(verification_id),
    }


def catalogue_for_screen(language: str = "ar") -> list[dict]:
    """kind: '' = main option, extension / qualifier = goes with its parent, scope = bank (not an action).
    requestable: offered in the Step 3 list."""
    return [{"option_id": o["option_id"], "group": o["option_group"], "parent_id": o["parent_id"],
             "label": o["label_ar"] if language == "ar" else o["label_en"], "label_ar": o["label_ar"],
             "label_en": o["label_en"], "input_type": o["input_type"],
             "kind": catalogue.child_kind(o["option_id"]),
             "requestable": catalogue.is_request_option(o["option_id"])} for o in catalogue.load_catalogue()]


def page_image(verification_id: str, page_id: str) -> Optional[bytes]:
    return poa_intake.page_image_bytes(verification_id, page_id)
