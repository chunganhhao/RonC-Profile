"""Default desktop entry point — delegates to `src.webview_app` (pywebview + browser fallback)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.webview_app import main

if __name__ == "__main__":
    main()
