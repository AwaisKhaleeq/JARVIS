"""
skills/github/github.py — GitHub repos, issues, commits, PRs and notifications via PyGithub.

Auth: a Personal Access Token from .env (GITHUB_TOKEN; variable name in
config.yaml github.token_env). No OAuth, no browser. A *classic* token with
the `repo` and `notifications` scopes covers every function here
(fine-grained tokens cannot read notifications).

Repo names: "owner/repo", or just "repo" — then github.default_owner (or the
token's own user) is assumed. Matching is forgiving: "jarvis" finds a repo
called "J.A.R.V.I.S" because punctuation and case are ignored as a fallback.

Every function is wrapped by @safe_api: bad token, missing scope, rate limit,
not found and network errors are logged, recorded for the LLM, and an empty
result is returned.
"""

from __future__ import annotations

import re
import threading
from datetime import datetime, timezone
from typing import Any

from core.logger import log_action
from skills._common import ConfigHolder, ErrorState, safe_api

CFG = ConfigHolder("github")
ERRORS = ErrorState()
SERVICE = "GitHub"
_login_cache: dict[str, str] = {}
_login_lock = threading.Lock()


# ------------------------------------------------------------------ auth
def msg(key: str, **values: Any) -> str:
    """Render messages.<key> from config.yaml."""
    template = CFG.config.message(key)
    try:
        return template.format(**values)
    except (KeyError, IndexError):
        return template


def is_configured() -> bool:
    """True if GITHUB_TOKEN is set in .env."""
    return bool(CFG.secret("token_env"))


def get_client() -> Any | None:
    """Return an authenticated github.Github client, or None (reason recorded)."""
    from github import Auth, Github

    token = CFG.secret("token_env")
    if not token:
        ERRORS.record(msg("github_not_configured"))
        return None
    per_page = max(10, min(100, int(CFG.get("max_results", 10))))
    # retry=2: fail fast instead of PyGithub's default long back-off sleeps on rate limits.
    return Github(auth=Auth.Token(token), timeout=int(CFG.get("timeout_seconds", 20)), per_page=per_page, retry=2)


def _classify(exc: Exception) -> str | None:
    """Map PyGithub/network exceptions to clear messages."""
    import requests
    from github import BadCredentialsException, GithubException, RateLimitExceededException, UnknownObjectException

    if isinstance(exc, BadCredentialsException):
        return msg("github_bad_token")
    if isinstance(exc, RateLimitExceededException):
        reset = (getattr(exc, "headers", None) or {}).get("x-ratelimit-reset")
        wait = "a few"
        if reset and str(reset).isdigit():
            wait = str(max(0, int(reset) - int(datetime.now(timezone.utc).timestamp())))
        return msg("service_rate_limited", service=SERVICE, seconds=wait)
    if isinstance(exc, UnknownObjectException):
        return msg("not_found", what="Item", name="(requested)", service=SERVICE)
    if isinstance(exc, GithubException):
        data = getattr(exc, "data", None) or {}
        detail = data.get("message") if isinstance(data, dict) else str(data)
        if exc.status == 403:
            return msg("github_forbidden") + (f" ({detail})" if detail else "")
        if exc.status == 422:
            errors = data.get("errors") if isinstance(data, dict) else None
            return f"GitHub rejected the request: {detail}" + (f" {errors}" if errors else "")
        return f"GitHub error {exc.status}: {detail}"
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return msg("service_unreachable", service=SERVICE, error=exc)
    return None


def _api(default: Any = None):
    """Shorthand for this module's safe_api decorator."""
    return safe_api(SERVICE, ERRORS, _classify, default if callable(default) else (lambda: default))


# --------------------------------------------------------------- helpers
def _take(items: Any, n: int) -> list[Any]:
    """
    First n items of a PyGithub PaginatedList.

    Used instead of `paginated[:n]`, which raises IndexError when the list is empty
    (e.g. no unread notifications) in PyGithub 2.x.
    """
    from itertools import islice

    return list(islice(iter(items), max(0, int(n))))


def _limit(max_results: int | None) -> int:
    """Clamp a result count (default github.max_results)."""
    return max(1, min(100, int(max_results or CFG.get("max_results", 10))))


def _iso(value: datetime | None) -> str | None:
    """Datetime -> ISO text in local time (minutes)."""
    return value.astimezone().isoformat(timespec="minutes") if value else None


def _login(g: Any) -> str:
    """The token owner's login (cached per token)."""
    token = CFG.secret("token_env")
    with _login_lock:
        if token not in _login_cache:
            _login_cache[token] = g.get_user().login
        return _login_cache[token]


def _norm(name: str) -> str:
    """Lower-case and strip punctuation for forgiving repo matching ("J.A.R.V.I.S" -> "jarvis")."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _repo(g: Any, repo_name: str) -> Any | None:
    """
    Resolve "owner/repo" or "repo" to a Repository.

    Falls back to a forgiving match among the token owner's repos. Records a
    clear 'not found' error and returns None if nothing matches.
    """
    from github import UnknownObjectException

    name = str(repo_name).strip().strip("/")
    if name.lower().startswith("https://github.com/"):
        name = name[len("https://github.com/"):]
    if "/" in name:
        try:
            return g.get_repo(name)
        except UnknownObjectException:
            pass
    owner = CFG.get("default_owner") or _login(g)
    short = name.split("/")[-1]
    try:
        return g.get_repo(f"{owner}/{short}")
    except UnknownObjectException:
        pass
    wanted = _norm(short)
    candidates = list(g.get_user().get_repos(sort="pushed"))
    exact = [r for r in candidates if _norm(r.name) == wanted]
    partial = [r for r in candidates if wanted and wanted in _norm(r.name)]
    if exact or len(partial) == 1:
        return (exact or partial)[0]
    names = ", ".join(r.full_name for r in partial[:5])
    ERRORS.record(msg("not_found", what="Repository", name=repo_name, service=SERVICE)
                  + (f" Did you mean: {names}?" if names else ""))
    return None


def _repo_dict(r: Any) -> dict[str, Any]:
    """Compact repository dict."""
    return {
        "full_name": r.full_name,
        "description": r.description,
        "language": r.language,
        "stars": r.stargazers_count,
        "forks": r.forks_count,
        "open_issues": r.open_issues_count,
        "private": r.private,
        "last_push": _iso(r.pushed_at),
        "url": r.html_url,
    }


def _issue_dict(i: Any) -> dict[str, Any]:
    """Compact issue dict."""
    return {
        "number": i.number,
        "title": i.title,
        "state": i.state,
        "labels": [l.name for l in i.labels],
        "author": i.user.login if i.user else None,
        "comments": i.comments,
        "created": _iso(i.created_at),
        "url": i.html_url,
    }


# ------------------------------------------------------------- public API
@_api(default=None)
def get_user() -> dict[str, Any] | None:
    """
    Return the token owner's profile.

    Returns: {login, name, public_repos, private_repos, followers, url} or None on error.
    """
    g = get_client()
    if g is None:
        return None
    u = g.get_user()
    return {"login": u.login, "name": u.name, "public_repos": u.public_repos,
            "private_repos": u.total_private_repos, "followers": u.followers, "url": u.html_url}


@_api(default=list)
def list_repos(max_results: int = 10) -> list[dict[str, Any]]:
    """
    List your repositories, most recently pushed first.

    Parameters:
        max_results: how many (default 10).

    Returns: list of {full_name, description, language, stars, forks, open_issues,
    private, last_push, url}. Empty on error.
    """
    g = get_client()
    if g is None:
        return []
    return [_repo_dict(r) for r in _take(g.get_user().get_repos(sort="pushed"), _limit(max_results))]


@_api(default=None)
def get_repo(repo_name: str) -> dict[str, Any] | None:
    """
    Details of one repository.

    Parameters:
        repo_name: "owner/repo" or just "repo" (your own).

    Returns: repo dict plus {default_branch, topics, created, size_kb, license}, or None.
    """
    g = get_client()
    if g is None:
        return None
    r = _repo(g, repo_name)
    if r is None:
        return None
    info = _repo_dict(r)
    info.update({"default_branch": r.default_branch, "topics": r.get_topics(), "created": _iso(r.created_at),
                 "size_kb": r.size, "license": r.license.spdx_id if r.license else None})
    return info


@_api(default=list)
def list_issues(repo_name: str, state: str = "open", max_results: int = 10) -> list[dict[str, Any]]:
    """
    List issues (pull requests excluded).

    Parameters:
        repo_name:   "owner/repo" or "repo".
        state:       "open" (default), "closed" or "all".
        max_results: how many (default 10).

    Returns: list of {number, title, state, labels, author, comments, created, url}. Empty on error.
    """
    g = get_client()
    if g is None:
        return []
    r = _repo(g, repo_name)
    if r is None:
        return []
    state = state if state in ("open", "closed", "all") else "open"
    issues: list[dict[str, Any]] = []
    for issue in r.get_issues(state=state):
        if issue.pull_request is None:
            issues.append(_issue_dict(issue))
            if len(issues) >= _limit(max_results):
                break
    return issues


@_api(default=None)
def get_issue(repo_name: str, issue_number: int) -> dict[str, Any] | None:
    """
    Full issue: body and comments.

    Parameters:
        repo_name:    "owner/repo" or "repo".
        issue_number: the issue number.

    Returns: issue dict plus {body, closed, comments_list: [{author, date, body}]}, or None.
    """
    g = get_client()
    if g is None:
        return None
    r = _repo(g, repo_name)
    if r is None:
        return None
    issue = r.get_issue(int(issue_number))
    info = _issue_dict(issue)
    max_comments = int(CFG.get("max_comments", 20))
    info.update({
        "body": issue.body or "",
        "closed": _iso(issue.closed_at),
        "comments_list": [{"author": c.user.login if c.user else None, "date": _iso(c.created_at), "body": c.body}
                          for c in _take(issue.get_comments(), max_comments)],
    })
    return info


@_api(default=None)
def create_issue(repo_name: str, title: str, body: str | None = None,
                 labels: list[str] | None = None) -> dict[str, Any] | None:
    """
    Create an issue.

    Parameters:
        repo_name: "owner/repo" or "repo".
        title:     issue title.
        body:      optional description (Markdown).
        labels:    optional label names (labels that don't exist are skipped).

    Returns: the new issue dict (with number and url), or None on error.
    The brain is instructed to read the title back and get a "yes" first.
    """
    g = get_client()
    if g is None:
        return None
    r = _repo(g, repo_name)
    if r is None:
        return None
    if not str(title).strip():
        ERRORS.record("An issue needs a title.")
        return None
    wanted = [str(l).strip() for l in (labels or []) if str(l).strip()]
    existing = {l.name.lower(): l.name for l in r.get_labels()} if wanted else {}
    valid = [existing[l.lower()] for l in wanted if l.lower() in existing]
    issue = r.create_issue(title=title, body=body or "", labels=valid)
    log_action("github", "Created issue", repo=r.full_name, number=issue.number, title=title)
    result = _issue_dict(issue)
    skipped = [l for l in wanted if l.lower() not in existing]
    if skipped:
        result["skipped_labels"] = skipped
    return result


@_api(default=False)
def close_issue(repo_name: str, issue_number: int) -> bool:
    """
    Close an issue.

    Parameters:
        repo_name:    "owner/repo" or "repo".
        issue_number: the issue number.

    Returns: True on success, False on error.
    The brain is instructed to read the issue back and get a "yes" first.
    """
    g = get_client()
    if g is None:
        return False
    r = _repo(g, repo_name)
    if r is None:
        return False
    r.get_issue(int(issue_number)).edit(state="closed")
    log_action("github", "Closed issue", repo=r.full_name, number=issue_number)
    return True


@_api(default=list)
def list_commits(repo_name: str, max_results: int = 10) -> list[dict[str, Any]]:
    """
    Recent commits on the default branch.

    Parameters:
        repo_name:   "owner/repo" or "repo".
        max_results: how many (default 10).

    Returns: list of {sha (short), message (first line), author, date, url}. Empty on error.
    """
    g = get_client()
    if g is None:
        return []
    r = _repo(g, repo_name)
    if r is None:
        return []
    commits = []
    for c in _take(r.get_commits(), _limit(max_results)):
        meta = c.commit
        commits.append({
            "sha": c.sha[:7],
            "message": (meta.message or "").splitlines()[0] if meta.message else "",
            "author": (c.author.login if c.author else None) or (meta.author.name if meta.author else None),
            "date": _iso(meta.author.date if meta.author else None),
            "url": c.html_url,
        })
    return commits


@_api(default=None)
def get_commit(repo_name: str, sha: str) -> dict[str, Any] | None:
    """
    Full commit: message, stats and changed files.

    Parameters:
        repo_name: "owner/repo" or "repo".
        sha:       full or short commit SHA.

    Returns: {sha, message, author, date, additions, deletions, files: [{filename, status,
    additions, deletions}], url} — or None on error.
    """
    g = get_client()
    if g is None:
        return None
    r = _repo(g, repo_name)
    if r is None:
        return None
    c = r.get_commit(str(sha))
    max_files = int(CFG.get("max_files", 50))
    # PyGithub 2.x returns commit files as a PaginatedList (no len()); take a slice and ask for the total.
    files = [{"filename": f.filename, "status": f.status, "additions": f.additions, "deletions": f.deletions}
             for f in _take(c.files, max_files)]
    try:
        files_total = int(c.files.totalCount)
    except Exception:
        files_total = len(files)
    return {
        "sha": c.sha,
        "message": c.commit.message,
        "author": (c.author.login if c.author else None) or (c.commit.author.name if c.commit.author else None),
        "date": _iso(c.commit.author.date if c.commit.author else None),
        "additions": c.stats.additions,
        "deletions": c.stats.deletions,
        "files": files,
        "files_total": files_total,
        "url": c.html_url,
    }


@_api(default=list)
def search_repos(query: str, max_results: int = 5) -> list[dict[str, Any]]:
    """
    Search public GitHub repositories (GitHub search syntax allowed, e.g. "voice assistant language:python").

    Parameters:
        query:       search text.
        max_results: how many (default 5).

    Returns: list of repo dicts, best matches first. Empty on error.
    """
    g = get_client()
    if g is None:
        return []
    return [_repo_dict(r) for r in _take(g.search_repositories(query=str(query)), _limit(max_results))]


@_api(default=list)
def list_pull_requests(repo_name: str, state: str = "open", max_results: int = 10) -> list[dict[str, Any]]:
    """
    List pull requests.

    Parameters:
        repo_name:   "owner/repo" or "repo".
        state:       "open" (default), "closed" or "all".
        max_results: how many (default 10).

    Returns: list of {number, title, author, state, draft, created, head, base, url}. Empty on error.
    """
    g = get_client()
    if g is None:
        return []
    r = _repo(g, repo_name)
    if r is None:
        return []
    state = state if state in ("open", "closed", "all") else "open"
    return [{"number": pr.number, "title": pr.title, "author": pr.user.login if pr.user else None,
             "state": pr.state, "draft": pr.draft, "created": _iso(pr.created_at),
             "head": pr.head.ref, "base": pr.base.ref, "url": pr.html_url}
            for pr in _take(r.get_pulls(state=state, sort="created", direction="desc"), _limit(max_results))]


@_api(default=list)
def get_notifications(max_results: int = 10) -> list[dict[str, Any]]:
    """
    Unread GitHub notifications (needs the `notifications` scope on a classic token).

    Parameters:
        max_results: how many (default 10).

    Returns: list of {title, type, reason, repo, updated, url}. Empty on error or when all read.
    """
    g = get_client()
    if g is None:
        return []
    items = []
    for n in _take(g.get_user().get_notifications(all=False), _limit(max_results)):
        subject = n.subject
        items.append({"title": subject.title, "type": subject.type, "reason": n.reason,
                      "repo": n.repository.full_name if n.repository else None,
                      "updated": _iso(n.updated_at),
                      "url": (subject.url or "").replace("api.github.com/repos", "github.com").replace("/pulls/", "/pull/")})
    return items


@_api(default=lambda: 0)
def get_unread_notification_count(cap: int = 50) -> int:
    """Number of unread notifications, counted up to `cap` (used by the prompt hook)."""
    g = get_client()
    if g is None:
        return 0
    return len(_take(g.get_user().get_notifications(all=False), max(1, int(cap))))
