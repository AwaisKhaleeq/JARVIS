"""
core/logger.py — centralized logging.

Every module logs through loguru's `logger`. This file configures it once:

  * console output (coloured, human readable)
  * logs/jarvis_YYYY-MM-DD.log  — everything (debug info, errors, tracebacks)
  * logs/actions_YYYY-MM-DD.log — one line per *action* JARVIS takes
                                  (replied, spoke, stored memory, sent Discord
                                  message, ...) written via `log_action()`

It also redirects the standard `logging` module (used by uvicorn, discord.py,
httpx, chromadb) into loguru so all output ends up in the same files.
"""

from __future__ import annotations

import logging
import re
import sys
from typing import Any

from loguru import logger

from core.config import Config


class _InterceptHandler(logging.Handler):
    """Forward records from Python's stdlib `logging` into loguru."""

    def emit(self, record: logging.LogRecord) -> None:
        """Re-emit a stdlib log record through loguru, preserving level and caller."""
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        frame, depth = logging.currentframe(), 2
        while frame and frame.f_code.co_filename == logging.__file__:
            frame = frame.f_back
            depth += 1
        logger.patch(lambda r: r.update(name=record.name)).opt(
            depth=depth, exception=record.exc_info
        ).log(level, record.getMessage())


# Secrets never reach a log file, whichever library tries to log them (spotipy logged every request's
# "Authorization: Bearer ..." header and its refresh token at DEBUG).
_SECRETS = [
    (re.compile(r"(Bearer|Basic)\s+[A-Za-z0-9\-._~+/=]{8,}"), r"\1 <redacted>"),
    (re.compile(r"""(['"]?(?:access_token|refresh_token|id_token|client_secret|api_key|apikey|password|token|secret)"""
                r"""['"]?\s*[:=]\s*['"]?)[^'"&\s,}]{6,}""", re.IGNORECASE), r"\1<redacted>"),
    (re.compile(r"([?&](?:key|access_token|token|api_key)=)[^&\s'\"]+", re.IGNORECASE), r"\1<redacted>"),
    (re.compile(r"\b(AIza[0-9A-Za-z_\-]{20,}|ghp_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,}|xox[abprs]-[0-9A-Za-z\-]{10,}"
                r"|sk-[0-9A-Za-z_\-]{20,}|gsk_[0-9A-Za-z]{20,}|ya29\.[0-9A-Za-z_\-.]{20,})"), "<redacted>"),
]


def redact(text: str) -> str:
    """Replace tokens, keys and passwords in `text` with <redacted>."""
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


def _redact_record(record: dict[str, Any]) -> None:
    """loguru patcher: scrub every log message before any sink sees it."""
    message = record["message"]
    if any(k in message for k in ("Bearer", "Basic", "token", "secret", "key", "AIza", "ghp_", "xox", "sk-",
                                  "gsk_", "ya29", "password", "Token", "Secret", "Key", "Password")):
        record["message"] = redact(message)


def setup_logging(config: Config) -> None:
    """
    Configure loguru sinks based on the `logging:` and `paths:` sections.

    Safe to call more than once (existing sinks are removed first).
    """
    logs_dir = config.path("paths.logs_dir")
    logs_dir.mkdir(parents=True, exist_ok=True)

    level = str(config.get("logging.level", "INFO")).upper()
    rotation = config.get("logging.rotation")
    retention = config.get("logging.retention")

    logger.remove()
    logger.configure(patcher=_redact_record)
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252: Urdu/emoji would break logging
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    logger.add(
        sys.stderr,
        level=level,
        format="<green>{time:HH:mm:ss}</green> | <level>{level: <8}</level> | "
        "<cyan>{name}</cyan> - <level>{message}</level>",
        enqueue=True,
    )
    logger.add(
        logs_dir / str(config.get("logging.app_log_name")),
        level="DEBUG",
        rotation=rotation,
        retention=retention,
        encoding="utf-8",
        enqueue=True,
        backtrace=True,
        diagnose=False,
    )
    logger.add(
        logs_dir / str(config.get("logging.action_log_name")),
        level="INFO",
        rotation=rotation,
        retention=retention,
        encoding="utf-8",
        enqueue=True,
        filter=lambda record: record["extra"].get("action") is True,
        format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {extra[category]: <10} | {message} | {extra[details]}",
    )

    # Route stdlib logging (uvicorn, discord.py, httpx, chromadb...) into loguru.
    # INFO, not 0: at 0 every library's DEBUG chatter (HTTP headers, request URLs) went to the log file.
    # JARVIS's own debug lines use loguru directly and are unaffected.
    logging.basicConfig(handlers=[_InterceptHandler()], level=logging.INFO, force=True)
    for noisy in ("uvicorn", "uvicorn.error", "uvicorn.access", "discord", "fastapi"):
        std_logger = logging.getLogger(noisy)
        std_logger.handlers = [_InterceptHandler()]
        std_logger.propagate = False
    # These libraries are extremely chatty at DEBUG level.
    # Some also log credentials at DEBUG: spotipy (Authorization headers, refresh tokens), googleapiclient
    # (full request URLs), oauthlib.
    for chatty in ("httpx", "httpx2", "httpcore", "httpcore2", "huggingface_hub", "chromadb", "discord.gateway",
                   "discord.http", "discord.client", "faster_whisper", "urllib3", "asyncio", "websockets", "spotipy",
                   "googleapiclient", "google_auth_httplib2", "google.auth", "oauthlib", "requests_oauthlib",
                   "openai", "PIL"):
        logging.getLogger(chatty).setLevel(logging.WARNING)
    # HTTP/3 stack used by caldav 3.x (niquests): "keepalive timeout" warnings whenever
    # Apple closes an idle connection are harmless — only show real errors.
    # Discord voice receive: per-packet RTCP notices and "1 packets were lost" (20 ms of network
    # jitter, inaudible and harmless) would flood the console during calls.
    # comtypes (Windows audio/COM, used by the headset check) logs every object release at DEBUG
    # from inside garbage collection; when that lands while a log line is being written, loguru
    # refuses the re-entrant call and prints a "Logging error ... deadlock avoided" block each time.
    for quiet in ("quic", "qh3", "niquests", "urllib3_future", "discord.ext.voice_recv", "comtypes", "pycaw"):
        logging.getLogger(quiet).setLevel(logging.ERROR)

    logging.getLogger("discord.ext.voice_recv.reader").addFilter(_PacketErrorSummary())
    # iCloud CalDAV advertises HTTP/3 it can't serve; urllib3-future retries over HTTP/2 at once (harmless).
    logging.getLogger("urllib3.connectionpool").addFilter(lambda r: "MustDowngradeError" not in r.getMessage())
    # The HUD: uvicorn logs every WebSocket frame at DEBUG (the mic level ~8 times a second) and
    # every 2-second /api/hud poll at INFO, which buried the log file. Keep connects and errors.
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)
    logging.getLogger("uvicorn.access").addFilter(
        lambda record: "/api/hud" not in record.getMessage() and "/hud.js" not in record.getMessage())
    logger.info("Logging initialised -> {}", logs_dir)


class _PacketErrorSummary(logging.Filter):
    """
    Discord voice receive logs "CryptoError decoding packet data" for every 20 ms packet it can't
    decrypt (it drops the packet and carries on; speech still gets through). Hundreds per call
    flooded the console, so they're counted and summarised at most once a minute instead.
    """

    def __init__(self) -> None:
        super().__init__()
        self.count = 0
        self.last = 0.0

    def filter(self, record: logging.LogRecord) -> bool:
        """Swallow the per-packet line; let a periodic summary through."""
        if "CryptoError" not in record.getMessage():
            return True
        import time

        self.count += 1
        now = time.monotonic()
        if now - self.last < 60:
            return False
        record.msg, record.args = ("Discord call: %d voice packet(s) couldn't be decrypted and were dropped "
                                   "(the rest of the audio is fine)", (self.count,))
        record.levelno, record.levelname = logging.WARNING, "WARNING"
        self.count, self.last = 0, now
        return True


def log_action(category: str, description: str, **details: Any) -> None:
    """
    Record one action JARVIS has taken in the dedicated actions log.

    Example: log_action("discord", "Sent proactive message", urgent=True)
    The entry also appears in the main log and console.
    """
    detail_text = ", ".join(f"{k}={v!r}" for k, v in details.items()) if details else "-"
    logger.bind(action=True, category=category, details=detail_text).opt(depth=1).info(description)
