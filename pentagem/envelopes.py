"""Canonical BridgeResultEnvelope output contract for PentaGem."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class BridgeResultEnvelope:
    """Backward-compatible TriGem bridge result envelope."""

    status: str
    tool: str
    request_hash: str
    sha256: str = ""
    artifact_path: str = ""
    cas_hash: str = ""
    zero_paid_api_cost: bool = False
    citations: tuple[dict[str, object], ...] = ()
    confirmation_token: str | None = None
    error_code: str | None = None
    remediation: str | None = None
    metadata: dict[str, object] = field(default_factory=dict)
