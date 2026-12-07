"""
core/cli.py — one command for everything: `python main.py <command>`.

    python main.py                  start JARVIS (no command)
    python main.py setup            guided setup: checks every part and walks you through what's missing
    python main.py check            full system test (read-only)
    python main.py login google     log in Google accounts (all, or: login google work)
    python main.py login spotify    log in Spotify
    python main.py login microsoft  log in Outlook / Microsoft 365
    python main.py discord          (re)run the Discord bot setup
    python main.py brain [name]     show / switch the AI brain (gemini, groq, openrouter); "brain test" tests it
    python main.py autostart on|off|status
    python main.py test <part>      alerts | apps | vision | google | icloud | music | github | cloud | voice
    python main.py queue peek|run|clear
    python main.py city <name>      set the city used for weather and the morning routine
    python main.py help

Each command runs the matching tool in scripts/ (they still work on their own);
this module only routes, so behaviour is identical either way.
"""

from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
GOOGLE_PROJECT_HINT = "the project in credentials.json"


def _script(name: str, *args: str) -> int:
    """Run scripts/<name>.py's main() with the given arguments; return its exit code."""
    module = importlib.import_module(f"scripts.{name}")
    old_argv = sys.argv
    sys.argv = [str(ROOT / "scripts" / f"{name}.py"), *args]
    try:
        code = module.main()
        return int(code or 0)
    except SystemExit as exc:  # argparse --help / errors
        return int(exc.code or 0) if isinstance(exc.code, int) else 1
    finally:
        sys.argv = old_argv


# ------------------------------------------------------------------ helpers
def _ask(question: str, default: bool = True) -> bool:
    """Yes/no prompt (Enter = default). Non-interactive input counts as 'no'."""
    suffix = " [Y/n] " if default else " [y/N] "
    try:
        answer = input(question + suffix).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return default if not answer else answer in ("y", "yes")


def _pause(text: str) -> bool:
    """Wait for Enter (False if the user typed 'skip' or input isn't available)."""
    try:
        return input(text + " (Enter = done, s = skip) ").strip().lower() not in ("s", "skip")
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def _set_config_value(dotted: str, value: str) -> bool:
    """Replace `key: value` for a nested config.yaml key in place (comments preserved)."""
    from core.config import config_file_path

    path = config_file_path(ROOT)
    text = path.read_text(encoding="utf-8")
    section, key = dotted.split(".", 1)
    start = re.search(rf"(?m)^{re.escape(section)}:\s*$", text)
    if not start:
        return False
    end = re.search(r"(?m)^\S", text[start.end():])
    stop = start.end() + (end.start() if end else len(text) - start.end())
    block = text[start.end():stop]
    block, n = re.subn(rf"(?m)^(\s+{re.escape(key)}:\s*)[^#\n]*?(\s*(#.*)?)$", rf"\g<1>{value}\g<2>", block, count=1)
    if n:
        path.write_text(text[:start.end()] + block + text[stop:], encoding="utf-8")
    return bool(n)


def _google_steps(config) -> None:
    """Explain the one-time Google Cloud steps with direct links for this project."""
    try:
        import json

        project = next(iter(json.loads((ROOT / "credentials.json").read_text(encoding="utf-8")).values()))["project_id"]
    except Exception:
        project = ""
    q = f"&project={project}" if project else ""
    apis = ["gmail.googleapis.com", "calendar-json.googleapis.com", "drive.googleapis.com",
            "people.googleapis.com", "tasks.googleapis.com", "photoslibrary.googleapis.com"]
    links = "\n".join(f"     https://console.cloud.google.com/apis/library/{api}?{q.lstrip('&')}" for api in apis)
    emails = [str(a.get("email")) for a in (config.get("google.accounts") or {}).values() if a.get("email")]
    print(f"""
  Google needs 2 one-time clicks in YOUR Google Cloud project ({project or GOOGLE_PROJECT_HINT}).
  This is Google's rule for any app that reads Gmail — JARVIS can't do it for you.
  Be signed in to the browser with the Google account that CREATED this project
  ("permission denied" = wrong account; switch it with the avatar at the top right).

  1) Turn on the 6 Google APIs — open each link and click ENABLE (Photos is optional):
{links}

  2) Allow your accounts to log in — open this link, find "Test users", click "+ Add users" and add:
     https://console.cloud.google.com/auth/audience?{q.lstrip('&')}
       {chr(10).join('       ' + e for e in emails).strip()}
     (While the app is in "Testing", only these emails may log in. Tip: click "Publish app" there
      to stop Google asking you to log in again every 7 days.)
""")


# ------------------------------------------------------------------ setup
def setup() -> int:
    """Guided setup: check each part, explain what's missing, and run the logins."""
    import core  # noqa: F401
    from core.config import load_config

    config = load_config()
    name = config.get("jarvis.name")
    print(f"\n=== {name} setup ===  (Ctrl+C any time; run `python main.py setup` again to continue)\n")

    # 1. Brain
    key_name = config.get("groq.api_key_env")
    print(f"[1/7] AI brain ({config.get('groq.model')})")
    if config.secret("groq.api_key_env"):
        _script("switch_brain", "--test")
    else:
        print(f"  Missing {key_name} in .env. Get a free key: "
              f"{(config.get('llm_presets') or {}).get('gemini', {}).get('signup', '')}")
        if _pause(f"  Paste it into .env after {key_name}= and save, then press Enter."):
            _script("switch_brain", "--test")

    # 2. Discord
    print("\n[2/7] Discord")
    config = load_config()
    channel = str(config.get("jarvis.discord_channel_id") or "")
    if config.secret("discord.token_env") and channel.isdigit():
        print("  ✓ Discord bot set up (channel and owner saved).")
    elif _ask("  Discord isn't fully set up. Run the Discord setup now?"):
        _script("discord_setup")

    # 3. Google
    print("\n[3/7] Google (Gmail, Calendar, Drive, Contacts, Tasks)")
    from skills.google import auth as gauth

    gauth.configure(config)
    accounts = gauth.get_all_accounts()
    logged = {a: gauth.is_logged_in(a) for a in accounts}
    for account, ok in logged.items():
        print(f"  {'✓' if ok else '✗'} {account:<5} {gauth.account_email(account)}")
    missing = [a for a, ok in logged.items() if not ok]
    if missing and _ask(f"  Set up Google for {', '.join(missing)} now?"):
        _google_steps(config)
        if _pause("  Do steps 1 and 2 in your browser, then press Enter to log in"):
            for account in missing:
                if _ask(f"  Log in '{account}' ({gauth.account_email(account)})? A browser will open."):
                    _script("google_login", account)

    # 4. Spotify
    print("\n[4/7] Spotify")
    from skills.spotify import spotify

    spotify.CFG.configure(config)
    if not spotify.is_configured():
        print("  ✗ Add SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET to .env (developer.spotify.com/dashboard,"
              " redirect URI http://127.0.0.1:8888/callback). Then run: python main.py login spotify")
    elif spotify.get_profile():
        print("  ✓ Spotify logged in.")
    elif _ask("  Spotify keys are set but not logged in. Log in now? (a browser opens)"):
        _script("spotify_login")

    # 5. Weather city
    print("\n[5/7] Weather city (for 'what's the weather' and the morning routine)")
    if config.get("weather.city"):
        print(f"  ✓ {config.get('weather.city')}")
    else:
        try:
            city = input("  Your city (Enter to skip): ").strip()
        except (EOFError, KeyboardInterrupt):
            city = ""
        if city and _set_config_value("weather.city", city):
            print(f"  ✓ Saved {city}")

    # 6. Phone alerts
    print("\n[6/7] Phone alerts")
    topic = config.secret("alerts.ntfy_topic_env")
    print(f"  Install the 'ntfy' app on your phone and subscribe to: {topic or '(NTFY_TOPIC is empty in .env)'}")
    if topic and _ask("  Send a test alert to your phone now?", default=False):
        _script("alert_test")

    # 7. Auto-start
    print("\n[7/7] Start JARVIS automatically when you log in to Windows")
    from scripts.install_autostart import task_status

    if task_status(str(config.get("automation.autostart_task_name", "JARVIS"))):
        print("  ✓ Already on.")
    elif _ask("  Turn auto-start on?", default=False):
        _script("install_autostart")

    print("\nOptional extras (README): Slack, Outlook, real phone calls (Twilio), always-on cloud (Railway).")
    print("\nFinal check:\n")
    return _script("full_system_test")


# ------------------------------------------------------------------ routing
def _usage() -> int:
    """Print the command list."""
    print(__doc__.split("\n\n", 1)[1].split("Each command")[0].rstrip())
    return 0


def run_cli(argv: list[str]) -> int:
    """Dispatch `python main.py <command> ...`. Returns a process exit code."""
    cmd, args = (argv[0].lower(), argv[1:]) if argv else ("help", [])
    sub = args[0].lower() if args else ""
    routes: dict[str, Callable[[], int]] = {
        "setup": setup,
        "check": lambda: _script("full_system_test"),
        "discord": lambda: _script("discord_setup", *args),
        "brain": lambda: _script("switch_brain", "--test") if sub == "test" else _script("switch_brain", *args),
        "devices": lambda: _script("list_audio_devices"),
        "models": lambda: _script("download_models"),
        "city": lambda: (print(f"Weather city set to {' '.join(args)}") or 0)
        if args and _set_config_value("weather.city", " ".join(args)) else (print("Usage: python main.py city Lahore") or 1),
    }
    if cmd in ("help", "-h", "--help"):
        return _usage()
    if cmd in routes:
        return routes[cmd]()
    if cmd == "login":
        target = {"google": ("google_login", args[1:] or ["all"]), "spotify": ("spotify_login", args[1:]),
                  "microsoft": ("microsoft_login", args[1:]), "outlook": ("microsoft_login", args[1:]),
                  "discord": ("discord_setup", args[1:])}.get(sub)
        if target:
            return _script(target[0], *target[1])
        print("Usage: python main.py login google|spotify|microsoft|discord")
        return 1
    if cmd == "autostart":
        action = {"on": ("install_autostart", []), "off": ("remove_autostart", []),
                  "status": ("install_autostart", ["--status"])}.get(sub or "status")
        return _script(*action[:1], *action[1]) if action else (print("Usage: python main.py autostart on|off|status") or 1)
    if cmd == "test":
        tests = {"alerts": [("alert_test", args[1:])], "apps": [("system_test", args[1:])],
                 "vision": [("vision_test", args[1:] or ["all"])], "google": [("google_test", args[1:] or ["all"])],
                 "icloud": [("icloud_test", args[1:] or ["all"])], "music": [("phase4_test", ["spotify"])],
                 "github": [("phase4_test", ["github"])],
                 "slack": [("phase4_test", ["slack"])], "microsoft": [("phase4_test", ["microsoft"])], "cloud": [("deploy_check", [])],
                 "voice": [("list_audio_devices", []), ("download_models", [])]}.get(sub)
        if not tests:
            print("Usage: python main.py test alerts|apps|vision|google|icloud|music|github|slack|microsoft|cloud|voice")
            return 1
        return max(_script(name, *a) for name, a in tests)
    if cmd == "queue":
        flag = {"peek": "--peek", "run": "--run", "clear": "--clear"}.get(sub or "peek")
        return _script("queue_drain", flag) if flag else (print("Usage: python main.py queue peek|run|clear") or 1)
    print(f"Unknown command '{cmd}'.\n")
    _usage()
    return 1
