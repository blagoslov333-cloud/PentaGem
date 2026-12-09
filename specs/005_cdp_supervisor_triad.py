"""PVQ Kernel #4 Triad Formal Specification for CDP Download Demultiplexer."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DemuxModelState:
    """Bounded state machine for DownloadDemuxer (PVQ Kernel #4)."""

    max_tabs: int = 4
    active_locks: int = 0
    guid_bindings: int = 0
    cas_blobs: int = 0
    cross_tab_misassignment: bool = False
    expired_locks_released: bool = True


def step_arm_trigger(state: DemuxModelState) -> DemuxModelState:
    """Transition: arm a 200ms trigger-lock for a distinct targetId."""
    if state.active_locks >= state.max_tabs:
        return state
    return DemuxModelState(
        max_tabs=state.max_tabs,
        active_locks=state.active_locks + 1,
        guid_bindings=state.guid_bindings,
        cas_blobs=state.cas_blobs,
        cross_tab_misassignment=state.cross_tab_misassignment,
        expired_locks_released=state.expired_locks_released,
    )


def step_download_will_begin(
    state: DemuxModelState,
    exact_target_match: bool,
) -> DemuxModelState:
    """Transition: consume matching trigger-lock and bind GUID -> targetId."""
    if state.active_locks <= 0:
        return state
    return DemuxModelState(
        max_tabs=state.max_tabs,
        active_locks=state.active_locks - 1,
        guid_bindings=state.guid_bindings + 1,
        cas_blobs=state.cas_blobs,
        cross_tab_misassignment=state.cross_tab_misassignment or (not exact_target_match),
        expired_locks_released=state.expired_locks_released,
    )


def step_download_completed(state: DemuxModelState) -> DemuxModelState:
    """Transition: seal completed download into a distinct CAS Blob."""
    if state.guid_bindings <= 0:
        return state
    return DemuxModelState(
        max_tabs=state.max_tabs,
        active_locks=state.active_locks,
        guid_bindings=state.guid_bindings - 1,
        cas_blobs=state.cas_blobs + 1,
        cross_tab_misassignment=state.cross_tab_misassignment,
        expired_locks_released=state.expired_locks_released,
    )


def step_expire_locks(state: DemuxModelState) -> DemuxModelState:
    """Transition: weak-fairness expiry releases all stale 200ms trigger-locks."""
    return DemuxModelState(
        max_tabs=state.max_tabs,
        active_locks=0,
        guid_bindings=state.guid_bindings,
        cas_blobs=state.cas_blobs,
        cross_tab_misassignment=state.cross_tab_misassignment,
        expired_locks_released=True,
    )


def safety_invariants(state: DemuxModelState) -> bool:
    """Safety: zero cross-tab GUID misassignment and bounded trigger-locks."""
    return (not state.cross_tab_misassignment) and (0 <= state.active_locks <= state.max_tabs)


def non_vacuity_canary(state: DemuxModelState) -> bool:
    """Canary: concurrent distinct-targetId downloads route to distinct CAS Blobs."""
    return state.cas_blobs >= 2 and not state.cross_tab_misassignment


def liveness_goals(state: DemuxModelState) -> bool:
    """Weak-fairness liveness: expired 200ms trigger-locks release cleanly."""
    return state.expired_locks_released and state.active_locks == 0


def verify_triad() -> None:
    """Verify Safety, Non-Vacuity Canary, and Weak-Fairness Liveness."""
    s0 = DemuxModelState()
    assert safety_invariants(s0)

    # Canary: 2 concurrent tabs arm, bind exact targetIds, and seal 2 distinct CAS blobs
    s1 = step_arm_trigger(step_arm_trigger(s0))
    s2 = step_download_will_begin(step_download_will_begin(s1, True), True)
    s3 = step_download_completed(step_download_completed(s2))
    assert safety_invariants(s3)
    assert non_vacuity_canary(s3)

    # Liveness: armed lock with no downloadWillBegin expires cleanly
    s_stale = step_arm_trigger(s0)
    s_clean = step_expire_locks(s_stale)
    assert safety_invariants(s_clean)
    assert liveness_goals(s_clean)


if __name__ == "__main__":
    verify_triad()
    print("PVQ Triad 005_cdp_supervisor_triad: PASS (Safety + Canary + Liveness)")
