"""
scripts/phase4_test.py — READ-ONLY checks of the Phase 4 skills.

    python main.py test music
    python main.py test github
    python main.py test slack
    python main.py test microsoft
    python scripts/phase4_test.py all

Nothing is played, paused, sent, created, closed, moved or deleted.
Services that aren't configured are reported as SKIPPED, not failed.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

from core.config import load_config  # noqa: E402
from core.logger import setup_logging  # noqa: E402
from skills._common import ErrorState  # noqa: E402
from skills.github import github  # noqa: E402
from skills.microsoft import microsoft  # noqa: E402
from skills.slack import slack  # noqa: E402
from skills.spotify import spotify  # noqa: E402


def _run(errors: ErrorState, label: str, func: Callable[..., Any], *args: Any, **kwargs: Any) -> tuple[bool, Any]:
    """Call one function and print [OK]/[FAIL] with the recorded reason."""
    result = func(*args, **kwargs)
    error = errors.last()
    if error:
        print(f"  [FAIL] {label}: {error}")
        return False, result
    if isinstance(result, list):
        print(f"  [OK]   {label}: {len(result)} item(s)")
        for item in result[:3]:
            print("           ", json.dumps(item, default=str, ensure_ascii=False)[:150])
    else:
        print(f"  [OK]   {label}: {json.dumps(result, default=str, ensure_ascii=False)[:200]}")
    return True, result


def test_spotify() -> bool | None:
    """Now playing, devices, search, recently played."""
    if not spotify.is_configured():
        return None
    e = spotify.ERRORS
    results = [_run(e, "get_current_track", spotify.get_current_track)[0],
               _run(e, "get_devices", spotify.get_devices)[0],
               _run(e, "search_track('daft punk', 3)", spotify.search_track, "daft punk", 3)[0],
               _run(e, "search_playlist('lo-fi', 3)", spotify.search_playlist, "lo-fi", 3)[0],
               _run(e, "get_recently_played(3)", spotify.get_recently_played, 3)[0]]
    return all(results)


def test_github() -> bool | None:
    """User, repos, then issues/commits/PRs of your most recently pushed repo, notifications, search."""
    if not github.is_configured():
        return None
    e = github.ERRORS
    ok, _ = _run(e, "get_user", github.get_user)
    ok2, repos = _run(e, "list_repos(3)", github.list_repos, 3)
    results = [ok, ok2]
    if repos:
        name = repos[0]["full_name"]
        results += [_run(e, f"list_issues('{name}')", github.list_issues, name, "open", 3)[0],
                    _run(e, f"list_commits('{name}', 3)", github.list_commits, name, 3)[0],
                    _run(e, f"list_pull_requests('{name}')", github.list_pull_requests, name, "open", 3)[0]]
    results += [_run(e, "get_notifications(3)", github.get_notifications, 3)[0],
                _run(e, "search_repos('voice assistant', 3)", github.search_repos, "voice assistant", 3)[0]]
    return all(results)


def test_slack() -> bool | None:
    """Channels, recent messages in the default channel, DMs; search + unread with a user token."""
    if not slack.is_configured():
        return None
    e = slack.ERRORS
    channel = str(slack.CFG.get("default_channel") or "general")
    results = [_run(e, "list_channels(5)", slack.list_channels, 5)[0],
               _run(e, f"get_messages('{channel}', 3)", slack.get_messages, channel, 3)[0],
               _run(e, "list_dms(3)", slack.list_dms, 3)[0]]
    if slack.user_token():
        results += [_run(e, "get_unread_count", slack.get_unread_count)[0],
                    _run(e, "search_messages('hello', 3)", slack.search_messages, "hello", 3)[0]]
    else:
        print("  [SKIP] get_unread_count / search_messages need SLACK_USER_TOKEN")
    return all(results)


def test_microsoft() -> bool | None:
    """Profile, unread count, latest 3 emails, today's and upcoming events."""
    if not microsoft.is_configured():
        return None
    e = microsoft.ERRORS
    results = [_run(e, "get_me", microsoft.get_me)[0],
               _run(e, "get_unread_count", microsoft.get_unread_count)[0],
               _run(e, "read_inbox(3)", microsoft.read_inbox, 3)[0],
               _run(e, "get_todays_events", microsoft.get_todays_events)[0],
               _run(e, "get_events(7)", microsoft.get_events, 7)[0]]
    return all(results)


TESTS: dict[str, Callable[[], bool | None]] = {
    "spotify": test_spotify, "github": test_github, "slack": test_slack, "microsoft": test_microsoft,
}


def main() -> int:
    """Run the selected checks; exit 0 unless a configured service failed."""
    config = load_config()
    setup_logging(config)
    for module in (spotify, github, slack, microsoft):
        module.CFG.configure(config)
    parser = argparse.ArgumentParser(description="Read-only checks for JARVIS Phase 4 skills")
    parser.add_argument("service", choices=[*TESTS, "all"])
    args = parser.parse_args()

    names = list(TESTS) if args.service == "all" else [args.service]
    summary = {}
    for name in names:
        print(f"\n[{name}]")
        outcome = TESTS[name]()
        if outcome is None:
            print("  [SKIP] not configured (see README Phase 4)")
        summary[name] = "SKIPPED" if outcome is None else ("OK" if outcome else "FAILED")
    print("\nSummary:", ", ".join(f"{n} {s}" for n, s in summary.items()))
    return 1 if "FAILED" in summary.values() else 0


if __name__ == "__main__":
    raise SystemExit(main())
