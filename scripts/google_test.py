"""
scripts/google_test.py — quick READ-ONLY checks that each Google skill works.

    python main.py test google gmail              # main account
    python main.py test google calendar --account work
    python main.py test google drive
    python main.py test google contacts
    python main.py test google tasks
    python main.py test google photos
    python main.py test google all --account uni

Nothing is sent, created or deleted. The script never opens a browser — if
an account is not logged in, it tells you to run scripts/google_login.py.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
# Never crash on emoji/accents in subjects when the console isn't UTF-8.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

from core.config import load_config  # noqa: E402
from core.logger import setup_logging  # noqa: E402
from skills.google import auth, calendar, contacts, drive, gmail, photos, tasks  # noqa: E402


def _show(label: str, func: Callable[..., Any], *args: Any, **kwargs: Any) -> bool:
    """Run one call without a browser, print a compact result, return True if it succeeded."""
    with auth.non_interactive():
        result = func(*args, **kwargs)
        error = auth.last_error()
    if error:
        print(f"  [FAIL] {label}: {error}")
        return False
    if isinstance(result, list):
        print(f"  [OK] {label}: {len(result)} item(s)")
        for item in result[:3]:
            print("      ", json.dumps(item, default=str, ensure_ascii=False)[:160])
    else:
        print(f"  [OK] {label}: {json.dumps(result, default=str, ensure_ascii=False)[:200]}")
    return True


def test_gmail(account: str) -> bool:
    """Unread count, inbox, and full body of the newest email."""
    ok = _show("get_unread_count", gmail.get_unread_count, account=account)
    ok &= _show("read_inbox(3)", gmail.read_inbox, 3, account=account)
    with auth.non_interactive():
        inbox = gmail.read_inbox(1, account=account)
    if inbox:
        ok &= _show("get_email(newest)", lambda: {k: (v[:80] if isinstance(v, str) else v)
                                                  for k, v in (gmail.get_email(inbox[0]["email_id"], account=account) or {}).items()})
    ok &= _show("search_emails('newer_than:7d')", gmail.search_emails, "newer_than:7d", account=account, max_results=3)
    return ok


def test_calendar(account: str) -> bool:
    """Today's events, next 7 days, and free 30-minute slots tomorrow."""
    ok = _show("get_todays_events", calendar.get_todays_events, account=account)
    ok &= _show("get_events(7)", calendar.get_events, 7, account=account)
    ok &= _show("find_free_slots(tomorrow, 30)", calendar.find_free_slots, "tomorrow", 30, account=account)
    return ok


def test_drive(account: str) -> bool:
    """Recent files and a search."""
    ok = _show("list_recent_files(3)", drive.list_recent_files, 3, account=account)
    ok &= _show("search_files('docs')", drive.search_files, "docs", 3, account=account)
    return ok


def test_contacts(account: str) -> bool:
    """List a few contacts and search for the first one's name."""
    ok = _show("list_contacts(3)", contacts.list_contacts, 3, account=account)
    with auth.non_interactive():
        people = contacts.list_contacts(1, account=account)
    if people:
        first = people[0]["name"].split()[0]
        ok &= _show(f"search_contacts('{first}')", contacts.search_contacts, first, account=account)
    return ok


def test_tasks(account: str) -> bool:
    """Task lists and pending tasks in the default list."""
    ok = _show("list_tasklists", tasks.list_tasklists, account=account)
    ok &= _show("get_tasks", tasks.get_tasks, account=account)
    return ok


def test_photos(account: str) -> bool:
    """Albums and recent photos (app-created only — empty is normal for a new app)."""
    ok = _show("list_albums", photos.list_albums, account=account)
    ok &= _show("get_recent_photos(3)", photos.get_recent_photos, 3, account=account)
    return ok


TESTS: dict[str, Callable[[str], bool]] = {
    "gmail": test_gmail, "calendar": test_calendar, "drive": test_drive,
    "contacts": test_contacts, "tasks": test_tasks, "photos": test_photos,
}


def main() -> int:
    """Run the selected skill checks and return 0 if all passed."""
    config = load_config()
    setup_logging(config)
    auth.configure(config)
    parser = argparse.ArgumentParser(description="Read-only checks for JARVIS Google skills")
    parser.add_argument("skill", choices=[*TESTS, "all"])
    parser.add_argument("--account", default=None, help="account label (default: google.default_account)")
    args = parser.parse_args()

    try:
        account = auth.resolve_account(args.account)
    except auth.GoogleAuthError as exc:
        print(exc)
        return 2
    if not auth.is_logged_in(account):
        print(f"'{account}' is not logged in: {auth.last_error()}")
        print(f"Run: python main.py login google {account}")
        return 1

    names = list(TESTS) if args.skill == "all" else [args.skill]
    results = {}
    for name in names:
        print(f"\n[{name}] account={account}")
        results[name] = TESTS[name](account)
    print("\nSummary:", ", ".join(f"{n} {'OK' if ok else 'FAILED'}" for n, ok in results.items()))
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
