<#
.SYNOPSIS
    Installs, validates prerequisites, and registers the Read Aloud utility for automatic background startup on Windows.
    Handles brand-new (empty) computers, checks for Python and upgrades older Python versions if needed,
    and asks user permission before installing or upgrading any software or package.
.PARAMETER TestOnly
    Runs validation and shortcut verification without starting the background service.
.PARAMETER NonInteractive
    Runs without interactive user prompts, assuming Yes for required installations.
.PARAMETER DeclineAll
    Simulates user declining all permission prompts (useful for validation tests).
.PARAMETER UpdateDependencies
    Checks for and offers updates to existing Python packages.
.PARAMETER SimulateOldPython
    Test simulation flag to verify detection and permission prompts for older Python versions (<3.10).
.PARAMETER SimulateNoPython
    Test simulation flag to verify detection and installation flow when Python is absent.
.PARAMETER SkipActualWebInstall
    Used in test validation to simulate user approval without actually invoking external web installers.
.PARAMETER Components
    Optional offline components to install without asking, comma separated (for example
    "hebrew-voice,translation"), or "none". Optional components are never downloaded unless the
    user chooses them: without this parameter the installer asks about each one (showing its
    download and disk size), and in -NonInteractive mode it installs none.
.PARAMETER SandboxRoot
    Test isolation: deploys the app, the Startup shortcut and the models under this folder, and
    never touches the registry, the real Startup folder, or a running instance of the app.
#>
param(
    [switch]$TestOnly,
    [switch]$NonInteractive,
    [switch]$DeclineAll,
    [switch]$UpdateDependencies,
    [switch]$SimulateOldPython,
    [switch]$SimulateNoPython,
    [switch]$SimulateStoreAliasStub,
    [switch]$SkipActualWebInstall,
    [switch]$InstallInPlace,
    [string]$Components = "",
    [string]$SandboxRoot = ""
)

$ErrorActionPreference = "Stop"

function Invoke-ProcessCapture {
    <#
    .SYNOPSIS
        Executes a process directly via System.Diagnostics.Process, capturing stdout and stderr
        without routing through PowerShell's native error stream. This prevents
        NativeCommandError failures when a command (e.g. Windows Store python stub) writes to stderr
        while $ErrorActionPreference = 'Stop'.
    #>
    param(
        [string]$FilePath,
        [string]$Arguments = "",
        [int]$TimeoutMs = 10000
    )

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $psi.Arguments = $Arguments
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true

    try {
        $proc = [System.Diagnostics.Process]::Start($psi)
        $stdout = $proc.StandardOutput.ReadToEnd()
        $stderr = $proc.StandardError.ReadToEnd()
        $exited = $proc.WaitForExit($TimeoutMs)
        if (-not $exited) {
            try { $proc.Kill() } catch {}
            return @{ ExitCode = -1; Stdout = ""; Stderr = "Process timed out after $TimeoutMs ms." }
        }
        return @{ ExitCode = $proc.ExitCode; Stdout = $stdout.Trim(); Stderr = $stderr.Trim() }
    } catch {
        return @{ ExitCode = -1; Stdout = ""; Stderr = $_.ToString() }
    }
}

function Test-PythonExecutableCandidate {
    <#
    .SYNOPSIS
        Tests if a candidate path is a genuine, functioning Python executable.
        Discards broken Windows App Execution Alias stubs (which exit with code 9009
        or output "Python was not found").
    #>
    param([string]$CandidatePath)

    if ([string]::IsNullOrWhiteSpace($CandidatePath)) { return $null }
    if (-not (Test-Path $CandidatePath)) { return $null }

    # If it is a WindowsApps execution alias, check that it's not a broken 0-byte stub
    if ($CandidatePath -like "*\WindowsApps\*") {
        try {
            $item = Get-Item $CandidatePath -ErrorAction SilentlyContinue
            if ($item -and $item.Length -eq 0) {
                # Test whether it actually runs Python or just outputs the Store redirect
                $testRun = Invoke-ProcessCapture -FilePath $CandidatePath -Arguments "--version" -TimeoutMs 4000
                if ($testRun.ExitCode -ne 0 -or $testRun.Stderr -like "*Python was not found*" -or -not ($testRun.Stdout -match 'Python \d+')) {
                    return $null
                }
            }
        } catch {
            return $null
        }
    }

    $verCapture = Invoke-ProcessCapture -FilePath $CandidatePath -Arguments '-c "import sys; print(f''{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}'')"' -TimeoutMs 5000
    if ($verCapture.ExitCode -eq 0 -and ($verCapture.Stdout -match '^\d+\.\d+\.\d+')) {
        $verStr = $verCapture.Stdout.Trim()
        $parsed = $null
        try { $parsed = [version]$verStr } catch {}
        return @{
            Path = $CandidatePath
            Version = $verStr
            ParsedVersion = $parsed
        }
    }

    return $null
}

function Ask-UserPermission {
    param(
        [string]$PromptMessage,
        [bool]$DefaultYes = $true
    )

    if ($DeclineAll) {
        Write-Host "$PromptMessage [Declined: DeclineAll flag]" -ForegroundColor DarkGray
        return $false
    }

    if ($NonInteractive) {
        Write-Host "$PromptMessage [Auto-Approved: NonInteractive mode]" -ForegroundColor DarkGray
        return $true
    }

    $defaultChoice = if ($DefaultYes) { "Y/n" } else { "y/N" }
    Write-Host "$PromptMessage [$defaultChoice]: " -NoNewline -ForegroundColor Yellow
    $response = [System.Console]::ReadLine()
    if ([string]::IsNullOrWhiteSpace($response)) {
        return $DefaultYes
    }
    $trimmed = $response.Trim().ToLower()
    return ($trimmed -eq "y" -or $trimmed -eq "yes")
}

function Install-PythonFromWeb {
    if ($SkipActualWebInstall) {
        Write-Host "[OK] Simulated web installer execution (SkipActualWebInstall)." -ForegroundColor Green
        return $true
    }

    Write-Host "[*] Looking for Windows Package Manager (winget)..." -ForegroundColor Cyan
    $wingetCmd = Get-Command winget -ErrorAction SilentlyContinue
    if ($wingetCmd) {
        Write-Host "[*] Installing Python 3.10 via winget..." -ForegroundColor Yellow
        & winget install Python.Python.3.10 --silent --accept-package-agreements --accept-source-agreements
        if ($LASTEXITCODE -eq 0) {
            Write-Host "[OK] Python 3.10 installed successfully via winget." -ForegroundColor Green
            return $true
        }
    }

    Write-Host "[*] Downloading official Python 3.10.11 64-bit installer from python.org..." -ForegroundColor Yellow
    $downloadUrl = "https://www.python.org/ftp/python/3.10.11/python-3.10.11-amd64.exe"
    $installerPath = Join-Path $env:TEMP "python-3.10.11-amd64.exe"

    try {
        [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12
        $webClient = New-Object System.Net.WebClient
        $webClient.DownloadFile($downloadUrl, $installerPath)
        Write-Host "[OK] Downloaded Python installer to $installerPath" -ForegroundColor Green

        Write-Host "[*] Running Python installer with standard options (PrependPath=1, InstallLauncherAllUsers=1)..." -ForegroundColor Yellow
        $proc = Start-Process -FilePath $installerPath -ArgumentList "/quiet InstallAllUsers=0 PrependPath=1 Include_pip=1 Include_launcher=1" -Wait -PassThru
        if ($proc.ExitCode -eq 0) {
            Write-Host "[OK] Python 3.10 installed successfully from official installer." -ForegroundColor Green
            return $true
        } else {
            Write-Warning "Python installer exited with code $($proc.ExitCode)."
            return $false
        }
    } catch {
        Write-Warning "Direct download failed: $_"
        return $false
    } finally {
        if (Test-Path $installerPath) {
            Remove-Item $installerPath -Force -ErrorAction SilentlyContinue
        }
    }
}

Write-Host "=========================================" -ForegroundColor Cyan
Write-Host " Read Aloud Utility - Installation Setup " -ForegroundColor Cyan
Write-Host "=========================================" -ForegroundColor Cyan

# -----------------------------------------------------------------------------
# 1. Resolve Project Root and Main Script
# -----------------------------------------------------------------------------
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$MainScriptPath = Join-Path $ScriptDir "main.pyw"

if (-not (Test-Path $MainScriptPath)) {
    Write-Error "Could not find main.pyw at: $MainScriptPath"
    exit 1
}
Write-Host "[OK] Project directory resolved: $ScriptDir" -ForegroundColor Green

# -----------------------------------------------------------------------------
# 2. Check Python 3.10+ Prerequisite & Handle Missing or Older Versions
# -----------------------------------------------------------------------------
Write-Host "`n[*] Checking Python 3.10+ prerequisite..." -ForegroundColor Cyan

$PythonExe = $null
$pyVerOutput = $null
$parsedVer = $null

if (-not $SimulateNoPython -and -not $SimulateStoreAliasStub) {
    # Build list of potential Python candidates in priority order
    $candidates = @()

    # 1. Search for all python executables in system and user PATH
    $pyCmds = Get-Command python -All -ErrorAction SilentlyContinue
    foreach ($cmd in $pyCmds) {
        if ($cmd.Source) { $candidates += $cmd.Source }
    }

    # 2. Check the Python Launcher (py.exe)
    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pyLauncher -and $pyLauncher.Source) {
        $launcherRun = Invoke-ProcessCapture -FilePath $pyLauncher.Source -Arguments '-3 -c "import sys; print(sys.executable)"' -TimeoutMs 4000
        if ($launcherRun.ExitCode -eq 0 -and [string]::IsNullOrWhiteSpace($launcherRun.Stdout) -eq $false) {
            $candidates += $launcherRun.Stdout.Trim()
        }
    }

    # 3. Check well-known standard installation paths
    $candidates += @(
        "C:\Python313\python.exe",
        "C:\Python312\python.exe",
        "C:\Python311\python.exe",
        "C:\Python310\python.exe",
        "C:\Python39\python.exe",
        "C:\Python38\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python310\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python39\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python38\python.exe"
    )

    # De-duplicate while preserving priority order
    $seen = @{}
    $uniqueCandidates = @()
    foreach ($c in $candidates) {
        if (-not [string]::IsNullOrWhiteSpace($c)) {
            $norm = $c.Trim().ToLower()
            if (-not $seen.ContainsKey($norm)) {
                $seen[$norm] = $true
                $uniqueCandidates += $c.Trim()
            }
        }
    }

    # Test each candidate safely (skipping non-functional Windows Store stub execution aliases)
    $bestCandidate = $null
    foreach ($cand in $uniqueCandidates) {
        $tested = Test-PythonExecutableCandidate -CandidatePath $cand
        if ($tested) {
            # Prefer Python >= 3.10 immediately if found
            if ($tested.ParsedVersion -and ($tested.ParsedVersion -ge [version]"3.10")) {
                $bestCandidate = $tested
                break
            }
            # Otherwise save the first working Python (even if older) for potential upgrade prompt
            if (-not $bestCandidate) {
                $bestCandidate = $tested
            }
        }
    }

    if ($bestCandidate) {
        $PythonExe = $bestCandidate.Path
        $pyVerOutput = $bestCandidate.Version
        $parsedVer = $bestCandidate.ParsedVersion
    }
}

# If Python is not installed at all (or only broken stubs were found)
if (-not $PythonExe) {
    Write-Warning "Python was NOT found on this computer."
    Write-Host "Python 3.10+ is required for the Read Aloud utility." -ForegroundColor Yellow
    $allowInstallPy = Ask-UserPermission -PromptMessage "Would you like to install Python 3.10 now?" -DefaultYes $true
    if ($allowInstallPy) {
        $installSuccess = Install-PythonFromWeb
        if ($installSuccess) {
            # Refresh PATH
            $sysPath = [System.Environment]::GetEnvironmentVariable("Path", [System.EnvironmentVariableTarget]::Machine)
            $usrPath = [System.Environment]::GetEnvironmentVariable("Path", [System.EnvironmentVariableTarget]::User)
            $env:Path = "$sysPath;$usrPath"

            # Re-scan for installed Python
            $postInstallCandidates = @(
                "C:\Python310\python.exe",
                "C:\Python311\python.exe",
                "C:\Python312\python.exe",
                "$env:LOCALAPPDATA\Programs\Python\Python310\python.exe",
                "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
                "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
            )
            $pyCmdAfter = Get-Command python -ErrorAction SilentlyContinue
            if ($pyCmdAfter -and $pyCmdAfter.Source) { $postInstallCandidates = @($pyCmdAfter.Source) + $postInstallCandidates }

            foreach ($postCand in $postInstallCandidates) {
                $tested = Test-PythonExecutableCandidate -CandidatePath $postCand
                if ($tested) {
                    $PythonExe = $tested.Path
                    $pyVerOutput = $tested.Version
                    $parsedVer = $tested.ParsedVersion
                    break
                }
            }
        }
    } else {
        Write-Host "Installation cancelled: Python installation was declined by user." -ForegroundColor Yellow
        exit 1
    }

    if (-not $PythonExe) {
        Write-Error "Python 3.10+ is required. Please download and install Python from https://www.python.org/downloads/ and re-run install.bat."
        exit 1
    }
}

if ($SimulateOldPython) {
    $pyVerOutput = "3.8.10"
    $parsedVer = [version]"3.8.10"
}

# Handle older installed Python (<3.10)
if ($parsedVer -and ($parsedVer -lt [version]"3.10")) {
    Write-Warning "Detected Python version ($pyVerOutput) is below minimum required version (3.10)."
    Write-Host "This utility requires Python 3.10 or higher for async speech features and typing." -ForegroundColor Yellow

    $allowUpgrade = Ask-UserPermission -PromptMessage "Would you like to install/upgrade to Python 3.10+ alongside your existing Python?" -DefaultYes $true
    if ($allowUpgrade) {
        $installedNewPy = Install-PythonFromWeb
        if ($installedNewPy) {
            $sysPath = [System.Environment]::GetEnvironmentVariable("Path", [System.EnvironmentVariableTarget]::Machine)
            $usrPath = [System.Environment]::GetEnvironmentVariable("Path", [System.EnvironmentVariableTarget]::User)
            $env:Path = "$sysPath;$usrPath"

            $postUpgradeCandidates = @(
                "C:\Python310\python.exe",
                "C:\Python311\python.exe",
                "C:\Python312\python.exe",
                "$env:LOCALAPPDATA\Programs\Python\Python310\python.exe",
                "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
                "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
            )
            $pyCmdAfter = Get-Command python -ErrorAction SilentlyContinue
            if ($pyCmdAfter -and $pyCmdAfter.Source) { $postUpgradeCandidates = @($pyCmdAfter.Source) + $postUpgradeCandidates }

            foreach ($cand in $postUpgradeCandidates) {
                $tested = Test-PythonExecutableCandidate -CandidatePath $cand
                if ($tested -and $tested.ParsedVersion -and ($tested.ParsedVersion -ge [version]"3.10")) {
                    $PythonExe = $tested.Path
                    $pyVerOutput = $tested.Version
                    $parsedVer = $tested.ParsedVersion
                    break
                }
            }
        }
    } else {
        Write-Host "Upgrade declined by user: Python 3.10+ upgrade was not authorized. Cannot proceed with older Python $pyVerOutput." -ForegroundColor Yellow
        exit 1
    }
}

Write-Host "[OK] Python interpreter found: $PythonExe (v$pyVerOutput)" -ForegroundColor Green

# Locate pythonw.exe (for quiet background execution without a console window)
$PythonDir = Split-Path -Parent $PythonExe
$PythonWPath = Join-Path $PythonDir "pythonw.exe"

if (-not (Test-Path $PythonWPath)) {
    $altW = Get-Command pythonw -ErrorAction SilentlyContinue
    if ($altW -and (Test-Path $altW.Source)) {
        $PythonWPath = $altW.Source
    } else {
        Write-Warning "pythonw.exe not found; falling back to python.exe."
        $PythonWPath = $PythonExe
    }
}
Write-Host "[OK] Background runner found: $PythonWPath" -ForegroundColor Green

# -----------------------------------------------------------------------------
# 3. Check pip Prerequisite
# -----------------------------------------------------------------------------
Write-Host "`n[*] Checking pip (Python Package Installer)..." -ForegroundColor Cyan
$pipCheckResult = Invoke-ProcessCapture -FilePath $PythonExe -Arguments "-m pip --version" -TimeoutMs 6000
$pipCheck = if ($pipCheckResult.ExitCode -eq 0) { $pipCheckResult.Stdout } else { $null }

if (-not $pipCheck) {
    Write-Warning "pip is not installed in Python environment."
    $installPip = Ask-UserPermission -PromptMessage "Would you like to install pip using ensurepip?" -DefaultYes $true
    if ($installPip) {
        Write-Host "[*] Bootstrapping pip..." -ForegroundColor Yellow
        & "$PythonExe" -m ensurepip --default-pip
        & "$PythonExe" -m pip install --upgrade pip
    } else {
        Write-Host "Installation cancelled: pip installation was declined by user." -ForegroundColor Yellow
        exit 1
    }
} else {
    Write-Host "[OK] pip detected: $pipCheck" -ForegroundColor Green
}

# -----------------------------------------------------------------------------
# 4. Check & Install/Upgrade Required Python Libraries
# -----------------------------------------------------------------------------
Write-Host "`n[*] Checking required Python dependencies..." -ForegroundColor Cyan

$RequiredPackages = @(
    @{ Name = "pywin32"; Module = "win32gui"; Description = "Windows API, Clipboard, System Tray and SAPI5 Speech" }
)

$MissingPackages = @()
$ExistingPackages = @()

foreach ($pkg in $RequiredPackages) {
    $pName = $pkg.Name
    $pDesc = $pkg.Description
    $modName = $pkg.Module
    $checkRun = Invoke-ProcessCapture -FilePath $PythonExe -Arguments "-c `"import importlib.util; exit(0 if importlib.util.find_spec('$modName') else 1)`"" -TimeoutMs 5000
    if ($checkRun.ExitCode -eq 0) {
        Write-Host "[OK] Package '$pName' is already installed ($pDesc)." -ForegroundColor Green
        $ExistingPackages += $pName
    } else {
        Write-Host "[!] Package '$pName' is NOT installed ($pDesc)." -ForegroundColor Yellow
        $MissingPackages += $pName
    }
}

# Ask user permission before installing missing packages
if ($MissingPackages.Count -gt 0) {
    $pkgList = $MissingPackages -join ", "
    Write-Host "`nThe following required packages need to be installed: $pkgList" -ForegroundColor Yellow
    $allowInstall = Ask-UserPermission -PromptMessage "Do you authorize downloading and installing these prerequisites via pip?" -DefaultYes $true
    if (-not $allowInstall) {
        Write-Host "Installation cancelled: Package installation was declined by user." -ForegroundColor Yellow
        exit 1
    }

    foreach ($pkgName in $MissingPackages) {
        Write-Host "[*] Installing '$pkgName' via pip..." -ForegroundColor Yellow
        & "$PythonExe" -m pip install --user $pkgName
        if ($LASTEXITCODE -ne 0) {
            Write-Error "Failed to install package '$pkgName' via pip. Error code: $LASTEXITCODE"
            exit $LASTEXITCODE
        }
    }
    Write-Host "[OK] All missing packages installed successfully." -ForegroundColor Green
}

# Ask user permission before upgrading existing packages (if -UpdateDependencies or requested)
if ($UpdateDependencies -and ($ExistingPackages.Count -gt 0)) {
    $allowUpdate = Ask-UserPermission -PromptMessage "Would you like to check for and apply updates to existing packages ($($ExistingPackages -join ', '))?" -DefaultYes $false
    if ($allowUpdate) {
        foreach ($pkgName in $ExistingPackages) {
            Write-Host "[*] Updating '$pkgName' to latest version..." -ForegroundColor Yellow
            & "$PythonExe" -m pip install --upgrade --user $pkgName
        }
        Write-Host "[OK] Package updates completed." -ForegroundColor Green
    }
}

# Verify full imports
$fullVerificationRun = Invoke-ProcessCapture -FilePath $PythonExe -Arguments "-c `"import win32gui, win32clipboard, win32com.client; print('ALL_OK')`"" -TimeoutMs 6000
if ($fullVerificationRun.ExitCode -ne 0 -or $fullVerificationRun.Stdout -ne "ALL_OK") {
    Write-Error "Dependency verification failed. Please verify pywin32 is properly installed."
    exit 1
}
Write-Host "[OK] Dependencies verified (all required modules imported cleanly)." -ForegroundColor Green

# Legacy online voice: older versions of this app installed 'edge-tts' (Microsoft's online neural
# voices) only for this app. The app is now fully local, so the package is removed on upgrade.
$edgeCheck = Invoke-ProcessCapture -FilePath $PythonExe -Arguments "-c `"import importlib.util; exit(0 if importlib.util.find_spec('edge_tts') else 1)`"" -TimeoutMs 5000
if ($edgeCheck.ExitCode -eq 0) {
    if ($SandboxRoot) {
        Write-Host "[OK] Sandbox mode: legacy online-voice package 'edge-tts' found; it would be removed." -ForegroundColor Green
    } else {
        Write-Host "[*] Removing the legacy online-voice package 'edge-tts' (installed by older versions of this app; no longer used)..." -ForegroundColor Yellow
        $edgeRemove = Invoke-ProcessCapture -FilePath $PythonExe -Arguments "-m pip uninstall -y edge-tts" -TimeoutMs 60000
        if ($edgeRemove.ExitCode -eq 0) {
            Write-Host "[OK] Removed legacy package 'edge-tts'." -ForegroundColor Green
        } else {
            Write-Warning "Could not remove 'edge-tts' ($($edgeRemove.Stderr)). It is not used by the app."
        }
    }
}

# -----------------------------------------------------------------------------
# 5. Check Windows Audio / SAPI 5 Voices
# -----------------------------------------------------------------------------
Write-Host "`n[*] Verifying Windows Speech Synthesis Engine (SAPI5)..." -ForegroundColor Cyan
$sapiRun = Invoke-ProcessCapture -FilePath $PythonExe -Arguments "-c `"import win32com.client, pythoncom; pythoncom.CoInitialize(); v = win32com.client.Dispatch('SAPI.SpVoice'); print(v.GetVoices().Count)`"" -TimeoutMs 6000
$sapiCount = if ($sapiRun.ExitCode -eq 0) { $sapiRun.Stdout } else { $null }
if ($sapiCount -and [int]$sapiCount -gt 0) {
    Write-Host "[OK] Windows SAPI 5 speech engine verified ($sapiCount voices available)." -ForegroundColor Green
} else {
    Write-Warning "Could not detect Windows SAPI 5 voices. Speech audio playback may use fallback."
}

# -----------------------------------------------------------------------------
# 5b. Optional offline components (models). Downloaded ONLY here, ONLY if the user chooses.
#     The app itself never downloads anything and makes no network calls.
# -----------------------------------------------------------------------------
Write-Host "`n[*] Optional offline components..." -ForegroundColor Cyan

if ($SandboxRoot) {
    $ModelsRoot = Join-Path $SandboxRoot "TextToSpeech\models"
} else {
    $ModelsRoot = Join-Path ([System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::LocalApplicationData)) "TextToSpeech\models"
}
$ModelTool = Join-Path $ScriptDir "tools\install_models.py"

# The models folder is created HERE, by PowerShell, before Python writes into it. If Python comes
# from the Microsoft Store it is a packaged app, and Windows redirects any NEW top-level folder it
# creates under %LOCALAPPDATA% into its private package storage
# (%LOCALAPPDATA%\Packages\PythonSoftwareFoundation.Python.*\LocalCache\Local\...). Files written
# inside a folder that already exists are written to the real location.
New-Item -ItemType Directory -Path $ModelsRoot -Force | Out-Null
if (-not $SandboxRoot) {
    # Remove private copies left by earlier installs that hit that redirection; otherwise the
    # Store Python would keep seeing them and skip installing into the real folder.
    $pkgRoot = Join-Path ([System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::LocalApplicationData)) "Packages"
    Get-ChildItem -Path $pkgRoot -Directory -Filter "PythonSoftwareFoundation.Python.*" -ErrorAction SilentlyContinue | ForEach-Object {
        $virt = Join-Path $_.FullName "LocalCache\Local\TextToSpeech"
        if (Test-Path $virt) {
            Remove-Item -Path $virt -Recurse -Force -ErrorAction SilentlyContinue
            Write-Host "[OK] Removed models that an earlier install left in Python's private storage: $virt" -ForegroundColor Green
        }
    }
}
$componentList = @()
$listRun = Invoke-ProcessCapture -FilePath $PythonExe -Arguments "`"$ModelTool`" list --json --root `"$ModelsRoot`"" -TimeoutMs 30000
if ($listRun.ExitCode -eq 0 -and $listRun.Stdout) {
    # Windows PowerShell 5.1 emits a JSON array as ONE pipeline object: enumerate explicitly.
    try { foreach ($c in (ConvertFrom-Json -InputObject $listRun.Stdout)) { $componentList += $c } } catch { $componentList = @() }
}
if ($componentList.Count -eq 0) {
    Write-Warning "Could not read the optional component list ($($listRun.Stderr)). Skipping optional components."
}

$requested = @()
$explicit = -not [string]::IsNullOrWhiteSpace($Components)
if ($explicit) {
    $requested = @($Components.Split(",") | ForEach-Object { $_.Trim() } | Where-Object { $_ -and $_ -ne "none" })
}

$selected = @()
foreach ($comp in $componentList) {
    Write-Host ""
    Write-Host "  $($comp.title)" -ForegroundColor White
    Write-Host "    $($comp.description)" -ForegroundColor Gray
    Write-Host "    Download: $($comp.download_mb) MB   Disk: $($comp.disk_mb) MB   Python packages: $(if (@($comp.packages).Count) { $comp.packages -join ', ' } else { 'none' })" -ForegroundColor Gray
    foreach ($note in $comp.notes) { Write-Host "    $note" -ForegroundColor Yellow }
    Write-Host "    License: $($comp.license_note)" -ForegroundColor Gray
    $missingReq = @()
    foreach ($req in $comp.requires) {
        $reqComp = $componentList | Where-Object { $_.name -eq $req }
        $reqChosen = ($selected | Where-Object { $_.name -eq $req }) -or ($reqComp -and $reqComp.installed)
        if (-not $reqChosen) { $missingReq += $req }
    }
    if ($comp.installed) {
        Write-Host "    [OK] Already installed." -ForegroundColor Green
        if ($explicit -and ($requested -contains $comp.name)) { $selected += $comp }
        continue
    }
    if ($missingReq.Count -gt 0) {
        Write-Host "    [*] Skipped: requires the '$($missingReq -join "', '")' component, which is not installed or chosen." -ForegroundColor DarkGray
        continue
    }
    if ($explicit) {
        if ($requested -contains $comp.name) { $selected += $comp }
        continue
    }
    if ($NonInteractive -or $DeclineAll) {
        Write-Host "    [*] Not installed: optional components are never downloaded without your choice (re-run install.bat, or pass -Components $($comp.name))." -ForegroundColor DarkGray
        continue
    }
    $ok = Ask-UserPermission -PromptMessage "    Install '$($comp.name)' now (downloads $($comp.download_mb) MB once, from pinned and checksummed sources)?" -DefaultYes ([bool]$comp.default)
    if ($ok) { $selected += $comp }
}
foreach ($name in $requested) {
    if (-not ($componentList | Where-Object { $_.name -eq $name })) {
        Write-Warning "Unknown optional component '$name' (ignored)."
    }
}

foreach ($comp in $selected) {
    Write-Host "`n[*] Installing optional component '$($comp.name)'..." -ForegroundColor Yellow
    $pkgOk = $true
    foreach ($pkgSpec in $comp.packages) {
        & "$PythonExe" -m pip install --user --disable-pip-version-check $pkgSpec
        if ($LASTEXITCODE -ne 0) { $pkgOk = $false; Write-Warning "pip could not install '$pkgSpec'." }
    }
    if (-not $pkgOk) {
        Write-Warning "Skipping '$($comp.name)': its Python packages could not be installed. The app will say so when the feature is used."
        continue
    }
    & "$PythonExe" "$ModelTool" install --components $comp.name --root "$ModelsRoot"
    $installExit = $LASTEXITCODE
    # Verify from PowerShell (never redirected) that the models really are in $ModelsRoot.
    $notThere = @($comp.model_dirs | Where-Object { -not (Test-Path (Join-Path $ModelsRoot "$_\installed.json")) })
    if ($installExit -eq 0 -and $notThere.Count -eq 0) {
        Write-Host "[OK] Optional component '$($comp.name)' installed in $ModelsRoot" -ForegroundColor Green
    } elseif ($installExit -eq 0) {
        Write-Warning "Optional component '$($comp.name)' was reported installed, but these models are not in $ModelsRoot : $($notThere -join ', '). The app would not find them; please report this."
    } else {
        Write-Warning "Optional component '$($comp.name)' could not be installed. The app keeps working without it (Hebrew falls back to the Windows voice Asaf; Ctrl+Alt+T says 'Translation is not installed')."
    }
}
if ($selected.Count -eq 0) {
    Write-Host "[OK] No optional components selected." -ForegroundColor Green
}

# -----------------------------------------------------------------------------
# 6. Deploy to Standard Windows Application Directory & Configure Auto-Start
# -----------------------------------------------------------------------------
Write-Host "`n[*] Configuring Standard Windows Installation Path & Auto-Start..." -ForegroundColor Cyan

# Standard Windows user application path (%LOCALAPPDATA%\ReadAloudTTS)
$StandardAppDir = Join-Path ([System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::LocalApplicationData)) "ReadAloudTTS"
if ($SandboxRoot) { $StandardAppDir = Join-Path $SandboxRoot "ReadAloudTTS" }

if (-not $InstallInPlace -and ($ScriptDir.TrimEnd('\') -ne $StandardAppDir.TrimEnd('\'))) {
    Write-Host "[*] Deploying tool to standard Windows location: $StandardAppDir" -ForegroundColor Yellow
    if (-not (Test-Path $StandardAppDir)) {
        New-Item -ItemType Directory -Path $StandardAppDir -Force | Out-Null
    }

    # Replace the deployed source tree so files removed in this version do not linger
    $deployedSrc = Join-Path $StandardAppDir "src"
    if (Test-Path $deployedSrc) { Remove-Item -Path $deployedSrc -Recurse -Force -ErrorAction SilentlyContinue }

    # Copy files and src folder to standard destination
    $ItemsToDeploy = @("main.pyw", "stop.ps1", "stop.bat", "start.bat", "uninstall.ps1", "uninstall.bat", "LICENSE", "src")
    foreach ($item in $ItemsToDeploy) {
        $srcPath = Join-Path $ScriptDir $item
        if (Test-Path $srcPath) {
            Copy-Item -Path $srcPath -Destination $StandardAppDir -Recurse -Force
        }
    }

    $TargetWorkingDir = $StandardAppDir
    $TargetScriptPath = Join-Path $StandardAppDir "main.pyw"
    Write-Host "[OK] Deployed to standard application directory: $StandardAppDir" -ForegroundColor Green
} else {
    $TargetWorkingDir = $ScriptDir
    $TargetScriptPath = $MainScriptPath
    Write-Host "[OK] Using installation directory: $TargetWorkingDir" -ForegroundColor Green
}

$StartupFolder = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::Startup)
if ($SandboxRoot) {
    $StartupFolder = Join-Path $SandboxRoot "Startup"
    New-Item -ItemType Directory -Path $StartupFolder -Force | Out-Null
}
$ShortcutPath = Join-Path $StartupFolder "ReadAloudTTS.lnk"

$WScriptShell = New-Object -ComObject WScript.Shell
$Shortcut = $WScriptShell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = $PythonWPath
$Shortcut.Arguments = "`"$TargetScriptPath`""
$Shortcut.WorkingDirectory = $TargetWorkingDir
$Shortcut.Description = 'Read Aloud Selected Text Background Utility (Ctrl+Alt+R read, Ctrl+Alt+T translate, Toggle: Ctrl+Alt+\)'
$Shortcut.Save()

Write-Host "[OK] Startup shortcut created: $ShortcutPath" -ForegroundColor Green
Write-Host "     Target: $PythonWPath `"$TargetScriptPath`"" -ForegroundColor Gray

# Exactly ONE autostart entry: the Startup-folder shortcut above. Older versions also added an
# HKCU Run key, so every logon started the app twice (the second copy exited with "Another
# instance ... is already running"). Remove that legacy duplicate.
if ($SandboxRoot) {
    Write-Host "[OK] Sandbox mode: registry autostart key not modified." -ForegroundColor Green
} else {
    try {
        $RunKeyPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
        if (Get-ItemProperty -Path $RunKeyPath -Name "ReadAloudTTS" -ErrorAction SilentlyContinue) {
            Remove-ItemProperty -Path $RunKeyPath -Name "ReadAloudTTS" -Force -ErrorAction Stop
            Write-Host "[OK] Removed the duplicate legacy autostart entry (HKCU Run 'ReadAloudTTS'); the Startup shortcut is the only one." -ForegroundColor Green
        }
    } catch {
        Write-Warning "Could not remove the legacy HKCU Run entry: $_"
    }
}

# -----------------------------------------------------------------------------
# 7. Stop Previous Instance & Launch Background Service
# -----------------------------------------------------------------------------
Write-Host "`n[*] Managing running instances..." -ForegroundColor Cyan

$stopScript = Join-Path $TargetWorkingDir "stop.ps1"
if ($SandboxRoot) {
    Write-Host "[OK] Sandbox mode: running instances are left alone." -ForegroundColor Green
} elseif (Test-Path $stopScript) {
    & powershell -NoProfile -ExecutionPolicy Bypass -File $stopScript
} elseif (Test-Path (Join-Path $ScriptDir "stop.ps1")) {
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $ScriptDir "stop.ps1")
}

if (-not $TestOnly -and -not $SandboxRoot) {
    Write-Host "[*] Launching Read Aloud utility in background..." -ForegroundColor Yellow
    Start-Process -FilePath $PythonWPath -ArgumentList "`"$TargetScriptPath`"" -WorkingDirectory $TargetWorkingDir
    Start-Sleep -Seconds 1
    Write-Host "[OK] Read Aloud utility is now active and running in the background!" -ForegroundColor Green
} else {
    Write-Host "[OK] Test-only mode complete. Shortcut and prerequisites verified." -ForegroundColor Cyan
}

Write-Host "`n=========================================" -ForegroundColor Cyan
Write-Host "Installation Complete! Press Ctrl+Alt+R on highlighted text." -ForegroundColor Green
Write-Host "Press Ctrl+Alt+T to translate it into your keyboard language and hear it." -ForegroundColor Green
Write-Host "Press Ctrl+Alt+\ to toggle shortcut passthrough mode." -ForegroundColor Green
Write-Host "=========================================" -ForegroundColor Cyan
