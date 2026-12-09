"""Subprocess wrappers around ffmpeg / ffprobe with structured output."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from media_common.env import find_ffmpeg, find_ffprobe

FILTER_COMPLEX_FILE_FLAG_MODERN = "-/filter_complex"
FILTER_COMPLEX_FILE_FLAG_LEGACY = "-filter_complex_script"

_FFMPEG_RELEASE_VERSION_RE = re.compile(r"ffmpeg\s+version\s+n?(\d{1,2})\.(\d+)", re.IGNORECASE)
_LIBAVFILTER_VERSION_RE = re.compile(r"libavfilter\s+(\d+)\.\s*\d+", re.IGNORECASE)
_FILTER_COMPLEX_FLAG_CACHE: dict[tuple[str, int, int], str] = {}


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


def get_ffmpeg_binary_cache_key(binary_path: str | None = None) -> tuple[str, int, int]:
    """Return a (resolved_path, mtime_ns, size) cache key that auto-invalidates on binary replacement."""
    raw = binary_path or find_ffmpeg()
    p = Path(raw)
    if not p.exists():
        located = shutil.which(raw)
        if located:
            p = Path(located)
    try:
        resolved = p.resolve()
        st = resolved.stat()
        return (str(resolved), st.st_mtime_ns, st.st_size)
    except OSError:
        return (raw, 0, 0)


def clear_ffmpeg_capability_caches() -> None:
    """Clear process-level FFmpeg capability caches (useful after runtime install or in tests)."""
    _FILTER_COMPLEX_FLAG_CACHE.clear()


def remember_filter_complex_script_flag(flag: str, ffmpeg_bin: str | None = None) -> None:
    """Record a verified filter_complex file-input flag for the given FFmpeg binary."""
    if flag not in (FILTER_COMPLEX_FILE_FLAG_MODERN, FILTER_COMPLEX_FILE_FLAG_LEGACY):
        return
    key = get_ffmpeg_binary_cache_key(ffmpeg_bin)
    if key[1] != 0 or key[2] != 0:
        _FILTER_COMPLEX_FLAG_CACHE[key] = flag


def _infer_filter_complex_flag_from_version_text(version_output: str) -> str | None:
    """Infer `-/filter_complex` (FFmpeg 7.0+ / libavfilter >= 10) vs `-filter_complex_script` (< 7.0)."""
    if not version_output:
        return None
    m_ver = _FFMPEG_RELEASE_VERSION_RE.search(version_output)
    if m_ver:
        major = int(m_ver.group(1))
        return FILTER_COMPLEX_FILE_FLAG_MODERN if major >= 7 else FILTER_COMPLEX_FILE_FLAG_LEGACY
    m_lavfi = _LIBAVFILTER_VERSION_RE.search(version_output)
    if m_lavfi:
        lavfi_major = int(m_lavfi.group(1))
        return FILTER_COMPLEX_FILE_FLAG_MODERN if lavfi_major >= 10 else FILTER_COMPLEX_FILE_FLAG_LEGACY
    return None


def _probe_filter_complex_script_flag_via_lavfi(ffmpeg_bin: str) -> str | None:
    """Directly test `-/filter_complex` then `-filter_complex_script` with a 1-frame null filtergraph."""
    try:
        with tempfile.TemporaryDirectory(prefix="d2l_ffprobe_") as tmp_dir:
            probe_script = Path(tmp_dir) / "probe_filter.txt"
            probe_script.write_text("[0:v]null[v]\n", encoding="utf-8", newline="\n")
            for candidate in (FILTER_COMPLEX_FILE_FLAG_MODERN, FILTER_COMPLEX_FILE_FLAG_LEGACY):
                code, _, _ = run_cmd(
                    [
                        ffmpeg_bin,
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        "color=c=black:s=16x16:d=0.1",
                        candidate,
                        str(probe_script),
                        "-map",
                        "[v]",
                        "-frames:v",
                        "1",
                        "-f",
                        "null",
                        "-",
                    ],
                    timeout=10.0,
                )
                if code == 0:
                    return candidate
    except Exception:
        return None
    return None


def get_filter_complex_script_flag(ffmpeg_bin: str | None = None, *, refresh: bool = False) -> str:
    """Detect whether the active FFmpeg binary uses `-/filter_complex` (7.0+/8.x/9.x) or `-filter_complex_script` (<7.0).

    Probes the actual binary first (works across release builds, BtbN/gyan git builds, and Windows paths),
    falling back to `-version` / `libavfilter` / `-h long` inspection when `lavfi` is unavailable.
    Results are cached per `(resolved_path, mtime_ns, size)` so in-place FFmpeg upgrades auto-refresh.
    """
    binary = ffmpeg_bin or find_ffmpeg()
    key = get_ffmpeg_binary_cache_key(binary)
    if not refresh and key in _FILTER_COMPLEX_FLAG_CACHE:
        return _FILTER_COMPLEX_FLAG_CACHE[key]

    probed = _probe_filter_complex_script_flag_via_lavfi(binary)
    if probed is not None:
        if key[1] != 0 or key[2] != 0:
            _FILTER_COMPLEX_FLAG_CACHE[key] = probed
        return probed

    try:
        code, out, err = run_cmd([binary, "-version"], timeout=10.0)
        if code == 0:
            inferred = _infer_filter_complex_flag_from_version_text(out or err)
            if inferred is not None:
                if key[1] != 0 or key[2] != 0:
                    _FILTER_COMPLEX_FLAG_CACHE[key] = inferred
                return inferred
    except Exception:
        pass

    try:
        code, out, err = run_cmd([binary, "-hide_banner", "-h", "long"], timeout=10.0)
        if code == 0:
            help_text = f"{out}\n{err}"
            inferred = (
                FILTER_COMPLEX_FILE_FLAG_LEGACY
                if "filter_complex_script" in help_text
                else FILTER_COMPLEX_FILE_FLAG_MODERN
            )
            if key[1] != 0 or key[2] != 0:
                _FILTER_COMPLEX_FLAG_CACHE[key] = inferred
            return inferred
    except Exception:
        pass

    return FILTER_COMPLEX_FILE_FLAG_MODERN


def run_ffmpeg(args: list[str], timeout: float = 600.0) -> tuple[int, str, str]:
    ffmpeg = find_ffmpeg()
    return run_cmd([ffmpeg, *args], timeout=timeout)
