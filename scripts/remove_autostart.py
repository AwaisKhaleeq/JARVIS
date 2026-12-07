"""
scripts/remove_autostart.py — stop JARVIS from starting at Windows log-on.

    python main.py autostart off

Deletes the Task Scheduler task created by scripts/install_autostart.py
(name: automation.autostart_task_name, default "JARVIS"). Safe to run when the
task doesn't exist. A JARVIS instance that is already running keeps running.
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
from scripts.install_autostart import _scheduler, task_status  # noqa: E402


def main() -> int:
    """Delete the log-on task if it exists."""
    config = load_config()
    parser = argparse.ArgumentParser(description="Remove the JARVIS log-on task")
    parser.add_argument("--name", default=str(config.get("automation.autostart_task_name", "JARVIS")))
    args = parser.parse_args()
    if sys.platform != "win32":
        print("Auto-start uses Windows Task Scheduler and only works on Windows.")
        return 1
    if task_status(args.name) is None:
        print(f"Task '{args.name}' is not registered — nothing to remove.")
        return 0
    try:
        _scheduler().GetFolder("\\").DeleteTask(args.name, 0)
    except Exception as exc:
        print(f"Could not remove the task: {exc}")
        return 1
    print(f"✓ Removed Task Scheduler task '{args.name}'. JARVIS will no longer start at log-on.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
