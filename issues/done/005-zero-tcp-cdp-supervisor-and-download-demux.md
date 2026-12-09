## Parent PRD

`issues/prd.md`

## Metadata

- **Type:** AFK
- **Phase:** Phase 1
- **PVQ Required:** yes
- **Evolve:** false

## What to build

Build the isolated `pentagem-cdp-supervisor` process and CDP download demultiplexer (`PVQ Kernel #4`) enforcing zero open TCP ports, zero OS focus steal, SID-restricted Windows Named Pipes, and deterministic concurrent download routing:

1. **64-Bit Win32 UCRT `FD 3/4` Pipe Chrome Launcher (`0` TCP Ports, Zero Focus):** Construct the exact 49-byte 64-bit UCRT `STARTUPINFO.lpReserved2` structure (`int32 count=5`, 5 CRT flags `[0x41, 0x41, 0x41, 0x09, 0x09]`, `<5Q` handles) launching Chrome minimized (`SW_SHOWMINNOACTIVE`, `background=True`, `--remote-debugging-pipe`) behind an injected `Win32ProcessPort` with `0` `--remote-debugging-port` flags and zero `os-pilot` internal hooks.
2. **SID-DACL Named Pipe Pool & Multiplexed Survivable Client:** Implement `\\.\pipe\pentagem_cdp` restricted via `D:(A;;GA;;;<USER_SID>)` SDDL with a pre-created `>= 8`-instance server pipe pool (`< 2 ms` IPC target) and a persistent multiplexed client implementing `WaitNamedPipeW` exponential backoff (`50 ms`–`2,000 ms`) to eliminate `ERROR_PIPE_BUSY (231)` bursts. Disconnecting or restarting `pentagemd` leaves the minimized Chrome process and active research `targetId` tabs alive for seamless reattachment.
3. **`targetId` + `200 ms` Trigger-Lock -> `GUID` Download Demultiplexer (`PVQ Kernel #4`):** Manage up to 4 concurrent background tabs multiplexed over the single CDP transport. Isolate parallel downloads by scoping `Browser.setDownloadBehavior` and matching short-lived `200 ms` tab trigger-locks to incoming `Page.downloadWillBegin.guid` events, validating completed staging downloads through `DlpScanner` into `NvmeCasStore` as immutable **CAS Blobs**.

## Interfaces

- **Consumes:**
  - `ClockPort` from `issues/001-dpapi-auth-and-airgap-policy.md`
  - `NvmeCasStore`, `DlpScanner`, `TtlClass` from `issues/003-nvme-cas-dlp-and-asset-cache.md`
- **Produces:**
  - `build_ucrt_reserved2(stdin_h: int, stdout_h: int, stderr_h: int, read_pipe_h: int, write_pipe_h: int) -> bytes` *(strictly 49 bytes)*
  - `build_current_user_sddl(user_sid: str) -> str`
  - `NamedPipeServerPool` (`pipe_name: str = r"\\.\pipe\pentagem_cdp"`, `pool_size: int = 8`, `sddl: str`)
  - `NamedPipeMultiplexClient.call(method: str, params: dict[str, Any], timeout_sec: float = 30.0) -> dict[str, Any]`
  - `CdpSupervisor.ensure_browser() -> SupervisorHealth`
  - `CdpSupervisor.open_background_tab(url: str) -> str`
  - `CdpSupervisor.close_tab(target_id: str) -> None`
  - `DownloadDemuxer.arm_trigger(target_id: str, ttl_ms: int = 200) -> str`
  - `DownloadDemuxer.on_download_will_begin(guid: str, target_id: str | None, suggested_filename: str) -> str`
  - `DownloadDemuxer.on_download_completed(guid: str, staging_path: Path) -> CasBlobRecord`

## Review Focus

- **Exact 49-byte `lpReserved2` & `SW_SHOWMINNOACTIVE` flags:** Unit test verifies `len(buf) == 49`, exact little-endian header `count=5`, flag bytes `[0x41, 0x41, 0x41, 0x09, 0x09]`, packed `<5Q` handles, `SW_SHOWMINNOACTIVE` (`7`) in `STARTUPINFO`, and zero TCP debugging args -> verified by binary layout test.
- **Current-user SID SDDL strictness:** SDDL contains only `(A;;GA;;;<USER_SID>)` and explicitly lacks `WD` (Everyone) or `BU` (Users) ACEs -> verified by SDDL parser/regex assertion.
- **`ERROR_PIPE_BUSY (231)` burst resilience:** Simulating concurrent connect spikes returning `WinError 231` exercises `WaitNamedPipeW` backoff until retry succeeds with zero dropped RPCs -> verified via fake `Win32PipePort`.
- **Client hot-reload tab survival:** Disconnecting all `NamedPipeMultiplexClient` sessions and reconnecting re-attaches cleanly to existing `targetId` tabs without spawning a new browser or closing tabs -> verified by disconnect/reconnect lifecycle test.
- **4-tab overlapping download `GUID` isolation & expiry:** Simultaneous trigger-arms across 4 tabs with staggered/overlapping `downloadWillBegin` events isolate every `guid` to its exact `targetId`, while an expired `200 ms` trigger-lock releases automatically without deadlocking subsequent tabs -> verified via fake `ClockPort` + `CdpTransportPort`.

## Verification & SLO Gate

- `pytest -m "not hitl"` and `ruff check .` pass cleanly with fake `Win32PipePort`, `Win32ProcessPort`, `CdpTransportPort`, and `ClockPort`.
- **PVQ Triad Formal Verification (`PVQ Kernel #4`):** Author Triad formal spec proving:
  - *Safety:* Zero cross-tab `GUID` misassignment across overlapping trigger windows.
  - *Reachability Canary:* Concurrent distinct-`targetId` downloads deterministically route to distinct **CAS Blobs**.
  - *Weak-Fairness Liveness:* Every armed `200 ms` trigger-lock that receives no `downloadWillBegin` event releases cleanly on timeout expiry, guaranteeing deadlock-free progress for subsequent tabs.
- Mandatory red-first concrete code mutation proof via `pvq_solve`, sealed `.formal/invariants.lock`, and 3-line `SPEC_AUDIT.md` contract card.

## Acceptance criteria

- [ ] `build_ucrt_reserved2` and `CdpSupervisor` launch Chrome via 49-byte `FD 3/4` `--remote-debugging-pipe` with `SW_SHOWMINNOACTIVE` and `0` TCP ports.
- [ ] `NamedPipeServerPool` and `NamedPipeMultiplexClient` enforce current-user SID DACLs, pre-created `>= 8`-instance pools, `WaitNamedPipeW` recovery on `WinError 231`, and tab survival across daemon disconnects.
- [ ] `DownloadDemuxer` isolates up to 4 concurrent tab downloads via `targetId` + `200 ms` lock -> `GUID` mapping and seals outputs via `DlpScanner` -> `NvmeCasStore`.
- [ ] Triad spec + red-first mutation proof + `.formal/invariants.lock` + 3-line `SPEC_AUDIT.md` verified via `pvq_solve` and `pvq_check_invariants`.

## Blocked by

- Blocked by `issues/001-dpapi-auth-and-airgap-policy.md`
- Blocked by `issues/003-nvme-cas-dlp-and-asset-cache.md`

## User stories addressed

- User story 3
- User story 4
- User story 5
