"""
core/config.py — configuration loader.

Loads config.yaml (all settings and user-facing strings) and .env (API keys)
once at startup. Every other module receives the resulting `Config` object and
reads values with dotted paths, e.g. `config.get("groq.model")`, so there are
no hardcoded settings anywhere else in the codebase.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

# Project root = the folder containing main.py and config.yaml.
PROJECT_ROOT = Path(__file__).resolve().parent.parent

_MISSING = object()

#: Environment variables that override settings, so real ids never need to be committed.
_ENV_OVERRIDES = {
    "JARVIS_DISCORD_CHANNEL_ID": "jarvis.discord_channel_id",
    "JARVIS_DISCORD_OWNER_USER_ID": "jarvis.discord_owner_user_id",
    "JARVIS_WEATHER_CITY": "weather.city",
}


def config_file_path(root: Path | None = None) -> Path:
    """
    The settings file in use: config.local.yaml (your real values, gitignored) if it
    exists, else config.yaml (the public template with placeholder values).
    """
    root = Path(root) if root else PROJECT_ROOT
    local = root / "config.local.yaml"
    return local if local.exists() else root / "config.yaml"


class Config:
    """Read-only wrapper around the parsed config.yaml dictionary."""

    def __init__(self, data: dict[str, Any], root: Path = PROJECT_ROOT) -> None:
        """Store the parsed YAML data and the project root used to resolve paths."""
        self._data = data or {}
        self.root = root

    def get(self, dotted_key: str, default: Any = None) -> Any:
        """
        Return a value by dotted path ("section.key.subkey").

        Returns `default` if any part of the path is missing, so callers never
        crash on an incomplete config file.
        """
        node: Any = self._data
        for part in dotted_key.split("."):
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                return default
        return node

    def require(self, dotted_key: str) -> Any:
        """Return a value by dotted path, raising KeyError with a clear message if absent."""
        value = self.get(dotted_key, _MISSING)
        if value is _MISSING:
            raise KeyError(f"Missing required setting '{dotted_key}' in config.yaml")
        return value

    def path(self, dotted_key: str) -> Path:
        """
        Return a filesystem path setting resolved against the project root.

        Relative paths in config.yaml (e.g. ./memory) are always interpreted
        relative to the project folder, not the current working directory.
        """
        raw = self.require(dotted_key)
        p = Path(str(raw))
        return p if p.is_absolute() else (self.root / p).resolve()

    def secret(self, env_key_setting: str) -> str:
        """
        Return a secret from the environment.

        `env_key_setting` is the dotted config path holding the *name* of the
        environment variable (e.g. "groq.api_key_env" -> "GROQ_API_KEY").
        Returns an empty string if the variable is unset.
        """
        env_name = self.get(env_key_setting)
        if not env_name:
            return ""
        return os.getenv(str(env_name), "").strip()

    def message(self, key: str) -> str:
        """Return a user-facing string from the `messages:` section (empty if missing)."""
        return str(self.get(f"messages.{key}", ""))

    def set(self, dotted_key: str, value: Any) -> None:
        """
        Override a setting in memory only (config.yaml on disk is not changed).

        Used by the cloud layer (Phase 6A) to point token paths at files built
        from environment variables and to switch off laptop-only features.
        Missing intermediate sections are created.
        """
        parts = dotted_key.split(".")
        node = self._data
        for part in parts[:-1]:
            child = node.get(part)
            if not isinstance(child, dict):
                child = {}
                node[part] = child
            node = child
        node[parts[-1]] = value

    def section(self, key: str) -> dict[str, Any]:
        """Return a whole top-level section as a dict (empty dict if missing)."""
        value = self.get(key, {})
        return value if isinstance(value, dict) else {}


def load_config(config_file: str | os.PathLike | None = None) -> Config:
    """
    Load .env and config.yaml and return a `Config`.

    The .env file is loaded first so secrets are available as environment
    variables. If config.yaml cannot be read, an empty Config is returned so
    JARVIS can still start and report the problem in the logs.
    """
    load_dotenv(PROJECT_ROOT / ".env", override=False)
    config_path = Path(config_file) if config_file else config_file_path()
    try:
        with open(config_path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except FileNotFoundError:
        print(f"[JARVIS] config.yaml not found at {config_path}; using empty config.")
        data = {}
    except yaml.YAMLError as exc:
        print(f"[JARVIS] config.yaml is invalid YAML: {exc}; using empty config.")
        data = {}
    config = Config(data)
    # Personal ids can come from the environment instead of a file (e.g. the cloud host).
    for env_name, dotted in _ENV_OVERRIDES.items():
        value = os.getenv(env_name, "").strip()
        if value:
            config.set(dotted, value)
    return config
