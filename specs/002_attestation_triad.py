"""PVQ Kernel #1 Triad Formal Specification for Context Attestation & Airgap Policy."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AttestationModelState:
    """Bounded state machine for ContextAttestationVerifier + AirgapPolicy."""

    ctx_present: bool = False
    hmac_valid: bool = False
    within_skew: bool = False
    nonce_fresh: bool = False
    airgap_allowed: bool = False
    cloud_invoked: bool = False
    verified_reached: bool = False
    nonce_count: int = 0
    max_nonces: int = 2


def step_verify_and_authorize(
    state: AttestationModelState,
    ctx_present: bool,
    hmac_valid: bool,
    within_skew: bool,
    nonce_fresh: bool,
    airgap_allowed: bool,
) -> AttestationModelState:
    """Transition modeling ContextAttestationVerifier.verify_and_authorize."""
    # Prune expired nonces first (weak-fairness liveness)
    pruned_count = (
        max(0, state.nonce_count - 1)
        if state.nonce_count >= state.max_nonces
        else state.nonce_count
    )

    if not (ctx_present and hmac_valid and within_skew and nonce_fresh):
        return AttestationModelState(
            ctx_present=ctx_present,
            hmac_valid=hmac_valid,
            within_skew=within_skew,
            nonce_fresh=nonce_fresh,
            airgap_allowed=airgap_allowed,
            cloud_invoked=False,
            verified_reached=False,
            nonce_count=pruned_count,
            max_nonces=state.max_nonces,
        )

    next_nonces = min(state.max_nonces, pruned_count + 1)
    if not airgap_allowed:
        return AttestationModelState(
            ctx_present=True,
            hmac_valid=True,
            within_skew=True,
            nonce_fresh=True,
            airgap_allowed=False,
            cloud_invoked=False,
            verified_reached=False,
            nonce_count=next_nonces,
            max_nonces=state.max_nonces,
        )

    return AttestationModelState(
        ctx_present=True,
        hmac_valid=True,
        within_skew=True,
        nonce_fresh=True,
        airgap_allowed=True,
        cloud_invoked=True,
        verified_reached=True,
        nonce_count=next_nonces,
        max_nonces=state.max_nonces,
    )


def safety_invariants(state: AttestationModelState) -> bool:
    """Safety: 0 cloud invocations when attestation fails or airgap denies."""
    if state.cloud_invoked:
        return (
            state.ctx_present
            and state.hmac_valid
            and state.within_skew
            and state.nonce_fresh
            and state.airgap_allowed
        )
    return True


def non_vacuity_canary() -> bool:
    """Reachability Canary: valid attested + allowlisted call reaches VerifiedInvocation."""
    s0 = AttestationModelState()
    s1 = step_verify_and_authorize(
        s0,
        ctx_present=True,
        hmac_valid=True,
        within_skew=True,
        nonce_fresh=True,
        airgap_allowed=True,
    )
    return s1.verified_reached and s1.cloud_invoked and safety_invariants(s1)


def liveness_goals() -> bool:
    """Weak-Fairness Liveness: nonce store remains bounded without starving live requests."""
    s0 = AttestationModelState(nonce_count=2, max_nonces=2)
    s1 = step_verify_and_authorize(
        s0,
        ctx_present=True,
        hmac_valid=True,
        within_skew=True,
        nonce_fresh=True,
        airgap_allowed=True,
    )
    return s1.nonce_count <= s1.max_nonces and s1.verified_reached
