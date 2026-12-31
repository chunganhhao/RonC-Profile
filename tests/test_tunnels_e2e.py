"""Live headless Chromium E2E test for V1-Pro VPN Tunnels UI."""

from __future__ import annotations

import base64
import json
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
    expect_409 = False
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
                    and not (expect_409 and "status of 409" in m.text)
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

            # 5b. P2-5: Quick editor on a VPN row MUST route IP check through /profiles/{name}/ip-check (never /proxy/geo-check).
            geo_direct_calls: list[str] = []
            tunnel_ip_calls: list[str] = []

            def _trap_direct_geo(route):
                geo_direct_calls.append(route.request.url)
                route.abort()

            def _mock_tunnel_ip(route):
                import json as _json

                tunnel_ip_calls.append(route.request.url)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=_json.dumps(
                        {
                            "exit_ip": "203.0.113.55",
                            "country": "US",
                            "auto_timezone": "America/New_York",
                            "suggested_locale": "en-US",
                            "timezone": "America/New_York",
                            "timezone_pinned": False,
                            "locale": "en-US",
                            "locale_pinned": False,
                            "sources": [],
                            "warnings": [],
                        }
                    ),
                )

            page.route("**/api/v1/proxy/geo-check", _trap_direct_geo)
            page.route("**/api/v1/profiles/e2e-vpn-profile/ip-check*", _mock_tunnel_ip)
            try:
                page.locator(
                    "[data-row-profile='e2e-vpn-profile'] [data-row-action='field_proxy']"
                ).click()
                page.locator("#field-check-proxy-ip").wait_for(state="visible", timeout=5000)
                modal_text = page.locator(".modal").inner_text()
                assert "Blank = direct" not in modal_text
                assert "Proton-B" in modal_text
                page.locator("#field-check-proxy-ip").click()
                page.wait_for_function(
                    "() => document.querySelector('.modal')?.textContent.includes('203.0.113.55')",
                    timeout=5000,
                )
                assert geo_direct_calls == [], (
                    f"Unexpected direct geo-check calls: {geo_direct_calls}"
                )
                assert len(tunnel_ip_calls) == 1
                assert f"expected_tunnel_id={tid_b}" in tunnel_ip_calls[0], tunnel_ip_calls[0]
                page.locator("#field-tz").fill("America/New_York")
                page.locator(".modal-foot .btn-act").click()
                page.locator(".modal").wait_for(state="hidden", timeout=5000)
            finally:
                page.unroute("**/api/v1/proxy/geo-check", _trap_direct_geo)
                page.unroute("**/api/v1/profiles/e2e-vpn-profile/ip-check*", _mock_tunnel_ip)
            persisted_after_quick = page.evaluate(
                "async () => (await fetch('/api/v1/profiles/e2e-vpn-profile')).json()"
            )
            assert persisted_after_quick["tunnel_id"] == tid_b
            assert persisted_after_quick["timezone"] == "America/New_York"

            # 5c. R2-P1-4: Stale VPN quick editor against live backend returns 409, calls check_geo 0 times, and refreshes row to Direct.
            import src.api.routes.profiles as profiles_route

            stale_geo_calls: list[str | None] = []
            orig_check_geo = profiles_route.check_geo
            profiles_route.check_geo = lambda p, *_a, **_kw: stale_geo_calls.append(p)
            try:
                page.locator(
                    "[data-row-profile='e2e-vpn-profile'] [data-row-action='field_proxy']"
                ).click()
                page.locator("#field-check-proxy-ip").wait_for(state="visible", timeout=5000)
                # Switch profile to Direct behind the open modal.
                patch_status = page.evaluate(
                    """async () => {
                        const r = await fetch('/api/v1/profiles/e2e-vpn-profile', {
                            method: 'PATCH',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ tunnel_id: '', proxy: '' }),
                        });
                        return r.status;
                    }"""
                )
                assert patch_status == 200
                expect_409 = True
                # R5-P2-5: Delay ip-check GET so we can verify Save stays disabled while pending.
                held_routes: list = []

                def _delayed_ip_check(route):
                    held_routes.append(route)

                stale_patches: list[str] = []

                def _trap_stale_patch(route):
                    if route.request.method == "PATCH":
                        stale_patches.append(route.request.post_data or "")
                        route.abort()
                    else:
                        route.continue_()

                page.route("**/api/v1/profiles/e2e-vpn-profile/ip-check*", _delayed_ip_check)
                page.route("**/api/v1/profiles/e2e-vpn-profile", _trap_stale_patch)
                try:
                    page.locator("#field-check-proxy-ip").click()
                    page.wait_for_function(
                        "() => document.querySelector('.modal-foot .btn-act')?.disabled === true",
                        timeout=5000,
                    )
                    assert held_routes, "Expected ip-check GET to be intercepted"
                    page.evaluate(
                        "() => { const f = document.querySelector('form.modal'); if (!f) throw new Error('form.modal not found'); f.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); }"
                    )
                    page.wait_for_timeout(120)
                    assert stale_patches == [], (
                        f"PATCH dispatched while VPN check pending: {stale_patches}"
                    )
                    for r in held_routes:
                        r.continue_()
                    held_routes.clear()
                    page.locator('.modal .msg.err[role="status"]').wait_for(
                        state="visible", timeout=5000
                    )
                    err_text = page.locator('.modal .msg.err[role="status"]').inner_text()
                    assert "route changed" in err_text.lower(), err_text
                    assert stale_geo_calls == [], f"Unexpected check_geo calls: {stale_geo_calls}"
                    # R4-P2-4: Stale modal inputs and Save button must be disabled so old tz/locale cannot overwrite.
                    assert page.locator("#field-tz").is_disabled()
                    assert page.locator("#field-locale").is_disabled()
                    assert page.locator("#field-check-proxy-ip").is_disabled()
                    assert page.locator(".modal-foot .btn-act").is_disabled()
                    page.evaluate(
                        "() => { const f = document.querySelector('form.modal'); if (!f) throw new Error('form.modal not found'); f.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); }"
                    )
                    page.wait_for_timeout(150)
                    assert stale_patches == [], f"Unexpected stale PATCH calls: {stale_patches}"
                finally:
                    for r in held_routes:
                        r.continue_()
                    page.unroute("**/api/v1/profiles/e2e-vpn-profile/ip-check*", _delayed_ip_check)
                    page.unroute("**/api/v1/profiles/e2e-vpn-profile", _trap_stale_patch)
                # Table refreshes to drop the stale VPN badge.
                page.wait_for_function(
                    "() => !document.querySelector(\"[data-row-profile='e2e-vpn-profile'] .vpn-badge\")",
                    timeout=5000,
                )
                page.keyboard.press("Escape")
                page.locator(".modal").wait_for(state="hidden", timeout=5000)

                # 5d. R6-P2-5: Proxy -> WARP stale quick editor sends expected_tunnel_id=null, gets 409, and locks.
                page.evaluate(
                    """async () => {
                        await fetch('/api/v1/profiles/e2e-vpn-profile', {
                            method: 'PATCH',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ proxy: 'http://1.2.3.4:8080', tunnel_id: null }),
                        });
                    }"""
                )
                page.reload(wait_until="domcontentloaded")
                page.locator(
                    "[data-row-profile='e2e-vpn-profile'] [data-row-action='field_proxy']"
                ).click()
                page.locator("#field-value").wait_for(state="visible", timeout=5000)
                assert (
                    page.evaluate(
                        """async () => {
                            const r = await fetch('/api/v1/profiles/e2e-vpn-profile', {
                                method: 'PATCH',
                                headers: { 'Content-Type': 'application/json' },
                                body: JSON.stringify({ tunnel_id: 'warp' }),
                            });
                            return r.status;
                        }"""
                    )
                    == 200
                )
                page.locator("#field-tz").fill("Asia/Tokyo")
                page.locator(".modal-foot .btn-act").click()
                page.locator('.modal .msg.err[role="alert"]').wait_for(
                    state="visible", timeout=5000
                )
                assert (
                    "route changed"
                    in page.locator('.modal .msg.err[role="alert"]').inner_text().lower()
                )
                assert page.locator("#field-value").is_disabled()
                assert page.locator("#field-tz").is_disabled()
                assert page.locator("#field-locale").is_disabled()
                assert page.locator("#field-check-proxy-ip").is_disabled()
                assert page.locator("#field-pick-pool").is_disabled()
                assert page.locator(".modal-foot .btn-act").is_disabled()
                after_warp = page.evaluate(
                    "async () => (await fetch('/api/v1/profiles/e2e-vpn-profile')).json()"
                )
                assert after_warp["tunnel_id"] == "warp"
                assert after_warp["timezone"] != "Asia/Tokyo"
                page.keyboard.press("Escape")
                page.locator(".modal").wait_for(state="hidden", timeout=5000)

                # R9: overlap Save and IP-check. The older successful GET must not
                # unlock the editor after the newest conflict refresh fails.
                page.reload(wait_until="domcontentloaded")
                page.locator(
                    "[data-row-profile='e2e-vpn-profile'] [data-row-action='field_proxy']"
                ).click()
                result = page.evaluate(
                    """async () => {
                        const origApi = api, origRefresh = refresh;
                        const btn = document.querySelector('#field-open-full-editor');
                        const tick = () => new Promise(resolve => setTimeout(resolve, 0));
                        let failSave, finishOld, gets = 0;
                        const conflict = {status: 409, message: "route changed"};
                        try {
                            refresh = async () => {};
                            api = (method, path, ...args) => {
                                if (method === 'PATCH')
                                    return new Promise((_, reject) => { failSave = reject; });
                                if (path.includes('/ip-check')) return Promise.reject(conflict);
                                if (path !== '/profiles/e2e-vpn-profile')
                                    return origApi(method, path, ...args);
                                if (++gets === 1)
                                    return new Promise(resolve => { finishOld = resolve; });
                                return Promise.reject(new Error('GET failed'));
                            };
                            document.querySelector('form.modal').requestSubmit();
                            document.querySelector('#field-check-proxy-ip').click();
                            await tick();
                            failSave(conflict);
                            await tick();
                            const locked = btn.disabled;
                            finishOld({name: 'e2e-vpn-profile', tunnel_id: null});
                            await tick();
                            return [gets, locked, btn.disabled];
                        } finally { api = origApi; refresh = origRefresh; }
                    }"""
                )
                assert result == [2, True, True]

                # 5e. R8-P2-4: VPN conflict disables Change VPN / Mode until fresh fetch succeeds,
                # never opens stale profile object, and full editor sends expected_tunnel_id.
                page.reload(wait_until="domcontentloaded")
                page.locator(
                    "[data-row-profile='e2e-vpn-profile'] [data-row-action='field_proxy']"
                ).click()
                page.locator("#field-open-full-editor").wait_for(state="visible", timeout=5000)
                # Switch route to Direct behind open VPN quick editor.
                assert (
                    page.evaluate(
                        """async () => {
                            const r = await fetch('/api/v1/profiles/e2e-vpn-profile', {
                                method: 'PATCH',
                                headers: { 'Content-Type': 'application/json' },
                                body: JSON.stringify({ tunnel_id: '', proxy: '' }),
                            });
                            return r.status;
                        }"""
                    )
                    == 200
                )
                held_fresh_get: list = []

                def _delay_fresh_get(route):
                    if route.request.method == "GET":
                        held_fresh_get.append(route)
                    else:
                        route.continue_()

                captured_full_patches: list[str] = []

                def _capture_full_patch(route):
                    if route.request.method == "PATCH":
                        captured_full_patches.append(route.request.post_data or "")
                    route.continue_()

                page.route("**/api/v1/profiles/e2e-vpn-profile", _delay_fresh_get)
                try:
                    page.locator("#field-check-proxy-ip").click()
                    page.locator('.modal .msg.err[role="status"]').wait_for(
                        state="visible", timeout=5000
                    )
                    # While fresh GET is pending, full-editor button must be disabled.
                    assert held_fresh_get, "Expected fresh profile GET after 409"
                    assert page.locator("#field-open-full-editor").is_disabled()
                    for r in held_fresh_get:
                        r.continue_()
                    held_fresh_get.clear()
                    page.wait_for_function(
                        "() => document.querySelector('#field-open-full-editor')?.disabled === false",
                        timeout=5000,
                    )
                finally:
                    for r in held_fresh_get:
                        r.continue_()
                    page.unroute("**/api/v1/profiles/e2e-vpn-profile", _delay_fresh_get)

                page.locator("#field-open-full-editor").click()
                page.locator("#f-tz").wait_for(state="visible", timeout=5000)
                # Fresh profile is Direct (not stale WARP).
                assert page.locator("#f-net-mode-proxy").evaluate(
                    "el => el.classList.contains('active')"
                )
                page.route("**/api/v1/profiles/e2e-vpn-profile", _capture_full_patch)
                try:
                    page.locator("#f-tz").fill("Europe/London")
                    page.locator(".modal-foot .btn-act").click()
                    page.wait_for_function(
                        "() => !document.querySelector('form.modal')", timeout=5000
                    )
                finally:
                    page.unroute("**/api/v1/profiles/e2e-vpn-profile", _capture_full_patch)
                assert len(captured_full_patches) == 1
                sent_body = json.loads(captured_full_patches[0])
                assert "expected_tunnel_id" in sent_body
                assert sent_body["expected_tunnel_id"] is None
                assert sent_body.get("timezone") == "Europe/London"
            finally:
                expect_409 = False
                profiles_route.check_geo = orig_check_geo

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
