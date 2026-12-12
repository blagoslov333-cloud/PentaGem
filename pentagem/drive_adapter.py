"""Tri-Zone Google Drive REST v3 + local Command Center ingestion adapter."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, Protocol

from pentagem.cas import CasBlobRecord, NvmeCasStore, TtlClass
from pentagem.oauth import GooglePkceAuthManager

_DRIVE_FILES_URL = "https://www.googleapis.com/upload/drive/v3/files"
_SCOPE_APPDATA = "https://www.googleapis.com/auth/drive.appdata"
_SCOPE_FILE = "https://www.googleapis.com/auth/drive.file"


class ZoneBoundaryError(PermissionError):
    """Raised when an operation targets a forbidden Drive zone such as PentaGem (AI⁵)."""


class DriveHttpPort(Protocol):
    """Port for Google Drive REST v3 HTTP requests."""

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        data: bytes | None = None,
    ) -> tuple[int, Mapping[str, Any]]:
        """Execute an HTTP request and return (status_code, json_body)."""
        ...


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.tmp.{os.getpid()}")
    tmp_path.write_bytes(data)
    os.replace(tmp_path, target)


class TriZoneDriveAdapter:
    """Isolates drive.appdata, _pentagem_cas_bus, and G:\\My Drive\\Penta_OS\\."""

    def __init__(
        self,
        http: DriveHttpPort,
        auth: GooglePkceAuthManager,
        cas: NvmeCasStore,
        deliverable_root: Path = Path(r"G:\My Drive\Penta_OS"),
        forbidden_root: Path = Path(r"G:\My Drive\PentaGem (AI⁵)"),
    ) -> None:
        self._http = http
        self._auth = auth
        self._cas = cas
        self._deliverable_root = deliverable_root
        self._forbidden_root = forbidden_root

    def _assert_not_forbidden(self, path: Path) -> None:
        """Reject any path targeting the forbidden architecture folder before touching disk."""
        raw_norm = os.path.normcase(os.path.normpath(str(path))).replace("\\", "/").lower()
        forb_norm = (
            os.path.normcase(os.path.normpath(str(self._forbidden_root)))
            .replace("\\", "/")
            .lower()
        )
        if raw_norm == forb_norm or raw_norm.startswith(forb_norm + "/"):
            raise ZoneBoundaryError(f"Forbidden zone access rejected: {path}")
        if "pentagem (ai⁵)" in raw_norm:
            raise ZoneBoundaryError(f"Forbidden zone access rejected: {path}")

    def sync_appdata_json(self, name: str, payload: dict[str, Any]) -> str:
        """Sync machine metadata JSON exclusively into drive.appdata."""
        headers = self._auth.get_access_token([_SCOPE_APPDATA]).as_dict()
        body_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        status, resp = self._http.request(
            method="POST",
            url=_DRIVE_FILES_URL,
            headers=headers,
            params={"uploadType": "multipart", "spaces": "appDataFolder"},
            json_body={
                "name": name,
                "parents": ["appDataFolder"],
                "mimeType": "application/json",
            },
            data=body_bytes,
        )
        if status >= 400:
            raise RuntimeError(f"Drive appdata sync failed with status {status}: {resp}")
        return str(resp["id"])

    def upload_cas_bus_blob(self, cas_hash: str) -> str:
        """Upload a sealed CAS blob strictly into Stream-only _pentagem_cas_bus."""
        blob_path = self._cas.get_blob(cas_hash)
        data = blob_path.read_bytes()
        headers = self._auth.get_access_token([_SCOPE_FILE]).as_dict()
        status, resp = self._http.request(
            method="POST",
            url=_DRIVE_FILES_URL,
            headers=headers,
            params={"uploadType": "multipart"},
            json_body={
                "name": cas_hash,
                "parents": ["_pentagem_cas_bus"],
                "mimeType": "application/octet-stream",
            },
            data=data,
        )
        if status >= 400:
            raise RuntimeError(f"Drive CAS bus upload failed with status {status}: {resp}")
        return str(resp["id"])

    def stage_deliverable(
        self,
        cas_hash: str,
        rel_name: str,
        zone: Literal["00_Command_Center", "03_Deliverables"],
    ) -> Path:
        """Stage a CAS blob into canonical ASCII Penta_OS deliverable zones."""
        zone_dir = self._deliverable_root / zone
        target = Path(os.path.normpath(str(zone_dir / rel_name)))
        self._assert_not_forbidden(target)
        blob_path = self._cas.get_blob(cas_hash)
        _atomic_write_bytes(target, blob_path.read_bytes())
        return target

    def ingest_command_center_drops(self, command_center_dir: Path) -> list[CasBlobRecord]:
        """Read user-dropped files locally read-only through DlpScanner -> NvmeCasStore."""
        self._assert_not_forbidden(command_center_dir)
        if not command_center_dir.is_dir():
            return []

        records: list[CasBlobRecord] = []
        for entry in sorted(command_center_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_file() or entry.name.startswith("."):
                continue
            self._assert_not_forbidden(entry)
            data = entry.read_bytes()
            record = self._cas.put_blob(
                data=data,
                ttl_class=TtlClass.HUMAN_DELIVERABLE,
                source_path=entry,
            )
            records.append(record)
        return records
