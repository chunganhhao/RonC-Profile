# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

RonC Profile is a Python 3.10+ manager for [Camoufox](https://github.com/daijro/camoufox) anti-detect browser profiles: a `pywebview` desktop shell (with Chromium `--app` / browser fallback), a FastAPI REST API + single-file web panel, and an MCP server for AI agents.

## Open source first

This is a public MIT-licensed repository (`github.com/chunganhhao/RonC-Profile`). Everything committed, including commit messages, PR descriptions, test fixtures and docs, is published and stays in git history.

- No secrets or personal data in tracked files or history: real proxies and their credentials, cookies, API tokens, server/VPS IPs and hostnames, provider names, personal or work emails, local paths such as `/Users/<name>/`, investigation logs. Commit with the repo's GitHub noreply identity.
- Examples, tests and screenshots use fake data: IPs from the documentation ranges `192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`, placeholder credentials (`user:pass`), made-up profile names.
- Bundled third-party code and assets must have a compatible license, kept next to them (fonts: `src/assets/fonts/OFL-*.txt`; fingerprint-chromium is BSD-3 and downloaded at run time, pinned by SHA-256). Do not add paid, proprietary or unlicensed assets.
- Anything that leaves the user's machine must be opt-in and documented: no telemetry, no hidden network calls; downloads (Camoufox, GeoIP, the Chrome engine) are pinned or come from the upstream project.
- Write for outside contributors: user-facing docs are bilingual (README.md English, README.vi.md Vietnamese, kept in sync), community files live at the root (`CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`) and in `.github/` (issue and PR templates), and user-visible changes go into `CHANGELOG.md` under `[Unreleased]`.
- Keep the responsible-use framing: the README states that multi-accounting can violate platform terms; do not add features or copy aimed at evading bans for abuse.

## Commands

```bash
pip install -r requirements-dev.txt     # dev deps (runtime deps live in requirements.txt)
python -m camoucat fetch                # download the browser; needed only to actually launch profiles

python -m src.main                      # desktop app (pywebview + browser fallback) on a free loopback port
python -m src.server [--port N] [--headed]   # API + web panel at /, no desktop window, browsers hidden
python ronc_profile_mcp.py                # MCP over stdio (client of a running API; RONCPROFILE_URL / RONCPROFILE_API_TOKEN)

ruff check conftest.py src tests chrome_engine native
ruff format --check conftest.py src tests chrome_engine native
pytest                                  # tests + chrome_engine/tests; real-browser tests skip unless fetched
pytest tests/test_validation.py::test_parse_proxy_with_auth   # single test
```

CI (`.github/workflows/ci.yml`) is the source of truth for the lint targets and OS/Python test matrix. Wait for PR CI with `scripts/ci_watch.sh <pr> [full-40-char-sha]` instead of `gh pr checks --watch`. `tests/e2e/*.py` are manual scripts against a real RonC Profile (browser + network) and are not part of pytest; see `tests/e2e/README.md`, and point them at a scratch `RONCPROFILE_DATA_DIR` / `RONCPROFILE_PROFILES_FILE`.

Run everything from the repo root: `profiles.json`, `camoufox_data/`, `logs/` and `.env` are resolved relative to the working directory.

## Architecture

**One `Container`, one web panel.** `src/core/container.py` lazily builds the services (`ProfileManager`, `BrowserLauncher`, `ProxyService`, `EventBus`). In desktop mode (`src/webview_app.py`, delegated from `src/main.py`) the FastAPI app runs in a background thread on a random free loopback port (override with `--port`) and renders `src/web/index.html` inside `pywebview` (falling back to a Chromium `--app` window or default browser when `pywebview` or Windows WebView2 is unavailable). Server mode (`src/server.py`) builds the same container with no desktop window.

**Each browser is a subprocess.** `BrowserLauncher` (`services/browser/launcher.py`) spawns `services/browser/runner.py` per profile and reads a line protocol from its stdout: `CONTROL:<port>:<token>`, then `BROWSER_STARTED`, `BROWSER_CLOSED`, `LAUNCH_FAILED: ...`. `CONTROL` must be printed before `BROWSER_STARTED`. The runner hosts an aiohttp control server (`control.py`) on loopback with a per-launch token; the API's page-control routes (`api/routes/page.py`) forward through `BrowserLauncher.control()` to it. `control.py` also enforces the URL scheme allow-list (`http`, `https`, `about` only).

**Two engines.** `Profile.engine` is `camoufox` (default) or `chrome`, fixed at creation. `process.runner_command` starts `services/browser/runner.py` or `python -m chrome_engine.runner`; both print the same protocol and share `control.py`/`session.py`. `chrome_engine/` (fingerprint-chromium driven by Playwright) keeps its persona in `chrome_persona.json`, which `fingerprint.summary/reset` also handle. Its browser build is downloaded on demand: creating a Chrome profile starts a background download (`services/browser/chrome_prefetch.py`), and the Chrome runner installs it on launch if still missing (`chrome_engine.runner.ensure_installed`, progress printed to the log). `chrome_engine/fetch.install` is safe across processes: per-PID `.part` files, a second process waits for a live download instead of fetching twice, and a finished install is never replaced. `python -m chrome_engine fetch` still works by hand. Its tests live in `chrome_engine/tests` (browser tests skip unless fetched).

**Stopped-profile operations** (cookie export/import) run `services/browser/cookie_tool.py` as its own headless Camoufox subprocess (last stdout line `RESULT:<json>`). They hold `BrowserLauncher.exclusive(name)`, which refuses launches while the data dir is in use and raises `ProfileBusyError` if the profile is running.

**Fingerprints** are generated once and persisted as `camoufox_data/<profile>/fingerprint.json` (`services/browser/fingerprint.py`); runner and cookie_tool both load it so a profile always presents the same device. Timezone/locale follow the proxy's exit IP via Camoufox geoip unless pinned per profile (`runner.geo_overrides`); `services/proxy/geo_check.py` implements "Check IP". Open tabs are snapshotted every 2 s to `camoufox_data/<profile>/tabs.json` (`services/browser/session.py`) and reopened by the runner on launch; the snapshot loop must not save an empty list, because the last tab closing is how a user ends the session.

**MCP is a REST client.** `src/mcp_server/server.py` defines the tools with `MCPServer` (mcp 2.x) and calls the REST API over HTTP. The same tools are also served over Streamable HTTP at `/mcp` (`api/mcp_http.py`), calling back into the API through `self_url` on loopback. A new capability therefore usually needs a REST route first, then an MCP tool. MCP deliberately has no delete tool.

**Auth.** `RONCPROFILE_API_TOKEN` (legacy `FOXPROFILE_API_TOKEN` fallback) protects the REST routers, the web panel and `/mcp` (`/health` and `/info` stay public). `check_bind_safety` refuses to start on a non-loopback host without a 24+ character token. Without a token, `LocalOnlyGuard` blocks CSRF/DNS-rebinding requests from websites.

**Config** is read from `RONCPROFILE_*` env vars (falling back to legacy `FOXPROFILE_*` via `src/core/env.py`) and `.env` at import time in `src/core/config.py`. Anything that must change it, like server mode defaulting `RONCPROFILE_HEADLESS=true`, has to set the env var before `src.core.config` is imported; runner subprocesses inherit it through the environment.

**UI.** The panel is one static file, `src/web/index.html` (no build step, no external requests), served at `/` and rendered in both the browser and the `pywebview` desktop window; its design tokens are the CSS custom properties in `:root` and its strings live in its own `I18N` object (vi + en), not in `strings.py`. Fonts (Be Vietnam Pro, JetBrains Mono, OFL) ship in `src/assets/fonts/` and are served publicly at `/assets/fonts/{name}`.

## Conventions

- UI strings are never hard-coded: add the key to **both** `en` and `vi` in `src/core/strings.py` and use `get_string("key")`. `tests/test_strings.py` fails if a key is missing in either language.
- UI work: read `DESIGN.md` (visual system) and `PRODUCT.md` (users, constraints) first. Use the tokens (`COLORS` keys, CSS custom properties), never new hex values. Fox orange is only for things you can press; Stop is ink, not red. Status reads by form as well as colour (live = violet double-rule stamp, starting = grey single rule, failed = struck red single rule). Every data cell in a profile row keeps two lines. Change the desktop app and the web panel together so both surfaces stay one product.
- In Vietnamese copy, keep industry terms in English: profile, proxy, cookie, fingerprint, engine, timezone, locale, headless, API, MCP.
- Profile names become directory names: always pass them through `validate_profile_name`.
- Proxies go through `utils/proxy_parser.parse_proxy` (accepts `[scheme://][user:pass@]host:port` and `host:port:user:pass`); validation is `utils/validation.validate_proxy_format`.
- Keep bilingual docs in sync: `README.md` / `README.vi.md`, `docs/DEPLOY.md` / `docs/DEPLOY.vi.md`, and the EN/VI sections of `CONTRIBUTING.md` and `SECURITY.md`.
- Release: bump `version` in `pyproject.toml`, `APP_VERSION` in `src/core/version.py`, and both `CHANGELOG.md` + `CHANGELOG.vi.md` in one PR (verified by `python3 scripts/release_notes.py --tag vX.Y.Z --verify-version`), then push tag `vX.Y.Z`.
- `main` is protected on `chunganhhao/RonC-Profile`: changes go through a PR with all CI checks green and Conventional Commits. When working in a `git worktree`, reuse `.venv/bin/python3` from the primary checkout.

## Agent skills

### Issue tracker

GitHub Issues on `chunganhhao/RonC-Profile` (remote `ronc`) via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five canonical triage labels (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context (`GLOSSARY.md` and `docs/adr/` at the repo root, created lazily). See `docs/agents/domain.md`.

### Review standards & ADRs

Review-time judgement calls live in `CODING_STANDARDS.md`; architectural boundaries live in `docs/adr/` (read before editing concurrency, lease, or cross-OS file I/O paths).

### Engram memory

Pass `project="roncprofile"` on Engram MCP calls (`mem_context`, `mem_search`, `mem_save`) so observations stay scoped to this repository instead of the MCP server's default cwd.
