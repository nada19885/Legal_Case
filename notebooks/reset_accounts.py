"""
Delete every workbench account and start fresh (run in a Dataiku Python notebook).

Deletes all usernames, passwords and sign-in sessions of the workbench's
own accounts: everyone is signed out and creates a new account. Cases,
contract reviews and their data are NOT deleted.

RELEASE_NAMES = True (default): the cases of a deleted account go to whoever
next creates an account with the same username, so people who sign up again
with their old username get their cases back. Old Dataiku logins (cases from
before the workbench accounts) are never released.
RELEASE_NAMES = False: those usernames stay taken and their cases stay
hidden (move them with move_cases_to_account.py if needed).

How to use
1. In the LEGAL_CASE project: Notebooks > New notebook > Python, using the
   same code environment as the webapp.
2. Paste this whole file into one cell and run it: it lists what would be
   deleted (DRY_RUN = True changes nothing).
3. Set DRY_RUN = False and run again.
4. Restart the webapp backend, so sign-ins it still remembers are dropped too.
"""

from legal_platform import accounts

DRY_RUN = True          # True: only show what would be deleted. False: delete.
RELEASE_NAMES = True    # see above

result = accounts.reset_accounts(dry_run=DRY_RUN, release_names=RELEASE_NAMES)
print(f"Accounts ({len(result['accounts'])}): {', '.join(result['accounts']) or 'none'}")
print(f"Sign-in sessions: {result['sessions']}")
if DRY_RUN:
    print("\nNothing was deleted. Set DRY_RUN = False and run again to delete them.")
else:
    print("\nDeleted. Now restart the webapp backend; everyone then creates a new account.")
