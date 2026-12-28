@echo off
rem Start RonC Profile (pywebview WebView2 window, with Chrome --app/browser fallback).
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -B -m src.webview_app %*
) else (
    python -B -m src.webview_app %*
)
