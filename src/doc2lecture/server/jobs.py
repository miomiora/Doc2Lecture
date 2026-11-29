"""Lightweight in-process background job tracker with live logs and cancellation for `d2l ui`."""

from __future__ import annotations

import asyncio
import traceback
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from doc2lecture.engine.state import utc_now_iso


@dataclass
class JobRecord:
    job_id: str
    scope_key: str
    title: str
    status: str = "PENDING"  # PENDING | RUNNING | PAUSED_FOR_REVIEW | SUCCESS | FAILED | CANCELLED
    stage: str = ""
    progress: int | None = None
    message: str = ""
    logs: list[str] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    finished_at: str | None = None

    def log(self, text: str, stage: str | None = None, progress: int | None = None) -> None:
        self.updated_at = utc_now_iso()
        if stage:
            self.stage = stage
        if progress is not None:
            self.progress = max(0, min(100, int(progress)))
        self.message = text
        self.logs.append(f"[{self.updated_at[11:19]}] {text}")
        if len(self.logs) > 300:
            self.logs = self.logs[-300:]

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "scope_key": self.scope_key,
            "title": self.title,
            "status": self.status,
            "stage": self.stage,
            "progress": self.progress,
            "message": self.message,
            "logs": self.logs,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
        }


class JobManager:
    """Serializes jobs per project/lesson scope so local GPU & files never race."""

    def __init__(self) -> None:
        self._jobs: dict[str, JobRecord] = {}
        self._active_scopes: dict[str, str] = {}
        self._latest_scopes: dict[str, str] = {}
        self._task_by_id: dict[str, asyncio.Task[Any]] = {}

    def get(self, job_id: str) -> JobRecord | None:
        return self._jobs.get(job_id)

    def list_recent(self, limit: int = 25) -> list[dict[str, Any]]:
        items = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
        return [j.to_dict() for j in items[:limit]]

    def active_job_for(self, scope_key: str) -> JobRecord | None:
        jid = self._active_scopes.get(scope_key)
        return self._jobs.get(jid) if jid else None

    def active_jobs_for_project(self, project_id: str) -> list[JobRecord]:
        proj_scope = f"project:{project_id}"
        lesson_prefix = f"lesson:{project_id}:"
        active: list[JobRecord] = []
        for scope, jid in list(self._active_scopes.items()):
            if scope == proj_scope or scope.startswith(lesson_prefix):
                rec = self._jobs.get(jid)
                if rec and rec.status in ("PENDING", "RUNNING"):
                    active.append(rec)
        return active

    def latest_job_for(self, scope_key: str) -> JobRecord | None:
        jid = self._latest_scopes.get(scope_key)
        return self._jobs.get(jid) if jid else None

    def cancel(self, job_id: str) -> JobRecord | None:
        rec = self._jobs.get(job_id)
        if not rec:
            return None
        task = self._task_by_id.get(job_id)
        if task and not task.done():
            rec.log("正在取消当前任务...")
            task.cancel()
        elif rec.status in ("PENDING", "RUNNING"):
            rec.status = "CANCELLED"
            rec.finished_at = utc_now_iso()
            rec.updated_at = rec.finished_at
            rec.log("任务已取消")
            if self._active_scopes.get(rec.scope_key) == job_id:
                self._active_scopes.pop(rec.scope_key, None)
        return rec

    def submit(
        self,
        scope_key: str,
        title: str,
        worker: Callable[[JobRecord], Awaitable[dict[str, Any] | None]],
    ) -> JobRecord:
        existing = self.active_job_for(scope_key)
        if existing and existing.status in ("PENDING", "RUNNING"):
            raise RuntimeError(f"已有进行中的任务 ({existing.job_id}: {existing.title})，请等待当前步骤完成。")

        jid = f"JOB-{uuid.uuid4().hex[:8].upper()}"
        rec = JobRecord(job_id=jid, scope_key=scope_key, title=title, status="PENDING")
        self._jobs[jid] = rec
        self._active_scopes[scope_key] = jid
        self._latest_scopes[scope_key] = jid

        async def _runner() -> None:
            rec.status = "RUNNING"
            rec.log(f"开始执行：{title}")
            try:
                res = await worker(rec)
                rec.result = res
                if res and res.get("paused_for_review"):
                    rec.status = "PAUSED_FOR_REVIEW"
                    rec.log(str(res.get("message") or "阶段已完成，暂停等待人工审核放行"))
                else:
                    rec.status = "SUCCESS"
                    rec.log(str((res or {}).get("message") or "任务执行完成"))
            except asyncio.CancelledError:
                rec.status = "CANCELLED"
                rec.error = "任务已由用户取消"
                rec.log("任务已由用户手动取消（已完成步骤的缓存仍会保留，下次可断点续跑）")
            except Exception as exc:
                rec.status = "FAILED"
                rec.error = str(exc)
                rec.log(f"执行失败：{exc}")
                tb_tail = traceback.format_exc().strip().splitlines()[-3:]
                if tb_tail:
                    rec.logs.append(" | ".join(tb_tail))
            finally:
                rec.finished_at = utc_now_iso()
                rec.updated_at = rec.finished_at
                self._task_by_id.pop(jid, None)
                if self._active_scopes.get(scope_key) == jid:
                    self._active_scopes.pop(scope_key, None)

        task = asyncio.create_task(_runner())
        self._task_by_id[jid] = task
        return rec
