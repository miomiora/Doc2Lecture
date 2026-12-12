"""Single-process local Web UI & API server (`d2l ui`).

Serves the warm-whiteboard SPA frontend, local open-source fonts, media streams,
and full Stage 1~4 review / manual-edit / full-auto & semi-auto step-gate APIs.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from doc2lecture.compilers.pdf_parser import (
    SUPPORTED_SOURCE_EXTS,
    parse_source_documents,
    slice_pdf_book,
)
from doc2lecture.compilers.timeline_compiler import compile_timeline_and_srt
from doc2lecture.config import (
    AUXILIARY_LLM_ROLES,
    ASRProvider,
    AppConfig,
    LLMConfig,
    LLMPreset,
    ReasoningEffort,
    TTSProvider,
    config_write_lock,
    get_repo_root,
    load_app_config,
    load_llm_presets_store,
    make_live_llm_config_loader,
    mask_secret,
    new_llm_preset_id,
    notify_config_changed,
    resolve_active_llm_preset_id,
    save_llm_presets_store,
    upsert_dotenv_file,
)
from doc2lecture.engine.batch_queue import (
    BatchQueueState,
    check_min_disk_space_gb,
    is_cuda_oom_or_gpu_fatal_error,
    try_release_gpu_memory,
)
from doc2lecture.engine.exporter import export_project_production
from doc2lecture.engine.gates import (
    GateError,
    compute_and_validate_curriculum,
    validate_html_anim_code,
    validate_lesson_script,
    validate_remotion_tsx_code,
    validate_storyboard_and_assets,
    validate_svg_code,
)
from doc2lecture.engine.observability import (
    audit_context,
    build_stage1_usage_report,
    configure_runtime_logging,
    get_logs_dir,
    read_recent_incidents,
    record_incident,
    summarize_project_audit,
    tail_file_lines,
    write_lesson_usage_report,
    write_project_usage_summary,
)
from doc2lecture.engine.state import (
    LessonStatus,
    ProjectStatus,
    StepRecord,
    TaskStatus,
    compute_inputs_hash,
    local_now_iso,
)
from doc2lecture.gateways.llm_client import (
    FatalLLMAuthError,
    OpenAICompatClient,
    QuotaWaitExhaustedError,
)
from doc2lecture.gateways.media_gateway import LocalMediaRuntime, MediaEnvironmentError
from doc2lecture.prompts import (
    CURRICULUM_AUDITOR_SYSTEM,
    CURRICULUM_SURGICAL_REVISER_SYSTEM,
    SCRIPT_REVISER_SYSTEM,
)
from doc2lecture.schemas.common import AuditIssue, AuditReport, AuditVerdict
from doc2lecture.schemas.stage1 import (
    CurriculumChapter,
    CurriculumPlan,
    KnowledgeDependencyGraph,
    KnowledgeMaster,
    LessonPlanItem,
)
from doc2lecture.schemas.stage2 import LessonScript, LessonSpec, RelatedKnowledgePack
from doc2lecture.schemas.stage3 import (
    AssetManifest,
    AudioManifest,
    ParagraphAlignment,
    Storyboard,
)
from doc2lecture.stages.stage1_curriculum import (
    _backfill_plan_source_mapping,
    append_project_sources,
    render_curriculum_outline_md,
    run_stage1_curriculum,
    run_stage1_curriculum_audit,
)
from doc2lecture.stages.stage2_script import normalize_lesson_script, run_stage2_script
from doc2lecture.stages.stage3_audio_storyboard import run_stage3_audio_and_storyboard
from doc2lecture.stages.stage4_production import (
    _format_scene_timing_cues,
    _produce_single_asset,
    run_stage4_production,
)
from doc2lecture.server.jobs import JobManager, JobRecord
from media_common.env import find_fonts_dir, safe_resolve_under

_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,63}$")
_STATIC_DIR = Path(__file__).resolve().parent / "static"

THEME_PRESETS: dict[str, dict[str, Any]] = {
    "STYLE-LECTURE-LIGHT-01": {
        "style_id": "STYLE-LECTURE-LIGHT-01",
        "style_name": "护眼暖白纸质白板教学风格",
        "palette": {
            "background_primary": "#FAF8F5",
            "background_card": "#FFFFFF",
            "background_subtle": "#F1F5F9",
            "background_highlight": "#EFF6FF",
            "border_subtle": "#E2E8F0",
            "border_strong": "#CBD5E1",
            "accent_primary": "#2563EB",
            "accent_secondary": "#4F46E5",
            "accent_success": "#059669",
            "accent_warning": "#D97706",
            "accent_danger": "#DC2626",
            "text_primary": "#1E293B",
            "text_secondary": "#475569",
            "text_muted": "#64748B",
        },
    },
    "STYLE-LECTURE-COOL-01": {
        "style_id": "STYLE-LECTURE-COOL-01",
        "style_name": "清爽冷白板教学风格",
        "palette": {
            "background_primary": "#F8FAFC",
            "background_card": "#FFFFFF",
            "background_subtle": "#F1F5F9",
            "background_highlight": "#E0F2FE",
            "border_subtle": "#E2E8F0",
            "border_strong": "#CBD5E1",
            "accent_primary": "#0284C7",
            "accent_secondary": "#4F46E5",
            "accent_success": "#059669",
            "accent_warning": "#D97706",
            "accent_danger": "#DC2626",
            "text_primary": "#0F172A",
            "text_secondary": "#475569",
            "text_muted": "#64748B",
        },
    },
    "STYLE-LECTURE-SAGE-01": {
        "style_id": "STYLE-LECTURE-SAGE-01",
        "style_name": "柔和豆沙绿护眼教学风格",
        "palette": {
            "background_primary": "#F4F7F4",
            "background_card": "#FFFFFF",
            "background_subtle": "#EAF0EA",
            "background_highlight": "#ECFDF5",
            "border_subtle": "#D1E2D3",
            "border_strong": "#B7D0BA",
            "accent_primary": "#059669",
            "accent_secondary": "#2563EB",
            "accent_success": "#047857",
            "accent_warning": "#D97706",
            "accent_danger": "#DC2626",
            "text_primary": "#1E293B",
            "text_secondary": "#475569",
            "text_muted": "#64748B",
        },
    },
}


def _read_json_if_exists(path: Path) -> Any:
    if path.exists() and path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


_STAGE1_A2_FRAC_RE = re.compile(r"\((\d+)/(\d+)\)")
_STAGE1_A3_BATCH_RE = re.compile(r"批次\s*(\d+)/(\d+)")


def _stage1_progress_from_message(msg: str, current_pct: int) -> int:
    """Derive monotonic 0..98 progress percentage from Stage 1 on_progress log lines."""
    text = (msg or "").strip()
    if "[A0]" in text:
        return max(current_pct, 8)
    if "[A1]" in text:
        return max(current_pct, 22 if "完成" in text else 15)
    if "[A2]" in text:
        m = _STAGE1_A2_FRAC_RE.search(text)
        if m:
            done, total = int(m.group(1)), max(1, int(m.group(2)))
            return max(current_pct, min(60, 22 + round(38 * done / total)))
        return max(current_pct, 24)
    if "[A3]" in text:
        m = _STAGE1_A3_BATCH_RE.search(text)
        if m:
            idx, total = int(m.group(1)), max(1, int(m.group(2)))
            done = idx if "复用" in text else max(0, idx - 1)
            return max(current_pct, min(88, 62 + round(26 * done / total)))
        return max(current_pct, 62)
    if "[A4]" in text:
        if "通过" in text or "审计完成" in text:
            return max(current_pct, 98)
        return max(current_pct, 90)
    return current_pct


def _chapter_kp_ids(ch: CurriculumChapter, kp_map: dict[str, Any]) -> set[str]:
    cids: set[str] = set()
    if ch.chapter_id:
        cids.add(ch.chapter_id)
    for les in ch.lessons:
        for kid in les.knowledge_points:
            kp = kp_map.get(kid)
            if kp is not None and getattr(kp, "chapter_id", None):
                cids.add(str(kp.chapter_id))
    return cids


def _replace_lessons_in_plan(
    plan: CurriculumPlan,
    target_set: set[str],
    primary_lid: str,
    replacement_lessons: list[LessonPlanItem],
    kp_map: dict[str, Any],
) -> None:
    """Apply surgical lesson replacements without dumping cross-chapter lessons into the wrong chapter."""
    touched_chapters: list[tuple[int, int]] = []
    primary_loc: tuple[int, int] | None = None
    for m_idx, mod in enumerate(plan.modules):
        for c_idx, ch in enumerate(mod.chapters):
            lids_here = {les.lesson_id for les in ch.lessons}
            if lids_here & target_set:
                touched_chapters.append((m_idx, c_idx))
            if primary_lid in lids_here:
                primary_loc = (m_idx, c_idx)

    def _lesson_single_chapter_id(les: LessonPlanItem) -> str | None:
        cids = {
            str(kp_map[kid].chapter_id)
            for kid in les.knowledge_points
            if kid in kp_map and getattr(kp_map[kid], "chapter_id", None)
        }
        return next(iter(cids)) if len(cids) == 1 else None

    def _find_matching_chapter(target_cid: str) -> CurriculumChapter | None:
        for mod in plan.modules:
            for ch in mod.chapters:
                if ch.chapter_id == target_cid or target_cid in _chapter_kp_ids(ch, kp_map):
                    return ch
        return None

    in_place = {r.lesson_id: r for r in replacement_lessons if r.lesson_id in target_set}
    extra_lessons = [r for r in replacement_lessons if r.lesson_id not in target_set]

    if len(touched_chapters) == 1:
        m_idx, c_idx = touched_chapters[0]
        anchor_ch = plan.modules[m_idx].chapters[c_idx]
        anchor_cids = _chapter_kp_ids(anchor_ch, kp_map)

        same_ch_replacements: list[LessonPlanItem] = []
        routed_extras: list[tuple[CurriculumChapter, LessonPlanItem]] = []
        for rep in replacement_lessons:
            if rep.lesson_id not in target_set:
                rep_cid = _lesson_single_chapter_id(rep)
                if rep_cid and rep_cid not in anchor_cids:
                    dest = _find_matching_chapter(rep_cid)
                    if dest is not None and dest is not anchor_ch:
                        routed_extras.append((dest, rep))
                        continue
            same_ch_replacements.append(rep)

        inserted = False
        new_lessons: list[LessonPlanItem] = []
        for les in anchor_ch.lessons:
            if les.lesson_id in target_set:
                if not inserted:
                    new_lessons.extend(same_ch_replacements)
                    inserted = True
            else:
                new_lessons.append(les)
        anchor_ch.lessons = new_lessons

        for dest_ch, extra in routed_extras:
            dest_ch.lessons.append(extra)
        return

    # Cross-chapter surgical edit: keep each existing lesson in its own chapter
    for mod in plan.modules:
        for ch in mod.chapters:
            new_lessons = []
            for les in ch.lessons:
                if les.lesson_id in target_set:
                    if les.lesson_id in in_place:
                        new_lessons.append(in_place[les.lesson_id])
                else:
                    new_lessons.append(les)
            ch.lessons = new_lessons

    # Place newly split lessons near the matching chapter's replaced lesson (or matching chapter / primary chapter)
    for extra in extra_lessons:
        extra_cid = _lesson_single_chapter_id(extra)
        placed = False
        if extra_cid:
            for mod in plan.modules:
                for ch in mod.chapters:
                    if extra_cid in _chapter_kp_ids(ch, kp_map):
                        last_match_idx = -1
                        for idx_l, les in enumerate(ch.lessons):
                            if les.lesson_id in in_place:
                                last_match_idx = idx_l
                        if last_match_idx >= 0:
                            ch.lessons.insert(last_match_idx + 1, extra)
                        else:
                            ch.lessons.append(extra)
                        placed = True
                        break
                if placed:
                    break
        if not placed and primary_loc is not None:
            p_ch = plan.modules[primary_loc[0]].chapters[primary_loc[1]]
            p_idx = next((i for i, l in enumerate(p_ch.lessons) if l.lesson_id == primary_lid), len(p_ch.lessons) - 1)
            p_ch.lessons.insert(p_idx + 1, extra)
            placed = True
        if not placed and plan.modules and plan.modules[0].chapters:
            plan.modules[0].chapters[0].lessons.append(extra)


def _group_audit_issues_by_lessons(
    issues: list[AuditIssue],
    plan: CurriculumPlan,
    *,
    max_group_lessons: int = 12,
) -> tuple[list[tuple[list[AuditIssue], list[str]]], list[AuditIssue]]:
    """Cluster open audit issues whose target lessons overlap so one lesson isn't patched multiple times."""
    all_lessons = plan.iter_lessons()
    lesson_order = [les.lesson_id for _, _, les in all_lessons]
    order_rank = {lid: idx for idx, lid in enumerate(lesson_order)}
    valid_lids = set(lesson_order)

    resolved: list[tuple[AuditIssue, list[str]]] = []
    unmatched: list[AuditIssue] = []
    for iss in issues:
        lids = [tid for tid in iss.target_ids if tid in valid_lids]
        if not lids and iss.related_knowledge_ids:
            rel = set(iss.related_knowledge_ids)
            lids = [les.lesson_id for _, _, les in all_lessons if rel.intersection(les.knowledge_points)]
        dedup_lids = sorted(set(lids), key=lambda x: order_rank.get(x, 10**9))
        if not dedup_lids:
            unmatched.append(iss)
        else:
            resolved.append((iss, dedup_lids))

    groups: list[tuple[list[AuditIssue], set[str]]] = []
    for iss, lids in resolved:
        lid_set = set(lids)
        overlapping = [idx for idx, (_, g_lids) in enumerate(groups) if g_lids & lid_set]
        if not overlapping:
            groups.append(([iss], lid_set))
            continue

        merged_lids = set(lid_set)
        for idx in overlapping:
            merged_lids |= groups[idx][1]
        if len(merged_lids) <= max_group_lessons:
            primary_idx = overlapping[0]
            merged_issues: list[AuditIssue] = []
            for idx in overlapping:
                merged_issues.extend(groups[idx][0])
            merged_issues.append(iss)
            groups[primary_idx] = (merged_issues, merged_lids)
            for idx in reversed(overlapping[1:]):
                groups.pop(idx)
        else:
            groups.append(([iss], lid_set))

    ordered_groups = [
        (g_issues, sorted(g_lids, key=lambda x: order_rank.get(x, 10**9)))
        for g_issues, g_lids in groups
    ]
    return ordered_groups, unmatched


def _resolve_target_module_ids(raw_targets: set[str], plan: CurriculumPlan) -> list[str]:
    """Return module_ids in plan order matching any module_id or chapter_id in raw_targets."""
    if not raw_targets:
        return []
    matched: list[str] = []
    for mod in plan.modules:
        if mod.module_id in raw_targets or any(ch.chapter_id in raw_targets for ch in mod.chapters):
            matched.append(mod.module_id)
    return matched


def _group_meta_issues_by_modules(
    issues: list[AuditIssue],
    plan: CurriculumPlan,
) -> tuple[list[tuple[list[AuditIssue], list[str]]], list[AuditIssue]]:
    """Cluster module/chapter-level metadata issues that touch overlapping modules."""
    mod_rank = {m.module_id: idx for idx, m in enumerate(plan.modules)}
    groups: list[tuple[list[AuditIssue], set[str]]] = []
    truly_unmatched: list[AuditIssue] = []

    for iss in issues:
        mids = _resolve_target_module_ids(set(iss.target_ids), plan)
        if not mids:
            truly_unmatched.append(iss)
            continue
        mid_set = set(mids)
        overlapping = [idx for idx, (_, g_mids) in enumerate(groups) if g_mids & mid_set]
        if not overlapping:
            groups.append(([iss], mid_set))
        else:
            primary = overlapping[0]
            merged_issues: list[AuditIssue] = []
            merged_mids = set(mid_set)
            for idx in overlapping:
                merged_issues.extend(groups[idx][0])
                merged_mids |= groups[idx][1]
            merged_issues.append(iss)
            groups[primary] = (merged_issues, merged_mids)
            for idx in reversed(overlapping[1:]):
                groups.pop(idx)

    ordered = [
        (g_iss, sorted(g_mids, key=lambda mid: mod_rank.get(mid, 10**9)))
        for g_iss, g_mids in groups
    ]
    return ordered, truly_unmatched


def _apply_structure_meta_patch_to_plan(
    plan: CurriculumPlan,
    allowed_module_ids: set[str],
    patch: _StructureMetaPatch,
) -> list[str]:
    """Safely update module_title / chapter_id / chapter_title on matched modules without touching lessons."""
    mod_by_id = {m.module_id: m for m in plan.modules}
    touched: list[str] = []
    for upd in patch.module_updates:
        if upd.module_id not in allowed_module_ids or upd.module_id not in mod_by_id:
            continue
        mod = mod_by_id[upd.module_id]
        changed = False
        if upd.module_title and upd.module_title.strip():
            mod.module_title = upd.module_title.strip()
            changed = True
        for ch_upd in upd.chapters:
            if 0 <= ch_upd.chapter_index < len(mod.chapters):
                ch = mod.chapters[ch_upd.chapter_index]
                if ch_upd.chapter_id and ch_upd.chapter_id.strip():
                    ch.chapter_id = ch_upd.chapter_id.strip()
                    changed = True
                if ch_upd.chapter_title and ch_upd.chapter_title.strip():
                    ch.chapter_title = ch_upd.chapter_title.strip()
                    changed = True
        if changed:
            touched.append(mod.module_id)
    return touched


def _sync_audit_verdict_from_issues(audit: AuditReport, pdir: Path | None = None) -> None:
    """Keep verdict & project_status aligned when blocking issues are resolved or reopened."""
    blocking = audit.blocking_issues
    audit.verdict = AuditVerdict.NEEDS_REVISION if blocking else AuditVerdict.PASS
    if pdir is not None:
        try:
            st = ProjectStatus.load(pdir)
            if not st.curriculum_approved:
                st.current_stage = "stage1_needs_review" if blocking else "stage1_completed_awaiting_approval"
            st.unresolved_issues = [f"{i.issue_id} ({i.severity}): {i.description}" for i in blocking]
            st.save(pdir)
        except Exception:
            pass


class RunStage1Request(BaseModel):
    force: bool = False
    chapters: list[str] | None = None
    auto_produce: bool | None = None
    incremental: bool = False


class UpdateProjectModeRequest(BaseModel):
    execution_mode: Literal["auto", "semi_auto"] | None = None
    storyboard_mode: Literal["fast", "pro"] | None = None
    apply_to_lessons: bool = False


class ProduceProjectRequest(BaseModel):
    lessons: list[str] = Field(default_factory=list)
    force: bool = False
    storyboard_mode: Literal["fast", "pro"] | None = None


class ApproveCurriculumRequest(BaseModel):
    lessons: list[str] = Field(default_factory=list)


class UpdateCurriculumRequest(BaseModel):
    curriculum_plan: dict[str, Any]


class ApplyAuditIssueRequest(BaseModel):
    issue_id: str = Field(min_length=1)
    selected_knowledge_ids: list[str] = Field(default_factory=list)
    instruction: str = Field(min_length=2)
    target_lesson_ids: list[str] = Field(default_factory=list)
    re_audit_after: bool = False


class ApplyAllAuditIssuesRequest(BaseModel):
    only_blocking: bool = True
    re_audit_after: bool = False


class UpdateAuditIssueStatusRequest(BaseModel):
    status: Literal["open", "resolved", "accepted"]


class _SurgicalLessonPatch(BaseModel):
    replacement_lessons: list[LessonPlanItem] = Field(min_length=1)
    change_summary: str = ""


class _ChapterMetaUpdate(BaseModel):
    chapter_index: int = Field(ge=0)
    chapter_id: str | None = None
    chapter_title: str | None = None


class _ModuleMetaUpdate(BaseModel):
    module_id: str
    module_title: str | None = None
    chapters: list[_ChapterMetaUpdate] = Field(default_factory=list)


class _StructureMetaPatch(BaseModel):
    module_updates: list[_ModuleMetaUpdate] = Field(default_factory=list)
    change_summary: str = ""


class UpdateLessonModeRequest(BaseModel):
    execution_mode: Literal["auto", "semi_auto"] | None = None
    storyboard_mode: Literal["fast", "pro"] | None = None


class RunLessonActionRequest(BaseModel):
    action: Literal["run_all", "run_stage2", "run_stage3", "run_stage4", "approve_and_next"] = "run_all"
    force: bool = False
    force_storyboard: bool = False
    execution_mode: Literal["auto", "semi_auto"] | None = None
    storyboard_mode: Literal["fast", "pro"] | None = None
    accept_audio_review: bool = False


class SaveScriptRequest(BaseModel):
    script: dict[str, Any]


class AiReviseScriptRequest(BaseModel):
    feedback: str = Field(..., min_length=2)
    target_paragraph_ids: list[str] = Field(default_factory=list)


class ReTtsParagraphRequest(BaseModel):
    paragraph_id: str = Field(..., min_length=1)
    narration: str | None = None
    pronunciation_term: str | None = None
    pronunciation_replacement: str | None = None


class SaveStoryboardRequest(BaseModel):
    storyboard: dict[str, Any]
    asset_manifest: dict[str, Any]


class SaveAssetSourceRequest(BaseModel):
    code: str = Field(..., min_length=1)
    recompose: bool = True


class RedrawAssetRequest(BaseModel):
    feedback: str = Field(..., min_length=2)
    recompose: bool = True


class UpdateSettingsRequest(BaseModel):
    theme_id: str | None = None
    subtitle_mode: Literal["burn", "soft"] | None = None
    max_subtitle_chars_per_line: int | None = None
    voice_id: str | None = None
    gap_ms: int | None = None
    storyboard_mode: Literal["fast", "pro"] | None = None
    max_scene_seconds_pro: float | None = None
    asset_concurrency: int | None = None
    stage4_llm_concurrency: int | None = None
    enable_vision_qa: bool | None = None
    unified_script_audit: bool | None = None
    enable_deterministic_card_templates: bool | None = None
    stage4_cache_warmup: bool | None = None
    # TTS provider & online settings
    tts_provider: TTSProvider | None = None
    tts_base_url: str | None = None
    tts_model: str | None = None
    tts_online_voice: str | None = None
    tts_speed: float | None = None
    tts_api_key: str | None = None
    clear_tts_api_key: bool = False
    # ASR provider & online settings
    asr_provider: ASRProvider | None = None
    asr_base_url: str | None = None
    asr_model: str | None = None
    asr_language: str | None = None
    asr_api_key: str | None = None
    clear_asr_api_key: bool = False
    # Dual / Tiered LLM settings (Writing Pro model vs Auxiliary Flash model vs Visual Code model)
    llm_base_url: str | None = None
    llm_default_model: str | None = None
    llm_auxiliary_model: str | None = None
    llm_api_key: str | None = None
    llm_book_analyst_model: str | None = None
    llm_visual_base_url: str | None = None
    llm_visual_model: str | None = None
    llm_visual_api_key: str | None = None
    clear_visual_api_key: bool = False
    llm_reasoning_effort: ReasoningEffort | None = None
    llm_visual_reasoning_effort: ReasoningEffort | None = None
    llm_context_window: int | None = None
    llm_max_tokens: int | None = None
    pronunciation_terms: dict[str, str] | None = None


class SaveLLMPresetRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    description: str = Field(default="", max_length=200)
    base_url: str = Field(..., min_length=1)
    default_model: str = Field(..., min_length=1)
    auxiliary_model: str | None = None
    api_key: str | None = None
    inherit_current_api_key: bool = False
    clear_api_key: bool = False
    visual_base_url: str | None = None
    visual_model: str | None = None
    visual_api_key: str | None = None
    inherit_current_visual_api_key: bool = False
    clear_visual_api_key: bool = False
    reasoning_effort: ReasoningEffort = "none"
    visual_reasoning_effort: ReasoningEffort = "none"
    context_window: int = 131072
    max_tokens: int | None = None
    enable_vision_qa: bool | None = None
    apply_immediately: bool = False


class DownloadModelsRequest(BaseModel):
    models: list[Literal["tts", "asr", "aligner"]] = Field(default_factory=list)


class InstallRuntimeRequest(BaseModel):
    components: list[Literal["ffmpeg", "playwright", "fonts", "remotion"]] = Field(default_factory=list)


def _install_win_proactor_disconnect_filter() -> None:
    """Silence harmless Windows ProactorEventLoop WinError 10054 noise when browsers abort video Range/CDP sockets."""
    if os.name != "nt":
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    prev_handler = loop.get_exception_handler()

    def _handler(cur_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        exc = context.get("exception")
        msg = str(context.get("message") or "")
        if isinstance(exc, ConnectionResetError) and getattr(exc, "winerror", None) == 10054:
            if "_call_connection_lost" in msg or "_ProactorBasePipeTransport" in msg:
                return
        if prev_handler is not None:
            prev_handler(cur_loop, context)
        else:
            cur_loop.default_exception_handler(context)

    loop.set_exception_handler(_handler)


def create_web_app(projects_root: Path | None = None) -> FastAPI:
    repo_root = get_repo_root()
    proj_root = (projects_root or (repo_root / "projects")).resolve()
    proj_root.mkdir(parents=True, exist_ok=True)
    configure_runtime_logging()
    jobs = JobManager(projects_root=proj_root)

    def _auto_resume_interrupted_batches() -> None:
        if os.environ.get("D2L_DISABLE_AUTO_RESUME", "").strip() in ("1", "true", "yes"):
            return
        if not proj_root.exists():
            return
        for pdir in sorted(proj_root.iterdir()):
            if not pdir.is_dir() or not (pdir / "project_status.json").exists():
                continue
            bq = BatchQueueState.load(pdir)
            if not bq or not bq.auto_resume or bq.status not in ("RUNNING", "WAITING_QUOTA"):
                continue
            was_clean_restart = bool(bq.clean_shutdown)
            if was_clean_restart:
                should_resume, note = bq.register_clean_restart()
            else:
                should_resume, note = bq.register_crash_recovery(max_crashes_same_lesson=3)
            bq.save(pdir)
            if not should_resume:
                record_incident(
                    "batch_recovery_halted",
                    note,
                    severity="warning",
                    project_id=bq.project_id,
                )
                continue
            rem = bq.remaining_lessons(include_failed=False)
            if not rem:
                continue
            record_incident(
                "batch_auto_resume",
                note,
                severity="info",
                project_id=bq.project_id,
                details={
                    "remaining_count": len(rem),
                    "next_lesson": rem[0],
                    "clean_restart": was_clean_restart,
                },
            )
            pid = bq.project_id
            job_title = (
                f"{pid} · 重启自动续跑 ({len(rem)} 课)"
                if was_clean_restart
                else f"{pid} · 断点自动续跑 ({len(rem)} 课)"
            )

            async def _resume_worker(job: JobRecord, _pid: str = pid, _pdir: Path = pdir, _rem: list[str] = rem, _bq: BatchQueueState = bq, _note: str = note) -> dict[str, Any]:
                job.log(f"🔄 {_note}", stage="project_auto", progress=5)
                return await _run_project_lessons_auto(
                    project_id=_pid,
                    pdir=_pdir,
                    lesson_ids=_rem,
                    force=_bq.force,
                    storyboard_mode_override=_bq.storyboard_mode,
                    job=job,
                    progress_start=8,
                    existing_queue=_bq,
                )

            try:
                jobs.submit(f"project:{pid}", job_title, _resume_worker, kind="batch", priority=0, queue_if_busy=False)
            except RuntimeError:
                pass

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        _install_win_proactor_disconnect_filter()
        jobs.start_heartbeat_loop(interval_seconds=10.0)
        jobs.flush_heartbeat()
        _auto_resume_interrupted_batches()
        try:
            yield
        finally:
            await jobs.shutdown()

    app = FastAPI(title="Doc2Lecture Local Web Studio", version="1.0.0", lifespan=_lifespan)

    if _STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    def _build_resolved_step_models(cfg: AppConfig) -> dict[str, dict[str, Any]]:
        def _llm_info(role: str) -> dict[str, Any]:
            return {
                "kind": "llm",
                "role": role,
                "model": cfg.llm.model_for_role(role),
                "base_url": cfg.llm.resolve_base_url_for_role(role),
            }

        eff_llm_conc = max(1, min(cfg.pipeline.asset_concurrency, cfg.pipeline.stage4_llm_concurrency))
        tts_voice = cfg.tts.resolve_voice()
        if cfg.tts.is_local():
            c1_tts = {
                "kind": "local",
                "role": "tts",
                "model": f"本地 Qwen3-TTS ({tts_voice})",
                "base_url": "local",
            }
        else:
            c1_tts = {
                "kind": "online",
                "role": "tts",
                "model": f"线上 TTS [{cfg.tts.provider}] {cfg.tts.resolve_model()} ({tts_voice})",
                "base_url": cfg.tts.resolve_base_url(),
            }
        if cfg.asr.is_local():
            c1_asr = {
                "kind": "local",
                "role": "asr",
                "model": "本地 Qwen3-ASR + ForcedAligner",
                "base_url": "local",
            }
        elif cfg.asr.is_disabled():
            c1_asr = {
                "kind": "local",
                "role": "asr",
                "model": "已关闭 ASR（按段落精确时间轴切分）",
                "base_url": "disabled",
            }
        else:
            c1_asr = {
                "kind": "online",
                "role": "asr",
                "model": f"线上 ASR [{cfg.asr.provider}] {cfg.asr.resolve_model()}",
                "base_url": cfg.asr.resolve_base_url(),
            }
        return {
            "A0": {"kind": "local", "role": "parser", "model": "本地 PyMuPDF / 文本解析", "base_url": "local"},
            "A1": _llm_info("book_analyst"),
            "A2": {
                **_llm_info("book_analyst"),
                "concurrency": f"最多 {max(1, cfg.pipeline.chapter_concurrency)} 章并行",
            },
            "A3": _llm_info("curriculum_architect"),
            "A4": _llm_info("curriculum_auditor"),
            "B1": {"kind": "local", "role": "compiler", "model": "本地资料拼装引擎", "base_url": "local"},
            "B2_write": _llm_info("script_writer"),
            "B2_audit": _llm_info("script_auditor"),
            "C1": c1_tts,
            "C1_asr": c1_asr,
            "C2": _llm_info("storyboard_designer"),
            "C3": {"kind": "local", "role": "compiler", "model": "本地时间轴与字幕编译器", "base_url": "local"},
            "D1": {
                **_llm_info("visual_coder"),
                "concurrency": f"并行（LLM {eff_llm_conc}路 / Chrome渲染 {max(1, cfg.pipeline.asset_concurrency)}路 · Remotion 串行）",
            },
            "D1_vqa": _llm_info("visual_qa"),
            "D2": {"kind": "local", "role": "ffmpeg", "model": f"本地 FFmpeg ({cfg.video.profile})", "base_url": "local"},
            "D3": {
                "kind": "llm" if cfg.pipeline.enable_vision_qa else "local",
                "role": "visual_qa" if cfg.pipeline.enable_vision_qa else "ffprobe",
                "model": (
                    f"本地 FFprobe + {cfg.llm.model_for_role('visual_qa')}"
                    if cfg.pipeline.enable_vision_qa
                    else "本地 FFprobe 音画质检"
                ),
                "base_url": cfg.llm.resolve_base_url_for_role("visual_qa") if cfg.pipeline.enable_vision_qa else "local",
            },
        }

    def _project_dir(project_id: str) -> Path:
        if not _PROJECT_ID_RE.match(project_id):
            raise HTTPException(status_code=400, detail=f"无效的项目 ID：{project_id}")
        pdir = safe_resolve_under(proj_root, project_id)
        if not (pdir / "project_status.json").exists():
            raise HTTPException(status_code=404, detail=f"未找到项目：{project_id}")
        return pdir

    def _lesson_dir(project_id: str, lesson_id: str) -> tuple[Path, Path]:
        pdir = _project_dir(project_id)
        if not re.match(r"^[A-Za-z0-9_\-]+$", lesson_id):
            raise HTTPException(status_code=400, detail=f"无效的课时 ID：{lesson_id}")
        ldir = safe_resolve_under(pdir / "lessons", lesson_id)
        ldir.mkdir(parents=True, exist_ok=True)
        return pdir, ldir

    # -------------------------------------------------------------------------
    # Static Frontend & Local Open-Source Fonts
    # -------------------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    async def serve_index() -> HTMLResponse:
        index_file = _STATIC_DIR / "index.html"
        if not index_file.exists():
            return HTMLResponse("<h1>Doc2Lecture UI static assets missing.</h1>", status_code=500)
        return HTMLResponse(index_file.read_text(encoding="utf-8"))

    @app.get("/fonts/{filename}")
    async def serve_local_font(filename: str) -> FileResponse:
        fonts_dir = find_fonts_dir()
        if fonts_dir is None:
            raise HTTPException(status_code=404, detail="Open-source fonts directory not found.")
        try:
            fp = safe_resolve_under(fonts_dir, filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not fp.exists():
            raise HTTPException(status_code=404, detail=f"Font file not found: {filename}")
        media_type = "font/ttf" if fp.suffix.lower() == ".ttf" else "font/otf"
        return FileResponse(fp, media_type=media_type)

    # -------------------------------------------------------------------------
    # Environment Health, One-Click Model Downloader & Settings
    # -------------------------------------------------------------------------
    _MODEL_SPECS: dict[str, tuple[str, str]] = {
        "tts": ("Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice", "Qwen3-TTS-12Hz-1.7B-CustomVoice"),
        "asr": ("Qwen/Qwen3-ASR-0.6B", "Qwen3-ASR-0.6B"),
        "aligner": ("Qwen/Qwen3-ForcedAligner-0.6B", "Qwen3-ForcedAligner-0.6B"),
    }

    def _detect_missing_models(cfg: AppConfig | None = None) -> list[str]:
        from media_common.env import get_models_root

        eff_cfg = cfg or load_app_config()
        models_root = get_models_root()
        missing: list[str] = []
        for key, (_, folder) in _MODEL_SPECS.items():
            if key == "tts" and not eff_cfg.tts.is_local():
                continue
            if key in ("asr", "aligner") and not eff_cfg.asr.is_local():
                continue
            target = models_root / folder
            if not target.exists() or not any(target.iterdir()):
                missing.append(key)
        return missing

    def _build_media_runtime(cfg: AppConfig) -> LocalMediaRuntime:
        return LocalMediaRuntime(
            cfg.media_services,
            tts_config=cfg.tts,
            asr_config=cfg.asr,
            llm_config=cfg.llm,
        )

    def _build_llm_client(project_dir: Path | None = None, cfg: AppConfig | None = None) -> OpenAICompatClient:
        eff_cfg = cfg or load_app_config(project_dir=project_dir)
        return OpenAICompatClient(
            eff_cfg.llm,
            config_loader=make_live_llm_config_loader(project_dir=project_dir),
        )

    @app.get("/api/env")
    async def get_env_health(ping_llm: bool = False, ping_audio: bool = False) -> dict[str, Any]:
        cfg = load_app_config()
        llm = _build_llm_client(None, cfg)
        runtime = _build_media_runtime(cfg)
        if ping_llm:
            llm_ok, llm_detail = await llm.ping()
        else:
            llm_ok = bool(cfg.llm.resolve_api_key())
            primary_url = cfg.llm.resolve_base_url()
            vis_url = cfg.llm.resolve_base_url_for_role("visual_coder")
            vis_model = cfg.llm.model_for_role("visual_coder")
            vis_part = f"{vis_model} ({vis_url})" if vis_url != primary_url else vis_model
            llm_detail = (
                f"写稿: {cfg.llm.model_for_role('default')} ({primary_url}) | 视觉: {vis_part}"
                if llm_ok
                else f"尚未配置写稿模型 API Key（请在「画面与声音偏好」填写或配置 {cfg.llm.api_key_env}）"
            )
        checks = await runtime.check_all_health()
        audio_ping: dict[str, dict[str, Any]] | None = None
        if ping_audio:
            raw_ping = await runtime.ping_audio_services()
            audio_ping = {k: {"ok": ok, "detail": detail} for k, (ok, detail) in raw_ping.items()}
            for k, (ok, detail) in raw_ping.items():
                checks[k] = (ok, detail)
        from media_common.runtime_installer import detect_missing_runtime_components

        return {
            "llm": {"ok": llm_ok, "detail": llm_detail},
            "audio_mode": {
                "tts_provider": cfg.tts.provider,
                "asr_provider": cfg.asr.provider,
            },
            "audio_ping": audio_ping,
            "missing_models": _detect_missing_models(cfg),
            "missing_runtime_components": detect_missing_runtime_components(),
            "components": [
                {"id": cid, "ok": ok, "detail": detail}
                for cid, (ok, detail) in checks.items()
            ],
        }

    @app.post("/api/env/test-audio")
    async def api_test_audio_services() -> dict[str, Any]:
        cfg = load_app_config()
        runtime = _build_media_runtime(cfg)
        raw_ping = await runtime.ping_audio_services()
        return {
            "tts": {"ok": raw_ping["tts"][0], "detail": raw_ping["tts"][1]},
            "asr": {"ok": raw_ping["asr"][0], "detail": raw_ping["asr"][1]},
        }

    @app.post("/api/env/download-models")
    async def api_download_models(req: DownloadModelsRequest) -> dict[str, Any]:
        targets = req.models or _detect_missing_models() or list(_MODEL_SPECS.keys())

        async def _worker(job: JobRecord) -> dict[str, Any]:
            from media_common.env import get_models_root

            try:
                from modelscope import snapshot_download
            except ImportError as exc:
                raise RuntimeError("未安装 modelscope 依赖，请先运行 `uv sync --extra local-audio` 安装。") from exc

            models_root = get_models_root()
            models_root.mkdir(parents=True, exist_ok=True)
            total = len(targets)
            downloaded: list[str] = []

            for idx, key in enumerate(targets, start=1):
                model_id, folder = _MODEL_SPECS[key]
                target_dir = models_root / folder
                pct = int(((idx - 1) / max(1, total)) * 90) + 5
                job.log(f"[{idx}/{total}] 正在从 ModelScope 下载 {model_id} → {target_dir} ...", stage="download_models", progress=pct)
                await asyncio.to_thread(snapshot_download, model_id=model_id, local_dir=str(target_dir))
                downloaded.append(key)
                job.log(
                    f"✓ [{idx}/{total}] {model_id} 下载完成",
                    stage="download_models",
                    progress=int((idx / max(1, total)) * 95),
                )

            job.log("✓ 全部本地 Qwen3 语音与对齐模型下载就绪！", stage="download_models", progress=100)
            return {
                "downloaded": downloaded,
                "missing_models": _detect_missing_models(),
                "message": f"已完成 {len(downloaded)} 组 Qwen3 本地模型权重下载。",
            }

        try:
            rec = jobs.submit(
                "system:download_models",
                f"下载 Qwen3 本地模型 ({', '.join(targets)})",
                _worker,
                kind="system",
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return rec.to_dict()

    @app.post("/api/env/install-runtime")
    async def api_install_runtime(req: InstallRuntimeRequest) -> dict[str, Any]:
        from media_common.runtime_installer import (
            detect_missing_runtime_components,
            install_runtime_components,
        )

        targets = list(req.components) or detect_missing_runtime_components()
        label_map = {
            "ffmpeg": "FFmpeg",
            "playwright": "Playwright 浏览器",
            "fonts": "开源字体",
            "remotion": "Remotion 动效引擎",
        }
        title_targets = " / ".join(label_map.get(t, t) for t in targets) if targets else "运行环境核验"

        async def _worker(job: JobRecord) -> dict[str, Any]:
            def _on_progress(msg: str, pct: int) -> None:
                job.log(msg, stage="install_runtime", progress=pct)

            return await install_runtime_components(targets, on_progress=_on_progress)

        try:
            rec = jobs.submit(
                "system:install_runtime",
                f"一键安装运行组件（{title_targets}）",
                _worker,
                kind="system",
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return rec.to_dict()

    @app.get("/api/settings")
    async def get_settings() -> dict[str, Any]:
        cfg = load_app_config()
        style_path = repo_root / "configs" / "course_style_guide.json"
        pdict_path = repo_root / "configs" / "pronunciation_dict.json"
        style_guide = _read_json_if_exists(style_path) or {}
        pdict = _read_json_if_exists(pdict_path) or {"terms": {}}
        primary_key = cfg.llm.resolve_api_key()
        visual_own_key = cfg.llm.resolve_visual_own_api_key()
        tts_own_key = cfg.tts.resolve_own_api_key()
        tts_eff_key = cfg.tts.resolve_api_key(cfg.llm)
        asr_own_key = cfg.asr.resolve_own_api_key()
        asr_eff_key = cfg.asr.resolve_api_key(tts_cfg=cfg.tts, llm_cfg=cfg.llm)

        cfg_dump = cfg.model_dump()
        # Expose effective resolved endpoints/models, never raw secret keys
        cfg_dump["llm"]["base_url"] = cfg.llm.resolve_base_url()
        cfg_dump["llm"]["visual_base_url"] = cfg.llm.resolve_visual_own_base_url()
        cfg_dump["llm"]["api_key"] = None
        cfg_dump["llm"]["visual_api_key"] = None
        cfg_dump["tts"]["api_key"] = None
        cfg_dump["tts"]["resolved_base_url"] = cfg.tts.resolve_base_url()
        cfg_dump["tts"]["resolved_model"] = cfg.tts.resolve_model()
        cfg_dump["tts"]["resolved_voice"] = cfg.tts.resolve_voice()
        cfg_dump["asr"]["api_key"] = None
        cfg_dump["asr"]["resolved_base_url"] = cfg.asr.resolve_base_url()
        cfg_dump["asr"]["resolved_model"] = cfg.asr.resolve_model()
        llm_presets, recorded_active_preset_id = load_llm_presets_store(repo_root)
        active_llm_preset_id = resolve_active_llm_preset_id(cfg.llm, llm_presets, recorded_active_preset_id)
        return {
            "config": cfg_dump,
            "llm_presets": [p.to_public_dict() for p in llm_presets],
            "active_llm_preset_id": active_llm_preset_id,
            "llm_secrets": {
                "primary_key_configured": bool(primary_key),
                "primary_key_masked": mask_secret(primary_key),
                "primary_key_env": cfg.llm.api_key_env,
                "visual_key_configured": bool(visual_own_key),
                "visual_key_masked": mask_secret(visual_own_key),
                "visual_key_env": cfg.llm.visual_api_key_env,
                "visual_uses_primary_key": not bool(visual_own_key),
            },
            "audio_secrets": {
                "tts_key_configured": bool(tts_own_key),
                "tts_key_masked": mask_secret(tts_own_key or tts_eff_key),
                "tts_key_env": cfg.tts.api_key_env,
                "tts_uses_shared_key": cfg.tts.uses_shared_llm_key(cfg.llm),
                "tts_effective_key_ready": cfg.tts.is_local() or bool(tts_eff_key),
                "asr_key_configured": bool(asr_own_key),
                "asr_key_masked": mask_secret(asr_own_key or asr_eff_key),
                "asr_key_env": cfg.asr.api_key_env,
                "asr_uses_shared_key": cfg.asr.uses_shared_key(tts_cfg=cfg.tts, llm_cfg=cfg.llm),
                "asr_effective_key_ready": cfg.asr.is_local() or cfg.asr.is_disabled() or bool(asr_eff_key),
            },
            "style_guide": style_guide,
            "theme_presets": [
                {"style_id": v["style_id"], "style_name": v["style_name"], "palette": v["palette"]}
                for v in THEME_PRESETS.values()
            ],
            "pronunciation_terms": pdict.get("terms", {}),
            "voices": [
                {"id": "teacher_01", "name": "teacher_01 (Serena)", "desc": "专业讲师 · 吐字清晰沉稳"},
                {"id": "teacher_male", "name": "teacher_male (Uncle_Fu)", "desc": "资深技术讲师 · 沉稳大气"},
                {"id": "teacher_female", "name": "teacher_female (Vivian)", "desc": "亲切流畅 · 温和讲解"},
                {"id": "teacher_young_male", "name": "teacher_young_male (Dylan)", "desc": "技术分享 · 条理清脆"},
                {"id": "narrator_en", "name": "narrator_en (Ryan)", "desc": "英文技术讲解"},
            ],
        }

    @app.put("/api/settings")
    async def update_settings(req: UpdateSettingsRequest) -> dict[str, Any]:
        prev_cfg = load_app_config()
        default_yaml = repo_root / "configs" / "default_config.yaml"
        raw_cfg: dict[str, Any] = yaml.safe_load(default_yaml.read_text(encoding="utf-8")) if default_yaml.exists() else {}

        if req.subtitle_mode is not None:
            raw_cfg.setdefault("video", {})["subtitle_mode"] = req.subtitle_mode
        if req.max_subtitle_chars_per_line is not None:
            raw_cfg.setdefault("video", {})["max_subtitle_chars_per_line"] = max(12, min(40, req.max_subtitle_chars_per_line))
        if req.voice_id is not None:
            raw_cfg.setdefault("tts", {})["voice_id"] = req.voice_id
        if req.gap_ms is not None:
            raw_cfg.setdefault("tts", {})["gap_ms"] = max(100, min(2000, req.gap_ms))
        if req.storyboard_mode is not None:
            raw_cfg.setdefault("pipeline", {})["storyboard_mode"] = req.storyboard_mode
        if req.max_scene_seconds_pro is not None:
            raw_cfg.setdefault("pipeline", {})["max_scene_seconds_pro"] = max(12.0, min(58.0, req.max_scene_seconds_pro))
        if req.asset_concurrency is not None:
            raw_cfg.setdefault("pipeline", {})["asset_concurrency"] = max(1, min(12, req.asset_concurrency))
        if req.stage4_llm_concurrency is not None:
            eff_ac = int(raw_cfg.get("pipeline", {}).get("asset_concurrency", prev_cfg.pipeline.asset_concurrency))
            raw_cfg.setdefault("pipeline", {})["stage4_llm_concurrency"] = max(1, min(eff_ac, req.stage4_llm_concurrency))
        elif req.asset_concurrency is not None:
            cur_llm_c = int(raw_cfg.get("pipeline", {}).get("stage4_llm_concurrency", prev_cfg.pipeline.stage4_llm_concurrency))
            if cur_llm_c > raw_cfg["pipeline"]["asset_concurrency"]:
                raw_cfg["pipeline"]["stage4_llm_concurrency"] = raw_cfg["pipeline"]["asset_concurrency"]
        if req.enable_vision_qa is not None:
            raw_cfg.setdefault("pipeline", {})["enable_vision_qa"] = req.enable_vision_qa
        if req.unified_script_audit is not None:
            raw_cfg.setdefault("pipeline", {})["unified_script_audit"] = req.unified_script_audit
        if req.enable_deterministic_card_templates is not None:
            raw_cfg.setdefault("pipeline", {})["enable_deterministic_card_templates"] = (
                req.enable_deterministic_card_templates
            )
        if req.stage4_cache_warmup is not None:
            raw_cfg.setdefault("pipeline", {})["stage4_cache_warmup"] = req.stage4_cache_warmup

        # Sync LLM, TTS, and ASR endpoints, models, and API keys to BOTH local .env (plus live os.environ) and YAML.
        # API keys are persisted ONLY in local .env (never in YAML config files).
        dotenv_updates: dict[str, str | None] = {}
        trimmed_base_url = req.llm_base_url.strip() if req.llm_base_url is not None else None
        trimmed_default_model = req.llm_default_model.strip() if req.llm_default_model is not None else None
        trimmed_aux_model = req.llm_auxiliary_model.strip() if req.llm_auxiliary_model is not None else None
        trimmed_book_analyst = req.llm_book_analyst_model.strip() if req.llm_book_analyst_model is not None else None
        trimmed_vis_url = req.llm_visual_base_url.strip() if req.llm_visual_base_url is not None else None
        trimmed_vis_model = req.llm_visual_model.strip() if req.llm_visual_model is not None else None

        if trimmed_base_url:
            raw_cfg.setdefault("llm", {})["base_url"] = trimmed_base_url
            dotenv_updates["D2L_LLM_BASE_URL"] = trimmed_base_url
        if trimmed_default_model:
            raw_cfg.setdefault("llm", {})["default_model"] = trimmed_default_model
            dotenv_updates["D2L_LLM_MODEL"] = trimmed_default_model
        if req.llm_auxiliary_model is not None:
            raw_cfg.setdefault("llm", {})["auxiliary_model"] = trimmed_aux_model or None
            dotenv_updates["D2L_LLM_AUXILIARY_MODEL"] = trimmed_aux_model or None
            if req.llm_book_analyst_model is None:
                for aux_role in AUXILIARY_LLM_ROLES:
                    raw_cfg.setdefault("llm", {}).setdefault("role_models", {})[aux_role] = None
                    dotenv_updates[f"D2L_LLM_MODEL_{aux_role.upper()}"] = None
        if req.llm_book_analyst_model is not None:
            raw_cfg.setdefault("llm", {}).setdefault("role_models", {})["book_analyst"] = trimmed_book_analyst or None
            dotenv_updates["D2L_LLM_MODEL_BOOK_ANALYST"] = trimmed_book_analyst or None
        if req.llm_visual_base_url is not None:
            raw_cfg.setdefault("llm", {})["visual_base_url"] = trimmed_vis_url or None
            dotenv_updates["D2L_VISUAL_LLM_BASE_URL"] = trimmed_vis_url or None
        if req.llm_visual_model is not None:
            raw_cfg.setdefault("llm", {}).setdefault("role_models", {})["visual_coder"] = trimmed_vis_model or None
            dotenv_updates["D2L_LLM_MODEL_VISUAL_CODER"] = trimmed_vis_model or None
        if req.llm_reasoning_effort is not None:
            raw_cfg.setdefault("llm", {})["reasoning_effort"] = req.llm_reasoning_effort
            dotenv_updates["D2L_LLM_REASONING_EFFORT"] = req.llm_reasoning_effort
        if req.llm_visual_reasoning_effort is not None:
            raw_cfg.setdefault("llm", {}).setdefault("role_reasoning_effort", {})["visual_coder"] = (
                req.llm_visual_reasoning_effort
            )
            dotenv_updates["D2L_LLM_REASONING_EFFORT_VISUAL_CODER"] = req.llm_visual_reasoning_effort
        if req.llm_context_window is not None:
            clamped_ctx = max(16384, min(2097152, int(req.llm_context_window)))
            raw_cfg.setdefault("llm", {})["context_window"] = clamped_ctx
            dotenv_updates["D2L_LLM_CONTEXT_WINDOW"] = str(clamped_ctx)
            if req.llm_max_tokens is None:
                safe_out = 131072 if clamped_ctx >= 131072 else max(8192, clamped_ctx // 2)
                raw_cfg.setdefault("llm", {})["max_tokens"] = safe_out
                dotenv_updates["D2L_LLM_MAX_TOKENS"] = str(safe_out)
        if req.llm_max_tokens is not None:
            clamped_mt = max(1024, min(262144, int(req.llm_max_tokens)))
            raw_cfg.setdefault("llm", {})["max_tokens"] = clamped_mt
            dotenv_updates["D2L_LLM_MAX_TOKENS"] = str(clamped_mt)

        # Online / Local TTS config sync
        trimmed_tts_url = req.tts_base_url.strip() if req.tts_base_url is not None else None
        trimmed_tts_model = req.tts_model.strip() if req.tts_model is not None else None
        trimmed_tts_voice = req.tts_online_voice.strip() if req.tts_online_voice is not None else None
        if req.tts_provider is not None:
            raw_cfg.setdefault("tts", {})["provider"] = req.tts_provider
            dotenv_updates["D2L_TTS_PROVIDER"] = req.tts_provider
        if req.tts_base_url is not None:
            raw_cfg.setdefault("tts", {})["base_url"] = trimmed_tts_url or None
            dotenv_updates["D2L_TTS_BASE_URL"] = trimmed_tts_url or None
        if req.tts_model is not None:
            raw_cfg.setdefault("tts", {})["model"] = trimmed_tts_model or None
            dotenv_updates["D2L_TTS_MODEL"] = trimmed_tts_model or None
        if req.tts_online_voice is not None:
            raw_cfg.setdefault("tts", {})["online_voice"] = trimmed_tts_voice or None
            dotenv_updates["D2L_TTS_VOICE"] = trimmed_tts_voice or None
        if req.tts_speed is not None:
            clamped_speed = round(max(0.5, min(2.0, float(req.tts_speed))), 2)
            raw_cfg.setdefault("tts", {})["speed"] = clamped_speed
            dotenv_updates["D2L_TTS_SPEED"] = str(clamped_speed)
        tts_key_env = str(raw_cfg.get("tts", {}).get("api_key_env") or "D2L_TTS_API_KEY")
        if req.clear_tts_api_key:
            dotenv_updates[tts_key_env] = None
        elif req.tts_api_key is not None and req.tts_api_key.strip():
            dotenv_updates[tts_key_env] = req.tts_api_key.strip()

        # Online / Local / Disabled ASR config sync
        trimmed_asr_url = req.asr_base_url.strip() if req.asr_base_url is not None else None
        trimmed_asr_model = req.asr_model.strip() if req.asr_model is not None else None
        trimmed_asr_lang = req.asr_language.strip() if req.asr_language is not None else None
        if req.asr_provider is not None:
            raw_cfg.setdefault("asr", {})["provider"] = req.asr_provider
            dotenv_updates["D2L_ASR_PROVIDER"] = req.asr_provider
        if req.asr_base_url is not None:
            raw_cfg.setdefault("asr", {})["base_url"] = trimmed_asr_url or None
            dotenv_updates["D2L_ASR_BASE_URL"] = trimmed_asr_url or None
        if req.asr_model is not None:
            raw_cfg.setdefault("asr", {})["model"] = trimmed_asr_model or None
            dotenv_updates["D2L_ASR_MODEL"] = trimmed_asr_model or None
        if req.asr_language is not None:
            raw_cfg.setdefault("asr", {})["language"] = trimmed_asr_lang or None
            dotenv_updates["D2L_ASR_LANGUAGE"] = trimmed_asr_lang or None
        asr_key_env = str(raw_cfg.get("asr", {}).get("api_key_env") or "D2L_ASR_API_KEY")
        if req.clear_asr_api_key:
            dotenv_updates[asr_key_env] = None
        elif req.asr_api_key is not None and req.asr_api_key.strip():
            dotenv_updates[asr_key_env] = req.asr_api_key.strip()

        # Clear stale non-visual role overrides (e.g. legacy book_analyst: deepseek-flash) when the primary
        # writing provider/model changes or when a non-DeepSeek endpoint still carries a DeepSeek role model.
        effective_base_url = trimmed_base_url or prev_cfg.llm.resolve_base_url()
        primary_changed = (
            (bool(trimmed_base_url) and trimmed_base_url != prev_cfg.llm.resolve_base_url())
            or (bool(trimmed_default_model) and trimmed_default_model != prev_cfg.llm.default_model)
        )
        roles_to_clear: set[str] = set()
        clear_stale_aux = False
        if trimmed_base_url or trimmed_default_model:
            if req.llm_auxiliary_model is None:
                cur_aux = str(raw_cfg.get("llm", {}).get("auxiliary_model") or os.environ.get("D2L_LLM_AUXILIARY_MODEL", ""))
                if cur_aux and "deepseek" in cur_aux.lower() and "deepseek.com" not in effective_base_url.lower():
                    raw_cfg.setdefault("llm", {})["auxiliary_model"] = None
                    dotenv_updates["D2L_LLM_AUXILIARY_MODEL"] = None
                    clear_stale_aux = True
            raw_role_models = raw_cfg.setdefault("llm", {}).setdefault("role_models", {})
            for role_name, role_val in list(raw_role_models.items()):
                if LLMConfig.is_visual_role(role_name) or not role_val:
                    continue
                if role_name == "book_analyst" and req.llm_book_analyst_model is not None:
                    continue
                is_stale_deepseek = "deepseek" in str(role_val).lower() and "deepseek.com" not in effective_base_url.lower()
                if primary_changed or is_stale_deepseek:
                    raw_role_models[role_name] = None
                    roles_to_clear.add(role_name)
            for env_k in list(os.environ.keys()):
                if env_k.startswith("D2L_LLM_MODEL_"):
                    role_name = env_k[len("D2L_LLM_MODEL_") :].lower()
                    if role_name == "book_analyst" and req.llm_book_analyst_model is not None:
                        continue
                    if role_name and not LLMConfig.is_visual_role(role_name):
                        env_val = os.environ.get(env_k, "")
                        is_stale_deepseek = "deepseek" in env_val.lower() and "deepseek.com" not in effective_base_url.lower()
                        if primary_changed or is_stale_deepseek:
                            roles_to_clear.add(role_name)
            for role_name in roles_to_clear:
                dotenv_updates[f"D2L_LLM_MODEL_{role_name.upper()}"] = None

        primary_key_env = str(raw_cfg.get("llm", {}).get("api_key_env") or "D2L_LLM_API_KEY")
        visual_key_env = str(raw_cfg.get("llm", {}).get("visual_api_key_env") or "D2L_VISUAL_LLM_API_KEY")
        if req.llm_api_key is not None and req.llm_api_key.strip():
            dotenv_updates[primary_key_env] = req.llm_api_key.strip()
        if req.clear_visual_api_key:
            dotenv_updates[visual_key_env] = None
        elif req.llm_visual_api_key is not None and req.llm_visual_api_key.strip():
            dotenv_updates[visual_key_env] = req.llm_visual_api_key.strip()
        with config_write_lock():
            if dotenv_updates:
                upsert_dotenv_file(repo_root / ".env", dotenv_updates)

            default_yaml.parent.mkdir(parents=True, exist_ok=True)
            default_yaml.write_text(yaml.safe_dump(raw_cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

            # Keep ALL existing projects' config.yaml synced for global settings (preserving per-project storyboard_mode!)
            if proj_root.exists():
                for child in proj_root.iterdir():
                    p_cfg_file = child / "config.yaml"
                    if child.is_dir() and p_cfg_file.exists():
                        try:
                            p_cfg = yaml.safe_load(p_cfg_file.read_text(encoding="utf-8")) or {}
                            if "llm" in p_cfg:
                                if trimmed_base_url:
                                    p_cfg["llm"]["base_url"] = trimmed_base_url
                                if trimmed_default_model:
                                    p_cfg["llm"]["default_model"] = trimmed_default_model
                                if req.llm_auxiliary_model is not None:
                                    p_cfg["llm"]["auxiliary_model"] = trimmed_aux_model or None
                                    if req.llm_book_analyst_model is None:
                                        for aux_role in AUXILIARY_LLM_ROLES:
                                            p_cfg["llm"].setdefault("role_models", {})[aux_role] = None
                                elif clear_stale_aux:
                                    p_cfg["llm"]["auxiliary_model"] = None
                                if req.llm_book_analyst_model is not None:
                                    p_cfg["llm"].setdefault("role_models", {})["book_analyst"] = trimmed_book_analyst or None
                                if req.llm_visual_base_url is not None:
                                    p_cfg["llm"]["visual_base_url"] = trimmed_vis_url or None
                                if req.llm_visual_model is not None:
                                    p_cfg["llm"].setdefault("role_models", {})["visual_coder"] = trimmed_vis_model or None
                                if req.llm_reasoning_effort is not None:
                                    p_cfg["llm"]["reasoning_effort"] = req.llm_reasoning_effort
                                if req.llm_visual_reasoning_effort is not None:
                                    p_cfg["llm"].setdefault("role_reasoning_effort", {})["visual_coder"] = (
                                        req.llm_visual_reasoning_effort
                                    )
                                if req.llm_context_window is not None:
                                    p_cfg["llm"]["context_window"] = raw_cfg["llm"]["context_window"]
                                    if req.llm_max_tokens is None:
                                        p_cfg["llm"]["max_tokens"] = raw_cfg["llm"]["max_tokens"]
                                if req.llm_max_tokens is not None:
                                    p_cfg["llm"]["max_tokens"] = raw_cfg["llm"]["max_tokens"]
                                if roles_to_clear or trimmed_base_url or trimmed_default_model:
                                    p_roles = p_cfg["llm"].setdefault("role_models", {})
                                    for role_name, role_val in list(p_roles.items()):
                                        if LLMConfig.is_visual_role(role_name) or not role_val:
                                            continue
                                        if role_name == "book_analyst" and req.llm_book_analyst_model is not None:
                                            continue
                                        is_stale_deepseek = "deepseek" in str(role_val).lower() and "deepseek.com" not in effective_base_url.lower()
                                        if role_name in roles_to_clear or primary_changed or is_stale_deepseek:
                                            p_roles[role_name] = None
                            if "video" in p_cfg:
                                if req.subtitle_mode is not None:
                                    p_cfg["video"]["subtitle_mode"] = raw_cfg["video"]["subtitle_mode"]
                                if req.max_subtitle_chars_per_line is not None:
                                    p_cfg["video"]["max_subtitle_chars_per_line"] = raw_cfg["video"]["max_subtitle_chars_per_line"]
                            if "tts" in p_cfg:
                                for k in ("provider", "voice_id", "gap_ms", "base_url", "model", "online_voice", "speed"):
                                    if k in raw_cfg.get("tts", {}):
                                        p_cfg["tts"][k] = raw_cfg["tts"][k]
                            if "asr" in p_cfg:
                                for k in ("provider", "base_url", "model", "language"):
                                    if k in raw_cfg.get("asr", {}):
                                        p_cfg["asr"][k] = raw_cfg["asr"][k]
                            if "pipeline" in p_cfg:
                                if req.asset_concurrency is not None and "asset_concurrency" in raw_cfg.get("pipeline", {}):
                                    p_cfg["pipeline"]["asset_concurrency"] = raw_cfg["pipeline"]["asset_concurrency"]
                                if "stage4_llm_concurrency" in raw_cfg.get("pipeline", {}) and (
                                    req.stage4_llm_concurrency is not None or req.asset_concurrency is not None
                                ):
                                    p_cfg["pipeline"]["stage4_llm_concurrency"] = raw_cfg["pipeline"]["stage4_llm_concurrency"]
                                if req.enable_vision_qa is not None:
                                    p_cfg["pipeline"]["enable_vision_qa"] = raw_cfg["pipeline"]["enable_vision_qa"]
                                if req.unified_script_audit is not None:
                                    p_cfg["pipeline"]["unified_script_audit"] = raw_cfg["pipeline"]["unified_script_audit"]
                                if req.enable_deterministic_card_templates is not None:
                                    p_cfg["pipeline"]["enable_deterministic_card_templates"] = raw_cfg["pipeline"][
                                        "enable_deterministic_card_templates"
                                    ]
                                if req.stage4_cache_warmup is not None:
                                    p_cfg["pipeline"]["stage4_cache_warmup"] = raw_cfg["pipeline"]["stage4_cache_warmup"]
                                if req.max_scene_seconds_pro is not None:
                                    p_cfg["pipeline"]["max_scene_seconds_pro"] = raw_cfg["pipeline"]["max_scene_seconds_pro"]
                            p_cfg_file.write_text(yaml.safe_dump(p_cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
                        except Exception:
                            continue

        notify_config_changed()

        if req.theme_id and req.theme_id in THEME_PRESETS:
            style_path = repo_root / "configs" / "course_style_guide.json"
            style_path.parent.mkdir(parents=True, exist_ok=True)
            cur_style = _read_json_if_exists(style_path) or {}
            preset = THEME_PRESETS[req.theme_id]
            pal = preset["palette"]
            cur_style["style_id"] = preset["style_id"]
            cur_style["style_name"] = preset["style_name"]
            cur_style["palette"] = pal
            rules = list(cur_style.get("layout_rules") or [])
            theme_rule = (
                f"全片采用{preset['style_name']}（画布底色 {pal['background_primary']}，"
                f"纯净白卡片 {pal['background_card']} + 轻灰边框 {pal['border_subtle']} + 极淡柔和阴影，"
                f"文字深炭灰 {pal['text_primary']}），禁止使用深黑霓虹发光风格"
            )
            if rules:
                rules[0] = theme_rule
            else:
                rules = [theme_rule]
            cur_style["layout_rules"] = rules
            style_path.write_text(json.dumps(cur_style, ensure_ascii=False, indent=2), encoding="utf-8")

        if req.pronunciation_terms is not None:
            pdict_path = repo_root / "configs" / "pronunciation_dict.json"
            pdict_path.parent.mkdir(parents=True, exist_ok=True)
            pdict = _read_json_if_exists(pdict_path) or {}
            pdict["terms"] = {str(k).strip(): str(v).strip() for k, v in req.pronunciation_terms.items() if str(k).strip() and str(v).strip()}
            pdict_path.write_text(json.dumps(pdict, ensure_ascii=False, indent=2), encoding="utf-8")

        return await get_settings()

    def _build_preset_apply_request(preset: LLMPreset) -> UpdateSettingsRequest:
        raw_key = (preset.api_key or "").strip()
        raw_vis_key = (preset.visual_api_key or "").strip()
        return UpdateSettingsRequest(
            llm_base_url=preset.base_url.strip(),
            llm_default_model=preset.default_model.strip(),
            llm_auxiliary_model=(preset.auxiliary_model or "").strip(),
            llm_api_key=raw_key or None,
            llm_visual_base_url=(preset.visual_base_url or "").strip(),
            llm_visual_model=(preset.visual_model or "").strip(),
            llm_visual_api_key=raw_vis_key or None,
            clear_visual_api_key=not bool(raw_vis_key),
            llm_reasoning_effort=preset.reasoning_effort,
            llm_visual_reasoning_effort=preset.visual_reasoning_effort,
            llm_context_window=max(16384, min(2097152, int(preset.context_window))),
            llm_max_tokens=max(1024, min(262144, int(preset.max_tokens))),
            enable_vision_qa=preset.enable_vision_qa,
        )

    def _resolve_preset_fields(
        req: SaveLLMPresetRequest,
        existing: LLMPreset | None = None,
    ) -> LLMPreset:
        name = req.name.strip()
        base_url = req.base_url.strip()
        default_model = req.default_model.strip()
        if not name:
            raise HTTPException(status_code=400, detail="预设名称不能为空。")
        if not base_url:
            raise HTTPException(status_code=400, detail="主接口 Base URL 不能为空。")
        if not default_model:
            raise HTTPException(status_code=400, detail="纯文字写稿模型 ID 不能为空。")

        cur_cfg = load_app_config()
        if req.clear_api_key:
            resolved_api_key: str | None = None
        elif req.api_key is not None and req.api_key.strip():
            resolved_api_key = req.api_key.strip()
        elif req.inherit_current_api_key:
            resolved_api_key = cur_cfg.llm.resolve_api_key().strip() or (existing.api_key if existing else None)
        else:
            resolved_api_key = existing.api_key if existing else None

        if req.clear_visual_api_key:
            resolved_vis_key: str | None = None
        elif req.visual_api_key is not None and req.visual_api_key.strip():
            resolved_vis_key = req.visual_api_key.strip()
        elif req.inherit_current_visual_api_key:
            resolved_vis_key = cur_cfg.llm.resolve_visual_own_api_key().strip() or (
                existing.visual_api_key if existing else None
            )
        else:
            resolved_vis_key = existing.visual_api_key if existing else None

        clamped_ctx = max(16384, min(2097152, int(req.context_window)))
        derived_mt = (
            max(1024, min(262144, int(req.max_tokens)))
            if req.max_tokens is not None
            else (131072 if clamped_ctx >= 131072 else max(8192, clamped_ctx // 2))
        )
        now_iso = local_now_iso()
        return LLMPreset(
            id=existing.id if existing else new_llm_preset_id(),
            name=name,
            description=req.description.strip(),
            base_url=base_url,
            default_model=default_model,
            auxiliary_model=(req.auxiliary_model or "").strip() or None,
            api_key=resolved_api_key,
            visual_base_url=(req.visual_base_url or "").strip() or None,
            visual_model=(req.visual_model or "").strip() or None,
            visual_api_key=resolved_vis_key,
            reasoning_effort=req.reasoning_effort,
            visual_reasoning_effort=req.visual_reasoning_effort,
            context_window=clamped_ctx,
            max_tokens=derived_mt,
            enable_vision_qa=(
                req.enable_vision_qa
                if req.enable_vision_qa is not None
                else (existing.enable_vision_qa if existing else None)
            ),
            created_at=(existing.created_at if existing and existing.created_at else now_iso),
            updated_at=now_iso,
        )

    @app.get("/api/settings/llm-presets")
    async def list_llm_presets() -> dict[str, Any]:
        cfg = load_app_config()
        presets, recorded_active_id = load_llm_presets_store(repo_root)
        return {
            "presets": [p.to_public_dict() for p in presets],
            "active_preset_id": resolve_active_llm_preset_id(cfg.llm, presets, recorded_active_id),
        }

    @app.post("/api/settings/llm-presets")
    async def create_llm_preset(req: SaveLLMPresetRequest) -> dict[str, Any]:
        presets, recorded_active_id = load_llm_presets_store(repo_root)
        preset = _resolve_preset_fields(req, existing=None)
        presets.append(preset)
        next_active = preset.id if req.apply_immediately else recorded_active_id
        save_llm_presets_store(presets, active_preset_id=next_active, repo_root=repo_root)
        if req.apply_immediately:
            await update_settings(_build_preset_apply_request(preset))
        return {
            "preset": preset.to_public_dict(),
            "settings": await get_settings(),
        }

    @app.put("/api/settings/llm-presets/{preset_id}")
    async def update_llm_preset(preset_id: str, req: SaveLLMPresetRequest) -> dict[str, Any]:
        presets, recorded_active_id = load_llm_presets_store(repo_root)
        target_idx = next((idx for idx, item in enumerate(presets) if item.id == preset_id), -1)
        if target_idx < 0:
            raise HTTPException(status_code=404, detail=f"未找到 LLM 预设：{preset_id}")
        updated = _resolve_preset_fields(req, existing=presets[target_idx])
        presets[target_idx] = updated
        next_active = updated.id if req.apply_immediately else recorded_active_id
        save_llm_presets_store(presets, active_preset_id=next_active, repo_root=repo_root)
        if req.apply_immediately:
            await update_settings(_build_preset_apply_request(updated))
        return {
            "preset": updated.to_public_dict(),
            "settings": await get_settings(),
        }

    @app.delete("/api/settings/llm-presets/{preset_id}")
    async def delete_llm_preset(preset_id: str) -> dict[str, Any]:
        presets, recorded_active_id = load_llm_presets_store(repo_root)
        remaining = [item for item in presets if item.id != preset_id]
        if len(remaining) == len(presets):
            raise HTTPException(status_code=404, detail=f"未找到 LLM 预设：{preset_id}")
        next_active = None if recorded_active_id == preset_id else recorded_active_id
        save_llm_presets_store(remaining, active_preset_id=next_active, repo_root=repo_root)
        return {
            "deleted_id": preset_id,
            "settings": await get_settings(),
        }

    @app.post("/api/settings/llm-presets/{preset_id}/apply")
    async def apply_llm_preset(preset_id: str) -> dict[str, Any]:
        presets, _ = load_llm_presets_store(repo_root)
        preset = next((item for item in presets if item.id == preset_id), None)
        if preset is None:
            raise HTTPException(status_code=404, detail=f"未找到 LLM 预设：{preset_id}")
        save_llm_presets_store(presets, active_preset_id=preset.id, repo_root=repo_root)
        settings_payload = await update_settings(_build_preset_apply_request(preset))
        return {
            "applied_preset": preset.to_public_dict(),
            "used_preset_api_key": bool((preset.api_key or "").strip()),
            "used_preset_visual_api_key": bool((preset.visual_api_key or "").strip()),
            "settings": settings_payload,
        }

    # -------------------------------------------------------------------------
    # Runtime Health, Persistent Logs & Incidents
    # -------------------------------------------------------------------------
    @app.get("/api/health")
    async def get_runtime_health() -> dict[str, Any]:
        snap = jobs.flush_heartbeat()
        incidents = read_recent_incidents(limit=10)
        return {
            "status": "ok",
            "heartbeat": snap,
            "recent_incidents_count": len(incidents),
            "server_log_path": str(get_logs_dir() / "server.log"),
            "incidents_log_path": str(get_logs_dir() / "incidents.jsonl"),
        }

    @app.get("/api/logs/recent")
    async def get_recent_logs(lines: int = 120, incidents_limit: int = 30) -> dict[str, Any]:
        logs_dir = get_logs_dir()
        server_log = logs_dir / "server.log"
        return {
            "server_log_path": str(server_log),
            "incidents_log_path": str(logs_dir / "incidents.jsonl"),
            "server_lines": tail_file_lines(server_log, max_lines=max(10, min(500, lines))),
            "incidents": read_recent_incidents(limit=max(1, min(100, incidents_limit))),
        }

    # -------------------------------------------------------------------------
    # Jobs
    # -------------------------------------------------------------------------
    def _list_resumable_batches() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not proj_root.exists():
            return out
        for child in sorted(proj_root.iterdir()):
            if not child.is_dir() or not (child / "project_status.json").exists():
                continue
            bq = BatchQueueState.load(child)
            if not bq or bq.status == "COMPLETED":
                continue
            pid = bq.project_id or child.name
            if jobs.active_job_for(f"project:{pid}") is not None:
                continue
            rem_with_failed = bq.remaining_lessons(include_failed=True)
            if not rem_with_failed:
                continue
            plan_raw = _read_json_if_exists(child / "stage1_curriculum" / "curriculum_plan.json")
            course_title = (plan_raw or {}).get("course_title") or pid
            out.append(
                {
                    "project_id": pid,
                    "course_title": course_title,
                    "status": bq.status,
                    "total_count": len(bq.lesson_ids),
                    "completed_count": len(bq.completed_lessons),
                    "skipped_count": len(bq.skipped_lessons),
                    "failed_count": len(bq.failed_lessons),
                    "remaining_count": len(rem_with_failed),
                    "current_lesson_id": bq.current_lesson_id,
                    "halt_reason": bq.halt_reason,
                    "updated_at": bq.updated_at,
                }
            )
        return out

    @app.get("/api/jobs")
    async def list_jobs() -> dict[str, Any]:
        return {
            "jobs": jobs.list_recent(40),
            "active_jobs": [j.to_dict() for j in jobs.list_active()],
            "queued_jobs": [j.to_dict() for j in jobs.list_queued()],
            "resumable_batches": _list_resumable_batches(),
        }

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: str) -> dict[str, Any]:
        rec = jobs.get(job_id)
        if not rec:
            raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")
        return rec.to_dict()

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str) -> dict[str, Any]:
        rec = jobs.cancel(job_id)
        if not rec:
            raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")
        return rec.to_dict()

    # -------------------------------------------------------------------------
    # Projects & Multi-Source Basket (PDF + TXT/MD + Pasted Text)
    # -------------------------------------------------------------------------
    def _summarize_project(pdir: Path) -> dict[str, Any]:
        st = ProjectStatus.load(pdir)
        parsed = _read_json_if_exists(pdir / "source" / "parsed_pages.json") or {}
        plan_raw = _read_json_if_exists(pdir / "stage1_curriculum" / "curriculum_plan.json")
        cov_raw = _read_json_if_exists(pdir / "stage1_curriculum" / "coverage_report.json")

        lessons_summary: list[dict[str, Any]] = []
        delivered_count = 0
        course_title = st.project_id

        if plan_raw:
            plan = CurriculumPlan.model_validate(plan_raw)
            course_title = plan.course_title
            for mod_id, ch_id, les in plan.iter_lessons():
                ldir = pdir / "lessons" / les.lesson_id
                ls = LessonStatus.load_or_create(st.project_id, les.lesson_id, ldir) if (ldir / "lesson_status.json").exists() else None
                delivery_mp4 = ldir / "stage4_production" / "delivery" / "lesson.mp4"
                is_delivered = delivery_mp4.exists()
                if is_delivered:
                    delivered_count += 1
                prod_man = _read_json_if_exists(ldir / "stage4_production" / "delivery" / "production_manifest.json")
                lessons_summary.append(
                    {
                        "lesson_id": les.lesson_id,
                        "lesson_title": les.lesson_title,
                        "module_id": mod_id,
                        "chapter_id": ch_id,
                        "duration_minutes": les.duration_minutes,
                        "current_stage": ls.current_stage if ls else "pending",
                        "execution_mode": ls.execution_mode if ls else st.execution_mode,
                        "is_delivered": is_delivered,
                        "actual_duration_ms": (prod_man or {}).get("total_duration_ms"),
                    }
                )

        bq = BatchQueueState.load(pdir)
        return {
            "project_id": st.project_id,
            "course_title": course_title,
            "current_stage": st.current_stage,
            "execution_mode": st.execution_mode,
            "curriculum_approved": st.curriculum_approved,
            "approved_lessons": st.approved_lessons,
            "updated_at": st.updated_at,
            "total_pages": parsed.get("total_pages", 0),
            "source_files": parsed.get("source_files") or [{"filename": parsed.get("source_filename", st.source_pdf), "doc_type": "pdf", "page_count": parsed.get("total_pages", 0)}],
            "suspect_pages": parsed.get("suspect_pages", []),
            "lesson_count": len(lessons_summary),
            "delivered_count": delivered_count,
            "core_coverage": (cov_raw or {}).get("core", {}).get("coverage_rate"),
            "lessons": lessons_summary,
            "active_job": (jobs.active_job_for(f"project:{st.project_id}").to_dict() if jobs.active_job_for(f"project:{st.project_id}") else None),
            "active_lesson_jobs": [j.to_dict() for j in jobs.active_lesson_jobs_for_project(st.project_id)],
            "queued_jobs": [j.to_dict() for j in jobs.queued_jobs_for_project(st.project_id)],
            "batch_queue": bq.model_dump() if bq else None,
        }

    @app.get("/api/projects")
    async def list_projects() -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        if proj_root.exists():
            for child in sorted(proj_root.iterdir()):
                if child.is_dir() and (child / "project_status.json").exists():
                    try:
                        items.append(_summarize_project(child))
                    except Exception:
                        continue
        items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
        return {"projects": items}

    @app.post("/api/projects")
    async def create_project(
        project_id: str = Form(...),
        execution_mode: str = Form("semi_auto"),
        storyboard_mode: str | None = Form(None),
        file_specs_json: str = Form("[]"),
        pasted_texts_json: str = Form("[]"),
        overwrite: bool = Form(False),
        files: list[UploadFile] = File(default=[]),
    ) -> dict[str, Any]:
        pid = project_id.strip()
        if not _PROJECT_ID_RE.match(pid):
            raise HTTPException(status_code=400, detail="项目 ID 仅支持字母、数字、下划线、横杠与点号。")

        pdir = safe_resolve_under(proj_root, pid)
        if (pdir / "project_status.json").exists() and not overwrite:
            raise HTTPException(status_code=409, detail=f"项目 '{pid}' 已存在，请更换项目 ID 或勾选覆盖。")

        try:
            file_specs = json.loads(file_specs_json or "[]")
            pasted_texts = json.loads(pasted_texts_json or "[]")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"无效的素材参数 JSON：{exc}") from exc

        if not files and not pasted_texts:
            raise HTTPException(status_code=400, detail="请至少上传 1 份 PDF / TXT / MD 文件，或粘贴一段纯文本。")

        source_dir = pdir / "source"
        if overwrite and source_dir.exists():
            shutil.rmtree(source_dir, ignore_errors=True)
        source_dir.mkdir(parents=True, exist_ok=True)
        tmp_upload_dir = source_dir / "_uploads"
        tmp_upload_dir.mkdir(parents=True, exist_ok=True)

        staged_paths: list[Path] = []
        staged_rels: list[str] = []
        idx = 1

        try:
            for i, uf in enumerate(files):
                orig_name = Path(uf.filename or f"doc_{i + 1}.txt").name
                ext = Path(orig_name).suffix.lower()
                if ext not in SUPPORTED_SOURCE_EXTS:
                    raise HTTPException(
                        status_code=400,
                        detail=f"不支持的文件格式 '{orig_name}'，仅支持 PDF 与纯文本（.txt / .md）。",
                    )
                raw_saved = tmp_upload_dir / f"{i:02d}_{orig_name}"
                raw_saved.write_bytes(await uf.read())

                spec = file_specs[i] if i < len(file_specs) and isinstance(file_specs[i], dict) else {}
                s_page = spec.get("start_page")
                e_page = spec.get("end_page")

                dst_name = f"{idx:02d}_{orig_name}"
                dst_path = source_dir / dst_name
                if ext == ".pdf" and s_page and e_page:
                    slice_pdf_book(raw_saved, dst_path, int(s_page), int(e_page))
                else:
                    shutil.copy2(raw_saved, dst_path)
                staged_paths.append(dst_path)
                staged_rels.append(f"source/{dst_name}")
                idx += 1

            for j, item in enumerate(pasted_texts):
                content = str((item or {}).get("content", "")).strip()
                if not content:
                    continue
                raw_title = str((item or {}).get("title", "")).strip() or f"pasted_note_{j + 1}"
                safe_stem = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff_\-]", "_", raw_title)[:48] or f"note_{j + 1}"
                dst_name = f"{idx:02d}_{safe_stem}.md"
                dst_path = source_dir / dst_name
                dst_path.write_text(content, encoding="utf-8")
                staged_paths.append(dst_path)
                staged_rels.append(f"source/{dst_name}")
                idx += 1
        finally:
            shutil.rmtree(tmp_upload_dir, ignore_errors=True)

        if not staged_paths:
            raise HTTPException(status_code=400, detail="没有有效的非空资料内容。")

        # Store ONLY explicit project-level overrides in projects/<id>/config.yaml so global Web Settings
        # (LLM, TTS/ASR, subtitles, Vision QA, concurrency) always propagate cleanly without shadowing!
        global_cfg = load_app_config()
        eff_sb_mode = (
            storyboard_mode
            if storyboard_mode in ("fast", "pro")
            else global_cfg.pipeline.storyboard_mode
        )
        proj_cfg_file = pdir / "config.yaml"
        proj_cfg_file.write_text(
            yaml.safe_dump({"pipeline": {"storyboard_mode": eff_sb_mode}}, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

        parsed = await asyncio.to_thread(parse_source_documents, staged_paths, cache_dir=source_dir / "parsed_docs")
        parsed_out = source_dir / "parsed_pages.json"
        parsed_out.write_text(parsed.model_dump_json(indent=2), encoding="utf-8")

        a0_hash = compute_inputs_hash(staged_paths)
        status = ProjectStatus(
            project_id=pid,
            source_pdf=staged_rels[0],
            source_files=staged_rels,
            execution_mode=execution_mode if execution_mode in ("auto", "semi_auto") else "semi_auto",
            current_stage="initialized",
            steps={
                "A0_parse_pdf": StepRecord(
                    task_id="A0_parse_pdf",
                    status=TaskStatus.SUCCESS,
                    input_hash=a0_hash,
                    input_files=[str(p) for p in staged_paths],
                    output_files=[str(parsed_out)],
                    start_time=local_now_iso(),
                    end_time=local_now_iso(),
                )
            },
        )
        status.save(pdir)
        return {"status": "ok", "project": _summarize_project(pdir)}

    @app.post("/api/projects/{project_id}/sources")
    async def append_sources_api(
        project_id: str,
        file_specs_json: str = Form("[]"),
        pasted_texts_json: str = Form("[]"),
        files: list[UploadFile] = File(default=[]),
    ) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        try:
            file_specs = json.loads(file_specs_json or "[]")
            pasted_texts = json.loads(pasted_texts_json or "[]")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"无效的素材参数 JSON：{exc}") from exc

        if not files and not pasted_texts:
            raise HTTPException(status_code=400, detail="请至少上传 1 份 PDF / TXT / MD 文件，或粘贴一段纯文本。")

        source_dir = pdir / "source"
        tmp_upload_dir = source_dir / "_append_uploads"
        tmp_upload_dir.mkdir(parents=True, exist_ok=True)
        input_specs: list[tuple[Path, int | None, int | None]] = []

        try:
            for i, uf in enumerate(files):
                orig_name = Path(uf.filename or f"doc_{i + 1}.txt").name
                ext = Path(orig_name).suffix.lower()
                if ext not in SUPPORTED_SOURCE_EXTS:
                    raise HTTPException(
                        status_code=400,
                        detail=f"不支持的文件格式 '{orig_name}'，仅支持 PDF 与纯文本（.txt / .md）。",
                    )
                raw_saved = tmp_upload_dir / orig_name
                if raw_saved.exists():
                    raw_saved = tmp_upload_dir / f"{i:02d}_{orig_name}"
                raw_saved.write_bytes(await uf.read())
                spec = file_specs[i] if i < len(file_specs) and isinstance(file_specs[i], dict) else {}
                s_page = int(spec["start_page"]) if spec.get("start_page") else None
                e_page = int(spec["end_page"]) if spec.get("end_page") else None
                input_specs.append((raw_saved, s_page, e_page))

            for j, item in enumerate(pasted_texts):
                content = str((item or {}).get("content", "")).strip()
                if not content:
                    continue
                raw_title = str((item or {}).get("title", "")).strip() or f"pasted_note_{j + 1}"
                safe_stem = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff_\-]", "_", raw_title)[:48] or f"note_{j + 1}"
                raw_saved = tmp_upload_dir / f"{safe_stem}.md"
                raw_saved.write_text(content, encoding="utf-8")
                input_specs.append((raw_saved, None, None))

            if not input_specs:
                raise HTTPException(status_code=400, detail="没有有效的非空资料内容。")

            parsed, new_rels = await asyncio.to_thread(append_project_sources, pdir, input_specs)
        finally:
            shutil.rmtree(tmp_upload_dir, ignore_errors=True)

        return {
            "status": "ok",
            "added_files": new_rels,
            "total_source_files": len(parsed.source_files),
            "total_pages": parsed.total_pages,
            "project": _summarize_project(pdir),
        }

    @app.delete("/api/projects/{project_id}")
    async def delete_project(project_id: str) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        running = jobs.active_jobs_for_project(project_id) + jobs.queued_jobs_for_project(project_id)
        if running:
            titles = "、".join(r.title for r in running[:3])
            raise HTTPException(
                status_code=409,
                detail=f"项目 '{project_id}' 当前有正在运行或排队中的任务（{titles}），请先取消任务后再删除。",
            )
        shutil.rmtree(pdir)
        return {"status": "ok", "deleted_project_id": project_id}

    @app.get("/api/projects/{project_id}")
    async def get_project_detail(project_id: str) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        st = ProjectStatus.load(pdir)
        summary = _summarize_project(pdir)
        s1_dir = pdir / "stage1_curriculum"
        chapters_dir = s1_dir / "chapters"
        parsed = _read_json_if_exists(pdir / "source" / "parsed_pages.json") or {}
        book_structure = _read_json_if_exists(s1_dir / "book_structure.json")

        chapter_progress: list[dict[str, Any]] = []
        if book_structure and isinstance(book_structure.get("chapters"), list):
            for ch in book_structure["chapters"]:
                cid = str(ch.get("chapter_id", ""))
                step_rec = st.steps.get(f"A2_extract_{cid}")
                ch_data = _read_json_if_exists(chapters_dir / f"{cid}_knowledge.json")
                kp_list = (ch_data or {}).get("knowledge_points") or []
                step_status = step_rec.status.value if step_rec else ("SUCCESS" if ch_data else "PENDING")
                chapter_progress.append(
                    {
                        "chapter_id": cid,
                        "title": ch.get("title", cid),
                        "start_pdf_page": ch.get("start_pdf_page"),
                        "end_pdf_page": ch.get("end_pdf_page"),
                        "status": step_status,
                        "kp_count": len(kp_list),
                        "error_message": step_rec.error_message if step_rec else "",
                    }
                )

        latest = jobs.latest_job_for(f"project:{project_id}")
        bq = BatchQueueState.load(pdir)
        audit_summary = summarize_project_audit(pdir, recent_limit=20)
        step_models = _build_resolved_step_models(load_app_config(project_dir=pdir))
        return {
            **summary,
            "steps": {k: v.model_dump() for k, v in st.steps.items()},
            "step_models": step_models,
            "unresolved_issues": st.unresolved_issues,
            "book_structure": book_structure,
            "chapter_progress": chapter_progress,
            "latest_job": latest.to_dict() if latest else None,
            "batch_queue": bq.model_dump() if bq else None,
            "audit_summary": audit_summary,
            "toc": parsed.get("toc", []),
            "curriculum_plan": _read_json_if_exists(s1_dir / "curriculum_plan.json"),
            "coverage_report": _read_json_if_exists(s1_dir / "coverage_report.json"),
            "curriculum_audit": _read_json_if_exists(s1_dir / "curriculum_audit.json"),
            "knowledge_master": _read_json_if_exists(s1_dir / "knowledge_master.json"),
            "dependency_graph": _read_json_if_exists(s1_dir / "knowledge_dependency.json"),
        }

    @app.get("/api/projects/{project_id}/audit")
    async def get_project_audit(project_id: str, recent_limit: int = 50) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        write_project_usage_summary(pdir)
        summary = summarize_project_audit(pdir, recent_limit=max(1, min(200, recent_limit)))
        summary["stage1"] = build_stage1_usage_report(pdir)
        return summary

    @app.get("/api/projects/{project_id}/lessons/{lesson_id}/audit")
    async def get_lesson_audit(project_id: str, lesson_id: str) -> dict[str, Any]:
        pdir, _ = _lesson_dir(project_id, lesson_id)
        return write_lesson_usage_report(pdir, lesson_id)

    @app.get("/api/projects/{project_id}/export")
    async def get_project_export_manifest(project_id: str) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        manifest_path = pdir / "production" / "production_export.json"
        if not manifest_path.exists():
            return {"exported": False, "export_dir": str((pdir / "production").resolve()), "manifest": None}
        return {
            "exported": True,
            "export_dir": str((pdir / "production").resolve()),
            "manifest": json.loads(manifest_path.read_text(encoding="utf-8")),
        }

    @app.post("/api/projects/{project_id}/export")
    async def api_export_project_production(
        project_id: str,
        include_srt: bool = False,
    ) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        manifest = await asyncio.to_thread(
            export_project_production,
            pdir,
            include_srt=include_srt,
            clean_stale=True,
        )
        return manifest

    @app.post("/api/projects/{project_id}/production/open-folder")
    async def api_open_production_folder(project_id: str) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        prod_dir = pdir / "production"
        prod_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(prod_dir))  # type: ignore[attr-defined]
        return {"status": "ok", "path": str(prod_dir.resolve())}

    @app.get("/api/projects/{project_id}/batch-queue")
    async def get_project_batch_queue(project_id: str) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        bq = BatchQueueState.load(pdir)
        return {"project_id": project_id, "batch_queue": bq.model_dump() if bq else None}

    @app.post("/api/projects/{project_id}/batch-queue/resume")
    async def resume_project_batch_queue(project_id: str, retry_failed: bool = True) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        bq = BatchQueueState.load(pdir)
        if not bq:
            raise HTTPException(status_code=404, detail="该项目暂无持久化的批量生产队列。")
        rem = bq.remaining_lessons(include_failed=retry_failed)
        if not rem:
            raise HTTPException(status_code=400, detail="队列中已无待继续或失败待重试的课时。")
        bq.status = "RUNNING"
        bq.auto_resume = True
        bq.clean_shutdown = False
        bq.halt_reason = ""
        bq.crash_restart_count = 0
        bq.save(pdir)

        async def _worker(job: JobRecord) -> dict[str, Any]:
            job.log(
                f"▶ 恢复批量生产队列：剩余 {len(rem)} 节课（{'含失败重试' if retry_failed else '跳过失败课'}）",
                stage="project_auto",
                progress=5,
            )
            return await _run_project_lessons_auto(
                project_id=project_id,
                pdir=pdir,
                lesson_ids=rem,
                force=bq.force,
                storyboard_mode_override=bq.storyboard_mode,
                job=job,
                progress_start=8,
                existing_queue=bq,
            )

        try:
            rec = jobs.submit(
                f"project:{project_id}",
                f"{project_id} · 恢复批量出片 ({len(rem)} 课)",
                _worker,
                kind="batch",
                priority=0,
                queue_if_busy=False,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return rec.to_dict()

    @app.post("/api/projects/{project_id}/batch-queue/clear")
    async def clear_project_batch_queue(project_id: str) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        qpath = BatchQueueState.path_for(pdir)
        if qpath.exists():
            qpath.unlink(missing_ok=True)
        return {"status": "ok", "project_id": project_id}

    @app.get("/api/projects/{project_id}/pages")
    async def get_project_page(project_id: str, page: int = 1) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        parsed = _read_json_if_exists(pdir / "source" / "parsed_pages.json")
        if not parsed:
            raise HTTPException(status_code=404, detail="尚未生成文档解析产物 parsed_pages.json。")
        pages = parsed.get("pages") or []
        total = int(parsed.get("total_pages") or len(pages))
        if total == 0:
            return {"total_pages": 0, "page": None}
        clamped = max(1, min(total, page))
        matched = next((p for p in pages if p.get("pdf_page") == clamped), pages[clamped - 1])
        return {"total_pages": total, "page": matched}

    @app.get("/api/projects/{project_id}/chapters/{chapter_id}/knowledge")
    async def get_chapter_knowledge(project_id: str, chapter_id: str) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        if not re.match(r"^[A-Za-z0-9_\-]+$", chapter_id):
            raise HTTPException(status_code=400, detail=f"无效的章节 ID：{chapter_id}")
        ch_file = safe_resolve_under(pdir / "stage1_curriculum" / "chapters", f"{chapter_id}_knowledge.json")
        if not ch_file.exists():
            raise HTTPException(status_code=404, detail=f"章节 {chapter_id} 尚未完成知识点提取。")
        return json.loads(ch_file.read_text(encoding="utf-8"))

    # -------------------------------------------------------------------------
    # Stage 1: Project Mode Switch, Run (+ Full-Auto Pipeline), Manual Edit & Approval Gate
    # -------------------------------------------------------------------------
    @app.post("/api/projects/{project_id}/mode")
    async def api_update_project_mode(project_id: str, req: UpdateProjectModeRequest) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        st = ProjectStatus.load(pdir)
        if req.execution_mode is not None:
            st.execution_mode = req.execution_mode
        st.save(pdir)

        if req.storyboard_mode is not None:
            proj_cfg_file = pdir / "config.yaml"
            cfg_dict = (
                yaml.safe_load(proj_cfg_file.read_text(encoding="utf-8")) or {}
                if proj_cfg_file.exists()
                else {}
            )
            cfg_dict.setdefault("pipeline", {})["storyboard_mode"] = req.storyboard_mode
            proj_cfg_file.write_text(yaml.safe_dump(cfg_dict, allow_unicode=True, sort_keys=False), encoding="utf-8")

        if req.apply_to_lessons and (req.execution_mode is not None or req.storyboard_mode is not None):
            lessons_root = pdir / "lessons"
            if lessons_root.exists():
                for child in lessons_root.iterdir():
                    if child.is_dir() and (child / "lesson_status.json").exists():
                        try:
                            ls = LessonStatus.load_or_create(project_id, child.name, child)
                            if req.execution_mode is not None:
                                ls.execution_mode = req.execution_mode
                            if req.storyboard_mode is not None:
                                ls.storyboard_mode = req.storyboard_mode
                            ls.save(child)
                        except Exception:
                            continue

        return {
            "status": "ok",
            "execution_mode": st.execution_mode,
            "project": _summarize_project(pdir),
        }

    async def _run_project_lessons_auto(
        *,
        project_id: str,
        pdir: Path,
        lesson_ids: list[str],
        force: bool,
        storyboard_mode_override: str | None,
        job: JobRecord,
        progress_start: int = 10,
        existing_queue: BatchQueueState | None = None,
    ) -> dict[str, Any]:
        """Sequentially run Stage 2 -> 3 -> 4 for target lessons with persistent queue & per-lesson failure isolation."""
        cfg = load_app_config(project_dir=pdir)
        llm = _build_llm_client(pdir, cfg)
        media = _build_media_runtime(cfg)
        sb_mode = storyboard_mode_override or cfg.pipeline.storyboard_mode
        delivered: list[str] = []
        skipped_delivered: list[str] = []
        failed_map: dict[str, str] = {}
        total = max(1, len(lesson_ids))
        span = max(1, 100 - progress_start)

        job.kind = "batch"
        bq = existing_queue or BatchQueueState(
            project_id=project_id,
            status="RUNNING",
            storyboard_mode=sb_mode,
            force=force,
            lesson_ids=list(lesson_ids),
            auto_resume=True,
        )
        bq.status = "RUNNING"
        bq.auto_resume = True
        bq.clean_shutdown = False
        bq.halt_reason = ""
        bq.save(pdir)

        try:
            for idx, lid in enumerate(lesson_ids, start=1):
                ldir = safe_resolve_under(pdir / "lessons", lid)
                ldir.mkdir(parents=True, exist_ok=True)
                base_p = progress_start + int(((idx - 1) / total) * span)
                per_lesson = max(1, int(span / total))

                # L3 Pre-check: ensure local disk has >= 2.0 GB free before producing a new lesson
                disk_ok, free_gb = check_min_disk_space_gb(pdir, min_free_gb=2.0)
                if not disk_ok:
                    reason = f"本地磁盘剩余空间不足（仅剩 {free_gb:.2f} GB < 2.0 GB），已自动熔断暂停批量队列。"
                    bq.status = "HALTED"
                    bq.auto_resume = False
                    bq.clean_shutdown = False
                    bq.halt_reason = reason
                    bq.save(pdir)
                    record_incident("disk_space_low", reason, severity="critical", project_id=project_id, lesson_id=lid)
                    job.log(f"⛔ {reason}", stage="project_auto", progress=base_p)
                    raise RuntimeError(reason)

                # Check if user switched project back to semi_auto before starting next lesson
                if ProjectStatus.load(pdir).execution_mode == "semi_auto":
                    bq.status = "PAUSED"
                    bq.auto_resume = False
                    bq.clean_shutdown = False
                    bq.current_lesson_id = None
                    bq.save(pdir)
                    job.log(
                        f"⏸ 已切换为半自动步进，在 {lid} 开始前暂停（已完成 {len(delivered)} 节新出片）",
                        stage="project_auto",
                        progress=base_p,
                    )
                    return {
                        "paused_for_review": True,
                        "delivered_lessons": delivered,
                        "skipped_lessons": skipped_delivered,
                        "failed_lessons": failed_map,
                        "stopped_before": lid,
                        "message": f"已按切换后的半自动模式暂停（已完成 {len(delivered)} 节新出片，待续课时：{lid}）。",
                    }

                await jobs.acquire_batch_lesson(job, project_id, lid)
                try:
                    video_file = ldir / "stage4_production" / "delivery" / "lesson.mp4"
                    if not force and video_file.exists():
                        skipped_delivered.append(lid)
                        bq.mark_lesson_skipped(lid)
                        bq.save(pdir)
                        job.log(f"[{idx}/{total}] {lid} 已有成片，自动跳过", stage="project_auto", progress=min(99, base_p + per_lesson))
                        continue

                    bq.mark_lesson_started(lid)
                    bq.save(pdir)

                    # Reload live config per lesson (LLM calls also hot-reload per request via config_loader)
                    cfg = load_app_config(project_dir=pdir)
                    media.tts_config = cfg.tts
                    media.asr_config = cfg.asr
                    media.llm_config = cfg.llm

                    ls = LessonStatus.load_or_create(project_id, lid, ldir)
                    ls.execution_mode = "auto"
                    ls.storyboard_mode = sb_mode
                    ls.save(ldir)

                    # Stage 2
                    has_s2 = (ldir / "stage2_script" / "script_final.json").exists()
                    if force or not has_s2:
                        job.log(f"[{idx}/{total}] {lid} · Stage 2 讲稿与双审...", stage="stage2", progress=base_p)
                        await run_stage2_script(
                            pdir,
                            lid,
                            cfg,
                            llm,
                            force=force,
                            on_progress=lambda msg, pct=None, _lid=lid, _i=idx: job.log(f"[{_i}/{total}] {_lid} {msg}", stage="stage2"),
                        )
                    ls = LessonStatus.load_or_create(project_id, lid, ldir)
                    if ProjectStatus.load(pdir).execution_mode == "semi_auto" or ls.execution_mode == "semi_auto":
                        bq.status = "PAUSED"
                        bq.auto_resume = False
                        bq.clean_shutdown = False
                        bq.current_lesson_id = None
                        bq.save(pdir)
                        job.log(f"⏸ 已切换为半自动步进，在 {lid} Stage 2 完成后暂停等待审校", stage="stage2")
                        return {
                            "paused_for_review": True,
                            "delivered_lessons": delivered,
                            "failed_lessons": failed_map,
                            "paused_lesson": lid,
                            "paused_stage": "stage2",
                            "message": f"已切换为半自动模式：{lid} Stage 2 讲稿完成，暂停等待审校。",
                        }
                    if "stage2" not in ls.approved_stages:
                        ls.approved_stages.append("stage2")
                        ls.save(ldir)

                    # Reload live config before Stage 3 so TTS/ASR/pipeline changes take effect mid-lesson
                    cfg = load_app_config(project_dir=pdir)
                    media.tts_config = cfg.tts
                    media.asr_config = cfg.asr
                    media.llm_config = cfg.llm

                    # Stage 3 (Full-auto passes accept_audio_review=True so minor English ASR mismatches never halt)
                    job.log(
                        f"[{idx}/{total}] {lid} · Stage 3 配音对齐与 {sb_mode.upper()} 分镜...",
                        stage="stage3",
                        progress=min(99, base_p + int(per_lesson * 0.35)),
                    )
                    await run_stage3_audio_and_storyboard(
                        pdir,
                        lid,
                        cfg,
                        llm,
                        media,
                        mode_override=sb_mode,
                        accept_audio_review=True,
                        force=force,
                        on_progress=lambda msg, pct=None, _lid=lid, _i=idx: job.log(f"[{_i}/{total}] {_lid} {msg}", stage="stage3"),
                    )
                    ls = LessonStatus.load_or_create(project_id, lid, ldir)
                    if ProjectStatus.load(pdir).execution_mode == "semi_auto" or ls.execution_mode == "semi_auto":
                        bq.status = "PAUSED"
                        bq.auto_resume = False
                        bq.clean_shutdown = False
                        bq.current_lesson_id = None
                        bq.save(pdir)
                        job.log(f"⏸ 已切换为半自动步进，在 {lid} Stage 3 完成后暂停等待审校", stage="stage3")
                        return {
                            "paused_for_review": True,
                            "delivered_lessons": delivered,
                            "failed_lessons": failed_map,
                            "paused_lesson": lid,
                            "paused_stage": "stage3",
                            "message": f"已切换为半自动模式：{lid} Stage 3 配音与分镜完成，暂停等待审校。",
                        }
                    if "stage3" not in ls.approved_stages:
                        ls.approved_stages.append("stage3")
                        ls.save(ldir)

                    # Reload live config before Stage 4 so concurrency/template/vision QA changes take effect mid-lesson
                    cfg = load_app_config(project_dir=pdir)
                    media.llm_config = cfg.llm

                    # Stage 4
                    job.log(
                        f"[{idx}/{total}] {lid} · Stage 4 渲染资产与合成 MP4...",
                        stage="stage4",
                        progress=min(99, base_p + int(per_lesson * 0.70)),
                    )
                    await run_stage4_production(
                        pdir,
                        lid,
                        cfg,
                        llm,
                        media,
                        force=force,
                        on_progress=lambda msg, pct=None, _lid=lid, _i=idx: job.log(f"[{_i}/{total}] {_lid} {msg}", stage="stage4"),
                    )
                    delivered.append(lid)
                    bq.mark_lesson_completed(lid)
                    bq.save(pdir)
                    job.log(
                        f"✓ [{idx}/{total}] {lid} 全自动出片完成！",
                        stage="stage4",
                        progress=min(99, base_p + per_lesson),
                    )
                except asyncio.CancelledError:
                    raise
                except FatalLLMAuthError as auth_exc:
                    bq.status = "HALTED"
                    bq.auto_resume = False
                    bq.clean_shutdown = False
                    bq.halt_reason = str(auth_exc)
                    bq.save(pdir)
                    raise
                except MediaEnvironmentError as env_exc:
                    missing_desc = ", ".join(env_exc.missing_components) or "runtime"
                    reason = (
                        f"课时 {lid} 运行环境体检未通过（缺失组件：{missing_desc}），"
                        f"已自动早停暂停批量队列以防后续课时消耗 LLM Token。\n{env_exc}"
                    )
                    bq.status = "HALTED"
                    bq.auto_resume = False
                    bq.clean_shutdown = False
                    bq.halt_reason = reason
                    bq.current_lesson_id = lid
                    bq.save(pdir)
                    record_incident(
                        "media_env_missing",
                        reason,
                        severity="critical",
                        project_id=project_id,
                        lesson_id=lid,
                        details={
                            "stage": env_exc.stage,
                            "missing_components": env_exc.missing_components,
                            "error": str(env_exc)[:600],
                        },
                    )
                    job.log(f"⛔ {reason}", stage="project_auto", progress=base_p)
                    raise
                except QuotaWaitExhaustedError as q_exc:
                    bq.status = "PAUSED"
                    bq.auto_resume = True
                    bq.clean_shutdown = False
                    bq.halt_reason = str(q_exc)
                    bq.save(pdir)
                    raise
                except Exception as lesson_exc:
                    if is_cuda_oom_or_gpu_fatal_error(lesson_exc):
                        # System-level GPU/CUDA circuit breaker: halt queue immediately instead of
                        # isolating lesson-by-lesson and burning LLM tokens on all remaining lessons.
                        try_release_gpu_memory()
                        first_line = (str(lesson_exc).splitlines()[0] if str(lesson_exc) else "").strip()[:180]
                        reason = (
                            f"课时 {lid} 触发本地 GPU / CUDA 严重异常（{type(lesson_exc).__name__}: {first_line}），"
                            "已自动熔断暂停批量队列以防后续课时继续空转消耗 LLM Token。"
                            "建议重启 d2l ui 释放显存，或在「设置」中将 TTS/ASR 切换为线上服务后继续断点生产。"
                        )
                        bq.status = "HALTED"
                        bq.auto_resume = False
                        bq.clean_shutdown = False
                        bq.halt_reason = reason
                        bq.current_lesson_id = lid
                        bq.save(pdir)
                        record_incident(
                            "gpu_cuda_oom",
                            reason,
                            severity="critical",
                            project_id=project_id,
                            lesson_id=lid,
                            details={"error_type": type(lesson_exc).__name__, "error": str(lesson_exc)[:400]},
                        )
                        job.log(f"⛔ {reason}", stage="project_auto", progress=base_p)
                        raise RuntimeError(reason) from lesson_exc

                    # L1 Per-lesson failure isolation: record failure & keep producing remaining lessons!
                    err_txt = f"{type(lesson_exc).__name__}: {lesson_exc}"
                    failed_map[lid] = err_txt
                    bq.mark_lesson_failed(lid, err_txt)
                    bq.save(pdir)
                    record_incident(
                        "lesson_failed",
                        f"批量生产课时 {lid} 失败（已隔离并继续下一课）：{err_txt}",
                        severity="error",
                        project_id=project_id,
                        lesson_id=lid,
                    )
                    job.log(
                        f"⚠ [{idx}/{total}] {lid} 生产失败（已记录失败原因并自动跳过继续下一课）：{err_txt[:160]}",
                        stage="project_auto",
                        progress=min(99, base_p + per_lesson),
                    )
                    # For single-lesson batch, surface the failure directly so caller sees it immediately
                    if len(lesson_ids) == 1:
                        bq.status = "COMPLETED_WITH_ERRORS"
                        bq.auto_resume = False
                        bq.clean_shutdown = False
                        bq.save(pdir)
                        raise
                    continue
                finally:
                    jobs.release_batch_lesson(job, project_id, lid)
        except asyncio.CancelledError:
            if job.cancel_requested_by_user:
                bq.status = "PAUSED"
                bq.auto_resume = False
                bq.clean_shutdown = False
                bq.current_lesson_id = None
            else:
                bq.status = "RUNNING"
                bq.auto_resume = True
                bq.clean_shutdown = True
            bq.save(pdir)
            raise
        finally:
            await media.close()

        bq.status = "COMPLETED_WITH_ERRORS" if (failed_map or bq.failed_lessons) else "COMPLETED"
        bq.auto_resume = False
        bq.clean_shutdown = False
        bq.current_lesson_id = None
        bq.save(pdir)

        fail_note = f"，失败隔离 {len(failed_map)} 节（可一键重试）" if failed_map else ""
        job.log(
            f"✓ 项目全自动批量出片完成：新交付 {len(delivered)} 节，跳过已有成片 {len(skipped_delivered)} 节{fail_note}",
            stage="project_auto",
            progress=100,
        )
        return {
            "paused_for_review": False,
            "delivered_lessons": delivered,
            "skipped_lessons": skipped_delivered,
            "failed_lessons": failed_map,
            "message": f"全自动出片完成！共新交付 {len(delivered)} 节课（跳过已有成片 {len(skipped_delivered)} 节{fail_note}）。",
        }

    @app.post("/api/projects/{project_id}/stage1/run")
    async def api_run_stage1(project_id: str, req: RunStage1Request) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        if req.auto_produce is not None:
            st_pre = ProjectStatus.load(pdir)
            st_pre.execution_mode = "auto" if req.auto_produce else "semi_auto"
            st_pre.save(pdir)

        async def _worker(job: JobRecord) -> dict[str, Any]:
            cfg = load_app_config(project_dir=pdir)
            llm = _build_llm_client(pdir, cfg)
            ch_filter = set(req.chapters) if req.chapters else None
            job.log("正在执行 Stage 1（文档结构识别 → 逐章知识点提取 → 课程规划与审计）...", stage="stage1", progress=5)

            def _on_stage1_progress(msg: str) -> None:
                pct = _stage1_progress_from_message(msg, job.progress)
                job.log(msg, stage="stage1", progress=pct)

            plan, cov, audit = await run_stage1_curriculum(
                pdir,
                cfg,
                llm,
                chapter_filter=ch_filter,
                force=req.force,
                incremental=req.incremental,
                on_progress=_on_stage1_progress,
            )
            all_lids = [les.lesson_id for _, _, les in plan.iter_lessons()]
            live_st = ProjectStatus.load(pdir)
            if live_st.execution_mode == "auto":
                live_st.curriculum_approved = True
                live_st.approved_lessons = all_lids
                live_st.current_stage = "curriculum_approved"
                live_st.save(pdir)
                job.log(
                    f"⚡ 全自动模式：Stage 1 规划完成（共 {len(all_lids)} 课，Core 覆盖率 {cov.core.coverage_rate * 100:.0f}%），已自动放行大纲，立即开始逐课全自动出片...",
                    stage="project_auto",
                    progress=20,
                )
                prod_res = await _run_project_lessons_auto(
                    project_id=project_id,
                    pdir=pdir,
                    lesson_ids=all_lids,
                    force=req.force,
                    storyboard_mode_override=None,
                    job=job,
                    progress_start=22,
                )
                return {
                    "course_title": plan.course_title,
                    "lesson_count": len(all_lids),
                    "core_coverage": cov.core.coverage_rate,
                    "verdict": str(audit.verdict),
                    **prod_res,
                }

            blocking_cnt = len(audit.blocking_issues)
            issue_cnt = len(audit.issues)
            if audit.is_passed:
                done_msg = f"半自动模式：Stage 1 课程大纲规划与 A4 审计通过（共 {len(all_lids)} 课），暂停等待人工审校与放行。"
            else:
                done_msg = (
                    f"半自动模式：Stage 1 规划与 A4 审计完成（共 {len(all_lids)} 课，发现 {blocking_cnt} 条阻断项 / {issue_cnt} 条建议），"
                    "已暂停等待你决定直接放行或按建议修订。"
                )
            job.progress = 100
            return {
                "course_title": plan.course_title,
                "lesson_count": len(all_lids),
                "core_coverage": cov.core.coverage_rate,
                "verdict": str(audit.verdict),
                "paused_for_review": True,
                "message": done_msg,
            }

        try:
            st_now = ProjectStatus.load(pdir)
            title = f"{project_id} · 全自动规划与出片" if st_now.execution_mode == "auto" else f"{project_id} · Stage 1 课程规划"
            rec = jobs.submit(f"project:{project_id}", title, _worker, kind="stage1", priority=0, queue_if_busy=False)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return rec.to_dict()

    @app.post("/api/projects/{project_id}/produce")
    async def api_produce_project(project_id: str, req: ProduceProjectRequest) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        plan_path = pdir / "stage1_curriculum" / "curriculum_plan.json"
        if not plan_path.exists():
            raise HTTPException(status_code=422, detail="尚未生成课程大纲，请先运行 Stage 1 规划。")
        plan = CurriculumPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
        all_ids = [item.lesson_id for _, _, item in plan.iter_lessons()]
        valid_set = set(all_ids)
        target_ids = [lid for lid in req.lessons if lid in valid_set] if req.lessons else all_ids
        if not target_ids:
            raise HTTPException(status_code=400, detail="请至少选择 1 节有效课时进行全自动出片。")

        st = ProjectStatus.load(pdir)
        st.execution_mode = "auto"
        st.curriculum_approved = True
        merged_approved = list(dict.fromkeys([*(st.approved_lessons or []), *target_ids]))
        st.approved_lessons = merged_approved
        st.current_stage = "curriculum_approved"
        st.save(pdir)

        async def _worker(job: JobRecord) -> dict[str, Any]:
            job.log(f"⚡ 启动全自动批量出片：共 {len(target_ids)} 节课（{', '.join(target_ids[:5])}{'...' if len(target_ids) > 5 else ''}）", stage="project_auto", progress=5)
            return await _run_project_lessons_auto(
                project_id=project_id,
                pdir=pdir,
                lesson_ids=target_ids,
                force=req.force,
                storyboard_mode_override=req.storyboard_mode,
                job=job,
                progress_start=8,
            )

        try:
            rec = jobs.submit(
                f"project:{project_id}",
                f"{project_id} · 全自动出片 ({len(target_ids)} 课)",
                _worker,
                kind="batch",
                priority=0,
                queue_if_busy=False,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return rec.to_dict()

    @app.put("/api/projects/{project_id}/curriculum")
    async def api_save_curriculum(project_id: str, req: UpdateCurriculumRequest) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        s1_dir = pdir / "stage1_curriculum"
        try:
            plan = CurriculumPlan.model_validate(req.curriculum_plan)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"课程规划格式不合法：{exc}") from exc

        master_path = s1_dir / "knowledge_master.json"
        dep_path = s1_dir / "knowledge_dependency.json"
        if master_path.exists():
            master = KnowledgeMaster.model_validate_json(master_path.read_text(encoding="utf-8"))
            dep = (
                KnowledgeDependencyGraph.model_validate_json(dep_path.read_text(encoding="utf-8"))
                if dep_path.exists()
                else KnowledgeDependencyGraph()
            )
            cov, errs = compute_and_validate_curriculum(master, dep, plan)
            (s1_dir / "coverage_report.json").write_text(cov.model_dump_json(indent=2), encoding="utf-8")
            (s1_dir / "curriculum_outline.md").write_text(render_curriculum_outline_md(plan, cov), encoding="utf-8")
        else:
            cov, errs = None, []

        (s1_dir / "curriculum_plan.json").write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        return {
            "status": "ok",
            "warnings": errs,
            "coverage_report": cov.model_dump() if cov else None,
        }

    @app.post("/api/projects/{project_id}/approve")
    async def api_approve_curriculum(project_id: str, req: ApproveCurriculumRequest) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        plan_path = pdir / "stage1_curriculum" / "curriculum_plan.json"
        if not plan_path.exists():
            raise HTTPException(status_code=422, detail="尚未生成 curriculum_plan.json，请先运行 Stage 1。")
        plan = CurriculumPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
        valid_ids = {item.lesson_id for _, _, item in plan.iter_lessons()}
        unknown = [lid for lid in req.lessons if lid not in valid_ids]
        if unknown:
            raise HTTPException(status_code=422, detail=f"包含未知课时 ID：{unknown}")

        st = ProjectStatus.load(pdir)
        st.curriculum_approved = True
        st.approved_lessons = req.lessons
        st.current_stage = "curriculum_approved"
        st.save(pdir)
        return {"status": "ok", "approved_lessons": st.approved_lessons}

    @app.post("/api/projects/{project_id}/audit/issues/{issue_id}/status")
    async def api_update_audit_issue_status(
        project_id: str,
        issue_id: str,
        req: UpdateAuditIssueStatusRequest,
    ) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        audit_path = pdir / "stage1_curriculum" / "curriculum_audit.json"
        if not audit_path.exists():
            raise HTTPException(status_code=404, detail="未找到 A4 审计报告 curriculum_audit.json。")
        audit = AuditReport.model_validate_json(audit_path.read_text(encoding="utf-8"))
        matched = False
        for iss in audit.issues:
            if iss.issue_id == issue_id:
                iss.status = req.status
                matched = True
                break
        if not matched:
            raise HTTPException(status_code=404, detail=f"未找到审计意见：{issue_id}")
        _sync_audit_verdict_from_issues(audit, pdir)
        audit_path.write_text(audit.model_dump_json(indent=2), encoding="utf-8")
        return {"status": "ok", "issue_id": issue_id, "new_status": req.status, "curriculum_audit": audit.model_dump()}

    async def _apply_one_issue_in_place(
        *,
        pdir: Path,
        llm: OpenAICompatClient,
        plan: CurriculumPlan,
        master: KnowledgeMaster,
        dep: KnowledgeDependencyGraph,
        audit: AuditReport | None,
        issue_id: str,
        selected_knowledge_ids: list[str],
        instruction: str,
        target_lesson_ids: list[str],
        job: JobRecord,
        step_prefix: str = "",
        base_progress: int = 15,
        span_progress: int = 75,
        extra_resolved_issue_ids: list[str] | None = None,
    ) -> tuple[list[str], str, list[str]]:
        s1_dir = pdir / "stage1_curriculum"
        plan_path = s1_dir / "curriculum_plan.json"
        audit_path = s1_dir / "curriculum_audit.json"

        issue_obj = next((i for i in (audit.issues if audit else []) if i.issue_id == issue_id), None)

        all_lessons = plan.iter_lessons()
        valid_lids = {les.lesson_id for _, _, les in all_lessons}
        target_lids = [lid for lid in target_lesson_ids if lid in valid_lids]
        if not target_lids and issue_obj:
            target_lids = [tid for tid in issue_obj.target_ids if tid in valid_lids]
        if not target_lids and selected_knowledge_ids:
            sel_set = set(selected_knowledge_ids)
            target_lids = [
                les.lesson_id for _, _, les in all_lessons if sel_set.intersection(les.knowledge_points)
            ]
        if not target_lids:
            raw_targets = set(target_lesson_ids) | (set(issue_obj.target_ids) if issue_obj else set())
            matched_mod_ids = _resolve_target_module_ids(raw_targets, plan)
            if not matched_mod_ids:
                raise RuntimeError(f"未能为建议 {issue_id} 定位到目标课时或模块/章节。")

            mod_snapshots = []
            for mod in plan.modules:
                if mod.module_id not in matched_mod_ids:
                    continue
                mod_snapshots.append(
                    {
                        "module_id": mod.module_id,
                        "module_title": mod.module_title,
                        "chapters": [
                            {
                                "chapter_index": c_idx,
                                "chapter_id": ch.chapter_id,
                                "chapter_title": ch.chapter_title,
                                "lesson_ids": [l.lesson_id for l in ch.lessons],
                            }
                            for c_idx, ch in enumerate(mod.chapters)
                        ],
                    }
                )

            job.log(
                f"{step_prefix}正在调用大模型修订模块/章节标题与标识 {issue_id}（目标 {', '.join(matched_mod_ids)}）...",
                stage="a4_revise",
                progress=min(98, base_progress + int(span_progress * 0.25)),
            )
            meta_system = (
                "你是技术课程大纲结构编辑助手。根据审计建议，仅修订指定模块的 module_title 或其下章节的 "
                "chapter_id / chapter_title（通过 chapter_index 定位），不得删改任何课时或编造不存在的 module_id。"
            )
            meta_prompt = (
                f"审计意见编号：{issue_id}\n"
                f"原始审计描述：{issue_obj.description if issue_obj else '用户发起模块/章节结构修订'}\n"
                f"修改指令：\n{instruction}\n\n"
                f"待修订模块与章节元数据：\n{json.dumps(mod_snapshots, ensure_ascii=False, separators=(',', ':'))}"
            )
            with audit_context(project_dir=pdir, stage="stage1_revise", step_id="A4_structure_meta_revise"):
                meta_patch = await llm.complete_structured(
                    role="curriculum_architect",
                    system_prompt=meta_system,
                    user_prompt=meta_prompt,
                    response_model=_StructureMetaPatch,
                )

            touched_mods = _apply_structure_meta_patch_to_plan(plan, set(matched_mod_ids), meta_patch)
            cov, errs = compute_and_validate_curriculum(master, dep, plan)
            plan_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
            (s1_dir / "coverage_report.json").write_text(cov.model_dump_json(indent=2), encoding="utf-8")
            (s1_dir / "curriculum_outline.md").write_text(render_curriculum_outline_md(plan, cov), encoding="utf-8")

            if audit:
                resolve_ids = set(extra_resolved_issue_ids or [])
                if issue_obj:
                    resolve_ids.add(issue_obj.issue_id)
                if resolve_ids:
                    for iss_item in audit.issues:
                        if iss_item.issue_id in resolve_ids:
                            iss_item.status = "resolved"
                    _sync_audit_verdict_from_issues(audit, pdir)
                    audit_path.write_text(audit.model_dump_json(indent=2), encoding="utf-8")

            summary = meta_patch.change_summary or f"已更新模块/章节元数据：{', '.join(touched_mods or matched_mod_ids)}"
            job.log(
                f"{step_prefix}✓ {issue_id} 模块/章节元数据修订落盘：{summary}",
                stage="a4_revise",
                progress=min(98, base_progress + span_progress),
            )
            return touched_mods or matched_mod_ids, summary, errs

        primary_lid = target_lids[0]
        target_set = set(target_lids)
        target_items: list[LessonPlanItem] = []
        neighbor_briefs: list[str] = []

        for mod in plan.modules:
            for ch in mod.chapters:
                for idx_in_ch, les in enumerate(ch.lessons):
                    if les.lesson_id in target_set:
                        target_items.append(les)
                        if les.lesson_id == primary_lid:
                            for nb_idx in (idx_in_ch - 1, idx_in_ch + 1):
                                if 0 <= nb_idx < len(ch.lessons):
                                    nb = ch.lessons[nb_idx]
                                    neighbor_briefs.append(f"{nb.lesson_id}: {nb.lesson_title} ({nb.duration_minutes}m)")

        kp_map = {kp.knowledge_id: kp for kp in master.knowledge_points}
        involved_kp_ids: list[str] = []
        for les in target_items:
            for kid in les.knowledge_points:
                if kid not in involved_kp_ids:
                    involved_kp_ids.append(kid)
        for kid in selected_knowledge_ids:
            if kid in kp_map and kid not in involved_kp_ids:
                involved_kp_ids.append(kid)

        kp_details = [kp_map[kid].model_dump() for kid in involved_kp_ids if kid in kp_map]

        max_lnum = 0
        for _, _, les in all_lessons:
            m = re.match(r"^L(\d+)$", les.lesson_id)
            if m:
                max_lnum = max(max_lnum, int(m.group(1)))
        next_lid_hint = f"L{max_lnum + 1:03d}"

        job.log(
            f"{step_prefix}正在调用大模型局部修订 {issue_id}（目标 {', '.join(target_lids)}，涉及 {len(selected_knowledge_ids) or len(involved_kp_ids)} 个知识点）...",
            stage="a4_revise",
            progress=base_progress + int(span_progress * 0.25),
        )

        target_dump = []
        for t in target_items:
            td = t.model_dump()
            td.pop("source_mapping", None)
            target_dump.append(td)

        user_prompt = (
            f"审计意见编号：{issue_id}\n"
            f"原始审计描述：{issue_obj.description if issue_obj else '用户发起局部修订'}\n"
            f"用户勾选的重点知识点（需优先调整/拆分）：{json.dumps(selected_knowledge_ids, ensure_ascii=False, separators=(',', ':'))}\n"
            f"用户最终修改指令：\n{instruction}\n\n"
            f"当前目标课时原始定义：\n{json.dumps(target_dump, ensure_ascii=False, separators=(',', ':'))}\n\n"
            f"相邻课时参考（同章节）：{', '.join(neighbor_briefs) or '无'}\n"
            f"如需拆分出新课，请从编号 `{next_lid_hint}` 开始顺延命名，第 1 节保留 `{primary_lid}`。\n\n"
            f"涉及知识点完整详情：\n{json.dumps(kp_details, ensure_ascii=False, separators=(',', ':'))}"
        )

        with audit_context(project_dir=pdir, stage="stage1_revise", step_id="A4_surgical_revise"):
            patch = await llm.complete_structured(
                role="curriculum_architect",
                system_prompt=CURRICULUM_SURGICAL_REVISER_SYSTEM,
                user_prompt=user_prompt,
                response_model=_SurgicalLessonPatch,
            )

        job.log(
            f"{step_prefix}已生成 {issue_id} 修订方案，正在校验核心知识点零丢失并重算覆盖率...",
            stage="a4_revise",
            progress=base_progress + int(span_progress * 0.78),
        )

        other_lids = valid_lids - target_set
        used_lids = set(other_lids)
        next_num = max_lnum + 1
        for idx_rep, rep in enumerate(patch.replacement_lessons):
            if idx_rep == 0 and rep.lesson_id not in target_set:
                rep.lesson_id = primary_lid
            if rep.lesson_id in used_lids:
                while f"L{next_num:03d}" in used_lids:
                    next_num += 1
                rep.lesson_id = f"L{next_num:03d}"
            used_lids.add(rep.lesson_id)
            rep.knowledge_points = [k for k in rep.knowledge_points if k in kp_map]

        orig_core = {
            kid
            for les in target_items
            for kid in les.knowledge_points
            if kid in kp_map and str(kp_map[kid].importance) == "core"
        }
        patched_kps = {kid for rep in patch.replacement_lessons for kid in rep.knowledge_points}
        missing_core = sorted(orig_core - patched_kps)
        if missing_core:
            patch.replacement_lessons[0].knowledge_points.extend(missing_core)

        _replace_lessons_in_plan(
            plan=plan,
            target_set=target_set,
            primary_lid=primary_lid,
            replacement_lessons=patch.replacement_lessons,
            kp_map=kp_map,
        )

        _backfill_plan_source_mapping(plan, master)
        cov, errs = compute_and_validate_curriculum(master, dep, plan)

        plan_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        (s1_dir / "coverage_report.json").write_text(cov.model_dump_json(indent=2), encoding="utf-8")
        (s1_dir / "curriculum_outline.md").write_text(render_curriculum_outline_md(plan, cov), encoding="utf-8")

        if audit:
            resolve_ids = set(extra_resolved_issue_ids or [])
            if issue_obj:
                resolve_ids.add(issue_obj.issue_id)
            if resolve_ids:
                for iss_item in audit.issues:
                    if iss_item.issue_id in resolve_ids:
                        iss_item.status = "resolved"
                _sync_audit_verdict_from_issues(audit, pdir)
                audit_path.write_text(audit.model_dump_json(indent=2), encoding="utf-8")

        updated_ids = [r.lesson_id for r in patch.replacement_lessons]
        summary = patch.change_summary or f"已修订 {', '.join(updated_ids)}"
        job.log(
            f"{step_prefix}✓ {issue_id} 修订落盘（Core {cov.core.coverage_rate * 100:.0f}%）：{summary}",
            stage="a4_revise",
            progress=min(98, base_progress + span_progress),
        )
        return updated_ids, summary, errs

    async def _run_a4_reaudit_in_place(
        *,
        project_id: str,
        pdir: Path,
        llm: OpenAICompatClient,
        plan: CurriculumPlan,
        master: KnowledgeMaster,
        dep: KnowledgeDependencyGraph,
        job: JobRecord,
        step_prefix: str = "",
        progress_start: int = 80,
    ) -> AuditReport:
        s1_dir = pdir / "stage1_curriculum"
        audit_path = s1_dir / "curriculum_audit.json"
        cov, _ = compute_and_validate_curriculum(master, dep, plan)
        (s1_dir / "coverage_report.json").write_text(cov.model_dump_json(indent=2), encoding="utf-8")

        prev_round = 0
        if audit_path.exists():
            try:
                prev_round = AuditReport.model_validate_json(audit_path.read_text(encoding="utf-8")).round_index
            except Exception:
                prev_round = 1
        next_round = prev_round + 1
        job.log(
            f"{step_prefix}正在调用独立教学审计专家执行第 {next_round} 轮复审（共 {len(plan.iter_lessons())} 节课 / {master.total_count} 项知识点）...",
            stage="a4_reaudit",
            progress=progress_start,
        )
        with audit_context(project_dir=pdir, stage="stage1_reaudit", step_id="A4_reaudit"):
            new_audit = await run_stage1_curriculum_audit(
                project_id=project_id,
                llm=llm,
                master=master,
                plan=plan,
                coverage=cov,
                round_idx=next_round,
                reaudit_note="（修订后独立复审）",
            )
        audit_path.write_text(new_audit.model_dump_json(indent=2), encoding="utf-8")
        try:
            st = ProjectStatus.load(pdir)
            if not st.curriculum_approved:
                st.current_stage = "stage1_completed_awaiting_approval" if new_audit.is_passed else "stage1_needs_review"
            st.unresolved_issues = [
                f"{i.issue_id} ({i.severity}): {i.description}" for i in new_audit.blocking_issues
            ]
            st.save(pdir)
        except Exception:
            pass
        return new_audit

    @app.post("/api/projects/{project_id}/curriculum/apply-audit-issue")
    async def api_apply_audit_issue(project_id: str, req: ApplyAuditIssueRequest) -> dict[str, Any]:
        pdir = _project_dir(project_id)
        s1_dir = pdir / "stage1_curriculum"
        plan_path = s1_dir / "curriculum_plan.json"
        master_path = s1_dir / "knowledge_master.json"
        audit_path = s1_dir / "curriculum_audit.json"
        if not plan_path.exists() or not master_path.exists():
            raise HTTPException(status_code=422, detail="尚未生成课程大纲或知识点主表。")

        async def _worker(job: JobRecord) -> dict[str, Any]:
            cfg = load_app_config(project_dir=pdir)
            llm = _build_llm_client(pdir, cfg)
            plan = CurriculumPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
            master = KnowledgeMaster.model_validate_json(master_path.read_text(encoding="utf-8"))
            dep_path = s1_dir / "knowledge_dependency.json"
            dep = (
                KnowledgeDependencyGraph.model_validate_json(dep_path.read_text(encoding="utf-8"))
                if dep_path.exists()
                else KnowledgeDependencyGraph()
            )
            audit = (
                AuditReport.model_validate_json(audit_path.read_text(encoding="utf-8"))
                if audit_path.exists()
                else None
            )

            updated_ids, summary, errs = await _apply_one_issue_in_place(
                pdir=pdir,
                llm=llm,
                plan=plan,
                master=master,
                dep=dep,
                audit=audit,
                issue_id=req.issue_id,
                selected_knowledge_ids=req.selected_knowledge_ids,
                instruction=req.instruction,
                target_lesson_ids=req.target_lesson_ids,
                job=job,
                step_prefix="[1/2] " if req.re_audit_after else "[1/1] ",
                base_progress=10,
                span_progress=65 if req.re_audit_after else 85,
            )

            re_audit_verdict: str | None = None
            if req.re_audit_after:
                new_audit = await _run_a4_reaudit_in_place(
                    project_id=project_id,
                    pdir=pdir,
                    llm=llm,
                    plan=plan,
                    master=master,
                    dep=dep,
                    job=job,
                    step_prefix="[2/2] ",
                    progress_start=80,
                )
                re_audit_verdict = str(new_audit.verdict)
                summary += f" | A4 复审结论：{re_audit_verdict}（{len(new_audit.issues)} 条意见）"

            job.log(f"✓ 局部修订完成：{summary}", stage="a4_revise", progress=100)
            return {
                "issue_id": req.issue_id,
                "updated_lesson_ids": updated_ids,
                "warnings": errs,
                "re_audit_verdict": re_audit_verdict,
                "message": summary,
            }

        try:
            rec = jobs.submit(
                f"project:{project_id}",
                f"{project_id} · 按建议 {req.issue_id} 局部修订大纲",
                _worker,
                kind="stage1",
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return rec.to_dict()

    @app.post("/api/projects/{project_id}/curriculum/apply-all-audit-issues")
    async def api_apply_all_audit_issues(
        project_id: str,
        req: ApplyAllAuditIssuesRequest,
    ) -> dict[str, Any]:
        """Sequentially apply surgical revisions for all open A4 issues, then optionally re-audit."""
        pdir = _project_dir(project_id)
        s1_dir = pdir / "stage1_curriculum"
        plan_path = s1_dir / "curriculum_plan.json"
        master_path = s1_dir / "knowledge_master.json"
        audit_path = s1_dir / "curriculum_audit.json"
        if not plan_path.exists() or not master_path.exists() or not audit_path.exists():
            raise HTTPException(status_code=422, detail="尚未生成大纲或 A4 审计报告。")

        cur_audit = AuditReport.model_validate_json(audit_path.read_text(encoding="utf-8"))
        selected_issues = (
            list(cur_audit.blocking_issues)
            if req.only_blocking
            else [i for i in cur_audit.issues if i.status == "open"]
        )
        if not selected_issues:
            detail_msg = (
                "当前没有待处理的阻断项（可直接放行生产，或按需点选单条优化建议修订）。"
                if req.only_blocking
                else "当前没有待处理的审计建议。"
            )
            raise HTTPException(status_code=400, detail=detail_msg)

        async def _worker(job: JobRecord) -> dict[str, Any]:
            cfg = load_app_config(project_dir=pdir)
            llm = _build_llm_client(pdir, cfg)
            plan = CurriculumPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
            master = KnowledgeMaster.model_validate_json(master_path.read_text(encoding="utf-8"))
            dep_path = s1_dir / "knowledge_dependency.json"
            dep = (
                KnowledgeDependencyGraph.model_validate_json(dep_path.read_text(encoding="utf-8"))
                if dep_path.exists()
                else KnowledgeDependencyGraph()
            )
            audit = AuditReport.model_validate_json(audit_path.read_text(encoding="utf-8"))
            targets = (
                list(audit.blocking_issues)
                if req.only_blocking
                else [i for i in audit.issues if i.status == "open"]
            )

            lesson_groups, non_lesson = _group_audit_issues_by_lessons(targets, plan)
            meta_groups, unmatched = _group_meta_issues_by_modules(non_lesson, plan)
            for um in unmatched:
                job.log(f"跳过 {um.issue_id}（未定位到具体课时或模块/章节）", stage="a4_revise")

            all_groups = [*lesson_groups, *meta_groups]
            total_steps = len(all_groups) + (1 if req.re_audit_after else 0)
            revise_budget = 75 if req.re_audit_after else 90
            revised_issue_ids: list[str] = []

            if len(all_groups) < len(targets) - len(unmatched):
                job.log(
                    f"已将 {len(targets) - len(unmatched)} 条待修订建议按目标范围合并为 {len(all_groups)} 组，避免重复改写冲突。",
                    stage="a4_revise",
                    progress=5,
                )

            for idx, (grp_issues, grp_targets) in enumerate(all_groups, start=1):
                base_p = 5 + round((idx - 1) * revise_budget / max(1, len(all_groups)))
                span_p = max(1, round(revise_budget / max(1, len(all_groups))))
                grp_issue_ids = [i.issue_id for i in grp_issues]
                grp_label = "+".join(grp_issue_ids)
                merged_kps = list(dict.fromkeys(kid for i in grp_issues for kid in i.related_knowledge_ids))
                if len(grp_issues) == 1:
                    instr = grp_issues[0].recommended_action.strip() or grp_issues[0].description.strip()
                else:
                    lines = [
                        "以下多条审计意见涉及相同或关联目标，请统筹一次性修订，避免重复拆课或互相冲突："
                    ]
                    for gi in grp_issues:
                        act = gi.recommended_action.strip() or gi.description.strip()
                        lines.append(f"- [{gi.issue_id} ({gi.severity})] {gi.description.strip()} -> 建议：{act}")
                    instr = "\n".join(lines)

                try:
                    await _apply_one_issue_in_place(
                        pdir=pdir,
                        llm=llm,
                        plan=plan,
                        master=master,
                        dep=dep,
                        audit=audit,
                        issue_id=grp_label,
                        selected_knowledge_ids=merged_kps,
                        instruction=instr,
                        target_lesson_ids=grp_targets,
                        job=job,
                        step_prefix=f"[{idx}/{total_steps}] ",
                        base_progress=base_p,
                        span_progress=span_p,
                        extra_resolved_issue_ids=grp_issue_ids,
                    )
                    revised_issue_ids.extend(grp_issue_ids)
                except Exception as exc:
                    job.log(f"[{idx}/{total_steps}] 跳过 {grp_label}（{exc}）", stage="a4_revise")

            re_audit_verdict: str | None = None
            new_issue_cnt: int | None = None
            if req.re_audit_after:
                new_audit = await _run_a4_reaudit_in_place(
                    project_id=project_id,
                    pdir=pdir,
                    llm=llm,
                    plan=plan,
                    master=master,
                    dep=dep,
                    job=job,
                    step_prefix=f"[{total_steps}/{total_steps}] ",
                    progress_start=82,
                )
                re_audit_verdict = str(new_audit.verdict)
                new_issue_cnt = len(new_audit.issues)

            scope_label = "阻断项" if req.only_blocking else "建议"
            msg = f"已完成修订 {len(revised_issue_ids)}/{len(targets)} 条{scope_label}（合并为 {len(all_groups)} 次调用）"
            if re_audit_verdict:
                msg += f"，A4 复审结论：{re_audit_verdict}（{new_issue_cnt} 条意见）"
            elif not audit.blocking_issues:
                msg += "，当前已无阻断项，可直接放行生产"
            job.log(f"✓ {msg}", stage="a4_reaudit" if req.re_audit_after else "a4_revise", progress=100)
            return {
                "revised_count": len(revised_issue_ids),
                "group_count": len(all_groups),
                "re_audit_verdict": re_audit_verdict,
                "message": msg,
            }

        title_scope = f"一键修阻断项 ({len(selected_issues)} 条)" if req.only_blocking else f"一键全部修订 ({len(selected_issues)} 条)"
        title_suffix = " + A4 复审" if req.re_audit_after else ""
        try:
            rec = jobs.submit(
                f"project:{project_id}",
                f"{project_id} · {title_scope}{title_suffix}",
                _worker,
                kind="stage1",
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return rec.to_dict()

    @app.post("/api/projects/{project_id}/stage1/re-audit")
    async def api_reaudit_curriculum(project_id: str) -> dict[str, Any]:
        """Run standalone A4 independent audit against the current curriculum_plan.json."""
        pdir = _project_dir(project_id)
        s1_dir = pdir / "stage1_curriculum"
        plan_path = s1_dir / "curriculum_plan.json"
        master_path = s1_dir / "knowledge_master.json"
        if not plan_path.exists() or not master_path.exists():
            raise HTTPException(status_code=422, detail="尚未生成课程大纲或知识点主表，无法执行独立复审。")

        async def _worker(job: JobRecord) -> dict[str, Any]:
            cfg = load_app_config(project_dir=pdir)
            llm = _build_llm_client(pdir, cfg)
            job.log("[1/2] 正在读取最新课程大纲并校验覆盖率与依赖图...", stage="a4_reaudit", progress=25)
            plan = CurriculumPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
            master = KnowledgeMaster.model_validate_json(master_path.read_text(encoding="utf-8"))
            dep_path = s1_dir / "knowledge_dependency.json"
            dep = (
                KnowledgeDependencyGraph.model_validate_json(dep_path.read_text(encoding="utf-8"))
                if dep_path.exists()
                else KnowledgeDependencyGraph()
            )
            new_audit = await _run_a4_reaudit_in_place(
                project_id=project_id,
                pdir=pdir,
                llm=llm,
                plan=plan,
                master=master,
                dep=dep,
                job=job,
                step_prefix="[2/2] ",
                progress_start=55,
            )
            msg = f"A4 第 {new_audit.round_index} 轮独立复审完成：结论 {new_audit.verdict}（{len(new_audit.issues)} 条意见）"
            job.log(f"✓ {msg}", stage="a4_reaudit", progress=100)
            return {
                "round_index": new_audit.round_index,
                "verdict": str(new_audit.verdict),
                "issue_count": len(new_audit.issues),
                "message": msg,
            }

        try:
            rec = jobs.submit(
                f"project:{project_id}",
                f"{project_id} · A4 重新独立复审大纲",
                _worker,
                kind="stage1",
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return rec.to_dict()

    # -------------------------------------------------------------------------
    # Lesson Studio: Full State, Mode Toggle & Auto/Semi-Auto Runner
    # -------------------------------------------------------------------------
    @app.get("/api/projects/{project_id}/lessons/{lesson_id}")
    async def get_lesson_detail(project_id: str, lesson_id: str) -> dict[str, Any]:
        pdir, ldir = _lesson_dir(project_id, lesson_id)
        p_status = ProjectStatus.load(pdir)
        cfg = load_app_config(project_dir=pdir)
        if not (ldir / "lesson_status.json").exists():
            l_status = LessonStatus(
                project_id=project_id,
                lesson_id=lesson_id,
                execution_mode=p_status.execution_mode,
                storyboard_mode=cfg.pipeline.storyboard_mode,
            )
            l_status.save(ldir)
        else:
            l_status = LessonStatus.load_or_create(project_id, lesson_id, ldir)

        s2 = ldir / "stage2_script"
        s3 = ldir / "stage3_audio_storyboard"
        s4 = ldir / "stage4_production"
        delivery = s4 / "delivery"

        plan_raw = _read_json_if_exists(pdir / "stage1_curriculum" / "curriculum_plan.json")
        lesson_meta: dict[str, Any] = {"lesson_id": lesson_id, "lesson_title": lesson_id}
        if plan_raw:
            plan = CurriculumPlan.model_validate(plan_raw)
            found = plan.get_lesson(lesson_id)
            if found:
                lesson_meta = found[2].model_dump()

        # Enrich audio paragraphs with local audio playback URLs
        audio_manifest = _read_json_if_exists(s3 / "audio_manifest.json")
        if audio_manifest and isinstance(audio_manifest.get("paragraphs"), list):
            for p in audio_manifest["paragraphs"]:
                ap = Path(p.get("audio_path", "")) if p.get("audio_path") else None
                if ap and ap.exists():
                    p["playback_url"] = f"/api/projects/{project_id}/lessons/{lesson_id}/media/audio-para/{p['paragraph_id']}"

        # Enrich production assets with preview URLs
        prod_assets = _read_json_if_exists(s4 / "production_assets.json")
        if prod_assets and isinstance(prod_assets.get("assets"), list):
            for a in prod_assets["assets"]:
                aid = a.get("asset_id", "")
                preview_candidates = [
                    s4 / "assets" / f"{aid}.png",
                    s4 / "assets" / f"{aid}_preview.png",
                    s4 / "assets" / f"{aid}_vqa" / "probe_2.png",
                ]
                prev_file = next((c for c in preview_candidates if c.exists()), None)
                a["preview_url"] = (
                    f"/api/projects/{project_id}/lessons/{lesson_id}/media/asset/{prev_file.relative_to(s4 / 'assets').as_posix()}?t={int(prev_file.stat().st_mtime)}"
                    if prev_file
                    else None
                )
                a["has_source"] = bool(a.get("source_code_path") and Path(a["source_code_path"]).exists())

        video_file = delivery / "lesson.mp4"
        narration_file = s3 / "narration.wav"
        srt_file = delivery / "lesson.srt" if (delivery / "lesson.srt").exists() else (s3 / "lesson.srt")

        # Determine stage states for the 4-step studio bar
        has_s2 = (s2 / "script_final.json").exists()
        has_s3a = (s3 / "audio_manifest.json").exists() and narration_file.exists()
        has_s3 = (s3 / "storyboard.json").exists() and narration_file.exists()
        has_s4 = video_file.exists()

        # Scan real-time intermediate artifacts on disk so running stages show live sub-step & file progress
        script_final_raw = _read_json_if_exists(s2 / "script_final.json")
        total_script_paras = len((script_final_raw or {}).get("paragraphs") or [])
        raw_wav_dir = s3 / "audio_work" / "raw"
        norm_wav_dir = s3 / "audio_work" / "processed"
        align_dir = s3 / "alignment"
        raw_wav_pids = sorted(p.stem for p in raw_wav_dir.glob("P-*.wav")) if raw_wav_dir.exists() else []
        norm_wav_pids = sorted(p.stem for p in norm_wav_dir.glob("P-*.wav")) if norm_wav_dir.exists() else []
        align_pids = (
            sorted(p.name.replace("_alignment.json", "") for p in align_dir.glob("*_alignment.json"))
            if align_dir.exists()
            else []
        )

        asset_manifest_raw = _read_json_if_exists(s3 / "asset_manifest.json")
        s4_assets_dir = s4 / "assets"
        s4_asset_progress: list[dict[str, Any]] = []
        for a in (asset_manifest_raw or {}).get("assets") or []:
            aid = str(a.get("asset_id", ""))
            atype = str(a.get("asset_type", "svg"))
            ext_map = {"svg": ".svg", "html_anim": ".html", "remotion_motion": ".tsx"}
            has_src = (s4_assets_dir / f"{aid}{ext_map.get(atype, '.svg')}").exists()
            if atype == "svg":
                is_rendered = (s4_assets_dir / f"{aid}.png").exists()
            elif atype == "html_anim":
                is_rendered = (s4_assets_dir / f"{aid}_preview.png").exists() and (
                    s4_assets_dir / f"{aid}_frames" / "frame_00001.png"
                ).exists()
            elif atype == "remotion_motion":
                is_rendered = (s4_assets_dir / f"{aid}.mp4").exists()
            else:
                is_rendered = (s4_assets_dir / f"{aid}.png").exists() or (s4_assets_dir / f"{aid}.mp4").exists()
            s4_asset_progress.append(
                {
                    "asset_id": aid,
                    "asset_type": atype,
                    "title": a.get("title", aid),
                    "has_source": has_src,
                    "is_rendered": is_rendered,
                }
            )

        draft_versions = sorted(p.name for p in s2.glob("script_draft_v*.json")) if s2.exists() else []
        latest_lesson_job = jobs.latest_job_for(f"lesson:{project_id}:{lesson_id}")
        proj_active_job = jobs.active_job_for(f"project:{project_id}")
        bq = BatchQueueState.load(pdir)

        return {
            "project_id": project_id,
            "lesson_id": lesson_id,
            "lesson_meta": lesson_meta,
            "lesson_status": l_status.model_dump(),
            "stage_flags": {
                "stage2_done": has_s2,
                "stage2_approved": "stage2" in l_status.approved_stages,
                "stage3a_done": has_s3a,
                "stage3_done": has_s3,
                "stage3_approved": "stage3" in l_status.approved_stages,
                "stage4_done": has_s4,
            },
            "live_artifacts": {
                "steps": {k: v.model_dump() for k, v in l_status.steps.items()},
                "stage2": {
                    "has_spec": (s2 / "lesson_spec.json").exists(),
                    "has_material": (s2 / "material_pack.json").exists(),
                    "draft_versions": draft_versions,
                    "has_final": has_s2,
                    "has_audit": (s2 / "script_audit_final.json").exists(),
                },
                "stage3": {
                    "total_paragraphs": total_script_paras,
                    "raw_wav_pids": raw_wav_pids,
                    "norm_wav_pids": norm_wav_pids,
                    "alignment_pids": align_pids,
                    "has_narration": narration_file.exists(),
                    "has_audio_manifest": (s3 / "audio_manifest.json").exists(),
                    "has_verify": (s3 / "transcript_verify.json").exists(),
                    "has_storyboard": (s3 / "storyboard.json").exists(),
                    "has_timeline": (s3 / "timeline.json").exists(),
                },
                "stage4": {
                    "total_assets": len(s4_asset_progress),
                    "rendered_assets": sum(1 for x in s4_asset_progress if x["is_rendered"]),
                    "assets": s4_asset_progress,
                    "has_mp4": has_s4,
                    "has_qa": (delivery / "media_qa_report.json").exists(),
                },
            },
            "stage2": {
                "lesson_spec": _read_json_if_exists(s2 / "lesson_spec.json"),
                "script_final": script_final_raw,
                "script_audit": _read_json_if_exists(s2 / "script_audit_final.json"),
            },
            "stage3": {
                "audio_manifest": audio_manifest,
                "transcript_verify": _read_json_if_exists(s3 / "transcript_verify.json"),
                "storyboard": _read_json_if_exists(s3 / "storyboard.json"),
                "asset_manifest": asset_manifest_raw,
                "timeline": _read_json_if_exists(s3 / "timeline.json"),
                "timeline_validation": _read_json_if_exists(s3 / "timeline_validation.json"),
                "narration_url": f"/api/projects/{project_id}/lessons/{lesson_id}/media/narration" if narration_file.exists() else None,
            },
            "stage4": {
                "production_assets": prod_assets,
                "production_manifest": _read_json_if_exists(delivery / "production_manifest.json"),
                "media_qa_report": _read_json_if_exists(delivery / "media_qa_report.json"),
                "frames_manifest": _read_json_if_exists(delivery / "frames" / "frames.json"),
                "video_url": f"/api/projects/{project_id}/lessons/{lesson_id}/media/video?t={int(video_file.stat().st_mtime)}" if video_file.exists() else None,
                "srt_text": srt_file.read_text(encoding="utf-8") if srt_file.exists() else "",
            },
            "active_job": (
                jobs.active_job_for(f"lesson:{project_id}:{lesson_id}").to_dict()
                if jobs.active_job_for(f"lesson:{project_id}:{lesson_id}")
                else None
            ),
            "queued_jobs": [
                j.to_dict() for j in jobs.queued_jobs_for_scope(f"lesson:{project_id}:{lesson_id}")
            ],
            "latest_job": latest_lesson_job.to_dict() if latest_lesson_job else None,
            "project_active_job": (
                proj_active_job.to_dict()
                if proj_active_job and proj_active_job.status in ("PENDING", "RUNNING", "WAITING_QUOTA")
                else None
            ),
            "batch_queue": bq.model_dump() if bq else None,
            "lesson_audit": summarize_project_audit(pdir, recent_limit=1)["by_lesson"].get(lesson_id),
            "step_models": _build_resolved_step_models(load_app_config(project_dir=pdir)),
        }

    @app.post("/api/projects/{project_id}/lessons/{lesson_id}/mode")
    async def api_update_lesson_mode(
        project_id: str,
        lesson_id: str,
        req: UpdateLessonModeRequest,
    ) -> dict[str, Any]:
        _, ldir = _lesson_dir(project_id, lesson_id)
        ls = LessonStatus.load_or_create(project_id, lesson_id, ldir)
        if req.execution_mode is not None:
            ls.execution_mode = req.execution_mode
        if req.storyboard_mode is not None:
            ls.storyboard_mode = req.storyboard_mode
        ls.save(ldir)
        return {"status": "ok", "lesson_status": ls.model_dump()}

    @app.post("/api/projects/{project_id}/lessons/{lesson_id}/run")
    async def api_run_lesson_action(
        project_id: str,
        lesson_id: str,
        req: RunLessonActionRequest,
    ) -> dict[str, Any]:
        pdir, ldir = _lesson_dir(project_id, lesson_id)

        # In Web UI, explicitly clicking Run on a single lesson implicitly approves that single lesson
        # so the user can test-produce one lesson (e.g. L043) without approving all 100+ lessons first.
        plan_path = pdir / "stage1_curriculum" / "curriculum_plan.json"
        if not plan_path.exists():
            raise HTTPException(status_code=422, detail="尚未生成 Stage 1 课程大纲，请先完成 Stage 1 规划。")
        plan = CurriculumPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
        if not plan.get_lesson(lesson_id):
            raise HTTPException(status_code=404, detail=f"课程大纲中未找到课时 {lesson_id}。")

        p_status = ProjectStatus.load(pdir)
        auto_approved_msg = ""
        if not p_status.curriculum_approved:
            p_status.curriculum_approved = True
            p_status.approved_lessons = [lesson_id]
            p_status.current_stage = "curriculum_approved"
            p_status.save(pdir)
            auto_approved_msg = f"已自动放行单课 {lesson_id} 进行试产"
        elif p_status.approved_lessons and lesson_id not in p_status.approved_lessons:
            p_status.approved_lessons.append(lesson_id)
            p_status.save(pdir)
            auto_approved_msg = f"已将 {lesson_id} 加入已放行课时列表"

        ls = LessonStatus.load_or_create(project_id, lesson_id, ldir)
        if req.execution_mode:
            ls.execution_mode = req.execution_mode
        if req.storyboard_mode:
            ls.storyboard_mode = req.storyboard_mode
        ls.save(ldir)

        async def _worker(job: JobRecord) -> dict[str, Any]:
            if auto_approved_msg:
                job.log(auto_approved_msg, stage="stage2", progress=5)
            cfg = load_app_config(project_dir=pdir)
            llm = _build_llm_client(pdir, cfg)
            media = _build_media_runtime(cfg)
            try:
                def _refresh_stage_cfg() -> AppConfig:
                    fresh = load_app_config(project_dir=pdir)
                    media.tts_config = fresh.tts
                    media.asr_config = fresh.asr
                    media.llm_config = fresh.llm
                    return fresh

                def _live_exec_mode() -> str:
                    return LessonStatus.load_or_create(project_id, lesson_id, ldir).execution_mode

                def _live_sb_mode() -> str:
                    return LessonStatus.load_or_create(project_id, lesson_id, ldir).storyboard_mode

                def _mark_stage_approved(stage_name: str) -> None:
                    cur = LessonStatus.load_or_create(project_id, lesson_id, ldir)
                    if stage_name not in cur.approved_stages:
                        cur.approved_stages.append(stage_name)
                        cur.save(ldir)

                async def _do_s2(force_flag: bool) -> None:
                    stage_cfg = _refresh_stage_cfg()
                    job.log("正在运行 Stage 2（资料拼装 → 讲稿编写 → 技术/教学双审）...", stage="stage2", progress=10)
                    await run_stage2_script(
                        pdir,
                        lesson_id,
                        stage_cfg,
                        llm,
                        force=force_flag,
                        on_progress=lambda msg, pct=None: job.log(msg, stage="stage2", progress=pct),
                    )
                    live_m = _live_exec_mode()
                    job.log("✓ Stage 2 讲稿与双审已完成", stage="stage2", progress=100 if live_m == "semi_auto" else 35)

                async def _do_s3(force_flag: bool, accept_audio_override: bool | None = None) -> bool:
                    """Returns True if Stage 3 completed fully, False if paused at Stage 3A audio review."""
                    stage_cfg = _refresh_stage_cfg()
                    live_m = _live_exec_mode()
                    live_sb = _live_sb_mode()
                    eff_accept_audio = (
                        accept_audio_override
                        if accept_audio_override is not None
                        else (req.accept_audio_review or live_m == "auto")
                    )
                    audio_label = (
                        "本地 GPU 配音与对齐"
                        if stage_cfg.tts.is_local() and stage_cfg.asr.is_local()
                        else f"TTS ({stage_cfg.tts.provider}) + ASR ({stage_cfg.asr.provider})"
                    )
                    job.log(
                        f"正在运行 Stage 3（{audio_label} → {live_sb.upper()} 分镜与时间轴）...",
                        stage="stage3",
                        progress=10,
                    )
                    try:
                        await run_stage3_audio_and_storyboard(
                            pdir,
                            lesson_id,
                            stage_cfg,
                            llm,
                            media,
                            mode_override=live_sb,
                            accept_audio_review=eff_accept_audio,
                            force=force_flag,
                            on_progress=lambda msg, pct=None: job.log(msg, stage="stage3", progress=pct),
                        )
                    except GateError as ge:
                        if ge.gate_name == "C1_audio_manual_review":
                            job.log(
                                "⏸ Stage 3A 配音与对齐已完成！ASR 提示有英文术语建议试听确认（音频已全部缓存，确认无误可直接秒进分镜设计）",
                                stage="stage3",
                                progress=60,
                            )
                            return False
                        raise
                    live_m_after = _live_exec_mode()
                    job.log(
                        "✓ Stage 3 配音对齐与分镜时间轴已完成",
                        stage="stage3",
                        progress=100 if live_m_after == "semi_auto" else 70,
                    )
                    return True

                async def _do_s4(force_flag: bool) -> None:
                    stage_cfg = _refresh_stage_cfg()
                    job.log("正在运行 Stage 4（单资产渲染与防穿模质检 → FFmpeg 合成 MP4 → 质检抽帧）...", stage="stage4", progress=5)
                    await run_stage4_production(
                        pdir,
                        lesson_id,
                        stage_cfg,
                        llm,
                        media,
                        force=force_flag,
                        on_progress=lambda msg, pct=None: job.log(msg, stage="stage4", progress=pct),
                    )
                    job.log("✓ Stage 4 成片合成与质检完成！", stage="stage4", progress=100)

                if req.action == "run_stage2":
                    await _do_s2(req.force)
                    cur_ls = LessonStatus.load_or_create(project_id, lesson_id, ldir)
                    if "stage2" in cur_ls.approved_stages:
                        cur_ls.approved_stages.remove("stage2")
                        cur_ls.save(ldir)
                    return {
                        "stage": "stage2",
                        "paused_for_review": _live_exec_mode() == "semi_auto",
                        "message": "Stage 2 讲稿已完成，可审校或手动编辑后放行。",
                    }

                if req.action == "run_stage3":
                    if req.force_storyboard:
                        cur_ls = LessonStatus.load_or_create(project_id, lesson_id, ldir)
                        c2_step = cur_ls.steps.get("C2_storyboard_and_timeline")
                        if c2_step:
                            c2_step.input_hash = ""
                            cur_ls.save(ldir)
                    s3_completed = await _do_s3(req.force)
                    if not s3_completed:
                        return {
                            "stage": "stage3",
                            "paused_for_review": True,
                            "needs_audio_review": True,
                            "message": "Stage 3A 配音已完成！请试听标黄段落，听感无误点击「听感无误 → 继续生成分镜」即可秒级继续。",
                        }
                    cur_ls = LessonStatus.load_or_create(project_id, lesson_id, ldir)
                    if "stage3" in cur_ls.approved_stages:
                        cur_ls.approved_stages.remove("stage3")
                        cur_ls.save(ldir)
                    return {
                        "stage": "stage3",
                        "paused_for_review": _live_exec_mode() == "semi_auto",
                        "message": "Stage 3 配音对齐与分镜已完成，可试听与微调后放行渲染。",
                    }

                if req.action == "run_stage4":
                    await _do_s4(req.force)
                    return {"stage": "stage4", "paused_for_review": False, "message": "Stage 4 成片合成与质检完成！"}

                if req.action == "approve_and_next":
                    cur_ls = LessonStatus.load_or_create(project_id, lesson_id, ldir)
                    has_s2 = (ldir / "stage2_script" / "script_final.json").exists()
                    has_s3a = (ldir / "stage3_audio_storyboard" / "audio_manifest.json").exists() and (
                        ldir / "stage3_audio_storyboard" / "narration.wav"
                    ).exists()
                    has_s3 = (ldir / "stage3_audio_storyboard" / "storyboard.json").exists()

                    if has_s2 and "stage2" not in cur_ls.approved_stages:
                        _mark_stage_approved("stage2")
                        s3_completed = await _do_s3(req.force)
                        if not s3_completed:
                            return {
                                "stage": "stage3",
                                "paused_for_review": True,
                                "needs_audio_review": True,
                                "message": "Stage 3A 配音已完成！ASR 提示有英文术语建议试听确认，无误可直接点击继续生成分镜。",
                            }
                        if _live_exec_mode() == "semi_auto":
                            return {
                                "stage": "stage3",
                                "paused_for_review": True,
                                "message": "Stage 2 已放行，Stage 3 配音与分镜完成，暂停等待审核放行进入渲染。",
                            }
                        _mark_stage_approved("stage3")
                        await _do_s4(req.force)
                        return {"stage": "stage4", "paused_for_review": False, "message": "全自动模式：Stage 3 → 4 全部完成！"}

                    if has_s3a and not has_s3:
                        s3_completed = await _do_s3(req.force, accept_audio_override=True)
                        if not s3_completed:
                            return {
                                "stage": "stage3",
                                "paused_for_review": True,
                                "needs_audio_review": True,
                                "message": "Stage 3A 配音待确认，请试听后继续。",
                            }
                        if _live_exec_mode() == "semi_auto":
                            return {
                                "stage": "stage3",
                                "paused_for_review": True,
                                "message": "Stage 3B 分镜与时间轴已完成，暂停等待审核放行进入渲染。",
                            }
                        _mark_stage_approved("stage3")
                        await _do_s4(req.force)
                        return {"stage": "stage4", "paused_for_review": False, "message": "全自动模式：Stage 3B → 4 全部完成！"}

                    if has_s3:
                        _mark_stage_approved("stage3")
                    await _do_s4(req.force)
                    return {"stage": "stage4", "paused_for_review": False, "message": "Stage 3 已放行，Stage 4 成片交付完成！"}

                # Default: action == "run_all"
                # Unified stage-by-stage state machine that checks live execution_mode at EVERY stage boundary:
                # - In "auto": runs Stage 2 -> 3A (auto-bypasses soft manual_review) -> 3B -> 4 uninterrupted.
                # - In "semi_auto": runs one stage and pauses; clicking again advances past the paused gate cleanly.
                # - Switching mode mid-flight takes effect immediately at the next stage boundary!
                has_s2 = (ldir / "stage2_script" / "script_final.json").exists()
                if req.force or not has_s2:
                    await _do_s2(req.force)
                    if _live_exec_mode() == "semi_auto":
                        return {
                            "stage": "stage2",
                            "paused_for_review": True,
                            "message": "半自动步进：Stage 2 讲稿已完成，暂停等待审核放行。",
                        }
                _mark_stage_approved("stage2")

                sb_file = ldir / "stage3_audio_storyboard" / "storyboard.json"
                has_s3 = sb_file.exists()
                existing_sb_mode: str | None = None
                if has_s3:
                    try:
                        existing_sb_mode = str(json.loads(sb_file.read_text(encoding="utf-8")).get("mode", "")).strip() or None
                    except Exception:
                        existing_sb_mode = None
                target_sb_mode = _live_sb_mode()
                sb_mode_changed = bool(has_s3 and existing_sb_mode and existing_sb_mode != target_sb_mode)

                if req.force or req.force_storyboard or not has_s3 or sb_mode_changed:
                    if sb_mode_changed and not req.force:
                        job.log(
                            f"🔄 检测到分镜模式切换（{existing_sb_mode.upper()} → {target_sb_mode.upper()}）：0 秒复用已有讲稿与配音缓存，仅重跑 {target_sb_mode.upper()} 分镜与视觉渲染！",
                            stage="stage3",
                            progress=50,
                        )
                    if req.force_storyboard and not req.force:
                        cur_ls = LessonStatus.load_or_create(project_id, lesson_id, ldir)
                        c2_step = cur_ls.steps.get("C2_storyboard_and_timeline")
                        if c2_step:
                            c2_step.input_hash = ""
                            cur_ls.save(ldir)
                    s3_completed = await _do_s3(req.force)
                    if not s3_completed:
                        return {
                            "stage": "stage3",
                            "paused_for_review": True,
                            "needs_audio_review": True,
                            "message": "半自动步进：Stage 3A 配音已完成，请试听标黄段落；听感无误点击继续即可秒级生成分镜。",
                        }
                    if _live_exec_mode() == "semi_auto":
                        return {
                            "stage": "stage3",
                            "paused_for_review": True,
                            "message": f"半自动步进：{target_sb_mode.upper()} 分镜与时间轴已完成（音频已复用），暂停等待审核放行。",
                        }
                _mark_stage_approved("stage3")

                await _do_s4(req.force)
                final_mode = _live_exec_mode()
                return {
                    "stage": "stage4",
                    "paused_for_review": False,
                    "message": "全自动直出：Stage 2 → 3 → 4 全链路出片完成！" if final_mode == "auto" else "Stage 4 成片合成与质检完成！",
                }
            finally:
                await media.close()

        try:
            job_label = (
                f"{lesson_id} · 全自动出片"
                if req.action == "run_all" and ls.execution_mode == "auto"
                else f"{lesson_id} · {req.action}"
            )
            rec = jobs.submit(
                f"lesson:{project_id}:{lesson_id}",
                job_label,
                _worker,
                kind="lesson",
                priority=5,
                queue_if_busy=True,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return rec.to_dict()

    # -------------------------------------------------------------------------
    # Stage 2: Manual Script Editing & AI Surgical Revision
    # -------------------------------------------------------------------------
    @app.put("/api/projects/{project_id}/lessons/{lesson_id}/script")
    async def api_save_script(project_id: str, lesson_id: str, req: SaveScriptRequest) -> dict[str, Any]:
        _, ldir = _lesson_dir(project_id, lesson_id)
        s2_dir = ldir / "stage2_script"
        s2_dir.mkdir(parents=True, exist_ok=True)
        try:
            script = LessonScript.model_validate(req.script)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"讲稿 JSON 校验失败：{exc}") from exc

        spec_path = s2_dir / "lesson_spec.json"
        warnings: list[str] = []
        if spec_path.exists():
            spec = LessonSpec.model_validate_json(spec_path.read_text(encoding="utf-8"))
            warnings = validate_lesson_script(spec, script)

        script.version = max(1, script.version + 1)
        final_json = s2_dir / "script_final.json"
        final_md = s2_dir / "script_final.md"
        final_json.write_text(script.model_dump_json(indent=2), encoding="utf-8")
        final_md.write_text(script.to_markdown(), encoding="utf-8")

        # Mark Stage 2 manual edit & clear downstream stage2 approval if needed
        ls = LessonStatus.load_or_create(project_id, lesson_id, ldir)
        ls.current_stage = "stage2_edited"
        ls.save(ldir)
        return {"status": "ok", "version": script.version, "warnings": warnings, "script": script.model_dump()}

    @app.post("/api/projects/{project_id}/lessons/{lesson_id}/script/ai-revise")
    async def api_ai_revise_script(project_id: str, lesson_id: str, req: AiReviseScriptRequest) -> dict[str, Any]:
        pdir, ldir = _lesson_dir(project_id, lesson_id)
        s2_dir = ldir / "stage2_script"
        script_path = s2_dir / "script_final.json"
        if not script_path.exists():
            raise HTTPException(status_code=422, detail="尚未生成 Stage 2 讲稿。")

        async def _worker(job: JobRecord) -> dict[str, Any]:
            cfg = load_app_config(project_dir=pdir)
            llm = _build_llm_client(pdir, cfg)
            cur_script = LessonScript.model_validate_json(script_path.read_text(encoding="utf-8"))
            target_desc = ", ".join(req.target_paragraph_ids) if req.target_paragraph_ids else "按修改意见相关段落"
            job.log(f"正在调用讲稿修订专家按意见修改（范围：{target_desc}）...", stage="stage2")
            with audit_context(project_dir=pdir, stage="stage2_revise", step_id="B2_ai_revise", lesson_id=lesson_id):
                revised = await llm.complete_structured(
                    role="script_writer",
                    system_prompt=SCRIPT_REVISER_SYSTEM,
                    user_prompt=(
                        f"当前讲稿（LessonScript）：\n{json.dumps(cur_script.model_dump(), ensure_ascii=False, separators=(',', ':'))}\n\n"
                        f"用户人工审校修改意见（范围：{target_desc}）：\n{req.feedback}\n\n"
                        "请遵循最小改动原则完成局部修订并输出完整合法的 LessonScript。"
                    ),
                    response_model=LessonScript,
                )
            spec_path = s2_dir / "lesson_spec.json"
            if spec_path.exists():
                spec_obj = LessonSpec.model_validate_json(spec_path.read_text(encoding="utf-8"))
                normalize_lesson_script(revised, spec_obj, lesson_id, version=cur_script.version + 1)
            else:
                revised.lesson_id = lesson_id
                revised.version = cur_script.version + 1
            script_path.write_text(revised.model_dump_json(indent=2), encoding="utf-8")
            (s2_dir / "script_final.md").write_text(revised.to_markdown(), encoding="utf-8")
            return {"version": revised.version, "message": f"讲稿已按意见修订至 v{revised.version}"}

        try:
            rec = jobs.submit(
                f"lesson:{project_id}:{lesson_id}",
                f"{lesson_id} · AI 局部修订讲稿",
                _worker,
                kind="lesson",
                priority=8,
                queue_if_busy=True,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return rec.to_dict()

    # -------------------------------------------------------------------------
    # Stage 3: Single-Paragraph Re-TTS, Audio Review Accept & Storyboard Edit
    # -------------------------------------------------------------------------
    @app.post("/api/projects/{project_id}/lessons/{lesson_id}/audio/accept-review")
    async def api_accept_audio_review(project_id: str, lesson_id: str) -> dict[str, Any]:
        _, ldir = _lesson_dir(project_id, lesson_id)
        s3_dir = ldir / "stage3_audio_storyboard"
        ls = LessonStatus.load_or_create(project_id, lesson_id, ldir)
        ls.audio_review_accepted = True
        ls.unresolved_issues = []
        # Promote C1_audio_pipeline from NEEDS_REVIEW -> SUCCESS when audio artifacts already exist,
        # so continuing into Stage 3B Storyboard skips GPU TTS/ASR in 0 seconds!
        c1_step = ls.steps.get("C1_audio_pipeline")
        if (
            c1_step
            and c1_step.status == TaskStatus.NEEDS_REVIEW
            and (s3_dir / "audio_manifest.json").exists()
            and (s3_dir / "narration.wav").exists()
        ):
            c1_step.status = TaskStatus.SUCCESS
            c1_step.error_message = ""
        ls.save(ldir)
        return {"status": "ok"}

    @app.post("/api/projects/{project_id}/lessons/{lesson_id}/audio/re-tts")
    async def api_re_tts_paragraph(project_id: str, lesson_id: str, req: ReTtsParagraphRequest) -> dict[str, Any]:
        pdir, ldir = _lesson_dir(project_id, lesson_id)
        s2_dir = ldir / "stage2_script"
        s3_dir = ldir / "stage3_audio_storyboard"
        script_path = s2_dir / "script_final.json"
        if not script_path.exists():
            raise HTTPException(status_code=422, detail="未找到 Stage 2 讲稿。")

        # Apply optional pronunciation dict update immediately
        if req.pronunciation_term and req.pronunciation_replacement:
            pdict_path = repo_root / "configs" / "pronunciation_dict.json"
            pdict = _read_json_if_exists(pdict_path) or {}
            terms = pdict.setdefault("terms", {})
            terms[req.pronunciation_term.strip()] = req.pronunciation_replacement.strip()
            pdict_path.write_text(json.dumps(pdict, ensure_ascii=False, indent=2), encoding="utf-8")

        # Update paragraph narration if provided & invalidate only that paragraph's raw wav cache
        script = LessonScript.model_validate_json(script_path.read_text(encoding="utf-8"))
        matched = False
        for p in script.paragraphs:
            if p.paragraph_id == req.paragraph_id:
                matched = True
                if req.narration is not None and req.narration.strip():
                    p.narration = req.narration.strip()
                break
        if not matched:
            raise HTTPException(status_code=404, detail=f"未找到段落 {req.paragraph_id}")

        script_path.write_text(script.model_dump_json(indent=2), encoding="utf-8")
        (s2_dir / "script_final.md").write_text(script.to_markdown(), encoding="utf-8")

        raw_dir = s3_dir / "audio_work" / "raw"
        (raw_dir / f"{req.paragraph_id}.wav").unlink(missing_ok=True)
        (raw_dir / f"{req.paragraph_id}.key").unlink(missing_ok=True)

        async def _worker(job: JobRecord) -> dict[str, Any]:
            cfg = load_app_config(project_dir=pdir)
            llm = _build_llm_client(pdir, cfg)
            media = _build_media_runtime(cfg)
            try:
                ls = LessonStatus.load_or_create(project_id, lesson_id, ldir)
                job.log(f"仅重配段落 {req.paragraph_id}（复用其余段落缓存）并重新对齐时间轴...", stage="stage3")
                await run_stage3_audio_and_storyboard(
                    pdir,
                    lesson_id,
                    cfg,
                    llm,
                    media,
                    mode_override=ls.storyboard_mode,
                    accept_audio_review=True,
                    force=True,
                )
                return {
                    "stage": "stage3",
                    "paused_for_review": ls.execution_mode == "semi_auto",
                    "message": f"段落 {req.paragraph_id} 已重配完成并同步更新分镜与字幕。",
                }
            finally:
                await media.close()

        try:
            rec = jobs.submit(
                f"lesson:{project_id}:{lesson_id}",
                f"{lesson_id} · 重配 {req.paragraph_id}",
                _worker,
                kind="lesson",
                priority=8,
                queue_if_busy=True,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return rec.to_dict()

    @app.put("/api/projects/{project_id}/lessons/{lesson_id}/storyboard")
    async def api_save_storyboard(project_id: str, lesson_id: str, req: SaveStoryboardRequest) -> dict[str, Any]:
        pdir, ldir = _lesson_dir(project_id, lesson_id)
        s2_dir = ldir / "stage2_script"
        s3_dir = ldir / "stage3_audio_storyboard"
        cfg = load_app_config(project_dir=pdir)

        try:
            storyboard = Storyboard.model_validate(req.storyboard)
            manifest = AssetManifest.model_validate(req.asset_manifest)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"分镜或资产规格不合法：{exc}") from exc

        script = LessonScript.model_validate_json((s2_dir / "script_final.json").read_text(encoding="utf-8"))
        sb_errs = validate_storyboard_and_assets(script, storyboard, manifest)
        if sb_errs:
            raise HTTPException(status_code=422, detail="; ".join(sb_errs))

        audio_manifest = AudioManifest.model_validate_json((s3_dir / "audio_manifest.json").read_text(encoding="utf-8"))
        alignments: dict[str, ParagraphAlignment] = {}
        for p in script.paragraphs:
            ap = s3_dir / "alignment" / f"{p.paragraph_id}_alignment.json"
            if ap.exists():
                alignments[p.paragraph_id] = ParagraphAlignment.model_validate_json(ap.read_text(encoding="utf-8"))

        narration_by_pid = {p.paragraph_id: p.narration for p in script.paragraphs}
        timeline, _, srt_text, tl_val = compile_timeline_and_srt(
            storyboard=storyboard,
            audio_manifest=audio_manifest,
            alignments=alignments,
            narration_by_pid=narration_by_pid,
            produced_assets=None,
            profile=cfg.video.profile,
            subtitle_mode=cfg.video.subtitle_mode,
            max_subtitle_chars=cfg.video.max_subtitle_chars_per_line,
        )
        if not tl_val.is_valid:
            raise HTTPException(status_code=422, detail="; ".join(tl_val.errors))

        (s3_dir / "storyboard.json").write_text(storyboard.model_dump_json(indent=2), encoding="utf-8")
        (s3_dir / "storyboard.md").write_text(storyboard.to_markdown(), encoding="utf-8")
        (s3_dir / "asset_manifest.json").write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
        (s3_dir / "timeline.json").write_text(timeline.model_dump_json(indent=2), encoding="utf-8")
        (s3_dir / "lesson.srt").write_text(srt_text, encoding="utf-8")
        (s3_dir / "timeline_validation.json").write_text(tl_val.model_dump_json(indent=2), encoding="utf-8")
        return {"status": "ok", "timeline_validation": tl_val.model_dump()}

    # -------------------------------------------------------------------------
    # Stage 4: Single-Asset Source Edit, AI Redraw & Incremental Recompose
    # -------------------------------------------------------------------------
    def _find_asset_spec_and_file(ldir: Path, asset_id: str) -> tuple[Any, Path]:
        s3_dir = ldir / "stage3_audio_storyboard"
        s4_assets = ldir / "stage4_production" / "assets"
        manifest = AssetManifest.model_validate_json((s3_dir / "asset_manifest.json").read_text(encoding="utf-8"))
        spec = next((a for a in manifest.assets if a.asset_id == asset_id), None)
        if not spec:
            raise HTTPException(status_code=404, detail=f"未找到资产 {asset_id}")
        ext_map = {"svg": ".svg", "html_anim": ".html", "remotion_motion": ".tsx"}
        src_file = s4_assets / f"{asset_id}{ext_map.get(spec.asset_type, '.svg')}"
        return spec, src_file

    @app.get("/api/projects/{project_id}/lessons/{lesson_id}/assets/{asset_id}/source")
    async def api_get_asset_source(project_id: str, lesson_id: str, asset_id: str) -> dict[str, Any]:
        _, ldir = _lesson_dir(project_id, lesson_id)
        spec, src_file = _find_asset_spec_and_file(ldir, asset_id)
        return {
            "asset_id": asset_id,
            "asset_type": spec.asset_type,
            "path": str(src_file),
            "code": src_file.read_text(encoding="utf-8") if src_file.exists() else "",
        }

    @app.put("/api/projects/{project_id}/lessons/{lesson_id}/assets/{asset_id}/source")
    async def api_save_asset_source(
        project_id: str,
        lesson_id: str,
        asset_id: str,
        req: SaveAssetSourceRequest,
    ) -> dict[str, Any]:
        pdir, ldir = _lesson_dir(project_id, lesson_id)
        spec, src_file = _find_asset_spec_and_file(ldir, asset_id)

        if spec.asset_type == "svg":
            errs = validate_svg_code(req.code, expected_width=spec.width, expected_height=spec.height)
        elif spec.asset_type == "html_anim":
            errs = validate_html_anim_code(req.code)
        else:
            errs = validate_remotion_tsx_code(req.code)
        if errs:
            raise HTTPException(status_code=422, detail="; ".join(errs))

        async def _worker(job: JobRecord) -> dict[str, Any]:
            cfg = load_app_config(project_dir=pdir)
            llm = _build_llm_client(pdir, cfg)
            media = _build_media_runtime(cfg)
            assets_dir = ldir / "stage4_production" / "assets"
            try:
                job.log(f"正在重新渲染手动修改后的 {asset_id} ({spec.asset_type})...", stage="stage4")
                src_file.parent.mkdir(parents=True, exist_ok=True)
                src_file.write_text(req.code, encoding="utf-8")
                if spec.asset_type == "svg":
                    await media.render_svg(lesson_id, asset_id, req.code, assets_dir)
                elif spec.asset_type == "html_anim":
                    render_ms = max(1000, spec.duration_ms + 150)
                    await media.render_html_frames(
                        lesson_id, asset_id, req.code, render_ms, cfg.video.fps, spec.width, spec.height, assets_dir
                    )
                else:
                    dur_s = max(2.0, min(60.0, round((spec.duration_ms + 100) / 1000.0, 2)))
                    await media.render_remotion_motion(
                        lesson_id, asset_id, req.code, dur_s, spec.title, spec.remotion_style, spec.width, spec.height, cfg.video.fps, assets_dir
                    )
                if req.recompose:
                    job.log("单镜渲染成功，正在增量重新合成 MP4（复用其余已渲染镜头）...", stage="stage4", progress=70)
                    await run_stage4_production(
                        pdir,
                        lesson_id,
                        cfg,
                        llm,
                        media,
                        force=False,
                        on_progress=lambda m, pct=None: job.log(m, stage="stage4", progress=pct),
                    )
                return {"asset_id": asset_id, "message": f"资产 {asset_id} 源码已保存并完成重绘合成！"}
            finally:
                await media.close()

        try:
            rec = jobs.submit(
                f"lesson:{project_id}:{lesson_id}",
                f"{lesson_id} · 手改源码重绘 {asset_id}",
                _worker,
                kind="redraw",
                priority=10,
                queue_if_busy=True,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return rec.to_dict()

    @app.post("/api/projects/{project_id}/lessons/{lesson_id}/assets/{asset_id}/redraw")
    async def api_redraw_single_asset(
        project_id: str,
        lesson_id: str,
        asset_id: str,
        req: RedrawAssetRequest,
    ) -> dict[str, Any]:
        pdir, ldir = _lesson_dir(project_id, lesson_id)
        spec, _ = _find_asset_spec_and_file(ldir, asset_id)

        async def _worker(job: JobRecord) -> dict[str, Any]:
            cfg = load_app_config(project_dir=pdir)
            llm = _build_llm_client(pdir, cfg)
            media = _build_media_runtime(cfg)
            s2_dir = ldir / "stage2_script"
            s3_dir = ldir / "stage3_audio_storyboard"
            assets_dir = ldir / "stage4_production" / "assets"
            try:
                job.log(f"正在按人工反馈重新设计并渲染单镜 {asset_id}...", stage="stage4")
                rel_kp = RelatedKnowledgePack.model_validate_json((s2_dir / "related_knowledge.json").read_text(encoding="utf-8"))
                audio_m = AudioManifest.model_validate_json((s3_dir / "audio_manifest.json").read_text(encoding="utf-8"))
                sb = Storyboard.model_validate_json((s3_dir / "storyboard.json").read_text(encoding="utf-8"))
                script = LessonScript.model_validate_json((s2_dir / "script_final.json").read_text(encoding="utf-8"))
                alignments: dict[str, ParagraphAlignment] = {}
                for p in script.paragraphs:
                    ap = s3_dir / "alignment" / f"{p.paragraph_id}_alignment.json"
                    if ap.exists():
                        alignments[p.paragraph_id] = ParagraphAlignment.model_validate_json(ap.read_text(encoding="utf-8"))

                scene = next((sc for sc in sb.scenes if sc.scene_id in spec.scene_ids), None)
                cues = _format_scene_timing_cues(scene, audio_m, alignments)
                style_guide = _read_json_if_exists(repo_root / "configs" / "course_style_guide.json") or {}
                kp_lookup = {kp.knowledge_id: kp.model_dump() for kp in rel_kp.target_knowledge}

                # Inject user feedback directly into asset description for this targeted redraw
                tweaked_spec = spec.model_copy(
                    update={"description": f"{spec.description}\n\n【用户人工修改要求（务必落实）】\n{req.feedback}"}
                )
                with audit_context(
                    project_dir=pdir,
                    stage="stage4_redraw",
                    step_id="D1_single_redraw",
                    lesson_id=lesson_id,
                    asset_id=asset_id,
                ):
                    produced = await _produce_single_asset(
                        lesson_id=lesson_id,
                        asset=tweaked_spec,
                        scene=scene,
                        timing_cues=cues,
                        kp_lookup=kp_lookup,
                        style_guide=style_guide,
                        project_assets_dir=assets_dir,
                        max_repair_rounds=cfg.pipeline.max_stage4_asset_repair_rounds,
                        fps=cfg.video.fps,
                        llm=llm,
                        media=media,
                        force=True,
                        enable_vision_qa=cfg.pipeline.enable_vision_qa,
                        on_status=lambda m: job.log(m, stage="stage4"),
                        enable_deterministic_card_templates=False,
                        enable_patch_repair=bool(cfg.pipeline.stage4_patch_repair),
                        repair_reasoning_effort=cfg.pipeline.stage4_repair_reasoning_effort,
                        svg_fallback_rounds=cfg.pipeline.stage4_svg_fallback_rounds,
                    )
                if produced.render_status != "SUCCESS":
                    raise RuntimeError(f"单镜重绘失败：{produced.error_message}")

                if req.recompose:
                    job.log("单镜重绘成功，正在增量重新合成 MP4...", stage="stage4", progress=70)
                    await run_stage4_production(
                        pdir,
                        lesson_id,
                        cfg,
                        llm,
                        media,
                        force=False,
                        on_progress=lambda m, pct=None: job.log(m, stage="stage4", progress=pct),
                    )
                return {"asset_id": asset_id, "message": f"单镜 {asset_id} 已按修改意见重绘并增量合片完成！"}
            finally:
                await media.close()

        try:
            rec = jobs.submit(
                f"lesson:{project_id}:{lesson_id}",
                f"{lesson_id} · AI 重绘 {asset_id}",
                _worker,
                kind="redraw",
                priority=10,
                queue_if_busy=True,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return rec.to_dict()

    # -------------------------------------------------------------------------
    # Local Media Streaming (MP4, WAV, Preview PNGs) & Open Folder
    # -------------------------------------------------------------------------
    @app.get("/api/projects/{project_id}/lessons/{lesson_id}/media/video")
    async def stream_lesson_video(project_id: str, lesson_id: str) -> FileResponse:
        _, ldir = _lesson_dir(project_id, lesson_id)
        mp4 = ldir / "stage4_production" / "delivery" / "lesson.mp4"
        if not mp4.exists():
            raise HTTPException(status_code=404, detail="成片 MP4 尚未生成。")
        return FileResponse(mp4, media_type="video/mp4")

    @app.get("/api/projects/{project_id}/lessons/{lesson_id}/media/narration")
    async def stream_lesson_narration(project_id: str, lesson_id: str) -> FileResponse:
        _, ldir = _lesson_dir(project_id, lesson_id)
        wav = ldir / "stage3_audio_storyboard" / "narration.wav"
        if not wav.exists():
            raise HTTPException(status_code=404, detail="合并配音文件尚未生成。")
        return FileResponse(wav, media_type="audio/wav")

    @app.get("/api/projects/{project_id}/lessons/{lesson_id}/media/audio-para/{paragraph_id}")
    async def stream_paragraph_audio(project_id: str, lesson_id: str, paragraph_id: str) -> FileResponse:
        _, ldir = _lesson_dir(project_id, lesson_id)
        am = _read_json_if_exists(ldir / "stage3_audio_storyboard" / "audio_manifest.json") or {}
        for p in am.get("paragraphs", []):
            if p.get("paragraph_id") == paragraph_id and p.get("audio_path"):
                ap = Path(p["audio_path"])
                if ap.exists():
                    return FileResponse(ap, media_type="audio/wav")
        raise HTTPException(status_code=404, detail=f"未找到段落音频：{paragraph_id}")

    @app.get("/api/projects/{project_id}/lessons/{lesson_id}/media/asset/{rel_path:path}")
    async def serve_lesson_asset(project_id: str, lesson_id: str, rel_path: str) -> FileResponse:
        _, ldir = _lesson_dir(project_id, lesson_id)
        assets_root = ldir / "stage4_production" / "assets"
        try:
            fp = safe_resolve_under(assets_root, rel_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not fp.exists():
            raise HTTPException(status_code=404, detail=f"未找到预览文件：{rel_path}")
        return FileResponse(fp)

    @app.post("/api/projects/{project_id}/lessons/{lesson_id}/open-folder")
    async def api_open_lesson_folder(project_id: str, lesson_id: str) -> dict[str, Any]:
        _, ldir = _lesson_dir(project_id, lesson_id)
        delivery = ldir / "stage4_production" / "delivery"
        target = delivery if delivery.exists() else ldir
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        return {"status": "ok", "path": str(target)}

    return app
