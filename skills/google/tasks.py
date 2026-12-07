"""
skills/google/tasks.py — Google Tasks for JARVIS.

Read, create, complete and delete tasks, and list task lists. When no task
list is given, google.default_tasklist_id from config.yaml is used
("@default" = your default "My Tasks" list).

Every function takes an optional `account` (default "main") and is wrapped
by @google_api so errors are logged and an empty result is returned.
Supports: all accounts (uni only if its admin allows third-party apps).

Scope used: https://www.googleapis.com/auth/tasks
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from core.logger import log_action
from skills.google.auth import _cfg, get_google_service, google_api, record_error


# ----------------------------------------------------------------- helpers
def _service(account: str) -> Any | None:
    """Return the Tasks v1 service for an account (None if unavailable)."""
    return get_google_service("tasks", "v1", account=account)


def _list_id(tasklist_id: str | None) -> str:
    """Return the given task list id, or the configured default."""
    return str(tasklist_id or _cfg().get("google.default_tasklist_id", "@default"))


def _due(value: Any) -> str:
    """
    Convert a due date to the RFC 3339 form the Tasks API wants.

    Accepts date/datetime objects, ISO strings, "today" or "tomorrow".
    The Tasks API stores dates only (the time part is ignored by Google).
    """
    if isinstance(value, datetime):
        day = value.date()
    elif isinstance(value, date):
        day = value
    else:
        text = str(value).strip().lower()
        if text == "today":
            day = date.today()
        elif text == "tomorrow":
            day = date.today() + timedelta(days=1)
        else:
            day = date.fromisoformat(text[:10])
    return f"{day.isoformat()}T00:00:00.000Z"


def _format_task(task: dict[str, Any], tasklist_id: str) -> dict[str, Any]:
    """Convert an API task into JARVIS's task dict."""
    due = task.get("due")
    return {
        "task_id": task.get("id"),
        "tasklist_id": tasklist_id,
        "title": task.get("title", "(untitled)"),
        "notes": task.get("notes", ""),
        "due": due[:10] if due else None,
        "status": task.get("status"),
        "completed": task.get("status") == "completed",
        "completed_at": task.get("completed"),
        "parent": task.get("parent"),
        "link": task.get("webViewLink"),
    }


# ---------------------------------------------------------------- public API
@google_api("Tasks", default=list)
def list_tasklists(account: str = "main") -> list[dict[str, Any]]:
    """
    List all task lists.

    Parameters:
        account: account label/alias/email (default "main").

    Returns: list of dicts {tasklist_id, title, updated}. Empty on error.
    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return []
    lists: list[dict[str, Any]] = []
    page_token = None
    while True:
        response = service.tasklists().list(maxResults=100, pageToken=page_token).execute()
        lists.extend({"tasklist_id": t.get("id"), "title": t.get("title"), "updated": t.get("updated")}
                     for t in response.get("items", []) or [])
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return lists


@google_api("Tasks", default=list)
def get_tasks(tasklist_id: str | None = None, account: str = "main") -> list[dict[str, Any]]:
    """
    Fetch tasks from the default or a specified task list.

    Completed tasks are included only if google.tasks_show_completed is true.
    Pending tasks with a due date come first (earliest due first).

    Parameters:
        tasklist_id: task list id from list_tasklists (default: google.default_tasklist_id).
        account:     account label/alias/email (default "main").

    Returns:
        list of dicts {task_id, tasklist_id, title, notes, due, status, completed,
        completed_at, parent, link}. Empty on error.

    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return []
    list_id = _list_id(tasklist_id)
    show_completed = bool(_cfg().get("google.tasks_show_completed", False))
    limit = int(_cfg().get("google.tasks_max_results", 100))
    tasks: list[dict[str, Any]] = []
    page_token = None
    while len(tasks) < limit:
        response = service.tasks().list(
            tasklist=list_id,
            showCompleted=show_completed,
            showHidden=show_completed,
            maxResults=min(100, limit - len(tasks)),
            pageToken=page_token,
        ).execute()
        tasks.extend(_format_task(t, list_id) for t in response.get("items", []) or [])
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    tasks.sort(key=lambda t: (t["completed"], t["due"] is None, t["due"] or ""))
    return tasks


@google_api("Tasks", default=lambda: None)
def create_task(title: str, notes: str | None = None, due_date: Any = None, account: str = "main",
                tasklist_id: str | None = None) -> dict[str, Any] | None:
    """
    Create a task.

    Parameters:
        title:       task title.
        notes:       optional details.
        due_date:    optional due date ("2026-10-20", "today", "tomorrow", date/datetime).
        account:     account label/alias/email (default "main").
        tasklist_id: optional task list (default: google.default_tasklist_id).

    Returns: the created task dict (see get_tasks), or None on error.
    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return None
    if not str(title).strip():
        record_error("A task needs a title")
        return None
    body: dict[str, Any] = {"title": title}
    if notes:
        body["notes"] = notes
    if due_date:
        body["due"] = _due(due_date)
    list_id = _list_id(tasklist_id)
    created = service.tasks().insert(tasklist=list_id, body=body).execute()
    log_action("google", "Created task", account=account, title=title, due=body.get("due"))
    return _format_task(created, list_id)


@google_api("Tasks", default=lambda: False)
def complete_task(task_id: str, tasklist_id: str | None = None, account: str = "main") -> bool:
    """
    Mark a task as completed.

    Parameters:
        task_id:     task id (from get_tasks).
        tasklist_id: list containing the task (default: google.default_tasklist_id).
        account:     account label/alias/email (default "main").

    Returns: True on success, False on error.
    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return False
    service.tasks().patch(tasklist=_list_id(tasklist_id), task=task_id, body={"status": "completed"}).execute()
    log_action("google", "Completed task", account=account, task_id=task_id)
    return True


@google_api("Tasks", default=lambda: False)
def delete_task(task_id: str, tasklist_id: str | None = None, account: str = "main") -> bool:
    """
    Delete a task permanently.

    Parameters:
        task_id:     task id (from get_tasks).
        tasklist_id: list containing the task (default: google.default_tasklist_id).
        account:     account label/alias/email (default "main").

    Returns: True on success, False on error.
    Supports: all accounts. The brain is instructed to confirm with the user first.
    """
    service = _service(account)
    if service is None:
        return False
    service.tasks().delete(tasklist=_list_id(tasklist_id), task=task_id).execute()
    log_action("google", "Deleted task", account=account, task_id=task_id)
    return True
