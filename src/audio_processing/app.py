"""In-process Audio Processing Pipeline (supports both Local Qwen3 GPU and Online Cloud TTS/ASR).

Pipeline: TTS (Local Qwen3-TTS or Online API) -> FFmpeg Loudness Preprocess & Sample-Exact Concat ->
          Audio QA -> Optional ASR Verification & Word Alignment (Local Qwen3-ASR/Aligner, Online API, or Disabled) -> Manifest.
Automatically unloads local GPU VRAM after TTS and ASR steps when running locally.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from doc2lecture.config import ASRConfig, LLMConfig, TTSConfig
from media_common.env import sha256_file, sha256_text
from media_common.ffmpeg_utils import run_ffmpeg
from tts_service.app import _apply_pronunciation, _load_pronunciation_dict

TARGET_SAMPLE_RATE = int(os.environ.get("AUDIO_SAMPLE_RATE", "48000"))

_CLEAN_NORM_RE = re.compile(r"[\s，。！？；：、“”‘’\"'（）()\[\]【】,.!?;:\-—…·~`]+")
_TECH_TERM_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+.\-]{1,}")
_SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9.]+)\s*\|\s*silence_duration:\s*([0-9.]+)")


def _normalize_text_for_cer(text: str) -> str:
    return _CLEAN_NORM_RE.sub("", text).lower()


def _compute_cer(ref: str, hyp: str) -> float:
    r = _normalize_text_for_cer(ref)
    h = _normalize_text_for_cer(hyp)
    if not r:
        return 0.0 if not h else 1.0
    ratio = SequenceMatcher(None, r, h).ratio()
    return round(max(0.0, 1.0 - ratio), 4)


def _find_term_mismatches(paragraph_id: str, ref: str, hyp: str) -> list[dict[str, Any]]:
    mismatches: list[dict[str, Any]] = []
    hyp_lower = hyp.lower()
    seen: set[str] = set()
    for match in _TECH_TERM_RE.finditer(ref):
        term = match.group(0)
        key = term.lower()
        if key in seen or len(term) < 2:
            continue
        seen.add(key)
        compact_term = re.sub(r"[\-_]", "", key)
        compact_hyp = re.sub(r"[\-_\s]", "", hyp_lower)
        if key not in hyp_lower and compact_term not in compact_hyp:
            mismatches.append(
                {
                    "paragraph_id": paragraph_id,
                    "expected_term": term,
                    "asr_snippet": hyp[:120],
                    "note": "ASR 文本中未完整出现该英文/技术术语，建议人工复核听感（ASR 并非音频真值）。",
                }
            )
    return mismatches


def _preprocess_wav(raw_wav: Path, processed_wav: Path) -> None:
    """Loudness-normalize & resample to clean 48kHz mono PCM16 WAV without stripping intentional pauses."""
    processed_wav.parent.mkdir(parents=True, exist_ok=True)
    code, _, err = run_ffmpeg(
        [
            "-y",
            "-i",
            str(raw_wav),
            "-af",
            "loudnorm=I=-16:TP=-1.5:LRA=11",
            "-ar",
            str(TARGET_SAMPLE_RATE),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(processed_wav),
        ],
        timeout=120.0,
    )
    if code != 0 or not processed_wav.exists():
        raise RuntimeError(f"FFmpeg audio preprocess failed for {raw_wav.name}: {err[-400:]}")


def _inspect_audio_file(wav_path: Path) -> dict[str, Any]:
    data, sr = sf.read(str(wav_path), dtype="float32")
    if data.ndim > 1:
        data = data.mean(axis=1)
    n_samples = len(data)
    duration_ms = round(n_samples / max(sr, 1) * 1000)
    peak = float(np.max(np.abs(data))) if n_samples > 0 else 0.0
    rms = float(np.sqrt(np.mean(np.square(data)))) if n_samples > 0 else 0.0
    peak_dbfs = round(20.0 * float(np.log10(max(peak, 1e-9))), 2)
    rms_dbfs = round(20.0 * float(np.log10(max(rms, 1e-9))), 2)
    clipped_samples = int(np.sum(np.abs(data) >= 0.999))
    clipping_ratio = round(clipped_samples / max(n_samples, 1), 6)

    silence_regions: list[dict[str, float]] = []
    code, _, err = run_ffmpeg(
        ["-i", str(wav_path), "-af", "silencedetect=noise=-45dB:d=0.6", "-f", "null", "-"],
        timeout=60.0,
    )
    if code == 0 and err:
        pending_start: float | None = None
        for line in err.splitlines():
            ms = _SILENCE_START_RE.search(line)
            if ms:
                pending_start = float(ms.group(1))
                continue
            me = _SILENCE_END_RE.search(line)
            if me:
                end_s = float(me.group(1))
                dur_s = float(me.group(2))
                start_s = pending_start if pending_start is not None else max(0.0, end_s - dur_s)
                silence_regions.append(
                    {"start_s": round(start_s, 3), "end_s": round(end_s, 3), "duration_s": round(dur_s, 3)}
                )
                pending_start = None

    return {
        "path": str(wav_path),
        "sample_rate": sr,
        "duration_ms": duration_ms,
        "peak_dbfs": peak_dbfs,
        "rms_dbfs": rms_dbfs,
        "clipped_samples": clipped_samples,
        "clipping_ratio": clipping_ratio,
        "has_clipping": clipping_ratio > 0.001,
        "silence_regions": silence_regions,
    }


def _concat_wavs_with_gaps(
    processed_paths: list[Path],
    gap_ms: int,
    output_wav: Path,
) -> tuple[list[tuple[int, int, int, int]], int]:
    """Sample-exact concatenation -> returns per-item (duration_ms, start_ms, end_ms, gap_after_ms) and total_ms."""
    chunks: list[np.ndarray] = []
    timings: list[tuple[int, int, int, int]] = []
    sr = TARGET_SAMPLE_RATE
    gap_samples = round(sr * max(0, gap_ms) / 1000.0)
    cursor_samples = 0

    for idx, p in enumerate(processed_paths):
        data, file_sr = sf.read(str(p), dtype="float32")
        if data.ndim > 1:
            data = data.mean(axis=1)
        if file_sr != sr:
            raise RuntimeError(f"Sample rate mismatch for {p}: expected {sr}, got {file_sr}")

        start_ms = round(cursor_samples / sr * 1000)
        n = len(data)
        chunks.append(data)
        cursor_samples += n
        end_ms = round(cursor_samples / sr * 1000)
        dur_ms = max(1, end_ms - start_ms)

        is_last = idx == len(processed_paths) - 1
        actual_gap_ms = 0 if is_last else max(0, gap_ms)
        if not is_last and gap_samples > 0:
            chunks.append(np.zeros(gap_samples, dtype=np.float32))
            cursor_samples += gap_samples

        timings.append((dur_ms, start_ms, end_ms, actual_gap_ms))

    combined = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(output_wav), combined, sr, subtype="PCM_16")
    total_ms = round(len(combined) / sr * 1000)
    return timings, total_ms


async def run_local_audio_pipeline(
    lesson_id: str,
    script_items: list[tuple[str, str]],
    work_dir: Path,
    voice_id: str = "teacher_01",
    gap_ms: int = 480,
    reuse_raw: bool = True,
    instruct: str | None = None,
    language: str | None = None,
    skip_asr_verify: bool = False,
    unload_after: bool = True,
    tts_config: TTSConfig | None = None,
    asr_config: ASRConfig | None = None,
    llm_config: LLMConfig | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, dict[str, Any]]]:
    """Execute TTS -> Loudnorm -> Concat -> ASR Verify -> Alignment (local GPU or online cloud)."""
    t0 = time.perf_counter()
    eff_tts = tts_config or TTSConfig(voice_id=voice_id, gap_ms=gap_ms, reuse_raw=reuse_raw)
    eff_asr = asr_config or ASRConfig()
    eff_voice = (voice_id or "").strip() if eff_tts.is_local() else eff_tts.resolve_voice()
    eff_tts_model = eff_tts.resolve_model()
    eff_tts_speed = round(float(eff_tts.speed or 1.0), 3)
    pdict = _load_pronunciation_dict()

    raw_dir = work_dir / "audio_work" / "raw"
    proc_dir = work_dir / "audio_work" / "processed"
    align_dir = work_dir / "alignment"
    for d in (raw_dir, proc_dir, align_dir):
        d.mkdir(parents=True, exist_ok=True)

    processed_files: list[Path] = []
    para_records: list[dict[str, Any]] = []
    qa_paragraphs: list[dict[str, Any]] = []
    verify_paragraphs: list[dict[str, Any]] = []
    all_term_mismatches: list[dict[str, Any]] = []
    alignments_map: dict[str, dict[str, Any]] = {}
    any_failed = False

    # Step 1 & 2: TTS (Local Qwen3-TTS or Online API) -> FFmpeg loudness preprocess per paragraph
    local_tts_engine = None
    try:
        prepared_items: list[tuple[str, str, Path, Path, str, bool]] = []
        tts_batch_items: list[tuple[str, Path]] = []
        for pid_raw, narration_raw in script_items:
            pid = pid_raw.strip()
            narration = narration_raw.strip()
            spoken_text = _apply_pronunciation(narration, pdict) if pdict else narration
            raw_wav = raw_dir / f"{pid}.wav"
            hash_file = raw_dir / f"{pid}.key"
            cache_key = sha256_text(
                f"{eff_tts.provider}|{eff_tts_model}|{eff_voice}|{eff_tts_speed}|{instruct or ''}|{spoken_text}"
            )

            need_tts = True
            if reuse_raw and raw_wav.exists() and raw_wav.stat().st_size > 44:
                # Backward-compatible: if old .key matches previous local hash format when running local default,
                # invalidate cleanly only when key mismatches.
                if hash_file.exists() and hash_file.read_text(encoding="utf-8").strip() == cache_key:
                    need_tts = False

            if need_tts:
                tts_batch_items.append((narration, raw_wav))
            prepared_items.append((pid, narration, raw_wav, hash_file, cache_key, need_tts))

        if tts_batch_items:
            if eff_tts.is_local():
                from tts_service.app import engine as tts_engine

                local_tts_engine = tts_engine
                await tts_engine.synthesize_batch(
                    items=tts_batch_items,
                    voice_id=eff_voice,
                    language=language,
                    instruct=instruct,
                    apply_pronunciation_dict=True,
                )
            else:
                from tts_service.online import OnlineTTSEngine

                online_tts = OnlineTTSEngine(eff_tts, llm_config=llm_config)
                await online_tts.synthesize_batch(
                    items=tts_batch_items,
                    voice_id=eff_voice,
                    language=language,
                    apply_pronunciation_dict=True,
                )
            for _, _, raw_wav, hash_file, cache_key, need_tts in prepared_items:
                if need_tts and raw_wav.exists() and raw_wav.stat().st_size > 44:
                    hash_file.write_text(cache_key, encoding="utf-8")

        for pid, narration, raw_wav, _, _, _ in prepared_items:
            proc_wav = proc_dir / f"{pid}.wav"
            try:
                await asyncio.to_thread(_preprocess_wav, raw_wav, proc_wav)
                qa_info = await asyncio.to_thread(_inspect_audio_file, proc_wav)
                qa_info["paragraph_id"] = pid
                qa_paragraphs.append(qa_info)
                processed_files.append(proc_wav)
                para_records.append(
                    {
                        "paragraph_id": pid,
                        "narration": narration,
                        "status": "SUCCESS",
                        "audio_path": str(proc_wav),
                        "sha256": sha256_file(proc_wav),
                    }
                )
            except Exception as exc:
                any_failed = True
                para_records.append(
                    {
                        "paragraph_id": pid,
                        "narration": narration,
                        "status": "FAILED",
                        "audio_path": "",
                        "duration_ms": 0,
                        "start_ms": 0,
                        "end_ms": 0,
                        "gap_after_ms": 0,
                        "sha256": "",
                        "error": str(exc),
                    }
                )
    finally:
        # Release local TTS GPU VRAM before loading local ASR + ForcedAligner
        if unload_after and local_tts_engine is not None:
            local_tts_engine.unload()

    # Step 3: Sample-exact concatenation into narration.wav
    combined_wav = work_dir / "narration.wav"
    total_duration_ms = 0
    if not any_failed and processed_files:
        timings, total_duration_ms = await asyncio.to_thread(
            _concat_wavs_with_gaps,
            processed_files,
            gap_ms,
            combined_wav,
        )
        for rec, (dur_ms, s_ms, e_ms, g_ms) in zip(para_records, timings, strict=True):
            rec["duration_ms"] = dur_ms
            rec["start_ms"] = s_ms
            rec["end_ms"] = e_ms
            rec["gap_after_ms"] = g_ms

    # Step 4 & 5: ASR verification + Alignment (Local GPU, Online API, or Disabled)
    cers: list[float] = []
    asr_skipped = eff_asr.is_disabled()
    local_asr_engine = None
    online_asr_engine = None
    if not asr_skipped:
        if eff_asr.is_local():
            from asr_service.app import engine as asr_engine

            local_asr_engine = asr_engine
        else:
            from asr_service.online import OnlineASREngine

            online_asr_engine = OnlineASREngine(eff_asr, tts_config=eff_tts, llm_config=llm_config)

    try:
        for rec in para_records:
            if rec["status"] != "SUCCESS":
                continue
            pid = rec["paragraph_id"]
            narration = rec["narration"]
            proc_wav = Path(rec["audio_path"])
            para_start_ms = int(rec["start_ms"])

            if asr_skipped:
                align_payload = {
                    "paragraph_id": pid,
                    "alignment_status": "SKIPPED",
                    "words": [],
                }
                alignments_map[pid] = align_payload
                (align_dir / f"{pid}_alignment.json").write_text(
                    json.dumps(align_payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                continue

            if local_asr_engine is not None:
                if not skip_asr_verify:
                    asr_data = await local_asr_engine.transcribe(proc_wav, language=language)
                    asr_text = str(asr_data.get("text", "")).strip()
                    cer = _compute_cer(narration, asr_text)
                    cers.append(cer)
                    t_mismatches = _find_term_mismatches(pid, narration, asr_text)
                    all_term_mismatches.extend(t_mismatches)
                    verify_paragraphs.append(
                        {
                            "paragraph_id": pid,
                            "expected_text": narration,
                            "asr_text": asr_text,
                            "cer": cer,
                            "term_mismatches": t_mismatches,
                        }
                    )

                align_payload = {
                    "paragraph_id": pid,
                    "alignment_status": "FAILED",
                    "words": [],
                }
                try:
                    al_data = await local_asr_engine.align(proc_wav, narration, language=language)
                    abs_words = []
                    for w in al_data.get("words", []):
                        aligned = bool(w.get("aligned", False))
                        abs_words.append(
                            {
                                "word": str(w.get("word", "")),
                                "start_ms": (para_start_ms + int(w.get("start_ms", 0))) if aligned else 0,
                                "end_ms": (para_start_ms + int(w.get("end_ms", 0))) if aligned else 0,
                                "confidence": float(w.get("confidence", 0.0)),
                                "aligned": aligned,
                            }
                        )
                    align_payload = {
                        "paragraph_id": pid,
                        "alignment_status": str(al_data.get("alignment_status", "PARTIAL")).upper(),
                        "words": abs_words,
                    }
                except Exception as exc:
                    align_payload["error"] = str(exc)
            else:
                assert online_asr_engine is not None
                asr_data, al_data = await online_asr_engine.transcribe_and_align(
                    proc_wav, narration, language=language or eff_asr.language
                )
                if not skip_asr_verify and not asr_data.get("skipped"):
                    asr_text = str(asr_data.get("text", "")).strip()
                    cer = _compute_cer(narration, asr_text)
                    cers.append(cer)
                    t_mismatches = _find_term_mismatches(pid, narration, asr_text)
                    all_term_mismatches.extend(t_mismatches)
                    verify_paragraphs.append(
                        {
                            "paragraph_id": pid,
                            "expected_text": narration,
                            "asr_text": asr_text,
                            "cer": cer,
                            "term_mismatches": t_mismatches,
                        }
                    )

                abs_words = []
                for w in al_data.get("words", []):
                    aligned = bool(w.get("aligned", False))
                    abs_words.append(
                        {
                            "word": str(w.get("word", "")),
                            "start_ms": (para_start_ms + int(w.get("start_ms", 0))) if aligned else 0,
                            "end_ms": (para_start_ms + int(w.get("end_ms", 0))) if aligned else 0,
                            "confidence": float(w.get("confidence", 0.0)),
                            "aligned": aligned,
                        }
                    )
                align_payload = {
                    "paragraph_id": pid,
                    "alignment_status": str(al_data.get("alignment_status", "SKIPPED")).upper(),
                    "words": abs_words,
                }

            alignments_map[pid] = align_payload
            (align_dir / f"{pid}_alignment.json").write_text(
                json.dumps(align_payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
    finally:
        if unload_after and local_asr_engine is not None:
            local_asr_engine.unload()

    max_cer = max(cers) if cers else 0.0
    avg_cer = round(sum(cers) / len(cers), 4) if cers else 0.0
    if any_failed or (not asr_skipped and (max_cer > 0.40 or avg_cer > 0.30)):
        recommendation = "regenerate"
    elif not asr_skipped and (max_cer > 0.18 or avg_cer > 0.12 or len(all_term_mismatches) >= 3):
        recommendation = "manual_review"
    else:
        recommendation = "accept"

    if asr_skipped:
        verify_summary = (
            "已关闭 ASR 复核与词级强制对齐（当前模式：disabled），"
            "段落起止由 48kHz 采样拼接精确锁定，字幕与分镜将按段落内句级比例自动切分。"
        )
    else:
        asr_tag = "本地 Qwen3-ASR" if eff_asr.is_local() else f"线上 ASR ({eff_asr.provider}:{eff_asr.resolve_model()})"
        verify_summary = (
            f"{asr_tag} 复核完成：平均 CER={avg_cer:.2%}，最大 CER={max_cer:.2%}，"
            f"术语差异提醒 {len(all_term_mismatches)} 处，建议={recommendation}。"
        )

    verify_report = {
        "lesson_id": lesson_id,
        "transcript_recommendation": recommendation,
        "avg_cer": avg_cer,
        "max_cer": max_cer,
        "term_mismatches": all_term_mismatches,
        "paragraphs": verify_paragraphs,
        "summary": verify_summary,
    }
    (work_dir / "transcript_verify.json").write_text(
        json.dumps(verify_report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    combined_qa = await asyncio.to_thread(_inspect_audio_file, combined_wav) if combined_wav.exists() else {}
    quality_report = {
        "lesson_id": lesson_id,
        "combined": combined_qa,
        "paragraphs": qa_paragraphs,
        "has_clipping": any(p.get("has_clipping") for p in qa_paragraphs),
    }
    (work_dir / "audio_quality_report.json").write_text(
        json.dumps(quality_report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    manifest = {
        "lesson_id": lesson_id,
        "voice_id": eff_voice,
        "tts_provider": eff_tts.provider,
        "tts_model": eff_tts_model,
        "asr_provider": eff_asr.provider,
        "asr_model": eff_asr.resolve_model(),
        "combined_audio_path": str(combined_wav) if combined_wav.exists() else "",
        "total_duration_ms": total_duration_ms,
        "elapsed_s": round(time.perf_counter() - t0, 2),
        "paragraphs": para_records,
    }
    (work_dir / "audio_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest, verify_report, alignments_map
