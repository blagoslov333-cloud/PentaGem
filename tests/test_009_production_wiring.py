"""Behavior-driven tests for full production CLI, MCP pipe, hooks, and attestation wiring."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from pentagem.airgap import AirgapPolicyLoader
from pentagem.asset_cache import AssetCacheService
from pentagem.attestation import AttestationError, ContextAttestationVerifier, sign_trusted_context
from pentagem.cas import NvmeCasStore, TtlClass
from pentagem.control_service import ControlService
from pentagem.dpapi import DpapiSecretStore
from pentagem.gemini_app_bridge import GeminiAppBridgeService
from pentagem.nightly_runner import NightlyRunner
from pentagem.nightly_ticket import NightlyTicketManager
from pentagem.notebook_studio import NotebookStudioService
from pentagem.notebook_sync import NotebookSyncService
from pentagem.oauth import REQUIRED_GOOGLE_SCOPES


class _FakeClock:
    def __init__(self, now: datetime | None = None) -> None:
        self._now = now or datetime(2026, 12, 10, 8, 0, tzinfo=UTC)

    def now_utc(self) -> datetime:
        return self._now


class _FakeDpapiBackend:
    def __init__(self, key: bytes = b"test-dpapi-master") -> None:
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


class _FakeOAuthHttp:
    def post_form(
        self,
        url: str,
        data: Mapping[str, str],
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, Mapping[str, object]]:
        _ = (url, data, headers)
        return 200, {
            "access_token": "ya29.test-access",
            "refresh_token": "1//test-refresh",
            "expires_in": 3600,
            "scope": " ".join(REQUIRED_GOOGLE_SCOPES),
        }


class _FakeLauncher:
    def __init__(self) -> None:
        self.launched: list[tuple[str, list[str]]] = []

    def launch(self, executable: str | Path, args: Sequence[str]) -> int:
        self.launched.append((str(executable), list(args)))
        return 4321


def _make_verifier(
    tmp_path: Path,
    *,
    sensitivity: str = "PUBLIC",
) -> tuple[ContextAttestationVerifier, bytes, _FakeClock]:
    clock = _FakeClock()
    dpapi = DpapiSecretStore(backend=_FakeDpapiBackend())
    airgap = AirgapPolicyLoader(secret_store=dpapi, clock=clock)
    (tmp_path / ".pentagem.toml").write_text(
        f'project_slug = "demo"\nsensitivity = "{sensitivity}"\n'
        'default_ttl_class = "WORKING_BUS_30D"\n',
        encoding="utf-8",
    )
    hmac_key = b"k" * 32
    verifier = ContextAttestationVerifier(hmac_key=hmac_key, airgap_loader=airgap, clock=clock)
    return verifier, hmac_key, clock


def test_bridge_and_control_services_enforce_real_attestation_verifier(tmp_path: Path) -> None:
    verifier, hmac_key, clock = _make_verifier(tmp_path, sensitivity="PUBLIC")
    now_ms = int(clock.now_utc().timestamp() * 1000)

    class _RestPort:
        def create_notebook(self, title: str) -> dict[str, object]:
            return {"notebook_id": "nb-1", "title": title}

        def get_notebook(self, notebook_id: str) -> dict[str, object] | None:
            return {"notebook_id": notebook_id, "sources": []}

        def list_notebooks(self, page_size: int = 50) -> list[dict[str, object]]:
            return []

        def update_notebook(self, notebook_id: str, title: str) -> dict[str, object]:
            return {"notebook_id": notebook_id, "title": title}

        def delete_notebook(self, notebook_id: str) -> None:
            pass

        def add_source(self, notebook_id: str, payload: dict[str, object]) -> dict[str, object]:
            return {"source_id": "s1", "state": "ACTIVE"}

        def get_source_state(self, notebook_id: str, source_id: str) -> str:
            return "ACTIVE"

        def create_note(self, notebook_id: str, title: str, body: str) -> dict[str, object]:
            return {"note_id": "n1"}

    class _StudioPort:
        def generate_and_extract(
            self,
            notebook_id: str,
            artifact_kind: str,
            custom_prompt: str | None,
        ) -> dict[str, object]:
            _ = (notebook_id, artifact_kind, custom_prompt)
            return {"content": b"audio-bytes", "ext": "mp3", "tier": "download_demuxer"}

    class _GeminiPort:
        def invoke(self, tool: str, prompt: str, **kwargs: object) -> dict[str, object]:
            _ = (tool, prompt, kwargs)
            return {"content": b"gemini-out", "ext": "md", "model_badge": "Pro"}

    ctrl = ControlService(attestation=verifier)
    sync = NotebookSyncService(_RestPort(), attestation=verifier)
    studio = NotebookStudioService(_StudioPort(), attestation=verifier)
    gemini = GeminiAppBridgeService(_GeminiPort(), attestation=verifier)

    # Valid non-replayed contexts pass through verify_and_authorize
    ctx1 = sign_trusted_context(hmac_key, "c1", "call-1", str(tmp_path), now_ms).__dict__
    res1 = ctrl.handle(
        "approve_gate",
        slug="s1",
        gate="grill_1",
        approved=True,
        workspace_root=tmp_path,
        trusted_ctx=ctx1,
    )
    assert res1.status == "ok"

    ctx2 = sign_trusted_context(hmac_key, "c1", "call-2", str(tmp_path), now_ms).__dict__
    res2 = sync.handle(
        action="create_notebook", title="Demo", workspace_root=tmp_path, trusted_ctx=ctx2
    )
    assert res2.status == "ok"

    ctx3 = sign_trusted_context(hmac_key, "c1", "call-3", str(tmp_path), now_ms).__dict__
    res3 = studio.handle("nb-1", "audio_overview", workspace_root=tmp_path, trusted_ctx=ctx3)
    assert res3.status == "ok"

    ctx4 = sign_trusted_context(hmac_key, "c1", "call-4", str(tmp_path), now_ms).__dict__
    res4 = gemini.handle("search_google", "hello", workspace_root=tmp_path, trusted_ctx=ctx4)
    assert res4.status == "ok"

    # Tampered signature fails closed with AttestationError
    bad_ctx = dict(ctx4, hmac_sha256="0" * 64)
    with pytest.raises(AttestationError, match="ATTESTATION_FAILED"):
        ctrl.handle(
            "approve_gate",
            slug="s1",
            gate="grill_1",
            approved=True,
            workspace_root=tmp_path,
            trusted_ctx=bad_ctx,
        )


def test_hooks_json_declares_all_3_hooks_and_entrypoints_work(tmp_path: Path) -> None:
    from pentagem import hooks

    repo_root = Path(__file__).resolve().parents[1]
    hooks_cfg = json.loads((repo_root / "plugin" / "hooks.json").read_text(encoding="utf-8"))
    section = hooks_cfg["pentagem"]
    assert section["enabled"] is True
    assert section["SessionStart"][0]["type"] == "command"
    assert "--event session_start" in section["SessionStart"][0]["command"]
    assert section["PreInvocation"][0]["type"] == "command"
    assert "--event pre_invocation" in section["PreInvocation"][0]["command"]
    assert section["PreToolUse"][0]["hooks"][0]["type"] == "command"
    assert "--event pre_tool_use" in section["PreToolUse"][0]["hooks"][0]["command"]

    dpapi = DpapiSecretStore(backend=_FakeDpapiBackend())
    key_path = tmp_path / "attestation_hmac.dpapi"
    k1 = hooks.load_or_create_host_hmac_key(key_path=key_path, secret_store=dpapi)
    k2 = hooks.load_or_create_host_hmac_key(key_path=key_path, secret_store=dpapi)
    assert len(k1) == 32
    assert k1 == k2

    dispatcher = hooks.HookDispatcher(hmac_key=k1, clock=_FakeClock())
    sess = hooks.session_start({"conversationId": "conv-1"}, dispatcher=dispatcher)
    assert sess == {}
    pre_ok = hooks.pre_invocation({"invocationNum": 0}, dispatcher=dispatcher)
    assert pre_ok == {"terminationBehavior": ""}
    pre_inv = hooks.pre_invocation({"continuationCount": 13}, dispatcher=dispatcher)
    assert pre_inv["terminationBehavior"] == "terminate"
    assert "reason" not in pre_inv
    assert "12" in pre_inv["injectSteps"][0]["errorMessage"]["userMessage"]
    out = hooks.pre_tool_use(
        {
            "toolName": "bridge_asset_lookup",
            "conversationId": "conv-1",
            "toolCallId": "tc-1",
            "cwd": str(tmp_path),
            "Arguments": {"tool": "search_google"},
        },
        dispatcher=dispatcher,
    )
    assert out["decision"] == "allow"
    assert "_trusted_ctx" in out["overwrite"]["Arguments"]

    ctrl_out = hooks.pre_tool_use(
        {
            "toolName": "pentagem_control",
            "conversationId": "conv-1",
            "toolCallId": "tc-2",
            "cwd": str(tmp_path),
            "Arguments": {"action": "quota_status"},
        },
        dispatcher=dispatcher,
    )
    assert ctrl_out["decision"] == "allow"
    assert "_trusted_ctx" in ctrl_out["overwrite"]["Arguments"]

    other_mcp = hooks.pre_tool_use(
        {
            "toolName": "call_mcp_tool",
            "conversationId": "conv-1",
            "toolCallId": "tc-3",
            "cwd": str(tmp_path),
            "Arguments": {
                "ServerName": "quadgate_quadgate-kernel",
                "ToolName": "pvq_check_invariants",
                "Arguments": {"check_spec_audit": True},
            },
        },
        dispatcher=dispatcher,
    )
    assert other_mcp == {"decision": "allow"}

    cli_in = io.StringIO(
        json.dumps(
            {
                "toolName": "bridge_asset_lookup",
                "conversationId": "conv-1",
                "toolCallId": "tc-4",
                "cwd": str(tmp_path),
                "Arguments": {"request_hash": "h1"},
            }
        )
    )
    cli_out = io.StringIO()
    assert (
        hooks.main(
            ["--event", "pre_tool_use"],
            stdin=cli_in,
            stdout=cli_out,
            dispatcher=dispatcher,
        )
        == 0
    )
    parsed_cli = json.loads(cli_out.getvalue())
    assert "_trusted_ctx" in parsed_cli["overwrite"]["Arguments"]

    proc = subprocess.run(
        [sys.executable, "-m", "pentagem.hooks", "--event", "pre_invocation"],
        input='{"continuationCount": 13}',
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(proc.stdout)["terminationBehavior"] == "terminate"

    proc_ok = subprocess.run(
        [sys.executable, "-m", "pentagem.hooks", "--event", "pre_invocation"],
        input='{"invocationNum": 0}',
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(proc_ok.stdout) == {"terminationBehavior": ""}

    proc_sess = subprocess.run(
        [sys.executable, "-m", "pentagem.hooks", "--event", "session_start"],
        input='{"conversationId": "conv-1"}',
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(proc_sess.stdout) == {}


def test_nightly_runner_supports_pure_yaml_queue(tmp_path: Path) -> None:
    clock = _FakeClock()
    dpapi = DpapiSecretStore(backend=_FakeDpapiBackend())
    tm = NightlyTicketManager(dpapi_store=dpapi, clock=clock)
    queue_path = tmp_path / "nightly_queue.yaml"
    queue_path.write_text(
        "max_jobs: 3\nexpires_at: '2026-12-31T23:59:59+00:00'\n"
        "jobs:\n  - id: y1\n    macro: yaml_macro\n    cu: 2\n",
        encoding="utf-8",
    )
    tm.sign_queue(queue_path)
    runner = NightlyRunner(command_center_dir=tmp_path / "cc", ticket_manager=tm)
    report = runner.run_signed_queue(queue_path, now_utc=clock.now_utc())
    assert report.executed_count == 1
    assert "yaml_macro" in report.briefing_path.read_text(encoding="utf-8")


def test_default_mcp_server_dispatches_cache_control_and_fails_closed_on_unconfigured_live(
    tmp_path: Path,
) -> None:
    from pentagem import hooks
    from pentagem.mcp_pipe import build_default_mcp_server

    clock = _FakeClock()
    now_ms = int(clock.now_utc().timestamp() * 1000)
    dpapi = DpapiSecretStore(backend=_FakeDpapiBackend())
    (tmp_path / ".pentagem.toml").write_text(
        'project_slug = "demo"\nsensitivity = "PUBLIC"\ndefault_ttl_class = "WORKING_BUS_30D"\n',
        encoding="utf-8",
    )
    state_dir = tmp_path / "state"
    hmac_key = hooks.load_or_create_host_hmac_key(
        key_path=state_dir / "attestation_hmac.dpapi",
        secret_store=dpapi,
    )
    cas = NvmeCasStore(state_dir / "cas", clock=clock)
    cache = AssetCacheService(cas, clock=clock)
    req_hash = AssetCacheService.compute_request_hash("gemini_app", {"prompt": "hi"})
    rec = cas.put_blob(b"cached-art", TtlClass.WORKING_BUS_30D)
    cache.record_asset(tmp_path, req_hash, "create_image", rec, "img.png")

    server = build_default_mcp_server(state_dir=state_dir, secret_store=dpapi, clock=clock)

    ctx1 = sign_trusted_context(hmac_key, "conv-1", "mcp-call-1", str(tmp_path), now_ms).__dict__
    lookup_resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "bridge_asset_lookup",
                "arguments": {
                    "request_hash": req_hash,
                    "workspace_root": str(tmp_path),
                    "_trusted_ctx": ctx1,
                },
            },
        }
    )
    assert lookup_resp is not None
    assert lookup_resp["result"]["isError"] is False
    lookup_body = json.loads(lookup_resp["result"]["content"][0]["text"])
    assert lookup_body["status"] == "CACHE_HIT"
    assert lookup_body["zero_paid_api_cost"] is True

    ctx2 = sign_trusted_context(hmac_key, "conv-1", "mcp-call-2", str(tmp_path), now_ms).__dict__
    ctrl_resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "pentagem_control",
                "arguments": {
                    "action": "quota_status",
                    "workspace_root": str(tmp_path),
                    "_trusted_ctx": ctx2,
                },
            },
        }
    )
    assert ctrl_resp is not None
    ctrl_body = json.loads(ctrl_resp["result"]["content"][0]["text"])
    assert ctrl_body["status"] == "ok"
    assert ctrl_body["model_calls"] == 0
    assert "quarantined" in ctrl_body["metadata"]

    ctx3 = sign_trusted_context(hmac_key, "conv-1", "mcp-call-3", str(tmp_path), now_ms).__dict__
    live_resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "bridge_gemini_app",
                "arguments": {
                    "tool": "search_google",
                    "prompt": "hi",
                    "workspace_root": str(tmp_path),
                    "_trusted_ctx": ctx3,
                },
            },
        }
    )
    assert live_resp is not None
    live_body = json.loads(live_resp["result"]["content"][0]["text"])
    assert live_body["status"] == "ERROR"
    assert live_body["error_code"] == "AUTH_REQUIRED"
    assert live_body["zero_paid_api_cost"] is True


def test_cli_real_wiring_for_auth_daemon_quota_airgap_nightly_cutover(tmp_path: Path) -> None:
    from pentagem import cli

    clock = _FakeClock()
    dpapi = DpapiSecretStore(backend=_FakeDpapiBackend())
    oauth_http = _FakeOAuthHttp()
    launcher = _FakeLauncher()
    state_dir = tmp_path / "state"
    token_path = state_dir / "oauth_token.dpapi"

    # 1. auth google (authorize URL)
    out1 = io.StringIO()
    rc1 = cli.main(
        ["auth", "google", "--client-id", "cid-1", "--token-path", str(token_path)],
        stdout=out1,
        secret_store=dpapi,
        oauth_http=oauth_http,
        clock=clock,
    )
    assert rc1 == 0
    d1 = json.loads(out1.getvalue())
    assert "authorize_url" in d1 and "code_verifier" in d1

    # 2. auth google (exchange code)
    out2 = io.StringIO()
    rc2 = cli.main(
        [
            "auth",
            "google",
            "--client-id",
            "cid-1",
            "--quota-project",
            "proj-123",
            "--code",
            "auth-code-1",
            "--code-verifier",
            d1["code_verifier"],
            "--token-path",
            str(token_path),
        ],
        stdout=out2,
        secret_store=dpapi,
        oauth_http=oauth_http,
        clock=clock,
    )
    assert rc2 == 0
    d2 = json.loads(out2.getvalue())
    assert d2["status"] == "sealed"
    assert d2["quota_project"] == "proj-123"
    assert token_path.exists()
    assert b"ya29." not in token_path.read_bytes()

    # 3. auth chrome
    out3 = io.StringIO()
    rc3 = cli.main(
        ["auth", "chrome", "--profile-dir", str(tmp_path / "chrome-prof")],
        stdout=out3,
        browser_launcher=launcher,
    )
    assert rc3 == 0
    d3 = json.loads(out3.getvalue())
    assert d3["pid"] == 4321
    assert not any(a.startswith("--remote-debugging-") for a in launcher.launched[0][1])

    # 4. quota status + reset
    quota_db = state_dir / "quota.db"
    out4 = io.StringIO()
    rc4 = cli.main(
        [
            "quota",
            "status",
            "--db-path",
            str(quota_db),
            "--live-cu-balance",
            "1000",
            "--days-left",
            "10",
        ],
        stdout=out4,
        clock=clock,
    )
    assert rc4 == 0
    d4 = json.loads(out4.getvalue())
    assert d4["envelope"]["available_cu"] == 700.0
    assert d4["quarantined"] is False

    out4b = io.StringIO()
    rc4b = cli.main(
        ["quota", "reset", "--db-path", str(quota_db), "--reason", "manual"],
        stdout=out4b,
        clock=clock,
    )
    assert rc4b == 0
    assert json.loads(out4b.getvalue())["status"] == "reset"

    # 5. airgap sign + verify
    ws = tmp_path / "proj"
    ws.mkdir()
    (ws / ".pentagem.toml").write_text(
        'project_slug = "p1"\nsensitivity = "CLIENT_CONFIDENTIAL"\n'
        'default_ttl_class = "WORKING_BUS_30D"\n',
        encoding="utf-8",
    )
    out5 = io.StringIO()
    rc5 = cli.main(
        ["airgap", "verify", "--workspace-root", str(ws), "--surface", "colab"],
        stdout=out5,
        secret_store=dpapi,
        clock=clock,
    )
    assert rc5 == 2
    assert json.loads(out5.getvalue())["allowed"] is False

    out5b = io.StringIO()
    rc5b = cli.main(
        [
            "airgap",
            "sign",
            "--workspace-root",
            str(ws),
            "--allow-zero-oauth-colab",
            "--expires-hours",
            "24",
        ],
        stdout=out5b,
        secret_store=dpapi,
        clock=clock,
    )
    assert rc5b == 0
    assert "dpapi_signature_b64" in json.loads(out5b.getvalue())

    # 6. nightly sign + run
    qpath = tmp_path / "nightly_queue.yaml"
    qpath.write_text(
        "max_jobs: 2\nexpires_at: '2026-12-31T23:59:59+00:00'\n"
        "jobs:\n  - id: n1\n    macro: sync_sb\n    cu: 1\n",
        encoding="utf-8",
    )
    out6 = io.StringIO()
    rc6 = cli.main(
        ["nightly", "sign", "--queue-path", str(qpath)],
        stdout=out6,
        secret_store=dpapi,
        clock=clock,
    )
    assert rc6 == 0
    assert Path(json.loads(out6.getvalue())["sig_path"]).exists()

    out6b = io.StringIO()
    rc6b = cli.main(
        [
            "nightly",
            "run",
            "--queue-path",
            str(qpath),
            "--command-center-dir",
            str(tmp_path / "cc"),
        ],
        stdout=out6b,
        secret_store=dpapi,
        clock=clock,
    )
    assert rc6b == 0
    assert json.loads(out6b.getvalue())["executed_count"] == 1

    # 7. daemon status + cutover --verify
    out7 = io.StringIO()
    rc7 = cli.main(
        ["daemon", "status", "--state-dir", str(state_dir)],
        stdout=out7,
    )
    assert rc7 == 0
    d7 = json.loads(out7.getvalue())
    assert d7["running"] is False
    assert d7["active_gpu_leases"] == 0

    out8 = io.StringIO()
    rc8 = cli.main(["cutover", "--verify"], stdout=out8)
    assert rc8 == 0
    d8 = json.loads(out8.getvalue())
    assert d8["ready"] is True
    assert d8["token_audit"]["within_budget"] is True


def test_oauth_desktop_client_secret_and_credentials_file_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta

    from pentagem import cli
    from pentagem.oauth import GooglePkceAuthManager

    monkeypatch.delenv("PENTAGEM_OAUTH_CLIENT_ID", raising=False)

    class _SpyClock:
        def __init__(self) -> None:
            self.now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

        def now_utc(self) -> datetime:
            return self.now

    class _SpyOAuthHttp:
        def __init__(self) -> None:
            self.calls: list[dict[str, str]] = []

        def post_form(
            self,
            url: str,
            data: Mapping[str, str],
            headers: Mapping[str, str] | None = None,
        ) -> tuple[int, Mapping[str, object]]:
            _ = (url, headers)
            self.calls.append(dict(data))
            return 200, {
                "access_token": f"ya29.tok-{len(self.calls)}",
                "refresh_token": "1//ref-desk",
                "expires_in": 3600,
                "scope": " ".join(REQUIRED_GOOGLE_SCOPES),
            }

    clock = _SpyClock()
    dpapi = DpapiSecretStore(backend=_FakeDpapiBackend())
    spy_http = _SpyOAuthHttp()
    fake_json = tmp_path / "fake_client.json"
    fake_json.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "cid-desk",
                    "client_secret": "sec-desk-123",
                }
            }
        ),
        encoding="utf-8",
    )
    token_path = tmp_path / "oauth_token.dpapi"
    out = io.StringIO()
    stdin = io.StringIO("http://127.0.0.1:8765/callback?code=code-xyz&scope=all\n")

    rc = cli.main(
        [
            "auth",
            "google",
            "--credentials-file",
            str(fake_json),
            "--quota-project",
            "trigem-distillery-2026",
            "--interactive",
            "--manual",
            "--token-path",
            str(token_path),
        ],
        stdout=out,
        stdin=stdin,
        secret_store=dpapi,
        oauth_http=spy_http,
        clock=clock,
    )
    assert rc == 0
    stdout_text = out.getvalue()
    assert "sec-desk-123" not in stdout_text
    json_line = stdout_text.splitlines()[-1].split("Paste ?code= value: ", 1)[-1]
    res = json.loads(json_line)
    assert res["status"] == "sealed"
    assert res["quota_project"] == "trigem-distillery-2026"
    assert b"sec-desk-123" not in token_path.read_bytes()
    assert spy_http.calls[0]["client_id"] == "cid-desk"
    assert spy_http.calls[0]["client_secret"] == "sec-desk-123"
    assert spy_http.calls[0]["code"] == "code-xyz"

    # Advance past expiry and refresh using ONLY DPAPI-sealed record (no client_secret passed)
    clock.now = clock.now + timedelta(hours=2)
    mgr2 = GooglePkceAuthManager(
        client_id="cid-desk",
        http=spy_http,
        secret_store=dpapi,
        token_path=token_path,
        clock=clock,
    )
    hdrs = mgr2.get_access_token(REQUIRED_GOOGLE_SCOPES)
    assert hdrs.authorization == "Bearer ya29.tok-2"
    assert spy_http.calls[1]["grant_type"] == "refresh_token"
    assert spy_http.calls[1]["client_secret"] == "sec-desk-123"


def test_auth_google_reuse_existing_fills_secret_and_quota_project_without_leaking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pentagem import cli
    from pentagem.oauth import GooglePkceAuthManager

    monkeypatch.delenv("PENTAGEM_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("PENTAGEM_QUOTA_PROJECT", raising=False)

    class _SpyClock:
        def __init__(self) -> None:
            self.now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

        def now_utc(self) -> datetime:
            return self.now

    class _SpyOAuthHttp:
        def __init__(self) -> None:
            self.calls: list[dict[str, str]] = []

        def post_form(
            self,
            url: str,
            data: Mapping[str, str],
            headers: Mapping[str, str] | None = None,
        ) -> tuple[int, Mapping[str, object]]:
            _ = (url, headers)
            self.calls.append(dict(data))
            return 200, {
                "access_token": f"ya29.tok-{len(self.calls)}",
                "refresh_token": f"1//ref-{len(self.calls)}",
                "expires_in": 3600,
                "scope": " ".join(REQUIRED_GOOGLE_SCOPES),
            }

    clock = _SpyClock()
    dpapi = DpapiSecretStore(backend=_FakeDpapiBackend())
    spy_http = _SpyOAuthHttp()
    token_path = tmp_path / "oauth_token.dpapi"

    seed_mgr = GooglePkceAuthManager(
        client_id="cid-desk",
        http=spy_http,
        secret_store=dpapi,
        token_path=token_path,
        clock=clock,
        client_secret="sec-reused-999",
    )
    seed_mgr.exchange_code(
        code="seed-code",
        code_verifier="v" * 48,
        redirect_uri="http://127.0.0.1:8765/callback",
        quota_project="proj-reused-01",
    )

    out = io.StringIO()
    stdin = io.StringIO("http://127.0.0.1:8765/callback?code=fresh-code&scope=all\n")
    rc = cli.main(
        [
            "auth",
            "google",
            "--client-id",
            "cid-desk",
            "--interactive",
            "--manual",
            "--reuse-existing",
            "--token-path",
            str(token_path),
        ],
        stdout=out,
        stdin=stdin,
        secret_store=dpapi,
        oauth_http=spy_http,
        clock=clock,
    )
    assert rc == 0
    stdout_text = out.getvalue()
    assert "sec-reused-999" not in stdout_text
    json_line = stdout_text.splitlines()[-1].split("Paste ?code= value: ", 1)[-1]
    res = json.loads(json_line)
    assert res["status"] == "sealed"
    assert res["quota_project"] == "proj-reused-01"
    assert spy_http.calls[1]["client_secret"] == "sec-reused-999"
    assert spy_http.calls[1]["code"] == "fresh-code"
    assert b"sec-reused-999" not in token_path.read_bytes()


def test_pre_tool_use_antigravity_toolcall_wire_format_and_lazy_dpapi(tmp_path: Path) -> None:
    from pentagem import hooks

    verifier, hmac_key, clock = _make_verifier(tmp_path, sensitivity="PUBLIC")

    def _boom_loader() -> bytes:
        raise AssertionError("key_loader must not run unless signing a PentaGem call")

    lazy_noop = hooks.HookDispatcher(clock=clock, key_loader=_boom_loader)
    assert hooks.session_start({"conversationId": "c1"}, dispatcher=lazy_noop) == {}
    assert hooks.pre_invocation({"invocationNum": 0}, dispatcher=lazy_noop) == {
        "terminationBehavior": ""
    }
    assert (
        hooks.pre_tool_use(
            {
                "conversationId": "c1",
                "cwd": str(tmp_path),
                "toolCall": {"id": "tc-rf", "name": "read_file", "args": {"Path": "a.txt"}},
            },
            dispatcher=lazy_noop,
        )
        == {"decision": "allow"}
    )
    assert (
        hooks.pre_tool_use(
            {
                "conversationId": "c1",
                "cwd": str(tmp_path),
                "toolCall": {
                    "id": "tc-qg",
                    "name": "call_mcp_tool",
                    "args": {"ServerName": "quadgate_quadgate-kernel", "ToolName": "pvq_solve"},
                },
            },
            dispatcher=lazy_noop,
        )
        == {"decision": "allow"}
    )

    signed = hooks.HookDispatcher(clock=clock, key_loader=lambda: hmac_key)
    nested_call = hooks.pre_tool_use(
        {
            "conversationId": "c1",
            "workspacePaths": [str(tmp_path)],
            "toolCall": {
                "id": "tc-pg-1",
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "pentagem_pentagem",
                    "ToolName": "bridge_asset_lookup",
                    "Arguments": {"request_hash": "hash-1"},
                },
            },
        },
        dispatcher=signed,
    )
    assert nested_call["decision"] == "allow"
    over_args = nested_call["overwrite"]["Arguments"]
    assert "ServerName" not in over_args
    assert over_args["request_hash"] == "hash-1"
    verified = verifier.verify_and_authorize("bridge_asset_lookup", over_args)
    assert verified.args["request_hash"] == "hash-1"

    eager_call = hooks.pre_tool_use(
        {
            "conversationId": "c1",
            "cwd": str(tmp_path),
            "toolCall": {
                "id": "tc-pg-2",
                "name": "mcp_pentagem_pentagem_bridge_asset_lookup",
                "args": {"request_hash": "hash-2"},
            },
        },
        dispatcher=signed,
    )
    assert eager_call["decision"] == "allow"
    assert set(eager_call["overwrite"].keys()) == {"_trusted_ctx"}

    cas_deny = hooks.pre_tool_use(
        {
            "conversationId": "c1",
            "cwd": str(tmp_path),
            "toolCall": {
                "id": "tc-bad",
                "name": "run_command",
                "args": {"CommandLine": r"dir g:\_pentagem_cas_bus"},
            },
        },
        dispatcher=signed,
    )
    assert cas_deny["decision"] == "deny"


def test_connect_or_start_mcp_pipe_auto_spawns_on_winerror_2() -> None:
    from pentagem.mcp_pipe import PIPE_NAME, connect_or_start_mcp_pipe

    spawned: list[str] = []
    attempts = 0
    sentinel_pipe = object()

    def _flaky_opener(pipe_name: str, **_kwargs: object) -> object:
        nonlocal attempts
        assert pipe_name == PIPE_NAME
        attempts += 1
        if attempts == 1:
            raise OSError(f"Failed to connect to {pipe_name} (winerror=2)")
        return sentinel_pipe

    got = connect_or_start_mcp_pipe(
        PIPE_NAME,
        opener=_flaky_opener,
        daemon_spawner=lambda name: spawned.append(name) or 9999,
    )
    assert got is sentinel_pipe
    assert spawned == [PIPE_NAME]
    assert attempts == 2

    def _denied_opener(pipe_name: str, **_kwargs: object) -> object:
        raise OSError(f"Access denied on {pipe_name} (winerror=5)")

    spawned.clear()
    with pytest.raises(OSError, match="winerror=5"):
        connect_or_start_mcp_pipe(
            PIPE_NAME,
            opener=_denied_opener,
            daemon_spawner=lambda name: spawned.append(name) or 9999,
        )
    assert spawned == []
