"""
core/llm.py — the brain's model fallback chain ("ladder").

Every request tries the rungs in order and skips any that are resting:

  1. the model in `groq:` (today gemini-3.5-flash-lite — `python main.py brain` changes it)
  2. the rungs in `brain_fallback.chain` (other Gemini models have separate quotas;
     Groq / OpenRouter rungs are used only when their key is in .env)

A failing rung is rested for a time that depends on WHY it failed
(brain_fallback.cooldowns): a quota or "busy" (429/503) recovers in minutes, a
missing model or bad key (404/401/403) doesn't recover by itself, so those rest
for hours. A bad request (400) is our fault, not the provider's: it is raised
straight away instead of walking the whole ladder into the same wall.

Requests use a short timeout and no SDK retries — moving to a healthy rung is
faster than retrying a sick one (a 503 used to cost 60 s+ per reply).
The brain (async, streamed) and Gemini speech-to-text (sync, audio-capable rungs
only) share one ladder, so a model that is down for one is skipped by both.
"""

from __future__ import annotations

import contextvars
import copy
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

from loguru import logger

from core.config import Config

# True while the brain handles a request that needs the stronger model (brain_fallback.strong).
# Set per request by core/brain.py; each asyncio task / thread has its own value.
STRONG: contextvars.ContextVar[bool] = contextvars.ContextVar("jarvis_strong_model", default=False)


@dataclass
class Rung:
    """One provider + model to try."""

    label: str
    base_url: str
    model: str
    key_env: str
    key: str
    vision: bool = False  # reads images (screenshots): every Gemini model, plus chain entries marked vision: true

    @property
    def is_gemini(self) -> bool:
        """Gemini endpoints accept audio input and need extra_content (thought signatures) echoed back."""
        return "generativelanguage.googleapis.com" in self.base_url


class Ladder:
    """Tries rungs in order; rests failing ones; shared by the brain and speech-to-text."""

    def __init__(self, config: Config) -> None:
        """Build the rungs from `groq:` (first) and brain_fallback.chain; rungs without a key are skipped."""
        self.config = config
        self._rest_until: dict[str, float] = {}
        self._lock = threading.Lock()
        self._clients: dict[tuple[str, str, bool], Any] = {}
        self.rungs: list[Rung] = []
        presets = config.get("llm_presets") or {}
        # Backup Gemini keys (brain_fallback.gemini_key_envs): every Gemini rung that uses the first
        # key is tried with each key in turn (model by model), so a rate-limited key hands over to
        # the next one before a weaker model is used. Empty / missing variables are skipped.
        gemini_keys = [str(k) for k in (config.get("brain_fallback.gemini_key_envs") or []) if str(k)]

        def add_one(label: str, base_url: str, model: str, key_env: str, vision: bool = False) -> None:
            key = _env(key_env)  # .env is loaded into the environment by core.config
            if not (base_url and model and key_env and key):
                return
            if any(r.base_url == base_url and r.model == model and r.key_env == key_env for r in self.rungs):
                return
            vision = vision or "generativelanguage.googleapis.com" in base_url
            self.rungs.append(Rung(label, str(base_url), str(model), str(key_env), key, vision))

        def add(label: str, base_url: str, model: str, key_env: str, vision: bool = False) -> None:
            if gemini_keys and key_env == gemini_keys[0] and "generativelanguage.googleapis.com" in base_url:
                for n, env in enumerate(gemini_keys):
                    add_one(label if n == 0 else f"{label} key{n + 1}", base_url, model, env)
            else:
                add_one(label, base_url, model, key_env, vision)

        add("primary", str(config.get("groq.base_url") or ""), str(config.get("groq.model") or ""),
            str(config.get("groq.api_key_env") or ""))
        if config.get("brain_fallback.enabled", True):
            for item in config.get("brain_fallback.chain") or []:
                preset = presets.get(str(item.get("preset", ""))) or {}
                add(str(item.get("preset", "custom")),
                    str(item.get("base_url") or preset.get("base_url") or ""),
                    str(item.get("model") or preset.get("model") or ""),
                    str(item.get("api_key_env") or preset.get("api_key_env") or ""),
                    bool(item.get("vision", False)))

        # The stronger model (brain_fallback.strong): its preferred keys first, then the other Gemini keys.
        self.strong_rungs: list[Rung] = []
        strong = config.get("brain_fallback.strong") or {}
        if strong.get("model"):
            base = str(strong.get("base_url") or (presets.get("gemini") or {}).get("base_url") or "")
            preferred = [str(k) for k in (strong.get("key_envs") or [])]
            for env in preferred + [k for k in gemini_keys if k not in preferred]:
                key = _env(env)
                if base and key and all(r.key_env != env for r in self.strong_rungs):
                    self.strong_rungs.append(Rung(f"strong {env}", base, str(strong["model"]), env, key, True))

    def wants_strong(self, text: str) -> bool:
        """Does this request need the stronger model? (asked for it, a heavy task, or a long message)"""
        strong = self.config.get("brain_fallback.strong") or {}
        if not self.strong_rungs or not strong.get("enabled", True):
            return False
        low = (text or "").lower()
        if len(low) >= int(strong.get("auto_min_chars", 600)):
            return True
        return any(re.search(rf"\b{re.escape(str(p).lower())}\b", low) for p in (strong.get("triggers") or []))

    # ------------------------------------------------------------ state
    @property
    def connected(self) -> bool:
        """True if at least one rung has a key."""
        return bool(self.rungs)

    def _id(self, rung: Rung) -> str:
        """Stable id for cooldown bookkeeping (per key: one key's quota says nothing about another's)."""
        return f"{rung.base_url}|{rung.model}|{rung.key_env}"

    def available(self, require_audio: bool = False, require_vision: bool = False) -> list[Rung]:
        """
        Rungs to try now, in order (resting ones are skipped; if all rest, the soonest to recover).
        require_audio: Gemini only (speech); require_vision: models that read images (screenshots).
        """
        now = time.monotonic()
        pool = (self.strong_rungs + self.rungs) if STRONG.get() else self.rungs
        rungs = [r for r in pool if (r.is_gemini or not require_audio) and (r.vision or not require_vision)]
        with self._lock:
            ready = [r for r in rungs if self._rest_until.get(self._id(r), 0) <= now]
            if ready or not rungs:
                return ready
            return [min(rungs, key=lambda r: self._rest_until.get(self._id(r), 0))]

    def current(self) -> Rung | None:
        """The rung the next request will try first."""
        ready = self.available()
        return ready[0] if ready else None

    def _rest(self, rung: Rung, exc: Exception) -> bool:
        """Rest a rung according to why it failed. False = don't fail over (a request error of ours)."""
        text = str(exc)
        status = getattr(exc, "status_code", None)
        cooldowns = self.config.get("brain_fallback.cooldowns") or {}
        if status == 429 or "RESOURCE_EXHAUSTED" in text or "rate limit" in text.lower():
            match = re.search(r"retry in ([\d.]+)\s*s", text, re.I) or re.search(r"retryDelay'?:\s*'?([\d.]+)s", text)
            per_day = "PerDay" in text or "per day" in text.lower()
            seconds = float(match.group(1)) + 1 if match and not per_day else float(cooldowns.get("rate_limit", 300))
            reason = "daily quota used up" if per_day else "rate limited"
        elif status in (404,) or "not found" in text.lower() or "no longer available" in text.lower():
            seconds, reason = float(cooldowns.get("not_found", 21600)), "model not available to this key"
        elif status in (401, 403) or "api key" in text.lower() or "permission" in text.lower():
            seconds, reason = float(cooldowns.get("auth", 21600)), "key rejected"
        elif status in (500, 502, 503, 504) or status is None:
            seconds, reason = float(cooldowns.get("unavailable", 600)), "busy or unreachable"
        else:
            return False  # 400 etc.: the request itself is wrong; another model won't fix it
        # Overloaded / unreachable is the MODEL (Google's capacity), not the key: rest it on every key.
        # Quota, auth and not-found are per key: only this key's rung rests.
        same_model = reason == "busy or unreachable"
        with self._lock:
            for other in self.rungs + self.strong_rungs:
                if other is rung or (same_model and other.base_url == rung.base_url and other.model == rung.model):
                    self._rest_until[self._id(other)] = time.monotonic() + seconds
        logger.warning("Brain: {} ({}) {} — resting it {:.0f}s; trying the next model",
                       rung.model, rung.label, reason, seconds)
        return True

    def _healthy(self, rung: Rung) -> None:
        """A rung answered: clear any rest."""
        with self._lock:
            self._rest_until.pop(self._id(rung), None)

    # ---------------------------------------------------------- clients
    def _client(self, rung: Rung, sync: bool, timeout: float) -> Any:
        """One SDK client per rung (no SDK retries: the ladder is the retry)."""
        key = (rung.base_url, rung.key, sync)
        if key not in self._clients:
            from openai import AsyncOpenAI, OpenAI

            cls = OpenAI if sync else AsyncOpenAI
            self._clients[key] = cls(api_key=rung.key, base_url=rung.base_url, timeout=timeout, max_retries=0)
        return self._clients[key]

    @staticmethod
    def _for_rung(rung: Rung, kwargs: dict[str, Any]) -> dict[str, Any]:
        """Non-Gemini providers may reject Gemini's extra_content on earlier tool calls: strip it."""
        if rung.is_gemini or "messages" not in kwargs:
            return kwargs
        out = dict(kwargs)
        messages = copy.deepcopy(kwargs["messages"])
        for message in messages:
            for call in message.get("tool_calls") or []:
                call.pop("extra_content", None)
        out["messages"] = messages
        return out

    # ---------------------------------------------------------- requests
    async def acreate(self, **kwargs: Any) -> tuple[Any, Rung]:
        """chat.completions.create on the first healthy rung (async; streams too). Raises if all fail."""
        timeout = float(self.config.get("brain_fallback.request_timeout_seconds", 10))
        last: Exception | None = None
        strong = self.config.get("brain_fallback.strong") or {}
        overloaded: set[str] = set()  # models that were busy / timed out in this request: other keys won't help
        for rung in self.available():
            if rung.model in overloaded:
                continue
            args = self._for_rung(rung, kwargs)
            wait = timeout
            if rung in self.strong_rungs:
                # A thinking model: the first words can take far longer, and its thinking uses the token budget.
                wait = float(strong.get("timeout_seconds", 90))
                if "max_tokens" in args:
                    args = {**args, "max_tokens": max(int(args["max_tokens"]), int(strong.get("max_tokens", 8000)))}
            try:
                result = await self._client(rung, False, timeout).chat.completions.create(
                    model=rung.model, timeout=wait, **args)
                self._healthy(rung)
                return result, rung
            except Exception as exc:
                last = exc
                if not self._rest(rung, exc):
                    raise
                status = getattr(exc, "status_code", None)
                if status in (500, 502, 503, 504) or (status is None and "rate" not in str(exc).lower()):
                    overloaded.add(rung.model)
        raise last or RuntimeError("No brain model is configured")

    def create_sync(self, require_audio: bool = False, timeout: float | None = None,
                    max_rungs: int | None = None, rest_on_timeout: bool = True, require_vision: bool = False,
                    **kwargs: Any) -> tuple[Any, Rung]:
        """
        Blocking version for threads (speech-to-text, screen search). `require_audio` keeps to
        Gemini rungs; `max_rungs` caps how many are tried. `rest_on_timeout=False`: a heavy request
        (audio, a screenshot) that times out moves on to the next model WITHOUT resting this one;
        resting it would bench the brain's main model for everyone over one slow upload.
        """
        timeout = float(timeout or self.config.get("brain_fallback.request_timeout_seconds", 10))
        last: Exception | None = None
        tried: list[str] = []      # models tried (max_rungs counts models, not keys)
        slow: set[str] = set()     # models that timed out: other keys won't make them faster
        for rung in self.available(require_audio=require_audio, require_vision=require_vision):
            if rung.model in slow:
                continue
            if rung.model not in tried:
                if max_rungs is not None and len(tried) >= max_rungs:
                    break
                tried.append(rung.model)
            try:
                # The timeout goes on the request: clients are cached per model, so a timeout fixed
                # at client creation was silently shared by speech-to-text (6 s) and screen search.
                result = self._client(rung, True, timeout).chat.completions.create(
                    model=rung.model, timeout=timeout, **self._for_rung(rung, kwargs))
                self._healthy(rung)
                return result, rung
            except Exception as exc:
                last = exc
                timed_out = "timed out" in str(exc).lower() or type(exc).__name__ in ("APITimeoutError", "ReadTimeout")
                if timed_out and not rest_on_timeout:
                    logger.info("{} was slow for this request ({}); trying the next model", rung.model, type(exc).__name__)
                    slow.add(rung.model)
                    continue
                if not self._rest(rung, exc):
                    raise
        raise last or RuntimeError("No audio-capable model is configured")

    def status(self) -> dict[str, Any]:
        """Rungs, which are resting and for how long (for /status and the logs)."""
        now = time.monotonic()
        with self._lock:
            return {"rungs": [{"label": r.label, "model": r.model, "key": r.key_env,
                               "resting_seconds": max(0, round(self._rest_until.get(self._id(r), 0) - now))}
                              for r in self.rungs + self.strong_rungs]}


def _env(name: str) -> str:
    """Read a secret from the environment (.env is loaded by core.config)."""
    import os

    return os.environ.get(name, "").strip()


_LADDERS: dict[int, Ladder] = {}


def get_ladder(config: Config) -> Ladder:
    """The shared ladder for this config (brain and speech-to-text see the same cooldowns)."""
    if id(config) not in _LADDERS:
        _LADDERS[id(config)] = Ladder(config)
    return _LADDERS[id(config)]
