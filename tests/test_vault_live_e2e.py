"""Reusable opt-in live E2E suite for Unified Secrets Vault (set RONC_LIVE_E2E=1).

Uses isolated temporary stores, forbids real ProfileManager construction, runs a
real loopback FastAPI/Uvicorn server with lifespan off, asserts Cache-Control:
no-store on every Vault/2FA response, and never touches NSPasteboard.generalPasteboard().
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import threading
import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager, closing, suppress
from pathlib import Path

import httpx
import pytest
import uvicorn

from src.api.app import create_app
from src.core.container import Container
from src.services.profile import manager as pm_mod
from src.services.totp.vault import TotpVaultService
from src.services.vault.coordinator import VaultCoordinator
from src.services.vault.secrets_vault import SecretsVaultService

pytestmark = [
    pytest.mark.live_e2e,
    pytest.mark.skipif(
        os.getenv("RONC_LIVE_E2E") != "1",
        reason="Set RONC_LIVE_E2E=1 to run live browser/AppKit Vault E2E",
    ),
]


def _find_chromium_binary() -> str | None:
    roots: list[Path] = []
    env_root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if env_root and env_root != "0":
        roots.append(Path(env_root))
    if sys.platform == "darwin":
        roots.append(Path.home() / "Library/Caches/ms-playwright")
        patterns = (
            "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell",
            "chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium",
        )
    elif sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
        roots.append(Path(local_app) / "ms-playwright")
        patterns = (
            "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell.exe",
            "chromium_headless_shell-*/chrome-win*/headless_shell.exe",
            "chromium-*/chrome-win*/chrome.exe",
        )
    else:
        cache_home = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
        roots.append(Path(cache_home) / "ms-playwright")
        patterns = (
            "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell",
            "chromium_headless_shell-*/chrome-linux*/headless_shell",
            "chromium-*/chrome-linux*/chrome",
        )
    for root in roots:
        if not root.is_dir():
            continue
        for pattern in patterns:
            matches = sorted(p for p in root.glob(pattern) if p.is_file())
            if matches:
                return str(matches[-1])
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _EmptyProfileManager:
    def list_profiles(self):
        return []

    def list_all(self):
        return []

    def get_profile(self, _name):
        return None

    def get(self, _name):
        return None

    def get_all(self):
        return []


class _RouteGate:
    """Bounded route synchronization gate that propagates handler errors promptly."""

    def __init__(self, timeout: float = 10.0) -> None:
        self.timeout = timeout
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.error: BaseException | None = None

    def fail(self, exc: BaseException) -> None:
        if self.error is None:
            self.error = exc
        self.started.set()
        self.release.set()

    def raise_if_failed(self) -> None:
        if self.error is not None:
            raise self.error

    async def wait_started(self, label: str = "route") -> None:
        try:
            await asyncio.wait_for(self.started.wait(), timeout=self.timeout)
        except asyncio.TimeoutError as exc:
            self.release.set()
            raise AssertionError(f"Timed out after {self.timeout}s waiting for {label}") from exc
        self.raise_if_failed()

    async def wait_release(self) -> None:
        try:
            await asyncio.wait_for(self.release.wait(), timeout=self.timeout)
        except asyncio.TimeoutError as exc:
            self.fail(AssertionError(f"Timed out after {self.timeout}s waiting to release route"))
            raise exc

    def close(self) -> None:
        self.release.set()


class LiveVaultServer:
    """Isolated loopback FastAPI/Uvicorn harness backed solely by tmp_path."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        encrypted_pw: str | None = "old-2fa-pw",
        paired_pw: str | None = None,
        require_browser: bool = True,
    ) -> None:
        self.tmp_path = tmp_path
        self.require_browser = require_browser
        self.secrets_path = str(tmp_path / "secrets_vault.json")
        self.totp_path = str(tmp_path / "totp_vault.json")
        self.prefs_path = str(tmp_path / "preferences.json")
        self.sv = SecretsVaultService(self.secrets_path)
        self.tv = TotpVaultService(self.totp_path)
        self.vc = VaultCoordinator(self.sv, self.tv)
        self.tv.add_entry(issuer="GitHub", account="dev@example.com", secret="JBSWY3DPEHPK3PXP")
        self.tv.add_entry(issuer="Stripe", account="ops@example.com", secret="KRSXG5CTMVRXEZLU")
        if encrypted_pw:
            self.tv.set_master_password(encrypted_pw)
        if paired_pw:
            self.vc.setup(paired_pw, current_totp_password=encrypted_pw)
            self.vc.lock_all()

        self.container = Container()
        self.container._instances["pm"] = _EmptyProfileManager()
        self.container._instances["sv"] = self.sv
        self.container._instances["tv"] = self.tv
        self.container._instances["vc"] = self.vc
        assert self.container.vault_coordinator is self.vc
        assert self.container.totp_vault is self.tv
        assert self.container.secrets_vault is self.sv
        assert Path(self.vc.secrets_path).resolve().parent == tmp_path.resolve()
        assert Path(self.vc.totp_path).resolve().parent == tmp_path.resolve()

        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.app = create_app(
            self.container,
            self_url=self.base_url,
            preferences_file=self.prefs_path,
        )
        self.server = uvicorn.Server(
            uvicorn.Config(
                self.app,
                host="127.0.0.1",
                port=self.port,
                log_level="error",
                lifespan="off",
            )
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.no_store_ok = 0
        self.no_store_total = 0
        self.browser_no_store_total = 0
        self.direct_no_store_total = 0

    def track_response(self, resp, *, source: str = "browser") -> None:
        url = str(resp.url)
        if "/api/v1/vault" in url or "/api/v1/totp" in url:
            self.no_store_total += 1
            if source == "browser":
                self.browser_no_store_total += 1
            else:
                self.direct_no_store_total += 1
            cc = resp.headers.get("cache-control", "")
            if "no-store" in cc.lower():
                self.no_store_ok += 1

    def assert_no_store_httpx(self, resp: httpx.Response) -> httpx.Response:
        self.track_response(resp, source="direct")
        cc = resp.headers.get("cache-control", "")
        assert "no-store" in cc.lower(), (
            f"Missing Cache-Control: no-store on direct HTTPX response {resp.url} (got {cc!r})"
        )
        return resp

    def __enter__(self) -> LiveVaultServer:
        self.thread.start()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{self.base_url}/api/v1/health", timeout=0.5).status_code == 200:
                    return self
            except Exception:
                time.sleep(0.05)
        self.__exit__(RuntimeError, RuntimeError("startup failed"), None)
        raise RuntimeError("LiveVaultServer failed to start within 8s")

    def __exit__(self, exc_type, _exc, _tb) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=3.0)
        if exc_type is None:
            assert self.no_store_ok == self.no_store_total, (
                f"Missing Cache-Control: no-store ({self.no_store_ok}/{self.no_store_total})"
            )
            if self.require_browser:
                assert self.browser_no_store_total > 0, (
                    "Expected at least one observed browser Vault/2FA response"
                )


def _forbid_real_pm(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_a, **_kw):
        raise AssertionError("FORBIDDEN: real ProfileManager constructed!")

    monkeypatch.setattr(pm_mod, "ProfileManager", _boom)


async def _open_standalone_2fa_security(page, unlock_pw: str = "old-2fa-pw") -> None:
    await page.click("#vault-btn")
    await page.wait_for_selector("#vlt-open-2fa-btn")
    await page.click("#vlt-open-2fa-btn")
    await page.wait_for_selector("#tv-unlock-pw")
    await page.fill("#tv-unlock-pw", unlock_pw)
    await page.click("#tv-unlock-btn")
    await page.wait_for_selector(".totp-tab")
    await page.locator(".totp-tab").nth(2).click()
    await page.wait_for_selector("#tv-pw-cur")


def test_live_r15_manage_2fa_copy_uses_native_clipboard_and_clears_on_lock(
    tmp_path, monkeypatch, live_browser
):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        with LiveVaultServer(tmp_path, encrypted_pw="old-2fa-pw", paired_pw="MasterPass!99") as env:
            init_script = """
                        window.__clipLog = { nativeWrites: [], nativeClears: [], webWrites: [] };
                        window.pywebview = {
                          api: {
                            clipboard_write: async (v) => { window.__clipLog.nativeWrites.push(v); return { supported: true, ok: true }; },
                            clipboard_clear_if_matches: async (v) => { window.__clipLog.nativeClears.push(v); return { supported: true, ok: true, cleared: true }; },
                          }
                        };
                        Object.defineProperty(navigator, 'clipboard', {
                          configurable: true,
                          value: {
                            writeText: async (v) => { window.__clipLog.webWrites.push(v); },
                            readText: async () => { throw Object.assign(new Error('NotAllowed'), { name: 'NotAllowedError' }); },
                          }
                        });
                        """
            async with _open_app_page(browser, env, init_script=init_script) as page:
                await page.click("#vault-btn")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_selector("[data-vlt-sec='totp']")
                await page.click("[data-vlt-sec='totp']")
                await page.wait_for_selector("#vlt-manage-2fa-btn")
                await page.locator("#vlt-detail-pane button", has_text="Copy").first.click()
                await page.wait_for_function(
                    "() => window.__clipLog.nativeWrites.length >= 1 && !!vaultLastCopiedSecret",
                    timeout=5000,
                )
                vault_copy = await page.evaluate(
                    "() => ({ nW: window.__clipLog.nativeWrites.length, wW: window.__clipLog.webWrites.length, tracked: !!vaultLastCopiedSecret })"
                )
                assert vault_copy == {"nW": 1, "wW": 0, "tracked": True}

                await page.click("#vlt-manage-2fa-btn")
                await page.wait_for_selector("#modal-root .totp-code-box")
                await page.evaluate(
                    "() => { window.__clipLog.nativeWrites = []; window.__clipLog.nativeClears = []; window.__clipLog.webWrites = []; vaultLastCopiedSecret = null; }"
                )
                await page.locator("#modal-root .totp-code-box").first.click()
                await page.wait_for_function(
                    "() => window.__clipLog.nativeWrites.length >= 1 && !!vaultLastCopiedSecret",
                    timeout=5000,
                )
                modal_copy = await page.evaluate(
                    "() => ({ nW: window.__clipLog.nativeWrites.length, wW: window.__clipLog.webWrites.length, tracked: !!vaultLastCopiedSecret })"
                )
                assert modal_copy == {"nW": 1, "wW": 0, "tracked": True}

                await page.locator("#modal-root .modal-head button", has_text="Lock").click()
                await page.wait_for_function(
                    "() => window.__clipLog.nativeClears.length >= 1", timeout=5000
                )
                clears = await page.evaluate("() => window.__clipLog.nativeClears.length")
                assert clears >= 1
                assert env.no_store_total > 0

    loop.run_until_complete(_run())


def test_live_r15_reload_and_lock_during_change_show_outcome_and_clear_on_unlock(
    tmp_path, monkeypatch, live_browser
):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        # 1. Reload after dropped Change (committed 200 & rejected 403) + Setup open-wait
        for idx, (outcome, cur_pw, exp_status, exp_text) in enumerate(
            [
                ("committed", "old-2fa-pw", 200, "2FA password changed"),
                ("rejected", "wrong-old-pw", 403, "2FA password change rejected"),
            ]
        ):
            sub = tmp_path / f"reload_{idx}_{outcome}"
            sub.mkdir()
            with LiveVaultServer(sub, encrypted_pw="old-2fa-pw") as env:
                async with _open_app_page(browser, env, pause_clock=True) as page:
                    await _open_standalone_2fa_security(page)
                    await page.fill("#tv-pw-cur", cur_pw)
                    await page.fill("#tv-pw-new", "new-2fa-pw")
                    await page.fill("#tv-pw-conf", "new-2fa-pw")

                    captured = {}

                    def _make_capture(target):
                        async def _capture_and_abort(route):
                            req = route.request
                            target["url"] = req.url
                            target["body"] = req.post_data_buffer
                            target["headers"] = {
                                k: v
                                for k, v in req.headers.items()
                                if k.lower()
                                in ("content-type", "x-totp-password-op", "origin", "host")
                            }
                            await route.abort("failed")

                        return _capture_and_abort

                    await page.route("**/api/v1/totp/password", _make_capture(captured))
                    await page.click("#tv-pw-save-btn")
                    await page.wait_for_function(
                        "() => !!sessionStorage.getItem('foxprofile.totpPwOpPending')"
                    )
                    await page.unroute("**/api/v1/totp/password")

                    await _reload_app(page)
                    await page.click("#vault-btn")
                    await page.wait_for_selector("#vlt-setup-cancel-op-btn")
                    assert await page.locator("#vlt-setup-cancel-op-btn").count() == 1

                    async with httpx.AsyncClient() as client:
                        r = env.assert_no_store_httpx(
                            await client.post(
                                captured["url"],
                                content=captured["body"],
                                headers=captured["headers"],
                                timeout=10.0,
                            )
                        )
                        assert r.status_code == exp_status

                    await page.click("#vlt-open-2fa-btn")
                    await page.wait_for_selector("#tv-unlock-pw")
                    await page.wait_for_function(
                        f"() => document.querySelector('#modal-root')?.innerText.includes({exp_text!r})"
                    )
                    assert (
                        await page.evaluate(
                            "() => sessionStorage.getItem('foxprofile.totpPwOpPending')"
                        )
                        is None
                    )

        # 2. Lock during in-flight Change -> outcome shown on Lock card, cleared after Unlock
        sub2 = tmp_path / "lock_inflight"
        sub2.mkdir()
        with LiveVaultServer(sub2, encrypted_pw="old-2fa-pw") as env:
            async with _open_app_page(browser, env) as page:
                await _open_standalone_2fa_security(page)
                await page.fill("#tv-pw-cur", "old-2fa-pw")
                await page.fill("#tv-pw-new", "new-2fa-pw")
                await page.fill("#tv-pw-conf", "new-2fa-pw")

                pw_gate = _RouteGate(timeout=10.0)

                async def hold_pw_reply(route):
                    try:
                        r = await _fetch_tracked(route, env, timeout_ms=10000)
                        assert r.status == 200
                        pw_gate.started.set()
                        await pw_gate.wait_release()
                        await route.fulfill(response=r)
                    except BaseException as exc:
                        pw_gate.fail(exc)
                        await route.abort("failed")

                await page.route("**/api/v1/totp/password", hold_pw_reply)
                try:
                    await page.click("#tv-pw-save-btn")
                    await pw_gate.wait_started("POST /totp/password")
                    await page.locator("#modal-root .modal-head button", has_text="Lock").click()
                    await page.wait_for_selector("#tv-unlock-pw")
                    pw_gate.release.set()
                    await page.wait_for_function(
                        "() => document.querySelector('#modal-root')?.innerText.includes('2FA password changed')"
                    )
                    pw_gate.raise_if_failed()
                finally:
                    pw_gate.close()
                await page.fill("#tv-unlock-pw", "new-2fa-pw")
                await page.click("#tv-unlock-btn")
                await page.wait_for_selector(".totp-tab")
                await page.locator(".totp-tab").nth(2).click()
                await page.wait_for_selector("#tv-pw-cur")
                assert "2FA password changed" not in await page.locator("#modal-root").inner_text()

        # 3. Normal Change -> Lock -> Unlock -> no stale notice on Lock card or Security
        sub3 = tmp_path / "normal_change_lock_unlock"
        sub3.mkdir()
        with LiveVaultServer(sub3, encrypted_pw="old-2fa-pw") as env:
            async with _open_app_page(browser, env) as page:
                await _open_standalone_2fa_security(page)
                await page.fill("#tv-pw-cur", "old-2fa-pw")
                await page.fill("#tv-pw-new", "new-2fa-pw")
                await page.fill("#tv-pw-conf", "new-2fa-pw")
                await page.click("#tv-pw-save-btn")
                await page.wait_for_function(
                    "() => document.querySelector('#modal-root')?.innerText.includes('2FA password changed')"
                )
                await page.locator("#modal-root .modal-head button", has_text="Lock").click()
                await page.wait_for_selector("#tv-unlock-pw")
                assert "2FA password changed" not in await page.locator("#modal-root").inner_text()
                await page.fill("#tv-unlock-pw", "new-2fa-pw")
                await page.click("#tv-unlock-btn")
                await page.wait_for_selector(".totp-tab")
                await page.locator(".totp-tab").nth(2).click()
                await page.wait_for_selector("#tv-pw-cur")
                assert "2FA password changed" not in await page.locator("#modal-root").inner_text()

    loop.run_until_complete(_run())


def test_live_r15_settings_rotate_double_click_single_post_and_ok_notice(
    tmp_path, monkeypatch, live_browser
):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        with LiveVaultServer(tmp_path, encrypted_pw="old-2fa-pw", paired_pw="MasterPass!99") as env:
            async with _open_app_page(browser, env) as page:
                await page.click("#vault-btn")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_selector("#vlt-settings-btn")
                await page.click("#vlt-settings-btn")
                await page.wait_for_selector("#vs-rot-btn")
                await page.fill("#vs-rot-cur", "MasterPass!99")
                await page.fill("#vs-rot-new", "MasterPass!100")

                rot_statuses = []
                rot_gate = _RouteGate(timeout=10.0)

                async def slow_rot(route):
                    try:
                        rot_gate.started.set()
                        await rot_gate.wait_release()
                        r = await _fetch_tracked(route, env, timeout_ms=15000)
                        rot_statuses.append(r.status)
                        await route.fulfill(response=r)
                    except BaseException as exc:
                        rot_gate.fail(exc)
                        await route.abort("failed")

                await page.route("**/api/v1/vault/password", slow_rot)
                try:
                    await page.click("#vs-rot-btn")
                    await rot_gate.wait_started("POST /vault/password")
                    assert await page.eval_on_selector("#vs-rot-btn", "el => el.disabled")
                    await page.click("#vs-rot-btn", force=True)
                    await asyncio.sleep(0.15)
                    rot_gate.release.set()
                    await page.wait_for_selector("#vlt-unlock-pw")
                    rot_gate.raise_if_failed()
                    gate_msg = await page.locator("#vault-overlay .msg").inner_text()
                    assert rot_statuses == [200]
                    assert "Master Password rotated" in gate_msg
                finally:
                    rot_gate.close()

    loop.run_until_complete(_run())


def test_live_r14_controls_change_setup_and_cancel_poll_fencing(
    tmp_path, monkeypatch, live_browser
):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        # 1. Direct Change -> Setup clears stale current input, keeps Vault draft -> Setup 200 -> Item 201
        sub1 = tmp_path / "ctrl_change_setup"
        sub1.mkdir()
        with LiveVaultServer(sub1, encrypted_pw="old-2fa-pw") as env:
            async with _open_app_page(browser, env) as page:
                await page.click("#vault-btn")
                await page.wait_for_selector("#vlt-setup-cur-totp")
                await page.fill("#vlt-setup-cur-totp", "old-2fa-pw")
                await page.fill("#vlt-setup-pw", "MasterVault!42")
                await page.fill("#vlt-setup-conf", "MasterVault!42")
                await page.click("#vlt-open-2fa-btn")
                await page.fill("#tv-unlock-pw", "old-2fa-pw")
                await page.click("#tv-unlock-btn")
                await page.wait_for_selector(".totp-tab")
                await page.locator(".totp-tab").nth(2).click()
                await page.fill("#tv-pw-cur", "old-2fa-pw")
                await page.fill("#tv-pw-new", "new-2fa-pw")
                await page.fill("#tv-pw-conf", "new-2fa-pw")
                await page.click("#tv-pw-save-btn")
                await page.wait_for_function(
                    "() => document.querySelector('#modal-root')?.innerText.includes('2FA password changed')"
                )
                await page.keyboard.press("Escape")
                assert await page.input_value("#vlt-setup-cur-totp") == ""
                assert await page.input_value("#vlt-setup-pw") == "MasterVault!42"
                assert (
                    "2FA password changed"
                    in await page.locator("#vlt-setup-form p[role='status']").inner_text()
                )
                await page.fill("#vlt-setup-cur-totp", "new-2fa-pw")
                async with page.expect_response(
                    lambda r: r.url.endswith("/api/v1/vault/setup")
                ) as setup_resp:
                    await page.click("#vlt-setup-submit")
                assert (await setup_resp.value).status == 200
                await page.wait_for_selector("#vlt-new-btn")
                await page.click("#vlt-new-btn")
                await page.fill("#ve-title", "Demo Login")
                async with page.expect_response(
                    lambda r: r.url.endswith("/api/v1/vault/items") and r.request.method == "POST"
                ) as item_resp:
                    await page.click("#ve-save-btn")
                assert (await item_resp.value).status == 201

        # 2. Security Cancel held across virtual 1s poll stays disabled, sends 1 POST, fences late write with 409
        sub2 = tmp_path / "ctrl_cancel_poll"
        sub2.mkdir()
        with LiveVaultServer(sub2, encrypted_pw="old-2fa-pw") as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                await page.click("#vault-btn")
                await page.wait_for_selector("#vlt-setup-cur-totp")
                await page.fill("#vlt-setup-cur-totp", "old-2fa-pw")
                await page.fill("#vlt-setup-pw", "MasterVault!42")
                await page.fill("#vlt-setup-conf", "MasterVault!42")
                await page.click("#vlt-open-2fa-btn")
                await page.fill("#tv-unlock-pw", "old-2fa-pw")
                await page.click("#tv-unlock-btn")
                await page.wait_for_selector(".totp-tab")
                await page.locator(".totp-tab").nth(2).click()
                await page.fill("#tv-pw-cur", "old-2fa-pw")
                await page.fill("#tv-pw-new", "new-2fa-pw")
                await page.fill("#tv-pw-conf", "new-2fa-pw")

                captured = {}

                async def drop_write(route):
                    req = route.request
                    captured["url"] = req.url
                    captured["body"] = req.post_data_buffer
                    captured["headers"] = {
                        k: v
                        for k, v in req.headers.items()
                        if k.lower() in ("content-type", "x-totp-password-op", "origin", "host")
                    }
                    await route.abort("failed")

                cancel_gate = _RouteGate(timeout=10.0)
                cancel_posts = 0

                async def slow_cancel(route):
                    nonlocal cancel_posts
                    cancel_posts += 1
                    try:
                        cancel_gate.started.set()
                        await cancel_gate.wait_release()
                        await route.continue_()
                    except BaseException as exc:
                        cancel_gate.fail(exc)
                        await route.abort("failed")

                await page.route("**/api/v1/totp/password", drop_write)
                await page.route("**/api/v1/totp/password/cancel", slow_cancel)
                try:
                    await page.click("#tv-pw-save-btn")
                    await page.wait_for_selector("#tv-sec-cancel-op-btn")
                    await page.click("#tv-sec-cancel-op-btn")
                    await cancel_gate.wait_started("POST /totp/password/cancel")
                    await _wait_security_poll(page)
                    assert await page.eval_on_selector("#tv-sec-cancel-op-btn", "el => el.disabled")
                    cancel_gate.release.set()
                    await page.wait_for_function(
                        "() => document.querySelector('#modal-root')?.innerText.includes('2FA password change cancelled')"
                    )
                    cancel_gate.raise_if_failed()
                finally:
                    cancel_gate.close()
                async with httpx.AsyncClient() as client:
                    late_r = env.assert_no_store_httpx(
                        await client.post(
                            captured["url"],
                            content=captured["body"],
                            headers=captured["headers"],
                            timeout=10.0,
                        )
                    )
                assert late_r.status_code == 409
                assert cancel_posts == 1
                await page.keyboard.press("Escape")
                assert await page.input_value("#vlt-setup-cur-totp") == "old-2fa-pw"

    loop.run_until_complete(_run())


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS AppKit NSPasteboard only")
def test_live_r15_macos_appkit_pasteboard_concealed_and_transient():
    import AppKit

    from src.webview_app import _DesktopBridge

    pb_name = f"com.roncprofile.e2e.{uuid.uuid4().hex}"
    pb = AppKit.NSPasteboard.pasteboardWithName_(pb_name)
    try:
        bridge = _DesktopBridge(_pasteboard_factory=lambda: pb)
        assert bridge.clipboard_write("SynthSecret!123") == {"supported": True, "ok": True}
        types = [str(item) for item in (pb.types() or [])]
        assert "org.nspasteboard.ConcealedType" in types
        assert "org.nspasteboard.TransientType" in types
        assert pb.stringForType_(AppKit.NSPasteboardTypeString) == "SynthSecret!123"

        # Exact match clears secret
        assert bridge.clipboard_clear_if_matches("SynthSecret!123") == {
            "supported": True,
            "ok": True,
            "cleared": True,
        }
        assert pb.stringForType_(AppKit.NSPasteboardTypeString) is None

        # External content is preserved on clear
        assert bridge.clipboard_write("SynthSecret!456") == {"supported": True, "ok": True}
        pb.clearContents()
        pb.setString_forType_("USER-OUTSIDE", AppKit.NSPasteboardTypeString)
        assert bridge.clipboard_clear_if_matches("SynthSecret!456") == {
            "supported": True,
            "ok": True,
            "cleared": False,
        }
        assert pb.stringForType_(AppKit.NSPasteboardTypeString) == "USER-OUTSIDE"
    finally:
        pb.releaseGlobally()


@pytest.fixture(scope="module")
def live_browser():
    """Share one Chromium instance across live tests (upstream playwright-pytest pattern)."""
    chrome_bin = _find_chromium_binary()
    if chrome_bin is None:
        pytest.skip("Playwright headless Chromium binary not found")
    from playwright.async_api import async_playwright

    # One loop per module, including on Python 3.10 (before asyncio.Runner).
    with closing(asyncio.new_event_loop()) as loop:
        run = loop.run_until_complete
        stack = AsyncExitStack()
        stack.push_async_callback(loop.shutdown_default_executor)
        stack.push_async_callback(loop.shutdown_asyncgens)
        try:
            pw = run(stack.enter_async_context(async_playwright()))
            browser = run(pw.chromium.launch(headless=True, executable_path=chrome_bin))
            run(stack.enter_async_context(browser))
            yield loop, browser
        finally:
            run(stack.aclose())


async def _pause_poll_clock(page):
    await page.clock.install(time="2030-01-01T00:00:00Z")
    await page.clock.pause_at("2030-01-01T00:00:01Z")


async def _goto_app(page, url: str) -> None:
    """Wait for boot fetches (#vault-count) instead of Playwright's discouraged networkidle."""
    await page.goto(url, wait_until="domcontentloaded")
    await page.wait_for_function(
        "() => !!document.querySelector('#vault-count')?.textContent.trim()",
        timeout=5000,
    )


async def _reload_app(page) -> None:
    await page.reload(wait_until="domcontentloaded")
    await page.wait_for_function(
        "() => !!document.querySelector('#vault-count')?.textContent.trim()",
        timeout=5000,
    )


@asynccontextmanager
async def _open_app_page(
    browser,
    env: LiveVaultServer,
    *,
    pause_clock: bool = False,
    init_script: str | None = None,
):
    async with await browser.new_context() as ctx:
        page = await ctx.new_page()
        page.on("response", env.track_response)
        try:
            if init_script is not None:
                await page.add_init_script(init_script)
            if pause_clock:
                await _pause_poll_clock(page)
            await _goto_app(page, env.base_url)
            yield page
        finally:
            await page.unroute_all(behavior="ignoreErrors")


async def _wait_security_poll(page) -> None:
    poll = await _watch_vault_call(page, "totpApi")
    async with page.expect_response(
        lambda r: r.request.method == "GET" and r.url.endswith("/api/v1/totp/status"),
        timeout=5000,
    ) as status:
        await page.clock.run_for(1100)
    code = (await status.value).status
    assert code == 200, f"Security poll returned HTTP {code}"
    # loadState updates the Security tab synchronously after awaiting totpApi.
    await _wait_vault_call(poll)


async def _wait_recheck_failed(page, *, timeout=5000) -> None:
    """Wait until recheckVaultSettingsPolicy's catch and finally have both settled."""
    await page.locator(
        "#modal-root:has(#vs-policy-msg.err:visible) #vs-recheck-btn:visible:enabled"
    ).wait_for(timeout=timeout)


async def _watch_vault_call(page, name):
    """Capture one UI promise, not just the HTTP response. Restore on first match."""
    return await page.evaluate_handle(
        """name => {
            const original = window[name];
            const call = {};
            window[name] = (...args) => {
                if (name === "vaultApi" && args[1] !== "/vault/password") return original(...args);
                if (name === "totpApi" && (args[0] !== "GET" || args[1] !== "/totp/status"))
                    return original(...args);
                window[name] = original;
                return call.result = original(...args);
            };
            return call;
        }""",
        name,
    )


async def _wait_vault_call(call):
    # Register after the UI's own await (rotation handles the result synchronously).
    # Bound the wait in Python: the page clock is paused.
    try:
        await asyncio.wait_for(call.evaluate("c => c.result.then(() => true)"), timeout=5)
    finally:
        await call.dispose()


async def _fetch_tracked(route, env: LiveVaultServer, *, timeout_ms: int = 10000):
    resp = await route.fetch(timeout=timeout_ms)
    env.track_response(resp, source="direct")
    cc = resp.headers.get("cache-control", "")
    assert "no-store" in cc.lower(), (
        f"Missing Cache-Control: no-store on direct route.fetch response {resp.url} (got {cc!r})"
    )
    return resp


@pytest.mark.parametrize("late_read", [False, True], ids=["reopen-newer", "recheck-newer"])
@pytest.mark.parametrize("recheck_first", [True, False], ids=["recheck-first", "reopen-first"])
def test_live_r21_settings_snapshot_order_before_poll(
    tmp_path, monkeypatch, live_browser, late_read, recheck_first
):
    """R20 #2b + R21: vary server read order independently of browser delivery order."""
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def exercise(page, env):
        await page.click("#vault-btn")
        await page.fill("#vlt-unlock-pw", "MasterPass!99")
        await page.click("#vlt-unlock-submit")
        await page.click("#vlt-settings-btn")
        await page.select_option("#vs-autolock", "0")

        entered, release = threading.Event(), threading.Event()
        setter = env.vc.set_auto_lock_minutes

        def pause_write(*args, **kwargs):
            entered.set()
            assert release.wait(10)
            return setter(*args, **kwargs)

        env.vc.set_auto_lock_minutes = pause_write
        patch = asyncio.get_running_loop().create_future()
        read = _RouteGate()
        recheck, reopen = _RouteGate(), _RouteGate()
        snapshots = []
        back = asyncio.Event()

        async def lose_reply(route):
            try:
                patch.set_result(asyncio.create_task(_fetch_tracked(route, env, timeout_ms=15000)))
                assert await asyncio.to_thread(entered.wait, 5)
            except BaseException as exc:
                read.fail(exc)
            finally:
                await route.abort("failed")

        async def hold_status(route):
            # Back also refreshes the 2FA count. Assign the index before any await.
            idx = len(snapshots)
            snapshots.append(None)
            try:
                if idx == 0:
                    read.started.set()
                    await read.wait_release()
                response = await _fetch_tracked(route, env, timeout_ms=10000)
                data = await response.json()
                snapshots[idx] = (data["auto_lock_minutes"], data["settings_version"])
                if idx in (0, 2):
                    gate = recheck if idx == 0 else reopen
                    gate.started.set()
                    await gate.wait_release()
                await route.fulfill(response=response)
                if idx == 1:
                    back.set()
            except BaseException as exc:
                back.set()
                recheck.fail(exc)
                reopen.fail(exc)
                await route.abort("failed")

        async def commit():
            release.set()
            response = await patch.result()
            assert response.status == 200
            assert await response.json() == {"auto_lock_minutes": 0, "settings_version": 1}

        status = "**/api/v1/vault/status"
        settings = "**/api/v1/vault/settings"
        await page.route(settings, lose_reply, times=1)
        await page.route(status, hold_status)
        try:
            recheck_call = await _watch_vault_call(page, "recheckVaultSettingsPolicy")
            await page.click("#vs-save-btn")
            await read.wait_started("recheck before read")
            if not late_read:
                read.release.set()
                await recheck.wait_started("recheck 15/v0")
                await commit()
            await page.keyboard.press("Escape")
            await page.click("#vlt-back-btn")
            await asyncio.wait_for(back.wait(), 5)
            reopen.raise_if_failed()
            await page.click("#vault-btn")
            await reopen.wait_started("reopen status")
            if late_read:
                await commit()
                read.release.set()
                await recheck.wait_started("recheck Off/v1")

            for gate in [recheck, reopen] if recheck_first else [reopen, recheck]:
                async with page.expect_response(status, timeout=5000) as delivered:
                    gate.release.set()
                await (await delivered.value).finished()
                gate.raise_if_failed()
                if gate is reopen:
                    await page.wait_for_selector("#vlt-autolock-pill")
                else:
                    await _wait_vault_call(recheck_call)
                if (gate is recheck) == late_read:
                    await page.wait_for_function(
                        "() => !vaultSettingsSaveUnconfirmed && vaultSettingsVersion === 1",
                        timeout=5000,
                    )
                else:
                    await page.wait_for_function(
                        "() => !vaultSettingsSaveUnconfirmed", timeout=5000
                    )

            pill = await page.inner_text("#vlt-autolock-pill")
            assert "Off" in pill or "Tắt" in pill
            assert await page.is_visible("#vlt-back-btn")
            assert await page.is_visible("#vlt-lock-btn")
            await page.click("#vlt-settings-btn")
            assert await page.input_value("#vs-autolock") == "0"
            assert not await page.is_visible("#vs-policy-msg")
            assert not await page.is_visible("#vs-recheck-btn")
            old, new = (15, 0), (0, 1)
            assert snapshots == ([new, old, old] if late_read else [old, new, new])
            await page.unroute(status)
            async with page.expect_response(settings) as saved:
                await page.click("#vs-save-btn")
            result = await saved.value
            assert result.request.headers["x-vault-settings-version"] == "1"
            assert await result.json() == {"auto_lock_minutes": 0, "settings_version": 2}
            await page.wait_for_selector("#vs-policy-msg.ok")
            await page.keyboard.press("Escape")
            await page.click("#vlt-lock-btn")
            await page.fill("#vlt-unlock-pw", "MasterPass!99")
            async with page.expect_response(status) as unlocked:
                await page.click("#vlt-unlock-submit")
            assert (await (await unlocked.value).json())["auto_lock_minutes"] == 0
        finally:
            release.set()
            for gate in (read, recheck, reopen):
                gate.close()
            if patch.done():
                await asyncio.gather(patch.result(), return_exceptions=True)
            env.vc.set_auto_lock_minutes = setter

    async def run():
        with LiveVaultServer(tmp_path, paired_pw="MasterPass!99") as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                await exercise(page, env)

    loop.run_until_complete(run())


def test_live_r16_settings_save_serialized_across_reopen_and_post_unlock_policy(
    tmp_path, monkeypatch, live_browser
):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        with LiveVaultServer(tmp_path, encrypted_pw="old-2fa-pw", paired_pw="MasterPass!99") as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                await page.click("#vault-btn")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_selector("#vlt-settings-btn")
                await page.click("#vlt-settings-btn")
                await page.wait_for_selector("#vs-autolock")
                await page.select_option("#vs-autolock", "0")

                gate = _RouteGate(timeout=10.0)
                second_gate = _RouteGate()
                patch_values = []

                async def hold_first_patch(route):
                    try:
                        req = route.request
                        payload = req.post_data_json
                        patch_values.append(payload.get("auto_lock_minutes"))
                        current = gate if len(patch_values) == 1 else second_gate
                        current.started.set()
                        await current.wait_release()
                        await route.continue_()
                    except BaseException as exc:
                        gate.fail(exc)
                        second_gate.fail(exc)
                        await route.abort("failed")

                await page.route("**/api/v1/vault/settings", hold_first_patch)
                try:
                    await page.click("#vs-save-btn")
                    await gate.wait_started("PATCH /vault/settings Off")
                    await page.keyboard.press("Escape")
                    await page.click("#vlt-settings-btn")
                    await page.wait_for_selector("#vs-save-btn")
                    assert await page.eval_on_selector("#vs-save-btn", "el => el.disabled")
                    assert await page.eval_on_selector("#vs-autolock", "el => el.disabled")
                    await page.click("#vs-save-btn", force=True)
                    await asyncio.sleep(0.1)
                    assert patch_values == [0]
                    gate.release.set()
                    await page.wait_for_function(
                        "() => !document.querySelector('#vs-save-btn')?.disabled"
                    )
                    gate.raise_if_failed()
                    assert await page.input_value("#vs-autolock") == "0"
                    policy = page.locator("#vs-policy-msg")
                    assert await policy.inner_text() == "Settings saved."
                    await page.select_option("#vs-autolock", "5")
                    assert await policy.is_hidden()
                    async with page.expect_response(
                        lambda r: r.url.endswith("/vault/vaults?poll=true")
                    ):
                        await page.clock.run_for(4000)
                    assert await page.input_value("#vs-autolock") == "5"
                    assert await policy.is_hidden()
                    async with page.expect_response(
                        lambda r: (
                            r.url.endswith("/api/v1/vault/settings") and r.request.method == "PATCH"
                        )
                    ) as save5_resp:
                        await page.click("#vs-save-btn")
                        await second_gate.wait_started("pending 5m")
                        assert await policy.inner_text() == "Working..."
                        assert await page.is_disabled("#vs-save-btn")
                        assert env.sv.auto_lock_minutes == 0
                        second_gate.release.set()
                    assert (await save5_resp.value).status == 200
                    second_gate.raise_if_failed()
                    await page.wait_for_selector("#vs-policy-msg.ok")
                    assert await policy.inner_text() == "Settings saved."
                finally:
                    gate.close()
                    second_gate.close()

                await page.keyboard.press("Escape")
                await page.click("#vlt-lock-btn")
                await page.wait_for_selector("#vlt-unlock-pw")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                async with page.expect_response(
                    lambda r: r.url.endswith("/api/v1/vault/status") and r.request.method == "GET"
                ) as st_resp:
                    await page.click("#vlt-unlock-submit")
                st_json = await (await st_resp.value).json()
                assert st_json["auto_lock_minutes"] == 5
                await page.wait_for_selector("#vlt-settings-btn")
                await page.click("#vlt-settings-btn")
                await page.wait_for_selector("#vs-autolock")
                assert await page.input_value("#vs-autolock") == "5"

    loop.run_until_complete(_run())


def test_live_r16_rotation_poll_lock_lost_reply_and_new_unlock(tmp_path, monkeypatch, live_browser):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        # 1. Delayed 200 across virtual 4s poll seeing Locked -> shows confirmation + unlocks with new pw
        sub1 = tmp_path / "rot_poll_lock_200"
        sub1.mkdir()
        with LiveVaultServer(sub1, encrypted_pw="old-2fa-pw", paired_pw="MasterPass!99") as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                await page.click("#vault-btn")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_selector("#vlt-settings-btn")
                await page.click("#vlt-settings-btn")
                await page.fill("#vs-rot-cur", "MasterPass!99")
                await page.fill("#vs-rot-new", "MasterPass!100")

                gate = _RouteGate(timeout=12.0)

                async def hold_committed_rot(route):
                    try:
                        r = await _fetch_tracked(route, env, timeout_ms=15000)
                        assert r.status == 200
                        gate.started.set()
                        await gate.wait_release()
                        await route.fulfill(response=r)
                    except BaseException as exc:
                        gate.fail(exc)
                        await route.abort("failed")

                await page.route("**/api/v1/vault/password", hold_committed_rot)
                try:
                    await page.click("#vs-rot-btn")
                    await gate.wait_started("POST /vault/password")
                    assert await page.eval_on_selector("#vs-save-btn", "el => el.disabled")
                    await page.clock.run_for(4000)
                    await page.wait_for_selector("#vlt-unlock-pw", timeout=5000)
                    assert (
                        "Master Password rotated"
                        not in await page.locator("#vault-overlay .msg").inner_text()
                    )
                    gate.release.set()
                    await page.wait_for_function(
                        "() => document.querySelector('#vault-overlay .msg')?.innerText.includes('Master Password rotated')"
                    )
                    gate.raise_if_failed()
                finally:
                    gate.close()

                await page.fill("#vlt-unlock-pw", "MasterPass!100")
                async with page.expect_response(
                    lambda r: r.url.endswith("/api/v1/vault/unlock")
                ) as ul_resp:
                    await page.click("#vlt-unlock-submit")
                assert (await ul_resp.value).status == 200

        # 2. Lost reply -> shows unconfirmed message (never rotated ok)
        sub2 = tmp_path / "rot_lost_reply"
        sub2.mkdir()
        with LiveVaultServer(sub2, encrypted_pw="old-2fa-pw", paired_pw="MasterPass!99") as env:
            async with _open_app_page(browser, env) as page:
                await page.click("#vault-btn")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_selector("#vlt-settings-btn")
                await page.click("#vlt-settings-btn")
                await page.fill("#vs-rot-cur", "MasterPass!99")
                await page.fill("#vs-rot-new", "MasterPass!100")
                await page.route("**/api/v1/vault/password", lambda route: route.abort("failed"))
                await page.click("#vs-rot-btn")
                await page.wait_for_selector("#vlt-unlock-pw")
                txt = await page.locator("#vault-overlay .msg").inner_text()
                assert "could not be confirmed" in txt
                assert "Master Password rotated" not in txt

        # 3. Poll locks, user unlocks NEW session before delayed 200 -> new session stays unlocked
        sub3 = tmp_path / "rot_new_unlock_before_200"
        sub3.mkdir()
        with LiveVaultServer(sub3, encrypted_pw="old-2fa-pw", paired_pw="MasterPass!99") as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                await page.click("#vault-btn")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_selector("#vlt-settings-btn")
                await page.click("#vlt-settings-btn")
                await page.fill("#vs-rot-cur", "MasterPass!99")
                await page.fill("#vs-rot-new", "MasterPass!100")

                gate3 = _RouteGate(timeout=12.0)

                async def hold_rot3(route):
                    try:
                        r = await _fetch_tracked(route, env, timeout_ms=15000)
                        assert r.status == 200
                        gate3.started.set()
                        await gate3.wait_release()
                        await route.fulfill(response=r)
                    except BaseException as exc:
                        gate3.fail(exc)
                        await route.abort("failed")

                await page.route("**/api/v1/vault/password", hold_rot3)
                try:
                    rotation = await _watch_vault_call(page, "vaultApi")
                    await page.click("#vs-rot-btn")
                    await gate3.wait_started("POST /vault/password #3")
                    await page.clock.run_for(4000)
                    await page.wait_for_selector("#vlt-unlock-pw", timeout=5000)
                    await page.fill("#vlt-unlock-pw", "MasterPass!100")
                    await page.click("#vlt-unlock-submit")
                    await page.wait_for_selector("#vlt-settings-btn")
                    async with page.expect_response(
                        "**/api/v1/vault/password", timeout=5000
                    ) as rot3_resp:
                        gate3.release.set()
                    await (await rot3_resp.value).finished()
                    await _wait_vault_call(rotation)
                    gate3.raise_if_failed()
                    assert await page.locator("#vlt-settings-btn").count() == 1
                    assert await page.locator("#vlt-unlock-pw").count() == 0
                finally:
                    gate3.close()

    loop.run_until_complete(_run())


def test_live_r16_reload_both_read_orders_and_direct_403_during_lock(
    tmp_path, monkeypatch, live_browser
):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        # 1. Reload race: both Setup-first and Dialog-first orders for committed & rejected
        for idx, (order, cur_pw, exp_status, exp_text) in enumerate(
            [
                ("setup_first", "old-2fa-pw", 200, "2FA password changed"),
                ("setup_first", "wrong-old-pw", 403, "2FA password change rejected"),
                ("dialog_first", "old-2fa-pw", 200, "2FA password changed"),
                ("dialog_first", "wrong-old-pw", 403, "2FA password change rejected"),
            ]
        ):
            sub = tmp_path / f"order_{idx}_{order}_{exp_status}"
            sub.mkdir()
            with LiveVaultServer(sub, encrypted_pw="old-2fa-pw") as env:
                async with _open_app_page(browser, env) as page:
                    await _open_standalone_2fa_security(page)
                    await page.fill("#tv-pw-cur", cur_pw)
                    await page.fill("#tv-pw-new", "new-2fa-pw")
                    await page.fill("#tv-pw-conf", "new-2fa-pw")

                    captured = {}

                    def _make_cap(target):
                        async def _cap(route):
                            req = route.request
                            target["url"] = req.url
                            target["body"] = req.post_data_buffer
                            target["headers"] = {
                                k: v
                                for k, v in req.headers.items()
                                if k.lower()
                                in ("content-type", "x-totp-password-op", "origin", "host")
                            }
                            await route.abort("failed")

                        return _cap

                    await page.route("**/api/v1/totp/password", _make_cap(captured))
                    await page.click("#tv-pw-save-btn")
                    await page.wait_for_function(
                        "() => !!sessionStorage.getItem('foxprofile.totpPwOpPending')"
                    )
                    await page.unroute("**/api/v1/totp/password")
                    await _reload_app(page)
                    async with httpx.AsyncClient() as client:
                        r = env.assert_no_store_httpx(
                            await client.post(
                                captured["url"],
                                content=captured["body"],
                                headers=captured["headers"],
                                timeout=10.0,
                            )
                        )
                        assert r.status_code == exp_status

                    gates = [_RouteGate(timeout=10.0), _RouteGate(timeout=10.0)]
                    status_seen = []

                    def _make_hold_status(gate_list, seen_list):
                        status_idx = 0

                        async def _hold(route):
                            nonlocal status_idx
                            my_i = status_idx
                            status_idx += 1
                            seen_list.append(my_i)
                            if my_i >= len(gate_list):
                                await route.continue_()
                                return
                            g = gate_list[my_i]
                            try:
                                r2 = await _fetch_tracked(route, env, timeout_ms=10000)
                                g.started.set()
                                await g.wait_release()
                                await route.fulfill(response=r2)
                            except BaseException as exc:
                                g.fail(exc)
                                await route.abort("failed")

                        return _hold

                    await page.route("**/api/v1/totp/status", _make_hold_status(gates, status_seen))
                    try:
                        await page.click("#vault-btn")
                        await gates[0].wait_started("Setup /totp/status")
                        await page.click("#vlt-open-2fa-btn")
                        await gates[1].wait_started("Dialog /totp/status")
                        first_i, second_i = (0, 1) if order == "setup_first" else (1, 0)
                        gates[first_i].release.set()
                        await page.wait_for_function(
                            f"() => document.querySelector('#modal-root')?.innerText.includes({exp_text!r})"
                        )
                        assert (
                            exp_text
                            in await page.locator("#vlt-setup-form p[role='status']").inner_text()
                        )
                        async with page.expect_response(
                            "**/api/v1/totp/status", timeout=5000
                        ) as second_resp:
                            gates[second_i].release.set()
                        await (await second_resp.value).finished()
                        await page.wait_for_load_state("networkidle")
                        for g in gates:
                            g.raise_if_failed()
                        assert exp_text in await page.locator("#modal-root").inner_text(), (
                            f"Lost dialog notice after follow-up reads ({order}/{exp_status}, seen={status_seen})"
                        )
                        assert (
                            exp_text
                            in await page.locator("#vlt-setup-form p[role='status']").inner_text()
                        ), (
                            f"Lost setup notice after follow-up reads ({order}/{exp_status}, seen={status_seen})"
                        )
                        # Verify unlock clears the lock-card notice
                        await page.unroute("**/api/v1/totp/status")
                        unlock_pw = "new-2fa-pw" if exp_status == 200 else "old-2fa-pw"
                        await page.fill("#tv-unlock-pw", unlock_pw)
                        await page.click("#tv-unlock-btn")
                        await page.wait_for_selector(".totp-tab")
                        await page.locator(".totp-tab").nth(2).click()
                        await page.wait_for_selector("#tv-pw-cur")
                        assert exp_text not in await page.locator("#modal-root").inner_text()
                    finally:
                        for g in gates:
                            g.close()

        # 2. Direct 403 held during Lock -> both Lock card and Setup show rejection
        sub_d = tmp_path / "direct_403_lock"
        sub_d.mkdir()
        with LiveVaultServer(sub_d, encrypted_pw="old-2fa-pw") as env:
            async with _open_app_page(browser, env) as page:
                await _open_standalone_2fa_security(page)
                await page.fill("#tv-pw-cur", "wrong-old-pw")
                await page.fill("#tv-pw-new", "new-2fa-pw")
                await page.fill("#tv-pw-conf", "new-2fa-pw")

                pw_gate = _RouteGate(timeout=10.0)

                async def hold_403(route):
                    try:
                        r = await _fetch_tracked(route, env, timeout_ms=10000)
                        assert r.status == 403
                        pw_gate.started.set()
                        await pw_gate.wait_release()
                        await route.fulfill(response=r)
                    except BaseException as exc:
                        pw_gate.fail(exc)
                        await route.abort("failed")

                await page.route("**/api/v1/totp/password", hold_403)
                try:
                    await page.click("#tv-pw-save-btn")
                    await pw_gate.wait_started("POST /totp/password 403")
                    await page.locator("#modal-root .modal-head button", has_text="Lock").click()
                    await page.wait_for_selector("#tv-unlock-pw")
                    pw_gate.release.set()
                    await page.wait_for_function(
                        "() => document.querySelector('#modal-root')?.innerText.includes('2FA password change rejected')"
                    )
                    pw_gate.raise_if_failed()
                    assert (
                        "2FA password change rejected"
                        in await page.locator("#vlt-setup-form p[role='status']").inner_text()
                    )
                    assert (
                        await page.evaluate(
                            "() => sessionStorage.getItem('foxprofile.totpPwOpPending')"
                        )
                        is None
                    )
                finally:
                    pw_gate.close()

    loop.run_until_complete(_run())


def test_live_r25_poll_and_retry_negative_controls(tmp_path, monkeypatch, live_browser):
    from playwright.async_api import TimeoutError as PlaywrightTimeout

    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        with LiveVaultServer(tmp_path) as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                await page.route(
                    "**/api/v1/totp/status",
                    lambda route: route.fulfill(
                        status=503, headers={"Cache-Control": "no-store"}, json={}
                    ),
                    times=1,
                )
                await page.evaluate(
                    "() => setTimeout(() => totpApi('GET', '/totp/status').catch(() => {}), 1000)"
                )
                with pytest.raises(AssertionError, match="Security poll returned HTTP 503"):
                    await _wait_security_poll(page)

                # A visible error alone is not a usable Retry action.
                await page.set_content(
                    '<div id="modal-root"><p id="vs-policy-msg" class="err">Error</p></div>'
                )
                with pytest.raises(PlaywrightTimeout):
                    await _wait_recheck_failed(page, timeout=250)

    loop.run_until_complete(_run())


def test_live_r16_harness_negative_controls(tmp_path):
    # #5a: Direct HTTPX response without Cache-Control: no-store must fail immediately
    sub = tmp_path / "neg_nostore"
    sub.mkdir()
    with LiveVaultServer(sub, encrypted_pw="old-2fa-pw", require_browser=False) as env:
        fake_resp = httpx.Response(
            409,
            request=httpx.Request("POST", f"{env.base_url}/api/v1/totp/password"),
            headers={},
        )
        with pytest.raises(AssertionError, match="no-store"):
            env.assert_no_store_httpx(fake_resp)
        # Reset counter so __exit__ doesn't re-raise inside test teardown
        env.no_store_ok = env.no_store_total

    # #5b: Zero observed browser responses must fail on context exit when require_browser=True
    sub2 = tmp_path / "neg_zero_browser"
    sub2.mkdir()
    with (
        pytest.raises(AssertionError, match="at least one observed browser"),
        LiveVaultServer(sub2, encrypted_pw="old-2fa-pw"),
    ):
        pass

    # #6a: Missing request times out promptly instead of hanging
    async def _check_gates():
        g = _RouteGate(timeout=0.1)
        with pytest.raises(AssertionError, match="Timed out"):
            await g.wait_started("missing button click")
        assert g.release.is_set()

        # #6b: Route handler exception propagates immediately to waiting test
        g2 = _RouteGate(timeout=2.0)
        g2.fail(RuntimeError("boom in route"))
        with pytest.raises(RuntimeError, match="boom in route"):
            await g2.wait_started("route failure")

    asyncio.run(_check_gates())


def test_live_r17_settings_back_race_and_lost_reply(tmp_path, monkeypatch, live_browser):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        # #1: Post-acceptance Back to Profiles must keep first Off (0) save serialized before 5m
        sub1 = tmp_path / "settings_back_race"
        sub1.mkdir()
        with LiveVaultServer(sub1, encrypted_pw="old-2fa-pw", paired_pw="MasterPass!99") as env:
            orig_set = env.vc.set_auto_lock_minutes
            orig_persist = env.sv.set_auto_lock_minutes_locked
            entered_order = []
            completed_writes = []
            first_entered = threading.Event()
            allow_first = threading.Event()

            def _wrapped_persist(minutes):
                val = orig_persist(minutes)
                completed_writes.append(val)
                return val

            def _wrapped_set(session_token, minutes, *args, **kwargs):
                entered_order.append(minutes)
                if len(entered_order) == 1:
                    first_entered.set()
                    assert allow_first.wait(timeout=10.0), (
                        "Timed out waiting to release first set_auto_lock_minutes"
                    )
                return orig_set(session_token, minutes, *args, **kwargs)

            env.sv.set_auto_lock_minutes_locked = _wrapped_persist
            env.vc.set_auto_lock_minutes = _wrapped_set
            try:
                async with _open_app_page(browser, env) as page:
                    try:
                        await page.click("#vault-btn")
                        await page.fill("#vlt-unlock-pw", "MasterPass!99")
                        await page.click("#vlt-unlock-submit")
                        await page.wait_for_selector("#vlt-settings-btn")
                        await page.click("#vlt-settings-btn")
                        await page.select_option("#vs-autolock", "0")
                        await page.click("#vs-save-btn")
                        assert await asyncio.to_thread(first_entered.wait, 10.0)
                        await page.keyboard.press("Escape")
                        await page.click("#vlt-back-btn")
                        await page.wait_for_selector("#vault-btn")
                        await page.click("#vault-btn")
                        await page.wait_for_selector("#vlt-settings-btn")
                        await page.click("#vlt-settings-btn")
                        await page.wait_for_selector("#vs-save-btn")
                        assert await page.eval_on_selector("#vs-save-btn", "el => el.disabled")
                        assert await page.eval_on_selector("#vs-autolock", "el => el.disabled")
                        await page.click("#vs-save-btn", force=True)
                        await asyncio.sleep(0.15)
                        assert entered_order == [0]
                        assert completed_writes == []
                        allow_first.set()
                        await page.wait_for_function(
                            "() => !document.querySelector('#vs-save-btn')?.disabled"
                        )
                        assert await page.input_value("#vs-autolock") == "0"
                        assert "Settings saved." in await page.locator("#modal-root").inner_text()

                        await page.select_option("#vs-autolock", "5")
                        async with page.expect_response(
                            lambda r: (
                                r.url.endswith("/api/v1/vault/settings")
                                and r.request.method == "PATCH"
                            )
                        ) as save5_resp:
                            await page.click("#vs-save-btn")
                        assert (await save5_resp.value).status == 200
                        assert completed_writes == [0, 5]

                        await page.keyboard.press("Escape")
                        await page.click("#vlt-lock-btn")
                        await page.wait_for_selector("#vlt-unlock-pw")
                        await page.fill("#vlt-unlock-pw", "MasterPass!99")
                        async with page.expect_response(
                            lambda r: (
                                r.url.endswith("/api/v1/vault/status") and r.request.method == "GET"
                            )
                        ) as st_resp:
                            await page.click("#vlt-unlock-submit")
                        assert (await (await st_resp.value).json())["auto_lock_minutes"] == 5
                        await page.wait_for_selector("#vlt-autolock-pill")
                        assert "5m" in await page.locator("#vlt-autolock-pill").inner_text()
                        await page.click("#vlt-settings-btn")
                        await page.wait_for_selector("#vs-autolock")
                        assert await page.input_value("#vs-autolock") == "5"
                    finally:
                        allow_first.set()
            finally:
                allow_first.set()
                env.vc.set_auto_lock_minutes = orig_set
                env.sv.set_auto_lock_minutes_locked = orig_persist

        # #2: Lost Save reply (server committed 0) + failed first recheck + Retry + dirty edit protection
        sub2 = tmp_path / "settings_lost_reply"
        sub2.mkdir()
        with LiveVaultServer(sub2, encrypted_pw="old-2fa-pw", paired_pw="MasterPass!99") as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                await page.click("#vault-btn")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_selector("#vlt-settings-btn")
                await page.click("#vlt-settings-btn")
                await page.wait_for_selector("#vs-autolock")
                assert await page.input_value("#vs-autolock") == "15"
                await page.select_option("#vs-autolock", "0")

                patch_gate = _RouteGate(timeout=10.0)
                status_calls = 0

                async def commit_then_drop_patch(route):
                    try:
                        r = await _fetch_tracked(route, env, timeout_ms=10000)
                        assert r.status == 200
                        assert (await r.json())["auto_lock_minutes"] == 0
                        patch_gate.started.set()
                        await route.abort("failed")
                    except BaseException as exc:
                        patch_gate.fail(exc)
                        await route.abort("failed")

                async def fail_first_recheck(route):
                    nonlocal status_calls
                    status_calls += 1
                    if status_calls == 1:
                        await route.abort("failed")
                        return
                    await route.continue_()

                await page.route("**/api/v1/vault/settings", commit_then_drop_patch)
                await page.route("**/api/v1/vault/status", fail_first_recheck)
                try:
                    await page.click("#vs-save-btn")
                    await patch_gate.wait_started("PATCH /vault/settings drop reply")
                    await _wait_recheck_failed(page)
                    patch_gate.raise_if_failed()
                    assert status_calls == 1
                    assert await page.input_value("#vs-autolock") == "0"
                    assert (
                        "could not be confirmed" in await page.locator("#modal-root").inner_text()
                    )
                    await page.click("#vs-recheck-btn")
                    await page.wait_for_function(
                        "() => document.querySelector('#vs-recheck-btn')?.style.display === 'none'"
                    )
                    assert await page.input_value("#vs-autolock") == "0"
                    pill_text = await page.locator("#vlt-autolock-pill").inner_text()
                    assert "Off" in pill_text or "Tắt" in pill_text
                finally:
                    patch_gate.close()
                    await page.unroute("**/api/v1/vault/settings")
                    await page.unroute("**/api/v1/vault/status")

                # Dirty edit protection: user changes dropdown to 30 while recheck is held
                recheck_gate = _RouteGate(timeout=10.0)

                async def drop_patch_2(route):
                    try:
                        r = await _fetch_tracked(route, env, timeout_ms=10000)
                        assert r.status == 200
                        assert (await r.json())["auto_lock_minutes"] == 5
                        await route.abort("failed")
                    except BaseException as exc:
                        recheck_gate.fail(exc)
                        await route.abort("failed")

                async def hold_recheck(route):
                    try:
                        r = await _fetch_tracked(route, env, timeout_ms=10000)
                        recheck_gate.started.set()
                        await recheck_gate.wait_release()
                        await route.fulfill(response=r)
                    except BaseException as exc:
                        recheck_gate.fail(exc)
                        await route.abort("failed")

                await page.select_option("#vs-autolock", "5")
                await page.route("**/api/v1/vault/settings", drop_patch_2)
                await page.route("**/api/v1/vault/status", hold_recheck)
                try:
                    await page.click("#vs-save-btn")
                    await recheck_gate.wait_started("held recheck GET /vault/status")
                    await page.fill("#vs-rot-new", "short")
                    await page.click("#vs-rot-btn")
                    rotation = page.locator("#vs-rotation-msg")
                    assert "at least 8 characters" in await rotation.inner_text()
                    await page.select_option("#vs-autolock", "30")
                    recheck_gate.release.set()
                    await page.wait_for_function(
                        "() => document.querySelector('#vlt-autolock-pill')?.innerText.includes('5m')"
                    )
                    recheck_gate.raise_if_failed()
                    assert await page.input_value("#vs-autolock") == "30"
                    assert await page.input_value("#vs-rot-new") == "short"
                    assert "at least 8 characters" in await rotation.inner_text()
                    assert await page.inner_text("#vs-policy-msg") == "Policy synced from server."
                finally:
                    recheck_gate.close()

    loop.run_until_complete(_run())


def test_live_r17_rotation_delivery_while_on_profiles(tmp_path, monkeypatch, live_browser):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        for mode, exp_substr in (
            ("deliver", "Master Password rotated"),
            ("drop", "could not be confirmed"),
        ):
            sub = tmp_path / f"rot_profiles_{mode}"
            sub.mkdir()
            with LiveVaultServer(sub, encrypted_pw="old-2fa-pw", paired_pw="MasterPass!99") as env:
                async with _open_app_page(browser, env, pause_clock=True) as page:
                    await page.click("#vault-btn")
                    await page.fill("#vlt-unlock-pw", "MasterPass!99")
                    await page.click("#vlt-unlock-submit")
                    await page.wait_for_selector("#vlt-settings-btn")
                    await page.click("#vlt-settings-btn")
                    await page.fill("#vs-rot-cur", "MasterPass!99")
                    await page.fill("#vs-rot-new", "MasterPass!100")

                    gate = _RouteGate(timeout=12.0)

                    def _make_hold_rot(_mode, _gate, _env):
                        async def _hold_rot(route):
                            try:
                                r = await _fetch_tracked(route, _env, timeout_ms=15000)
                                assert r.status == 200
                                _gate.started.set()
                                await _gate.wait_release()
                                if _mode == "deliver":
                                    await route.fulfill(response=r)
                                else:
                                    await route.abort("failed")
                            except BaseException as exc:
                                _gate.fail(exc)
                                await route.abort("failed")

                        return _hold_rot

                    await page.route("**/api/v1/vault/password", _make_hold_rot(mode, gate, env))
                    try:
                        await page.click("#vs-rot-btn")
                        await gate.wait_started(f"POST /vault/password ({mode})")
                        await page.keyboard.press("Escape")
                        await page.click("#vlt-back-btn")
                        await page.wait_for_selector("#vault-btn")
                        gate.release.set()
                        await page.wait_for_function(
                            "() => !vaultRotationInFlight && !!vaultPendingRotationOutcome",
                            timeout=5000,
                        )
                        gate.raise_if_failed()
                        await page.click("#vault-btn")
                        await page.wait_for_selector("#vlt-unlock-pw")
                        msg = await page.locator("#vault-overlay .msg").inner_text()
                        assert exp_substr in msg, f"Expected {exp_substr!r} in {msg!r}"
                        await page.fill("#vlt-unlock-pw", "MasterPass!100")
                        async with page.expect_response(
                            lambda r: r.url.endswith("/api/v1/vault/unlock")
                        ) as ul_resp:
                            await page.click("#vlt-unlock-submit")
                        assert (await ul_resp.value).status == 200
                    finally:
                        gate.close()

    loop.run_until_complete(_run())


def test_live_r17_delayed_backup_error_preserves_2fa_change(tmp_path, monkeypatch, live_browser):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        for order in ("change_then_bk_err", "bk_err_then_change"):
            sub = tmp_path / f"bk_err_{order}"
            sub.mkdir()
            with LiveVaultServer(sub, encrypted_pw="old-2fa-pw") as env:
                async with _open_app_page(browser, env) as page:
                    await _open_standalone_2fa_security(page)
                    await page.fill("#tv-bk-pw", "12345678")

                    bk_gate = _RouteGate(timeout=10.0)
                    pw_gate = _RouteGate(timeout=10.0)

                    def _make_hold_bk(_gate, _env):
                        async def _hold_bk(route):
                            try:
                                r = await _fetch_tracked(route, _env, timeout_ms=10000)
                                assert r.status == 400
                                _gate.started.set()
                                await _gate.wait_release()
                                await route.fulfill(response=r)
                            except BaseException as exc:
                                _gate.fail(exc)
                                await route.abort("failed")

                        return _hold_bk

                    def _make_hold_pw(_gate, _env):
                        async def _hold_pw(route):
                            try:
                                r = await _fetch_tracked(route, _env, timeout_ms=10000)
                                assert r.status == 200
                                _gate.started.set()
                                await _gate.wait_release()
                                await route.fulfill(response=r)
                            except BaseException as exc:
                                _gate.fail(exc)
                                await route.abort("failed")

                        return _hold_pw

                    await page.route("**/api/v1/totp/backup/import", _make_hold_bk(bk_gate, env))
                    await page.route("**/api/v1/totp/password", _make_hold_pw(pw_gate, env))
                    try:
                        bk_file = sub / "bad_backup.json"
                        bk_file.write_text("{}", encoding="utf-8")
                        await page.locator("#modal-root input[type='file']").set_input_files(
                            str(bk_file)
                        )
                        await bk_gate.wait_started("POST /totp/backup/import 400")
                        await page.fill("#tv-pw-cur", "old-2fa-pw")
                        await page.fill("#tv-pw-new", "new-2fa-pw")
                        await page.fill("#tv-pw-conf", "new-2fa-pw")
                        await page.click("#tv-pw-save-btn")
                        await pw_gate.wait_started("POST /totp/password 200")
                        if order == "change_then_bk_err":
                            pw_gate.release.set()
                            await page.wait_for_function(
                                "() => document.querySelector('#modal-root')?.innerText.includes('2FA password changed')"
                            )
                            bk_gate.release.set()
                            await page.wait_for_function(
                                "() => !!document.querySelector('#modal-root .msg.err')?.innerText.trim()"
                            )
                        else:
                            bk_gate.release.set()
                            await page.wait_for_function(
                                "() => !!document.querySelector('#modal-root .msg.err')?.innerText.trim()"
                            )
                            pw_gate.release.set()
                            await page.wait_for_function(
                                "() => document.querySelector('#modal-root')?.innerText.includes('2FA password changed')"
                            )
                        bk_gate.raise_if_failed()
                        pw_gate.raise_if_failed()
                        assert (
                            "2FA password changed" in await page.locator("#modal-root").inner_text()
                        )
                        assert (
                            "2FA password changed"
                            in await page.locator("#vlt-setup-form p[role='status']").inner_text()
                        )
                    finally:
                        bk_gate.close()
                        pw_gate.close()

    loop.run_until_complete(_run())


def test_live_r19_settings_reload_during_accepted_save(tmp_path, monkeypatch, live_browser):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        with LiveVaultServer(tmp_path, paired_pw="MasterPass!99") as env:
            entered, release, finished = threading.Event(), threading.Event(), threading.Event()
            save = env.vc.set_auto_lock_minutes
            persist = env.sv.set_auto_lock_minutes_locked
            writes, sequences, results = [], [], []

            def pause_off(token, minutes, **kwargs):
                sequences.append(kwargs["save_seq"])
                if minutes == 0:
                    entered.set()
                    assert release.wait(15)
                result = save(token, minutes, **kwargs)
                results.append(result)
                if minutes == 0:
                    finished.set()
                return result

            def record(minutes):
                value = persist(minutes)
                writes.append(value)
                return value

            env.vc.set_auto_lock_minutes = pause_off
            env.sv.set_auto_lock_minutes_locked = record
            try:
                async with _open_app_page(browser, env) as page:
                    try:

                        async def unlock():
                            await page.fill("#vlt-unlock-pw", "MasterPass!99")
                            async with page.expect_response("**/api/v1/vault/status") as status:
                                await page.click("#vlt-unlock-submit")
                            await page.click("#vlt-settings-btn")
                            return (await (await status.value).json())["auto_lock_minutes"]

                        await page.click("#vault-btn")
                        assert await unlock() == 15
                        await page.select_option("#vs-autolock", "0")
                        await page.click("#vs-save-btn")
                        assert await asyncio.to_thread(entered.wait, 5)
                        await _reload_app(page)
                        await page.click("#vault-btn")
                        assert await unlock() == 15
                        await page.select_option("#vs-autolock", "5")
                        await page.click("#vs-save-btn")
                        await page.wait_for_selector("#vs-policy-msg.ok")
                        release.set()
                        assert await asyncio.to_thread(finished.wait, 5)
                        assert sequences[0] == sequences[1]
                        assert writes == [5] and results == [5, 5]
                        await page.keyboard.press("Escape")
                        await page.click("#vlt-lock-btn")
                        assert await unlock() == 5
                        assert await page.input_value("#vs-autolock") == "5"
                        assert "5m" in await page.inner_text("#vlt-autolock-pill")
                    finally:
                        release.set()
            finally:
                release.set()
                env.vc.set_auto_lock_minutes = save
                env.sv.set_auto_lock_minutes_locked = persist

    loop.run_until_complete(_run())


def test_live_r20_settings_reopen_messages_and_cas_pre_route_reload(
    tmp_path, monkeypatch, live_browser
):
    """R20 live coverage: reopen info/err+Retry messages (#1A/#1B) & pre-route reload CAS (#3)."""
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        # #1A: Reopen Settings while recheck is in flight keeps msg info (not msg err)
        sub_a = tmp_path / "r20_reopen_recheck"
        sub_a.mkdir()
        with LiveVaultServer(sub_a, paired_pw="MasterPass!99") as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                await page.click("#vault-btn")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_selector("#vlt-settings-btn")
                await page.click("#vlt-settings-btn")
                await page.select_option("#vs-autolock", "0")

                recheck_gate = _RouteGate(timeout=10.0)
                hold_once = True
                status_hits = 0

                async def drop_patch_a(route):
                    try:
                        r = await _fetch_tracked(route, env, timeout_ms=10000)
                        assert r.status == 200
                        await route.abort("failed")
                    except BaseException as exc:
                        recheck_gate.fail(exc)
                        await route.abort("failed")

                async def hold_recheck_a(route):
                    nonlocal hold_once, status_hits
                    status_hits += 1
                    if not hold_once:
                        await route.continue_()
                        return
                    hold_once = False
                    try:
                        r = await _fetch_tracked(route, env, timeout_ms=10000)
                        recheck_gate.started.set()
                        await recheck_gate.wait_release()
                        await route.fulfill(response=r)
                    except BaseException as exc:
                        recheck_gate.fail(exc)
                        await route.abort("failed")

                await page.route("**/api/v1/vault/settings", drop_patch_a)
                await page.route("**/api/v1/vault/status", hold_recheck_a)
                try:
                    await page.click("#vs-save-btn")
                    await recheck_gate.wait_started("recheck #1A")
                    assert await page.get_attribute("#vs-policy-msg", "class") == "msg info"
                    await page.keyboard.press("Escape")
                    await page.click("#vlt-settings-btn")
                    await page.wait_for_selector("#vs-policy-msg")
                    assert await page.get_attribute("#vs-policy-msg", "class") == "msg info"
                    assert "Checking current policy" in await page.inner_text("#vs-policy-msg")
                    assert status_hits == 1
                    recheck_gate.release.set()
                    await page.wait_for_selector("#vs-policy-msg.ok")
                    recheck_gate.raise_if_failed()
                finally:
                    recheck_gate.close()

        # #1B: Reopen Settings during held Rotate 403 while policy unconfirmed preserves msg err + Retry
        sub_b = tmp_path / "r20_reopen_rot_unconfirmed"
        sub_b.mkdir()
        with LiveVaultServer(sub_b, paired_pw="MasterPass!99") as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                await page.click("#vault-btn")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_selector("#vlt-settings-btn")
                await page.click("#vlt-settings-btn")
                await page.select_option("#vs-autolock", "0")

                rot_gate = _RouteGate(timeout=10.0)

                async def drop_patch_b(route):
                    try:
                        r = await _fetch_tracked(route, env, timeout_ms=10000)
                        assert r.status == 200
                        await route.abort("failed")
                    except BaseException as exc:
                        rot_gate.fail(exc)
                        await route.abort("failed")

                async def hold_rot_403(route):
                    try:
                        r = await _fetch_tracked(route, env, timeout_ms=10000)
                        assert r.status == 403
                        rot_gate.started.set()
                        await rot_gate.wait_release()
                        await route.fulfill(response=r)
                    except BaseException as exc:
                        rot_gate.fail(exc)
                        await route.abort("failed")

                await page.route("**/api/v1/vault/settings", drop_patch_b)
                await page.route("**/api/v1/vault/status", lambda route: route.abort("failed"))
                await page.route("**/api/v1/vault/password", hold_rot_403)
                try:
                    await page.click("#vs-save-btn")
                    await _wait_recheck_failed(page)
                    await page.fill("#vs-rot-cur", "WrongPass!99")
                    await page.fill("#vs-rot-new", "NewMaster!123")
                    await page.click("#vs-rot-btn")
                    await rot_gate.wait_started("rotate 403 #1B")
                    await page.keyboard.press("Escape")
                    await page.click("#vlt-settings-btn")
                    await page.wait_for_selector("#vs-rot-btn")
                    rot_gate.release.set()
                    await page.wait_for_selector("#vs-rotation-msg.err")
                    rot_gate.raise_if_failed()
                    assert await page.is_visible("#vs-recheck-btn")
                    assert await page.is_visible("#vs-policy-msg")
                    assert await page.get_attribute("#vs-policy-msg", "class") == "msg err"
                    assert "could not be confirmed" in await page.inner_text("#vs-policy-msg")
                    assert "Incorrect Master Password." in await page.inner_text("#vs-rotation-msg")
                finally:
                    rot_gate.close()

        # #3: Pre-route delayed reload (Probe D): S1's Off delayed before entering route
        # must NOT overwrite S2's confirmed 5m save thanks to X-Vault-Settings-Version CAS.
        sub_c = tmp_path / "r20_cas_pre_route_reload"
        sub_c.mkdir()
        with LiveVaultServer(sub_c, paired_pw="MasterPass!99") as env:
            orig_persist = env.sv.set_auto_lock_minutes_locked
            writes = []

            def record_write(m):
                v = orig_persist(m)
                writes.append(v)
                return v

            env.sv.set_auto_lock_minutes_locked = record_write
            async with _open_app_page(browser, env) as page:
                await page.click("#vault-btn")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_selector("#vlt-settings-btn")
                await page.click("#vlt-settings-btn")
                await page.select_option("#vs-autolock", "0")

                captured = {}
                captured_ev = asyncio.Event()
                first_p = True

                async def capture_before_route(route):
                    nonlocal first_p
                    if not first_p:
                        await route.continue_()
                        return
                    first_p = False
                    req = route.request
                    captured["url"] = req.url
                    captured["body"] = req.post_data_buffer
                    captured["hdrs"] = {
                        k: v
                        for k, v in req.headers.items()
                        if k.lower()
                        in (
                            "content-type",
                            "x-vault-session",
                            "x-vault-save-seq",
                            "x-vault-settings-version",
                            "origin",
                            "host",
                        )
                    }
                    captured_ev.set()
                    await route.abort("failed")

                await page.route("**/api/v1/vault/settings", capture_before_route)
                await page.click("#vs-save-btn")
                await asyncio.wait_for(captured_ev.wait(), 5.0)
                assert captured["hdrs"].get("x-vault-settings-version") == "0"

                await _reload_app(page)
                await page.click("#vault-btn")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_selector("#vlt-settings-btn")
                await page.click("#vlt-settings-btn")
                await page.select_option("#vs-autolock", "5")
                await page.click("#vs-save-btn")
                await page.wait_for_selector("#vs-policy-msg.ok")

                async with httpx.AsyncClient() as c:
                    r_late = env.assert_no_store_httpx(
                        await c.patch(
                            captured["url"],
                            content=captured["body"],
                            headers=captured["hdrs"],
                            timeout=10.0,
                        )
                    )
                assert r_late.status_code == 200
                assert r_late.json() == {"auto_lock_minutes": 5, "settings_version": 1}
                assert writes == [5]

                await page.keyboard.press("Escape")
                await page.click("#vlt-lock-btn")
                await page.wait_for_selector("#vlt-unlock-pw")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                async with page.expect_response(
                    lambda r: r.url.endswith("/api/v1/vault/status") and r.request.method == "GET"
                ) as st_resp:
                    await page.click("#vlt-unlock-submit")
                assert (await (await st_resp.value).json())["auto_lock_minutes"] == 5

    loop.run_until_complete(_run())


def test_live_r18_settings_precommit_disconnect_reopen_render_and_stale_reads(
    tmp_path, monkeypatch, live_browser
):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        # #1: Pre-commit disconnect: Off (0) accepted by server, reply dropped before commit,
        # 5m saved after recheck, then Off (0) released -> completed_writes == [5], unlock == 5.
        sub1 = tmp_path / "r18_precommit_disconnect"
        sub1.mkdir()
        with LiveVaultServer(sub1, encrypted_pw="old-2fa-pw", paired_pw="MasterPass!99") as env:
            orig_set = env.vc.set_auto_lock_minutes
            orig_persist = env.sv.set_auto_lock_minutes_locked
            completed_writes = []
            first_entered = threading.Event()
            allow_first = threading.Event()
            first_seen = False

            def _wrapped_persist(minutes):
                val = orig_persist(minutes)
                completed_writes.append(val)
                return val

            def _wrapped_set(session_token, minutes, *args, **kwargs):
                nonlocal first_seen
                if not first_seen and minutes == 0:
                    first_seen = True
                    first_entered.set()
                    assert allow_first.wait(timeout=10.0), (
                        "Timed out waiting to release paused Off write"
                    )
                return orig_set(session_token, minutes, *args, **kwargs)

            env.sv.set_auto_lock_minutes_locked = _wrapped_persist
            env.vc.set_auto_lock_minutes = _wrapped_set
            bg_tasks = []
            try:
                async with _open_app_page(browser, env, pause_clock=True) as page:
                    try:
                        await page.click("#vault-btn")
                        await page.fill("#vlt-unlock-pw", "MasterPass!99")
                        await page.click("#vlt-unlock-submit")
                        await page.wait_for_selector("#vlt-settings-btn")
                        await page.click("#vlt-settings-btn")
                        await page.wait_for_selector("#vs-autolock")
                        await page.select_option("#vs-autolock", "0")

                        patch_gate = _RouteGate(timeout=10.0)
                        first_patch = True

                        def _make_drop_after_entry(_gate, _env):
                            async def _handler(route):
                                nonlocal first_patch
                                if not first_patch:
                                    await route.continue_()
                                    return
                                first_patch = False
                                try:
                                    bg_tasks.append(
                                        asyncio.create_task(
                                            _fetch_tracked(route, _env, timeout_ms=15000)
                                        )
                                    )
                                    assert await asyncio.to_thread(first_entered.wait, 10.0)
                                    _gate.started.set()
                                    await route.abort("failed")
                                except BaseException as exc:
                                    _gate.fail(exc)
                                    await route.abort("failed")

                            return _handler

                        await page.route(
                            "**/api/v1/vault/settings", _make_drop_after_entry(patch_gate, env)
                        )
                        try:
                            await page.click("#vs-save-btn")
                            await patch_gate.wait_started("pre-commit PATCH Off entry")
                            await page.wait_for_function(
                                "() => document.querySelector('#modal-root')?.innerText.includes('Policy synced from server.')"
                            )
                            patch_gate.raise_if_failed()
                            assert await page.input_value("#vs-autolock") == "15"
                            assert completed_writes == []

                            await page.select_option("#vs-autolock", "5")
                            async with page.expect_response(
                                lambda r: (
                                    r.url.endswith("/api/v1/vault/settings")
                                    and r.request.method == "PATCH"
                                )
                            ) as save5_resp:
                                await page.click("#vs-save-btn")
                            assert (await save5_resp.value).status == 200
                            assert completed_writes == [5]

                            allow_first.set()
                            for t in bg_tasks:
                                r_stale = await t
                                assert r_stale.status == 200
                                assert (await r_stale.json())["auto_lock_minutes"] == 5
                            assert completed_writes == [5]
                            assert await page.input_value("#vs-autolock") == "5"
                            assert (
                                "Settings saved." in await page.locator("#modal-root").inner_text()
                            )

                            await page.keyboard.press("Escape")
                            await page.click("#vlt-lock-btn")
                            await page.wait_for_selector("#vlt-unlock-pw")
                            await page.fill("#vlt-unlock-pw", "MasterPass!99")
                            async with page.expect_response(
                                lambda r: (
                                    r.url.endswith("/api/v1/vault/status")
                                    and r.request.method == "GET"
                                )
                            ) as st_resp:
                                await page.click("#vlt-unlock-submit")
                            assert (await (await st_resp.value).json())["auto_lock_minutes"] == 5
                            await page.wait_for_selector("#vlt-autolock-pill")
                            assert "5m" in await page.locator("#vlt-autolock-pill").inner_text()
                            await page.click("#vlt-settings-btn")
                            await page.wait_for_selector("#vs-autolock")
                            assert await page.input_value("#vs-autolock") == "5"
                        finally:
                            patch_gate.close()
                    finally:
                        allow_first.set()
                        for t in bg_tasks:
                            if not t.done():
                                t.cancel()
                        await asyncio.gather(*bg_tasks, return_exceptions=True)
            finally:
                allow_first.set()
                env.vc.set_auto_lock_minutes = orig_set
                env.sv.set_auto_lock_minutes_locked = orig_persist

        # #2: Delayed recheck resolving while reopened Vault's /vault/vaults is held (both orders)
        for order in ("recheck_first", "vaults_first"):
            sub2 = tmp_path / f"r18_reopen_{order}"
            sub2.mkdir()
            with LiveVaultServer(sub2, encrypted_pw="old-2fa-pw", paired_pw="MasterPass!99") as env:
                async with _open_app_page(browser, env, pause_clock=True) as page:
                    await page.click("#vault-btn")
                    await page.fill("#vlt-unlock-pw", "MasterPass!99")
                    await page.click("#vlt-unlock-submit")
                    await page.wait_for_selector("#vlt-settings-btn")
                    await page.click("#vlt-settings-btn")
                    await page.select_option("#vs-autolock", "0")

                    recheck_gate = _RouteGate(timeout=10.0)
                    vaults_gate = _RouteGate(timeout=10.0)
                    held_request = None
                    hold_status_once = True
                    hold_vaults_once = False

                    def _make_drop_patch(_env, _err_gate):
                        async def _h(route):
                            try:
                                r = await _fetch_tracked(route, _env, timeout_ms=10000)
                                assert r.status == 200
                                assert (await r.json())["auto_lock_minutes"] == 0
                                await route.abort("failed")
                            except BaseException as exc:
                                _err_gate.fail(exc)
                                await route.abort("failed")

                        return _h

                    def _make_hold_status(_env, _gate):
                        async def _h(route):
                            nonlocal hold_status_once, held_request
                            if not hold_status_once:
                                await route.continue_()
                                return
                            hold_status_once = False
                            held_request = route.request
                            try:
                                r = await _fetch_tracked(route, _env, timeout_ms=10000)
                                _gate.started.set()
                                await _gate.wait_release()
                                await route.fulfill(response=r)
                            except BaseException as exc:
                                _gate.fail(exc)
                                await route.abort("failed")

                        return _h

                    def _make_hold_vaults(_env, _gate):
                        async def _h(route):
                            nonlocal hold_vaults_once
                            if not hold_vaults_once:
                                await route.continue_()
                                return
                            hold_vaults_once = False
                            try:
                                r = await _fetch_tracked(route, _env, timeout_ms=10000)
                                _gate.started.set()
                                await _gate.wait_release()
                                await route.fulfill(response=r)
                            except BaseException as exc:
                                _gate.fail(exc)
                                await route.abort("failed")

                        return _h

                    await page.route(
                        "**/api/v1/vault/settings", _make_drop_patch(env, recheck_gate)
                    )
                    await page.route("**/api/v1/vault/status", _make_hold_status(env, recheck_gate))
                    await page.route(
                        "**/api/v1/vault/vaults**", _make_hold_vaults(env, vaults_gate)
                    )
                    try:
                        recheck = await _watch_vault_call(page, "recheckVaultSettingsPolicy")
                        await page.click("#vs-save-btn")
                        await recheck_gate.wait_started("held recheck")
                        await page.keyboard.press("Escape")
                        await page.click("#vlt-back-btn")
                        await page.wait_for_selector("#vault-btn")
                        hold_vaults_once = True
                        await page.click("#vault-btn")
                        await vaults_gate.wait_started("reopened /vault/vaults")
                        if order == "vaults_first":
                            vaults_gate.release.set()
                            await page.wait_for_selector("#vlt-back-btn")
                        recheck_gate.release.set()
                        await _wait_vault_call(recheck)
                        # The UI catches failed reads. Require this exact response, not Back's GET.
                        delivered = await asyncio.wait_for(held_request.response(), timeout=5)
                        assert delivered is not None and delivered.status == 200
                        assert (await delivered.json())["auto_lock_minutes"] == 0
                        if order == "recheck_first":
                            vaults_gate.release.set()
                        await page.wait_for_selector("#vlt-back-btn")
                        await page.wait_for_selector("#vlt-lock-btn")
                        await page.wait_for_function(
                            "() => { const t = document.querySelector('#vlt-autolock-pill')?.innerText || ''; return t.includes('Off') || t.includes('Tắt'); }"
                        )
                        recheck_gate.raise_if_failed()
                        vaults_gate.raise_if_failed()
                        child_count = await page.eval_on_selector(
                            "#vault-overlay", "el => el.children.length"
                        )
                        assert child_count >= 2
                    finally:
                        recheck_gate.close()
                        vaults_gate.close()

        # #3: Pre-Save 4s poll started before Save (15m) must NOT clear unconfirmed Off (0) + Retry
        sub3 = tmp_path / "r18_stale_pre_save_poll"
        sub3.mkdir()
        with LiveVaultServer(sub3, encrypted_pw="old-2fa-pw", paired_pw="MasterPass!99") as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                await page.click("#vault-btn")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_selector("#vlt-settings-btn")
                await page.click("#vlt-settings-btn")
                await page.wait_for_selector("#vs-autolock")

                poll_gate = _RouteGate(timeout=12.0)
                status_n = 0

                def _make_hold_poll_fail_recheck(_env, _gate):
                    async def _h(route):
                        nonlocal status_n
                        status_n += 1
                        if status_n == 1:
                            try:
                                r = await _fetch_tracked(route, _env, timeout_ms=10000)
                                assert (await r.json())["auto_lock_minutes"] == 15
                                _gate.started.set()
                                await _gate.wait_release()
                                await route.fulfill(response=r)
                            except BaseException as exc:
                                _gate.fail(exc)
                                await route.abort("failed")
                            return
                        if status_n == 2:
                            await route.abort("failed")
                            return
                        await route.continue_()

                    return _h

                def _make_commit_drop(_env, _gate):
                    async def _h(route):
                        try:
                            r = await _fetch_tracked(route, _env, timeout_ms=10000)
                            assert r.status == 200
                            assert (await r.json())["auto_lock_minutes"] == 0
                            await route.abort("failed")
                        except BaseException as exc:
                            _gate.fail(exc)
                            await route.abort("failed")

                    return _h

                await page.route(
                    "**/api/v1/vault/status", _make_hold_poll_fail_recheck(env, poll_gate)
                )
                await page.route("**/api/v1/vault/settings", _make_commit_drop(env, poll_gate))
                try:
                    poll = await _watch_vault_call(page, "loadVaultData")
                    await page.clock.run_for(4000)
                    await poll_gate.wait_started("virtual 4s poll at 15m")
                    await page.select_option("#vs-autolock", "0")
                    await page.click("#vs-save-btn")
                    await _wait_recheck_failed(page)
                    async with page.expect_response("**/api/v1/vault/status", timeout=5000) as d:
                        poll_gate.release.set()
                    await (await d.value).finished()
                    await _wait_vault_call(poll)
                    poll_gate.raise_if_failed()
                    assert await page.input_value("#vs-autolock") == "0"
                    assert await page.eval_on_selector(
                        "#vs-recheck-btn", "el => el.style.display !== 'none'"
                    )
                    modal_txt = await page.locator("#modal-root").inner_text()
                    assert "could not be confirmed" in modal_txt
                    assert "Policy synced from server." not in modal_txt

                    # Next virtual 4s poll settles both controls to Off (0)
                    await page.clock.run_for(4000)
                    await page.wait_for_function(
                        "() => document.querySelector('#vs-recheck-btn')?.style.display === 'none'",
                        timeout=10000,
                    )
                    assert await page.input_value("#vs-autolock") == "0"
                    pill_txt = await page.locator("#vlt-autolock-pill").inner_text()
                    assert "Off" in pill_txt or "Tắt" in pill_txt

                    await page.keyboard.press("Escape")
                    await page.click("#vlt-lock-btn")
                    await page.wait_for_selector("#vlt-unlock-pw")
                    await page.fill("#vlt-unlock-pw", "MasterPass!99")
                    async with page.expect_response(
                        lambda r: (
                            r.url.endswith("/api/v1/vault/status") and r.request.method == "GET"
                        )
                    ) as st_resp:
                        await page.click("#vlt-unlock-submit")
                    assert (await (await st_resp.value).json())["auto_lock_minutes"] == 0
                finally:
                    poll_gate.close()

        # #4: Superseded failed recheck must NOT restore warning/Retry after newer poll settled,
        # and subsequent poll stays clean. Also verify authoritative locked status on held recheck still locks.
        sub4 = tmp_path / "r18_superseded_recheck"
        sub4.mkdir()
        with LiveVaultServer(sub4, encrypted_pw="old-2fa-pw", paired_pw="MasterPass!99") as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                await page.click("#vault-btn")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_selector("#vlt-settings-btn")
                await page.click("#vlt-settings-btn")
                await page.select_option("#vs-autolock", "0")

                recheck_gate = _RouteGate(timeout=12.0)
                hold_first = True

                def _make_drop_patch_4(_env, _gate):
                    async def _h(route):
                        try:
                            r = await _fetch_tracked(route, _env, timeout_ms=10000)
                            assert r.status == 200
                            await route.abort("failed")
                        except BaseException as exc:
                            _gate.fail(exc)
                            await route.abort("failed")

                    return _h

                def _make_hold_first_then_fail(_gate):
                    async def _h(route):
                        nonlocal hold_first
                        if not hold_first:
                            await route.continue_()
                            return
                        hold_first = False
                        try:
                            _gate.started.set()
                            await _gate.wait_release()
                            await route.abort("failed")
                        except BaseException as exc:
                            _gate.fail(exc)
                            await route.abort("failed")

                    return _h

                await page.route("**/api/v1/vault/settings", _make_drop_patch_4(env, recheck_gate))
                await page.route("**/api/v1/vault/status", _make_hold_first_then_fail(recheck_gate))
                try:
                    recheck = await _watch_vault_call(page, "recheckVaultSettingsPolicy")
                    await page.click("#vs-save-btn")
                    await recheck_gate.wait_started("held recheck #4")
                    # Fire a newer 4s poll deterministically via virtual clock to settle Off / Settings saved.
                    await page.clock.run_for(4000)
                    await page.wait_for_function(
                        "() => document.querySelector('#modal-root')?.innerText.includes('Settings saved.')",
                        timeout=10000,
                    )
                    async with page.expect_event(
                        "requestfailed",
                        lambda req: req.url.endswith("/api/v1/vault/status"),
                        timeout=5000,
                    ):
                        recheck_gate.release.set()
                    await _wait_vault_call(recheck)
                    recheck_gate.raise_if_failed()
                    assert await page.eval_on_selector(
                        "#vs-recheck-btn", "el => el.style.display === 'none'"
                    )
                    txt_after_fail = await page.locator("#modal-root").inner_text()
                    assert "Settings saved." in txt_after_fail
                    assert "could not be confirmed" not in txt_after_fail

                    # Fire one more virtual 4s poll to confirm message stays clean
                    poll = await _watch_vault_call(page, "loadVaultData")
                    async with page.expect_response(
                        lambda r: (
                            r.url.endswith("/api/v1/vault/status") and r.request.method == "GET"
                        ),
                        timeout=10000,
                    ) as poll2:
                        await page.clock.run_for(4000)
                    follow_up = await poll2.value
                    assert follow_up.status == 200
                    assert (await follow_up.json())["auto_lock_minutes"] == 0
                    await _wait_vault_call(poll)
                    assert await page.eval_on_selector(
                        "#vs-recheck-btn", "el => el.style.display === 'none'"
                    )
                    txt_after_next = await page.locator("#modal-root").inner_text()
                    assert "Settings saved." in txt_after_next
                    assert "could not be confirmed" not in txt_after_next

                    # Verify authoritative locked=true status on a held recheck still locks Vault
                    await page.unroute("**/api/v1/vault/status")
                    lock_gate = _RouteGate(timeout=10.0)

                    def _make_locked_recheck(_env, _gate):
                        async def _h(route):
                            try:
                                _env.vc.lock_all()
                                r = await _fetch_tracked(route, _env, timeout_ms=10000)
                                assert r.status == 200 and (await r.json())["locked"] is True
                                _gate.started.set()
                                await _gate.wait_release()
                                await route.fulfill(response=r)
                            except BaseException as exc:
                                _gate.fail(exc)
                                await route.abort("failed")

                        return _h

                    await page.route("**/api/v1/vault/status", _make_locked_recheck(env, lock_gate))
                    await page.select_option("#vs-autolock", "5")
                    await page.click("#vs-save-btn")
                    await lock_gate.wait_started("locked recheck")
                    lock_gate.release.set()
                    await page.wait_for_selector("#vlt-unlock-pw", timeout=8000)
                    lock_gate.raise_if_failed()
                    lock_gate.close()
                finally:
                    recheck_gate.close()

    loop.run_until_complete(_run())


def test_live_totp_qr_drop_with_paired_vault_and_no_barcode_detector(
    tmp_path, monkeypatch, live_browser
):
    import subprocess

    from src.api.routes import totp as totp_routes

    _forbid_real_pm(monkeypatch)
    qr_payload = "otpauth://totp/Google:qrdrop@example.com?secret=JBSWY3DPEHPK3PXP&issuer=Google"
    qr_payload_2 = "otpauth://totp/GitHub:qrpanel@example.com?secret=KRSXG5CTMVRXEZLU&issuer=GitHub"
    if sys.platform == "darwin":
        gen_script = r"""
ObjC.import("CoreImage");
ObjC.import("AppKit");
ObjC.import("Foundation");
function run(argv) {
  var data = $.NSString.stringWithString(argv[0]).dataUsingEncoding($.NSUTF8StringEncoding);
  var f = $.CIFilter.filterWithName("CIQRCodeGenerator");
  f.setValueForKey(data, "inputMessage");
  var ci = f.outputImage.imageByApplyingTransform($.CGAffineTransformMakeScale(10, 10));
  var rep = $.NSBitmapImageRep.alloc.initWithCIImage(ci);
  var png = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $.NSDictionary.dictionary);
  return ObjC.unwrap(png.base64EncodedStringWithOptions(0));
}
"""

        def _gen_qr_b64(payload: str) -> str:
            return subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", gen_script, payload],
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            ).stdout.strip()

        qr_b64 = _gen_qr_b64(qr_payload)
        qr_b64_2 = _gen_qr_b64(qr_payload_2)
    else:
        import base64 as _b64

        # Two distinct 1x1 valid PNGs so non-macOS CI exercises distinct payload mapping.
        qr_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC"
        qr_b64_2 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC"
        payload_by_bytes = {
            _b64.b64decode(qr_b64): [qr_payload],
            _b64.b64decode(qr_b64_2): [qr_payload_2],
        }
        monkeypatch.setattr(
            totp_routes, "decode_qr_image_bytes", lambda data: payload_by_bytes[data]
        )

    loop, browser = live_browser

    async def _run():
        with LiveVaultServer(tmp_path, encrypted_pw="old-2fa-pw", paired_pw="MasterPass!99") as env:
            # Configure auto_lock_minutes = 0 to match user report
            tok = env.vc.unlock("MasterPass!99")["session_token"]
            env.vc.set_auto_lock_minutes(tok, 0)
            env.vc.lock_all()

            decode_events: list[dict] = []
            import_events: list[dict] = []

            async with _open_app_page(
                browser, env, init_script="delete window.BarcodeDetector;"
            ) as page:

                def _on_response(resp):
                    ev = {
                        "status": resp.status,
                        "has_vault_session": bool(resp.request.headers.get("x-vault-session")),
                    }
                    if resp.url.endswith("/api/v1/totp/decode-qr"):
                        decode_events.append(ev)
                    elif resp.url.endswith("/api/v1/totp/import"):
                        import_events.append(ev)

                page.on("response", _on_response)
                await page.click("#vault-btn")
                await page.fill("#vlt-unlock-pw", "MasterPass!99")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_selector("[data-vlt-sec='totp']")
                await page.click("[data-vlt-sec='totp']")
                await page.wait_for_selector("#vlt-manage-2fa-btn")
                await page.click("#vlt-manage-2fa-btn")
                await page.wait_for_selector(".totp-tab")

                # Switch to Add tab and verify BarcodeDetector is removed
                await page.locator(".totp-tab").nth(1).click()
                await page.wait_for_selector(".totp-drop")
                has_bd = await page.evaluate("() => 'BarcodeDetector' in window")
                assert has_bd is False

                start_url = page.url

                # Drop QR PNG directly onto .totp-drop
                await page.evaluate(
                    """(b64) => {
                      const bin = atob(b64);
                      const bytes = new Uint8Array(bin.length);
                      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
                      const file = new File([bytes], 'Screenshot 2026-12-28.png', { type: 'image/png' });
                      const dt = new DataTransfer();
                      dt.items.add(file);
                      const dz = document.querySelector('.totp-drop');
                      dz.dispatchEvent(new DragEvent('dragover', { bubbles: true, cancelable: true, dataTransfer: dt }));
                      dz.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
                    }""",
                    qr_b64,
                )

                await page.wait_for_function(
                    "() => document.querySelector('#modal-root')?.innerText.includes('qrdrop@example.com')",
                    timeout=15000,
                )
                assert len(decode_events) == 1
                assert len(import_events) == 1
                assert decode_events[0] == {"status": 200, "has_vault_session": True}
                assert import_events[0] == {"status": 200, "has_vault_session": True}
                assert await page.locator("#tv-unlock-pw").count() == 0
                assert page.url == start_url

                # Drop a file outside .totp-drop (on modal backdrop/heading area) — must prevent nav & stay unlocked
                drop_res = await page.evaluate(
                    """(b64) => {
                      const bin = atob(b64);
                      const bytes = new Uint8Array(bin.length);
                      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
                      const file = new File([bytes], 'Screenshot 2026-12-28.png', { type: 'image/png' });
                      const dt = new DataTransfer();
                      dt.items.add(file);
                      const target = document.querySelector('#modal-root .modal-head');
                      const ov = new DragEvent('dragover', { bubbles: true, cancelable: true, dataTransfer: dt });
                      target.dispatchEvent(ov);
                      const dp = new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt });
                      target.dispatchEvent(dp);
                      return { ovPrevented: ov.defaultPrevented, dpPrevented: dp.defaultPrevented };
                    }""",
                    qr_b64,
                )
                assert drop_res == {"ovPrevented": True, "dpPrevented": True}
                assert len(decode_events) == 1
                assert len(import_events) == 1
                assert page.url == start_url
                assert await page.locator("#tv-unlock-pw").count() == 0

                # Drop a distinct QR PNG onto importPanel (outside .totp-drop) on Add tab — must decode, import & stay unlocked
                await page.locator(".totp-tab").nth(1).click()
                await page.wait_for_selector(".totp-drop")
                await page.evaluate(
                    """(b64) => {
                      const bin = atob(b64);
                      const bytes = new Uint8Array(bin.length);
                      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
                      const file = new File([bytes], 'Screenshot-panel.png', { type: '' });
                      const dt = new DataTransfer();
                      dt.items.add(file);
                      const panels = document.querySelectorAll('#modal-root .totp-panel');
                      const panel = panels[1];
                      panel.dispatchEvent(new DragEvent('dragover', { bubbles: true, cancelable: true, dataTransfer: dt }));
                      panel.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
                    }""",
                    qr_b64_2,
                )
                await page.wait_for_function(
                    "() => document.querySelector('#modal-root')?.innerText.includes('qrpanel@example.com')",
                    timeout=15000,
                )
                assert len(decode_events) == 2
                assert len(import_events) == 2
                assert decode_events[1] == {"status": 200, "has_vault_session": True}
                assert import_events[1] == {"status": 200, "has_vault_session": True}
                assert await page.locator("#tv-unlock-pw").count() == 0
                assert page.url == start_url

    loop.run_until_complete(_run())


def test_live_core_manager_redesign_and_onboarding(tmp_path, monkeypatch, live_browser):
    from src.services.browser import cores as cores_mod

    _forbid_real_pm(monkeypatch)
    monkeypatch.setattr(
        cores_mod,
        "_camoufox_inventory",
        lambda: {
            "engine": "camoufox",
            "selected_version": "159.0-beta.48",
            "installed": False,
            "override": False,
            "source": "fixture",
            "executable": None,
        },
    )
    loop, browser = live_browser

    async def _run():
        with LiveVaultServer(tmp_path, encrypted_pw=None) as env:
            async with _open_app_page(browser, env) as page:
                # 1. Onboarding in New Profile modal warns when Camoufox is missing
                await page.click("#new-btn")
                await page.wait_for_selector("#f-core-hint[data-core-missing='camoufox']")
                hint_txt = await page.locator("#f-core-hint").inner_text()
                assert "python -m camoucat fetch" in hint_txt
                await page.keyboard.press("Escape")
                await page.wait_for_selector("#f-core-hint", state="detached")

                # 2. Browser Cores modal renders clean Obra Nova cards, short options, visible prune
                await page.click("#cores-btn")
                dialog = page.get_by_role("dialog")
                await dialog.wait_for(state="visible")
                assert await dialog.get_by_role("heading").count() == 1
                assert await dialog.locator('[data-core="camoufox"]').count() == 1
                assert await dialog.locator('[data-core="chrome"]').count() == 1
                assert await dialog.locator("#core-prune-ack").is_visible()
                opt_texts = await dialog.locator("#core-choice option").all_inner_texts()
                assert all("Wave 3" not in txt and "signoff" not in txt for txt in opt_texts)
                # Select preview core if present and confirm call-out shown while #core-result stays empty
                preview_vals = await dialog.locator("#core-choice option").evaluate_all(
                    "opts => opts.filter(o => o.value && o.textContent.includes('159.0.8154.59')).map(o => o.value)"
                )
                if preview_vals:
                    await dialog.locator("#core-choice").select_option(preview_vals[0])
                    assert await dialog.locator("#core-candidate-note").is_visible()
                    assert (await dialog.locator("#core-result").inner_text()).strip() == ""
                # Ensure dialog does not overflow viewport horizontally
                fits = await dialog.evaluate(
                    "el => el.getBoundingClientRect().width <= window.innerWidth"
                )
                assert fits is True
                await dialog.locator(".modal-foot").get_by_role("button", name="Close").click()

    loop.run_until_complete(_run())


def test_live_vault_recovery_key_eye_toggle_and_safe_reset(tmp_path, monkeypatch, live_browser):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        with LiveVaultServer(tmp_path, encrypted_pw=None) as env:
            async with _open_app_page(browser, env) as page:
                # 1. Open Vault and initialize with new Master Password
                await page.click("#vault-btn")
                await page.wait_for_selector("#vlt-setup-pw")
                await page.fill("#vlt-setup-pw", "FirstVault!99")
                await page.fill("#vlt-setup-conf", "FirstVault!99")
                await page.click("#vlt-setup-submit")

                # 2. Non-blocking Recovery Key banner appears while #vlt-new-btn remains usable
                await page.wait_for_selector("#vlt-recovery-banner")
                rk = (await page.locator("#vlt-rec-banner-key").inner_text()).strip()
                assert rk.startswith("RONC-")
                await page.click("#vlt-new-btn")
                await page.fill("#ve-title", "Cloud Account")
                await page.fill("#ve-user", "owner@example.test")
                await page.fill("#ve-pass", "KeepSecret!42")
                await page.click("#ve-save-btn")
                await page.wait_for_function(
                    "() => document.querySelector('#vlt-list-pane')?.innerText.includes('Cloud Account')"
                )
                # Dismiss one-time banner
                await page.click("#vlt-rec-dismiss-btn")
                assert await page.locator("#vlt-recovery-banner").count() == 0

                # 3. Lock Vault -> test password visibility eye toggle
                await page.click("#vlt-lock-btn")
                await page.wait_for_selector("#vlt-unlock-pw")
                assert await page.locator("#vlt-unlock-pw").get_attribute("type") == "password"
                await page.click("#vlt-unlock-pw-eye")
                assert await page.locator("#vlt-unlock-pw").get_attribute("type") == "text"
                await page.click("#vlt-unlock-pw-eye")
                assert await page.locator("#vlt-unlock-pw").get_attribute("type") == "password"

                # 4. Recover Master Password via Forgot Master Password? modal
                await page.click("#vlt-forgot-btn")
                await page.wait_for_selector("#vr-key")
                await page.fill("#vr-key", rk)
                await page.fill("#vr-new-pw", "SecondVault!88")
                await page.fill("#vr-conf-pw", "SecondVault!88")
                await page.click("#vr-recover-btn")
                await page.wait_for_selector("#vr-recover-btn", state="detached")
                await page.wait_for_selector("#vlt-unlock-pw")

                # 5. Unlock with recovered password and verify item survived
                await page.fill("#vlt-unlock-pw", "SecondVault!88")
                await page.click("#vlt-unlock-submit")
                await page.wait_for_function(
                    "() => document.querySelector('#vlt-list-pane')?.innerText.includes('Cloud Account')"
                )

                # 6. Lock -> Forgot Password -> Reset Vault tab -> RESET archives files & returns to setup
                await page.click("#vlt-lock-btn")
                await page.wait_for_selector("#vlt-forgot-btn")
                await page.click("#vlt-forgot-btn")
                await page.click("#vr-tab-reset")
                await page.wait_for_selector("#vr-reset-confirm")
                assert await page.is_disabled("#vr-reset-btn") is True
                await page.fill("#vr-reset-confirm", "RESET")
                assert await page.is_disabled("#vr-reset-btn") is False
                await page.click("#vr-reset-btn")
                await page.wait_for_selector("#vlt-setup-pw")
                archives = list(tmp_path.glob("vault-archived-*"))
                assert len(archives) == 1
                assert (archives[0] / "secrets_vault.json").is_file()

    loop.run_until_complete(_run())


@asynccontextmanager
async def _hold_vault_response(page, env, action, *, drop=False, timeout=10.0):
    pattern = f"**/api/v1/vault/{action}"
    gate = _RouteGate(timeout)
    done = asyncio.Event()
    triggered = False

    async def hold(route):
        nonlocal triggered
        triggered = True
        try:
            assert route.request.method == ("GET" if action == "status" else "POST")
            response = await _fetch_tracked(route, env, timeout_ms=int(timeout * 1000))
            assert response.status == 200
            gate.started.set()
            await gate.wait_release()
            if drop:
                await route.abort("failed")
            else:
                await route.fulfill(response=response)
        except asyncio.CancelledError as exc:
            gate.fail(exc)
            raise
        except Exception as exc:
            gate.fail(exc)
            with suppress(Exception):
                await route.abort("failed")
        finally:
            done.set()

    await page.route(pattern, hold, times=1)
    succeeded = False
    try:
        yield gate
        gate.close()
        await asyncio.wait_for(done.wait(), timeout)
        gate.raise_if_failed()
        succeeded = True
    finally:
        gate.close()
        if triggered and not done.is_set():
            with suppress(Exception):
                await asyncio.wait_for(done.wait(), min(timeout, 2.0))
        try:
            await page.unroute(pattern, hold)
        except Exception:
            if succeeded:
                raise


def test_live_vault_codex_r1_recovery_and_reset_regressions(tmp_path, monkeypatch, live_browser):
    import re

    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def _run():
        with LiveVaultServer(tmp_path, encrypted_pw=None) as env:
            async with _open_app_page(browser, env) as page:
                # 1. #3: Abort first GET /api/v1/vault/status after setup -> workspace + retry + zero secrets in state
                aborted_once = {"done": False}

                async def _abort_first_status(route):
                    if not aborted_once["done"] and route.request.method == "GET":
                        aborted_once["done"] = True
                        await route.abort("failed")
                        return
                    await route.continue_()

                await page.click("#vault-btn")
                await page.wait_for_selector("#vlt-setup-pw")
                await page.route("**/api/v1/vault/status", _abort_first_status)
                await page.fill("#vlt-setup-pw", "LiveR1Pass!99")
                await page.fill("#vlt-setup-conf", "LiveR1Pass!99")
                await page.click("#vlt-setup-submit")
                await page.wait_for_selector("#vlt-recovery-banner")
                await page.wait_for_selector("#vlt-load-retry-banner")
                rk_old = (await page.locator("#vlt-rec-banner-key").inner_text()).strip()
                has_secrets = await page.evaluate(
                    "() => ('recovery_key' in vaultStatusState) || ('session_token' in vaultStatusState)"
                )
                assert has_secrets is False
                await page.unroute("**/api/v1/vault/status", _abort_first_status)
                await page.click("#vlt-load-retry-btn")
                await page.wait_for_selector("#vlt-load-retry-banner", state="detached")

                # 2. #5 + #1 + #2: Keep #vlt-recovery-banner UP while filling unsaved editor fields
                await page.click("#vlt-new-btn")
                await page.fill("#ve-title", "Draft Survives")
                await page.fill("#ve-pass", "DraftSecret!7")
                assert await page.locator("#vlt-recovery-banner").count() == 1

                # 3. Hold real /vault/recovery-key response -> old banner vanishes immediately on dispatch,
                #    Escape + reopen Settings keeps mutex held -> new key shown & kit bytes valid
                async with _hold_vault_response(page, env, "recovery-key") as gate:
                    await page.click("#vlt-settings-btn")
                    await page.wait_for_selector("#vs-rec-cur-pw")
                    await page.fill("#vs-rec-cur-pw", "LiveR1Pass!99")
                    await page.click("#vs-rec-gen-btn")
                    await gate.wait_started("POST recovery-key")
                    assert await page.locator("#vlt-recovery-banner").count() == 0
                    # Close Settings with Escape while response is held after server 200
                    await page.keyboard.press("Escape")
                    await page.wait_for_selector("#vs-rec-gen-btn", state="detached")
                    # Reopen Settings: all three writes must be disabled
                    await page.click("#vlt-settings-btn")
                    await page.wait_for_selector("#vs-rec-gen-btn")
                    assert await page.is_disabled("#vs-save-btn") is True
                    assert await page.is_disabled("#vs-rot-btn") is True
                    assert await page.is_disabled("#vs-rec-gen-btn") is True
                await page.wait_for_selector("#vs-rec-key-val")
                rk_new = (await page.locator("#vs-rec-key-val").inner_text()).strip()
                assert rk_new != rk_old
                assert await page.input_value("#ve-title") == "Draft Survives"
                assert await page.input_value("#ve-pass") == "DraftSecret!7"

                # Download Emergency Kit .txt and verify actual downloaded bytes contain ONLY rk_new
                async with page.expect_download() as dl_info:
                    await page.click("#vs-rec-dl-btn")
                dl = await dl_info.value
                kit_path = tmp_path / dl.suggested_filename
                await dl.save_as(str(kit_path))
                kit_text = kit_path.read_text(encoding="utf-8")
                keys_in_kit = re.findall(r"RONC-(?:[A-Z2-7]{4}-){7}[A-Z2-7]{4}", kit_text)
                assert keys_in_kit == [rk_new]
                await page.keyboard.press("Escape")
                assert await page.locator("#vlt-recovery-banner").count() == 0

                # 3b. Close Settings WITHOUT reopening during held key gen -> key delivered to banner,
                #     and dismissing banner preserves unsaved editor drafts (#2, #5)
                async with _hold_vault_response(page, env, "recovery-key") as gate:
                    await page.click("#vlt-settings-btn")
                    await page.wait_for_selector("#vs-rec-cur-pw")
                    await page.fill("#vs-rec-cur-pw", "LiveR1Pass!99")
                    await page.click("#vs-rec-gen-btn")
                    await gate.wait_started("POST recovery-key")
                    await page.keyboard.press("Escape")
                    await page.wait_for_selector("#vs-rec-gen-btn", state="detached")
                await page.wait_for_selector("#vlt-recovery-banner")
                rk_latest = (await page.locator("#vlt-rec-banner-key").inner_text()).strip()
                assert rk_latest not in (rk_old, rk_new)
                async with page.expect_download() as dl_info2:
                    await page.click("#vlt-rec-dl-btn")
                dl2 = await dl_info2.value
                kit_path2 = tmp_path / f"banner-{dl2.suggested_filename}"
                await dl2.save_as(str(kit_path2))
                keys_in_kit2 = re.findall(
                    r"RONC-(?:[A-Z2-7]{4}-){7}[A-Z2-7]{4}",
                    kit_path2.read_text(encoding="utf-8"),
                )
                assert keys_in_kit2 == [rk_latest]
                await page.click("#vlt-rec-dismiss-btn")
                await page.wait_for_selector("#vlt-recovery-banner", state="detached")
                assert await page.input_value("#ve-title") == "Draft Survives"
                assert await page.input_value("#ve-pass") == "DraftSecret!7"

                # Real HTTP recovery confirms rk_old & superseded rk_new -> 403, downloaded rk_latest -> 200
                with httpx.Client(base_url=env.base_url) as cli:
                    for stale_key in (rk_old, rk_new):
                        r_stale = cli.post(
                            "/api/v1/vault/recover",
                            json={"recovery_key": stale_key, "new_password": "ShouldFail!1"},
                        )
                        assert env.assert_no_store_httpx(r_stale).status_code == 403
                    r_new = cli.post(
                        "/api/v1/vault/recover",
                        json={"recovery_key": rk_latest, "new_password": "RecoveredLive!2"},
                    )
                    assert env.assert_no_store_httpx(r_new).status_code == 200

                # 4. #7: Password eye remasks on tab switch & first click matches label
                await page.click("#vlt-lock-btn")
                await page.wait_for_selector("#vlt-forgot-btn")
                await page.click("#vlt-forgot-btn")
                await page.wait_for_selector("#vr-new-pw-eye")
                await page.click("#vr-new-pw-eye")
                assert await page.locator("#vr-new-pw").get_attribute("type") == "text"
                await page.click("#vr-tab-reset")
                await page.click("#vr-tab-recover")
                assert await page.locator("#vr-new-pw").get_attribute("type") == "password"
                assert "Show" in (
                    await page.locator("#vr-new-pw-eye").get_attribute("aria-label") or ""
                )
                await page.click("#vr-new-pw-eye")
                assert await page.locator("#vr-new-pw").get_attribute("type") == "text"

                # 5. #6: Hold real /vault/reset -> tabs frozen while busy -> completes to setup
                async with _hold_vault_response(page, env, "reset") as gate:
                    await page.click("#vr-tab-reset")
                    await page.fill("#vr-reset-confirm", "RESET")
                    await page.click("#vr-reset-btn")
                    await gate.wait_started("POST reset")
                    assert await page.is_disabled("#vr-tab-recover") is True
                await page.wait_for_selector("#vlt-setup-pw")

                # Close Vault overlay cleanly & check #11: /cores 503 hides alert for both engines
                await page.keyboard.press("Escape")
                await page.route(
                    "**/api/v1/cores",
                    lambda route: route.fulfill(
                        status=503, content_type="application/json", body='{"detail":"down"}'
                    ),
                )
                await page.click("#new-btn")
                await page.wait_for_selector("#f-engine")
                await page.wait_for_timeout(150)
                assert await page.locator("#f-core-hint").get_attribute("data-core-missing") is None
                assert await page.locator("#f-core-hint").is_hidden() is True
                await page.select_option("#f-engine", "chrome")
                assert await page.locator("#f-core-hint").get_attribute("data-core-missing") is None
                assert await page.locator("#f-core-hint").is_hidden() is True

                # Confirm pagehide teardown leaves zero one-time secrets in RAM state (#3)
                await page.evaluate("() => window.dispatchEvent(new Event('pagehide'))")
                clean_after_hide = await page.evaluate(
                    "() => vaultPendingRecoveryKey === null && !('recovery_key' in vaultStatusState) && !('session_token' in vaultStatusState)"
                )
                assert clean_after_hide is True

    loop.run_until_complete(_run())


def test_recovery_route_gate_bounds_missing_dispatch_and_fetch_error():
    from unittest.mock import AsyncMock, MagicMock

    async def run():
        page = AsyncMock()
        with pytest.raises(AssertionError, match="Timed out"):
            async with _hold_vault_response(page, None, "reset", timeout=0.03) as gate:
                await gate.wait_started()
        assert gate.release.is_set()
        route = AsyncMock()
        route.request.method = "POST"
        route.fetch.side_effect = OSError("fetch failed")
        with pytest.raises(OSError, match="fetch failed"):
            async with _hold_vault_response(page, None, "reset", timeout=0.1) as gate:
                await page.route.call_args.args[1](route)
                await gate.wait_started()
        assert gate.release.is_set()
        route.abort.assert_awaited_once()

        # Body error after wait_started() must let active handler finish BEFORE unroute.
        env = MagicMock()
        page_teardown = AsyncMock()
        route_slow = AsyncMock()
        route_slow.request.method = "POST"
        resp = MagicMock()
        resp.status = 200
        resp.headers = {"cache-control": "no-store"}
        route_slow.fetch.return_value = resp
        events: list[str] = []

        async def _slow_fulfill(**_kwargs):
            await asyncio.sleep(0.05)
            events.append("fulfilled")

        async def _record_unroute(*_args):
            events.append("unrouted")

        route_slow.fulfill.side_effect = _slow_fulfill
        page_teardown.unroute.side_effect = _record_unroute
        task = None
        with pytest.raises(RuntimeError, match="body failed"):
            async with _hold_vault_response(page_teardown, env, "reset", timeout=1.0) as gate_slow:
                task = asyncio.create_task(page_teardown.route.call_args.args[1](route_slow))
                await gate_slow.wait_started()
                raise RuntimeError("body failed")
        assert task is not None
        await task
        assert events == ["fulfilled", "unrouted"]

        # Secondary TargetClosedError on route.abort() must not mask original fetch error.
        page_abort = AsyncMock()
        route_abort = AsyncMock()
        route_abort.request.method = "POST"
        route_abort.fetch.side_effect = RuntimeError("origin fetch error")
        route_abort.abort.side_effect = RuntimeError("TargetClosedError")
        with pytest.raises(RuntimeError, match="origin fetch error"):
            async with _hold_vault_response(page_abort, env, "reset", timeout=0.5) as gate_abort:
                await page_abort.route.call_args.args[1](route_abort)
                await gate_abort.wait_started()

        # A cancelled handler is done but has not delivered its response.
        page_cancel = AsyncMock()
        route_cancel = AsyncMock()
        route_cancel.request.method = "POST"
        route_cancel.fetch.return_value = resp
        with pytest.raises(asyncio.CancelledError):
            async with _hold_vault_response(page_cancel, env, "reset", timeout=1) as gate_cancel:
                handler = page_cancel.route.call_args.args[1]
                task = asyncio.create_task(handler(route_cancel))
                await gate_cancel.wait_started()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        route_cancel.fulfill.assert_not_awaited()
        page_cancel.unroute.assert_awaited_once()

    asyncio.run(run())


def test_route_gate_preserves_first_failure():
    from unittest.mock import AsyncMock, MagicMock

    async def run():
        page = AsyncMock()
        page.unroute.side_effect = RuntimeError("cleanup")
        with pytest.raises(RuntimeError, match="body"):
            async with _hold_vault_response(page, None, "reset"):
                raise RuntimeError("body")
        route = AsyncMock()
        route.request.method = "POST"
        response = MagicMock()
        response.status = 200
        response.headers = {"cache-control": "no-store"}
        route.fetch.return_value = response
        with pytest.raises(RuntimeError, match="cleanup"):
            async with _hold_vault_response(page, MagicMock(), "reset", timeout=1) as gate:
                gate.close()
                await page.route.call_args.args[1](route)

    asyncio.run(run())


async def _prepare_recovery_form(page, action):
    await page.click("#vault-btn")
    await page.fill("#vlt-setup-pw", "InitialPass!42")
    await page.fill("#vlt-setup-conf", "InitialPass!42")
    await page.click("#vlt-setup-submit")
    key = await page.locator("#vlt-rec-banner-key").inner_text()
    await page.click("#vlt-lock-btn")
    await page.click("#vlt-forgot-btn")
    if action == "reset":
        await page.click("#vr-tab-reset")
        await page.fill("#vr-reset-confirm", "RESET")
    else:
        await page.fill("#vr-key", key)
        await page.fill("#vr-new-pw", "RecoveredPass!42")
        await page.fill("#vr-conf-pw", "RecoveredPass!42")
    posts = []
    page.on(
        "request",
        lambda r: (
            posts.append(r.url.split("/")[-1])
            if r.method == "POST" and "/vault/" in r.url
            else None
        ),
    )
    return posts


@pytest.mark.parametrize(
    "action,drop,fail_check",
    [
        ("recover", False, False),
        ("reset", False, False),
        ("reset", False, True),
        ("recover", True, False),
        ("reset", True, False),
        ("reset", True, True),
    ],
)
def test_live_recovery_single_flight_and_lost_response(
    tmp_path, monkeypatch, live_browser, action, drop, fail_check
):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def run():
        with LiveVaultServer(tmp_path, encrypted_pw=None) as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                posts = await _prepare_recovery_form(page, action)
                async with _hold_vault_response(page, env, action, drop=drop) as gate:
                    await page.click(f"#vr-{action}-btn")
                    await gate.wait_started(action)
                    if not drop:
                        await page.keyboard.press("Escape")
                        await page.wait_for_selector("#vlt-recovery-pending")
                        assert (
                            await page.locator("#vlt-forgot-btn, #vlt-unlock-submit").count() == 0
                        )
                        await page.evaluate("() => openVaultRecoveryModal()")
                        assert await page.locator("#vr-tab-reset, #vr-tab-recover").count() == 0
                        if fail_check:
                            await page.keyboard.press("Escape")
                            await page.wait_for_selector("#vault-overlay", state="hidden")
                    if fail_check:
                        await page.route(
                            "**/api/v1/vault/status", lambda route: route.abort("failed"), times=1
                        )
                if fail_check:
                    if not drop:
                        await page.wait_for_function("() => Boolean(vaultRecoveryOp?.deferred)")
                        await page.click("#vault-btn")
                    await page.wait_for_selector("#vlt-recovery-recheck")
                    assert await page.locator("#vr-reset-btn, #vlt-forgot-btn").count() == 0
                    await page.click("#vlt-recovery-recheck")
                await page.wait_for_selector(
                    "#vlt-setup-pw" if action == "reset" else "#vlt-unlock-pw"
                )
                msg = await page.locator(".vault-gate-card .msg").first.inner_text()
                if action == "reset":
                    archives = list(tmp_path.glob("vault-archived-*"))
                    assert len(archives) == 1
                    assert ("could not be confirmed" if drop else archives[0].name) in msg
                else:
                    assert ("not confirmed" if drop else "Master Password reset") in msg
                assert posts == [action]

    loop.run_until_complete(run())


def test_live_rejected_generation_warns_without_restoring_key(tmp_path, monkeypatch, live_browser):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def run():
        with LiveVaultServer(tmp_path, encrypted_pw=None) as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                await page.click("#vault-btn")
                await page.fill("#vlt-setup-pw", "InitialPass!42")
                await page.fill("#vlt-setup-conf", "InitialPass!42")
                await page.click("#vlt-setup-submit")
                await page.wait_for_selector("#vlt-recovery-banner")
                await page.click("#vlt-settings-btn")
                for previous_uncertain in [False, True]:
                    if previous_uncertain:
                        async with _hold_vault_response(
                            page, env, "recovery-key", drop=True
                        ) as gate:
                            await page.fill("#vs-rec-cur-pw", "InitialPass!42")
                            await page.click("#vs-rec-gen-btn")
                            await gate.wait_started()
                        await page.wait_for_function("() => vaultRecGenUnconfirmed")
                    await page.fill("#vs-rec-cur-pw", "wrong-password")
                    async with page.expect_response("**/api/v1/vault/recovery-key") as response:
                        await page.click("#vs-rec-gen-btn")
                    assert (await response.value).status == 403
                    await page.wait_for_function("() => !vaultRecGenInFlight")
                    assert await page.locator("#vlt-rec-banner-key, #vs-rec-key-val").count() == 0
                    warning = "could not be shown" if previous_uncertain else "No replacement key"
                    assert warning in await page.locator("#vs-rec-msg").inner_text()
                    assert warning in await page.locator("#vlt-rec-unconfirmed-banner").inner_text()

    loop.run_until_complete(run())


@pytest.mark.parametrize(
    "case",
    [
        "corrupted",
        "other_tab_reset",
        "missing_secrets_partner",
        "reset_before_recheck",
        "setup_before_recheck",
    ],
)
def test_live_recover_409_does_not_claim_password_change_unconfirmed(
    tmp_path, monkeypatch, live_browser, case
):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def run():
        with LiveVaultServer(tmp_path, encrypted_pw=None) as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                await page.click("#vault-btn")
                await page.fill("#vlt-setup-pw", "InitialPass!42")
                await page.fill("#vlt-setup-conf", "InitialPass!42")
                await page.click("#vlt-setup-submit")
                key = (await page.locator("#vlt-rec-banner-key").inner_text()).strip()
                await page.click("#vlt-lock-btn")
                await page.click("#vlt-forgot-btn")
                await page.fill("#vr-key", key)
                await page.fill("#vr-new-pw", "NewPass!9999")
                await page.fill("#vr-conf-pw", "NewPass!9999")
                if case == "corrupted":
                    (tmp_path / "secrets_vault.json").write_text("{corrupt-json", encoding="utf-8")
                    expected_selector = "#vlt-corrupt-card"
                elif case == "other_tab_reset":
                    env.vc.reset_archive("RESET")
                    expected_selector = "#vlt-setup-pw"
                else:
                    (tmp_path / "secrets_vault.json").unlink()
                    expected_selector = "#vlt-unlock-pw"
                if case.endswith("_before_recheck"):
                    await page.route(
                        "**/api/v1/vault/status", lambda route: route.abort("failed"), times=1
                    )
                async with page.expect_response("**/api/v1/vault/recover") as resp_info:
                    await page.click("#vr-recover-btn")
                resp = await resp_info.value
                assert resp.status == 409
                if case.endswith("_before_recheck"):
                    await page.wait_for_selector("#vlt-recovery-recheck")
                    env.vc.reset_archive("RESET")
                    if case == "setup_before_recheck":
                        env.vc.setup("OtherClient!42")
                    else:
                        expected_selector = "#vlt-setup-pw"
                    await page.click("#vlt-recovery-recheck")
                await page.wait_for_selector(expected_selector)
                msg = await page.locator(".vault-gate-card .msg").first.inner_text()
                assert "Password change not confirmed" not in msg
                assert "Try unlocking with the new password" not in msg
                if case == "missing_secrets_partner":
                    assert "secrets_missing" in msg
                elif case.endswith("_before_recheck"):
                    assert "secrets_missing" not in msg

    loop.run_until_complete(run())


@pytest.mark.parametrize("action", ["recover", "reset"])
@pytest.mark.parametrize("reopen", ["never", "after_post", "during_status"])
def test_live_delayed_recovery_uses_latest_gate(
    tmp_path, monkeypatch, live_browser, action, reopen
):
    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser

    async def run():
        with LiveVaultServer(tmp_path, encrypted_pw=None) as env:
            async with _open_app_page(browser, env, pause_clock=True) as page:
                posts = await _prepare_recovery_form(page, action)
                during_status = reopen == "during_status"
                endpoint = "status" if during_status else action
                async with _hold_vault_response(page, env, endpoint) as gate:
                    await page.click(f"#vr-{action}-btn")
                    await gate.wait_started()
                    if reopen == "after_post":
                        await page.keyboard.press("Escape")
                    if reopen != "never":
                        await page.wait_for_selector("#vlt-recovery-pending")
                        await page.keyboard.press("Escape")
                        await page.wait_for_selector("#vault-overlay", state="hidden")
                    if action == "reset":
                        env.vc.setup("OtherClient!42")
                    else:
                        env.vc.reset_archive("RESET")
                    if during_status:
                        await page.click("#vault-btn")
                if reopen == "after_post":
                    await page.wait_for_function(
                        "() => Boolean(vaultRecoveryOp?.deferred)", timeout=5000
                    )
                    await page.click("#vault-btn")
                await page.wait_for_selector(
                    "#vlt-unlock-pw" if action == "reset" else "#vlt-setup-pw", timeout=5000
                )
                msg = await page.locator(".vault-gate-card .msg").first.inner_text()
                if action == "reset":
                    (archive,) = tmp_path.glob("vault-archived-*")
                    assert archive.name in msg and "Set a new Master Password" not in msg
                else:
                    assert "Unlock with your new password" not in msg
                assert posts == [action]

    loop.run_until_complete(run())


@pytest.mark.parametrize("encrypted", [False, True])
def test_live_resume_markerless_reset_with_remaining_totp(
    tmp_path, monkeypatch, live_browser, encrypted
):
    from src.services.vault import coordinator as c

    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser
    claim = c._rename_claim_file

    def interrupt(src, dst):
        claim(src, dst)
        raise OSError("stop after moving Secrets")

    async def run():
        with LiveVaultServer(tmp_path, encrypted_pw="OldTotp!42" if encrypted else None) as env:
            Path(env.secrets_path).write_bytes(b"{")
            totp = Path(env.totp_path)
            original = totp.read_bytes()
            async with _open_app_page(browser, env) as page:
                await page.click("#vault-btn")
                for status in (503, 200):
                    await page.click("#vlt-corrupt-reset-btn", timeout=4000)
                    assert await page.is_disabled("#vr-reset-btn")
                    await page.fill("#vr-reset-confirm", "RESET")
                    with monkeypatch.context() as mp:
                        if status == 503:
                            mp.setattr(c, "_rename_claim_file", interrupt)
                        async with page.expect_response("**/api/v1/vault/reset") as req:
                            await page.click("#vr-reset-btn")
                        assert (await req.value).status == status
                    if status == 503:
                        assert totp.read_bytes() == original
                        await page.reload()
                        await page.click("#vault-btn")
                await page.wait_for_selector("#vlt-setup-pw")
                (archive,) = tmp_path.glob("vault-archived-*")
                assert (archive / totp.name).read_bytes() == original
                assert not totp.exists() and not (tmp_path / c.RESET_PENDING_NAME).exists()

    loop.run_until_complete(run())


def test_live_last_claim_standalone_2fa_and_reset_unverified_ui(
    tmp_path, monkeypatch, live_browser
):
    from src.services.vault import coordinator as c

    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser
    claim = c._rename_claim_file

    def interrupt(src, dst):
        claim(src, dst)
        raise OSError("stop after last claim")

    async def run():
        # Case 1: crash after last claim -> Setup -> Open Standalone 2FA -> add entry -> no brick -> Setup -> Reset
        case1 = tmp_path / "case1"
        case1.mkdir()
        with LiveVaultServer(case1, encrypted_pw=None) as env:
            env.vc.setup("InitialPass!42")
            Path(env.totp_path).unlink()
            Path(env.vc.marker_path).unlink()
            with monkeypatch.context() as mp:
                mp.setattr(c, "_rename_claim_file", interrupt)
                with pytest.raises(OSError, match="stop after last claim"):
                    env.vc.reset_archive("RESET")
            assert (case1 / c.RESET_PENDING_NAME).exists()
            (arch1,) = case1.glob("vault-archived-*")
            saved_s1 = (arch1 / "secrets_vault.json").read_bytes()
            async with await browser.new_context() as ctx:
                page = await ctx.new_page()
                page.on("response", env.track_response)
                await _pause_poll_clock(page)
                async with page.expect_response("**/api/v1/totp/status") as boot_totp:
                    await page.goto(env.base_url, wait_until="domcontentloaded")
                boot_st = await (await boot_totp.value).json()
                assert boot_st["encrypted"] is False and boot_st["locked"] is False
                assert boot_st["paired"] is False
                await page.click("#vault-btn")
                await page.wait_for_selector("#vlt-open-2fa-btn")
                await page.click("#vlt-open-2fa-btn")
                await page.get_by_role("button", name="Add / Import").click()
                await page.fill("#tv-issuer", "Acme")
                await page.fill("#tv-account", "u@example.com")
                await page.fill("#tv-secret", "JBSWY3DPEHPK3PXP")
                # Damaged archive -> standalone 2FA modal shows friendly vlt_reset_incomplete, not raw code
                (arch1 / "secrets_vault.json").write_bytes(b"")
                async with page.expect_response("**/api/v1/totp/entries") as bad_add:
                    await page.get_by_role("button", name="Save Entry").click()
                assert (await bad_add.value).status == 409
                await page.wait_for_function(
                    "() => document.body.innerText.includes('Reset could not be verified')"
                )
                assert (case1 / c.RESET_PENDING_NAME).exists()
                assert not Path(env.totp_path).exists()
                # Repair archive -> retry succeeds cleanly with zero corruption banner
                (arch1 / "secrets_vault.json").write_bytes(saved_s1)
                async with page.expect_response("**/api/v1/totp/entries") as add_resp:
                    await page.get_by_role("button", name="Save Entry").click()
                assert (await add_resp.value).status == 201
                await page.wait_for_timeout(150)
                assert "2FA Vault File Corrupted" not in await page.locator("body").inner_text()
                assert not (case1 / c.RESET_PENDING_NAME).exists()
                await page.keyboard.press("Escape")
                await page.wait_for_selector("#vlt-setup-pw")
                await page.fill("#vlt-setup-pw", "NewMaster!42")
                await page.fill("#vlt-setup-conf", "NewMaster!42")
                async with page.expect_response("**/api/v1/vault/setup") as setup_resp:
                    await page.click("#vlt-setup-submit")
                assert (await setup_resp.value).status == 200
                await page.click("#vlt-lock-btn")
                await page.click("#vlt-forgot-btn")
                await page.click("#vr-tab-reset")
                await page.fill("#vr-reset-confirm", "RESET")
                async with page.expect_response("**/api/v1/vault/reset") as reset_resp:
                    await page.click("#vr-reset-btn")
                assert (await reset_resp.value).status == 200
                await page.wait_for_selector("#vlt-setup-pw")

        # Case 2: damaged archive after last claim -> Reset 409 & Setup 409 both show vlt_reset_incomplete
        case2 = tmp_path / "case2"
        case2.mkdir()
        with LiveVaultServer(case2, encrypted_pw=None) as env2:
            env2.vc.setup("InitialPass!42")
            Path(env2.totp_path).unlink()
            Path(env2.vc.marker_path).unlink()
            Path(env2.secrets_path).write_bytes(b"{")

            def interrupt_and_damage(src, dst):
                claim(src, dst)
                (arch,) = case2.glob("vault-archived-*")
                (arch / "secrets_vault.json").write_bytes(b"")

            async with _open_app_page(browser, env2, pause_clock=True) as page:
                await page.click("#vault-btn")
                await page.click("#vlt-corrupt-reset-btn")
                await page.fill("#vr-reset-confirm", "RESET")
                with monkeypatch.context() as mp:
                    mp.setattr(c, "_rename_claim_file", interrupt_and_damage)
                    async with page.expect_response("**/api/v1/vault/reset") as r_info:
                        await page.click("#vr-reset-btn")
                    assert (await r_info.value).status == 409
                await page.wait_for_selector("#vlt-setup-pw")
                msg = await page.locator(".vault-gate-card .msg").first.inner_text()
                assert "Reset could not be verified" in msg
                assert "ready for setup" not in msg
                await page.fill("#vlt-setup-pw", "NewMaster!42")
                await page.fill("#vlt-setup-conf", "NewMaster!42")
                async with page.expect_response("**/api/v1/vault/setup") as s_info:
                    await page.click("#vlt-setup-submit")
                assert (await s_info.value).status == 409
                msg2 = await page.locator(".vault-gate-card .msg").first.inner_text()
                assert "Reset could not be verified" in msg2
                assert msg2.strip() != "reset_unverified"

    loop.run_until_complete(run())


def test_live_warm_empty_2fa_and_503_reset_unverified_ui(tmp_path, monkeypatch, live_browser):
    from src.services.vault import coordinator as c

    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser
    claim = c._rename_claim_file

    def interrupt(src, dst):
        claim(src, dst)
        raise OSError("stop after last claim")

    async def run():
        with LiveVaultServer(tmp_path, encrypted_pw=None) as env:
            Path(env.totp_path).unlink(missing_ok=True)
            Path(env.vc.marker_path).unlink(missing_ok=True)
            Path(env.secrets_path).write_bytes(b"{")
            assert not Path(env.totp_path).exists() and not Path(env.vc.marker_path).exists()
            reset_posts = []
            async with await browser.new_context() as ctx:
                page = await ctx.new_page()
                page.on("response", env.track_response)
                page.on(
                    "request",
                    lambda r: (
                        reset_posts.append(r.url)
                        if r.method == "POST" and r.url.endswith("/api/v1/vault/reset")
                        else None
                    ),
                )
                await _pause_poll_clock(page)
                async with page.expect_response("**/api/v1/vault/status") as boot_vault:
                    await page.goto(env.base_url, wait_until="domcontentloaded")
                boot_vs = await (await boot_vault.value).json()
                assert boot_vs["paired"] is True and boot_vs["corrupted"] is True
                boot_ts = await page.evaluate("() => api('GET', '/totp/status')")
                assert boot_ts["paired"] is True and boot_ts["corrupted"] is True
                await page.click("#vault-btn")
                await page.click("#vlt-corrupt-reset-btn")
                await page.fill("#vr-reset-confirm", "RESET")
                await page.route(
                    "**/api/v1/vault/status", lambda route: route.abort("failed"), times=1
                )
                with monkeypatch.context() as mp:
                    mp.setattr(c, "_rename_claim_file", interrupt)
                    async with page.expect_response("**/api/v1/vault/reset") as r_info:
                        await page.click("#vr-reset-btn")
                    r = await r_info.value
                    assert r.status == 503
                    assert r.headers.get("x-vault-reason") == "reset_unverified"
                    assert (await r.json())["detail"] == "reset_unverified"
                await page.wait_for_selector("#vlt-recovery-recheck")
                await page.click("#vlt-back-btn")
                await page.wait_for_selector("#vault-overlay", state="hidden")
                await page.click("#vault-btn")
                await page.wait_for_selector("#vlt-recovery-recheck")
                await page.click("#vlt-recovery-recheck")
                await page.wait_for_selector("#vlt-setup-pw")
                gate_msg = await page.locator(".vault-gate-card .msg").first.inner_text()
                assert "Reset could not be verified" in gate_msg
                assert "ready for setup" not in gate_msg
                assert gate_msg.strip() != "reset_unverified"
                assert len(reset_posts) == 1

                # Same warm server: Standalone 2FA is unlocked (200 empty list), no unlock form
                await page.click("#vlt-open-2fa-btn")
                await page.wait_for_function(
                    "() => Array.from(document.querySelectorAll('button')).some((b) => b.textContent.includes('Add / Import'))"
                )
                assert await page.locator("#tv-unlock-pw").count() == 0
                assert await page.get_by_role("button", name="Add / Import").count() == 1
                (arch,) = tmp_path.glob("vault-archived-*")
                saved_s = (arch / "secrets_vault.json").read_bytes()
                (arch / "secrets_vault.json").write_bytes(b"")
                await page.get_by_role("button", name="Add / Import").click()
                await page.fill("#tv-issuer", "Acme")
                await page.fill("#tv-account", "u@example.com")
                await page.fill("#tv-secret", "JBSWY3DPEHPK3PXP")
                async with page.expect_response("**/api/v1/totp/entries") as bad_add:
                    await page.get_by_role("button", name="Save Entry").click()
                assert (await bad_add.value).status == 409
                await page.wait_for_function(
                    "() => document.body.innerText.includes('Reset could not be verified')"
                )
                assert not Path(env.totp_path).exists()
                await page.keyboard.press("Escape")
                await page.wait_for_selector("#vlt-setup-pw")
                await page.fill("#vlt-setup-pw", "NewMaster!42")
                await page.fill("#vlt-setup-conf", "NewMaster!42")
                async with page.expect_response("**/api/v1/vault/setup") as bad_setup:
                    await page.click("#vlt-setup-submit")
                assert (await bad_setup.value).status == 409
                setup_msg = await page.locator(".vault-gate-card .msg").first.inner_text()
                assert "Reset could not be verified" in setup_msg

                # Repair archive -> Add Entry succeeds (201), pending cleared, zero corruption banner
                (arch / "secrets_vault.json").write_bytes(saved_s)
                await page.click("#vlt-open-2fa-btn")
                await page.get_by_role("button", name="Add / Import").click()
                await page.fill("#tv-issuer", "Acme")
                await page.fill("#tv-account", "u@example.com")
                await page.fill("#tv-secret", "JBSWY3DPEHPK3PXP")
                async with page.expect_response("**/api/v1/totp/entries") as good_add:
                    await page.get_by_role("button", name="Save Entry").click()
                assert (await good_add.value).status == 201
                await page.wait_for_function("() => document.body.innerText.includes('Acme')")
                assert "2FA Vault File Corrupted" not in await page.locator("body").inner_text()
                assert not (tmp_path / c.RESET_PENDING_NAME).exists()

    loop.run_until_complete(run())


def test_live_dangling_links_and_reopen_after_reset_unverified_ui(
    tmp_path, monkeypatch, live_browser
):
    from src.services.vault import coordinator as c

    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser
    claim = c._rename_claim_file

    def interrupt(src, dst):
        claim(src, dst)
        raise OSError("stop after last claim")

    async def run():
        # Part 1 (POSIX): dangling Secrets/TOTP/marker links show corrupt card & preserve symlinks.
        if os.name != "nt":
            missing = tmp_path / "missing-live-target"
            for idx, (role, fname) in enumerate(
                [
                    ("secrets", "secrets_vault.json"),
                    ("totp", "totp_vault.json"),
                    ("marker", c.PAIRED_MARKER_NAME),
                ]
            ):
                d = tmp_path / f"dangling_{idx}_{role}"
                d.mkdir()
                with LiveVaultServer(d, encrypted_pw=None) as env:
                    Path(env.secrets_path).unlink(missing_ok=True)
                    Path(env.totp_path).unlink(missing_ok=True)
                    Path(env.vc.marker_path).unlink(missing_ok=True)
                    link = d / fname
                    os.symlink(missing, link)
                    async with await browser.new_context() as ctx:
                        page = await ctx.new_page()
                        page.on("response", env.track_response)
                        await _pause_poll_clock(page)
                        await page.goto(env.base_url, wait_until="domcontentloaded")
                        await page.click("#vault-btn")
                        await page.wait_for_selector("#vlt-corrupt-card")
                        assert await page.locator("#vlt-setup-pw").count() == 0
                    assert link.is_symlink() and os.readlink(link) == str(missing)

        # Part 2: 503 reset_unverified — close BEFORE Retry Check AND close AFTER warning visible (EN + EN->VI).
        d503 = tmp_path / "reset_503_reopen"
        d503.mkdir()
        with LiveVaultServer(d503, encrypted_pw=None) as env:
            Path(env.totp_path).unlink(missing_ok=True)
            Path(env.vc.marker_path).unlink(missing_ok=True)
            Path(env.secrets_path).write_bytes(b"{")
            reset_posts = []
            async with await browser.new_context() as ctx:
                page = await ctx.new_page()
                page.on("response", env.track_response)
                page.on(
                    "request",
                    lambda r: (
                        reset_posts.append(r.url)
                        if r.method == "POST" and r.url.endswith("/api/v1/vault/reset")
                        else None
                    ),
                )
                await _pause_poll_clock(page)
                await page.goto(env.base_url, wait_until="domcontentloaded")
                await page.click("#vault-btn")
                await page.click("#vlt-corrupt-reset-btn")
                await page.fill("#vr-reset-confirm", "RESET")
                await page.route(
                    "**/api/v1/vault/status", lambda route: route.abort("failed"), times=1
                )
                with monkeypatch.context() as mp:
                    mp.setattr(c, "_rename_claim_file", interrupt)
                    async with page.expect_response("**/api/v1/vault/reset") as r_info:
                        await page.click("#vr-reset-btn")
                    assert (await r_info.value).status == 503

                # Timing A: close while Retry Check is pending -> reopen -> Retry Check completes.
                await page.wait_for_selector("#vlt-recovery-recheck")
                await page.click("#vlt-back-btn")
                await page.wait_for_selector("#vault-overlay", state="hidden")
                await page.click("#vault-btn")
                await page.wait_for_selector("#vlt-recovery-recheck")
                await page.click("#vlt-recovery-recheck")
                await page.wait_for_selector("#vlt-setup-pw")
                msg_en_1 = await page.locator(".vault-gate-card .msg").first.inner_text()
                assert "Reset could not be verified" in msg_en_1
                assert "reset_unverified" not in msg_en_1

                # Timing B: close AFTER warning is visible -> reopen in EN.
                await page.click("#vlt-back-btn")
                await page.wait_for_selector("#vault-overlay", state="hidden")
                await page.click("#vault-btn")
                await page.wait_for_selector("#vlt-setup-pw")
                msg_en_2 = await page.locator(".vault-gate-card .msg").first.inner_text()
                assert "Reset could not be verified" in msg_en_2
                assert "ready for setup" not in msg_en_2
                assert "reset_unverified" not in msg_en_2

                # Close -> switch EN -> VI -> reopen in VI.
                await page.click("#vlt-back-btn")
                await page.wait_for_selector("#vault-overlay", state="hidden")
                await page.click("#prefs-btn")
                await page.click("#lang-select-btn")
                await page.click('[data-lang="vi"]')
                await page.click("#vault-btn")
                await page.wait_for_selector("#vlt-setup-pw")
                msg_vi = await page.locator(".vault-gate-card .msg").first.inner_text()
                assert "Chưa xác nhận được việc đặt lại Kho" in msg_vi
                assert "reset_unverified" not in msg_vi
                assert len(reset_posts) == 1

                # Damage archive -> Setup 409; repair -> Setup 200 clears pending & warning.
                (arch,) = d503.glob("vault-archived-*")
                saved_s = (arch / "secrets_vault.json").read_bytes()
                (arch / "secrets_vault.json").write_bytes(b"")
                await page.fill("#vlt-setup-pw", "NewMaster!42")
                await page.fill("#vlt-setup-conf", "NewMaster!42")
                async with page.expect_response("**/api/v1/vault/setup") as bad_s:
                    await page.click("#vlt-setup-submit")
                assert (await bad_s.value).status == 409
                (arch / "secrets_vault.json").write_bytes(saved_s)
                async with page.expect_response("**/api/v1/vault/setup") as good_s:
                    await page.click("#vlt-setup-submit")
                assert (await good_s.value).status == 200
                await page.wait_for_selector("#vlt-rail")
                assert not (d503 / c.RESET_PENDING_NAME).exists()

        # Part 3: 409 reset_unverified — close AFTER warning visible (EN + EN->VI), no replay.
        d409 = tmp_path / "reset_409_reopen"
        d409.mkdir()

        def interrupt_and_damage(src, dst):
            claim(src, dst)
            (arch,) = d409.glob("vault-archived-*")
            (arch / "secrets_vault.json").write_bytes(b"")

        with LiveVaultServer(d409, encrypted_pw=None) as env:
            Path(env.totp_path).unlink(missing_ok=True)
            Path(env.vc.marker_path).unlink(missing_ok=True)
            Path(env.secrets_path).write_bytes(b"{")
            reset_posts_409 = []
            async with await browser.new_context() as ctx:
                page = await ctx.new_page()
                page.on("response", env.track_response)
                page.on(
                    "request",
                    lambda r: (
                        reset_posts_409.append(r.url)
                        if r.method == "POST" and r.url.endswith("/api/v1/vault/reset")
                        else None
                    ),
                )
                await _pause_poll_clock(page)
                await page.goto(env.base_url, wait_until="domcontentloaded")
                await page.click("#vault-btn")
                await page.click("#vlt-corrupt-reset-btn")
                await page.fill("#vr-reset-confirm", "RESET")
                with monkeypatch.context() as mp:
                    mp.setattr(c, "_rename_claim_file", interrupt_and_damage)
                    async with page.expect_response("**/api/v1/vault/reset") as r_info:
                        await page.click("#vr-reset-btn")
                    assert (await r_info.value).status == 409
                await page.wait_for_selector("#vlt-setup-pw")
                assert "Reset could not be verified" in (
                    await page.locator(".vault-gate-card .msg").first.inner_text()
                )
                await page.click("#vlt-back-btn")
                await page.wait_for_selector("#vault-overlay", state="hidden")
                await page.click("#vault-btn")
                await page.wait_for_selector("#vlt-setup-pw")
                assert "Reset could not be verified" in (
                    await page.locator(".vault-gate-card .msg").first.inner_text()
                )
                await page.click("#vlt-back-btn")
                await page.wait_for_selector("#vault-overlay", state="hidden")
                await page.click("#prefs-btn")
                await page.click("#lang-select-btn")
                await page.click('[data-lang="vi"]')
                await page.click("#vault-btn")
                await page.wait_for_selector("#vlt-setup-pw")
                msg_vi_409 = await page.locator(".vault-gate-card .msg").first.inner_text()
                assert "Chưa xác nhận được việc đặt lại Kho" in msg_vi_409
                assert "reset_unverified" not in msg_vi_409
                assert len(reset_posts_409) == 1

    loop.run_until_complete(run())


def test_live_standalone_2fa_and_setup_reset_unverified_sync(tmp_path, monkeypatch, live_browser):
    from src.services.vault import coordinator as c

    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser
    claim = c._rename_claim_file

    def interrupt(src, dst):
        claim(src, dst)
        raise OSError("stop after last claim")

    async def _trigger_reset(page, d_dir, kind, reset_posts):
        if kind == "503":
            await page.route("**/api/v1/vault/status", lambda route: route.abort("failed"), times=1)
            with monkeypatch.context() as mp:
                mp.setattr(c, "_rename_claim_file", interrupt)
                async with page.expect_response("**/api/v1/vault/reset") as r_info:
                    await page.click("#vr-reset-btn")
                assert (await r_info.value).status == 503
            await page.wait_for_selector("#vlt-recovery-recheck")
            await page.click("#vlt-recovery-recheck")
        else:

            def interrupt_and_damage(src, dst):
                claim(src, dst)
                (arch,) = d_dir.glob("vault-archived-*")
                (arch / "secrets_vault.json").write_bytes(b"")

            with monkeypatch.context() as mp:
                mp.setattr(c, "_rename_claim_file", interrupt_and_damage)
                async with page.expect_response("**/api/v1/vault/reset") as r_info:
                    await page.click("#vr-reset-btn")
                assert (await r_info.value).status == 409
        await page.wait_for_selector("#vlt-setup-pw")
        msg = await page.locator(".vault-gate-card .msg").first.inner_text()
        assert "Reset could not be verified" in msg
        assert len(reset_posts) == 1

    async def run():
        # Part 1 (#1): 4 flows — {503, 409} x {Add 201, First Password 200} clear Setup warning immediately on Escape & reopen.
        for reset_kind in ("503", "409"):
            for action in ("add", "password"):
                d = tmp_path / f"p1_{reset_kind}_{action}"
                d.mkdir()
                with LiveVaultServer(d, encrypted_pw=None) as env:
                    Path(env.totp_path).unlink(missing_ok=True)
                    Path(env.vc.marker_path).unlink(missing_ok=True)
                    Path(env.secrets_path).write_bytes(b"{")
                    reset_posts = []
                    async with await browser.new_context() as ctx:
                        page = await ctx.new_page()
                        page.on("response", env.track_response)
                        page.on(
                            "request",
                            lambda r, rp=reset_posts: (
                                rp.append(r.url)
                                if r.method == "POST" and r.url.endswith("/api/v1/vault/reset")
                                else None
                            ),
                        )
                        await _pause_poll_clock(page)
                        await page.goto(env.base_url, wait_until="domcontentloaded")
                        await page.click("#vault-btn")
                        await page.click("#vlt-corrupt-reset-btn")
                        await page.fill("#vr-reset-confirm", "RESET")
                        await _trigger_reset(page, d, reset_kind, reset_posts)
                        if reset_kind == "409":
                            (arch,) = d.glob("vault-archived-*")
                            (arch / "secrets_vault.json").write_bytes(b"{")

                        await page.click("#vlt-open-2fa-btn")
                        if action == "add":
                            await page.get_by_role("button", name="Add / Import").click()
                            await page.fill("#tv-issuer", "Acme")
                            await page.fill("#tv-account", "u@example.com")
                            await page.fill("#tv-secret", "JBSWY3DPEHPK3PXP")
                            async with page.expect_response("**/api/v1/totp/entries") as w_info:
                                await page.get_by_role("button", name="Save Entry").click()
                            assert (await w_info.value).status == 201
                            await page.wait_for_function(
                                "() => document.body.innerText.includes('Acme')"
                            )
                        else:
                            await page.get_by_role("button", name="Security & Backup").click()
                            await page.fill("#tv-pw-new", "FirstPw!99")
                            await page.fill("#tv-pw-conf", "FirstPw!99")
                            async with page.expect_response("**/api/v1/totp/password") as w_info:
                                await page.click("#tv-pw-save-btn")
                            assert (await w_info.value).status == 200
                            await page.wait_for_selector("#vlt-setup-cur-totp", state="attached")

                        # Wait briefly for deduplicated Setup refresh promise to finish before Escape.
                        await page.wait_for_function(
                            "() => { const m = document.querySelector('.vault-gate-card .msg'); return m && (m.style.display === 'none' || !m.textContent.trim()); }"
                        )
                        await page.keyboard.press("Escape")
                        await page.wait_for_selector("#vlt-setup-pw")
                        msg_el = page.locator(".vault-gate-card .msg").first
                        assert not await msg_el.is_visible()
                        assert not (d / c.RESET_PENDING_NAME).exists()
                        if action == "password":
                            assert await page.locator("#vlt-setup-cur-totp").is_visible()

                        # Back -> Vault stays clean, still only 1 Reset POST.
                        await page.click("#vlt-back-btn")
                        await page.wait_for_selector("#vault-overlay", state="hidden")
                        await page.click("#vault-btn")
                        await page.wait_for_selector("#vlt-setup-pw")
                        assert not await page.locator(".vault-gate-card .msg").first.is_visible()
                        assert len(reset_posts) == 1

        # Part 2 (#2): Fresh page reload with damaged pending archive -> standalone 409 forwards warning to Setup immediately & on EN/VI reopen.
        for action in ("add", "password"):
            d = tmp_path / f"p2_{action}"
            d.mkdir()
            with LiveVaultServer(d, encrypted_pw=None) as env:
                Path(env.totp_path).unlink(missing_ok=True)
                Path(env.vc.marker_path).unlink(missing_ok=True)
                Path(env.secrets_path).write_bytes(b"{")
                with monkeypatch.context() as mp:
                    mp.setattr(c, "_rename_claim_file", interrupt)
                    with pytest.raises(OSError, match="stop after last claim"):
                        env.vc.reset_archive("RESET")
                (arch,) = d.glob("vault-archived-*")
                (arch / "secrets_vault.json").write_bytes(b"")
                reset_posts = []
                async with await browser.new_context() as ctx:
                    page = await ctx.new_page()
                    page.on("response", env.track_response)
                    page.on(
                        "request",
                        lambda r, rp=reset_posts: (
                            rp.append(r.url)
                            if r.method == "POST" and r.url.endswith("/api/v1/vault/reset")
                            else None
                        ),
                    )
                    await _pause_poll_clock(page)
                    await page.goto(env.base_url, wait_until="domcontentloaded")
                    await page.reload(wait_until="domcontentloaded")
                    await page.click("#vault-btn")
                    await page.wait_for_selector("#vlt-setup-pw")
                    assert not await page.locator(".vault-gate-card .msg").first.is_visible()

                    await page.click("#vlt-open-2fa-btn")
                    if action == "add":
                        await page.get_by_role("button", name="Add / Import").click()
                        await page.fill("#tv-issuer", "Acme")
                        await page.fill("#tv-account", "u@example.com")
                        await page.fill("#tv-secret", "JBSWY3DPEHPK3PXP")
                        async with page.expect_response("**/api/v1/totp/entries") as r_info:
                            await page.get_by_role("button", name="Save Entry").click()
                    else:
                        await page.get_by_role("button", name="Security & Backup").click()
                        await page.fill("#tv-pw-new", "FirstPw!99")
                        await page.fill("#tv-pw-conf", "FirstPw!99")
                        async with page.expect_response("**/api/v1/totp/password") as r_info:
                            await page.click("#tv-pw-save-btn")
                    r = await r_info.value
                    assert r.status == 409
                    assert r.headers.get("x-vault-reason") == "reset_unverified"
                    await page.wait_for_function(
                        "() => document.querySelector('.modal .msg')?.textContent?.includes('Reset could not be verified')"
                    )
                    await page.keyboard.press("Escape")
                    await page.wait_for_selector("#vlt-setup-pw")
                    msg_imm = await page.locator(".vault-gate-card .msg").first.inner_text()
                    assert "Reset could not be verified" in msg_imm
                    assert "reset_unverified" not in msg_imm
                    assert (d / c.RESET_PENDING_NAME).exists()

                    # Back -> Vault (EN)
                    await page.click("#vlt-back-btn")
                    await page.wait_for_selector("#vault-overlay", state="hidden")
                    await page.click("#vault-btn")
                    await page.wait_for_selector("#vlt-setup-pw")
                    msg_en = await page.locator(".vault-gate-card .msg").first.inner_text()
                    assert "Reset could not be verified" in msg_en
                    assert "reset_unverified" not in msg_en

                    # Back -> switch EN -> VI -> Vault (VI)
                    await page.click("#vlt-back-btn")
                    await page.wait_for_selector("#vault-overlay", state="hidden")
                    await page.click("#prefs-btn")
                    await page.click("#lang-select-btn")
                    await page.click('[data-lang="vi"]')
                    await page.click("#vault-btn")
                    await page.wait_for_selector("#vlt-setup-pw")
                    msg_vi = await page.locator(".vault-gate-card .msg").first.inner_text()
                    assert "Chưa xác nhận được việc đặt lại Kho" in msg_vi
                    assert "reset_unverified" not in msg_vi
                    assert len(reset_posts) == 0

    loop.run_until_complete(run())


@pytest.mark.parametrize(
    "case",
    [
        "closed",
        "overlap",
        "sync0_overlap",
        "old_status",
        "drop",
        "retry",
        "validation",
        "orphan_retry",
        "reopen_save",
        "reopen_reject",
        "empty_sync",
        "empty_sync_drop_back",
        "empty_backup",
        "empty_backup_escape",
        "empty_after_409",
        "cross_sync",
        "cross_text",
    ],
)
def test_live_reset_repair_order(tmp_path, monkeypatch, live_browser, case):
    """Hold real loopback replies, not the request, so the server can finish a later write."""
    from src.services.vault import coordinator as c

    _forbid_real_pm(monkeypatch)
    loop, browser = live_browser
    claim = c._rename_claim_file

    def interrupt(src, dst):
        claim(src, dst)
        raise OSError("stop after last claim")

    async def run(page, env):
        page.set_default_timeout(6000)
        page.on("response", env.track_response)
        writes = []
        status_url = "**/api/v1/vault/status"
        entries_url = "**/api/v1/totp/entries"
        page.on(
            "request", lambda r: writes.append(r.url.split("/")[-1]) if r.method == "POST" else None
        )
        if case == "validation":
            # Even a slow runner must submit validation before the 500 ms retry.
            await _pause_poll_clock(page)
        await _goto_app(page, env.base_url)
        await page.click("#vault-btn")
        await page.click("#vlt-corrupt-reset-btn")
        await page.fill("#vr-reset-confirm", "RESET")
        with monkeypatch.context() as mp:
            mp.setattr(c, "_rename_claim_file", interrupt)
            async with page.expect_response("**/api/v1/vault/reset") as reset:
                await page.click("#vr-reset-btn")
            assert (await reset.value).status == 503
        draft = page.locator("#vlt-setup-pw")
        msg = page.locator("#vlt-setup-form .msg").first
        warning = "Reset could not be verified"
        assert warning in await msg.inner_text()
        pending = tmp_path / c.RESET_PENDING_NAME
        assert pending.exists()
        (archive,) = tmp_path.glob("vault-archived-*")
        damaged = archive / "secrets_vault.json"
        cold = case in (
            "closed",
            "overlap",
            "sync0_overlap",
            "old_status",
            "cross_sync",
            "cross_text",
        )
        if cold:
            damaged.write_bytes(b"")
            # The empty, interrupted store has no #vault-count text to wait for.
            await page.reload(wait_until="domcontentloaded")
            await page.click("#vault-btn")
            await draft.wait_for()
            assert not await msg.is_visible()
        await draft.fill("abc")
        await page.click("#vlt-open-2fa-btn")

        held = asyncio.Event()
        release = asyncio.Event()

        async def hold_first(route):
            if held.is_set() or (case != "old_status" and route.request.method != "POST"):
                return await route.continue_()
            reply = await route.fetch()
            held.set()
            await asyncio.wait_for(release.wait(), timeout=12)
            await route.fulfill(response=reply)

        async def submit_add():
            await page.get_by_role("button", name="Add / Import").click()
            await page.fill("#tv-issuer", "Acme")
            await page.fill("#tv-account", "u@example.com")
            await page.fill("#tv-secret", "JBSWY3DPEHPK3PXP")
            save = await page.get_by_role("button", name="Save Entry").element_handle()
            await save.click()
            return save

        outgoing = _RouteGate()

        async def hold_outgoing(route):
            if route.request.method == "POST" and not outgoing.started.is_set():
                outgoing.started.set()
                await outgoing.wait_release()
            await route.continue_()

        sync_url = "**/api/v1/totp/import-profiles"
        try:
            if case.startswith("reopen_"):
                if case == "reopen_reject":
                    damaged.write_bytes(b"")
                await page.route(entries_url, hold_outgoing)
                original = await submit_add()
                await outgoing.wait_started("Add")
                await page.keyboard.press("Escape")
                await page.click("#vlt-open-2fa-btn")
                await page.get_by_role("button", name="Add / Import").click()
                second = page.get_by_role("button", name="Save Entry")
                assert await second.is_disabled()
                await second.evaluate("btn => btn.form.requestSubmit()")
                async with page.expect_response(
                    lambda r: r.request.method == "POST" and r.url.endswith("/totp/entries")
                ) as added:
                    outgoing.release.set()
                assert (await added.value).status == (409 if case == "reopen_reject" else 201)
                await page.wait_for_function("btn => !btn.disabled", arg=original)
                assert await second.is_enabled()
                assert writes == ["reset", "entries"]
                if case == "reopen_reject":
                    assert pending.exists() and warning in await msg.inner_text()
                    return
                await page.get_by_role("button", name="Codes").click()
                await page.get_by_text("Acme", exact=False).first.wait_for()
                assert len(env.tv.list_entries()) == 1
            elif case == "empty_sync_drop_back":
                reads = []

                async def drop_two_reads(route):
                    reads.append(route.request.url)
                    if len(reads) <= 2:
                        await route.abort("failed")
                    else:
                        await route.continue_()

                await page.route(status_url, drop_two_reads)
                async with page.expect_response(sync_url) as repair:
                    await page.locator(".totp-toolbar button").first.click()
                assert (await repair.value).status == 200
                assert (await (await repair.value).json())["imported"] == 0
                assert not pending.exists()
                await page.keyboard.press("Escape")
                await page.locator("#vlt-setup-retry-check-btn").wait_for()
                assert len(reads) == 2
                await page.click("#vlt-back-btn")
                await page.click("#vault-btn")
                await draft.wait_for()
                assert len(reads) >= 3
                assert env.vc.get_vault_status(None)["setup_state"] == "fresh"
                assert env.vc.get_vault_status(None)["reset_pending"] is False
                assert not await msg.is_visible()
                assert writes == ["reset", "import-profiles"]
                return
            elif case.startswith("empty_"):
                if case == "empty_after_409":
                    damaged.write_bytes(b"")
                    async with page.expect_response(sync_url) as failed:
                        await page.locator(".totp-toolbar button").first.click()
                    assert (await failed.value).status == 409
                    await page.locator(".modal .msg").filter(has_text=warning).first.wait_for()
                    assert pending.exists() and warning in await msg.inner_text()
                    damaged.write_bytes(b"{")
                async with page.expect_response(status_url) as read:
                    if case.startswith("empty_backup"):
                        backup = env.tv.export_encrypted_backup("BackupTest!99")
                        assert backup["entry_count"] == 0
                        await page.get_by_role("button", name="Security & Backup").click()
                        await page.fill("#tv-bk-pw", "BackupTest!99")
                        backup_url = "**/api/v1/totp/backup/import"
                        if case == "empty_backup_escape":
                            await page.route(backup_url, hold_outgoing)
                        async with page.expect_response(backup_url) as repair:
                            await page.locator("#modal-root input[type=file]").set_input_files(
                                {
                                    "name": "empty.json",
                                    "mimeType": "application/json",
                                    "buffer": json.dumps(backup).encode(),
                                }
                            )
                            if case == "empty_backup_escape":
                                await outgoing.wait_started("empty backup import")
                                await page.keyboard.press("Escape")
                                await page.click("#vlt-open-2fa-btn")
                                await page.locator(".totp-toolbar button").first.wait_for()
                                outgoing.release.set()
                    else:
                        async with page.expect_response(sync_url) as repair:
                            await page.locator(".totp-toolbar button").first.click()
                assert (await (await repair.value).json())["imported"] == 0
                assert (await (await read.value).json())["setup_state"] == "fresh"
                await page.wait_for_selector("#vlt-setup-submit:enabled")
                assert not pending.exists()
                assert not await msg.is_visible()
            elif case == "old_status":
                await page.get_by_role("button", name="Security & Backup").click()
                await page.fill("#tv-pw-new", "FirstPw!99")
                await page.fill("#tv-pw-conf", "FirstPw!99")
                await page.route(status_url, hold_first)
                async with page.expect_response("**/api/v1/totp/password") as password:
                    await page.click("#tv-pw-save-btn")
                assert (await password.value).status == 409
                await asyncio.wait_for(held.wait(), timeout=5)
                await page.locator(".modal .msg").filter(has_text=warning).first.wait_for()
                assert warning in await msg.inner_text()
                damaged.write_bytes(b"{")
                async with (
                    page.expect_response(status_url) as new,
                    page.expect_response(entries_url) as added,
                ):
                    await submit_add()
                assert (await added.value).status == 201
                assert (await (await new.value).json())["setup_state"] == "state_a"
                await msg.wait_for(state="hidden")
                async with page.expect_response(status_url) as old:
                    release.set()
                assert (await (await old.value).json())["setup_state"] == "fresh"
                assert writes == ["reset", "password", "entries"]
            elif cold:
                cross = case.startswith("cross_")
                if cross:
                    target = sync_url if case == "cross_sync" else "**/api/v1/totp/import"
                    await page.route(target, hold_outgoing)
                    if case == "cross_sync":
                        await page.locator(".totp-toolbar button").first.click()
                    else:
                        await page.get_by_role("button", name="Add / Import").click()
                        await page.fill("#tv-import", "Acme|user@example.com|JBSWY3DPEHPK3PXP")
                        await page.get_by_role("button", name="Import Text / URIs").click()
                    await outgoing.wait_started("repair")
                    await page.keyboard.press("Escape")
                    await page.click("#vlt-open-2fa-btn")
                await page.route(entries_url, hold_first)
                save = await submit_add()
                await asyncio.wait_for(held.wait(), timeout=5)
                assert await save.is_disabled()
                await save.evaluate("btn => btn.form.requestSubmit()")
                if case == "closed":
                    await page.keyboard.press("Escape")
                    await page.click("#vlt-back-btn")
                    await page.click("#vault-btn")
                    await draft.wait_for()
                elif cross:
                    damaged.write_bytes(b"{")
                    async with (
                        page.expect_response(target) as repaired,
                        page.expect_response("**/api/v1/profiles?panel=true") as refreshed,
                    ):
                        outgoing.release.set()
                    assert (await (await repaired.value).json())["imported"] == int(
                        case == "cross_text"
                    )
                    assert not pending.exists()
                    assert (await refreshed.value).status == 200
                    await page.wait_for_function(
                        "() => vaultSetupGateHook.totpWrites.repairVersion > 0"
                    )
                elif case == "sync0_overlap":
                    damaged.write_bytes(b"{")
                    await page.get_by_role("button", name="Codes").click()
                    async with page.expect_response("**/api/v1/totp/import-profiles") as synced:
                        await page.locator(".totp-toolbar button").first.click()
                    sync_res = await synced.value
                    assert sync_res.status == 200
                    assert (await sync_res.json())["imported"] == 0
                    assert not pending.exists()
                else:
                    damaged.write_bytes(b"{")
                    await page.fill("#tv-import", "Acme|user@example.com|JBSWY3DPEHPK3PXP")
                    async with page.expect_response("**/api/v1/totp/import") as imported:
                        await page.get_by_role("button", name="Import Text / URIs").click()
                    assert (await (await imported.value).json())["imported"] == 1
                    await page.get_by_text("Acme", exact=False).first.wait_for()
                async with page.expect_response(
                    lambda r: r.request.method == "POST" and r.url.endswith("/api/v1/totp/entries")
                ) as late:
                    release.set()
                reply = await late.value
                assert reply.status == 409
                assert reply.headers["x-vault-reason"] == "reset_unverified"
                # Even detached, this button is re-enabled only in the submit handler's finally.
                await page.wait_for_function("btn => !btn.disabled", arg=save)
                assert writes.count("entries") == 1
                if case == "closed":
                    assert pending.exists()
                    assert not await msg.is_visible()
                    assert writes == ["reset", "entries"]
                    return
                if case == "sync0_overlap" or cross:
                    if cross:
                        assert writes == ["reset", target.split("/")[-1], "entries"]
                    else:
                        assert writes == ["reset", "entries", "import-profiles"]
                    assert warning not in await page.locator(".modal .msg").first.text_content()
                    await page.keyboard.press("Escape")
                    await page.wait_for_selector("#vlt-setup-submit:enabled")
                    assert not pending.exists()
                    assert not await msg.is_visible()
                    assert await draft.input_value() == "abc"
                    await page.click("#vlt-back-btn")
                    await page.click("#vault-btn")
                    await draft.wait_for()
                    assert not await msg.is_visible()
                    assert writes.count("reset") == 1
                    return
                assert writes == ["reset", "entries", "import"]
                assert warning not in await page.locator(".modal .msg").first.text_content()
            else:
                reads = []

                async def drop_reads(route):
                    reads.append(route.request.url)
                    if len(reads) <= (2 if case in ("retry", "orphan_retry") else 1):
                        await route.abort("failed")
                    else:
                        await route.continue_()

                await page.route(status_url, drop_reads)
                async with page.expect_response(entries_url) as added:
                    save = await submit_add()
                assert (await added.value).status == 201
                await page.wait_for_function("btn => !btn.disabled", arg=save)
                await page.keyboard.press("Escape")
                retry = page.locator("#vlt-setup-retry-check-btn")
                if case == "retry":
                    await retry.wait_for()
                    assert len(reads) == 2
                    assert warning in await msg.inner_text()
                    await retry.click()
                elif case == "orphan_retry":
                    await retry.wait_for()
                    assert len(reads) == 2
                    assert warning in await msg.inner_text()
                    await page.route("**/api/v1/totp/password", lambda route: route.abort("failed"))
                    await page.click("#vlt-open-2fa-btn")
                    await page.get_by_role("button", name="Security & Backup").click()
                    await page.fill("#tv-pw-new", "FirstPw!99")
                    await page.fill("#tv-pw-conf", "FirstPw!99")
                    async with page.expect_response(status_url) as st3:
                        await page.click("#tv-pw-save-btn")
                    assert (await (await st3.value).json())["setup_state"] == "state_a"
                    await page.keyboard.press("Escape")
                    await msg.wait_for(state="hidden")
                    await retry.wait_for(state="hidden")
                    assert await draft.input_value() == "abc"
                    assert not pending.exists()
                    assert len(reads) == 3
                    await page.wait_for_selector("#vlt-setup-submit:enabled")
                    await page.click("#vlt-setup-submit")
                    await page.locator("#vlt-setup-cancel-op-btn").wait_for()
                    assert (
                        "Checking" in await msg.inner_text() or "Waiting" in await msg.inner_text()
                    )
                    assert writes == ["reset", "entries", "password"]
                elif case == "validation":
                    await page.click("#vlt-setup-submit")
                    await page.clock.fast_forward(1000)
                    assert len(reads) == 1
                    assert "at least 8 characters" in await msg.inner_text()
                    assert not await retry.is_visible()
                if case not in ("validation", "orphan_retry"):
                    await msg.wait_for(state="hidden")
                    assert len(reads) == (3 if case == "retry" else 2)
                if case != "orphan_retry":
                    assert writes == ["reset", "entries"]
        finally:
            outgoing.close()
            release.set()

        if cold or case.startswith(("empty_", "reopen_")):
            await page.keyboard.press("Escape")
        await page.wait_for_selector("#vlt-setup-submit:enabled")
        assert not pending.exists()
        expected_state = "fresh" if case.startswith("empty_") else "state_a"
        assert env.vc.get_vault_status(None)["setup_state"] == expected_state
        assert await draft.input_value() == "abc"
        if case == "validation":
            assert "at least 8 characters" in await msg.inner_text()
        elif case == "orphan_retry":
            assert await page.locator("#vlt-setup-cancel-op-btn").is_visible()
        else:
            assert not await msg.is_visible()
        await page.click("#vlt-back-btn")
        await page.click("#vault-btn")
        await draft.wait_for()
        if case == "orphan_retry":
            await page.locator("#vlt-setup-cancel-op-btn").wait_for()
            reopen_msg = await msg.inner_text()
            assert "Waiting" in reopen_msg
            assert warning not in reopen_msg
        else:
            assert not await msg.is_visible()
        assert writes.count("reset") == 1

    async def scenario():
        with LiveVaultServer(tmp_path, encrypted_pw=None) as env:
            Path(env.totp_path).unlink()
            Path(env.secrets_path).write_bytes(b"{")
            async with await browser.new_context() as ctx:
                await run(await ctx.new_page(), env)

    loop.run_until_complete(scenario())
