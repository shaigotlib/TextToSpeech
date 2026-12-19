@echo off
rem Read Aloud Desktop Utility - uninstaller.
rem A copy of uninstall.ps1 is run from %TEMP% (and from a %TEMP% working directory) so that
rem nothing keeps the app folder open while it is deleted. The last command is one line because
rem this batch file's own folder may be gone once PowerShell returns.
chcp 65001 >nul
echo ========================================================
echo  Read Aloud Desktop Utility - Uninstaller
echo ========================================================
echo.
set "RA_UNINSTALLER=%TEMP%\ReadAloudTTS-uninstall-%RANDOM%%RANDOM%.ps1"
copy /y "%~dp0uninstall.ps1" "%RA_UNINSTALLER%" >nul
cd /d "%TEMP%"
powershell -NoProfile -ExecutionPolicy Bypass -File "%RA_UNINSTALLER%" %* & del /q "%RA_UNINSTALLER%" >nul 2>&1 & echo. & pause & exit /b
