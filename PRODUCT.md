# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

Two surfaces share one UI: a `pywebview` desktop shell (`src/webview_app.py`, with Chromium `--app` / browser fallback) and a browser web panel, both serving the same single-file frontend (`src/web/index.html`, no build step). Neither follows iOS/Android native design language.

## Users

- **MMO and ads operators** running tens to hundreds of Facebook, TikTok, Google and Shopee accounts. They open, stop and switch profiles all day, work in bulk, and care about which proxy and device each account presents.
- **Agencies managing client accounts**: several people and clients share one installation; the list must stay orderly and trustworthy.
- **Developers and automation users** who drive RonC Profile through the REST API and MCP, often on a VPS; for them the UI is where they check state and step in by hand (log in, solve a captcha through the remote screen view).

## Product Purpose

RonC Profile is a free, open-source, self-hosted manager for anti-detect browser profiles. Each profile is a persistent identity: its own device fingerprint, cookies, proxy, timezone and locale. It replaces paid tools such as GoLogin, GPM and MoreLogin. Success means a user can create, launch, check and move many accounts quickly without an account leaking its real device, IP or a mismatched geo.

## Positioning

Open source (MIT), runs on the user's own machine or VPS, no account and no per-profile pricing. Two browser engines: Camoufox (Firefox patched at the engine level) and a Chrome engine using Fury (Chromium 158, default on macOS Apple Silicon) and fingerprint-chromium (Windows/Linux). Built-in REST API and MCP server so AI agents can drive the browsers.

## Operating Context

- Desktop: `python -m src.main` (or `python -m src.webview_app`) on Windows, macOS or Linux; the API runs alongside on a random free loopback port (override with `--port`).
- Server: `python -m src.server` on a VPS behind HTTPS; the web panel at `/` is token-protected and includes a remote screen view that accepts clicks and typing.
- Core tasks: create/edit a profile (name, engine, OS, proxy, timezone, locale), launch/stop, bulk launch/stop/delete, search by name or proxy, check proxy, Check IP (exit IP vs Cloudflare/ipinfo/ip-api with warnings), cookie export/import (JSON, Netscape), new fingerprint, profile ZIP export/import, connect an AI agent over MCP, read the activity log.
- Sessions are long; users scan many cards at once and repeat the same actions many times a day.

## Capabilities and Constraints

- Profile fields: name, engine (`camoufox` | `chrome`, fixed after creation), OS (`windows` | `macos` | `linux`), proxy (`[scheme://][user:pass@]host:port` or `host:port:user:pass`), optional pinned timezone (IANA) and locale.
- Cookie and fingerprint operations require the profile's browser to be stopped.
- The desktop window renders the same single static HTML file (`src/web/index.html`, inline CSS/JS, no external requests at runtime so it works offline and on a locked-down VPS) inside `pywebview` (WebView2 on Windows, WKWebView on macOS, WebKitGTK on Linux), falling back to a Chromium `--app` window or default browser when needed.
- UI strings live in the panel's `I18N` dictionary (plus shared backend strings in `src/core/strings.py`), in both `vi` and `en`.

## Brand Commitments

- Name: **RonC Profile**. Keep it.
- Logo: the RonC Profile icon in `src/assets/icon.png` (and `icon.ico`, `logo.png`). Keep it.
- Language: Vietnamese is the default UI language, with English available.
- Terminology: keep industry terms in English inside Vietnamese copy (profile, proxy, cookie, fingerprint, engine, timezone, locale, headless, API, MCP...) because users read them more easily than translations.

## Evidence on Hand

- Screenshots of the current Obra Nova UI (synthetic demo data, Dark & Light): `docs/images/en/` (English) and `docs/images/` (Vietnamese) — `main.png`, `main-light.png`, `vault.png`, `totp.png`, `profile-dialog.png`, `panel-viewer.png`, `mcp-guide.png`, `cookies.png`.
- README (vi/en) describing every feature. No user testimonials, usage numbers or customer names exist; do not invent them.

## Product Principles

1. Speed for repeated work: the most frequent actions (launch, stop, find a profile) take one click and are always in the same place.
2. State at a glance: whether a profile is running, which proxy/IP and device it presents, and anything that would leak (geo mismatch, datacenter IP) must be visible without opening it.
3. Safety over convenience for destructive or leaking actions: deleting profiles, cookies and credentials needs a clear confirmation; credentials are never shown in full.
4. One product, two surfaces: desktop and web panel offer the same tasks with the same vocabulary.
5. Honest about limits: known limitations (such as the Chrome engine's) and failures are labeled plainly, not hidden.
