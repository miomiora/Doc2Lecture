"""Lightweight in-process background job tracker with persistent logs, live heartbeat, and cancellation."""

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


def _extract_project_id(scope_key: str) -> str:
    if scope_key.startswith("project:"):
        return scope_key[len("project:") :].strip()
    if scope_key.startswith("lesson:"):
        parts = scope_key.split(":", 2)
        if len(parts) >= 2:
            return parts[1].strip()
    return ""


@dataclass
class JobRecord:
    job_id: str
    scope_key: str
    title: str
    status: str = "PENDING"  # PENDING | RUNNING | WAITING_QUOTA | PAUSED_FOR_REVIEW | SUCCESS | FAILED | CANCELLED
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

    def touch_heartbeat(self) -> None:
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
            if self.status in ("PENDING", "RUNNING", "WAITING_QUOTA")
            else []
        )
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
            "heartbeat_at": self.heartbeat_at,
            "finished_at": self.finished_at,
            "log_file": self.log_file,
            "quota_wait": self.quota_wait,
            "current_model": self.current_model,
            "current_role": self.current_role,
            "active_ops": active_ops,
        }


class JobManager:
    """Serializes jobs per project/lesson scope so local GPU & files never race."""

    def __init__(self, projects_root: Path | None = None) -> None:
        self._projects_root = projects_root
        self._jobs: dict[str, JobRecord] = {}
        self._active_scopes: dict[str, str] = {}
        self._latest_scopes: dict[str, str] = {}
        self._task_by_id: dict[str, asyncio.Task[Any]] = {}
        self._heartbeat_task: asyncio.Task[Any] | None = None
        configure_runtime_logging()

    def set_projects_root(self, projects_root: Path) -> None:
        self._projects_root = projects_root

    def get(self, job_id: str) -> JobRecord | None:
        return self._jobs.get(job_id)

    def list_recent(self, limit: int = 25) -> list[dict[str, Any]]:
        items = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
        return [j.to_dict() for j in items[:limit]]

    def list_active(self) -> list[JobRecord]:
        out: list[JobRecord] = []
        for jid in list(self._active_scopes.values()):
            rec = self._jobs.get(jid)
            if rec and rec.status in ("PENDING", "RUNNING", "WAITING_QUOTA"):
                out.append(rec)
        return out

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
                if rec and rec.status in ("PENDING", "RUNNING", "WAITING_QUOTA"):
                    active.append(rec)
        return active

    def latest_job_for(self, scope_key: str) -> JobRecord | None:
        jid = self._latest_scopes.get(scope_key)
        return self._jobs.get(jid) if jid else None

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
            # No running event loop yet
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
        task = self._task_by_id.get(job_id)
        if task and not task.done():
            rec.log("正在取消当前任务...")
            task.cancel()
        elif rec.status in ("PENDING", "RUNNING", "WAITING_QUOTA"):
            rec.status = "CANCELLED"
            rec.quota_wait = None
            rec.finished_at = local_now_iso()
            rec.updated_at = rec.finished_at
            rec.log("任务已取消")
            if self._active_scopes.get(rec.scope_key) == job_id:
                self._active_scopes.pop(rec.scope_key, None)
            self._append_job_history(rec)
            self.flush_heartbeat()
        return rec

    def submit(
        self,
        scope_key: str,
        title: str,
        worker: Callable[[JobRecord], Awaitable[dict[str, Any] | None]],
    ) -> JobRecord:
        existing = self.active_job_for(scope_key)
        if existing and existing.status in ("PENDING", "RUNNING", "WAITING_QUOTA"):
            raise RuntimeError(f"已有进行中的任务 ({existing.job_id}: {existing.title})，请等待当前步骤完成。")

        pid = _extract_project_id(scope_key)
        if pid:
            if scope_key.startswith("project:"):
                proj_conflicts = self.active_jobs_for_project(pid)
                if proj_conflicts:
                    c = proj_conflicts[0]
                    raise RuntimeError(
                        f"项目 {pid} 已有进行中的单课或项目任务 ({c.job_id}: {c.title})，请等待完成或先取消后再启动批量任务，避免并发读写同一课时文件。"
                    )
            elif scope_key.startswith("lesson:"):
                proj_active = self.active_job_for(f"project:{pid}")
                if proj_active and proj_active.status in ("PENDING", "RUNNING", "WAITING_QUOTA"):
                    raise RuntimeError(
                        f"项目 {pid} 正在运行项目级批量任务 ({proj_active.job_id}: {proj_active.title})，请等待完成或先取消后再单独运行该课时。"
                    )

        jid = f"JOB-{uuid.uuid4().hex[:8].upper()}"
        log_file = self._resolve_log_file(scope_key, jid)
        rec = JobRecord(job_id=jid, scope_key=scope_key, title=title, status="PENDING", log_file=log_file)
        self._jobs[jid] = rec
        self._active_scopes[scope_key] = jid
        self._latest_scopes[scope_key] = jid

        async def _runner() -> None:
            rec.status = "RUNNING"
            rec.log(f"开始执行：{title}")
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
                rec.error = "任务已由用户取消"
                rec.log("任务已由用户手动取消（已完成步骤的缓存仍会保留，下次可断点续跑）")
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
                    f"{title} 执行失败：{exc}",
                    project_id=_extract_project_id(scope_key),
                    step_id=rec.stage,
                    details={"job_id": jid, "scope_key": scope_key, "traceback_tail": tb_tail},
                )
            finally:
                rec.finished_at = local_now_iso()
                rec.updated_at = rec.finished_at
                rec.heartbeat_at = rec.finished_at
                runtime_heartbeat.set_quota_wait(None)
                self._task_by_id.pop(jid, None)
                if self._active_scopes.get(scope_key) == jid:
                    self._active_scopes.pop(scope_key, None)
                self._append_job_history(rec)
                self.flush_heartbeat()

        task = asyncio.create_task(_runner())
        self._task_by_id[jid] = task
        return rec
