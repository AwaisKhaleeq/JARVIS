"""
scripts/full_system_test.py — end-to-end health check of every JARVIS phase (Phase 6C).

    python main.py check

Prints one section per phase as soon as it finishes, then a summary:

    RESULT: 28 passed, 3 optional not configured, 0 failed

Rules:
  * read-only: nothing is sent, created, moved or deleted. (Using a Google/Spotify
    token can refresh it, which updates its cached token file exactly as normal use does.)
  * no heavy models are loaded (Whisper, Piper, OCR, moondream2) — only presence checks
  * finishes in under ~30 s: network checks run in parallel with short timeouts
  * Slack and Microsoft are optional: "not configured" is not a failure; the headset
    falling back to the default audio device is a warning, not a failure
  * critical checks — Groq, ChromaDB, Discord — print a fix instruction when they fail
Exit code: 0 if every non-optional check passed, 1 otherwise.
"""

from __future__ import annotations

import concurrent.futures as futures
import importlib.util
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

from loguru import logger  # noqa: E402

logger.remove()  # keep the report clean (and write no log files): failures show up as ✗ lines

# Import shared heavy modules once, here, before checks run in parallel threads:
# two threads importing numpy for the first time at the same moment crash with
# "partially initialized module".
import numpy  # noqa: E402,F401

from core.config import Config, load_config  # noqa: E402
from skills._common import _safe_print  # noqa: E402

TIMEOUT = 8.0  # seconds per network check
PASS, FAIL, OPTIONAL, WARN = "pass", "fail", "optional", "warn"
MARK = {PASS: "✓", FAIL: "✗", OPTIONAL: "✗", WARN: "✗"}


@dataclass
class Result:
    """Outcome of one check."""

    status: str
    text: str
    fix: str = ""
    critical: bool = False


def ok(text: str) -> Result:
    """A passed check."""
    return Result(PASS, text)


def fail(text: str, fix: str = "", critical: bool = False) -> Result:
    """A failed check (with an optional fix instruction)."""
    return Result(FAIL, text, fix, critical)


def optional(text: str) -> Result:
    """An optional service that isn't configured."""
    return Result(OPTIONAL, text)


def warn(text: str) -> Result:
    """Works, but not ideally (e.g. headset not found)."""
    return Result(WARN, text)


def run_parallel(checks: list[Callable[[], Result | list[Result]]]) -> list[Result]:
    """Run checks concurrently (each with TIMEOUT) and return results in the original order."""
    results: list[Result] = []
    with futures.ThreadPoolExecutor(max_workers=max(1, len(checks))) as pool:
        jobs = [pool.submit(check) for check in checks]
        for check, job in zip(checks, jobs):
            try:
                outcome = job.result(timeout=TIMEOUT + 4)
            except futures.TimeoutError:
                outcome = fail(f"{getattr(check, '__name__', 'check')} timed out after {TIMEOUT:.0f}s")
            except Exception as exc:
                outcome = fail(f"{getattr(check, '__name__', 'check')} crashed: {type(exc).__name__}: {exc}")
            results.extend(outcome if isinstance(outcome, list) else [outcome])
    return results


# =================================================================== Phase 1
def phase1(config: Config) -> list[Result]:
    """Config, .env, Groq, ChromaDB, Discord token, audio device."""
    out = [ok("Config loaded (config.yaml)") if config.get("jarvis.name") else
           fail("config.yaml missing or invalid", "Check config.yaml exists and is valid YAML", critical=True)]
    groq_key = config.secret("groq.api_key_env")
    cloud_on = bool(config.secret("cloud.railway_url_env") and config.secret("cloud.secret_env"))
    discord_key = config.secret("discord.token_env")
    missing = [name for name, value in ((str(config.get("groq.api_key_env")), groq_key),
                                        ("DISCORD_BOT_TOKEN", discord_key or cloud_on)) if not value]
    out.append(ok("Environment variables present (.env)") if not missing else
               fail(f"Missing in .env: {', '.join(missing)}", "Fill in .env (see README Phase 1, steps 3-4)"))

    def groq() -> Result:
        """GET /models with the API key (read-only)."""
        import requests

        if not groq_key:
            return fail(f"Brain API not tested (no {config.get('groq.api_key_env')})",
                        "Get a key (python main.py brain lists providers) and paste it into .env", critical=True)
        try:
            r = requests.get(f"{str(config.get('groq.base_url')).rstrip('/')}/models",
                             headers={"Authorization": f"Bearer {groq_key}"}, timeout=TIMEOUT)
            if r.status_code == 200:
                models = [str(m.get("id", "")) for m in r.json().get("data", [])]
                model = str(config.get("groq.model"))
                listed = any(m == model or m.endswith("/" + model) for m in models)  # Gemini lists "models/<id>"
                provider = "Groq" if "groq.com" in str(config.get("groq.base_url")) else f"Brain ({model})"
                return ok(f"{provider} API reachable" + ("" if listed else f" (but model {model} not listed)"))
            return fail(f"Groq API returned HTTP {r.status_code}",
                        "GROQ_API_KEY is invalid or revoked — create a new key at https://console.groq.com/keys",
                        critical=True)
        except Exception as exc:
            return fail(f"Groq API unreachable ({type(exc).__name__})", "Check your internet connection", critical=True)

    def chroma() -> Result:
        """Open the existing ChromaDB store and count memories (never creates one)."""
        memory_dir = config.path("paths.memory_dir")
        if importlib.util.find_spec("chromadb") is None:
            return fail("ChromaDB not installed", "pip install -r requirements.txt", critical=True)
        if not (memory_dir / "chroma.sqlite3").exists():
            return ok("ChromaDB available (no memories yet — the store is created on first run)")
        try:
            import chromadb

            client = chromadb.PersistentClient(path=str(memory_dir))
            total = 0
            for name in (config.get("memory.conversations_collection"), config.get("memory.knowledge_collection")):
                try:
                    total += client.get_collection(str(name)).count()
                except Exception:
                    pass
            return ok(f"ChromaDB initialised ({total} memories stored)")
        except Exception as exc:
            return fail(f"ChromaDB failed to open: {exc}",
                        "Stop JARVIS and retry; if it persists, rename the memory/ folder (JARVIS rebuilds it)",
                        critical=True)

    def discord_token() -> Result:
        """GET /users/@me with the bot token (read-only)."""
        import requests

        if not discord_key:
            if cloud_on:
                return ok("Discord bot runs in the cloud (checked in Phase 6A)")
            return fail("Discord bot token not set",
                        "Create a bot at https://discord.com/developers/applications and set DISCORD_BOT_TOKEN",
                        critical=True)
        try:
            r = requests.get("https://discord.com/api/v10/users/@me", headers={"Authorization": f"Bot {discord_key}"},
                             timeout=TIMEOUT)
            if r.status_code == 200:
                return ok(f"Discord bot token valid ({r.json().get('username')})")
            return fail(f"Discord token rejected (HTTP {r.status_code})",
                        "Reset the token in the Discord Developer Portal (Bot tab) and update DISCORD_BOT_TOKEN",
                        critical=True)
        except Exception as exc:
            return fail(f"Discord unreachable ({type(exc).__name__})", "Check your internet connection", critical=True)

    def voice() -> Result:
        """Find the headset among audio devices (no models loaded)."""
        if not config.get("voice.enabled", True):
            return optional("Voice disabled (voice.enabled: false)")
        try:
            from voice.audio import find_device, list_devices

            # Same selection the voice pipeline uses (skips unusable host APIs such as WDM-KS).
            index = find_device(config, "input")
            hint = str(config.get("jarvis.audio_device_hint") or "").lower()
            chosen = next((d["name"] for d in list_devices() if d["index"] == index), "") if index is not None else ""
            if chosen and hint in chosen.lower():
                return ok(f"Voice headset detected ({chosen[:45]})")
            if config.get("voice.multi_mic", True):
                from voice.audio import find_backup_input

                backup = find_backup_input(config, None)
                name = next((d["name"] for d in list_devices() if d["index"] == backup), "Windows default mic")
                return ok(f"Voice: laptop mic ({name[:40]}); the {config.get('jarvis.audio_device_hint')} joins when connected")
            return warn(f"Voice ({config.get('jarvis.audio_device_hint')} not detected — using default device)")
        except Exception as exc:
            return warn(f"Voice audio devices unavailable ({exc})")

    return out + run_parallel([groq, chroma, discord_token, voice])


# =================================================================== Phase 2
def phase2(config: Config) -> list[Result]:
    """Google token + one read-only call per service on the main account."""
    from skills.google import auth, calendar, contacts, drive, gmail, tasks

    auth.configure(config)
    account = auth.default_account()
    token = auth.token_path(account) if account else None
    if not token or not token.exists():
        return [fail(f"token_{account}.json missing", f"Run: python main.py login google {account}")]
    out = [ok(f"{token.name} present")]

    def google_call(label: str, func: Callable[[], Any], describe: Callable[[Any], str]) -> Callable[[], Result]:
        """Wrap one Google call: never opens a browser, reports auth.last_error()."""

        def check() -> Result:
            """Run the call in non-interactive mode."""
            with auth.non_interactive():
                value = func()
                error = auth.last_error()
            if error:
                return fail(f"{label} unreachable — {error[:90]}")
            return ok(f"{label} reachable{describe(value)}")

        check.__name__ = label
        return check

    return out + run_parallel([
        google_call("Gmail", lambda: gmail.get_unread_count(account=account), lambda v: f" ({v} unread)"),
        google_call("Calendar", lambda: calendar.get_todays_events(account=account), lambda v: f" ({len(v)} events today)"),
        google_call("Drive", lambda: drive.list_recent_files(1, account=account), lambda v: ""),
        google_call("Contacts", lambda: contacts.list_contacts(1, account=account), lambda v: ""),
        google_call("Tasks", lambda: tasks.list_tasklists(account=account), lambda v: ""),
    ])


# =================================================================== Phase 3
def phase3(config: Config) -> list[Result]:
    """iCloud credentials + IMAP / CalDAV / CardDAV logins (read-only)."""
    from skills.icloud import auth, calendar, mail

    auth.configure(config)
    if not auth.is_configured():
        return [fail("iCloud credentials missing", "Add ICLOUD_APPLE_ID and ICLOUD_APP_PASSWORD to .env (README Phase 3)")]

    def imap() -> Result:
        """Unread count over IMAP (skipped when the Apple ID has no iCloud mailbox)."""
        if not auth.mail_enabled():
            return optional("iCloud Mail not set up (Apple ID isn't an @icloud.com address — optional)")
        count = mail.get_unread_count()
        return fail(f"Mail unreachable — {auth.last_error()}") if auth.last_error() else ok(f"Mail reachable ({count} unread)")

    def caldav() -> Result:
        """CalDAV login check (full calendar discovery takes ~10 s on iCloud, so only log in here)."""
        client = auth.get_caldav_client(verify=True)
        return ok("Calendar reachable") if client is not None else fail(f"Calendar unreachable — {auth.last_error()}")

    def carddav() -> Result:
        """CardDAV login check."""
        session = auth.get_carddav_session(verify=True)
        if session is None:
            return fail(f"Contacts unreachable — {auth.last_error()}")
        session.close()
        return ok("Contacts reachable")

    checks = [imap, caldav, carddav] if auth.mail_enabled() else [caldav, carddav]  # mail switched off: no row
    return [ok("Credentials present")] + run_parallel(checks)


# =================================================================== Phase 4
def phase4(config: Config) -> list[Result]:
    """Spotify, GitHub (expected), Slack and Microsoft (optional)."""
    from skills.github import github
    from skills.microsoft import microsoft
    from skills.slack import slack
    from skills.spotify import spotify

    for module in (spotify, github, slack, microsoft):
        module.CFG.configure(config)

    def spotify_check() -> Result:
        """Current playback (read-only)."""
        if not spotify.is_configured():
            return fail("Spotify not configured", "Add SPOTIFY_* to .env and run python main.py login spotify")
        current = spotify.get_current_track()
        if current is None:
            return fail(f"Spotify — {spotify.ERRORS.last()}", "Run: python main.py login spotify")
        state = f"playing: {current['name']} — {current['artists']}" if current.get("is_playing") else "idle"
        return ok(f"Spotify connected ({state})")

    def github_check() -> Result:
        """Authenticated user (read-only)."""
        if not github.is_configured():
            return fail("GitHub not configured", "Add GITHUB_TOKEN to .env (README Phase 4.2)")
        user = github.get_user()
        return ok(f"GitHub connected (logged in as {user['login']})") if user else fail(f"GitHub — {github.ERRORS.last()}")

    def slack_check() -> Result:
        """auth.test (read-only)."""
        if not slack.is_configured():
            return optional("Slack not configured (optional)")
        who = slack.whoami()
        return ok(f"Slack connected ({who['team']})") if who else fail(f"Slack — {slack.ERRORS.last()}")

    def microsoft_check() -> Result:
        """/me (read-only)."""
        if not microsoft.is_configured():
            return optional("Microsoft not configured (optional)")
        me = microsoft.get_me()
        return ok(f"Microsoft connected ({me['email']})") if me else fail(f"Microsoft — {microsoft.ERRORS.last()}")

    return run_parallel([spotify_check, github_check, slack_check, microsoft_check])


# =================================================================== Phase 5
def phase5(config: Config) -> list[Result]:
    """Capture works; OCR and describer installed (no models loaded); inject flag."""
    if not config.get("vision.enabled", False):
        return [optional("Screen vision disabled (vision.enabled: false)")]
    from vision import CFG

    CFG.configure(config)
    out = []
    try:
        from vision import capture

        height, width = capture.capture_screen().shape[:2]
        out.append(ok(f"Screen capture working ({width}x{height})"))
    except Exception as exc:
        out.append(fail(f"Screen capture failed ({exc})", "pip install mss opencv-python-headless"))
    out.append(ok("EasyOCR installed") if importlib.util.find_spec("easyocr") else
               fail("EasyOCR not installed", "pip install easyocr"))
    has_md = importlib.util.find_spec("torch") and importlib.util.find_spec("transformers")
    out.append(ok("Moondream2 installed (torch + transformers)") if has_md else
               fail("Moondream2 dependencies missing", "Install torch (CPU) + transformers — README Phase 5.2"))
    out.append(ok("Vision inject enabled") if config.get("vision.inject_into_prompt") else
               optional("Vision inject disabled (optional)"))
    return out


# ================================================================== Phase 6A
def phase6a(config: Config) -> list[Result]:
    """Upstash Redis, cloud URL, cloud endpoints, queue length (all read-only)."""
    from cloud import queue
    from scripts.heartbeat_sender import CloudLink

    queue.CFG.configure(config)
    if not config.get("cloud.enabled", False):
        return [optional("Cloud layer disabled (cloud.enabled: false)")]
    link = CloudLink(config)

    def redis() -> Result:
        """PING Upstash."""
        if not queue.is_configured():
            return fail("Upstash Redis not configured", "Set UPSTASH_REDIS_URL and UPSTASH_REDIS_TOKEN (README Phase 6A)")
        return ok("Upstash Redis reachable") if queue.ping() else fail("Upstash Redis unreachable",
                                                                       "Check the REST URL/token in .env")

    def cloud_url() -> list[Result]:
        """CLOUD_URL set, /health and /laptop-status respond."""
        if not link.url:
            return [fail("Cloud URL not configured", "Deploy to Railway and set CLOUD_URL in .env (README Phase 6A)")]
        results = [ok(f"Cloud URL configured ({link.url})")]
        health = link.health()
        if health is None:
            return results + [fail(f"Cloud not responding — {link.last_error}", "Check the Railway deployment logs")]
        status = link.laptop_status()
        discord_state = "Discord connected" if health.get("discord_connected") else "Discord NOT connected"
        results.append(ok(f"Heartbeat endpoint reachable ({discord_state})") if status is not None else
                       fail("Heartbeat endpoint rejected our secret", "CLOUD_SECRET must match on laptop and Railway"))
        return results

    def queue_len() -> Result:
        """Pending task count."""
        if not queue.is_configured():
            return optional("Task queue not checked (Redis not configured)")
        n = queue.get_queue_length()
        return ok("Task queue empty" if n == 0 else f"Task queue: {n} task{'s' if n != 1 else ''} pending")

    return run_parallel([redis, cloud_url, queue_len])


# ================================================================== Phase 6B
def phase6b(config: Config) -> list[Result]:
    """App paths, routines, auto-start task, battery, system info."""
    if not config.get("automation.enabled", False):
        return [optional("Automation disabled (automation.enabled: false)")]
    import automation

    automation.CFG.configure(config)
    from automation import apps, system

    out = []
    for name, label in (("chrome", "Chrome"), ("code", "VS Code"), ("discord", "Discord"), ("spotify", "Spotify")):
        path = apps.get_app_path(name)
        protocol = config.get(f"automation.apps.{name}.protocol")
        if path:
            out.append(ok(f"{label} found at {path}"))
        elif name == "spotify" and apps._store_app_id(str(config.get("automation.apps.spotify.store_name") or "")):
            out.append(ok(f"{label} found (Microsoft Store app)"))
        elif protocol:
            out.append(warn(f"{label} not installed (launch falls back to {protocol} — install the desktop app)"))
        else:
            out.append(warn(f"{label} not installed"))
    routines = list((config.get("automation.routines") or {}).keys())
    out.append(ok(f"Routines configured: {', '.join(routines)}") if routines else fail("No routines configured"))
    try:
        from scripts.install_autostart import task_status

        status = task_status(str(config.get("automation.autostart_task_name", "JARVIS")))
        out.append(ok("Auto-start registered in Task Scheduler") if status else
                   optional("Auto-start not registered (optional: python main.py autostart on)"))
    except Exception as exc:
        out.append(warn(f"Auto-start status unknown ({exc})"))
    battery = system.get_battery_status()
    if battery:
        state = "charging" if battery["charging"] else ("plugged in" if battery["plugged_in"] else "on battery")
        out.append(ok(f"Battery: {battery['percent']}% ({state})"))
    else:
        out.append(optional("Battery: none (desktop?)"))
    info = system.get_system_info()
    out.append(ok(f"System: CPU {info['cpu_percent']}%, RAM {info['ram_used_gb']:.0f}/{info['ram_total_gb']:.0f}GB")
               if info else fail("System info unavailable"))
    return out


# ===================================================================== main
PHASES = [
    ("[Phase 1] Core System", phase1),
    ("[Phase 2] Google Integration", phase2),
    ("[Phase 3] iCloud Integration", phase3),
    ("[Phase 4] Productivity Tools", phase4),
    ("[Phase 5] Screen Vision", phase5),
    ("[Phase 6A] Cloud Layer", phase6a),
    ("[Phase 6B] Laptop Automation", phase6b),
]


def main() -> int:
    """Run every phase, print as we go, then the summary and any fix instructions."""
    started = time.monotonic()
    config = load_config()
    name = str(config.get("jarvis.name") or "JARVIS")
    width = 50
    _safe_print("╔" + "═" * width + "╗")
    _safe_print("║" + f"{name} FULL SYSTEM TEST".center(width) + "║")
    _safe_print("╚" + "═" * width + "╝")
    every: list[Result] = []
    for title, phase in PHASES:
        print(f"\n{title}", flush=True)
        try:
            results = phase(config)
        except Exception as exc:
            results = [fail(f"phase crashed: {type(exc).__name__}: {exc}")]
        for r in results:
            _safe_print(f"  {MARK[r.status]} {r.text}")
        every.extend(results)

    passed = sum(r.status == PASS for r in every)
    skipped = sum(r.status in (OPTIONAL, WARN) for r in every)
    failed = [r for r in every if r.status == FAIL]
    critical = [r for r in failed if r.critical]
    elapsed = time.monotonic() - started
    _safe_print("\n" + "═" * (width + 2))
    _safe_print(f"RESULT: {passed} passed, {skipped} optional not configured, {len(failed)} failed  ({elapsed:.1f}s)")
    if not failed:
        _safe_print(f"{name} is ready, {str(config.get('jarvis.user_name') or 'sir').lower()}.")
    elif critical:
        _safe_print(f"{name} can't run properly until the critical issue{'s are' if len(critical) > 1 else ' is'} fixed.")
    else:
        _safe_print(f"{name} will run, but some features are unavailable.")
    _safe_print("═" * (width + 2))
    fixes = [r for r in failed if r.fix]
    if fixes:
        print("\nHow to fix:")
        for r in sorted(fixes, key=lambda r: not r.critical):
            _safe_print(f"  {'[CRITICAL] ' if r.critical else ''}{r.text}\n      -> {r.fix}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
