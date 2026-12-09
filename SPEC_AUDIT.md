# SPEC_AUDIT.md

## 002 — Fail-Closed Attestation & Hooks (`specs/002_attestation_triad.py`)
- **Proven Law:** Every `CLIENT_CONFIDENTIAL` cloud call requires a valid, unexpired, non-replayed, HMAC-verified `AttestationContext` bound to the active workspace; missing, tampered, expired, or replayed contexts fail closed (`ATTESTATION_REQUIRED` / `ATTESTATION_REPLAY_BLOCKED`).
- **Assumed Preconditions:** Host DPAPI secret store (`DpapiSecretStore`) seals the HMAC key; `ClockPort` provides monotonic/UTC timestamps for expiry checks; `AirgapPolicyLoader` enforces workspace sensitivity.
- **Explicit Out-of-Scope & Cryptographic Receipt:** Side-channel timing attacks on Python `hmac.compare_digest` and OS-level kernel memory inspection are out of scope; sealed `specs/002_attestation_triad.py` SHA-256 `d615877251d07f2f8874c6a1506c2d7cd7e76dbe3e1a909fa01df1c26dbf392b`.
