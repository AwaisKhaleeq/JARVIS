"""
cloud/heartbeat.py — knows whether the laptop is online.

The laptop (scripts/heartbeat_sender.py, a thread inside main.py) POSTs to
/heartbeat every cloud.heartbeat_interval_seconds (60). The laptop counts as
OFFLINE once the last ping is older than cloud.heartbeat_timeout_seconds (90).

The last heartbeat is kept in memory (instant, no Redis cost) and mirrored to
Redis so a cloud restart/redeploy still knows when the laptop was last seen.

Endpoints (both require the CLOUD_SECRET header):
  POST /heartbeat      body: {"status": {...}}   -> {"ok": true, "pending_tasks": N}
  GET  /laptop-status  -> {"online": bool, "last_seen": ISO | null, "seconds_ago": N | null, "status": {...}}
"""

from __future__ import annotations

import hmac
import threading
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from loguru import logger

from cloud import queue
from skills._common import ConfigHolder

CFG = ConfigHolder("cloud")
_REDIS_KEY = "jarvis:laptop:heartbeat"
_lock = threading.Lock()
_last: dict[str, Any] = {"at": 0.0, "status": {}}
router = APIRouter()


def check_secret(provided: str | None) -> None:
    """Raise 401/503 unless `provided` matches CLOUD_SECRET (constant-time compare)."""
    expected = CFG.secret("secret_env")
    if not expected:  # fail closed; the reason is logged here, not told to the caller
        logger.error("CLOUD_SECRET is not configured on the cloud: refusing laptop requests")
        raise HTTPException(status_code=401, detail="unauthorized")
    if not provided or not hmac.compare_digest(provided.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="unauthorized")


def _secret_from(request: Request) -> str | None:
    """Read the shared-secret header (name from cloud.secret_header)."""
    return request.headers.get(str(CFG.get("secret_header", "X-Jarvis-Secret")))


def record_heartbeat(status: dict[str, Any] | None) -> None:
    """Store a heartbeat (memory + Redis). status {"online": false} marks the laptop offline at once."""
    if isinstance(status, dict) and status.get("online") is False:
        with _lock:
            _last.update(at=0.0, status=status)
        queue.set_json(_REDIS_KEY, {"at": 0.0, "status": status})
        logger.info("Laptop reported it is going offline")
        return
    now = time.time()
    was_offline = not is_online()  # outside the lock: is_online() takes it too
    with _lock:
        _last.update(at=now, status=status or {})
    timeout = int(CFG.get("heartbeat_timeout_seconds", 90))
    queue.set_json(_REDIS_KEY, {"at": now, "status": status or {}}, expire_seconds=timeout * 20)
    if was_offline:
        logger.info("Laptop is online")


def _last_seen() -> tuple[float, dict[str, Any]]:
    """Latest heartbeat time and status (from memory, else Redis after a restart)."""
    with _lock:
        at, status = _last["at"], _last["status"]
    if not at and status.get("online") is not False:  # nothing in memory yet (fresh cloud start)
        stored = queue.get_json(_REDIS_KEY)
        if stored:
            at, status = float(stored.get("at", 0)), stored.get("status") or {}
            with _lock:
                _last.update(at=at, status=status)
    return at, status


def is_online() -> bool:
    """True if the last heartbeat is newer than cloud.heartbeat_timeout_seconds."""
    with _lock:
        at = _last["at"]
    if not at:
        at, _ = _last_seen()
    return bool(at) and time.time() - at <= float(CFG.get("heartbeat_timeout_seconds", 90))


def laptop_status() -> dict[str, Any]:
    """{online, last_seen (ISO), seconds_ago, status} for the laptop."""
    at, status = _last_seen()
    if not at:  # never seen, or it said goodbye ({"online": false} is kept so the watchdog knows)
        return {"online": False, "last_seen": None, "seconds_ago": None, "status": status or {}}
    ago = int(time.time() - at)
    return {
        "online": ago <= int(CFG.get("heartbeat_timeout_seconds", 90)),
        "last_seen": datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds"),
        "seconds_ago": ago,
        "status": status,
    }


@router.post("/heartbeat")
async def heartbeat(request: Request) -> dict[str, Any]:
    """Receive a laptop heartbeat. Returns how many tasks are waiting for it."""
    check_secret(_secret_from(request))
    try:
        body = await request.json()
    except Exception:
        body = {}
    record_heartbeat(body.get("status") if isinstance(body, dict) else {})
    return {"ok": True, "pending_tasks": queue.get_queue_length()}


@router.get("/laptop-status")
async def get_laptop_status(request: Request) -> dict[str, Any]:
    """Is the laptop online, and when was it last seen?"""
    check_secret(_secret_from(request))
    return laptop_status()
