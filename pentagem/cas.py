"""Immutable SHA-256 NVMe Content-Addressable Storage (CAS) with lease-aware LRU."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from pentagem.dlp import DlpScanner, DlpScanResult
from pentagem.ports import ClockPort


class TtlClass(StrEnum):
    """Canonical retention classes for CAS blobs (ordered by retention strength)."""

    EPHEMERAL_24H = "EPHEMERAL_24H"
    WORKING_BUS_30D = "WORKING_BUS_30D"
    HUMAN_DELIVERABLE = "HUMAN_DELIVERABLE"
    VAULT_PERMANENT = "VAULT_PERMANENT"


_TTL_RANK: dict[TtlClass, int] = {
    TtlClass.EPHEMERAL_24H: 1,
    TtlClass.WORKING_BUS_30D: 2,
    TtlClass.HUMAN_DELIVERABLE: 3,
    TtlClass.VAULT_PERMANENT: 4,
}

_PROTECTED_TTLS: frozenset[TtlClass] = frozenset(
    {TtlClass.HUMAN_DELIVERABLE, TtlClass.VAULT_PERMANENT}
)


class DlpBlockedError(PermissionError):
    """Raised when Stage-2A DLP blocks a path or payload prior to CAS write."""

    def __init__(self, result: DlpScanResult) -> None:
        super().__init__(f"{result.code}: {result.reason}")
        self.result = result


@dataclass(frozen=True)
class CasBlobRecord:
    """Metadata record for a sealed CAS blob."""

    sha256: str
    size_bytes: int
    ttl_class: TtlClass
    blob_path: Path
    created_at_utc: str
    last_accessed_utc: str
    leases: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvictionReport:
    """Summary of a lease-aware LRU eviction pass."""

    evicted_count: int
    reclaimed_bytes: int
    remaining_bytes: int
    evicted_sha256s: tuple[str, ...]


class _SystemClock:
    def now_utc(self) -> datetime:
        return datetime.now(UTC)


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".cas_", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


class NvmeCasStore:
    """Local NVMe SHA-256 CAS store with Stage-2A DLP gate and lease-aware LRU."""

    def __init__(
        self,
        root_dir: Path,
        clock: ClockPort | None = None,
        dlp_scanner: DlpScanner | None = None,
    ) -> None:
        self._root = root_dir
        self._blobs_dir = root_dir / "blobs"
        self._index_path = root_dir / "index.json"
        self._clock: ClockPort = clock or _SystemClock()
        self._dlp = dlp_scanner or DlpScanner()

    def _blob_path(self, sha256: str) -> Path:
        return self._blobs_dir / sha256

    def _load_index(self) -> dict[str, dict[str, object]]:
        if not self._index_path.is_file():
            return {}
        raw = json.loads(self._index_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}

    def _save_index(self, index: dict[str, dict[str, object]]) -> None:
        payload = json.dumps(index, sort_keys=True, indent=2).encode("utf-8")
        _atomic_write_bytes(self._index_path, payload)

    def put_blob(
        self,
        data: bytes,
        ttl_class: TtlClass,
        lease_id: str | None = None,
        source_path: Path | None = None,
    ) -> CasBlobRecord:
        """Scan via Stage-2A DLP, then atomically seal bytes under SHA-256."""
        scan = self._dlp.scan_path_and_bytes(source_path, data)
        if not scan.allowed:
            raise DlpBlockedError(scan)

        sha256 = hashlib.sha256(data).hexdigest()
        blob_path = self._blob_path(sha256)
        now_iso = self._clock.now_utc().isoformat()

        if not blob_path.is_file():
            _atomic_write_bytes(blob_path, data)

        index = self._load_index()
        existing = index.get(sha256)
        if existing is not None:
            existing_ttl = TtlClass(str(existing["ttl_class"]))
            promoted_ttl = (
                ttl_class if _TTL_RANK[ttl_class] > _TTL_RANK[existing_ttl] else existing_ttl
            )
            leases = list(existing.get("leases", []))  # type: ignore[arg-type]
            if lease_id and lease_id not in leases:
                leases.append(lease_id)
            created_at = str(existing["created_at_utc"])
        else:
            promoted_ttl = ttl_class
            leases = [lease_id] if lease_id else []
            created_at = now_iso

        entry: dict[str, object] = {
            "sha256": sha256,
            "size_bytes": len(data),
            "ttl_class": promoted_ttl.value,
            "created_at_utc": created_at,
            "last_accessed_utc": now_iso,
            "leases": leases,
        }
        index[sha256] = entry
        self._save_index(index)

        return CasBlobRecord(
            sha256=sha256,
            size_bytes=len(data),
            ttl_class=promoted_ttl,
            blob_path=blob_path,
            created_at_utc=created_at,
            last_accessed_utc=now_iso,
            leases=tuple(leases),
        )

    def get_blob(self, sha256: str) -> Path:
        """Return the path to a sealed CAS blob, updating last_accessed_utc."""
        blob_path = self._blob_path(sha256)
        if not blob_path.is_file():
            raise FileNotFoundError(f"CAS blob not found: {sha256}")

        index = self._load_index()
        if sha256 in index:
            index[sha256]["last_accessed_utc"] = self._clock.now_utc().isoformat()
            self._save_index(index)
        return blob_path

    def acquire_lease(self, sha256: str, lease_id: str) -> None:
        """Attach an active lease_id to protect a blob from LRU eviction."""
        index = self._load_index()
        if sha256 not in index:
            raise FileNotFoundError(f"CAS blob not found: {sha256}")
        leases = list(index[sha256].get("leases", []))  # type: ignore[arg-type]
        if lease_id not in leases:
            leases.append(lease_id)
            index[sha256]["leases"] = leases
            self._save_index(index)

    def release_lease(self, sha256: str, lease_id: str) -> None:
        """Remove an active lease_id from a blob."""
        index = self._load_index()
        if sha256 not in index:
            raise FileNotFoundError(f"CAS blob not found: {sha256}")
        leases = [lid for lid in index[sha256].get("leases", []) if lid != lease_id]  # type: ignore[attr-defined]
        index[sha256]["leases"] = leases
        self._save_index(index)

    def evict_lru(self, max_bytes: int = 25 * 1024**3) -> EvictionReport:
        """Evict oldest unleased EPHEMERAL_24H/WORKING_BUS_30D blobs above max_bytes."""
        index = self._load_index()
        total_bytes = sum(int(item["size_bytes"]) for item in index.values())  # type: ignore[arg-type]
        if total_bytes <= max_bytes:
            return EvictionReport(
                evicted_count=0,
                reclaimed_bytes=0,
                remaining_bytes=total_bytes,
                evicted_sha256s=(),
            )

        candidates = [
            item
            for item in index.values()
            if not item.get("leases")
            and TtlClass(str(item["ttl_class"])) not in _PROTECTED_TTLS
        ]
        candidates.sort(key=lambda item: str(item["last_accessed_utc"]))

        evicted: list[str] = []
        reclaimed = 0
        for item in candidates:
            if total_bytes <= max_bytes:
                break
            sha = str(item["sha256"])
            size = int(item["size_bytes"])  # type: ignore[arg-type]
            self._blob_path(sha).unlink(missing_ok=True)
            index.pop(sha, None)
            total_bytes -= size
            reclaimed += size
            evicted.append(sha)

        if evicted:
            self._save_index(index)

        return EvictionReport(
            evicted_count=len(evicted),
            reclaimed_bytes=reclaimed,
            remaining_bytes=total_bytes,
            evicted_sha256s=tuple(evicted),
        )
