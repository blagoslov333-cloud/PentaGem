# THROWAWAY PREFLIGHT SPIKES — DO NOT IMPORT INTO PRODUCTION

> **WARNING (`grill-me` Throwaway Spike Boundary):**
> These scripts are standalone Phase-0 empirical probes validating Windows 11 OS, Chrome 159+, DPAPI, Antigravity `hooks.json`, and Google REST API boundaries before writing production TDD + PVQ slices. Production modules under `pentagem/` must be built from `issues/prd.md` and vertical slice issues (`issues/001..NNN.md`) with behavior-driven tests and `.formal/invariants.lock` verification.

## Spikes

- `spike_01_win32_cdp_pipe.py`: Validates 64-bit Win32 UCRT `STARTUPINFO.lpReserved2` (`FD 3` / `FD 4`) `--remote-debugging-pipe` with `SW_SHOWMINNOACTIVE`, current-user SID DACL Named Pipe IPC (`WaitNamedPipeW` reconnect), background tab survival across daemon client hot-reloads, and `0` open TCP ports.
- `spike_02_colab_and_notebook_probe.py`: Validates Windows 11 HTTPS/TLS reachability for `colaboratory.googleapis.com/v1beta/runtimes` and `notebook.googleapis.com/v1/notebooks`, ambient ADC status, Auto AI Ultra Quota Pacer math, `Pro -> Flash` quarantine, and `exact_tier_only` vs ML GPU fallback.
- `spike_03_dpapi_and_drivefs.py`: Validates `crypt32.dll` `CryptProtectData` / `CryptUnprotectData` secret sealing, DriveFS `G:\` virtual volume attributes, and local NVMe `F\second-brain` scan latency.
- `spike_04_fail_closed_hook.py`: Validates Antigravity `PreToolUse` shallow `overwrite` full `Arguments` reconstruction (`call_mcp_tool` + eager MCP), HMAC-SHA256 `_trusted_ctx`, single-use `toolCallId` replay blocking, fail-closed hook-timeout rejection, and `.pentagem.toml` `CLIENT_CONFIDENTIAL` default local Airgap.
- `spike_05_reactive_wakeup.py`: Validates zero-token native Antigravity Reactive Wakeup from an asynchronous `run_command` waiter with `0` `schedule()` calls.
