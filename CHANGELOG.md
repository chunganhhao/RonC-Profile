# Changelog

English · [Tiếng Việt](CHANGELOG.vi.md)

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning follows [Semantic Versioning](https://semver.org/).

## Unreleased

## 2.7.0 - 2027-01-02

### Added

- **Built-in VPN Tunnels (`usque` + `wireproxy`, #115):** managed per-profile VPN tunnels with WireGuard parsing/redaction, atomic 4096-byte proxy IPC over private stdin, SHA-256 binary verification, HTTPS proxy-bound GeoIP fallback, route-conflict preconditions, and hardened browser/tunnel shutdown and session isolation.
- **Browser Cores UX, Async Core Staging & X25519 Recovery Key (#113, #117):** redesigned Browser Cores modal and first-run onboarding, X25519 Recovery Key with Emergency Kit and safe archive reset, background async core staging API (`/api/v1/cores/stage/*`) with sticky progress dock (`#core-status-dock`), cross-OS SHA-256-verified Camoucat assets, and safe unbound legacy `158 -> 159` profile migration.
- Added Docker Compose for Linux amd64 with an allowlisted build context and default seccomp/AppArmor. One container locks its private volume, cleans stale lock symlinks and checks Camoucat, fpgen and GeoIP before API startup. See the [deployment guide](docs/DEPLOY.md).
- CI checks image layers, smoke-tests the API and reloads the saved image on PRs. Manual runs never publish. Only the current main tip updates GHCR `:main` and `:latest`; stable `vX.Y.Z` releases publish only `:X.Y.Z`, not floating minor tags. Co-authored with `@haiphamhoang` (PR #102).
- **Tag Auto-Release & Read-Only Update Notifier (#116):** single runtime version source (`src/core/version.py`), bilingual GitHub release notes generator (`scripts/release_notes.py`), privilege-separated `.github/workflows/release.yml`, and read-only update notifier.
- **Desktop UX & Profile Editor Guidance (#111, #119):** 1-click cross-OS desktop shortcut and icon installer, plus live Chrome (Fury) vs Camoufox and host-OS safety recommendations in the profile editor.

### Changed

- Bumped release version to `2.7.0` (`pyproject.toml`, `src/core/version.py`).
- Introduced `RONCPROFILE_*` as the primary environment variable prefix across runtime config, server/desktop entrypoints, browser/core/tunnel services, MCP setup, Docker/Compose, and docs while retaining full backward-compatible fallback to legacy `FOXPROFILE_*` names via `src/core/env.py` (data/cache paths and `localStorage` keys remain unchanged).
- Refreshed README storefront screenshots (Obra Nova dark/light, #112) and added poisoned-host-env CI isolation, env-var AST and POSIX Compose guardrails, `scripts/ci_watch.sh`, and contributor docs (`CODING_STANDARDS.md`, `GLOSSARY.md`, ADR-0001, #144).

### Fixed

- Cleaned stale Linux Camoufox transient lock symlinks (`lock`, `SingletonLock`, `SingletonCookie`, `SingletonSocket`) safely under the exclusive profile lease while keeping symlinked roots, non-allowlisted symlinks, and backup/migration active-lock checks fail-closed (#138).
- Applied Windows `MAX_PATH` (>260-char) extended-length (`\\?\`) paths across staged profile delete, rollback restore, empty staging directory cleanup, and legacy staging detection (#139).
- Handled Linux/Ubuntu 24.04 unprivileged user-namespace sandbox restrictions (`apparmor_restrict_unprivileged_userns=1` / `unprivileged_userns_clone=0`), preserved `--no-sandbox` when `sandbox=False`, added actionable Linux sandbox error guidance, and added the optional `RONCPROFILE_CHROME_SANDBOX` override with legacy `FOXPROFILE_CHROME_SANDBOX` fallback (#140).
- Serialized cold-start `camoucat` `_Alias` import loading to eliminate multithreaded `ModuleNotFoundError` / HTTP 500 races on `GET /api/v1/cores` while keeping discovery read-only and `application.ini` version checks fail-closed (#141).
- Fixed TOTP QR drop/paste false lock with cross-OS QR decoding (#109), native `pywebview` app icon and macOS bundle name (#110), native `pywebview` clipboard bridge for profile secrets with `WKWebView` fallback (#118), desktop bridge cleanup and Linux deploy doc fixes (#108), and CI `camoucat` fetch determinism (#134).

## 2.6.1 - 2026-12-28

### Changed

- Bumped release version to `2.6.1` (`pyproject.toml`, `src/api/app.py`, `src/core/strings.py`, `tests/test_ronc_branding.py`).

### Fixed

- Fixed a P0 AB-BA server deadlock between `GET /api/v1/totp/status` (holding `multi_store_lease` via `paired_gate()`) and concurrent profile writes (`POST`/`PATCH`/`DELETE /api/v1/profiles` holding `ProfileManager._lock -> store_lease(PROFILES_FILE)`) by replacing the global `_STORE_MUTEX` in `src/services/browser/lease.py` with ref-counted per-store-key `RLock`s acquired in deterministic sorted order, and moving `ProfileManager.list_profiles()` calls outside `paired_gate()` / `TotpVaultService._lock` in `VaultCoordinator.get_totp_status`, `TotpVaultService`, and `/api/v1/totp/*` routes.
- Updated `.github/workflows/web-e2e.yml` to upload E2E traces on `cancelled()` runs in addition to `failure()`.

## 2.6.0 - 2026-12-28

### Added

- **Unified Secrets Vault V1** (`secrets_vault.json`): loopback-only `VaultSecurityMiddleware` with `Cache-Control: no-store`, encrypted login/secret management with folders, 2FA vault pairing and legacy upgrade flow, encrypted backup export/import with preview and merge, idle auto-lock, clipboard auto-clear (plus native macOS `NSPasteboard` bridge), and opt-in Playwright live E2E coverage (`RONC_LIVE_E2E=1`).
- **2FA Authenticator Vault V1**: TOTP/HOTP vault integrated across the Web UI, REST API, MCP server, QR decoding, and browser autofill.
- **Obra Nova UI & `pywebview` desktop shell**: unified single-panel web interface hosted inside a native `pywebview` window with live screencast viewer, `preferences.json` persistence (theme, accent, language, page size), 1-click launchers (`run_ronc_profile.command` / `run_ronc_profile.bat`), and Windows WebView2 availability guard with Chromium `--app`/default-browser fallback.
- Cross-platform fingerprint audit script (`fp_audit.py`), bilingual community docs/guides/templates (EN/VI), Copilot instructions, and Codespaces devcontainer configuration.

### Changed

- Removed the legacy Flet desktop UI (`src/ui/` and `flet` dependency); desktop launches now run exclusively through `src.webview_app` (`pywebview` with browser fallback).
- Bumped release version to `2.6.0` (`pyproject.toml`, `src/api/app.py`, `src/core/strings.py`, `tests/test_ronc_branding.py`).
- Added `cryptography` license and attribution entry to `THIRD_PARTY_NOTICES.md`.
- Refreshed architecture and contributor docs (`README.md`, `README.vi.md`, `CLAUDE.md`, `CONTRIBUTING.md`, `PRODUCT.md`, `DESIGN.md`) to reflect `pywebview` and `src/web/index.html`.

### Fixed

- Hardened desktop Save/export bridge with atomic `0o600` writes, GTK overwrite confirmation, non-empty error normalization, shutdown clipboard write barrier, and `_run_browser_server_loop` server-thread liveness guards (including early exit before opening the fallback browser when the server thread is already stopped).
- Fixed JXA QR payload parsing when the JSON marker appears inside the decoded payload (`raw.split(_JXA_JSON_MARKER, 1)`).
- Resolved Vault and standalone 2FA lock, tab-switch, input-freeze, and concurrent export/import race conditions.
- Stabilized cross-platform CI and Web E2E viewer tests (`tests/viewer.e2e.ts`) and desktop launcher tests (`tests/test_vault_desktop.py`).
- Fixed Windows Camoufox startup deadlock in `watch_launcher` by replacing blocking synchronous pipe `os.read(0)` with non-blocking Win32 `PeekNamedPipe` polling on a duplicated non-inheritable handle (removing the `win32` `xfail` on `test_runner_releases_profile_after_launcher_is_killed[camoufox]`), and made live Vault E2E Chromium discovery cross-platform (`PLAYWRIGHT_BROWSERS_PATH` plus Windows/Linux/macOS default Playwright caches).
- Added native `SIGTERM`/`SIGINT` graceful shutdown (`_native_signal_shutdown` using `GLib.unix_signal_add` on Linux/GTK, `PyObjCTools.MachSignals` on macOS, and a non-blocking watcher fallback) with early-signal `@_shown_call` deadlock protection in `src.webview_app` so clipboard, HTTP server, and browser sessions tear down cleanly; deflaked `tests/test_vault_live_e2e.py` and `tests/warming.e2e.ts`.

## 2.5.0 - 2026-12-22

### Added

- Added full attribution for **[Fury](https://github.com/furyteamtop/fury-antidetect-browser)** (`furyteamtop`, AGPL-3.0) in `THIRD_PARTY_NOTICES.md`, `README.md`, `README.vi.md`, and `chrome_engine/README.md`.
- Added [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) and updated upstream source, author, patch, font, and dependency attribution across `LICENSE`, `README.md`, `README.vi.md`, `pyproject.toml`, `native/chromium-148/README.md`, and `chrome_engine/README.md`.

### Changed

- Standardized maintainer and copyright name to `RonC (@chunganhhao)` (`LICENSE`, `pyproject.toml`, `CODE_OF_CONDUCT.md`, `README.md`, `README.vi.md`) and aligned release version to `2.5.0` (`pyproject.toml`, `src/api/app.py`).
- Updated attribution for `camoucat`, `camoucore`, `Fury 0.10.3 (159)`, and `mcp` (Model Context Protocol / LF Projects, LLC) in `THIRD_PARTY_NOTICES.md`, `README.md`, `README.vi.md`, and `chrome_engine/README.md`.
- Removed internal handoff doc (`HANDOFF_CODEX_PONYTAIL_REVIEW.md`) from the repository root, broadened `.gitignore` to `HANDOFF_CODEX_*.md`, promoted **Safe core management** to a top-level section in `README.md`/`README.vi.md`, and updated `docs/DEPLOY.md` to `camoucat fetch`.
- Upgraded Camoufox stack to `camoucat[geoip]==0.5.12`, `camoucore==0.8.3`, `playwright==1.62.0`, and Firefox browser release `v159.0-beta.48` (preserving storage identifier `engine="camoufox"`, `camoufox_data/`, and ZIP backup format).
- Disabled telemetry by default (`telemetry=False`) across all 6 launch points (`runner.py`, `cookie_tool.py`, and 4 Python E2E scripts).
- Added strict `compatibility.ini` provenance checks, unified read-only path resolver (avoiding empty shadow `~/Library/Caches/camoucat` dirs and handling `CAMOUCAT_EXECUTABLE_PATH=""`), `profile_lease` locking for both engines in `cookie_tool.py`, `require_store=True` for managed launcher/cookie tool, `TMPDIR`-independent cross-process leases (`FOXPROFILE_LEASE_DIR`), 11-field `recovery.json` receipts, and exact 11-tuple dedup rules in `prune_unused()`.
- Fixed `screen.availLeft`/`availTop` bounds on Linux, resynced DPR zoom adjustment in compact window mode (`_apply_compact_camoufox_window`), synced per-profile UA preview versions in the desktop dialog, and rejected `zz-ZZ` locale (fail-closed) and `Factory` timezone.
- Completed **RonC Profile** rebrand across docs/configs (`CONTRIBUTING.md`, `SECURITY.md`, `PRODUCT.md`, `DESIGN.md`, `CLAUDE.md`, `docs/DEPLOY.md`, `.env.example`), renamed `foxprofile_mcp.py` → `ronc_profile_mcp.py`, `run_foxprofile.bat` → `run_ronc_profile.bat`, `deploy/foxprofile.service` → `deploy/ronc-profile.service`, `deploy/nginx-foxprofile.conf` → `deploy/nginx-ronc-profile.conf`, and MCP server key to `ronc-profile` (keeping `FOXPROFILE_*` env var compatibility).
- Re-captured all 12 **RonC Profile** UI screenshots (EN + VI) under `docs/images/`, aligned state badge descriptions in `README.md`/`README.vi.md`, and removed legacy `PionLogin` comments from UI code.

### Fixed

- Upgraded MCP SDK to `mcp>=2.3.0,<3` (`FastMCP` → `MCPServer`, Streamable HTTP `/mcp` via public SDK API) without changing tools, token auth, or behavior.
- Desktop app inputs/dropdowns migrated to per-state `border=OutlineInputBorder(...)` replacing deprecated Flet 1.x parameters; bumped minimums to `flet>=1.1.4`, `fastapi>=0.162.5`, `httpx>=0.29.0`, `ruff>=0.17.7`, and `actions/download-artifact@v8`.
- Web panel focus & accessibility: returns focus on Esc across Appearance, language switcher, viewer, extension settings, MCP chips, tag removal, pagination, copy/launch/edit, and bulk/warming actions.
- Warming tasks & scheduler: follow renamed profiles across processes, never report exited runner processes as active, share tasks across processes, allow manual run/stop/delete of externally created tasks, validate `preset` strictly (HTTP 400 on unknown preset), require at least one selected profile on web panel, preserve campaign names and localized status labels, and fail safely when saving/deleting/stopping fails.
- Proxy, API & validation: accepted `://` inside `host:port:user:pass` passwords, handled unusual characters in tokens/`Origin` without 500s, rejected lone surrogates/corrupt Unicode in profile text, replied immediately to waiting launches stopped before ready, bypassed system proxies for page control loopback, accepted `host:port?query` and `host:port#fragment` start URLs, rejected invalid ports, cleared `notes`/`account_uid`/`start_url`/`tags` when patched to `null`, merged concurrent PATCH field updates, and normalized Unicode-equivalent profile names on search/create/rename/import.
- Cross-process safety & storage: unified macOS Unicode-equivalent path locks, excluded case-insensitive `WidevineCdm` from profile ZIPs and core-switch backup verification, supported cancelling core downloads stalled during TLS handshake, preserved previous stop timestamps on failed relaunches, ensured Chromium shuts down cleanly after forced host termination, prevented exporting a ZIP into itself, validated `profile.json` and `os_type` on ZIP import, kept `profile_lease` and bound core during Chrome cookie import/export, and rolled back failed extension/proxy-pool saves cleanly.
- Desktop UX & persistence: remembered language, theme, accent, page size, and window size/position (when still on-screen); added Esc close and Enter submit across dialogs; fixed compact-window scrolling and layout wrapping; reduced resize CPU load; defaulted new Chrome profiles to host OS; disabled Impeller by default on macOS for crisp tooltips (respecting user `FLET_NO_IMPELLER`); fixed proxy pool import counts and localized error messages; synced sidebar/footer counts for proxies, extensions, and warming schedules; preserved table row order for unchanged filtered IDs.
- Viewer & remote control: Reload now refreshes the active tab, URL bar follows post-Enter redirects without overwriting input, tab switching/URL sync stays consistent during concurrent screenshots, and stale images arriving after closing are ignored.
- CI & tests: restored Ruff format check, stabilized `test_ready_publish_and_exit_race_never_returns_502_after_owner_bound`, skipped POSIX shell/fd Fury tests on Windows, and hardened Chromium 148 incremental patch detection and protected-font inventory checks.

## 2.4.0 - 2026-10-30

### Changed

- Chrome engine is no longer labeled experimental in the app, web panel, API, or MCP. Added a Known Limitations section to README.
- Automatic locale is picked once per country and persisted per profile (`geo_locale.json` inside the profile directory) for both Camoufox and Chrome, included in ZIP exports, and cleared on "New fingerprint".
- Check IP no longer warns about randomized locale; profile checks (`/profiles/{name}/ip-check`, MCP `check_profile_ip`) display the profile's retained locale.
- Default UI language is now English; set `FOXPROFILE_LANG=vi` (or switch inside the app) for Vietnamese.

### Fixed

- Desktop app: "Launch" button no longer wraps to two lines in English.
- Proxy format `host:port:user:pass` supports `@` and `:` inside passwords; accepts IPv6 hosts (`[2001:db8::1]`) up to 253 chars.
- Case-insensitive profile name uniqueness across Windows/macOS; rejects control characters; returns 409 on leftover data directory collisions; atomic `profiles.json` writes with concurrency protection.
- Friendly unreachable proxy errors, MCP `update_profile(proxy="")` clears proxy, page control rejects percent-encoded dangerous schemes (`%66ile:`) and malformed URLs (`[::1`).
- Web panel & desktop polish: fingerprint reset confirmation keeps cookie dialog open, Esc closes topmost overlay, clear retry UI on server disconnect, controls disabled while running, readable 422 errors, header select-all respects pagination, rail counts, and permanent deletion warning.

## 2.3.1 - 2026-10-09

### Fixed

- Web panel: profile table no longer clips the action column below ~1460px viewport width.
- Prevented profiles from sticking on "Launching" when started via API/MCP concurrently, and blocked duplicate launches of the same profile.

## 2.3.0 - 2026-10-09

### Changed

- Redesigned desktop app and web panel around a shared design system (`DESIGN.md`): light paper surface, deep green rail, aligned profile table, shape+color state badges, bundled OFL fonts (`Be Vietnam Pro`, `JetBrains Mono`), and runtime EN/VI switching.
- Added profile filters with counts (all, running, with/without proxy, Chrome engine), web panel bulk actions, and custom confirmation dialogs.

### Added

- **Chrome engine (experimental)** alongside Camoufox based on `fingerprint-chromium`, selectable at profile creation across UI, REST API (`"engine": "chrome"`), and MCP (`create_profile(engine="chrome")`), with automatic SHA-256 verified download (`python -m chrome_engine fetch`).
- Accepted `host:port:user:pass` proxy format everywhere (including with `socks5://` prefix).
- Automatic tab restore on relaunch (`camoufox_data/<profile>/tabs.json`, `http`/`https`, up to 30 tabs; disable via `FOXPROFILE_RESTORE_TABS=false`).

### Fixed

- Fixed DNS leaks for `socks5://`/`socks4://` proxies during exit-IP lookup and Check IP by switching to `socks5h://`/`socks4a://`.
- Cleaned up orphaned Xvfb processes in Linux `HEADLESS=virtual` mode on launch failure or hard kill.

## 2.2.0 - 2026-10-08

### Added

- Per-profile pinned IANA timezone and locale (`vi-VN`), leaving blank keeps auto-IP behavior.
- **Check IP** cross-checks Cloudflare, ipinfo, and ip-api across UI, REST API (`GET /profiles/{name}/ip-check`, `POST /proxy/geo-check`), and MCP (`check_profile_ip`).
- Linux VPS deployment guide (`docs/DEPLOY.md`, `deploy/`) and manual E2E scripts (`tests/e2e/`).

## 2.1.0 - 2026-10-08

### Added

- MCP server (27 tools) for AI agents via stdio and Streamable HTTP at `/mcp`.
- Token-protected web panel with remote live screen viewing and control.
- Headless server mode (`python -m src.server`) and MCP setup dialog for Claude Code, Cursor, VS Code, and Claude Desktop.

### Fixed

- Server mode properly reads `FOXPROFILE_HEADLESS` from `.env`.

## 2.0.0 - 2026-10-08

### Added

- Initial release of FoxProfile: persistent per-profile fingerprints, dedicated proxies, JSON and Netscape cookie import/export, REST API, and bilingual Vietnamese/English UI.
