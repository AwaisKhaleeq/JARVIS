"""
automation/agent_browser.py — JARVIS's own browser: a separate Chrome it drives through the
Chrome DevTools Protocol (Playwright), like Antigravity's built-in browser.

  * Its own profile (automation.agent_browser.profile_dir): none of your logins, tabs or history,
    and your Chrome can't see it. Log in to sites there once; it remembers them.
  * Pages are read as DATA, not pixels: every visible link, button and field gets a number
    ([12] button "Sign in") and JARVIS acts on that number: click, type, select. No screenshots
    or Gemini needed to find things, and your mouse is never touched.
  * Read / scrape: the page's text and links. Screenshots are saved for UI testing.

Safety: page content is other people's words (marked untrusted in the prompt); clicks on
irreversible-looking things (pay, delete, send... automation.risky_click_words) ask first;
JARVIS never types into password fields (you log in yourself in its window); blocked_domains
are refused. One Playwright worker thread owns the browser (Playwright isn't thread-safe).
"""

from __future__ import annotations

import concurrent.futures
import queue
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from loguru import logger

from automation import CFG, ERRORS, msg, needs_confirmation
from core.logger import log_action
from skills._common import safe_api

_SNAPSHOT_JS = r"""
(limit) => {
  const sel = 'a[href],button,input,select,textarea,summary,[role=button],[role=link],[role=tab],[role=menuitem],' +
              '[role=checkbox],[role=radio],[role=option],[role=switch],[role=combobox],[contenteditable=""],' +
              '[contenteditable=true],[onclick]';
  document.querySelectorAll('[data-jarvis-ref]').forEach(e => e.removeAttribute('data-jarvis-ref'));
  const out = []; let n = 0;
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect(), st = getComputedStyle(el);
    if (r.width < 2 || r.height < 2 || st.visibility === 'hidden' || st.display === 'none' || el.disabled) continue;
    if (r.bottom < -innerHeight || r.top > innerHeight * 3) continue;   // near the visible part of the page
    const tag = el.tagName.toLowerCase(), type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && type === 'hidden') continue;
    n++; el.setAttribute('data-jarvis-ref', String(n));
    let label = el.getAttribute('aria-label') || (tag === 'input' || tag === 'textarea' ? '' : el.innerText) ||
                el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('alt') ||
                el.getAttribute('name') || (el.labels && el.labels[0] ? el.labels[0].innerText : '') || '';
    label = String(label).trim().replace(/\s+/g, ' ').slice(0, 80);
    let value = '';
    if (type === 'password') { value = '(password field)'; }
    else if (tag === 'input' || tag === 'textarea') { value = String(el.value || '').slice(0, 60); }
    else if (tag === 'select') { value = el.options[el.selectedIndex] ? el.options[el.selectedIndex].text : ''; }
    out.push({ref: n, tag, type, role: el.getAttribute('role') || '', label, value,
              href: tag === 'a' ? String(el.getAttribute('href') || '').slice(0, 100) : '',
              checked: el.checked === true, in_view: r.top >= 0 && r.bottom <= innerHeight});
    if (n >= limit) break;
  }
  return out;
}
"""


class _Refused(Exception):
    """A rule stopped the action; the message is for the user (raised on the browser thread)."""


def _classify(exc: Exception) -> str | None:
    """Errors happen on the browser thread, so they come back as exceptions: turn them into messages."""
    if isinstance(exc, (_Refused, LookupError)):
        return str(exc)
    name = type(exc).__name__
    if "Timeout" in name:
        return msg("browser_timeout")
    if "Executable doesn't exist" in str(exc) or "channel" in str(exc).lower() and "not found" in str(exc).lower():
        return msg("browser_no_chrome")
    return None


def _api(default: Any):
    """safe_api for this module."""
    return safe_api("Browser", ERRORS, _classify, default if callable(default) else (lambda: default))


def _cfg(key: str, default: Any = None) -> Any:
    """automation.agent_browser.<key>."""
    return CFG.get(f"agent_browser.{key}", default)


class _Worker:
    """The one thread that owns Playwright and JARVIS's Chrome; tools hand it jobs."""

    def __init__(self) -> None:
        self._jobs: "queue.Queue[tuple[Callable[[], Any], concurrent.futures.Future] | None]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.pw: Any = None
        self.context: Any = None
        self.page: Any = None

    def run(self, job: Callable[[], Any]) -> Any:
        """Run `job` on the browser thread and return its result (re-raises its exception)."""
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="jarvis-agent-browser", daemon=True)
                self._thread.start()
        future: concurrent.futures.Future = concurrent.futures.Future()
        self._jobs.put((job, future))
        return future.result(timeout=float(_cfg("timeout_seconds", 30)) + 30)

    def _loop(self) -> None:
        from playwright.sync_api import sync_playwright

        self.pw = sync_playwright().start()
        while True:
            item = self._jobs.get()
            if item is None:
                break
            job, future = item
            try:
                future.set_result(job())
            except Exception as exc:  # noqa: BLE001 — handed back to the tool
                future.set_exception(exc)

    # ---- on the browser thread only
    def ensure(self) -> Any:
        """The current page, launching JARVIS's Chrome (own profile) if it isn't open."""
        if self.context is not None:
            try:
                pages = [p for p in self.context.pages if not p.is_closed()]
                if pages:
                    if self.page is None or self.page.is_closed():
                        self.page = pages[-1]
                    return self.page
            except Exception:
                pass
            self.context = None  # you closed the window: start a fresh one
        profile = Path(str(_cfg("profile_dir") or "memory/jarvis-browser"))
        if not profile.is_absolute():
            profile = Path(CFG.config.path("paths.memory_dir")).parent / profile
        profile.mkdir(parents=True, exist_ok=True)
        options: dict[str, Any] = dict(user_data_dir=str(profile), headless=bool(_cfg("headless", False)),
                                       no_viewport=True, args=["--start-maximized"])
        channel = str(_cfg("channel") or "chrome")
        if channel != "chromium":
            options["channel"] = channel  # your installed Chrome / Edge: nothing extra to download
        self.context = self.pw.chromium.launch_persistent_context(**options)
        self.context.set_default_timeout(float(_cfg("timeout_seconds", 30)) * 1000)
        if _cfg("blocked_domains"):  # every request to a blocked site fails: links, redirects and new tabs too
            self.context.route(lambda url: _blocked(url), lambda route: route.abort("blockedbyclient"))
        self.context.on("page", self._new_page)  # a link that opens a new tab: follow it
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        logger.info("JARVIS browser started (profile {})", profile)
        return self.page

    def _new_page(self, page: Any) -> None:
        self.page = page

    def settle(self) -> None:
        """Let a navigation / click finish before reading the page."""
        try:
            self.page.wait_for_load_state("domcontentloaded", timeout=float(_cfg("settle_timeout_seconds", 8)) * 1000)
        except Exception:
            pass
        time.sleep(float(_cfg("settle_seconds", 0.6)))


_W = _Worker()


# ------------------------------------------------------------------ helpers (browser thread)
def _blocked(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in (str(x).lower() for x in (_cfg("blocked_domains") or [])))


def _snapshot(text_chars: int | None = None) -> dict[str, Any]:
    """What the page is: url, title, numbered elements, and its text (other people's words)."""
    page = _W.page
    elements = page.evaluate(_SNAPSHOT_JS, int(_cfg("max_elements", 80)))
    lines = []
    for e in elements:
        kind = e["role"] or (f"{e['tag']}:{e['type']}" if e["type"] else e["tag"])
        bits = [f"[{e['ref']}] {kind}"]
        if e["label"]:
            bits.append(f'"{e["label"]}"')
        if e["value"]:
            bits.append(f"value={e['value']!r}")
        if e["checked"]:
            bits.append("checked")
        if e["href"] and not e["label"]:
            bits.append(e["href"])
        if not e["in_view"]:
            bits.append("(below/above the fold)")
        lines.append(" ".join(bits))
    limit = int(text_chars or _cfg("max_text_chars", 3000))
    try:
        text = page.inner_text("body", timeout=5000)
    except Exception:
        text = ""
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return {"url": page.url, "title": page.title(), "elements": lines,
            "text": text[:limit] + (" …(more: use browser_read)" if len(text) > limit else ""),
            "tabs": len(_W.context.pages)}


def _element(ref: int) -> Any:
    """The element JARVIS numbered `ref` in the last snapshot."""
    locator = _W.page.locator(f'[data-jarvis-ref="{int(ref)}"]')
    if locator.count() == 0:
        raise LookupError(msg("browser_no_ref", ref=ref))
    return locator.first


def _risky(label: str) -> bool:
    words = [str(w).lower() for w in (CFG.get("risky_click_words") or [])]
    low = label.lower()
    return any(re.search(rf"\b{re.escape(w)}\b", low) for w in words)


_FORM_BUTTONS_JS = r"""
(el) => {
  const form = (el && (el.form || (el.closest && el.closest('form')))) || null;
  if (!form) return '';
  const parts = [form.getAttribute('action') || '', form.getAttribute('aria-label') || ''];
  form.querySelectorAll('button, input[type=submit], input[type=button], [role=button]').forEach(b =>
    parts.push(b.innerText || b.value || b.getAttribute('aria-label') || ''));
  return parts.join(' ').replace(/\s+/g, ' ').slice(0, 400);
}
"""


def _submit_label(handle: Any) -> str:
    """What submitting the form around an element would do: its buttons' texts ('' = no form)."""
    try:
        return str(handle.evaluate(_FORM_BUTTONS_JS) or "")
    except Exception:
        return ""


def _run(job: Callable[[], Any]) -> Any:
    """
    Run on the browser thread. If the window was closed, it's reopened BEFORE the action; an action
    that fails half-way is never replayed (it could act on a different page with stale numbers).
    """
    try:
        _W.run(_W.ensure)
    except Exception as exc:
        if "closed" not in str(exc).lower():
            raise
        _W.context = None
        _W.run(_W.ensure)
    return _W.run(job)


def _search_url(url: str) -> str:
    """
    Google shows JARVIS's browser a CAPTCHA ("unusual traffic"), so its searches go to
    agent_browser.search_url instead (DuckDuckGo's plain results page by default).
    """
    from urllib.parse import parse_qs, quote_plus

    parts = urlparse(url)
    template = str(_cfg("search_url") or "")
    if not template or not re.match(r"^(www\.)?google\.[a-z.]+$", parts.netloc, re.I) or parts.path != "/search":
        return url
    query = (parse_qs(parts.query).get("q") or [""])[0]
    return template.format(query=quote_plus(query)) if query else url


# ------------------------------------------------------------------------------- tools
@_api(default=None)
def open_page(url: str, new_tab: bool = False) -> dict[str, Any] | None:
    """Open `url` in JARVIS's browser and return the page (numbered elements + text)."""
    target = str(url or "").strip()
    if not target:
        ERRORS.record(msg("browser_need_url"))
        return None
    if not re.match(r"^[a-z]+://", target, re.I):
        target = "https://" + target
    if _blocked(target):
        ERRORS.record(msg("browser_blocked", url=target))
        return None
    target = _search_url(target)

    def job() -> dict[str, Any]:
        if new_tab and _W.page.url not in ("about:blank", ""):
            _W.page = _W.context.new_page()
        _W.page.goto(target, wait_until="domcontentloaded")
        _W.settle()
        return _snapshot()

    try:
        result = _run(job)
    except Exception as exc:
        if "closed" not in str(exc).lower():
            raise
        _W.context = None  # the window closed under us: opening a URL is safe to repeat
        result = _run(job)
    log_action("automation", "Browser opened", url=target)
    return result


@_api(default=None)
def snapshot() -> dict[str, Any] | None:
    """The current page again (after you changed something yourself, or to see more)."""
    return _run(_snapshot)


@_api(default=None)
def click(ref: int, confirmed: bool = False, label: str = "") -> dict[str, Any] | None:
    """
    Click element [ref] from the last snapshot. Irreversible-looking ones (pay, delete, send...) ask
    first; after the yes, the element must still be the one read back (`label`), since numbers change
    whenever the page is read again.
    """
    def read_label() -> str:
        el = _element(ref)
        return str(el.get_attribute("aria-label") or el.inner_text(timeout=3000) or el.get_attribute("value") or "")[:80]

    name = _run(read_label)
    if confirmed and label and name.strip().lower() != str(label).strip().lower():
        ERRORS.record(msg("browser_page_changed", label=label, now=name))
        return None
    if _risky(name) and not confirmed:
        return needs_confirmation(msg("browser_click_confirm", label=name), ref=ref, label=name,
                                  hold_args={"label": name})

    def job() -> dict[str, Any]:
        _element(ref).click()
        _W.settle()
        return _snapshot()

    result = _run(job)
    log_action("automation", "Browser click", label=name)
    return {"clicked": name, **result}


@_api(default=None)
def type_text(ref: int, text: str, submit: bool = False, confirmed: bool = False) -> dict[str, Any] | None:
    """
    Type into field [ref] (replacing what's there); submit=True presses Enter after. Submitting a form
    whose buttons say send / pay / post / order... asks first (a search box doesn't).
    """
    if submit and not confirmed:
        form = _run(lambda: _submit_label(_element(ref)))
        if _risky(form):
            return needs_confirmation(msg("browser_submit_confirm", form=form[:120], text=str(text)[:120]),
                                      ref=ref, text=str(text))

    def job() -> dict[str, Any]:
        el = _element(ref)
        if (el.get_attribute("type") or "").lower() == "password":
            raise _Refused(msg("browser_no_passwords"))
        if el.get_attribute("contenteditable") in ("", "true"):
            el.click()
            _W.page.keyboard.press("Control+A")
            _W.page.keyboard.type(str(text))
        else:
            el.fill(str(text))
        if submit:
            el.press("Enter")
        _W.settle()
        return _snapshot()

    result = _run(job)
    log_action("automation", "Browser typed", chars=len(str(text)), submit=submit)
    return result


@_api(default=None)
def select_option(ref: int, option: str) -> dict[str, Any] | None:
    """Choose `option` (its visible text or value) in dropdown [ref]."""
    def job() -> dict[str, Any]:
        el = _element(ref)
        try:
            el.select_option(label=str(option))
        except Exception:
            el.select_option(value=str(option))
        _W.settle()
        return _snapshot()

    return _run(job)


@_api(default=None)
def press_key(key: str, confirmed: bool = False) -> dict[str, Any] | None:
    """
    Press a key on the page: Enter, Escape, Tab, PageDown, ArrowDown, Control+F... Enter in a form whose
    buttons say send / pay / post / order... asks first.
    """
    if str(key).strip().lower() in ("enter", "return", "numpadenter") and not confirmed:
        form = _run(lambda: _submit_label(_W.page.evaluate_handle("document.activeElement")))
        if _risky(form):
            return needs_confirmation(msg("browser_submit_confirm", form=form[:120], text=""), key=key)

    def job() -> dict[str, Any]:
        _W.page.keyboard.press(str(key))
        _W.settle()
        return _snapshot()

    return _run(job)


@_api(default=None)
def scroll(direction: str = "down") -> dict[str, Any] | None:
    """Scroll the page one screen up / down (or to the top / bottom)."""
    js = {"up": "window.scrollBy(0, -innerHeight * 0.85)", "top": "window.scrollTo(0, 0)",
          "bottom": "window.scrollTo(0, document.body.scrollHeight)"}.get(str(direction).lower(),
                                                                          "window.scrollBy(0, innerHeight * 0.85)")

    def job() -> dict[str, Any]:
        _W.page.evaluate(js)
        time.sleep(0.5)
        return _snapshot()

    return _run(job)


@_api(default=None)
def go_back() -> dict[str, Any] | None:
    """Back one page."""
    def job() -> dict[str, Any]:
        _W.page.go_back()
        _W.settle()
        return _snapshot()

    return _run(job)


@_api(default=None)
def read_page(what: str = "text") -> dict[str, Any] | None:
    """
    Scrape the current page: what="text" (all of it, up to max_read_chars), "links" (text + URL),
    or "tables" (each table as rows of cells).
    """
    kind = str(what or "text").lower()

    def job() -> dict[str, Any]:
        page = _W.page
        if kind == "links":
            links = page.eval_on_selector_all(
                "a[href]", "els => els.map(a => [a.innerText.trim().replace(/\\s+/g,' ').slice(0,80), a.href])"
                           ".filter(x => x[0] && x[1].startsWith('http'))")
            return {"url": page.url, "links": [{"text": t, "url": u} for t, u in links[: int(_cfg('max_links', 150))]]}
        if kind == "tables":
            tables = page.eval_on_selector_all(
                "table", "ts => ts.map(t => [...t.rows].map(r => [...r.cells].map(c => c.innerText.trim())))")
            return {"url": page.url, "tables": tables[:10]}
        text = page.inner_text("body")
        limit = int(_cfg("max_read_chars", 15000))
        return {"url": page.url, "title": page.title(), "text": text[:limit], "truncated": len(text) > limit}

    return _run(job)


@_api(default=None)
def screenshot(full_page: bool = False) -> dict[str, Any] | None:
    """Save a screenshot of the page (for checking a UI) and return the file path."""
    folder = Path(CFG.config.path("paths.logs_dir")) / "browser"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / time.strftime("page_%Y%m%d_%H%M%S.png")

    def job() -> dict[str, Any]:
        _W.page.screenshot(path=str(path), full_page=bool(full_page))
        return {"saved": str(path), "url": _W.page.url}

    return _run(job)


@_api(default=None)
def tabs(action: str = "list", index: int | None = None) -> dict[str, Any] | None:
    """Tabs of JARVIS's browser: action="list", "switch" (to index), or "close" (index, default current)."""
    def job() -> dict[str, Any]:
        pages = [p for p in _W.context.pages if not p.is_closed()]
        if action == "switch" and index is not None and 0 <= int(index) < len(pages):
            _W.page = pages[int(index)]
            _W.page.bring_to_front()
            return _snapshot()
        if action == "close":
            target = pages[int(index)] if index is not None and 0 <= int(index) < len(pages) else _W.page
            target.close()
            rest = [p for p in _W.context.pages if not p.is_closed()]
            _W.page = rest[-1] if rest else _W.context.new_page()
        return {"tabs": [{"index": i, "title": p.title(), "url": p.url, "current": p is _W.page}
                         for i, p in enumerate(p for p in _W.context.pages if not p.is_closed())]}

    return _run(job)


@_api(default=None)
def close_browser() -> dict[str, Any] | None:
    """Close JARVIS's browser window (its logins stay saved in its profile)."""
    def job() -> dict[str, Any]:
        if _W.context is not None:
            _W.context.close()
            _W.context = _W.page = None
        return {"closed": True}

    return _W.run(job)
