"""Cache-Before-Gate .trigem_assets/ manifest & bridge_asset_lookup service."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pentagem.cas import CasBlobRecord, NvmeCasStore
from pentagem.envelopes import BridgeResultEnvelope
from pentagem.ports import ClockPort


@dataclass(frozen=True)
class AssetManifestEntry:
    """Single entry in <workspace>/.trigem_assets/manifest.json."""

    request_hash: str
    tool: str
    sha256: str
    rel_artifact_path: str
    citations: tuple[dict[str, object], ...]
    recorded_at_utc: str


class _SystemClock:
    def now_utc(self) -> datetime:
        return datetime.now(UTC)


def _atomic_write_json(target: Path, payload: dict[str, object]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, sort_keys=True, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".manifest_", suffix=".tmp")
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


class AssetCacheService:
    """Manages <workspace>/.trigem_assets/manifest.json and Cache-Before-Gate lookups."""

    def __init__(
        self,
        cas_store: NvmeCasStore,
        clock: ClockPort | None = None,
    ) -> None:
        self._cas = cas_store
        self._clock: ClockPort = clock or _SystemClock()

    @staticmethod
    def compute_request_hash(tool: str, params: dict[str, object]) -> str:
        """Compute deterministic SHA-256 request_hash for a tool invocation."""
        canonical = json.dumps({"tool": tool, "params": params}, sort_keys=True).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    @staticmethod
    def _manifest_path(workspace_root: Path) -> Path:
        return workspace_root / ".trigem_assets" / "manifest.json"

    def _load_manifest(self, workspace_root: Path) -> dict[str, dict[str, object]]:
        path = self._manifest_path(workspace_root)
        if not path.is_file():
            return {}
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}

    def record_asset(
        self,
        workspace_root: Path,
        request_hash: str,
        tool: str,
        cas_record: CasBlobRecord,
        rel_artifact_path: str,
        citations: list[dict[str, object]] | None = None,
    ) -> AssetManifestEntry:
        """Record a CAS-sealed asset in <workspace>/.trigem_assets/manifest.json."""
        now_iso = self._clock.now_utc().isoformat()
        cite_tuple = tuple(citations or ())
        manifest = self._load_manifest(workspace_root)
        manifest[request_hash] = {
            "request_hash": request_hash,
            "tool": tool,
            "sha256": cas_record.sha256,
            "rel_artifact_path": rel_artifact_path,
            "citations": list(cite_tuple),
            "recorded_at_utc": now_iso,
        }
        _atomic_write_json(self._manifest_path(workspace_root), manifest)
        return AssetManifestEntry(
            request_hash=request_hash,
            tool=tool,
            sha256=cas_record.sha256,
            rel_artifact_path=rel_artifact_path,
            citations=cite_tuple,
            recorded_at_utc=now_iso,
        )

    def lookup(
        self,
        request_hash: str | None,
        sha256: str | None,
        tool: str | None,
        job_id: str | None,
        include_queue: bool,
        limit: int,
        workspace_root: Path,
    ) -> BridgeResultEnvelope:
        """Perform <= 500 ms Cache-Before-Gate lookup in .trigem_assets/manifest.json."""
        manifest = self._load_manifest(workspace_root)
        match: dict[str, object] | None = None

        if request_hash and request_hash in manifest:
            match = manifest[request_hash]
        elif sha256:
            for entry in manifest.values():
                if entry.get("sha256") == sha256:
                    match = entry
                    break

        if match is None:
            return BridgeResultEnvelope(
                status="CACHE_MISS",
                tool=tool or "bridge_asset_lookup",
                request_hash=request_hash or "",
                zero_paid_api_cost=False,
                metadata={"job_id": job_id, "include_queue": include_queue, "limit": limit},
            )

        matched_sha = str(match["sha256"])
        return BridgeResultEnvelope(
            status="CACHE_HIT",
            tool=str(match.get("tool") or tool or "bridge_asset_lookup"),
            request_hash=str(match["request_hash"]),
            sha256=matched_sha,
            artifact_path=str(match["rel_artifact_path"]),
            cas_hash=matched_sha,
            zero_paid_api_cost=True,
            citations=tuple(match.get("citations", [])),  # type: ignore[arg-type]
            metadata={"recorded_at_utc": match.get("recorded_at_utc")},
        )
