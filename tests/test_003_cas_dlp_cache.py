"""Behavior tests for Issue 003: NVMe CAS, Stage-2A DLP, and Asset Cache."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pentagem.asset_cache import AssetCacheService
from pentagem.cas import DlpBlockedError, NvmeCasStore, TtlClass
from pentagem.dlp import DlpScanner
from pentagem.envelopes import BridgeResultEnvelope


class FakeClock:
    """Deterministic ClockPort for testing."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)

    def now_utc(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


def test_dlp_blocks_forbidden_paths_and_traversal() -> None:
    scanner = DlpScanner()
    forbidden_paths = [
        Path("../.env"),
        Path(".env.production"),
        Path("secrets/credentials.json"),
        Path("auth/oauth_token.json"),
        Path("certs/server.pem"),
        Path("certs/private.key"),
        Path("certs/bundle.p12"),
        Path("certs/bundle.pfx"),
        Path("/home/user/.gemini/config/config.json"),
        Path(".ssh/id_rsa"),
        Path(".aws/credentials"),
        Path(".trigem/session.json"),
    ]
    for p in forbidden_paths:
        res = scanner.scan_path_and_bytes(p, b"harmless text")
        assert not res.allowed, f"Expected DLP block for path {p}"
        assert res.code in {"DLP_BLOCKED", "ACCESS_DENIED"}


def test_dlp_blocks_embedded_secrets_in_benign_txt() -> None:
    scanner = DlpScanner()
    payloads = [
        b"notes:\n-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA...\n",
        b"header: Authorization: Bearer ya29.a0AfH6SMBx1234567890abcdef\n",
        b"api_key = AIzaSyD-1234567890abcdefghijklmnopqr\n",
        b"refresh = 1//0g1234567890abcdefghijklmnopqrstuvwxyz\n",
    ]
    for payload in payloads:
        res = scanner.scan_path_and_bytes(Path("notes.txt"), payload)
        assert not res.allowed
        assert res.code in {"DLP_BLOCKED", "ACCESS_DENIED"}


def test_dlp_allows_clean_artifact() -> None:
    scanner = DlpScanner()
    res = scanner.scan_path_and_bytes(Path("reports/summary.md"), b"# Clean Report\nAll good.\n")
    assert res.allowed
    assert res.code == "ALLOWED"


def test_cas_put_rejects_dlp_before_creating_files(tmp_path: Path) -> None:
    clock = FakeClock()
    cas = NvmeCasStore(tmp_path / "cas", clock=clock)
    with pytest.raises(DlpBlockedError):
        cas.put_blob(
            b"-----BEGIN PRIVATE KEY-----\nsecret\n",
            ttl_class=TtlClass.EPHEMERAL_24H,
            source_path=Path("notes.txt"),
        )
    blobs_dir = tmp_path / "cas" / "blobs"
    assert not blobs_dir.exists() or list(blobs_dir.iterdir()) == []


def test_cas_dedup_and_monotonic_ttl_promotion(tmp_path: Path) -> None:
    clock = FakeClock()
    cas = NvmeCasStore(tmp_path / "cas", clock=clock)
    data = b"identical artifact bytes"

    rec1 = cas.put_blob(data, ttl_class=TtlClass.EPHEMERAL_24H)
    rec2 = cas.put_blob(data, ttl_class=TtlClass.HUMAN_DELIVERABLE)
    rec3 = cas.put_blob(data, ttl_class=TtlClass.EPHEMERAL_24H)

    assert rec1.sha256 == rec2.sha256 == rec3.sha256
    assert rec2.ttl_class == TtlClass.HUMAN_DELIVERABLE
    assert rec3.ttl_class == TtlClass.HUMAN_DELIVERABLE

    blob_path = cas.get_blob(rec1.sha256)
    assert blob_path.read_bytes() == data


def test_cas_crash_safe_atomic_write_leaves_no_tmp_or_corrupt_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    cas = NvmeCasStore(tmp_path / "cas", clock=clock)
    good = cas.put_blob(b"good-blob", ttl_class=TtlClass.WORKING_BUS_30D)

    def boom_replace(src: Path, dst: Path) -> None:
        raise OSError("simulated power loss during os.replace")

    monkeypatch.setattr("pentagem.cas.os.replace", boom_replace)

    with pytest.raises(OSError, match="simulated power loss"):
        cas.put_blob(b"interrupted-blob", ttl_class=TtlClass.EPHEMERAL_24H)

    monkeypatch.undo()
    # No .tmp files left behind and prior blob is intact
    tmp_files = list((tmp_path / "cas").rglob("*.tmp"))
    assert tmp_files == []
    assert cas.get_blob(good.sha256).read_bytes() == b"good-blob"


def test_cas_lease_aware_lru_eviction(tmp_path: Path) -> None:
    clock = FakeClock()
    cas = NvmeCasStore(tmp_path / "cas", clock=clock)

    b1 = cas.put_blob(b"A" * 100, ttl_class=TtlClass.EPHEMERAL_24H)
    clock.advance(10)
    b2 = cas.put_blob(b"B" * 100, ttl_class=TtlClass.WORKING_BUS_30D, lease_id="job-1")
    clock.advance(10)
    b3 = cas.put_blob(b"C" * 100, ttl_class=TtlClass.HUMAN_DELIVERABLE)
    clock.advance(10)
    b4 = cas.put_blob(b"D" * 100, ttl_class=TtlClass.VAULT_PERMANENT)
    clock.advance(10)
    b5 = cas.put_blob(b"E" * 100, ttl_class=TtlClass.WORKING_BUS_30D)

    # Total = 500 bytes. Cap = 350 bytes -> must evict b1 (100) and b5 (100),
    # skipping leased b2, HUMAN_DELIVERABLE b3, and VAULT_PERMANENT b4.
    report = cas.evict_lru(max_bytes=350)
    assert report.evicted_count == 2
    assert report.reclaimed_bytes == 200
    assert set(report.evicted_sha256s) == {b1.sha256, b5.sha256}

    # Leased and protected blobs remain accessible
    assert cas.get_blob(b2.sha256).read_bytes() == b"B" * 100
    assert cas.get_blob(b3.sha256).read_bytes() == b"C" * 100
    assert cas.get_blob(b4.sha256).read_bytes() == b"D" * 100

    # Releasing lease allows b2 to be evicted on next pass
    cas.release_lease(b2.sha256, "job-1")
    report2 = cas.evict_lru(max_bytes=200)
    assert b2.sha256 in report2.evicted_sha256s


def test_asset_cache_lookup_slo_under_500ms(tmp_path: Path) -> None:
    clock = FakeClock()
    cas = NvmeCasStore(tmp_path / "cas", clock=clock)
    cache = AssetCacheService(cas_store=cas, clock=clock)

    rec = cas.put_blob(b"cached-report-body", ttl_class=TtlClass.HUMAN_DELIVERABLE)
    req_hash = AssetCacheService.compute_request_hash("deep_research", {"query": "nvme cas"})
    entry = cache.record_asset(
        workspace_root=tmp_path,
        request_hash=req_hash,
        tool="deep_research",
        cas_record=rec,
        rel_artifact_path=".trigem_assets/report.md",
        citations=[{"url": "https://example.com", "title": "Example"}],
    )
    assert entry.request_hash == req_hash

    t0 = time.perf_counter()
    env = cache.lookup(
        request_hash=req_hash,
        sha256=None,
        tool="deep_research",
        job_id=None,
        include_queue=False,
        limit=10,
        workspace_root=tmp_path,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert isinstance(env, BridgeResultEnvelope)
    assert env.status == "CACHE_HIT"
    assert env.zero_paid_api_cost is True
    assert env.sha256 == rec.sha256
    assert env.cas_hash == rec.sha256
    assert env.artifact_path == ".trigem_assets/report.md"
    assert elapsed_ms <= 500.0


def test_asset_cache_miss_returns_cache_miss(tmp_path: Path) -> None:
    clock = FakeClock()
    cas = NvmeCasStore(tmp_path / "cas", clock=clock)
    cache = AssetCacheService(cas_store=cas, clock=clock)

    env = cache.lookup(
        request_hash="nonexistent",
        sha256=None,
        tool="deep_research",
        job_id=None,
        include_queue=False,
        limit=10,
        workspace_root=tmp_path,
    )
    assert env.status == "CACHE_MISS"
    assert env.zero_paid_api_cost is False


def test_cas_throughput_baseline(tmp_path: Path) -> None:
    clock = FakeClock()
    cas = NvmeCasStore(tmp_path / "cas", clock=clock)
    payload = b"X" * (4 * 1024 * 1024)  # 4 MiB
    rec = cas.put_blob(payload, ttl_class=TtlClass.EPHEMERAL_24H)

    blob_path = cas.get_blob(rec.sha256)
    _ = blob_path.read_bytes()  # warm OS page cache / AV scan
    t0 = time.perf_counter()
    read_back = blob_path.read_bytes()
    elapsed = max(time.perf_counter() - t0, 1e-6)
    mb_per_s = (len(read_back) / (1024 * 1024)) / elapsed

    assert len(read_back) == len(payload)
    assert mb_per_s >= 500.0, f"Expected >= 500 MB/s local read baseline, got {mb_per_s:.1f} MB/s"
