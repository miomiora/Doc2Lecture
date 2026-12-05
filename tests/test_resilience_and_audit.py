"""Unit tests for LLM timeout retry, quota cooldown auto-resume, token audit ledger, and Stage 4 isolation."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openai import APITimeoutError, AuthenticationError, RateLimitError

from doc2lecture.config import LLMConfig
from doc2lecture.engine.observability import audit_context, summarize_project_audit
from doc2lecture.gateways.llm_client import (
    FatalLLMAuthError,
    OpenAICompatClient,
    is_fatal_auth_error,
    is_quota_or_rate_limit_error,
    parse_retry_after_seconds,
)
from doc2lecture.schemas.stage3 import AssetSpec
from doc2lecture.stages.stage4_production import _produce_single_asset


def _fake_chat_response(content: str, model: str = "MiniMax-M3.1-Flash", pt: int = 120, ct: int = 80) -> Any:
    return SimpleNamespace(
        model=model,
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(
            prompt_tokens=pt,
            completion_tokens=ct,
            total_tokens=pt + ct,
            prompt_tokens_details=SimpleNamespace(cached_tokens=10),
        ),
    )


def _make_rate_limit_error(retry_after: str | None = None) -> RateLimitError:
    req = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    headers = {"Retry-After": retry_after} if retry_after else {}
    resp = httpx.Response(429, headers=headers, request=req)
    return RateLimitError("Rate limit reached: 5-hour quota window exhausted", response=resp, body={"error": "rate_limit"})


def _make_auth_error() -> AuthenticationError:
    req = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    resp = httpx.Response(401, request=req)
    return AuthenticationError("Invalid API key", response=resp, body={"error": "invalid_api_key"})


def _make_timeout_error() -> APITimeoutError:
    req = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    return APITimeoutError(request=req)


def test_error_classification_and_retry_after_parsing() -> None:
    rl_err = _make_rate_limit_error(retry_after="12")
    assert is_quota_or_rate_limit_error(rl_err) is True
    assert is_fatal_auth_error(rl_err) is False
    assert parse_retry_after_seconds(rl_err) == 12.0

    auth_err = _make_auth_error()
    assert is_fatal_auth_error(auth_err) is True
    assert is_quota_or_rate_limit_error(auth_err) is False


@pytest.mark.asyncio
async def test_llm_timeout_retries_and_records_audit_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = LLMConfig(
        base_url="https://api.example.com/v1",
        api_key="test-key",
        default_model="MiniMax-M3.1-Flash",
        transient_max_retries=2,
    )
    client = OpenAICompatClient(cfg)

    calls = 0

    async def _fake_create(**kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _make_timeout_error()
        return _fake_chat_response("<svg></svg>", model="MiniMax-M3.1-Flash-2026", pt=500, ct=300)

    async def _fast_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(client._client.chat.completions, "create", _fake_create)
    monkeypatch.setattr("doc2lecture.gateways.llm_client._sleep_cancellable", _fast_sleep)

    with audit_context(project_dir=tmp_path, stage="stage4", step_id="D1_render_assets", lesson_id="L003", asset_id="ASSET-001") as scope:
        code = await client.complete_code("visual_coder", "sys", "usr", expected_tag="svg")

    assert code == "<svg></svg>"
    assert calls == 2

    fp = scope.to_fingerprint()
    assert "MiniMax-M3.1-Flash-2026" in fp.engines
    assert fp.prompt_tokens == 500
    assert fp.completion_tokens == 300
    assert fp.total_tokens == 800
    assert fp.cached_tokens == 10

    summary = summarize_project_audit(tmp_path)
    assert summary["totals"]["calls"] == 2
    assert summary["totals"]["success_calls"] == 1
    assert summary["totals"]["failed_calls"] == 1
    assert summary["totals"]["total_tokens"] == 800
    assert "stage4" in summary["by_stage"]
    assert "L003" in summary["by_lesson"]


@pytest.mark.asyncio
async def test_llm_quota_cooldown_probe_and_auto_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = LLMConfig(
        base_url="https://api.example.com/v1",
        api_key="test-key",
        default_model="MiniMax-M3.1-Flash",
        quota_cooldown_initial_seconds=0.01,
        quota_cooldown_max_seconds=0.02,
        quota_max_wait_seconds=5.0,
    )
    client = OpenAICompatClient(cfg)

    events: list[str] = []

    async def _fake_create(**kwargs: Any) -> Any:
        max_tok = kwargs.get("max_tokens")
        if max_tok == 1:
            # Probe call: first probe still hits 429, second probe succeeds
            events.append("probe")
            if events.count("probe") == 1:
                raise _make_rate_limit_error()
            return _fake_chat_response("OK", pt=5, ct=1)
        events.append("main")
        if events.count("main") == 1:
            raise _make_rate_limit_error()
        return _fake_chat_response("<svg>ok</svg>", pt=200, ct=100)

    monkeypatch.setattr(client._client.chat.completions, "create", _fake_create)

    with audit_context(project_dir=tmp_path, stage="stage2", step_id="B2_script_and_audit", lesson_id="L004"):
        out = await client.complete_code("script_writer", "sys", "usr", expected_tag="svg")

    assert out == "<svg>ok</svg>"
    assert events == ["main", "probe", "probe", "main"]


@pytest.mark.asyncio
async def test_llm_fatal_auth_error_does_not_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = LLMConfig(
        base_url="https://api.example.com/v1",
        api_key="bad-key",
        default_model="MiniMax-M3.1-Flash",
        transient_max_retries=3,
    )
    client = OpenAICompatClient(cfg)
    calls = 0

    async def _fake_create(**kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise _make_auth_error()

    monkeypatch.setattr(client._client.chat.completions, "create", _fake_create)

    with pytest.raises(FatalLLMAuthError):
        await client.complete_code("visual_coder", "sys", "usr")
    assert calls == 1


@pytest.mark.asyncio
async def test_stage4_single_asset_isolates_llm_timeout_and_recovers(tmp_path: Path) -> None:
    class _FlakyTimeoutLLM:
        def __init__(self) -> None:
            self.calls = 0

        async def complete_code(self, role: str, system_prompt: str, user_prompt: str, expected_tag: str | None = None) -> str:
            self.calls += 1
            if self.calls == 1:
                raise _make_timeout_error()
            return (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080">'
                '<rect x="0" y="0" width="1920" height="1080" fill="#FAF8F5"/>'
                '<text x="960" y="140" fill="#1E293B" font-family="Noto Sans SC" font-size="48" text-anchor="middle">Recovered</text>'
                "</svg>"
            )

    class _FakeMedia:
        async def render_svg(self, lesson_id: str, asset_id: str, svg_code: str, project_assets_dir: Path) -> tuple[Path, str]:
            out = project_assets_dir / f"{asset_id}.png"
            out.write_bytes(b"PNGDATA")
            return out, f"assets/{asset_id}.png"

    llm = _FlakyTimeoutLLM()
    asset = AssetSpec(
        asset_id="ASSET-001",
        scene_ids=["SCENE-001"],
        asset_type="svg",
        title="Timeout Recovery",
        description="Diagram",
        composition="Centered",
        duration_ms=4000,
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
        llm=llm,  # type: ignore[arg-type]
        media=_FakeMedia(),  # type: ignore[arg-type]
        force=True,
    )
    assert produced.render_status == "SUCCESS"
    assert llm.calls == 2
    assert produced.repair_attempts == 1


def test_batch_queue_persistence_and_crash_circuit_breaker(tmp_path: Path) -> None:
    from doc2lecture.engine.batch_queue import BatchQueueState

    bq = BatchQueueState(project_id="demo", lesson_ids=["L001", "L002", "L003"])
    bq.mark_lesson_started("L001")
    bq.mark_lesson_completed("L001")
    bq.mark_lesson_started("L002")
    bq.save(tmp_path)

    loaded = BatchQueueState.load(tmp_path)
    assert loaded is not None
    assert loaded.remaining_lessons() == ["L002", "L003"]

    # Simulate 3 crashes on L002 -> 3rd crash should isolate L002 and continue to L003!
    ok1, _ = loaded.register_crash_recovery(max_crashes_same_lesson=3)
    assert ok1 is True and "L002" in loaded.remaining_lessons()
    ok2, _ = loaded.register_crash_recovery(max_crashes_same_lesson=3)
    assert ok2 is True and "L002" in loaded.remaining_lessons()
    ok3, note3 = loaded.register_crash_recovery(max_crashes_same_lesson=3)
    assert ok3 is True
    assert "L002" in loaded.failed_lessons
    assert loaded.remaining_lessons() == ["L003"]
    assert "L002" in note3


def test_watchdog_heartbeat_health_respects_waiting_quota() -> None:
    from datetime import UTC, datetime, timedelta
    from doc2lecture.engine.watchdog import evaluate_heartbeat_health

    now = datetime.now(UTC)
    now_ts = now.timestamp()
    fresh_hb = (now - timedelta(seconds=10)).isoformat(timespec="seconds")
    stale_hb = (now - timedelta(seconds=700)).isoformat(timespec="seconds")
    old_prog = (now - timedelta(seconds=2000)).isoformat(timespec="seconds")

    # 1. WAITING_QUOTA with old last_progress_at but fresh heartbeat -> HEALTHY (never false-kill!)
    ok, cat, _ = evaluate_heartbeat_health(
        {
            "updated_at": fresh_hb,
            "last_progress_at": old_prog,
            "active_jobs": [{"job_id": "J1", "status": "WAITING_QUOTA"}],
            "quota_wait": {"attempt": 4},
        },
        now_ts=now_ts,
        process_uptime_seconds=300,
    )
    assert ok is True and cat == "ok"

    # 2. Active RUNNING job with stale event loop heartbeat -> UNHEALTHY
    ok, cat, _ = evaluate_heartbeat_health(
        {
            "updated_at": stale_hb,
            "last_progress_at": fresh_hb,
            "active_jobs": [{"job_id": "J1", "status": "RUNNING"}],
        },
        now_ts=now_ts,
        process_uptime_seconds=900,
    )
    assert ok is False and cat == "heartbeat_stall"

    # 3. Active RUNNING job with fresh heartbeat but zero progress for >1800s -> UNHEALTHY
    ok, cat, _ = evaluate_heartbeat_health(
        {
            "updated_at": fresh_hb,
            "last_progress_at": old_prog,
            "active_jobs": [{"job_id": "J1", "status": "RUNNING"}],
        },
        now_ts=now_ts,
        process_uptime_seconds=2500,
    )
    assert ok is False and cat == "progress_stall"


def test_web_api_health_logs_audit_and_batch_queue_endpoints(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from doc2lecture.engine.state import ProjectStatus
    from doc2lecture.server.app import create_web_app

    pdir = tmp_path / "proj_audit"
    pdir.mkdir(parents=True)
    ProjectStatus(project_id="proj_audit").save(pdir)

    app = create_web_app(projects_root=tmp_path)
    with TestClient(app) as client:
        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.json()["status"] == "ok"
        assert "heartbeat" in r_health.json()

        r_logs = client.get("/api/logs/recent")
        assert r_logs.status_code == 200
        assert "server_log_path" in r_logs.json()

        r_audit = client.get("/api/projects/proj_audit/audit")
        assert r_audit.status_code == 200
        assert r_audit.json()["totals"]["calls"] == 0

        r_bq = client.get("/api/projects/proj_audit/batch-queue")
        assert r_bq.status_code == 200
        assert r_bq.json()["batch_queue"] is None

        # Persist a paused batch queue and confirm /api/jobs & /api/projects expose it immediately
        from doc2lecture.engine.batch_queue import BatchQueueState

        BatchQueueState(
            project_id="proj_audit",
            status="PAUSED",
            lesson_ids=["L001", "L002"],
            auto_resume=False,
        ).save(pdir)

        r_jobs = client.get("/api/jobs")
        assert r_jobs.status_code == 200
        jdata = r_jobs.json()
        assert "queued_jobs" in jdata
        assert len(jdata["resumable_batches"]) == 1
        assert jdata["resumable_batches"][0]["project_id"] == "proj_audit"
        assert jdata["resumable_batches"][0]["remaining_count"] == 2

        r_projs = client.get("/api/projects")
        assert r_projs.status_code == 200
        pdata = r_projs.json()["projects"][0]
        assert pdata["batch_queue"]["status"] == "PAUSED"
        assert pdata["active_lesson_jobs"] == []
        assert pdata["queued_jobs"] == []


def test_lesson_usage_persistence_and_one_click_project_export(tmp_path: Path) -> None:
    import json
    from fastapi.testclient import TestClient
    from doc2lecture.engine.exporter import build_export_filename, export_project_production
    from doc2lecture.engine.observability import append_llm_audit, local_engine_fingerprint
    from doc2lecture.engine.state import LessonStatus, ProjectStatus, TaskStatus, mark_step_finished, mark_step_running
    from doc2lecture.server.app import create_web_app

    # Filename sanitization on Windows-illegal characters
    assert build_export_filename("L001", 'ReAct: 推理/行动? "核心" 架构*') == "L001·ReAct 推理 行动 核心 架构.mp4"

    pdir = tmp_path / "demo_export"
    (pdir / "stage1_curriculum").mkdir(parents=True)
    ProjectStatus(project_id="demo_export").save(pdir)
    (pdir / "stage1_curriculum" / "curriculum_plan.json").write_text(
        json.dumps(
            {
                "course_title": "AI Agents 实战",
                "modules": [
                    {
                        "module_id": "M1",
                        "module_title": "基础篇",
                        "chapters": [
                            {
                                "chapter_id": "CH-001",
                                "chapter_title": "第一章",
                                "lessons": [
                                    {"lesson_id": "L001", "lesson_title": "ReAct: 循环与工具调用"},
                                    {"lesson_id": "L002", "lesson_title": "未完成课时"},
                                ],
                            }
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Prepare delivered L001 with Stage 2 / 3 / 4 step fingerprints + LLM audit calls
    l1_dir = pdir / "lessons" / "L001"
    delivery = l1_dir / "stage4_production" / "delivery"
    delivery.mkdir(parents=True)
    (delivery / "lesson.mp4").write_bytes(b"FAKE_MP4_STREAM_0001")
    (delivery / "lesson.srt").write_text("1\n00:00:00,000 --> 00:00:02,000\n你好\n", encoding="utf-8")
    (delivery / "production_manifest.json").write_text(
        json.dumps(
            {
                "project_id": "demo_export",
                "lesson_id": "L001",
                "lesson_title": "ReAct: 循环与工具调用",
                "storyboard_mode": "pro",
                "total_duration_ms": 125000,
                "scene_count": 8,
                "asset_count": 8,
                "qa_status": "PASS",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    ls = LessonStatus.load_or_create("demo_export", "L001", l1_dir)
    rec_c1 = mark_step_running(ls.steps, "C1_audio_pipeline", [], "h1")
    mark_step_finished(rec_c1, TaskStatus.SUCCESS, fingerprint=local_engine_fingerprint("local:qwen3-tts-1.7b"))
    ls.save(l1_dir)

    with audit_context(project_dir=pdir, stage="stage1", step_id="A1_book_structure"):
        append_llm_audit(
            role="book_analyst",
            base_url="https://api.deepseek.com",
            model_requested="deepseek-v4-pro",
            model_actual="deepseek-v4-pro",
            prompt_tokens=1000,
            completion_tokens=400,
            total_tokens=1400,
        )
    with audit_context(project_dir=pdir, stage="stage2", step_id="B2_script_and_audit", lesson_id="L001"):
        append_llm_audit(
            role="script_writer",
            base_url="https://api.deepseek.com",
            model_requested="deepseek-v4-pro",
            model_actual="deepseek-v4-pro",
            prompt_tokens=2000,
            completion_tokens=1500,
            total_tokens=3500,
        )
    with audit_context(project_dir=pdir, stage="stage4", step_id="D1_render_assets", lesson_id="L001", asset_id="ASSET-001"):
        append_llm_audit(
            role="visual_coder",
            base_url="https://api.minimax.cn/v1",
            model_requested="MiniMax-M3.1-Flash",
            model_actual="MiniMax-M3.1-Flash",
            prompt_tokens=3000,
            completion_tokens=12000,
            total_tokens=15000,
        )

    # Auto-persisted lessons/L001/llm_usage.json must already exist on disk
    l1_usage_path = l1_dir / "llm_usage.json"
    assert l1_usage_path.exists()
    l1_usage = json.loads(l1_usage_path.read_text(encoding="utf-8"))
    assert l1_usage["totals"]["total_tokens"] == 18500
    assert l1_usage["stages"]["stage2"]["models"] == ["deepseek-v4-pro"]
    assert l1_usage["stages"]["stage4"]["models"] == ["MiniMax-M3.1-Flash"]
    assert l1_usage["stages"]["stage4"]["assets"]["ASSET-001"]["total_tokens"] == 15000

    # Export project -> projects/<id>/production/L001·ReAct 循环与工具调用.mp4 + production_export.json
    manifest = export_project_production(pdir, include_srt=True)
    assert manifest["exported_lesson_count"] == 1
    assert manifest["missing_lessons"] == ["L002"]
    assert manifest["copied_count"] == 1
    expected_mp4 = pdir / "production" / "L001·ReAct 循环与工具调用.mp4"
    expected_srt = pdir / "production" / "L001·ReAct 循环与工具调用.srt"
    expected_json = pdir / "production" / "production_export.json"
    assert expected_mp4.exists()
    assert expected_srt.exists()
    assert expected_json.exists()

    exported_entry = manifest["files"][0]
    assert exported_entry["filename"] == "L001·ReAct 循环与工具调用.mp4"
    assert exported_entry["llm_totals"]["total_tokens"] == 18500
    assert exported_entry["stages"]["stage2"]["models"] == ["deepseek-v4-pro"]
    assert exported_entry["stages"]["stage3"]["steps"]["C1_audio_pipeline"]["engines"] == ["local:qwen3-tts-1.7b"]
    assert exported_entry["stages"]["stage4"]["models"] == ["MiniMax-M3.1-Flash"]
    assert manifest["project_stage1_audit"]["totals"]["total_tokens"] == 1400

    # Second export reuses unchanged MP4 without re-copying
    manifest2 = export_project_production(pdir, include_srt=False)
    assert manifest2["copied_count"] == 0
    assert manifest2["reused_count"] == 1

    # Verify REST API endpoints
    app = create_web_app(projects_root=tmp_path)
    with TestClient(app) as client:
        r_la = client.get("/api/projects/demo_export/lessons/L001/audit")
        assert r_la.status_code == 200
        assert r_la.json()["totals"]["total_tokens"] == 18500

        r_exp = client.post("/api/projects/demo_export/export")
        assert r_exp.status_code == 200
        assert r_exp.json()["exported_lesson_count"] == 1

        r_get_exp = client.get("/api/projects/demo_export/export")
        assert r_get_exp.status_code == 200
        assert r_get_exp.json()["exported"] is True


@pytest.mark.asyncio
async def test_stage4_html_anim_passes_prev_code_on_repair_and_falls_back_to_svg(tmp_path: Path) -> None:
    """Repair prompt must carry numbered previous code; persistent render errors fall back cleanly to static SVG."""

    class _StubbornHtmlLLM:
        def __init__(self) -> None:
            self.prompts: list[tuple[str | None, str]] = []

        async def complete_code(
            self,
            role: str,
            system_prompt: str,
            user_prompt: str,
            expected_tag: str | None = None,
        ) -> str:
            self.prompts.append((expected_tag, user_prompt))
            if expected_tag == "svg":
                return (
                    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080">'
                    '<rect width="1920" height="1080" fill="#FAF8F5"/>'
                    '<text x="960" y="140" fill="#1E293B" font-family="Noto Sans SC" font-size="48" text-anchor="middle">SVG Fallback</text>'
                    "</svg>"
                )
            return "<!DOCTYPE html><html><body><div id='x'>Hi</div><script>window.renderAt=function(t){broken();};</script></body></html>"

    class _FailingFramesOkSvgMedia:
        async def render_html_frames(self, **kwargs: Any) -> tuple[Path, str]:
            raise RuntimeError("ReferenceError: broken is not defined")

        async def render_svg(
            self,
            lesson_id: str,
            asset_id: str,
            svg_code: str,
            project_assets_dir: Path,
        ) -> tuple[Path, str]:
            out = project_assets_dir / f"{asset_id}.png"
            out.write_bytes(b"PNG_FALLBACK")
            return out, f"assets/{asset_id}.png"

    llm = _StubbornHtmlLLM()
    asset = AssetSpec(
        asset_id="ASSET-015",
        scene_ids=["SCENE-015"],
        asset_type="html_anim",
        title="Stubborn Anim",
        description="Dynamic card",
        composition="Centered",
        duration_ms=5000,
    )
    produced = await _produce_single_asset(
        lesson_id="L005",
        asset=asset,
        scene=None,
        timing_cues="",
        kp_lookup={},
        style_guide={},
        project_assets_dir=tmp_path / "assets",
        max_repair_rounds=1,
        fps=30,
        llm=llm,  # type: ignore[arg-type]
        media=_FailingFramesOkSvgMedia(),  # type: ignore[arg-type]
        force=True,
        enable_patch_repair=False,
    )
    assert produced.render_status == "SUCCESS"
    assert produced.asset_type == "svg"
    assert produced.staged_timeline_source_type == "image"
    assert produced.error_message.startswith("fallback_from_html_anim:")
    assert "视觉渲染引擎 (Playwright/HTML 逐帧)" in produced.error_message
    assert "8023" not in produced.error_message
    # Second HTML attempt must include the exact error AND numbered previous source code
    html_prompts = [p for tag, p in llm.prompts if tag == "html"]
    assert len(html_prompts) == 2
    assert "ReferenceError: broken is not defined" in html_prompts[1]
    assert "8023" not in html_prompts[1]
    assert "001: <!DOCTYPE html>" in html_prompts[1]


@pytest.mark.asyncio
async def test_job_manager_parallel_redraw_priority_queue_and_batch_coordination(tmp_path: Path) -> None:
    import asyncio
    from doc2lecture.server.jobs import JobManager, JobRecord

    jm = JobManager(projects_root=tmp_path)

    # 1. Legacy non-batch project job (e.g. Stage 1) still blocks non-queued lesson submit
    gate_s1 = asyncio.Event()

    async def _hold_s1(job: JobRecord) -> dict[str, Any]:
        await gate_s1.wait()
        return {"ok": True}

    j_s1 = jm.submit("project:demo_proj", "demo_proj · Stage 1", _hold_s1, kind="stage1")
    with pytest.raises(RuntimeError, match="项目级任务"):
        jm.submit("lesson:demo_proj:L005", "L005 · 单课运行", _hold_s1, queue_if_busy=False)
    gate_s1.set()
    await asyncio.sleep(0.05)
    assert j_s1.status == "SUCCESS"

    # 2. Batch job running L005 allows non-conflicting L004 redraw in parallel immediately!
    batch_l005_gate = asyncio.Event()
    batch_l006_started = asyncio.Event()
    batch_done_gate = asyncio.Event()

    async def _batch_worker(job: JobRecord) -> dict[str, Any]:
        await jm.acquire_batch_lesson(job, "demo_proj", "L005")
        try:
            await batch_l005_gate.wait()
        finally:
            jm.release_batch_lesson(job, "demo_proj", "L005")

        await jm.acquire_batch_lesson(job, "demo_proj", "L006")
        try:
            batch_l006_started.set()
            await batch_done_gate.wait()
        finally:
            jm.release_batch_lesson(job, "demo_proj", "L006")
        return {"ok": True}

    j_batch = jm.submit("project:demo_proj", "demo_proj · 批量出片", _batch_worker, kind="batch")
    await asyncio.sleep(0.03)
    assert j_batch.active_lesson_id == "L005"

    # L004 redraw runs immediately in parallel while batch holds L005
    redraw_l004_ran = asyncio.Event()

    async def _redraw_l004(job: JobRecord) -> dict[str, Any]:
        redraw_l004_ran.set()
        return {"ok": True}

    j_l004 = jm.submit(
        "lesson:demo_proj:L004",
        "L004 · AI 重绘 ASSET-001",
        _redraw_l004,
        kind="redraw",
        priority=10,
        queue_if_busy=True,
    )
    await asyncio.wait_for(redraw_l004_ran.wait(), timeout=1.0)
    await asyncio.sleep(0.03)
    assert j_l004.status == "SUCCESS"
    assert j_batch.status == "RUNNING"

    # 3. Redraw on L005 (currently active in batch) queues cleanly instead of throwing 409!
    redraw_l005_ran = asyncio.Event()

    async def _redraw_l005(job: JobRecord) -> dict[str, Any]:
        redraw_l005_ran.set()
        return {"ok": True}

    j_l005_q = jm.submit(
        "lesson:demo_proj:L005",
        "L005 · AI 重绘 ASSET-002",
        _redraw_l005,
        kind="redraw",
        priority=10,
        queue_if_busy=True,
    )
    assert j_l005_q.status == "QUEUED"
    assert j_l005_q.queue_position == 1
    assert "L005" in j_l005_q.queued_reason

    # 4. Submitting a second queued job and cancelling it removes it from queue cleanly
    j_cancel_q = jm.submit(
        "lesson:demo_proj:L005",
        "L005 · AI 重绘 ASSET-003",
        _redraw_l005,
        kind="redraw",
        priority=5,
        queue_if_busy=True,
    )
    assert j_cancel_q.status == "QUEUED"
    assert j_cancel_q.queue_position == 2
    jm.cancel(j_cancel_q.job_id)
    assert j_cancel_q.status == "CANCELLED"
    assert [q.job_id for q in jm.list_queued()] == [j_l005_q.job_id]

    # 5. Start a concurrent redraw on L006 BEFORE batch reaches L006: batch must wait for it!
    l006_gate = asyncio.Event()

    async def _redraw_l006(job: JobRecord) -> dict[str, Any]:
        await l006_gate.wait()
        return {"ok": True}

    j_l006 = jm.submit(
        "lesson:demo_proj:L006",
        "L006 · AI 重绘 ASSET-001",
        _redraw_l006,
        kind="redraw",
        priority=10,
        queue_if_busy=True,
    )
    await asyncio.sleep(0.03)
    assert j_l006.status == "RUNNING"

    # Release batch from L005 -> batch tries to acquire L006 and waits because j_l006 holds L006!
    batch_l005_gate.set()
    await asyncio.sleep(0.05)
    assert not batch_l006_started.is_set()

    # Finish j_l006 -> batch acquires L006 AND queued j_l005_q automatically dispatches and succeeds!
    l006_gate.set()
    await asyncio.wait_for(redraw_l005_ran.wait(), timeout=1.0)
    await asyncio.wait_for(batch_l006_started.wait(), timeout=1.0)
    await asyncio.sleep(0.05)
    assert j_l005_q.status == "SUCCESS"
    assert j_batch.active_lesson_id == "L006"

    batch_done_gate.set()
    await asyncio.sleep(0.05)
    assert j_batch.status == "SUCCESS"


@pytest.mark.asyncio
async def test_clean_shutdown_vs_user_cancel_and_media_runtime_refcount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from doc2lecture.engine.batch_queue import BatchQueueState
    import doc2lecture.gateways.media_gateway as mg
    from doc2lecture.server.jobs import JobManager, JobRecord

    # 1. Clean restart preserves auto_resume without tripping crash counter
    bq = BatchQueueState(
        project_id="restart_proj",
        status="RUNNING",
        lesson_ids=["L001", "L002"],
        current_lesson_id="L001",
        auto_resume=True,
        clean_shutdown=True,
    )
    for _ in range(5):
        bq.clean_shutdown = True
        ok, note = bq.register_clean_restart()
        assert ok is True
        assert bq.crash_restart_count == 0
        assert "L001" in note

    # 2. JobManager.shutdown() cancels running task WITHOUT setting cancel_requested_by_user
    jm = JobManager(projects_root=tmp_path)
    never = asyncio.Event()
    saw_user_cancel: list[bool] = []

    async def _worker(job: JobRecord) -> dict[str, Any]:
        try:
            await never.wait()
            return {}
        except asyncio.CancelledError:
            saw_user_cancel.append(job.cancel_requested_by_user)
            raise

    j = jm.submit("project:restart_proj", "restart_proj · 批量出片", _worker, kind="batch")
    await asyncio.sleep(0.03)
    await jm.shutdown(timeout_seconds=2.0)
    assert saw_user_cancel == [False]
    assert j.status == "CANCELLED"

    # 3. LocalMediaRuntime refcount protects shared browser pool across concurrent jobs
    shutdown_calls = 0

    async def _fake_shutdown_browser_pool() -> None:
        nonlocal shutdown_calls
        shutdown_calls += 1

    monkeypatch.setattr(mg, "shutdown_browser_pool", _fake_shutdown_browser_pool)
    monkeypatch.setattr(mg, "_ACTIVE_MEDIA_RUNTIMES", 0)
    r1 = mg.LocalMediaRuntime()
    r2 = mg.LocalMediaRuntime()
    await r1.close()
    assert shutdown_calls == 0  # r2 still active!
    await r1.close()  # idempotent
    assert shutdown_calls == 0
    await r2.close()
    assert shutdown_calls == 1


def test_single_instance_lock_prevents_duplicate_server(tmp_path: Path) -> None:
    from doc2lecture.server.instance_lock import InstanceAlreadyRunningError, SingleInstanceLock

    lock1 = SingleInstanceLock(tmp_path, host="127.0.0.1", port=18765)
    lock2 = SingleInstanceLock(tmp_path, host="127.0.0.1", port=18765)
    lock1.acquire(replace=False, check_port=False)
    try:
        assert lock1.meta_path.exists()
        with pytest.raises(InstanceAlreadyRunningError, match="已有 Doc2Lecture Web 实例"):
            lock2.acquire(replace=False, check_port=False)
    finally:
        lock1.release()

    # After release, second instance can acquire cleanly
    lock2.acquire(replace=False, check_port=False)
    lock2.release()


def test_local_timezone_timestamps_in_logs_and_state(tmp_path: Path) -> None:
    """All runtime logs, incidents, heartbeats, and state files must use the host's local timezone."""
    from datetime import datetime
    import logging

    from doc2lecture.engine.batch_queue import BatchQueueState
    from doc2lecture.engine.observability import RuntimeHeartbeat, _LocalIsoFormatter, record_incident
    from doc2lecture.engine.state import local_now_iso
    from doc2lecture.server.jobs import JobRecord

    expected_offset = datetime.now().astimezone().utcoffset()

    def _assert_local_iso(ts: str) -> None:
        dt = datetime.fromisoformat(ts)
        assert dt.tzinfo is not None
        assert dt.utcoffset() == expected_offset

    _assert_local_iso(local_now_iso())

    inc = record_incident("tz_check", "verify local tz", log_dir=tmp_path)
    _assert_local_iso(inc["timestamp"])

    hb = RuntimeHeartbeat(heartbeat_path=tmp_path / "hb.json")
    snap = hb.build_snapshot()
    _assert_local_iso(snap["started_at"])
    _assert_local_iso(snap["updated_at"])
    _assert_local_iso(snap["last_progress_at"])

    q = BatchQueueState(project_id="tz_proj", lesson_ids=["L001"])
    q.save(tmp_path)
    _assert_local_iso(q.created_at)
    _assert_local_iso(q.updated_at)

    log_file = tmp_path / "job_tz.log"
    rec = JobRecord(job_id="JOB-TZ01", scope_key="lesson:tz_proj:L001", title="TZ", log_file=str(log_file))
    rec.log("hello local time")
    _assert_local_iso(rec.updated_at)
    assert rec.logs[-1].startswith(f"[{rec.updated_at[11:19]}] ")
    persisted = log_file.read_text(encoding="utf-8").strip()
    assert persisted.startswith(f"[{rec.updated_at}] hello local time")

    fmt = _LocalIsoFormatter(fmt="%(asctime)s %(message)s")
    lr = logging.LogRecord("test", logging.INFO, __file__, 1, "msg", (), None)
    formatted_ts = fmt.formatTime(lr)
    _assert_local_iso(formatted_ts)


@pytest.mark.asyncio
async def test_llm_client_hot_reload_and_client_pool_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing LLMConfig between calls swaps model/endpoint/key/effort live while reusing pooled clients."""
    created_clients: list[dict[str, Any]] = []
    call_log: list[dict[str, Any]] = []

    class _FakeAsyncOpenAI:
        def __init__(self, *, api_key: str, base_url: str, timeout: Any, max_retries: int = 0) -> None:
            self.api_key = api_key
            self.base_url = base_url
            self.closed = False
            created_clients.append({"api_key": api_key, "base_url": base_url, "inst": self})
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **kwargs: Any) -> Any:
            call_log.append({"api_key": self.api_key, "base_url": self.base_url, **kwargs})
            return _fake_chat_response("<svg>ok</svg>", model=str(kwargs["model"]), pt=120, ct=40)

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr("doc2lecture.gateways.llm_client.AsyncOpenAI", _FakeAsyncOpenAI)
    for k in list(os.environ.keys()):
        if k.startswith(("D2L_LLM_", "D2L_VISUAL_LLM_")):
            monkeypatch.delenv(k, raising=False)

    live_cfg = [
        LLMConfig(
            base_url="https://api.deepseek.com",
            api_key="sk-old",
            default_model="deepseek-v4-pro",
            role_models={"visual_coder": "deepseek-flash"},
            reasoning_effort="low",
        )
    ]
    client = OpenAICompatClient(live_cfg[0], config_loader=lambda: live_cfg[0])
    assert len(created_clients) == 1

    # Call 1 & Call 2 with identical config reuse the exact same pooled client
    with audit_context(project_dir=tmp_path, stage="stage4", step_id="D1_render_assets", lesson_id="L001"):
        await client.complete_code("visual_coder", "sys", "usr1", expected_tag="svg")
        await client.complete_code("visual_coder", "sys", "usr2", expected_tag="svg")
    assert len(created_clients) == 1
    assert call_log[0]["model"] == "deepseek-flash"
    assert call_log[0]["api_key"] == "sk-old"
    assert call_log[0]["reasoning_effort"] == "low"

    # Hot-switch provider, model, key, and reasoning_effort mid-run
    live_cfg[0] = LLMConfig(
        base_url="https://api.minimax.cn/v1",
        api_key="sk-new",
        default_model="MiniMax-M3.1-Flash",
        role_models={"visual_coder": "MiniMax-M3.1-Flash"},
        reasoning_effort="high",
    )
    with audit_context(project_dir=tmp_path, stage="stage4", step_id="D1_render_assets", lesson_id="L001"):
        await client.complete_code("visual_coder", "sys", "usr3", expected_tag="svg")

    assert len(created_clients) == 2
    assert call_log[2]["base_url"] == "https://api.minimax.cn/v1"
    assert call_log[2]["api_key"] == "sk-new"
    assert call_log[2]["model"] == "MiniMax-M3.1-Flash"
    assert call_log[2]["reasoning_effort"] == "high"
    assert "extra_body" not in call_log[2]

    # Switching back reuses the first cached client instead of creating a third one
    live_cfg[0] = LLMConfig(
        base_url="https://api.deepseek.com",
        api_key="sk-old",
        default_model="deepseek-v4-pro",
        role_models={"visual_coder": "deepseek-flash"},
        reasoning_effort="none",
    )
    await client.complete_code("visual_coder", "sys", "usr4", expected_tag="svg")
    assert len(created_clients) == 2
    assert call_log[3]["extra_body"] == {"thinking": {"type": "disabled"}}


@pytest.mark.asyncio
async def test_llm_quota_cooldown_wakes_immediately_on_config_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When stuck in a 900s 402/429 cooldown, saving new LLM config wakes immediately and retries on new route."""
    import asyncio
    import time as _time
    from openai import APIStatusError
    from doc2lecture.config import notify_config_changed

    seen_calls: list[tuple[str, str, str]] = []
    entered_cooldown = asyncio.Event()

    class _FakeAsyncOpenAI:
        def __init__(self, *, api_key: str, base_url: str, timeout: Any, max_retries: int = 0) -> None:
            self.api_key = api_key
            self.base_url = base_url
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **kwargs: Any) -> Any:
            model = str(kwargs["model"])
            seen_calls.append((self.base_url, self.api_key, model))
            if self.api_key == "sk-empty-balance":
                entered_cooldown.set()
                req = httpx.Request("POST", f"{self.base_url}/chat/completions")
                resp = httpx.Response(402, request=req)
                raise APIStatusError("Error code: 402 - Insufficient Balance", response=resp, body={})
            return _fake_chat_response("<svg>recovered-on-new-key</svg>", model=model, pt=80, ct=30)

        async def close(self) -> None:
            return None

    monkeypatch.setattr("doc2lecture.gateways.llm_client.AsyncOpenAI", _FakeAsyncOpenAI)
    for k in list(os.environ.keys()):
        if k.startswith(("D2L_LLM_", "D2L_VISUAL_LLM_")):
            monkeypatch.delenv(k, raising=False)

    live_cfg = [
        LLMConfig(
            base_url="https://api.deepseek.com",
            api_key="sk-empty-balance",
            default_model="deepseek-v4-pro",
            quota_cooldown_initial_seconds=900.0,
            quota_cooldown_max_seconds=900.0,
            quota_max_wait_seconds=7200.0,
        )
    ]
    client = OpenAICompatClient(live_cfg[0], config_loader=lambda: live_cfg[0])

    async def _switch_config_soon() -> None:
        await asyncio.wait_for(entered_cooldown.wait(), timeout=2.0)
        await asyncio.sleep(0.05)
        live_cfg[0] = LLMConfig(
            base_url="https://api.backup.example/v1",
            api_key="sk-fresh-key",
            default_model="backup-pro",
            quota_cooldown_initial_seconds=900.0,
            quota_cooldown_max_seconds=900.0,
            quota_max_wait_seconds=7200.0,
        )
        notify_config_changed()

    t0 = _time.monotonic()
    with audit_context(project_dir=tmp_path, stage="stage2", step_id="B2_script_and_audit", lesson_id="L083"):
        # Run TWO concurrent callers hitting the same 402 lock to verify BOTH wake up and switch!
        switcher = asyncio.create_task(_switch_config_soon())
        r1, r2 = await asyncio.gather(
            client.complete_code("script_writer", "sys", "usr1", expected_tag="svg"),
            client.complete_code("script_writer", "sys", "usr2", expected_tag="svg"),
        )
        await switcher

    elapsed = _time.monotonic() - t0
    assert elapsed < 3.0, f"Expected immediate wake-up instead of 900s cooldown, took {elapsed:.2f}s"
    assert r1 == "<svg>recovered-on-new-key</svg>"
    assert r2 == "<svg>recovered-on-new-key</svg>"
    # Ensure no 1-token probe was ever sent to the dead endpoint and both succeeded on the new provider
    assert any(c == ("https://api.backup.example/v1", "sk-fresh-key", "backup-pro") for c in seen_calls)
    assert sum(1 for c in seen_calls if c[1] == "sk-fresh-key") == 2


def test_make_live_llm_config_loader_caches_and_reloads_on_project_yaml_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import time as _time
    import yaml
    from doc2lecture.config import make_live_llm_config_loader

    # Isolate from repo .env / configs and clear process LLM env vars
    monkeypatch.setattr("doc2lecture.config.get_repo_root", lambda: tmp_path)
    for k in list(os.environ.keys()):
        if k.startswith(("D2L_LLM_", "D2L_VISUAL_LLM_")):
            monkeypatch.delenv(k, raising=False)

    pdir = tmp_path / "proj_live"
    pdir.mkdir()
    cfg_file = pdir / "config.yaml"
    cfg_file.write_text(
        yaml.safe_dump({"llm": {"base_url": "https://api.one.example/v1", "default_model": "model-v1"}}),
        encoding="utf-8",
    )

    loader = make_live_llm_config_loader(project_dir=pdir)
    first = loader()
    second = loader()
    assert first is second  # Cached without re-parsing when unchanged
    assert first.default_model == "model-v1"

    _time.sleep(0.02)
    cfg_file.write_text(
        yaml.safe_dump({"llm": {"base_url": "https://api.two.example/v1", "default_model": "model-v2"}}),
        encoding="utf-8",
    )
    third = loader()
    assert third is not first
    assert third.default_model == "model-v2"
    assert third.resolve_base_url() == "https://api.two.example/v1"


def test_is_cuda_oom_or_gpu_fatal_error_classification() -> None:
    from doc2lecture.engine.batch_queue import is_cuda_oom_or_gpu_fatal_error

    class AcceleratorError(RuntimeError):
        pass

    class OutOfMemoryError(RuntimeError):
        pass

    assert is_cuda_oom_or_gpu_fatal_error(AcceleratorError("CUDA error: out of memory")) is True
    assert is_cuda_oom_or_gpu_fatal_error(
        RuntimeError("CUDA error: CUBLAS_STATUS_INTERNAL_ERROR when calling cublasGemmEx")
    ) is True
    assert is_cuda_oom_or_gpu_fatal_error(OutOfMemoryError("allocation failed")) is True

    # Chained __cause__ should also be detected
    outer = RuntimeError("Stage 3 audio pipeline failed")
    outer.__cause__ = AcceleratorError("cudaErrorMemoryAllocation: out of memory")
    assert is_cuda_oom_or_gpu_fatal_error(outer) is True

    # Ordinary lesson errors must NOT trigger GPU circuit breaker
    assert is_cuda_oom_or_gpu_fatal_error(ValueError("Asset not found")) is False
    assert is_cuda_oom_or_gpu_fatal_error(RuntimeError("Layout collision check failed")) is False


def test_batch_queue_halts_immediately_on_cuda_oom_without_burning_next_lessons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When Stage 3 hits CUDA OOM on L001, batch queue must HALT immediately and never run Stage 2 on L002/L003."""
    import time as _time
    from fastapi.testclient import TestClient
    from doc2lecture.engine.batch_queue import BatchQueueState
    from doc2lecture.engine.state import ProjectStatus
    from doc2lecture.schemas.stage1 import CurriculumChapter, CurriculumModule, CurriculumPlan, LessonPlanItem
    from doc2lecture.server.app import create_web_app

    class AcceleratorError(RuntimeError):
        pass

    monkeypatch.setenv("D2L_DISABLE_AUTO_RESUME", "1")
    monkeypatch.setattr("doc2lecture.engine.observability.get_logs_dir", lambda: tmp_path / "logs")
    monkeypatch.setattr("doc2lecture.server.app.get_logs_dir", lambda: tmp_path / "logs")

    pdir = tmp_path / "oom_demo"
    (pdir / "stage1_curriculum").mkdir(parents=True)
    ProjectStatus(project_id="oom_demo", current_stage="curriculum_approved", curriculum_approved=True).save(pdir)
    plan = CurriculumPlan(
        course_id="oom_demo",
        course_title="OOM Guard Demo",
        source_book="demo.pdf",
        modules=[
            CurriculumModule(
                module_id="MOD-001",
                module_title="Mod 1",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CCH-001",
                        chapter_title="Ch 1",
                        lessons=[
                            LessonPlanItem(lesson_id="L001", lesson_title="Lesson 1"),
                            LessonPlanItem(lesson_id="L002", lesson_title="Lesson 2"),
                            LessonPlanItem(lesson_id="L003", lesson_title="Lesson 3"),
                        ],
                    )
                ],
            )
        ],
    )
    (pdir / "stage1_curriculum" / "curriculum_plan.json").write_text(plan.model_dump_json(indent=2), encoding="utf-8")

    stage2_called: list[str] = []

    async def _fake_stage2(project_dir: Path, lesson_id: str, *args: Any, **kwargs: Any) -> Any:
        stage2_called.append(lesson_id)
        s2_dir = project_dir / "lessons" / lesson_id / "stage2_script"
        s2_dir.mkdir(parents=True, exist_ok=True)
        (s2_dir / "script_final.json").write_text("{}", encoding="utf-8")
        return None

    async def _oom_stage3(project_dir: Path, lesson_id: str, *args: Any, **kwargs: Any) -> Any:
        raise AcceleratorError("CUDA error: out of memory\nSearch for cudaErrorMemoryAllocation")

    monkeypatch.setattr("doc2lecture.server.app.run_stage2_script", _fake_stage2)
    monkeypatch.setattr("doc2lecture.server.app.run_stage3_audio_and_storyboard", _oom_stage3)

    app = create_web_app(projects_root=tmp_path)
    with TestClient(app) as client:
        resp = client.post("/api/projects/oom_demo/produce", json={"lessons": ["L001", "L002", "L003"]})
        assert resp.status_code == 200
        job_id = resp.json()["job_id"]

        deadline = _time.monotonic() + 5.0
        final_job: dict[str, Any] = {}
        while _time.monotonic() < deadline:
            jr = client.get(f"/api/jobs/{job_id}")
            assert jr.status_code == 200
            final_job = jr.json()
            if final_job["status"] in ("FAILED", "SUCCESS", "CANCELLED"):
                break
            _time.sleep(0.05)

        assert final_job["status"] == "FAILED"
        # Critical invariant: L002 and L003 NEVER ran Stage 2 (zero wasted LLM tokens!)
        assert stage2_called == ["L001"]

        bq = BatchQueueState.load(pdir)
        assert bq is not None
        assert bq.status == "HALTED"
        assert bq.auto_resume is False
        assert bq.current_lesson_id == "L001"
        assert "L001" not in bq.failed_lessons
        assert bq.remaining_lessons(include_failed=False) == ["L001", "L002", "L003"]
        assert "CUDA" in bq.halt_reason

        logs_r = client.get("/api/logs/recent")
        assert logs_r.status_code == 200
        assert any(inc["category"] == "gpu_cuda_oom" for inc in logs_r.json()["incidents"])


@pytest.mark.asyncio
async def test_stage4_repair_escalates_to_medium_reasoning_rewrites_on_repeat_and_uses_level3_template_fallback(
    tmp_path: Path,
) -> None:
    """After 1 failed repair round, Stage 4 escalates reasoning to `medium` (same model), rewrites on repeated collision,
    discards runaway truncated SVG output, and finally delivers via Level-3 zero-token deterministic template fallback."""

    class _RunawayAndStubbornLLM:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def complete_code(
            self,
            role: str,
            system_prompt: str,
            user_prompt: str,
            expected_tag: str | None = None,
            *,
            reasoning_override: str | None = None,
        ) -> str:
            self.calls.append(
                {
                    "role": role,
                    "tag": expected_tag,
                    "prompt": user_prompt,
                    "reasoning_override": reasoning_override,
                }
            )
            if expected_tag in ("html", "patch"):
                # Patch-mode repair call ignoring the SEARCH/REPLACE format and returning a full document again
                return (
                    "<!DOCTYPE html><html><body><div class='d2l-stage'><div id='cardA'>A</div>"
                    "<div id='midNote'>M</div></div><script>window.renderAt=function(t){};</script></body></html>"
                )
            # Level-2 static SVG fallback returns a 600-line truncated runaway SVG (no closing </svg>)
            repeated_nodes = "\n".join(f'  <circle cx="{i}" cy="300" r="2" fill="#CBD5E1"/>' for i in range(600))
            return (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080">\n'
                f"{repeated_nodes}\n  <rect x=\"10"
            )

    class _AlwaysCollideHtmlOkSvgMedia:
        def __init__(self) -> None:
            self.rendered_svgs: list[str] = []

        async def render_html_frames(self, **kwargs: Any) -> tuple[Path, str]:
            raise ValueError(
                "Layout collision check failed at t=14.174s: Card/badge box collision (50% overlap) "
                "between div#cardA.d2l-card (x=262, y=386, w=698, h=289) and div#midNote.mid-note (x=871, y=502, w=178, h=56)."
            )

        async def render_svg(
            self,
            lesson_id: str,
            asset_id: str,
            svg_code: str,
            project_assets_dir: Path,
        ) -> tuple[Path, str]:
            self.rendered_svgs.append(svg_code)
            out = project_assets_dir / f"{asset_id}.png"
            out.write_bytes(b"PNG_LEVEL3_TEMPLATE")
            return out, f"assets/{asset_id}.png"

    llm = _RunawayAndStubbornLLM()
    media = _AlwaysCollideHtmlOkSvgMedia()
    asset = AssetSpec(
        asset_id="ASSET-008",
        scene_ids=["SCENE-008"],
        asset_type="html_anim",
        visual_type="concept_diagram",
        title="语义冲突：图文对应失效",
        description="左右分栏展示 Agent A 重编图片编号与 Agent B 修改章节引用造成的语义冲突。",
        composition="左右分栏",
        on_screen_text=["Agent A 重编图片编号", "Agent B 修改章节引用", "合并无文本冲突", "图文对应失效"],
        knowledge_ids=["KP-CH010-047"],
        duration_ms=25620,
    )

    produced = await _produce_single_asset(
        lesson_id="L100",
        asset=asset,
        scene=None,
        timing_cues="",
        kp_lookup={},
        style_guide={},
        project_assets_dir=tmp_path / "assets",
        max_repair_rounds=2,
        fps=30,
        llm=llm,  # type: ignore[arg-type]
        media=media,  # type: ignore[arg-type]
        force=True,
        repair_reasoning_effort="medium",
    )

    # 1. HTML calls: attempt 0 (full) -> attempt 1 (patch mode, unnumbered prev_code) -> attempt 2 (medium + clean rewrite!)
    html_calls = [c for c in llm.calls if c["tag"] in ("html", "patch")]
    assert len(html_calls) == 3
    assert html_calls[0]["tag"] == "html"
    assert html_calls[0]["reasoning_override"] is None
    assert html_calls[1]["tag"] == "patch"
    assert html_calls[1]["reasoning_override"] is None
    assert "<<<<<<< SEARCH" in html_calls[1]["prompt"]
    assert "<!DOCTYPE html>" in html_calls[1]["prompt"]
    assert html_calls[2]["tag"] == "html"
    assert html_calls[2]["reasoning_override"] == "medium"
    assert "请丢弃旧布局方案并从零重构" in html_calls[2]["prompt"]
    assert "001: <!DOCTYPE html>" not in html_calls[2]["prompt"]

    # 2. Level-2 static SVG fallback: attempt 0 (none) hits runaway truncation -> attempt 1 (medium + discards broken code!)
    svg_calls = [c for c in llm.calls if c["tag"] == "svg"]
    assert len(svg_calls) == 2
    assert svg_calls[0]["reasoning_override"] is None
    assert svg_calls[1]["reasoning_override"] == "medium"
    assert "已自动丢弃残缺源码" in svg_calls[1]["prompt"]
    assert "001: <svg" not in svg_calls[1]["prompt"]

    # 3. Level-3 zero-token deterministic template fallback rescues delivery with zero failures
    assert produced.render_status == "SUCCESS"
    assert produced.asset_type == "svg"
    assert produced.staged_timeline_source_type == "image"
    assert produced.error_message.startswith("fallback_template_from_html_anim:")
    assert len(media.rendered_svgs) == 1
    assert "语义冲突：图文对应失效" in media.rendered_svgs[0]


@pytest.mark.asyncio
async def test_complete_code_reasoning_override_keeps_model_and_lifts_non_thinking_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Escalating visual_coder via reasoning_override='medium' must keep the exact model, enable thinking, and restore 128K cap."""
    from doc2lecture.stages.stage4_production import _resolve_escalated_reasoning_override

    for eff, expected in [
        ("none", "medium"),
        ("low", "medium"),
        ("medium", "medium"),
        ("high", None),
        ("max", None),
    ]:
        stub = SimpleNamespace(config=LLMConfig(reasoning_effort=eff, role_reasoning_effort={"visual_coder": eff}))
        assert _resolve_escalated_reasoning_override(stub) == expected
        # "none"/empty target means the user opted out of repair escalation entirely
        assert _resolve_escalated_reasoning_override(stub, "none") is None
        assert _resolve_escalated_reasoning_override(stub, None) is None

    cfg = LLMConfig(
        base_url="https://api.deepseek.com",
        default_model="deepseek-v4-pro",
        role_models={"visual_coder": "deepseek-flash"},
        reasoning_effort="none",
        role_reasoning_effort={"visual_coder": "none"},
        max_tokens=131072,
    )
    client = OpenAICompatClient(cfg)
    captured_kwargs: list[dict[str, Any]] = []

    async def _fake_exec(*, role: str, model: str, cfg: LLMConfig, kwargs: dict[str, Any]) -> Any:
        captured_kwargs.append(dict(kwargs))
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="```html\n<!DOCTYPE html><html></html>\n```"))]
        )

    monkeypatch.setattr(client, "_execute_completion", _fake_exec)

    await client.complete_code("visual_coder", "sys", "usr", expected_tag="html")
    await client.complete_code("visual_coder", "sys", "usr", expected_tag="html", reasoning_override="medium")

    assert len(captured_kwargs) == 2
    # Normal call: deepseek-flash, thinking disabled, 10K non-thinking runaway cap
    assert captured_kwargs[0]["model"] == "deepseek-flash"
    assert captured_kwargs[0]["max_tokens"] == 10240
    assert captured_kwargs[0].get("extra_body") == {"thinking": {"type": "disabled"}}
    # Escalated call: SAME model deepseek-flash, thinking enabled, full 128K cap restored!
    assert captured_kwargs[1]["model"] == "deepseek-flash"
    assert captured_kwargs[1]["max_tokens"] == 131072
    assert captured_kwargs[1].get("extra_body") == {"thinking": {"type": "enabled"}}
    assert captured_kwargs[1].get("reasoning_effort") in ("medium", "high")






