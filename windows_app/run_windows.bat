@echo off
cd /d "%~dp0"
set PROJECT_ROOT=%~dp0..
set VENV_DIR=%~dp0.venv-windows

if exist "%VENV_DIR%\Scripts\python.exe" (
    start "" "%VENV_DIR%\Scripts\python.exe" "%PROJECT_ROOT%\python_receiver\vynl_now_playing.py" %*
) else (
    start "" python "%PROJECT_ROOT%\python_receiver\vynl_now_playing.py" %*
)
