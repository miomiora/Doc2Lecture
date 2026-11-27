"""FastAPI local TTS service backed by Qwen3-TTS (ModelScope, GPU/CPU).

Port: 8016 (default)
Endpoints:
  GET  /health
  GET  /voices
  POST /tts/warmup
  POST /tts/synthesize
  POST /v1/audio/speech
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
import uvicorn
from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field

from media_common.env import get_models_root, get_repo_root

DEFAULT_TTS_MODEL_ID = os.environ.get("TTS_MODEL_ID", "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice")
DEFAULT_TTS_LOCAL_DIR = os.environ.get(
    "TTS_MODEL_DIR",
    str(get_models_root() / "Qwen3-TTS-12Hz-1.7B-CustomVoice"),
)
DEFAULT_TTS_PORT = int(os.environ.get("TTS_PORT", "8016"))
DEFAULT_TTS_HOST = os.environ.get("TTS_HOST", "127.0.0.1")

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
    # Sort longest first to avoid partial replacement
    for src in sorted(terms.keys(), key=len, reverse=True):
        dst = terms[src]
        if src == dst:
            continue
        if src.isascii() and src.replace("-", "").isalnum():
            result = re.sub(rf"(?<![A-Za-z0-9]){re.escape(src)}(?![A-Za-z0-9])", dst, result)
        else:
            result = result.replace(src, dst)
    return result


class _TTSEngine:
    def __init__(self) -> None:
        self._model: Any = None
        self._device: str = "cpu"
        self._gpu_name: str | None = None
        self._supported_speakers: list[str] = []
        self._supported_languages: list[str] = []
        self._lock = asyncio.Lock()
        self._load_error: str | None = None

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
        # Use SDPA on modern PyTorch (no external flash-attn wheel needed on Windows Blackwell)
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
        self._load_error = None

    def _match_speaker(self, requested: str) -> str:
        if not self._supported_speakers:
            return requested
        lower_map = {s.lower(): s for s in self._supported_speakers}
        if requested.lower() in lower_map:
            return lower_map[requested.lower()]
        # Fallback to first Chinese-friendly speaker or first available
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

    async def warmup(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._ensure_loaded_sync)

    async def synthesize(
        self,
        text: str,
        voice_id: str = "teacher_01",
        language: str | None = None,
        instruct: str | None = None,
        apply_pronunciation_dict: bool = True,
    ) -> tuple[np.ndarray, int]:
        async with self._lock:
            return await asyncio.to_thread(
                self._synthesize_sync,
                text,
                voice_id,
                language,
                instruct,
                apply_pronunciation_dict,
            )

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
        local_exists = Path(DEFAULT_TTS_LOCAL_DIR).exists() and any(Path(DEFAULT_TTS_LOCAL_DIR).iterdir()) if Path(DEFAULT_TTS_LOCAL_DIR).exists() else False
        return {
            "status": "ok",
            "service": "tts-service",
            "model_id": DEFAULT_TTS_MODEL_ID,
            "local_model_dir": DEFAULT_TTS_LOCAL_DIR,
            "local_model_ready": local_exists,
            "model_loaded": self._model is not None,
            "device": self._device if self._model is not None else ("cuda:0" if cuda_ok else "cpu"),
            "cuda_available": cuda_ok,
            "gpu_name": gpu_name,
            "voice_aliases": list(VOICE_ALIASES.keys()),
            "supported_speakers": self._supported_speakers,
            "load_error": self._load_error,
        }


engine = _TTSEngine()
app = FastAPI(title="Doc2Lecture Local Qwen3-TTS Service", version="1.0.0")


class SynthesizeRequest(BaseModel):
    text: str = Field(..., min_length=1)
    voice_id: str = "teacher_01"
    language: str | None = None
    instruct: str | None = None
    apply_pronunciation_dict: bool = True
    output_path: str | None = None


class OpenAISpeechRequest(BaseModel):
    model: str = "qwen3-tts"
    input: str = Field(..., min_length=1)
    voice: str = "teacher_01"
    instruct: str | None = None
    response_format: str = "wav"


@app.on_event("startup")
async def _startup() -> None:
    if os.environ.get("TTS_PRELOAD", "0") == "1":
        try:
            await engine.warmup()
        except Exception as exc:
            engine._load_error = str(exc)


@app.get("/health")
async def health() -> dict[str, Any]:
    return engine.health_info()


@app.get("/voices")
async def list_voices() -> dict[str, Any]:
    return {
        "aliases": VOICE_ALIASES,
        "supported_speakers": engine._supported_speakers,
        "supported_languages": engine._supported_languages,
    }


@app.post("/tts/warmup")
async def warmup() -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        await engine.warmup()
    except Exception as exc:
        engine._load_error = str(exc)
        raise HTTPException(status_code=500, detail=f"Failed to load Qwen3-TTS model: {exc}") from exc
    return {"status": "ready", "elapsed_s": round(time.perf_counter() - t0, 2), **engine.health_info()}


@app.post("/tts/synthesize")
async def synthesize(req: SynthesizeRequest) -> Any:
    t0 = time.perf_counter()
    try:
        audio_np, sr = await engine.synthesize(
            text=req.text,
            voice_id=req.voice_id,
            language=req.language,
            instruct=req.instruct,
            apply_pronunciation_dict=req.apply_pronunciation_dict,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"TTS synthesis failed: {exc}") from exc

    duration_ms = round(len(audio_np) / max(sr, 1) * 1000)
    elapsed_ms = round((time.perf_counter() - t0) * 1000)

    if req.output_path:
        out_p = Path(req.output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(out_p), audio_np, sr, subtype="PCM_16")
        return {
            "status": "ok",
            "output_path": str(out_p),
            "sample_rate": sr,
            "duration_ms": duration_ms,
            "elapsed_ms": elapsed_ms,
        }

    buf = io.BytesIO()
    sf.write(buf, audio_np, sr, format="WAV", subtype="PCM_16")
    return Response(
        content=buf.getvalue(),
        media_type="audio/wav",
        headers={
            "X-Sample-Rate": str(sr),
            "X-Duration-Ms": str(duration_ms),
            "X-Elapsed-Ms": str(elapsed_ms),
        },
    )


@app.post("/v1/audio/speech")
async def openai_speech(req: OpenAISpeechRequest) -> Response:
    try:
        audio_np, sr = await engine.synthesize(
            text=req.input,
            voice_id=req.voice,
            instruct=req.instruct,
            apply_pronunciation_dict=True,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"TTS synthesis failed: {exc}") from exc
    buf = io.BytesIO()
    sf.write(buf, audio_np, sr, format="WAV", subtype="PCM_16")
    return Response(content=buf.getvalue(), media_type="audio/wav")


def main() -> None:
    uvicorn.run(app, host=DEFAULT_TTS_HOST, port=DEFAULT_TTS_PORT, log_level="info")


if __name__ == "__main__":
    main()
