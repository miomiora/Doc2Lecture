"""Tests for online TTS/ASR providers, audio pipeline integration, and Web UI settings global propagation."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import httpx
import numpy as np
import pytest
import soundfile as sf
import yaml
from fastapi.testclient import TestClient

from asr_service.online import OnlineASREngine
from doc2lecture.config import ASRConfig, LLMConfig, TTSConfig
from doc2lecture.server.app import create_web_app
from tts_service.online import OnlineTTSEngine


def _make_wav_bytes(duration_s: float = 0.4, sr: int = 24000) -> bytes:
    t = np.linspace(0, duration_s, int(sr * duration_s), endpoint=False, dtype=np.float32)
    wave = (0.15 * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)
    buf = io.BytesIO()
    sf.write(buf, wave, sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_online_tts_openai_compat_dashscope_and_minimax(tmp_path: Path, monkeypatch) -> None:
    wav_bytes = _make_wav_bytes(0.35, 24000)
    captured_requests: list[tuple[str, dict]] = []

    # 1. OpenAI-compatible TTS with automatic wav->mp3 fallback on HTTP 400
    def _openai_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append((str(request.url), body))
        if body.get("response_format") == "wav":
            return httpx.Response(400, json={"error": {"message": "wav unsupported, use mp3"}})
        return httpx.Response(200, content=wav_bytes, headers={"content-type": "audio/wav"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_openai_handler)) as client:
        tts_cfg = TTSConfig(
            provider="openai_compat",
            base_url="https://api.siliconflow.cn/v1",
            model="FunAudioLLM/CosyVoice2-0.5B",
            online_voice="FunAudioLLM/CosyVoice2-0.5B:alex",
            api_key="sk-sf-test",
            speed=1.15,
            response_format="wav",
        )
        engine = OnlineTTSEngine(tts_cfg, http_client=client)
        out_wav = tmp_path / "openai_out.wav"
        durs = await engine.synthesize_batch([("测试在线语音合成。", out_wav)], apply_pronunciation_dict=False)
        assert out_wav.exists() and out_wav.stat().st_size > 44
        assert durs[out_wav] > 200
        assert captured_requests[0][0].endswith("/audio/speech")
        assert captured_requests[0][1]["response_format"] == "wav"
        assert captured_requests[1][1]["response_format"] == "mp3"
        assert captured_requests[1][1]["speed"] == 1.15

        ok, detail = await engine.ping()
        assert ok is True
        assert "openai_compat" in detail

    # 2. DashScope Qwen3-TTS (URL download flow)
    ds_payloads: list[dict] = []

    def _dashscope_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            ds_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "request_id": "req-1",
                    "output": {"finish_reason": "stop", "audio": {"url": "https://cdn.example/out.wav", "data": ""}},
                },
            )
        return httpx.Response(200, content=wav_bytes, headers={"content-type": "audio/wav"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_dashscope_handler)) as client:
        ds_cfg = TTSConfig(
            provider="dashscope",
            base_url="https://dashscope.aliyuncs.com/api/v1",
            model="qwen3-tts-flash",
            voice_id="teacher_01",
            api_key="sk-ds-test",
        )
        engine = OnlineTTSEngine(ds_cfg, http_client=client)
        out_ds = tmp_path / "dashscope_out.wav"
        await engine.synthesize_batch([("欢迎学习智能体课程。", out_ds)], apply_pronunciation_dict=False)
        assert out_ds.exists() and out_ds.stat().st_size > 44
        assert ds_payloads[0]["input"]["voice"] == "Serena"
        assert ds_payloads[0]["input"]["language_type"] == "Chinese"

    # 3. MiniMax T2A v2 (hex audio flow)
    mm_payloads: list[dict] = []

    def _minimax_handler(request: httpx.Request) -> httpx.Response:
        mm_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "data": {"audio": wav_bytes.hex(), "status": 2},
                "base_resp": {"status_code": 0, "status_msg": "success"},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_minimax_handler)) as client:
        mm_cfg = TTSConfig(
            provider="minimax",
            base_url="https://api.minimax.cn/v1",
            model="speech-2.8-hd",
            online_voice="presenter_male",
            api_key="sk-mm-test",
        )
        engine = OnlineTTSEngine(mm_cfg, http_client=client)
        out_mm = tmp_path / "minimax_out.wav"
        await engine.synthesize_batch([("MiniMax 语音测试。", out_mm)], apply_pronunciation_dict=False)
        assert out_mm.exists() and out_mm.stat().st_size > 44
        assert mm_payloads[0]["output_format"] == "hex"
        assert mm_payloads[0]["voice_setting"]["voice_id"] == "presenter_male"


@pytest.mark.asyncio
async def test_online_asr_verbose_downgrade_dashscope_and_disabled(tmp_path: Path) -> None:
    wav_path = tmp_path / "sample.wav"
    wav_path.write_bytes(_make_wav_bytes(1.0, 16000))

    # 1. OpenAI-compatible verbose_json with words -> FULL alignment
    def _verbose_words_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).endswith("/audio/transcriptions")
        return httpx.Response(
            200,
            json={
                "text": "大家好欢迎学习ReAct",
                "language": "zh",
                "words": [
                    {"word": "大家好", "start": 0.0, "end": 0.35},
                    {"word": "欢迎学习", "start": 0.35, "end": 0.72},
                    {"word": "ReAct", "start": 0.72, "end": 0.98},
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_verbose_words_handler)) as client:
        asr = OnlineASREngine(
            ASRConfig(provider="openai_compat", base_url="https://api.openai.com/v1", model="whisper-1", api_key="sk-oai"),
            http_client=client,
        )
        asr_res, al_res = await asr.transcribe_and_align(wav_path, "大家好，欢迎学习 ReAct")
        assert "ReAct" in asr_res["text"]
        assert al_res["alignment_status"] == "FULL"
        assert len(al_res["words"]) == 3
        assert al_res["words"][0]["start_ms"] == 0
        assert al_res["words"][2]["end_ms"] == 980

    # 2. OpenAI-compatible endpoint rejecting verbose_json -> auto downgrade to plain json
    call_count = {"n": 0}

    def _downgrade_handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        body_text = request.content.decode("utf-8", errors="ignore")
        if "verbose_json" in body_text:
            return httpx.Response(400, json={"error": {"message": "verbose_json not supported"}})
        return httpx.Response(200, json={"text": "大家好欢迎学习"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_downgrade_handler)) as client:
        asr = OnlineASREngine(
            ASRConfig(provider="openai_compat", base_url="https://api.siliconflow.cn/v1", model="FunAudioLLM/SenseVoiceSmall", api_key="sk-sf"),
            http_client=client,
        )
        asr_res, al_res = await asr.transcribe_and_align(wav_path, "大家好欢迎学习")
        assert call_count["n"] == 2
        assert asr_res["text"] == "大家好欢迎学习"
        assert al_res["alignment_status"] == "SKIPPED"
        assert asr._supports_verbose_json is False

    # 3. DashScope qwen3-asr-flash multimodal chat completions
    def _ds_asr_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == "qwen3-asr-flash"
        assert body["messages"][0]["content"][0]["type"] == "input_audio"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "欢迎来到智能体架构课"}}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_ds_asr_handler)) as client:
        asr = OnlineASREngine(
            ASRConfig(provider="dashscope", api_key="sk-ds"),
            http_client=client,
        )
        asr_res, al_res = await asr.transcribe_and_align(wav_path, "欢迎来到智能体架构课")
        assert asr_res["text"] == "欢迎来到智能体架构课"
        assert al_res["alignment_status"] == "SKIPPED"

    # 4. Disabled ASR: zero network calls
    disabled_asr = OnlineASREngine(ASRConfig(provider="disabled"))
    ok, msg = await disabled_asr.ping()
    assert ok is True and "disabled" in msg
    asr_res, al_res = await disabled_asr.transcribe_and_align(wav_path, "任意文本")
    assert asr_res.get("skipped") is True
    assert al_res["alignment_status"] == "SKIPPED"


@pytest.mark.asyncio
async def test_audio_pipeline_online_tts_disabled_asr_and_pronunciation_cache_invalidation(
    tmp_path: Path, monkeypatch
) -> None:
    import audio_processing.app as audio_mod
    import tts_service.online as online_tts_mod

    wav_bytes = _make_wav_bytes(0.5, 24000)
    synth_calls: list[list[str]] = []

    async def _fake_synth_batch(self, items, voice_id=None, language=None, apply_pronunciation_dict=True):
        synth_calls.append([t for t, _ in items])
        durs = {}
        for _, out_p in items:
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(wav_bytes)
            durs[out_p] = 500
        return durs

    monkeypatch.setattr(online_tts_mod.OnlineTTSEngine, "synthesize_batch", _fake_synth_batch)

    # First run with initial pronunciation dict
    monkeypatch.setattr(audio_mod, "_load_pronunciation_dict", lambda: {"ReAct": "Re-Act"})
    tts_cfg = TTSConfig(provider="openai_compat", model="tts-1", online_voice="alloy", api_key="sk-test")
    asr_cfg = ASRConfig(provider="disabled")

    work_dir = tmp_path / "s3"
    manifest, verify, alignments = await audio_mod.run_local_audio_pipeline(
        lesson_id="L001",
        script_items=[("P-001", "今天讲 ReAct 架构。"), ("P-002", "第二段不含该术语。")],
        work_dir=work_dir,
        gap_ms=300,
        reuse_raw=True,
        tts_config=tts_cfg,
        asr_config=asr_cfg,
    )
    assert len(synth_calls) == 1 and len(synth_calls[0]) == 2
    assert Path(manifest["combined_audio_path"]).exists()
    assert manifest["tts_provider"] == "openai_compat"
    assert manifest["asr_provider"] == "disabled"
    assert verify["transcript_recommendation"] == "accept"
    assert alignments["P-001"]["alignment_status"] == "SKIPPED"

    # Second run unchanged -> 100% raw WAV cache hit (0 new TTS calls!)
    await audio_mod.run_local_audio_pipeline(
        lesson_id="L001",
        script_items=[("P-001", "今天讲 ReAct 架构。"), ("P-002", "第二段不含该术语。")],
        work_dir=work_dir,
        gap_ms=300,
        reuse_raw=True,
        tts_config=tts_cfg,
        asr_config=asr_cfg,
    )
    assert len(synth_calls) == 1

    # Third run: update pronunciation_dict for ReAct -> ONLY P-001 is re-synthesized, P-002 stays cached!
    monkeypatch.setattr(audio_mod, "_load_pronunciation_dict", lambda: {"ReAct": "瑞艾克特"})
    await audio_mod.run_local_audio_pipeline(
        lesson_id="L001",
        script_items=[("P-001", "今天讲 ReAct 架构。"), ("P-002", "第二段不含该术语。")],
        work_dir=work_dir,
        gap_ms=300,
        reuse_raw=True,
        tts_config=tts_cfg,
        asr_config=asr_cfg,
    )
    assert len(synth_calls) == 2
    assert synth_calls[1] == ["今天讲 ReAct 架构。"]


def test_web_settings_global_propagation_online_audio_and_no_shadowing(tmp_path: Path, monkeypatch) -> None:
    import doc2lecture.config as cfg_mod
    import doc2lecture.server.app as server_app_mod

    fake_repo = tmp_path / "repo"
    (fake_repo / "configs").mkdir(parents=True, exist_ok=True)
    proj_root = fake_repo / "projects"
    legacy_proj = proj_root / "legacy_course"
    legacy_proj.mkdir(parents=True, exist_ok=True)

    initial_yaml = {
        "llm": {
            "base_url": "https://api.deepseek.com",
            "api_key_env": "D2L_LLM_API_KEY",
            "default_model": "deepseek-v4-pro",
            "role_models": {"visual_coder": "claude-sonnet-4", "visual_qa": None},
        },
        "pipeline": {
            "asset_concurrency": 6,
            "stage4_llm_concurrency": 3,
            "storyboard_mode": "fast",
            "enable_vision_qa": False,
            "max_scene_seconds_pro": 36.0,
        },
        "tts": {"voice_id": "teacher_01", "gap_ms": 480, "reuse_raw": True},
        "video": {"profile": "1080p30", "subtitle_mode": "burn", "max_subtitle_chars_per_line": 24},
    }
    (fake_repo / "configs" / "default_config.yaml").write_text(
        yaml.safe_dump(initial_yaml, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    # Legacy project copied the ENTIRE default_config.yaml
    (legacy_proj / "config.yaml").write_text(
        yaml.safe_dump(initial_yaml, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    (fake_repo / "configs" / "course_style_guide.json").write_text(
        json.dumps(
            {
                "style_id": "STYLE-LECTURE-LIGHT-01",
                "style_name": "护眼暖白纸质白板教学风格",
                "palette": {"background_primary": "#FAF8F5"},
                "layout_rules": ["全片采用护眼暖白纸质白板风格（画布底色 #FAF8F5）", "其他规则"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (fake_repo / ".env").write_text(
        'D2L_LLM_BASE_URL="https://api.deepseek.com"\n'
        'D2L_LLM_MODEL="deepseek-v4-pro"\n'
        'D2L_LLM_API_KEY="sk-deepseek-primary-1234"\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(cfg_mod, "get_repo_root", lambda: fake_repo)
    monkeypatch.setattr(server_app_mod, "get_repo_root", lambda: fake_repo)
    monkeypatch.setattr(cfg_mod, "_DOTENV_MANAGED_VALUES", {})
    for k in (
        "D2L_LLM_BASE_URL",
        "D2L_LLM_MODEL",
        "D2L_LLM_AUXILIARY_MODEL",
        "D2L_LLM_API_KEY",
        "D2L_VISUAL_LLM_BASE_URL",
        "D2L_VISUAL_LLM_API_KEY",
        "D2L_LLM_MODEL_VISUAL_CODER",
        "D2L_TTS_PROVIDER",
        "D2L_TTS_BASE_URL",
        "D2L_TTS_MODEL",
        "D2L_TTS_VOICE",
        "D2L_TTS_SPEED",
        "D2L_TTS_API_KEY",
        "D2L_ASR_PROVIDER",
        "D2L_ASR_BASE_URL",
        "D2L_ASR_MODEL",
        "D2L_ASR_LANGUAGE",
        "D2L_ASR_API_KEY",
        "OPENAI_API_KEY",
        "DASHSCOPE_API_KEY",
        "MINIMAX_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)

    app = create_web_app(projects_root=proj_root)
    client = TestClient(app)

    # 1. Update ALL Web Settings (including online TTS, disabled ASR, subtitles, vision QA, concurrency, theme)
    put_res = client.put(
        "/api/settings",
        json={
            "theme_id": "STYLE-LECTURE-SAGE-01",
            "subtitle_mode": "soft",
            "max_subtitle_chars_per_line": 20,
            "voice_id": "teacher_male",
            "gap_ms": 660,
            "storyboard_mode": "pro",
            "max_scene_seconds_pro": 42.0,
            "asset_concurrency": 8,
            "stage4_llm_concurrency": 5,
            "enable_vision_qa": True,
            "tts_provider": "openai_compat",
            "tts_base_url": "https://api.siliconflow.cn/v1",
            "tts_model": "FunAudioLLM/CosyVoice2-0.5B",
            "tts_online_voice": "FunAudioLLM/CosyVoice2-0.5B:alex",
            "tts_speed": 1.1,
            "tts_api_key": "sk-tts-secret-9988",
            "asr_provider": "disabled",
            "pronunciation_terms": {"RAG": "R-A-G"},
        },
    )
    assert put_res.status_code == 200, put_res.text
    sdata = put_res.json()

    # Never leak raw TTS/ASR API keys
    assert sdata["config"]["tts"]["api_key"] is None
    assert sdata["config"]["asr"]["api_key"] is None
    assert sdata["audio_secrets"]["tts_key_configured"] is True
    assert sdata["audio_secrets"]["tts_key_masked"] == "sk-t****9988"

    # Keys saved ONLY in .env, NOT in YAML
    assert "sk-tts-secret-9988" in (fake_repo / ".env").read_text(encoding="utf-8")
    assert "sk-tts-secret-9988" not in (fake_repo / "configs" / "default_config.yaml").read_text(encoding="utf-8")
    assert "sk-tts-secret-9988" not in (legacy_proj / "config.yaml").read_text(encoding="utf-8")

    # 2. Verify LEGACY existing project immediately picks up ALL global settings while preserving its own storyboard_mode!
    legacy_cfg = cfg_mod.load_app_config(project_dir=legacy_proj)
    assert legacy_cfg.video.subtitle_mode == "soft"
    assert legacy_cfg.video.max_subtitle_chars_per_line == 20
    assert legacy_cfg.tts.provider == "openai_compat"
    assert legacy_cfg.tts.voice_id == "teacher_male"
    assert legacy_cfg.tts.resolve_voice() == "FunAudioLLM/CosyVoice2-0.5B:alex"
    assert legacy_cfg.tts.gap_ms == 660
    assert legacy_cfg.tts.speed == 1.1
    assert legacy_cfg.asr.provider == "disabled"
    assert legacy_cfg.pipeline.enable_vision_qa is True
    assert legacy_cfg.pipeline.max_scene_seconds_pro == 42.0
    assert legacy_cfg.pipeline.asset_concurrency == 8
    assert legacy_cfg.pipeline.stage4_llm_concurrency == 5
    # Legacy project keeps its own per-project storyboard_mode ('fast'), NOT clobbered by new-project default ('pro')!
    assert legacy_cfg.pipeline.storyboard_mode == "fast"
    # visual_qa consistently falls back to visual_coder even without separate visual_base_url
    assert legacy_cfg.llm.model_for_role("visual_qa") == "claude-sonnet-4"

    # 3. Theme layout_rules[0] updated consistently (no #FAF8F5 contradiction!)
    style_on_disk = json.loads((fake_repo / "configs" / "course_style_guide.json").read_text(encoding="utf-8"))
    assert style_on_disk["style_id"] == "STYLE-LECTURE-SAGE-01"
    assert "#F4F7F4" in style_on_disk["layout_rules"][0]
    assert "#FAF8F5" not in style_on_disk["layout_rules"][0]

    # 4. /api/env reports zero missing local Qwen3 models when TTS is online & ASR is disabled!
    env_res = client.get("/api/env")
    assert env_res.status_code == 200
    env_json = env_res.json()
    assert env_json["missing_models"] == []
    assert env_json["audio_mode"] == {"tts_provider": "openai_compat", "asr_provider": "disabled"}
    comp_map = {c["id"]: c for c in env_json["components"]}
    assert comp_map["tts"]["ok"] is True
    assert "openai_compat" in comp_map["tts"]["detail"]
    assert comp_map["asr"]["ok"] is True
    assert "disabled" in comp_map["asr"]["detail"]

    # 5. Creating a new project WITHOUT explicit storyboard_mode inherits global default ('pro'),
    #    and writes ONLY minimal project override into projects/<id>/config.yaml!
    create_res = client.post(
        "/api/projects",
        data={
            "project_id": "new_online_course",
            "execution_mode": "semi_auto",
            "file_specs_json": "[]",
            "pasted_texts_json": json.dumps([{"title": "ch1.md", "content": "# 第1章\n\n测试正文。"}]),
        },
    )
    assert create_res.status_code == 200, create_res.text
    new_proj_cfg_raw = yaml.safe_load((proj_root / "new_online_course" / "config.yaml").read_text(encoding="utf-8"))
    assert new_proj_cfg_raw == {"pipeline": {"storyboard_mode": "pro"}}
    new_cfg = cfg_mod.load_app_config(project_dir=proj_root / "new_online_course")
    assert new_cfg.pipeline.storyboard_mode == "pro"
    assert new_cfg.tts.provider == "openai_compat"
    assert new_cfg.video.subtitle_mode == "soft"

    # 6. Cross-host key isolation: SiliconFlow TTS never steals DeepSeek LLM key when D2L_TTS_API_KEY is cleared
    clear_res = client.put("/api/settings", json={"clear_tts_api_key": True})
    assert clear_res.status_code == 200
    assert "D2L_TTS_API_KEY" not in os.environ
    cleared_cfg = cfg_mod.load_app_config(project_dir=proj_root / "new_online_course")
    assert cleared_cfg.tts.resolve_api_key(cleared_cfg.llm) == ""

    # Same-host reuse: MiniMax TTS reuses MiniMax LLM key cleanly when on the same domain
    same_host_llm = LLMConfig(base_url="https://api.minimax.cn/v1", api_key="sk-mm-shared")
    same_host_tts = TTSConfig(provider="minimax", base_url="https://api.minimax.cn/v1")
    assert same_host_tts.resolve_api_key(same_host_llm) == "sk-mm-shared"


def test_llm_presets_crud_one_click_apply_and_secret_isolation(tmp_path: Path, monkeypatch) -> None:
    import doc2lecture.config as cfg_mod
    import doc2lecture.server.app as server_app_mod

    fake_repo = tmp_path / "repo"
    (fake_repo / "configs").mkdir(parents=True, exist_ok=True)
    proj_root = fake_repo / "projects"
    existing_proj = proj_root / "course_a"
    existing_proj.mkdir(parents=True, exist_ok=True)

    initial_yaml = {
        "llm": {
            "base_url": "https://api.deepseek.com",
            "api_key_env": "D2L_LLM_API_KEY",
            "default_model": "deepseek-v4-pro",
            "auxiliary_model": "deepseek-flash",
            "visual_base_url": None,
            "role_models": {"visual_coder": "deepseek-flash", "visual_qa": None},
            "reasoning_effort": "none",
            "role_reasoning_effort": {"visual_coder": "none"},
            "max_tokens": 131072,
        },
        "pipeline": {"storyboard_mode": "pro"},
        "tts": {"provider": "local", "voice_id": "teacher_01"},
        "video": {"profile": "1080p30"},
    }
    (fake_repo / "configs" / "default_config.yaml").write_text(
        yaml.safe_dump(initial_yaml, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    (existing_proj / "config.yaml").write_text(
        yaml.safe_dump(initial_yaml, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    (fake_repo / ".env").write_text(
        'D2L_LLM_BASE_URL="https://api.deepseek.com"\n'
        'D2L_LLM_MODEL="deepseek-v4-pro"\n'
        'D2L_LLM_AUXILIARY_MODEL="deepseek-flash"\n'
        'D2L_LLM_MODEL_VISUAL_CODER="deepseek-flash"\n'
        'D2L_LLM_API_KEY="sk-deepseek-main-1111"\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(cfg_mod, "get_repo_root", lambda: fake_repo)
    monkeypatch.setattr(server_app_mod, "get_repo_root", lambda: fake_repo)
    monkeypatch.setattr(cfg_mod, "_DOTENV_MANAGED_VALUES", {})
    monkeypatch.setenv("D2L_DISABLE_AUTO_RESUME", "1")
    for k in (
        "D2L_LLM_BASE_URL",
        "D2L_LLM_MODEL",
        "D2L_LLM_AUXILIARY_MODEL",
        "D2L_LLM_API_KEY",
        "D2L_VISUAL_LLM_BASE_URL",
        "D2L_VISUAL_LLM_API_KEY",
        "D2L_LLM_MODEL_VISUAL_CODER",
        "D2L_LLM_REASONING_EFFORT",
        "D2L_LLM_REASONING_EFFORT_VISUAL_CODER",
        "D2L_LLM_MAX_TOKENS",
        "OPENAI_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)

    app = create_web_app(projects_root=proj_root)
    client = TestClient(app)

    # 1. Save current active DeepSeek config as Preset A (inheriting active .env key without round-tripping secret)
    res_a = client.post(
        "/api/settings/llm-presets",
        json={
            "name": "DeepSeek 主力",
            "description": "日常批量生产",
            "base_url": "https://api.deepseek.com",
            "default_model": "deepseek-v4-pro",
            "auxiliary_model": "deepseek-flash",
            "inherit_current_api_key": True,
            "visual_base_url": "",
            "visual_model": "deepseek-flash",
            "reasoning_effort": "none",
            "visual_reasoning_effort": "none",
            "max_tokens": 131072,
        },
    )
    assert res_a.status_code == 200, res_a.text
    preset_a = res_a.json()["preset"]
    assert preset_a["has_api_key"] is True
    assert preset_a["api_key_masked"] == "sk-d****1111"
    assert "api_key" not in preset_a
    assert "sk-deepseek-main-1111" not in res_a.text
    assert res_a.json()["settings"]["active_llm_preset_id"] == preset_a["id"]

    # 2. Create Preset B with distinct provider + separate visual endpoint & key, WITHOUT applying yet
    res_b = client.post(
        "/api/settings/llm-presets",
        json={
            "name": "百炼写稿 + 中转视觉",
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "default_model": "qwen3-max",
            "auxiliary_model": "qwen-plus",
            "api_key": "sk-dashscope-primary-2222",
            "visual_base_url": "https://openrouter.ai/api/v1",
            "visual_model": "anthropic/claude-sonnet-4",
            "visual_api_key": "sk-openrouter-visual-3333",
            "reasoning_effort": "low",
            "visual_reasoning_effort": "medium",
            "max_tokens": 65536,
            "apply_immediately": False,
        },
    )
    assert res_b.status_code == 200, res_b.text
    preset_b = res_b.json()["preset"]
    assert preset_b["has_api_key"] is True
    assert preset_b["has_visual_api_key"] is True
    assert "sk-dashscope-primary-2222" not in res_b.text
    assert "sk-openrouter-visual-3333" not in res_b.text
    # Active config still remains Preset A
    assert res_b.json()["settings"]["active_llm_preset_id"] == preset_a["id"]

    # 3. One-click apply Preset B -> propagates to .env, default_config.yaml, existing project config.yaml & config generation!
    gen_before = cfg_mod.get_config_generation()
    apply_b = client.post(f"/api/settings/llm-presets/{preset_b['id']}/apply")
    assert apply_b.status_code == 200, apply_b.text
    assert cfg_mod.get_config_generation() > gen_before
    apply_b_json = apply_b.json()
    assert apply_b_json["used_preset_api_key"] is True
    assert apply_b_json["used_preset_visual_api_key"] is True
    assert apply_b_json["settings"]["active_llm_preset_id"] == preset_b["id"]
    assert "sk-dashscope-primary-2222" not in apply_b.text
    assert "sk-openrouter-visual-3333" not in apply_b.text

    live_cfg_b = cfg_mod.load_app_config(project_dir=existing_proj)
    assert live_cfg_b.llm.resolve_base_url() == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert live_cfg_b.llm.default_model == "qwen3-max"
    assert live_cfg_b.llm.resolve_auxiliary_model() == "qwen-plus"
    assert live_cfg_b.llm.resolve_api_key() == "sk-dashscope-primary-2222"
    assert live_cfg_b.llm.resolve_visual_own_base_url() == "https://openrouter.ai/api/v1"
    assert live_cfg_b.llm.model_for_role("visual_coder") == "anthropic/claude-sonnet-4"
    assert live_cfg_b.llm.resolve_visual_own_api_key() == "sk-openrouter-visual-3333"
    assert live_cfg_b.llm.reasoning_effort == "low"
    assert live_cfg_b.llm.reasoning_effort_for_role("visual_coder") == "medium"
    assert live_cfg_b.llm.max_tokens == 65536
    # Never leak raw secrets into tracked YAML files
    assert "sk-dashscope-primary-2222" not in (fake_repo / "configs" / "default_config.yaml").read_text(encoding="utf-8")
    assert "sk-openrouter-visual-3333" not in (existing_proj / "config.yaml").read_text(encoding="utf-8")

    # 4. One-click switch back to Preset A -> restores DeepSeek key & clears stale D2L_VISUAL_LLM_API_KEY!
    apply_a = client.post(f"/api/settings/llm-presets/{preset_a['id']}/apply")
    assert apply_a.status_code == 200, apply_a.text
    assert apply_a.json()["settings"]["active_llm_preset_id"] == preset_a["id"]
    live_cfg_a = cfg_mod.load_app_config(project_dir=existing_proj)
    assert live_cfg_a.llm.resolve_base_url() == "https://api.deepseek.com"
    assert live_cfg_a.llm.default_model == "deepseek-v4-pro"
    assert live_cfg_a.llm.resolve_api_key() == "sk-deepseek-main-1111"
    assert live_cfg_a.llm.resolve_visual_own_base_url() is None
    assert live_cfg_a.llm.resolve_visual_own_api_key() == ""
    assert live_cfg_a.llm.reasoning_effort == "none"
    assert live_cfg_a.llm.reasoning_effort_for_role("visual_coder") == "none"
    assert live_cfg_a.llm.max_tokens == 131072

    # 5. Update Preset B name without passing keys -> preserves stored keys
    upd_b = client.put(
        f"/api/settings/llm-presets/{preset_b['id']}",
        json={
            "name": "百炼写稿 + Claude 视觉（改名）",
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "default_model": "qwen3-max",
            "auxiliary_model": "qwen-plus",
            "visual_base_url": "https://openrouter.ai/api/v1",
            "visual_model": "anthropic/claude-sonnet-4",
            "reasoning_effort": "low",
            "visual_reasoning_effort": "medium",
            "max_tokens": 65536,
        },
    )
    assert upd_b.status_code == 200, upd_b.text
    assert upd_b.json()["preset"]["name"] == "百炼写稿 + Claude 视觉（改名）"
    assert upd_b.json()["preset"]["has_api_key"] is True
    assert upd_b.json()["preset"]["has_visual_api_key"] is True

    # 6. Delete Preset B
    del_b = client.delete(f"/api/settings/llm-presets/{preset_b['id']}")
    assert del_b.status_code == 200, del_b.text
    assert len(del_b.json()["settings"]["llm_presets"]) == 1
    assert del_b.json()["settings"]["llm_presets"][0]["id"] == preset_a["id"]


@pytest.mark.asyncio
async def test_non_vision_400_does_not_disable_reasoning_param(tmp_path: Path) -> None:
    from openai import BadRequestError
    from pydantic import BaseModel

    from doc2lecture.gateways.llm_client import OpenAICompatClient

    class _DummyAudit(BaseModel):
        is_passed: bool = True

    img = tmp_path / "frame.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    cfg = LLMConfig(
        base_url="https://api.deepseek.com",
        api_key="sk-test",
        default_model="deepseek-flash",
        reasoning_effort="none",
    )
    client = OpenAICompatClient(cfg)
    calls = {"n": 0}

    async def _fake_exec(self, *, role, model, cfg, kwargs):
        calls["n"] += 1
        req = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
        resp = httpx.Response(400, request=req, json={"error": {"message": "unknown variant `image_url`, expected `text`"}})
        raise BadRequestError("unknown variant `image_url`", response=resp, body=None)

    client._execute_completion = _fake_exec.__get__(client, OpenAICompatClient)

    with pytest.raises(BadRequestError):
        await client.complete_vision_structured(
            role="visual_qa",
            system_prompt="audit",
            user_prompt="check frame",
            image_paths=[img],
            response_model=_DummyAudit,
        )

    assert calls["n"] == 1
    r_key = "https://api.deepseek.com|deepseek-flash"
    assert client._reasoning_param_supported.get(r_key, True) is True
