"""Byte-level Stage-2A Secret & DLP Scanner."""

from __future__ import annotations

import fnmatch
import math
import re
from dataclasses import dataclass
from pathlib import Path

_FORBIDDEN_SEGMENT_GLOBS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "credentials.json",
    "*token*.json",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    ".ssh",
    ".aws",
    ".trigem",
)

_PEM_HEADER_RE = re.compile(rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")
_OAUTH_BEARER_RE = re.compile(rb"Bearer\s+[A-Za-z0-9\-._~+/]+=*")
_GOOGLE_API_KEY_RE = re.compile(rb"AIza[0-9A-Za-z\-_]{20,}")
_GOOGLE_REFRESH_RE = re.compile(rb"1//[0-9A-Za-z\-_]{20,}")
_HIGH_ENTROPY_TOKEN_RE = re.compile(rb"[A-Za-z0-9+/=_\-]{40,}")


@dataclass(frozen=True)
class DlpScanResult:
    """Result of scanning a path and raw bytes for Stage-2A secrets."""

    allowed: bool
    code: str
    reason: str
    matched_rule: str | None = None


def _shannon_entropy(sample: bytes) -> float:
    if not sample:
        return 0.0
    counts: dict[int, int] = {}
    for byte in sample:
        counts[byte] = counts.get(byte, 0) + 1
    length = len(sample)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


class DlpScanner:
    """Inspects path segments and raw payload bytes before CAS sealing."""

    def scan_path_and_bytes(self, path: Path | None, data: bytes) -> DlpScanResult:
        """Return DLP_BLOCKED if path or payload matches Stage-2A secret rules."""
        if path is not None:
            path_result = self._scan_path(path)
            if not path_result.allowed:
                return path_result

        return self._scan_bytes(data)

    def _scan_path(self, path: Path) -> DlpScanResult:
        normalized = path.as_posix().lower()
        if "/.gemini/config/config.json" in normalized or normalized.endswith(
            ".gemini/config/config.json"
        ):
            return DlpScanResult(
                allowed=False,
                code="DLP_BLOCKED",
                reason="forbidden .gemini/config/config.json path",
                matched_rule="path:.gemini/config/config.json",
            )

        for part in path.parts:
            lowered = part.lower()
            if lowered in {"", "/", "\\"}:
                continue
            for pattern in _FORBIDDEN_SEGMENT_GLOBS:
                if fnmatch.fnmatch(lowered, pattern):
                    return DlpScanResult(
                        allowed=False,
                        code="DLP_BLOCKED",
                        reason=f"forbidden path segment: {part}",
                        matched_rule=f"path:{pattern}",
                    )
        return DlpScanResult(allowed=True, code="ALLOWED", reason="path clean")

    def _scan_bytes(self, data: bytes) -> DlpScanResult:
        checks: tuple[tuple[str, re.Pattern[bytes]], ...] = (
            ("pem_private_key", _PEM_HEADER_RE),
            ("oauth_bearer_token", _OAUTH_BEARER_RE),
            ("google_api_key", _GOOGLE_API_KEY_RE),
            ("google_refresh_token", _GOOGLE_REFRESH_RE),
        )
        for rule_name, pattern in checks:
            if pattern.search(data):
                return DlpScanResult(
                    allowed=False,
                    code="DLP_BLOCKED",
                    reason=f"secret pattern detected: {rule_name}",
                    matched_rule=f"bytes:{rule_name}",
                )

        # High-entropy secret block check (skip large uniform/binary-like buffers)
        if len(data) <= 65536:
            for match in _HIGH_ENTROPY_TOKEN_RE.finditer(data):
                token = match.group(0)
                if len(set(token)) >= 16 and _shannon_entropy(token) >= 4.5:
                    return DlpScanResult(
                        allowed=False,
                        code="DLP_BLOCKED",
                        reason="high-entropy secret block detected",
                        matched_rule="bytes:high_entropy",
                    )

        return DlpScanResult(allowed=True, code="ALLOWED", reason="payload clean")
