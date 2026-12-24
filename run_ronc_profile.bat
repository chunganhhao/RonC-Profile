@echo off
rem Start RonC Profile from this folder, preferring the project's virtual environment.
rem Pass --webview to try the pywebview desktop shell instead of the classic Flet window.
cd /d "%~dp0"
set "ENTRY=src.main"
if /i "%~1"=="--webview" (
    set "ENTRY=src.webview_app"
    shift
)
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -B -m %ENTRY%
) else (
    python -B -m %ENTRY%
)
