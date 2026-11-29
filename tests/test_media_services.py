"""Unit & contract tests for local media microservices (8016, 8012, 8020, 8021, 8022, 8023)."""

from __future__ import annotations

from pathlib import Path

import pytest

from audio_processing.app import _compute_cer, _find_term_mismatches
from media_common.env import escape_ffmpeg_filter_path, safe_resolve_under
from tts_service.app import _apply_pronunciation, _detect_language
from video_production.app import (
    TimelineAudio,
    TimelineDoc,
    TimelineScene,
    TimelineSource,
    TransitionSpec,
    _build_ass_filter,
    _srt_to_ass,
    _validate_timeline,
)


def test_safe_resolve_under_blocks_traversal(tmp_path: Path) -> None:
    ok = safe_resolve_under(tmp_path, "L001/video/lesson.mp4")
    assert ok == (tmp_path / "L001" / "video" / "lesson.mp4").resolve()
    with pytest.raises(ValueError, match="escapes"):
        safe_resolve_under(tmp_path, "../outside.mp4")


def test_escape_ffmpeg_filter_path() -> None:
    escaped = escape_ffmpeg_filter_path(Path("C:/code/Doc2Lecture/work/sub.ass"))
    assert r"\:" in escaped
    assert "\\" not in escaped.replace(r"\:", "")


def test_tts_helpers() -> None:
    assert _detect_language("你好世界 ReAct") == "Chinese"
    assert _detect_language("Hello world ReAct") == "English"
    out = _apply_pronunciation("ReAct 和 RAG 的架构", {"ReAct": "Re-Act", "RAG": "R-A-G"})
    assert out == "Re-Act 和 R-A-G 的架构"


def test_audio_verification_helpers() -> None:
    assert _compute_cer("大家好，欢迎来到课程。", "大家好欢迎来到课程") == 0.0
    mismatches = _find_term_mismatches("P-001", "ReAct 结合 MCP 工具调用", "瑞克结合MCP工具调用")
    assert len(mismatches) == 1
    assert mismatches[0]["expected_term"] == "ReAct"


def test_srt_to_ass_conversion(tmp_path: Path) -> None:
    srt = tmp_path / "demo.srt"
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:02,500\n第一行测试字幕\n\n2\n00:00:02,500 --> 00:00:05,000\n第二行测试字幕\n",
        encoding="utf-8",
    )
    ass = tmp_path / "demo.ass"
    count = _srt_to_ass(srt, ass, width=1920, height=1080)
    assert count == 2
    content = ass.read_text(encoding="utf-8")
    assert "Noto Sans SC" in content and ",44," in content
    assert "Microsoft YaHei" not in content
    assert ",3,10,0,2," in content
    assert "PlayResX: 1920" in content
    assert "Dialogue: 0,0:00:00.00,0:00:02.50" in content

    flt = _build_ass_filter(ass)
    assert flt.startswith("ass='")
    assert "fontsdir='" in flt


def test_video_timeline_validation_detects_gap_and_overlap_mismatch(tmp_path: Path) -> None:
    assets = tmp_path / "assets"
    assets.mkdir(parents=True)
    (assets / "s1.png").write_bytes(b"PNG")
    (assets / "s2.png").write_bytes(b"PNG")
    (assets / "narration.wav").write_bytes(b"WAV")

    valid_tl = TimelineDoc(
        lesson_id="L001",
        audio=TimelineAudio(path="assets/narration.wav"),
        scenes=[
            TimelineScene(
                scene_id="SCENE-001",
                start_ms=0,
                duration_ms=3300,
                source=TimelineSource(type="image", path="assets/s1.png"),
                transition_out=TransitionSpec(type="fade", duration_ms=300),
            ),
            TimelineScene(
                scene_id="SCENE-002",
                start_ms=3000,
                duration_ms=3000,
                source=TimelineSource(type="image", path="assets/s2.png"),
            ),
        ],
    )
    sources, audio_p, sub_p, _ = _validate_timeline(tmp_path, valid_tl)
    assert len(sources) == 2
    assert audio_p.exists()
    assert sub_p is None

    gap_tl = valid_tl.model_copy(deep=True)
    gap_tl.scenes[1].start_ms = 3500
    with pytest.raises(ValueError, match="Gap detected"):
        _validate_timeline(tmp_path, gap_tl)


@pytest.mark.asyncio
async def test_visual_render_layout_collision_gate() -> None:
    from visual_render.app import _LAYOUT_AUDIT_JS, pool

    browser = await pool.get_browser()
    context = await browser.new_context(viewport={"width": 1920, "height": 1080})
    try:
        page = await context.new_page()
        stacked_html = (
            "<!DOCTYPE html><html><body style='margin:0;width:1920px;height:1080px;position:relative;'>"
            "<div id='card0' style='position:absolute;left:260px;top:226px;font-size:30px;'>user 任务描述</div>"
            "<div id='card1' style='position:absolute;left:260px;top:226px;font-size:30px;'>assistant 工具调用</div>"
            "</body></html>"
        )
        await page.set_content(stacked_html, wait_until="load")
        err = await page.evaluate(_LAYOUT_AUDIT_JS, {"width": 1920, "height": 1080})
        assert err is not None and "collision" in err

        clean_html = (
            "<!DOCTYPE html><html><body style='margin:0;width:1920px;height:1080px;position:relative;background:#FAF8F5;color:#1E293B;'>"
            "<div id='card0' style='position:absolute;left:260px;top:226px;padding:16px;background:#FFFFFF;border:1px solid #E2E8F0;font-size:30px;'>user 任务描述</div>"
            "<div id='card1' style='position:absolute;left:260px;top:418px;padding:16px;background:#FFFFFF;border:1px solid #E2E8F0;font-size:30px;'>assistant 工具调用</div>"
            "</body></html>"
        )
        await page.set_content(clean_html, wait_until="load")
        assert await page.evaluate(_LAYOUT_AUDIT_JS, {"width": 1920, "height": 1080}) is None

        # Catch subtitle safe-zone intrusion (y > 935)
        sub_intrude_html = (
            "<!DOCTYPE html><html><body style='margin:0;width:1920px;height:1080px;position:relative;background:#FAF8F5;color:#1E293B;'>"
            "<div id='low' style='position:absolute;left:200px;top:950px;font-size:28px;'>挡住字幕的说明文字</div>"
            "</body></html>"
        )
        await page.set_content(sub_intrude_html, wait_until="load")
        err_sub = await page.evaluate(_LAYOUT_AUDIT_JS, {"width": 1920, "height": 1080})
        assert err_sub is not None and "Subtitle safe-zone" in err_sub

        # Catch pill/badge colliding with card box
        pill_overlap_html = (
            "<!DOCTYPE html><html><body style='margin:0;width:1920px;height:1080px;position:relative;background:#FAF8F5;color:#1E293B;'>"
            "<div id='tag' style='position:absolute;left:700px;top:180px;padding:8px 16px;background:#EFF6FF;border:1px solid #2563EB;font-size:20px;'>KP-CH001-006</div>"
            "<div id='card' style='position:absolute;left:640px;top:200px;width:420px;height:220px;padding:24px;background:#FFFFFF;border:1px solid #E2E8F0;font-size:26px;'>工具调用卡片</div>"
            "</body></html>"
        )
        await page.set_content(pill_overlap_html, wait_until="load")
        err_box = await page.evaluate(_LAYOUT_AUDIT_JS, {"width": 1920, "height": 1080})
        assert err_box is not None and "box collision" in err_box

        # Catch SVG arc/ring slicing directly through header title text
        ring_pierce_html = (
            "<!DOCTYPE html><html><body style='margin:0;width:1920px;height:1080px;position:relative;background:#FAF8F5;color:#1E293B;'>"
            "<div id='title' style='position:absolute;left:600px;top:90px;font-size:50px;'>ReAct循环：推理与行动交替</div>"
            "<svg style='position:absolute;left:0;top:0;width:1920px;height:1080px;'>"
            "<circle id='loopRing' cx='960' cy='460' r='345' fill='none' stroke='#2563EB' stroke-width='5'/>"
            "</svg></body></html>"
        )
        await page.set_content(ring_pierce_html, wait_until="load")
        err_ring = await page.evaluate(_LAYOUT_AUDIT_JS, {"width": 1920, "height": 1080})
        assert err_ring is not None and "pierces directly through visible text" in err_ring

        # Catch low-contrast unreadable text on yellow badge
        low_contrast_html = (
            "<!DOCTYPE html><html><body style='margin:0;width:1920px;height:1080px;position:relative;background:#FAF8F5;'>"
            "<div id='badPill' style='position:absolute;left:300px;top:300px;padding:12px 24px;background:#FBBF24;color:#FDE047;font-size:24px;'>看不清的文字</div>"
            "</body></html>"
        )
        await page.set_content(low_contrast_html, wait_until="load")
        err_cr = await page.evaluate(_LAYOUT_AUDIT_JS, {"width": 1920, "height": 1080})
        assert err_cr is not None and "Low-contrast" in err_cr
    finally:
        await context.close()
        await pool.shutdown()

