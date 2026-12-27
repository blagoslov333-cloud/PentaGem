"""Sub-100ms incremental Second Brain indexer, Context Pack compiler, and Vault mirror."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

MIN_SAFE_SQLITE_VERSION: tuple[int, int, int] = (3, 55, 0)
_DEFAULT_BUSY_TIMEOUT_MS = 5000
_FTS_TOKEN_RE = re.compile(r"[^\W_]+", flags=re.UNICODE)


@dataclass(frozen=True, slots=True)
class SqliteVersionStatus:
    """Result of validating runtime SQLite against the minimum safe FTS5 version."""

    version: str
    version_info: tuple[int, int, int]
    min_required: tuple[int, int, int]
    is_safe: bool
    advisory: str


def check_sqlite_version(
    version_info: tuple[int, int, int] | None = None,
) -> SqliteVersionStatus:
    """Check whether runtime SQLite meets the >= 3.55.0 FTS5 safety baseline."""
    raw_info = sqlite3.sqlite_version_info if version_info is None else version_info
    normalized = (int(raw_info[0]), int(raw_info[1]), int(raw_info[2]))
    version_str = f"{normalized[0]}.{normalized[1]}.{normalized[2]}"
    is_safe = normalized >= MIN_SAFE_SQLITE_VERSION
    if is_safe:
        advisory = ""
    else:
        min_str = ".".join(str(part) for part in MIN_SAFE_SQLITE_VERSION)
        advisory = (
            f"SQLite {version_str} is below minimum safe FTS5 version {min_str} "
            "(CVE-2026-119374 fts5DoSecureDelete overflow in <3.54.0 and "
            "sqlite3Fts5ExprAnd memory leak in <3.55.0). "
            "Upgrade Python/SQLite or use APSW bundled with SQLite >= 3.55.0."
        )
    return SqliteVersionStatus(
        version=version_str,
        version_info=normalized,
        min_required=MIN_SAFE_SQLITE_VERSION,
        is_safe=is_safe,
        advisory=advisory,
    )


def sanitize_fts5_query(raw_query: str, *, max_tokens: int = 32) -> str:
    """Convert arbitrary untrusted Unicode text into a syntax-safe FTS5 MATCH query."""
    if not raw_query or max_tokens <= 0:
        return ""
    cleaned = raw_query.encode("utf-8", errors="ignore").decode("utf-8")
    cleaned = "".join(" " if ord(ch) < 32 else ch for ch in cleaned)
    tokens = _FTS_TOKEN_RE.findall(cleaned)[:max_tokens]
    if not tokens:
        return ""
    return " ".join(f'"{tok}"' for tok in tokens)


@dataclass(frozen=True, slots=True)
class IndexDeltaReport:
    """Result of an incremental SecondBrainIndexer.refresh_index pass."""

    added: tuple[str, ...]
    updated: tuple[str, ...]
    deleted: tuple[str, ...]
    total_indexed: int
    elapsed_ms: float


@dataclass(frozen=True, slots=True)
class ContextPackChunk:
    """A semantically chunked Markdown Context Pack bounded for NotebookLM."""

    pack_index: int
    total_packs: int
    title: str
    content: str
    word_count: int
    utf8_bytes: int
    source_notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MirrorReport:
    """Result of a SecondBrainMirror.sync_delta pass."""

    copied: tuple[str, ...]
    deleted: tuple[str, ...]
    skipped_excluded: int


def _is_excluded_dir(name: str) -> bool:
    return name == ".trash"


def _is_excluded_rel(rel_posix: str) -> bool:
    if rel_posix.startswith(".trash/") or "/.trash/" in rel_posix:
        return True
    if rel_posix.startswith(".obsidian/workspace"):
        return True
    return False


def _read_and_hash_file(path: str) -> tuple[str, str]:
    with open(path, "rb") as f:
        raw = f.read()
    digest = hashlib.sha256(raw).hexdigest()
    return digest, raw.decode("utf-8", errors="replace")


class SecondBrainIndexer:
    """Incremental os.scandir + SQLite indexer, FTS5 search, and Context Pack compiler."""

    def __init__(
        self,
        db_path: Path,
        *,
        require_safe_sqlite: bool = False,
        busy_timeout_ms: int = _DEFAULT_BUSY_TIMEOUT_MS,
    ) -> None:
        self.sqlite_version_status = check_sqlite_version()
        if not self.sqlite_version_status.is_safe:
            if require_safe_sqlite:
                raise RuntimeError(self.sqlite_version_status.advisory)
            warnings.warn(self.sqlite_version_status.advisory, RuntimeWarning, stacklevel=2)

        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        timeout_s = max(0.001, busy_timeout_ms / 1000.0)
        self._conn = sqlite3.connect(str(self._db_path), timeout=timeout_s, autocommit=True)
        self._conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)};")
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("BEGIN IMMEDIATE;")
        try:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS notes (
                    rel_path TEXT PRIMARY KEY,
                    mtime_ns INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    sha256 TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts
                USING fts5(rel_path, content, tokenize='unicode61')
                """
            )
            self._conn.execute("COMMIT;")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK;")
            self._conn.close()
            raise
        self._cache: dict[str, tuple[int, int]] | None = None
        self._pool = ThreadPoolExecutor(max_workers=8)
        self._closed = False

    def close(self) -> None:
        """Close the SQLite connection and worker pool cleanly."""
        if not self._closed:
            self._closed = True
            self._pool.shutdown(wait=True)
            self._conn.close()

    def __enter__(self) -> SecondBrainIndexer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def refresh_index(self, vault_root: Path) -> IndexDeltaReport:
        """Incrementally scan vault_root using os.scandir and update SQLite + FTS5 cache."""
        t0 = time.perf_counter()
        if self._cache is None:
            self._cache = {
                row[0]: (row[1], row[2])
                for row in self._conn.execute("SELECT rel_path, mtime_ns, size FROM notes")
            }
        existing = self._cache
        existing_get = existing.get

        seen: set[str] = set()
        added: list[str] = []
        updated: list[str] = []
        to_upsert: list[tuple[str, int, int, str, str]] = []

        def _scan_subtree(
            start_dir: str, start_rel: str
        ) -> tuple[list[str], list[str], list[str], list[tuple[str, int, int, str, str]]]:
            local_seen: list[str] = []
            local_added: list[str] = []
            local_updated: list[str] = []
            local_upsert: list[tuple[str, int, int, str, str]] = []
            stack: list[tuple[str, str]] = [(start_dir, start_rel)]
            while stack:
                dir_path, rel_prefix = stack.pop()
                with os.scandir(dir_path) as it:
                    for entry in it:
                        name = entry.name
                        if name.endswith(".md"):
                            rel_posix = f"{rel_prefix}{name}"
                            if rel_posix.startswith(".trash/") or "/.trash/" in rel_posix:
                                continue
                            if rel_posix.startswith(".obsidian/workspace"):
                                continue
                            local_seen.append(rel_posix)
                            st = entry.stat()
                            mtime_ns = st.st_mtime_ns
                            size = st.st_size
                            prev = existing_get(rel_posix)
                            if prev is None:
                                digest, content = _read_and_hash_file(entry.path)
                                local_added.append(rel_posix)
                                local_upsert.append((rel_posix, mtime_ns, size, digest, content))
                            elif prev[0] != mtime_ns or prev[1] != size:
                                digest, content = _read_and_hash_file(entry.path)
                                local_updated.append(rel_posix)
                                local_upsert.append((rel_posix, mtime_ns, size, digest, content))
                        elif entry.is_dir():
                            if name == ".trash":
                                continue
                            stack.append((entry.path, f"{rel_prefix}{name}/"))
            return local_seen, local_added, local_updated, local_upsert

        subdirs: list[tuple[str, str]] = []
        with os.scandir(str(vault_root)) as it:
            for entry in it:
                name = entry.name
                if name.endswith(".md"):
                    if name.startswith(".obsidian/workspace"):
                        continue
                    seen.add(name)
                    st = entry.stat()
                    mtime_ns = st.st_mtime_ns
                    size = st.st_size
                    prev = existing_get(name)
                    if prev is None:
                        digest, content = _read_and_hash_file(entry.path)
                        added.append(name)
                        to_upsert.append((name, mtime_ns, size, digest, content))
                        existing[name] = (mtime_ns, size)
                    elif prev[0] != mtime_ns or prev[1] != size:
                        digest, content = _read_and_hash_file(entry.path)
                        updated.append(name)
                        to_upsert.append((name, mtime_ns, size, digest, content))
                        existing[name] = (mtime_ns, size)
                elif entry.is_dir():
                    if name == ".trash":
                        continue
                    subdirs.append((entry.path, f"{name}/"))

        if subdirs:
            for l_seen, l_added, l_updated, l_upsert in self._pool.map(
                lambda args: _scan_subtree(args[0], args[1]), subdirs
            ):
                seen.update(l_seen)
                added.extend(l_added)
                updated.extend(l_updated)
                to_upsert.extend(l_upsert)
                for rp, mtime_ns, size, _, _ in l_upsert:
                    existing[rp] = (mtime_ns, size)

        deleted = [rp for rp in existing if rp not in seen]
        for rp in deleted:
            del existing[rp]

        if to_upsert or deleted:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                for rp, mtime_ns, size, digest, content in to_upsert:
                    row = self._conn.execute(
                        """
                        INSERT INTO notes (rel_path, mtime_ns, size, sha256)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(rel_path) DO UPDATE SET
                            mtime_ns=excluded.mtime_ns,
                            size=excluded.size,
                            sha256=excluded.sha256
                        RETURNING rowid
                        """,
                        (rp, mtime_ns, size, digest),
                    ).fetchone()
                    rowid = int(row[0])
                    self._conn.execute("DELETE FROM notes_fts WHERE rowid = ?", (rowid,))
                    self._conn.execute(
                        "INSERT INTO notes_fts (rowid, rel_path, content) VALUES (?, ?, ?)",
                        (rowid, rp, content),
                    )
                for rp in deleted:
                    row = self._conn.execute(
                        "SELECT rowid FROM notes WHERE rel_path = ?",
                        (rp,),
                    ).fetchone()
                    if row is not None:
                        rowid = int(row[0])
                        self._conn.execute("DELETE FROM notes_fts WHERE rowid = ?", (rowid,))
                        self._conn.execute("DELETE FROM notes WHERE rowid = ?", (rowid,))
                self._conn.execute("COMMIT;")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK;")
                raise

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return IndexDeltaReport(
            added=tuple(sorted(added)),
            updated=tuple(sorted(updated)),
            deleted=tuple(sorted(deleted)),
            total_indexed=len(seen),
            elapsed_ms=elapsed_ms,
        )

    def search_notes(self, query: str, *, limit: int = 20) -> list[str]:
        """Search indexed notes via sanitized FTS5 MATCH ordered by BM25 rank."""
        if limit <= 0:
            return []
        safe_query = sanitize_fts5_query(query)
        if not safe_query:
            return []
        rows = self._conn.execute(
            """
            SELECT rel_path
            FROM notes_fts
            WHERE notes_fts MATCH ?
            ORDER BY bm25(notes_fts)
            LIMIT ?
            """,
            (safe_query, int(limit)),
        ).fetchall()
        return [str(row[0]) for row in rows]

    def compile_context_packs(
        self,
        vault_root: Path,
        query_filter: str | None = None,
        max_words_per_pack: int = 400_000,
        max_utf8_bytes: int = 950_000,
    ) -> list[ContextPackChunk]:
        """Compile semantically chunked Markdown Context Packs within word and byte caps."""
        rows = self._conn.execute("SELECT rel_path FROM notes ORDER BY rel_path ASC").fetchall()
        needle = query_filter.lower() if query_filter else None

        segments: list[tuple[str, str]] = []
        for (rel_path,) in rows:
            if needle and needle not in rel_path.lower():
                text = (vault_root / rel_path).read_text(encoding="utf-8")
                if needle not in text.lower():
                    continue
            else:
                text = (vault_root / rel_path).read_text(encoding="utf-8")

            note_block = f"<!-- NOTE: {rel_path} -->\n{text.strip()}\n"
            for piece in _split_note_semantically(note_block, max_words_per_pack, max_utf8_bytes):
                segments.append((rel_path, piece))

        if not segments:
            return []

        raw_packs: list[tuple[list[str], list[str]]] = []
        cur_pieces: list[str] = []
        cur_notes: list[str] = []
        cur_words = 0
        cur_bytes = 0

        for rel_path, piece in segments:
            pw = len(piece.split())
            pb = len(piece.encode("utf-8"))
            sep_bytes = 2 if cur_pieces else 0
            if cur_pieces and (
                cur_words + pw > max_words_per_pack or cur_bytes + pb + sep_bytes > max_utf8_bytes
            ):
                raw_packs.append((cur_pieces, cur_notes))
                cur_pieces = [piece]
                cur_notes = [rel_path]
                cur_words = pw
                cur_bytes = pb
            else:
                cur_pieces.append(piece)
                if rel_path not in cur_notes:
                    cur_notes.append(rel_path)
                cur_words += pw
                cur_bytes += pb + sep_bytes

        if cur_pieces:
            raw_packs.append((cur_pieces, cur_notes))

        total = len(raw_packs)
        chunks: list[ContextPackChunk] = []
        for idx, (pieces, notes) in enumerate(raw_packs, start=1):
            content = "\n\n".join(pieces)
            chunks.append(
                ContextPackChunk(
                    pack_index=idx,
                    total_packs=total,
                    title=f"Context Pack {idx}/{total}",
                    content=content,
                    word_count=len(content.split()),
                    utf8_bytes=len(content.encode("utf-8")),
                    source_notes=tuple(notes),
                )
            )
        return chunks


def _split_note_semantically(
    text: str,
    max_words: int,
    max_bytes: int,
) -> list[str]:
    """Split a single note on paragraph/heading boundaries without splitting mid-fence."""
    if len(text.split()) <= max_words and len(text.encode("utf-8")) <= max_bytes:
        return [text]

    # Group lines into atomic blocks so fenced code blocks (```) are never split.
    blocks: list[str] = []
    buf: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
        buf.append(line)
        if not in_fence and line.strip() == "":
            block = "\n".join(buf).strip()
            if block:
                blocks.append(block)
            buf = []
    if buf:
        block = "\n".join(buf).strip()
        if block:
            blocks.append(block)

    pieces: list[str] = []
    cur: list[str] = []
    cur_w = 0
    cur_b = 0
    for block in blocks:
        bw = len(block.split())
        bb = len(block.encode("utf-8"))
        sep = 2 if cur else 0
        if cur and (cur_w + bw > max_words or cur_b + bb + sep > max_bytes):
            pieces.append("\n\n".join(cur))
            cur = [block]
            cur_w = bw
            cur_b = bb
        else:
            cur.append(block)
            cur_w += bw
            cur_b += bb + sep
    if cur:
        pieces.append("\n\n".join(cur))
    return pieces


class SecondBrainMirror:
    """Mirrors clean Second Brain notes while excluding Obsidian churn and .trash/."""

    def sync_delta(self, vault_root: Path, mirror_root: Path) -> MirrorReport:
        """Mirror non-excluded files from vault_root into mirror_root."""
        mirror_root.mkdir(parents=True, exist_ok=True)
        copied: list[str] = []
        skipped = 0
        seen: set[str] = set()

        root_str = str(vault_root)
        stack: list[tuple[str, str]] = [(root_str, "")]
        while stack:
            dir_path, rel_prefix = stack.pop()
            with os.scandir(dir_path) as it:
                for entry in it:
                    name = entry.name
                    if entry.is_dir(follow_symlinks=False):
                        if _is_excluded_dir(name):
                            skipped += 1
                            continue
                        stack.append((entry.path, f"{rel_prefix}{name}/"))
                    else:
                        rel_posix = f"{rel_prefix}{name}"
                        if _is_excluded_rel(rel_posix):
                            skipped += 1
                            continue
                        seen.add(rel_posix)
                        dst = mirror_root / rel_posix
                        src_st = entry.stat(follow_symlinks=False)
                        if (
                            not dst.exists()
                            or dst.stat().st_size != src_st.st_size
                            or dst.stat().st_mtime_ns != src_st.st_mtime_ns
                        ):
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(entry.path, dst)
                            copied.append(rel_posix)

        deleted: list[str] = []
        for existing in mirror_root.rglob("*"):
            if existing.is_file():
                rel_posix = existing.relative_to(mirror_root).as_posix()
                if rel_posix not in seen:
                    existing.unlink()
                    deleted.append(rel_posix)

        return MirrorReport(
            copied=tuple(sorted(copied)),
            deleted=tuple(sorted(deleted)),
            skipped_excluded=skipped,
        )
