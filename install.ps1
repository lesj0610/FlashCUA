<#
.SYNOPSIS
  One-shot installer and updater for FlashCUA Windows x64 (with automatic Hermes Agent plugin setup).

.DESCRIPTION
  Downloads FlashCUA.exe and SHA256SUMS.txt from GitHub Releases, verifies the SHA-256 checksum,
  installs into %LOCALAPPDATA%\FlashCUA (or a custom -InstallDir / $env:FLASHCUA_INSTALL_DIR),
  creates a Start Menu shortcut (and optional Desktop shortcut), installs/updates the bundled
  native Hermes Agent plugin if Hermes is present on this PC, and launches FlashCUA.exe.

.EXAMPLE
  irm https://raw.githubusercontent.com/lesj0610/FlashCUA/main/install.ps1 | iex

.EXAMPLE
  .\install.ps1 -InstallDir "D:\Tools\FlashCUA" -DesktopShortcut
#>
[CmdletBinding()]
param(
    [string]$Repo = "lesj0610/FlashCUA",
    [string]$Version = "latest",
    [string]$InstallDir = $(if ($env:FLASHCUA_INSTALL_DIR) { $env:FLASHCUA_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA "FlashCUA" }),
    [switch]$DesktopShortcut,
    [switch]$SkipHermesPlugin,
    [switch]$NoLaunch
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Resolve-ReleaseBaseUrl {
    param([string]$TargetRepo, [string]$TargetVersion)
    if ($TargetVersion -eq "latest" -or [string]::IsNullOrWhiteSpace($TargetVersion)) {
        return "https://github.com/$TargetRepo/releases/latest/download"
    }
    return "https://github.com/$TargetRepo/releases/download/$TargetVersion"
}

function New-ShortcutFile {
    param([string]$ShortcutPath, [string]$TargetPath, [string]$WorkingDir)
    $parent = Split-Path -Parent $ShortcutPath
    if ($parent -and !(Test-Path $parent)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    $shell = New-Object -ComObject WScript.Shell
    $sc = $shell.CreateShortcut($ShortcutPath)
    $sc.TargetPath = $TargetPath
    $sc.WorkingDirectory = $WorkingDir
    $sc.Description = "FlashCUA Live Desktop Agent"
    $sc.Save()
}

$baseUrl = Resolve-ReleaseBaseUrl -TargetRepo $Repo -TargetVersion $Version
$exeUrl = "$baseUrl/FlashCUA.exe"
$sumUrl = "$baseUrl/SHA256SUMS.txt"

$stageDir = Join-Path ([System.IO.Path]::GetTempPath()) ("flashcua_install_" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $stageDir | Out-Null

try {
    $stageExe = Join-Path $stageDir "FlashCUA.exe"
    $stageSum = Join-Path $stageDir "SHA256SUMS.txt"

    Write-Host "[1/5] Downloading FlashCUA.exe and SHA256SUMS.txt ($Version)..." -ForegroundColor Cyan
    Invoke-WebRequest -Uri $sumUrl -OutFile $stageSum -UseBasicParsing
    Invoke-WebRequest -Uri $exeUrl -OutFile $stageExe -UseBasicParsing

    Write-Host "[2/5] Verifying SHA-256 checksum..." -ForegroundColor Cyan
    $expectedHash = ""
    foreach ($line in (Get-Content -Path $stageSum)) {
        if ($line -match '^\s*([0-9a-fA-F]{64})\s+\*?FlashCUA\.exe\s*$') {
            $expectedHash = $Matches[1].ToLowerInvariant()
            break
        }
    }
    if (-not $expectedHash) {
        throw "Could not parse FlashCUA.exe SHA-256 entry from SHA256SUMS.txt"
    }
    $actualHash = (Get-FileHash -Path $stageExe -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualHash -ne $expectedHash) {
        throw "SHA-256 mismatch! Expected $expectedHash, got $actualHash"
    }
    Write-Host "  OK: $actualHash" -ForegroundColor Green

    Write-Host "[3/5] Installing to $InstallDir..." -ForegroundColor Cyan
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    Get-Process FlashCUA, LivePanel -ErrorAction SilentlyContinue | Stop-Process -Force
    Start-Sleep -Milliseconds 300
    $targetExe = Join-Path $InstallDir "FlashCUA.exe"
    Copy-Item -Path $stageExe -Destination $targetExe -Force

    # Record installed exe path so same-PC Hermes can auto-launch FlashCUA.exe when needed.
    $cfgDir = Join-Path $env:APPDATA "FlashCUA"
    New-Item -ItemType Directory -Force -Path $cfgDir | Out-Null
    @{ exe = $targetExe; installed_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ") } |
        ConvertTo-Json | Set-Content -Encoding utf8 -Path (Join-Path $cfgDir "install.json")

    $startMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
    New-ShortcutFile -ShortcutPath (Join-Path $startMenuDir "FlashCUA.lnk") -TargetPath $targetExe -WorkingDir $InstallDir
    if ($DesktopShortcut) {
        $desktopDir = [Environment]::GetFolderPath("Desktop")
        New-ShortcutFile -ShortcutPath (Join-Path $desktopDir "FlashCUA.lnk") -TargetPath $targetExe -WorkingDir $InstallDir
    }

    Write-Host "[4/5] Checking Hermes Agent integration..." -ForegroundColor Cyan
    if (-not $SkipHermesPlugin) {
        $hermesHome = if ($env:HERMES_HOME) { $env:HERMES_HOME } else { Join-Path $HOME ".hermes" }
        if (Test-Path $hermesHome) {
            $out = & $targetExe --install-hermes-plugin --if-exists 2>&1
            if ($LASTEXITCODE -eq 0) {
                Write-Host "  Installed/updated native Hermes plugin: $out" -ForegroundColor Green
            } else {
                Write-Warning "  Hermes plugin setup returned exit $LASTEXITCODE: $out"
            }
        } else {
            Write-Host "  Hermes home not found at $hermesHome (skipped; install anytime from Settings -> Agent integration)." -ForegroundColor DarkGray
        }
    }

    Write-Host "[5/5] Done! Installed at: $targetExe" -ForegroundColor Green
    if (-not $NoLaunch) {
        Start-Process -FilePath $targetExe -WorkingDirectory $InstallDir
        Write-Host "  Launched FlashCUA.exe. Open gear (Settings) -> Connection to configure your relay server." -ForegroundColor Cyan
    }
} finally {
    if (Test-Path $stageDir) {
        Remove-Item -Recurse -Force -Path $stageDir -ErrorAction SilentlyContinue
    }
}
