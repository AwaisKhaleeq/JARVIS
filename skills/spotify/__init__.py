"""
skills/spotify — PHASE 4: Spotify playback and search.

  spotify.py  get_current_track, play, pause, next_track, previous_track, set_volume,
              search_track, search_playlist, play_playlist, get_devices,
              transfer_playback, add_to_queue, get_recently_played

Registration (same pattern as skills/google and skills/icloud):
  * SKILLS        {tool_name: function}
  * SKILL_SPECS   descriptions + argument schemas shown to the LLM
  * SpotifySkill  the Skill (name "spotify" in config.yaml skills.enabled). Disabled
                  cleanly (no tools, one warning) when credentials are missing.
                  Adds "Now playing: ..." to every prompt while music plays.

First login: python main.py login spotify (JARVIS never opens a browser itself).

TODO (future expansion):
  * playlist editing (create playlist, add tracks) — needs playlist-modify scopes
  * shuffle / repeat toggles, seek
  * "play more like this" via recommendations
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from loguru import logger

from core.config import Config
from core.logger import log_action
from skills._common import call_capturing_error, CachedHook, FunctionSpec, build_tools, p
from skills.base import Skill, Tool
from skills.spotify import spotify

SKILL_SPECS: list[FunctionSpec] = [
    FunctionSpec("spotify_get_current_track", spotify.get_current_track,
                 "What is playing on Spotify right now (track, artist, album, progress, device). "
                 "Use for 'what's playing?' / 'what song is this?'."),
    FunctionSpec("spotify_play", spotify.play,
                 "Resume Spotify, or search a specific TRACK and play it. For moods/genres "
                 "('play some lo-fi') use spotify_search_playlist + spotify_play_playlist instead.",
                 {"query": p("string", "Track to search and play; omit to resume")}),
    FunctionSpec("spotify_pause", spotify.pause, "Pause Spotify playback."),
    FunctionSpec("spotify_next_track", spotify.next_track, "Skip to the next track."),
    FunctionSpec("spotify_previous_track", spotify.previous_track, "Go back to the previous track."),
    FunctionSpec("spotify_set_volume", spotify.set_volume, "Set Spotify volume (0-100).",
                 {"percent": p("integer", "Volume 0-100")}, ("percent",)),
    FunctionSpec("spotify_search_track", spotify.search_track, "Search Spotify tracks (name, artist, URI).",
                 {"query": p("string", "Search text"), "max_results": p("integer", "How many (default 5)")},
                 ("query",)),
    FunctionSpec("spotify_search_playlist", spotify.search_playlist,
                 "Search Spotify playlists by mood/genre/name ('lo-fi', 'focus', 'workout').",
                 {"query": p("string", "Search text"), "max_results": p("integer", "How many (default 5)")},
                 ("query",)),
    FunctionSpec("spotify_play_playlist", spotify.play_playlist,
                 "Play a playlist by name (your playlists first, then search) or by URI from spotify_search_playlist.",
                 {"playlist_name_or_uri": p("string", "Playlist name, spotify:playlist:... URI, or link")},
                 ("playlist_name_or_uri",)),
    FunctionSpec("spotify_get_devices", spotify.get_devices, "List devices Spotify can play on."),
    FunctionSpec("spotify_transfer_playback", spotify.transfer_playback,
                 "Move Spotify playback to another device ('play it on my phone').",
                 {"device_name": p("string", "Full or partial device name")}, ("device_name",)),
    FunctionSpec("spotify_add_to_queue", spotify.add_to_queue, "Search a track and add it to the Spotify queue.",
                 {"query": p("string", "Track to queue")}, ("query",)),
    FunctionSpec("spotify_get_recently_played", spotify.get_recently_played, "Recently played Spotify tracks.",
                 {"max_results": p("integer", "How many (default 5)")}),
]

#: {tool_name: function}
SKILLS: dict[str, Callable[..., Any]] = {s.name: s.func for s in SKILL_SPECS}
#: {tool_name: description}
SKILL_DESCRIPTIONS: dict[str, str] = {s.name: s.description for s in SKILL_SPECS}

PROMPT_GUIDE = ("Spotify tools (spotify_*): play/pause/skip music, search and play tracks or playlists, "
                "volume, devices, queue. For a mood or genre, search a playlist then play it.")


def _now_playing() -> str | None:
    """Blocking producer for the prompt hook: one line if something is playing, else None."""
    current = spotify.get_current_track()
    if not current or not current.get("is_playing"):
        return None
    device = f" on {current['device']}" if current.get("device") else ""
    return f"Spotify now playing: {current['name']} — {current['artists']} ({current['progress']}){device}"


class SpotifySkill(Skill):
    """Spotify playback control, search, devices and queue."""

    name = "spotify"
    description = "Spotify playback, search, playlists, devices and queue"
    phase = 4

    def __init__(self, config: Config) -> None:
        """Configure the spotify module and the cached now-playing hook."""
        super().__init__(config)
        spotify.CFG.configure(config)
        self._status: tuple[str, bool, str] = ("Spotify", False, "not checked")
        self._hook = CachedHook(_now_playing,
                                lambda: float(config.get("spotify.context_refresh_minutes", 2)) * 60)

    async def setup(self) -> None:
        """Check credentials and login state; never fails startup."""
        if not spotify.is_configured():
            self._status = ("Spotify", False, "not configured")
            logger.warning(spotify.msg("spotify_not_configured"))
            return
        profile, reason = await asyncio.to_thread(call_capturing_error, spotify.get_profile, spotify.ERRORS)
        if profile:
            plan = "" if profile.get("product") == "premium" else " — playback control needs Premium"
            self._status = ("Spotify", True, f"connected ({profile['display_name']}){plan}")
            log_action("spotify", "Spotify connected", user=profile["display_name"])
        else:
            reason = reason or "unknown error"
            self._status = ("Spotify", False, reason)
            logger.warning("Spotify unavailable: {}", reason)

    def tools(self) -> list[Tool]:
        """All Spotify tools — none if credentials are missing."""
        if not spotify.is_configured():
            return []
        return build_tools(SKILL_SPECS, spotify.ERRORS, "spotify", on_write=self._hook.invalidate)

    async def prompt_hook(self) -> str | None:
        """'Spotify now playing: ...' while music plays (refreshed every context_refresh_minutes)."""
        if not spotify.is_configured():
            return None
        return await self._hook.get()

    def prompt_guide(self) -> str | None:
        """One-line description for the system prompt."""
        return PROMPT_GUIDE if spotify.is_configured() else None

    def status_row(self) -> tuple[str, bool, str]:
        """Startup table row."""
        return self._status


__all__ = ["SKILLS", "SKILL_SPECS", "SKILL_DESCRIPTIONS", "SpotifySkill"]
