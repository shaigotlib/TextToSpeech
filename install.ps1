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
.PARAMETER PythonExe
    Use this Python interpreter instead of searching for one.
.PARAMETER Repair
    Re-check every installed model file against its sha256 and reinstall anything broken.
.PARAMETER NoLaunch
    Install everything but do not start the app at the end.

Everything the installer creates or adds (folders, shortcut, models, pip packages that were not
already present, the Visual C++ runtime if it had to install it) is recorded in
%LOCALAPPDATA%\TextToSpeech\install-state.json, so uninstall.ps1 can remove exactly that.
Python itself is never removed by the uninstaller.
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
    [string]$SandboxRoot = "",
    [string]$PythonExe = "",
    [switch]$Repair,
    [switch]$NoLaunch
)

$ErrorActionPreference = "Stop"

# Unicode-safe console and child processes (user names and paths may contain spaces, Hebrew or
# other non-ASCII characters), and leave no __pycache__ / pip cache behind on this computer.
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PIP_DISABLE_PIP_VERSION_CHECK = "1"
$ExplicitPythonExe = $PythonExe

# Python that the installer installs on a computer without one: python.org 3.12.10 (x64),
# per-user (no administrator rights needed), verified by sha256 AND its Authenticode signature.
$PythonInstallerVersion = "3.12.10"
$PythonInstallerUrl = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe"
$PythonInstallerSha256 = "67b5635e80ea51072b87941312d00ec8927c4db9ba18938f7ad2d27b328b95fb"
$PythonInstalledByInstaller = $false

# -----------------------------------------------------------------------------
# Windows version and CPU architecture
# -----------------------------------------------------------------------------
$OsBuild = [System.Environment]::OSVersion.Version.Build
$OsArch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
$IsWindows11 = $OsBuild -ge 22000
Write-Host "[*] Windows build $OsBuild ($(if ($IsWindows11) { 'Windows 11' } else { 'Windows 10' })), CPU $OsArch" -ForegroundColor Gray
if ($OsArch -eq "ARM64") {
    if ($IsWindows11) {
        Write-Host "[*] ARM64: the x64 build of Python is used (Windows 11 runs it through x64 emulation, so every optional component works, a little slower)." -ForegroundColor Yellow
    } else {
        Write-Warning "Windows 10 on ARM64 cannot run x64 Python. Only an existing ARM64 Python can be used; the optional speech/translation components may not be available for it."
    }
}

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

function New-UnicodeShortcut {
    param([string]$Path, [string]$Target, [string]$Arguments, [string]$WorkingDirectory, [string]$Description)
    if (-not ("ReadAloud.ShellLinkWriter" -as [type])) {
        Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Text;
namespace ReadAloud {
    [ComImport, Guid("00021401-0000-0000-C000-000000000046")] class CShellLink {}
    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("000214F9-0000-0000-C000-000000000046")]
    interface IShellLinkW {
        void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszFile, int cch, IntPtr pfd, int fFlags);
        void GetIDList(out IntPtr ppidl);
        void SetIDList(IntPtr pidl);
        void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszName, int cch);
        void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string pszName);
        void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszDir, int cch);
        void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string pszDir);
        void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszArgs, int cch);
        void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string pszArgs);
        void GetHotkey(out short pwHotkey);
        void SetHotkey(short wHotkey);
        void GetShowCmd(out int piShowCmd);
        void SetShowCmd(int iShowCmd);
        void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszIconPath, int cch, out int piIcon);
        void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string pszIconPath, int iIcon);
        void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string pszPathRel, int dwReserved);
        void Resolve(IntPtr hwnd, int fFlags);
        void SetPath([MarshalAs(UnmanagedType.LPWStr)] string pszFile);
    }
    public static class ShellLinkWriter {
        public static void Save(string path, string target, string args, string workDir, string description) {
            var link = (IShellLinkW)new CShellLink();
            link.SetPath(target);
            link.SetArguments(args);
            link.SetWorkingDirectory(workDir);
            link.SetDescription(description);
            ((System.Runtime.InteropServices.ComTypes.IPersistFile)link).Save(path, true);
        }
        public static string ReadTarget(string path) {
            var link = (IShellLinkW)new CShellLink();
            ((System.Runtime.InteropServices.ComTypes.IPersistFile)link).Load(path, 0);
            var sb = new StringBuilder(1024);
            link.GetPath(sb, sb.Capacity, IntPtr.Zero, 0);
            var a = new StringBuilder(2048);
            link.GetArguments(a, a.Capacity);
            return sb.ToString() + "|" + a.ToString();
        }
    }
}
"@
    }
    [ReadAloud.ShellLinkWriter]::Save($Path, $Target, $Arguments, $WorkingDirectory, $Description)
}

function Test-FileSignedBy {
    param([string]$Path, [string]$Publisher)
    try {
        $sig = Get-AuthenticodeSignature -FilePath $Path
        return ($sig.Status -eq "Valid" -and $sig.SignerCertificate.Subject -like "*O=$Publisher*")
    } catch { return $false }
}

function Install-PythonFromWeb {
    if ($SkipActualWebInstall) {
        Write-Host "[OK] Simulated web installer execution (SkipActualWebInstall)." -ForegroundColor Green
        return $true
    }
    if ($OsArch -eq "ARM64" -and -not $IsWindows11) {
        Write-Warning "Windows 10 on ARM64 cannot run the x64 Python build. Install an ARM64 Python 3.10+ from python.org yourself, then run the installer again."
        return $false
    }

    # 1. python.org installer, pinned by sha256 and checked for the PSF signature. Per-user
    #    install: no administrator rights, no system-wide changes.
    $dlDir = Join-Path $env:TEMP ("ReadAloudTTS-python-" + [guid]::NewGuid().ToString("N"))
    $installerPath = Join-Path $dlDir "python-$PythonInstallerVersion-amd64.exe"
    try {
        New-Item -ItemType Directory -Path $dlDir -Force | Out-Null
        Write-Host "[*] Downloading Python $PythonInstallerVersion (64-bit, about 27 MB) from python.org..." -ForegroundColor Yellow
        [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12
        (New-Object System.Net.WebClient).DownloadFile($PythonInstallerUrl, $installerPath)
        $hash = (Get-FileHash -Algorithm SHA256 -Path $installerPath).Hash.ToLower()
        if ($hash -ne $PythonInstallerSha256) {
            throw "the downloaded Python installer does not match its pinned checksum (got $hash)"
        }
        if (-not (Test-FileSignedBy -Path $installerPath -Publisher "Python Software Foundation")) {
            throw "the downloaded Python installer is not signed by the Python Software Foundation"
        }
        Write-Host "[OK] Python installer verified (sha256 and Python Software Foundation signature)." -ForegroundColor Green
        Write-Host "[*] Installing Python $PythonInstallerVersion for this user only (no administrator rights needed)..." -ForegroundColor Yellow
        $args = "/quiet InstallAllUsers=0 InstallLauncherAllUsers=0 Include_launcher=1 PrependPath=1 Include_pip=1 Include_test=0 Shortcuts=0"
        $proc = Start-Process -FilePath $installerPath -ArgumentList $args -Wait -PassThru
        if ($proc.ExitCode -eq 0) {
            Write-Host "[OK] Python $PythonInstallerVersion installed for this user." -ForegroundColor Green
            $script:PythonInstalledByInstaller = $true
            return $true
        }
        Write-Warning "The Python installer exited with code $($proc.ExitCode)."
    } catch {
        Write-Warning "Could not install Python from python.org: $($_.Exception.Message)"
        if ($_.Exception.Message -match "remote name|connect|resolved|timed out|Unable to connect") {
            Write-Warning "There seems to be no internet connection. Connect to the internet and run install.bat again."
        }
    } finally {
        Remove-Item -Path $dlDir -Recurse -Force -ErrorAction SilentlyContinue
    }

    # 2. Fallback: Windows Package Manager, per-user scope.
    $wingetCmd = Get-Command winget -ErrorAction SilentlyContinue
    if ($wingetCmd) {
        Write-Host "[*] Trying Windows Package Manager (winget, per-user)..." -ForegroundColor Yellow
        & winget install -e --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements
        if ($LASTEXITCODE -eq 0) {
            Write-Host "[OK] Python 3.12 installed via winget." -ForegroundColor Green
            $script:PythonInstalledByInstaller = $true
            return $true
        }
    }
    return $false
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
    if ($ExplicitPythonExe) { $candidates += $ExplicitPythonExe }  # -PythonExe wins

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
    $allowInstallPy = Ask-UserPermission -PromptMessage "Would you like to install Python 3.12 now (python.org, for this user only)?" -DefaultYes $true
    if ($allowInstallPy) {
        $installSuccess = Install-PythonFromWeb
        if ($installSuccess) {
            # Refresh PATH
            $sysPath = [System.Environment]::GetEnvironmentVariable("Path", [System.EnvironmentVariableTarget]::Machine)
            $usrPath = [System.Environment]::GetEnvironmentVariable("Path", [System.EnvironmentVariableTarget]::User)
            $env:Path = "$sysPath;$usrPath"

            # Re-scan for installed Python
            $postInstallCandidates = @(
                "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
                "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
                "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
                "$env:LOCALAPPDATA\Programs\Python\Python310\python.exe",
                "C:\Python312\python.exe",
                "C:\Python311\python.exe",
                "C:\Python310\python.exe"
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
                "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
                "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
                "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
                "$env:LOCALAPPDATA\Programs\Python\Python310\python.exe",
                "C:\Python312\python.exe",
                "C:\Python311\python.exe",
                "C:\Python310\python.exe"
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
        & "$PythonExe" -m pip install --upgrade --no-warn-script-location pip
    } else {
        Write-Host "Installation cancelled: pip installation was declined by user." -ForegroundColor Yellow
        exit 1
    }
} else {
    Write-Host "[OK] pip detected: $pipCheck" -ForegroundColor Green
}

# -----------------------------------------------------------------------------
# Install state: everything this installer creates or adds is recorded here so that
# uninstall.ps1 removes exactly that (never Python, never pip packages that were already there).
# -----------------------------------------------------------------------------
$LocalAppData = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::LocalApplicationData)
$DataRoot = if ($SandboxRoot) { Join-Path $SandboxRoot "TextToSpeech" } else { Join-Path $LocalAppData "TextToSpeech" }
$StatePath = Join-Path $DataRoot "install-state.json"
$NeverRemovePackages = @("pip", "setuptools", "wheel")  # part of Python itself

$venvCheck = Invoke-ProcessCapture -FilePath $PythonExe -Arguments "-c `"import sys; print(int(sys.prefix != sys.base_prefix))`"" -TimeoutMs 6000
$PythonIsVenv = ($venvCheck.Stdout -eq "1")

function Get-PipPackageNames {
    $run = Invoke-ProcessCapture -FilePath $PythonExe -Arguments "-m pip list --format=json --disable-pip-version-check" -TimeoutMs 60000
    $names = @()
    if ($run.ExitCode -eq 0 -and $run.Stdout) {
        try { foreach ($p in (ConvertFrom-Json -InputObject $run.Stdout)) { $names += ($p.name.ToLower() -replace "_", "-") } } catch {}
    }
    return ,$names
}

# Packages THIS installer's own pip commands installed (pip's "Successfully installed ..." line).
# Only these are recorded for the uninstaller: a before/after diff of the whole environment would
# also catch packages that something else (another program, a test run) installed meanwhile.
$script:PipInstalledByUs = @()

function Get-PipInstalledNames([string[]]$Lines) {
    $names = @()
    foreach ($line in $Lines) {
        if ("$line" -match '^\s*Successfully installed (.+)$') {
            foreach ($tok in ($Matches[1] -split '\s+')) {
                if (-not $tok) { continue }
                $n = if ($tok -match '^(.+?)-(\d[^-]*)$') { $Matches[1] } else { $tok }
                $names += (($n -replace '[-_.]+', '-').ToLower())
            }
        }
    }
    return $names
}

function Install-PipPackage([string[]]$Specs) {
    # No pip cache (nothing left behind), --user unless Python is a virtual environment.
    # Suppress script-location PATH warnings because the app imports Python modules directly.
    $pipArgs = @("-m", "pip", "install", "--no-cache-dir", "--disable-pip-version-check", "--no-warn-script-location")
    if (-not $PythonIsVenv) { $pipArgs += "--user" }
    $lines = @(& "$PythonExe" @pipArgs @Specs)  # stdout only (stderr goes to the console as before)
    $ok = ($LASTEXITCODE -eq 0)
    $lines | Out-Host  # keep pip's output out of the return value
    $script:PipInstalledByUs = @($script:PipInstalledByUs) + @(Get-PipInstalledNames $lines)
    return $ok
}

function Read-InstallState {
    if (Test-Path $StatePath) {
        try { return (Get-Content -Path $StatePath -Raw -Encoding UTF8 | ConvertFrom-Json) } catch {
            Write-Warning "Could not read $StatePath ($_); starting a new install record."
        }
    }
    return $null
}

$PreviousState = Read-InstallState
$PipBefore = Get-PipPackageNames
if ($PreviousState -and $PreviousState.pip_packages_preexisting) {
    $PipPreexisting = @($PreviousState.pip_packages_preexisting)  # recorded at the first install
} else {
    $PipPreexisting = $PipBefore
}
$PipAddedPrevious = if ($PreviousState -and $PreviousState.pip_packages_added) { @($PreviousState.pip_packages_added) } else { @() }
# An older install without install-state.json: our earlier tools kept their own record of the
# packages they added in ReadAloudTTS-backup-*\pip_packages_added.txt. Import those that are still
# installed and that nothing else needs, so the uninstaller can remove them.
if (-not $PreviousState) {
    $legacyRoot = if ($SandboxRoot) { $SandboxRoot } else { $LocalAppData }
    $recordTool = Join-Path $ScriptDir "tools\pip_records.py"
    if ((Test-Path $recordTool) -and (Get-ChildItem -Path $legacyRoot -Filter "ReadAloudTTS-backup-*" -Directory -ErrorAction SilentlyContinue)) {
        $legacy = Invoke-ProcessCapture -FilePath $PythonExe -Arguments "`"$recordTool`" legacy `"$legacyRoot`"" -TimeoutMs 60000
        $legacyNames = @(if ($legacy.ExitCode -eq 0 -and $legacy.Stdout) { $legacy.Stdout -split "`r?`n" | Where-Object { $_ } })
        if ($legacyNames.Count -gt 0) {
            Write-Host "[OK] Earlier install record found: $($legacyNames.Count) pip package(s) added by this app before ($($legacyNames -join ', '))." -ForegroundColor Green
            $PipAddedPrevious = @($PipAddedPrevious) + $legacyNames
            $PipPreexisting = @($PipPreexisting | Where-Object { $legacyNames -notcontains $_ })
        }
    }
}
$CreatedPaths = [ordered]@{}
if ($PreviousState -and $PreviousState.created_paths) {
    foreach ($p in $PreviousState.created_paths.PSObject.Properties) { $CreatedPaths[$p.Name] = $p.Value }
}
function Add-CreatedPath([string]$Path, [string]$Kind, [string]$Why) {
    if (-not $CreatedPaths.Contains($Path)) { $CreatedPaths[$Path] = [ordered]@{ kind = $Kind; why = $Why } }
}

function Save-InstallState([string[]]$InstalledComponents, [object[]]$ComponentDirs) {
    $pipAfter = Get-PipPackageNames
    # Previously recorded + what our own pip commands installed now, if still installed.
    $added = @($PipAddedPrevious) + @($script:PipInstalledByUs)
    $added = @($added | Where-Object { $_ -and ($pipAfter -contains $_) -and ($PipPreexisting -notcontains $_) -and ($NeverRemovePackages -notcontains $_) } | Sort-Object -Unique)
    $prevPython = if ($PreviousState -and $PreviousState.python) { $PreviousState.python } else { $null }
    $state = [ordered]@{
        schema = 1
        product = "ReadAloudTTS"
        first_installed = if ($PreviousState -and $PreviousState.first_installed) { $PreviousState.first_installed } else { (Get-Date).ToString("s") }
        last_installed = (Get-Date).ToString("s")
        sandbox = [bool]$SandboxRoot
        python = [ordered]@{
            exe = $PythonExe
            version = $pyVerOutput
            installed_by_installer = ([bool]$PythonInstalledByInstaller -or ($prevPython -and [bool]$prevPython.installed_by_installer))
            note = "Python is never removed by the uninstaller."
        }
        # Only a folder the installer deployed is ever removed (never an -InstallInPlace checkout).
        app_dir = if ($TargetWorkingDir -and $CreatedPaths.Contains($TargetWorkingDir)) { $TargetWorkingDir } else { $null }
        in_place_dir = if ($TargetWorkingDir -and -not $CreatedPaths.Contains($TargetWorkingDir)) { $TargetWorkingDir } else { $null }
        data_root = $DataRoot
        models_root = $ModelsRoot
        startup_shortcut = $ShortcutPath
        legacy_run_value = "HKCU\Software\Microsoft\Windows\CurrentVersion\Run\ReadAloudTTS"
        created_paths = $CreatedPaths
        components = @(@($InstalledComponents) + @(if ($PreviousState) { $PreviousState.components }) | Where-Object { $_ } | Sort-Object -Unique)
        component_dirs = @(@($ComponentDirs) + @(if ($PreviousState) { $PreviousState.component_dirs }) | Where-Object { $_ } | Sort-Object -Unique)
        pip_packages_preexisting = @($PipPreexisting | Sort-Object -Unique)
        pip_packages_added = $added
        vc_runtime = $VcRuntimeState
    }
    New-Item -ItemType Directory -Path $DataRoot -Force | Out-Null
    $tmp = "$StatePath.tmp"
    $state | ConvertTo-Json -Depth 6 | Set-Content -Path $tmp -Encoding UTF8
    Move-Item -Path $tmp -Destination $StatePath -Force
    Write-Host "[OK] Install record saved: $StatePath ($($added.Count) pip package(s) added by this app: $($added -join ', '))" -ForegroundColor Green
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
        if (-not (Install-PipPackage $pkgName)) {
            Write-Error "Failed to install package '$pkgName' via pip. Check the internet connection and run install.bat again."
            exit 1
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
            Install-PipPackage @("--upgrade", $pkgName) | Out-Null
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
Add-CreatedPath $DataRoot "dir" "app data: models, settings, install record"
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
# Visual C++ runtime (msvcp140 / vcruntime140_1): onnxruntime and ctranslate2 need it, and a
# clean Windows install may not have it.
$VcRuntimeState = if ($PreviousState -and $PreviousState.vc_runtime) { $PreviousState.vc_runtime } else { [ordered]@{ installed_by_installer = $false } }
function Test-VCRuntime {
    $sys = Join-Path $env:SystemRoot "System32"
    return ((Test-Path (Join-Path $sys "msvcp140.dll")) -and (Test-Path (Join-Path $sys "vcruntime140_1.dll")))
}
$script:VcChecked = $false
function Ensure-VCRuntime {
    if ($script:VcChecked) { return $true }
    $script:VcChecked = $true
    if (Test-VCRuntime) {
        Write-Host "[OK] Microsoft Visual C++ runtime is present." -ForegroundColor Green
        return $true
    }
    if ($SandboxRoot) {
        Write-Host "[OK] Sandbox mode: the Visual C++ runtime is missing; it would be installed." -ForegroundColor Green
        return $true
    }
    Write-Warning "The Microsoft Visual C++ runtime (2015-2022, x64) is not installed. The speech and translation libraries need it."
    $ok = Ask-UserPermission -PromptMessage "Install it now from Microsoft (about 25 MB; Windows will ask for administrator approval)?" -DefaultYes $true
    if (-not $ok) {
        Write-Warning "Without it the natural Hebrew voice and translation cannot load (the app falls back to Asaf and says 'Translation is not installed')."
        return $false
    }
    $dlDir = Join-Path $env:TEMP ("ReadAloudTTS-vcredist-" + [guid]::NewGuid().ToString("N"))
    try {
        New-Item -ItemType Directory -Path $dlDir -Force | Out-Null
        $exe = Join-Path $dlDir "vc_redist.x64.exe"
        [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12
        (New-Object System.Net.WebClient).DownloadFile("https://aka.ms/vs/17/release/vc_redist.x64.exe", $exe)
        if (-not (Test-FileSignedBy -Path $exe -Publisher "Microsoft Corporation")) { throw "the download is not signed by Microsoft" }
        $proc = Start-Process -FilePath $exe -ArgumentList "/install /quiet /norestart" -Verb RunAs -Wait -PassThru
        if (@(0, 1638, 3010) -contains $proc.ExitCode -and (Test-VCRuntime)) {
            $ver = (Get-ItemProperty "HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\X64" -ErrorAction SilentlyContinue).Version
            $script:VcRuntimeState = [ordered]@{ installed_by_installer = $true; version = $ver; installed_at = (Get-Date).ToString("s") }
            Write-Host "[OK] Microsoft Visual C++ runtime installed ($ver)." -ForegroundColor Green
            return $true
        }
        Write-Warning "The Visual C++ runtime installer exited with code $($proc.ExitCode)."
    } catch {
        Write-Warning "Could not install the Visual C++ runtime: $($_.Exception.Message)"
    } finally {
        Remove-Item -Path $dlDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    return $false
}

$drive = [System.IO.Path]::GetPathRoot([System.IO.Path]::GetFullPath($ModelsRoot))
$FreeMB = [math]::Round(([System.IO.DriveInfo]::new($drive)).AvailableFreeSpace / 1MB)
Write-Host "    Free space on $drive : $FreeMB MB" -ForegroundColor Gray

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
    if ($comp.ram_mb) { Write-Host "    Memory while in use: about $([math]::Round($comp.ram_mb / 1000)) GB" -ForegroundColor Gray }
    if ($comp.speed_note) { Write-Host "    Speed: $($comp.speed_note)" -ForegroundColor Gray }
    foreach ($note in $comp.notes) { Write-Host "    $note" -ForegroundColor Yellow }
    if ($comp.PSObject.Properties['eligible'] -and -not $comp.eligible) {
        Write-Host "    [*] Not offered: $($comp.eligibility_note)." -ForegroundColor DarkGray
        continue
    }
    Write-Host "    License: $($comp.license_note)" -ForegroundColor Gray
    $missingReq = @()
    foreach ($req in $comp.requires) {
        $reqComp = $componentList | Where-Object { $_.name -eq $req }
        $reqChosen = ($selected | Where-Object { $_.name -eq $req }) -or ($reqComp -and $reqComp.installed)
        if (-not $reqChosen) { $missingReq += $req }
    }
    if ($comp.installed) {
        Write-Host "    [OK] Already installed." -ForegroundColor Green
        if ($Repair -or ($explicit -and ($requested -contains $comp.name))) { $selected += $comp }
        continue
    }
    $neededMB = [int]$comp.download_mb + [int]$comp.disk_mb + 200
    if ($neededMB -gt $FreeMB) {
        Write-Warning "    Not enough free disk space for '$($comp.name)': needs about $neededMB MB (download + installed + margin), $FreeMB MB free. Free up space and run install.bat again."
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
    $question = if ($comp.question) { "    $($comp.question)" } else { "    Install '$($comp.name)' now (downloads $($comp.download_mb) MB once, from pinned and checksummed sources)?" }
    $ok = Ask-UserPermission -PromptMessage $question -DefaultYes ([bool]$comp.default)
    if ($ok) { $selected += $comp }
}
foreach ($name in $requested) {
    if (-not ($componentList | Where-Object { $_.name -eq $name })) {
        Write-Warning "Unknown optional component '$name' (ignored)."
    }
}

# Test hook (sandbox runs only): one extra local wheel, so the tests can check how packages
# added by the installer are recorded and later removed.
if ($SandboxRoot -and $env:READALOUD_TEST_EXTRA_WHEEL) {
    Install-PipPackage $env:READALOUD_TEST_EXTRA_WHEEL | Out-Null
}
# ...and one installed by "someone else" at the same time (not through Install-PipPackage): it
# must NOT be recorded as added by this app.
if ($SandboxRoot -and $env:READALOUD_TEST_FOREIGN_WHEEL) {
    & "$PythonExe" -m pip install -q --no-index --no-deps --disable-pip-version-check $env:READALOUD_TEST_FOREIGN_WHEEL | Out-Host
}

$ComponentFallbackNotes = @{
    "hebrew-voice"         = "Hebrew falls back to the Windows voice Asaf."
    "translation"          = "Ctrl+Alt+T will say 'Translation is not installed'."
    "translation-gemma"    = "English -> Hebrew translation keeps using Opus-MT."
    "image-labels"         = "Image OCR label reading will be unavailable."
    "diagram-reading"      = "Local diagram descriptions will be unavailable."
    "diagram-reading-cuda" = "Diagram reading will run on the processor (CPU) instead."
    "voice-commands"       = "Ctrl+Alt+L will say 'Voice commands are not installed'."
}
$failedComponents = @()

foreach ($comp in $selected) {
    $failedReq = @($comp.requires | Where-Object { $failedComponents -contains $_ })
    if ($failedReq.Count -gt 0) {
        Write-Host "`n[*] Skipping optional component '$($comp.name)': required component '$($failedReq -join "', '")' failed to install above. Run install.bat again to retry (downloads resume)." -ForegroundColor Yellow
        $failedComponents += $comp.name
        continue
    }
    Write-Host "`n[*] Installing optional component '$($comp.name)'..." -ForegroundColor Yellow
    if (@($comp.packages).Count -gt 0) { Ensure-VCRuntime | Out-Null }
    $pkgOk = $true
    foreach ($pkgSpec in $comp.packages) {
        if (-not (Install-PipPackage $pkgSpec)) { $pkgOk = $false; Write-Warning "pip could not install '$pkgSpec' (no internet, or no build of it for this Python/CPU)." }
    }
    if (-not $pkgOk) {
        Write-Warning "Skipping '$($comp.name)': its Python packages could not be installed. The app will say so when the feature is used."
        $failedComponents += $comp.name
        continue
    }
    $toolArgs = @("$ModelTool", "install", "--components", $comp.name, "--root", "$ModelsRoot")
    if ($Repair) { $toolArgs += "--repair" }
    & "$PythonExe" @toolArgs
    $installExit = $LASTEXITCODE
    # Verify from PowerShell (never redirected) that the models really are in $ModelsRoot.
    $notThere = @($comp.model_dirs | Where-Object { -not (Test-Path (Join-Path $ModelsRoot "$_\installed.json")) })
    if ($installExit -eq 0 -and $notThere.Count -eq 0) {
        Write-Host "[OK] Optional component '$($comp.name)' installed in $ModelsRoot" -ForegroundColor Green
    } elseif ($installExit -eq 0) {
        Write-Warning "Optional component '$($comp.name)' was reported installed, but these models are not in $ModelsRoot : $($notThere -join ', '). The app would not find them; please report this."
        $failedComponents += $comp.name
    } else {
        $fallbackNote = if ($ComponentFallbackNotes.ContainsKey($comp.name)) { " $($ComponentFallbackNotes[$comp.name])" } else { "" }
        Write-Warning "Optional component '$($comp.name)' could not be installed. The app keeps working without it.$fallbackNote"
        $failedComponents += $comp.name
    }
}
if ($selected.Count -eq 0) {
    Write-Host "[OK] No optional components selected." -ForegroundColor Green
}

# Save the record now as well, so packages and models added so far are known to the uninstaller
# even if a later step fails.
Save-InstallState -InstalledComponents @() -ComponentDirs @()

# -----------------------------------------------------------------------------
# 6. Deploy to Standard Windows Application Directory & Configure Auto-Start
# -----------------------------------------------------------------------------
Write-Host "`n[*] Configuring Standard Windows Installation Path & Auto-Start..." -ForegroundColor Cyan

# Standard Windows user application path (%LOCALAPPDATA%\ReadAloudTTS)
$StandardAppDir = Join-Path ([System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::LocalApplicationData)) "ReadAloudTTS"
if ($SandboxRoot) { $StandardAppDir = Join-Path $SandboxRoot "ReadAloudTTS" }

if (-not $InstallInPlace -and ($ScriptDir.TrimEnd('\') -ne $StandardAppDir.TrimEnd('\'))) {
    Write-Host "[*] Deploying tool to standard Windows location: $StandardAppDir" -ForegroundColor Yellow
    Add-CreatedPath $StandardAppDir "dir" "application files and log"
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

# Created through the Unicode shell API (IShellLinkW): WScript.Shell's shortcut object fails, or
# mangles the paths, when the user name / paths contain characters outside the ANSI code page
# (for example a Hebrew Windows user name).
New-UnicodeShortcut -Path $ShortcutPath -Target $PythonWPath -Arguments "`"$TargetScriptPath`"" `
    -WorkingDirectory $TargetWorkingDir `
    -Description 'Read Aloud Selected Text Background Utility (Ctrl+Alt+R read, Ctrl+Alt+T translate, Toggle: Ctrl+Alt+\)'

Add-CreatedPath $ShortcutPath "file" "Startup-folder autostart shortcut"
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

# Record what is installed now (any registered component, including ones added later to
# src/models_manifest.json, is listed with its model folders so the uninstaller removes it).
$installedComponents = @()
$componentDirs = @()
$listAfter = Invoke-ProcessCapture -FilePath $PythonExe -Arguments "`"$ModelTool`" list --json --root `"$ModelsRoot`"" -TimeoutMs 30000
if ($listAfter.ExitCode -eq 0 -and $listAfter.Stdout) {
    try {
        foreach ($c in (ConvertFrom-Json -InputObject $listAfter.Stdout)) {
            if ($c.installed) {
                $installedComponents += $c.name
                foreach ($d in $c.model_dirs) { $componentDirs += (Join-Path $ModelsRoot $d) }
                foreach ($d in $c.data_paths) { $componentDirs += (Join-Path $DataRoot $d) }  # runtime data (e.g. the diagram self-test)
            }
        }
    } catch {}
}
Save-InstallState -InstalledComponents $installedComponents -ComponentDirs $componentDirs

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

if (-not $TestOnly -and -not $SandboxRoot -and -not $NoLaunch) {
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
