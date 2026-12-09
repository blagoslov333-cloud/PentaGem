## Parent PRD

`issues/prd.md`

## Metadata

- **Type:** AFK
- **Phase:** Phase 1
- **PVQ Required:** yes
- **Evolve:** false

## What to build

Build the crash-safe SQLite WAL saga coordinator, **Auto Quota Pacer**, single-use HITL `confirmation_token` authority, and DPAPI-signed **Nightly Quota Ticket** engine (`PVQ Kernel #2`):

1. **SQLite WAL Saga Coordinator & Double-Grill Enforcement:** Persist every job and `/distill` pipeline state machine cleanly in SQLite WAL mode with atomic state transitions and crash recovery. Enforce the mandatory Double-Grill locks: `grill_1` must be recorded approved before Stage-2 (`Deep Research`), and both `grill_2` and `build` must be approved before Stage-6 (`PRD / Issue handoff`).
2. **Auto Quota Pacer & `Pro -> Flash` Quarantine Latch:** Derive daily compute budgets automatically from live remaining Google AI Ultra subscription balances (`available_cu = max(0.0, paid_compute_units_balance - (monthly_pool_cu * 0.15))`, `daily_cu_budget = available_cu / max(1, days_left_in_billing_cycle)`) paired with a rolling 24-hour `telemetry_ledger` for Deep Research and Studio throughput—zero user-invented static daily numbers. Whenever CDP badge observation reports a `Pro -> Flash` downgrade or `QUOTA_COOLDOWN`, latch quarantine immediately (`MODEL_DOWNGRADED` / `QUOTA_COOLDOWN`), blocking any Truth Plane promotion until `reset_quarantine` (`pentagem-cli quota reset`).
3. **Single-Use HITL `confirmation_token` & DPAPI `nightly_queue.yaml` Tickets:** Issue and verify single-use TTL-bounded `confirmation_token` tokens cryptographically bound to `(operation, request_hash, cwd)` for interactive `HITL_HEAVY` calls, and sign/verify DPAPI-protected **Nightly Quota Tickets** (`nightly_queue.yaml`) authorizing unattended `02:00 AFK` workloads within computed `max_jobs` and quota bounds.

## Interfaces

- **Consumes:**
  - `DpapiSecretStore` from `issues/001-dpapi-auth-and-airgap-policy.md`
  - `ClockPort` from `issues/001-dpapi-auth-and-airgap-policy.md`
- **Produces:**
  - `WalSagaStore.create_job(job_id: str, kind: str, slug: str, workspace_root: Path, payload: dict[str, Any]) -> JobRecord`
  - `WalSagaStore.transition_job(job_id: str, new_state: JobState, payload: dict[str, Any] | None = None) -> JobRecord`
  - `WalSagaStore.get_job(job_id: str) -> JobRecord | None`
  - `WalSagaStore.record_gate_approval(slug: str, gate: Literal["grill_1", "plan", "grill_2", "build", "zero_publish"], approved: bool, note: str = "") -> GateState`
  - `WalSagaStore.assert_stage_unlocked(slug: str, target_stage: str) -> None`
  - `AutoQuotaPacer.compute_envelope(live_cu_balance: float, days_left: int, monthly_pool_cu: float = 2000.0) -> QuotaEnvelope`
  - `AutoQuotaPacer.check_and_reserve(operation: str, cost_cu: float, badge_state: str, cwd: Path, request_hash: str, confirmation_token: str | None = None, nightly_ticket: VerifiedNightlyTicket | None = None) -> QuotaDecision`
  - `AutoQuotaPacer.reset_quarantine(reason: str) -> None`
  - `NightlyTicketManager.sign_queue(queue_path: Path) -> Path`
  - `NightlyTicketManager.verify_queue(queue_path: Path) -> VerifiedNightlyTicket`

## Review Focus

- **Mid-transaction WAL crash recovery:** Reopening `WalSagaStore` over an interrupted WAL state recovers cleanly without duplicate transition side effects or corrupt JSON state -> verified by simulated uncommitted/WAL-checkpoint test.
- **Immediate `Pro -> Flash` quarantine latch:** Passing `badge_state="FLASH_DOWNGRADED"` or `QUOTA_COOLDOWN` immediately trips quarantine (`MODEL_DOWNGRADED`), rejects subsequent un-reset dispatches, and recovers cleanly only after explicit `reset_quarantine` -> verified by state-transition test.
- **`15%` Ultra CU reserve floor enforcement:** When `live_cu_balance` drops at or below `monthly_pool_cu * 0.15` (`300.0` of `2000.0`), `available_cu` is `0.0` and heavy CU reservations are blocked -> verified by boundary math tests (`300.0` vs `301.0`, `days_left=1` vs `days_left=0` division guard).
- **Single-use `confirmation_token` cross-request & replay rejection:** Replaying a consumed `confirmation_token` or applying a valid token for `opA` / `cwdA` to `opB` / `cwdB` / modified `request_hash` fails closed with `QUOTA_CONFIRMATION_REQUIRED` -> verified by token-binding tests.
- **Unsigned or byte-tampered `nightly_queue.yaml` rejection:** Modifying even one job parameter or `max_jobs` in `nightly_queue.yaml` after `sign_queue` causes `verify_queue` to fail closed before scheduling any `02:00 AFK` job -> verified by YAML tamper test.

## Verification & SLO Gate

- `pytest -m "not hitl"` and `ruff check .` pass cleanly with fake `DpapiBackendPort` and fake `ClockPort`.
- **PVQ Triad Formal Verification (`PVQ Kernel #2`):** Author Triad formal spec proving:
  - *Safety:* Zero CU overdraft below the `15%` reserve floor, zero `Pro -> Flash` downgraded output commits, and autonomous continuation counter bound `<= 12`.
  - *Reachability Canary:* Healthy `Pro` session within derived `daily_cu_budget` and valid gate approval reaches `COMPLETED`.
  - *Weak-Fairness Liveness:* Quarantined or interrupted sagas deterministically converge to `QUARANTINED` (and `RECOVERED`/`RESET` on explicit reset) rather than sticking in ambiguous `RUNNING` state.
- Mandatory red-first concrete code mutation proof via `pvq_solve`, sealed `.formal/invariants.lock`, and 3-line `SPEC_AUDIT.md` contract card.

## Acceptance criteria

- [ ] `WalSagaStore` persists crash-safe SQLite WAL job lifecycles, `telemetry_ledger`, and Double-Grill stage locks (`grill_1`, `grill_2`, `build`).
- [ ] `AutoQuotaPacer` computes dynamic CU/research budgets with `15%` reserve floor, rolling 24h window tracking, `Pro -> Flash` quarantine latch, and explicit `reset_quarantine`.
- [ ] Single-use HITL `confirmation_token` and DPAPI-signed `nightly_queue.yaml` **Nightly Quota Ticket** verification fail closed on tampering, expiry, or replay.
- [ ] Triad spec + red-first mutation proof + `.formal/invariants.lock` + 3-line `SPEC_AUDIT.md` verified via `pvq_solve` and `pvq_check_invariants`.

## Blocked by

- Blocked by `issues/001-dpapi-auth-and-airgap-policy.md`

## User stories addressed

- User story 20
- User story 22
- User story 23
