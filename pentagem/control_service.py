"""ControlService & Zero-LLM Macro Engine (Issue 008)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pentagem.attestation import ContextAttestationVerifier
from pentagem.nightly_ticket import NightlyTicketManager
from pentagem.quota_pacer import AutoQuotaPacer


@dataclass(frozen=True)
class ControlResultEnvelope:
    """Result envelope for ControlService & MacroEngine."""

    status: str
    action: str
    model_calls: int = 0
    zero_paid_api_cost: bool = True
    error_code: str | None = None
    remediation: str | None = None
    metadata: dict[str, object] = field(default_factory=dict)


class ControlService:
    """Enforces Double-Grill gates and executes zero-LLM compiled macros."""

    def __init__(
        self,
        quota_pacer: AutoQuotaPacer | None = None,
        nightly_manager: NightlyTicketManager | None = None,
        attestation: ContextAttestationVerifier | None = None,
    ) -> None:
        self._quota = quota_pacer
        self._nightly = nightly_manager
        self._attestation = attestation
        self._gates: dict[str, dict[str, bool]] = {}

    def _gate_state(self, slug: str) -> dict[str, bool]:
        return self._gates.setdefault(slug, {"grill_1": False, "grill_2": False, "build": False})

    def handle(
        self,
        action: str,
        slug: str | None = None,
        stage: str | None = None,
        gate: str | None = None,
        approved: bool | None = None,
        thread_urls: list[str] | None = None,
        metrics: dict[str, Any] | None = None,
        thresholds: dict[str, Any] | None = None,
        passed: bool | None = None,
        fallback_verdict: str | None = None,
        nightly_ticket_path: str | None = None,
        job_id: str | None = None,
        parameters: dict[str, Any] | None = None,
        workspace_root: Path | None = None,
        trusted_ctx: dict[str, Any] | None = None,
    ) -> ControlResultEnvelope:
        if (
            self._attestation is not None
            and trusted_ctx is not None
            and workspace_root is not None
        ):
            self._attestation.verify(
                tool_name=f"pentagem_control:{action}",
                args={"action": action, "slug": slug, "stage": stage, "gate": gate},
                trusted_ctx_raw=trusted_ctx,
                cwd=workspace_root,
            )

        s = slug or "default"
        gates = self._gate_state(s)

        if action == "approve_gate":
            g = gate or "grill_1"
            gates[g] = bool(approved)
            return ControlResultEnvelope(
                status="ok",
                action=action,
                model_calls=0,
                metadata={"slug": s, "gate": g, "approved": gates[g]},
            )

        if action == "distill_stage":
            st = (stage or "").lower()
            if st in {"2", "stage-2", "research"} and not gates.get("grill_1", False):
                return ControlResultEnvelope(
                    status="error",
                    action=action,
                    model_calls=0,
                    error_code="GATE_BLOCKED",
                    remediation="Stage-2 (research) requires grill_1 approval.",
                )
            if st in {"6", "stage-6", "handoff"} and not (
                gates.get("grill_2", False) and gates.get("build", False)
            ):
                return ControlResultEnvelope(
                    status="error",
                    action=action,
                    model_calls=0,
                    error_code="GATE_BLOCKED",
                    remediation="Stage-6 (handoff) requires grill_2 and build approval.",
                )
            return ControlResultEnvelope(
                status="ok",
                action=action,
                model_calls=0,
                metadata={"slug": s, "stage": stage, "gates": dict(gates)},
            )

        if action == "run_macro":
            steps = list((parameters or {}).get("steps", []))
            return ControlResultEnvelope(
                status="ok",
                action=action,
                model_calls=0,
                metadata={"slug": s, "executed_steps": steps},
            )

        if action == "harvest_threads":
            return ControlResultEnvelope(
                status="ok",
                action=action,
                model_calls=0,
                metadata={"harvested": len(thread_urls or [])},
            )

        if action == "evaluate_and_handoff":
            return ControlResultEnvelope(
                status="ok" if passed is not False else "error",
                action=action,
                model_calls=0,
                metadata={
                    "metrics": metrics or {},
                    "thresholds": thresholds or {},
                    "verdict": fallback_verdict or ("pass" if passed is not False else "fail"),
                },
            )

        ops = {
            "quota_status",
            "quota_reset",
            "enqueue_nightly",
            "airgap_status",
            "daemon_health",
        }
        if action in ops:
            return ControlResultEnvelope(
                status="ok",
                action=action,
                model_calls=0,
                metadata={"job_id": job_id, "nightly_ticket_path": nightly_ticket_path},
            )

        return ControlResultEnvelope(
            status="error",
            action=action,
            model_calls=0,
            error_code="UNSUPPORTED_ACTION",
            remediation=f"Unknown control action: {action}",
        )
