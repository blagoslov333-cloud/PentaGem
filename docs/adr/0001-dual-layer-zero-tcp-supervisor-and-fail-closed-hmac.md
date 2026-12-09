# 0001. Dual-Layer Zero-TCP Supervisor and Fail-Closed Context Attestation

PentaGem separates browser transport (`pentagem-cdp-supervisor`) from orchestration (`pentagemd`) over Windows Named Pipes with current-user SID DACLs and launches Chrome via Win32 CRT `STARTUPINFO.lpReserved2` (`FD 3` / `FD 4` `--remote-debugging-pipe`, `SW_SHOWMINNOACTIVE`), leaving zero open local TCP ports and allowing `pentagemd` hot-reloads without dropping 20-minute background research tabs. Because Antigravity user `PreToolUse` hooks fail open on timeout or script error and perform only shallow top-level `overwrite`, `PreToolUse` reconstructs the full `Arguments` payload with an HMAC-SHA256 **Context Attestation** (`_trusted_ctx` over `conversationId`, `toolCallId`, `cwd`, `timestamp`) and `pentagemd` enforces verification fail-closed with a single-use nonce cache and DPAPI-sealed keys.

## Considered Options

- **Single daemon owning `--remote-debugging-pipe` directly**: Rejected because restarting or updating `pentagemd` closes inherited pipe handles and terminates Chrome mid-task.
- **Loopback TCP `:9333` CDP port**: Rejected because any unauthenticated local script or compromised package can hijack the Google AI Ultra session, bypassing Chrome DBSC cookie binding.
- **Trusting `PreToolUse` `overwrite` without daemon-side HMAC verification**: Rejected because Antigravity user hooks fail open on timeout, which would let prompt-injected LLM `workspace_root` arguments reach the server unchecked.
