@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Virtual env not found. Please run: uv sync
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m app.main
