"""Subprocess wrappers around ffmpeg / ffprobe with structured output."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from media_common.env import find_ffmpeg, find_ffprobe


def run_cmd(
    args: list[str],
    timeout: float = 600.0,
    cwd: Path | None = None,
) -> tuple[int, str, str]:
    proc = subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def get_binary_version(binary_path: str) -> str | None:
    try:
        code, out, err = run_cmd([binary_path, "-version"], timeout=10.0)
        if code != 0:
            return None
        first_line = (out or err).splitlines()[0].strip() if (out or err) else "ok"
        return first_line
    except Exception:
        return None


def ffprobe_json(media_path: Path, timeout: float = 30.0) -> dict[str, Any]:
    ffprobe = find_ffprobe()
    code, out, err = run_cmd(
        [
            ffprobe,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(media_path),
        ],
        timeout=timeout,
    )
    if code != 0:
        raise RuntimeError(f"ffprobe failed for {media_path}: {err.strip() or out.strip()}")
    return json.loads(out) if out.strip() else {}


def parse_fps(rate_str: str | None) -> float:
    if not rate_str or rate_str == "0/0":
        return 0.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 3) if d != 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(rate_str), 3)
    except ValueError:
        return 0.0


def get_media_duration_ms(media_path: Path) -> int:
    info = ffprobe_json(media_path)
    fmt = info.get("format", {})
    dur_str = fmt.get("duration")
    if dur_str is not None:
        return max(0, round(float(dur_str) * 1000))
    for st in info.get("streams", []):
        if st.get("duration") is not None:
            return max(0, round(float(st["duration"]) * 1000))
    return 0


def run_ffmpeg(args: list[str], timeout: float = 600.0) -> tuple[int, str, str]:
    ffmpeg = find_ffmpeg()
    return run_cmd([ffmpeg, *args], timeout=timeout)
