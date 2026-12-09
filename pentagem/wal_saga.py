"""Crash-safe SQLite WAL saga coordinator and Double-Grill stage lock store."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pentagem.ports import ClockPort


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


class WalSagaStore:
    """SQLite WAL-mode saga store with atomic transitions and Double-Grill locks."""

    def __init__(self, db_path: Path, clock: ClockPort) -> None:
        self._db_path = db_path
        self._clock = clock
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=30.0, isolation_level="IMMEDIATE")
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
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
                );
                CREATE TABLE IF NOT EXISTS gate_approvals (
                    slug TEXT NOT NULL,
                    gate TEXT NOT NULL,
                    approved INTEGER NOT NULL,
                    note TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (slug, gate)
                );
                """
            )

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
        with self._connect() as conn:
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

    def transition_job(
        self,
        job_id: str,
        new_state: JobState,
        payload: dict[str, Any] | None = None,
    ) -> JobRecord:
        now = self._clock.now_utc()
        now_iso = now.isoformat()
        with self._connect() as conn:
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
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM saga_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                return None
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

    def record_gate_approval(
        self,
        slug: str,
        gate: Literal["grill_1", "plan", "grill_2", "build", "zero_publish"],
        approved: bool,
        note: str = "",
    ) -> GateState:
        now = self._clock.now_utc()
        with self._connect() as conn:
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

        with self._connect() as conn:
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
