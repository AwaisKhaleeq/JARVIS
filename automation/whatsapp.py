"""
automation/whatsapp.py — send ONE WhatsApp message you approved, through the official
WhatsApp Desktop app (on screen, like you would). Nothing here talks to WhatsApp's servers,
logs in through WhatsApp Web, or modifies the app.

House rules, enforced in code (not just asked of the AI):

  1. Read back first. A message is never sent until JARVIS has read you the exact contact
     and the exact text and you said yes (confirmation rail: whatsapp_send_message is in
     tools.confirm_tools, and the yes must come in a later message from you).
  2. One at a time, never bulk. One contact and one message per send; lists of people are
     refused, a second send in the same request is refused, and the same text can't go to
     a different person within whatsapp.broadcast_window_minutes.
  3. Never auto-reply. A send needs a request from you (no routine, alert or "reply to
     everyone" can trigger one), and the generic typing / Enter tools refuse to type or
     press Enter in WhatsApp, so the rules can't be bypassed.

Each step is checked on screen (Windows OCR). If JARVIS can't confirm the right chat is
open, it stops BEFORE typing. After sending it looks for the message in the chat; if it
can't see it, it reports "unverified" instead of "sent".
"""

from __future__ import annotations

import difflib
import re
import threading
import time
from typing import Any

from loguru import logger

from automation import CFG, ERRORS, msg, needs_confirmation
from core.logger import log_action
from skills._common import safe_api

_LOCK = threading.Lock()
_SENT: list[dict[str, Any]] = []  # {"contact", "text", "at", "turn"} — recent sends (rules 2 and 3)


def _api(default: Any):
    """Shorthand for this module's safe_api decorator."""
    return safe_api("WhatsApp", ERRORS, lambda exc: None, default if callable(default) else (lambda: default))


def _norm(text: str) -> str:
    """Lowercase words only (for comparing OCR text)."""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (text or "").lower())).strip()


def _similar(a: str, b: str) -> float:
    """0..1 similarity of two short texts."""
    return difflib.SequenceMatcher(None, _norm(a), _norm(b)).ratio()


# ------------------------------------------------------------------ rules
def _check_rules(contact: str, message: str, on_screen: bool = False) -> str | None:
    """
    None if the send is allowed, else the reason it isn't (rules 2 and 3). `on_screen`: the chat
    name was read off the open chat (one chat by construction), so "&" or "," in it is just a name.
    """
    from core.guard import CURRENT_TURN

    if not contact.strip() or not message.strip():
        return msg("wa_need_contact_and_text")
    if not on_screen and re.search(
            r"[,;&/\n+]|\beveryone\b|\ball (?:my |of my )?(?:contacts|friends|chats)\b|\bgroup members\b", contact.lower()):
        return msg("wa_one_contact")
    if len(message) > int(CFG.get("whatsapp.max_message_chars", 2000)):
        return msg("wa_too_long")
    turn = CURRENT_TURN.get()
    if turn is None or not turn.text.strip():
        return msg("wa_needs_request")  # rule 3: only a request from you can send (never a routine/alert)
    window = float(CFG.get("whatsapp.broadcast_window_minutes", 60)) * 60
    now = time.monotonic()
    with _LOCK:
        for sent in _SENT:
            if sent["turn"] == turn.id:
                return msg("wa_one_per_request")
            if now - sent["at"] < window and _norm(sent["text"]) == _norm(message):
                if _norm(sent["contact"]) != _norm(contact):
                    return msg("wa_no_broadcast")
                return msg("wa_duplicate")  # the exact message already went to this person: never twice
    return None


# ------------------------------------------------------------- the window
def _window() -> tuple[int, tuple[int, int, int, int]] | None:
    """WhatsApp's main window handle and its screen rectangle."""
    import win32gui

    from automation import apps

    hwnd = apps._first_window("whatsapp", title_fallback=False)  # the Desktop app only, never a WhatsApp Web tab
    if hwnd is None:
        return None
    return hwnd, win32gui.GetWindowRect(hwnd)


def _open() -> tuple[int, tuple[int, int, int, int]] | None:
    """Bring WhatsApp to the front (starting it if needed)."""
    from automation import apps

    found = _window()
    if found is None:
        apps.launch_app("whatsapp")
        for _ in range(int(CFG.get("whatsapp.start_wait_seconds", 10)) * 2):
            time.sleep(0.5)
            found = _window()
            if found:
                break
    if found is None:
        return None
    apps.focus_app("whatsapp", title_fallback=False)
    time.sleep(0.6)
    found = _window()
    _WINDOW["hwnd"] = found[0] if found else None
    return found


_WINDOW = {"hwnd": None}


def _window_image(hwnd: int, rect: tuple[int, int, int, int]) -> Any | None:
    """WhatsApp's own window pixels (PrintWindow): exact window coordinates, unaffected by popups on top."""
    import ctypes

    import numpy as np
    import win32gui
    import win32ui

    width, height = rect[2] - rect[0], rect[3] - rect[1]
    if width <= 0 or height <= 0:
        return None
    hdc = win32gui.GetWindowDC(hwnd)
    mdc = win32ui.CreateDCFromHandle(hdc)
    sdc = mdc.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    try:
        bmp.CreateCompatibleBitmap(mdc, width, height)
        sdc.SelectObject(bmp)
        ok = ctypes.windll.user32.PrintWindow(hwnd, sdc.GetSafeHdc(), 2)  # PW_RENDERFULLCONTENT
        image = np.frombuffer(bmp.GetBitmapBits(True), dtype=np.uint8).reshape(height, width, 4)[:, :, :3].copy()
    finally:
        win32gui.DeleteObject(bmp.GetHandle())
        sdc.DeleteDC()
        mdc.DeleteDC()
        win32gui.ReleaseDC(hwnd, hdc)
    if not ok or float((image.sum(axis=2) > 30).mean()) < 0.05:
        return None  # nothing rendered (some apps don't support it): use the screen instead
    return image


def _snapshot(rect: tuple[int, int, int, int]) -> tuple[Any | None, list[dict[str, Any]]]:
    """WhatsApp's window pixels (BGR) and their OCR lines, positions relative to the window's top-left corner."""
    from automation.screen_control import _capture
    from vision import winocr

    if _WINDOW["hwnd"]:
        try:
            image = _window_image(_WINDOW["hwnd"], rect)
            if image is not None:
                return image, winocr.extract_lines(image)
        except Exception as exc:
            logger.debug("PrintWindow failed ({}); reading the screen", exc)
    frame, left, top = _capture()
    x0, y0, x1, y1 = rect
    crop = frame[max(0, y0 - top):max(0, y1 - top), max(0, x0 - left):max(0, x1 - left)].copy()
    return (crop, winocr.extract_lines(crop)) if crop.size else (None, [])


def _lines(rect: tuple[int, int, int, int]) -> list[dict[str, Any]]:
    """OCR lines inside WhatsApp's window, with positions relative to the window's top-left corner."""
    return _snapshot(rect)[1]


def _pane_split(lines: list[dict[str, Any]], width: int) -> int:
    """
    Where the chat list ends and the open chat begins: just past the chat list's widest line.
    (A fixed 30% was wrong on a maximised window: the header name sat at x=523 < 581.)
    """
    left = [l["x"] + l["w"] for l in lines if l["x"] < width * 0.2]
    return (max(left) + 10) if left else int(width * 0.3)


def _click(rect: tuple[int, int, int, int], line: dict[str, Any]) -> None:
    """Click the centre of an OCR line (window-relative coordinates)."""
    import pyautogui

    pyautogui.click(rect[0] + line["x"] + line["w"] // 2, rect[1] + line["y"] + line["h"] // 2)


def _paste(text: str) -> None:
    """Paste text (any language) at the cursor."""
    from automation.system import _paste as paste

    paste(text)


# --------------------------------------------------------- reading the UI
_SECTIONS = {"chats", "contacts", "groups", "messages", "groups in common", "contacts on whatsapp", "other contacts",
             "communities", "channels"}
_TIME_TAIL = re.compile(r"(\s+(\d{1,2}[:.]\d{2}(\s*[ap]m)?|yesterday|today|monday|tuesday|wednesday|thursday|friday|"
                        r"saturday|sunday|\d{1,2}/\d{1,2}/\d{2,4}|\d{1,3}(?=\s*$)))+\s*$", re.IGNORECASE)
# (a trailing 1-3 digit number is an unread-count badge; "BSCS 2022" keeps its year)


def _tail(text: str, contact: str = "") -> str:
    """A result/header line without its time / day / unread badge. If the wanted name itself ends in a
    number ("Ali 2"), a trailing number is part of the name and stays."""
    if re.search(r"\d\s*$", contact or ""):
        return re.sub(r"(\s+(\d{1,2}[:.]\d{2}(\s*[ap]m)?|yesterday|today|\d{1,2}/\d{1,2}/\d{2,4}))+\s*$", "", text,
                      flags=re.IGNORECASE).strip()
    return _TIME_TAIL.sub("", text).strip()


def _base(name: str) -> str:
    """A chat name for comparing: lower-case words, without "(BDS-B)"-style tags."""
    return _norm(re.sub(r"\(.*?\)", " ", name or ""))


def _same_chat(a: str, b: str) -> bool:
    """The same chat name (ignoring case, punctuation and "(tag)" suffixes): strict, no fuzzy matching."""
    return bool(_base(a)) and _base(a) == _base(b)


def _is_approved_chat(approved: str, opened: str) -> bool:
    """
    Is the chat that actually opened the one you approved? Same name, or WhatsApp's shorter saved name
    for it ("Afnan" for "Afnan Shahid"), or the same name with an OCR slip of one letter in a long name.
    NOT a longer / different name ("Ali Raza" for "Ali", "Sarah" for "Sara"): that's asked again.
    """
    a, o = _base(approved).split(), _base(opened).split()
    if not a or not o:
        return False
    if a == o or (len(o) < len(a) and a[:len(o)] == o):
        return True
    return len(" ".join(a)) >= 8 and _similar(" ".join(a), " ".join(o)) >= 0.92


def _header(lines: list[dict[str, Any]], width: int, height: int) -> list[dict[str, Any]]:
    """
    The open chat's header: the topmost line right of the chat list, plus the line just under it
    ('online' / the members of a group). Message bubbles near the top are not part of it.
    """
    split = _pane_split(lines, width)
    top = sorted((l for l in lines if l["x"] >= split and l["y"] < height * 0.15), key=lambda l: (l["y"], l["x"]))
    if not top:
        return []
    name = top[0]
    return [name] + [l for l in top[1:] if l["y"] <= name["y"] + 45 and abs(l["x"] - name["x"]) < 120]


def _header_zone(lines: list[dict[str, Any]], width: int, height: int) -> list[dict[str, Any]]:
    """Every line in the open chat's top bar (right of the chat list), top to bottom."""
    split = _pane_split(lines, width)
    return sorted((l for l in lines if l["x"] >= split and l["y"] < height * float(CFG.get("whatsapp.header_height", 0.12))),
                  key=lambda l: (l["y"], l["x"]))


def _header_matches(header: list[dict[str, Any]], contact: str, strict: bool = False) -> bool:
    """Is `contact`'s chat the one open? strict: the same name exactly (no fuzzy OCR tolerance)."""
    if strict:
        return any(_same_chat(_tail(l["text"], contact), contact) for l in header[:2])
    return any(_similar(_tail(l["text"], contact), contact) >= 0.85 or _norm(contact) == _norm(l["text"])
               for l in header[:2])


_UIA_NOT_NAMES = {"search", "menu", "voice call", "video call", "call", "audio call", "profile details", "new chat",
                  "minimize", "restore", "maximize", "close", "back", "more options", "attach", "emoji"}


def _uia_header() -> list[dict[str, Any]]:
    """
    The open chat's header row as WhatsApp tells Windows' accessibility layer (exact, no OCR or
    AI): the controls after its "Profile details" button = [chat name, (Voice call, Video call),
    Search, Menu]. [] if unavailable (no chat open, or an older WhatsApp).
    """
    hwnd = _WINDOW["hwnd"] or (_window() or (None,))[0]
    if not hwnd:
        return []
    try:
        from automation import uia

        return uia.row_after(hwnd, str(CFG.get("whatsapp.uia_header_anchor") or "Profile details"))
    except Exception as exc:
        logger.debug("WhatsApp UI Automation header read failed: {}", exc)
        return []


def _uia_chat_name() -> str:
    """The open chat's exact name (first named control after "Profile details"), or ''."""
    for item in _uia_header():
        name = item["name"].strip()
        if name and name.lower() not in _UIA_NOT_NAMES:
            return name
    return ""


def _chat_is_open(lines: list[dict[str, Any]], width: int, height: int, contact: str, strict: bool = False) -> bool:
    """
    `contact`'s chat is open: WhatsApp's own accessible chat name matches, or the name is in the
    header / anywhere in the top bar (OCR). The topmost OCR line isn't always the name: a banner
    above it was read as the header ('uz you navenl Deen…' while DABZ's chat was open).

    strict (deciding to type WITHOUT searching): the exact name only, so an open "Alia", "Ali Raza"
    or "BSCS 2023" is never taken for "Ali" / "BSCS 2022". When WhatsApp names the chat itself
    (accessibility), that name decides; OCR is only the fallback.
    """
    exact = _uia_chat_name()
    if exact:
        if strict:
            return _same_chat(exact, contact)
        if _similar(exact, contact) >= 0.85 or _same_chat(exact, contact):
            return True
    return (_header_matches(_header(lines, width, height), contact, strict)
            or any(_header_matches([l], contact, strict) for l in _header_zone(lines, width, height)))


def _header_is_short_name(header: list[dict[str, Any]], clicked: str) -> bool:
    """
    After clicking the result 'Afnan Shahid', WhatsApp's header may show the shorter saved name 'Afnan':
    the header's words are the first words of the clicked name. Only used for the result just clicked.
    """
    want = _norm(clicked).split()
    for line in header[:1]:
        words = _norm(_tail(line["text"], clicked)).split()
        if words and len(words) < len(want) and want[:len(words)] == words:
            return True
    return False


def _header_kind(header: list[dict[str, Any]], contact: str) -> str:
    """'group' (subtitle lists members / says group), 'contact' (online, last seen, typing...), '' unknown."""
    subtitle = " ".join(l["text"] for l in header if not (_similar(l["text"], contact) >= 0.85)).lower()
    if not subtitle.strip():
        return "contact"
    if "group" in subtitle or subtitle.count(",") >= 1 or re.search(r"\byou\b", subtitle):
        return "group"
    if re.search(r"online|last seen|typing|click here for contact info|business account", subtitle):
        return "contact"
    return ""


def _pick_result(results: list[dict[str, Any]], contact: str, kind: str) -> dict[str, Any] | str:
    """
    The search result for `contact`: section headings, message previews and description lines
    ("ASHI is also in this group") are ignored; the same name listed twice (Chats and Contacts)
    is one person; kind "contact" prefers the Contacts section, "group" the Groups/Chats ones.
    Returns the line to click, or the reason (str) nobody / several match.
    """
    section, items = "chats", []
    for line in sorted(results, key=lambda l: l["y"]):
        text = _norm(line["text"])
        if text in _SECTIONS:
            section = text
            continue
        if section == "messages":
            continue  # message previews, not chats
        name = _tail(line["text"], contact)
        score = 1.0 if _same_chat(name, contact) else _similar(name, contact)  # "X (BDS-B)" for "X" is exact
        words, want = _norm(name).split(), _norm(contact).split()
        if (score < 0.85 and want and words[:len(want)] == want and len(words) <= len(want) + 2
                and not set(words) & {"is", "also", "in", "this", "group", "the", "you", "and", "are", "was"}):
            score = 0.86  # "Ali" -> "Ali Khan": a name that starts with it (not a description sentence)
        if score >= float(CFG.get("whatsapp.name_match", 0.85)):
            items.append({"line": line, "name": _norm(name), "section": section, "score": score})
    if not items:
        return msg("wa_contact_not_found").format(contact=contact)
    if kind == "contact" and any(i["section"].startswith("contacts") for i in items):
        items = [i for i in items if i["section"].startswith("contacts")]
    if kind == "group" and any(i["section"] in ("groups", "groups in common", "chats") for i in items):
        items = [i for i in items if i["section"] in ("groups", "groups in common", "chats")]
    exact = [i for i in items if i["score"] >= 0.99]
    pool = exact or items
    if len({i["name"] for i in pool}) > 1:
        return msg("wa_ambiguous").format(names=", ".join(sorted({i["line"]["text"] for i in pool}))[:200])
    return pool[0]["line"]  # one name (listed once or several times): the top one


def _open_chat(contact: str, kind: str = "") -> tuple[tuple[int, int, int, int], list[dict[str, Any]], int, int, str] | None:
    """
    Steps 0-3 shared by sending and calling: bring WhatsApp up, open `contact`'s chat (search if it
    isn't open) and CONFIRM from the header that it's the right chat and kind. Returns
    (window rect, OCR lines, width, height, the opened chat's name), or None with the reason in ERRORS.
    """
    import pyautogui

    found = _open()
    if found is None:
        ERRORS.record(msg("wa_not_open"))
        return None
    _hwnd, rect = found
    width, height = rect[2] - rect[0], rect[3] - rect[1]
    kind = str(kind or "").lower().strip()
    kind = kind if kind in ("contact", "group") else ""

    lines = _lines(rect)
    clicked = ""  # the name on the search result that was clicked (also accepted in the header)
    if _chat_is_open(lines, width, height, contact, strict=True):
        pass  # 0. exactly that chat is already open: type there, no search
    else:
        search = next((l for l in lines if "search" in l["text"].lower() and l["x"] < width * 0.45 and l["y"] < height * 0.3), None)
        search_y = search["y"] + search["h"] if search else int(height * 0.15)

        def find(name: str) -> dict[str, Any] | str:
            """1. Type `name` into WhatsApp's search; 2. pick the matching chat (left pane, below the box)."""
            if search:
                _click(rect, search)
            else:
                pyautogui.hotkey("ctrl", "f")
            time.sleep(0.3)
            pyautogui.hotkey("ctrl", "a")
            _paste(name)
            time.sleep(float(CFG.get("whatsapp.search_wait_seconds", 1.5)))
            not_found = msg("wa_contact_not_found").format(contact=name)
            for attempt in range(int(CFG.get("whatsapp.read_attempts", 3))):  # results can still be loading
                results = _lines(rect)
                split = _pane_split(results, width)
                found = _pick_result([l for l in results if l["x"] < split and l["y"] > search_y + 10], name, kind)
                if not isinstance(found, str) or found != not_found:
                    return found
                time.sleep(float(CFG.get("whatsapp.retry_wait_seconds", 0.8)))
            return found

        pick = find(contact)
        if isinstance(pick, str) and pick == msg("wa_contact_not_found").format(contact=contact):
            # Misheard / misspelt ("Munib" for "Muneeb Qureshi (BDS-B)"): try the closest name in your
            # contacts and saved facts before giving up.
            for alternative in _resolve_name(contact):
                retry = find(alternative)
                if not isinstance(retry, str):
                    logger.info("WhatsApp: no chat called {!r}; found {!r} instead", contact, alternative)
                    pick, contact = retry, alternative
                    break
        if isinstance(pick, str):
            pyautogui.press("esc")
            ERRORS.record(pick)
            return None
        clicked = _tail(pick["text"], contact)
        _click(rect, pick)
        time.sleep(1.0)
        lines = _lines(rect)

    # 3. Make sure the right chat (and the right kind: person or group) is open BEFORE typing anything.
    #    The chat can take a moment to open (the 3rd send in a row got stuck here): re-read a few times.
    header = _header(lines, width, height)
    for attempt in range(int(CFG.get("whatsapp.read_attempts", 3))):
        if _chat_is_open(lines, width, height, contact) or (clicked and (_chat_is_open(lines, width, height, clicked)
                                                                         or _header_is_short_name(header, clicked))):
            break
        time.sleep(float(CFG.get("whatsapp.retry_wait_seconds", 0.8)))
        lines = _lines(rect)
        header = _header(lines, width, height)
    else:
        seen = header[0]["text"] if header else ""
        logger.info("WhatsApp: open chat header reads {!r}, wanted {!r}", seen, contact)
        ERRORS.record(msg("wa_chat_not_confirmed").format(contact=contact)
                      + (msg("wa_chat_seen").format(seen=seen) if seen else ""))
        return None
    opened_kind = _header_kind(header, contact)
    if kind and opened_kind and opened_kind != kind:
        ERRORS.record(msg("wa_wrong_kind").format(contact=contact, kind=kind, other=opened_kind))
        return None
    # The chat's real name: WhatsApp's own (exact) when it gives one, else the result that was clicked.
    return rect, lines, width, height, (_uia_chat_name() or clicked or contact)


_NAMES: dict[str, Any] = {"at": 0.0, "names": []}


def _known_names() -> list[str]:
    """
    Names to correct a misheard one against: Google (main) and iCloud contacts, plus capitalised
    names in saved facts ("Muneeb Qureshi is spelled M-U-N-E-E-B"). Cached for 10 minutes.
    """
    if _NAMES["names"] and time.monotonic() - _NAMES["at"] < float(CFG.get("whatsapp.names_cache_seconds", 600)):
        return _NAMES["names"]
    names: list[str] = []
    limit = int(CFG.get("whatsapp.contacts_scan_max", 2000))
    try:
        from skills.google import contacts as google_contacts

        names += [c.get("name", "") for c in google_contacts.list_contacts(max_results=limit) or []]
    except Exception as exc:
        logger.debug("Google contacts unavailable for name matching: {}", exc)
    try:
        from skills.icloud import contacts as icloud_contacts

        names += [c.get("name", "") for c in icloud_contacts.list_contacts(max_results=limit) or []]
    except Exception as exc:
        logger.debug("iCloud contacts unavailable for name matching: {}", exc)
    try:
        from skills.memory import list_facts

        for fact in list_facts() or []:
            names += re.findall(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+", str(fact))
    except Exception as exc:
        logger.debug("Saved facts unavailable for name matching: {}", exc)
    seen: set[str] = set()
    _NAMES["names"] = [n for n in names if n and n != "(no name)" and not (_norm(n) in seen or seen.add(_norm(n)))]
    _NAMES["at"] = time.monotonic()
    return _NAMES["names"]


def _resolve_name(contact: str) -> list[str]:
    """
    Close spellings of `contact` among known names, best first (at most 2 to try). "Munib Qureshi"
    -> ["Muneeb Qureshi (BDS-B)", "Muneeb Qureshi"]. [] when nothing is close or it's ambiguous.
    """
    want = _norm(contact).split()
    if not want:
        return []
    scored: dict[str, float] = {}
    for name in _known_names():
        base = re.sub(r"\s*\(.*?\)\s*", " ", name).strip()  # drop "(BDS-B)"-style tags for comparing
        words = _norm(base).split()
        if not words or words == want:
            continue
        full = _similar(base, contact)
        prefix = difflib.SequenceMatcher(None, " ".join(words[:len(want)]), " ".join(want)).ratio()
        score = max(full, prefix if len(words) >= len(want) else 0.0)
        if score >= float(CFG.get("whatsapp.resolve_match", 0.78)):
            scored[name] = max(score, scored.get(name, 0.0))
    ranked = sorted(scored.items(), key=lambda kv: -kv[1])
    if not ranked:
        return []
    if len(ranked) > 1 and ranked[0][1] - ranked[1][1] < 0.04 and \
            _norm(re.sub(r"\(.*?\)", "", ranked[0][0])) != _norm(re.sub(r"\(.*?\)", "", ranked[1][0])):
        logger.info("WhatsApp: {!r} is close to several names ({}); not guessing", contact,
                    ", ".join(n for n, _ in ranked[:3]))
        return []
    best = ranked[0][0]
    plain = re.sub(r"\s*\(.*?\)\s*", " ", best).strip()
    return [best] + ([plain] if plain != best else [])


# ------------------------------------------------------------------- tool
@_api(default=None)
def send_message(contact: str, message: str, kind: str = "", confirmed: bool = False) -> dict[str, Any] | None:
    """
    Send ONE WhatsApp message through WhatsApp Desktop.

    Parameters:
        contact: the chat's name exactly as it appears in WhatsApp (one person or group).
        message: the exact text to send.
        kind:    "contact" (a person) or "group" when the user said which; "" = either.

    Returns: {"status": "sent" | "unverified", "contact", "message"}; a needs-confirmation dict
    (contact + exact text) the first time; None with the reason when a rule or a check stops it.
    """
    contact, message = str(contact or "").strip(), str(message or "").strip()
    problem = _check_rules(contact, message)
    if problem:
        ERRORS.record(problem)
        return None
    if not confirmed:  # rule 1: read the exact contact and text back, then wait for the yes
        return needs_confirmation(msg("wa_confirm").format(contact=contact, message=message),
                                  contact=contact, exact_text=message)
    opened = _open_chat(contact, kind)
    if opened is None:
        return None
    rect, lines, width, height, name = opened
    if not _is_approved_chat(contact, name):
        # The chat that opened isn't the one you approved ("Sarah" for "Sara", a corrected misheard
        # name): nothing is typed; you're asked again with the real name.
        logger.info("WhatsApp: approved {!r} but the chat is {!r}; asking again", contact, name)
        return needs_confirmation(msg("wa_confirm_found").format(found=name, said=contact, message=message),
                                  contact=name, exact_text=message, hold_args={"contact": name})
    return _type_and_send(rect, lines, width, height, name, message)


def _type_and_send(rect: tuple[int, int, int, int], lines: list[dict[str, Any]], width: int, height: int,
                   contact: str, message: str) -> dict[str, Any]:
    """Steps 4-5: type into the open chat's compose box, press Enter, and look for it in the chat."""
    import pyautogui

    from core.guard import CURRENT_TURN

    # 4. Type the message into the compose box and send.
    compose = next((l for l in lines if "type a message" in l["text"].lower() and l["y"] > height * 0.7), None)
    if compose:
        _click(rect, compose)
    else:
        pyautogui.click(rect[0] + int(width * 0.65), rect[1] + height - 45)
    time.sleep(0.3)
    _paste(message)
    time.sleep(0.3)
    pyautogui.press("enter")
    turn = CURRENT_TURN.get()
    with _LOCK:
        _SENT.append({"contact": contact, "text": message, "at": time.monotonic(), "turn": turn.id if turn else 0})
        del _SENT[:-50]

    # 5. Check it appears in the chat.
    time.sleep(float(CFG.get("whatsapp.verify_wait_seconds", 1.5)))
    tail = _norm(message)[-40:]
    after = _lines(rect)
    split = _pane_split(after, width)
    chat = " ".join(_norm(l["text"]) for l in after if l["x"] >= split and l["y"] > height * 0.15)
    seen = bool(tail) and (tail in chat or difflib.SequenceMatcher(None, tail, chat).find_longest_match(
        0, len(tail), 0, len(chat)).size >= max(8, int(len(tail) * 0.8)))
    status = "sent" if seen else "unverified"
    log_action("automation", "WhatsApp message", contact=contact, chars=len(message), status=status)
    out = {"status": status, "contact": contact, "message": message}
    if not seen:
        out["note"] = msg("wa_unverified")
    return out


# ------------------------------------------------------ the chat already open
_OPEN_CHAT: dict[str, Any] = {}  # what was on screen when you were asked (name, header OCR, fingerprint, text, at)


def _header_strip(image: Any, lines: list[dict[str, Any]], width: int, height: int) -> Any:
    """The open chat's top bar (right of the chat list): the pixels the name is read from."""
    split = _pane_split(lines, width)
    return image[: int(height * float(CFG.get("whatsapp.header_height", 0.12))), split:].copy()


def _fingerprint(strip: Any) -> Any:
    """A tiny grey copy of the name row (left half of the top bar) to notice the chat changing."""
    import cv2
    import numpy as np

    row = strip[: max(1, int(strip.shape[0] * 0.6)), : max(1, strip.shape[1] // 2)]
    return cv2.resize(cv2.cvtColor(row, cv2.COLOR_BGR2GRAY), (96, 12), interpolation=cv2.INTER_AREA).astype(np.float32)


def _vision_chat_name(strip: Any) -> str:
    """Gemini reads the chat name off the top bar when OCR can't ('' if no chat is open / no answer)."""
    import base64
    import io

    from PIL import Image

    from core.llm import get_ladder

    image = Image.fromarray(strip[:, :, ::-1])
    image.thumbnail((1280, 1280))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    try:
        reply, _rung = get_ladder(CFG.config).create_sync(
            require_vision=True, timeout=float(CFG.get("whatsapp.read_name_timeout_seconds", 15)), max_rungs=3,
            rest_on_timeout=False, max_tokens=60, temperature=0,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": str(CFG.get("whatsapp.read_name_prompt"))},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()}},
            ]}])
    except Exception as exc:
        logger.warning("Couldn't read the WhatsApp chat name with vision: {}", str(exc)[:120])
        return ""
    name = (reply.choices[0].message.content or "").strip().strip('"\'` .').splitlines()[0:1]
    name = name[0].strip() if name else ""
    return "" if not name or name.upper() == "NONE" or len(name) > 80 else name


def _read_open_chat(expected: str) -> dict[str, Any] | None:
    """
    Bring WhatsApp up WITHOUT searching and read which chat is open. Returns {rect, lines, width,
    height, name, ocr, fp}, or None with the reason in ERRORS (no chat open / a different one).
    """
    found = _open()
    if found is None:
        ERRORS.record(msg("wa_not_open"))
        return None
    rect = found[1]
    width, height = rect[2] - rect[0], rect[3] - rect[1]
    image, lines = _snapshot(rect)
    if image is None:
        ERRORS.record(msg("wa_no_open_chat"))
        return None
    header = _header(lines, width, height)
    ocr = _TIME_TAIL.sub("", header[0]["text"]).strip() if header else ""
    strip = _header_strip(image, lines, width, height)
    if expected and _chat_is_open(lines, width, height, expected):
        name = expected
    else:
        name = _uia_chat_name() or _vision_chat_name(strip)  # OCR alone misread this header before
        if expected and name and not (_similar(name, expected) >= 0.8 or _norm(expected) in _norm(name)):
            ERRORS.record(msg("wa_open_chat_mismatch").format(expected=expected, seen=name))
            return None
    if not name:
        ERRORS.record(msg("wa_no_open_chat"))
        return None
    return {"rect": rect, "lines": lines, "width": width, "height": height, "name": name, "ocr": ocr,
            "fp": _fingerprint(strip)}


@_api(default=None)
def send_to_open_chat(message: str, expected_chat: str = "", confirmed: bool = False) -> dict[str, Any] | None:
    """
    Send ONE WhatsApp message in the chat that is ALREADY OPEN in WhatsApp Desktop (no search).

    Parameters:
        message:       the exact text to send.
        expected_chat: the chat the user thinks is open (optional); if a different chat is open, nothing is sent.

    The first call reads the open chat's name off the screen and asks (read back: chat + exact text).
    After your yes it checks the SAME chat is still open before typing. Returns {"status": "sent" |
    "unverified", "contact", "message"}; None with the reason when a rule or a check stops it.
    """
    message, expected = str(message or "").strip(), str(expected_chat or "").strip()
    if not confirmed:
        seen = _read_open_chat(expected)
        if seen is None:
            return None
        problem = _check_rules(seen["name"], message, on_screen=True)
        if problem:
            ERRORS.record(problem)
            return None
        _OPEN_CHAT.clear()
        _OPEN_CHAT.update(name=seen["name"], ocr=seen["ocr"], fp=seen["fp"], message=message, at=time.monotonic())
        return needs_confirmation(msg("wa_open_confirm").format(contact=seen["name"], message=message),
                                  open_chat=seen["name"], exact_text=message)

    asked = dict(_OPEN_CHAT)
    _OPEN_CHAT.clear()
    if not asked or asked.get("message") != message or time.monotonic() - asked["at"] > float(
            CFG.config.get("tools.confirm_expiry_seconds", 300)):
        ERRORS.record(msg("wa_open_ask_again"))
        return None
    problem = _check_rules(asked["name"], message, on_screen=True)
    if problem:
        ERRORS.record(problem)
        return None
    import numpy as np

    found = _open()
    if found is None:
        ERRORS.record(msg("wa_not_open"))
        return None
    rect = found[1]
    width, height = rect[2] - rect[0], rect[3] - rect[1]
    image, lines = _snapshot(rect)
    if image is None:
        ERRORS.record(msg("wa_no_open_chat"))
        return None
    # Still the chat you approved? Same header text, same-looking name row, or its name in the top bar.
    header = _header(lines, width, height)
    ocr = _TIME_TAIL.sub("", header[0]["text"]).strip() if header else ""
    strip = _header_strip(image, lines, width, height)
    fp = _fingerprint(strip)
    same = ((asked["ocr"] and _similar(ocr, asked["ocr"]) >= 0.9)
            or float(np.mean(np.abs(fp - asked["fp"]))) <= float(CFG.get("whatsapp.same_chat_pixel_diff", 6))
            or _chat_is_open(lines, width, height, asked["name"]))
    if not same:
        now = _uia_chat_name() or _vision_chat_name(strip)
        same = bool(now) and (_similar(now, asked["name"]) >= 0.8 or _norm(asked["name"]) in _norm(now))
    if not same:
        logger.info("WhatsApp: open chat changed since you confirmed (was {!r})", asked["name"])
        ERRORS.record(msg("wa_open_chat_changed").format(contact=asked["name"]))
        return None
    return _type_and_send(rect, lines, width, height, asked["name"], message)


# --------------------------------------------------------------- reading a chat
# A bubble's time as OCR reads it: "12:17 am", "1217 am" (colon lost), "8:49 p" (cut off), "22:40".
_T = r"(?:\d{1,2}[:.]?\d{2}\s*[ap]\.?\s?m?\.?|\d{1,2}[:.]\d{2})"
_TIME_ONLY = re.compile(rf"^\s*({_T})\s*[✓✔√v/]*\s*$", re.IGNORECASE)
_TIME_END = re.compile(rf"\s+({_T})\s*[✓✔√v/]*\s*$", re.IGNORECASE)
_DAY_MARK = re.compile(r"^(today|yesterday|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
                       r"\d{1,2}\s?\w+\s?\d{4}|(?=[\d/Il|]{8,10}$)[\d/Il|]*/[\d/Il|]*)$", re.IGNORECASE)  # "07110/2026" = 07/10/2026 misread
def _clock(text: str) -> str:
    """OCR time -> readable: '1217 am' -> '12:17 am', '8:49 p' -> '8:49 pm'."""
    text = re.sub(r"^(\d{1,2})(\d{2})(?=\s*[ap])", r"\1:\2", text.strip(), flags=re.IGNORECASE)
    return re.sub(r"([ap])\.?$", r"\1m", text, flags=re.IGNORECASE)


_NOT_A_MESSAGE = re.compile(r"(you )?deleted this message|this message was deleted|^\W*$", re.IGNORECASE)


def _bubbles(lines: list[dict[str, Any]], width: int, height: int) -> list[dict[str, Any]]:
    """
    OCR lines of the message area -> messages [{from: you|them, text, time}] and day markers
    [{day}], top to bottom. Your bubbles sit on the right, theirs on the left.
    """
    split = _pane_split(lines, width)
    top, bottom = height * float(CFG.get("whatsapp.header_height", 0.12)), height * 0.9
    area = sorted((l for l in lines if l["x"] >= split and top < l["y"] < bottom), key=lambda l: (l["y"], l["x"]))
    pane = max(1, width - split)
    out: list[dict[str, Any]] = []
    last_y, last_side = -1e9, ""
    for line in area:
        text = line["text"].strip()
        if not text:
            continue
        centre = (line["x"] + line["w"] / 2 - split) / pane
        if _DAY_MARK.match(text) and 0.35 < centre < 0.65:
            out.append({"day": text})
            last_side = ""
            continue
        side = "you" if centre > 0.55 else "them"
        time_only = _TIME_ONLY.match(text)
        if time_only:
            if out and "text" in out[-1]:
                out[-1]["time"] = _clock(time_only.group(1))  # the timestamp under a bubble
            continue  # (a time at the very top belongs to a bubble scrolled out of view)
        stamp = _TIME_END.search(text)
        if stamp:
            text = text[:stamp.start()].strip()
        if _NOT_A_MESSAGE.search(text):
            last_side = ""
            continue
        same = out and "text" in out[-1] and side == last_side and line["y"] - last_y < line["h"] * 2.2 \
            and not out[-1].get("time")
        if same:
            out[-1]["text"] += " " + text
        else:
            out.append({"from": side, "text": text})
        if stamp:
            out[-1]["time"] = _clock(stamp.group(1))
        last_y, last_side = line["y"] + line["h"], side
    return out


@_api(default=None)
def read_chat(contact: str = "", pages: int = 1) -> dict[str, Any] | None:
    """
    Read the latest messages of a WhatsApp chat on screen (nothing is sent or changed).

    Parameters:
        contact: the chat to open and read ("" = the chat that's open now).
        pages:   how many screens to read, newest first (each extra one scrolls up; max 5).

    Returns {"chat", "messages": [{from: you|them, text, time} | {day}], "note"} or None.
    """
    import pyautogui

    pages = max(1, min(int(pages or 1), int(CFG.get("whatsapp.read_max_pages", 5))))
    if str(contact or "").strip():
        opened = _open_chat(str(contact).strip())
        if opened is None:
            return None
        rect, name = opened[0], opened[4]
    else:
        found = _open()
        if found is None:
            ERRORS.record(msg("wa_not_open"))
            return None
        rect = found[1]
        name = _uia_chat_name()
        if not name:
            ERRORS.record(msg("wa_no_open_chat"))
            return None
    width, height = rect[2] - rect[0], rect[3] - rect[1]
    screens: list[list[dict[str, Any]]] = []
    scrolled = 0
    mouse = pyautogui.position()
    try:
        for page in range(pages):
            lines = _lines(rect)
            screens.insert(0, _bubbles(lines, width, height))  # older screens go first
            if page < pages - 1:
                split = _pane_split(lines, width)
                pyautogui.moveTo(rect[0] + split + (width - split) // 2, rect[1] + height // 2)
                pyautogui.scroll(int(CFG.get("whatsapp.read_scroll_clicks", 10)))
                scrolled += 1
                time.sleep(float(CFG.get("whatsapp.read_scroll_wait_seconds", 1.0)))
    finally:
        if scrolled:  # back to the newest messages, mouse back where it was
            pyautogui.scroll(-int(CFG.get("whatsapp.read_scroll_clicks", 10)) * scrolled)
        pyautogui.moveTo(*mouse)
    messages: list[dict[str, Any]] = []
    for screen in screens:  # screens overlap a little when scrolling: drop repeats at the seams
        for item in screen:
            if item in messages[-8:]:
                continue
            messages.append(item)
    log_action("automation", "WhatsApp chat read", chat=name, messages=len(messages), pages=pages)
    return {"chat": name, "messages": messages[-int(CFG.get("whatsapp.read_max_messages", 80)):],
            "note": msg("wa_read_note")}


def is_whatsapp_window(title: str) -> bool:
    """True if a window title is WhatsApp's (used to stop the generic typing tools there)."""
    return "whatsapp" in (title or "").lower()


# ------------------------------------------------------------------- calls
_CALLS: list[dict[str, Any]] = []  # {"contact", "at", "turn"} — recent calls (one per request, no redial loops)
_IN_CALL = re.compile(r"\b(calling|ringing|connecting|end call|unanswered|call ended|mute)\b", re.IGNORECASE)


def _call_rules(contact: str) -> str | None:
    """None if the call is allowed: one named chat, asked for by you, one call per request."""
    from core.guard import CURRENT_TURN

    if not contact.strip():
        return msg("wa_call_need_contact")
    if re.search(r"[,;&/\n+]|\beveryone\b|\ball (?:my |of my )?(?:contacts|friends|chats)\b", contact.lower()):
        return msg("wa_one_contact")
    turn = CURRENT_TURN.get()
    if turn is None or not turn.text.strip():
        return msg("wa_call_needs_request")  # only your request starts a call (never a routine/alert)
    with _LOCK:
        if any(c["turn"] == turn.id for c in _CALLS):
            return msg("wa_call_one_per_request")
    return None


def _press_uia_call_button(rect: tuple[int, int, int, int], video: bool) -> bool:
    """Press the header's voice/video call button through UI Automation. True if pressed."""
    names = [str(n).lower() for n in (CFG.get("whatsapp.uia_video_call_names" if video else "whatsapp.uia_voice_call_names") or [])]
    try:
        from automation import uia

        row = _uia_header()  # the open chat's header only (never the "Calls" tab on the left)
        found = sorted((b for b in row if b["name"].strip().lower() in names),
                       key=lambda b: names.index(b["name"].strip().lower()))
        if found and uia.press(found[0]):
            logger.info("WhatsApp: pressed '{}' (UI Automation)", found[0]["name"])
            return True
        logger.info("WhatsApp: header shows {}; no {} button there, using vision",
                    [b["name"] for b in row], "/".join(names))
    except Exception as exc:
        logger.debug("WhatsApp UI Automation call button failed: {}", exc)
    return False


def _find_call_button(rect: tuple[int, int, int, int], video: bool) -> tuple[int, int] | None:
    """
    The voice (phone) or video (camera) call icon at the right end of the chat header. The icons
    have no text, so Gemini finds it on a crop of just that strip (no messages are sent to it).
    Returns screen coordinates, or None.
    """
    from automation.screen_control import _capture, _vision_locate

    width, height = rect[2] - rect[0], rect[3] - rect[1]
    image = _window_image(_WINDOW["hwnd"], rect) if _WINDOW["hwnd"] else None
    if image is None:
        frame, left, top = _capture()
        image = frame[max(0, rect[1] - top):max(0, rect[3] - top), max(0, rect[0] - left):max(0, rect[2] - left)]
    x0 = int(width * float(CFG.get("whatsapp.call_strip_from", 0.6)))
    strip = image[: int(height * float(CFG.get("whatsapp.call_strip_height", 0.12))), x0:].copy()
    target = str(CFG.get("whatsapp.video_call_target" if video else "whatsapp.voice_call_target"))
    spot = _vision_locate(strip, target)
    if spot is None:
        return None
    return rect[0] + x0 + spot["x"], rect[1] + spot["y"]


@_api(default=None)
def call(contact: str, kind: str = "", video: bool = False, confirmed: bool = False) -> dict[str, Any] | None:
    """
    Start ONE WhatsApp voice call (video=True: video call) through WhatsApp Desktop.

    Opens `contact`'s chat with the same checks as sending (right chat and kind confirmed from
    the header), clicks the call icon, and looks for the call screen ("Calling", "Ringing").
    Returns {"status": "calling" | "unverified", "contact", "type"}; a needs-confirmation dict
    the first time; None with the reason when a rule or a check stops it.
    """
    import pyautogui

    from automation.screen_control import _capture
    from core.guard import CURRENT_TURN
    from vision import winocr

    contact = str(contact or "").strip()
    kind = str(kind or "").lower().strip()
    video = bool(video) and str(video).lower() not in ("false", "0", "no")
    problem = _call_rules(contact)
    if problem:
        ERRORS.record(problem)
        return None
    call_type = "video" if video else "voice"
    if not confirmed:  # a call reaches another person: read it back and wait for the yes
        return needs_confirmation(msg("wa_call_confirm").format(contact=contact, type=call_type),
                                  contact=contact, call_type=call_type)
    opened = _open_chat(contact, kind)
    if opened is None:
        return None
    rect, name = opened[0], opened[4]  # the chat actually opened (a misheard name may have been corrected)
    if not _is_approved_chat(contact, name):
        logger.info("WhatsApp: approved a call to {!r} but the chat is {!r}; asking again", contact, name)
        return needs_confirmation(msg("wa_call_confirm_found").format(found=name, said=contact, type=call_type),
                                  contact=name, call_type=call_type, hold_args={"contact": name})
    contact = name

    # The call icons have no text. WhatsApp names them for Windows' accessibility layer, so they're
    # found and pressed exactly that way; Gemini vision on a screenshot is only the fallback (it
    # failed whenever Google was overloaded).
    pressed = _press_uia_call_button(rect, video)
    if not pressed:
        try:
            spot = _find_call_button(rect, video)
        except Exception as exc:
            logger.warning("Couldn't locate the WhatsApp call button: {}", str(exc)[:120])
            spot = None
        if spot is None:
            ERRORS.record(msg("wa_call_button_not_found").format(contact=contact, type=call_type))
            return None
        pyautogui.click(*spot)
    turn = CURRENT_TURN.get()
    with _LOCK:
        _CALLS.append({"contact": contact, "at": time.monotonic(), "turn": turn.id if turn else 0})
        del _CALLS[:-20]

    # Some versions open a small menu (Voice call / Video call) instead of calling at once.
    time.sleep(1.0)
    want = "video call" if video else "voice call"
    menu = next((l for l in _lines(rect) if _norm(l["text"]) == want), None)
    if menu:
        _click(rect, menu)

    # The call screen (its own window or a panel) says Calling / Ringing / End call.
    started = False
    deadline = time.monotonic() + float(CFG.get("whatsapp.call_verify_seconds", 5))
    while time.monotonic() < deadline and not started:
        time.sleep(1.0)
        frame, _left, _top = _capture()
        started = any(_IN_CALL.search(l["text"]) for l in winocr.extract_lines(frame))
    status = "calling" if started else "unverified"
    log_action("automation", "WhatsApp call", contact=contact, type=call_type, status=status)
    out = {"status": status, "contact": contact, "type": call_type}
    if not started:
        out["note"] = msg("wa_call_unverified")
    return out
