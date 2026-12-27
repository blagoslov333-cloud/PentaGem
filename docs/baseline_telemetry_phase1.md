# PentaGem Phase 1–2 Baseline Telemetry

Captured on `2026-12-27` on local Windows workstation prior to Phase 1–2 hardening.

## 1. Runtime & SQLite Baseline

| Metric | Value | Notes |
| :--- | :--- | :--- |
| Python runtime | `3.12.10` | Local CPython 3.12 (Windows x86_64) |
| `sqlite3.sqlite_version` | `3.49.1` | **Below `3.55.0` FTS5 safety baseline** (`CVE-2026-119374` in `<3.54.0`; `sqlite3Fts5ExprAnd` leak in `<3.55.0`). Startup guard emits `RuntimeWarning` advising SQLite/Python upgrade or `APSW`, and supports `require_safe_sqlite=True` hard gate. |
| `uv` version & cache | `uv 0.13.9` (`%LOCALAPPDATA%\uv\cache`) | Same NTFS volume (`C:`) as repository and outside OneDrive. |
| Rust toolchain (`uv.lock`) | `ruff 0.17.8`, `ty 1.5.0`, `tach 0.35.3`, `prek 0.6.2` | Locked in `uv.lock` via `[dependency-groups].dev`. |

## 2. MCP Tool Schema Baseline (`McpPipeServer.tools/list`)

| Metric | Baseline Value |
| :--- | :--- |
| Exposed tools | `6` (`bridge_gemini_app`, `bridge_notebook_studio`, `bridge_notebook_sync`, `bridge_asset_lookup`, `bridge_colab_compute`, `pentagem_control`) |
| Compact JSON bytes | `3,430` bytes (`3,430` chars) |
| Estimated upfront tokens (`chars / 4`) | `~857.5` tokens |

## 3. Serial `pytest` Baseline (`pytest -m "not hitl" --durations=20`)

- **Pre-change serial suite:** `111 passed in 42.62s`
- **Top 10 slowest tests (baseline):**
  1. `23.48s` — `tests/test_second_brain_benchmark.py::test_second_brain_warm_refresh_benchmark_4500_notes`
  2. `4.44s` — `tests/test_007_colab_compute.py::test_chunked_proxy_stream_108mib_roundtrip_and_zero_oauth_headers`
  3. `2.90s` — `tests/test_012_deep_research_batch.py::test_batch_runner_decouples_tabs_applies_aimd_and_stops_stalled_jobs`
  4. `1.63s` — `tests/test_013_colab_quota_and_batch.py::test_cli_colab_snapshot_status_reap_and_honest_quota_status`
  5. `0.85s` — `tests/test_009_production_wiring.py::test_hooks_json_declares_all_3_hooks_and_entrypoints_work`
  6. `0.77s` — `tests/test_009_cdp_adapters.py::test_mcp_server_lazy_cdp_wiring_and_fail_closed_when_supervisor_offline`
  7. `0.52s` — `tests/test_009_plugin_bridge_sync.py::test_sync_owned_plugin_bridges_and_cli_preserves_external_and_legacy`
  8. `0.41s` — `tests/test_007_colab_compute.py::test_proxy_token_proactive_refresh_at_45_minutes`
  9. `0.32s` — `tests/test_013_colab_quota_and_batch.py::test_execute_batch_reuses_single_warm_runtime_refreshes_token_and_deletes_in_finally`
  10. `0.29s` — `tests/test_009_production_wiring.py::test_cli_real_wiring_for_auth_daemon_quota_airgap_nightly_cutover`

## 4. Phase 1–2 Post-Change Verification Results (Final)

| Gate / Command | Result | Duration |
| :--- | :--- | :--- |
| `ruff check .` | `All checks passed!` (`0` errors) | `81 ms` |
| `ty check` (with `.ty-baseline.json`) | `All checks passed!` (`0` new errors; `40` pre-existing baselined) | `566 ms` |
| `tach check --dependencies --interfaces --exact` | `All modules validated!` (`0` violations; forbids `trigem`, `colab_mcp`, `litellm`) | `1,356 ms` |
| `python scripts/verify_pvq_invariants.py` | `4/4 PASS` (`.formal/invariants.lock` SHA-256 + Triad `002`, `005`, `006`, `007`) | `282 ms` |
| `prek run --files ...` (5 hooks incl. PVQ) | `5/5 Passed` | `3,281 ms` |
| `CI=1 pytest tests/test_004_drive_second_brain.py -k hypothesis` (`100` examples) | `1 passed` (`0` FTS5 syntax errors) | `5.32 s` |
| `pytest -m "not hitl"` (deterministic full suite) | `121 passed, 0 failed` (`+10` new tests vs `111` baseline) | `61.72 s` |

## 5. Additional Observations

- `pentagem/quota_pacer.py:50` was fixed in the final Phase 2 pass (`autocommit=True`, PRAGMA bootstrap, `PRAGMA user_version`, `BEGIN IMMEDIATE`, atomic single-use HITL token `UPDATE ... RETURNING`, 6-worker concurrent replay stress test passing `30/30` rounds with `0` `SQLITE_BUSY_SNAPSHOT`), preserving all existing `record_telemetry` / `summarize_telemetry` changes.
- `pentagem/control_service.py` `daemon_health` now surfaces `sqlite_version`, `sqlite_fts5_safe`, and `sqlite_advisory`.
- On Windows, running `pytest -n 4` or `-n auto` causes `test_cas_throughput_baseline` to dip below `500 MB/s` (`256–292 MB/s`) when contending with the 4,500-file Second Brain benchmark; deterministic full verification uses serial `pytest -m "not hitl"` (and `pytest --tach` / `--testmon` for fast local iterations).
- Phase 3 (FastMCP monorepo rewrite / portfolio gateway / `pentagem-llm` coupling) is explicitly skipped per operator decision to preserve 65% focus on `business-assistant` (`OMNI` is also retired per `2026-12-27 ADR-0010`).
