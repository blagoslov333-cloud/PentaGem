"""Tests for Issue 006: WAL Saga, Auto Quota Pacer, and Nightly Ticket."""

from __future__ import annotations

import contextlib
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pentagem.dpapi import DpapiSecretStore
from pentagem.nightly_ticket import NightlyTicketManager, NightlyTicketTamperError
from pentagem.quota_pacer import SCHEMA_VERSION as QUOTA_SCHEMA_VERSION
from pentagem.quota_pacer import AutoQuotaPacer
from pentagem.wal_saga import SCHEMA_VERSION, GateLockError, JobState, WalSagaStore


class FakeDpapiBackend:
    """In-memory deterministic DPAPI backend for tests."""

    def protect(self, plaintext: bytes, entropy: bytes) -> bytes:
        return b"ENC:" + entropy[:4] + b":" + plaintext

    def unprotect(self, ciphertext: bytes, entropy: bytes) -> bytes:
        prefix = b"ENC:" + entropy[:4] + b":"
        if not ciphertext.startswith(prefix):
            raise ValueError("DPAPI unprotect failed: entropy or ciphertext mismatch")
        return ciphertext[len(prefix) :]


class FakeClock:
    """Deterministic mutable UTC clock for tests."""

    def __init__(self, initial: datetime | None = None) -> None:
        self._now = initial or datetime(2026, 4, 1, 2, 0, 0, tzinfo=UTC)

    def now_utc(self) -> datetime:
        return self._now

    def advance(self, seconds: int) -> None:
        self._now = self._now + timedelta(seconds=seconds)


def test_wal_saga_lifecycle_and_crash_recovery(tmp_path: Path) -> None:
    db_path = tmp_path / "saga.db"
    clock = FakeClock()
    store = WalSagaStore(db_path=db_path, clock=clock)

    job = store.create_job(
        job_id="job-1",
        kind="distill",
        slug="alpha",
        workspace_root=tmp_path,
        payload={"step": 1},
    )
    assert job.state == JobState.PENDING

    updated = store.transition_job("job-1", JobState.RUNNING, {"step": 2})
    assert updated.state == JobState.RUNNING

    # Simulate reopening over WAL after a crash
    store2 = WalSagaStore(db_path=db_path, clock=clock)
    recovered = store2.get_job("job-1")
    assert recovered is not None
    assert recovered.state == JobState.RUNNING
    assert recovered.payload == {"step": 2}

    # Verify SQLite is in WAL mode
    with sqlite3.connect(db_path) as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert mode.lower() == "wal"


def test_double_grill_stage_locks(tmp_path: Path) -> None:
    store = WalSagaStore(db_path=tmp_path / "saga.db", clock=FakeClock())

    with pytest.raises(GateLockError):
        store.assert_stage_unlocked("slug-1", "stage_2")

    store.record_gate_approval("slug-1", "grill_1", approved=True, note="ok")
    store.assert_stage_unlocked("slug-1", "stage_2")

    # Stage 6 requires both grill_2 and build
    with pytest.raises(GateLockError):
        store.assert_stage_unlocked("slug-1", "stage_6")

    store.record_gate_approval("slug-1", "grill_2", approved=True)
    with pytest.raises(GateLockError):
        store.assert_stage_unlocked("slug-1", "stage_6")

    store.record_gate_approval("slug-1", "build", approved=True)
    store.assert_stage_unlocked("slug-1", "stage_6")


def test_quota_pacer_15_percent_reserve_and_division_guard(tmp_path: Path) -> None:
    pacer = AutoQuotaPacer(db_path=tmp_path / "quota.db", clock=FakeClock())

    # 300.0 is exactly 15% of 2000.0 -> available_cu must be 0.0
    env_floor = pacer.compute_envelope(live_cu_balance=300.0, days_left=5, monthly_pool_cu=2000.0)
    assert env_floor.available_cu == 0.0
    assert env_floor.daily_cu_budget == 0.0

    # 301.0 -> available_cu = 1.0, days_left=0 guarded to 1
    env_above = pacer.compute_envelope(live_cu_balance=301.0, days_left=0, monthly_pool_cu=2000.0)
    assert env_above.available_cu == 1.0
    assert env_above.daily_cu_budget == 1.0


def test_quota_pacer_flash_quarantine_latch_and_reset(tmp_path: Path) -> None:
    pacer = AutoQuotaPacer(db_path=tmp_path / "quota.db", clock=FakeClock())
    token = pacer.issue_confirmation_token("deep_research", tmp_path, "hash-1")

    decision = pacer.check_and_reserve(
        operation="deep_research",
        cost_cu=10.0,
        badge_state="FLASH_DOWNGRADED",
        cwd=tmp_path,
        request_hash="hash-1",
        confirmation_token=token,
    )
    assert not decision.allowed
    assert decision.reason == "MODEL_DOWNGRADED"

    # Subsequent healthy Pro call is still blocked until explicit reset
    token2 = pacer.issue_confirmation_token("deep_research", tmp_path, "hash-2")
    blocked = pacer.check_and_reserve(
        operation="deep_research",
        cost_cu=10.0,
        badge_state="PRO_ACTIVE",
        cwd=tmp_path,
        request_hash="hash-2",
        confirmation_token=token2,
    )
    assert not blocked.allowed
    assert blocked.reason == "MODEL_DOWNGRADED"

    pacer.reset_quarantine("verified Pro badge restored")
    token3 = pacer.issue_confirmation_token("deep_research", tmp_path, "hash-3")
    ok = pacer.check_and_reserve(
        operation="deep_research",
        cost_cu=10.0,
        badge_state="PRO_ACTIVE",
        cwd=tmp_path,
        request_hash="hash-3",
        confirmation_token=token3,
    )
    assert ok.allowed


def test_confirmation_token_single_use_and_binding(tmp_path: Path) -> None:
    clock = FakeClock()
    pacer = AutoQuotaPacer(db_path=tmp_path / "quota.db", clock=clock)
    token = pacer.issue_confirmation_token("opA", tmp_path, "hashA", ttl_seconds=60)

    # Wrong operation
    wrong_op = pacer.check_and_reserve(
        operation="opB",
        cost_cu=5.0,
        badge_state="PRO_ACTIVE",
        cwd=tmp_path,
        request_hash="hashA",
        confirmation_token=token,
    )
    assert not wrong_op.allowed
    assert wrong_op.reason == "QUOTA_CONFIRMATION_REQUIRED"

    # Valid use
    ok = pacer.check_and_reserve(
        operation="opA",
        cost_cu=5.0,
        badge_state="PRO_ACTIVE",
        cwd=tmp_path,
        request_hash="hashA",
        confirmation_token=token,
    )
    assert ok.allowed

    # Replay rejected
    replay = pacer.check_and_reserve(
        operation="opA",
        cost_cu=5.0,
        badge_state="PRO_ACTIVE",
        cwd=tmp_path,
        request_hash="hashA",
        confirmation_token=token,
    )
    assert not replay.allowed
    assert replay.reason == "QUOTA_CONFIRMATION_REQUIRED"


def test_nightly_ticket_sign_and_tamper_rejection(tmp_path: Path) -> None:
    clock = FakeClock()
    store = DpapiSecretStore(backend=FakeDpapiBackend())
    mgr = NightlyTicketManager(dpapi_store=store, clock=clock)

    queue_path = tmp_path / "nightly_queue.yaml"
    queue_path.write_text(
        "max_jobs: 3\nexpires_at: '2026-04-02T06:00:00+00:00'\njobs:\n  - id: j1\n",
        encoding="utf-8",
    )

    sig_path = mgr.sign_queue(queue_path)
    assert sig_path.exists()

    verified = mgr.verify_queue(queue_path)
    assert verified.max_jobs == 3

    # Tamper with max_jobs
    queue_path.write_text(
        "max_jobs: 99\nexpires_at: '2026-04-02T06:00:00+00:00'\njobs:\n  - id: j1\n",
        encoding="utf-8",
    )
    with pytest.raises(NightlyTicketTamperError):
        mgr.verify_queue(queue_path)


def test_wal_saga_autocommit_pragmas_and_user_version(tmp_path: Path) -> None:
    db_path = tmp_path / "saga_pragmas.db"
    store = WalSagaStore(db_path=db_path, clock=FakeClock())

    with contextlib.closing(store._connect()) as conn:  # noqa: SLF001
        assert conn.autocommit is True
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000
        assert conn.execute("PRAGMA synchronous;").fetchone()[0] == 1  # NORMAL
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        assert conn.execute("PRAGMA temp_store;").fetchone()[0] == 2  # MEMORY
        assert conn.execute("PRAGMA cache_size;").fetchone()[0] == -64000
        assert conn.execute("PRAGMA mmap_size;").fetchone()[0] == 268435456
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == SCHEMA_VERSION
        assert SCHEMA_VERSION >= 1


def test_wal_saga_6_worker_concurrent_claim_stress(tmp_path: Path) -> None:
    db_path = tmp_path / "saga_stress.db"
    clock = FakeClock()
    store = WalSagaStore(db_path=db_path, clock=clock)

    total_jobs = 180
    for idx in range(total_jobs):
        store.create_job(
            job_id=f"job-{idx:04d}",
            kind="distill",
            slug=f"slug-{idx % 7}",
            workspace_root=tmp_path,
            payload={"seq": idx},
        )

    errors: list[BaseException] = []

    def _worker(worker_idx: int) -> list[str]:
        worker_store = WalSagaStore(db_path=db_path, clock=clock)
        claimed: list[str] = []
        while True:
            try:
                job = worker_store.claim_next_pending_job(kind="distill")
            except BaseException as exc:  # pragma: no cover - asserted empty below
                errors.append(exc)
                break
            if job is None:
                break
            claimed.append(job.job_id)
            try:
                worker_store.transition_job(
                    job.job_id,
                    JobState.COMPLETED,
                    {"worker": worker_idx},
                )
            except BaseException as exc:  # pragma: no cover - asserted empty below
                errors.append(exc)
                break
        return claimed

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(_worker, w) for w in range(6)]
        per_worker = [f.result() for f in futures]

    assert errors == [], f"Unexpected SQLite errors under 6-worker contention: {errors!r}"
    all_claimed = [jid for batch in per_worker for jid in batch]
    assert len(all_claimed) == total_jobs
    assert len(set(all_claimed)) == total_jobs

    for idx in range(total_jobs):
        rec = store.get_job(f"job-{idx:04d}")
        assert rec is not None
        assert rec.state == JobState.COMPLETED


def test_wal_saga_operational_error_logs_sqlite_errorname(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "saga_locked.db"
    store = WalSagaStore(db_path=db_path, clock=FakeClock())
    store.create_job(
        job_id="job-lock",
        kind="distill",
        slug="alpha",
        workspace_root=tmp_path,
        payload={},
    )

    # Hold an exclusive write lock on a separate connection with a short timeout on the store
    blocker = sqlite3.connect(db_path, autocommit=True)
    try:
        blocker.execute("BEGIN EXCLUSIVE;")
        store._busy_timeout_ms = 1  # noqa: SLF001
        with (
            caplog.at_level(logging.ERROR, logger="pentagem.wal_saga"),
            pytest.raises(sqlite3.OperationalError),
        ):
            store.transition_job("job-lock", JobState.RUNNING)
    finally:
        blocker.execute("ROLLBACK;")
        blocker.close()

    assert any("SQLITE_BUSY" in rec.message for rec in caplog.records)


def test_quota_pacer_autocommit_pragmas_and_user_version(tmp_path: Path) -> None:
    db_path = tmp_path / "quota_pragmas.db"
    pacer = AutoQuotaPacer(db_path=db_path, clock=FakeClock())

    with contextlib.closing(pacer._connect()) as conn:  # noqa: SLF001
        assert conn.autocommit is True
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000
        assert conn.execute("PRAGMA synchronous;").fetchone()[0] == 1  # NORMAL
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        assert conn.execute("PRAGMA temp_store;").fetchone()[0] == 2  # MEMORY
        assert conn.execute("PRAGMA cache_size;").fetchone()[0] == -64000
        assert conn.execute("PRAGMA mmap_size;").fetchone()[0] == 268435456
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == QUOTA_SCHEMA_VERSION
        assert QUOTA_SCHEMA_VERSION >= 1


def test_quota_pacer_6_worker_concurrent_token_replay_stress(tmp_path: Path) -> None:
    db_path = tmp_path / "quota_stress.db"
    clock = FakeClock()
    pacer = AutoQuotaPacer(db_path=db_path, clock=clock)

    rounds = 30
    errors: list[BaseException] = []
    allowed_per_round: list[int] = []

    for idx in range(rounds):
        op = f"deep_research_{idx}"
        req_hash = f"hash-{idx}"
        token = pacer.issue_confirmation_token(op, tmp_path, req_hash)

        def _race(_worker: int, tok: str = token, o: str = op, rh: str = req_hash) -> bool:
            worker_pacer = AutoQuotaPacer(db_path=db_path, clock=clock)
            try:
                decision = worker_pacer.check_and_reserve(
                    operation=o,
                    cost_cu=1.0,
                    badge_state="PRO_ACTIVE",
                    cwd=tmp_path,
                    request_hash=rh,
                    confirmation_token=tok,
                )
                return decision.allowed
            except BaseException as exc:  # pragma: no cover - asserted empty below
                errors.append(exc)
                return False

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(_race, range(6)))
        allowed_per_round.append(sum(1 for ok in results if ok))

    assert errors == [], f"Unexpected SQLite errors under 6-worker token race: {errors!r}"
    assert allowed_per_round == [1] * rounds
    summary = pacer.summarize_telemetry(window_hours=24.0)
    assert summary["event_count"] == rounds


def test_quota_pacer_operational_error_logs_sqlite_errorname(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "quota_locked.db"
    pacer = AutoQuotaPacer(db_path=db_path, clock=FakeClock())

    blocker = sqlite3.connect(db_path, autocommit=True)
    try:
        blocker.execute("BEGIN EXCLUSIVE;")
        pacer._busy_timeout_ms = 1  # noqa: SLF001
        with (
            caplog.at_level(logging.ERROR, logger="pentagem.quota_pacer"),
            pytest.raises(sqlite3.OperationalError),
        ):
            pacer.record_telemetry("colab:test", 1.0)
    finally:
        blocker.execute("ROLLBACK;")
        blocker.close()

    assert any("SQLITE_BUSY" in rec.message for rec in caplog.records)
