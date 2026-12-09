"""Unit tests for Windows runtime component detection, installer, and Web API endpoints."""

from __future__ import annotations

import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from media_common import env as env_mod
from media_common import runtime_installer as ri_mod


def test_find_ffmpeg_prefers_managed_services_data_bin(tmp_path: Path, monkeypatch) -> None:
    services_root = tmp_path / "services_data"
    bin_dir = services_root / "bin"
    bin_dir.mkdir(parents=True)
    fake_ff = bin_dir / "ffmpeg.exe"
    fake_ff.write_bytes(b"fake-ffmpeg-binary")

    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.setenv("D2L_SERVICES_DATA_ROOT", str(services_root))

    resolved = env_mod.find_ffmpeg()
    assert Path(resolved).resolve() == fake_ff.resolve()


def test_find_playwright_chromium_detects_installed_binary(tmp_path: Path, monkeypatch) -> None:
    pw_root = tmp_path / "ms-playwright"
    chrome_bin = pw_root / "chromium-1200" / "chrome-win64" / "chrome.exe"
    chrome_bin.parent.mkdir(parents=True)
    chrome_bin.write_bytes(b"fake-chrome")

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(pw_root))
    found = env_mod.find_playwright_chromium()
    assert found is not None
    assert Path(found).resolve() == chrome_bin.resolve()


def test_extract_ffmpeg_from_zip_writes_both_binaries(tmp_path: Path) -> None:
    zip_path = tmp_path / "ffmpeg-release-essentials.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("ffmpeg-7.1-essentials_build/bin/ffmpeg.exe", b"FFMPEG-PAYLOAD")
        zf.writestr("ffmpeg-7.1-essentials_build/bin/ffprobe.exe", b"FFPROBE-PAYLOAD")
        zf.writestr("ffmpeg-7.1-essentials_build/README.txt", b"ignored")

    out_bin = tmp_path / "services_data" / "bin"
    ff_exe, fp_exe = ri_mod._extract_ffmpeg_from_zip(zip_path, out_bin)
    assert ff_exe == out_bin / "ffmpeg.exe"
    assert fp_exe == out_bin / "ffprobe.exe"
    assert ff_exe.read_bytes() == b"FFMPEG-PAYLOAD"
    assert fp_exe.read_bytes() == b"FFPROBE-PAYLOAD"


def test_install_open_source_fonts_downloads_and_validates(tmp_path: Path, monkeypatch) -> None:
    fake_ttf = b"\x00\x01\x00\x00" + (b"0" * 16_000)
    downloaded_names: list[str] = []

    def _fake_download(urls, dest_path: Path, *, label: str, timeout: float = 180.0, on_bytes=None) -> str:
        downloaded_names.append(dest_path.name)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(fake_ttf)
        return urls[0]

    monkeypatch.setattr(ri_mod, "_download_with_mirrors", _fake_download)
    monkeypatch.setattr(ri_mod, "build_static_subtitle_font", lambda vf, out: (out.write_bytes(fake_ttf), True)[1])

    fonts_dir = tmp_path / "fonts"
    logs: list[tuple[str, int]] = []
    res = ri_mod.install_open_source_fonts(fonts_dir=fonts_dir, on_progress=lambda m, p: logs.append((m, p)))

    assert len(downloaded_names) == len(ri_mod.REQUIRED_FONT_SPECS)
    assert res["static_subtitle_font_ready"] is True
    assert (fonts_dir / "NotoSansSC-VF.ttf").exists()
    assert (fonts_dir / ri_mod.SUBTITLE_STATIC_FONT_NAME).exists()

    # Second run reuses all existing fonts without re-downloading
    downloaded_names.clear()
    res2 = ri_mod.install_open_source_fonts(fonts_dir=fonts_dir)
    assert downloaded_names == []
    assert len(res2["reused"]) == len(ri_mod.REQUIRED_FONT_SPECS)


def test_detect_missing_runtime_components_and_web_api(tmp_path: Path, monkeypatch) -> None:
    import doc2lecture.config as cfg_mod
    import doc2lecture.server.app as server_app_mod

    fake_repo = tmp_path / "repo"
    (fake_repo / "configs").mkdir(parents=True)
    monkeypatch.setenv("D2L_DISABLE_AUTO_RESUME", "1")
    monkeypatch.setenv("D2L_SERVICES_DATA_ROOT", str(tmp_path / "empty_services_data"))
    monkeypatch.setenv("D2L_MODELS_ROOT", str(tmp_path / "empty_models"))
    monkeypatch.setattr(cfg_mod, "get_repo_root", lambda: fake_repo)
    monkeypatch.setattr(server_app_mod, "get_repo_root", lambda: fake_repo)

    monkeypatch.setattr(ri_mod, "detect_missing_runtime_components", lambda: ["ffmpeg", "fonts", "remotion"])

    called_targets: list[list[str]] = []

    async def _fake_install(targets=None, *, on_progress=None):
        called_targets.append(list(targets or []))
        if on_progress:
            on_progress("mock installing...", 50)
            on_progress("mock done", 100)
        return {
            "installed": list(targets or []),
            "details": {},
            "missing_runtime_components": [],
            "message": "done",
        }

    monkeypatch.setattr(ri_mod, "install_runtime_components", _fake_install)

    app = server_app_mod.create_web_app(projects_root=fake_repo / "projects")
    with TestClient(app) as client:
        env_resp = client.get("/api/env")
        assert env_resp.status_code == 200
        env_data = env_resp.json()
        assert env_data["missing_runtime_components"] == ["ffmpeg", "fonts", "remotion"]

        inst_resp = client.post(
            "/api/env/install-runtime",
            json={"components": ["ffmpeg", "fonts", "remotion"]},
        )
        assert inst_resp.status_code == 200
        job_id = inst_resp.json()["job_id"]

        deadline = time.monotonic() + 5.0
        final_job = None
        while time.monotonic() < deadline:
            jr = client.get(f"/api/jobs/{job_id}").json()
            if jr["status"] in ("SUCCESS", "FAILED", "CANCELLED"):
                final_job = jr
                break
            time.sleep(0.05)

        assert final_job is not None
        assert final_job["status"] == "SUCCESS"
        assert called_targets == [["ffmpeg", "fonts", "remotion"]]


def test_inspect_and_detect_missing_remotion_deps(tmp_path: Path, monkeypatch) -> None:
    fake_repo = tmp_path / "repo"
    scripts_dir = fake_repo / "src" / "motion_render" / "workbuddy" / "scripts"
    (scripts_dir / "bin").mkdir(parents=True)
    (scripts_dir / "wb.mjs").write_text("// wb", encoding="utf-8")
    (scripts_dir / "bin" / "wb.mjs").write_text("// dev wb", encoding="utf-8")
    (scripts_dir / "package.json").write_text('{"name":"workbuddy"}', encoding="utf-8")

    monkeypatch.setattr(ri_mod, "find_node", lambda: "C:/nodejs/node.exe")
    monkeypatch.setattr(ri_mod, "find_npm", lambda: "C:/nodejs/npm.cmd")
    monkeypatch.setattr(ri_mod, "get_binary_version", lambda _b: "ffmpeg 7.1")
    monkeypatch.setattr(ri_mod, "is_playwright_package_installed", lambda: True)
    monkeypatch.setattr(ri_mod, "find_chrome", lambda: "C:/Chrome/chrome.exe")
    fonts_dir = tmp_path / "fonts"
    fonts_dir.mkdir()
    for fname in ("NotoSansSC-VF.ttf", "Google-Inter-opsz-wght-.ttf", "Google-JetBrainsMono-wght-.ttf"):
        (fonts_dir / fname).write_bytes(b"font")
    monkeypatch.setattr(ri_mod, "find_fonts_dir", lambda: fonts_dir)

    info = ri_mod.inspect_workbuddy_remotion_deps(repo_root=fake_repo)
    assert info["ok"] is False
    assert info["missing_packages"] == ["@babel/parser", "@babel/traverse", "npm"]
    assert info["installable"] is True
    assert ri_mod.detect_missing_runtime_components(repo_root=fake_repo) == ["remotion"]

    # After installing the 3 packages, both inspect and detect should report ready
    for pkg in ("@babel/parser", "@babel/traverse", "npm"):
        pkg_json = scripts_dir / "node_modules" / Path(*pkg.split("/")) / "package.json"
        pkg_json.parent.mkdir(parents=True, exist_ok=True)
        pkg_json.write_text('{"name": "' + pkg + '"}', encoding="utf-8")

    info2 = ri_mod.inspect_workbuddy_remotion_deps(repo_root=fake_repo)
    assert info2["ok"] is True
    assert info2["missing_packages"] == []
    assert info2["installable"] is False
    assert ri_mod.detect_missing_runtime_components(repo_root=fake_repo) == []


def test_install_remotion_deps_runs_npm_and_validates(tmp_path: Path, monkeypatch) -> None:
    scripts_dir = tmp_path / "scripts"
    (scripts_dir / "bin").mkdir(parents=True)
    (scripts_dir / "wb.mjs").write_text("// wb", encoding="utf-8")
    (scripts_dir / "bin" / "wb.mjs").write_text("// dev wb", encoding="utf-8")
    (scripts_dir / "package.json").write_text('{"name":"workbuddy"}', encoding="utf-8")

    monkeypatch.setattr(ri_mod, "find_node", lambda: str(tmp_path / "node.exe"))
    monkeypatch.setattr(ri_mod, "find_npm", lambda: str(tmp_path / "npm.cmd"))

    calls: list[list[str]] = []

    class _FakeCompleted:
        returncode = 0
        stdout = "added 10 packages"
        stderr = ""

    def _fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        cwd = Path(kwargs["cwd"])
        for pkg in ("@babel/parser", "@babel/traverse", "npm"):
            pj = cwd / "node_modules" / Path(*pkg.split("/")) / "package.json"
            pj.parent.mkdir(parents=True, exist_ok=True)
            pj.write_text('{"name":"' + pkg + '"}', encoding="utf-8")
        return _FakeCompleted()

    monkeypatch.setattr(ri_mod.subprocess, "run", _fake_run)

    res = ri_mod.install_remotion_deps(scripts_dir=scripts_dir)
    assert res["reused"] is False
    assert set(res["installed_packages"]) == {"@babel/parser", "@babel/traverse", "npm"}
    assert len(calls) == 1
    assert calls[0][1:5] == ["install", "--omit=dev", "--no-audit", "--no-fund"]

    # Second run reuses installed packages without invoking npm again
    res2 = ri_mod.install_remotion_deps(scripts_dir=scripts_dir)
    assert res2["reused"] is True
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_stage4_preflight_fails_fast_before_any_llm_call_when_remotion_missing(
    tmp_path: Path, monkeypatch
) -> None:
    from doc2lecture.config import AppConfig
    from doc2lecture.gateways.media_gateway import LocalMediaRuntime, MediaEnvironmentError
    from doc2lecture.schemas.stage2 import LessonScript, LessonSpec, RelatedKnowledgePack, ScriptParagraph
    from doc2lecture.schemas.stage3 import (
        AssetManifest,
        AssetSpec,
        AudioManifest,
        AudioParagraphItem,
        SceneSpec,
        Storyboard,
        TransitionSpec,
    )
    from doc2lecture.stages.stage4_production import run_stage4_production

    pdir = tmp_path / "proj_preflight"
    ldir = pdir / "lessons" / "L001"
    s2 = ldir / "stage2_script"
    s3 = ldir / "stage3_audio_storyboard"
    s2.mkdir(parents=True)
    s3.mkdir(parents=True)

    spec = LessonSpec(
        course_id="COURSE-1",
        course_title="测试课程",
        module_id="MOD-001",
        curriculum_chapter_id="CCH-001",
        lesson_id="L001",
        lesson_title="测试课",
        duration_minutes=5,
        knowledge_points=["KP-1"],
    )
    script = LessonScript(
        lesson_id="L001",
        title="测试课",
        paragraphs=[
            ScriptParagraph(
                paragraph_id="P-001",
                segment_title="导入",
                related_knowledge_ids=["KP-1"],
                narration="第一段讲解。",
                teaching_purpose="说明核心机制",
            )
        ],
    )
    rel_kp = RelatedKnowledgePack(lesson_id="L001", target_knowledge=[], prerequisite_knowledge=[])
    audio_m = AudioManifest(
        lesson_id="L001",
        narration_wav_path=str(s3 / "narration.wav"),
        total_duration_ms=8000,
        paragraphs=[
            AudioParagraphItem(
                paragraph_id="P-001",
                wav_path=str(s3 / "P-001.wav"),
                duration_ms=8000,
                start_ms=0,
                end_ms=8000,
                status="SUCCESS",
            )
        ],
    )
    sb = Storyboard(
        lesson_id="L001",
        mode="pro",
        total_audio_ms=8000,
        scenes=[
            SceneSpec(
                scene_id="SC-001",
                sequence=1,
                paragraph_ids=["P-001"],
                knowledge_ids=["KP-1"],
                narration="第一段讲解。",
                audio_start_ms=0,
                audio_end_ms=8000,
                visual_type="concept_diagram",
                visual_purpose="概念演示",
                visual_description="动效演示",
                composition="单卡布局",
                on_screen_text=["概念演示"],
                asset_ids=["ASSET-001"],
                transition_out=TransitionSpec(type="cut", duration_ms=0),
            )
        ],
    )
    manifest = AssetManifest(
        lesson_id="L001",
        assets=[
            AssetSpec(
                asset_id="ASSET-001",
                scene_ids=["SC-001"],
                asset_type="remotion_motion",
                visual_type="concept_diagram",
                title="概念演示",
                description="动效演示",
                composition="单卡布局",
                on_screen_text=["概念演示"],
                knowledge_ids=["KP-1"],
                duration_ms=8000,
                width=1920,
                height=1080,
            )
        ],
    )

    (s2 / "lesson_spec.json").write_text(spec.model_dump_json(), encoding="utf-8")
    (s2 / "script_final.json").write_text(script.model_dump_json(), encoding="utf-8")
    (s2 / "related_knowledge.json").write_text(rel_kp.model_dump_json(), encoding="utf-8")
    (s3 / "audio_manifest.json").write_text(audio_m.model_dump_json(), encoding="utf-8")
    (s3 / "storyboard.json").write_text(sb.model_dump_json(), encoding="utf-8")
    (s3 / "asset_manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")

    class _StrictZeroCallLLM:
        calls = 0

        async def complete_code(self, *args, **kwargs):
            self.calls += 1
            raise AssertionError("LLM must NOT be called when Stage 4 preflight fails!")

    runtime = LocalMediaRuntime()

    async def _fake_health():
        return {
            "ffmpeg": (True, "ffmpeg 7.1"),
            "ffprobe": (True, "ffprobe 7.1"),
            "chrome/playwright": (True, "C:/Chrome/chrome.exe"),
            "open-source-fonts": (True, "Noto Sans SC"),
            "tts": (True, "ok"),
            "asr": (True, "ok"),
            "remotion-workbuddy": (False, "缺少 Remotion 引擎 Node 依赖（@babel/parser, @babel/traverse, npm）"),
        }

    monkeypatch.setattr(runtime, "check_all_health", _fake_health)
    llm = _StrictZeroCallLLM()

    with pytest.raises(MediaEnvironmentError) as exc_info:
        await run_stage4_production(pdir, "L001", AppConfig(), llm, runtime)  # type: ignore[arg-type]

    assert "remotion-workbuddy" in exc_info.value.missing_components
    assert exc_info.value.stage == "stage4"
    assert llm.calls == 0

    # Fast mode (require_remotion=False) must NOT be blocked when only remotion-workbuddy is missing
    health_ok = await runtime.ensure_stage4_environment(require_remotion=False)
    assert health_ok["ffmpeg"][0] is True
    await runtime.close()


@pytest.mark.asyncio
async def test_stage4_remotion_env_error_aborts_without_llm_repair_loop(tmp_path: Path) -> None:
    from doc2lecture.gateways.media_gateway import MediaEnvironmentError, is_remotion_environment_error
    from doc2lecture.schemas.stage3 import AssetSpec
    from doc2lecture.stages.stage4_production import _produce_single_asset

    # Normal TSX module import error during `wb render` must NOT be misclassified as an env error
    assert (
        is_remotion_environment_error(
            RuntimeError("wb render failed (exit=1): Module not found: Error: Can't resolve 'nonexistent-lib' in scene-0.tsx"),
            during_create=False,
        )
        is False
    )
    assert (
        is_remotion_environment_error(
            RuntimeError(
                'wb create failed (exit=1): {"ok": false, "error": "Cannot find package \'@babel/parser\' imported from ..."}'
            ),
            during_create=True,
        )
        is True
    )

    valid_tsx = """
import React from 'react';
import { AbsoluteFill, useCurrentFrame, useVideoConfig, interpolate } from 'remotion';

export const Scene: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const opacity = interpolate(frame, [0, Math.round(fps * 0.5)], [0, 1], { extrapolateRight: 'clamp' });
  return (
    <AbsoluteFill style={{ backgroundColor: '#FAF8F5', padding: 64, fontFamily: 'Noto Sans SC, Inter, sans-serif' }}>
      <div style={{ opacity, fontSize: 48, color: '#1E293B', fontWeight: 700 }}>核心机制</div>
    </AbsoluteFill>
  );
};
export default Scene;
"""

    class _OneShotLLM:
        calls = 0

        async def complete_code(self, *args, **kwargs):
            self.calls += 1
            return valid_tsx

    class _MissingBabelMedia:
        async def render_remotion_motion(self, **kwargs):
            raise RuntimeError(
                'wb create failed (exit=1): {"ok": false, "error": "Cannot find package \'@babel/parser\' imported from C:\\\\Code\\\\Doc2Lecture\\\\src"}'
            )

        async def render_svg(self, **kwargs):
            raise AssertionError("Should NOT fall back to SVG when Remotion environment is broken")

    asset = AssetSpec(
        asset_id="ASSET-012",
        scene_ids=["SC-012"],
        asset_type="remotion_motion",
        visual_type="concept_diagram",
        title="动效镜头",
        description="演示动效",
        composition="主卡布局",
        on_screen_text=["核心机制"],
        knowledge_ids=["KP-1"],
        duration_ms=6000,
        width=1920,
        height=1080,
    )
    llm = _OneShotLLM()
    with pytest.raises(MediaEnvironmentError):
        await _produce_single_asset(
            lesson_id="L001",
            asset=asset,
            scene=None,
            timing_cues="",
            kp_lookup={},
            style_guide={},
            project_assets_dir=tmp_path / "assets",
            max_repair_rounds=3,
            fps=30,
            llm=llm,  # type: ignore[arg-type]
            media=_MissingBabelMedia(),  # type: ignore[arg-type]
            force=True,
            enable_deterministic_card_templates=False,
            skip_env_preflight=True,
        )

    # Exactly 1 initial TSX generation; 0 repair attempts and 0 SVG fallback LLM calls
    assert llm.calls == 1


@pytest.mark.asyncio
async def test_stage3_preflight_fails_fast_when_tts_or_ffmpeg_missing(tmp_path: Path, monkeypatch) -> None:
    from doc2lecture.config import AppConfig
    from doc2lecture.gateways.media_gateway import LocalMediaRuntime, MediaEnvironmentError
    from doc2lecture.schemas.stage2 import LessonScript, RelatedKnowledgePack, ScriptParagraph
    from doc2lecture.stages.stage3_audio_storyboard import run_stage3_audio_and_storyboard

    pdir = tmp_path / "proj_s3"
    ldir = pdir / "lessons" / "L001"
    s2 = ldir / "stage2_script"
    s2.mkdir(parents=True)
    script = LessonScript(
        lesson_id="L001",
        title="测试课",
        paragraphs=[
            ScriptParagraph(
                paragraph_id="P-001",
                segment_title="导入",
                related_knowledge_ids=["KP-1"],
                narration="讲解正文。",
                teaching_purpose="说明核心概念",
            )
        ],
    )
    (s2 / "script_final.json").write_text(script.model_dump_json(), encoding="utf-8")
    (s2 / "related_knowledge.json").write_text(
        RelatedKnowledgePack(lesson_id="L001", target_knowledge=[], prerequisite_knowledge=[]).model_dump_json(),
        encoding="utf-8",
    )

    runtime = LocalMediaRuntime()

    async def _fake_health():
        return {
            "ffmpeg": (False, "Not found (ffmpeg)"),
            "ffprobe": (True, "ffprobe 7.1"),
            "chrome/playwright": (True, "chrome"),
            "open-source-fonts": (True, "fonts"),
            "tts": (False, "本地 Qwen3-TTS weights missing"),
            "asr": (True, "disabled"),
            "remotion-workbuddy": (True, "ok"),
        }

    async def _fail_if_called(**kwargs):
        raise AssertionError("run_audio_pipeline must NOT run when Stage 3 preflight fails!")

    monkeypatch.setattr(runtime, "check_all_health", _fake_health)
    monkeypatch.setattr(runtime, "run_audio_pipeline", _fail_if_called)

    with pytest.raises(MediaEnvironmentError) as exc_info:
        await run_stage3_audio_and_storyboard(pdir, "L001", AppConfig(), None, runtime)  # type: ignore[arg-type]

    assert exc_info.value.stage == "stage3"
    assert set(exc_info.value.missing_components) == {"ffmpeg", "tts"}
    await runtime.close()


def test_batch_queue_halts_immediately_on_media_environment_error(tmp_path: Path, monkeypatch) -> None:
    import doc2lecture.config as cfg_mod
    import doc2lecture.engine.observability as obs_mod
    import doc2lecture.server.app as server_app_mod
    from doc2lecture.engine.batch_queue import BatchQueueState
    from doc2lecture.engine.state import ProjectStatus
    from doc2lecture.gateways.media_gateway import MediaEnvironmentError
    from doc2lecture.schemas.stage1 import CurriculumChapter, CurriculumModule, CurriculumPlan, LessonPlanItem

    fake_repo = tmp_path / "repo"
    (fake_repo / "configs").mkdir(parents=True)
    monkeypatch.setenv("D2L_DISABLE_AUTO_RESUME", "1")
    monkeypatch.setattr(cfg_mod, "get_repo_root", lambda: fake_repo)
    monkeypatch.setattr(server_app_mod, "get_repo_root", lambda: fake_repo)
    monkeypatch.setattr(obs_mod, "get_logs_dir", lambda: tmp_path / "logs")

    pdir = fake_repo / "projects" / "env_halt_proj"
    s1_dir = pdir / "stage1_curriculum"
    s1_dir.mkdir(parents=True)
    plan = CurriculumPlan(
        course_id="COURSE-1",
        course_title="测试课程",
        source_book="test.pdf",
        modules=[
            CurriculumModule(
                module_id="MOD-001",
                module_title="模块 1",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CCH-001",
                        chapter_title="章节 1",
                        lessons=[
                            LessonPlanItem(lesson_id="L001", lesson_title="第一课", knowledge_points=["KP-1"]),
                            LessonPlanItem(lesson_id="L002", lesson_title="第二课", knowledge_points=["KP-2"]),
                        ],
                    )
                ],
            )
        ],
    )
    (s1_dir / "curriculum_plan.json").write_text(plan.model_dump_json(), encoding="utf-8")
    pst = ProjectStatus(project_id="env_halt_proj", curriculum_approved=True, approved_lessons=["L001", "L002"])
    pst.save(pdir)

    seen_lessons: list[tuple[str, str]] = []

    async def fake_stage2(project_dir, lesson_id, cfg, llm, **kwargs):
        seen_lessons.append(("stage2", lesson_id))
        s2 = project_dir / "lessons" / lesson_id / "stage2_script"
        s2.mkdir(parents=True, exist_ok=True)
        (s2 / "script_final.json").write_text("{}", encoding="utf-8")

    async def fake_stage3(project_dir, lesson_id, cfg, llm, media, **kwargs):
        seen_lessons.append(("stage3", lesson_id))
        s3 = project_dir / "lessons" / lesson_id / "stage3_audio_storyboard"
        s3.mkdir(parents=True, exist_ok=True)
        (s3 / "audio_manifest.json").write_text("{}", encoding="utf-8")
        (s3 / "narration.wav").write_bytes(b"RIFF")
        (s3 / "storyboard.json").write_text('{"mode": "pro"}', encoding="utf-8")

    async def fake_stage4(project_dir, lesson_id, cfg, llm, media, **kwargs):
        seen_lessons.append(("stage4", lesson_id))
        raise MediaEnvironmentError(
            "Stage 4 缺少 Remotion 引擎依赖（@babel/parser）",
            missing_components=["remotion-workbuddy"],
            stage="stage4",
        )

    monkeypatch.setattr(server_app_mod, "run_stage2_script", fake_stage2)
    monkeypatch.setattr(server_app_mod, "run_stage3_audio_and_storyboard", fake_stage3)
    monkeypatch.setattr(server_app_mod, "run_stage4_production", fake_stage4)

    app = server_app_mod.create_web_app(projects_root=fake_repo / "projects")
    with TestClient(app) as client:
        resp = client.post(
            "/api/projects/env_halt_proj/produce",
            json={"lessons": ["L001", "L002"], "storyboard_mode": "pro"},
        )
        assert resp.status_code == 200
        job_id = resp.json()["job_id"]

        deadline = time.monotonic() + 5.0
        final_job = None
        while time.monotonic() < deadline:
            jr = client.get(f"/api/jobs/{job_id}").json()
            if jr["status"] in ("SUCCESS", "FAILED", "CANCELLED"):
                final_job = jr
                break
            time.sleep(0.05)

        assert final_job is not None
        assert final_job["status"] == "FAILED"

    # L002 must NEVER be started after L001 hit a MediaEnvironmentError
    assert ("stage2", "L002") not in seen_lessons
    assert ("stage3", "L002") not in seen_lessons
    assert ("stage4", "L002") not in seen_lessons

    bq = BatchQueueState.load(pdir)
    assert bq is not None
    assert bq.status == "HALTED"
    assert bq.auto_resume is False
    assert bq.current_lesson_id == "L001"
    assert "L001" not in bq.failed_lessons
    assert "remotion-workbuddy" in bq.halt_reason
