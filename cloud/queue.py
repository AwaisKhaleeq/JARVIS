"""
cloud/queue.py — the laptop task queue in Upstash Redis.

Used by BOTH sides:
  * the cloud enqueues laptop-only tasks ("open VS Code") from Discord
  * the laptop drains them (scripts/queue_drain.py) on startup / when told

Upstash Redis is HTTP-based (REST), so there is no persistent connection to
keep alive on Railway or the laptop. Credentials: UPSTASH_REDIS_URL (the REST
URL, https://...upstash.io) and UPSTASH_REDIS_TOKEN (the REST token) — the
variable names live in config.yaml cloud.redis_url_env / redis_token_env.

Priorities use three lists — <queue>:urgent, <queue>:normal, <queue>:low —
so urgent tasks always come out first. Popping uses LPOP with a count, which
is atomic per call: a task can never be delivered twice or lost between
"read" and "delete".

Task format:
    {"id": "uuid", "type": "open_app | close_app | play_music | file_task | vision |
     routine | system | speak | custom", "payload": {...},
     "queued_at": "ISO timestamp", "priority": "urgent | normal | low"}

Note: this module is named queue.py like the standard library module.
That's safe because it is always imported as `cloud.queue`; cloud/main.py
removes the cloud/ folder from sys.path before importing anything.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from skills._common import ConfigHolder

CFG = ConfigHolder("cloud")
PRIORITIES = ("urgent", "normal", "low")
TASK_TYPES = ("open_app", "close_app", "play_music", "file_task", "vision", "routine", "system", "speak", "custom")
_client_lock = threading.Lock()
_client: Any = None
_client_key: tuple[str, str] | None = None


class QueueNotConfigured(RuntimeError):
    """Raised when UPSTASH_REDIS_URL / UPSTASH_REDIS_TOKEN are missing."""


def is_configured() -> bool:
    """True if both Upstash credentials are present in the environment."""
    return bool(CFG.secret("redis_url_env") and CFG.secret("redis_token_env"))


def _redis() -> Any:
    """Return a cached upstash_redis.Redis client (raises QueueNotConfigured)."""
    global _client, _client_key
    url, token = CFG.secret("redis_url_env"), CFG.secret("redis_token_env")
    if not (url and token):
        raise QueueNotConfigured("UPSTASH_REDIS_URL and UPSTASH_REDIS_TOKEN must be set")
    with _client_lock:
        if _client is None or _client_key != (url, token):
            from upstash_redis import Redis

            _client = Redis(url=url, token=token, allow_telemetry=False, rest_retries=1)
            _client_key = (url, token)
        return _client


def _key(priority: str) -> str:
    """Redis list name for a priority."""
    return f"{CFG.get('task_queue_name', 'jarvis_task_queue')}:{priority}"


def make_task(task_type: str, payload: dict[str, Any] | None = None, priority: str = "normal") -> dict[str, Any]:
    """Build a task dict in the standard format (unknown types become "custom")."""
    return {
        "id": str(uuid.uuid4()),
        "type": task_type if task_type in TASK_TYPES else "custom",
        "payload": payload or {},
        "queued_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "priority": priority if priority in PRIORITIES else "normal",
    }


def enqueue_task(task_type: str, payload: dict[str, Any] | None = None, priority: str = "normal") -> dict[str, Any] | None:
    """
    Add a task to the queue.

    Parameters:
        task_type: one of TASK_TYPES ("open_app", "routine", "custom", ...).
        payload:   task data, e.g. {"text": "open vs code", "app": "code", "channel_id": 123}.
        priority:  "urgent" (front of the line), "normal" or "low".

    Returns: the stored task dict, or None if Redis is unavailable (error logged).
    """
    task = make_task(task_type, payload, priority)
    try:
        _redis().rpush(_key(task["priority"]), json.dumps(task, ensure_ascii=False))
        logger.info("Queued {} task {} ({})", task["type"], task["id"][:8], task["priority"])
        return task
    except QueueNotConfigured as exc:
        logger.warning("Cannot queue task: {}", exc)
    except Exception as exc:
        logger.error("Redis enqueue failed: {}", exc)
    return None


def _decode(raw: Any) -> dict[str, Any] | None:
    """Parse one stored task (None if corrupt)."""
    try:
        return json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
    except Exception as exc:
        logger.warning("Dropping unreadable queued task: {}", exc)
        return None


def dequeue_all_tasks() -> list[dict[str, Any]]:
    """
    Remove and return every pending task, urgent first, then normal, then low (FIFO within each).

    Returns [] if Redis is unavailable (error logged) — tasks stay safely queued.
    """
    tasks: list[dict[str, Any]] = []
    try:
        redis = _redis()
        for priority in PRIORITIES:
            while True:
                batch = redis.lpop(_key(priority), 100)
                if not batch:
                    break
                batch = batch if isinstance(batch, list) else [batch]
                tasks.extend(t for t in (_decode(raw) for raw in batch) if t)
                if len(batch) < 100:
                    break
    except QueueNotConfigured as exc:
        logger.debug("Queue not configured: {}", exc)
    except Exception as exc:
        logger.error("Redis dequeue failed: {}", exc)
    return tasks


def get_queue_length() -> int:
    """Number of pending tasks across all priorities (0 if Redis is unavailable)."""
    try:
        redis = _redis()
        return sum(int(redis.llen(_key(p)) or 0) for p in PRIORITIES)
    except QueueNotConfigured:
        return 0
    except Exception as exc:
        logger.error("Redis LLEN failed: {}", exc)
        return 0


def peek_tasks() -> list[dict[str, Any]]:
    """Return pending tasks (urgent first) WITHOUT removing them ([] on error)."""
    tasks: list[dict[str, Any]] = []
    try:
        redis = _redis()
        for priority in PRIORITIES:
            tasks.extend(t for t in (_decode(raw) for raw in (redis.lrange(_key(priority), 0, -1) or [])) if t)
    except QueueNotConfigured:
        pass
    except Exception as exc:
        logger.error("Redis LRANGE failed: {}", exc)
    return tasks


def clear_queue() -> int:
    """Delete every pending task. Returns how many were removed (0 on error)."""
    try:
        count = get_queue_length()
        _redis().delete(*[_key(p) for p in PRIORITIES])
        logger.info("Cleared {} queued task(s)", count)
        return count
    except QueueNotConfigured:
        return 0
    except Exception as exc:
        logger.error("Redis DEL failed: {}", exc)
        return 0


def ping() -> bool:
    """True if Redis answers (raises nothing)."""
    try:
        return bool(_redis().ping())
    except Exception as exc:
        logger.debug("Redis ping failed: {}", exc)
        return False


# Small key/value helpers used by cloud/heartbeat.py.
def set_json(key: str, value: dict[str, Any], expire_seconds: int | None = None) -> bool:
    """Store a JSON value under `key` (optional expiry). Returns success."""
    try:
        _redis().set(key, json.dumps(value), ex=expire_seconds)
        return True
    except Exception as exc:
        logger.debug("Redis SET {} failed: {}", key, exc)
        return False


def get_json(key: str) -> dict[str, Any] | None:
    """Read a JSON value stored with set_json (None if missing or Redis unavailable)."""
    try:
        raw = _redis().get(key)
        return json.loads(raw) if raw else None
    except Exception as exc:
        logger.debug("Redis GET {} failed: {}", key, exc)
        return None
