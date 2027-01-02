# Chrome Engine

English · [Tiếng Việt](README.vi.md)

The second browser engine for RonC Profile, running alongside Camoufox/Camoucat: supports [Fury](https://github.com/furyteamtop/fury-antidetect-browser) (AGPL-3.0; 158 default on macOS Apple Silicon, 159 staged pending activation) and [fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium) 148 (BSD-3-Clause, based on ungoogled-chromium, Windows/Linux and legacy). This engine does not compile Chromium at runtime; it downloads checksum-pinned builds and layers the missing runtime pieces on top.

The engine is wired directly into RonC Profile: each profile stores an immutable `engine` field (`camoufox` or `chrome`). `BrowserLauncher` runs `python -m chrome_engine.runner` for Chrome profiles (using the same control protocol as the Camoufox runner), cookies go through `cookie_tool.py` with engine `chrome`, and the Chrome fingerprint persona is saved in `chrome_persona.json`.

## Setup and Usage

```bash
python -m chrome_engine fetch            # download (~110-190 MB), verify SHA-256, extract to cache
python -m chrome_engine info             # show installed path
python -m chrome_engine probe data/alice --timezone Asia/Ho_Chi_Minh --locale vi-VN
python -m chrome_engine open  data/alice --proxy "socks5://user:pass@host:1080" --url https://example.com
```

Default cache directories are `%LOCALAPPDATA%\foxprofile\chrome`, `~/Library/Caches/foxprofile/chrome`, or `~/.cache/foxprofile/chrome`. Set `RONCPROFILE_CHROME_HOME` (or legacy `FOXPROFILE_CHROME_HOME`) to override.

```python
from chrome_engine import ChromeEngine

async with ChromeEngine("data/alice", proxy="http://u:p@1.2.3.4:8080") as context:
    page = context.pages[0]
    await page.goto("https://example.com")
```

`context` is a standard Playwright `BrowserContext`. Runner invocation used by RonC Profile:

```bash
python -m chrome_engine.runner <name> <proxy|None> <windows|macos|linux> [timezone] [locale]
# prints CONTROL:<port>:<token>, BROWSER_STARTED, BROWSER_CLOSED / LAUNCH_FAILED: ...
```

## What the Engine Adds Over Upstream Builds

| Upstream / Playwright Gap | How `chrome_engine` Handles It | Module |
|---|---|---|
| Build `150.0.7871.186` crashes the renderer when drawing emoji onto canvas (~50% of launches) | Pins `148.0.7778.215` (16/16 passes) with a regression test | `release.py` |
| No persistent per-profile identity | Persona (`seed`, OS, OS version, brand, CPU cores, timezone, locale) persisted in `chrome_persona.json` | `persona.py` |
| `--proxy-server` rejects credentials and authenticated SOCKS5 | Loopback proxy bridge forwarding to upstream HTTP/HTTPS/SOCKS5 with auth; hostnames resolved remotely (no DNS leak) | `proxy_bridge.py` |
| Timezone/locale do not follow proxy exit IP | Looks up exit IP through the bridge using Camoufox GeoIP; fails closed instead of leaking the host timezone | `geo.py`, `engine.py` |
| Playwright injects detectable switches (`--enable-automation`, `--disable-popup-blocking`, `--hide-scrollbars`, `--force-color-profile=srgb`, disabling bfcache/throttling, `--no-sandbox`, disabling storage partitioning, etc.) | Selectively strips them, including exact `--disable-features` entries read from the installed Playwright driver | `engine.py` |
| Headless reports `800x600` screen and `0px` scrollbars | Sets `--screen-info`/`--window-size` to `1920x1080` and preserves scrollbars | `engine.py` |
| WebRTC: upstream blocks all UDP; re-enabling leaks LAN IPs (no mDNS masking) | With proxy: blocks UDP. Without proxy: `default_public_interface_only` (never leaks LAN IPs) | `engine.py` |
| Cross-OS personas contradict host hardware | Compatibility matrix; Linux persona on Windows/macOS is refused because WebGL exposes the real GPU | `persona.py` |
| Need visibility into what pages actually observe | Probe inspects window, worker, iframe, ServiceWorker, SharedWorker, and HTTP headers; `check()` flags mismatches | `probe.py` |

## Persona ↔ Host Compatibility

| Host \ Persona | Windows | macOS | Linux |
|---|---|---|---|
| Windows | ok | warning: Windows fonts leak via font probing | **refused**: WebGL reports Direct3D 11 |
| Linux | warning: Linux fonts leak | warning: Linux fonts leak | ok |
| macOS | warning: macOS fonts, 0px overlay scrollbars | ok | **refused**: WebGL reports real Apple GPU |

Windows and macOS rows were measured directly; the Linux row is inferred and not yet verified on bare metal.

The upstream macOS build is arm64-only: Intel Macs are unsupported (`fetch` errors instead of downloading an unusable build). x86_64 Python running under Rosetta on Apple Silicon is still detected as arm64.

## Test Results (2026-10-09, Windows 11, fingerprint-chromium 148.0.7778.215)

```bash
pytest chrome_engine/tests                 # browser tests skip automatically if not fetched
pytest chrome_engine/tests -m "not browser"
python chrome_engine/e2e/detection_e2e.py headed headless   # requires internet
```

- Unit tests: release metadata, fetch (checksum, rollback, path traversal), persona, proxy bridge (HTTP/SOCKS5 auth, bad credentials, dead upstream, 25 concurrent tunnels, 3 MB payload), probe check.
- Real-browser integration tests: consistent fingerprint across headed/headless/offscreen, Chrome/Edge brand, macOS persona on Windows, emoji canvas non-crash, seed determinism, cookie/localStorage/persona persistence, authenticated HTTP/SOCKS5 proxy (no DNS leak), bad proxy never falls back direct, GeoIP, popup blocker, storage partitioning, no `Runtime.enable` leak, proxy WebRTC policy, 3 isolated concurrent profiles.
- Runner: `CONTROL` → `BROWSER_STARTED` ordering, control server actions, tab save/restore, hard-kill recovery, closing last tab → `BROWSER_CLOSED`.
- Public detection sites (headed & headless): sannysoft green, passes Cloudflare challenge, BrowserScan "Normal", CreepJS 0% headless (stock Chrome under Playwright: 33% headless).

## Test Results (2026-10-09, macOS 15.3, Apple M1 Pro, fingerprint-chromium 148.0.7778.215)

- `fetch`: downloaded `.dmg`, verified SHA-256, extracted via `hdiutil`; ad-hoc signed arm64 binary launches cleanly.
- Real-browser integration tests: 23 passed, 1 skipped (`test_macos_persona_on_windows_host`, Windows-only).
- macOS persona probe (headed & headless): 0 issues; WebGL reports spoofed GPU (e.g. Apple M4), not the real chip.
- Windows persona probe: 0px scrollbars (macOS overlay scrollbars on "Automatic"); macOS fonts exposed.
- Linux persona probe: WebGL exposes `ANGLE Metal Renderer: Apple M1 Pro`, so this combination is refused.
- Public detection sites (headed & headless, macOS persona): sannysoft green, passes Cloudflare challenge, BrowserScan "Normal", CreepJS 0% headless.

## Known Limitations

- Fonts come from the host OS. Cross-OS personas leak host fonts through font measurement.
- WebGL rendered pixels still come from the real GPU; only vendor/renderer strings and parameters are spoofed.
- WebRTC does not emit mDNS host candidates like stock Chrome (disabled upstream). No IP leaks, but a minor fingerprint delta.
- `userAgentData.fullVersionList` reports the upstream patch version (e.g. `148.0.7778.97`), not the actual build number.
- Not yet validated on Linux hardware; `.dmg` extraction works on macOS Apple Silicon only.
- macOS personas always report `devicePixelRatio` 1, whereas real MacBooks are almost always 2 (Retina). In headless mode, `availHeight` equals `height` (menu bar not subtracted).
- Windows persona on macOS: 0px scrollbars. Setting `defaults write org.chromium.Chromium AppleShowScrollBars Always` restores 15px (stock Windows is 17px), but applies globally to Chromium with the same bundle id.
- CDP response-timing detection is not mitigated.
- The loopback proxy bridge listens on a random `127.0.0.1` port without auth (Chromium cannot send bridge auth). Web pages cannot use it (no `CONNECT`, plain requests return 400), but other local processes can egress through the profile's proxy while the profile is open.
- External fork dependency: upgrading pinned versions requires re-running the full test suite (especially `test_emoji_canvas_does_not_crash`) before updating `DEFAULT_VERSION`.

## Attribution & Licenses

- **[FoxProfile](https://github.com/chienbm98/foxprofile)** (`chienbm98`, MIT License) — original `chrome_engine` architecture.
- **[Fury](https://github.com/furyteamtop/fury-antidetect-browser)** (`furyteamtop`, AGPL-3.0, [furybrowser.dev](https://furybrowser.dev)) — Chromium 158 core (default on macOS Apple Silicon) and 159 (staged, pending activation; downloaded at runtime, SHA-256 pinned).
- **[fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium)** (`adryfish`, BSD-3-Clause) — SHA-256 pinned fingerprint-patched Chromium binary downloaded at runtime.
- **[ungoogled-chromium](https://github.com/ungoogled-software/ungoogled-chromium)** (BSD-3-Clause) — upstream foundation for `fingerprint-chromium`.
- **[Playwright](https://github.com/microsoft/playwright-python)** (`Microsoft Corporation`, Apache-2.0) — browser automation driver.
- See [`../THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md) for complete copyright and license notices.
