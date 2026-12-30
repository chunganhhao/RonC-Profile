"""Live headless Chromium E2E test for V1-Pro VPN Tunnels UI."""

from __future__ import annotations

import base64
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from src.api.app import create_app
from src.core import config as app_config
from src.core.container import Container
from tests.test_vault_live_e2e import _find_chromium_binary

_PRIV_KEY = base64.b64encode(b"\x11" * 32).decode("ascii")
_PUB_KEY = base64.b64encode(b"\x22" * 32).decode("ascii")
_SAMPLE_CONF = (
    f"[Interface]\nPrivateKey = {_PRIV_KEY}\nAddress = 10.2.0.2/32\n\n"
    f"[Peer]\nPublicKey = {_PUB_KEY}\nEndpoint = e2e-vpn.example.com:51820\n"
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_vpn_tunnels_live_chromium_e2e(tmp_path: Path, monkeypatch):
    pw_mod = pytest.importorskip("playwright.sync_api")
    chromium_bin = _find_chromium_binary()
    if chromium_bin is None:
        pytest.skip("No Playwright Chromium binary found locally")

    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "TUNNEL_HOME", str(tmp_path / "tunnels"))
    monkeypatch.setattr(app_config, "PROXY_POOL_FILE", str(tmp_path / "proxies.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_FILE", str(tmp_path / "extensions.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_DIR", str(tmp_path / "extensions_data"))
    monkeypatch.setattr(app_config, "WARMING_FILE", str(tmp_path / "warming.json"))
    monkeypatch.setattr(app_config, "TOTP_VAULT_FILE", str(tmp_path / "totp_vault.json"))
    monkeypatch.setattr(app_config, "SECRETS_VAULT_FILE", str(tmp_path / "secrets_vault.json"))
    monkeypatch.setattr(app_config, "API_TOKEN", "")

    import src.services.browser.cores as cores_mod
    import src.services.profile.manager as pm_mod

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(cores_mod, "inventory", lambda: {"cores": []})

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    app = create_app(Container(), self_url=base_url)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "Test API server did not start"

    errors: list[str] = []
    expect_400 = False
    expect_abort = False
    try:
        with pw_mod.sync_playwright() as p:
            browser = p.chromium.launch(headless=True, executable_path=chromium_bin)
            context = browser.new_context()
            page = context.new_page()
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.on(
                "console",
                lambda m: (
                    errors.append(f"console.{m.type}: {m.text}")
                    if m.type == "error"
                    and not (expect_400 and "status of 400" in m.text)
                    and not (expect_abort and "ERR_FAILED" in m.text)
                    else None
                ),
            )

            page.goto(base_url, wait_until="domcontentloaded")
            page.locator("#tunnels-btn").wait_for(state="visible", timeout=10000)

            # 1. Open VPN Tunnels modal and import a valid WireGuard .conf
            page.locator("#tunnels-btn").click()
            page.locator("#warp-card").wait_for(state="visible", timeout=5000)
            page.locator("#wg-card").wait_for(state="visible", timeout=5000)

            # Invalid config shows error cleanly (expected HTTP 400 console log)
            expect_400 = True
            page.locator("#wg-name").fill("BadHook")
            page.locator("#wg-conf").fill(_SAMPLE_CONF + "\nPostUp = id\n")
            page.locator("#wg-save-btn").click()
            page.locator("#tunnels-msg.err").wait_for(state="visible", timeout=5000)
            assert "Shell hooks" in page.locator("#tunnels-msg").inner_text()
            expect_400 = False

            # Valid config saves & hides private key
            page.locator("#wg-name").fill("Proton-E2E")
            page.locator("#wg-conf").fill(_SAMPLE_CONF)
            page.locator("#wg-save-btn").click()
            page.locator("#wg-list .pool-row").wait_for(state="visible", timeout=5000)
            row_text = page.locator("#wg-list").inner_text()
            assert "Proton-E2E" in row_text
            assert "e2e-vpn.example.com:51820" in row_text
            assert _PRIV_KEY not in page.content()

            # Close modal with Escape
            page.keyboard.press("Escape")
            page.locator("#warp-card").wait_for(state="hidden", timeout=5000)

            # 2. Create a profile bound to the WireGuard tunnel via New Profile modal
            page.locator("#new-btn").click()
            page.locator("#f-name").fill("e2e-vpn-profile")
            page.locator("#f-net-mode-vpn").click()
            page.locator("#f-tunnel-id").wait_for(state="visible", timeout=5000)
            page.wait_for_function(
                "() => [...document.querySelectorAll('#f-tunnel-id option')].some(o => o.textContent.includes('Proton-E2E'))"
            )
            value = page.evaluate(
                "() => [...document.querySelectorAll('#f-tunnel-id option')].find(o => o.textContent.includes('Proton-E2E')).value"
            )
            page.locator("#f-tunnel-id").select_option(value)
            page.locator(".modal-foot .btn-act").click()

            # 3. Verify VPN badge appears and survives reload
            badge = page.locator("[data-row-profile='e2e-vpn-profile'] .vpn-badge")
            badge.wait_for(state="visible", timeout=5000)
            assert "Proton-E2E" in badge.inner_text()

            page.reload(wait_until="domcontentloaded")
            badge2 = page.locator("[data-row-profile='e2e-vpn-profile'] .vpn-badge")
            badge2.wait_for(state="visible", timeout=10000)
            page.wait_for_function(
                "() => document.querySelector(\"[data-row-profile='e2e-vpn-profile'] .vpn-badge\")?.textContent.includes('Proton-E2E')"
            )

            # 4. #1 P1: VPN mode with empty placeholder must refuse submit (not save Direct).
            page.locator("#new-btn").click()
            page.locator("#f-name").fill("empty-vpn-guard")
            page.locator("#f-net-mode-vpn").click()
            page.locator("#f-tunnel-id").wait_for(state="visible", timeout=5000)
            page.locator("#f-tunnel-id").select_option("")
            page.locator(".modal-foot .btn-act").click()
            page.locator(".modal .msg.err").wait_for(state="visible", timeout=5000)
            assert page.locator("#f-name").is_visible()
            page.keyboard.press("Escape")

            # 5. #1 P1: Edit A -> Use B while subsequent GET /tunnels fails -> fast Save persists B.
            page.locator("#tunnels-btn").click()
            page.locator("#wg-name").fill("Proton-B")
            page.locator("#wg-conf").fill(
                _SAMPLE_CONF.replace("e2e-vpn.example.com", "b-vpn.example.com")
            )
            page.locator("#wg-save-btn").click()
            page.wait_for_function(
                "() => [...document.querySelectorAll('#wg-list .pool-row')].some(r => r.textContent.includes('Proton-B'))"
            )
            tid_b = page.evaluate(
                "() => [...document.querySelectorAll('#wg-list .pool-row')].find(r => r.textContent.includes('Proton-B')).getAttribute('data-wg-id')"
            )
            page.keyboard.press("Escape")
            page.locator("#wg-card").wait_for(state="hidden", timeout=5000)

            page.locator("[data-row-profile='e2e-vpn-profile'] [data-row-action='edit']").click()
            page.locator("#f-manage-tunnels").wait_for(state="visible", timeout=5000)
            page.locator("#f-manage-tunnels").click()
            page.locator(f".pool-row[data-wg-id='{tid_b}'] .btn-act").wait_for(
                state="visible", timeout=5000
            )
            patched_bodies: list[dict] = []

            def _capture_patch(route):
                if route.request.method == "PATCH":
                    import json as _json

                    patched_bodies.append(_json.loads(route.request.post_data or "{}"))
                route.continue_()

            def _abort_tunnels_get(route):
                if route.request.method == "GET":
                    route.abort()
                else:
                    route.continue_()

            expect_abort = True
            try:
                page.route("**/api/v1/tunnels", _abort_tunnels_get)
                page.route("**/api/v1/profiles/e2e-vpn-profile", _capture_patch)
                page.locator(f".pool-row[data-wg-id='{tid_b}'] .btn-act").click()
                page.locator("#f-tunnel-id").wait_for(state="visible", timeout=5000)
                assert page.locator("#f-tunnel-id").input_value() == tid_b
                page.locator(".modal-foot .btn-act").click()
                page.wait_for_function(
                    "() => document.querySelector(\"[data-row-profile='e2e-vpn-profile'] .vpn-badge\")?.textContent.includes('Proton-B')",
                    timeout=5000,
                )
            finally:
                page.unroute("**/api/v1/tunnels", _abort_tunnels_get)
                page.unroute("**/api/v1/profiles/e2e-vpn-profile", _capture_patch)
                expect_abort = False
            assert patched_bodies and patched_bodies[0].get("tunnel_id") == tid_b
            persisted = page.evaluate(
                "async () => (await fetch('/api/v1/profiles/e2e-vpn-profile')).json()"
            )
            assert persisted["tunnel_id"] == tid_b

            # 6. #18 P3: Vietnamese locale localizes WARP option & Connection mode aria-label.
            page.evaluate("() => { localStorage.setItem('foxprofile.lang', 'vi'); }")
            page.reload(wait_until="domcontentloaded")
            page.locator("#new-btn").wait_for(state="visible", timeout=10000)
            page.locator("#new-btn").click()
            page.locator("#f-net-mode-vpn").wait_for(state="visible", timeout=5000)
            aria_label = page.locator(".net-mode-seg").get_attribute("aria-label")
            assert aria_label == "Chế độ kết nối", aria_label
            page.locator("#f-net-mode-vpn").click()
            page.wait_for_function(
                "() => [...document.querySelectorAll('#f-tunnel-id option')].some(o => o.value === 'warp' && o.textContent.includes('Miễn phí'))"
            )
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        app.state.container.tunnel_manager.shutdown_all()

    assert not errors, f"Browser console/page errors: {errors}"
