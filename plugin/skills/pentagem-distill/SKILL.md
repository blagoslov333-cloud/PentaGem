---
name: pentagem-distill
description: "Run PentaGem /distill 6-stage falsification, thread harvest, Clean-Room notebook curation, Double-Grill gates, and 02:00 AFK nightly queues."
---

# PentaGem `/distill` Pipeline Playbook

Orchestrates the 6-stage empirical distillation pipeline, Gemini thread harvesting, Clean-Room NotebookLM curation, Double-Grill HITL gates, and `02:00 AFK` signed nightly queues on top of `pentagem_control`, `bridge_notebook_sync`, `bridge_gemini_app`, `bridge_colab_compute`, and `bridge_asset_lookup`.

Load `pentagem` alongside this skill whenever dispatching bridge tools.

## Mode Routing

- **`/distill <topic | idea | problem>`:** Execute the 6-stage falsification pipeline below (`slug` derived deterministically).
- **`/distill harvest <gemini-url...>`:** Call `pentagem_control(action="harvest_threads", thread_urls=[...], slug=..., workspace_root=...)` and deduplicate-sync normalized notes into the workspace Second Brain / NotebookLM via `bridge_notebook_sync`.
- **`/distill curate <notebook-id>`:** Call `bridge_notebook_sync(action="clean_room_fork", notebook_id=..., slug=..., version=..., workspace_root=...)` to mint `distill-<slug>-v(N+1)` and mark the superseded notebook `[ARCHIVED]`.
- **`/distill nightly` / `status`:** Check health, quotas, and signed queue tickets via `pentagem_control(action="daemon_health" | "quota_status" | "airgap_status" | "enqueue_nightly")`.

## 6-Stage Distillation Pipeline

1. **Stage 1 — Seed & Repo Grounding (`01_seed.md`):**
   - Ground context with `bridge_notebook_sync(action="compile_context_pack", workspace_root=..., include_second_brain=True)` and initialize stage state via `pentagem_control(action="distill_stage", slug=..., stage="1", workspace_root=...)`.
   - **Grill #1 Gate (Mandatory Before Research):** Confirm scope, falsifiable assumptions, and budget with the user (`ask_question` / `/grill-me`), then record approval: `pentagem_control(action="approve_gate", slug=..., gate="grill_1", approved=True, workspace_root=...)`.

2. **Stage 2 — Deep Research (`02_research/`):**
   - Advance state via `pentagem_control(action="distill_stage", slug=..., stage="2", workspace_root=...)` (fails closed with `GATE_BLOCKED` if `grill_1` is unapproved).
   - Dispatch `bridge_gemini_app(tool="deep_research", prompt=..., confirmation_token=..., async_queue=True, workspace_root=...)` after explicit user approval of the single-use `confirmation_token`.
   - Park reactively via `pentagem-cli wait --job-id <id>` (never `schedule()` loops) and verify no `MODEL_DOWNGRADED` or `QUOTA_COOLDOWN` occurred.

3. **Stage 3 — NotebookLM Truth Plane Sync (`03_synthesis.md`):**
   - Upload Seed, Deep Research, and Context Packs via `bridge_notebook_sync(action="sync_sources", notebook_id=..., file_paths=[...], workspace_root=...)` and wait for `ACTIVE`/`INDEXED`/`READY` status.
   - Extract cited synthesis via `bridge_notebook_sync(action="notebook_chat", notebook_id=..., question=..., workspace_root=...)` and optional deliverables via `bridge_notebook_studio`.

4. **Stage 4 — Adversarial Red-Team & Falsification Thresholds:**
   - Run clean-session adversarial critique via `bridge_gemini_app` and define concrete numeric `GO | PIVOT | KILL` thresholds in `04_falsification_contract.json`.

5. **Stage 5 — Empirical Proof Spike:**
   - Run deterministic local benchmarks or headless Colab validation via `bridge_colab_compute(action="execute_job", exact_tier_only=True, ...)` (so hardware tiers never downgrade silently during benchmarks).
   - Evaluate measured metrics against contract thresholds using `pentagem_control(action="evaluate_and_handoff", slug=..., metrics=..., thresholds=..., fallback_verdict=..., workspace_root=...)`.

6. **Grill #2 Gate & Stage 6 — Build Handoff (`06_technical_spec.md`, `issues/prd.md`):**
   - Run interactive architectural alignment (`/grill-me`) and obtain explicit build approval before recording `approve_gate(gate="grill_2", approved=True)` and `approve_gate(gate="build", approved=True)`.
   - Advance `pentagem_control(action="distill_stage", slug=..., stage="6", ...)` and hand off to `to-spec` / `prd-to-issues` / `implement-spec`.

## Overnight `02:00 AFK` Queues & Hard Guardrails

- Validate signed queues via `pentagem-cli nightly sign --queue-path <yaml>` and `pentagem_control(action="enqueue_nightly", nightly_ticket_path=...)`; inspect balances with `pentagem-cli quota status`.
- Enforce Zero-Publish local staging, `.pentagem.toml` Airgap boundaries (`clients` default `CLIENT_CONFIDENTIAL`), and `< 12` continuation ceiling (`PreInvocation` terminates runaway loops).
