## Parent PRD

`issues/prd.md`

## Metadata

- **Type:** HITL
- **Phase:** Phase 3
- **PVQ Required:** no
- **Evolve:** false

## What to build

Execute live Windows 11 human-in-the-loop authentication and hardware/OS smoke checks before touching the production 43-plugin Antigravity setup (keeping live `TriGem` and `colab-mcp` active until `011`):

1. **Interactive Desktop PKCE OAuth & Clean Chrome Profile Bootstrap:** Run `pentagem-cli auth google` once in a human browser consent flow (`drive.file`, `drive.appdata`, `notebook`, `colaboratory`, explicit `X-Goog-User-Project`), sealing tokens solely under Windows DPAPI. Run `pentagem-cli auth chrome` once on a clean non-CDP Chrome profile for standard Google Sign-In and DBSC cookie binding.
2. **Live Zero-TCP Supervisor & Zero-Focus Verification:** Start `pentagem-cdp-supervisor` + `pentagemd`, verify Chrome runs minimized (`SW_SHOWMINNOACTIVE`) via 49-byte `lpReserved2` `FD 3/4` pipe, verify `netstat -ano` lists `0` Chrome debugging TCP ports, and confirm opening a background tab steals `0` OS foreground window focus.
3. **Live Google API & `02:00 AFK` Task Scheduler Smoke Probe:** Verify live `Auto Quota Pacer` polling against `colaboratory.googleapis.com/v1beta`, live `notebook.googleapis.com/v1` read probe, clean runtime reaper verification (`DELETE` if a tiny probe runtime is opened), creation/verification of `G:\My Drive\Penta_OS\` (`00_Command_Center\`, `03_Deliverables\`, `SecondBrain_Vault\`) with `G:\My Drive\PentaGem (AI⁵)\` untouched, and Windows Task Scheduler `02:00 AFK` dry-trigger registration check.

## Interfaces

- **Consumes:**
  - `pentagem-cli` (`auth`, `daemon`, `quota`, `nightly`) and `pentagem-cdp-supervisor` / `pentagemd` from `issues/009-mcp-stdio-proxy-cli-nightly-runner-and-cutover-prep.md`
- **Produces:**
  - Live DPAPI-sealed OAuth token store on Windows 11 (zero plaintext tokens on disk)
  - Authenticated clean Chrome profile (`~/.pentagem/chrome-profile` or designated isolated directory)
  - Verified Windows Task Scheduler `02:00 AFK` trigger configuration
  - Signed live Windows 11 smoke check receipt unlocking Slice `011`

## Review Focus

- **Zero plaintext secrets on disk:** Confirm filesystem contains zero raw refresh tokens, access tokens, or HMAC secret JSON files outside DPAPI ciphertexts -> verified by directory scan.
- **Zero Chrome debugging TCP ports:** Confirm `netstat -ano` shows `0` listening ports owned by PentaGem's Chrome PID (`FD 3/4` pipe only) -> verified by `netstat` + `Get-Process` inspection.
- **Zero Colab orphan compute units:** Any live Colab probe runtime explicitly executes `DELETE` and `pentagem-cli daemon status` reports `0` active leases -> verified by live API balance/lease check.
- **Tri-Zone Drive boundary:** `G:\My Drive\Penta_OS\` directories verified writable while `G:\My Drive\PentaGem (AI⁵)\` remains unaltered -> verified by directory check.
- **Zero OS foreground focus steal:** Opening a live Gemini App background check keeps user focus on terminal/editor (`0` foreground popup) -> verified visually by operator.

## Verification & SLO Gate

- Explicit HITL operator checklist passes end-to-end:
  1. `pentagem-cli auth google` completes with DPAPI seal confirmed and live quota balance queried.
  2. `pentagem-cli auth chrome` completes Google Sign-In cleanly without bot/automation warnings.
  3. `netstat -ano` shows `0` listening CDP TCP ports for PentaGem Chrome PIDs.
  4. `pentagem-cli quota status` displays real remaining Google AI Ultra balance + computed daily envelope (`15%` reserve floor).
  5. Live `@pytest.mark.hitl` / smoke checks pass with `0` leaked Colab leases and `0` focus steals.

## Acceptance criteria

- [ ] One-time `pentagem-cli auth google` and `pentagem-cli auth chrome` completed interactively by the user.
- [ ] Live `pentagem-cdp-supervisor` verified at `0` listening CDP TCP ports and `0` focus steals (`SW_SHOWMINNOACTIVE`).
- [ ] Live Notebook `v1` and Colab `v1beta` connectivity + `Auto Quota Pacer` envelope verified with `0` leaked CU.
- [ ] `G:\My Drive\Penta_OS\` zones and Windows Task Scheduler `02:00 AFK` registration verified ready.

## Blocked by

- Blocked by `issues/009-mcp-stdio-proxy-cli-nightly-runner-and-cutover-prep.md`

## User stories addressed

- User story 1
- User story 2
- User story 3
- User story 15
- User story 18
