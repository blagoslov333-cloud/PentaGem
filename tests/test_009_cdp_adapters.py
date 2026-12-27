"""TDD tests for Phase B2: Zero-TCP CDP Supervisor, FD 3/4 transport, and browser adapters."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import queue
import sys
import threading
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from pentagem import cli, hooks
from pentagem.adapters_cdp import (
    CdpCommandError,
    CdpGeminiAppAdapter,
    CdpNotebookChatAdapter,
    CdpNotebookStudioAdapter,
    CdpSupervisorRpcDispatcher,
    CdpSupervisorUnavailableError,
    PipeCdpTransportAdapter,
    Win32CdpPipeClient,
    serve_cdp_supervisor_pipe,
    validate_zero_tcp_chrome_args,
)
from pentagem.attestation import sign_trusted_context
from pentagem.cdp_supervisor import (
    STARTF_USESHOWWINDOW,
    SW_SHOWMINNOACTIVE,
    CdpSupervisor,
    build_ucrt_reserved2,
)
from pentagem.dpapi import DpapiSecretStore
from pentagem.mcp_pipe import build_default_mcp_server
from pentagem.oauth import OAUTH_DPAPI_PURPOSE, REQUIRED_GOOGLE_SCOPES


class _FakeClock:
    def __init__(self, now: datetime | None = None) -> None:
        self._now = now or datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

    def now_utc(self) -> datetime:
        return self._now


class _FakeDpapiBackend:
    def __init__(self, key: bytes = b"cdp-test-dpapi-key") -> None:
        self._key = key

    def _xor(self, data: bytes, entropy: bytes) -> bytes:
        stream = hashlib.sha256(self._key + entropy).digest()
        return bytes(b ^ stream[i % len(stream)] for i, b in enumerate(data))

    def protect(self, plaintext: bytes, entropy: bytes) -> bytes:
        masked = self._xor(plaintext, entropy)
        mac = hmac.new(self._key, entropy + b":" + masked, hashlib.sha256).digest()
        return mac + masked

    def unprotect(self, ciphertext: bytes, entropy: bytes) -> bytes:
        if len(ciphertext) < 32:
            raise ValueError("short")
        mac, masked = ciphertext[:32], ciphertext[32:]
        expected = hmac.new(self._key, entropy + b":" + masked, hashlib.sha256).digest()
        if not hmac.compare_digest(mac, expected):
            raise ValueError("mac mismatch")
        return self._xor(masked, entropy)


class _FakeProcessPort:
    def __init__(self, start_pid: int = 5000) -> None:
        self.launches: list[dict[str, Any]] = []
        self.alive_pids: set[int] = set()
        self._next_pid = start_pid

    def launch_chrome(
        self,
        executable: str | Path,
        args: Sequence[str],
        startup_flags: int,
        show_window: int,
        lp_reserved2: bytes,
    ) -> int:
        validate_zero_tcp_chrome_args(args, startup_flags, show_window, lp_reserved2)
        pid = self._next_pid
        self._next_pid += 1
        self.alive_pids.add(pid)
        self.launches.append(
            {
                "executable": str(executable),
                "args": list(args),
                "startup_flags": startup_flags,
                "show_window": show_window,
                "lp_reserved2_len": len(lp_reserved2),
                "pid": pid,
            }
        )
        return pid

    def is_alive(self, pid: int) -> bool:
        return pid in self.alive_pids


class _FakeCdpRpcClient:
    """In-memory CdpRpcClientPort simulating Target + Runtime.evaluate flows."""

    def __init__(self, eval_responder: Any) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.open_tabs: list[str] = []
        self.closed_tabs: list[str] = []
        self._eval_responder = eval_responder
        self._tab_seq = 0
        self._session_seq = 0

    def call(
        self,
        method: str,
        params: Mapping[str, Any],
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        _ = timeout_sec
        self.calls.append((method, dict(params)))
        if method == "health":
            return {
                "browser_running": True,
                "alive": True,
                "pid": 5000,
                "tcp_ports_open": 0,
                "active_tabs": len(self.open_tabs),
                "tabs": list(self.open_tabs),
            }
        if method == "open_background_tab":
            self._tab_seq += 1
            tid = f"tab-{self._tab_seq}"
            self.open_tabs.append(tid)
            return {"targetId": tid, "pid": 5000, "tcp_ports_open": 0, "background": True}
        if method == "close_tab":
            tid = str(params["targetId"])
            self.closed_tabs.append(tid)
            if tid in self.open_tabs:
                self.open_tabs.remove(tid)
            return {"closed": True, "targetId": tid}
        if method == "cdp_send":
            cdp_method = str(params["method"])
            cdp_params = params.get("params") or {}
            if cdp_method == "Target.attachToTarget":
                self._session_seq += 1
                return {"sessionId": f"sess-{self._session_seq}"}
            if cdp_method == "Runtime.evaluate":
                expr = str(cdp_params.get("expression", ""))
                val = self._eval_responder(expr, cdp_params, params.get("sessionId"))
                return {"result": {"type": "object", "value": val}}
            return {"ok": True}
        raise AssertionError(f"Unexpected RPC method: {method}")


def test_validate_zero_tcp_chrome_args_rejects_tcp_port_wrong_window_and_bad_reserved2() -> None:
    valid_r2 = build_ucrt_reserved2(1, 2, 3, 4, 5)
    valid_args = ["--remote-debugging-pipe", "--no-first-run"]

    # Happy path passes silently
    validate_zero_tcp_chrome_args(valid_args, STARTF_USESHOWWINDOW, SW_SHOWMINNOACTIVE, valid_r2)

    with pytest.raises(ValueError, match="49 bytes"):
        validate_zero_tcp_chrome_args(
            valid_args, STARTF_USESHOWWINDOW, SW_SHOWMINNOACTIVE, b"short"
        )

    with pytest.raises(ValueError, match="STARTF_USESHOWWINDOW"):
        validate_zero_tcp_chrome_args(valid_args, 0, SW_SHOWMINNOACTIVE, valid_r2)

    with pytest.raises(ValueError, match="SW_SHOWMINNOACTIVE"):
        validate_zero_tcp_chrome_args(valid_args, STARTF_USESHOWWINDOW, 1, valid_r2)

    with pytest.raises(ValueError, match="--remote-debugging-pipe"):
        validate_zero_tcp_chrome_args(["--no-first-run"], STARTF_USESHOWWINDOW, 7, valid_r2)

    with pytest.raises(ValueError, match="Forbidden TCP debugging flag"):
        validate_zero_tcp_chrome_args(
            ["--remote-debugging-pipe", "--remote-debugging-port=9222"],
            STARTF_USESHOWWINDOW,
            SW_SHOWMINNOACTIVE,
            valid_r2,
        )


def test_pipe_cdp_transport_null_delimited_rpc_events_and_error_handling() -> None:
    rx_queue: queue.Queue[bytes] = queue.Queue()
    sent_frames: list[dict[str, Any]] = []

    def _read_fn() -> bytes:
        return rx_queue.get()

    def _write_fn(data: bytes) -> None:
        assert data.endswith(b"\x00")
        req = json.loads(data[:-1].decode("utf-8"))
        sent_frames.append(req)
        req_id = req["id"]
        if req["method"] == "Fail.method":
            frame = {"id": req_id, "error": {"code": -32000, "message": "boom"}}
        else:
            # Push an out-of-band CDP event AND split the correlated reply across chunks!
            evt_payload = json.dumps(
                {"method": "Target.targetCreated", "params": {"ok": True}}
            ).encode("utf-8")
            evt = evt_payload + b"\x00"
            rx_queue.put(evt)
            reply = json.dumps({"id": req_id, "result": {"echo": req["method"]}}).encode("utf-8")
            rx_queue.put(reply[:10])
            rx_queue.put(reply[10:] + b"\x00")
            return
        rx_queue.put(json.dumps(frame).encode("utf-8") + b"\x00")

    def _close_fn() -> None:
        rx_queue.put(b"")

    transport = PipeCdpTransportAdapter(read_fn=_read_fn, write_fn=_write_fn, close_fn=_close_fn)
    try:
        assert transport.is_connected() is True
        res = transport.send_command("Runtime.evaluate", {"expression": "1+1"}, session_id="s-9")
        assert res == {"echo": "Runtime.evaluate"}
        assert sent_frames[0]["sessionId"] == "s-9"
        assert len(transport.recent_events) == 1
        assert transport.recent_events[0]["method"] == "Target.targetCreated"

        with pytest.raises(CdpCommandError, match="boom"):
            transport.send_command("Fail.method", {})
    finally:
        transport.close()


def test_cdp_supervisor_rpc_dispatcher_health_tabs_and_cdp_send() -> None:
    proc = _FakeProcessPort()
    rx_queue: queue.Queue[bytes] = queue.Queue()

    def _write_fn(data: bytes) -> None:
        req = json.loads(data[:-1].decode("utf-8"))
        method = req["method"]
        if method == "Target.createTarget":
            result: dict[str, Any] = {"targetId": "tab-bg-1"}
        elif method == "Target.attachToTarget":
            result = {"sessionId": "sess-bg-1"}
        else:
            result = {"ok": True, "method": method}
        rx_queue.put(json.dumps({"id": req["id"], "result": result}).encode("utf-8") + b"\x00")

    transport = PipeCdpTransportAdapter(
        read_fn=rx_queue.get,
        write_fn=_write_fn,
        close_fn=lambda: rx_queue.put(b""),
    )
    supervisor = CdpSupervisor(
        chrome_executable="chrome.exe", process_port=proc, cdp_port=transport
    )
    dispatcher = CdpSupervisorRpcDispatcher(
        supervisor=supervisor,
        process_port=proc,
        cdp_port=transport,
    )
    try:
        # health must be purely observational and NEVER launch Chrome
        h0 = dispatcher.handle_request({"id": 1, "method": "health", "params": {}})
        assert h0["result"]["browser_running"] is False
        assert proc.launches == []

        t1 = dispatcher.handle_request(
            {"id": 2, "method": "open_background_tab", "params": {"url": "https://example.com"}}
        )
        assert t1["result"]["targetId"] == "tab-bg-1"
        assert t1["result"]["tcp_ports_open"] == 0
        assert len(proc.launches) == 1
        assert proc.launches[0]["lp_reserved2_len"] == 49
        assert proc.launches[0]["show_window"] == SW_SHOWMINNOACTIVE

        h1 = dispatcher.handle_request({"id": 3, "method": "health", "params": {}})
        assert h1["result"]["browser_running"] is True
        assert h1["result"]["active_tabs"] == 1

        c1 = dispatcher.handle_request(
            {
                "id": 4,
                "method": "cdp_send",
                "params": {"method": "Target.attachToTarget", "params": {"targetId": "tab-bg-1"}},
            }
        )
        assert c1["result"] == {"sessionId": "sess-bg-1"}

        cl = dispatcher.handle_request(
            {"id": 5, "method": "close_tab", "params": {"targetId": "tab-bg-1"}}
        )
        assert cl["result"] == {"closed": True, "targetId": "tab-bg-1"}
    finally:
        transport.close()


def test_cdp_browser_adapters_notebook_chat_studio_and_gemini_flash_quarantine() -> None:
    # 1. NotebookChatAdapter
    chat_poll_step = {"n": 0}

    def _chat_eval(expr: str, _p: Any, _s: Any) -> Any:
        if "dispatchEvent" in expr:
            return {"sent": True}
        chat_poll_step["n"] += 1
        if chat_poll_step["n"] == 1:
            return {"ready": True, "msgCount": 1, "lastMsg": "old", "stopVisible": False}
        return {
            "ready": True,
            "msgCount": 2,
            "lastMsg": "Grounded CDP answer",
            "stopVisible": False,
            "citations": [{"quote": "citation-1"}],
        }

    chat_rpc = _FakeCdpRpcClient(_chat_eval)
    chat_res = CdpNotebookChatAdapter(chat_rpc, poll_interval_s=0.001).query_notebook(
        "notebooks/nb-7", "What is PentaGem?"
    )
    assert chat_res["answer"] == "Grounded CDP answer"
    assert chat_res["citations"] == [{"quote": "citation-1"}]
    assert chat_rpc.closed_tabs == ["tab-1"]

    # 2. NotebookStudioAdapter: real OOPIF extraction + fail loudly (None) when empty
    def _studio_eval_ok(expr: str, _p: Any, _s: Any) -> Any:
        if "match.click()" in expr:
            return {"clicked": True}
        if "data-app-data" in expr:
            return {"tier": "oopif_json", "text": '{"nodes": ["root"]}', "ext": "json"}
        return {"ready": True}

    studio_rpc = _FakeCdpRpcClient(_studio_eval_ok)
    studio_out = CdpNotebookStudioAdapter(studio_rpc, poll_interval_s=0.001).generate_and_extract(
        "nb-7", "mind_map", None
    )
    assert studio_out is not None
    assert studio_out["tier"] == "oopif_json"
    assert b'"nodes"' in studio_out["content"]
    assert studio_rpc.closed_tabs == ["tab-1"]

    studio_empty = CdpNotebookStudioAdapter(
        _FakeCdpRpcClient(
            lambda e, _p, _s: {"clicked": True}
            if "match.click()" in e
            else (None if "data-app-data" in e else {"ready": True})
        ),
        poll_interval_s=0.001,
        timeout_s=0.02,
    ).generate_and_extract("nb-7", "audio_overview", None)
    assert studio_empty is None

    # 3. GeminiAppAdapter: Pro works cleanly, Flash returns flash badge immediately without submit
    def _gemini_pro(expr: str, _p: Any, _s: Any) -> Any:
        if "textContent =" in expr:
            return {"sent": True}
        if "model-response" in expr:
            return {"done": True, "text": "Pro visual output", "modelBadge": "2.5 Pro"}
        return {"ready": True, "modelBadge": "2.5 Pro"}

    gem_pro_rpc = _FakeCdpRpcClient(_gemini_pro)
    gem_pro = CdpGeminiAppAdapter(gem_pro_rpc, poll_interval_s=0.001).invoke(
        "search_google", "latest local MCP"
    )
    assert gem_pro["model_badge"] == "2.5 Pro"
    assert gem_pro["content"] == b"Pro visual output"
    assert gem_pro_rpc.closed_tabs == ["tab-1"]

    gem_flash_rpc = _FakeCdpRpcClient(lambda _e, _p, _s: {"ready": True, "modelBadge": "2.5 Flash"})
    gem_flash = CdpGeminiAppAdapter(gem_flash_rpc, poll_interval_s=0.001).invoke(
        "create_image", "architecture diagram"
    )
    assert "flash" in str(gem_flash["model_badge"]).lower()
    assert gem_flash["content"] == b""
    assert gem_flash_rpc.closed_tabs == ["tab-1"]


def test_mcp_server_lazy_cdp_wiring_and_fail_closed_when_supervisor_offline(
    tmp_path: Path,
) -> None:
    clock = _FakeClock()
    dpapi = DpapiSecretStore(backend=_FakeDpapiBackend())
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".pentagem.toml").write_text(
        'project_slug = "demo"\nsensitivity = "PUBLIC"\ndefault_ttl_class = "WORKING_BUS_30D"\n',
        encoding="utf-8",
    )
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    hmac_key = hooks.load_or_create_host_hmac_key(
        key_path=state_dir / "attestation_hmac.dpapi",
        secret_store=dpapi,
    )
    dpapi.seal_to_file(
        state_dir / "oauth_token.dpapi",
        json.dumps(
            {
                "access_token": "ya29.cdp-test",
                "refresh_token": "1//cdp-refresh",
                "expires_at_utc": (clock.now_utc() + timedelta(hours=1)).isoformat(),
                "scopes": list(REQUIRED_GOOGLE_SCOPES),
                "quota_project": "proj-cdp",
            }
        ).encode("utf-8"),
        purpose=OAUTH_DPAPI_PURPOSE,
    )
    http_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={"notebook_id": "nb-9", "sources": [{"source_id": "s1", "state": "ACTIVE"}]},
            )
        )
    )

    chat_step = {"n": 0}

    def _responder(expr: str, _p: Any, _s: Any) -> Any:
        if "bard-mode-menu-button" in expr:
            if "textContent =" in expr:
                return {"sent": True}
            if "model-response" in expr:
                return {"done": True, "text": "Gemini via lazy MCP CDP", "modelBadge": "Pro"}
            return {"ready": True, "modelBadge": "Pro"}
        if "match.click()" in expr:
            return {"clicked": True}
        if "data-app-data" in expr:
            return {"tier": "same_origin_dom", "text": "Studio briefing markdown", "ext": "md"}
        if "dispatchEvent" in expr:
            return {"sent": True}
        if "chat-panel" in expr:
            chat_step["n"] += 1
            if chat_step["n"] == 1:
                return {"ready": True, "msgCount": 0, "lastMsg": "", "stopVisible": False}
            return {
                "ready": True,
                "msgCount": 1,
                "lastMsg": "Notebook chat via lazy MCP CDP",
                "stopVisible": False,
                "citations": [{"quote": "src-1"}],
            }
        return {"ready": True}

    server = build_default_mcp_server(
        state_dir=state_dir,
        secret_store=dpapi,
        clock=clock,
        oauth_client_id="cid-cdp",
        http_client=http_client,
        cdp_client=_FakeCdpRpcClient(_responder),
    )
    now_ms = int(clock.now_utc().timestamp() * 1000)

    def _call(tool_name: str, cid: str, arguments: dict[str, Any]) -> dict[str, Any]:
        ctx = sign_trusted_context(hmac_key, "conv-cdp", cid, str(ws), now_ms).__dict__
        resp = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": cid,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": {**arguments, "_trusted_ctx": ctx}},
            }
        )
        assert resp is not None and resp["result"]["isError"] is False
        return json.loads(resp["result"]["content"][0]["text"])

    gem = _call(
        "bridge_gemini_app",
        "c-gem",
        {"tool": "search_google", "prompt": "test", "workspace_root": str(ws)},
    )
    assert gem["status"] == "ok" and gem["zero_paid_api_cost"] is True
    assert Path(gem["artifact_path"]).read_text(encoding="utf-8") == "Gemini via lazy MCP CDP"

    stu = _call(
        "bridge_notebook_studio",
        "c-stu",
        {"notebook_id": "nb-9", "artifact_kind": "reports", "workspace_root": str(ws)},
    )
    assert stu["status"] == "ok" and stu["zero_paid_api_cost"] is True

    nb_chat = _call(
        "bridge_notebook_sync",
        "c-nb",
        {
            "action": "notebook_chat",
            "notebook_id": "nb-9",
            "question": "Summarize?",
            "workspace_root": str(ws),
        },
    )
    assert nb_chat["status"] == "ok"
    assert nb_chat["metadata"]["answer"] == "Notebook chat via lazy MCP CDP"

    # Offline supervisor fails closed with AUTH_REQUIRED without crashing
    class _OfflineCdpClient:
        def call(
            self,
            method: str,
            params: Mapping[str, Any],
            timeout_sec: float = 30.0,
        ) -> dict[str, Any]:
            _ = (method, params, timeout_sec)
            raise CdpSupervisorUnavailableError("supervisor offline")

    offline_srv = build_default_mcp_server(
        state_dir=state_dir,
        secret_store=dpapi,
        clock=clock,
        oauth_client_id="cid-cdp",
        http_client=http_client,
        cdp_client=_OfflineCdpClient(),
    )
    ctx_off = sign_trusted_context(hmac_key, "conv-cdp", "c-off", str(ws), now_ms).__dict__
    off_resp = offline_srv.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "off",
            "method": "tools/call",
            "params": {
                "name": "bridge_gemini_app",
                "arguments": {
                    "tool": "search_google",
                    "prompt": "uncached-offline",
                    "workspace_root": str(ws),
                    "_trusted_ctx": ctx_off,
                },
            },
        }
    )
    assert off_resp is not None
    off_body = json.loads(off_resp["result"]["content"][0]["text"])
    assert off_body["status"] == "ERROR"
    assert off_body["error_code"] == "AUTH_REQUIRED"
    assert off_body["zero_paid_api_cost"] is True


def test_cli_cdp_status_open_tab_close_tab(tmp_path: Path) -> None:
    rpc = _FakeCdpRpcClient(lambda _e, _p, _s: {"ready": True})

    out_status = io.StringIO()
    rc_status = cli.main(
        ["cdp", "status", "--state-dir", str(tmp_path)],
        stdout=out_status,
        cdp_client=rpc,
    )
    assert rc_status == 0
    status_json = json.loads(out_status.getvalue())
    assert status_json["running"] is True
    assert status_json["tcp_ports_open"] == 0

    out_open = io.StringIO()
    rc_open = cli.main(
        ["cdp", "open-tab", "--state-dir", str(tmp_path), "--url", "https://example.com"],
        stdout=out_open,
        cdp_client=rpc,
    )
    assert rc_open == 0
    open_json = json.loads(out_open.getvalue())
    assert open_json["targetId"] == "tab-1"
    assert open_json["tcp_ports_open"] == 0

    out_close = io.StringIO()
    rc_close = cli.main(
        ["cdp", "close-tab", "--state-dir", str(tmp_path), "--target-id", "tab-1"],
        stdout=out_close,
        cdp_client=rpc,
    )
    assert rc_close == 0
    assert json.loads(out_close.getvalue())["closed"] is True


def test_live_windows_cdp_named_pipe_roundtrip() -> None:
    pipe_name = rf"\\.\pipe\pentagem_cdp_test_{os.getpid()}"
    proc = _FakeProcessPort()
    rx_queue: queue.Queue[bytes] = queue.Queue()

    def _write_fn(data: bytes) -> None:
        req = json.loads(data[:-1].decode("utf-8"))
        m = req["method"]
        result: dict[str, Any] = (
            {"targetId": "tab-pipe-1"} if m == "Target.createTarget" else {"ok": True}
        )
        rx_queue.put(json.dumps({"id": req["id"], "result": result}).encode("utf-8") + b"\x00")

    transport = PipeCdpTransportAdapter(
        read_fn=rx_queue.get,
        write_fn=_write_fn,
        close_fn=lambda: rx_queue.put(b""),
    )
    if sys.platform != "win32":
        with pytest.raises(RuntimeError, match="Windows"):
            serve_cdp_supervisor_pipe(
                pipe_name=pipe_name,
                process_port=proc,
                cdp_port=transport,
            )
        transport.close()
        return

    server_rc: list[int] = []

    def _run_srv() -> None:
        rc = serve_cdp_supervisor_pipe(
            pipe_name=pipe_name,
            max_instances=8,
            chrome_executable="chrome.exe",
            process_port=proc,
            cdp_port=transport,
            max_sessions=1,
        )
        server_rc.append(rc)

    srv_thread = threading.Thread(target=_run_srv, daemon=True)
    srv_thread.start()

    client = Win32CdpPipeClient(pipe_name=pipe_name, max_attempts=12, initial_backoff_ms=25)
    try:
        assert client.call("ping", {}) == {"ok": True}
        h0 = client.call("health", {})
        assert h0["browser_running"] is False

        eb = client.call("ensure_browser", {})
        assert eb["browser_running"] is True
        assert eb["tcp_ports_open"] == 0

        tab = client.call("open_background_tab", {"url": "https://example.com"})
        assert tab["targetId"] == "tab-pipe-1"
        assert tab["tcp_ports_open"] == 0

        closed = client.call("close_tab", {"targetId": "tab-pipe-1"})
        assert closed == {"closed": True, "targetId": "tab-pipe-1"}
    finally:
        client.close()
        transport.close()

    srv_thread.join(timeout=5.0)
    assert not srv_thread.is_alive()
    assert server_rc == [0]


def test_cdp_client_auto_starts_recovery_on_eof_and_studio_dialog_progression() -> None:
    from pentagem.adapters_cdp import CdpError

    # 1. Win32CdpPipeClient(auto_start=True) spawns supervisor once on winerror=2
    spawned: list[str] = []
    attempts = 0

    class _MockPipeStream:
        def __init__(self) -> None:
            self._buf = ""

        def write(self, data: str) -> int:
            req = json.loads(data)
            self._buf = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"alive": True}})
            return len(data)

        def flush(self) -> None:
            pass

        def readline(self) -> str:
            out, self._buf = self._buf, ""
            return out + "\n"

        def close(self) -> None:
            pass

    def _flaky_opener(pipe_name: str, **_kwargs: object) -> _MockPipeStream:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError(f"Failed to connect to {pipe_name} (winerror=2)")
        return _MockPipeStream()

    auto_cli = Win32CdpPipeClient(
        pipe_name=r"\\.\pipe\pentagem_cdp_auto_test",
        auto_start=True,
        opener=_flaky_opener,
        daemon_spawner=lambda name: spawned.append(name) or 4242,
    )
    assert auto_cli.call("health", {}) == {"alive": True}
    assert spawned == [r"\\.\pipe\pentagem_cdp_auto_test"]
    assert attempts == 2

    # 2. CdpSupervisorRpcDispatcher recovers from CdpError (EOF) by relaunching Chrome once
    class _EofFirstTransport:
        def __init__(self) -> None:
            self.connected = True
            self.tab_calls = 0

        def is_connected(self) -> bool:
            return self.connected

        def reconnect(self) -> None:
            raise CdpError("FD 3/4 pipe dead")

        def close(self) -> None:
            self.connected = False

        def send_command(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
            _ = params
            if method == "Target.createTarget":
                self.tab_calls += 1
                if self.tab_calls == 1:
                    self.connected = False
                    raise CdpError("CDP pipe closed (EOF)")
                self.connected = True
                return {"targetId": "tab-recovered"}
            return {"ok": True}

    proc2 = _FakeProcessPort()
    eof_transport = _EofFirstTransport()
    sup2 = CdpSupervisor(chrome_executable="chrome.exe", process_port=proc2, cdp_port=eof_transport)
    disp2 = CdpSupervisorRpcDispatcher(supervisor=sup2, process_port=proc2, cdp_port=eof_transport)
    rec = disp2.handle_request({"id": 9, "method": "open_background_tab", "params": {"url": "x"}})
    assert rec["result"]["targetId"] == "tab-recovered"
    assert len(proc2.launches) == 2

    # 3. CdpNotebookStudioAdapter progresses through dialog -> artifact open -> extraction
    studio_step = {"n": 0}

    def _studio_flow(expr: str, _p: Any, _s: Any) -> Any:
        if "match.click()" in expr:
            return {"clicked": True}
        if "pgFmtClicked" in expr:
            studio_step["n"] += 1
            return {"action": "clicked_generate" if studio_step["n"] == 1 else "opened_artifact"}
        if "data-app-data" in expr:
            if studio_step["n"] >= 2:
                return {"tier": "same_origin_dom", "text": "Briefing report ready", "ext": "md"}
            return None
        if "querySelectorAll(sel).length" in expr:
            return 0
        return {"ready": True}

    studio_out = CdpNotebookStudioAdapter(
        _FakeCdpRpcClient(_studio_flow),
        poll_interval_s=0.001,
        timeout_s=1.0,
    ).generate_and_extract("nb-9", "reports", None)
    assert studio_out is not None
    assert studio_out["content"] == b"Briefing report ready"


def test_cli_cdp_status_probes_live_pipe_without_pid_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pid file missing + pipe alive -> running:true; pipe dead -> running:false."""

    class _AlivePipeClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def call(
            self, method: str, params: Mapping[str, Any], timeout_sec: float = 30.0
        ) -> dict[str, Any]:
            _ = (params, timeout_sec)
            assert method == "health"
            return {"alive": True, "pid": 23388, "tcp_ports_open": 0, "active_tabs": 0}

    class _DeadPipeClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def call(
            self, method: str, params: Mapping[str, Any], timeout_sec: float = 30.0
        ) -> dict[str, Any]:
            _ = (method, params, timeout_sec)
            raise CdpSupervisorUnavailableError("pipe dead")

    monkeypatch.setattr(cli, "Win32CdpPipeClient", _AlivePipeClient)
    out_alive = io.StringIO()
    rc_alive = cli.main(["cdp", "status", "--state-dir", str(tmp_path)], stdout=out_alive)
    assert rc_alive == 0
    alive_json = json.loads(out_alive.getvalue())
    assert alive_json["running"] is True
    assert alive_json["chrome_alive"] is True
    assert alive_json["chrome_pid"] == 23388
    assert alive_json["tcp_ports_open"] == 0

    monkeypatch.setattr(cli, "Win32CdpPipeClient", _DeadPipeClient)
    out_dead = io.StringIO()
    rc_dead = cli.main(["cdp", "status", "--state-dir", str(tmp_path)], stdout=out_dead)
    assert rc_dead == 0
    dead_json = json.loads(out_dead.getvalue())
    assert dead_json["running"] is False
    assert dead_json["chrome_alive"] is False

