"""Stage 3 (Audio-First): Local Qwen3-TTS/ASR Audio & Alignment -> Pluggable Storyboard (Fast SVG / Pro Dynamic) -> Timeline & SRT."""

from __future__ import annotations

import json
import math
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, Field

from doc2lecture.compilers.timeline_compiler import (
    align_paragraph_subtitles,
    align_text_segments,
    compile_timeline_and_srt,
)
from doc2lecture.config import AppConfig, get_repo_root
from doc2lecture.engine.gates import GateError, validate_storyboard_and_assets
from doc2lecture.engine.observability import audit_context, local_engine_fingerprint, write_lesson_usage_report
from doc2lecture.engine.state import (
    LessonStatus,
    TaskStatus,
    compute_inputs_hash,
    mark_step_finished,
    mark_step_running,
)
from doc2lecture.gateways.llm_client import LLMGatewayProtocol
from doc2lecture.gateways.media_gateway import MediaEnvironmentError, MediaServiceGateway
from doc2lecture.prompts import FAST_STORYBOARD_SYSTEM, PRO_STORYBOARD_SYSTEM
from doc2lecture.schemas.stage2 import LessonScript, RelatedKnowledgePack
from doc2lecture.schemas.stage3 import (
    AssetManifest,
    AssetSpec,
    AssetType,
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


class _ClauseBeat(BaseModel):
    start_s: float
    end_s: float
    text: str


class _PreSlicedSlot(BaseModel):
    scene_id: str
    sequence: int
    paragraph_ids: list[str]
    knowledge_ids: list[str]
    narration: str
    visual_hint: str
    audio_start_ms: int
    audio_end_ms: int
    speech_beats: list[_ClauseBeat] = Field(default_factory=list)


class _SceneVisualDesignItem(BaseModel):
    scene_id: str
    visual_type: VisualCategory = "concept_diagram"
    title: str
    visual_description: str
    composition: str
    on_screen_text: list[str] = Field(default_factory=list)


class _FastStoryboardLLMResponse(BaseModel):
    scenes: list[_SceneVisualDesignItem] = Field(default_factory=list)


class _ProSceneVisualDesignItem(BaseModel):
    scene_id: str
    visual_type: VisualCategory = "concept_diagram"
    asset_type: AssetType = "html_anim"
    title: str
    visual_description: str
    composition: str
    motion_plan: str = ""
    on_screen_text: list[str] = Field(default_factory=list)


class _ProStoryboardLLMResponse(BaseModel):
    scenes: list[_ProSceneVisualDesignItem] = Field(default_factory=list)


def _partition_sentences_by_duration(
    sentence_spans: list[tuple[int, int, str]],
    max_span_ms: int,
) -> list[list[tuple[int, int, str]]]:
    """Group aligned whole sentences into balanced contiguous chunks bounded by real audio duration."""
    if len(sentence_spans) <= 1:
        return [sentence_spans] if sentence_spans else []

    total_span = max(1, sentence_spans[-1][1] - sentence_spans[0][0])
    num_chunks = min(len(sentence_spans), max(2, math.ceil(total_span / max(max_span_ms, 1000))))

    # Dynamic programming minimizing worst-case deviation from balanced target chunk duration
    # while strongly discouraging chunks exceeding max_span_ms.
    n = len(sentence_spans)
    target_ms = total_span / float(num_chunks)
    inf = float("inf")
    dp = [[inf] * (n + 1) for _ in range(num_chunks + 1)]
    parent = [[-1] * (n + 1) for _ in range(num_chunks + 1)]
    dp[0][0] = 0.0

    for k in range(1, num_chunks + 1):
        for j in range(k, n - (num_chunks - k) + 1):
            for i in range(k - 1, j):
                if dp[k - 1][i] == inf:
                    continue
                seg_dur = max(1, sentence_spans[j - 1][1] - sentence_spans[i][0])
                overflow = max(0, seg_dur - max_span_ms)
                underflow = max(0, 3500 - seg_dur)
                cost = (seg_dur - target_ms) ** 2 + (overflow * 4.0) ** 2 + (underflow * 2.0) ** 2
                cand = dp[k - 1][i] + cost
                if cand < dp[k][j]:
                    dp[k][j] = cand
                    parent[k][j] = i

    groups: list[list[tuple[int, int, str]]] = []
    cur = n
    for k in range(num_chunks, 0, -1):
        prev = parent[k][cur]
        if prev < 0:
            break
        groups.append(sentence_spans[prev:cur])
        cur = prev
    groups.reverse()
    return [g for g in groups if g]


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

    # Pre-align clause spans per paragraph once (sentence boundaries never merge across periods)
    all_clause_spans: dict[str, list[tuple[int, int, str]]] = {}
    for ap in audio_paras:
        sp = para_by_id.get(ap.paragraph_id)
        txt = (sp.narration if sp else ap.narration).strip()
        all_clause_spans[ap.paragraph_id] = align_paragraph_subtitles(
            ap, txt, alignments.get(ap.paragraph_id), max_chars_per_line=26
        )

    for idx, ap in enumerate(audio_paras):
        sp = para_by_id.get(ap.paragraph_id)
        narration = (sp.narration if sp else ap.narration).strip()
        kps = sp.related_knowledge_ids if sp else []
        hint = sp.visual_hint if sp else ""

        # Seamless contiguous partition: slot starts at 0 (for idx=0) or previous paragraph boundary,
        # and absorbs trailing gap_after_ms up to next paragraph's start_ms (or total_ms for last paragraph).
        slot_start = 0 if idx == 0 else ap.start_ms
        slot_end = audio_paras[idx + 1].start_ms if idx + 1 < n_paras else total_ms
        span = slot_end - slot_start

        sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(narration) if s and s.strip()]
        if span <= max_span_ms or len(sentences) <= 1:
            slots.append(
                _PreSlicedSlot(
                    scene_id=f"SCENE-{seq:03d}",
                    sequence=seq,
                    paragraph_ids=[ap.paragraph_id],
                    knowledge_ids=list(kps),
                    narration=narration,
                    visual_hint=hint,
                    audio_start_ms=slot_start,
                    audio_end_ms=slot_end,
                )
            )
            seq += 1
            continue

        # Long paragraph (> max_scene_seconds): align whole sentences to real audio FIRST, then
        # partition along exact natural inter-sentence pauses so scene.narration == spoken audio 100%.
        align = alignments.get(ap.paragraph_id)
        sentence_spans = align_text_segments(ap, sentences, align)
        grouped = _partition_sentences_by_duration(sentence_spans, max_span_ms)
        if len(grouped) <= 1:
            slots.append(
                _PreSlicedSlot(
                    scene_id=f"SCENE-{seq:03d}",
                    sequence=seq,
                    paragraph_ids=[ap.paragraph_id],
                    knowledge_ids=list(kps),
                    narration=narration,
                    visual_hint=hint,
                    audio_start_ms=slot_start,
                    audio_end_ms=slot_end,
                )
            )
            seq += 1
            continue

        cursor_ms = slot_start
        n_groups = len(grouped)
        for c_idx, grp in enumerate(grouped):
            chunk_text = "".join(seg_txt for _, _, seg_txt in grp).strip()
            if c_idx == n_groups - 1:
                c_end_ms = slot_end
            else:
                # Cut right at the midpoint of the natural speech pause between adjacent sentences
                prev_end_ms = grp[-1][1]
                next_start_ms = grouped[c_idx + 1][0][0]
                mid_pause = (prev_end_ms + next_start_ms) // 2 if next_start_ms >= prev_end_ms else prev_end_ms
                min_end = cursor_ms + 500
                max_end = slot_end - (n_groups - 1 - c_idx) * 500
                c_end_ms = max(min_end, min(max_end, mid_pause))

            scoped_hint = (
                f"[长段拆分为第 {c_idx + 1}/{n_groups} 镜；仅绘制本镜 speech_beats 讲到的内容，严禁提前剧透后续镜头] {hint}"
                if hint
                else ""
            )
            slots.append(
                _PreSlicedSlot(
                    scene_id=f"SCENE-{seq:03d}",
                    sequence=seq,
                    paragraph_ids=[ap.paragraph_id],
                    knowledge_ids=list(kps),
                    narration=chunk_text,
                    visual_hint=scoped_hint,
                    audio_start_ms=cursor_ms,
                    audio_end_ms=c_end_ms,
                )
            )
            cursor_ms = c_end_ms
            seq += 1

    # Attach exact relative-second clause beats owned by each slot (majority overlap prevents boundary bleed)
    for slot in slots:
        beats: list[_ClauseBeat] = []
        for pid in slot.paragraph_ids:
            for c_start, c_end, c_txt in all_clause_spans.get(pid, []):
                clause_dur = max(1, c_end - c_start)
                overlap_s = max(slot.audio_start_ms, c_start)
                overlap_e = min(slot.audio_end_ms, c_end)
                overlap_dur = overlap_e - overlap_s
                if overlap_dur >= max(120, int(clause_dur * 0.45)):
                    rel_s = round(max(0.0, (overlap_s - slot.audio_start_ms) / 1000.0), 2)
                    rel_e = round(max(rel_s + 0.1, (overlap_e - slot.audio_start_ms) / 1000.0), 2)
                    beats.append(_ClauseBeat(start_s=rel_s, end_s=rel_e, text=c_txt))
        slot.speech_beats = beats

    return slots


def _serialize_slots_compact(slots: list[_PreSlicedSlot], *, pro_mode: bool) -> str:
    """Serialize pre-sliced slots compactly without duplicating full narration when speech_beats are present."""
    compact_items: list[dict[str, Any]] = []
    for s in slots:
        item: dict[str, Any] = {
            "scene_id": s.scene_id,
            "paragraph_ids": s.paragraph_ids,
            "knowledge_ids": s.knowledge_ids,
            "duration_s": round(max(0.1, (s.audio_end_ms - s.audio_start_ms) / 1000.0), 2),
        }
        if s.visual_hint:
            item["visual_hint"] = s.visual_hint
        if pro_mode and s.speech_beats:
            item["speech_beats"] = [[b.start_s, b.end_s, b.text] for b in s.speech_beats]
        else:
            item["narration"] = s.narration
        compact_items.append(item)
    return json.dumps(compact_items, ensure_ascii=False, separators=(",", ":"))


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
        slots_json = _serialize_slots_compact(slots, pro_mode=False)
        kp_json = json.dumps(related_kp.model_dump(), ensure_ascii=False, separators=(",", ":"))
        rules_json = json.dumps(style_guide.get("layout_rules", []), ensure_ascii=False, separators=(",", ":"))
        prompt = (
            f"课程 ID：{lesson_id}（标题：{script.title}）\n"
            f"视觉风格规范摘要：{rules_json}\n\n"
            f"本课关联知识点详情：\n{kp_json}\n\n"
            f"已绑定真实配音时长的预设镜头槽位（共 {len(slots)} 个，请逐一设计画面）：\n"
            f"{slots_json}"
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
            v_purpose = title
            v_desc = design.visual_description if design else (slot.visual_hint or slot.narration[:80])
            comp = design.composition if design else "顶部标题栏，中部核心结构化示意图卡片，底部预留 140px 字幕安全区"
            screen_txt = design.on_screen_text if (design and design.on_screen_text) else [title]
            req_elems: list[str] = []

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
    """Pro mode: pre-sliced real-time scene slots + dynamic Remotion (motion_render) & HTML renderAt (visual_render) storyboard."""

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
            max_scene_seconds=min(config.pipeline.max_scene_seconds_pro, 55.0),
        )
        slots_json = _serialize_slots_compact(slots, pro_mode=True)
        kp_json = json.dumps(related_kp.model_dump(), ensure_ascii=False, separators=(",", ":"))
        rules_json = json.dumps(style_guide.get("layout_rules", []), ensure_ascii=False, separators=(",", ":"))
        prompt = (
            f"课程 ID：{lesson_id}（标题：{script.title}）\n"
            f"视觉风格规范摘要：{rules_json}\n\n"
            f"本课关联知识点详情：\n{kp_json}\n\n"
            f"已绑定真实配音节拍的预设镜头槽位（共 {len(slots)} 个；speech_beats 格式为 [start_s,end_s,text]，请为每个槽位设计 Pro 动态画面与 motion_plan）：\n"
            f"{slots_json}"
        )
        llm_resp = await llm.complete_structured(
            role="storyboard_designer",
            system_prompt=PRO_STORYBOARD_SYSTEM,
            user_prompt=prompt,
            response_model=_ProStoryboardLLMResponse,
        )
        design_by_sid = {item.scene_id: item for item in llm_resp.scenes}

        scenes: list[SceneSpec] = []
        assets: list[AssetSpec] = []
        total_scenes = len(slots)
        remotion_count = 0
        max_remotion_scenes = 4

        for idx, slot in enumerate(slots):
            design = design_by_sid.get(slot.scene_id)
            asset_id = f"ASSET-{slot.sequence:03d}"

            v_type: VisualCategory = design.visual_type if design else ("title_card" if idx == 0 else "concept_diagram")
            title = design.title if (design and design.title) else f"{script.title} - 镜头 {slot.sequence}"
            v_purpose = title
            v_desc = design.visual_description if design else (slot.visual_hint or slot.narration[:80])
            comp = design.composition if design else "顶部标题栏，中部核心动态图解卡片，底部预留 140px 字幕安全区"
            motion_plan = (
                design.motion_plan
                if (design and design.motion_plan)
                else "0~2s 标题与核心卡片错峰入场；中段依次点亮关键节点并沿连线传输数据脉冲；尾段高亮总结保持柔和微光流动"
            )
            screen_txt = design.on_screen_text if (design and design.on_screen_text) else [title]
            req_elems: list[str] = []

            base_span = slot.audio_end_ms - slot.audio_start_ms
            if idx < total_scenes - 1:
                raw_t_type = config.pipeline.default_transition_type
                raw_t_ms = config.pipeline.default_transition_ms
                if raw_t_type == "cut" or raw_t_ms <= 0:
                    trans = TransitionSpec(type="cut", duration_ms=0)
                    t_ms = 0
                else:
                    next_span = slots[idx + 1].audio_end_ms - slots[idx + 1].audio_start_ms
                    max_safe_t = min(1000, max(0, base_span // 3), max(0, next_span // 3))
                    t_ms = min(raw_t_ms, max_safe_t)
                    if t_ms < 100:
                        trans = TransitionSpec(type="cut", duration_ms=0)
                        t_ms = 0
                    else:
                        trans = TransitionSpec(type=raw_t_type, duration_ms=t_ms)
                scene_render_ms = (slots[idx + 1].audio_start_ms - slot.audio_start_ms) + t_ms
            else:
                trans = TransitionSpec(type="cut", duration_ms=0)
                scene_render_ms = base_span

            chosen_type: AssetType = design.asset_type if design else "html_anim"
            is_edge_card = (v_type == "title_card" and idx == 0) or (
                v_type == "summary_card" and idx == total_scenes - 1
            )
            if config.pipeline.enable_deterministic_card_templates and is_edge_card:
                chosen_type = "html_anim"
            elif chosen_type == "remotion_motion":
                if scene_render_ms > 58_000 or remotion_count >= max_remotion_scenes:
                    chosen_type = "html_anim"
                else:
                    remotion_count += 1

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
                    visual_description=f"{v_desc}\n[动效节拍] {motion_plan}",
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
                    asset_type=chosen_type,
                    visual_type=v_type,
                    title=title,
                    description=v_desc,
                    composition=comp,
                    required_elements=req_elems,
                    on_screen_text=screen_txt,
                    knowledge_ids=slot.knowledge_ids,
                    duration_ms=scene_render_ms,
                    width=config.video.width,
                    height=config.video.height,
                    motion_plan=motion_plan,
                )
            )

        # Ensure at least one complex interactive mechanism scene uses Remotion if a suitable candidate exists
        _interactive_visual_types = {"motion_clip", "flowchart", "sequence", "code_walkthrough", "architecture"}
        if remotion_count == 0 and assets:
            preferred = [
                a
                for a in assets
                if 6_000 <= a.duration_ms <= 58_000
                and a.visual_type in _interactive_visual_types
                and not (
                    config.pipeline.enable_deterministic_card_templates
                    and a.visual_type in ("title_card", "summary_card")
                )
            ]
            if preferred:
                preferred[0].asset_type = "remotion_motion"

        total_ms = slots[-1].audio_end_ms if slots else audio_manifest.total_duration_ms
        storyboard = Storyboard(
            lesson_id=lesson_id,
            mode="pro",
            total_audio_ms=total_ms,
            scenes=scenes,
        )
        manifest = AssetManifest(lesson_id=lesson_id, assets=assets)
        return storyboard, manifest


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
    on_progress: Callable[[str, int | None], None] | None = None,
) -> tuple[AudioManifest, Storyboard, AssetManifest, Timeline, TimelineValidationReport]:
    def _emit(msg: str, pct: int | None = None) -> None:
        if on_progress:
            try:
                on_progress(msg, pct)
            except Exception:
                pass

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
        c1_existing = l_status.steps.get("C1_audio_pipeline")
        if (
            c1_existing
            and c1_existing.status == TaskStatus.NEEDS_REVIEW
            and (s3_dir / "audio_manifest.json").exists()
            and (s3_dir / "narration.wav").exists()
        ):
            c1_existing.status = TaskStatus.SUCCESS
            c1_existing.error_message = ""
        l_status.save(lesson_dir)

    script = LessonScript.model_validate_json(script_path.read_text(encoding="utf-8"))
    related_kp = RelatedKnowledgePack.model_validate_json(rel_kp_path.read_text(encoding="utf-8"))
    mode = mode_override or config.pipeline.storyboard_mode

    # -------------------------------------------------------------------------
    # C1 (Audio-First): Run TTS/ASR audio pipeline (Local GPU or Online API) -> Real durations + Alignments
    # -------------------------------------------------------------------------
    audio_manifest_path = s3_dir / "audio_manifest.json"
    verify_path = s3_dir / "transcript_verify.json"
    pdict_path = get_repo_root() / "configs" / "pronunciation_dict.json"
    eff_voice = config.tts.resolve_voice()
    eff_tts_model = config.tts.resolve_model()
    eff_asr_model = config.asr.resolve_model()
    c1_hash = compute_inputs_hash(
        [script_path, pdict_path],
        {
            "tts_provider": config.tts.provider,
            "tts_model": eff_tts_model,
            "voice_id": eff_voice,
            "tts_speed": round(float(config.tts.speed or 1.0), 3),
            "gap_ms": config.tts.gap_ms,
            "asr_provider": config.asr.provider,
            "asr_model": eff_asr_model,
        },
    )
    c1_step = l_status.steps.get("C1_audio_pipeline")

    if not force and c1_step and c1_step.can_skip(c1_hash):
        audio_manifest = AudioManifest.model_validate_json(audio_manifest_path.read_text(encoding="utf-8"))
        alignments: dict[str, ParagraphAlignment] = {}
        for p in script.paragraphs:
            ap = s3_dir / "alignment" / f"{p.paragraph_id}_alignment.json"
            if ap.exists():
                alignments[p.paragraph_id] = ParagraphAlignment.model_validate_json(ap.read_text(encoding="utf-8"))
        _emit(f"[C1] 命中配音与对齐缓存（共 {len(audio_manifest.paragraphs)} 段，总长 {audio_manifest.total_duration_ms / 1000:.1f}s）", 55)
    else:
        preflight_s3 = getattr(media, "ensure_stage3_environment", None)
        if preflight_s3 is not None:
            _emit("[体检] 正在校验 Stage 3A 配音与音频处理环境（FFmpeg / TTS / ASR）...", 8)
            try:
                await preflight_s3()
            except MediaEnvironmentError as env_exc:
                _emit(f"⛔ {env_exc}", 8)
                raise
            _emit("[体检] Stage 3A 配音与音频环境就绪", 12)

        tts_desc = (
            f"本地 GPU Qwen3-TTS（音色 {eff_voice}）"
            if config.tts.is_local()
            else f"线上 TTS [{config.tts.provider}/{eff_tts_model}]（音色 {eff_voice}）"
        )
        asr_desc = (
            "本地 Qwen3-ASR + 词级强制对齐"
            if config.asr.is_local()
            else ("跳过 ASR（按段落精确时间轴切分）" if config.asr.is_disabled() else f"线上 ASR [{config.asr.provider}/{eff_asr_model}]")
        )
        _emit(
            f"[C1] 正在调用 {tts_desc} 逐段合成配音（共 {len(script.paragraphs)} 段）→ 响度合并 → {asr_desc}...",
            15,
        )
        rec_c1 = mark_step_running(l_status.steps, "C1_audio_pipeline", [script_path], c1_hash)
        l_status.current_stage = "stage3_audio"
        l_status.save(lesson_dir)

        audio_manifest, verify_report, alignments = await media.run_audio_pipeline(
            lesson_id=lesson_id,
            paragraphs=script.paragraphs,
            voice_id=eff_voice,
            gap_ms=config.tts.gap_ms,
            reuse_raw=config.tts.reuse_raw,
            archive_dir=s3_dir,
        )
        vram_note = "，已自动释放显存" if (config.tts.is_local() or config.asr.is_local()) else ""
        _emit(
            f"[C1] 配音与对齐完成（真实总长 {audio_manifest.total_duration_ms / 1000:.1f}s{vram_note}）",
            58,
        )

        # Enforce hard audio gates from toolchain rules
        failed_pids = [p.paragraph_id for p in audio_manifest.paragraphs if p.status == "FAILED"]
        if failed_pids:
            msg = f"语音引擎 ({config.tts.provider}) 存在合成失败段落：{failed_pids}"
            mark_step_finished(rec_c1, TaskStatus.FAILED, error_message=msg)
            l_status.save(lesson_dir)
            raise GateError("C1_audio_status", [msg])

        if verify_report.transcript_recommendation == "regenerate":
            msg = f"语音校验 ({config.asr.provider}) 建议重新生成：{verify_report.term_mismatches}"
            mark_step_finished(rec_c1, TaskStatus.FAILED, [audio_manifest_path, verify_path], error_message=msg)
            l_status.save(lesson_dir)
            raise GateError("C1_audio_asr_regenerate", [msg])

        if verify_report.transcript_recommendation == "manual_review" and not l_status.audio_review_accepted:
            msg = (
                f"语音校验 ({config.asr.provider}) 返回 manual_review（术语差异={verify_report.term_mismatches}）。"
                f"请试听 {s3_dir / 'narration.wav'}，确认无误后在界面点「放行配音」或使用 `--accept-audio-review` 续跑。"
            )
            mark_step_finished(rec_c1, TaskStatus.NEEDS_REVIEW, [audio_manifest_path, verify_path], error_message=msg)
            l_status.current_stage = "stage3_audio_needs_review"
            l_status.unresolved_issues = [msg]
            l_status.save(lesson_dir)
            raise GateError("C1_audio_manual_review", [msg])

        if verify_report.transcript_recommendation == "manual_review" and l_status.audio_review_accepted:
            _emit(
                f"⚠ [C1] ASR 提示 {len(verify_report.term_mismatches)} 处英文/技术术语识别差异，"
                "当前为全自动/已确认模式，已自动放行进入分镜设计（详情保留在 transcript_verify.json 供随时复听）",
                60,
            )

        primary_tts_fp = (
            "local:qwen3-tts-1.7b"
            if config.tts.is_local()
            else f"online:{config.tts.provider}:{eff_tts_model}"
        )
        extra_asr_fps = (
            ["local:qwen3-asr-0.6b", "local:qwen3-aligner-0.6b"]
            if config.asr.is_local()
            else (["asr:disabled"] if config.asr.is_disabled() else [f"online:{config.asr.provider}:{eff_asr_model}"])
        )
        mark_step_finished(
            rec_c1,
            TaskStatus.SUCCESS,
            [audio_manifest_path, verify_path],
            fingerprint=local_engine_fingerprint(
                primary_tts_fp,
                extra_engines=extra_asr_fps,
                note=f"voice={eff_voice} | duration={audio_manifest.total_duration_ms / 1000:.1f}s",
            ),
        )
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

    eff_max_scene_sec = (
        min(config.pipeline.max_scene_seconds_pro, 55.0)
        if mode == "pro"
        else config.pipeline.max_scene_seconds_fast
    )
    c2_hash = compute_inputs_hash(
        [script_path, audio_manifest_path, rel_kp_path, style_path],
        {
            "mode": mode,
            "trans_type": config.pipeline.default_transition_type,
            "trans_ms": config.pipeline.default_transition_ms,
            "max_scene_seconds": eff_max_scene_sec,
            "subtitle_mode": config.video.subtitle_mode,
            "max_subtitle_chars": config.video.max_subtitle_chars_per_line,
        },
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
    _emit(f"[C2] 正在基于真实语速节拍设计 {mode.upper()} 视觉分镜与资产规格...", 68)

    strategy = get_storyboard_strategy(mode)
    with audit_context(
        project_dir=project_dir,
        stage="stage3",
        step_id="C2_storyboard_and_timeline",
        lesson_id=lesson_id,
    ) as c2_audit:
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
        c2_fp = c2_audit.to_fingerprint(note=f"mode={mode} | scenes={len(storyboard.scenes)} | assets={len(manifest.assets)}")

    sb_errs = validate_storyboard_and_assets(script, storyboard, manifest)
    if sb_errs:
        mark_step_finished(rec_c2, TaskStatus.FAILED, error_message="; ".join(sb_errs), fingerprint=c2_fp)
        l_status.save(lesson_dir)
        raise GateError("C2_storyboard_gate", sb_errs)

    _emit(f"[C3] 分镜设计完成（共 {len(storyboard.scenes)} 镜 / {len(manifest.assets)} 项资产），正在编译零漂移时间轴与 SRT 字幕...", 88)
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
        mark_step_finished(rec_c2, TaskStatus.FAILED, error_message="; ".join(tl_val.errors), fingerprint=c2_fp)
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
        fingerprint=c2_fp,
    )
    l_status.unresolved_issues = []
    l_status.current_stage = "stage3_completed"
    l_status.save(lesson_dir)
    write_lesson_usage_report(project_dir, lesson_id)
    return audio_manifest, storyboard, manifest, timeline, tl_val
