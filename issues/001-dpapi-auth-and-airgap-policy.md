## Parent PRD

`issues/prd.md`

## Metadata

- **Type:** AFK
- **Phase:** Phase 1
- **PVQ Required:** no
- **Evolve:** false

## What to build

Bootstrap the clean `pentagem` Python 3.12+ package structure and `pytest`/`ruff` baseline inside `c:\Users\blagoslov333\F\PentaGem` (with zero imports from throwaway `spikes/`). Deliver an end-to-end tracer bullet for host secret protection, headless Google Desktop PKCE OAuth, clean non-CDP Chrome authentication launch, and fail-closed per-project **Airgap Policy** enforcement:

1. **Windows DPAPI Secret Store:** Encapsulate Windows `crypt32.dll` `CryptProtectData` / `CryptUnprotectData` behind an injected `DpapiBackendPort` so AFK tests run with deterministic fakes while production seals every secret and signature with per-purpose entropy and `os.replace` atomic storage. Zero plaintext token or secret files are permitted on disk.
2. **Desktop PKCE OAuth Manager & Clean Chrome Login:** Implement PKCE OAuth authorization and token refresh requesting `drive.file`, `drive.appdata`, `notebook`, and `colaboratory` scopes with an explicit `X-Goog-User-Project` quota/billing header over an injected `OAuthHttpPort`, storing refresh tokens exclusively through `DpapiSecretStore` and rejecting any silent fallback to ambient `gcloud` ADC. Add `ChromeCleanAuthBootstrap` behind `BrowserLauncherPort` to launch Chrome with a clean isolated profile and zero `--remote-debugging-*` flags for initial interactive Google Sign-In (`pentagem-cli auth chrome`).
3. **Fail-Closed `.pentagem.toml` Airgap Policy Loader & Signer:** Parse project `.pentagem.toml` manifests (`project_slug`, `sensitivity: PUBLIC | INTERNAL | CLIENT_CONFIDENTIAL`, `default_ttl_class`, and optional `[airgap_allowlist]` with `allow_zero_oauth_colab`, `dedicated_notebook_ids`, `expires_at_utc`, and `dpapi_signature_b64`). Enforce fail-closed behavior: corrupt TOML, missing or expired signatures, or mismatched workspace `cwd` bindings default `CLIENT_CONFIDENTIAL` projects to 100% local airgap (`0` cloud egress across `drive`, `colab`, `notebook`, and `gemini_app`).

## Interfaces

- **Consumes:** `None` (establishes boundary ports `DpapiBackendPort`, `OAuthHttpPort`, `BrowserLauncherPort`, and `ClockPort` for downstream slices).
- **Produces:**
  - `DpapiSecretStore.seal(plaintext: bytes, purpose: str) -> bytes`
  - `DpapiSecretStore.unseal(ciphertext: bytes, purpose: str) -> bytes`
  - `GooglePkceAuthManager.build_authorize_url(scopes: Sequence[str], redirect_uri: str) -> PkceChallenge`
  - `GooglePkceAuthManager.exchange_code(code: str, code_verifier: str, redirect_uri: str, quota_project: str) -> OAuthTokenRecord`
  - `GooglePkceAuthManager.get_access_token(required_scopes: Sequence[str]) -> AuthorizedHeaders` *(always populates `Authorization` and `X-Goog-User-Project`)*
  - `ChromeCleanAuthBootstrap.launch_clean_profile(profile_dir: Path) -> int`
  - `AirgapPolicyLoader.load(workspace_root: Path) -> AirgapPolicy`
  - `AirgapPolicyLoader.sign_allowlist(workspace_root: Path, allowlist: AirgapAllowlist) -> str`
  - `AirgapPolicyLoader.is_surface_allowed(policy: AirgapPolicy, surface: Literal["drive", "colab", "notebook", "gemini_app"], target_id: str | None = None) -> AirgapDecision`

## Review Focus

- **Wrong DPAPI `purpose` / entropy tampering:** Attempting to `unseal` bytes with a mismatched `purpose` or altered ciphertext raises `SecretTamperError` and never returns partial or corrupted plaintext -> verified by unit test with fake & real DPAPI adapters.
- **Corrupt or unreadable `.pentagem.toml`:** Syntax errors, unknown `sensitivity` enum values, or missing fields fail closed to `sensitivity="CLIENT_CONFIDENTIAL"` with all external cloud surfaces denied -> verified by malformed TOML test.
- **Allowlist expiry or cross-workspace signature replay:** Copying a valid `dpapi_signature_b64` block to another `workspace_root` `cwd` or testing past `expires_at_utc` via injected `ClockPort` invalidates the allowlist and returns `AIRGAP_BLOCKED` -> verified by time-travel and path-mismatch tests.
- **Missing quota project or OAuth scope:** Missing `X-Goog-User-Project` or any missing required scope (`notebook`, `colaboratory`, `drive.file`, `drive.appdata`) raises `AUTH_REQUIRED` with explicit CLI remediation instead of falling back to `gcloud` ADC -> verified against fake `OAuthHttpPort`.
- **Clean Chrome auth hygiene:** `ChromeCleanAuthBootstrap.launch_clean_profile` command arguments passed to `BrowserLauncherPort` contain zero `--remote-debugging-port` or `--remote-debugging-pipe` flags -> verified by argument-capture test.

## Verification & SLO Gate

- `pytest -m "not hitl"` passes across DPAPI seal/unseal, PKCE URL/code exchange/refresh, clean Chrome launch arguments, and `.pentagem.toml` Airgap Policy decisions with injected fakes (zero live network sockets, zero real browser launches, zero `time.sleep()`).
- `ruff check .` passes with zero warnings/errors.
- Zero plaintext token or secret artifacts written anywhere on disk in tests or runtime outputs; temporary atomic writes resolve via `os.replace`.

## Acceptance criteria

- [ ] `pentagem` package, test harness, and `ruff` configuration initialized without importing anything from `spikes/`.
- [ ] `DpapiSecretStore` seals and unseals secrets with per-purpose entropy and rejects tampered/wrong-purpose payloads.
- [ ] `GooglePkceAuthManager` completes PKCE flow and refresh with `X-Goog-User-Project` header, persisting tokens strictly via DPAPI.
- [ ] `ChromeCleanAuthBootstrap` builds a clean non-CDP launch profile with zero `--remote-debugging-*` flags.
- [ ] `AirgapPolicyLoader` fails closed on corrupt `.pentagem.toml`, enforces `CLIENT_CONFIDENTIAL` `0` cloud egress by default, and validates DPAPI-signed per-project allowlists bound to `cwd` and `expires_at_utc`.
- [ ] All AFK `pytest` scenarios and `ruff check .` pass cleanly.

## Blocked by

None - can start immediately

## User stories addressed

- User story 1
- User story 2
- User story 8
