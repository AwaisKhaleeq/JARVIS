"""
scripts/icloud_test.py — quick READ-ONLY checks of each iCloud skill.

    python main.py test icloud mail       # unread count + 3 latest subjects
    python main.py test icloud calendar   # calendars + today's events
    python main.py test icloud contacts   # first 3 contact names
    python main.py test icloud all        # everything above

Nothing is sent, created, moved, marked read or deleted.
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
from skills.icloud import auth, calendar, contacts, mail  # noqa: E402


def _run(label: str, func: Callable[..., Any], *args: Any, **kwargs: Any) -> tuple[bool, Any]:
    """Call one function, print [OK]/[FAIL] with the recorded reason, return (ok, result)."""
    result = func(*args, **kwargs)
    error = auth.last_error()
    if error:
        print(f"  [FAIL] {label}: {error}")
        return False, result
    count = f"{len(result)} item(s)" if isinstance(result, list) else json.dumps(result, default=str)[:120]
    print(f"  [OK]   {label}: {count}")
    return True, result


def test_mail() -> bool:
    """Unread count, then the 3 latest subjects, then folder names."""
    ok, _ = _run("get_unread_count", mail.get_unread_count)
    ok2, latest = _run("read_inbox(3)", mail.read_inbox, 3)
    for item in latest or []:
        print(f"         - {item['date'][:16]}  {item['sender'][:30]:<30}  {item['subject'][:60]}")
    ok3, folders = _run("list_folders", mail.list_folders)
    if folders:
        print("         folders:", ", ".join(f["name"] for f in folders[:10]))
    return ok and ok2 and ok3


def test_calendar() -> bool:
    """List calendars and print today's events across all of them."""
    ok, cals = _run("get_calendars", calendar.get_calendars)
    for cal in cals or []:
        marks = ("default " if cal["is_default"] else "") + ("" if cal["holds_events"] else "(reminders list)")
        print(f"         - {cal['name']} {marks}")
    ok2, events = _run("get_todays_events('all')", calendar.get_todays_events, "all")
    for event in events or []:
        when = "all day" if event["all_day"] else event["start"][11:16]
        print(f"         - {when:<7} {event['title']}  [{event['calendar']}]")
    if ok2 and not events:
        print("         (no events today)")
    return ok and ok2


def test_contacts() -> bool:
    """Print the first 3 contact names (with email/phone)."""
    ok, people = _run("list_contacts(3)", contacts.list_contacts, 3)
    for person in people or []:
        print(f"         - {person['name']:<28} {person['email'] or '-':<32} {person['phone'] or '-'}")
    return ok


TESTS: dict[str, Callable[[], bool]] = {"mail": test_mail, "calendar": test_calendar, "contacts": test_contacts}


def main() -> int:
    """Run the selected checks; exit 0 only if all pass."""
    config = load_config()
    setup_logging(config)
    auth.configure(config)
    parser = argparse.ArgumentParser(description="Read-only checks for JARVIS iCloud skills")
    parser.add_argument("skill", choices=[*TESTS, "all"])
    args = parser.parse_args()

    if not auth.is_configured():
        print(auth.message("icloud_not_configured"))
        return 1
    names = [n for n in TESTS if n != "mail" or auth.mail_enabled()] if args.skill == "all" else [args.skill]
    results = {}
    for name in names:
        print(f"\n[{name}] Apple ID {auth.apple_id()}")
        results[name] = TESTS[name]()
    print("\nSummary:", ", ".join(f"{n} {'OK' if ok else 'FAILED'}" for n, ok in results.items()))
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
