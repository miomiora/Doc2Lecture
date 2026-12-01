"""Unified runtime observability: persistent rotating logs, live heartbeat, incidents, and LLM audit ledger."""

from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
import os
import shutil
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from doc2lecture.config import get_repo_root
from doc2lecture.engine.state import StepFingerprint, utc_now_iso

_LOGGING_CONFIGURED = False
_LOGGING_LOCK = threading.Lock()
_AUDIT_WRITE_LOCK = threading.Lock()
_INCIDENT_WRITE_LOCK = threading.Lock()


def get_logs_dir() -> Path:
    d = get_repo_root() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(content, encoding="utf-8")
    for attempt in range(4):
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            if attempt == 3:
                try:
                    target.write_text(content, encoding="utf-8")
                finally:
                    tmp.unlink(missing_ok=True)
                return
            time.sleep(0.03 * (attempt + 1))
        except Exception:
            tmp.unlink(missing_ok=True)
            raise


def configure_runtime_logging(log_dir: Path | None = None, level: int = logging.INFO) -> Path:
    """Configure UTF-8 rotating file logging to `<repo>/logs/server.log` (idempotent)."""
    global _LOGGING_CONFIGURED
    target_dir = log_dir or get_logs_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    log_path = target_dir / "server.log"

    with _LOGGING_LOCK:
        if _LOGGING_CONFIGURED:
            return log_path

        formatter = logging.Formatter(
            fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        file_handler = RotatingFileHandler(
            filename=str(log_path),
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)

        for logger_name in (
            "doc2lecture",
            "visual_render",
            "video_production",
            "audio_processing",
            "tts_service",
            "asr_service",
            "uvicorn.error",
        ):
            lg = logging.getLogger(logger_name)
            lg.setLevel(level)
            if not any(isinstance(h, RotatingFileHandler) and Path(getattr(h, "baseFilename", "")) == log_path for h in lg.handlers):
                lg.addHandler(file_handler)

        _LOGGING_CONFIGURED = True
        return log_path


def tail_file_lines(path: Path, max_lines: int = 120) -> list[str]:
    if not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        return lines[-max_lines:] if len(lines) > max_lines else lines
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Incidents Ledger (logs/incidents.jsonl)
# ---------------------------------------------------------------------------
def record_incident(
    category: str,
    message: str,
    *,
    severity: str = "error",
    project_id: str = "",
    lesson_id: str = "",
    step_id: str = "",
    details: dict[str, Any] | None = None,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """Append a structured runtime incident record for post-mortem & watchdog auditing."""
    target_dir = log_dir or get_logs_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    incidents_path = target_dir / "incidents.jsonl"
    entry: dict[str, Any] = {
        "timestamp": utc_now_iso(),
        "severity": severity,
        "category": category,
        "project_id": project_id,
        "lesson_id": lesson_id,
        "step_id": step_id,
        "message": message,
        "details": details or {},
    }
    line = json.dumps(entry, ensure_ascii=False)
    with _INCIDENT_WRITE_LOCK:
        with incidents_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    logging.getLogger("doc2lecture.incidents").warning(
        "[%s] %s (project=%s lesson=%s step=%s)",
        category,
        message,
        project_id or "-",
        lesson_id or "-",
        step_id or "-",
    )
    return entry


def read_recent_incidents(limit: int = 50, log_dir: Path | None = None) -> list[dict[str, Any]]:
    target_dir = log_dir or get_logs_dir()
    incidents_path = target_dir / "incidents.jsonl"
    if not incidents_path.exists():
        return []
    items: list[dict[str, Any]] = []
    for raw in tail_file_lines(incidents_path, max_lines=max(1, limit * 2)):
        raw = raw.strip()
        if not raw:
            continue
        try:
            items.append(json.loads(raw))
        except Exception:
            continue
    return items[-limit:][::-1]


# ---------------------------------------------------------------------------
# Runtime Heartbeat & Live In-Flight Operations Tracker
# ---------------------------------------------------------------------------
@dataclass
class InFlightOp:
    op_id: str
    kind: str  # "llm" | "render" | "audio" | "compose" | "quota_wait"
    label: str
    scope_key: str = ""
    model: str = ""
    started_at: str = field(default_factory=utc_now_iso)
    started_monotonic: float = field(default_factory=time.monotonic)

    def to_dict(self) -> dict[str, Any]:
        return {
            "op_id": self.op_id,
            "kind": self.kind,
            "label": self.label,
            "scope_key": self.scope_key,
            "model": self.model,
            "started_at": self.started_at,
            "elapsed_seconds": max(0, int(time.monotonic() - self.started_monotonic)),
        }


class RuntimeHeartbeat:
    """Tracks live in-flight operations and persists periodic heartbeat JSON for UI & Watchdog."""

    def __init__(self, heartbeat_path: Path | None = None) -> None:
        self._path = heartbeat_path
        self._lock = threading.Lock()
        self._started_at = utc_now_iso()
        self._ops: dict[str, InFlightOp] = {}
        self._quota_wait: dict[str, Any] | None = None
        self._last_progress_at: str = self._started_at
        self._last_jobs_snapshot: list[dict[str, Any]] = []

    @property
    def path(self) -> Path:
        return self._path or (get_logs_dir() / "runtime_heartbeat.json")

    def mark_progress(self) -> None:
        with self._lock:
            self._last_progress_at = utc_now_iso()

    def set_quota_wait(self, info: dict[str, Any] | None) -> None:
        with self._lock:
            self._quota_wait = info
            self._last_progress_at = utc_now_iso()

    def get_quota_wait(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._quota_wait) if self._quota_wait else None

    @contextmanager
    def track_inflight(
        self,
        op_id: str,
        kind: str,
        label: str,
        *,
        scope_key: str = "",
        model: str = "",
    ) -> Iterator[InFlightOp]:
        op = InFlightOp(op_id=op_id, kind=kind, label=label, scope_key=scope_key, model=model)
        with self._lock:
            self._ops[op_id] = op
            self._last_progress_at = utc_now_iso()
        try:
            yield op
        finally:
            with self._lock:
                self._ops.pop(op_id, None)
                self._last_progress_at = utc_now_iso()

    def list_inflight(self, scope_key: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            ops = list(self._ops.values())
        if scope_key:
            ops = [o for o in ops if not o.scope_key or o.scope_key == scope_key]
        return [o.to_dict() for o in ops]

    def build_snapshot(self, active_jobs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        with self._lock:
            if active_jobs is not None:
                self._last_jobs_snapshot = active_jobs
            ops = [o.to_dict() for o in self._ops.values()]
            quota_wait = dict(self._quota_wait) if self._quota_wait else None
            jobs_snap = list(self._last_jobs_snapshot)
            last_prog = self._last_progress_at

        disk_free_gb: float | None = None
        try:
            usage = shutil.disk_usage(get_repo_root())
            disk_free_gb = round(usage.free / (1024 ** 3), 2)
        except Exception:
            pass

        return {
            "pid": os.getpid(),
            "started_at": self._started_at,
            "updated_at": utc_now_iso(),
            "last_progress_at": last_prog,
            "active_jobs": jobs_snap,
            "inflight_operations": ops,
            "quota_wait": quota_wait,
            "disk_free_gb": disk_free_gb,
        }

    def flush(self, active_jobs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        snap = self.build_snapshot(active_jobs=active_jobs)
        try:
            _atomic_write_text(self.path, json.dumps(snap, ensure_ascii=False, indent=2))
        except Exception:
            pass
        return snap


runtime_heartbeat = RuntimeHeartbeat()


# ---------------------------------------------------------------------------
# Active Job ContextVar (allows LLM client to emit retries & quota status)
# ---------------------------------------------------------------------------
_ACTIVE_JOB: ContextVar[Any] = ContextVar("d2l_active_job", default=None)


@contextmanager
def bind_active_job(job: Any) -> Iterator[None]:
    token = _ACTIVE_JOB.set(job)
    try:
        yield
    finally:
        _ACTIVE_JOB.reset(token)


def get_active_job() -> Any:
    return _ACTIVE_JOB.get()


# ---------------------------------------------------------------------------
# LLM Audit Context & Ledger (projects/<project_id>/llm_audit.jsonl)
# ---------------------------------------------------------------------------
@dataclass
class LLMAuditScope:
    project_dir: Path | None = None
    project_id: str = ""
    stage: str = ""
    step_id: str = ""
    lesson_id: str = ""
    asset_id: str = ""
    parent: LLMAuditScope | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    engines: list[str] = field(default_factory=list)
    roles: list[str] = field(default_factory=list)
    base_urls: list[str] = field(default_factory=list)
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    latency_ms: int = 0

    def record_usage(
        self,
        *,
        model: str,
        role: str,
        base_url: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        cached_tokens: int,
        latency_ms: int,
    ) -> None:
        with self._lock:
            if model and model not in self.engines:
                self.engines.append(model)
            if role and role not in self.roles:
                self.roles.append(role)
            if base_url and base_url not in self.base_urls:
                self.base_urls.append(base_url)
            self.llm_calls += 1
            self.prompt_tokens += max(0, prompt_tokens)
            self.completion_tokens += max(0, completion_tokens)
            self.total_tokens += max(0, total_tokens)
            self.cached_tokens += max(0, cached_tokens)
            self.latency_ms += max(0, latency_ms)
        if self.parent is not None:
            self.parent.record_usage(
                model=model,
                role=role,
                base_url=base_url,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cached_tokens=cached_tokens,
                latency_ms=latency_ms,
            )

    def to_fingerprint(self, note: str = "") -> StepFingerprint:
        with self._lock:
            return StepFingerprint(
                engines=list(self.engines),
                roles=list(self.roles),
                base_urls=list(self.base_urls),
                llm_calls=self.llm_calls,
                prompt_tokens=self.prompt_tokens,
                completion_tokens=self.completion_tokens,
                total_tokens=self.total_tokens,
                cached_tokens=self.cached_tokens,
                latency_ms=self.latency_ms,
                note=note,
            )


_CURRENT_AUDIT_SCOPE: ContextVar[LLMAuditScope | None] = ContextVar("d2l_audit_scope", default=None)


@contextmanager
def audit_context(
    *,
    project_dir: Path | None = None,
    project_id: str | None = None,
    stage: str | None = None,
    step_id: str | None = None,
    lesson_id: str | None = None,
    asset_id: str | None = None,
) -> Iterator[LLMAuditScope]:
    parent = _CURRENT_AUDIT_SCOPE.get()
    eff_project_dir = project_dir if project_dir is not None else (parent.project_dir if parent else None)
    eff_project_id = (
        project_id
        if project_id is not None
        else (eff_project_dir.name if eff_project_dir is not None else (parent.project_id if parent else ""))
    )
    scope = LLMAuditScope(
        project_dir=eff_project_dir,
        project_id=eff_project_id,
        stage=stage if stage is not None else (parent.stage if parent else ""),
        step_id=step_id if step_id is not None else (parent.step_id if parent else ""),
        lesson_id=lesson_id if lesson_id is not None else (parent.lesson_id if parent else ""),
        asset_id=asset_id if asset_id is not None else (parent.asset_id if parent else ""),
        parent=parent,
    )
    token = _CURRENT_AUDIT_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _CURRENT_AUDIT_SCOPE.reset(token)


def get_current_audit_scope() -> LLMAuditScope | None:
    return _CURRENT_AUDIT_SCOPE.get()


def local_engine_fingerprint(engine: str, note: str = "", extra_engines: list[str] | None = None) -> StepFingerprint:
    engines = [engine]
    if extra_engines:
        for e in extra_engines:
            if e and e not in engines:
                engines.append(e)
    return StepFingerprint(engines=engines, note=note)


def append_llm_audit(
    *,
    role: str,
    base_url: str,
    model_requested: str,
    model_actual: str = "",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    cached_tokens: int = 0,
    latency_ms: int = 0,
    status: str = "success",
    error: str = "",
) -> dict[str, Any]:
    """Record a single LLM invocation into both the active scope and `<project_dir>/llm_audit.jsonl`."""
    scope = _CURRENT_AUDIT_SCOPE.get()
    eff_model = (model_actual or model_requested).strip()
    eff_total = total_tokens if total_tokens > 0 else (prompt_tokens + completion_tokens)

    if scope is not None:
        scope.record_usage(
            model=eff_model,
            role=role,
            base_url=base_url,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=eff_total,
            cached_tokens=cached_tokens,
            latency_ms=latency_ms,
        )

    entry: dict[str, Any] = {
        "timestamp": utc_now_iso(),
        "project_id": scope.project_id if scope else "",
        "stage": scope.stage if scope else "",
        "step_id": scope.step_id if scope else "",
        "lesson_id": scope.lesson_id if scope else "",
        "asset_id": scope.asset_id if scope else "",
        "role": role,
        "base_url": base_url,
        "model_requested": model_requested,
        "model_actual": eff_model,
        "prompt_tokens": max(0, int(prompt_tokens)),
        "completion_tokens": max(0, int(completion_tokens)),
        "total_tokens": max(0, int(eff_total)),
        "cached_tokens": max(0, int(cached_tokens)),
        "latency_ms": max(0, int(latency_ms)),
        "status": status,
        "error": error[:400] if error else "",
    }

    target_file: Path | None = None
    if scope is not None and scope.project_dir is not None and scope.project_dir.exists():
        target_file = scope.project_dir / "llm_audit.jsonl"
    else:
        target_file = get_logs_dir() / "llm_audit_global.jsonl"

    line = json.dumps(entry, ensure_ascii=False)
    try:
        with _AUDIT_WRITE_LOCK:
            target_file.parent.mkdir(parents=True, exist_ok=True)
            with target_file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass
    return entry


def summarize_project_audit(project_dir: Path, recent_limit: int = 50) -> dict[str, Any]:
    """Aggregate `<project_dir>/llm_audit.jsonl` into totals, by_stage, by_model, by_lesson, and recent calls."""
    ledger_path = project_dir / "llm_audit.jsonl"
    entries: list[dict[str, Any]] = []
    if ledger_path.exists():
        for raw in ledger_path.read_text(encoding="utf-8", errors="replace").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                entries.append(json.loads(raw))
            except Exception:
                continue

    def _empty_bucket() -> dict[str, Any]:
        return {
            "calls": 0,
            "success_calls": 0,
            "failed_calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "cached_tokens": 0,
            "latency_ms": 0,
            "models": [],
        }

    def _accumulate(bucket: dict[str, Any], e: dict[str, Any]) -> None:
        bucket["calls"] += 1
        if e.get("status") == "success":
            bucket["success_calls"] += 1
        else:
            bucket["failed_calls"] += 1
        bucket["prompt_tokens"] += int(e.get("prompt_tokens") or 0)
        bucket["completion_tokens"] += int(e.get("completion_tokens") or 0)
        bucket["total_tokens"] += int(e.get("total_tokens") or 0)
        bucket["cached_tokens"] += int(e.get("cached_tokens") or 0)
        bucket["latency_ms"] += int(e.get("latency_ms") or 0)
        m = str(e.get("model_actual") or e.get("model_requested") or "").strip()
        if m and m not in bucket["models"]:
            bucket["models"].append(m)

    totals = _empty_bucket()
    by_stage: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    by_lesson: dict[str, dict[str, Any]] = {}

    for e in entries:
        _accumulate(totals, e)

        st = str(e.get("stage") or "unknown")
        if st not in by_stage:
            by_stage[st] = _empty_bucket()
        _accumulate(by_stage[st], e)

        mod = str(e.get("model_actual") or e.get("model_requested") or "unknown")
        if mod not in by_model:
            by_model[mod] = _empty_bucket()
        _accumulate(by_model[mod], e)

        lid = str(e.get("lesson_id") or "")
        if lid:
            if lid not in by_lesson:
                by_lesson[lid] = {**_empty_bucket(), "by_step": {}}
            _accumulate(by_lesson[lid], e)
            sid = str(e.get("step_id") or st)
            if sid not in by_lesson[lid]["by_step"]:
                by_lesson[lid]["by_step"][sid] = _empty_bucket()
            _accumulate(by_lesson[lid]["by_step"][sid], e)

    return {
        "project_id": project_dir.name,
        "ledger_path": str(ledger_path),
        "totals": totals,
        "by_stage": by_stage,
        "by_model": by_model,
        "by_lesson": by_lesson,
        "recent_calls": entries[-recent_limit:][::-1],
    }
