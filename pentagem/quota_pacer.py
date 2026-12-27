"""Auto Quota Pacer with 15% reserve floor, Pro->Flash quarantine latch, and HITL tokens."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import secrets
import sqlite3
from collections.abc import Generator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from pentagem.nightly_ticket import VerifiedNightlyTicket
from pentagem.ports import ClockPort

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
_DEFAULT_BUSY_TIMEOUT_MS = 5000
_CACHE_SIZE_KIB = -64000
_MMAP_SIZE_BYTES = 268435456


@dataclass(frozen=True)
class QuotaEnvelope:
    """Derived daily compute budget from live Ultra CU balance."""

    live_cu_balance: float
    monthly_pool_cu: float
    reserve_floor_cu: float
    available_cu: float
    days_left: int
    daily_cu_budget: float


@dataclass(frozen=True)
class QuotaDecision:
    """Result of a quota check and reservation attempt."""

    allowed: bool
    reason: str
    reserved_cu: float = 0.0


class AutoQuotaPacer:
    """Dynamic Ultra CU pacer, rolling 24h telemetry ledger, and quarantine latch."""

    _RESERVE_RATIO = 0.15
    _QUARANTINE_BADGES = frozenset({"FLASH_DOWNGRADED", "QUOTA_COOLDOWN"})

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
                            CREATE TABLE IF NOT EXISTS quota_state (
                                id INTEGER PRIMARY KEY CHECK (id = 1),
                                quarantined INTEGER NOT NULL,
                                quarantine_reason TEXT NOT NULL,
                                updated_at TEXT NOT NULL
                            )
                            """
                        )
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO quota_state
                                (id, quarantined, quarantine_reason, updated_at)
                            VALUES (1, 0, '', '1970-01-01T00:00:00+00:00')
                            """
                        )
                        conn.execute(
                            """
                            CREATE TABLE IF NOT EXISTS confirmation_tokens (
                                token_hash TEXT PRIMARY KEY,
                                operation TEXT NOT NULL,
                                cwd TEXT NOT NULL,
                                request_hash TEXT NOT NULL,
                                expires_at TEXT NOT NULL,
                                consumed INTEGER NOT NULL DEFAULT 0
                            )
                            """
                        )
                        conn.execute(
                            """
                            CREATE TABLE IF NOT EXISTS telemetry_ledger (
                                id INTEGER PRIMARY KEY AUTOINCREMENT,
                                operation TEXT NOT NULL,
                                cost_cu REAL NOT NULL,
                                recorded_at TEXT NOT NULL
                            )
                            """
                        )
                        current_version = 1
                        conn.execute(f"PRAGMA user_version = {current_version};")

    def compute_envelope(
        self,
        live_cu_balance: float,
        days_left: int,
        monthly_pool_cu: float = 2000.0,
    ) -> QuotaEnvelope:
        reserve_floor_cu = monthly_pool_cu * self._RESERVE_RATIO
        available_cu = max(0.0, live_cu_balance - reserve_floor_cu)
        guarded_days = max(1, days_left)
        daily_cu_budget = available_cu / guarded_days
        return QuotaEnvelope(
            live_cu_balance=live_cu_balance,
            monthly_pool_cu=monthly_pool_cu,
            reserve_floor_cu=reserve_floor_cu,
            available_cu=available_cu,
            days_left=guarded_days,
            daily_cu_budget=daily_cu_budget,
        )

    def issue_confirmation_token(
        self,
        operation: str,
        cwd: Path,
        request_hash: str,
        ttl_seconds: int = 300,
    ) -> str:
        raw_token = secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        expires_at = (self._clock.now_utc() + timedelta(seconds=ttl_seconds)).isoformat()
        with contextlib.closing(self._connect()) as conn, self._immediate_transaction(conn):
            conn.execute(
                """
                INSERT INTO confirmation_tokens
                    (token_hash, operation, cwd, request_hash, expires_at, consumed)
                VALUES (?, ?, ?, ?, ?, 0)
                """,
                (token_hash, operation, str(cwd), request_hash, expires_at),
            )
        return raw_token

    def check_and_reserve(
        self,
        operation: str,
        cost_cu: float,
        badge_state: str,
        cwd: Path,
        request_hash: str,
        confirmation_token: str | None = None,
        nightly_ticket: VerifiedNightlyTicket | None = None,
    ) -> QuotaDecision:
        now = self._clock.now_utc()
        now_iso = now.isoformat()
        with contextlib.closing(self._connect()) as conn, self._immediate_transaction(conn):
            state = conn.execute(
                "SELECT quarantined, quarantine_reason FROM quota_state WHERE id = 1"
            ).fetchone()
            if state is not None and bool(state["quarantined"]):
                return QuotaDecision(allowed=False, reason=state["quarantine_reason"])

            if badge_state in self._QUARANTINE_BADGES:
                reason = (
                    "MODEL_DOWNGRADED" if badge_state == "FLASH_DOWNGRADED" else "QUOTA_COOLDOWN"
                )
                conn.execute(
                    """
                    UPDATE quota_state
                    SET quarantined = 1, quarantine_reason = ?, updated_at = ?
                    WHERE id = 1
                    """,
                    (reason, now_iso),
                )
                return QuotaDecision(allowed=False, reason=reason)

            if nightly_ticket is None:
                if not confirmation_token:
                    return QuotaDecision(allowed=False, reason="QUOTA_CONFIRMATION_REQUIRED")
                token_hash = hashlib.sha256(confirmation_token.encode("utf-8")).hexdigest()
                row = conn.execute(
                    """
                    SELECT operation, cwd, request_hash, expires_at, consumed
                    FROM confirmation_tokens
                    WHERE token_hash = ?
                    """,
                    (token_hash,),
                ).fetchone()
                if row is None or bool(row["consumed"]):
                    return QuotaDecision(allowed=False, reason="QUOTA_CONFIRMATION_REQUIRED")
                if (
                    row["operation"] != operation
                    or row["cwd"] != str(cwd)
                    or row["request_hash"] != request_hash
                    or datetime.fromisoformat(row["expires_at"]) <= now
                ):
                    return QuotaDecision(allowed=False, reason="QUOTA_CONFIRMATION_REQUIRED")
                consumed_row = conn.execute(
                    """
                    UPDATE confirmation_tokens
                    SET consumed = 1
                    WHERE token_hash = ? AND consumed = 0
                    RETURNING token_hash
                    """,
                    (token_hash,),
                ).fetchone()
                if consumed_row is None:
                    return QuotaDecision(allowed=False, reason="QUOTA_CONFIRMATION_REQUIRED")

            conn.execute(
                "INSERT INTO telemetry_ledger (operation, cost_cu, recorded_at) VALUES (?, ?, ?)",
                (operation, cost_cu, now_iso),
            )
        return QuotaDecision(allowed=True, reason="OK", reserved_cu=cost_cu)

    def record_telemetry(self, operation: str, cost_cu: float) -> None:
        """Append a verified/estimated CU telemetry entry into telemetry_ledger."""
        now = self._clock.now_utc()
        safe_cu = max(0.0, float(cost_cu))
        with contextlib.closing(self._connect()) as conn, self._immediate_transaction(conn):
            conn.execute(
                "INSERT INTO telemetry_ledger (operation, cost_cu, recorded_at) VALUES (?, ?, ?)",
                (str(operation), safe_cu, now.isoformat()),
            )

    def summarize_telemetry(self, window_hours: float = 24.0) -> dict[str, object]:
        """Summarize recorded CU burn inside the trailing ``window_hours`` window."""
        now = self._clock.now_utc()
        cutoff = now - timedelta(hours=max(0.0, float(window_hours)))
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT operation, cost_cu, recorded_at FROM telemetry_ledger ORDER BY id DESC"
            ).fetchall()
        total_cu = 0.0
        event_count = 0
        by_operation: dict[str, float] = {}
        for row in rows:
            try:
                ts = datetime.fromisoformat(str(row["recorded_at"]))
            except ValueError:
                continue
            if ts < cutoff:
                continue
            op = str(row["operation"])
            cu = float(row["cost_cu"])
            total_cu += cu
            event_count += 1
            by_operation[op] = round(by_operation.get(op, 0.0) + cu, 6)
        return {
            "window_hours": float(window_hours),
            "event_count": event_count,
            "total_cu": round(total_cu, 6),
            "by_operation": by_operation,
        }

    def reset_quarantine(self, reason: str) -> None:
        now = self._clock.now_utc()
        with contextlib.closing(self._connect()) as conn, self._immediate_transaction(conn):
            conn.execute(
                """
                UPDATE quota_state
                SET quarantined = 0, quarantine_reason = ?, updated_at = ?
                WHERE id = 1
                """,
                (reason, now.isoformat()),
            )
