"""Headless Colab REST Control, Single-GPU Lease, and Workload-Aware Fallback."""

from __future__ import annotations

import hashlib
import inspect
import json
import threading
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pentagem.cas import NvmeCasStore, TtlClass
from pentagem.colab_quota import (
    compute_expiry_pacing,
    estimate_cu_cost,
    load_quota_snapshot,
    normalize_tier_name,
    rates_table_dict,
)
from pentagem.envelopes import BridgeResultEnvelope
from pentagem.ports import ClockPort
from pentagem.proxy_stream import (
    ChunkedProxyStreamer,
    ColabProxyStreamPort,
    validate_zero_oauth,
)
from pentagem.quota_pacer import AutoQuotaPacer
from pentagem.wal_saga import JobState, WalSagaStore

_FALLBACK_ORDER: tuple[str, ...] = ("H100", "A100", "L4")
_DEFAULT_PROXY_REFRESH_SEC = 2700  # 45 minutes (Colab proxy JWT TTL is ~60 minutes)

AcceleratorTier = Literal[
    "H100",
    "G4",
    "A100",
    "A100_HIGHMEM",
    "L4",
    "T4",
    "T4_HIGHMEM",
    "CPU",
    "CPU_HIGHMEM",
    "V5E1",
    "V6E1",
]


@dataclass(frozen=True)
class BatchJobSpec:
    """Single work item executed sequentially on a shared warm Colab runtime."""

    job_id: str
    script_or_notebook: str
    input_cas_hashes: tuple[str, ...] = ()
    timeout_sec: int = 1800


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
        quota_pacer: AutoQuotaPacer | None = None,
        quota_snapshot_path: Path | None = None,
        proxy_refresh_interval_sec: int = _DEFAULT_PROXY_REFRESH_SEC,
    ) -> None:
        self._api = api
        self._streamer = ChunkedProxyStreamer(proxy_stream, cas, clock)
        self._cas = cas
        self._wal = wal
        self._clock = clock
        self._user_project = user_project
        self._access_token_provider = access_token_provider
        self._quota_pacer = quota_pacer
        self._quota_snapshot_path = quota_snapshot_path
        self._proxy_refresh_interval_sec = max(60, int(proxy_refresh_interval_sec))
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

    def _active_lease_ids(self) -> list[str]:
        with self._wal._connect() as conn:
            rows = conn.execute(
                "SELECT runtime_id FROM colab_gpu_leases WHERE status = 'ACTIVE'"
            ).fetchall()
        return [str(r["runtime_id"]) for r in rows if str(r["runtime_id"]) != "PENDING"]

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

    def _record_cu_telemetry(
        self,
        *,
        action: str,
        tier: str,
        started_at: datetime,
    ) -> tuple[float, float, float | None, bool]:
        elapsed_sec = max(0.0, (self._clock.now_utc() - started_at).total_seconds())
        est_cu, rate_hr, verified = estimate_cu_cost(tier, elapsed_sec)
        if self._quota_pacer is not None:
            self._quota_pacer.record_telemetry(
                f"colab:{action}:{normalize_tier_name(tier)}",
                est_cu,
            )
        return round(elapsed_sec, 3), est_cu, rate_hr, verified

    def _reap_remote_untracked(self, already_reaped: set[str]) -> list[str]:
        if not hasattr(self._api, "list_runtimes"):
            return []
        remote = self._api.list_runtimes(
            user_project=self._user_project,
            access_token=self._access_token_provider(),
        )
        reaped: list[str] = []
        for item in remote:
            raw_name = str(item.get("name", "")).removeprefix("runtimes/")
            rt_id = str(item.get("runtime_id") or raw_name)
            if not rt_id or rt_id in already_reaped:
                continue
            self._api.delete_runtime(
                runtime_id=rt_id,
                user_project=self._user_project,
                access_token=self._access_token_provider(),
            )
            self._release_lease(rt_id)
            reaped.append(rt_id)
            already_reaped.add(rt_id)
        return reaped

    def reap_orphaned_leases(self, *, include_remote: bool = False) -> list[str]:
        """Reap active WAL runtime leases and optionally any untracked remote Colab runtimes."""
        with self._wal._connect() as conn:
            rows = conn.execute(
                "SELECT runtime_id FROM colab_gpu_leases WHERE status = 'ACTIVE'"
            ).fetchall()
        reaped: list[str] = []
        seen: set[str] = set()
        for row in rows:
            rt_id = str(row["runtime_id"])
            if rt_id != "PENDING":
                self._api.delete_runtime(
                    runtime_id=rt_id,
                    user_project=self._user_project,
                    access_token=self._access_token_provider(),
                )
                reaped.append(rt_id)
                seen.add(rt_id)
            self._release_lease(rt_id)
        if include_remote:
            reaped.extend(self._reap_remote_untracked(seen))
        return reaped

    def _probe_quota_metadata(self) -> dict[str, Any]:
        local_active = self._active_lease_ids()
        meta: dict[str, Any] = {
            "active_gpu_runtimes": self.active_gpu_runtimes,
            "local_active_runtime_ids": local_active,
            "measured_cu_rates": rates_table_dict(),
        }
        has_remote_api = any(
            hasattr(self._api, attr)
            for attr in ("list_runtimes", "get_subscription", "list_runtime_specs")
        )
        if has_remote_api:
            try:
                tok = self._access_token_provider()
                if hasattr(self._api, "list_runtimes"):
                    remote = self._api.list_runtimes(
                        user_project=self._user_project,
                        access_token=tok,
                    )
                    remote_ids = [
                        str(r.get("runtime_id") or str(r.get("name", "")).removeprefix("runtimes/"))
                        for r in remote
                    ]
                    local_set = set(local_active)
                    meta["remote_runtimes"] = remote
                    meta["remote_runtime_ids"] = remote_ids
                    meta["remote_untracked_runtimes"] = [
                        r for r in remote_ids if r not in local_set
                    ]
                if hasattr(self._api, "get_subscription"):
                    sub = self._api.get_subscription(
                        user_project=self._user_project,
                        access_token=tok,
                    )
                    meta["subscription_tier"] = str(sub.get("tier", "UNKNOWN"))
                if hasattr(self._api, "list_runtime_specs"):
                    specs = self._api.list_runtime_specs(
                        user_project=self._user_project,
                        access_token=tok,
                    )
                    eligible = [s for s in specs if s.get("eligible") is not False]
                    meta["eligible_spec_count"] = len(eligible)
                    meta["eligible_specs"] = eligible
            except Exception as exc:
                meta["remote_probe_error"] = str(exc)

        snap = (
            load_quota_snapshot(self._quota_snapshot_path)
            if self._quota_snapshot_path is not None
            else None
        )
        if snap is not None:
            plan = compute_expiry_pacing(
                balance_cu=snap.balance_cu,
                now_utc=self._clock.now_utc(),
                billing_day_of_month=snap.billing_day_of_month,
                monthly_grant_cu=snap.monthly_grant_cu,
            )
            meta["balance_source"] = f"snapshot:{snap.source}"
            meta["balance_cu"] = snap.balance_cu
            meta["snapshot_captured_at_utc"] = snap.captured_at_utc
            meta["expiry_pacing"] = asdict(plan)
        else:
            meta["balance_source"] = "unmeasured"
            meta["balance_cu"] = None
            meta["expiry_pacing"] = None

        if self._quota_pacer is not None:
            meta["telemetry_24h"] = self._quota_pacer.summarize_telemetry(24.0)
        return meta

    def _candidate_tiers(self, requested: str, exact_tier_only: bool) -> list[str]:
        norm = normalize_tier_name(requested)
        if exact_tier_only or norm not in _FALLBACK_ORDER:
            return [norm]
        idx = _FALLBACK_ORDER.index(norm)
        return list(_FALLBACK_ORDER[idx:])

    def _run_single_step_on_runtime(
        self,
        *,
        runtime_id: str,
        proxy_url: str,
        proxy_token: str,
        script_or_notebook: str,
        input_cas_hashes: Sequence[str],
        checkpoint_hash: str | None,
        timeout_sec: int,
        staged_hashes: set[str],
    ) -> tuple[str, Any, dict[str, str], str]:
        if input_cas_hashes and hasattr(self._api, "stage_cas_input"):
            for h in input_cas_hashes:
                if h in staged_hashes:
                    continue
                blob_bytes = self._cas.get_blob(h).read_bytes()
                self._api.stage_cas_input(
                    runtime_id=runtime_id,
                    proxy_url=proxy_url,
                    proxy_token=proxy_token,
                    cas_hash=h,
                    data=blob_bytes,
                )
                staged_hashes.add(h)

        exec_kwargs: dict[str, Any] = {
            "runtime_id": runtime_id,
            "script_or_notebook": script_or_notebook,
            "proxy_token": proxy_token,
            "checkpoint_cas_hash": checkpoint_hash,
        }
        exec_params = inspect.signature(self._api.execute_command).parameters
        if "timeout_sec" in exec_params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in exec_params.values()
        ):
            exec_kwargs["timeout_sec"] = float(timeout_sec)

        res = self._api.execute_command(**exec_kwargs)
        output_text = str(res.get("output", ""))
        exec_err = res.get("error")
        output_cas_hashes: dict[str, str] = {}
        for raw_line in output_text.splitlines():
            stripped = raw_line.strip()
            if not stripped.startswith("PENTAGEM_CAS_OUT:"):
                continue
            rel_path = stripped.split("PENTAGEM_CAS_OUT:", 1)[1].strip()
            if not rel_path:
                continue
            clean_rel = rel_path.lstrip("/")
            if clean_rel.startswith("content/"):
                clean_rel = clean_rel.removeprefix("content/")
            if not clean_rel or ".." in Path(clean_rel).parts:
                raise ValueError(f"Invalid PENTAGEM_CAS_OUT path: {rel_path!r}")
            if hasattr(self._api, "download_cas_output"):
                try:
                    out_bytes = self._api.download_cas_output(
                        runtime_id=runtime_id,
                        proxy_url=proxy_url,
                        proxy_token=proxy_token,
                        rel_path=clean_rel,
                    )
                    record = self._cas.put_blob(out_bytes, TtlClass.WORKING_BUS_30D)
                    output_cas_hashes[rel_path] = record.sha256
                except Exception as dl_exc:
                    dl_msg = f"CAS download failed for {rel_path}: {dl_exc}"
                    exec_err = f"{exec_err}; {dl_msg}" if exec_err else dl_msg

        first_out_sha = (
            next(iter(output_cas_hashes.values()))
            if output_cas_hashes
            else str(res.get("checkpoint_sha256", ""))
        )
        return output_text, exec_err, output_cas_hashes, first_out_sha

    def execute_batch(
        self,
        jobs: Sequence[BatchJobSpec | dict[str, Any]],
        *,
        accelerator_tier: AcceleratorTier | str = "L4",
        exact_tier_only: bool = False,
        job_id: str | None = None,
        stop_on_error: bool = False,
        on_job_complete: Callable[[dict[str, Any]], None] | None = None,
    ) -> BridgeResultEnvelope:
        """Execute N sequential jobs on ONE warm Colab runtime (1 CreateAssignment).

        Avoids Google Colab's per-minute Create Runtime (3 RPM) and daily CreateAssignment
        caps while preserving Single-GPU Lease, proactive 45-min proxy token refresh,
        Zero-OAuth validation, honest fallback metadata, and guaranteed DELETE in finally.
        """
        requested_tier = normalize_tier_name(accelerator_tier)
        effective_batch_id = job_id or f"colab-batch-{int(self._clock.now_utc().timestamp())}"
        req_hash = hashlib.sha256(
            json.dumps(
                {
                    "action": "execute_batch",
                    "job_id": effective_batch_id,
                    "tier": requested_tier,
                    "count": len(jobs),
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        if not jobs:
            return BridgeResultEnvelope(
                status="error",
                tool="bridge_colab_compute",
                request_hash=req_hash,
                zero_paid_api_cost=True,
                error_code="EMPTY_BATCH",
                remediation="Provide at least one BatchJobSpec to execute_batch.",
                metadata={
                    "requested_tier": requested_tier,
                    "tier_used": None,
                    "fallback_occurred": False,
                    "attempted_tiers": [],
                    "fallback_reasons": {},
                    "jobs_total": 0,
                    "jobs_succeeded": 0,
                    "jobs_failed": 0,
                    "assignments_used": 0,
                },
            )

        normalized_jobs: list[BatchJobSpec] = []
        for idx, item in enumerate(jobs):
            if isinstance(item, BatchJobSpec):
                spec = item
            else:
                spec = BatchJobSpec(
                    job_id=str(item.get("job_id") or f"{effective_batch_id}-{idx}"),
                    script_or_notebook=str(item.get("script_or_notebook") or ""),
                    input_cas_hashes=tuple(str(h) for h in (item.get("input_cas_hashes") or ())),
                    timeout_sec=int(item.get("timeout_sec", 1800)),
                )
            validate_zero_oauth({}, spec.script_or_notebook)
            normalized_jobs.append(spec)

        tiers = self._candidate_tiers(requested_tier, exact_tier_only)
        attempted_tiers: list[str] = []
        fallback_reasons: dict[str, str] = {}
        completed_results: list[dict[str, Any]] = []
        completed_ids: set[str] = set()
        checkpoint_hash: str | None = None
        last_error: str | None = None
        assignments_used = 0
        total_refreshes = 0
        total_elapsed_sec = 0.0
        total_est_cu = 0.0

        for tier in tiers:
            attempted_tiers.append(tier)
            runtime_id: str | None = None
            rt_started_at: datetime | None = None
            staged_hashes: set[str] = set()
            try:
                self._persist_lease(effective_batch_id, "PENDING", tier)
                rt = self._api.create_runtime(
                    tier=tier,
                    user_project=self._user_project,
                    access_token=self._access_token_provider(),
                )
                runtime_id = str(rt["runtime_id"])
                assignments_used += 1
                rt_started_at = self._clock.now_utc()
                self._persist_lease(effective_batch_id, runtime_id, tier)
                proxy_url = str(rt["proxy_url"])
                proxy_token = str(rt["proxy_token"])
                token_issued_at = rt_started_at

                for spec in normalized_jobs:
                    if spec.job_id in completed_ids:
                        continue
                    age_sec = (self._clock.now_utc() - token_issued_at).total_seconds()
                    if age_sec >= self._proxy_refresh_interval_sec:
                        proxy_token = self._api.refresh_proxy_token(
                            runtime_id=runtime_id,
                            user_project=self._user_project,
                            access_token=self._access_token_provider(),
                        )
                        token_issued_at = self._clock.now_utc()
                        total_refreshes += 1

                    out_text, exec_err, out_cas, first_sha = self._run_single_step_on_runtime(
                        runtime_id=runtime_id,
                        proxy_url=proxy_url,
                        proxy_token=proxy_token,
                        script_or_notebook=spec.script_or_notebook,
                        input_cas_hashes=spec.input_cas_hashes,
                        checkpoint_hash=checkpoint_hash,
                        timeout_sec=spec.timeout_sec,
                        staged_hashes=staged_hashes,
                    )
                    item_status = "error" if (exec_err and not out_cas) else "ok"
                    item_record: dict[str, Any] = {
                        "job_id": spec.job_id,
                        "status": item_status,
                        "tier_used": tier,
                        "output": out_text,
                        "error": exec_err,
                        "output_cas_hashes": out_cas,
                        "cas_hash": first_sha,
                    }
                    completed_results.append(item_record)
                    completed_ids.add(spec.job_id)
                    if on_job_complete is not None:
                        on_job_complete(dict(item_record))
                    if item_status == "error" and stop_on_error:
                        break

                elapsed_sec, est_cu, rate_hr, rate_verified = self._record_cu_telemetry(
                    action="execute_batch",
                    tier=tier,
                    started_at=rt_started_at,
                )
                total_elapsed_sec = round(total_elapsed_sec + elapsed_sec, 3)
                total_est_cu = round(total_est_cu + est_cu, 6)
                succeeded = sum(1 for r in completed_results if r["status"] == "ok")
                failed = len(completed_results) - succeeded
                first_batch_sha = next(
                    (str(r["cas_hash"]) for r in completed_results if r.get("cas_hash")),
                    "",
                )
                overall_status = "ok" if failed == 0 else ("partial" if succeeded > 0 else "error")
                return BridgeResultEnvelope(
                    status=overall_status,
                    tool="bridge_colab_compute",
                    request_hash=req_hash,
                    cas_hash=first_batch_sha,
                    zero_paid_api_cost=True,
                    error_code=None if failed == 0 else "COLAB_BATCH_PARTIAL_OR_FAILED",
                    remediation=(
                        None
                        if failed == 0
                        else f"{failed}/{len(completed_results)} batch jobs reported errors"
                    ),
                    metadata={
                        "requested_tier": requested_tier,
                        "tier_used": tier,
                        "fallback_occurred": tier != requested_tier,
                        "attempted_tiers": list(attempted_tiers),
                        "fallback_reasons": dict(fallback_reasons),
                        "jobs_total": len(normalized_jobs),
                        "jobs_executed": len(completed_results),
                        "jobs_succeeded": succeeded,
                        "jobs_failed": failed,
                        "assignments_used": assignments_used,
                        "proxy_token_refreshes": total_refreshes,
                        "elapsed_sec": total_elapsed_sec,
                        "estimated_cu_burned": total_est_cu,
                        "cu_rate_per_hr": rate_hr,
                        "cu_rate_verified": rate_verified,
                        "batch_results": completed_results,
                    },
                )
            except Exception as exc:
                last_error = str(exc)
                fallback_reasons[tier] = last_error
                if rt_started_at is not None:
                    e_sec, e_cu, _r, _v = self._record_cu_telemetry(
                        action="execute_batch_failed",
                        tier=tier,
                        started_at=rt_started_at,
                    )
                    total_elapsed_sec = round(total_elapsed_sec + e_sec, 3)
                    total_est_cu = round(total_est_cu + e_cu, 6)
                if "ckpt=" in last_error:
                    checkpoint_hash = last_error.split("ckpt=", 1)[1].strip()
                if runtime_id is None and isinstance(exc, TimeoutError):
                    try:
                        self._reap_remote_untracked(set(self._active_lease_ids()))
                    except Exception:
                        pass
                if exact_tier_only:
                    break
            finally:
                if runtime_id is not None:
                    self._api.delete_runtime(
                        runtime_id=runtime_id,
                        user_project=self._user_project,
                        access_token=self._access_token_provider(),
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
            metadata={
                "requested_tier": requested_tier,
                "tier_used": None,
                "fallback_occurred": False,
                "attempted_tiers": list(attempted_tiers),
                "fallback_reasons": dict(fallback_reasons),
                "jobs_total": len(normalized_jobs),
                "jobs_executed": len(completed_results),
                "assignments_used": assignments_used,
                "elapsed_sec": total_elapsed_sec,
                "estimated_cu_burned": total_est_cu,
                "batch_results": completed_results,
            },
        )

    def handle(
        self,
        action: Literal[
            "execute_job",
            "execute_batch",
            "stream_cas_in",
            "stream_cas_out",
            "checkpoint_status",
            "reap_runtime",
            "probe_quota",
        ],
        script_or_notebook: str | None = None,
        input_cas_hashes: list[str] | None = None,
        accelerator_tier: AcceleratorTier | str = "H100",
        exact_tier_only: bool = False,
        checkpoint_interval_sec: int = 1800,
        timeout_sec: int = 3600,
        job_id: str | None = None,
        confirmation_token: str | None = None,
        async_queue: bool = False,
        workspace_root: Path | None = None,
        trusted_ctx: dict[str, Any] | None = None,
        *,
        batch_jobs: Sequence[BatchJobSpec | dict[str, Any]] | None = None,
        stop_on_error: bool = False,
        include_remote: bool = False,
    ) -> BridgeResultEnvelope:
        """Execute headless Colab compute, zero-OAuth proxy streaming, or lease reaping."""
        del (
            checkpoint_interval_sec,
            confirmation_token,
            trusted_ctx,
        )
        requested_tier = normalize_tier_name(accelerator_tier)
        effective_job_id = job_id or f"colab-{action}-{int(self._clock.now_utc().timestamp())}"
        req_hash = hashlib.sha256(
            json.dumps(
                {"action": action, "job_id": effective_job_id, "tier": requested_tier},
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        if async_queue and action in {"execute_job", "execute_batch"}:
            if script_or_notebook:
                validate_zero_oauth({}, script_or_notebook)
            if batch_jobs:
                for raw_item in batch_jobs:
                    if isinstance(raw_item, BatchJobSpec):
                        validate_zero_oauth({}, raw_item.script_or_notebook)
                    elif isinstance(raw_item, dict):
                        validate_zero_oauth({}, str(raw_item.get("script_or_notebook", "")))
            init_payload: dict[str, Any] = {
                "action": action,
                "requested_tier": requested_tier,
                "status": "queued",
            }
            ws_dir = workspace_root or Path(".").resolve()
            if self._wal.get_job(effective_job_id) is None:
                self._wal.create_job(
                    job_id=effective_job_id,
                    kind=f"colab_{action}",
                    slug=effective_job_id,
                    workspace_root=ws_dir,
                    payload=init_payload,
                )
            else:
                self._wal.transition_job(effective_job_id, JobState.PENDING, payload=init_payload)
            self._wal.transition_job(
                effective_job_id,
                JobState.RUNNING,
                payload={"status": "running", "requested_tier": requested_tier},
            )

            def _run_async() -> None:
                try:
                    env = self.handle(
                        action=action,
                        script_or_notebook=script_or_notebook,
                        input_cas_hashes=input_cas_hashes,
                        accelerator_tier=requested_tier,
                        exact_tier_only=exact_tier_only,
                        timeout_sec=timeout_sec,
                        job_id=effective_job_id,
                        async_queue=False,
                        workspace_root=workspace_root,
                        batch_jobs=batch_jobs,
                        stop_on_error=stop_on_error,
                        include_remote=include_remote,
                    )
                    meta = dict(env.metadata) if isinstance(env.metadata, dict) else {}
                    final_payload: dict[str, Any] = {
                        "status": env.status,
                        "cas_hash": env.cas_hash,
                        "error_code": env.error_code,
                        "remediation": env.remediation,
                        "tier_used": meta.get("tier_used"),
                        "elapsed_sec": meta.get("elapsed_sec"),
                        "estimated_cu_burned": meta.get("estimated_cu_burned"),
                        "output_cas_hashes": meta.get("output_cas_hashes", {}),
                        "output": str(meta.get("output", ""))[-4000:],
                        "error": meta.get("error"),
                    }
                    if env.status == "ok":
                        target_state = JobState.COMPLETED
                    elif env.status == "quarantined":
                        target_state = JobState.QUARANTINED
                    else:
                        target_state = JobState.FAILED
                    self._wal.transition_job(effective_job_id, target_state, payload=final_payload)
                except Exception as exc:
                    self._wal.transition_job(
                        effective_job_id,
                        JobState.FAILED,
                        payload={
                            "status": "error",
                            "error_code": "COLAB_ASYNC_ERROR",
                            "error": str(exc),
                        },
                    )

            worker = threading.Thread(
                target=_run_async,
                name=f"colab-async-{effective_job_id[:24]}",
                daemon=True,
            )
            worker.start()
            return BridgeResultEnvelope(
                status="queued",
                tool="bridge_colab_compute",
                request_hash=req_hash,
                zero_paid_api_cost=True,
                metadata={
                    "job_id": effective_job_id,
                    "async_queue": True,
                    "requested_tier": requested_tier,
                    "wait_hint": (
                        f"pentagem-cli wait --job-id {effective_job_id} --timeout-s {timeout_sec}"
                    ),
                },
            )

        if action == "execute_batch":
            return self.execute_batch(
                batch_jobs or (),
                accelerator_tier=requested_tier,
                exact_tier_only=exact_tier_only,
                job_id=effective_job_id,
                stop_on_error=stop_on_error,
            )

        if action == "reap_runtime":
            reaped = self.reap_orphaned_leases(include_remote=include_remote)
            return BridgeResultEnvelope(
                status="ok",
                tool="bridge_colab_compute",
                request_hash=req_hash,
                zero_paid_api_cost=True,
                metadata={
                    "reaped_runtimes": reaped,
                    "include_remote": include_remote,
                },
            )

        if action == "probe_quota":
            return BridgeResultEnvelope(
                status="ok",
                tool="bridge_colab_compute",
                request_hash=req_hash,
                zero_paid_api_cost=True,
                metadata=self._probe_quota_metadata(),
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

        tiers = self._candidate_tiers(requested_tier, exact_tier_only)
        attempted_tiers: list[str] = []
        fallback_reasons: dict[str, str] = {}
        checkpoint_hash: str | None = None
        last_error: str | None = None

        for tier in tiers:
            attempted_tiers.append(tier)
            runtime_id: str | None = None
            rt_started_at: datetime | None = None
            try:
                # Persist Single-GPU lease in WAL *before* calling runtime creation
                self._persist_lease(effective_job_id, "PENDING", tier)
                rt = self._api.create_runtime(
                    tier=tier,
                    user_project=self._user_project,
                    access_token=self._access_token_provider(),
                )
                runtime_id = str(rt["runtime_id"])
                rt_started_at = self._clock.now_utc()
                self._persist_lease(effective_job_id, runtime_id, tier)
                proxy_url = str(rt["proxy_url"])
                proxy_token = str(rt["proxy_token"])
                issued_at = rt_started_at

                def _refresh(rt_id: str = runtime_id) -> str:
                    return self._api.refresh_proxy_token(
                        runtime_id=rt_id,
                        user_project=self._user_project,
                        access_token=self._access_token_provider(),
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
                    elapsed_sec, est_cu, rate_hr, rate_verified = self._record_cu_telemetry(
                        action="stream_cas_in",
                        tier=tier,
                        started_at=rt_started_at,
                    )
                    return BridgeResultEnvelope(
                        status="ok",
                        tool="bridge_colab_compute",
                        request_hash=req_hash,
                        cas_hash=hashes[0] if hashes else "",
                        zero_paid_api_cost=True,
                        metadata={
                            "requested_tier": requested_tier,
                            "tier_used": tier,
                            "fallback_occurred": tier != requested_tier,
                            "attempted_tiers": list(attempted_tiers),
                            "fallback_reasons": dict(fallback_reasons),
                            "chunks_uploaded": chunks_total,
                            "elapsed_sec": elapsed_sec,
                            "estimated_cu_burned": est_cu,
                            "cu_rate_per_hr": rate_hr,
                            "cu_rate_verified": rate_verified,
                        },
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
                    elapsed_sec, est_cu, rate_hr, rate_verified = self._record_cu_telemetry(
                        action="stream_cas_out",
                        tier=tier,
                        started_at=rt_started_at,
                    )
                    return BridgeResultEnvelope(
                        status="ok",
                        tool="bridge_colab_compute",
                        request_hash=req_hash,
                        cas_hash=out_sha,
                        zero_paid_api_cost=True,
                        metadata={
                            "requested_tier": requested_tier,
                            "tier_used": tier,
                            "fallback_occurred": tier != requested_tier,
                            "attempted_tiers": list(attempted_tiers),
                            "fallback_reasons": dict(fallback_reasons),
                            "elapsed_sec": elapsed_sec,
                            "estimated_cu_burned": est_cu,
                            "cu_rate_per_hr": rate_hr,
                            "cu_rate_verified": rate_verified,
                        },
                    )

                # action == "execute_job"
                output_text, exec_err, output_cas_hashes, first_out_sha = (
                    self._run_single_step_on_runtime(
                        runtime_id=runtime_id,
                        proxy_url=proxy_url,
                        proxy_token=proxy_token,
                        script_or_notebook=script_or_notebook or "",
                        input_cas_hashes=input_cas_hashes or (),
                        checkpoint_hash=checkpoint_hash,
                        timeout_sec=timeout_sec,
                        staged_hashes=set(),
                    )
                )
                elapsed_sec, est_cu, rate_hr, rate_verified = self._record_cu_telemetry(
                    action="execute_job",
                    tier=tier,
                    started_at=rt_started_at,
                )

                common_meta: dict[str, Any] = {
                    "requested_tier": requested_tier,
                    "tier_used": tier,
                    "fallback_occurred": tier != requested_tier,
                    "attempted_tiers": list(attempted_tiers),
                    "fallback_reasons": dict(fallback_reasons),
                    "elapsed_sec": elapsed_sec,
                    "estimated_cu_burned": est_cu,
                    "cu_rate_per_hr": rate_hr,
                    "cu_rate_verified": rate_verified,
                }

                if exec_err and not output_cas_hashes:
                    return BridgeResultEnvelope(
                        status="error",
                        tool="bridge_colab_compute",
                        request_hash=req_hash,
                        zero_paid_api_cost=True,
                        error_code="COLAB_EXECUTION_ERROR",
                        remediation=str(exec_err),
                        metadata={
                            **common_meta,
                            "output": output_text,
                            "error": exec_err,
                        },
                    )

                ok_metadata: dict[str, Any] = {
                    **common_meta,
                    "output": output_text,
                    "output_cas_hashes": output_cas_hashes,
                }
                if exec_err:
                    ok_metadata["error"] = exec_err
                return BridgeResultEnvelope(
                    status="ok",
                    tool="bridge_colab_compute",
                    request_hash=req_hash,
                    cas_hash=first_out_sha,
                    zero_paid_api_cost=True,
                    metadata=ok_metadata,
                )
            except Exception as exc:
                last_error = str(exc)
                fallback_reasons[tier] = last_error
                if rt_started_at is not None:
                    self._record_cu_telemetry(
                        action=f"{action}_failed",
                        tier=tier,
                        started_at=rt_started_at,
                    )
                if "ckpt=" in last_error:
                    checkpoint_hash = last_error.split("ckpt=", 1)[1].strip()
                if runtime_id is None and isinstance(exc, TimeoutError):
                    try:
                        self._reap_remote_untracked(set(self._active_lease_ids()))
                    except Exception:
                        pass
                if exact_tier_only:
                    break
            finally:
                if runtime_id is not None:
                    self._api.delete_runtime(
                        runtime_id=runtime_id,
                        user_project=self._user_project,
                        access_token=self._access_token_provider(),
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
            metadata={
                "requested_tier": requested_tier,
                "tier_used": None,
                "fallback_occurred": False,
                "attempted_tiers": list(attempted_tiers),
                "fallback_reasons": dict(fallback_reasons),
            },
        )
