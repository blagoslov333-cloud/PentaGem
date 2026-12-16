"""Tests for hardened MCP Named Pipe server, proxy, fail-closed attestation, and lazy REST."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from pentagem import hooks, mcp_proxy
from pentagem.adapters_rest import (
    HttpxColabApiAdapter,
    HttpxColabProxyStreamAdapter,
    HttpxNotebookRestAdapter,
)
from pentagem.asset_cache import AssetCacheService
from pentagem.attestation import sign_trusted_context
from pentagem.cas import NvmeCasStore, TtlClass
from pentagem.dpapi import DpapiSecretStore
from pentagem.mcp_pipe import (
    DEEP_MCP_TOOLS,
    MAX_FRAME_BYTES,
    McpPipeServer,
    build_default_mcp_server,
    iter_framed_lines,
    open_windows_named_pipe,
    serve_mcp_pipe,
)
from pentagem.oauth import OAUTH_DPAPI_PURPOSE, REQUIRED_GOOGLE_SCOPES
from pentagem.proxy_stream import ZeroOAuthViolationError
from pentagem.wal_saga import WalSagaStore


class _FakeClock:
    def __init__(self, now: datetime | None = None) -> None:
        self._now = now or datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

    def now_utc(self) -> datetime:
        return self._now


class _FakeDpapiBackend:
    def __init__(self, key: bytes = b"hardening-test-dpapi-key") -> None:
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


def _setup_workspace_and_server(
    tmp_path: Path,
    *,
    sensitivity: str = "PUBLIC",
    oauth_client_id: str | None = None,
    http_client: httpx.Client | None = None,
) -> tuple[Path, Path, DpapiSecretStore, _FakeClock, bytes, McpPipeServer]:
    clock = _FakeClock()
    dpapi = DpapiSecretStore(backend=_FakeDpapiBackend())
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / ".pentagem.toml").write_text(
        f'project_slug = "demo"\nsensitivity = "{sensitivity}"\n'
        'default_ttl_class = "WORKING_BUS_30D"\n',
        encoding="utf-8",
    )
    state_dir = tmp_path / "state"
    hmac_key = hooks.load_or_create_host_hmac_key(
        key_path=state_dir / "attestation_hmac.dpapi",
        secret_store=dpapi,
    )
    server = build_default_mcp_server(
        state_dir=state_dir,
        secret_store=dpapi,
        clock=clock,
        oauth_client_id=oauth_client_id,
        http_client=http_client,
    )
    return ws, state_dir, dpapi, clock, hmac_key, server


def _seed_dpapi_oauth_token(
    state_dir: Path,
    dpapi: DpapiSecretStore,
    clock: _FakeClock,
    quota_project: str = "proj-test-1",
) -> None:
    payload = json.dumps(
        {
            "access_token": "ya29.live-test-access",
            "refresh_token": "1//live-test-refresh",
            "expires_at_utc": (clock.now_utc() + timedelta(hours=1)).isoformat(),
            "scopes": list(REQUIRED_GOOGLE_SCOPES),
            "quota_project": quota_project,
        }
    ).encode("utf-8")
    dpapi.seal_to_file(state_dir / "oauth_token.dpapi", payload, purpose=OAUTH_DPAPI_PURPOSE)


def test_fail_closed_attestation_enforced_across_all_6_tools_and_cwd_escape(
    tmp_path: Path,
) -> None:
    ws, _state, _dpapi, clock, hmac_key, server = _setup_workspace_and_server(tmp_path)
    now_ms = int(clock.now_utc().timestamp() * 1000)

    sample_args: dict[str, dict[str, object]] = {
        "bridge_gemini_app": {"tool": "search_google", "prompt": "hi", "workspace_root": str(ws)},
        "bridge_notebook_studio": {
            "notebook_id": "nb-1",
            "artifact_kind": "audio_overview",
            "workspace_root": str(ws),
        },
        "bridge_notebook_sync": {"action": "list_notebooks", "workspace_root": str(ws)},
        "bridge_asset_lookup": {"request_hash": "abc", "workspace_root": str(ws)},
        "bridge_colab_compute": {"action": "probe_quota", "workspace_root": str(ws)},
        "pentagem_control": {"action": "quota_status", "workspace_root": str(ws)},
    }

    for tool_name in DEEP_MCP_TOOLS:
        resp = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": tool_name,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": sample_args[tool_name]},
            }
        )
        assert resp is not None
        assert resp["result"]["isError"] is True
        body = json.loads(resp["result"]["content"][0]["text"])
        assert "ATTESTATION_FAILED" in body["error"]
        assert body["error_code"] == "ATTESTATION_FAILED"

    # Prompt-injected workspace_root outside attested cwd fails closed even on bridge_asset_lookup
    outside_dir = tmp_path / "escape"
    outside_dir.mkdir()
    ctx = sign_trusted_context(hmac_key, "conv-1", "escape-call-1", str(ws), now_ms).__dict__
    esc_resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {
                "name": "bridge_asset_lookup",
                "arguments": {
                    "request_hash": "abc",
                    "workspace_root": str(outside_dir),
                    "_trusted_ctx": ctx,
                },
            },
        }
    )
    assert esc_resp is not None
    assert esc_resp["result"]["isError"] is True
    assert "workspace_root outside attested cwd" in esc_resp["result"]["content"][0]["text"]


def test_cache_before_gate_request_hash_excludes_trusted_ctx(tmp_path: Path) -> None:
    ws, state_dir, dpapi, clock, hmac_key, server = _setup_workspace_and_server(tmp_path)
    base_ms = int(clock.now_utc().timestamp() * 1000)

    call_args = {"tool": "search_google", "prompt": "cached query", "workspace_root": str(ws)}
    ctx1 = sign_trusted_context(hmac_key, "c1", "call-a", str(ws), base_ms).__dict__
    resp1 = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "bridge_gemini_app",
                "arguments": {**call_args, "_trusted_ctx": ctx1},
            },
        }
    )
    assert resp1 is not None
    body1 = json.loads(resp1["result"]["content"][0]["text"])
    assert body1["error_code"] == "AUTH_REQUIRED"
    hash1 = body1["request_hash"]

    # Record asset under hash1 in the workspace manifest
    cas = NvmeCasStore(state_dir / "cas", clock=clock)
    cache = AssetCacheService(cas, clock=clock)
    rec = cas.put_blob(b"cached-response", TtlClass.WORKING_BUS_30D)
    cache.record_asset(ws, hash1, "search_google", rec, ".trigem_assets/gemini/cached.md")

    # Second call has a completely different tool_call_id and timestamp_ms -> must still CACHE_HIT
    ctx2 = sign_trusted_context(hmac_key, "c1", "call-b", str(ws), base_ms + 5000).__dict__
    resp2 = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "bridge_gemini_app",
                "arguments": {**call_args, "_trusted_ctx": ctx2},
            },
        }
    )
    assert resp2 is not None
    body2 = json.loads(resp2["result"]["content"][0]["text"])
    assert body2["status"] == "CACHE_HIT"
    assert body2["request_hash"] == hash1
    assert body2["zero_paid_api_cost"] is True


def test_mcp_protocol_notifications_ping_and_non_empty_tool_schemas() -> None:
    server = McpPipeServer()

    # Notifications have no id and produce None (no reply frame)
    n1 = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
    n2 = json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled"})
    assert server.handle_line(n1) is None
    assert server.handle_line(n2) is None

    # Ping returns empty result
    ping_resp = server.handle_request({"jsonrpc": "2.0", "id": 42, "method": "ping"})
    assert ping_resp == {"jsonrpc": "2.0", "id": 42, "result": {}}

    # All 6 tools expose non-empty properties and zero _meta.ui
    list_resp = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert list_resp is not None
    tools = list_resp["result"]["tools"]
    assert [t["name"] for t in tools] == list(DEEP_MCP_TOOLS)
    for tool in tools:
        assert "_meta" not in tool
        props = tool["inputSchema"]["properties"]
        assert isinstance(props, dict) and len(props) >= 5

    res_resp = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
    assert res_resp == {"jsonrpc": "2.0", "id": 2, "result": {"resources": []}}


def test_iter_framed_lines_handles_large_split_utf8_and_oversized_frames() -> None:
    emoji = "\U0001f680"  # 4-byte UTF-8 rocket
    big_text = (emoji * 20_000) + ("x" * 100_000)
    frame_bytes = (json.dumps({"payload": big_text}, ensure_ascii=False) + "\n").encode("utf-8")
    assert len(frame_bytes) > 65536

    # Split at odd 4097-byte boundaries to break UTF-8 sequences across chunks
    chunks = [frame_bytes[i : i + 4097] for i in range(0, len(frame_bytes), 4097)]
    it = iter(chunks)
    lines = list(iter_framed_lines(lambda: next(it, b""), max_frame_bytes=MAX_FRAME_BYTES))
    assert len(lines) == 1
    text, err = lines[0]
    assert err is None and text is not None
    assert json.loads(text)["payload"] == big_text

    # Oversized frame followed by valid frame triggers -32600 then recovers
    bad = b"{" + (b"a" * 300) + b"}\n"
    good = b'{"ok": true}\n'
    stream = [bad[:150], bad[150:] + good]
    it2 = iter(stream)
    out2 = list(iter_framed_lines(lambda: next(it2, b""), max_frame_bytes=128))
    assert len(out2) == 2
    assert out2[0][1] is not None and out2[0][1]["error"]["code"] == -32600
    assert out2[1] == ('{"ok": true}', None)


def test_mcp_proxy_skips_readline_on_notifications_and_stays_under_70_lines() -> None:
    proxy_lines = Path(mcp_proxy.__file__).read_text(encoding="utf-8").splitlines()
    assert len(proxy_lines) <= 70

    server = McpPipeServer()

    class _StrictPipe:
        def __init__(self) -> None:
            self._responses: list[str] = []

        def write(self, data: str) -> int:
            for line in data.splitlines():
                if line.strip():
                    resp = server.handle_line(line)
                    if resp is not None:
                        self._responses.append(json.dumps(resp) + "\n")
            return len(data)

        def flush(self) -> None:
            pass

        def readline(self) -> str:
            if not self._responses:
                raise AssertionError("Proxy must not call readline() for notifications")
            return self._responses.pop(0)

        def close(self) -> None:
            pass

    stdin = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"})
        + "\n"
    )
    stdout = io.StringIO()
    rc = mcp_proxy.main([], stdin=stdin, stdout=stdout, pipe_opener=lambda _n: _StrictPipe())
    assert rc == 0
    assert json.loads(stdout.getvalue().strip()) == {"jsonrpc": "2.0", "id": 7, "result": {}}


def test_win32_named_pipe_concurrent_clients_sddl_and_large_payload() -> None:
    pipe_name = rf"\\.\pipe\pentagem_mcp_test_{os.getpid()}"
    server = McpPipeServer()
    if sys.platform != "win32":
        with pytest.raises(RuntimeError, match="Windows"):
            serve_mcp_pipe(pipe_name=pipe_name, max_instances=8, server=server, max_sessions=1)
        return
    server_rc: list[int] = []

    def _run_srv() -> None:
        rc = serve_mcp_pipe(pipe_name=pipe_name, max_instances=8, server=server, max_sessions=2)
        server_rc.append(rc)

    t_srv = threading.Thread(target=_run_srv, daemon=True)
    t_srv.start()

    c1 = open_windows_named_pipe(pipe_name, max_attempts=12, initial_backoff_ms=25)
    try:
        # Client 1 sends notification (no response) and stays open while Client 2 connects!
        c1.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        c1.flush()

        c2 = open_windows_named_pipe(pipe_name, max_attempts=12, initial_backoff_ms=25)
        try:
            # Client 2 sends >70 KiB valid JSON-RPC ping/tools/call while Client 1 is still open
            c2.write(json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}) + "\n")
            c2.flush()
            r2_ping = json.loads(c2.readline())
            assert r2_ping == {"jsonrpc": "2.0", "id": 10, "result": {}}

            large_prompt = "z" * 72_000
            c2.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/call",
                        "params": {"name": "pentagem_control", "arguments": {"big": large_prompt}},
                    }
                )
                + "\n"
            )
            c2.flush()
            r2_big = json.loads(c2.readline())
            body = json.loads(r2_big["result"]["content"][0]["text"])
            assert body["arguments"]["big"] == large_prompt
        finally:
            c2.close()

        # Now Client 1 verifies it still responds cleanly after Client 2 finishes
        c1.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n")
        c1.flush()
        r1 = json.loads(c1.readline())
        assert [t["name"] for t in r1["result"]["tools"]] == list(DEEP_MCP_TOOLS)
    finally:
        c1.close()

    t_srv.join(timeout=5.0)
    assert not t_srv.is_alive()
    assert server_rc == [0]


def test_phase_b1_lazy_notebook_rest_adapter_and_mcp_dispatch(tmp_path: Path) -> None:
    seen_headers: list[tuple[str, str, dict[str, str]]] = []
    seen_bodies: list[tuple[str, str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append((request.method, str(request.url), dict(request.headers)))
        body_obj = json.loads(request.content.decode("utf-8")) if request.content else None
        seen_bodies.append((request.method, str(request.url), body_obj))
        url = str(request.url)
        if request.method == "POST" and url.endswith("/notebooks"):
            return httpx.Response(
                200,
                json={"name": "notebooks/nb-42", "displayName": body_obj["displayName"]},
            )
        if request.method == "GET" and url.endswith("/notebooks?pageSize=10"):
            return httpx.Response(
                200,
                json={"notebooks": [{"name": "notebooks/nb-42", "displayName": "Spec NB"}]},
            )
        if request.method == "GET" and url.endswith("/notebooks/missing"):
            return httpx.Response(404, json={"error": "not found"})
        if request.method == "GET" and url.endswith("/notebooks/nb-42"):
            return httpx.Response(
                200,
                json={"name": "notebooks/nb-42", "displayName": "Spec NB"},
            )
        if request.method == "GET" and url.endswith("/notebooks/nb-42/sources"):
            return httpx.Response(
                200,
                json={"sources": [{"name": "notebooks/nb-42/sources/s1", "state": "ACTIVE"}]},
            )
        if request.method == "PATCH" and "/notebooks/nb-42" in url:
            return httpx.Response(
                200,
                json={"name": "notebooks/nb-42", "displayName": body_obj["displayName"]},
            )
        if request.method == "POST" and url.endswith("/notebooks/nb-42/sources"):
            return httpx.Response(
                200,
                json={"name": "notebooks/nb-42/sources/s1", "state": "ACTIVE"},
            )
        if request.method == "GET" and url.endswith("/sources/s1"):
            return httpx.Response(200, json={"state": "STATE_ACTIVE"})
        if request.method == "DELETE" and url.endswith("/notebooks/nb-501"):
            return httpx.Response(501, json={"error": "unimplemented"})
        if request.method == "DELETE":
            return httpx.Response(200, json={})
        return httpx.Response(400, json={"unexpected": url})

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    ws, state_dir, dpapi, clock, hmac_key, server = _setup_workspace_and_server(
        tmp_path,
        oauth_client_id="cid-rest-1",
        http_client=client,
    )
    _seed_dpapi_oauth_token(state_dir, dpapi, clock, quota_project="proj-nb")
    now_ms = int(clock.now_utc().timestamp() * 1000)

    # End-to-end attested bridge_notebook_sync call via McpPipeServer -> HttpxNotebookRestAdapter
    ctx = sign_trusted_context(hmac_key, "c1", "nb-call-1", str(ws), now_ms).__dict__
    resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "bridge_notebook_sync",
                "arguments": {
                    "action": "create_notebook",
                    "title": "Spec NB",
                    "workspace_root": str(ws),
                    "_trusted_ctx": ctx,
                },
            },
        }
    )
    assert resp is not None and resp["result"]["isError"] is False
    body = json.loads(resp["result"]["content"][0]["text"])
    assert body["status"] == "ok"
    assert body["metadata"]["notebook_id"] == "nb-42"
    assert body["zero_paid_api_cost"] is True
    assert seen_bodies[0][2] == {"displayName": "Spec NB"}
    assert seen_headers[0][2]["authorization"] == "Bearer ya29.live-test-access"
    assert seen_headers[0][2]["x-goog-user-project"] == "proj-nb"

    # Direct adapter method coverage (get 404->None, list, update, add_sources, status, delete)
    from pentagem.adapters_rest import build_lazy_oauth_manager

    lazy = build_lazy_oauth_manager(
        state_dir, secret_store=dpapi, clock=clock, client_id="cid-rest-1", http_client=client
    )
    assert lazy is not None
    adapter = HttpxNotebookRestAdapter(lazy[0], client=client)
    assert adapter.get_notebook("missing") is None
    nb_got = adapter.get_notebook("notebooks/nb-42")
    assert nb_got is not None and nb_got["title"] == "Spec NB"
    assert nb_got["sources"][0]["source_id"] == "s1"
    listed = adapter.list_notebooks(page_size=10)
    assert listed[0]["notebook_id"] == "nb-42"
    assert listed[0]["title"] == "Spec NB"
    assert adapter.update_notebook("nb-42", "Renamed")["title"] == "Renamed"
    added = adapter.add_sources("nb-42", [{"type": "inline", "title": "a.md", "body": "hi"}])
    assert added[0]["state"] == "ACTIVE" and added[0]["source_id"] == "s1"
    assert adapter.get_source_status("nb-42", "notebooks/nb-42/sources/s1") == "STATE_ACTIVE"
    assert adapter.delete_notebook("nb-501") is False
    assert adapter.delete_notebook("nb-42") is True


def test_phase_b1_colab_rest_zero_oauth_and_conditional_orphan_reap(tmp_path: Path) -> None:
    requests_log: list[tuple[str, str, dict[str, str]]] = []
    colab_bodies: list[tuple[str, str, Any]] = []

    def _colab_handler(request: httpx.Request) -> httpx.Response:
        requests_log.append((request.method, str(request.url), dict(request.headers)))
        body_obj = (
            json.loads(request.content.decode("utf-8"))
            if request.content and request.content.lstrip().startswith(b"{")
            else None
        )
        colab_bodies.append((request.method, str(request.url), body_obj))
        url = str(request.url)
        if request.method == "POST" and "/v1beta/runtimes" in url and ":execute" not in url:
            return httpx.Response(200, json={"name": "operations/op-1", "done": False})
        if request.method == "GET" and url.endswith("/operations/op-1"):
            return httpx.Response(
                200,
                json={
                    "name": "operations/op-1",
                    "done": True,
                    "response": {
                        "name": "runtimes/rt-99",
                        "connectionInfo": {
                            "url": "https://proxy.example.invalid",
                            "token": "ptok-1",
                        },
                    },
                },
            )
        if request.method == "GET" and url.endswith("/v1beta/runtimes/rt-99"):
            return httpx.Response(
                200,
                json={
                    "name": "runtimes/rt-99",
                    "connectionInfo": {
                        "url": "https://proxy.example.invalid",
                        "token": "ptok-refreshed",
                    },
                },
            )
        if request.method == "POST" and url.endswith(":refreshProxyToken"):
            return httpx.Response(200, json={"proxy_token": "ptok-2"})
        if request.method == "POST" and url.endswith(":execute"):
            return httpx.Response(200, json={"checkpoint_sha256": "deadbeef", "output": "ok"})
        if request.method == "DELETE" and "/runtimes/" in url:
            return httpx.Response(200, json={})
        if request.method == "PUT" and "/chunks/" in url:
            return httpx.Response(200, json={})
        if request.method == "HEAD" and "/blobs/" in url:
            return httpx.Response(200, headers={"Content-Length": "5"})
        if request.method == "GET" and "/blobs/" in url:
            return httpx.Response(200, content=b"hello")
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(_colab_handler))

    # 1. Clean start with 0 ACTIVE leases triggers ZERO HTTP calls
    _ws1, _state1, _dpapi1, _clk1, _hk1, _srv1 = _setup_workspace_and_server(
        tmp_path / "clean",
        oauth_client_id="cid-colab",
        http_client=client,
    )
    assert requests_log == []

    # 2. Dirty WAL with 1 ACTIVE lease triggers conditional reap_orphaned_leases() on startup
    dirty_root = tmp_path / "dirty"
    clock = _FakeClock()
    dpapi = DpapiSecretStore(backend=_FakeDpapiBackend())
    state_dir = dirty_root / "state"
    state_dir.mkdir(parents=True)
    _seed_dpapi_oauth_token(state_dir, dpapi, clock, quota_project="proj-colab")
    wal = WalSagaStore(state_dir / "pentagem_wal.db", clock=clock)
    with wal._connect() as conn:  # noqa: SLF001
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS colab_gpu_leases (
                job_id TEXT PRIMARY KEY,
                runtime_id TEXT NOT NULL,
                tier TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO colab_gpu_leases VALUES ('j-orphan', 'rt-orphan', 'H100', 'ACTIVE', 't0')"
        )
        conn.commit()

    build_default_mcp_server(
        state_dir=state_dir,
        secret_store=dpapi,
        clock=clock,
        oauth_client_id="cid-colab",
        http_client=client,
    )
    assert any(
        m == "DELETE"
        and u.endswith("/runtimes/rt-orphan")
        and h["x-goog-user-project"] == "proj-colab"
        for m, u, h in requests_log
    )

    # 3. Real runtimeSpec LRO + refresh via GET + zero-OAuth execute/stream enforcement
    api = HttpxColabApiAdapter(client=client, poll_interval_s=0.01)
    rt = api.create_runtime(tier="CPU", user_project="proj-colab", access_token="ya29.tok")
    assert rt["runtime_id"] == "rt-99"
    assert rt["proxy_url"] == "https://proxy.example.invalid"
    assert colab_bodies[-2][2] == {
        "runtimeSpec": {"variant": "VARIANT_CPU", "accelerator": "NONE", "shape": "SHAPE_STANDARD"}
    }
    assert (
        api.refresh_proxy_token(
            runtime_id="rt-99", user_project="proj-colab", access_token="ya29.tok"
        )
        == "ptok-refreshed"
    )
    api.delete_runtime(runtime_id="rt-99", user_project="proj-colab", access_token="ya29.tok")

    res = api.execute_command(runtime_id="rt-99", script_or_notebook="print(1)", proxy_token="pt-1")
    assert res["output"] == "ok"
    exec_hdrs = requests_log[-1][2]
    assert "authorization" not in exec_hdrs
    assert exec_hdrs["x-colab-runtime-proxy-token"] == "pt-1"

    proxy_adapter = HttpxColabProxyStreamAdapter(client=client)
    with pytest.raises(ZeroOAuthViolationError):
        proxy_adapter.upload_chunk(
            proxy_url="https://proxy.example.invalid",
            headers={"Authorization": "Bearer leak", "X-Colab-Runtime-Proxy-Token": "pt"},
            blob_key="k1",
            chunk_index=0,
            data=b"abc",
        )
    proxy_adapter.upload_chunk(
        proxy_url="https://proxy.example.invalid",
        headers={"X-Colab-Runtime-Proxy-Token": "pt"},
        blob_key="k1",
        chunk_index=0,
        data=b"hello",
    )
    assert proxy_adapter.get_blob_size(
        proxy_url="https://proxy.example.invalid",
        headers={"X-Colab-Runtime-Proxy-Token": "pt"},
        blob_key="k1",
    ) == 5
    assert proxy_adapter.download_chunk(
        proxy_url="https://proxy.example.invalid",
        headers={"X-Colab-Runtime-Proxy-Token": "pt"},
        blob_key="k1",
        offset=0,
        length=5,
    ) == b"hello"
