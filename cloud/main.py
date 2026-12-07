"""
cloud/main.py — entry point of the always-on cloud layer (Railway: `python cloud/main.py`).

Starts one FastAPI app on 0.0.0.0:$PORT that runs:
  * the authoritative Discord bot (cloud/bot.py) as a background task
  * the cloud brain + router (cloud/brain.py, cloud/router.py)
  * the endpoints the laptop talks to (all except /health need the CLOUD_SECRET header):

      GET  /health          public liveness check (used by Railway and scripts/deploy_check.py)
      POST /heartbeat       laptop "I'm alive" ping            (cloud/heartbeat.py)
      GET  /laptop-status   {online, last_seen, seconds_ago}   (cloud/heartbeat.py)
      GET  /tasks/pull      tasks for the online laptop (poll every few seconds)
      POST /tasks/result    {"task": {...}, "text": "..."} -> reply in the original Discord channel
      POST /notify          {"message": "...", "urgent": bool} -> Discord notification
      POST /ask             {"question": "...", "timeout": N} -> waits for the user's Discord reply
      GET  /queue           {"length": N, "tasks": [...]} (peek, nothing removed)
      POST /alert           {"key","title","message","severity"} -> Discord DM / ntfy / phone call

Also a watchdog: if the laptop's heartbeat stops WITHOUT a clean "going offline",
you get a critical alert (phone call if Twilio is set up) — useful when you and
the laptop are in different places.

Configuration: Railway environment variables (see cloud/.env.example); locally a
cloud/.env file is also read. Settings come from the repo's config.yaml, adapted
for the cloud by cloud/skills/cloud_skills.py.
"""

from __future__ import annotations

import os
import sys

# --- import-path repair: MUST run before any other import -----------------
# `python cloud/main.py` puts cloud/ itself first on sys.path, which would make
# cloud/queue.py shadow the standard-library `queue` (used by asyncio, logging,
# discord.py) and cloud/skills/ shadow the shared skills/ package.
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.getcwd()) != _HERE]
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import asyncio  # noqa: E402
import secrets as _secrets  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402
from typing import Any, AsyncIterator  # noqa: E402

import uvicorn  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from loguru import logger  # noqa: E402

load_dotenv(os.path.join(_HERE, ".env"), override=False)  # local testing; Railway uses real env vars

from core.config import load_config  # noqa: E402
from core.logger import log_action, setup_logging  # noqa: E402

CONFIG = load_config()

from cloud import heartbeat, queue  # noqa: E402
from cloud.skills import cloud_skills  # noqa: E402

CREDENTIALS = cloud_skills.prepare_config(CONFIG)
setup_logging(CONFIG)
for holder in (queue.CFG, heartbeat.CFG):
    holder.configure(CONFIG)


def _require_secret(request: Request) -> None:
    """Reject requests without the shared CLOUD_SECRET header."""
    heartbeat.check_secret(request.headers.get(str(CONFIG.get("cloud.secret_header", "X-Jarvis-Secret"))))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Build skills, brain, router and Discord bot on startup; disconnect cleanly on shutdown."""
    from cloud.bot import CloudBot
    from cloud.brain import CloudBrain
    from cloud.router import Router

    if not CONFIG.secret("cloud.secret_env"):
        logger.error("CLOUD_SECRET is not set — laptop endpoints will refuse every request")
    if not queue.is_configured():
        logger.error("UPSTASH_REDIS_URL / UPSTASH_REDIS_TOKEN not set — laptop tasks cannot be queued")
    registry = await cloud_skills.build_registry(CONFIG)
    brain = CloudBrain(CONFIG, registry)
    router = Router(CONFIG, brain)
    bot = CloudBot(CONFIG, brain, router)
    app.state.registry, app.state.brain, app.state.router, app.state.bot = registry, brain, router, bot
    app.state.redis_checked = 0.0
    from core.alerts import AlertManager

    loop = asyncio.get_running_loop()

    def discord_dm(text: str) -> bool:
        """Blocking bridge (alerts run in worker threads) to the bot's async alert_owner()."""
        return asyncio.run_coroutine_threadsafe(bot.alert_owner(text), loop).result(timeout=30)

    app.state.alerts = AlertManager(CONFIG, discord_dm)
    bot.start()
    app.state.watchdog = asyncio.create_task(_laptop_watchdog(app))
    log_action("cloud", "Cloud layer online", queue=queue.is_configured(), groq=brain.connected,
               google=CREDENTIALS["google_accounts"])
    logger.success("{} cloud layer online", CONFIG.get("jarvis.name"))
    try:
        yield
    finally:
        app.state.watchdog.cancel()
        await bot.stop()
        await registry.teardown_all()
        log_action("cloud", "Cloud layer offline")


async def _laptop_watchdog(app: FastAPI) -> None:
    """
    Calls you when the laptop goes silent WITHOUT saying goodbye (dead battery, crash,
    lost Wi-Fi, lid closed on battery, stolen...). A clean stop sends {"online": false}
    first, so normal shutdowns never trigger it. Also says when the laptop is back.
    """
    from core.alerts import Alert

    was_online = False
    alerted = False
    grace = float(CONFIG.get("alerts.laptop_offline_grace_seconds", 180))
    while True:
        await asyncio.sleep(30)
        try:
            status = await asyncio.to_thread(heartbeat.laptop_status)
            explicit_off = (status.get("status") or {}).get("online") is False
            if status["online"]:
                if alerted:
                    await asyncio.to_thread(app.state.alerts.send, Alert(
                        "laptop_back", "Laptop back online", "Your laptop is reachable again.", "info"), True)
                    app.state.alerts.clear("laptop_offline")
                was_online, alerted = True, False
            elif was_online and not explicit_off and not alerted and CONFIG.get("alerts.laptop_offline_alert", True):
                ago = status.get("seconds_ago") or 0
                if ago >= grace:
                    last = status.get("status") or {}
                    battery = (f" Its battery was at {last['battery_percent']} percent"
                               f"{' and charging' if last.get('plugged_in') else ''}."
                               if last.get("battery_percent") is not None else "")
                    await asyncio.to_thread(app.state.alerts.send, Alert(
                        "laptop_offline", "Laptop stopped responding",
                        f"Your laptop stopped responding {ago // 60} minutes ago without shutting down "
                        f"properly.{battery}", "critical"))
                    alerted = True
            elif explicit_off:
                was_online = False  # clean shutdown: no alert
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Laptop watchdog error: {}", exc)


app = FastAPI(title=f"{CONFIG.get('jarvis.name')} cloud", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)  # no public map of the endpoints
app.include_router(heartbeat.router)
from cloud.guard import CloudGuard  # noqa: E402

app.add_middleware(CloudGuard, config=CONFIG)  # size limit, rate limit, wrong-secret lockout, headers
from core.alerts import SEVERITIES as _SEVERITIES  # noqa: E402


async def _body(request: Request) -> dict[str, Any]:
    """The JSON body as an object (400 if it isn't one)."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="expected a JSON object")
    return body


def _text(value: Any, limit: int = 4000) -> str:
    """A request string, trimmed and capped."""
    return str(value or "").strip()[:limit]


@app.get("/health")
async def health(request: Request) -> dict[str, Any]:
    """Public liveness check — reveals no personal data."""
    bot = getattr(request.app.state, "bot", None)
    return {
        "status": "ok",
        "service": f"{CONFIG.get('jarvis.name')}-cloud",
        "discord_connected": bool(bot and bot.status().get("connected")),
        "queue_configured": queue.is_configured(),
    }


@app.get("/tasks/pull")
async def tasks_pull(request: Request) -> dict[str, Any]:
    """
    Hand queued tasks to the polling laptop.

    Redis is read only when the router queued a live task, plus once a minute as a
    safety net (e.g. after a cloud restart) — so a 5-second poll costs ~1,400 Redis
    commands a day instead of ~17,000.
    """
    _require_secret(request)
    now = asyncio.get_running_loop().time()
    forced = request.query_params.get("check") in ("1", "true")  # laptop saw pending_tasks > 0 in a heartbeat
    check_redis = forced or now - request.app.state.redis_checked >= 60
    if check_redis:
        request.app.state.redis_checked = now
    tasks = await asyncio.to_thread(request.app.state.router.pull_tasks, check_redis)
    return {"tasks": tasks}


@app.post("/tasks/result")
async def tasks_result(request: Request) -> dict[str, Any]:
    """Relay a laptop task's result to the Discord channel the request came from."""
    _require_secret(request)
    body = await _body(request)
    task = body.get("task") if isinstance(body.get("task"), dict) else {}
    text = _text(body.get("text"), 8000)
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    channel_id = (task.get("payload") or {}).get("channel_id")
    sent = await request.app.state.bot.send_to_channel(channel_id, text)
    log_action("cloud", "Relayed laptop result", task=str(task.get("id", ""))[:8], sent=sent)
    return {"sent": sent}


@app.post("/notify")
async def notify(request: Request) -> dict[str, Any]:
    """Send a proactive Discord message on behalf of the laptop."""
    _require_secret(request)
    body = await _body(request)
    message = _text(body.get("message"))
    if not message:
        raise HTTPException(status_code=400, detail="message is required")
    bot = request.app.state.bot
    if body.get("announce"):  # replies the user is waiting for: no rate limit, no URGENT prefix
        return {"sent": await bot.announce(message)}
    return {"sent": await bot.notify(message, urgent=bool(body.get("urgent")))}


@app.post("/ask")
async def ask(request: Request) -> dict[str, Any]:
    """Ask the user a question on Discord and wait for the answer (up to cloud.ask_timeout_seconds)."""
    _require_secret(request)
    body = await _body(request)
    question = _text(body.get("question"))
    if not question:
        raise HTTPException(status_code=400, detail="question is required")
    limit = float(CONFIG.get("cloud.ask_timeout_seconds", 300))
    try:
        timeout = max(1.0, min(float(body.get("timeout") or limit), limit))
    except (TypeError, ValueError):
        timeout = limit
    if timeout != timeout:  # NaN
        timeout = limit
    return {"answer": await request.app.state.bot.ask(question, timeout=timeout)}


@app.post("/alert")
async def alert(request: Request) -> dict[str, Any]:
    """Escalate a laptop problem: Discord DM, ntfy push and/or a phone call (core/alerts.py)."""
    from core.alerts import Alert

    _require_secret(request)
    body = await _body(request)
    severity = _text(body.get("severity")).lower() or "warning"
    if severity not in _SEVERITIES:
        raise HTTPException(status_code=400, detail="unknown severity")
    item = Alert(key=_text(body.get("key"), 80) or "laptop", title=_text(body.get("title"), 200) or "Laptop problem",
                 message=_text(body.get("message")), severity=severity)
    results = await asyncio.to_thread(request.app.state.alerts.send, item)
    return {"ok": True, "delivered": results}


@app.get("/queue")
async def queue_peek(request: Request) -> dict[str, Any]:
    """Pending tasks (nothing is removed)."""
    _require_secret(request)
    tasks = await asyncio.to_thread(queue.peek_tasks)
    return {"length": len(tasks), "tasks": tasks}


def main() -> None:
    """Run uvicorn on 0.0.0.0:$PORT (Railway) or cloud.default_port locally."""
    port = int(os.getenv(str(CONFIG.get("cloud.port_env", "PORT")), "") or CONFIG.get("cloud.default_port", 8000))
    secret = CONFIG.secret("cloud.secret_env") or ""
    if not secret:
        logger.warning("Tip: generate a CLOUD_SECRET with: python -c \"import secrets; print(secrets.token_urlsafe(32))\" "
                       "(example: {})", _secrets.token_urlsafe(8) + "...")
    elif len(secret) < int(CONFIG.get("cloud.min_secret_length", 32)):
        logger.warning("CLOUD_SECRET is only {} characters: anyone who guesses it controls JARVIS's cloud. Use at least "
                       "{} (python -c \"import secrets; print(secrets.token_urlsafe(32))\")", len(secret),
                       CONFIG.get("cloud.min_secret_length", 32))
    uvicorn.run(app, host="0.0.0.0", port=port, log_config=None)


if __name__ == "__main__":
    main()
