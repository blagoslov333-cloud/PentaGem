"""Windows DPAPI secret store with per-purpose entropy and atomic storage."""

from __future__ import annotations

import ctypes
import hashlib
import os
import tempfile
from pathlib import Path
from typing import Any

from pentagem.ports import DpapiBackendPort


class SecretTamperError(Exception):
    """Raised when DPAPI unsealing fails due to tampering or wrong purpose."""


def _data_blob_cls() -> type[ctypes.Structure]:
    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_byte)),
        ]

    return _DataBlob


def _make_blob(data: bytes) -> tuple[Any, ctypes.Array[ctypes.c_byte]]:
    blob_cls = _data_blob_cls()
    buf = (ctypes.c_byte * len(data)).from_buffer_copy(data)
    blob = blob_cls(cbData=len(data), pbData=ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    return blob, buf


class WindowsDpapiBackend:
    """Production Windows crypt32.dll DPAPI backend."""

    _CRYPTPROTECT_UI_FORBIDDEN = 0x01

    def protect(self, plaintext: bytes, entropy: bytes) -> bytes:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        blob_cls = _data_blob_cls()
        in_blob, _in_buf = _make_blob(plaintext)
        ent_blob, _ent_buf = _make_blob(entropy)
        out_blob = blob_cls()

        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            None,
            ctypes.byref(ent_blob),
            None,
            None,
            self._CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise SecretTamperError("CryptProtectData failed")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)

    def unprotect(self, ciphertext: bytes, entropy: bytes) -> bytes:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        blob_cls = _data_blob_cls()
        in_blob, _in_buf = _make_blob(ciphertext)
        ent_blob, _ent_buf = _make_blob(entropy)
        out_blob = blob_cls()

        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            ctypes.byref(ent_blob),
            None,
            None,
            self._CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise SecretTamperError("CryptUnprotectData failed")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)


class DpapiSecretStore:
    """Seals and unseals secrets with per-purpose entropy and atomic disk writes."""

    def __init__(self, backend: DpapiBackendPort | None = None) -> None:
        self._backend: DpapiBackendPort = backend or WindowsDpapiBackend()

    @staticmethod
    def _derive_entropy(purpose: str) -> bytes:
        if not purpose:
            raise ValueError("purpose must be non-empty")
        return hashlib.sha256(f"pentagem:dpapi:v1:{purpose}".encode()).digest()

    def seal(self, plaintext: bytes, purpose: str) -> bytes:
        """Seal plaintext bytes bound to a specific purpose."""
        entropy = self._derive_entropy(purpose)
        return self._backend.protect(plaintext, entropy)

    def unseal(self, ciphertext: bytes, purpose: str) -> bytes:
        """Unseal ciphertext bytes, raising SecretTamperError on mismatch or corruption."""
        entropy = self._derive_entropy(purpose)
        try:
            return self._backend.unprotect(ciphertext, entropy)
        except SecretTamperError:
            raise
        except Exception as exc:
            raise SecretTamperError(f"Failed to unseal secret for purpose={purpose!r}") from exc

    def seal_to_file(self, path: Path, plaintext: bytes, purpose: str) -> None:
        """Atomically seal plaintext to disk using os.replace."""
        sealed = self.seal(plaintext, purpose)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp_dpapi_")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(sealed)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def unseal_from_file(self, path: Path, purpose: str) -> bytes:
        """Read and unseal ciphertext from disk."""
        return self.unseal(path.read_bytes(), purpose)
