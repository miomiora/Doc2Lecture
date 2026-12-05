from __future__ import annotations

import json
import re
from pathlib import Path

import fitz
from fastapi.testclient import TestClient

from doc2lecture.schemas.stage1 import (
    CurriculumChapter,
    CurriculumModule,
    CurriculumPlan,
    LessonPlanItem,
)
from doc2lecture.schemas.stage2 import LessonScript, ScriptParagraph
from doc2lecture.schemas.stage3 import (
    AssetManifest,
    AssetSpec,
    AudioManifest,
    AudioParagraphItem,
    SceneSpec,
    Storyboard,
)
from doc2lecture.server.app import create_web_app


def _make_sample_pdf(path: Path, pages: int = 4) -> Path:
    doc = fitz.open()
    for i in range(1, pages + 1):
        page = doc.new_page()
        page.insert_text((72, 72), f"Chapter {i}: React Hooks Deep Dive Page {i}")
    doc.save(str(path))
    doc.close()
    return path


def test_spa_and_fonts_served(tmp_path: Path) -> None:
    app = create_web_app(projects_root=tmp_path)
    client = TestClient(app)

    resp = client.get("/")
    assert resp.status_code == 200
    assert '<div id="root"></div>' in resp.text
    assert "/static/assets/" in resp.text

    asset_urls = re.findall(r'/static/assets/[^"\']+', resp.text)
    assert len(asset_urls) >= 2
    for url in asset_urls:
        r = client.get(url)
        assert r.status_code == 200, f"Asset missing: {url}"

    font_resp = client.get("/fonts/NotoSansSC-VF.ttf")
    assert font_resp.status_code == 200
    assert len(font_resp.content) > 10000


def test_settings_and_env_endpoints(tmp_path: Path) -> None:
    from doc2lecture.config import LLMConfig, mask_secret

    app = create_web_app(projects_root=tmp_path)
    client = TestClient(app)

    env_resp = client.get("/api/env")
    assert env_resp.status_code == 200
    env_data = env_resp.json()
    assert "llm" in env_data
    assert isinstance(env_data["components"], list)
    assert isinstance(env_data["missing_models"], list)

    settings_resp = client.get("/api/settings")
    assert settings_resp.status_code == 200
    sdata = settings_resp.json()
    assert len(sdata["theme_presets"]) == 3
    assert len(sdata["voices"]) >= 3
    assert "llm_secrets" in sdata
    assert sdata["config"]["llm"]["api_key"] is None
    assert sdata["config"]["llm"]["visual_api_key"] is None

    # Verify independent visual_coder base_url + API key routing and fallback
    dual_cfg = LLMConfig(
        base_url="https://api.deepseek.com",
        api_key="sk-primary-12345678",
        default_model="deepseek-v4-pro",
        visual_base_url="https://api.anthropic.example/v1",
        visual_api_key="sk-visual-99998888",
        role_models={"visual_coder": "claude-sonnet"},
    )
    assert dual_cfg.resolve_base_url_for_role("script_writer") == "https://api.deepseek.com"
    assert dual_cfg.resolve_api_key_for_role("script_writer") == "sk-primary-12345678"
    assert dual_cfg.resolve_base_url_for_role("visual_coder") == "https://api.anthropic.example/v1"
    assert dual_cfg.resolve_api_key_for_role("visual_coder") == "sk-visual-99998888"
    assert mask_secret("sk-primary-12345678") == "sk-p****5678"

    shared_cfg = LLMConfig(
        base_url="https://api.deepseek.com",
        api_key="sk-primary-12345678",
        visual_base_url=None,
        visual_api_key=None,
    )
    assert shared_cfg.resolve_base_url_for_role("visual_coder") == "https://api.deepseek.com"
    assert shared_cfg.resolve_api_key_for_role("visual_coder") == "sk-primary-12345678"


def test_update_settings_syncs_dotenv_and_takes_effect_immediately(tmp_path: Path, monkeypatch) -> None:
    import os
    import yaml
    import doc2lecture.config as cfg_mod
    import doc2lecture.server.app as server_app_mod

    fake_repo = tmp_path / "repo"
    (fake_repo / "configs").mkdir(parents=True, exist_ok=True)
    proj_root = fake_repo / "projects"
    existing_proj = proj_root / "existing_course"
    existing_proj.mkdir(parents=True, exist_ok=True)

    initial_yaml = {
        "llm": {
            "base_url": "https://api.deepseek.com",
            "api_key_env": "D2L_LLM_API_KEY",
            "default_model": "deepseek-v4-pro",
            "visual_base_url": None,
            "role_models": {
                "book_analyst": "deepseek-flash",
                "visual_coder": "deepseek-flash",
                "visual_qa": None,
            },
        },
        "pipeline": {"asset_concurrency": 6, "storyboard_mode": "fast"},
    }
    (fake_repo / "configs" / "default_config.yaml").write_text(
        yaml.safe_dump(initial_yaml, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    (existing_proj / "config.yaml").write_text(
        yaml.safe_dump(initial_yaml, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    (fake_repo / ".env").write_text(
        'D2L_LLM_BASE_URL=https://api.deepseek.com\n'
        'D2L_LLM_MODEL=deepseek-v4-pro\n'
        'D2L_LLM_API_KEY="sk-old-key-11112222"\n',
        encoding="utf-8",
    )

    # Isolate repo root, process env, and dotenv hot-reload tracking
    monkeypatch.setattr(cfg_mod, "get_repo_root", lambda: fake_repo)
    monkeypatch.setattr(server_app_mod, "get_repo_root", lambda: fake_repo)
    monkeypatch.setattr(cfg_mod, "_DOTENV_MANAGED_VALUES", {})
    for env_key in (
        "D2L_LLM_BASE_URL",
        "D2L_LLM_MODEL",
        "D2L_LLM_AUXILIARY_MODEL",
        "D2L_LLM_API_KEY",
        "D2L_VISUAL_LLM_BASE_URL",
        "D2L_VISUAL_LLM_API_KEY",
        "D2L_LLM_MODEL_VISUAL_CODER",
        "D2L_LLM_MODEL_BOOK_ANALYST",
    ):
        monkeypatch.delenv(env_key, raising=False)

    app = create_web_app(projects_root=proj_root)
    client = TestClient(app)

    # 1. Initial GET reflects .env values
    init_res = client.get("/api/settings")
    assert init_res.status_code == 200
    assert init_res.json()["config"]["llm"]["base_url"] == "https://api.deepseek.com"
    assert init_res.json()["config"]["llm"]["default_model"] == "deepseek-v4-pro"
    assert init_res.json()["llm_secrets"]["primary_key_masked"] == "sk-o****2222"

    # 2. Switch provider & models via PUT /api/settings -> .env, os.environ, YAML, project YAML all update
    put_res = client.put(
        "/api/settings",
        json={
            "llm_base_url": "https://api.minimax.cn/v1",
            "llm_default_model": "MiniMax-M3.1-Flash",
            "llm_api_key": "sk-new-minimax-99998888",
            "llm_visual_base_url": "https://api.visual.example/v1",
            "llm_visual_model": "claude-sonnet-4",
            "llm_visual_api_key": "sk-vis-key-77776666",
        },
    )
    assert put_res.status_code == 200, put_res.text
    updated = put_res.json()
    assert updated["config"]["llm"]["base_url"] == "https://api.minimax.cn/v1"
    assert updated["config"]["llm"]["default_model"] == "MiniMax-M3.1-Flash"
    assert updated["config"]["llm"]["visual_base_url"] == "https://api.visual.example/v1"
    assert updated["config"]["llm"]["role_models"]["visual_coder"] == "claude-sonnet-4"
    assert updated["config"]["llm"]["role_models"]["book_analyst"] is None
    assert updated["llm_secrets"]["primary_key_masked"] == "sk-n****8888"
    assert updated["llm_secrets"]["visual_key_masked"] == "sk-v****6666"

    # Verify .env file on disk was actually updated
    dotenv_text = (fake_repo / ".env").read_text(encoding="utf-8")
    assert 'D2L_LLM_BASE_URL="https://api.minimax.cn/v1"' in dotenv_text
    assert 'D2L_LLM_MODEL="MiniMax-M3.1-Flash"' in dotenv_text
    assert 'D2L_LLM_API_KEY="sk-new-minimax-99998888"' in dotenv_text
    assert 'D2L_VISUAL_LLM_BASE_URL="https://api.visual.example/v1"' in dotenv_text
    assert 'D2L_LLM_MODEL_VISUAL_CODER="claude-sonnet-4"' in dotenv_text
    assert 'D2L_VISUAL_LLM_API_KEY="sk-vis-key-77776666"' in dotenv_text

    # Verify /api/env immediately reports new URL and models (not stale DeepSeek!)
    env_res = client.get("/api/env")
    assert env_res.status_code == 200
    detail = env_res.json()["llm"]["detail"]
    assert "MiniMax-M3.1-Flash" in detail
    assert "https://api.minimax.cn/v1" in detail
    assert "claude-sonnet-4" in detail
    assert "https://api.visual.example/v1" in detail
    assert "deepseek" not in detail.lower()

    # Verify existing project config also cleared stale book_analyst: deepseek-flash
    proj_cfg = cfg_mod.load_app_config(project_dir=existing_proj)
    assert proj_cfg.llm.resolve_base_url() == "https://api.minimax.cn/v1"
    assert proj_cfg.llm.model_for_role("book_analyst") == "MiniMax-M3.1-Flash"
    assert proj_cfg.llm.model_for_role("visual_coder") == "claude-sonnet-4"
    assert proj_cfg.llm.resolve_base_url_for_role("visual_coder") == "https://api.visual.example/v1"
    assert proj_cfg.llm.resolve_api_key_for_role("visual_coder") == "sk-vis-key-77776666"

    # 3. Clearing visual overrides removes them from .env & os.environ and falls back to primary
    clear_res = client.put(
        "/api/settings",
        json={
            "llm_visual_base_url": "",
            "llm_visual_model": "",
            "clear_visual_api_key": True,
        },
    )
    assert clear_res.status_code == 200
    cleared = clear_res.json()
    assert cleared["config"]["llm"]["visual_base_url"] is None
    assert cleared["config"]["llm"]["role_models"]["visual_coder"] is None
    assert cleared["llm_secrets"]["visual_key_configured"] is False
    assert "D2L_VISUAL_LLM_BASE_URL" not in os.environ
    assert "D2L_LLM_MODEL_VISUAL_CODER" not in os.environ
    assert "D2L_VISUAL_LLM_API_KEY" not in os.environ

    fallback_cfg = cfg_mod.load_app_config(project_dir=existing_proj)
    assert fallback_cfg.llm.resolve_base_url_for_role("visual_coder") == "https://api.minimax.cn/v1"
    assert fallback_cfg.llm.model_for_role("visual_coder") == "MiniMax-M3.1-Flash"
    assert fallback_cfg.llm.resolve_api_key_for_role("visual_coder") == "sk-new-minimax-99998888"

    # 4. Manual .env edits on disk hot-reload without restarting server
    (fake_repo / ".env").write_text(
        'D2L_LLM_BASE_URL="https://api.manual-edit.example/v1"\n'
        'D2L_LLM_MODEL="manual-model-x"\n'
        'D2L_LLM_API_KEY="sk-new-minimax-99998888"\n',
        encoding="utf-8",
    )
    reloaded = cfg_mod.load_app_config(project_dir=existing_proj)
    assert reloaded.llm.resolve_base_url() == "https://api.manual-edit.example/v1"
    assert reloaded.llm.model_for_role("default") == "manual-model-x"


def test_multi_source_project_and_full_stage_manual_editing(tmp_path: Path) -> None:
    app = create_web_app(projects_root=tmp_path)
    client = TestClient(app)

    pdf_file = _make_sample_pdf(tmp_path / "book.pdf", pages=4)
    md_bytes = "# 补充笔记\n\nReact 的 useEffect 在渲染提交之后异步执行。\n".encode("utf-8")

    # 1. Create multi-source project (sliced PDF 2-3 + MD + pasted text)
    create_resp = client.post(
        "/api/projects",
        data={
            "project_id": "demo_tsx_course",
            "execution_mode": "semi_auto",
            "storyboard_mode": "fast",
            "file_specs_json": json.dumps([{"start_page": 2, "end_page": 3}, {}]),
            "pasted_texts_json": json.dumps(
                [{"title": "personal_tips", "content": "# 个人避坑\n\n务必写对依赖数组。"}]
            ),
        },
        files=[
            ("files", ("book.pdf", pdf_file.read_bytes(), "application/pdf")),
            ("files", ("notes.md", md_bytes, "text/markdown")),
        ],
    )
    assert create_resp.status_code == 200, create_resp.text
    proj = create_resp.json()["project"]
    assert proj["project_id"] == "demo_tsx_course"
    assert len(proj["source_files"]) == 3
    assert proj["total_pages"] >= 4

    list_resp = client.get("/api/projects")
    assert list_resp.status_code == 200
    assert any(p["project_id"] == "demo_tsx_course" for p in list_resp.json()["projects"])

    # 2. Seed Stage 1 curriculum plan, manually edit it, and approve
    pdir = tmp_path / "demo_tsx_course"
    s1_dir = pdir / "stage1_curriculum"
    s1_dir.mkdir(parents=True, exist_ok=True)
    plan = CurriculumPlan(
        course_id="COURSE-001",
        course_title="React Hooks 精讲",
        source_book="book.pdf",
        target_audience="前端开发者",
        modules=[
            CurriculumModule(
                module_id="MOD-001",
                module_title="核心 Hooks",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CCH-001",
                        chapter_title="状态与副作用",
                        lessons=[
                            LessonPlanItem(
                                lesson_id="L001",
                                lesson_title="useEffect 原理",
                                duration_minutes=10,
                                learning_objectives=["理解 useEffect 执行时机"],
                                knowledge_points=["KP-CH001-001"],
                            )
                        ],
                    )
                ],
            )
        ],
    )
    (s1_dir / "curriculum_plan.json").write_text(plan.model_dump_json(indent=2), encoding="utf-8")

    edited_plan = plan.model_dump()
    edited_plan["modules"][0]["chapters"][0]["lessons"][0]["lesson_title"] = "useEffect 深度剖析（手动修订）"
    cur_resp = client.put("/api/projects/demo_tsx_course/curriculum", json={"curriculum_plan": edited_plan})
    assert cur_resp.status_code == 200, cur_resp.text

    app_resp = client.post("/api/projects/demo_tsx_course/approve", json={"lessons": ["L001"]})
    assert app_resp.status_code == 200
    assert app_resp.json()["approved_lessons"] == ["L001"]

    # 3. Lesson Studio: mode switch + Stage 2 manual script edit
    mode_resp = client.post(
        "/api/projects/demo_tsx_course/lessons/L001/mode",
        json={"execution_mode": "auto", "storyboard_mode": "pro"},
    )
    assert mode_resp.status_code == 200
    assert mode_resp.json()["lesson_status"]["execution_mode"] == "auto"
    assert mode_resp.json()["lesson_status"]["storyboard_mode"] == "pro"

    script = LessonScript(
        lesson_id="L001",
        title="useEffect 深度剖析",
        version=1,
        paragraphs=[
            ScriptParagraph(
                paragraph_id="P-001",
                segment_title="开场引入",
                related_knowledge_ids=["KP-CH001-001"],
                narration="大家好，今天我们用白板彻底讲清 useEffect 的执行时机。",
                teaching_purpose="引入 Render 与 Commit 两个阶段的概念",
                visual_hint="白板流程图展示 Render 与 Commit 阶段",
            )
        ],
    )
    s2_resp = client.put(
        "/api/projects/demo_tsx_course/lessons/L001/script",
        json={"script": script.model_dump()},
    )
    assert s2_resp.status_code == 200, s2_resp.text
    assert s2_resp.json()["version"] == 2

    # 4. Stage 3 manual storyboard edit + timeline recompile
    s3_dir = pdir / "lessons" / "L001" / "stage3_audio_storyboard"
    s3_dir.mkdir(parents=True, exist_ok=True)
    audio_m = AudioManifest(
        lesson_id="L001",
        total_duration_ms=4200,
        combined_audio_path=str(s3_dir / "narration.wav"),
        paragraphs=[
            AudioParagraphItem(
                paragraph_id="P-001",
                narration=script.paragraphs[0].narration,
                audio_path=str(s3_dir / "P-001.wav"),
                start_ms=0,
                end_ms=4200,
                duration_ms=4200,
                gap_after_ms=0,
            )
        ],
    )
    (s3_dir / "audio_manifest.json").write_text(audio_m.model_dump_json(indent=2), encoding="utf-8")

    sb = Storyboard(
        lesson_id="L001",
        mode="fast",
        total_audio_ms=4200,
        scenes=[
            SceneSpec(
                scene_id="SCENE-001",
                sequence=1,
                paragraph_ids=["P-001"],
                knowledge_ids=["KP-CH001-001"],
                narration=script.paragraphs[0].narration,
                audio_start_ms=0,
                audio_end_ms=4200,
                visual_type="comparison",
                visual_purpose="Render 与 Commit 时序对比",
                visual_description="用左右双栏对比 Render 和 Commit 阶段",
                composition="左右双栏流程对比",
                on_screen_text=["Render", "Commit", "useEffect"],
                asset_ids=["ASSET-001"],
            )
        ],
    )
    am = AssetManifest(
        lesson_id="L001",
        assets=[
            AssetSpec(
                asset_id="ASSET-001",
                scene_ids=["SCENE-001"],
                asset_type="svg",
                visual_type="comparison",
                title="Render 与 Commit 时序对比",
                description="用左右双栏对比 Render 和 Commit 阶段",
                composition="左右双栏流程对比",
                on_screen_text=["Render", "Commit", "useEffect"],
                width=1920,
                height=1080,
                duration_ms=4200,
            )
        ],
    )
    s3_resp = client.put(
        "/api/projects/demo_tsx_course/lessons/L001/storyboard",
        json={"storyboard": sb.model_dump(), "asset_manifest": am.model_dump()},
    )
    assert s3_resp.status_code == 200, s3_resp.text
    assert s3_resp.json()["timeline_validation"]["is_valid"] is True

    # 5. Stage 4 source inspection + validation rejection on illegal SVG
    s4_assets = pdir / "lessons" / "L001" / "stage4_production" / "assets"
    s4_assets.mkdir(parents=True, exist_ok=True)
    svg_code = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080"><rect width="1920" height="1080" fill="#FAF8F5"/></svg>'
    (s4_assets / "ASSET-001.svg").write_text(svg_code, encoding="utf-8")

    src_resp = client.get("/api/projects/demo_tsx_course/lessons/L001/assets/ASSET-001/source")
    assert src_resp.status_code == 200
    assert src_resp.json()["code"] == svg_code

    bad_resp = client.put(
        "/api/projects/demo_tsx_course/lessons/L001/assets/ASSET-001/source",
        json={"code": "<div>not an svg</div>", "recompose": False},
    )
    assert bad_resp.status_code == 422

    # 6. Full lesson detail payload check
    detail_resp = client.get("/api/projects/demo_tsx_course/lessons/L001")
    assert detail_resp.status_code == 200
    d = detail_resp.json()
    assert d["lesson_meta"]["lesson_title"] == "useEffect 深度剖析（手动修订）"
    assert d["stage_flags"]["stage2_done"] is True
    assert d["stage2"]["script_final"]["version"] == 2

    # 7. Project detail exposes live Stage 1 intermediate fields (steps, book_structure, chapter_progress)
    (s1_dir / "book_structure.json").write_text(
        json.dumps(
            {
                "book_title": "React Hooks 实战",
                "core_thread": "Hooks 状态与副作用模型",
                "total_pages": 4,
                "chapters": [
                    {"chapter_id": "CH-001", "title": "第1章 Hooks 基础", "start_pdf_page": 1, "end_pdf_page": 2},
                    {"chapter_id": "CH-002", "title": "第2章 useEffect 深入", "start_pdf_page": 3, "end_pdf_page": 4},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (s1_dir / "chapters").mkdir(parents=True, exist_ok=True)
    (s1_dir / "chapters" / "CH-001_knowledge.json").write_text(
        json.dumps({"chapter_id": "CH-001", "knowledge_points": [{"knowledge_id": "KP-1"}, {"knowledge_id": "KP-2"}]}),
        encoding="utf-8",
    )
    pdetail = client.get("/api/projects/demo_tsx_course")
    assert pdetail.status_code == 200
    pd = pdetail.json()
    assert "A0_parse_pdf" in pd["steps"]
    assert pd["book_structure"]["book_title"] == "React Hooks 实战"
    assert len(pd["chapter_progress"]) == 2
    assert pd["chapter_progress"][0]["status"] == "SUCCESS"
    assert pd["chapter_progress"][0]["kp_count"] == 2
    assert pd["chapter_progress"][1]["status"] == "PENDING"

    ch_kp_resp = client.get("/api/projects/demo_tsx_course/chapters/CH-001/knowledge")
    assert ch_kp_resp.status_code == 200
    assert len(ch_kp_resp.json()["knowledge_points"]) == 2

    page_resp = client.get("/api/projects/demo_tsx_course/pages?page=1")
    assert page_resp.status_code == 200
    assert page_resp.json()["page"]["pdf_page"] == 1

    # Non-existent job cancel returns 404 cleanly
    cancel_missing = client.post("/api/jobs/JOB-DOESNOTEXIST/cancel")
    assert cancel_missing.status_code == 404

    # 8. Audit issue status toggle (accept / reopen)
    from doc2lecture.schemas.common import AuditIssue, AuditReport, AuditVerdict, Severity

    audit = AuditReport(
        stage="stage1_curriculum",
        target_id="demo_tsx_course",
        round_index=1,
        verdict=AuditVerdict.PASS,
        summary="整体良好，仅 1 条建议",
        issues=[
            AuditIssue(
                issue_id="AUD-001",
                severity=Severity.SUGGESTION,
                issue_type="curriculum_structure_error",
                description="建议延长 L001 时长并补充对比图",
                target_ids=["L001"],
                related_knowledge_ids=["KP-CH001-001"],
                recommended_action="将 L001 延长至 15 分钟",
            )
        ],
    )
    (s1_dir / "curriculum_audit.json").write_text(audit.model_dump_json(indent=2), encoding="utf-8")

    st_resp = client.post(
        "/api/projects/demo_tsx_course/audit/issues/AUD-001/status",
        json={"status": "accepted"},
    )
    assert st_resp.status_code == 200
    assert st_resp.json()["curriculum_audit"]["issues"][0]["status"] == "accepted"

    reopen_resp = client.post(
        "/api/projects/demo_tsx_course/audit/issues/AUD-001/status",
        json={"status": "open"},
    )
    assert reopen_resp.status_code == 200
    assert reopen_resp.json()["curriculum_audit"]["issues"][0]["status"] == "open"


def test_auto_and_semi_auto_mode_progression_and_live_switching(tmp_path: Path, monkeypatch) -> None:
    import time
    from doc2lecture.engine.gates import GateError
    from doc2lecture.engine.state import LessonStatus
    from doc2lecture.schemas.common import AuditReport, AuditVerdict
    from doc2lecture.schemas.stage1 import CoverageReport, CoverageTierStat
    import doc2lecture.server.app as server_app_mod

    app = create_web_app(projects_root=tmp_path)
    client = TestClient(app)

    # Create project in semi_auto mode
    create_resp = client.post(
        "/api/projects",
        data={
            "project_id": "auto_mode_proj",
            "execution_mode": "semi_auto",
            "storyboard_mode": "fast",
            "file_specs_json": "[]",
            "pasted_texts_json": json.dumps([{"title": "notes.md", "content": "# 第一章\n\nAgent 基础知识。"}]),
        },
    )
    assert create_resp.status_code == 200, create_resp.text
    pdir = tmp_path / "auto_mode_proj"
    s1_dir = pdir / "stage1_curriculum"
    s1_dir.mkdir(parents=True, exist_ok=True)

    plan = CurriculumPlan(
        course_id="COURSE-AUTO",
        course_title="Agent 自动化测试课",
        source_book="notes.md",
        target_audience="工程师",
        modules=[
            CurriculumModule(
                module_id="MOD-001",
                module_title="核心",
                chapters=[
                    CurriculumChapter(
                        chapter_id="CCH-001",
                        chapter_title="基础",
                        lessons=[
                            LessonPlanItem(
                                lesson_id="L001",
                                lesson_title="自动课一",
                                duration_minutes=10,
                                learning_objectives=["掌握自动流程"],
                                knowledge_points=["KP-CH001-001"],
                            ),
                            LessonPlanItem(
                                lesson_id="L002",
                                lesson_title="半自动课二",
                                duration_minutes=10,
                                learning_objectives=["掌握半自动步进"],
                                knowledge_points=["KP-CH001-001"],
                            ),
                            LessonPlanItem(
                                lesson_id="L003",
                                lesson_title="中途切自动课三",
                                duration_minutes=10,
                                learning_objectives=["掌握中途切模式"],
                                knowledge_points=["KP-CH001-001"],
                            ),
                        ],
                    )
                ],
            )
        ],
    )
    (s1_dir / "curriculum_plan.json").write_text(plan.model_dump_json(indent=2), encoding="utf-8")

    calls: list[tuple[str, str, bool]] = []
    switch_l003_during_s2 = {"enabled": False}

    async def fake_stage1(project_dir, cfg, llm, **kwargs):
        (project_dir / "stage1_curriculum" / "curriculum_plan.json").write_text(
            plan.model_dump_json(indent=2), encoding="utf-8"
        )
        cov = CoverageReport(
            core=CoverageTierStat(total=1, mapped=1, coverage_rate=1.0),
            important=CoverageTierStat(total=0, mapped=0, coverage_rate=1.0),
            supplementary=CoverageTierStat(total=0, mapped=0, coverage_rate=1.0),
            overall=CoverageTierStat(total=1, mapped=1, coverage_rate=1.0),
            dag_is_acyclic=True,
        )
        audit = AuditReport(stage="stage1_curriculum", target_id="auto_mode_proj", round_index=1, verdict=AuditVerdict.PASS, summary="ok")
        calls.append(("stage1", "PROJECT", True))
        return plan, cov, audit

    async def fake_stage2(project_dir, lesson_id, cfg, llm, **kwargs):
        s2_dir = project_dir / "lessons" / lesson_id / "stage2_script"
        s2_dir.mkdir(parents=True, exist_ok=True)
        (s2_dir / "script_final.json").write_text("{}", encoding="utf-8")
        calls.append(("stage2", lesson_id, False))
        # Simulate user switching L003 from semi_auto -> auto while Stage 2 is running
        if lesson_id == "L003" and switch_l003_during_s2["enabled"]:
            ls = LessonStatus.load_or_create("auto_mode_proj", "L003", project_dir / "lessons" / "L003")
            ls.execution_mode = "auto"
            ls.save(project_dir / "lessons" / "L003")

    async def fake_stage3(project_dir, lesson_id, cfg, llm, media, **kwargs):
        s3_dir = project_dir / "lessons" / lesson_id / "stage3_audio_storyboard"
        s3_dir.mkdir(parents=True, exist_ok=True)
        (s3_dir / "audio_manifest.json").write_text("{}", encoding="utf-8")
        (s3_dir / "narration.wav").write_bytes(b"RIFF")
        accept_audio = bool(kwargs.get("accept_audio_review", False))
        mode_ov = str(kwargs.get("mode_override") or "fast")
        force_ov = bool(kwargs.get("force", False))
        calls.append(("stage3", lesson_id, accept_audio))
        if not accept_audio:
            raise GateError("C1_audio_manual_review", ["English term mismatch: Bash"])
        (s3_dir / "storyboard.json").write_text(
            json.dumps({"mode": mode_ov, "force_seen": force_ov}),
            encoding="utf-8",
        )

    async def fake_stage4(project_dir, lesson_id, cfg, llm, media, **kwargs):
        delivery = project_dir / "lessons" / lesson_id / "stage4_production" / "delivery"
        delivery.mkdir(parents=True, exist_ok=True)
        (delivery / "lesson.mp4").write_bytes(b"MP4")
        calls.append(("stage4", lesson_id, False))

    monkeypatch.setattr(server_app_mod, "run_stage1_curriculum", fake_stage1)
    monkeypatch.setattr(server_app_mod, "run_stage2_script", fake_stage2)
    monkeypatch.setattr(server_app_mod, "run_stage3_audio_and_storyboard", fake_stage3)
    monkeypatch.setattr(server_app_mod, "run_stage4_production", fake_stage4)

    def _wait_job(job_id: str) -> dict:
        for _ in range(80):
            r = client.get(f"/api/jobs/{job_id}")
            assert r.status_code == 200
            data = r.json()
            if data["status"] not in ("PENDING", "RUNNING"):
                return data
            time.sleep(0.02)
        raise AssertionError(f"Job {job_id} timed out")

    # 1. Single lesson AUTO mode: must complete Stage 2 -> 3 (bypassing manual_review!) -> 4 in ONE click
    r1 = client.post(
        "/api/projects/auto_mode_proj/lessons/L001/run",
        json={"action": "run_all", "execution_mode": "auto", "storyboard_mode": "fast"},
    )
    assert r1.status_code == 200
    j1 = _wait_job(r1.json()["job_id"])
    assert j1["status"] == "SUCCESS", j1
    assert (pdir / "lessons" / "L001" / "stage4_production" / "delivery" / "lesson.mp4").exists()
    assert ("stage3", "L001", True) in calls

    # 1b. Upgrade delivered Fast lesson L001 -> Pro without forcing TTS (force=False, skips Stage 2 & reuses audio!)
    calls_before_upgrade = len(calls)
    r1_up = client.post(
        "/api/projects/auto_mode_proj/lessons/L001/run",
        json={"action": "run_all", "execution_mode": "auto", "storyboard_mode": "pro", "force": False},
    )
    assert r1_up.status_code == 200
    j1_up = _wait_job(r1_up.json()["job_id"])
    assert j1_up["status"] == "SUCCESS", j1_up
    upgrade_calls = calls[calls_before_upgrade:]
    assert not any(c[0] == "stage2" for c in upgrade_calls)
    assert ("stage3", "L001", True) in upgrade_calls
    assert ("stage4", "L001", False) in upgrade_calls
    sb_after = json.loads((pdir / "lessons" / "L001" / "stage3_audio_storyboard" / "storyboard.json").read_text(encoding="utf-8"))
    assert sb_after["mode"] == "pro" and sb_after["force_seen"] is False

    # 2. Single lesson SEMI_AUTO mode: pauses at Stage 2 -> Stage 3A -> Stage 3B -> finishes Stage 4
    r2a = client.post(
        "/api/projects/auto_mode_proj/lessons/L002/run",
        json={"action": "run_all", "execution_mode": "semi_auto"},
    )
    j2a = _wait_job(r2a.json()["job_id"])
    assert j2a["status"] == "PAUSED_FOR_REVIEW"
    assert j2a["result"]["stage"] == "stage2"

    # Clicking run_all again advances past Stage 2 (no stuck loop!) and pauses at Stage 3A manual_review
    r2b = client.post(
        "/api/projects/auto_mode_proj/lessons/L002/run",
        json={"action": "run_all", "execution_mode": "semi_auto"},
    )
    j2b = _wait_job(r2b.json()["job_id"])
    assert j2b["status"] == "PAUSED_FOR_REVIEW"
    assert j2b["result"].get("needs_audio_review") is True

    # Confirm audio -> finishes Stage 3B and pauses at Stage 3B gate
    r2c = client.post(
        "/api/projects/auto_mode_proj/lessons/L002/run",
        json={"action": "run_stage3", "execution_mode": "semi_auto", "accept_audio_review": True},
    )
    j2c = _wait_job(r2c.json()["job_id"])
    assert j2c["status"] == "PAUSED_FOR_REVIEW"
    assert j2c["result"]["stage"] == "stage3"

    # Final step -> advances to Stage 4 and delivers MP4
    r2d = client.post(
        "/api/projects/auto_mode_proj/lessons/L002/run",
        json={"action": "run_all", "execution_mode": "semi_auto"},
    )
    j2d = _wait_job(r2d.json()["job_id"])
    assert j2d["status"] == "SUCCESS"
    assert (pdir / "lessons" / "L002" / "stage4_production" / "delivery" / "lesson.mp4").exists()

    # 3. Mid-flight live mode switch: L003 starts in semi_auto, switches to auto during Stage 2 -> straight to MP4!
    switch_l003_during_s2["enabled"] = True
    r3 = client.post(
        "/api/projects/auto_mode_proj/lessons/L003/run",
        json={"action": "run_all", "execution_mode": "semi_auto"},
    )
    j3 = _wait_job(r3.json()["job_id"])
    assert j3["status"] == "SUCCESS", j3
    assert (pdir / "lessons" / "L003" / "stage4_production" / "delivery" / "lesson.mp4").exists()

    # 4. Project-level mode switch + Stage 1 full-auto pipeline from start to finish
    pm = client.post(
        "/api/projects/auto_mode_proj/mode",
        json={"execution_mode": "auto", "apply_to_lessons": True},
    )
    assert pm.status_code == 200
    assert pm.json()["execution_mode"] == "auto"

    # Remove L001 mp4 and verify Stage 1 auto_produce runs Stage 1 -> auto-approves -> produces L001 automatically
    (pdir / "lessons" / "L001" / "stage4_production" / "delivery" / "lesson.mp4").unlink()
    rs1 = client.post("/api/projects/auto_mode_proj/stage1/run", json={"force": False, "auto_produce": True})
    assert rs1.status_code == 200
    js1 = _wait_job(rs1.json()["job_id"])
    assert js1["status"] == "SUCCESS", js1
    assert "L001" in js1["result"]["delivered_lessons"]
    assert (pdir / "lessons" / "L001" / "stage4_production" / "delivery" / "lesson.mp4").exists()

    # 5. Project deletion removes project directory cleanly and disappears from project list
    del_resp = client.delete("/api/projects/auto_mode_proj")
    assert del_resp.status_code == 200
    assert del_resp.json()["deleted_project_id"] == "auto_mode_proj"
    assert not pdir.exists()
    assert not any(p["project_id"] == "auto_mode_proj" for p in client.get("/api/projects").json()["projects"])
    assert client.delete("/api/projects/auto_mode_proj").status_code == 404
