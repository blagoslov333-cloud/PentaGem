# PentaGem (AI⁵) Domain Glossary

Canonical ubiquitous language governing the five-platform orchestration fabric uniting Antigravity, Google Drive, Google Colab, Gemini Notebook, and Gemini App under zero-GUI chat and CLI automation.

## Language

**CAS Blob**:
An immutable, content-addressed binary or text artifact sealed on local storage only after passing byte-level secret and sensitivity-tier inspection.
_Avoid_: Temp file, staging payload, cache item

**Context Attestation**:
A single-use, time-bounded cryptographic proof binding an active conversation, tool invocation, and host working directory so the daemon can enforce project isolation fail-closed even if an upstream lifecycle hook times out.
_Avoid_: Workspace argument, trusted path string

**Airgap Policy**:
The per-project containment boundary that keeps confidential client work strictly on local storage by default unless an explicit, signed project allowlist authorizes an isolated cloud execution surface.
_Avoid_: Cloud toggle, privacy flag

**Nightly Quota Ticket**:
A cryptographically signed overnight execution envelope whose compute and research budgets are automatically derived from the live remaining monthly subscription balance and billing-cycle days left, rather than manually invented daily numbers.
_Avoid_: Static cron config, manual daily cap

**Auto Quota Pacer**:
The metering engine that queries live subscription compute balances and rolling empirical usage ledgers to pace autonomous and heavy workloads safely across the remaining days of the monthly cycle.
_Avoid_: Hardcoded rate limiter, guesswork budget

**Chunked Proxy Stream**:
A zero-cloud-cost binary transfer channel that streams multi-hundred-megabyte **CAS Blobs** directly between the local host and an ephemeral compute runtime proxy without placing user OAuth tokens inside the remote virtual machine.
_Avoid_: Mounted Drive folder, paid bucket URL

**Workload-Aware Fallback**:
The compute scheduling rule that steps down across available accelerator tiers and resumes from **CAS Blob** checkpoints for training and media jobs, while enforcing exact hardware tier matching for empirical latency benchmarks.
_Avoid_: Blind GPU downgrade, hard global fail

**Context Pack**:
A semantically chunked, word-bounded knowledge bundle compiled from the primary local vault and repository sources so full project context indexes cleanly without silent truncation.
_Avoid_: Raw vault dump, monolithic markdown upload

**Clean-Room Fork**:
A fresh versioned knowledge notebook populated exclusively with validated active **Context Packs** while marking the superseded version archived when contaminated sources must be pruned.
_Avoid_: UI click-delete, in-place source overwrite
