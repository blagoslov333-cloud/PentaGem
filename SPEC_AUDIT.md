# SPEC_AUDIT.md

## 002 — Fail-Closed Attestation & Hooks (`specs/002_attestation_triad.py`)
- **Proven Law:** Every `CLIENT_CONFIDENTIAL` cloud call requires a valid, unexpired, non-replayed, HMAC-verified `AttestationContext` bound to the active workspace; missing, tampered, expired, or replayed contexts fail closed (`ATTESTATION_REQUIRED` / `ATTESTATION_REPLAY_BLOCKED`).
- **Assumed Preconditions:** Host DPAPI secret store (`DpapiSecretStore`) seals the HMAC key; `ClockPort` provides monotonic/UTC timestamps for expiry checks; `AirgapPolicyLoader` enforces workspace sensitivity.
- **Explicit Out-of-Scope & Cryptographic Receipt:** Side-channel timing attacks on Python `hmac.compare_digest` and OS-level kernel memory inspection are out of scope; sealed `specs/002_attestation_triad.py` SHA-256 `d615877251d07f2f8874c6a1506c2d7cd7e76dbe3e1a909fa01df1c26dbf392b`.

## 006 — WAL Saga, Auto Quota Pacer & Nightly Ticket (`specs/006_wal_quota_triad.py`)
- **Proven Law:** Auto Quota Pacer never commits `Flash` fallback, never breaches the 30% `live_cu` reserve floor (`0` overdrafts), bounds WAL saga continuations to `<= 12`, and guarantees healthy Pro sessions reach `COMPLETED` without stuck `RUNNING` states.
- **Assumed Preconditions:** `DpapiSecretStore` seals `NightlyTicket` state; `ClockPort` provides UTC timestamps for pacing windows; WAL saga transitions execute atomically per step.
- **Explicit Out-of-Scope & Cryptographic Receipt:** Network-level Google Colab/Gemini API latency spikes and OS-level disk full errors are out of scope; sealed `specs/006_wal_quota_triad.py` SHA-256 `23c7ea7649d7144efee0b7ab269df7d64d0638c241f512211e270a5c0342a751`.

## 005 — Zero-TCP CDP Supervisor & Download Demux (`specs/005_cdp_supervisor_triad.py`)
- **Proven Law:** Zero-TCP CDP Supervisor never opens a TCP debugging port (`0` TCP sockets), isolates browser/download demux per session, and guarantees bounded lifecycle transitions without leaked handles.
- **Assumed Preconditions:** `BrowserLauncherPort` launches Chrome with pipe-based or isolated profile arguments; `NvmeCasStore` and `DlpScrubber` handle downloaded artifacts.
- **Explicit Out-of-Scope & Cryptographic Receipt:** OS-level Chromium binary exploits and host firewall rules are out of scope; sealed `specs/005_cdp_supervisor_triad.py` SHA-256 `24b016d652c21c3e42f9c0e84087c486704921384ab252e8ff946653dea9823a`.

## 007 — Headless Colab & Chunked Proxy Stream (`specs/007_colab_compute_triad.py`)
- **Proven Law:** Headless Colab never provisions more than 1 active GPU runtime per job (`active_gpu_runtimes <= 1`), injects `0` VM OAuth tokens (`vm_oauth_tokens == 0`), enforces `exact_tier_only` (`H100 -> A100` fallback), and guarantees every acquired lease executes `DELETE`.
- **Assumed Preconditions:** `GooglePkceAuthManager` provides host-side OAuth headers; `AttestationVerifier` and `WalSagaRunner` guard execution; `AutoQuotaPacer` governs tier selection.
- **Explicit Out-of-Scope & Cryptographic Receipt:** Remote Colab backend hardware faults and external proxy network drops are out of scope; sealed `specs/007_colab_compute_triad.py` SHA-256 `91eb1e48d906e5582a0e38e4e8ae27836fb74f60d3d9f672e458c365000d6239`.
