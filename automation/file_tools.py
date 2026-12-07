"""
automation/file_tools.py — read, create and write files, and understand what's on the laptop.

Tools (registered in skills/automation.py):
  read_file        text of a file: code / text / CSV / JSON..., Word (.docx), PDF
  create_file      a NEW file with some content (never overwrites)
  write_file       append to a file, or replace its content (asks first, and the old version
                   is kept in logs/file_backups so nothing is ever lost)
  analyse_folder   what's in a folder / project: file types, size, recent and largest files,
                   project type, README, Git branch / recent commits / uncommitted changes
  working_on       what you're working on: recently edited files, projects open in VS Code /
                   Antigravity / other editors, and their recent Git activity

There is deliberately NO delete tool (tools.disabled also switches off laptop_delete_file).

Never touched (automation.files_protected): JARVIS's secrets (.env, token_*.json,
credentials.json), keys and certificates (*.pem, *.key, id_rsa...), and Windows / program
folders. Reading them would put passwords and API keys into the AI's context.

Paths: full paths, or starting with desktop / documents / downloads (e.g. "desktop/notes.txt",
OneDrive-aware). A bare file name goes to Documents.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from automation import CFG, ERRORS, msg, needs_confirmation
from automation.files import _KNOWN_FOLDERS, _walk, known_folder, search_roots
from core.logger import log_action
from skills._common import safe_api

_NO_WINDOW = 0x08000000
_TEXT_LIKE = {".txt", ".md", ".markdown", ".rst", ".log", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".toml",
              ".ini", ".cfg", ".conf", ".xml", ".html", ".htm", ".css", ".scss", ".js", ".jsx", ".ts", ".tsx", ".mjs",
              ".py", ".ipynb", ".java", ".kt", ".c", ".h", ".cpp", ".hpp", ".cs", ".go", ".rs", ".rb", ".php", ".swift",
              ".sql", ".sh", ".bat", ".ps1", ".r", ".m", ".tex", ".bib", ".srt", ".vtt", ".env.example", ".gitignore",
              ".dockerfile", ".vue", ".svelte", ".dart", ".lua", ".pl", ".scala", ".gradle", ".properties"}


def _api(default: Any):
    """safe_api for this module."""
    return safe_api("Files", ERRORS, lambda exc: None, default if callable(default) else (lambda: default))


# ------------------------------------------------------------------ paths and safety
def resolve(path_text: str) -> Path:
    """'desktop/notes.txt' -> the real (OneDrive-aware) Desktop; a bare name -> Documents; ~ and %VARS% expanded."""
    text = os.path.expandvars(str(path_text or "").strip().strip('"'))
    parts = re.split(r"[\\/]", text, maxsplit=1)
    head = parts[0].lower()
    if head in _KNOWN_FOLDERS:
        base = known_folder(head)
        if base:
            return (base / parts[1]) if len(parts) > 1 and parts[1] else base
    path = Path(text).expanduser()
    if not path.is_absolute():
        base = known_folder("documents") or Path.home()
        path = base / path
    return path


def protected(path: Path) -> str | None:
    """Why `path` must not be read or written (None if it's fine)."""
    try:
        full = path.resolve()
    except OSError:
        full = path
    name = full.name.lower()
    for pattern in CFG.get("files_protected_names") or []:
        if fnmatch.fnmatch(name, str(pattern).lower()):
            return msg("file_protected_secret", name=full.name)
    text = str(full).lower()
    for folder in CFG.get("files_protected_folders") or []:
        root = os.path.expandvars(str(folder)).lower().rstrip("\\/")
        if root and (text == root or text.startswith(root + "\\") or text.startswith(root + "/")):
            return msg("file_protected_folder", folder=os.path.expandvars(str(folder)))
    return None


def _check(path: Path) -> bool:
    """Record the reason and return False if `path` is protected."""
    reason = protected(path)
    if reason:
        ERRORS.record(reason)
        return False
    return True


def executable(path: Path) -> bool:
    """A file Windows would RUN when opened (.bat, .ps1, .exe, .vbs, .lnk...: automation.files_executable_extensions)."""
    return path.suffix.lower() in {str(e).lower() for e in (CFG.get("files_executable_extensions") or [])}


def write_protected(path: Path, executables_ok: bool = False) -> str | None:
    """
    Why JARVIS must not create / change / move anything at `path` (None if it may): secrets and system
    folders (protected()), the Windows Startup folders and JARVIS's own code folder, where a planted
    file would run at the next login or start-up, and executable or script files (unless
    executables_ok: recycling an old installer is fine).
    """
    reason = protected(path)
    if reason:
        return reason
    try:
        full = str(path.resolve()).lower()
    except OSError:
        full = str(path).lower()
    folders = [str(f) for f in (CFG.get("files_write_protected_folders") or [])] + [str(CFG.config.root)]
    for folder in folders:
        root = os.path.expandvars(folder).lower().rstrip("\\/")
        if root and (full == root or full.startswith(root + "\\") or full.startswith(root + "/")):
            return msg("file_write_protected_folder", folder=os.path.expandvars(folder))
    if executable(path) and not executables_ok:
        return msg("file_no_executables", name=path.name)
    return None


def _check_write(path: Path) -> bool:
    """Record the reason and return False if JARVIS may not write at `path`."""
    reason = write_protected(path)
    if reason:
        ERRORS.record(reason)
        return False
    return True


def _decode(raw: bytes) -> str:
    """Bytes -> text (UTF-8, else the detected encoding)."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        from charset_normalizer import from_bytes

        best = from_bytes(raw).best()
        return str(best) if best else raw.decode("latin-1", errors="replace")


# ------------------------------------------------------------------ read
@_api(default=None)
def read_file(file_path: str, max_chars: int = 0, start_line: int = 1) -> dict[str, Any] | None:
    """
    Read a file's text: plain text and code files, Word (.docx), PDF, Jupyter notebooks.

    Parameters:
        file_path:  path (or desktop/... documents/... downloads/...).
        max_chars:  most characters to return (default automation.files_read_max_chars).
        start_line: for long text files, start at this line (to read the next part).

    Returns: {"path", "type", "size_bytes", "lines", "text", "truncated", "next_start_line"}.
    """
    path = resolve(file_path)
    if not path.exists():
        ERRORS.record(msg("file_not_found", path=path))
        return None
    if path.is_dir():
        ERRORS.record(msg("file_is_folder", path=path))
        return None
    if not _check(path):
        return None
    limit = int(max_chars or CFG.get("files_read_max_chars", 12000))
    size = path.stat().st_size
    suffix = path.suffix.lower()
    kind = "text"
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages = [(p.extract_text() or "") for p in reader.pages[: int(CFG.get("files_read_max_pages", 40))]]
        text, kind = "\n\n".join(f"[page {i + 1}]\n{t}" for i, t in enumerate(pages)), f"pdf ({len(reader.pages)} pages)"
    elif suffix == ".docx":
        import docx

        doc = docx.Document(str(path))
        text = "\n".join(p.text for p in doc.paragraphs)
        for table in doc.tables:
            text += "\n" + "\n".join(" | ".join(c.text for c in row.cells) for row in table.rows)
        kind = "word document"
    elif suffix == ".ipynb":
        nb = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        cells = nb.get("cells") or []
        text = "\n\n".join(f"[{c.get('cell_type')}]\n" + "".join(c.get("source") or []) for c in cells)
        kind = f"notebook ({len(cells)} cells)"
    else:
        raw = path.read_bytes()[: int(CFG.get("files_read_max_bytes", 2_000_000))]
        if suffix not in _TEXT_LIKE and b"\x00" in raw[:4096]:
            ERRORS.record(msg("file_binary", name=path.name, suffix=suffix or "no extension"))
            return None
        text = _decode(raw)
    lines = text.splitlines()
    first = max(1, int(start_line or 1))
    body = "\n".join(lines[first - 1:]) if first > 1 else text
    truncated = len(body) > limit
    shown = body[:limit]
    next_line = first + shown.count("\n") + 1 if truncated else None
    log_action("automation", "Read file", path=str(path), chars=len(shown))
    return {"path": str(path), "type": kind, "size_bytes": size, "lines": len(lines), "text": shown,
            "truncated": truncated, "next_start_line": next_line}


# ------------------------------------------------------------------ create / write
@_api(default=None)
def create_file(file_path: str, content: str = "") -> dict[str, Any] | None:
    """
    Create a NEW file (and any missing folders) with `content`. Never overwrites: if the file
    exists, nothing changes (use write_file to add to it or replace it).

    Returns: {"created": path, "chars": n}.
    """
    path = resolve(file_path)
    if not _check_write(path):  # no scripts/executables, nothing in Startup or JARVIS's own folder
        return None
    if path.exists():
        ERRORS.record(msg("file_exists", path=path))
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    text = str(content or "")
    with open(path, "x", encoding="utf-8", newline="") as handle:  # "x": fails rather than overwrite
        handle.write(text)
    log_action("automation", "Created file", path=str(path), chars=len(text))
    return {"created": str(path), "chars": len(text)}


def _backup(path: Path) -> Path:
    """Copy `path` into logs/file_backups before it's replaced (nothing is ever lost)."""
    folder = CFG.config.root / "logs" / "file_backups"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{datetime.now():%Y%m%d-%H%M%S}_{path.name}"
    shutil.copy2(path, target)
    return target


@_api(default=None)
def write_file(file_path: str, content: str, mode: str = "append", confirmed: bool = False) -> dict[str, Any] | None:
    """
    Write text to a file.

    Parameters:
        file_path: path (created with its folders if it doesn't exist).
        content:   the text.
        mode:      "append" (default: add to the end) or "overwrite" (replace the whole file;
                   asks first, and the old version is saved in logs/file_backups).

    Returns: {"path", "mode", "chars", "backup"?}, a needs-confirmation dict, or None.
    """
    path = resolve(file_path)
    if not _check_write(path):
        return None
    if path.is_dir():
        ERRORS.record(msg("file_is_folder", path=path))
        return None
    mode = "overwrite" if str(mode or "").lower().startswith(("over", "replace")) else "append"
    text = str(content or "")
    exists = path.exists()
    if not confirmed:  # appending changes the file too: asks first, like overwriting (it's in tools.confirm_tools)
        if mode == "overwrite" and exists:
            return needs_confirmation(msg("confirm_file_overwrite", path=path), path=str(path), mode=mode)
        preview = text if len(text) <= 160 else text[:160] + "…"
        return needs_confirmation(msg("confirm_file_append", path=path, text=preview), path=str(path), mode=mode,
                                  exact_text=text)
    path.parent.mkdir(parents=True, exist_ok=True)
    out: dict[str, Any] = {"path": str(path), "mode": mode, "chars": len(text)}
    if mode == "overwrite" and exists:
        out["backup"] = str(_backup(path))
        path.write_text(text, encoding="utf-8", newline="")
    else:
        lead = ""
        if exists and path.stat().st_size:
            with open(path, "rb") as handle:
                handle.seek(-1, os.SEEK_END)
                lead = "" if handle.read(1) in (b"\n", b"\r") else "\n"
        with open(path, "a", encoding="utf-8", newline="") as handle:
            handle.write(lead + text)
        out["created"] = not exists
    log_action("automation", "Wrote file", path=str(path), mode=mode, chars=len(text))
    return out


# ------------------------------------------------------------------ git helpers
def _git(repo: Path, *args: str) -> str:
    """Run a read-only git command in `repo` ('' on failure)."""
    try:
        out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=8,
                             creationflags=_NO_WINDOW, encoding="utf-8", errors="replace")
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def _repo_root(path: Path) -> Path | None:
    """The Git repository containing `path` (None if it isn't in one)."""
    for folder in [path, *path.parents][:12]:
        if (folder / ".git").exists():
            return folder
    return None


def _git_summary(repo: Path) -> dict[str, Any]:
    """Branch, last commits and uncommitted changes of a repository (read-only)."""
    status = _git(repo, "status", "--porcelain")
    commits = _git(repo, "log", "-5", "--pretty=format:%h|%ar|%s")
    return {
        "repo": str(repo),
        "branch": _git(repo, "rev-parse", "--abbrev-ref", "HEAD"),
        "uncommitted_changes": len(status.splitlines()) if status else 0,
        "changed_files": [line[3:] for line in status.splitlines()[:10]] if status else [],
        "recent_commits": [dict(zip(("id", "when", "message"), c.split("|", 2))) for c in commits.splitlines()] if commits else [],
    }


_PROJECT_MARKERS = {"package.json": "Node.js / JavaScript", "requirements.txt": "Python", "pyproject.toml": "Python",
                    "setup.py": "Python", "Pipfile": "Python", "pom.xml": "Java (Maven)", "build.gradle": "Java/Kotlin (Gradle)",
                    "Cargo.toml": "Rust", "go.mod": "Go", "composer.json": "PHP", "Gemfile": "Ruby", "pubspec.yaml": "Flutter / Dart",
                    "CMakeLists.txt": "C/C++ (CMake)", "Makefile": "Make-based", "Dockerfile": "Docker", "angular.json": "Angular",
                    "next.config.js": "Next.js", "vite.config.ts": "Vite", "vite.config.js": "Vite"}


# ------------------------------------------------------------------ analyse
@_api(default=None)
def analyse_folder(folder_path: str) -> dict[str, Any] | None:
    """
    What's in a folder or project: counts, total size, file types, newest and largest files,
    project type (package.json, requirements.txt...), README start, and Git status if it's a repo.
    """
    folder = resolve(folder_path)
    if not folder.is_dir():
        ERRORS.record(msg("folder_not_found", path=folder))
        return None
    if not _check(folder):
        return None
    skip = {str(s).lower() for s in (CFG.get("file_search_skip_dirs") or [])}
    budget = int(CFG.get("files_analyse_max_entries", 20000))
    files: list[tuple[float, int, Path]] = []
    folders = 0
    stack = [folder]
    while stack and budget > 0:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    budget -= 1
                    if budget <= 0:
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name.lower() not in skip and not entry.name.startswith("."):
                                folders += 1
                                stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat()
                            files.append((st.st_mtime, st.st_size, Path(entry.path)))
                    except OSError:
                        continue
        except OSError:
            continue
    types = Counter((p.suffix.lower() or "(none)") for _m, _s, p in files)
    total = sum(s for _m, s, _p in files)
    rel = lambda p: str(p.relative_to(folder)) if p.is_relative_to(folder) else str(p)  # noqa: E731
    newest = sorted(files, key=lambda f: f[0], reverse=True)[:10]
    largest = sorted(files, key=lambda f: f[1], reverse=True)[:5]
    markers = sorted({kind for name, kind in _PROJECT_MARKERS.items() if (folder / name).exists()})
    readme = next((folder / n for n in ("README.md", "readme.md", "README.txt", "README") if (folder / n).is_file()), None)
    out: dict[str, Any] = {
        "folder": str(folder), "files": len(files), "subfolders": folders, "total_size_mb": round(total / 2 ** 20, 1),
        "complete": budget > 0,
        "file_types": dict(types.most_common(12)),
        "recently_modified": [{"file": rel(p), "modified": datetime.fromtimestamp(m).isoformat(timespec="minutes")} for m, _s, p in newest],
        "largest": [{"file": rel(p), "size_mb": round(s / 2 ** 20, 2)} for _m, s, p in largest],
        "project_type": markers or None,
        "readme_start": readme.read_text(encoding="utf-8", errors="replace")[:800] if readme and not protected(readme) else None,
    }
    repo = _repo_root(folder)
    if repo:
        out["git"] = _git_summary(repo)
    log_action("automation", "Analysed folder", path=str(folder), files=len(files))
    return out


# ------------------------------------------------------------------ what am I working on
def _editor_windows() -> list[dict[str, str]]:
    """Open code-editor windows: (app, title) — only editors, never chats or browsers."""
    import psutil
    import win32gui
    import win32process

    editors = {str(e).lower(): str(n) for e, n in (CFG.get("files_editor_processes") or {}).items()}
    found: list[dict[str, str]] = []

    def visit(hwnd: int, _: Any) -> None:
        if not win32gui.IsWindowVisible(hwnd):
            return
        title = win32gui.GetWindowText(hwnd)
        if not title:
            return
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            exe = psutil.Process(pid).name().lower()
        except Exception:
            return
        if exe in editors:
            found.append({"app": editors[exe], "title": title})

    win32gui.EnumWindows(visit, None)
    return found


def _recent_workspaces() -> list[str]:
    """Folders recently opened in VS Code / Antigravity / Cursor (their own recent lists)."""
    import sqlite3
    from urllib.parse import unquote

    appdata = Path(os.environ.get("APPDATA", ""))
    seen: list[str] = []

    def add(uri: str) -> None:
        path = unquote(uri.split("file:///", 1)[-1]).replace("/", "\\")
        if re.match(r"^[a-zA-Z]:\\", path) and path.lower() not in (s.lower() for s in seen) and Path(path).is_dir():
            seen.append(path)

    for app in CFG.get("files_editor_settings_folders") or ["Code", "Antigravity IDE", "Antigravity", "Cursor"]:
        storage = appdata / str(app) / "User" / "globalStorage"
        # 1. the editor's own "recently opened" list, newest first (state.vscdb, read-only)
        db = storage / "state.vscdb"
        if db.is_file():
            try:
                con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
                row = con.execute("SELECT value FROM ItemTable WHERE key = 'history.recentlyOpenedPathsList'").fetchone()
                con.close()
                for item in (json.loads(row[0]).get("entries") or [])[:10] if row else []:
                    uri = item.get("folderUri") or (item.get("workspace") or {}).get("configPath") or ""
                    if uri.startswith("file:///"):
                        add(uri)
            except Exception:
                pass
        # 2. otherwise the folders mentioned in storage.json
        if (storage / "storage.json").is_file() and len(seen) < 3:
            try:
                blob = (storage / "storage.json").read_text(encoding="utf-8", errors="replace")
                for uri in re.findall(r"file:///[^\"']+", blob):
                    add(uri)
            except Exception:
                pass
    return seen[:8]


@_api(default=None)
def working_on(days: int = 7) -> dict[str, Any] | None:
    """
    What the user is working on: files edited in the last `days` days (Desktop, Documents,
    Downloads, projects), code projects open in editors and their recent Git activity.
    """
    cutoff = time.time() - max(1, int(days or 7)) * 86400
    roots = list(search_roots())
    workspaces = _recent_workspaces()
    for w in workspaces:
        p = Path(w)
        if p not in roots:
            roots.append(p)
    recent = []
    for entry in _walk(roots):
        try:
            st = entry.stat()
        except OSError:
            continue
        if st.st_mtime >= cutoff and not protected(Path(entry.path)):
            recent.append((st.st_mtime, Path(entry.path)))
    recent.sort(key=lambda r: r[0], reverse=True)
    top = recent[:15]
    repos: list[Path] = []
    for path in [Path(w) for w in workspaces] + [p for _m, p in top]:
        repo = _repo_root(path)
        if repo and repo not in repos:
            repos.append(repo)
    try:
        windows = _editor_windows()
    except Exception:
        windows = []
    folders = Counter(str(p.parent) for _m, p in recent[:200])
    out = {
        "days": int(days or 7),
        "recent_files": [{"file": str(p), "modified": datetime.fromtimestamp(m).isoformat(timespec="minutes")} for m, p in top],
        "busiest_folders": [{"folder": f, "files_changed": n} for f, n in folders.most_common(5)],
        "open_in_editors": windows[:10],
        "recent_workspaces": workspaces,
        "projects": [_git_summary(r) for r in repos[:5]],
    }
    log_action("automation", "Checked what you're working on", files=len(recent), projects=len(repos))
    return out
