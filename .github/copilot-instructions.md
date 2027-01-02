# Copilot Instructions — RonC Profile

RonC Profile is a public MIT-licensed Python 3.10+ manager for anti-detect browser profiles (Camoucat Firefox default + `chrome_engine` fingerprint-chromium/Fury), with a `pywebview` desktop shell (plus Chromium `--app` / default-browser fallback when WebView2 or `pywebview` is unavailable), a FastAPI REST API + single-file web panel (`src/web/index.html`), and a FastMCP server (`src/mcp_server/server.py`).

## Security & Open-Source Rules

- Flag any secrets, API tokens, real proxies or credentials, real IPs outside RFC 5737 (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`), personal emails, or local filesystem paths (`/Users/...`, `C:\Users\...`) in code, tests, fixtures, docs, or logs.
- Profile names map directly to filesystem directories: always validate them through `validate_profile_name`.
- Proxies must pass through `utils/proxy_parser.parse_proxy` and `utils/validation.validate_proxy_format`.
- Preserve `RONCPROFILE_API_TOKEN` (legacy `FOXPROFILE_API_TOKEN` fallback) enforcement, `check_bind_safety`, `LocalOnlyGuard`, and the URL scheme allow-list in `src/services/browser/control.py` (`http`, `https`, `about` only).
- Anything leaving the user's machine must remain opt-in and documented (no hidden telemetry or unpinned downloads).
- Do not add features, docs, or tests aimed at evading bans for abuse; keep the responsible-use framing.

## Browser & Process Invariants

- Subprocess stdout protocol (`runner.py`, `chrome_engine/runner.py`): emit `CONTROL:<port>:<token>` strictly before `BROWSER_STARTED`.
- Stopped-profile operations (`cookie_tool.py`) must hold `BrowserLauncher.exclusive(name)` and fail cleanly with `ProfileBusyError` if running.
- Tab snapshot loop (`src/services/browser/session.py`) must never overwrite `tabs.json` with an empty list.
- Cross-OS launches:
  - `chrome_engine` (Fury/Chromium) cross-OS launches must fail closed with `EngineError`.
  - Camoucat cross-OS DPR overrides must follow the `launcher_dpr.json` lifecycle and never clobber user-set `layout.css.devPixelsPerPx`.
- Read `RONCPROFILE_*` env vars via `src/core/env.py` (which falls back to legacy `FOXPROFILE_*`): `src/core/config.py` evaluates them at import time, so overrides must be set before importing `src.core.config`.
- Do not change MCP to add destructive delete tools; MCP stays a REST client of the running API.

## UI, i18n & Docs Conventions

- Never hard-code UI strings: add keys to **both** `en` and `vi` in `src/core/strings.py` (`tests/test_strings.py` enforces parity) and in `src/web/index.html` `I18N`.
- Reuse CSS custom properties in `src/web/index.html` `:root` rather than introducing ad-hoc hex colors (keep `src/web/index.html` zero-build and zero external requests).
- Desktop shell lives in `src/webview_app.py` (`src/main.py` delegates to it). On Windows, never allow `pywebview` to fall back to IE11 `mshtml`.
- Keep `README.md` (English) and `README.vi.md` (Vietnamese) in sync. Log user-visible changes in `CHANGELOG.md` under `[Unreleased]`.
- In Vietnamese UI copy, keep industry terms in English: profile, proxy, cookie, fingerprint, engine, timezone, locale, headless, API, MCP.
- Follow Conventional Commits for PR titles and commit messages.

## Verification Commands

```bash
ruff check conftest.py src tests chrome_engine native
ruff format --check conftest.py src tests chrome_engine native
pytest -q
```

## Review Focus

When reviewing pull requests, prioritize:
1. Security, credential leakage, path traversal, SSRF, and cross-origin/CSRF regressions.
2. Process lifecycle bugs, race conditions, orphan subprocesses, and lock/session leaks.
3. Cross-OS parity across macOS, Windows, and Linux (paths, env vars, subprocess flags, DPI/DPR handling).
4. Minimal, scoped diffs following repository helpers without speculative abstractions or dead code.
