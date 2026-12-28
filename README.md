<div align="center">
  <img src="src/assets/icon.png" width="112" alt="RonC Profile logo" />
  <h1>RonC Profile</h1>
  <p><strong>Free, open-source manager for anti-detect browser profiles</strong></p>
  <p>Per-profile device fingerprint, cookies and proxy · Two engines: Camoufox/Camoucat (Firefox) and Chrome (Fury / fingerprint-chromium) · English and Vietnamese UI · REST API and MCP for automation</p>

  <p>
    <a href="https://github.com/chunganhhao/RonC-Profile/actions/workflows/ci.yml"><img src="https://github.com/chunganhhao/RonC-Profile/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
    <a href="https://github.com/chunganhhao/RonC-Profile/releases/latest"><img src="https://img.shields.io/github/v/release/chunganhhao/RonC-Profile" alt="Release" /></a>
    <img src="https://img.shields.io/badge/python-3.10%2B-blue" alt="Python 3.10+" />
    <img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey" alt="Windows | macOS | Linux" />
    <a href="LICENSE"><img src="https://img.shields.io/github/license/chunganhhao/RonC-Profile" alt="MIT License" /></a>
  </p>

  <p>English · <a href="README.vi.md">Tiếng Việt</a></p>
  <p>
    <a href="#quick-start">Quick start</a> ·
    <a href="#features">Features</a> ·
    <a href="#rest-api">REST API</a> ·
    <a href="#mcp-let-ai-agents-drive-the-browser">MCP</a> ·
    <a href="#contributing">Contributing</a>
  </p>
</div>

![RonC Profile](docs/images/en/main.png)

RonC Profile manages anti-detect browser profiles: each profile is a separate identity with its own device fingerprint, cookies, proxy, timezone and locale. The default browser runs on **Camoufox / Camoucat** ([camoucat](https://github.com/daijro/camoucat) + [camoucore](https://github.com/CamouBrowser/camoucore), Firefox 159) that spoofs fingerprints at the engine level; a Chrome engine powered by [Fury](https://github.com/furyteamtop/fury-antidetect-browser) (Chromium 158 default on macOS Apple Silicon, 159 staged) and [fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium) (Chromium 148, Windows/Linux and legacy) is also available. It is a self-hosted alternative, on your machine or a VPS, to paid anti-detect browsers such as GoLogin, GPM or MoreLogin.

> [!NOTE]
> RonC Profile is forked from [FoxProfile](https://github.com/chienbm98/foxprofile) by [chienbm98](https://github.com/chienbm98) (MIT License). Original authorship, copyright notices, and MIT license terms are preserved; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for all upstream sources and third-party licenses. Configuration keys (`FOXPROFILE_*`), data paths, and the `origin` remote remain compatible.

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Unified Vault](#unified-vault)
- [Timezone, locale and Check IP](#timezone-locale-and-check-ip)
- [Server mode and web panel](#server-mode-and-web-panel)
- [MCP: let AI agents drive the browser](#mcp-let-ai-agents-drive-the-browser)
- [Chrome engine](#chrome-engine)
- [Safe core management](#safe-core-management)
- [Cookies and fingerprints](#cookies-and-fingerprints)
- [Configuration](#configuration)
- [REST API](#rest-api)
- [Development](#development)
- [Contributing](#contributing)
- [Responsible use](#responsible-use)
- [License](#license)
- [Acknowledgements](#acknowledgements)

## Features

- **Persistent per-profile fingerprint.** The first launch generates a device (screen, GPU, CPU cores, fonts, canvas/audio noise) and stores it; later launches reuse the same device. Generate a new one on demand.
- **Two engines.** Camoufox/Camoucat (Firefox 159, default) or Chrome ([Fury](https://github.com/furyteamtop/fury-antidetect-browser) 158 default on macOS Apple Silicon / 159 staged; [fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium) 148 on Windows and Linux), chosen when the profile is created. The Chrome build is downloaded automatically when needed.
- **Sessions that stick.** History, cookies and logins live in the profile directory; the tabs that were open are reopened on the next launch.
- **Per-profile proxy**: HTTP/HTTPS/SOCKS4/SOCKS5, with or without auth, including the `host:port:user:pass` format, plus a proxy checker.
- **Timezone and locale** follow the exit IP or can be pinned per profile. **Check IP** compares the exit IP across Cloudflare, ipinfo and ip-api and warns about country/timezone mismatches and datacenter IPs.
- **Cookie export/import** as Cookie-Editor / EditThisCookie JSON (GoLogin, GPM, Multilogin, the Cookie-Editor extension) and Netscape `cookies.txt` (yt-dlp, curl, wget).
- **Profile export/import** as ZIP, with or without browser data, to move profiles between machines. The fingerprint always travels with the profile.
- **A profile table built for scanning**: every row shows the engine, the emulated device, the proxy (credentials hidden), timezone/locale and the state. States are clearly distinguished by badge and colour: an emerald Running badge with the launch time means active, a muted starting/stopped label means idle or launching, and a red-bordered Failed badge indicates launch failure.
- **Filters and search**: filter by running, with/without proxy and Chrome engine (with counts); search by name or proxy.
- **Bulk actions**: launch, stop or delete many profiles at once.
- **MCP server** so AI agents (Claude, Cursor...) can launch profiles, browse, click, type and take screenshots.
- **Server mode + web panel** for VPS deployments: manage profiles and view their screens remotely, protected by a token.
- **REST API** with Swagger docs for scripting.
- **English** (default) and Vietnamese UI, switchable inside the app. Fonts are bundled, no network needed.

## Requirements

- Python 3.10+
- Windows, macOS or Linux (CI tests all three)
- A few hundred MB of free disk space for Camoufox and the GeoIP database, plus ~140-190 MB for the Chrome engine if you use it

## Quick start

```bash
git clone https://github.com/chunganhhao/RonC-Profile.git
cd RonC-Profile

python -m venv .venv
.venv\Scripts\activate          # Windows
source .venv/bin/activate       # Linux/macOS

pip install -r requirements.txt
python -m camoucat fetch
```

`camoucat fetch` downloads the Camoucat browser (a few hundred MB) from the Camoucat GitHub releases. The first profile launch also downloads a GeoIP database (~50 MB).

Run the app:

```bash
python -m src.webview_app   # New native WebView desktop window (Obra UI + live remote viewer)
python -m src.main          # Desktop window (pywebview, or Chromium --app / browser fallback)
```

- **macOS 1-click:** double-click `run_ronc_profile.command` (prefers `.venv` and launches `src.webview_app` directly, falling back automatically to a Chromium `--app` window or default browser when `pywebview` is not installed).
- **Windows 1-click:** double-click `run_ronc_profile.bat` (launches `pywebview` WebView2, falling back automatically to a Chromium `--app` window or default browser when WebView2 is absent; legacy `--webview` is still accepted).
- **Desktop shortcut & app icon (macOS / Windows / Linux):** run `python -m src.desktop_shortcut` once to install the native **RonC Profile** launcher with the RC icon into Applications, Start Menu/Desktop, or Linux app menu (including Wayland).

The desktop app (`src.webview_app` / `src.main`) serves the API on a random free loopback port (override with `--port`), while server mode (`src.server`) defaults to `http://127.0.0.1:8000`; API docs are at `/docs`. Set `FOXPROFILE_LANG=vi` for the Vietnamese UI.

## Unified Vault

Run `python -m src.webview_app` (or `python -m src.main`) and select **Vault** for logins, API keys, secure notes and linked 2FA. Pass `--browser` to open directly in a Chromium `--app` window or your default browser.

1. **Set up or upgrade.** Before upgrading, close all clients and make a protected offline copy of your old `totp_vault.json` (it may contain plaintext secrets). If prompted, enter the existing 2FA password. A legacy 6–7 character password works for verification only. Choose and confirm a strong Master Password (at least 8 characters), then select **Initialize Vault**. Check your accounts before linking a login to a 2FA entry. After pairing, keep `secrets_vault.json`, `totp_vault.json` and the hidden `.ronc_vault_paired.json` together. Never mix files from different snapshots.
2. **Lock when leaving.** Use **Lock**, not just the back button. **Settings** controls idle auto-lock (default: 15 minutes). The panel tries to clear the last copied value after 30 seconds if it still matches. Clipboard permissions or closing the app can prevent cleanup.
3. **Back up.** In **Backup → Export**, leave **Include 2FA Vault** checked to carry linked codes to a new vault. Choose a separate strong backup passphrase (at least 8 characters) and store it separately from the file. Click **Export Backup**, finish saving and verify that the `.roncvault.json` file exists and is not empty. The displayed filename alone does not confirm a save.
4. **Restore.** Restore merges entries; it does not roll the vault back. Back up an existing destination first. Initialize or unlock the destination with its own Master Password. In **Backup → Restore**, select the file, enter the **backup passphrase** and click **Preview Restore**. Check `items_to_import` and `totp_to_import`. Stop if `conflicts` or `unresolved` is unexpected. Keep `reject` unless you deliberately want to retain both conflicting 2FA entries (`keep_both`). Preview again after changes, then click **Restore Backup**. Lock and reopen to verify the account and linked 2FA. Do not press **Next +1** to check HOTP: it advances the counter.

## Timezone, locale and Check IP

By default, every launch looks up the exit IP (through the profile's proxy) and sets the timezone, locale and geolocation from it, on both engines; Camoufox also reports that IP over WebRTC. Worth knowing:

- **The automatic locale is picked once per country and then kept.** The first launch from a country draws it weighted by how many people speak each language there (a French IP gives `fr-FR` roughly 60% of the time, `en-FR`, `es-FR`… otherwise), and the profile keeps that locale on every later launch until its proxy moves to another country. Pin the locale if you want a specific one. "New fingerprint" also forgets the kept locale.
- **GeoIP databases disagree.** Cloudflare may place an IP in one country and Google in another, and Camoufox may pick a same-offset timezone with a different name (a Vietnamese IP gets `Asia/Bangkok` rather than `Asia/Ho_Chi_Minh`).
- **Datacenter IPs get captchas** whatever the browser looks like. For Cloudflare-protected sites a residential or mobile proxy matters more than any other setting.

![Create profile dialog](docs/images/en/profile-dialog.png)

The profile dialog has **Timezone** (IANA name, e.g. `Asia/Ho_Chi_Minh`) and **Locale** (e.g. `vi-VN`) fields; blank means follow the IP. **Check IP** resolves the exit IP through the proxy, compares it with Cloudflare, ipinfo and ip-api, and warns about country or timezone mismatches, datacenter IPs and proxies that leave over different IPv4/IPv6 addresses. Run from a profile (API or MCP `check_profile_ip`), it also shows the locale that profile keeps.

## Server mode and web panel

No desktop window: API + web panel only, browsers run hidden. Suited to a VPS.

```bash
python -m src.server                     # http://127.0.0.1:8000
python -m src.server --host 0.0.0.0      # exposed: FOXPROFILE_API_TOKEN is required
```

Open `http://<host>:8000/` for the **web panel**: the same profile table, filters and bulk actions as the desktop app; create, edit, launch and stop profiles, move cookies, and **view a profile's screen remotely**. Click on the screenshot and type to log in or solve a captcha even when the browser runs hidden on a server.

| Web panel | Remote screen view |
| --- | --- |
| ![Web panel](docs/images/en/panel.png) | ![Remote screen view](docs/images/en/panel-viewer.png) |

**Security:** when listening on anything but `127.0.0.1`, the server **refuses to start** without `FOXPROFILE_API_TOKEN` (24+ characters). The panel, the REST API and MCP share that token.

```bash
# Generate a random token
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

On a VPS, put the server behind an HTTPS reverse proxy (Caddy, Nginx) so the token is never sent in clear text. On a display-less Linux box, `FOXPROFILE_HEADLESS=virtual` (needs `xvfb`) runs browsers on a virtual display, which is harder to detect than plain headless.

Full deployment guide (Ubuntu, systemd, nginx, HTTPS): [docs/DEPLOY.md](docs/DEPLOY.md).

## MCP: let AI agents drive the browser

RonC Profile ships an MCP server so Claude Code, Claude Desktop, Cursor, VS Code and others can manage profiles and act on pages: navigate, read, click, type, screenshot.

**Quickest:** click **Connect AI (MCP)** in the left sidebar of the desktop app or the web panel. It generates ready-to-paste configs for each AI app with your address and token.

![Connect AI (MCP)](docs/images/en/mcp-guide.png)

MCP is served over HTTP at `/mcp` on RonC Profile's own port, so it also works when RonC Profile runs on a VPS:

```bash
# Claude Code
claude mcp add --transport http ronc-profile http://127.0.0.1:8000/mcp
# Server with a token:
claude mcp add --transport http ronc-profile https://your-vps.example.com/mcp --header "Authorization: Bearer <token>"
```

```jsonc
// Cursor: ~/.cursor/mcp.json
{ "mcpServers": { "ronc-profile": { "url": "http://127.0.0.1:8000/mcp" } } }
```

Claude Desktop only launches local MCP servers: use `ronc_profile_mcp.py` on the same machine, or the `npx mcp-remote` bridge from another one. The Connect AI dialog generates both.

Then just ask, e.g. *"Open profile tiktok-us-02, go to tiktok.com and send me a screenshot"*.

| Group | Tools |
| --- | --- |
| Profiles | `list_profiles`, `get_profile`, `create_profile`, `update_profile`, `launch_profile`, `stop_profile`, `running_profiles` |
| Cookies & fingerprints | `export_cookies`, `import_cookies`, `get_fingerprint`, `reset_fingerprint`, `check_proxy`, `check_profile_ip` |
| Page | `browser_navigate`, `browser_back`, `browser_snapshot`, `browser_get_text`, `browser_click`, `browser_click_at`, `browser_type`, `browser_press`, `browser_wait_for`, `browser_screenshot`, `browser_evaluate` |
| Tabs | `browser_tabs`, `browser_tab_new`, `browser_tab_select`, `browser_tab_close` |

There is deliberately **no** delete tool, so an agent cannot wipe an account's cookies by mistake. Only `http`, `https` and `about:blank` can be opened; `file://` and `about:config` are blocked.

## Chrome engine

Safety limits: cross-OS personas are refused by default because native worker WebGPU can expose the host GPU. The explicit Python `allow_unsupported` option is for diagnostics, not protection. Same-OS use is not an anonymity guarantee: the pinned native core still has known canvas-noise and worker-CSP defects pending a verified rebuilt core. Do not use it for sensitive accounts based only on passing unit tests.

New Chrome profiles initialize Google search through Chromium's own settings editor. Existing search choices are not overwritten; use `chrome://settings/searchEngines` to change an existing profile manually. No search suggestions provider is enabled by this initialization.

Besides Camoufox (Firefox), a profile can run on the **Chrome** engine: a Chromium build with fingerprint spoofing patched in C++ ([Fury](https://github.com/furyteamtop/fury-antidetect-browser) 158, AGPL-3.0, default on macOS Apple Silicon; and [fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium) 148, BSD-3-Clause, for Windows/Linux and legacy). Pick it in **Engine** when creating a profile; it cannot be changed afterwards. The browser build (~110-190 MB depending on the OS, fetched from upstream GitHub releases and verified by SHA-256) is downloaded in the background as soon as the first Chrome profile is created, or on launch if it is still missing; progress shows in the log. To fetch it ahead of time: `python -m chrome_engine fetch`.

Pick the OS of the machine running RonC Profile: a persona of another OS leaks the machine's fonts, and a Linux persona on Windows/macOS is refused because WebGL reveals the real GPU. Supported: Windows x64, macOS Apple Silicon, Linux x64 (fewer tests on real hardware so far). Details and test results: [chrome_engine/README.md](chrome_engine/README.md).

Known limitations:

- **Fonts come from the machine.** A persona of another OS shows the machine's fonts, which is why it should use the machine's OS. A macOS host also gives a Windows persona 0px overlay scrollbars.
- **A visible window reports the real monitor size.** fingerprint-chromium 148 ignores its screen-size switches, so profiles on one machine share that screen size; hidden (headless) browsers report 1920x1080.
- **No Widevine.** The build is based on ungoogled-chromium, so DRM video (streaming services) does not play, and a page can check for it.
- **It trails the current Chrome by a few versions.** RonC Profile pins fingerprint-chromium 148 because 150 crashes when a page draws emoji on a canvas.
- **WebRTC behind a proxy sends no UDP at all**, the same policy as the WebRTC Leak Prevent extension: no address leaks, but WebRTC calls only work through a TURN server over TCP.

## Safe core management

Open **Browser cores** in the desktop or web sidebar. Inventory is read-only. Explicit downloads use an approved version list and SHA-256 verification, in a separate staging cache; no automatic activation or arbitrary `latest`/URL installs.

Applying requires a **stopped profile**, a staged core of the **same engine**, and separate **local backup** and **apply** confirmations. The app verifies the private backup before changing only the profile's future `core_version` binding. It never launches the browser or resets its device identity. Busy profiles, native browser lock artifacts, concurrent data/metadata changes, missing recovery runtime, and downgrades are refused. Existing profiles are not modified by opening this feature.

Backups contain account/session data: never commit or upload them. Defaults are local `core-backups` beside the engine cache (0700 directories, 0600 archives/manifests on POSIX). `FOXPROFILE_CORE_HOME` and `FOXPROFILE_CORE_BACKUP_HOME` can relocate staging and backups, but not into profile data/active core caches. Recovery needs the **old data snapshot and matching old runtime**; automatic restore is intentionally not provided. The allowlist is reviewed, not necessarily upstream-latest. Camoufox/Camoucat staging currently supports the reviewed macOS arm64 asset and paired library stack only. Bound profiles fail closed when the approved core/runtime is missing rather than silently falling back.

Windows currently supports inventory/staging only: Apply fails closed until private backup ACL verification is implemented. POSIX chmod checks are not treated as Windows ACL checks.

## Cookies and fingerprints

![Cookies & fingerprint](docs/images/en/cookies.png)

Click the cookie button on a profile row to open **Cookies & fingerprint**. **The profile's browser must be stopped**: RonC Profile opens the profile headless to read and write cookies.

- Imported session cookies are given a one-year lifetime; otherwise the browser would discard them when it closes.
- "New fingerprint" deletes the stored fingerprint so the next launch presents a different device. Changing a profile's OS also regenerates it.

## Configuration

Everything is optional. To override defaults, copy `.env.example` to `.env`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `FOXPROFILE_LANG` | `en` | UI language: `en` or `vi` |
| `FOXPROFILE_PROFILES_FILE` | `profiles.json` | Profile list file |
| `FOXPROFILE_PREFERENCES_FILE` | `preferences.json` | Desktop app choices kept across restarts: language, theme, accent, rows per page, window size and position |
| `FOXPROFILE_DATA_DIR` | `camoufox_data` | Data directory, one subdirectory per profile |
| `FOXPROFILE_LOG_DIR` | `logs` | Log directory |
| `FOXPROFILE_LOG_LEVEL` | `INFO` | Log level |
| `FOXPROFILE_PROXY_TIMEOUT` | `10` | Proxy check timeout (seconds) |
| `FOXPROFILE_LAUNCH_TIMEOUT` | `90` | How long the API waits for a browser to finish launching (seconds) |
| `FOXPROFILE_HEADLESS` | `false` (`true` in server mode) | Hidden browsers: `true`, `false` or `virtual` (Linux + Xvfb) |
| `FOXPROFILE_RESTORE_TABS` | `true` | Reopen the tabs from the previous run |
| `FOXPROFILE_API_TOKEN` | *(empty)* | Token for the API, web panel and MCP. Required when the API listens beyond `127.0.0.1` |
| `FOXPROFILE_API_HOST` | `127.0.0.1` | API host |
| `FOXPROFILE_API_PORT` | `8000` | API port |

### Proxy format

`host:port`, `http://host:port`, `https://...`, `socks4://...`, `socks5://...`, optionally with `user:pass@`. The provider format `host:port:user:pass` works too. Blank means a direct connection.

### Data layout

```text
profiles.json                                  profile list (name, engine, proxy, OS, timezone, locale)
camoufox_data/<profile>/                       browser data: cookies, history, localStorage
camoufox_data/<profile>/fingerprint.json       device fingerprint (Camoufox engine)
camoufox_data/<profile>/chrome_persona.json    device fingerprint (Chrome engine)
camoufox_data/<profile>/tabs.json              tabs to reopen on next launch
logs/foxprofile_YYYYMMDD.log                   daily log
```

> [!WARNING]
> `camoufox_data/` holds the login cookies of every account. Never commit or share it.

## REST API

Prefix `/api/v1`. The full reference is at `/docs` while the app is running.

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Health check |
| `GET` / `POST` | `/profiles` | List / create profiles |
| `GET` / `PATCH` / `DELETE` | `/profiles/{name}` | Read / update / delete a profile (`engine` cannot change) |
| `GET` | `/profiles/{name}/data-dir` | Path of the profile's data directory |
| `POST` | `/profiles/{name}/export` | Export a profile to ZIP |
| `POST` | `/profiles/import` | Import a profile from ZIP |
| `GET` | `/profiles/{name}/cookies?format=json\|netscape` | Export cookies |
| `POST` | `/profiles/{name}/cookies` | Import cookies (`{"content": "<JSON or cookies.txt>"}`) |
| `GET` / `DELETE` | `/profiles/{name}/fingerprint` | Show / generate a new fingerprint |
| `GET` | `/profiles/{name}/ip-check` | Where Cloudflare/ipinfo/ip-api place the profile's exit IP, with mismatch warnings |
| `GET` | `/browser` | Running profiles |
| `GET` | `/browser/{name}/status` | Whether the profile is running |
| `POST` | `/browser/{name}/launch` | Launch and wait until ready or failed (409 if already running or busy) |
| `POST` | `/browser/{name}/stop` | Stop |
| `POST` | `/proxy/check` | Check a proxy |
| `POST` | `/proxy/geo-check` | Same as `ip-check` for an unsaved `{proxy, timezone, locale}` |
| `POST` | `/browser/{name}/page/navigate` · `back` | Open a URL in the active tab, go back |
| `GET` | `/browser/{name}/page/snapshot` · `text` | Accessibility tree of the page (for picking selectors), page text |
| `POST` | `/browser/{name}/page/click` · `type` · `press` · `wait` | Click, type, press a key, wait for an element (Playwright selectors) |
| `POST` | `/browser/{name}/page/click-at` · `keyboard` | Click at coordinates, type into the focused element |
| `GET` | `/browser/{name}/page/screenshot` | PNG of the tab (`?format=json` for base64) |
| `POST` | `/browser/{name}/page/evaluate` | Run JavaScript |
| `GET` / `POST` | `/browser/{name}/page/tabs` | List tabs / open a new tab |
| `POST` / `DELETE` | `/browser/{name}/page/tabs/{index}/select` · `/page/tabs/{index}` | Select / close a tab |
| `GET` | `/mcp/setup?base_url=...` | MCP configs for each AI app (used by the Connect AI dialog) |

With `FOXPROFILE_API_TOKEN` set, every request except `/health` and `/info` needs `Authorization: Bearer <token>`.

Examples:

```bash
# Create a macOS profile with a proxy. Add "engine": "chrome" for the Chrome engine (default "camoufox").
curl -X POST http://127.0.0.1:8000/api/v1/profiles \
  -H "Content-Type: application/json" \
  -d '{"name": "tiktok-us-02", "os_type": "macos", "proxy": "socks5://user:pass@203.0.113.10:1080"}'

# Launch. Returns 200 once running, 502 with the reason on failure.
# Add ?wait=false to return immediately (202).
curl -X POST http://127.0.0.1:8000/api/v1/browser/tiktok-us-02/launch

# Export cookies as cookies.txt
curl "http://127.0.0.1:8000/api/v1/profiles/tiktok-us-02/cookies?format=netscape" -o cookies.txt
```

## Development

```bash
pip install -r requirements-dev.txt
ruff check conftest.py src tests chrome_engine native
ruff format --check conftest.py src tests chrome_engine native
pytest                  # real-browser tests skip unless the browsers are fetched
```

Project layout, code conventions and the PR process are in [CONTRIBUTING.md](CONTRIBUTING.md). UI changes follow [DESIGN.md](DESIGN.md) and touch both the desktop app and the web panel. Release notes: [CHANGELOG.md](CHANGELOG.md).

## Contributing

Contributions of all kinds are welcome: bug reports, feature ideas, docs, translations and code.

- Bugs and ideas: open an [issue](https://github.com/chunganhhao/RonC-Profile/issues/new/choose) from a template.
- Code: read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.
- Security issues: **do not** open a public issue, see [SECURITY.md](SECURITY.md).
- Everyone taking part is expected to follow the [Code of Conduct](CODE_OF_CONDUCT.md).

If RonC Profile is useful to you, consider giving it a ⭐ on GitHub.

## Responsible use

Anti-detect browsers are legitimate tools for privacy, web testing and agencies managing client accounts. Running multiple accounts on one platform may still violate the terms of Facebook, TikTok, Google, Shopee and others. You are responsible for how you use this software.

## License

Released under the [MIT License](LICENSE): `Copyright (c) 2026 chienbm98`; RonC Profile modifications `Copyright (c) 2026 RonC (@chunganhhao)`.

Third-party code, patches, fonts, and upstream browser engines retain their respective licenses (including AGPL-3.0 for the runtime-downloaded Fury browser core, BSD-3-Clause in [`native/chromium-148/LICENSE`](native/chromium-148/LICENSE), SIL Open Font License 1.1 in `src/assets/fonts/`, MPL-2.0 for the Camoufox/Camoucat browser binary, and BSD-3-Clause for `fingerprint-chromium` / `ungoogled-chromium`). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for the complete inventory and full license notices.

## Acknowledgements

- **[FoxProfile](https://github.com/chienbm98/foxprofile)** by **[chienbm98](https://github.com/chienbm98)** (MIT) — upstream base project that RonC Profile is forked from.
- **[Fury](https://github.com/furyteamtop/fury-antidetect-browser)** by **furyteamtop** (AGPL-3.0, [furybrowser.dev](https://furybrowser.dev)) — Chromium 158 (default on macOS Apple Silicon) and 159 (staged) anti-detect browser core (downloaded at runtime, pinned by SHA-256).
- **[Camoucat](https://github.com/daijro/camoucat)** & **[Camoufox](https://github.com/daijro/camoufox)** by **daijro**, paired with **[camoucore](https://github.com/CamouBrowser/camoucore)** by **JWriter20** and **daijro** (browser engine MPL-2.0; Python client/launcher MIT; runtime GeoIP bundles via [`daijro/geoip-all-in-one`](https://github.com/daijro/geoip-all-in-one)).
- **[fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium)** by **adryfish** (BSD-3-Clause) for the Chrome engine, including **[PR #109](https://github.com/adryfish/fingerprint-chromium/pull/109)** by **woolong900** (canvas pixel-addressing fix on the **[Bromite](https://github.com/bromite/bromite)** canvas-noise patch by **csagan5** / **Slaviro**).
- **[ungoogled-chromium](https://github.com/ungoogled-software/ungoogled-chromium)** and **[ungoogled-chromium-macos](https://github.com/ungoogled-software/ungoogled-chromium-macos)** by The ungoogled-chromium Authors (BSD-3-Clause), together with **[Chromium](https://chromium.googlesource.com/chromium/src)** and **[Google Dawn](https://dawn.googlesource.com/dawn)** (BSD-3-Clause).
- **[Be Vietnam Pro](https://github.com/bettergui/BeVietnamPro)** and **[JetBrains Mono](https://github.com/JetBrains/JetBrainsMono)** fonts, SIL Open Font License 1.1 (`src/assets/fonts/`).
- Core Python and automation stack (**pywebview**, **Playwright**, **FastAPI**, **Uvicorn**, **aiohttp**, **MCP Python SDK**, and others) — full list and license notices in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
