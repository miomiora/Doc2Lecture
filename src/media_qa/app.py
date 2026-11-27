"""FastAPI Media QA & Keyframe Extraction Service (port 8022).

Provides objective stream inspection, decode integrity, expected spec verification,
freeze/silence/clipping detection, and scene-boundary + interval keyframe extraction.

Endpoints:
  GET  /media/health
  POST /media/inspect
  POST /media/validate
  POST /media/extract-frames
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from media_common.env import find_ffmpeg, find_ffprobe, get_services_data_root, safe_resolve_under
from media_common.ffmpeg_utils import ffprobe_json, get_binary_version, parse_fps, run_ffmpeg

DEFAULT_PORT = int(os.environ.get("MEDIA_QA_PORT", "8022"))
DEFAULT_HOST = os.environ.get("MEDIA_QA_HOST", "127.0.0.1")

_FREEZE_START_RE = re.compile(r"freeze_start:\s*([0-9.]+)")
_FREEZE_END_RE = re.compile(r"freeze_end:\s*([0-9.]+)")
_FREEZE_DUR_RE = re.compile(r"freeze_duration:\s*([0-9.]+)")
_SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9.]+)\s*\|\s*silence_duration:\s*([0-9.]+)")
_MAX_VOL_RE = re.compile(r"max_volume:\s*(-?[0-9.]+)\s*dB")
_MEAN_VOL_RE = re.compile(r"mean_volume:\s*(-?[0-9.]+)\s*dB")
_SRT_TIME_RE = re.compile(r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})")


def _qa_data_root() -> Path:
    env_dir = os.environ.get("MEDIA_QA_DATA_ROOT")
    root = Path(env_dir).resolve() if env_dir else (get_services_data_root() / "media-qa" / "data")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _vp_data_root() -> Path:
    env_dir = os.environ.get("VIDEO_PRODUCTION_DATA_ROOT")
    return Path(env_dir).resolve() if env_dir else (get_services_data_root() / "video-production" / "data")


def _resolve_media_path(rel_or_abs: str) -> Path:
    p = Path(rel_or_abs)
    if p.is_absolute():
        if p.exists():
            return p.resolve()
        raise HTTPException(status_code=422, detail=f"Media file not found: {p}")

    for root in (_qa_data_root(), _vp_data_root()):
        try:
            cand = safe_resolve_under(root, rel_or_abs)
            if cand.exists():
                return cand
        except ValueError:
            continue
    raise HTTPException(status_code=422, detail=f"Media file not found under qa/video data roots: {rel_or_abs}")


def _inspect_media(media_path: Path) -> dict[str, Any]:
    raw = ffprobe_json(media_path)
    fmt = raw.get("format", {})
    streams = raw.get("streams", [])

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    sub_streams = [s for s in streams if s.get("codec_type") == "subtitle"]

    dur_s = float(fmt.get("duration") or 0.0)
    if dur_s <= 0 and video_stream and video_stream.get("duration"):
        dur_s = float(video_stream["duration"])

    return {
        "path": str(media_path),
        "file_size_bytes": media_path.stat().st_size,
        "duration_ms": round(dur_s * 1000),
        "duration_s": round(dur_s, 3),
        "has_video": video_stream is not None,
        "has_audio": audio_stream is not None,
        "has_soft_subtitles": len(sub_streams) > 0,
        "video": (
            {
                "codec": video_stream.get("codec_name"),
                "width": int(video_stream.get("width", 0)),
                "height": int(video_stream.get("height", 0)),
                "fps": parse_fps(video_stream.get("r_frame_rate") or video_stream.get("avg_frame_rate")),
                "pix_fmt": video_stream.get("pix_fmt"),
            }
            if video_stream
            else None
        ),
        "audio": (
            {
                "codec": audio_stream.get("codec_name"),
                "sample_rate": int(audio_stream.get("sample_rate", 0)),
                "channels": int(audio_stream.get("channels", 0)),
            }
            if audio_stream
            else None
        ),
        "subtitles": [{"codec": s.get("codec_name"), "tags": s.get("tags", {})} for s in sub_streams],
    }


def _validate_sync(
    lesson_id: str,
    media_path: Path,
    subtitles_path: Path | None,
    expected: dict[str, Any],
) -> dict[str, Any]:
    t0 = time.perf_counter()
    info = _inspect_media(media_path)
    failures: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []

    if not info["has_video"]:
        failures.append({"type": "missing_video_stream", "message": "No video stream found in MP4."})
    if not info["has_audio"]:
        failures.append({"type": "missing_audio_stream", "message": "No audio stream found in MP4."})
    if info["duration_ms"] <= 0:
        failures.append({"type": "invalid_duration", "message": f"Media duration is {info['duration_ms']}ms."})

    v = info.get("video") or {}
    if expected.get("width") and v.get("width") != expected["width"]:
        failures.append(
            {"type": "resolution_mismatch", "expected": expected["width"], "actual": v.get("width"), "field": "width"}
        )
    if expected.get("height") and v.get("height") != expected["height"]:
        failures.append(
            {"type": "resolution_mismatch", "expected": expected["height"], "actual": v.get("height"), "field": "height"}
        )
    if expected.get("fps") and abs(float(v.get("fps") or 0) - float(expected["fps"])) > 0.5:
        failures.append(
            {"type": "fps_mismatch", "expected": expected["fps"], "actual": v.get("fps")}
        )
    if expected.get("codec") and str(v.get("codec") or "").lower() != str(expected["codec"]).lower():
        failures.append(
            {"type": "codec_mismatch", "expected": expected["codec"], "actual": v.get("codec")}
        )

    # Decode integrity check
    dec_code, _, dec_err = run_ffmpeg(["-v", "error", "-i", str(media_path), "-f", "null", "-"], timeout=180.0)
    err_lines = [ln.strip() for ln in dec_err.splitlines() if ln.strip()]
    if dec_code != 0 or err_lines:
        failures.append({"type": "decode_error", "message": "; ".join(err_lines[:5]) or f"exit={dec_code}"})

    # Freeze detection (normal for static slides -> WARN, never auto-FAIL)
    if info["has_video"]:
        _, _, f_err = run_ffmpeg(
            ["-i", str(media_path), "-vf", "freezedetect=n=0.003:d=2.0", "-map", "0:v:0", "-f", "null", "-"],
            timeout=180.0,
        )
        cur_start: float | None = None
        for ln in f_err.splitlines():
            ms = _FREEZE_START_RE.search(ln)
            if ms:
                cur_start = float(ms.group(1))
                continue
            md = _FREEZE_DUR_RE.search(ln)
            if md:
                dur_s = float(md.group(1))
                me = _FREEZE_END_RE.search(ln)
                end_s = float(me.group(1)) if me else ((cur_start or 0.0) + dur_s)
                start_s = cur_start if cur_start is not None else max(0.0, end_s - dur_s)
                anomalies.append(
                    {
                        "type": "frozen_frames",
                        "start_s": round(start_s, 3),
                        "end_s": round(end_s, 3),
                        "duration_s": round(dur_s, 3),
                    }
                )
                cur_start = None
        if cur_start is not None:
            rem = max(0.0, info["duration_s"] - cur_start)
            if rem >= 2.0:
                anomalies.append(
                    {
                        "type": "frozen_frames",
                        "start_s": round(cur_start, 3),
                        "end_s": round(info["duration_s"], 3),
                        "duration_s": round(rem, 3),
                    }
                )

    # Audio loudness, clipping & silence detection
    audio_stats: dict[str, Any] = {}
    if info["has_audio"]:
        _, _, a_err = run_ffmpeg(
            [
                "-i",
                str(media_path),
                "-af",
                "silencedetect=noise=-45dB:d=1.0,volumedetect",
                "-map",
                "0:a:0",
                "-f",
                "null",
                "-",
            ],
            timeout=180.0,
        )
        m_max = _MAX_VOL_RE.search(a_err)
        m_mean = _MEAN_VOL_RE.search(a_err)
        max_db = float(m_max.group(1)) if m_max else None
        mean_db = float(m_mean.group(1)) if m_mean else None
        audio_stats = {"max_volume_db": max_db, "mean_volume_db": mean_db}
        if max_db is not None and max_db >= -0.05:
            anomalies.append({"type": "audio_clipping_risk", "max_volume_db": max_db})
        if mean_db is not None and mean_db <= -65.0:
            failures.append({"type": "silent_audio_track", "mean_volume_db": mean_db})

        s_start: float | None = None
        for ln in a_err.splitlines():
            ms = _SILENCE_START_RE.search(ln)
            if ms:
                s_start = float(ms.group(1))
                continue
            me = _SILENCE_END_RE.search(ln)
            if me:
                end_s = float(me.group(1))
                dur_s = float(me.group(2))
                start_s = s_start if s_start is not None else max(0.0, end_s - dur_s)
                anomalies.append(
                    {
                        "type": "silence_regions",
                        "start_s": round(start_s, 3),
                        "end_s": round(end_s, 3),
                        "duration_s": round(dur_s, 3),
                    }
                )
                s_start = None

    # Subtitle SRT verification
    sub_check: dict[str, Any] = {"checked": False}
    if subtitles_path is not None and subtitles_path.exists():
        raw_srt = subtitles_path.read_text(encoding="utf-8-sig")
        matches = _SRT_TIME_RE.findall(raw_srt)
        max_end_ms = 0
        for m in matches:
            end_ms = (int(m[4]) * 3600 + int(m[5]) * 60 + int(m[6])) * 1000 + int(m[7])
            max_end_ms = max(max_end_ms, end_ms)
        sub_check = {"checked": True, "cue_count": len(matches), "max_end_ms": max_end_ms}
        if not matches:
            anomalies.append({"type": "empty_subtitles", "path": str(subtitles_path)})
        elif info["duration_ms"] > 0 and max_end_ms > info["duration_ms"] + 1500:
            anomalies.append(
                {
                    "type": "subtitle_exceeds_video_duration",
                    "subtitle_max_end_ms": max_end_ms,
                    "video_duration_ms": info["duration_ms"],
                }
            )

    if failures:
        overall_status = "FAIL"
    elif anomalies:
        overall_status = "WARN"
    else:
        overall_status = "PASS"

    report = {
        "lesson_id": lesson_id,
        "overall_status": overall_status,
        "media_info": info,
        "audio_stats": audio_stats,
        "subtitle_check": sub_check,
        "failures": failures,
        "anomalies": [*failures, *anomalies],
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }

    qa_dir = safe_resolve_under(_qa_data_root(), f"{lesson_id}/qa")
    qa_dir.mkdir(parents=True, exist_ok=True)
    report_path = qa_dir / "media_qa_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    report["report_path"] = str(report_path)
    return report


def _extract_frames_sync(
    lesson_id: str,
    video_path: Path,
    interval_seconds: float,
    scene_boundaries: list[dict[str, Any]],
    output_dir_name: str,
) -> dict[str, Any]:
    info = _inspect_media(video_path)
    dur_ms = max(1, info["duration_ms"])
    qa_dir = safe_resolve_under(_qa_data_root(), f"{lesson_id}/qa")
    out_dir = safe_resolve_under(qa_dir, output_dir_name)
    out_dir.mkdir(parents=True, exist_ok=True)

    targets: list[tuple[int, str, str]] = []  # (timestamp_ms, scene_id, role)
    for sc in scene_boundaries:
        sid = str(sc.get("scene_id", ""))
        s_ms = int(sc.get("start_ms", 0))
        e_ms = int(sc.get("end_ms", s_ms))
        trans_in = int(sc.get("transition_in_ms", 0))
        span = max(0, e_ms - s_ms)

        t_start = min(max(0, s_ms + trans_in + min(250, span // 4)), max(0, dur_ms - 50))
        t_mid = min(max(0, s_ms + span // 2), max(0, dur_ms - 50))
        t_end = min(max(t_start, e_ms - min(250, span // 4)), max(0, dur_ms - 50))

        targets.append((t_start, sid, "start"))
        targets.append((t_mid, sid, "mid"))
        targets.append((t_end, sid, "end"))

    if interval_seconds > 0:
        step_ms = round(interval_seconds * 1000)
        t = 0
        while t < dur_ms:
            matched_sid = ""
            for sc in scene_boundaries:
                if int(sc.get("start_ms", 0)) <= t < int(sc.get("end_ms", 0)):
                    matched_sid = str(sc.get("scene_id", ""))
                    break
            targets.append((t, matched_sid, "interval"))
            t += step_ms

    # Deduplicate timestamps within 150ms for identical role/scene while always preserving scene start/mid/end
    targets.sort(key=lambda x: (x[0], 0 if x[2] != "interval" else 1))
    deduped: list[tuple[int, str, str]] = []
    for ts_ms, sid, role in targets:
        if role == "interval" and any(abs(ts_ms - prev[0]) < 500 for prev in deduped):
            continue
        deduped.append((ts_ms, sid, role))

    frames_out: list[dict[str, Any]] = []
    for idx, (ts_ms, sid, role) in enumerate(deduped, start=1):
        safe_sid = re.sub(r"[^A-Za-z0-9_\-]", "_", sid) if sid else "GLOBAL"
        fname = f"frame_{idx:03d}_{safe_sid}_{role}_{ts_ms}ms.png"
        fpath = out_dir / fname
        ts_sec = ts_ms / 1000.0
        code, _, err = run_ffmpeg(
            ["-y", "-ss", f"{ts_sec:.3f}", "-i", str(video_path), "-frames:v", "1", "-q:v", "2", str(fpath)],
            timeout=60.0,
        )
        if code == 0 and fpath.exists():
            frames_out.append(
                {
                    "file": fname,
                    "path": str(fpath),
                    "timestamp_ms": ts_ms,
                    "scene_id": sid,
                    "type": role,
                }
            )

    manifest = {
        "lesson_id": lesson_id,
        "video_path": str(video_path),
        "output_dir": str(out_dir),
        "frame_count": len(frames_out),
        "frames": frames_out,
    }
    (out_dir / "frames.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


app = FastAPI(title="Doc2Lecture Media QA Service (8022)", version="1.0.0")


class InspectRequest(BaseModel):
    path: str = Field(..., min_length=1)


class ExpectedSpec(BaseModel):
    width: int | None = 1920
    height: int | None = 1080
    fps: float | None = 30
    codec: str | None = "h264"


class ValidateRequest(BaseModel):
    lesson_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    subtitles_path: str | None = None
    expected: ExpectedSpec = Field(default_factory=ExpectedSpec)


class SceneBoundary(BaseModel):
    scene_id: str
    start_ms: int
    end_ms: int
    transition_in_ms: int = 0


class ExtractFramesRequest(BaseModel):
    lesson_id: str = Field(..., min_length=1)
    video_path: str = Field(..., min_length=1)
    interval_seconds: float = Field(default=5.0, ge=0.0)
    scene_boundaries: list[SceneBoundary] = Field(default_factory=list)
    output_dir: str = "frames"


@app.get("/media/health")
async def media_health() -> dict[str, Any]:
    ffmpeg_ver = get_binary_version(find_ffmpeg())
    ffprobe_ver = get_binary_version(find_ffprobe())
    return {
        "status": "ok" if (ffmpeg_ver and ffprobe_ver) else "degraded",
        "service": "media-qa",
        "data_root": str(_qa_data_root()),
        "ffmpeg_version": ffmpeg_ver,
        "ffprobe_version": ffprobe_ver,
    }


@app.post("/media/inspect")
async def media_inspect(req: InspectRequest) -> dict[str, Any]:
    media_p = _resolve_media_path(req.path)
    return await asyncio.to_thread(_inspect_media, media_p)


@app.post("/media/validate")
async def media_validate(req: ValidateRequest) -> dict[str, Any]:
    media_p = _resolve_media_path(req.path)
    sub_p: Path | None = None
    if req.subtitles_path:
        try:
            sub_p = _resolve_media_path(req.subtitles_path)
        except HTTPException:
            sub_p = None
    return await asyncio.to_thread(_validate_sync, req.lesson_id, media_p, sub_p, req.expected.model_dump())


@app.post("/media/extract-frames")
async def media_extract_frames(req: ExtractFramesRequest) -> dict[str, Any]:
    video_p = _resolve_media_path(req.video_path)
    boundaries = [b.model_dump() for b in req.scene_boundaries]
    return await asyncio.to_thread(
        _extract_frames_sync,
        req.lesson_id,
        video_p,
        req.interval_seconds,
        boundaries,
        req.output_dir,
    )


def main() -> None:
    uvicorn.run(app, host=DEFAULT_HOST, port=DEFAULT_PORT, log_level="info")


if __name__ == "__main__":
    main()
