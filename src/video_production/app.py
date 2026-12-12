"""In-process Video Production Engine (zero HTTP server).

Validates timeline.json, composes image/frames/video scenes with zero-drift xfade transitions,
mixes narration audio (+ optional fixed-gain BGM), and renders burn-in (Noto Sans SC 44px) or soft subtitles.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from media_common.env import (
    escape_ffmpeg_filter_path,
    find_fonts_dir,
    load_theme_background,
    load_theme_palette,
    safe_resolve_under,
    sha256_file,
)
from media_common.ffmpeg_utils import (
    FILTER_COMPLEX_FILE_FLAG_LEGACY,
    FILTER_COMPLEX_FILE_FLAG_MODERN,
    get_ffmpeg_binary_cache_key,
    get_filter_complex_script_flag,
    get_media_duration_ms,
    remember_filter_complex_script_flag,
    run_ffmpeg,
)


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


_NVENC_AVAILABLE_CACHE: dict[tuple[str, int, int], bool] = {}


def _is_nvenc_available() -> bool:
    """Detect usable h264_nvenc GPU encoder once per FFmpeg binary (override via VIDEO_USE_NVENC=0|1|auto)."""
    env_val = os.environ.get("VIDEO_USE_NVENC", "auto").strip().lower()
    if env_val in ("0", "false", "off", "no"):
        return False
    if env_val in ("1", "true", "on", "yes"):
        return True
    key = get_ffmpeg_binary_cache_key()
    if key in _NVENC_AVAILABLE_CACHE:
        return _NVENC_AVAILABLE_CACHE[key]
    try:
        code, _, _ = run_ffmpeg(
            [
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=128x128:d=0.05",
                "-frames:v",
                "1",
                "-c:v",
                "h264_nvenc",
                "-f",
                "null",
                "-",
            ],
            timeout=8.0,
        )
        ok = code == 0
    except Exception:
        ok = False
    if key[1] != 0 or key[2] != 0:
        _NVENC_AVAILABLE_CACHE[key] = ok
    return ok


def _alternate_filter_complex_flag(current_flag: str, stderr: str) -> str | None:
    """Return the fallback filter_complex script flag when FFmpeg rejects the active option name."""
    low = (stderr or "").lower()
    if "unrecognized option" not in low and "option not found" not in low:
        return None
    if current_flag == FILTER_COMPLEX_FILE_FLAG_LEGACY and "filter_complex_script" in low:
        return FILTER_COMPLEX_FILE_FLAG_MODERN
    if current_flag == FILTER_COMPLEX_FILE_FLAG_MODERN and "/filter_complex" in low:
        return FILTER_COMPLEX_FILE_FLAG_LEGACY
    return None


def _build_compose_cmd(
    ffmpeg_inputs: list[str],
    filter_script: Path,
    final_v_label: str,
    audio_map: str,
    soft_sub_idx: int | None,
    vcodec_args: list[str],
    fps: int,
    cum_dur_s: float,
    output_mp4: Path,
    filter_complex_flag: str | None = None,
) -> list[str]:
    flag = filter_complex_flag or get_filter_complex_script_flag()
    cmd: list[str] = [
        "-hide_banner",
        "-y",
        *ffmpeg_inputs,
        flag,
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
            "-colorspace",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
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
    return cmd


def _local_now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _build_ass_filter(ass_path: Path) -> str:
    """Build FFmpeg ass filter string with explicit open-source fontsdir when available."""
    escaped_ass = escape_ffmpeg_filter_path(ass_path)
    fonts_dir = find_fonts_dir()
    if fonts_dir is not None:
        escaped_fonts = escape_ffmpeg_filter_path(fonts_dir)
        return f"ass='{escaped_ass}':fontsdir='{escaped_fonts}'"
    return f"ass='{escaped_ass}'"


def _parse_hex_rgb(hex_color: str, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    """Parse #RGB or #RRGGBB hex string into (R, G, B) integers."""
    s = hex_color.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        return fallback
    try:
        return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    except ValueError:
        return fallback


def _perceived_luminance(rgb: tuple[int, int, int]) -> float:
    r, g, b = rgb
    return 0.299 * r + 0.587 * g + 0.114 * b


def _rgb_to_ass_color(rgb: tuple[int, int, int], alpha: int = 0) -> str:
    """Convert (R, G, B) + alpha (0=opaque, 255=transparent) into ASS &HAABBGGRR."""
    r, g, b = rgb
    a = max(0, min(255, alpha))
    return f"&H{a:02X}{b:02X}{g:02X}{r:02X}"


def _resolve_subtitle_colors(
    bg_hex: str | None = None,
    text_hex: str | None = None,
) -> tuple[str, str, str]:
    """Resolve theme-adaptive borderless subtitle colors (Primary, Outline, Back) for ASS.

    Never renders a background box (BackColour is always fully transparent &HFF000000 and BorderStyle=1).
    - Light visual themes (luminance >= 140, e.g. #FAF8F5 warm whiteboard): dark ink matching theme text_primary
      (#1E293B) with a subtle canvas-matched halo (#FAF8F5) so text blends cleanly with zero box.
    - Dark visual themes (luminance < 140, e.g. #0F172A): bright ink (#F8FAFC / light text_primary) with a
      subtle dark canvas-matched halo.
    """
    palette = load_theme_palette() if (bg_hex is None or text_hex is None) else {}
    eff_bg_hex = (bg_hex or palette.get("background_primary") or "#FAF8F5").strip()
    eff_text_hex = (text_hex or palette.get("text_primary") or "#1E293B").strip()

    bg_rgb = _parse_hex_rgb(eff_bg_hex, (250, 248, 245))
    text_rgb = _parse_hex_rgb(eff_text_hex, (30, 41, 59))
    bg_lum = _perceived_luminance(bg_rgb)
    text_lum = _perceived_luminance(text_rgb)

    if bg_lum >= 140.0:
        # Light canvas -> enforce crisp dark charcoal ink
        if text_lum > 110.0:
            text_rgb = (30, 41, 59)  # #1E293B
    else:
        # Dark canvas -> enforce crisp bright ink
        if text_lum < 150.0:
            text_rgb = (248, 250, 252)  # #F8FAFC

    primary_ass = _rgb_to_ass_color(text_rgb, alpha=0)
    outline_ass = _rgb_to_ass_color(bg_rgb, alpha=0)
    back_ass = "&HFF000000"  # fully transparent, zero background box
    return primary_ass, outline_ass, back_ass


def _srt_to_ass(
    srt_path: Path,
    ass_path: Path,
    width: int = 1920,
    height: int = 1080,
    font_name: str | None = None,
    bg_hex: str | None = None,
    text_hex: str | None = None,
) -> int:
    """Convert UTF-8 SRT to ASS with theme-adaptive borderless Noto Sans SC typography (zero background box)."""
    resolved_font = font_name or _resolve_subtitle_font_name()
    primary_ass, outline_ass, back_ass = _resolve_subtitle_colors(bg_hex=bg_hex, text_hex=text_hex)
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
    margin_v = round(40 * (height / 1080.0))
    margin_lr = round(88 * (width / 1920.0))
    outline_px = max(1, round(2 * (height / 1080.0)))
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
            f"Style: Default,{resolved_font},{font_size},{primary_ass},&H000000FF,{outline_ass},{back_ass},"
            f"0,0,0,0,100,100,0,0,1,{outline_px},0,2,{margin_lr},{margin_lr},{margin_v},1",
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


def _source_exists(cand: Path, source_type: str) -> bool:
    if source_type == "frames":
        try:
            first_name = cand.name % 1
        except TypeError:
            first_name = cand.name
        return (cand.parent / first_name).exists()
    return cand.exists()


def _resolve_media_path(base_dir: Path, raw_path: str, source_type: str = "file") -> Path:
    """Resolve an absolute path or a relative path anchored at base_dir (or its parent)."""
    p = Path(raw_path)
    if p.is_absolute():
        if _source_exists(p, source_type):
            return p.resolve() if source_type != "frames" else p
        raise ValueError(f"Asset ({source_type}) not found at absolute path: {raw_path}")

    for root in (base_dir, base_dir.parent):
        try:
            cand = safe_resolve_under(root, raw_path)
        except ValueError:
            continue
        if _source_exists(cand, source_type):
            return cand

    raise ValueError(f"Asset ({source_type}) not found for path '{raw_path}' under '{base_dir}'.")


def _validate_timeline(base_dir: Path, timeline: TimelineDoc) -> tuple[list[Path], Path, Path | None, list[str]]:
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

    resolved_sources = [_resolve_media_path(base_dir, sc.source.path, sc.source.type) for sc in scenes]
    audio_path = _resolve_media_path(base_dir, timeline.audio.path)

    sub_path: Path | None = None
    if timeline.subtitles:
        sub_path = _resolve_media_path(base_dir, timeline.subtitles.path)

    return resolved_sources, audio_path, sub_path, []


def compose_video_sync(
    base_dir: Path,
    timeline: TimelineDoc,
    output_mp4: Path,
    profile_name: str | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Synchronously validate timeline and compose final MP4 via FFmpeg directly in-process."""
    t0 = time.perf_counter()
    resolved_sources, audio_path, sub_path, _ = _validate_timeline(base_dir, timeline)

    eff_profile = profile_name or timeline.profile
    if eff_profile not in PROFILES:
        raise ValueError(f"Unsupported profile '{eff_profile}' (allowed: {list(PROFILES)})")
    prof = PROFILES[eff_profile]
    width, height, fps = prof["width"], prof["height"], prof["fps"]

    run_id = f"VIDEO-{uuid.uuid4().hex[:8].upper()}"
    wdir = work_dir or (output_mp4.parent / "_work")
    wdir.mkdir(parents=True, exist_ok=True)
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
            f"setsar=1,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,"
            f"setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv[v{idx}]"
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

    audio_idx = len(timeline.scenes)
    ffmpeg_inputs.extend(["-i", str(audio_path)])

    bgm_idx: int | None = None
    if timeline.audio.bgm_path:
        try:
            bgm_p = _resolve_media_path(base_dir, timeline.audio.bgm_path)
            bgm_idx = audio_idx + 1
            ffmpeg_inputs.extend(["-stream_loop", "-1", "-i", str(bgm_p)])
        except ValueError:
            pass

    soft_sub_idx: int | None = None
    ass_path: Path | None = None
    subtitle_cues = 0
    if sub_path is not None and timeline.subtitles is not None:
        if timeline.subtitles.mode == "burn":
            ass_path = wdir / f"{run_id}_subtitles.ass"
            subtitle_cues = _srt_to_ass(sub_path, ass_path, width=width, height=height)
        else:
            soft_sub_idx = (bgm_idx + 1) if bgm_idx is not None else (audio_idx + 1)
            ffmpeg_inputs.extend(["-i", str(sub_path)])
            subtitle_cues = len(_SRT_TIME_RE.findall(sub_path.read_text(encoding="utf-8-sig")))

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
    filter_script = wdir / f"{run_id}_filter.txt"
    filter_script.write_text(filter_complex, encoding="utf-8", newline="\n")

    use_nvenc = _is_nvenc_available()
    cpu_vcodec = ["-c:v", "libx264", "-preset", prof["preset"], "-crf", str(prof["crf"])]
    nvenc_vcodec = ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "20"]
    vcodec_args = nvenc_vcodec if use_nvenc else cpu_vcodec
    filter_flag = get_filter_complex_script_flag()

    cmd = _build_compose_cmd(
        ffmpeg_inputs=ffmpeg_inputs,
        filter_script=filter_script,
        final_v_label=final_v_label,
        audio_map=audio_map,
        soft_sub_idx=soft_sub_idx,
        vcodec_args=vcodec_args,
        fps=fps,
        cum_dur_s=cum_dur_s,
        output_mp4=output_mp4,
        filter_complex_flag=filter_flag,
    )

    code, _, err = run_ffmpeg(cmd, timeout=900.0)
    if code != 0:
        alt_flag = _alternate_filter_complex_flag(filter_flag, err)
        if alt_flag is not None:
            filter_flag = alt_flag
            remember_filter_complex_script_flag(filter_flag)
            cmd = _build_compose_cmd(
                ffmpeg_inputs=ffmpeg_inputs,
                filter_script=filter_script,
                final_v_label=final_v_label,
                audio_map=audio_map,
                soft_sub_idx=soft_sub_idx,
                vcodec_args=vcodec_args,
                fps=fps,
                cum_dur_s=cum_dur_s,
                output_mp4=output_mp4,
                filter_complex_flag=filter_flag,
            )
            code, _, err = run_ffmpeg(cmd, timeout=900.0)

    if (code != 0 or not output_mp4.exists()) and use_nvenc:
        warnings.append("h264_nvenc encode failed at runtime; fell back to libx264 CPU encoder.")
        fallback_cmd = _build_compose_cmd(
            ffmpeg_inputs=ffmpeg_inputs,
            filter_script=filter_script,
            final_v_label=final_v_label,
            audio_map=audio_map,
            soft_sub_idx=soft_sub_idx,
            vcodec_args=cpu_vcodec,
            fps=fps,
            cum_dur_s=cum_dur_s,
            output_mp4=output_mp4,
            filter_complex_flag=filter_flag,
        )
        code, _, err = run_ffmpeg(fallback_cmd, timeout=900.0)

    if code != 0 or not output_mp4.exists():
        raise RuntimeError(f"FFmpeg compose failed (exit={code}): {err[-1200:]}")

    actual_dur_ms = get_media_duration_ms(output_mp4)
    expected_dur_ms = round(cum_dur_s * 1000)
    elapsed_s = round(time.perf_counter() - t0, 2)

    report = {
        "task_id": run_id,
        "lesson_id": timeline.lesson_id,
        "status": "SUCCESS",
        "profile": eff_profile,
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
        "finished_at": _local_now_iso(),
    }
    report_path = output_mp4.parent / "lesson_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
