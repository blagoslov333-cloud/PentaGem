## Parent PRD

`issues/prd.md`

## Metadata

- **Type:** HITL
- **Phase:** Phase 3
- **PVQ Required:** no
- **Evolve:** false

## What to build

Execute the explicit human-approved atomic cutover replacing legacy `trigem` and `colab-mcp` with `PentaGem` across all 43 Antigravity plugins:

1. **Pre-Cutover Verification Gate (`pentagem-cli cutover --verify`):** Assert all `AFK` tests pass, all 4 PVQ Triad `.formal/invariants.lock` checks succeed (`P(Accept | Oracle Fails) = 0`), total always-on rule tokens remain strictly `< 10,000`, and Slice `010` live auth/supervisor smoke checks are green.
2. **Human-Approved Atomic Cutover (`pentagem-cli cutover --apply`):** Upon explicit user confirmation, snapshot the rollback manifest, install/register PentaGem's zero-GUI plugin bundle (`6` Deep MCP tools via stateless `stdio` proxy + `SessionStart` / `PreInvocation` / `PreToolUse` hooks + skill routing), and atomically disable `trigem` and `colab-mcp` using sanctioned Antigravity plugin management paths (never directly editing `~/.gemini/config/config.json`) while keeping `TriGem` source files preserved as read-only historical archive.
3. **Post-Cutover 43-Plugin & Zero-Contention Smoke Audit:** Verify inside a fresh Antigravity turn that `bridge_*` calls from dependent plugins (`concat-director`, `design-studio`, `tiktok-director`, `chatterbox`, etc.) route through `PentaGem` with `zero_paid_api_cost=True`, `0` legacy `:9333` Chrome contention, and verified instant `--rollback` readiness.

## Interfaces

- **Consumes:**
  - `CutoverManager` from `issues/009-mcp-stdio-proxy-cli-nightly-runner-and-cutover-prep.md`
  - Live authenticated supervisor & daemon verified in `issues/010-hitl-live-oauth-chrome-and-smoke-verification.md`
- **Produces:**
  - Active `PentaGem` plugin registration in Antigravity (`< 10,000` always-on rule tokens)
  - Disabled legacy `trigem` and `colab-mcp` plugins + signed rollback snapshot
  - Verified live 43-plugin bridge routing receipt

## Review Focus

- **Pre-cutover red gate block:** Running `cutover --apply` when any PVQ lock, token budget (`< 10,000`), or live supervisor health check fails is blocked loudly before touching active plugin state -> verified via pre-flight gate.
- **Zero direct edits to `~/.gemini/config/config.json`:** Cutover operates exclusively through sanctioned Antigravity plugin/hook registration and disable controls -> verified by command audit.
- **43-plugin `bridge_*` alias continuity:** Live `bridge_asset_lookup` and `bridge_notebook_sync` respond cleanly inside Antigravity with backward-compatible `BridgeResultEnvelope` (`zero_paid_api_cost=True`) and `0` `_meta.ui` resources -> verified post-apply.
- **Zero dual-Chrome contention:** After disabling `trigem`, no orphaned `:9333` Chrome debugging port exists and only `pentagem-cdp-supervisor` manages the Chrome profile -> verified via `netstat -ano` + process check.
- **Verified rollback path (`pentagem-cli cutover --rollback`):** Rollback snapshot restores previous `trigem` + `colab-mcp` active flags cleanly if requested -> verified on snapshot manifest.

## Verification & SLO Gate

- Explicit human confirmation obtained before `--apply`.
- Post-apply checks confirm:
  1. All 6 Deep MCP tools active (`0` GUI panels, `resources/list == []`).
  2. Total always-on rule tokens `< 10,000`.
  3. `trigem` and `colab-mcp` disabled cleanly with `0` dual-Chrome port conflicts.
  4. `pentagem-cli cutover --verify` reports `PASS` post-apply.

## Acceptance criteria

- [ ] `pentagem-cli cutover --verify` green across all tests, 4 PVQ locks, `< 10,000` rule token budget, and live Slice `010` smoke checks.
- [ ] Explicit human approval received before executing `pentagem-cli cutover --apply`.
- [ ] `PentaGem` active across Antigravity with `trigem` and `colab-mcp` disabled cleanly and rollback snapshot verified.
- [ ] Live post-cutover `bridge_*` alias call succeeds with `zero_paid_api_cost=True` and `0` Chrome contention.

## Blocked by

- Blocked by `issues/010-hitl-live-oauth-chrome-and-smoke-verification.md`

## User stories addressed

- User story 19
- User story 24
