"""
core — the heart of JARVIS.

Contains the configuration loader, logging, the event bus that connects every
interface, short/long-term memory, prompt-context building, and the brain
(Groq LLM handler). Interfaces (web UI, Discord, voice) only talk to `Brain`;
they never call Groq or ChromaDB directly.
"""

from core._venv import ensure_project_venv as _ensure_project_venv

_ensure_project_venv()  # re-run with .venv's python if started with the system python


def _dpi_aware() -> None:
    """Screen captures and mouse clicks must use the same pixels, even with Windows display scaling."""
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor aware
    except Exception:
        try:
            import ctypes

            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass  # not Windows, or already set


_dpi_aware()


def _onnxruntime_first() -> None:
    """
    Load Python's onnxruntime before ANY Windows component that loads Windows' own onnxruntime.dll
    (Windows OCR, the media controls reader...). Whichever loads second crashes the whole process
    with an access violation (reproduced twice: OCR then ChromaDB, and media state then OCR).
    """
    try:
        import onnxruntime  # noqa: F401
    except Exception:  # not installed (the cloud): nothing to clash with
        pass


_onnxruntime_first()
