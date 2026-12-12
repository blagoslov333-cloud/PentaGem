# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability, credential leak, attestation bypass, or isolation gap in PentaGem, please **do not open a public GitHub issue**.

Instead, report it privately via [GitHub Security Advisories](https://github.com/blagoslov333-cloud/pentagem/security/advisories/new) with:

- A clear description of the issue and affected modules or MCP tools
- Reproduction steps or a minimal proof-of-concept
- Potential impact (e.g., DPAPI/OAuth leakage, HMAC attestation bypass, airgap escape, or Chrome pipe exposure)

## Security Boundaries & Invariants

PentaGem enforces fail-closed security across all five orchestrated surfaces:

1. **Zero-TCP Chrome Transport & SID-DACL Named Pipes:**
   - Named Pipe server (`\\.\pipe\pentagem_mcp`) enforces current-user SID SDDL ACLs (`build_current_user_sddl`), eliminating unauthenticated loopback TCP ports.
   - Chrome supervisor launches isolated Chrome profiles via Win32 CRT `lpReserved2` (`FD 3` / `FD 4` `--remote-debugging-pipe`), opening `0` local TCP debugging ports.
2. **Fail-Closed Context Attestation (`pentagem/attestation.py`, `pentagem/hooks.py`):**
   - `PreToolUse` signs full argument payloads with DPAPI-sealed HMAC-SHA256 (`_trusted_ctx` over `conversationId`, `toolCallId`, `cwd`, `timestamp`).
   - `pentagemd` verifies every `CLIENT_CONFIDENTIAL` cloud call fail-closed with a single-use nonce cache and strict expiry window.
3. **Airgap Policy & Byte-Level DLP (`pentagem/airgap.py`, `pentagem/dlp.py`, `pentagem/cas.py`):**
   - `CLIENT_CONFIDENTIAL` workspaces stay strictly on local NVMe storage unless authorized by a signed `.pentagem.toml` allowlist.
   - Artifacts are scanned for secret patterns and restricted paths before sealing into content-addressed NVMe CAS.
4. **Zero VM OAuth & DPAPI Secret Store (`pentagem/dpapi.py`, `pentagem/proxy_stream.py`):**
   - OAuth refresh tokens and HMAC keys are sealed via Windows DPAPI (`crypt32.dll`) with per-purpose entropy and atomic `os.replace()`.
   - Colab transfers stream via `X-Colab-Runtime-Proxy-Token` without injecting user OAuth tokens into remote VMs.
5. **Formal Verification (`SPEC_AUDIT.md`, `.formal/invariants.lock`):**
   - Core invariants across attestation (`002`), CDP supervision (`005`), quota pacing (`006`), and Colab compute (`007`) are locked in `.formal/invariants.lock` and verified in `specs/`.
