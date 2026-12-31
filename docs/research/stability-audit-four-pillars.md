# 4-Pillar Automated Coverage, CI Gaps & Merge-Risk Audit

- **Issue:** [#129](https://github.com/chunganhhao/RonC-Profile/issues/129) (Map [#126](https://github.com/chunganhhao/RonC-Profile/issues/126))
- **Baseline inspected:** `ronc/main` @ `83d8e2e` vs. PR [#115](https://github.com/chunganhhao/RonC-Profile/pull/115) (`ronc/feat/vpn-tunnels` @ `eb42141`)
- **Open-source note:** All findings reference public repository files, commits, PRs, and GitHub Actions runs on `chunganhhao/RonC-Profile`.

---

## 1. Executive Summary

Automated unit/API coverage across the four core pillars is broad and green on `ronc/main` and PR #115, and PR #115 merges cleanly into `ronc/main` with **zero conflicts**. However, the **Stability Bar** (automated checks plus live 3-OS smoke verification) is currently **not met** by CI alone:

1. **Zero real-browser, live-Vault, or live-VPN CI checks run automatically.** `ci.yml` never fetches Camoufox/Chrome **Browser Core** binaries, never installs Playwright Chromium, and never sets `RONC_LIVE_E2E=1` or `RONC_LIVE_WINDOWS_FURY=1`.
2. **Large Windows-only and Linux-only blind spots:** 41 tests skip on Windows solely because Browser Core apply/prune is blocked pending private backup ACL verification; 15 `test_launcher.py` tests and 6 `test_fury_nocdp_widevine.py` tests skip on Windows (POSIX stubs/signals); `FURY_159` has **no `linux-x64` asset** and remains activation-blocked in Core Manager; `FURY_158` is `macos` arm64 only.
3. **Desktop clipboard & QR asymmetry:** `_DesktopBridge.clipboard_write` and `clipboard_clear_if_matches` are macOS `NSPasteboard` only (return `{"supported": False}` on Windows/Linux), leaving Windows/Linux `pywebview` sessions without OS concealed/transient markers or window-close clipboard cleanup.
4. **PR #115 (`feat/vpn-tunnels`) is merge-compatible, stub-tested only:** `git merge-tree --write-tree ronc/main ronc/feat/vpn-tunnels` succeeded cleanly (`3e56ab064a825af5425ed6a336126f478cba554d`), and all 7 PR checks pass on `eb42141`. However, no automated test runs real `usque` v5.0.0 or `wireproxy` v1.1.3 binaries, and `test_tunnels_e2e.py` skips silently in `ci.yml` because Playwright Chromium is absent.
5. **CI Python version drift & unused `fp-audit.yml`:** `pyproject.toml:8` targets Python `>=3.10` and `CLAUDE.md:34` claims CI covers `3.10/3.12`, but `.github/workflows/ci.yml:28` runs only Python `3.12`. `fp-audit.yml` has **zero recorded runs** and omits Linux from its OS matrix.

---

## 2. Baseline & CI / Workflow Gap Audit

### 2.1 Branch & PR Baseline

| Ref | HEAD | Status vs `ronc/main` | Notes |
| --- | --- | --- | --- |
| `ronc/main` | `83d8e2e` | Baseline | Last 2 commits (`7219fee`, `83d8e2e`) touch only `.github/dependabot.yml` |
| PR [#115](https://github.com/chunganhhao/RonC-Profile/pull/115) (`ronc/feat/vpn-tunnels`) | `eb42141` | `MERGEABLE` / `CLEAN` | Already merged `main` through `#116`–`#119` (`2e3656b`). `git merge-tree --write-tree ronc/main ronc/feat/vpn-tunnels` → `3e56ab064a825af5425ed6a336126f478cba554d` (no conflicts) |
| PR [#125](https://github.com/chunganhhao/RonC-Profile/pull/125) (Dependabot) | open | `MERGEABLE` | Groups 8 Python dependency bumps; all CI checks passing (`run 52904464902`, `52904464913`, `52904464920`) |

### 2.2 GitHub Actions Coverage Gaps

| Workflow | Trigger & Matrix | What It Actually Runs | Gap |
| --- | --- | --- | --- |
| `.github/workflows/ci.yml` | `push: [main]`, `pull_request`; `macos-latest`, `ubuntu-latest`, `windows-latest` × Python `["3.12"]` | `ruff check`/`format`, `pytest -q` (POSIX) / `pytest -q -rf --tb=short` (Windows) | **No Python 3.10** (drifts from `pyproject.toml:8` & `CLAUDE.md:34`). Never runs `camoucat fetch`, `chrome_engine fetch`, Playwright install, `RONC_LIVE_E2E=1`, or `RONC_LIVE_WINDOWS_FURY=1`. |
| `.github/workflows/web-e2e.yml` | `push: [main]`, `pull_request`; `ubuntu-latest` only | `xvfb-run -a npm run test:e2e` (4 specs: `profiles.e2e.ts`, `profile-dialogs.e2e.ts`, `viewer.e2e.ts`, `warming.e2e.ts`) | **Linux-only** (no macOS/Windows Web E2E). **Zero** `.e2e.ts` specs for **Secrets Vault**, **2FA Vault**, **Browser Core** manager, or **VPN Tunnels**. |
| `.github/workflows/fp-audit.yml` | `workflow_dispatch` only; `windows-latest`, `macos-15` | Fetches Camoucat + Chrome engine, runs `scripts/fp_audit.py` | **0 historical runs** returned by `gh run list --workflow=fp-audit.yml`. **No `ubuntu-latest`** option in `os_matrix` (`.github/workflows/fp-audit.yml:4-13`). |
| `.github/workflows/docker-publish.yml` | `push` | Builds & smoke-tests `linux/amd64` container (`SingletonLock`/`lock` cleanup + API auth health check) | Linux `amd64` only; no ARM64, no real browser launch, no VPN tunnel smoke. |
| `.github/workflows/release.yml` | `push: tags ["v*"]` | Version parity check + GitHub Release creation | Metadata/packaging only; does not gate on `fp-audit.yml` or live 3-OS smoke. |

### 2.3 Skip / XFail Inventory (`ronc/main` @ `83d8e2e`)

Scanning `tests/` and `chrome_engine/tests/` finds **163 skip/xfail sites** (`0` `xfail` markers):

- **41 Windows ACL-blocked skips** (`tests/test_core_manager.py`: 32, `tests/test_audit_storage_proxy.py`: 4, `chrome_engine/tests/test_fury_adapter.py`: 5) — caused by `src/services/browser/cores.py:867,1236,1609`.
- **POSIX stub/signal/symlink skips on Windows:** `tests/test_launcher.py` (15), `chrome_engine/tests/test_fury_nocdp_widevine.py` (6), `tests/test_secrets_vault.py` (4), `tests/test_vault_api.py` (1), `tests/test_transfer.py` (1), `tests/test_totp_and_hardware.py` (1), `tests/test_browser_search.py` (1), `chrome_engine/tests/test_fetch.py` (1), `chrome_engine/tests/test_release.py` (1), plus `tests/test_native_*` POSIX checks.
- **Env-gated live suites never set in CI:**
  - `RONC_LIVE_E2E=1` — `tests/test_vault_live_e2e.py:34-37` (33 tests; `test_live_r15_macos_appkit_pasteboard_concealed_and_transient` at line `655` is also `darwin`-only).
  - `RONC_LIVE_WINDOWS_FURY=1` — `tests/test_fury_windows_live.py:27-30` (4 tests, Windows-only).
- **Playwright Chromium availability skips (silently skipped in `ci.yml`):**
  - `tests/test_updates_e2e.py` (5 sites), `tests/test_warming_live_chromium.py` (4 sites), `tests/test_totp_vault.py:1136,1578`, `tests/test_vault_live_e2e.py:698`, and on PR #115: `tests/test_tunnels_e2e.py:37`.
- **Verified-bundle / macOS-only skips:** `tests/test_fury_phase2_e2e.py:69` (9 tests, macOS arm64 + pinned archive), `chrome_engine/tests/test_browser.py:379,1095`, `chrome_engine/tests/test_fury_nocdp_widevine.py:2345,2347,3524`, `tests/test_desktop_shortcut.py:128,130`.
- **PR #115 (`tests/test_tunnels.py`) skips:** line `278` (POSIX `#!/bin/sh` stub, skipped on `nt`), line `951` (POSIX parent-pipe watchdog, skipped on `nt`), line `1299` (native Windows Job Object, skipped off `win32`).

### 2.4 Recent CI Failure History (Signals of Fragile Areas)

- **PR #115 Windows CI:** 4 consecutive `test (windows-latest, 3.12)` failures on commits `74fdc0e`, `e6358b0`, `c052e11`, `91d2b55` (runs `52679061816`, `52681412364`, `52683512427`, `52686761918`). Resolved in `d6f72dd` by stubbing `_assign_win32_job` for mocked `_FakeProc`, confirming Win32 Job Object paths diverge easily from POSIX mocks.
- **Dependabot Python bump (initial 9-package group):** failed on run `52903910989` before `83d8e2e` ignored `playwright` (`camoucore` requires `<1.63`).
- **PR #119 Web E2E:** run `52707463442` failed prior to merge `3f1544d`.
- **PR #116 / #117 / #113 / #111:** each saw at least one CI failure prior to final merge (`52670656634`, `52670033765`, `52509189310`, `52327155971`).

---

## 3. Pillar-by-Pillar Findings

### Pillar 1: Profile Management
*(CRUD, bulk ops, proxy/GeoCheck, cookies, ZIP transfer, store locking/crash recovery)*

- **Strong automated base:** `tests/test_transfer.py` (25 tests), `tests/test_cookies.py` (27), `tests/test_geo.py` (31), `tests/test_store_stress.py` (6), `tests/test_cross_process_stores.py` (17), `tests/test_validation.py` (18), `tests/test_audit_storage_proxy.py` (37), plus `tests/profiles.e2e.ts` and `tests/profile-dialogs.e2e.ts` (focus, peer-refresh conflict preservation, Unicode search, cookie retry).
- **Notable gaps & risks:**
  1. **Cross-OS locking divergence:** `src/services/browser/lease.py:100-125,176-182` uses `msvcrt.locking` on Windows vs. `fcntl.flock` / Firefox POSIX `fcntl.lockf` on POSIX. Record-lock tests (`tests/test_core_manager.py:683`) skip on Windows.
  2. **Cookie export/import (`cookie_tool.py`) never live-tested in CI:** requires a fetched Camoufox subprocess holding `BrowserLauncher.exclusive(name)` (`CLAUDE.md:45`).
  3. **GeoCheck (`src/services/proxy/geo_check.py:98,317-328,417-431`):** live HTTP calls to external IP lookup services with tight timeouts `(1.5, 2.5)` and background thread abandonment on dead proxies. Unit tests mock network responses; real behavior through dead proxies, SOCKS5 auth, and loopback **VPN Tunnel** proxies is unverified in CI.
  4. **ZIP transfer + PR #115 interaction:** PR #115 strips `tunnel_id` (`None`) on both `export_to_zip` and `import_from_zip` (`src/services/profile/transfer.py`, diff vs `main`), preventing WireGuard bindings from leaking in ZIPs. Re-import behavior when a **Profile** originally used a proxy vs. **VPN Tunnel** needs live smoke verification.
  5. **Hardcoded platform path constant:** `src/services/browser/cores.py:92` contains a hardcoded macOS external-volume path constant (non-portable across machines/OSes; noted here without printing the literal path).
  6. **Manual-only API E2E:** `tests/e2e/api_e2e.py`, `panel_e2e.py` (`tests/e2e/README.md`) are excluded from CI.

### Pillar 2: Anti-detect Browser & Browser Core
*(Camoufox v159, Chrome/Fury/fingerprint-chromium, fingerprint/geo/locale/tabs, async core staging & 158→159 migration, anti-CDP/stealth)*

- **Strong automated base:** `tests/test_core_manager.py` (73 tests), `tests/test_launcher.py` (40), `tests/test_fingerprint.py` (6), `tests/test_batch3_anti_cdp_stealth.py` (10), `chrome_engine/tests/test_fury_adapter.py` (30), `chrome_engine/tests/test_fury_nocdp_widevine.py` (36), `chrome_engine/tests/test_browser.py` (25). Async core staging & legacy `158→159` migration landed in `c7ac0ed` (#117); live Fury vs. Camoufox editor hints landed in `3f1544d` (#119).
- **Notable gaps & risks:**
  1. **Browser Core OS availability matrix is uneven:**
     - `CAMOUFOX_VERSION = "159.0-beta.48"` ships pinned assets for `macos`, `windows-x64`, `linux-x64` (`src/services/browser/cores.py:62-87`).
     - `FURY_159_VERSION = "159.0.8154.59"` ships `windows-x64` and `macos` **only — no `linux-x64` asset** — and keeps `activation_blocked_reason` set pending Wave 3 signoff (`chrome_engine/release.py:124-149`).
     - `FURY_158_VERSION = "158.0.8127.89"` is `macos` arm64 **only** (`chrome_engine/release.py:111-122`).
     - Only `LEGACY_148_VERSION = "148.0.7778.215"` covers all 3 OSes (`chrome_engine/release.py:104-109`).
  2. **Windows Core apply/prune is disabled:** `src/services/browser/cores.py:867,1236,1609` blocks activation and pruning on Windows until private backup ACL verification exists (41 tests skipped on Windows).
  3. **Known upstream/design shortcuts documented in code:**
     - `chrome_engine/engine.py:627` — Playwright `1.62` discards `loop.create_task(Connection.run())` (also explains why `83d8e2e` pins Playwright `<1.63`).
     - `chrome_engine/engine.py:1075,1281` — No-CDP Fury lacks `chrome://settings/searchEngines` bootstrap and inherits host OS `prefers-color-scheme`.
     - `chrome_engine/engine.py:1724` — native WebGPU fails closed for service/cross-realm workers.
     - `chrome_engine/engine.py:1876` — pre-027 CDP `Emulation.setLocaleOverride` leaves a ~5–20 ms `en-US` window on renderer-singleton swaps / cross-origin `noopener` boots.
     - `chrome_engine/engine.py:124` — IPv4-only proxy egress pinned; dual-stack WAN IPv6 proxy egress unverified.
     - `chrome_engine/fury.py:1250` — FD-5 v0.7.5 lacks `colorGamut` / `isInternal` keys.
     - `chrome_engine/stealth.py:241`, `chrome_engine/persona.py:30,1038` — active workarounds referencing upstream `fingerprint-chromium#100`.
     - `src/services/browser/gpu_probe.py:15` — calibrated only for the tested M4/macOS/core pair.
  4. **Real-browser stealth/lifecycle coverage is offline in CI:** `fp-audit.yml` has 0 runs, `tests/test_fury_phase2_e2e.py` (9 tests) requires macOS arm64 + pinned archive, and `tests/test_fury_windows_live.py` (4 tests) requires `RONC_LIVE_WINDOWS_FURY=1`. `tests/e2e/detection_e2e.py` and `control_e2e.py` are manual only.

### Pillar 3: Built-in VPN Tunnels (PR #115 `ronc/feat/vpn-tunnels`)
*(`usque` v5.0.0 WARP + `wireproxy` v1.1.3 WireGuard `.conf`, binary install/integrity, lifecycle cleanup, error/fallback paths)*

- **Strong automated base:** `tests/test_tunnels.py` (45 tests, 2,957 LOC) + `tests/test_tunnels_e2e.py` (1 Playwright Chromium UI test, 233 LOC). Recent fixes in PR #115 hardened shutdown ordering (`eb42141`: `browser_launcher.shutdown_all()` before `tunnel_manager.shutdown_all()`), warming session ownership checks (`acb4d1d`, `6e5a6b8`), launch snapshot verification (`e6358b0`, `c052e11`, `91d2b55`), and `VaultSecurityMiddleware` headers on `/api/v1/tunnels` (`src/api/guard.py`).
- **Merge compatibility:** Clean (`3e56ab064a825af5425ed6a336126f478cba554d`). Only `.github/dependabot.yml` changed on `ronc/main` after PR #115's merge commit `2e3656b`.
- **Notable gaps & risks:**
  1. **Zero real-binary execution in CI:** `tests/test_tunnels.py:278` uses `#!/bin/sh` stub binaries and skips on Windows. Neither `usque` v5.0.0 nor `wireproxy` v1.1.3 is ever downloaded, SHA-256-verified against GitHub Releases, registered (WARP), or run against a live endpoint in CI.
  2. **UI E2E silently skips in `ci.yml`:** `tests/test_tunnels_e2e.py:37` skips when Playwright Chromium is absent; `web-e2e.yml` does not run `pytest` or any tunnels `.e2e.ts` spec.
  3. **Windows ARM64 emulation fallback:** `src/services/tunnels/binaries.py:127-128` pins `wireproxy` `windows-arm64` to `wireproxy_windows_amd64.tar.gz` (x64 binary under Windows emulation) — unverified on real ARM64 Windows hardware.
  4. **Parent-exit / orphan cleanup differs by OS:** POSIX uses a parent-pipe watchdog shell wrapper (`manager.py:83-97`, tested by `test_tunnels.py:951`, skipped on Windows); Windows uses a Win32 Job Object (`manager.py:104-175`, tested by `test_tunnels.py:1299`, skipped on POSIX). Actual kill/reap behavior with **real** `usque`/`wireproxy` processes (including on `SIGKILL` / desktop window close) is untested.
  5. **Tunnel → browser loopback proxy handoff:** `src/services/browser/launcher.py` replaces `spawn_profile.proxy` with `effective_proxy` (`127.0.0.1:<port>`). This means Camoufox, Chrome (`proxy_bridge.py`), GeoIP/timezone/locale auto-detection, and WebRTC leak guards must all be smoke-tested over live `usque` and `wireproxy` loopback endpoints.
  6. **WARP registration/ToS & rate limits:** `start_warp` enforces `accept_tos=True` and uses `_WARP_REGISTER_TIMEOUT = 30.0` / `_WARP_START_TIMEOUT = 10.0` (`manager.py:71-73,774-857`); live Cloudflare Anycast endpoint behavior, captchas/throttling, and restart persistence of `warp_config_file` are unverified by CI.

### Pillar 4: Secrets Vault & 2FA Vault
*(Secrets Vault, 2FA Vault, pairing, QR decode, X25519 Recovery Key, Safe Archive Reset, autofill, auto-lock & clipboard auto-clear, desktop `pywebview` clipboard bridge)*

- **Strong automated base:** `tests/test_secrets_vault.py` (56 tests), `tests/test_totp_vault.py` (20), `tests/test_vault_api.py` (85, 9,727 LOC), `tests/test_vault_desktop.py` (18), and `tests/test_vault_live_e2e.py` (33 opt-in tests, 4,511 LOC). Recent PRs fixed AB-BA store-lease deadlock (`034f982`, #107), QR drop/paste false lock (`2f203ba`, #109), X25519 Recovery Key & Safe Archive Reset (`6466c4d`, #113), and `pywebview` clipboard bridge (`637abf6`, #118).
- **Notable gaps & risks:**
  1. **Native clipboard bridge is macOS-only:** `src/webview_app.py:322-323,354-405` returns `{"supported": False, "ok": False}` from `clipboard_write` and `clipboard_clear_if_matches` when `sys.platform != "darwin"`. On Windows/Linux `pywebview`, `src/web/index.html:4647-4657,9794-9820` falls back to Web clipboard — **no OS concealed/transient pasteboard markers** and **no `_cleanup_clipboard()` wipe on window close**.
  2. **QR decode diverges across OSes:** `src/utils/qr_decode.py:171,230` limits `_try_macos_vision()` and `decode_qr_from_clipboard_macos()` to macOS. Windows/Linux depend entirely on `zxing-cpp>=2.2.0` + `Pillow>=10.4.0` (`requirements.txt:12-13`, conditional on `sys_platform != "darwin"`), with no live WebView2/WebKitGTK drop/paste test in CI.
  3. **Live Vault E2E is completely absent from CI:** all 33 tests in `tests/test_vault_live_e2e.py` skip unless `RONC_LIVE_E2E=1`, and there is no `.e2e.ts` Vault/2FA spec in `web-e2e.yml`.
  4. **GTK `pywebview` FileChooser shortcut:** `src/webview_app.py:252` notes `pywebview 6.2.1` GTK `FileChooser` lacks `do-overwrite-confirmation` (tracked upstream in `r0x0r/pywebview#1912`).
  5. **In-memory cancel tombstone cap:** `src/services/vault/coordinator.py:698` uses an in-memory 64-tombstone LRU that resets on restart (relevant to concurrent cancel/reload races).
  6. **POSIX-only permission/symlink checks skipped on Windows:** `tests/test_vault_api.py:9671`, `tests/test_secrets_vault.py` (4 sites), and `src/services/vault/coordinator.py:2791,2825` skip POSIX mode/symlink checks on `nt`.

---

## 4. Cross-OS Blind-Spot Matrix

| Area | macOS | Windows | Linux |
| --- | --- | --- | --- |
| **CI Unit Tests (`ci.yml`)** | `macos-latest` Py 3.12 only | `windows-latest` Py 3.12; **41 ACL skips + ~31 POSIX stub/signal skips** | `ubuntu-latest` Py 3.12 only |
| **Web E2E (`web-e2e.yml`)** | Not run | Not run | `ubuntu-latest` (4 specs only; no Vault/Tunnels/Cores) |
| **FP Audit (`fp-audit.yml`)** | Supported (`macos-15`), **0 runs** | Supported (`windows-latest`), **0 runs** | **Not in `os_matrix`** |
| **Browser Cores (`cores.py` / `release.py`)** | Camoufox 159 + Fury 158/159 + Legacy 148 | Camoufox 159 + Fury 159 + Legacy 148; **Core apply/prune blocked (ACL)** | Camoufox 159 + Legacy 148 (**no Fury 158/159 asset**) |
| **VPN Tunnels (PR #115)** | Stub tests only; real `usque`/`wireproxy` untested | Job Object unit test only; stub lifecycle & watchdog skipped; `windows-arm64` runs x64 `wireproxy` | Stub tests only; real `usque`/`wireproxy` untested |
| **Vault Clipboard (`webview_app.py`)** | Native `NSPasteboard` concealed + close-wipe (`test_vault_live_e2e.py:655` skipped in CI) | **Web clipboard fallback only** (no concealed marker, no close-wipe) | **Web clipboard fallback only** (no concealed marker, no close-wipe) |
| **2FA QR Decode (`qr_decode.py`)** | `zxing`/`cv2`/`pyzbar` or Vision + clipboard JXA | `zxing-cpp` + `Pillow` only (no clipboard image JXA) | `zxing-cpp` + `Pillow` only (no clipboard image JXA) |
| **Desktop Shell (`pywebview`)** | WKWebView (manual smoke) | Edge WebView2 fallback check (`webview_app.py:468`) untested live in CI | WebKitGTK / Xvfb (`pywebview#1912` overwrite warning shortcut) |

---

## 5. Prioritized Live-Smoke Targets for Go/No-Go Grilling Tickets

### Ticket [#130](https://github.com/chunganhhao/RonC-Profile/issues/130) — Built-in VPN Tunnels (PR #115)
1. **Real binary install & SHA-256 verification** of both `usque` v5.0.0 and `wireproxy` v1.1.3 on macOS, Windows (incl. x64/ARM64 note), and Linux.
2. **Quick Free VPN (WARP) live cycle:** explicit ToS gate → `register` within 30 s → `http-proxy` start within 10 s → real external exit-IP check → stop → restart reusing persisted config.
3. **Per-Profile WireGuard live cycle:** import dummy/lab `.conf` → confirm private key never appears in UI/API/422/ZIP export → launch Camoufox & Chrome **Profiles** concurrently on distinct ports → verify isolated exit IPs and automatic teardown on close and app exit.
4. **Hard crash / orphan cleanup:** `SIGKILL` (POSIX) and forced process kill (Windows Job Object) leave zero lingering `usque`/`wireproxy` listeners.
5. **Cross-pillar check:** confirm `GeoCheck`/timezone/locale auto-detection and WebRTC leak prevention work through loopback `127.0.0.1:<port>` tunnel proxies (and verify `test_tunnels_e2e.py` passes when Playwright Chromium is installed).

### Ticket [#131](https://github.com/chunganhhao/RonC-Profile/issues/131) — Profile Management & Data Integrity
1. **3-OS concurrent store locking & crash recovery:** rapid create/update/bulk/delete across API + Web panel; verify stale lock recovery on Windows (`msvcrt`), macOS, and Linux (`fcntl`).
2. **Cookie export/import round-trip** via real Camoufox `cookie_tool.py` on a stopped **Profile**, plus `ProfileBusyError` refusal when running.
3. **ZIP export/import integrity:** confirm `tunnel_id` is stripped, proxy credentials survive (or fail closed cleanly on invalid format), and profile data survives round-trip on Windows/macOS/Linux.
4. **Live GeoCheck under adverse network:** valid proxy, dead proxy (verify no UI/thread hang), auth proxy, and **VPN Tunnel** loopback proxy.
5. **Desktop & Web parity:** execute `tests/e2e/api_e2e.py` and `panel_e2e.py` against scratch data dirs on each OS.

### Ticket [#132](https://github.com/chunganhhao/RonC-Profile/issues/132) — Anti-detect Browser & Browser Core Manager
1. **Run `fp-audit.yml` for the first time** on `windows-latest` and `macos-15` (both `camoufox,chrome`, `same-os,cross-os,dpr-lifecycle`), and execute Linux Camoufox 159 + Legacy 148 smoke manually (since Linux is absent from `fp-audit.yml` and has no Fury 159 build).
2. **Async core staging & `158→159` migration:** test `stage/start` → cancel → resume → `backup_and_apply` on macOS/Linux, verifying no WKWebView 60 s timeout; explicitly decide release policy for **Windows Core apply/prune ACL block** and **Fury 159 Wave 3 activation block**.
3. **Windows live Fury 159:** run `RONC_LIVE_WINDOWS_FURY=1 pytest tests/test_fury_windows_live.py -v -s` on Windows VM.
4. **Tab snapshot & relaunch:** confirm Camoufox & Chrome persist/reopen tabs (without wiping on last-tab close) and clean up subprocesses on `SIGTERM`/window close.
5. **Locale/color-scheme/WebGPU edge checks:** verify known shortcuts (`engine.py:1281,1724,1876`) match release-readiness expectations (and decide whether to add Python `3.10` back to `ci.yml` or bump `requires-python` to `>=3.12`).

### Ticket [#133](https://github.com/chunganhhao/RonC-Profile/issues/133) — Secrets Vault & 2FA Vault
1. **Run `RONC_LIVE_E2E=1 pytest tests/test_vault_live_e2e.py`** across macOS (including `test_live_r15_macos_appkit_pasteboard_concealed_and_transient`), Windows, and Linux.
2. **Windows/Linux clipboard safety decision:** verify fallback Web clipboard behavior on WebView2 (Windows) and WebKitGTK (Linux); confirm whether missing OS concealed markers and window-close wipe are P1 blockers or documented V1 limitations.
3. **QR decode smoke on Windows/Linux (`zxing-cpp` + `Pillow`):** test drag-and-drop, file picker, and paste of QR PNGs without `BarcodeDetector`; confirm macOS Vision + clipboard QR path on macOS.
4. **End-to-end Recovery Key & Safe Archive Reset:** pair **Secrets Vault** + **2FA Vault** → generate X25519 Recovery Key → corrupt/forget password → recover & Safe Archive Reset → confirm `reset_unverified` / `reset_pending` UX behaves cleanly.
5. **Auto-lock, clipboard auto-clear & autofill** inside live Camoufox and Chrome **Profiles** across all 3 OSes, plus GTK save-overwrite warning behavior on Linux `pywebview 6.2.1`.
