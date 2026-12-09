"""Boundary ports for PentaGem (AI⁵) core services."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Protocol


class DpapiBackendPort(Protocol):
    """Port for Windows DPAPI protect/unprotect operations."""

    def protect(self, plaintext: bytes, entropy: bytes) -> bytes:
        """Encrypt plaintext bound to the given entropy."""
        ...

    def unprotect(self, ciphertext: bytes, entropy: bytes) -> bytes:
        """Decrypt ciphertext bound to the given entropy."""
        ...


class OAuthHttpPort(Protocol):
    """Port for OAuth HTTP form POST requests."""

    def post_form(
        self,
        url: str,
        data: Mapping[str, str],
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, Mapping[str, object]]:
        """Send an HTTP POST form request and return (status_code, json_body)."""
        ...


class BrowserLauncherPort(Protocol):
    """Port for launching an external browser process."""

    def launch(self, executable: str | Path, args: Sequence[str]) -> int:
        """Launch the browser executable with args and return the process PID."""
        ...


class ClockPort(Protocol):
    """Port for deterministic UTC time retrieval."""

    def now_utc(self) -> datetime:
        """Return the current timezone-aware UTC datetime."""
        ...
