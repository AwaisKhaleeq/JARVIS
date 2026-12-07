"""
scripts/deploy_check.py — verify the cloud deployment (Railway) is live and wired up.

    python main.py test cloud

Checks, in order (all read-only — nothing is queued, sent or removed):
  1. CLOUD_URL and CLOUD_SECRET are set in .env
  2. GET  {CLOUD_URL}/health          responds (and reports Discord + queue state)
  3. GET  {CLOUD_URL}/laptop-status   accepts our CLOUD_SECRET (same secret on both sides)
  4. GET  {CLOUD_URL}/queue           pending laptop tasks
  5. POST {CLOUD_URL}/heartbeat       one heartbeat, so the cloud sees this laptop online
Exit code 0 if 1–4 pass.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

from core.config import load_config  # noqa: E402
from core.logger import setup_logging  # noqa: E402
from scripts.heartbeat_sender import CloudLink, laptop_status  # noqa: E402
from skills._common import _safe_print  # noqa: E402


def _row(ok: bool, label: str, detail: str = "") -> bool:
    """Print one check line and return `ok`."""
    _safe_print(f"  {'✓' if ok else '✗'} {label}{(' — ' + detail) if detail else ''}")
    return ok


def main() -> int:
    """Run the deployment checks."""
    config = load_config()
    setup_logging(config)
    link = CloudLink(config)
    _safe_print(f"[{config.get('jarvis.name')}] Cloud deployment check")
    if not _row(bool(link.url), "CLOUD_URL set", link.url or "add CLOUD_URL to .env"):
        return 1
    if not _row(bool(link.secret), "CLOUD_SECRET set", "" if link.secret else "add CLOUD_SECRET to .env"):
        return 1
    health = link.health()
    ok_health = _row(health is not None and health.get("status") == "ok", "Cloud /health",
                     (f"Discord {'connected' if health.get('discord_connected') else 'NOT connected'}, "
                      f"queue {'configured' if health.get('queue_configured') else 'NOT configured'}")
                     if health else (link.last_error or "no response"))
    status = link.laptop_status()
    ok_secret = _row(status is not None, "Shared secret accepted (/laptop-status)",
                     (f"laptop {'online' if status.get('online') else 'offline'}, last seen "
                      f"{status.get('seconds_ago')}s ago" if status.get("last_seen") else "laptop never seen")
                     if status else (link.last_error or "rejected"))
    pending = link._request("GET", "/queue")
    ok_queue = _row(pending is not None, "Task queue", f"{pending.get('length', 0)} pending" if pending else
                    (link.last_error or "unreachable"))
    beat = link.heartbeat(laptop_status())
    _row(beat is not None, "Heartbeat accepted", "" if beat is not None else (link.last_error or ""))
    all_ok = ok_health and ok_secret and ok_queue
    print("\nDeployment looks good." if all_ok else "\nSome checks failed — see README Phase 6A.")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
