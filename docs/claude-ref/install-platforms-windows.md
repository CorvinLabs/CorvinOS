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

## Not testable without real Windows (verified by reading only)

Filled in at the end of the work; see the bottom of this file.
