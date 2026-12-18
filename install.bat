@echo off
rem Read Aloud Desktop Utility - 1-click installer.
rem Runs install.ps1 with "-ExecutionPolicy Bypass" for this one process, so it works even where
rem PowerShell scripts are blocked (Restricted policy). Extra arguments are passed through,
rem e.g.  install.bat -Components hebrew-voice,translation
chcp 65001 >nul
echo ========================================================
echo  Read Aloud Desktop Utility - Installer
echo ========================================================
echo.

cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*

if %ERRORLEVEL% NEQ 0 (
    echo.
    echo [ERROR] Installation encountered an error. Please review the messages above.
    echo         You can run install.bat again: finished steps are skipped and downloads resume.
    pause
    exit /b %ERRORLEVEL%
)

echo.
pause
