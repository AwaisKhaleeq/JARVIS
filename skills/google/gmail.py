"""
skills/google/gmail.py — Gmail for JARVIS (read, search, send, label, mark read).

Every function takes an optional `account` ("main" by default, or "work" /
"uni" / any alias or email from config.yaml) and gets its API client from
skills.google.auth.get_google_service(), so auth is never handled here.

All functions are wrapped by @google_api: on any error (not logged in,
403 from a university admin, network failure...) they log the problem,
record a clear reason for the LLM, and return an empty result instead of
raising. Supports: all accounts (main, work, uni — uni only if its admin
allows third-party apps).

Scope used: https://www.googleapis.com/auth/gmail.modify (from config.yaml).
"""

from __future__ import annotations

import base64
import html
import re
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from typing import Any

from loguru import logger

from core.logger import log_action
from skills.google.auth import _cfg, get_google_service, google_api, record_error

_SUMMARY_HEADERS = ["From", "To", "Subject", "Date"]
_TAG_RE = re.compile(r"<[^>]+>")
_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)
_BLANKS_RE = re.compile(r"\n\s*\n\s*\n+")


# ----------------------------------------------------------------- helpers
def _service(account: str) -> Any | None:
    """Return the Gmail v1 service for an account (None if unavailable)."""
    return get_google_service("gmail", "v1", account=account)


def _headers(message: dict[str, Any]) -> dict[str, str]:
    """Return a message's headers as {name: value} (first occurrence wins)."""
    result: dict[str, str] = {}
    for header in message.get("payload", {}).get("headers", []) or []:
        result.setdefault(header.get("name", ""), header.get("value", ""))
    return result


def _iso_date(raw: str) -> str:
    """Convert an RFC 2822 Date header to ISO 8601 (returns the raw string if unparsable)."""
    try:
        return parsedate_to_datetime(raw).isoformat(timespec="minutes")
    except Exception:
        return raw


def _summary(message: dict[str, Any]) -> dict[str, Any]:
    """Build the standard email summary dict used by read_inbox/search_emails."""
    headers = _headers(message)
    labels = message.get("labelIds", []) or []
    return {
        "email_id": message.get("id"),
        "thread_id": message.get("threadId"),
        "sender": headers.get("From", ""),
        "subject": headers.get("Subject", "(no subject)"),
        "snippet": html.unescape(message.get("snippet", "")),
        "date": _iso_date(headers.get("Date", "")),
        "unread": "UNREAD" in labels,
    }


def _decode(data: str | None) -> str:
    """Decode Gmail's base64url body data to text."""
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")


def _html_to_text(markup: str) -> str:
    """Very small HTML -> plain text conversion for HTML-only emails."""
    text = _STYLE_RE.sub("", markup)
    text = re.sub(r"<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", text, flags=re.I)
    text = html.unescape(_TAG_RE.sub("", text))
    return _BLANKS_RE.sub("\n\n", text).strip()


def _walk_parts(payload: dict[str, Any]) -> tuple[str, str, list[str]]:
    """Recursively collect (plain_text, html_text, attachment_names) from a MIME payload."""
    plain, rich, attachments = "", "", []
    stack = [payload]
    while stack:
        part = stack.pop(0)
        mime = part.get("mimeType", "")
        filename = part.get("filename") or ""
        body = part.get("body", {}) or {}
        if filename:
            attachments.append(filename)
        elif mime == "text/plain" and body.get("data") and not plain:
            plain = _decode(body["data"])
        elif mime == "text/html" and body.get("data") and not rich:
            rich = _decode(body["data"])
        stack.extend(part.get("parts", []) or [])
    return plain, rich, attachments


def _fetch_summaries(service: Any, message_ids: list[str]) -> list[dict[str, Any]]:
    """Fetch metadata for many messages in one batched HTTP request, preserving order."""
    if not message_ids:
        return []
    results: dict[str, dict[str, Any]] = {}

    def _callback(request_id: str, response: dict[str, Any], exception: Exception | None) -> None:
        """Store each batched response (failed items are logged and skipped)."""
        if exception is not None:
            logger.debug("Gmail batch item {} failed: {}", request_id, exception)
            return
        results[request_id] = response

    for start in range(0, len(message_ids), 50):
        batch = service.new_batch_http_request(callback=_callback)
        for message_id in message_ids[start:start + 50]:
            batch.add(
                service.users().messages().get(
                    userId="me", id=message_id, format="metadata", metadataHeaders=_SUMMARY_HEADERS
                ),
                request_id=message_id,
            )
        batch.execute()
    return [_summary(results[mid]) for mid in message_ids if mid in results]


def _list_ids(service: Any, query: str | None, label_ids: list[str] | None, max_results: int) -> list[str]:
    """Return up to max_results message ids matching a query and/or labels (newest first)."""
    ids: list[str] = []
    page_token = None
    while len(ids) < max_results:
        response = service.users().messages().list(
            userId="me",
            q=query or None,
            labelIds=label_ids or None,
            maxResults=min(500, max_results - len(ids)),
            pageToken=page_token,
        ).execute()
        ids.extend(m["id"] for m in response.get("messages", []) or [])
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return ids[:max_results]


# ---------------------------------------------------------------- public API
@google_api("Gmail", default=list)
def read_inbox(max_results: int = 10, account: str = "main") -> list[dict[str, Any]]:
    """
    Fetch the latest emails in the inbox.

    Parameters:
        max_results: how many emails to return (newest first).
        account:     "main" (default), "work", "uni", an alias, or the email address.

    Returns:
        list of dicts: {email_id, thread_id, sender, subject, snippet, date (ISO), unread}.
        Empty list on any error (reason available via auth.last_error()).

    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return []
    ids = _list_ids(service, None, ["INBOX"], max(1, int(max_results)))
    return _fetch_summaries(service, ids)


@google_api("Gmail", default=list)
def search_emails(query: str, account: str = "main", max_results: int | None = None) -> list[dict[str, Any]]:
    """
    Search emails using Gmail search syntax.

    Parameters:
        query:       any Gmail query, e.g. "from:boss@x.com is:unread", "subject:invoice newer_than:7d".
        account:     account label/alias/email (default "main").
        max_results: limit (default google.gmail_max_results from config.yaml).

    Returns:
        list of email summary dicts (same format as read_inbox). Empty on error.

    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return []
    limit = int(max_results or _cfg().get("google.gmail_max_results", 10))
    ids = _list_ids(service, str(query), None, max(1, limit))
    return _fetch_summaries(service, ids)


@google_api("Gmail", default=lambda: None)
def get_email(email_id: str, account: str = "main") -> dict[str, Any] | None:
    """
    Fetch one email with its full decoded body.

    Parameters:
        email_id: the Gmail message id (from read_inbox / search_emails).
        account:  account label/alias/email (default "main").

    Returns:
        dict {email_id, thread_id, sender, to, cc, subject, date, body, attachments, labels, unread},
        where body is plain text (HTML-only emails are converted) truncated to
        google.gmail_body_max_chars. None on error.

    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return None
    message = service.users().messages().get(userId="me", id=email_id, format="full").execute()
    headers = _headers(message)
    plain, rich, attachments = _walk_parts(message.get("payload", {}))
    body = plain or (_html_to_text(rich) if rich else "") or html.unescape(message.get("snippet", ""))
    max_chars = int(_cfg().get("google.gmail_body_max_chars", 8000))
    if len(body) > max_chars:
        body = body[:max_chars] + "\n...[truncated]"
    labels = message.get("labelIds", []) or []
    return {
        "email_id": message.get("id"),
        "thread_id": message.get("threadId"),
        "sender": headers.get("From", ""),
        "to": headers.get("To", ""),
        "cc": headers.get("Cc", ""),
        "subject": headers.get("Subject", "(no subject)"),
        "date": _iso_date(headers.get("Date", "")),
        "body": body.strip(),
        "attachments": attachments,
        "labels": labels,
        "unread": "UNREAD" in labels,
    }


@google_api("Gmail", default=lambda: None)
def send_email(to: str, subject: str, body: str, account: str = "main") -> dict[str, Any] | None:
    """
    Compose and send a plain-text email from the chosen account.

    Parameters:
        to:      recipient address(es), comma-separated for several.
        subject: subject line.
        body:    plain-text body.
        account: which account sends it (default "main").

    Returns:
        {"email_id", "thread_id", "to", "subject"} on success, None on error.

    Supports: all accounts. The brain is instructed to confirm with the user first.
    """
    service = _service(account)
    if service is None:
        return None
    if not str(to).strip():
        record_error("No recipient given")
        return None
    message = EmailMessage()
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
    sent = service.users().messages().send(userId="me", body={"raw": raw}).execute()
    log_action("google", "Sent email", account=account, to=to, subject=subject)
    return {"email_id": sent.get("id"), "thread_id": sent.get("threadId"), "to": to, "subject": subject}


@google_api("Gmail", default=lambda: False)
def label_email(email_id: str, label_name: str, account: str = "main") -> bool:
    """
    Apply a label to an email, creating the label first if it doesn't exist.

    Parameters:
        email_id:   Gmail message id.
        label_name: label to apply (case-insensitive match against existing labels;
                    nested labels use "Parent/Child").
        account:    account label/alias/email (default "main").

    Returns: True on success, False on error.
    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return False
    labels = service.users().labels().list(userId="me").execute().get("labels", []) or []
    label_id = next((l["id"] for l in labels if l.get("name", "").lower() == label_name.lower()), None)
    if label_id is None:
        created = service.users().labels().create(
            userId="me",
            body={"name": label_name, "labelListVisibility": "labelShow", "messageListVisibility": "show"},
        ).execute()
        label_id = created["id"]
        log_action("google", "Created Gmail label", account=account, label=label_name)
    service.users().messages().modify(userId="me", id=email_id, body={"addLabelIds": [label_id]}).execute()
    log_action("google", "Labelled email", account=account, email_id=email_id, label=label_name)
    return True


@google_api("Gmail", default=lambda: False)
def mark_read(email_id: str, account: str = "main") -> bool:
    """
    Mark an email as read (removes the UNREAD label).

    Parameters:
        email_id: Gmail message id.
        account:  account label/alias/email (default "main").

    Returns: True on success, False on error.
    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return False
    service.users().messages().modify(userId="me", id=email_id, body={"removeLabelIds": ["UNREAD"]}).execute()
    log_action("google", "Marked email read", account=account, email_id=email_id)
    return True


@google_api("Gmail", default=lambda: 0)
def get_unread_count(account: str = "main") -> int:
    """
    Return the number of unread emails in the inbox.

    Parameters:
        account: account label/alias/email (default "main").

    Returns: integer count (0 on error — check auth.last_error() to tell "0" from "failed").
    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return 0
    inbox = service.users().labels().get(userId="me", id="INBOX").execute()
    return int(inbox.get("messagesUnread", 0))
