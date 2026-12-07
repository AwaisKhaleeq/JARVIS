"""
main.py — JARVIS entry point.

Run with:  python main.py            (start JARVIS)
           python main.py setup      (guided setup — the only other command you need)
           python main.py help       (every command: check, login, brain, autostart, test ...)
Then open: http://localhost:8080

One process runs everything:

  FastAPI (uvicorn)            web UI, WebSocket, REST API     [main asyncio loop]
   ├── Discord bot             two-way chat + notifications    [asyncio task]
   └── Voice pipeline          wake word / PTT -> STT -> TTS   [background thread]

Startup order (inside `lifespan`):
  config -> logging -> memory (ChromaDB) -> skills -> context builder -> brain
  -> Discord task (or, with the Phase 6A cloud configured, a CloudNotifier — the
  cloud's bot is authoritative) -> voice thread -> vision capture thread (Phase 5)
  -> automation runtime (Phase 6B) -> cloud heartbeat/task-poll thread + background
  drain of tasks queued while the laptop was off (Phase 6A). Each subsystem is started inside its own
  try/except: if voice models or Discord fail, JARVIS logs the error and keeps
  running with whatever works (text chat always stays available).

Shared components are stored on `app.state` so routes can reach them.
"""

from __future__ import annotations

import core  # noqa: F401  — first: re-runs with the project .venv if needed (core/_venv.py)

import sys

if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1].lower() not in ("run", "start"):
    # `python main.py <command>` — setup, logins, tests, ... (core/cli.py). Skips the server imports.
    from core.cli import run_cli

    sys.exit(run_cli(sys.argv[1:]))

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator

import uvicorn
from fastapi import FastAPI
from loguru import logger

from core.brain import Brain
from core.config import Config, load_config
from core.context import ContextBuilder
from core.events import EventBus
from core.logger import log_action, setup_logging
from core.memory import Memory
from interfaces.web_ui.hud import router as hud_router
from interfaces.web_ui.routes import router as web_router
from skills import SkillRegistry

CONFIG: Config = load_config()
setup_logging(CONFIG)


def _start_voice(app: FastAPI, loop: asyncio.AbstractEventLoop) -> None:
    """Start the voice pipeline thread if enabled; leave app.state.voice=None on failure."""
    app.state.voice = None
    if not CONFIG.get("voice.enabled", True):
        logger.info("Voice disabled in config.yaml (voice.enabled: false)")
        return
    try:
        from voice.pipeline import VoicePipeline

        pipeline = VoicePipeline(CONFIG, app.state.brain, app.state.events)
        pipeline.start(loop)
        app.state.voice = pipeline
        logger.info("Voice pipeline starting in background (loading models)...")
    except Exception as exc:
        logger.exception("Voice pipeline could not start — continuing text-only: {}", exc)


def _cloud_link():
    """Phase 6A: the laptop's CloudLink if the cloud layer is configured (CLOUD_URL + CLOUD_SECRET), else None."""
    if not CONFIG.get("cloud.enabled", False):
        return None
    try:
        from scripts.heartbeat_sender import CloudLink

        link = CloudLink(CONFIG)
        return link if link.configured() else None
    except Exception as exc:
        logger.warning("Cloud link unavailable: {}", exc)
        return None


def _start_discord(app: FastAPI) -> None:
    """
    Start the Discord bot task; leave app.state.discord=None on failure.

    Phase 6A: when the cloud layer is configured, the CLOUD bot answers chat — the
    laptop uses a CloudNotifier (notify/ask via HTTP to the cloud) in its place, plus
    a voice-only Discord session (cloud.laptop_voice_bot) so voice calls and screen
    share still work while the laptop is on.
    """
    app.state.discord = None
    app.state.discord_voice = None
    link = _cloud_link()
    app.state.cloud_link = link
    if link is not None:
        from scripts.heartbeat_sender import CloudNotifier

        notifier = CloudNotifier(link)
        notifier.start()
        app.state.discord = notifier
        if CONFIG.get("cloud.laptop_voice_bot", True):
            try:
                from interfaces.discord.bot import DiscordService

                voice = DiscordService(CONFIG, app.state.brain, app.state.events, voice_only=True)
                voice.start()
                app.state.discord_voice = voice
            except Exception as exc:
                logger.exception("Voice-only Discord session could not start: {}", exc)
        return
    try:
        from interfaces.discord.bot import DiscordService

        service = DiscordService(CONFIG, app.state.brain, app.state.events)
        service.start()
        app.state.discord = service
    except Exception as exc:
        logger.exception("Discord bot could not start — continuing without it: {}", exc)


def _print_skill_status(skills: SkillRegistry) -> None:
    """
    Print the startup status table for skills that report one (Phase 4+), e.g.

        [JARVIS] Phase 4 skills:
          Spotify      ✓ connected (Awais)
          Slack        ✗ not configured (optional)
    """
    try:
        from skills._common import print_status_table

        rows = [skill.status_row() for skill in skills.skills if skill.phase == 4]
        rows = [row for row in rows if row]
        if rows:
            print_status_table(str(CONFIG.get("jarvis.name")), "Phase 4 skills:", rows)
    except Exception as exc:
        logger.warning("Could not print skill status table: {}", exc)


def _start_vision(app: FastAPI) -> None:
    """
    Phase 5: start the screen-capture loop (daemon thread) if vision.enabled.

    Only mss/OpenCV are touched here; OCR and moondream2 load lazily later, so
    this adds well under a second to startup. With vision.enabled: false the
    vision package is never imported.
    """
    app.state.vision_active = False
    name = str(CONFIG.get("jarvis.name"))
    if not CONFIG.get("vision.enabled", False):
        print(f"[{name}] Vision: disabled", flush=True)
        return
    try:
        from vision import CFG as VISION_CFG

        VISION_CFG.configure(CONFIG)
        from vision.context import start as start_vision

        app.state.vision_active = bool(start_vision())
    except Exception as exc:
        logger.exception("Vision could not start — continuing without it: {}", exc)
    if app.state.vision_active:
        parts = [f"capture every {CONFIG.get('vision.capture_interval_seconds')}s"]
        parts.append("OCR" if CONFIG.get("vision.ocr_enabled") else "no OCR")
        parts.append("describer" if CONFIG.get("vision.describer_enabled") else "no describer")
        parts.append("prompt inject on" if CONFIG.get("vision.inject_into_prompt") else "prompt inject off")
        print(f"[{name}] Vision: active ({', '.join(parts)}; models load on first use)", flush=True)
    else:
        print(f"[{name}] Vision: disabled (failed to start — see logs)", flush=True)


def _start_automation_runtime(app: FastAPI, loop: asyncio.AbstractEventLoop) -> None:
    """Phase 6B: give automation routines access to voice, Discord/cloud, the brain and a clean shutdown."""
    if not CONFIG.get("automation.enabled", False):
        return
    try:
        import signal

        import automation

        automation.CFG.configure(CONFIG)
        automation.runtime.update(
            voice=app.state.voice, notifier=app.state.discord, loop=loop, brain=app.state.brain,
            voice_notifier=getattr(app.state, "discord_voice", None),  # cloud mode: rings you from the laptop
            cloud_link=getattr(app.state, "cloud_link", None),
            # Same path as Ctrl+C: uvicorn's SIGINT handler runs the lifespan shutdown below.
            shutdown=lambda: loop.call_soon_threadsafe(signal.raise_signal, signal.SIGINT),
        )
        from automation.system import keep_awake

        keep_awake(str(CONFIG.get("automation.keep_awake", "plugged_in")))  # stay reachable on Discord
    except Exception as exc:
        logger.warning("Automation runtime not available: {}", exc)


def _start_cloud_link(app: FastAPI, loop: asyncio.AbstractEventLoop) -> None:
    """
    Phase 6A: start the heartbeat/task-poll thread and, in the background, drain tasks
    queued while the laptop was off (then send one Discord summary). Never blocks startup.
    """
    app.state.heartbeat = None
    link = getattr(app.state, "cloud_link", None)
    name = str(CONFIG.get("jarvis.name"))
    if link is None:
        print(f"[{name}] Cloud: not configured (Discord runs on the laptop)", flush=True)
        return
    try:
        from scripts.heartbeat_sender import HeartbeatSender, laptop_status
        from scripts.queue_drain import TaskExecutor, drain_queue

        executor = TaskExecutor(CONFIG, app.state.brain, loop, app.state.voice)
        sender = HeartbeatSender(link, lambda: laptop_status(app.state), executor.execute)
        sender.start()
        app.state.heartbeat = sender
        print(f"[{name}] Cloud: linked to {link.url} (Discord handled by the cloud)", flush=True)
        if CONFIG.get("cloud.drain_on_startup", True):
            async def _drain() -> None:
                """Drain once the server is up, so startup stays fast."""
                await asyncio.sleep(2)
                await asyncio.to_thread(drain_queue, CONFIG, executor, link, True)

            app.state.drain_task = asyncio.create_task(_drain())
    except Exception as exc:
        logger.exception("Cloud link could not start: {}", exc)


def _start_monitor(app: FastAPI, loop: asyncio.AbstractEventLoop) -> None:
    """
    Laptop health monitor (battery, disk, memory, JARVIS subsystems) -> phone alerts.
    With the cloud configured, alerts go through the cloud (which also calls you if the
    laptop itself goes silent); otherwise they go out directly via Discord DM / ntfy / Twilio.
    """
    app.state.monitor = None
    if not CONFIG.get("alerts.enabled", True):
        return
    try:
        from core.alerts import AlertManager, CloudForwardingAlerts
        from core.monitor import LaptopMonitor

        link = getattr(app.state, "cloud_link", None)
        if link is not None:
            alerts = CloudForwardingAlerts(CONFIG, link)
        else:
            discord = app.state.discord

            def discord_dm(text: str) -> bool:
                """Blocking bridge from the monitor thread to the bot's async alert_owner()."""
                if discord is None or not hasattr(discord, "alert_owner"):
                    return False
                return asyncio.run_coroutine_threadsafe(discord.alert_owner(text), loop).result(timeout=30)

            def discord_call(spoken: str) -> bool:
                """Blocking bridge: start a Discord voice call about the problem (rings in the background)."""
                if discord is None or not hasattr(discord, "start_voice_call"):
                    return False

                async def _start() -> bool:
                    """start_voice_call must run on the event loop."""
                    return discord.start_voice_call(spoken)

                return asyncio.run_coroutine_threadsafe(_start(), loop).result(timeout=10)

            alerts = AlertManager(CONFIG, discord_dm, discord_call)
        app.state.alerts = alerts
        monitor = LaptopMonitor(CONFIG, alerts, app.state)
        monitor.start()
        app.state.monitor = monitor
        channels = [k for k, v in alerts.status().items() if v] or ["none configured"]
        print(f"[{CONFIG.get('jarvis.name')}] Alerts: "
              f"{'via cloud' if link is not None else ', '.join(channels)}", flush=True)
    except Exception as exc:
        logger.warning("Health monitor not started: {}", exc)


def _start_proactive(app: FastAPI) -> None:
    """Calendar / GitHub / weather notices without being asked (core/proactive.py)."""
    app.state.proactive = None
    if not CONFIG.get("proactive.enabled", False):
        return
    try:
        from core.proactive import ProactiveWatcher

        watcher = ProactiveWatcher(CONFIG)
        watcher.start()
        app.state.proactive = watcher
        print(f"[{CONFIG.get('jarvis.name')}] Proactive: {', '.join(CONFIG.get('proactive.checks') or [])}", flush=True)
    except Exception as exc:
        logger.warning("Proactive notifications not started: {}", exc)


@asynccontextmanager
def _open_hud(url: str) -> None:
    """hud.open_on_start: open the HUD as its own window (Edge app mode: no tabs or address bar)."""
    import subprocess

    try:
        subprocess.Popen(["cmd", "/c", "start", "", "msedge", f"--app={url}"], creationflags=0x08000000)
    except Exception as exc:
        logger.warning("Couldn't open the HUD window: {}", exc)


async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Create all JARVIS components on startup and shut them down cleanly on exit."""
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(
        lambda _loop, ctx: logger.error("Unhandled asyncio error: {}", ctx.get("exception") or ctx.get("message"))
    )

    events = EventBus()
    events.bind_loop(loop)
    memory = Memory(CONFIG)
    from skills import memory as memory_skill

    memory_skill.bind(memory)  # remember / forget / list tools work on this store
    skills = SkillRegistry(CONFIG)
    try:
        skills.load()
        await skills.setup_all()
    except Exception as exc:
        logger.exception("Skill loading failed: {}", exc)
    _print_skill_status(skills)
    # Warm the "current status" caches (mail, calendar, iCloud...) so the first reply doesn't wait for them.
    asyncio.create_task(skills.prompt_hooks(timeout=60), name="jarvis-warm-hooks")
    context_builder = ContextBuilder(CONFIG, memory, skills)
    brain = Brain(CONFIG, memory, context_builder, skills, events)
    skills.events = events  # tool activity -> HUD console

    app.state.config = CONFIG
    app.state.events = events
    app.state.memory = memory
    app.state.skills = skills
    app.state.brain = brain

    _start_discord(app)
    _start_voice(app, loop)
    _start_vision(app)
    _start_automation_runtime(app, loop)
    _start_cloud_link(app, loop)
    _start_monitor(app, loop)
    _start_proactive(app)

    host, port = CONFIG.get("server.host"), CONFIG.get("server.port")
    log_action("system", "JARVIS online", url=f"http://localhost:{port}", host=host)
    logger.success("{} is online at http://localhost:{}", CONFIG.get("jarvis.name"), port)
    if CONFIG.get("hud.open_on_start", False):
        _open_hud(f"http://localhost:{port}/")

    try:
        yield
    finally:
        logger.info("Shutting down...")
        if app.state.voice:
            await asyncio.to_thread(app.state.voice.stop)
        if getattr(app.state, "monitor", None):
            app.state.monitor.stop()
        if getattr(app.state, "proactive", None):
            app.state.proactive.stop()
        if getattr(app.state, "heartbeat", None):
            app.state.heartbeat.stop()
            await asyncio.to_thread(app.state.cloud_link.heartbeat, {"online": False, "reason": "JARVIS stopped"})
        if app.state.discord:
            await app.state.discord.stop()
        if getattr(app.state, "discord_voice", None):
            await app.state.discord_voice.stop()
        if getattr(app.state, "vision_active", False):
            try:
                from vision.context import stop as stop_vision

                await asyncio.to_thread(stop_vision)
            except Exception as exc:
                logger.warning("Vision shutdown failed: {}", exc)
        await skills.teardown_all()
        log_action("system", "JARVIS offline")


app = FastAPI(title=str(CONFIG.get("jarvis.name")), lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)  # no public API map (nothing uses it)
app.include_router(web_router)
app.include_router(hud_router)
# Only you, on this laptop: other websites in your browser can't drive JARVIS (Host / Origin checks,
# security headers). See interfaces/web_ui/security.py.
from interfaces.web_ui.security import LocalOnlyMiddleware  # noqa: E402

app.add_middleware(LocalOnlyMiddleware, config=CONFIG)


def main() -> None:
    """Run the uvicorn server using host/port from config.yaml."""
    uvicorn.run(
        app,
        host=str(CONFIG.get("server.host")),
        port=int(CONFIG.get("server.port")),
        log_config=None,  # logging is handled by core/logger.py
    )


if __name__ == "__main__":
    main()
