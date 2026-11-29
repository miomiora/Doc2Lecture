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
    app = create_web_app(projects_root=tmp_path)
    client = TestClient(app)

    env_resp = client.get("/api/env")
    assert env_resp.status_code == 200
    env_data = env_resp.json()
    assert "llm" in env_data
    assert isinstance(env_data["components"], list)

    settings_resp = client.get("/api/settings")
    assert settings_resp.status_code == 200
    sdata = settings_resp.json()
    assert len(sdata["theme_presets"]) == 3
    assert len(sdata["voices"]) >= 3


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
