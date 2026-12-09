## Parent PRD

`issues/prd.md`

## Metadata

- **Type:** AFK
- **Phase:** Phase 1
- **PVQ Required:** no
- **Evolve:** false

## What to build

Build the local NVMe **CAS Blob** engine, mandatory byte-level Stage-2A DLP gate, and `<workspace>/.trigem_assets/` Cache-Before-Gate compatibility layer (`bridge_asset_lookup`):

1. **Byte-Level Stage-2A Secret & DLP Scanner:** Inspect both path names/segments (blocking `.env*`, `credentials.json`, `*token*.json`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `~/.gemini/config/config.json`, `.ssh`, `.aws`, `.trigem`) and raw payload bytes/text (blocking PEM private-key headers, OAuth bearer tokens, Google API/refresh-token strings, and high-entropy secret blocks) *before* any **CAS Blob** is sealed or registered.
2. **Immutable SHA-256 NVMe CAS Store (`25 GB` Lease-Aware LRU):** Store verified artifacts atomically via temporary file + `os.fsync` + `os.replace` indexed under SHA-256 with the four canonical `TtlClass` values (`EPHEMERAL_24H`, `WORKING_BUS_30D`, `HUMAN_DELIVERABLE`, `VAULT_PERMANENT`), active lease ref-counts protecting in-flight checkpoints/deliverables, and configurable `max_bytes` (default `25 * 1024**3`) LRU eviction.
3. **Cache-Before-Gate `.trigem_assets/` Manifest & `bridge_asset_lookup`:** Implement deterministic `request_hash` generation, `<= 500 ms` Cache-Before-Gate lookups in `<workspace>/.trigem_assets/manifest.json` (`CACHE_HIT` returning immediately with `zero_paid_api_cost=True` and touching zero Chrome tabs or quota), and the full backward-compatible `BridgeResultEnvelope` output contract.

## Interfaces

- **Consumes:**
  - `AirgapPolicyLoader` from `issues/001-dpapi-auth-and-airgap-policy.md`
  - `ClockPort` from `issues/001-dpapi-auth-and-airgap-policy.md`
- **Produces:**
  - `TtlClass` enum (`EPHEMERAL_24H`, `WORKING_BUS_30D`, `HUMAN_DELIVERABLE`, `VAULT_PERMANENT`)
  - `BridgeResultEnvelope` schema (`status`, `tool`, `request_hash`, `sha256`, `artifact_path`, `cas_hash`, `zero_paid_api_cost`, `citations`, `confirmation_token`, `error_code`, `remediation`, `metadata`)
  - `DlpScanner.scan_path_and_bytes(path: Path | None, data: bytes) -> DlpScanResult`
  - `NvmeCasStore.put_blob(data: bytes, ttl_class: TtlClass, lease_id: str | None = None, source_path: Path | None = None) -> CasBlobRecord`
  - `NvmeCasStore.get_blob(sha256: str) -> Path`
  - `NvmeCasStore.acquire_lease(sha256: str, lease_id: str) -> None`
  - `NvmeCasStore.release_lease(sha256: str, lease_id: str) -> None`
  - `NvmeCasStore.evict_lru(max_bytes: int = 25 * 1024**3) -> EvictionReport`
  - `AssetCacheService.lookup(request_hash: str | None, sha256: str | None, tool: str | None, job_id: str | None, include_queue: bool, limit: int, workspace_root: Path) -> BridgeResultEnvelope`
  - `AssetCacheService.record_asset(workspace_root: Path, request_hash: str, tool: str, cas_record: CasBlobRecord, rel_artifact_path: str, citations: list[dict] | None = None) -> AssetManifestEntry`

## Review Focus

- **Secret path traversal & embedded key payload:** Passing `../.env`, `.gemini/config/config.json`, or PEM private-key bytes disguised inside a `.txt` payload fails with `ACCESS_DENIED` / `DLP_BLOCKED` before creating any CAS file or manifest entry -> verified by DLP rejection tests.
- **Lease-aware LRU eviction protection:** When total bytes exceed budget, `evict_lru` skips blobs holding an active `lease_id` or `VAULT_PERMANENT` / `HUMAN_DELIVERABLE` protection policy while reclaiming `EPHEMERAL_24H` and unleased `WORKING_BUS_30D` oldest entries -> verified using small injected byte cap (`max_bytes`).
- **Crash-safe atomic write hygiene:** Simulated write interruption leaves `.tmp` artifacts absent from committed SHA-256 index and intact prior blobs uncorrupted -> verified by failure-injection test.
- **`<= 500 ms` `bridge_asset_lookup` SLO:** Populated `.trigem_assets/manifest.json` returns `CACHE_HIT` with `zero_paid_api_cost=True` and `artifact_path` in well under `500 ms` without requiring Chrome or network adapters -> verified by timing assertion test.
- **Content-addressed deduplication & TTL promotion:** Putting identical bytes first as `EPHEMERAL_24H` and later as `HUMAN_DELIVERABLE` keeps one physical SHA-256 blob and upgrades retention tier monotonically -> verified by unit test.

## Verification & SLO Gate

- `pytest -m "not hitl"` and `ruff check .` pass cleanly with fake `ClockPort`.
- Observable benchmark verifies `AssetCacheService.lookup` completes in `<= 500 ms` on manifest entries; `evict_lru` verifies `25 GB` quota math under configurable test cap.
- Local NVMe read/write CAS throughput check verifies atomic seal path incurs minimal overhead (`>= 500 MB/s` synthetic uncontested read baseline on local disk or buffered assertion).

## Acceptance criteria

- [ ] `DlpScanner` blocks Stage-2A forbidden paths and secret byte patterns prior to CAS write.
- [ ] `NvmeCasStore` manages atomic SHA-256 **CAS Blobs** across all four canonical `TtlClass` values with lease protection and LRU eviction (`25 GB` default cap).
- [ ] `AssetCacheService.lookup` matches `TriGem`'s `bridge_asset_lookup` envelope contract within `<= 500 ms` (`CACHE_HIT`, `zero_paid_api_cost=True`).
- [ ] All 5 Review Focus edge cases pinned with behavior tests; `ruff check .` passes.

## Blocked by

- Blocked by `issues/001-dpapi-auth-and-airgap-policy.md`

## User stories addressed

- User story 9
- User story 11
- User story 19
