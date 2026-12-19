@echo off
rem install.bat - one-click OTTP install (OD-ALLINONE-01 item 2.4,
rem #38/7820652742). One-click launcher: delegates to install.ps1 in the
rem same folder. Flow: venv -> install the released wheel -> `ottp up`
rem (127.0.0.1:8765 default, auto-increment) -> print the MCP client
rem config snippet. No boot autostart is installed (opt-in only).
setlocal
cd /d "%~dp0"
where powershell >nul 2>nul
if errorlevel 1 (
  echo ottp: Windows PowerShell is required but was not found on PATH.
  echo Install PowerShell (or use a machine that has it) and re-run install.bat.
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
exit /b %ERRORLEVEL%
