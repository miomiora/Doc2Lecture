"""Stage 3 (Audio-First): 8020 Audio & Alignment -> Pluggable Storyboard (Fast SVG / Pro Hook) -> Timeline & SRT."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from doc2lecture.compilers.timeline_compiler import compile_timeline_and_srt
from doc2lecture.config import AppConfig, get_repo_root
from doc2lecture.engine.gates import GateError, validate_storyboard_and_assets
from doc2lecture.engine.state import (
    LessonStatus,
    TaskStatus,
    compute_inputs_hash,
    mark_step_finished,
    mark_step_running,
)
from doc2lecture.gateways.llm_client import LLMGatewayProtocol
from doc2lecture.gateways.media_gateway import MediaServiceGateway
from doc2lecture.prompts import FAST_STORYBOARD_SYSTEM
from doc2lecture.schemas.stage2 import LessonScript, RelatedKnowledgePack
from doc2lecture.schemas.stage3 import (
    AssetManifest,
    AssetSpec,
    AudioManifest,
    ParagraphAlignment,
    SceneSpec,
    Storyboard,
    Timeline,
    TimelineValidationReport,
    TransitionSpec,
    VisualCategory,
)

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；!?;])")


class _PreSlicedSlot(BaseModel):
    scene_id: str
    sequence: int
    paragraph_ids: list[str]
    knowledge_ids: list[str]
    narration: str
    visual_hint: str
    audio_start_ms: int
    audio_end_ms: int


class _SceneVisualDesignItem(BaseModel):
    scene_id: str
    visual_type: VisualCategory = "concept_diagram"
    title: str
    visual_purpose: str
    visual_description: str
    composition: str
    on_screen_text: list[str] = Field(default_factory=list)
    required_elements: list[str] = Field(default_factory=list)


class _FastStoryboardLLMResponse(BaseModel):
    scenes: list[_SceneVisualDesignItem] = Field(default_factory=list)


def build_deterministic_scene_slots(
    script: LessonScript,
    audio_manifest: AudioManifest,
    alignments: dict[str, ParagraphAlignment],
    max_scene_seconds: float = 24.0,
) -> list[_PreSlicedSlot]:
    """Deterministically partition [0, total_audio_ms] into contiguous scene slots anchored to real speech."""
    para_by_id = {p.paragraph_id: p for p in script.paragraphs}
    audio_paras = audio_manifest.paragraphs
    total_ms = audio_manifest.total_duration_ms
    if total_ms <= 0 and audio_paras:
        total_ms = audio_paras[-1].end_ms + audio_paras[-1].gap_after_ms

    max_span_ms = int(max_scene_seconds * 1000)
    slots: list[_PreSlicedSlot] = []
    seq = 1
    n_paras = len(audio_paras)

    for idx, ap in enumerate(audio_paras):
        sp = para_by_id.get(ap.paragraph_id)
        narration = sp.narration if sp else ap.narration
        kps = sp.related_knowledge_ids if sp else []
        hint = sp.visual_hint if sp else ""

        # Seamless contiguous partition: slot starts at 0 (for idx=0) or previous paragraph boundary,
        # and absorbs trailing gap_after_ms up to next paragraph's start_ms (or total_ms for last paragraph).
        slot_start = 0 if idx == 0 else ap.start_ms
        slot_end = audio_paras[idx + 1].start_ms if idx + 1 < n_paras else total_ms
        span = slot_end - slot_start

        sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(narration.strip()) if s and s.strip()]
        if span <= max_span_ms or len(sentences) <= 1:
            slots.append(
                _PreSlicedSlot(
                    scene_id=f"SCENE-{seq:03d}",
                    sequence=seq,
                    paragraph_ids=[ap.paragraph_id],
                    knowledge_ids=list(kps),
                    narration=narration.strip(),
                    visual_hint=hint,
                    audio_start_ms=slot_start,
                    audio_end_ms=slot_end,
                )
            )
            seq += 1
            continue

        # Long paragraph (> max_scene_seconds): split sentences into K balanced sub-scenes
        num_chunks = max(2, round(span / max_span_ms))
        num_chunks = min(num_chunks, len(sentences))
        total_chars = sum(len(s) for s in sentences)
        target_chars_per_chunk = total_chars / num_chunks

        grouped_sentences: list[str] = []
        buf: list[str] = []
        buf_len = 0
        for s in sentences:
            buf.append(s)
            buf_len += len(s)
            if buf_len >= target_chars_per_chunk and len(grouped_sentences) < num_chunks - 1:
                grouped_sentences.append("".join(buf))
                buf = []
                buf_len = 0
        if buf:
            grouped_sentences.append("".join(buf))

        # Use word-level alignment timestamps when available, else proportional char boundary inside [slot_start, slot_end]
        align = alignments.get(ap.paragraph_id)
        aligned_words = [w for w in (align.words if align else []) if w.aligned and w.end_ms > w.start_ms]
        is_rel = bool(
            aligned_words
            and ap.start_ms > 500
            and aligned_words[0].start_ms < ap.start_ms
            and aligned_words[-1].end_ms <= (ap.end_ms - ap.start_ms) + 200
        )
        w_offset = ap.start_ms if is_rel else 0

        cursor_ms = slot_start
        cum_chars = 0
        for c_idx, chunk_text in enumerate(grouped_sentences):
            cum_chars += len(chunk_text)
            if c_idx == len(grouped_sentences) - 1:
                c_end_ms = slot_end
            else:
                ratio = cum_chars / max(total_chars, 1)
                if aligned_words:
                    w_pos = min(len(aligned_words) - 1, max(0, round(ratio * len(aligned_words)) - 1))
                    candidate_ms = aligned_words[w_pos].end_ms + w_offset
                    c_end_ms = max(cursor_ms + 2000, min(slot_end - 2000, candidate_ms))
                else:
                    c_end_ms = max(cursor_ms + 2000, min(slot_end - 2000, slot_start + round(span * ratio)))

            slots.append(
                _PreSlicedSlot(
                    scene_id=f"SCENE-{seq:03d}",
                    sequence=seq,
                    paragraph_ids=[ap.paragraph_id],
                    knowledge_ids=list(kps),
                    narration=chunk_text,
                    visual_hint=hint,
                    audio_start_ms=cursor_ms,
                    audio_end_ms=c_end_ms,
                )
            )
            cursor_ms = c_end_ms
            seq += 1

    return slots


class StoryboardStrategy(ABC):
    """Pluggable strategy interface supporting Fast (Static/SVG) and Pro (HTML/Remotion) modes."""

    @abstractmethod
    async def generate(
        self,
        lesson_id: str,
        script: LessonScript,
        related_kp: RelatedKnowledgePack,
        audio_manifest: AudioManifest,
        alignments: dict[str, ParagraphAlignment],
        style_guide: dict[str, Any],
        config: AppConfig,
        llm: LLMGatewayProtocol,
    ) -> tuple[Storyboard, AssetManifest]: ...


class FastSvgStoryboardStrategy(StoryboardStrategy):
    """Production-ready Fast mode: pre-sliced real-time scene slots + structured SVG visual design."""

    async def generate(
        self,
        lesson_id: str,
        script: LessonScript,
        related_kp: RelatedKnowledgePack,
        audio_manifest: AudioManifest,
        alignments: dict[str, ParagraphAlignment],
        style_guide: dict[str, Any],
        config: AppConfig,
        llm: LLMGatewayProtocol,
    ) -> tuple[Storyboard, AssetManifest]:
        slots = build_deterministic_scene_slots(
            script=script,
            audio_manifest=audio_manifest,
            alignments=alignments,
            max_scene_seconds=config.pipeline.max_scene_seconds_fast,
        )
        slots_payload = [s.model_dump() for s in slots]
        prompt = (
            f"课程 ID：{lesson_id}（标题：{script.title}）\n"
            f"视觉风格规范摘要：{json.dumps(style_guide.get('layout_rules', []), ensure_ascii=False)}\n\n"
            f"本课关联知识点详情：\n{related_kp.model_dump_json(indent=2)}\n\n"
            f"已绑定真实配音毫秒区间的预设镜头槽位（共 {len(slots)} 个，请逐一设计画面）：\n"
            f"{json.dumps(slots_payload, ensure_ascii=False, indent=2)}"
        )
        llm_resp = await llm.complete_structured(
            role="storyboard_designer",
            system_prompt=FAST_STORYBOARD_SYSTEM,
            user_prompt=prompt,
            response_model=_FastStoryboardLLMResponse,
        )
        design_by_sid = {item.scene_id: item for item in llm_resp.scenes}

        scenes: list[SceneSpec] = []
        assets: list[AssetSpec] = []
        total_scenes = len(slots)

        for idx, slot in enumerate(slots):
            design = design_by_sid.get(slot.scene_id)
            asset_id = f"ASSET-{slot.sequence:03d}"

            v_type: VisualCategory = design.visual_type if design else ("title_card" if idx == 0 else "concept_diagram")
            title = design.title if (design and design.title) else f"{script.title} - 镜头 {slot.sequence}"
            v_purpose = design.visual_purpose if design else f"可视化讲解段落 {', '.join(slot.paragraph_ids)}"
            v_desc = design.visual_description if design else (slot.visual_hint or slot.narration[:80])
            comp = design.composition if design else "顶部标题栏，中部核心结构化示意图卡片，底部预留 140px 字幕安全区"
            screen_txt = design.on_screen_text if (design and design.on_screen_text) else [title]
            req_elems = design.required_elements if (design and design.required_elements) else screen_txt

            trans = (
                TransitionSpec(type="cut", duration_ms=0)
                if idx == total_scenes - 1
                else TransitionSpec(
                    type=config.pipeline.default_transition_type,
                    duration_ms=config.pipeline.default_transition_ms,
                )
            )
            scenes.append(
                SceneSpec(
                    scene_id=slot.scene_id,
                    sequence=slot.sequence,
                    paragraph_ids=slot.paragraph_ids,
                    knowledge_ids=slot.knowledge_ids,
                    narration=slot.narration,
                    audio_start_ms=slot.audio_start_ms,
                    audio_end_ms=slot.audio_end_ms,
                    visual_type=v_type,
                    visual_purpose=v_purpose,
                    visual_description=v_desc,
                    composition=comp,
                    on_screen_text=screen_txt,
                    asset_ids=[asset_id],
                    transition_out=trans,
                )
            )
            assets.append(
                AssetSpec(
                    asset_id=asset_id,
                    scene_ids=[slot.scene_id],
                    asset_type="svg",
                    visual_type=v_type,
                    title=title,
                    description=v_desc,
                    composition=comp,
                    required_elements=req_elems,
                    on_screen_text=screen_txt,
                    knowledge_ids=slot.knowledge_ids,
                    duration_ms=slot.audio_end_ms - slot.audio_start_ms,
                    width=config.video.width,
                    height=config.video.height,
                )
            )

        total_ms = slots[-1].audio_end_ms if slots else audio_manifest.total_duration_ms
        storyboard = Storyboard(
            lesson_id=lesson_id,
            mode="fast",
            total_audio_ms=total_ms,
            scenes=scenes,
        )
        manifest = AssetManifest(lesson_id=lesson_id, assets=assets)
        return storyboard, manifest


class ProDynamicStoryboardStrategy(StoryboardStrategy):
    """Reserved extension hook for Pro mode (HTML window.renderAt + 8024 Remotion motion clips)."""

    async def generate(
        self,
        lesson_id: str,
        script: LessonScript,
        related_kp: RelatedKnowledgePack,
        audio_manifest: AudioManifest,
        alignments: dict[str, ParagraphAlignment],
        style_guide: dict[str, Any],
        config: AppConfig,
        llm: LLMGatewayProtocol,
    ) -> tuple[Storyboard, AssetManifest]:
        raise NotImplementedError(
            "Pro dynamic storyboard mode (HTML renderAt + 8024 Remotion TSX generation) is reserved "
            "as an extension interface in this prototype. Set `pipeline.storyboard_mode: fast` or pass `--mode fast`."
        )


def get_storyboard_strategy(mode: str) -> StoryboardStrategy:
    if mode == "fast":
        return FastSvgStoryboardStrategy()
    if mode == "pro":
        return ProDynamicStoryboardStrategy()
    raise ValueError(f"Unknown storyboard_mode: {mode}")


async def run_stage3_audio_and_storyboard(
    project_dir: Path,
    lesson_id: str,
    config: AppConfig,
    llm: LLMGatewayProtocol,
    media: MediaServiceGateway,
    mode_override: str | None = None,
    accept_audio_review: bool = False,
    force: bool = False,
) -> tuple[AudioManifest, Storyboard, AssetManifest, Timeline, TimelineValidationReport]:
    lesson_dir = project_dir / "lessons" / lesson_id
    s2_dir = lesson_dir / "stage2_script"
    s3_dir = lesson_dir / "stage3_audio_storyboard"
    s3_dir.mkdir(parents=True, exist_ok=True)

    script_path = s2_dir / "script_final.json"
    rel_kp_path = s2_dir / "related_knowledge.json"
    if not script_path.exists():
        raise FileNotFoundError(f"Stage 2 output missing: {script_path}. Run Stage 2 first.")

    l_status = LessonStatus.load_or_create(project_dir.name, lesson_id, lesson_dir)
    if accept_audio_review:
        l_status.audio_review_accepted = True
        l_status.save(lesson_dir)

    script = LessonScript.model_validate_json(script_path.read_text(encoding="utf-8"))
    related_kp = RelatedKnowledgePack.model_validate_json(rel_kp_path.read_text(encoding="utf-8"))
    mode = mode_override or config.pipeline.storyboard_mode

    # -------------------------------------------------------------------------
    # C1 (Audio-First): Call 8020 /audio/pipeline -> Real durations + Word Alignments
    # -------------------------------------------------------------------------
    audio_manifest_path = s3_dir / "audio_manifest.json"
    verify_path = s3_dir / "transcript_verify.json"
    c1_hash = compute_inputs_hash(
        [script_path],
        {"voice_id": config.tts.voice_id, "gap_ms": config.tts.gap_ms},
    )
    c1_step = l_status.steps.get("C1_audio_pipeline")

    if not force and c1_step and c1_step.can_skip(c1_hash):
        audio_manifest = AudioManifest.model_validate_json(audio_manifest_path.read_text(encoding="utf-8"))
        alignments: dict[str, ParagraphAlignment] = {}
        for p in script.paragraphs:
            ap = s3_dir / "alignment" / f"{p.paragraph_id}_alignment.json"
            if ap.exists():
                alignments[p.paragraph_id] = ParagraphAlignment.model_validate_json(ap.read_text(encoding="utf-8"))
    else:
        rec_c1 = mark_step_running(l_status.steps, "C1_audio_pipeline", [script_path], c1_hash)
        l_status.current_stage = "stage3_audio"
        l_status.save(lesson_dir)

        audio_manifest, verify_report, alignments = await media.run_audio_pipeline(
            lesson_id=lesson_id,
            paragraphs=script.paragraphs,
            voice_id=config.tts.voice_id,
            gap_ms=config.tts.gap_ms,
            reuse_raw=config.tts.reuse_raw,
            archive_dir=s3_dir,
        )

        # Enforce hard audio gates from toolchain rules
        failed_pids = [p.paragraph_id for p in audio_manifest.paragraphs if p.status == "FAILED"]
        if failed_pids:
            msg = f"8020 reported FAILED audio paragraphs: {failed_pids}"
            mark_step_finished(rec_c1, TaskStatus.FAILED, error_message=msg)
            l_status.save(lesson_dir)
            raise GateError("C1_audio_status", [msg])

        if verify_report.transcript_recommendation == "regenerate":
            msg = f"8020 ASR verification recommends regenerate: {verify_report.term_mismatches}"
            mark_step_finished(rec_c1, TaskStatus.FAILED, [audio_manifest_path, verify_path], error_message=msg)
            l_status.save(lesson_dir)
            raise GateError("C1_audio_asr_regenerate", [msg])

        if verify_report.transcript_recommendation == "manual_review" and not l_status.audio_review_accepted:
            msg = (
                f"8020 ASR reported `manual_review` (term_mismatches={verify_report.term_mismatches}). "
                f"Listen to {s3_dir / 'narration.wav'} and re-run with `--accept-audio-review` if acceptable."
            )
            mark_step_finished(rec_c1, TaskStatus.NEEDS_REVIEW, [audio_manifest_path, verify_path], error_message=msg)
            l_status.current_stage = "stage3_audio_needs_review"
            l_status.unresolved_issues = [msg]
            l_status.save(lesson_dir)
            raise GateError("C1_audio_manual_review", [msg])

        mark_step_finished(rec_c1, TaskStatus.SUCCESS, [audio_manifest_path, verify_path])
        l_status.save(lesson_dir)

    # -------------------------------------------------------------------------
    # C2 + C3: Storyboard Design (Fast / Pro) + Deterministic Timeline & SRT Compilation
    # -------------------------------------------------------------------------
    style_path = get_repo_root() / "configs" / "course_style_guide.json"
    style_guide = json.loads(style_path.read_text(encoding="utf-8")) if style_path.exists() else {}

    sb_json_path = s3_dir / "storyboard.json"
    sb_md_path = s3_dir / "storyboard.md"
    asset_manifest_path = s3_dir / "asset_manifest.json"
    timeline_path = s3_dir / "timeline.json"
    srt_path = s3_dir / "lesson.srt"
    tl_val_path = s3_dir / "timeline_validation.json"

    c2_hash = compute_inputs_hash(
        [script_path, audio_manifest_path, rel_kp_path, style_path],
        {"mode": mode, "trans_type": config.pipeline.default_transition_type, "trans_ms": config.pipeline.default_transition_ms},
    )
    c2_step = l_status.steps.get("C2_storyboard_and_timeline")
    if not force and c2_step and c2_step.can_skip(c2_hash):
        storyboard = Storyboard.model_validate_json(sb_json_path.read_text(encoding="utf-8"))
        manifest = AssetManifest.model_validate_json(asset_manifest_path.read_text(encoding="utf-8"))
        timeline = Timeline.model_validate_json(timeline_path.read_text(encoding="utf-8"))
        tl_val = TimelineValidationReport.model_validate_json(tl_val_path.read_text(encoding="utf-8"))
        return audio_manifest, storyboard, manifest, timeline, tl_val

    rec_c2 = mark_step_running(
        l_status.steps,
        "C2_storyboard_and_timeline",
        [script_path, audio_manifest_path, rel_kp_path],
        c2_hash,
    )
    l_status.current_stage = "stage3_storyboard"
    l_status.save(lesson_dir)

    strategy = get_storyboard_strategy(mode)
    storyboard, manifest = await strategy.generate(
        lesson_id=lesson_id,
        script=script,
        related_kp=related_kp,
        audio_manifest=audio_manifest,
        alignments=alignments,
        style_guide=style_guide,
        config=config,
        llm=llm,
    )

    sb_errs = validate_storyboard_and_assets(script, storyboard, manifest)
    if sb_errs:
        mark_step_finished(rec_c2, TaskStatus.FAILED, error_message="; ".join(sb_errs))
        l_status.save(lesson_dir)
        raise GateError("C2_storyboard_gate", sb_errs)

    narration_by_pid = {p.paragraph_id: p.narration for p in script.paragraphs}
    timeline, _, srt_text, tl_val = compile_timeline_and_srt(
        storyboard=storyboard,
        audio_manifest=audio_manifest,
        alignments=alignments,
        narration_by_pid=narration_by_pid,
        produced_assets=None,
        profile=config.video.profile,
        subtitle_mode=config.video.subtitle_mode,
        max_subtitle_chars=config.video.max_subtitle_chars_per_line,
    )
    if not tl_val.is_valid:
        mark_step_finished(rec_c2, TaskStatus.FAILED, error_message="; ".join(tl_val.errors))
        l_status.save(lesson_dir)
        raise GateError("C3_timeline_compiler_gate", tl_val.errors)

    sb_json_path.write_text(storyboard.model_dump_json(indent=2), encoding="utf-8")
    sb_md_path.write_text(storyboard.to_markdown(), encoding="utf-8")
    asset_manifest_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
    timeline_path.write_text(timeline.model_dump_json(indent=2), encoding="utf-8")
    srt_path.write_text(srt_text, encoding="utf-8")
    tl_val_path.write_text(tl_val.model_dump_json(indent=2), encoding="utf-8")

    mark_step_finished(
        rec_c2,
        TaskStatus.SUCCESS,
        [sb_json_path, sb_md_path, asset_manifest_path, timeline_path, srt_path, tl_val_path],
    )
    l_status.unresolved_issues = []
    l_status.current_stage = "stage3_completed"
    l_status.save(lesson_dir)
    return audio_manifest, storyboard, manifest, timeline, tl_val
