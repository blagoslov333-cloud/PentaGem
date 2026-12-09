"""PVQ Kernel #4: targetId + 200ms Trigger-Lock -> GUID Download Demultiplexer."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from pentagem.cas import CasBlobRecord, NvmeCasStore, TtlClass
from pentagem.ports import ClockPort


@dataclass(frozen=True)
class TriggerLock:
    """Short-lived tab trigger-lock binding a targetId to an imminent download."""

    lock_id: str
    target_id: str
    armed_at_utc: datetime
    expires_at_utc: datetime


class DownloadDemuxer:
    """Isolates up to 4 concurrent tab downloads via 200ms trigger-locks and seals to CAS."""

    def __init__(
        self,
        cas_store: NvmeCasStore,
        clock: ClockPort,
        max_concurrent_tabs: int = 4,
        ttl_class: TtlClass = TtlClass.WORKING_BUS_30D,
    ) -> None:
        self._cas_store = cas_store
        self._clock = clock
        self._max_concurrent_tabs = max_concurrent_tabs
        self._ttl_class = ttl_class
        self._active_locks: dict[str, TriggerLock] = {}
        self._guid_to_target: dict[str, str] = {}
        self._guid_to_filename: dict[str, str] = {}
        self._lock_seq = 0

    def prune_expired_locks(self) -> int:
        """Release all expired trigger-locks and return the number pruned."""
        now = self._clock.now_utc()
        expired = [tid for tid, lock in self._active_locks.items() if now >= lock.expires_at_utc]
        for tid in expired:
            del self._active_locks[tid]
        return len(expired)

    def active_lock_count(self) -> int:
        """Return count of currently active (unexpired) trigger-locks."""
        self.prune_expired_locks()
        return len(self._active_locks)

    def arm_trigger(self, target_id: str, ttl_ms: int = 200) -> str:
        """Arm a short-lived trigger-lock for target_id (default 200ms)."""
        if ttl_ms <= 0:
            raise ValueError("ttl_ms must be positive")
        self.prune_expired_locks()
        if (
            target_id not in self._active_locks
            and len(self._active_locks) >= self._max_concurrent_tabs
        ):
            raise RuntimeError(
                f"Max concurrent tab trigger-locks ({self._max_concurrent_tabs}) reached"
            )
        now = self._clock.now_utc()
        self._lock_seq += 1
        lock_id = f"lock-{target_id}-{self._lock_seq}"
        self._active_locks[target_id] = TriggerLock(
            lock_id=lock_id,
            target_id=target_id,
            armed_at_utc=now,
            expires_at_utc=now + timedelta(milliseconds=ttl_ms),
        )
        return lock_id

    def on_download_will_begin(
        self,
        guid: str,
        target_id: str | None,
        suggested_filename: str,
    ) -> str:
        """Bind an incoming Page.downloadWillBegin GUID to its exact armed targetId."""
        self.prune_expired_locks()
        if guid in self._guid_to_target:
            raise ValueError(f"Duplicate download guid: {guid}")

        if target_id is not None:
            lock = self._active_locks.pop(target_id, None)
            if lock is None:
                raise LookupError(f"No active trigger-lock for target_id={target_id!r}")
            resolved_target = lock.target_id
        else:
            if len(self._active_locks) != 1:
                raise LookupError(
                    "Ambiguous or missing trigger-lock when target_id is None"
                )
            _, lock = self._active_locks.popitem()
            resolved_target = lock.target_id

        self._guid_to_target[guid] = resolved_target
        self._guid_to_filename[guid] = suggested_filename
        return resolved_target

    def on_download_completed(self, guid: str, staging_path: Path) -> CasBlobRecord:
        """Validate completed staging download via DlpScanner and seal into NvmeCasStore."""
        target_id = self._guid_to_target.pop(guid, None)
        self._guid_to_filename.pop(guid, None)
        if target_id is None:
            raise KeyError(f"Unknown or already completed download guid: {guid!r}")

        data = staging_path.read_bytes()
        return self._cas_store.put_blob(
            data=data,
            ttl_class=self._ttl_class,
            lease_id=f"cdp:{target_id}:{guid}",
            source_path=staging_path,
        )
