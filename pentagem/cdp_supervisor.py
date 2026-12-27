"""Zero-TCP CDP Supervisor, 64-bit UCRT FD 3/4 Pipe Launcher, and SID-DACL Named Pipe Pool."""

from __future__ import annotations

import json
import re
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

SW_SHOWMINNOACTIVE = 7
STARTF_USESHOWWINDOW = 0x00000001
ERROR_PIPE_BUSY = 231
WINDOWS_ANTI_OCCLUSION_ARGS: tuple[str, ...] = (
    "--disable-features=CalculateNativeWinOcclusion,BackForwardCache,MediaRouter",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
)
_UCRT_PIPE_FLAGS = (0x41, 0x41, 0x41, 0x09, 0x09)
_SID_RE = re.compile(r"^S-1-\d+(?:-\d+)+$")
_FORBIDDEN_ACE_RE = re.compile(r";(WD|BU)\)")


class Win32ProcessPort(Protocol):
    """Port for launching and inspecting OS browser processes."""

    def launch_chrome(
        self,
        executable: str | Path,
        args: Sequence[str],
        startup_flags: int,
        show_window: int,
        lp_reserved2: bytes,
    ) -> int:
        """Launch Chrome with STARTUPINFOEX/lpReserved2 and return PID."""
        ...

    def is_alive(self, pid: int) -> bool:
        """Return True if the process with the given PID is still running."""
        ...


class Win32PipePort(Protocol):
    """Port for Windows Named Pipe server/client operations."""

    def create_named_pipe(self, pipe_name: str, sddl: str, instance_index: int) -> int:
        """Create a named pipe server instance and return its handle."""
        ...

    def connect_pipe(self, pipe_name: str, timeout_ms: int) -> int:
        """Connect to a named pipe server and return a client handle."""
        ...

    def wait_named_pipe(self, pipe_name: str, timeout_ms: int) -> bool:
        """Wait for a named pipe instance to become available."""
        ...

    def close_handle(self, handle: int) -> None:
        """Close a Win32 pipe handle."""
        ...

    def send_rpc(self, handle: int, payload: bytes) -> bytes:
        """Send an RPC frame over the pipe handle and return response bytes."""
        ...


class CdpTransportPort(Protocol):
    """Port for sending CDP commands over the FD 3/4 pipe transport."""

    def send_command(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        """Send a CDP JSON-RPC command and return its result dict."""
        ...

    def is_connected(self) -> bool:
        """Return True if the CDP transport is currently connected."""
        ...

    def reconnect(self) -> None:
        """Reconnect the CDP transport without restarting Chrome."""
        ...


def build_ucrt_reserved2(
    stdin_h: int,
    stdout_h: int,
    stderr_h: int,
    read_pipe_h: int,
    write_pipe_h: int,
) -> bytes:
    """Build the exact 49-byte 64-bit UCRT STARTUPINFO.lpReserved2 buffer."""
    handles = (stdin_h, stdout_h, stderr_h, read_pipe_h, write_pipe_h)
    if any(h < 0 for h in handles):
        raise ValueError("All Win32 handles must be non-negative integers")
    return struct.pack("<i5B5Q", 5, *_UCRT_PIPE_FLAGS, *handles)


def build_current_user_sddl(user_sid: str) -> str:
    """Build a strict current-user-only DACL SDDL string."""
    if not _SID_RE.match(user_sid):
        raise ValueError(f"Invalid Windows SID format: {user_sid!r}")
    sddl = f"D:(A;;GA;;;{user_sid})"
    if _FORBIDDEN_ACE_RE.search(sddl):
        raise ValueError("SDDL must not grant access to Everyone (WD) or Users (BU)")
    return sddl


@dataclass(frozen=True)
class SupervisorHealth:
    """Health snapshot of the isolated CDP supervisor."""

    pid: int
    alive: bool
    tcp_ports_open: int
    active_tabs: int


class NamedPipeServerPool:
    """Pre-created >=8-instance SID-DACL Windows Named Pipe server pool."""

    def __init__(
        self,
        sddl: str,
        pipe_port: Win32PipePort,
        pipe_name: str = r"\\.\pipe\pentagem_cdp",
        pool_size: int = 8,
    ) -> None:
        if pool_size < 8:
            raise ValueError("pool_size must be >= 8")
        if _FORBIDDEN_ACE_RE.search(sddl) or "(A;;GA;;;S-1-" not in sddl:
            raise ValueError("SDDL must restrict access to a single user SID")
        self.pipe_name = pipe_name
        self.pool_size = pool_size
        self.sddl = sddl
        self._pipe_port = pipe_port
        self._handles: list[int] = []

    def initialize(self) -> tuple[int, ...]:
        """Pre-create all server pipe instances."""
        if not self._handles:
            for idx in range(self.pool_size):
                handle = self._pipe_port.create_named_pipe(self.pipe_name, self.sddl, idx)
                self._handles.append(handle)
        return tuple(self._handles)

    @property
    def active_handles(self) -> tuple[int, ...]:
        """Return currently open server pipe handles."""
        return tuple(self._handles)

    def close_all(self) -> None:
        """Close all pre-created server pipe handles."""
        for handle in self._handles:
            self._pipe_port.close_handle(handle)
        self._handles.clear()


class NamedPipeMultiplexClient:
    """Persistent multiplexed Named Pipe client with WaitNamedPipeW exponential backoff."""

    def __init__(
        self,
        pipe_port: Win32PipePort,
        pipe_name: str = r"\\.\pipe\pentagem_cdp",
        initial_backoff_ms: int = 50,
        max_backoff_ms: int = 2000,
    ) -> None:
        self.pipe_name = pipe_name
        self._pipe_port = pipe_port
        self._initial_backoff_ms = initial_backoff_ms
        self._max_backoff_ms = max_backoff_ms
        self._handle: int | None = None
        self._next_id = 1

    def connect(self, max_attempts: int = 8) -> int:
        """Connect to the named pipe, backing off on ERROR_PIPE_BUSY (231)."""
        if self._handle is not None:
            return self._handle

        backoff_ms = self._initial_backoff_ms
        for attempt in range(max_attempts):
            try:
                self._handle = self._pipe_port.connect_pipe(self.pipe_name, backoff_ms)
                return self._handle
            except OSError as exc:
                if getattr(exc, "winerror", None) != ERROR_PIPE_BUSY or attempt == max_attempts - 1:
                    raise
                self._pipe_port.wait_named_pipe(self.pipe_name, backoff_ms)
                backoff_ms = min(self._max_backoff_ms, backoff_ms * 2)

        raise RuntimeError("Unreachable pipe connect retry loop")

    def disconnect(self) -> None:
        """Disconnect client session without affecting the supervisor or Chrome."""
        if self._handle is not None:
            self._pipe_port.close_handle(self._handle)
            self._handle = None

    def call(
        self,
        method: str,
        params: dict[str, Any],
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        """Execute a JSON-RPC call over the named pipe."""
        handle = self.connect(max_attempts=8)
        req_id = self._next_id
        self._next_id += 1
        payload = json.dumps(
            {"id": req_id, "method": method, "params": params, "timeout_sec": timeout_sec}
        ).encode("utf-8")
        raw = self._pipe_port.send_rpc(handle, payload)
        parsed = json.loads(raw.decode("utf-8"))
        result = parsed.get("result", {})
        return result if isinstance(result, dict) else {"value": result}


class CdpSupervisor:
    """Zero-TCP Chrome supervisor using FD 3/4 UCRT pipes and SW_SHOWMINNOACTIVE."""

    def __init__(
        self,
        chrome_executable: str | Path,
        process_port: Win32ProcessPort,
        cdp_port: CdpTransportPort,
        pipe_handles: tuple[int, int, int, int, int] = (10, 11, 12, 13, 14),
    ) -> None:
        self._chrome_executable = chrome_executable
        self._process_port = process_port
        self._cdp_port = cdp_port
        self._pipe_handles = pipe_handles
        self._pid: int | None = None
        self._tabs: list[str] = []

    def ensure_browser(self) -> SupervisorHealth:
        """Ensure minimized zero-TCP Chrome is running and return health."""
        args = [
            "--remote-debugging-pipe",
            "--no-first-run",
            "--no-default-browser-check",
            *WINDOWS_ANTI_OCCLUSION_ARGS,
        ]
        if self._pid is None or not self._process_port.is_alive(self._pid):
            reserved2 = build_ucrt_reserved2(*self._pipe_handles)
            self._pid = self._process_port.launch_chrome(
                executable=self._chrome_executable,
                args=args,
                startup_flags=STARTF_USESHOWWINDOW,
                show_window=SW_SHOWMINNOACTIVE,
                lp_reserved2=reserved2,
            )
        elif not self._cdp_port.is_connected():
            try:
                self._cdp_port.reconnect()
            except Exception:
                reserved2 = build_ucrt_reserved2(*self._pipe_handles)
                self._tabs.clear()
                self._pid = self._process_port.launch_chrome(
                    executable=self._chrome_executable,
                    args=args,
                    startup_flags=STARTF_USESHOWWINDOW,
                    show_window=SW_SHOWMINNOACTIVE,
                    lp_reserved2=reserved2,
                )

        return SupervisorHealth(
            pid=self._pid,
            alive=True,
            tcp_ports_open=0,
            active_tabs=len(self._tabs),
        )

    def open_background_tab(self, url: str) -> str:
        """Open a background tab via CDP without stealing OS focus."""
        self.ensure_browser()
        resp = self._cdp_port.send_command("Target.createTarget", {"url": url, "background": True})
        target_id = str(resp["targetId"])
        if target_id not in self._tabs:
            self._tabs.append(target_id)
        return target_id

    def close_tab(self, target_id: str) -> None:
        """Close a background tab by targetId."""
        self.ensure_browser()
        self._cdp_port.send_command("Target.closeTarget", {"targetId": target_id})
        if target_id in self._tabs:
            self._tabs.remove(target_id)
