"""
scripts/phase4_status.py — connection status of every Phase 4 service.

    python scripts/phase4_status.py

Prints the same table JARVIS shows at startup:

    [JARVIS] Phase 4 skills:
      Spotify      ✓ connected (Awais)
      GitHub       ✓ connected (awaiskhaleequemkh)
      Slack        ✗ not configured (optional)
      Microsoft    ✗ not configured (optional)

Read-only. Exit code 0 when every *configured* service connects
(unconfigured optional services don't count as failures).
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

from core.config import load_config  # noqa: E402
from core.logger import setup_logging  # noqa: E402
from skills._common import print_status_table  # noqa: E402
from skills.github import GitHubSkill  # noqa: E402
from skills.microsoft import MicrosoftSkill  # noqa: E402
from skills.slack import SlackSkill  # noqa: E402
from skills.spotify import SpotifySkill  # noqa: E402


async def _collect(config) -> list[tuple[str, bool, str]]:
    """Run each Phase 4 skill's startup check and return its status row."""
    rows = []
    for cls in (SpotifySkill, GitHubSkill, SlackSkill, MicrosoftSkill):
        skill = cls(config)
        try:
            await skill.setup()
        except Exception as exc:  # setup() never raises, but stay safe
            rows.append((cls.__name__, False, str(exc)))
            continue
        rows.append(skill.status_row())
    return rows


def main() -> int:
    """Print the Phase 4 status table."""
    config = load_config()
    setup_logging(config)
    rows = asyncio.run(_collect(config))
    print()
    print_status_table(str(config.get("jarvis.name")), "Phase 4 skills:", rows)
    failed = [r for r in rows if not r[1] and "not configured" not in r[2]]
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
