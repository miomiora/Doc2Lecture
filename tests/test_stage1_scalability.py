"""Unit & integration tests for Stage 1 scalability, chunking, anti-cramming gates, and incremental ingest."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TypeVar

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from doc2lecture.compilers.pdf_parser import (
    _extract_figure_captions,
    format_pages_slice,
    parse_source_documents,
)
from doc2lecture.config import AppConfig
from doc2lecture.engine.gates import compute_and_validate_curriculum
from doc2lecture.engine.state import ProjectStatus, StepRecord, TaskStatus, compute_inputs_hash, local_now_iso
from doc2lecture.schemas.common import AuditReport, AuditVerdict, Difficulty, Importance
from doc2lecture.schemas.stage1 import (
    BookStructure,
    ChapterInfo,
    ChapterKnowledge,
    ChapterSection,
    CurriculumChapter,
    CurriculumModule,
    CurriculumPlan,
    KnowledgeDependencyGraph,
    KnowledgeMaster,
    KnowledgePoint,
    KnowledgeSource,
    LessonPlanItem,
    ParsedBook,
    ParsedPage,
    SourceDocSummary,
    SourceMappingItem,
    TocEntry,
)
from doc2lecture.server.app import create_web_app
from doc2lecture.stages.stage1_curriculum import (
    _doc_internal_toc,
    _extract_document_heading_samples,
    _normalize_plan_prerequisites,
    _split_chapter_into_extraction_chunks,
    append_project_sources,
    run_stage1_curriculum,
)

TModel = TypeVar("TModel", bound=BaseModel)


def test_per_doc_parse_cache_and_figure_captions(tmp_path: Path, monkeypatch) -> None:
    doc1 = tmp_path / "01_intro.md"
    doc2 = tmp_path / "02_rag.md"
    doc1.write_text("# Chapter 1 Intro\n图 1-1：Agent 执行闭环架构图\n正文介绍 ReAct 循环。", encoding="utf-8")
    doc2.write_text("# Chapter 2 RAG\nFigure 2.1: Hybrid Retrieval Pipeline\n表 2-1：召回指标对比\n正文介绍检索。", encoding="utf-8")

    caps = _extract_figure_captions("前言\n图 1-1：Agent 架构\nFigure 2.1: Hybrid Pipeline\n表 2-1：对比表\n普通正文")
    assert len(caps) == 3
    assert any("图 1-1" in c for c in caps)
    assert any("Figure 2.1" in c for c in caps)
    assert any("表 2-1" in c for c in caps)

    cache_dir = tmp_path / "parsed_docs"
    import doc2lecture.compilers.pdf_parser as parser_mod

    parse_calls: list[str] = []
    orig_parse_text = parser_mod.parse_text_document

    def _spy_parse_text(path: Path, max_chars_per_page: int = 2400) -> ParsedBook:
        parse_calls.append(path.name)
        return orig_parse_text(path, max_chars_per_page=max_chars_per_page)

    monkeypatch.setattr(parser_mod, "parse_text_document", _spy_parse_text)

    first = parse_source_documents([doc1], cache_dir=cache_dir)
    assert parse_calls == ["01_intro.md"]
    assert first.source_files[0].sha256

    # Adding doc2 should reuse doc1 from cache and ONLY parse doc2!
    second = parse_source_documents([doc1, doc2], cache_dir=cache_dir)
    assert parse_calls == ["01_intro.md", "02_rag.md"]
    assert len(second.source_files) == 2
    assert second.source_files[0].start_page == 1
    assert second.source_files[1].start_page == first.total_pages + 1

    # Figure annotations should surface in format_pages_slice when page has images/captions
    sample_book = ParsedBook(
        source_filename="demo.pdf",
        total_pages=1,
        pages=[
            ParsedPage(
                pdf_page=1,
                text="正文讲解外层与内层闭环。",
                char_count=12,
                has_images=True,
                figure_captions=["图 1-1：外层规划与内层执行架构图"],
            )
        ],
    )
    rendered = format_pages_slice(sample_book, 1, 1)
    assert "原书本页图表标题" in rendered
    assert "图 1-1：外层规划与内层执行架构图" in rendered


def test_bookmarkless_heading_scan_and_doc_internal_toc() -> None:
    # 220 pages with chapter headings spread all the way to page 210 (beyond old 135-page ceiling!)
    pages = []
    for p in range(1, 221):
        if p in (1, 50, 110, 165, 210):
            txt = f"第{p}章 核心机制第{p}讲\n这是本章正文内容。"
        else:
            txt = f"普通段落内容第 {p} 页。" * 3
        pages.append(ParsedPage(pdf_page=p, text=txt, char_count=len(txt)))

    samples = _extract_document_heading_samples(pages, max_samples=60)
    assert "[Page 165]" in samples
    assert "[Page 210]" in samples

    # _doc_internal_toc must exclude the synthetic level-1 root added by multi-doc merge
    doc2 = SourceDocSummary(filename="02_book.pdf", start_page=101, end_page=220, page_count=120)
    pb = ParsedBook(
        source_filename="merged",
        total_pages=220,
        toc=[
            TocEntry(level=1, title="01_book", pdf_page=1),
            TocEntry(level=2, title="Ch1", pdf_page=2),
            TocEntry(level=1, title="02_book", pdf_page=101),  # synthetic multi-doc root
        ],
        pages=pages,
        source_files=[
            SourceDocSummary(filename="01_book.pdf", start_page=1, end_page=100, page_count=100),
            doc2,
        ],
    )
    assert _doc_internal_toc(pb, doc2) == []

    # Real nested bookmarks inside doc2 (level >= 2) are preserved
    pb.toc.append(TocEntry(level=2, title="Doc2 Chapter 1", pdf_page=101))
    internal = _doc_internal_toc(pb, doc2)
    assert len(internal) == 1
    assert internal[0].title == "Doc2 Chapter 1"


def test_subchapter_chunking_handles_long_chapters_with_and_without_sections() -> None:
    pages = [
        ParsedPage(pdf_page=p, text=f"Page {p}: " + ("知识细节" * 600), char_count=2410)
        for p in range(1, 37)
    ]
    pb = ParsedBook(source_filename="big.pdf", total_pages=36, pages=pages)

    # Case 1: With section metadata -> chunks respect section boundaries without exceeding budgets
    ch_with_secs = ChapterInfo(
        chapter_id="CH-01",
        title="超长章节",
        start_pdf_page=1,
        end_pdf_page=36,
        sections=[
            ChapterSection(section_id="1.1", title="基础", start_pdf_page=1, end_pdf_page=10),
            ChapterSection(section_id="1.2", title="进阶", start_pdf_page=11, end_pdf_page=24),
            ChapterSection(section_id="1.3", title="实战", start_pdf_page=25, end_pdf_page=36),
        ],
    )
    chunks = _split_chapter_into_extraction_chunks(pb, ch_with_secs, max_chars=28000, max_pages=15)
    assert len(chunks) >= 3
    assert chunks[0][0] == 1
    assert chunks[-1][1] == 36
    # Contiguous coverage with no page gaps
    for prev, nxt in zip(chunks, chunks[1:]):
        assert nxt[0] == prev[1] + 1

    # Case 2: Without sections -> falls back cleanly to page-budget slicing
    ch_no_secs = ChapterInfo(chapter_id="CH-02", title="无小节长章", start_pdf_page=1, end_pdf_page=36)
    chunks2 = _split_chapter_into_extraction_chunks(pb, ch_no_secs, max_chars=24000, max_pages=12)
    assert len(chunks2) >= 3
    assert chunks2[0][0] == 1 and chunks2[-1][1] == 36
    for prev, nxt in zip(chunks2, chunks2[1:]):
        assert nxt[0] == prev[1] + 1


def test_anti_cramming_gate_and_prerequisite_normalization() -> None:
    # Build 40 KPs (8 lessons x 5 KPs x 10 minutes each -> mechanical 5-KP slicing!)
    kps: list[KnowledgePoint] = []
    lessons: list[LessonPlanItem] = []
    for i in range(8):
        l_kps = []
        for j in range(5):
            kid = f"KP-CH01-{i * 5 + j + 1:03d}"
            kps.append(
                KnowledgePoint(
                    knowledge_id=kid,
                    name=f"知识点 {i}-{j}",
                    chapter_id="CH-01",
                    description="详细概念",
                    importance=Importance.CORE,
                    difficulty=Difficulty.HARD if (i == 0 and j < 4) else Difficulty.MEDIUM,
                    source=KnowledgeSource(pdf_pages=[i + 1], source_section=f"1.{j + 1}"),
                )
            )
            l_kps.append(kid)
        lessons.append(
            LessonPlanItem(
                lesson_id=f"L{i + 1:03d}",
                lesson_title=f"第 {i + 1} 课",
                duration_minutes=10,
                knowledge_points=l_kps,
                # Deliberately put a KP ID in prerequisites to test normalization!
                prerequisites=["KP-CH01-001"] if i == 1 else [],
                source_mapping=[
                    SourceMappingItem(knowledge_id=kid, chapter_id="CH-01", pdf_pages=[i + 1]) for kid in l_kps
                ],
            )
        )

    master = KnowledgeMaster(project_id="p", total_count=len(kps), knowledge_points=kps)
    plan = CurriculumPlan(
        course_id="C1",
        course_title="Test",
        source_book="Book",
        modules=[
            CurriculumModule(
                module_id="M1",
                module_title="Module 1",
                chapters=[CurriculumChapter(chapter_id="CH-01", chapter_title="Ch 1", lessons=lessons)],
            )
        ],
    )

    # First verify prerequisite normalization resolves KP-CH01-001 -> L001
    _normalize_plan_prerequisites(plan, master)
    assert lessons[1].prerequisites == ["L001"]

    # Hard gate must catch BOTH hard-KP overload in L001 AND mechanical 5-KP/10-min slicing
    _, errs = compute_and_validate_curriculum(master, KnowledgeDependencyGraph(), plan)
    assert any("overload" in e.lower() and "4 hard" in e.lower() for e in errs), errs
    assert any("mechanical" in e.lower() and "5-kp" in e.lower() for e in errs), errs


class _IncrementalFakeLLM:
    """Fake LLM tracking per-role call counts for incremental & multi-doc Stage 1 verification."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def complete_structured(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        response_model: type[TModel],
    ) -> TModel:
        name = response_model.__name__
        self.calls.append((role, name))

        if name == "BookStructure":
            if "02_doc2.md" in user_prompt or "第二份" in user_prompt or "RAG" in user_prompt:
                # Deliberately return local page 1..1 and colliding CH-01 to verify rebasing & dedup!
                return BookStructure(
                    book_title="Doc2 RAG Guide",
                    core_thread="Retrieval Augmented Generation",
                    total_pages=1,
                    chapters=[
                        ChapterInfo(
                            chapter_id="CH-01",
                            title="RAG 架构与混合检索",
                            start_pdf_page=1,
                            end_pdf_page=1,
                            sections=[ChapterSection(section_id="2.1", title="混合检索", start_pdf_page=1, end_pdf_page=1)],
                        )
                    ],
                )  # type: ignore[return-value]
            return BookStructure(
                book_title="Doc1 Agents",
                core_thread="ReAct Agents",
                total_pages=1,
                chapters=[
                    ChapterInfo(
                        chapter_id="CH-01",
                        title="ReAct 推理基础",
                        start_pdf_page=1,
                        end_pdf_page=1,
                        sections=[ChapterSection(section_id="1.1", title="ReAct 原理", start_pdf_page=1, end_pdf_page=1)],
                    )
                ],
            )  # type: ignore[return-value]

        if name == "ChapterKnowledge":
            if "RAG" in user_prompt:
                return ChapterKnowledge(
                    chapter_id="CH-002",
                    chapter_title="RAG 架构与混合检索",
                    start_pdf_page=2,
                    end_pdf_page=2,
                    knowledge_points=[
                        KnowledgePoint(
                            knowledge_id="KP-CH002-001",
                            name="混合检索与重排",
                            chapter_id="CH-002",
                            description="结合 BM25 与向量检索并用 Reranker 重排。",
                            importance=Importance.CORE,
                            source=KnowledgeSource(pdf_pages=[2], source_section="2.1"),
                        )
                    ],
                )  # type: ignore[return-value]
            return ChapterKnowledge(
                chapter_id="CH-01",
                chapter_title="ReAct 推理基础",
                start_pdf_page=1,
                end_pdf_page=1,
                knowledge_points=[
                    KnowledgePoint(
                        knowledge_id="KP-CH01-001",
                        name="ReAct 循环机制",
                        chapter_id="CH-01",
                        description="推理与行动交替循环。",
                        importance=Importance.CORE,
                        source=KnowledgeSource(pdf_pages=[1], source_section="1.1"),
                    )
                ],
            )  # type: ignore[return-value]

        if name == "_ArchitectBundle":
            if "KP-CH002-001" in user_prompt:
                return response_model.model_validate(
                    {
                        "dependency_graph": KnowledgeDependencyGraph(edges=[]).model_dump(),
                        "curriculum_plan": CurriculumPlan(
                            course_id="COURSE-001",
                            course_title="RAG 模块",
                            source_book="Doc2",
                            modules=[
                                CurriculumModule(
                                    module_id="M02",
                                    module_title="RAG 检索增强模块",
                                    chapters=[
                                        CurriculumChapter(
                                            chapter_id="CH-002",
                                            chapter_title="RAG 架构与混合检索",
                                            lessons=[
                                                LessonPlanItem(
                                                    lesson_id="L001",  # Will be renumbered to L002!
                                                    lesson_title="混合检索与重排实战",
                                                    duration_minutes=14,
                                                    knowledge_points=["KP-CH002-001"],
                                                    source_mapping=[
                                                        SourceMappingItem(
                                                            knowledge_id="KP-CH002-001",
                                                            chapter_id="CH-002",
                                                            pdf_pages=[2],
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
            return response_model.model_validate(
                {
                    "dependency_graph": KnowledgeDependencyGraph(edges=[]).model_dump(),
                    "curriculum_plan": CurriculumPlan(
                        course_id="COURSE-001",
                        course_title="Agents 课程",
                        source_book="Doc1",
                        modules=[
                            CurriculumModule(
                                module_id="M01",
                                module_title="Agent 基础模块",
                                chapters=[
                                    CurriculumChapter(
                                        chapter_id="CH-01",
                                        chapter_title="ReAct 推理基础",
                                        lessons=[
                                            LessonPlanItem(
                                                lesson_id="L001",
                                                lesson_title="ReAct 推理循环精讲",
                                                duration_minutes=12,
                                                knowledge_points=["KP-CH01-001"],
                                                source_mapping=[
                                                    SourceMappingItem(
                                                        knowledge_id="KP-CH01-001",
                                                        chapter_id="CH-01",
                                                        pdf_pages=[1],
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

        if name == "AuditReport":
            return AuditReport(
                audit_id="AUD-001",
                stage="stage1",
                target_type="curriculum",
                target_id="inc_proj",
                round=1,
                verdict=AuditVerdict.PASS,
                summary="OK",
                issues=[],
            )  # type: ignore[return-value]

        raise AssertionError(f"Unexpected structured call: {role}:{name}")


@pytest.mark.asyncio
async def test_incremental_source_append_preserves_existing_cache_and_lesson_ids(tmp_path: Path) -> None:
    pdir = tmp_path / "inc_proj"
    src_dir = pdir / "source"
    src_dir.mkdir(parents=True)
    doc1 = src_dir / "01_doc1.md"
    doc1.write_text("# Chapter 1 ReAct\nThought -> Action -> Observation loop.", encoding="utf-8")

    parsed1 = parse_source_documents([doc1], cache_dir=src_dir / "parsed_docs")
    parsed_out = src_dir / "parsed_pages.json"
    parsed_out.write_text(parsed1.model_dump_json(indent=2), encoding="utf-8")
    st = ProjectStatus(
        project_id="inc_proj",
        source_pdf="source/01_doc1.md",
        source_files=["source/01_doc1.md"],
        current_stage="initialized",
        steps={
            "A0_parse_pdf": StepRecord(
                task_id="A0_parse_pdf",
                status=TaskStatus.SUCCESS,
                input_hash=compute_inputs_hash([doc1]),
                input_files=[str(doc1)],
                output_files=[str(parsed_out)],
                start_time=local_now_iso(),
                end_time=local_now_iso(),
            )
        },
    )
    st.save(pdir)

    cfg = AppConfig()
    llm1 = _IncrementalFakeLLM()
    plan1, cov1, _ = await run_stage1_curriculum(pdir, cfg, llm1)
    assert len(plan1.iter_lessons()) == 1
    assert plan1.iter_lessons()[0][2].lesson_id == "L001"
    assert cov1.core.coverage_rate == 1.0

    # Append a 2nd source document and run Stage 1 incrementally
    ext_doc2 = tmp_path / "doc2.md"
    ext_doc2.write_text("# Chapter 2 RAG\nBM25 + Dense vector retrieval + Reranker.", encoding="utf-8")
    parsed2, new_rels = append_project_sources(pdir, [(ext_doc2, None, None)])
    assert len(new_rels) == 1
    assert len(parsed2.source_files) == 2

    llm2 = _IncrementalFakeLLM()
    plan2, cov2, _ = await run_stage1_curriculum(pdir, cfg, llm2, incremental=True)
    all_lessons = plan2.iter_lessons()
    assert [les.lesson_id for _, _, les in all_lessons] == ["L001", "L002"]
    assert all_lessons[0][2].lesson_title == "ReAct 推理循环精讲"
    assert all_lessons[1][2].lesson_title == "混合检索与重排实战"
    assert cov2.core.coverage_rate == 1.0

    # Doc 1 hit both A1 per-doc cache AND A2 content-hash cache -> only 1 BookStructure + 1 ChapterKnowledge call for Doc 2!
    assert sum(1 for _, n in llm2.calls if n == "BookStructure") == 1
    assert sum(1 for _, n in llm2.calls if n == "ChapterKnowledge") == 1


def test_append_sources_web_api_endpoint(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("D2L_DISABLE_AUTO_RESUME", "1")
    app = create_web_app(projects_root=tmp_path)
    client = TestClient(app)

    create_resp = client.post(
        "/api/projects",
        data={
            "project_id": "multi_src_demo",
            "pasted_texts_json": json.dumps([{"title": "note1", "content": "# Part 1\nAgent foundations."}]),
        },
    )
    assert create_resp.status_code == 200

    append_resp = client.post(
        "/api/projects/multi_src_demo/sources",
        data={
            "pasted_texts_json": json.dumps([{"title": "note2", "content": "# Part 2\nRAG architecture."}]),
        },
    )
    assert append_resp.status_code == 200
    body = append_resp.json()
    assert body["total_source_files"] == 2
    assert len(body["added_files"]) == 1
    assert body["total_pages"] >= 2


@pytest.mark.asyncio
async def test_hierarchical_multichapter_planning_splits_batches_and_renumbers(tmp_path: Path) -> None:
    """Verify A3 automatically switches to hierarchical batch planning when >=3 chapters exist."""
    pdir = tmp_path / "hier_proj"
    src_dir = pdir / "source"
    src_dir.mkdir(parents=True)
    doc = src_dir / "01_book.md"
    doc.write_text(
        "# Ch1 Basics\nIntro text.\n\n# Ch2 Tools\nTool text.\n\n# Ch3 Memory\nMemory text.\n\n# Ch4 Eval\nEval text.",
        encoding="utf-8",
    )
    parsed = parse_source_documents([doc], max_chars_per_text_page=30, cache_dir=src_dir / "parsed_docs")
    parsed_out = src_dir / "parsed_pages.json"
    parsed_out.write_text(parsed.model_dump_json(indent=2), encoding="utf-8")
    st = ProjectStatus(
        project_id="hier_proj",
        source_pdf="source/01_book.md",
        source_files=["source/01_book.md"],
        current_stage="initialized",
        steps={
            "A0_parse_pdf": StepRecord(
                task_id="A0_parse_pdf",
                status=TaskStatus.SUCCESS,
                input_hash=compute_inputs_hash([doc]),
                input_files=[str(doc)],
                output_files=[str(parsed_out)],
                start_time=local_now_iso(),
                end_time=local_now_iso(),
            )
        },
    )
    st.save(pdir)

    total_p = parsed.total_pages
    assert total_p >= 4

    class _HierFakeLLM:
        def __init__(self) -> None:
            self.architect_calls = 0

        async def complete_structured(
            self,
            role: str,
            system_prompt: str,
            user_prompt: str,
            response_model: type[TModel],
        ) -> TModel:
            name = response_model.__name__
            if name == "BookStructure":
                return BookStructure(
                    book_title="Large Agent Book",
                    core_thread="End-to-end Agents",
                    total_pages=total_p,
                    chapters=[
                        ChapterInfo(chapter_id=f"CH-{i:02d}", title=f"第{i}章", start_pdf_page=i, end_pdf_page=i)
                        for i in range(1, 5)
                    ],
                )  # type: ignore[return-value]
            if name == "ChapterKnowledge":
                import re as _re

                m = _re.search(r"章节编号：(CH-\d+)", user_prompt)
                cid = m.group(1) if m else "CH-01"
                num = int(cid.split("-")[1])
                return ChapterKnowledge(
                    chapter_id=cid,
                    chapter_title=f"第{num}章",
                    start_pdf_page=num,
                    end_pdf_page=num,
                    knowledge_points=[
                        KnowledgePoint(
                            knowledge_id=f"KP-{cid.replace('-', '')}-001",
                            name=f"核心概念 {num}-A",
                            chapter_id=cid,
                            description="概念 A",
                            importance=Importance.CORE,
                            source=KnowledgeSource(pdf_pages=[num], source_section=f"{num}.1"),
                        ),
                        KnowledgePoint(
                            knowledge_id=f"KP-{cid.replace('-', '')}-002",
                            name=f"核心概念 {num}-B",
                            chapter_id=cid,
                            description="概念 B",
                            importance=Importance.CORE,
                            source=KnowledgeSource(pdf_pages=[num], source_section=f"{num}.2"),
                        ),
                    ],
                )  # type: ignore[return-value]
            if name == "_ArchitectBundle":
                self.architect_calls += 1
                import re as _re

                target_part = user_prompt.split("本批待排课知识点详情", 1)[-1]
                kps_in_prompt = _re.findall(r"KP-CH\d+-\d+", target_part)
                # Group by chapter in prompt
                by_ch: dict[str, list[str]] = {}
                for kid in dict.fromkeys(kps_in_prompt):
                    c_num = kid.split("-")[1][2:]
                    by_ch.setdefault(f"CH-{c_num}", []).append(kid)
                ch_objs = []
                l_idx = 1
                for cid, kids in by_ch.items():
                    ch_objs.append(
                        CurriculumChapter(
                            chapter_id=cid,
                            chapter_title=cid,
                            lessons=[
                                LessonPlanItem(
                                    lesson_id=f"L{l_idx:03d}",  # local numbering; must be globally renumbered!
                                    lesson_title=f"{cid} 精讲",
                                    duration_minutes=12 + l_idx,
                                    knowledge_points=kids,
                                    source_mapping=[
                                        SourceMappingItem(
                                            knowledge_id=k,
                                            chapter_id=cid,
                                            pdf_pages=[int(cid.split("-")[1])],
                                        )
                                        for k in kids
                                    ],
                                )
                            ],
                        )
                    )
                    l_idx += 1
                return response_model.model_validate(
                    {
                        "dependency_graph": KnowledgeDependencyGraph(edges=[]).model_dump(),
                        "curriculum_plan": CurriculumPlan(
                            course_id="COURSE-HIER",
                            course_title="Large Agent Book",
                            source_book="Large Agent Book",
                            modules=[
                                CurriculumModule(
                                    module_id="M01",
                                    module_title=f"批次模块 {self.architect_calls}",
                                    chapters=ch_objs,
                                )
                            ],
                        ).model_dump(),
                    }
                )
            if name == "AuditReport":
                return AuditReport(
                    audit_id="AUD-H",
                    stage="stage1",
                    target_type="curriculum",
                    target_id="hier_proj",
                    round=1,
                    verdict=AuditVerdict.PASS,
                    summary="PASS",
                    issues=[],
                )  # type: ignore[return-value]
            raise AssertionError(f"Unexpected call: {role}:{name}")

    cfg = AppConfig()
    cfg.pipeline.stage1_batch_target_kps = 4  # Force 4 chapters x 2 KPs into 2 batches!
    llm = _HierFakeLLM()
    plan, cov, _ = await run_stage1_curriculum(pdir, cfg, llm)
    assert llm.architect_calls == 2
    assert [les.lesson_id for _, _, les in plan.iter_lessons()] == ["L001", "L002", "L003", "L004"]
    assert [m.module_id for m in plan.modules] == ["M01", "M02"]
    assert cov.core.coverage_rate == 1.0

