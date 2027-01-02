<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="src/assets/icon.png" />
    <source media="(prefers-color-scheme: light)" srcset="src/assets/logo-light.png" />
    <img src="src/assets/icon.png" width="104" alt="RonC Profile logo" />
  </picture>

  <h1>RonC Profile</h1>
  <p><strong>Free, open-source dual-engine manager for anti-detect browser profiles</strong></p>
  <p>
    Persistent device fingerprints, cookies &amp; proxies · <strong>Camoufox / Camoucat (Firefox 159)</strong> &amp; <strong>Chrome (Fury / fingerprint-chromium)</strong><br />
    Unified Secrets &amp; 2FA Vault · Obra Nova Dark &amp; Light UI (EN / VI) · Native Desktop, VPS Panel, REST API &amp; 31 MCP Tools
  </p>

  <p>
    <a href="https://github.com/chunganhhao/RonC-Profile/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/chunganhhao/RonC-Profile/ci.yml?branch=main&style=flat-square&label=CI" alt="CI" /></a>
    <a href="https://github.com/chunganhhao/RonC-Profile/releases/latest"><img src="https://img.shields.io/github/v/release/chunganhhao/RonC-Profile?style=flat-square&label=release&color=2563eb" alt="Release" /></a>
    <img src="https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+" />
    <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Windows%20%7C%20Linux-475569?style=flat-square" alt="macOS | Windows | Linux" />
    <a href="LICENSE"><img src="https://img.shields.io/github/license/chunganhhao/RonC-Profile?style=flat-square&color=059669" alt="MIT License" /></a>
  </p>

  <p><strong>English</strong> · <a href="README.vi.md">Tiếng Việt</a></p>
  <p>
    <a href="#dark--light-ui">UI Preview</a> ·
    <a href="#features">Features</a> ·
    <a href="#quick-start">Quick start</a> ·
    <a href="#unified-vault--2fa-authenticator">Vault &amp; 2FA</a> ·
    <a href="#mcp-let-ai-agents-drive-the-browser">MCP</a> ·
    <a href="#rest-api">REST API</a> ·
    <a href="#contributing">Contributing</a>
  </p>
</div>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/en/main.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/images/en/main-light.png" />
    <img src="docs/images/en/main.png" alt="RonC Profile Obra Nova interface" width="100%" />
  </picture>
</p>

RonC Profile manages isolated anti-detect browser profiles on your own machine or VPS—a self-hosted alternative to paid tools such as GoLogin, GPM, or MoreLogin. Each profile keeps its own device fingerprint, cookies, proxy, timezone, locale, and Chromium extensions. The default engine runs on **Camoufox / Camoucat** ([camoucat](https://github.com/daijro/camoucat) + [camoucore](https://github.com/CamouBrowser/camoucore), Firefox 159) with engine-level spoofing; a **Chrome** engine powered by [Fury](https://github.com/furyteamtop/fury-antidetect-browser) (Chromium 158 default on macOS Apple Silicon, 159 staged for macOS &amp; Windows) and [fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium) (Chromium 148, default on Windows/Linux and legacy) is built in.

> [!NOTE]
> RonC Profile is forked from [FoxProfile](https://github.com/chienbm98/foxprofile) by [chienbm98](https://github.com/chienbm98) (MIT License). Original authorship, copyright notices, and MIT license terms are preserved; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for all upstream sources and third-party licenses. Legacy configuration keys (`FOXPROFILE_*` fallback) and data paths remain compatible.

## Contents

- [Dark & Light UI](#dark--light-ui)
- [Features](#features)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Unified Vault & 2FA Authenticator](#unified-vault--2fa-authenticator)
- [Timezone, locale and Check IP](#timezone-locale-and-check-ip)
- [Server mode, web panel and remote viewer](#server-mode-web-panel-and-remote-viewer)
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

## Dark & Light UI

Both the native desktop app (`pywebview`) and the VPS web panel share the same single-file **Obra Nova** interface (`src/web/index.html`, bundled fonts, zero runtime CDN requests). Switch cleanly between **Dark** and **Light** themes, 4 accent presets (**Studio Slate**, **Cobalt Blue**, **Emerald Green**, **Fox Orange**), and **English / Vietnamese** languages—all persisted in `preferences.json`.

| Dark Mode | Light Mode |
| --- | --- |
| ![RonC Profile Dark Mode](docs/images/en/main.png) | ![RonC Profile Light Mode](docs/images/en/main-light.png) |

## Features

| Area | Capabilities |
| --- | --- |
| **Dual-engine core** | **Camoufox / Camoucat** (Firefox 159, default) or **Chrome** ([Fury](https://github.com/furyteamtop/fury-antidetect-browser) 158 default on macOS Apple Silicon / 159 staged; [fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium) 148 on Windows &amp; Linux). Chosen per profile at creation; builds fetch on demand with SHA-256 verification. |
| **Persistent identity** | First launch saves a coherent device fingerprint (screen, GPU, CPU cores, fonts, canvas/audio noise) and reuses it every run. Roll a new machine on demand. Browser history, cookies, and open tabs persist across restarts. |
| **Unified Vault & 2FA** | Encrypted local store for logins, API keys, and secure notes linked to live **TOTP / HOTP** codes, with Watchtower checks, folders, tags, idle auto-lock, and cross-OS QR drag-drop/paste decoding (macOS Vision &amp; `zxing-cpp` on Windows/Linux). |
| **Proxy Pool & Geo/IP** | HTTP/HTTPS/SOCKS4/SOCKS5 (with or without auth, including `host:port:user:pass`), bulk pool import, health checker, and **Check IP** comparing Cloudflare, ipinfo, and ip-api for country/timezone mismatches, dual-stack leaks, and datacenter flags. |
| **Profile Warming** | Built-in warming scheduler with trust presets, custom URLs or scripted steps, daily scheduling, and live progress tracking. |
| **Chromium Extensions** | Upload local `.zip` unpacked extensions, configure toolbar pin modes, and assign per profile or across all Chrome profiles. |
| **Safe Core Management** | Read-only inventory, SHA-256-verified staging cache, separate backup and apply confirmations, and fail-closed version bindings—never silently auto-upgrading running profiles. |
| **Desktop & VPS Panel** | Native cross-OS desktop window (`pywebview` with automatic Chromium `--app` / browser fallback), **1-click desktop shortcut &amp; icon installer** (`python -m src.desktop_shortcut`), plus a token-protected VPS web panel with interactive live remote screen viewer. |
| **Automation & AI** | Full **REST API** with Swagger docs (`/docs`), **Cookie JSON / Netscape `cookies.txt`**, **ZIP profile export/import**, bulk actions, filters/search, and **31 MCP tools** (including 2FA listing &amp; autofill) for Claude, Cursor, and VS Code. |

## Requirements

- **Python 3.10+**
- **Windows, macOS, or Linux** (CI tests all three)
- Disk space: the Camoucat 159 ZIP alone is ~1.33–1.35 GB, depending on platform. Allow extra space for extraction, GeoIP and profile backups, plus ~110–190 MB for the optional Chrome download.

## Quick start

```bash
git clone https://github.com/chunganhhao/RonC-Profile.git
cd RonC-Profile

python -m venv .venv
.venv\Scripts\activate          # Windows
source .venv/bin/activate       # Linux / macOS

pip install -r requirements.txt
python -m camoucat fetch
```

`camoucat fetch` downloads the Camoucat browser from its GitHub releases. The first profile launch also downloads a GeoIP database (~50 MB).

| Workflow | Command / Action |
| --- | --- |
| **Desktop app (recommended)** | `python -m src.webview_app` — native `pywebview` window (Obra Nova UI + live viewer) |
| **Desktop app (legacy alias)** | `python -m src.main` — `pywebview`, auto-fallback to Chromium `--app` or default browser |
| **1-click launcher (macOS)** | Double-click `run_ronc_profile.command` (prefers `.venv`, falls back cleanly if `pywebview` is absent) |
| **1-click launcher (Windows)** | Double-click `run_ronc_profile.bat` (WebView2, auto-fallback to Chromium `--app` / browser; `--webview` still accepted) |
| **App icon & shortcut installer** | `python -m src.desktop_shortcut` — installs **RonC Profile** + RC icon to macOS Applications (native Mach-O launcher), Windows Start Menu/Desktop, or Linux app menu (X11 &amp; Wayland) |
| **Server mode (VPS / headless)** | `python -m src.server` — defaults to `http://127.0.0.1:8000` (Swagger docs at `/docs`) |

The desktop app serves the API on a random free loopback port (override with `--port`). Set `RONCPROFILE_LANG=vi` for Vietnamese UI.

## Unified Vault & 2FA Authenticator

Open **Vault** in the left sidebar of the desktop app or web panel to manage logins, API keys, secure notes, and linked 2FA codes. Pass `--browser` to `src.webview_app` / `src.main` to open directly in a Chromium `--app` window or default browser.

| Unified Secrets Vault | 2FA Authenticator (TOTP / HOTP) |
| --- | --- |
| ![Unified Secrets Vault](docs/images/en/vault.png) | ![2FA Authenticator Vault](docs/images/en/totp.png) |

1. **Set up or upgrade.** Before upgrading, close all clients and make a protected offline copy of your old `totp_vault.json` (it may contain plaintext secrets). If prompted, enter the existing 2FA password (a legacy 6–7 character password works for verification only). Choose and confirm a strong Master Password (at least 8 characters), then select **Initialize Vault**. After pairing, keep `secrets_vault.json`, `totp_vault.json`, and the hidden `.ronc_vault_paired.json` together—never mix files from different snapshots.
2. **Import 2FA QR codes cross-OS.** Drop or paste QR screenshots right into the **2FA Authenticator** dialog. Decoding runs natively via **macOS Vision** on Darwin and **`zxing-cpp` + Pillow** on Windows and Linux.
3. **Lock when leaving.** Use **Lock**, not just the back button. **Settings** controls idle auto-lock (default: 15 minutes). The panel tries to clear the last copied value after 30 seconds if it still matches (OS clipboard permissions or closing the app can prevent cleanup).
4. **Back up.** In **Backup → Export**, leave **Include 2FA Vault** checked to carry linked codes to a new vault. Choose a separate strong backup passphrase (at least 8 characters) and store it separately from the file. Click **Export Backup**, finish saving, and confirm the `.roncvault.json` file exists and is non-empty.
5. **Restore.** Restore merges entries rather than rolling back. Back up the destination first, unlock it with its own Master Password, then select the file in **Backup → Restore**, enter the **backup passphrase**, and click **Preview Restore**. Review `items_to_import`, `totp_to_import`, `conflicts`, and `unresolved`. Keep `reject` unless you intentionally want both conflicting 2FA entries (`keep_both`). Re-preview after changes before clicking **Restore Backup**, then lock and reopen to verify. Do **not** press **Next +1** to check HOTP: it advances the counter.

## Timezone, locale and Check IP

Every launch resolves the exit IP through the profile's proxy and configures timezone, locale, and geolocation automatically on both engines; Camoufox also reports that IP over WebRTC.

- **Automatic locale is picked once per country and kept.** The first launch from a country weights languages by speaker share (e.g., a French IP gives `fr-FR` ~60% of the time, `en-FR`/`es-FR` otherwise) and keeps that locale until the proxy moves countries. Pin a locale manually to override; **New fingerprint** clears the kept locale.
- **GeoIP databases disagree.** Cloudflare and ipinfo may classify the same IP differently, and Camoufox may choose a same-offset timezone alias (e.g., `Asia/Bangkok` instead of `Asia/Ho_Chi_Minh`).
- **Datacenter IPs trigger captchas.** For Cloudflare-protected sites, a residential or mobile proxy matters more than any browser tweak.

![Edit profile dialog](docs/images/en/profile-dialog.png)

Leave **Timezone** (IANA, e.g. `Asia/Ho_Chi_Minh`) and **Locale** (e.g. `vi-VN`) blank to follow the IP. **Check IP** compares Cloudflare, ipinfo, and ip-api through the proxy and flags country/timezone mismatches, datacenter/hosting IPs, and IPv4/IPv6 dual-stack divergence. When run for a saved profile (API or MCP `check_profile_ip`), it also reports the kept locale.

## Server mode, web panel and remote viewer

Run headless on a VPS without any desktop window:

```bash
python -m src.server                     # http://127.0.0.1:8000
python -m src.server --host 0.0.0.0      # exposed: RONCPROFILE_API_TOKEN is required
```

Open `http://<host>:8000/` for the full Obra Nova web panel—create, edit, launch, stop, manage cookies/vault/proxies, and **control a hidden browser's screen remotely** (click, type, scroll, switch tabs, solve captchas).

![Live remote screen viewer](docs/images/en/panel-viewer.png)

**Security:** when bound to anything other than `127.0.0.1`, the server **refuses to start** without `RONCPROFILE_API_TOKEN` (24+ characters). The panel, REST API, and MCP share that token:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Put the server behind an HTTPS reverse proxy (Caddy, Nginx) on any VPS so tokens never travel in plain text. On display-less Linux hosts, `RONCPROFILE_HEADLESS=virtual` (with `xvfb`) runs browsers on a virtual display instead of plain headless. Full guide (Docker Compose, Ubuntu, systemd, nginx, HTTPS, Linux GTK/token notes): [docs/DEPLOY.md](docs/DEPLOY.md).

## MCP: let AI agents drive the browser

RonC Profile includes a built-in HTTP MCP server at `/mcp`, ready for Claude Code, Claude Desktop, Cursor, and VS Code—locally or on a VPS. Click **Connect AI (MCP)** in the sidebar to copy ready-to-paste configs with your active address and token.

![Connect AI (MCP)](docs/images/en/mcp-guide.png)

```bash
# Claude Code (local)
claude mcp add --transport http ronc-profile http://127.0.0.1:8000/mcp

# Claude Code (VPS with token)
claude mcp add --transport http ronc-profile https://your-vps.example.com/mcp --header "Authorization: Bearer <token>"
```

```jsonc
// Cursor: ~/.cursor/mcp.json
{ "mcpServers": { "ronc-profile": { "url": "http://127.0.0.1:8000/mcp" } } }
```

Claude Desktop only spawns local MCP servers—use `ronc_profile_mcp.py` on the same machine, or the `npx mcp-remote` bridge remotely. The Connect AI dialog generates both.

**31 MCP tools across 5 groups:**

| Group | Tools |
| --- | --- |
| **Profiles** (7) | `list_profiles`, `get_profile`, `create_profile`, `update_profile`, `launch_profile`, `stop_profile`, `running_profiles` |
| **Cookies, fingerprints & IP** (6) | `export_cookies`, `import_cookies`, `get_fingerprint`, `reset_fingerprint`, `check_proxy`, `check_profile_ip` |
| **Page automation** (12) | `browser_navigate`, `browser_back`, `browser_snapshot`, `browser_get_text`, `browser_click`, `browser_click_at`, `browser_type`, `browser_press`, `browser_scroll`, `browser_wait_for`, `browser_screenshot`, `browser_evaluate` |
| **Tabs** (4) | `browser_tabs`, `browser_tab_new`, `browser_tab_select`, `browser_tab_close` |
| **2FA / TOTP** (2) | `list_totp_entries`, `autofill_totp` |

There is deliberately **no** delete tool, so an AI agent cannot wipe an account's cookies by mistake. Only `http`, `https`, and `about:blank` URLs are allowed; `file://` and `about:config` are blocked.

## Chrome engine

> [!IMPORTANT]
> Cross-OS personas are refused by default because native worker WebGPU can expose the host GPU. The explicit Python `allow_unsupported` option is for diagnostics only, not protection. Same-OS use is not an anonymity guarantee: the pinned native core still has known canvas-noise and worker-CSP defects pending a verified rebuilt core. Do not rely on it for sensitive accounts based solely on passing unit tests.

New Chrome profiles initialize Google search via Chromium's own settings editor without overwriting existing choices (manage existing profiles at `chrome://settings/searchEngines`); no search suggestions provider is enabled.

Alongside Camoufox/Camoucat (Firefox), profiles can run on the **Chrome** engine—Chromium patched at C++ level:
- **[Fury](https://github.com/furyteamtop/fury-antidetect-browser)** (AGPL-3.0) — Chromium `158.0.8127.89` default on macOS Apple Silicon; `159.0.8154.59` staged for macOS arm64 &amp; Windows x64.
- **[fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium)** (BSD-3-Clause) — Chromium `148.0.7778.215` default on Windows x64, Linux x64, and legacy profiles.

Builds (~110–190 MB, SHA-256 verified) download automatically in the background when the first Chrome profile is created, or ahead of time via `python -m chrome_engine fetch`. Full details and test notes: [chrome_engine/README.md](chrome_engine/README.md).

Known limitations:
- **Fonts follow the host machine.** Always match the profile OS to the host OS; macOS hosts also give Windows personas 0px overlay scrollbars.
- **Visible windows report real monitor dimensions.** `fingerprint-chromium` 148 ignores its screen-size switches in headed mode (headless reports `1920x1080`).
- **No Widevine DRM.** Based on ungoogled-chromium, so DRM streaming does not play and sites can detect its absence.
- **Pinned behind upstream Chrome.** `fingerprint-chromium` 148 stays pinned because 150 crashes when rendering emoji onto canvas.
- **WebRTC behind a proxy disables UDP.** Prevents address leaks; WebRTC calls work only via TCP TURN servers.

## Built-in VPN Tunnels (`usque` + `wireproxy`)

Open **VPN Tunnels** in the sidebar to run userspace tunnels (no root/TUN required) for profiles without a dedicated proxy:

- **Quick Free VPN (Cloudflare WARP · `usque` v5.0.0, MIT):** Free, no account required. Uses Cloudflare Anycast nearest PoP (cannot pick a country; shared datacenter IP). First enrollment requires explicit ToS acceptance. Intended for single-user hosts or isolated containers: upstream `usque` v5.0.0 accepts loopback proxy auth strictly via `-u`/`-w` CLI flags (WireGuard `wireproxy` reads auth solely from `0600` config files).
- **Per-Profile WireGuard `.conf` (`wireproxy` v1.1.3, ISC):** Import `.conf` files from Proton VPN Free (1 active connection per free account), Mullvad / Proton Plus / Surfshark / IVPN, or a self-hosted VPS (e.g. `wg-easy` / Golden VPN). Each profile runs its own isolated authenticated `127.0.0.1:<port>` loopback proxy.

Binaries are downloaded **only on explicit confirmation**, strictly pinned by SHA-256 (`RONCPROFILE_TUNNEL_HOME`, defaulting to `/data/tunnels` in Docker; keep custom homes outside source control). WireGuard configs reject shell hooks (`PreUp`/`PostUp`/`PreDown`/`PostDown`), `$ENV` expansion, and non-WireGuard sections. Private keys are stored locally (`0600` on POSIX), never echoed by the API, and stripped from profile ZIP exports.

## Safe core management

Open **Browser cores** in the sidebar. Inventory is read-only. Explicit downloads come strictly from the approved, SHA-256-verified allowlist into a separate staging cache—no automatic activation or arbitrary `latest`/URL installs.

Applying requires a **stopped profile**, a staged core of the **same engine**, and separate **local backup** and **apply** confirmations. RonC Profile verifies the private backup before updating only the profile's future `core_version` binding; it never launches the browser or resets its fingerprint. Busy profiles, lock artifacts, concurrent store changes and downgrades are refused.

Camoufox/Camoucat staging supports macOS arm64, Linux x64 and Windows x64. Use a separate `RONCPROFILE_CORE_HOME` per host. With no active cache, a new unbound profile can use a verified staged default. A bound profile never falls back if its pinned runtime is missing. **Windows supports inventory and staging only** until private backup permissions can be verified.

**Missing Camoufox 158:** On macOS/Linux, an **unbound** profile whose `compatibility.ini` identifies `158.0.1-beta.41` can use **Back up and apply** to move to staged `159.0-beta.48` even if the old executable is gone. Staging alone does not migrate old data. Keep the data unchanged until first launch. This exception does not let you restore without the **old snapshot plus matching old runtime**.

Backups contain account/session data—never commit or upload them. Keep backups separate from staging, active caches and profile data. On POSIX, backup directories use `0700` and files use `0600`. Restore is manual.

`RONCPROFILE_CORE_HOME` and `RONCPROFILE_CORE_BACKUP_HOME` override staging and backup locations independently. Without an override, `core-staging` and `core-backups` go under `/Volumes/KINGSTON/RonC-Profile-Storage/` when `RONCPROFILE_CHROME_HOME` is unset and `/Volumes/KINGSTON` is writable. Otherwise they sit beside the Chrome engine cache. Check `GET /api/v1/cores` for the actual paths (`storage_home` and `backup_home`).

## Cookies and fingerprints

![Cookies & fingerprint](docs/images/en/cookies.png)

Click the cookie button on any stopped profile to open **Cookies & fingerprint** (RonC Profile runs headless briefly to read/write cookies).

- Export/import **Cookie-Editor / EditThisCookie JSON** (GoLogin, GPM, Multilogin) or **Netscape `cookies.txt`** (`yt-dlp`, `curl`, `wget`).
- Imported session cookies receive a one-year expiry so the browser does not drop them on close.
- **New fingerprint** deletes the stored identity (`fingerprint.json` / `chrome_persona.json` and kept geo locale) so the next launch presents a fresh device; changing OS also regenerates it.

## Configuration

All settings are optional. Copy `.env.example` to `.env` to override defaults (legacy `FOXPROFILE_*` variable names remain supported as fallback):

| Variable | Default | Meaning |
| --- | --- | --- |
| `RONCPROFILE_LANG` | `en` | UI language: `en` or `vi` |
| `RONCPROFILE_PROFILES_FILE` | `profiles.json` | Profile registry file |
| `RONCPROFILE_PREFERENCES_FILE` | `preferences.json` | Persisted UI choices (language, theme, accent, rows per page, window geometry) |
| `RONCPROFILE_DATA_DIR` | `camoufox_data` | Root directory for per-profile browser data |
| `RONCPROFILE_LOG_DIR` | `logs` | Daily log directory |
| `RONCPROFILE_LOG_LEVEL` | `INFO` | Log verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `RONCPROFILE_PROXY_TIMEOUT` | `10` | Proxy check timeout (seconds) |
| `RONCPROFILE_LAUNCH_TIMEOUT` | `90` | Launch readiness wait timeout (seconds) |
| `RONCPROFILE_HEADLESS` | `false` (`true` in server mode) | `true`, `false`, or `virtual` (Linux + Xvfb) |
| `RONCPROFILE_WINDOW_SCALE` | `0.60` | Visible browser window scale factor (`0.45`–`1.0`) |
| `RONCPROFILE_RESTORE_TABS` | `true` | Reopen tabs from the previous session |
| `RONCPROFILE_API_TOKEN` | *(empty)* | Shared token for API, web panel, and MCP (required outside `127.0.0.1`) |
| `RONCPROFILE_API_HOST` / `RONCPROFILE_API_PORT` | `127.0.0.1` / `8000` | API bind address and port |
| `RONCPROFILE_CORE_HOME` / `RONCPROFILE_CORE_BACKUP_HOME` | *(KINGSTON or beside engine cache)* | Relocate core staging and private backup directories |

**Proxy formats:** `host:port`, `http://`, `https://`, `socks4://`, `socks5://` (with optional `user:pass@`), or `host:port:user:pass`. Blank means direct connection.

```text
profiles.json                                  profile registry (name, engine, proxy, OS, tags, timezone, locale)
preferences.json                               persisted UI preferences (theme, accent, language, window state)
secrets_vault.json / totp_vault.json           encrypted Unified Secrets & 2FA vaults (+ hidden .ronc_vault_paired.json)
proxies.json / extensions.json                 Proxy Pool and Chromium extension registry
camoufox_data/<profile>/                       isolated browser data: cookies, history, localStorage
camoufox_data/<profile>/fingerprint.json       Camoufox/Camoucat device fingerprint
camoufox_data/<profile>/chrome_persona.json    Chrome device fingerprint
camoufox_data/<profile>/tabs.json              saved tabs reopened on next launch
logs/foxprofile_YYYYMMDD.log                   daily logs
```

> [!WARNING]
> `camoufox_data/`, `secrets_vault.json`, `totp_vault.json`, and `core-backups/` contain sensitive credentials and session cookies. Never commit or share them.

## REST API

Base prefix: `/api/v1` (interactive OpenAPI / Swagger docs live at `/docs`). When `RONCPROFILE_API_TOKEN` is set, every endpoint except `/health` and `/info` requires `Authorization: Bearer <token>`.

```bash
# Create a macOS profile with a proxy (add "engine": "chrome" for Chromium; default is "camoufox").
curl -X POST http://127.0.0.1:8000/api/v1/profiles \
  -H "Content-Type: application/json" \
  -d '{"name": "tiktok-us-02", "os_type": "macos", "proxy": "socks5://user:pass@203.0.113.10:1080"}'

# Launch and wait until ready (append ?wait=false to return 202 immediately).
curl -X POST http://127.0.0.1:8000/api/v1/browser/tiktok-us-02/launch

# Export cookies as Netscape cookies.txt.
curl "http://127.0.0.1:8000/api/v1/profiles/tiktok-us-02/cookies?format=netscape" -o cookies.txt
```

<details>
<summary><strong>Full <code>/api/v1</code> endpoint reference</strong></summary>

| Group | Method &amp; Path | Description |
| --- | --- | --- |
| **System** | `GET /health`, `GET /info` | Health check and app metadata |
| **Profiles** | `GET` / `POST /profiles`, `POST /profiles/parse-account` | List/create profiles, parse quick-paste account lines |
| | `GET` / `PATCH` / `DELETE /profiles/{name}` | Read/update/delete profile (`engine` is immutable) |
| | `GET /profiles/{name}/data-dir`, `POST /profiles/{name}/export`, `POST /profiles/import` | Data path and ZIP export/import |
| | `GET` / `POST /profiles/{name}/cookies`, `GET` / `DELETE /profiles/{name}/fingerprint`, `GET /profiles/{name}/ip-check` | Cookies (`json\|netscape`), fingerprint, Geo/IP check |
| **Browser** | `GET /browser`, `GET /browser/{name}/status`, `POST /browser/{name}/launch`, `POST /browser/{name}/stop` | Running list, status, launch, stop |
| **Page &amp; Stream** | `POST /browser/{name}/page/{navigate,back,reload,click,click-at,type,keyboard,press,scroll,wait,evaluate}` | Remote page actions |
| | `GET /browser/{name}/page/{snapshot,text,screenshot,stream}` | Accessibility tree, text, PNG/base64, SSE live screencast |
| | `GET` / `POST /browser/{name}/page/tabs`, `POST .../tabs/{index}/select`, `DELETE .../tabs/{index}` | Tab management |
| **Proxy Pool** | `POST /proxy/check`, `POST /proxy/geo-check` | Single proxy &amp; unsaved Geo/IP check |
| | `GET /proxy/pool`, `POST /proxy/pool/{bulk,assign,check-all}`, `POST /proxy/pool/{id}/check`, `DELETE /proxy/pool/{dead,{id}}` | Pool CRUD, bulk import, assign, health checks |
| **VPN Tunnels** | `GET /tunnels`, `POST /tunnels/binaries/install` | Tunnel inventory &amp; explicit SHA-256 binary install |
| | `POST /tunnels/warp/{start,stop,test}` | Cloudflare WARP (`usque`) lifecycle &amp; IP probe |
| | `POST /tunnels/wireguard`, `DELETE /tunnels/wireguard/{id}`, `POST /tunnels/wireguard/{id}/test` | Per-profile WireGuard `.conf` import, delete &amp; probe |
| **Vault** | `GET /vault/status`, `POST /vault/{setup,unlock,lock,touch,password,resync-totp}`, `PATCH /vault/settings` | Paired vault lifecycle &amp; idle auto-lock |
| | `GET` / `POST /vault/items`, `GET` / `PATCH` / `DELETE /vault/items/{id}`, `POST .../restore`, `POST /vault/trash/empty` | Vault items &amp; trash |
| | `GET` / `POST /vault/vaults`, `PATCH` / `DELETE /vault/vaults/{id}` | Vault folders |
| | `GET /vault/watchtower`, `POST /vault/{generate-password,repair-ids,import,backup/export,backup/import}` | Watchtower, generator, import &amp; encrypted backup |
| **2FA / TOTP** | `GET /totp/status`, `GET` / `POST /totp/entries`, `PATCH` / `DELETE /totp/entries/{id}`, `GET .../secret` | 2FA entry CRUD |
| | `POST /totp/entries/{id}/{hotp-next,autofill}`, `POST /totp/{import,import-profiles,decode-qr}` | HOTP step, browser autofill, bulk &amp; QR decode |
| | `POST /totp/{lock,unlock,password,password/cancel,backup/export,backup/import}` | Standalone lock/backup lifecycle |
| **Extensions** | `GET /extensions`, `POST /extensions/upload`, `PATCH` / `DELETE /extensions/{id}` | Local `.zip` Chromium extensions |
| **Warming** | `GET` / `POST /warming/tasks`, `POST /warming/tasks/{id}/{run,stop}`, `DELETE /warming/tasks/{id}` | Scheduled profile warming |
| **Cores** | `GET /cores`, `POST /cores/{stage,activate,prune}` | Inventory, synchronous staging, backed-up activation and cleanup |
| **Background staging** | `POST /cores/stage/start`, `GET /cores/stage/status`, `POST /cores/stage/cancel` | Start with the same body as Stage. Poll by checking the returned job ID; send `{"job_id":"<id>"}` to cancel only that job. Omitting the body cancels the current job, even one started in another tab. |
| **MCP** | `GET /mcp/setup?base_url=...` | Ready-to-paste MCP configs for AI clients |
| **Updates** | `GET /updates?refresh=false` | Read-only GitHub Releases update check (6h cache; `RONCPROFILE_UPDATE_CHECK=false` disables automatic &amp; manual checks) |

</details>

## Development

```bash
pip install -r requirements-dev.txt
ruff check conftest.py src tests chrome_engine native
ruff format --check conftest.py src tests chrome_engine native
pytest                  # real-browser tests skip unless browsers are fetched
```

Both the desktop app (`pywebview`) and the web panel render the unified Obra Nova UI in `src/web/index.html` following [DESIGN.md](DESIGN.md). Project layout and PR workflow: [CONTRIBUTING.md](CONTRIBUTING.md). Release notes: [CHANGELOG.md](CHANGELOG.md).

## Contributing

Contributions are welcome—bug reports, feature ideas, docs, translations, and code.

- Bugs &amp; ideas: open an [issue](https://github.com/chunganhhao/RonC-Profile/issues/new/choose) from a template.
- Code: read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.
- Security issues: **do not** open a public issue; see [SECURITY.md](SECURITY.md).
- Community guidelines: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

If RonC Profile helps your workflow, consider leaving a ⭐ on GitHub.

## Responsible use

Anti-detect browsers are legitimate tools for privacy, web testing, and agencies managing client accounts. Running multiple accounts on a single platform may still violate the terms of Facebook, TikTok, Google, Shopee, and others. You are responsible for how you use this software.

## License

Released under the [MIT License](LICENSE): `Copyright (c) 2026 chienbm98`; RonC Profile modifications `Copyright (c) 2026 RonC (@chunganhhao)`.

Third-party code, patches, fonts, and upstream browser engines retain their respective licenses (including AGPL-3.0 for the runtime-downloaded Fury browser core, BSD-3-Clause in [`native/chromium-148/LICENSE`](native/chromium-148/LICENSE), SIL Open Font License 1.1 in `src/assets/fonts/`, MPL-2.0 for the Camoufox/Camoucat browser binary, Apache-2.0 for `zxing-cpp`, and BSD-3-Clause for `fingerprint-chromium` / `ungoogled-chromium`). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for the complete inventory and license notices.

## Acknowledgements

- **[FoxProfile](https://github.com/chienbm98/foxprofile)** by **[chienbm98](https://github.com/chienbm98)** (MIT) — upstream base project that RonC Profile is forked from.
- **[Fury](https://github.com/furyteamtop/fury-antidetect-browser)** by **furyteamtop** (AGPL-3.0, [furybrowser.dev](https://furybrowser.dev)) — Chromium 158 (default on macOS Apple Silicon) and 159 (staged) anti-detect browser core (runtime download, pinned by SHA-256).
- **[Camoucat](https://github.com/daijro/camoucat)** &amp; **[Camoufox](https://github.com/daijro/camoufox)** by **daijro**, paired with **[camoucore](https://github.com/CamouBrowser/camoucore)** by **JWriter20** and **daijro** (browser engine MPL-2.0; Python client/launcher MIT; runtime GeoIP bundles via [`daijro/geoip-all-in-one`](https://github.com/daijro/geoip-all-in-one)).
- **[fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium)** by **adryfish** (BSD-3-Clause), including **[PR #109](https://github.com/adryfish/fingerprint-chromium/pull/109)** by **woolong900** (canvas pixel-addressing fix on the **[Bromite](https://github.com/bromite/bromite)** canvas-noise patch by **csagan5** / **Slaviro**).
- **[ungoogled-chromium](https://github.com/ungoogled-software/ungoogled-chromium)** and **[ungoogled-chromium-macos](https://github.com/ungoogled-software/ungoogled-chromium-macos)** (BSD-3-Clause), together with **[Chromium](https://chromium.googlesource.com/chromium/src)** and **[Google Dawn](https://dawn.googlesource.com/dawn)** (BSD-3-Clause).
- **[Be Vietnam Pro](https://github.com/bettergui/BeVietnamPro)** and **[JetBrains Mono](https://github.com/JetBrains/JetBrainsMono)** fonts, SIL Open Font License 1.1 (`src/assets/fonts/`).
- Core Python and automation stack (**pywebview**, **Playwright**, **FastAPI**, **Uvicorn**, **aiohttp**, **MCP Python SDK**, **zxing-cpp**, **Pillow**, and others) — full inventory in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
