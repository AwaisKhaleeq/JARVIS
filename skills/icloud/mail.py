"""
skills/icloud/mail.py — iCloud Mail via IMAP (read) and SMTP (send).

Reading uses Python's standard imaplib over SSL to icloud.imap_host:imap_port;
sending uses smtplib with STARTTLS to icloud.smtp_host:smtp_port. Both log in
with the app-specific password from .env (skills/icloud/auth.py).

Email ids are IMAP **UIDs** (stable numbers per folder). Functions that take
an email_id also take `folder` (default "INBOX") because a UID is only
meaningful inside its folder. Reading never changes the \\Seen flag
(BODY.PEEK); only mark_read() does.

Every function is wrapped by @icloud_api: connection errors, auth failures
and timeouts are logged, an empty result is returned, and the reason is
recorded for the LLM. Each call opens its own short IMAP session, so calls
are thread-safe and a dropped connection never lingers.
"""

from __future__ import annotations

import base64
import html
import imaplib
import re
import time
from contextlib import contextmanager
from email import message_from_bytes, policy
from email.message import EmailMessage, Message
from email.utils import formatdate, make_msgid, parsedate_to_datetime
from typing import Any, Iterator

from loguru import logger

from core.logger import log_action
from skills.icloud.auth import (from_address, get_imap_connection, get_smtp_connection, icloud_api,
                                message, record_error, setting)

_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\)\s+(?:"(?P<delim>(?:\\.|[^"])*)"|NIL)\s+(?P<name>.+)$')
_MSG_START_RE = re.compile(rb"^\d+ \(")
_UID_RE = re.compile(rb"UID (\d+)")
_FLAGS_RE = re.compile(rb"FLAGS \(([^)]*)\)")
_SECTION_RE = re.compile(rb"BODY\[([^\]]*)\]", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)
_SPACES_RE = re.compile(r"\s+")
_BLANKS_RE = re.compile(r"\n\s*\n\s*\n+")
_SPECIAL_USE = {"trash": b"\\Trash", "deleted": b"\\Trash", "bin": b"\\Trash", "archive": b"\\Archive",
                "junk": b"\\Junk", "spam": b"\\Junk", "sent": b"\\Sent", "drafts": b"\\Drafts"}


# ----------------------------------------------------- mailbox name codec
def decode_mailbox(raw: str) -> str:
    """Decode an IMAP modified-UTF-7 mailbox name (RFC 3501 §5.1.3) to normal text."""
    out, i = [], 0
    while i < len(raw):
        if raw[i] == "&":
            end = raw.find("-", i)
            if end == -1:
                out.append(raw[i:])
                break
            chunk = raw[i + 1:end]
            if not chunk:
                out.append("&")
            else:
                padded = chunk.replace(",", "/") + "=" * (-len(chunk) % 4)
                out.append(base64.b64decode(padded).decode("utf-16-be", errors="replace"))
            i = end + 1
        else:
            out.append(raw[i])
            i += 1
    return "".join(out)


def encode_mailbox(name: str) -> str:
    """Encode a mailbox name to IMAP modified UTF-7."""
    out, buffer = [], []

    def flush() -> None:
        """Emit buffered non-ASCII characters as a &...- base64 run."""
        if buffer:
            data = base64.b64encode("".join(buffer).encode("utf-16-be")).decode("ascii")
            out.append("&" + data.rstrip("=").replace("/", ",") + "-")
            buffer.clear()

    for ch in name:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buffer.append(ch)
    flush()
    return "".join(out)


def _quote(text: str) -> str:
    """Quote a string for an IMAP command argument."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


# ----------------------------------------------------------------- helpers
@contextmanager
def _imap() -> Iterator[imaplib.IMAP4_SSL | None]:
    """Open an authenticated IMAP session and always log out afterwards."""
    conn = get_imap_connection()
    try:
        yield conn
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass


def _select(conn: imaplib.IMAP4_SSL, folder: str, readonly: bool = True) -> None:
    """Select a folder (raises imaplib.IMAP4.error with a clear message if it doesn't exist)."""
    typ, data = conn.select(_quote(encode_mailbox(folder)), readonly=readonly)
    if typ != "OK":
        raise imaplib.IMAP4.error(message("icloud_not_found", what="Folder", name=folder, service="Mail")
                                  + f" ({data[0].decode(errors='replace') if data and data[0] else ''})")


def _parse_fetch(data: list[Any]) -> list[dict[str, Any]]:
    """
    Parse imaplib FETCH output into [{uid, flags, sections: {SECTION: bytes}}].

    imaplib returns a flat list where each literal arrives as a
    (descriptor, bytes) tuple and trailing items (e.g. FLAGS) as bare bytes.
    """
    messages: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2:
            head, literal = item[0], item[1]
            if _MSG_START_RE.match(head) or current is None:
                current = {"meta": b"", "sections": {}}
                messages.append(current)
            current["meta"] += head
            sections = _SECTION_RE.findall(head)
            key = sections[-1].upper().decode("ascii", errors="replace") if sections else ""
            current["sections"][key.split(" ")[0]] = literal
        elif isinstance(item, bytes):
            if _MSG_START_RE.match(item):
                current = {"meta": item, "sections": {}}
                messages.append(current)
            elif current is not None:
                current["meta"] += item
    parsed = []
    for msg in messages:
        uid_match = _UID_RE.search(msg["meta"])
        if not uid_match:
            continue
        flags_match = _FLAGS_RE.search(msg["meta"])
        flags = flags_match.group(1).decode("ascii", errors="replace").split() if flags_match else []
        parsed.append({"uid": uid_match.group(1).decode(), "flags": flags, "sections": msg["sections"]})
    return parsed


def _iso_date(raw: str | None) -> str:
    """RFC 2822 date header -> local ISO 8601 (raw text if unparsable)."""
    if not raw:
        return ""
    try:
        return parsedate_to_datetime(raw).astimezone().isoformat(timespec="minutes")
    except Exception:
        return str(raw)


def _html_to_text(markup: str) -> str:
    """Minimal HTML -> text for HTML-only emails."""
    text = _STYLE_RE.sub("", markup)
    text = re.sub(r"<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", text, flags=re.I)
    text = html.unescape(_TAG_RE.sub("", text))
    return _BLANKS_RE.sub("\n\n", text).strip()


def _body_text(msg: Message) -> tuple[str, list[str]]:
    """Return (best plain-text body, attachment filenames) from a parsed message."""
    plain, rich, attachments = "", "", []
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if part.is_multipart():
            continue
        filename = part.get_filename()
        disposition = (part.get_content_disposition() or "").lower()
        if filename or disposition == "attachment":
            attachments.append(filename or "(unnamed attachment)")
            continue
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        try:
            content = part.get_content()
        except Exception:
            payload = part.get_payload(decode=True) or b""
            content = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if ctype == "text/plain" and not plain:
            plain = str(content)
        elif ctype == "text/html" and not rich:
            rich = str(content)
    return (plain or (_html_to_text(rich) if rich else "")).strip(), attachments


def _summary(item: dict[str, Any]) -> dict[str, Any]:
    """Build the email summary dict from a FETCH of full header + partial text."""
    header = item["sections"].get("HEADER", b"")
    text = item["sections"].get("TEXT", b"")
    msg = message_from_bytes(header + b"\r\n" + text if not header.endswith(b"\r\n\r\n") else header + text,
                             policy=policy.default)
    try:
        body, _ = _body_text(msg)
    except Exception:
        body = text.decode("utf-8", errors="replace")
    snippet = _SPACES_RE.sub(" ", body).strip()[: int(setting("mail_snippet_chars", 200))]
    return {
        "email_id": item["uid"],
        "sender": str(msg.get("From", "")),
        "subject": str(msg.get("Subject", "")) or "(no subject)",
        "snippet": snippet,
        "date": _iso_date(msg.get("Date")),
        "unread": "\\Seen" not in item["flags"],
    }


def _fetch_summaries(conn: imaplib.IMAP4_SSL, uids: list[str]) -> list[dict[str, Any]]:
    """Fetch header + the first few KB of text for each UID; return summaries newest first."""
    if not uids:
        return []
    snippet_bytes = max(1024, int(setting("mail_snippet_chars", 200)) * 20)
    typ, data = conn.uid("FETCH", ",".join(uids),
                         f"(UID FLAGS BODY.PEEK[HEADER] BODY.PEEK[TEXT]<0.{snippet_bytes}>)")
    if typ != "OK":
        raise imaplib.IMAP4.error(f"FETCH failed: {data}")
    by_uid = {}
    for item in _parse_fetch(data):
        try:
            by_uid[item["uid"]] = _summary(item)
        except Exception as exc:
            logger.debug("Could not summarise iCloud message {}: {}", item.get("uid"), exc)
    return [by_uid[u] for u in uids if u in by_uid]


def _search_uids(conn: imaplib.IMAP4_SSL, *criteria: str) -> list[str]:
    """Run UID SEARCH and return matching UIDs as strings (ascending)."""
    typ, data = conn.uid("SEARCH", None, *criteria)
    if typ != "OK":
        raise imaplib.IMAP4.error(f"SEARCH failed: {data}")
    return [u.decode() for u in (data[0] or b"").split()]


def _folders(conn: imaplib.IMAP4_SSL) -> list[dict[str, Any]]:
    """LIST every mailbox and return [{name, flags, delimiter}]."""
    typ, data = conn.list()
    if typ != "OK":
        raise imaplib.IMAP4.error(f"LIST failed: {data}")
    folders = []
    for line in data or []:
        if isinstance(line, tuple):
            line = line[0] + b" " + _quote(line[1].decode("utf-8", errors="replace")).encode()
        if not isinstance(line, bytes):
            continue
        match = _LIST_RE.match(line.strip())
        if not match:
            continue
        raw_name = match.group("name").strip().decode("utf-8", errors="replace")
        if raw_name.startswith('"') and raw_name.endswith('"'):
            raw_name = raw_name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        folders.append({
            "name": decode_mailbox(raw_name),
            "flags": match.group("flags").decode("ascii", errors="replace").split(),
            "delimiter": (match.group("delim") or b"").decode(errors="replace"),
        })
    return folders


def _resolve_folder(conn: imaplib.IMAP4_SSL, folder_name: str) -> str | None:
    """Match a folder by name (case-insensitive) or by role ("trash", "archive", "junk"...)."""
    folders = _folders(conn)
    wanted = folder_name.strip().lower()
    for folder in folders:
        if folder["name"].lower() == wanted:
            return folder["name"]
    special = _SPECIAL_USE.get(wanted)
    if special:
        for folder in folders:
            if special.decode() in folder["flags"]:
                return folder["name"]
    for folder in folders:  # e.g. "deleted" -> "Deleted Messages"
        if folder["name"].lower().startswith(wanted):
            return folder["name"]
    record_error(message("icloud_not_found", what="Folder", name=folder_name, service="Mail")
                 + " Available: " + ", ".join(f["name"] for f in folders))
    return None


# ---------------------------------------------------------------- public API
@icloud_api("Mail", default=lambda: 0)
def get_unread_count() -> int:
    """
    Return the number of unread emails in the iCloud INBOX.

    Returns: integer (0 on error — the tool layer reports the error separately).
    """
    with _imap() as conn:
        if conn is None:
            return 0
        typ, data = conn.status(_quote("INBOX"), "(UNSEEN)")
        if typ != "OK" or not data:
            raise imaplib.IMAP4.error(f"STATUS failed: {data}")
        match = re.search(rb"UNSEEN (\d+)", data[0])
        return int(match.group(1)) if match else 0


@icloud_api("Mail", default=list)
def read_inbox(max_results: int = 10) -> list[dict[str, Any]]:
    """
    Fetch the latest emails in the iCloud INBOX (does not mark them read).

    Parameters:
        max_results: how many emails, newest first (default 10).

    Returns:
        list of dicts {email_id (UID), sender, subject, snippet, date (ISO), unread}.
        Empty on error.
    """
    with _imap() as conn:
        if conn is None:
            return []
        _select(conn, "INBOX")
        uids = _search_uids(conn, "ALL")
        newest = list(reversed(uids[-max(1, int(max_results)):]))
        return _fetch_summaries(conn, newest)


@icloud_api("Mail", default=list)
def search_emails(query: str, max_results: int | None = None, folder: str = "INBOX") -> list[dict[str, Any]]:
    """
    Search emails whose subject OR sender contains a keyword.

    Parameters:
        query:       keyword, e.g. "invoice" or "ahmed" or "ahmed@example.com".
        max_results: limit (default icloud.mail_max_results).
        folder:      mailbox to search (default "INBOX").

    Returns: list of email summary dicts (see read_inbox), newest first. Empty on error.
    """
    text = str(query or "").strip()
    if not text:
        record_error("Give a keyword to search for.")
        return []
    limit = int(max_results or setting("mail_max_results", 10))
    with _imap() as conn:
        if conn is None:
            return []
        _select(conn, folder)
        if text.isascii():
            uids = _search_uids(conn, "OR", "FROM", _quote(text), "SUBJECT", _quote(text))
        else:
            # Non-ASCII terms must be sent as a UTF-8 literal (one literal per command).
            conn.literal = text.encode("utf-8")
            typ, data = conn.uid("SEARCH", "CHARSET", "UTF-8", "SUBJECT")
            if typ != "OK":
                raise imaplib.IMAP4.error(f"SEARCH failed: {data}")
            uids = [u.decode() for u in (data[0] or b"").split()]
        newest = list(reversed(uids[-max(1, limit):]))
        return _fetch_summaries(conn, newest)


@icloud_api("Mail", default=lambda: None)
def get_email(email_id: str, folder: str = "INBOX") -> dict[str, Any] | None:
    """
    Fetch one email's full headers and decoded body by UID (does not mark it read).

    Parameters:
        email_id: the UID from read_inbox / search_emails.
        folder:   folder the UID belongs to (default "INBOX").

    Returns:
        dict {email_id, sender, to, cc, reply_to, subject, date, message_id, body,
        attachments, unread, folder}; body is plain text truncated to
        icloud.mail_body_max_chars. None if not found or on error.
    """
    with _imap() as conn:
        if conn is None:
            return None
        _select(conn, folder)
        typ, data = conn.uid("FETCH", str(email_id), "(UID FLAGS BODY.PEEK[])")
        if typ != "OK":
            raise imaplib.IMAP4.error(f"FETCH failed: {data}")
        items = _parse_fetch(data)
        if not items or "" not in items[0]["sections"]:
            record_error(message("icloud_not_found", what="Email", name=email_id, service="Mail"))
            return None
        item = items[0]
        msg = message_from_bytes(item["sections"][""], policy=policy.default)
        body, attachments = _body_text(msg)
        max_chars = int(setting("mail_body_max_chars", 8000))
        if len(body) > max_chars:
            body = body[:max_chars] + "\n...[truncated]"
        return {
            "email_id": item["uid"],
            "sender": str(msg.get("From", "")),
            "to": str(msg.get("To", "")),
            "cc": str(msg.get("Cc", "")),
            "reply_to": str(msg.get("Reply-To", "")),
            "subject": str(msg.get("Subject", "")) or "(no subject)",
            "date": _iso_date(msg.get("Date")),
            "message_id": str(msg.get("Message-ID", "")),
            "body": body,
            "attachments": attachments,
            "unread": "\\Seen" not in item["flags"],
            "folder": folder,
        }


@icloud_api("Mail", default=lambda: None)
def send_email(to: str, subject: str, body: str) -> dict[str, Any] | None:
    """
    Send a plain-text email through iCloud SMTP (STARTTLS) with the app-specific password.

    A copy is saved to icloud.sent_folder via IMAP APPEND (iCloud SMTP does not
    do this itself); failing to save the copy does not fail the send.

    Parameters:
        to:      recipient(s), comma-separated.
        subject: subject line.
        body:    plain-text body.

    Returns: {to, subject, from, message_id, saved_to_sent} on success, None on error.
    The brain is instructed to read the email back and get a "yes" first.
    """
    recipients = [r.strip() for r in str(to).split(",") if r.strip()]
    if not recipients:
        record_error("No recipient given.")
        return None
    sender = from_address()
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1] if "@" in sender else None)
    msg.set_content(body)

    server = get_smtp_connection()
    if server is None:
        return None
    try:
        server.send_message(msg, from_addr=sender, to_addrs=recipients)
    finally:
        try:
            server.quit()
        except Exception:
            pass
    log_action("icloud", "Sent email", to=msg["To"], subject=subject)

    saved = False
    sent_folder = str(setting("sent_folder") or "").strip()
    if sent_folder:
        try:
            with _imap() as conn:
                if conn is not None:
                    typ, _ = conn.append(_quote(encode_mailbox(sent_folder)), "(\\Seen)",
                                         imaplib.Time2Internaldate(time.time()), msg.as_bytes())
                    saved = typ == "OK"
        except Exception as exc:
            logger.warning("Sent, but could not save a copy to '{}': {}", sent_folder, exc)
    return {"to": msg["To"], "subject": subject, "from": sender,
            "message_id": msg["Message-ID"], "saved_to_sent": saved}


@icloud_api("Mail", default=lambda: False)
def mark_read(email_id: str, folder: str = "INBOX") -> bool:
    """
    Mark an email as read (adds the \\Seen flag).

    Parameters:
        email_id: UID of the email.
        folder:   folder the UID belongs to (default "INBOX").

    Returns: True on success, False if not found or on error.
    """
    with _imap() as conn:
        if conn is None:
            return False
        _select(conn, folder, readonly=False)
        typ, data = conn.uid("STORE", str(email_id), "+FLAGS", "(\\Seen)")
        if typ != "OK" or not data or data[0] is None:
            record_error(message("icloud_not_found", what="Email", name=email_id, service="Mail"))
            return False
        log_action("icloud", "Marked email read", email_id=email_id, folder=folder)
        return True


@icloud_api("Mail", default=lambda: False)
def move_to_folder(email_id: str, folder_name: str, source_folder: str = "INBOX") -> bool:
    """
    Move an email to another mailbox folder.

    `folder_name` may be an exact folder name (case-insensitive) or a role
    such as "trash", "archive", "junk"/"spam", "sent" or "drafts", which is
    matched through the server's special-use flags.

    Parameters:
        email_id:      UID of the email in source_folder.
        folder_name:   destination folder.
        source_folder: where the email is now (default "INBOX").

    Returns: True on success, False if the folder/email doesn't exist or on error.
    """
    with _imap() as conn:
        if conn is None:
            return False
        destination = _resolve_folder(conn, folder_name)
        if destination is None:
            return False
        _select(conn, source_folder, readonly=False)
        target = _quote(encode_mailbox(destination))
        # Ask again after login: servers often advertise MOVE/UIDPLUS only post-authentication.
        typ, caps_data = conn.capability()
        caps = set((caps_data[0] or b"").decode(errors="replace").upper().split()) if typ == "OK" else set()
        caps |= {str(c).upper() for c in conn.capabilities}
        if "MOVE" in caps:
            typ, data = conn.uid("MOVE", str(email_id), target)
            if typ != "OK":
                raise imaplib.IMAP4.error(f"MOVE failed: {data}")
        else:
            typ, data = conn.uid("COPY", str(email_id), target)
            if typ != "OK":
                raise imaplib.IMAP4.error(f"COPY failed: {data}")
            conn.uid("STORE", str(email_id), "+FLAGS", "(\\Deleted)")
            if "UIDPLUS" in caps:
                conn.uid("EXPUNGE", str(email_id))
            else:
                conn.expunge()
        log_action("icloud", "Moved email", email_id=email_id, source=source_folder, destination=destination)
        return True


@icloud_api("Mail", default=list)
def list_folders() -> list[dict[str, Any]]:
    """
    List every iCloud mailbox folder.

    Returns: list of dicts {name, flags, delimiter} (flags include special-use
    markers like \\Trash, \\Sent, \\Junk, \\Archive). Empty on error.
    """
    with _imap() as conn:
        if conn is None:
            return []
        return _folders(conn)
