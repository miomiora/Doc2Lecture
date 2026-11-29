"""In-process local TTS engine backed by Qwen3-TTS (GPU/CPU, zero HTTP server)."""

from __future__ import annotations

import asyncio
import gc
import json
import os
import re
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from media_common.env import get_models_root, get_repo_root

DEFAULT_TTS_MODEL_ID = os.environ.get("TTS_MODEL_ID", "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice")
DEFAULT_TTS_LOCAL_DIR = os.environ.get(
    "TTS_MODEL_DIR",
    str(get_models_root() / "Qwen3-TTS-12Hz-1.7B-CustomVoice"),
)

# Voice alias mapping to Qwen3-TTS CustomVoice preset speakers
VOICE_ALIASES: dict[str, dict[str, str]] = {
    "teacher_01": {
        "speaker": "Serena",
        "instruct": "用专业课程讲师的口吻，吐字清晰、语速适中、自然沉稳地讲解",
    },
    "teacher_female": {
        "speaker": "Vivian",
        "instruct": "用亲切清晰的教学讲师语气自然流畅地讲解",
    },
    "teacher_male": {
        "speaker": "Uncle_Fu",
        "instruct": "用沉稳大气、节奏清晰的资深技术讲师语气讲解",
    },
    "teacher_young_male": {
        "speaker": "Dylan",
        "instruct": "用清晰自然、富有条理的技术分享语气讲解",
    },
    "narrator_en": {
        "speaker": "Ryan",
        "instruct": "Speak clearly and calmly like a technical course instructor.",
    },
}

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _detect_language(text: str) -> str:
    if _CJK_RE.search(text):
        return "Chinese"
    return "English"


def _load_pronunciation_dict() -> dict[str, str]:
    pdict_path = get_repo_root() / "configs" / "pronunciation_dict.json"
    if not pdict_path.exists():
        return {}
    try:
        data = json.loads(pdict_path.read_text(encoding="utf-8"))
        terms = data.get("terms", {})
        return {str(k): str(v) for k, v in terms.items() if k and v}
    except Exception:
        return {}


def _apply_pronunciation(text: str, terms: dict[str, str]) -> str:
    if not terms:
        return text
    result = text
    for src in sorted(terms.keys(), key=len, reverse=True):
        dst = terms[src]
        if src == dst:
            continue
        if src.isascii() and src.replace("-", "").isalnum():
            result = re.sub(rf"(?<![A-Za-z0-9]){re.escape(src)}(?![A-Za-z0-9])", dst, result)
        else:
            result = result.replace(src, dst)
    return result


class TTSEngine:
    """Lazy-loading local Qwen3-TTS engine with explicit GPU VRAM unload."""

    def __init__(self) -> None:
        self._model: Any = None
        self._device: str = "cpu"
        self._gpu_name: str | None = None
        self._supported_speakers: list[str] = []
        self._supported_languages: list[str] = []
        self._lock = asyncio.Lock()

    def _resolve_model_source(self) -> str:
        local = Path(DEFAULT_TTS_LOCAL_DIR)
        if local.exists() and any(local.iterdir()):
            return str(local)
        return DEFAULT_TTS_MODEL_ID

    def _ensure_loaded_sync(self) -> None:
        if self._model is not None:
            return
        import torch
        from qwen_tts import Qwen3TTSModel

        if torch.cuda.is_available():
            self._device = "cuda:0"
            self._gpu_name = torch.cuda.get_device_name(0)
            dtype = torch.bfloat16
        else:
            self._device = "cpu"
            self._gpu_name = None
            dtype = torch.float32

        src = self._resolve_model_source()
        kwargs: dict[str, Any] = {
            "device_map": self._device,
            "dtype": dtype,
        }
        if self._device.startswith("cuda"):
            kwargs["attn_implementation"] = "sdpa"

        self._model = Qwen3TTSModel.from_pretrained(src, **kwargs)
        try:
            self._supported_speakers = list(self._model.get_supported_speakers() or [])
        except Exception:
            self._supported_speakers = []
        try:
            self._supported_languages = list(self._model.get_supported_languages() or [])
        except Exception:
            self._supported_languages = []

    def _match_speaker(self, requested: str) -> str:
        if not self._supported_speakers:
            return requested
        lower_map = {s.lower(): s for s in self._supported_speakers}
        if requested.lower() in lower_map:
            return lower_map[requested.lower()]
        for fallback in ("serena", "vivian", "uncle_fu", "ryan"):
            if fallback in lower_map:
                return lower_map[fallback]
        return self._supported_speakers[0]

    def _synthesize_sync(
        self,
        text: str,
        voice_id: str,
        language: str | None,
        instruct: str | None,
        apply_pronunciation_dict: bool,
    ) -> tuple[np.ndarray, int]:
        self._ensure_loaded_sync()
        alias = VOICE_ALIASES.get(voice_id)
        speaker_name = alias["speaker"] if alias else voice_id
        effective_instruct = instruct if instruct is not None else (alias["instruct"] if alias else "")

        speaker = self._match_speaker(speaker_name)
        lang = language or _detect_language(text)
        if self._supported_languages:
            lang_map = {l.lower(): l for l in self._supported_languages}
            lang = lang_map.get(lang.lower(), lang_map.get("auto", self._supported_languages[0]))

        synth_text = _apply_pronunciation(text, _load_pronunciation_dict()) if apply_pronunciation_dict else text
        synth_text = synth_text.strip()
        if not synth_text:
            raise ValueError("Input text is empty after stripping.")

        gen_kwargs: dict[str, Any] = {
            "text": synth_text,
            "language": lang,
            "speaker": speaker,
        }
        if effective_instruct:
            gen_kwargs["instruct"] = effective_instruct

        wavs, sr = self._model.generate_custom_voice(**gen_kwargs)
        audio = wavs[0] if isinstance(wavs, (list, tuple)) else wavs
        audio_np = np.asarray(audio, dtype=np.float32)
        if audio_np.ndim > 1:
            audio_np = audio_np.squeeze()
        return audio_np, int(sr)

    def synthesize_to_file_sync(
        self,
        text: str,
        output_path: Path,
        voice_id: str = "teacher_01",
        language: str | None = None,
        instruct: str | None = None,
        apply_pronunciation_dict: bool = True,
    ) -> int:
        audio_np, sr = self._synthesize_sync(
            text=text,
            voice_id=voice_id,
            language=language,
            instruct=instruct,
            apply_pronunciation_dict=apply_pronunciation_dict,
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(output_path), audio_np, sr, subtype="PCM_16")
        return round(len(audio_np) / max(sr, 1) * 1000)

    async def synthesize_to_file(
        self,
        text: str,
        output_path: Path,
        voice_id: str = "teacher_01",
        language: str | None = None,
        instruct: str | None = None,
        apply_pronunciation_dict: bool = True,
    ) -> int:
        async with self._lock:
            return await asyncio.to_thread(
                self.synthesize_to_file_sync,
                text,
                output_path,
                voice_id,
                language,
                instruct,
                apply_pronunciation_dict,
            )

    def unload(self) -> None:
        """Release model weights and clear CUDA VRAM immediately after audio synthesis."""
        if self._model is not None:
            self._model = None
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
        local_dir = Path(DEFAULT_TTS_LOCAL_DIR)
        local_ready = local_dir.exists() and any(local_dir.iterdir())
        return {
            "status": "ok" if local_ready else "missing_weights",
            "model_id": DEFAULT_TTS_MODEL_ID,
            "local_model_dir": str(local_dir),
            "local_model_ready": local_ready,
            "model_loaded": self._model is not None,
            "device": self._device if self._model is not None else ("cuda:0" if cuda_ok else "cpu"),
            "cuda_available": cuda_ok,
            "gpu_name": gpu_name,
        }


engine = TTSEngine()
