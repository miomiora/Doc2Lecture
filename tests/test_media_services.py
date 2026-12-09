"""Unit & integration tests for zero-port local media engines (TTS, ASR, Audio, Video, QA, Visual Render)."""

from __future__ import annotations

from pathlib import Path

import pytest

from audio_processing.app import _compute_cer, _find_term_mismatches
from media_common.env import escape_ffmpeg_filter_path, safe_resolve_under
from tts_service.app import _apply_pronunciation, _detect_language, _split_tts_chunks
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

    long_para = "这是第一句比较长的讲解内容用于测试断句功能。" * 10
    chunks = _split_tts_chunks(long_para, max_chars=80)
    assert len(chunks) >= 3
    assert all(len(c) <= 80 for c in chunks)
    assert "".join(chunks) == long_para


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
    # Default light whiteboard theme (#FAF8F5 bg / #1E293B dark charcoal text, no background box)
    ass = tmp_path / "demo.ass"
    count = _srt_to_ass(srt, ass, width=1920, height=1080, bg_hex="#FAF8F5", text_hex="#1E293B")
    assert count == 2
    content = ass.read_text(encoding="utf-8")
    assert "Noto Sans SC" in content and ",44," in content
    assert "Microsoft YaHei" not in content
    assert "&H003B291E,&H000000FF,&H00F5F8FA,&HFF000000," in content
    assert ",1,2,0,2," in content  # BorderStyle=1 (no background box), Outline=2, Shadow=0, Align=2
    assert "PlayResX: 1920" in content
    assert "Dialogue: 0,0:00:00.00,0:00:02.50" in content

    # Dark theme auto-adaptation (#0F172A bg -> crisp light #F8FAFC text, still no background box)
    ass_dark = tmp_path / "demo_dark.ass"
    _srt_to_ass(srt, ass_dark, width=1920, height=1080, bg_hex="#0F172A", text_hex="#1E293B")
    dark_content = ass_dark.read_text(encoding="utf-8")
    assert "&H00FCFAF8,&H000000FF,&H002A170F,&HFF000000," in dark_content
    assert ",1,2,0,2," in dark_content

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


@pytest.mark.asyncio
async def test_local_media_runtime_svg_compose_and_qa_end_to_end(tmp_path: Path) -> None:
    """Real zero-port integration test: Playwright SVG render -> FFmpeg compose -> FFprobe/FFmpeg QA."""
    import numpy as np
    import soundfile as sf

    from doc2lecture.gateways.media_gateway import LocalMediaRuntime
    from doc2lecture.schemas.stage3 import (
        Timeline,
        TimelineAudio,
        TimelineScene,
        TimelineSource,
        TimelineSubtitles,
    )

    runtime = LocalMediaRuntime()
    try:
        health = await runtime.check_all_health()
        assert health["ffmpeg"][0] is True
        assert health["chrome/playwright"][0] is True
        assert health["open-source-fonts"][0] is True

        lesson_dir = tmp_path / "L001"
        s3_dir = lesson_dir / "stage3_audio_storyboard"
        s4_dir = lesson_dir / "stage4_production"
        assets_dir = s4_dir / "assets"
        delivery_dir = s4_dir / "delivery"
        s3_dir.mkdir(parents=True)

        # Create a 2-second 48kHz test tone wav (audible so QA audio check passes cleanly)
        sr = 48000
        t = np.linspace(0, 2.0, sr * 2, endpoint=False, dtype=np.float32)
        wave = 0.15 * np.sin(2 * np.pi * 440.0 * t).astype(np.float32)
        wav_path = s3_dir / "narration.wav"
        sf.write(str(wav_path), wave, sr, subtype="PCM_16")

        svg_code = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080">'
            '<rect x="0" y="0" width="1920" height="1080" fill="#FAF8F5"/>'
            '<rect x="260" y="240" width="1400" height="480" rx="20" fill="#FFFFFF" stroke="#E2E8F0" stroke-width="2"/>'
            '<text x="960" y="130" fill="#1E293B" font-family="Noto Sans SC" font-size="50" text-anchor="middle">零端口本地引擎测试</text>'
            '<text x="960" y="490" fill="#475569" font-family="Noto Sans SC" font-size="30" text-anchor="middle">直接进程内渲染并合成 MP4</text>'
            "</svg>"
        )
        png_path, rel_path = await runtime.render_svg("L001", "ASSET-001", svg_code, assets_dir)
        assert png_path.exists()
        assert rel_path == "assets/ASSET-001.png"

        tl = Timeline(
            lesson_id="L001",
            profile="1080p30",
            audio=TimelineAudio(path="assets/narration.wav"),
            subtitles=TimelineSubtitles(path="assets/lesson.srt", mode="burn"),
            scenes=[
                TimelineScene(
                    scene_id="SCENE-001",
                    start_ms=0,
                    duration_ms=2000,
                    source=TimelineSource(type="image", path=rel_path),
                )
            ],
        )
        srt_text = "1\n00:00:00,000 --> 00:00:01,900\n零端口本地进程内直调测试字幕\n"
        mp4_path, report = await runtime.compose_video("L001", tl, srt_text, delivery_dir)
        assert mp4_path.exists() and mp4_path.stat().st_size > 1000
        assert report["status"] == "SUCCESS"
        assert abs(report["drift_ms"]) <= 100

        qa_report, frames_manifest = await runtime.validate_and_extract_frames(
            lesson_id="L001",
            timeline=tl,
            expected_width=1920,
            expected_height=1080,
            expected_fps=30,
            expected_codec="h264",
            delivery_dir=delivery_dir,
        )
        assert qa_report.overall_status in ("PASS", "WARN")
        assert len(frames_manifest.frames) >= 1
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_html_layout_audit_avoids_cjk_leading_false_positive_but_catches_real_overlap(tmp_path: Path) -> None:
    """Tightly stacked Noto Sans SC flex lines (incl. inline <strong>) must pass, while real overlap must fail."""
    from visual_render.app import render_html_to_png, shutdown_browser_pool

    clean_html = tmp_path / "clean_cjk.html"
    clean_html.write_text(
        """<!DOCTYPE html><html><head><meta charset="utf-8"><style>
        html,body{margin:0;width:1920px;height:1080px;background:#FAF8F5;font-family:'Noto Sans SC',sans-serif;}
        .tile{position:absolute;left:100px;top:240px;width:820px;height:88px;padding:18px 24px;
              background:#FFF;border:1.5px solid #E2E8F0;border-radius:16px;
              display:flex;flex-direction:column;justify-content:center;}
        .tile-title{font-size:23px;line-height:26px;font-weight:700;color:#1E293B;}
        .tile-desc{margin-top:0;font-size:19px;line-height:22px;color:#475569;}
        </style></head><body>
        <div class="tile">
          <div class="tile-title">不稳规则先兜底</div>
          <div class="tile-desc"><strong>暂时不稳</strong>的规则仍由 Harness 承担</div>
        </div>
        </body></html>""",
        encoding="utf-8",
    )

    bad_html = tmp_path / "real_overlap.html"
    bad_html.write_text(
        """<!DOCTYPE html><html><head><meta charset="utf-8"><style>
        html,body{margin:0;width:1920px;height:1080px;background:#FAF8F5;font-family:'Noto Sans SC',sans-serif;}
        .a{position:absolute;left:200px;top:240px;font-size:32px;line-height:38px;color:#1E293B;}
        .b{position:absolute;left:210px;top:250px;font-size:32px;line-height:38px;color:#2563EB;}
        </style></head><body>
        <div class="a">真正重叠的第一行文字</div>
        <div class="b">真正压在上面的第二行文字</div>
        </body></html>""",
        encoding="utf-8",
    )

    try:
        res = await render_html_to_png(clean_html, tmp_path / "clean.png", check_layout=True)
        assert res["status"] == "ok"

        with pytest.raises(ValueError, match="Visible text collision"):
            await render_html_to_png(bad_html, tmp_path / "bad.png", check_layout=True)
    finally:
        await shutdown_browser_pool()


@pytest.mark.asyncio
async def test_html_layout_audit_handles_svg_tspans_gradients_and_load_pageerrors(tmp_path: Path) -> None:
    """Multi-line SVG <tspan> and gradient badges must not false-positive; script load errors must surface cleanly."""
    from visual_render.app import render_html_to_frames, render_html_to_png, shutdown_browser_pool

    clean_html = tmp_path / "tspan_and_gradient.html"
    clean_html.write_text(
        """<!DOCTYPE html><html><head><meta charset="utf-8"><style>
        *{box-sizing:border-box}
        html,body{margin:0;width:1920px;height:1080px;background:#FAF8F5;font-family:'Noto Sans SC',sans-serif;}
        .grad-pill{position:absolute;left:160px;top:120px;padding:10px 20px;border-radius:999px;
                   background:linear-gradient(135deg,#2563EB,#4F46E5);color:#FFFFFF;font-size:20px;font-weight:700;}
        .compact-box{position:absolute;left:160px;top:240px;width:360px;height:49px;padding:8px 12px;
                     border-radius:10px;background:#F8FAFC;color:#64748B;}
        .compact-box strong{display:block;font-size:19px;}
        .compact-box span{display:block;margin-top:2px;font-size:15px;}
        </style></head><body>
        <div class="grad-pill">训练边界</div>
        <div class="compact-box"><strong>等待支付回执</strong><span>下一轮上下文尚未写入</span></div>
        <svg style="position:absolute;left:0;top:0;width:1920px;height:1080px;" viewBox="0 0 1920 1080">
          <g id="queryLabel">
            <rect x="533" y="482" width="58" height="34" rx="10" fill="#FFFFFF" stroke="#CBD5E1"/>
            <text x="562" y="497" font-size="14" fill="#475569" text-anchor="middle"><tspan x="562">查询</tspan><tspan x="562" dy="15">请求</tspan></text>
          </g>
        </svg>
        </body></html>""",
        encoding="utf-8",
    )

    broken_script_html = tmp_path / "broken_init.html"
    broken_script_html.write_text(
        """<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>
        <script>
        (function(){
          const missing = nonexistentVar.foo;
          window.renderAt = function(t){ return missing + t; };
        })();
        </script></body></html>""",
        encoding="utf-8",
    )

    try:
        res = await render_html_to_png(clean_html, tmp_path / "tspan_grad.png", check_layout=True)
        assert res["status"] == "ok"

        with pytest.raises(ValueError, match="nonexistentVar"):
            await render_html_to_frames(
                broken_script_html,
                tmp_path / "frames",
                duration_ms=1000,
                fps=5,
                check_layout=True,
            )
    finally:
        await shutdown_browser_pool()


@pytest.mark.asyncio
async def test_layout_audit_respects_opaque_card_and_svg_pill_occlusion_while_catching_true_pierce(
    tmp_path: Path,
) -> None:
    """Opaque cards/pills painted above SVG connectors must pass; connectors painted on top must still fail."""
    from visual_render.app import render_html_to_png, render_svg_to_png, shutdown_browser_pool

    # 1. Valid HTML hub-and-spoke: background <svg> behind z-index:5 opaque white card -> MUST PASS
    ok_html_hub = tmp_path / "ok_hub.html"
    ok_html_hub.write_text(
        """<!DOCTYPE html><html><head><meta charset="utf-8"><style>
        *{box-sizing:border-box}
        html,body{margin:0;width:1920px;height:1080px;background:#FAF8F5;position:relative;font-family:'Noto Sans SC',sans-serif;}
        .arch-svg{position:absolute;inset:0;width:100%;height:100%;pointer-events:none;z-index:1;}
        .judge-card{position:absolute;left:680px;top:360px;width:560px;padding:24px;background:#FFFFFF;border:1.5px solid #E2E8F0;border-radius:16px;z-index:5;}
        .item{padding:10px;background:#F8FAFC;font-size:22px;color:#1E293B;}
        </style></head><body>
        <svg class="arch-svg" viewBox="0 0 1920 1080">
          <path id="line1" d="M 960 440 C 760 440, 560 280, 360 240" fill="none" stroke="#2563EB" stroke-width="3"/>
        </svg>
        <div class="judge-card"><div class="item" id="st1">席位 · 身份 · 阵营</div></div>
        </body></html>""",
        encoding="utf-8",
    )

    # 2. Valid SVG pill over connector: <path> painted BEFORE opaque <rect> + <text> -> MUST PASS
    ok_svg_pill = tmp_path / "ok_pill.svg"
    ok_svg_pill.write_text(
        """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080">
        <rect x="0" y="0" width="1920" height="1080" fill="#FAF8F5"/>
        <path id="arrow1" d="M 340 400 L 340 460 L 960 460 L 960 560" fill="none" stroke="#64748B" stroke-width="3"/>
        <rect x="860" y="438" width="200" height="44" rx="22" fill="#F1F5F9" stroke="#CBD5E1" stroke-width="1.5"/>
        <text x="960" y="467" text-anchor="middle" font-family="'Noto Sans SC',sans-serif" font-size="22" fill="#1E293B">信息汇聚</text>
        </svg>""",
        encoding="utf-8",
    )

    # 3. True HTML pierce: overlay <svg> with z-index:5 painted ON TOP of card -> MUST FAIL
    bad_html_overlay = tmp_path / "bad_overlay.html"
    bad_html_overlay.write_text(
        """<!DOCTYPE html><html><head><meta charset="utf-8"><style>
        *{box-sizing:border-box}
        html,body{margin:0;width:1920px;height:1080px;background:#FAF8F5;position:relative;font-family:'Noto Sans SC',sans-serif;}
        .card{position:absolute;left:680px;top:380px;width:560px;padding:24px;background:#FFFFFF;border:1.5px solid #E2E8F0;z-index:1;}
        .overlay-svg{position:absolute;inset:0;width:100%;height:100%;pointer-events:none;z-index:5;}
        </style></head><body>
        <div class="card"><div style="font-size:28px;color:#1E293B;">混合信息流</div></div>
        <svg class="overlay-svg" viewBox="0 0 1920 1080">
          <path id="badArrow" d="M 600 420 L 1300 420" fill="none" stroke="#2563EB" stroke-width="3"/>
        </svg>
        </body></html>""",
        encoding="utf-8",
    )

    # 4. True SVG pierce: <path> painted AFTER <rect> + <text> -> MUST FAIL
    bad_svg_on_top = tmp_path / "bad_svg_top.svg"
    bad_svg_on_top.write_text(
        """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080">
        <rect x="0" y="0" width="1920" height="1080" fill="#FAF8F5"/>
        <rect x="700" y="390" width="180" height="44" rx="22" fill="#EEF2FF" stroke="#4F46E5" stroke-width="1.5"/>
        <text x="790" y="419" text-anchor="middle" font-family="'Noto Sans SC',sans-serif" font-size="22" fill="#1E293B">邮件往来</text>
        <path id="badLine" d="M 650 412 L 950 412" fill="none" stroke="#4F46E5" stroke-width="3"/>
        </svg>""",
        encoding="utf-8",
    )

    try:
        r1 = await render_html_to_png(ok_html_hub, tmp_path / "ok_hub.png", check_layout=True)
        assert r1["status"] == "ok"
        r2 = await render_svg_to_png(ok_svg_pill, tmp_path / "ok_pill.png", check_layout=True)
        assert r2["status"] == "ok"
        with pytest.raises(ValueError, match="pierces directly through visible text"):
            await render_html_to_png(bad_html_overlay, tmp_path / "bad_overlay.png", check_layout=True)
        with pytest.raises(ValueError, match="pierces directly through visible text"):
            await render_svg_to_png(bad_svg_on_top, tmp_path / "bad_svg_top.png", check_layout=True)

        # 5. Intra-card opaque cover mask (e.g. Werewolf role card covered by opaque "身份牌遮挡") -> MUST PASS
        ok_cover_card = tmp_path / "ok_cover_card.html"
        ok_cover_card.write_text(
            """<!DOCTYPE html><html><head><meta charset="utf-8"><style>
            *{box-sizing:border-box}
            html,body{margin:0;width:1920px;height:1080px;background:#FAF8F5;position:relative;font-family:'Noto Sans SC',sans-serif;}
            .seat{position:absolute;left:700px;top:360px;width:220px;padding:18px;background:#FFFFFF;border:1.5px solid #E2E8F0;border-radius:16px;display:flex;flex-direction:column;align-items:center;gap:8px;}
            .s-role{padding:4px 14px;border-radius:8px;background:#FEF2F2;color:#DC2626;border:1.5px solid #FECACA;font-size:20px;}
            .s-cover{position:absolute;inset:0;border-radius:16px;background:#F1F5F9;border:2px dashed #CBD5E1;display:flex;align-items:center;justify-content:center;font-size:20px;color:#475569;z-index:6;}
            </style></head><body>
            <div class="seat" id="seat1">
              <div style="font-size:22px;color:#1E293B;">玩家 2</div>
              <div class="s-role">狼人</div>
              <div class="s-cover" id="cover1">身份牌遮挡</div>
            </div>
            </body></html>""",
            encoding="utf-8",
        )
        r5 = await render_html_to_png(ok_cover_card, tmp_path / "ok_cover_card.png", check_layout=True)
        assert r5["status"] == "ok"
    finally:
        await shutdown_browser_pool()


@pytest.mark.asyncio
async def test_layout_primitives_split_passes_and_collision_reports_css_root_cause(tmp_path: Path) -> None:
    """Built-in .d2l-split/.d2l-split-mid/.d2l-banner primitives pass layout audit; gap:0 + absolute overlay reports root cause."""
    from visual_render.app import render_html_to_png, shutdown_browser_pool
    from visual_render.stage_runtime import inject_d2l_stage_runtime

    # Reproduce exact ASSET-008 failure: flex gap:0 two-column + position:absolute center badge
    broken_html = tmp_path / "broken_split.html"
    broken_html.write_text(
        inject_d2l_stage_runtime(
            """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><style>
            .stage-wrap{position:relative;width:100%;height:100%;display:flex;align-items:center;justify-content:center;gap:0;}
            .col{width:40%;}
            .col .d2l-card{height:280px;}
            .mid-note{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);z-index:6;background:#FFFFFF;border:1.5px solid #E2E8F0;border-radius:14px;padding:12px 20px;font-size:21px;font-weight:700;white-space:nowrap;}
            </style></head><body>
            <div class="d2l-stage"><div class="d2l-header"><h1 class="d2l-h1">语义冲突</h1></div>
            <div class="d2l-main"><div class="stage-wrap" id="stageWrap">
              <div class="col"><div class="d2l-card" id="cardA">Agent A 重编图片编号</div></div>
              <div class="col"><div class="d2l-card" id="cardB">Agent B 修改章节引用</div></div>
              <div class="mid-note" id="midNote">关联：图 ↔ 文</div>
            </div></div><div class="d2l-footer"></div></div></body></html>"""
        ),
        encoding="utf-8",
    )

    # Same scene built with new standard layout primitives (.d2l-canvas + .d2l-split + .d2l-split-mid + .d2l-banner)
    clean_split_html = tmp_path / "clean_split.html"
    clean_split_html.write_text(
        inject_d2l_stage_runtime(
            """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"></head><body>
            <div class="d2l-stage">
              <div class="d2l-dots"></div>
              <div class="d2l-header"><h1 class="d2l-h1">语义冲突：图文对应失效</h1></div>
              <div class="d2l-main">
                <div class="d2l-canvas">
                  <svg class="d2l-svg-layer" viewBox="0 0 1744 690">
                    <path d="M 620 260 L 1120 260" fill="none" stroke="#2563EB" stroke-width="3" stroke-dasharray="10 8"/>
                  </svg>
                  <div class="d2l-split">
                    <div class="d2l-card" id="cardA"><h3>Agent A 重编图片编号</h3><p>figures/fig-07 → 12</p></div>
                    <div class="d2l-split-mid"><div class="d2l-card" id="midNote">关联：图 ↔ 文</div></div>
                    <div class="d2l-card" id="cardB"><h3>Agent B 修改章节引用</h3><p>chapters/ch-03 仍引用 07</p></div>
                  </div>
                  <div class="d2l-banner">合并无文本冲突，但图文对应失效</div>
                </div>
              </div>
              <div class="d2l-footer"></div>
            </div></body></html>"""
        ),
        encoding="utf-8",
    )

    try:
        with pytest.raises(ValueError) as exc_info:
            await render_html_to_png(broken_html, tmp_path / "broken_split.png", check_layout=True)
        err_msg = str(exc_info.value)
        assert "box collision" in err_msg
        assert "Root cause:" in err_msg
        assert "position:absolute" in err_msg
        assert "gap=0px" in err_msg

        ok_res = await render_html_to_png(clean_split_html, tmp_path / "clean_split.png", check_layout=True)
        assert ok_res["status"] == "ok"
    finally:
        await shutdown_browser_pool()


@pytest.mark.asyncio
async def test_deterministic_fallback_svg_all_visual_types_pass_playwright_audit(tmp_path: Path) -> None:
    """Universal Level-3 deterministic fallback SVG must pass static XML + real Playwright layout audit across visual types."""
    from doc2lecture.compilers.visual_templates import render_deterministic_fallback_svg
    from doc2lecture.engine.gates import validate_svg_code
    from doc2lecture.schemas.stage3 import AssetSpec
    from visual_render.app import render_svg_to_png, shutdown_browser_pool

    cases = [
        AssetSpec(
            asset_id="FB-001",
            scene_ids=["SCENE-001"],
            asset_type="html_anim",
            visual_type="concept_diagram",
            title="语义冲突：图文对应失效与共享文件系统并发修改风险分析",
            description="左侧显示 Agent A 重编图片编号，右侧显示 Agent B 修改章节引用原编号，合并无文本冲突但语义已破坏。",
            composition="左右分栏",
            on_screen_text=[
                "Agent A 重编全书图片编号 07 → 12",
                "Agent B 修改章节仍引用原编号 fig-07",
                "Git 合并零文本冲突但语义彻底失效",
                "需要跨文件引用校验与原子提交保护",
            ],
            knowledge_ids=["KP-CH010-047"],
            duration_ms=25000,
        ),
        AssetSpec(
            asset_id="FB-002",
            scene_ids=["SCENE-002"],
            asset_type="html_anim",
            visual_type="flowchart",
            title="乐观锁：原子检查版本并写入",
            description="通过读取版本号、本地修改、提交时校验版本号、冲突回退重试四步避免后写覆盖。",
            composition="四步横向流程",
            on_screen_text=["读取当前版本号 v7", "独立编辑本地工作副本", "原子提交校验 version==7", "不一致则拒绝并重新合并"],
            knowledge_ids=["KP-CH010-048"],
            duration_ms=22000,
        ),
        AssetSpec(
            asset_id="FB-003",
            scene_ids=["SCENE-003"],
            asset_type="html_anim",
            visual_type="comparison",
            title="崩溃故障 vs 拜占庭故障深度对比",
            description="系统性比较显式崩溃与静默语义偏航在检测手段、传播特征与工程容错上的本质差异。",
            composition="左右对比",
            on_screen_text=[
                "崩溃故障：进程退出/超时易探测",
                "拜占庭故障：返回合法格式但语义错误",
                "崩溃检测：心跳与退出码即可识别",
                "拜占庭检测：需语义断言与交叉验证",
                "崩溃恢复：幂等重试即可恢复",
                "拜占庭恢复：需隔离上下文并回滚状态",
            ],
            knowledge_ids=["KP-CH010-045"],
            duration_ms=24000,
        ),
    ]

    try:
        for idx, spec in enumerate(cases):
            svg_code = render_deterministic_fallback_svg("L100", spec)
            assert validate_svg_code(svg_code) == []
            svg_path = tmp_path / f"fb_{idx}.svg"
            png_path = tmp_path / f"fb_{idx}.png"
            svg_path.write_text(svg_code, encoding="utf-8")
            res = await render_svg_to_png(svg_path, png_path, check_layout=True)
            assert res["status"] == "ok"
            assert png_path.exists() and png_path.stat().st_size > 1000
    finally:
        await shutdown_browser_pool()


@pytest.mark.asyncio
async def test_d2l_v2_anti_slideshow_camera_and_primitives_pass_playwright_audit(tmp_path: Path) -> None:
    """D2L v2 camera safe-zone clamp, backdrop, spring reveal, spotlight, drawPath, and pulseAlong must pass Playwright audit."""
    from visual_render.app import render_html_to_png, shutdown_browser_pool
    from visual_render.stage_runtime import inject_d2l_stage_runtime

    html_path = tmp_path / "d2l_v2_cam.html"
    html_path.write_text(
        inject_d2l_stage_runtime(
            """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"></head><body>
            <div class="d2l-stage">
              <div class="d2l-dots" id="dots"></div>
              <div class="d2l-ambient" id="amb"></div>
              <div class="d2l-bar" id="bar"></div>
              <div class="d2l-header"><h1 class="d2l-h1">反 PPT 运镜与物理动效校验</h1></div>
              <div class="d2l-main">
                <div class="d2l-cam" id="cam">
                  <svg class="d2l-svg-layer" viewBox="0 0 1744 690">
                    <path id="edge" d="M 620 260 L 1120 260" fill="none" stroke="#2563EB" stroke-width="3"/>
                    <circle id="dot" r="5" fill="#2563EB" opacity="0"/>
                  </svg>
                  <div class="d2l-cols-3">
                    <div class="d2l-card" id="c1"><h3>节点 A</h3><p>负责任务拆解与规划</p></div>
                    <div class="d2l-card" id="c2"><h3>节点 B</h3><p>负责上下文与观测汇总</p></div>
                    <div class="d2l-card" id="c3"><h3>节点 C</h3><p>负责外部工具调用执行</p></div>
                  </div>
                </div>
              </div>
              <div class="d2l-footer"></div>
            </div>
            <script>(function(){
              var D=18.0,$=function(id){return document.getElementById(id);};
              var kfs=[
                {t:0,target:'#c1',scale:1.25,hold:5},
                {t:6,target:'#c2',scale:1.20,hold:5},
                {t:12,target:'#c3',scale:1.25,hold:5}
              ];
              window.renderAt=function(t){
                D2L.bar($('bar'),t,D);
                D2L.backdrop($('dots'),t,{ambientEl:$('amb')});
                D2L.camera($('cam'),t,kfs,{duration:D});
                D2L.spotlight($('c1'),t,0,6,{anyActive:true,breatheAmp:2});
                D2L.spotlight($('c2'),t,6,12,{anyActive:true,breatheAmp:2});
                D2L.spotlight($('c3'),t,12,18,{anyActive:true,breatheAmp:2});
                D2L.drawPath($('edge'),t,1.0,1.0,{flowDash:'7 7'});
                D2L.pulseAlong($('dot'),$('edge'),t,2.0,2.2);
              };
              window.renderAt(0);
            })();</script></body></html>"""
        ),
        encoding="utf-8",
    )
    try:
        for sec in (0.5, 8.0, 15.0):
            out = tmp_path / f"frame_{sec}.png"
            res = await render_html_to_png(html_path, out, at_seconds=sec, check_layout=True)
            assert res["status"] == "ok"
            assert out.exists() and out.stat().st_size > 1000
    finally:
        await shutdown_browser_pool()


@pytest.mark.asyncio
async def test_d2l_camera_locked_zero_jitter_and_spotlight_no_breathing(tmp_path: Path) -> None:
    """D2L.camera must stay 100% locked (transform:none), D2L.breathe must return 0, and spotlight must never jitter or clobber revealSpring."""
    from visual_render.app import pool, shutdown_browser_pool
    from visual_render.stage_runtime import inject_d2l_stage_runtime

    html_path = tmp_path / "cam_stability.html"
    html_path.write_text(
        inject_d2l_stage_runtime(
            """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"></head><body>
            <div class="d2l-stage"><div class="d2l-dots" id="dots"></div><div class="d2l-header"><h1 class="d2l-h1">防抖测试</h1></div>
            <div class="d2l-main"><div class="d2l-cam" id="cam">
              <div class="d2l-cols-3">
                <div class="d2l-card" id="c1">左卡</div>
                <div class="d2l-card" id="c2">中卡</div>
                <div class="d2l-card" id="c3">右卡</div>
              </div>
            </div></div><div class="d2l-footer"></div></div></body></html>"""
        ),
        encoding="utf-8",
    )
    browser = await pool.get_browser()
    context = await browser.new_context(viewport={"width": 1920, "height": 1080}, device_scale_factor=1)
    try:
        page = await context.new_page()
        await page.goto(html_path.as_uri(), wait_until="load")

        # 1. Camera stays 100% locked even with aggressive pan/zoom keyframes and ambient options
        cam_states = await page.evaluate(
            """() => {
              const cam = document.getElementById('cam');
              const kfs = [
                { t: 0, target: '#c1', scale: 1.05, hold: 6.0 },
                { t: 5.0, target: '#c3', scale: 1.04, hold: 4.0 }
              ];
              return [0, 3.0, 5.0, 7.5, 14.2].map(t => {
                const r = D2L.camera(cam, t, kfs, { duration: 25, ambientPush: 0.03, ambientDriftX: 8, ambientDriftY: 5 });
                return { t, tx: r.tx, ty: r.ty, scale: r.scale, tf: cam.style.transform, br: D2L.breathe(t, 2.5, 4.0) };
              });
            }"""
        )
        for st in cam_states:
            assert st["tx"] == 0 and st["ty"] == 0 and st["scale"] == 1
            assert st["tf"] == "none"
            assert st["br"] == 0

        # 2. spotlight ignores breatheAmp/scale jitter, composes cleanly with revealSpring, and never decays opacity across frames
        spot_states = await page.evaluate(
            """() => {
              const c1 = document.getElementById('c1');
              const c2 = document.getElementById('c2');
              // Before c2 enters (t=2.0 < reveal start 5.0), spotlight(anyActive:true) must keep opacity=0
              D2L.revealSpring(c2, 2.0, 5.0, { dy: 24, scaleFrom: 0.94 });
              D2L.spotlight(c2, 2.0, 5.0, 10.0, { anyActive: true, breatheAmp: 2.0 });
              const c2PreOp = parseFloat(c2.style.opacity);

              // After c2 settles (t=7.0), revealSpring snaps transform to 'none' and spotlight does NOT inject breathing/scale transform
              D2L.revealSpring(c2, 7.0, 5.0, { dy: 24, scaleFrom: 0.94 });
              D2L.spotlight(c2, 7.0, 5.0, 10.0, { anyActive: true, breatheAmp: 2.0 });
              const c2ActiveTf = c2.style.transform;
              const c2ActiveOp = parseFloat(c2.style.opacity);
              const c2HasActive = c2.classList.contains('d2l-active');

              // Repeated spotlight calls without revealSpring must not decay dimmed opacity
              D2L.spotlight(c1, 7.0, 0.0, 4.0, { anyActive: true, breatheAmp: 2.0 });
              const c1Dim1 = parseFloat(c1.style.opacity);
              D2L.spotlight(c1, 7.5, 0.0, 4.0, { anyActive: true, breatheAmp: 2.0 });
              const c1Dim2 = parseFloat(c1.style.opacity);
              return { c2PreOp, c2ActiveTf, c2ActiveOp, c2HasActive, c1Dim1, c1Dim2, c1Tf: c1.style.transform };
            }"""
        )
        assert spot_states["c2PreOp"] == 0.0
        assert spot_states["c2ActiveTf"] == "none"
        assert spot_states["c2ActiveOp"] == 1.0
        assert spot_states["c2HasActive"] is True
        assert spot_states["c1Dim1"] == pytest.approx(0.82, abs=1e-3)
        assert spot_states["c1Dim2"] == pytest.approx(0.82, abs=1e-3)
        assert spot_states["c1Tf"] == ""
    finally:
        await context.close()
        await shutdown_browser_pool()


def test_filter_complex_script_flag_detection_and_cache_invalidation(tmp_path: Path, monkeypatch) -> None:
    """Auto-detect `-/filter_complex` (FFmpeg 7.0+/8.x/9.x) vs `-filter_complex_script` (<7.0) and refresh on binary change."""
    from media_common import ffmpeg_utils as fu

    fu.clear_ffmpeg_capability_caches()
    fake_bin = tmp_path / "ffmpeg.exe"
    fake_bin.write_bytes(b"ffmpeg-v9.1")

    # 1. Modern FFmpeg 9.1: lavfi probe succeeds directly with `-/filter_complex` and caches per binary stat
    calls: list[list[str]] = []

    def _modern_run_cmd(args: list[str], timeout: float = 600.0, cwd=None):
        calls.append(list(args))
        if "-/filter_complex" in args:
            return 0, "", ""
        return 1, "", "Unrecognized option 'filter_complex_script'."

    monkeypatch.setattr(fu, "run_cmd", _modern_run_cmd)
    assert fu.get_filter_complex_script_flag(str(fake_bin)) == "-/filter_complex"
    assert len(calls) == 1
    # Second call hits cache with zero extra subprocess invocations
    assert fu.get_filter_complex_script_flag(str(fake_bin)) == "-/filter_complex"
    assert len(calls) == 1

    # 2. Replacing the binary on disk (different size/mtime) invalidates cache automatically -> detects legacy FFmpeg 6.1
    fake_bin.write_bytes(b"ffmpeg-v6.1-legacy-binary")
    calls.clear()

    def _legacy_run_cmd(args: list[str], timeout: float = 600.0, cwd=None):
        calls.append(list(args))
        if "-/filter_complex" in args:
            return 1, "", "Unrecognized option '/filter_complex'."
        if "-filter_complex_script" in args:
            return 0, "", ""
        return 1, "", "failed"

    monkeypatch.setattr(fu, "run_cmd", _legacy_run_cmd)
    assert fu.get_filter_complex_script_flag(str(fake_bin)) == "-filter_complex_script"
    assert len(calls) == 2

    # 3. Version-string fallback (when lavfi probe is unavailable): handles SemVer, BtbN `n7.x`, and git/master `libavfilter`
    assert fu._infer_filter_complex_flag_from_version_text(
        "ffmpeg version 9.1-essentials_build-www.gyan.dev Copyright (c) 2000-2026"
    ) == "-/filter_complex"
    assert fu._infer_filter_complex_flag_from_version_text(
        "ffmpeg version n7.1.1-12-gabcdef1234 Copyright (c) 2000-2025"
    ) == "-/filter_complex"
    assert fu._infer_filter_complex_flag_from_version_text(
        "ffmpeg version 6.1.1-3ubuntu5 Copyright (c) 2000-2023"
    ) == "-filter_complex_script"
    assert fu._infer_filter_complex_flag_from_version_text(
        "ffmpeg version N-123456-gabcdef1234-20260401\nlibavfilter    12.  8.100 / 12.  8.100\n"
    ) == "-/filter_complex"
    assert fu._infer_filter_complex_flag_from_version_text(
        "ffmpeg version 2026-04-01-git-1234567890-essentials_build\nlibavfilter    11.  4.100 / 11.  4.100\n"
    ) == "-/filter_complex"
    assert fu._infer_filter_complex_flag_from_version_text(
        "ffmpeg version N-109000-gabcdef\nlibavfilter     9. 12.100 /  9. 12.100\n"
    ) == "-filter_complex_script"

    # 4. `-h long` fallback when neither lavfi nor -version yields a version
    fake_bin.write_bytes(b"ffmpeg-custom-help-only-v1")

    def _help_only_run_cmd(args: list[str], timeout: float = 600.0, cwd=None):
        if "-h" in args:
            return 0, "  -filter_complex graph\n  -filter_complex_script filename\n", ""
        return 1, "", "unsupported"

    monkeypatch.setattr(fu, "run_cmd", _help_only_run_cmd)
    assert fu.get_filter_complex_script_flag(str(fake_bin)) == "-filter_complex_script"
    fu.clear_ffmpeg_capability_caches()


def test_compose_cmd_hide_banner_and_runtime_flag_self_healing(tmp_path: Path, monkeypatch) -> None:
    """Composer emits `-hide_banner`, writes LF filter scripts, and self-heals on unrecognized filter_complex flag."""
    from video_production import app as vp

    assets = tmp_path / "assets"
    assets.mkdir(parents=True)
    (assets / "s1.png").write_bytes(b"PNG")
    (assets / "narration.wav").write_bytes(b"WAV")

    tl = TimelineDoc(
        lesson_id="L001",
        audio=TimelineAudio(path="assets/narration.wav"),
        scenes=[
            TimelineScene(
                scene_id="SCENE-001",
                start_ms=0,
                duration_ms=2000,
                source=TimelineSource(type="image", path="assets/s1.png"),
            )
        ],
    )
    out_mp4 = tmp_path / "out" / "lesson.mp4"

    # Case A: Start with legacy `-filter_complex_script` against an FFmpeg 9.1 mock -> self-heals to `-/filter_complex`
    # while preserving NVENC (does NOT falsely fall back to CPU encoder!).
    invocations: list[list[str]] = []

    def _fake_run_ffmpeg_v9(args: list[str], timeout: float = 600.0):
        invocations.append(list(args))
        if "-filter_complex_script" in args:
            return (
                2880417800,
                "",
                "Unrecognized option 'filter_complex_script'.\nError splitting the argument list: Option not found\n",
            )
        assert "-hide_banner" in args
        assert "-/filter_complex" in args
        script_path = Path(args[args.index("-/filter_complex") + 1])
        assert b"\r\n" not in script_path.read_bytes()
        Path(args[-1]).write_bytes(b"FAKE-MP4-BYTES")
        return 0, "", ""

    monkeypatch.setattr(vp, "_is_nvenc_available", lambda: True)
    monkeypatch.setattr(vp, "get_filter_complex_script_flag", lambda: "-filter_complex_script")
    monkeypatch.setattr(vp, "remember_filter_complex_script_flag", lambda flag: None)
    monkeypatch.setattr(vp, "run_ffmpeg", _fake_run_ffmpeg_v9)
    monkeypatch.setattr(vp, "get_media_duration_ms", lambda p: 2000)

    report = vp.compose_video_sync(tmp_path, tl, out_mp4)
    assert report["status"] == "SUCCESS"
    assert len(invocations) == 2
    assert "-filter_complex_script" in invocations[0]
    assert "-/filter_complex" in invocations[1]
    assert "h264_nvenc" in invocations[1]
    assert report["warnings"] == []

    # Case B: Start with modern `-/filter_complex` against an FFmpeg 6.1 mock -> self-heals to `-filter_complex_script`
    out_mp4_b = tmp_path / "out_b" / "lesson.mp4"
    invocations_b: list[list[str]] = []

    def _fake_run_ffmpeg_v6(args: list[str], timeout: float = 600.0):
        invocations_b.append(list(args))
        if "-/filter_complex" in args:
            return (
                1,
                "",
                "Unrecognized option '/filter_complex'.\nError splitting the argument list: Option not found\n",
            )
        assert "-filter_complex_script" in args
        Path(args[-1]).write_bytes(b"FAKE-MP4-BYTES-V6")
        return 0, "", ""

    monkeypatch.setattr(vp, "_is_nvenc_available", lambda: False)
    monkeypatch.setattr(vp, "get_filter_complex_script_flag", lambda: "-/filter_complex")
    monkeypatch.setattr(vp, "run_ffmpeg", _fake_run_ffmpeg_v6)

    report_b = vp.compose_video_sync(tmp_path, tl, out_mp4_b)
    assert report_b["status"] == "SUCCESS"
    assert len(invocations_b) == 2
    assert "-/filter_complex" in invocations_b[0]
    assert "-filter_complex_script" in invocations_b[1]






