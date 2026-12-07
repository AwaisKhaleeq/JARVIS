"""
skills/icloud/contacts.py — iCloud Contacts via CardDAV (raw HTTP with requests).

How it talks to iCloud (RFC 6352 CardDAV, all over HTTPS with basic auth
using the app-specific password):

  1. PROPFIND icloud.carddav_url          -> current-user-principal
  2. PROPFIND <principal>                  -> addressbook-home-set
     (iCloud answers with a per-user host such as https://p42-contacts.icloud.com/...)
  3. PROPFIND <home> Depth:1               -> address book collections
  4. PROPFIND <book> Depth:1               -> every vCard URL (+ETag)
  5. REPORT addressbook-multiget           -> the vCards themselves, in batches
  6. vobject parses each vCard

All vCards are cached for icloud.contacts_cache_seconds so searching is
instant after the first call; discovery URLs are cached too.

Every function is wrapped by @icloud_api: errors are logged, an empty
result is returned, and the reason is recorded for the LLM. Read-only.
"""

from __future__ import annotations

import threading
import time
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import urljoin

from loguru import logger

from skills.icloud.auth import get_carddav_session, icloud_api, message, record_error, require, setting, timeout

NS = {"d": "DAV:", "card": "urn:ietf:params:xml:ns:carddav"}
_XML_HEADERS = {"Content-Type": "application/xml; charset=utf-8"}
_MULTIGET_BATCH = 100

_cache_lock = threading.Lock()
_books_cache: dict[str, Any] = {"at": 0.0, "home": "", "books": []}
_cards_cache: dict[str, Any] = {"at": 0.0, "cards": []}


# ------------------------------------------------------------------- HTTP
def _dav(session: Any, method: str, url: str, body: str, depth: str) -> ET.Element:
    """Send a WebDAV request and return the parsed multistatus XML (raises on HTTP errors)."""
    response = session.request(method, url, data=body.encode("utf-8"),
                               headers={**_XML_HEADERS, "Depth": depth}, timeout=timeout())
    if response.status_code in (401, 403):
        raise PermissionError(message("icloud_auth_failed", service="Contacts (CardDAV)"))
    if response.status_code not in (200, 207):
        raise ConnectionError(f"CardDAV {method} {url} returned HTTP {response.status_code}")
    return ET.fromstring(response.content)


def _first_href(root: ET.Element, prop_path: str) -> str | None:
    """Return the first <d:href> inside the given property path of a multistatus response."""
    node = root.find(f".//{prop_path}/d:href", NS)
    return node.text.strip() if node is not None and node.text else None


def _discover(session: Any) -> tuple[str, list[str]]:
    """Return (home_url, [address book URLs]), cached for icloud.contacts_cache_seconds."""
    ttl = float(setting("contacts_cache_seconds", 300))
    with _cache_lock:
        if _books_cache["books"] and time.monotonic() - _books_cache["at"] < ttl:
            return _books_cache["home"], list(_books_cache["books"])

    root_url = str(require("carddav_url")).rstrip("/") + "/"
    principal_xml = _dav(session, "PROPFIND", root_url,
                         '<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop>'
                         '<d:current-user-principal/></d:prop></d:propfind>', "0")
    principal = _first_href(principal_xml, "d:current-user-principal")
    if not principal:
        raise ConnectionError("CardDAV server did not return a current-user-principal")
    principal_url = urljoin(root_url, principal)

    home_xml = _dav(session, "PROPFIND", principal_url,
                    '<?xml version="1.0"?><d:propfind xmlns:d="DAV:" '
                    'xmlns:card="urn:ietf:params:xml:ns:carddav"><d:prop>'
                    '<card:addressbook-home-set/></d:prop></d:propfind>', "0")
    home = _first_href(home_xml, "card:addressbook-home-set")
    if not home:
        raise ConnectionError("CardDAV server did not return an addressbook-home-set")
    home_url = urljoin(principal_url, home)

    collections_xml = _dav(session, "PROPFIND", home_url,
                           '<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop>'
                           '<d:resourcetype/><d:displayname/></d:prop></d:propfind>', "1")
    books = []
    for response in collections_xml.findall("d:response", NS):
        href = response.findtext("d:href", default="", namespaces=NS).strip()
        if response.find(".//d:resourcetype/card:addressbook", NS) is not None and href:
            books.append(urljoin(home_url, href))
    if not books:
        raise ConnectionError("No CardDAV address books found for this Apple ID")
    with _cache_lock:
        _books_cache.update(at=time.monotonic(), home=home_url, books=books)
    logger.debug("iCloud CardDAV: {} address book(s) under {}", len(books), home_url)
    return home_url, books


def _card_urls(session: Any, book_url: str) -> list[str]:
    """List every vCard URL in one address book (Depth:1 PROPFIND)."""
    root = _dav(session, "PROPFIND", book_url,
                '<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop>'
                '<d:getetag/><d:getcontenttype/><d:resourcetype/></d:prop></d:propfind>', "1")
    urls = []
    for response in root.findall("d:response", NS):
        href = response.findtext("d:href", default="", namespaces=NS).strip()
        if not href or response.find(".//d:resourcetype/d:collection", NS) is not None:
            continue
        ctype = response.findtext(".//d:getcontenttype", default="", namespaces=NS).lower()
        if "vcard" in ctype or href.lower().endswith(".vcf"):
            urls.append(urljoin(book_url, href))
    return urls


def _multiget(session: Any, book_url: str, card_urls: list[str]) -> list[tuple[str, str]]:
    """Fetch vCards in batches with addressbook-multiget; return [(url, vcard_text)]."""
    results: list[tuple[str, str]] = []
    for start in range(0, len(card_urls), _MULTIGET_BATCH):
        batch = card_urls[start:start + _MULTIGET_BATCH]
        hrefs = "".join(f"<d:href>{_xml_escape(_path(u))}</d:href>" for u in batch)
        root = _dav(session, "REPORT", book_url,
                    '<?xml version="1.0"?><card:addressbook-multiget xmlns:d="DAV:" '
                    'xmlns:card="urn:ietf:params:xml:ns:carddav"><d:prop><d:getetag/>'
                    f'<card:address-data/></d:prop>{hrefs}</card:addressbook-multiget>', "1")
        for response in root.findall("d:response", NS):
            href = response.findtext("d:href", default="", namespaces=NS).strip()
            data = response.findtext(".//card:address-data", default="", namespaces=NS)
            if href and data:
                results.append((urljoin(book_url, href), data))
    return results


def _path(url: str) -> str:
    """Return the path part of a URL (multiget hrefs are server-relative paths)."""
    from urllib.parse import urlsplit

    return urlsplit(url).path or url


def _xml_escape(text: str) -> str:
    """Escape text for inclusion in XML."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------------------------------------------------------------- vCards
def _values(card: Any, key: str) -> list[Any]:
    """Return every ContentLine for a vCard property (lower-case key), [] if absent."""
    return list(card.contents.get(key, []))


def _types(line: Any) -> str:
    """Return a vCard line's TYPE params as a short label, e.g. 'cell' or 'work'."""
    types = [t.lower() for t in line.params.get("TYPE", []) if t.lower() not in ("pref", "internet", "voice")]
    return ",".join(types)


def _parse_vcard(text: str, url: str, full: bool = False) -> dict[str, Any] | None:
    """Parse one vCard into a contact dict (None for groups or unparsable cards)."""
    import vobject

    try:
        card = vobject.readOne(text, ignoreUnreadable=True)
    except Exception as exc:
        logger.debug("Unparsable vCard at {}: {}", url, exc)
        return None
    kind = _values(card, "x-addressbookserver-kind") or _values(card, "kind")
    if kind and str(kind[0].value).lower() == "group":
        return None

    name = str(card.fn.value).strip() if "fn" in card.contents else ""
    if not name and "n" in card.contents:
        n = card.n.value
        name = " ".join(p for p in (n.prefix, n.given, n.additional, n.family, n.suffix) if p).strip()
    org_lines = _values(card, "org")
    organisation = ""
    if org_lines:
        org_value = org_lines[0].value
        organisation = " / ".join(org_value) if isinstance(org_value, list) else str(org_value)
    if not name:
        name = organisation or "(no name)"

    emails = [{"value": str(l.value), "type": _types(l)} for l in _values(card, "email")]
    phones = [{"value": str(l.value), "type": _types(l)} for l in _values(card, "tel")]
    contact: dict[str, Any] = {
        "name": name,
        "email": emails[0]["value"] if emails else "",
        "phone": phones[0]["value"] if phones else "",
        "all_emails": [e["value"] for e in emails],
        "all_phones": [p["value"] for p in phones],
        "organisation": organisation,
        "vcard_url": url,
    }
    if not full:
        return contact

    def _text(key: str) -> str:
        """First value of a simple text property."""
        lines = _values(card, key)
        return str(lines[0].value) if lines else ""

    addresses = []
    for line in _values(card, "adr"):
        a = line.value
        parts = [a.box, a.extended, a.street, a.city, a.region, a.code, a.country]
        flat = ", ".join(" ".join(p) if isinstance(p, list) else str(p) for p in parts if p)
        addresses.append({"value": flat, "type": _types(line)})
    related = [str(l.value) for l in _values(card, "x-abrelatednames")] + \
              [str(l.value) for l in _values(card, "related")]
    contact.update({
        "emails": emails,
        "phones": phones,
        "addresses": addresses,
        "nickname": _text("nickname"),
        "title": _text("title"),
        "birthday": _text("bday"),
        "anniversary": _text("anniversary") or _text("x-anniversary"),
        "notes": _text("note"),
        "urls": [str(l.value) for l in _values(card, "url")],
        "related": related,
    })
    return contact


def _all_cards() -> list[tuple[str, str]]:
    """Return every (url, vcard_text) in all address books, cached for contacts_cache_seconds."""
    ttl = float(setting("contacts_cache_seconds", 300))
    with _cache_lock:
        if _cards_cache["cards"] and time.monotonic() - _cards_cache["at"] < ttl:
            return list(_cards_cache["cards"])
    session = get_carddav_session(verify=False)
    if session is None:
        return []
    try:
        _home, books = _discover(session)
        cards: list[tuple[str, str]] = []
        for book in books:
            cards.extend(_multiget(session, book, _card_urls(session, book)))
    finally:
        session.close()
    with _cache_lock:
        _cards_cache.update(at=time.monotonic(), cards=cards)
    logger.debug("Fetched {} iCloud vCards", len(cards))
    return cards


def _all_contacts() -> list[dict[str, Any]]:
    """Every contact (groups excluded), sorted by name."""
    contacts = [c for c in (_parse_vcard(text, url) for url, text in _all_cards()) if c]
    contacts.sort(key=lambda c: c["name"].lower())
    return contacts


# ---------------------------------------------------------------- public API
@icloud_api("Contacts", default=list)
def list_contacts(max_results: int = 20) -> list[dict[str, Any]]:
    """
    List iCloud contacts alphabetically.

    Parameters:
        max_results: maximum contacts to return (default 20).

    Returns:
        list of dicts {name, email, phone, all_emails, all_phones, organisation, vcard_url}.
        Empty on error.
    """
    return _all_contacts()[: max(1, int(max_results))]


@icloud_api("Contacts", default=list)
def search_contacts(name: str) -> list[dict[str, Any]]:
    """
    Search iCloud contacts by a name substring (also matches organisation, email and phone).

    Parameters:
        name: text to look for, case-insensitive, e.g. "ahmed".

    Returns: list of contact dicts (see list_contacts), up to icloud.contacts_max_results,
    name matches first. Empty if nothing matches or on error.
    """
    needle = str(name or "").strip().lower()
    if not needle:
        record_error("Give a name to search for.")
        return []
    limit = int(setting("contacts_max_results", 20))
    by_name, by_other = [], []
    for contact in _all_contacts():
        if needle in contact["name"].lower():
            by_name.append(contact)
        elif needle in contact["organisation"].lower() or any(needle in e.lower() for e in contact["all_emails"]) \
                or any(needle in p.replace(" ", "") for p in contact["all_phones"]):
            by_other.append(contact)
    return (by_name + by_other)[:limit]


@icloud_api("Contacts", default=lambda: None)
def get_contact(vcard_url: str) -> dict[str, Any] | None:
    """
    Fetch one contact's full details from its vCard URL.

    Parameters:
        vcard_url: the vcard_url from list_contacts / search_contacts (absolute, or a
                   server path, which is resolved against the address book home).

    Returns:
        dict with name, email, phone, emails/phones (with types), addresses, organisation,
        title, nickname, birthday, anniversary, notes, urls, related, vcard_url — or None.
    """
    session = get_carddav_session(verify=False)
    if session is None:
        return None
    try:
        url = str(vcard_url).strip()
        if not url.lower().startswith("http"):
            home, _ = _discover(session)
            url = urljoin(home, url)
        response = session.get(url, timeout=timeout(), headers={"Accept": "text/vcard"})
        if response.status_code == 404:
            record_error(message("icloud_not_found", what="Contact", name=vcard_url, service="Contacts"))
            return None
        if response.status_code in (401, 403):
            raise PermissionError(message("icloud_auth_failed", service="Contacts (CardDAV)"))
        response.raise_for_status()
        contact = _parse_vcard(response.content.decode("utf-8", errors="replace"), url, full=True)
        if contact is None:
            record_error("That vCard is a group or could not be read.")
        return contact
    finally:
        session.close()
