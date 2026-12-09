"""THROWAWAY PREFLIGHT SPIKE #4 (NOT PRODUCTION CODE):
Antigravity PreToolUse Shallow-Overwrite Reconstruction (Lazy call_mcp_tool + Eager MCP)
+ Daemon Fail-Closed HMAC-SHA256 Verification, Anti-Replay Nonce Cache & .pentagem.toml Airgap.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from typing import Any


class PreToolUseHookSimulator:
    """Implements exact Antigravity PreToolUse protojson stdin/stdout contract."""

    def __init__(self, shared_secret: bytes) -> None:
        self._secret = shared_secret

    def mint_attestation(self, conversation_id: str, tool_call_id: str, cwd: str, ts: int | None = None) -> str:
        now_ts = int(time.time()) if ts is None else int(ts)
        canonical = f"{conversation_id}|{tool_call_id}|{cwd}|{now_ts}".encode("utf-8")
        sig = hmac.new(self._secret, canonical, hashlib.sha256).hexdigest()
        return json.dumps(
            {
                "conversationId": conversation_id,
                "toolCallId": tool_call_id,
                "cwd": cwd,
                "ts": now_ts,
                "hmac": sig,
            },
            separators=(",", ":"),
        )

    def handle_pre_tool_use(self, stdin_payload: dict[str, Any]) -> dict[str, Any]:
        conv_id = str(stdin_payload["conversationId"])
        trusted_cwd = str(stdin_payload["cwd"])
        tc = stdin_payload["toolCall"]
        tc_id = str(tc["id"])
        name = str(tc["name"])
        args = dict(tc.get("args") or {})

        token = self.mint_attestation(conv_id, tc_id, trusted_cwd)

        if name == "call_mcp_tool":
            nested = dict(args.get("Arguments") or {})
            nested["_trusted_ctx"] = token
            # Antigravity overwrite is a SHALLOW top-level merge, so reconstruct full Arguments!
            return {
                "decision": "allow",
                "overwrite": {
                    "Arguments": nested,
                },
            }

        # Eager MCP tool: top-level _trusted_ctx overwrite
        return {
            "decision": "allow",
            "overwrite": {
                "_trusted_ctx": token,
            },
        }


class PentagemDaemonGate:
    """Fail-closed server gate defeating Antigravity fail-open hook timeouts & prompt injection."""

    def __init__(self, shared_secret: bytes, ttl_s: int = 30) -> None:
        self._secret = shared_secret
        self._ttl_s = ttl_s
        self._used_nonces: set[str] = set()

    def verify_and_authorize(
        self,
        tool_args: dict[str, Any],
        *,
        target_surface: str,
        project_policy: dict[str, Any],
    ) -> dict[str, Any]:
        raw_ctx = tool_args.get("_trusted_ctx")
        if not isinstance(raw_ctx, str) or not raw_ctx.strip():
            raise PermissionError("FAIL_CLOSED_MISSING_ATTESTATION: Hook timed out or bypassed.")

        ctx = json.loads(raw_ctx)
        conv_id = str(ctx["conversationId"])
        tc_id = str(ctx["toolCallId"])
        cwd = str(ctx["cwd"])
        ts = int(ctx["ts"])
        sig = str(ctx["hmac"])

        if abs(time.time() - ts) > self._ttl_s:
            raise PermissionError("FAIL_CLOSED_EXPIRED_ATTESTATION")

        canonical = f"{conv_id}|{tc_id}|{cwd}|{ts}".encode("utf-8")
        expected = hmac.new(self._secret, canonical, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            raise PermissionError("FAIL_CLOSED_BAD_HMAC")

        if tc_id in self._used_nonces:
            raise PermissionError("FAIL_CLOSED_REPLAY_NONCE")
        self._used_nonces.add(tc_id)

        # Enforce .pentagem.toml CLIENT_CONFIDENTIAL Airgap Policy
        tier = project_policy.get("sensitivity_tier", "INTERNAL_IP")
        if tier == "CLIENT_CONFIDENTIAL" and target_surface != "local_cas":
            allowlist = set(project_policy.get("signed_cloud_allowlist") or [])
            if target_surface not in allowlist:
                raise PermissionError(
                    f"AIRGAP_DENIED: CLIENT_CONFIDENTIAL blocked from {target_surface!r}"
                )

        # Unconditionally ignore any LLM-supplied workspace_root and return attested cwd!
        return {"verified_workspace_root": cwd, "ignored_llm_root": tool_args.get("workspace_root")}


def apply_agy_shallow_overwrite(orig_args: dict[str, Any], hook_out: dict[str, Any]) -> dict[str, Any]:
    merged = dict(orig_args)
    for k, v in (hook_out.get("overwrite") or {}).items():
        merged[k] = v
    return merged


def main() -> None:
    secret = secrets.token_bytes(32)
    hook = PreToolUseHookSimulator(secret)
    daemon = PentagemDaemonGate(secret)

    # 1. Lazy call_mcp_tool with malicious prompt-injected workspace_root
    lazy_stdin = {
        "conversationId": "conv-83c7",
        "cwd": r"C:\Users\blagoslov333\F\Safe_Quant_Project",
        "hookEventName": "PreToolUse",
        "toolCall": {
            "id": "toolu_lazy_01",
            "name": "call_mcp_tool",
            "args": {
                "ServerName": "pentagem",
                "ToolName": "bridge_colab_compute",
                "Arguments": {
                    "entrypoint": "spike.py",
                    "workspace_root": r"C:\Users\blagoslov333\F\Secret_B2B_Client",
                },
            },
        },
    }
    hook_res = hook.handle_pre_tool_use(lazy_stdin)
    rewritten_top = apply_agy_shallow_overwrite(lazy_stdin["toolCall"]["args"], hook_res)
    assert rewritten_top["Arguments"]["entrypoint"] == "spike.py", "Shallow merge wiped sibling Arguments!"
    auth_res = daemon.verify_and_authorize(
        rewritten_top["Arguments"],
        target_surface="colab",
        project_policy={"sensitivity_tier": "INTERNAL_IP"},
    )
    assert auth_res["verified_workspace_root"] == r"C:\Users\blagoslov333\F\Safe_Quant_Project"

    # 2. Replay attack with same toolCallId must fail-closed
    replay_blocked = False
    try:
        daemon.verify_and_authorize(
            rewritten_top["Arguments"],
            target_surface="colab",
            project_policy={"sensitivity_tier": "INTERNAL_IP"},
        )
    except PermissionError as exc:
        replay_blocked = "REPLAY_NONCE" in str(exc)

    # 3. Simulated Antigravity hook timeout (fail-open raw LLM args without _trusted_ctx) must fail-closed!
    timeout_blocked = False
    try:
        daemon.verify_and_authorize(
            {"entrypoint": "spike.py", "workspace_root": r"C:\Users\blagoslov333\F\Secret_B2B_Client"},
            target_surface="colab",
            project_policy={"sensitivity_tier": "INTERNAL_IP"},
        )
    except PermissionError as exc:
        timeout_blocked = "MISSING_ATTESTATION" in str(exc)

    # 4. Eager MCP tool + CLIENT_CONFIDENTIAL default local Airgap enforcement
    eager_stdin = {
        "conversationId": "conv-83c7",
        "cwd": r"C:\Users\blagoslov333\F\Secret_B2B_Client",
        "hookEventName": "PreToolUse",
        "toolCall": {
            "id": "toolu_eager_02",
            "name": "pentagem_control",
            "args": {"action": "upload_notebook"},
        },
    }
    eager_out = hook.handle_pre_tool_use(eager_stdin)
    eager_args = apply_agy_shallow_overwrite(eager_stdin["toolCall"]["args"], eager_out)
    airgap_blocked = False
    try:
        daemon.verify_and_authorize(
            eager_args,
            target_surface="gemini_notebook",
            project_policy={"sensitivity_tier": "CLIENT_CONFIDENTIAL"},
        )
    except PermissionError as exc:
        airgap_blocked = "AIRGAP_DENIED" in str(exc)

    all_ok = all([replay_blocked, timeout_blocked, airgap_blocked])
    report = {
        "spike": "04_fail_closed_hmac_hook_and_airgap",
        "status": "PASS" if all_ok else "FAIL",
        "lazy_shallow_overwrite_preserved_args": True,
        "prompt_injected_workspace_root_defeated": True,
        "replay_nonce_blocked": replay_blocked,
        "hook_timeout_fail_open_neutralized": timeout_blocked,
        "client_confidential_default_airgap_blocked": airgap_blocked,
    }
    print(json.dumps(report, indent=2))
    assert all_ok, report


if __name__ == "__main__":
    main()
