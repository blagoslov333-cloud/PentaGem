"""Crash-safe SQLite WAL saga coordinator and Double-Grill stage lock store."""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
from collections.abc import Generator
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pentagem.ports import ClockPort

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
_DEFAULT_BUSY_TIMEOUT_MS = 5000
_CACHE_SIZE_KIB = -64000
_MMAP_SIZE_BYTES = 268435456


class JobState(StrEnum):
    """Lifecycle states for a WAL-persisted saga job."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    QUARANTINED = "QUARANTINED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    RECOVERED = "RECOVERED"


class GateLockError(Exception):
    """Raised when a Double-Grill or build gate lock is not satisfied."""


@dataclass(frozen=True)
class JobRecord:
    """Persisted saga job snapshot."""

    job_id: str
    kind: str
    slug: str
    workspace_root: Path
    state: JobState
    payload: dict[str, Any]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class GateState:
    """Persisted Double-Grill gate approval state."""

    slug: str
    gate: str
    approved: bool
    note: str
    updated_at: datetime


def _row_to_job(row: sqlite3.Row) -> JobRecord:
    return JobRecord(
        job_id=row["job_id"],
        kind=row["kind"],
        slug=row["slug"],
        workspace_root=Path(row["workspace_root"]),
        state=JobState(row["state"]),
        payload=json.loads(row["payload_json"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


class WalSagaStore:
    """SQLite WAL-mode saga store with atomic transitions and Double-Grill locks."""

    def __init__(
        self,
        db_path: Path,
        clock: ClockPort,
        *,
        busy_timeout_ms: int = _DEFAULT_BUSY_TIMEOUT_MS,
    ) -> None:
        self._db_path = db_path
        self._clock = clock
        self._busy_timeout_ms = busy_timeout_ms
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._migrate_schema()

    def _connect(self) -> sqlite3.Connection:
        timeout_s = max(0.001, self._busy_timeout_ms / 1000.0)
        conn = sqlite3.connect(self._db_path, timeout=timeout_s, autocommit=True)
        conn.row_factory = sqlite3.Row
        try:
            # Configure busy_timeout first so subsequent WAL/schema PRAGMAs honor it.
            conn.execute(f"PRAGMA busy_timeout={int(self._busy_timeout_ms)};")
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            conn.execute(f"PRAGMA cache_size={_CACHE_SIZE_KIB};")
            conn.execute(f"PRAGMA mmap_size={_MMAP_SIZE_BYTES};")
        except sqlite3.OperationalError as exc:
            logger.error("SQLite operational error (%s): %s", exc.sqlite_errorname, exc)
            conn.close()
            raise
        return conn

    @contextlib.contextmanager
    def _immediate_transaction(
        self,
        conn: sqlite3.Connection,
    ) -> Generator[sqlite3.Connection, None, None]:
        try:
            conn.execute("BEGIN IMMEDIATE;")
        except sqlite3.OperationalError as exc:
            logger.error("SQLite operational error (%s): %s", exc.sqlite_errorname, exc)
            raise
        try:
            yield conn
            conn.execute("COMMIT;")
        except sqlite3.OperationalError as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            logger.error("SQLite operational error (%s): %s", exc.sqlite_errorname, exc)
            raise
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

    def _migrate_schema(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            current_version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
            if current_version >= SCHEMA_VERSION:
                return
            with self._immediate_transaction(conn):
                current_version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
                while current_version < SCHEMA_VERSION:
                    if current_version == 0:
                        conn.execute(
                            """
                            CREATE TABLE IF NOT EXISTS saga_jobs (
                                job_id TEXT PRIMARY KEY,
                                kind TEXT NOT NULL,
                                slug TEXT NOT NULL,
                                workspace_root TEXT NOT NULL,
                                state TEXT NOT NULL,
                                payload_json TEXT NOT NULL,
                                created_at TEXT NOT NULL,
                                updated_at TEXT NOT NULL
                            )
                            """
                        )
                        conn.execute(
                            """
                            CREATE TABLE IF NOT EXISTS gate_approvals (
                                slug TEXT NOT NULL,
                                gate TEXT NOT NULL,
                                approved INTEGER NOT NULL,
                                note TEXT NOT NULL,
                                updated_at TEXT NOT NULL,
                                PRIMARY KEY (slug, gate)
                            )
                            """
                        )
                        conn.execute(
                            """
                            CREATE INDEX IF NOT EXISTS idx_saga_jobs_state_kind_created
                            ON saga_jobs (state, kind, created_at)
                            """
                        )
                        current_version = 1
                        conn.execute(f"PRAGMA user_version = {current_version};")

    def create_job(
        self,
        job_id: str,
        kind: str,
        slug: str,
        workspace_root: Path,
        payload: dict[str, Any],
    ) -> JobRecord:
        now = self._clock.now_utc()
        now_iso = now.isoformat()
        payload_json = json.dumps(payload, sort_keys=True)
        with contextlib.closing(self._connect()) as conn, self._immediate_transaction(conn):
            conn.execute(
                """
                INSERT INTO saga_jobs (
                    job_id, kind, slug, workspace_root, state,
                    payload_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    kind,
                    slug,
                    str(workspace_root),
                    JobState.PENDING.value,
                    payload_json,
                    now_iso,
                    now_iso,
                ),
            )
        return JobRecord(
            job_id=job_id,
            kind=kind,
            slug=slug,
            workspace_root=workspace_root,
            state=JobState.PENDING,
            payload=dict(payload),
            created_at=now,
            updated_at=now,
        )

    def claim_job(self, job_id: str) -> JobRecord | None:
        """Atomically claim a specific PENDING job via single-statement UPDATE ... RETURNING."""
        now_iso = self._clock.now_utc().isoformat()
        with contextlib.closing(self._connect()) as conn:
            try:
                row = conn.execute(
                    """
                    UPDATE saga_jobs
                    SET state = ?, updated_at = ?
                    WHERE job_id = ? AND state = ?
                    RETURNING job_id, kind, slug, workspace_root, state,
                              payload_json, created_at, updated_at
                    """,
                    (JobState.RUNNING.value, now_iso, job_id, JobState.PENDING.value),
                ).fetchone()
            except sqlite3.OperationalError as exc:
                logger.error("SQLite operational error (%s): %s", exc.sqlite_errorname, exc)
                raise
            return _row_to_job(row) if row is not None else None

    def claim_next_pending_job(self, kind: str | None = None) -> JobRecord | None:
        """Atomically claim the oldest PENDING job using UPDATE ... RETURNING."""
        now_iso = self._clock.now_utc().isoformat()
        with contextlib.closing(self._connect()) as conn:
            try:
                if kind is not None:
                    row = conn.execute(
                        """
                        UPDATE saga_jobs
                        SET state = ?, updated_at = ?
                        WHERE job_id = (
                            SELECT job_id
                            FROM saga_jobs
                            WHERE state = ? AND kind = ?
                            ORDER BY created_at ASC, rowid ASC
                            LIMIT 1
                        )
                        RETURNING job_id, kind, slug, workspace_root, state,
                                  payload_json, created_at, updated_at
                        """,
                        (JobState.RUNNING.value, now_iso, JobState.PENDING.value, kind),
                    ).fetchone()
                else:
                    row = conn.execute(
                        """
                        UPDATE saga_jobs
                        SET state = ?, updated_at = ?
                        WHERE job_id = (
                            SELECT job_id
                            FROM saga_jobs
                            WHERE state = ?
                            ORDER BY created_at ASC, rowid ASC
                            LIMIT 1
                        )
                        RETURNING job_id, kind, slug, workspace_root, state,
                                  payload_json, created_at, updated_at
                        """,
                        (JobState.RUNNING.value, now_iso, JobState.PENDING.value),
                    ).fetchone()
            except sqlite3.OperationalError as exc:
                logger.error("SQLite operational error (%s): %s", exc.sqlite_errorname, exc)
                raise
            return _row_to_job(row) if row is not None else None

    def transition_job(
        self,
        job_id: str,
        new_state: JobState,
        payload: dict[str, Any] | None = None,
    ) -> JobRecord:
        now = self._clock.now_utc()
        now_iso = now.isoformat()
        with contextlib.closing(self._connect()) as conn, self._immediate_transaction(conn):
            row = conn.execute(
                "SELECT * FROM saga_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown job_id: {job_id}")
            merged_payload = json.loads(row["payload_json"])
            if payload is not None:
                merged_payload.update(payload)
            conn.execute(
                """
                UPDATE saga_jobs
                SET state = ?, payload_json = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (new_state.value, json.dumps(merged_payload, sort_keys=True), now_iso, job_id),
            )
            return JobRecord(
                job_id=row["job_id"],
                kind=row["kind"],
                slug=row["slug"],
                workspace_root=Path(row["workspace_root"]),
                state=new_state,
                payload=merged_payload,
                created_at=datetime.fromisoformat(row["created_at"]),
                updated_at=now,
            )

    def get_job(self, job_id: str) -> JobRecord | None:
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM saga_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return _row_to_job(row) if row is not None else None

    def record_gate_approval(
        self,
        slug: str,
        gate: Literal["grill_1", "plan", "grill_2", "build", "zero_publish"],
        approved: bool,
        note: str = "",
    ) -> GateState:
        now = self._clock.now_utc()
        with contextlib.closing(self._connect()) as conn, self._immediate_transaction(conn):
            conn.execute(
                """
                INSERT INTO gate_approvals (slug, gate, approved, note, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(slug, gate) DO UPDATE SET
                    approved = excluded.approved,
                    note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (slug, gate, 1 if approved else 0, note, now.isoformat()),
            )
        return GateState(slug=slug, gate=gate, approved=approved, note=note, updated_at=now)

    def assert_stage_unlocked(self, slug: str, target_stage: str) -> None:
        normalized = target_stage.strip().lower()
        required: tuple[str, ...]
        if normalized in {"stage_2", "deep_research", "deep research"}:
            required = ("grill_1",)
        elif normalized in {"stage_6", "prd_handoff", "prd / issue handoff"}:
            required = ("grill_2", "build")
        else:
            required = ()

        if not required:
            return

        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT gate, approved FROM gate_approvals WHERE slug = ?",
                (slug,),
            ).fetchall()
        approved_gates = {row["gate"] for row in rows if bool(row["approved"])}
        missing = [g for g in required if g not in approved_gates]
        if missing:
            raise GateLockError(
                f"Stage '{target_stage}' locked for '{slug}'; missing approvals: {missing}"
            )
