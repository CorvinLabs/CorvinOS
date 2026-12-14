# Windows installer: robustness contract, what was tested how

Scope: Windows 10/11 (x64 and ARM64), Windows PowerShell 5.1 and PowerShell 7.
Files: `install.ps1`, `update.ps1`, `scripts/install_repair.ps1`,
`scripts/update-and-deploy.ps1`, and the Windows branches of the Python service
manager. This page is the honest ledger: what a test proves, and what only a
real Windows machine can prove.

## How it is tested (all on Linux, no Windows kernel)

| Layer | What | Where | Runs in CI |
|---|---|---|---|
| Static 5.1 scan | token-level scan (comments and strings blanked) for PowerShell-7-only syntax and cmdlets, `-UseBasicParsing`, TLS 1.2 before the first download, `-Encoding UTF8` | `tests/test_windows_ps51_compat_static.py` | yes |
| Analyzer (opt-in) | PSScriptAnalyzer `PSUseCompatibleSyntax` for 5.1 and 7.0 | same file, needs `PSSA_MODULE_PATH` + `PWSH` | no |
| Function-level pwsh tests | the REAL function bodies are pulled out of the scripts with the PowerShell parser and run under portable pwsh 7 with a fake profile | `tests/test_windows_install_pwsh_stubbed.py` | only where pwsh exists |
| Encoding guard | `.ps1` is ASCII or has a BOM | `tests/test_windows_script_encoding.py` | yes |

Portable pwsh: PowerShell 7.4 LTS linux-x64 tarball, unpacked without root; set `PWSH=<dir>/pwsh`.
PSScriptAnalyzer: `Save-Module PSScriptAnalyzer -Path <dir>`; set `PSSA_MODULE_PATH=<dir>`.
Analyzer findings that were reviewed and are false positives: `PSUseCompatibleCommands` reports the
script's own `Write-Log` function; `PSUseCompatibleTypes` reports `HttpWebRequest::Create` (inherited
static of `WebRequest`, present on 5.1).

## Findings fixed (see git log of `fix/install-robust-windows`)

| Where | Problem | Fix |
|---|---|---|
| `install.ps1`/`update.ps1` `Test-SetupLockStale` | a run killed between creating the lock directory and writing its pid blocked every later run for 2 h; a lock whose pid was reused by an unrelated process did the same | no pid and older than 30 s is stale; an owner that started after the lock was taken is not the owner |
| `install.ps1` Phase 7, `update.ps1` Node fallback | an x64/x86-emulated shell on Windows on ARM reports `AMD64`, so the x64 Node zip was fetched (install) or chosen from `PROCESSOR_ARCHITECTURE` alone (update, no `PROCESSOR_ARCHITEW6432` ARM64 check) | one `Get-NativeWindowsArch` (env, then .NET `OSArchitecture`, then WMI `Win32_Processor.Architecture` 12) in both scripts |
| `install.ps1` Phase 6/7 | an `uv.exe` / `node.exe` that exists but does not start (interrupted download, antivirus quarantine) counted as installed and failed later with an unrelated message | `Get-ToolVersionOrNull`: must exit 0; a broken uv is moved aside (`.broken-<ts>`), a broken Node is replaced |
| `install.ps1` Phase 7 | removing/moving the Node tree failed on the first antivirus/indexer lock | `Invoke-WithRetry` (5 attempts, growing back-off) |
| `install.ps1` Phase 4 | uv/npm/git ignore the Windows (PAC/WinINET) proxy that curl.exe and .NET use: downloads worked, `uv tool install` could not reach PyPI | `Initialize-SystemProxyEnv` copies the system proxy for a PyPI URL into the process `HTTPS_PROXY` when the operator set none (no credentials copied) |
| `install.ps1` Phase 2/3 | checkout in a OneDrive-synced folder (sync locks the audit chain and databases); deep `node_modules` with long paths off | warnings that name the cause |
| `install.ps1` Phase 5 | Node zip / staging dir / uv installer of killed runs piled up in TEMP; downloaded-as-zip checkout leaves mark-of-the-web on `update.ps1`/`scripts\*.ps1` (RemoteSigned then refuses them) | cleanup of items older than a day; `Unblock-File` on the root and `scripts` `.ps1` files |
| `install.ps1` Phase 12 | an existing autostart task was adopted without looking at its action: after the checkout moved it started a vanished launcher at every logon | the launcher is always rewritten and `Test-ScheduledTaskActionCurrent` decides; a stale task is re-registered |
| `install.ps1` Phase 14 | after adding `-Check` the verification loop variable `$check` would have been bound to the `-Check` switch (PowerShell variables are case-insensitive): the loop died with "Cannot create object of type SwitchParameter" | renamed; caught by the whole-script test |
| `scripts/install_repair.ps1` | relative paths depended on the caller's directory; `python` on PATH (often the Microsoft Store stub, and never the interpreter that has the package) was used for the import check, so a healthy install failed validation; `Repair-WindowsPathCache` unloaded every module and replaced `$env:Path` with the registry value, dropping the session's uv/Node entries | `Set-Location` to the repo root; the uv tool environment's `Scripts\python.exe` or skip; PATH refresh only adds entries |
| `update.ps1` | git failed on checkouts whose paths pass MAX_PATH | `git -c core.longpaths=true` per command (the user's git config is never written) |

## `install.ps1 -Check` / `-Repair`

Mirrors the POSIX contract (`install.sh --check`, `--repair`); the Linux agent's wording was not available when this was written, so the check names are Windows-side and should be reconciled in one table.

| | `-Check` | default run | `-Repair` |
|---|---|---|---|
| changes anything | no (no lock, no download, no process stopped) | converges: `uv tool install --force`, Node/uv replaced only when broken or off-version, task re-registered only when stale | like the default, after rebuilding every FAIL part |
| exit | 0 healthy (warnings allowed), 1 a check FAILs, 2 the diagnosis could not run | 0 / 1 / 2 / 3 / 4 as documented in the script header | 1 if a FAIL remains after the repair |
| user data | untouched | untouched | untouched: audit chain, session ledger, tenants, knowledge base, config are never read or written; files it replaces are copied to `<CORVIN_HOME>\backups\install-repair-<timestamp>\` first |

Checks (`ok` / `warn` / `FAIL`; only FAIL is repaired): `corvin_home`, `uv`, `tool_venv` (tool Python starts; a dangling venv fails), `tool_editable_path` (receipt points at THIS checkout), `serve_command`, `node` (starts, matches `.nvmrc`), `spa_build` (index.html and every referenced asset exist), `autostart_task` (task runs this install's launcher, the launcher exists, its exe and `CORVIN_HOME` match), `setup_lock`, `user_path` (uv bin on the user PATH, listed once), `console_health`, `execution_policy` (Group Policy scopes), `long_paths`.

## Tested here but only against stubs

Whole-script runs of `install.ps1` under pwsh 7 on Linux (`tests/test_windows_install_pwsh_stubbed.py`): healthy `-Check` is read-only (tree snapshot identical) and exits 0; dangling venv, moved checkout, missing Node, half-built frontend, stale task each exit 1 with the named check; `-Repair` rebuilds from this checkout, backs up the old receipt, leaves fixture audit/ledger/tenant files byte-identical, and a following `-Check` passes; re-running on a healthy install does not re-register the task.

## Not testable without real Windows (verified by reading only)

Filled in at the end of the work; see the bottom of this file.
