#Requires -Version 5.1
<#
.SYNOPSIS
  Verifies that every installed package in the CorvinOS uv tool venv matches
  the version pinned in uv.lock, after a real install.ps1 run.

.DESCRIPTION
  install.ps1's Get-UvLockConstraints exports uv.lock to a requirements-txt
  constraints file (one package==version pin per line) under the run's own
  log directory ($env:TEMP\corvinos-install-<timestamp>\uv-constraints.txt)
  and passes it to `uv tool install --constraints`. That export uses
  --all-extras, which is a SUPERSET of the [browser] extra the install
  actually requests -- so this script checks "every pinned package that IS
  installed matches its uv.lock pin", not "every pinned package is
  installed" (the latter would be a false failure on optional extras that
  were never supposed to install).

.PARAMETER PackageName
  The uv tool name to inspect (default: corvinos, same default install.ps1
  uses for $PackageName / $env:CORVIN_PKG).

.EXAMPLE
  pwsh -File tests/e2e/verify_windows_uv_lock.ps1

Exit codes: 0 every checked package matches; 1 at least one mismatch;
2 could not even run the check (no log dir / no constraints file / no venv /
zero overlap between pinned and installed -- refusing a vacuous pass).
#>
param(
    [string]$PackageName = "corvinos"
)

$ErrorActionPreference = "Stop"

# 1. Find the most recent install log dir and its constraints file.
$logDirs = Get-ChildItem -Path $env:TEMP -Filter "corvinos-install-*" -Directory -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending
if (-not $logDirs) {
    Write-Error "No corvinos-install-* log directory found under $env:TEMP -- did install.ps1 run first?"
    exit 2
}
$constraintsFile = Join-Path $logDirs[0].FullName "uv-constraints.txt"
if (-not (Test-Path -LiteralPath $constraintsFile)) {
    Write-Error "No uv-constraints.txt in $($logDirs[0].FullName) -- Get-UvLockConstraints did not produce one (uv.lock unreadable, or the fallback path ran). Nothing to verify."
    exit 2
}

# 2. Parse pinned package==version pairs (skip '# via ...' comment/continuation lines).
$pinned = @{}
foreach ($line in Get-Content -LiteralPath $constraintsFile) {
    if ($line -match '^\s*#' -or $line -match '^\s') { continue }
    if ($line -match '^([A-Za-z0-9_.\-]+)==([A-Za-z0-9_.\-+]+)') {
        $pinned[$matches[1].ToLowerInvariant()] = $matches[2]
    }
}
if ($pinned.Count -eq 0) {
    Write-Error "Parsed zero package pins out of $constraintsFile -- parser or uv's requirements-txt format changed."
    exit 2
}
Write-Host "Parsed $($pinned.Count) pinned packages from $constraintsFile"

# 3. Find the tool venv uv actually installed into, and list what's really there.
$toolDirOutput = (& uv tool dir).Trim()
if ($LASTEXITCODE -ne 0 -or -not $toolDirOutput) {
    Write-Error "'uv tool dir' failed or returned nothing"
    exit 2
}
$toolVenv = Join-Path $toolDirOutput $PackageName
$venvPython = Join-Path $toolVenv "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Error "No tool venv python at $venvPython -- 'uv tool install' for $PackageName did not succeed?"
    exit 2
}
$installedRaw = & uv pip list --python $venvPython --format freeze 2>$null
if (-not $installedRaw) {
    Write-Error "'uv pip list --python $venvPython' returned nothing"
    exit 2
}
$installed = @{}
foreach ($line in $installedRaw) {
    if ($line -match '^([A-Za-z0-9_.\-]+)==([A-Za-z0-9_.\-+]+)') {
        $installed[$matches[1].ToLowerInvariant()] = $matches[2]
    }
}
Write-Host "Found $($installed.Count) installed packages in $venvPython"

# 4. Compare: every INSTALLED package that is also PINNED must match exactly.
$checked = 0
$mismatches = @()
foreach ($name in $installed.Keys) {
    if ($pinned.ContainsKey($name)) {
        $checked++
        if ($installed[$name] -ne $pinned[$name]) {
            $mismatches += "{0}: installed {1}, uv.lock pins {2}" -f $name, $installed[$name], $pinned[$name]
        }
    }
}
if ($checked -eq 0) {
    Write-Error "Zero overlap between installed packages and pinned packages -- the two lists don't describe the same venv. Refusing to report a vacuous pass."
    exit 2
}
Write-Host "Checked $checked installed packages against their uv.lock pin."
if ($mismatches.Count -gt 0) {
    Write-Error ("{0} package(s) do not match uv.lock:`n  {1}" -f $mismatches.Count, ($mismatches -join "`n  "))
    exit 1
}
Write-Host "OK: all $checked installed packages that are pinned in uv.lock match exactly."
exit 0
