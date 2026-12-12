"""In-process background job manager with parallel non-conflicting lanes, priority queueing, live heartbeat, and graceful shutdown."""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from doc2lecture.engine.observability import (
    bind_active_job,
    configure_runtime_logging,
    record_incident,
    runtime_heartbeat,
)
from doc2lecture.engine.state import local_now_iso

_logger = logging.getLogger("doc2lecture.jobs")

_ACTIVE_STATUSES = ("PENDING", "RUNNING", "WAITING_QUOTA")


def _extract_project_id(scope_key: str) -> str:
    if scope_key.startswith("project:"):
        return scope_key[len("project:") :].strip()
    if scope_key.startswith("lesson:"):
        parts = scope_key.split(":", 2)
        if len(parts) >= 2:
            return parts[1].strip()
    return ""


def _extract_lesson_id(scope_key: str) -> str:
    if scope_key.startswith("lesson:"):
        parts = scope_key.split(":", 2)
        if len(parts) == 3:
            return parts[2].strip()
    return ""


@dataclass
class JobRecord:
    job_id: str
    scope_key: str
    title: str
    status: str = "PENDING"  # QUEUED | PENDING | RUNNING | WAITING_QUOTA | PAUSED_FOR_REVIEW | SUCCESS | FAILED | CANCELLED
    kind: str = ""  # batch | stage1 | redraw | lesson | system | ""
    project_id: str = ""
    lesson_id: str = ""
    active_lesson_id: str = ""  # For project batch jobs: lesson currently being produced
    priority: int = 0
    queued_reason: str = ""
    queue_position: int | None = None
    cancel_requested_by_user: bool = False
    stage: str = ""
    progress: int | None = None
    message: str = ""
    logs: list[str] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: str = field(default_factory=local_now_iso)
    updated_at: str = field(default_factory=local_now_iso)
    heartbeat_at: str = field(default_factory=local_now_iso)
    finished_at: str | None = None
    log_file: str | None = None
    quota_wait: dict[str, Any] | None = None
    current_model: str = ""
    current_role: str = ""

    def __post_init__(self) -> None:
        if not self.project_id:
            self.project_id = _extract_project_id(self.scope_key)
        if not self.lesson_id:
            self.lesson_id = _extract_lesson_id(self.scope_key)

    def touch_heartbeat(self) -> None:
        self.heartbeat_at = local_now_iso()

    def set_active_lesson(self, lesson_id: str) -> None:
        self.active_lesson_id = lesson_id
        self.heartbeat_at = local_now_iso()

    def set_current_model(self, model: str, role: str = "") -> None:
        self.current_model = model
        self.current_role = role
        self.heartbeat_at = local_now_iso()

    def set_quota_wait(self, info: dict[str, Any] | None) -> None:
        self.quota_wait = info
        self.heartbeat_at = local_now_iso()
        if info is not None:
            if self.status == "RUNNING":
                self.status = "WAITING_QUOTA"
        else:
            if self.status == "WAITING_QUOTA":
                self.status = "RUNNING"
        runtime_heartbeat.set_quota_wait(info)

    def log(self, text: str, stage: str | None = None, progress: int | None = None) -> None:
        now = local_now_iso()
        self.updated_at = now
        self.heartbeat_at = now
        if stage:
            self.stage = stage
        if progress is not None:
            self.progress = max(0, min(100, int(progress)))
        self.message = text
        line = f"[{now[11:19]}] {text}"
        self.logs.append(line)
        if len(self.logs) > 400:
            self.logs = self.logs[-400:]

        runtime_heartbeat.mark_progress()
        _logger.info("[%s | %s] %s", self.job_id, self.scope_key, text)
        if self.log_file:
            try:
                p = Path(self.log_file)
                p.parent.mkdir(parents=True, exist_ok=True)
                with p.open("a", encoding="utf-8") as fh:
                    fh.write(f"[{now}] {text}\n")
            except Exception:
                pass

    def to_dict(self) -> dict[str, Any]:
        active_ops = (
            runtime_heartbeat.list_inflight(scope_key=self.scope_key)
            if self.status in _ACTIVE_STATUSES
            else []
        )
        return {
            "job_id": self.job_id,
            "scope_key": self.scope_key,
            "title": self.title,
            "status": self.status,
            "kind": self.kind,
            "project_id": self.project_id,
            "lesson_id": self.lesson_id,
            "active_lesson_id": self.active_lesson_id,
            "priority": self.priority,
            "queued_reason": self.queued_reason,
            "queue_position": self.queue_position,
            "stage": self.stage,
            "progress": self.progress,
            "message": self.message,
            "logs": self.logs,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "heartbeat_at": self.heartbeat_at,
            "finished_at": self.finished_at,
            "log_file": self.log_file,
            "quota_wait": self.quota_wait,
            "current_model": self.current_model,
            "current_role": self.current_role,
            "active_ops": active_ops,
        }


@dataclass
class _QueuedEntry:
    rec: JobRecord
    worker: Callable[[JobRecord], Awaitable[dict[str, Any] | None]]
    seq: int


class JobManager:
    """Coordinates project batch jobs and ad-hoc lesson jobs without file races.

    - Non-conflicting lesson tasks (e.g. redrawing a scene in L004 while a project batch runs L005)
      run immediately in a dedicated concurrent lesson lane.
    - Conflicting tasks (same lesson, exact lesson currently produced by the batch, or exceeding
      lesson-lane concurrency) enter an ordered priority queue (`QUEUED`) and auto-start once free.
    """

    def __init__(
        self,
        projects_root: Path | None = None,
        *,
        max_concurrent_lesson_jobs: int = 1,
    ) -> None:
        self._projects_root = projects_root
        self._max_concurrent_lesson_jobs = max(1, int(max_concurrent_lesson_jobs))
        self._jobs: dict[str, JobRecord] = {}
        self._active_scopes: dict[str, str] = {}
        self._latest_scopes: dict[str, str] = {}
        self._task_by_id: dict[str, asyncio.Task[Any]] = {}
        self._queue: list[_QueuedEntry] = []
        self._seq: int = 0
        self._waiters: set[asyncio.Event] = set()
        self._heartbeat_task: asyncio.Task[Any] | None = None
        self._shutting_down: bool = False
        configure_runtime_logging()

    def set_projects_root(self, projects_root: Path) -> None:
        self._projects_root = projects_root

    def get(self, job_id: str) -> JobRecord | None:
        return self._jobs.get(job_id)

    def list_recent(self, limit: int = 40) -> list[dict[str, Any]]:
        self._refresh_queue_positions()
        items = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
        return [j.to_dict() for j in items[:limit]]

    def list_active(self) -> list[JobRecord]:
        out: list[JobRecord] = []
        for jid in list(self._active_scopes.values()):
            rec = self._jobs.get(jid)
            if rec and rec.status in _ACTIVE_STATUSES:
                out.append(rec)
        return out

    def list_queued(self) -> list[JobRecord]:
        self._refresh_queue_positions()
        return [entry.rec for entry in self._queue]

    def active_job_for(self, scope_key: str) -> JobRecord | None:
        jid = self._active_scopes.get(scope_key)
        rec = self._jobs.get(jid) if jid else None
        if rec and rec.status in _ACTIVE_STATUSES:
            return rec
        return None

    def queued_jobs_for_scope(self, scope_key: str) -> list[JobRecord]:
        self._refresh_queue_positions()
        return [e.rec for e in self._queue if e.rec.scope_key == scope_key]

    def queued_jobs_for_project(self, project_id: str) -> list[JobRecord]:
        self._refresh_queue_positions()
        return [e.rec for e in self._queue if e.rec.project_id == project_id]

    def active_jobs_for_project(self, project_id: str) -> list[JobRecord]:
        proj_scope = f"project:{project_id}"
        lesson_prefix = f"lesson:{project_id}:"
        active: list[JobRecord] = []
        for scope, jid in list(self._active_scopes.items()):
            if scope == proj_scope or scope.startswith(lesson_prefix):
                rec = self._jobs.get(jid)
                if rec and rec.status in _ACTIVE_STATUSES:
                    active.append(rec)
        return active

    def active_lesson_jobs_for_project(self, project_id: str) -> list[JobRecord]:
        lesson_prefix = f"lesson:{project_id}:"
        active: list[JobRecord] = []
        for scope, jid in list(self._active_scopes.items()):
            if scope.startswith(lesson_prefix):
                rec = self._jobs.get(jid)
                if rec and rec.status in _ACTIVE_STATUSES:
                    active.append(rec)
        return active

    def latest_job_for(self, scope_key: str) -> JobRecord | None:
        jid = self._latest_scopes.get(scope_key)
        return self._jobs.get(jid) if jid else None

    def _active_lesson_jobs(self) -> list[JobRecord]:
        return [j for j in self.list_active() if j.scope_key.startswith("lesson:")]

    def _notify_waiters(self) -> None:
        for ev in list(self._waiters):
            ev.set()

    def _conflict_reason(self, rec: JobRecord) -> str | None:
        """Return a human-readable conflict reason if `rec` cannot start right now, else None."""
        existing = self.active_job_for(rec.scope_key)
        if existing:
            return f"已有进行中的同目标任务 ({existing.job_id}: {existing.title})，完成后将自动执行"

        pid = rec.project_id
        if pid:
            if rec.scope_key.startswith("project:"):
                if rec.kind != "batch":
                    proj_conflicts = self.active_jobs_for_project(pid)
                    if proj_conflicts:
                        c = proj_conflicts[0]
                        return (
                            f"项目 {pid} 已有进行中的单课或项目任务 ({c.job_id}: {c.title})，"
                            "请等待完成或先取消后再启动该任务。"
                        )
            elif rec.scope_key.startswith("lesson:"):
                lid = rec.lesson_id
                proj_active = self.active_job_for(f"project:{pid}")
                if proj_active:
                    if proj_active.kind == "batch":
                        if proj_active.active_lesson_id and proj_active.active_lesson_id == lid:
                            return f"批量任务正在生产 {lid}，本课完成后自动执行"
                    else:
                        return (
                            f"项目 {pid} 正在运行项目级任务 ({proj_active.job_id}: {proj_active.title})，"
                            "完成后自动执行"
                        )

                running_lessons = self._active_lesson_jobs()
                if len(running_lessons) >= self._max_concurrent_lesson_jobs:
                    other = running_lessons[0]
                    return f"单课执行通道繁忙（当前：{other.title}），完成后自动执行"
        return None

    def _refresh_queue_positions(self) -> None:
        self._queue.sort(key=lambda e: (-e.rec.priority, e.seq))
        for idx, entry in enumerate(self._queue, start=1):
            entry.rec.queue_position = idx
            reason = self._conflict_reason(entry.rec)
            if reason:
                entry.rec.queued_reason = reason

    def _dispatch_queued(self) -> None:
        if self._shutting_down or not self._queue:
            return
        self._queue.sort(key=lambda e: (-e.rec.priority, e.seq))
        started_any = False
        while self._queue:
            next_idx: int | None = None
            for i, entry in enumerate(self._queue):
                if self._conflict_reason(entry.rec) is None:
                    next_idx = i
                    break
            if next_idx is None:
                break
            entry = self._queue.pop(next_idx)
            entry.rec.queue_position = None
            entry.rec.queued_reason = ""
            entry.rec.status = "PENDING"
            self._start_job(entry.rec, entry.worker)
            started_any = True
        self._refresh_queue_positions()
        if started_any:
            self.flush_heartbeat()

    async def acquire_batch_lesson(self, batch_job: JobRecord, project_id: str, lesson_id: str) -> None:
        """Coordinate batch job with any concurrently running ad-hoc job on the exact same lesson."""
        lesson_scope = f"lesson:{project_id}:{lesson_id}"
        logged_wait = False
        while True:
            active_lesson = self.active_job_for(lesson_scope)
            if active_lesson is None:
                batch_job.set_active_lesson(lesson_id)
                self._refresh_queue_positions()
                return
            if not logged_wait:
                batch_job.log(
                    f"⏳ 检测到单课任务 ({active_lesson.job_id}: {active_lesson.title}) 正在处理 {lesson_id}，等待其完成后自动继续...",
                    stage="project_auto",
                )
                logged_wait = True
            ev = asyncio.Event()
            self._waiters.add(ev)
            try:
                if self.active_job_for(lesson_scope) is None:
                    continue
                await ev.wait()
            finally:
                self._waiters.discard(ev)

    def release_batch_lesson(self, batch_job: JobRecord, project_id: str, lesson_id: str) -> None:
        """Release batch ownership of `lesson_id` and immediately dispatch any queued redraw for it."""
        if batch_job.active_lesson_id == lesson_id:
            batch_job.set_active_lesson("")
        self._notify_waiters()
        self._dispatch_queued()

    def flush_heartbeat(self) -> dict[str, Any]:
        active = self.list_active()
        for rec in active:
            rec.touch_heartbeat()
        summaries = [
            {
                "job_id": j.job_id,
                "scope_key": j.scope_key,
                "title": j.title,
                "status": j.status,
                "kind": j.kind,
                "active_lesson_id": j.active_lesson_id,
                "stage": j.stage,
                "progress": j.progress,
                "message": j.message,
                "updated_at": j.updated_at,
            }
            for j in active
        ]
        return runtime_heartbeat.flush(active_jobs=summaries)

    def start_heartbeat_loop(self, interval_seconds: float = 10.0) -> None:
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            return

        async def _loop() -> None:
            while True:
                try:
                    self.flush_heartbeat()
                except Exception:
                    pass
                await asyncio.sleep(interval_seconds)

        try:
            self._heartbeat_task = asyncio.create_task(_loop())
        except RuntimeError:
            pass

    async def stop_heartbeat_loop(self) -> None:
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass
        self._heartbeat_task = None
        self.flush_heartbeat()

    async def shutdown(self, timeout_seconds: float = 8.0) -> None:
        """Gracefully stop background tasks on server exit WITHOUT marking user cancellation."""
        self._shutting_down = True
        await self.stop_heartbeat_loop()

        # Cancel queued entries quietly
        now = local_now_iso()
        for entry in list(self._queue):
            rec = entry.rec
            rec.status = "CANCELLED"
            rec.queue_position = None
            rec.queued_reason = ""
            rec.error = "服务关闭，排队任务已释放"
            rec.finished_at = now
            rec.updated_at = now
            self._append_job_history(rec)
        self._queue.clear()

        # Cancel running tasks without setting cancel_requested_by_user so batch queues auto-resume cleanly
        tasks = [t for t in self._task_by_id.values() if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout_seconds)
            except asyncio.TimeoutError:
                pass
        self._notify_waiters()
        self.flush_heartbeat()

    def _resolve_log_file(self, scope_key: str, job_id: str) -> str | None:
        if self._projects_root is None:
            return None
        pid = _extract_project_id(scope_key)
        if not pid:
            return None
        pdir = self._projects_root / pid
        if not pdir.exists():
            return None
        return str(pdir / "logs" / f"job_{job_id}.log")

    def _append_job_history(self, rec: JobRecord) -> None:
        if self._projects_root is None:
            return
        pid = _extract_project_id(rec.scope_key)
        if not pid:
            return
        pdir = self._projects_root / pid
        if not pdir.exists():
            return
        hist_path = pdir / "logs" / "jobs.jsonl"
        try:
            hist_path.parent.mkdir(parents=True, exist_ok=True)
            summary = {
                "job_id": rec.job_id,
                "scope_key": rec.scope_key,
                "title": rec.title,
                "kind": rec.kind,
                "status": rec.status,
                "stage": rec.stage,
                "progress": rec.progress,
                "created_at": rec.created_at,
                "finished_at": rec.finished_at,
                "error": rec.error,
                "log_file": rec.log_file,
                "message": rec.message,
            }
            with hist_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(summary, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def cancel(self, job_id: str) -> JobRecord | None:
        rec = self._jobs.get(job_id)
        if not rec:
            return None
        rec.cancel_requested_by_user = True

        # Handle queued job removal immediately
        for idx, entry in enumerate(self._queue):
            if entry.rec.job_id == job_id:
                self._queue.pop(idx)
                now = local_now_iso()
                rec.status = "CANCELLED"
                rec.queue_position = None
                rec.queued_reason = ""
                rec.error = "已从任务队列移除"
                rec.finished_at = now
                rec.updated_at = now
                rec.log("已从等待队列中取消该任务")
                self._refresh_queue_positions()
                self._append_job_history(rec)
                self.flush_heartbeat()
                self._dispatch_queued()
                return rec

        task = self._task_by_id.get(job_id)
        if task and not task.done():
            rec.log("正在取消当前任务...")
            task.cancel()
        elif rec.status in _ACTIVE_STATUSES:
            rec.status = "CANCELLED"
            rec.quota_wait = None
            rec.active_lesson_id = ""
            rec.finished_at = local_now_iso()
            rec.updated_at = rec.finished_at
            rec.log("任务已取消")
            if self._active_scopes.get(rec.scope_key) == job_id:
                self._active_scopes.pop(rec.scope_key, None)
            self._append_job_history(rec)
            self._notify_waiters()
            self._dispatch_queued()
            self.flush_heartbeat()
        return rec

    def _start_job(
        self,
        rec: JobRecord,
        worker: Callable[[JobRecord], Awaitable[dict[str, Any] | None]],
    ) -> None:
        jid = rec.job_id
        scope_key = rec.scope_key
        self._active_scopes[scope_key] = jid
        self._latest_scopes[scope_key] = jid

        async def _runner() -> None:
            rec.status = "RUNNING"
            rec.log(f"开始执行：{rec.title}")
            self.flush_heartbeat()
            try:
                with bind_active_job(rec):
                    res = await worker(rec)
                rec.result = res
                rec.quota_wait = None
                if res and res.get("paused_for_review"):
                    rec.status = "PAUSED_FOR_REVIEW"
                    rec.log(str(res.get("message") or "阶段已完成，暂停等待人工审核放行"))
                else:
                    rec.status = "SUCCESS"
                    rec.log(str((res or {}).get("message") or "任务执行完成"))
            except asyncio.CancelledError:
                rec.status = "CANCELLED"
                rec.quota_wait = None
                if rec.cancel_requested_by_user:
                    rec.error = "任务已由用户取消"
                    rec.log("任务已由用户手动取消（已完成步骤的缓存仍会保留，下次可断点续跑）")
                elif rec.kind == "batch":
                    rec.error = "服务关闭中断（重启后将自动从断点续跑）"
                    rec.log("服务正在关闭，批量队列已保存断点（重启应用后将自动续跑）")
                else:
                    rec.error = "服务关闭中断（已完成步骤已缓存，重启后可点击继续）"
                    rec.log("服务正在关闭，已完成步骤的缓存已保存（重启应用后可手动点击继续）")
            except Exception as exc:
                rec.status = "FAILED"
                rec.quota_wait = None
                rec.error = str(exc)
                rec.log(f"执行失败：{exc}")
                tb_full = traceback.format_exc()
                _logger.error("[%s | %s] Unhandled exception:\n%s", jid, scope_key, tb_full)
                tb_tail = tb_full.strip().splitlines()[-3:]
                if tb_tail:
                    rec.logs.append(" | ".join(tb_tail))
                record_incident(
                    "job_failed",
                    f"{rec.title} 执行失败：{exc}",
                    project_id=_extract_project_id(scope_key),
                    step_id=rec.stage,
                    details={"job_id": jid, "scope_key": scope_key, "traceback_tail": tb_tail},
                )
            finally:
                rec.finished_at = local_now_iso()
                rec.updated_at = rec.finished_at
                rec.heartbeat_at = rec.finished_at
                rec.active_lesson_id = ""
                runtime_heartbeat.set_quota_wait(None)
                self._task_by_id.pop(jid, None)
                if self._active_scopes.get(scope_key) == jid:
                    self._active_scopes.pop(scope_key, None)
                self._append_job_history(rec)
                self._notify_waiters()
                self._dispatch_queued()
                self.flush_heartbeat()

        task = asyncio.create_task(_runner())
        self._task_by_id[jid] = task

    def submit(
        self,
        scope_key: str,
        title: str,
        worker: Callable[[JobRecord], Awaitable[dict[str, Any] | None]],
        *,
        kind: str = "",
        priority: int = 0,
        queue_if_busy: bool = False,
    ) -> JobRecord:
        jid = f"JOB-{uuid.uuid4().hex[:8].upper()}"
        log_file = self._resolve_log_file(scope_key, jid)
        rec = JobRecord(
            job_id=jid,
            scope_key=scope_key,
            title=title,
            status="PENDING",
            kind=kind,
            priority=priority,
            log_file=log_file,
        )

        conflict = self._conflict_reason(rec)
        if conflict is not None:
            if not queue_if_busy:
                raise RuntimeError(conflict)
            self._seq += 1
            rec.status = "QUEUED"
            rec.queued_reason = conflict
            self._jobs[jid] = rec
            if scope_key not in self._active_scopes:
                self._latest_scopes[scope_key] = jid
            self._queue.append(_QueuedEntry(rec=rec, worker=worker, seq=self._seq))
            self._refresh_queue_positions()
            rec.log(f"🕒 已加入任务队列（第 {rec.queue_position} 位）：{rec.queued_reason}")
            self.flush_heartbeat()
            return rec

        self._jobs[jid] = rec
        self._start_job(rec, worker)
        return rec
