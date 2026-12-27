"""Behavior-driven tests for Issue 004: Tri-Zone Drive Adapter & Second Brain Context Packs."""

from __future__ import annotations

import os
import sqlite3
import warnings
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pentagem.cas import NvmeCasStore, TtlClass
from pentagem.dlp import DlpScanner
from pentagem.dpapi import DpapiSecretStore
from pentagem.drive_adapter import DriveHttpPort, TriZoneDriveAdapter, ZoneBoundaryError
from pentagem.oauth import GooglePkceAuthManager, OAuthTokenRecord
from pentagem.second_brain import (
    MIN_SAFE_SQLITE_VERSION,
    SecondBrainIndexer,
    SecondBrainMirror,
    check_sqlite_version,
    sanitize_fts5_query,
)

settings.register_profile("dev", max_examples=25, deadline=None)
settings.register_profile("ci", max_examples=100, deadline=None)
settings.load_profile("ci" if os.environ.get("CI") else "dev")


class _FakeClock:
    def now_utc(self) -> datetime:
        return datetime(2026, 4, 1, 12, 0, 0, tzinfo=UTC)


class _FakeDpapi:
    def protect(self, plaintext: bytes, entropy: bytes) -> bytes:
        return plaintext[::-1]

    def unprotect(self, ciphertext: bytes, entropy: bytes) -> bytes:
        return ciphertext[::-1]


class _FakeOAuthHttp:
    def post_form(
        self,
        url: str,
        data: Mapping[str, str],
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, Mapping[str, object]]:
        return 200, {"access_token": "tok-fresh", "expires_in": 3600}


class _SpyDriveHttp(DriveHttpPort):
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        data: bytes | None = None,
    ) -> tuple[int, Mapping[str, Any]]:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers or {}),
                "params": dict(params or {}),
                "json_body": dict(json_body) if json_body is not None else None,
                "data": data,
            }
        )
        return 200, {"id": f"drive-file-{len(self.calls)}"}


def _make_auth(tmp_path: Path) -> GooglePkceAuthManager:
    token_path = tmp_path / "token.dpapi"
    auth = GooglePkceAuthManager(
        client_id="client-123",
        http=_FakeOAuthHttp(),
        secret_store=DpapiSecretStore(_FakeDpapi()),
        token_path=token_path,
        clock=_FakeClock(),
    )
    record = OAuthTokenRecord(
        access_token="tok-valid",
        refresh_token="ref-123",
        expires_at_utc=datetime(2026, 4, 1, 13, 0, 0, tzinfo=UTC),
        scopes=(
            "https://www.googleapis.com/auth/drive.appdata",
            "https://www.googleapis.com/auth/drive.file",
        ),
        quota_project="test-project",
    )
    auth._save_record(record)
    return auth


def test_trizone_drive_adapter_syncs_appdata_and_cas_bus(tmp_path: Path) -> None:
    http = _SpyDriveHttp()
    auth = _make_auth(tmp_path)
    cas = NvmeCasStore(tmp_path / "cas", dlp_scanner=DlpScanner(), clock=_FakeClock())
    adapter = TriZoneDriveAdapter(
        http=http,
        auth=auth,
        cas=cas,
        deliverable_root=tmp_path / "Penta_OS",
    )

    appdata_id = adapter.sync_appdata_json("state.json", {"version": 1})
    assert appdata_id == "drive-file-1"
    assert http.calls[0]["json_body"]["parents"] == ["appDataFolder"]

    blob = cas.put_blob(b"hello cas bus", TtlClass.WORKING_BUS_30D)
    bus_id = adapter.upload_cas_bus_blob(blob.sha256)
    assert bus_id == "drive-file-2"
    assert http.calls[1]["data"] == b"hello cas bus"
    assert "_pentagem_cas_bus" in str(http.calls[1]["json_body"])


def test_trizone_drive_adapter_ingests_command_center_without_drive_get(tmp_path: Path) -> None:
    http = _SpyDriveHttp()
    auth = _make_auth(tmp_path)
    cas = NvmeCasStore(tmp_path / "cas", dlp_scanner=DlpScanner(), clock=_FakeClock())
    deliverable_root = tmp_path / "Penta_OS"
    cc_dir = deliverable_root / "00_Command_Center"
    cc_dir.mkdir(parents=True)
    (cc_dir / "client_brief.md").write_text("# Client Brief\nBuild PentaGem.", encoding="utf-8")

    adapter = TriZoneDriveAdapter(
        http=http,
        auth=auth,
        cas=cas,
        deliverable_root=deliverable_root,
    )
    records = adapter.ingest_command_center_drops(cc_dir)

    assert len(records) == 1
    assert records[0].ttl_class == TtlClass.HUMAN_DELIVERABLE
    assert len(http.calls) == 0


def test_trizone_drive_adapter_rejects_forbidden_pentagem_ai5_path(tmp_path: Path) -> None:
    http = _SpyDriveHttp()
    auth = _make_auth(tmp_path)
    cas = NvmeCasStore(tmp_path / "cas", dlp_scanner=DlpScanner(), clock=_FakeClock())
    adapter = TriZoneDriveAdapter(
        http=http,
        auth=auth,
        cas=cas,
        deliverable_root=tmp_path / "Penta_OS",
    )

    forbidden = Path(r"G:\My Drive\PentaGem (AI⁵)\secret.md")
    with pytest.raises(ZoneBoundaryError):
        adapter.ingest_command_center_drops(forbidden)

    blob = cas.put_blob(b"deliverable", TtlClass.HUMAN_DELIVERABLE)
    with pytest.raises(ZoneBoundaryError):
        adapter.stage_deliverable(
            blob.sha256,
            r"..\..\PentaGem (AI⁵)\overwrite.md",
            zone="03_Deliverables",
        )


def test_second_brain_chunking_respects_word_and_utf8_caps(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    # Create 3 notes with multiple paragraphs and a fenced code block
    note1 = (
        "# Note 1\n\n" + ("word " * 120) + "\n\n```python\nx = 1\ny = 2\n```\n\n" + ("tail " * 60)
    )
    note2 = "# Note 2\n\n" + ("alpha " * 150)
    note3 = "# Note 3\n\n" + ("beta " * 150)
    (vault / "a.md").write_text(note1, encoding="utf-8")
    (vault / "b.md").write_text(note2, encoding="utf-8")
    (vault / "c.md").write_text(note3, encoding="utf-8")

    indexer = SecondBrainIndexer(tmp_path / "index.sqlite")
    indexer.refresh_index(vault)

    packs = indexer.compile_context_packs(
        vault,
        max_words_per_pack=200,
        max_utf8_bytes=2_000,
    )
    assert len(packs) >= 2
    for idx, pack in enumerate(packs, start=1):
        assert pack.pack_index == idx
        assert pack.total_packs == len(packs)
        assert pack.word_count <= 200
        assert pack.utf8_bytes <= 2_000
        # Ensure fenced code block is not split mid-fence
        assert pack.content.count("```") % 2 == 0


def test_second_brain_excludes_obsidian_churn_and_trash(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / ".trash").mkdir(parents=True)
    (vault / ".obsidian" / "workspace.json").write_text("{}", encoding="utf-8")
    (vault / ".obsidian" / "workspace-mobile.json").write_text("{}", encoding="utf-8")
    (vault / ".trash" / "deleted.md").write_text("# Deleted", encoding="utf-8")
    (vault / "valid.md").write_text("# Valid Note\n\nKeep me.", encoding="utf-8")

    indexer = SecondBrainIndexer(tmp_path / "index.sqlite")
    report = indexer.refresh_index(vault)
    assert report.total_indexed == 1
    assert report.added == ("valid.md",)

    mirror_root = tmp_path / "mirror"
    mirror = SecondBrainMirror()
    mirror_report = mirror.sync_delta(vault, mirror_root)
    assert mirror_report.copied == ("valid.md",)
    assert not (mirror_root / ".obsidian" / "workspace.json").exists()
    assert not (mirror_root / ".trash" / "deleted.md").exists()


def test_second_brain_pragmas_normal_sync_busy_timeout_and_foreign_keys(tmp_path: Path) -> None:
    indexer = SecondBrainIndexer(tmp_path / "pragmas.sqlite")
    try:
        conn = indexer._conn  # noqa: SLF001
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous;").fetchone()[0] == 1  # NORMAL (never OFF)
        assert conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
    finally:
        indexer.close()


def test_second_brain_sqlite_version_guard_and_advisory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert MIN_SAFE_SQLITE_VERSION == (3, 55, 0)

    safe_status = check_sqlite_version((3, 55, 0))
    assert safe_status.is_safe is True
    assert safe_status.advisory == ""

    old_status = check_sqlite_version((3, 49, 1))
    assert old_status.is_safe is False
    assert "3.55.0" in old_status.advisory
    assert "APSW" in old_status.advisory

    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 49, 1))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        indexer = SecondBrainIndexer(tmp_path / "warn.sqlite")
        indexer.close()
    assert any(issubclass(w.category, RuntimeWarning) and "APSW" in str(w.message) for w in caught)

    with pytest.raises(RuntimeError, match="3.55.0"):
        SecondBrainIndexer(tmp_path / "strict.sqlite", require_safe_sqlite=True)

    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 55, 0))
    ok_indexer = SecondBrainIndexer(tmp_path / "ok.sqlite", require_safe_sqlite=True)
    try:
        assert ok_indexer.sqlite_version_status.is_safe is True
    finally:
        ok_indexer.close()


def test_second_brain_fts5_search_and_adversarial_queries(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "alpha.md").write_text(
        "# Alpha\n\nC++ pointers and SQLite WAL safety.\n",
        encoding="utf-8",
    )
    (vault / "beta.md").write_text(
        "# Beta\n\nБългарски тест за FTS5 санитизация.\n",
        encoding="utf-8",
    )

    indexer = SecondBrainIndexer(tmp_path / "fts.sqlite")
    try:
        indexer.refresh_index(vault)
        assert indexer.search_notes("SQLite WAL") == ["alpha.md"]
        assert indexer.search_notes("Български санитизация") == ["beta.md"]

        adversarial = [
            'C++ "',
            '""',
            "((()))",
            "NOT OR AND NEAR/3",
            "rel_path:alpha -beta ^gamma *",
            '\x00"unclosed quote',
            'Български (тест) "C#"',
            "--- *** ::: {{{ }}}",
        ]
        for raw in adversarial:
            sanitized = sanitize_fts5_query(raw)
            assert isinstance(sanitized, str)
            res = indexer.search_notes(raw)
            assert isinstance(res, list)
    finally:
        indexer.close()


def test_second_brain_fts5_hypothesis_fuzz_zero_syntax_errors(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "doc.md").write_text("# Fuzz Doc\n\nHello C++ SQLite FTS5 world.\n", encoding="utf-8")

    indexer = SecondBrainIndexer(tmp_path / "fuzz.sqlite")
    indexer.refresh_index(vault)
    try:

        @given(raw_query=st.text(max_size=200))
        def _check_query(raw_query: str) -> None:
            hits = indexer.search_notes(raw_query)
            assert isinstance(hits, list)

        _check_query()
    finally:
        indexer.close()
