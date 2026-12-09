## Parent PRD

`issues/prd.md`

## Metadata

- **Type:** AFK
- **Phase:** Phase 2
- **PVQ Required:** no
- **Evolve:** false

## What to build

Implement the remaining four signature-compatible bridge and control deep modules—preserving 100% backward compatibility with `TriGem`'s 43-plugin bridge contracts while running cleanly over PentaGem's zero-TCP supervisor, **Context Attestation**, **Auto Quota Pacer**, and `< 100 ms` NVMe **Context Packs**:

1. **`bridge_notebook_sync` (`NotebookSyncService`):** Route `sync_sources`, `create_notebook`, `get_notebook`, `list_notebooks`, `update_notebook`, `delete_notebook`, `resolve_notebook_title`, and `compile_context_pack` REST-first via injected `NotebookRestPort` (`notebook.googleapis.com/v1`), polling ingestion until every uploaded source reaches `ACTIVE` or `STATE_ACTIVE` before running Q&A. Support seamless compilation and chunked upload of `<= 400,000`-word `SecondBrainIndexer` **Context Packs**, CDP fallback for `notebook_chat` (capturing grounded citations), Drive URLs, and exact-label `create_note`, and **Clean-Room Fork** (`distill-<slug>-v(N+1)` populated solely with validated sources while marking the superseded notebook `[ARCHIVED]`).
2. **`bridge_notebook_studio` (`NotebookStudioService`):** Dispatch all 8 Studio generators (`audio_overview`, `slide_deck`, `video_overview`, `mind_map`, `reports`, `flashcards`, `quiz`, `infographic`) enforcing Cache-Before-Gate (`AssetCacheService`) -> `AutoQuotaPacer` / single-use HITL `confirmation_token` gating -> 3-tier extraction (`DownloadDemuxer` -> `scf.usercontent.goog` OOPIF `[data-app-data]` -> same-origin `<artifact-viewer>`, failing loudly with `EXTRACTION_FAILED` and zero stub files on selector drift).
3. **`bridge_gemini_app` (`GeminiAppBridgeService`):** Dispatch all 7 Gemini App tools (`create_image`, `create_video`, `create_music`, `canvas`, `guided_learning`, `deep_research`, `search_google`) plus `ask_upload`, checking `Pro -> Flash` model badge state before committing results to disk or deliverables (latching `MODEL_DOWNGRADED` quarantine immediately on Flash fallback), enforcing `zero_paid_api_cost=True`, and staging all outputs strictly locally under Zero-Publish.
4. **`pentagem_control` (`ControlService` & Zero-LLM Macro Engine):** Execute compiled distillery macros with `model_calls = 0` enforcing Double-Grill gates (`grill_1` before Stage-2, `grill_2` + `build` before Stage-6), plus `harvest_threads`, `evaluate_and_handoff`, `approve_gate`, `quota_status`, `quota_reset`, `enqueue_nightly`, `airgap_status`, and `daemon_health`.

## Interfaces

- **Consumes:**
  - `ContextAttestationVerifier` from `issues/002-fail-closed-attestation-and-hooks.md`
  - `AssetCacheService`, `BridgeResultEnvelope`, `NvmeCasStore` from `issues/003-nvme-cas-dlp-and-asset-cache.md`
  - `SecondBrainIndexer`, `TriZoneDriveAdapter` from `issues/004-trizone-drive-and-second-brain-packs.md`
  - `CdpSupervisor`, `DownloadDemuxer` from `issues/005-zero-tcp-cdp-supervisor-and-download-demux.md`
  - `WalSagaStore`, `AutoQuotaPacer`, `NightlyTicketManager` from `issues/006-wal-saga-auto-quota-pacer-and-nightly-ticket.md`
  - Injected boundary port: `NotebookRestPort`
- **Produces:**
  - `NotebookSyncService.handle(action: str | None = None, notebook_id: str | None = None, title: str | None = None, body: str | None = None, question: str | None = None, slug: str | None = None, version: int | None = None, page_size: int | None = None, file_paths: list[str] | None = None, urls: list[str] | None = None, drive_urls: list[str] | None = None, inline_markdown: dict[str, str] | None = None, include_second_brain: bool = False, force_refresh: bool = False, async_queue: bool = False, workspace_root: Path | None = None, trusted_ctx: dict[str, Any] | None = None) -> BridgeResultEnvelope`
  - `NotebookStudioService.handle(notebook_id: str, artifact_kind: str, custom_prompt: str | None = None, options: dict[str, Any] | None = None, force_refresh: bool = False, confirmation_token: str | None = None, async_queue: bool = False, workspace_root: Path | None = None, trusted_ctx: dict[str, Any] | None = None) -> BridgeResultEnvelope`
  - `GeminiAppBridgeService.handle(tool: str, prompt: str, aspect_ratio: str | None = None, duration: str | None = None, output_format: str | None = None, attachment_paths: list[str] | None = None, notebook_id: str | None = None, notebook_title: str | None = None, force_refresh: bool = False, confirmation_token: str | None = None, async_queue: bool = False, workspace_root: Path | None = None, trusted_ctx: dict[str, Any] | None = None) -> BridgeResultEnvelope`
  - `ControlService.handle(action: str, slug: str | None = None, stage: str | None = None, gate: str | None = None, approved: bool | None = None, thread_urls: list[str] | None = None, metrics: dict[str, Any] | None = None, thresholds: dict[str, Any] | None = None, passed: bool | None = None, fallback_verdict: str | None = None, nightly_ticket_path: str | None = None, job_id: str | None = None, parameters: dict[str, Any] | None = None, workspace_root: Path | None = None, trusted_ctx: dict[str, Any] | None = None) -> ControlResultEnvelope`

## Review Focus

- **43-plugin backward schema compatibility:** Assert all parameter names, enums, and `BridgeResultEnvelope` fields required by `TriGem`'s 4 `bridge_*` callers accept identical payloads cleanly -> verified by schema-parity test against legacy `TriGem` enums.
- **Ingestion polling gate (`ACTIVE | STATE_ACTIVE`):** `notebook_chat` refuses to fire queries while any uploaded **Context Pack** source stays in `PROCESSING`, retrying deterministically until `ACTIVE` or `STATE_ACTIVE` -> verified by state-sequence mock test.
- **Clean-Room Fork source curation & archival:** Executing `clean_room_fork` creates `distill-<slug>-v(N+1)` containing only validated active sources and renames/tags the superseded version `[ARCHIVED]` -> verified by REST + CDP port spy test.
- **Loud `EXTRACTION_FAILED` & `Pro -> Flash` rejection:** Selector drift in Studio extraction or a detected `Flash` badge in Gemini App quarantine/fail loudly without writing placeholder files or silently falling back to paid APIs -> verified by failure-mode tests.
- **Double-Grill gating & `model_calls == 0`:** `distill_stage` blocks Stage-2 (`research`) without `grill_1` approval and Stage-6 (`handoff`) without `grill_2` + `build`, while `MacroEngine` asserts zero LLM calls -> verified by stage-gate matrix test.

## Verification & SLO Gate

- `pytest -m "not hitl"` and `ruff check .` pass cleanly with fake `NotebookRestPort`, `CdpTransportPort`, and `DriveHttpPort`.
- Cache-Before-Gate hits across all bridge services resolve in `<= 500 ms` with zero browser/quota calls.
- Zero paid API calls (`zero_paid_api_cost=True` asserted on every returned envelope).

## Acceptance criteria

- [ ] `NotebookSyncService` handles CRUD, `ACTIVE | STATE_ACTIVE` source polling, `< 100 ms` **Context Pack** compilation/upload, citations, and **Clean-Room Fork**.
- [ ] `NotebookStudioService` supports all 8 Studio generators with 3-tier extraction and loud `EXTRACTION_FAILED`.
- [ ] `GeminiAppBridgeService` supports all 7 Gemini tools + `ask_upload` with `Pro -> Flash` quarantine and Zero-Publish local staging.
- [ ] `ControlService` enforces Double-Grill gates and executes `model_calls = 0` compiled macros.
- [ ] All 43-plugin signature parity tests and `ruff check .` pass cleanly.

## Blocked by

- Blocked by `issues/002-fail-closed-attestation-and-hooks.md`
- Blocked by `issues/004-trizone-drive-and-second-brain-packs.md`
- Blocked by `issues/005-zero-tcp-cdp-supervisor-and-download-demux.md`
- Blocked by `issues/006-wal-saga-auto-quota-pacer-and-nightly-ticket.md`

## User stories addressed

- User story 18
- User story 19
- User story 20
