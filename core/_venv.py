"""
core/_venv.py — always run JARVIS with the project's own Python (.venv).

All of JARVIS's libraries are installed in D:\\J.A.R.V.I.S\\.venv. Typing
`python main.py` in a terminal where the venv isn't activated uses the
system Python instead and fails with "No module named 'loguru'".

ensure_project_venv() detects that and transparently re-runs the same
command with .venv's python, so `python main.py` and `python scripts\\...`
work from any terminal. It does nothing when:
  * already running inside the project .venv
  * there is no .venv (e.g. the Railway cloud deployment)
  * Python is interactive or run with -c (no script file to re-run)
Only the standard library is used here, so it works before anything is installed.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

_FLAG = "JARVIS_VENV_REEXEC"


def ensure_project_venv() -> None:
    """Re-run the current script with the project venv's python if we're on a different interpreter."""
    root = Path(__file__).resolve().parent.parent
    venv = root / ".venv"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.exists() or os.environ.get(_FLAG):
        return
    try:
        if Path(sys.prefix).resolve() == venv.resolve():
            return
    except OSError:
        return
    script = sys.argv[0] if sys.argv else ""
    if not script or not Path(script).is_file():
        return
    os.environ[_FLAG] = "1"
    print("[JARVIS] Switching to the project's Python environment (.venv)...", flush=True)
    # Ctrl+C reaches the child directly (same console); the parent just waits for it.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    code = subprocess.call([str(python), script, *sys.argv[1:]])
    raise SystemExit(code)
