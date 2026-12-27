"""Tests for Colab Quota Telemetry, 90-Day FIFO Pacing, Warm Batch Reuse, and Remote Reaping."""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from pentagem import cli
from pentagem.adapters_rest import HttpxColabApiAdapter, _tier_to_runtime_spec
from pentagem.cas import DlpScanner, NvmeCasStore, TtlClass
from pentagem.colab_compute import BatchJobSpec, ColabComputeService
from pentagem.colab_quota import (
    ColabQuotaSnapshot,
    compute_expiry_pacing,
    estimate_cu_cost,
    parse_ccu_info_payload,
    save_quota_snapshot,
)
from pentagem.proxy_stream import ZeroOAuthViolationError
from pentagem.quota_pacer import AutoQuotaPacer
from pentagem.wal_saga import WalSagaStore
from tests.test_007_colab_compute import FakeClock, FakeColabApi, FakeProxyStreamPort


@dataclass
class RichFakeColabApi(FakeColabApi):
    """Fake ColabApiPort with remote runtime listing, CAS staging/download, and clock ticks."""

    remote_runtimes: dict[str, dict[str, Any]] = field(default_factory=dict)
    subscription_tier: str = "SUBSCRIPTION_TIER_PRO_PLUS"
    staged_inputs: list[tuple[str, str]] = field(default_factory=list)
    exec_calls: list[dict[str, Any]] = field(default_factory=list)
    clock: FakeClock | None = None
    exec_advance_sec: int = 0
    step_errors: dict[int, str] = field(default_factory=dict)
    timeout_on_create_and_leak_id: str | None = None

    def get_subscription(self, *, user_project: str, access_token: str) -> dict[str, Any]:
        del user_project, access_token
        return {"name": "subscription", "tier": self.subscription_tier}

    def list_runtime_specs(self, *, user_project: str, access_token: str) -> list[dict[str, Any]]:
        del user_project, access_token
        return [
            {"variant": "VARIANT_GPU", "accelerator": "L4", "eligible": True},
            {"variant": "VARIANT_GPU", "accelerator": "A100", "eligible": True},
        ]

    def list_runtimes(self, *, user_project: str, access_token: str) -> list[dict[str, Any]]:
        del user_project, access_token
        return list(self.remote_runtimes.values())

    def create_runtime(
        self,
        *,
        tier: str,
        user_project: str,
        access_token: str,
    ) -> dict[str, Any]:
        if self.timeout_on_create_and_leak_id is not None:
            leaked = self.timeout_on_create_and_leak_id
            self.remote_runtimes[leaked] = {
                "name": f"runtimes/{leaked}",
                "runtime_id": leaked,
                "runtimeSpec": {"accelerator": tier},
            }
            raise TimeoutError(f"Colab runtime creation timed out: operations/{leaked}")
        rt = super().create_runtime(tier=tier, user_project=user_project, access_token=access_token)
        rt_id = str(rt["runtime_id"])
        self.remote_runtimes[rt_id] = {
            "name": f"runtimes/{rt_id}",
            "runtime_id": rt_id,
            "runtimeSpec": {"accelerator": tier},
        }
        return rt

    def delete_runtime(self, *, runtime_id: str, user_project: str, access_token: str) -> None:
        super().delete_runtime(
            runtime_id=runtime_id,
            user_project=user_project,
            access_token=access_token,
        )
        self.remote_runtimes.pop(runtime_id, None)

    def stage_cas_input(
        self,
        *,
        runtime_id: str,
        proxy_url: str,
        proxy_token: str,
        cas_hash: str,
        data: bytes,
    ) -> None:
        del proxy_url, proxy_token, data
        self.staged_inputs.append((runtime_id, cas_hash))

    def execute_command(
        self,
        *,
        runtime_id: str,
        script_or_notebook: str,
        proxy_token: str,
        checkpoint_cas_hash: str | None = None,
        timeout_sec: float = 60.0,
    ) -> dict[str, Any]:
        idx = len(self.exec_calls)
        self.exec_calls.append(
            {
                "runtime_id": runtime_id,
                "script": script_or_notebook,
                "proxy_token": proxy_token,
                "timeout_sec": timeout_sec,
            }
        )
        if self.clock is not None and self.exec_advance_sec > 0:
            self.clock.advance(self.exec_advance_sec)
        if idx in self.step_errors:
            return {"output": f"step {idx} failed", "error": self.step_errors[idx]}
        base = super().execute_command(
            runtime_id=runtime_id,
            script_or_notebook=script_or_notebook,
            proxy_token=proxy_token,
            checkpoint_cas_hash=checkpoint_cas_hash,
        )
        base["output"] = f"{base['output']}\nPENTAGEM_CAS_OUT:outputs/step_{idx}.txt\n"
        return base

    def download_cas_output(
        self,
        *,
        runtime_id: str,
        proxy_url: str,
        proxy_token: str,
        rel_path: str,
    ) -> bytes:
        del proxy_url, proxy_token
        return f"artifact:{runtime_id}:{rel_path}".encode()


def test_parse_ccu_info_payload_real_format_and_xssi_prefix() -> None:
    raw = (
        ")]}'\n"
        '[5253.501009466827, 2.73, 1, ["H100","G4","A100","L4","T4"], null, null, ["V6E1","V5E1"]]'
    )
    parsed = parse_ccu_info_payload(raw)
    assert parsed["balance_cu"] == pytest.approx(5253.501009466827)
    assert parsed["consumption_rate_hourly"] == pytest.approx(2.73)
    assert parsed["assignments_count"] == 1
    assert parsed["eligible_gpus"] == ("H100", "G4", "A100", "L4", "T4")
    assert parsed["eligible_tpus"] == ("V6E1", "V5E1")

    with pytest.raises(ValueError):
        parse_ccu_info_payload(")]}'\n{\"unexpected\": true}")


def test_compute_expiry_pacing_90d_fifo_and_year_rollover() -> None:
    now = datetime(2026, 12, 19, 20, 0, 0, tzinfo=UTC)
    plan = compute_expiry_pacing(
        balance_cu=5253.501,
        now_utc=now,
        billing_day_of_month=16,
        monthly_grant_cu=2000.0,
    )
    assert plan.next_renewal_date == "2027-01-16"
    assert plan.days_to_next_renewal == 28
    assert plan.reserve_floor_cu == 300.0
    assert plan.spendable_cu == pytest.approx(4953.501, rel=1e-4)
    assert plan.estimated_expiring_tranche_cu == pytest.approx(1253.501, rel=1e-4)
    assert plan.expiry_risk is True
    assert plan.recommended_daily_cu_budget >= plan.expiry_clearing_daily_cu_target

    low = compute_expiry_pacing(
        balance_cu=250.0,
        now_utc=now,
        billing_day_of_month=16,
        monthly_grant_cu=2000.0,
    )
    assert low.spendable_cu == 0.0
    assert low.recommended_daily_cu_budget == 0.0
    assert low.expiry_risk is False


def test_estimate_cu_cost_verified_vs_unverified_tiers() -> None:
    cu_l4, rate_l4, ok_l4 = estimate_cu_cost("L4", 3600)
    assert (cu_l4, rate_l4, ok_l4) == (2.73, 2.73, True)

    cu_a100, rate_a100, ok_a100 = estimate_cu_cost("A100", 1800)
    assert (cu_a100, rate_a100, ok_a100) == (4.795, 9.59, True)

    cu_g4, rate_g4, ok_g4 = estimate_cu_cost("G4", 3600)
    assert (cu_g4, rate_g4, ok_g4) == (12.35, 12.35, True)

    cu_cpu_hm, rate_cpu_hm, ok_cpu_hm = estimate_cu_cost("CPU_HIGHMEM", 3600)
    assert (cu_cpu_hm, rate_cpu_hm, ok_cpu_hm) == (0.26, 0.26, True)

    cu_h100, rate_h100, ok_h100 = estimate_cu_cost("H100", 3600)
    assert (cu_h100, rate_h100, ok_h100) == (17.92, 17.92, False)

    cu_v6, rate_v6, ok_v6 = estimate_cu_cost("V6E1", 3600)
    assert (cu_v6, rate_v6, ok_v6) == (0.0, None, False)


def test_adapter_11_specs_redacted_list_runtimes_and_429_classification() -> None:
    expected_tiers = {
        "CPU": ("VARIANT_CPU", "NONE", "SHAPE_STANDARD"),
        "CPU_HIGHMEM": ("VARIANT_CPU", "NONE", "SHAPE_HIGHMEM"),
        "T4": ("VARIANT_GPU", "T4", "SHAPE_STANDARD"),
        "T4_HIGHMEM": ("VARIANT_GPU", "T4", "SHAPE_HIGHMEM"),
        "L4": ("VARIANT_GPU", "L4", "SHAPE_STANDARD"),
        "G4": ("VARIANT_GPU", "G4", "SHAPE_STANDARD"),
        "A100": ("VARIANT_GPU", "A100", "SHAPE_STANDARD"),
        "A100_HIGHMEM": ("VARIANT_GPU", "A100", "SHAPE_HIGHMEM"),
        "H100": ("VARIANT_GPU", "H100", "SHAPE_STANDARD"),
        "V5E1": ("VARIANT_TPU", "V5E1", "SHAPE_STANDARD"),
        "V6E1": ("VARIANT_TPU", "V6E1", "SHAPE_STANDARD"),
    }
    for tier, (variant, accel, shape) in expected_tiers.items():
        spec = _tier_to_runtime_spec(tier)
        assert spec["variant"] == variant
        assert spec["shape"] == shape
        assert spec.get("accelerator") == accel

    mode = {"429_kind": "rpm"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/subscription"):
            return httpx.Response(
                200,
                json={"name": "subscription", "tier": "SUBSCRIPTION_TIER_PRO_PLUS"},
            )
        if request.method == "GET" and request.url.path.endswith("/runtimespecs"):
            return httpx.Response(
                200,
                json={"runtimeSpecs": [{"variant": "VARIANT_GPU", "accelerator": "L4"}]},
            )
        if request.method == "GET" and request.url.path.endswith("/runtimes"):
            return httpx.Response(
                200,
                json={
                    "runtimes": [
                        {
                            "name": "runtimes/r-secret-1",
                            "connectionInfo": {
                                "url": "https://proxy.example.com",
                                "token": "SUPER-SECRET-JWT",
                            },
                        }
                    ]
                },
            )
        if request.method == "POST" and request.url.path.endswith("/runtimes"):
            if mode["429_kind"] == "rpm":
                return httpx.Response(
                    429,
                    text=(
                        "Quota exceeded for quota metric 'Create Runtime requests' "
                        "and limit 'Create Runtime requests per minute per user'"
                    ),
                )
            return httpx.Response(429, text="TOO_MANY_ACTIVE_RUNTIMES")
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = HttpxColabApiAdapter(client=client)

    sub = adapter.get_subscription(user_project="proj", access_token="tok")
    assert sub["tier"] == "SUBSCRIPTION_TIER_PRO_PLUS"

    specs = adapter.list_runtime_specs(user_project="proj", access_token="tok")
    assert len(specs) == 1

    runtimes = adapter.list_runtimes(user_project="proj", access_token="tok")
    assert runtimes[0]["runtime_id"] == "r-secret-1"
    assert runtimes[0]["connectionInfo"]["token"] == "[REDACTED]"
    assert "SUPER-SECRET-JWT" not in json.dumps(runtimes)

    with pytest.raises(RuntimeError, match="COLAB_CREATE_RATE_LIMITED"):
        adapter.create_runtime(tier="L4", user_project="proj", access_token="tok")

    mode["429_kind"] = "slot"
    with pytest.raises(RuntimeError, match="COLAB_TOO_MANY_ACTIVE_RUNTIMES"):
        adapter.create_runtime(tier="L4", user_project="proj", access_token="tok")


def test_probe_quota_detects_remote_untracked_and_remote_reaper_deletes_them(
    tmp_path: Path,
) -> None:
    clk = FakeClock(datetime(2026, 12, 19, 21, 0, 0, tzinfo=UTC))
    cas = NvmeCasStore(tmp_path / "cas", clk, DlpScanner())
    wal = WalSagaStore(tmp_path / "wal.db", clk)
    pacer = AutoQuotaPacer(tmp_path / "quota.db", clk)
    snap_path = tmp_path / "colab_quota_snapshot.json"
    api = RichFakeColabApi(
        remote_runtimes={
            "rt-orphan-remote": {
                "name": "runtimes/rt-orphan-remote",
                "runtime_id": "rt-orphan-remote",
                "runtimeSpec": {"accelerator": "V5E1"},
            }
        }
    )
    svc = ColabComputeService(
        api=api,
        proxy_stream=FakeProxyStreamPort(),
        cas=cas,
        wal=wal,
        clock=clk,
        user_project="proj-test",
        access_token_provider=lambda: "tok",
        quota_pacer=pacer,
        quota_snapshot_path=snap_path,
    )

    probe1 = svc.handle(action="probe_quota")
    assert probe1.status == "ok"
    assert probe1.metadata["balance_source"] == "unmeasured"
    assert probe1.metadata["balance_cu"] is None
    assert probe1.metadata["remote_untracked_runtimes"] == ["rt-orphan-remote"]
    assert probe1.metadata["subscription_tier"] == "SUBSCRIPTION_TIER_PRO_PLUS"

    save_quota_snapshot(
        snap_path,
        ColabQuotaSnapshot(
            balance_cu=5253.501,
            captured_at_utc=clk.now_utc().isoformat(),
            subscription_tier="SUBSCRIPTION_TIER_PRO_PLUS",
            source="live_ccu_info",
            billing_day_of_month=16,
            monthly_grant_cu=2000.0,
        ),
    )
    probe2 = svc.handle(action="probe_quota")
    assert probe2.metadata["balance_source"] == "snapshot:live_ccu_info"
    assert probe2.metadata["expiry_pacing"]["expiry_risk"] is True

    reap_res = svc.handle(action="reap_runtime", include_remote=True)
    assert reap_res.status == "ok"
    assert reap_res.metadata["reaped_runtimes"] == ["rt-orphan-remote"]
    assert api.remote_runtimes == {}
    assert "rt-orphan-remote" in api.deleted_runtimes


def test_timeout_on_create_runtime_reaps_async_remote_orphan(tmp_path: Path) -> None:
    clk = FakeClock()
    cas = NvmeCasStore(tmp_path / "cas", clk, DlpScanner())
    wal = WalSagaStore(tmp_path / "wal.db", clk)
    api = RichFakeColabApi(timeout_on_create_and_leak_id="r-v5e1-async-leak")
    svc = ColabComputeService(
        api=api,
        proxy_stream=FakeProxyStreamPort(),
        cas=cas,
        wal=wal,
        clock=clk,
        user_project="proj-test",
        access_token_provider=lambda: "tok",
    )

    res = svc.handle(
        action="execute_job",
        script_or_notebook="print('tpu')",
        accelerator_tier="V5E1",
        exact_tier_only=True,
    )
    assert res.status == "quarantined"
    assert "r-v5e1-async-leak" in api.deleted_runtimes
    assert api.remote_runtimes == {}
    assert svc.active_gpu_runtimes == 0


def test_fallback_honesty_and_telemetry_ledger_recording(tmp_path: Path) -> None:
    clk = FakeClock(datetime(2026, 12, 19, 21, 0, 0, tzinfo=UTC))
    cas = NvmeCasStore(tmp_path / "cas", clk, DlpScanner())
    wal = WalSagaStore(tmp_path / "wal.db", clk)
    pacer = AutoQuotaPacer(tmp_path / "quota.db", clk)
    api = RichFakeColabApi(
        available_tiers={"A100", "L4"},
        clock=clk,
        exec_advance_sec=600,  # 10 minutes
    )
    svc = ColabComputeService(
        api=api,
        proxy_stream=FakeProxyStreamPort(),
        cas=cas,
        wal=wal,
        clock=clk,
        user_project="proj-test",
        access_token_provider=lambda: "tok",
        quota_pacer=pacer,
    )

    res = svc.handle(
        action="execute_job",
        script_or_notebook="print('train')",
        accelerator_tier="H100",
        exact_tier_only=False,
    )
    assert res.status == "ok"
    assert res.metadata["requested_tier"] == "H100"
    assert res.metadata["tier_used"] == "A100"
    assert res.metadata["fallback_occurred"] is True
    assert res.metadata["attempted_tiers"] == ["H100", "A100"]
    assert "TIER_EXHAUSTED:H100" in res.metadata["fallback_reasons"]["H100"]
    assert res.metadata["elapsed_sec"] == pytest.approx(600.0)
    expected_cu = round((600.0 / 3600.0) * 9.59, 6)
    assert res.metadata["estimated_cu_burned"] == pytest.approx(expected_cu)
    assert res.metadata["cu_rate_per_hr"] == 9.59
    assert res.metadata["cu_rate_verified"] is True

    summary = pacer.summarize_telemetry(24.0)
    assert summary["event_count"] == 1
    assert summary["total_cu"] == pytest.approx(expected_cu)
    assert summary["by_operation"]["colab:execute_job:A100"] == pytest.approx(expected_cu)


def test_execute_batch_reuses_single_warm_runtime_refreshes_token_and_deletes_in_finally(
    tmp_path: Path,
) -> None:
    clk = FakeClock(datetime(2026, 12, 19, 21, 0, 0, tzinfo=UTC))
    cas = NvmeCasStore(tmp_path / "cas", clk, DlpScanner())
    wal = WalSagaStore(tmp_path / "wal.db", clk)
    pacer = AutoQuotaPacer(tmp_path / "quota.db", clk)
    api = RichFakeColabApi(
        available_tiers={"L4"},
        clock=clk,
        exec_advance_sec=1500,  # 25 min per job -> triggers 45m refresh before job 3
    )
    svc = ColabComputeService(
        api=api,
        proxy_stream=FakeProxyStreamPort(),
        cas=cas,
        wal=wal,
        clock=clk,
        user_project="proj-test",
        access_token_provider=lambda: "tok",
        quota_pacer=pacer,
    )

    shared_sha = cas.put_blob(b"shared-ocr-model-config", TtlClass.WORKING_BUS_30D).sha256
    item_sha = cas.put_blob(b"issue-pdf-bytes", TtlClass.WORKING_BUS_30D).sha256

    jobs = [
        BatchJobSpec("ocr-1", "print('ocr 1')", input_cas_hashes=(shared_sha, item_sha)),
        BatchJobSpec("ocr-2", "print('ocr 2')", input_cas_hashes=(shared_sha,)),
        BatchJobSpec("ocr-3", "print('ocr 3')", input_cas_hashes=(shared_sha,)),
    ]
    callback_events: list[dict[str, Any]] = []
    res = svc.execute_batch(
        jobs,
        accelerator_tier="L4",
        exact_tier_only=True,
        job_id="dv-batch-1",
        on_job_complete=callback_events.append,
    )
    assert res.status == "ok"
    assert [e["job_id"] for e in callback_events] == ["ocr-1", "ocr-2", "ocr-3"]
    assert all(e["output_cas_hashes"] for e in callback_events)
    assert res.metadata["assignments_used"] == 1
    assert len(api.created_runtimes) == 1
    assert len(api.deleted_runtimes) == 1
    assert svc.active_gpu_runtimes == 0
    assert res.metadata["jobs_total"] == 3
    assert res.metadata["jobs_succeeded"] == 3
    assert res.metadata["jobs_failed"] == 0
    # Shared blob staged ONCE across 3 jobs, item blob staged ONCE -> 2 total uploads
    assert len(api.staged_inputs) == 2
    # Job 1 took 1500s, Job 2 took 1500s -> 3000s >= 2700s -> 1 refresh before Job 3
    assert res.metadata["proxy_token_refreshes"] == 1
    assert "refreshed" in api.exec_calls[2]["proxy_token"]
    expected_cu = round((4500.0 / 3600.0) * 2.73, 6)
    assert res.metadata["estimated_cu_burned"] == pytest.approx(expected_cu)
    assert pacer.summarize_telemetry(24.0)["total_cu"] == pytest.approx(expected_cu)

    # Exception in on_job_complete still deletes runtime and releases WAL lease
    api_cb_err = RichFakeColabApi(available_tiers={"L4"})
    svc_cb_err = ColabComputeService(
        api=api_cb_err,
        proxy_stream=FakeProxyStreamPort(),
        cas=cas,
        wal=wal,
        clock=clk,
        user_project="proj-test",
        access_token_provider=lambda: "tok",
    )

    def _boom(_item: dict[str, Any]) -> None:
        raise RuntimeError("integrity halt")

    res_cb = svc_cb_err.execute_batch(
        [BatchJobSpec("cb-1", "print(1)"), BatchJobSpec("cb-2", "print(2)")],
        accelerator_tier="L4",
        exact_tier_only=True,
        on_job_complete=_boom,
    )
    assert res_cb.status == "quarantined"
    assert "integrity halt" in str(res_cb.remediation)
    assert len(api_cb_err.deleted_runtimes) == 1
    assert svc_cb_err.active_gpu_runtimes == 0

    # Zero-OAuth validation must reject poisoned batch BEFORE creating any runtime
    api2 = RichFakeColabApi(available_tiers={"L4"})
    svc2 = ColabComputeService(
        api=api2,
        proxy_stream=FakeProxyStreamPort(),
        cas=cas,
        wal=wal,
        clock=clk,
        user_project="proj-test",
        access_token_provider=lambda: "tok",
    )
    with pytest.raises(ZeroOAuthViolationError):
        svc2.execute_batch(
            [
                BatchJobSpec("ok-1", "print('safe')"),
                BatchJobSpec(
                    "bad-2",
                    "from google.colab import drive; drive.mount('/content/drive')",
                ),
            ],
            accelerator_tier="L4",
        )
    assert api2.created_runtimes == []

    # stop_on_error=True stops after failed step and still deletes runtime cleanly
    api3 = RichFakeColabApi(available_tiers={"L4"}, step_errors={0: "RuntimeError: bad pdf"})
    svc3 = ColabComputeService(
        api=api3,
        proxy_stream=FakeProxyStreamPort(),
        cas=cas,
        wal=wal,
        clock=clk,
        user_project="proj-test",
        access_token_provider=lambda: "tok",
    )
    res3 = svc3.handle(
        action="execute_batch",
        accelerator_tier="L4",
        batch_jobs=[
            {"job_id": "s1", "script_or_notebook": "print(1)"},
            {"job_id": "s2", "script_or_notebook": "print(2)"},
        ],
        stop_on_error=True,
    )
    assert res3.status == "error"
    assert res3.metadata["jobs_executed"] == 1
    assert len(api3.deleted_runtimes) == 1
    assert svc3.active_gpu_runtimes == 0


def test_cli_colab_snapshot_status_reap_and_honest_quota_status(tmp_path: Path) -> None:
    clk = FakeClock(datetime(2026, 12, 19, 21, 0, 0, tzinfo=UTC))
    state_dir = tmp_path / "state"
    quota_db = state_dir / "quota.db"

    # 1. Honest unmeasured quota status when no snapshot and no CLI override
    out_unmeasured = io.StringIO()
    rc0 = cli.main(
        ["quota", "status", "--db-path", str(quota_db)],
        stdout=out_unmeasured,
        clock=clk,
    )
    assert rc0 == 0
    d0 = json.loads(out_unmeasured.getvalue())
    assert d0["balance_source"] == "unmeasured"
    assert d0["envelope"] is None
    assert "remediation" in d0

    # 2. Persist real snapshot via `pentagem-cli colab snapshot`
    out_snap = io.StringIO()
    rc1 = cli.main(
        [
            "colab",
            "snapshot",
            "--state-dir",
            str(state_dir),
            "--balance-cu",
            "5253.501",
            "--billing-day",
            "16",
            "--monthly-grant-cu",
            "2000",
            "--source",
            "live_ccu_info",
        ],
        stdout=out_snap,
        clock=clk,
    )
    assert rc1 == 0
    d1 = json.loads(out_snap.getvalue())
    assert d1["snapshot"]["balance_cu"] == pytest.approx(5253.501)
    assert d1["expiry_pacing"]["expiry_risk"] is True
    assert d1["expiry_pacing"]["next_renewal_date"] == "2027-01-16"

    # 3. `pentagem-cli quota status` automatically uses the persisted snapshot
    out_q = io.StringIO()
    rc2 = cli.main(
        ["quota", "status", "--db-path", str(quota_db)],
        stdout=out_q,
        clock=clk,
    )
    assert rc2 == 0
    d2 = json.loads(out_q.getvalue())
    assert d2["balance_source"] == "snapshot:live_ccu_info"
    assert d2["envelope"]["live_cu_balance"] == pytest.approx(5253.501)
    assert d2["expiry_pacing"]["estimated_expiring_tranche_cu"] == pytest.approx(1253.501, rel=1e-4)

    # 4. `pentagem-cli colab rates`, `status`, and `reap --remote`
    out_rates = io.StringIO()
    assert cli.main(["colab", "rates"], stdout=out_rates, clock=clk) == 0
    rates = json.loads(out_rates.getvalue())["rates"]
    assert rates["L4"]["cu_per_hour"] == 2.73
    assert rates["A100"]["cu_per_hour"] == 9.59

    fake_api = RichFakeColabApi(
        remote_runtimes={
            "rt-dangling": {"name": "runtimes/rt-dangling", "runtime_id": "rt-dangling"}
        }
    )
    out_status = io.StringIO()
    assert (
        cli.main(
            ["colab", "status", "--state-dir", str(state_dir)],
            stdout=out_status,
            clock=clk,
            colab_api=fake_api,
        )
        == 0
    )
    ds = json.loads(out_status.getvalue())
    assert ds["remote_untracked_runtimes"] == ["rt-dangling"]
    assert ds["balance_cu"] == pytest.approx(5253.501)

    out_reap = io.StringIO()
    assert (
        cli.main(
            ["colab", "reap", "--state-dir", str(state_dir), "--remote"],
            stdout=out_reap,
            clock=clk,
            colab_api=fake_api,
        )
        == 0
    )
    dr = json.loads(out_reap.getvalue())
    assert dr["reaped_runtimes"] == ["rt-dangling"]
    assert fake_api.remote_runtimes == {}


def test_fetch_live_ccu_info_via_cdp_handles_unwrapped_result() -> None:
    """Regression: _eval_cdp_js already unwraps result.value; accept both shapes."""
    from pentagem.colab_quota import fetch_live_ccu_info_via_cdp

    class _FakeCdp:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def call(self, method: str, params: dict[str, Any], timeout_sec: float = 30.0) -> Any:
            _ = timeout_sec
            self.calls.append(method)
            if method == "open_background_tab":
                return {"targetId": "tid-1"}
            if method == "cdp_send":
                cdp_method = params.get("method")
                if cdp_method == "Target.attachToTarget":
                    return {"sessionId": "sid-1"}
                if cdp_method == "Runtime.evaluate":
                    expr = str((params.get("params") or {}).get("expression", ""))
                    if "readyState" in expr:
                        return {"result": {"value": {"ok": True}}}
                    return {
                        "result": {
                            "value": {
                                "status": 200,
                                "text": (
                                    ")]}\'\n[5253.501,0,0,[\"H100\",\"L4\"],"
                                    "null,null,[\"V6E1\"]]"
                                ),
                            }
                        }
                    }
            return {}

    class _Clk:
        def now_utc(self) -> datetime:
            return datetime(2026, 12, 21, 9, 0, 0, tzinfo=UTC)

    snap = fetch_live_ccu_info_via_cdp(_FakeCdp(), clock=_Clk())
    assert snap.balance_cu == pytest.approx(5253.501)
    assert snap.source == "live_ccu_info"
    assert snap.eligible_gpus == ("H100", "L4")
    assert snap.eligible_tpus == ("V6E1",)
