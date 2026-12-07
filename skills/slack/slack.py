"""
skills/slack/slack.py — Slack messages, DMs, search and files via slack-sdk (OPTIONAL skill).

Two tokens from .env (variable names in config.yaml `slack:`):
  * SLACK_BOT_TOKEN  (xoxb-...) posting messages/DMs/files as the JARVIS bot,
                     reading channels the bot was invited to
  * SLACK_USER_TOKEN (xoxp-...) reading as YOU: your channels and DMs, message
                     search, unread counts (Slack only offers these to user tokens)
Either token alone works for the features it supports; each function says
clearly which token it needs. With neither set, every function returns an
empty result with "Slack not configured" — never an error.

Channel names may be given with or without "#" (or as a channel id).
Every function is wrapped by @safe_api: Slack API errors (missing scope,
not in channel, invalid auth, rate limits) and network errors are logged,
recorded for the LLM, and an empty result is returned.
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from core.logger import log_action
from skills._common import ConfigHolder, ErrorState, safe_api

CFG = ConfigHolder("slack")
ERRORS = ErrorState()
SERVICE = "Slack"
_ID_RE = re.compile(r"^[CGD][A-Z0-9]{6,}$")
_cache_lock = threading.Lock()
_channel_cache: dict[str, Any] = {"at": 0.0, "by_name": {}}
_user_cache: dict[str, Any] = {"at": 0.0, "users": []}
_CACHE_SECONDS = 300


# ------------------------------------------------------------------ auth
def msg(key: str, **values: Any) -> str:
    """Render messages.<key> from config.yaml."""
    template = CFG.config.message(key)
    try:
        return template.format(**values)
    except (KeyError, IndexError):
        return template


def bot_token() -> str:
    """SLACK_BOT_TOKEN ('' if unset)."""
    return CFG.secret("bot_token_env")


def user_token() -> str:
    """SLACK_USER_TOKEN ('' if unset)."""
    return CFG.secret("user_token_env")


def is_configured() -> bool:
    """True if at least one Slack token is set."""
    return bool(bot_token() or user_token())


def _client(kind: str) -> Any | None:
    """
    Return a WebClient for "bot", "user", "read" (user if available, else bot)
    or "write" (bot if available, else user). Records why and returns None if
    the needed token is missing.
    """
    from slack_sdk import WebClient
    from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler

    if not is_configured():
        ERRORS.record(msg("slack_not_configured"))
        return None
    order = {"bot": [bot_token()], "user": [user_token()],
             "read": [user_token(), bot_token()], "write": [bot_token(), user_token()]}[kind]
    token = next((t for t in order if t), "")
    if not token:
        ERRORS.record(msg("slack_needs_user_token" if kind == "user" else "slack_needs_bot_token"))
        return None
    client = WebClient(token=token, timeout=int(CFG.get("timeout_seconds", 20)))
    client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=1))
    return client


def _classify(exc: Exception) -> str | None:
    """Map slack-sdk exceptions to clear messages."""
    from slack_sdk.errors import SlackApiError, SlackClientError

    if isinstance(exc, SlackApiError):
        response = exc.response
        code = response.get("error", "") if response is not None else ""
        if code == "ratelimited":
            retry = response.headers.get("Retry-After", "a few") if response is not None else "a few"
            return msg("service_rate_limited", service=SERVICE, seconds=retry)
        if code in ("invalid_auth", "not_authed", "token_revoked", "account_inactive"):
            return msg("slack_error", error=f"{code} — check the tokens in .env")
        if code == "missing_scope":
            needed = response.get("needed", "?") if response is not None else "?"
            return msg("slack_error", error=f"the Slack app is missing the '{needed}' scope; add it and reinstall")
        return msg("slack_error", error=code or str(exc))
    if isinstance(exc, (SlackClientError, OSError)):
        return msg("service_unreachable", service=SERVICE, error=exc)
    return None


def _api(default: Any = None):
    """Shorthand for this module's safe_api decorator."""
    return safe_api(SERVICE, ERRORS, _classify, default if callable(default) else (lambda: default))


# --------------------------------------------------------------- helpers
def _limit(n: int | None) -> int:
    """Clamp a result count (default slack.max_results)."""
    return max(1, min(200, int(n or CFG.get("max_results", 10))))


def _ts_iso(ts: str | float | None) -> str | None:
    """Slack timestamp -> local ISO time."""
    try:
        return datetime.fromtimestamp(float(ts)).astimezone().isoformat(timespec="minutes")
    except (TypeError, ValueError):
        return None


def _paginate(method: Any, key: str, limit: int, **kwargs: Any) -> list[dict[str, Any]]:
    """Collect up to `limit` items across cursor pages of a Slack list method."""
    items: list[dict[str, Any]] = []
    cursor = None
    while len(items) < limit:
        response = method(cursor=cursor, limit=min(200, max(20, limit)), **kwargs)
        items.extend(response.get(key, []) or [])
        cursor = (response.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break
    return items[:limit]


def _users(client: Any) -> list[dict[str, Any]]:
    """All workspace users (cached), as {id, name, real_name, display_name, email}."""
    with _cache_lock:
        if _user_cache["users"] and time.monotonic() - _user_cache["at"] < _CACHE_SECONDS:
            return list(_user_cache["users"])
    users = []
    for m in _paginate(client.users_list, "members", 5000):
        if m.get("deleted"):
            continue
        profile = m.get("profile") or {}
        users.append({"id": m.get("id"), "name": m.get("name"), "real_name": profile.get("real_name") or m.get("real_name"),
                      "display_name": profile.get("display_name"), "email": profile.get("email"),
                      "is_bot": m.get("is_bot", False), "title": profile.get("title"), "tz": m.get("tz")})
    with _cache_lock:
        _user_cache.update(at=time.monotonic(), users=users)
    return users


def _user_name(client: Any, user_id: str | None) -> str:
    """Readable name for a user id (falls back to the id)."""
    if not user_id:
        return "unknown"
    for u in _users(client):
        if u["id"] == user_id:
            return u["display_name"] or u["real_name"] or u["name"] or user_id
    return user_id


def _find_user(client: Any, username_or_email: str) -> dict[str, Any] | None:
    """Find a user by email, @handle, display name or real name (exact first, then partial)."""
    wanted = str(username_or_email).strip().lstrip("@").lower()
    users = _users(client)
    for field in ("email", "name", "display_name", "real_name"):
        for u in users:
            if str(u.get(field) or "").lower() == wanted:
                return u
    partial = [u for u in users if any(wanted in str(u.get(f) or "").lower()
                                       for f in ("name", "display_name", "real_name"))]
    return partial[0] if len(partial) == 1 else None


def _channel_id(client: Any, channel_name: str | None) -> str | None:
    """Resolve '#name', 'name' or an id to a channel id (cached). Records an error if unknown."""
    name = str(channel_name or CFG.get("default_channel") or "").strip().lstrip("#")
    if _ID_RE.match(name):
        return name
    with _cache_lock:
        fresh = time.monotonic() - _channel_cache["at"] < _CACHE_SECONDS
        if fresh and name.lower() in _channel_cache["by_name"]:
            return _channel_cache["by_name"][name.lower()]
    channels = _paginate(client.conversations_list, "channels", 2000,
                         types="public_channel,private_channel", exclude_archived=True)
    by_name = {str(c.get("name", "")).lower(): c.get("id") for c in channels}
    with _cache_lock:
        _channel_cache.update(at=time.monotonic(), by_name=by_name)
    if name.lower() in by_name:
        return by_name[name.lower()]
    ERRORS.record(msg("not_found", what="Channel", name=f"#{name}", service=SERVICE))
    return None


def _post(client: Any, channel_id: str, text: str) -> dict[str, Any]:
    """chat.postMessage, joining a public channel first if the bot isn't a member."""
    from slack_sdk.errors import SlackApiError

    try:
        return client.chat_postMessage(channel=channel_id, text=text).data
    except SlackApiError as exc:
        if exc.response is not None and exc.response.get("error") == "not_in_channel":
            client.conversations_join(channel=channel_id)
            return client.chat_postMessage(channel=channel_id, text=text).data
        raise


def _message(client: Any, m: dict[str, Any]) -> dict[str, Any]:
    """Compact message dict with a readable author name."""
    author = m.get("user") and _user_name(client, m.get("user")) or m.get("username") or \
        (m.get("bot_profile") or {}).get("name") or "bot"
    return {"user": author, "text": m.get("text", ""), "time": _ts_iso(m.get("ts")), "ts": m.get("ts"),
            "thread_replies": m.get("reply_count", 0), "files": [f.get("name") for f in m.get("files", []) or []]}


# ------------------------------------------------------------- public API
@_api(default=list)
def list_channels(max_results: int = 20) -> list[dict[str, Any]]:
    """
    Public channels you (user token) — or the bot — are a member of.

    Parameters:
        max_results: how many (default 20).

    Returns: list of {name, id, topic, purpose, members}. Empty on error / not configured.
    """
    client = _client("read")
    if client is None:
        return []
    channels = _paginate(client.users_conversations, "channels", _limit(max_results),
                         types="public_channel", exclude_archived=True)
    return [{"name": c.get("name"), "id": c.get("id"), "topic": (c.get("topic") or {}).get("value", ""),
             "purpose": (c.get("purpose") or {}).get("value", ""), "members": c.get("num_members")}
            for c in channels]


@_api(default=list)
def get_messages(channel_name: str, max_results: int = 10) -> list[dict[str, Any]]:
    """
    Recent messages in a channel, newest first.

    Parameters:
        channel_name: "#dev", "dev" or a channel id (default slack.default_channel).
        max_results:  how many (default 10).

    Returns: list of {user, text, time, ts, thread_replies, files}. Empty on error.
    """
    from slack_sdk.errors import SlackApiError

    client = _client("read")
    if client is None:
        return []
    channel = _channel_id(client, channel_name)
    if channel is None:
        return []
    try:
        history = client.conversations_history(channel=channel, limit=_limit(max_results))
    except SlackApiError as exc:
        if exc.response is not None and exc.response.get("error") == "not_in_channel":
            client.conversations_join(channel=channel)
            history = client.conversations_history(channel=channel, limit=_limit(max_results))
        else:
            raise
    return [_message(client, m) for m in history.get("messages", []) or []
            if m.get("subtype") not in ("channel_join", "channel_leave")]


@_api(default=None)
def send_message(channel_name: str, text: str) -> dict[str, Any] | None:
    """
    Post a message to a channel (as the JARVIS bot if a bot token is set).

    Parameters:
        channel_name: "#general", "general" or a channel id.
        text:         message text (Slack mrkdwn allowed).

    Returns: {"channel", "ts"} on success, None on error.
    """
    client = _client("write")
    if client is None:
        return None
    channel = _channel_id(client, channel_name)
    if channel is None:
        return None
    data = _post(client, channel, text)
    log_action("slack", "Sent message", channel=channel_name, chars=len(text))
    return {"channel": channel_name, "ts": data.get("ts")}


@_api(default=None)
def send_dm(username_or_email: str, text: str) -> dict[str, Any] | None:
    """
    Send a direct message to a person.

    Parameters:
        username_or_email: email, @handle, display name or real name.
        text:              message text.

    Returns: {"user", "channel", "ts"} on success, None on error.
    """
    client = _client("write")
    if client is None:
        return None
    user = _find_user(client, username_or_email)
    if user is None:
        ERRORS.record(msg("not_found", what="User", name=username_or_email, service=SERVICE))
        return None
    dm = client.conversations_open(users=[user["id"]])
    channel = (dm.get("channel") or {}).get("id")
    data = _post(client, channel, text)
    log_action("slack", "Sent DM", user=user.get("name"), chars=len(text))
    return {"user": user.get("real_name") or user.get("name"), "channel": channel, "ts": data.get("ts")}


@_api(default=list)
def search_messages(query: str, max_results: int = 10) -> list[dict[str, Any]]:
    """
    Search messages across the workspace (needs SLACK_USER_TOKEN with search:read).

    Parameters:
        query:       Slack search syntax allowed ("deploy in:#dev from:@ali").
        max_results: how many (default 10).

    Returns: list of {user, text, channel, time, link}. Empty on error.
    """
    client = _client("user")
    if client is None:
        return []
    response = client.search_messages(query=str(query), count=_limit(max_results), sort="timestamp")
    matches = ((response.get("messages") or {}).get("matches")) or []
    return [{"user": m.get("username") or _user_name(client, m.get("user")), "text": m.get("text", ""),
             "channel": (m.get("channel") or {}).get("name"), "time": _ts_iso(m.get("ts")),
             "link": m.get("permalink")} for m in matches]


@_api(default=None)
def upload_file(channel_name: str, file_path: str, title: str | None = None) -> dict[str, Any] | None:
    """
    Upload a local file to a channel.

    Parameters:
        channel_name: "#general", "general" or a channel id.
        file_path:    path of the file on this laptop.
        title:        optional title (default: the file name).

    Returns: {"file_id", "name", "channel"} on success, None on error.
    """
    path = Path(str(file_path)).expanduser()
    if not path.is_file():
        ERRORS.record(f"Local file not found: {path}")
        return None
    client = _client("write")
    if client is None:
        return None
    channel = _channel_id(client, channel_name)
    if channel is None:
        return None
    response = client.files_upload_v2(channel=channel, file=str(path), title=title or path.name)
    file_info = response.get("file") or ((response.get("files") or [{}])[0])
    log_action("slack", "Uploaded file", channel=channel_name, name=path.name)
    return {"file_id": file_info.get("id"), "name": path.name, "channel": channel_name}


@_api(default=None)
def get_user_info(username: str) -> dict[str, Any] | None:
    """
    Look up a Slack user by name, @handle or email.

    Parameters:
        username: email, @handle, display name or real name.

    Returns: {id, name, real_name, display_name, email, title, tz, is_bot}, or None if not found.
    """
    client = _client("read")
    if client is None:
        return None
    user = _find_user(client, username)
    if user is None:
        ERRORS.record(msg("not_found", what="User", name=username, service=SERVICE))
    return user


@_api(default=list)
def list_dms(max_results: int = 10) -> list[dict[str, Any]]:
    """
    Recent direct-message conversations (yours with a user token, the bot's otherwise).

    Parameters:
        max_results: how many (default 10).

    Returns: list of {with, channel_id, last_message, last_time}. Empty on error.
    """
    client = _client("read")
    if client is None:
        return []
    dms = _paginate(client.users_conversations, "channels", _limit(max_results), types="im")
    result = []
    for dm in dms:
        latest = (client.conversations_history(channel=dm["id"], limit=1).get("messages") or [{}])[0]
        result.append({"with": _user_name(client, dm.get("user")), "channel_id": dm.get("id"),
                       "last_message": latest.get("text", ""), "last_time": _ts_iso(latest.get("ts"))})
    result.sort(key=lambda d: d["last_time"] or "", reverse=True)
    return result


@_api(default=lambda: 0)
def get_unread_count() -> int:
    """
    Total unread messages across your channels and DMs (needs SLACK_USER_TOKEN).

    For each conversation (up to slack.unread_scan_limit) it compares your
    read marker with newer messages from other people.

    Returns: integer count (0 on error — the tool layer reports the error separately).
    """
    client = _client("user")
    if client is None:
        return 0
    me = client.auth_test().get("user_id")
    limit = int(CFG.get("unread_scan_limit", 40))
    conversations = _paginate(client.users_conversations, "channels", limit,
                              types="public_channel,private_channel,mpim,im", exclude_archived=True)
    total = 0
    for conv in conversations:
        info = (client.conversations_info(channel=conv["id"]).get("channel") or {})
        last_read = info.get("last_read") or "0"
        if info.get("unread_count") is not None:  # returned for DMs with user tokens
            total += int(info["unread_count"])
            continue
        newer = client.conversations_history(channel=conv["id"], oldest=last_read, limit=100)
        total += sum(1 for m in newer.get("messages", []) or []
                     if m.get("user") != me and m.get("subtype") not in ("channel_join", "channel_leave"))
    return total


@_api(default=None)
def whoami() -> dict[str, Any] | None:
    """Return {team, user, bot} for the configured token(s) (used for the startup status)."""
    client = _client("write")
    if client is None:
        return None
    data = client.auth_test()
    return {"team": data.get("team"), "user": data.get("user"), "bot": bool(data.get("bot_id"))}
