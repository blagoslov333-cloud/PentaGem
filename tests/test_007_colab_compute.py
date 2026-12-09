"""Tests for Issue 007: Headless Colab Compute, Chunked Proxy Stream, and PVQ Kernel #3."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pentagem.cas import DlpScanner, NvmeCasStore, TtlClass
from pentagem.colab_compute import ColabComputeService
from pentagem.proxy_stream import CHUNK_SIZE_BYTES
from pentagem.wal_saga import WalSagaStore


class FakeClock:
    """Deterministic fake ClockPort."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)

    def now_utc(self) -> datetime:
        return self._now

    def advance(self, seconds: int) -> None:
        self._now = self._now + timedelta(seconds=seconds)


@dataclass
class FakeColabApi:
    """Fake ColabApiPort for testing runtime lifecycle and tier fallback."""

    available_tiers: set[str] = field(default_factory=lambda: {"H100", "A100", "L4"})
    preempt_after_create: dict[str, int] = field(default_factory=dict)
    created_runtimes: list[dict[str, Any]] = field(default_factory=list)
    deleted_runtimes: list[str] = field(default_factory=list)
    attempted_tiers: list[str] = field(default_factory=list)
    token_refreshes: list[str] = field(default_factory=list)
    _counter: int = 0

    def create_runtime(
        self,
        *,
        tier: str,
        user_project: str,
        access_token: str,
    ) -> dict[str, Any]:
        self.attempted_tiers.append(tier)
        if tier not in self.available_tiers:
            raise RuntimeError(f"TIER_EXHAUSTED:{tier}")
        self._counter += 1
        runtime_id = f"rt-{tier.lower()}-{self._counter}"
        info = {
            "runtime_id": runtime_id,
            "tier": tier,
            "proxy_url": f"https://proxy.colab.example/{runtime_id}",
            "proxy_token": f"proxy-tok-{self._counter}-v1",
        }
        self.created_runtimes.append(info)
        return info

    def delete_runtime(self, *, runtime_id: str, user_project: str, access_token: str) -> None:
        self.deleted_runtimes.append(runtime_id)

    def refresh_proxy_token(
        self, *, runtime_id: str, user_project: str, access_token: str
    ) -> str:
        self.token_refreshes.append(runtime_id)
        return f"proxy-tok-{runtime_id}-refreshed-{len(self.token_refreshes)}"

    def execute_command(
        self,
        *,
        runtime_id: str,
        script_or_notebook: str,
        proxy_token: str,
        checkpoint_cas_hash: str | None = None,
    ) -> dict[str, Any]:
        tier = runtime_id.split("-")[1].upper()
        if self.preempt_after_create.get(tier, 0) > 0:
            self.preempt_after_create[tier] -= 1
            raise RuntimeError(f"PREEMPTED:{tier}:ckpt=ckpt-{tier.lower()}-sha256")
        return {
            "status": "ok",
            "output": f"executed on {runtime_id}",
            "checkpoint_sha256": checkpoint_cas_hash or "",
        }


@dataclass
class FakeProxyStreamPort:
    """Fake ColabProxyStreamPort capturing all chunk uploads/downloads and headers."""

    uploaded_chunks: list[dict[str, Any]] = field(default_factory=list)
    stored_blobs: dict[str, bytes] = field(default_factory=dict)
    on_chunk_upload: Any = None

    def upload_chunk(
        self,
        *,
        proxy_url: str,
        headers: dict[str, str],
        blob_key: str,
        chunk_index: int,
        data: bytes,
    ) -> None:
        if self.on_chunk_upload is not None:
            self.on_chunk_upload(chunk_index)
        self.uploaded_chunks.append(
            {
                "proxy_url": proxy_url,
                "headers": dict(headers),
                "blob_key": blob_key,
                "chunk_index": chunk_index,
                "size": len(data),
            }
        )
        existing = self.stored_blobs.get(blob_key, b"")
        self.stored_blobs[blob_key] = existing + data

    def download_chunk(
        self,
        *,
        proxy_url: str,
        headers: dict[str, str],
        blob_key: str,
        offset: int,
        length: int,
    ) -> bytes:
        blob = self.stored_blobs[blob_key]
        return blob[offset : offset + length]

    def get_blob_size(self, *, proxy_url: str, headers: dict[str, str], blob_key: str) -> int:
        return len(self.stored_blobs[blob_key])


def _make_service(
    tmp_path: Path,
    *,
    clock: FakeClock | None = None,
    api: FakeColabApi | None = None,
    proxy: FakeProxyStreamPort | None = None,
) -> tuple[
    ColabComputeService,
    NvmeCasStore,
    WalSagaStore,
    FakeColabApi,
    FakeProxyStreamPort,
    FakeClock,
]:
    clk = clock or FakeClock()
    cas = NvmeCasStore(tmp_path / "cas", clk, DlpScanner())
    wal = WalSagaStore(tmp_path / "wal.db", clk)
    colab_api = api or FakeColabApi()
    proxy_port = proxy or FakeProxyStreamPort()
    svc = ColabComputeService(
        api=colab_api,
        proxy_stream=proxy_port,
        cas=cas,
        wal=wal,
        clock=clk,
        user_project="pentagem-test-proj",
        access_token_provider=lambda: "ya29.host-only-token",
    )
    return svc, cas, wal, colab_api, proxy_port, clk


def test_chunked_proxy_stream_108mib_roundtrip_and_zero_oauth_headers(tmp_path: Path) -> None:
    """108 MiB (27 x 4 MiB) roundtrip seals exact SHA-256 in CAS with 0 OAuth headers in proxy."""
    svc, cas, _wal, _api, proxy, _clk = _make_service(tmp_path)
    payload = b"A" * (27 * CHUNK_SIZE_BYTES)
    expected_sha = hashlib.sha256(payload).hexdigest()
    cas.put_blob(payload, TtlClass.WORKING_BUS_30D)

    res_in = svc.handle(
        action="stream_cas_in",
        input_cas_hashes=[expected_sha],
        accelerator_tier="H100",
    )
    assert res_in.status == "ok"
    assert len(proxy.uploaded_chunks) == 27
    for chunk in proxy.uploaded_chunks:
        hdr_str = str(chunk["headers"]).lower()
        assert "authorization" not in hdr_str
        assert "bearer" not in hdr_str
        assert "drive.file" not in hdr_str
        assert "ya29." not in hdr_str
        assert "X-Colab-Runtime-Proxy-Token" in chunk["headers"]

    res_out = svc.handle(
        action="stream_cas_out",
        input_cas_hashes=[expected_sha],
        accelerator_tier="H100",
    )
    assert res_out.status == "ok"
    assert res_out.cas_hash == expected_sha
    assert res_out.zero_paid_api_cost is True


def test_exact_tier_only_quarantines_without_downgrade(tmp_path: Path) -> None:
    """exact_tier_only=True aborts cleanly on H100 exhaustion without trying A100 or L4."""
    api = FakeColabApi(available_tiers={"A100", "L4"})
    svc, _cas, _wal, api, _proxy, _clk = _make_service(tmp_path, api=api)

    res = svc.handle(
        action="execute_job",
        script_or_notebook="print('bench')",
        accelerator_tier="H100",
        exact_tier_only=True,
    )
    assert res.status == "quarantined"
    assert api.attempted_tiers == ["H100"]
    assert res.metadata.get("tier_used") is None


def test_workload_aware_fallback_h100_to_a100_to_l4_with_checkpoint(tmp_path: Path) -> None:
    """H100 exhausted -> A100 preempted -> 1-strike resume on L4 with checkpoint."""
    api = FakeColabApi(
        available_tiers={"A100", "L4"},
        preempt_after_create={"A100": 1},
    )
    svc, _cas, _wal, api, _proxy, _clk = _make_service(tmp_path, api=api)

    res = svc.handle(
        action="execute_job",
        script_or_notebook="train()",
        accelerator_tier="H100",
        exact_tier_only=False,
    )
    assert res.status == "ok"
    assert api.attempted_tiers == ["H100", "A100", "L4"]
    assert res.metadata.get("tier_used") == "L4"
    assert len(api.deleted_runtimes) == 2  # A100 preempted + L4 completed


def test_proxy_token_proactive_refresh_at_45_minutes(tmp_path: Path) -> None:
    """Advancing fake ClockPort past 2,700s refreshes proxy token before next chunk."""
    clk = FakeClock()
    api = FakeColabApi()
    proxy = FakeProxyStreamPort()

    def advance_on_chunk(idx: int) -> None:
        if idx == 1:
            clk.advance(2701)

    proxy.on_chunk_upload = advance_on_chunk
    svc, cas, _wal, api, proxy, clk = _make_service(tmp_path, clock=clk, api=api, proxy=proxy)

    payload = b"B" * (3 * CHUNK_SIZE_BYTES)
    sha = hashlib.sha256(payload).hexdigest()
    cas.put_blob(payload, TtlClass.WORKING_BUS_30D)

    res = svc.handle(
        action="stream_cas_in",
        input_cas_hashes=[sha],
        accelerator_tier="H100",
    )
    assert res.status == "ok"
    assert len(api.token_refreshes) == 1
    assert "refreshed" in proxy.uploaded_chunks[2]["headers"]["X-Colab-Runtime-Proxy-Token"]


def test_guaranteed_delete_reaper_on_crash_and_startup_orphan_recovery(tmp_path: Path) -> None:
    """Crash mid-execution deletes runtime; startup reap_orphaned_leases() cleans stale leases."""
    api = FakeColabApi()
    svc, _cas, wal, api, _proxy, clk = _make_service(tmp_path, api=api)

    # Simulate an orphaned lease persisted in WAL before a crash
    svc._persist_lease("orphan-job-1", "rt-h100-99", "H100")
    reaped = svc.reap_orphaned_leases()
    assert reaped == ["rt-h100-99"]
    assert "rt-h100-99" in api.deleted_runtimes
    assert svc.active_gpu_runtimes == 0
