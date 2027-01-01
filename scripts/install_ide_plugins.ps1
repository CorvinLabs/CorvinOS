# install_ide_plugins.ps1 - install the CorvinOS chat plugin into every VS Code
# family editor and PyCharm found on this Windows machine.
#
# Called by install.ps1; can also be run on its own. Best effort: it never fails
# an install. Downloads only what the IDE's own plugin installer fetches.
# Opt out: install.ps1 -NoIdePlugins, or CORVIN_NO_IDE_PLUGINS=1.
$ErrorActionPreference = "Continue"

$VsCodeId     = "corvinos.corvinos-chat"
$JetBrainsId  = "com.corvinlabs.corvinos-chat"
$JetBrainsDir = "corvinos-chat"
$LimitMs      = 180000

if ($env:CORVIN_NO_IDE_PLUGINS -eq "1") { Write-Host "  IDE plugins: skipped (opted out)."; return }

# Returns $true when the launcher exits 0 within the time limit.
function Invoke-IdeCommand {
    param([string]$Exe, [string[]]$Arguments)
    try {
        $p = Start-Process -FilePath $Exe -ArgumentList $Arguments -WindowStyle Hidden -PassThru
        $null = $p.Handle
        if (-not $p.WaitForExit($LimitMs)) { try { $p.Kill() } catch { }; return $false }
        return ($p.ExitCode -eq 0)
    } catch { return $false }
}

$found = $false

$vscode = @()
foreach ($name in "code", "code-insiders", "codium", "cursor", "windsurf") {
    $cmd = Get-Command "$name.cmd" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd) { $vscode += $cmd.Source }
}
if (-not ($vscode | Where-Object { $_ -like "*\code.cmd" })) {
    foreach ($candidate in "$env:LOCALAPPDATA\Programs\Microsoft VS Code\bin\code.cmd",
                           "$env:ProgramFiles\Microsoft VS Code\bin\code.cmd") {
        if (Test-Path -LiteralPath $candidate) { $vscode += $candidate; break }
    }
}
foreach ($exe in ($vscode | Select-Object -Unique)) {
    $found = $true
    $name = [System.IO.Path]::GetFileNameWithoutExtension($exe)
    $installed = @()
    try { $installed = @(& $exe --list-extensions 2>$null) } catch { }
    if ($installed -contains $VsCodeId) {
        Write-Host "  IDE plugins: $name already has $VsCodeId."
    } elseif (Invoke-IdeCommand $exe @("--install-extension", $VsCodeId)) {
        Write-Host "  IDE plugins: installed $VsCodeId into $name."
    } else {
        Write-Host "  IDE plugins: $name could not install it - run: $name --install-extension $VsCodeId"
    }
}

# One PyCharm launcher is enough: the profile check below covers the newest one.
$pycharm = $null
foreach ($pattern in "$env:ProgramFiles\JetBrains\PyCharm*\bin\pycharm64.exe",
                     "$env:LOCALAPPDATA\Programs\PyCharm*\bin\pycharm64.exe",
                     "$env:LOCALAPPDATA\JetBrains\Toolbox\apps\PyCharm*\ch-0\*\bin\pycharm64.exe") {
    $hit = Get-Item -Path $pattern -ErrorAction SilentlyContinue | Sort-Object FullName | Select-Object -Last 1
    if ($hit) { $pycharm = $hit.FullName; break }
}
if (-not $pycharm) {
    $cmd = Get-Command "pycharm64.exe", "pycharm.cmd" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd) { $pycharm = $cmd.Source }
}
if ($pycharm) {
    $found = $true
    $newest = Get-ChildItem -Path "$env:APPDATA\JetBrains" -Directory -Filter "PyCharm*" -ErrorAction SilentlyContinue |
        Sort-Object Name | Select-Object -Last 1
    if ($newest -and (Test-Path -LiteralPath (Join-Path $newest.FullName "plugins\$JetBrainsDir"))) {
        Write-Host "  IDE plugins: PyCharm already has the CorvinOS plugin."
    } elseif (Invoke-IdeCommand $pycharm @("installPlugins", $JetBrainsId)) {
        Write-Host "  IDE plugins: installed the CorvinOS plugin into PyCharm (restart it if it is open)."
    } else {
        Write-Host "  IDE plugins: PyCharm could not install it (is it open, or older than 2025.2?)."
        Write-Host "               Close it, then use Settings > Plugins and search for CorvinOS."
    }
}

if (-not $found) { Write-Host "  IDE plugins: no VS Code or PyCharm found - nothing to install." }
