"""One-click Windows runtime component installer (FFmpeg/FFprobe, Playwright Chromium, open-source fonts).

All managed binaries and fonts live inside `services_data/` (`services_data/bin/` and
`services_data/fonts/`) so fresh machines work out of the box without admin privileges
or global PATH edits.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

import httpx

from media_common.env import (
    find_chrome,
    find_ffmpeg,
    find_ffprobe,
    find_fonts_dir,
    find_node,
    find_npm,
    find_playwright_chromium,
    get_managed_bin_dir,
    get_repo_root,
    get_services_data_root,
)
from media_common.ffmpeg_utils import (
    clear_ffmpeg_capability_caches,
    get_binary_version,
    get_filter_complex_script_flag,
)

ProgressCallback = Callable[[str, int], None]


@dataclass(frozen=True)
class FontAssetSpec:
    filename: str
    urls: tuple[str, ...]


REQUIRED_FONT_SPECS: tuple[FontAssetSpec, ...] = (
    FontAssetSpec(
        filename="NotoSansSC-VF.ttf",
        urls=(
            "https://cdn.jsdelivr.net/gh/google/fonts@main/ofl/notosanssc/NotoSansSC%5Bwght%5D.ttf",
            "https://raw.githubusercontent.com/google/fonts/main/ofl/notosanssc/NotoSansSC%5Bwght%5D.ttf",
        ),
    ),
    FontAssetSpec(
        filename="NotoSerifSC-VF.ttf",
        urls=(
            "https://cdn.jsdelivr.net/gh/google/fonts@main/ofl/notoserifsc/NotoSerifSC%5Bwght%5D.ttf",
            "https://raw.githubusercontent.com/google/fonts/main/ofl/notoserifsc/NotoSerifSC%5Bwght%5D.ttf",
        ),
    ),
    FontAssetSpec(
        filename="Google-Inter-opsz-wght-.ttf",
        urls=(
            "https://cdn.jsdelivr.net/gh/google/fonts@main/ofl/inter/Inter%5Bopsz%2Cwght%5D.ttf",
            "https://raw.githubusercontent.com/google/fonts/main/ofl/inter/Inter%5Bopsz%2Cwght%5D.ttf",
        ),
    ),
    FontAssetSpec(
        filename="Google-Inter-Italic-opsz-wght-.ttf",
        urls=(
            "https://cdn.jsdelivr.net/gh/google/fonts@main/ofl/inter/Inter-Italic%5Bopsz%2Cwght%5D.ttf",
            "https://raw.githubusercontent.com/google/fonts/main/ofl/inter/Inter-Italic%5Bopsz%2Cwght%5D.ttf",
        ),
    ),
    FontAssetSpec(
        filename="Google-JetBrainsMono-wght-.ttf",
        urls=(
            "https://cdn.jsdelivr.net/gh/google/fonts@main/ofl/jetbrainsmono/JetBrainsMono%5Bwght%5D.ttf",
            "https://raw.githubusercontent.com/google/fonts/main/ofl/jetbrainsmono/JetBrainsMono%5Bwght%5D.ttf",
        ),
    ),
    FontAssetSpec(
        filename="Google-JetBrainsMono-Italic-wght-.ttf",
        urls=(
            "https://cdn.jsdelivr.net/gh/google/fonts@main/ofl/jetbrainsmono/JetBrainsMono-Italic%5Bwght%5D.ttf",
            "https://raw.githubusercontent.com/google/fonts/main/ofl/jetbrainsmono/JetBrainsMono-Italic%5Bwght%5D.ttf",
        ),
    ),
)

SUBTITLE_STATIC_FONT_NAME = "NotoSansSC-Subtitle-Medium.ttf"
SUBTITLE_FONT_FAMILY = "Noto Sans SC Subtitle"

WINDOWS_FFMPEG_ZIP_URLS: tuple[str, ...] = (
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
)

_VALID_FONT_MAGICS = (b"\x00\x01\x00\x00", b"OTTO", b"true", b"ttcf")
REMOTION_REQUIRED_PACKAGES: tuple[str, ...] = (
    "remotion",
    "@remotion/bundler",
    "@remotion/renderer",
    "@remotion/paths",
    "@remotion/layout-utils",
    "react",
    "react-dom",
    "esbuild",
)
SUPPORTED_RUNTIME_COMPONENTS: tuple[str, ...] = ("ffmpeg", "playwright", "fonts", "remotion")


def _emit(cb: ProgressCallback | None, msg: str, progress: int) -> None:
    if cb is not None:
        cb(msg, max(0, min(100, int(progress))))


def is_playwright_package_installed() -> bool:
    try:
        import playwright  # noqa: F401

        return True
    except ImportError:
        return False


def get_motion_render_dir(repo_root: Path | None = None) -> Path:
    root = repo_root if repo_root is not None else get_repo_root()
    return root / "src" / "motion_render"


def _missing_remotion_packages(motion_dir: Path) -> list[str]:
    node_modules_dir = motion_dir / "node_modules"
    missing: list[str] = []
    for pkg in REMOTION_REQUIRED_PACKAGES:
        pkg_json = node_modules_dir.joinpath(*pkg.split("/"), "package.json")
        if not pkg_json.is_file():
            missing.append(pkg)
    return missing


def inspect_remotion_deps(repo_root: Path | None = None) -> dict[str, object]:
    """Inspect Node.js, native Remotion runner (`src/motion_render/runner.mjs`), and required npm packages."""
    motion_dir = get_motion_render_dir(repo_root)
    runner_script = motion_dir / "runner.mjs"
    pkg_json = motion_dir / "package.json"
    node_bin = find_node()
    npm_bin = find_npm()
    runner_exists = runner_script.is_file() and pkg_json.is_file()
    missing_pkgs = _missing_remotion_packages(motion_dir) if runner_exists else []

    ok = bool(node_bin and runner_exists and not missing_pkgs)
    if not node_bin:
        detail = "未检测到 Node.js（Pro 模式 Remotion 动效需要 Node.js 20+）"
    elif not runner_exists:
        detail = f"原生 Remotion 渲染器缺失：{runner_script}"
    elif missing_pkgs:
        detail = (
            f"缺少 Remotion 动效引擎 Node 依赖（{', '.join(missing_pkgs)}）；"
            f"请在 Web UI 点击「一键安装缺失组件」，或在 `{motion_dir}` 执行 `npm install --omit=dev`"
        )
    else:
        detail = f"node={node_bin} | runner.mjs=ok | deps=ok ({len(REMOTION_REQUIRED_PACKAGES)} pkgs)"

    return {
        "ok": ok,
        "detail": detail,
        "node_bin": node_bin,
        "npm_bin": npm_bin,
        "motion_dir": str(motion_dir),
        "runner_exists": runner_exists,
        "missing_packages": missing_pkgs,
        "installable": bool(node_bin and npm_bin and runner_exists and missing_pkgs),
    }


def detect_missing_runtime_components(repo_root: Path | None = None) -> list[str]:
    """Return missing base runtime components among ['ffmpeg', 'playwright', 'fonts', 'remotion']."""
    missing: list[str] = []

    ffmpeg_ok = bool(get_binary_version(find_ffmpeg())) and bool(get_binary_version(find_ffprobe()))
    if not ffmpeg_ok:
        missing.append("ffmpeg")

    browser_ok = is_playwright_package_installed() and bool(find_chrome() or find_playwright_chromium())
    if not browser_ok:
        missing.append("playwright")

    fonts_dir = find_fonts_dir()
    fonts_ok = False
    if fonts_dir is not None:
        has_sans = any((fonts_dir / n).exists() for n in ("NotoSansSC-VF.ttf", "NotoSansSC-Regular.ttf", "NotoSansSC-Medium.otf"))
        has_inter = any((fonts_dir / n).exists() for n in ("Google-Inter-opsz-wght-.ttf", "Inter-Regular.ttf"))
        has_mono = any((fonts_dir / n).exists() for n in ("Google-JetBrainsMono-wght-.ttf", "JetBrainsMono-Regular.ttf"))
        fonts_ok = has_sans and has_inter and has_mono
    if not fonts_ok:
        missing.append("fonts")

    rem_info = inspect_remotion_deps(repo_root=repo_root)
    if rem_info["installable"]:
        missing.append("remotion")

    return missing


def _validate_font_bytes(path: Path) -> bool:
    try:
        if not path.exists() or path.stat().st_size < 10_000:
            return False
        with path.open("rb") as f:
            magic = f.read(4)
        return magic in _VALID_FONT_MAGICS
    except OSError:
        return False


def _download_with_mirrors(
    urls: tuple[str, ...],
    dest_path: Path,
    *,
    label: str,
    timeout: float = 180.0,
    on_bytes: Callable[[int, int], None] | None = None,
) -> str:
    """Download a file to `dest_path` atomically, trying each mirror URL in order."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    headers = {"User-Agent": "Doc2Lecture-Setup/1.0"}

    for url in urls:
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
        try:
            with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(timeout, connect=20.0)) as client:
                with client.stream("GET", url, headers=headers) as resp:
                    resp.raise_for_status()
                    total = int(resp.headers.get("content-length") or 0)
                    written = 0
                    with tmp_path.open("wb") as fh:
                        for chunk in resp.iter_bytes(chunk_size=131072):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            written += len(chunk)
                            if on_bytes is not None:
                                on_bytes(written, total)
            if written <= 0:
                raise RuntimeError(f"Empty response from {url}")
            os.replace(tmp_path, dest_path)
            return url
        except Exception as exc:
            last_err = exc
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
    raise RuntimeError(f"下载 {label} 失败（已尝试 {len(urls)} 个镜像源）：{last_err}")


def _extract_ffmpeg_from_zip(zip_path: Path, bin_dir: Path) -> tuple[Path, Path]:
    """Extract ffmpeg.exe & ffprobe.exe from a portable Windows FFmpeg archive into `bin_dir`."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    found_ffmpeg: str | None = None
    found_ffprobe: str | None = None

    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.namelist():
            low = member.replace("\\", "/").lower()
            if low.endswith("/ffmpeg.exe") or low == "ffmpeg.exe":
                found_ffmpeg = member
            elif low.endswith("/ffprobe.exe") or low == "ffprobe.exe":
                found_ffprobe = member

        if not found_ffmpeg or not found_ffprobe:
            raise RuntimeError("压缩包内未找到 ffmpeg.exe 或 ffprobe.exe。")

        extracted: dict[str, Path] = {}
        for bin_name, member in (("ffmpeg.exe", found_ffmpeg), ("ffprobe.exe", found_ffprobe)):
            target = bin_dir / bin_name
            tmp_target = bin_dir / f".{bin_name}.tmp"
            with zf.open(member, "r") as src, tmp_target.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            os.replace(tmp_target, target)
            extracted[bin_name] = target

    return extracted["ffmpeg.exe"], extracted["ffprobe.exe"]


def install_ffmpeg_windows(
    *,
    bin_dir: Path | None = None,
    urls: tuple[str, ...] = WINDOWS_FFMPEG_ZIP_URLS,
    on_progress: ProgressCallback | None = None,
    base_pct: int = 5,
    span_pct: int = 35,
) -> dict[str, str]:
    """Download and install portable Windows FFmpeg + FFprobe into `services_data/bin/`."""
    if os.name != "nt":
        raise RuntimeError("当前一键 FFmpeg 下载仅面向 Windows；Linux/macOS 请使用系统包管理器安装 ffmpeg。")

    target_bin_dir = (bin_dir or get_managed_bin_dir()).resolve()
    existing_ff = find_ffmpeg()
    existing_fp = find_ffprobe()
    ver_ff = get_binary_version(existing_ff)
    ver_fp = get_binary_version(existing_fp)
    if ver_ff and ver_fp:
        _emit(on_progress, f"✓ 检测到本机已有 FFmpeg：{ver_ff}", base_pct + span_pct)
        return {"ffmpeg": existing_ff, "ffprobe": existing_fp, "version": ver_ff}

    _emit(on_progress, "正在下载便携版 Windows FFmpeg + FFprobe（含 libass 字幕支持，约 80~100MB）...", base_pct)
    last_reported = [-1]

    with tempfile.TemporaryDirectory(prefix="d2l_ffmpeg_") as tmp_dir:
        zip_path = Path(tmp_dir) / "ffmpeg.zip"

        def _on_bytes(done: int, total: int) -> None:
            if total > 0:
                frac = min(1.0, done / float(total))
                pct = base_pct + int(frac * (span_pct * 0.8))
                mb_done = done / (1024 * 1024)
                mb_tot = total / (1024 * 1024)
                if pct >= last_reported[0] + 4:
                    last_reported[0] = pct
                    _emit(on_progress, f"正在下载 FFmpeg：{mb_done:.1f} / {mb_tot:.1f} MB ...", pct)

        used_url = _download_with_mirrors(
            urls,
            zip_path,
            label="Windows FFmpeg",
            timeout=300.0,
            on_bytes=_on_bytes,
        )
        _emit(on_progress, f"下载完成（源：{used_url}），正在解压 ffmpeg.exe 与 ffprobe.exe 到 {target_bin_dir} ...", base_pct + int(span_pct * 0.85))
        ff_exe, fp_exe = _extract_ffmpeg_from_zip(zip_path, target_bin_dir)

    installed_ver = get_binary_version(str(ff_exe))
    if not installed_ver or not get_binary_version(str(fp_exe)):
        raise RuntimeError(f"FFmpeg 解压后校验失败：{ff_exe}")

    clear_ffmpeg_capability_caches()
    filter_flag = get_filter_complex_script_flag(str(ff_exe), refresh=True)
    _emit(on_progress, f"✓ FFmpeg 安装就绪：{installed_ver}（{ff_exe}，滤镜参数：{filter_flag}）", base_pct + span_pct)
    return {
        "ffmpeg": str(ff_exe),
        "ffprobe": str(fp_exe),
        "version": installed_ver,
        "filter_complex_flag": filter_flag,
    }


def install_playwright_chromium(
    *,
    on_progress: ProgressCallback | None = None,
    base_pct: int = 40,
    span_pct: int = 25,
) -> dict[str, str]:
    """Install Playwright Chromium if no Chrome/Edge or Playwright browser is available."""
    if not is_playwright_package_installed():
        raise RuntimeError("当前 Python 环境未安装 playwright 包，请先在项目根目录执行 `uv sync`。")

    existing = find_chrome() or find_playwright_chromium()
    if existing:
        _emit(on_progress, f"✓ 检测到可用浏览器：{existing}", base_pct + span_pct)
        return {"browser_path": existing, "source": "existing"}

    _emit(on_progress, "未检测到本机 Chrome/Edge，正在运行 `playwright install chromium` 下载无头渲染浏览器...", base_pct + 2)
    proc = subprocess.run(
        [sys.executable, "-m", "playwright", "install", "chromium"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600.0,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise RuntimeError(f"playwright install chromium 失败（退出码 {proc.returncode}）：{detail}")

    installed = find_playwright_chromium() or find_chrome() or "playwright-chromium"
    _emit(on_progress, f"✓ Playwright Chromium 安装就绪：{installed}", base_pct + span_pct)
    return {"browser_path": installed, "source": "playwright"}


def build_static_subtitle_font(vf_font_path: Path, out_path: Path) -> bool:
    """Instantiate static Medium (wght=500) Noto Sans SC Subtitle font for FFmpeg libass."""
    if not vf_font_path.exists():
        return False
    try:
        from fontTools.ttLib import TTFont
        from fontTools.varLib.instancer import instantiateVariableFont
    except ImportError:
        return False

    tt = TTFont(str(vf_font_path))
    if "fvar" not in tt:
        tt.close()
        return False

    try:
        static_font = instantiateVariableFont(tt, {"wght": 500}, inplace=False)
        name_table = static_font["name"]
        ps_name = "NotoSansSCSubtitle-Medium"
        full_name = f"{SUBTITLE_FONT_FAMILY} Medium"
        replacements = {
            1: SUBTITLE_FONT_FAMILY,
            2: "Regular",
            4: full_name,
            6: ps_name,
            16: SUBTITLE_FONT_FAMILY,
            17: "Medium",
        }
        for rec in list(name_table.names):
            if rec.nameID in replacements:
                name_table.setName(
                    replacements[rec.nameID],
                    rec.nameID,
                    rec.platformID,
                    rec.platEncID,
                    rec.langID,
                )
        # Ensure standard Windows Unicode BMP + Mac Roman name records exist for libass/fontconfig
        for nid, val in replacements.items():
            name_table.setName(val, nid, 3, 1, 0x0409)
            name_table.setName(val, nid, 1, 0, 0)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = out_path.with_suffix(".ttf.tmp")
        static_font.save(str(tmp_out))
        static_font.close()
        os.replace(tmp_out, out_path)
        return _validate_font_bytes(out_path)
    finally:
        tt.close()


def install_open_source_fonts(
    *,
    fonts_dir: Path | None = None,
    specs: tuple[FontAssetSpec, ...] = REQUIRED_FONT_SPECS,
    on_progress: ProgressCallback | None = None,
    base_pct: int = 65,
    span_pct: int = 33,
) -> dict[str, object]:
    """Download bundled open-source fonts (Noto Sans SC / Serif SC / Inter / JetBrains Mono) + static subtitle font."""
    target_dir = (fonts_dir or (get_services_data_root() / "fonts")).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    downloaded: list[str] = []
    reused: list[str] = []
    total = len(specs)

    for idx, spec in enumerate(specs, start=1):
        dest = target_dir / spec.filename
        step_pct = base_pct + int(((idx - 1) / max(1, total)) * (span_pct * 0.85))
        if _validate_font_bytes(dest):
            reused.append(spec.filename)
            _emit(on_progress, f"[{idx}/{total}] 复用已有字体：{spec.filename}", step_pct)
            continue

        _emit(on_progress, f"[{idx}/{total}] 正在下载开源字体 {spec.filename} ...", step_pct)
        _download_with_mirrors(spec.urls, dest, label=spec.filename, timeout=180.0)
        if not _validate_font_bytes(dest):
            try:
                dest.unlink()
            except OSError:
                pass
            raise RuntimeError(f"下载的字体文件校验无效：{spec.filename}")
        downloaded.append(spec.filename)

    sub_font_path = target_dir / SUBTITLE_STATIC_FONT_NAME
    vf_path = target_dir / "NotoSansSC-VF.ttf"
    static_sub_ready = _validate_font_bytes(sub_font_path)
    if not static_sub_ready and vf_path.exists():
        _emit(on_progress, "正在生成 FFmpeg 字幕专用静态中等字重字体 NotoSansSC-Subtitle-Medium.ttf ...", base_pct + int(span_pct * 0.9))
        try:
            static_sub_ready = build_static_subtitle_font(vf_path, sub_font_path)
            if static_sub_ready:
                downloaded.append(SUBTITLE_STATIC_FONT_NAME)
        except Exception as exc:
            _emit(on_progress, f"⚠ 静态字幕字体生成失败（将自动使用 Noto Sans SC 回退）：{exc}", base_pct + span_pct)

    _emit(
        on_progress,
        f"✓ 开源字体就绪：{target_dir}（新下载 {len(downloaded)} 项，复用 {len(reused)} 项）",
        base_pct + span_pct,
    )
    return {
        "fonts_dir": str(target_dir),
        "downloaded": downloaded,
        "reused": reused,
        "static_subtitle_font_ready": static_sub_ready,
    }


def install_remotion_deps(
    *,
    motion_dir: Path | None = None,
    on_progress: ProgressCallback | None = None,
    base_pct: int = 80,
    span_pct: int = 18,
) -> dict[str, object]:
    """Install required Node.js dependencies for the native Doc2Lecture Remotion renderer."""
    target_dir = (motion_dir or get_motion_render_dir()).resolve()
    pkg_json = target_dir / "package.json"
    if not pkg_json.is_file():
        raise RuntimeError(f"未找到原生 Remotion 引擎依赖清单：{pkg_json}")

    node_bin = find_node()
    npm_bin = find_npm()
    if not node_bin or not npm_bin:
        raise RuntimeError("未检测到 Node.js / npm，请先安装 Node.js 20+ 后再安装 Remotion 动效引擎依赖。")

    missing_before = _missing_remotion_packages(target_dir)
    if not missing_before:
        _emit(on_progress, f"✓ 原生 Remotion 动效引擎 Node 依赖已就绪：{target_dir}", base_pct + span_pct)
        return {
            "motion_dir": str(target_dir),
            "installed_packages": [],
            "reused": True,
            "node": node_bin,
            "npm": npm_bin,
        }

    _emit(
        on_progress,
        f"正在安装原生 Remotion 动效引擎依赖（{len(missing_before)} 个包）...",
        base_pct + 2,
    )
    base_cmd = [npm_bin, "install", "--omit=dev", "--no-audit", "--no-fund"]
    custom_registry = (os.environ.get("D2L_NPM_REGISTRY") or os.environ.get("NPM_CONFIG_REGISTRY") or "").strip()
    registry_candidates: list[str | None] = [custom_registry] if custom_registry else [None, "https://registry.npmmirror.com", "https://registry.npmjs.org"]

    env = dict(os.environ)
    node_dir = str(Path(node_bin).resolve().parent)
    env["PATH"] = f"{node_dir}{os.pathsep}{env.get('PATH', '')}"

    proc = None
    for reg in registry_candidates:
        cmd = [*base_cmd, f"--registry={reg}"] if reg else list(base_cmd)
        proc = subprocess.run(
            cmd,
            cwd=str(target_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600.0,
        )
        if proc.returncode == 0:
            break
    assert proc is not None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-500:]
        raise RuntimeError(
            f"Remotion 引擎依赖安装失败（npm exit={proc.returncode}）：{detail}\n"
            f"可手动进入 `{target_dir}` 运行 `npm install --omit=dev --registry=https://registry.npmmirror.com`。"
        )

    missing_after = _missing_remotion_packages(target_dir)
    if missing_after:
        raise RuntimeError(
            f"npm install 执行完成，但仍缺少必要包：{', '.join(missing_after)}（目录：{target_dir}）。"
        )

    _emit(
        on_progress,
        f"✓ 原生 Remotion 动效引擎依赖安装就绪（{len(REMOTION_REQUIRED_PACKAGES)} 个包）",
        base_pct + span_pct,
    )
    return {
        "motion_dir": str(target_dir),
        "installed_packages": list(missing_before),
        "reused": False,
        "node": node_bin,
        "npm": npm_bin,
    }


async def install_runtime_components(
    targets: list[str] | None = None,
    *,
    on_progress: ProgressCallback | None = None,
) -> dict[str, object]:
    """Install requested (or all missing) runtime components asynchronously."""
    requested = [
        t for t in (targets or detect_missing_runtime_components()) if t in SUPPORTED_RUNTIME_COMPONENTS
    ]
    if not requested:
        _emit(on_progress, "✓ 所有基础运行组件（FFmpeg / 浏览器 / 开源字体 / Remotion）均已就绪！", 100)
        return {
            "installed": [],
            "skipped": list(SUPPORTED_RUNTIME_COMPONENTS),
            "details": {},
            "missing_runtime_components": [],
            "message": "所有基础运行组件均已就绪，无需重复安装。",
        }

    installed: list[str] = []
    details: dict[str, object] = {}
    total = len(requested)

    for idx, comp in enumerate(requested):
        base_pct = int((idx / max(1, total)) * 92) + 3
        span_pct = max(10, int(92 / max(1, total)))
        if comp == "ffmpeg":
            details["ffmpeg"] = await asyncio.to_thread(
                install_ffmpeg_windows,
                on_progress=on_progress,
                base_pct=base_pct,
                span_pct=span_pct,
            )
            installed.append("ffmpeg")
        elif comp == "playwright":
            details["playwright"] = await asyncio.to_thread(
                install_playwright_chromium,
                on_progress=on_progress,
                base_pct=base_pct,
                span_pct=span_pct,
            )
            installed.append("playwright")
        elif comp == "fonts":
            details["fonts"] = await asyncio.to_thread(
                install_open_source_fonts,
                on_progress=on_progress,
                base_pct=base_pct,
                span_pct=span_pct,
            )
            installed.append("fonts")
        elif comp == "remotion":
            details["remotion"] = await asyncio.to_thread(
                install_remotion_deps,
                on_progress=on_progress,
                base_pct=base_pct,
                span_pct=span_pct,
            )
            installed.append("remotion")

    remaining = detect_missing_runtime_components()
    _emit(on_progress, "✓ 基础运行组件安装流程完成！", 100)
    return {
        "installed": installed,
        "details": details,
        "missing_runtime_components": remaining,
        "message": f"已完成 {len(installed)} 项运行组件配置（{', '.join(installed)}）。",
    }
