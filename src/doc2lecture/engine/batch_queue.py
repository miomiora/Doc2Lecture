"""Persistent batch production queue with per-lesson failure isolation and crash auto-resume."""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from doc2lecture.engine.observability import _atomic_write_text
from doc2lecture.engine.state import local_now_iso

BatchQueueStatus = Literal[
    "IDLE",
    "RUNNING",
    "WAITING_QUOTA",
    "PAUSED",
    "COMPLETED",
    "COMPLETED_WITH_ERRORS",
    "HALTED",
]


class BatchLessonFailure(BaseModel):
    lesson_id: str
    attempts: int = 1
    last_error: str = ""
    last_attempt_at: str = Field(default_factory=local_now_iso)


class BatchQueueState(BaseModel):
    queue_id: str = Field(default_factory=lambda: f"BQ-{uuid.uuid4().hex[:8].upper()}")
    project_id: str
    status: BatchQueueStatus = "IDLE"
    storyboard_mode: str | None = None
    force: bool = False
    lesson_ids: list[str] = Field(default_factory=list)
    completed_lessons: list[str] = Field(default_factory=list)
    skipped_lessons: list[str] = Field(default_factory=list)
    failed_lessons: dict[str, BatchLessonFailure] = Field(default_factory=dict)
    current_lesson_id: str | None = None
    auto_resume: bool = True
    clean_shutdown: bool = False
    halt_reason: str = ""
    crash_restart_count: int = 0
    last_crash_lesson_id: str = ""
    created_at: str = Field(default_factory=local_now_iso)
    updated_at: str = Field(default_factory=local_now_iso)

    @classmethod
    def path_for(cls, project_dir: Path) -> Path:
        return project_dir / "batch_queue.json"

    @classmethod
    def load(cls, project_dir: Path) -> BatchQueueState | None:
        p = cls.path_for(project_dir)
        if not p.exists():
            return None
        try:
            return cls.model_validate_json(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def save(self, project_dir: Path) -> None:
        self.updated_at = local_now_iso()
        _atomic_write_text(self.path_for(project_dir), self.model_dump_json(indent=2))

    def remaining_lessons(self, include_failed: bool = False) -> list[str]:
        done = set(self.completed_lessons) | set(self.skipped_lessons)
        if not include_failed:
            done |= set(self.failed_lessons.keys())
        return [lid for lid in self.lesson_ids if lid not in done]

    def mark_lesson_started(self, lesson_id: str) -> None:
        self.current_lesson_id = lesson_id
        self.status = "RUNNING"

    def mark_lesson_completed(self, lesson_id: str) -> None:
        if lesson_id not in self.completed_lessons:
            self.completed_lessons.append(lesson_id)
        self.failed_lessons.pop(lesson_id, None)
        if self.current_lesson_id == lesson_id:
            self.current_lesson_id = None
        if self.last_crash_lesson_id == lesson_id:
            self.crash_restart_count = 0
            self.last_crash_lesson_id = ""

    def mark_lesson_skipped(self, lesson_id: str) -> None:
        if lesson_id not in self.skipped_lessons:
            self.skipped_lessons.append(lesson_id)
        self.failed_lessons.pop(lesson_id, None)
        if self.current_lesson_id == lesson_id:
            self.current_lesson_id = None

    def mark_lesson_failed(self, lesson_id: str, error: str) -> BatchLessonFailure:
        prev = self.failed_lessons.get(lesson_id)
        attempts = (prev.attempts + 1) if prev else 1
        rec = BatchLessonFailure(
            lesson_id=lesson_id,
            attempts=attempts,
            last_error=error[:600],
            last_attempt_at=local_now_iso(),
        )
        self.failed_lessons[lesson_id] = rec
        if self.current_lesson_id == lesson_id:
            self.current_lesson_id = None
        return rec

    def register_clean_restart(self) -> tuple[bool, str]:
        """Called on startup when resuming a queue interrupted by an intentional app restart (Ctrl+C / --replace)."""
        self.clean_shutdown = False
        rem = self.remaining_lessons(include_failed=False)
        if not rem:
            self.status = "COMPLETED_WITH_ERRORS" if self.failed_lessons else "COMPLETED"
            self.auto_resume = False
            self.current_lesson_id = None
            return False, "队列已无剩余待产课时。"
        cur = self.current_lesson_id or rem[0]
        return True, f"检测到重启前有未完成的批量任务，已自动续跑剩余 {len(rem)} 节课时（继续：{cur}）。"

    def register_crash_recovery(self, max_crashes_same_lesson: int = 3) -> tuple[bool, str]:
        """Called on server startup when auto-resuming a previously interrupted RUNNING queue.

        Returns (should_resume, note). If the exact same lesson crashed >= max_crashes_same_lesson times,
        isolates that lesson as failed and continues with remaining lessons (or halts if none remain).
        """
        crashed_lid = self.current_lesson_id or ""
        if crashed_lid and crashed_lid == self.last_crash_lesson_id:
            self.crash_restart_count += 1
        elif crashed_lid:
            self.last_crash_lesson_id = crashed_lid
            self.crash_restart_count = 1
        else:
            self.crash_restart_count += 1

        if crashed_lid and self.crash_restart_count >= max_crashes_same_lesson:
            self.mark_lesson_failed(
                crashed_lid,
                f"连续 {self.crash_restart_count} 次在课时 {crashed_lid} 发生进程崩溃/僵死，已自动熔断跳过该课以避免死循环。",
            )
            self.crash_restart_count = 0
            self.last_crash_lesson_id = ""
            rem = self.remaining_lessons(include_failed=False)
            if not rem:
                self.status = "HALTED"
                self.auto_resume = False
                self.halt_reason = f"课时 {crashed_lid} 连续崩溃已熔断，且队列无剩余待产课时。"
                return False, self.halt_reason
            return True, f"已熔断跳过连续崩溃的课时 {crashed_lid}，自动续跑剩余 {len(rem)} 节课时。"

        rem = self.remaining_lessons(include_failed=False)
        if not rem:
            self.status = "COMPLETED_WITH_ERRORS" if self.failed_lessons else "COMPLETED"
            self.auto_resume = False
            return False, "队列已无剩余待产课时。"
        return True, f"检测到上次进程异常中断（第 {self.crash_restart_count} 次恢复），自动续跑剩余 {len(rem)} 节课时。"


def check_min_disk_space_gb(target_path: Path, min_free_gb: float = 2.0) -> tuple[bool, float]:
    """Return (is_ok, free_gb) for the filesystem hosting target_path."""
    probe = target_path if target_path.exists() else target_path.parent
    usage = shutil.disk_usage(probe)
    free_gb = round(usage.free / (1024 ** 3), 2)
    return free_gb >= min_free_gb, free_gb
