---
name: pentagem
description: "Zero-TCP $0 PentaGem (AI5) bridge for Gemini App, NotebookLM REST/Studio, headless Colab GPU/CPU compute, CAS cache, and daemon control."
---

# PentaGem (AI5) Playbook (`$0` Zero-TCP Orchestration)

Use the 6 Deep MCP tools exposed by `pentagemd` via `pentagem-mcp-proxy` (`\\.\pipe\pentagem_mcp`) whenever any plugin or chat needs multimodal generation, web/Deep Research, NotebookLM knowledge synthesis or Studio outputs, or headless Google Colab CPU/GPU compute. Always query `<workspace>/.trigem_assets/` (PentaGem's backward-compatible CAS asset directory) first via `bridge_asset_lookup`, run browser automation strictly over `--remote-debugging-pipe` (`\\.\pipe\pentagem_cdp`, `0` listening TCP ports, `SW_SHOWMINNOACTIVE`, zero `os-pilot` focus steal), and never silently fall back to paid `gemini-api` or `image-generator`.

## Module 1: Gemini App 7 Tools + `ask_upload` (`bridge_gemini_app`)

Dispatch through `bridge_gemini_app` with `tool`, `prompt`, `workspace_root`, optional `aspect_ratio`, `duration`, `output_format`, `attachment_paths`, `notebook_id`, `notebook_title`, `force_refresh`, and optional `confirmation_token`:

| Tool | Quota Class | Execution & Extraction Path |
|---|---|---|
| `create_image` | `AFK_LIGHT` | Background tab image readiness (`complete && naturalWidth >= 128`); silent CDP download demux or `canvas.drawImage` capture into `.trigem_assets/`. |
| `create_video` | `HITL_HEAVY` | Veo video generation (`16:9` / `9:16`, `Video` / `GIF`) + silent CDP download under target-scoped Download Mutex. |
| `create_music` | `HITL_HEAVY` | Lyria track generation (`Short` / `Standard`, vocals/genre) + silent audio download under Download Mutex. |
| `canvas` | `AFK_LIGHT` | Extracts generated Canvas code/artifacts to UTF-8 file in `.trigem_assets/`. |
| `guided_learning` | `AFK_LIGHT` | Structured tutoring output written directly to UTF-8 `.md`. |
| `deep_research` | `HITL_HEAVY` | Requires Quota Gate `confirmation_token`; monitors research completion and saves `.md` report. |
| `search_google` | `AFK_LIGHT` | Web-grounded answer written to UTF-8 `.md` with Pro badge verification. |
| `ask_upload` | `AFK_LIGHT` | Attaches local files via `DOM.setFileInputFiles` or selects a Notebook by `notebook_id` / `notebook_title`; saves `.md`. |

## Module 2: NotebookLM REST v1 + 8 Studio Tools (`bridge_notebook_sync`, `bridge_notebook_studio`)

- **`bridge_notebook_sync` (REST-first + Zero-TCP Chat):**
  - Uses official `$0` `notebook.googleapis.com/v1` (`displayName` / `textContent` / `mimeType` / `updateMask`) with DPAPI PKCE OAuth (`X-Goog-User-Project`) for `create_notebook`, `get_notebook`, `list_notebooks`, `update_notebook`, `resolve_notebook_title`, `compile_context_pack` (`<= 400k` words/chunk, `< 100 ms` warm NVMe index), and `sync_sources` (polls sources until `ACTIVE`, `STATE_ACTIVE`, `INDEXED`, or `READY`). *(Note: Notebook API v1 `DELETE` returns `501 UNIMPLEMENTED` -> reuse dedicated project notebooks or Clean-Room Fork.)*
  - Executes REST-omitted actions over `\\.\pipe\pentagem_cdp`: `notebook_chat` (background DOM query with cited response extraction), `create_note`, and `clean_room_fork` (`distill-<slug>-v(N+1)` + `[ARCHIVED]` tag on superseded notebook).
- **`bridge_notebook_studio` (8 Studio Generators):**
  - Generates `audio_overview`, `video_overview` (`HITL_HEAVY`), `reports`, `slide_deck`, `infographic`, `flashcards`, `quiz`, and `mind_map` (`AFK_LIGHT`) for `notebook_id`.
  - Extracts outputs in strict 3-tier order: native silent CDP download (`download_demuxer`) -> `scf.usercontent.goog` OOPIF `[data-app-data]` extraction -> `same_origin_dom` `<artifact-viewer>` `.md`/`.html`; fails loudly with `EXTRACTION_FAILED` rather than writing stubs.

## Module 3: Headless Zero-OAuth Colab Compute (`bridge_colab_compute`)

Runs Colab CPU/GPU workloads headlessly without foreground browser tabs for both interactive sessions and `02:00 AFK` schedules (`colaboratory.googleapis.com/v1beta` + Jupyter WebSocket `/api/kernels/{id}/channels` over `X-Colab-Runtime-Proxy-Token`):

- **Actions:** `execute_job`, `stream_cas_in`, `stream_cas_out`, `checkpoint_status`, `reap_runtime`, `probe_quota`.
- **Hardware & Benchmarks:** Supports `accelerator_tier` (`H100`, `A100`, `L4`, `T4`, `CPU`). Pass `exact_tier_only=True` on Stage-5 empirical benchmarks so unavailable tiers fail closed instead of skewing numbers; omit it for training/media workloads (`H100 -> A100 -> L4` fallback with NVMe CAS checkpoint resume).
- **Zero-OAuth & Guaranteed Reaper:** `validate_zero_oauth` blocks Google OAuth headers from ever reaching Colab proxy URLs. Active leases persist in SQLite WAL and unconditionally invoke `DELETE /v1beta/runtimes/{id}` on completion or via `reap_runtime`.

## Module 4: Cache-Before-Gate, Security Containment & CLI Diagnostics (`bridge_asset_lookup`, `pentagem_control`)

1. **Cache-Before-Gate:** With `force_refresh=False`, calls query `<workspace>/.trigem_assets/` (`bridge_asset_lookup` by `request_hash`, `sha256`, `tool`, or `job_id`) before spending quota or launching Chrome tabs.
2. **Fail-Closed `_trusted_ctx` & `.pentagem.toml` Airgap:** `PreToolUse` signs `_trusted_ctx`; `pentagemd` rejects missing, expired (`> 60 s`), or replayed nonces. Missing or corrupt `.pentagem.toml` fails closed to `CLIENT_CONFIDENTIAL` (local CAS only; sign exceptions with `pentagem-cli airgap sign --workspace-root <path> ...`). Filesystem-root `cwd` (e.g., `G:\`) resolves `.pentagem.toml` strictly from explicit child `workspace_root`.
3. **Single-Use `confirmation_token` Law:** Never replay, guess, or self-supply a `confirmation_token` for heavy operations; obtain explicit human approval per `(operation, request_hash)`. Keep outputs staged locally behind Zero-Publish.
4. **Reactive Wait & Remediation:**
   - Never use `schedule()` polling loops; run `pentagem-cli wait --job-id <id> [--timeout-s <n>]` in a background command.
   - `AUTH_REQUIRED` -> ask user to run `pentagem-cli auth google` (PKCE OAuth) or `pentagem-cli auth chrome` (non-CDP clean login on `~/.pentagem/chrome-profile`), never bypass CAPTCHA/2FA.
   - `QUOTA_COOLDOWN` / `MODEL_DOWNGRADED` -> output quarantined automatically; check `pentagem-cli quota status`.
   - Supervisor / Daemon inspection -> `pentagem-cli daemon status|start|stop` and `pentagem-cli cdp status|stop`.
