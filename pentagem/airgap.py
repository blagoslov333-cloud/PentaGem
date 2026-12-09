"""Fail-closed .pentagem.toml Airgap Policy loader and DPAPI signer."""

from __future__ import annotations

import base64
import hashlib
import json
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pentagem.dpapi import DpapiSecretStore, SecretTamperError
from pentagem.ports import ClockPort

SensitivityTier = Literal["PUBLIC", "INTERNAL", "CLIENT_CONFIDENTIAL"]
CloudSurface = Literal["drive", "colab", "notebook", "gemini_app"]

_VALID_SENSITIVITIES: frozenset[str] = frozenset({"PUBLIC", "INTERNAL", "CLIENT_CONFIDENTIAL"})
_ALLOWLIST_DPAPI_PURPOSE = "pentagem.airgap.allowlist.v1"


@dataclass(frozen=True)
class AirgapAllowlist:
    """Signed per-project exception allowlist for isolated cloud surfaces."""

    allow_zero_oauth_colab: bool = False
    dedicated_notebook_ids: tuple[str, ...] = ()
    expires_at_utc: datetime | None = None
    dpapi_signature_b64: str = ""


@dataclass(frozen=True)
class AirgapPolicy:
    """Resolved Airgap Policy for a workspace."""

    project_slug: str
    sensitivity: SensitivityTier
    default_ttl_class: str
    workspace_root: Path
    allowlist: AirgapAllowlist | None = None
    allowlist_valid: bool = False
    fail_closed_reason: str | None = None


@dataclass(frozen=True)
class AirgapDecision:
    """Result of evaluating a cloud surface against an AirgapPolicy."""

    allowed: bool
    code: str
    reason: str


class _SystemClock:
    def now_utc(self) -> datetime:
        return datetime.now(UTC)


class AirgapPolicyLoader:
    """Loads, signs, and enforces fail-closed .pentagem.toml Airgap Policies."""

    def __init__(
        self,
        secret_store: DpapiSecretStore,
        clock: ClockPort | None = None,
    ) -> None:
        self._secret_store = secret_store
        self._clock: ClockPort = clock or _SystemClock()

    @staticmethod
    def _canonical_payload(workspace_root: Path, allowlist: AirgapAllowlist) -> bytes:
        expires_str = allowlist.expires_at_utc.isoformat() if allowlist.expires_at_utc else ""
        payload = {
            "workspace_root": str(workspace_root.resolve()),
            "allow_zero_oauth_colab": allowlist.allow_zero_oauth_colab,
            "dedicated_notebook_ids": list(allowlist.dedicated_notebook_ids),
            "expires_at_utc": expires_str,
        }
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).digest()
        return digest

    def sign_allowlist(self, workspace_root: Path, allowlist: AirgapAllowlist) -> str:
        """Sign an AirgapAllowlist bound to workspace_root using DPAPI."""
        digest = self._canonical_payload(workspace_root, allowlist)
        sealed = self._secret_store.seal(digest, purpose=_ALLOWLIST_DPAPI_PURPOSE)
        return base64.b64encode(sealed).decode("ascii")

    def load(self, workspace_root: Path) -> AirgapPolicy:
        """Load .pentagem.toml, failing closed to CLIENT_CONFIDENTIAL on any error."""
        manifest_path = workspace_root / ".pentagem.toml"
        if not manifest_path.is_file():
            return self._fail_closed(workspace_root, "missing .pentagem.toml")

        try:
            data = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            return self._fail_closed(workspace_root, f"corrupt .pentagem.toml: {exc}")

        project_slug = data.get("project_slug")
        sensitivity = data.get("sensitivity")
        default_ttl_class = data.get("default_ttl_class")
        if (
            not isinstance(project_slug, str)
            or not project_slug.strip()
            or not isinstance(sensitivity, str)
            or sensitivity not in _VALID_SENSITIVITIES
            or not isinstance(default_ttl_class, str)
            or not default_ttl_class.strip()
        ):
            return self._fail_closed(workspace_root, "invalid or missing required manifest fields")

        raw_allowlist = data.get("airgap_allowlist")
        if raw_allowlist is None:
            return AirgapPolicy(
                project_slug=project_slug,
                sensitivity=sensitivity,  # type: ignore[arg-type]
                default_ttl_class=default_ttl_class,
                workspace_root=workspace_root.resolve(),
            )

        if not isinstance(raw_allowlist, dict):
            return self._fail_closed(workspace_root, "invalid [airgap_allowlist] section")

        allowlist, valid, reason = self._parse_and_verify_allowlist(workspace_root, raw_allowlist)
        return AirgapPolicy(
            project_slug=project_slug,
            sensitivity=sensitivity,  # type: ignore[arg-type]
            default_ttl_class=default_ttl_class,
            workspace_root=workspace_root.resolve(),
            allowlist=allowlist,
            allowlist_valid=valid,
            fail_closed_reason=reason,
        )

    def _parse_and_verify_allowlist(
        self,
        workspace_root: Path,
        raw: dict[str, object],
    ) -> tuple[AirgapAllowlist | None, bool, str | None]:
        try:
            allow_colab = bool(raw.get("allow_zero_oauth_colab", False))
            raw_ids = raw.get("dedicated_notebook_ids", [])
            if not isinstance(raw_ids, list) or not all(isinstance(i, str) for i in raw_ids):
                return None, False, "invalid dedicated_notebook_ids"
            expires_raw = raw.get("expires_at_utc")
            if not isinstance(expires_raw, str) or not expires_raw.strip():
                return None, False, "missing expires_at_utc"
            expires_at = datetime.fromisoformat(expires_raw)
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            sig_b64 = raw.get("dpapi_signature_b64")
            if not isinstance(sig_b64, str) or not sig_b64.strip():
                return None, False, "missing dpapi_signature_b64"

            allowlist = AirgapAllowlist(
                allow_zero_oauth_colab=allow_colab,
                dedicated_notebook_ids=tuple(raw_ids),
                expires_at_utc=expires_at,
                dpapi_signature_b64=sig_b64,
            )
            if self._clock.now_utc() >= expires_at:
                return allowlist, False, "allowlist expired"

            sealed = base64.b64decode(sig_b64.encode("ascii"), validate=True)
            unsealed_digest = self._secret_store.unseal(sealed, purpose=_ALLOWLIST_DPAPI_PURPOSE)
            expected_digest = self._canonical_payload(workspace_root, allowlist)
            if unsealed_digest != expected_digest:
                return allowlist, False, "workspace_root or allowlist signature mismatch"
            return allowlist, True, None
        except (SecretTamperError, ValueError) as exc:
            return None, False, f"allowlist verification failed: {exc}"

    @staticmethod
    def _fail_closed(workspace_root: Path, reason: str) -> AirgapPolicy:
        return AirgapPolicy(
            project_slug="unknown",
            sensitivity="CLIENT_CONFIDENTIAL",
            default_ttl_class="ephemeral",
            workspace_root=workspace_root.resolve(),
            allowlist=None,
            allowlist_valid=False,
            fail_closed_reason=reason,
        )

    def is_surface_allowed(
        self,
        policy: AirgapPolicy,
        surface: CloudSurface,
        target_id: str | None = None,
    ) -> AirgapDecision:
        """Evaluate whether a cloud surface is permitted under the resolved AirgapPolicy."""
        if policy.sensitivity != "CLIENT_CONFIDENTIAL":
            return AirgapDecision(allowed=True, code="ALLOWED", reason="non-confidential tier")

        if not policy.allowlist_valid or policy.allowlist is None:
            reason = policy.fail_closed_reason or "no valid signed allowlist"
            return AirgapDecision(allowed=False, code="AIRGAP_BLOCKED", reason=reason)

        if surface == "colab" and policy.allowlist.allow_zero_oauth_colab:
            return AirgapDecision(
                allowed=True,
                code="ALLOWED",
                reason="signed zero-oauth colab allowlist",
            )

        if (
            surface == "notebook"
            and target_id is not None
            and target_id in policy.allowlist.dedicated_notebook_ids
        ):
            return AirgapDecision(
                allowed=True,
                code="ALLOWED",
                reason="signed dedicated notebook allowlist",
            )

        return AirgapDecision(
            allowed=False,
            code="AIRGAP_BLOCKED",
            reason=f"surface={surface!r} denied for CLIENT_CONFIDENTIAL project",
        )
