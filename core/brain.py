"""
core/brain.py — JARVIS's brain: the Groq LLM handler with memory.

Every interface (web UI, Discord, voice) sends user text here. For each
message the brain:

  1. Saves explicit facts ("remember that ...") to the knowledge collection
  2. Lets enabled skills answer directly if they claim the request (Phase 2+)
  3. Builds the prompt with ContextBuilder (persona + memories + history)
  4. Streams the reply from Groq (llama-3.3-70b-versatile) through the
     OpenAI-compatible API at https://api.groq.com/openai/v1
  5. Stores both the question and the answer in short- and long-term memory
  6. Broadcasts voice/Discord exchanges to the web UI so every conversation
     is visible in one place

`respond_stream()` yields events as they happen (ideal for WebSocket and
sentence-by-sentence TTS); `respond()` returns the final text (Discord).

Skill dispatch (Phase 2+)
-------------------------
Skills expose Tools (skills/base.py). When any are enabled, step 4 becomes a
function-calling loop:

  a. the model gets the conversation + every tool schema (tool_choice="auto")
  b. if it answers directly, the text streams straight to the user
  c. if it calls tools (e.g. gmail_read_inbox(account="work")), the brain runs
     them through SkillRegistry.call_tool(), appends the JSON results, and
     asks again — up to tools.max_rounds rounds; the last round forces a
     plain answer (tool_choice="none") so it can never loop forever
  d. if the user named an account ("my uni calendar") and the model forgot
     the `account` argument, the account detected by the skill is filled in;
     otherwise the skill's default (main) is used
  e. if Groq rejects a tool call, the brain retries once, then answers
     without tools rather than failing

This is provider-agnostic: Phase 3+ skills only need to return Tools.
Google (Phase 2), iCloud (Phase 3) and Spotify / GitHub / Slack / Outlook
(Phase 4: spotify_*, github_*, slack_*, outlook_*) tools all live side by
side in the same dispatch table (SkillRegistry), distinguished by their name
prefixes. A skill that isn't configured simply contributes no tools.
Phase 6 adds weather_* and laptop_* (automation) tools. Automation also has a
no-LLM fast path for its trigger phrases — "setup for work" -> run_routine("work"),
"open X" -> launch_app, "close X" -> close_app (asks first), "what apps are open",
"my battery", "volume to X" — via Skill.can_handle()/handle() in step 2 below.

Provider disambiguation (Phase 3)
---------------------------------
Several skills can cover the same kind of data (tools.domains in
config.yaml: Google and iCloud both do email/calendar/contacts). When the
user mentions such a domain ("check my email") but names no provider or
account, the brain adds a note telling the model to ASK which one —
unless context makes it obvious: if only one of those providers was used
in the last tools.provider_memory_minutes, the model is told to continue
with it ("reply to that email" after reading iCloud mail stays on iCloud).
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from typing import Any, AsyncIterator

from loguru import logger
from openai import AsyncOpenAI

from core.config import Config
from core.context import ContextBuilder
from core.events import EventBus
from core.logger import log_action
from core.memory import Memory
from skills import SkillRegistry


class Brain:
    """Turns user text into JARVIS replies, with memory, skills and streaming."""

    def __init__(
        self,
        config: Config,
        memory: Memory,
        context_builder: ContextBuilder,
        skills: SkillRegistry,
        events: EventBus,
    ) -> None:
        """Create the Groq client (if an API key is configured) and keep collaborators."""
        self.config = config
        self.memory = memory
        self.context_builder = context_builder
        self.skills = skills
        self.events = events
        self.model = str(config.get("groq.model"))
        self.max_tokens = int(config.get("groq.max_tokens", 1000))
        self.temperature = float(config.get("groq.temperature", 0.7))
        self.remember_triggers = [str(t).lower() for t in (config.get("memory.remember_triggers") or [])]
        # Provider (skill) used by tools in recent turns: {skill_name: monotonic time}.
        self._recent_providers: dict[str, float] = {}

        api_key = config.secret("groq.api_key_env")
        self.client: AsyncOpenAI | None = None
        # Model fallback chain (core/llm.py): the primary model first, then brain_fallback.chain.
        from core.llm import get_ladder

        self.ladder = get_ladder(config)
        self._recent_groups: dict[str, float] = {}  # tool groups used recently (follow-up questions)
        if api_key:
            self.client = AsyncOpenAI(
                api_key=api_key,
                base_url=str(config.get("groq.base_url")),
                timeout=float(config.get("groq.timeout_seconds", 60)),
                max_retries=int(config.get("groq.max_retries", 2)),
            )
            logger.info("Brain connected: model '{}' (+{} fallback model(s))", self.model, max(0, len(self.ladder.rungs) - 1))
        else:
            logger.error("No brain API key found in .env ({}) — JARVIS can't think until one is added", config.get("groq.api_key_env"))

    # --------------------------------------------------------------- facts
    def extract_fact(self, text: str) -> str | None:
        """Return the fact to remember if `text` starts with a remember trigger, else None."""
        lowered = text.strip().lower()
        for trigger in self.remember_triggers:
            if lowered.startswith(trigger):
                fact = text.strip()[len(trigger):].strip(" :,-")
                return fact or None
        return None

    # -------------------------------------------- provider disambiguation
    def _provider_notes(self, text: str, account_hints: dict[str, str]) -> list[str]:
        """
        Return system notes for domains the user mentioned that several providers cover.

        * a provider/account was named (hint)            -> no note (it's clear)
        * exactly one candidate provider used recently   -> "continue with it"
        * otherwise                                      -> "ask which one"
        """
        domains = self.config.get("tools.domains") or {}
        keywords = self.config.get("tools.domain_keywords") or {}
        labels = self.config.get("tools.provider_labels") or {}
        memory_seconds = float(self.config.get("tools.provider_memory_minutes", 10)) * 60
        template = str(self.config.get("persona.ambiguous_provider_note") or "")
        if not domains or not keywords or not template:
            return []
        active = self.skills.tool_skill_names()
        lowered = text.lower()
        now = time.monotonic()
        recent = {name for name, at in self._recent_providers.items() if now - at <= memory_seconds}

        notes: list[str] = []
        for domain, words in keywords.items():
            if not any(re.search(rf"\b{re.escape(str(w).lower())}\b", lowered) for w in words or []):
                continue
            providers = sorted(name for name, covered in domains.items()
                               if name in active and domain in (covered or []))
            if len(providers) < 2 or any(p in account_hints for p in providers):
                continue
            recent_match = [p for p in providers if p in recent]
            if len(recent_match) == 1:
                label = labels.get(recent_match[0], recent_match[0])
                notes.append(f"The user is probably still talking about {label} (used moments ago) "
                             f"for their {domain}; continue with it unless they say otherwise.")
                continue
            names = " or ".join(str(labels.get(p, p)) for p in providers)
            notes.append(template.format(domain=domain, providers=names))
        return notes

    def _remember_providers(self, debug: dict[str, Any]) -> None:
        """Record which skills' tools were used this turn (for follow-up disambiguation)."""
        now = time.monotonic()
        for call in debug.get("tools", []) or []:
            tool = self.skills.get_tool(call.get("name", ""))
            if tool is not None and call.get("ok"):
                self._recent_providers[tool.skill] = now
            if tool is not None:
                self._recent_groups[self.skills.tool_group(tool.name)] = now

    def _followup_groups(self) -> set[str]:
        """Tool groups used in the last tools.selection.recent_seconds (so "and the next one" still works)."""
        window = float((self.config.get("tools.selection") or {}).get("recent_seconds", 180))
        now = time.monotonic()
        return {g for g, at in self._recent_groups.items() if now - at <= window}

    # ----------------------------------------------------------- streaming
    async def _stream_llm(self, messages: list[dict[str, str]]) -> AsyncIterator[str]:
        """Yield text deltas from Groq for the given messages."""
        assert self.client is not None
        stream, rung = await self.ladder.acreate(
            messages=messages,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            stream=True,
        )
        self.active_model = rung.model
        async for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta.content
            if delta:
                yield delta

    # -------------------------------------------------------- tool calling
    async def _stream_round(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str,
        calls_out: dict[int, dict[str, str]],
    ) -> AsyncIterator[str]:
        """
        One streamed completion with tools available.

        Yields content deltas as they arrive and accumulates any tool calls
        (which stream in fragments) into `calls_out` as {index: {id, name, arguments}}.
        """
        assert self.client is not None
        stream, rung = await self.ladder.acreate(
            messages=messages,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            tools=tools,
            tool_choice=tool_choice,
            stream=True,
        )
        self.active_model = rung.model
        async for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta.content:
                yield delta.content
            for tc in delta.tool_calls or []:
                index = tc.index if tc.index is not None else len(calls_out)
                entry = calls_out.setdefault(index, {"id": "", "name": "", "arguments": ""})
                if tc.id:
                    entry["id"] = tc.id
                # Gemini 3 attaches a thought signature that MUST be sent back with the call
                # (extra_content.google.thought_signature); other providers send nothing here.
                extra = (getattr(tc, "model_extra", None) or {}).get("extra_content")
                if extra:
                    entry["extra_content"] = extra
                if tc.function is not None:
                    if tc.function.name and not entry["name"]:
                        entry["name"] = tc.function.name
                    if tc.function.arguments:
                        entry["arguments"] += tc.function.arguments

    def _rate_limit_wait(self, exc: Exception) -> float:
        """
        Seconds to wait if `exc` is a rate-limit (HTTP 429) error that says when to retry
        (Gemini: "Please retry in 10.1s" / retryDelay '10s'); 0 otherwise. Capped by
        groq.rate_limit_max_wait_seconds so a reply never stalls for long.
        """
        text = str(exc)
        if "429" not in text and "RESOURCE_EXHAUSTED" not in text and "rate limit" not in text.lower():
            return 0.0
        if "PerDay" in text:
            return 0.0  # daily quota: waiting won't help
        match = re.search(r"retry in ([\d.]+)\s*s", text, re.I) or re.search(r"retryDelay'?:\s*'?([\d.]+)s", text)
        delay = float(match.group(1)) + 0.5 if match else 5.0
        return min(delay, float(self.config.get("groq.rate_limit_max_wait_seconds", 20)))

    def _fallback_messages(self, base: list[dict[str, Any]], results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Plain (tool-free) message list that still carries any tool results gathered so far."""
        if not results:
            return list(base)
        summary = "\n".join(f"- {r['name']}({json.dumps(r['arguments'])}) -> {r['result']}" for r in results)
        note = {"role": "system", "content": f"Results of actions already taken this turn:\n{summary}"}
        return list(base[:-1]) + [note, base[-1]]

    async def _stream_with_tools(
        self,
        messages: list[dict[str, Any]],
        account_hints: dict[str, str],
        debug: dict[str, Any],
        text: str = "",
    ) -> AsyncIterator[dict[str, Any]]:
        """
        Run the function-calling loop and yield events:
          {"type": "token", "text"}                      streamed answer
          {"type": "tool_call", "name", "arguments"}     a skill function is being called
          {"type": "tool_result", "name", "ok", "preview"}

        Only the tools this message needs are sent (SkillRegistry.select_tools). When none
        match, the model answers without tools unless it replies with the escape token
        (tools.selection.escape_token), in which case the turn is retried with every tool.
        Records every call in debug["tools"]. Falls back to a plain streamed answer
        when no tools exist or the provider rejects tool use.
        """
        all_tools = self.skills.tool_schemas()
        tools = self.skills.select_tools(text, self._followup_groups()) if all_tools else []
        debug["tools_offered"] = len(tools)
        if all_tools and not tools:
            selection = self.config.get("tools.selection") or {}
            token = str(selection.get("escape_token", "NEED_TOOLS"))
            note = {"role": "system", "content": str(selection.get("escape_note", "")).format(token=token)}
            buffer, decided, need = "", False, False
            async for delta in self._stream_llm(list(messages[:-1]) + [note, messages[-1]]):
                if decided:
                    yield {"type": "token", "text": delta}
                    continue
                buffer += delta
                head = buffer.lstrip().upper()
                if len(head) >= len(token) or not token.startswith(head):
                    decided, need = True, head.startswith(token)
                    if need:
                        break
                    yield {"type": "token", "text": buffer}
            if not decided:  # a reply shorter than the token
                need = buffer.strip().upper().startswith(token)
                if not need and buffer:
                    yield {"type": "token", "text": buffer}
            if not need:
                return
            logger.info("No tools matched this message, but the model needs them; retrying with all tools")
            tools = all_tools
            debug["tools_offered"] = len(tools)
        if not tools:
            async for delta in self._stream_llm(messages):
                yield {"type": "token", "text": delta}
            return

        max_rounds = max(0, int(self.config.get("tools.max_rounds", 4)))
        conversation: list[dict[str, Any]] = list(messages)
        results: list[dict[str, Any]] = []
        debug["tools"] = []
        retried = False
        round_no = 0

        while round_no <= max_rounds:
            final_round = round_no == max_rounds
            calls: dict[int, dict[str, str]] = {}
            round_text: list[str] = []
            try:
                async for delta in self._stream_round(conversation, tools, "none" if final_round else "auto", calls):
                    round_text.append(delta)
                    yield {"type": "token", "text": delta}
            except Exception as exc:
                if round_text:
                    raise  # part of the answer is already out; let respond_stream handle it
                if not retried:
                    retried = True
                    wait = self._rate_limit_wait(exc)
                    if wait:
                        logger.info("Brain provider rate limit — waiting {:.0f}s before retrying", wait)
                        await asyncio.sleep(wait)
                    else:
                        logger.warning("Tool-calling request failed ({}); retrying once", str(exc)[:200])
                    continue
                logger.warning("Tool calling unavailable this turn ({}); answering without tools", exc)
                async for delta in self._stream_llm(self._fallback_messages(messages, results)):
                    yield {"type": "token", "text": delta}
                return

            if not calls:
                return  # the model answered in plain text

            tool_calls = []
            for i, (_, call) in enumerate(sorted(calls.items())):
                item = {
                    "id": call["id"] or f"call_{round_no}_{i}",
                    "type": "function",
                    "function": {"name": call["name"], "arguments": call["arguments"] or "{}"},
                }
                if call.get("extra_content"):
                    item["extra_content"] = call["extra_content"]  # echo provider data (Gemini thought signature)
                tool_calls.append(item)
            conversation.append({"role": "assistant", "content": "".join(round_text) or None, "tool_calls": tool_calls})

            for call in tool_calls:
                name = call["function"]["name"]
                try:
                    arguments = json.loads(call["function"]["arguments"] or "{}")
                    if not isinstance(arguments, dict):
                        arguments = {}
                    parse_error = None
                except json.JSONDecodeError as exc:
                    arguments, parse_error = {}, str(exc)

                tool = self.skills.get_tool(name)
                if tool and tool.account_param and not arguments.get(tool.account_param):
                    hinted = account_hints.get(tool.skill)
                    if hinted:
                        arguments[tool.account_param] = hinted

                yield {"type": "tool_call", "name": name, "arguments": arguments}
                if parse_error:
                    result = json.dumps({"ok": False, "error": f"Arguments were not valid JSON: {parse_error}"})
                else:
                    result = await self.skills.call_tool(name, arguments)
                ok = '"ok": false' not in result[:200]
                results.append({"name": name, "arguments": arguments, "result": result})
                debug["tools"].append({"name": name, "arguments": arguments, "ok": ok, "preview": result[:300]})
                yield {"type": "tool_result", "name": name, "ok": ok, "preview": result[:300]}
                conversation.append({"role": "tool", "tool_call_id": call["id"], "content": result})
            round_no += 1

    async def respond_stream(self, text: str, source: str = "web",
                             note: str | None = None) -> AsyncIterator[dict[str, Any]]:
        """
        Process one user message and yield events:

          {"type": "context", "context": {...}}   memory/debug info used
          {"type": "token",   "text": "..."}      streamed reply fragment
          {"type": "done",    "text": "...", "exchange_id": "...", "context": {...}}

        Never raises — failures become an apologetic reply and are logged.
        """
        text = (text or "").strip()
        if not text:
            yield {"type": "done", "text": self.config.message("empty_message"), "exchange_id": None, "context": {}}
            return

        exchange_id = f"{int(time.time())}-{uuid.uuid4().hex[:8]}"
        started = time.perf_counter()
        log_action("brain", "Received message", source=source, chars=len(text))
        notes: list[str] = [note] if note else []  # e.g. "the user spoke Urdu: answer in Urdu script"
        from core.guard import begin_turn

        begin_turn(text)  # tool calls in this request: confirmation gate + repeat guard (core/guard.py)
        from core.llm import STRONG

        # Heavy request / "think harder": the stronger model answers (same memory and context; only the model differs).
        strong = self.ladder.wants_strong(text)
        STRONG.set(strong)
        if strong:
            log_action("brain", "Stronger model", model=(self.config.get("brain_fallback.strong") or {}).get("model"))
        gate = getattr(self.skills, "gate", None)
        if gate is not None:
            gate.new_message(text)  # moved on (not a yes): drop anything still waiting for confirmation
        confirmed = gate.pending_note(text) if gate is not None else None
        if confirmed:
            notes.append(confirmed)
        debug: dict[str, Any] = {}
        reply = ""

        try:
            # 1. Explicit facts -> knowledge collection
            fact = self.extract_fact(text)
            if fact and await self.memory.aadd_knowledge(fact, source=source):
                notes.append(f"{self.config.get('persona.knowledge_saved_note')} {fact}")

            # 2. Skills that answer directly (Phase 2+)
            handled = await self.skills.try_handle(text, {"source": source})
            if handled:
                skill_name, reply = handled
                debug = {"handled_by_skill": skill_name, "notes": notes}
                yield {"type": "context", "context": debug}
                await self.memory.aadd_message("user", text, source, exchange_id)
                yield {"type": "token", "text": reply}
            else:
                # 3a. Which account did the user mean? ("my work email" -> work)
                account_hints = self.skills.account_hints(text)
                for skill_name, label in account_hints.items():
                    has_accounts = any(
                        (tool := self.skills.get_tool(schema["function"]["name"])) is not None
                        and tool.skill == skill_name and tool.account_param
                        for schema in self.skills.tool_schemas()
                    )
                    key = "persona.account_hint_note" if has_accounts else "persona.provider_hint_note"
                    template = str(self.config.get(key) or "")
                    provider = str((self.config.get("tools.provider_labels") or {}).get(skill_name, skill_name))
                    if template:
                        notes.append(template.format(account=label, skill=skill_name, label=provider))
                # 3a'. Google vs iCloud (or any overlapping providers): ask unless obvious.
                notes.extend(self._provider_notes(text, account_hints))

                # 3b. Build prompt from memory + context
                built = await self.context_builder.build(text, notes)
                debug = built.debug
                yield {"type": "context", "context": debug}
                await self.memory.aadd_message("user", text, source, exchange_id)

                # 4. Stream from Groq
                if self.client is None:
                    reply = self.config.message("missing_api_key")
                    yield {"type": "token", "text": reply}
                else:
                    parts: list[str] = []
                    try:
                        async for event in self._stream_with_tools(built.messages, account_hints, debug, text):
                            if event["type"] == "token":
                                parts.append(event["text"])
                            yield event
                    except Exception as exc:
                        logger.exception("Groq request failed: {}", exc)
                        if not parts:
                            fallback = self.config.message("error_reply")
                            parts.append(fallback)
                            yield {"type": "token", "text": fallback}
                    reply = "".join(parts).strip()
                    self._remember_providers(debug)
        except Exception as exc:
            logger.exception("Brain failed while processing message: {}", exc)
            reply = reply or self.config.message("error_reply")
            yield {"type": "token", "text": reply}

        reply = reply or self.config.message("error_reply")

        # 5. Store the answer
        try:
            await self.memory.aadd_message("assistant", reply, source, exchange_id)
        except Exception as exc:
            logger.error("Failed to store reply: {}", exc)

        elapsed = round(time.perf_counter() - started, 2)
        log_action("brain", "Replied", source=source, chars=len(reply), seconds=elapsed)

        # 6. Mirror non-web conversations into the web UI
        if source != "web":
            self.events.publish({
                "type": "external_exchange",
                "source": source,
                "user": text,
                "assistant": reply,
                "context": debug,
            })

        yield {"type": "done", "text": reply, "exchange_id": exchange_id, "context": debug}

    async def respond(self, text: str, source: str = "web") -> str:
        """Process a message and return only the final reply text (non-streaming callers)."""
        final = self.config.message("error_reply")
        async for event in self.respond_stream(text, source=source):
            if event["type"] == "done":
                final = event["text"]
        return final

    def status(self) -> dict[str, Any]:
        """Return brain status for /api/status."""
        return {"model": self.model, "active_model": getattr(self, "active_model", self.model),
                "connected": self.client is not None, "fallback": self.ladder.status()}
