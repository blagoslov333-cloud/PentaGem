# PentaGem (AI⁵) — Детайлен HITL Наръчник за Слайсове `010` и `011`

> **Статус на репото:** Всички 9 `Type: AFK` слайса (`001`–`009`) са завършени в `issues/done/`, преминали са `60 passed` (`pytest -m "not hitl"`) и `ruff check .` чисто (3× последователни прогона), а 4-те PVQ Triad ядра (`002`, `005`, `006`, `007`) са запечатани в `.formal/invariants.lock` и `SPEC_AUDIT.md`.
>
> Остават единствено двата `Type: HITL` слайса, които изискват твоето физическо присъствие, интерактивен Google вход и изрично потвърждение:
> - `issues/010-hitl-live-oauth-chrome-and-smoke-verification.md`
> - `issues/011-hitl-atomic-43-plugin-cutover.md`

---

## Секция 0 — Текущо състояние след завършеното production окабеляване

Всички модули, CLI команди, куки и MCP транспортът вече са **напълно окабелени и тествани**:

1. **`pentagem/cli.py` и инсталирани CLI команди (`pentagem-cli`, `pentagemd`, `pentagem-mcp-proxy`):**
   - Пакетът е инсталиран в editable режим (`pip install -e . --no-build-isolation --no-deps`), с `[tool.setuptools.packages.find] include = ["pentagem*"]` в `pyproject.toml`.
   - Всички подкоманди работят с реалните модули: `auth google`, `auth chrome`, `daemon start|stop|status`, `quota status|reset`, `airgap sign|verify`, `nightly sign|run`, `wait --job-id`, `cutover --verify|--apply|--rollback`.
2. **`pentagem/mcp_pipe.py` + `pentagem/mcp_proxy.py` + `pentagem/adapters_rest.py`:**
   - `serve_mcp_pipe()` стартира 8-инстанционен, многонишков `McpPipeServer` с 64-битови Win32 `ctypes` типове, fail-closed current-user SID DACL (`RuntimeError` при грешка), `<= 16 MiB` буфериран UTF-8 framing и пълни `inputSchema` + `notifications/*` / `ping` (0 `_meta.ui`); `pentagem-mcp-proxy` (`<= 70` реда) ползва `CreateFileW` + `WaitNamedPipeW` backoff и не блокира при notifications.
   - `build_default_mcp_server()` изисква `_trusted_ctx` **fail-closed за всички 6 инструмента** (вкл. `bridge_asset_lookup`), ползва `verified.cwd`, чисти `_trusted_ctx` преди `Cache-Before-Gate` хеширането и закача **лениви `httpx` REST адаптери** (`Notebook v1` за `bridge_notebook_sync` и `Colab v1beta` за `bridge_colab_compute` с условно почистване на изоставени GPU наеми при старт), щом има `%USERPROFILE%\.pentagem\oauth_token.dpapi` и `PENTAGEM_OAUTH_CLIENT_ID`.
   - `bridge_notebook_studio`, `bridge_gemini_app` и `notebook_chat` остават fail-closed с `AUTH_REQUIRED` (`zero_paid_api_cost=True`) до Фаза B2 (живите Chrome CDP селектори след `auth chrome` в `010`).
3. **`plugin/hooks.json`, `pentagem/hooks.py` и `pentagem/nightly_runner.py`:**
   - `plugin/hooks.json` декларира и трите куки (`SessionStart`, `PreInvocation`, `PreToolUse`), свързани към `pentagem.hooks:session_start`, `pentagem.hooks:pre_invocation` и `pentagem.hooks:pre_tool_use` с DPAPI-запечатан HMAC ключ (`~/.pentagem/attestation_hmac.dpapi`).
   - Всички 4 bridge/control услуги (`ControlService`, `NotebookSyncService`, `NotebookStudioService`, `GeminiAppBridgeService`) извикват коректно `verify_and_authorize(...)`.
   - `NightlyRunner` поддържа както чист YAML (`yaml.safe_load`), така и JSON в `nightly_queue.yaml`.
   - `CutoverManager.apply_or_rollback` инсталира/връща `plugin/` в target папката; включването/изключването на `trigem` и `colab-mcp` в Antigravity се прави единствено през **Antigravity Plugins Manager** (никога с директна редакция на `~/.gemini/config/config.json`).

---

## Част 1 — Детайлна инструкция за Issue `010` (Live OAuth, Clean Chrome & Smoke Verification)

**Цел на `010`:** Да докажеш реална Windows 11 DPAPI защита, интерактивен PKCE OAuth, чист не-CDP Chrome профил, 0 слушащи TCP портове, 0 кражба на OS фокус, реална връзка към Notebook/Colab/Drive и готовност за `02:00 AFK` Task Scheduler — **без да спираш все още старите `trigem` и `colab-mcp`**.

### Предпоставки
1. **Google Cloud проект** (`<YOUR_QUOTA_PROJECT_ID>`), в който са активирани:
   - Google Drive API
   - NotebookLM / Notebook API (`notebook.googleapis.com`)
   - Colab API (`colaboratory.googleapis.com`)
2. **Desktop OAuth 2.0 Client ID** (тип *Desktop App* в Google Cloud Console → Credentials) — ще имаш `client_id`.
3. **Google Chrome** инсталиран локално (`C:\Program Files\Google\Chrome\Application\chrome.exe`) и **Google Drive for Desktop** монтиран на `G:\My Drive\`.

---

### Стъпка 1.1 — Базов локален Pre-Flight check

Преди каквито и да е живи операции потвърди, че локалната база и 4-те формални PVQ ядра са зелени:

```powershell
cd C:\Users\blagoslov333\F\PentaGem
pytest -m "not hitl" -q
ruff check .
python specs\002_attestation_triad.py
python specs\005_cdp_supervisor_triad.py
python specs\006_wal_quota_triad.py
python specs\007_colab_compute_triad.py
```

**Очакван резултат:** `60 passed`, `All checks passed!`, и `exit code 0` на всички 4 PVQ скрипта.

---

### Стъпка 1.2 — Интерактивен Desktop PKCE OAuth (`auth google`) и DPAPI запечатване

Необходимите OAuth scopes (от `pentagem/oauth.py` / `REQUIRED_GOOGLE_SCOPES`):
- `https://www.googleapis.com/auth/drive.file`
- `https://www.googleapis.com/auth/drive.appdata`
- `https://www.googleapis.com/auth/notebook`
- `https://www.googleapis.com/auth/colaboratory`

1. **Интерактивен PKCE OAuth директно през `pentagem-cli`:**
   Попълни своя `CLIENT_ID` и `QUOTA_PROJECT` (задай и `$env:PENTAGEM_OAUTH_CLIENT_ID`, за да могат ленивите REST адаптери в `pentagemd` да зареждат токена автоматично):
   ```powershell
   $env:PENTAGEM_OAUTH_CLIENT_ID = "<YOUR_DESKTOP_CLIENT_ID>"
   pentagem-cli auth google --client-id "$env:PENTAGEM_OAUTH_CLIENT_ID" --quota-project "<YOUR_QUOTA_PROJECT_ID>" --interactive
   ```
   Копирай отпечатания `https://accounts.google.com/...` URL в браузъра, влез и постави `?code=` стойността от redirect адреса в терминала. Токенът се запечатва директно в `%USERPROFILE%\.pentagem\oauth_token.dpapi`.

2. **Задължителна проверка за 0 plaintext токени на диска:**
   ```powershell
   Get-ChildItem "$env:USERPROFILE\.pentagem" -Force
   Select-String -Path "$env:USERPROFILE\.pentagem\*" -Pattern "ya29\.|1//|refresh_token|access_token" -ErrorAction SilentlyContinue
   ```
   **Очакван резултат:** Файлът `oauth_token.dpapi` съществува, а `Select-String` връща **празен изход** (никакъв plaintext токен на диска; всички данни са криптирани през Windows `CryptProtectData`).

---

### Стъпка 1.3 — Clean non-CDP Chrome профил (`auth chrome`)

Целта е да създадеш чист изолиран Chrome профил с **0** `--remote-debugging-*` флагове, за да преминеш Google Sign-In и DBSC cookie binding без bot/automation предупреждения.

1. **Стартирай чистия Chrome профил с 1 команда:**
   ```powershell
   pentagem-cli auth chrome
   ```
   *(По подразбиране използва `%USERPROFILE%\.pentagem\chrome-profile` и автоматично намира Chrome на Windows с 0 `--remote-debugging-*` флагове.)*

2. **Какво правиш ръчно в отворения Chrome прозорец:**
   - Влез в своя Google акаунт (`accounts.google.com`).
   - Отвори веднъж и потвърди, че се зареждат чисто без bot/captcha предупреждения:
     - `https://gemini.google.com/` (провери, че виждаш Pro модела, а не принудителен Flash)
     - `https://notebooklm.google.com/`
     - `https://colab.research.google.com/`
   - **Затвори Chrome чисто** (X на прозореца или `Ctrl+Shift+Q`), за да се запишат сесиите и DBSC бисквитките на диска в `~/.pentagem/chrome-profile`.

---

### Стъпка 1.4 — Жив Zero-TCP CDP Supervisor & Zero-Focus проверка

Целта е да потвърдиш, че минимизираният Chrome се стартира с `SW_SHOWMINNOACTIVE` (`7`) през 49-байтова `FD 3/4` Win32 `lpReserved2` pipe структура, **не отваря нито един TCP debugging порт**, и **не краде фокус**.

1. Стартирай демона `pentagemd` (или `pentagem-cli daemon start` в отделен прозорец) и остави курсора си в терминала/редактора.
2. Провери в PowerShell, че новият Chrome процес **няма нито един слушащ TCP порт** (`0` резултата за `--remote-debugging-port`):
   ```powershell
   # Намери Chrome процесите, стартирани с --user-data-dir от .pentagem\chrome-profile
   Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" |
     Where-Object { $_.CommandLine -like '*chrome-profile*' } |
     Select-Object ProcessId, CommandLine

   # За всеки намерен ProcessId провери netstat за LISTENING TCP портове:
   $pids = (Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" |
     Where-Object { $_.CommandLine -like '*chrome-profile*' }).ProcessId
   netstat -ano | Select-String "LISTENING" | Where-Object {
     $line = $_.Line
     $pids | Where-Object { $line -match "\s+$_\s*$" }
   }
   ```
   **Очакван резултат:**
   - В `CommandLine` има `--remote-debugging-pipe` и **НЯМА** `--remote-debugging-port`.
   - `netstat -ano` филтърът за тези PID-ове връща **0 реда** (`0` слушащи CDP TCP порта).
   - По време на отваряне на фонов таб прозорецът на Chrome остава минимизиран и **не краде фокуса** от терминала.

---

### Стъпка 1.5 — Живи Google API (`Notebook v1` + `Colab v1beta`) и `AutoQuotaPacer`

1. **Проверка на NotebookLM REST (`notebook.googleapis.com/v1`):**
   Използвай запечатания OAuth header (`Authorization` + `X-Goog-User-Project`) за read-only списък на бележници (`GET https://notebook.googleapis.com/v1/notebooks`):
   ```powershell
   python -c @"
   from pathlib import Path
   import httpx
   from pentagem.dpapi import DpapiSecretStore, WindowsDpapiBackend
   from pentagem.oauth import GooglePkceAuthManager, REQUIRED_GOOGLE_SCOPES

   class HttpxOAuthPort:
       def post_form(self, url, data, headers=None):
           r = httpx.post(url, data=dict(data), headers=dict(headers or {}), timeout=30.0)
           return r.status_code, r.json()

   mgr = GooglePkceAuthManager(
       client_id='<YOUR_DESKTOP_CLIENT_ID>',
       http=HttpxOAuthPort(),
       secret_store=DpapiSecretStore(backend=WindowsDpapiBackend()),
       token_path=Path.home() / '.pentagem' / 'oauth_token.dpapi',
   )
   hdrs = mgr.get_access_token(REQUIRED_GOOGLE_SCOPES).as_dict()
   r = httpx.get('https://notebook.googleapis.com/v1/notebooks', headers=hdrs, timeout=20.0)
   print('Notebook v1 status:', r.status_code)
   print(r.text[:400])
   "@
   ```

2. **Проверка на `AutoQuotaPacer` (15% reserve floor) и `Colab v1beta`:**
   ```powershell
   pentagem-cli quota status --live-cu-balance 1200 --days-left 15 --monthly-pool-cu 2000
   ```
   - Ако отваряш пробен Colab runtime по време на `010`, задължително извикай `DELETE /v1beta/runtimes/{id}` (или `ColabComputeService.reap_orphaned_leases()`) и провери чрез `pentagem-cli daemon status`, че `active_gpu_leases` е **`0`**.

---

### Стъпка 1.6 — Проверка на Tri-Zone Google Drive (`G:\My Drive\Penta_OS\`)

Създай и провери трите зони на `Penta_OS`, без да пипаш `G:\My Drive\PentaGem (AI⁵)\`:

```powershell
$zones = @(
  'G:\My Drive\Penta_OS\00_Command_Center',
  'G:\My Drive\Penta_OS\03_Deliverables',
  'G:\My Drive\Penta_OS\SecondBrain_Vault'
)
foreach ($z in $zones) {
  New-Item -ItemType Directory -Force -Path $z | Out-Null
  $probe = Join-Path $z '.write_probe.tmp'
  Set-Content -Path $probe -Value 'ok' -Encoding UTF8
  Remove-Item $probe
  Write-Host "Writable OK: $z"
}
# Потвърди, че PentaGem (AI⁵) е недокосната (празна):
Get-ChildItem -LiteralPath 'G:\My Drive\PentaGem (AI⁵)' -Force
```

---

### Стъпка 1.7 — Подготовка и тест на `02:00 AFK` Nightly Queue + Windows Task Scheduler

1. Създай пробен `%USERPROFILE%\.pentagem\nightly_queue.yaml` (може стандартен YAML или JSON):
   ```powershell
   @'
   max_jobs: 2
   expires_at: "2026-12-31T23:59:59+00:00"
   jobs:
     - id: smoke-1
       macro: second_brain_sync
       cu: 1
   '@ | Set-Content -Path "$env:USERPROFILE\.pentagem\nightly_queue.yaml" -Encoding UTF8
   ```
2. Подпиши опашката с DPAPI и пусни пробен `NightlyRunner` директно през `pentagem-cli` (генерира `Morning_Briefing_YYYYMMDD.md` в `G:\My Drive\Penta_OS\00_Command_Center\`):
   ```powershell
   pentagem-cli nightly sign --queue-path "$env:USERPROFILE\.pentagem\nightly_queue.yaml"
   pentagem-cli nightly run --queue-path "$env:USERPROFILE\.pentagem\nightly_queue.yaml"
   ```
3. Регистрирай и провери `02:00` задачата в Windows Task Scheduler (dry-run проверка):
   ```powershell
   $action = New-ScheduledTaskAction -Execute "pentagem-cli.exe" -Argument "nightly run --queue-path `"$env:USERPROFILE\.pentagem\nightly_queue.yaml`""
   $trigger = New-ScheduledTaskTrigger -Daily -At 02:00
   Register-ScheduledTask -TaskName "PentaGem_Nightly_0200_AFK" -Action $action -Trigger $trigger -Description "PentaGem 02:00 AFK headless runner" -Force
   Get-ScheduledTask -TaskName "PentaGem_Nightly_0200_AFK" | Select-Object TaskName, State
   ```

---

### Стъпка 1.8 — Финален чеклист за приемане и затваряне на `010`

Провери всяка точка от `issues/010-hitl-live-oauth-chrome-and-smoke-verification.md`:
- [ ] `oauth_token.dpapi` е запечатан чрез Windows DPAPI; 0 plaintext токени на диска.
- [ ] Clean Chrome профилът в `~/.pentagem/chrome-profile` е логнат чисто без bot/captcha грешки.
- [ ] `netstat -ano` показва `0` слушащи CDP TCP портове за PentaGem Chrome PID-овете.
- [ ] Отварянето на фонов таб не краде фокус (`SW_SHOWMINNOACTIVE`, `0` focus steals).
- [ ] `Notebook v1`, `Colab v1beta` и `AutoQuotaPacer` (15% reserve floor) минават с `0` останали GPU lease-ове.
- [ ] `G:\My Drive\Penta_OS\` зоните са достъпни за запис; `G:\My Drive\PentaGem (AI⁵)\` е непокътната.
- [ ] Task Scheduler задачата `PentaGem_Nightly_0200_AFK` е регистрирана и Morning Briefing е генериран.

След като всичко е зелено, затвори `010`:
```powershell
cd C:\Users\blagoslov333\F\PentaGem
git mv issues\010-hitl-live-oauth-chrome-and-smoke-verification.md issues\done\010-hitl-live-oauth-chrome-and-smoke-verification.md
git commit -m "chore(hitl): complete live Windows 11 OAuth, clean Chrome & smoke verification (010)"
```

---

## Част 2 — Детайлна инструкция за Issue `011` (Atomic 43-Plugin Cutover)

**Цел на `011`:** След успешен `010`, да превключиш безопасно и атомарно Antigravity към **PentaGem** (точно 6 Deep MCP инструмента, 0 GUI панели, `< 10,000` токена винаги-активни правила), да спреш legacy `trigem` и `colab-mcp`, да провериш 43-те плъгина и да гарантираш мигновен `--rollback`.

> **АБСОЛЮТНО ПРАВИЛО ЗА БЕЗОПАСНОСТ:** **НИКОГА** не редактирай директно `C:\Users\blagoslov333\.gemini\config\config.json` (блокира се от QuadGate Stage-2A и нарушава правилата). Използвай само `pentagem-cli cutover` и официалния Antigravity Plugins Manager.

### Стъпка 2.1 — Pre-Cutover Verification Gate (`cutover --verify`)

1. Пусни CLI проверката на пакета **заедно** с пълния одит на всички активни правила в `~/.gemini/config/plugins`:
   ```powershell
   cd C:\Users\blagoslov333\F\PentaGem
   pentagem-cli cutover --verify --extra-rules-dir "$env:USERPROFILE\.gemini\config\plugins"
   ```
   **Очакван изход:** `{"ready": true, "issues": [], "token_audit": {"total_tokens": ..., "budget": 10000, "within_budget": true}}` и `exit code 0`.

2. Потвърди още веднъж, че тестовете и PVQ ядрата са зелени:
   ```powershell
   pytest -m "not hitl" -q
   ruff check .
   ```

---

### Стъпка 2.2 — Rollback Snapshot и Dry-Run (задължително преди `--apply`)

1. Направи резервно копие (snapshot) на текущата папка на плъгините:
   ```powershell
   $stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
   $snap = "$env:USERPROFILE\.pentagem\snapshots\plugins_$stamp"
   New-Item -ItemType Directory -Force -Path $snap | Out-Null
   Copy-Item -Recurse -Force "$env:USERPROFILE\.gemini\config\plugins\*" $snap
   Write-Host "Rollback snapshot saved to: $snap"
   ```
2. Пусни dry-run на cutover:
   ```powershell
   pentagem-cli cutover --apply --dry-run --target-root "$env:USERPROFILE\.gemini\config"
   ```
   **Очакван изход:** `{"mode": "apply", "dry_run": true, "applied": false, "rolled_back": false}` (нищо по диска не е променено).
3. Потвърди, че `C:\Users\blagoslov333\F\TriGem` ще остане **непроменен read-only исторически архив**.

---

### Стъпка 2.3 — Human-Approved Atomic Cutover (`--apply`) + Plugins Manager

**Само след твое изрично решение да преминеш към cutover:**

1. Инсталирай пакета на PentaGem плъгина в `~/.gemini/config/plugins/pentagem`:
   ```powershell
   pentagem-cli cutover --apply --target-root "$env:USERPROFILE\.gemini\config"
   ```
   **Очакван изход:** `{"mode": "apply", "dry_run": false, "applied": true, "rolled_back": false}`.

2. **В интерфейса на Antigravity (Plugins Manager):**
   - Отвори **Plugins Manager**.
   - **Enable** на **`pentagem`**.
   - **Disable** на legacy плъгините **`trigem`** и **`colab-mcp`** (за да освободиш `:9333` и да спреш дублирането).
   - **Рестартирай Antigravity** (или презареди MCP сървърите), за да се зареди `pentagem-mcp-proxy` → `\\.\pipe\pentagem_mcp`.

---

### Стъпка 2.4 — Post-Cutover 43-Plugin & Zero-Contention Smoke Audit

В **нов чат в Antigravity** след рестарта провери:

1. **Точно 6 Deep MCP инструмента и 0 GUI панели:**
   - Наличните инструменти на `pentagem` трябва да са точно тези 6:
     - `bridge_gemini_app`
     - `bridge_notebook_studio`
     - `bridge_notebook_sync`
     - `bridge_asset_lookup`
     - `bridge_colab_compute`
     - `pentagem_control`
   - `resources/list` връща `[]` и няма нито един `_meta.ui` HTML ресурс.

2. **Съвместимост с 43-те плъгина (`bridge_*` smoke тест):**
   - Извикай `bridge_asset_lookup` (или поискай от зависим плъгин като `concat-director` / `design-studio` да потърси кеширан актив) и потвърди:
     - `zero_paid_api_cost: true`
     - валиден `BridgeResultEnvelope` формат (`status`, `tool`, `request_hash`, `sha256`, `artifact_path`, `cas_hash`).
   - Извикай `bridge_notebook_sync` (напр. `list_notebooks`) и потвърди отговор без стартиране на `:9333` Chrome.

3. **Проверка за 0 dual-Chrome конфликт (`:9333`):**
   ```powershell
   netstat -ano | Select-String ":9333"
   ```
   **Очакван изход:** **празен изход** (никакъв стар TriGem Chrome процес не слуша на порт `9333`).

4. **Повторна проверка на готовността:**
   ```powershell
   cd C:\Users\blagoslov333\F\PentaGem
   pentagem-cli cutover --verify --extra-rules-dir "$env:USERPROFILE\.gemini\config\plugins"
   ```
   **Очакван изход:** `{"ready": true, "issues": [], "token_audit": {... "within_budget": true}}`.

---

### Стъпка 2.5 — Авариен Rollback план (`--rollback`)

Ако нещо по време на `011` откаже или блокира работния ти поток, върни предишното състояние за секунди:

```powershell
cd C:\Users\blagoslov333\F\PentaGem
pentagem-cli cutover --rollback --target-root "$env:USERPROFILE\.gemini\config"
```
След това в **Antigravity Plugins Manager**:
1. Изключи **`pentagem`** (ако все още е в списъка).
2. Включи обратно **`trigem`** и **`colab-mcp`**.
3. Рестартирай Antigravity. *(При нужда възстанови от `$env:USERPROFILE\.pentagem\snapshots\plugins_<stamp>`.)*

---

### Стъпка 2.6 — Финален чеклист за приемане и затваряне на `011`

Провери всяка точка от `issues/011-hitl-atomic-43-plugin-cutover.md`:
- [ ] `pentagem-cli cutover --verify --extra-rules-dir "$env:USERPROFILE\.gemini\config\plugins"` е зелено преди и след `--apply`.
- [ ] Общите always-on rule токени са `< 10,000`.
- [ ] Rollback snapshot е запазен и `--rollback` е проверен.
- [ ] В Antigravity са активни точно 6 Deep MCP инструмента (`0` GUI панела), а `trigem` и `colab-mcp` са изключени чисто.
- [ ] `bridge_asset_lookup` и `bridge_notebook_sync` минават с `zero_paid_api_cost=True` и `0` процеси на `:9333`.

Затвори `011`:
```powershell
cd C:\Users\blagoslov333\F\PentaGem
git mv issues\011-hitl-atomic-43-plugin-cutover.md issues\done\011-hitl-atomic-43-plugin-cutover.md
git commit -m "chore(hitl): complete atomic 43-plugin PentaGem cutover and close 011"
```

---

## Приложение — Бърза диагностика на грешки

| Код / Грешка | Какво означава | Точно действие |
|---|---|---|
| `AUTH_REQUIRED` | Липсва или е изтекъл DPAPI OAuth токен, липсва `X-Goog-User-Project` или някой от 4-те scope-а | Повтори **Стъпка 1.2** (`auth google`) с всички 4 scope-а и валиден `quota_project` |
| `SecretTamperError` | Повреден DPAPI файл или сбъркан `purpose` string при `unseal` | Изтрий повредения `.dpapi` / `.sig` файл и запечатай отново чрез `1.2` или `1.7` |
| `ATTESTATION_FAILED` | Липсващ, изтекъл (`> 60 s`), подправен или преизползван `_trusted_ctx` | Провери дали `PreToolUse` hook-ът е активен в `hooks.json` и синхронизирай системния часовник |
| `AIRGAP_BLOCKED` | Проектът е `CLIENT_CONFIDENTIAL` или `.pentagem.toml` липсва/е с изтекъл/невалиден DPAPI подпис | Подпиши валиден `[airgap_allowlist]` чрез `pentagem-cli airgap sign` за точния `cwd` |
| `DLP_BLOCKED` | Опит за запис/четене на `.env`, ключ, токен или high-entropy тайна в CAS/Drive | Премахни секрета от входа; никога не подавай `.env`/ключи към `NvmeCasStore` |
| `MODEL_DOWNGRADED` / `QUOTA_COOLDOWN` | Засечен `Pro -> Flash` downgrade или изчерпана квота; активирана карантина | Изчакай ресет на квотата и изчисти карантината чрез `pentagem-cli quota reset` |
| `EXTRACTION_FAILED` | Selector drift при Studio екстракция (умишлено спира шумно без stub файл) | Провери Chrome профила в **1.3** и обнови Studio селектора в `notebook_studio.py` |
| `ZoneBoundaryError` | Опит за програмен достъп до `G:\My Drive\PentaGem (AI⁵)\` | Насочи изхода строго към `G:\My Drive\Penta_OS\00_Command_Center\` или `03_Deliverables\` |
