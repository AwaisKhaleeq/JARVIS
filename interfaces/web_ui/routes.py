"""
interfaces/web_ui/routes.py — HTTP + WebSocket routes for the web UI and API.

Mounted into the FastAPI app by main.py. Shared components (brain, memory,
events, voice, discord, skills) are read from `app.state`, which main.py
fills during startup.

WebSocket protocol (/ws), JSON messages:

  browser -> server
    {"type": "message", "text": "...", "id": "<client id>"}
    {"type": "ptt_start"} / {"type": "ptt_stop"}      push-to-talk
    {"type": "stop_speaking"}                          interrupt TTS
    {"type": "clear_short_term"}                       start a fresh thread

  server -> browser
    {"type": "hello", ...}                             initial state + history
    {"type": "context", "id", "context": {...}}        memory used (debug panel)
    {"type": "token",   "id", "text": "..."}           streamed reply
    {"type": "done",    "id", "text": "...", ...}      final reply
    {"type": "status",  "status": "idle|listening|thinking|speaking", "source"}
    {"type": "voice_transcript", "text"}               what you said aloud
    {"type": "external_exchange", ...}                 voice/Discord conversations
    {"type": "voice_status", ...}
    {"type": "error", "message"}
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from loguru import logger
from pydantic import BaseModel

from core.events import STATUS_IDLE, STATUS_THINKING
from core.logger import log_action

router = APIRouter()


class ChatRequest(BaseModel):
    """Body for POST /api/chat."""

    text: str


class NotifyRequest(BaseModel):
    """Body for POST /api/notify."""

    message: str
    urgent: bool = False


class KnowledgeRequest(BaseModel):
    """Body for POST /api/knowledge."""

    fact: str


def _ui_file(request: Request, name: str) -> Path:
    """Resolve a file inside the web UI folder configured in paths.web_ui_dir."""
    return request.app.state.config.path("paths.web_ui_dir") / name


def _history(state: Any) -> list[dict[str, Any]]:
    """Return the short-term window as plain dicts for the UI."""
    return [
        {"role": m.role, "content": m.content, "timestamp": m.timestamp, "source": m.source}
        for m in state.memory.short_term()
    ]


def system_status(state: Any) -> dict[str, Any]:
    """Collect the status of every subsystem (used by /api/status and the hello message)."""
    return {
        "name": state.config.get("jarvis.name"),
        "user_name": state.config.get("jarvis.user_name"),
        "status": state.events.status,
        "status_source": state.events.status_source,
        "brain": state.brain.status(),
        "memory": state.memory.stats(),
        "voice": state.voice.status() if state.voice else {"ready": False, "error": "disabled"},
        "discord": state.discord.status() if state.discord else {"connected": False},
        "skills": [s.name for s in state.skills.skills],
    }


# ----------------------------------------------------------------- static UI
@router.get("/", include_in_schema=False)
async def index(request: Request) -> FileResponse:
    """Serve the HUD (hud.html); the classic chat page stays at /classic."""
    return FileResponse(_ui_file(request, "hud.html"))


@router.get("/classic", include_in_schema=False)
async def classic(request: Request) -> FileResponse:
    """Serve the classic chat UI."""
    return FileResponse(_ui_file(request, "index.html"))


@router.get("/app.js", include_in_schema=False)
async def app_js(request: Request) -> FileResponse:
    """Serve the chat UI script."""
    return FileResponse(_ui_file(request, "app.js"), media_type="application/javascript")


# ----------------------------------------------------------------- WebSocket
@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    """Bidirectional channel: chat streaming, live status events, push-to-talk."""
    await websocket.accept()
    state = websocket.app.state
    events = state.events
    subscription = events.subscribe()
    send_lock = asyncio.Lock()
    tasks: set[asyncio.Task] = set()

    async def send(payload: dict[str, Any]) -> None:
        """Send JSON to this client, serialised so concurrent senders don't interleave."""
        async with send_lock:
            await websocket.send_json(payload)

    async def pump_events() -> None:
        """Forward bus events (status, voice, Discord) to this client."""
        try:
            while True:
                await send(await subscription.get())
        except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
            pass
        except Exception as exc:
            logger.debug("WebSocket event pump stopped: {}", exc)

    async def handle_chat(text: str, client_id: str | None) -> None:
        """Stream one reply from the Brain to this client."""
        events.set_status(STATUS_THINKING, "web")
        final = ""
        try:
            async for event in state.brain.respond_stream(text, source="web"):
                if event["type"] == "done":
                    final = event["text"]
                await send({**event, "id": client_id})
        except Exception as exc:
            logger.exception("WebSocket chat failed: {}", exc)
            try:
                await send({"type": "error", "id": client_id, "message": state.config.message("error_reply")})
            except Exception:
                pass
        finally:
            events.set_status(STATUS_IDLE, "web")
        if final and state.voice and state.voice.ready and state.config.get("voice.speak_web_responses"):
            state.voice.say(final)

    pump_task = asyncio.create_task(pump_events())
    try:
        await send({"type": "hello", **system_status(state), "history": _history(state)})
        log_action("web", "Web UI connected")
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                await send({"type": "error", "message": "Invalid JSON"})
                continue
            kind = data.get("type")
            if kind == "message":
                text = str(data.get("text", "")).strip()
                if text:
                    task = asyncio.create_task(handle_chat(text, data.get("id")))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
            elif kind == "ptt_start" and state.voice:
                state.voice.ptt_press()
            elif kind == "ptt_stop" and state.voice:
                state.voice.ptt_release()
            elif kind == "stop_speaking" and state.voice:
                state.voice.interrupt()
            elif kind == "clear_short_term":
                await asyncio.to_thread(state.memory.clear_short_term)
                await send({"type": "history", "history": []})
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.warning("WebSocket closed with error: {}", exc)
    finally:
        events.unsubscribe(subscription)
        pump_task.cancel()
        if state.voice:
            state.voice.ptt_release()
        log_action("web", "Web UI disconnected")


# ---------------------------------------------------------------- REST API
@router.get("/api/status")
async def api_status(request: Request) -> dict[str, Any]:
    """Health and status of every subsystem."""
    return system_status(request.app.state)


@router.get("/api/history")
async def api_history(request: Request) -> dict[str, Any]:
    """Current short-term conversation window."""
    return {"history": _history(request.app.state)}


@router.post("/api/chat")
async def api_chat(body: ChatRequest, request: Request) -> dict[str, Any]:
    """Non-streaming chat (handy for scripts and testing)."""
    reply, context = "", {}
    async for event in request.app.state.brain.respond_stream(body.text, source="api"):
        if event["type"] == "done":
            reply, context = event["text"], event.get("context", {})
    return {"reply": reply, "context": context}


@router.post("/api/notify")
async def api_notify(body: NotifyRequest, request: Request) -> dict[str, Any]:
    """Send a proactive Discord message (respects the rate limit unless urgent)."""
    discord_service = request.app.state.discord
    if discord_service is None:
        raise HTTPException(status_code=503, detail="Discord is not configured")
    sent = await discord_service.notify(body.message, urgent=body.urgent)
    return {"sent": sent}


@router.get("/api/knowledge")
async def api_list_knowledge(request: Request) -> dict[str, Any]:
    """List every fact JARVIS knows about you."""
    items = await asyncio.to_thread(request.app.state.memory.list_knowledge)
    return {"facts": [i.to_dict() for i in items]}


@router.post("/api/knowledge")
async def api_add_knowledge(body: KnowledgeRequest, request: Request) -> dict[str, Any]:
    """Teach JARVIS a fact directly."""
    fact_id = await request.app.state.memory.aadd_knowledge(body.fact, source="api")
    if not fact_id:
        raise HTTPException(status_code=500, detail="Could not store fact")
    return {"id": fact_id}


@router.delete("/api/knowledge/{fact_id}")
async def api_delete_knowledge(fact_id: str, request: Request) -> dict[str, Any]:
    """Make JARVIS forget a fact."""
    ok = await asyncio.to_thread(request.app.state.memory.delete_knowledge, fact_id)
    return {"deleted": ok}


@router.post("/api/memory/clear-short-term")
async def api_clear_short_term(request: Request) -> dict[str, Any]:
    """Start a fresh conversation thread (long-term memory is kept)."""
    await asyncio.to_thread(request.app.state.memory.clear_short_term)
    return {"cleared": True}


@router.get("/api/skills")
async def api_skills(request: Request) -> dict[str, Any]:
    """List available and enabled skills."""
    return request.app.state.skills.info()


@router.get("/api/audio-devices")
async def api_audio_devices() -> dict[str, Any]:
    """List audio devices (to check how Windows names your SoundPeats headset)."""
    from voice.audio import list_devices

    return {"devices": await asyncio.to_thread(list_devices)}
