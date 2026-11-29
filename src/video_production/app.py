"""FastAPI Video Production Service (port 8021).

Validates timeline.json, composes image/frames/video scenes with zero-drift xfade transitions,
mixes narration audio (+ optional fixed-gain BGM), and renders burn-in (Noto Sans SC 44px) or soft subtitles.

Endpoints:
  GET  /video/health
  POST /video/compose
  GET  /video/tasks/{task_id}
  GET  /video/tasks/{task_id}/result
  POST /video/add-subtitles
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from media_common.env import (
    escape_ffmpeg_filter_path,
    find_ffmpeg,
    find_ffprobe,
    find_fonts_dir,
    get_services_data_root,
    load_theme_background,
    safe_resolve_under,
    sha256_file,
)
from media_common.ffmpeg_utils import get_binary_version, get_media_duration_ms, run_ffmpeg

DEFAULT_PORT = int(os.environ.get("VIDEO_SERVICE_PORT", "8021"))
DEFAULT_HOST = os.environ.get("VIDEO_SERVICE_HOST", "127.0.0.1")


def _resolve_subtitle_font_name() -> str:
    explicit = os.environ.get("SUBTITLE_FONT_NAME")
    if explicit:
        return explicit
    fonts_dir = find_fonts_dir()
    if fonts_dir is not None and (fonts_dir / "NotoSansSC-Subtitle-Medium.ttf").exists():
        return "Noto Sans SC Subtitle"
    return "Noto Sans SC"


DEFAULT_SUBTITLE_FONT = _resolve_subtitle_font_name()

PROFILES: dict[str, dict[str, Any]] = {
    "1080p30": {"width": 1920, "height": 1080, "fps": 30, "crf": 20, "preset": "medium"},
    "1080p25": {"width": 1920, "height": 1080, "fps": 25, "crf": 20, "preset": "medium"},
    "720p30": {"width": 1280, "height": 720, "fps": 30, "crf": 21, "preset": "medium"},
}

_SRT_TIME_RE = re.compile(r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _video_data_root() -> Path:
    env_dir = os.environ.get("VIDEO_PRODUCTION_DATA_ROOT")
    root = Path(env_dir).resolve() if env_dir else (get_services_data_root() / "video-production" / "data")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _visual_render_output_root() -> Path:
    env_dir = os.environ.get("VISUAL_RENDER_ROOT")
    base = Path(env_dir).resolve() if env_dir else (get_services_data_root() / "visual-render")
    return base / "output"


def _build_ass_filter(ass_path: Path) -> str:
    """Build FFmpeg ass filter string with explicit open-source fontsdir when available."""
    escaped_ass = escape_ffmpeg_filter_path(ass_path)
    fonts_dir = find_fonts_dir()
    if fonts_dir is not None:
        escaped_fonts = escape_ffmpeg_filter_path(fonts_dir)
        return f"ass='{escaped_ass}':fontsdir='{escaped_fonts}'"
    return f"ass='{escaped_ass}'"


def _srt_to_ass(
    srt_path: Path,
    ass_path: Path,
    width: int = 1920,
    height: int = 1080,
    font_name: str | None = None,
) -> int:
    """Convert UTF-8 SRT to ASS with open-source Noto Sans SC 44px soft-box styling for comfortable reading."""
    resolved_font = font_name or _resolve_subtitle_font_name()
    raw = srt_path.read_text(encoding="utf-8-sig")
    blocks = re.split(r"\r?\n\r?\n+", raw.strip())
    events: list[str] = []

    def _to_ass_ts(h: str, m: str, s: str, ms: str) -> str:
        cs = int(ms) // 10
        return f"{int(h)}:{m}:{s}.{cs:02d}"

    for blk in blocks:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        time_idx = 0 if "-->" in lines[0] else 1
        if time_idx >= len(lines):
            continue
        m = _SRT_TIME_RE.search(lines[time_idx])
        if not m:
            continue
        start_ass = _to_ass_ts(m.group(1), m.group(2), m.group(3), m.group(4))
        end_ass = _to_ass_ts(m.group(5), m.group(6), m.group(7), m.group(8))
        text_lines = lines[time_idx + 1 :]
        if not text_lines:
            continue
        ass_text = r"\N".join(t.replace("{", r"\{").replace("}", r"\}") for t in text_lines)
        events.append(f"Dialogue: 0,{start_ass},{end_ass},Default,,0,0,0,,{ass_text}")

    font_size = round(44 * (height / 1080.0))
    margin_v = round(38 * (height / 1080.0))
    margin_lr = round(88 * (width / 1920.0))
    box_pad = round(10 * (height / 1080.0))
    # BorderStyle=3 draws a clean translucent dark-slate backing box (#1E293B -> ABGR &H283B291E)
    # with crisp soft-white text (#F8FAFC -> ABGR &H00FCFAF8), legible on both light whiteboard and dark scenes.
    header = "\n".join(
        [
            "[Script Info]",
            "ScriptType: v4.00+",
            f"PlayResX: {width}",
            f"PlayResY: {height}",
            "ScaledBorderAndShadow: yes",
            "WrapStyle: 0",
            "",
            "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding",
            f"Style: Default,{resolved_font},{font_size},&H00FCFAF8,&H000000FF,&H283B291E,&H283B291E,"
            f"0,0,0,0,100,100,0,0,3,{box_pad},0,2,{margin_lr},{margin_lr},{margin_v},1",
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
            *events,
            "",
        ]
    )
    ass_path.parent.mkdir(parents=True, exist_ok=True)
    ass_path.write_text(header, encoding="utf-8")
    return len(events)


class TransitionSpec(BaseModel):
    type: Literal["cut", "fade"] = "cut"
    duration_ms: int = Field(default=0, ge=0, le=5000)


class TimelineSource(BaseModel):
    type: Literal["image", "frames", "video"]
    path: str = Field(..., min_length=1)


class TimelineScene(BaseModel):
    scene_id: str = Field(..., min_length=1)
    start_ms: int = Field(..., ge=0)
    duration_ms: int = Field(..., gt=0)
    source: TimelineSource
    transition_out: TransitionSpec | None = None


class TimelineAudio(BaseModel):
    path: str = Field(..., min_length=1)
    bgm_path: str | None = None
    bgm_gain_db: float = -22.0


class TimelineSubtitles(BaseModel):
    path: str = Field(..., min_length=1)
    mode: Literal["burn", "soft"] = "burn"


class TimelineDoc(BaseModel):
    lesson_id: str
    profile: str = "1080p30"
    audio: TimelineAudio
    subtitles: TimelineSubtitles | None = None
    scenes: list[TimelineScene] = Field(..., min_length=1)


class ComposeRequest(BaseModel):
    lesson_id: str = Field(..., min_length=1)
    timeline_path: str = "assets/timeline.json"
    output_path: str = "lesson.mp4"
    profile: str = "1080p30"


class AddSubtitlesRequest(BaseModel):
    lesson_id: str = Field(..., min_length=1)
    video_path: str = "video/lesson.mp4"
    subtitles_path: str = "assets/lesson.srt"
    mode: Literal["burn", "soft"] = "burn"
    output_path: str = "lesson_subtitled.mp4"


def _resolve_scene_source(lesson_dir: Path, source: TimelineSource) -> Path:
    """Resolve scene source under lesson_dir first, then visual-render/output for frames/video."""
    candidates: list[Path] = []
    try:
        candidates.append(safe_resolve_under(lesson_dir, source.path))
    except ValueError:
        pass
    if source.type in ("frames", "video", "image"):
        try:
            candidates.append(safe_resolve_under(_visual_render_output_root(), source.path))
        except ValueError:
            pass

    for cand in candidates:
        if source.type == "frames":
            # Check first frame matching printf pattern like frame_%05d.png
            try:
                first_name = cand.name % 1
            except TypeError:
                first_name = cand.name
            if (cand.parent / first_name).exists():
                return cand
        elif cand.exists():
            return cand

    raise ValueError(
        f"Scene source ({source.type}) not found for path '{source.path}' "
        f"(checked lesson dir and visual-render output)."
    )


def _validate_timeline(lesson_dir: Path, timeline: TimelineDoc) -> tuple[list[Path], Path, Path | None, list[str]]:
    errors: list[str] = []
    scenes = timeline.scenes
    if not scenes:
        raise ValueError("Timeline contains 0 scenes.")

    if scenes[0].start_ms != 0:
        errors.append(f"First scene '{scenes[0].scene_id}' must start at 0ms (got {scenes[0].start_ms}ms).")

    for i, sc in enumerate(scenes):
        if i > 0 and sc.start_ms < scenes[i - 1].start_ms:
            errors.append(f"Scenes are not sorted by start_ms at '{sc.scene_id}'.")
        if i < len(scenes) - 1:
            prev_end = sc.start_ms + sc.duration_ms
            nxt = scenes[i + 1]
            if nxt.start_ms > prev_end:
                errors.append(
                    f"Gap detected between '{sc.scene_id}' (end={prev_end}ms) and '{nxt.scene_id}' (start={nxt.start_ms}ms)."
                )
            overlap = prev_end - nxt.start_ms
            t_type = sc.transition_out.type if sc.transition_out else "cut"
            t_ms = sc.transition_out.duration_ms if sc.transition_out else 0
            if overlap == 0:
                if t_type != "cut" and t_ms > 0:
                    errors.append(
                        f"Scene '{sc.scene_id}' declares transition_out={t_ms}ms but has 0ms overlap with '{nxt.scene_id}'."
                    )
            else:
                if t_type == "cut" or t_ms != overlap:
                    errors.append(
                        f"Overlap between '{sc.scene_id}' and '{nxt.scene_id}' is {overlap}ms, "
                        f"but transition_out is type='{t_type}', duration_ms={t_ms}."
                    )

    if errors:
        raise ValueError("; ".join(errors))

    resolved_sources: list[Path] = []
    for sc in scenes:
        resolved_sources.append(_resolve_scene_source(lesson_dir, sc.source))

    audio_path = safe_resolve_under(lesson_dir, timeline.audio.path)
    if not audio_path.exists():
        raise ValueError(f"Audio file not found: {timeline.audio.path}")

    sub_path: Path | None = None
    if timeline.subtitles:
        sub_path = safe_resolve_under(lesson_dir, timeline.subtitles.path)
        if not sub_path.exists():
            raise ValueError(f"Subtitles file not found: {timeline.subtitles.path}")

    return resolved_sources, audio_path, sub_path, []


class _TaskManager:
    def __init__(self) -> None:
        self.tasks: dict[str, dict[str, Any]] = {}
        self.active_lessons: set[str] = set()

    def create_task(self, lesson_id: str) -> str:
        if lesson_id in self.active_lessons:
            raise HTTPException(
                status_code=409,
                detail=f"Lesson '{lesson_id}' already has an active video compose task running.",
            )
        task_id = f"VIDEO-{uuid.uuid4().hex[:8].upper()}"
        self.active_lessons.add(lesson_id)
        self.tasks[task_id] = {
            "task_id": task_id,
            "lesson_id": lesson_id,
            "status": "PENDING",
            "progress": 0.0,
            "error": None,
            "result": None,
            "created_at": _utc_now(),
            "finished_at": None,
        }
        return task_id

    def finish(self, task_id: str, status: str, result: dict[str, Any] | None = None, error: str | None = None) -> None:
        rec = self.tasks[task_id]
        rec["status"] = status
        rec["progress"] = 1.0 if status == "SUCCESS" else rec["progress"]
        rec["result"] = result
        rec["error"] = error
        rec["finished_at"] = _utc_now()
        self.active_lessons.discard(rec["lesson_id"])


tasks = _TaskManager()
app = FastAPI(title="Doc2Lecture Video Production Service (8021)", version="1.0.0")


def _compose_sync(
    task_id: str,
    lesson_dir: Path,
    timeline: TimelineDoc,
    resolved_sources: list[Path],
    audio_path: Path,
    sub_path: Path | None,
    output_mp4: Path,
    profile_name: str,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    prof = PROFILES.get(profile_name, PROFILES["1080p30"])
    width, height, fps = prof["width"], prof["height"], prof["fps"]

    work_dir = lesson_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    warnings: list[str] = []
    scene_reports: list[dict[str, Any]] = []
    ffmpeg_inputs: list[str] = []
    filter_parts: list[str] = []

    pad_color = load_theme_background("#FAF8F5")
    for idx, (sc, src_path) in enumerate(zip(timeline.scenes, resolved_sources, strict=True)):
        dur_s = sc.duration_ms / 1000.0
        if sc.source.type == "image":
            ffmpeg_inputs.extend(["-loop", "1", "-framerate", str(fps), "-t", f"{dur_s:.6f}", "-i", str(src_path)])
        elif sc.source.type == "frames":
            ffmpeg_inputs.extend(["-framerate", str(fps), "-i", str(src_path)])
        elif sc.source.type == "video":
            vid_dur_ms = get_media_duration_ms(src_path)
            if 0 < vid_dur_ms < sc.duration_ms:
                warnings.append(
                    f"Scene '{sc.scene_id}' video '{src_path.name}' ({vid_dur_ms}ms) < scene duration ({sc.duration_ms}ms); looping with -stream_loop -1."
                )
                ffmpeg_inputs.extend(["-stream_loop", "-1", "-i", str(src_path)])
            else:
                ffmpeg_inputs.extend(["-i", str(src_path)])

        filter_parts.append(
            f"[{idx}:v]trim=duration={dur_s:.6f},setpts=PTS-STARTPTS,"
            f"fps={fps},"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color={pad_color},"
            f"setsar=1,format=yuv420p[v{idx}]"
        )
        scene_reports.append(
            {
                "scene_id": sc.scene_id,
                "start_ms": sc.start_ms,
                "duration_ms": sc.duration_ms,
                "source_type": sc.source.type,
                "source_path": str(src_path),
                "transition_out": sc.transition_out.model_dump() if sc.transition_out else None,
            }
        )

    # Audio input index
    audio_idx = len(timeline.scenes)
    ffmpeg_inputs.extend(["-i", str(audio_path)])

    bgm_idx: int | None = None
    if timeline.audio.bgm_path:
        bgm_p = safe_resolve_under(lesson_dir, timeline.audio.bgm_path)
        if bgm_p.exists():
            bgm_idx = audio_idx + 1
            ffmpeg_inputs.extend(["-stream_loop", "-1", "-i", str(bgm_p)])

    soft_sub_idx: int | None = None
    ass_path: Path | None = None
    subtitle_cues = 0
    if sub_path is not None and timeline.subtitles is not None:
        if timeline.subtitles.mode == "burn":
            ass_path = work_dir / f"{task_id}_subtitles.ass"
            subtitle_cues = _srt_to_ass(sub_path, ass_path, width=width, height=height)
        else:
            soft_sub_idx = (bgm_idx + 1) if bgm_idx is not None else (audio_idx + 1)
            ffmpeg_inputs.extend(["-i", str(sub_path)])
            subtitle_cues = len(_SRT_TIME_RE.findall(sub_path.read_text(encoding="utf-8-sig")))

    # Chain scenes with exact zero-drift xfade / concat
    prev_label = "[v0]"
    cum_dur_s = timeline.scenes[0].duration_ms / 1000.0
    for i in range(1, len(timeline.scenes)):
        prev_sc = timeline.scenes[i - 1]
        curr_sc = timeline.scenes[i]
        t_ms = prev_sc.transition_out.duration_ms if prev_sc.transition_out else 0
        t_type = prev_sc.transition_out.type if prev_sc.transition_out else "cut"
        out_label = f"[vx{i}]"
        if t_type != "cut" and t_ms > 0:
            t_s = t_ms / 1000.0
            offset_s = max(0.0, cum_dur_s - t_s)
            filter_parts.append(
                f"{prev_label}[v{i}]xfade=transition=fade:duration={t_s:.6f}:offset={offset_s:.6f}{out_label}"
            )
            cum_dur_s = cum_dur_s + (curr_sc.duration_ms / 1000.0) - t_s
        else:
            filter_parts.append(f"{prev_label}[v{i}]concat=n=2:v=1:a=0{out_label}")
            cum_dur_s = cum_dur_s + (curr_sc.duration_ms / 1000.0)
        prev_label = out_label

    if ass_path is not None and subtitle_cues > 0:
        filter_parts.append(f"{prev_label}{_build_ass_filter(ass_path)}[vout]")
        final_v_label = "[vout]"
    else:
        final_v_label = prev_label

    if bgm_idx is not None:
        gain_db = timeline.audio.bgm_gain_db
        filter_parts.append(
            f"[{audio_idx}:a]aformat=sample_rates=48000:channel_layouts=stereo[a_nar];"
            f"[{bgm_idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,volume={gain_db}dB[a_bgm];"
            f"[a_nar][a_bgm]amix=inputs=2:duration=first:dropout_transition=2[aout]"
        )
        audio_map = "[aout]"
    else:
        audio_map = f"{audio_idx}:a"

    filter_complex = ";\n".join(filter_parts)
    filter_script = work_dir / f"{task_id}_filter.txt"
    filter_script.write_text(filter_complex, encoding="utf-8")

    use_nvenc = os.environ.get("VIDEO_USE_NVENC", "0") == "1"
    vcodec_args = (
        ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "20"]
        if use_nvenc
        else ["-c:v", "libx264", "-preset", prof["preset"], "-crf", str(prof["crf"])]
    )

    cmd: list[str] = [
        "-y",
        *ffmpeg_inputs,
        "-filter_complex_script",
        str(filter_script),
        "-map",
        final_v_label,
        "-map",
        audio_map,
    ]
    if soft_sub_idx is not None:
        cmd.extend(["-map", f"{soft_sub_idx}:0", "-c:s", "mov_text", "-metadata:s:s:0", "language=chi"])

    cmd.extend(
        [
            *vcodec_args,
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(fps),
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-t",
            f"{cum_dur_s:.6f}",
            "-movflags",
            "+faststart",
            str(output_mp4),
        ]
    )

    code, _, err = run_ffmpeg(cmd, timeout=900.0)
    if code != 0 or not output_mp4.exists():
        raise RuntimeError(f"FFmpeg compose failed (exit={code}): {err[-1200:]}")

    actual_dur_ms = get_media_duration_ms(output_mp4)
    expected_dur_ms = round(cum_dur_s * 1000)
    elapsed_s = round(time.perf_counter() - t0, 2)

    report = {
        "task_id": task_id,
        "lesson_id": timeline.lesson_id,
        "status": "SUCCESS",
        "profile": profile_name,
        "output_path": str(output_mp4),
        "output_sha256": sha256_file(output_mp4),
        "expected_duration_ms": expected_dur_ms,
        "actual_duration_ms": actual_dur_ms,
        "drift_ms": actual_dur_ms - expected_dur_ms,
        "subtitles": {
            "enabled": sub_path is not None,
            "mode": timeline.subtitles.mode if timeline.subtitles else None,
            "cues": subtitle_cues,
        },
        "scenes": scene_reports,
        "warnings": warnings,
        "elapsed_s": elapsed_s,
        "finished_at": _utc_now(),
    }
    report_path = output_mp4.parent / "lesson_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"output_path": str(output_mp4), "report_path": str(report_path), "report": report}


async def _run_compose_task(
    task_id: str,
    lesson_dir: Path,
    timeline: TimelineDoc,
    resolved_sources: list[Path],
    audio_path: Path,
    sub_path: Path | None,
    output_mp4: Path,
    profile_name: str,
) -> None:
    tasks.tasks[task_id]["status"] = "RUNNING"
    tasks.tasks[task_id]["progress"] = 0.1
    try:
        res = await asyncio.to_thread(
            _compose_sync,
            task_id,
            lesson_dir,
            timeline,
            resolved_sources,
            audio_path,
            sub_path,
            output_mp4,
            profile_name,
        )
        tasks.finish(task_id, "SUCCESS", result=res)
    except Exception as exc:
        tasks.finish(task_id, "FAILED", error=str(exc))


@app.get("/video/health")
async def video_health() -> dict[str, Any]:
    ffmpeg_ver = get_binary_version(find_ffmpeg())
    ffprobe_ver = get_binary_version(find_ffprobe())
    return {
        "status": "ok" if (ffmpeg_ver and ffprobe_ver) else "degraded",
        "service": "video-production",
        "data_root": str(_video_data_root()),
        "ffmpeg_version": ffmpeg_ver,
        "ffprobe_version": ffprobe_ver,
        "profiles": list(PROFILES.keys()),
    }


@app.post("/video/compose")
async def compose_video(req: ComposeRequest) -> dict[str, Any]:
    try:
        lesson_dir = safe_resolve_under(_video_data_root(), req.lesson_id)
        tl_path = safe_resolve_under(lesson_dir, req.timeline_path)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if not tl_path.exists():
        raise HTTPException(status_code=422, detail=f"Timeline file not found: {tl_path}")

    try:
        timeline = TimelineDoc.model_validate_json(tl_path.read_text(encoding="utf-8"))
        resolved_sources, audio_path, sub_path, _ = _validate_timeline(lesson_dir, timeline)
        output_mp4 = safe_resolve_under(lesson_dir / "video", req.output_path)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Invalid timeline or assets: {exc}") from exc

    profile_name = req.profile or timeline.profile
    if profile_name not in PROFILES:
        raise HTTPException(status_code=422, detail=f"Unsupported profile '{profile_name}' (allowed: {list(PROFILES)})")

    task_id = tasks.create_task(req.lesson_id)
    asyncio.create_task(
        _run_compose_task(
            task_id=task_id,
            lesson_dir=lesson_dir,
            timeline=timeline,
            resolved_sources=resolved_sources,
            audio_path=audio_path,
            sub_path=sub_path,
            output_mp4=output_mp4,
            profile_name=profile_name,
        )
    )
    return {"task_id": task_id, "status": "PENDING"}


@app.get("/video/tasks/{task_id}")
async def get_task_status(task_id: str) -> dict[str, Any]:
    rec = tasks.tasks.get(task_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Unknown task_id: {task_id}")
    return {
        "task_id": rec["task_id"],
        "lesson_id": rec["lesson_id"],
        "status": rec["status"],
        "progress": rec["progress"],
        "error": rec["error"],
        "created_at": rec["created_at"],
        "finished_at": rec["finished_at"],
    }


@app.get("/video/tasks/{task_id}/result")
async def get_task_result(task_id: str) -> dict[str, Any]:
    rec = tasks.tasks.get(task_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Unknown task_id: {task_id}")
    if rec["status"] != "SUCCESS":
        raise HTTPException(status_code=409, detail=f"Task {task_id} is not SUCCESS (status={rec['status']}, error={rec['error']}).")
    return rec["result"]


@app.post("/video/add-subtitles")
async def add_subtitles(req: AddSubtitlesRequest) -> dict[str, Any]:
    try:
        lesson_dir = safe_resolve_under(_video_data_root(), req.lesson_id)
        in_video = safe_resolve_under(lesson_dir, req.video_path)
        in_srt = safe_resolve_under(lesson_dir, req.subtitles_path)
        out_video = safe_resolve_under(lesson_dir / "video", req.output_path)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if not in_video.exists():
        raise HTTPException(status_code=422, detail=f"Video file not found: {in_video}")
    if not in_srt.exists():
        raise HTTPException(status_code=422, detail=f"Subtitles file not found: {in_srt}")

    out_video.parent.mkdir(parents=True, exist_ok=True)
    work_dir = lesson_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    if req.mode == "burn":
        ass_file = work_dir / f"addsub_{uuid.uuid4().hex[:6]}.ass"
        cues = _srt_to_ass(in_srt, ass_file, width=1920, height=1080)
        cmd = [
            "-y",
            "-i",
            str(in_video),
            "-vf",
            _build_ass_filter(ass_file),
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            "-movflags",
            "+faststart",
            str(out_video),
        ]
    else:
        cues = len(_SRT_TIME_RE.findall(in_srt.read_text(encoding="utf-8-sig")))
        cmd = [
            "-y",
            "-i",
            str(in_video),
            "-i",
            str(in_srt),
            "-map",
            "0:v",
            "-map",
            "0:a",
            "-map",
            "1:0",
            "-c:v",
            "copy",
            "-c:a",
            "copy",
            "-c:s",
            "mov_text",
            "-metadata:s:s:0",
            "language=chi",
            "-movflags",
            "+faststart",
            str(out_video),
        ]

    code, _, err = await asyncio.to_thread(run_ffmpeg, cmd, 600.0)
    if code != 0 or not out_video.exists():
        raise HTTPException(status_code=500, detail=f"FFmpeg add-subtitles failed: {err[-800:]}")

    return {
        "status": "SUCCESS",
        "lesson_id": req.lesson_id,
        "mode": req.mode,
        "subtitle_cues": cues,
        "output_path": str(out_video),
    }


def main() -> None:
    uvicorn.run(app, host=DEFAULT_HOST, port=DEFAULT_PORT, log_level="info")


if __name__ == "__main__":
    main()
