## Parent PRD

`issues/prd.md`

## Metadata

- **Type:** AFK
- **Phase:** Phase 2
- **PVQ Required:** yes
- **Evolve:** false

## What to build

Build the headless `bridge_colab_compute` orchestrator and `$0` zero-OAuth **Chunked Proxy Stream** engine (`PVQ Kernel #3`):

1. **Headless Colab REST Control & Single-GPU Lease:** Allocate, inspect, and terminate Colab runtimes purely via `colaboratory.googleapis.com/v1beta/runtimes` behind an injected `ColabApiPort` using `GooglePkceAuthManager` (`colaboratory` scope + `X-Goog-User-Project`) with zero interactive browser tabs. Enforce a Single-GPU Lease persisted in `WalSagaStore` *before* calling runtime creation so every runtime allocation is crash-recoverable.
2. **Zero-OAuth Bidirectional Chunked Proxy Stream (`4 MiB` Chunks, `45 min` Token Refresh):** Transfer `> 100 MB` datasets, weights, and 30-minute checkpoints directly between local `NvmeCasStore` and the ephemeral Jupyter Runtime Proxy over `X-Colab-Runtime-Proxy-Token` (`ColabProxyStreamPort`). Strictly enforce `0` Google, Drive, or Notebook OAuth credentials inside remote proxy requests, HTTP bodies, or VM environment payloads (`$0` marginal cloud cost — GCS buckets and `drive.file` VM tokens rejected). Refresh proxy tokens deterministically before the 45-minute expiry boundary (`2,700 s`) via injected `ClockPort`.
3. **Workload-Aware Fallback & Guaranteed `DELETE` Reaper:**
   - When `exact_tier_only = False` (ML training / media processing), step down smoothly `H100 -> A100 -> L4` on unavailable/preempted allocations and attempt 1-strike recovery from the latest 30-minute NVMe **CAS Blob** checkpoint.
   - When `exact_tier_only = True` (Stage-5 empirical latency/throughput benchmarks), fail loudly into quarantine without downgrading tiers so benchmark truth is never distorted.
   - Guarantee `DELETE /v1beta/runtimes/{id}` cleanup across normal completion, timeout, cancellation, and startup `reap_orphaned_leases()` recovery.

## Interfaces

- **Consumes:**
  - `GooglePkceAuthManager` from `issues/001-dpapi-auth-and-airgap-policy.md`
  - `ContextAttestationVerifier` from `issues/002-fail-closed-attestation-and-hooks.md`
  - `NvmeCasStore`, `DlpScanner`, `BridgeResultEnvelope`, `TtlClass` from `issues/003-nvme-cas-dlp-and-asset-cache.md`
  - `WalSagaStore`, `AutoQuotaPacer` from `issues/006-wal-saga-auto-quota-pacer-and-nightly-ticket.md`
  - Injected boundary ports: `ColabApiPort`, `ColabProxyStreamPort`
- **Produces:**
  - `ColabComputeService.handle(action: Literal["execute_job", "stream_cas_in", "stream_cas_out", "checkpoint_status", "reap_runtime", "probe_quota"], script_or_notebook: str | None = None, input_cas_hashes: list[str] | None = None, accelerator_tier: Literal["H100", "A100", "L4", "T4", "CPU"] = "H100", exact_tier_only: bool = False, checkpoint_interval_sec: int = 1800, timeout_sec: int = 3600, job_id: str | None = None, confirmation_token: str | None = None, async_queue: bool = False, workspace_root: Path | None = None, trusted_ctx: dict[str, Any] | None = None) -> BridgeResultEnvelope`
  - `ColabComputeService.reap_orphaned_leases() -> list[str]`

## Review Focus

- **`> 100 MB` Chunked Proxy Stream integrity & zero VM OAuth headers:** Stream a multi-chunk `108 MiB` synthetic payload (`27` chunks of `4 MiB`) roundtrip, verify exact SHA-256 sealing in `NvmeCasStore`, and assert zero `Authorization: Bearer ...`, `drive.file`, or Google OAuth secrets appear in any `ColabProxyStreamPort` header or VM command payload -> verified by byte/header inspection test.
- **`exact_tier_only = True` strict quarantine:** Simulating `H100` exhaustion with `exact_tier_only=True` aborts cleanly without attempting `A100` or `L4` and leaves `metadata.tier_used = None` -> verified by tier-isolation test.
- **`Workload-Aware Fallback` `H100 -> A100 -> L4` + checkpoint resume:** Simulating `H100` exhaustion followed by `A100` preemption after a 30-minute CAS checkpoint executes 1-strike resume on `L4` using the latest checkpoint SHA-256 -> verified by fake `ColabApiPort` sequence test.
- **45-minute `X-Colab-Runtime-Proxy-Token` proactive refresh:** Advancing fake `ClockPort` past `2,700 s` during an active transfer renews the proxy token before the next chunk without aborting the stream -> verified by fake-clock transfer test.
- **Guaranteed `DELETE` reaper on crash/restart:** Simulating an abrupt exception mid-execution or stale WAL lease at daemon startup invokes `DELETE /v1beta/runtimes/{id}` and clears active GPU lease counts -> verified by orphan recovery test.

## Verification & SLO Gate

- `pytest -m "not hitl"` and `ruff check .` pass cleanly with fake `ColabApiPort`, `ColabProxyStreamPort`, and `ClockPort`.
- **PVQ Triad Formal Verification (`PVQ Kernel #3`):** Author Triad formal spec proving:
  - *Safety:* `active_gpu_runtimes <= 1` per job, `vm_oauth_tokens == 0`, and `exact_tier_only => (tier_assigned == tier_requested or quarantined)`.
  - *Reachability Canary:* Training workload (`exact_tier_only == False`) falls back `H100 -> A100` and completes when `A100` is available.
  - *Weak-Fairness Liveness:* Every acquired GPU runtime lease deterministically executes `DELETE` upon completion, error, cancellation, or recovery reboot.
- Mandatory red-first concrete code mutation proof via `pvq_solve`, sealed `.formal/invariants.lock`, and 3-line `SPEC_AUDIT.md` contract card.

## Acceptance criteria

- [ ] `ColabComputeService` provisions and reaps headless Colab runtimes purely over `ColabApiPort` without browser tabs or `open_colab_browser_connection`.
- [ ] `> 100 MB` **Chunked Proxy Streams** validate SHA-256 end-to-end with `45 min` proxy token refresh and `0` OAuth tokens sent inside remote VMs.
- [ ] **Workload-Aware Fallback** distinguishes training/media recovery (`H100 -> A100 -> L4` + CAS checkpoint) from `exact_tier_only=True` strict benchmark quarantine.
- [ ] Triad spec + red-first mutation proof + `.formal/invariants.lock` + 3-line `SPEC_AUDIT.md` verified via `pvq_solve` and `pvq_check_invariants`.

## Blocked by

- Blocked by `issues/002-fail-closed-attestation-and-hooks.md`
- Blocked by `issues/003-nvme-cas-dlp-and-asset-cache.md`
- Blocked by `issues/006-wal-saga-auto-quota-pacer-and-nightly-ticket.md`

## User stories addressed

- User story 15
- User story 16
- User story 17
