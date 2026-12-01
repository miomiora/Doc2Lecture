"""Unit tests for LLM timeout retry, quota cooldown auto-resume, token audit ledger, and Stage 4 isolation."""

from __future__ import annotations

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


