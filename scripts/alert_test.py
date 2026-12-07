"""
scripts/alert_test.py — send ONE test alert so you can confirm your phone gets it.

    python main.py test alerts               # warning: Discord DM + ntfy push
    python main.py test alerts --critical    # critical: also a real phone call (if Twilio is set up)

Uses the same channels as real alerts (config.yaml alerts.channels). Discord
DMs are sent with the bot token over the REST API, so JARVIS doesn't need to be
running. Unconfigured channels are listed as "not configured".
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

import requests  # noqa: E402

from core.alerts import Alert, AlertManager  # noqa: E402
from core.config import load_config  # noqa: E402
from skills._common import _safe_print  # noqa: E402


def main() -> int:
    """Send the test alert and report each channel."""
    config = load_config()
    parser = argparse.ArgumentParser(description="Send a test alert to your phone")
    parser.add_argument("--critical", action="store_true", help="critical severity (includes the phone call)")
    args = parser.parse_args()
    token = config.secret("discord.token_env")
    owner = str(config.get("jarvis.discord_owner_user_id") or "").strip()
    base = str(config.get("discord.api_base", "https://discord.com/api/v10")).rstrip("/")

    def discord_dm(text: str) -> bool:
        """DM the owner directly through the Discord REST API."""
        if not (token and owner.isdigit()):
            return False
        headers = {"Authorization": f"Bot {token}", "User-Agent": "DiscordBot (JARVIS alert test, 1.0)"}
        dm = requests.post(f"{base}/users/@me/channels", json={"recipient_id": owner}, headers=headers, timeout=15)
        if dm.status_code >= 300:
            return False
        sent = requests.post(f"{base}/channels/{dm.json()['id']}/messages", json={"content": text},
                             headers=headers, timeout=15)
        return sent.status_code < 300

    manager = AlertManager(config, discord_dm)
    severity = "critical" if args.critical else "warning"
    results = manager.send(Alert("alert_test", "Test alert",
                                 "This is a test of JARVIS alerts. No action is needed.", severity), force=True)
    _safe_print(f"[{config.get('jarvis.name')}] Test {severity} alert:")
    for channel in (config.get("alerts.channels") or {}).get(severity) or []:
        configured = {"discord": bool(token and owner.isdigit()), "ntfy": manager.ntfy_configured(),
                      "phone_call": manager.call_configured()}.get(channel, False)
        state = ("sent" if results.get(channel) else "FAILED") if configured else "not configured"
        _safe_print(f"  {'✓' if results.get(channel) else '✗'} {channel:<11} {state}")
    if manager.ntfy_configured():
        print(f"\n  ntfy: subscribe to topic '{config.secret('alerts.ntfy_topic_env')}' in the ntfy app "
              f"(server {config.get('alerts.ntfy_server')}).")
    return 0 if any(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
