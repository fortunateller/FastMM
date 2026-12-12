@echo off
setlocal
cd /d "%~dp0.."
if not exist ".tmp" mkdir ".tmp"
set "TEMP=%CD%\.tmp"
set "TMP=%CD%\.tmp"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\scripts\run_project.ps1" -u "%~dp0server.py" %*
set "VIEWER_EXIT=%ERRORLEVEL%"
if not "%VIEWER_EXIT%"=="0" (
    echo Project environment failed. See help\environment_20261023_01\README.md.
    pause
)
exit /b %VIEWER_EXIT%
endlocal
