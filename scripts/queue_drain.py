"""
scripts/queue_drain.py — run tasks that were queued for the laptop (Phase 6A).

Two ways it is used:
  * by main.py on startup (cloud.drain_on_startup): every task queued while the laptop
    was off is executed, then ONE Discord summary is sent:
      "Good morning, sir. You had 3 tasks queued while I was offline: ..."
  * by the heartbeat thread for LIVE tasks (laptop online): TaskExecutor.execute(task)
    runs one task and its result is posted back to the Discord channel it came from.

Execution per task type:
  open_app    automation.apps.launch_app(payload.app)                  (direct, no LLM)
  speak       voice pipeline say(payload.text)                         (direct)
  everything else (close_app, routine, vision, file_task, system, play_music, custom)
              -> the full laptop brain, so confirmations still apply: e.g. a queued
                 "close chrome" makes JARVIS ask "Shall I close chrome?" on Discord,
                 and the "yes" reply is routed back to the laptop by the cloud router.

Standalone:
  python main.py queue peek    list pending tasks (nothing removed)
  python main.py queue run     execute them with a full JARVIS brain (no server)
  python main.py queue clear   delete all pending tasks
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

from loguru import logger  # noqa: E402

from core.config import Config  # noqa: E402
from core.logger import log_action  # noqa: E402

_DIRECT_TYPES = ("open_app", "speak")


class TaskExecutor:
    """Runs one queued task on the laptop and returns a reply text. Never raises."""

    def __init__(self, config: Config, brain: Any = None, loop: asyncio.AbstractEventLoop | None = None,
                 voice: Any = None) -> None:
        """
        Parameters:
            brain: core.brain.Brain (runs on `loop`); None = only direct task types can run.
            loop:  the asyncio loop the brain lives on (main.py's loop).
            voice: voice pipeline for "speak" tasks (optional).
        """
        self.config = config
        self.brain = brain
        self.loop = loop
        self.voice = voice

    def _ask_brain(self, text: str) -> str:
        """Run the laptop brain on `text` from a worker thread and wait for the reply."""
        if self.brain is None or self.loop is None:
            return f"Skipped (needs the full JARVIS brain): {text}"
        future = asyncio.run_coroutine_threadsafe(self.brain.respond(text, source="cloud"), self.loop)
        timeout = float(self.config.get("tools.timeout_seconds", 120)) * 2
        return future.result(timeout=timeout)

    def execute(self, task: dict[str, Any]) -> str:
        """Execute one task; return what JARVIS would say about it."""
        kind = str(task.get("type", "custom"))
        payload = task.get("payload") or {}
        text = str(payload.get("text") or "").strip()
        try:
            if kind == "open_app" and payload.get("app") and self.config.get("automation.enabled", False):
                from automation import CFG, apps

                CFG.configure(self.config)
                result = apps.launch_app(str(payload["app"]))
                reply = (self.config.message("auto_opened").format(app=payload["app"]) if result
                         else self.config.message("auto_failed").format(reason=apps.ERRORS.last()))
            elif kind == "speak" and self.voice is not None and getattr(self.voice, "ready", False):
                spoken = text.split(":", 1)[-1].strip() if ":" in text else text
                self.voice.say(spoken)
                reply = f"Said aloud: {spoken}"
            else:
                reply = self._ask_brain(text) if text else "Empty task — nothing to do."
        except Exception as exc:
            logger.exception("Queued task {} failed: {}", task.get("id"), exc)
            reply = self.config.message("auto_failed").format(reason=exc)
        log_action("cloud", "Executed queued task", type=kind, id=str(task.get("id", ""))[:8])
        return reply


def fetch_pending(config: Config, link: Any = None) -> list[dict[str, Any]]:
    """Take every pending task: straight from Upstash Redis, or via the cloud if Redis isn't configured here."""
    from cloud import queue

    queue.CFG.configure(config)
    if queue.is_configured():
        return queue.dequeue_all_tasks()
    if link is not None and link.configured():
        return link.pull_tasks(check=True)
    return []


def drain_queue(config: Config, executor: TaskExecutor, link: Any = None, notify: bool = True) -> list[dict[str, Any]]:
    """
    Execute all queued tasks and (optionally) send one Discord summary.

    Returns: [{"task": task, "reply": text}] for each executed task.
    """
    tasks = fetch_pending(config, link)
    if not tasks:
        logger.info("Task queue empty — nothing to drain")
        return []
    from core.guard import is_affirmative

    results = []
    no_words = {str(w).lower() for w in (config.get("tools.confirm_no_words") or [])}
    for task in tasks:
        text = str((task.get("payload") or {}).get("text") or "").strip()
        low = text.lower().strip(" .!?")
        if text and (is_affirmative(config, text) or low in no_words) and len(low.split()) <= 4:
            # A queued "yes"/"no" answered a read-back that never happened (the laptop was off). Running it
            # would approve the action queued just before it, unseen. Skipped; the action asks again live.
            reply = config.message("drain_skipped_answer").format(text=text[:40])
            results.append({"task": task, "reply": reply})
            logger.info("Drained task {}: skipped a queued answer {!r}", str(task.get("id", ""))[:8], text[:40])
            continue
        reply = executor.execute(task)
        results.append({"task": task, "reply": reply})
        logger.info("Drained task {} ({}): {}", str(task.get("id", ""))[:8], task.get("type"), reply[:120])
    if notify:
        lines = []
        for item in results:
            asked = (item["task"].get("payload") or {}).get("text") or item["task"].get("type")
            lines.append(f"• {asked} — {item['reply'][:200]}")
        summary = config.message("drain_summary").format(count=len(results), plural="s" if len(results) != 1 else "",
                                                         summary="\n".join(lines))
        if link is not None and link.configured():
            link.notify(summary, announce=True)
        else:
            logger.info("Drain summary (no cloud link to send it): {}", summary)
    log_action("cloud", "Drained task queue", count=len(results))
    return results


async def _run_standalone(config: Config) -> None:
    """Build a full brain (like main.py, without the server) and drain the queue."""
    from core.brain import Brain
    from core.context import ContextBuilder
    from core.events import EventBus
    from core.memory import Memory
    from scripts.heartbeat_sender import CloudLink
    from skills import SkillRegistry

    events = EventBus()
    events.bind_loop(asyncio.get_running_loop())
    memory = Memory(config)
    skills = SkillRegistry(config)
    skills.load()
    await skills.setup_all()
    brain = Brain(config, memory, ContextBuilder(config, memory, skills), skills, events)
    executor = TaskExecutor(config, brain, asyncio.get_running_loop())
    results = await asyncio.to_thread(drain_queue, config, executor, CloudLink(config), True)
    for item in results:
        print(f"- [{item['task'].get('type')}] {(item['task'].get('payload') or {}).get('text', '')}\n    -> {item['reply']}")
    print(f"Executed {len(results)} task(s).")


def main() -> int:
    """CLI: --peek / --run / --clear."""
    from cloud import queue
    from core.config import load_config
    from core.logger import setup_logging

    config = load_config()
    setup_logging(config)
    queue.CFG.configure(config)
    parser = argparse.ArgumentParser(description="Inspect or run the JARVIS laptop task queue")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--peek", action="store_true", help="list pending tasks")
    group.add_argument("--run", action="store_true", help="execute pending tasks now")
    group.add_argument("--clear", action="store_true", help="delete all pending tasks")
    args = parser.parse_args()
    if not queue.is_configured():
        print("Upstash Redis is not configured (UPSTASH_REDIS_URL / UPSTASH_REDIS_TOKEN in .env).")
        return 1
    if args.peek:
        tasks = queue.peek_tasks()
        print(f"{len(tasks)} pending task(s)")
        for t in tasks:
            print(f"- {t.get('priority'):<6} {t.get('type'):<10} {t.get('queued_at')}  "
                  f"{json.dumps((t.get('payload') or {}).get('text', ''), ensure_ascii=False)}")
    elif args.clear:
        print(f"Removed {queue.clear_queue()} task(s).")
    else:
        asyncio.run(_run_standalone(config))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
