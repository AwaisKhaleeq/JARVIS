"""
skills/google/photos.py — Google Photos for JARVIS (main account only).

IMPORTANT — Google API policy: since 31 March 2025 the Photos Library API
only lets an app read albums and media items that the app itself created
(scope photoslibrary.readonly.appcreateddata). Reading your whole existing
library through this API is no longer possible; Google's replacement is the
Photos Picker API, where you choose photos in a Google-hosted picker. So:

  * list_albums / search_photos / get_recent_photos work fully, but return
    only app-created content (empty for a new app — that is expected)
  * when the result is empty, a clear explanation is recorded for the LLM

Photos is a personal (consumer) product, so only the accounts listed in
google.photos_accounts (default: main) are allowed; any other account gets
an empty result plus an explanatory message — never an exception.

This module calls the REST API with an AuthorizedSession because the
Photos API is not bundled in googleapiclient's discovery documents.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from loguru import logger

from skills.google.auth import _cfg, _message, get_authorized_session, google_api, is_workspace, record_error

# Content categories supported by mediaItems.search contentFilter.
_CATEGORIES = {
    "animals", "arts", "birthdays", "cityscapes", "crafts", "documents", "fashion", "flowers", "food",
    "gardens", "holidays", "houses", "landmarks", "landscapes", "night", "people", "performances",
    "pets", "receipts", "screenshots", "selfies", "sport", "travel", "utility", "weddings", "whiteboards",
}
_DATE_RE = re.compile(r"^(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?$")


# ----------------------------------------------------------------- helpers
def _allowed(account: str) -> bool:
    """True if Photos may be used on this account (google.photos_accounts); records why not."""
    allowed = [str(a) for a in (_cfg().get("google.photos_accounts") or [])]
    if account in allowed and not is_workspace(account):
        return True
    message = _message("google_photos_account_only", accounts=", ".join(allowed) or "none")
    logger.info("{} (requested: {})", message, account)
    record_error(message)
    return False


def _api(path: str) -> str:
    """Build a Photos Library API URL from google.photos_api_base."""
    return f"{str(_cfg().require('google.photos_api_base')).rstrip('/')}/{path.lstrip('/')}"


def _request(session: Any, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    """Perform an API request; raise a descriptive error on HTTP failure."""
    timeout = int(_cfg().get("google.http_timeout_seconds", 30))
    response = session.request(method, _api(path), timeout=timeout, **kwargs)
    if response.status_code >= 400:
        try:
            detail = response.json().get("error", {}).get("message", response.text)
        except Exception:
            detail = response.text
        if response.status_code == 403:
            raise PermissionError(f"Google Photos refused access (403): {detail}. {_message('google_photos_limited')}")
        raise RuntimeError(f"Google Photos error {response.status_code}: {detail}")
    return response.json() if response.content else {}


def _format_item(item: dict[str, Any]) -> dict[str, Any]:
    """Convert a mediaItem into JARVIS's photo dict."""
    meta = item.get("mediaMetadata", {}) or {}
    return {
        "photo_id": item.get("id"),
        "filename": item.get("filename"),
        "date": meta.get("creationTime"),
        "url": item.get("productUrl"),
        "image_url": item.get("baseUrl"),
        "mime_type": item.get("mimeType"),
        "description": item.get("description", ""),
        "width": meta.get("width"),
        "height": meta.get("height"),
    }


def _note_if_empty(items: list[Any]) -> list[Any]:
    """Record the app-created-only explanation when a Photos call returns nothing."""
    if not items:
        record_error(_message("google_photos_limited"))
    return items


def _date_filter(query: str) -> dict[str, Any] | None:
    """Turn "2024", "2024-07" or "2024-07-15" into a Photos dateFilter (0 = any month/day)."""
    match = _DATE_RE.match(query.strip())
    if not match:
        return None
    year, month, day = (int(g) if g else 0 for g in match.groups())
    if month and not 1 <= month <= 12:
        return None
    return {"dates": [{"year": year, "month": month, "day": day}]}


# ---------------------------------------------------------------- public API
@google_api("Photos", default=list)
def list_albums(account: str = "main") -> list[dict[str, Any]]:
    """
    List albums (only those created by JARVIS — see module docstring).

    Parameters:
        account: must be a Photos-enabled account (google.photos_accounts, default "main").

    Returns:
        list of dicts {album_id, title, item_count, url}. Empty if none or on error,
        with an explanation recorded.

    Supports: main only.
    """
    if not _allowed(account):
        return []
    session = get_authorized_session(account)
    if session is None:
        return []
    albums: list[dict[str, Any]] = []
    page_token = None
    while True:
        params: dict[str, Any] = {"pageSize": 50}
        if page_token:
            params["pageToken"] = page_token
        data = _request(session, "GET", "albums", params=params)
        for album in data.get("albums", []) or []:
            albums.append({
                "album_id": album.get("id"),
                "title": album.get("title", "(untitled)"),
                "item_count": int(album.get("mediaItemsCount", 0) or 0),
                "url": album.get("productUrl"),
            })
        page_token = data.get("nextPageToken")
        if not page_token or len(albums) >= 500:
            break
    return _note_if_empty(albums)


@google_api("Photos", default=list)
def search_photos(query: str, account: str = "main") -> list[dict[str, Any]]:
    """
    Search photos by date, content category, or text in filename/description.

    Parameters:
        query:   "2024", "2024-07", "2024-07-15", "today"; a category such as "food",
                 "pets", "landscapes", "selfies", "receipts"; or any text, matched
                 against filenames and descriptions.
        account: must be a Photos-enabled account (default "main").

    Returns:
        list of photo dicts {photo_id, filename, date, url, image_url, mime_type,
        description, width, height}, up to google.photos_max_results. Empty on error
        or no match (explanation recorded). App-created media only (API policy).

    Supports: main only.
    """
    if not _allowed(account):
        return []
    session = get_authorized_session(account)
    if session is None:
        return []
    limit = int(_cfg().get("google.photos_max_results", 10))
    text = str(query or "").strip()
    lowered = text.lower()

    filters: dict[str, Any] | None = None
    if lowered == "today":
        today = date.today()
        filters = {"dateFilter": {"dates": [{"year": today.year, "month": today.month, "day": today.day}]}}
    elif _date_filter(text):
        filters = {"dateFilter": _date_filter(text)}
    elif lowered.rstrip("s") in {c.rstrip("s") for c in _CATEGORIES}:
        category = next(c for c in _CATEGORIES if c.rstrip("s") == lowered.rstrip("s"))
        filters = {"contentFilter": {"includedContentCategories": [category.upper()]}}

    if filters is not None:
        data = _request(session, "POST", "mediaItems:search", json={"pageSize": min(100, limit), "filters": filters})
        return _note_if_empty([_format_item(i) for i in data.get("mediaItems", []) or []][:limit])

    # Free text: scan recent items and match filename/description.
    matches: list[dict[str, Any]] = []
    page_token = None
    for _ in range(5):  # at most 500 items scanned
        params: dict[str, Any] = {"pageSize": 100}
        if page_token:
            params["pageToken"] = page_token
        data = _request(session, "GET", "mediaItems", params=params)
        for item in data.get("mediaItems", []) or []:
            haystack = f"{item.get('filename', '')} {item.get('description', '')}".lower()
            if lowered in haystack:
                matches.append(_format_item(item))
                if len(matches) >= limit:
                    return matches
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return _note_if_empty(matches)


@google_api("Photos", default=list)
def get_recent_photos(max_results: int = 10, account: str = "main") -> list[dict[str, Any]]:
    """
    Return the most recent photos' metadata: URL, date, filename (and more).

    Parameters:
        max_results: how many (default 10; capped at 100).
        account:     must be a Photos-enabled account (default "main").

    Returns:
        list of photo dicts (see search_photos), newest first. Empty on error or if the
        app has no media yet (explanation recorded). App-created media only (API policy).

    Supports: main only.
    """
    if not _allowed(account):
        return []
    session = get_authorized_session(account)
    if session is None:
        return []
    count = max(1, min(100, int(max_results or _cfg().get("google.photos_max_results", 10))))
    data = _request(session, "GET", "mediaItems", params={"pageSize": count})
    return _note_if_empty([_format_item(i) for i in data.get("mediaItems", []) or []][:count])
