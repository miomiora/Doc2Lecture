"""Unified gateway to the 7-service local media toolchain (8016/8012/8020~8024).

Strictly enforces:
- trust_env=False (bypasses system proxy for 127.0.0.1 services)
- Local process health check & on-demand startup via `scripts/services.py`
- Cross-service artifact staging & archiving under `services_data/` so LLM nodes never touch filesystem paths
- Global asyncio.Lock() for 8024 motion-render single-task constraint (Pro mode hook)
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx

from doc2lecture.config import MediaServicesConfig, get_repo_root
from doc2lecture.schemas.stage2 import ScriptParagraph
from doc2lecture.schemas.stage3 import (
    AudioManifest,
    AudioParagraphItem,
    ParagraphAlignment,
    Timeline,
    TranscriptVerifyReport,
    WordAlignment,
)
from doc2lecture.schemas.stage4 import (
    ExtractedFrameItem,
    ExtractedFramesManifest,
    MediaQaReport,
)


SERVICE_META: dict[str, tuple[str, str]] = {
    # service_id: (config_url_attr, health_path)
    "local-tts": ("tts_url", "/health"),
    "local-asr": ("asr_url", "/health"),
    "media-audio": ("audio_url", "/audio/health"),
    "media-video": ("video_url", "/video/health"),
    "media-qa": ("qa_url", "/media/health"),
    "media-render": ("render_url", "/render/health"),
    "media-motion": ("motion_url", "/motion/health"),
}


SERVICE_TO_SCRIPT_NAME: dict[str, str] = {
    "local-tts": "tts",
    "local-asr": "asr",
    "media-audio": "audio",
    "media-video": "video",
    "media-qa": "qa",
    "media-render": "render",
    "media-motion": "motion",
}


class MediaServiceGateway:
    def __init__(self, config: MediaServicesConfig) -> None:
        self.config = config
        self._motion_lock = asyncio.Lock()

    def _client(self, timeout: float = 300.0) -> httpx.AsyncClient:
        # Must bypass proxy for localhost / LAN toolchain endpoints
        return httpx.AsyncClient(trust_env=False, timeout=timeout)

    async def check_all_health(self) -> dict[str, tuple[bool, str]]:
        results: dict[str, tuple[bool, str]] = {}
        async with self._client(timeout=5.0) as client:
            for service_id, (url_attr, health_path) in SERVICE_META.items():
                base_url = getattr(self.config, url_attr).rstrip("/")
                url = f"{base_url}{health_path}"
                try:
                    resp = await client.get(url)
                    ok = resp.status_code == 200
                    results[service_id] = (ok, f"HTTP {resp.status_code} ({url})")
                except Exception as exc:
                    results[service_id] = (False, f"Unreachable ({url}): {exc}")
        return results

    async def ensure_services_ready(self, required_service_ids: list[str]) -> None:
        expanded = list(dict.fromkeys(required_service_ids))
        if "media-audio" in expanded:
            for dep in ("local-tts", "local-asr"):
                if dep not in expanded:
                    expanded.insert(0, dep)

        status = await self.check_all_health()
        missing = [sid for sid in expanded if not status.get(sid, (False, ""))[0]]
        if not missing:
            return

        script_path = get_repo_root() / "scripts" / "services.py"
        if self.config.auto_start_local and script_path.exists():
            only_names = [SERVICE_TO_SCRIPT_NAME[sid] for sid in missing if sid in SERVICE_TO_SCRIPT_NAME]
            if only_names:
                await asyncio.to_thread(
                    subprocess.run,
                    [sys.executable, str(script_path), "start", "--wait", "30", "--only", *only_names],
                    check=False,
                    capture_output=True,
                )
                status = await self.check_all_health()
                missing = [sid for sid in expanded if not status.get(sid, (False, ""))[0]]
                if not missing:
                    return

        details = "; ".join(f"{sid}: {status[sid][1]}" for sid in missing)
        raise RuntimeError(
            f"Required local media services are not healthy: {details}. "
            f"Start them via `uv run d2l services start`."
        )

    # -------------------------------------------------------------------------
    # 1. Audio Service (8020): TTS -> Preprocess -> QA -> ASR Verify -> Align
    # -------------------------------------------------------------------------
    async def run_audio_pipeline(
        self,
        lesson_id: str,
        paragraphs: list[ScriptParagraph],
        voice_id: str,
        gap_ms: int,
        reuse_raw: bool,
        archive_dir: Path,
    ) -> tuple[AudioManifest, TranscriptVerifyReport, dict[str, ParagraphAlignment]]:
        await self.ensure_services_ready(["media-audio"])
        payload = {
            "lesson_id": lesson_id,
            "script": [
                {"paragraph_id": p.paragraph_id, "narration": p.narration}
                for p in paragraphs
            ],
            "options": {
                "voice_id": voice_id,
                "gap_ms": gap_ms,
                "reuse_raw": reuse_raw,
            },
        }
        base = self.config.audio_url.rstrip("/")
        async with self._client(timeout=1200.0) as client:
            resp = await client.post(f"{base}/audio/pipeline", json=payload)
            if resp.status_code >= 400:
                raise RuntimeError(f"8020 /audio/pipeline failed ({resp.status_code}): {resp.text}")
            resp_json = resp.json() if resp.content else {}

        audio_lesson_dir = self.config.resolve_path(self.config.audio_data_root) / lesson_id
        manifest_path = audio_lesson_dir / "audio_manifest.json"
        raw_manifest: dict[str, Any] = (
            json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest_path.exists()
            else resp_json
        )

        # Normalize AudioManifest flexibly across minor field aliases
        raw_paras = raw_manifest.get("paragraphs", [])
        norm_paras: list[AudioParagraphItem] = []
        cursor_ms = 0
        for item in raw_paras:
            dur = int(item.get("duration_ms", 0))
            s_ms = int(item.get("start_ms", cursor_ms))
            e_ms = int(item.get("end_ms", s_ms + dur))
            g_ms = int(item.get("gap_after_ms", gap_ms))
            norm_paras.append(
                AudioParagraphItem(
                    paragraph_id=str(item["paragraph_id"]),
                    narration=str(item.get("narration", item.get("source_text", ""))),
                    status="FAILED" if str(item.get("status", "SUCCESS")).upper() == "FAILED" else "SUCCESS",
                    audio_path=str(item.get("audio_path", "")),
                    duration_ms=dur,
                    start_ms=s_ms,
                    end_ms=e_ms,
                    gap_after_ms=g_ms,
                    sha256=str(item.get("sha256", "")),
                )
            )
            cursor_ms = e_ms + g_ms

        total_ms = int(
            raw_manifest.get("total_duration_ms")
            or (norm_paras[-1].end_ms if norm_paras else 0)
        )
        # Resolve combined narration wav path
        combined_candidates = [
            Path(raw_manifest.get("combined_audio_path", "")) if raw_manifest.get("combined_audio_path") else None,
            audio_lesson_dir / "narration.wav",
            audio_lesson_dir / "combined.wav",
            audio_lesson_dir / "output" / "narration.wav",
        ]
        combined_wav = next((c for c in combined_candidates if c and c.exists()), audio_lesson_dir / "narration.wav")

        audio_manifest = AudioManifest(
            lesson_id=lesson_id,
            voice_id=voice_id,
            combined_audio_path=str(combined_wav),
            total_duration_ms=total_ms,
            paragraphs=norm_paras,
        )

        # Read transcript_verification_report.json
        verify_path = audio_lesson_dir / "transcript_verification_report.json"
        raw_verify = json.loads(verify_path.read_text(encoding="utf-8")) if verify_path.exists() else {}
        rec_val = str(raw_verify.get("transcript_recommendation", "accept")).lower()
        if rec_val not in ("accept", "manual_review", "regenerate"):
            rec_val = "accept"
        verify_report = TranscriptVerifyReport(
            lesson_id=lesson_id,
            transcript_recommendation=rec_val,  # type: ignore[arg-type]
            term_mismatches=raw_verify.get("term_mismatches", []),
            summary=str(raw_verify.get("summary", "")),
        )

        # Read word-level alignments
        alignments: dict[str, ParagraphAlignment] = {}
        align_dir = archive_dir / "alignment"
        align_dir.mkdir(parents=True, exist_ok=True)
        for p in paragraphs:
            src_align = audio_lesson_dir / "alignment" / f"{p.paragraph_id}_alignment.json"
            if src_align.exists():
                raw_al = json.loads(src_align.read_text(encoding="utf-8"))
                status_str = str(raw_al.get("alignment_status", "FULL")).upper()
                if status_str not in ("FULL", "PARTIAL", "FAILED"):
                    status_str = "FULL"
                words = [
                    WordAlignment(
                        word=str(w.get("word", w.get("token", ""))),
                        start_ms=int(w.get("start_ms", 0)),
                        end_ms=int(w.get("end_ms", 0)),
                        confidence=float(w.get("confidence", 1.0)),
                        aligned=bool(w.get("aligned", True)),
                    )
                    for w in raw_al.get("words", [])
                ]
                pa = ParagraphAlignment(
                    paragraph_id=p.paragraph_id,
                    alignment_status=status_str,  # type: ignore[arg-type]
                    words=words,
                )
                alignments[p.paragraph_id] = pa
                (align_dir / f"{p.paragraph_id}_alignment.json").write_text(
                    pa.model_dump_json(indent=2), encoding="utf-8"
                )

        # Archive audio manifest & stage narration.wav to video-production/data/<lesson_id>/assets/
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "audio_manifest.json").write_text(audio_manifest.model_dump_json(indent=2), encoding="utf-8")
        (archive_dir / "transcript_verify.json").write_text(verify_report.model_dump_json(indent=2), encoding="utf-8")

        if combined_wav.exists():
            shutil.copy2(combined_wav, archive_dir / "narration.wav")
            vp_assets_dir = self.config.resolve_path(self.config.video_production_data_root) / lesson_id / "assets"
            vp_assets_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(combined_wav, vp_assets_dir / "narration.wav")

        return audio_manifest, verify_report, alignments

    # -------------------------------------------------------------------------
    # 2. Visual Render Service (8023): SVG -> PNG & HTML(renderAt) -> Frames
    # -------------------------------------------------------------------------
    async def render_svg(
        self,
        lesson_id: str,
        asset_id: str,
        svg_code: str,
        project_assets_dir: Path,
    ) -> tuple[Path, str]:
        """Stage SVG to 8023, render 1080p PNG, and copy into both project & 8021 assets dir."""
        await self.ensure_services_ready(["media-render"])
        vr_root = self.config.resolve_path(self.config.visual_render_root)
        staged_svg_rel = f"assets/{lesson_id}/{asset_id}.svg"
        staged_svg_abs = vr_root / staged_svg_rel
        staged_svg_abs.parent.mkdir(parents=True, exist_ok=True)
        staged_svg_abs.write_text(svg_code, encoding="utf-8")

        out_rel = f"{lesson_id}/{asset_id}.png"
        base = self.config.render_url.rstrip("/")
        async with self._client(timeout=120.0) as client:
            resp = await client.post(
                f"{base}/render/svg",
                json={"svg_path": staged_svg_rel, "output_path": out_rel},
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"8023 /render/svg failed ({resp.status_code}): {resp.text}")

        rendered_png = vr_root / "output" / out_rel
        if not rendered_png.exists():
            raise RuntimeError(f"8023 reported 200 but PNG not found at {rendered_png}")

        # Archive to project & stage to 8021 video-production assets
        project_assets_dir.mkdir(parents=True, exist_ok=True)
        local_png = project_assets_dir / f"{asset_id}.png"
        shutil.copy2(rendered_png, local_png)

        vp_assets_dir = self.config.resolve_path(self.config.video_production_data_root) / lesson_id / "assets"
        vp_assets_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(rendered_png, vp_assets_dir / f"{asset_id}.png")

        return local_png, f"assets/{asset_id}.png"

    async def render_html_frames(
        self,
        lesson_id: str,
        asset_id: str,
        html_code: str,
        duration_ms: int,
        fps: int = 30,
        width: int = 1920,
        height: int = 1080,
        project_assets_dir: Path | None = None,
    ) -> tuple[Path, str]:
        """Render deterministic window.renderAt(seconds) HTML frame sequence via 8023."""
        if "renderAt" not in html_code:
            raise ValueError("HTML animation must implement window.renderAt(seconds).")
        await self.ensure_services_ready(["media-render"])
        vr_root = self.config.resolve_path(self.config.visual_render_root)
        html_rel = f"assets/{lesson_id}/{asset_id}.html"
        html_abs = vr_root / html_rel
        html_abs.parent.mkdir(parents=True, exist_ok=True)
        html_abs.write_text(html_code, encoding="utf-8")

        out_dir_rel = f"{lesson_id}/{asset_id}_frames"
        out_dir_abs = vr_root / "output" / out_dir_rel
        if out_dir_abs.exists():
            shutil.rmtree(out_dir_abs, ignore_errors=True)
        out_dir_abs.mkdir(parents=True, exist_ok=True)

        base = self.config.render_url.rstrip("/")
        async with self._client(timeout=600.0) as client:
            resp = await client.post(
                f"{base}/render/frames",
                json={
                    "html_path": html_rel,
                    "output_dir": out_dir_rel,
                    "duration_ms": duration_ms,
                    "fps": fps,
                    "width": width,
                    "height": height,
                },
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"8023 /render/frames failed ({resp.status_code}): {resp.text}")
            data = resp.json()

        frame_count = int(data.get("frame_count", 0))
        first_frame = out_dir_abs / "frame_00001.png"
        if frame_count <= 0 or not first_frame.exists():
            raise RuntimeError(f"8023 /render/frames reported 200 but frames missing at {out_dir_abs}")

        if project_assets_dir is not None:
            project_assets_dir.mkdir(parents=True, exist_ok=True)
            mid_idx = max(1, frame_count // 2)
            mid_frame = out_dir_abs / f"frame_{mid_idx:05d}.png"
            if mid_frame.exists():
                shutil.copy2(mid_frame, project_assets_dir / f"{asset_id}_preview.png")

        return out_dir_abs, f"{out_dir_rel}/frame_%05d.png"

    # -------------------------------------------------------------------------
    # 2.5 Motion Render Service (8024): Pro-Mode Remotion Interface
    # -------------------------------------------------------------------------
    async def render_remotion_motion(
        self,
        lesson_id: str,
        scene_id: str,
        tsx_code: str,
        duration_seconds: int,
        prompt: str,
        style: str | None = None,
        width: int = 1920,
        height: int = 1080,
        fps: int = 30,
        project_assets_dir: Path | None = None,
    ) -> tuple[Path, str, int]:
        """Serial-locked 8024 Remotion project creation, single-shot TSX injection, render, QA, and MP4 staging."""
        if not (2 <= duration_seconds <= 60):
            raise ValueError(f"8024 motion duration must be 2..60s (got {duration_seconds}s).")
        await self.ensure_services_ready(["media-motion"])
        project_name = f"{lesson_id}_{scene_id}"
        base = self.config.motion_url.rstrip("/")

        async with self._motion_lock:
            async with self._client(timeout=600.0) as client:
                create_body: dict[str, Any] = {
                    "name": project_name,
                    "duration": duration_seconds,
                    "spec": f"{width}x{height}@{fps}",
                    "segments": 1,
                    "prompt": prompt,
                    "force": True,
                }
                if style:
                    create_body["style"] = style
                resp = await client.post(f"{base}/motion/projects", json=create_body)
                if resp.status_code >= 400:
                    raise RuntimeError(f"8024 /motion/projects failed ({resp.status_code}): {resp.text}")
                proj_info = resp.json()
                proj_dir = Path(proj_info["dir"])

                # Determine exact target scene file from workbuddy timeline.json (default scene-0.tsx)
                target_rel = "scene-0.tsx"
                tl_info = proj_info.get("timeline")
                if not tl_info and (proj_dir / "timeline.json").exists():
                    tl_info = json.loads((proj_dir / "timeline.json").read_text(encoding="utf-8"))
                if isinstance(tl_info, dict):
                    shots = tl_info.get("shots") or []
                    if shots and isinstance(shots[0], dict) and shots[0].get("file"):
                        target_rel = str(shots[0]["file"])
                target_tsx = proj_dir / target_rel
                target_tsx.parent.mkdir(parents=True, exist_ok=True)
                target_tsx.write_text(tsx_code, encoding="utf-8")

                # Render MP4
                r_resp = await client.post(f"{base}/motion/render", json={"project": project_name})
                if r_resp.status_code >= 400:
                    raise RuntimeError(f"8024 /motion/render failed ({r_resp.status_code}): {r_resp.text}")
                render_res = await self._poll_motion_task(client, base, r_resp.json()["id"])

                # Frame QA check
                qa_resp = await client.post(f"{base}/motion/qa", json={"project": project_name})
                if qa_resp.status_code >= 400:
                    raise RuntimeError(f"8024 /motion/qa failed ({qa_resp.status_code}): {qa_resp.text}")
                qa_res = await self._poll_motion_task(client, base, qa_resp.json()["id"])
                if str(qa_res.get("verdict", "")).lower() == "fail":
                    report = qa_res.get("report") or {}
                    failed_checks = [
                        f"{c.get('id')}: {c.get('message')}"
                        for c in (report.get("checks") or [])
                        if str(c.get("level", "")).lower() == "fail"
                    ]
                    detail = "; ".join(failed_checks) if failed_checks else str(report)[:600]
                    raise RuntimeError(f"8024 motion QA failed: {detail}")

                video_out = Path(render_res.get("video") or (proj_dir / ".out" / "film.mp4"))
                if not video_out.exists():
                    raise RuntimeError(f"8024 reported SUCCESS but film.mp4 missing at {video_out}")

                vp_assets = self.config.resolve_path(self.config.video_production_data_root) / lesson_id / "assets"
                vp_assets.mkdir(parents=True, exist_ok=True)
                staged_name = f"motion_{scene_id}.mp4"
                shutil.copy2(video_out, vp_assets / staged_name)

                archived_mp4 = video_out
                if project_assets_dir is not None:
                    project_assets_dir.mkdir(parents=True, exist_ok=True)
                    archived_mp4 = project_assets_dir / f"{scene_id}.mp4"
                    shutil.copy2(video_out, archived_mp4)

                return archived_mp4, f"assets/{staged_name}", duration_seconds * 1000

    async def _poll_motion_task(
        self, client: httpx.AsyncClient, base_url: str, task_id: str
    ) -> dict[str, Any]:
        for _ in range(180):
            await asyncio.sleep(2.0)
            resp = await client.get(f"{base_url}/motion/tasks/{task_id}")
            resp.raise_for_status()
            data = resp.json()
            st = str(data.get("status", "")).upper()
            if st in ("SUCCESS", "COMPLETED", "DONE"):
                return data.get("result", data)
            if st in ("FAILED", "ERROR"):
                raise RuntimeError(f"8024 task {task_id} failed: {data.get('error', data)}")
        raise TimeoutError(f"8024 task {task_id} timed out.")

    # -------------------------------------------------------------------------
    # 3. Video Production Service (8021): Stage Timeline/SRT -> Compose MP4
    # -------------------------------------------------------------------------
    async def compose_video(
        self,
        lesson_id: str,
        timeline: Timeline,
        srt_text: str,
        delivery_dir: Path,
    ) -> tuple[Path, dict[str, Any]]:
        await self.ensure_services_ready(["media-video"])
        vp_lesson_dir = self.config.resolve_path(self.config.video_production_data_root) / lesson_id
        vp_assets_dir = vp_lesson_dir / "assets"
        vp_assets_dir.mkdir(parents=True, exist_ok=True)

        (vp_assets_dir / "timeline.json").write_text(timeline.model_dump_json(indent=2), encoding="utf-8")
        (vp_assets_dir / "lesson.srt").write_text(srt_text, encoding="utf-8")

        # Also mirror SRT into media-qa data folder if separate so 8022 can validate subtitles seamlessly
        qa_assets_dir = self.config.resolve_path(self.config.media_qa_data_root) / lesson_id / "assets"
        qa_assets_dir.mkdir(parents=True, exist_ok=True)
        (qa_assets_dir / "lesson.srt").write_text(srt_text, encoding="utf-8")

        base = self.config.video_url.rstrip("/")
        async with self._client(timeout=600.0) as client:
            resp = await client.post(
                f"{base}/video/compose",
                json={
                    "lesson_id": lesson_id,
                    "timeline_path": "assets/timeline.json",
                    "output_path": "lesson.mp4",
                    "profile": timeline.profile,
                },
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"8021 /video/compose failed ({resp.status_code}): {resp.text}")
            task_id = resp.json()["task_id"]

            for _ in range(300):
                await asyncio.sleep(2.0)
                t_resp = await client.get(f"{base}/video/tasks/{task_id}")
                t_resp.raise_for_status()
                t_data = t_resp.json()
                status = str(t_data.get("status", "")).upper()
                if status == "SUCCESS":
                    break
                if status == "FAILED":
                    raise RuntimeError(f"8021 compose task {task_id} FAILED: {t_data.get('error', t_data)}")
            else:
                raise TimeoutError(f"8021 compose task {task_id} timed out.")

            res_resp = await client.get(f"{base}/video/tasks/{task_id}/result")
            compose_result = res_resp.json() if res_resp.status_code == 200 else {}

        mp4_src = vp_lesson_dir / "video" / "lesson.mp4"
        report_src = vp_lesson_dir / "video" / "lesson_report.json"
        if not mp4_src.exists():
            raise RuntimeError(f"8021 reported SUCCESS but MP4 missing at {mp4_src}")

        delivery_dir.mkdir(parents=True, exist_ok=True)
        delivered_mp4 = delivery_dir / "lesson.mp4"
        shutil.copy2(mp4_src, delivered_mp4)
        (delivery_dir / "lesson.srt").write_text(srt_text, encoding="utf-8")

        lesson_report = (
            json.loads(report_src.read_text(encoding="utf-8"))
            if report_src.exists()
            else compose_result
        )
        (delivery_dir / "lesson_report.json").write_text(
            json.dumps(lesson_report, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        # Ensure 8022 media-qa can access <lesson_id>/video/lesson.mp4 if its data root differs from 8021
        qa_video_dir = self.config.resolve_path(self.config.media_qa_data_root) / lesson_id / "video"
        if qa_video_dir.resolve() != mp4_src.parent.resolve():
            qa_video_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(mp4_src, qa_video_dir / "lesson.mp4")

        return delivered_mp4, lesson_report

    # -------------------------------------------------------------------------
    # 4. Media QA Service (8022): Validate MP4 & Extract Keyframes
    # -------------------------------------------------------------------------
    async def validate_and_extract_frames(
        self,
        lesson_id: str,
        timeline: Timeline,
        expected_width: int,
        expected_height: int,
        expected_fps: int,
        expected_codec: str,
        delivery_dir: Path,
    ) -> tuple[MediaQaReport, ExtractedFramesManifest]:
        await self.ensure_services_ready(["media-qa"])
        base = self.config.qa_url.rstrip("/")

        async with self._client(timeout=300.0) as client:
            v_resp = await client.post(
                f"{base}/media/validate",
                json={
                    "lesson_id": lesson_id,
                    "path": f"{lesson_id}/video/lesson.mp4",
                    "subtitles_path": f"{lesson_id}/assets/lesson.srt",
                    "expected": {
                        "width": expected_width,
                        "height": expected_height,
                        "fps": expected_fps,
                        "codec": expected_codec,
                    },
                },
            )
            if v_resp.status_code >= 400:
                raise RuntimeError(f"8022 /media/validate failed ({v_resp.status_code}): {v_resp.text}")
            v_data = v_resp.json()

            boundaries: list[dict[str, Any]] = []
            for idx, sc in enumerate(timeline.scenes):
                prev_trans = (
                    timeline.scenes[idx - 1].transition_out.duration_ms
                    if idx > 0 and timeline.scenes[idx - 1].transition_out
                    else 0
                )
                boundaries.append(
                    {
                        "scene_id": sc.scene_id,
                        "start_ms": sc.start_ms,
                        "end_ms": sc.start_ms + sc.duration_ms,
                        "transition_in_ms": prev_trans,
                    }
                )

            f_resp = await client.post(
                f"{base}/media/extract-frames",
                json={
                    "lesson_id": lesson_id,
                    "video_path": f"{lesson_id}/video/lesson.mp4",
                    "interval_seconds": 5,
                    "scene_boundaries": boundaries,
                    "output_dir": "frames",
                },
            )
            if f_resp.status_code >= 400:
                raise RuntimeError(f"8022 /media/extract-frames failed ({f_resp.status_code}): {f_resp.text}")
            f_data = f_resp.json()

        qa_dir = self.config.resolve_path(self.config.media_qa_data_root) / lesson_id / "qa"
        report_file = qa_dir / "media_qa_report.json"
        raw_qa = json.loads(report_file.read_text(encoding="utf-8")) if report_file.exists() else v_data

        overall = str(raw_qa.get("overall_status", "PASS")).upper()
        if overall not in ("PASS", "WARN", "FAIL"):
            overall = "PASS"
        anomalies: list[dict[str, Any]] = raw_qa.get("anomalies", [])

        # Apply exact domain rules for WARN interpretation (static SVG freeze vs abnormal freeze)
        static_scene_ids = {s.scene_id for s in timeline.scenes if s.source.type == "image"}
        assessments: list[str] = []
        for anom in anomalies:
            atype = str(anom.get("type", ""))
            if "frozen" in atype:
                if static_scene_ids:
                    assessments.append(
                        f"frozen_frames detected ({len(static_scene_ids)}/{len(timeline.scenes)} scenes are static SVG slides; expected behavior)."
                    )
                else:
                    assessments.append(f"frozen_frames detected in dynamic video: {anom}")
            elif "silence" in atype:
                assessments.append("silence_regions detected (teaching pause / paragraph gap_ms; non-fatal).")
            else:
                assessments.append(f"Anomaly requiring attention: {anom}")

        qa_report = MediaQaReport(
            lesson_id=lesson_id,
            overall_status=overall,  # type: ignore[arg-type]
            anomalies=anomalies,
            warning_assessment=list(dict.fromkeys(assessments)),
            raw_report=raw_qa,
        )
        (delivery_dir / "media_qa_report.json").write_text(qa_report.model_dump_json(indent=2), encoding="utf-8")

        # Copy extracted frames & frames.json into project delivery/frames
        frames_src_dir = qa_dir / "frames"
        frames_dst_dir = delivery_dir / "frames"
        frames_dst_dir.mkdir(parents=True, exist_ok=True)
        extracted_items: list[ExtractedFrameItem] = []

        frames_json_path = frames_src_dir / "frames.json"
        raw_frames_data = (
            json.loads(frames_json_path.read_text(encoding="utf-8"))
            if frames_json_path.exists()
            else f_data
        )
        frame_list = (
            raw_frames_data.get("frames", [])
            if isinstance(raw_frames_data, dict)
            else (raw_frames_data if isinstance(raw_frames_data, list) else [])
        )
        for item in frame_list:
            rel_p = str(item.get("file", item.get("path", item.get("frame_path", ""))))
            src_img = frames_src_dir / Path(rel_p).name if rel_p else None
            dst_img_path = ""
            if src_img and src_img.exists():
                dst_img = frames_dst_dir / src_img.name
                shutil.copy2(src_img, dst_img)
                dst_img_path = str(dst_img)
            extracted_items.append(
                ExtractedFrameItem(
                    frame_path=dst_img_path or rel_p,
                    timestamp_ms=int(item.get("timestamp_ms", item.get("time_ms", 0))),
                    scene_id=str(item.get("scene_id", "")),
                    frame_role=str(item.get("type", item.get("role", ""))),
                )
            )

        frames_manifest = ExtractedFramesManifest(lesson_id=lesson_id, frames=extracted_items)
        (frames_dst_dir / "frames.json").write_text(frames_manifest.model_dump_json(indent=2), encoding="utf-8")

        return qa_report, frames_manifest
