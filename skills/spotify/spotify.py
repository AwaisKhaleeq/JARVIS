"""
skills/spotify/spotify.py — Spotify playback and search via Spotipy.

Auth: OAuth2 Authorization Code flow (spotipy.SpotifyOAuth). The token is
cached in spotify.cache_path (token_spotify.json) and refreshed silently.
The FIRST login happens in scripts/spotify_login.py — JARVIS itself never
opens a browser or waits for console input; if there is no token, every
function returns an empty result with "run spotify_login.py".

Credentials: SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET / SPOTIFY_REDIRECT_URI
from .env (variable names in config.yaml `spotify:`).

Playback commands need Spotify **Premium** and an open Spotify app on some
device. If nothing is active, JARVIS uses spotify.default_device (or the
first available device) instead of failing.

Every function is wrapped by @safe_api: errors (no device, Premium needed,
token revoked, rate limited, network down) are logged, recorded for the LLM,
and an empty result is returned.
"""

from __future__ import annotations

import re
from typing import Any

from loguru import logger

from core.logger import log_action
from skills._common import ConfigHolder, ErrorState, safe_api

CFG = ConfigHolder("spotify")
ERRORS = ErrorState()
SERVICE = "Spotify"
_URI_RE = re.compile(r"(?:spotify:playlist:|open\.spotify\.com/playlist/)([A-Za-z0-9]+)")


# ------------------------------------------------------------------ auth
def msg(key: str, **values: Any) -> str:
    """Render messages.<key> from config.yaml."""
    template = CFG.config.message(key)
    try:
        return template.format(**values)
    except (KeyError, IndexError):
        return template


def is_configured() -> bool:
    """True if client id, secret and redirect URI are all present in .env."""
    return all(CFG.secret(k) for k in ("client_id_env", "client_secret_env", "redirect_uri_env"))


def make_oauth(open_browser: bool = False) -> Any:
    """Build the SpotifyOAuth manager using the token cache file from config.yaml."""
    from spotipy.cache_handler import CacheFileHandler
    from spotipy.oauth2 import SpotifyOAuth

    return SpotifyOAuth(
        client_id=CFG.secret("client_id_env"),
        client_secret=CFG.secret("client_secret_env"),
        redirect_uri=CFG.secret("redirect_uri_env"),
        scope=" ".join(CFG.get("scopes") or []),
        cache_handler=CacheFileHandler(cache_path=str(CFG.path("cache_path"))),
        open_browser=open_browser,
        requests_timeout=int(CFG.get("timeout_seconds", 15)),
    )


def get_client() -> Any | None:
    """
    Return an authenticated spotipy.Spotify client, or None (reason recorded).

    Uses only the cached token (refreshing it if expired). Never prompts.
    """
    import spotipy

    if not is_configured():
        ERRORS.record(msg("spotify_not_configured"))
        return None
    oauth = make_oauth(open_browser=False)
    try:
        token = oauth.validate_token(oauth.cache_handler.get_cached_token())
    except Exception as exc:
        logger.warning("Spotify token refresh failed: {}", exc)
        token = None
    if not token:
        ERRORS.record(msg("spotify_not_logged_in"))
        return None
    timeout = int(CFG.get("timeout_seconds", 15))
    return spotipy.Spotify(auth_manager=oauth, requests_timeout=timeout, retries=2, status_retries=1)


def _classify(exc: Exception) -> str | None:
    """Map Spotify/network exceptions to clear messages."""
    import requests
    from spotipy.exceptions import SpotifyException
    from spotipy.oauth2 import SpotifyOauthError

    if isinstance(exc, SpotifyOauthError):
        return msg("spotify_not_logged_in")
    if isinstance(exc, SpotifyException):
        reason = str(getattr(exc, "reason", "") or "").upper()
        status = getattr(exc, "http_status", None)
        if status == 401:
            return msg("spotify_not_logged_in")
        if status == 403 and ("PREMIUM" in reason or "premium" in str(exc).lower()):
            return msg("spotify_premium_required")
        if status == 404 and "DEVICE" in (reason + str(exc).upper()):
            return msg("spotify_no_device")
        if status == 429:
            retry = (getattr(exc, "headers", None) or {}).get("Retry-After", "a few")
            return msg("service_rate_limited", service=SERVICE, seconds=retry)
        return f"Spotify error {status}: {getattr(exc, 'msg', exc)}"
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return msg("service_unreachable", service=SERVICE, error=exc)
    return None


# ------------------------------------------- Spotify Free: control the desktop app
def _is_premium_error(exc: Exception) -> bool:
    """True if Spotify refused because the account isn't Premium (or there's no API device to control)."""
    from spotipy.exceptions import SpotifyException

    if not isinstance(exc, SpotifyException):
        return False
    text = (str(getattr(exc, "reason", "") or "") + str(exc)).upper()
    return getattr(exc, "http_status", None) in (403, 404) and ("PREMIUM" in text or "DEVICE" in text)


def _desktop_enabled() -> bool:
    """spotify.free_account_fallback: use the laptop's Spotify app when the Web API refuses."""
    return bool(CFG.get("free_account_fallback", True))


def _ensure_app() -> None:
    """Start the Spotify desktop app if it isn't running (media keys need it)."""
    try:
        from automation import apps

        if not apps.is_app_running("spotify"):
            apps.launch_app("spotify")
            import time

            time.sleep(float(CFG.get("app_start_wait_seconds", 4)))
    except Exception as exc:
        logger.debug("Could not start the Spotify app: {}", exc)


def _media_key(key: str) -> bool:
    """Press a Windows media key (playpause / nexttrack / prevtrack); Spotify reacts even unfocused."""
    try:
        import pyautogui

        _ensure_app()
        pyautogui.press(key)
        log_action("spotify", "Desktop app media key", key=key)
        return True
    except Exception as exc:
        logger.warning("Spotify media key failed: {}", exc)
        return False


def _open_in_app(uri: str) -> bool:
    """Open a spotify: URI in the desktop app (the track starts there)."""
    try:
        import os

        os.startfile(uri)  # noqa: S606 — opens the registered Spotify app
        log_action("spotify", "Opened in desktop app", uri=uri)
        return True
    except Exception as exc:
        logger.warning("Opening {} in Spotify failed: {}", uri, exc)
        return False


class _NoDevice(Exception):
    """No Spotify Connect device to send playback to."""


def _api(default: Any = None):
    """Shorthand for this module's safe_api decorator."""
    return safe_api(SERVICE, ERRORS, _classify, default if callable(default) else (lambda: default))


# --------------------------------------------------------------- helpers
def _fmt_ms(ms: int | None) -> str:
    """Milliseconds -> 'm:ss'."""
    if not ms:
        return "0:00"
    seconds = int(ms) // 1000
    return f"{seconds // 60}:{seconds % 60:02d}"


def _track(item: dict[str, Any] | None) -> dict[str, Any]:
    """Compact track dict from an API track object."""
    item = item or {}
    return {
        "name": item.get("name"),
        "artists": ", ".join(a.get("name", "") for a in item.get("artists", []) or []),
        "album": (item.get("album") or {}).get("name"),
        "uri": item.get("uri"),
        "duration": _fmt_ms(item.get("duration_ms")),
    }


def _device_id(sp: Any) -> str | None:
    """
    Pick the device to control: the active one, else spotify.default_device,
    else the first available. Records an error and returns None if none exist.
    """
    devices = (sp.devices() or {}).get("devices", []) or []
    active = next((d for d in devices if d.get("is_active")), None)
    if active:
        return active.get("id")
    wanted = str(CFG.get("default_device") or "").lower()
    if wanted:
        match = next((d for d in devices if wanted in str(d.get("name", "")).lower()), None)
        if match:
            return match.get("id")
    if devices:
        return devices[0].get("id")
    ERRORS.record(msg("spotify_no_device"))
    return None


def _market() -> str | None:
    """Search market from config ('from_token' = the account's country)."""
    return CFG.get("market") or None


def _first_track_uri(sp: Any, query: str) -> dict[str, Any] | None:
    """Search one track and return its compact dict (None + recorded error if nothing found)."""
    results = sp.search(q=query, type="track", limit=1, market=_market())
    items = ((results or {}).get("tracks") or {}).get("items") or []
    if not items:
        ERRORS.record(msg("not_found", what="Track", name=query, service=SERVICE))
        return None
    return _track(items[0])


# ------------------------------------------------------------- public API
@_api(default=None)
def get_current_track() -> dict[str, Any] | None:
    """
    Return what is playing now.

    Returns:
        {is_playing, name, artists, album, uri, progress ("1:23 / 3:45"), device,
        volume, shuffle, repeat} — or {"is_playing": False} when nothing is playing.
        None on error.
    """
    sp = get_client()
    if sp is None:
        return None
    playback = sp.current_playback(market=_market())
    if not playback or not playback.get("item"):
        return {"is_playing": False}
    item = playback["item"]
    track = _track(item) if item.get("type", "track") == "track" else {
        "name": item.get("name"), "artists": (item.get("show") or {}).get("name", ""), "album": None,
        "uri": item.get("uri"), "duration": _fmt_ms(item.get("duration_ms"))}
    device = playback.get("device") or {}
    return {
        "is_playing": bool(playback.get("is_playing")),
        **track,
        "progress": f"{_fmt_ms(playback.get('progress_ms'))} / {track['duration']}",
        "device": device.get("name"),
        "volume": device.get("volume_percent"),
        "shuffle": playback.get("shuffle_state"),
        "repeat": playback.get("repeat_state"),
    }


@_api(default=None)
def play(query: str | None = None) -> dict[str, Any] | None:
    """
    Resume playback, or search for a track and play it.

    Parameters:
        query: optional search text ("bohemian rhapsody queen"). None = resume.

    Returns: {"playing": track dict or "resumed", "device_id"} — None on error.
    """
    sp = get_client()
    if sp is None:
        return None
    track = _first_track_uri(sp, query) if query else None
    if query and track is None:
        return None
    try:
        device = _device_id(sp)
        if device is None:
            raise _NoDevice()
        if track:
            sp.start_playback(device_id=device, uris=[track["uri"]])
            log_action("spotify", "Playing track", track=track["name"], artists=track["artists"])
            return {"playing": track, "device_id": device}
        sp.start_playback(device_id=device)
        log_action("spotify", "Resumed playback")
        return {"playing": "resumed", "device_id": device}
    except Exception as exc:
        if not _desktop_enabled() or not (isinstance(exc, _NoDevice) or _is_premium_error(exc)):
            raise
        ERRORS.clear()
        if track:  # Spotify Free: open the song in the laptop app
            _ensure_app()
            ok = _open_in_app(track["uri"])
            return {"playing": track, "via": "desktop app", "note": msg("spotify_free_opened")} if ok else None
        return {"playing": "resumed", "via": "desktop app"} if _media_key("playpause") else None


@_api(default=False)
def pause() -> bool:
    """Pause playback. Returns True on success, False on error."""
    sp = get_client()
    if sp is None:
        return False
    try:
        sp.pause_playback()
    except Exception as exc:
        if not _desktop_enabled() or not _is_premium_error(exc):
            raise
        return _media_key("playpause")  # Spotify Free: control the laptop app
    log_action("spotify", "Paused")
    return True


@_api(default=False)
def next_track() -> bool:
    """Skip to the next track. Returns True on success, False on error."""
    sp = get_client()
    if sp is None:
        return False
    try:
        sp.next_track()
    except Exception as exc:
        if not _desktop_enabled() or not _is_premium_error(exc):
            raise
        return _media_key("nexttrack")  # Spotify Free: control the laptop app
    log_action("spotify", "Next track")
    return True


@_api(default=False)
def previous_track() -> bool:
    """Go back to the previous track. Returns True on success, False on error."""
    sp = get_client()
    if sp is None:
        return False
    try:
        sp.previous_track()
    except Exception as exc:
        if not _desktop_enabled() or not _is_premium_error(exc):
            raise
        return _media_key("prevtrack")  # Spotify Free: control the laptop app
    log_action("spotify", "Previous track")
    return True


@_api(default=False)
def set_volume(percent: int) -> bool:
    """
    Set the volume of the active device.

    Parameters:
        percent: 0–100 (values outside are clamped).

    Returns: True on success, False on error (some devices, e.g. phones, refuse remote volume).
    """
    sp = get_client()
    if sp is None:
        return False
    level = max(0, min(100, int(percent)))
    sp.volume(level, device_id=_device_id(sp))
    log_action("spotify", "Set volume", percent=level)
    return True


@_api(default=list)
def search_track(query: str, max_results: int = 5) -> list[dict[str, Any]]:
    """
    Search tracks.

    Parameters:
        query:       search text (title, artist, or both).
        max_results: 1–20 (default 5).

    Returns: list of {name, artists, album, uri, duration}. Empty on error.
    """
    sp = get_client()
    if sp is None:
        return []
    results = sp.search(q=query, type="track", limit=max(1, min(20, int(max_results))), market=_market())
    return [_track(t) for t in ((results or {}).get("tracks") or {}).get("items") or [] if t]


@_api(default=list)
def search_playlist(query: str, max_results: int = 5) -> list[dict[str, Any]]:
    """
    Search public playlists.

    Parameters:
        query:       e.g. "lo-fi", "focus", "workout".
        max_results: 1–20 (default 5).

    Returns: list of {name, owner, tracks, uri, description}. Empty on error.
    """
    sp = get_client()
    if sp is None:
        return []
    results = sp.search(q=query, type="playlist", limit=max(1, min(20, int(max_results))), market=_market())
    playlists = []
    # Spotify sometimes returns null entries in playlist search results; skip them.
    for item in ((results or {}).get("playlists") or {}).get("items") or []:
        if not item:
            continue
        playlists.append({
            "name": item.get("name"),
            "owner": (item.get("owner") or {}).get("display_name"),
            "tracks": (item.get("tracks") or item.get("items") or {}).get("total"),
            "uri": item.get("uri"),
            "description": re.sub(r"<[^>]+>", "", item.get("description") or "")[:150],
        })
    return playlists


@_api(default=None)
def play_playlist(playlist_name_or_uri: str) -> dict[str, Any] | None:
    """
    Play a playlist by URI/link, by name from your own playlists, or by the best search match.

    Parameters:
        playlist_name_or_uri: "spotify:playlist:...", an open.spotify.com link, or a name ("lo-fi").

    Returns: {"playlist": name, "uri", "device_id"} — None on error.
    """
    sp = get_client()
    if sp is None:
        return None
    text = str(playlist_name_or_uri).strip()
    match = _URI_RE.search(text)
    name, uri = text, None
    if match:
        uri = f"spotify:playlist:{match.group(1)}"
    else:
        wanted = text.lower()
        offset = 0
        while uri is None and offset < 200:  # your own playlists first (up to 200)
            page = sp.current_user_playlists(limit=50, offset=offset) or {}
            for item in page.get("items") or []:
                if item and wanted in str(item.get("name", "")).lower():
                    name, uri = item.get("name"), item.get("uri")
                    break
            if not page.get("next"):
                break
            offset += 50
        if uri is None:
            found = search_playlist(text, 1)
            if not found:
                ERRORS.record(msg("not_found", what="Playlist", name=text, service=SERVICE))
                return None
            name, uri = found[0]["name"], found[0]["uri"]
    device = _device_id(sp)
    if device is None:
        return None
    sp.start_playback(device_id=device, context_uri=uri)
    log_action("spotify", "Playing playlist", playlist=name)
    return {"playlist": name, "uri": uri, "device_id": device}


@_api(default=list)
def get_devices() -> list[dict[str, Any]]:
    """List Spotify devices: [{name, type, is_active, volume, id}]. Empty on error."""
    sp = get_client()
    if sp is None:
        return []
    return [{"name": d.get("name"), "type": d.get("type"), "is_active": d.get("is_active"),
             "volume": d.get("volume_percent"), "id": d.get("id")}
            for d in (sp.devices() or {}).get("devices", []) or []]


@_api(default=False)
def transfer_playback(device_name: str) -> bool:
    """
    Move playback to another device and keep playing.

    Parameters:
        device_name: full or partial device name, case-insensitive ("laptop", "iPhone").

    Returns: True on success, False if no such device or on error.
    """
    sp = get_client()
    if sp is None:
        return False
    wanted = str(device_name).lower()
    devices = (sp.devices() or {}).get("devices", []) or []
    target = next((d for d in devices if wanted in str(d.get("name", "")).lower()), None)
    if target is None:
        names = ", ".join(str(d.get("name")) for d in devices) or "none"
        ERRORS.record(msg("not_found", what="Device", name=device_name, service=SERVICE) + f" Available: {names}")
        return False
    sp.transfer_playback(device_id=target["id"], force_play=True)
    log_action("spotify", "Transferred playback", device=target.get("name"))
    return True


@_api(default=None)
def add_to_queue(query: str) -> dict[str, Any] | None:
    """
    Search a track and add it to the play queue.

    Parameters:
        query: search text.

    Returns: the queued track dict, or None on error.
    """
    sp = get_client()
    if sp is None:
        return None
    track = _first_track_uri(sp, query)
    if track is None:
        return None
    sp.add_to_queue(track["uri"], device_id=_device_id(sp))
    log_action("spotify", "Queued track", track=track["name"])
    return track


@_api(default=list)
def get_recently_played(max_results: int = 5) -> list[dict[str, Any]]:
    """
    Recently played tracks, newest first.

    Parameters:
        max_results: 1–50 (default 5).

    Returns: list of {name, artists, album, uri, duration, played_at}. Empty on error.
    """
    sp = get_client()
    if sp is None:
        return []
    data = sp.current_user_recently_played(limit=max(1, min(50, int(max_results)))) or {}
    return [{**_track(i.get("track")), "played_at": i.get("played_at")} for i in data.get("items") or []]


@_api(default=None)
def get_profile() -> dict[str, Any] | None:
    """Return the logged-in Spotify user {display_name, id, product, country} (used for status)."""
    sp = get_client()
    if sp is None:
        return None
    me = sp.current_user() or {}
    return {"display_name": me.get("display_name") or me.get("id"), "id": me.get("id"),
            "product": me.get("product"), "country": me.get("country")}
