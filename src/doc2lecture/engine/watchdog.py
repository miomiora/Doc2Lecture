"""Deterministic zero-LLM external Watchdog supervisor for unattended 100+ lesson production (`d2l watch`)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from doc2lecture.engine.observability import get_logs_dir, record_incident, tail_file_lines


@dataclass
class WatchdogConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    projects_root: Path = Path("projects")
    open_browser: bool = True
    poll_interval_seconds: float = 15.0
    heartbeat_stall_seconds: float = 600.0   # 10 min without event-loop heartbeat -> hung process
    progress_stall_seconds: float = 1800.0   # 30 min with active non-quota job and zero progress -> stuck
    max_restarts_per_hour: int = 5
    restart_cooldown_seconds: float = 5.0
    startup_grace_seconds: float = 45.0


def _parse_iso(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt.timestamp()
    except Exception:
        return None


def evaluate_heartbeat_health(
    snapshot: dict[str, Any] | None,
    *,
    now_ts: float,
    process_uptime_seconds: float,
    startup_grace_seconds: float = 45.0,
    heartbeat_stall_seconds: float = 600.0,
    progress_stall_seconds: float = 1800.0,
) -> tuple[bool, str, str]:
    """Pure deterministic health evaluation for Watchdog.

    Returns (is_healthy, category, reason).
    - Never flags WAITING_QUOTA as unhealthy (intentional rolling-window cooldown).
    """
    if process_uptime_seconds < startup_grace_seconds:
        return True, "ok", "startup_grace"

    if not snapshot:
        if process_uptime_seconds >= heartbeat_stall_seconds:
            return False, "heartbeat_missing", f"进程已启动 {int(process_uptime_seconds)}s 仍未生成心跳文件"
        return True, "ok", "awaiting_first_heartbeat"

    active_jobs = snapshot.get("active_jobs") or []
    quota_wait = snapshot.get("quota_wait")
    updated_ts = _parse_iso(snapshot.get("updated_at"))
    last_prog_ts = _parse_iso(snapshot.get("last_progress_at"))

    if updated_ts is not None:
        hb_age = now_ts - updated_ts
        if hb_age > heartbeat_stall_seconds:
            return False, "heartbeat_stall", f"事件循环心跳已停滞 {int(hb_age)}s（阈值 {int(heartbeat_stall_seconds)}s）"

    if not active_jobs:
        return True, "ok", "idle"

    # If any job is intentionally waiting on quota cooldown, it is healthy.
    if quota_wait or any(str(j.get("status", "")).upper() == "WAITING_QUOTA" for j in active_jobs):
        return True, "ok", "waiting_quota"

    if last_prog_ts is not None:
        prog_age = now_ts - last_prog_ts
        if prog_age > progress_stall_seconds:
            return False, "progress_stall", f"活跃任务已超过 {int(prog_age)}s 无任何进展或日志输出（阈值 {int(progress_stall_seconds)}s）"

    return True, "ok", "active_healthy"


def _kill_process_tree(pid: int) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
            return
        except Exception:
            pass
    try:
        os.kill(pid, 9)
    except Exception:
        pass


def run_watchdog_loop(
    cfg: WatchdogConfig,
    *,
    on_event: Callable[[str], None] | None = None,
) -> int:
    """Supervise `d2l ui` continuously: restart on crash/stall, record incidents, respect circuit breaker."""

    def _emit(msg: str) -> None:
        if on_event:
            on_event(msg)

    logs_dir = get_logs_dir()
    hb_path = logs_dir / "runtime_heartbeat.json"
    server_log_path = logs_dir / "server.log"

    restart_timestamps: list[float] = []
    launch_count = 0
    proc: subprocess.Popen[Any] | None = None

    def _spawn() -> subprocess.Popen[Any]:
        nonlocal launch_count
        launch_count += 1
        cmd = [
            sys.executable,
            "-m",
            "doc2lecture.cli",
            "ui",
            "--host",
            cfg.host,
            "--port",
            str(cfg.port),
            "--projects-root",
            str(cfg.projects_root),
            "--open" if (cfg.open_browser and launch_count == 1) else "--no-open",
        ]
        _emit(f"[Watchdog] 启动第 {launch_count} 次 d2l ui 子进程：{' '.join(cmd)}")
        return subprocess.Popen(cmd)

    def _check_circuit_breaker(now_ts: float) -> bool:
        nonlocal restart_timestamps
        restart_timestamps = [t for t in restart_timestamps if now_ts - t <= 3600.0]
        if len(restart_timestamps) >= cfg.max_restarts_per_hour:
            msg = (
                f"Watchdog 熔断触发：过去 1 小时内已自动重启 {len(restart_timestamps)} 次（上限 {cfg.max_restarts_per_hour} 次），"
                f"停止自动重启以避免死循环。请检查 {logs_dir / 'incidents.jsonl'} 与 {server_log_path}。"
            )
            record_incident(
                "circuit_breaker",
                msg,
                severity="critical",
                details={"restarts_in_last_hour": len(restart_timestamps), "log_tail": tail_file_lines(server_log_path, 30)},
            )
            _emit(f"[Watchdog] ⛔ {msg}")
            return False
        restart_timestamps.append(now_ts)
        return True

    try:
        proc = _spawn()
        proc_started_mono = time.monotonic()

        while True:
            time.sleep(max(1.0, cfg.poll_interval_seconds))
            now_ts = time.time()
            exit_code = proc.poll()

            if exit_code is not None:
                if exit_code == 0:
                    _emit("[Watchdog] d2l ui 正常退出（exit=0），守护结束。")
                    return 0
                if exit_code == 3:
                    _emit("[Watchdog] ⛔ 检测到已有另一个 Doc2Lecture Web 实例在运行（端口或目录锁冲突），停止守护以避免重复启动。")
                    return 3
                tail = tail_file_lines(server_log_path, 30)
                record_incident(
                    "process_crash",
                    f"d2l ui 进程异常退出（exit={exit_code}），即将自动重启并断点续跑。",
                    severity="error",
                    details={"exit_code": exit_code, "log_tail": tail},
                )
                _emit(f"[Watchdog] ⚠ d2l ui 异常退出 (exit={exit_code})，记录事故并准备重启...")
                if not _check_circuit_breaker(now_ts):
                    return 2
                time.sleep(cfg.restart_cooldown_seconds)
                proc = _spawn()
                proc_started_mono = time.monotonic()
                continue

            # Process is alive — inspect heartbeat snapshot
            snap: dict[str, Any] | None = None
            if hb_path.exists():
                try:
                    raw = json.loads(hb_path.read_text(encoding="utf-8"))
                    if raw.get("pid") == proc.pid:
                        snap = raw
                except Exception:
                    snap = None

            uptime = time.monotonic() - proc_started_mono
            healthy, category, reason = evaluate_heartbeat_health(
                snap,
                now_ts=now_ts,
                process_uptime_seconds=uptime,
                startup_grace_seconds=cfg.startup_grace_seconds,
                heartbeat_stall_seconds=cfg.heartbeat_stall_seconds,
                progress_stall_seconds=cfg.progress_stall_seconds,
            )
            if not healthy:
                tail = tail_file_lines(server_log_path, 30)
                record_incident(
                    category,
                    f"Watchdog 检测到服务僵死：{reason}，强制重启进程并自动续跑批量队列。",
                    severity="error",
                    details={"pid": proc.pid, "uptime_s": int(uptime), "reason": reason, "log_tail": tail},
                )
                _emit(f"[Watchdog] ⚠ 检测到服务僵死 ({category}: {reason})，正在重启 PID={proc.pid}...")
                _kill_process_tree(proc.pid)
                try:
                    proc.wait(timeout=10)
                except Exception:
                    pass
                if not _check_circuit_breaker(now_ts):
                    return 2
                time.sleep(cfg.restart_cooldown_seconds)
                proc = _spawn()
                proc_started_mono = time.monotonic()
    except KeyboardInterrupt:
        _emit("[Watchdog] 收到 Ctrl+C，正在优雅关闭 d2l ui 子进程...")
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=10)
            except Exception:
                _kill_process_tree(proc.pid)
        return 0
