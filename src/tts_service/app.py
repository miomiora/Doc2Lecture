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
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?;；\n])")


def _split_tts_chunks(text: str, max_chars: int = 120) -> list[str]:
    """Split a long paragraph into uniform sentence-aligned chunks for faster batched GPU TTS."""
    clean = text.strip()
    if len(clean) <= max_chars:
        return [clean] if clean else []

    raw_sents = [s.strip() for s in _SENTENCE_SPLIT_RE.split(clean) if s.strip()]
    if not raw_sents:
        return [clean]

    chunks: list[str] = []
    buf = ""
    for sent in raw_sents:
        if len(sent) > max_chars:
            if buf:
                chunks.append(buf)
                buf = ""
            # Soft-split very long sentence on commas/colons
            sub_parts = [p.strip() for p in re.split(r"(?<=[，,、：:])", sent) if p.strip()]
            sub_buf = ""
            for sp in sub_parts:
                if sub_buf and len(sub_buf) + len(sp) > max_chars:
                    chunks.append(sub_buf)
                    sub_buf = sp
                else:
                    sub_buf += sp
            if sub_buf:
                chunks.append(sub_buf)
            continue

        if buf and len(buf) + len(sent) > max_chars:
            chunks.append(buf)
            buf = sent
        else:
            buf += sent
    if buf:
        chunks.append(buf)
    return chunks or [clean]


def _default_tts_batch_size() -> int:
    raw = os.environ.get("D2L_TTS_BATCH_SIZE", "6").strip()
    try:
        return max(1, min(16, int(raw)))
    except ValueError:
        return 6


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
        res = self.synthesize_batch_sync(
            items=[(text, output_path)],
            voice_id=voice_id,
            language=language,
            instruct=instruct,
            apply_pronunciation_dict=apply_pronunciation_dict,
        )
        return res[output_path]

    def _generate_chunk_batch_with_oom_fallback(
        self,
        texts: list[str],
        langs: list[str],
        speakers: list[str],
        instructs: list[str],
    ) -> tuple[list[np.ndarray], int]:
        """Run batched generate_custom_voice with automatic half-batch fallback on CUDA OOM."""
        if not texts:
            return [], 24000
        try:
            gen_kwargs: dict[str, Any] = {
                "text": texts if len(texts) > 1 else texts[0],
                "language": langs if len(texts) > 1 else langs[0],
                "speaker": speakers if len(texts) > 1 else speakers[0],
            }
            if any(instructs):
                gen_kwargs["instruct"] = instructs if len(texts) > 1 else instructs[0]

            wavs, sr = self._model.generate_custom_voice(**gen_kwargs)
            if isinstance(wavs, (list, tuple)):
                arrs = [np.asarray(w, dtype=np.float32).squeeze() for w in wavs]
            else:
                arrs = [np.asarray(wavs, dtype=np.float32).squeeze()]
            return arrs, int(sr)
        except RuntimeError as exc:
            if len(texts) > 1 and "out of memory" in str(exc).lower():
                try:
                    import torch

                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                except Exception:
                    pass
                mid = max(1, len(texts) // 2)
                left_arrs, sr = self._generate_chunk_batch_with_oom_fallback(
                    texts[:mid], langs[:mid], speakers[:mid], instructs[:mid]
                )
                right_arrs, _ = self._generate_chunk_batch_with_oom_fallback(
                    texts[mid:], langs[mid:], speakers[mid:], instructs[mid:]
                )
                return left_arrs + right_arrs, sr
            raise

    def synthesize_batch_sync(
        self,
        items: list[tuple[str, Path]],
        voice_id: str = "teacher_01",
        language: str | None = None,
        instruct: str | None = None,
        apply_pronunciation_dict: bool = True,
        batch_size: int | None = None,
        max_chunk_chars: int = 120,
    ) -> dict[Path, int]:
        """Batch-synthesize multiple paragraphs using sentence chunking + length-sorted GPU batching."""
        if not items:
            return {}

        self._ensure_loaded_sync()
        alias = VOICE_ALIASES.get(voice_id)
        speaker_name = alias["speaker"] if alias else voice_id
        effective_instruct = instruct if instruct is not None else (alias["instruct"] if alias else "")
        speaker = self._match_speaker(speaker_name)
        pdict = _load_pronunciation_dict() if apply_pronunciation_dict else {}

        # Prepare sentence-aligned chunks per paragraph so batches have uniform short length
        # Each entry: (para_idx, chunk_idx, chunk_text, lang)
        chunk_jobs: list[tuple[int, int, str, str]] = []
        para_chunk_counts: list[int] = []
        for p_idx, (raw_text, _) in enumerate(items):
            synth_text = _apply_pronunciation(raw_text, pdict) if pdict else raw_text
            synth_text = synth_text.strip()
            if not synth_text:
                raise ValueError("Input text is empty after stripping.")

            lang = language or _detect_language(synth_text)
            if self._supported_languages:
                lang_map = {l.lower(): l for l in self._supported_languages}
                lang = lang_map.get(lang.lower(), lang_map.get("auto", self._supported_languages[0]))

            chunks = _split_tts_chunks(synth_text, max_chars=max_chunk_chars)
            para_chunk_counts.append(len(chunks))
            for c_idx, c_text in enumerate(chunks):
                chunk_jobs.append((p_idx, c_idx, c_text, lang))

        # Sort chunks by length before batching to minimize GPU sequence padding overhead
        indexed_jobs = sorted(enumerate(chunk_jobs), key=lambda pair: len(pair[1][2]))
        eff_batch = max(1, batch_size or _default_tts_batch_size())
        if self._device == "cpu":
            eff_batch = 1

        chunk_audio: dict[tuple[int, int], np.ndarray] = {}
        sample_rate = 24000

        for start in range(0, len(indexed_jobs), eff_batch):
            batch = indexed_jobs[start : start + eff_batch]
            b_texts = [job[2] for _, job in batch]
            b_langs = [job[3] for _, job in batch]
            b_speakers = [speaker] * len(batch)
            b_instructs = [effective_instruct] * len(batch)
            wavs, sr = self._generate_chunk_batch_with_oom_fallback(
                b_texts, b_langs, b_speakers, b_instructs
            )
            sample_rate = sr
            for (_, job), arr in zip(batch, wavs):
                chunk_audio[(job[0], job[1])] = arr

        # Reassemble each paragraph's chunks in original order with a natural 140ms inter-sentence breath
        gap_samples = round(sample_rate * 0.14)
        silence = np.zeros(gap_samples, dtype=np.float32) if gap_samples > 0 else None
        durations: dict[Path, int] = {}

        for p_idx, (_, out_path) in enumerate(items):
            n_chunks = para_chunk_counts[p_idx]
            parts: list[np.ndarray] = []
            for c_idx in range(n_chunks):
                arr = chunk_audio[(p_idx, c_idx)]
                if arr.ndim > 1:
                    arr = arr.squeeze()
                parts.append(arr.astype(np.float32, copy=False))
                if silence is not None and c_idx < n_chunks - 1:
                    parts.append(silence)
            full_audio = np.concatenate(parts, axis=0) if len(parts) > 1 else parts[0]
            out_path.parent.mkdir(parents=True, exist_ok=True)
            sf.write(str(out_path), full_audio, sample_rate, subtype="PCM_16")
            durations[out_path] = round(len(full_audio) / max(sample_rate, 1) * 1000)

        return durations

    async def synthesize_batch(
        self,
        items: list[tuple[str, Path]],
        voice_id: str = "teacher_01",
        language: str | None = None,
        instruct: str | None = None,
        apply_pronunciation_dict: bool = True,
        batch_size: int | None = None,
    ) -> dict[Path, int]:
        if not items:
            return {}
        async with self._lock:
            return await asyncio.to_thread(
                self.synthesize_batch_sync,
                items,
                voice_id,
                language,
                instruct,
                apply_pronunciation_dict,
                batch_size,
            )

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
