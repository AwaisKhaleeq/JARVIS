"""
skills/google/drive.py — Google Drive for JARVIS.

Search files, read Docs/Sheets/Slides/text files as text, list recently
modified files, upload local files and create folders.

Every function takes an optional `account` (default "main") and is wrapped
by @google_api so errors are logged and an empty result is returned.
Supports: all accounts (uni only if its admin allows third-party apps;
some universities restrict Drive sharing/uploads separately).

Scope used: https://www.googleapis.com/auth/drive
"""

from __future__ import annotations

import io
import mimetypes
from pathlib import Path
from typing import Any

from core.logger import log_action
from skills.google.auth import _cfg, get_google_service, google_api, record_error

_FILE_FIELDS = "id, name, mimeType, modifiedTime, size, webViewLink, parents, owners(displayName)"
FOLDER_MIME = "application/vnd.google-apps.folder"

# Google-native formats and the plain-text format each is exported as.
_EXPORT_FORMATS = {
    "application/vnd.google-apps.document": "text/plain",
    "application/vnd.google-apps.spreadsheet": "text/csv",
    "application/vnd.google-apps.presentation": "text/plain",
    "application/vnd.google-apps.script": "application/vnd.google-apps.script+json",
}

# Words the user/LLM may use for a file type -> Drive mimeType filter.
_TYPE_WORDS = {
    "folder": FOLDER_MIME, "folders": FOLDER_MIME,
    "doc": "application/vnd.google-apps.document", "docs": "application/vnd.google-apps.document",
    "document": "application/vnd.google-apps.document", "documents": "application/vnd.google-apps.document",
    "sheet": "application/vnd.google-apps.spreadsheet", "sheets": "application/vnd.google-apps.spreadsheet",
    "spreadsheet": "application/vnd.google-apps.spreadsheet", "spreadsheets": "application/vnd.google-apps.spreadsheet",
    "slides": "application/vnd.google-apps.presentation", "presentation": "application/vnd.google-apps.presentation",
    "presentations": "application/vnd.google-apps.presentation",
    "pdf": "application/pdf", "pdfs": "application/pdf",
}
_TYPE_PREFIXES = {"image": "image/", "images": "image/", "photo": "image/", "photos": "image/",
                  "video": "video/", "videos": "video/", "audio": "audio/"}


# ----------------------------------------------------------------- helpers
def _service(account: str) -> Any | None:
    """Return the Drive v3 service for an account (None if unavailable)."""
    return get_google_service("drive", "v3", account=account)


def _escape(text: str) -> str:
    """Escape a value for use inside a single-quoted Drive query string."""
    return text.replace("\\", "\\\\").replace("'", "\\'")


def _format_file(item: dict[str, Any]) -> dict[str, Any]:
    """Convert an API file resource into JARVIS's file dict."""
    owners = item.get("owners") or []
    return {
        "file_id": item.get("id"),
        "name": item.get("name"),
        "mime_type": item.get("mimeType"),
        "is_folder": item.get("mimeType") == FOLDER_MIME,
        "modified": item.get("modifiedTime"),
        "size_bytes": int(item["size"]) if item.get("size") else None,
        "link": item.get("webViewLink"),
        "owner": owners[0].get("displayName") if owners else None,
    }


def _build_query(query: str) -> str:
    """
    Turn natural input into a Drive `q` expression.

    * Raw Drive syntax (contains "contains", "=", "mimeType", " in ") is used as-is.
    * Type words ("pdf", "sheets", "folder", "images"...) become mimeType filters.
    * Remaining words are matched against file names and full text.
    """
    text = str(query or "").strip()
    if any(token in text for token in (" contains ", "=", "mimeType", " in parents", "modifiedTime")):
        return f"({text}) and trashed = false"
    clauses = ["trashed = false"]
    words: list[str] = []
    for word in text.split():
        lowered = word.lower().strip(",.")
        if lowered in _TYPE_WORDS:
            clauses.append(f"mimeType = '{_TYPE_WORDS[lowered]}'")
        elif lowered in _TYPE_PREFIXES:
            clauses.append(f"mimeType contains '{_TYPE_PREFIXES[lowered]}'")
        elif lowered not in ("file", "files", "my", "the", "a", "all"):
            words.append(word)
    if words:
        phrase = _escape(" ".join(words))
        clauses.append(f"(name contains '{phrase}' or fullText contains '{phrase}')")
    return " and ".join(clauses)


# ---------------------------------------------------------------- public API
@google_api("Drive", default=list)
def search_files(query: str, max_results: int = 10, account: str = "main") -> list[dict[str, Any]]:
    """
    Search Drive by name, content or type.

    Parameters:
        query:       e.g. "budget", "pdf invoice", "sheets 2026", "folders", or raw Drive
                     query syntax such as "name contains 'cv' and mimeType = 'application/pdf'".
        max_results: maximum files to return (default 10).
        account:     account label/alias/email (default "main").

    Returns:
        list of dicts {file_id, name, mime_type, is_folder, modified, size_bytes, link, owner},
        most recently modified first. Empty on error.

    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return []
    q = _build_query(query)
    params: dict[str, Any] = {
        "q": q, "pageSize": max(1, min(100, int(max_results))), "fields": f"files({_FILE_FIELDS})",
        "supportsAllDrives": True, "includeItemsFromAllDrives": True,
    }
    if "fullText" not in q:
        # Drive does not allow orderBy on fullText searches (those come back by relevance).
        params["orderBy"] = "modifiedTime desc"
    response = service.files().list(**params).execute()
    return [_format_file(f) for f in response.get("files", []) or []]


@google_api("Drive", default=str)
def get_file_content(file_id: str, account: str = "main") -> str:
    """
    Read a file and return its text.

    Google Docs and Slides are exported as plain text, Sheets as CSV, and
    text-like files (txt, md, csv, json, code, xml/html) are downloaded as-is.
    Binary files (PDF, images, Office files) are not converted — an empty
    string is returned and the reason recorded. Downloads are capped at
    google.drive_max_download_bytes.

    Parameters:
        file_id: Drive file id (from search_files / list_recent_files).
        account: account label/alias/email (default "main").

    Returns: the text content, or "" on error/unsupported type.
    Supports: all accounts.
    """
    from googleapiclient.http import MediaIoBaseDownload

    service = _service(account)
    if service is None:
        return ""
    meta = service.files().get(fileId=file_id, fields="id, name, mimeType, size",
                               supportsAllDrives=True).execute()
    mime = meta.get("mimeType", "")
    max_bytes = int(_cfg().get("google.drive_max_download_bytes", 5_000_000))

    if mime in _EXPORT_FORMATS:
        data = service.files().export(fileId=file_id, mimeType=_EXPORT_FORMATS[mime]).execute()
        content = data if isinstance(data, bytes) else str(data).encode("utf-8")
        return content[:max_bytes].decode("utf-8", errors="replace")

    textual = mime.startswith("text/") or mime in (
        "application/json", "application/xml", "application/javascript", "application/x-yaml",
        "application/x-python", "application/x-sh",
    )
    if not textual:
        record_error(f"'{meta.get('name')}' is a {mime} file; only Docs, Sheets, Slides and text files can be read.")
        return ""
    size = int(meta.get("size") or 0)
    if size > max_bytes:
        record_error(f"'{meta.get('name')}' is {size} bytes, larger than the {max_bytes}-byte read limit.")
        return ""
    buffer = io.BytesIO()
    downloader = MediaIoBaseDownload(buffer, service.files().get_media(fileId=file_id, supportsAllDrives=True))
    done = False
    while not done:
        _status, done = downloader.next_chunk()
    return buffer.getvalue()[:max_bytes].decode("utf-8", errors="replace")


@google_api("Drive", default=list)
def list_recent_files(max_results: int = 10, account: str = "main") -> list[dict[str, Any]]:
    """
    List the most recently modified files (folders excluded).

    Parameters:
        max_results: how many files (default 10).
        account:     account label/alias/email (default "main").

    Returns: list of file dicts (see search_files), newest first. Empty on error.
    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return []
    response = service.files().list(
        q=f"trashed = false and mimeType != '{FOLDER_MIME}'",
        orderBy="modifiedTime desc",
        pageSize=max(1, min(100, int(max_results))),
        fields=f"files({_FILE_FIELDS})",
        supportsAllDrives=True, includeItemsFromAllDrives=True,
    ).execute()
    return [_format_file(f) for f in response.get("files", []) or []]


@google_api("Drive", default=lambda: None)
def upload_file(local_path: str, folder_id: str | None = None, account: str = "main") -> dict[str, Any] | None:
    """
    Upload a local file to Drive (resumable upload, works for large files).

    Parameters:
        local_path: path of the file on this laptop.
        folder_id:  optional Drive folder id to upload into (default: My Drive root).
        account:    account label/alias/email (default "main").

    Returns: the uploaded file dict (see search_files), or None on error.
    Supports: all accounts.
    """
    from googleapiclient.http import MediaFileUpload

    service = _service(account)
    if service is None:
        return None
    path = Path(str(local_path)).expanduser()
    if not path.is_file():
        record_error(f"Local file not found: {path}")
        return None
    try:  # secrets (.env, tokens, keys) and system folders are never uploaded
        from automation.file_tools import protected

        reason = protected(path)
    except Exception:  # automation settings not loaded (e.g. in the cloud): the basic secret names
        import fnmatch

        secret = any(fnmatch.fnmatch(path.name.lower(), p) for p in
                     (".env", ".env.*", "token_*.json", "credentials.json", "client_secret*.json", "*.pem", "*.key"))
        reason = f"{path.name} holds secrets; it is never uploaded." if secret else None
    if reason:
        record_error(reason)
        return None
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    body: dict[str, Any] = {"name": path.name}
    if folder_id:
        body["parents"] = [folder_id]
    media = MediaFileUpload(str(path), mimetype=mime, resumable=True)
    created = service.files().create(body=body, media_body=media, fields=_FILE_FIELDS,
                                     supportsAllDrives=True).execute()
    log_action("google", "Uploaded file to Drive", account=account, name=path.name, folder_id=folder_id)
    return _format_file(created)


@google_api("Drive", default=lambda: None)
def create_folder(name: str, parent_id: str | None = None, account: str = "main") -> dict[str, Any] | None:
    """
    Create a folder in Drive.

    Parameters:
        name:      folder name.
        parent_id: optional parent folder id (default: My Drive root).
        account:   account label/alias/email (default "main").

    Returns: the new folder as a file dict (see search_files), or None on error.
    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return None
    body: dict[str, Any] = {"name": name, "mimeType": FOLDER_MIME}
    if parent_id:
        body["parents"] = [parent_id]
    created = service.files().create(body=body, fields=_FILE_FIELDS, supportsAllDrives=True).execute()
    log_action("google", "Created Drive folder", account=account, name=name, parent_id=parent_id)
    return _format_file(created)
