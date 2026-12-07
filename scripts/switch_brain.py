"""
scripts/switch_brain.py — choose which AI provider is JARVIS's brain, and test the key.

    python main.py brain               # show the current brain and the presets
    python main.py brain gemini        # switch to Google Gemini (free) and test the key
    python main.py brain groq          # back to Groq
    python main.py brain test        # only test the current brain

Presets live in config.yaml under llm_presets (groq, gemini, openrouter). Switching
rewrites base_url / model / api_key_env in the `groq:` section of config.yaml (comments
are kept) and adds an empty KEY= line to .env if it's missing. The cloud layer reads
the same settings — set the same variable on Railway too.

The test makes two real requests with your key:
  1. a short chat reply
  2. a tool-call round trip (model calls a tool -> gets the result -> answers),
     which is what JARVIS needs for Gmail, Spotify, GitHub etc.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

from core.config import Config, load_config  # noqa: E402
from skills._common import _safe_print  # noqa: E402


def set_brain(config: Config, preset: dict) -> None:
    """Rewrite base_url / model / api_key_env inside the `groq:` block of config.yaml."""
    from core.config import config_file_path

    path = config_file_path(config.root)
    text = path.read_text(encoding="utf-8")
    start = re.search(r"(?m)^groq:\s*$", text)
    if not start:
        raise RuntimeError("No 'groq:' section in config.yaml")
    end = re.search(r"(?m)^\S", text[start.end():])
    block_end = start.end() + (end.start() if end else len(text) - start.end())
    block = text[start.end():block_end]
    for key in ("base_url", "model", "api_key_env"):
        block, n = re.subn(rf"(?m)^(\s+{key}:\s*)[^#\n]*?(\s*(#.*)?)$", rf"\g<1>{preset[key]}\g<2>", block, count=1)
        if not n:
            raise RuntimeError(f"groq.{key} not found in config.yaml")
    path.write_text(text[:start.end()] + block + text[block_end:], encoding="utf-8")


def ensure_env_line(config: Config, name: str) -> bool:
    """Add `NAME=` to .env if no line for it exists. Returns True if added."""
    env = config.root / ".env"
    text = env.read_text(encoding="utf-8") if env.exists() else ""
    if re.search(rf"(?m)^{re.escape(name)}=", text):
        return False
    env.write_text(text.rstrip("\n") + f"\n\n# Brain API key (scripts/switch_brain.py)\n{name}=\n", encoding="utf-8")
    return True


def test_brain(config: Config) -> bool:
    """Chat + tool-call round trip against the configured provider. Prints results."""
    from openai import OpenAI

    key = config.secret("groq.api_key_env")
    name = config.get("groq.api_key_env")
    if not key:
        _safe_print(f"  ✗ {name} is empty in .env — paste your key after {name}= and save")
        return False
    client = OpenAI(api_key=key, base_url=str(config.get("groq.base_url")), timeout=30, max_retries=1)
    model = str(config.get("groq.model"))
    try:
        # Generous limits: "thinking" models (Gemini 3.x) spend tokens reasoning before the answer.
        reply = client.chat.completions.create(model=model, max_tokens=400, messages=[
            {"role": "user", "content": "Reply with exactly: JARVIS online"}])
        _safe_print(f"  ✓ Chat works ({model}): {(reply.choices[0].message.content or '(empty)').strip()[:60]}")
    except Exception as exc:
        _safe_print(f"  ✗ Chat failed: {str(exc)[:300]}")
        return False

    tools = [{"type": "function", "function": {
        "name": "get_battery", "description": "Get the laptop battery percentage.",
        "parameters": {"type": "object", "properties": {}, "required": []}}}]
    messages = [{"role": "user", "content": "What is my laptop battery level? Use the tool."}]
    try:
        first = client.chat.completions.create(model=model, max_tokens=600, messages=messages, tools=tools,
                                               tool_choice="auto")
        calls = first.choices[0].message.tool_calls or []
        if not calls:
            _safe_print("  ✗ The model answered without calling the tool — JARVIS's skills may not work well")
            return False
        call = calls[0]
        item = {"id": call.id, "type": "function",
                "function": {"name": call.function.name, "arguments": call.function.arguments or "{}"}}
        extra = (call.model_extra or {}).get("extra_content")
        if extra:  # Gemini 3 thought signature must be echoed back
            item["extra_content"] = extra
        messages.append({"role": "assistant", "content": first.choices[0].message.content, "tool_calls": [item]})
        messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps({"percent": 87})})
        final = client.chat.completions.create(model=model, max_tokens=600, messages=messages, tools=tools)
        answer = (final.choices[0].message.content or "").strip()
        ok = "87" in answer
        _safe_print(f"  {'✓' if ok else '✗'} Tool calling works: {answer[:80]}")
        return ok
    except Exception as exc:
        _safe_print(f"  ✗ Tool calling failed: {str(exc)[:300]}")
        return False


def main() -> int:
    """Show, switch or test the brain provider."""
    config = load_config()
    presets = config.get("llm_presets") or {}
    parser = argparse.ArgumentParser(description="Choose and test JARVIS's AI brain")
    parser.add_argument("provider", nargs="?", choices=sorted(presets), help="preset to switch to")
    parser.add_argument("--test", action="store_true", help="only test the current brain")
    args = parser.parse_args()
    name = config.get("jarvis.name")

    if args.provider:
        preset = presets[args.provider]
        set_brain(config, preset)
        added = ensure_env_line(config, preset["api_key_env"])
        config = load_config()
        _safe_print(f"[{name}] Brain switched to {args.provider}: {preset['model']}")
        _safe_print(f"  Get a key: {preset['signup']}  ({preset.get('note', '')})")
        if added:
            _safe_print(f"  Added '{preset['api_key_env']}=' to .env — close .env in your editor, reopen it, paste the key.")
    elif not args.test:
        _safe_print(f"[{name}] Current brain: {config.get('groq.model')} via {config.get('groq.base_url')} "
                    f"(key: {config.get('groq.api_key_env')})")
        for key, p in presets.items():
            _safe_print(f"  {key:<11} {p['model']:<42} {p['signup']}")
        print("\nSwitch with: python main.py brain <name>")
        return 0
    _safe_print(f"[{name}] Testing the brain...")
    return 0 if test_brain(config) else 1


if __name__ == "__main__":
    raise SystemExit(main())
