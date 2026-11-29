"""Environment discovery, path sandboxing, and hashing helpers."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path


def get_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def get_services_data_root() -> Path:
    env_val = os.environ.get("D2L_SERVICES_DATA_ROOT")
    if env_val:
        return Path(env_val).resolve()
    return (get_repo_root() / "services_data").resolve()


def get_models_root() -> Path:
    env_val = os.environ.get("D2L_MODELS_ROOT")
    if env_val:
        return Path(env_val).resolve()
    return (get_repo_root() / "models").resolve()


def _find_ffmpeg_binary(name: str, env_var: str) -> str:
    explicit = os.environ.get(env_var)
    if explicit and Path(explicit).exists():
        return str(Path(explicit))

    found = shutil.which(name)
    if found:
        return found

    # Common Windows install locations (including user Workspace essentials builds)
    home = Path.home()
    candidates: list[Path] = []
    for base in [home / "Workspace", Path("C:/ffmpeg"), Path("C:/Program Files/ffmpeg")]:
        if base.exists():
            candidates.extend(base.glob(f"**/bin/{name}.exe"))
            direct = base / f"{name}.exe"
            if direct.exists():
                candidates.append(direct)

    for cand in candidates:
        if cand.exists():
            return str(cand)

    return name


def find_ffmpeg() -> str:
    return _find_ffmpeg_binary("ffmpeg", "FFMPEG_PATH")


def find_ffprobe() -> str:
    return _find_ffmpeg_binary("ffprobe", "FFPROBE_PATH")


def find_chrome() -> str | None:
    explicit = os.environ.get("CHROME_PATH") or os.environ.get("PLAYWRIGHT_CHROME_PATH")
    if explicit and Path(explicit).exists():
        return str(Path(explicit))

    candidates = [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path.home() / r"AppData\Local\Google\Chrome\Application\chrome.exe",
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    for cand in candidates:
        if cand.exists():
            return str(cand)

    for bin_name in ("chrome", "google-chrome", "chromium", "msedge"):
        found = shutil.which(bin_name)
        if found:
            return found
    return None


def safe_resolve_under(root: Path, rel_or_abs: str | Path) -> Path:
    """Resolve a path and enforce that it stays strictly inside `root`."""
    root_resolved = root.resolve()
    candidate = Path(rel_or_abs)
    if not candidate.is_absolute():
        candidate = root_resolved / candidate
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"Path '{rel_or_abs}' escapes allowed root '{root_resolved}'.") from exc
    return resolved


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def escape_ffmpeg_filter_path(path: Path) -> str:
    """Escape a filesystem path for FFmpeg libavfilter options (e.g. subtitles='...')."""
    posix = path.resolve().as_posix()
    # Escape backslashes, colons (Windows drive letter C:), and single quotes
    posix = posix.replace("\\", "/").replace(":", r"\:").replace("'", r"\'")
    return posix


def _dir_has_font_files(directory: Path) -> bool:
    if not directory.exists() or not directory.is_dir():
        return False
    return any(
        p.is_file() and p.suffix.lower() in (".ttf", ".otf", ".ttc", ".woff2")
        for p in directory.iterdir()
    )


def find_fonts_dir() -> Path | None:
    """Locate bundled open-source fonts (Noto Sans SC / Inter / JetBrains Mono) for offline rendering."""
    explicit = os.environ.get("D2L_FONTS_DIR")
    if explicit:
        cand = Path(explicit).resolve()
        if _dir_has_font_files(cand):
            return cand

    repo_root = get_repo_root()
    data_root = get_services_data_root()
    candidates = [
        repo_root / "assets" / "fonts",
        data_root / "fonts",
    ]
    for cand in candidates:
        if _dir_has_font_files(cand):
            return cand.resolve()

    motion_projects = data_root / "motion-render" / "projects"
    if motion_projects.exists():
        for proj_fonts in sorted(motion_projects.glob("*/assets/fonts")):
            if _dir_has_font_files(proj_fonts):
                return proj_fonts.resolve()

    return None


def load_theme_palette() -> dict[str, str]:
    """Read palette hex colors from configs/course_style_guide.json."""
    style_path = get_repo_root() / "configs" / "course_style_guide.json"
    if style_path.exists():
        try:
            data = json.loads(style_path.read_text(encoding="utf-8"))
            palette = data.get("palette", {})
            if isinstance(palette, dict):
                return {
                    str(k): str(v).strip()
                    for k, v in palette.items()
                    if isinstance(v, str) and v.strip().startswith("#") and len(v.strip()) in (4, 7)
                }
        except Exception:
            pass
    return {}


def load_theme_background(default: str = "#FAF8F5") -> str:
    """Read background_primary hex color from configs/course_style_guide.json."""
    bg = load_theme_palette().get("background_primary", "")
    if bg:
        return bg
    return default
