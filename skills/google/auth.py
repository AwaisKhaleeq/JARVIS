"""
skills/google/auth.py — Google OAuth2 for JARVIS's three accounts.

Every Google skill module (gmail, calendar, drive, photos, contacts, tasks)
gets its API client from `get_google_service()` and never touches auth
itself. This module:

  * reads the account list (labels, emails, token paths, scopes) from the
    `google:` section of config.yaml — nothing is hardcoded
  * keeps one token file per account (token_main.json, token_work.json,
    token_uni.json) and refreshes expired tokens silently
  * opens the browser OAuth flow for ONE account only when its token is
    missing or can no longer be refreshed, with a login hint so Google
    pre-selects the right account, and verifies the email you logged in with
  * turns Google errors into clear log messages — in particular a 403 /
    access_denied on a Workspace account (uni) is reported as "the admin may
    have blocked third-party apps" and an empty result is returned
  * provides `google_api()`, the decorator every skill function uses so that
    no Google error can ever crash JARVIS

Error reporting: when a decorated function fails it returns its empty
default (e.g. [] or None) AND records a human-readable reason with
`record_error()`. The tool layer in skills/google/__init__.py reads it via
`last_error()` so the LLM can tell the user *why* (not logged in, blocked by
admin, API disabled...) instead of claiming there is simply no data.
"""

from __future__ import annotations

import functools
import inspect
import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from loguru import logger

from core.config import Config, load_config
from core.logger import log_action

# Google sometimes returns scopes in a different order/alias form (and users can
# untick scopes on the consent screen); don't let oauthlib treat that as fatal.
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")


class GoogleAuthError(Exception):
    """Raised internally when an account cannot be authenticated."""


class AccountBlockedError(GoogleAuthError):
    """Raised when Google/the organisation admin refuses access for an account."""


# ----------------------------------------------------------------- state
_config: Config | None = None
_config_lock = threading.Lock()
_creds_cache: dict[str, Any] = {}
_account_locks: dict[str, threading.Lock] = {}
_account_locks_guard = threading.Lock()
_thread_state = threading.local()


def configure(config: Config) -> None:
    """Give this module the JARVIS Config (called by GoogleSkill at startup)."""
    global _config
    with _config_lock:
        _config = config


def _cfg() -> Config:
    """Return the configured Config, loading config.yaml on first use if needed (scripts)."""
    global _config
    with _config_lock:
        if _config is None:
            _config = load_config()
        return _config


def _account_lock(account: str) -> threading.Lock:
    """Return the lock that serialises login/refresh for one account."""
    with _account_locks_guard:
        return _account_locks.setdefault(account, threading.Lock())


# ------------------------------------------------------- error recording
def clear_error() -> None:
    """Forget the last recorded error for the current thread."""
    _thread_state.last_error = None


def record_error(message: str) -> None:
    """Remember a human-readable failure reason for the current thread (read by the tool layer)."""
    _thread_state.last_error = message


def last_error() -> str | None:
    """Return the failure reason recorded by the most recent Google call on this thread, if any."""
    return getattr(_thread_state, "last_error", None)


@contextmanager
def non_interactive() -> Iterator[None]:
    """
    Within this block, never open a browser for login (used by the per-prompt
    status hook so a missing token can't pop up a window on every message).
    """
    previous = getattr(_thread_state, "no_browser", False)
    _thread_state.no_browser = True
    try:
        yield
    finally:
        _thread_state.no_browser = previous


def _message(key: str, **values: Any) -> str:
    """Render a messages.<key> template from config.yaml with the given values."""
    template = _cfg().message(key)
    try:
        return template.format(**values)
    except (KeyError, IndexError):
        return template


# --------------------------------------------------------------- accounts
def get_all_accounts() -> list[str]:
    """
    Return every configured account label, e.g. ["main", "work", "uni"].

    Read from google.accounts in config.yaml, in file order.
    Supports: all accounts (it lists them).
    """
    accounts = _cfg().get("google.accounts", {}) or {}
    return list(accounts.keys())


def default_account() -> str:
    """Return the default account label (google.default_account, normally "main")."""
    configured = _cfg().get("google.default_account")
    accounts = get_all_accounts()
    if configured in accounts:
        return str(configured)
    return accounts[0] if accounts else ""


def account_settings(account: str) -> dict[str, Any]:
    """Return the config.yaml block for one account label (empty dict if unknown)."""
    value = _cfg().get(f"google.accounts.{account}", {})
    return value if isinstance(value, dict) else {}


def account_email(account: str) -> str:
    """Return the email configured for an account label ('' if unknown)."""
    return str(account_settings(account).get("email", ""))


def is_workspace(account: str) -> bool:
    """True if the account is an organisation (Workspace) account whose admin may block apps."""
    return bool(account_settings(account).get("workspace", False))


def resolve_account(account: str | None) -> str:
    """
    Normalise an account reference to a configured label.

    Accepts None (-> default account), a label ("work"), an alias from the
    account's `aliases` list ("office"), or the email address itself.
    Raises GoogleAuthError for anything unknown — JARVIS must never silently
    fall back to a different account (e.g. send email from the wrong one).
    """
    if account is None or str(account).strip() == "":
        return default_account()
    wanted = str(account).strip().lower()
    for label in get_all_accounts():
        settings = account_settings(label)
        aliases = [str(a).lower() for a in settings.get("aliases", []) or []]
        if wanted == label.lower() or wanted in aliases or wanted == str(settings.get("email", "")).lower():
            return label
    raise GoogleAuthError(_message("google_unknown_account", account=account,
                                   accounts=", ".join(get_all_accounts())))


def scopes_for(account: str) -> list[str]:
    """Return the OAuth scopes for an account: google.scopes + that account's extra_scopes."""
    common = list(_cfg().get("google.scopes", []) or [])
    extra = list(account_settings(account).get("extra_scopes", []) or [])
    seen: list[str] = []
    for scope in common + extra:
        if scope not in seen:
            seen.append(scope)
    return seen


def token_path(account: str) -> Path:
    """Return the absolute token file path for an account (from config.yaml)."""
    raw = account_settings(account).get("token_path")
    if not raw:
        raise GoogleAuthError(f"No token_path configured for Google account '{account}'")
    p = Path(str(raw))
    return p if p.is_absolute() else (_cfg().root / p).resolve()


def credentials_file() -> Path:
    """Return the absolute path of the OAuth client file (google.credentials_path)."""
    return _cfg().path("google.credentials_path")


def project_id() -> str:
    """Return the Google Cloud project id from credentials.json ('' if unreadable)."""
    try:
        data = json.loads(credentials_file().read_text(encoding="utf-8"))
        return str(next(iter(data.values())).get("project_id", ""))
    except Exception:
        return ""


# ---------------------------------------------------------- credentials
_REQUESTED_SCOPES_KEY = "jarvis_requested_scopes"


def _save_token(account: str, creds: Any, requested_scopes: list[str] | None = None) -> None:
    """
    Write an account's credentials to its token file.

    Also stores the scopes JARVIS *requested* (not just those granted) so a
    scope added to config.yaml later triggers one new login, while a scope the
    user deliberately unticked does not cause a login loop.
    """
    path = token_path(account)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(creds.to_json())
    previous: list[str] = []
    if requested_scopes is None and path.exists():
        try:
            previous = json.loads(path.read_text(encoding="utf-8")).get(_REQUESTED_SCOPES_KEY, [])
        except Exception:
            previous = []
    data[_REQUESTED_SCOPES_KEY] = requested_scopes if requested_scopes is not None else previous
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _blocked_reason(text: str) -> bool:
    """True if an OAuth/refresh error message means Google or an admin refused access."""
    lowered = text.lower()
    return any(marker in lowered for marker in (
        "access_denied", "admin_policy_enforced", "org_internal", "unauthorized_client",
        "disallowed_useragent", "access blocked", "blocked by your administrator",
    ))


def _report_blocked(account: str, detail: str) -> AccountBlockedError:
    """Log the 'admin may have blocked third-party apps' warning and return the exception."""
    message = _message("google_admin_blocked", account=account, email=account_email(account))
    logger.warning("{} (detail: {})", message, detail)
    record_error(message)
    return AccountBlockedError(message)


def _email_from_credentials(creds: Any) -> str | None:
    """Read the logged-in email from the OpenID id_token (needs the openid + email scopes)."""
    try:
        from google.auth import jwt

        token = getattr(creds, "id_token", None)
        if token:
            return str(jwt.decode(token, verify=False).get("email", "")).lower() or None
    except Exception as exc:
        logger.debug("Could not decode id_token: {}", exc)
    return None


def _run_browser_flow(account: str, scopes: list[str]) -> Any:
    """Open the browser OAuth consent flow for one account and return fresh credentials."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    client_file = credentials_file()
    if not client_file.exists():
        raise GoogleAuthError(f"OAuth client file not found: {client_file}")
    email = account_email(account)
    logger.info("Opening browser to log in Google account '{}' ({})...", account, email)
    log_action("google", "OAuth login started", account=account, email=email)
    flow = InstalledAppFlow.from_client_secrets_file(str(client_file), scopes=scopes)
    try:
        creds = flow.run_local_server(
            port=int(_cfg().get("google.oauth_port", 0)),
            open_browser=True,
            timeout_seconds=int(_cfg().get("google.oauth_timeout_seconds", 300)),
            authorization_prompt_message=f"Log in as {email} ({account}) in the browser window: {{url}}",
            success_message=f"JARVIS: '{account}' account connected. You can close this tab.",
            login_hint=email or None,
            access_type="offline",
            prompt="consent",
        )
    except Exception as exc:
        if _blocked_reason(str(exc)):
            raise _report_blocked(account, str(exc)) from exc
        raise GoogleAuthError(f"Login for '{account}' failed or timed out: {exc}") from exc

    if creds is None:
        raise GoogleAuthError(f"Login for '{account}' did not return credentials")

    if _cfg().get("google.verify_account_email", True) and email:
        actual = _email_from_credentials(creds)
        if actual and actual != email.lower():
            raise GoogleAuthError(
                f"You logged in as {actual}, but the '{account}' account is {email}. "
                f"Token NOT saved — run the login again and pick {email}."
            )

    granted = set(getattr(creds, "granted_scopes", None) or creds.scopes or [])
    missing = [s for s in scopes if granted and s not in granted and s not in ("openid",)]
    if missing:
        logger.warning("Account '{}' did not grant: {} — related features will fail", account, ", ".join(missing))
    log_action("google", "OAuth login completed", account=account, email=email)
    return creds


# label -> token file mtime when Google rejected its refresh token (invalid_grant). Retrying a revoked
# token every few minutes only floods the log; a new login rewrites the file and clears this.
_dead_tokens: dict[str, float] = {}


def _token_mtime(label: str) -> float:
    try:
        return token_path(label).stat().st_mtime
    except Exception:
        return -1.0


def _mark_dead(label: str) -> None:
    _dead_tokens[label] = _token_mtime(label)


def _is_dead(label: str) -> bool:
    return label in _dead_tokens and _dead_tokens[label] == _token_mtime(label)


def load_credentials(account: str = "main", interactive: bool = True, force_login: bool = False,
                     explicit_login: bool = False) -> Any | None:
    """
    Return valid Google credentials for an account, logging in if necessary.

    Parameters:
        account:     account label/alias/email (default "main").
        interactive: allow opening the browser if a fresh login is needed.
                     Ignored (treated as False) inside `non_interactive()` and when
                     google.interactive_login is false (unless explicit_login).
        force_login: ignore the existing token and log in again.
        explicit_login: the user explicitly asked to log in (scripts/google_login.py),
                     so the browser may open even if google.interactive_login is false.

    Returns:
        google.oauth2.credentials.Credentials, or None if the account can't be
        authenticated (the reason is logged and recorded with record_error()).

    Behaviour:
        1. cached in memory and valid -> returned immediately
        2. token file valid           -> loaded
        3. expired with refresh token -> refreshed silently and saved
        4. otherwise                  -> browser login for THIS account only
    Supports: all accounts. Workspace accounts (uni) that are blocked by their
    admin return None with a clear warning instead of raising.
    """
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    try:
        label = resolve_account(account)
    except GoogleAuthError as exc:
        logger.warning(str(exc))
        record_error(str(exc))
        return None

    allow_browser = (
        interactive
        and not getattr(_thread_state, "no_browser", False)
        and (explicit_login or bool(_cfg().get("google.interactive_login", True)))
    )
    scopes = scopes_for(label)

    with _account_lock(label):
        creds = None if force_login else _creds_cache.get(label)
        if creds is not None and creds.valid:
            return creds

        try:
            path = token_path(label)
        except GoogleAuthError as exc:
            logger.error(str(exc))
            record_error(str(exc))
            return None

        if creds is None and not force_login and path.exists():
            try:
                info = json.loads(path.read_text(encoding="utf-8"))
                # No scopes argument: keep exactly the scopes Google granted.
                creds = Credentials.from_authorized_user_info(info)
                requested = info.get(_REQUESTED_SCOPES_KEY) or info.get("scopes") or []
                # A scope added to config.yaml after this login -> one new consent.
                if not set(scopes).issubset(set(requested)):
                    logger.info("config.yaml requests new scopes for '{}'; re-login required", label)
                    creds = None
            except Exception as exc:
                logger.warning("Token file for '{}' is unreadable ({}); a new login is needed", label, exc)
                creds = None

        if creds is not None and not creds.valid and creds.refresh_token and _is_dead(label):
            creds = None  # Google already said this token is revoked; don't ask again until you log in again
        if creds is not None and not creds.valid and creds.refresh_token:
            try:
                creds.refresh(Request())
                _save_token(label, creds)
                logger.debug("Refreshed Google token for '{}'", label)
            except RefreshError as exc:
                if _blocked_reason(str(exc)):
                    _report_blocked(label, str(exc))
                    return None
                logger.warning("Token refresh for '{}' failed ({}); a new login is needed "
                               "(run: python main.py login google {}). Not retrying until then.", label, exc, label)
                _mark_dead(label)
                creds = None
            except Exception as exc:
                logger.error("Token refresh for '{}' failed (network?): {}", label, exc)
                record_error(f"Could not reach Google to refresh the '{label}' token: {exc}")
                return None

        if creds is None or not creds.valid:
            if not allow_browser:
                message = _message("google_not_logged_in", account=label)
                logger.debug(message)
                record_error(message)
                return None
            try:
                creds = _run_browser_flow(label, scopes)
                _save_token(label, creds, requested_scopes=scopes)
            except AccountBlockedError:
                return None
            except GoogleAuthError as exc:
                logger.error(str(exc))
                record_error(str(exc))
                return None
            except Exception as exc:
                logger.exception("Unexpected error logging in '{}': {}", label, exc)
                record_error(f"Login for '{label}' failed: {exc}")
                return None

        _creds_cache[label] = creds
        return creds


def is_logged_in(account: str) -> bool:
    """True if the account has a usable token (refreshing it if needed) — never opens a browser."""
    with non_interactive():
        return load_credentials(account, interactive=False) is not None


def get_google_service(service_name: str, version: str, account: str = "main") -> Any | None:
    """
    Return an authenticated googleapiclient service for an account.

    Parameters:
        service_name: e.g. "gmail", "calendar", "drive", "people", "tasks".
        version:      e.g. "v1", "v3".
        account:      account label/alias/email (default "main").

    Returns the service, or None if the account can't be authenticated (the
    reason is logged and recorded). A new service is built per call because
    the underlying httplib2 transport is not thread-safe; credentials are
    cached, and discovery documents ship with the library, so this is cheap.
    Supports: all accounts.
    """
    import google_auth_httplib2
    import httplib2
    from googleapiclient.discovery import build

    creds = load_credentials(account)
    if creds is None:
        return None
    try:
        http = google_auth_httplib2.AuthorizedHttp(
            creds, http=httplib2.Http(timeout=int(_cfg().get("google.http_timeout_seconds", 30)))
        )
        return build(service_name, version, http=http, cache_discovery=False)
    except Exception as exc:
        logger.error("Could not build Google service {} {} for '{}': {}", service_name, version, account, exc)
        record_error(f"Could not start the Google {service_name} client: {exc}")
        return None


def get_authorized_session(account: str = "main") -> Any | None:
    """
    Return a google.auth AuthorizedSession (requests-based) for REST APIs that
    are not in googleapiclient's bundled discovery docs (Google Photos).
    Returns None if the account can't be authenticated. Supports: all accounts.
    """
    from google.auth.transport.requests import AuthorizedSession

    creds = load_credentials(account)
    if creds is None:
        return None
    return AuthorizedSession(creds)


# ---------------------------------------------------------- error handling
def describe_http_error(exc: Exception, account: str, api: str) -> str:
    """
    Turn a googleapiclient HttpError into a clear, user-facing reason and log it.

    403 on a Workspace account -> "admin may have blocked third-party apps".
    403 accessNotConfigured    -> "enable the X API in Cloud Console".
    403 insufficientPermissions-> "re-login and grant all permissions".
    """
    status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    text = str(exc)
    reason = ""
    try:
        details = getattr(exc, "error_details", None) or []
        if details and isinstance(details, list):
            reason = str(details[0].get("reason", ""))
    except Exception:
        pass
    lowered = (text + " " + reason).lower()

    if "accessnotconfigured" in lowered or "has not been used in project" in lowered or "is disabled" in lowered:
        message = _message("google_api_disabled", api=api, project_id=project_id())
        logger.error(message)
    elif "insufficientpermissions" in lowered or "insufficient authentication scopes" in lowered:
        message = _message("google_missing_scope", account=account)
        logger.error(message)
    elif status in (401, 403) and (is_workspace(account) or _blocked_reason(lowered)):
        message = _message("google_admin_blocked", account=account, email=account_email(account))
        logger.warning("{} [{} {}]", message, api, status)
    elif status == 400 and is_workspace(account) and ("failedprecondition" in lowered or "not enabled" in lowered):
        message = _message("google_admin_blocked", account=account, email=account_email(account))
        logger.warning("{} [{} {}]", message, api, status)
    elif status == 404:
        message = f"Not found ({api}): the item may have been deleted or the ID is wrong."
        logger.warning("{} account={} detail={}", message, account, text[:200])
    else:
        message = f"Google {api} error{f' {status}' if status else ''}: {getattr(exc, 'reason', '') or text[:200]}"
        logger.error("{} (account={})", message, account)
    record_error(message)
    return message


def google_api(feature: str, default: Callable[[], Any] = lambda: None) -> Callable:
    """
    Decorator for every Google skill function.

    * resolves the `account` argument (None/alias/email -> label) before the call
    * catches EVERY exception, logs it with core/logger, records a clear reason
      (see last_error()) and returns `default()` instead of raising
    * clears the previous error at the start of each call

    `feature` is a human label used in messages, e.g. "Gmail" or "Calendar".
    """

    def decorator(func: Callable) -> Callable:
        signature = inspect.signature(func)

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            clear_error()
            try:
                bound = signature.bind(*args, **kwargs)
                bound.apply_defaults()
            except TypeError as exc:
                logger.error("{}.{} called with bad arguments: {}", feature, func.__name__, exc)
                record_error(f"Bad arguments for {func.__name__}: {exc}")
                return default()
            account = "main"
            if "account" in bound.arguments:
                try:
                    account = resolve_account(bound.arguments["account"])
                    bound.arguments["account"] = account
                except GoogleAuthError as exc:
                    logger.warning(str(exc))
                    record_error(str(exc))
                    return default()
            try:
                return func(*bound.args, **bound.kwargs)
            except Exception as exc:
                from googleapiclient.errors import HttpError

                if isinstance(exc, HttpError):
                    describe_http_error(exc, account, feature)
                elif _blocked_reason(str(exc)):
                    _report_blocked(account, str(exc))
                else:
                    logger.exception("{}.{} failed for account '{}': {}", feature, func.__name__, account, exc)
                    record_error(f"{feature} error: {exc}")
                return default()

        return wrapper

    return decorator
