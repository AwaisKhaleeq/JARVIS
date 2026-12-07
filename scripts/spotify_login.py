"""
scripts/spotify_login.py — connect JARVIS to your Spotify account (one-time browser login).

    python main.py login spotify           # log in (or confirm the existing login)
    python main.py login spotify --force   # forget the saved token and log in again

Opens Spotify's consent page; after you approve, Spotify redirects to
SPOTIFY_REDIRECT_URI (e.g. http://127.0.0.1:8888/callback), where spotipy's
small local server catches the code. The token is saved to spotify.cache_path
(token_spotify.json) and refreshed automatically afterwards.

The redirect URI in .env must EXACTLY match one registered in your app at
developer.spotify.com (Spotify no longer accepts "localhost" — use 127.0.0.1).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

from core.config import load_config  # noqa: E402
from core.logger import setup_logging  # noqa: E402
from skills.spotify import spotify  # noqa: E402


def main() -> int:
    """Run the Spotify OAuth flow and print who is logged in."""
    config = load_config()
    setup_logging(config)
    spotify.CFG.configure(config)
    parser = argparse.ArgumentParser(description="Log JARVIS into Spotify")
    parser.add_argument("--force", action="store_true", help="discard the saved token first")
    args = parser.parse_args()

    if not spotify.is_configured():
        print(spotify.msg("spotify_not_configured"))
        return 1
    cache = spotify.CFG.path("cache_path")
    if args.force and cache.exists():
        cache.unlink()
        print("Removed the old Spotify token.")

    import spotipy
    from spotipy.oauth2 import SpotifyOauthError

    try:
        oauth = spotify.make_oauth(open_browser=True)
        print("A browser window will open — log in to Spotify and click Agree.")
        oauth.get_access_token(as_dict=False)  # uses the cache if still valid
        me = spotipy.Spotify(auth_manager=oauth).current_user() or {}
    except SpotifyOauthError as exc:
        print(f"Spotify login failed: {exc}")
        print("Check SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET, and that SPOTIFY_REDIRECT_URI is listed "
              "exactly under Redirect URIs in your app's settings on developer.spotify.com.")
        return 1
    except Exception as exc:
        print(f"Spotify login failed: {exc}")
        return 1

    name = me.get("display_name") or me.get("id") or "unknown"
    print(f"Spotify connected — logged in as {name}")
    if me.get("product") != "premium":
        print("Note: this account is not Premium — Spotify only allows playback control with Premium. "
              "Search, devices and 'what's playing' still work.")
    print(f"Token saved to {cache}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
