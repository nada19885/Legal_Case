"""
Users and case ownership: every case belongs to the user who created it,
and only that user can see or change it.
Location: lib/python/legal_platform/access.py

Identity: the user signed in with the workbench's own account
(legal_platform.accounts). user_from_headers (the Dataiku login) is kept
for reference but no longer used.

Ownership: one small JSON per case in the case documents folder,
    /ownership/cases/<case_id>.json   {case_id, owner, workflow_type, details, archived, created_at}
and one index per user listing their cases,
    /ownership/users/<user key>.json  {"cases": [case_id, ...]}
so no dataset schema changes. Every record of a case (documents, pages,
facts, claims, analyses, pleadings, chat) is reached through its case_id,
so checking the case's owner on every request isolates all of them.
Cases without an ownership record belong to nobody and are never shown.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional

from .config import CASE_DOCUMENT_FOLDER_ID

OWNERSHIP_DIR = "/ownership"
_SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")
_LOCK = threading.RLock()
_OWNER_CACHE: dict = {}             # case_id -> (record, read_at)
_CACHE_SECONDS = 30.0
DETAIL_FIELDS = ("case_number", "client_name", "opposing_party", "case_type", "description", "counterparty",
                 "contract_type")


class Store:
    """Where the ownership files live: a Dataiku managed folder, the case
    documents folder unless another folder id is given (the POA module keeps
    its records in its own folder: Store(POA_DOCUMENT_FOLDER_ID)). Tests pass
    a dict-backed store."""

    def __init__(self, folder_id: str = ""):
        self.folder_id = folder_id or CASE_DOCUMENT_FOLDER_ID

    def read(self, path: str) -> Optional[dict]:
        import dataiku
        try:
            with dataiku.Folder(self.folder_id).get_download_stream(path) as stream:
                value = json.loads(stream.read().decode("utf-8"))
            return value if isinstance(value, dict) else None
        except Exception:
            return None

    def write(self, path: str, value: dict) -> None:
        import dataiku
        dataiku.Folder(self.folder_id).upload_data(path, json.dumps(value, ensure_ascii=False).encode("utf-8"))

    def delete(self, path: str) -> None:
        import dataiku
        dataiku.Folder(self.folder_id).delete_path(path)

    def list(self, prefix: str) -> list[str]:
        """Paths in the folder that start with prefix."""
        import dataiku
        return [p for p in dataiku.Folder(self.folder_id).list_paths_in_partition() if p.startswith(prefix)]


STORE = Store()


# -----------------------------------------------------------------------------
# Identity
# -----------------------------------------------------------------------------
def user_from_headers(headers) -> str:
    """The Dataiku login of the browser making the request, or ""."""
    try:
        import dataiku
        info = dataiku.api_client().get_auth_info_from_browser_headers(dict(headers))
    except Exception as error:
        print(f"[access] could not read the Dataiku identity: {error!r}")
        return ""
    return str((info or {}).get("authIdentifier") or "").strip()


def _user_key(user: str) -> str:
    """A file-safe, collision-free name for a user's index."""
    slug = re.sub(r"[^A-Za-z0-9_.-]", "_", user)[:40]
    return f"{slug}_{hashlib.sha256(user.encode('utf-8')).hexdigest()[:16]}"


def valid_id(value: str) -> bool:
    return bool(_SAFE_ID.match(str(value or "")))


# -----------------------------------------------------------------------------
# Ownership records
# -----------------------------------------------------------------------------
def _case_path(case_id: str) -> str:
    return f"{OWNERSHIP_DIR}/cases/{case_id}.json"


def _user_path(user: str) -> str:
    return f"{OWNERSHIP_DIR}/users/{_user_key(user)}.json"


def case_record(case_id: str, store: Store = None) -> Optional[dict]:
    """The ownership record of a case (cached briefly), or None."""
    store = store or STORE
    if not valid_id(case_id):
        return None
    with _LOCK:
        cached = _OWNER_CACHE.get(case_id)
        if cached and time.time() - cached[1] < _CACHE_SECONDS:
            return dict(cached[0]) if cached[0] else None
    record = store.read(_case_path(case_id))
    with _LOCK:
        _OWNER_CACHE[case_id] = (record, time.time())
    return dict(record) if record else None


def owns_case(user: str, case_id: str, store: Store = None) -> bool:
    record = case_record(case_id, store)
    return bool(user) and bool(record) and record.get("owner") == user


def register_case(case_id: str, user: str, workflow_type: str, details: Optional[dict] = None,
                  store: Store = None) -> dict:
    """Make `user` the owner of a new case."""
    store = store or STORE
    if not (user and valid_id(case_id)):
        raise ValueError("A signed-in user and a valid case id are required.")
    record = {
        "case_id": case_id, "owner": user, "workflow_type": workflow_type,
        "details": {k: str(v).strip() for k, v in (details or {}).items() if k in DETAIL_FIELDS and str(v or "").strip()},
        "archived": False, "created_at": datetime.now(timezone.utc).isoformat(),
    }
    with _LOCK:
        if store.read(_case_path(case_id)):
            raise ValueError("That case already has an owner.")
        store.write(_case_path(case_id), record)
        index = store.read(_user_path(user)) or {"user": user, "cases": []}
        if case_id not in index["cases"]:
            index["cases"].append(case_id)
        store.write(_user_path(user), index)
        _OWNER_CACHE[case_id] = (record, time.time())
    return record


def update_case_record(case_id: str, user: str, changes: dict, store: Store = None) -> dict:
    """Change the archive flag or the details of a case the user owns."""
    store = store or STORE
    with _LOCK:
        record = store.read(_case_path(case_id))
        if not record or record.get("owner") != user:
            raise PermissionError("Case not found.")
        if "archived" in changes:
            record["archived"] = bool(changes["archived"])
        if isinstance(changes.get("details"), dict):
            details = dict(record.get("details") or {})
            details.update({k: str(v).strip() for k, v in changes["details"].items() if k in DETAIL_FIELDS})
            record["details"] = {k: v for k, v in details.items() if v}
        store.write(_case_path(case_id), record)
        _OWNER_CACHE[case_id] = (record, time.time())
    return record


def user_cases(user: str, store: Store = None) -> list[dict]:
    """The ownership records of every case of `user` (only records that
    still name them as owner)."""
    store = store or STORE
    if not user:
        return []
    index = store.read(_user_path(user)) or {}
    out = []
    for case_id in index.get("cases") or []:
        record = case_record(case_id, store)
        if record and record.get("owner") == user:
            out.append(record)
    return out


# -----------------------------------------------------------------------------
# The request check
# -----------------------------------------------------------------------------
def requested_case_id(args, form, body) -> str:
    """The case a request is about, wherever the client sent it."""
    for source in (args, form, body if isinstance(body, dict) else {}):
        try:
            value = source.get("case_id")
        except Exception:
            value = None
        if value:
            return str(value).strip()
    return ""


def authorise(user: str, case_id: str, job_case_id: Optional[str] = None,
              owns: Callable[[str, str], bool] = None) -> tuple[int, str]:
    """(status, message) for one request: 401 without a signed-in user, 404
    for a case (or a job's case) the user does not own - the same answer as
    a case that does not exist, so ids cannot be probed - else 200."""
    owns = owns or owns_case
    if not user:
        return 401, "Please sign in to use the workbench."
    for target in (case_id, job_case_id):
        if target is not None and target != "" and not owns(user, target):
            return 404, "Case not found."
    return 200, ""


# -----------------------------------------------------------------------------
# Moving cases to another owner (run by an administrator, e.g. from a notebook)
# -----------------------------------------------------------------------------
def case_owners(store: Store = None) -> dict:
    """owner -> number of cases, over every ownership record in the folder."""
    store = store or STORE
    counts: dict = {}
    for path in store.list(f"{OWNERSHIP_DIR}/cases/"):
        record = store.read(path) or {}
        if record.get("owner"):
            counts[record["owner"]] = counts.get(record["owner"], 0) + 1
    return counts


def move_cases(old_owner: str, new_owner: str, store: Store = None, dry_run: bool = True) -> list[dict]:
    """Give every case owned by old_owner to new_owner: the ownership record
    and both users' case lists. Nothing else changes (the case data is
    reached through the case id). dry_run: only list what would move.
    Returns [{case_id, workflow_type, details}] of the cases moved."""
    store = store or STORE
    old_owner, new_owner = str(old_owner or "").strip(), str(new_owner or "").strip()
    if not old_owner or not new_owner or old_owner == new_owner:
        raise ValueError("Give two different owner names.")
    moved = []
    with _LOCK:
        for path in sorted(store.list(f"{OWNERSHIP_DIR}/cases/")):
            record = store.read(path) or {}
            if record.get("owner") != old_owner or not valid_id(record.get("case_id", "")):
                continue
            moved.append({"case_id": record["case_id"], "workflow_type": record.get("workflow_type", ""),
                          "details": record.get("details") or {}})
            if dry_run:
                continue
            record["owner"] = new_owner
            record.setdefault("moved_from", []).append(
                {"owner": old_owner, "at": datetime.now(timezone.utc).isoformat()})
            store.write(path, record)
            _OWNER_CACHE[record["case_id"]] = (record, time.time())
        if moved and not dry_run:
            ids = [item["case_id"] for item in moved]
            new_index = store.read(_user_path(new_owner)) or {"user": new_owner, "cases": []}
            new_index["cases"] += [case_id for case_id in ids if case_id not in new_index["cases"]]
            store.write(_user_path(new_owner), new_index)
            old_index = store.read(_user_path(old_owner)) or {"user": old_owner, "cases": []}
            old_index["cases"] = [case_id for case_id in old_index.get("cases") or [] if case_id not in ids]
            store.write(_user_path(old_owner), old_index)
    return moved
