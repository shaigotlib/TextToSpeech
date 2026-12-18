<#
.SYNOPSIS
    Uninstalls the Read Aloud utility and removes its Windows Startup shortcut.
#>

$ErrorActionPreference = "Stop"

Write-Host "=========================================" -ForegroundColor Yellow
Write-Host " Read Aloud Utility - Uninstallation     " -ForegroundColor Yellow
Write-Host "=========================================" -ForegroundColor Yellow

# 1. Stop any running instances
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like "*main.pyw*" } | ForEach-Object {
    Write-Host "[*] Terminating process (PID: $($_.ProcessId))..." -ForegroundColor Yellow
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

# 2. Remove Startup Shortcut & Registry Run entry
$StartupFolder = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::Startup)
$ShortcutPath = Join-Path $StartupFolder "ReadAloudTTS.lnk"

if (Test-Path $ShortcutPath) {
    Remove-Item -Path $ShortcutPath -Force
    Write-Host "[OK] Removed Windows Startup shortcut from: $ShortcutPath" -ForegroundColor Green
} else {
    Write-Host "[*] Startup shortcut was not present." -ForegroundColor Gray
}

try {
    $RunKeyPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
    if (Get-ItemProperty -Path $RunKeyPath -Name "ReadAloudTTS" -ErrorAction SilentlyContinue) {
        Remove-ItemProperty -Path $RunKeyPath -Name "ReadAloudTTS" -Force -ErrorAction SilentlyContinue
        Write-Host "[OK] Removed autostart entry from HKCU Run key." -ForegroundColor Green
    }
} catch {
    Write-Warning "Could not remove HKCU Run key: $_"
}

# 3. Remove Standard App Directory (%LOCALAPPDATA%\ReadAloudTTS) if installed there
$StandardAppDir = Join-Path ([System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::LocalApplicationData)) "ReadAloudTTS"
if (Test-Path $StandardAppDir) {
    try {
        Remove-Item -Path $StandardAppDir -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "[OK] Removed standard application directory: $StandardAppDir" -ForegroundColor Green
    } catch {
        Write-Warning "Could not remove directory ${StandardAppDir}: $_"
    }
}

# 4. Remove downloaded offline models (%LOCALAPPDATA%\TextToSpeech: Hebrew voice, translation)
$ModelsDataDir = Join-Path ([System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::LocalApplicationData)) "TextToSpeech"
if (Test-Path $ModelsDataDir) {
    try {
        Remove-Item -Path $ModelsDataDir -Recurse -Force -ErrorAction Stop
        Write-Host "[OK] Removed offline models: $ModelsDataDir" -ForegroundColor Green
    } catch {
        Write-Warning "Could not remove models directory ${ModelsDataDir}: $_"
    }
}

# 5. Remove private model copies that a Microsoft Store Python may have kept in its own package
#    storage (Windows redirects new AppData folders created by packaged apps there).
$PkgRoot = Join-Path ([System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::LocalApplicationData)) "Packages"
Get-ChildItem -Path $PkgRoot -Directory -Filter "PythonSoftwareFoundation.Python.*" -ErrorAction SilentlyContinue | ForEach-Object {
    $virt = Join-Path $_.FullName "LocalCache\Local\TextToSpeech"
    if (Test-Path $virt) {
        Remove-Item -Path $virt -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "[OK] Removed model copies in Python's private storage: $virt" -ForegroundColor Green
    }
}

Write-Host "=========================================" -ForegroundColor Yellow
Write-Host "Uninstallation Complete." -ForegroundColor Green
Write-Host "=========================================" -ForegroundColor Yellow
