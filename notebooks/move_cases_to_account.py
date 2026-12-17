"""
Move cases to a workbench account (run once, in a Dataiku Python notebook).

Cases created before the workbench had its own accounts belong to the
Dataiku login that created them, so they do not show under a new account.
This moves them: it changes the owner in each case's ownership file and in
the two users' case lists. The case data itself (documents, pages, facts,
reviews, pleadings, chat) is not touched: it is found through the case id.

How to use
1. In the LEGAL_CASE project: Notebooks > New notebook > Python, using the
   same code environment as the webapp.
2. Paste this whole file into one cell.
3. Run it as it is (DRY_RUN = True). Step 1 prints every owner name and how
   many cases each has: find your old Dataiku login there.
4. Set OLD_OWNER (that login) and NEW_OWNER (your new workbench username,
   as shown under your name in the app's sidebar), run again and read the
   list of cases that would move.
5. Set DRY_RUN = False and run once more. Refresh the app: the cases are on
   your dashboard.

Only people with access to the Dataiku project can run this, which is why
it is a notebook and not a button in the app.
"""

from legal_platform import access, accounts

OLD_OWNER = ""          # the Dataiku login that owns the old cases, e.g. "nada.h"
NEW_OWNER = ""          # the new workbench username, e.g. "nada@bsf.sa"
DRY_RUN = True          # True: only show what would move. False: move.

# --- 1. who owns cases now -----------------------------------------------------------
print("Owners of cases (name: number of cases)")
for owner, count in sorted(access.case_owners().items()):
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
    cases = access.move_cases(OLD_OWNER, new_owner, dry_run=DRY_RUN)
    if not cases:
        print(f"No case is owned by '{OLD_OWNER}'. Check the name in the list above (it is case-sensitive).")
    for item in cases:
        details = item["details"]
        label = details.get("case_number") or details.get("counterparty") or ""
        print(f"  {item['case_id']}  {item['workflow_type'] or 'litigation'}  {label}")
    if cases and DRY_RUN:
        print(f"\n{len(cases)} case(s) would move from '{OLD_OWNER}' to '{new_owner}'. "
              "Set DRY_RUN = False and run again to move them.")
    elif cases:
        print(f"\nMoved {len(cases)} case(s) from '{OLD_OWNER}' to '{new_owner}'. "
              "Refresh the app (within a minute) to see them on the dashboard.")
