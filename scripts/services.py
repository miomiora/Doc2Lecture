"""Local process manager for Doc2Lecture media services (no Hub required).

Usage:
  uv run python scripts/services.py start            # Start all 7 services
  uv run python scripts/services.py start --only tts asr audio
  uv run python scripts/services.py status           # Probe health endpoints
  uv run python scripts/services.py stop             # Stop running managed services
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
LOGS_DIR = REPO_ROOT / "logs"
PID_FILE = LOGS_DIR / "services.pids.json"
PYTHON_EXE = str(REPO_ROOT / ".venv" / "Scripts" / "python.exe") if (REPO_ROOT / ".venv" / "Scripts" / "python.exe").exists() else sys.executable


def _find_node() -> str:
    found = shutil.which("node")
    if found:
        return found
    nvm_node = Path.home() / "AppData" / "Local" / "Author Software" / "nvm" / ".nodejs" / "node.exe"
    if nvm_node.exists():
        return str(nvm_node)
    return "node"


SERVICES: dict[str, dict[str, Any]] = {
    "tts": {
        "port": 8016,
        "health": "http://127.0.0.1:8016/health",
        "cmd": [PYTHON_EXE, "-m", "tts_service.app"],
    },
    "asr": {
        "port": 8012,
        "health": "http://127.0.0.1:8012/health",
        "cmd": [PYTHON_EXE, "-m", "asr_service.app"],
    },
    "audio": {
        "port": 8020,
        "health": "http://127.0.0.1:8020/audio/health",
        "cmd": [PYTHON_EXE, "-m", "audio_processing.app"],
    },
    "video": {
        "port": 8021,
        "health": "http://127.0.0.1:8021/video/health",
        "cmd": [PYTHON_EXE, "-m", "video_production.app"],
    },
    "qa": {
        "port": 8022,
        "health": "http://127.0.0.1:8022/media/health",
        "cmd": [PYTHON_EXE, "-m", "media_qa.app"],
    },
    "render": {
        "port": 8023,
        "health": "http://127.0.0.1:8023/render/health",
        "cmd": [PYTHON_EXE, "-m", "visual_render.app"],
    },
    "motion": {
        "port": 8024,
        "health": "http://127.0.0.1:8024/motion/health",
        "cmd": [_find_node(), str(REPO_ROOT / "src" / "motion_render" / "server" / "server.mjs")],
    },
}


def _load_pids() -> dict[str, int]:
    if not PID_FILE.exists():
        return {}
    try:
        return json.loads(PID_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_pids(pids: dict[str, int]) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(json.dumps(pids, indent=2), encoding="utf-8")


def _probe_health(url: str, timeout: float = 3.0) -> tuple[bool, str]:
    try:
        with httpx.Client(trust_env=False, timeout=timeout) as client:
            r = client.get(url)
            return r.status_code == 200, f"HTTP {r.status_code}"
    except Exception as exc:
        return False, str(exc)


def cmd_status(names: list[str]) -> int:
    all_ok = True
    for name in names:
        meta = SERVICES[name]
        ok, detail = _probe_health(meta["health"])
        mark = "UP  " if ok else "DOWN"
        if not ok:
            all_ok = False
        print(f"[{mark}] {name:<8} :{meta['port']}  {meta['health']}  ({detail})")
    return 0 if all_ok else 1


def cmd_start(names: list[str], wait_seconds: int = 25) -> int:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    pids = _load_pids()
    env = os.environ.copy()
    src_path = str(REPO_ROOT / "src")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_path

    started: list[str] = []
    for name in names:
        meta = SERVICES[name]
        ok, _ = _probe_health(meta["health"], timeout=1.5)
        if ok:
            print(f"[SKIP] {name:<8} already healthy on :{meta['port']}")
            continue

        log_out = (LOGS_DIR / f"{name}.log").open("ab")
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        proc = subprocess.Popen(
            meta["cmd"],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=log_out,
            stderr=subprocess.STDOUT,
            creationflags=flags,
        )
        pids[name] = proc.pid
        started.append(name)
        print(f"[INIT] {name:<8} pid={proc.pid} -> logs/{name}.log")

    _save_pids(pids)

    if started:
        deadline = time.time() + wait_seconds
        pending = set(started)
        while pending and time.time() < deadline:
            time.sleep(1.0)
            for name in list(pending):
                ok, _ = _probe_health(SERVICES[name]["health"], timeout=2.0)
                if ok:
                    print(f"[UP  ] {name:<8} ready on :{SERVICES[name]['port']}")
                    pending.remove(name)
        if pending:
            print(f"[WARN] Still starting / unhealthy: {sorted(pending)}. Check logs/*.log.")

    return cmd_status(names)


def cmd_stop(names: list[str]) -> int:
    pids = _load_pids()
    for name in names:
        pid = pids.pop(name, None)
        if not pid:
            continue
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)
            else:
                os.kill(pid, 15)
            print(f"[STOP] {name:<8} pid={pid}")
        except Exception as exc:
            print(f"[WARN] failed to stop {name} (pid={pid}): {exc}")
    _save_pids(pids)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage Doc2Lecture local media services.")
    parser.add_argument("action", choices=["start", "stop", "status"])
    parser.add_argument("--only", nargs="*", choices=list(SERVICES.keys()), default=list(SERVICES.keys()))
    parser.add_argument("--wait", type=int, default=25)
    args = parser.parse_args()

    if args.action == "status":
        raise SystemExit(cmd_status(args.only))
    if args.action == "start":
        raise SystemExit(cmd_start(args.only, wait_seconds=args.wait))
    if args.action == "stop":
        raise SystemExit(cmd_stop(args.only))


if __name__ == "__main__":
    main()
