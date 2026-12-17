"""
POA verification intake: create a verification, store the uploaded POA,
and read its pages - all in POA storage, never in case storage.
Location: lib/python/legal_platform/poa_intake.py

Where things go (POA_DOCUMENTS folder):
    /ownership/...                                   who owns each verification (access.py)
    /verifications/<id>/files/<doc>_<name>.pdf       the uploaded POA
    /verifications/<id>/documents/<doc>/pages/...    page images (pdf_to_images.py)
    /verifications/<id>/extraction/<page>.json       page reading records (extraction.py)
Datasets:
    poa_verifications   one row per change; the latest row of an id is its current state
    poa_documents       one row per change of an uploaded file; latest row wins
    poa_document_pages  page text (same columns as case_document_pages; case_id = verification id)
    audit_events        every action, entity_type "poa_*"
"""

from __future__ import annotations

import mimetypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import pandas as pd

from . import access
from .audit import audit
from .config import (
    POA_DOCUMENT_FOLDER_ID,
    POA_DOCUMENT_PAGES_DATASET,
    POA_DOCUMENTS_DATASET,
    POA_VERIFICATIONS_DATASET,
)
from .ids import random_id
from .storage import append_rows, read_dataset

POA_ROOT = "/verifications"
WORKFLOW_TYPE = "poa_verification"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
STATUSES = ("created", "uploaded", "read", "parsed", "confirmed", "checked", "decided", "failed")

POA_STORE = access.Store(POA_DOCUMENT_FOLDER_ID)

VERIFICATION_FIELDS = ("verification_id", "created_at", "created_by", "updated_at", "status", "poa_number",
                       "poa_status", "principal_name", "agent_name", "decision", "decided_by", "decided_at",
                       "archived")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _folder():
    import dataiku
    return dataiku.Folder(POA_DOCUMENT_FOLDER_ID)


def _latest(frame: pd.DataFrame, key: str) -> pd.DataFrame:
    """Append-only tables: the last row written for a key is the current one."""
    if frame.empty or key not in frame.columns:
        return pd.DataFrame()
    return frame.drop_duplicates(subset=[key], keep="last")


# -----------------------------------------------------------------------------
# Ownership
# -----------------------------------------------------------------------------
def owns_verification(user: str, verification_id: str) -> bool:
    return access.owns_case(user, verification_id, POA_STORE)


def authorise(user: str, verification_id: str) -> tuple[int, str]:
    """Same answers as access.authorise: 401 / 404 / 200."""
    return access.authorise(user, verification_id,
                            owns=lambda u, v: access.owns_case(u, v, POA_STORE))


# -----------------------------------------------------------------------------
# Verifications
# -----------------------------------------------------------------------------
def create_verification(user: str) -> dict:
    """A new, empty verification owned by `user`."""
    if not user:
        raise PermissionError("A signed-in user is required.")
    verification_id = random_id("POAV")
    now = utc_now()
    row = {field: "" for field in VERIFICATION_FIELDS}
    row.update(verification_id=verification_id, created_at=now, created_by=user, updated_at=now,
               status="created", archived="false")
    access.register_case(verification_id, user, WORKFLOW_TYPE, store=POA_STORE)
    append_rows(POA_VERIFICATIONS_DATASET, [row])
    audit(verification_id, "poa_verification", verification_id, "created", user, new_value=row)
    return row


def get_verification(verification_id: str) -> Optional[dict]:
    frame = read_dataset(POA_VERIFICATIONS_DATASET)
    if frame.empty or "verification_id" not in frame.columns:
        return None
    rows = frame[frame["verification_id"].astype(str) == str(verification_id)]
    return rows.iloc[-1].fillna("").to_dict() if not rows.empty else None


def update_verification(verification_id: str, user: str, **changes) -> dict:
    """Write the verification's new state (a new row; the latest row wins)."""
    current = get_verification(verification_id)
    if current is None:
        raise KeyError("Verification not found.")
    if "status" in changes and changes["status"] not in STATUSES:
        raise ValueError(f"Unknown status: {changes['status']}")
    row = {field: str(current.get(field, "") or "") for field in VERIFICATION_FIELDS}
    row.update({k: "" if v is None else str(v) for k, v in changes.items() if k in VERIFICATION_FIELDS})
    row["updated_at"] = utc_now()
    append_rows(POA_VERIFICATIONS_DATASET, [row])
    audit(verification_id, "poa_verification", verification_id, "updated", user,
          old_value={k: current.get(k, "") for k in changes}, new_value={k: row[k] for k in changes if k in row})
    return row


def list_verifications(user: str, include_archived: bool = False) -> list[dict]:
    """The current state of every verification the user owns, newest first."""
    owned = {record["case_id"] for record in access.user_cases(user, POA_STORE)}
    if not owned:
        return []
    frame = _latest(read_dataset(POA_VERIFICATIONS_DATASET), "verification_id")
    if frame.empty:
        return []
    frame = frame[frame["verification_id"].astype(str).isin(owned)]
    if not include_archived and "archived" in frame.columns:
        frame = frame[frame["archived"].astype(str).str.lower() != "true"]
    return frame.sort_values("created_at", ascending=False).fillna("").to_dict("records")


# -----------------------------------------------------------------------------
# Upload
# -----------------------------------------------------------------------------
def _safe_name(filename: str) -> str:
    name = Path(str(filename or "poa.pdf")).name
    return "".join(c if (c.isalnum() or c in "._-") else "_" for c in name) or "poa.pdf"


def save_poa_upload(verification_id: str, filename: str, payload: bytes, user: str,
                    mime_type: str = "") -> dict:
    """Store one uploaded POA PDF and record it in poa_documents."""
    if not payload:
        raise ValueError("The uploaded file is empty.")
    if len(payload) > MAX_UPLOAD_BYTES:
        raise ValueError("The file is larger than 25 MB.")
    if not payload[:1024].lstrip().startswith(b"%PDF"):
        raise ValueError("Only PDF files can be verified.")
    document_id = random_id("PDOC")
    folder_path = f"{POA_ROOT}/{verification_id}/files/{document_id}_{_safe_name(filename)}"
    _folder().upload_data(folder_path, payload)
    row = {
        "poa_document_id": document_id,
        "verification_id": verification_id,
        "folder_path": folder_path,
        "original_filename": str(filename or ""),
        "mime_type": mime_type or mimetypes.guess_type(str(filename or ""))[0] or "application/pdf",
        "file_size_bytes": len(payload),
        "extraction_status": "uploaded",
        "page_count": "",
        "uploaded_at": utc_now(),
        "uploaded_by": user,
    }
    append_rows(POA_DOCUMENTS_DATASET, [row])
    audit(verification_id, "poa_document", document_id, "uploaded", user, new_value=row)
    update_verification(verification_id, user, status="uploaded")
    return row


def _set_document_status(document_row: dict, status: str, page_count="") -> dict:
    row = dict(document_row)
    row["extraction_status"] = status
    if page_count != "":
        row["page_count"] = str(page_count)
    append_rows(POA_DOCUMENTS_DATASET, [row])
    return row


# -----------------------------------------------------------------------------
# Reading the pages
# -----------------------------------------------------------------------------
def read_poa_document(verification_id: str, document_row: dict, payload: bytes, user: str,
                      progress_callback: Optional[Callable[[int, int, int, str], None]] = None,
                      timings: Optional[dict] = None) -> list[dict]:
    """Read every page with the shared page reader, into POA storage only.
    Page summaries are skipped (POA verification does not use them)."""
    from .extraction import extract_pdf_page_by_page

    _set_document_status(document_row, "reading")
    try:
        pages = extract_pdf_page_by_page(
            case_id=verification_id,
            case_document_id=document_row["poa_document_id"],
            pdf_bytes=payload,
            progress_callback=progress_callback,
            document_name=document_row.get("original_filename", ""),
            case_context={"purpose": "Saudi power of attorney (وكالة) issued by Najiz"},
            timings=timings,
            folder_id=POA_DOCUMENT_FOLDER_ID,
            folder_root=POA_ROOT,
            pages_dataset=POA_DOCUMENT_PAGES_DATASET,
            summarise=False,
        )
    except Exception as error:
        _set_document_status(document_row, "failed")
        update_verification(verification_id, user, status="failed")
        audit(verification_id, "poa_document", document_row["poa_document_id"], "read_failed", user,
              reason=f"{type(error).__name__}: {error}")
        raise
    empty = [p.get("page_number") for p in pages if not str(p.get("page_text", "")).strip()]
    _set_document_status(document_row, "read" if not empty else "read_with_gaps", page_count=len(pages))
    audit(verification_id, "poa_document", document_row["poa_document_id"], "read", user,
          new_value={"pages": len(pages), "empty_pages": empty})
    update_verification(verification_id, user, status="read")
    return pages


def upload_and_read(verification_id: str, filename: str, payload: bytes, user: str, mime_type: str = "",
                    progress_callback=None, timings: Optional[dict] = None) -> tuple[dict, list[dict]]:
    """Both steps in one call (what the webapp's background job runs)."""
    document_row = save_poa_upload(verification_id, filename, payload, user, mime_type)
    pages = read_poa_document(verification_id, document_row, payload, user, progress_callback, timings)
    return document_row, pages


# -----------------------------------------------------------------------------
# Reading back
# -----------------------------------------------------------------------------
def verification_documents(verification_id: str) -> list[dict]:
    frame = _latest(read_dataset(POA_DOCUMENTS_DATASET), "poa_document_id")
    if frame.empty:
        return []
    frame = frame[frame["verification_id"].astype(str) == str(verification_id)]
    return frame.fillna("").to_dict("records")


def verification_pages(verification_id: str, poa_document_id: str = "") -> list[dict]:
    """Page rows in page order (the latest reading of each page)."""
    frame = read_dataset(POA_DOCUMENT_PAGES_DATASET)
    if frame.empty or "case_id" not in frame.columns:
        return []
    frame = frame[frame["case_id"].astype(str) == str(verification_id)]
    if poa_document_id:
        frame = frame[frame["case_document_id"].astype(str) == str(poa_document_id)]
    frame = frame.drop_duplicates(subset=["page_id"], keep="last")
    frame = frame.assign(_n=pd.to_numeric(frame["page_number"], errors="coerce")).sort_values("_n")
    return frame.drop(columns="_n").fillna("").to_dict("records")


def page_image_bytes(verification_id: str, page_id: str) -> Optional[bytes]:
    """The PNG of one page (only from this verification's own pages)."""
    row = next((p for p in verification_pages(verification_id) if str(p.get("page_id")) == str(page_id)), None)
    path = str((row or {}).get("page_image_path") or "")
    if not path.startswith(f"{POA_ROOT}/{verification_id}/"):
        return None
    try:
        with _folder().get_download_stream(path) as stream:
            return stream.read()
    except Exception:
        return None


def document_bytes(document_row: dict) -> Optional[bytes]:
    try:
        with _folder().get_download_stream(document_row["folder_path"]) as stream:
            return stream.read()
    except Exception:
        return None
