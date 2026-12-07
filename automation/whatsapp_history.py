"""
automation/whatsapp_history.py — search your exported WhatsApp chats ("what did Muneeb say
about the assignment last month?").

How chats get here: on your phone, open a chat > ⋮ > More > Export chat > Without media, and
send the file to the laptop (e-mail it to yourself, Drive, Nearby Share...). Put it in
automation.whatsapp.exports_dir (memory/whatsapp_exports), or just leave it in Downloads:
files named "WhatsApp Chat with <name>.txt / .zip" there are picked up automatically.
Re-exporting a chat later replaces the old copy (same name).

Index: every chat is cut into short windows of consecutive messages and indexed twice: by
meaning (ChromaDB, the same local model as JARVIS's memory) and by exact words (SQLite FTS5,
for names, numbers, "22I2039"). A search merges both rankings (reciprocal rank fusion).
Only new or changed files are re-indexed. Everything stays on this laptop.

Both Android ("21/10/2026, 10:32 - Name: text") and iPhone ("[21/10/2026, 10:32:15 AM] Name:
text") exports are read; day/month order is detected from the file.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import threading
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from automation import CFG, ERRORS, msg
from core.logger import log_action
from skills._common import safe_api

_LOCK = threading.Lock()
_STATE: dict[str, Any] = {"collection": None, "db": None}
_LINE = re.compile(
    r"^[‎‏﻿]*\[?(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4}),?\s+(\d{1,2})[:.](\d{2})(?:[:.](\d{2}))?"
    r"\s*([AaPp]\.?\s?[Mm]\.?)?\]?\s*(?:[-–]\s*)?(.*)$")
_SKIP = re.compile(r"<media omitted>|<attached:|this message was deleted|you deleted this message|"
                   r"messages and calls are end-to-end encrypted|null$", re.IGNORECASE)
_NAME_FROM_FILE = re.compile(r"^whatsapp chat (?:with |- )?(.+?)(?:\s*\(\d+\))?$", re.IGNORECASE)


def _api(default: Any):
    """safe_api for this module."""
    return safe_api("WhatsApp history", ERRORS, lambda exc: None, default if callable(default) else (lambda: default))


def _cfg(key: str, default: Any = None) -> Any:
    return CFG.get(f"whatsapp.{key}", default)


def _home() -> Path:
    return Path(CFG.config.path("paths.memory_dir")).parent


def _dir(key: str, default: str) -> Path:
    path = Path(str(_cfg(key) or default))
    path = path if path.is_absolute() else _home() / path
    path.mkdir(parents=True, exist_ok=True)
    return path


# ------------------------------------------------------------------ parsing
def chat_name(path: Path) -> str:
    """'WhatsApp Chat with Muneeb Qureshi.txt' -> 'Muneeb Qureshi'."""
    stem = path.stem
    match = _NAME_FROM_FILE.match(stem)
    return (match.group(1) if match else stem).strip()


def _read_text(path: Path) -> str:
    """The chat text of a .txt export, or the _chat.txt / *.txt inside a .zip export."""
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            names = [n for n in archive.namelist() if n.lower().endswith(".txt")]
            if not names:
                return ""
            inner = next((n for n in names if "chat" in n.lower()), names[0])
            return archive.read(inner).decode("utf-8", errors="replace")
    return path.read_text(encoding="utf-8", errors="replace")


def parse(text: str) -> list[dict[str, Any]]:
    """Messages [{at (datetime), sender, text}] from an export (multi-line messages joined)."""
    lines = text.splitlines()
    heads = [_LINE.match(l) for l in lines]
    firsts = [int(m.group(1)) for m in heads if m]
    seconds = [int(m.group(2)) for m in heads if m]
    day_first = not (any(s > 12 for s in seconds) and not any(f > 12 for f in firsts))  # default: 21/10 (PK)
    messages: list[dict[str, Any]] = []
    for line, m in zip(lines, heads):
        if not m:
            if messages and line.strip():
                messages[-1]["text"] += "\n" + line.strip()
            continue
        a, b, year, hour, minute, _sec, ampm, rest = m.groups()
        day, month = (int(a), int(b)) if day_first else (int(b), int(a))
        year_n = int(year) + (2000 if len(year) == 2 else 0)
        hour_n = int(hour)
        if ampm:
            pm = ampm.lower().startswith("p")
            hour_n = (hour_n % 12) + (12 if pm else 0)
        try:
            at = datetime(year_n, month, day, hour_n, int(minute))
        except ValueError:
            if messages:
                messages[-1]["text"] += "\n" + line.strip()
            continue
        sender, sep, body = rest.partition(": ")
        if not sep:  # "Muneeb added Ali", "Messages and calls are end-to-end encrypted"
            sender, body = "", rest
        messages.append({"at": at, "sender": sender.strip().lstrip("~ \xa0 "), "text": body.strip()})
    return [m for m in messages if m["text"] and not _SKIP.search(m["text"])]


def chunks(chat: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Consecutive messages in windows (whatsapp.chunk_messages / chunk_chars; a long pause starts a new one)."""
    size, max_chars = int(_cfg("chunk_messages", 12)), int(_cfg("chunk_chars", 1500))
    gap = float(_cfg("chunk_gap_hours", 6)) * 3600
    out: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []

    def flush() -> None:
        if current:
            body = "\n".join(f"[{m['at']:%Y-%m-%d %H:%M}] {m['sender'] or '(info)'}: {m['text']}" for m in current)
            out.append({"chat": chat, "start": current[0]["at"], "end": current[-1]["at"], "text": body,
                        "senders": sorted({m["sender"] for m in current if m["sender"]})})
            current.clear()

    for message in messages:
        too_long = sum(len(m["text"]) for m in current) + len(message["text"]) > max_chars
        paused = current and (message["at"] - current[-1]["at"]).total_seconds() > gap
        if current and (len(current) >= size or too_long or paused):
            flush()
        current.append(message)
    flush()
    return out


# ------------------------------------------------------------------ index
def _stores() -> tuple[Any, sqlite3.Connection]:
    """(ChromaDB collection, SQLite FTS5 connection), created on first use."""
    if _STATE["collection"] is None:
        import chromadb

        folder = _dir("index_dir", "memory/whatsapp_index")
        client = chromadb.PersistentClient(path=str(folder / "vectors"))
        _STATE["collection"] = client.get_or_create_collection("whatsapp_history", metadata={"hnsw:space": "cosine"})
        db = sqlite3.connect(str(folder / "keywords.sqlite3"), check_same_thread=False)
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(id UNINDEXED, chat, start UNINDEXED, "
                   "end_ UNINDEXED, file UNINDEXED, text)")
        db.commit()
        _STATE["db"] = db
    return _STATE["collection"], _STATE["db"]


def _state_path() -> Path:
    return _dir("index_dir", "memory/whatsapp_index") / "files.json"


def _import_downloads() -> int:
    """Copy new 'WhatsApp Chat with X' exports from the watched folders (Downloads) into exports_dir."""
    exports = _dir("exports_dir", "memory/whatsapp_exports")
    copied = 0
    for folder in _cfg("import_from") or ["~/Downloads"]:
        source = Path(str(folder)).expanduser()
        if not source.is_dir():
            continue
        for path in source.iterdir():
            if path.suffix.lower() not in (".txt", ".zip") or not path.stem.lower().startswith("whatsapp chat"):
                continue
            target = exports / f"WhatsApp Chat with {chat_name(path)}{path.suffix.lower()}"
            if not target.exists() or path.stat().st_mtime > target.stat().st_mtime:
                shutil.copy2(path, target)
                copied += 1
    return copied


def sync() -> dict[str, Any]:
    """Pick up new exports and (re)index new or changed files. Returns counts."""
    with _LOCK:
        copied = _import_downloads()
        collection, db = _stores()
        state_file = _state_path()
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            state = {}
        files = {str(p): p for p in _dir("exports_dir", "memory/whatsapp_exports").iterdir()
                 if p.suffix.lower() in (".txt", ".zip")}
        indexed = 0
        for key in [k for k in state if k not in files]:  # export deleted: forget it
            _drop(collection, db, state.pop(key))
        for key, path in files.items():
            stamp = [path.stat().st_mtime, path.stat().st_size]
            if state.get(key, {}).get("stamp") == stamp:
                continue
            if key in state:
                _drop(collection, db, state[key])
            name = chat_name(path)
            parts = chunks(name, parse(_read_text(path)))
            ids = [f"wa-{uuid.uuid4().hex}" for _ in parts]
            for start in range(0, len(parts), 200):
                batch = list(zip(ids[start:start + 200], parts[start:start + 200]))
                collection.add(ids=[i for i, _ in batch], documents=[c["text"] for _, c in batch],
                               metadatas=[{"chat": c["chat"], "start": c["start"].isoformat(), "end": c["end"].isoformat(),
                                           "senders": ", ".join(c["senders"])[:500], "file": path.name} for _, c in batch])
                db.executemany("INSERT INTO chunks (id, chat, start, end_, file, text) VALUES (?, ?, ?, ?, ?, ?)",
                               [(i, c["chat"], c["start"].isoformat(), c["end"].isoformat(), path.name, c["text"])
                                for i, c in batch])
            db.commit()
            state[key] = {"stamp": stamp, "ids": ids, "chat": name, "chunks": len(parts),
                          "from": parts[0]["start"].isoformat() if parts else "", "to": parts[-1]["end"].isoformat() if parts else ""}
            indexed += 1
            logger.info("WhatsApp history: indexed '{}' ({} pieces)", name, len(parts))
        state_file.write_text(json.dumps(state), encoding="utf-8")
        if copied or indexed:
            log_action("automation", "WhatsApp history synced", imported=copied, indexed=indexed)
        return {"imported": copied, "indexed": indexed, "chats": len(state)}


def _drop(collection: Any, db: sqlite3.Connection, entry: dict[str, Any]) -> None:
    ids = entry.get("ids") or []
    for start in range(0, len(ids), 500):
        collection.delete(ids=ids[start:start + 500])
    db.executemany("DELETE FROM chunks WHERE id = ?", [(i,) for i in ids])
    db.commit()


def start_background_sync() -> None:
    """Index new exports in the background once JARVIS has started (first search is then instant)."""
    def run() -> None:
        try:
            sync()
        except Exception as exc:
            logger.warning("WhatsApp history sync failed: {}", exc)

    threading.Thread(target=run, name="jarvis-wa-history", daemon=True).start()


# ------------------------------------------------------------------ tools
def _date(value: str) -> str:
    """'2026-10-01' / 'last month'-free ISO date text -> ISO prefix for comparing ('' if unusable)."""
    text = str(value or "").strip()
    return text if re.match(r"^\d{4}-\d{2}(-\d{2})?", text) else ""


@_api(default=None)
def search(query: str, chat: str = "", since: str = "", until: str = "", max_results: int = 6) -> dict[str, Any] | None:
    """
    Search exported WhatsApp chats by meaning AND exact words.

    Parameters:
        query:       what to look for ("assignment deadline", "22I2039").
        chat:        only this chat (name as exported, fuzzy), e.g. "Muneeb".
        since/until: ISO dates (YYYY-MM-DD) to limit the period.
        max_results: how many conversation snippets to return.

    Returns {"results": [{chat, from, to, messages}], "chats_indexed"} or None (reason recorded).
    """
    sync()
    collection, db = _stores()
    state = json.loads(_state_path().read_text(encoding="utf-8")) if _state_path().exists() else {}
    if not state:
        ERRORS.record(msg("wa_history_empty"))
        return None
    chats = sorted({v["chat"] for v in state.values()})
    wanted = ""
    if chat:
        import difflib

        words = re.findall(r"\w+", str(chat).lower())
        exact = [c for c in chats if re.findall(r"\w+", c.lower()) == words]
        # whole words in order ("Ali" -> "Ali Raza"), never inside another word ("Alina", "Khalid")
        by_words = [c for c in chats if words and " ".join(words) in " ".join(re.findall(r"\w+", c.lower()))
                    and re.search(rf"\b{re.escape(' '.join(words))}\b", " ".join(re.findall(r"\w+", c.lower())))]
        if exact:
            wanted = exact[0]
        elif len(by_words) == 1:
            wanted = by_words[0]
        elif len(by_words) > 1:
            ERRORS.record(msg("wa_history_ambiguous").format(chat=chat, chats=", ".join(by_words)[:300]))
            return None
        else:
            close = difflib.get_close_matches(str(chat), chats, n=1, cutoff=0.75)
            wanted = close[0] if close else ""
        if not wanted:
            ERRORS.record(msg("wa_history_no_chat").format(chat=chat, chats=", ".join(chats)[:300]))
            return None
    pool = int(_cfg("search_pool", 25))
    since_iso, until_iso = _date(since), _date(until)

    def keep(meta_chat: str, start: str, end: str) -> bool:
        return ((not wanted or meta_chat == wanted) and (not since_iso or end >= since_iso)
                and (not until_iso or start[:len(until_iso)] <= until_iso))

    ranks: dict[str, float] = {}
    docs: dict[str, dict[str, Any]] = {}
    where = {"chat": wanted} if wanted else None
    hits = collection.query(query_texts=[str(query)], n_results=min(pool, max(1, collection.count())), where=where,
                            include=["documents", "metadatas", "distances"])
    for rank, (i, d, m) in enumerate(zip(hits["ids"][0], hits["documents"][0], hits["metadatas"][0])):
        if keep(m["chat"], m["start"], m["end"]):
            ranks[i] = ranks.get(i, 0) + 1 / (60 + rank)
            docs[i] = {"chat": m["chat"], "from": m["start"], "to": m["end"], "messages": d}
    words = re.findall(r"\w+", str(query))
    if words:
        fts = " OR ".join(f'"{w}"' for w in words)
        sql = "SELECT id, chat, start, end_, text FROM chunks WHERE chunks MATCH ?" + (" AND chat = ?" if wanted else "") + \
              " ORDER BY rank LIMIT ?"
        params = [fts] + ([wanted] if wanted else []) + [pool]
        for rank, (i, c, s, e, t) in enumerate(db.execute(sql, params).fetchall()):
            if keep(c, s, e):
                ranks[i] = ranks.get(i, 0) + 1 / (60 + rank)
                docs[i] = {"chat": c, "from": s, "to": e, "messages": t}
    best = sorted(ranks, key=lambda i: -ranks[i])[: max(1, int(max_results))]
    results = sorted((docs[i] for i in best), key=lambda r: r["from"])  # in time order: easier to follow
    log_action("automation", "WhatsApp history search", chat=wanted or "all", results=len(results))
    return {"results": results, "searched": wanted or "all exported chats", "chats_indexed": chats}


@_api(default=None)
def list_chats() -> dict[str, Any] | None:
    """Which WhatsApp chats are exported and indexed, with their date ranges."""
    sync()
    state = json.loads(_state_path().read_text(encoding="utf-8")) if _state_path().exists() else {}
    return {"chats": [{"chat": v["chat"], "from": v["from"][:10], "to": v["to"][:10], "pieces": v["chunks"]}
                      for v in sorted(state.values(), key=lambda v: v["chat"].lower())],
            "how_to_add": msg("wa_history_how_to_add")}
