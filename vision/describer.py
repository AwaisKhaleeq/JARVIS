"""
vision/describer.py — local scene description and visual Q&A with moondream2.

moondream2 (vision.describer_model, default vikhyatk/moondream2) is a small
vision-language model run through HuggingFace transformers entirely on this
machine. It is downloaded once (~3.7 GB) into <paths.models_dir>/huggingface
and loaded lazily the first time it is needed — never at JARVIS startup.

Security: the model ships its own Python code (trust_remote_code=True), so
the exact revision is pinned with vision.describer_revision. Change it only
to a revision you trust.

Hardware: no CUDA GPU -> runs on the CPU with vision.torch_threads threads in
vision.describer_dtype (bfloat16 by default: ~4 GB RAM instead of ~8 GB for
float32). Expect several seconds to a minute per answer on a laptop CPU, so
JARVIS calls this on demand (and only optionally in the background).

All calls are serialised (one inference at a time). Load or inference
failures are logged, the describer is disabled for the session, and empty
strings are returned — JARVIS never crashes because of the model.
"""

from __future__ import annotations

import gc
import importlib.util
import threading
import time
from typing import Any

import numpy as np
from loguru import logger

from core.logger import log_action
from vision import CFG

_model: Any = None
_tokenizer: Any = None
_device = "cpu"
_load_lock = threading.Lock()
_infer_lock = threading.Lock()
_load_error: str | None = None
_announced = False
_loading = threading.Event()
DEFAULT_PROMPT = "Describe what is on this screen briefly."


def is_installed() -> bool:
    """True if torch and transformers can be imported (no model is loaded)."""
    return importlib.util.find_spec("torch") is not None and importlib.util.find_spec("transformers") is not None


def is_model_loaded() -> bool:
    """True if moondream2 is currently in memory."""
    return _model is not None


def is_loading() -> bool:
    """True while load_model() is running (first load can take minutes because of the download)."""
    return _loading.is_set()


def load_error() -> str | None:
    """Why the describer is unavailable this session (None if fine / not tried yet)."""
    return _load_error


def _dtype(torch: Any, device: str) -> Any:
    """torch dtype from vision.describer_dtype (float16 on CUDA when bfloat16 isn't supported)."""
    name = str(CFG.get("describer_dtype", "bfloat16")).lower()
    dtype = {"bfloat16": torch.bfloat16, "float16": torch.float16, "float32": torch.float32}.get(name, torch.bfloat16)
    if device == "cpu" and dtype == torch.float16:
        return torch.bfloat16  # float16 matmuls are not supported well on CPU
    if device == "cuda" and dtype == torch.bfloat16 and not torch.cuda.is_bf16_supported():
        return torch.float16
    return dtype


def load_model() -> tuple[Any, Any]:
    """
    Download (first time) and load moondream2; return (model, tokenizer).

    Loads only once per session (thread-safe). Uses CUDA if available, else CPU.
    Prints a one-time "Loading vision model..." message. On failure the
    describer is disabled for the session and (None, None) is returned.
    """
    global _model, _tokenizer, _device, _load_error, _announced
    if _model is not None:
        return _model, _tokenizer
    if _load_error:
        return None, None
    with _load_lock:
        if _model is not None:
            return _model, _tokenizer
        if _load_error:
            return None, None
        _loading.set()
        started = time.monotonic()
        try:
            if not _announced:
                _announced = True
                print(f"[{CFG.config.get('jarvis.name')}] {CFG.config.message('vision_loading_model')}", flush=True)
            import torch
            from transformers import AutoModelForCausalLM, AutoTokenizer

            torch.set_num_threads(max(1, int(CFG.get("torch_threads", 2))))
            _device = "cuda" if torch.cuda.is_available() else "cpu"
            name = str(CFG.require("describer_model"))
            revision = str(CFG.get("describer_revision") or "main")
            cache_dir = CFG.config.path("paths.models_dir") / "huggingface"
            cache_dir.mkdir(parents=True, exist_ok=True)
            dtype = _dtype(torch, _device)
            logger.info("Loading {}@{} on {} ({})...", name, revision, _device, str(dtype).replace("torch.", ""))
            import transformers

            # transformers >= 4.56 renamed torch_dtype -> dtype (5.x warns about the old name).
            major_minor = tuple(int(p) for p in transformers.__version__.split(".")[:2])
            dtype_kwarg = {"dtype": dtype} if major_minor >= (4, 56) else {"torch_dtype": dtype}
            model = AutoModelForCausalLM.from_pretrained(
                name, revision=revision, trust_remote_code=True, cache_dir=str(cache_dir),
                low_cpu_mem_usage=True, **dtype_kwarg,
            )
            model = model.to(_device)
            model.eval()
            tokenizer = None
            if not hasattr(model, "query"):  # older moondream2 revisions need the tokenizer
                tokenizer = AutoTokenizer.from_pretrained(name, revision=revision, cache_dir=str(cache_dir))
            _model, _tokenizer = model, tokenizer
            seconds = round(time.monotonic() - started, 1)
            logger.info("Vision model ready in {}s", seconds)
            log_action("vision", "Describer model loaded", model=name, device=_device, seconds=seconds)
            return _model, _tokenizer
        except Exception as exc:
            _load_error = f"{type(exc).__name__}: {exc}"
            logger.error("Describer disabled for this session — moondream2 failed to load: {}", _load_error)
            return None, None
        finally:
            _loading.clear()


def load_model_in_background() -> None:
    """Start load_model() in a daemon thread (used so a tool call never waits for a download)."""
    if _model is None and not _loading.is_set() and not _load_error:
        threading.Thread(target=load_model, name="jarvis-vision-model-load", daemon=True).start()


def unload_model() -> None:
    """Free moondream2 from memory (it reloads lazily when next needed)."""
    global _model, _tokenizer
    with _load_lock, _infer_lock:
        if _model is None:
            return
        _model, _tokenizer = None, None
        gc.collect()
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
    log_action("vision", "Describer model unloaded")


def _to_image(frame: np.ndarray) -> Any:
    """
    BGR numpy frame -> RGB PIL image for moondream2.

    Resized to vision.describer_image_width (keeping the aspect ratio) when set —
    moondream2 tiles larger images into more 378-px crops, and each crop is a
    full vision-encoder pass, so width is the main speed knob on a CPU.
    Falls back to vision.scale_factor.
    """
    from PIL import Image

    from vision.capture import resize_frame

    width = int(CFG.get("describer_image_width") or 0)
    factor = (width / frame.shape[1]) if width and frame.shape[1] > width else float(CFG.get("scale_factor", 0.5))
    small = resize_frame(frame, min(1.0, factor))
    return Image.fromarray(np.ascontiguousarray(small[:, :, ::-1]))


def _ask(frame: np.ndarray, question: str) -> str:
    """Run one moondream2 query (both the new and the legacy API). '' on any failure."""
    global _load_error
    if frame is None:
        return ""
    model, tokenizer = load_model()
    if model is None:
        return ""
    max_tokens = int(CFG.get("describer_max_tokens", 128))
    try:
        import torch

        image = _to_image(frame)
        started = time.monotonic()
        with _infer_lock, torch.inference_mode():
            # On-demand descriptions may use more threads than background OCR (torch threads are process-wide).
            torch.set_num_threads(max(1, int(CFG.get("describer_threads", CFG.get("torch_threads", 2)))))
            if hasattr(model, "query"):  # moondream2 2025 revisions
                # "variant": None is required: the 2025-06-21 code reads settings["variant"]
                # unguarded in encode_image (KeyError otherwise); None means "no LoRA variant".
                result = model.query(image, question, settings={"max_tokens": max_tokens, "variant": None})
                answer = result.get("answer", "") if isinstance(result, dict) else str(result)
            else:  # 2024 revisions
                encoded = model.encode_image(image)
                answer = model.answer_question(encoded, question, tokenizer, max_new_tokens=max_tokens)
        torch.set_num_threads(max(1, int(CFG.get("torch_threads", 2))))  # back to the background budget
        if not isinstance(answer, str):  # streaming generators in some revisions
            answer = "".join(answer)
        logger.debug("moondream2 answered in {:.1f}s", time.monotonic() - started)
        return " ".join(answer.split()).strip()
    except RuntimeError as exc:
        # CUDA out-of-memory or similar: disable rather than fail every call.
        if "out of memory" in str(exc).lower():
            _load_error = f"Out of memory: {exc}"
            logger.error("Describer disabled — out of memory: {}", exc)
            unload_model()
        else:
            logger.error("Describer inference failed: {}", exc)
        return ""
    except Exception as exc:
        logger.error("Describer inference failed: {}", exc)
        return ""


def describe_screen(frame: np.ndarray | None = None, prompt: str = DEFAULT_PROMPT) -> str:
    """
    Describe what is on the screen.

    Parameters:
        frame:  BGR array (default: the latest/a fresh capture).
        prompt: instruction for the model (default "Describe what is on this screen briefly.").

    Returns: a short description, or "" if the describer is unavailable.
    """
    if frame is None:
        from vision.capture import fresh_frame

        frame = fresh_frame()
    return _ask(frame, prompt)


def answer_question(frame: np.ndarray | None, question: str) -> str:
    """
    Ask moondream2 a question about the screen ("Is there an error dialog?", "Which app is open?").

    Parameters:
        frame:    BGR array (None = the latest/a fresh capture).
        question: the question.

    Returns: the model's answer, or "" if unavailable.
    """
    if frame is None:
        from vision.capture import fresh_frame

        frame = fresh_frame()
    return _ask(frame, str(question))
