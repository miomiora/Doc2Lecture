"""Tests for Stage 2 cross-lesson continuity derivation and figure-aware material assembly."""

from __future__ import annotations

from pathlib import Path

from doc2lecture.compilers.material_builder import build_material_pack, derive_lesson_spec
from doc2lecture.prompts import (
    PEDAGOGY_SCRIPT_AUDITOR_SYSTEM,
    SCRIPT_WRITER_SYSTEM,
    TECH_SCRIPT_AUDITOR_SYSTEM,
    UNIFIED_SCRIPT_AUDITOR_SYSTEM,
)
from doc2lecture.schemas.common import Importance
from doc2lecture.schemas.stage1 import (
    CurriculumChapter,
    CurriculumModule,
    CurriculumPlan,
    KnowledgeMaster,
    KnowledgePoint,
    KnowledgeSource,
    LessonPlanItem,
    ParsedBook,
    ParsedPage,
    SourceMappingItem,
)
from doc2lecture.schemas.stage2 import LessonScript, ScriptParagraph


def _sample_curriculum() -> tuple[CurriculumPlan, KnowledgeMaster]:
    kps = [
        KnowledgePoint(
            knowledge_id="KP-CH01-001",
            name="ReAct 推理循环",
            chapter_id="CH-01",
            description="Thought-Action-Observation",
            importance=Importance.CORE,
            source=KnowledgeSource(pdf_pages=[1]),
        ),
        KnowledgePoint(
            knowledge_id="KP-CH01-002",
            name="头脑风暴多智能体",
            chapter_id="CH-01",
            description="发散讨论模式",
            importance=Importance.CORE,
            source=KnowledgeSource(pdf_pages=[2]),
        ),
        KnowledgePoint(
            knowledge_id="KP-CH01-003",
            name="专家辩论收敛机制",
            chapter_id="CH-01",
            description="结构化对抗收敛",
            importance=Importance.CORE,
            source=KnowledgeSource(pdf_pages=[3, 4]),
        ),
        KnowledgePoint(
            knowledge_id="KP-CH01-004",
            name="分层反思评估器",
            chapter_id="CH-01",
            description="自检与纠偏",
            importance=Importance.CORE,
            source=KnowledgeSource(pdf_pages=[5]),
        ),
    ]
    master = KnowledgeMaster(project_id="demo", total_count=len(kps), knowledge_points=kps)
    plan = CurriculumPlan(
        course_id="C-DEMO",
        course_title="Agent Engineering",
        source_book="Agent Book",
        modules=[
            CurriculumModule(
                module_id="M01",
                module_title="Core Patterns",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CH-01",
                        chapter_title="协作模式",
                        lessons=[
                            LessonPlanItem(
                                lesson_id="L001",
                                lesson_title="ReAct 基础",
                                duration_minutes=10,
                                knowledge_points=["KP-CH01-001"],
                                source_mapping=[SourceMappingItem(knowledge_id="KP-CH01-001", chapter_id="CH-01", pdf_pages=[1])],
                            ),
                            LessonPlanItem(
                                lesson_id="L002",
                                lesson_title="多智能体头脑风暴",
                                duration_minutes=12,
                                knowledge_points=["KP-CH01-002"],
                                prerequisites=["L001"],
                                source_mapping=[SourceMappingItem(knowledge_id="KP-CH01-002", chapter_id="CH-01", pdf_pages=[2])],
                            ),
                            LessonPlanItem(
                                lesson_id="L003",
                                lesson_title="专家辩论与收敛",
                                duration_minutes=14,
                                knowledge_points=["KP-CH01-003"],
                                prerequisites=["L001", "L002"],
                                source_mapping=[SourceMappingItem(knowledge_id="KP-CH01-003", chapter_id="CH-01", pdf_pages=[3, 4])],
                            ),
                            LessonPlanItem(
                                lesson_id="L004",
                                lesson_title="反思与评估闭环",
                                duration_minutes=12,
                                knowledge_points=["KP-CH01-004"],
                                prerequisites=["L003"],
                                source_mapping=[SourceMappingItem(knowledge_id="KP-CH01-004", chapter_id="CH-01", pdf_pages=[5])],
                            ),
                        ],
                    )
                ],
            )
        ],
    )
    return plan, master


def test_derive_lesson_spec_populates_continuity_and_prev_script_outline(tmp_path: Path) -> None:
    plan, master = _sample_curriculum()

    # Backward-compatible 2-arg call still works cleanly
    spec_legacy = derive_lesson_spec(plan, "L003")
    assert spec_legacy.previous_lesson_title == "多智能体头脑风暴"
    assert spec_legacy.next_lesson_title == "反思与评估闭环"
    assert "L002" in spec_legacy.previous_lesson_summary
    assert "L004" in spec_legacy.next_lesson_preview

    # When master + project_dir with finalized L002 script exist, summary includes KP names,
    # delivered L002 segment outline, AND extra prerequisite L001!
    l2_s2 = tmp_path / "lessons" / "L002" / "stage2_script"
    l2_s2.mkdir(parents=True)
    prev_script = LessonScript(
        lesson_id="L002",
        title="多智能体头脑风暴",
        version=1,
        paragraphs=[
            ScriptParagraph(
                paragraph_id="P-001",
                segment_title="痛点引入：单一模型的思维盲区",
                narration="示例口播",
                teaching_purpose="引入",
            ),
            ScriptParagraph(
                paragraph_id="P-002",
                segment_title="发散式圆桌讨论流程拆解",
                narration="示例口播",
                teaching_purpose="原理",
            ),
        ],
    )
    (l2_s2 / "script_final.json").write_text(prev_script.model_dump_json(indent=2), encoding="utf-8")

    spec_rich = derive_lesson_spec(plan, "L003", master=master, project_dir=tmp_path)
    assert "头脑风暴多智能体" in spec_rich.previous_lesson_summary
    assert "痛点引入：单一模型的思维盲区 → 发散式圆桌讨论流程拆解" in spec_rich.previous_lesson_summary
    assert "L001《ReAct 基础》" in spec_rich.previous_lesson_summary
    assert "分层反思评估器" in spec_rich.next_lesson_preview


def test_build_material_pack_surfaces_figure_captions_and_image_warnings() -> None:
    plan, master = _sample_curriculum()
    spec = derive_lesson_spec(plan, "L003", master=master)
    parsed_book = ParsedBook(
        source_filename="book.pdf",
        total_pages=5,
        pages=[
            ParsedPage(
                pdf_page=3,
                text="如图所示，外层仲裁器汇总两位专家的论点。",
                char_count=20,
                has_images=True,
                figure_captions=["图 3-1：双专家辩论与仲裁器收敛架构图"],
            ),
            ParsedPage(
                pdf_page=4,
                text="右侧展示了终止条件判断逻辑。",
                char_count=15,
                has_images=True,
                figure_captions=[],
            ),
        ],
    )

    mat = build_material_pack(spec, master, parsed_book)
    assert len(mat.source_page_excerpts) == 2
    assert "图 3-1：双专家辩论与仲裁器收敛架构图" in mat.source_page_excerpts[0].text
    assert "听众看不到原书截图" in mat.source_page_excerpts[0].text
    assert "含示意图/配图" in mat.source_page_excerpts[1].text


def test_stage2_prompts_include_anti_summary_grounding_and_unpacked_protection() -> None:
    assert "previous_lesson_summary" in SCRIPT_WRITER_SYSTEM
    assert "悬空指代" in SCRIPT_WRITER_SYSTEM
    assert "报菜名" in SCRIPT_WRITER_SYSTEM
    assert "过度引申" in TECH_SCRIPT_AUDITOR_SYSTEM
    assert "过度引申" in UNIFIED_SCRIPT_AUDITOR_SYSTEM
    assert "previous_lesson_summary" in PEDAGOGY_SCRIPT_AUDITOR_SYSTEM
    assert "previous_lesson_summary" in UNIFIED_SCRIPT_AUDITOR_SYSTEM
