"""
scripts/install_autostart.py — start JARVIS automatically when you log in to Windows.

    python main.py autostart on            # register (or update) the task
    python main.py autostart status   # is it registered?

Registers a Windows Task Scheduler task (name: automation.autostart_task_name,
default "JARVIS") through the Task Scheduler COM API (pywin32):
  * trigger:  at log-on of the CURRENT user, after automation.autostart_delay_seconds
              (so the Bluetooth headset and Wi-Fi are up)
  * action:   setup/jarvis_startup.bat (activates the venv, runs main.py minimised)
  * runs:     only while you're logged on, with normal (not admin) rights,
              also on battery, no time limit, never two copies at once
No admin rights are needed. Undo with scripts/remove_autostart.py.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

from core.config import load_config  # noqa: E402

# Task Scheduler COM constants (taskschd.h)
TASK_TRIGGER_LOGON = 9
TASK_ACTION_EXEC = 0
TASK_CREATE_OR_UPDATE = 6
TASK_LOGON_INTERACTIVE_TOKEN = 3
TASK_RUNLEVEL_LUA = 0
TASK_INSTANCES_IGNORE_NEW = 2


def _scheduler():
    """Connected Schedule.Service COM object."""
    import win32com.client

    service = win32com.client.Dispatch("Schedule.Service")
    service.Connect()
    return service


def task_status(name: str) -> dict | None:
    """{"name", "enabled", "state", "path"} of a registered task, or None if it doesn't exist."""
    try:
        task = _scheduler().GetFolder("\\").GetTask(name)
    except Exception:
        return None
    states = {0: "unknown", 1: "disabled", 2: "queued", 3: "ready", 4: "running"}
    action = next(iter(task.Definition.Actions), None)
    return {"name": task.Name, "enabled": bool(task.Enabled), "state": states.get(task.State, str(task.State)),
            "path": getattr(action, "Path", None)}


def install(name: str, script: Path, delay_seconds: int) -> None:
    """Create or update the log-on task for the current user."""
    service = _scheduler()
    user = f"{os.environ.get('USERDOMAIN', '')}\\{getpass.getuser()}".lstrip("\\")
    definition = service.NewTask(0)
    definition.RegistrationInfo.Description = "Starts the JARVIS personal assistant at log-on."
    definition.RegistrationInfo.Author = user

    trigger = definition.Triggers.Create(TASK_TRIGGER_LOGON)
    trigger.UserId = user
    trigger.Delay = f"PT{max(0, int(delay_seconds))}S"

    action = definition.Actions.Create(TASK_ACTION_EXEC)
    action.Path = str(script)
    action.WorkingDirectory = str(script.parent.parent)

    settings = definition.Settings
    settings.Enabled = True
    settings.StartWhenAvailable = True
    settings.DisallowStartIfOnBatteries = False
    settings.StopIfGoingOnBatteries = False
    settings.ExecutionTimeLimit = "PT0S"  # no time limit
    settings.MultipleInstances = TASK_INSTANCES_IGNORE_NEW

    definition.Principal.LogonType = TASK_LOGON_INTERACTIVE_TOKEN
    definition.Principal.RunLevel = TASK_RUNLEVEL_LUA
    service.GetFolder("\\").RegisterTaskDefinition(name, definition, TASK_CREATE_OR_UPDATE, None, None,
                                                   TASK_LOGON_INTERACTIVE_TOKEN)


def main() -> int:
    """Register the task (or show its status)."""
    config = load_config()
    parser = argparse.ArgumentParser(description="Start JARVIS at Windows log-on")
    parser.add_argument("--name", default=str(config.get("automation.autostart_task_name", "JARVIS")),
                        help="Task Scheduler task name")
    parser.add_argument("--status", action="store_true", help="only show whether the task exists")
    args = parser.parse_args()

    if sys.platform != "win32":
        print("Auto-start uses Windows Task Scheduler and only works on Windows.")
        return 1
    if args.status:
        status = task_status(args.name)
        print(f"Task '{args.name}': {status if status else 'not registered'}")
        return 0 if status else 1

    script = config.path("automation.autostart_script")
    if not script.exists():
        print(f"Startup script not found: {script}")
        return 1
    try:
        install(args.name, script, int(config.get("automation.autostart_delay_seconds", 30)))
    except Exception as exc:
        print(f"Could not register the task: {exc}")
        return 1
    status = task_status(args.name)
    print(f"✓ Registered Task Scheduler task '{args.name}' — JARVIS will start "
          f"{config.get('automation.autostart_delay_seconds', 30)}s after you log in.")
    print(f"  Runs: {status['path'] if status else script}")
    print("  Remove with: python main.py autostart off")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
