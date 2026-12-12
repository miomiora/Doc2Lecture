"""Unit tests for deterministic gates, DAG cycle detection, SVG validation, and zero-drift Timeline/SRT compiler."""

from __future__ import annotations

from doc2lecture.compilers.timeline_compiler import compile_timeline_and_srt
from doc2lecture.engine.gates import (
    compute_and_validate_curriculum,
    detect_dag_cycles,
    validate_svg_code,
)
from doc2lecture.schemas.common import Importance
from doc2lecture.schemas.stage1 import (
    CurriculumChapter,
    CurriculumModule,
    CurriculumPlan,
    KnowledgeDependencyEdge,
    KnowledgeDependencyGraph,
    KnowledgeMaster,
    KnowledgePoint,
    KnowledgeSource,
    LessonPlanItem,
)
from doc2lecture.schemas.stage3 import (
    AudioManifest,
    AudioParagraphItem,
    ParagraphAlignment,
    SceneSpec,
    Storyboard,
    TransitionSpec,
    WordAlignment,
)


def test_dag_cycle_detection() -> None:
    acyclic = KnowledgeDependencyGraph(
        edges=[
            KnowledgeDependencyEdge(from_kp_id="KP-1", to_kp_id="KP-2"),
            KnowledgeDependencyEdge(from_kp_id="KP-2", to_kp_id="KP-3"),
        ]
    )
    assert detect_dag_cycles(acyclic) == []

    cyclic = KnowledgeDependencyGraph(
        edges=[
            KnowledgeDependencyEdge(from_kp_id="KP-1", to_kp_id="KP-2"),
            KnowledgeDependencyEdge(from_kp_id="KP-2", to_kp_id="KP-3"),
            KnowledgeDependencyEdge(from_kp_id="KP-3", to_kp_id="KP-1"),
        ]
    )
    cycle_nodes = detect_dag_cycles(cyclic)
    assert set(cycle_nodes) == {"KP-1", "KP-2", "KP-3"}


def test_curriculum_coverage_gate_catches_unmapped_core_kp() -> None:
    master = KnowledgeMaster(
        project_id="test",
        total_count=2,
        knowledge_points=[
            KnowledgePoint(
                knowledge_id="KP-CH001-001",
                name="ReAct Loop",
                chapter_id="CH-001",
                description="Thought-Action-Observation",
                importance=Importance.CORE,
                source=KnowledgeSource(pdf_pages=[1]),
            ),
            KnowledgePoint(
                knowledge_id="KP-CH001-002",
                name="Tool Schema",
                chapter_id="CH-001",
                description="JSON Schema for tools",
                importance=Importance.CORE,
                source=KnowledgeSource(pdf_pages=[2]),
            ),
        ],
    )
    plan = CurriculumPlan(
        course_id="C-01",
        course_title="Agent Course",
        source_book="Book",
        modules=[
            CurriculumModule(
                module_id="MOD-001",
                module_title="Basics",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CCH-001",
                        chapter_title="Intro",
                        lessons=[
                            LessonPlanItem(
                                lesson_id="L001",
                                lesson_title="Intro to ReAct",
                                duration_minutes=10,
                                knowledge_points=["KP-CH001-001"],
                            )
                        ],
                    )
                ],
            )
        ],
    )
    report, errors = compute_and_validate_curriculum(master, KnowledgeDependencyGraph(), plan)
    assert report.core.coverage_rate == 0.5
    assert "KP-CH001-002" in report.core.unmapped_ids
    assert any("Core knowledge coverage" in e for e in errors)


def test_svg_static_validator() -> None:
    good_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080">'
        '<rect x="0" y="0" width="1920" height="1080" fill="#FAF8F5"/>'
        '<text x="100" y="120" fill="#1E293B" font-family="Noto Sans SC">Agent Architecture</text>'
        "</svg>"
    )
    assert validate_svg_code(good_svg) == []

    bad_font_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080">'
        '<text x="100" y="120" font-family="Microsoft YaHei">Commercial Font</text>'
        "</svg>"
    )
    assert any("proprietary font" in e.lower() for e in validate_svg_code(bad_font_svg))

    bad_external = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080">'
        '<image href="https://example.com/pic.png" x="0" y="0" width="100" height="100"/>'
        "</svg>"
    )
    errs = validate_svg_code(bad_external)
    assert any("external URL" in e for e in errs)

    bad_viewbox = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 600"></svg>'
    assert any("viewBox" in e for e in validate_svg_code(bad_viewbox))


def test_timeline_compiler_exact_xfade_invariant_and_partial_alignment() -> None:
    """Verify exact match with 8021 overlap rules:
    Scene 1 [0..3300] with fade 300ms -> start=0, duration=3600
    Scene 2 [3300..8900] with cut 0ms -> start=3300, duration=5600
    Scene 3 [8900..11900] last scene  -> start=8900, duration=3000
    Effective duration = 3600 + 5600 - 300 + 3000 = 11900ms (0ms drift).
    """
    audio = AudioManifest(
        lesson_id="L001",
        total_duration_ms=11900,
        paragraphs=[
            AudioParagraphItem(paragraph_id="P-001", start_ms=0, end_ms=3050, duration_ms=3050, gap_after_ms=250),
            AudioParagraphItem(paragraph_id="P-002", start_ms=3300, end_ms=8650, duration_ms=5350, gap_after_ms=250),
            AudioParagraphItem(paragraph_id="P-003", start_ms=8900, end_ms=11900, duration_ms=3000, gap_after_ms=0),
        ],
    )
    storyboard = Storyboard(
        lesson_id="L001",
        mode="fast",
        total_audio_ms=11900,
        scenes=[
            SceneSpec(
                scene_id="SCENE-001",
                sequence=1,
                paragraph_ids=["P-001"],
                knowledge_ids=["KP-CH001-001"],
                narration="大家好，欢迎来到第一节课。",
                audio_start_ms=0,
                audio_end_ms=3300,
                visual_purpose="开场",
                visual_description="标题卡片",
                composition="居中",
                asset_ids=["ASSET-001"],
                transition_out=TransitionSpec(type="fade", duration_ms=300),
            ),
            SceneSpec(
                scene_id="SCENE-002",
                sequence=2,
                paragraph_ids=["P-002"],
                knowledge_ids=["KP-CH001-001"],
                narration="首先我们来看智能体的感知与推理循环，它决定了工具调用的时机。",
                audio_start_ms=3300,
                audio_end_ms=8900,
                visual_purpose="机制讲解",
                visual_description="循环流程图",
                composition="左右布局",
                asset_ids=["ASSET-002"],
                transition_out=TransitionSpec(type="cut", duration_ms=0),
            ),
            SceneSpec(
                scene_id="SCENE-003",
                sequence=3,
                paragraph_ids=["P-003"],
                knowledge_ids=["KP-CH001-001"],
                narration="下一节我们将深入代码实现。",
                audio_start_ms=8900,
                audio_end_ms=11900,
                visual_purpose="总结预告",
                visual_description="总结卡片",
                composition="居中",
                asset_ids=["ASSET-003"],
                transition_out=TransitionSpec(type="cut", duration_ms=0),
            ),
        ],
    )
    alignments = {
        "P-002": ParagraphAlignment(
            paragraph_id="P-002",
            alignment_status="PARTIAL",
            words=[
                WordAlignment(word="首先", start_ms=3300, end_ms=3700, aligned=True),
                WordAlignment(word="智能体", start_ms=4200, end_ms=4800, aligned=True),
                WordAlignment(word="循环", start_ms=0, end_ms=0, aligned=False),
                WordAlignment(word="时机", start_ms=8100, end_ms=8600, aligned=True),
            ],
        )
    }
    narration_map = {
        "P-001": "大家好，欢迎来到第一节课。",
        "P-002": "首先我们来看智能体的感知与推理循环，它决定了工具调用的时机。",
        "P-003": "下一节我们将深入代码实现。",
    }

    timeline, subs, srt_text, val = compile_timeline_and_srt(
        storyboard=storyboard,
        audio_manifest=audio,
        alignments=alignments,
        narration_by_pid=narration_map,
    )

    assert val.is_valid, val.errors
    assert val.drift_ms == 0
    assert [(s.scene_id, s.start_ms, s.duration_ms) for s in timeline.scenes] == [
        ("SCENE-001", 0, 3600),
        ("SCENE-002", 3300, 5600),
        ("SCENE-003", 8900, 3000),
    ]
    assert len(subs) >= 3
    assert "00:00:00,000 -->" in srt_text
    # Monotonic non-overlapping SRT entries
    for i in range(len(subs) - 1):
        assert subs[i].end_ms <= subs[i + 1].start_ms


def test_deepseek_model_alias_and_pdf_slicer(tmp_path) -> None:
    import pymupdf
    from doc2lecture.compilers.pdf_parser import parse_pdf_book, slice_pdf_book
    from doc2lecture.config import LLMConfig

    cfg = LLMConfig(base_url="https://api.deepseek.com", default_model="DeepSeek-V4.1-Flash-1017")
    assert cfg.model_for_role("script_writer") == "deepseek-flash"

    src_pdf = tmp_path / "big.pdf"
    doc = pymupdf.open()
    for idx in range(1, 6):
        page = doc.new_page()
        page.insert_text((72, 72), f"Page {idx} content")
    doc.set_toc([[1, "Ch1", 1], [2, "Sec 1.1", 3], [3, "Sub 1.1.5", 4]])
    doc.save(str(src_pdf))
    doc.close()

    sliced_pdf = tmp_path / "mini.pdf"
    cnt = slice_pdf_book(src_pdf, sliced_pdf, 3, 4)
    assert cnt == 2
    parsed = parse_pdf_book(sliced_pdf)
    assert parsed.total_pages == 2
    assert parsed.toc[0].level == 1
    assert parsed.toc[0].pdf_page == 1
    assert "Page 3 content" in parsed.pages[0].text


def test_pro_html_and_remotion_static_validators() -> None:
    from doc2lecture.engine.gates import validate_html_anim_code, validate_remotion_tsx_code

    good_html = (
        "<!DOCTYPE html><html><body><div id='a'></div>"
        "<script>const NS='http://www.w3.org/2000/svg'; window.renderAt = function(t) { document.getElementById('a').textContent = t; };</script>"
        "</body></html>"
    )
    assert validate_html_anim_code(good_html) == []

    bad_html = "<html><body><script src='https://cdn.example.com/a.js'></script><script>Math.random()</script></body></html>"
    h_errs = validate_html_anim_code(bad_html)
    assert any("external URL" in e for e in h_errs)
    assert any("renderAt" in e for e in h_errs)
    assert any("Math.random" in e for e in h_errs)

    # Local function renderAt inside an IIFE does NOT expose window.renderAt -> must be caught statically
    iife_only_html = "<!DOCTYPE html><html><body><script>(function(){ function renderAt(t){} })();</script></body></html>"
    assert any("renderAt" in e for e in validate_html_anim_code(iife_only_html))

    good_tsx = (
        "import React from 'react';\n"
        "import { AbsoluteFill, useCurrentFrame } from 'remotion';\n"
        "export default function Scene() { const f = useCurrentFrame(); return <AbsoluteFill>{f}</AbsoluteFill>; }\n"
    )
    assert validate_remotion_tsx_code(good_tsx) == []

    bad_tsx = "export const X = () => Math.random();"
    t_errs = validate_remotion_tsx_code(bad_tsx)
    assert any("export default" in e for e in t_errs)
    assert any("remotion" in e for e in t_errs)
    assert any("Math.random" in e for e in t_errs)

    bad_font_html = (
        "<!DOCTYPE html><html><body style=\"font-family:'PingFang SC'\">"
        "<script>window.renderAt = function(t){};</script></body></html>"
    )
    assert any("proprietary font" in e.lower() for e in validate_html_anim_code(bad_font_html))

    bad_font_tsx = (
        "import React from 'react';\n"
        "import { AbsoluteFill, useCurrentFrame } from 'remotion';\n"
        "export default function Scene() { const f = useCurrentFrame(); return <AbsoluteFill style={{fontFamily:'Microsoft YaHei'}}>{f}</AbsoluteFill>; }\n"
    )
    assert any("proprietary font" in e.lower() for e in validate_remotion_tsx_code(bad_font_tsx))


def test_curriculum_anti_fragmentation_gate() -> None:
    master = KnowledgeMaster(
        project_id="frag_test",
        total_count=6,
        knowledge_points=[
            KnowledgePoint(
                knowledge_id=f"KP-CH001-{i:03d}",
                name=f"KP {i}",
                chapter_id="CH-001",
                description="desc",
                importance=Importance.CORE,
                source=KnowledgeSource(pdf_pages=[(i % 5) + 1]),
            )
            for i in range(1, 7)
        ],
    )
    over_chopped_plan = CurriculumPlan(
        course_id="C-FRAG",
        course_title="Fragmented",
        source_book="Book",
        modules=[
            CurriculumModule(
                module_id="MOD-001",
                module_title="M1",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CCH-001",
                        chapter_title="C1",
                        lessons=[
                            LessonPlanItem(
                                lesson_id=f"L{i:03d}",
                                lesson_title=f"Micro Lesson {i}",
                                duration_minutes=6,
                                knowledge_points=[f"KP-CH001-{i:03d}"],
                            )
                            for i in range(1, 7)
                        ],
                    )
                ],
            )
        ],
    )
    _, errs = compute_and_validate_curriculum(master, KnowledgeDependencyGraph(), over_chopped_plan)
    assert any("over-fragmented" in e for e in errs)


def test_max_curriculum_lessons_and_source_section_normalization() -> None:
    from doc2lecture.engine.gates import max_curriculum_lessons_for_kps
    from doc2lecture.schemas.stage1 import ChapterInfo, ChapterKnowledge
    from doc2lecture.stages.stage1_curriculum import (
        _format_rich_batch_kps,
        _normalize_chapter_knowledge,
        _normalize_source_section,
    )

    assert max_curriculum_lessons_for_kps(0) == 0
    assert max_curriculum_lessons_for_kps(5) == 3
    assert max_curriculum_lessons_for_kps(6) == 4
    assert max_curriculum_lessons_for_kps(14) == 8
    assert max_curriculum_lessons_for_kps(33) == 19
    assert max_curriculum_lessons_for_kps(36) == 20

    assert _normalize_source_section("1.1 现代 Agent = LLM + 上下文 + 工具（图1-1）") == "1.1 现代 Agent = LLM + 上下文 + 工具"
    assert (
        _normalize_source_section("1.1.5 ReAct 循环（实验1-2 ★、实验1-3 ★、图1-5、接口补充：自由格式工具调用）")
        == "1.1.5 ReAct 循环"
    )
    assert _normalize_source_section("1.2.4 编排模式（1.2.4.1 工作流模式、1.2.4.2 自主Agent）") == "1.2.4 编排模式"
    assert _normalize_source_section("7.2 评估指标：成功的定义（续：重复运行统计）") == "7.2 评估指标：成功的定义"
    assert (
        _normalize_source_section("8.5 SFT（监督微调）（实验8-6 语音SFT、实验8-7 多语言思考）")
        == "8.5 SFT（监督微调）"
    )
    assert _normalize_source_section("3.1 检索增强生成 (RAG)") == "3.1 检索增强生成 (RAG)"
    assert _normalize_source_section("5.1 Coding Agent（章首与 5.1.1）") == "5.1 Coding Agent"

    ch = ChapterInfo(chapter_id="CH-001", title="Agent 入门", start_pdf_page=1, end_pdf_page=20)
    ck = ChapterKnowledge(
        chapter_id="CH-001",
        chapter_title="Agent 入门",
        start_pdf_page=1,
        end_pdf_page=20,
        knowledge_points=[
            KnowledgePoint(
                knowledge_id="KP-CH001-001",
                name="三要素",
                chapter_id="CH-001",
                description="desc",
                importance=Importance.CORE,
                source=KnowledgeSource(pdf_pages=[1], source_section="1.1 现代 Agent（图1-1）"),
            ),
            KnowledgePoint(
                knowledge_id="KP-CH001-002",
                name="消融实验",
                chapter_id="CH-001",
                description="desc2",
                importance=Importance.CORE,
                source=KnowledgeSource(pdf_pages=[2], source_section="1.1 现代 Agent（实验1-1 ★★）"),
            ),
        ],
    )
    _normalize_chapter_knowledge(ck, ch)
    assert ck.knowledge_points[0].source.source_section == "1.1 现代 Agent"
    assert ck.knowledge_points[1].source.source_section == "1.1 现代 Agent"
    rich_json = _format_rich_batch_kps(ck.knowledge_points)
    assert "图1-1" not in rich_json and "实验1-1" not in rich_json


def test_multi_source_pdf_and_plain_text_parser_and_cli_init(tmp_path) -> None:
    import pymupdf
    from typer.testing import CliRunner
    from doc2lecture.cli import app
    from doc2lecture.compilers.pdf_parser import format_pages_slice, parse_source_documents
    from doc2lecture.engine.state import ProjectStatus

    pdf1 = tmp_path / "book_a.pdf"
    doc = pymupdf.open()
    for idx in range(1, 5):
        p = doc.new_page()
        p.insert_text((72, 72), f"Book A Page {idx}: ReAct reasoning loop.")
    doc.set_toc([[1, "Book A Ch1", 1], [2, "Book A Sec 1.2", 2]])
    doc.save(str(pdf1))
    doc.close()

    md_file = tmp_path / "notes.md"
    md_file.write_text(
        "# 补充笔记：工具调用\n\n这里解释 tool_call_id 配对机制。\n\n## 常见边界陷阱\n\n注意最大轮数终止条件。\n",
        encoding="utf-8",
    )

    txt_file = tmp_path / "extra.txt"
    txt_file.write_text("纯文本补充材料：生产环境需要限制单次工具调用超时时间与重试次数。", encoding="utf-8")

    # Direct parser test across 3 mixed files
    merged = parse_source_documents([pdf1, md_file, txt_file])
    assert len(merged.source_files) == 3
    assert merged.total_pages == 4 + 2 + 1
    assert merged.pages[0].source_file == "book_a.pdf"
    assert merged.pages[4].source_file == "notes.md"
    assert merged.pages[6].source_file == "extra.txt"
    assert any(t.title == "补充笔记：工具调用" and t.pdf_page == 5 for t in merged.toc)
    formatted = format_pages_slice(merged, 5, 7)
    assert "notes.md" in formatted and "extra.txt" in formatted

    # CLI multi-source init with per-PDF slice syntax `book_a.pdf:2-3` + md + txt
    projects_root = tmp_path / "projects"
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "init",
            "multi_demo",
            "-s",
            f"{pdf1}:2-3",
            "-s",
            str(md_file),
            "-s",
            str(txt_file),
            "--projects-root",
            str(projects_root),
        ],
    )
    assert res.exit_code == 0, res.output
    st = ProjectStatus.load(projects_root / "multi_demo")
    assert len(st.source_files) == 3
    assert len(st.resolved_source_paths(projects_root / "multi_demo")) == 3


def test_normalize_chapter_knowledge_repairs_duplicate_ids_and_missing_pages() -> None:
    from doc2lecture.engine.gates import validate_chapter_knowledge
    from doc2lecture.schemas.stage1 import ChapterInfo, ChapterKnowledge
    from doc2lecture.stages.stage1_curriculum import (
        _format_compact_kp_digest,
        _normalize_chapter_knowledge,
    )

    ch = ChapterInfo(chapter_id="CH-010", title="多 Agent 协作", start_pdf_page=290, end_pdf_page=321)
    ck = ChapterKnowledge(
        chapter_id="CH-010",
        chapter_title="多 Agent 协作",
        start_pdf_page=290,
        end_pdf_page=321,
        knowledge_points=[
            KnowledgePoint(
                knowledge_id="KP-CH010-044",
                name="监督者模式",
                chapter_id="CH-010",
                description="由 Supervisor Agent 分发任务给子 Agent",
                importance=Importance.CORE,
                source=KnowledgeSource(pdf_pages=[300]),
            ),
            # Exact LLM duplicate ID (different content, missing pdf_pages)
            KnowledgePoint(
                knowledge_id="KP-CH010-044",
                name="去中心化协商模式",
                chapter_id="CH-010",
                description="多个对等 Agent 通过共享黑板协商分工",
                importance=Importance.CORE,
                source=KnowledgeSource(pdf_pages=[]),
            ),
            # Exact content duplicate should be dropped
            KnowledgePoint(
                knowledge_id="KP-CH010-045",
                name="监督者模式",
                chapter_id="CH-010",
                description="由 Supervisor Agent 分发任务给子 Agent",
                importance=Importance.CORE,
                source=KnowledgeSource(pdf_pages=[300]),
            ),
        ],
    )

    dropped, renamed = _normalize_chapter_knowledge(ck, ch)
    assert dropped == 1
    assert renamed == 1
    assert len(ck.knowledge_points) == 2
    assert len({kp.knowledge_id for kp in ck.knowledge_points}) == 2
    assert ck.knowledge_points[1].source.pdf_pages == [290]
    assert validate_chapter_knowledge(ck) == []

    master = KnowledgeMaster(project_id="p", total_count=2, knowledge_points=ck.knowledge_points)
    digest = _format_compact_kp_digest(master)
    assert "监督者模式" in digest and "去中心化协商模式" in digest


def test_subtitle_clauses_never_merge_across_sentences_or_truncate_ascii() -> None:
    from doc2lecture.compilers.timeline_compiler import split_into_subtitle_clauses

    text = "我们可以把它分成五步。第一步，提议者写出第一版。第二步，执行或者渲染这个产物。"
    clauses = split_into_subtitle_clauses(text, max_chars=26)
    assert clauses == [
        "我们可以把它分成五步",
        "第一步，提议者写出第一版",
        "第二步，执行或者渲染这个产物",
    ]

    ascii_tail = "这套基准叫做 Conversational Memory。另一句是 embedding the refund policy in the context。"
    ascii_clauses = split_into_subtitle_clauses(ascii_tail, max_chars=24)
    joined = " ".join(ascii_clauses)
    assert "Conversational Memory" in joined
    assert "in the context" in joined


def test_align_paragraph_subtitles_survives_markup_and_numeric_mismatch() -> None:
    from doc2lecture.compilers.timeline_compiler import align_paragraph_subtitles

    narration = "防御从结构入手。代码可用 <external_content source='webpage'> 包裹网页。最后检查工具权限。"
    para = AudioParagraphItem(paragraph_id="P-001", narration=narration, start_ms=10000, end_ms=22000, duration_ms=12000)
    # Simulate ASR omitting the XML tag while keeping accurate timestamps before and after
    words = [
        WordAlignment(word="防御", start_ms=10000, end_ms=10800, aligned=True),
        WordAlignment(word="从", start_ms=10800, end_ms=11000, aligned=True),
        WordAlignment(word="结构", start_ms=11000, end_ms=11800, aligned=True),
        WordAlignment(word="入手", start_ms=11800, end_ms=12600, aligned=True),
        WordAlignment(word="代码", start_ms=13200, end_ms=14000, aligned=True),
        WordAlignment(word="可用", start_ms=14000, end_ms=14600, aligned=True),
        WordAlignment(word="外部", start_ms=14800, end_ms=15500, aligned=True),
        WordAlignment(word="包裹", start_ms=16500, end_ms=17200, aligned=True),
        WordAlignment(word="网页", start_ms=17200, end_ms=18000, aligned=True),
        WordAlignment(word="最后", start_ms=18800, end_ms=19500, aligned=True),
        WordAlignment(word="检查", start_ms=19500, end_ms=20200, aligned=True),
        WordAlignment(word="工具", start_ms=20200, end_ms=21000, aligned=True),
        WordAlignment(word="权限", start_ms=21000, end_ms=22000, aligned=True),
    ]
    spans = align_paragraph_subtitles(
        para, narration, ParagraphAlignment(paragraph_id="P-001", alignment_status="FULL", words=words), max_chars_per_line=26
    )
    assert len(spans) >= 3
    # Final sentence ("最后检查工具权限") MUST anchor accurately to 18800ms despite the unmatched XML tag
    assert spans[-1][2] == "最后检查工具权限"
    assert abs(spans[-1][0] - 18800) <= 100
    assert spans[-1][1] == 22000


def test_split_long_paragraph_aligns_boundaries_to_real_sentence_pauses() -> None:
    from doc2lecture.compilers.timeline_compiler import _clean_token
    from doc2lecture.schemas.stage2 import LessonScript, ScriptParagraph
    from doc2lecture.stages.stage3_audio_storyboard import build_deterministic_scene_slots

    # Heavy English in sentence 1 (many chars, few words) vs Chinese in sentence 2 (1 char = 1 word)
    # The old char-ratio * len(words) splitter cut right through sentence 1 or sentence 2.
    s1 = "Responses API uses function_call_output with Playwright and OpenTelemetry."
    s2 = "第一步先读取当前上下文并检查工具参数。"
    s3 = "第二步执行动作并把结果写回历史记录。"
    narration = s1 + s2 + s3

    script = LessonScript(
        lesson_id="L001",
        title="Test Split",
        paragraphs=[
            ScriptParagraph(
                paragraph_id="P-001",
                segment_title="Long",
                related_knowledge_ids=["KP-CH001-001"],
                narration=narration,
                teaching_purpose="test",
                visual_hint="整段三步流程总览",
            )
        ],
    )
    audio = AudioManifest(
        lesson_id="L001",
        total_duration_ms=42000,
        paragraphs=[
            AudioParagraphItem(
                paragraph_id="P-001",
                narration=narration,
                start_ms=0,
                end_ms=42000,
                duration_ms=42000,
                gap_after_ms=0,
            )
        ],
    )
    # Sentence 1 actually spans [0..14000], Sentence 2 spans [15000..28000], Sentence 3 spans [29000..42000]
    words: list[WordAlignment] = []
    eng_tokens = ["Responses", "API", "uses", "function_call_output", "with", "Playwright", "and", "OpenTelemetry"]
    for i, tok in enumerate(eng_tokens):
        words.append(WordAlignment(word=tok, start_ms=i * 1700, end_ms=(i + 1) * 1700 - 100, aligned=True))
    for i, ch in enumerate("第一步先读取当前上下文并检查工具参数"):
        words.append(WordAlignment(word=ch, start_ms=15000 + i * 700, end_ms=15000 + (i + 1) * 700, aligned=True))
    for i, ch in enumerate("第二步执行动作并把结果写回历史记录"):
        words.append(WordAlignment(word=ch, start_ms=29000 + i * 750, end_ms=29000 + (i + 1) * 750, aligned=True))

    slots = build_deterministic_scene_slots(
        script=script,
        audio_manifest=audio,
        alignments={"P-001": ParagraphAlignment(paragraph_id="P-001", alignment_status="FULL", words=words)},
        max_scene_seconds=24.0,
    )
    assert len(slots) == 2
    assert slots[0].audio_start_ms == 0
    assert slots[-1].audio_end_ms == 42000
    assert slots[0].audio_end_ms == slots[1].audio_start_ms
    # Each slot's narration must match its speech_beats 100% with zero boundary bleed
    for idx, sl in enumerate(slots, start=1):
        assert _clean_token(sl.narration) == _clean_token("".join(b.text for b in sl.speech_beats))
        assert f"第 {idx}/{len(slots)} 镜" in sl.visual_hint
    # First beat of slot 2 starts right near t=0 of slot 2, not dragged early
    assert slots[1].speech_beats[0].start_s <= 1.0


def test_deterministic_card_lexical_sync_and_position_guard() -> None:
    from doc2lecture.compilers.visual_templates import (
        _extract_beat_starts,
        is_deterministic_card_eligible,
    )
    from doc2lecture.schemas.stage3 import AssetSpec

    mid_summary = AssetSpec(
        asset_id="ASSET-012",
        scene_ids=["SCENE-012"],
        asset_type="html_anim",
        visual_type="summary_card",
        title="中段小结",
        description="中段要点回顾",
        duration_ms=15000,
    )
    # Without scene context (legacy 1-arg call) -> True; with mid-lesson scene context -> False
    assert is_deterministic_card_eligible(mid_summary) is True
    assert is_deterministic_card_eligible(mid_summary, scene_index=11, total_scenes=20) is False
    assert is_deterministic_card_eligible(mid_summary, scene_index=19, total_scenes=20) is True

    # Lexical beat matching syncs each card to the cue where its topic is actually spoken
    cues = (
        "- 语音 [0.00s ~ 4.00s]（建议视觉提前触发 t=0.00s）：「我们先看 RAG 检索流程」\n"
        "- 语音 [4.50s ~ 10.00s]（建议视觉提前触发 t=4.35s）：「接着看上下文组装细节」\n"
        "- 语音 [11.00s ~ 18.00s]（建议视觉提前触发 t=10.85s）：「最后看工具权限校验」\n"
    )
    starts = _extract_beat_starts(cues, 3, 20.0, items=["RAG 检索", "上下文组装", "工具权限"])
    assert starts == [0.0, 4.35, 10.85]


def test_validate_animation_timing_sync_catches_bad_duration_and_frozen_triggers() -> None:
    from doc2lecture.engine.gates import validate_animation_timing_sync

    cues = (
        "- 语音 [0.00s ~ 5.00s]（建议视觉提前触发 t=0.00s）：「第一段」\n"
        "- 语音 [15.00s ~ 24.00s]（建议视觉提前触发 t=14.85s）：「后半段核心内容」\n"
    )
    good_html = (
        "<!DOCTYPE html><html><body><div id='a'></div>"
        "<script>(function(){var D=25.0;window.renderAt=function(t){D2L.reveal(a,t,0.0);D2L.reveal(b,t,14.85);};})();</script>"
        "</body></html>"
    )
    assert validate_animation_timing_sync(good_html, lang="html", duration_s=25.0, timing_cues=cues) == []

    bad_early_html = (
        "<!DOCTYPE html><html><body><div id='a'></div>"
        "<script>(function(){var D=25.0;window.renderAt=function(t){D2L.reveal(a,t,0.2);D2L.reveal(b,t,1.2);};})();</script>"
        "</body></html>"
    )
    early_errs = validate_animation_timing_sync(bad_early_html, lang="html", duration_s=25.0, timing_cues=cues)
    assert any("finish too early" in e for e in early_errs)

    bad_d_and_overflow_html = (
        "<!DOCTYPE html><html><body><div id='a'></div>"
        "<script>(function(){var D=10.0;window.renderAt=function(t){D2L.reveal(a,t,0.2);D2L.reveal(b,t,42.0);};})();</script>"
        "</body></html>"
    )
    ov_errs = validate_animation_timing_sync(bad_d_and_overflow_html, lang="html", duration_s=25.0, timing_cues=cues)
    assert any("declared total duration" in e for e in ov_errs)
    assert any("exceed scene duration" in e for e in ov_errs)


def test_stage4_spec_hash_and_legacy_duration_cache_invalidation(tmp_path: Path) -> None:
    from doc2lecture.schemas.stage3 import AssetSpec
    from doc2lecture.stages.stage4_production import (
        _compact_json,
        _compute_asset_spec_hash,
        _is_asset_cached_on_disk,
        _write_asset_spec_hash,
    )

    assets_dir = tmp_path / "assets"
    frames_dir = assets_dir / "ASSET-001_frames"
    frames_dir.mkdir(parents=True)
    (assets_dir / "ASSET-001_preview.png").write_bytes(b"PNG")
    # Pre-populate frames for a 12s @ 30fps scene (360 frames)
    (frames_dir / "frame_00001.png").write_bytes(b"PNG")
    (frames_dir / "frame_00360.png").write_bytes(b"PNG")

    asset = AssetSpec(
        asset_id="ASSET-001",
        scene_ids=["SCENE-001"],
        asset_type="html_anim",
        visual_type="concept_diagram",
        title="旧版标题",
        description="旧版画面",
        duration_ms=12000,
    )
    # 1. Legacy HTML without sidecar whose var D=36.0 diverges from 12.15s MUST invalidate cache
    stale_html = "<!DOCTYPE html><html><body><div id='a'></div><script>var D=36.0;window.renderAt=function(t){};</script></body></html>"
    (assets_dir / "ASSET-001.html").write_text(stale_html, encoding="utf-8")
    assert _is_asset_cached_on_disk(asset, assets_dir, fps=30) is False

    # 2. Matching D + matching spec sidecar hits cache; updated narration/description invalidates cache
    fresh_html = "<!DOCTYPE html><html><body><div id='a'></div><script>var D=12.15;window.renderAt=function(t){};</script></body></html>"
    (assets_dir / "ASSET-001.html").write_text(fresh_html, encoding="utf-8")
    h1 = _compute_asset_spec_hash(_compact_json(asset.model_dump(exclude_none=True)), "cue-v1")
    _write_asset_spec_hash(assets_dir, "ASSET-001", h1)
    assert _is_asset_cached_on_disk(asset, assets_dir, fps=30, expected_spec_hash=h1) is True

    h2 = _compute_asset_spec_hash(_compact_json(asset.model_dump(exclude_none=True)), "cue-v2-changed")
    assert _is_asset_cached_on_disk(asset, assets_dir, fps=30, expected_spec_hash=h2) is False


def test_d2l_v2_runtime_and_remotion_kit_gates_and_staging(tmp_path: Path) -> None:
    from doc2lecture.engine.gates import (
        validate_animation_timing_sync,
        validate_html_anim_code,
        validate_remotion_tsx_code,
    )
    from doc2lecture.gateways.media_gateway import _stage_d2l_remotion_kit
    from visual_render.stage_runtime import inject_d2l_stage_runtime

    # 1. Stage runtime v2 injects Anti-Slideshow CSS (.d2l-ambient, .d2l-cam) & JS primitives
    raw_v2 = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'></head><body>"
        "<div class='d2l-stage'><div class='d2l-dots' id='d'></div><div class='d2l-ambient'></div>"
        "<div class='d2l-main'><div class='d2l-cam' id='c'><div class='d2l-card' id='a'>Card</div></div></div></div>"
        "<script>(function(){var D=24.0;window.renderAt=function(t){"
        "D2L.backdrop(d,t);D2L.camera(c,t,[{t:0,target:'#a',scale:1.04}],{duration:D});"
        "D2L.revealSpring(a,t,0.2);D2L.spotlight(a,t,14.5,22.0,{anyActive:true});"
        "};window.renderAt(0);})();</script></body></html>"
    )
    injected = inject_d2l_stage_runtime(raw_v2)
    for token in (".d2l-ambient", ".d2l-cam", "revealSpring", "spotlight", "drawPath", "pulseAlong", "backdrop", "camera"):
        assert token in injected
    assert validate_html_anim_code(injected) == []
    cues = "[t=0.2s] intro\n[t=14.5s] mid\n[t=22.0s] end"
    assert validate_animation_timing_sync(injected, lang="html", duration_s=24.0, timing_cues=cues) == []

    # 2. Parameterized ./d2l-kit TSX scene passes static + timing gates without raw useCurrentFrame boilerplate
    kit_tsx = (
        "import React from 'react';\n"
        "import { CycleFlowCard } from './d2l-kit';\n"
        "export default function Scene() {\n"
        "  return <CycleFlowCard title='闭环' nodes={[\n"
        "    { title: 'A', desc: 'step1', icon: 'search', tone: 'blue', enterSec: 0.2, highlight: [1.0, 12.0] },\n"
        "    { title: 'B', desc: 'step2', icon: 'play', tone: 'green', enterSec: 0.5, highlight: [14.5, 22.0] },\n"
        "  ]} conclusion={{ text: '完成', startSec: 21.0 }} />;\n"
        "}\n"
    )
    assert validate_remotion_tsx_code(kit_tsx) == []
    assert validate_animation_timing_sync(kit_tsx, lang="tsx", duration_s=24.0, timing_cues=cues) == []

    # Still blocks forbidden URLs, Math.random(), proprietary fonts, CSS transition, disallowed imports, and Math.sin jitter
    bad_kit_tsx = kit_tsx.replace("闭环", "https://evil.example/x.png") + "\n// Microsoft YaHei Math.random()"
    bad_errs = validate_remotion_tsx_code(bad_kit_tsx)
    assert any("external URL" in e for e in bad_errs)
    assert any("proprietary font" in e.lower() for e in bad_errs)
    assert any("Math.random" in e for e in bad_errs)

    bad_motion_tsx = (
        "import React from 'react';\n"
        "import { Box } from 'lucide-react';\n"
        "import { useCurrentFrame } from 'remotion';\n"
        "export default function Scene() {\n"
        "  const frame = useCurrentFrame();\n"
        "  const breatheS = 1 + 0.05 * Math.sin(frame / 16);\n"
        "  return <div style={{ transition: 'all 0.3s', transform: `scale(${breatheS})` }} />;\n"
        "}\n"
    )
    bad_motion_errs = validate_remotion_tsx_code(bad_motion_tsx)
    assert any("disallowed module" in e.lower() for e in bad_motion_errs)
    assert any("transition" in e.lower() for e in bad_motion_errs)
    assert any("math.sin" in e.lower() for e in bad_motion_errs)

    # Interactive d2l-kit cards + frame * fps timing cues pass both static and timing sync gates
    seq_tsx = (
        "import React from 'react';\n"
        "import { SequenceSwimlaneCard } from './d2l-kit';\n"
        "export default function Scene() {\n"
        "  return <SequenceSwimlaneCard title='协议' actors={[\n"
        "    { id: 'a', label: 'LLM', icon: 'brain', tone: 'blue' },\n"
        "    { id: 'b', label: 'Tool', icon: 'wrench', tone: 'green' },\n"
        "  ]} messages={[\n"
        "    { fromIndex: 0, toIndex: 1, label: '调用', startSec: 0.4 },\n"
        "    { fromIndex: 1, toIndex: 0, label: '返回', startSec: 15.2, dashed: true },\n"
        "  ]} />;\n"
        "}\n"
    )
    assert validate_remotion_tsx_code(seq_tsx) == []
    assert validate_animation_timing_sync(seq_tsx, lang="tsx", duration_s=24.0, timing_cues=cues) == []

    # 3. _stage_d2l_remotion_kit copies clean offline Remotion kit (core + cards + interactive_cards)
    _stage_d2l_remotion_kit(tmp_path)
    kit_dir = tmp_path / "d2l-kit"
    assert (kit_dir / "index.ts").is_file()
    assert (kit_dir / "core.tsx").is_file()
    assert (kit_dir / "cards.tsx").is_file()
    assert (kit_dir / "interactive_cards.tsx").is_file()
    for f in (kit_dir / "core.tsx", kit_dir / "cards.tsx", kit_dir / "interactive_cards.tsx"):
        txt = f.read_text(encoding="utf-8")
        assert "Math.random(" not in txt
        assert "Math.sin(" not in txt
        assert "feTurbulence" not in txt
        assert "http://" not in txt and "https://" not in txt
        assert "Microsoft YaHei" not in txt and "PingFang SC" not in txt
    cards_txt = (kit_dir / "cards.tsx").read_text(encoding="utf-8")
    assert "breathe(" not in cards_txt
    assert "autoCam" not in cards_txt
    core_txt = (kit_dir / "core.tsx").read_text(encoding="utf-8")
    assert "backgroundPosition:" not in core_txt
    assert "CameraRig" not in core_txt
    inter_txt = (kit_dir / "interactive_cards.tsx").read_text(encoding="utf-8")
    for card_name in ("SequenceSwimlaneCard", "CodeWalkthroughCard", "LayeredPipelineCard", "MetricChartCard"):
        assert f"export const {card_name}" in inter_txt

    # 4. Outdated inlined stage runtime is detected and hot-upgraded in-place idempotently
    from visual_render.stage_runtime import is_stage_runtime_outdated

    old_html = (
        '<!DOCTYPE html><html><head>'
        '<style id="d2l-stage-runtime-css">.d2l-cam{display:flex;transform-origin:center center;will-change:transform;}</style>'
        '<script id="d2l-stage-runtime-js">(function(){window.D2L={camera:function(){return {tx:3.5};}};})();</script>'
        '</head><body><div class="d2l-stage"><div class="d2l-cam" id="c"></div></div>'
        '<script>window.renderAt=function(t){D2L.camera(c,t,[],{});};</script></body></html>'
    )
    assert is_stage_runtime_outdated(old_html) is True
    upgraded = inject_d2l_stage_runtime(old_html)
    assert is_stage_runtime_outdated(upgraded) is False
    assert "will-change:transform;" not in upgraded
    assert inject_d2l_stage_runtime(upgraded) == upgraded


def test_validate_animation_timing_sync_recognizes_arrays_vars_camera_and_data_attrs() -> None:
    from doc2lecture.compilers.visual_templates import is_deterministic_card_eligible
    from doc2lecture.engine.gates import validate_animation_timing_sync
    from doc2lecture.schemas.stage3 import AssetSpec

    cues = (
        "- 语音 [0.00s ~ 5.00s]（建议视觉提前触发 t=0.00s）：「第一段」\n"
        "- 语音 [18.00s ~ 26.00s]（建议视觉提前触发 t=17.85s）：「后半段」\n"
    )
    # 1. JS array & nested interval schedule (like HI=[...], wins=[[...]])
    array_html = (
        "<!DOCTYPE html><html><body><div id='a'></div><script>(function(){"
        "var D=26.4;var HI=[2.57,4.89,8.17,12.09];var wins=[[0.0,4.81],[17.13,22.57]];"
        "window.renderAt=function(t){D2L.revealSpring(a,t,0.2);D2L.focus(a,t>=wins[1][0]);};"
        "})();</script></body></html>"
    )
    assert validate_animation_timing_sync(array_html, lang="html", duration_s=26.4, timing_cues=cues) == []

    # 2. Named scalar timestamp vars referenced inside renderAt
    var_html = (
        "<!DOCTYPE html><html><body><div id='a'></div><script>(function(){"
        "var D=22.0;var S1=5.05,S2=10.57,S3=16.65;"
        "window.renderAt=function(t){D2L.revealSpring(a,t,0.1);D2L.spotlight(a,t,S2,S3);};"
        "})();</script></body></html>"
    )
    assert validate_animation_timing_sync(var_html, lang="html", duration_s=22.0, timing_cues=cues) == []

    # 3. D2L.camera keyframe timestamps & data-s attributes
    cam_html = (
        "<!DOCTYPE html><html><body><div id='a' data-s='19.5'></div><script>(function(){"
        "var D=26.0;window.renderAt=function(t){D2L.reveal(a,t,0.2);"
        "D2L.camera(cam,t,[{t:0,target:'#a'},{t:18.5,target:'#a',scale:1.02}],{duration:D});};"
        "})();</script></body></html>"
    )
    assert validate_animation_timing_sync(cam_html, lang="html", duration_s=26.0, timing_cues=cues) == []

    # 4. Multi-part closing summary cards (1/2 + 2/2) both hit zero-token template while mid-lesson summary does not
    summary = AssetSpec(
        asset_id="ASSET-032",
        scene_ids=["SCENE-032"],
        asset_type="html_anim",
        visual_type="summary_card",
        title="本课知识地图（1/2）",
        description="知识地图",
        duration_ms=26000,
    )
    assert is_deterministic_card_eligible(summary, scene_index=31, total_scenes=33, trailing_summary_start=31) is True
    assert is_deterministic_card_eligible(summary, scene_index=32, total_scenes=33, trailing_summary_start=31) is True
    assert is_deterministic_card_eligible(summary, scene_index=15, total_scenes=33, trailing_summary_start=31) is False










