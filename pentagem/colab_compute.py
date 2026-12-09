"""Headless Colab REST Control, Single-GPU Lease, and Workload-Aware Fallback."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, Protocol

from pentagem.cas import NvmeCasStore
from pentagem.envelopes import BridgeResultEnvelope
from pentagem.ports import ClockPort
from pentagem.proxy_stream import (
    ChunkedProxyStreamer,
    ColabProxyStreamPort,
    validate_zero_oauth,
)
from pentagem.wal_saga import WalSagaStore

_FALLBACK_ORDER: tuple[str, ...] = ("H100", "A100", "L4")


class ColabApiPort(Protocol):
    """Port for headless colaboratory.googleapis.com/v1beta/runtimes REST control."""

    def create_runtime(
        self,
        *,
        tier: str,
        user_project: str,
        access_token: str,
    ) -> dict[str, Any]: ...

    def delete_runtime(
        self,
        *,
        runtime_id: str,
        user_project: str,
        access_token: str,
    ) -> None: ...

    def refresh_proxy_token(
        self,
        *,
        runtime_id: str,
        user_project: str,
        access_token: str,
    ) -> str: ...

    def execute_command(
        self,
        *,
        runtime_id: str,
        script_or_notebook: str,
        proxy_token: str,
        checkpoint_cas_hash: str | None = None,
    ) -> dict[str, Any]: ...


class ColabComputeService:
    """Headless bridge_colab_compute orchestrator with Single-GPU Lease and 0-OAuth proxy."""

    def __init__(
        self,
        *,
        api: ColabApiPort,
        proxy_stream: ColabProxyStreamPort,
        cas: NvmeCasStore,
        wal: WalSagaStore,
        clock: ClockPort,
        user_project: str,
        access_token_provider: Callable[[], str],
    ) -> None:
        self._api = api
        self._streamer = ChunkedProxyStreamer(proxy_stream, cas, clock)
        self._cas = cas
        self._wal = wal
        self._clock = clock
        self._user_project = user_project
        self._access_token_provider = access_token_provider
        self._init_lease_table()

    def _init_lease_table(self) -> None:
        with self._wal._connect() as conn:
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
            conn.commit()

    @property
    def active_gpu_runtimes(self) -> int:
        with self._wal._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM colab_gpu_leases WHERE status = 'ACTIVE'"
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def _persist_lease(self, job_id: str, runtime_id: str, tier: str) -> None:
        now_iso = self._clock.now_utc().isoformat()
        with self._wal._connect() as conn:
            conn.execute(
                """
                INSERT INTO colab_gpu_leases (job_id, runtime_id, tier, status, created_at)
                VALUES (?, ?, ?, 'ACTIVE', ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    runtime_id = excluded.runtime_id,
                    tier = excluded.tier,
                    status = 'ACTIVE',
                    created_at = excluded.created_at
                """,
                (job_id, runtime_id, tier, now_iso),
            )
            conn.commit()

    def _release_lease(self, runtime_id: str) -> None:
        with self._wal._connect() as conn:
            conn.execute(
                "UPDATE colab_gpu_leases SET status = 'RELEASED' WHERE runtime_id = ?",
                (runtime_id,),
            )
            conn.commit()

    def reap_orphaned_leases(self) -> list[str]:
        """Reap all active GPU runtime leases persisted in WAL on startup/recovery."""
        with self._wal._connect() as conn:
            rows = conn.execute(
                "SELECT runtime_id FROM colab_gpu_leases WHERE status = 'ACTIVE'"
            ).fetchall()
        reaped: list[str] = []
        token = self._access_token_provider()
        for row in rows:
            rt_id = str(row["runtime_id"])
            if rt_id != "PENDING":
                self._api.delete_runtime(
                    runtime_id=rt_id,
                    user_project=self._user_project,
                    access_token=token,
                )
                reaped.append(rt_id)
            self._release_lease(rt_id)
        return reaped

    def _candidate_tiers(self, requested: str, exact_tier_only: bool) -> list[str]:
        if exact_tier_only or requested not in _FALLBACK_ORDER:
            return [requested]
        idx = _FALLBACK_ORDER.index(requested)
        return list(_FALLBACK_ORDER[idx:])

    def handle(
        self,
        action: Literal[
            "execute_job",
            "stream_cas_in",
            "stream_cas_out",
            "checkpoint_status",
            "reap_runtime",
            "probe_quota",
        ],
        script_or_notebook: str | None = None,
        input_cas_hashes: list[str] | None = None,
        accelerator_tier: Literal["H100", "A100", "L4", "T4", "CPU"] = "H100",
        exact_tier_only: bool = False,
        checkpoint_interval_sec: int = 1800,
        timeout_sec: int = 3600,
        job_id: str | None = None,
        confirmation_token: str | None = None,
        async_queue: bool = False,
        workspace_root: Path | None = None,
        trusted_ctx: dict[str, Any] | None = None,
    ) -> BridgeResultEnvelope:
        """Execute headless Colab compute, zero-OAuth proxy streaming, or lease reaping."""
        del (
            checkpoint_interval_sec,
            timeout_sec,
            confirmation_token,
            async_queue,
            workspace_root,
            trusted_ctx,
        )
        effective_job_id = job_id or f"colab-{action}-{int(self._clock.now_utc().timestamp())}"
        req_hash = hashlib.sha256(
            json.dumps(
                {"action": action, "job_id": effective_job_id, "tier": accelerator_tier},
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        if action == "reap_runtime":
            reaped = self.reap_orphaned_leases()
            return BridgeResultEnvelope(
                status="ok",
                tool="bridge_colab_compute",
                request_hash=req_hash,
                zero_paid_api_cost=True,
                metadata={"reaped_runtimes": reaped},
            )

        if action == "probe_quota":
            return BridgeResultEnvelope(
                status="ok",
                tool="bridge_colab_compute",
                request_hash=req_hash,
                zero_paid_api_cost=True,
                metadata={"active_gpu_runtimes": self.active_gpu_runtimes},
            )

        if action == "checkpoint_status":
            return BridgeResultEnvelope(
                status="ok",
                tool="bridge_colab_compute",
                request_hash=req_hash,
                zero_paid_api_cost=True,
                metadata={"active_gpu_runtimes": self.active_gpu_runtimes},
            )

        if script_or_notebook:
            validate_zero_oauth({}, script_or_notebook)

        tiers = self._candidate_tiers(accelerator_tier, exact_tier_only)
        token = self._access_token_provider()
        checkpoint_hash: str | None = None
        last_error: str | None = None

        for tier in tiers:
            runtime_id: str | None = None
            try:
                # Persist Single-GPU lease in WAL *before* calling runtime creation
                self._persist_lease(effective_job_id, "PENDING", tier)
                rt = self._api.create_runtime(
                    tier=tier,
                    user_project=self._user_project,
                    access_token=token,
                )
                runtime_id = str(rt["runtime_id"])
                self._persist_lease(effective_job_id, runtime_id, tier)
                proxy_url = str(rt["proxy_url"])
                proxy_token = str(rt["proxy_token"])
                issued_at = self._clock.now_utc()

                def _refresh(rt_id: str = runtime_id) -> str:
                    return self._api.refresh_proxy_token(
                        runtime_id=rt_id,
                        user_project=self._user_project,
                        access_token=token,
                    )

                if action == "stream_cas_in":
                    hashes = input_cas_hashes or []
                    chunks_total = 0
                    for h in hashes:
                        cnt, proxy_token = self._streamer.stream_cas_in(
                            cas_hash=h,
                            proxy_url=proxy_url,
                            proxy_token=proxy_token,
                            token_issued_at=issued_at,
                            refresh_fn=_refresh,
                        )
                        chunks_total += cnt
                    return BridgeResultEnvelope(
                        status="ok",
                        tool="bridge_colab_compute",
                        request_hash=req_hash,
                        cas_hash=hashes[0] if hashes else "",
                        zero_paid_api_cost=True,
                        metadata={"tier_used": tier, "chunks_uploaded": chunks_total},
                    )

                if action == "stream_cas_out":
                    hashes = input_cas_hashes or []
                    out_sha = ""
                    for h in hashes:
                        out_sha = self._streamer.stream_cas_out(
                            blob_key=h,
                            proxy_url=proxy_url,
                            proxy_token=proxy_token,
                            token_issued_at=issued_at,
                            refresh_fn=_refresh,
                        )
                    return BridgeResultEnvelope(
                        status="ok",
                        tool="bridge_colab_compute",
                        request_hash=req_hash,
                        cas_hash=out_sha,
                        zero_paid_api_cost=True,
                        metadata={"tier_used": tier},
                    )

                # action == "execute_job"
                res = self._api.execute_command(
                    runtime_id=runtime_id,
                    script_or_notebook=script_or_notebook or "",
                    proxy_token=proxy_token,
                    checkpoint_cas_hash=checkpoint_hash,
                )
                return BridgeResultEnvelope(
                    status="ok",
                    tool="bridge_colab_compute",
                    request_hash=req_hash,
                    cas_hash=str(res.get("checkpoint_sha256", "")),
                    zero_paid_api_cost=True,
                    metadata={"tier_used": tier, "output": res.get("output", "")},
                )
            except Exception as exc:
                last_error = str(exc)
                if "ckpt=" in last_error:
                    checkpoint_hash = last_error.split("ckpt=", 1)[1].strip()
                if exact_tier_only:
                    break
            finally:
                if runtime_id is not None:
                    self._api.delete_runtime(
                        runtime_id=runtime_id,
                        user_project=self._user_project,
                        access_token=token,
                    )
                    self._release_lease(runtime_id)
                else:
                    self._release_lease("PENDING")

        return BridgeResultEnvelope(
            status="quarantined",
            tool="bridge_colab_compute",
            request_hash=req_hash,
            zero_paid_api_cost=True,
            error_code="COLAB_TIER_UNAVAILABLE",
            remediation=last_error,
            metadata={"tier_used": None},
        )
