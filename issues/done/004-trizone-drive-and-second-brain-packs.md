## Parent PRD

`issues/prd.md`

## Metadata

- **Type:** AFK
- **Phase:** Phase 1
- **PVQ Required:** no
- **Evolve:** true
- **Evolve Targets:** `SecondBrainIndexer.refresh_index` incremental `os.scandir` + SQLite scan loop
- **Fitness Command:** `pytest tests/test_second_brain_benchmark.py -q`
- **Generations:** 3

## What to build

Implement the Tri-Zone Google Drive REST v3 + local Command Center ingestion adapter and the `< 100 ms` NVMe Second Brain **Context Pack** compiler (`< 15 ms` warm delta SLO):

1. **Tri-Zone Google Drive Adapter:**
   - Machine metadata sync exclusively into `drive.appdata` (`sync_appdata_json`).
   - Binary bus uploads strictly into Stream-only `_pentagem_cas_bus` (`upload_cas_bus_blob`) using injected `DriveHttpPort` + `GooglePkceAuthManager`.
   - Human deliverables staged under canonical ASCII `G:\My Drive\Penta_OS\` (`00_Command_Center\`, `03_Deliverables\`, `SecondBrain_Vault\`), explicitly rejecting any programmatic write targeting `G:\My Drive\PentaGem (AI⁵)\`.
   - Read-only local ingestion of user-dropped files from `G:\My Drive\Penta_OS\00_Command_Center\` straight through `DlpScanner` -> `NvmeCasStore` as **CAS Blobs** (avoiding `drive.file` `404` failures on files created manually outside PentaGem's OAuth client).
2. **Sub-100ms Incremental Second Brain Indexer & Context Pack Compiler:**
   - Replace slow full `rglob` traversals (empirically measured at `189.59 ms` across `4,238` notes) with an incremental `os.scandir` + SQLite `(rel_path, mtime_ns, size, sha256)` cache across `c:\Users\blagoslov333\F\second-brain`.
   - Compile semantically chunked Markdown **Context Packs** bounded strictly at `<= 400,000` words and `<= 950 KB` UTF-8 per pack (well within NotebookLM's `500,000`-word / `1 MB` cap), splitting cleanly on Markdown heading and paragraph boundaries without dropping notes or splitting mid-fence.
   - Asynchronously mirror clean deltas into `G:\My Drive\Penta_OS\SecondBrain_Vault\` while excluding `.obsidian/workspace*` and `.trash/` churn files.

## Interfaces

- **Consumes:**
  - `GooglePkceAuthManager` from `issues/001-dpapi-auth-and-airgap-policy.md`
  - `NvmeCasStore`, `DlpScanner`, `TtlClass` from `issues/003-nvme-cas-dlp-and-asset-cache.md`
- **Produces:**
  - `TriZoneDriveAdapter.sync_appdata_json(name: str, payload: dict[str, Any]) -> str`
  - `TriZoneDriveAdapter.upload_cas_bus_blob(cas_hash: str) -> str`
  - `TriZoneDriveAdapter.stage_deliverable(cas_hash: str, rel_name: str, zone: Literal["00_Command_Center", "03_Deliverables"]) -> Path`
  - `TriZoneDriveAdapter.ingest_command_center_drops(command_center_dir: Path) -> list[CasBlobRecord]`
  - `SecondBrainIndexer.refresh_index(vault_root: Path) -> IndexDeltaReport`
  - `SecondBrainIndexer.compile_context_packs(vault_root: Path, query_filter: str | None = None, max_words_per_pack: int = 400_000, max_utf8_bytes: int = 950_000) -> list[ContextPackChunk]`
  - `SecondBrainMirror.sync_delta(vault_root: Path, mirror_root: Path) -> MirrorReport`

## Review Focus

- **Warm index latency across `4,500+` notes:** Benchmark over `4,500` synthetic Markdown files asserts warm `refresh_index` completes in `< 15 ms` (hard SLO `< 100 ms`) while accurately detecting 1 edited, 1 added, and 1 deleted file -> verified by deterministic benchmark test.
- **Word & UTF-8 cap semantic chunking:** Corpus or single note exceeding `400,000` words or `950 KB` UTF-8 splits deterministically along heading/paragraph boundaries across numbered **Context Pack** chunks with `100%` note coverage -> verified by word/byte boundary test.
- **Obsidian churn exclusion:** `.obsidian/workspace.json`, `.obsidian/workspace-mobile.json`, and `.trash/` files never enter SQLite **Context Packs** or trigger `SecondBrain_Vault\` mirror copies -> verified by exclusion filter test.
- **User-dropped file ingestion without `drive.file` `404`:** Reading user-dropped briefs/PDFs in a mocked `00_Command_Center\` folder ingests locally read-only through `DlpScanner` -> `NvmeCasStore` with zero REST `files.get` calls -> verified against spy `DriveHttpPort`.
- **Architecture folder protection:** Passing a path inside `G:\My Drive\PentaGem (AI⁵)\` raises `ZoneBoundaryError` before touching disk -> verified by boundary rejection test.

## Verification & SLO Gate

- `pytest -m "not hitl"` and `ruff check .` pass cleanly with fake `DriveHttpPort`.
- **Latency SLO Gate:** Deterministic synthetic benchmark over `4,500` `.md` notes passes `refresh_index` `< 15 ms` warm (median across 5 runs) and hard ceiling `< 100 ms`, keeping per-pack size `<= 400,000` words / `<= 950 KB` UTF-8.

## Acceptance criteria

- [ ] `TriZoneDriveAdapter` isolates `drive.appdata`, `_pentagem_cas_bus`, and `G:\My Drive\Penta_OS\`, protects `G:\My Drive\PentaGem (AI⁵)\`, and ingests `00_Command_Center\` local drops read-only without `drive.file` `404`.
- [ ] `SecondBrainIndexer` maintains an incremental `os.scandir` + SQLite index meeting `< 15 ms` warm / `< 100 ms` hard SLO across `>= 4,500` synthetic notes.
- [ ] `compile_context_packs` chunks packs strictly at `<= 400,000` words / `<= 950 KB` UTF-8 and preserves headings/semantics.
- [ ] `SecondBrainMirror.sync_delta` mirrors changes excluding `.obsidian/workspace*` and `.trash/`.

## Blocked by

- Blocked by `issues/003-nvme-cas-dlp-and-asset-cache.md`

## User stories addressed

- User story 12
- User story 13
- User story 14
