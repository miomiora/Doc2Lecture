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


