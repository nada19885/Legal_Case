"""
Checks for users and case isolation (access.py + every route of main.py).

Run from the repository root:  python test_access.py
The real Flask routes of main.py are loaded with Dataiku replaced by
in-memory stand-ins; users sign in with the app's own accounts. Checks
that a user only ever sees and reaches their own cases, whatever case id
they send, on every route that takes one.
"""

import importlib.util
import io
import json
import pathlib
import sys
import types

import flask
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parent
FILES, DATASETS = {}, {}          # the case documents folder
OTHER_FOLDERS = {}                 # any other folder (the POA folder): folder id -> {path: bytes}


class _Folder:
    def __init__(self, folder_id="CASE_DOCUMENTS", *_):
        self.files = FILES if folder_id == "CASE_DOCUMENTS" else OTHER_FOLDERS.setdefault(folder_id, {})

    def upload_data(self, path, data):
        self.files[path] = data if isinstance(data, bytes) else data.encode()

    def get_download_stream(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return io.BytesIO(self.files[path])

    def delete_path(self, path):
        self.files.pop(path, None)

    def list_paths_in_partition(self):
        return list(self.files)


class _Dataset:
    def __init__(self, name, **_):
        self.name, self.spec_item = name, {}

    def get_dataframe(self):
        return DATASETS.get(self.name, pd.DataFrame()).copy()

    def write_with_schema(self, frame):
        if self.spec_item.get("appendMode"):
            DATASETS[self.name] = pd.concat([DATASETS.get(self.name, pd.DataFrame()), frame], ignore_index=True)
        else:
            DATASETS[self.name] = frame


dataiku = types.ModuleType("dataiku")
dataiku.Folder, dataiku.Dataset = _Folder, _Dataset
dataiku.api_client = lambda: None
webapp = types.ModuleType("dataiku.customwebapp")
webapp.app = flask.Flask("test")
webapp.__all__ = ["app"]
dataiku.customwebapp = webapp
sys.modules["dataiku"] = dataiku
sys.modules["dataiku.customwebapp"] = webapp
spec = importlib.util.spec_from_file_location("legal_platform", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
package = importlib.util.module_from_spec(spec)
sys.modules["legal_platform"] = package
spec.loader.exec_module(package)

from legal_platform import access, accounts, config  # noqa: E402

# The POA settings live in the project's own config.py on Dataiku; placeholders here.
for name, value in {
        "POA_DOCUMENT_FOLDER_ID": "POA_DOCUMENTS", "POA_DOCUMENTS_DATASET": "poa_documents",
        "POA_DOCUMENT_PAGES_DATASET": "poa_document_pages", "POA_VERIFICATIONS_DATASET": "poa_verifications",
        "POA_CHECKS_DATASET": "poa_checks", "POA_MESSAGES_DATASET": "poa_messages",
        "POA_OPTION_CATALOGUE_DATASET": "poa_option_catalogue", "SAMA_CHUNKS_DATASET": "sama_chunks",
        "POA_SAMA_KB_ID": "kb", "POA_CHAT_LLM_ID": "llm", "POA_PARSE_LLM_ID": "llm", "POA_REQUEST_LLM_ID": "llm",
        "POA_VERIFY_LLM_ID": "llm", "POA_CHAT_MAX_HISTORY_MESSAGES": 6, "POA_FUZZY_MATCH_THRESHOLD": 80,
        "POA_LLM_MAX_ATTEMPTS": 2, "POA_OUTCOMES": ("allowed", "not_allowed", "needs_review", "refer"),
        "POA_REFER_TO": ("legal", "compliance"), "POA_RETRIEVAL_EXPAND_SECTION": True,
        "POA_RETRIEVAL_MAX_CONTEXT_CHARS": 12000, "POA_RETRIEVAL_QUERIES_PER_ACTION": 3,
        "POA_RETRIEVAL_TOP_K": 6, "POA_VERIFY_MAX_WORKERS": 4, "POA_VERIFY_TEMPERATURE": 0.0}.items():
    if not hasattr(config, name):
        setattr(config, name, value)

accounts.PBKDF2_ITERATIONS = 1000                       # fast hashing for the test
main_spec = importlib.util.spec_from_file_location("webapp_main", ROOT / "main.py")
main = importlib.util.module_from_spec(main_spec)
main_spec.loader.exec_module(main)
client = webapp.app.test_client()

failures = []


def check(label, condition):
    print(("[PASS] " if condition else "[FAIL] ") + label)
    if not condition:
        failures.append(label)


TOKENS = {}


def as_user(user):
    return {accounts.SESSION_HEADER: TOKENS[user]} if user else {}


# --- accounts and signing in -------------------------------------------------------------
check("without signing in every route is refused", client.get("/cases").status_code == 401
      and client.post("/create_case", json={"case_name": "x"}).status_code == 401)
made_account = client.post("/auth/register", json={"username": "Nada", "password": "secret-pass-1",
                                                   "display_name": "Nada H."})
TOKENS["nada"] = made_account.get_json()["token"]
TOKENS["omar"] = client.post("/auth/register", json={"username": "omar", "password": "omars-pass-2"}).get_json()["token"]
check("anyone can create an account (no Dataiku account) and is signed in",
      made_account.status_code == 200 and client.get("/me", headers=as_user("nada")).get_json()
      == {"user": "nada", "display_name": "Nada H."})
stored = json.dumps({k: v.decode(errors="ignore") for k, v in FILES.items() if k.startswith("/accounts/")})
check("no password and no session token is stored in the folder",
      "secret-pass-1" not in stored and TOKENS["nada"] not in stored)
check("a taken username, a short password or a bad name is refused",
      client.post("/auth/register", json={"username": "nada", "password": "another-pass"}).status_code == 400
      and client.post("/auth/register", json={"username": "sara", "password": "abc"}).status_code == 400
      and client.post("/auth/register", json={"username": "a b", "password": "long-enough-1"}).status_code == 400)
check("a wrong password is refused; the right one signs in",
      client.post("/auth/login", json={"username": "nada", "password": "wrong-pass"}).status_code == 401
      and client.post("/auth/login", json={"username": "NADA", "password": "secret-pass-1"}).status_code == 200)
for _ in range(accounts.MAX_FAILURES):
    client.post("/auth/login", json={"username": "omar", "password": "wrong-pass"})
check("after repeated wrong passwords the account pauses, even for the right password",
      client.post("/auth/login", json={"username": "omar", "password": "omars-pass-2"}).status_code == 401)
accounts._FAILURES.clear()
check("a forged token is refused", client.get("/cases", headers={accounts.SESSION_HEADER: "forged"}).status_code == 401)
client.set_cookie(accounts.SESSION_COOKIE, TOKENS["nada"])
check("the session cookie works for reading (images, downloads) but not for changes",
      client.get("/me").status_code == 200 and client.post("/create_case", json={"case_name": "x"}).status_code == 401)
client.delete_cookie(accounts.SESSION_COOKIE)
spare = client.post("/auth/login", json={"username": "nada", "password": "secret-pass-1"}).get_json()["token"]
client.post("/auth/logout", headers={accounts.SESSION_HEADER: spare})
accounts._SESSIONS.clear()                           # as after a backend restart: read from the folder
check("signing out ends that session only (also after a restart)",
      client.get("/me", headers={accounts.SESSION_HEADER: spare}).status_code == 401
      and client.get("/me", headers=as_user("nada")).status_code == 200)
check("the password can be changed with the current one",
      client.post("/auth/password", headers=as_user("nada"), json={"current": "nope", "new": "new-pass-123"}).status_code == 400
      and client.post("/auth/password", headers=as_user("nada"),
                      json={"current": "secret-pass-1", "new": "new-pass-123"}).status_code == 200
      and client.post("/auth/login", json={"username": "nada", "password": "new-pass-123"}).status_code == 200)
access.register_case("CASE_DKU", "old.dataiku.login", "litigation")
check("a name that already owns cases (a Dataiku login from before) cannot be registered",
      client.post("/auth/register", json={"username": "old.dataiku.login", "password": "long-enough-1"}).status_code == 400)

# --- creating and listing -------------------------------------------------------------
made = client.post("/create_case", headers=as_user("nada"), json={
    "case_name": "Huda v BSF", "language": "ar", "workflow_type": "litigation", "case_number": "445/2025",
    "client_name": "BSF", "opposing_party": "Huda", "case_type": "account freeze"}).get_json()
nada_case = made["case_id"]
other = client.post("/create_case", headers=as_user("omar"), json={"case_name": "Omar's case"}).get_json()["case_id"]
DATASETS["cases"] = pd.concat([DATASETS["cases"], pd.DataFrame([{"case_id": "CASE_OLD", "case_name": "unowned",
                                                                  "workflow_type": "litigation"}])])
nada_list = client.get("/cases?workflow=litigation", headers=as_user("nada")).get_json()["cases"]
check("a user's case list holds only their own cases (not other users', not unowned old cases)",
      [c["case_id"] for c in nada_list] == [nada_case])
check("the new case's details are kept (case number, client, opposing party, type)",
      nada_list[0]["details"] == {"case_number": "445/2025", "client_name": "BSF", "opposing_party": "Huda",
                                  "case_type": "account freeze"} and nada_list[0]["progress"] == "new")

# --- every case route refuses another user's case -------------------------------------
routes = [(rule.rule, sorted(rule.methods - {"HEAD", "OPTIONS"})) for rule in webapp.app.url_map.iter_rules()
          if rule.endpoint != "static"]
open_routes = {"/me", "/cases", "/create_case", "/bootstrap", "/job_status",
               "/auth/register", "/auth/login", "/auth/logout", "/auth/password"}
leaks = []
for path, methods in routes:
    if path in open_routes:
        continue
    for method in methods:
        for case_id in (other, "CASE_OLD", "../../etc"):
            if method == "GET":
                response = client.get(path, headers=as_user("nada"), query_string={"case_id": case_id, "page_id": "P1"})
            elif path in ("/documents/process", "/agreement/process"):
                response = client.post(path, headers=as_user("nada"), data={"case_id": case_id})
            else:
                response = client.post(path, headers=as_user("nada"), json={"case_id": case_id, "row_id": "R1"})
            if response.status_code != 404:
                leaks.append((method, path, case_id, response.status_code))
check(f"all {sum(len(m) for p, m in routes if p not in open_routes)} case routes answer 'not found' for another "
      f"user's case, an unowned case or a forged id", not leaks)
if leaks:
    print("   ", leaks[:10])
check("the owner reaches their own case", client.get("/state/persist", headers=as_user("nada")).status_code == 405
      and client.post("/state/persist", headers=as_user("nada"),
                      json={"case_id": nada_case, "state": {"pleading_language": "ar"}}).status_code == 200)
check("another user cannot archive someone else's case",
      client.post("/case/archive", headers=as_user("omar"), json={"case_id": nada_case}).status_code == 404)
check("the owner can archive and the case leaves the active list",
      client.post("/case/archive", headers=as_user("nada"), json={"case_id": nada_case}).status_code == 200
      and client.get("/cases", headers=as_user("nada")).get_json()["cases"] == []
      and len(client.get("/cases?archived=1", headers=as_user("nada")).get_json()["cases"]) == 1)

# --- background jobs --------------------------------------------------------------------
with main.JOBS_LOCK:
    main.JOBS["J1"] = {"status": "done", "user": "omar", "case_id": other, "stage": "", "progress": {},
                       "result": {"secret": 1}, "error": None, "finished_at": None}
check("another user's job status is not readable",
      client.get("/job_status?job_id=J1", headers=as_user("nada")).status_code == 404
      and client.get("/job_status?job_id=J1", headers=as_user("omar")).status_code == 200)

# --- the ownership records ---------------------------------------------------------------
try:
    access.register_case(nada_case, "omar", "litigation")
    check("a case cannot be re-registered to another user", False)
except ValueError:
    check("a case cannot be re-registered to another user", True)
check("forged ids are rejected before any file is read", not access.valid_id("../x") and access.case_record("../x") is None)
# --- POA verifications live in their own folder (as poa_intake keeps them) ---------------------
POA_STORE = access.Store("POA_DOCUMENTS")
access.register_case("POAV_OLD1", "old.dataiku.login", "poa_verification", store=POA_STORE)
access.register_case("POAV_OLD2", "old.dataiku.login", "poa_verification", store=POA_STORE)
access.register_case("POAV_ONLY", "poa.only.login", "poa_verification", store=POA_STORE)
check("POA ownership is kept in the POA folder, apart from the cases",
      "POAV_OLD1" not in access.case_owners() and access.case_owners(POA_STORE) == {"old.dataiku.login": 2,
                                                                                     "poa.only.login": 1})
check("a name that owns only POA verifications cannot be registered either",
      client.post("/auth/register", json={"username": "poa.only.login", "password": "abcd"}).status_code == 400)

# --- moving old cases (owned by a Dataiku login) to a workbench account ------------------
check("the owners of all cases are listed", access.case_owners().get("old.dataiku.login") == 1)
preview = access.move_cases("old.dataiku.login", "nada", dry_run=True)
check("a dry run lists the cases but moves nothing",
      [c["case_id"] for c in preview] == ["CASE_DKU"] and access.case_record("CASE_DKU")["owner"] == "old.dataiku.login")
notebook = (ROOT / "notebooks" / "move_cases_to_account.py").read_text()
notebook = notebook.replace('OLD_OWNER = ""', 'OLD_OWNER = "old.dataiku.login"').replace(
    'NEW_OWNER = ""', 'NEW_OWNER = "Nada"').replace("DRY_RUN = True ", "DRY_RUN = False")
exec(compile(notebook, "move_cases_to_account.py", "exec"), {"__name__": "notebook"})
check("the notebook also moves the POA verifications, in the POA folder",
      sorted(r["case_id"] for r in access.user_cases("nada", POA_STORE)) == ["POAV_OLD1", "POAV_OLD2"]
      and access.user_cases("old.dataiku.login", POA_STORE) == []
      and access.case_owners(POA_STORE) == {"nada": 2, "poa.only.login": 1})
check("the notebook moves the old cases to the new account; the case's data is untouched",
      access.case_record("CASE_DKU")["owner"] == "nada"
      and "CASE_DKU" in [r["case_id"] for r in access.user_cases("nada")]
      and access.user_cases("old.dataiku.login") == []
      and client.get("/state/persist", headers=as_user("nada")).status_code == 405
      and client.post("/state/persist", headers=as_user("nada"),
                      json={"case_id": "CASE_DKU", "state": {"x": 1}}).status_code == 200)
check("the old login name still cannot be registered after the move",
      client.post("/auth/register", json={"username": "old.dataiku.login", "password": "long-enough-1"}).status_code == 400)
try:
    access.move_cases("nada", "nada")
    check("moving to the same owner is refused", False)
except ValueError:
    check("moving to the same owner is refused", True)
# --- starting fresh: all accounts deleted -------------------------------------------------
check("a simple password (4 characters) is accepted",
      client.post("/auth/register", json={"username": "simple", "password": "1234"}).status_code == 200)
preview = accounts.reset_accounts(dry_run=True)
check("a dry run lists the accounts and deletes nothing",
      preview["accounts"] == ["nada", "omar", "simple"] and preview["sessions"] >= 3
      and client.get("/me", headers=as_user("nada")).status_code == 200)
notebook = (ROOT / "notebooks" / "reset_accounts.py").read_text().replace("DRY_RUN = True ", "DRY_RUN = False")
exec(compile(notebook, "reset_accounts.py", "exec"), {"__name__": "notebook"})
check("the reset deletes every account and session: everyone is signed out",
      not [p for p in FILES if p.startswith("/accounts/")]
      and client.get("/me", headers=as_user("nada")).status_code == 401
      and client.post("/auth/login", json={"username": "nada", "password": "new-pass-123"}).status_code == 401)
again = client.post("/auth/register", json={"username": "nada", "password": "abcd"})
TOKENS["nada"] = (again.get_json() or {}).get("token", "")
check("signing up again also brings back that user's POA verifications",
      sorted(r["case_id"] for r in access.user_cases("nada", POA_STORE)) == ["POAV_OLD1", "POAV_OLD2"])
check("signing up again with the same username brings that user's cases back",
      again.status_code == 200 and "CASE_DKU" in [r["case_id"] for r in access.user_cases("nada")]
      and client.post("/state/persist", headers=as_user("nada"),
                      json={"case_id": "CASE_DKU", "state": {"y": 1}}).status_code == 200)
check("an old Dataiku login stays taken after the reset",
      client.post("/auth/register", json={"username": "old.dataiku.login", "password": "abcd"}).status_code == 400)
check("the case ownership files hold no password", not any(b"password" in data.lower() for path, data in FILES.items()
                                                          if not path.startswith("/accounts/")))

print()
if failures:
    print(f"{len(failures)} check(s) failed: {failures}")
    raise SystemExit(1)
print("All checks passed.")
