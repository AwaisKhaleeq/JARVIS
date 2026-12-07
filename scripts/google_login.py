"""
scripts/google_login.py — log JARVIS into your Google accounts (one browser login each).

    python main.py login google main          # log in one account
    python main.py login google all           # main, then work, then uni
    python main.py login google work --force  # throw away work's token and log in again
    python main.py login google --status      # show which accounts are logged in

For each account a browser tab opens with that account's email pre-selected.
Pick exactly that account, tick every permission, and approve. The token is
saved to the token_path from config.yaml (token_main.json, ...). If you log
in with the wrong Google account, the token is rejected and nothing is saved.
Accounts are always handled one at a time.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed

from core.config import load_config  # noqa: E402
from core.logger import setup_logging  # noqa: E402
from skills.google import auth  # noqa: E402


def _status() -> int:
    """Print the login state of every configured account; return 0."""
    for account in auth.get_all_accounts():
        ok = auth.is_logged_in(account)
        path = auth.token_path(account)
        state = "logged in" if ok else ("token present but unusable" if path.exists() else "not logged in")
        print(f"  {account:<6} {auth.account_email(account):<32} {state}")
        if not ok and auth.last_error():
            print(f"         -> {auth.last_error()}")
    return 0


def _login(account: str, force: bool) -> bool:
    """Log in one account (browser) and print the result. Returns True on success."""
    email = auth.account_email(account)
    print(f"\n=== {account} ({email}) ===")
    if not force and auth.is_logged_in(account):
        print("  Already logged in. Use --force to log in again.")
        return True
    print("  A browser window will open. Choose", email, "and allow every permission.")
    creds = auth.load_credentials(account, interactive=True, force_login=force, explicit_login=True)
    if creds is None:
        print("  FAILED:", auth.last_error() or "see logs/jarvis_*.log")
        if auth.is_workspace(account):
            print("  This is a Workspace account — its admin may block third-party apps.")
            print("  JARVIS will keep working; this account's features just return empty results.")
        return False
    print("  OK — token saved to", auth.token_path(account))
    return True


def main() -> int:
    """Parse arguments and log in the requested accounts one by one."""
    config = load_config()
    setup_logging(config)
    auth.configure(config)
    accounts = auth.get_all_accounts()

    parser = argparse.ArgumentParser(description="Log JARVIS into Google accounts")
    parser.add_argument("accounts", nargs="*", help=f"account labels ({', '.join(accounts)}) or 'all'")
    parser.add_argument("--force", action="store_true", help="ignore existing tokens and log in again")
    parser.add_argument("--status", action="store_true", help="only show login status")
    args = parser.parse_args()

    if args.status or not args.accounts:
        print("Google account status:")
        _status()
        if not args.accounts:
            print("\nLog in with: python main.py login google all   (or one label at a time)")
        return 0

    targets = accounts if "all" in args.accounts else args.accounts
    results = {}
    for target in targets:
        try:
            label = auth.resolve_account(target)
        except auth.GoogleAuthError as exc:
            print(exc)
            results[target] = False
            continue
        results[label] = _login(label, args.force)

    print("\nSummary:")
    for label, ok in results.items():
        print(f"  {label:<6} {'OK' if ok else 'FAILED'}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
