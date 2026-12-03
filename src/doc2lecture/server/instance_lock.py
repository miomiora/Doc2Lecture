"""OS-level single-instance lock and port guard for `d2l ui` (prevents Windows duplicate ghost servers)."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

from doc2lecture.engine.observability import _atomic_write_text
from doc2lecture.engine.state import local_now_iso

EXIT_CODE_ALREADY_RUNNING = 3


class InstanceAlreadyRunningError(RuntimeError):
    def __init__(self, message: str, existing: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.existing = existing or {}


def _is_port_listening(host: str, port: int, timeout: float = 0.4) -> bool:
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    try:
        with socket.create_connection((probe_host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _terminate_pid(pid: int, force: bool = False) -> None:
    if pid <= 0 or pid == os.getpid():
        return
    if os.name == "nt":
        args = ["taskkill", "/T", "/PID", str(pid)]
        if force:
            args.insert(1, "/F")
        try:
            subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        except Exception:
            pass
        return
    try:
        os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
    except Exception:
        pass


class SingleInstanceLock:
    """Exclusive OS-kernel file lock scoped to `projects_root` so two Web servers can never double-run."""

    def __init__(self, projects_root: Path, host: str = "127.0.0.1", port: int = 8765) -> None:
        self.projects_root = projects_root.resolve()
        self.host = host
        self.port = port
        self.lock_path = self.projects_root / ".d2l_ui.lock"
        self.meta_path = self.projects_root / ".d2l_ui.meta.json"
        self._fd: int | None = None

    def read_existing_meta(self) -> dict[str, Any]:
        if not self.meta_path.exists():
            return {}
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _try_lock_fd(self, fd: int) -> bool:
        if os.name == "nt":
            import msvcrt

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                return False
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                return False

    def _unlock_fd(self, fd: int) -> None:
        if os.name == "nt":
            import msvcrt

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass

    def acquire(self, *, replace: bool = False, check_port: bool = True) -> None:
        self.projects_root.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT
        fd = os.open(str(self.lock_path), flags, 0o600)
        try:
            # Ensure at least 1 byte exists for Windows byte-range locking
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"1")
        except OSError:
            pass

        if not self._try_lock_fd(fd):
            meta = self.read_existing_meta()
            old_pid = int(meta.get("pid") or 0)
            if replace and old_pid > 0 and old_pid != os.getpid():
                # Graceful termination first so running batch saves clean_shutdown=True
                _terminate_pid(old_pid, force=False)
                deadline = time.monotonic() + 6.0
                acquired = False
                while time.monotonic() < deadline:
                    time.sleep(0.25)
                    if self._try_lock_fd(fd):
                        acquired = True
                        break
                if not acquired:
                    _terminate_pid(old_pid, force=True)
                    deadline2 = time.monotonic() + 4.0
                    while time.monotonic() < deadline2:
                        time.sleep(0.25)
                        if self._try_lock_fd(fd):
                            acquired = True
                            break
                if not acquired:
                    os.close(fd)
                    raise InstanceAlreadyRunningError(
                        f"无法接管旧的 Doc2Lecture Web 实例 (PID={old_pid})，请手动关闭旧进程后重试。",
                        existing=meta,
                    )
            else:
                os.close(fd)
                old_url = f"http://{meta.get('host', self.host)}:{meta.get('port', self.port)}"
                started = meta.get("started_at") or "未知"
                pid_str = str(old_pid) if old_pid > 0 else "未知"
                raise InstanceAlreadyRunningError(
                    f"检测到已有 Doc2Lecture Web 实例正在运行（PID={pid_str}，地址 {old_url}，启动于 {started}）。"
                    "为防止双进程同时调用 API 并踩踏同一课程目录，已阻止重复启动。"
                    "请直接使用已打开的页面，或使用 `uv run d2l ui --replace` 优雅关闭旧实例并自动续跑。",
                    existing=meta,
                )

        if check_port and _is_port_listening(self.host, self.port):
            self._unlock_fd(fd)
            os.close(fd)
            raise InstanceAlreadyRunningError(
                f"端口 {self.host}:{self.port} 已被其他进程占用。"
                "请先关闭占用该端口的旧服务，或通过 `--port` 指定其他端口。",
                existing={"host": self.host, "port": self.port},
            )

        self._fd = fd
        meta_out = {
            "pid": os.getpid(),
            "host": self.host,
            "port": self.port,
            "projects_root": str(self.projects_root),
            "started_at": local_now_iso(),
        }
        try:
            _atomic_write_text(self.meta_path, json.dumps(meta_out, ensure_ascii=False, indent=2))
        except Exception:
            pass

    def release(self) -> None:
        if self._fd is not None:
            fd = self._fd
            self._fd = None
            self._unlock_fd(fd)
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            meta = self.read_existing_meta()
            if meta.get("pid") == os.getpid():
                self.meta_path.unlink(missing_ok=True)
        except Exception:
            pass
