"""Tests for LLM streaming consumption, fallbacks, idle timeout, and Stage 1 A3 stabilization."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openai import APIError, BadRequestError
from pydantic import BaseModel

from doc2lecture.config import AppConfig, LLMConfig
from doc2lecture.engine.state import ProjectStatus, StepRecord, TaskStatus
from doc2lecture.gateways.llm_client import (
    OpenAICompatClient,
    StructuredOutputError,
    is_fatal_auth_error,
    is_provider_invalid_json_error,
    is_quota_or_rate_limit_error,
    is_transient_llm_error,
)
from doc2lecture.schemas.common import AuditReport, AuditVerdict, Difficulty, Importance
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
    ParsedBook,
    ParsedPage,
    TeachingRequirements,
)
from doc2lecture.stages.stage1_curriculum import (
    _ArchitectBundle,
    _build_baseline_kp_dependency_graph,
    _format_rich_batch_kps,
    _split_kps_along_section_boundary,
    run_stage1_curriculum,
)


class _SimpleReply(BaseModel):
    answer: str


class _FakeAsyncStream:
    def __init__(self, chunks: list[Any], *, delay_per_chunk: float = 0.0) -> None:
        self._chunks = chunks
        self._delay = delay_per_chunk
        self.closed = False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for ch in self._chunks:
            if self._delay > 0:
                await asyncio.sleep(self._delay)
            yield ch

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_llm_client_streaming_consumes_chunks_reasoning_and_usage(tmp_path: Path, monkeypatch) -> None:
    for k in list(monkeypatch._undo_stack) if False else ():
        pass
    monkeypatch.delenv("D2L_LLM_MODEL_VISUAL_CODER", raising=False)
    monkeypatch.delenv("D2L_LLM_REASONING_EFFORT_VISUAL_CODER", raising=False)
    monkeypatch.delenv("D2L_VISUAL_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("D2L_VISUAL_LLM_API_KEY", raising=False)

    cfg = LLMConfig(
        base_url="https://api.stream-test.example/v1",
        api_key="sk-stream",
        default_model="stream-model",
        reasoning_effort="none",
        stream=True,
    )
    client = OpenAICompatClient(cfg)
    seen_kwargs: list[dict[str, Any]] = []

    async def _fake_create(**kwargs: Any) -> Any:
        seen_kwargs.append(dict(kwargs))
        chunks = [
            # Reasoning-only chunk (should not leak into content)
            SimpleNamespace(
                model="stream-model-2026",
                choices=[SimpleNamespace(delta=SimpleNamespace(content=None, reasoning_content="thinking..."), finish_reason=None)],
                usage=None,
            ),
            SimpleNamespace(
                model="stream-model-2026",
                choices=[SimpleNamespace(delta=SimpleNamespace(content='{"answer": '), finish_reason=None)],
                usage=None,
            ),
            SimpleNamespace(
                model="stream-model-2026",
                choices=[SimpleNamespace(delta=SimpleNamespace(content='"streamed_ok"}'), finish_reason="stop")],
                usage=None,
            ),
            # Final usage-only chunk per OpenAI stream_options={include_usage: true}
            SimpleNamespace(
                model="stream-model-2026",
                choices=[],
                usage=SimpleNamespace(
                    prompt_tokens=320,
                    completion_tokens=45,
                    total_tokens=365,
                    completion_tokens_details=SimpleNamespace(reasoning_tokens=15),
                ),
            ),
        ]
        return _FakeAsyncStream(chunks)

    monkeypatch.setattr(client._client.chat.completions, "create", _fake_create)
    res = await client.complete_structured("script_writer", "sys", "usr", _SimpleReply)
    assert res.answer == "streamed_ok"
    assert seen_kwargs[0]["stream"] is True
    assert seen_kwargs[0]["stream_options"] == {"include_usage": True}


@pytest.mark.asyncio
async def test_llm_client_stream_options_and_stream_400_fallback(monkeypatch) -> None:
    cfg = LLMConfig(
        base_url="https://api.legacy-proxy.example/v1",
        api_key="sk-legacy",
        default_model="legacy-model",
        reasoning_effort="auto",
        stream=True,
    )
    client = OpenAICompatClient(cfg)
    calls: list[dict[str, Any]] = []

    async def _fake_create(**kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        req = httpx.Request("POST", "https://api.legacy-proxy.example/v1/chat/completions")
        if "stream_options" in kwargs:
            raise BadRequestError("Unknown parameter: stream_options", response=httpx.Response(400, request=req), body={})
        if kwargs.get("stream"):
            raise BadRequestError("Parameter stream is not supported", response=httpx.Response(400, request=req), body={})
        return SimpleNamespace(
            model="legacy-model",
            choices=[SimpleNamespace(message=SimpleNamespace(content="<svg>ok</svg>"), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )

    monkeypatch.setattr(client._client.chat.completions, "create", _fake_create)
    out1 = await client.complete_code("script_writer", "sys", "usr", expected_tag="svg")
    out2 = await client.complete_code("script_writer", "sys", "usr", expected_tag="svg")
    assert out1 == "<svg>ok</svg>" and out2 == "<svg>ok</svg>"
    # Call 1 (stream+stream_options) -> 400 -> Call 2 (stream only) -> 400 -> Call 3 (non-stream) -> OK -> Call 4 (cached non-stream) -> OK
    assert len(calls) == 4
    assert "stream" not in calls[3]
    assert "stream_options" not in calls[3]


@pytest.mark.asyncio
async def test_llm_client_truncated_structured_raises_structured_output_error(monkeypatch) -> None:
    cfg = LLMConfig(
        base_url="https://api.trunc.example/v1",
        api_key="sk-trunc",
        default_model="small-out-model",
        reasoning_effort="auto",
        max_retries=1,
        stream=True,
    )
    client = OpenAICompatClient(cfg)

    async def _fake_create(**kwargs: Any) -> Any:
        return _FakeAsyncStream(
            [
                SimpleNamespace(
                    model="small-out-model",
                    choices=[SimpleNamespace(delta=SimpleNamespace(content='{"answer": "cut off'), finish_reason="length")],
                    usage=None,
                )
            ]
        )

    monkeypatch.setattr(client._client.chat.completions, "create", _fake_create)
    with pytest.raises(StructuredOutputError) as exc_info:
        await client.complete_structured("curriculum_architect", "sys", "usr", _SimpleReply)
    assert exc_info.value.truncated is True


def _make_kp(ch_id: str, idx: int, sec: str, prereqs: list[str] | None = None) -> KnowledgePoint:
    return KnowledgePoint(
        knowledge_id=f"KP-{ch_id.replace('-', '')}-{idx:03d}",
        name=f"知识点 {ch_id}-{idx}",
        chapter_id=ch_id,
        description="这是一段用于验证瘦身和自动二分的知识点详细描述。" * 8,
        importance=Importance.CORE,
        difficulty=Difficulty.MEDIUM,
        knowledge_type="mechanism",
        prerequisites=list(prereqs or []),
        source=KnowledgeSource(
            pdf_pages=[idx],
            source_section=sec,
            evidence="HUGE_EVIDENCE_SHOULD_NOT_BLOAT_A3 " * 40,
        ),
        teaching_requirements=TeachingRequirements(
            recommended_duration=4,
            examples=["HUGE_EXAMPLE_SHOULD_NOT_BLOAT_A3 " * 20],
            must_explain=["核心因果 1", "核心步骤 2"],
        ),
    )


def test_a3_input_slimming_baseline_dag_and_section_split() -> None:
    kps = [
        _make_kp("CH-001", 1, "1.1 架构基础"),
        _make_kp("CH-001", 2, "1.1 架构基础", prereqs=["KP-CH001-001"]),
        _make_kp("CH-001", 3, "1.2 检索机制", prereqs=["KP-CH001-002"]),
        _make_kp("CH-001", 4, "1.2 检索机制", prereqs=["KP-CH001-003"]),
        _make_kp("CH-001", 5, "1.3 评估体系", prereqs=["KP-CH001-004"]),
        _make_kp("CH-001", 6, "1.3 评估体系", prereqs=["KP-CH001-005"]),
    ]

    # Input slimming removes evidence, examples, and pdf_pages
    slim_json = _format_rich_batch_kps(kps)
    assert "HUGE_EVIDENCE_SHOULD_NOT_BLOAT_A3" not in slim_json
    assert "HUGE_EXAMPLE_SHOULD_NOT_BLOAT_A3" not in slim_json
    assert '"pdf_pages"' not in slim_json
    assert '"must"' in slim_json and '"sec"' in slim_json

    # Baseline DAG auto-seeds from A2 prereqs and prevents cycles
    kps_with_cycle = list(kps)
    kps_with_cycle[0] = kps_with_cycle[0].model_copy(update={"prerequisites": ["KP-CH001-006"]})
    valid_ids = {kp.knowledge_id for kp in kps_with_cycle}
    dep = _build_baseline_kp_dependency_graph(kps_with_cycle, valid_ids)
    edge_pairs = {(e.from_kp_id, e.to_kp_id) for e in dep.edges}
    assert ("KP-CH001-001", "KP-CH001-002") in edge_pairs
    assert ("KP-CH001-005", "KP-CH001-006") in edge_pairs
    # Cycle-inducing edge must be skipped cleanly
    assert len(edge_pairs) == 5

    # Section-boundary split chooses boundary between 1.1/1.2 or 1.2/1.3 (never splits inside a section)
    left, right = _split_kps_along_section_boundary(kps)
    assert left[-1].source.source_section != right[0].source.source_section


@pytest.mark.asyncio
async def test_stage1_a3_adaptive_bisection_continuity_and_batch_checkpoint(tmp_path: Path) -> None:
    pdir = tmp_path / "proj_bisect"
    (pdir / "source").mkdir(parents=True)
    s1_dir = pdir / "stage1_curriculum"
    ch_dir = s1_dir / "chapters"
    ch_dir.mkdir(parents=True)

    # Seed A0 parsed_pages, A1 book_structure, and A2 chapter knowledge (2 chapters x 6 KPs = 12 KPs)
    demo_src = pdir / "source" / "demo.pdf"
    demo_src.write_bytes(b"%PDF-1.4\n%fake\n")
    pages = [ParsedPage(pdf_page=i, char_count=200, text=f"Page {i} content") for i in range(1, 13)]
    parsed = ParsedBook(source_filename="demo.pdf", total_pages=12, pages=pages)
    (pdir / "source" / "parsed_pages.json").write_text(parsed.model_dump_json(), encoding="utf-8")

    ch1 = ChapterInfo(chapter_id="CH-001", title="核心基础", start_pdf_page=1, end_pdf_page=6)
    ch2 = ChapterInfo(chapter_id="CH-002", title="工程实战", start_pdf_page=7, end_pdf_page=12)
    book_struct = BookStructure(book_title="Agent 工程指南", core_thread="从原理到实战", total_pages=12, chapters=[ch1, ch2])
    (s1_dir / "book_structure.json").write_text(book_struct.model_dump_json(), encoding="utf-8")

    ch1_kps = [
        _make_kp("CH-001", 1, "1.1 导论"),
        _make_kp("CH-001", 2, "1.1 导论", prereqs=["KP-CH001-001"]),
        _make_kp("CH-001", 3, "1.2 记忆", prereqs=["KP-CH001-002"]),
        _make_kp("CH-001", 4, "1.2 记忆", prereqs=["KP-CH001-003"]),
        _make_kp("CH-001", 5, "1.3 工具", prereqs=["KP-CH001-004"]),
        _make_kp("CH-001", 6, "1.3 工具", prereqs=["KP-CH001-005"]),
    ]
    ch2_kps = [
        _make_kp("CH-002", 1, "2.1 调度", prereqs=["KP-CH001-006"]),
        _make_kp("CH-002", 2, "2.1 调度", prereqs=["KP-CH002-001"]),
        _make_kp("CH-002", 3, "2.2 评测", prereqs=["KP-CH002-002"]),
        _make_kp("CH-002", 4, "2.2 评测", prereqs=["KP-CH002-003"]),
        _make_kp("CH-002", 5, "2.3 生产", prereqs=["KP-CH002-004"]),
        _make_kp("CH-002", 6, "2.3 生产", prereqs=["KP-CH002-005"]),
    ]
    ck1 = ChapterKnowledge(chapter_id="CH-001", chapter_title=ch1.title, start_pdf_page=1, end_pdf_page=6, knowledge_points=ch1_kps)
    ck2 = ChapterKnowledge(chapter_id="CH-002", chapter_title=ch2.title, start_pdf_page=7, end_pdf_page=12, knowledge_points=ch2_kps)
    (ch_dir / "CH-001_knowledge.json").write_text(ck1.model_dump_json(), encoding="utf-8")
    (ch_dir / "CH-002_knowledge.json").write_text(ck2.model_dump_json(), encoding="utf-8")

    # Pre-mark A1 and A2 done via matching hashes using run_stage1_curriculum with a fake LLM that only handles A3/A4
    from doc2lecture.engine.state import compute_inputs_hash
    from doc2lecture.stages.stage1_curriculum import _chapter_content_sig

    parsed_path = pdir / "source" / "parsed_pages.json"
    a0_hash = compute_inputs_hash([demo_src])
    a1_hash = compute_inputs_hash([parsed_path])
    status = ProjectStatus(
        project_id="proj_bisect",
        source_pdf="source/demo.pdf",
        steps={
            "A0_parse_pdf": StepRecord(
                task_id="A0_parse_pdf",
                status=TaskStatus.SUCCESS,
                input_hash=a0_hash,
                output_files=[str(parsed_path)],
            ),
            "A1_book_structure": StepRecord(
                task_id="A1_book_structure",
                status=TaskStatus.SUCCESS,
                input_hash=a1_hash,
                output_files=[str(s1_dir / "book_structure.json")],
            ),
            "A2_CH-001": StepRecord(
                task_id="A2_CH-001",
                status=TaskStatus.SUCCESS,
                input_hash=_chapter_content_sig(parsed, ch1),
                output_files=[str(ch_dir / "CH-001_knowledge.json")],
            ),
            "A2_CH-002": StepRecord(
                task_id="A2_CH-002",
                status=TaskStatus.SUCCESS,
                input_hash=_chapter_content_sig(parsed, ch2),
                output_files=[str(ch_dir / "CH-002_knowledge.json")],
            ),
        },
    )
    status.save(pdir)

    arch_prompts: list[str] = []

    class _BisectMockLLM:
        async def complete_structured(self, role, system_prompt, user_prompt, response_model, **kwargs):
            if role == "book_analyst":
                if "CH-001" in user_prompt:
                    return ck1
                if "CH-002" in user_prompt:
                    return ck2
                return book_struct
            if role == "curriculum_architect":
                arch_prompts.append(user_prompt)
                # Extract KP JSON list from prompt
                marker = "本批待排课知识点详情"
                after = user_prompt.split(marker, 1)[1]
                start = after.index("[")
                end = after.index("\n\n排课硬要求")
                kp_items = json.loads(after[start:end])

                # Simulate model choking / truncating whenever a single A3 call has > 4 KPs!
                if len(kp_items) > 4:
                    raise StructuredOutputError("output truncated at finish_reason=length", truncated=True)

                # Plan 2 KPs per lesson cleanly, with EMPTY dependency_graph (relying on A2 auto-seeded baseline!)
                lessons: list[LessonPlanItem] = []
                for idx in range(0, len(kp_items), 2):
                    grp = kp_items[idx : idx + 2]
                    lessons.append(
                        LessonPlanItem(
                            lesson_id=f"L{idx // 2 + 1:03d}",
                            lesson_title=f"专题：{' & '.join(g['name'] for g in grp)}",
                            duration_minutes=8 + (idx % 3) * 2,
                            knowledge_points=[g["id"] for g in grp],
                            learning_objectives=["掌握核心机制"],
                            teaching_sequence=["原理拆解", "案例走查"],
                            visualization_requirements=["结构流向图"],
                        )
                    )
                return _ArchitectBundle(
                    dependency_graph=KnowledgeDependencyGraph(edges=[]),
                    curriculum_plan=CurriculumPlan(
                        course_id="COURSE-BISECT",
                        course_title="Agent 工程指南",
                        source_book="demo.pdf",
                        modules=[
                            CurriculumModule(
                                module_id="M01",
                                module_title=f"模块 {kp_items[0]['ch']}",
                                chapters=[
                                    CurriculumChapter(
                                        chapter_id=kp_items[0]["ch"],
                                        chapter_title="章",
                                        lessons=lessons,
                                    )
                                ],
                            )
                        ],
                    ),
                )
            if role == "curriculum_auditor":
                return AuditReport(
                    stage="stage1_curriculum",
                    target_id="proj_bisect",
                    round_index=1,
                    verdict=AuditVerdict.PASS,
                    summary="全部通过",
                    issues=[],
                )
            raise AssertionError(f"Unexpected role {role}")

        async def complete_code(self, *args, **kwargs):
            raise NotImplementedError

        async def complete_vision_structured(self, *args, **kwargs):
            raise NotImplementedError

    cfg = AppConfig()
    cfg.pipeline.stage1_hierarchical_kp_threshold = 6
    cfg.pipeline.stage1_batch_target_kps = 6  # Produces 2 batches of 6 KPs -> each triggers bisection into 2x3 KPs!

    events: list[str] = []
    plan, cov, audit = await run_stage1_curriculum(pdir, cfg, _BisectMockLLM(), on_progress=events.append)

    assert audit.is_passed
    assert cov.core.coverage_rate == 1.0
    assert cov.dag_is_acyclic is True
    assert len(plan.iter_lessons()) == 6
    # Verify A2 baseline prerequisites were auto-seeded into knowledge_dependency.json even though LLM returned empty edges!
    dep_saved = KnowledgeDependencyGraph.model_validate_json((s1_dir / "knowledge_dependency.json").read_text(encoding="utf-8"))
    assert len(dep_saved.edges) == 11
    # Verify auto-bisection happened and cross-batch lesson continuity passed prior lesson titles to later batches!
    assert any("自动拆分" in ev for ev in events)
    assert any("M01/L001 《专题：" in p for p in arch_prompts[2:])
    # Verify disk checkpoint cache files were created
    cache_files = list((s1_dir / "a3_batch_cache").glob("batch_*.json"))
    assert len(cache_files) == 2

    # Simulate resuming A3 after deleting final plan (clearing step status) -> must reuse disk cache with 0 architect LLM calls!
    arch_prompts.clear()
    st_reload = ProjectStatus.load(pdir)
    st_reload.steps.pop("A3_curriculum_and_audit", None)
    st_reload.save(pdir)
    plan2, cov2, _ = await run_stage1_curriculum(pdir, cfg, _BisectMockLLM())
    assert len(plan2.iter_lessons()) == 6
    assert cov2.core.coverage_rate == 1.0
    assert arch_prompts == []  # 100% reused from disk batch checkpoint cache!


class _StreamRaiseAfterChunks:
    """Fake AsyncStream that yields partial chunks then raises an SSE APIError."""

    def __init__(self, chunks: list[Any], exc: BaseException) -> None:
        self._chunks = chunks
        self._exc = exc

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for ch in self._chunks:
            yield ch
        raise self._exc

    async def close(self) -> None:
        return None


class _DetailedReply(BaseModel):
    answer: str
    items: list[str]


@pytest.mark.asyncio
async def test_llm_client_local_zero_token_json_repair_and_truncation_guard(monkeypatch) -> None:
    cfg = LLMConfig(
        base_url="https://api.repair.example/v1",
        api_key="sk-repair",
        default_model="weak-model",
        reasoning_effort="none",
        max_retries=1,
        stream=True,
    )
    client = OpenAICompatClient(cfg)
    calls = 0

    async def _fake_create_malformed_completed(**kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        # Completed response with unescaped inner double quotes + trailing comma
        bad_json = '{"answer": "使用 "ReAct" 框架", "items": ["第一点", "第二点",]}'
        return _FakeAsyncStream(
            [
                SimpleNamespace(
                    model="weak-model",
                    choices=[SimpleNamespace(delta=SimpleNamespace(content=bad_json), finish_reason="stop")],
                    usage=None,
                )
            ]
        )

    monkeypatch.setattr(client._client.chat.completions, "create", _fake_create_malformed_completed)
    res = await client.complete_structured("curriculum_architect", "sys", "usr", _DetailedReply)
    assert calls == 1  # Repaired locally with 0 extra LLM calls!
    assert "ReAct" in res.answer
    assert res.items == ["第一点", "第二点"]

    # Control char inside string (stdlib strict=False fast-path)
    calls = 0

    async def _fake_create_control_char(**kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raw = '{"answer": "第一行\n第二行", "items": ["ok"]}'
        return _FakeAsyncStream(
            [
                SimpleNamespace(
                    model="weak-model",
                    choices=[SimpleNamespace(delta=SimpleNamespace(content=raw), finish_reason="stop")],
                    usage=None,
                )
            ]
        )

    monkeypatch.setattr(client._client.chat.completions, "create", _fake_create_control_char)
    res2 = await client.complete_structured("curriculum_architect", "sys", "usr", _DetailedReply)
    assert calls == 1
    assert res2.answer == "第一行\n第二行"

    # Guard: missing finish_reason + unclosed JSON must NOT be silently closed by json-repair!
    async def _fake_create_unclosed_no_fr(**kwargs: Any) -> Any:
        return _FakeAsyncStream(
            [
                SimpleNamespace(
                    model="weak-model",
                    choices=[SimpleNamespace(delta=SimpleNamespace(content='{"answer": "ok", "items": ["part1"'), finish_reason=None)],
                    usage=None,
                )
            ]
        )

    monkeypatch.setattr(client._client.chat.completions, "create", _fake_create_unclosed_no_fr)
    with pytest.raises(StructuredOutputError):
        await client.complete_structured("curriculum_architect", "sys", "usr", _DetailedReply)


@pytest.mark.asyncio
async def test_llm_client_sse_invalid_json_api_error_fallback_and_classification(monkeypatch) -> None:
    req = httpx.Request("POST", "https://api.gateway.example/v1/chat/completions")
    sse_json_err = APIError(
        message="model did not return valid JSON: Expecting ',' delimiter: line 1 column 10330 (char 10329)",
        request=req,
        body={"message": "model did not return valid JSON: Expecting ',' delimiter: line 1 column 10330 (char 10329)"},
    )
    assert is_provider_invalid_json_error(sse_json_err) is True
    assert is_transient_llm_error(sse_json_err) is False
    assert is_quota_or_rate_limit_error(sse_json_err) is False
    assert is_fatal_auth_error(sse_json_err) is False

    # Stream-level quota / auth / transient APIError classification
    assert is_quota_or_rate_limit_error(
        APIError(message="Rate limit exceeded", request=req, body={"code": "rate_limit_exceeded", "status": 429})
    ) is True
    assert is_fatal_auth_error(
        APIError(message="Invalid API key", request=req, body={"code": "invalid_api_key", "status": 401})
    ) is True
    assert is_transient_llm_error(
        APIError(message="Upstream overloaded", request=req, body={"type": "overloaded_error", "status": 503})
    ) is True
    # Parameter-unsupported 400 is NOT classified as per-output invalid JSON
    assert is_provider_invalid_json_error(
        BadRequestError("response_format json_object is not supported", response=httpx.Response(400, request=req), body={})
    ) is False

    cfg = LLMConfig(
        base_url="https://api.gateway.example/v1",
        api_key="sk-gw",
        default_model="weak-model",
        reasoning_effort="none",
        max_retries=2,
        structured_mode="auto",
        stream=True,
    )
    client = OpenAICompatClient(cfg)
    seen_kwargs: list[dict[str, Any]] = []

    async def _fake_create(**kwargs: Any) -> Any:
        seen_kwargs.append(dict(kwargs))
        if len(seen_kwargs) == 1:
            # Attempt 1: server streams partial text then aborts with SSE APIError (must discard partial text, never repair it!)
            return _StreamRaiseAfterChunks(
                [
                    SimpleNamespace(
                        model="weak-model",
                        choices=[SimpleNamespace(delta=SimpleNamespace(content='{"answer": "halfway_only"'), finish_reason=None)],
                        usage=None,
                    )
                ],
                sse_json_err,
            )
        if len(seen_kwargs) == 2:
            # Attempt 2 (prompt-only retry): model completes normally with minor syntax glitch -> local 0-token repair rescues it!
            return _FakeAsyncStream(
                [
                    SimpleNamespace(
                        model="weak-model",
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(content='{"answer": "完整修复 "ReAct" 回答",}'),
                                finish_reason="stop",
                            )
                        ],
                        usage=None,
                    )
                ]
            )
        # Subsequent fresh call should still send response_format={"type": "json_object"}
        return _FakeAsyncStream(
            [
                SimpleNamespace(
                    model="weak-model",
                    choices=[SimpleNamespace(delta=SimpleNamespace(content='{"answer": "fresh_ok"}'), finish_reason="stop")],
                    usage=None,
                )
            ]
        )

    monkeypatch.setattr(client._client.chat.completions, "create", _fake_create)
    res1 = await client.complete_structured("curriculum_architect", "sys", "usr", _SimpleReply)
    assert "ReAct" in res1.answer
    assert seen_kwargs[0].get("response_format") == {"type": "json_object"}
    assert "response_format" not in seen_kwargs[1]
    assert [m["role"] for m in seen_kwargs[1]["messages"]] == ["system", "user"]

    res2 = await client.complete_structured("curriculum_architect", "sys", "usr", _SimpleReply)
    assert res2.answer == "fresh_ok"
    assert seen_kwargs[2].get("response_format") == {"type": "json_object"}


@pytest.mark.asyncio
async def test_llm_client_sse_invalid_json_exhausted_raises_structured_output_error(monkeypatch) -> None:
    req = httpx.Request("POST", "https://api.strict-gw.example/v1/chat/completions")
    sse_json_err = APIError(
        message="model did not return valid JSON: Expecting ',' delimiter: line 1 column 10330 (char 10329)",
        request=req,
        body={"message": "model did not return valid JSON: Expecting ',' delimiter: line 1 column 10330 (char 10329)"},
    )
    cfg = LLMConfig(
        base_url="https://api.strict-gw.example/v1",
        api_key="sk-gw",
        default_model="weak-model",
        reasoning_effort="none",
        max_retries=1,
        structured_mode="auto",
        stream=True,
    )
    client = OpenAICompatClient(cfg)
    attempts = 0

    async def _always_fail(**kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        return _StreamRaiseAfterChunks([], sse_json_err)

    monkeypatch.setattr(client._client.chat.completions, "create", _always_fail)
    with pytest.raises(StructuredOutputError) as exc_info:
        await client.complete_structured("curriculum_architect", "sys", "usr", _SimpleReply)
    assert attempts == 2
    assert "provider rejected invalid JSON" in str(exc_info.value)


@pytest.mark.asyncio
async def test_stage1_a3_sse_invalid_json_bisects_and_learns_safe_slice_ceiling(tmp_path: Path) -> None:
    pdir = tmp_path / "proj_sse_bisect"
    (pdir / "source").mkdir(parents=True)
    s1_dir = pdir / "stage1_curriculum"
    ch_dir = s1_dir / "chapters"
    ch_dir.mkdir(parents=True)

    demo_src = pdir / "source" / "demo.pdf"
    demo_src.write_bytes(b"%PDF-1.4\n%fake\n")
    pages = [ParsedPage(pdf_page=i, char_count=200, text=f"Page {i} content") for i in range(1, 13)]
    parsed = ParsedBook(source_filename="demo.pdf", total_pages=12, pages=pages)
    (pdir / "source" / "parsed_pages.json").write_text(parsed.model_dump_json(), encoding="utf-8")

    ch1 = ChapterInfo(chapter_id="CH-001", title="核心基础", start_pdf_page=1, end_pdf_page=6)
    ch2 = ChapterInfo(chapter_id="CH-002", title="工程实战", start_pdf_page=7, end_pdf_page=12)
    book_struct = BookStructure(book_title="Agent 工程指南", core_thread="从原理到实战", total_pages=12, chapters=[ch1, ch2])
    (s1_dir / "book_structure.json").write_text(book_struct.model_dump_json(), encoding="utf-8")

    ch1_kps = [
        _make_kp("CH-001", 1, "1.1 导论"),
        _make_kp("CH-001", 2, "1.1 导论", prereqs=["KP-CH001-001"]),
        _make_kp("CH-001", 3, "1.2 记忆", prereqs=["KP-CH001-002"]),
        _make_kp("CH-001", 4, "1.2 记忆", prereqs=["KP-CH001-003"]),
        _make_kp("CH-001", 5, "1.3 工具", prereqs=["KP-CH001-004"]),
        _make_kp("CH-001", 6, "1.3 工具", prereqs=["KP-CH001-005"]),
    ]
    ch2_kps = [
        _make_kp("CH-002", 1, "2.1 调度", prereqs=["KP-CH001-006"]),
        _make_kp("CH-002", 2, "2.1 调度", prereqs=["KP-CH002-001"]),
        _make_kp("CH-002", 3, "2.2 评测", prereqs=["KP-CH002-002"]),
        _make_kp("CH-002", 4, "2.2 评测", prereqs=["KP-CH002-003"]),
        _make_kp("CH-002", 5, "2.3 生产", prereqs=["KP-CH002-004"]),
        _make_kp("CH-002", 6, "2.3 生产", prereqs=["KP-CH002-005"]),
    ]
    ck1 = ChapterKnowledge(chapter_id="CH-001", chapter_title=ch1.title, start_pdf_page=1, end_pdf_page=6, knowledge_points=ch1_kps)
    ck2 = ChapterKnowledge(chapter_id="CH-002", chapter_title=ch2.title, start_pdf_page=7, end_pdf_page=12, knowledge_points=ch2_kps)
    (ch_dir / "CH-001_knowledge.json").write_text(ck1.model_dump_json(), encoding="utf-8")
    (ch_dir / "CH-002_knowledge.json").write_text(ck2.model_dump_json(), encoding="utf-8")

    from doc2lecture.engine.state import compute_inputs_hash
    from doc2lecture.stages.stage1_curriculum import _chapter_content_sig

    parsed_path = pdir / "source" / "parsed_pages.json"
    status = ProjectStatus(
        project_id="proj_sse_bisect",
        source_pdf="source/demo.pdf",
        steps={
            "A0_parse_pdf": StepRecord(task_id="A0_parse_pdf", status=TaskStatus.SUCCESS, input_hash=compute_inputs_hash([demo_src]), output_files=[str(parsed_path)]),
            "A1_book_structure": StepRecord(task_id="A1_book_structure", status=TaskStatus.SUCCESS, input_hash=compute_inputs_hash([parsed_path]), output_files=[str(s1_dir / "book_structure.json")]),
            "A2_CH-001": StepRecord(task_id="A2_CH-001", status=TaskStatus.SUCCESS, input_hash=_chapter_content_sig(parsed, ch1), output_files=[str(ch_dir / "CH-001_knowledge.json")]),
            "A2_CH-002": StepRecord(task_id="A2_CH-002", status=TaskStatus.SUCCESS, input_hash=_chapter_content_sig(parsed, ch2), output_files=[str(ch_dir / "CH-002_knowledge.json")]),
        },
    )
    status.save(pdir)

    seen_slice_sizes: list[int] = []
    req = httpx.Request("POST", "https://api.weak.example/v1/chat/completions")

    class _WeakSSELLM:
        async def complete_structured(self, role, system_prompt, user_prompt, response_model, **kwargs):
            if role == "book_analyst":
                if "CH-001" in user_prompt:
                    return ck1
                if "CH-002" in user_prompt:
                    return ck2
                return book_struct
            if role == "curriculum_architect":
                marker = "本批待排课知识点详情"
                after = user_prompt.split(marker, 1)[1]
                kp_items = json.loads(after[after.index("[") : after.index("\n\n排课硬要求")])
                seen_slice_sizes.append(len(kp_items))
                if len(kp_items) > 4:
                    raise APIError(
                        message="model did not return valid JSON: Expecting ',' delimiter: line 1 column 10330 (char 10329)",
                        request=req,
                        body={"message": "model did not return valid JSON: Expecting ',' delimiter: line 1 column 10330 (char 10329)"},
                    )
                lessons = [
                    LessonPlanItem(
                        lesson_id=f"L{idx // 2 + 1:03d}",
                        lesson_title=f"专题：{' & '.join(g['name'] for g in kp_items[idx : idx + 2])}",
                        duration_minutes=10,
                        knowledge_points=[g["id"] for g in kp_items[idx : idx + 2]],
                        learning_objectives=["掌握核心机制"],
                        teaching_sequence=["原理拆解"],
                        visualization_requirements=["结构图"],
                    )
                    for idx in range(0, len(kp_items), 2)
                ]
                return _ArchitectBundle(
                    dependency_graph=KnowledgeDependencyGraph(edges=[]),
                    curriculum_plan=CurriculumPlan(
                        course_id="COURSE-SSE",
                        course_title="Agent 工程指南",
                        source_book="demo.pdf",
                        modules=[
                            CurriculumModule(
                                module_id="M01",
                                module_title=f"模块 {kp_items[0]['ch']}",
                                chapters=[CurriculumChapter(chapter_id=kp_items[0]["ch"], chapter_title="章", lessons=lessons)],
                            )
                        ],
                    ),
                )
            if role == "curriculum_auditor":
                return AuditReport(
                    stage="stage1_curriculum",
                    target_id="proj_sse_bisect",
                    round_index=1,
                    verdict=AuditVerdict.PASS,
                    summary="通过",
                    issues=[],
                )
            raise AssertionError(f"Unexpected role {role}")

        async def complete_code(self, *args, **kwargs):
            raise NotImplementedError

        async def complete_vision_structured(self, *args, **kwargs):
            raise NotImplementedError

    cfg = AppConfig()
    cfg.pipeline.stage1_hierarchical_kp_threshold = 6
    cfg.pipeline.stage1_batch_target_kps = 6

    events: list[str] = []
    plan, cov, audit = await run_stage1_curriculum(pdir, cfg, _WeakSSELLM(), on_progress=events.append)
    assert audit.is_passed
    assert cov.core.coverage_rate == 1.0
    assert len(plan.iter_lessons()) == 6
    # Batch 1 failed once at 6 KPs -> bisected to [4, 2] or [3, 3]; Batch 2 proactively pre-split without wasting a 6-KP call!
    assert seen_slice_sizes.count(6) == 1
    assert any("预先将批次" in ev for ev in events)


@pytest.mark.asyncio
async def test_stage1_a3_local_gate_retry_failure_also_bisects(tmp_path: Path) -> None:
    pdir = tmp_path / "proj_gate_retry_bisect"
    (pdir / "source").mkdir(parents=True)
    s1_dir = pdir / "stage1_curriculum"
    ch_dir = s1_dir / "chapters"
    ch_dir.mkdir(parents=True)

    demo_src = pdir / "source" / "demo.pdf"
    demo_src.write_bytes(b"%PDF-1.4\n%fake\n")
    pages = [ParsedPage(pdf_page=i, char_count=200, text=f"Page {i} content") for i in range(1, 7)]
    parsed = ParsedBook(source_filename="demo.pdf", total_pages=6, pages=pages)
    (pdir / "source" / "parsed_pages.json").write_text(parsed.model_dump_json(), encoding="utf-8")

    ch1 = ChapterInfo(chapter_id="CH-001", title="核心基础", start_pdf_page=1, end_pdf_page=6)
    book_struct = BookStructure(book_title="Agent 工程指南", core_thread="从原理到实战", total_pages=6, chapters=[ch1])
    (s1_dir / "book_structure.json").write_text(book_struct.model_dump_json(), encoding="utf-8")

    ch1_kps = [
        _make_kp("CH-001", 1, "1.1 导论"),
        _make_kp("CH-001", 2, "1.1 导论", prereqs=["KP-CH001-001"]),
        _make_kp("CH-001", 3, "1.2 记忆", prereqs=["KP-CH001-002"]),
        _make_kp("CH-001", 4, "1.2 记忆", prereqs=["KP-CH001-003"]),
        _make_kp("CH-001", 5, "1.3 工具", prereqs=["KP-CH001-004"]),
        _make_kp("CH-001", 6, "1.3 工具", prereqs=["KP-CH001-005"]),
    ]
    ck1 = ChapterKnowledge(chapter_id="CH-001", chapter_title=ch1.title, start_pdf_page=1, end_pdf_page=6, knowledge_points=ch1_kps)
    (ch_dir / "CH-001_knowledge.json").write_text(ck1.model_dump_json(), encoding="utf-8")

    from doc2lecture.engine.state import compute_inputs_hash
    from doc2lecture.stages.stage1_curriculum import _chapter_content_sig

    parsed_path = pdir / "source" / "parsed_pages.json"
    status = ProjectStatus(
        project_id="proj_gate_retry_bisect",
        source_pdf="source/demo.pdf",
        steps={
            "A0_parse_pdf": StepRecord(task_id="A0_parse_pdf", status=TaskStatus.SUCCESS, input_hash=compute_inputs_hash([demo_src]), output_files=[str(parsed_path)]),
            "A1_book_structure": StepRecord(task_id="A1_book_structure", status=TaskStatus.SUCCESS, input_hash=compute_inputs_hash([parsed_path]), output_files=[str(s1_dir / "book_structure.json")]),
            "A2_CH-001": StepRecord(task_id="A2_CH-001", status=TaskStatus.SUCCESS, input_hash=_chapter_content_sig(parsed, ch1), output_files=[str(ch_dir / "CH-001_knowledge.json")]),
        },
    )
    status.save(pdir)

    class _GateRetryChokeLLM:
        async def complete_structured(self, role, system_prompt, user_prompt, response_model, **kwargs):
            if role == "book_analyst":
                return ck1 if "CH-001" in user_prompt else book_struct
            if role == "curriculum_architect":
                marker = "本批待排课知识点详情"
                after = user_prompt.split(marker, 1)[1]
                kp_items = json.loads(after[after.index("[") : after.index("\n\n排课硬要求")])
                if "本批次局部闸门错误" in user_prompt and len(kp_items) >= 6:
                    # Local gate retry chokes with StructuredOutputError -> must bisect!
                    raise StructuredOutputError("provider rejected invalid JSON on local gate retry")
                # First call at 6 KPs intentionally drops the last core KP to trigger local gate retry
                use_items = kp_items[:-1] if len(kp_items) >= 6 else kp_items
                lessons = [
                    LessonPlanItem(
                        lesson_id=f"L{idx // 2 + 1:03d}",
                        lesson_title=f"专题：{' & '.join(g['name'] for g in use_items[idx : idx + 2])}",
                        duration_minutes=10,
                        knowledge_points=[g["id"] for g in use_items[idx : idx + 2]],
                        learning_objectives=["掌握核心机制"],
                        teaching_sequence=["原理拆解"],
                        visualization_requirements=["结构图"],
                    )
                    for idx in range(0, len(use_items), 2)
                ]
                return _ArchitectBundle(
                    dependency_graph=KnowledgeDependencyGraph(edges=[]),
                    curriculum_plan=CurriculumPlan(
                        course_id="COURSE-GATE",
                        course_title="Agent 工程指南",
                        source_book="demo.pdf",
                        modules=[
                            CurriculumModule(
                                module_id="M01",
                                module_title="模块 CH-001",
                                chapters=[CurriculumChapter(chapter_id="CH-001", chapter_title="章", lessons=lessons)],
                            )
                        ],
                    ),
                )
            if role == "curriculum_auditor":
                return AuditReport(
                    stage="stage1_curriculum",
                    target_id="proj_gate_retry_bisect",
                    round_index=1,
                    verdict=AuditVerdict.PASS,
                    summary="通过",
                    issues=[],
                )
            raise AssertionError(f"Unexpected role {role}")

        async def complete_code(self, *args, **kwargs):
            raise NotImplementedError

        async def complete_vision_structured(self, *args, **kwargs):
            raise NotImplementedError

    cfg = AppConfig()
    cfg.pipeline.stage1_hierarchical_kp_threshold = 4
    cfg.pipeline.stage1_batch_target_kps = 6

    events: list[str] = []
    plan, cov, audit = await run_stage1_curriculum(pdir, cfg, _GateRetryChokeLLM(), on_progress=events.append)
    assert audit.is_passed
    assert cov.core.coverage_rate == 1.0
    assert len(plan.iter_lessons()) == 3
    assert any("局部重试触发输出截断/JSON" in ev for ev in events)


@pytest.mark.asyncio
async def test_stage1_a3_prompt_budget_verified_local_retries_and_poisoned_cache_guard(tmp_path: Path) -> None:
    pdir = tmp_path / "proj_gate_verified_retry"
    (pdir / "source").mkdir(parents=True)
    s1_dir = pdir / "stage1_curriculum"
    ch_dir = s1_dir / "chapters"
    ch_dir.mkdir(parents=True)

    demo_src = pdir / "source" / "demo.pdf"
    demo_src.write_bytes(b"%PDF-1.4\n%fake\n")
    pages = [ParsedPage(pdf_page=i, char_count=200, text=f"Page {i} content") for i in range(1, 7)]
    parsed = ParsedBook(source_filename="demo.pdf", total_pages=6, pages=pages)
    (pdir / "source" / "parsed_pages.json").write_text(parsed.model_dump_json(), encoding="utf-8")

    ch1 = ChapterInfo(chapter_id="CH-001", title="核心基础", start_pdf_page=1, end_pdf_page=6)
    book_struct = BookStructure(book_title="Agent 工程指南", core_thread="从原理到实战", total_pages=6, chapters=[ch1])
    (s1_dir / "book_structure.json").write_text(book_struct.model_dump_json(), encoding="utf-8")

    ch1_kps = [
        _make_kp("CH-001", 1, "1.1 导论（图1-1）"),
        _make_kp("CH-001", 2, "1.1 导论（实验1-1 ★）", prereqs=["KP-CH001-001"]),
        _make_kp("CH-001", 3, "1.2 记忆（1.2.1 短期记忆）", prereqs=["KP-CH001-002"]),
        _make_kp("CH-001", 4, "1.2 记忆（1.2.2 长期记忆）", prereqs=["KP-CH001-003"]),
        _make_kp("CH-001", 5, "1.3 工具（图1-3）", prereqs=["KP-CH001-004"]),
        _make_kp("CH-001", 6, "1.3 工具（实验1-2）", prereqs=["KP-CH001-005"]),
    ]
    ck1 = ChapterKnowledge(
        chapter_id="CH-001",
        chapter_title=ch1.title,
        start_pdf_page=1,
        end_pdf_page=6,
        knowledge_points=ch1_kps,
    )
    (ch_dir / "CH-001_knowledge.json").write_text(ck1.model_dump_json(), encoding="utf-8")

    from doc2lecture.engine.state import compute_inputs_hash
    from doc2lecture.stages.stage1_curriculum import _a3_batch_cache_sig, _chapter_content_sig

    parsed_path = pdir / "source" / "parsed_pages.json"
    status = ProjectStatus(
        project_id="proj_gate_verified_retry",
        source_pdf="source/demo.pdf",
        steps={
            "A0_parse_pdf": StepRecord(
                task_id="A0_parse_pdf",
                status=TaskStatus.SUCCESS,
                input_hash=compute_inputs_hash([demo_src]),
                output_files=[str(parsed_path)],
            ),
            "A1_book_structure": StepRecord(
                task_id="A1_book_structure",
                status=TaskStatus.SUCCESS,
                input_hash=compute_inputs_hash([parsed_path]),
                output_files=[str(s1_dir / "book_structure.json")],
            ),
            "A2_extract_CH-001": StepRecord(
                task_id="A2_extract_CH-001",
                status=TaskStatus.SUCCESS,
                input_hash=_chapter_content_sig(parsed, ch1),
                output_files=[str(ch_dir / "CH-001_knowledge.json")],
            ),
        },
    )
    status.save(pdir)

    # Seed a poisoned over-fragmented disk cache file (6 lessons for 6 KPs > max allowed 4)
    cache_dir = s1_dir / "a3_batch_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    b_sig = _a3_batch_cache_sig(ch1_kps, prior_lessons_tail=[], repair_feedback="")
    poisoned_bundle = _ArchitectBundle(
        dependency_graph=KnowledgeDependencyGraph(edges=[]),
        curriculum_plan=CurriculumPlan(
            course_id="COURSE-POISON",
            course_title="Agent 工程指南",
            source_book="demo.pdf",
            modules=[
                CurriculumModule(
                    module_id="M01",
                    module_title="模块 CH-001",
                    chapters=[
                        CurriculumChapter(
                            chapter_id="CH-001",
                            chapter_title="章",
                            lessons=[
                                LessonPlanItem(
                                    lesson_id=f"L{idx:03d}",
                                    lesson_title=f"碎课 {idx}",
                                    duration_minutes=6,
                                    knowledge_points=[kp.knowledge_id],
                                )
                                for idx, kp in enumerate(ch1_kps, start=1)
                            ],
                        )
                    ],
                )
            ],
        ),
    )
    cache_file = cache_dir / f"batch_01_{b_sig}.json"
    cache_file.write_text(poisoned_bundle.model_dump_json(indent=2), encoding="utf-8")

    arch_prompts: list[str] = []

    class _VerifiedRetryLLM:
        async def complete_structured(self, role, system_prompt, user_prompt, response_model, **kwargs):
            if role == "book_analyst":
                return ck1 if "CH-001" in user_prompt else book_struct
            if role == "curriculum_architect":
                arch_prompts.append(user_prompt)
                attempt = len(arch_prompts)
                marker = "本批待排课知识点详情"
                after = user_prompt.split(marker, 1)[1]
                kp_items = json.loads(after[after.index("[") : after.index("\n\n排课硬要求")])

                if attempt == 1:
                    # First pass: 6 single-KP lessons -> fails local gate (max 4)
                    groups = [[g] for g in kp_items]
                elif attempt == 2:
                    # Retry 1: 5 lessons -> STILL fails local gate (5 > 4), proving re-validation works!
                    groups = [kp_items[0:2], [kp_items[2]], [kp_items[3]], [kp_items[4]], [kp_items[5]]]
                else:
                    # Retry 2: 3 cohesive 2-KP lessons -> passes local gate!
                    groups = [kp_items[0:2], kp_items[2:4], kp_items[4:6]]

                lessons = [
                    LessonPlanItem(
                        lesson_id=f"L{idx:03d}",
                        lesson_title=f"专题：{' & '.join(g['name'] for g in grp)}",
                        duration_minutes=8 + (idx % 3) * 2,
                        knowledge_points=[g["id"] for g in grp],
                        learning_objectives=["掌握核心机制"],
                        teaching_sequence=["原理拆解"],
                        visualization_requirements=["结构图"],
                    )
                    for idx, grp in enumerate(groups, start=1)
                ]
                return _ArchitectBundle(
                    dependency_graph=KnowledgeDependencyGraph(edges=[]),
                    curriculum_plan=CurriculumPlan(
                        course_id="COURSE-RETRY",
                        course_title="Agent 工程指南",
                        source_book="demo.pdf",
                        modules=[
                            CurriculumModule(
                                module_id="M01",
                                module_title="模块 CH-001",
                                chapters=[CurriculumChapter(chapter_id="CH-001", chapter_title="章", lessons=lessons)],
                            )
                        ],
                    ),
                )
            if role == "curriculum_auditor":
                return AuditReport(
                    stage="stage1_curriculum",
                    target_id="proj_gate_verified_retry",
                    round_index=1,
                    verdict=AuditVerdict.PASS,
                    summary="通过",
                    issues=[],
                )
            raise AssertionError(f"Unexpected role {role}")

        async def complete_code(self, *args, **kwargs):
            raise NotImplementedError

        async def complete_vision_structured(self, *args, **kwargs):
            raise NotImplementedError

    cfg = AppConfig()
    cfg.pipeline.stage1_hierarchical_kp_threshold = 4
    cfg.pipeline.stage1_batch_target_kps = 6

    events: list[str] = []
    plan, cov, audit = await run_stage1_curriculum(pdir, cfg, _VerifiedRetryLLM(), on_progress=events.append)

    assert audit.is_passed
    assert cov.core.coverage_rate == 1.0
    assert len(plan.iter_lessons()) == 3
    # Attempt 1 + Retry 1 (still over-fragmented, caught by re-validation) + Retry 2 (passed!)
    assert len(arch_prompts) == 3
    # Verify first prompt explicitly injected the exact hard ceiling (max 4 for 6 KPs) and cleaned `sec`
    assert "严格不得超过 4 节" in arch_prompts[0]
    assert "图1-1" not in arch_prompts[0] and "实验1-1" not in arch_prompts[0] and "1.2.1" not in arch_prompts[0]
    # Verify poisoned disk cache was rejected and overwritten with the validated 3-lesson bundle
    assert any("断点缓存未通过局部闸门" in ev for ev in events)
    assert any("局部重试 1/2" in ev for ev in events)
    assert any("局部重试 2/2" in ev for ev in events)
    assert any("已通过局部闸门" in ev for ev in events)
    reloaded = _ArchitectBundle.model_validate_json(cache_file.read_text(encoding="utf-8"))
    assert len(reloaded.curriculum_plan.iter_lessons()) == 3
