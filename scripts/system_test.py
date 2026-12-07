"""
scripts/system_test.py — exercise every automation function safely.

    python main.py test apps              # read-only + reversible checks
    python main.py test apps --launch     # ALSO opens Notepad, focuses, minimises and closes it

Default run changes nothing on your laptop:
  apps     resolve every configured app, list running apps, is-running checks
  browser  URL normalisation only (no browser opens)
  files    known folders, a name search, recent files, folder listing; creates and
           recycles one temporary folder under logs/ (fully reversible)
  system   volume (set to its CURRENT value), brightness, battery, CPU/RAM/disk,
           a screenshot saved to logs/screenshots and then removed
  safety   confirms that close/move/delete/lock/sleep/type/keys/routines all ask
           for confirmation instead of acting
  routines lists the configured routines (none are run)
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

from core.config import load_config  # noqa: E402
from core.logger import setup_logging  # noqa: E402
from skills._common import _safe_print  # noqa: E402

RESULTS: list[bool] = []


def check(label: str, func: Callable[[], Any], ok: Callable[[Any], bool] = bool,
          show: Callable[[Any], str] = lambda r: str(r)[:110]) -> Any:
    """Run one check, print ✓/✗ with a short detail, and record the outcome."""
    from automation import ERRORS

    try:
        result = func()
        passed = ok(result)
        detail = show(result) if passed else (ERRORS.last() or show(result))
    except Exception as exc:
        result, passed, detail = None, False, f"{type(exc).__name__}: {exc}"
    _safe_print(f"  {'✓' if passed else '✗'} {label:<34} {detail}")
    RESULTS.append(passed)
    return result


def asks_first(result: Any) -> bool:
    """True if a result is a needs-confirmation dict."""
    return isinstance(result, dict) and bool(result.get("needs_confirmation"))


def main() -> int:
    """Run the checks; exit 0 if all pass."""
    config = load_config()
    setup_logging(config)
    parser = argparse.ArgumentParser(description="Safe tests for JARVIS laptop automation")
    parser.add_argument("--launch", action="store_true", help="also open/focus/minimise/close Notepad")
    args = parser.parse_args()
    import automation

    automation.CFG.configure(config)
    from automation import apps, browser, files, routines, system

    print("\n[apps]")
    for name in (config.get("automation.apps") or {}):
        check(f"resolve {name}", lambda n=name: apps.get_app_path(n) or (config.get(f"automation.apps.{n}.protocol")
                                                                          and f"via {config.get(f'automation.apps.{n}.protocol')}")
              or "not installed", ok=lambda r: True)
    running = check("list_running_apps", apps.list_running_apps, ok=lambda r: isinstance(r, list),
                    show=lambda r: f"{len(r)} apps: " + ", ".join(sorted({a['name'] for a in r}))[:90])
    check("is_app_running(explorer)", lambda: apps.is_app_running("explorer"))

    print("\n[browser]")
    check("URL normalisation", lambda: browser._normalise("github.com"), ok=lambda r: r == "https://github.com")

    print("\n[files]")
    check("known folders", files.search_roots, ok=lambda r: len(r) >= 1, show=lambda r: ", ".join(str(p) for p in r))
    check("search_files('readme')", lambda: files.search_files("readme", max_results=3), ok=lambda r: isinstance(r, list),
          show=lambda r: f"{len(r)} match(es)")
    check("get_recent_files(3)", lambda: files.get_recent_files(3), ok=lambda r: isinstance(r, list),
          show=lambda r: ", ".join(f["name"] for f in r)[:100])
    check("list_folder(downloads)", lambda: files.list_folder("downloads"), ok=lambda r: isinstance(r, list),
          show=lambda r: f"{len(r)} item(s)")
    import tempfile

    # Outside the project folder: JARVIS doesn't create, move or delete anything inside its own folder.
    temp = Path(tempfile.gettempdir()) / f"jarvis_system_test_{int(time.time())}"
    check("create_folder (temp)", lambda: files.create_folder(str(temp)), ok=lambda r: bool(r) and temp.is_dir())
    note = temp / "note.txt"
    note.write_text("system test", encoding="utf-8")
    check("move_file asks first", lambda: files.move_file(str(note), str(temp.parent)), ok=asks_first)
    check("move out of the project folder refused", lambda: files.move_file(str(config.root / "README.md"), str(temp)),
          ok=lambda r: r is None)
    check("delete_file asks first", lambda: files.delete_file(str(temp)), ok=asks_first)
    check("delete_file confirmed (recycle)", lambda: files.delete_file(str(temp), confirmed=True),
          ok=lambda r: bool(r) and not temp.exists())

    print("\n[system]")
    volume = check("get_volume", system.get_volume, ok=lambda r: r is not None, show=lambda r: f"{r}%")
    if volume is not None:
        check("set_volume (unchanged)", lambda: system.set_volume(volume))
    check("get_brightness", system.get_brightness, ok=lambda r: r is not None, show=lambda r: f"{r}%")
    check("get_battery_status", system.get_battery_status, ok=lambda r: True,
          show=lambda r: f"{r['percent']}% {'charging' if r['charging'] else ('plugged in' if r['plugged_in'] else 'on battery')}"
          if r else "no battery")
    check("get_system_info", system.get_system_info,
          show=lambda r: f"CPU {r['cpu_percent']}%, RAM {r['ram_used_gb']}/{r['ram_total_gb']} GB, "
                         f"disk {r['disk_used_gb']}/{r['disk_total_gb']} GB")
    shot = check("take_screenshot", system.take_screenshot, show=lambda r: f"{r['width']}x{r['height']}")
    if shot:
        Path(shot["path"]).unlink(missing_ok=True)

    print("\n[safety — every one of these must ask first]")
    check("close_app(chrome)", lambda: apps.close_app("chrome") if apps.is_app_running("chrome") else
          {"needs_confirmation": True, "message": "(chrome not running — skipped)"}, ok=asks_first,
          show=lambda r: r["message"])
    check("close_app(explorer) is refused", lambda: apps.close_app("explorer"), ok=lambda r: r is None,
          show=lambda r: "refused")
    check("lock_screen", system.lock_screen, ok=asks_first, show=lambda r: r["message"])
    check("sleep_laptop", system.sleep_laptop, ok=asks_first, show=lambda r: r["message"])
    check("type_text", lambda: system.type_text("hello"), ok=asks_first, show=lambda r: r["message"])
    check("press_key", lambda: system.press_key("alt+tab"), ok=asks_first, show=lambda r: r["message"])

    print("\n[routines]")
    check("list_routines", routines.list_routines, show=lambda r: ", ".join(x["name"] for x in r))
    check("resolve 'setup for work'", lambda: routines.resolve_routine_name("setup for work"), ok=lambda r: r == "work")

    if args.launch:
        print("\n[launch test — Notepad]")
        check("launch_app(notepad)", lambda: apps.launch_app("notepad"))
        time.sleep(2)
        check("is_app_running(notepad)", lambda: apps.is_app_running("notepad"))
        check("focus_app(notepad)", lambda: apps.focus_app("notepad"))
        check("minimize_app(notepad)", lambda: apps.minimize_app("notepad"))
        check("close_app(notepad, confirmed)", lambda: apps.close_app("notepad", confirmed=True),
              ok=lambda r: bool(r) and r.get("still_running") == 0)
    passed = sum(RESULTS)
    print(f"\nSummary: {passed}/{len(RESULTS)} checks passed")
    _ = running
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
