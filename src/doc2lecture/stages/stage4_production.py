"""Stage 4: Isolated Per-Asset Generation & Render -> 8021 Video Compose -> 8022 QA & Optional Vision QA."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from doc2lecture.compilers.timeline_compiler import compile_timeline_and_srt
from doc2lecture.config import AppConfig, get_repo_root
from doc2lecture.engine.gates import GateError, validate_svg_code
from doc2lecture.engine.state import (
    LessonStatus,
    TaskStatus,
    compute_inputs_hash,
    mark_step_finished,
    mark_step_running,
    sha256_file,
)
from doc2lecture.gateways.llm_client import LLMGatewayProtocol
from doc2lecture.gateways.media_gateway import MediaServiceGateway
from doc2lecture.prompts import SVG_VISUAL_CODER_SYSTEM, VISION_QA_SYSTEM
from doc2lecture.schemas.common import AuditReport
from doc2lecture.schemas.stage2 import LessonScript, LessonSpec, RelatedKnowledgePack
from doc2lecture.schemas.stage3 import (
    AssetManifest,
    AssetSpec,
    AudioManifest,
    ParagraphAlignment,
    Storyboard,
)
from doc2lecture.schemas.stage4 import (
    ProducedAsset,
    ProductionAssetsManifest,
    ProductionManifest,
)


async def _produce_single_asset(
    lesson_id: str,
    asset: AssetSpec,
    kp_lookup: dict[str, Any],
    style_guide: dict[str, Any],
    project_assets_dir: Path,
    max_repair_rounds: int,
    llm: LLMGatewayProtocol,
    media: MediaServiceGateway,
    force: bool = False,
) -> ProducedAsset:
    """Isolated single-asset context: generate code -> static safety gate -> 8023/8024 render -> self-repair."""
    project_assets_dir.mkdir(parents=True, exist_ok=True)
    svg_file = project_assets_dir / f"{asset.asset_id}.svg"
    png_file = project_assets_dir / f"{asset.asset_id}.png"

    if not force and asset.asset_type == "svg" and svg_file.exists() and png_file.exists() and png_file.stat().st_size > 0:
        # Ensure staged copy also exists in 8021 assets dir
        vp_png = media.config.resolve_path(media.config.video_production_data_root) / lesson_id / "assets" / f"{asset.asset_id}.png"
        if vp_png.exists():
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

    if asset.asset_type != "svg":
        raise NotImplementedError(
            f"Asset '{asset.asset_id}' requests Pro asset_type='{asset.asset_type}'. "
            "MediaServiceGateway.render_html_frames / render_remotion_motion interfaces are ready for Pro mode."
        )

    related_kps = [kp_lookup[kid] for kid in asset.knowledge_ids if kid in kp_lookup]
    error_feedback = ""

    for attempt in range(max_repair_rounds + 1):
        prompt = (
            f"课程视觉风格规范（course_style_guide）：\n{json.dumps(style_guide, ensure_ascii=False, indent=2)}\n\n"
            f"当前待制作视觉资产规格（AssetSpec）：\n{asset.model_dump_json(indent=2)}\n\n"
            f"关联技术知识点依据（确保框图组件与流向准确）：\n{json.dumps(related_kps, ensure_ascii=False, indent=2)}"
        )
        if error_feedback:
            prompt += f"\n\n【上一次生成渲染报错（必须修复）】\n{error_feedback}"

        svg_code = await llm.complete_code(
            role="visual_coder",
            system_prompt=SVG_VISUAL_CODER_SYSTEM,
            user_prompt=prompt,
            expected_tag="svg",
        )
        static_errs = validate_svg_code(svg_code, expected_width=asset.width, expected_height=asset.height)
        if static_errs:
            error_feedback = "静态 SVG 校验未通过：\n- " + "\n- ".join(static_errs)
            continue

        svg_file.write_text(svg_code, encoding="utf-8")
        try:
            rendered_png, timeline_rel = await media.render_svg(
                lesson_id=lesson_id,
                asset_id=asset.asset_id,
                svg_code=svg_code,
                project_assets_dir=project_assets_dir,
            )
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
        except Exception as exc:
            error_feedback = f"8023 /render/svg 渲染失败：{exc}"

    return ProducedAsset(
        asset_id=asset.asset_id,
        scene_ids=asset.scene_ids,
        asset_type=asset.asset_type,
        source_code_path=str(svg_file) if svg_file.exists() else "",
        width=asset.width,
        height=asset.height,
        duration_ms=asset.duration_ms,
        render_status="FAILED",
        repair_attempts=max_repair_rounds,
        error_message=error_feedback,
    )


async def run_stage4_production(
    project_dir: Path,
    lesson_id: str,
    config: AppConfig,
    llm: LLMGatewayProtocol,
    media: MediaServiceGateway,
    force: bool = False,
) -> ProductionManifest:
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
    # D1: Per-Asset Isolated Generation & Rendering (8023)
    # -------------------------------------------------------------------------
    prod_assets_path = s4_dir / "production_assets.json"
    d1_inputs = [s3_dir / "asset_manifest.json", style_path]
    d1_hash = compute_inputs_hash(d1_inputs)
    d1_rec = mark_step_running(l_status.steps, "D1_render_assets", d1_inputs, d1_hash)
    l_status.current_stage = "stage4_assets"
    l_status.save(lesson_dir)

    sem = asyncio.Semaphore(max(1, config.pipeline.asset_concurrency))

    async def _bounded_produce(a: AssetSpec) -> ProducedAsset:
        async with sem:
            return await _produce_single_asset(
                lesson_id=lesson_id,
                asset=a,
                kp_lookup=kp_lookup,
                style_guide=style_guide,
                project_assets_dir=assets_dir,
                max_repair_rounds=config.pipeline.max_stage4_asset_repair_rounds,
                llm=llm,
                media=media,
                force=force,
            )

    produced_list: list[ProducedAsset] = list(
        await asyncio.gather(*[_bounded_produce(a) for a in asset_manifest.assets])
    )
    prod_manifest = ProductionAssetsManifest(lesson_id=lesson_id, assets=produced_list)
    prod_assets_path.write_text(prod_manifest.model_dump_json(indent=2), encoding="utf-8")

    failed_assets = [a for a in produced_list if a.render_status != "SUCCESS"]
    if failed_assets:
        errs = [f"{a.asset_id}: {a.error_message}" for a in failed_assets]
        mark_step_finished(d1_rec, TaskStatus.FAILED, [prod_assets_path], error_message="; ".join(errs))
        l_status.save(lesson_dir)
        raise GateError("D1_render_assets", errs)

    mark_step_finished(d1_rec, TaskStatus.SUCCESS, [prod_assets_path])
    l_status.save(lesson_dir)

    # -------------------------------------------------------------------------
    # D2 + D3: Re-bind Timeline with exact staged asset paths -> 8021 Compose -> 8022 QA
    # -------------------------------------------------------------------------
    d2_inputs = [prod_assets_path, s3_dir / "storyboard.json", s3_dir / "audio_manifest.json"]
    d2_hash = compute_inputs_hash(d2_inputs, {"profile": config.video.profile, "sub_mode": config.video.subtitle_mode})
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

    # Compose MP4 via 8021
    delivered_mp4, _ = await media.compose_video(
        lesson_id=lesson_id,
        timeline=timeline,
        srt_text=srt_text,
        delivery_dir=delivery_dir,
    )

    # Validate & extract keyframes via 8022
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
        msg = f"8022 media QA returned FAIL: {qa_report.anomalies}"
        mark_step_finished(d2_rec, TaskStatus.FAILED, [delivered_mp4], error_message=msg)
        l_status.save(lesson_dir)
        raise GateError("D3_media_qa_fail", [msg])

    # Optional Multimodal Vision QA on extracted frames
    vision_warnings: list[str] = []
    if config.pipeline.enable_vision_qa and frames_manifest.frames:
        img_paths = [Path(f.frame_path) for f in frames_manifest.frames if f.frame_path and Path(f.frame_path).exists()]
        if img_paths:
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

    all_warnings = list(qa_report.warning_assessment) + vision_warnings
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
            f"- **8022 质检结论**：`{qa_report.overall_status}`",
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
    )
    l_status.current_stage = "delivered"
    l_status.unresolved_issues = []
    l_status.save(lesson_dir)
    return final_manifest
