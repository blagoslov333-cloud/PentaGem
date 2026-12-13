from __future__ import annotations

import io
import json
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from pentagem.nightly_ticket import NightlyTicketManager
from pentagem.wal_saga import JobState, WalSagaStore


def test_mcp_pipe_strictly_6_tools_zero_gui_and_dispatch() -> None:
    from pentagem.mcp_pipe import DEEP_MCP_TOOLS, McpPipeServer

    called: list[tuple[str, dict[str, Any]]] = []

    def fake_handler(name: str, args: dict[str, Any]) -> dict[str, Any]:
        called.append((name, args))
        return {"ok": True, "tool": name}

    server = McpPipeServer(tool_handlers={t: fake_handler for t in DEEP_MCP_TOOLS})

    tools_resp = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = tools_resp["result"]["tools"]
    assert [t["name"] for t in tools] == [
        "bridge_gemini_app",
        "bridge_notebook_studio",
        "bridge_notebook_sync",
        "bridge_asset_lookup",
        "bridge_colab_compute",
        "pentagem_control",
    ]
    for tool in tools:
        assert "_meta" not in tool or "ui" not in tool.get("_meta", {})

    res_resp = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
    assert res_resp["result"]["resources"] == []

    call_resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "pentagem_control", "arguments": {"action": "status"}},
        }
    )
    assert call_resp["result"]["isError"] is False
    assert called == [("pentagem_control", {"action": "status"})]


def test_mcp_pipe_rejects_oversized_frame() -> None:
    from pentagem.mcp_pipe import MAX_FRAME_BYTES, McpPipeServer

    server = McpPipeServer()
    oversized = "{" + ("a" * (MAX_FRAME_BYTES + 1)) + "}"
    resp = server.handle_line(oversized)
    assert resp["error"]["code"] == -32600


def test_mcp_proxy_is_thin_and_forwards_stdio_to_pipe() -> None:
    from pentagem import mcp_proxy
    from pentagem.mcp_pipe import McpPipeServer

    proxy_lines = Path(mcp_proxy.__file__).read_text(encoding="utf-8").splitlines()
    assert len(proxy_lines) <= 70

    server = McpPipeServer()

    class _FakePipe:
        def __init__(self) -> None:
            self._buf = ""

        def write(self, data: str) -> int:
            for line in data.splitlines():
                if line.strip():
                    resp = server.handle_line(line)
                    self._buf += json.dumps(resp) + "\n"
            return len(data)

        def flush(self) -> None:
            pass

        def readline(self) -> str:
            if not self._buf:
                return ""
            line, _, rest = self._buf.partition("\n")
            self._buf = rest
            return line + "\n"

        def close(self) -> None:
            pass

    stdin = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "resources/list"}) + "\n"
    )
    stdout = io.StringIO()
    rc = mcp_proxy.main(
        [],
        stdin=stdin,
        stdout=stdout,
        pipe_opener=lambda _name: _FakePipe(),
    )
    assert rc == 0
    out_obj = json.loads(stdout.getvalue().strip())
    assert out_obj["result"]["resources"] == []


def test_cli_wait_reactive_wakeup_completed_and_quarantined(tmp_path: Path) -> None:
    from pentagem import cli

    class _FakeClock:
        def now_utc(self) -> datetime:
            return datetime(2026, 12, 9, 2, 0, tzinfo=UTC)

    wal = WalSagaStore(tmp_path / "wal.db", clock=_FakeClock())
    wal.create_job("job-ok", "macro_a", "idem-1", str(tmp_path), {})

    def _complete_soon() -> None:
        wal.transition_job("job-ok", JobState.RUNNING)
        wal.transition_job("job-ok", JobState.COMPLETED)

    t = threading.Timer(0.05, _complete_soon)
    t.start()
    out = io.StringIO()
    rc = cli.main(
        ["wait", "--job-id", "job-ok", "--wal-path", str(tmp_path / "wal.db")],
        stdout=out,
    )
    t.join()
    assert rc == 0
    payload = json.loads(out.getvalue().strip())
    assert payload["state"] == "COMPLETED"

    wal.create_job("job-bad", "macro_b", "idem-2", str(tmp_path), {})
    wal.transition_job("job-bad", JobState.RUNNING)
    wal.transition_job("job-bad", JobState.QUARANTINED)
    out2 = io.StringIO()
    rc2 = cli.main(
        ["wait", "--job-id", "job-bad", "--wal-path", str(tmp_path / "wal.db")],
        stdout=out2,
    )
    assert rc2 != 0
    payload2 = json.loads(out2.getvalue().strip())
    assert payload2["state"] == "QUARANTINED"


def test_nightly_runner_fail_closed_and_morning_briefing(tmp_path: Path) -> None:
    from pentagem.dpapi import DpapiSecretStore
    from pentagem.nightly_runner import NightlyRunner
    from pentagem.nightly_ticket import NightlyTicketTamperError

    class _FakeClock:
        def now_utc(self) -> datetime:
            return datetime(2026, 12, 9, 2, 0, tzinfo=UTC)

    if sys.platform == "win32":
        dpapi = DpapiSecretStore()
    else:
        import hashlib
        import hmac

        class _InMemDpapiBackend:
            _key = b"ci-posix-dpapi-key"

            def protect(self, plaintext: bytes, entropy: bytes) -> bytes:
                stream = hashlib.sha256(self._key + entropy).digest()
                masked = bytes(b ^ stream[i % len(stream)] for i, b in enumerate(plaintext))
                mac = hmac.new(self._key, entropy + b":" + masked, hashlib.sha256).digest()
                return mac + masked

            def unprotect(self, ciphertext: bytes, entropy: bytes) -> bytes:
                mac, masked = ciphertext[:32], ciphertext[32:]
                expected = hmac.new(self._key, entropy + b":" + masked, hashlib.sha256).digest()
                if not hmac.compare_digest(mac, expected):
                    raise ValueError("MAC mismatch")
                stream = hashlib.sha256(self._key + entropy).digest()
                return bytes(b ^ stream[i % len(stream)] for i, b in enumerate(masked))

        dpapi = DpapiSecretStore(backend=_InMemDpapiBackend())
    mgr = NightlyTicketManager(dpapi_store=dpapi, clock=_FakeClock())

    queue_path = tmp_path / "nightly_queue.json"
    queue_path.write_text(
        json.dumps(
            {
                "max_jobs": 5,
                "expires_at": "2026-12-10T00:00:00Z",
                "jobs": [{"id": "j1", "macro": "sync_drive", "cu": 2}],
            }
        ),
        encoding="utf-8",
    )

    runner = NightlyRunner(
        command_center_dir=tmp_path / "00_Command_Center",
        ticket_manager=mgr,
    )
    with pytest.raises(NightlyTicketTamperError):
        runner.run_signed_queue(queue_path)

    mgr.sign_queue(queue_path)
    report = runner.run_signed_queue(
        queue_path,
        now_utc=datetime(2026, 12, 9, 2, 5, tzinfo=UTC),
    )
    assert report.executed_count == 1
    assert report.briefing_path.exists()
    content = report.briefing_path.read_text(encoding="utf-8")
    assert "Morning Briefing" in content
    assert "sync_drive" in content


def test_cutover_token_budget_and_temp_dir_apply_rollback(tmp_path: Path) -> None:
    from pentagem.cutover import CutoverManager

    repo_root = Path(__file__).resolve().parents[1]
    plugin_dir = repo_root / "plugin"
    for rel in (
        "plugin.json",
        "mcp_config.json",
        "hooks.json",
        "rules/AGENTS.md",
        "skills/pentagem/SKILL.md",
    ):
        assert (plugin_dir / rel).exists(), f"Missing {rel}"

    mgr = CutoverManager(plugin_source=plugin_dir)
    plan = mgr.verify_readiness()
    assert plan.ready is True
    assert plan.issues == []
    assert plan.token_audit.total_tokens < 10_000
    assert plan.token_audit.within_budget is True

    # Conditional rules (trigger: model_decision / glob) are excluded from always-on budget
    cond_md = tmp_path / "model_dec.md"
    cond_md.write_text("---\ntrigger: model_decision\n---\n" + ("x" * 50_000), encoding="utf-8")
    glob_md = tmp_path / "glob_rule.md"
    glob_md.write_text("---\ntrigger: glob\n---\n" + ("y" * 50_000), encoding="utf-8")
    always_md = tmp_path / "always.md"
    always_md.write_text("# Always on\nStay concise.\n", encoding="utf-8")
    plan_with_cond = mgr.verify_readiness(extra_rules=[cond_md, glob_md, always_md])
    assert plan_with_cond.ready is True
    assert plan_with_cond.token_audit.within_budget is True
    assert plan_with_cond.token_audit.total_tokens < 500

    target_root = tmp_path / "gemini_home"
    target_root.mkdir()
    dry_res = mgr.apply_or_rollback("apply", dry_run=True, target_root=target_root)
    assert dry_res.dry_run is True
    assert not (target_root / "plugins" / "pentagem").exists()

    apply_res = mgr.apply_or_rollback("apply", dry_run=False, target_root=target_root)
    assert apply_res.applied is True
    assert (target_root / "plugins" / "pentagem" / "plugin.json").exists()
    assert (target_root / "plugins" / "pentagem" / "rules" / "AGENTS.md").exists()

    rb_res = mgr.apply_or_rollback("rollback", dry_run=False, target_root=target_root)
    assert rb_res.rolled_back is True
    assert not (target_root / "plugins" / "pentagem").exists()
