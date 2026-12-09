"""Tests for LLM Vision QA preset toggle, per-model circuit breaker, and Stage 4 graceful fallback."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from openai import BadRequestError
from pydantic import BaseModel

from doc2lecture.config import LLMConfig
from doc2lecture.gateways.llm_client import OpenAICompatClient, VisionUnsupportedError
from doc2lecture.schemas.common import AuditReport
from doc2lecture.schemas.stage3 import AssetSpec
from doc2lecture.stages.stage4_production import _audit_asset_visuals


class _TinyAudit(BaseModel):
    ok: bool = True


@pytest.mark.asyncio
async def test_vision_qa_circuit_breaker_and_live_model_switch_recovery(tmp_path: Path, monkeypatch) -> None:
    for k in (
        "D2L_LLM_BASE_URL",
        "D2L_LLM_MODEL",
        "D2L_LLM_MODEL_VISUAL_CODER",
        "D2L_LLM_MODEL_VISUAL_QA",
        "D2L_VISUAL_LLM_BASE_URL",
        "D2L_VISUAL_LLM_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)

    img = tmp_path / "probe.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)

    live_cfg = [
        LLMConfig(
            base_url="https://api.deepseek.com",
            api_key="sk-text",
            default_model="deepseek-flash",
            role_models={"visual_coder": "deepseek-flash"},
            reasoning_effort="none",
        )
    ]
    client = OpenAICompatClient(live_cfg[0], config_loader=lambda: live_cfg[0])
    calls: list[str] = []

    async def _fake_exec(self, *, role: str, model: str, cfg: LLMConfig, kwargs: dict[str, Any]) -> Any:
        calls.append(model)
        if model == "deepseek-flash":
            req = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
            resp = httpx.Response(400, request=req)
            raise BadRequestError("unknown variant `image_url`, expected `text`", response=resp, body=None)
        return SimpleNamespace(
            model=model,
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
            usage=SimpleNamespace(prompt_tokens=50, completion_tokens=10, total_tokens=60),
        )

    client._execute_completion = _fake_exec.__get__(client, OpenAICompatClient)

    # 1. First vision call against text-only model hits 400 and caches route unsupported
    with pytest.raises(BadRequestError):
        await client.complete_vision_structured("visual_qa", "sys", "usr", [img], _TinyAudit)
    assert calls == ["deepseek-flash"]

    # 2. Second vision call on SAME route short-circuits immediately with VisionUnsupportedError (0 HTTP calls!)
    with pytest.raises(VisionUnsupportedError):
        await client.complete_vision_structured("visual_qa", "sys", "usr", [img], _TinyAudit)
    assert calls == ["deepseek-flash"]

    # 3. Switching visual_coder model to a multimodal model immediately restores Vision QA!
    live_cfg[0] = LLMConfig(
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-vision",
        default_model="google/gemini-2.5-pro",
        role_models={"visual_coder": "google/gemini-2.5-pro"},
        reasoning_effort="none",
    )
    res = await client.complete_vision_structured("visual_qa", "sys", "usr", [img], _TinyAudit)
    assert res.ok is True
    assert calls == ["deepseek-flash", "google/gemini-2.5-pro"]


@pytest.mark.asyncio
async def test_stage4_audit_asset_visuals_gracefully_falls_back_on_errors(tmp_path: Path, monkeypatch) -> None:
    for k in (
        "D2L_LLM_MODEL_VISUAL_CODER",
        "D2L_LLM_MODEL_VISUAL_QA",
        "D2L_VISUAL_LLM_BASE_URL",
        "D2L_VISUAL_LLM_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)

    img = tmp_path / "rendered.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)

    asset = AssetSpec(
        asset_id="ASSET-001",
        asset_type="svg",
        title="测试图板",
        description="结构图",
        composition="居中双栏",
        duration_ms=8000,
    )

    cfg = LLMConfig(
        base_url="https://api.deepseek.com",
        api_key="sk-test",
        default_model="deepseek-flash",
        role_models={"visual_coder": "deepseek-flash"},
    )
    client = OpenAICompatClient(cfg)
    http_hits = {"n": 0}

    async def _fake_exec(self, *, role, model, cfg, kwargs):
        http_hits["n"] += 1
        req = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
        raise BadRequestError("This model does not support vision image input", response=httpx.Response(400, request=req), body=None)

    client._execute_completion = _fake_exec.__get__(client, OpenAICompatClient)

    # Asset 1 triggers 400 -> gracefully returns (True, "") fallback
    ok1, fb1 = await _audit_asset_visuals(asset, None, [img], client)
    assert ok1 is True and fb1 == ""
    assert http_hits["n"] == 1

    # Asset 2 hits cached circuit breaker -> returns (True, "") with ZERO additional HTTP requests!
    ok2, fb2 = await _audit_asset_visuals(asset, None, [img], client)
    assert ok2 is True and fb2 == ""
    assert http_hits["n"] == 1

    # Also verify consecutive JSON parse errors trip circuit breaker cleanly without crashing Stage 4
    cfg2 = LLMConfig(base_url="https://api.broken.example/v1", api_key="sk-b", default_model="broken-vl")
    client2 = OpenAICompatClient(cfg2)
    hits2 = {"n": 0}

    async def _bad_json_exec(self, *, role, model, cfg, kwargs):
        hits2["n"] += 1
        return SimpleNamespace(
            model=model,
            choices=[SimpleNamespace(message=SimpleNamespace(content="NOT_JSON_AT_ALL"))],
            usage=None,
        )

    client2._execute_completion = _bad_json_exec.__get__(client2, OpenAICompatClient)
    for _ in range(4):
        ok_b, _ = await _audit_asset_visuals(asset, None, [img], client2)
        assert ok_b is True
    # Tripped after 2 consecutive failures -> calls 3 & 4 skipped!
    assert hits2["n"] == 2


def test_llm_preset_toggles_enable_vision_qa_globally(tmp_path: Path, monkeypatch) -> None:
    import doc2lecture.config as cfg_mod
    import doc2lecture.server.app as server_app_mod

    fake_repo = tmp_path / "repo"
    (fake_repo / "configs").mkdir(parents=True)
    proj_dir = fake_repo / "projects" / "p_vqa"
    proj_dir.mkdir(parents=True)
    base_yaml = {
        "llm": {"base_url": "https://api.deepseek.com", "default_model": "deepseek-v4-pro"},
        "pipeline": {"enable_vision_qa": False, "storyboard_mode": "fast"},
    }
    (fake_repo / "configs" / "default_config.yaml").write_text(yaml.safe_dump(base_yaml), encoding="utf-8")
    (proj_dir / "config.yaml").write_text(yaml.safe_dump(base_yaml), encoding="utf-8")

    monkeypatch.setenv("D2L_DISABLE_AUTO_RESUME", "1")
    monkeypatch.setattr(cfg_mod, "_DOTENV_MANAGED_VALUES", {})
    for k in (
        "D2L_LLM_BASE_URL",
        "D2L_LLM_MODEL",
        "D2L_LLM_AUXILIARY_MODEL",
        "D2L_LLM_MODEL_VISUAL_CODER",
        "D2L_LLM_REASONING_EFFORT",
        "D2L_LLM_REASONING_EFFORT_VISUAL_CODER",
        "D2L_LLM_CONTEXT_WINDOW",
        "D2L_LLM_MAX_TOKENS",
        "D2L_LLM_API_KEY",
        "D2L_VISUAL_LLM_BASE_URL",
        "D2L_VISUAL_LLM_API_KEY",
    ):
        monkeypatch.setenv(k, "")
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(cfg_mod, "get_repo_root", lambda: fake_repo)
    monkeypatch.setattr(server_app_mod, "get_repo_root", lambda: fake_repo)

    app = server_app_mod.create_web_app(projects_root=fake_repo / "projects")
    with TestClient(app) as client:
        # 1. Create & apply a multimodal preset with enable_vision_qa=True
        r1 = client.post(
            "/api/settings/llm-presets",
            json={
                "name": "Gemini 多模态视觉预设",
                "base_url": "https://openrouter.ai/api/v1",
                "default_model": "google/gemini-2.5-pro",
                "visual_model": "google/gemini-2.5-pro",
                "context_window": 1048576,
                "enable_vision_qa": True,
                "apply_immediately": True,
            },
        )
        assert r1.status_code == 200
        assert r1.json()["preset"]["enable_vision_qa"] is True
        assert r1.json()["settings"]["config"]["pipeline"]["enable_vision_qa"] is True
        proj_cfg1 = yaml.safe_load((proj_dir / "config.yaml").read_text(encoding="utf-8"))
        assert proj_cfg1["pipeline"]["enable_vision_qa"] is True

        # 2. Switch to text-only preset with enable_vision_qa=False -> turns Vision QA off automatically
        r2 = client.post(
            "/api/settings/llm-presets",
            json={
                "name": "DeepSeek 纯文本预设",
                "base_url": "https://api.deepseek.com",
                "default_model": "deepseek-v4-pro",
                "visual_model": "deepseek-flash",
                "context_window": 131072,
                "enable_vision_qa": False,
                "apply_immediately": True,
            },
        )
        assert r2.status_code == 200
        assert r2.json()["preset"]["enable_vision_qa"] is False
        assert r2.json()["settings"]["config"]["pipeline"]["enable_vision_qa"] is False
        proj_cfg2 = yaml.safe_load((proj_dir / "config.yaml").read_text(encoding="utf-8"))
        assert proj_cfg2["pipeline"]["enable_vision_qa"] is False


def test_vision_qa_image_compression_downscales_1080p_png_and_keeps_fallback(tmp_path: Path) -> None:
    import base64
    import io
    from PIL import Image
    from doc2lecture.gateways.llm_client import _encode_vision_image_data_url

    # 1. Real 1920x1080 PNG -> downscaled <=1024px JPEG data URL with dramatically smaller payload
    png_path = tmp_path / "frame_1080p.png"
    img = Image.new("RGB", (1920, 1080), (250, 248, 245))
    # Paint varied geometric bands so PNG isn't trivially 1-color
    px = img.load()
    for y in range(0, 1080, 4):
        for x in range(0, 1920, 4):
            px[x, y] = ((x * 7) % 255, (y * 5) % 255, ((x + y) * 3) % 255)
    img.save(png_path, format="PNG")
    orig_size = png_path.stat().st_size

    data_url = _encode_vision_image_data_url(png_path)
    assert data_url.startswith("data:image/jpeg;base64,")
    decoded = base64.b64decode(data_url.split(",", 1)[1])
    assert len(decoded) < orig_size
    with Image.open(io.BytesIO(decoded)) as out_im:
        assert out_im.size == (1024, 576)

    # 2. Non-decodable fake PNG (unit test fixture) gracefully falls back to raw PNG bytes
    fake_png = tmp_path / "fake.png"
    fake_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    fb_url = _encode_vision_image_data_url(fake_png)
    assert fb_url.startswith("data:image/png;base64,")

