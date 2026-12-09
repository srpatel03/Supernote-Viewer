@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "VENV_PY=%~dp0.venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo [Supernote Viewer] Setting up local Python virtual environment...
    where uv >nul 2>&1
    if !errorlevel! equ 0 (
        uv venv .venv
        if !errorlevel! neq 0 goto :setup_fail
        uv pip install --python "%VENV_PY%" -r requirements.txt
        if !errorlevel! neq 0 goto :setup_fail
    ) else (
        where py >nul 2>&1
        if !errorlevel! equ 0 (
            py -3 -m venv .venv
        ) else (
            python -m venv .venv
        )
        if !errorlevel! neq 0 goto :setup_fail
        "%VENV_PY%" -m pip install --upgrade pip
        "%VENV_PY%" -m pip install -r requirements.txt
        if !errorlevel! neq 0 goto :setup_fail
    )
)

echo [Supernote Viewer] Starting local web server...
"%VENV_PY%" run.py %*
if !errorlevel! neq 0 (
    echo.
    echo [Supernote Viewer] Server exited with code !errorlevel!.
    pause
)
exit /b 0

:setup_fail
echo.
echo [Supernote Viewer] Failed to set up the Python environment.
echo Make sure Python 3.10+ (or uv) is installed and on your PATH.
pause
exit /b 1
