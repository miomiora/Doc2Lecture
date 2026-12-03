"""Stage 1: Deterministic PDF -> Book Structure -> Chapter KP Extraction -> Curriculum & Audit."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Callable

from pydantic import BaseModel, Field

from doc2lecture.compilers.pdf_parser import format_pages_slice, parse_source_documents
from doc2lecture.config import AppConfig
from doc2lecture.engine.gates import (
    GateError,
    compute_and_validate_curriculum,
    validate_book_structure,
    validate_chapter_knowledge,
)
from doc2lecture.engine.observability import audit_context, local_engine_fingerprint, write_project_usage_summary
from doc2lecture.engine.state import (
    ProjectStatus,
    TaskStatus,
    compute_inputs_hash,
    mark_step_finished,
    mark_step_running,
)
from doc2lecture.gateways.llm_client import LLMGatewayProtocol
from doc2lecture.prompts import (
    BOOK_STRUCTURE_SYSTEM,
    CHAPTER_KP_SYSTEM,
    CURRICULUM_ARCHITECT_SYSTEM,
    CURRICULUM_AUDITOR_SYSTEM,
)
from doc2lecture.schemas.common import AuditReport
from doc2lecture.schemas.stage1 import (
    BookStructure,
    ChapterInfo,
    ChapterKnowledge,
    CoverageReport,
    CurriculumPlan,
    KnowledgeDependencyGraph,
    KnowledgeMaster,
    KnowledgePoint,
    ParsedBook,
    SourceMappingItem,
)


def _normalize_chapter_knowledge(ck: ChapterKnowledge, ch: ChapterInfo) -> tuple[int, int]:
    """Deterministically deduplicate & repair LLM KP IDs / missing page refs inside a chapter.

    Returns (dropped_exact_dups, renamed_id_count).
    """
    prefix = f"KP-{ch.chapter_id.replace('-', '')}-"
    deduped: list[KnowledgePoint] = []
    seen_content: set[tuple[str, str]] = set()
    dropped_dups = 0

    for kp in ck.knowledge_points:
        key = (kp.name.strip().lower(), kp.description.strip()[:60].lower())
        if key[0] and key in seen_content:
            dropped_dups += 1
            continue
        seen_content.add(key)
        deduped.append(kp)

    ck.knowledge_points = deduped

    # Reserve valid, unique canonical IDs already belonging to this chapter
    existing_canonical: set[str] = {
        kp.knowledge_id for kp in ck.knowledge_points if kp.knowledge_id.startswith(prefix)
    }
    seen_ids: set[str] = set()
    next_seq = 1
    renamed_count = 0

    for kp in ck.knowledge_points:
        kp.chapter_id = ch.chapter_id
        orig_id = (kp.knowledge_id or "").strip()
        if not orig_id.startswith(prefix) or orig_id in seen_ids:
            while True:
                cand = f"{prefix}{next_seq:03d}"
                next_seq += 1
                if cand not in seen_ids and cand not in existing_canonical:
                    kp.knowledge_id = cand
                    existing_canonical.add(cand)
                    renamed_count += 1
                    break
        seen_ids.add(kp.knowledge_id)
        if not kp.source.pdf_pages:
            kp.source.pdf_pages = [ch.start_pdf_page]

    return dropped_dups, renamed_count


def _format_compact_kp_digest(master: KnowledgeMaster) -> str:
    """Compact 1-line-per-KP representation so 400+ KP books stay well within LLM context limits."""
    lines: list[str] = []
    for kp in master.knowledge_points:
        imp = kp.importance.value if hasattr(kp.importance, "value") else str(kp.importance)
        diff = kp.difficulty.value if hasattr(kp.difficulty, "value") else str(kp.difficulty)
        dur = kp.teaching_requirements.recommended_duration
        pre = ",".join(kp.prerequisites) if kp.prerequisites else "-"
        pages = ",".join(str(p) for p in kp.source.pdf_pages[:4]) if kp.source.pdf_pages else "-"
        desc = " ".join(kp.description.split())[:88]
        lines.append(f"{kp.knowledge_id} | {kp.chapter_id} | {imp} | {diff} | {dur}m | {kp.name} | pre:{pre} | P{pages} | {desc}")
    return "\n".join(lines)


def format_curriculum_plan_for_audit(plan: CurriculumPlan) -> str:
    """Serialize CurriculumPlan compactly for LLM audit (omits redundant backfilled source_mapping & indent whitespace)."""
    payload = plan.model_dump()
    for mod in payload.get("modules") or []:
        for ch in mod.get("chapters") or []:
            for les in ch.get("lessons") or []:
                les.pop("source_mapping", None)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def build_curriculum_audit_prompt(
    master: KnowledgeMaster,
    kp_payload_text: str,
    plan: CurriculumPlan,
    coverage: CoverageReport,
    round_idx: int,
    *,
    reaudit_note: str = "",
) -> str:
    """Build Stage 1 A4 audit prompt with static KP table FIRST so multi-round audits hit KV prefix cache."""
    cov_compact = json.dumps(coverage.model_dump(), ensure_ascii=False, separators=(",", ":"))
    plan_compact = format_curriculum_plan_for_audit(plan)
    return (
        f"知识点主表（共 {master.total_count} 项）：\n{kp_payload_text}\n\n"
        f"当前轮次：第 {round_idx} 轮{reaudit_note}\n"
        f"程序实算覆盖率报告：\n{cov_compact}\n\n"
        f"待审课程规划：\n{plan_compact}"
    )


def _backfill_plan_source_mapping(plan: CurriculumPlan, master: KnowledgeMaster) -> None:
    """Deterministically populate LessonPlanItem.source_mapping from KnowledgeMaster."""
    kp_map = {kp.knowledge_id: kp for kp in master.knowledge_points}
    for _, _, lesson in plan.iter_lessons():
        if lesson.source_mapping:
            continue
        lesson.source_mapping = [
            SourceMappingItem(
                knowledge_id=kid,
                chapter_id=kp_map[kid].chapter_id,
                pdf_pages=list(kp_map[kid].source.pdf_pages),
            )
            for kid in lesson.knowledge_points
            if kid in kp_map
        ]


class _ArchitectBundle(BaseModel):
    """Combined structured output from Curriculum Architect in a single coherent pass."""

    dependency_graph: KnowledgeDependencyGraph = Field(default_factory=KnowledgeDependencyGraph)
    curriculum_plan: CurriculumPlan


def render_curriculum_outline_md(plan: CurriculumPlan, coverage: CoverageReport) -> str:
    lines = [
        f"# {plan.course_title}（课程规划大纲）",
        "",
        f"- **原书**：{plan.source_book}",
        f"- **Core 知识点覆盖率**：{coverage.core.coverage_rate * 100:.1f}% ({coverage.core.mapped}/{coverage.core.total})",
        f"- **Important 知识点覆盖率**：{coverage.important.coverage_rate * 100:.1f}% ({coverage.important.mapped}/{coverage.important.total})",
        f"- **依赖图无环检查**：{'PASS' if coverage.dag_is_acyclic else 'FAIL'}",
        "",
    ]
    if plan.design_rationale:
        lines.extend(["## 设计说明", "", plan.design_rationale, ""])

    total_min = 0
    lesson_cnt = 0
    for mod in plan.modules:
        lines.append(f"## {mod.module_id}：{mod.module_title}")
        lines.append("")
        for ch in mod.chapters:
            lines.append(f"### {ch.chapter_id}：{ch.chapter_title}")
            for les in ch.lessons:
                total_min += les.duration_minutes
                lesson_cnt += 1
                opt = " [选修]" if les.is_optional else ""
                lines.append(
                    f"- **{les.lesson_id}** `{les.lesson_title}`（{les.duration_minutes} 分钟）{opt} — 知识点：`{', '.join(les.knowledge_points)}`"
                )
            lines.append("")
    lines.insert(3, f"- **总课时数**：{lesson_cnt} 节（预计总时长 {total_min} 分钟）")
    return "\n".join(lines)


async def run_stage1_curriculum(
    project_dir: Path,
    config: AppConfig,
    llm: LLMGatewayProtocol,
    chapter_filter: set[str] | None = None,
    force: bool = False,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[CurriculumPlan, CoverageReport, AuditReport]:
    def _emit(msg: str) -> None:
        if on_progress:
            try:
                on_progress(msg)
            except Exception:
                pass

    status = ProjectStatus.load(project_dir)
    status.current_stage = "stage1_running"
    status.save(project_dir)

    source_dir = project_dir / "source"
    source_paths = status.resolved_source_paths(project_dir)
    if not source_paths:
        raise FileNotFoundError(f"No source documents configured in {project_dir / 'project_status.json'}.")
    parsed_json_path = source_dir / "parsed_pages.json"

    stage1_dir = project_dir / "stage1_curriculum"
    chapters_dir = stage1_dir / "chapters"
    chapters_dir.mkdir(parents=True, exist_ok=True)

    # -------------------------------------------------------------------------
    # A0: Parse source documents (single/multi PDF & plain text) deterministically
    # -------------------------------------------------------------------------
    a0_hash = compute_inputs_hash(source_paths)
    a0_step = status.steps.get("A0_parse_pdf")
    if not force and a0_step and a0_step.can_skip(a0_hash):
        parsed_book = ParsedBook.model_validate_json(parsed_json_path.read_text(encoding="utf-8"))
        _emit(f"[A0] 命中文档解析缓存：共 {parsed_book.total_pages} 页（{len(source_paths)} 份资料）")
    else:
        _emit(f"[A0] 正在解析 {len(source_paths)} 份源文档...")
        rec = mark_step_running(status.steps, "A0_parse_pdf", source_paths, a0_hash)
        status.save(project_dir)
        parsed_book = parse_source_documents(source_paths)
        parsed_json_path.write_text(parsed_book.model_dump_json(indent=2), encoding="utf-8")
        mark_step_finished(
            rec,
            TaskStatus.SUCCESS,
            [parsed_json_path],
            fingerprint=local_engine_fingerprint(
                "local:pymupdf+text_parser",
                note=f"docs={len(source_paths)} | pages={parsed_book.total_pages}",
            ),
        )
        status.save(project_dir)
        _emit(f"[A0] 文档解析完成：共 {parsed_book.total_pages} 页")

    # -------------------------------------------------------------------------
    # A1: Book Structure Identification
    # -------------------------------------------------------------------------
    structure_path = stage1_dir / "book_structure.json"
    a1_hash = compute_inputs_hash([parsed_json_path])
    a1_step = status.steps.get("A1_book_structure")
    if not force and a1_step and a1_step.can_skip(a1_hash):
        book_structure = BookStructure.model_validate_json(structure_path.read_text(encoding="utf-8"))
        _emit(f"[A1] 命中全书结构缓存：共识别 {len(book_structure.chapters)} 个章节")
    else:
        _emit(f"[A1] 正在调用大模型识别全书目录与章节结构（共 {parsed_book.total_pages} 页）...")
        rec = mark_step_running(status.steps, "A1_book_structure", [parsed_json_path], a1_hash)
        status.save(project_dir)
        toc_text = "\n".join(
            f"{'  ' * (t.level - 1)}- {t.title} (PDF Page {t.pdf_page})" for t in parsed_book.toc
        ) or "（本书无内嵌 PDF 书签目录，请结合采样页面正文目录识别）"
        front_pages = format_pages_slice(parsed_book, 1, min(15, parsed_book.total_pages), max_chars_per_page=2500)
        # Also include brief header snippets across the book when TOC bookmarks are absent
        heading_samples = ""
        if not parsed_book.toc and parsed_book.total_pages > 15:
            snippets = [
                f"[Page {p.pdf_page}] {p.text[:220].replace(chr(10), ' ')}"
                for p in parsed_book.pages[15:]
                if p.char_count > 20
            ]
            heading_samples = "\n\n后续页面首行索引采样：\n" + "\n".join(snippets[:120])

        prompt = (
            f"文件名：{parsed_book.source_filename}\n"
            f"总页数（total_pages）：{parsed_book.total_pages}\n"
            f"疑似扫描或异常页：{parsed_book.suspect_pages}\n\n"
            f"内嵌书签目录（TOC）：\n{toc_text}\n\n"
            f"前部页面原文：\n{front_pages}{heading_samples}"
        )
        with audit_context(project_dir=project_dir, stage="stage1", step_id="A1_book_structure") as a1_audit:
            book_structure = await llm.complete_structured(
                role="book_analyst",
                system_prompt=BOOK_STRUCTURE_SYSTEM,
                user_prompt=prompt,
                response_model=BookStructure,
            )
            a1_fp = a1_audit.to_fingerprint(note=f"chapters={len(book_structure.chapters)}")
        book_structure.total_pages = parsed_book.total_pages
        errs = validate_book_structure(book_structure, parsed_book.total_pages)
        if errs:
            mark_step_finished(rec, TaskStatus.FAILED, error_message="; ".join(errs), fingerprint=a1_fp)
            status.save(project_dir)
            raise GateError("A1_book_structure", errs)

        structure_path.write_text(book_structure.model_dump_json(indent=2), encoding="utf-8")
        mark_step_finished(rec, TaskStatus.SUCCESS, [structure_path], fingerprint=a1_fp)
        status.save(project_dir)
        _emit(f"[A1] 全书结构识别完成：《{book_structure.book_title}》，共 {len(book_structure.chapters)} 章")

    # -------------------------------------------------------------------------
    # A2: Per-Chapter Knowledge Extraction (bounded concurrency = 3)
    # -------------------------------------------------------------------------
    target_chapters: list[ChapterInfo] = [
        ch for ch in book_structure.chapters
        if (not chapter_filter or ch.chapter_id in chapter_filter)
    ]
    if not target_chapters:
        available_chs = ", ".join(c.chapter_id for c in book_structure.chapters)
        raise ValueError(f"No chapters matched filter {chapter_filter} (available: {available_chs}).")

    sem = asyncio.Semaphore(max(1, config.pipeline.chapter_concurrency))
    total_ch_count = len(target_chapters)
    done_ch_count = 0
    _emit(f"[A2] 开始逐章提取知识点（共 {total_ch_count} 章，并发数 {max(1, config.pipeline.chapter_concurrency)}）...")

    async def _extract_one_chapter(ch: ChapterInfo, extra_hint: str = "") -> ChapterKnowledge:
        nonlocal done_ch_count
        ch_file = chapters_dir / f"{ch.chapter_id}_knowledge.json"
        task_key = f"A2_extract_{ch.chapter_id}"
        ch_hash = compute_inputs_hash(
            [parsed_json_path, structure_path],
            {"chapter_id": ch.chapter_id, "hint": extra_hint},
        )
        existing_step = status.steps.get(task_key)
        if not force and not extra_hint and existing_step and existing_step.can_skip(ch_hash):
            ck = ChapterKnowledge.model_validate_json(ch_file.read_text(encoding="utf-8"))
            done_ch_count += 1
            _emit(f"[A2] ({done_ch_count}/{total_ch_count}) 命中缓存：{ch.chapter_id} 《{ch.title}》({len(ck.knowledge_points)} 个知识点)")
            return ck

        async with sem:
            _emit(f"[A2] 正在提取 {ch.chapter_id} 《{ch.title}》(P{ch.start_pdf_page}~P{ch.end_pdf_page})...")
            rec = mark_step_running(status.steps, task_key, [parsed_json_path, structure_path], ch_hash)
            status.save(project_dir)
            pages_text = format_pages_slice(parsed_book, ch.start_pdf_page, ch.end_pdf_page)
            u_prompt = (
                f"章节编号：{ch.chapter_id}\n"
                f"章节标题：{ch.title}\n"
                f"PDF 页码范围：{ch.start_pdf_page} ~ {ch.end_pdf_page}\n"
                f"{extra_hint}\n\n"
                f"章节完整原文：\n{pages_text}"
            )
            with audit_context(project_dir=project_dir, stage="stage1", step_id=task_key) as ch_audit:
                ck = await llm.complete_structured(
                    role="book_analyst",
                    system_prompt=CHAPTER_KP_SYSTEM,
                    user_prompt=u_prompt,
                    response_model=ChapterKnowledge,
                )
                ck.chapter_id = ch.chapter_id
                ck.start_pdf_page = ch.start_pdf_page
                ck.end_pdf_page = ch.end_pdf_page
                dropped_dups, renamed_cnt = _normalize_chapter_knowledge(ck, ch)
                if dropped_dups or renamed_cnt:
                    _emit(
                        f"[A2] {ch.chapter_id} 自动规整：去重 {dropped_dups} 项，顺延重排重复/越界编号 {renamed_cnt} 项"
                    )

                errs = validate_chapter_knowledge(ck)
                if errs:
                    # One automatic targeted retry if extraction still failed gate (e.g., empty chapter)
                    _emit(f"[A2] {ch.chapter_id} 首次校验未通过（{errs[0]}），自动重试 1 次...")
                    ck = await llm.complete_structured(
                        role="book_analyst",
                        system_prompt=CHAPTER_KP_SYSTEM,
                        user_prompt=f"{u_prompt}\n\n【上一次输出校验失败，请务必修正】\n" + "\n".join(errs),
                        response_model=ChapterKnowledge,
                    )
                    ck.chapter_id = ch.chapter_id
                    ck.start_pdf_page = ch.start_pdf_page
                    ck.end_pdf_page = ch.end_pdf_page
                    _normalize_chapter_knowledge(ck, ch)
                    errs = validate_chapter_knowledge(ck)
                    if errs:
                        mark_step_finished(
                            rec,
                            TaskStatus.FAILED,
                            error_message="; ".join(errs),
                            fingerprint=ch_audit.to_fingerprint(note=f"chapter={ch.chapter_id}"),
                        )
                        status.save(project_dir)
                        raise GateError(task_key, errs)

                ch_fp = ch_audit.to_fingerprint(note=f"chapter={ch.chapter_id} | kps={len(ck.knowledge_points)}")

            ch_file.write_text(ck.model_dump_json(indent=2), encoding="utf-8")
            mark_step_finished(rec, TaskStatus.SUCCESS, [ch_file], fingerprint=ch_fp)
            status.save(project_dir)
            if not extra_hint:
                done_ch_count += 1
            _emit(f"[A2] ({done_ch_count}/{total_ch_count}) 完成 {ch.chapter_id} 《{ch.title}》：提取 {len(ck.knowledge_points)} 个知识点")
            return ck

    # Preserve deterministic chapter order on gather
    chapter_kps: list[ChapterKnowledge] = list(
        await asyncio.gather(*[_extract_one_chapter(ch) for ch in target_chapters])
    )

    # -------------------------------------------------------------------------
    # A3 + A4 + A5: Curriculum Design + Hard Gate + Independent Audit Repair Loop
    # -------------------------------------------------------------------------
    master_path = stage1_dir / "knowledge_master.json"
    dep_path = stage1_dir / "knowledge_dependency.json"
    plan_path = stage1_dir / "curriculum_plan.json"
    outline_path = stage1_dir / "curriculum_outline.md"
    coverage_path = stage1_dir / "coverage_report.json"
    audit_path = stage1_dir / "curriculum_audit.json"

    ch_files = [chapters_dir / f"{ch.chapter_id}_knowledge.json" for ch in target_chapters]
    a3_hash = compute_inputs_hash([structure_path, *ch_files])
    a3_step = status.steps.get("A3_curriculum_and_audit")
    if not force and a3_step and a3_step.can_skip(a3_hash):
        plan = CurriculumPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
        coverage = CoverageReport.model_validate_json(coverage_path.read_text(encoding="utf-8"))
        audit = AuditReport.model_validate_json(audit_path.read_text(encoding="utf-8"))
        return plan, coverage, audit

    rec_a3 = mark_step_running(status.steps, "A3_curriculum_and_audit", [structure_path, *ch_files], a3_hash)
    status.save(project_dir)

    repair_feedback = ""
    max_rounds = max(1, config.pipeline.max_stage1_repair_rounds)
    last_plan: CurriculumPlan | None = None
    last_coverage: CoverageReport | None = None
    last_audit: AuditReport | None = None

    with audit_context(project_dir=project_dir, stage="stage1", step_id="A3_curriculum_and_audit") as a3_audit:
        for round_idx in range(1, max_rounds + 1):
            # Assemble KnowledgeMaster deterministically from extracted chapter KPs
            all_kps: list[KnowledgePoint] = []
            seen_kp_ids: set[str] = set()
            for ck in chapter_kps:
                errs = validate_chapter_knowledge(ck, seen_kp_ids)
                if errs:
                    raise GateError("A3_knowledge_merge", errs)
                for kp in ck.knowledge_points:
                    seen_kp_ids.add(kp.knowledge_id)
                    all_kps.append(kp)

            master = KnowledgeMaster(
                project_id=status.project_id,
                total_count=len(all_kps),
                knowledge_points=all_kps,
            )
            master_path.write_text(master.model_dump_json(indent=2), encoding="utf-8")
            _emit(f"[A3] 第 {round_idx}/{max_rounds} 轮：已汇总 {master.total_count} 个知识点，正在规划课程大纲与依赖图...")

            kp_payload_text = (
                _format_compact_kp_digest(master)
                if master.total_count > 30
                else json.dumps(master.model_dump(), ensure_ascii=False, separators=(",", ":"))
            )
            arch_prompt = (
                f"书籍名称：{book_structure.book_title}\n"
                f"核心主线：{book_structure.core_thread}\n"
                f"全书提取知识点主表（共 {master.total_count} 项，格式：ID | 章节 | 重要度 | 难度 | 时长 | 名称 | 前置 | 页码 | 简述）：\n"
                f"{kp_payload_text}\n\n"
                "提示：每节课的 `source_mapping` 可直接留空 `[]`，系统会按 `knowledge_points` 自动回填精确页码以节省输出长度。"
            )
            if repair_feedback:
                arch_prompt += f"\n\n【上一轮质量审核与硬闸门反馈（必须逐条修复）】\n{repair_feedback}"

            bundle = await llm.complete_structured(
                role="curriculum_architect",
                system_prompt=CURRICULUM_ARCHITECT_SYSTEM,
                user_prompt=arch_prompt,
                response_model=_ArchitectBundle,
            )
            dep_graph = bundle.dependency_graph
            plan = bundle.curriculum_plan
            _backfill_plan_source_mapping(plan, master)
            coverage, gate_errors = compute_and_validate_curriculum(master, dep_graph, plan)

            dep_path.write_text(dep_graph.model_dump_json(indent=2), encoding="utf-8")
            plan_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
            coverage_path.write_text(coverage.model_dump_json(indent=2), encoding="utf-8")
            outline_path.write_text(render_curriculum_outline_md(plan, coverage), encoding="utf-8")

            last_plan, last_coverage = plan, coverage

            if gate_errors:
                _emit(f"[A3] 第 {round_idx} 轮硬闸门未通过（{len(gate_errors)} 项），准备自动修复...")
                repair_feedback = "程序硬闸门未通过：\n- " + "\n- ".join(gate_errors)
                if round_idx == max_rounds:
                    mark_step_finished(
                        rec_a3,
                        TaskStatus.NEEDS_REVIEW,
                        error_message=repair_feedback,
                        fingerprint=a3_audit.to_fingerprint(note=f"rounds={round_idx}"),
                    )
                    status.unresolved_issues = gate_errors
                    status.current_stage = "stage1_needs_review"
                    status.save(project_dir)
                    raise GateError("A3_curriculum_gate", gate_errors)
                continue

            # Independent semantic audit (A4)
            _emit(f"[A4] 第 {round_idx}/{max_rounds} 轮：大纲已通过硬闸门（共 {len(plan.iter_lessons())} 节课），正在执行独立教学审计...")
            audit_prompt = build_curriculum_audit_prompt(
                master=master,
                kp_payload_text=kp_payload_text,
                plan=plan,
                coverage=coverage,
                round_idx=round_idx,
            )
            audit = await llm.complete_structured(
                role="curriculum_auditor",
                system_prompt=CURRICULUM_AUDITOR_SYSTEM,
                user_prompt=audit_prompt,
                response_model=AuditReport,
            )
            audit.stage = "stage1_curriculum"
            audit.target_id = status.project_id
            audit.round_index = round_idx
            audit_path.write_text(audit.model_dump_json(indent=2), encoding="utf-8")
            last_audit = audit

            if audit.is_passed:
                _emit(f"[A4] 课程大纲通过独立审计（共 {len(plan.iter_lessons())} 节课），等待人工确认放行！")
                mark_step_finished(
                    rec_a3,
                    TaskStatus.SUCCESS,
                    [master_path, dep_path, plan_path, outline_path, coverage_path, audit_path],
                    fingerprint=a3_audit.to_fingerprint(note=f"rounds={round_idx} | lessons={len(plan.iter_lessons())}"),
                )
                status.unresolved_issues = []
                status.current_stage = "stage1_completed_awaiting_approval"
                status.save(project_dir)
                write_project_usage_summary(project_dir)
                return plan, coverage, audit

            # Route missing_knowledge issues back to Book Analyst if any chapter was flagged
            blocking = audit.blocking_issues
            _emit(f"[A4] 第 {round_idx} 轮审计提出 {len(blocking)} 条阻断项，正在触发自动修订...")
            flagged_chapters = {
                tid for issue in blocking
                if issue.issue_type in ("missing_knowledge", "source_error")
                for tid in issue.target_ids if tid.startswith("CH-")
            }
            if flagged_chapters and round_idx < max_rounds:
                hint_msg = "\n".join(f"- {i.issue_id}: {i.description} ({i.recommended_action})" for i in blocking)
                updated_list: list[ChapterKnowledge] = []
                for ch, old_ck in zip(target_chapters, chapter_kps, strict=True):
                    if ch.chapter_id in flagged_chapters:
                        new_ck = await _extract_one_chapter(ch, extra_hint=f"【审核补提要求】\n{hint_msg}")
                        updated_list.append(new_ck)
                    else:
                        updated_list.append(old_ck)
                chapter_kps = updated_list

            repair_feedback = "\n".join(
                f"- [{i.severity}] {i.issue_type} (targets={i.target_ids}): {i.description} -> 建议：{i.recommended_action}"
                for i in blocking
            )

        a3_fp = a3_audit.to_fingerprint(note=f"rounds={max_rounds} | needs_review")

    # Max repair rounds reached with open blocking issues -> pause for human review
    unresolved = [f"{i.issue_id} ({i.severity}): {i.description}" for i in (last_audit.blocking_issues if last_audit else [])]
    mark_step_finished(
        rec_a3,
        TaskStatus.NEEDS_REVIEW,
        [master_path, dep_path, plan_path, outline_path, coverage_path, audit_path],
        error_message=f"Reached max repair rounds ({max_rounds}) with {len(unresolved)} open blocking issue(s).",
        fingerprint=a3_fp,
    )
    status.unresolved_issues = unresolved
    status.current_stage = "stage1_needs_review"
    status.save(project_dir)
    assert last_plan is not None and last_coverage is not None and last_audit is not None
    return last_plan, last_coverage, last_audit
