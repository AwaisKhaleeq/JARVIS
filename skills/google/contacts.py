"""
skills/google/contacts.py — Google Contacts (People API) for JARVIS.

Search, list and read contacts. Read-only by design (scope
contacts.readonly) — JARVIS uses contacts to look up who to email or call.

Every function takes an optional `account` (default "main") and is wrapped
by @google_api so errors are logged and an empty result is returned.
Supports: all accounts (for uni this is your personal contacts in the
university account; the university directory is separate and may be
restricted by the admin).
"""

from __future__ import annotations

import threading
from typing import Any

from skills.google.auth import _cfg, get_google_service, google_api

_SUMMARY_FIELDS = "names,emailAddresses,phoneNumbers"
_FULL_FIELDS = ("names,nicknames,emailAddresses,phoneNumbers,addresses,birthdays,organizations,"
                "biographies,urls,relations,events,memberships,metadata")

# People API search needs one "warm-up" request per account to fill its cache.
_warmed_up: set[str] = set()
_warmup_lock = threading.Lock()


# ----------------------------------------------------------------- helpers
def _service(account: str) -> Any | None:
    """Return the People v1 service for an account (None if unavailable)."""
    return get_google_service("people", "v1", account=account)


def _primary(values: list[dict[str, Any]] | None, key: str) -> str:
    """Return the primary (or first) value of a People API list field."""
    if not values:
        return ""
    primary = next((v for v in values if (v.get("metadata") or {}).get("primary")), values[0])
    return str(primary.get(key, ""))


def _format_summary(person: dict[str, Any]) -> dict[str, Any]:
    """Convert a person resource into the short contact dict (name, email, phone)."""
    return {
        "contact_id": person.get("resourceName"),
        "name": _primary(person.get("names"), "displayName") or "(no name)",
        "email": _primary(person.get("emailAddresses"), "value"),
        "phone": _primary(person.get("phoneNumbers"), "value"),
        "all_emails": [e.get("value") for e in person.get("emailAddresses", []) or [] if e.get("value")],
        "all_phones": [p.get("value") for p in person.get("phoneNumbers", []) or [] if p.get("value")],
    }


def _normalise_id(contact_id: str) -> str:
    """Accept 'people/c123' or 'c123' and return the full resource name."""
    text = str(contact_id).strip()
    return text if text.startswith("people/") else f"people/{text}"


# ---------------------------------------------------------------- public API
@google_api("Contacts", default=list)
def search_contacts(name: str, account: str = "main") -> list[dict[str, Any]]:
    """
    Search contacts by name (also matches email, phone, organisation).

    Parameters:
        name:    text to search for, e.g. "Aisha" or "ali@".
        account: account label/alias/email (default "main").

    Returns:
        list of dicts {contact_id, name, email, phone, all_emails, all_phones}
        (up to google.contacts_max_results). Empty on error.

    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return []
    people = service.people()
    with _warmup_lock:
        if account not in _warmed_up:
            people.searchContacts(query="", readMask=_SUMMARY_FIELDS).execute()
            _warmed_up.add(account)
    limit = min(30, int(_cfg().get("google.contacts_max_results", 20)))
    response = people.searchContacts(query=str(name), readMask=_SUMMARY_FIELDS, pageSize=limit).execute()
    return [_format_summary(r.get("person", {})) for r in response.get("results", []) or []]


@google_api("Contacts", default=list)
def list_contacts(max_results: int = 20, account: str = "main") -> list[dict[str, Any]]:
    """
    List contacts, most recently modified first.

    Parameters:
        max_results: maximum contacts to return (default 20).
        account:     account label/alias/email (default "main").

    Returns: list of short contact dicts (see search_contacts). Empty on error.
    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return []
    wanted = max(1, int(max_results))
    contacts: list[dict[str, Any]] = []
    page_token = None
    while len(contacts) < wanted:
        response = service.people().connections().list(
            resourceName="people/me",
            personFields=_SUMMARY_FIELDS,
            pageSize=min(1000, wanted - len(contacts)),
            sortOrder="LAST_MODIFIED_DESCENDING",
            pageToken=page_token,
        ).execute()
        contacts.extend(_format_summary(p) for p in response.get("connections", []) or [])
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return contacts[:wanted]


@google_api("Contacts", default=lambda: None)
def get_contact(contact_id: str, account: str = "main") -> dict[str, Any] | None:
    """
    Return full details for one contact.

    Parameters:
        contact_id: resource name from search/list ("people/c123..." or just "c123...").
        account:    account label/alias/email (default "main").

    Returns:
        dict with contact_id, name, nickname, emails, phones, addresses, birthday,
        organisations, notes, urls, relations, events — or None on error.

    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return None
    person = service.people().get(resourceName=_normalise_id(contact_id), personFields=_FULL_FIELDS).execute()

    def _birthday() -> str:
        """Format the first birthday as YYYY-MM-DD / --MM-DD."""
        for b in person.get("birthdays", []) or []:
            d = b.get("date") or {}
            if d.get("month") and d.get("day"):
                year = f"{d['year']:04d}" if d.get("year") else "-"
                return f"{year}-{d['month']:02d}-{d['day']:02d}"
            if b.get("text"):
                return str(b["text"])
        return ""

    return {
        "contact_id": person.get("resourceName"),
        "name": _primary(person.get("names"), "displayName") or "(no name)",
        "nickname": _primary(person.get("nicknames"), "value"),
        "emails": [{"value": e.get("value"), "type": e.get("type", "")}
                   for e in person.get("emailAddresses", []) or []],
        "phones": [{"value": p.get("value"), "type": p.get("type", "")}
                   for p in person.get("phoneNumbers", []) or []],
        "addresses": [a.get("formattedValue", "") for a in person.get("addresses", []) or []],
        "birthday": _birthday(),
        "organisations": [
            " — ".join(x for x in (o.get("title", ""), o.get("name", "")) if x)
            for o in person.get("organizations", []) or []
        ],
        "notes": _primary(person.get("biographies"), "value"),
        "urls": [u.get("value") for u in person.get("urls", []) or []],
        "relations": [f"{r.get('type', '')}: {r.get('person', '')}" for r in person.get("relations", []) or []],
        "events": [
            f"{e.get('type', '')}: {(e.get('date') or {}).get('month', '?')}/{(e.get('date') or {}).get('day', '?')}"
            for e in person.get("events", []) or []
        ],
    }
