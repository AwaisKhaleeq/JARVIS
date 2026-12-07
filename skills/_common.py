"""
skills/_common.py — shared building blocks for Phase 4+ skills.

Phase 2 (Google) and Phase 3 (iCloud) each carry their own copy of these
patterns; from Phase 4 on, skills share this module instead. (The leading
underscore keeps the registry from treating it as a skill.)

Provides:
  * ConfigHolder   — module-level access to the JARVIS Config (loads config.yaml
                     on first use when a module runs inside a script)
  * ErrorState     — per-thread "why did the last call fail?" record, read by the
                     tool layer so the LLM can explain failures instead of
                     reporting "no data"
  * safe_api()     — decorator: any exception -> logged + recorded + empty result
  * FunctionSpec / build_tools() / invoke() — turn plain functions into LLM Tools
  * CachedHook     — background-refreshed, time-boxed status text for prompt hooks
  * print_status_table() — the "[JARVIS] Phase 4 skills:" startup table
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from loguru import logger

from core.config import Config, load_config
from skills.base import Tool


# ------------------------------------------------------------------ config
class ConfigHolder:
    """Holds the JARVIS Config for one skill module (set by its Skill at startup)."""

    def __init__(self, section: str) -> None:
        """`section` is the config.yaml top-level key, e.g. "spotify"."""
        self.section = section
        self._config: Config | None = None
        self._lock = threading.Lock()

    def configure(self, config: Config) -> None:
        """Use this Config from now on."""
        with self._lock:
            self._config = config

    @property
    def config(self) -> Config:
        """The Config (loading config.yaml + .env on first use if nobody configured it)."""
        with self._lock:
            if self._config is None:
                self._config = load_config()
            return self._config

    def get(self, key: str, default: Any = None) -> Any:
        """Return <section>.<key> from config.yaml."""
        return self.config.get(f"{self.section}.{key}", default)

    def require(self, key: str) -> Any:
        """Return <section>.<key>, raising KeyError if missing."""
        return self.config.require(f"{self.section}.{key}")

    def secret(self, key: str) -> str:
        """Return the .env value whose variable name is stored at <section>.<key>."""
        return self.config.secret(f"{self.section}.{key}")

    def path(self, key: str):
        """Return <section>.<key> as an absolute path under the project root."""
        return self.config.path(f"{self.section}.{key}")


# ------------------------------------------------------------- error state
class ErrorState:
    """Per-thread record of why the most recent call failed."""

    def __init__(self) -> None:
        """Create empty thread-local storage."""
        self._local = threading.local()

    def clear(self) -> None:
        """Forget the last error on this thread."""
        self._local.error = None

    def record(self, message: str) -> None:
        """Remember a human-readable failure reason on this thread."""
        self._local.error = message

    def last(self) -> str | None:
        """Return the reason recorded by the last call on this thread (None = success)."""
        return getattr(self._local, "error", None)


def safe_api(
    service: str,
    errors: ErrorState,
    classify: Callable[[Exception], str | None],
    default: Callable[[], Any] = lambda: None,
) -> Callable:
    """
    Decorator factory used by every Phase 4 function.

    The wrapped function never raises: `classify(exc)` turns known errors
    (bad token, rate limit, no device...) into a clear message; anything else
    is logged with a traceback. Either way the message is recorded in
    `errors` and `default()` is returned.
    """

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            errors.clear()
            try:
                return func(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 — JARVIS must never crash on a skill call
                try:
                    message = classify(exc)
                except Exception:
                    message = None
                if message:
                    logger.warning("{} {}: {}", service, func.__name__, message)
                else:
                    message = f"{service} error: {exc}"
                    logger.exception("{}.{} failed: {}", service, func.__name__, exc)
                errors.record(message)
                return default()

        return wrapper

    return decorator


def call_capturing_error(func: Callable[..., Any], errors: ErrorState, *args: Any, **kwargs: Any) -> tuple[Any, str | None]:
    """
    Run func and read the recorded error IN THE SAME THREAD.

    ErrorState is per-thread, so `await asyncio.to_thread(func)` followed by
    `errors.last()` on the event loop thread would always see None. Use
    `await asyncio.to_thread(call_capturing_error, func, errors)` instead.
    """
    result = func(*args, **kwargs)
    return result, errors.last()


# ------------------------------------------------------------ tool wrapping
@dataclass(frozen=True)
class FunctionSpec:
    """Describes one function for the LLM and the dispatcher."""

    name: str
    func: Callable[..., Any]
    description: str
    params: dict[str, dict[str, Any]] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    writes: bool = False


def p(kind: str, description: str, **extra: Any) -> dict[str, Any]:
    """Shorthand for a JSON-schema property ({"type": kind, "description": ...})."""
    return {"type": kind, "description": description, **extra}


def coerce(value: Any, schema: dict[str, Any]) -> Any:
    """Coerce an LLM argument to its schema type ("10" -> 10, ["a"] stays a list, "a,b" -> ["a","b"])."""
    kind = schema.get("type")
    try:
        if kind == "integer" and not isinstance(value, bool):
            return int(float(value))
        if kind == "number" and not isinstance(value, bool):
            return float(value)
        if kind == "boolean" and isinstance(value, str):
            return value.strip().lower() in ("true", "yes", "1")
        if kind == "array" and isinstance(value, str):
            return [v.strip() for v in value.split(",") if v.strip()]
        if kind == "string" and value is not None and not isinstance(value, str):
            return str(value)
    except (TypeError, ValueError):
        pass
    return value


def invoke(spec: FunctionSpec, arguments: dict[str, Any], errors: ErrorState, service: str) -> dict[str, Any]:
    """
    Run one function synchronously (in a worker thread) and wrap its outcome.

    Unknown or empty arguments are dropped, types are coerced. Returns
    {"ok", "service", "result", "error"}.
    """
    accepted = set(inspect.signature(spec.func).parameters)
    kwargs = {
        key: coerce(value, spec.params.get(key, {}))
        for key, value in (arguments or {}).items()
        if key in accepted and value is not None and not (isinstance(value, str) and not value.strip())
    }
    errors.clear()
    result = spec.func(**kwargs)
    error = errors.last()
    return {"ok": error is None, "service": service, "result": result, "error": error}


def build_tools(
    specs: list[FunctionSpec],
    errors: ErrorState,
    service: str,
    on_write: Callable[[], None] | None = None,
) -> list[Tool]:
    """Turn FunctionSpecs into Tools whose handlers run the blocking call in a thread."""

    def make_handler(spec: FunctionSpec) -> Callable[..., Awaitable[dict[str, Any]]]:
        """Build the async handler for one spec."""

        async def handler(**arguments: Any) -> dict[str, Any]:
            """Execute the function off the event loop and return its wrapped outcome."""
            outcome = await asyncio.to_thread(invoke, spec, arguments, errors, service)
            if spec.writes and outcome.get("ok") and on_write is not None:
                on_write()
            return outcome

        return handler

    return [
        Tool(
            name=spec.name,
            description=spec.description,
            parameters={"type": "object", "properties": dict(spec.params), "required": list(spec.required)},
            handler=make_handler(spec),
            writes=spec.writes,
            account_param=None,
            meta={"service": service},
        )
        for spec in specs
    ]


# ------------------------------------------------------------ prompt hooks
class CachedHook:
    """
    Status text for Skill.prompt_hook(), refreshed in the background.

    `producer` is a blocking function returning the text (or None for
    "nothing to say"); it runs in a worker thread at most once per `ttl`
    seconds and concurrent turns share the same refresh. The registry's
    time box (tools.prompt_hook_timeout_seconds) means it never blocks a reply.
    """

    def __init__(self, producer: Callable[[], str | None], ttl_seconds: Callable[[], float]) -> None:
        """Store the producer and a callable returning the cache lifetime."""
        self._producer = producer
        self._ttl = ttl_seconds
        self._text: str | None = None
        self._at = 0.0
        self._task: asyncio.Task | None = None

    def invalidate(self) -> None:
        """Force a refresh on the next call (e.g. after a write)."""
        self._at = 0.0

    async def _refresh(self) -> str | None:
        """Run the producer in a thread and cache the result."""
        text = await asyncio.to_thread(self._producer)
        self._text, self._at = text, time.monotonic()
        return text

    async def get(self) -> str | None:
        """Return cached text, refreshing it when older than the TTL."""
        if self._at and time.monotonic() - self._at < self._ttl():
            return self._text
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._refresh())
        if self._at:  # stale-while-revalidate: answer now with the old text, refresh in the background
            return self._text
        try:
            return await asyncio.shield(self._task)
        except Exception as exc:
            logger.debug("Prompt hook refresh failed: {}", exc)
            return self._text


# ----------------------------------------------------------- status table
def _safe_print(text: str) -> None:
    """Print, falling back to ASCII marks on consoles that can't show ✓/✗."""
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        print(text.replace("✓", "OK").replace("✗", "--"), flush=True)


def print_status_table(name: str, title: str, rows: list[tuple[str, bool, str]]) -> None:
    """
    Print a startup table like:

        [JARVIS] Phase 4 skills:
          Spotify      ✓ connected
          Slack        ✗ not configured (optional)

    name = the assistant name (jarvis.name); rows = [(label, ok, detail)].
    Also written to the log.
    """
    _safe_print(f"[{name}] {title}")
    for label, ok, detail in rows:
        _safe_print(f"  {label:<12} {'✓' if ok else '✗'} {detail}")
        logger.info("{} {}: {}", title.rstrip(":"), label, detail)
    sys.stdout.flush()

