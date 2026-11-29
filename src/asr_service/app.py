"""In-process local ASR & Forced Alignment engine backed by Qwen3-ASR + Qwen3-ForcedAligner."""

from __future__ import annotations

import asyncio
import gc
import os
import re
from pathlib import Path
from typing import Any

import soundfile as sf

from media_common.env import get_models_root

DEFAULT_ASR_MODEL_ID = os.environ.get("ASR_MODEL_ID", "Qwen/Qwen3-ASR-0.6B")
DEFAULT_ASR_LOCAL_DIR = os.environ.get(
    "ASR_MODEL_DIR",
    str(get_models_root() / "Qwen3-ASR-0.6B"),
)
DEFAULT_ALIGNER_MODEL_ID = os.environ.get("ALIGNER_MODEL_ID", "Qwen/Qwen3-ForcedAligner-0.6B")
DEFAULT_ALIGNER_LOCAL_DIR = os.environ.get(
    "ALIGNER_MODEL_DIR",
    str(get_models_root() / "Qwen3-ForcedAligner-0.6B"),
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _detect_language(text: str) -> str:
    if _CJK_RE.search(text):
        return "Chinese"
    return "English"


def _audio_duration_ms(audio_path: Path) -> int:
    try:
        info = sf.info(str(audio_path))
        return max(0, round(info.duration * 1000))
    except Exception:
        return 0


class ASREngine:
    """Lazy-loading local Qwen3-ASR & ForcedAligner engine with explicit GPU VRAM unload."""

    def __init__(self) -> None:
        self._asr_model: Any = None
        self._aligner_model: Any = None
        self._device: str = "cpu"
        self._gpu_name: str | None = None
        self._lock = asyncio.Lock()

    def _resolve_dir(self, local_dir: str, model_id: str) -> str:
        p = Path(local_dir)
        if p.exists() and any(p.iterdir()):
            return str(p)
        return model_id

    def _pick_device(self) -> tuple[str, Any]:
        import torch

        if torch.cuda.is_available():
            self._device = "cuda:0"
            self._gpu_name = torch.cuda.get_device_name(0)
            return "cuda:0", torch.bfloat16
        self._device = "cpu"
        self._gpu_name = None
        return "cpu", torch.float32

    def _ensure_asr_loaded_sync(self) -> None:
        if self._asr_model is not None:
            return
        from qwen_asr import Qwen3ASRModel

        device, dtype = self._pick_device()
        src = self._resolve_dir(DEFAULT_ASR_LOCAL_DIR, DEFAULT_ASR_MODEL_ID)
        kwargs: dict[str, Any] = {"dtype": dtype, "device_map": device}
        if device.startswith("cuda"):
            kwargs["attn_implementation"] = "sdpa"
        self._asr_model = Qwen3ASRModel.from_pretrained(src, **kwargs)

    def _ensure_aligner_loaded_sync(self) -> None:
        if self._aligner_model is not None:
            return
        from qwen_asr import Qwen3ForcedAligner

        device, dtype = self._pick_device()
        src = self._resolve_dir(DEFAULT_ALIGNER_LOCAL_DIR, DEFAULT_ALIGNER_MODEL_ID)
        kwargs: dict[str, Any] = {"dtype": dtype, "device_map": device}
        if device.startswith("cuda"):
            kwargs["attn_implementation"] = "sdpa"
        self._aligner_model = Qwen3ForcedAligner.from_pretrained(src, **kwargs)

    def transcribe_sync(self, audio_path: Path, language: str | None = None) -> dict[str, Any]:
        self._ensure_asr_loaded_sync()
        results = self._asr_model.transcribe(audio=str(audio_path), language=language)
        first = results[0] if results else None
        text = str(getattr(first, "text", "") or "").strip()
        lang = str(getattr(first, "language", "") or language or "")
        return {
            "text": text,
            "language": lang,
            "duration_ms": _audio_duration_ms(audio_path),
        }

    def align_sync(self, audio_path: Path, text: str, language: str | None = None) -> dict[str, Any]:
        self._ensure_aligner_loaded_sync()
        lang = language or _detect_language(text)
        dur_ms = _audio_duration_ms(audio_path)
        results = self._aligner_model.align(audio=str(audio_path), text=text, language=lang)
        raw_items = results[0] if results else []
        words: list[dict[str, Any]] = []
        last_end = 0
        aligned_count = 0

        for item in raw_items:
            w_text = str(getattr(item, "text", "") or "").strip()
            if not w_text:
                continue
            s_sec = getattr(item, "start_time", None)
            e_sec = getattr(item, "end_time", None)
            if s_sec is None or e_sec is None:
                words.append({"word": w_text, "start_ms": 0, "end_ms": 0, "confidence": 0.0, "aligned": False})
                continue

            s_ms = max(last_end, round(float(s_sec) * 1000))
            e_ms = round(float(e_sec) * 1000)
            if dur_ms > 0:
                s_ms = min(s_ms, dur_ms)
                e_ms = min(e_ms, dur_ms)
            if e_ms <= s_ms:
                e_ms = min(dur_ms, s_ms + 20) if dur_ms > 0 else s_ms + 20

            is_valid = e_ms > s_ms
            if is_valid:
                aligned_count += 1
                last_end = e_ms
            words.append(
                {
                    "word": w_text,
                    "start_ms": s_ms if is_valid else 0,
                    "end_ms": e_ms if is_valid else 0,
                    "confidence": 0.95 if is_valid else 0.0,
                    "aligned": is_valid,
                }
            )

        if not words or aligned_count == 0:
            status = "FAILED"
        elif aligned_count == len(words):
            status = "FULL"
        else:
            status = "PARTIAL"

        return {
            "alignment_status": status,
            "language": lang,
            "duration_ms": dur_ms,
            "words": words,
        }

    async def transcribe(self, audio_path: Path, language: str | None = None) -> dict[str, Any]:
        async with self._lock:
            return await asyncio.to_thread(self.transcribe_sync, audio_path, language)

    async def align(self, audio_path: Path, text: str, language: str | None = None) -> dict[str, Any]:
        async with self._lock:
            return await asyncio.to_thread(self.align_sync, audio_path, text, language)

    def unload(self) -> None:
        """Release ASR and ForcedAligner GPU VRAM immediately after Stage 3 finishes."""
        changed = False
        if self._asr_model is not None:
            self._asr_model = None
            changed = True
        if self._aligner_model is not None:
            self._aligner_model = None
            changed = True
        if changed:
            gc.collect()
            try:
                import torch

                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass

    def health_info(self) -> dict[str, Any]:
        cuda_ok = False
        gpu_name = self._gpu_name
        try:
            import torch

            cuda_ok = torch.cuda.is_available()
            if cuda_ok and not gpu_name:
                gpu_name = torch.cuda.get_device_name(0)
        except Exception:
            pass
        asr_local = Path(DEFAULT_ASR_LOCAL_DIR)
        aligner_local = Path(DEFAULT_ALIGNER_LOCAL_DIR)
        asr_ready = asr_local.exists() and any(asr_local.iterdir())
        aligner_ready = aligner_local.exists() and any(aligner_local.iterdir())
        return {
            "status": "ok" if (asr_ready and aligner_ready) else "missing_weights",
            "asr_model_id": DEFAULT_ASR_MODEL_ID,
            "asr_local_ready": asr_ready,
            "aligner_model_id": DEFAULT_ALIGNER_MODEL_ID,
            "aligner_local_ready": aligner_ready,
            "device": self._device if (self._asr_model or self._aligner_model) else ("cuda:0" if cuda_ok else "cpu"),
            "cuda_available": cuda_ok,
            "gpu_name": gpu_name,
        }


engine = ASREngine()
