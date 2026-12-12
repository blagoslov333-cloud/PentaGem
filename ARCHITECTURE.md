# PentaGem (AI⁵) Architecture

This document summarizes the architecture of **PentaGem (AI⁵)** across its three Architectural Decision Records ([`docs/adr/0001`–`0003`](docs/adr/)) and core modules.

## 1. Dual-Layer Zero-TCP Supervisor & SID-DACL Named Pipe ([ADR 0001](docs/adr/0001-dual-layer-zero-tcp-supervisor-and-fail-closed-hmac.md))

- **Stateless Proxy -> Persistent Daemon:** Host MCP clients launch `pentagem-mcp-proxy` over `stdio`, which forwards JSON-RPC 2.0 frames to `pentagemd` on `\\.\pipe\pentagem_mcp` protected by a strict current-user SID SDDL ACL (`build_current_user_sddl`).
- **Zero-TCP Chrome Supervision:** `pentagem/cdp_supervisor.py` spawns isolated Chrome instances using Win32 CRT `STARTUPINFO.lpReserved2` (`FD 3` / `FD 4` `--remote-debugging-pipe`, `SW_SHOWMINNOACTIVE`), leaving `0` listening TCP ports while isolating up to 4 concurrent download tabs (`pentagem/download_demux.py`).
- **Fail-Closed Context Attestation (`pentagem/attestation.py`, `pentagem/hooks.py`):** `PreToolUse` signs full argument payloads with DPAPI-sealed HMAC-SHA256 (`_trusted_ctx` over `conversationId`, `toolCallId`, `cwd`, `timestamp`). `pentagemd` verifies attestations fail-closed with a single-use nonce cache before dispatching cloud operations.

## 2. Zero-GUI Six-Tool Deep MCP Surface ([ADR 0002](docs/adr/0002-zero-gui-6-tool-deep-mcp-and-43-plugin-atomic-cutover.md))

- **Compact Deep Interface:** Instead of granular CRUD tools or HTML UI bundles, `pentagemd` exposes 6 coarse-grained tools (`bridge_gemini_app`, `bridge_notebook_studio`, `bridge_notebook_sync`, `bridge_asset_lookup`, `bridge_colab_compute`, `pentagem_control`) paired with the headless `pentagem-cli`.
- **Airgap & CAS/DLP Containment (`pentagem/airgap.py`, `pentagem/dlp.py`, `pentagem/cas.py`):** `CLIENT_CONFIDENTIAL` workspaces stay on local NVMe storage by default unless permitted by a signed `.pentagem.toml` allowlist. All cached blobs pass byte-level DLP secret/path inspection before sealing in `NvmeCasStore`.

## 3. Auto Quota Pacer, Nightly Ticket & Zero-OAuth Colab ([ADR 0003](docs/adr/0003-auto-paced-ultra-quota-nightly-ticket-and-zero-oauth-colab.md))

- **Auto Quota Pacer & WAL Saga (`pentagem/quota_pacer.py`, `pentagem/wal_saga.py`, `pentagem/nightly_ticket.py`):** Computes safe daily budgets from live monthly compute balances divided over remaining cycle days, enforces a strict `15%` `live_cu` reserve floor, quarantines silent `Flash` downgrades, and bounds WAL continuations to `<= 12`.
- **Zero-OAuth Chunked Proxy Stream (`pentagem/colab_compute.py`, `pentagem/proxy_stream.py`):** Streams large CAS artifacts to/from Colab runtimes over `X-Colab-Runtime-Proxy-Token` without injecting user OAuth tokens into remote VMs, supporting Workload-Aware Fallback (`H100 -> A100 -> L4`) or `exact_tier_only` for benchmarks.
- **Tri-Zone Drive & `< 100 ms` Second Brain (`pentagem/drive_adapter.py`, `pentagem/second_brain.py`):** Compiles word-bounded Context Packs from local NVMe via incremental `os.scandir` + SQLite indexing while isolating `drive.appdata`, `_pentagem_cas_bus`, and `Penta_OS`.

## 4. Formal Verification (`SPEC_AUDIT.md`, `.formal/invariants.lock`)

Four PVQ Triad specs (`specs/002_attestation_triad.py`, `specs/005_cdp_supervisor_triad.py`, `specs/006_wal_quota_triad.py`, `specs/007_colab_compute_triad.py`) seal core safety, non-vacuity, and liveness properties with cryptographic `fn_ast_hash` receipts.
