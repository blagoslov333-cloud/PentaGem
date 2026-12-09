## Parent PRD

`issues/prd.md`

## Metadata

- **Type:** AFK
- **Phase:** Phase 3
- **PVQ Required:** no
- **Evolve:** false

## What to build

Assemble the runtime daemon endpoints, 50-line stateless `stdio` MCP proxy, headless CLI (`pentagem-cli`), `02:00 AFK` Windows Task Scheduler runner, and atomic cutover bundle inside `c:\Users\blagoslov333\F\PentaGem`:

1. **`pentagemd` Named Pipe JSON-RPC Server & ~50-Line Stateless `stdio` Proxy:** Serve JSON-RPC 2.0 over `\\.\pipe\pentagem_mcp` (current-user SID DACL, 8-instance pool, newline-delimited UTF-8 frames bounded at `<= 16 MiB` passing **CAS Blobs** by SHA-256 reference). Expose strictly the 6 Deep MCP tools (`bridge_gemini_app`, `bridge_notebook_studio`, `bridge_notebook_sync`, `bridge_asset_lookup`, `bridge_colab_compute`, `pentagem_control`) with `resources/list` returning `[]` and zero `_meta.ui` HTML metadata (`G3` Zero-GUI mandate). Pair with an ultra-thin ~50-line stateless `stdio` proxy (`pentagem-mcp-proxy`) forwarding `stdin`/`stdout` lines to `\\.\pipe\pentagem_mcp` over `WaitNamedPipeW`.
2. **Headless CLI (`pentagem-cli`) & Native Zero-Timer Reactive Wakeup:** Expose `auth google`, `auth chrome`, `daemon start|stop|status`, `quota status|reset`, `airgap sign|verify`, `nightly sign|run`, `wait --job-id <id>`, and `cutover --verify|--apply|--rollback`. Implement `pentagem-cli wait --job-id` cleanly so an async background `run_command` exits immediately on terminal or gate-blocked WAL state transitions using `0` `schedule()` timers and `0` polling LLM tokens.
3. **`02:00 AFK` Task Scheduler Runner & Cited Morning Briefing:** Implement `NightlyRunner` so Windows Task Scheduler can invoke `pentagemd` / `pentagem-cli nightly run` directly with the Antigravity IDE closed and `0` LLM coding tokens for compiled macros, verifying the DPAPI-signed **Nightly Quota Ticket** (`nightly_queue.yaml`), honoring **Auto Quota Pacer** daily CU and 24-hour budgets, and staging a cited Markdown Morning Briefing plus deliverables into `G:\My Drive\Penta_OS\00_Command_Center\`.
4. **Antigravity Plugin Bundle, `< 10,000`-Token Rule Budget & Dry-Run Cutover:** Package `plugin.json`, `mcp_config.json`, `hooks.json`, concise cross-plugin `AGENTS.md` / `SKILL.md` routing rules, an automated always-on rule token counter verifying `< 10,000` total tokens across all installed plugins + PentaGem rules, and dry-run `CutoverManager` producing rollback manifests without mutating live `~/.gemini` paths during AFK runs.

## Interfaces

- **Consumes:**
  - All Phase 1 & Phase 2 modules (`001`–`008`)
- **Produces:**
  - `serve_mcp_pipe(...) -> int` (`pentagemd` Named Pipe JSON-RPC entrypoint)
  - `pentagem_mcp_proxy.main(argv: list[str] | None = None) -> int` *(~50-line stateless `stdio` proxy)*
  - `pentagem_cli.main(argv: list[str] | None = None) -> int`
  - `NightlyRunner.run_signed_queue(queue_path: Path, now_utc: datetime | None = None) -> MorningBriefingReport`
  - `CutoverManager.measure_always_on_rule_tokens(rules_paths: Sequence[Path]) -> RuleTokenAudit`
  - `CutoverManager.verify_readiness(...) -> CutoverPlan`
  - `CutoverManager.apply_or_rollback(mode: Literal["apply", "rollback"], dry_run: bool = True, target_root: Path | None = None) -> CutoverResult`

## Review Focus

- **Strictly 6 Deep MCP tools & Zero-GUI contract:** `tools/list` returns exactly the 6 documented tools with zero `_meta.ui` keys, and `resources/list` returns `[]` -> verified by end-to-end JSON-RPC test over injected pipe transport.
- **Zero-timer Reactive Wakeup (`pentagem-cli wait --job-id`):** Background `wait` blocks on WAL/event wakeups and returns exit code `0` on `COMPLETED` or non-zero structured JSON on `QUARANTINED` / `QUOTA_CONFIRMATION_REQUIRED` with `0` `schedule()` calls -> verified by event-signaled integration test.
- **`02:00 AFK` unsigned/tampered queue fail-closed & Morning Briefing output:** Tampered `nightly_queue.yaml` exits fail-closed before launching any job, whereas valid DPAPI-signed tickets execute compiled macros cleanly without Antigravity IDE open and write a cited Markdown Morning Briefing into `00_Command_Center\` -> verified via temp workspace runner test.
- **Always-on rule token budget (`< 10,000` tokens):** `CutoverManager.measure_always_on_rule_tokens` verifies PentaGem's always-on `AGENTS.md` fits well within the `< 10,000` total token budget across existing enabled plugins -> verified by deterministic token audit test.
- **Workspace containment on AFK cutover dry-run & rollback:** `apply_or_rollback(..., dry_run=True)` and temp-dir `--apply` + `--rollback` roundtrips never touch real `~/.gemini/config/config.json` -> verified by temporary plugin root test.

## Verification & SLO Gate

- `pytest -m "not hitl"` passes full E2E integration tests (`stdio` proxy -> Named Pipe -> `pentagemd` -> Phase 1–2 deep modules with boundary fakes) and `ruff check .` passes cleanly.
- `pvq_check_invariants` + `pvq_solve` across all 4 sealed PVQ Kernels (`002`, `005`, `006`, `007`) pass cleanly (`P(Accept | Oracle Fails) = 0`).

## Acceptance criteria

- [ ] `pentagemd` and `~50-line` `pentagem-mcp-proxy` expose strictly 6 Deep MCP tools with `0` GUI resources over SID-DACL Named Pipes.
- [ ] `pentagem-cli` exposes all documented subcommands including zero-`schedule()` reactive `wait --job-id`.
- [ ] `NightlyRunner` executes DPAPI-signed `nightly_queue.yaml` headlessly (`0` open IDE, `0` LLM macro tokens) and emits cited Morning Briefings to `00_Command_Center\`.
- [ ] Packaged plugin bundle (`plugin.json`, `mcp_config.json`, `hooks.json`, `AGENTS.md`, `skills/`) stays within the `< 10,000` total always-on rule token budget, with passing dry-run `cutover` / `rollback` and all 4 PVQ Triad locks verified.

## Blocked by

- Blocked by `issues/007-headless-colab-and-chunked-proxy-stream.md`
- Blocked by `issues/008-notebook-truth-plane-and-studio-gemini-bridges.md`

## User stories addressed

- User story 21
- User story 23
- User story 24
