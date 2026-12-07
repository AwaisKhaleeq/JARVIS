"""
core/memory.py — JARVIS short-term and long-term memory.

Long-term memory (ChromaDB, persisted in paths.memory_dir):
  * "conversations" collection — every message ever exchanged, with
    timestamp, speaker (user / assistant), source (web / voice / discord)
    and an exchange id linking a question to its answer.
  * "knowledge" collection — explicit facts about the user ("remember that
    my sister's name is Aisha"). These are always searched alongside
    conversations.

Short-term memory:
  * a sliding window of the last N messages (jarvis.max_short_term_memory),
    included verbatim in every prompt. It is also saved to a small JSON file
    so JARVIS keeps the thread of conversation across restarts.

ChromaDB is synchronous, so the async helpers run it in a worker thread to
keep the event loop (web UI, Discord) responsive.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from loguru import logger

from core.config import Config
from core.logger import log_action


@dataclass
class MemoryItem:
    """One retrieved memory: the text plus where/when it came from."""

    id: str
    content: str
    collection: str
    distance: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable dict (used by the web UI debug panel)."""
        return asdict(self)


@dataclass
class ChatMessage:
    """One message in the short-term window."""

    id: str
    role: str  # "user" | "assistant"
    content: str
    timestamp: str
    source: str

    def to_openai(self) -> dict[str, str]:
        """Convert to the {"role", "content"} format the chat API expects."""
        return {"role": self.role, "content": self.content}


class Memory:
    """Owns the ChromaDB client, both collections, and the short-term window."""

    def __init__(self, config: Config) -> None:
        """Open (or create) the persistent ChromaDB store and load short-term memory."""
        self.config = config
        self.memory_dir = config.path("paths.memory_dir")
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        self.top_k = int(config.get("memory.top_k", 5))
        self.knowledge_top_k = int(config.get("memory.knowledge_top_k", 5))
        self.max_distance = float(config.get("memory.max_distance", 1.0))
        # Time decay (conversations only; facts never fade): an older match needs to be more
        # relevant to beat a recent one. Penalty = weight * (1 - 0.5 ** (age_days / half_life_days)).
        self.decay_weight = float(config.get("memory.decay_weight", 0.25))
        self.decay_half_life = max(0.1, float(config.get("memory.decay_half_life_days", 14)))
        self.pin_facts_upto = int(config.get("memory.pin_all_facts_upto", 60))
        self.duplicate_distance = float(config.get("memory.fact_duplicate_distance", 0.12))
        self.max_short_term = int(config.get("jarvis.max_short_term_memory", 20))
        self._short_term_file = self.memory_dir / str(config.get("memory.short_term_file"))
        self._short_term: deque[ChatMessage] = deque(maxlen=self.max_short_term)
        self._lock = threading.Lock()

        self._client = None
        self._conversations = None
        self._knowledge = None
        self._init_chroma()
        self._load_short_term()

    # ------------------------------------------------------------------ setup
    def _init_chroma(self) -> None:
        """Create the ChromaDB persistent client and the two collections."""
        try:
            import chromadb

            self._client = chromadb.PersistentClient(path=str(self.memory_dir))
            space = {"hnsw:space": "cosine"}
            self._conversations = self._client.get_or_create_collection(
                name=str(self.config.get("memory.conversations_collection")), metadata=space
            )
            self._knowledge = self._client.get_or_create_collection(
                name=str(self.config.get("memory.knowledge_collection")), metadata=space
            )
            logger.info(
                "ChromaDB ready ({} conversation messages, {} facts)",
                self._conversations.count(),
                self._knowledge.count(),
            )
        except Exception as exc:
            logger.exception("ChromaDB failed to initialise; long-term memory disabled: {}", exc)
            self._client = self._conversations = self._knowledge = None

    @property
    def long_term_available(self) -> bool:
        """True if ChromaDB loaded successfully."""
        return self._conversations is not None and self._knowledge is not None

    def _load_short_term(self) -> None:
        """Restore the short-term window from disk (ignored if missing/corrupt)."""
        try:
            if self._short_term_file.exists():
                raw = json.loads(self._short_term_file.read_text(encoding="utf-8"))
                for item in raw[-self.max_short_term:]:
                    self._short_term.append(ChatMessage(**item))
                logger.info("Restored {} short-term messages", len(self._short_term))
        except Exception as exc:
            logger.warning("Could not restore short-term memory: {}", exc)

    def _save_short_term(self) -> None:
        """Persist the short-term window to disk."""
        try:
            data = [asdict(m) for m in self._short_term]
            self._short_term_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.warning("Could not save short-term memory: {}", exc)

    # ------------------------------------------------------------- short-term
    def short_term(self) -> list[ChatMessage]:
        """Return a copy of the current short-term window, oldest first."""
        with self._lock:
            return list(self._short_term)

    def clear_short_term(self) -> None:
        """Forget the current conversation thread (long-term memory is kept)."""
        with self._lock:
            self._short_term.clear()
            self._save_short_term()
        log_action("memory", "Cleared short-term memory")

    # ------------------------------------------------------------------ write
    def add_message(self, role: str, content: str, source: str, exchange_id: str) -> ChatMessage:
        """
        Store one message in both short-term and long-term memory.

        Returns the stored ChatMessage. Long-term failures are logged, never raised.
        """
        msg = ChatMessage(
            id=f"{exchange_id}-{role}",
            role=role,
            content=content,
            timestamp=datetime.now().isoformat(timespec="seconds"),
            source=source,
        )
        with self._lock:
            self._short_term.append(msg)
            self._save_short_term()

        if self._conversations is not None and content.strip():
            try:
                self._conversations.add(
                    ids=[msg.id],
                    documents=[content],
                    metadatas=[{
                        "speaker": role,
                        "timestamp": msg.timestamp,
                        "source": source,
                        "exchange_id": exchange_id,
                    }],
                )
            except Exception as exc:
                logger.error("Failed to store message in ChromaDB: {}", exc)
        return msg

    def closest_fact(self, text: str) -> MemoryItem | None:
        """The stored fact nearest to `text` (with its distance), or None."""
        found = self._query(self._knowledge, "knowledge", text, 1, set(), max_distance=2.0)
        return found[0] if found else None

    def add_knowledge(self, fact: str, source: str = "user") -> str | None:
        """
        Store an explicit fact about the user. Returns the fact id, or None on failure.
        A near-identical fact already stored is replaced (updated), not duplicated.
        """
        fact = fact.strip()
        if not fact or self._knowledge is None:
            return None
        same = self.closest_fact(fact)
        replacing = same is not None and same.distance is not None and same.distance <= self.duplicate_distance
        fact_id = same.id if replacing else f"fact-{uuid.uuid4().hex[:12]}"
        try:
            self._knowledge.upsert(
                ids=[fact_id],
                documents=[fact],
                metadatas=[{"timestamp": datetime.now().isoformat(timespec="seconds"), "source": source}],
            )
            log_action("memory", "Updated fact" if replacing else "Learned new fact", fact=fact, source=source)
            return fact_id
        except Exception as exc:
            logger.error("Failed to store knowledge: {}", exc)
            return None

    def delete_knowledge(self, fact_id: str) -> bool:
        """Remove a fact by id. Returns True on success."""
        if self._knowledge is None:
            return False
        try:
            self._knowledge.delete(ids=[fact_id])
            log_action("memory", "Deleted fact", fact_id=fact_id)
            return True
        except Exception as exc:
            logger.error("Failed to delete knowledge {}: {}", fact_id, exc)
            return False

    def list_knowledge(self, limit: int = 200) -> list[MemoryItem]:
        """Return stored facts (unordered, up to `limit`)."""
        if self._knowledge is None:
            return []
        try:
            res = self._knowledge.get(limit=limit, include=["documents", "metadatas"])
            return [
                MemoryItem(id=i, content=d, collection="knowledge", metadata=m or {})
                for i, d, m in zip(res.get("ids", []), res.get("documents", []), res.get("metadatas", []))
            ]
        except Exception as exc:
            logger.error("Failed to list knowledge: {}", exc)
            return []

    def forget_knowledge(self, text: str) -> MemoryItem | None:
        """Delete the stored fact that best matches `text` (if it's a close enough match). Returns it."""
        item = self.closest_fact(text)
        if item is None or (item.distance or 0) > float(self.config.get("memory.forget_max_distance", 0.5)):
            return None
        # Close in meaning is not enough ("forget my bank PIN" when none is saved deleted the nearest fact):
        # the fact must also share a real word with what you asked to forget.
        stop = {"the", "and", "for", "that", "this", "with", "about", "my", "me", "you", "your", "what", "forget",
                "remember", "fact", "thing", "please", "jarvis"}
        asked = {w for w in re.findall(r"\w+", text.lower()) if len(w) >= 3 and w not in stop}
        if asked and not asked & set(re.findall(r"\w+", item.content.lower())):
            return None
        return item if self.delete_knowledge(item.id) else None

    # ------------------------------------------------------------------- read
    def _age_penalty(self, metadata: dict[str, Any]) -> float:
        """Recency penalty added to a conversation memory's distance (0 = just now, -> decay_weight when old)."""
        try:
            age_days = max(0.0, (datetime.now() - datetime.fromisoformat(str(metadata.get("timestamp")))).total_seconds() / 86400)
        except Exception:
            return self.decay_weight / 2  # unknown age: treat as middle-aged
        return self.decay_weight * (1 - 0.5 ** (age_days / self.decay_half_life))

    def _query(self, collection, name: str, text: str, n: int, exclude_ids: set[str],
               decay: bool = False, max_distance: float | None = None) -> list[MemoryItem]:
        """
        Run a similarity search on one collection, filtering by distance and excluded ids.
        `decay`: rank by distance + age penalty (more candidates are fetched so a recent
        memory can outrank an older, slightly closer one).
        """
        if collection is None or n <= 0 or not text.strip():
            return []
        limit = self.max_distance if max_distance is None else max_distance
        try:
            total = collection.count()
            if total == 0:
                return []
            pool = n * int(self.config.get("memory.decay_candidates_factor", 4)) if decay and self.decay_weight > 0 else n
            res = collection.query(
                query_texts=[text],
                n_results=min(total, pool + len(exclude_ids)),
                include=["documents", "metadatas", "distances"],
            )
            items: list[tuple[float, MemoryItem]] = []
            ids = res.get("ids", [[]])[0]
            docs = res.get("documents", [[]])[0]
            metas = res.get("metadatas", [[]])[0]
            dists = res.get("distances", [[]])[0]
            for i, d, m, dist in zip(ids, docs, metas, dists):
                if i in exclude_ids:
                    continue
                if dist is not None and dist > limit:
                    continue
                item = MemoryItem(id=i, content=d, collection=name, distance=round(float(dist), 4), metadata=m or {})
                score = float(dist or 0) + (self._age_penalty(m or {}) if decay else 0.0)
                items.append((score, item))
            items.sort(key=lambda pair: pair[0])
            return [item for _, item in items[:n]]
        except Exception as exc:
            logger.error("Memory query on '{}' failed: {}", name, exc)
            return []

    def facts_for(self, text: str) -> list[MemoryItem]:
        """
        Facts for a prompt. While there are few (memory.pin_all_facts_upto), ALL of them, oldest
        first: voice sessions start with a generic query, so similarity alone missed things like
        "Muneeb is spelled M-U-N-E-E-B". Beyond that, the knowledge_top_k most relevant.
        """
        if self._knowledge is None:
            return []
        try:
            if self._knowledge.count() <= self.pin_facts_upto:
                facts = self.list_knowledge(self.pin_facts_upto)
                return sorted(facts, key=lambda f: str((f.metadata or {}).get("timestamp", "")))
        except Exception as exc:
            logger.debug("Listing facts failed: {}", exc)
        return self._query(self._knowledge, "knowledge", text, self.knowledge_top_k, set())

    def recall(self, text: str) -> dict[str, list[MemoryItem]]:
        """
        Retrieve memories relevant to `text`.

        Returns {"conversations": [...top_k, recent first on ties...], "knowledge": [...facts...]}.
        Messages already in the short-term window are excluded to avoid
        repeating them twice in the prompt.
        """
        recent_ids = {m.id for m in self.short_term()}
        return {
            "conversations": self._query(self._conversations, "conversations", text, self.top_k, recent_ids, decay=True),
            "knowledge": self.facts_for(text),
        }

    # ------------------------------------------------------------ async API
    async def arecall(self, text: str) -> dict[str, list[MemoryItem]]:
        """Async wrapper for `recall` (runs in a worker thread)."""
        return await asyncio.to_thread(self.recall, text)

    async def aadd_message(self, role: str, content: str, source: str, exchange_id: str) -> ChatMessage:
        """Async wrapper for `add_message`."""
        return await asyncio.to_thread(self.add_message, role, content, source, exchange_id)

    async def aadd_knowledge(self, fact: str, source: str = "user") -> str | None:
        """Async wrapper for `add_knowledge`."""
        return await asyncio.to_thread(self.add_knowledge, fact, source)

    def stats(self) -> dict[str, Any]:
        """Return counts for the status endpoint."""
        try:
            return {
                "long_term_available": self.long_term_available,
                "conversations": self._conversations.count() if self._conversations else 0,
                "knowledge": self._knowledge.count() if self._knowledge else 0,
                "short_term": len(self._short_term),
                "short_term_max": self.max_short_term,
            }
        except Exception as exc:
            logger.warning("Memory stats failed: {}", exc)
            return {"long_term_available": False}
