<#
.SYNOPSIS
    Completely uninstalls the Read Aloud utility: everything the installer created or added.

.DESCRIPTION
    Reads the install record %LOCALAPPDATA%\TextToSpeech\install-state.json written by install.ps1
    and removes exactly what it lists:
      - the app folder (%LOCALAPPDATA%\ReadAloudTTS, including its log)
      - the app data folder %LOCALAPPDATA%\TextToSpeech: every installed component's models (any
        component registered in src\models_manifest.json), settings.json and the install record
      - copies a Microsoft Store Python may have kept in its private storage
      - the Startup-folder shortcut and the legacy HKCU Run entry of older versions
      - Python packages the installer ADDED (never packages that were already there)
      - the Microsoft Visual C++ runtime, only if the installer installed it (asks first)
      - the app's temporary files, the installer's temporary download folders and the
        %TEMP%\ReadAloudTTS-setup folder used by the one-line PowerShell install
      - ReadAloudTTS-backup-* folders created by this project's rollback tools
    It also stops the running app and any TranslateGemma helper (llama-server) first.
    Python itself is NEVER removed, even if the installer installed it.

    Without an install record (versions installed before the record existed) the same well-known
    locations are removed; Python packages are left as they are.

.PARAMETER NonInteractive
    Do not ask questions (the Visual C++ runtime the installer added is removed).
.PARAMETER KeepVCRuntime
    Keep the Visual C++ runtime even if the installer installed it.
.PARAMETER KeepPythonPackages
    Keep the Python packages the installer added.
.PARAMETER SandboxRoot
    Test isolation: uninstall a sandbox install made with install.ps1 -SandboxRoot (no registry,
    no real Startup folder, no other processes).
#>
param(
    [switch]$NonInteractive,
    [switch]$KeepVCRuntime,
    [switch]$KeepPythonPackages,
    [string]$SandboxRoot = ""
)

$ErrorActionPreference = "Continue"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$env:PYTHONIOENCODING = "utf-8"
$env:PIP_DISABLE_PIP_VERSION_CHECK = "1"
Set-Location -Path $env:TEMP  # never run from inside a folder that is being deleted

Write-Host "=========================================" -ForegroundColor Yellow
Write-Host " Read Aloud Utility - Uninstall          " -ForegroundColor Yellow
Write-Host "=========================================" -ForegroundColor Yellow

$Local = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::LocalApplicationData)
if ($SandboxRoot) {
    $DataRoot = Join-Path $SandboxRoot "TextToSpeech"
    $AppDir = Join-Path $SandboxRoot "ReadAloudTTS"
    $ShortcutPath = Join-Path (Join-Path $SandboxRoot "Startup") "ReadAloudTTS.lnk"
    $BackupParent = $SandboxRoot
} else {
    $DataRoot = Join-Path $Local "TextToSpeech"
    $AppDir = Join-Path $Local "ReadAloudTTS"
    $ShortcutPath = Join-Path ([System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::Startup)) "ReadAloudTTS.lnk"
    $BackupParent = $Local
}
$StatePath = Join-Path $DataRoot "install-state.json"
$State = $null
if (Test-Path $StatePath) {
    try { $State = Get-Content -Path $StatePath -Raw -Encoding UTF8 | ConvertFrom-Json } catch {
        Write-Warning "The install record could not be read ($_); removing the standard locations."
    }
}
if ($State) {
    Write-Host "[*] Using the install record $StatePath" -ForegroundColor Cyan
    $AppDir = $State.app_dir  # $null for -InstallInPlace installs: that folder is the user's
    if ($State.data_root) { $DataRoot = $State.data_root }
    if ($State.startup_shortcut) { $ShortcutPath = $State.startup_shortcut }
} else {
    Write-Host "[*] No install record found: removing the standard locations of the app." -ForegroundColor Cyan
}

$Failures = @()
$Protected = @($env:USERPROFILE, $Local, $env:APPDATA, $env:TEMP, $env:SystemRoot, $env:ProgramFiles, ${env:ProgramFiles(x86)},
               [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::Startup)) |
    Where-Object { $_ } | ForEach-Object { $_.TrimEnd("\") }
function Test-SafeToRemove([string]$Path) {
    # Never a drive root, the profile or a well-known system/user folder, and never a shallow path.
    try { $full = [System.IO.Path]::GetFullPath($Path).TrimEnd("\") } catch { return $false }
    if ($Protected -contains $full) { return $false }
    return (($full -split "\\").Count -ge 4)
}
function Remove-PathSafely([string]$Path, [string]$What) {
    if (-not $Path -or -not (Test-Path -LiteralPath $Path)) { return }
    if (-not (Test-SafeToRemove $Path)) {
        Write-Warning "Refusing to remove a protected location: $Path"
        return
    }
    $sizeMB = 0
    try { $sizeMB = [math]::Round(((Get-ChildItem -LiteralPath $Path -Recurse -Force -File -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum) / 1MB, 1) } catch {}
    for ($i = 0; $i -lt 3; $i++) {
        Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction SilentlyContinue
        if (-not (Test-Path -LiteralPath $Path)) { break }
        Start-Sleep -Milliseconds 500
    }
    if (Test-Path -LiteralPath $Path) {
        $script:Failures += $Path
        Write-Warning "Could not remove $What : $Path"
    } else {
        Write-Host "[OK] Removed $What ($sizeMB MB): $Path" -ForegroundColor Green
    }
}

# 1. Stop the app and any TranslateGemma helper process.
$runDir = if ($AppDir) { $AppDir } elseif ($State -and $State.in_place_dir) { $State.in_place_dir } else { "<none>" }
$appMain = (Join-Path $runDir "main.pyw")
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    ($_.Name -like "python*" -and $_.CommandLine -and ($_.CommandLine.Contains($appMain) -or (-not $SandboxRoot -and $_.CommandLine -like "*ReadAloudTTS\main.pyw*"))) -or
    ($_.Name -eq "llama-server.exe" -and $_.ExecutablePath -and $_.ExecutablePath.StartsWith($DataRoot, [System.StringComparison]::OrdinalIgnoreCase))
} | ForEach-Object {
    Write-Host "[*] Stopping $($_.Name) (PID $($_.ProcessId))..." -ForegroundColor Yellow
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Milliseconds 700

# 2. Python packages the installer added (never the ones that were already there, never pip).
if ($State -and -not $KeepPythonPackages) {
    $python = $State.python.exe
    $keep = @("pip", "setuptools", "wheel") + @($State.pip_packages_preexisting)
    $toRemove = @($State.pip_packages_added | Where-Object { $_ -and ($keep -notcontains $_) })
    if ($toRemove.Count -gt 0 -and $python -and (Test-Path -LiteralPath $python)) {
        Write-Host "[*] Removing Python packages that the installer added: $($toRemove -join ', ')" -ForegroundColor Yellow
        & "$python" -m pip uninstall -y @toRemove 2>&1 | ForEach-Object { "    $_" } | Out-Host
        if ($LASTEXITCODE -ne 0) { Write-Warning "pip reported a problem while removing packages (exit $LASTEXITCODE)." }
    } elseif ($toRemove.Count -gt 0) {
        Write-Warning "The Python used by the app ($python) is gone, so its packages are gone too."
    } else {
        Write-Host "[OK] The installer added no Python packages." -ForegroundColor Green
    }
} elseif (-not $State) {
    Write-Host "[*] Python packages are left as they are (no install record says which ones the installer added)." -ForegroundColor Gray
}

# 3. Component model folders (from the record), then the whole app data folder.
if ($State -and $State.component_dirs) {
    foreach ($d in $State.component_dirs) { Remove-PathSafely $d "component models" }
}
Remove-PathSafely $DataRoot "app data (models, settings, install record)"

# 4. Copies kept by a Microsoft Store Python in its private storage (Windows redirects new
#    AppData folders created by packaged apps there).
if (-not $SandboxRoot) {
    Get-ChildItem -Path (Join-Path $Local "Packages") -Directory -Filter "PythonSoftwareFoundation.Python.*" -ErrorAction SilentlyContinue | ForEach-Object {
        foreach ($name in @("TextToSpeech", "ReadAloudTTS")) {
            Remove-PathSafely (Join-Path $_.FullName "LocalCache\Local\$name") "Store-Python private copy"
        }
    }
}

# 5. The app folder (program files and log) - only one the installer deployed.
if ($AppDir) { Remove-PathSafely $AppDir "app folder" }

# 6. Autostart: Startup shortcut and the legacy HKCU Run entry of older versions.
if (Test-Path -LiteralPath $ShortcutPath) {
    Remove-Item -LiteralPath $ShortcutPath -Force -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $ShortcutPath) { $Failures += $ShortcutPath } else { Write-Host "[OK] Removed Startup shortcut: $ShortcutPath" -ForegroundColor Green }
}
if (-not $SandboxRoot) {
    $RunKeyPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
    if (Get-ItemProperty -Path $RunKeyPath -Name "ReadAloudTTS" -ErrorAction SilentlyContinue) {
        Remove-ItemProperty -Path $RunKeyPath -Name "ReadAloudTTS" -Force -ErrorAction SilentlyContinue
        Write-Host "[OK] Removed legacy autostart entry HKCU\...\Run\ReadAloudTTS" -ForegroundColor Green
    }
}

# 7. Anything else the install record lists.
if ($State -and $State.created_paths) {
    foreach ($p in $State.created_paths.PSObject.Properties) { Remove-PathSafely $p.Name $p.Value.why }
}

# 8. Temporary files of the app and the installer.
if (-not $SandboxRoot) {
    Get-ChildItem -Path $env:TEMP -Force -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -like "read_aloud_tts_*" -or $_.Name -eq "read_aloud_llama_server.log" -or
        $_.Name -like "ReadAloudTTS-python-*" -or $_.Name -like "ReadAloudTTS-vcredist-*" -or
        $_.Name -like "ReadAloudTTS-setup*" -or $_.Name -like "ReadAloudTTS-uninstall-*.ps1"
    } | ForEach-Object { Remove-PathSafely $_.FullName "temporary file" }
}

# 9. Backups made by this project's rollback tools (identified by their content, never by name
#    alone): <folder>\state.json with the rollback fields, or a .created-by-read-aloud marker.
Get-ChildItem -Path $BackupParent -Directory -Filter "ReadAloudTTS-backup-*" -ErrorAction SilentlyContinue | ForEach-Object {
    $ours = Test-Path (Join-Path $_.FullName ".created-by-read-aloud")
    $st = Join-Path $_.FullName "state.json"
    if (-not $ours -and (Test-Path $st)) {
        try { $j = Get-Content $st -Raw | ConvertFrom-Json; $ours = ($j.app_dir -and $j.PSObject.Properties.Name -contains "run_key_value") } catch {}
    }
    if ($ours) { Remove-PathSafely $_.FullName "backup created by the Read Aloud rollback tools" }
}

# 10. Visual C++ runtime: only if the installer installed it.
if ($State -and $State.vc_runtime -and $State.vc_runtime.installed_by_installer -and -not $SandboxRoot) {
    $remove = -not $KeepVCRuntime
    if ($remove -and -not $NonInteractive) {
        Write-Host "The installer added the Microsoft Visual C++ runtime ($($State.vc_runtime.version)). Programs installed since then may also use it." -ForegroundColor Yellow
        Write-Host "Remove it? [Y/n]: " -NoNewline -ForegroundColor Yellow
        $answer = [System.Console]::ReadLine()
        $remove = [string]::IsNullOrWhiteSpace($answer) -or $answer.Trim().ToLower().StartsWith("y")
    }
    if ($remove) {
        $entry = Get-ChildItem "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall" -ErrorAction SilentlyContinue |
            ForEach-Object { Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue } |
            Where-Object { $_.DisplayName -like "Microsoft Visual C++ 2015-2022 Redistributable (x64)*" -and $_.BundleCachePath } | Select-Object -First 1
        if ($entry) {
            try {
                $p = Start-Process -FilePath $entry.BundleCachePath -ArgumentList "/uninstall /quiet /norestart" -Verb RunAs -Wait -PassThru
                if (@(0, 3010) -contains $p.ExitCode) { Write-Host "[OK] Removed the Visual C++ runtime." -ForegroundColor Green }
                else { Write-Warning "The Visual C++ runtime uninstaller exited with code $($p.ExitCode)." }
            } catch { Write-Warning "The Visual C++ runtime was not removed: $($_.Exception.Message)" }
        } else {
            Write-Host "[*] The Visual C++ runtime is no longer installed." -ForegroundColor Gray
        }
    } else {
        Write-Host "[*] Keeping the Visual C++ runtime." -ForegroundColor Gray
    }
}

# Python is never removed.
if ($State -and $State.python) {
    $how = if ($State.python.installed_by_installer) { "it was installed by the Read Aloud installer" } else { "it was already on this computer" }
    Write-Host "[*] Python was left installed ($($State.python.exe); $how). Remove it in Settings > Apps if nothing else needs it." -ForegroundColor Gray
}

Write-Host "=========================================" -ForegroundColor Yellow
if ($Failures.Count -gt 0) {
    Write-Host "Uninstall finished, but these could not be removed (close any program using them and run uninstall.bat again):" -ForegroundColor Yellow
    $Failures | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }
    Write-Host "=========================================" -ForegroundColor Yellow
    exit 1
}
Write-Host "Uninstall complete: everything the Read Aloud installer added has been removed." -ForegroundColor Green
Write-Host "=========================================" -ForegroundColor Yellow
exit 0
