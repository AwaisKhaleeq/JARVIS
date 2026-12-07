"""
skills/automation.py — PHASE 6B: laptop automation for the brain.

Wraps the `automation/` package (apps, browser, files, system, routines) in two ways:

1. Fast path (no LLM, instant, works even without a Groq key) — patterns from
   config.yaml automation.triggers:
     "setup for work" / "start the morning routine"  -> routines.run_routine(...)
     "open X"  (X a known app)                       -> apps.launch_app(X)
     "close X" (X a known app)                       -> apps.close_app(X)   (asks first)
     "what apps are open"                            -> apps.list_running_apps()
     "my battery"                                    -> system.get_battery_status()
     "volume to X"                                   -> system.set_volume(X)
   Anything needing confirmation is remembered for automation.pending_confirmation_seconds;
   the next "yes" (automation.yes_words) runs it, "no" cancels it.

2. Tools (Groq function calling) for every automation function, for anything phrased
   differently ("bring VS Code to the front", "find my resume", "take a screenshot").
   Actions that close apps, move/delete files, lock/sleep, type or press keys return
   needs_confirmation first; the model must ask and call again with confirmed=true.

Laptop only: with automation.enabled false (as in the cloud) it exposes nothing.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Callable

from loguru import logger

from core.config import Config
from skills._common import ErrorState, FunctionSpec, build_tools, p
from skills.base import Skill, Tool

_CONFIRM = p("boolean", "Set true ONLY after the user explicitly said yes to the confirmation message")


def _specs() -> list[FunctionSpec]:
    """Tool specs for every automation function (imports the package lazily)."""
    from automation import agent_browser as web
    from automation import power
    from automation import whatsapp_history as wa_history
    from automation import apps, browser, file_tools, files, media, routines, screen_control, system, whatsapp

    app = p("string", "App name, e.g. chrome, vs code, spotify, discord, slack, notepad, explorer, terminal")
    return [
        # apps
        FunctionSpec("laptop_launch_app", apps.launch_app,
                     "Open/launch an application on the laptop by name. Also opens desktop and Start-menu "
                     "shortcuts by their name (e.g. 'Google Classroom'), so don't guess shortcut paths.",
                     {"app_name": app}, ("app_name",), writes=True),
        FunctionSpec("laptop_close_app", apps.close_app,
                     "Close an application gracefully. First call without confirmed; if the result has "
                     "needs_confirmation, ask the user, then call again with confirmed=true after a yes.",
                     {"app_name": app, "confirmed": _CONFIRM,
                      "force": p("boolean", "Terminate if it doesn't close (only if the user asks)")},
                     ("app_name",), writes=True),
        FunctionSpec("laptop_is_app_running", apps.is_app_running, "Is an application running?",
                     {"app_name": app}, ("app_name",)),
        FunctionSpec("laptop_list_running_apps", apps.list_running_apps, "List applications open on the laptop."),
        FunctionSpec("laptop_focus_app", apps.focus_app, "Bring an app's window to the front.",
                     {"app_name": app}, ("app_name",), writes=True),
        FunctionSpec("laptop_minimize_app", apps.minimize_app, "Minimise an app's windows.",
                     {"app_name": app}, ("app_name",), writes=True),
        FunctionSpec("laptop_get_app_path", apps.get_app_path, "Where an app is installed (None if not installed).",
                     {"app_name": app}, ("app_name",)),
        # browser
        FunctionSpec("laptop_open_url", browser.open_url, "Open a web page in the browser on the laptop.",
                     {"url": p("string", "URL or domain"), "browser": p("string", "Optional: chrome or edge")},
                     ("url",), writes=True),
        FunctionSpec("laptop_search_web", browser.search_web, "Open a Google search in the laptop's browser.",
                     {"query": p("string", "Search text"), "browser": p("string", "Optional browser")},
                     ("query",), writes=True),
        FunctionSpec("laptop_open_urls", browser.open_multiple_urls, "Open several web pages as browser tabs.",
                     {"urls": p("array", "URLs", items={"type": "string"}), "browser": p("string", "Optional browser")},
                     ("urls",), writes=True),
        FunctionSpec("laptop_close_browser", browser.close_browser,
                     "Close the browser (confirmation flow like laptop_close_app).",
                     {"browser": p("string", "Optional browser"), "confirmed": _CONFIRM}, (), writes=True),
        FunctionSpec("laptop_close_tab", browser.close_tab,
                     "Close ONE browser tab (Ctrl+W): the one in front, or the tab whose title contains `title`. "
                     "Use this for 'close this tab' / 'close the Tasks tab', never laptop_click on a tab's x.",
                     {"title": p("string", "Words from the tab's title; empty = the tab in front"),
                      "browser": p("string", "Optional browser")}, (), writes=True),
        # POWER_tool (automation/power.py): the whole computer with the real mouse + keyboard (last resort)
        FunctionSpec("POWER_tool", power.power_tool,
                     "Do a task on the computer with the real mouse and keyboard, in ANY app and on any monitor: it "
                     "looks at the screen, clicks (left/right/double), drags, scrolls up/down/left/right, types and "
                     "presses keys, step by step, until the goal is done. Use it when the user asks for the power "
                     "tool / to take over the mouse, or as the LAST RESORT when no other tool can do the task (never "
                     "instead of a specific tool that exists: WhatsApp, Spotify, email, files, JARVIS's browser...). "
                     "Give the user's WHOLE request as ONE goal (\"switch to the Netflix tab in Chrome and make sure the "
                     "video is playing\"), never one call per step. For just play / pause / next track, laptop_media_control "
                     "is faster and exact. It asks the user before starting and before any send / "
                     "post / submit; it never deletes, pays or signs out.",
                     {"goal": p("string", "The complete task, e.g. \"In Canva, change the title to 'FYP Demo' and "
                                          "download it as PNG\""),
                      "confirmed": _CONFIRM,
                      "approved": p("string", "Leave empty (filled in by the confirmation step)")},
                     ("goal",), writes=True),
        # JARVIS's own browser (automation/agent_browser.py): work INSIDE web pages by numbered elements
        FunctionSpec("browser_open", web.open_page,
                     "Open a URL in JARVIS's OWN browser (a separate Chrome it controls) to DO something on a website: "
                     "fill a form, search a site, read / scrape / summarise a page, check or test a web UI. Returns "
                     "the page as numbered elements ([12] button \"Sign in\") plus its text; then use browser_click / "
                     "browser_type with those numbers. (Just showing the user a page in THEIR Chrome = laptop_open_url.)",
                     {"url": p("string", "Address, e.g. github.com or https://..."),
                      "new_tab": p("boolean", "Open in a new tab instead of the current one")}, ("url",), writes=True),
        FunctionSpec("browser_snapshot", web.snapshot,
                     "The current page of JARVIS's browser again: numbered elements + text (after the user changed "
                     "something, or numbers may be stale)."),
        FunctionSpec("browser_click", web.click,
                     "Click element [ref] (a number from the latest browser snapshot). Pay / delete / send / submit-"
                     "style buttons ask the user first. Returns the new page.",
                     {"ref": p("integer", "The element number"), "confirmed": _CONFIRM,
                      "label": p("string", "Leave empty (filled in by the confirmation step)")}, ("ref",), writes=True),
        FunctionSpec("browser_type", web.type_text,
                     "Type text into field [ref] (replaces its contents); submit=true presses Enter after (search "
                     "boxes). Never for passwords: the user logs in themselves in JARVIS's browser window.",
                     {"ref": p("integer", "The field's number"), "text": p("string", "What to type"),
                      "submit": p("boolean", "Press Enter after typing (a send / pay / post form asks first)"),
                      "confirmed": _CONFIRM}, ("ref", "text"), writes=True),
        FunctionSpec("browser_select", web.select_option, "Choose an option in dropdown [ref].",
                     {"ref": p("integer", "The dropdown's number"), "option": p("string", "Option text or value")},
                     ("ref", "option"), writes=True),
        FunctionSpec("browser_press", web.press_key, "Press a key in JARVIS's browser: Enter, Escape, Tab, PageDown...",
                     {"key": p("string", "Key name, e.g. Enter, Escape, ArrowDown, Control+F"), "confirmed": _CONFIRM},
                     ("key",), writes=True),
        FunctionSpec("browser_scroll", web.scroll, "Scroll JARVIS's browser page: down / up / top / bottom.",
                     {"direction": p("string", "down, up, top or bottom")}),
        FunctionSpec("browser_back", web.go_back, "Go back one page in JARVIS's browser."),
        FunctionSpec("browser_read", web.read_page,
                     "Scrape the current page of JARVIS's browser: what=text (the whole text), links (text + URLs) "
                     "or tables (rows of cells).",
                     {"what": p("string", "text, links or tables")}),
        FunctionSpec("browser_screenshot", web.screenshot, "Save a screenshot of JARVIS's browser page (UI checks).",
                     {"full_page": p("boolean", "The whole page, not just the visible part")}),
        FunctionSpec("browser_tabs", web.tabs, "JARVIS's browser tabs: action=list / switch (index) / close (index).",
                     {"action": p("string", "list, switch or close"), "index": p("integer", "Tab number from the list")}),
        FunctionSpec("browser_close", web.close_browser,
                     "Close JARVIS's browser window (its logins stay saved)."),
        # files
        FunctionSpec("laptop_search_files", files.search_files,
                     "Find files by name in Desktop, Documents, Downloads and the JARVIS folder ('resume', '*.pdf').",
                     {"query": p("string", "Part of the file name or a glob"),
                      "search_path": p("string", "Optional folder to search instead"),
                      "max_results": p("integer", "Max results (default 20)")}, ("query",)),
        FunctionSpec("laptop_open_file", files.open_file,
                     "Open a file or folder with its default app. Opening a program or script (.exe, .bat, .ps1...) "
                     "runs it, so that asks first (confirmation flow).",
                     {"file_path": p("string", "Full path (from laptop_search_files)"), "confirmed": _CONFIRM},
                     ("file_path",), writes=True),
        FunctionSpec("laptop_move_file", files.move_file,
                     "Move a file/folder. Confirmation flow: ask, then call again with confirmed=true.",
                     {"source": p("string", "Path to move"), "destination": p("string", "Target path or folder"),
                      "confirmed": _CONFIRM}, ("source", "destination"), writes=True),
        FunctionSpec("laptop_delete_file", files.delete_file,
                     "Move a file/folder to the Recycle Bin. Confirmation flow: ask, then confirmed=true.",
                     {"file_path": p("string", "Path to recycle"), "confirmed": _CONFIRM}, ("file_path",), writes=True),
        FunctionSpec("laptop_list_folder", files.list_folder, "List a folder ('downloads', 'desktop', or a path).",
                     {"folder_path": p("string", "Folder path or desktop/documents/downloads")}, ("folder_path",)),
        FunctionSpec("laptop_recent_files", files.get_recent_files, "Recently modified files on the laptop.",
                     {"max_results": p("integer", "How many (default 10)")}),
        FunctionSpec("laptop_create_folder", files.create_folder, "Create a folder.",
                     {"folder_path": p("string", "Folder to create")}, ("folder_path",), writes=True),
        FunctionSpec("laptop_read_file", file_tools.read_file,
                     "Read a file on the laptop: text, code, CSV/JSON, Word (.docx), PDF, notebooks. Use it to "
                     "analyse, summarise or answer questions about a file. Long files come in parts: call again "
                     "with start_line=next_start_line for more. Paths may start with desktop/, documents/, downloads/.",
                     {"file_path": p("string", "Full path, or desktop/... documents/... downloads/..."),
                      "start_line": p("integer", "Line to start from (for the next part of a long file)")}, ("file_path",)),
        FunctionSpec("laptop_create_file", file_tools.create_file,
                     "Create a NEW file with content (notes, code, a list...). Never overwrites an existing file; "
                     "missing folders are created. Paths may start with desktop/, documents/, downloads/.",
                     {"file_path": p("string", "Where to create it, with the file name"),
                      "content": p("string", "The text to put in it")}, ("file_path",), writes=True),
        FunctionSpec("laptop_write_file", file_tools.write_file,
                     "Write to a file: mode='append' adds to the end (default); mode='overwrite' replaces the "
                     "whole content (confirmation flow; the old version is backed up first).",
                     {"file_path": p("string", "The file"), "content": p("string", "The text to write"),
                      "mode": p("string", "'append' (default) or 'overwrite'"), "confirmed": _CONFIRM},
                     ("file_path", "content"), writes=True),
        FunctionSpec("laptop_analyse_folder", file_tools.analyse_folder,
                     "Analyse a folder or project: file types, size, recently changed and largest files, project "
                     "type, README, and Git branch / recent commits / uncommitted changes.",
                     {"folder_path": p("string", "Folder path or desktop/documents/downloads")}, ("folder_path",)),
        FunctionSpec("laptop_working_on", file_tools.working_on,
                     "What the user is working on: files edited recently, code projects open in VS Code / "
                     "Antigravity / other editors, and their recent Git activity. Use for 'what am I working on'.",
                     {"days": p("integer", "How many days back (default 7)")}),
        # system
        FunctionSpec("laptop_get_volume", system.get_volume, "Current laptop volume (0-100)."),
        FunctionSpec("laptop_set_volume", system.set_volume, "Set laptop volume (0-100).",
                     {"percent": p("integer", "0-100")}, ("percent",), writes=True),
        FunctionSpec("laptop_mute", system.mute, "Mute the laptop.", writes=True),
        FunctionSpec("laptop_unmute", system.unmute, "Unmute the laptop.", writes=True),
        FunctionSpec("laptop_get_brightness", system.get_brightness, "Current screen brightness (0-100)."),
        FunctionSpec("laptop_set_brightness", system.set_brightness, "Set screen brightness (0-100).",
                     {"percent": p("integer", "0-100")}, ("percent",), writes=True),
        FunctionSpec("laptop_lock_screen", system.lock_screen, "Lock the laptop (confirmation flow).",
                     {"confirmed": _CONFIRM}, (), writes=True),
        FunctionSpec("laptop_sleep", system.sleep_laptop, "Put the laptop to sleep (confirmation flow).",
                     {"confirmed": _CONFIRM}, (), writes=True),
        FunctionSpec("laptop_battery", system.get_battery_status, "Battery percentage and charging state."),
        FunctionSpec("laptop_system_info", system.get_system_info, "CPU, RAM and disk usage of the laptop."),
        FunctionSpec("laptop_screenshot", system.take_screenshot, "Save a screenshot to logs/screenshots.",
                     {"save_path": p("string", "Optional file path")}, (), writes=True),
        FunctionSpec("whatsapp_send_message", whatsapp.send_message,
                     "Send ONE WhatsApp message through WhatsApp Desktop, only when the user asked for it. "
                     "Read the contact and the exact text back and ask first (confirmation flow). One contact, one "
                     "message: never several people, never the same text to others, never a reply the user didn't "
                     "ask for.",
                     {"contact": p("string", "The chat's name as it appears in WhatsApp (one person or group)"),
                      "message": p("string", "The exact text to send"),
                      "kind": p("string", "'contact' if the user means a person, 'group' if a group; empty if they didn't say"),
                      "confirmed": _CONFIRM},
                     ("contact", "message"), writes=True),
        FunctionSpec("whatsapp_send_to_open_chat", whatsapp.send_to_open_chat,
                     "Send ONE WhatsApp message in the chat that is ALREADY OPEN on screen in WhatsApp Desktop, "
                     "without searching for the name. Use it when the user says the chat is open / 'send it here' / "
                     "'just type it', or when whatsapp_send_message couldn't find or confirm a chat the user says is "
                     "open. It reads the open chat's name off the screen and reads chat + exact text back first "
                     "(confirmation flow); if a different chat is open than the one named, nothing is sent.",
                     {"message": p("string", "The exact text to send"),
                      "expected_chat": p("string", "The chat the user says is open, if they named one (else empty)"),
                      "confirmed": _CONFIRM},
                     ("message",), writes=True),
        FunctionSpec("whatsapp_read_chat", whatsapp.read_chat,
                     "READ the latest messages of a WhatsApp chat (opens it in WhatsApp Desktop and reads the screen; "
                     "nothing is sent). For 'what did Muneeb say', 'read my messages from Ali', 'any new messages in "
                     "the class group'. contact='' reads the chat already open. Each message is from 'you' or 'them'. "
                     "For older history (weeks/months back) use whatsapp_search_history.",
                     {"contact": p("string", "Chat to read (person or group); empty = the open chat"),
                      "pages": p("integer", "Screens to read, newest first (1 = latest; up to 5 scrolls further back)")}),
        FunctionSpec("whatsapp_search_history", wa_history.search,
                     "SEARCH the user's EXPORTED WhatsApp chats (full history, searched by meaning and exact words): "
                     "'what did Muneeb say about the assignment last month', 'when did we plan the trip'. Returns "
                     "dated snippets with who said what; quote them as the source. If the chat isn't exported, say "
                     "how to export it (whatsapp_history_chats explains) or use whatsapp_read_chat for recent messages.",
                     {"query": p("string", "What to look for"),
                      "chat": p("string", "Only this chat (name), if the user named one"),
                      "since": p("string", "Start date YYYY-MM-DD (convert 'last month' etc. using today's date)"),
                      "until": p("string", "End date YYYY-MM-DD"),
                      "max_results": p("integer", "Snippets to return (default 6)")}, ("query",)),
        FunctionSpec("whatsapp_history_chats", wa_history.list_chats,
                     "Which WhatsApp chats are exported and searchable (with date ranges), and how to add more."),
        FunctionSpec("whatsapp_call", whatsapp.call,
                     "THE tool for calling anyone: 'call <name>' / 'ring <name>' / 'phone <name>' / '<name> ko call "
                     "karo' -> call this FIRST and directly. Don't search contacts or ask which app first: it's always "
                     "a WhatsApp call, and the tool finds the chat itself (a misheard or misspelt name is matched "
                     "against the user's contacts and saved facts). Starts ONE WhatsApp voice call (video=true for "
                     "a video call) through WhatsApp Desktop: opens that chat, checks it's the right one, presses the "
                     "call button. Read the name back and ask first (confirmation flow). Not for calling the user "
                     "themself (that's discord_voice_call).",
                     {"contact": p("string", "The person or group to call, as the user said it (spelling from saved facts if known)"),
                      "kind": p("string", "'contact' if the user means a person, 'group' if a group; empty if they didn't say"),
                      "video": p("boolean", "true only if the user asked for a video call"),
                      "confirmed": _CONFIRM},
                     ("contact",), writes=True),
        FunctionSpec("laptop_click", screen_control.click,
                     "Click something on the laptop screen: a button, link, tab, menu item or field, named as it "
                     "reads on screen ('Sign in', 'Reply', 'Downloads'), or described if it has no text ('the gear "
                     "icon', 'the red X'). Use nth for the 2nd/3rd match, button='right' for a right-click, "
                     "clicks=2 for a double-click, or x/y for exact coordinates. Irreversible-looking clicks "
                     "(delete, send, pay...) use the confirmation flow.",
                     {"target": p("string", "What to click, as it reads on screen, or a short description"),
                      "x": p("integer", "Screen x (instead of target)"), "y": p("integer", "Screen y (instead of target)"),
                      "button": p("string", "left (default), right or middle"),
                      "clicks": p("integer", "1 = click (default), 2 = double-click"),
                      "nth": p("integer", "Which match from the top when the text appears several times"),
                      "confirmed": _CONFIRM}, (), writes=True),
        FunctionSpec("laptop_find_on_screen", screen_control.find_on_screen,
                     "Find where some text appears on screen (with positions), to pick the right one before clicking.",
                     {"target": p("string", "Text to find")}, ("target",)),
        FunctionSpec("laptop_scroll", screen_control.scroll, "Scroll the window under the mouse up or down.",
                     {"direction": p("string", "up or down"), "amount": p("integer", "How far (notches, default 5)")},
                     ("direction",), writes=True),
        FunctionSpec("laptop_copy_text", screen_control.copy_text,
                     "Put text on the clipboard so the user can paste it. To copy something from the screen, read "
                     "it first (vision_read_screen_text), then pass exactly the part the user wants.",
                     {"text": p("string", "The exact text to copy"),
                      "from_screen": p("boolean", "true (default) if it was read from the screen: it's re-read sharply first")},
                     ("text",), writes=True),
        FunctionSpec("laptop_copy_selection", screen_control.copy_selection,
                     "Press Ctrl+C in the focused window (select_all=true presses Ctrl+A first) and return what was copied.",
                     {"select_all": p("boolean", "Select everything in the window first")}, (), writes=True),
        FunctionSpec("laptop_get_clipboard", screen_control.get_clipboard, "What text is on the clipboard right now."),
        FunctionSpec("laptop_media_control", media.media_control,
                     "Play / pause / skip / stop media playing on the laptop: YouTube, Netflix or any video in "
                     "Chrome/Edge, VLC, Windows media player, Spotify app. Use this for videos in the browser "
                     "(spotify_* tools are for choosing Spotify songs).",
                     {"action": p("string", "play, pause, toggle, next, previous or stop"),
                      "target": p("string", "Which player: youtube, netflix, chrome, spotify, vlc or title words; "
                                            "empty = what's playing / last paused")}, ("action",), writes=True),
        FunctionSpec("laptop_media_status", media.media_status,
                     "What's playing on the laptop right now (YouTube, Netflix, Spotify, ...): app, title, "
                     "playing or paused."),
        FunctionSpec("laptop_type_text", system.type_text,
                     "Type text into a window: pass app_name (an app or words from its window title, e.g. "
                     "'claude', 'chrome', 'command prompt', 'notepad') to focus it first; press_enter=true sends "
                     "it. Confirmation flow.",
                     {"text": p("string", "Text to type"),
                      "app_name": p("string", "Window to type into (app or title words); empty = focused window"),
                      "press_enter": p("boolean", "Press Enter after typing (send / run)"),
                      "confirmed": _CONFIRM}, ("text",), writes=True),
        FunctionSpec("laptop_press_key", system.press_key,
                     "Press a key or combination like ctrl+s, alt+tab (confirmation flow).",
                     {"key": p("string", "Key or combination"), "confirmed": _CONFIRM}, ("key",), writes=True),
        # routines
        FunctionSpec("laptop_run_routine", routines.run_routine,
                     "Run a named routine: work ('setup for work'), morning, shutdown. Routines that close apps "
                     "use the confirmation flow.",
                     {"routine_name": p("string", "Routine name"), "confirmed": _CONFIRM}, ("routine_name",),
                     writes=True),
        FunctionSpec("discord_voice_call", routines.voice_call,
                     "CALL the user on Discord: JARVIS joins a voice channel, rings them and speaks the message "
                     "aloud when they join. Only when the user asks to be called themself ('call me', 'call me on "
                     "Discord', 'tell me in a call'). NOT for calling someone else (that's whatsapp_call) and not "
                     "when the request is unclear. Write the "
                     "message as natural spoken sentences (no markdown, lists or links).",
                     {"message": p("string", "What to say out loud on the call")}, ("message",), writes=True),
        FunctionSpec("laptop_list_routines", routines.list_routines, "List configured routines and their steps."),
        FunctionSpec("laptop_add_routine_step", routines.add_routine_step,
                     "Add a step to a routine for this session (apps, urls, close_apps, spotify_playlist, say, "
                     "discord, announce).",
                     {"routine_name": p("string", "Routine"), "step_type": p("string", "Step type"),
                      "step_value": p("string", "Value")}, ("routine_name", "step_type", "step_value"), writes=True),
    ]


class AutomationSkill(Skill):
    """Apps, browser, files, system controls and routines on the Windows laptop."""

    name = "automation"
    description = "Laptop automation: apps, browser, files, volume/brightness/power, routines"
    phase = 6

    def __init__(self, config: Config) -> None:
        """Configure the automation package (only when enabled) and compile fast-path triggers."""
        super().__init__(config)
        self._pending: dict[str, Any] | None = None
        self._triggers: dict[str, re.Pattern] = {}
        self._errors = ErrorState()
        if self._enabled():
            from automation import CFG

            CFG.configure(config)
            for key, pattern in (config.get("automation.triggers") or {}).items():
                try:
                    self._triggers[key] = re.compile(str(pattern), re.IGNORECASE)
                except re.error as exc:
                    logger.warning("Bad automation trigger {}: {}", key, exc)

    def _enabled(self) -> bool:
        """True if automation.enabled."""
        return bool(self.config.get("automation.enabled", False))

    def _msg(self, key: str, **values: Any) -> str:
        """Render a messages.<key> template."""
        try:
            return self.config.message(key).format(**values)
        except (KeyError, IndexError):
            return self.config.message(key)

    # ---------------------------------------------------------------- tools
    async def setup(self) -> None:
        """Index new WhatsApp chat exports in the background (whatsapp_search_history is instant later)."""
        if self._enabled() and self.config.get("automation.whatsapp.history_enabled", True):
            from automation import whatsapp_history

            whatsapp_history.start_background_sync()

    def tools(self) -> list[Tool]:
        """All automation tools (none when automation is disabled)."""
        if not self._enabled():
            return []
        from automation import ERRORS

        return build_tools(_specs(), ERRORS, "automation")

    def prompt_guide(self) -> str | None:
        """One-line description for the system prompt."""
        if not self._enabled():
            return None
        return ("Laptop tools (laptop_*): open/close/focus apps, browser, find/open/move files, read / create / "
                "write files and folders, analyse a folder or project, see what the user is working on "
                "(laptop_working_on); there is NO delete tool, so say you can't delete files. Volume, "
                "brightness, battery, lock/sleep, screenshots, typing, routines. If a result says "
                "needs_confirmation, ask the user and only repeat the call with confirmed=true after a clear yes. "
                "WhatsApp: only whatsapp_send_message, or whatsapp_send_to_open_chat when the chat is already open "
                "(don't search the name again and again), only for a message the user asked you to send (never "
                "reply on your own, never to several people); read the contact and exact text back first. "
                "When the user asks you to CALL them (the user), ring them, or tell them something on a call, use "
                "discord_voice_call with the spoken message — never open Discord links or apps for that. "
                "WEB TASKS (fill a form, search inside a site, read or scrape a page, test a web UI) = browser_* "
                "tools in JARVIS's own browser, acting on the numbered elements; laptop_click / screenshots are "
                "for desktop apps. POWER_tool (the real mouse + keyboard, any app) only when the user asks for it or as "
                "the last resort when no other tool fits; give it the whole goal. Calling "
                "SOMEONE ELSE ('call Afnan', 'video call Ali') = whatsapp_call straight away (a WhatsApp voice call by "
                "default, video only if asked; it asks the user first): no contacts search before it, no asking which "
                "app; never discord_voice_call for that. If you didn't catch the "
                "request clearly, ask instead of guessing a tool.")

    # ------------------------------------------------------------ fast path
    def _words(self, key: str) -> set[str]:
        """yes_words / no_words as a lower-case set."""
        return {str(w).lower() for w in (self.config.get(f"automation.{key}") or [])}

    def _pending_live(self) -> bool:
        """True if a confirmation is waiting and hasn't expired."""
        if self._pending and time.monotonic() > self._pending["expires"]:
            self._pending = None
        return self._pending is not None

    def _route(self, text: str) -> tuple[str, dict[str, Any]] | None:
        """Which fast-path action a message is, with its arguments (None = let the LLM handle it)."""
        from automation import apps, routines

        stripped = text.strip()
        low = stripped.lower().strip(" .!?")
        if self._pending_live() and (low in self._words("yes_words") or low in self._words("no_words")):
            return ("confirm", {"yes": low in self._words("yes_words")})
        if (m := self._triggers.get("routine")) and (hit := m.match(stripped)):
            name = routines.resolve_routine_name(hit.group("name"))
            if name:
                return ("routine", {"name": name})
        for key, action in (("close_app", "close"), ("open_app", "open")):
            if (m := self._triggers.get(key)) and (hit := m.match(stripped)):
                app = apps.canonical_name(hit.group("app"))
                if app:
                    return (action, {"app": app})
        if (m := self._triggers.get("call_me")) and m.match(stripped):
            return ("call_me", {})
        if (m := self._triggers.get("list_apps")) and m.search(stripped):
            return ("list_apps", {})
        if (m := self._triggers.get("battery")) and m.search(stripped):
            return ("battery", {})
        if (m := self._triggers.get("volume")) and (hit := m.search(stripped)):
            return ("volume", {"percent": int(hit.group("percent"))})
        return None

    def can_handle(self, text: str) -> bool:
        """True for the fast-path phrases above (only when automation is enabled)."""
        if not self._enabled():
            return False
        try:
            return self._route(text) is not None
        except Exception as exc:
            logger.debug("Automation fast-path check failed: {}", exc)
            return False

    def _confirmable(self, result: Any, action: Callable[[], Any], label: str) -> str | None:
        """If `result` needs confirmation, remember `action` and return the question; else None."""
        if isinstance(result, dict) and result.get("needs_confirmation"):
            seconds = float(self.config.get("automation.pending_confirmation_seconds", 90))
            self._pending = {"action": action, "label": label, "expires": time.monotonic() + seconds}
            return str(result.get("message"))
        return None

    def _describe(self, kind: str, result: Any, args: dict[str, Any]) -> str:
        """Turn an action result into a spoken-style reply."""
        from automation import ERRORS

        if result is None or result is False:
            return self._msg("auto_failed", reason=ERRORS.last() or "unknown error")
        if kind == "open":
            return self._msg("auto_already_running" if result.get("already_running") else "auto_opened",
                             app=args["app"])
        if kind == "close":
            if result.get("note") == "not running":
                return self._msg("auto_not_running", app=args["app"])
            return self._msg("auto_close_partial" if result.get("still_running") else "auto_closed", app=args["app"])
        if kind == "routine":
            summary = f" {result['summary']}" if result.get("summary") and args["name"] != "shutdown" else ""
            return self._msg("auto_routine_done", name=args["name"], summary=summary)
        return str(result)

    async def handle(self, text: str, ctx: dict[str, Any]) -> str | None:
        """Run a fast-path action in a worker thread and return the reply (None = fall back to the LLM)."""
        from automation import apps, routines, system

        route = self._route(text)
        if route is None:
            return None
        kind, args = route

        if kind == "confirm":
            pending, self._pending = self._pending, None
            if pending is None:
                return self._msg("auto_nothing_pending")
            if not args["yes"]:
                return self._msg("cancelled")
            result = await asyncio.to_thread(pending["action"])
            return self._describe(pending["label"], result, pending.get("args", {})) \
                if pending["label"] in ("close", "routine") else str(result)

        if kind == "open":
            result = await asyncio.to_thread(apps.launch_app, args["app"])
            return self._describe("open", result, args)
        if kind == "close":
            result = await asyncio.to_thread(apps.close_app, args["app"])
            question = self._confirmable(result, lambda: apps.close_app(args["app"], confirmed=True), "close")
            if question:
                self._pending["args"] = args
                return question
            return self._describe("close", result, args)
        if kind == "routine":
            result = await asyncio.to_thread(routines.run_routine, args["name"])
            question = self._confirmable(result, lambda: routines.run_routine(args["name"], confirmed=True), "routine")
            if question:
                self._pending["args"] = args
                return question
            return self._describe("routine", result, args)
        if kind == "call_me":
            result = await asyncio.to_thread(routines.voice_call, self._msg("call_me_opening"))
            return str(result.get("status") or result.get("error"))
        if kind == "list_apps":
            running = await asyncio.to_thread(apps.list_running_apps)
            names = sorted({a["name"].removesuffix(".exe") for a in running or []}, key=str.lower)
            return self._msg("auto_apps_list", apps=", ".join(names) or "none")
        if kind == "battery":
            battery = await asyncio.to_thread(system.get_battery_status)
            if not battery:
                return self._describe("battery", None, args)
            state = " and charging" if battery["charging"] else (", plugged in" if battery["plugged_in"] else ", on battery")
            return self._msg("auto_battery", percent=battery["percent"], state=state)
        if kind == "volume":
            ok = await asyncio.to_thread(system.set_volume, args["percent"])
            return self._msg("auto_volume", percent=max(0, min(100, args["percent"]))) if ok \
                else self._describe("volume", None, args)
        return None


__all__ = ["AutomationSkill"]
