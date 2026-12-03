"""Deterministic project & lesson state store with SHA256 input-hash idempotency."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from doc2lecture.schemas.common import TaskStatus


def local_now() -> datetime:
    """Return timezone-aware current datetime in the host's local timezone (e.g. +08:00)."""
    return datetime.now().astimezone()


def local_now_iso() -> str:
    """Return ISO-8601 timestamp in the host's local timezone with explicit offset."""
    return local_now().isoformat(timespec="seconds")


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_inputs_hash(
    input_files: list[Path],
    extra_params: dict[str, Any] | None = None,
) -> str:
    h = hashlib.sha256()
    for p in sorted(input_files, key=lambda item: str(item)):
        h.update(str(p.name).encode("utf-8"))
        if p.exists() and p.is_file():
            h.update(sha256_file(p).encode("utf-8"))
        else:
            h.update(b"MISSING")
    if extra_params:
        canonical = json.dumps(extra_params, sort_keys=True, ensure_ascii=False)
        h.update(canonical.encode("utf-8"))
    return h.hexdigest()


class StepFingerprint(BaseModel):
    """Model/engine execution fingerprint & token consumption summary for a pipeline step."""

    engines: list[str] = Field(default_factory=list)  # e.g. ["MiniMax-M3.1-Flash"] or ["local:pymupdf"]
    roles: list[str] = Field(default_factory=list)
    base_urls: list[str] = Field(default_factory=list)
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    latency_ms: int = 0
    note: str = ""


class StepRecord(BaseModel):
    task_id: str
    status: TaskStatus = TaskStatus.PENDING
    input_hash: str = ""
    input_files: list[str] = Field(default_factory=list)
    output_files: list[str] = Field(default_factory=list)
    start_time: str | None = None
    end_time: str | None = None
    retry_count: int = 0
    error_message: str = ""
    fingerprint: StepFingerprint | None = None

    def can_skip(self, current_input_hash: str) -> bool:
        if self.status != TaskStatus.SUCCESS:
            return False
        if not self.input_hash or self.input_hash != current_input_hash:
            return False
        if not self.output_files:
            return False
        return all(Path(f).exists() and Path(f).stat().st_size > 0 for f in self.output_files)


class ProjectStatus(BaseModel):
    project_id: str
    source_pdf: str = ""
    source_files: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=local_now_iso)
    updated_at: str = Field(default_factory=local_now_iso)
    current_stage: str = "initialized"
    execution_mode: str = "semi_auto"  # "auto" | "semi_auto"
    curriculum_approved: bool = False
    approved_lessons: list[str] = Field(default_factory=list)  # Empty means all lessons when approved
    steps: dict[str, StepRecord] = Field(default_factory=dict)
    unresolved_issues: list[str] = Field(default_factory=list)

    def resolved_source_paths(self, project_dir: Path) -> list[Path]:
        raw_items = self.source_files if self.source_files else ([self.source_pdf] if self.source_pdf else [])
        out: list[Path] = []
        for item in raw_items:
            p = Path(item)
            out.append(p if p.is_absolute() else (project_dir / p))
        return out

    def save(self, project_dir: Path) -> None:
        self.updated_at = local_now_iso()
        target = project_dir / "project_status.json"
        target.write_text(self.model_dump_json(indent=2), encoding="utf-8")

    @classmethod
    def load(cls, project_dir: Path) -> ProjectStatus:
        target = project_dir / "project_status.json"
        return cls.model_validate_json(target.read_text(encoding="utf-8"))


class LessonStatus(BaseModel):
    project_id: str
    lesson_id: str
    updated_at: str = Field(default_factory=local_now_iso)
    current_stage: str = "pending"
    execution_mode: str = "semi_auto"  # "auto" | "semi_auto"
    storyboard_mode: str = "fast"      # "fast" | "pro"
    approved_stages: list[str] = Field(default_factory=list)  # e.g. ["stage2", "stage3"]
    audio_review_accepted: bool = False
    steps: dict[str, StepRecord] = Field(default_factory=dict)
    unresolved_issues: list[str] = Field(default_factory=list)

    def save(self, lesson_dir: Path) -> None:
        self.updated_at = local_now_iso()
        lesson_dir.mkdir(parents=True, exist_ok=True)
        target = lesson_dir / "lesson_status.json"
        target.write_text(self.model_dump_json(indent=2), encoding="utf-8")

    @classmethod
    def load_or_create(cls, project_id: str, lesson_id: str, lesson_dir: Path) -> LessonStatus:
        target = lesson_dir / "lesson_status.json"
        if target.exists():
            return cls.model_validate_json(target.read_text(encoding="utf-8"))
        status = cls(project_id=project_id, lesson_id=lesson_id)
        status.save(lesson_dir)
        return status


def mark_step_running(
    steps: dict[str, StepRecord],
    task_id: str,
    input_files: list[Path],
    input_hash: str,
) -> StepRecord:
    prev = steps.get(task_id)
    retries = (prev.retry_count + 1) if (prev and prev.status == TaskStatus.FAILED) else (prev.retry_count if prev else 0)
    rec = StepRecord(
        task_id=task_id,
        status=TaskStatus.RUNNING,
        input_hash=input_hash,
        input_files=[str(p) for p in input_files],
        start_time=local_now_iso(),
        retry_count=retries,
    )
    steps[task_id] = rec
    return rec


def mark_step_finished(
    rec: StepRecord,
    status: TaskStatus,
    output_files: list[Path] | None = None,
    error_message: str = "",
    fingerprint: StepFingerprint | None = None,
) -> None:
    rec.status = status
    rec.end_time = local_now_iso()
    if output_files is not None:
        rec.output_files = [str(p) for p in output_files]
    rec.error_message = error_message
    if fingerprint is not None:
        rec.fingerprint = fingerprint
