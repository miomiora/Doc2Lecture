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
