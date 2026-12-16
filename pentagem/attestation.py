"""Fail-closed Context Attestation verifier and HMAC-SHA256 signer."""

from __future__ import annotations

import hashlib
import hmac
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pentagem.airgap import AirgapPolicyLoader, CloudSurface
from pentagem.ports import ClockPort

_SKEW_WINDOW_MS = 60_000


class AttestationError(Exception):
    """Raised when _trusted_ctx is missing, tampered, expired, replayed, or injected."""

    code = "ATTESTATION_FAILED"


class AirgapBlockedError(Exception):
    """Raised when Airgap Policy blocks a cloud surface invocation."""

    code = "AIRGAP_BLOCKED"


@dataclass(frozen=True)
class TrustedContext:
    """DPAPI-keyed HMAC-SHA256 context attestation payload."""

    conversation_id: str
    tool_call_id: str
    cwd: str
    timestamp_ms: int
    hmac_sha256: str


@dataclass(frozen=True)
class VerifiedInvocation:
    """Verified and authorized tool invocation."""

    tool_name: str
    cwd: Path
    args: dict[str, Any]
    trusted_ctx: TrustedContext


class _SystemClock:
    def now_utc(self) -> datetime:
        return datetime.now(UTC)


def _canonical_message(
    conversation_id: str,
    tool_call_id: str,
    cwd: str,
    timestamp_ms: int,
) -> bytes:
    return f"{conversation_id}|{tool_call_id}|{cwd}|{timestamp_ms}".encode()


def sign_trusted_context(
    hmac_key: bytes,
    conversation_id: str,
    tool_call_id: str,
    cwd: str,
    timestamp_ms: int,
) -> TrustedContext:
    """Create a signed TrustedContext using the DPAPI-protected HMAC-SHA256 key."""
    msg = _canonical_message(conversation_id, tool_call_id, cwd, timestamp_ms)
    digest = hmac.new(hmac_key, msg, hashlib.sha256).hexdigest()
    return TrustedContext(
        conversation_id=conversation_id,
        tool_call_id=tool_call_id,
        cwd=cwd,
        timestamp_ms=timestamp_ms,
        hmac_sha256=digest,
    )


class ContextAttestationVerifier:
    """Fail-closed verifier for _trusted_ctx, nonce replay, cwd, and Airgap Policy."""

    def __init__(
        self,
        hmac_key: bytes,
        airgap_loader: AirgapPolicyLoader,
        clock: ClockPort | None = None,
        max_nonces: int = 1024,
    ) -> None:
        if len(hmac_key) < 32:
            raise ValueError("hmac_key must be at least 32 bytes")
        if max_nonces < 1:
            raise ValueError("max_nonces must be >= 1")
        self._hmac_key = hmac_key
        self._airgap_loader = airgap_loader
        self._clock: ClockPort = clock or _SystemClock()
        self._max_nonces = max_nonces
        self._seen_nonces: OrderedDict[str, int] = OrderedDict()

    def _prune_expired_nonces(self, now_ms: int) -> None:
        expired = [
            nonce
            for nonce, seen_ts in self._seen_nonces.items()
            if abs(now_ms - seen_ts) > _SKEW_WINDOW_MS
        ]
        for nonce in expired:
            del self._seen_nonces[nonce]

    def _record_nonce(self, tool_call_id: str, now_ms: int) -> None:
        self._prune_expired_nonces(now_ms)
        if tool_call_id in self._seen_nonces:
            raise AttestationError("ATTESTATION_FAILED: replayed tool_call_id")
        while len(self._seen_nonces) >= self._max_nonces:
            self._seen_nonces.popitem(last=False)
        self._seen_nonces[tool_call_id] = now_ms

    def verify_and_authorize(
        self,
        tool_name: str,
        args: dict[str, Any],
        target_surface: CloudSurface | None = None,
        target_id: str | None = None,
    ) -> VerifiedInvocation:
        """Verify _trusted_ctx fail-closed, validate workspace_root, and check Airgap Policy."""
        raw_ctx = args.get("_trusted_ctx")
        if not isinstance(raw_ctx, dict):
            raise AttestationError("ATTESTATION_FAILED: missing _trusted_ctx")

        conversation_id = raw_ctx.get("conversation_id")
        tool_call_id = raw_ctx.get("tool_call_id")
        cwd_raw = raw_ctx.get("cwd")
        timestamp_ms = raw_ctx.get("timestamp_ms")
        provided_hmac = raw_ctx.get("hmac_sha256")

        if (
            not isinstance(conversation_id, str)
            or not conversation_id
            or not isinstance(tool_call_id, str)
            or not tool_call_id
            or not isinstance(cwd_raw, str)
            or not cwd_raw
            or not isinstance(timestamp_ms, int)
            or isinstance(timestamp_ms, bool)
            or not isinstance(provided_hmac, str)
            or not provided_hmac
        ):
            raise AttestationError("ATTESTATION_FAILED: malformed _trusted_ctx fields")

        now_ms = int(self._clock.now_utc().timestamp() * 1000)
        if abs(now_ms - timestamp_ms) > _SKEW_WINDOW_MS:
            raise AttestationError("ATTESTATION_FAILED: expired or skewed timestamp_ms")

        expected_msg = _canonical_message(conversation_id, tool_call_id, cwd_raw, timestamp_ms)
        expected_hmac = hmac.new(self._hmac_key, expected_msg, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_hmac, provided_hmac):
            raise AttestationError("ATTESTATION_FAILED: invalid hmac_sha256")

        self._record_nonce(tool_call_id, now_ms)

        attested_cwd = Path(cwd_raw).resolve()
        policy_root = attested_cwd
        if "workspace_root" in args and args["workspace_root"] is not None:
            requested_root = Path(str(args["workspace_root"])).resolve()
            if requested_root != attested_cwd and attested_cwd not in requested_root.parents:
                raise AttestationError(
                    "ATTESTATION_FAILED: workspace_root outside attested cwd"
                )
            if (
                attested_cwd == attested_cwd.parent
                and (requested_root / ".pentagem.toml").is_file()
            ):
                policy_root = requested_root

        if target_surface is not None:
            policy = self._airgap_loader.load(policy_root)
            decision = self._airgap_loader.is_surface_allowed(policy, target_surface, target_id)
            if not decision.allowed:
                raise AirgapBlockedError(f"AIRGAP_BLOCKED: {decision.reason}")

        ctx = TrustedContext(
            conversation_id=conversation_id,
            tool_call_id=tool_call_id,
            cwd=str(attested_cwd),
            timestamp_ms=timestamp_ms,
            hmac_sha256=provided_hmac,
        )
        normalized_args = {k: v for k, v in args.items() if k != "_trusted_ctx"}
        return VerifiedInvocation(
            tool_name=tool_name,
            cwd=attested_cwd,
            args=normalized_args,
            trusted_ctx=ctx,
        )
