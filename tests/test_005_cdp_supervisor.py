"""Tests for Issue 005: Zero-TCP CDP Supervisor, Named Pipe Pool, and Download Demuxer."""

from __future__ import annotations

import json
import re
import struct
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pentagem.cas import DlpBlockedError, NvmeCasStore
from pentagem.cdp_supervisor import (
    SW_SHOWMINNOACTIVE,
    WINDOWS_ANTI_OCCLUSION_ARGS,
    CdpSupervisor,
    NamedPipeMultiplexClient,
    NamedPipeServerPool,
    build_current_user_sddl,
    build_ucrt_reserved2,
)
from pentagem.download_demux import DownloadDemuxer


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)

    def now_utc(self) -> datetime:
        return self._now

    def advance_ms(self, ms: int) -> None:
        self._now += timedelta(milliseconds=ms)


class FakeWin32ProcessPort:
    def __init__(self) -> None:
        self.launches: list[dict[str, Any]] = []
        self.alive_pids: set[int] = set()
        self._next_pid = 4000

    def launch_chrome(
        self,
        executable: str | Path,
        args: Sequence[str],
        startup_flags: int,
        show_window: int,
        lp_reserved2: bytes,
    ) -> int:
        pid = self._next_pid
        self._next_pid += 1
        self.alive_pids.add(pid)
        self.launches.append(
            {
                "executable": str(executable),
                "args": list(args),
                "startup_flags": startup_flags,
                "show_window": show_window,
                "lp_reserved2": lp_reserved2,
                "pid": pid,
            }
        )
        return pid

    def is_alive(self, pid: int) -> bool:
        return pid in self.alive_pids


class FakeWin32PipePort:
    def __init__(self, busy_failures_before_ok: int = 0) -> None:
        self.created_pipes: list[tuple[str, str, int]] = []
        self.busy_failures_remaining = busy_failures_before_ok
        self.wait_calls: list[tuple[str, int]] = []
        self.closed_handles: list[int] = []
        self._next_handle = 100

    def create_named_pipe(self, pipe_name: str, sddl: str, instance_index: int) -> int:
        handle = self._next_handle
        self._next_handle += 1
        self.created_pipes.append((pipe_name, sddl, instance_index))
        return handle

    def connect_pipe(self, pipe_name: str, timeout_ms: int) -> int:
        if self.busy_failures_remaining > 0:
            self.busy_failures_remaining -= 1
            err = OSError("All pipe instances are busy")
            err.winerror = 231
            raise err
        handle = self._next_handle
        self._next_handle += 1
        return handle

    def wait_named_pipe(self, pipe_name: str, timeout_ms: int) -> bool:
        self.wait_calls.append((pipe_name, timeout_ms))
        return True

    def close_handle(self, handle: int) -> None:
        self.closed_handles.append(handle)

    def send_rpc(self, handle: int, payload: bytes) -> bytes:
        req = json.loads(payload.decode("utf-8"))
        payload = {"id": req.get("id"), "result": {"ok": True, "method": req["method"]}}
        return json.dumps(payload).encode("utf-8")


class FakeCdpTransportPort:
    def __init__(self) -> None:
        self.commands: list[tuple[str, dict[str, Any]]] = []
        self.connected = True
        self._next_target = 1

    def send_command(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self.commands.append((method, dict(params)))
        if method == "Target.createTarget":
            tid = f"tab-{self._next_target}"
            self._next_target += 1
            return {"targetId": tid}
        return {"ok": True}

    def is_connected(self) -> bool:
        return self.connected

    def reconnect(self) -> None:
        self.connected = True


def test_build_ucrt_reserved2_exact_49_bytes() -> None:
    buf = build_ucrt_reserved2(11, 22, 33, 44, 55)
    assert len(buf) == 49
    count, f0, f1, f2, f3, f4, h0, h1, h2, h3, h4 = struct.unpack("<i5B5Q", buf)
    assert count == 5
    assert [f0, f1, f2, f3, f4] == [0x41, 0x41, 0x41, 0x09, 0x09]
    assert (h0, h1, h2, h3, h4) == (11, 22, 33, 44, 55)


def test_build_current_user_sddl_strict() -> None:
    sddl = build_current_user_sddl("S-1-5-21-100-200-300-1001")
    assert sddl == "D:(A;;GA;;;S-1-5-21-100-200-300-1001)"
    assert not re.search(r";(WD|BU)\)", sddl)


def test_pipe_pool_and_busy_231_backoff_recovery() -> None:
    pipe_port = FakeWin32PipePort(busy_failures_before_ok=3)
    sddl = build_current_user_sddl("S-1-5-21-100-200-300-1001")
    pool = NamedPipeServerPool(sddl=sddl, pipe_port=pipe_port, pool_size=8)
    handles = pool.initialize()
    assert len(handles) == 8

    client = NamedPipeMultiplexClient(pipe_port=pipe_port)
    resp = client.call("Browser.getVersion", {})
    assert resp["ok"] is True
    assert [ms for _, ms in pipe_port.wait_calls] == [50, 100, 200]


def test_supervisor_zero_tcp_and_tab_survival_on_client_disconnect() -> None:
    proc_port = FakeWin32ProcessPort()
    cdp_port = FakeCdpTransportPort()
    pipe_port = FakeWin32PipePort()
    supervisor = CdpSupervisor(
        chrome_executable="chrome.exe",
        process_port=proc_port,
        cdp_port=cdp_port,
    )

    health1 = supervisor.ensure_browser()
    assert health1.alive is True
    assert health1.tcp_ports_open == 0
    assert len(proc_port.launches) == 1
    launch = proc_port.launches[0]
    assert launch["show_window"] == SW_SHOWMINNOACTIVE == 7
    assert len(launch["lp_reserved2"]) == 49
    assert "--remote-debugging-pipe" in launch["args"]
    for flag in WINDOWS_ANTI_OCCLUSION_ARGS:
        assert flag in launch["args"]
    assert not any("--remote-debugging-port" in a for a in launch["args"])

    tid = supervisor.open_background_tab("https://example.com")
    assert tid == "tab-1"

    client = NamedPipeMultiplexClient(pipe_port=pipe_port)
    client.call("Target.getTargets", {})
    client.disconnect()

    # Reconnect and ensure browser + tab survive without spawning a second browser
    client.connect()
    health2 = supervisor.ensure_browser()
    assert health2.pid == health1.pid
    assert health2.active_tabs == 1
    assert len(proc_port.launches) == 1


def test_download_demuxer_4_tab_isolation_expiry_and_dlp_cas(tmp_path: Path) -> None:
    clock = FakeClock()
    cas = NvmeCasStore(root_dir=tmp_path / "cas", clock=clock)
    demux = DownloadDemuxer(cas_store=cas, clock=clock, max_concurrent_tabs=4)

    # Arm 4 concurrent tabs
    for idx in range(1, 5):
        demux.arm_trigger(f"tab-{idx}", ttl_ms=200)
    assert demux.active_lock_count() == 4

    # Staggered/out-of-order downloadWillBegin events resolve to exact targetIds
    assert demux.on_download_will_begin("guid-3", "tab-3", "report3.pdf") == "tab-3"
    assert demux.on_download_will_begin("guid-1", "tab-1", "report1.pdf") == "tab-1"
    assert demux.on_download_will_begin("guid-4", "tab-4", "report4.pdf") == "tab-4"
    assert demux.on_download_will_begin("guid-2", "tab-2", "report2.pdf") == "tab-2"
    assert demux.active_lock_count() == 0

    # Complete downloads into distinct CAS blobs
    blobs: dict[str, str] = {}
    for idx in range(1, 5):
        staging = tmp_path / f"staging_{idx}.txt"
        staging.write_bytes(f"payload-for-tab-{idx}".encode())
        rec = demux.on_download_completed(f"guid-{idx}", staging)
        blobs[f"tab-{idx}"] = rec.sha256
    assert len(set(blobs.values())) == 4

    # Expired 200ms trigger-lock releases automatically without deadlocking subsequent tabs
    demux.arm_trigger("tab-stale", ttl_ms=200)
    clock.advance_ms(200)
    assert demux.active_lock_count() == 0
    demux.arm_trigger("tab-fresh", ttl_ms=200)
    assert demux.on_download_will_begin("guid-fresh", "tab-fresh", "fresh.txt") == "tab-fresh"

    # DLP blocks secret payload
    secret_staging = tmp_path / "secret.txt"
    secret_staging.write_bytes(b"-----BEGIN RSA PRIVATE KEY-----\nMIIE...")
    with pytest.raises(DlpBlockedError):
        demux.on_download_completed("guid-fresh", secret_staging)
