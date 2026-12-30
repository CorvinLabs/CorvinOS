# Release install matrix (.github/workflows/release-install.yml): what "installed" means on Windows. ASCII only (PowerShell 5.1).
#   verify.ps1 -Dir <checkout> -Label x     console answers, login and API work, installed version is the checkout's
#   verify.ps1 -Gone -Label x               nothing answers on the port and the CorvinOS tool is no longer installed
param([string]$Dir, [string]$Label, [switch]$Gone)
$ErrorActionPreference = "Continue"
$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"

function Show-Diagnostics {
    uv tool list
    Get-ScheduledTask -TaskPath '\CorvinOS\' -ErrorAction SilentlyContinue | Format-Table -AutoSize | Out-String
    Get-ChildItem $env:TEMP -Filter 'corvinos-*' -ErrorAction SilentlyContinue |
        ForEach-Object { if ($_.PSIsContainer) { Get-ChildItem $_.FullName -File } else { $_ } } |
        ForEach-Object { Write-Host "---- $($_.FullName)"; Get-Content $_.FullName -Tail 40 }
}
function Fail([string]$msg) { Write-Host "::error::[$Label] $msg"; Show-Diagnostics; exit 1 }
function Test-Console {
    try { $null = Invoke-WebRequest "http://127.0.0.1:8765/console/" -UseBasicParsing -TimeoutSec 5; return $true } catch { return $false }
}

if ($Gone) {
    for ($i = 0; $i -lt 20 -and (Test-Console); $i++) { Start-Sleep 2 }
    if (Test-Console) { Fail "a console still answers on 8765 after uninstall" }
    if ((uv tool list 2>$null) -match '^corvinos ') { Fail "the corvinos tool is still installed after uninstall" }
    Write-Host "[$Label] gone"; exit 0
}

& python (Join-Path $Dir "scripts\verify_install.py") --wait 300
if ($LASTEXITCODE -ne 0) { Fail "verify_install.py failed" }
$want = (Select-String -Path (Join-Path $Dir "pyproject.toml") -Pattern '^version = "([^"]+)"').Matches[0].Groups[1].Value
if (Get-Command uv -ErrorAction SilentlyContinue) {
    if (-not ((uv tool list 2>$null) -match "^corvinos v$([regex]::Escape($want))$")) { Fail "installed version is not $want" }
}
Write-Host "[$Label] OK ($want)"
