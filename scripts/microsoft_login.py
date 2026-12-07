"""
scripts/microsoft_login.py — connect JARVIS to Microsoft 365 / Outlook (device code login).

    python main.py login microsoft           # log in (or confirm the existing login)
    python main.py login microsoft --force   # forget the saved token and log in again

No browser opens by itself: the script prints a URL (microsoft.com/devicelogin)
and a short code. Open the URL on any device, enter the code, sign in and
accept the permissions. The token cache is saved to microsoft.token_path
(token_microsoft.json) and refreshed silently afterwards.

Requires MICROSOFT_CLIENT_ID and MICROSOFT_TENANT_ID in .env, and
"Allow public client flows" = Yes on the Azure app registration.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

from core.config import load_config  # noqa: E402
from core.logger import setup_logging  # noqa: E402
from skills.microsoft import microsoft  # noqa: E402


def main() -> int:
    """Run the device-code flow (unless already logged in) and print the signed-in user."""
    config = load_config()
    setup_logging(config)
    microsoft.CFG.configure(config)
    parser = argparse.ArgumentParser(description="Log JARVIS into Microsoft 365")
    parser.add_argument("--force", action="store_true", help="discard the saved token first")
    args = parser.parse_args()

    if not microsoft.is_configured():
        print(microsoft.msg("microsoft_not_configured"))
        return 1
    token_file = microsoft.CFG.path("token_path")
    if args.force and token_file.exists():
        token_file.unlink()
        print("Removed the old Microsoft token.")

    if microsoft.get_token() is None:
        print("Starting Microsoft sign-in...\n")
        result = microsoft.device_login(show=lambda text: print(text + "\n\nWaiting for you to finish..."))
        if result is None:
            print("Microsoft login failed:", microsoft.ERRORS.last())
            print("Check MICROSOFT_CLIENT_ID / MICROSOFT_TENANT_ID and that 'Allow public client flows' "
                  "is enabled under Authentication in the Azure app registration.")
            return 1

    me = microsoft.get_me()
    if not me:
        print("Logged in, but reading your profile failed:", microsoft.ERRORS.last())
        return 1
    print(f"Microsoft connected — logged in as {me['display_name']} ({me['email']})")
    print(f"Token saved to {token_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
