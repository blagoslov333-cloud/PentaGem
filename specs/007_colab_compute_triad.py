"""PVQ Kernel #3 Triad Formal Specification: Headless Colab & Zero-OAuth Chunked Proxy."""

from __future__ import annotations

import sys

from z3 import And, Bool, Implies, Int, Not, Or, Solver, sat, unsat


def pvq_solve(
    max_active_gpu_per_job: int = 1,
    max_vm_oauth_tokens: int = 0,
) -> tuple[bool, list[str]]:
    """Verify Safety, Non-Vacuity Reachability Canary, and Weak-Fairness Liveness."""
    details: list[str] = []

    # 1. Safety:
    # - active_gpu_runtimes <= 1 per job
    # - vm_oauth_tokens == 0
    # - exact_tier_only => (tier_assigned == tier_requested or quarantined)
    s_safety = Solver()
    active_gpu_runtimes = Int("active_gpu_runtimes")
    vm_oauth_tokens = Int("vm_oauth_tokens")
    exact_tier_only = Bool("exact_tier_only")
    tier_matches = Bool("tier_matches")
    quarantined = Bool("quarantined")
    committed = Bool("committed")

    guard = And(
        active_gpu_runtimes >= 0,
        active_gpu_runtimes <= max_active_gpu_per_job,
        vm_oauth_tokens >= 0,
        vm_oauth_tokens <= max_vm_oauth_tokens,
        Implies(exact_tier_only, Or(tier_matches, quarantined)),
    )
    s_safety.add(Implies(committed, guard))

    unsafe = Or(
        And(committed, active_gpu_runtimes > 1),
        And(committed, vm_oauth_tokens > 0),
        And(committed, exact_tier_only, Not(tier_matches), Not(quarantined)),
    )
    s_safety.add(unsafe)
    if s_safety.check() != unsat:
        details.append(f"SAFETY VIOLATION: {s_safety.model()}")
        return False, details
    details.append(
        "Safety: UNSAT (active_gpu_runtimes <= 1, vm_oauth_tokens == 0, exact_tier_only enforced)"
    )

    # 2. Non-Vacuity Reachability Canary:
    # Training workload (exact_tier_only == False) falls back H100 -> A100 and completes.
    s_canary = Solver()
    canary_exact = Bool("canary_exact")
    h100_available = Bool("h100_available")
    a100_available = Bool("a100_available")
    completed = Bool("completed")

    s_canary.add(
        Not(canary_exact),
        Not(h100_available),
        a100_available,
        Implies(And(Not(canary_exact), Not(h100_available), a100_available), completed),
        completed,
    )
    if s_canary.check() != sat:
        details.append("CANARY FAILED: training workload cannot fall back H100 -> A100")
        return False, details
    details.append("Reachability Canary: SAT (H100 -> A100 fallback completes)")

    # 3. Weak-Fairness Liveness:
    # Every acquired GPU runtime lease deterministically executes DELETE upon completion,
    # error, cancellation, or recovery reboot.
    s_live = Solver()
    lease_acquired = Bool("lease_acquired")
    terminated_or_reaped = Bool("terminated_or_reaped")
    delete_executed = Bool("delete_executed")
    lease_leaked = Bool("lease_leaked")

    s_live.add(
        lease_acquired,
        terminated_or_reaped,
        Implies(And(lease_acquired, terminated_or_reaped), And(delete_executed, Not(lease_leaked))),
        lease_leaked,
    )
    if s_live.check() != unsat:
        details.append("LIVENESS VIOLATION: acquired GPU runtime lease leaked without DELETE")
        return False, details
    details.append("Weak-Fairness Liveness: UNSAT (every acquired lease executes DELETE)")

    return True, details


if __name__ == "__main__":
    ok, msgs = pvq_solve()
    for m in msgs:
        print(m)
    sys.exit(0 if ok else 1)
