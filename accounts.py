"""
The workbench's own accounts: people create an account (username and
password) in the app itself, without a Dataiku account. Standard library only.
Location: lib/python/legal_platform/accounts.py

Stored in the case documents folder, next to the case ownership files:
    /accounts/users/<user key>.json     {username, display_name, password: {salt, iterations, hash},
                                         created_at, last_login_at}
    /accounts/sessions/<sha256 of token>.json   {username, created_at, expires_at}
Passwords are never stored: only a salted PBKDF2-SHA256 hash. A session
token is a random 256-bit value given to the browser at sign-in; only its
SHA-256 is stored, so the folder alone cannot be used to sign in.

The browser sends the token in the X-BSF-Session header. Page images and
downloads cannot carry a header, so for GET requests the bsf_session cookie
(set by the page) is accepted too; changes (POST) need the header, so
another site cannot make a signed-in browser change anything.

The signed-in user's id is their username (lower case): cases, POA
verifications and decisions are owned by it, as they were by the Dataiku
login before. A username that already owns cases (a Dataiku login from
before) cannot be registered, so nobody can take over those cases.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from .access import STORE, Store, _user_key, _user_path

ACCOUNTS_DIR = "/accounts"
SESSION_HEADER = "X-BSF-Session"
SESSION_COOKIE = "bsf_session"
SESSION_DAYS = 7
PBKDF2_ITERATIONS = 310_000
MIN_PASSWORD = 4                  # simple passwords are allowed (the pause after wrong tries still applies)
MAX_FAILURES = 5                  # wrong passwords in a row before a pause
LOCK_SECONDS = 60
USERNAME = re.compile(r"^[a-z0-9][a-z0-9._@-]{2,59}$")

_LOCK = threading.RLock()
_SESSIONS: dict = {}              # token hash -> session record (read from the folder once)
_FAILURES: dict = {}              # username -> (count, locked_until)


class AccountError(ValueError):
    """A message to show the person signing in (wrong password, name taken...)."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def normalise_username(value: str) -> str:
    return str(value or "").strip().lower()


def owner_stores(store: Store = None) -> list:
    """Every folder that records who owns what: the cases (and contract
    reviews) and, when configured, the POA verifications."""
    if store is not None:
        return [store]
    from . import config
    stores = [STORE]
    poa_folder = getattr(config, "POA_DOCUMENT_FOLDER_ID", "")
    if poa_folder and poa_folder != getattr(STORE, "folder_id", ""):
        stores.append(Store(poa_folder))
    return stores


def _account_path(username: str) -> str:
    return f"{ACCOUNTS_DIR}/users/{_user_key(username)}.json"


def _session_path(token_hash: str) -> str:
    return f"{ACCOUNTS_DIR}/sessions/{token_hash}.json"


def _hash_token(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def _hash_password(password: str, salt: Optional[bytes] = None, iterations: int = PBKDF2_ITERATIONS) -> dict:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return {"salt": salt.hex(), "iterations": iterations, "hash": digest.hex()}


def _password_matches(password: str, stored: dict) -> bool:
    try:
        expected = _hash_password(password, bytes.fromhex(stored["salt"]), int(stored["iterations"]))["hash"]
        return hmac.compare_digest(expected, str(stored["hash"]))
    except (KeyError, TypeError, ValueError):
        return False


def _check_password_rules(password: str) -> None:
    if len(password or "") < MIN_PASSWORD:
        raise AccountError(f"The password must have at least {MIN_PASSWORD} characters.")
    if len(password) > 256:
        raise AccountError("The password is too long.")


def _new_session(username: str, store: Store) -> str:
    token = secrets.token_urlsafe(32)
    record = {"username": username, "created_at": _now().isoformat(),
              "expires_at": (_now() + timedelta(days=SESSION_DAYS)).isoformat()}
    store.write(_session_path(_hash_token(token)), record)
    with _LOCK:
        _SESSIONS[_hash_token(token)] = record
    return token


# -----------------------------------------------------------------------------
# Accounts
# -----------------------------------------------------------------------------
def register(username: str, password: str, display_name: str = "", store: Store = None) -> dict:
    """Create an account and sign it in: {"token", "user", "display_name"}."""
    store = store or STORE
    username = normalise_username(username)
    if not USERNAME.match(username):
        raise AccountError("Choose a username of 3 to 60 characters: letters, digits, dot, dash, underscore or @.")
    _check_password_rules(password)
    display_name = re.sub(r"\s+", " ", str(display_name or "")).strip()[:80] or username
    with _LOCK:
        if store.read(_account_path(username)):
            raise AccountError("That username is already taken.")
        owners = [(owner_store, owner_store.read(_user_path(username)))
                  for owner_store in owner_stores(None if store is STORE else store)]
        if any(index and not index.get("released") for _, index in owners):
            # The name already owns cases or POA verifications (a Dataiku login from before):
            # never handed to someone else.
            raise AccountError("That username is already taken.")
        for owner_store, index in owners:   # a name released by reset_accounts: its cases go with it
            if index:
                index.pop("released", None)
                owner_store.write(_user_path(username), index)
        store.write(_account_path(username), {
            "username": username, "display_name": display_name,
            "password": _hash_password(password), "created_at": _now().isoformat(),
        })
    return {"token": _new_session(username, store), "user": username, "display_name": display_name}


def login(username: str, password: str, store: Store = None) -> dict:
    """Sign in: {"token", "user", "display_name"}. After MAX_FAILURES wrong
    passwords in a row the account waits LOCK_SECONDS before the next try."""
    store = store or STORE
    username = normalise_username(username)
    with _LOCK:
        count, locked_until = _FAILURES.get(username, (0, 0.0))
        if locked_until > time.time():
            raise AccountError(f"Too many wrong passwords. Try again in {int(locked_until - time.time()) + 1} seconds.")
    account = store.read(_account_path(username)) if username else None
    if not account or not _password_matches(password or "", account.get("password") or {}):
        with _LOCK:
            count += 1
            _FAILURES[username] = (0, time.time() + LOCK_SECONDS) if count >= MAX_FAILURES else (count, 0.0)
        raise AccountError("Wrong username or password.")
    with _LOCK:
        _FAILURES.pop(username, None)
    account["last_login_at"] = _now().isoformat()
    store.write(_account_path(username), account)
    return {"token": _new_session(username, store), "user": username,
            "display_name": account.get("display_name") or username}


def change_password(username: str, current: str, new: str, store: Store = None) -> None:
    store = store or STORE
    account = store.read(_account_path(username))
    if not account or not _password_matches(current or "", account.get("password") or {}):
        raise AccountError("The current password is wrong.")
    _check_password_rules(new)
    account["password"] = _hash_password(new)
    store.write(_account_path(username), account)


def display_name(username: str, store: Store = None) -> str:
    account = (store or STORE).read(_account_path(username)) if username else None
    return (account or {}).get("display_name") or username


# -----------------------------------------------------------------------------
# Sessions
# -----------------------------------------------------------------------------
def session_user(token: str, store: Store = None) -> str:
    """The username a session token belongs to, or "" (unknown or expired)."""
    if not token or len(token) > 200:
        return ""
    token_hash = _hash_token(token)
    with _LOCK:
        record = _SESSIONS.get(token_hash)
    if record is None:
        record = (store or STORE).read(_session_path(token_hash)) or {}
        with _LOCK:
            _SESSIONS[token_hash] = record
    try:
        if not record or datetime.fromisoformat(record["expires_at"]) <= _now():
            return ""
    except (KeyError, TypeError, ValueError):
        return ""
    return str(record.get("username") or "")


def logout(token: str, store: Store = None) -> None:
    """End a session (here and in the folder)."""
    if not token:
        return
    token_hash = _hash_token(token)
    store = store or STORE
    with _LOCK:
        _SESSIONS[token_hash] = {}
    store.write(_session_path(token_hash), {"ended_at": _now().isoformat()})


def user_from_request(headers, cookies, method: str) -> tuple[str, str]:
    """(username, token) of a request: the header token, or for GET
    requests the cookie (images and downloads)."""
    token = str(headers.get(SESSION_HEADER) or "").strip()
    if not token and str(method or "").upper() in {"GET", "HEAD"}:
        token = str((cookies or {}).get(SESSION_COOKIE) or "").strip()
    return session_user(token), token


# -----------------------------------------------------------------------------
# Starting fresh (run by an administrator, from a notebook)
# -----------------------------------------------------------------------------
def reset_accounts(store: Store = None, dry_run: bool = True, release_names: bool = True) -> dict:
    """Delete every workbench account and every session (everyone is signed
    out). {"accounts": [usernames], "sessions": n}. Cases are not deleted.
    release_names: the cases of a deleted account go to whoever registers
    that username next (meant for starting fresh with the same people);
    False: those names stay taken. Old Dataiku logins are never released."""
    store = store or STORE
    users = []
    account_paths = store.list(f"{ACCOUNTS_DIR}/users/")
    session_paths = store.list(f"{ACCOUNTS_DIR}/sessions/")
    for path in account_paths:
        username = str((store.read(path) or {}).get("username") or "")
        if username:
            users.append(username)
    if dry_run:
        return {"accounts": sorted(users), "sessions": len(session_paths)}
    with _LOCK:
        for username in users:
            for owner_store in owner_stores(None if store is STORE else store):
                index = owner_store.read(_user_path(username))
                if index and release_names:
                    index["released"] = True
                    owner_store.write(_user_path(username), index)
        for path in account_paths + session_paths:
            store.delete(path)
        _SESSIONS.clear()
        _FAILURES.clear()
    return {"accounts": sorted(users), "sessions": len(session_paths)}
