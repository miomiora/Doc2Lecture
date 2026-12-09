"""Regression tests for LLM reasoning effort control, token caps, cost audit, KV prefix caching, and Stage 4 templates."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from openai import BadRequestError
from pydantic import BaseModel

from doc2lecture.compilers.visual_templates import (
    is_deterministic_card_eligible,
    render_deterministic_card_html,
    render_deterministic_card_svg,
)
from doc2lecture.config import AppConfig, LLMConfig
from doc2lecture.engine.gates import validate_html_anim_code, validate_svg_code
from doc2lecture.engine.observability import (
    audit_context,
    estimate_usage_cost_rmb,
    summarize_project_audit,
)
from doc2lecture.gateways.llm_client import OpenAICompatClient, _build_reasoning_kwargs
from doc2lecture.schemas.common import AuditReport, AuditVerdict, Importance
from doc2lecture.schemas.stage1 import (
    CoverageReport,
    CoverageTierStat,
    CurriculumChapter,
    CurriculumModule,
    CurriculumPlan,
    KnowledgeMaster,
    KnowledgePoint,
    KnowledgeSource,
    LessonPlanItem,
    SourceMappingItem,
)
from doc2lecture.schemas.stage3 import AssetSpec, SceneSpec
from doc2lecture.stages.stage1_curriculum import (
    _format_compact_kp_digest,
    build_curriculum_audit_prompt,
    format_curriculum_plan_for_audit,
)
from doc2lecture.stages.stage2_script import _format_lesson_context_prefix
from doc2lecture.stages.stage3_audio_storyboard import _ClauseBeat, _PreSlicedSlot, _serialize_slots_compact
from doc2lecture.stages.stage4_production import _build_lesson_visual_prefix, _produce_single_asset
from visual_render.stage_runtime import inject_d2l_stage_runtime


class _TinySchema(BaseModel):
    ok: bool


def test_per_role_reasoning_effort_max_tokens_and_vendor_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in (
        "D2L_LLM_REASONING_EFFORT",
        "D2L_LLM_REASONING_EFFORT_VISUAL_CODER",
        "D2L_LLM_MAX_TOKENS",
        "D2L_LLM_AUXILIARY_MODEL",
        "D2L_VISUAL_LLM_BASE_URL",
        "D2L_VISUAL_LLM_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)

    # Default LLMConfig: reasoning defaults to "none" (cost-saving), global max_tokens=128K,
    # and non-thinking calls apply runaway repetition guardrails (16K visual_coder / 32K writer / 64K architect)
    cfg = LLMConfig()
    assert cfg.reasoning_effort_for_role("curriculum_architect") == "none"
    assert cfg.reasoning_effort_for_role("visual_coder") == "none"
    assert cfg.reasoning_effort_for_role("script_auditor") == "none"
    assert cfg.reasoning_effort_for_role("book_analyst") == "none"

    assert cfg.max_tokens == 131072
    assert cfg.max_tokens_for_role("visual_coder") == 10240
    assert cfg.max_tokens_for_role("script_auditor") == 16384
    assert cfg.max_tokens_for_role("script_writer") == 32768
    assert cfg.max_tokens_for_role("curriculum_architect") == 65536

    # Thinking modes (low/high/auto) AND MiniMax (adaptive-only) get the full 128K ceiling (zero truncation)
    cfg_think = LLMConfig(reasoning_effort="low")
    assert cfg_think.max_tokens_for_role("visual_coder") == 131072
    assert cfg_think.max_tokens_for_role("script_auditor") == 131072
    assert cfg_think.max_tokens_for_role("curriculum_architect") == 131072

    cfg_mm = LLMConfig(base_url="https://api.minimax.cn/v1", default_model="MiniMax-M3.1-Flash", reasoning_effort="none")
    assert cfg_mm.max_tokens_for_role("visual_coder") == 131072

    # Explicit global or per-role max_tokens overrides are respected
    cfg_capped = LLMConfig(reasoning_effort="low", max_tokens=65536, role_max_tokens={"script_auditor": 8192})
    assert cfg_capped.max_tokens_for_role("visual_coder") == 65536
    assert cfg_capped.max_tokens_for_role("script_auditor") == 8192

    # Explicit global override applies uniformly unless role-overridden
    cfg_mixed = LLMConfig(reasoning_effort="none", role_reasoning_effort={"visual_coder": "low"})
    assert cfg_mixed.reasoning_effort_for_role("script_writer") == "none"
    assert cfg_mixed.reasoning_effort_for_role("curriculum_architect") == "none"
    assert cfg_mixed.reasoning_effort_for_role("visual_coder") == "low"
    assert cfg_mixed.reasoning_effort_for_role("visual_qa") == "low"
    assert cfg_mixed.max_tokens_for_role("visual_coder") == 131072
    assert cfg_mixed.max_tokens_for_role("script_writer") == 32768

    cfg_auto = LLMConfig(reasoning_effort="auto")
    assert cfg_auto.reasoning_effort_for_role("visual_coder") is None

    # Vendor-specific kwargs mapping
    # DeepSeek "none" sends thinking=disabled without conflicting reasoning_effort
    assert _build_reasoning_kwargs("https://api.deepseek.com", "deepseek-flash", "none") == {
        "extra_body": {"thinking": {"type": "disabled"}},
    }
    assert _build_reasoning_kwargs("https://api.deepseek.com", "deepseek-flash", "low") == {
        "reasoning_effort": "low",
        "extra_body": {"thinking": {"type": "enabled"}},
    }
    # DashScope / Qwen disables thinking via enable_thinking=False
    assert _build_reasoning_kwargs("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen3-max", "none") == {
        "extra_body": {"enable_thinking": False},
    }
    # MiniMax M3.1-Flash rejects "none" with HTTP 400 -> auto-clamped to "low"
    assert _build_reasoning_kwargs("https://api.minimax.cn/v1", "MiniMax-M3.1-Flash", "none") == {
        "reasoning_effort": "low"
    }
    assert _build_reasoning_kwargs("https://api.minimax.cn/v1", "MiniMax-M3.1-Flash", "low") == {
        "reasoning_effort": "low"
    }
    assert _build_reasoning_kwargs("https://api.openai.com/v1", "o3-mini", "auto") == {}


def test_deepseek_rmb_cost_estimator_matches_official_rates() -> None:
    # Exact Nov 29 DeepSeek V4 Flash & Pro off-peak verification
    flash_cost = estimate_usage_cost_rmb(
        "deepseek-flash",
        prompt_tokens=391_808 + 465_009,
        cached_tokens=391_808,
        completion_tokens=3_604_000,
    )
    assert flash_cost is not None
    assert abs(flash_cost[0] - 14.8888) < 0.005
    assert abs(flash_cost[1] - flash_cost[0] * 2.0) < 0.005

    pro_cost = estimate_usage_cost_rmb(
        "deepseek-v4-pro",
        prompt_tokens=312_064 + 665_750,
        cached_tokens=312_064,
        completion_tokens=453_845,
    )
    assert pro_cost is not None
    assert abs(pro_cost[0] - 9.1696) < 0.005
    assert estimate_usage_cost_rmb("MiniMax-M3.1-Flash", 1000, 100, 500) is None


@pytest.mark.asyncio
async def test_llm_client_reasoning_tokens_compact_schema_and_400_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for k in (
        "D2L_VISUAL_LLM_BASE_URL",
        "D2L_VISUAL_LLM_API_KEY",
        "D2L_LLM_MODEL_VISUAL_CODER",
        "D2L_LLM_REASONING_EFFORT_VISUAL_CODER",
    ):
        monkeypatch.delenv(k, raising=False)
    # 1. DeepSeek call sends reasoning_effort + extra_body, uses compact JSON schema, and records reasoning_tokens + cost
    ds_cfg = LLMConfig(
        base_url="https://api.deepseek.com",
        api_key="sk-ds-test",
        default_model="deepseek-flash",
        reasoning_effort="low",
        max_tokens=65536,
    )
    client = OpenAICompatClient(ds_cfg)
    seen_kwargs: list[dict[str, Any]] = []

    async def _fake_ds_create(**kwargs: Any) -> Any:
        seen_kwargs.append(dict(kwargs))
        return SimpleNamespace(
            model="deepseek-flash",
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
            usage=SimpleNamespace(
                prompt_tokens=1000,
                completion_tokens=500,
                total_tokens=1500,
                prompt_tokens_details=SimpleNamespace(cached_tokens=800),
                completion_tokens_details=SimpleNamespace(reasoning_tokens=300),
            ),
        )

    monkeypatch.setattr(client._client.chat.completions, "create", _fake_ds_create)

    with audit_context(project_dir=tmp_path, stage="stage2", step_id="B2_script_and_audit", lesson_id="L001") as scope:
        res = await client.complete_structured("script_auditor", "sys", "usr", _TinySchema)

    assert res.ok is True
    assert seen_kwargs[0]["reasoning_effort"] == "low"
    assert seen_kwargs[0]["extra_body"] == {"thinking": {"type": "enabled"}}
    assert seen_kwargs[0]["max_tokens"] == 65536
    # Schema must be compact (no pretty-printed indent=2 newlines inside schema JSON)
    sys_msg = seen_kwargs[0]["messages"][0]["content"]
    assert '\n  "properties"' not in sys_msg

    fp = scope.to_fingerprint()
    assert fp.reasoning_tokens == 300
    assert fp.cached_tokens == 800

    summary = summarize_project_audit(tmp_path)
    assert summary["totals"]["reasoning_tokens"] == 300
    assert summary["totals"]["cache_hit_rate"] == 0.8
    assert summary["totals"]["reasoning_ratio"] == 0.6
    assert summary["totals"]["estimated_cost_rmb_offpeak"] is not None

    # 2. Unsupported custom OpenAI-compat endpoint rejecting reasoning_effort with HTTP 400 falls back cleanly
    compat_cfg = LLMConfig(
        base_url="https://api.custom-compat.example/v1",
        api_key="sk-test",
        default_model="custom-llm",
        reasoning_effort="low",
    )
    compat_client = OpenAICompatClient(compat_cfg)
    compat_calls: list[dict[str, Any]] = []

    async def _fake_compat_create(**kwargs: Any) -> Any:
        compat_calls.append(dict(kwargs))
        if "reasoning_effort" in kwargs:
            req = httpx.Request("POST", "https://api.custom-compat.example/v1/chat/completions")
            resp = httpx.Response(400, request=req)
            raise BadRequestError("Unknown parameter: reasoning_effort", response=resp, body={"error": "unknown"})
        return SimpleNamespace(
            model="custom-llm",
            choices=[SimpleNamespace(message=SimpleNamespace(content="<svg></svg>"))],
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50, total_tokens=150),
        )

    monkeypatch.setattr(compat_client._client.chat.completions, "create", _fake_compat_create)
    out1 = await compat_client.complete_code("visual_coder", "sys", "usr", expected_tag="svg")
    out2 = await compat_client.complete_code("visual_coder", "sys", "usr", expected_tag="svg")
    assert out1 == "<svg></svg>" and out2 == "<svg></svg>"
    # Call 1 tried with reasoning_effort -> 400 -> Call 2 succeeded without it -> Call 3 skipped it immediately!
    assert len(compat_calls) == 3
    assert "reasoning_effort" in compat_calls[0]
    assert "reasoning_effort" not in compat_calls[1]
    assert "reasoning_effort" not in compat_calls[2]


def test_stage1_audit_prompt_static_prefix_order_and_compact_plan() -> None:
    master = KnowledgeMaster(
        project_id="demo",
        total_count=1,
        knowledge_points=[
            KnowledgePoint(
                knowledge_id="KP-CH001-001",
                name="ReAct Loop",
                chapter_id="CH-001",
                description="Thought-Action-Observation",
                importance=Importance.CORE,
                source=KnowledgeSource(pdf_pages=[1, 2]),
            )
        ],
    )
    plan = CurriculumPlan(
        course_id="C1",
        course_title="Agents",
        source_book="Book",
        modules=[
            CurriculumModule(
                module_id="M1",
                module_title="Core",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CCH-001",
                        chapter_title="Ch1",
                        lessons=[
                            LessonPlanItem(
                                lesson_id="L001",
                                lesson_title="Intro",
                                duration_minutes=8,
                                knowledge_points=["KP-CH001-001"],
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
    )
    tier = CoverageTierStat(total=1, mapped=1, coverage_rate=1.0)
    cov = CoverageReport(core=tier, important=tier, supplementary=tier, overall=tier, dag_is_acyclic=True)

    kp_digest = _format_compact_kp_digest(master)
    p1 = build_curriculum_audit_prompt(master, kp_digest, plan, cov, round_idx=1)
    p2 = build_curriculum_audit_prompt(master, kp_digest, plan, cov, round_idx=2)

    # Static KP table MUST appear BEFORE dynamic round_idx & coverage so multi-round audits hit KV prefix cache
    assert p1.index(kp_digest) < p1.index("当前轮次：第 1 轮")
    assert p1.index("当前轮次：第 1 轮") < p1.index("程序实算覆盖率报告")
    prefix_end = p1.index("当前轮次：")
    assert p1[:prefix_end] == p2[:prefix_end]

    # Plan serialized for audit MUST omit backfilled source_mapping & indent whitespace
    plan_audit_str = format_curriculum_plan_for_audit(plan)
    assert "source_mapping" not in plan_audit_str
    assert "\n  " not in plan_audit_str


def test_stage2_context_dedup_and_stage3_compact_slots() -> None:
    from doc2lecture.schemas.stage2 import LessonSpec, MaterialPack, PageExcerpt

    spec = LessonSpec(
        course_id="C1",
        course_title="Agents",
        module_id="M1",
        curriculum_chapter_id="CCH-001",
        lesson_id="L001",
        lesson_title="UNIQUE_LESSON_SPEC_MARKER",
        duration_minutes=8,
        knowledge_points=["KP-CH001-001"],
    )
    mat = MaterialPack(
        lesson_spec=spec,
        target_knowledge=[],
        prerequisite_knowledge=[],
        source_page_excerpts=[PageExcerpt(pdf_page=1, text="RAW_PDF_EXCERPT_TEXT")],
    )
    full_prefix = _format_lesson_context_prefix(spec, mat, include_excerpts=True)
    # lesson_spec must appear ONCE (not duplicated inside material_pack!)
    assert full_prefix.count("UNIQUE_LESSON_SPEC_MARKER") == 1
    assert "RAW_PDF_EXCERPT_TEXT" in full_prefix

    ped_prefix = _format_lesson_context_prefix(spec, mat, include_excerpts=False)
    assert ped_prefix.count("UNIQUE_LESSON_SPEC_MARKER") == 1
    assert "RAW_PDF_EXCERPT_TEXT" not in ped_prefix

    # Stage 3 slots: Pro mode omits duplicated narration when speech_beats are present
    slot = _PreSlicedSlot(
        scene_id="SCENE-001",
        sequence=1,
        paragraph_ids=["P-001"],
        knowledge_ids=["KP-CH001-001"],
        narration="UNIQUE_NARRATION_DUPLICATE_CHECK",
        visual_hint="Diagram",
        audio_start_ms=0,
        audio_end_ms=5000,
        speech_beats=[_ClauseBeat(start_s=0.0, end_s=5.0, text="BEAT_TEXT_ONLY")],
    )
    pro_str = _serialize_slots_compact([slot], pro_mode=True)
    assert "BEAT_TEXT_ONLY" in pro_str
    assert "UNIQUE_NARRATION_DUPLICATE_CHECK" not in pro_str

    fast_str = _serialize_slots_compact([slot], pro_mode=False)
    assert "UNIQUE_NARRATION_DUPLICATE_CHECK" in fast_str
    assert "BEAT_TEXT_ONLY" not in fast_str


@pytest.mark.asyncio
async def test_stage4_deterministic_templates_runtime_injection_prefix_order_and_warmup(tmp_path: Path) -> None:
    style_guide = {
        "style_id": "STYLE-LECTURE-SAGE-01",
        "palette": {
            "background_primary": "#F4F7F4",
            "background_card": "#FFFFFF",
            "background_subtle": "#EBF1EB",
            "background_highlight": "#E8F5E9",
            "border_subtle": "#D5E0D5",
            "border_strong": "#B7C9B7",
            "accent_primary": "#1D6F42",
            "accent_secondary": "#2563EB",
            "accent_success": "#059669",
            "accent_warning": "#D97706",
            "accent_danger": "#DC2626",
            "text_primary": "#1B2A20",
            "text_secondary": "#46594C",
            "text_muted": "#64748B",
        },
        "layout_rules": ["REDUNDANT_RULE_ALREADY_IN_SYSTEM"],
    }

    # 1. Deterministic templates pass static validation for both title_card & summary_card (HTML + SVG)
    for vtype in ("title_card", "summary_card"):
        spec = AssetSpec(
            asset_id=f"ASSET-{vtype}",
            scene_ids=["SCENE-001"],
            asset_type="html_anim",
            visual_type=vtype,  # type: ignore[arg-type]
            title="ReAct 推理行动核心闭环",
            description="通过工具调用和环境反馈持续逼近目标任务",
            on_screen_text=["目标拆解", "工具调用", "观测反馈", "迭代修正"],
            knowledge_ids=["KP-CH001-001"],
            duration_ms=12000,
        )
        assert is_deterministic_card_eligible(spec) is True
        html_doc = render_deterministic_card_html(
            "L001",
            spec,
            timing_cues="- 语音 [0.00s ~ 4.00s]（建议视觉提前触发 t=0.00s）：「先看目标」\n- 语音 [4.00s ~ 8.00s]（建议视觉提前触发 t=3.85s）：「再看工具」",
            style_guide=style_guide,
        )
        assert validate_html_anim_code(html_doc) == []
        assert "#F4F7F4" in html_doc  # respects custom theme palette
        assert "window.D2L" in html_doc

        svg_doc = render_deterministic_card_svg("L001", spec, style_guide=style_guide)
        assert validate_svg_code(svg_doc) == []
        assert "#F4F7F4" in svg_doc

    # 2. Shared runtime injection is automatic, standalone, idempotent, and no-op for legacy HTML
    raw_short_html = (
        "<!DOCTYPE html><html><head><title>x</title></head>"
        "<body><div class='d2l-stage'><div id='a'>hi</div></div>"
        "<script>window.renderAt=function(t){D2L.fade(document.getElementById('a'),t,0);};</script></body></html>"
    )
    injected = inject_d2l_stage_runtime(raw_short_html, style_guide)
    assert 'id="d2l-stage-runtime-css"' in injected
    assert 'id="d2l-stage-runtime-js"' in injected
    assert inject_d2l_stage_runtime(injected, style_guide) == injected
    legacy_html = "<!DOCTYPE html><html><body><div>plain</div><script>window.renderAt=function(t){};</script></body></html>"
    assert inject_d2l_stage_runtime(legacy_html, style_guide) == legacy_html

    # 3. _produce_single_asset uses 0 LLM calls for title_card when templates enabled
    class _ForbiddenLLM:
        def __init__(self) -> None:
            self.calls = 0

        async def complete_code(self, *args: Any, **kwargs: Any) -> str:
            self.calls += 1
            raise AssertionError("LLM should not be called for deterministic title_card template!")

    class _MockFramesMedia:
        async def render_html_frames(self, **kwargs: Any) -> tuple[Path, str]:
            out_dir = kwargs["project_assets_dir"] / f"{kwargs['asset_id']}_frames"
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "frame_00001.png").write_bytes(b"PNG")
            return out_dir, f"assets/{kwargs['asset_id']}_frames/frame_%05d.png"

    title_spec = AssetSpec(
        asset_id="ASSET-001",
        scene_ids=["SCENE-001"],
        asset_type="remotion_motion",
        visual_type="title_card",
        title="课程开场",
        description="介绍本课核心目标",
        on_screen_text=["核心概念", "实战案例"],
        duration_ms=8000,
    )
    llm_zero = _ForbiddenLLM()
    produced = await _produce_single_asset(
        lesson_id="L001",
        asset=title_spec,
        scene=None,
        timing_cues="",
        kp_lookup={},
        style_guide=style_guide,
        project_assets_dir=tmp_path / "assets",
        max_repair_rounds=1,
        fps=30,
        llm=llm_zero,  # type: ignore[arg-type]
        media=_MockFramesMedia(),  # type: ignore[arg-type]
        force=True,
        enable_deterministic_card_templates=True,
    )
    assert produced.render_status == "SUCCESS"
    assert produced.asset_type == "html_anim"
    assert llm_zero.calls == 0

    # 4. Stage 4 LLM prompt puts static lesson prefix BEFORE per-asset spec and drops layout_rules & duplicate narration
    kp_lookup = {
        "KP-001": {"name": "Context Window", "description": "Managing tokens cleanly", "teaching_requirements": {"must_explain": ["KV cache"]}},
    }
    prefix = _build_lesson_visual_prefix(style_guide, kp_lookup)
    assert "REDUNDANT_RULE_ALREADY_IN_SYSTEM" not in prefix
    assert "KP-001" in prefix

    captured_prompts: list[str] = []
    warmup_done = asyncio.Event()

    class _RecordingHtmlLLM:
        async def complete_code(self, role: str, system_prompt: str, user_prompt: str, expected_tag: str | None = None) -> str:
            captured_prompts.append(user_prompt)
            return raw_short_html

    diag_spec = AssetSpec(
        asset_id="ASSET-002",
        scene_ids=["SCENE-002"],
        asset_type="html_anim",
        visual_type="architecture",
        title="架构图",
        description="系统架构",
        duration_ms=6000,
    )
    sc = SceneSpec(
        scene_id="SCENE-002",
        sequence=2,
        narration="DUPLICATE_NARRATION_SHOULD_BE_OMITTED_WHEN_CUES_EXIST",
        audio_start_ms=0,
        audio_end_ms=6000,
        visual_purpose="架构",
        visual_description="架构",
        composition="居中",
    )
    res_diag = await _produce_single_asset(
        lesson_id="L001",
        asset=diag_spec,
        scene=sc,
        timing_cues="- 语音 [0.00s ~ 6.00s]（建议视觉提前触发 t=0.00s）：「精确节拍内容」",
        kp_lookup=kp_lookup,
        style_guide=style_guide,
        project_assets_dir=tmp_path / "assets2",
        max_repair_rounds=1,
        fps=30,
        llm=_RecordingHtmlLLM(),  # type: ignore[arg-type]
        media=_MockFramesMedia(),  # type: ignore[arg-type]
        force=True,
        lesson_visual_prefix=prefix,
        on_first_llm_done=warmup_done.set,
    )
    assert res_diag.render_status == "SUCCESS"
    assert warmup_done.is_set()
    assert len(captured_prompts) == 1
    assert captured_prompts[0].startswith(prefix)
    assert "精确节拍内容" in captured_prompts[0]
    assert "DUPLICATE_NARRATION_SHOULD_BE_OMITTED_WHEN_CUES_EXIST" not in captured_prompts[0]
    # Saved HTML on disk must have standalone D2L runtime auto-injected
    saved_html = (tmp_path / "assets2" / "ASSET-002.html").read_text(encoding="utf-8")
    assert 'id="d2l-stage-runtime-js"' in saved_html

    # 5. Outdated inlined D2L runtime on disk hot-upgrades and re-renders frames with 0 LLM calls
    from visual_render.stage_runtime import is_stage_runtime_outdated

    stale_html = saved_html.replace(
        "return { tx: 0, ty: 0, scale: 1 };",
        "return { tx: 3.5, ty: 2.0, scale: 1.012 };",
        1,
    )
    assert is_stage_runtime_outdated(stale_html) is True
    (tmp_path / "assets2" / "ASSET-002.html").write_text(stale_html, encoding="utf-8")
    (tmp_path / "assets2" / "ASSET-002_preview.png").write_bytes(b"PNG")
    res_upgraded = await _produce_single_asset(
        lesson_id="L001",
        asset=diag_spec,
        scene=sc,
        timing_cues="- 语音 [0.00s ~ 6.00s]（建议视觉提前触发 t=0.00s）：「精确节拍内容」",
        kp_lookup=kp_lookup,
        style_guide=style_guide,
        project_assets_dir=tmp_path / "assets2",
        max_repair_rounds=1,
        fps=30,
        llm=_ForbiddenLLM(),  # type: ignore[arg-type]
        media=_MockFramesMedia(),  # type: ignore[arg-type]
        force=False,
        lesson_visual_prefix=prefix,
    )
    assert res_upgraded.render_status == "SUCCESS"
    refreshed_html = (tmp_path / "assets2" / "ASSET-002.html").read_text(encoding="utf-8")
    assert is_stage_runtime_outdated(refreshed_html) is False
    assert "return { tx: 0, ty: 0, scale: 1 };" in refreshed_html


def test_settings_api_persists_and_propagates_cost_optimization_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import doc2lecture.config as cfg_mod
    import doc2lecture.server.app as server_app_mod
    from doc2lecture.server.app import create_web_app

    fake_repo = tmp_path / "repo"
    (fake_repo / "configs").mkdir(parents=True, exist_ok=True)
    proj_root = fake_repo / "projects"
    proj_dir = proj_root / "course_opt"
    proj_dir.mkdir(parents=True, exist_ok=True)

    base_yaml = {
        "llm": {
            "base_url": "https://api.deepseek.com",
            "api_key_env": "D2L_LLM_API_KEY",
            "default_model": "deepseek-v4-pro",
            "role_models": {"visual_coder": "deepseek-flash"},
        },
        "pipeline": {"storyboard_mode": "pro"},
    }
    (fake_repo / "configs" / "default_config.yaml").write_text(
        yaml.safe_dump(base_yaml, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    (proj_dir / "config.yaml").write_text(
        yaml.safe_dump(base_yaml, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    (fake_repo / ".env").write_text('D2L_LLM_API_KEY="sk-test-1234"\n', encoding="utf-8")

    monkeypatch.setattr(cfg_mod, "get_repo_root", lambda: fake_repo)
    monkeypatch.setattr(server_app_mod, "get_repo_root", lambda: fake_repo)
    monkeypatch.setattr(cfg_mod, "_DOTENV_MANAGED_VALUES", {})
    for k in (
        "D2L_LLM_BASE_URL",
        "D2L_LLM_MODEL",
        "D2L_LLM_MODEL_BOOK_ANALYST",
        "D2L_LLM_MODEL_VISUAL_CODER",
        "D2L_LLM_REASONING_EFFORT",
        "D2L_LLM_REASONING_EFFORT_VISUAL_CODER",
        "D2L_LLM_MAX_TOKENS",
        "D2L_LLM_AUXILIARY_MODEL",
        "D2L_VISUAL_LLM_BASE_URL",
        "D2L_VISUAL_LLM_API_KEY",
    ):
        monkeypatch.setenv(k, "")
        monkeypatch.delenv(k, raising=False)

    app = create_web_app(projects_root=proj_root)
    client = TestClient(app)

    put_res = client.put(
        "/api/settings",
        json={
            "llm_base_url": "https://api.deepseek.com",
            "llm_default_model": "deepseek-v4-pro",
            "llm_auxiliary_model": "deepseek-flash",
            "llm_reasoning_effort": "low",
            "llm_visual_reasoning_effort": "none",
            "llm_max_tokens": 131072,
            "unified_script_audit": True,
            "enable_deterministic_card_templates": True,
            "stage4_cache_warmup": True,
        },
    )
    assert put_res.status_code == 200, put_res.text
    loaded = cfg_mod.load_app_config(project_dir=proj_dir)
    # Only pure-text writing roles use Pro; all structured extraction / audit / storyboard roles use auxiliary_model!
    assert loaded.llm.model_for_role("script_writer") == "deepseek-v4-pro"
    assert loaded.llm.model_for_role("curriculum_architect") == "deepseek-v4-pro"
    assert loaded.llm.model_for_role("book_analyst") == "deepseek-flash"
    assert loaded.llm.model_for_role("curriculum_auditor") == "deepseek-flash"
    assert loaded.llm.model_for_role("script_auditor") == "deepseek-flash"
    assert loaded.llm.model_for_role("storyboard_designer") == "deepseek-flash"
    assert loaded.llm.model_for_role("visual_coder") == "deepseek-flash"
    assert loaded.llm.reasoning_effort_for_role("script_writer") == "low"
    assert loaded.llm.reasoning_effort_for_role("visual_coder") == "none"
    assert loaded.llm.max_tokens == 131072
    assert loaded.llm.max_tokens_for_role("visual_coder") == 10240  # non-thinking runaway guard
    assert loaded.llm.max_tokens_for_role("script_writer") == 131072  # thinking ("low") gets full 128K
    assert loaded.pipeline.unified_script_audit is True
    assert loaded.pipeline.enable_deterministic_card_templates is True
    assert loaded.pipeline.stage4_cache_warmup is True


@pytest.mark.asyncio
async def test_llm_client_auto_discovers_provider_max_tokens_ceiling_per_thinking_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """128K max_tokens auto-steps down cleanly when a provider enforces 8K (non-thinking) or 64K (thinking)."""
    import httpx
    from openai import BadRequestError

    for k in (
        "D2L_LLM_REASONING_EFFORT",
        "D2L_LLM_REASONING_EFFORT_VISUAL_CODER",
        "D2L_LLM_MAX_TOKENS",
        "D2L_LLM_AUXILIARY_MODEL",
        "D2L_VISUAL_LLM_BASE_URL",
        "D2L_VISUAL_LLM_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)

    live_cfg = [
        LLMConfig(
            base_url="https://api.deepseek.com",
            api_key="sk-ds-test",
            default_model="deepseek-flash",
            reasoning_effort="none",
            max_tokens=131072,
        )
    ]
    client = OpenAICompatClient(live_cfg[0], config_loader=lambda: live_cfg[0])
    seen: list[tuple[int, dict[str, Any]]] = []

    async def _fake_create(**kwargs: Any) -> Any:
        mt = int(kwargs["max_tokens"])
        eb = dict(kwargs.get("extra_body") or {})
        seen.append((mt, eb))
        thinking_type = (eb.get("thinking") or {}).get("type")
        if thinking_type == "disabled" and mt > 8192:
            req = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
            resp = httpx.Response(400, request=req)
            raise BadRequestError(
                "Invalid max_tokens value, the valid range of max_tokens is [1, 8192]",
                response=resp,
                body={},
            )
        if thinking_type == "enabled" and mt > 65536:
            req = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
            resp = httpx.Response(400, request=req)
            raise BadRequestError("max_tokens too large", response=resp, body={})
        return SimpleNamespace(
            model="deepseek-flash",
            choices=[SimpleNamespace(message=SimpleNamespace(content="<svg>ok</svg>"))],
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50, total_tokens=150),
        )

    monkeypatch.setattr(client._client.chat.completions, "create", _fake_create)

    # 1. Non-thinking mode: starts at 10240 guardrail -> parses [1, 8192] -> succeeds at 8192 -> cached at 8192!
    out1 = await client.complete_code("visual_coder", "sys", "usr1", expected_tag="svg")
    out2 = await client.complete_code("visual_coder", "sys", "usr2", expected_tag="svg")
    assert out1 == "<svg>ok</svg>" and out2 == "<svg>ok</svg>"
    assert [m for m, _ in seen] == [10240, 8192, 8192]
    assert all("reasoning_effort" not in eb for _, eb in seen)

    # 2. Switch live to thinking=enabled ("low"): full 128K ceiling tries 131072 -> ladder steps down to 65536!
    live_cfg[0] = LLMConfig(
        base_url="https://api.deepseek.com",
        api_key="sk-ds-test",
        default_model="deepseek-flash",
        reasoning_effort="low",
        max_tokens=131072,
    )
    out3 = await client.complete_code("visual_coder", "sys", "usr3", expected_tag="svg")
    assert out3 == "<svg>ok</svg>"
    assert [m for m, _ in seen[3:]] == [131072, 65536]


@pytest.mark.asyncio
async def test_stage4_patch_repair_fallback_cache_and_runaway_precision(tmp_path: Path) -> None:
    """Verify Stage 4 token-saving optimizations:
    1. SEARCH/REPLACE patch repair fixes layout collision in ~10 lines without full regeneration or thinking escalation;
    2. Malformed patches failing static validation are discarded without corrupting prev_code;
    3. 550-line valid closed HTML is NOT falsely discarded as runaway, while 50+ repeated nodes or truncated TSX ARE;
    4. SVG fallback scenes are cached on force=False (0 LLM calls on recompose) and upgraded cleanly on force=True.
    """
    from doc2lecture.stages.stage4_production import (
        _apply_search_replace_patch,
        _error_signature,
        _is_asset_cached_on_disk,
        _is_truncated_or_runaway_code,
    )

    assert _error_signature(
        'Layout collision check failed at t=20.258s: Subtitle safe-zone intrusion: visible text "4" (div#f4.flow-num) reaches y=1007 > 935px.'
    ) == _error_signature(
        'Layout collision check failed at t=20.258s: Subtitle safe-zone intrusion: visible text "返回短引文" (div#f3.flow-num) reaches y=943 > 935px.'
    )

    # 1. Direct unit checks on _apply_search_replace_patch (exact, CRLF, stripped-indent, numbered-line tolerance)
    orig_html = (
        "<!DOCTYPE html>\n<html>\n<body>\n"
        "  <div class='d2l-stage'>\n    <div id='a' style='top:950px'>Hi</div>\n  </div>\n"
        "  <script>window.renderAt=function(t){};</script>\n</body>\n</html>"
    )
    patch_txt = (
        "<<<<<<< SEARCH\r\n"
        "005:     <div id='a' style='top:950px'>Hi</div>\r\n"
        "=======\r\n"
        "    <div id='a' style='top:420px'>Hi</div>\r\n"
        ">>>>>>> REPLACE"
    )
    patched = _apply_search_replace_patch(orig_html, patch_txt)
    assert patched is not None
    assert "top:420px" in patched and "top:950px" not in patched

    # 2. Precision of _is_truncated_or_runaway_code
    words = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota", "kappa", "lambda", "mu", "nu", "xi"]
    valid_550_lines = (
        "<!DOCTYPE html><html><head><style>\n"
        + "\n".join(f".{words[i % len(words)]}-{words[(i * 3) % len(words)]} {{ padding: {10 + (i % 7)}px; }}" for i in range(180))
        + "\n</style></head><body>\n"
        + "\n".join(f"<section id='{words[i % len(words)]}_{words[(i * 5) % len(words)]}'>Module {words[i % len(words)]}</section>" for i in range(180))
        + "\n<script>\n"
        + "\n".join(f"var {words[i % len(words)]}_{words[(i * 7) % len(words)]} = '{words[(i * 2) % len(words)]}';" for i in range(200))
        + "\nwindow.renderAt=function(t){};\n</script></body></html>"
    )
    assert len(valid_550_lines.splitlines()) > 550
    assert _is_truncated_or_runaway_code(valid_550_lines, "Layout collision check failed", "html") is False

    looped_closed_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080">\n'
        + "\n".join(f'  <circle cx="{i}" cy="300" r="2" fill="#CBD5E1"/>' for i in range(55))
        + "\n</svg>"
    )
    assert _is_truncated_or_runaway_code(looped_closed_svg, "", "svg") is True
    assert _is_truncated_or_runaway_code("import { AbsoluteFill } from 'remotion';\nfunction X(){", "", "tsx") is True

    # 3. End-to-end _produce_single_asset patch repair (default: thinking stays disabled, static gate guards bad patch)
    class _PatchRepairLLM:
        def __init__(self) -> None:
            self.calls: list[tuple[str | None, str | None]] = []

        async def complete_code(
            self,
            role: str,
            system_prompt: str,
            user_prompt: str,
            expected_tag: str | None = None,
            *,
            reasoning_override: str | None = None,
        ) -> str:
            self.calls.append((expected_tag, reasoning_override))
            if expected_tag == "html" and len(self.calls) == 1:
                return orig_html
            if expected_tag == "patch":
                return (
                    "<<<<<<< SEARCH\n"
                    "    <div id='a' style='top:950px'>Hi</div>\n"
                    "=======\n"
                    "    <div id='a' style='top:420px'>Hi</div>\n"
                    ">>>>>>> REPLACE"
                )
            raise AssertionError(f"Unexpected LLM call: {expected_tag}")

    class _CollideAt950Media:
        async def render_html_frames(self, **kwargs: Any) -> tuple[Path, str]:
            if "top:950px" in kwargs["html_code"]:
                raise ValueError("Subtitle safe-zone intrusion: y=950 > 935px")
            out_dir = kwargs["project_assets_dir"] / f"{kwargs['asset_id']}_frames"
            out_dir.mkdir(parents=True, exist_ok=True)
            (kwargs["project_assets_dir"] / f"{kwargs['asset_id']}_preview.png").write_bytes(b"PNG")
            for idx in range(1, 95):
                (out_dir / f"frame_{idx:05d}.png").write_bytes(b"PNG")
            return out_dir, f"assets/{kwargs['asset_id']}_frames/frame_%05d.png"

    spec = AssetSpec(
        asset_id="ASSET-010",
        scene_ids=["SCENE-010"],
        asset_type="html_anim",
        visual_type="concept_diagram",
        title="Patch Test",
        description="Test surgical patch",
        duration_ms=3000,
    )
    patch_llm = _PatchRepairLLM()
    assets_dir = tmp_path / "patch_assets"
    res = await _produce_single_asset(
        lesson_id="L010",
        asset=spec,
        scene=None,
        timing_cues="",
        kp_lookup={},
        style_guide={},
        project_assets_dir=assets_dir,
        max_repair_rounds=2,
        fps=30,
        llm=patch_llm,  # type: ignore[arg-type]
        media=_CollideAt950Media(),  # type: ignore[arg-type]
        force=True,
    )
    assert res.render_status == "SUCCESS"
    assert res.repair_attempts == 1
    assert patch_llm.calls == [("html", None), ("patch", None)]
    assert _is_asset_cached_on_disk(spec, assets_dir, 30) is True

    # 4. Cached fallback SVG is reused with 0 LLM calls on force=False, and upgraded on force=True
    fb_dir = tmp_path / "fb_assets"

    class _AlwaysFailHtmlLLM:
        def __init__(self) -> None:
            self.calls = 0

        async def complete_code(self, *args: Any, **kwargs: Any) -> str:
            self.calls += 1
            return orig_html

    class _AlwaysFailHtmlOkSvgMedia:
        async def render_html_frames(self, **kwargs: Any) -> tuple[Path, str]:
            raise ValueError("Persistent collision")

        async def render_svg(self, lesson_id: str, asset_id: str, svg_code: str, project_assets_dir: Path) -> tuple[Path, str]:
            out = project_assets_dir / f"{asset_id}.png"
            out.write_bytes(b"PNG_FB")
            return out, f"assets/{asset_id}.png"

    fb_llm = _AlwaysFailHtmlLLM()
    fb_res = await _produce_single_asset(
        lesson_id="L010",
        asset=spec,
        scene=None,
        timing_cues="",
        kp_lookup={},
        style_guide={},
        project_assets_dir=fb_dir,
        max_repair_rounds=1,
        fps=30,
        llm=fb_llm,  # type: ignore[arg-type]
        media=_AlwaysFailHtmlOkSvgMedia(),  # type: ignore[arg-type]
        force=True,
        svg_fallback_rounds=0,  # Jump straight to 0-token Level-3 deterministic template on HTML exhaustion
    )
    assert fb_res.render_status == "SUCCESS"
    assert fb_res.asset_type == "svg"
    assert fb_res.error_message.startswith("fallback_template_from_html_anim:")
    assert fb_llm.calls == 2  # Only initial + 1 repair; 0 LLM calls spent on SVG fallback!
    assert _is_asset_cached_on_disk(spec, fb_dir, 30) is True

    # Recompose / resume (`force=False`) must reuse the fallback SVG with ZERO LLM calls
    calls_before = fb_llm.calls
    reused = await _produce_single_asset(
        lesson_id="L010",
        asset=spec,
        scene=None,
        timing_cues="",
        kp_lookup={},
        style_guide={},
        project_assets_dir=fb_dir,
        max_repair_rounds=1,
        fps=30,
        llm=fb_llm,  # type: ignore[arg-type]
        media=_AlwaysFailHtmlOkSvgMedia(),  # type: ignore[arg-type]
        force=False,
    )
    assert reused.render_status == "SUCCESS"
    assert reused.asset_type == "svg"
    assert reused.error_message.startswith("fallback_template_from_html_anim:")
    assert fb_llm.calls == calls_before


def test_stage2_kp_backfill_and_slim_stage3_storyboard_schema() -> None:
    """1. Stage 2 deterministically backfills `related_knowledge_ids` from `source_mapping` (zero wasted Pro rewrites).
    2. Stage 3 storyboard LLM schema drops dead `visual_purpose` & `required_elements` fields while ignoring extras."""
    from doc2lecture.engine.gates import validate_lesson_script
    from doc2lecture.schemas.stage2 import LessonScript, LessonSpec, ParagraphSourceRef, ScriptParagraph
    from doc2lecture.stages.stage2_script import normalize_lesson_script
    from doc2lecture.stages.stage3_audio_storyboard import _FastStoryboardLLMResponse, _ProStoryboardLLMResponse

    spec = LessonSpec(
        course_id="C1",
        course_title="Agents",
        module_id="M1",
        curriculum_chapter_id="CCH-001",
        lesson_id="L098",
        lesson_title="Orchestration",
        duration_minutes=10,
        knowledge_points=["KP-CH010-036", "KP-CH010-037"],
    )
    draft = LessonScript(
        lesson_id="L098",
        title="Orchestration",
        paragraphs=[
            ScriptParagraph(
                paragraph_id="raw-1",
                segment_title="Part 1",
                related_knowledge_ids=[],
                narration="讲解双 Agent 编排。",
                teaching_purpose="引入",
                source_mapping=[ParagraphSourceRef(knowledge_id="KP-CH010-036", pdf_pages=[305])],
            ),
            ScriptParagraph(
                paragraph_id="raw-2",
                segment_title="Part 2",
                related_knowledge_ids=[],
                narration="讲解多网站并行搜索。",
                teaching_purpose="展开",
                source_mapping=[
                    ParagraphSourceRef(knowledge_id="KP-CH010-037", pdf_pages=[307]),
                    ParagraphSourceRef(knowledge_id="KP-UNKNOWN-999", pdf_pages=[999]),
                ],
            ),
        ],
    )
    normalize_lesson_script(draft, spec, "L098", version=1)
    assert draft.paragraphs[0].paragraph_id == "P-001"
    assert draft.paragraphs[0].related_knowledge_ids == ["KP-CH010-036"]
    assert draft.paragraphs[1].related_knowledge_ids == ["KP-CH010-037"]
    assert validate_lesson_script(spec, draft) == []

    pro_schema_str = json.dumps(_ProStoryboardLLMResponse.model_json_schema())
    fast_schema_str = json.dumps(_FastStoryboardLLMResponse.model_json_schema())
    for dead_key in ("visual_purpose", "required_elements"):
        assert dead_key not in pro_schema_str
        assert dead_key not in fast_schema_str


@pytest.mark.asyncio
async def test_stage2_audit_history_grounded_reviser_and_final_arbitration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Stage 2 prevents stateless auditor flip-flops:
    1. Reviser receives original book `source_page_excerpts` & evidence;
    2. Re-audit (round >= 2) appends prior-round history at the prompt tail (KV prefix preserved);
    3. Zero-blocking unified audits normalize to PASS without spurious rewrites;
    4. Exhausted auxiliary auditor escalates once to primary writer model for final arbitration,
       respecting explicit `role_models.script_auditor` pinning and flushing `llm_usage.json` on halt.
    """
    from doc2lecture.config import AppConfig, LLMConfig, PipelineConfig
    from doc2lecture.engine.gates import GateError
    from doc2lecture.engine.state import ProjectStatus
    from doc2lecture.schemas.common import AuditIssue, AuditReport, AuditVerdict, Importance, Severity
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
        TeachingRequirements,
    )
    from doc2lecture.schemas.stage2 import LessonScript, ParagraphSourceRef, ScriptParagraph
    from doc2lecture.stages.stage2_script import run_stage2_script

    # Isolate observability logs directory to tmp_path
    import doc2lecture.engine.observability as obs_mod

    monkeypatch.setattr(obs_mod, "get_logs_dir", lambda: tmp_path / "logs")

    pdir = tmp_path / "proj"
    (pdir / "stage1_curriculum").mkdir(parents=True)
    (pdir / "source").mkdir(parents=True)

    p_status = ProjectStatus(
        project_id="proj",
        source_pdf=str(pdir / "source" / "book.pdf"),
        curriculum_approved=True,
        approved_lessons=["L097"],
    )
    p_status.save(pdir)

    excerpt_marker = "EXCERPT_PAGE_302_SQLITE_UPDATE_WINNER_IS_NULL"
    parsed_book = ParsedBook(
        source_filename="book.pdf",
        total_pages=1,
        pages=[ParsedPage(pdf_page=302, char_count=len(excerpt_marker), text=excerpt_marker)],
    )
    (pdir / "source" / "parsed_pages.json").write_text(parsed_book.model_dump_json(indent=2), encoding="utf-8")

    master = KnowledgeMaster(
        project_id="proj",
        total_count=1,
        knowledge_points=[
            KnowledgePoint(
                knowledge_id="KP-001",
                name="原子登记与幂等收尾",
                chapter_id="CH-001",
                description="并发登记只发生一次状态转换，重复投递沿用结果。",
                importance=Importance.CORE,
                source=KnowledgeSource(pdf_pages=[302], evidence="UPDATE task SET winner=?"),
                teaching_requirements=TeachingRequirements(must_explain=["检查与写入必须原子执行"]),
            )
        ],
    )
    (pdir / "stage1_curriculum" / "knowledge_master.json").write_text(master.model_dump_json(indent=2), encoding="utf-8")

    plan = CurriculumPlan(
        course_id="C1",
        course_title="Agents",
        source_book="Agents",
        modules=[
            CurriculumModule(
                module_id="M1",
                module_title="M1",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CCH-01",
                        chapter_title="C1",
                        lessons=[
                            LessonPlanItem(
                                lesson_id="L097",
                                lesson_title="管理者模式",
                                duration_minutes=8,
                                knowledge_points=["KP-001"],
                            )
                        ],
                    )
                ],
            )
        ],
    )
    (pdir / "stage1_curriculum" / "curriculum_plan.json").write_text(plan.model_dump_json(indent=2), encoding="utf-8")

    class _MockStage2LLM:
        def __init__(self, llm_cfg: LLMConfig, *, pass_on_arbitration: bool = True, minor_only_r1: bool = False) -> None:
            self.config = llm_cfg
            self.pass_on_arbitration = pass_on_arbitration
            self.minor_only_r1 = minor_only_r1
            self.calls: list[dict[str, object]] = []
            self._audit_n = 0

        async def complete_structured(
            self,
            role: str,
            system_prompt: str,
            user_prompt: str,
            response_model: type[Any],
            *,
            model_override: str | None = None,
            reasoning_override: str | None = None,
        ) -> Any:
            self.calls.append(
                {
                    "role": role,
                    "system_prompt": system_prompt,
                    "user_prompt": user_prompt,
                    "model_override": model_override,
                    "reasoning_override": reasoning_override,
                }
            )
            if response_model is LessonScript:
                return LessonScript(
                    lesson_id="L097",
                    title="管理者模式",
                    paragraphs=[
                        ScriptParagraph(
                            paragraph_id="P-001",
                            segment_title="原子登记",
                            related_knowledge_ids=["KP-001"],
                            narration="甲乙并行提交，SQLite 条件更新保证原子登记与幂等沿用。",
                            teaching_purpose="讲解原子登记",
                            source_mapping=[ParagraphSourceRef(knowledge_id="KP-001", pdf_pages=[302])],
                        )
                    ],
                )
            if response_model is AuditReport:
                self._audit_n += 1
                if self.minor_only_r1:
                    # Simulate LLM returning NEEDS_REVISION even though only minor issues exist
                    return AuditReport(
                        stage="stage2_script",
                        target_id="L097",
                        round_index=1,
                        verdict=AuditVerdict.NEEDS_REVISION,
                        issues=[
                            AuditIssue(
                                issue_id="I-MIN",
                                severity=Severity.MINOR,
                                issue_type="style",
                                description="数字读法可更口语化",
                                target_ids=["P-001"],
                            )
                        ],
                    )
                if model_override is not None:
                    return AuditReport(
                        stage="stage2_script",
                        target_id="L097",
                        round_index=3,
                        verdict=AuditVerdict.PASS if self.pass_on_arbitration else AuditVerdict.NEEDS_REVISION,
                        summary="终审仲裁完成",
                        issues=[]
                        if self.pass_on_arbitration
                        else [
                            AuditIssue(
                                issue_id="ARB-1",
                                severity=Severity.MAJOR,
                                issue_type="technical_accuracy",
                                description="主模型仍确认硬伤",
                                target_ids=["P-001"],
                            )
                        ],
                    )
                issues = [
                    AuditIssue(
                        issue_id=f"I-R{self._audit_n}",
                        severity=Severity.MAJOR,
                        issue_type="technical_accuracy",
                        description=f"第 {self._audit_n} 轮对 P-001 的解读有异议",
                        target_ids=["P-001"],
                        evidence="原书页302：UPDATE task SET winner=?",
                        recommended_action=f"按第 {self._audit_n} 轮要求改写 P-001",
                    )
                ]
                if self._audit_n == 1:
                    issues.append(
                        AuditIssue(
                            issue_id="I-MIN-1",
                            severity=Severity.MINOR,
                            issue_type="style",
                            description="第一轮非阻断措辞建议",
                            target_ids=["P-001"],
                        )
                    )
                return AuditReport(
                    stage="stage2_script",
                    target_id="L097",
                    round_index=self._audit_n,
                    verdict=AuditVerdict.NEEDS_REVISION,
                    issues=issues,
                )
            raise AssertionError(f"Unexpected response_model: {response_model}")

    # --- Scenario A: auxiliary auditor stalls 3 rounds -> primary model arbitration saves the lesson ---
    cfg_arb = AppConfig(
        llm=LLMConfig(default_model="deepseek-v4-pro", auxiliary_model="deepseek-flash"),
        pipeline=PipelineConfig(max_stage2_repair_rounds=3, unified_script_audit=True),
    )
    mock_arb = _MockStage2LLM(cfg_arb.llm, pass_on_arbitration=True)
    _, script_ok, audit_ok = await run_stage2_script(pdir, "L097", cfg_arb, mock_arb, force=True)  # type: ignore[arg-type]
    assert audit_ok.is_passed
    assert script_ok.version == 3
    assert (pdir / "lessons" / "L097" / "stage2_script" / "script_audit_arbitration.json").exists()

    auditor_calls = [c for c in mock_arb.calls if c["role"] == "script_auditor"]
    writer_calls = [c for c in mock_arb.calls if c["role"] == "script_writer"]
    assert len(auditor_calls) == 4  # 3 flash rounds + 1 pro arbitration
    assert len(writer_calls) == 3  # 1 initial draft + 2 revisions
    assert auditor_calls[0]["model_override"] is None
    assert auditor_calls[3]["model_override"] == "deepseek-v4-pro"

    # Reviser MUST receive original book excerpts and evidence
    rev1_prompt = str(writer_calls[1]["user_prompt"])
    assert excerpt_marker in rev1_prompt
    assert "原书页302：UPDATE task SET winner=?" in rev1_prompt

    # Round 2 auditor keeps identical KV prefix and appends prior-round blocking + minor history at tail
    r1_audit_prompt = str(auditor_calls[0]["user_prompt"])
    r2_audit_prompt = str(auditor_calls[1]["user_prompt"])
    prefix_head = r1_audit_prompt.split("\n\n待审核讲稿", 1)[0]
    assert r2_audit_prompt.startswith(prefix_head)
    assert "【前序审核与修订记录" not in r1_audit_prompt
    assert "【前序审核与修订记录（第 2 轮复审防抖约束）】" in r2_audit_prompt
    assert "按第 1 轮要求改写 P-001" in r2_audit_prompt
    assert "第一轮非阻断措辞建议" in r2_audit_prompt

    # Final arbitration prompt includes arbitration mode header + Round 3 objection
    arb_prompt = str(auditor_calls[3]["user_prompt"])
    assert arb_prompt.startswith(prefix_head)
    assert "【前序审核与修订记录（终审仲裁模式" in arb_prompt
    assert "第 3 轮对 P-001 的解读有异议" in arb_prompt

    # --- Scenario B: zero-blocking NEEDS_REVISION normalizes to PASS on Round 1 ---
    mock_minor = _MockStage2LLM(cfg_arb.llm, minor_only_r1=True)
    _, script_m, audit_m = await run_stage2_script(pdir, "L097", cfg_arb, mock_minor, force=True)  # type: ignore[arg-type]
    assert audit_m.is_passed
    assert audit_m.verdict == AuditVerdict.PASS
    assert script_m.version == 1
    assert len([c for c in mock_minor.calls if c["role"] == "script_writer"]) == 1

    # --- Scenario C: explicit role_models.script_auditor pinning skips arbitration & flushes llm_usage.json ---
    cfg_pinned = AppConfig(
        llm=LLMConfig(
            default_model="deepseek-v4-pro",
            auxiliary_model="deepseek-flash",
            role_models={"script_auditor": "deepseek-flash"},
        ),
        pipeline=PipelineConfig(max_stage2_repair_rounds=2, unified_script_audit=True),
    )
    mock_pinned = _MockStage2LLM(cfg_pinned.llm)
    with pytest.raises(GateError, match="B4_script_revision_limit"):
        await run_stage2_script(pdir, "L097", cfg_pinned, mock_pinned, force=True)  # type: ignore[arg-type]
    assert all(c["model_override"] is None for c in mock_pinned.calls if c["role"] == "script_auditor")
    usage_data = json.loads((pdir / "lessons" / "L097" / "llm_usage.json").read_text(encoding="utf-8"))
    assert usage_data["stages"]["stage2"]["steps"]["B2_script_and_audit"]["status"] == "NEEDS_REVIEW"

    # --- Scenario D: OpenAICompatClient.complete_structured forwards model_override to Chat Completions ---
    for k in ("D2L_LLM_BASE_URL", "D2L_LLM_MODEL", "D2L_LLM_AUXILIARY_MODEL"):
        monkeypatch.delenv(k, raising=False)
    ov_client = OpenAICompatClient(
        LLMConfig(
            base_url="https://api.deepseek.com",
            api_key="sk-ds-test",
            default_model="deepseek-v4-pro",
            auxiliary_model="deepseek-flash",
            reasoning_effort="none",
        )
    )
    ov_models: list[str] = []

    async def _fake_ov_create(**kwargs: Any) -> Any:
        ov_models.append(str(kwargs.get("model")))
        return SimpleNamespace(
            model=str(kwargs.get("model")),
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )

    monkeypatch.setattr(ov_client._client.chat.completions, "create", _fake_ov_create)
    r_default = await ov_client.complete_structured("script_auditor", "sys", "usr", _TinySchema)
    r_override = await ov_client.complete_structured(
        "script_auditor", "sys", "usr", _TinySchema, model_override="deepseek-v4-pro"
    )
    assert r_default.ok is True and r_override.ok is True
    assert ov_models == ["deepseek-flash", "deepseek-v4-pro"]



