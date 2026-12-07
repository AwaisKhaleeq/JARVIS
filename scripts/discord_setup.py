"""
scripts/discord_setup.py — finish setting up the JARVIS Discord bot automatically.

You do 3 things by hand (Discord requires your login + a human check for them):
  1. discord.com/developers/applications -> New Application "JARVIS" -> Bot -> Reset Token,
     and paste the token into .env as DISCORD_BOT_TOKEN=...
  2. In the Discord app: + (Add a Server) -> Create My Own -> For me and my friends -> "JARVIS HQ"
  3. Run this script, open the invite link it prints, pick JARVIS HQ, click Authorize

Then this script does the rest through the Discord API with the bot token:
  * checks the token and reads the application
  * turns on the Message Content intent (allowed via the API for bots in < 100 servers)
  * sets the app description and the bot's avatar (setup/jarvis.ico)
  * prints the invite link with exactly the permissions JARVIS needs
  * waits for the bot to join your server, then finds/creates the #jarvis channel
  * writes jarvis.discord_channel_id and jarvis.discord_owner_user_id into config.yaml
    (the server owner — you — becomes the only person JARVIS answers)
  * sends "JARVIS online, sir." to #jarvis and a test DM to you (check your phone)

    python main.py discord            # full setup (waits up to 10 min for the invite)
    python main.py discord --check    # just verify token, intent and server
"""

from __future__ import annotations

import argparse
import base64
import io
import re
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

import requests  # noqa: E402

from core.config import Config, load_config  # noqa: E402
from skills._common import _safe_print  # noqa: E402

GATEWAY_MESSAGE_CONTENT = 1 << 18          # verified apps
GATEWAY_MESSAGE_CONTENT_LIMITED = 1 << 19  # apps in < 100 servers — settable via the API
# View Channels, Send Messages, Embed Links, Attach Files, Read Message History, Manage Channels
PERMISSIONS = (1 << 10) | (1 << 11) | (1 << 14) | (1 << 15) | (1 << 16) | (1 << 4) | (1 << 20) | (1 << 21)  # +Connect, Speak


class Discord:
    """Minimal Discord REST client authenticated as the bot."""

    def __init__(self, config: Config, token: str) -> None:
        """Use discord.api_base from config.yaml and the bot token."""
        self.base = str(config.get("discord.api_base", "https://discord.com/api/v10")).rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bot {token}",
            "User-Agent": f"DiscordBot ({config.get('jarvis.name')} setup, 1.0)",
        })

    def call(self, method: str, path: str, **kwargs: Any) -> Any:
        """One API call; waits out rate limits once; raises RuntimeError on HTTP errors."""
        for _ in range(2):
            response = self.session.request(method, f"{self.base}{path}", timeout=20, **kwargs)
            if response.status_code == 429:
                time.sleep(float(response.json().get("retry_after", 2)) + 0.5)
                continue
            if response.status_code >= 400:
                raise RuntimeError(f"{method} {path} -> HTTP {response.status_code}: {response.text[:200]}")
            return response.json() if response.content else None
        raise RuntimeError(f"{method} {path} rate-limited twice")


def _row(ok: bool, text: str) -> None:
    """Print a ✓/✗ line."""
    _safe_print(f"  {'✓' if ok else '✗'} {text}")


def _avatar_data_uri(config: Config) -> str | None:
    """setup/jarvis.ico as a PNG data URI (Discord avatars must be PNG/JPEG/GIF)."""
    icon = config.root / "setup" / "jarvis.ico"
    if not icon.exists():
        return None
    from PIL import Image

    with Image.open(icon) as img:
        img = img.convert("RGBA").resize((256, 256))
        buffer = io.BytesIO()
        img.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


def update_config_ids(config: Config, channel_id: str, owner_id: str) -> None:
    """Write the channel and owner ids into config.yaml in place (comments are preserved)."""
    from core.config import config_file_path

    path = config_file_path(config.root)
    text = path.read_text(encoding="utf-8")
    text, n1 = re.subn(r"(?m)^(\s*discord_channel_id:\s*).*$", rf'\g<1>"{channel_id}"', text, count=1)
    text, n2 = re.subn(r"(?m)^(\s*discord_owner_user_id:\s*)\"?[^\"#\n]*\"?(\s*(#.*)?)$",
                       rf'\g<1>"{owner_id}"\g<2>', text, count=1)
    if not (n1 and n2):
        raise RuntimeError("Could not find discord_channel_id / discord_owner_user_id in config.yaml")
    path.write_text(text, encoding="utf-8")


def main() -> int:
    """Run the setup (see module docstring)."""
    config = load_config()
    parser = argparse.ArgumentParser(description="Finish JARVIS Discord bot setup")
    parser.add_argument("--check", action="store_true", help="only verify, change nothing")
    parser.add_argument("--wait-minutes", type=float, default=10, help="how long to wait for the invite")
    args = parser.parse_args()
    name = str(config.get("jarvis.name"))
    _safe_print(f"[{name}] Discord setup")

    token = config.secret("discord.token_env")
    if not token:
        print("\n  DISCORD_BOT_TOKEN is empty in .env. First:\n"
              "   1. Open https://discord.com/developers/applications -> New Application -> name it JARVIS -> Create\n"
              "   2. Left menu: Bot -> Reset Token -> Yes -> Copy\n"
              "   3. Paste it into D:\\J.A.R.V.I.S\\.env after DISCORD_BOT_TOKEN= and save\n"
              "   Then run this script again.")
        return 1
    api = Discord(config, token)
    try:
        me = api.call("GET", "/users/@me")
        app = api.call("GET", "/applications/@me")
    except RuntimeError as exc:
        _row(False, f"Token rejected — reset it in the Developer Portal and paste the new one ({exc})")
        return 1
    _row(True, f"Token valid — bot user {me['username']} (application {app['name']}, id {app['id']})")

    flags = int(app.get("flags") or 0)
    has_intent = bool(flags & (GATEWAY_MESSAGE_CONTENT | GATEWAY_MESSAGE_CONTENT_LIMITED))
    if not has_intent and not args.check:
        try:
            api.call("PATCH", "/applications/@me", json={"flags": flags | GATEWAY_MESSAGE_CONTENT_LIMITED})
            has_intent = True
            _row(True, "Message Content intent turned on")
        except RuntimeError as exc:
            _row(False, f"Could not enable Message Content intent — turn it on under Bot -> Privileged Gateway "
                        f"Intents ({exc})")
    else:
        _row(has_intent, "Message Content intent " + ("on" if has_intent else "OFF (Bot -> Privileged Gateway Intents)"))

    if not args.check:
        avatar = _avatar_data_uri(config)
        try:
            api.call("PATCH", "/applications/@me", json={
                "description": f"{name} — personal AI assistant. Private bot.",
                **({"icon": avatar} if avatar and not app.get("icon") else {}),
            })
            if avatar and not me.get("avatar"):
                api.call("PATCH", "/users/@me", json={"avatar": avatar})
            _row(True, "Name, description and avatar set")
        except RuntimeError as exc:
            _row(False, f"Profile update skipped ({exc})")
        if app.get("bot_public"):
            print("    Tip: Developer Portal -> Bot -> turn OFF 'Public Bot' so nobody else can add JARVIS.")

    invite = (f"https://discord.com/oauth2/authorize?client_id={app['id']}&scope=bot"
              f"&permissions={PERMISSIONS}&integration_type=0")
    guilds = api.call("GET", "/users/@me/guilds")
    if not guilds:
        if args.check:
            _row(False, f"Bot is not in any server yet — invite it: {invite}")
            return 1
        print(f"\n  Now open this link, choose your JARVIS server, and click Authorize:\n\n    {invite}\n")
        print(f"  Waiting for the bot to join (up to {args.wait_minutes:.0f} min)...", flush=True)
        deadline = time.time() + args.wait_minutes * 60
        while not guilds and time.time() < deadline:
            time.sleep(5)
            guilds = api.call("GET", "/users/@me/guilds")
        if not guilds:
            _row(False, "The bot didn't join a server in time — open the link above, then run this again.")
            return 1
    guild = guilds[0]
    if len(guilds) > 1:
        print(f"    Bot is in {len(guilds)} servers; using the first: {guild['name']}")
    details = api.call("GET", f"/guilds/{guild['id']}")
    owner_id = str(details["owner_id"])
    _row(True, f"Bot is in server '{guild['name']}' (owner id {owner_id})")

    wanted = str(config.get("discord.channel_name", "jarvis")).lstrip("#").lower()
    channels = api.call("GET", f"/guilds/{guild['id']}/channels")
    channel = next((c for c in channels if c.get("type") == 0 and c.get("name", "").lower() == wanted), None)
    if channel is None and not args.check:
        try:
            channel = api.call("POST", f"/guilds/{guild['id']}/channels",
                               json={"name": wanted, "type": 0, "topic": f"Talk to {name} here."})
            _row(True, f"Created channel #{wanted}")
        except RuntimeError as exc:
            channel = next((c for c in channels if c.get("type") == 0), None)
            _row(False, f"Could not create #{wanted} ({exc}); using #{channel['name'] if channel else '?'}")
    if channel is None:
        _row(False, f"No #{wanted} channel found")
        return 1
    _row(True, f"Channel #{channel['name']} (id {channel['id']})")

    if args.check:
        configured = str(config.get("jarvis.discord_channel_id")) == str(channel["id"])
        _row(configured, "config.yaml points at this channel" if configured else "config.yaml not updated yet")
        return 0 if configured and has_intent else 1

    update_config_ids(config, str(channel["id"]), owner_id)
    _row(True, "config.yaml updated (discord_channel_id, discord_owner_user_id)")
    api.call("POST", f"/channels/{channel['id']}/messages", json={"content": config.message("online")})
    _row(True, f"Posted test message in #{channel['name']}")
    try:
        dm = api.call("POST", "/users/@me/channels", json={"recipient_id": owner_id})
        api.call("POST", f"/channels/{dm['id']}/messages",
                 json={"content": f"Test DM from {name}, sir. If your phone buzzed, alerts will reach you."})
        _row(True, "Sent you a test DM — check that your phone got a notification")
    except RuntimeError as exc:
        _row(False, f"Test DM failed — in Discord: Server -> Privacy Settings -> allow Direct Messages ({exc})")
    print(f"\n  Done. Start JARVIS with:  python main.py   — the bot comes online and answers only you.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
