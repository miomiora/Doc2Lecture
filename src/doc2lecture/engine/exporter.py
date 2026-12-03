"""One-click project production exporter: packages delivered MP4s as `L001·<title>.mp4` + full LLM/token audit manifest."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from doc2lecture.engine.observability import (
    _atomic_write_text,
    build_lesson_usage_report,
    build_stage1_usage_report,
    summarize_project_audit,
    write_lesson_usage_report,
    write_project_usage_summary,
)
from doc2lecture.engine.state import sha256_file, local_now_iso

_ILLEGAL_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MULTI_SPACE_RE = re.compile(r"\s+")
_RESERVED_WIN_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_export_title(title: str, max_len: int = 80) -> str:
    """Sanitize a lesson title into a safe cross-platform / Windows filename component."""
    cleaned = _ILLEGAL_WIN_CHARS_RE.sub(" ", str(title or "")).strip()
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned)
    cleaned = cleaned.strip(" .")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    if cleaned.upper() in _RESERVED_WIN_NAMES:
        cleaned = f"{cleaned}_video"
    return cleaned


def build_export_filename(lesson_id: str, lesson_title: str, ext: str = ".mp4") -> str:
    safe_title = sanitize_export_title(lesson_title)
    stem = f"{lesson_id}·{safe_title}" if safe_title else lesson_id
    return f"{stem}{ext}"


def _load_plan_lesson_entries(project_dir: Path) -> tuple[str, list[dict[str, str]]]:
    """Return (course_title, ordered list of lesson metadata dicts)."""
    plan_path = project_dir / "stage1_curriculum" / "curriculum_plan.json"
    course_title = project_dir.name
    entries: list[dict[str, str]] = []
    seen: set[str] = set()

    if plan_path.exists():
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            course_title = str(plan.get("course_title") or project_dir.name)
            for mod in plan.get("modules") or []:
                mod_id = str(mod.get("module_id") or "")
                mod_title = str(mod.get("module_title") or "")
                for ch in mod.get("chapters") or []:
                    ch_id = str(ch.get("chapter_id") or "")
                    ch_title = str(ch.get("chapter_title") or "")
                    for les in ch.get("lessons") or []:
                        lid = str(les.get("lesson_id") or "").strip()
                        if not lid or lid in seen:
                            continue
                        seen.add(lid)
                        entries.append(
                            {
                                "lesson_id": lid,
                                "lesson_title": str(les.get("lesson_title") or ""),
                                "module_id": mod_id,
                                "module_title": mod_title,
                                "chapter_id": ch_id,
                                "chapter_title": ch_title,
                            }
                        )
        except Exception:
            pass

    # Also include any delivered lesson directories not listed in curriculum_plan.json
    lessons_root = project_dir / "lessons"
    if lessons_root.exists():
        for ldir in sorted(lessons_root.iterdir()):
            if not ldir.is_dir():
                continue
            lid = ldir.name
            if lid in seen:
                continue
            spec_path = ldir / "stage2_script" / "lesson_spec.json"
            ltitle = ""
            if spec_path.exists():
                try:
                    ltitle = str(json.loads(spec_path.read_text(encoding="utf-8")).get("lesson_title") or "")
                except Exception:
                    pass
            seen.add(lid)
            entries.append(
                {
                    "lesson_id": lid,
                    "lesson_title": ltitle,
                    "module_id": "",
                    "module_title": "",
                    "chapter_id": "",
                    "chapter_title": "",
                }
            )
    return course_title, entries


def _smart_copy_file(src: Path, dst: Path) -> bool:
    """Copy src -> dst unless dst already matches size & mtime. Returns True if copied, False if reused."""
    src_stat = src.stat()
    if dst.exists():
        dst_stat = dst.stat()
        if dst_stat.st_size == src_stat.st_size and abs(dst_stat.st_mtime - src_stat.st_mtime) < 1.0:
            return False
    shutil.copy2(src, dst)
    return True


def export_project_production(
    project_dir: Path,
    *,
    include_srt: bool = False,
    clean_stale: bool = True,
) -> dict[str, Any]:
    """Export all delivered lesson MP4s into `<project_dir>/production/L001·<title>.mp4`
    alongside a machine-parseable `production_export.json` containing every file's per-stage LLM & token audit.
    """
    export_dir = project_dir / "production"
    export_dir.mkdir(parents=True, exist_ok=True)

    course_title, planned_lessons = _load_plan_lesson_entries(project_dir)
    exported_files: list[dict[str, Any]] = []
    missing_lessons: list[str] = []
    copied_count = 0
    reused_count = 0

    for meta in planned_lessons:
        lid = meta["lesson_id"]
        ldir = project_dir / "lessons" / lid
        delivery_dir = ldir / "stage4_production" / "delivery"
        src_mp4 = delivery_dir / "lesson.mp4"
        if not src_mp4.exists() or src_mp4.stat().st_size == 0:
            missing_lessons.append(lid)
            continue

        # Refresh per-lesson llm_usage.json on disk so lessons/<lid>/llm_usage.json is guaranteed current
        lesson_usage = write_lesson_usage_report(project_dir, lid)
        lesson_title = meta["lesson_title"] or str(lesson_usage.get("lesson_title") or "")
        mp4_filename = build_export_filename(lid, lesson_title, ext=".mp4")
        dst_mp4 = export_dir / mp4_filename

        if clean_stale:
            for old_f in export_dir.glob(f"{lid}·*.mp4"):
                if old_f.name != mp4_filename:
                    old_f.unlink(missing_ok=True)
            if include_srt:
                expected_srt_name = build_export_filename(lid, lesson_title, ext=".srt")
                for old_s in export_dir.glob(f"{lid}·*.srt"):
                    if old_s.name != expected_srt_name:
                        old_s.unlink(missing_ok=True)

        if _smart_copy_file(src_mp4, dst_mp4):
            copied_count += 1
        else:
            reused_count += 1

        src_srt = delivery_dir / "lesson.srt"
        exported_srt_filename: str | None = None
        if include_srt and src_srt.exists():
            exported_srt_filename = build_export_filename(lid, lesson_title, ext=".srt")
            _smart_copy_file(src_srt, export_dir / exported_srt_filename)

        prod_manifest: dict[str, Any] = {}
        pm_path = delivery_dir / "production_manifest.json"
        if pm_path.exists():
            try:
                prod_manifest = json.loads(pm_path.read_text(encoding="utf-8"))
            except Exception:
                prod_manifest = {}

        video_sha = str(prod_manifest.get("video_sha256") or "") or sha256_file(src_mp4)
        compact_usage = build_lesson_usage_report(project_dir, lid, include_calls=False)

        file_record: dict[str, Any] = {
            "lesson_id": lid,
            "lesson_title": lesson_title,
            "module_id": meta["module_id"],
            "module_title": meta["module_title"],
            "chapter_id": meta["chapter_id"],
            "chapter_title": meta["chapter_title"],
            "filename": mp4_filename,
            "file_path": str(dst_mp4.resolve()),
            "file_size_bytes": dst_mp4.stat().st_size,
            "video_sha256": video_sha,
            "duration_ms": int(prod_manifest.get("total_duration_ms") or 0),
            "storyboard_mode": str(prod_manifest.get("storyboard_mode") or ""),
            "scene_count": int(prod_manifest.get("scene_count") or 0),
            "asset_count": int(prod_manifest.get("asset_count") or 0),
            "qa_status": str(prod_manifest.get("qa_status") or ""),
            "source_video_path": str(src_mp4.resolve()),
            "source_srt_path": str(src_srt.resolve()) if src_srt.exists() else "",
            "exported_srt_filename": exported_srt_filename,
            "lesson_usage_json_path": str((ldir / "llm_usage.json").resolve()),
            "llm_totals": compact_usage["totals"],
            "stages": compact_usage["stages"],
        }
        exported_files.append(file_record)

    # Also refresh llm_usage.json for any non-delivered lessons that already ran Stage 2/3
    lessons_root = project_dir / "lessons"
    if lessons_root.exists():
        exported_ids = {f["lesson_id"] for f in exported_files}
        for ldir in sorted(lessons_root.iterdir()):
            if ldir.is_dir() and ldir.name not in exported_ids and (ldir / "lesson_status.json").exists():
                write_lesson_usage_report(project_dir, ldir.name)

    proj_summary = write_project_usage_summary(project_dir)
    stage1_audit = build_stage1_usage_report(project_dir)
    raw_audit = summarize_project_audit(project_dir, recent_limit=1)

    manifest_path = export_dir / "production_export.json"
    export_manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "exported_at": local_now_iso(),
        "project_id": project_dir.name,
        "course_title": course_title,
        "export_dir": str(export_dir.resolve()),
        "manifest_path": str(manifest_path.resolve()),
        "total_planned_lessons": len(planned_lessons),
        "exported_lesson_count": len(exported_files),
        "copied_count": copied_count,
        "reused_count": reused_count,
        "missing_lessons": missing_lessons,
        "project_stage1_audit": stage1_audit,
        "project_totals": {
            **raw_audit["totals"],
            "by_model": raw_audit["by_model"],
            "by_stage": raw_audit["by_stage"],
        },
        "project_usage_summary_path": proj_summary.get("summary_file_path", ""),
        "files": exported_files,
    }
    _atomic_write_text(manifest_path, json.dumps(export_manifest, ensure_ascii=False, indent=2))
    return export_manifest
