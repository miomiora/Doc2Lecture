"""Tests for LLM context_window configuration (32K ~ 1M), Stage 1 budget linkage, and presets."""

from __future__ import annotations

from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from doc2lecture.config import LLMConfig, PipelineConfig


def test_context_window_safe_output_ceiling_and_stage1_budgets() -> None:
    pipe = PipelineConfig()

    # 32K context shrinks output ceiling to 16K and tightens Stage 1 chunk/batch budgets
    cfg_32k = LLMConfig(context_window=32768, reasoning_effort="low")
    assert cfg_32k.effective_output_ceiling() == 16384
    assert cfg_32k.max_tokens_for_role("curriculum_architect") == 16384
    chars_32k, pages_32k, batch_32k, hier_32k = cfg_32k.stage1_effective_budgets(pipe)
    assert chars_32k == 14000 and pages_32k == 12 and batch_32k == 14 and hier_32k == 16

    # 128K default preserves baseline Stage 1 defaults and 128K ceiling
    cfg_128k = LLMConfig(context_window=131072, reasoning_effort="low")
    assert cfg_128k.effective_output_ceiling() == 131072
    assert cfg_128k.stage1_effective_budgets(pipe) == (28000, 25, 24, 28)

    # 256K / 512K / 1M expand Stage 1 chunk budgets while keeping per-request max_tokens safely <= 128K
    for ctx_val, exp_chars, exp_pages, exp_batch in (
        (262144, 56000, 50, 30),
        (524288, 110000, 95, 36),
        (1048576, 200000, 160, 40),
    ):
        cfg = LLMConfig(context_window=ctx_val, reasoning_effort="low")
        assert cfg.effective_output_ceiling() == 131072
        assert cfg.max_tokens_for_role("curriculum_architect") == 131072
        c, p, b, _ = cfg.stage1_effective_budgets(pipe)
        assert (c, p, b) == (exp_chars, exp_pages, exp_batch)

    # Explicit non-default PipelineConfig override is always respected even at 1M context
    custom_pipe = PipelineConfig(stage1_batch_target_kps=6, stage1_chapter_chunk_max_chars=12000)
    cfg_1m = LLMConfig(context_window=1048576)
    c, _, b, _ = cfg_1m.stage1_effective_budgets(custom_pipe)
    assert c == 12000 and b == 6


def test_settings_and_presets_persist_context_window_up_to_1m(tmp_path: Path, monkeypatch) -> None:
    import doc2lecture.config as cfg_mod
    import doc2lecture.server.app as server_app_mod

    fake_repo = tmp_path / "repo"
    (fake_repo / "configs").mkdir(parents=True)
    proj_dir = fake_repo / "projects" / "demo_proj"
    proj_dir.mkdir(parents=True)

    base_yaml = {
        "llm": {
            "base_url": "https://api.deepseek.com",
            "default_model": "deepseek-v4-pro",
            "context_window": 131072,
            "max_tokens": 131072,
        },
        "pipeline": {"storyboard_mode": "fast"},
    }
    (fake_repo / "configs" / "default_config.yaml").write_text(yaml.safe_dump(base_yaml), encoding="utf-8")
    (proj_dir / "config.yaml").write_text(yaml.safe_dump(base_yaml), encoding="utf-8")

    monkeypatch.setenv("D2L_DISABLE_AUTO_RESUME", "1")
    monkeypatch.setattr(cfg_mod, "_DOTENV_MANAGED_VALUES", {})
    tracked_keys = (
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
        "OPENAI_API_KEY",
    )
    for k in tracked_keys:
        monkeypatch.setenv(k, "")
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(cfg_mod, "get_repo_root", lambda: fake_repo)
    monkeypatch.setattr(server_app_mod, "get_repo_root", lambda: fake_repo)

    app = server_app_mod.create_web_app(projects_root=fake_repo / "projects")
    with TestClient(app) as client:
        # 1. Update global settings to 512K context window
        put_resp = client.put("/api/settings", json={"llm_context_window": 524288})
        assert put_resp.status_code == 200
        sdata = put_resp.json()
        assert sdata["config"]["llm"]["context_window"] == 524288
        assert sdata["config"]["llm"]["max_tokens"] == 131072

        proj_cfg = yaml.safe_load((proj_dir / "config.yaml").read_text(encoding="utf-8"))
        assert proj_cfg["llm"]["context_window"] == 524288

        # 2. Save & immediately apply a 1M preset
        preset_resp = client.post(
            "/api/settings/llm-presets",
            json={
                "name": "Gemini 1M 预设",
                "base_url": "https://openrouter.ai/api/v1",
                "default_model": "google/gemini-2.5-pro",
                "visual_model": "google/gemini-2.5-pro",
                "context_window": 1048576,
                "apply_immediately": True,
            },
        )
        assert preset_resp.status_code == 200
        pdata = preset_resp.json()
        assert pdata["preset"]["context_window"] == 1048576
        assert pdata["settings"]["config"]["llm"]["context_window"] == 1048576
        assert pdata["settings"]["config"]["llm"]["max_tokens"] == 131072
        assert pdata["settings"]["active_llm_preset_id"] == pdata["preset"]["id"]
