"""
Move cases, contract reviews and POA verifications to a workbench account
(run once, in a Dataiku Python notebook).

Everything created before the workbench had its own accounts belongs to the
Dataiku login that created it, so it does not show under a new account.
This moves it: it changes the owner in each ownership file and in the two
users' lists, in the case documents folder (cases and contract reviews) and
in the POA documents folder (POA verifications). The data itself
(documents, pages, facts, reviews, pleadings, chat, POA readings, verdicts
and decisions) is not touched: it is found through the case or
verification id.

How to use
1. In the LEGAL_CASE project: Notebooks > New notebook > Python, using the
   same code environment as the webapp.
2. Paste this whole file into one cell.
3. Run it as it is (DRY_RUN = True). Step 1 prints every owner name and how
   many cases and POA verifications each has: find your old Dataiku login.
4. Set OLD_OWNER (that login) and NEW_OWNER (your new workbench username,
   as shown under your name in the app's sidebar), run again and read the
   list of what would move.
5. Set DRY_RUN = False and run once more. Refresh the app: everything is on
   your dashboard.

Only people with access to the Dataiku project can run this, which is why
it is a notebook and not a button in the app.
"""

from legal_platform import access, accounts, config

OLD_OWNER = ""          # the Dataiku login that owns the old cases, e.g. "nada.h"
NEW_OWNER = ""          # the new workbench username, e.g. "nada@bsf.sa"
DRY_RUN = True          # True: only show what would move. False: move.

STORES = [("Cases and contract reviews", access.STORE)]
if getattr(config, "POA_DOCUMENT_FOLDER_ID", ""):
    STORES.append(("POA verifications", access.Store(config.POA_DOCUMENT_FOLDER_ID)))

# --- 1. who owns what now --------------------------------------------------------------
for title, store in STORES:
    print(f"{title}: owner name: number")
    for owner, count in sorted(access.case_owners(store).items()):
        print(f"  {owner}: {count}")
    print()

# --- 2. move -------------------------------------------------------------------------
if not (OLD_OWNER and NEW_OWNER):
    print("Set OLD_OWNER and NEW_OWNER above, then run again.")
else:
    new_owner = accounts.normalise_username(NEW_OWNER)
    if not access.STORE.read(accounts._account_path(new_owner)):
        raise SystemExit(f"There is no workbench account named '{new_owner}'. Create it in the app first "
                         "(Create account), then run this again.")
    total = 0
    for title, store in STORES:
        moved = access.move_cases(OLD_OWNER, new_owner, store=store, dry_run=DRY_RUN)
        total += len(moved)
        print(f"{title}: {len(moved)}")
        for item in moved:
            details = item["details"]
            label = details.get("case_number") or details.get("counterparty") or ""
            print(f"  {item['case_id']}  {item['workflow_type'] or 'litigation'}  {label}")
    if not total:
        print(f"\nNothing is owned by '{OLD_OWNER}'. Check the name in the lists above (it is case-sensitive).")
    elif DRY_RUN:
        print(f"\n{total} item(s) would move from '{OLD_OWNER}' to '{new_owner}'. "
              "Set DRY_RUN = False and run again to move them.")
    else:
        print(f"\nMoved {total} item(s) from '{OLD_OWNER}' to '{new_owner}'. "
              "Refresh the app (within a minute) to see them on the dashboard.")
