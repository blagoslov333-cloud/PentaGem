"""Deterministic synthetic benchmark for SecondBrainIndexer.refresh_index."""

from __future__ import annotations

import os
import statistics
from pathlib import Path

from pentagem.second_brain import SecondBrainIndexer


def test_second_brain_warm_refresh_benchmark_4500_notes(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    subdirs = [vault / f"folder_{i:02d}" for i in range(15)]
    for d in subdirs:
        d.mkdir()

    # Create 4,500 synthetic .md notes across 15 folders
    for i in range(4_500):
        target = subdirs[i % 15] / f"note_{i:04d}.md"
        target.write_text(f"# Note {i}\n\nSynthetic content {i}.\n", encoding="utf-8")

    indexer = SecondBrainIndexer(tmp_path / "bench.sqlite")
    cold = indexer.refresh_index(vault)
    assert cold.total_indexed == 4_500

    # Warm runs: 1 edited, 1 added, 1 deleted
    timings_ms: list[float] = []
    for run in range(5):
        edit_target = subdirs[0] / "note_0000.md"
        edit_target.write_text(f"# Note 0\n\nEdited run {run}.\n", encoding="utf-8")
        # Bump mtime_ns deterministically in case filesystem resolution is coarse
        st = os.stat(edit_target)
        os.utime(edit_target, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000 * (run + 1)))

        added_target = subdirs[1] / f"added_{run}.md"
        added_target.write_text("# Added\n\nNew note.\n", encoding="utf-8")

        deleted_target = subdirs[2] / f"note_{2 + 15 * run:04d}.md"
        if deleted_target.exists():
            deleted_target.unlink()

        delta = indexer.refresh_index(vault)
        assert "folder_00/note_0000.md" in delta.updated
        assert f"folder_01/added_{run}.md" in delta.added
        assert len(delta.deleted) == 1
        timings_ms.append(delta.elapsed_ms)

    median_ms = statistics.median(timings_ms)
    slo_ms = 250.0 if os.environ.get("CI") else 100.0
    assert median_ms < slo_ms, f"Warm median {median_ms:.2f} ms exceeded {slo_ms:.0f} ms SLO"
