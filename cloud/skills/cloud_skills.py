"""
cloud/skills/cloud_skills.py — the skills the cloud can run without the laptop.

Reuses the shared skill modules unchanged:
  Google  (skills/google)  — Gmail, Calendar, Drive, Contacts, Tasks
  iCloud  (skills/icloud)  — Mail, Calendar, Contacts
  GitHub  (skills/github)  — all functions
  Spotify (skills/spotify) — search, queue, play on a NON-laptop device (phone/speaker)
  Weather (skills/weather) — Open-Meteo
  + general questions answered by the Groq brain itself

Credentials on Railway are environment variables, not files. prepare_config()
writes them to a private state folder and points the config at those files:

  GOOGLE_CREDENTIALS_JSON          -> credentials.json
  GOOGLE_TOKEN_MAIN_JSON           -> token for the "main" account
  GOOGLE_TOKEN_<LABEL>_JSON        -> optional, e.g. GOOGLE_TOKEN_WORK_JSON
  SPOTIFY_TOKEN_JSON               -> token_spotify.json (with SPOTIFY_CLIENT_ID/SECRET/REDIRECT_URI)
  ICLOUD_APPLE_ID / ICLOUD_APP_PASSWORD, GITHUB_TOKEN — read directly as usual

Google accounts without a token are removed from the cloud config so the
model never picks an account the cloud can't use. The cloud can't open a
browser: google.interactive_login is forced off. Laptop-only features
(vision, automation, voice) are switched off.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from core.config import Config
from skills import SkillRegistry
from skills._common import ErrorState, FunctionSpec, build_tools, p, safe_api

ERRORS = ErrorState()

#: Tool name prefixes the cloud brain may use (everything else needs the laptop).
CLOUD_TOOL_PREFIXES = ("gmail_", "calendar_", "drive_", "contacts_", "tasks_", "icloud_", "github_",
                       "spotify_", "weather_")


def state_dir() -> Path:
    """Private folder for materialised credentials and cloud-only runtime files."""
    folder = Path(os.getenv("JARVIS_STATE_DIR") or Path(tempfile.gettempdir()) / "jarvis-cloud")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _write_json_env(env_name: str, target: Path) -> bool:
    """Write the JSON in environment variable `env_name` to `target`. Returns True if written."""
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return False
    try:
        json.loads(raw)  # validate before writing
    except json.JSONDecodeError as exc:
        logger.error("{} is not valid JSON ({}); ignoring it", env_name, exc)
        return False
    target.write_text(raw, encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return True


def prepare_config(config: Config) -> dict[str, Any]:
    """
    Adapt the shared config for the cloud and materialise env-var credentials.

    Returns a summary {google_accounts: [...], spotify_token: bool} for logging.
    """
    folder = state_dir()
    config.set("vision.enabled", False)
    config.set("automation.enabled", False)
    config.set("voice.enabled", False)
    config.set("google.interactive_login", False)
    config.set("paths.memory_dir", str(folder / "memory"))
    config.set("paths.logs_dir", str(folder / "logs"))
    config.set("skills.enabled", list(config.get("cloud.cloud_skills") or []))

    if _write_json_env("GOOGLE_CREDENTIALS_JSON", folder / "credentials.json"):
        config.set("google.credentials_path", str(folder / "credentials.json"))
    usable = []
    for label in list((config.get("google.accounts") or {}).keys()):
        token_file = folder / f"token_{label}.json"
        if _write_json_env(f"GOOGLE_TOKEN_{label.upper()}_JSON", token_file):
            config.set(f"google.accounts.{label}.token_path", str(token_file))
            usable.append(label)
    accounts = config.get("google.accounts") or {}
    for label in list(accounts.keys()):
        if label not in usable:
            accounts.pop(label, None)
    if usable and config.get("google.default_account") not in usable:
        config.set("google.default_account", usable[0])
    if not usable:
        config.set("skills.enabled", [s for s in config.get("skills.enabled") if s != "google"])

    spotify_ok = _write_json_env("SPOTIFY_TOKEN_JSON", folder / "token_spotify.json")
    if spotify_ok:
        config.set("spotify.cache_path", str(folder / "token_spotify.json"))
    summary = {"google_accounts": usable, "spotify_token": spotify_ok}
    logger.info("Cloud credentials: Google accounts {}, Spotify token {}", usable or "none", spotify_ok)
    return summary


# ------------------------------------------------- Spotify, cloud flavour
def _pick_remote_device() -> str | None:
    """
    Choose where the cloud plays music: the active device unless it's a computer,
    else the first phone/speaker/TV, else any device. Records an error if none.
    """
    from skills.spotify import spotify

    devices = spotify.get_devices() or []
    if not devices:
        ERRORS.record(spotify.msg("spotify_no_device"))
        return None
    active = next((d for d in devices if d.get("is_active")), None)
    if active and str(active.get("type", "")).lower() != "computer":
        return active["id"]
    remote = next((d for d in devices if str(d.get("type", "")).lower() != "computer"), None)
    return (remote or active or devices[0])["id"]


def _on_remote_device(action: Callable[[], Any]) -> Any:
    """Move playback to the chosen remote device, then run a spotify.* action."""
    from skills.spotify import spotify

    device = _pick_remote_device()
    if device is None:
        return None
    sp = spotify.get_client()
    if sp is None:
        ERRORS.record(spotify.ERRORS.last() or spotify.msg("spotify_not_logged_in"))
        return None
    current = next((d for d in spotify.get_devices() or [] if d.get("is_active")), None)
    if not current or current.get("id") != device:
        sp.transfer_playback(device_id=device, force_play=False)
    result = action()
    if spotify.ERRORS.last():
        ERRORS.record(spotify.ERRORS.last())
    return result


@safe_api("Spotify (cloud)", ERRORS, lambda exc: None, default=lambda: None)
def cloud_play(query: str | None = None) -> Any:
    """Play a track (or resume) on the user's phone/speaker rather than the laptop."""
    from skills.spotify import spotify

    return _on_remote_device(lambda: spotify.play(query))


@safe_api("Spotify (cloud)", ERRORS, lambda exc: None, default=lambda: None)
def cloud_play_playlist(playlist_name_or_uri: str) -> Any:
    """Play a playlist on the user's phone/speaker rather than the laptop."""
    from skills.spotify import spotify

    return _on_remote_device(lambda: spotify.play_playlist(playlist_name_or_uri))


@safe_api("Spotify (cloud)", ERRORS, lambda exc: None, default=lambda: None)
def cloud_add_to_queue(query: str) -> Any:
    """Queue a track on the user's phone/speaker session."""
    from skills.spotify import spotify

    return _on_remote_device(lambda: spotify.add_to_queue(query))


_SPOTIFY_CLOUD_SPECS = [
    FunctionSpec("spotify_play", cloud_play,
                 "Resume Spotify, or search a track and play it — on the user's PHONE or speaker (the laptop "
                 "may be off). For moods/genres use spotify_search_playlist + spotify_play_playlist.",
                 {"query": p("string", "Track to search and play; omit to resume")}),
    FunctionSpec("spotify_play_playlist", cloud_play_playlist,
                 "Play a playlist by name or URI on the user's phone or speaker.",
                 {"playlist_name_or_uri": p("string", "Playlist name or spotify:playlist:... URI")},
                 ("playlist_name_or_uri",)),
    FunctionSpec("spotify_add_to_queue", cloud_add_to_queue, "Add a track to the Spotify queue on the phone/speaker.",
                 {"query": p("string", "Track to queue")}, ("query",)),
]

#: {tool_name: function} for the cloud-specific overrides.
CLOUD_SKILLS: dict[str, Callable[..., Any]] = {s.name: s.func for s in _SPOTIFY_CLOUD_SPECS}


async def build_registry(config: Config) -> SkillRegistry:
    """
    Load the cloud-safe skills (cloud.cloud_skills) through the normal registry,
    drop any tool that isn't cloud-safe, and swap in the remote-device Spotify tools.
    """
    registry = SkillRegistry(config)
    registry.load()
    await registry.setup_all()
    # pylint: disable=protected-access — the registry owns its index; we prune it in place.
    for name in list(registry._tools):
        if not name.startswith(CLOUD_TOOL_PREFIXES):
            registry._tools.pop(name, None)
            registry._tool_owner.pop(name, None)
    if any(name.startswith("spotify_") for name in registry._tools):
        for tool in build_tools(_SPOTIFY_CLOUD_SPECS, ERRORS, "spotify"):
            if tool.name in registry._tools:
                tool.skill = "spotify"
                registry._tools[tool.name] = tool
    logger.info("Cloud tools: {}", len(registry._tools))
    return registry
