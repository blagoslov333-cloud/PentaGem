"""DPAPI-signed Nightly Quota Ticket manager for unattended 02:00 AFK queues."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from pentagem.dpapi import DpapiSecretStore, SecretTamperError
from pentagem.ports import ClockPort


class NightlyTicketTamperError(Exception):
    """Raised when nightly_queue.yaml is unsigned, tampered, or expired."""


@dataclass(frozen=True)
class VerifiedNightlyTicket:
    """Verified DPAPI-signed nightly queue ticket."""

    queue_path: Path
    max_jobs: int
    expires_at: datetime
    jobs: tuple[dict[str, Any], ...]
    digest_hex: str


class NightlyTicketManager:
    """Signs and verifies nightly_queue.yaml using DPAPI-sealed SHA-256 digests."""

    _PURPOSE_PREFIX = "nightly_ticket:"

    def __init__(self, dpapi_store: DpapiSecretStore, clock: ClockPort) -> None:
        self._dpapi_store = dpapi_store
        self._clock = clock

    def _purpose_for(self, queue_path: Path) -> str:
        return f"{self._PURPOSE_PREFIX}{queue_path.name}"

    @staticmethod
    def _sig_path(queue_path: Path) -> Path:
        return queue_path.with_suffix(queue_path.suffix + ".sig")

    def sign_queue(self, queue_path: Path) -> Path:
        if not queue_path.exists():
            raise NightlyTicketTamperError(f"Queue file not found: {queue_path}")
        raw = queue_path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        sig_path = self._sig_path(queue_path)
        self._dpapi_store.seal_to_file(
            sig_path,
            digest.encode("utf-8"),
            self._purpose_for(queue_path),
        )
        return sig_path

    def verify_queue(self, queue_path: Path) -> VerifiedNightlyTicket:
        sig_path = self._sig_path(queue_path)
        if not queue_path.exists() or not sig_path.exists():
            raise NightlyTicketTamperError("Missing nightly_queue.yaml or its .sig receipt")

        raw = queue_path.read_bytes()
        actual_digest = hashlib.sha256(raw).hexdigest()
        try:
            sealed_digest = self._dpapi_store.unseal_from_file(
                sig_path, self._purpose_for(queue_path)
            ).decode("utf-8").strip()
        except (FileNotFoundError, SecretTamperError) as exc:
            raise NightlyTicketTamperError("DPAPI signature verification failed") from exc

        if actual_digest != sealed_digest:
            raise NightlyTicketTamperError("nightly_queue.yaml digest mismatch (tampered)")

        data = yaml.safe_load(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise NightlyTicketTamperError("Invalid nightly_queue.yaml structure")

        max_jobs = int(data.get("max_jobs", 0))
        if max_jobs <= 0:
            raise NightlyTicketTamperError("nightly_queue.yaml max_jobs must be > 0")

        expires_raw = data.get("expires_at")
        if not expires_raw:
            raise NightlyTicketTamperError("nightly_queue.yaml missing expires_at")
        expires_at = datetime.fromisoformat(str(expires_raw))
        if expires_at <= self._clock.now_utc():
            raise NightlyTicketTamperError("nightly_queue.yaml ticket expired")

        jobs_raw = data.get("jobs") or []
        if not isinstance(jobs_raw, list):
            raise NightlyTicketTamperError("nightly_queue.yaml jobs must be a list")

        return VerifiedNightlyTicket(
            queue_path=queue_path,
            max_jobs=max_jobs,
            expires_at=expires_at,
            jobs=tuple(jobs_raw),
            digest_hex=actual_digest,
        )
