<div align="center">

# PentaGem (AI⁵)

**Zero-GUI five-platform orchestration daemon uniting Antigravity, Google Drive, Google Colab, Gemini Notebook, and Gemini App with Win32 SID-DACL Named Pipes, fail-closed HMAC Context Attestation, NVMe CAS + DLP, Auto Quota Pacer, and 4 sealed PVQ Triad specs.**

`pentagem` · Zero-TCP Chrome CDP Supervisor · 6 Deep MCP Tools · DPAPI + PKCE OAuth · Tri-Zone Drive & `< 100 ms` Second Brain · Zero-OAuth Chunked Colab Proxy Stream · Sealed `.formal/invariants.lock`

[![CI](https://github.com/blagoslov333-cloud/pentagem/actions/workflows/ci.yml/badge.svg)](https://github.com/blagoslov333-cloud/pentagem/actions)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB.svg)](pyproject.toml)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![PVQ Specs: 4 Sealed](https://img.shields.io/badge/PVQ%20Triad-4%20Sealed-10B981.svg)](SPEC_AUDIT.md)

[What Is PentaGem?](#what-is-pentagem) • [Architecture](#architecture) • [6 Deep MCP Tools](#six-deep-mcp-tools) • [Headless CLI](#headless-cli-pentagem-cli) • [60-Second Quickstart](#60-second-quickstart) • [Formal & Security Guarantees](#security--formal-guarantees)

</div>

---

## What Is PentaGem?

**PentaGem (`AI⁵`)** is an open-source (`Apache-2.0`) pure-Python 3.12+ orchestration daemon and headless CLI designed for **zero-GUI**, **$0-cloud-spend**, and **fail-closed** agent automation across five Google/local surfaces:

1. **Antigravity / MCP Host (`pentagem-mcp-proxy` -> `pentagemd`):** A lightweight stateless `stdio` proxy communicating over a current-user SID-DACL Windows Named Pipe (`\\.\pipe\pentagem_mcp`) with 6 deep MCP tools.
2. **Zero-TCP Chrome Supervisor (`pentagem/cdp_supervisor.py` & `pentagem/download_demux.py`):** Launches isolated Chrome via Win32 CRT `STARTUPINFO.lpReserved2` (`FD 3` / `FD 4` `--remote-debugging-pipe`, `SW_SHOWMINNOACTIVE`), opening **0** local TCP debugging ports while demultiplexing up to 4 concurrent background tabs.
3. **Google Drive & `< 100 ms` NVMe Second Brain (`pentagem/drive_adapter.py`, `pentagem/second_brain.py`):** Incremental `os.scandir` + SQLite index compiling word-bounded Context Packs from local NVMe with Tri-Zone Drive isolation (`drive.appdata`, `_pentagem_cas_bus`, `Penta_OS`).
4. **Google Colab Compute (`pentagem/colab_compute.py`, `pentagem/proxy_stream.py`):** Zero-OAuth **Chunked Proxy Stream** transfers (`X-Colab-Runtime-Proxy-Token`) from local NVMe CAS with Workload-Aware Fallback (`H100 -> A100 -> L4`) and `exact_tier_only` benchmark enforcement.
5. **Gemini App & NotebookLM Truth Plane (`pentagem/gemini_app_bridge.py`, `pentagem/notebook_sync.py`, `pentagem/notebook_studio.py`):** REST-first Notebook v1 + Studio artifact orchestration paired with `AutoQuotaPacer` (`15%` `live_cu` reserve floor, `Flash` downgrade quarantine latch, and DPAPI-signed `NightlyTicket` budgets).

> **Project Status:** AFK engineering slices `001`–`009` are implemented and verified by 68 automated tests + 4 sealed PVQ Triad specs; live HITL verification (`issues/010`) and plugin cutover (`issues/011`) are tracked in [`docs/HITL_RUNBOOK_010_011.md`](docs/HITL_RUNBOOK_010_011.md).

---

## Architecture

```mermaid
flowchart LR
    Host["AI Agent / MCP Host<br/>(PreInvocation & PreToolUse Hooks)"] -->|stdio JSON-RPC 2.0| Proxy["pentagem-mcp-proxy<br/>(Stateless Stdio Bridge)"]
    Proxy -->|Win32 Named Pipe<br/>SID-DACL SDDL| Daemon["pentagemd<br/>(HMAC Attestation + Airgap + WAL Saga)"]
    Daemon -->|Quota & Reserve Floor| Pacer["AutoQuotaPacer<br/>(15% Floor + Flash Quarantine)"]
    Daemon -->|DLP + SHA-256| CAS["NvmeCasStore<br/>(Local Content-Addressed Storage)"]
    Daemon -->|REST v1 + Chunked Proxy| Cloud["NotebookLM v1 / Colab v1beta / Drive"]
    Daemon -->|Win32 Pipe FD 3/4<br/>0 TCP Ports| CDP["Zero-TCP CDP Supervisor<br/>(Isolated Chrome + 4-Tab Demux)"]
    CLI["pentagem-cli<br/>(auth / daemon / quota / airgap / nightly / wait / cutover)"] --> Daemon
```

See [ARCHITECTURE.md](ARCHITECTURE.md), [GLOSSARY.md](GLOSSARY.md), and [`docs/adr/`](docs/adr/) for detailed design decisions.

---

## Six Deep MCP Tools

PentaGem exposes **6** deep-module MCP tools over `\\.\pipe\pentagem_mcp`:

| Tool | Purpose |
| :--- | :--- |
| `bridge_gemini_app` | Invoke Gemini App tools/prompts with Context Attestation, CAS caching, and Quota Pacer gating. |
| `bridge_notebook_studio` | Generate and retrieve NotebookLM Studio artifacts under Airgap and attestation checks. |
| `bridge_notebook_sync` | Create/sync NotebookLM notebooks and sources, Second Brain Context Packs, and Clean-Room Forks. |
| `bridge_asset_lookup` | Query cached local NVMe CAS blobs by SHA-256 or key in sub-second time. |
| `bridge_colab_compute` | Dispatch and inspect headless Colab GPU jobs with zero-OAuth Chunked Proxy Streams and checkpointing. |
| `pentagem_control` | Manage daemon lifecycle, WAL saga jobs, Double-Grill gates, Nightly Quota Tickets, and Airgap state. |

---

## Headless CLI (`pentagem-cli`)

Installed console scripts ([`pyproject.toml`](pyproject.toml)): `pentagemd`, `pentagem-cli`, and `pentagem-mcp-proxy`.

```bash
# Authenticate Desktop OAuth PKCE (DPAPI-sealed) or clean non-CDP Chrome profile
pentagem-cli auth google --client-id <CLIENT_ID>
pentagem-cli auth chrome

# Manage daemon, quota balance, per-project Airgap allowlist, and overnight tickets
pentagem-cli daemon status
pentagem-cli quota status
pentagem-cli airgap sign --workspace-root . --surface notebook
pentagem-cli nightly sign --daily-cu-budget 50
pentagem-cli wait --job-id <JOB_ID>

# Verify / apply / rollback plugin cutover without mutating config.json directly
pentagem-cli cutover --verify
```

---

## 60-Second Quickstart

Requires **Python 3.12+**:

```bash
git clone https://github.com/blagoslov333-cloud/pentagem.git
cd pentagem
python -m pip install -e ".[dev]"

# Verify lint and AFK test suite (68 tests)
ruff check .
pytest -v -m "not hitl"
```

---

## Security & Formal Guarantees

- **4 Sealed PVQ Triad Contracts (`.formal/invariants.lock`, [`SPEC_AUDIT.md`](SPEC_AUDIT.md)):**
  - `specs/002_attestation_triad.py`: Fail-closed single-use HMAC `AttestationContext` verification on `CLIENT_CONFIDENTIAL` cloud calls.
  - `specs/005_cdp_supervisor_triad.py`: Zero open Chrome TCP debugging ports and strict per-session download demux isolation.
  - `specs/006_wal_quota_triad.py`: Zero `Flash` downgrade commits, `15%` `live_cu` reserve floor (`0` overdrafts), and `<= 12` WAL saga continuations.
  - `specs/007_colab_compute_triad.py`: `<= 1` active GPU runtime per job, `0` VM OAuth tokens, `exact_tier_only` enforcement, and guaranteed lease cleanup.
- **DPAPI Secret Sealing & Byte-Level DLP:** Secrets seal locally via Windows `crypt32.dll` DPAPI (`pentagem/dpapi.py`); artifacts pass path/secret scanning (`pentagem/dlp.py`) before entering NVMe CAS (`pentagem/cas.py`).

---

## Repository Map

| Path | Contents |
| :--- | :--- |
| [`pentagem/`](pentagem/) | Core daemon, Named Pipe server/proxy, DPAPI/OAuth/Chrome auth, HMAC attestation/hooks, Airgap, CAS/DLP, Tri-Zone Drive & Second Brain indexer, Zero-TCP CDP supervisor & demuxer, WAL saga, Auto Quota Pacer, Colab proxy compute, bridges, and CLI. |
| [`plugin/`](plugin/) | Antigravity plugin manifest (`plugin.json`), stdio proxy (`mcp_config.json`), hooks (`hooks.json`), rules (`AGENTS.md`), and skill (`skills/pentagem/SKILL.md`). |
| [`specs/`](specs/) & [`.formal/`](.formal/) | Four PVQ Triad formal specifications (`002`, `005`, `006`, `007`) and sealed `invariants.lock`. |
| [`docs/`](docs/) | ADRs [`0001`–`0003`](docs/adr/), HITL runbook ([`HITL_RUNBOOK_010_011.md`](docs/HITL_RUNBOOK_010_011.md)), and forensic audit ([`FORENSIC_AUDIT_SECTION_0_1_C0EE932.md`](docs/FORENSIC_AUDIT_SECTION_0_1_C0EE932.md)). |
| [`issues/`](issues/) | PRD ([`prd.md`](issues/prd.md)), completed AFK slices ([`done/001`–`009`](issues/done/)), and pending HITL slices (`010`, `011`). |
| [`spikes/`](spikes/) | Five preflight verification probes (isolated from production imports). |
| [`tests/`](tests/) | 68 automated unit, security, concurrency, and Second Brain benchmark tests. |

---

## Contributing & License

- Read [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) before opening a PR.
- Report security issues privately per [SECURITY.md](SECURITY.md).
- Licensed under the [Apache License 2.0](LICENSE).
