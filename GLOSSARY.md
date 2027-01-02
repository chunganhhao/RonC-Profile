# RonC Profile

RonC Profile manages isolated anti-detect browser identities, their network routing, and their paired credential stores across desktop and web surfaces.

## Language

**Profile**:
A persistent browser identity combining a fixed browser engine, device fingerprint, cookies, open tabs, and optional network routing.
_Avoid_: Account, container, browser instance

**Browser Core**:
A managed browser binary build for either the Camoufox engine or the Chrome engine that a **Profile** binds to for launch.
_Avoid_: Browser engine binary, runtime, kernel

**VPN Tunnel**:
A built-in userspace network route for a **Profile** without a dedicated proxy, offered in two modes: **Quick Free VPN** (shared Cloudflare WARP route) or **Per-Profile WireGuard** (isolated route from a WireGuard configuration).
_Avoid_: Free proxy, system VPN

**Secrets Vault**:
An encrypted credential store for logins, passwords, and sensitive notes, optionally paired with the **2FA Vault** and recoverable via an offline recovery key.
_Avoid_: Password manager, keychain

**2FA Vault**:
An encrypted authenticator store holding time-based and counter-based one-time codes for accounts managed alongside a **Profile**, paired with the **Secrets Vault**.
_Avoid_: OTP tab, authenticator plugin

**Stability Bar**:
The verification threshold required before marking a core pillar release-ready: passing automated checks plus live end-to-end smoke verification across macOS, Windows, and Linux.
_Avoid_: Done, tested, green CI
