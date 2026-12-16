"""Production Zero-TCP Win32 CDP supervisor, FD 3/4 pipe transport, and browser adapters."""

from __future__ import annotations

import collections
import inspect
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, Protocol

from pentagem.cdp_supervisor import (
    STARTF_USESHOWWINDOW,
    SW_SHOWMINNOACTIVE,
    CdpSupervisor,
    CdpTransportPort,
    Win32ProcessPort,
    build_ucrt_reserved2,
)

CDP_PIPE_NAME = r"\\.\pipe\pentagem_cdp"
MAX_CDP_MESSAGE_BYTES = 16 * 1024 * 1024
_FORBIDDEN_DEBUG_PREFIXES = ("--remote-debugging-port", "--remote-debugging-address")
_HANDLE_FLAG_INHERIT = 0x00000001
_STILL_ACTIVE = 259

_CHROME_CANDIDATES = (
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
)

_STUDIO_TILE_SPECS: dict[str, tuple[str, str, str]] = {
    "audio_overview": ("1", "audio overview", "mp3"),
    "slide_deck": ("8", "slide deck", "pdf"),
    "video_overview": ("3", "video overview", "mp4"),
    "mind_map": ("mindmap_app", "mind map", "json"),
    "reports": ("2", "reports", "md"),
    "flashcards": ("flashcards", "flashcards", "json"),
    "quiz": ("quiz", "quiz", "json"),
    "infographic": ("7", "infographic", "png"),
}

_GEMINI_TOOL_ITEMS: dict[str, tuple[str | None, str, str]] = {
    "create_image": (None, "Create image", 'button[aria-label="Deselect Images"]'),
    "create_video": (None, "Create video", 'button[aria-label="Deselect Videos"]'),
    "create_music": (None, "Create music", 'button[aria-label="Deselect Music"]'),
    "search_google": (None, "Search Google", 'button[aria-label="Deselect Search Google"]'),
    "canvas": ("More tools", "Canvas", 'button[aria-label="Deselect Canvas"]'),
    "deep_research": ("More tools", "Deep research", 'button[aria-label="Deselect Deep research"]'),
    "guided_learning": ("More tools", "Guided learning", 'button[aria-label="Deselect Learn"]'),
    "ask_upload": (None, "", ""),
}


class CdpError(RuntimeError):
    """Base error raised by the Zero-TCP CDP transport and supervisor."""


class CdpCommandError(CdpError):
    """Raised when CDP or the supervisor RPC returns a structured error."""


class CdpSupervisorUnavailableError(CdpError):
    """Raised when the isolated pentagem-cdp-supervisor pipe cannot be reached."""


class CdpRpcClientPort(Protocol):
    """Port for calling the isolated CDP supervisor over a local IPC boundary."""

    def call(
        self,
        method: str,
        params: Mapping[str, Any],
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        """Invoke a supervisor RPC method and return its result payload."""
        ...


def default_chrome_executable() -> str | Path:
    """Return the host Google Chrome binary path or fallback command name."""
    for candidate in _CHROME_CANDIDATES:
        if candidate.is_file():
            return candidate
    return "chrome"


def validate_zero_tcp_chrome_args(
    args: Sequence[str],
    startup_flags: int,
    show_window: int,
    lp_reserved2: bytes,
) -> None:
    """Fail closed unless Chrome args use FD 3/4 debugging pipe and SW_SHOWMINNOACTIVE."""
    if len(lp_reserved2) != 49:
        raise ValueError(f"lp_reserved2 must be exactly 49 bytes, got {len(lp_reserved2)}")
    if (startup_flags & STARTF_USESHOWWINDOW) == 0:
        raise ValueError("startup_flags must set STARTF_USESHOWWINDOW")
    if show_window != SW_SHOWMINNOACTIVE:
        raise ValueError(f"show_window must be SW_SHOWMINNOACTIVE ({SW_SHOWMINNOACTIVE})")
    if "--remote-debugging-pipe" not in args:
        raise ValueError("Chrome args must include --remote-debugging-pipe")
    for arg in args:
        if arg.startswith(_FORBIDDEN_DEBUG_PREFIXES):
            raise ValueError(f"Forbidden TCP debugging flag in Chrome args: {arg!r}")


def iter_null_delimited_messages(
    read_chunk: Callable[[], bytes],
    max_message_bytes: int = MAX_CDP_MESSAGE_BYTES,
) -> Iterator[dict[str, Any]]:
    """Yield decoded JSON dicts from \\x00-delimited CDP pipe chunks."""
    buf = bytearray()
    draining_oversized = False

    while True:
        chunk = read_chunk()
        if not chunk:
            break
        start = 0
        while start < len(chunk):
            nul = chunk.find(b"\x00", start)
            if nul == -1:
                piece = chunk[start:]
                if not draining_oversized:
                    if len(buf) + len(piece) > max_message_bytes:
                        buf.clear()
                        draining_oversized = True
                    else:
                        buf.extend(piece)
                break

            piece = chunk[start:nul]
            start = nul + 1
            if draining_oversized:
                draining_oversized = False
                raise ValueError(f"CDP message exceeds {max_message_bytes} byte limit")

            if len(buf) + len(piece) > max_message_bytes:
                buf.clear()
                raise ValueError(f"CDP message exceeds {max_message_bytes} byte limit")

            raw_msg = bytes(buf) + piece
            buf.clear()
            if not raw_msg.strip():
                continue
            parsed = json.loads(raw_msg.decode("utf-8"))
            if isinstance(parsed, dict):
                yield parsed

    if draining_oversized:
        raise ValueError(f"CDP message exceeds {max_message_bytes} byte limit")
    if buf.strip():
        parsed = json.loads(bytes(buf).decode("utf-8"))
        if isinstance(parsed, dict):
            yield parsed


class PipeCdpTransportAdapter:
    """Thread-safe \\x00-delimited CDP transport over FD 3/4 pipes or stream callbacks."""

    def __init__(
        self,
        *,
        read_fn: Callable[[], bytes] | None = None,
        write_fn: Callable[[bytes], None] | None = None,
        close_fn: Callable[[], None] | None = None,
        max_message_bytes: int = MAX_CDP_MESSAGE_BYTES,
    ) -> None:
        self._max_message_bytes = max_message_bytes
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._events: collections.deque[dict[str, Any]] = collections.deque(maxlen=256)
        self._write_fn: Callable[[bytes], None] | None = None
        self._close_fn: Callable[[], None] | None = None
        self._reader_thread: threading.Thread | None = None
        self._connected = False
        self._closing = False
        if read_fn is not None and write_fn is not None:
            self.attach_streams(read_fn=read_fn, write_fn=write_fn, close_fn=close_fn)

    @property
    def recent_events(self) -> tuple[dict[str, Any], ...]:
        """Return buffered asynchronous CDP event notifications."""
        return tuple(self._events)

    def attach_streams(
        self,
        *,
        read_fn: Callable[[], bytes],
        write_fn: Callable[[bytes], None],
        close_fn: Callable[[], None] | None = None,
    ) -> None:
        """Attach byte stream callbacks and start the background CDP reader loop."""
        self.close()
        with self._state_lock:
            self._closing = False
            self._write_fn = write_fn
            self._close_fn = close_fn
            self._connected = True
            self._reader_thread = threading.Thread(
                target=self._reader_loop,
                args=(read_fn,),
                daemon=True,
            )
            self._reader_thread.start()

    def attach_win32_pipes(self, read_handle: int, write_handle: int) -> None:
        """Attach parent-side 64-bit Win32 anonymous pipe handles to the CDP transport."""
        import ctypes
        from ctypes import wintypes

        from pentagem.mcp_pipe import _configure_win32_apis, _write_all

        kernel32 = ctypes.windll.kernel32
        advapi32 = ctypes.windll.advapi32
        _configure_win32_apis(kernel32, advapi32)

        buf = ctypes.create_string_buffer(65536)
        read_bytes = wintypes.DWORD(0)
        close_lock = threading.Lock()
        closed_flag = {"done": False}

        def _win32_read() -> bytes:
            ok = kernel32.ReadFile(read_handle, buf, 65536, ctypes.byref(read_bytes), None)
            if not ok or read_bytes.value == 0:
                return b""
            return bytes(buf.raw[: read_bytes.value])

        def _win32_write(data: bytes) -> None:
            if not _write_all(kernel32, write_handle, data):
                err = kernel32.GetLastError()
                raise CdpError(f"Win32 WriteFile to Chrome FD 3 failed (winerror={err})")

        def _win32_close() -> None:
            with close_lock:
                if closed_flag["done"]:
                    return
                closed_flag["done"] = True
                kernel32.CloseHandle(read_handle)
                kernel32.CloseHandle(write_handle)

        self.attach_streams(read_fn=_win32_read, write_fn=_win32_write, close_fn=_win32_close)

    def _fail_all_pending(self, reason: str) -> None:
        with self._pending_lock:
            items = list(self._pending.values())
            self._pending.clear()
        for ev, box in items:
            box["transport_error"] = reason
            ev.set()

    def _reader_loop(self, read_fn: Callable[[], bytes]) -> None:
        disconnect_reason = "CDP pipe closed (EOF)"
        try:
            for msg in iter_null_delimited_messages(
                read_fn, max_message_bytes=self._max_message_bytes
            ):
                msg_id = msg.get("id")
                if isinstance(msg_id, int):
                    with self._pending_lock:
                        pending = self._pending.pop(msg_id, None)
                    if pending is not None:
                        ev, box = pending
                        box["msg"] = msg
                        ev.set()
                else:
                    self._events.append(msg)
        except Exception as exc:
            disconnect_reason = f"CDP pipe reader error: {exc}"
        finally:
            self._connected = False
            self._fail_all_pending(disconnect_reason)

    def is_connected(self) -> bool:
        """Return True if the CDP transport currently has an active pipe loop."""
        thread = self._reader_thread
        return self._connected and thread is not None and thread.is_alive()

    def reconnect(self) -> None:
        """Fail closed if FD 3/4 pipe died; healthy pipe requires no reconnect."""
        if not self.is_connected():
            raise CdpError("FD 3/4 CDP pipe disconnected; relaunch Chrome via ensure_browser()")

    def close(self) -> None:
        """Close the pipe transport cleanly and unblock any waiting callers."""
        with self._state_lock:
            self._closing = True
            self._connected = False
            close_fn = self._close_fn
            self._close_fn = None
            self._write_fn = None
        if close_fn is not None:
            try:
                close_fn()
            except OSError:
                pass
        self._fail_all_pending("CDP transport closed")

    def send_command(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        session_id: str | None = None,
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        """Send a \\x00-delimited CDP JSON-RPC command and wait for its correlated response."""
        write_fn = self._write_fn
        if not self._connected or write_fn is None:
            raise CdpError("CDP pipe transport is not connected")

        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._pending_lock:
            req_id = self._next_id
            self._next_id += 1
            self._pending[req_id] = (ev, box)

        payload: dict[str, Any] = {"id": req_id, "method": method, "params": dict(params)}
        if session_id is not None:
            payload["sessionId"] = session_id
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\x00"

        try:
            with self._write_lock:
                write_fn(encoded)
        except Exception as exc:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise CdpError(f"Failed sending CDP command {method}: {exc}") from exc

        if not ev.wait(timeout_sec):
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"CDP command {method} timed out after {timeout_sec:.1f}s")

        if "transport_error" in box:
            raise CdpError(str(box["transport_error"]))

        msg = box.get("msg", {})
        if "error" in msg and msg["error"] is not None:
            raise CdpCommandError(f"CDP error on {method}: {msg['error']}")

        result = msg.get("result", {})
        return result if isinstance(result, dict) else {"value": result}


def _configure_process_win32_apis(kernel32: Any) -> tuple[Any, Any, Any]:
    import ctypes
    from ctypes import wintypes

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class _StartupInfoW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _ProcessInformation(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.CreatePipe.restype = wintypes.BOOL

    kernel32.SetHandleInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.SetHandleInformation.restype = wintypes.BOOL

    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE

    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(_StartupInfoW),
        ctypes.POINTER(_ProcessInformation),
    ]
    kernel32.CreateProcessW.restype = wintypes.BOOL

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE

    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.GetLastError.argtypes = []
    kernel32.GetLastError.restype = wintypes.DWORD

    return _SecurityAttributes, _StartupInfoW, _ProcessInformation


class Win32CdpProcessAdapter:
    """Win32ProcessPort adapter launching Chrome minimized with UCRT FD 3/4 CDP pipes."""

    def __init__(
        self,
        *,
        profile_dir: Path | None = None,
        transport: PipeCdpTransportAdapter | None = None,
        extra_args: Sequence[str] = (),
    ) -> None:
        resolved_profile = profile_dir or (Path.home() / ".pentagem" / "chrome-profile")
        self._profile_dir = resolved_profile.resolve()
        self._transport = transport
        self._extra_args = tuple(extra_args)

    def launch_chrome(
        self,
        executable: str | Path,
        args: Sequence[str],
        startup_flags: int,
        show_window: int,
        lp_reserved2: bytes,
    ) -> int:
        """Spawn Chrome via Win32 CreateProcessW + STARTUPINFO.lpReserved2 FD 3/4 pipes."""
        validate_zero_tcp_chrome_args(args, startup_flags, show_window, lp_reserved2)

        full_args = [
            *args,
            f"--user-data-dir={self._profile_dir}",
            *self._extra_args,
            "about:blank",
        ]
        validate_zero_tcp_chrome_args(full_args, startup_flags, show_window, lp_reserved2)

        if sys.platform != "win32":
            raise RuntimeError("Win32CdpProcessAdapter is only supported on Windows")

        import ctypes
        from ctypes import wintypes

        self._profile_dir.mkdir(parents=True, exist_ok=True)
        for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            lock_path = self._profile_dir / lock_name
            if lock_path.exists() or lock_path.is_symlink():
                try:
                    lock_path.unlink()
                except OSError:
                    pass
        kernel32 = ctypes.windll.kernel32
        sa_cls, si_cls, pi_cls = _configure_process_win32_apis(kernel32)

        sa = sa_cls()
        sa.nLength = ctypes.sizeof(sa_cls)
        sa.lpSecurityDescriptor = None
        sa.bInheritHandle = True

        c_read = wintypes.HANDLE()
        p_write = wintypes.HANDLE()
        p_read = wintypes.HANDLE()
        c_write = wintypes.HANDLE()
        nul_h = None
        invalid_handle = wintypes.HANDLE(-1).value

        fd3_ok = kernel32.CreatePipe(
            ctypes.byref(c_read), ctypes.byref(p_write), ctypes.byref(sa), 0
        )
        if not fd3_ok:
            raise OSError(f"CreatePipe(FD3) failed (winerror={kernel32.GetLastError()})")
        fd4_ok = kernel32.CreatePipe(
            ctypes.byref(p_read), ctypes.byref(c_write), ctypes.byref(sa), 0
        )
        if not fd4_ok:
            err = kernel32.GetLastError()
            kernel32.CloseHandle(c_read)
            kernel32.CloseHandle(p_write)
            raise OSError(f"CreatePipe(FD4) failed (winerror={err})")

        c_read_val = int(c_read.value or 0)
        p_write_val = int(p_write.value or 0)
        p_read_val = int(p_read.value or 0)
        c_write_val = int(c_write.value or 0)

        try:
            kernel32.SetHandleInformation(p_write_val, _HANDLE_FLAG_INHERIT, 0)
            kernel32.SetHandleInformation(p_read_val, _HANDLE_FLAG_INHERIT, 0)

            generic_rw = 0x80000000 | 0x40000000
            file_share_rw = 0x00000001 | 0x00000002
            open_existing = 3
            nul_h = kernel32.CreateFileW(
                "NUL",
                generic_rw,
                file_share_rw,
                ctypes.byref(sa),
                open_existing,
                0,
                None,
            )
            if not nul_h or nul_h == invalid_handle:
                raise OSError(f"CreateFileW(NUL) failed (winerror={kernel32.GetLastError()})")

            real_reserved2 = build_ucrt_reserved2(
                int(nul_h),
                int(nul_h),
                int(nul_h),
                c_read_val,
                c_write_val,
            )
            reserved2_buf = ctypes.create_string_buffer(real_reserved2, len(real_reserved2))

            si = si_cls()
            si.cb = ctypes.sizeof(si_cls)
            si.dwFlags = startup_flags
            si.wShowWindow = show_window
            si.cbReserved2 = len(real_reserved2)
            si.lpReserved2 = ctypes.cast(reserved2_buf, ctypes.c_void_p).value

            pi = pi_cls()
            cmd_line = subprocess.list2cmdline([str(executable), *full_args])
            cmd_buf = ctypes.create_unicode_buffer(cmd_line)

            ok = kernel32.CreateProcessW(
                None,
                cmd_buf,
                None,
                None,
                True,
                0,
                None,
                None,
                ctypes.byref(si),
                ctypes.byref(pi),
            )
            if not ok:
                raise OSError(
                    f"CreateProcessW({executable}) failed (winerror={kernel32.GetLastError()})"
                )

            pid = int(pi.dwProcessId)
            if pi.hThread:
                kernel32.CloseHandle(pi.hThread)
            if pi.hProcess:
                kernel32.CloseHandle(pi.hProcess)
        except Exception:
            kernel32.CloseHandle(p_read_val)
            kernel32.CloseHandle(p_write_val)
            raise
        finally:
            if nul_h and nul_h != invalid_handle:
                kernel32.CloseHandle(nul_h)
            kernel32.CloseHandle(c_read_val)
            kernel32.CloseHandle(c_write_val)

        if self._transport is not None:
            self._transport.attach_win32_pipes(p_read_val, p_write_val)
        else:
            kernel32.CloseHandle(p_read_val)
            kernel32.CloseHandle(p_write_val)

        return pid

    def is_alive(self, pid: int) -> bool:
        """Return True if the Windows process with `pid` is still active."""
        if pid <= 0 or sys.platform != "win32":
            return False
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        _configure_process_win32_apis(kernel32)
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok and int(exit_code.value) == _STILL_ACTIVE)
        finally:
            kernel32.CloseHandle(handle)


def _send_cdp_compat(
    cdp_port: CdpTransportPort,
    method: str,
    params: Mapping[str, Any],
    *,
    session_id: str | None = None,
    timeout_sec: float = 30.0,
) -> dict[str, Any]:
    sig = inspect.signature(cdp_port.send_command)
    kwargs: dict[str, Any] = {}
    if "session_id" in sig.parameters:
        kwargs["session_id"] = session_id
    if "timeout_sec" in sig.parameters:
        kwargs["timeout_sec"] = timeout_sec
    return cdp_port.send_command(method, params, **kwargs)


class CdpSupervisorRpcDispatcher:
    """Thread-safe JSON-RPC dispatcher for the standalone CDP supervisor process."""

    def __init__(
        self,
        *,
        supervisor: CdpSupervisor,
        process_port: Win32ProcessPort,
        cdp_port: CdpTransportPort,
    ) -> None:
        self._supervisor = supervisor
        self._process_port = process_port
        self._cdp_port = cdp_port
        self._lock = threading.RLock()

    def handle_line(self, line: str) -> dict[str, Any] | None:
        """Parse and dispatch one JSON-RPC line for `serve_mcp_pipe`."""
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
        if not isinstance(req, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
        if "id" not in req and isinstance(req.get("method"), str):
            return None
        return self.handle_request(req)

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        """Dispatch a supervisor control or `cdp_send` RPC request."""
        req_id = req.get("id")
        method = str(req.get("method") or "")
        params = req.get("params") or {}
        if not isinstance(params, Mapping):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "params must be a JSON object"},
            }

        try:
            with self._lock:
                result = self._dispatch_locked(method, params, float(req.get("timeout_sec", 30.0)))
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": str(exc)},
            }

    def _dispatch_locked(
        self,
        method: str,
        params: Mapping[str, Any],
        timeout_sec: float,
    ) -> dict[str, Any]:
        if method == "ping":
            return {"ok": True}

        if method == "health":
            pid = self._supervisor._pid
            alive = bool(pid is not None and self._process_port.is_alive(pid))
            return {
                "browser_running": alive,
                "alive": alive,
                "pid": pid,
                "tcp_ports_open": 0,
                "active_tabs": len(self._supervisor._tabs),
                "tabs": list(self._supervisor._tabs),
            }

        if method == "ensure_browser":
            health = self._supervisor.ensure_browser()
            payload = asdict(health)
            payload["browser_running"] = health.alive
            return payload

        if method == "open_background_tab":
            url = str(params.get("url") or "about:blank")
            try:
                target_id = self._supervisor.open_background_tab(url)
            except CdpError:
                close_fn = getattr(self._cdp_port, "close", None)
                if callable(close_fn):
                    close_fn()
                self._supervisor._pid = None
                self._supervisor._tabs.clear()
                target_id = self._supervisor.open_background_tab(url)
            return {
                "targetId": target_id,
                "pid": self._supervisor._pid,
                "tcp_ports_open": 0,
                "background": True,
            }

        if method == "close_tab":
            target_id = str(params.get("targetId") or "").strip()
            if not target_id:
                raise ValueError("close_tab requires params.targetId")
            self._supervisor.close_tab(target_id)
            return {"closed": True, "targetId": target_id}

        if method == "cdp_send":
            cdp_method = str(params.get("method") or "").strip()
            if not cdp_method:
                raise ValueError("cdp_send requires params.method")
            cdp_params = params.get("params") or {}
            if not isinstance(cdp_params, Mapping):
                raise ValueError("cdp_send params.params must be a JSON object")
            session_id_raw = params.get("sessionId")
            session_id = str(session_id_raw) if session_id_raw is not None else None
            cmd_timeout = float(params.get("timeout_sec", timeout_sec))
            self._supervisor.ensure_browser()
            return _send_cdp_compat(
                self._cdp_port,
                cdp_method,
                cdp_params,
                session_id=session_id,
                timeout_sec=cmd_timeout,
            )

        raise ValueError(f"Unknown CDP supervisor method: {method!r}")


def spawn_detached_cdp_supervisor(pipe_name: str = CDP_PIPE_NAME) -> int:
    """Spawn a detached background pentagem-cdp-supervisor on pipe_name."""
    from pentagem.mcp_pipe import _spawn_detached_pipe_daemon

    return _spawn_detached_pipe_daemon(
        pipe_name,
        ("cdp", "start"),
        "Local\\pentagem_cdp_spawn_lock",
    )


class Win32CdpPipeClient:
    """Persistent client for \\\\.\\pipe\\pentagem_cdp with automatic reconnect."""

    def __init__(
        self,
        pipe_name: str = CDP_PIPE_NAME,
        *,
        max_attempts: int = 8,
        initial_backoff_ms: int = 50,
        max_backoff_ms: int = 1000,
        auto_start: bool = False,
        opener: Callable[..., Any] | None = None,
        daemon_spawner: Callable[[str], int] | None = None,
    ) -> None:
        self._pipe_name = pipe_name
        self._max_attempts = max_attempts
        self._initial_backoff_ms = initial_backoff_ms
        self._max_backoff_ms = max_backoff_ms
        self._auto_start = auto_start
        self._opener = opener
        self._daemon_spawner = daemon_spawner
        self._lock = threading.Lock()
        self._stream: Any | None = None
        self._next_id = 1

    def _connect_locked(self) -> Any:
        if self._stream is not None:
            return self._stream
        open_fn = self._opener
        if open_fn is None:
            from pentagem.mcp_pipe import open_windows_named_pipe

            open_fn = open_windows_named_pipe

        try:
            self._stream = open_fn(
                self._pipe_name,
                max_attempts=self._max_attempts,
                initial_backoff_ms=self._initial_backoff_ms,
                max_backoff_ms=self._max_backoff_ms,
            )
            return self._stream
        except (OSError, RuntimeError) as exc:
            is_missing_pipe = isinstance(exc, OSError) and (
                getattr(exc, "winerror", None) == 2 or "winerror=2" in str(exc)
            )
            if self._auto_start and is_missing_pipe:
                try:
                    spawner = self._daemon_spawner or spawn_detached_cdp_supervisor
                    spawner(self._pipe_name)
                    self._stream = open_fn(
                        self._pipe_name,
                        max_attempts=15,
                        initial_backoff_ms=100,
                        max_backoff_ms=500,
                    )
                    return self._stream
                except (OSError, RuntimeError) as retry_exc:
                    exc = retry_exc
            raise CdpSupervisorUnavailableError(
                f"Cannot connect to CDP supervisor pipe {self._pipe_name}: {exc}"
            ) from exc

    def close(self) -> None:
        """Close the client pipe stream without disturbing the supervisor or Chrome."""
        with self._lock:
            if self._stream is not None:
                try:
                    self._stream.close()
                except OSError:
                    pass
                self._stream = None

    def call(
        self,
        method: str,
        params: Mapping[str, Any],
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        """Send one JSON-RPC call to the supervisor pipe, reconnecting once on stale EOF."""
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            line = (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": method,
                        "params": dict(params),
                        "timeout_sec": timeout_sec,
                    }
                )
                + "\n"
            )
            last_exc: Exception | None = None
            for _attempt in range(2):
                stream = self._connect_locked()
                try:
                    stream.write(line)
                    stream.flush()
                    raw = stream.readline()
                    if not raw:
                        raise OSError("EOF reading response from CDP supervisor pipe")
                    resp = json.loads(raw)
                    break
                except (OSError, json.JSONDecodeError) as exc:
                    last_exc = exc
                    try:
                        stream.close()
                    except OSError:
                        pass
                    self._stream = None
            else:
                raise CdpSupervisorUnavailableError(
                    f"CDP supervisor RPC failed on {method}: {last_exc}"
                ) from last_exc

        if "error" in resp and resp["error"] is not None:
            err = resp["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise CdpCommandError(f"Supervisor error on {method}: {msg}")

        result = resp.get("result", {})
        return result if isinstance(result, dict) else {"value": result}


@contextmanager
def _background_cdp_tab(
    rpc: CdpRpcClientPort,
    url: str,
) -> Iterator[tuple[str, str]]:
    """Open an isolated background Chrome tab, attach a flattened CDP session, and close safely."""
    opened = rpc.call("open_background_tab", {"url": url})
    target_id = str(opened["targetId"])
    try:
        attached = rpc.call(
            "cdp_send",
            {"method": "Target.attachToTarget", "params": {"targetId": target_id, "flatten": True}},
        )
        session_id = str(attached["sessionId"])
        for method, params in (
            ("Page.enable", {}),
            ("Runtime.enable", {}),
            ("Page.setWebLifecycleState", {"state": "active"}),
            ("Emulation.setFocusEmulationEnabled", {"enabled": True}),
        ):
            try:
                rpc.call(
                    "cdp_send",
                    {"method": method, "params": params, "sessionId": session_id},
                )
            except CdpCommandError:
                pass
        yield target_id, session_id
    finally:
        try:
            rpc.call("close_tab", {"targetId": target_id})
        except Exception:
            pass


def _eval_cdp_js(
    rpc: CdpRpcClientPort,
    session_id: str,
    expression: str,
    *,
    timeout_sec: float = 30.0,
) -> Any:
    resp = rpc.call(
        "cdp_send",
        {
            "method": "Runtime.evaluate",
            "params": {
                "expression": expression,
                "awaitPromise": True,
                "returnByValue": True,
            },
            "sessionId": session_id,
            "timeout_sec": timeout_sec,
        },
        timeout_sec=timeout_sec,
    )
    if "exceptionDetails" in resp and resp["exceptionDetails"]:
        raise CdpCommandError(f"Runtime.evaluate exception: {resp['exceptionDetails']}")
    res_obj = resp.get("result")
    if isinstance(res_obj, dict) and "value" in res_obj:
        return res_obj["value"]
    return resp.get("value", res_obj)


class CdpNotebookChatAdapter:
    """NotebookCdpPort implementation executing notebook_chat in a background CDP tab."""

    def __init__(
        self,
        rpc: CdpRpcClientPort,
        *,
        poll_interval_s: float = 0.25,
        timeout_s: float = 90.0,
    ) -> None:
        self._rpc = rpc
        self._poll_interval_s = max(0.001, poll_interval_s)
        self._timeout_s = max(0.1, timeout_s)

    def query_notebook(self, notebook_id: str, question: str) -> dict[str, object]:
        """Open the target NotebookLM page in the background, ask `question`, and cite sources."""
        bare_id = notebook_id.strip().strip("/")
        while bare_id.startswith("notebooks/"):
            bare_id = bare_id.removeprefix("notebooks/")
        url = f"https://notebooklm.google.com/notebook/{bare_id}"

        tb_sel = (
            "chat-panel textarea.query-box-input, chat-panel textarea, "
            'textarea[aria-label*="Ask" i], textarea'
        )
        ready_js = f"""(() => {{
            const textOf = (el) => ((el && (el.innerText || el.textContent)) || '').trim();
            const tb = document.querySelector({json.dumps(tb_sel)});
            const msgs = Array.from(document.querySelectorAll(
                'chat-panel .to-user-message-card-content, ' +
                'chat-panel .to-user-container, chat-panel [class*="to-user"]'
            ));
            const stopVisible = Array.from(document.querySelectorAll('chat-panel button, button'))
                .some((b) => {{
                    const lbl = ((b.getAttribute('aria-label') || '') + ' ' + textOf(b)).trim();
                    return !b.disabled && /stop generating|^stop$/i.test(lbl);
                }});
            const lastEl = msgs.length ? msgs[msgs.length - 1] : null;
            const citations = lastEl
                ? Array.from(lastEl.querySelectorAll('button, [class*="citation"]'))
                    .map((el) => ({{ quote: textOf(el) }}))
                    .filter((c) => c.quote)
                : [];
            return {{
                ready: Boolean(tb && !tb.disabled),
                msgCount: msgs.length,
                lastMsg: lastEl ? textOf(lastEl) : '',
                stopVisible,
                citations,
            }};
        }})()"""

        with _background_cdp_tab(self._rpc, url) as (_tid, session_id):
            deadline = time.monotonic() + self._timeout_s
            baseline: dict[str, Any] = {}
            while True:
                raw = _eval_cdp_js(self._rpc, session_id, ready_js)
                if isinstance(raw, dict) and raw.get("ready"):
                    baseline = raw
                    break
                if time.monotonic() >= deadline:
                    raise CdpCommandError("Notebook chat input did not become ready in time")
                time.sleep(self._poll_interval_s)

            submit_js = f"""(async () => {{
                const tb = document.querySelector({json.dumps(tb_sel)});
                if (!tb) return {{ sent: false }};
                const qText = {json.dumps(question)};
                tb.focus();
                let inserted = false;
                try {{
                    tb.select();
                    inserted = Boolean(document.execCommand('insertText', false, qText));
                }} catch (_e) {{
                    inserted = false;
                }}
                if (!inserted || !String(tb.value || '').trim()) {{
                    const proto = window.HTMLTextAreaElement.prototype;
                    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                    if (setter) setter.call(tb, qText);
                    else tb.value = qText;
                }}
                tb.dispatchEvent(new Event('input', {{ bubbles: true }}));
                tb.dispatchEvent(new Event('change', {{ bubbles: true }}));
                const btnSel = 'chat-panel button[type="submit"], chat-panel button, button';
                for (let i = 0; i < 20; i++) {{
                    const btns = Array.from(document.querySelectorAll(btnSel));
                    const sendBtn = btns.find((b) => {{
                        const al = b.getAttribute('aria-label') || '';
                        const lbl = al + ' ' + (b.innerText || '');
                        return !b.disabled && /submit|send/i.test(lbl);
                    }});
                    if (sendBtn) {{
                        sendBtn.click();
                        return {{ sent: true }};
                    }}
                    await new Promise((r) => setTimeout(r, 150));
                }}
                tb.dispatchEvent(
                    new KeyboardEvent('keydown', {{ key: 'Enter', bubbles: true }})
                );
                return {{ sent: true, fallback: 'enter' }};
            }})()"""
            sent = _eval_cdp_js(self._rpc, session_id, submit_js)
            if not isinstance(sent, dict) or not sent.get("sent"):
                raise CdpCommandError(f"Failed submitting NotebookLM chat question: {sent!r}")

            base_count = int(baseline.get("msgCount", 0))
            base_last = str(baseline.get("lastMsg") or "")
            last_seen = ""
            stable_hits = 0
            while True:
                state = _eval_cdp_js(self._rpc, session_id, ready_js)
                if isinstance(state, dict):
                    count = int(state.get("msgCount", 0))
                    last_msg = str(state.get("lastMsg") or "").strip()
                    stop_visible = bool(state.get("stopVisible", False))
                    changed = count > base_count or last_msg != base_last
                    is_placeholder = (
                        not last_msg
                        or last_msg.lower().startswith("reading your sources")
                        or last_msg.lower() == "thinking..."
                    )
                    if not stop_visible and changed and not is_placeholder:
                        if last_msg == last_seen:
                            stable_hits += 1
                        else:
                            last_seen = last_msg
                            stable_hits = 1
                        if stable_hits >= 2:
                            return {
                                "answer": last_msg,
                                "citations": list(state.get("citations") or []),
                            }
                if time.monotonic() >= deadline:
                    raise CdpCommandError("NotebookLM chat response timed out")
                time.sleep(self._poll_interval_s)


class CdpNotebookStudioAdapter:
    """NotebookStudioPort executing 3-tier Studio extraction without stub fallback."""

    def __init__(
        self,
        rpc: CdpRpcClientPort,
        *,
        poll_interval_s: float = 0.25,
        timeout_s: float = 120.0,
    ) -> None:
        self._rpc = rpc
        self._poll_interval_s = max(0.001, poll_interval_s)
        self._timeout_s = max(0.1, timeout_s)

    def generate_and_extract(
        self,
        notebook_id: str,
        artifact_kind: str,
        custom_prompt: str | None,
    ) -> dict[str, object] | None:
        """Generate `artifact_kind` in NotebookLM Studio and extract non-empty bytes or None."""
        spec = _STUDIO_TILE_SPECS.get(artifact_kind)
        if spec is None:
            return None
        tile_type, tile_label, default_ext = spec
        bare_id = notebook_id.strip().strip("/")
        while bare_id.startswith("notebooks/"):
            bare_id = bare_id.removeprefix("notebooks/")
        url = f"https://notebooklm.google.com/notebook/{bare_id}"

        tile_sel = (
            'studio-panel div[data-testid="create-artifact-tile"], '
            'div[data-testid="create-artifact-tile"]'
        )
        tile_lookup_js = f"""
            const tiles = Array.from(document.querySelectorAll({json.dumps(tile_sel)}));
            const match = tiles.find((el) => {{
                const t = (el.getAttribute('data-artifact-type') || '').trim();
                const txt = (el.innerText || el.textContent || '').trim().toLowerCase();
                return t === {json.dumps(tile_type)} || txt.includes({json.dumps(tile_label)});
            }});
        """
        ready_js = f"""(() => {{
            {tile_lookup_js}
            return {{ ready: Boolean(match) }};
        }})()"""

        trigger_js = f"""(() => {{
            {tile_lookup_js}
            if (!match) return {{ clicked: false }};
            match.click();
            return {{ clicked: true }};
        }})()"""

        doc_sel = (
            "labs-tailwind-doc-viewer, element-list-renderer, "
            '.artifact-content, [role="document"], article'
        )
        dom_extract_js = f"""(() => {{
            const oopif = document.querySelector('[data-app-data]');
            if (oopif) {{
                const raw = oopif.getAttribute('data-app-data');
                if (raw && raw.trim()) return {{ tier: 'oopif_json', text: raw, ext: 'json' }};
            }}
            const viewer = document.querySelector(
                'artifact-viewer, div.artifact-viewer-container-dialog[role="dialog"]'
            );
            if (!viewer) return null;
            const docRoot = viewer.querySelector({json.dumps(doc_sel)});
            const rawTxt = docRoot ? (docRoot.innerText || docRoot.textContent || '') : '';
            const txt = String(rawTxt).trim();
            if (txt) {{
                return {{ tier: 'same_origin_dom', text: txt, ext: {json.dumps(default_ext)} }};
            }}
            const svg = viewer.querySelector('svg');
            if (svg && svg.outerHTML) {{
                return {{ tier: 'same_origin_dom', text: String(svg.outerHTML), ext: 'svg' }};
            }}
            return null;
        }})()"""

        item_count_js = """(() => {
            const sel = (
                'studio-panel artifact-library artifact-library-item, '
                + 'artifact-library-item'
            );
            return document.querySelectorAll(sel).length;
        })()"""
        want_fmt = "create your own" if custom_prompt else "briefing doc"
        advance_js_tpl = """((baseCount, wantFmt) => {
            const dlg = document.querySelector('mat-dialog-container[role="dialog"]');
            if (dlg) {
                const btns = Array.from(dlg.querySelectorAll('button'));
                const genBtn = btns.find((b) => {
                    const t = (
                        b.innerText || b.textContent || b.getAttribute('aria-label') || ''
                    ).trim().toLowerCase();
                    return !b.disabled && (
                        t.includes('generate now')
                        || (t === 'generate' && !t.includes('later'))
                    );
                });
                if (genBtn) {
                    genBtn.click();
                    return { action: 'clicked_generate' };
                }
                const cards = Array.from(dlg.querySelectorAll(
                    '[data-testid*="format" i], .report-format-card, mat-card'
                ));
                const fmt = cards.find((c) => (
                    (c.innerText || c.textContent || '').toLowerCase().includes(wantFmt)
                )) || cards[0];
                if (fmt && !fmt.dataset.pgFmtClicked) {
                    fmt.dataset.pgFmtClicked = '1';
                    (fmt.querySelector('button') || fmt).click();
                    return { action: 'clicked_format' };
                }
                return { action: 'dialog_waiting' };
            }
            const items = Array.from(document.querySelectorAll(
                'studio-panel artifact-library artifact-library-item, artifact-library-item'
            ));
            const candidates = items.length > baseCount ? items.slice(baseCount) : [];
            for (const item of candidates) {
                const inner = item.querySelector('div[data-testid="artifact-item"]') || item;
                const gen = (inner.getAttribute('data-generating') || '').toLowerCase() === 'true';
                if (gen) continue;
                const openBtn = item.querySelector(
                    'button[data-testid="artifact-open-button"], button'
                ) || inner;
                if (openBtn && !openBtn.disabled && !item.dataset.pgOpened) {
                    item.dataset.pgOpened = '1';
                    openBtn.click();
                    return { action: 'opened_artifact' };
                }
            }
            return { action: 'idle' };
        })"""
        with _background_cdp_tab(self._rpc, url) as (_tid, session_id):
            deadline = time.monotonic() + self._timeout_s
            while True:
                st = _eval_cdp_js(self._rpc, session_id, ready_js)
                if isinstance(st, dict) and st.get("ready"):
                    break
                if time.monotonic() >= deadline:
                    return None
                time.sleep(self._poll_interval_s)

            raw_count = _eval_cdp_js(self._rpc, session_id, item_count_js)
            base_count = int(raw_count) if isinstance(raw_count, int) else 0
            clicked = _eval_cdp_js(self._rpc, session_id, trigger_js)
            if not isinstance(clicked, dict) or not clicked.get("clicked"):
                return None

            advance_js = f"{advance_js_tpl}({base_count}, {json.dumps(want_fmt)})"
            while True:
                extracted = _eval_cdp_js(self._rpc, session_id, dom_extract_js)
                if isinstance(extracted, dict) and str(extracted.get("text") or "").strip():
                    return {
                        "content": str(extracted["text"]).encode("utf-8"),
                        "ext": str(extracted.get("ext") or default_ext),
                        "tier": str(extracted.get("tier") or "same_origin_dom"),
                    }
                _eval_cdp_js(self._rpc, session_id, advance_js)
                if time.monotonic() >= deadline:
                    return None
                time.sleep(self._poll_interval_s)


class CdpGeminiAppAdapter:
    """GeminiAppPort automating Gemini App with Flash downgrade detection in background tabs."""

    def __init__(
        self,
        rpc: CdpRpcClientPort,
        *,
        poll_interval_s: float = 0.25,
        timeout_s: float = 120.0,
    ) -> None:
        self._rpc = rpc
        self._poll_interval_s = max(0.001, poll_interval_s)
        self._timeout_s = max(0.1, timeout_s)

    def invoke(self, tool: str, prompt: str, **kwargs: object) -> dict[str, object]:
        """Run `tool` with `prompt` on gemini.google.com and enforce Pro badge check."""
        _ = kwargs
        tool_cfg = _GEMINI_TOOL_ITEMS.get(tool, (None, "", ""))

        box_sel = (
            'div[role="textbox"][aria-label*="Enter a prompt" i], '
            'rich-textarea .ql-editor[contenteditable="true"]'
        )
        ready_js = f"""(() => {{
            const box = document.querySelector({json.dumps(box_sel)});
            const tierBtn = document.querySelector('button[data-test-id="bard-mode-menu-button"]');
            const badge = tierBtn ? (tierBtn.innerText || tierBtn.textContent || '').trim() : 'Pro';
            return {{
                ready: Boolean(box),
                modelBadge: badge,
            }};
        }})()"""

        submit_js = f"""(async () => {{
            const box = document.querySelector({json.dumps(box_sel)});
            if (!box) return {{ sent: false }};
            const qText = {json.dumps(prompt)};
            box.focus();
            let inserted = false;
            try {{
                document.execCommand('selectAll', false, null);
                inserted = Boolean(document.execCommand('insertText', false, qText));
            }} catch (_e) {{
                inserted = false;
            }}
            if (!inserted || !(box.innerText || box.textContent || '').trim()) {{
                box.textContent = qText;
            }}
            box.dispatchEvent(new Event('input', {{ bubbles: true }}));
            const sendSel = (
                'button[aria-label*="Send" i], '
                + 'button[mattooltip*="Send" i], '
                + 'button.send-button'
            );
            for (let i = 0; i < 20; i++) {{
                const sendBtn = Array.from(document.querySelectorAll(sendSel)).find(
                    (b) => !b.disabled && b.getAttribute('aria-disabled') !== 'true'
                );
                if (sendBtn) {{
                    sendBtn.click();
                    return {{ sent: true, tool: {json.dumps(tool_cfg[1])} }};
                }}
                await new Promise((r) => setTimeout(r, 150));
            }}
            box.dispatchEvent(
                new KeyboardEvent('keydown', {{ key: 'Enter', bubbles: true }})
            );
            return {{ sent: true, tool: {json.dumps(tool_cfg[1])}, fallback: 'enter' }};
        }})()"""

        poll_js = """(() => {
            const stopBtn = document.querySelector('button[aria-label*="Stop" i]');
            const stopVisible = Boolean(
                stopBtn && !stopBtn.disabled && stopBtn.getAttribute('aria-hidden') !== 'true'
            );
            const tierBtn = document.querySelector('button[data-test-id="bard-mode-menu-button"]');
            const badge = tierBtn ? (tierBtn.innerText || tierBtn.textContent || '').trim() : 'Pro';
            const resps = Array.from(document.querySelectorAll('model-response'));
            const last = resps.length ? resps[resps.length - 1] : null;
            const text = last ? (last.innerText || last.textContent || '').trim() : '';
            return {
                done: Boolean(text && !stopVisible),
                text,
                modelBadge: badge,
                respCount: resps.length,
            };
        })()"""

        with _background_cdp_tab(self._rpc, "https://gemini.google.com/u/0/app") as (_tid, sid):
            deadline = time.monotonic() + self._timeout_s
            badge = "Pro"
            while True:
                st = _eval_cdp_js(self._rpc, sid, ready_js)
                if isinstance(st, dict) and st.get("ready"):
                    badge = str(st.get("modelBadge") or "Pro").strip()
                    break
                if time.monotonic() >= deadline:
                    raise CdpCommandError("Gemini App prompt box did not become ready in time")
                time.sleep(self._poll_interval_s)

            if "flash" in badge.lower():
                return {"model_badge": badge, "content": b"", "ext": "md"}

            sent = _eval_cdp_js(self._rpc, sid, submit_js)
            if not isinstance(sent, dict) or not sent.get("sent"):
                raise CdpCommandError(f"Failed submitting Gemini App prompt: {sent!r}")

            last_seen = ""
            stable_hits = 0
            while True:
                polled = _eval_cdp_js(self._rpc, sid, poll_js)
                if isinstance(polled, dict):
                    badge = str(polled.get("modelBadge") or badge).strip()
                    if "flash" in badge.lower():
                        return {"model_badge": badge, "content": b"", "ext": "md"}
                    text = str(polled.get("text") or "").strip()
                    if polled.get("done") and text:
                        if text == last_seen:
                            stable_hits += 1
                        else:
                            last_seen = text
                            stable_hits = 1
                        if stable_hits >= 2:
                            return {
                                "model_badge": badge,
                                "content": text.encode("utf-8"),
                                "ext": "md",
                            }
                if time.monotonic() >= deadline:
                    raise CdpCommandError("Gemini App response timed out")
                time.sleep(self._poll_interval_s)


def serve_cdp_supervisor_pipe(
    *,
    pipe_name: str = CDP_PIPE_NAME,
    max_instances: int = 8,
    chrome_executable: str | Path | None = None,
    profile_dir: Path | None = None,
    process_port: Win32ProcessPort | None = None,
    cdp_port: CdpTransportPort | None = None,
    max_sessions: int | None = None,
) -> int:
    """Run the isolated Zero-TCP CDP supervisor over a SID-DACL Windows Named Pipe."""
    from pentagem.mcp_pipe import serve_mcp_pipe

    owned_transport: PipeCdpTransportAdapter | None = None
    if cdp_port is None:
        owned_transport = PipeCdpTransportAdapter()
        transport: CdpTransportPort = owned_transport
    else:
        transport = cdp_port

    if process_port is None:
        proc: Win32ProcessPort = Win32CdpProcessAdapter(
            profile_dir=profile_dir,
            transport=owned_transport,
        )
    else:
        proc = process_port

    supervisor = CdpSupervisor(
        chrome_executable=chrome_executable or default_chrome_executable(),
        process_port=proc,
        cdp_port=transport,
    )
    dispatcher = CdpSupervisorRpcDispatcher(
        supervisor=supervisor,
        process_port=proc,
        cdp_port=transport,
    )
    try:
        return serve_mcp_pipe(
            pipe_name=pipe_name,
            max_instances=max_instances,
            server=dispatcher,  # type: ignore[arg-type]
            max_sessions=max_sessions,
        )
    finally:
        if owned_transport is not None:
            owned_transport.close()


def main(argv: list[str] | None = None) -> int:
    """Console entrypoint for standalone `pentagem-cdp-supervisor`."""
    _ = argv
    state_dir = Path.home() / ".pentagem"
    state_dir.mkdir(parents=True, exist_ok=True)
    pid_file = state_dir / "cdp_supervisor.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    try:
        return serve_cdp_supervisor_pipe(
            pipe_name=CDP_PIPE_NAME,
            profile_dir=state_dir / "chrome-profile",
        )
    finally:
        if pid_file.exists():
            pid_file.unlink()


if __name__ == "__main__":
    raise SystemExit(main())
