@echo off
:: Thin wrapper: the real build logic lives in build_windows.ps1 (fresh venv,
:: pinned PyInstaller, paths relative to this folder).
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_windows.ps1" %*
set RC=%ERRORLEVEL%
if not "%RC%"=="0" echo [ERROR] Build failed with exit code %RC%.
pause
exit /b %RC%
