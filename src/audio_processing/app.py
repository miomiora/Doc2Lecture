"""FastAPI Audio Processing Service (port 8020).

Pipeline: TTS (8016) -> FFmpeg Loudness Preprocess & Sample-Exact Concat ->
          Audio QA -> ASR Verification (8012) -> Forced Alignment (8012) -> Manifest.

Endpoints:
  GET  /audio/health
  POST /audio/pipeline
  POST /audio/inspect
  GET  /audio/lessons/{lesson_id}/manifest
"""

from __future__ import annotations

import json
import os
import re
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import soundfile as sf
import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from media_common.env import find_ffmpeg, find_ffprobe, get_services_data_root, safe_resolve_under, sha256_file, sha256_text
from media_common.ffmpeg_utils import get_binary_version, run_ffmpeg

DEFAULT_PORT = int(os.environ.get("AUDIO_SERVICE_PORT", "8020"))
DEFAULT_HOST = os.environ.get("AUDIO_SERVICE_HOST", "127.0.0.1")
TTS_URL = os.environ.get("TTS_SERVICE_URL", "http://127.0.0.1:8016").rstrip("/")
ASR_URL = os.environ.get("ASR_SERVICE_URL", "http://127.0.0.1:8012").rstrip("/")
TARGET_SAMPLE_RATE = int(os.environ.get("AUDIO_SAMPLE_RATE", "48000"))

_CLEAN_NORM_RE = re.compile(r"[\s，。！？；：、“”‘’\"'（）()\[\]【】,.!?;:\-—…·~`]+")
_TECH_TERM_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+.\-]{1,}")
_SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9.]+)\s*\|\s*silence_duration:\s*([0-9.]+)")


def _audio_data_root() -> Path:
    env_dir = os.environ.get("AUDIO_DATA_ROOT")
    root = Path(env_dir).resolve() if env_dir else (get_services_data_root() / "audio-processing" / "data")
    root.mkdir(parents=True, exist_ok=True)
    return root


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
        # Allow hyphen/space insensitive match (e.g. Re-Act vs ReAct)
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

    # Detect silence intervals via ffmpeg silencedetect (non-destructive inspection only)
    silence_regions: list[dict[str, float]] = []
    code, _, err = run_ffmpeg(
        [
            "-i",
            str(wav_path),
            "-af",
            "silencedetect=noise=-45dB:d=0.6",
            "-f",
            "null",
            "-",
        ],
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


app = FastAPI(title="Doc2Lecture Audio Processing Service (8020)", version="1.0.0")


class ScriptItem(BaseModel):
    paragraph_id: str = Field(..., min_length=1)
    narration: str = Field(..., min_length=1)


class PipelineOptions(BaseModel):
    voice_id: str = "teacher_01"
    gap_ms: int = Field(default=250, ge=0, le=5000)
    reuse_raw: bool = False
    instruct: str | None = None
    language: str | None = None
    skip_asr_verify: bool = False


class AudioPipelineRequest(BaseModel):
    lesson_id: str = Field(..., min_length=1)
    script: list[ScriptItem] = Field(..., min_length=1)
    options: PipelineOptions = Field(default_factory=PipelineOptions)


class InspectRequest(BaseModel):
    path: str = Field(..., min_length=1)


@app.get("/audio/health")
async def audio_health() -> dict[str, Any]:
    ffmpeg_ver = get_binary_version(find_ffmpeg())
    ffprobe_ver = get_binary_version(find_ffprobe())

    tts_ok = False
    asr_ok = False
    tts_detail = ""
    asr_detail = ""
    async with httpx.AsyncClient(trust_env=False, timeout=5.0) as client:
        try:
            r = await client.get(f"{TTS_URL}/health")
            tts_ok = r.status_code == 200
            tts_detail = f"HTTP {r.status_code}"
        except Exception as exc:
            tts_detail = str(exc)
        try:
            r = await client.get(f"{ASR_URL}/health")
            asr_ok = r.status_code == 200
            asr_detail = f"HTTP {r.status_code}"
        except Exception as exc:
            asr_detail = str(exc)

    return {
        "status": "ok",
        "service": "audio-processing",
        "data_root": str(_audio_data_root()),
        "checks": {
            "ffmpeg": bool(ffmpeg_ver),
            "ffprobe": bool(ffprobe_ver),
            "tts_service": {"ok": tts_ok, "url": TTS_URL, "detail": tts_detail},
            "asr_service": {"ok": asr_ok, "url": ASR_URL, "detail": asr_detail},
        },
    }


@app.post("/audio/inspect")
async def audio_inspect(req: InspectRequest) -> dict[str, Any]:
    p = Path(req.path)
    if not p.is_absolute():
        try:
            p = safe_resolve_under(_audio_data_root(), req.path)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not p.exists():
        raise HTTPException(status_code=422, detail=f"Audio file not found: {p}")
    return _inspect_audio_file(p)


@app.get("/audio/lessons/{lesson_id}/manifest")
async def get_manifest(lesson_id: str) -> dict[str, Any]:
    try:
        lesson_dir = safe_resolve_under(_audio_data_root(), lesson_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    mpath = lesson_dir / "audio_manifest.json"
    if not mpath.exists():
        raise HTTPException(status_code=404, detail=f"Manifest not found for lesson '{lesson_id}'.")
    return json.loads(mpath.read_text(encoding="utf-8"))


@app.post("/audio/pipeline")
async def run_audio_pipeline(req: AudioPipelineRequest) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        lesson_dir = safe_resolve_under(_audio_data_root(), req.lesson_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    raw_dir = lesson_dir / "raw"
    proc_dir = lesson_dir / "processed"
    align_dir = lesson_dir / "alignment"
    for d in (raw_dir, proc_dir, align_dir):
        d.mkdir(parents=True, exist_ok=True)

    opts = req.options
    processed_files: list[Path] = []
    para_records: list[dict[str, Any]] = []
    qa_paragraphs: list[dict[str, Any]] = []
    verify_paragraphs: list[dict[str, Any]] = []
    all_term_mismatches: list[dict[str, Any]] = []
    any_failed = False

    async with httpx.AsyncClient(trust_env=False, timeout=300.0) as client:
        # Step 1 & 2: TTS -> Preprocess per paragraph
        for item in req.script:
            pid = item.paragraph_id.strip()
            narration = item.narration.strip()
            raw_wav = raw_dir / f"{pid}.wav"
            hash_file = raw_dir / f"{pid}.key"
            cache_key = sha256_text(f"{opts.voice_id}|{opts.instruct or ''}|{narration}")

            need_tts = True
            if opts.reuse_raw and raw_wav.exists() and raw_wav.stat().st_size > 44:
                if not hash_file.exists() or hash_file.read_text(encoding="utf-8").strip() == cache_key:
                    need_tts = False

            if need_tts:
                try:
                    tts_resp = await client.post(
                        f"{TTS_URL}/tts/synthesize",
                        json={
                            "text": narration,
                            "voice_id": opts.voice_id,
                            "language": opts.language,
                            "instruct": opts.instruct,
                            "apply_pronunciation_dict": True,
                            "output_path": str(raw_wav),
                        },
                    )
                except httpx.RequestError as exc:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Local TTS service ({TTS_URL}) unreachable: {exc}",
                    ) from exc
                if tts_resp.status_code >= 500:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Local TTS service ({TTS_URL}) failed ({tts_resp.status_code}): {tts_resp.text}",
                    )
                if tts_resp.status_code >= 400:
                    raise HTTPException(
                        status_code=422,
                        detail=f"TTS rejected paragraph {pid}: {tts_resp.text}",
                    )
                hash_file.write_text(cache_key, encoding="utf-8")

            proc_wav = proc_dir / f"{pid}.wav"
            try:
                _preprocess_wav(raw_wav, proc_wav)
                qa_info = _inspect_audio_file(proc_wav)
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

        # Step 3: Sample-exact concatenation into narration.wav
        combined_wav = lesson_dir / "narration.wav"
        total_duration_ms = 0
        if not any_failed and processed_files:
            timings, total_duration_ms = _concat_wavs_with_gaps(
                processed_files,
                gap_ms=opts.gap_ms,
                output_wav=combined_wav,
            )
            for rec, (dur_ms, s_ms, e_ms, g_ms) in zip(para_records, timings, strict=True):
                rec["duration_ms"] = dur_ms
                rec["start_ms"] = s_ms
                rec["end_ms"] = e_ms
                rec["gap_after_ms"] = g_ms

        # Step 4 & 5: ASR Transcript Verification + Word-Level Forced Alignment (8012)
        cers: list[float] = []
        for rec in para_records:
            if rec["status"] != "SUCCESS":
                continue
            pid = rec["paragraph_id"]
            narration = rec["narration"]
            proc_wav = Path(rec["audio_path"])
            para_start_ms = int(rec["start_ms"])

            # 4a. ASR Verification (non-destructive; ASR text never overwrites script)
            if not opts.skip_asr_verify:
                try:
                    asr_resp = await client.post(
                        f"{ASR_URL}/asr/transcribe",
                        json={"audio_path": str(proc_wav), "language": opts.language},
                    )
                except httpx.RequestError as exc:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Local ASR service ({ASR_URL}) unreachable: {exc}",
                    ) from exc
                if asr_resp.status_code >= 500:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Local ASR service ({ASR_URL}) failed ({asr_resp.status_code}): {asr_resp.text}",
                    )
                asr_data = asr_resp.json()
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

            # 4b. Forced Alignment via 8012 Qwen3-ForcedAligner (lesson-absolute timestamps)
            align_payload: dict[str, Any] = {
                "paragraph_id": pid,
                "alignment_status": "FAILED",
                "words": [],
            }
            try:
                al_resp = await client.post(
                    f"{ASR_URL}/asr/align",
                    json={"audio_path": str(proc_wav), "text": narration, "language": opts.language},
                )
                if al_resp.status_code == 200:
                    al_data = al_resp.json()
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

            (align_dir / f"{pid}_alignment.json").write_text(
                json.dumps(align_payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

    # Compute overall transcript verification recommendation
    max_cer = max(cers) if cers else 0.0
    avg_cer = round(sum(cers) / len(cers), 4) if cers else 0.0
    if any_failed:
        recommendation = "regenerate"
    elif max_cer > 0.40 or avg_cer > 0.30:
        recommendation = "regenerate"
    elif max_cer > 0.18 or avg_cer > 0.12 or len(all_term_mismatches) >= 3:
        recommendation = "manual_review"
    else:
        recommendation = "accept"

    verify_report = {
        "lesson_id": req.lesson_id,
        "transcript_recommendation": recommendation,
        "avg_cer": avg_cer,
        "max_cer": max_cer,
        "term_mismatches": all_term_mismatches,
        "paragraphs": verify_paragraphs,
        "summary": (
            f"ASR 复核完成：平均 CER={avg_cer:.2%}，最大 CER={max_cer:.2%}，"
            f"术语差异提醒 {len(all_term_mismatches)} 处，建议={recommendation}。"
        ),
    }
    (lesson_dir / "transcript_verification_report.json").write_text(
        json.dumps(verify_report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    combined_qa = _inspect_audio_file(combined_wav) if combined_wav.exists() else {}
    quality_report = {
        "lesson_id": req.lesson_id,
        "combined": combined_qa,
        "paragraphs": qa_paragraphs,
        "has_clipping": any(p.get("has_clipping") for p in qa_paragraphs),
    }
    (lesson_dir / "audio_quality_report.json").write_text(
        json.dumps(quality_report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    manifest = {
        "lesson_id": req.lesson_id,
        "voice_id": opts.voice_id,
        "combined_audio_path": str(combined_wav) if combined_wav.exists() else "",
        "total_duration_ms": total_duration_ms,
        "elapsed_s": round(time.perf_counter() - t0, 2),
        "paragraphs": para_records,
    }
    (lesson_dir / "audio_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return {
        **manifest,
        "transcript_recommendation": recommendation,
        "artifacts": {
            "audio_manifest": str(lesson_dir / "audio_manifest.json"),
            "transcript_verification_report": str(lesson_dir / "transcript_verification_report.json"),
            "audio_quality_report": str(lesson_dir / "audio_quality_report.json"),
            "alignment_dir": str(align_dir),
            "narration_wav": str(combined_wav),
        },
    }


def main() -> None:
    uvicorn.run(app, host=DEFAULT_HOST, port=DEFAULT_PORT, log_level="info")


if __name__ == "__main__":
    main()
