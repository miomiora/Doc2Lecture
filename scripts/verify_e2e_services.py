"""Live end-to-end verification across all 7 local Doc2Lecture media services.

Exercises:
  8016 (Qwen3-TTS GPU) + 8012 (Qwen3-ASR + ForcedAligner GPU) -> 8020 (audio-processing)
  8023 (visual-render: SVG -> PNG & HTML renderAt -> PNG frames)
  8021 (video-production: xfade + narration + YaHei 52px burned subtitles)
  8022 (media-qa: validate + scene start/mid/end keyframe extraction)
  8024 (motion-render: health + styles + project creation)
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import httpx

from doc2lecture.compilers.timeline_compiler import compile_timeline_and_srt
from doc2lecture.config import load_app_config
from doc2lecture.gateways.media_gateway import MediaServiceGateway
from doc2lecture.schemas.stage2 import ScriptParagraph
from doc2lecture.schemas.stage3 import SceneSpec, Storyboard, TransitionSpec
from doc2lecture.schemas.stage4 import ProducedAsset


SVG_1 = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080">
  <rect width="1920" height="1080" fill="#0F172A"/>
  <rect x="120" y="90" width="1680" height="120" rx="18" fill="#1E293B" stroke="#38BDF8" stroke-width="3"/>
  <text x="960" y="168" fill="#F8FAFC" font-family="Microsoft YaHei, sans-serif" font-size="54" font-weight="bold" text-anchor="middle">Doc2Lecture 端到端实测 · 镜头 1</text>
  <rect x="260" y="300" width="1400" height="500" rx="24" fill="#1E293B" stroke="#334155" stroke-width="2"/>
  <text x="960" y="540" fill="#38BDF8" font-family="Microsoft YaHei, sans-serif" font-size="44" text-anchor="middle">Qwen3-TTS + Qwen3-ASR + ForcedAligner</text>
  <text x="960" y="630" fill="#CBD5E1" font-family="Microsoft YaHei, sans-serif" font-size="30" text-anchor="middle">本地 RTX 5070 Ti GPU 全链路语音与词级对齐验证</text>
</svg>"""

SVG_2 = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080">
  <rect width="1920" height="1080" fill="#0F172A"/>
  <rect x="120" y="90" width="1680" height="120" rx="18" fill="#1E293B" stroke="#34D399" stroke-width="3"/>
  <text x="960" y="168" fill="#F8FAFC" font-family="Microsoft YaHei, sans-serif" font-size="54" font-weight="bold" text-anchor="middle">Doc2Lecture 端到端实测 · 镜头 2</text>
  <rect x="260" y="300" width="640" height="460" rx="20" fill="#1E3A8A" stroke="#38BDF8" stroke-width="2"/>
  <text x="580" y="540" fill="#F8FAFC" font-family="Microsoft YaHei, sans-serif" font-size="36" text-anchor="middle">8023 Chrome 渲染</text>
  <rect x="1020" y="300" width="640" height="460" rx="20" fill="#1E293B" stroke="#34D399" stroke-width="2"/>
  <text x="1340" y="540" fill="#34D399" font-family="Microsoft YaHei, sans-serif" font-size="36" text-anchor="middle">8021 合成 + 8022 质检</text>
</svg>"""

ANIM_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><style>
html,body{margin:0;width:1920px;height:1080px;background:#0F172A;overflow:hidden;font-family:"Microsoft YaHei",sans-serif}
#box{position:absolute;top:440px;width:240px;height:200px;border-radius:20px;background:#38BDF8;display:flex;align-items:center;justify-content:center;color:#0F172A;font-size:36px;font-weight:700}
</style></head><body>
<div id="box">0.00s</div>
<script>
window.renderAt = function(seconds) {
  const box = document.getElementById('box');
  box.style.left = (200 + seconds * 600) + 'px';
  box.textContent = seconds.toFixed(2) + 's';
};
window.renderAt(0);
</script></body></html>"""


async def main() -> None:
    cfg = load_app_config()
    gw = MediaServiceGateway(cfg.media_services)

    print("1) Checking health of all 7 services...")
    health = await gw.check_all_health()
    for name, (ok, detail) in health.items():
        print(f"   [{'OK' if ok else 'FAIL'}] {name:<14} {detail}")
    assert all(ok for ok, _ in health.values()), f"Some services unhealthy: {health}"

    lesson_id = "smoke-e2e"
    out_root = Path("services_data") / "_smoke_e2e_archive"
    if out_root.exists():
        shutil.rmtree(out_root)
    audio_archive = out_root / "audio"
    assets_archive = out_root / "assets"
    delivery_dir = out_root / "delivery"

    print("\n2) Running 8020 /audio/pipeline (Qwen3-TTS GPU -> Preprocess -> Qwen3-ASR -> ForcedAligner)...")
    paragraphs = [
        ScriptParagraph(
            paragraph_id="P-001",
            segment_title="开场介绍",
            narration="大家好，欢迎体验本地部署的智能体教学视频流水线。",
            teaching_purpose="引入",
            estimated_duration_seconds=5,
        ),
        ScriptParagraph(
            paragraph_id="P-002",
            segment_title="核心机制",
            narration="ReAct 架构结合工具调用与观察反馈，形成稳定的推理闭环。",
            teaching_purpose="核心讲解",
            estimated_duration_seconds=6,
        ),
    ]
    manifest, verify, alignments = await gw.run_audio_pipeline(
        lesson_id=lesson_id,
        paragraphs=paragraphs,
        voice_id="teacher_01",
        gap_ms=250,
        reuse_raw=False,
        archive_dir=audio_archive,
    )
    print(f"   total_duration_ms={manifest.total_duration_ms}, verify={verify.transcript_recommendation}")
    print(f"   verify_summary={verify.summary}")
    for pid, al in alignments.items():
        print(f"   alignment[{pid}]: status={al.alignment_status}, words={len(al.words)}")
    assert manifest.total_duration_ms > 1000
    assert all(p.status == "SUCCESS" for p in manifest.paragraphs)
    assert all(len(al.words) > 0 for al in alignments.values())

    print("\n3) Running 8023 /render/svg (2x 1080p PNG) & /render/frames (window.renderAt)...")
    png1, rel1 = await gw.render_svg(lesson_id, "ASSET-001", SVG_1, assets_archive)
    png2, rel2 = await gw.render_svg(lesson_id, "ASSET-002", SVG_2, assets_archive)
    print(f"   Rendered SVGs: {png1.name} ({png1.stat().st_size}B), {png2.name} ({png2.stat().st_size}B)")

    frame_pat = await gw.render_html_frames(lesson_id, "ANIM-001", ANIM_HTML, duration_ms=500, fps=10)
    print(f"   Rendered HTML frames pattern: {frame_pat}")

    print("\n4) Compiling zero-drift timeline.json + lesson.srt & calling 8021 /video/compose...")
    p1, p2 = manifest.paragraphs[0], manifest.paragraphs[1]
    storyboard = Storyboard(
        lesson_id=lesson_id,
        mode="fast",
        total_audio_ms=manifest.total_duration_ms,
        scenes=[
            SceneSpec(
                scene_id="SCENE-001",
                sequence=1,
                paragraph_ids=["P-001"],
                narration=p1.narration,
                audio_start_ms=0,
                audio_end_ms=p2.start_ms,
                visual_type="title_card",
                visual_purpose="开场",
                visual_description="开场卡片",
                composition="居中",
                asset_ids=["ASSET-001"],
                transition_out=TransitionSpec(type="fade", duration_ms=300),
            ),
            SceneSpec(
                scene_id="SCENE-002",
                sequence=2,
                paragraph_ids=["P-002"],
                narration=p2.narration,
                audio_start_ms=p2.start_ms,
                audio_end_ms=manifest.total_duration_ms,
                visual_type="flowchart",
                visual_purpose="核心机制",
                visual_description="流程对比",
                composition="左右",
                asset_ids=["ASSET-002"],
                transition_out=TransitionSpec(type="cut", duration_ms=0),
            ),
        ],
    )
    produced = {
        "ASSET-001": ProducedAsset(
            asset_id="ASSET-001",
            scene_ids=["SCENE-001"],
            staged_timeline_source_type="image",
            staged_timeline_rel_path=rel1,
        ),
        "ASSET-002": ProducedAsset(
            asset_id="ASSET-002",
            scene_ids=["SCENE-002"],
            staged_timeline_source_type="image",
            staged_timeline_rel_path=rel2,
        ),
    }
    timeline, subs, srt_text, tl_val = compile_timeline_and_srt(
        storyboard=storyboard,
        audio_manifest=manifest,
        alignments=alignments,
        narration_by_pid={p.paragraph_id: p.narration for p in paragraphs},
        produced_assets=produced,
        profile="1080p30",
        subtitle_mode="burn",
    )
    assert tl_val.is_valid, f"Timeline invalid: {tl_val.errors}"
    print(f"   Timeline valid! drift_ms={tl_val.drift_ms}, subtitles={len(subs)}")

    mp4_path, lesson_report = await gw.compose_video(lesson_id, timeline, srt_text, delivery_dir)
    print(f"   Composed MP4: {mp4_path} ({mp4_path.stat().st_size}B), actual_dur={lesson_report.get('actual_duration_ms')}ms")

    print("\n5) Running 8022 /media/validate & /media/extract-frames...")
    qa_report, frames_manifest = await gw.validate_and_extract_frames(
        lesson_id=lesson_id,
        timeline=timeline,
        expected_width=1920,
        expected_height=1080,
        expected_fps=30,
        expected_codec="h264",
        delivery_dir=delivery_dir,
    )
    print(f"   QA overall_status={qa_report.overall_status}, extracted_frames={len(frames_manifest.frames)}")
    assert qa_report.overall_status != "FAIL", f"QA FAILED: {qa_report.anomalies}"
    assert len(frames_manifest.frames) >= 6

    print("\n6) Testing 8024 motion-render (/motion/styles & /motion/projects)...")
    async with httpx.AsyncClient(trust_env=False, timeout=60.0) as client:
        st_r = await client.get("http://127.0.0.1:8024/motion/styles")
        st_r.raise_for_status()
        styles = st_r.json().get("styles", [])
        print(f"   Available workbuddy styles: {len(styles)}")
        p_r = await client.post(
            "http://127.0.0.1:8024/motion/projects",
            json={"name": "smoke_scene_01", "duration": 4, "prompt": "Doc2Lecture smoke test", "force": True},
        )
        p_r.raise_for_status()
        pdata = p_r.json()
        print(f"   Created motion project: {pdata['project']} -> {pdata['dir']}")
        assert Path(pdata["dir"]).exists()

    print("\nALL 7 SERVICES PASSED END-TO-END LIVE VERIFICATION!")


if __name__ == "__main__":
    asyncio.run(main())
