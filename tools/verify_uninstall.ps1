<#
.SYNOPSIS
    Checks that uninstalling the Read Aloud utility left nothing behind.

.DESCRIPTION
    Run it twice:
      1. BEFORE installing:   powershell -ExecutionPolicy Bypass -File tools\verify_uninstall.ps1 -Before
      2. AFTER uninstalling:  powershell -ExecutionPolicy Bypass -File tools\verify_uninstall.ps1 -After

    -Before saves a snapshot of the places an install can touch: the top-level entries of
    %LOCALAPPDATA%, %APPDATA%, %TEMP% and the Startup folder, Microsoft Store Python's private
    storage, the HKCU Run values, the Python packages of every Python found, and the free disk
    space. -After compares and lists every leftover with its size:
      - FAIL items look like the app's (ReadAloudTTS, TextToSpeech, read_aloud*, ...), or are
        Python packages / Run values / Startup shortcuts that were not there before.
      - Other new entries are listed separately: other programs also create files over time.
    Python itself is expected to stay (the uninstaller never removes it), so Python installation
    folders are reported as "kept by design".

.PARAMETER SnapshotPath
    Where the -Before snapshot is saved (default: next to this script).
.PARAMETER ScanRoots
    Override the folders to scan (used by the automated tests).
#>
param(
    [switch]$Before,
    [switch]$After,
    [string]$SnapshotPath = "",
    [string[]]$ScanRoots = @(),
    [string[]]$PythonExes = @()
)

$ErrorActionPreference = "Continue"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
if (-not $SnapshotPath) { $SnapshotPath = Join-Path $PSScriptRoot "verify-uninstall-before.json" }
if (-not ($Before -xor $After)) { Write-Host "Use -Before (before installing) or -After (after uninstalling)."; exit 2 }

$Local = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::LocalApplicationData)
$Roaming = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::ApplicationData)
$Startup = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::Startup)
if ($ScanRoots.Count -eq 0) {
    $ScanRoots = @($Local, $Roaming, $env:TEMP, $Startup)
    Get-ChildItem -Path (Join-Path $Local "Packages") -Directory -Filter "PythonSoftwareFoundation.Python.*" -ErrorAction SilentlyContinue |
        ForEach-Object { $ScanRoots += (Join-Path $_.FullName "LocalCache\Local"); $ScanRoots += (Join-Path $_.FullName "LocalCache\Roaming") }
}
$OurPatterns = @("ReadAloudTTS*", "TextToSpeech*", "read_aloud*", "ReadAloud*", "verify-uninstall*")
$PythonPatterns = @("Python", "Python3*", "py.exe", "pyw.exe")  # kept by design

function Get-Size([string]$Path) {
    try {
        $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
        if ($item.PSIsContainer) {
            return [int64]((Get-ChildItem -LiteralPath $Path -Recurse -Force -File -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum)
        }
        return [int64]$item.Length
    } catch { return [int64]0 }
}

function Find-Pythons {
    $found = @()
    foreach ($p in $PythonExes) { if (Test-Path $p) { $found += $p } }
    if ($PythonExes.Count -eq 0) {
        foreach ($c in @(Get-Command python -All -ErrorAction SilentlyContinue)) {
            if ($c.Source -and (Get-Item $c.Source).Length -gt 0) { $found += $c.Source }
        }
        Get-ChildItem -Path (Join-Path $Local "Programs\Python") -Directory -ErrorAction SilentlyContinue |
            ForEach-Object { $exe = Join-Path $_.FullName "python.exe"; if (Test-Path $exe) { $found += $exe } }
        $store = Join-Path $Local "Microsoft\WindowsApps\python.exe"
        if (Test-Path $store) { $found += $store }
    }
    return @($found | Sort-Object -Unique)
}

function Get-PipNames([string]$Python) {
    try {
        $out = & $Python -m pip list --format=json --disable-pip-version-check 2>$null
        $names = @()
        foreach ($p in (ConvertFrom-Json -InputObject ($out -join ""))) { $names += ($p.name.ToLower() -replace "_", "-") }
        return ,$names
    } catch { return ,@() }
}

function Take-Snapshot {
    $entries = @{}
    foreach ($root in $ScanRoots) {
        if (-not (Test-Path -LiteralPath $root)) { continue }
        foreach ($e in Get-ChildItem -LiteralPath $root -Force -ErrorAction SilentlyContinue) {
            $entries[$e.FullName] = [ordered]@{ dir = $e.PSIsContainer; size = if ($e.PSIsContainer) { $null } else { $e.Length } }
        }
    }
    $run = @{}
    $props = Get-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" -ErrorAction SilentlyContinue
    if ($props) { foreach ($p in $props.PSObject.Properties) { if ($p.Name -notlike "PS*") { $run[$p.Name] = [string]$p.Value } } }
    $pips = @{}
    foreach ($py in Find-Pythons) { $pips[$py] = Get-PipNames $py }
    $drive = [System.IO.Path]::GetPathRoot($Local)
    return [ordered]@{
        taken = (Get-Date).ToString("s")
        free_bytes = ([System.IO.DriveInfo]::new($drive)).AvailableFreeSpace
        entries = $entries
        run_values = $run
        pip = $pips
    }
}

function Matches-Any([string]$Name, [string[]]$Patterns) {
    foreach ($p in $Patterns) { if ($Name -like $p) { return $true } }
    return $false
}

if ($Before) {
    $snap = Take-Snapshot
    $snap | ConvertTo-Json -Depth 6 | Set-Content -Path $SnapshotPath -Encoding UTF8
    Write-Host "[OK] Snapshot saved: $SnapshotPath" -ForegroundColor Green
    Write-Host "     $($snap.entries.Count) entries, $([math]::Round($snap.free_bytes / 1GB, 2)) GB free. Now install, test, uninstall, then run this script with -After." -ForegroundColor Gray
    exit 0
}

if (-not (Test-Path $SnapshotPath)) { Write-Host "No snapshot found at $SnapshotPath. Run with -Before first." -ForegroundColor Red; exit 2 }
$old = Get-Content -Path $SnapshotPath -Raw -Encoding UTF8 | ConvertFrom-Json
$oldEntries = @{}
foreach ($p in $old.entries.PSObject.Properties) { $oldEntries[$p.Name] = $true }
$now = Take-Snapshot

$fail = @()
$noise = @()
$pythonKept = @()
foreach ($path in $now.entries.Keys) {
    if ($oldEntries.ContainsKey($path)) { continue }
    $name = Split-Path $path -Leaf
    if ($path -eq $SnapshotPath) { continue }
    $size = Get-Size $path
    $line = "{0,10:N1} MB  {1}" -f ($size / 1MB), $path
    if (Matches-Any $name $OurPatterns) { $fail += $line }
    elseif ((Matches-Any $name $PythonPatterns) -or $path -like "*\Programs\Python*" -or
            ($name -eq "Programs" -and @(Get-ChildItem -LiteralPath $path -Force -ErrorAction SilentlyContinue | Where-Object { $_.Name -ne "Python" }).Count -eq 0)) {
        $pythonKept += $line
    }
    elseif ($name -eq "Package Cache") { $pythonKept += ($line + "   (Windows installer cache, used to uninstall Python later)") }
    else { $noise += $line }
}
foreach ($name in $now.run_values.Keys) {
    if ($name -like "ReadAloud*") { $fail += "  registry  HKCU\...\Run\$name = $($now.run_values[$name])" }
}
foreach ($py in $now.pip.Keys) {
    $prevNames = @()  # (not $before: PowerShell names are case-insensitive and -Before is a switch)
    if ($old.pip.PSObject.Properties.Name -contains $py) { $prevNames = @($old.pip.$py) }
    $new = @($now.pip[$py] | Where-Object { $prevNames -notcontains $_ })
    if (-not ($old.pip.PSObject.Properties.Name -contains $py)) {
        # A Python that did not exist before (installed by the Read Aloud installer): it is kept,
        # but every package the installer added to it must be gone again.
        $new = @($new | Where-Object { @("pip", "setuptools", "wheel") -notcontains $_ })
        $pythonKept += "  (Python installed since the snapshot: $py)"
    }
    if ($new.Count -gt 0) {
        $fail += "  pip       $py : packages added and not removed: $($new -join ', ')"
    }
}

$freeDeltaMB = [math]::Round(($now.free_bytes - [int64]$old.free_bytes) / 1MB)
Write-Host "=========================================" -ForegroundColor Cyan
Write-Host " Read Aloud uninstall check (snapshot from $($old.taken))" -ForegroundColor Cyan
Write-Host "=========================================" -ForegroundColor Cyan
Write-Host "Free disk space: $freeDeltaMB MB compared with before installing (Python and other programs' activity included)." -ForegroundColor Gray
if ($pythonKept.Count) {
    Write-Host "`nKept by design (Python is never removed):" -ForegroundColor Gray
    $pythonKept | ForEach-Object { Write-Host "  $_" -ForegroundColor Gray }
}
if ($noise.Count) {
    Write-Host "`nOther new items (most likely created by other programs or Windows, not by Read Aloud):" -ForegroundColor Gray
    $noise | Select-Object -First 40 | ForEach-Object { Write-Host "  $_" -ForegroundColor Gray }
    if ($noise.Count -gt 40) { Write-Host "  ... and $($noise.Count - 40) more" -ForegroundColor Gray }
}
if ($fail.Count) {
    Write-Host "`nFAIL: Read Aloud leftovers found:" -ForegroundColor Red
    $fail | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
    exit 1
}
Write-Host "`nPASS: nothing from Read Aloud is left." -ForegroundColor Green
exit 0
