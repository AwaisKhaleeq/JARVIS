"""
scripts/icloud_status.py — check that the iCloud credentials in .env work.

    python scripts/icloud_status.py

Tests each service with a real login and prints Connected / Failed + reason:
    mail       IMAP  (reading)  icloud.imap_host:imap_port
    mail_send  SMTP  (sending)  icloud.smtp_host:smtp_port
    calendar   CalDAV           icloud.caldav_url
    contacts   CardDAV          icloud.carddav_url
Nothing is read, sent or changed. Run this before starting JARVIS.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
# Never crash on emoji/accents in subjects when the console isn't UTF-8.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

from core.config import load_config  # noqa: E402
from core.logger import setup_logging  # noqa: E402
from skills.icloud import auth  # noqa: E402


def main() -> int:
    """Print the connection status of every iCloud service; exit 0 only if all connect."""
    config = load_config()
    setup_logging(config)
    auth.configure(config)

    print("iCloud connection status")
    if not auth.is_configured():
        print("  Not configured:", auth.message("icloud_not_configured"))
        return 1
    print(f"  Apple ID: {auth.apple_id()}   (sending as {auth.from_address()})\n")

    labels = {"mail": "Mail (IMAP)", "mail_send": "Mail sending (SMTP)",
              "calendar": "Calendar (CalDAV)", "contacts": "Contacts (CardDAV)"}
    results = auth.check_all()
    for key, (ok, detail) in results.items():
        status = "Connected" if ok else "Failed"
        print(f"  {labels.get(key, key):<22} {status:<10} {detail}")
    all_ok = all(ok for ok, _ in results.values())
    print("\nAll services connected." if all_ok else "\nSome services failed — see the reasons above.")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
