"""Stage 4: Isolated Per-Asset Generation & Visual/Motion Render -> Local FFmpeg Compose -> Media QA & Optional Vision QA."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import math
import re
import shutil
from pathlib import Path
from typing import Any, Callable

from doc2lecture.compilers.timeline_compiler import align_paragraph_subtitles, compile_timeline_and_srt
from doc2lecture.compilers.visual_templates import (
    is_deterministic_card_eligible,
    render_deterministic_card_html,
    render_deterministic_card_svg,
    render_deterministic_fallback_svg,
)
from doc2lecture.config import AppConfig, get_repo_root
from doc2lecture.engine.gates import (
    GateError,
    validate_animation_timing_sync,
    validate_html_anim_code,
    validate_remotion_tsx_code,
    validate_svg_code,
)
from doc2lecture.engine.observability import (
    audit_context,
    get_active_job,
    local_engine_fingerprint,
    write_lesson_usage_report,
    write_project_usage_summary,
)
from doc2lecture.engine.state import (
    LessonStatus,
    TaskStatus,
    compute_inputs_hash,
    mark_step_finished,
    mark_step_running,
    sha256_file,
)
from doc2lecture.gateways.llm_client import (
    FatalLLMAuthError,
    LLMGatewayProtocol,
    VisionUnsupportedError,
    extract_code_payload,
)
from doc2lecture.gateways.media_gateway import (
    MediaEnvironmentError,
    MediaServiceGateway,
    is_remotion_environment_error,
)
from doc2lecture.prompts import (
    HTML_ANIM_CODER_SYSTEM,
    REMOTION_TSX_CODER_SYSTEM,
    SVG_VISUAL_CODER_SYSTEM,
    VISION_QA_SYSTEM,
)
from doc2lecture.schemas.common import AuditReport
from doc2lecture.schemas.stage2 import LessonScript, LessonSpec, RelatedKnowledgePack
from doc2lecture.schemas.stage3 import (
    AssetManifest,
    AssetSpec,
    AudioManifest,
    ParagraphAlignment,
    SceneSpec,
    Storyboard,
)
from doc2lecture.schemas.stage4 import (
    ProducedAsset,
    ProductionAssetsManifest,
    ProductionManifest,
)
from media_common.ffmpeg_utils import run_ffmpeg
from visual_render.stage_runtime import inject_d2l_stage_runtime, is_stage_runtime_outdated


def _compact_json(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _build_lesson_visual_prefix(style_guide: dict[str, Any], kp_lookup: dict[str, Any]) -> str:
    """Build a lesson-wide static prefix (compact style tokens + sorted lesson KPs) shared across all assets.

    Placing this byte-identical block BEFORE per-asset specs maximizes provider KV prefix cache hits
    across all 15-24 scenes in a lesson while omitting layout_rules already stated in the system prompt.
    """
    style_tokens = {
        k: style_guide[k]
        for k in ("style_id", "style_name", "canvas", "palette", "typography")
        if k in style_guide
    }
    compact_kps: list[dict[str, Any]] = []
    for kid in sorted(kp_lookup.keys()):
        kp = kp_lookup[kid]
        if not isinstance(kp, dict):
            continue
        tr = kp.get("teaching_requirements") or {}
        entry: dict[str, Any] = {
            "id": kid,
            "name": str(kp.get("name") or ""),
            "desc": " ".join(str(kp.get("description") or "").split())[:160],
        }
        must = tr.get("must_explain") if isinstance(tr, dict) else None
        if must:
            entry["must_explain"] = list(must)[:5]
        compact_kps.append(entry)

    parts = [f"课程视觉配色与画布规范（course_style_tokens）：\n{_compact_json(style_tokens)}"]
    if compact_kps:
        parts.append(f"本课关联技术知识点参考（按需对齐术语与组件流向）：\n{_compact_json(compact_kps)}")
    return "\n\n".join(parts)


def _format_scene_timing_cues(
    scene: SceneSpec | None,
    audio_manifest: AudioManifest,
    alignments: dict[str, ParagraphAlignment],
) -> str:
    """Build exact clause-level relative-second timing beats from forced alignment so visuals never lag speech."""
    if scene is None:
        return ""
    s_start = scene.audio_start_ms
    s_end = scene.audio_end_ms
    para_by_id = {p.paragraph_id: p for p in audio_manifest.paragraphs}

    clause_lines: list[str] = []
    for pid in scene.paragraph_ids:
        ap = para_by_id.get(pid)
        if not ap:
            continue
        spans = align_paragraph_subtitles(
            ap,
            ap.narration or scene.narration,
            alignments.get(pid),
            max_chars_per_line=26,
        )
        for c_start, c_end, c_txt in spans:
            clause_dur = max(1, c_end - c_start)
            ov_s = max(s_start, c_start)
            ov_e = min(s_end, c_end)
            if ov_e - ov_s >= max(120, int(clause_dur * 0.45)):
                rel_s = max(0.0, (ov_s - s_start) / 1000.0)
                rel_e = max(rel_s + 0.1, (ov_e - s_start) / 1000.0)
                trigger_s = max(0.0, rel_s - 0.15)
                clause_lines.append(
                    f"- 语音 [{rel_s:.2f}s ~ {rel_e:.2f}s]（建议视觉提前触发 t={trigger_s:.2f}s）：「{c_txt}」"
                )
    return "\n".join(clause_lines)


def _extract_mp4_probe_frames(mp4_path: Path, out_dir: Path, duration_ms: int) -> list[Path]:
    """Extract 3 representative PNG frames (20%, 55%, 85%) from a rendered Remotion MP4 for Vision QA."""
    if not mp4_path.exists() or duration_ms <= 0:
        return []
    out_dir.mkdir(parents=True, exist_ok=True)
    dur_s = max(0.5, duration_ms / 1000.0)
    frames: list[Path] = []
    for idx, frac in enumerate((0.20, 0.55, 0.85), start=1):
        ts = max(0.05, min(dur_s - 0.05, dur_s * frac))
        out_png = out_dir / f"probe_{idx}.png"
        try:
            code, _, _ = run_ffmpeg(
                ["-y", "-ss", f"{ts:.3f}", "-i", str(mp4_path), "-frames:v", "1", "-q:v", "2", str(out_png)],
                timeout=30.0,
            )
            if code == 0 and out_png.exists() and out_png.stat().st_size > 0:
                frames.append(out_png)
        except Exception:
            break
    return frames


def _pick_html_probe_frames(frames_dir: Path) -> list[Path]:
    """Select up to 3 representative frames (25%, 55%, 85%) from an HTML frame sequence directory."""
    if not frames_dir.exists():
        return []
    all_frames = sorted(frames_dir.glob("frame_*.png"))
    if not all_frames:
        return []
    n = len(all_frames)
    idxs = sorted({min(n - 1, max(0, int(n * frac))) for frac in (0.25, 0.55, 0.85)})
    return [all_frames[i] for i in idxs]


async def _audit_asset_visuals(
    asset: AssetSpec,
    scene: SceneSpec | None,
    image_paths: list[Path],
    llm: LLMGatewayProtocol,
) -> tuple[bool, str]:
    """Run single-asset multimodal Vision QA; returns (passed, actionable_feedback)."""
    valid_imgs = [p for p in image_paths if p.exists() and p.stat().st_size > 0]
    if not valid_imgs:
        return True, ""

    prompt = (
        f"请审查单个教学视觉资产 `{asset.asset_id}`（类型：{asset.asset_type}，标题：{asset.title}）：\n"
        f"- 画面描述：{asset.description}\n"
        f"- 构图要求：{asset.composition}\n"
        f"- 预期屏幕文字：{json.dumps(asset.on_screen_text, ensure_ascii=False)}\n"
    )
    if scene and scene.narration:
        prompt += f"- 对应口播：{scene.narration[:240]}\n"

    try:
        audit = await llm.complete_vision_structured(
            role="visual_qa",
            system_prompt=VISION_QA_SYSTEM,
            user_prompt=prompt,
            image_paths=valid_imgs[:3],
            response_model=AuditReport,
        )
    except (NotImplementedError, VisionUnsupportedError):
        return True, ""
    except Exception as exc:
        job = get_active_job()
        if job is not None and hasattr(job, "log"):
            try:
                job.log(f"⚠ [visual_qa/{asset.asset_id}] 视觉检查调用异常，已自动回退为纯 DOM 几何检查继续出片：{str(exc)[:140]}")
            except Exception:
                pass
        return True, ""

    if audit.is_passed:
        return True, ""

    issues = audit.blocking_issues or audit.issues
    lines = [
        f"- [{iss.issue_type}] {iss.description}"
        + (f"（修复建议：{iss.recommended_action}）" if iss.recommended_action else "")
        for iss in issues
    ]
    feedback = "\n".join(lines) if lines else (audit.summary or "视觉质检未通过，请优化布局并消除元素重叠。")
    return False, feedback


_ERR_TIME_RE = re.compile(r"\bat t=\d+(?:\.\d+)?s\b")
_ERR_COORD_RE = re.compile(r"\([^)]*(?:x=|y=|w=|h=|\d+% overlap)[^)]*\)")
_ERR_LINE_COL_RE = re.compile(r"\bline\s+\d+(?:,\s*column\s+\d+)?\b", re.IGNORECASE)
_ERR_QUOTED_RE = re.compile(r'"[^"]*"')
_ERR_NUM_RE = re.compile(r"\d+(?:\.\d+)?(?:px|%|s)?")


def _error_signature(error_text: str) -> str:
    """Normalize layout/validation diagnostics into a stable root-cause signature for repeat detection."""
    lines = [ln.strip() for ln in (error_text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    head = " | ".join(lines[:2])
    norm = _ERR_TIME_RE.sub("", head)
    norm = _ERR_COORD_RE.sub("", norm)
    norm = _ERR_QUOTED_RE.sub('""', norm)
    norm = _ERR_LINE_COL_RE.sub("line N", norm)
    norm = _ERR_NUM_RE.sub("N", norm)
    norm = re.sub(r"\s+", " ", norm).strip().lower()
    return norm[:200]


def _is_truncated_or_runaway_code(code: str, error_text: str, lang: str) -> bool:
    """Detect token-limit truncation or runaway repetition loops so broken output is never fed back.

    Avoids false positives on legitimate 450-750 line closed HTML/TSX files so valid code can be repaired via
    cheap SEARCH/REPLACE patches instead of being discarded for a blind full rewrite.
    """
    if not code or not code.strip():
        return False
    low_err = (error_text or "").lower()
    low_code = code.lower()
    lines = code.splitlines()
    if len(code) > 34000 or len(lines) > 850:
        return True
    if lang == "svg":
        if "</svg>" not in low_code:
            return True
        if any(tok in low_err for tok in ("unclosed token", "no element found", "premature end")):
            return True
    elif lang == "html":
        if "</html>" not in low_code:
            return True
    elif lang == "tsx":
        if "export default" not in code or code.count("{") > code.count("}") + 2:
            return True
    # Detect degenerate LLM repetition loops (e.g. dozens of repeated SVG/DOM nodes) even if root tag closed.
    if len(lines) >= 45:
        tpl_counts: dict[str, int] = {}
        for ln in lines:
            s = ln.strip()
            if len(s) < 18:
                continue
            tpl = re.sub(r"\d+(?:\.\d+)?", "N", s)
            cnt = tpl_counts.get(tpl, 0) + 1
            if cnt >= 45:
                return True
            tpl_counts[tpl] = cnt
    return False


def _resolve_escalated_reasoning_override(llm: Any, target_effort: str | None = "medium") -> str | None:
    """Escalate reasoning to `target_effort` (same model) on late repair rounds, without downgrading high/max.

    Returns None (no escalation) when `target_effort` is empty/"none"/"auto" so users who disabled thinking
    to save tokens never silently pay for 10K+ hidden reasoning tokens on repair calls.
    """
    target = (target_effort or "").strip().lower()
    if target in ("", "none", "auto"):
        return None
    target_effort = target
    cfg = getattr(llm, "config", None)
    if cfg is not None and hasattr(cfg, "reasoning_effort_for_role"):
        try:
            cur = (cfg.reasoning_effort_for_role("visual_coder") or "").strip().lower()
            if cur in ("high", "max"):
                return None
        except Exception:
            pass
    return target_effort


def _format_repair_block(
    prev_code: str,
    error_feedback: str,
    lang: str,
    max_chars: int = 18000,
    *,
    force_rewrite: bool = False,
    truncated_runaway: bool = False,
) -> str:
    """Attach exact error diagnostics and either surgical numbered code or a clean-rewrite directive."""
    if not error_feedback:
        return ""
    if truncated_runaway:
        line_cap = 140 if lang == "svg" else 200
        return (
            f"\n\n【上一次生成发生输出截断或陷入重复代码循环（已自动丢弃残缺源码）】\n{error_feedback}\n\n"
            f"【必须从零重写极简完整版本】\n"
            f"- 严禁延续上一次的残缺结构或循环生成大量重复图形/点阵元素；\n"
            f"- 请将完整代码严格控制在 {line_cap} 行以内，只保留核心卡片、清晰短文字与必要连线，并确保根节点闭合完整。"
        )
    if force_rewrite:
        layout_hint = (
            "严禁对中间标签/底部横幅使用 position: absolute 叠在卡片上，严禁两栏 gap: 0 贴边；"
            ".d2l-canvas 默认是纵向 column，左右双栏必须内嵌 .d2l-cols-2（或左右对照+中栏说明用 .d2l-split + .d2l-split-mid），严禁覆写 .d2l-canvas 导致纵向堆叠越界 y>935，结论横幅直接用文档流 .d2l-banner。"
            if lang == "html"
            else "请改用更简洁清晰的分栏/网格卡片坐标排布，拉开卡片与文字间距，确保零碰撞、零截断。"
        )
        return (
            f"\n\n【上一轮局部微调后仍触发完全相同的布局/质检报错，请勿沿用旧布局！】\n{error_feedback}\n\n"
            f"【请丢弃旧布局方案并从零重构】\n"
            f"- 局部修补已无法解决根因，请彻底更换为更稳健的排版结构重新生成完整可运行源码；\n"
            f"- {layout_hint}"
        )
    block = f"\n\n【上一次生成渲染报错（必须修复）】\n{error_feedback}"
    if prev_code.strip():
        lines = prev_code.splitlines()
        numbered = "\n".join(f"{i + 1:03d}: {ln}" for i, ln in enumerate(lines))
        if len(numbered) > max_chars:
            numbered = numbered[:max_chars] + "\n... (truncated)"
        block += (
            "\n\n【上一次生成的源码（请严格依据上述报错行号/元素做最小精准修复，并输出完整可运行的最终源码，不要推倒重写引入新问题）】\n"
            f"```{lang}\n{numbered}\n```"
        )
    return block


_PATCH_BLOCK_RE = re.compile(
    r"<{5,}[ \t]*SEARCH[^\n]*\n(.*?)\n?={5,}[ \t]*\n(.*?)\n?>{5,}[ \t]*REPLACE",
    re.DOTALL,
)
_NUMBERED_LINE_PREFIX_RE = re.compile(r"^\d{3}:\s?", re.MULTILINE)
_FULL_DOC_MARKERS: dict[str, str] = {"svg": "</svg>", "html": "</html>", "tsx": "export default"}


def _strip_optional_line_numbers(snippet: str, full_code: str) -> str:
    if _NUMBERED_LINE_PREFIX_RE.search(snippet) and not _NUMBERED_LINE_PREFIX_RE.search(full_code):
        return _NUMBERED_LINE_PREFIX_RE.sub("", snippet)
    return snippet


def _apply_search_replace_patch(code: str, patch_text: str) -> str | None:
    """Apply SEARCH/REPLACE blocks to `code`; returns patched code, or None if any block cannot be applied uniquely."""
    norm_patch = (patch_text or "").replace("\r\n", "\n")
    blocks = _PATCH_BLOCK_RE.findall(norm_patch)
    if not blocks:
        return None
    out = (code or "").replace("\r\n", "\n")
    for raw_search, raw_replace in blocks:
        search = _strip_optional_line_numbers(raw_search.replace("\r\n", "\n"), out)
        replace = _strip_optional_line_numbers(raw_replace.replace("\r\n", "\n"), out)
        if not search.strip():
            return None
        cnt = out.count(search)
        if cnt == 1:
            out = out.replace(search, replace, 1)
            continue
        if cnt > 1:
            return None
        # Whitespace-tolerant fallback: match stripped lines as one contiguous unique window.
        src_lines = out.split("\n")
        s_lines = [ln.strip() for ln in search.strip("\n").split("\n")]
        n = len(s_lines)
        stripped_src = [ln.strip() for ln in src_lines]
        hits = [i for i in range(len(src_lines) - n + 1) if stripped_src[i : i + n] == s_lines]
        if len(hits) != 1:
            return None
        i = hits[0]
        rep_body = replace.strip("\n")
        rep_lines = rep_body.split("\n") if rep_body else []
        out = "\n".join(src_lines[:i] + rep_lines + src_lines[i + n :])
    return out


def _format_patch_repair_block(prev_code: str, error_feedback: str, lang: str) -> str:
    """Ask for minimal SEARCH/REPLACE patches instead of a full regeneration (cuts repair output tokens ~80%)."""
    code = (prev_code or "").replace("\r\n", "\n").rstrip()
    return (
        f"\n\n【上一次生成渲染报错（必须修复）】\n{error_feedback}\n\n"
        f"【上一次生成的源码】\n```{lang}\n{code}\n```\n\n"
        "【本轮为「最小补丁修复」模式：严禁输出完整源码】\n"
        "只针对上述报错根因输出 1~6 个 SEARCH/REPLACE 补丁块，格式必须严格如下（标记行原样输出）：\n"
        "<<<<<<< SEARCH\n"
        "（从上方源码逐字复制的连续若干行，保留原缩进，必须在源码中唯一出现，通常 1~10 行）\n"
        "=======\n"
        "（替换后的新内容）\n"
        ">>>>>>> REPLACE\n"
        "- 多处修改请输出多个补丁块并按源码先后顺序排列；补丁块之外不要输出任何解释或代码；\n"
        "- 优先通过调整布局容器、间距、尺寸、层级或显隐时间等最少改动消除报错，不要改动无关代码。"
    )


def _fallback_meta_path(project_assets_dir: Path, asset_id: str) -> Path:
    return project_assets_dir / f"{asset_id}.fallback.json"


def _write_svg_fallback_meta(
    project_assets_dir: Path,
    asset_id: str,
    orig_type: str,
    repair_attempts: int,
    error_message: str,
) -> None:
    try:
        _fallback_meta_path(project_assets_dir, asset_id).write_text(
            _compact_json(
                {
                    "orig_type": orig_type,
                    "repair_attempts": repair_attempts,
                    "error_message": error_message,
                }
            ),
            encoding="utf-8",
        )
    except Exception:
        pass


def _clear_svg_fallback_meta(project_assets_dir: Path, asset_id: str) -> None:
    try:
        _fallback_meta_path(project_assets_dir, asset_id).unlink(missing_ok=True)
    except Exception:
        pass


def _load_cached_svg_fallback(asset: AssetSpec, project_assets_dir: Path) -> ProducedAsset | None:
    """Reuse an already-rendered SVG fallback on `force=False` (e.g. incremental MP4 recompose or resume)."""
    meta_file = _fallback_meta_path(project_assets_dir, asset.asset_id)
    svg_file = project_assets_dir / f"{asset.asset_id}.svg"
    png_file = project_assets_dir / f"{asset.asset_id}.png"
    if not (meta_file.exists() and svg_file.exists() and png_file.exists()):
        return None
    try:
        if png_file.stat().st_size <= 0:
            return None
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        if meta.get("orig_type") != asset.asset_type:
            return None
        if validate_svg_code(svg_file.read_text(encoding="utf-8"), expected_width=asset.width, expected_height=asset.height):
            return None
        return ProducedAsset(
            asset_id=asset.asset_id,
            scene_ids=asset.scene_ids,
            asset_type="svg",
            source_code_path=str(svg_file),
            rendered_path=str(png_file),
            staged_timeline_source_type="image",
            staged_timeline_rel_path=f"assets/{asset.asset_id}.png",
            width=asset.width,
            height=asset.height,
            duration_ms=asset.duration_ms,
            render_status="SUCCESS",
            repair_attempts=int(meta.get("repair_attempts") or 0),
            error_message=str(meta.get("error_message") or f"fallback_from_{asset.asset_type}"),
        )
    except Exception:
        return None


def _spec_hash_path(project_assets_dir: Path, asset_id: str) -> Path:
    return project_assets_dir / f"{asset_id}.spec.sha256"


def _compute_asset_spec_hash(asset_compact: str, timing_cues: str) -> str:
    h = hashlib.sha256()
    h.update(asset_compact.encode("utf-8"))
    h.update(b"\n--CUES--\n")
    h.update((timing_cues or "").encode("utf-8"))
    return h.hexdigest()


def _write_asset_spec_hash(project_assets_dir: Path, asset_id: str, spec_hash: str) -> None:
    try:
        _spec_hash_path(project_assets_dir, asset_id).write_text(spec_hash, encoding="utf-8")
    except OSError:
        pass


def _is_spec_hash_fresh(project_assets_dir: Path, asset_id: str, expected_spec_hash: str | None) -> bool:
    """If a spec sidecar exists on disk, require an exact match so stale assets from prior storyboards never reuse."""
    if not expected_spec_hash:
        return True
    p = _spec_hash_path(project_assets_dir, asset_id)
    if not p.exists():
        return True
    try:
        return p.read_text(encoding="utf-8").strip() == expected_spec_hash
    except OSError:
        return False


def _is_asset_cached_on_disk(
    asset: AssetSpec,
    project_assets_dir: Path,
    fps: int,
    *,
    allow_svg_fallback: bool = True,
    expected_spec_hash: str | None = None,
) -> bool:
    """Fast check whether an LLM-authored asset will hit disk cache without making any LLM call."""
    if not _is_spec_hash_fresh(project_assets_dir, asset.asset_id, expected_spec_hash):
        return False
    try:
        if asset.asset_type == "svg":
            svg_file = project_assets_dir / f"{asset.asset_id}.svg"
            png_file = project_assets_dir / f"{asset.asset_id}.png"
            return (
                svg_file.exists()
                and png_file.exists()
                and png_file.stat().st_size > 0
                and not validate_svg_code(
                    svg_file.read_text(encoding="utf-8"),
                    expected_width=asset.width,
                    expected_height=asset.height,
                )
            )
        if asset.asset_type == "html_anim":
            html_file = project_assets_dir / f"{asset.asset_id}.html"
            frames_dir = project_assets_dir / f"{asset.asset_id}_frames"
            expected_min_frames = max(1, round((asset.duration_ms / 1000.0) * fps))
            if (
                html_file.exists()
                and (project_assets_dir / f"{asset.asset_id}_preview.png").exists()
                and (frames_dir / "frame_00001.png").exists()
                and (frames_dir / f"frame_{expected_min_frames:05d}.png").exists()
            ):
                html_txt = html_file.read_text(encoding="utf-8")
                if not validate_html_anim_code(html_txt) and not is_stage_runtime_outdated(html_txt):
                    # Guard legacy cached HTML (without sidecar) against stale mismatched duration D
                    m_d = re.search(r"\b(?:var|let|const)\s+D\s*=\s*(\d+(?:\.\d+)?)\s*[;,\n]", html_txt)
                    if m_d:
                        dur_s = max(1.0, (asset.duration_ms + 150) / 1000.0)
                        if abs(float(m_d.group(1)) - dur_s) > max(2.0, dur_s * 0.15):
                            return False
                    return True
            return bool(allow_svg_fallback and _load_cached_svg_fallback(asset, project_assets_dir) is not None)
        if asset.asset_type == "remotion_motion":
            tsx_file = project_assets_dir / f"{asset.asset_id}.tsx"
            mp4_file = project_assets_dir / f"{asset.asset_id}.mp4"
            if (
                tsx_file.exists()
                and mp4_file.exists()
                and mp4_file.stat().st_size > 0
                and not validate_remotion_tsx_code(tsx_file.read_text(encoding="utf-8"))
            ):
                return True
            return bool(allow_svg_fallback and _load_cached_svg_fallback(asset, project_assets_dir) is not None)
    except Exception:
        return False
    return False


async def _produce_single_asset(
    lesson_id: str,
    asset: AssetSpec,
    scene: SceneSpec | None,
    timing_cues: str,
    kp_lookup: dict[str, Any],
    style_guide: dict[str, Any],
    project_assets_dir: Path,
    max_repair_rounds: int,
    fps: int,
    llm: LLMGatewayProtocol,
    media: MediaServiceGateway,
    force: bool = False,
    enable_vision_qa: bool = False,
    llm_sem: asyncio.Semaphore | None = None,
    on_status: Callable[[str], None] | None = None,
    allow_svg_fallback: bool = True,
    lesson_visual_prefix: str | None = None,
    enable_deterministic_card_templates: bool = True,
    on_first_llm_done: Callable[[], None] | None = None,
    enable_patch_repair: bool = True,
    repair_reasoning_effort: str | None = None,
    svg_fallback_rounds: int = 2,
    scene_index: int | None = None,
    total_scenes: int | None = None,
    trailing_summary_start: int | None = None,
    skip_env_preflight: bool = False,
) -> ProducedAsset:
    """Isolated single-asset context: deterministic card template or LLM code -> static safety gate -> render -> self-repair."""
    project_assets_dir.mkdir(parents=True, exist_ok=True)
    if not skip_env_preflight and (force or not _is_asset_cached_on_disk(asset, project_assets_dir, fps)):
        preflight_s4 = getattr(media, "ensure_stage4_environment", None)
        if preflight_s4 is not None:
            await preflight_s4(
                require_remotion=(asset.asset_type == "remotion_motion"),
                require_browser=True,
                require_compose=False,
            )
    shared_prefix = (
        lesson_visual_prefix
        if lesson_visual_prefix is not None
        else _build_lesson_visual_prefix(style_guide, kp_lookup)
    )
    # When clause-level timing_cues are present, they already carry the full narration text; avoid sending narration twice.
    speech_block = (
        f"口播关键时间锚点（相对本镜头起点秒数）：\n{timing_cues}\n"
        if timing_cues
        else (f"对应镜头口播原文：\n{scene.narration}\n" if scene else "")
    )
    asset_dict = asset.model_dump(exclude_none=True)
    if not asset_dict.get("required_elements"):
        asset_dict.pop("required_elements", None)
    asset_compact = _compact_json(asset_dict)
    asset_spec_hash = _compute_asset_spec_hash(asset_compact, timing_cues)
    spec_cache_fresh = _is_spec_hash_fresh(project_assets_dir, asset.asset_id, asset_spec_hash)
    first_llm_notified = False

    def _notify_first_llm() -> None:
        nonlocal first_llm_notified
        if not first_llm_notified and on_first_llm_done is not None:
            first_llm_notified = True
            try:
                on_first_llm_done()
            except Exception:
                pass

    def _say(msg: str) -> None:
        if on_status:
            try:
                on_status(msg)
            except Exception:
                pass

    try:
        _cc_params = inspect.signature(llm.complete_code).parameters
        _supports_reasoning_override = "reasoning_override" in _cc_params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in _cc_params.values()
        )
    except (TypeError, ValueError):
        _supports_reasoning_override = False

    async def _call_code_llm(
        system_prompt: str,
        user_prompt: str,
        expected_tag: str,
        *,
        reasoning_override: str | None = None,
    ) -> str:
        extra_kwargs: dict[str, Any] = {}
        if reasoning_override is not None and _supports_reasoning_override:
            extra_kwargs["reasoning_override"] = reasoning_override
        try:
            if llm_sem is not None:
                async with llm_sem:
                    return await llm.complete_code(
                        role="visual_coder",
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        expected_tag=expected_tag,
                        **extra_kwargs,
                    )
            return await llm.complete_code(
                role="visual_coder",
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                expected_tag=expected_tag,
                **extra_kwargs,
            )
        finally:
            _notify_first_llm()

    def _escalation(attempt: int, threshold: int) -> str | None:
        if attempt < threshold or not repair_reasoning_effort:
            return None
        return _resolve_escalated_reasoning_override(llm, repair_reasoning_effort)

    async def _author_code(
        system_prompt: str,
        base_prompt: str,
        lang: str,
        expected_tag: str,
        *,
        prev_code: str,
        error_feedback: str,
        force_rewrite: bool,
        truncated_runaway: bool,
        reasoning_override: str | None,
        static_validator: Callable[[str], list[str]] | None = None,
    ) -> tuple[str, bool]:
        """Return (code, patched). Repairs try a cheap SEARCH/REPLACE patch first, then fall back to full regeneration."""
        if (
            enable_patch_repair
            and error_feedback
            and prev_code.strip()
            and not force_rewrite
            and not truncated_runaway
        ):
            raw_patch = await _call_code_llm(
                system_prompt,
                base_prompt + _format_patch_repair_block(prev_code, error_feedback, lang),
                "patch",
                reasoning_override=reasoning_override,
            )
            patched = _apply_search_replace_patch(prev_code, raw_patch)
            if patched is not None and patched.strip() != prev_code.replace("\r\n", "\n").strip():
                if static_validator is None or not static_validator(patched):
                    return patched, True
                _say(f"⚠ [D1] {asset.asset_id} 补丁引入静态校验错误，保留原码回退整段修复...")
            else:
                marker = _FULL_DOC_MARKERS.get(lang, "")
                if patched is None and marker and marker in (raw_patch or "").lower():
                    # Model ignored patch mode and returned a full document: accept it instead of paying for another call.
                    extracted = extract_code_payload(raw_patch, expected_tag=expected_tag)
                    if static_validator is None or not static_validator(extracted):
                        return extracted, False
                _say(f"⚠ [D1] {asset.asset_id} 补丁未能精确匹配源码，回退整段修复...")
        full_prompt = base_prompt + _format_repair_block(
            prev_code,
            error_feedback,
            lang,
            force_rewrite=force_rewrite,
            truncated_runaway=truncated_runaway,
        )
        code = await _call_code_llm(system_prompt, full_prompt, expected_tag, reasoning_override=reasoning_override)
        return code, False

    # -------------------------------------------------------------------------
    # Zero-token deterministic whiteboard templates for title_card & summary_card
    # -------------------------------------------------------------------------
    if enable_deterministic_card_templates and is_deterministic_card_eligible(
        asset,
        scene_index=scene_index,
        total_scenes=total_scenes,
        trailing_summary_start=trailing_summary_start,
    ):
        if asset.asset_type == "svg":
            svg_file = project_assets_dir / f"{asset.asset_id}.svg"
            png_file = project_assets_dir / f"{asset.asset_id}.png"
            if (
                not force
                and spec_cache_fresh
                and svg_file.exists()
                and png_file.exists()
                and png_file.stat().st_size > 0
                and not validate_svg_code(
                    svg_file.read_text(encoding="utf-8"),
                    expected_width=asset.width,
                    expected_height=asset.height,
                )
            ):
                _notify_first_llm()
                return ProducedAsset(
                    asset_id=asset.asset_id,
                    scene_ids=asset.scene_ids,
                    asset_type="svg",
                    source_code_path=str(svg_file),
                    rendered_path=str(png_file),
                    staged_timeline_source_type="image",
                    staged_timeline_rel_path=f"assets/{asset.asset_id}.png",
                    width=asset.width,
                    height=asset.height,
                    duration_ms=asset.duration_ms,
                    render_status="SUCCESS",
                )
            tpl_svg = render_deterministic_card_svg(
                lesson_id=lesson_id,
                asset=asset,
                kp_lookup=kp_lookup,
                style_guide=style_guide,
            )
            if not validate_svg_code(tpl_svg, expected_width=asset.width, expected_height=asset.height):
                svg_file.write_text(tpl_svg, encoding="utf-8")
                _say(f"[D1] {asset.asset_id} ({asset.visual_type}): 命中确定性白板模板（0 Token），正在渲染...")
                try:
                    rendered_png, timeline_rel = await media.render_svg(
                        lesson_id=lesson_id,
                        asset_id=asset.asset_id,
                        svg_code=tpl_svg,
                        project_assets_dir=project_assets_dir,
                    )
                    _notify_first_llm()
                    _write_asset_spec_hash(project_assets_dir, asset.asset_id, asset_spec_hash)
                    return ProducedAsset(
                        asset_id=asset.asset_id,
                        scene_ids=asset.scene_ids,
                        asset_type="svg",
                        source_code_path=str(svg_file),
                        rendered_path=str(rendered_png),
                        staged_timeline_source_type="image",
                        staged_timeline_rel_path=timeline_rel,
                        width=asset.width,
                        height=asset.height,
                        duration_ms=asset.duration_ms,
                        render_status="SUCCESS",
                    )
                except Exception as exc:
                    _say(f"⚠ [D1] {asset.asset_id} 模板渲染异常，回退大模型生成：{str(exc)[:100]}")
        elif asset.asset_type in ("html_anim", "remotion_motion"):
            html_file = project_assets_dir / f"{asset.asset_id}.html"
            render_ms = max(1000, asset.duration_ms + 150)
            frames_dir = project_assets_dir / f"{asset.asset_id}_frames"
            expected_min_frames = max(1, round((asset.duration_ms / 1000.0) * fps))
            if (
                not force
                and spec_cache_fresh
                and html_file.exists()
                and (project_assets_dir / f"{asset.asset_id}_preview.png").exists()
                and not validate_html_anim_code(html_file.read_text(encoding="utf-8"))
                and (frames_dir / "frame_00001.png").exists()
                and (frames_dir / f"frame_{expected_min_frames:05d}.png").exists()
            ):
                _notify_first_llm()
                return ProducedAsset(
                    asset_id=asset.asset_id,
                    scene_ids=asset.scene_ids,
                    asset_type="html_anim",
                    source_code_path=str(html_file),
                    rendered_path=str(frames_dir),
                    staged_timeline_source_type="frames",
                    staged_timeline_rel_path=f"assets/{asset.asset_id}_frames/frame_%05d.png",
                    width=asset.width,
                    height=asset.height,
                    duration_ms=render_ms,
                    render_status="SUCCESS",
                )
            tpl_html = render_deterministic_card_html(
                lesson_id=lesson_id,
                asset=asset,
                timing_cues=timing_cues,
                kp_lookup=kp_lookup,
                style_guide=style_guide,
                duration_ms=render_ms,
            )
            if not validate_html_anim_code(tpl_html):
                html_file.write_text(tpl_html, encoding="utf-8")
                _say(f"[D1] {asset.asset_id} ({asset.visual_type}): 命中确定性白板动效模板（0 Token），正在渲染帧序列...")
                try:
                    frames_dir, frame_pattern = await media.render_html_frames(
                        lesson_id=lesson_id,
                        asset_id=asset.asset_id,
                        html_code=tpl_html,
                        duration_ms=render_ms,
                        fps=fps,
                        width=asset.width,
                        height=asset.height,
                        project_assets_dir=project_assets_dir,
                    )
                    _notify_first_llm()
                    _write_asset_spec_hash(project_assets_dir, asset.asset_id, asset_spec_hash)
                    return ProducedAsset(
                        asset_id=asset.asset_id,
                        scene_ids=asset.scene_ids,
                        asset_type="html_anim",
                        source_code_path=str(html_file),
                        rendered_path=str(frames_dir),
                        staged_timeline_source_type="frames",
                        staged_timeline_rel_path=frame_pattern,
                        width=asset.width,
                        height=asset.height,
                        duration_ms=render_ms,
                        render_status="SUCCESS",
                    )
                except Exception as exc:
                    _say(f"⚠ [D1] {asset.asset_id} 模板动效渲染异常，回退大模型生成：{str(exc)[:100]}")

    async def _try_deterministic_template_fallback(orig_type: str, orig_error: str) -> ProducedAsset | None:
        """Level-3 zero-token deterministic whiteboard SVG fallback guaranteeing collision-free delivery."""
        if not allow_svg_fallback or not hasattr(media, "render_svg"):
            return None
        _say(
            f"⚠ [D1] {asset.asset_id} ({orig_type}) 静态 SVG 亦未通过，启用零 Token 确定性白板模板终极保底出片..."
        )
        svg_file = project_assets_dir / f"{asset.asset_id}.svg"
        tpl_svg = render_deterministic_fallback_svg(
            lesson_id=lesson_id,
            asset=asset,
            kp_lookup=kp_lookup,
            style_guide=style_guide,
        )
        st_errs = validate_svg_code(tpl_svg, expected_width=asset.width, expected_height=asset.height)
        if st_errs:
            _say(f"⚠ [D1] {asset.asset_id} 确定性白板模板静态校验异常：{st_errs[0][:120]}")
            return None
        svg_file.write_text(tpl_svg, encoding="utf-8")
        try:
            rendered_png, timeline_rel = await media.render_svg(
                lesson_id=lesson_id,
                asset_id=asset.asset_id,
                svg_code=tpl_svg,
                project_assets_dir=project_assets_dir,
            )
            err_msg = f"fallback_template_from_{orig_type}: {orig_error[:240]}"
            if orig_type != "svg":
                _write_svg_fallback_meta(project_assets_dir, asset.asset_id, orig_type, max_repair_rounds + 3, err_msg)
            _say(f"✓ [D1] {asset.asset_id} 零 Token 确定性白板模板保底渲染成功（后续可随时在工坊单镜重绘升级）")
            return ProducedAsset(
                asset_id=asset.asset_id,
                scene_ids=asset.scene_ids,
                asset_type="svg",
                source_code_path=str(svg_file),
                rendered_path=str(rendered_png),
                staged_timeline_source_type="image",
                staged_timeline_rel_path=timeline_rel,
                width=asset.width,
                height=asset.height,
                duration_ms=asset.duration_ms,
                render_status="SUCCESS",
                repair_attempts=max_repair_rounds + 3,
                error_message=err_msg,
            )
        except Exception as exc:
            _say(f"⚠ [D1] {asset.asset_id} 确定性白板模板保底渲染异常：{str(exc)[:140]}")
            return None

    async def _try_static_svg_fallback(orig_type: str, orig_error: str) -> ProducedAsset | None:
        """Level-2 clean static SVG fallback when dynamic HTML/Remotion fails all code-repair rounds."""
        if not allow_svg_fallback or svg_fallback_rounds <= 0 or not hasattr(media, "render_svg"):
            return None
        _say(
            f"⚠ [D1] {asset.asset_id} ({orig_type}) 多次动效修复仍未通过，自动降级生成静态白板 SVG 保底出片..."
        )
        svg_file = project_assets_dir / f"{asset.asset_id}.svg"
        fb_code_err = ""
        fb_prev_code = ""
        fb_prev_sig = ""
        svg_validator = lambda c: validate_svg_code(c, expected_width=asset.width, expected_height=asset.height)
        for fb_attempt in range(svg_fallback_rounds):
            fb_runaway = _is_truncated_or_runaway_code(fb_prev_code, fb_code_err, "svg")
            fb_sig = _error_signature(fb_code_err)
            fb_rewrite = bool(fb_attempt >= 1 and fb_prev_sig and fb_sig and fb_sig == fb_prev_sig)
            fb_reasoning = _escalation(fb_attempt, 1)
            if fb_attempt >= 1:
                if fb_runaway:
                    _say(
                        f"⚠ [D1] {asset.asset_id} 保底静态 SVG 检测到输出截断/复读，已丢弃残码"
                        + (f"并开启思考模式（{fb_reasoning}，模型不变）重写..." if fb_reasoning else "重写...")
                    )
                elif fb_reasoning:
                    _say(f"[D1] {asset.asset_id} 保底静态 SVG 第 2 次修复：开启思考模式（{fb_reasoning}，模型不变）...")
            fb_base_prompt = (
                f"{shared_prefix}\n\n"
                f"当前待制作视觉资产规格（AssetSpec，已降级为清晰静态白板 SVG）：\n{asset_compact}"
            )
            try:
                svg_code, _ = await _author_code(
                    SVG_VISUAL_CODER_SYSTEM,
                    fb_base_prompt,
                    "svg",
                    "svg",
                    prev_code=fb_prev_code,
                    error_feedback=fb_code_err,
                    force_rewrite=fb_rewrite,
                    truncated_runaway=fb_runaway,
                    reasoning_override=fb_reasoning,
                    static_validator=svg_validator,
                )
            except (asyncio.CancelledError, FatalLLMAuthError):
                raise
            except Exception as exc:
                fb_code_err = f"保底静态 SVG 生成异常（{type(exc).__name__}）：{exc}"
                _say(f"⚠ [D1] {asset.asset_id} 保底静态 SVG 第 {fb_attempt + 1} 次 LLM 失败：{str(exc)[:120]}")
                return None
            fb_prev_sig = fb_sig
            fb_prev_code = svg_code
            st_errs = validate_svg_code(svg_code, expected_width=asset.width, expected_height=asset.height)
            if st_errs:
                fb_code_err = "静态 SVG 校验未通过：\n- " + "\n- ".join(st_errs)
                _say(f"⚠ [D1] {asset.asset_id} 保底静态 SVG 第 {fb_attempt + 1} 次静态校验未通过：{st_errs[0][:120]}")
                continue
            svg_file.write_text(svg_code, encoding="utf-8")
            try:
                rendered_png, timeline_rel = await media.render_svg(
                    lesson_id=lesson_id,
                    asset_id=asset.asset_id,
                    svg_code=svg_code,
                    project_assets_dir=project_assets_dir,
                )
                err_msg = f"fallback_from_{orig_type}: {orig_error[:240]}"
                _write_svg_fallback_meta(
                    project_assets_dir, asset.asset_id, orig_type, max_repair_rounds + 1 + fb_attempt, err_msg
                )
                _say(f"✓ [D1] {asset.asset_id} 静态白板 SVG 保底渲染成功（后续可随时在工坊单镜重绘升级动效）")
                return ProducedAsset(
                    asset_id=asset.asset_id,
                    scene_ids=asset.scene_ids,
                    asset_type="svg",
                    source_code_path=str(svg_file),
                    rendered_path=str(rendered_png),
                    staged_timeline_source_type="image",
                    staged_timeline_rel_path=timeline_rel,
                    width=asset.width,
                    height=asset.height,
                    duration_ms=asset.duration_ms,
                    render_status="SUCCESS",
                    repair_attempts=max_repair_rounds + 1 + fb_attempt,
                    error_message=err_msg,
                )
            except Exception as exc:
                fb_code_err = f"视觉渲染引擎 (Playwright/SVG) 渲染失败：{exc}"
                _say(f"⚠ [D1] {asset.asset_id} 保底静态 SVG 第 {fb_attempt + 1} 次渲染/质检失败：{str(exc)[:140]}")
        _say(f"⚠ [D1] {asset.asset_id} 静态白板 SVG 保底亦未通过：{fb_code_err[:140]}")
        return None

    # -------------------------------------------------------------------------
    # Branch A: Static SVG -> visual_render (Playwright) -> PNG
    # -------------------------------------------------------------------------
    if asset.asset_type == "svg":
        svg_file = project_assets_dir / f"{asset.asset_id}.svg"
        png_file = project_assets_dir / f"{asset.asset_id}.png"

        if (
            not force
            and spec_cache_fresh
            and svg_file.exists()
            and png_file.exists()
            and png_file.stat().st_size > 0
            and not validate_svg_code(
                svg_file.read_text(encoding="utf-8"),
                expected_width=asset.width,
                expected_height=asset.height,
            )
        ):
            return ProducedAsset(
                asset_id=asset.asset_id,
                scene_ids=asset.scene_ids,
                asset_type="svg",
                source_code_path=str(svg_file),
                rendered_path=str(png_file),
                staged_timeline_source_type="image",
                staged_timeline_rel_path=f"assets/{asset.asset_id}.png",
                width=asset.width,
                height=asset.height,
                duration_ms=asset.duration_ms,
                render_status="SUCCESS",
            )

        code_error_feedback = ""
        prev_code = ""
        prev_error_sig = ""
        last_error = ""
        llm_error_count = 0
        last_failure_was_llm = False
        for attempt in range(max_repair_rounds + 1):
            cur_err_sig = _error_signature(code_error_feedback)
            is_runaway = _is_truncated_or_runaway_code(prev_code, code_error_feedback, "svg")
            force_rewrite = bool(attempt >= 2 and prev_error_sig and cur_err_sig and cur_err_sig == prev_error_sig)
            escalated_reasoning = _escalation(attempt, 2)
            base_prompt = (
                f"{shared_prefix}\n\n"
                f"当前待制作视觉资产规格（AssetSpec）：\n{asset_compact}"
            )

            mode_note = ""
            if escalated_reasoning:
                mode_note = f"，开启思考模式 {escalated_reasoning}（模型不变）"
            if is_runaway:
                mode_note += "，丢弃截断残码重写"
            elif force_rewrite:
                mode_note += "，同错切换重构布局"
            elif enable_patch_repair and code_error_feedback and prev_code.strip():
                mode_note += "，最小补丁修复"
            _say(f"[D1] {asset.asset_id} (svg): 调用视觉大模型生成代码中（第 {attempt + 1} 次{mode_note}）...")
            try:
                svg_code, _ = await _author_code(
                    SVG_VISUAL_CODER_SYSTEM,
                    base_prompt,
                    "svg",
                    "svg",
                    prev_code=prev_code,
                    error_feedback=code_error_feedback,
                    force_rewrite=force_rewrite,
                    truncated_runaway=is_runaway,
                    reasoning_override=escalated_reasoning,
                    static_validator=lambda c: validate_svg_code(
                        c, expected_width=asset.width, expected_height=asset.height
                    ),
                )
            except (asyncio.CancelledError, FatalLLMAuthError):
                raise
            except Exception as exc:
                llm_error_count += 1
                last_failure_was_llm = True
                last_error = f"视觉大模型生成 SVG 异常（{type(exc).__name__}）：{exc}"
                _say(f"⚠ [D1] {asset.asset_id} (svg) 第 {attempt + 1} 次 LLM 失败：{str(exc)[:100]}")
                if llm_error_count >= 2:
                    break
                continue
            llm_error_count = 0
            last_failure_was_llm = False
            prev_error_sig = cur_err_sig
            prev_code = svg_code
            static_errs = validate_svg_code(svg_code, expected_width=asset.width, expected_height=asset.height)
            if static_errs:
                code_error_feedback = "静态 SVG 校验未通过：\n- " + "\n- ".join(static_errs)
                last_error = code_error_feedback
                _say(f"⚠ [D1] {asset.asset_id} (svg) 第 {attempt + 1} 次静态校验未通过：{static_errs[0][:120]}")
                continue

            svg_file.write_text(svg_code, encoding="utf-8")
            _say(f"[D1] {asset.asset_id} (svg): 代码就绪，正在 Chrome 渲染与排版质检...")
            try:
                rendered_png, timeline_rel = await media.render_svg(
                    lesson_id=lesson_id,
                    asset_id=asset.asset_id,
                    svg_code=svg_code,
                    project_assets_dir=project_assets_dir,
                )
                if enable_vision_qa and attempt < max_repair_rounds:
                    v_ok, v_fb = await _audit_asset_visuals(asset, scene, [rendered_png], llm)
                    if not v_ok:
                        code_error_feedback = f"多模态视觉质检发现排版/画面缺陷（必须针对性修复）：\n{v_fb}"
                        last_error = code_error_feedback
                        _say(f"⚠ [D1] {asset.asset_id} (svg) 第 {attempt + 1} 次视觉质检需修复：{v_fb[:120]}")
                        continue
                _write_asset_spec_hash(project_assets_dir, asset.asset_id, asset_spec_hash)
                return ProducedAsset(
                    asset_id=asset.asset_id,
                    scene_ids=asset.scene_ids,
                    asset_type="svg",
                    source_code_path=str(svg_file),
                    rendered_path=str(rendered_png),
                    staged_timeline_source_type="image",
                    staged_timeline_rel_path=timeline_rel,
                    width=asset.width,
                    height=asset.height,
                    duration_ms=asset.duration_ms,
                    render_status="SUCCESS",
                    repair_attempts=attempt,
                )
            except MediaEnvironmentError:
                raise
            except Exception as exc:
                code_error_feedback = f"视觉渲染引擎 (Playwright/SVG) 渲染失败：{exc}"
                last_error = code_error_feedback
                _say(f"⚠ [D1] {asset.asset_id} (svg) 第 {attempt + 1} 次渲染/质检失败，自动修复：{str(exc)[:140]}")

        if not last_failure_was_llm:
            tpl_res = await _try_deterministic_template_fallback("svg", last_error or code_error_feedback)
            if tpl_res is not None:
                return tpl_res

        return ProducedAsset(
            asset_id=asset.asset_id,
            scene_ids=asset.scene_ids,
            asset_type="svg",
            source_code_path=str(svg_file) if svg_file.exists() else "",
            width=asset.width,
            height=asset.height,
            duration_ms=asset.duration_ms,
            render_status="FAILED",
            repair_attempts=max_repair_rounds,
            error_message=last_error or code_error_feedback,
        )

    # -------------------------------------------------------------------------
    # Branch B: Deterministic HTML Animation -> visual_render (Playwright) -> PNG sequence
    # -------------------------------------------------------------------------
    if asset.asset_type == "html_anim":
        html_file = project_assets_dir / f"{asset.asset_id}.html"
        render_ms = max(1000, asset.duration_ms + 150)
        frames_dir = project_assets_dir / f"{asset.asset_id}_frames"
        expected_min_frames = max(1, round((asset.duration_ms / 1000.0) * fps))

        if not force and spec_cache_fresh and html_file.exists():
            cached_html = html_file.read_text(encoding="utf-8")
            m_d_cached = re.search(r"\b(?:var|let|const)\s+D\s*=\s*(\d+(?:\.\d+)?)\s*[;,\n]", cached_html)
            d_ok = True
            if m_d_cached:
                dur_s_chk = max(1.0, render_ms / 1000.0)
                d_ok = abs(float(m_d_cached.group(1)) - dur_s_chk) <= max(2.0, dur_s_chk * 0.15)
            if d_ok and not validate_html_anim_code(cached_html):
                if is_stage_runtime_outdated(cached_html):
                    upgraded_html = inject_d2l_stage_runtime(cached_html, style_guide)
                    if not validate_html_anim_code(upgraded_html):
                        try:
                            html_file.write_text(upgraded_html, encoding="utf-8")
                            _say(f"[D1] {asset.asset_id} (html_anim): 热升级内置防抖运行时（0 Token），重新渲染帧序列...")
                            frames_dir, frame_pattern = await media.render_html_frames(
                                lesson_id=lesson_id,
                                asset_id=asset.asset_id,
                                html_code=upgraded_html,
                                duration_ms=render_ms,
                                fps=fps,
                                width=asset.width,
                                height=asset.height,
                                project_assets_dir=project_assets_dir,
                            )
                            _notify_first_llm()
                            _clear_svg_fallback_meta(project_assets_dir, asset.asset_id)
                            _write_asset_spec_hash(project_assets_dir, asset.asset_id, asset_spec_hash)
                            return ProducedAsset(
                                asset_id=asset.asset_id,
                                scene_ids=asset.scene_ids,
                                asset_type="html_anim",
                                source_code_path=str(html_file),
                                rendered_path=str(frames_dir),
                                staged_timeline_source_type="frames",
                                staged_timeline_rel_path=frame_pattern,
                                width=asset.width,
                                height=asset.height,
                                duration_ms=render_ms,
                                render_status="SUCCESS",
                            )
                        except Exception as exc:
                            _say(f"⚠ [D1] {asset.asset_id} 运行时热升级重渲失败，转入正常生成修复：{str(exc)[:100]}")
                elif (
                    (project_assets_dir / f"{asset.asset_id}_preview.png").exists()
                    and (frames_dir / "frame_00001.png").exists()
                    and (frames_dir / f"frame_{expected_min_frames:05d}.png").exists()
                ):
                    return ProducedAsset(
                        asset_id=asset.asset_id,
                        scene_ids=asset.scene_ids,
                        asset_type="html_anim",
                        source_code_path=str(html_file),
                        rendered_path=str(frames_dir),
                        staged_timeline_source_type="frames",
                        staged_timeline_rel_path=f"assets/{asset.asset_id}_frames/frame_%05d.png",
                        width=asset.width,
                        height=asset.height,
                        duration_ms=render_ms,
                        render_status="SUCCESS",
                    )
        if not force and spec_cache_fresh and allow_svg_fallback:
            cached_fb = _load_cached_svg_fallback(asset, project_assets_dir)
            if cached_fb is not None:
                return cached_fb

        code_error_feedback = ""
        prev_code = ""
        prev_error_sig = ""
        last_error = ""
        llm_error_count = 0
        last_failure_was_llm = False
        dur_s = render_ms / 1000.0
        for attempt in range(max_repair_rounds + 1):
            cur_err_sig = _error_signature(code_error_feedback)
            is_runaway = _is_truncated_or_runaway_code(prev_code, code_error_feedback, "html")
            force_rewrite = bool(attempt >= 2 and prev_error_sig and cur_err_sig and cur_err_sig == prev_error_sig)
            escalated_reasoning = _escalation(attempt, 2)
            base_prompt = (
                f"{shared_prefix}\n\n"
                f"当前待制作 Pro 动态 HTML 资产规格（总渲染时长 D = {dur_s:.2f}s，fps = {fps}）：\n"
                f"{asset_compact}\n\n"
                f"{speech_block}"
            )

            mode_note = ""
            if escalated_reasoning:
                mode_note = f"，开启思考模式 {escalated_reasoning}（模型不变）"
            if is_runaway:
                mode_note += "，丢弃截断残码重写"
            elif force_rewrite:
                mode_note += "，同错切换重构布局"
            elif enable_patch_repair and code_error_feedback and prev_code.strip():
                mode_note += "，最小补丁修复"
            _say(f"[D1] {asset.asset_id} (html_anim): 调用视觉大模型生成动效代码中（第 {attempt + 1} 次{mode_note}）...")
            try:
                raw_html_code, _ = await _author_code(
                    HTML_ANIM_CODER_SYSTEM,
                    base_prompt,
                    "html",
                    "html",
                    prev_code=prev_code,
                    error_feedback=code_error_feedback,
                    force_rewrite=force_rewrite,
                    truncated_runaway=is_runaway,
                    reasoning_override=escalated_reasoning,
                    static_validator=lambda c: validate_html_anim_code(inject_d2l_stage_runtime(c, style_guide)),
                )
            except (asyncio.CancelledError, FatalLLMAuthError):
                raise
            except Exception as exc:
                llm_error_count += 1
                last_failure_was_llm = True
                last_error = f"视觉大模型生成 HTML 动效异常（{type(exc).__name__}）：{exc}"
                _say(f"⚠ [D1] {asset.asset_id} (html_anim) 第 {attempt + 1} 次 LLM 失败：{str(exc)[:100]}")
                if llm_error_count >= 2:
                    break
                continue
            llm_error_count = 0
            last_failure_was_llm = False
            prev_error_sig = cur_err_sig
            prev_code = raw_html_code
            html_code = inject_d2l_stage_runtime(raw_html_code, style_guide)
            static_errs = validate_html_anim_code(html_code) + validate_animation_timing_sync(
                html_code, lang="html", duration_s=dur_s, timing_cues=timing_cues
            )
            if static_errs:
                code_error_feedback = "静态 HTML 动效与节拍校验未通过：\n- " + "\n- ".join(static_errs)
                last_error = code_error_feedback
                _say(f"⚠ [D1] {asset.asset_id} (html_anim) 第 {attempt + 1} 次静态校验未通过：{static_errs[0][:120]}")
                continue

            html_file.write_text(html_code, encoding="utf-8")
            _say(f"[D1] {asset.asset_id} (html_anim): 代码就绪，正在 Chrome 渲染 {dur_s:.1f}s 帧序列...")
            try:
                frames_dir, frame_pattern = await media.render_html_frames(
                    lesson_id=lesson_id,
                    asset_id=asset.asset_id,
                    html_code=html_code,
                    duration_ms=render_ms,
                    fps=fps,
                    width=asset.width,
                    height=asset.height,
                    project_assets_dir=project_assets_dir,
                )
                if enable_vision_qa and attempt < max_repair_rounds:
                    probe_imgs = _pick_html_probe_frames(frames_dir)
                    v_ok, v_fb = await _audit_asset_visuals(asset, scene, probe_imgs, llm)
                    if not v_ok:
                        code_error_feedback = f"多模态视觉质检发现排版/画面缺陷（必须针对性修复）：\n{v_fb}"
                        last_error = code_error_feedback
                        _say(f"⚠ [D1] {asset.asset_id} (html_anim) 第 {attempt + 1} 次视觉质检需修复：{v_fb[:120]}")
                        continue
                _clear_svg_fallback_meta(project_assets_dir, asset.asset_id)
                _write_asset_spec_hash(project_assets_dir, asset.asset_id, asset_spec_hash)
                return ProducedAsset(
                    asset_id=asset.asset_id,
                    scene_ids=asset.scene_ids,
                    asset_type="html_anim",
                    source_code_path=str(html_file),
                    rendered_path=str(frames_dir),
                    staged_timeline_source_type="frames",
                    staged_timeline_rel_path=frame_pattern,
                    width=asset.width,
                    height=asset.height,
                    duration_ms=render_ms,
                    render_status="SUCCESS",
                    repair_attempts=attempt,
                )
            except MediaEnvironmentError:
                raise
            except Exception as exc:
                code_error_feedback = f"视觉渲染引擎 (Playwright/HTML 逐帧) 渲染失败：{exc}"
                last_error = code_error_feedback
                _say(f"⚠ [D1] {asset.asset_id} (html_anim) 第 {attempt + 1} 次渲染/质检失败，自动修复：{str(exc)[:140]}")

        if not last_failure_was_llm:
            fb_res = await _try_static_svg_fallback("html_anim", last_error or code_error_feedback)
            if fb_res is not None:
                return fb_res
            tpl_res = await _try_deterministic_template_fallback("html_anim", last_error or code_error_feedback)
            if tpl_res is not None:
                return tpl_res

        return ProducedAsset(
            asset_id=asset.asset_id,
            scene_ids=asset.scene_ids,
            asset_type="html_anim",
            source_code_path=str(html_file) if html_file.exists() else "",
            width=asset.width,
            height=asset.height,
            duration_ms=render_ms,
            render_status="FAILED",
            repair_attempts=max_repair_rounds,
            error_message=last_error or code_error_feedback,
        )

    # -------------------------------------------------------------------------
    # Branch C: Native Remotion Interactive Motion -> runner.mjs (DOM Audit + MP4)
    # -------------------------------------------------------------------------
    if asset.asset_type == "remotion_motion":
        tsx_file = project_assets_dir / f"{asset.asset_id}.tsx"
        mp4_file = project_assets_dir / f"{asset.asset_id}.mp4"
        duration_seconds = max(2.0, min(60.0, round((asset.duration_ms + 100) / 1000.0, 2)))
        duration_frames = max(2, round(duration_seconds * fps))

        if (
            not force
            and spec_cache_fresh
            and tsx_file.exists()
            and mp4_file.exists()
            and mp4_file.stat().st_size > 0
            and not validate_remotion_tsx_code(tsx_file.read_text(encoding="utf-8"))
        ):
            return ProducedAsset(
                asset_id=asset.asset_id,
                scene_ids=asset.scene_ids,
                asset_type="remotion_motion",
                source_code_path=str(tsx_file),
                rendered_path=str(mp4_file),
                staged_timeline_source_type="video",
                staged_timeline_rel_path=f"assets/{asset.asset_id}.mp4",
                width=asset.width,
                height=asset.height,
                duration_ms=round(duration_seconds * 1000),
                render_status="SUCCESS",
            )
        if not force and spec_cache_fresh and allow_svg_fallback:
            cached_fb = _load_cached_svg_fallback(asset, project_assets_dir)
            if cached_fb is not None:
                return cached_fb

        code_error_feedback = ""
        prev_code = ""
        prev_error_sig = ""
        last_error = ""
        llm_error_count = 0
        last_failure_was_llm = False
        for attempt in range(max_repair_rounds + 1):
            cur_err_sig = _error_signature(code_error_feedback)
            is_runaway = _is_truncated_or_runaway_code(prev_code, code_error_feedback, "tsx")
            force_rewrite = bool(attempt >= 2 and prev_error_sig and cur_err_sig and cur_err_sig == prev_error_sig)
            escalated_reasoning = _escalation(attempt, 2)
            base_prompt = (
                f"{shared_prefix}\n\n"
                f"当前待制作 Remotion scene.tsx 规格（总时长 {duration_seconds:.2f}s = {duration_frames} 帧，{asset.width}x{asset.height}@{fps}fps）：\n"
                f"{asset_compact}\n\n"
                f"{speech_block}"
            )

            mode_note = ""
            if escalated_reasoning:
                mode_note = f"，开启思考模式 {escalated_reasoning}（模型不变）"
            if is_runaway:
                mode_note += "，丢弃截断残码重写"
            elif force_rewrite:
                mode_note += "，同错切换重构布局"
            elif enable_patch_repair and code_error_feedback and prev_code.strip():
                mode_note += "，最小补丁修复"
            _say(f"[D1] {asset.asset_id} (remotion): 调用视觉大模型生成 TSX 代码中（第 {attempt + 1} 次{mode_note}）...")
            try:
                tsx_code, _ = await _author_code(
                    REMOTION_TSX_CODER_SYSTEM,
                    base_prompt,
                    "tsx",
                    "tsx",
                    prev_code=prev_code,
                    error_feedback=code_error_feedback,
                    force_rewrite=force_rewrite,
                    truncated_runaway=is_runaway,
                    reasoning_override=escalated_reasoning,
                    static_validator=validate_remotion_tsx_code,
                )
            except (asyncio.CancelledError, FatalLLMAuthError):
                raise
            except Exception as exc:
                llm_error_count += 1
                last_failure_was_llm = True
                last_error = f"视觉大模型生成 Remotion TSX 异常（{type(exc).__name__}）：{exc}"
                _say(f"⚠ [D1] {asset.asset_id} (remotion) 第 {attempt + 1} 次 LLM 失败：{str(exc)[:100]}")
                if llm_error_count >= 2:
                    break
                continue
            llm_error_count = 0
            last_failure_was_llm = False
            prev_error_sig = cur_err_sig
            prev_code = tsx_code
            static_errs = validate_remotion_tsx_code(tsx_code) + validate_animation_timing_sync(
                tsx_code, lang="tsx", duration_s=float(duration_seconds), timing_cues=timing_cues
            )
            if static_errs:
                code_error_feedback = "静态 Remotion TSX 与节拍校验未通过：\n- " + "\n- ".join(static_errs)
                last_error = code_error_feedback
                _say(f"⚠ [D1] {asset.asset_id} (remotion) 第 {attempt + 1} 次静态校验未通过：{static_errs[0][:120]}")
                continue

            tsx_file.write_text(tsx_code, encoding="utf-8")
            _say(f"[D1] {asset.asset_id} (remotion): TSX 就绪，正在 Remotion DOM 预检与渲染 {duration_seconds:.1f}s 视频...")
            try:
                vqa_probe_dir = (project_assets_dir / f"{asset.asset_id}_vqa") if enable_vision_qa else None
                render_kwargs: dict[str, Any] = {
                    "lesson_id": lesson_id,
                    "scene_id": asset.asset_id,
                    "tsx_code": tsx_code,
                    "duration_seconds": duration_seconds,
                    "prompt": f"{asset.title} - {asset.description[:120]}",
                    "style": asset.remotion_style,
                    "width": asset.width,
                    "height": asset.height,
                    "fps": fps,
                    "project_assets_dir": project_assets_dir,
                }
                if vqa_probe_dir is not None:
                    try:
                        _rm_params = inspect.signature(media.render_remotion_motion).parameters
                        if "probe_dir" in _rm_params or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in _rm_params.values()
                        ):
                            render_kwargs["probe_dir"] = vqa_probe_dir
                    except (TypeError, ValueError):
                        pass
                archived_mp4, video_rel, actual_dur_ms = await media.render_remotion_motion(**render_kwargs)
                if enable_vision_qa and attempt < max_repair_rounds:
                    pre_probes = (
                        sorted(vqa_probe_dir.glob("probe_*.png"))
                        if (vqa_probe_dir is not None and vqa_probe_dir.is_dir())
                        else []
                    )
                    probe_imgs = pre_probes or await asyncio.to_thread(
                        _extract_mp4_probe_frames,
                        archived_mp4,
                        project_assets_dir / f"{asset.asset_id}_vqa",
                        actual_dur_ms,
                    )
                    v_ok, v_fb = await _audit_asset_visuals(asset, scene, probe_imgs, llm)
                    if not v_ok:
                        code_error_feedback = f"多模态视觉质检发现排版/画面缺陷（必须针对性修复）：\n{v_fb}"
                        last_error = code_error_feedback
                        _say(f"⚠ [D1] {asset.asset_id} (remotion) 第 {attempt + 1} 次视觉质检需修复：{v_fb[:120]}")
                        continue
                _clear_svg_fallback_meta(project_assets_dir, asset.asset_id)
                _write_asset_spec_hash(project_assets_dir, asset.asset_id, asset_spec_hash)
                return ProducedAsset(
                    asset_id=asset.asset_id,
                    scene_ids=asset.scene_ids,
                    asset_type="remotion_motion",
                    source_code_path=str(tsx_file),
                    rendered_path=str(archived_mp4),
                    staged_timeline_source_type="video",
                    staged_timeline_rel_path=video_rel,
                    width=asset.width,
                    height=asset.height,
                    duration_ms=actual_dur_ms,
                    render_status="SUCCESS",
                    repair_attempts=attempt,
                )
            except MediaEnvironmentError as env_exc:
                _say(f"⛔ [D1] {asset.asset_id} (remotion) 检测到运行环境异常，立即早停：{str(env_exc)[:160]}")
                raise
            except Exception as exc:
                if is_remotion_environment_error(exc):
                    _say(
                        f"⛔ [D1] {asset.asset_id} (remotion) 检测到运行环境依赖缺失/异常，"
                        f"已停止无效自动修复：{str(exc)[:160]}"
                    )
                    raise MediaEnvironmentError(
                        f"Remotion 动效引擎运行环境异常（已早停，不再消耗视觉模型 Token 修复）：{exc}",
                        missing_components=["remotion"],
                        stage="stage4",
                    ) from exc
                code_error_feedback = f"Remotion 动效引擎渲染或质检失败：{exc}"
                last_error = code_error_feedback
                _say(f"⚠ [D1] {asset.asset_id} (remotion) 第 {attempt + 1} 次渲染/质检失败，自动修复：{str(exc)[:140]}")

        if not last_failure_was_llm:
            fb_res = await _try_static_svg_fallback("remotion_motion", last_error or code_error_feedback)
            if fb_res is not None:
                return fb_res
            tpl_res = await _try_deterministic_template_fallback("remotion_motion", last_error or code_error_feedback)
            if tpl_res is not None:
                return tpl_res

        return ProducedAsset(
            asset_id=asset.asset_id,
            scene_ids=asset.scene_ids,
            asset_type="remotion_motion",
            source_code_path=str(tsx_file) if tsx_file.exists() else "",
            width=asset.width,
            height=asset.height,
            duration_ms=round(duration_seconds * 1000),
            render_status="FAILED",
            repair_attempts=max_repair_rounds,
            error_message=last_error or code_error_feedback,
        )

    raise ValueError(f"Unsupported asset_type: {asset.asset_type}")


async def run_stage4_production(
    project_dir: Path,
    lesson_id: str,
    config: AppConfig,
    llm: LLMGatewayProtocol,
    media: MediaServiceGateway,
    force: bool = False,
    on_progress: Callable[[str, int | None], None] | None = None,
) -> ProductionManifest:
    def _emit(msg: str, pct: int | None = None) -> None:
        if on_progress:
            try:
                on_progress(msg, pct)
            except Exception:
                pass

    lesson_dir = project_dir / "lessons" / lesson_id
    s2_dir = lesson_dir / "stage2_script"
    s3_dir = lesson_dir / "stage3_audio_storyboard"
    s4_dir = lesson_dir / "stage4_production"
    assets_dir = s4_dir / "assets"
    delivery_dir = s4_dir / "delivery"
    delivery_dir.mkdir(parents=True, exist_ok=True)

    spec = LessonSpec.model_validate_json((s2_dir / "lesson_spec.json").read_text(encoding="utf-8"))
    script = LessonScript.model_validate_json((s2_dir / "script_final.json").read_text(encoding="utf-8"))
    rel_kp = RelatedKnowledgePack.model_validate_json((s2_dir / "related_knowledge.json").read_text(encoding="utf-8"))
    audio_manifest = AudioManifest.model_validate_json((s3_dir / "audio_manifest.json").read_text(encoding="utf-8"))
    storyboard = Storyboard.model_validate_json((s3_dir / "storyboard.json").read_text(encoding="utf-8"))
    asset_manifest = AssetManifest.model_validate_json((s3_dir / "asset_manifest.json").read_text(encoding="utf-8"))

    alignments: dict[str, ParagraphAlignment] = {}
    for p in script.paragraphs:
        ap = s3_dir / "alignment" / f"{p.paragraph_id}_alignment.json"
        if ap.exists():
            alignments[p.paragraph_id] = ParagraphAlignment.model_validate_json(ap.read_text(encoding="utf-8"))

    l_status = LessonStatus.load_or_create(project_dir.name, lesson_id, lesson_dir)
    style_path = get_repo_root() / "configs" / "course_style_guide.json"
    style_guide = json.loads(style_path.read_text(encoding="utf-8")) if style_path.exists() else {}
    kp_lookup = {kp.knowledge_id: kp.model_dump() for kp in rel_kp.target_knowledge}

    # -------------------------------------------------------------------------
    # D1: Per-Asset Isolated Generation & Rendering (visual_render / motion_render)
    # -------------------------------------------------------------------------
    prod_assets_path = s4_dir / "production_assets.json"
    d1_inputs = [s3_dir / "asset_manifest.json", style_path]
    d1_hash = compute_inputs_hash(d1_inputs)
    prev_d1_step = l_status.steps.get("D1_render_assets")
    prev_d1_hash = prev_d1_step.input_hash if prev_d1_step is not None else ""
    style_hash_file = s4_dir / ".style_hash"
    cur_style_sha = sha256_file(style_path) if style_path.exists() else ""
    prev_style_sha = style_hash_file.read_text(encoding="utf-8").strip() if style_hash_file.exists() else ""
    theme_changed = bool(cur_style_sha and prev_style_sha and cur_style_sha != prev_style_sha)
    if theme_changed and not force:
        _emit("[D1] 检测到全局白板视觉主题已变更，自动刷新全部镜头资产缓存以应用新配色...", 6)
        if assets_dir.exists():
            shutil.rmtree(assets_dir, ignore_errors=True)
        assets_dir.mkdir(parents=True, exist_ok=True)
        style_hash_file.parent.mkdir(parents=True, exist_ok=True)
        style_hash_file.write_text(cur_style_sha, encoding="utf-8")
    elif cur_style_sha and not style_hash_file.exists():
        style_hash_file.parent.mkdir(parents=True, exist_ok=True)
        style_hash_file.write_text(cur_style_sha, encoding="utf-8")
    eff_asset_force = force

    # Backfill `.fallback.json` sidecars from an existing `production_assets.json` of the same D1 input hash so
    # incremental MP4 recomposes (`force=False`) on older lessons never re-run fallback scenes through the LLM.
    if not eff_asset_force and prev_d1_hash == d1_hash and prod_assets_path.exists():
        try:
            prev_manifest = ProductionAssetsManifest.model_validate_json(prod_assets_path.read_text(encoding="utf-8"))
            spec_by_id = {a.asset_id: a for a in asset_manifest.assets}
            for pa in prev_manifest.assets:
                sp = spec_by_id.get(pa.asset_id)
                if (
                    sp is not None
                    and pa.render_status == "SUCCESS"
                    and pa.asset_type == "svg"
                    and sp.asset_type != "svg"
                    and (
                        pa.error_message.startswith("fallback_from_")
                        or pa.error_message.startswith("fallback_template_from_")
                    )
                    and not _fallback_meta_path(assets_dir, pa.asset_id).exists()
                ):
                    _write_svg_fallback_meta(
                        assets_dir, pa.asset_id, sp.asset_type, pa.repair_attempts, pa.error_message
                    )
        except Exception:
            pass

    scene_by_id = {sc.scene_id: sc for sc in storyboard.scenes}
    scene_idx_by_id = {sc.scene_id: idx for idx, sc in enumerate(storyboard.scenes)}
    total_scene_count = len(storyboard.scenes)
    trailing_summary_start = total_scene_count
    for idx in range(total_scene_count - 1, -1, -1):
        if storyboard.scenes[idx].visual_type == "summary_card":
            trailing_summary_start = idx
        else:
            break
    use_tpl = bool(config.pipeline.enable_deterministic_card_templates)
    needs_remotion = any(
        a.asset_type == "remotion_motion"
        and not (
            use_tpl
            and is_deterministic_card_eligible(
                a,
                scene_index=(scene_idx_by_id.get(a.scene_ids[0]) if a.scene_ids else None),
                total_scenes=total_scene_count,
                trailing_summary_start=trailing_summary_start,
            )
        )
        and (eff_asset_force or not _is_asset_cached_on_disk(a, assets_dir, config.video.fps))
        for a in asset_manifest.assets
    )

    preflight_s4 = getattr(media, "ensure_stage4_environment", None)
    if preflight_s4 is not None:
        check_desc = "FFmpeg / 浏览器 / 开源字体 / Remotion" if needs_remotion else "FFmpeg / 浏览器 / 开源字体"
        _emit(f"[体检] 正在校验 Stage 4 本地渲染与合片环境（{check_desc}）...", 4)
        try:
            await preflight_s4(
                require_remotion=needs_remotion,
                require_browser=True,
                require_compose=True,
            )
        except MediaEnvironmentError as env_exc:
            _emit(f"⛔ {env_exc}", 4)
            raise
        _emit(f"[体检] Stage 4 运行环境就绪（{check_desc}）", 5)

    d1_rec = mark_step_running(l_status.steps, "D1_render_assets", d1_inputs, d1_hash)
    l_status.current_stage = "stage4_assets"
    l_status.save(lesson_dir)

    sem = asyncio.Semaphore(max(1, config.pipeline.asset_concurrency))
    llm_conc = max(1, min(config.pipeline.asset_concurrency, config.pipeline.stage4_llm_concurrency))
    llm_sem = asyncio.Semaphore(llm_conc)
    total_assets = max(1, len(asset_manifest.assets))
    done_assets = 0
    _emit(
        f"[D1] 开始并发渲染 {len(asset_manifest.assets)} 项视觉资产（总并发 {max(1, config.pipeline.asset_concurrency)}，LLM 并发上限 {llm_conc}）...",
        8,
    )

    with audit_context(
        project_dir=project_dir,
        stage="stage4",
        step_id="D1_render_assets",
        lesson_id=lesson_id,
    ) as d1_audit:
        lesson_visual_prefix = _build_lesson_visual_prefix(style_guide, kp_lookup)
        use_warmup = bool(config.pipeline.stage4_cache_warmup)

        # Group uncached LLM-authored assets by asset_type so each type warms the provider's KV prefix cache
        # with 1st real LLM call before fanning out parallel workers (even on partial lesson resumes).
        warmup_events: dict[str, asyncio.Event] = {}
        warmup_leader_ids: set[str] = set()
        if use_warmup:
            by_type: dict[str, list[AssetSpec]] = {}
            for a in asset_manifest.assets:
                s_idx = scene_idx_by_id.get(a.scene_ids[0]) if a.scene_ids else None
                if use_tpl and is_deterministic_card_eligible(
                    a,
                    scene_index=s_idx,
                    total_scenes=total_scene_count,
                    trailing_summary_start=trailing_summary_start,
                ):
                    continue
                if not eff_asset_force and _is_asset_cached_on_disk(a, assets_dir, config.video.fps):
                    continue
                by_type.setdefault(a.asset_type, []).append(a)
            for atype, items in by_type.items():
                if len(items) >= 2:
                    warmup_events[atype] = asyncio.Event()
                    warmup_leader_ids.add(items[0].asset_id)

        async def _bounded_produce(a: AssetSpec) -> ProducedAsset:
            nonlocal done_assets
            sc = scene_by_id.get(a.scene_ids[0]) if a.scene_ids else None
            s_idx = scene_idx_by_id.get(a.scene_ids[0]) if a.scene_ids else None
            cues = _format_scene_timing_cues(sc, audio_manifest, alignments)
            is_tpl_asset = use_tpl and is_deterministic_card_eligible(
                a,
                scene_index=s_idx,
                total_scenes=total_scene_count,
                trailing_summary_start=trailing_summary_start,
            )
            evt = None if is_tpl_asset else warmup_events.get(a.asset_type)
            is_leader = a.asset_id in warmup_leader_ids

            if evt is not None and not is_leader:
                await evt.wait()

            try:
                async with sem:
                    with audit_context(asset_id=a.asset_id):
                        _emit(f"[D1] 正在生成并渲染 {a.asset_id} ({a.asset_type}) · {a.title[:28]}...")
                        res = await _produce_single_asset(
                            lesson_id=lesson_id,
                            asset=a,
                            scene=sc,
                            timing_cues=cues,
                            kp_lookup=kp_lookup,
                            style_guide=style_guide,
                            project_assets_dir=assets_dir,
                            max_repair_rounds=config.pipeline.max_stage4_asset_repair_rounds,
                            fps=config.video.fps,
                            llm=llm,
                            media=media,
                            force=eff_asset_force,
                            enable_vision_qa=config.pipeline.enable_vision_qa,
                            llm_sem=llm_sem,
                            on_status=lambda m: _emit(m),
                            lesson_visual_prefix=lesson_visual_prefix,
                            enable_deterministic_card_templates=use_tpl,
                            on_first_llm_done=(evt.set if (evt is not None and is_leader) else None),
                            enable_patch_repair=bool(config.pipeline.stage4_patch_repair),
                            repair_reasoning_effort=config.pipeline.stage4_repair_reasoning_effort,
                            svg_fallback_rounds=config.pipeline.stage4_svg_fallback_rounds,
                            scene_index=s_idx,
                            total_scenes=total_scene_count,
                            trailing_summary_start=trailing_summary_start,
                            skip_env_preflight=True,
                        )
                        done_assets += 1
                        pct = 10 + int((done_assets / total_assets) * 66)
                        _emit(
                            f"[D1] ({done_assets}/{total_assets}) {a.asset_id} ({a.asset_type}) -> {res.render_status}",
                            pct,
                        )
                        return res
            finally:
                if evt is not None and is_leader and not evt.is_set():
                    evt.set()

        tasks = [asyncio.create_task(_bounded_produce(a)) for a in asset_manifest.assets]
        try:
            produced_list: list[ProducedAsset] = list(await asyncio.gather(*tasks))
        except BaseException as exc:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if isinstance(exc, (MediaEnvironmentError, FatalLLMAuthError)):
                mark_step_finished(d1_rec, TaskStatus.FAILED, error_message=str(exc))
                l_status.save(lesson_dir)
            raise
        d1_fp = d1_audit.to_fingerprint(note=f"assets={len(produced_list)} | llm_concurrency={llm_conc}")
        if not d1_fp.engines:
            d1_fp = local_engine_fingerprint("local:playwright+remotion", note=f"assets={len(produced_list)} (cached)")

    prod_manifest = ProductionAssetsManifest(lesson_id=lesson_id, assets=produced_list)
    prod_assets_path.write_text(prod_manifest.model_dump_json(indent=2), encoding="utf-8")

    failed_assets = [a for a in produced_list if a.render_status != "SUCCESS"]
    if failed_assets:
        errs = [f"{a.asset_id}: {a.error_message}" for a in failed_assets]
        mark_step_finished(d1_rec, TaskStatus.FAILED, [prod_assets_path], error_message="; ".join(errs), fingerprint=d1_fp)
        l_status.save(lesson_dir)
        raise GateError("D1_render_assets", errs)

    if cur_style_sha:
        style_hash_file.write_text(cur_style_sha, encoding="utf-8")

    mark_step_finished(d1_rec, TaskStatus.SUCCESS, [prod_assets_path], fingerprint=d1_fp)
    l_status.save(lesson_dir)

    # -------------------------------------------------------------------------
    # D2 + D3: Re-bind Timeline with exact staged asset paths -> video_production Compose -> media_qa QA
    # -------------------------------------------------------------------------
    d2_inputs = [prod_assets_path, s3_dir / "storyboard.json", s3_dir / "audio_manifest.json", style_path]
    d2_hash = compute_inputs_hash(
        d2_inputs,
        {
            "profile": config.video.profile,
            "sub_mode": config.video.subtitle_mode,
            "max_sub_chars": config.video.max_subtitle_chars_per_line,
        },
    )
    d2_rec = mark_step_running(l_status.steps, "D2_compose_and_qa", d2_inputs, d2_hash)
    l_status.current_stage = "stage4_compose"
    l_status.save(lesson_dir)

    prod_by_id = {a.asset_id: a for a in produced_list}
    narration_by_pid = {p.paragraph_id: p.narration for p in script.paragraphs}
    timeline, _, srt_text, tl_val = compile_timeline_and_srt(
        storyboard=storyboard,
        audio_manifest=audio_manifest,
        alignments=alignments,
        narration_by_pid=narration_by_pid,
        produced_assets=prod_by_id,
        profile=config.video.profile,
        subtitle_mode=config.video.subtitle_mode,
        max_subtitle_chars=config.video.max_subtitle_chars_per_line,
    )
    if not tl_val.is_valid:
        mark_step_finished(d2_rec, TaskStatus.FAILED, error_message="; ".join(tl_val.errors))
        l_status.save(lesson_dir)
        raise GateError("D2_final_timeline_gate", tl_val.errors)

    (delivery_dir / "timeline.json").write_text(timeline.model_dump_json(indent=2), encoding="utf-8")

    # Compose MP4 directly via local FFmpeg
    _emit("[D2] 全部镜头资产渲染完毕，正在调用本地 FFmpeg 合成 1080p MP4 与开源字体字幕...", 80)
    delivered_mp4, _ = await media.compose_video(
        lesson_id=lesson_id,
        timeline=timeline,
        srt_text=srt_text,
        delivery_dir=delivery_dir,
    )

    # Validate & extract keyframes via local media_qa engine
    _emit("[D3] MP4 合成完成，正在执行音画同步质检与关键帧抽帧...", 92)
    qa_report, frames_manifest = await media.validate_and_extract_frames(
        lesson_id=lesson_id,
        timeline=timeline,
        expected_width=config.video.width,
        expected_height=config.video.height,
        expected_fps=config.video.fps,
        expected_codec=config.video.codec,
        delivery_dir=delivery_dir,
    )

    if qa_report.overall_status == "FAIL":
        msg = f"本地成片质检引擎 (media_qa) 判定 FAIL：{qa_report.anomalies}"
        mark_step_finished(d2_rec, TaskStatus.FAILED, [delivered_mp4], error_message=msg)
        l_status.save(lesson_dir)
        raise GateError("D3_media_qa_fail", [msg])

    # Optional Multimodal Vision QA on extracted frames
    vision_warnings: list[str] = []
    with audit_context(
        project_dir=project_dir,
        stage="stage4",
        step_id="D2_compose_and_qa",
        lesson_id=lesson_id,
    ) as d2_audit:
        if config.pipeline.enable_vision_qa and frames_manifest.frames:
            img_paths = [Path(f.frame_path) for f in frames_manifest.frames if f.frame_path and Path(f.frame_path).exists()]
            if img_paths:
                try:
                    v_audit = await llm.complete_vision_structured(
                        role="visual_qa",
                        system_prompt=VISION_QA_SYSTEM,
                        user_prompt=f"请审查课程 {lesson_id} 的抽帧截图与分镜描述：\n{storyboard.to_markdown()[:4000]}",
                        image_paths=img_paths[:8],
                        response_model=AuditReport,
                    )
                    (delivery_dir / "vision_audit_report.json").write_text(v_audit.model_dump_json(indent=2), encoding="utf-8")
                    if not v_audit.is_passed:
                        vision_warnings = [f"{i.issue_id}: {i.description}" for i in v_audit.blocking_issues]
                except NotImplementedError:
                    pass
                except VisionUnsupportedError as v_exc:
                    vision_warnings.append(f"Vision QA 已自动回退跳过：{str(v_exc)[:180]}")
                except Exception as v_exc:
                    vision_warnings.append(f"Vision QA 调用异常已回退跳过（不影响成片交付）：{str(v_exc)[:180]}")
        d2_fp = d2_audit.to_fingerprint(note=f"profile={config.video.profile} | qa={qa_report.overall_status}")
        if "local:ffmpeg+ffprobe" not in d2_fp.engines:
            d2_fp.engines.insert(0, "local:ffmpeg+ffprobe")

    fallback_warnings: list[str] = []
    for a in produced_list:
        if a.error_message.startswith("fallback_template_from_"):
            fallback_warnings.append(
                f"{a.asset_id}: 已启用零 Token 确定性白板模板终极保底出片，可随时在工坊单镜重绘升级（{a.error_message}）"
            )
        elif a.error_message.startswith("fallback_from_"):
            fallback_warnings.append(
                f"{a.asset_id}: 已自动降级为静态白板 SVG 保底出片（{a.error_message}）"
            )
    all_warnings = list(qa_report.warning_assessment) + vision_warnings + fallback_warnings
    final_manifest = ProductionManifest(
        project_id=project_dir.name,
        lesson_id=lesson_id,
        lesson_title=spec.lesson_title,
        storyboard_mode=storyboard.mode,
        video_path=str(delivered_mp4),
        srt_path=str(delivery_dir / "lesson.srt"),
        video_sha256=sha256_file(delivered_mp4),
        total_duration_ms=tl_val.effective_video_duration_ms,
        scene_count=len(timeline.scenes),
        asset_count=len(produced_list),
        qa_status=qa_report.overall_status,
        unresolved_warnings=all_warnings,
    )
    manifest_out = delivery_dir / "production_manifest.json"
    manifest_out.write_text(final_manifest.model_dump_json(indent=2), encoding="utf-8")

    report_md = "\n".join(
        [
            f"# {lesson_id}：{spec.lesson_title} 成片交付报告",
            "",
            f"- **成片路径**：`{delivered_mp4}`",
            f"- **字幕路径**：`{delivery_dir / 'lesson.srt'}`",
            f"- **分镜模式**：`{storyboard.mode}`",
            f"- **总时长**：{final_manifest.total_duration_ms / 1000:.2f}s（共 {final_manifest.scene_count} 个镜头，{final_manifest.asset_count} 个视觉资产）",
            f"- **成片质检结论 (media_qa)**：`{qa_report.overall_status}`",
            f"- **文件 SHA256**：`{final_manifest.video_sha256}`",
            "",
            "## 质检告警说明",
            *(f"- {w}" for w in (all_warnings or ["无异常告警"])),
            "",
        ]
    )
    report_out = delivery_dir / "production_report.md"
    report_out.write_text(report_md, encoding="utf-8")

    mark_step_finished(
        d2_rec,
        TaskStatus.SUCCESS,
        [delivered_mp4, delivery_dir / "lesson.srt", manifest_out, report_out],
        fingerprint=d2_fp,
    )
    l_status.current_stage = "delivered"
    l_status.unresolved_issues = []
    l_status.save(lesson_dir)
    write_lesson_usage_report(project_dir, lesson_id)
    write_project_usage_summary(project_dir)
    return final_manifest
