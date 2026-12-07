"""
skills/github — PHASE 4: GitHub repos, issues, commits, pull requests, notifications.

  github.py  get_user, list_repos, get_repo, list_issues, get_issue, create_issue,
             close_issue, list_commits, get_commit, search_repos,
             list_pull_requests, get_notifications

Registration (same pattern as Phase 2/3):
  * SKILLS        {tool_name: function}
  * SKILL_SPECS   descriptions + argument schemas shown to the LLM
  * GitHubSkill   the Skill (name "github"). Disabled cleanly without GITHUB_TOKEN.
                  Adds "GitHub: N unread notifications" to every prompt when N > 0.

Note: this package is named `github` like the PyGithub library; inside it,
`from github import ...` still resolves to PyGithub (absolute imports).

TODO (future expansion):
  * comment on issues / PRs, add labels, assign people
  * PR review summaries (diff of a PR), merge status
  * GitHub Actions run status ("did CI pass?")
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from loguru import logger

from core.config import Config
from core.logger import log_action
from skills._common import call_capturing_error, CachedHook, FunctionSpec, build_tools, p
from skills.base import Skill, Tool
from skills.github import github

_REPO = p("string", "Repository: 'owner/repo' or just the repo name for the user's own repos")
_STATE = p("string", "open (default), closed or all", enum=["open", "closed", "all"])
_MAX = p("integer", "How many results (default 10)")

SKILL_SPECS: list[FunctionSpec] = [
    FunctionSpec("github_get_user", github.get_user, "The user's GitHub profile (login, name, repo counts)."),
    FunctionSpec("github_list_repos", github.list_repos, "The user's GitHub repositories, most recently pushed first.",
                 {"max_results": _MAX}),
    FunctionSpec("github_get_repo", github.get_repo, "Details of one GitHub repository.",
                 {"repo_name": _REPO}, ("repo_name",)),
    FunctionSpec("github_list_issues", github.list_issues,
                 "List issues in a repository (e.g. 'any open issues on my JARVIS repo?').",
                 {"repo_name": _REPO, "state": _STATE, "max_results": _MAX}, ("repo_name",)),
    FunctionSpec("github_get_issue", github.get_issue, "Full text and comments of one issue.",
                 {"repo_name": _REPO, "issue_number": p("integer", "Issue number")},
                 ("repo_name", "issue_number")),
    FunctionSpec("github_create_issue", github.create_issue,
                 "Create a GitHub issue. ONLY call after reading the repo and title back to the user and "
                 "getting an explicit 'yes'.",
                 {"repo_name": _REPO, "title": p("string", "Issue title"),
                  "body": p("string", "Optional description"),
                  "labels": p("array", "Optional existing label names", items={"type": "string"})},
                 ("repo_name", "title"), writes=True),
    FunctionSpec("github_close_issue", github.close_issue,
                 "Close a GitHub issue. ONLY call after reading the issue number and title back to the user "
                 "and getting an explicit 'yes'.",
                 {"repo_name": _REPO, "issue_number": p("integer", "Issue number")},
                 ("repo_name", "issue_number"), writes=True),
    FunctionSpec("github_list_commits", github.list_commits, "Recent commits in a repository.",
                 {"repo_name": _REPO, "max_results": _MAX}, ("repo_name",)),
    FunctionSpec("github_get_commit", github.get_commit, "One commit's full message, stats and changed files.",
                 {"repo_name": _REPO, "sha": p("string", "Commit SHA (short is fine)")}, ("repo_name", "sha")),
    FunctionSpec("github_search_repos", github.search_repos, "Search public GitHub repositories.",
                 {"query": p("string", "Search text (GitHub search syntax allowed)"),
                  "max_results": p("integer", "How many (default 5)")}, ("query",)),
    FunctionSpec("github_list_pull_requests", github.list_pull_requests, "List pull requests in a repository.",
                 {"repo_name": _REPO, "state": _STATE, "max_results": _MAX}, ("repo_name",)),
    FunctionSpec("github_get_notifications", github.get_notifications, "Unread GitHub notifications.",
                 {"max_results": _MAX}),
]

#: {tool_name: function}
SKILLS: dict[str, Callable[..., Any]] = {s.name: s.func for s in SKILL_SPECS}
#: {tool_name: description}
SKILL_DESCRIPTIONS: dict[str, str] = {s.name: s.description for s in SKILL_SPECS}

PROMPT_GUIDE = ("GitHub tools (github_*): the user's repos, issues (list/read/create/close), commits, "
                "pull requests, notifications and repo search. A bare repo name means the user's own repo.")


def _notification_line() -> str | None:
    """Blocking producer for the prompt hook: a line only if there are unread notifications."""
    count = github.get_unread_notification_count()
    if not count:
        return None
    shown = "50+" if count >= 50 else str(count)
    return f"GitHub: {shown} unread notification{'s' if count != 1 else ''}"


class GitHubSkill(Skill):
    """GitHub access with a personal access token."""

    name = "github"
    description = "GitHub repos, issues, commits, pull requests and notifications"
    phase = 4

    def __init__(self, config: Config) -> None:
        """Configure the github module and the cached notification hook."""
        super().__init__(config)
        github.CFG.configure(config)
        self._status: tuple[str, bool, str] = ("GitHub", False, "not checked")
        self._hook = CachedHook(_notification_line,
                                lambda: float(config.get("github.context_refresh_minutes", 2)) * 60)

    async def setup(self) -> None:
        """Verify the token by fetching the user; never fails startup."""
        if not github.is_configured():
            self._status = ("GitHub", False, "not configured")
            logger.warning(github.msg("github_not_configured"))
            return
        user, reason = await asyncio.to_thread(call_capturing_error, github.get_user, github.ERRORS)
        if user:
            self._status = ("GitHub", True, f"connected ({user['login']})")
            log_action("github", "GitHub connected", login=user["login"])
        else:
            reason = reason or "unknown error"
            self._status = ("GitHub", False, reason)
            logger.warning("GitHub unavailable: {}", reason)

    def tools(self) -> list[Tool]:
        """All GitHub tools — none without a token."""
        if not github.is_configured():
            return []
        return build_tools(SKILL_SPECS, github.ERRORS, "github", on_write=self._hook.invalidate)

    async def prompt_hook(self) -> str | None:
        """'GitHub: N unread notifications' when N > 0 (refreshed every context_refresh_minutes)."""
        if not github.is_configured():
            return None
        return await self._hook.get()

    def prompt_guide(self) -> str | None:
        """One-line description for the system prompt."""
        return PROMPT_GUIDE if github.is_configured() else None

    def status_row(self) -> tuple[str, bool, str]:
        """Startup table row."""
        return self._status


__all__ = ["SKILLS", "SKILL_SPECS", "SKILL_DESCRIPTIONS", "GitHubSkill"]
