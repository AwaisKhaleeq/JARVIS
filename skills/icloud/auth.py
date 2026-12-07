"""
skills/icloud/auth.py — shared credentials and connections for every iCloud service.

iCloud is reached through standard protocols, all authenticated with the
same two values from .env:

    ICLOUD_APPLE_ID      your Apple ID (e.g. you@icloud.com)
    ICLOUD_APP_PASSWORD  an APP-SPECIFIC password from account.apple.com
                         (never your real Apple ID password — iCloud refuses
                         it for IMAP/CalDAV/CardDAV anyway when 2FA is on)

The *names* of those variables, every hostname, port and URL come from the
`icloud:` section of config.yaml. Nothing is hardcoded, and there is no
browser or interactive prompt: if credentials are missing or wrong, the
functions here log a clear message, return None, and JARVIS keeps running.

Connections provided:
    get_imap_connection()   imaplib.IMAP4_SSL logged in to imap_host:imap_port   (Mail)
    get_smtp_connection()   smtplib.SMTP + STARTTLS logged in to smtp_host:smtp_port (sending)
    get_caldav_client()     caldav.DAVClient for caldav_url, verified           (Calendar)
    get_carddav_session()   requests.Session with basic auth for carddav_url    (Contacts)

Error reporting mirrors skills/google/auth.py: failing functions return an
empty result and record a human-readable reason (`record_error()`), which the
tool layer passes to the LLM via `last_error()`.
"""

from __future__ import annotations

import functools
import imaplib
import smtplib
import socket
import ssl
import threading
from typing import Any, Callable

from loguru import logger

from core.config import Config, load_config
from core.logger import log_action

_config: Config | None = None
_config_lock = threading.Lock()
_thread_state = threading.local()


# ------------------------------------------------------------------ config
def configure(config: Config) -> None:
    """Give this module the JARVIS Config (called by ICloudSkill at startup)."""
    global _config
    with _config_lock:
        _config = config


def _cfg() -> Config:
    """Return the configured Config, loading config.yaml (and .env) on first use (scripts)."""
    global _config
    with _config_lock:
        if _config is None:
            _config = load_config()
        return _config


def setting(key: str, default: Any = None) -> Any:
    """Return icloud.<key> from config.yaml."""
    return _cfg().get(f"icloud.{key}", default)


def require(key: str) -> Any:
    """Return icloud.<key> from config.yaml, raising KeyError if it is missing."""
    return _cfg().require(f"icloud.{key}")


def timeout() -> float:
    """Network timeout in seconds for every iCloud connection."""
    return float(setting("timeout_seconds", 20))


def message(key: str, **values: Any) -> str:
    """Render a messages.<key> template from config.yaml."""
    template = _cfg().message(key)
    try:
        return template.format(**values)
    except (KeyError, IndexError):
        return template


# ------------------------------------------------------- error recording
def clear_error() -> None:
    """Forget the last recorded error for this thread."""
    _thread_state.last_error = None


def record_error(text: str) -> None:
    """Remember why the current call failed (read by the tool layer)."""
    _thread_state.last_error = text


def last_error() -> str | None:
    """Return the failure reason recorded by the most recent iCloud call on this thread."""
    return getattr(_thread_state, "last_error", None)


# ------------------------------------------------------------ credentials
def credentials() -> tuple[str, str] | None:
    """
    Return (apple_id, app_password) from .env, or None if either is missing.

    The variable names come from icloud.apple_id_env / icloud.app_password_env.
    Spaces/dashes are kept exactly as Apple shows them (xxxx-xxxx-xxxx-xxxx).
    """
    apple_id = _cfg().secret("icloud.apple_id_env")
    password = _cfg().secret("icloud.app_password_env")
    if not apple_id or not password:
        text = message("icloud_not_configured")
        logger.debug(text)
        record_error(text)
        return None
    return apple_id, password


def is_configured() -> bool:
    """True if both iCloud credentials are present in .env (does not test them)."""
    return bool(_cfg().secret("icloud.apple_id_env") and _cfg().secret("icloud.app_password_env"))


def apple_id() -> str:
    """Return the configured Apple ID ('' if unset)."""
    return _cfg().secret("icloud.apple_id_env")


def mail_address() -> str:
    """
    The iCloud Mail address (icloud.mail_address, else the Apple ID).

    If your Apple ID is a Gmail/Outlook address, iCloud Mail (IMAP/SMTP) needs your
    @icloud.com address instead — Calendar and Contacts keep using the Apple ID.
    """
    return str(setting("mail_address") or "").strip() or apple_id()


def mail_enabled() -> bool:
    """
    True if this account can use iCloud Mail: icloud.mail_address is set, or the
    Apple ID itself is an iCloud address (icloud.mail_domains). A Gmail/Outlook
    Apple ID without an @icloud.com address has no mailbox — don't even try to log in.
    """
    if setting("mail") is False:  # switched off in config.yaml
        return False
    if str(setting("mail_address") or "").strip():
        return True
    domains = [str(d).lower() for d in (setting("mail_domains") or ["icloud.com", "me.com", "mac.com"])]
    return apple_id().lower().rsplit("@", 1)[-1] in domains


def mail_credentials() -> tuple[str, str] | None:
    """(mail login, app password) for IMAP/SMTP, or None if not configured / no iCloud mailbox."""
    if is_configured() and not mail_enabled():
        record_error(message("icloud_mail_not_setup"))
        return None
    creds = credentials()
    return (mail_address(), creds[1]) if creds else None


def from_address() -> str:
    """Address used as From: for sent mail (icloud.from_address, else the iCloud Mail address)."""
    return str(setting("from_address") or "").strip() or mail_address()


def _auth_failed(service: str, detail: Any) -> None:
    """Log and record an authentication failure for one service."""
    text = message("icloud_auth_failed", service=service)
    if "Mail" in service and mail_address().lower().split("@")[-1] not in ("icloud.com", "me.com", "mac.com"):
        text += (" Your Apple ID isn't an iCloud address: turn on iCloud Mail (iPhone: Settings > [your name] >"
                 " iCloud > iCloud Mail) and put the new @icloud.com address in config.yaml icloud.mail_address.")
    logger.error("{} (detail: {})", text, detail)
    record_error(text)


def _unreachable(service: str, detail: Any) -> None:
    """Log and record a network/timeout failure for one service."""
    text = message("icloud_unreachable", service=service, error=detail)
    logger.error(text)
    record_error(text)


# ------------------------------------------------------------ connections
def get_imap_connection() -> imaplib.IMAP4_SSL | None:
    """
    Return an authenticated IMAP4_SSL connection to icloud.imap_host:imap_port.

    The caller must call .logout() when done (mail.py does this via a context
    manager). Returns None on missing credentials, bad password, or network
    failure — the reason is logged and recorded. Never raises.
    """
    creds = mail_credentials()
    if creds is None:
        return None
    host, port = str(require("imap_host")), int(require("imap_port"))
    try:
        conn = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=timeout())
    except (OSError, socket.timeout, imaplib.IMAP4.error) as exc:
        _unreachable("Mail (IMAP)", exc)
        return None
    try:
        conn.login(*creds)
        return conn
    except imaplib.IMAP4.error as exc:
        _auth_failed("Mail (IMAP)", exc)
    except (OSError, socket.timeout) as exc:
        _unreachable("Mail (IMAP)", exc)
    try:
        conn.logout()
    except Exception:
        pass
    return None


def get_smtp_connection() -> smtplib.SMTP | None:
    """
    Return an SMTP connection to icloud.smtp_host:smtp_port, upgraded with
    STARTTLS and logged in with the app-specific password.

    The caller must call .quit(). Returns None on any failure (logged, recorded).
    """
    creds = mail_credentials()
    if creds is None:
        return None
    host, port = str(require("smtp_host")), int(require("smtp_port"))
    try:
        server = smtplib.SMTP(host, port, timeout=timeout())
        server.ehlo()
        server.starttls(context=ssl.create_default_context())
        server.ehlo()
    except (OSError, socket.timeout, smtplib.SMTPException) as exc:
        _unreachable("Mail (SMTP)", exc)
        return None
    try:
        server.login(*creds)
        return server
    except smtplib.SMTPAuthenticationError as exc:
        _auth_failed("Mail (SMTP)", exc)
    except (OSError, smtplib.SMTPException) as exc:
        _unreachable("Mail (SMTP)", exc)
    try:
        server.quit()
    except Exception:
        pass
    return None


def get_caldav_client(verify: bool = True, url: str | None = None) -> Any | None:
    """
    Return a caldav.DAVClient for icloud.caldav_url (or `url`) using the app-specific password.

    iCloud serves each user's calendars from a per-user host (e.g. p132-caldav.icloud.com),
    so calendar objects are opened with a client for THEIR host (see calendar.py).

    With verify=True (default) the login is tested by fetching the principal,
    so a wrong password is reported here instead of on first use.
    Returns None on any failure (logged, recorded). Never raises.
    """
    creds = credentials()
    if creds is None:
        return None
    try:
        import caldav
        from caldav.lib.error import AuthorizationError
    except ImportError as exc:
        _unreachable("Calendar (CalDAV)", f"caldav library not installed: {exc}")
        return None
    try:
        client = caldav.DAVClient(url=url or str(require("caldav_url")), username=creds[0], password=creds[1],
                                  timeout=timeout())
        if verify:
            client.principal()
        return client
    except AuthorizationError as exc:
        _auth_failed("Calendar (CalDAV)", exc)
    except Exception as exc:
        if "401" in str(exc) or "Unauthorized" in str(exc):
            _auth_failed("Calendar (CalDAV)", exc)
        else:
            _unreachable("Calendar (CalDAV)", exc)
    return None


def get_carddav_session(verify: bool = True) -> Any | None:
    """
    Return a requests.Session with basic auth for icloud.carddav_url.

    With verify=True the credentials are tested with a PROPFIND on the
    CardDAV root. Returns None on any failure (logged, recorded). Never raises.
    """
    creds = credentials()
    if creds is None:
        return None
    import requests

    session = requests.Session()
    session.auth = (creds[0], creds[1])
    session.headers.update({"User-Agent": f"{_cfg().get('jarvis.name', 'JARVIS')}/CardDAV"})
    if not verify:
        return session
    try:
        response = session.request(
            "PROPFIND", str(require("carddav_url")).rstrip("/") + "/",
            headers={"Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
            data=('<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop>'
                  '<d:current-user-principal/></d:prop></d:propfind>'),
            timeout=timeout(),
        )
        if response.status_code in (401, 403):
            _auth_failed("Contacts (CardDAV)", f"HTTP {response.status_code}")
            session.close()
            return None
        if response.status_code >= 400:
            _unreachable("Contacts (CardDAV)", f"HTTP {response.status_code}")
            session.close()
            return None
        return session
    except Exception as exc:
        _unreachable("Contacts (CardDAV)", exc)
        session.close()
        return None


# --------------------------------------------------------- the decorator
def icloud_api(service: str, default: Callable[[], Any] = lambda: None) -> Callable:
    """
    Decorator for every iCloud skill function.

    Clears the previous error, runs the function, and turns ANY exception
    (auth, connection, timeout, protocol, parsing) into a logged warning,
    a recorded reason for the LLM, and the empty `default()` result.
    """

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            clear_error()
            try:
                return func(*args, **kwargs)
            except (socket.timeout, TimeoutError) as exc:
                _unreachable(service, f"timed out ({exc})")
            except imaplib.IMAP4.error as exc:
                text = str(exc)
                if "AUTHENTICATE" in text.upper() or "LOGIN" in text.upper():
                    _auth_failed(service, exc)
                else:
                    logger.error("iCloud {} IMAP error in {}: {}", service, func.__name__, exc)
                    record_error(f"iCloud {service} error: {exc}")
            except smtplib.SMTPAuthenticationError as exc:
                _auth_failed(service, exc)
            except PermissionError as exc:
                logger.error("iCloud {}: {}", service, exc)
                record_error(str(exc))
            except (smtplib.SMTPException, ConnectionError, OSError) as exc:
                _unreachable(service, exc)
            except Exception as exc:
                text = str(exc)
                if type(exc).__name__ == "AuthorizationError" or " 401" in text or "Unauthorized" in text:
                    _auth_failed(service, exc)  # caldav raises its own AuthorizationError
                else:
                    logger.exception("iCloud {}.{} failed: {}", service, func.__name__, exc)
                    record_error(f"iCloud {service} error: {exc}")
            return default()

        return wrapper

    return decorator


def check_all() -> dict[str, tuple[bool, str]]:
    """
    Test the three services and return {service: (ok, detail)}.

    Used by scripts/icloud_status.py and ICloudSkill.setup(). Never raises.
    """
    results: dict[str, tuple[bool, str]] = {}
    if is_configured() and not mail_enabled():
        skipped = message("icloud_mail_not_setup")
        results["mail"] = results["mail_send"] = (False, skipped)
    clear_error()
    conn = get_imap_connection() if "mail" not in results else None
    if conn is not None:
        try:
            conn.logout()
        except Exception:
            pass
        results["mail"] = (True, f"IMAP {require('imap_host')}:{require('imap_port')}")
    elif "mail" not in results:
        results["mail"] = (False, last_error() or "unknown error")

    clear_error()
    smtp = get_smtp_connection() if "mail_send" not in results else None
    if smtp is not None:
        try:
            smtp.quit()
        except Exception:
            pass
        results["mail_send"] = (True, f"SMTP {require('smtp_host')}:{require('smtp_port')}")
    elif "mail_send" not in results:
        results["mail_send"] = (False, last_error() or "unknown error")

    clear_error()
    client = get_caldav_client()
    results["calendar"] = (True, str(require("caldav_url"))) if client else (False, last_error() or "unknown error")

    clear_error()
    session = get_carddav_session()
    if session is not None:
        session.close()
        results["contacts"] = (True, str(require("carddav_url")))
    else:
        results["contacts"] = (False, last_error() or "unknown error")
    log_action("icloud", "Checked iCloud connections", **{k: v[0] for k, v in results.items()})
    return results
