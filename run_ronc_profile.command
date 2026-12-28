#!/usr/bin/env bash
# Start RonC Profile (native WebView window, falling back to Chromium --app/browser).
set -euo pipefail
cd "$(dirname "$0")"

if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY="python3"
else
  echo "Python 3.10+ not found. Please install Python 3.10+ and run: pip install -r requirements.txt"
  read -r -p "Press Enter to close..."
  exit 1
fi

exec "$PY" -B -m src.webview_app "$@"
