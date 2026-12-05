"""End-to-end offline integration test covering PDF -> Stage 1 -> Approve -> Stage 2 -> Stage 3 -> Stage 4 + Idempotency."""

from __future__ import annotations

from pathlib import Path
from typing import TypeVar

import pymupdf
import pytest
from pydantic import BaseModel
from typer.testing import CliRunner

from doc2lecture.cli import app
from doc2lecture.config import AppConfig
from doc2lecture.engine.state import LessonStatus, ProjectStatus, TaskStatus
from doc2lecture.schemas.common import AuditIssue, AuditReport, AuditVerdict, Importance, Severity
from doc2lecture.schemas.stage1 import (
    BookStructure,
    ChapterInfo,
    ChapterKnowledge,
    CurriculumChapter,
    CurriculumModule,
    CurriculumPlan,
    KnowledgeDependencyGraph,
    KnowledgePoint,
    KnowledgeSource,
    LessonPlanItem,
    SourceMappingItem,
)
from doc2lecture.schemas.stage2 import LessonScript, ParagraphSourceRef, ScriptParagraph
from doc2lecture.schemas.stage3 import (
    AudioManifest,
    AudioParagraphItem,
    ParagraphAlignment,
    Timeline,
    TranscriptVerifyReport,
    WordAlignment,
)
from doc2lecture.schemas.stage4 import ExtractedFrameItem, ExtractedFramesManifest, MediaQaReport
from doc2lecture.stages import (
    run_stage1_curriculum,
    run_stage2_script,
    run_stage3_audio_and_storyboard,
    run_stage4_production,
)

TModel = TypeVar("TModel", bound=BaseModel)


def _create_sample_pdf(pdf_path: Path) -> None:
    doc = pymupdf.open()
    p1 = doc.new_page()
    p1.insert_text((72, 72), "Chapter 1: ReAct Agent Architecture\nReAct combines reasoning traces and tool actions.")
    p2 = doc.new_page()
    p2.insert_text((72, 72), "1.2 Tool Execution Loop\nThought -> Action -> Observation cycle with termination checks.")
    doc.set_toc([[1, "Chapter 1: ReAct Agent Architecture", 1]])
    doc.save(str(pdf_path))
    doc.close()


class FakeLLMGateway:
    """Deterministic fake cognitive worker exercising repair loops & SVG static validation."""

    def __init__(self) -> None:
        self.call_counts: dict[str, int] = {}

    def _bump(self, key: str) -> int:
        self.call_counts[key] = self.call_counts.get(key, 0) + 1
        return self.call_counts[key]

    async def complete_structured(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        response_model: type[TModel],
    ) -> TModel:
        cnt = self._bump(f"{role}:{response_model.__name__}")
        name = response_model.__name__

        if name == "BookStructure":
            return BookStructure(
                book_title="AI Agents in Depth",
                author="Test Author",
                core_thread="ReAct & Tool Use",
                total_pages=2,
                chapters=[
                    ChapterInfo(
                        chapter_id="CH-001",
                        title="ReAct Agent Architecture",
                        start_pdf_page=1,
                        end_pdf_page=2,
                    )
                ],
            )  # type: ignore[return-value]

        if name == "ChapterKnowledge":
            return ChapterKnowledge(
                chapter_id="CH-001",
                chapter_title="ReAct Agent Architecture",
                start_pdf_page=1,
                end_pdf_page=2,
                knowledge_points=[
                    KnowledgePoint(
                        knowledge_id="KP-CH001-001",
                        name="ReAct 推理行动循环",
                        chapter_id="CH-001",
                        description="交替生成 Thought 与 Action 并根据 Observation 迭代。",
                        importance=Importance.CORE,
                        source=KnowledgeSource(pdf_pages=[1, 2], evidence="Thought -> Action -> Observation"),
                    )
                ],
            )  # type: ignore[return-value]

        if name == "_ArchitectBundle":
            return response_model.model_validate(
                {
                    "dependency_graph": KnowledgeDependencyGraph(edges=[]).model_dump(),
                    "curriculum_plan": CurriculumPlan(
                        course_id="COURSE-001",
                        course_title="深入浅出智能体架构",
                        source_book="AI Agents in Depth",
                        modules=[
                            CurriculumModule(
                                module_id="MOD-001",
                                module_title="核心机制",
                                chapters=[
                                    CurriculumChapter(
                                        chapter_id="CCH-001",
                                        chapter_title="ReAct 范式",
                                        lessons=[
                                            LessonPlanItem(
                                                lesson_id="L001",
                                                lesson_title="ReAct 闭环原理与执行流",
                                                duration_minutes=8,
                                                learning_objectives=["理解 Thought-Action-Observation 闭环"],
                                                knowledge_points=["KP-CH001-001"],
                                                teaching_sequence=["问题引入", "闭环拆解", "边界总结"],
                                                visualization_requirements=["展示用户、LLM 与工具三者数据流向"],
                                                source_mapping=[
                                                    SourceMappingItem(
                                                        knowledge_id="KP-CH001-001",
                                                        chapter_id="CH-001",
                                                        pdf_pages=[1, 2],
                                                    )
                                                ],
                                            )
                                        ],
                                    )
                                ],
                            )
                        ],
                    ).model_dump(),
                }
            )

        if role == "curriculum_auditor":
            return AuditReport(
                stage="stage1_curriculum",
                target_id="demo",
                verdict=AuditVerdict.PASS,
                summary="All core KPs covered and acyclic.",
            )  # type: ignore[return-value]

        if name == "LessonScript":
            return LessonScript(
                lesson_id="L001",
                title="ReAct 闭环原理与执行流",
                version=cnt,
                paragraphs=[
                    ScriptParagraph(
                        paragraph_id="P-001",
                        segment_title="为什么纯文本推理不够用",
                        related_knowledge_ids=["KP-CH001-001"],
                        narration="大家好，欢迎来到第一节课。传统大模型只靠内部参数生成回答，一旦遇到外部实时状态就会产生幻觉。",
                        teaching_purpose="引出外部交互需求",
                        estimated_duration_seconds=12,
                        source_mapping=[ParagraphSourceRef(knowledge_id="KP-CH001-001", pdf_pages=[1])],
                        visual_hint="展示纯推理与外部环境隔离的痛点",
                    ),
                    ScriptParagraph(
                        paragraph_id="P-002",
                        segment_title="Thought-Action-Observation 核心循环",
                        related_knowledge_ids=["KP-CH001-001"],
                        narration="ReAct 架构通过先写出思考轨迹，再发出工具调用指令，并根据工具返回的观察结果继续下一步推理，形成完整闭环。",
                        teaching_purpose="讲清核心机制与终止条件",
                        estimated_duration_seconds=15,
                        source_mapping=[ParagraphSourceRef(knowledge_id="KP-CH001-001", pdf_pages=[2])],
                        visual_hint="展示三步闭环流程图",
                    ),
                ],
            )  # type: ignore[return-value]

        if role == "script_auditor":
            # Simulate Round 1 technical audit catching a major issue -> triggers surgical revision -> Round 2 PASS!
            if cnt == 1:
                return AuditReport(
                    stage="stage2_script",
                    target_id="L001",
                    verdict=AuditVerdict.NEEDS_REVISION,
                    summary="P-002 needs explicit termination check mention.",
                    issues=[
                        AuditIssue(
                            issue_id="T-1",
                            severity=Severity.MAJOR,
                            issue_type="insufficient_explanation",
                            description="补充说明循环终止条件",
                            target_ids=["P-002"],
                            recommended_action="在 P-002 补充终止判断说明",
                        )
                    ],
                )  # type: ignore[return-value]
            return AuditReport(
                stage="stage2_script",
                target_id="L001",
                verdict=AuditVerdict.PASS,
                summary="Approved.",
            )  # type: ignore[return-value]

        if name == "_FastStoryboardLLMResponse":
            return response_model.model_validate(
                {
                    "scenes": [
                        {
                            "scene_id": "SCENE-001",
                            "visual_type": "title_card",
                            "title": "为什么纯推理不够用",
                            "visual_purpose": "引出痛点",
                            "visual_description": "左侧大模型孤岛，右侧外部世界问号",
                            "composition": "左右对称卡片",
                            "on_screen_text": ["传统纯推理局限", "缺乏外部实时观测"],
                            "required_elements": ["LLM 卡片", "隔离边界"],
                        },
                        {
                            "scene_id": "SCENE-002",
                            "visual_type": "flowchart",
                            "title": "ReAct 核心闭环",
                            "visual_purpose": "展示三步循环",
                            "visual_description": "Thought -> Action -> Observation 环形箭头图",
                            "composition": "中心三角循环构图",
                            "on_screen_text": ["Thought 推理", "Action 调工具", "Observation 观测"],
                            "required_elements": ["三个圆角节点", "带箭头路径"],
                        },
                    ]
                }
            )

        raise AssertionError(f"Unexpected structured call: role={role}, model={name}")

    async def complete_code(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        expected_tag: str | None = None,
    ) -> str:
        cnt = self._bump(f"{role}:code")
        # First call deliberately omits viewBox to verify Stage 4 self-repair loop!
        if cnt == 1:
            return '<svg xmlns="http://www.w3.org/2000/svg"><rect width="100" height="100"/></svg>'
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080">'
            '<rect x="0" y="0" width="1920" height="1080" fill="#0F172A"/>'
            '<rect x="160" y="220" width="1600" height="580" rx="16" fill="#1E293B" stroke="#38BDF8"/>'
            '<text x="960" y="130" fill="#F8FAFC" font-size="52" text-anchor="middle">ReAct Agent Loop</text>'
            "</svg>"
        )

    async def complete_vision_structured(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        image_paths: list[Path],
        response_model: type[TModel],
    ) -> TModel:
        raise NotImplementedError


class FakeMediaGateway:
    """Simulates local services 8020, 8023, 8021, 8022 on local tmp_path directories."""

    def __init__(self, tmp_root: Path, cfg: AppConfig) -> None:
        self.config = cfg.media_services
        self.tmp_root = tmp_root

    async def run_audio_pipeline(
        self,
        lesson_id: str,
        paragraphs: list,
        voice_id: str,
        gap_ms: int,
        reuse_raw: bool,
        archive_dir: Path,
    ):
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "alignment").mkdir(parents=True, exist_ok=True)
        wav = archive_dir / "narration.wav"
        wav.write_bytes(b"RIFF_FAKE_WAV_DATA")

        manifest = AudioManifest(
            lesson_id=lesson_id,
            voice_id=voice_id,
            combined_audio_path=str(wav),
            total_duration_ms=10_000,
            paragraphs=[
                AudioParagraphItem(
                    paragraph_id="P-001",
                    narration=paragraphs[0].narration,
                    duration_ms=4250,
                    start_ms=0,
                    end_ms=4250,
                    gap_after_ms=250,
                ),
                AudioParagraphItem(
                    paragraph_id="P-002",
                    narration=paragraphs[1].narration,
                    duration_ms=5500,
                    start_ms=4500,
                    end_ms=10_000,
                    gap_after_ms=0,
                ),
            ],
        )
        verify = TranscriptVerifyReport(lesson_id=lesson_id, transcript_recommendation="accept")
        alignments = {
            "P-001": ParagraphAlignment(
                paragraph_id="P-001",
                alignment_status="FULL",
                words=[
                    WordAlignment(word="大家好", start_ms=0, end_ms=600, aligned=True),
                    WordAlignment(word="幻觉", start_ms=3600, end_ms=4200, aligned=True),
                ],
            ),
            "P-002": ParagraphAlignment(
                paragraph_id="P-002",
                alignment_status="FULL",
                words=[
                    WordAlignment(word="ReAct", start_ms=4500, end_ms=5100, aligned=True),
                    WordAlignment(word="闭环", start_ms=9200, end_ms=9950, aligned=True),
                ],
            ),
        }
        (archive_dir / "audio_manifest.json").write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
        (archive_dir / "transcript_verify.json").write_text(verify.model_dump_json(indent=2), encoding="utf-8")
        for pid, pa in alignments.items():
            (archive_dir / "alignment" / f"{pid}_alignment.json").write_text(pa.model_dump_json(indent=2), encoding="utf-8")
        return manifest, verify, alignments

    async def render_svg(
        self,
        lesson_id: str,
        asset_id: str,
        svg_code: str,
        project_assets_dir: Path,
    ) -> tuple[Path, str]:
        project_assets_dir.mkdir(parents=True, exist_ok=True)
        out_png = project_assets_dir / f"{asset_id}.png"
        out_png.write_bytes(b"\x89PNG\r\n\x1a\nFAKE_1080P_IMAGE")
        return out_png, f"assets/{asset_id}.png"

    async def compose_video(
        self,
        lesson_id: str,
        timeline: Timeline,
        srt_text: str,
        delivery_dir: Path,
    ):
        delivery_dir.mkdir(parents=True, exist_ok=True)
        mp4 = delivery_dir / "lesson.mp4"
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42FAKE_VIDEO_STREAM")
        (delivery_dir / "lesson.srt").write_text(srt_text, encoding="utf-8")
        report = {"status": "SUCCESS", "scenes": len(timeline.scenes)}
        (delivery_dir / "lesson_report.json").write_text("{}", encoding="utf-8")
        return mp4, report

    async def validate_and_extract_frames(
        self,
        lesson_id: str,
        timeline: Timeline,
        expected_width: int,
        expected_height: int,
        expected_fps: int,
        expected_codec: str,
        delivery_dir: Path,
    ):
        qa = MediaQaReport(
            lesson_id=lesson_id,
            overall_status="WARN",
            anomalies=[{"type": "frozen_frames", "duration_s": 4.5}],
            warning_assessment=["frozen_frames detected (2/2 scenes are static SVG slides; expected behavior)."],
        )
        (delivery_dir / "media_qa_report.json").write_text(qa.model_dump_json(indent=2), encoding="utf-8")
        frames = ExtractedFramesManifest(
            lesson_id=lesson_id,
            frames=[ExtractedFrameItem(frame_path="", timestamp_ms=500, scene_id="SCENE-001", frame_role="start")],
        )
        return qa, frames


@pytest.mark.asyncio
async def test_full_4_stage_pipeline_and_idempotent_rerun(tmp_path: Path) -> None:
    pdf_file = tmp_path / "sample_agent_book.pdf"
    _create_sample_pdf(pdf_file)
    projects_root = tmp_path / "projects"

    runner = CliRunner()
    res_init = runner.invoke(
        app,
        ["init", "demo_proj", "--pdf", str(pdf_file), "--projects-root", str(projects_root)],
    )
    assert res_init.exit_code == 0, res_init.output

    pdir = projects_root / "demo_proj"
    cfg = AppConfig()

    fake_llm = FakeLLMGateway()
    fake_media = FakeMediaGateway(tmp_path, cfg)

    # 1. Stage 1: Curriculum
    plan, cov, s1_audit = await run_stage1_curriculum(pdir, cfg, fake_llm)
    assert cov.core.coverage_rate == 1.0
    assert s1_audit.is_passed

    # Stage 2 before human approval must be blocked by deterministic gate!
    with pytest.raises(RuntimeError, match="not yet approved"):
        await run_stage2_script(pdir, "L001", cfg, fake_llm)

    # Approve via CLI
    res_app = runner.invoke(
        app,
        ["approve", "demo_proj", "--lessons", "L001", "--projects-root", str(projects_root)],
    )
    assert res_app.exit_code == 0, res_app.output

    # 2. Stage 2: Script (exercises Round 1 audit failure -> surgical repair -> Round 2 PASS!)
    spec, script, s2_audit = await run_stage2_script(pdir, "L001", cfg, fake_llm)
    assert s2_audit.is_passed
    assert script.version == 2

    # 3. Stage 3: Audio-First + Fast Storyboard + Zero-Drift Timeline & SRT
    audio_m, sb, manifest, tl, tl_val = await run_stage3_audio_and_storyboard(
        pdir, "L001", cfg, fake_llm, fake_media  # type: ignore[arg-type]
    )
    assert tl_val.is_valid
    assert tl_val.drift_ms == 0
    assert len(sb.scenes) == 2

    # 4. Stage 4: Isolated SVG CodeGen (exercises viewBox error self-repair!) + Compose + QA
    prod_manifest = await run_stage4_production(
        pdir, "L001", cfg, fake_llm, fake_media  # type: ignore[arg-type]
    )
    assert Path(prod_manifest.video_path).exists()
    assert prod_manifest.qa_status == "WARN"  # WARN with static frozen_frames is accepted per spec!

    calls_after_first_run = dict(fake_llm.call_counts)

    # 5. Re-run Stage 1, Stage 2, Stage 3, Stage 4 without --force -> 0 new LLM calls (SHA256 / disk cache idempotency!)
    await run_stage1_curriculum(pdir, cfg, fake_llm)
    await run_stage2_script(pdir, "L001", cfg, fake_llm)
    await run_stage3_audio_and_storyboard(pdir, "L001", cfg, fake_llm, fake_media)  # type: ignore[arg-type]
    await run_stage4_production(pdir, "L001", cfg, fake_llm, fake_media)  # type: ignore[arg-type]
    assert fake_llm.call_counts == calls_after_first_run

    # 6. Simulate mid-D1 interruption (status=RUNNING, no production_assets.json) and verify checkpoint resume works
    lesson_dir = pdir / "lessons" / "L001"
    l_interrupted = LessonStatus.load_or_create("demo_proj", "L001", lesson_dir)
    l_interrupted.current_stage = "stage4_assets"
    l_interrupted.steps["D1_render_assets"].status = TaskStatus.RUNNING
    l_interrupted.save(lesson_dir)
    (lesson_dir / "stage4_production" / "production_assets.json").unlink(missing_ok=True)
    resumed_manifest = await run_stage4_production(pdir, "L001", cfg, fake_llm, fake_media)  # type: ignore[arg-type]
    assert Path(resumed_manifest.video_path).exists()
    assert fake_llm.call_counts == calls_after_first_run

    # Verify CLI status command renders cleanly
    res_status = runner.invoke(app, ["status", "demo_proj", "--projects-root", str(projects_root)])
    assert res_status.exit_code == 0
    assert "delivered" in res_status.output

    p_state = ProjectStatus.load(pdir)
    l_state = LessonStatus.load_or_create("demo_proj", "L001", pdir / "lessons" / "L001")
    assert p_state.curriculum_approved is True
    assert l_state.current_stage == "delivered"


@pytest.mark.asyncio
async def test_single_asset_vision_qa_triggers_targeted_repair(tmp_path: Path) -> None:
    from doc2lecture.schemas.stage3 import AssetSpec
    from doc2lecture.stages.stage4_production import _produce_single_asset

    class _VisionRepairLLM(FakeLLMGateway):
        def __init__(self) -> None:
            super().__init__()
            self.prompts_seen: list[str] = []

        async def complete_code(
            self,
            role: str,
            system_prompt: str,
            user_prompt: str,
            expected_tag: str | None = None,
        ) -> str:
            self.prompts_seen.append(user_prompt)
            return (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080">'
                '<rect x="0" y="0" width="1920" height="1080" fill="#FAF8F5"/>'
                '<text x="960" y="120" fill="#1E293B" font-family="Noto Sans SC" font-size="48" text-anchor="middle">ReAct Loop</text>'
                "</svg>"
            )

        async def complete_vision_structured(
            self,
            role: str,
            system_prompt: str,
            user_prompt: str,
            image_paths: list[Path],
            response_model: type[TModel],
        ) -> TModel:
            cnt = self._bump("vision_qa")
            if cnt == 1:
                return AuditReport(
                    stage="stage4_asset_vision",
                    target_id="ASSET-001",
                    verdict=AuditVerdict.NEEDS_REVISION,
                    summary="Tag overlaps card border.",
                    issues=[
                        AuditIssue(
                            issue_id="V-1",
                            severity=Severity.MAJOR,
                            issue_type="layout_collision",
                            description="顶部知识点标签与下方卡片边框重叠",
                            target_ids=["ASSET-001"],
                            recommended_action="将卡片下移 40px 并增加顶部间距",
                        )
                    ],
                )  # type: ignore[return-value]
            return AuditReport(
                stage="stage4_asset_vision",
                target_id="ASSET-001",
                verdict=AuditVerdict.PASS,
                summary="Clean light whiteboard layout.",
            )  # type: ignore[return-value]

    cfg = AppConfig()
    fake_media = FakeMediaGateway(tmp_path, cfg)
    v_llm = _VisionRepairLLM()

    asset = AssetSpec(
        asset_id="ASSET-001",
        scene_ids=["SCENE-001"],
        asset_type="svg",
        title="ReAct Loop",
        description="Clean whiteboard diagram",
        composition="Top header + centered cards",
        duration_ms=5000,
    )
    produced = await _produce_single_asset(
        lesson_id="L001",
        asset=asset,
        scene=None,
        timing_cues="",
        kp_lookup={},
        style_guide={},
        project_assets_dir=tmp_path / "assets",
        max_repair_rounds=2,
        fps=30,
        llm=v_llm,
        media=fake_media,  # type: ignore[arg-type]
        force=True,
        enable_vision_qa=True,
    )
    assert produced.render_status == "SUCCESS"
    assert produced.repair_attempts == 1
    assert v_llm.call_counts["vision_qa"] == 2
    assert len(v_llm.prompts_seen) == 2
    assert "顶部知识点标签与下方卡片边框重叠" in v_llm.prompts_seen[1]
