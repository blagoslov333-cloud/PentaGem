"""Behavior tests for Issue 002: Fail-closed attestation, hooks, and Airgap enforcement."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pentagem.airgap import AirgapAllowlist, AirgapPolicyLoader
from pentagem.attestation import (
    AirgapBlockedError,
    AttestationError,
    ContextAttestationVerifier,
    TrustedContext,
    sign_trusted_context,
)
from pentagem.dpapi import DpapiSecretStore
from pentagem.hooks import HookDispatcher


class FakeDpapiBackend:
    """Deterministic in-memory DPAPI backend for tests."""

    def protect(self, plaintext: bytes, entropy: bytes) -> bytes:
        return b"FAKE:" + entropy[:8] + b":" + plaintext

    def unprotect(self, ciphertext: bytes, entropy: bytes) -> bytes:
        prefix = b"FAKE:" + entropy[:8] + b":"
        if not ciphertext.startswith(prefix):
            raise ValueError("corrupt or wrong entropy")
        return ciphertext[len(prefix) :]


class FakeClock:
    """Mutable deterministic UTC clock."""

    def __init__(self, now: datetime) -> None:
        self._now = now

    def now_utc(self) -> datetime:
        return self._now

    def advance(self, seconds: int) -> None:
        self._now = self._now + timedelta(seconds=seconds)


def _make_store() -> DpapiSecretStore:
    return DpapiSecretStore(backend=FakeDpapiBackend())


def _make_hmac_key() -> bytes:
    return b"0123456789abcdef0123456789abcdef"


def test_pre_invocation_continuation_ceiling_12_vs_13() -> None:
    clock = FakeClock(datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC))
    dispatcher = HookDispatcher(hmac_key=_make_hmac_key(), clock=clock)

    ok_resp = dispatcher.handle_pre_invocation({"continuationCount": 12})
    assert ok_resp == {"terminationBehavior": ""}

    stop_resp = dispatcher.handle_pre_invocation({"continuationCount": 13})
    assert stop_resp["terminationBehavior"] == "terminate"
    assert "reason" not in stop_resp
    assert "12" in stop_resp["injectSteps"][0]["errorMessage"]["userMessage"]


@pytest.mark.parametrize(
    "bad_target",
    [
        r"G:\_pentagem_cas_bus",
        r"g:/_pentagem_cas_bus/state.json",
        r"G:\\_PENTAGEM_CAS_BUS\\foo\\bar",
        "dir g:/_pentagem_cas_bus",
    ],
)
def test_pre_tool_use_blocks_cas_bus_paths(bad_target: str) -> None:
    clock = FakeClock(datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC))
    dispatcher = HookDispatcher(hmac_key=_make_hmac_key(), clock=clock)

    resp = dispatcher.handle_pre_tool_use(
        {
            "toolName": "run_command",
            "toolCallId": "tc-1",
            "conversationId": "conv-1",
            "cwd": r"C:\repo",
            "Arguments": {"CommandLine": bad_target},
        }
    )
    assert resp["decision"] == "deny"


def test_pre_tool_use_reconstructs_arguments_without_dropping_siblings(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC))
    dispatcher = HookDispatcher(hmac_key=_make_hmac_key(), clock=clock)

    original_args = {
        "ServerName": "pentagem",
        "ToolName": "memory_upsert",
        "Arguments": {
            "key": "arch",
            "nested": {"tags": ["a", "b"], "ttl": 3600},
        },
    }
    resp = dispatcher.handle_pre_tool_use(
        {
            "toolName": "call_mcp_tool",
            "toolCallId": "tc-2",
            "conversationId": "conv-2",
            "cwd": str(tmp_path),
            "Arguments": original_args,
        }
    )
    assert resp["decision"] == "allow"
    rewritten = resp["overwrite"]["Arguments"]
    assert rewritten["ServerName"] == "pentagem"
    assert rewritten["ToolName"] == "memory_upsert"
    assert rewritten["Arguments"]["key"] == "arch"
    assert rewritten["Arguments"]["nested"] == {"tags": ["a", "b"], "ttl": 3600}
    assert "_trusted_ctx" in rewritten["Arguments"]

    eager_resp = dispatcher.handle_pre_tool_use(
        {
            "toolName": "mcp_pentagem_memory_upsert",
            "toolCallId": "tc-3",
            "conversationId": "conv-2",
            "cwd": str(tmp_path),
            "Arguments": {"key": "k1", "payload": {"x": 1}},
        }
    )
    assert eager_resp["decision"] == "allow"
    eager_args = eager_resp["overwrite"]["Arguments"]
    assert eager_args["key"] == "k1"
    assert eager_args["payload"] == {"x": 1}
    assert "_trusted_ctx" in eager_args


def test_verifier_rejects_missing_tampered_expired_and_replayed_ctx(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC))
    store = _make_store()
    loader = AirgapPolicyLoader(secret_store=store, clock=clock)
    key = _make_hmac_key()
    verifier = ContextAttestationVerifier(hmac_key=key, airgap_loader=loader, clock=clock)

    # 1. Missing _trusted_ctx (e.g. PreToolUse 5s timeout fail-open defense)
    with pytest.raises(AttestationError, match="ATTESTATION_FAILED"):
        verifier.verify_and_authorize("memory_upsert", {"key": "x"})

    # 2. Tampered HMAC
    now_ms = int(clock.now_utc().timestamp() * 1000)
    valid_ctx = sign_trusted_context(
        hmac_key=key,
        conversation_id="conv-1",
        tool_call_id="tc-10",
        cwd=str(tmp_path),
        timestamp_ms=now_ms,
    )
    tampered = {**valid_ctx.__dict__, "hmac_sha256": "0" * 64}
    with pytest.raises(AttestationError, match="ATTESTATION_FAILED"):
        verifier.verify_and_authorize("memory_upsert", {"_trusted_ctx": tampered})

    # 3. Expired (> 60s)
    expired_ctx = sign_trusted_context(
        hmac_key=key,
        conversation_id="conv-1",
        tool_call_id="tc-11",
        cwd=str(tmp_path),
        timestamp_ms=now_ms - 61_000,
    )
    with pytest.raises(AttestationError, match="ATTESTATION_FAILED"):
        verifier.verify_and_authorize("memory_upsert", {"_trusted_ctx": expired_ctx.__dict__})

    # 4. Valid call succeeds, replay fails
    verified = verifier.verify_and_authorize(
        "memory_upsert",
        {"_trusted_ctx": valid_ctx.__dict__, "key": "v1"},
    )
    assert verified.cwd == tmp_path.resolve()
    assert verified.args["key"] == "v1"

    with pytest.raises(AttestationError, match="ATTESTATION_FAILED"):
        verifier.verify_and_authorize(
            "memory_upsert",
            {"_trusted_ctx": valid_ctx.__dict__, "key": "v1"},
        )


def test_verifier_rejects_prompt_injected_workspace_root(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC))
    store = _make_store()
    loader = AirgapPolicyLoader(secret_store=store, clock=clock)
    key = _make_hmac_key()
    verifier = ContextAttestationVerifier(hmac_key=key, airgap_loader=loader, clock=clock)

    now_ms = int(clock.now_utc().timestamp() * 1000)
    ctx = sign_trusted_context(
        hmac_key=key,
        conversation_id="conv-1",
        tool_call_id="tc-20",
        cwd=str(tmp_path),
        timestamp_ms=now_ms,
    )
    outside = tmp_path.parent / "evil_outside_dir"
    with pytest.raises(AttestationError, match="ATTESTATION_FAILED"):
        verifier.verify_and_authorize(
            "memory_upsert",
            {"_trusted_ctx": ctx.__dict__, "workspace_root": str(outside)},
        )


def test_verifier_enforces_airgap_policy_and_prunes_nonces(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC))
    store = _make_store()
    loader = AirgapPolicyLoader(secret_store=store, clock=clock)
    key = _make_hmac_key()
    verifier = ContextAttestationVerifier(
        hmac_key=key,
        airgap_loader=loader,
        clock=clock,
        max_nonces=2,
    )

    # Missing .pentagem.toml -> CLIENT_CONFIDENTIAL -> cloud surface blocked
    now_ms = int(clock.now_utc().timestamp() * 1000)
    ctx1 = sign_trusted_context(key, "conv-1", "tc-30", str(tmp_path), now_ms)
    with pytest.raises(AirgapBlockedError, match="AIRGAP_BLOCKED"):
        verifier.verify_and_authorize(
            "colab_run",
            {"_trusted_ctx": ctx1.__dict__},
            target_surface="colab",
        )

    # Advance 65s so tc-30 expires and is pruned; new calls succeed without starving
    clock.advance(65)
    now_ms2 = int(clock.now_utc().timestamp() * 1000)
    expires_at = clock.now_utc() + timedelta(hours=1)
    allowlist = AirgapAllowlist(allow_zero_oauth_colab=True, expires_at_utc=expires_at)
    sig = loader.sign_allowlist(tmp_path, allowlist)
    (tmp_path / ".pentagem.toml").write_text(
        f'project_slug = "demo"\nsensitivity = "CLIENT_CONFIDENTIAL"\n'
        f'default_ttl_class = "ephemeral"\n'
        f'[airgap_allowlist]\nallow_zero_oauth_colab = true\n'
        f'expires_at_utc = "{expires_at.isoformat()}"\ndpapi_signature_b64 = "{sig}"\n',
        encoding="utf-8",
    )
    ctx2 = sign_trusted_context(key, "conv-1", "tc-31", str(tmp_path), now_ms2)
    verified = verifier.verify_and_authorize(
        "colab_run",
        {"_trusted_ctx": ctx2.__dict__},
        target_surface="colab",
    )
    assert verified.tool_name == "colab_run"
    assert isinstance(verified.trusted_ctx, TrustedContext)


def test_verifier_blocks_child_toml_for_non_root_cwd_and_allows_drive_root(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC))
    store = _make_store()
    loader = AirgapPolicyLoader(secret_store=store, clock=clock)
    key = _make_hmac_key()
    verifier = ContextAttestationVerifier(hmac_key=key, airgap_loader=loader, clock=clock)

    child = tmp_path / "public_sub"
    child.mkdir()
    (child / ".pentagem.toml").write_text(
        'project_slug = "sub"\nsensitivity = "PUBLIC"\ndefault_ttl_class = "ephemeral"\n',
        encoding="utf-8",
    )

    now_ms = int(clock.now_utc().timestamp() * 1000)
    non_root_ctx = sign_trusted_context(key, "conv-1", "tc-40", str(tmp_path), now_ms)
    with pytest.raises(AirgapBlockedError, match="AIRGAP_BLOCKED"):
        verifier.verify_and_authorize(
            "bridge_notebook_sync",
            {"_trusted_ctx": non_root_ctx.__dict__, "workspace_root": str(child)},
            target_surface="notebook",
        )

    drive_root = tmp_path.anchor or "/"
    root_ctx = sign_trusted_context(key, "conv-1", "tc-41", drive_root, now_ms)
    verified = verifier.verify_and_authorize(
        "bridge_notebook_sync",
        {"_trusted_ctx": root_ctx.__dict__, "workspace_root": str(child)},
        target_surface="notebook",
    )
    assert verified.cwd == Path(drive_root).resolve()
