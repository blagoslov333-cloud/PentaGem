"""Zero-OAuth Bidirectional Chunked Proxy Stream (4 MiB chunks, 45-min token refresh)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from pentagem.cas import NvmeCasStore, TtlClass
from pentagem.ports import ClockPort

CHUNK_SIZE_BYTES = 4 * 1024 * 1024  # 4 MiB
TOKEN_REFRESH_SECONDS = 2700  # 45 minutes

_FORBIDDEN_OAUTH_MARKERS = (
    "authorization",
    "bearer",
    "drive.file",
    "drive.mount(",
    "google.colab.auth",
    "ya29.",
    "gs://",
    "oauth_token",
)


class ZeroOAuthViolationError(RuntimeError):
    """Raised when an OAuth credential or paid GCS URI is detected in a proxy request."""


class ColabProxyStreamPort(Protocol):
    """Port for zero-OAuth chunked transfers over X-Colab-Runtime-Proxy-Token."""

    def upload_chunk(
        self,
        *,
        proxy_url: str,
        headers: dict[str, str],
        blob_key: str,
        chunk_index: int,
        data: bytes,
    ) -> None: ...

    def download_chunk(
        self,
        *,
        proxy_url: str,
        headers: dict[str, str],
        blob_key: str,
        offset: int,
        length: int,
    ) -> bytes: ...

    def get_blob_size(
        self,
        *,
        proxy_url: str,
        headers: dict[str, str],
        blob_key: str,
    ) -> int: ...


def validate_zero_oauth(headers: dict[str, str], payload_text: str = "") -> None:
    """Enforce zero Google/Drive/GCS OAuth credentials in proxy headers and payloads."""
    combined = (
        " ".join(f"{k}:{v}" for k, v in headers.items()) + " " + payload_text
    ).lower()
    for marker in _FORBIDDEN_OAUTH_MARKERS:
        if marker in combined:
            raise ZeroOAuthViolationError(
                f"Forbidden OAuth/GCS marker {marker!r} detected in proxy request"
            )


class ChunkedProxyStreamer:
    """Streams >100 MB blobs in 4 MiB chunks with proactive 45-minute token refresh."""

    def __init__(
        self,
        proxy_port: ColabProxyStreamPort,
        cas: NvmeCasStore,
        clock: ClockPort,
    ) -> None:
        self._proxy = proxy_port
        self._cas = cas
        self._clock = clock

    def _maybe_refresh_token(
        self,
        *,
        proxy_token: str,
        issued_at: datetime,
        refresh_fn: Callable[[], str],
    ) -> tuple[str, datetime]:
        elapsed = (self._clock.now_utc() - issued_at).total_seconds()
        if elapsed >= TOKEN_REFRESH_SECONDS:
            return refresh_fn(), self._clock.now_utc()
        return proxy_token, issued_at

    def stream_cas_in(
        self,
        *,
        cas_hash: str,
        proxy_url: str,
        proxy_token: str,
        token_issued_at: datetime,
        refresh_fn: Callable[[], str],
    ) -> tuple[int, str]:
        """Stream a CAS blob into the Colab runtime proxy in 4 MiB chunks."""
        blob_path = self._cas.get_blob(cas_hash)
        data = blob_path.read_bytes()
        total_chunks = max(1, (len(data) + CHUNK_SIZE_BYTES - 1) // CHUNK_SIZE_BYTES)
        tok = proxy_token
        issued = token_issued_at

        for idx in range(total_chunks):
            tok, issued = self._maybe_refresh_token(
                proxy_token=tok, issued_at=issued, refresh_fn=refresh_fn
            )
            headers = {"X-Colab-Runtime-Proxy-Token": tok}
            validate_zero_oauth(headers)
            start = idx * CHUNK_SIZE_BYTES
            chunk = data[start : start + CHUNK_SIZE_BYTES]
            self._proxy.upload_chunk(
                proxy_url=proxy_url,
                headers=headers,
                blob_key=cas_hash,
                chunk_index=idx,
                data=chunk,
            )
        return total_chunks, tok

    def stream_cas_out(
        self,
        *,
        blob_key: str,
        proxy_url: str,
        proxy_token: str,
        token_issued_at: datetime,
        refresh_fn: Callable[[], str],
        ttl_class: TtlClass = TtlClass.WORKING_BUS_30D,
    ) -> str:
        """Stream a blob from the Colab runtime proxy and seal SHA-256 in NvmeCasStore."""
        tok = proxy_token
        issued = token_issued_at
        headers = {"X-Colab-Runtime-Proxy-Token": tok}
        validate_zero_oauth(headers)
        total_size = self._proxy.get_blob_size(
            proxy_url=proxy_url, headers=headers, blob_key=blob_key
        )
        buf = bytearray()
        offset = 0
        while offset < total_size:
            tok, issued = self._maybe_refresh_token(
                proxy_token=tok, issued_at=issued, refresh_fn=refresh_fn
            )
            headers = {"X-Colab-Runtime-Proxy-Token": tok}
            validate_zero_oauth(headers)
            length = min(CHUNK_SIZE_BYTES, total_size - offset)
            chunk = self._proxy.download_chunk(
                proxy_url=proxy_url,
                headers=headers,
                blob_key=blob_key,
                offset=offset,
                length=length,
            )
            buf.extend(chunk)
            offset += len(chunk)

        raw = bytes(buf)
        expected_sha = hashlib.sha256(raw).hexdigest()
        record = self._cas.put_blob(raw, ttl_class)
        if record.sha256 != expected_sha:
            raise RuntimeError("CAS SHA-256 mismatch after stream_cas_out")
        return record.sha256
