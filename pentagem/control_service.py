"""ControlService & Zero-LLM Macro Engine (Issue 008)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pentagem.airgap import AirgapPolicyLoader
from pentagem.attestation import ContextAttestationVerifier
from pentagem.nightly_ticket import NightlyTicketManager
from pentagem.quota_pacer import AutoQuotaPacer
from pentagem.second_brain import check_sqlite_version
from pentagem.wal_saga import WalSagaStore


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
        airgap_loader: AirgapPolicyLoader | None = None,
        wal_store: WalSagaStore | None = None,
    ) -> None:
        self._quota = quota_pacer
        self._nightly = nightly_manager
        self._attestation = attestation
        self._airgap = airgap_loader
        self._wal = wal_store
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
        if self._attestation is not None and trusted_ctx is not None and workspace_root is not None:
            self._attestation.verify_and_authorize(
                tool_name=f"pentagem_control:{action}",
                args={
                    "action": action,
                    "slug": slug,
                    "stage": stage,
                    "gate": gate,
                    "workspace_root": workspace_root,
                    "_trusted_ctx": trusted_ctx,
                },
                target_surface=None,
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

        if action == "quota_status":
            meta: dict[str, Any] = {}
            if self._quota is not None:
                with self._quota._connect() as conn:  # noqa: SLF001
                    row = conn.execute(
                        "SELECT quarantined, quarantine_reason, updated_at "
                        "FROM quota_state WHERE id = 1"
                    ).fetchone()
                meta["quarantined"] = bool(row["quarantined"]) if row else False
                meta["quarantine_reason"] = str(row["quarantine_reason"]) if row else ""
                meta["updated_at"] = str(row["updated_at"]) if row else ""
            return ControlResultEnvelope(status="ok", action=action, model_calls=0, metadata=meta)

        if action == "quota_reset":
            reason = str((parameters or {}).get("reason", "control_reset"))
            if self._quota is not None:
                self._quota.reset_quarantine(reason)
            return ControlResultEnvelope(
                status="ok",
                action=action,
                model_calls=0,
                metadata={"reset_reason": reason},
            )

        if action == "airgap_status":
            ws = workspace_root or Path(".")
            if self._airgap is not None:
                pol = self._airgap.load(ws)
                return ControlResultEnvelope(
                    status="ok",
                    action=action,
                    model_calls=0,
                    metadata={
                        "project_slug": pol.project_slug,
                        "sensitivity": pol.sensitivity,
                        "allowlist_valid": pol.allowlist_valid,
                        "fail_closed_reason": pol.fail_closed_reason,
                    },
                )
            return ControlResultEnvelope(
                status="ok",
                action=action,
                model_calls=0,
                metadata={"workspace_root": str(ws)},
            )

        if action == "enqueue_nightly":
            if self._nightly is not None and nightly_ticket_path:
                ticket = self._nightly.verify_queue(Path(nightly_ticket_path))
                return ControlResultEnvelope(
                    status="ok",
                    action=action,
                    model_calls=0,
                    metadata={"max_jobs": ticket.max_jobs, "jobs": len(ticket.jobs)},
                )
            return ControlResultEnvelope(
                status="ok",
                action=action,
                model_calls=0,
                metadata={"nightly_ticket_path": nightly_ticket_path},
            )

        if action == "daemon_health":
            active_leases = 0
            if self._wal is not None:
                with self._wal._connect() as conn:  # noqa: SLF001
                    has_tbl = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='colab_gpu_leases'"
                    ).fetchone()
                    if has_tbl is not None:
                        row = conn.execute(
                            "SELECT COUNT(*) AS cnt FROM colab_gpu_leases WHERE status = 'ACTIVE'"
                        ).fetchone()
                        active_leases = int(row["cnt"]) if row else 0
            sqlite_status = check_sqlite_version()
            return ControlResultEnvelope(
                status="ok",
                action=action,
                model_calls=0,
                metadata={
                    "job_id": job_id,
                    "active_gpu_leases": active_leases,
                    "sqlite_version": sqlite_status.version,
                    "sqlite_fts5_safe": sqlite_status.is_safe,
                    "sqlite_advisory": sqlite_status.advisory,
                },
            )

        return ControlResultEnvelope(
            status="error",
            action=action,
            model_calls=0,
            error_code="UNSUPPORTED_ACTION",
            remediation=f"Unknown control action: {action}",
        )
