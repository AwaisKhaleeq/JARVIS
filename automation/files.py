"""
automation/files.py — find, open, move, delete and watch files on the laptop.

Search folders (automation.file_search_folders): desktop, documents, downloads
and the JARVIS project folder. Desktop/Documents/Downloads are resolved with the
Windows Known Folders API, so OneDrive-redirected folders are found correctly.
Searches stop after automation.file_search_max_files entries and skip
automation.file_search_skip_dirs (.git, .venv, node_modules, ...), so they stay fast.

Safety (automation.confirm_before_file_operations):
  move_file / delete_file return {"needs_confirmation": True, ...} until called with
  confirmed=True. delete_file never deletes permanently — it moves to the Recycle Bin
  (send2trash), so it can be undone.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import sys
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from automation import CFG, ERRORS, confirmation_required, msg, needs_confirmation
from core.logger import log_action
from skills._common import safe_api

# Windows Known Folder IDs (stable GUIDs from the Windows SDK, KnownFolders.h).
_KNOWN_FOLDERS = {
    "desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
}
_observer_lock = threading.Lock()
_observer: Any = None


def _api(default: Any):
    """safe_api for this module."""
    return safe_api("Files", ERRORS, lambda exc: None, default if callable(default) else (lambda: default))


# ------------------------------------------------------------- folders
class _GUID(ctypes.Structure):
    """Win32 GUID structure for SHGetKnownFolderPath."""

    _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort), ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8)]

    def __init__(self, text: str) -> None:
        """Build from '{XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX}'."""
        super().__init__()
        raw = uuid.UUID(text).bytes_le
        ctypes.memmove(ctypes.byref(self), raw, 16)


def known_folder(name: str) -> Path | None:
    """Real path of Desktop / Documents / Downloads (handles OneDrive redirection)."""
    if name not in _KNOWN_FOLDERS:
        return None
    if sys.platform == "win32":
        try:
            path_ptr = ctypes.c_wchar_p()
            guid = _GUID(_KNOWN_FOLDERS[name])
            if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(path_ptr)) == 0:
                value = path_ptr.value
                ctypes.windll.ole32.CoTaskMemFree(path_ptr)
                if value and Path(value).is_dir():
                    return Path(value)
        except Exception as exc:
            logger.debug("SHGetKnownFolderPath({}) failed: {}", name, exc)
    fallback = Path.home() / name.capitalize()
    return fallback if fallback.is_dir() else None


def search_roots() -> list[Path]:
    """The folders searched by search_files / get_recent_files."""
    roots: list[Path] = []
    for entry in CFG.get("file_search_folders") or []:
        key = str(entry).lower()
        if key == "project":
            path = CFG.config.root
        elif key in _KNOWN_FOLDERS:
            path = known_folder(key)
        else:
            path = Path(os.path.expandvars(str(entry))).expanduser()
        if path and path.is_dir() and path not in roots:
            roots.append(path)
    return roots


def _walk(roots: list[Path]):
    """Yield files under roots, skipping configured folders, capped at file_search_max_files entries."""
    skip = {str(s).lower() for s in (CFG.get("file_search_skip_dirs") or [])}
    budget = int(CFG.get("file_search_max_files", 30000))
    for root in roots:
        stack = [root]
        while stack and budget > 0:
            folder = stack.pop()
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        budget -= 1
                        if budget <= 0:
                            return
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if entry.name.lower() not in skip and not entry.name.startswith("."):
                                    stack.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                yield entry
                        except OSError:
                            continue
            except (PermissionError, FileNotFoundError, OSError):
                continue


def _info(entry_or_path: Any) -> dict[str, Any]:
    """Compact file dict from an os.DirEntry or Path."""
    path = Path(entry_or_path.path if hasattr(entry_or_path, "path") else entry_or_path)
    stat = entry_or_path.stat() if hasattr(entry_or_path, "stat") else path.stat()
    return {"name": path.name, "path": str(path), "size_bytes": stat.st_size, "is_folder": path.is_dir(),
            "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="minutes")}


# ---------------------------------------------------------------- public API
@_api(default=list)
def search_files(query: str, search_path: str | None = None, max_results: int = 20) -> list[dict[str, Any]]:
    """
    Find files whose name contains `query` (case-insensitive; "*.pdf" style globs also work).

    Parameters:
        query:       part of the file name, e.g. "resume" or "*.pdf".
        search_path: optional single folder to search instead of the default folders.
        max_results: maximum matches (default 20), newest first.

    Returns: list of {name, path, size_bytes, is_folder, modified}. Empty if none / on error.
    """
    import fnmatch

    needle = str(query or "").strip().lower()
    if not needle:
        ERRORS.record("Give part of a file name to search for.")
        return []
    roots = [Path(os.path.expandvars(search_path)).expanduser()] if search_path else search_roots()
    is_glob = any(ch in needle for ch in "*?[")
    matches = []
    for entry in _walk(roots):
        name = entry.name.lower()
        if (fnmatch.fnmatch(name, needle) if is_glob else needle in name):
            try:
                matches.append(_info(entry))
            except OSError:
                continue
    matches.sort(key=lambda m: m["modified"], reverse=True)
    return matches[: max(1, int(max_results))]


@_api(default=False)
def open_file(file_path: str, confirmed: bool = False) -> bool | dict[str, Any]:
    """
    Open a file (or folder) with its default application. True on success.
    Opening a program or script (.exe, .bat, .ps1, .lnk...) RUNS it, so that asks first; secret files
    (.env, tokens) are never opened.
    """
    from automation.file_tools import executable, protected

    path = Path(os.path.expandvars(str(file_path))).expanduser()
    if not path.exists():
        found = _same_name_elsewhere(path)  # e.g. a guessed "Public\Desktop" for a OneDrive-desktop shortcut
        if found is None:
            ERRORS.record(f"File not found: {path}")
            return False
        logger.info("{} doesn't exist; opening {} instead", path, found)
        path = found
    reason = protected(path)
    if reason:
        ERRORS.record(reason)
        return False
    if path.is_file() and executable(path) and not confirmed:
        return needs_confirmation(msg("confirm_file_run", name=path.name, path=path), path=str(path))
    os.startfile(str(path))
    log_action("automation", "Opened file", path=str(path))
    return True


def _same_name_elsewhere(path: Path) -> Path | None:
    """
    A file with the same name on your real Desktop / Documents / Downloads (OneDrive-aware), the
    shared Desktop, or a Start-menu shortcut. Used when a given path doesn't exist (a guessed folder).
    """
    if not path.name:
        return None
    folders = [known_folder(k) for k in ("desktop", "documents", "downloads")]
    folders.append(Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop")
    for folder in folders:
        if folder and (folder / path.name).exists():
            return folder / path.name
    if path.suffix.lower() in (".lnk", ".url", ""):
        from automation.apps import _find_shortcut

        shortcut = _find_shortcut(path.stem)
        if shortcut:
            return Path(shortcut)
    return None


@_api(default=None)
def move_file(source: str, destination: str, confirmed: bool = False) -> dict[str, Any] | None:
    """
    Move a file or folder (into `destination` if it is an existing folder).

    Parameters:
        source:      path to move.
        destination: target path or folder.
        confirmed:   must be True when automation.confirm_before_file_operations is on.

    Returns: {"from", "to"}, a needs-confirmation dict, or None on error.
    """
    from automation.file_tools import resolve, write_protected

    src, dst = resolve(source), resolve(destination)  # also understands "desktop/...", "downloads/..."
    for path in (src, dst / src.name if dst.is_dir() else dst):
        reason = write_protected(path, executables_ok=True)
        if reason:  # secrets, Windows and Startup folders, JARVIS's own files: never moved
            ERRORS.record(reason)
            return None
    if not src.exists():
        ERRORS.record(f"File not found: {src}")
        return None
    target = dst / src.name if dst.is_dir() else dst
    if target.exists():
        ERRORS.record(f"Not moving: {target} already exists.")
        return None
    if confirmation_required("files") and not confirmed:
        return needs_confirmation(msg("confirm_file_move", source=src, destination=target), source=str(src),
                                  destination=str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(target))
    log_action("automation", "Moved file", source=str(src), destination=str(target))
    return {"from": str(src), "to": str(target)}


@_api(default=None)
def delete_file(file_path: str, confirmed: bool = False) -> dict[str, Any] | None:
    """
    Move a file or folder to the Recycle Bin (never a permanent delete).

    Parameters:
        file_path: path to recycle.
        confirmed: must be True when automation.confirm_before_file_operations is on.

    Returns: {"recycled": path}, a needs-confirmation dict, or None on error.
    """
    from send2trash import send2trash

    from automation.file_tools import resolve, write_protected

    # resolve(): "desktop/x" etc., and a bare name means Documents (not JARVIS's folder, where ".env" lives)
    path = resolve(file_path)
    if not path.exists():
        ERRORS.record(f"File not found: {path}")
        return None
    reason = write_protected(path, executables_ok=True)  # recycling an old installer is fine; secrets/places aren't
    if reason:
        ERRORS.record(reason)
        return None
    if path.resolve() in (Path.home().resolve(), CFG.config.root.resolve()) or len(path.resolve().parts) <= 2:
        ERRORS.record(f"Refusing to recycle a top-level or protected folder: {path}")
        return None
    if confirmation_required("files") and not confirmed:
        return needs_confirmation(msg("confirm_file_delete", path=path), path=str(path))
    send2trash(str(path))
    log_action("automation", "Recycled file", path=str(path))
    return {"recycled": str(path)}


@_api(default=list)
def list_folder(folder_path: str) -> list[dict[str, Any]]:
    """
    List a folder's contents (folders first, then files, alphabetically).

    Parameters:
        folder_path: a path, or "desktop" / "documents" / "downloads".

    Returns: list of {name, path, size_bytes, is_folder, modified}. Empty on error.
    """
    from automation.file_tools import protected

    key = str(folder_path).strip().lower()
    folder = known_folder(key) if key in _KNOWN_FOLDERS else Path(os.path.expandvars(str(folder_path))).expanduser()
    if not folder or not folder.is_dir():
        ERRORS.record(f"Folder not found: {folder_path}")
        return []
    reason = protected(folder)  # .ssh, Windows credential stores...
    if reason:
        ERRORS.record(reason)
        return []
    items = []
    for entry in os.scandir(folder):
        try:
            items.append(_info(entry))
        except OSError:
            continue
    items.sort(key=lambda i: (not i["is_folder"], i["name"].lower()))
    return items


@_api(default=list)
def get_recent_files(max_results: int = 10) -> list[dict[str, Any]]:
    """Most recently modified files across Desktop, Documents and Downloads (project folder excluded)."""
    roots = [p for p in search_roots() if p != CFG.config.root]
    files = []
    for entry in _walk(roots):
        try:
            files.append((entry.stat().st_mtime, entry))
        except OSError:
            continue
    files.sort(key=lambda f: f[0], reverse=True)
    return [_info(entry) for _mtime, entry in files[: max(1, int(max_results))]]


@_api(default=None)
def create_folder(folder_path: str) -> dict[str, Any] | None:
    """Create a folder (and any missing parents). Returns {"created": path, "existed": bool}."""
    from automation.file_tools import write_protected

    path = Path(os.path.expandvars(str(folder_path))).expanduser()
    reason = write_protected(path)  # not in Windows, Startup or JARVIS's own folders
    if reason:
        ERRORS.record(reason)
        return None
    existed = path.is_dir()
    path.mkdir(parents=True, exist_ok=True)
    if not existed:
        log_action("automation", "Created folder", path=str(path))
    return {"created": str(path), "existed": existed}


@_api(default=False)
def start_file_watcher(path: str, callback: Callable[[str, str], Any]) -> bool:
    """
    Watch a folder (recursively) and call callback(event_type, file_path) on changes.

    event_type is "created", "modified", "deleted" or "moved". Only one watcher runs at
    a time; starting a new one stops the previous one. Returns True if watching.
    """
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    global _observer
    folder = Path(os.path.expandvars(str(path))).expanduser()
    if not folder.is_dir():
        ERRORS.record(f"Folder not found: {folder}")
        return False

    class _Handler(FileSystemEventHandler):
        """Forward watchdog events to the callback, never raising into watchdog."""

        def on_any_event(self, event: Any) -> None:
            """Call the user callback for file events."""
            if event.is_directory and event.event_type == "modified":
                return
            try:
                callback(event.event_type, event.src_path)
            except Exception as exc:
                logger.warning("File watcher callback failed: {}", exc)

    stop_file_watcher()
    with _observer_lock:
        observer = Observer()
        observer.daemon = True
        observer.schedule(_Handler(), str(folder), recursive=True)
        observer.start()
        _observer = observer
    log_action("automation", "File watcher started", path=str(folder))
    return True


@_api(default=False)
def stop_file_watcher() -> bool:
    """Stop the running file watcher (True if one was stopped)."""
    global _observer
    with _observer_lock:
        observer, _observer = _observer, None
    if observer is None:
        return False
    observer.stop()
    observer.join(timeout=3)
    log_action("automation", "File watcher stopped")
    return True
