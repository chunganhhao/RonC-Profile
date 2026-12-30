"""Live headless Chromium E2E test for the read-only update notifier UI."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from src.api.app import create_app
from src.core import config as app_config
from src.core.container import Container
from src.core.version import APP_VERSION, GITHUB_SLUG, parse_semver
from src.services.updates import UpdateCheckerService
from tests.test_vault_live_e2e import _find_chromium_binary


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _bump_patch(version: str, delta: int = 1) -> str:
    parsed = parse_semver(version)
    assert parsed is not None
    return f"{parsed[0]}.{parsed[1]}.{parsed[2] + delta}"


def _setup_isolated_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "PROXY_POOL_FILE", str(tmp_path / "proxies.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_FILE", str(tmp_path / "extensions.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_DIR", str(tmp_path / "extensions_data"))
    monkeypatch.setattr(app_config, "WARMING_FILE", str(tmp_path / "warming.json"))
    monkeypatch.setattr(app_config, "TOTP_VAULT_FILE", str(tmp_path / "totp_vault.json"))
    monkeypatch.setattr(app_config, "SECRETS_VAULT_FILE", str(tmp_path / "secrets_vault.json"))
    monkeypatch.setattr(app_config, "API_TOKEN", "")

    import src.services.profile.manager as pm_mod

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))


def test_update_notifier_live_chromium_e2e(tmp_path: Path, monkeypatch):
    pw_mod = pytest.importorskip("playwright.sync_api")
    chromium_bin = _find_chromium_binary()
    if chromium_bin is None:
        pytest.skip("No Playwright Chromium binary found locally")

    _setup_isolated_env(tmp_path, monkeypatch)
    next_ver_1 = _bump_patch(APP_VERSION, 1)
    next_ver_2 = _bump_patch(APP_VERSION, 2)
    call_count = 0

    def _fake_github(_url: str, _timeout: float, _ua: str) -> dict:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return {
                "tag_name": f"v{next_ver_1}",
                "html_url": f"https://github.com/{GITHUB_SLUG}/releases/tag/v{next_ver_1}",
                "body": "First release notes",
            }
        return {
            "tag_name": f"v{next_ver_2}",
            "html_url": f"https://github.com/{GITHUB_SLUG}/releases/tag/v{next_ver_2}",
            "body": "Refreshed release notes",
        }

    container = Container()
    container._instances["uc"] = UpdateCheckerService(
        current_version=APP_VERSION,
        enabled=True,
        fetcher=_fake_github,
    )

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    app = create_app(container, self_url=base_url)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started

    errors: list[str] = []
    try:
        with pw_mod.sync_playwright() as p:
            browser = p.chromium.launch(headless=True, executable_path=chromium_bin)
            page = browser.new_page()
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.on(
                "console",
                lambda m: (
                    errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None
                ),
            )

            page.goto(base_url, wait_until="domcontentloaded")
            page.locator("#app-version-label").wait_for(state="visible", timeout=10000)
            assert page.locator("#app-version-label").inner_text() == f"v{APP_VERSION}"

            # Silent background check surfaces update dot.
            page.locator("#update-dot").wait_for(state="visible", timeout=5000)

            # Clicking version button opens read-only Updates modal.
            page.locator("#update-btn").click()
            page.locator("#updates-modal-body").wait_for(state="visible", timeout=5000)
            body_text = page.locator("#updates-modal-body").inner_text()
            assert f"v{APP_VERSION} → v{next_ver_1}" in body_text
            assert "First release notes" in body_text
            assert (
                "git pull && docker compose build && docker compose up -d --pull never --wait"
                in body_text
            )
            assert "docker compose pull && docker compose up -d --pull never --wait" in body_text
            assert "git pull && pip install -r requirements.txt" in body_text

            # Check now triggers refresh=true and deterministically renders the new notes.
            page.locator("#upd-check-btn").click()
            page.wait_for_function(
                "() => (document.querySelector('#upd-notes')?.textContent || '').includes('Refreshed release notes')",
                timeout=5000,
            )
            refreshed_text = page.locator("#updates-modal-body").inner_text()
            assert f"v{APP_VERSION} → v{next_ver_2}" in refreshed_text
            assert call_count == 2

            page.keyboard.press("Escape")
            page.locator("#updates-modal-body").wait_for(state="hidden", timeout=5000)
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)

    assert not errors, f"Browser console/page errors: {errors}"


def test_update_notifier_disabled_live_chromium_e2e(tmp_path: Path, monkeypatch):
    pw_mod = pytest.importorskip("playwright.sync_api")
    chromium_bin = _find_chromium_binary()
    if chromium_bin is None:
        pytest.skip("No Playwright Chromium binary found locally")

    _setup_isolated_env(tmp_path, monkeypatch)
    calls: list[int] = []
    container = Container()
    container._instances["uc"] = UpdateCheckerService(
        current_version=APP_VERSION,
        enabled=False,
        fetcher=lambda *_: calls.append(1) or {},
    )

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    app = create_app(container, self_url=base_url)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started

    errors: list[str] = []
    try:
        with pw_mod.sync_playwright() as p:
            browser = p.chromium.launch(headless=True, executable_path=chromium_bin)
            page = browser.new_page()
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.on(
                "console",
                lambda m: (
                    errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None
                ),
            )
            page.goto(base_url, wait_until="domcontentloaded")
            page.locator("#update-btn").wait_for(state="visible", timeout=10000)
            page.locator("#update-btn").click()
            page.locator("#updates-modal-body").wait_for(state="visible", timeout=5000)
            page.wait_for_function(
                "() => document.querySelector('#upd-check-btn')?.disabled === true",
                timeout=5000,
            )
            assert calls == []
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)

    assert not errors, f"Browser console/page errors: {errors}"


def _make_gated_updates_app(
    app,
    *,
    entered: threading.Event,
    release: threading.Event,
    match_query: str | None = None,
):
    async def _gated(scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == "/api/v1/updates":
            qs = scope.get("query_string", b"").decode("latin-1")
            if match_query is None or match_query in qs:
                entered.set()
                await asyncio.to_thread(release.wait, 5.0)
        await app(scope, receive, send)

    return _gated


def test_update_modal_reopen_during_check_syncs_badge_and_dialog_e2e(tmp_path: Path, monkeypatch):
    """R2.7: Closing and reopening Updates while Check now is in flight syncs both badge and dialog."""
    pw_mod = pytest.importorskip("playwright.sync_api")
    chromium_bin = _find_chromium_binary()
    if chromium_bin is None:
        pytest.skip("No Playwright Chromium binary found locally")

    _setup_isolated_env(tmp_path, monkeypatch)
    next_ver = _bump_patch(APP_VERSION, 1)
    call_count = 0

    def _fake_github(_url: str, _timeout: float, _ua: str) -> dict:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return {
                "tag_name": f"v{APP_VERSION}",
                "html_url": f"https://github.com/{GITHUB_SLUG}/releases/tag/v{APP_VERSION}",
                "body": "Current release notes",
            }
        return {
            "tag_name": f"v{next_ver}",
            "html_url": f"https://github.com/{GITHUB_SLUG}/releases/tag/v{next_ver}",
            "body": "Delayed reopen notes",
        }

    container = Container()
    container._instances["uc"] = UpdateCheckerService(
        current_version=APP_VERSION,
        enabled=True,
        fetcher=_fake_github,
    )
    entered = threading.Event()
    release = threading.Event()
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    raw_app = create_app(container, self_url=base_url)
    app = _make_gated_updates_app(
        raw_app, entered=entered, release=release, match_query="refresh=true"
    )
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started

    errors: list[str] = []
    try:
        with pw_mod.sync_playwright() as p:
            browser = p.chromium.launch(headless=True, executable_path=chromium_bin)
            page = browser.new_page()
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.on(
                "console",
                lambda m: (
                    errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None
                ),
            )
            page.goto(base_url, wait_until="domcontentloaded")
            page.locator("#update-btn").wait_for(state="visible", timeout=10000)
            page.locator("#update-btn").click()
            page.wait_for_function(
                "() => (document.querySelector('#upd-notes')?.textContent || '').includes('Current release notes')",
                timeout=5000,
            )
            assert page.locator("#update-dot").is_hidden()

            page.locator("#upd-check-btn").click()
            assert entered.wait(timeout=5), "Delayed refresh=true request never reached server"

            # Close and reopen a brand-new modal before the reply arrives.
            page.keyboard.press("Escape")
            page.locator("#updates-modal-body").wait_for(state="hidden", timeout=5000)
            page.locator("#update-btn").click()
            page.locator("#updates-modal-body").wait_for(state="visible", timeout=5000)

            release.set()
            page.wait_for_function(
                "() => (document.querySelector('#upd-notes')?.textContent || '').includes('Delayed reopen notes')",
                timeout=5000,
            )
            assert page.locator("#update-dot").is_visible()
            pill_cls = page.locator("#upd-status-pill").get_attribute("class") or ""
            assert "working" in pill_cls
            assert page.locator("#upd-check-btn").is_enabled()
            assert (
                f"v{APP_VERSION} → v{next_ver}" in page.locator("#updates-modal-body").inner_text()
            )
            assert call_count == 2
            browser.close()
    finally:
        release.set()
        server.should_exit = True
        thread.join(timeout=5)

    assert not errors, f"Browser console/page errors: {errors}"


def test_update_modal_opened_before_disabled_startup_reply_e2e(tmp_path: Path, monkeypatch):
    """R2.7: Opening Updates before a disabled startup check completes updates pill and button."""
    pw_mod = pytest.importorskip("playwright.sync_api")
    chromium_bin = _find_chromium_binary()
    if chromium_bin is None:
        pytest.skip("No Playwright Chromium binary found locally")

    _setup_isolated_env(tmp_path, monkeypatch)
    calls: list[int] = []
    container = Container()
    container._instances["uc"] = UpdateCheckerService(
        current_version=APP_VERSION,
        enabled=False,
        fetcher=lambda *_: calls.append(1) or {},
    )
    entered = threading.Event()
    release = threading.Event()
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    raw_app = create_app(container, self_url=base_url)
    app = _make_gated_updates_app(raw_app, entered=entered, release=release)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started

    errors: list[str] = []
    try:
        with pw_mod.sync_playwright() as p:
            browser = p.chromium.launch(headless=True, executable_path=chromium_bin)
            page = browser.new_page()
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.on(
                "console",
                lambda m: (
                    errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None
                ),
            )
            page.goto(base_url, wait_until="domcontentloaded")
            page.locator("#update-btn").wait_for(state="visible", timeout=10000)
            assert entered.wait(timeout=5), "Startup update check never reached server"

            # Open modal while startup disabled check is still in flight.
            page.locator("#update-btn").click()
            page.locator("#updates-modal-body").wait_for(state="visible", timeout=5000)
            initial_pill = page.locator("#upd-status-pill").inner_text()
            assert "disabled" not in initial_pill.lower()

            release.set()
            page.wait_for_function(
                "() => document.querySelector('#upd-check-btn')?.disabled === true",
                timeout=5000,
            )
            final_pill = page.locator("#upd-status-pill").inner_text()
            assert final_pill != initial_pill
            assert page.locator("#update-dot").is_hidden()
            assert calls == []
            browser.close()
    finally:
        release.set()
        server.should_exit = True
        thread.join(timeout=5)

    assert not errors, f"Browser console/page errors: {errors}"


def test_startup_does_not_clobber_manual_update_check_during_slow_extensions_e2e(
    tmp_path: Path, monkeypatch
):
    """R3.3: Slow /extensions completing mid manual check must not trigger a stale startup /updates fetch."""
    pw_mod = pytest.importorskip("playwright.sync_api")
    chromium_bin = _find_chromium_binary()
    if chromium_bin is None:
        pytest.skip("No Playwright Chromium binary found locally")

    _setup_isolated_env(tmp_path, monkeypatch)
    next_ver = _bump_patch(APP_VERSION, 1)
    call_count = 0

    def _fake_github(_url: str, _timeout: float, _ua: str) -> dict:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return {
                "tag_name": f"v{APP_VERSION}",
                "html_url": f"https://github.com/{GITHUB_SLUG}/releases/tag/v{APP_VERSION}",
                "body": "Old cached notes",
            }
        return {
            "tag_name": f"v{next_ver}",
            "html_url": f"https://github.com/{GITHUB_SLUG}/releases/tag/v{next_ver}",
            "body": "Manual check wins notes",
        }

    container = Container()
    container._instances["uc"] = UpdateCheckerService(
        current_version=APP_VERSION,
        enabled=True,
        fetcher=_fake_github,
    )

    ext_entered = threading.Event()
    ext_release = threading.Event()
    manual_entered = threading.Event()
    manual_release = threading.Event()
    pool_entered = threading.Event()
    counts = {"auto": 0, "manual": 0}

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    raw_app = create_app(container, self_url=base_url)

    async def _gated_app(scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            qs = scope.get("query_string", b"").decode("latin-1")
            if path == "/api/v1/extensions":
                ext_entered.set()
                await asyncio.to_thread(ext_release.wait, 5.0)
            elif path == "/api/v1/proxy/pool":
                pool_entered.set()
            elif path == "/api/v1/updates":
                if "refresh=true" in qs:
                    counts["manual"] += 1
                    manual_entered.set()
                    await asyncio.to_thread(manual_release.wait, 5.0)
                else:
                    counts["auto"] += 1
        await raw_app(scope, receive, send)

    server = uvicorn.Server(
        uvicorn.Config(_gated_app, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started

    errors: list[str] = []
    try:
        with pw_mod.sync_playwright() as p:
            browser = p.chromium.launch(headless=True, executable_path=chromium_bin)
            page = browser.new_page()
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.on(
                "console",
                lambda m: (
                    errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None
                ),
            )
            page.goto(base_url, wait_until="domcontentloaded")
            page.locator("#update-btn").wait_for(state="visible", timeout=10000)
            assert ext_entered.wait(timeout=5), "/extensions was never intercepted"

            # Open Updates while /extensions is still blocked -> initial cached check completes.
            page.locator("#update-btn").click()
            page.locator("#upd-notes").wait_for(state="visible", timeout=5000)
            assert "Old cached notes" in page.locator("#upd-notes").inner_text()
            assert counts["auto"] == 1

            # Trigger manual Check now and hold its response.
            page.locator("#upd-check-btn").click()
            assert manual_entered.wait(timeout=5), "Manual refresh=true never reached server"

            # Finish /extensions FIRST so showApp() runs post-refresh logic while manual check is in flight.
            ext_release.set()
            assert pool_entered.wait(timeout=5), "showApp() did not continue past await refresh()"
            page.evaluate(
                "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
            )
            assert counts["auto"] == 1, f"Startup fired a duplicate auto check: {counts}"

            # Release manual response -> manual result must win across badge, pill, notes, and version.
            manual_release.set()
            page.wait_for_function(
                "() => document.querySelector('#upd-notes')?.textContent?.includes('Manual check wins notes')",
                timeout=5000,
            )
            assert page.locator("#update-dot").is_visible()
            assert "working" in (page.locator("#upd-status-pill").get_attribute("class") or "")
            assert page.locator("#upd-check-btn").is_enabled()
            assert (
                f"v{APP_VERSION} → v{next_ver}" in page.locator("#updates-modal-body").inner_text()
            )
            assert counts == {"auto": 1, "manual": 1}
            assert call_count == 2
            browser.close()
    finally:
        ext_release.set()
        manual_release.set()
        server.should_exit = True
        thread.join(timeout=5)

    assert not errors, f"Browser console/page errors: {errors}"
