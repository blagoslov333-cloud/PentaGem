## Parent PRD

`issues/prd.md`

## Metadata

- **Type:** AFK
- **Phase:** Phase 1
- **PVQ Required:** yes
- **Evolve:** false

## What to build

Implement Antigravity lifecycle hooks and the fail-closed daemon attestation kernel (`PVQ Kernel #1`) uniting **Context Attestation** (`_trusted_ctx`) with per-project **Airgap Policy** enforcement:

1. **Antigravity Hook Adapter (`SessionStart`, `PreInvocation`, `PreToolUse`):**
   - `SessionStart`: Initializes session correlation metadata without mutating host secret stores.
   - `PreInvocation`: Enforces the hard continuation ceiling (`<= 12` autonomous continuations), returning `terminationBehavior: "terminate"` cleanly on overflow (`>= 13`).
   - `PreToolUse`: Denies direct file or command access targeting `G:\_pentagem_cas_bus` (under any path casing or separator variant) so DriveFS stalls are prevented. For both `call_mcp_tool` (targeting PentaGem tools) and direct eager `mcp_pentagem_*` / `bridge_*` invocations, reconstructs the complete top-level `Arguments` object (compensating for Antigravity shallow top-level `overwrite`), resolves true host `cwd`, and attaches a DPAPI-keyed HMAC-SHA256 **Context Attestation** (`_trusted_ctx`).
2. **Daemon `ContextAttestationVerifier` (Fail-Closed):**
   - Verifies `_trusted_ctx` (`conversation_id`, `tool_call_id`, `cwd`, `timestamp_ms`, `hmac_sha256` over canonical UTF-8 `conversation_id|tool_call_id|cwd|timestamp_ms` using a DPAPI-sealed 32-byte host secret).
   - Enforces a `60 s` clock-skew window via injected `ClockPort`, rejects missing/tampered/expired signatures (mitigating fail-open `PreToolUse` hook timeouts), maintains a bounded single-use `tool_call_id` nonce replay cache that evicts expired entries deterministically, overrides/rejects prompt-injected `workspace_root` arguments outside the attested `cwd`, and evaluates **Airgap Policy** surface authorization before dispatching downstream.

## Interfaces

- **Consumes:**
  - `DpapiSecretStore` from `issues/001-dpapi-auth-and-airgap-policy.md`
  - `AirgapPolicyLoader` from `issues/001-dpapi-auth-and-airgap-policy.md`
  - `ClockPort` from `issues/001-dpapi-auth-and-airgap-policy.md`
- **Produces:**
  - `TrustedContext` schema (`conversation_id: str`, `tool_call_id: str`, `cwd: str`, `timestamp_ms: int`, `hmac_sha256: str`)
  - `HookDispatcher.handle_session_start(event: dict[str, Any]) -> dict[str, Any]`
  - `HookDispatcher.handle_pre_invocation(event: dict[str, Any]) -> dict[str, Any]`
  - `HookDispatcher.handle_pre_tool_use(event: dict[str, Any]) -> dict[str, Any]`
  - `ContextAttestationVerifier.verify_and_authorize(tool_name: str, args: dict[str, Any], target_surface: str | None = None, target_id: str | None = None) -> VerifiedInvocation` *(returns attested `cwd`, normalized args, or raises/returns `ATTESTATION_FAILED` / `AIRGAP_BLOCKED`)*

## Review Focus

- **Shallow `overwrite` reconstruction on `call_mcp_tool`:** Rewriting `Arguments` to inject `_trusted_ctx` preserves every sibling argument inside `Arguments` without dropping nested fields for both `call_mcp_tool` and direct eager MCP invocations -> verified by JSON payload assertion test.
- **Prompt-injected `workspace_root` override:** An LLM-supplied `workspace_root` pointing outside the attested `cwd` is overridden or rejected before hitting any storage or cloud surface -> verified by injection attack unit test.
- **Hook timeout fail-open defense & `toolCallId` replay:** Missing `_trusted_ctx` (simulating a `5 s` `PreToolUse` timeout), expired `timestamp_ms` (`> 60 s`), forged `hmac_sha256`, or a repeated `tool_call_id` fails closed with `ATTESTATION_FAILED` while pruning expired nonces cleanly -> verified across replay and expiry tests.
- **`G:\_pentagem_cas_bus` path blocker:** Direct agent read/write/shell commands referencing `g:/_pentagem_cas_bus`, `G:\\_pentagem_cas_bus\\foo`, or case variants are denied by `PreToolUse` -> verified across path normalization cases.
- **Continuation ceiling termination:** Autonomous continuation count `12` proceeds normally; count `13` triggers `terminationBehavior: "terminate"` -> verified by boundary test (`12` vs `13`).

## Verification & SLO Gate

- `pytest -m "not hitl"` and `ruff check .` pass cleanly with fake `DpapiBackendPort` and fake `ClockPort`.
- **PVQ Triad Formal Verification (`PVQ Kernel #1`):** Author Triad formal spec proving:
  - *Safety:* `0` cloud adapter invocations occur when `_trusted_ctx` is missing, tampered, expired, or replayed, OR when `.pentagem.toml` resolves to unapproved `CLIENT_CONFIDENTIAL`.
  - *Reachability Canary:* Valid attested local or explicitly allowlisted call reaches `VerifiedInvocation` without false denial.
  - *Weak-Fairness Liveness:* Expired `tool_call_id` nonces are pruned cleanly so nonce store remains bounded without live-request starvation.
- Mandatory red-first concrete code mutation proof via `pvq_solve`, sealed `.formal/invariants.lock`, and 3-line `SPEC_AUDIT.md` contract card.

## Acceptance criteria

- [ ] `HookDispatcher` implements `SessionStart`, `PreInvocation` (`<= 12` termination), and `PreToolUse` (`G:\_pentagem_cas_bus` denial + full `Arguments` reconstruction + `_trusted_ctx` injection).
- [ ] `ContextAttestationVerifier` validates `_trusted_ctx` fail-closed against DPAPI-protected HMAC key, `60 s` clock skew window, single-use `tool_call_id` replay cache, attested `cwd`, and `.pentagem.toml` **Airgap Policy**.
- [ ] All 5 Review Focus edge cases pinned with deterministic behavior tests; `ruff check .` clean.
- [ ] Triad spec + red-first mutation proof + `.formal/invariants.lock` + 3-line `SPEC_AUDIT.md` verified via `pvq_solve` and `pvq_check_invariants`.

## Blocked by

- Blocked by `issues/001-dpapi-auth-and-airgap-policy.md`

## User stories addressed

- User story 6
- User story 7
- User story 10
