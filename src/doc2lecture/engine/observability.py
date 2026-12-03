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
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from doc2lecture.config import get_repo_root
from doc2lecture.engine.state import StepFingerprint, local_now_iso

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


class _LocalIsoFormatter(logging.Formatter):
    """Format log timestamps in the host's local timezone with explicit ISO offset (e.g. +08:00)."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="seconds", sep=" ")


def configure_runtime_logging(log_dir: Path | None = None, level: int = logging.INFO) -> Path:
    """Configure UTF-8 rotating file logging to `<repo>/logs/server.log` (idempotent)."""
    global _LOGGING_CONFIGURED
    target_dir = log_dir or get_logs_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    log_path = target_dir / "server.log"

    with _LOGGING_LOCK:
        if _LOGGING_CONFIGURED:
            return log_path

        formatter = _LocalIsoFormatter(
            fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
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
        "timestamp": local_now_iso(),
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
    started_at: str = field(default_factory=local_now_iso)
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
        self._started_at = local_now_iso()
        self._ops: dict[str, InFlightOp] = {}
        self._quota_wait: dict[str, Any] | None = None
        self._last_progress_at: str = self._started_at
        self._last_jobs_snapshot: list[dict[str, Any]] = []

    @property
    def path(self) -> Path:
        return self._path or (get_logs_dir() / "runtime_heartbeat.json")

    def mark_progress(self) -> None:
        with self._lock:
            self._last_progress_at = local_now_iso()

    def set_quota_wait(self, info: dict[str, Any] | None) -> None:
        with self._lock:
            self._quota_wait = info
            self._last_progress_at = local_now_iso()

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
            self._last_progress_at = local_now_iso()
        try:
            yield op
        finally:
            with self._lock:
                self._ops.pop(op_id, None)
                self._last_progress_at = local_now_iso()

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
            "updated_at": local_now_iso(),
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
    reasoning_tokens: int = 0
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
        reasoning_tokens: int = 0,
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
            self.reasoning_tokens += max(0, reasoning_tokens)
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
                reasoning_tokens=reasoning_tokens,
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
                reasoning_tokens=self.reasoning_tokens,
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
    reasoning_tokens: int = 0,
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
            reasoning_tokens=reasoning_tokens,
            total_tokens=eff_total,
            cached_tokens=cached_tokens,
            latency_ms=latency_ms,
        )

    entry: dict[str, Any] = {
        "timestamp": local_now_iso(),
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
        "reasoning_tokens": max(0, int(reasoning_tokens)),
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

    if scope is not None and scope.project_dir is not None and scope.project_dir.exists():
        try:
            if scope.lesson_id:
                write_lesson_usage_report(scope.project_dir, scope.lesson_id)
            write_project_usage_summary(scope.project_dir)
        except Exception:
            pass
    return entry


def estimate_usage_cost_rmb(
    model: str,
    prompt_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
) -> tuple[float, float] | None:
    """Return (offpeak_rmb, peak_rmb) for models with known official RMB rate cards, else None."""
    low = (model or "").strip().lower()
    if not low:
        return None
    # Official DeepSeek RMB rates per 1M tokens: (hit_off, miss_off, out_off, hit_peak, miss_peak, out_peak)
    if "deepseek" in low and "flash" in low:
        rates = (0.02, 1.00, 4.00, 0.04, 2.00, 8.00)
    elif "deepseek" in low and ("v4-pro" in low or "v4_pro" in low or "v4 pro" in low):
        rates = (0.15, 4.50, 13.50, 0.30, 9.00, 27.00)
    elif low in ("deepseek-chat", "deepseek-reasoner") or "deepseek-v3" in low:
        rates = (0.20, 2.00, 3.00, 0.20, 2.00, 3.00)
    else:
        return None

    pt = max(0, int(prompt_tokens))
    hit = min(pt, max(0, int(cached_tokens)))
    miss = max(0, pt - hit)
    ct = max(0, int(completion_tokens))
    off = (hit * rates[0] + miss * rates[1] + ct * rates[2]) / 1_000_000.0
    peak = (hit * rates[3] + miss * rates[4] + ct * rates[5]) / 1_000_000.0
    return off, peak


def _empty_audit_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "success_calls": 0,
        "failed_calls": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
        "cached_tokens": 0,
        "cache_hit_rate": 0.0,
        "reasoning_ratio": 0.0,
        "estimated_cost_rmb_offpeak": None,
        "estimated_cost_rmb_peak": None,
        "latency_ms": 0,
        "models": [],
        "roles": [],
        "base_urls": [],
    }


def _accumulate_audit_bucket(bucket: dict[str, Any], e: dict[str, Any]) -> None:
    bucket["calls"] += 1
    if e.get("status") == "success":
        bucket["success_calls"] += 1
    else:
        bucket["failed_calls"] += 1
    pt = int(e.get("prompt_tokens") or 0)
    ct = int(e.get("completion_tokens") or 0)
    rt = int(e.get("reasoning_tokens") or 0)
    tt = int(e.get("total_tokens") or 0)
    cached = int(e.get("cached_tokens") or 0)
    bucket["prompt_tokens"] += pt
    bucket["completion_tokens"] += ct
    bucket["reasoning_tokens"] += rt
    bucket["total_tokens"] += tt
    bucket["cached_tokens"] += cached
    bucket["latency_ms"] += int(e.get("latency_ms") or 0)
    bucket["cache_hit_rate"] = (
        round(bucket["cached_tokens"] / bucket["prompt_tokens"], 4) if bucket["prompt_tokens"] > 0 else 0.0
    )
    bucket["reasoning_ratio"] = (
        round(bucket["reasoning_tokens"] / bucket["completion_tokens"], 4)
        if bucket["completion_tokens"] > 0
        else 0.0
    )
    m = str(e.get("model_actual") or e.get("model_requested") or "").strip()
    if m and m not in bucket["models"]:
        bucket["models"].append(m)
    cost = estimate_usage_cost_rmb(m, pt, cached, ct)
    if cost is not None:
        prev_off = float(bucket["estimated_cost_rmb_offpeak"] or 0.0)
        prev_peak = float(bucket["estimated_cost_rmb_peak"] or 0.0)
        bucket["estimated_cost_rmb_offpeak"] = round(prev_off + cost[0], 4)
        bucket["estimated_cost_rmb_peak"] = round(prev_peak + cost[1], 4)
    role = str(e.get("role") or "").strip()
    if role and role not in bucket["roles"]:
        bucket["roles"].append(role)
    burl = str(e.get("base_url") or "").strip()
    if burl and burl not in bucket["base_urls"]:
        bucket["base_urls"].append(burl)


def _read_audit_entries(project_dir: Path) -> list[dict[str, Any]]:
    ledger_path = project_dir / "llm_audit.jsonl"
    if not ledger_path.exists():
        return []
    entries: list[dict[str, Any]] = []
    for raw in ledger_path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            entries.append(json.loads(raw))
        except Exception:
            continue
    return entries


def _stage_key_for_step(step_id: str) -> str:
    if step_id.startswith("A"):
        return "stage1"
    if step_id.startswith("B"):
        return "stage2"
    if step_id.startswith("C"):
        return "stage3"
    if step_id.startswith("D"):
        return "stage4"
    return "other"


def _resolve_lesson_title(project_dir: Path, lesson_id: str) -> str:
    spec_path = project_dir / "lessons" / lesson_id / "stage2_script" / "lesson_spec.json"
    if spec_path.exists():
        try:
            data = json.loads(spec_path.read_text(encoding="utf-8"))
            if data.get("lesson_title"):
                return str(data["lesson_title"])
        except Exception:
            pass
    plan_path = project_dir / "stage1_curriculum" / "curriculum_plan.json"
    if plan_path.exists():
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            for m in plan.get("modules") or []:
                for ch in m.get("chapters") or []:
                    for les in ch.get("lessons") or []:
                        if les.get("lesson_id") == lesson_id and les.get("lesson_title"):
                            return str(les["lesson_title"])
        except Exception:
            pass
    return ""


def build_lesson_usage_report(project_dir: Path, lesson_id: str, *, include_calls: bool = True) -> dict[str, Any]:
    """Build a complete per-lesson, per-stage model fingerprint & token consumption report."""
    lesson_dir = project_dir / "lessons" / lesson_id
    all_entries = _read_audit_entries(project_dir)
    lesson_entries = [e for e in all_entries if str(e.get("lesson_id") or "") == lesson_id]

    totals = _empty_audit_bucket()
    stages: dict[str, dict[str, Any]] = {}

    for e in lesson_entries:
        _accumulate_audit_bucket(totals, e)
        st_name = str(e.get("stage") or _stage_key_for_step(str(e.get("step_id") or "")) or "unknown")
        if st_name not in stages:
            stages[st_name] = {**_empty_audit_bucket(), "steps": {}, "assets": {}}
        _accumulate_audit_bucket(stages[st_name], e)

        sid = str(e.get("step_id") or st_name)
        if sid not in stages[st_name]["steps"]:
            stages[st_name]["steps"][sid] = _empty_audit_bucket()
        _accumulate_audit_bucket(stages[st_name]["steps"][sid], e)

        aid = str(e.get("asset_id") or "")
        if aid:
            if aid not in stages[st_name]["assets"]:
                stages[st_name]["assets"][aid] = _empty_audit_bucket()
            _accumulate_audit_bucket(stages[st_name]["assets"][aid], e)

    # Merge persisted step fingerprints from lesson_status.json (captures local engines like Qwen3-TTS / FFmpeg
    # as well as historical step fingerprints even if ledger entries were cleared).
    status_path = lesson_dir / "lesson_status.json"
    if status_path.exists():
        try:
            ls_data = json.loads(status_path.read_text(encoding="utf-8"))
            steps_map = ls_data.get("steps") or {}
            for sid, srec in steps_map.items():
                st_name = _stage_key_for_step(sid)
                if st_name not in stages:
                    stages[st_name] = {**_empty_audit_bucket(), "steps": {}, "assets": {}}
                fp = srec.get("fingerprint") or {}
                step_entry = stages[st_name]["steps"].get(sid)
                if step_entry is None:
                    step_entry = _empty_audit_bucket()
                    stages[st_name]["steps"][sid] = step_entry
                step_entry["status"] = srec.get("status", "")
                step_entry["start_time"] = srec.get("start_time")
                step_entry["end_time"] = srec.get("end_time")
                fp_engines = list(fp.get("engines") or [])
                if fp_engines:
                    step_entry["engines"] = fp_engines
                    for eng in fp_engines:
                        if not eng.startswith("local:") and eng not in step_entry["models"]:
                            step_entry["models"].append(eng)
                        if not eng.startswith("local:") and eng not in stages[st_name]["models"]:
                            stages[st_name]["models"].append(eng)
                else:
                    step_entry["engines"] = list(step_entry["models"])
                if fp.get("note"):
                    step_entry["note"] = str(fp["note"])
                # Backfill token stats from fingerprint if ledger had zero records for this step
                if step_entry["calls"] == 0 and int(fp.get("llm_calls") or 0) > 0:
                    step_entry["calls"] = int(fp.get("llm_calls") or 0)
                    step_entry["prompt_tokens"] = int(fp.get("prompt_tokens") or 0)
                    step_entry["completion_tokens"] = int(fp.get("completion_tokens") or 0)
                    step_entry["reasoning_tokens"] = int(fp.get("reasoning_tokens") or 0)
                    step_entry["total_tokens"] = int(fp.get("total_tokens") or 0)
                    step_entry["cached_tokens"] = int(fp.get("cached_tokens") or 0)
                    step_entry["cache_hit_rate"] = (
                        round(step_entry["cached_tokens"] / step_entry["prompt_tokens"], 4)
                        if step_entry["prompt_tokens"] > 0
                        else 0.0
                    )
                    step_entry["reasoning_ratio"] = (
                        round(step_entry["reasoning_tokens"] / step_entry["completion_tokens"], 4)
                        if step_entry["completion_tokens"] > 0
                        else 0.0
                    )
                    step_entry["latency_ms"] = int(fp.get("latency_ms") or 0)
        except Exception:
            pass

    # Clean empty assets dicts for non-asset stages and order stages cleanly
    stage_order = ["stage2", "stage2_revise", "stage3", "stage4", "stage4_redraw"]
    ordered_stages: dict[str, Any] = {}
    for k in stage_order + [sk for sk in sorted(stages.keys()) if sk not in stage_order]:
        if k in stages:
            st_obj = dict(stages[k])
            if not st_obj.get("assets"):
                st_obj.pop("assets", None)
            ordered_stages[k] = st_obj

    report: dict[str, Any] = {
        "schema_version": "1.0",
        "updated_at": local_now_iso(),
        "project_id": project_dir.name,
        "lesson_id": lesson_id,
        "lesson_title": _resolve_lesson_title(project_dir, lesson_id),
        "usage_file_path": str(lesson_dir / "llm_usage.json"),
        "totals": totals,
        "stages": ordered_stages,
    }
    if include_calls:
        report["calls"] = lesson_entries
    return report


def write_lesson_usage_report(project_dir: Path, lesson_id: str) -> dict[str, Any]:
    """Persist per-lesson structured LLM & token usage to `lessons/<lesson_id>/llm_usage.json`."""
    report = build_lesson_usage_report(project_dir, lesson_id, include_calls=True)
    lesson_dir = project_dir / "lessons" / lesson_id
    if lesson_dir.exists():
        _atomic_write_text(lesson_dir / "llm_usage.json", json.dumps(report, ensure_ascii=False, indent=2))
    return report


def build_stage1_usage_report(project_dir: Path) -> dict[str, Any]:
    """Build structured Stage 1 (project-level curriculum planning) LLM & engine usage report."""
    all_entries = _read_audit_entries(project_dir)
    s1_entries = [
        e
        for e in all_entries
        if not str(e.get("lesson_id") or "")
        and str(e.get("stage") or "").startswith("stage1")
    ]
    totals = _empty_audit_bucket()
    steps: dict[str, dict[str, Any]] = {}

    for e in s1_entries:
        _accumulate_audit_bucket(totals, e)
        sid = str(e.get("step_id") or e.get("stage") or "stage1")
        if sid not in steps:
            steps[sid] = _empty_audit_bucket()
        _accumulate_audit_bucket(steps[sid], e)

    pstatus_path = project_dir / "project_status.json"
    if pstatus_path.exists():
        try:
            ps_data = json.loads(pstatus_path.read_text(encoding="utf-8"))
            for sid, srec in (ps_data.get("steps") or {}).items():
                fp = srec.get("fingerprint") or {}
                step_entry = steps.get(sid)
                if step_entry is None:
                    step_entry = _empty_audit_bucket()
                    steps[sid] = step_entry
                step_entry["status"] = srec.get("status", "")
                step_entry["start_time"] = srec.get("start_time")
                step_entry["end_time"] = srec.get("end_time")
                fp_engines = list(fp.get("engines") or [])
                step_entry["engines"] = fp_engines if fp_engines else list(step_entry["models"])
                if fp.get("note"):
                    step_entry["note"] = str(fp["note"])
        except Exception:
            pass

    return {"totals": totals, "steps": steps}


def write_project_usage_summary(project_dir: Path) -> dict[str, Any]:
    """Persist structured project-level LLM usage summary to `<project_dir>/llm_usage_summary.json`."""
    summary = summarize_project_audit(project_dir, recent_limit=50)
    summary["schema_version"] = "1.0"
    summary["updated_at"] = local_now_iso()
    summary["summary_file_path"] = str(project_dir / "llm_usage_summary.json")
    summary["stage1"] = build_stage1_usage_report(project_dir)
    if project_dir.exists():
        _atomic_write_text(project_dir / "llm_usage_summary.json", json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def summarize_project_audit(project_dir: Path, recent_limit: int = 50) -> dict[str, Any]:
    """Aggregate `<project_dir>/llm_audit.jsonl` into totals, by_stage, by_model, by_lesson, and recent calls."""
    ledger_path = project_dir / "llm_audit.jsonl"
    entries = _read_audit_entries(project_dir)

    totals = _empty_audit_bucket()
    by_stage: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    by_lesson: dict[str, dict[str, Any]] = {}

    for e in entries:
        _accumulate_audit_bucket(totals, e)

        st = str(e.get("stage") or "unknown")
        if st not in by_stage:
            by_stage[st] = _empty_audit_bucket()
        _accumulate_audit_bucket(by_stage[st], e)

        mod = str(e.get("model_actual") or e.get("model_requested") or "unknown")
        if mod not in by_model:
            by_model[mod] = _empty_audit_bucket()
        _accumulate_audit_bucket(by_model[mod], e)

        lid = str(e.get("lesson_id") or "")
        if lid:
            if lid not in by_lesson:
                by_lesson[lid] = {**_empty_audit_bucket(), "by_stage": {}, "by_step": {}}
            _accumulate_audit_bucket(by_lesson[lid], e)
            if st not in by_lesson[lid]["by_stage"]:
                by_lesson[lid]["by_stage"][st] = _empty_audit_bucket()
            _accumulate_audit_bucket(by_lesson[lid]["by_stage"][st], e)
            sid = str(e.get("step_id") or st)
            if sid not in by_lesson[lid]["by_step"]:
                by_lesson[lid]["by_step"][sid] = _empty_audit_bucket()
            _accumulate_audit_bucket(by_lesson[lid]["by_step"][sid], e)

    return {
        "project_id": project_dir.name,
        "ledger_path": str(ledger_path),
        "summary_file_path": str(project_dir / "llm_usage_summary.json"),
        "totals": totals,
        "by_stage": by_stage,
        "by_model": by_model,
        "by_lesson": by_lesson,
        "recent_calls": entries[-recent_limit:][::-1],
    }
