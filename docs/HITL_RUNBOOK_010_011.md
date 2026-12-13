# PentaGem (AI⁵) — Проверка на състоянието и HITL Наръчник за Слайсове `010` и `011`

> **Текущ статус (`010`):** Стъпки **1.1 → 1.2 → 1.3 → 1.4а → 1.5 → 1.6 → 1.7** и **Фаза B2** (`pentagem-cdp-supervisor` + CDP адаптерите) са завършени. Остава само **Стъпка 1.4б** (живата проверка на Chrome за 0 TCP порта и 0 кражба на фокус) и затваряне на `010` (**Стъпка 1.8**) преди `011`.

---

## Къде сме точно в момента (Проверено състояние на репото и машината)

### Готово (AFK + завършени HITL стъпки от `010`)
- [x] **Всички 9 AFK слайса (`001`–`009`)** са завършени и преместени в `issues/done`.
- [x] **Секция 0, т.1 (`c0ee932`):** CLI командите са свързани (`pentagem/cli.py`, `pentagem/hooks.py`, `pentagem/nightly_runner.py`, 4-те услуги), а `pentagem-cli.exe`, `pentagemd.exe`, `pentagem-mcp-proxy.exe` и `pentagem-cdp-supervisor.exe` са в PATH.
- [x] **Секция 0, т.2 (`8c28b7b` — Вариант 1 / Фаза A + B1) + OAuth (`68a5900`) + Фаза B2:** Закален 64-битов `pentagemd` Named Pipe сървър (`pentagem/mcp_pipe.py`), 53-редов `stdio` proxy (`pentagem/mcp_proxy.py`), REST адаптери (`pentagem/adapters_rest.py`), **отделен Zero-TCP CDP Supervisor** (`pentagem/adapters_cdp.py`, `\\.\pipe\pentagem_cdp`, Win32 `CreateProcessW` + FD 3/4 pipe + `SW_SHOWMINNOACTIVE`), DPAPI Desktop `client_secret` и `127.0.0.1:8765/callback` сървър.
- [x] **Стъпки 1.1 → 1.4а & 1.5 → 1.7 на живо (`010`):**
  - `trigem-distillery-2026` с активирани `drive`, `notebook`, `colaboratory` API (`$0` billing protection).
  - `oauth_token.dpapi` (998 B, `0` plaintext токени) и чист `chrome-profile` в `%USERPROFILE%\.pentagem\`.
  - Жив `pentagemd` демон (`\\.\pipe\pentagem_mcp`, `0` TCP портове), жив `Notebook v1` тест (`10` notebooks) и `AutoQuotaPacer` (`available_cu=900`, `reserve_floor_cu=300`).
  - Създадени и проверени `G:\My Drive\Penta_OS\` зони (`G:\My Drive\PentaGem (AI⁵)\` е непокътната), подписан `nightly_queue.yaml`, генериран `Morning_Briefing_20261213.md` и регистрирана задача `PentaGem_Nightly_0200_AFK` (`Ready` за `02:00`).

### Все още остава да се завърши
- [ ] **Issue `010` финал (`1.4б` → `1.8`):** Жива проверка на `pentagem-cdp-supervisor` (0 слушащи CDP TCP портове, `--remote-debugging-pipe`, `0` кражба на фокус) и преместване на `010` в `issues/done/`.
- [ ] **Преди `011` (AFK):** Преместване на правилата в `plugin/rules/AGENTS.md`, command-формат на `plugin/hooks.json` и сваляне на rule токените под `< 10,000`.
- [ ] **Issue `011` (`issues/011-hitl-atomic-43-plugin-cutover.md`):** Cutover `--verify`, snapshot, `--dry-run`, одобрен `--apply`, превключване в Plugins Manager (`pentagem` ON, `trigem` + `colab-mcp` OFF) и пост-cutover одит.

---

## Важни технически бележки преди `011`

> [!WARNING]
> Фаза B2 (`pentagem-cdp-supervisor` + CDP адаптерите) вече е построена; за `011` остават само следните 2 неща:

1. **Преди `011` (Секция 0.3 — Antigravity формат на `plugin/`):**
   - При сравнение с работещия плъгин `quadgate` се виждат 2 несъответствия в папка `plugin`:
     - Правилата в момента са в `plugin/AGENTS.md`, а Antigravity чете правилата от `plugin/rules/AGENTS.md`.
     - `plugin/hooks.json` в момента ползва `"handler": "pentagem.hooks:..."`, а реалният Antigravity формат изисква `"type": "command"` (Python команда, която чете и връща JSON по stdin/stdout).
   - **Действие преди `011`:** След като затворим `010`, казваш на агента: *„Оправи Antigravity формата на `plugin/rules/AGENTS.md` и `plugin/hooks.json`“* (100% AFK задача, без нужда от твой HITL).
2. **Преди `011` (Бюджетът `< 10,000` rule токена):**
   - Проверката `pentagem-cli cutover --verify --extra-rules-dir "$env:USERPROFILE\.gemini\config\plugins"` в момента връща **`12,343` токена** при лимит `10,000` (самият PentaGem е ~83 токена; останалите `12,269` идват от 21 файла на други плъгини на диска, включително изключени).
   - Преди `011` трябва или да деинсталираш неизползвани плъгини през **Antigravity Plugins Manager**, или да кажеш на агента да добави филтър в `cutover --verify`, който брои само активните плъгини.

---

## Какво точно следва (Кратък ред на стъпките)

1. **Стъпка 1.4б + 1.8 (затваряне на `010`):** Стартираш `pentagem-cli cdp start`, отваряш пробен фонов таб, потвърждаваш 0 слушащи TCP порта на Chrome и 0 кражба на фокус на живо, след което местиш `010` в `issues/done/`.
2. **Преди `011` (AFK от агента):** Оправяне на `plugin/rules/AGENTS.md`, `plugin/hooks.json` и филтъра за `< 10,000` rule токена.
3. **`011` (Стъпки 2.1 → 2.4):** Snapshot → `--dry-run` → `--apply` → през **Plugins Manager** включваш `pentagem` и изключваш `trigem` + `colab-mcp`.
4. **Стъпка 2.6 (затваряне на `011`):** Проверяваш 6-те MCP инструмента и 0 `:9333`, местиш `011` в `issues/done/` — всичко е завършено.

---

## Част 1 — Детайлна инструкция за Issue `010` (Live OAuth, Clean Chrome & Smoke Verification)

**Цел на `010`:** Да докажеш реална Windows 11 DPAPI защита, интерактивен PKCE OAuth, чист не-CDP Chrome профил, 0 слушащи TCP портове, 0 кражба на фокус, реална връзка към Notebook/Colab/Drive и готовност за `02:00 AFK` Task Scheduler — **без да спираш все още старите `trigem` и `colab-mcp`**.

### Предпоставки (осигуряваш ги преди Стъпка 1.2)
1. **Google Cloud проект** (`<YOUR_QUOTA_PROJECT_ID>`), в който са активирани:
   - Google Drive API
   - NotebookLM / Notebook API (`notebook.googleapis.com`)
   - Colab API (`colaboratory.googleapis.com`)
2. **Desktop OAuth 2.0 Client ID** (тип *Desktop App* в Google Cloud Console → Credentials) — ще имаш `<YOUR_DESKTOP_CLIENT_ID>`.
3. **Google Chrome** инсталиран локално (`C:\Program Files\Google\Chrome\Application\chrome.exe`) и **Google Drive for Desktop** монтиран на `G:\My Drive\`.

---

### Стъпка 1.1 — Базов локален Pre-Flight check

Преди живите операции потвърди, че локалната база и 4-те формални PVQ ядра са зелени:

```powershell
cd <repo-root>/
pytest -m "not hitl" -q
ruff check .
python specs\002_attestation_triad.py
python specs\005_cdp_supervisor_triad.py
python specs\006_wal_quota_triad.py
python specs\007_colab_compute_triad.py
```

**Очакван резултат:** **`68 passed`**, `All checks passed!`, и `exit code 0` на всички 4 PVQ скрипта.

---

### Стъпка 1.2 — Интерактивен Desktop PKCE OAuth (`auth google`) и DPAPI запечатване

Необходимите OAuth scopes (от `pentagem/oauth.py` / `REQUIRED_GOOGLE_SCOPES`):
- `https://www.googleapis.com/auth/drive.file`
- `https://www.googleapis.com/auth/drive.appdata`
- `https://www.googleapis.com/auth/notebook`
- `https://www.googleapis.com/auth/colaboratory`

1. **Задай трайно не-секретния `PENTAGEM_OAUTH_CLIENT_ID` и пусни PKCE OAuth през `pentagem-cli`:**
   Попълни своя `CLIENT_ID` и `QUOTA_PROJECT`:
   ```powershell
   # Записва не-секретния client_id за текущия Windows потребител (нужно за ленивите REST адаптери в pentagemd)
   [Environment]::SetEnvironmentVariable("PENTAGEM_OAUTH_CLIENT_ID", "<YOUR_DESKTOP_CLIENT_ID>", "User")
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
   - **Затвори Chrome чисто** (X на прозореца или `Ctrl+Shift+Q`), за да се запишат сесиите и DBSC бисквитките на диска в `%USERPROFILE%\.pentagem\chrome-profile`.

---

### Стъпка 1.4 — Демон `pentagemd` и Zero-TCP / Zero-Focus проверка

#### Стъпка 1.4а — Проверка на `pentagemd` Named Pipe сървъра *(може да се изпълни веднага)*
1. В отделен PowerShell прозорец (със зададен `$env:PENTAGEM_OAUTH_CLIENT_ID`) пусни демона:
   ```powershell
   pentagem-cli daemon start
   ```
2. Втори прозорец — провери статуса и че `pentagemd` не отваря никакви TCP портове:
   ```powershell
   pentagem-cli daemon status
   ```
   **Очакван резултат:** JSON с `"running": true`, `"pipe_name": "\\\\.\\pipe\\pentagem_mcp"`, `"active_gpu_leases": 0`.

#### Стъпка 1.4б — Проверка на живия Zero-TCP Chrome Supervisor *(готова за изпълнение след Фаза B2)*
1. В **нов PowerShell прозорец** стартирай изолирания Zero-TCP CDP supervisor (остави го да работи в този прозорец, без `Ctrl+C`):
   ```powershell
   pentagem-cli cdp start
   ```
2. В **другия PowerShell прозорец** остави курсора си в терминала, отвори един фонов таб и провери, че Chrome процесът има `--remote-debugging-pipe`, `0` `--remote-debugging-port` и **`0` слушащи TCP портове**:
   ```powershell
   pentagem-cli cdp status
   pentagem-cli cdp open-tab --url "https://example.com"

   $procs = Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" |
     Where-Object { $_.CommandLine -like '*chrome-profile*' }
   $procs | Select-Object ProcessId, CommandLine | Format-List

   $pids = $procs.ProcessId
   $tcpHits = @(netstat -ano | Select-String "LISTENING" | Where-Object {
     $line = $_.Line
     $pids | Where-Object { $line -match "\s+$_\s*$" }
   })
   Write-Host "CHROME_TCP_LISTENING_PORTS=$($tcpHits.Count)"
   ```
   *(По желание затвори таба с `pentagem-cli cdp close-tab --target-id <TARGET_ID>`.)*
**Очакван резултат:**
- `pentagem-cli cdp open-tab` връща JSON с `"targetId"` и `"tcp_ports_open": 0`.
- В `CommandLine` има `--remote-debugging-pipe` и **НЯМА** `--remote-debugging-port`.
- `CHROME_TCP_LISTENING_PORTS=0` (`0` слушащи CDP TCP порта).
- По време на отваряне на фонов таб Chrome остава минимизиран (`SW_SHOWMINNOACTIVE`) и **не краде фокуса** от терминала.

---

### Стъпка 1.5 — Живи Google API (`Notebook v1` + `Colab v1beta`) и `AutoQuotaPacer`

1. **Проверка на NotebookLM REST (`notebook.googleapis.com/v1`) през `HttpxNotebookRestAdapter`:**
   ```powershell
   python -c @"
   from pathlib import Path
   from pentagem.adapters_rest import build_lazy_oauth_manager, HttpxNotebookRestAdapter
   from pentagem.dpapi import DpapiSecretStore, WindowsDpapiBackend
   from pentagem.mcp_pipe import _SystemClock

   pair = build_lazy_oauth_manager(
       Path.home() / '.pentagem',
       secret_store=DpapiSecretStore(backend=WindowsDpapiBackend()),
       clock=_SystemClock(),
   )
   assert pair is not None, 'Set PENTAGEM_OAUTH_CLIENT_ID and complete Step 1.2 first'
   mgr, project = pair
   notebooks = HttpxNotebookRestAdapter(mgr).list_notebooks(page_size=10)
   print('Quota project:', project, '| Notebooks count:', len(notebooks))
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
# Потвърди, че PentaGem (AI⁵) не съдържа нищо ново (докосва се само от теб):
Get-ChildItem -LiteralPath 'G:\My Drive\PentaGem (AI⁵)' -Force -ErrorAction SilentlyContinue
```

---

### Стъпка 1.7 — Подготовка и тест на `02:00 AFK` Nightly Queue + Windows Task Scheduler

1. Създай пробен `%USERPROFILE%\.pentagem\nightly_queue.yaml` (поддържа чист YAML или JSON):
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
3. Регистрирай и провери `02:00` задачата в Windows Task Scheduler:
   ```powershell
   $action = New-ScheduledTaskAction -Execute "pentagem-cli.exe" -Argument "nightly run --queue-path `"$env:USERPROFILE\.pentagem\nightly_queue.yaml`""
   $trigger = New-ScheduledTaskTrigger -Daily -At 02:00
   Register-ScheduledTask -TaskName "PentaGem_Nightly_0200_AFK" -Action $action -Trigger $trigger -Description "PentaGem 02:00 AFK headless runner" -Force
   Get-ScheduledTask -TaskName "PentaGem_Nightly_0200_AFK" | Select-Object TaskName, State
   ```

---

### Стъпка 1.8 — Финален чеклист за приемане и затваряне на `010`

Провери всяка точка от `issues/010-hitl-live-oauth-chrome-and-smoke-verification.md`:
- [x] `oauth_token.dpapi` е запечатан чрез Windows DPAPI; 0 plaintext токени на диска.
- [x] Clean Chrome профилът в `~/.pentagem/chrome-profile` е логнат чисто без bot/captcha грешки.
- [x] Фаза B2 (`pentagem-cdp-supervisor` + CDP адаптерите) е добавена от агента и 3× тествана.
- [ ] `netstat -ano` показва `0` слушащи CDP TCP портове за PentaGem Chrome PID-овете.
- [ ] Отварянето на фонов таб не краде фокус (`SW_SHOWMINNOACTIVE`, `0` focus steals).
- [x] `Notebook v1`, `Colab v1beta` и `AutoQuotaPacer` (15% reserve floor) минават с `0` останали GPU lease-ове.
- [x] `G:\My Drive\Penta_OS\` зоните са достъпни за запис; `G:\My Drive\PentaGem (AI⁵)\` е непокътната.
- [x] Task Scheduler задачата `PentaGem_Nightly_0200_AFK` е регистрирана и Morning Briefing е генериран.

След като всичко е зелено, затвори `010`:
```powershell
cd <repo-root>/
git mv issues\010-hitl-live-oauth-chrome-and-smoke-verification.md issues\done\010-hitl-live-oauth-chrome-and-smoke-verification.md
git commit -m "chore(hitl): complete live Windows 11 OAuth, clean Chrome & smoke verification (010)"
```

---

## Част 2 — Детайлна инструкция за Issue `011` (Atomic 43-Plugin Cutover)

> [!CAUTION]
> **Стоп-условия преди `011`:**
> 1. **НЕ започвай `011`**, докато Issue `010` не е затворен в `issues/done/`.
> 2. **НЕ пускай `cutover --apply`**, докато агентът не премести правилата в `plugin/rules/AGENTS.md` и не пренапише `plugin/hooks.json` в реалния Antigravity `"type": "command"` формат (Секция 0.3).
> 3. **НИКОГА** не редактирай директно `~/.gemini/config\config.json` (блокира се от QuadGate Stage-2A). Използвай само `pentagem-cli cutover` и официалния **Antigravity Plugins Manager**.

**Цел на `011`:** След успешен `010`, да превключиш безопасно и атомарно Antigravity към **PentaGem** (точно 6 Deep MCP инструмента, 0 GUI панели, `< 10,000` токена винаги-активни правила), да спреш legacy `trigem` и `colab-mcp`, да провериш 43-те плъгина и да гарантираш мигновен `--rollback`.

### Стъпка 2.1 — Pre-Cutover Verification Gate (`cutover --verify`)

1. Пусни CLI проверката на пакета заедно с одита на всички правила в `%USERPROFILE%\.gemini\config\plugins`:
   ```powershell
   cd <repo-root>/
   pentagem-cli cutover --verify --extra-rules-dir "$env:USERPROFILE\.gemini\config\plugins"
   ```
   *(Ако покаже `"total_tokens": 12343` и `"within_budget": false`, махни неизползвани плъгини през Antigravity Plugins Manager или кажи на агента да добави филтър само за активните плъгини — целта е **`within_budget: true`** и `exit code 0` преди да продължиш!)*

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
3. Потвърди, че `<workspace>/TriGem/` ще остане **непроменен read-only исторически архив**.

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
   - Извикай `bridge_asset_lookup` и потвърди:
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
   cd <repo-root>/
   pentagem-cli cutover --verify --extra-rules-dir "$env:USERPROFILE\.gemini\config\plugins"
   ```
   **Очакван изход:** `{"ready": true, "issues": [], "token_audit": {... "within_budget": true}}`.

---

### Стъпка 2.5 — Авариен Rollback план (`--rollback`)

Ако нещо по време на `011` откаже или блокира работния ти поток, върни предишното състояние за секунди:

```powershell
cd <repo-root>/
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
cd <repo-root>/
git mv issues\011-hitl-atomic-43-plugin-cutover.md issues\done\011-hitl-atomic-43-plugin-cutover.md
git commit -m "chore(hitl): complete atomic 43-plugin PentaGem cutover and close 011"
```

---

## Приложение — Бърза диагностика на грешки

| Код / Грешка | Какво означава | Точно действие |
|---|---|---|
| `AUTH_REQUIRED` | Липсва или е изтекъл DPAPI OAuth токен, липсва `PENTAGEM_OAUTH_CLIENT_ID` / `X-Goog-User-Project` или някой от 4-те scope-а | Задай `PENTAGEM_OAUTH_CLIENT_ID` и повтори **Стъпка 1.2** (`auth google`) с всички 4 scope-а и валиден `quota_project` |
| `SecretTamperError` | Повреден DPAPI файл или сбъркан `purpose` string при `unseal` | Изтрий повредения `.dpapi` / `.sig` файл и запечатай отново чрез `1.2` или `1.7` |
| `ATTESTATION_FAILED` | Липсващ, изтекъл (`> 60 s`), подправен или преизползван `_trusted_ctx` | Провери дали `PreToolUse` hook-ът е активен в `hooks.json` и синхронизирай системния часовник |
| `AIRGAP_BLOCKED` | Проектът е `CLIENT_CONFIDENTIAL` или `.pentagem.toml` липсва/е с изтекъл/невалиден DPAPI подпис | Подпиши валиден `[airgap_allowlist]` чрез `pentagem-cli airgap sign` за точния `cwd` |
| `DLP_BLOCKED` | Опит за запис/четене на `.env`, ключ, токен или high-entropy тайна в CAS/Drive | Премахни секрета от входа; никога не подавай `.env`/ключи към `NvmeCasStore` |
| `MODEL_DOWNGRADED` / `QUOTA_COOLDOWN` | Засечен `Pro -> Flash` downgrade или изчерпана квота; активирана карантина | Изчакай ресет на квотата и изчисти карантината чрез `pentagem-cli quota reset` |
| `EXTRACTION_FAILED` | Selector drift при Studio екстракция (умишлено спира шумно без stub файл) | Провери Chrome профила в **1.3** и обнови Studio селектора след Фаза B2 |
| `ZoneBoundaryError` | Опит за програмен достъп до `G:\My Drive\PentaGem (AI⁵)\` | Насочи изхода строго към `G:\My Drive\Penta_OS\00_Command_Center\` или `03_Deliverables\` |
