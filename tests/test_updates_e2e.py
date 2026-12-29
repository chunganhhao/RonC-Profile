"""Live headless Chromium E2E test for the read-only update notifier UI."""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from src.api.app import create_app
from src.core import config as app_config
from src.core.container import Container
from src.core.version import APP_VERSION, GITHUB_SLUG
from src.services.updates import UpdateCheckerService
from tests.test_vault_live_e2e import _find_chromium_binary


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_update_notifier_live_chromium_e2e(tmp_path: Path, monkeypatch):
    pw_mod = pytest.importorskip("playwright.sync_api")
    chromium_bin = _find_chromium_binary()
    if chromium_bin is None:
        pytest.skip("No Playwright Chromium binary found locally")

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

    call_count = 0

    def _fake_github(_url: str, _timeout: float, _ua: str) -> dict:
        nonlocal call_count
        call_count += 1
        return {
            "tag_name": "v2.7.0",
            "html_url": f"https://github.com/{GITHUB_SLUG}/releases/tag/v2.7.0",
            "body": "E2E release notes line",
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
            assert f"v{APP_VERSION} → v2.7.0" in body_text
            assert "E2E release notes line" in body_text
            assert "docker compose pull && docker compose up -d" in body_text
            assert "git pull && pip install -r requirements.txt" in body_text

            # Check now triggers refresh=true against backend.
            before = call_count
            page.locator("#upd-check-btn").click()
            page.wait_for_function("() => document.querySelector('#upd-status-pill') !== null")
            time.sleep(0.2)
            assert call_count > before

            page.keyboard.press("Escape")
            page.locator("#updates-modal-body").wait_for(state="hidden", timeout=5000)
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)

    assert not errors, f"Browser console/page errors: {errors}"
