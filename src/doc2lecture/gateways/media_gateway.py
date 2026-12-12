"""Direct in-process Local Media Runtime (zero HTTP microservices / zero ports).

Orchestrates:
- Local Qwen3-TTS + Qwen3-ASR + Qwen3-ForcedAligner + FFmpeg audio pipeline (with auto GPU VRAM unload)
- Local Playwright headless Chrome visual rendering & DOM layout collision audit
- Direct native Node runner (`src/motion_render/runner.mjs`) for Remotion interactive motion graphics with DOM layout audit
- Direct FFmpeg zero-drift video composition & Noto Sans SC open-source ASS subtitles
- Direct FFprobe/FFmpeg objective media QA & keyframe extraction
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
import uuid
import weakref
from pathlib import Path
from typing import Any

from audio_processing.app import run_local_audio_pipeline
from doc2lecture.config import ASRConfig, LLMConfig, MediaServicesConfig, TTSConfig, get_repo_root
from doc2lecture.engine.observability import (
    get_active_job,
    get_current_audit_scope,
    record_incident,
    runtime_heartbeat,
)
from doc2lecture.schemas.stage2 import ScriptParagraph
from doc2lecture.schemas.stage3 import (
    AudioManifest,
    AudioParagraphItem,
    ParagraphAlignment,
    Timeline,
    TranscriptVerifyReport,
    WordAlignment,
)
from doc2lecture.schemas.stage4 import (
    ExtractedFrameItem,
    ExtractedFramesManifest,
    MediaQaReport,
)
from media_common.env import (
    find_chrome,
    find_ffmpeg,
    find_ffprobe,
    find_fonts_dir,
    find_node,
    find_playwright_chromium,
)
from media_common.ffmpeg_utils import get_binary_version
from media_common.runtime_installer import (
    inspect_remotion_deps,
    is_playwright_package_installed,
)
from media_qa.app import extract_frames_sync, validate_media_sync
from video_production.app import TimelineDoc, compose_video_sync
from visual_render.app import render_html_to_frames, render_svg_to_png, shutdown_browser_pool


class MediaEnvironmentError(RuntimeError):
    """Raised when required local/configured media runtime dependencies are missing or broken.

    Treated as a system-level environment fault so Stage 3 / Stage 4 fail fast before
    consuming LLM tokens, Stage 4 never asks visual LLMs to 'repair' missing dependencies,
    and batch queues HALT cleanly.
    """

    def __init__(
        self,
        message: str,
        *,
        missing_components: list[str] | None = None,
        stage: str = "",
    ) -> None:
        super().__init__(message)
        self.missing_components: list[str] = list(missing_components or [])
        self.stage: str = stage


_REMOTION_ENV_ERROR_MARKERS: tuple[str, ...] = (
    "cannot find package '@remotion/",
    "cannot find module '@remotion/",
    "cannot find package 'remotion'",
    "cannot find module 'remotion'",
    "cannot find package 'esbuild'",
    "cannot find module 'esbuild'",
    "missing native remotion node packages",
    "node.js not found",
    "runner.mjs not found",
    "原生 remotion 渲染器缺失",
    "remotion 动效引擎运行环境未就绪",
    "err_module_not_found",
)


def is_remotion_environment_error(exc: BaseException, *, during_create: bool = False) -> bool:
    """Detect whether a Remotion runner failure is caused by missing runtime/Node deps rather than TSX code."""
    if isinstance(exc, MediaEnvironmentError):
        return True
    msg = str(exc or "").lower()
    if not msg:
        return False
    if during_create and ("cannot find package" in msg or "cannot find module" in msg):
        return True
    if any(marker in msg for marker in _REMOTION_ENV_ERROR_MARKERS):
        # Avoid misclassifying an LLM-authored import inside `scene.tsx` during webpack bundling
        if "err_module_not_found" in msg and not during_create:
            return ("motion_render" in msg) or ("@remotion/" in msg) or ("'esbuild'" in msg)
        return True
    if ("cannot find package" in msg or "cannot find module" in msg) and "motion_render" in msg:
        return True
    return False


def _find_node() -> str | None:
    return find_node()


def _try_parse_json(text: str) -> Any:
    trimmed = (text or "").strip()
    if not trimmed:
        return None
    try:
        return json.loads(trimmed)
    except Exception:
        # Runner emits final structured JSON on the last line; scan lines bottom-up first.
        for line in reversed(trimmed.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    return json.loads(s)
                except Exception:
                    continue
        first_b, last_b = trimmed.find("{"), trimmed.rfind("}")
        if first_b >= 0 and last_b > first_b:
            try:
                return json.loads(trimmed[first_b : last_b + 1])
            except Exception:
                return None
    return None


_LOOP_MOTION_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
_LOOP_AUDIO_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
_RUNTIME_REF_LOCK = threading.Lock()
_ACTIVE_MEDIA_RUNTIMES = 0


def _get_global_motion_lock() -> asyncio.Lock:
    """Process-wide Remotion CLI serial lock bound to the active event loop."""
    loop = asyncio.get_running_loop()
    lock = _LOOP_MOTION_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _LOOP_MOTION_LOCKS[loop] = lock
    return lock


def _get_global_audio_lock() -> asyncio.Lock:
    """Process-wide local GPU TTS/ASR lock bound to the active event loop."""
    loop = asyncio.get_running_loop()
    lock = _LOOP_AUDIO_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _LOOP_AUDIO_LOCKS[loop] = lock
    return lock


def _stage_d2l_remotion_kit(proj_dir: Path) -> None:
    """Copy clean-room Doc2Lecture whiteboard Remotion kit (`./d2l-kit`) into a workbuddy project dir."""
    kit_src = Path(__file__).resolve().parent.parent / "compilers" / "remotion_kit"
    if not kit_src.is_dir():
        return
    kit_dst = proj_dir / "d2l-kit"
    kit_dst.mkdir(parents=True, exist_ok=True)
    for src_file in kit_src.iterdir():
        if src_file.is_file() and src_file.suffix in (".ts", ".tsx", ".js", ".jsx"):
            shutil.copy2(src_file, kit_dst / src_file.name)


class LocalMediaRuntime:
    """Zero-port media execution runtime (supports both local GPU Qwen3 and online cloud TTS/ASR)."""

    def __init__(
        self,
        config: MediaServicesConfig | None = None,
        *,
        tts_config: TTSConfig | None = None,
        asr_config: ASRConfig | None = None,
        llm_config: LLMConfig | None = None,
    ) -> None:
        global _ACTIVE_MEDIA_RUNTIMES
        self.config = config or MediaServicesConfig()
        self.tts_config = tts_config or TTSConfig()
        self.asr_config = asr_config or ASRConfig()
        self.llm_config = llm_config
        self._closed = False
        with _RUNTIME_REF_LOCK:
            _ACTIVE_MEDIA_RUNTIMES += 1

    async def close(self) -> None:
        """Release browser pool and any resident local GPU model weights once all concurrent runtimes finish."""
        global _ACTIVE_MEDIA_RUNTIMES
        should_release_shared = False
        with _RUNTIME_REF_LOCK:
            if not self._closed:
                self._closed = True
                _ACTIVE_MEDIA_RUNTIMES = max(0, _ACTIVE_MEDIA_RUNTIMES - 1)
                should_release_shared = _ACTIVE_MEDIA_RUNTIMES == 0
        if not should_release_shared:
            return
        await shutdown_browser_pool()
        if self.tts_config.is_local():
            try:
                from tts_service.app import engine as tts_engine

                tts_engine.unload()
            except Exception:
                pass
        if self.asr_config.is_local():
            try:
                from asr_service.app import engine as asr_engine

                asr_engine.unload()
            except Exception:
                pass

    async def check_all_health(self) -> dict[str, tuple[bool, str]]:
        """Inspect local binaries, fonts, Chrome, Node/workbuddy, and active (local/online) TTS & ASR config."""
        results: dict[str, tuple[bool, str]] = {}

        ffmpeg_bin = find_ffmpeg()
        ffmpeg_ver = get_binary_version(ffmpeg_bin)
        results["ffmpeg"] = (bool(ffmpeg_ver), ffmpeg_ver or f"Not found ({ffmpeg_bin})")

        ffprobe_bin = find_ffprobe()
        ffprobe_ver = get_binary_version(ffprobe_bin)
        results["ffprobe"] = (bool(ffprobe_ver), ffprobe_ver or f"Not found ({ffprobe_bin})")

        pw_pkg_ok = is_playwright_package_installed()
        chrome = find_chrome()
        pw_chromium = None if chrome else find_playwright_chromium()
        browser_bin = chrome or pw_chromium
        if not pw_pkg_ok:
            results["chrome/playwright"] = (False, "Python playwright 包未安装（请运行 uv sync）")
        elif browser_bin:
            results["chrome/playwright"] = (True, browser_bin)
        else:
            results["chrome/playwright"] = (False, "未检测到本机 Chrome/Edge 或 Playwright Chromium")

        fonts_dir = find_fonts_dir()
        if fonts_dir:
            has_sans = any((fonts_dir / n).exists() for n in ("NotoSansSC-VF.ttf", "NotoSansSC-Regular.ttf", "NotoSansSC-Medium.otf"))
            has_inter = any((fonts_dir / n).exists() for n in ("Google-Inter-opsz-wght-.ttf", "Inter-Regular.ttf"))
            has_mono = any((fonts_dir / n).exists() for n in ("Google-JetBrainsMono-wght-.ttf", "JetBrainsMono-Regular.ttf"))
            has_static_sub = (fonts_dir / "NotoSansSC-Subtitle-Medium.ttf").exists()
            if has_sans and has_inter and has_mono:
                tag = "Noto Sans SC (Static Medium)" if has_static_sub else "Noto Sans SC"
                results["open-source-fonts"] = (True, f"{tag} @ {fonts_dir}")
            else:
                results["open-source-fonts"] = (False, f"开源字体不完整（缺少 Noto Sans SC / Inter / JetBrains Mono） @ {fonts_dir}")
        else:
            results["open-source-fonts"] = (False, "Bundled Noto Sans SC fonts dir not found")

        if self.tts_config.is_local():
            from tts_service.app import engine as tts_engine

            tts_info = tts_engine.health_info()
            tts_ok = bool(tts_info.get("local_model_ready"))
            gpu_desc = tts_info.get("gpu_name") or tts_info.get("device")
            results["tts"] = (
                tts_ok,
                f"本地 Qwen3-TTS ({tts_info['model_id']}) | {gpu_desc} | {'ready' if tts_ok else 'weights missing'}",
            )
        else:
            has_key = bool(self.tts_config.resolve_api_key(self.llm_config))
            model_name = self.tts_config.resolve_model()
            voice_name = self.tts_config.resolve_voice()
            base_url = self.tts_config.resolve_base_url()
            results["tts"] = (
                has_key,
                f"线上 {self.tts_config.provider} ({model_name} | voice={voice_name} | {base_url})"
                if has_key
                else f"线上 {self.tts_config.provider} 未配置 API Key（请填写 {self.tts_config.api_key_env}）",
            )

        if self.asr_config.is_local():
            from asr_service.app import engine as asr_engine

            asr_info = asr_engine.health_info()
            asr_ok = bool(asr_info.get("asr_local_ready") and asr_info.get("aligner_local_ready"))
            asr_gpu = asr_info.get("gpu_name") or asr_info.get("device")
            results["asr"] = (
                asr_ok,
                f"本地 Qwen3-ASR={'ok' if asr_info.get('asr_local_ready') else 'missing'}, "
                f"Aligner={'ok' if asr_info.get('aligner_local_ready') else 'missing'} | {asr_gpu}",
            )
        elif self.asr_config.is_disabled():
            results["asr"] = (True, "已关闭（disabled：免显存/免额外 API，按段落精确时间轴切分字幕）")
        else:
            has_key = bool(self.asr_config.resolve_api_key(tts_cfg=self.tts_config, llm_cfg=self.llm_config))
            model_name = self.asr_config.resolve_model()
            base_url = self.asr_config.resolve_base_url()
            results["asr"] = (
                has_key,
                f"线上 {self.asr_config.provider} ({model_name} | {base_url})"
                if has_key
                else f"线上 {self.asr_config.provider} 未配置 API Key（请填写 {self.asr_config.api_key_env}）",
            )

        rem_info = inspect_remotion_deps(repo_root=get_repo_root())
        results["remotion"] = (
            bool(rem_info["ok"]),
            str(rem_info["detail"]),
        )

        return results

    async def ensure_stage3_environment(self) -> dict[str, tuple[bool, str]]:
        """Preflight check before Stage 3A audio synthesis (FFmpeg / FFprobe / TTS / ASR)."""
        health = await self.check_all_health()
        required = ("ffmpeg", "ffprobe", "tts", "asr")
        missing: list[tuple[str, str]] = []
        for comp_id in required:
            ok, detail = health.get(comp_id, (False, "未检测到组件"))
            if not ok:
                missing.append((comp_id, detail))
        if missing:
            lines = [f"- {cid}: {detail}" for cid, detail in missing]
            msg = (
                "Stage 3A 配音与对齐环境体检未通过，已早停以防浪费 Token 与无效等待：\n"
                + "\n".join(lines)
                + "\n请在 Web UI 底部状态栏点击「一键安装缺失组件 / 一键下载缺失模型」，或在「画面与声音偏好」配置线上 TTS/ASR 后重试。"
            )
            raise MediaEnvironmentError(
                msg,
                missing_components=[cid for cid, _ in missing],
                stage="stage3",
            )
        return health

    async def ensure_stage4_environment(
        self,
        *,
        require_remotion: bool = False,
        require_browser: bool = True,
        require_compose: bool = True,
    ) -> dict[str, tuple[bool, str]]:
        """Preflight check before Stage 4 asset generation & video composition."""
        health = await self.check_all_health()
        required: list[str] = []
        if require_compose:
            required.extend(["ffmpeg", "ffprobe", "open-source-fonts"])
        if require_browser:
            required.append("chrome/playwright")
        if require_remotion:
            required.append("remotion")

        missing: list[tuple[str, str]] = []
        for comp_id in required:
            ok, detail = health.get(comp_id, (False, "未检测到组件"))
            if not ok:
                missing.append((comp_id, detail))

        if missing:
            lines = [f"- {cid}: {detail}" for cid, detail in missing]
            hints: list[str] = ["请在 Web UI 点击「一键安装缺失组件」或运行 `uv run d2l check-env --install-runtime` 补齐缺失依赖。"]
            if any(cid == "remotion" for cid, _ in missing):
                motion_dir = get_repo_root() / "src" / "motion_render"
                hints.append(f"若缺少 Remotion 依赖，也可手动在 `{motion_dir}` 执行 `npm install --omit=dev`。")
            msg = (
                "Stage 4 渲染与合片环境体检未通过，已早停（未消耗任何视觉模型 Token）：\n"
                + "\n".join(lines)
                + "\n"
                + " ".join(hints)
            )
            raise MediaEnvironmentError(
                msg,
                missing_components=[cid for cid, _ in missing],
                stage="stage4",
            )
        return health

    async def ping_audio_services(self) -> dict[str, tuple[bool, str]]:
        """Actively test configured TTS & ASR services (real HTTP ping for online providers; weight check for local)."""
        out: dict[str, tuple[bool, str]] = {}
        if self.tts_config.is_local():
            from tts_service.app import engine as tts_engine

            info = tts_engine.health_info()
            ok = bool(info.get("local_model_ready"))
            gpu_desc = info.get("gpu_name") or info.get("device")
            out["tts"] = (
                ok,
                f"本地 Qwen3-TTS 就绪 ({info['model_id']} | {gpu_desc})"
                if ok
                else f"本地 Qwen3-TTS 权重缺失：{info['local_model_dir']}",
            )
        else:
            from tts_service.online import OnlineTTSEngine

            out["tts"] = await OnlineTTSEngine(self.tts_config, llm_config=self.llm_config).ping()

        if self.asr_config.is_local():
            from asr_service.app import engine as asr_engine

            info = asr_engine.health_info()
            ok = bool(info.get("asr_local_ready") and info.get("aligner_local_ready"))
            gpu_desc = info.get("gpu_name") or info.get("device")
            out["asr"] = (
                ok,
                f"本地 Qwen3-ASR + ForcedAligner 就绪 ({gpu_desc})"
                if ok
                else "本地 Qwen3-ASR 或 ForcedAligner 权重缺失",
            )
        elif self.asr_config.is_disabled():
            out["asr"] = (True, "已关闭 ASR（disabled：跳过校核与强制对齐，按段落精确时间轴切分字幕）")
        else:
            from asr_service.online import OnlineASREngine

            out["asr"] = await OnlineASREngine(
                self.asr_config, tts_config=self.tts_config, llm_config=self.llm_config
            ).ping()
        return out

    # -------------------------------------------------------------------------
    # 1. Audio Pipeline (Local Qwen3 or Online Cloud TTS -> FFmpeg -> Local/Online/Disabled ASR)
    # -------------------------------------------------------------------------
    async def run_audio_pipeline(
        self,
        lesson_id: str,
        paragraphs: list[ScriptParagraph],
        voice_id: str,
        gap_ms: int,
        reuse_raw: bool,
        archive_dir: Path,
    ) -> tuple[AudioManifest, TranscriptVerifyReport, dict[str, ParagraphAlignment]]:
        archive_dir.mkdir(parents=True, exist_ok=True)
        script_items = [(p.paragraph_id, p.narration) for p in paragraphs]
        job = get_active_job()
        scope_key = getattr(job, "scope_key", "") if job is not None else ""

        tts_tag = (
            "local:qwen3-tts"
            if self.tts_config.is_local()
            else f"online:{self.tts_config.provider}:{self.tts_config.resolve_model()}"
        )
        asr_tag = (
            "local:qwen3-asr"
            if self.asr_config.is_local()
            else ("asr:disabled" if self.asr_config.is_disabled() else f"online:{self.asr_config.provider}:{self.asr_config.resolve_model()}")
        )
        async def _run_audio() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
            with runtime_heartbeat.track_inflight(
                f"audio-{uuid.uuid4().hex[:8]}",
                "audio",
                f"TTS/ASR · {lesson_id} ({len(paragraphs)}段)",
                scope_key=scope_key,
                model=f"{tts_tag}+{asr_tag}",
            ):
                return await run_local_audio_pipeline(
                    lesson_id=lesson_id,
                    script_items=script_items,
                    work_dir=archive_dir,
                    voice_id=voice_id,
                    gap_ms=gap_ms,
                    reuse_raw=reuse_raw,
                    unload_after=True,
                    tts_config=self.tts_config,
                    asr_config=self.asr_config,
                    llm_config=self.llm_config,
                )

        if self.tts_config.is_local() or self.asr_config.is_local():
            async with _get_global_audio_lock():
                raw_manifest, raw_verify, raw_alignments = await _run_audio()
        else:
            raw_manifest, raw_verify, raw_alignments = await _run_audio()

        norm_paras = [
            AudioParagraphItem(
                paragraph_id=str(item["paragraph_id"]),
                narration=str(item.get("narration", "")),
                status="FAILED" if str(item.get("status", "SUCCESS")).upper() == "FAILED" else "SUCCESS",
                audio_path=str(item.get("audio_path", "")),
                duration_ms=int(item.get("duration_ms", 0)),
                start_ms=int(item.get("start_ms", 0)),
                end_ms=int(item.get("end_ms", 0)),
                gap_after_ms=int(item.get("gap_after_ms", 0)),
                sha256=str(item.get("sha256", "")),
            )
            for item in raw_manifest.get("paragraphs", [])
        ]

        audio_manifest = AudioManifest(
            lesson_id=lesson_id,
            voice_id=str(raw_manifest.get("voice_id") or voice_id),
            combined_audio_path=str(raw_manifest.get("combined_audio_path", archive_dir / "narration.wav")),
            total_duration_ms=int(raw_manifest.get("total_duration_ms", 0)),
            paragraphs=norm_paras,
        )

        rec_val = str(raw_verify.get("transcript_recommendation", "accept")).lower()
        if rec_val not in ("accept", "manual_review", "regenerate"):
            rec_val = "accept"
        verify_report = TranscriptVerifyReport(
            lesson_id=lesson_id,
            transcript_recommendation=rec_val,  # type: ignore[arg-type]
            term_mismatches=raw_verify.get("term_mismatches", []),
            summary=str(raw_verify.get("summary", "")),
        )

        alignments: dict[str, ParagraphAlignment] = {}
        for pid, raw_al in raw_alignments.items():
            status_str = str(raw_al.get("alignment_status", "FULL")).upper()
            if status_str not in ("FULL", "PARTIAL", "FAILED", "SKIPPED"):
                status_str = "FULL"
            words = [
                WordAlignment(
                    word=str(w.get("word", "")),
                    start_ms=int(w.get("start_ms", 0)),
                    end_ms=int(w.get("end_ms", 0)),
                    confidence=float(w.get("confidence", 1.0)),
                    aligned=bool(w.get("aligned", True)),
                )
                for w in raw_al.get("words", [])
            ]
            alignments[pid] = ParagraphAlignment(
                paragraph_id=pid,
                alignment_status=status_str,  # type: ignore[arg-type]
                words=words,
            )

        (archive_dir / "audio_manifest.json").write_text(audio_manifest.model_dump_json(indent=2), encoding="utf-8")
        (archive_dir / "transcript_verify.json").write_text(verify_report.model_dump_json(indent=2), encoding="utf-8")
        return audio_manifest, verify_report, alignments

    @staticmethod
    def _is_browser_crash_error(exc: BaseException) -> bool:
        msg = str(exc).lower()
        return any(
            tok in msg
            for tok in (
                "target page, context or browser has been closed",
                "browser has been closed",
                "connection closed",
                "crash",
                "epipe",
                "protocol error",
                "browser disconnected",
            )
        )

    # -------------------------------------------------------------------------
    # 2. Local Visual Rendering (In-process Playwright Chrome + DOM Layout Audit)
    # -------------------------------------------------------------------------
    async def render_svg(
        self,
        lesson_id: str,
        asset_id: str,
        svg_code: str,
        project_assets_dir: Path,
    ) -> tuple[Path, str]:
        project_assets_dir.mkdir(parents=True, exist_ok=True)
        svg_file = project_assets_dir / f"{asset_id}.svg"
        svg_file.write_text(svg_code, encoding="utf-8")
        out_png = project_assets_dir / f"{asset_id}.png"
        job = get_active_job()
        scope_key = getattr(job, "scope_key", "") if job is not None else ""

        for attempt in range(2):
            try:
                with runtime_heartbeat.track_inflight(
                    f"svg-{uuid.uuid4().hex[:8]}",
                    "render",
                    f"Chrome SVG · {asset_id}",
                    scope_key=scope_key,
                    model="local:playwright",
                ):
                    await render_svg_to_png(
                        svg_path=svg_file,
                        output_path=out_png,
                        check_layout=True,
                    )
                break
            except Exception as exc:
                if attempt == 0 and self._is_browser_crash_error(exc):
                    scope = get_current_audit_scope()
                    record_incident(
                        "browser_recovery",
                        f"Playwright 渲染 {asset_id} 时发生浏览器断开/崩溃，自动重建浏览器池并重试：{exc}",
                        severity="warning",
                        project_id=scope.project_id if scope else "",
                        lesson_id=lesson_id,
                        step_id="D1_render_assets",
                    )
                    await shutdown_browser_pool()
                    continue
                raise

        if not out_png.exists():
            raise RuntimeError(f"Visual renderer completed but PNG missing at {out_png}")
        return out_png, f"assets/{asset_id}.png"

    async def render_html_frames(
        self,
        lesson_id: str,
        asset_id: str,
        html_code: str,
        duration_ms: int,
        fps: int = 30,
        width: int = 1920,
        height: int = 1080,
        project_assets_dir: Path | None = None,
    ) -> tuple[Path, str]:
        if "renderAt" not in html_code:
            raise ValueError("HTML animation must implement window.renderAt(seconds).")
        if project_assets_dir is None:
            raise ValueError("project_assets_dir is required for local HTML frame rendering.")

        project_assets_dir.mkdir(parents=True, exist_ok=True)
        html_file = project_assets_dir / f"{asset_id}.html"
        html_file.write_text(html_code, encoding="utf-8")

        frames_dir = project_assets_dir / f"{asset_id}_frames"
        if frames_dir.exists():
            shutil.rmtree(frames_dir, ignore_errors=True)
        frames_dir.mkdir(parents=True, exist_ok=True)

        job = get_active_job()
        scope_key = getattr(job, "scope_key", "") if job is not None else ""
        data: dict[str, Any] = {}
        for attempt in range(2):
            try:
                with runtime_heartbeat.track_inflight(
                    f"html-{uuid.uuid4().hex[:8]}",
                    "render",
                    f"Chrome 帧序列 · {asset_id}",
                    scope_key=scope_key,
                    model="local:playwright",
                ):
                    data = await render_html_to_frames(
                        html_path=html_file,
                        output_dir=frames_dir,
                        duration_ms=duration_ms,
                        fps=fps,
                        width=width,
                        height=height,
                        check_layout=True,
                    )
                break
            except Exception as exc:
                if attempt == 0 and self._is_browser_crash_error(exc):
                    scope = get_current_audit_scope()
                    record_incident(
                        "browser_recovery",
                        f"Playwright 渲染 {asset_id} 帧序列时发生浏览器断开/崩溃，自动重建浏览器池并重试：{exc}",
                        severity="warning",
                        project_id=scope.project_id if scope else "",
                        lesson_id=lesson_id,
                        step_id="D1_render_assets",
                    )
                    await shutdown_browser_pool()
                    if frames_dir.exists():
                        shutil.rmtree(frames_dir, ignore_errors=True)
                    frames_dir.mkdir(parents=True, exist_ok=True)
                    continue
                raise

        frame_count = int(data.get("frame_count", 0))
        first_frame = frames_dir / "frame_00001.png"
        if frame_count <= 0 or not first_frame.exists():
            raise RuntimeError(f"HTML frame rendering completed but frames missing at {frames_dir}")

        mid_idx = max(1, frame_count // 2)
        mid_frame = frames_dir / f"frame_{mid_idx:05d}.png"
        if mid_frame.exists():
            shutil.copy2(mid_frame, project_assets_dir / f"{asset_id}_preview.png")

        return frames_dir, f"assets/{asset_id}_frames/frame_%05d.png"

    # -------------------------------------------------------------------------
    # 3. Native Local Remotion Motion Graphics (`src/motion_render/runner.mjs`)
    # -------------------------------------------------------------------------
    async def _run_remotion_runner(self, args: list[str], timeout_s: float = 600.0) -> tuple[int, str, str]:
        node_bin = _find_node()
        if not node_bin:
            raise MediaEnvironmentError(
                "Node.js not found; required for Pro mode Remotion rendering.",
                missing_components=["remotion"],
                stage="stage4",
            )
        motion_root = get_repo_root() / "src" / "motion_render"
        runner_script = motion_root / "runner.mjs"
        if not runner_script.exists():
            raise MediaEnvironmentError(
                f"Native Remotion runner.mjs not found at {runner_script}",
                missing_components=["remotion"],
                stage="stage4",
            )

        env = dict(os.environ)
        chrome = find_chrome() or find_playwright_chromium()
        ffmpeg = find_ffmpeg()
        if chrome:
            env["CHROME_PATH"] = chrome
        if ffmpeg and Path(ffmpeg).exists():
            env["FFMPEG_PATH"] = ffmpeg
            env["PATH"] = f"{Path(ffmpeg).parent}{os.pathsep}{env.get('PATH', '')}"

        proc = await asyncio.create_subprocess_exec(
            node_bin,
            str(runner_script),
            *args,
            cwd=str(motion_root),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            return 124, "", f"runner.mjs timed out after {timeout_s}s"
        return proc.returncode or 0, stdout_b.decode("utf-8", errors="replace"), stderr_b.decode("utf-8", errors="replace")

    async def render_remotion_motion(
        self,
        lesson_id: str,
        scene_id: str,
        tsx_code: str,
        duration_seconds: float,
        prompt: str,
        style: str | None = None,
        width: int = 1920,
        height: int = 1080,
        fps: int = 30,
        project_assets_dir: Path | None = None,
        *,
        probe_dir: Path | None = None,
        skip_audit: bool = False,
    ) -> tuple[Path, str, int]:
        """Directly invoke native `src/motion_render/runner.mjs` (syntax check -> shared studio bundle -> DOM 6-item audit -> MP4)."""
        del prompt, style  # native runner renders directly from self-contained TSX + d2l-kit
        dur_f = round(float(duration_seconds), 2)
        if not (1.0 <= dur_f <= 60.0):
            raise ValueError(f"Remotion motion duration must be 1..60s (got {dur_f}s).")
        if project_assets_dir is None:
            raise ValueError("project_assets_dir is required for Remotion rendering.")

        rem_info = inspect_remotion_deps(repo_root=get_repo_root())
        if not rem_info["ok"]:
            raise MediaEnvironmentError(
                f"Remotion 动效引擎运行环境未就绪：{rem_info['detail']}",
                missing_components=["remotion"],
                stage="stage4",
            )

        work_root = self.config.resolve_path(self.config.motion_render_root)
        work_root.mkdir(parents=True, exist_ok=True)
        project_assets_dir.mkdir(parents=True, exist_ok=True)
        archived_mp4 = project_assets_dir / f"{scene_id}.mp4"
        tmp_tsx_dir = work_root / "_tmp_tsx"
        tmp_tsx_dir.mkdir(parents=True, exist_ok=True)
        tmp_tsx = tmp_tsx_dir / f"{lesson_id}_{scene_id}_{uuid.uuid4().hex[:8]}.tsx"
        fonts_dir = find_fonts_dir()
        chrome = find_chrome() or find_playwright_chromium()

        job = get_active_job()
        scope_key = getattr(job, "scope_key", "") if job is not None else ""
        async with _get_global_motion_lock():
            with runtime_heartbeat.track_inflight(
                f"remotion-{uuid.uuid4().hex[:8]}",
                "render",
                f"Remotion 动效 · {scene_id}",
                scope_key=scope_key,
                model="local:remotion",
            ):
                try:
                    tmp_tsx.write_text(tsx_code, encoding="utf-8")
                    args = [
                        "render",
                        "--tsx",
                        str(tmp_tsx),
                        "--out",
                        str(archived_mp4),
                        "--duration",
                        f"{dur_f:.2f}",
                        "--width",
                        str(width),
                        "--height",
                        str(height),
                        "--fps",
                        str(fps),
                        "--work-dir",
                        str(work_root),
                    ]
                    if fonts_dir is not None:
                        args.extend(["--fonts-dir", str(fonts_dir)])
                    if chrome:
                        args.extend(["--chrome", chrome])
                    if probe_dir is not None:
                        args.extend(["--probe-dir", str(probe_dir)])
                    if skip_audit:
                        args.append("--skip-audit")

                    code, out, err = await self._run_remotion_runner(args, timeout_s=600.0)
                    parsed = _try_parse_json(out) or {}

                    if parsed.get("envError"):
                        raise MediaEnvironmentError(
                            f"Remotion 动效引擎运行环境异常：{parsed.get('error') or err}",
                            missing_components=["remotion"],
                            stage="stage4",
                        )
                    if code != 0 or not parsed.get("ok"):
                        phase = str(parsed.get("phase") or "render")
                        detail = str(parsed.get("error") or (err or out)[-800:])
                        msg = f"Remotion {phase} failed (exit={code}): {detail}"
                        if is_remotion_environment_error(RuntimeError(msg)):
                            raise MediaEnvironmentError(
                                f"Remotion 动效引擎运行环境异常：{msg}",
                                missing_components=["remotion"],
                                stage="stage4",
                            )
                        raise RuntimeError(msg)

                    if not archived_mp4.exists() or archived_mp4.stat().st_size <= 0:
                        raise RuntimeError(f"Remotion render succeeded but MP4 missing/empty at {archived_mp4}")

                    actual_sec = float(parsed.get("durationSeconds") or dur_f)
                    actual_ms = max(1000, round(actual_sec * 1000))
                    return archived_mp4, f"assets/{scene_id}.mp4", actual_ms
                finally:
                    try:
                        if tmp_tsx.exists():
                            tmp_tsx.unlink()
                    except OSError:
                        pass

    # -------------------------------------------------------------------------
    # 4. Local Video Composition (Direct in-process FFmpeg)
    # -------------------------------------------------------------------------
    async def compose_video(
        self,
        lesson_id: str,
        timeline: Timeline,
        srt_text: str,
        delivery_dir: Path,
        audio_path: Path | None = None,
    ) -> tuple[Path, dict[str, Any]]:
        delivery_dir.mkdir(parents=True, exist_ok=True)
        srt_file = delivery_dir / "lesson.srt"
        srt_file.write_text(srt_text, encoding="utf-8")

        s4_dir = delivery_dir.parent
        resolved_audio = audio_path
        if resolved_audio is None:
            cand = s4_dir.parent / "stage3_audio_storyboard" / "narration.wav"
            if cand.exists():
                resolved_audio = cand

        tl_payload = timeline.model_dump()
        if resolved_audio is not None:
            tl_payload["audio"]["path"] = str(resolved_audio.resolve())
        if tl_payload.get("subtitles"):
            tl_payload["subtitles"]["path"] = str(srt_file.resolve())

        tl_doc = TimelineDoc.model_validate(tl_payload)
        delivered_mp4 = delivery_dir / "lesson.mp4"
        job = get_active_job()
        scope_key = getattr(job, "scope_key", "") if job is not None else ""

        with runtime_heartbeat.track_inflight(
            f"compose-{uuid.uuid4().hex[:8]}",
            "compose",
            f"FFmpeg 合成 · {lesson_id}",
            scope_key=scope_key,
            model="local:ffmpeg",
        ):
            report = await asyncio.to_thread(
                compose_video_sync,
                s4_dir,
                tl_doc,
                delivered_mp4,
                timeline.profile,
                delivery_dir / "_work",
            )
        return delivered_mp4, report

    # -------------------------------------------------------------------------
    # 5. Local Media QA & Keyframe Extraction (Direct in-process FFprobe/FFmpeg)
    # -------------------------------------------------------------------------
    async def validate_and_extract_frames(
        self,
        lesson_id: str,
        timeline: Timeline,
        expected_width: int,
        expected_height: int,
        expected_fps: int,
        expected_codec: str,
        delivery_dir: Path,
    ) -> tuple[MediaQaReport, ExtractedFramesManifest]:
        video_path = delivery_dir / "lesson.mp4"
        srt_path = delivery_dir / "lesson.srt"

        raw_qa = await asyncio.to_thread(
            validate_media_sync,
            lesson_id,
            video_path,
            srt_path if srt_path.exists() else None,
            {
                "width": expected_width,
                "height": expected_height,
                "fps": expected_fps,
                "codec": expected_codec,
            },
        )

        boundaries: list[dict[str, Any]] = []
        for idx, sc in enumerate(timeline.scenes):
            prev_trans = (
                timeline.scenes[idx - 1].transition_out.duration_ms
                if idx > 0 and timeline.scenes[idx - 1].transition_out
                else 0
            )
            boundaries.append(
                {
                    "scene_id": sc.scene_id,
                    "start_ms": sc.start_ms,
                    "end_ms": sc.start_ms + sc.duration_ms,
                    "transition_in_ms": prev_trans,
                }
            )

        frames_dst_dir = delivery_dir / "frames"
        raw_frames = await asyncio.to_thread(
            extract_frames_sync,
            lesson_id,
            video_path,
            frames_dst_dir,
            5.0,
            boundaries,
        )

        overall = str(raw_qa.get("overall_status", "PASS")).upper()
        if overall not in ("PASS", "WARN", "FAIL"):
            overall = "PASS"
        anomalies: list[dict[str, Any]] = raw_qa.get("anomalies", [])

        static_scene_ids = {s.scene_id for s in timeline.scenes if s.source.type == "image"}
        assessments: list[str] = []
        for anom in anomalies:
            atype = str(anom.get("type", ""))
            if "frozen" in atype:
                if static_scene_ids:
                    assessments.append(
                        f"frozen_frames detected ({len(static_scene_ids)}/{len(timeline.scenes)} scenes are static SVG slides; expected behavior)."
                    )
                else:
                    assessments.append(f"frozen_frames detected in dynamic video: {anom}")
            elif "silence" in atype:
                assessments.append("silence_regions detected (teaching pause / paragraph gap_ms; non-fatal).")
            else:
                assessments.append(f"Anomaly requiring attention: {anom}")

        qa_report = MediaQaReport(
            lesson_id=lesson_id,
            overall_status=overall,  # type: ignore[arg-type]
            anomalies=anomalies,
            warning_assessment=list(dict.fromkeys(assessments)),
            raw_report=raw_qa,
        )
        (delivery_dir / "media_qa_report.json").write_text(qa_report.model_dump_json(indent=2), encoding="utf-8")

        extracted_items = [
            ExtractedFrameItem(
                frame_path=str(item.get("path", "")),
                timestamp_ms=int(item.get("timestamp_ms", 0)),
                scene_id=str(item.get("scene_id", "")),
                frame_role=str(item.get("type", "")),
            )
            for item in raw_frames.get("frames", [])
        ]
        frames_manifest = ExtractedFramesManifest(lesson_id=lesson_id, frames=extracted_items)
        (frames_dst_dir / "frames.json").write_text(frames_manifest.model_dump_json(indent=2), encoding="utf-8")
        return qa_report, frames_manifest


# Backward-compatible alias
MediaServiceGateway = LocalMediaRuntime
