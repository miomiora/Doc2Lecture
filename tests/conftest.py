"""Pytest bootstrap: prevent Windows sandbox hangs in Python asyncio's loopback self-pipe.

On Windows, CPython's `ProactorEventLoop._make_self_pipe()` creates an intra-process
wakeup channel via `socket.socketpair()`, which falls back to a blocking TCP loopback
`accept()` on `127.0.0.1` with no timeout. In network-restricted Windows sandboxes
(e.g., AppContainer / WFP-filtered agent sandboxes), loopback SYN packets are silently
dropped so every `@pytest.mark.asyncio` or FastAPI `TestClient` test hangs forever on
event-loop creation.

This conftest probes loopback `socketpair` once with a 200ms timeout:
- Outside restricted sandboxes: completes in <1ms and leaves CPython untouched.
- Inside restricted sandboxes: switches `BaseProactorEventLoop`'s intra-process wakeup
  from a TCP loopback socketpair to native Win32 IOCP `PostQueuedCompletionStatus`
  (zero sockets, zero network access, full cross-thread `call_soon_threadsafe` support).
"""

from __future__ import annotations

import socket
import sys
import threading
from typing import Any

_IOCP_WAKEUP_SENTINEL = 1
_IOCP_PATCH_INSTALLED = False


def _loopback_socketpair_works(timeout_s: float = 0.2) -> bool:
    """Bounded-timeout probe matching CPython's Windows `socket._fallback_socketpair`."""
    lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    csock: socket.socket | None = None
    ssock: socket.socket | None = None
    try:
        lsock.bind(("127.0.0.1", 0))
        lsock.listen(1)
        lsock.settimeout(timeout_s)
        addr, port = lsock.getsockname()[:2]
        csock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        csock.setblocking(False)
        try:
            csock.connect((addr, port))
        except (BlockingIOError, InterruptedError):
            pass
        ssock, _ = lsock.accept()
        return ssock.getsockname() == csock.getpeername()
    except OSError:
        return False
    finally:
        for sock in (ssock, csock, lsock):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def _install_win32_iocp_self_pipe() -> None:
    """Replace ProactorEventLoop's TCP loopback self-pipe with socketless IOCP wakeup."""
    global _IOCP_PATCH_INSTALLED
    if _IOCP_PATCH_INSTALLED or sys.platform != "win32":
        return

    import _overlapped
    import asyncio.base_events as base_events
    import asyncio.proactor_events as proactor_events
    import signal

    cls = proactor_events.BaseProactorEventLoop
    orig_call_exception_handler = cls.call_exception_handler

    def _patched_init(self: Any, proactor: Any) -> None:
        base_events.BaseEventLoop.__init__(self)
        self._proactor = proactor
        self._selector = proactor
        self._self_reading_future = None
        self._accept_futures = {}
        proactor.set_loop(self)
        self._make_self_pipe()
        if self._csock is not None and threading.current_thread() is threading.main_thread():
            signal.set_wakeup_fd(self._csock.fileno())

    def _patched_make_self_pipe(self: Any) -> None:
        self._ssock = None
        self._csock = None

    def _patched_loop_self_reading(self: Any, f: Any = None) -> None:
        return

    def _patched_write_to_self(self: Any) -> None:
        proactor = getattr(self, "_proactor", None)
        iocp = getattr(proactor, "_iocp", None) if proactor is not None else None
        if iocp is None:
            return
        try:
            _overlapped.PostQueuedCompletionStatus(iocp, 0, 0, _IOCP_WAKEUP_SENTINEL)
        except OSError:
            pass

    def _patched_close_self_pipe(self: Any) -> None:
        if self._self_reading_future is not None:
            self._self_reading_future.cancel()
            self._self_reading_future = None
        if self._ssock is not None:
            self._ssock.close()
            self._ssock = None
        if self._csock is not None:
            self._csock.close()
            self._csock = None
            self._internal_fds -= 1

    def _patched_call_exception_handler(self: Any, context: dict[str, Any]) -> None:
        # Suppress benign debug-mode noise from our sentinel IOCP wakeup packet (key=0, address=0x1).
        if (
            context.get("message") == "GetQueuedCompletionStatus() returned an unexpected event"
            and f"address={_IOCP_WAKEUP_SENTINEL:#x}" in str(context.get("status", ""))
        ):
            return
        orig_call_exception_handler(self, context)

    cls.__init__ = _patched_init  # type: ignore[method-assign]
    cls._make_self_pipe = _patched_make_self_pipe  # type: ignore[method-assign]
    cls._loop_self_reading = _patched_loop_self_reading  # type: ignore[method-assign]
    cls._write_to_self = _patched_write_to_self  # type: ignore[method-assign]
    cls._close_self_pipe = _patched_close_self_pipe  # type: ignore[method-assign]
    cls.call_exception_handler = _patched_call_exception_handler  # type: ignore[method-assign]
    _IOCP_PATCH_INSTALLED = True


def pytest_configure(config: Any) -> None:
    if sys.platform == "win32" and not _loopback_socketpair_works():
        _install_win32_iocp_self_pipe()
