"""Tests for Stage 1 A4 pause-by-default behavior, progress tracking, shutdown messages, and surgical revision."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, TypeVar

import pytest
from pydantic import BaseModel

from doc2lecture.config import AppConfig
from doc2lecture.engine.state import ProjectStatus, TaskStatus
from doc2lecture.schemas.common import AuditIssue, AuditReport, AuditVerdict, Difficulty, Importance, Severity
from doc2lecture.schemas.stage1 import (
    BookStructure,
    ChapterInfo,
    ChapterKnowledge,
    ChapterSection,
    CoverageReport,
    CoverageTierStat,
    CurriculumChapter,
    CurriculumModule,
    CurriculumPlan,
    KnowledgeDependencyGraph,
    KnowledgeMaster,
    KnowledgePoint,
    KnowledgeSource,
    LessonPlanItem,
)
from doc2lecture.server.app import (
    _ChapterMetaUpdate,
    _ModuleMetaUpdate,
    _StructureMetaPatch,
    _apply_structure_meta_patch_to_plan,
    _group_audit_issues_by_lessons,
    _group_meta_issues_by_modules,
    _replace_lessons_in_plan,
    _stage1_progress_from_message,
    _sync_audit_verdict_from_issues,
)
from doc2lecture.server.jobs import JobManager, JobRecord
from doc2lecture.stages.stage1_curriculum import (
    _deduplicate_plan_chapter_metadata,
    run_stage1_curriculum,
    run_stage1_curriculum_audit,
)

TModel = TypeVar("TModel", bound=BaseModel)


def _setup_minimal_project(tmp_path: Path, project_id: str = "stage1_audit_proj") -> Path:
    pdir = tmp_path / project_id
    src_dir = pdir / "source"
    src_dir.mkdir(parents=True, exist_ok=True)
    doc = src_dir / "01_intro.md"
    doc.write_text("# 第 1 章 Agent 基础\n\n介绍 ReAct 循环与工具调用。\n", encoding="utf-8")
    st = ProjectStatus(
        project_id=project_id,
        source_pdf="source/01_intro.md",
        source_files=["source/01_intro.md"],
        execution_mode="semi_auto",
    )
    st.save(pdir)
    return pdir


class _Stage1AuditFakeLLM:
    def __init__(self, *, pass_on_round: int = 99) -> None:
        self.pass_on_round = pass_on_round
        self.role_calls: dict[str, int] = {}

    async def complete_structured(
        self,
        *,
        role: str,
        system_prompt: str,
        user_prompt: str,
        response_model: type[TModel],
        **kwargs: Any,
    ) -> TModel:
        self.role_calls[role] = self.role_calls.get(role, 0) + 1
        name = response_model.__name__

        if name == "BookStructure":
            return BookStructure(
                book_title="Agent 教程",
                core_thread="从基础闭环到工程落地",
                total_pages=1,
                chapters=[
                    ChapterInfo(
                        chapter_id="CH-001",
                        title="第 1 章 Agent 基础",
                        start_pdf_page=1,
                        end_pdf_page=1,
                        sections=[
                            ChapterSection(
                                section_id="SEC-1.1",
                                title="1.1 ReAct",
                                start_pdf_page=1,
                                end_pdf_page=1,
                            )
                        ],
                    )
                ],
            )  # type: ignore[return-value]

        if name == "ChapterKnowledge":
            return ChapterKnowledge(
                chapter_id="CH-001",
                chapter_title="第 1 章 Agent 基础",
                start_pdf_page=1,
                end_pdf_page=1,
                knowledge_points=[
                    KnowledgePoint(
                        knowledge_id="KP-CH001-001",
                        chapter_id="CH-001",
                        name="ReAct 循环",
                        description="思考-行动-观察闭环机制。",
                        importance=Importance.CORE,
                        difficulty=Difficulty.MEDIUM,
                        source=KnowledgeSource(pdf_pages=[1], source_section="1.1"),
                    ),
                    KnowledgePoint(
                        knowledge_id="KP-CH001-002",
                        chapter_id="CH-001",
                        name="工具调用契约",
                        description="工具入参与返回格式规范。",
                        importance=Importance.IMPORTANT,
                        difficulty=Difficulty.EASY,
                        source=KnowledgeSource(pdf_pages=[1], source_section="1.1"),
                    ),
                ],
            )  # type: ignore[return-value]

        if name == "_ArchitectBundle":
            plan = CurriculumPlan(
                course_id="COURSE-S1",
                course_title="Agent 教程",
                source_book="01_intro.md",
                modules=[
                    CurriculumModule(
                        module_id="M01",
                        module_title="基础模块",
                        chapters=[
                            CurriculumChapter(
                                chapter_id="CH-001",
                                chapter_title="第 1 章 Agent 基础",
                                lessons=[
                                    LessonPlanItem(
                                        lesson_id="L001",
                                        lesson_title="ReAct 与工具调用契约",
                                        duration_minutes=10,
                                        learning_objectives=["掌握 ReAct 与工具调用"],
                                        knowledge_points=["KP-CH001-001", "KP-CH001-002"],
                                    )
                                ],
                            )
                        ],
                    )
                ],
            )
            return response_model.model_validate(
                {
                    "dependency_graph": KnowledgeDependencyGraph().model_dump(),
                    "curriculum_plan": plan.model_dump(),
                }
            )

        if name == "AuditReport":
            audit_n = self.role_calls["curriculum_auditor"]
            if audit_n >= self.pass_on_round:
                return AuditReport(
                    stage="stage1_curriculum",
                    target_id="stage1_audit_proj",
                    round_index=audit_n,
                    verdict=AuditVerdict.PASS,
                    summary="全部通过。",
                    issues=[],
                )  # type: ignore[return-value]
            return AuditReport(
                stage="stage1_curriculum",
                target_id="stage1_audit_proj",
                round_index=audit_n,
                verdict=AuditVerdict.NEEDS_REVISION,
                summary="发现阻断项。",
                issues=[
                    AuditIssue(
                        issue_id=f"AUDIT-{audit_n}-1",
                        severity=Severity.CRITICAL,
                        issue_type="missing_knowledge",
                        description="L001 中 KP-CH001-001 讲解不够充分",
                        target_ids=["CH-001", "L001"],
                        related_knowledge_ids=["KP-CH001-001"],
                        recommended_action="扩充 L001 的讲解顺序",
                    )
                ],
            )  # type: ignore[return-value]

        raise AssertionError(f"Unexpected response_model={name}")


@pytest.mark.asyncio
async def test_stage1_stops_after_a4_by_default_when_blocking_issues_found(tmp_path: Path) -> None:
    pdir = _setup_minimal_project(tmp_path)
    cfg = AppConfig()
    assert cfg.pipeline.auto_repair_after_stage1_audit is False

    llm = _Stage1AuditFakeLLM(pass_on_round=99)
    logs: list[str] = []
    plan, cov, audit = await run_stage1_curriculum(pdir, cfg, llm, on_progress=logs.append)  # type: ignore[arg-type]

    assert cov.core.coverage_rate == 1.0
    assert audit.verdict == AuditVerdict.NEEDS_REVISION
    assert len(plan.iter_lessons()) == 1
    # Must NOT loop back to A2 or A3 after A4 finishes
    assert llm.role_calls["book_analyst"] == 2  # A1 + A2(CH-001)
    assert llm.role_calls["curriculum_architect"] == 1
    assert llm.role_calls["curriculum_auditor"] == 1
    assert any("已暂停等待你审阅决定" in msg for msg in logs)

    st = ProjectStatus.load(pdir)
    assert st.current_stage == "stage1_needs_review"
    assert st.steps["A3_curriculum_and_audit"].status == TaskStatus.NEEDS_REVIEW
    assert (pdir / "stage1_curriculum" / "curriculum_audit.json").exists()


@pytest.mark.asyncio
async def test_stage1_opt_in_auto_repair_skips_a2_reextract_when_kp_already_in_master(tmp_path: Path) -> None:
    pdir = _setup_minimal_project(tmp_path, "stage1_optin_proj")
    cfg = AppConfig()
    cfg.pipeline.auto_repair_after_stage1_audit = True
    cfg.pipeline.max_stage1_repair_rounds = 2

    llm = _Stage1AuditFakeLLM(pass_on_round=2)
    _, _, audit = await run_stage1_curriculum(pdir, cfg, llm)  # type: ignore[arg-type]

    assert audit.is_passed
    # KP-CH001-001 already exists in knowledge_master -> must NOT re-run A2 extraction!
    assert llm.role_calls["book_analyst"] == 2  # A1 + initial A2 only
    assert llm.role_calls["curriculum_architect"] == 2
    assert llm.role_calls["curriculum_auditor"] == 2
    assert ProjectStatus.load(pdir).current_stage == "stage1_completed_awaiting_approval"


def test_stage1_progress_from_message_monotonic() -> None:
    samples = [
        "[A0] 命中文档解析缓存：共 325 页",
        "[A1] 正在识别文档目录与章节结构...",
        "[A1] 全书结构识别完成：共 10 章",
        "[A2] (1/10) 完成 CH-001",
        "[A2] (5/10) 完成 CH-005",
        "[A2] (10/10) 完成 CH-010",
        "[A3] 正在规划批次 1/14：CH-001",
        "[A3] 正在规划批次 7/14：CH-006",
        "[A3] 复用批次 14/14 断点缓存：CH-010",
        "[A4] 大纲已通过硬闸门（共 181 节课），正在执行独立教学审计...",
        "[A4] 独立教学审计完成（共 181 节课，发现 7 条阻断项 / 40 条建议）",
    ]
    pct = 5
    seen: list[int] = []
    for msg in samples:
        pct = _stage1_progress_from_message(msg, pct)
        seen.append(pct)
    assert seen == sorted(seen)
    assert seen[0] == 8
    assert seen[-1] == 98
    assert seen[-1] > seen[5] > seen[2] > seen[0]


@pytest.mark.asyncio
async def test_job_shutdown_message_distinguishes_batch_vs_stage1(tmp_path: Path) -> None:
    jm = JobManager(projects_root=tmp_path)
    hold = asyncio.Event()

    async def _wait(job: JobRecord) -> dict[str, Any]:
        await hold.wait()
        return {}

    j_batch = jm.submit("project:p1", "p1 · 批量出片", _wait, kind="batch")
    j_s1 = jm.submit("project:p2", "p2 · Stage 1 课程规划", _wait, kind="stage1")
    await asyncio.sleep(0.03)
    await jm.shutdown(timeout_seconds=2.0)

    assert "将自动" in j_batch.error
    assert any("将自动续跑" in line for line in j_batch.logs)
    assert "将自动" not in j_s1.error
    assert "重启后可点击继续" in j_s1.error
    assert any("手动点击继续" in line for line in j_s1.logs)


def _kp(kid: str, cid: str, name: str) -> KnowledgePoint:
    return KnowledgePoint(
        knowledge_id=kid,
        chapter_id=cid,
        name=name,
        description=name,
        source=KnowledgeSource(pdf_pages=[1], source_section="1.1"),
    )


def test_replace_lessons_in_plan_preserves_chapter_boundaries() -> None:
    kp_map = {
        "KP-CH001-001": _kp("KP-CH001-001", "CH-001", "第一章要点"),
        "KP-CH002-001": _kp("KP-CH002-001", "CH-002", "第二章要点A"),
        "KP-CH002-002": _kp("KP-CH002-002", "CH-002", "第二章要点B"),
        "KP-CH007-001": _kp("KP-CH007-001", "CH-007", "第七章要点"),
        "KP-CH008-001": _kp("KP-CH008-001", "CH-008", "第八章RL"),
    }
    plan = CurriculumPlan(
        course_id="C1",
        course_title="T",
        source_book="B",
        modules=[
            CurriculumModule(
                module_id="M01",
                module_title="第一章",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CH-001",
                        chapter_title="CH1",
                        lessons=[LessonPlanItem(lesson_id="L015", lesson_title="第一章尾课", knowledge_points=["KP-CH001-001"])],
                    )
                ],
            ),
            CurriculumModule(
                module_id="M02",
                module_title="第二章",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CH-002",
                        chapter_title="CH2",
                        lessons=[
                            LessonPlanItem(
                                lesson_id="L030",
                                lesson_title="第二章尾课",
                                knowledge_points=["KP-CH002-001", "KP-CH002-002"],
                            )
                        ],
                    )
                ],
            ),
            CurriculumModule(
                module_id="M07",
                module_title="第七章",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CH-007",
                        chapter_title="CH7",
                        lessons=[LessonPlanItem(lesson_id="L117", lesson_title="评估基准", knowledge_points=["KP-CH007-001"])],
                    )
                ],
            ),
            CurriculumModule(
                module_id="M08",
                module_title="第八章",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CH-008",
                        chapter_title="CH8",
                        lessons=[LessonPlanItem(lesson_id="L137", lesson_title="强化学习", knowledge_points=["KP-CH008-001"])],
                    )
                ],
            ),
        ],
    )

    # 1. Cross-chapter edit (L015 in CH-001, L030 in CH-002) splitting L182 (KP-CH002-002)
    _replace_lessons_in_plan(
        plan=plan,
        target_set={"L015", "L030"},
        primary_lid="L015",
        replacement_lessons=[
            LessonPlanItem(lesson_id="L015", lesson_title="第一章尾课（修订）", knowledge_points=["KP-CH001-001"]),
            LessonPlanItem(lesson_id="L030", lesson_title="第二章尾课A", knowledge_points=["KP-CH002-001"]),
            LessonPlanItem(lesson_id="L182", lesson_title="第二章新拆B", knowledge_points=["KP-CH002-002"]),
        ],
        kp_map=kp_map,
    )
    assert [l.lesson_id for l in plan.modules[0].chapters[0].lessons] == ["L015"]
    assert [l.lesson_id for l in plan.modules[1].chapters[0].lessons] == ["L030", "L182"]

    # 2. Single-chapter edit on L117 (CH-007) producing an extra lesson whose KP belongs to CH-008
    _replace_lessons_in_plan(
        plan=plan,
        target_set={"L117"},
        primary_lid="L117",
        replacement_lessons=[
            LessonPlanItem(lesson_id="L117", lesson_title="评估基准（修订）", knowledge_points=["KP-CH007-001"]),
            LessonPlanItem(lesson_id="L187", lesson_title="MDP 与 Q-learning", knowledge_points=["KP-CH008-001"]),
        ],
        kp_map=kp_map,
    )
    assert [l.lesson_id for l in plan.modules[2].chapters[0].lessons] == ["L117"]
    assert [l.lesson_id for l in plan.modules[3].chapters[0].lessons] == ["L137", "L187"]


@pytest.mark.asyncio
async def test_run_stage1_curriculum_audit_partitions_large_plans() -> None:
    modules: list[CurriculumModule] = []
    kps: list[KnowledgePoint] = []
    lno = 1
    for m in range(1, 4):
        lessons: list[LessonPlanItem] = []
        for k in range(1, 21):
            kid = f"KP-CH00{m}-{k:03d}"
            kps.append(_kp(kid, f"CH-00{m}", f"KP {m}-{k}"))
            lessons.append(LessonPlanItem(lesson_id=f"L{lno:03d}", lesson_title=f"Lesson {lno}", knowledge_points=[kid]))
            lno += 1
        modules.append(
            CurriculumModule(
                module_id=f"M{m:02d}",
                module_title=f"Module {m}",
                chapters=[CurriculumChapter(chapter_id=f"CH-00{m}", chapter_title=f"Chapter {m}", lessons=lessons)],
            )
        )

    plan = CurriculumPlan(course_id="BIG", course_title="Big", source_book="book.pdf", modules=modules)
    master = KnowledgeMaster(project_id="big_proj", total_count=len(kps), knowledge_points=kps)
    cov = CoverageReport(
        core=CoverageTierStat(total=len(kps), mapped=len(kps), coverage_rate=1.0),
        important=CoverageTierStat(total=0, mapped=0, coverage_rate=1.0),
        supplementary=CoverageTierStat(total=0, mapped=0, coverage_rate=1.0),
        overall=CoverageTierStat(total=len(kps), mapped=len(kps), coverage_rate=1.0),
        dag_is_acyclic=True,
    )

    class _PartitionSpyLLM:
        def __init__(self) -> None:
            self.calls = 0
            self.prompts: list[str] = []

        async def complete_structured(self, *, response_model: type[TModel], user_prompt: str = "", **kwargs: Any) -> TModel:
            self.calls += 1
            self.prompts.append(user_prompt)
            return AuditReport(
                stage="stage1_curriculum",
                target_id="big_proj",
                round_index=2,
                verdict=AuditVerdict.PASS,
                summary=f"group-{self.calls}",
                issues=[
                    AuditIssue(
                        issue_id="TMP-1",
                        severity=Severity.MINOR,
                        issue_type="insufficient_explanation",
                        description=f"note {self.calls}",
                        target_ids=[f"L{self.calls:03d}"],
                        recommended_action="polish",
                    )
                ],
            )  # type: ignore[return-value]

    cov.important.unmapped_ids = ["KP-CH003-020"]
    cov.overall.unmapped_ids = ["KP-CH003-020"]

    spy = _PartitionSpyLLM()
    merged = await run_stage1_curriculum_audit(
        project_id="big_proj",
        llm=spy,  # type: ignore[arg-type]
        master=master,
        plan=plan,
        coverage=cov,
        round_idx=2,
        reaudit_note="（修订后独立复审）",
    )
    assert spy.calls == 3
    assert merged.round_index == 2
    assert [i.issue_id for i in merged.issues] == ["AUDIT-2-1", "AUDIT-2-2", "AUDIT-2-3"]
    # Every partition sees the global module overview so it won't falsely claim sibling modules are missing
    assert all("全书完整模块目录总览" in p and "M01" in p and "M03" in p for p in spy.prompts)
    # Only the CH-003 partition sees KP-CH003-020 in its unmapped_ids (no cross-partition duplicates)
    unmapped_hits = [p for p in spy.prompts if '"unmapped_ids":["KP-CH003-020"]' in p]
    assert len(unmapped_hits) == 1


def test_group_audit_issues_merges_overlapping_lessons_and_syncs_verdict(tmp_path: Path) -> None:
    pdir = _setup_minimal_project(tmp_path, "merge_verdict_proj")
    plan = CurriculumPlan(
        course_id="C1",
        course_title="T",
        source_book="B",
        modules=[
            CurriculumModule(
                module_id="M01",
                module_title="模块一",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CH-001",
                        chapter_title="CH1",
                        lessons=[
                            LessonPlanItem(lesson_id="L117", lesson_title="A", knowledge_points=["KP-CH007-008"]),
                            LessonPlanItem(lesson_id="L118", lesson_title="B", knowledge_points=["KP-CH007-009"]),
                            LessonPlanItem(lesson_id="L155", lesson_title="C", knowledge_points=["KP-CH009-010"]),
                        ],
                    )
                ],
            )
        ],
    )
    issues = [
        AuditIssue(
            issue_id="AUDIT-1-19",
            severity=Severity.CRITICAL,
            issue_type="missing_knowledge",
            description="L117/L118 映射问题",
            target_ids=["L117", "L118"],
            related_knowledge_ids=["KP-CH007-008"],
        ),
        AuditIssue(
            issue_id="AUDIT-1-20",
            severity=Severity.CRITICAL,
            issue_type="curriculum_structure_error",
            description="L117 误挂跨章 KP",
            target_ids=["L117"],
            related_knowledge_ids=["KP-CH008-008"],
        ),
        AuditIssue(
            issue_id="AUDIT-1-21",
            severity=Severity.MAJOR,
            issue_type="dependency_error",
            description="L117 依赖顺序问题",
            target_ids=["L117"],
        ),
        AuditIssue(
            issue_id="AUDIT-1-26",
            severity=Severity.MAJOR,
            issue_type="dependency_error",
            description="L155 独立问题",
            target_ids=["L155"],
        ),
        AuditIssue(
            issue_id="AUDIT-1-33",
            severity=Severity.MAJOR,
            issue_type="curriculum_structure_error",
            description="章节命名问题",
            target_ids=["CH-010", "M18"],
        ),
        AuditIssue(
            issue_id="AUDIT-1-99",
            severity=Severity.SUGGESTION,
            issue_type="insufficient_explanation",
            description="可选润色建议",
            target_ids=["L155"],
        ),
    ]

    groups, unmatched = _group_audit_issues_by_lessons(issues[:5], plan)
    assert len(groups) == 2
    assert [i.issue_id for i in groups[0][0]] == ["AUDIT-1-19", "AUDIT-1-20", "AUDIT-1-21"]
    assert groups[0][1] == ["L117", "L118"]
    assert [i.issue_id for i in groups[1][0]] == ["AUDIT-1-26"]
    assert groups[1][1] == ["L155"]
    assert [i.issue_id for i in unmatched] == ["AUDIT-1-33"]

    # When all blocking issues are resolved/accepted, verdict turns PASS even if suggestion remains open
    report = AuditReport(
        stage="stage1_curriculum",
        target_id="merge_verdict_proj",
        round_index=1,
        verdict=AuditVerdict.NEEDS_REVISION,
        issues=issues,
    )
    for iss in report.issues:
        if iss.severity in (Severity.CRITICAL, Severity.MAJOR):
            iss.status = "resolved"
    _sync_audit_verdict_from_issues(report, pdir)
    assert report.verdict == AuditVerdict.PASS
    assert report.is_passed is True
    assert ProjectStatus.load(pdir).current_stage == "stage1_completed_awaiting_approval"


def test_deduplicate_plan_chapter_metadata_and_meta_issue_patching() -> None:
    plan = CurriculumPlan(
        course_id="C10",
        course_title="T",
        source_book="B",
        modules=[
            CurriculumModule(
                module_id="M18",
                module_title="协作基础",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CH-010",
                        chapter_title="第10章 多 Agent 协作 (Part 1)：分类维度",
                        lessons=[LessonPlanItem(lesson_id="L161", lesson_title="A", knowledge_points=["KP-CH010-001"])],
                    )
                ],
            ),
            CurriculumModule(
                module_id="M19",
                module_title="协作工程",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CH-010",
                        chapter_title="第10章 多 Agent 协作 (Part 1)：协作模式工程",
                        lessons=[LessonPlanItem(lesson_id="L167", lesson_title="B", knowledge_points=["KP-CH010-012"])],
                    )
                ],
            ),
            CurriculumModule(
                module_id="M20",
                module_title="失败治理",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CH-010",
                        chapter_title="第10章 多 Agent 协作（Part 2）：失败治理",
                        lessons=[LessonPlanItem(lesson_id="L174", lesson_title="C", knowledge_points=["KP-CH010-027"])],
                    )
                ],
            ),
        ],
    )

    # 1. Module/chapter-level audit issue like AUD-R2-006 matches M18/M19/M20 instead of skipping
    iss_meta = AuditIssue(
        issue_id="AUD-R2-006",
        severity=Severity.MINOR,
        issue_type="curriculum_structure_error",
        description="M18/M19 重复使用 Part 1",
        target_ids=["M18", "M19", "M20"],
        recommended_action="更新为 Part 1/2/3",
    )
    iss_orphan = AuditIssue(
        issue_id="AUD-R2-999",
        severity=Severity.SUGGESTION,
        issue_type="curriculum_structure_error",
        description="未知目标",
        target_ids=["M99"],
    )
    meta_groups, truly_unmatched = _group_meta_issues_by_modules([iss_meta, iss_orphan], plan)
    assert len(meta_groups) == 1
    assert [i.issue_id for i in meta_groups[0][0]] == ["AUD-R2-006"]
    assert meta_groups[0][1] == ["M18", "M19", "M20"]
    assert [i.issue_id for i in truly_unmatched] == ["AUD-R2-999"]

    # 2. Structural meta patch updates only allowed modules/chapters and leaves lessons untouched
    patch = _StructureMetaPatch(
        module_updates=[
            _ModuleMetaUpdate(
                module_id="M19",
                chapters=[_ChapterMetaUpdate(chapter_index=0, chapter_id="CH-010-P2", chapter_title="第10章 多 Agent 协作 (Part 2)：协作模式工程")],
            ),
            _ModuleMetaUpdate(
                module_id="M20",
                chapters=[_ChapterMetaUpdate(chapter_index=0, chapter_id="CH-010-P3", chapter_title="第10章 多 Agent 协作 (Part 3)：失败治理")],
            ),
        ],
        change_summary="修正 M19/M20 章节 Part 编号",
    )
    touched = _apply_structure_meta_patch_to_plan(plan, {"M18", "M19", "M20"}, patch)
    assert touched == ["M19", "M20"]
    assert plan.modules[1].chapters[0].chapter_title == "第10章 多 Agent 协作 (Part 2)：协作模式工程"
    assert plan.modules[2].chapters[0].chapter_id == "CH-010-P3"
    assert [l.lesson_id for l in plan.modules[1].chapters[0].lessons] == ["L167"]

    # 3. Deterministic A3 deduplicator fixes repeated CH-010 and duplicate (Part 1) tags upfront
    plan.modules[1].chapters[0].chapter_id = "CH-010"
    plan.modules[1].chapters[0].chapter_title = "第10章 多 Agent 协作 (Part 1)：协作模式工程"
    plan.modules[2].chapters[0].chapter_id = "CH-010"
    plan.modules[2].chapters[0].chapter_title = "第10章 多 Agent 协作（Part 2）：失败治理"
    _deduplicate_plan_chapter_metadata(plan)
    assert [m.chapters[0].chapter_id for m in plan.modules] == ["CH-010-P1", "CH-010-P2", "CH-010-P3"]
    assert "(Part 1/3)" in plan.modules[0].chapters[0].chapter_title
    assert "(Part 2/3)" in plan.modules[1].chapters[0].chapter_title
    assert "(Part 3/3)" in plan.modules[2].chapters[0].chapter_title
