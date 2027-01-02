"""Isolated DOM E2E of real core API/UI with tiny checksum-pinned fixture archive.

This tests staging/guards, not a production core upgrade or real account.
"""

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
SENTINEL_BYTES = b"synthetic private state must remain unchanged"
OTHER_DIGEST = hashlib.sha256(b"other host fixture").hexdigest()


def fixture_service():
    from chrome_engine import fetch
    from chrome_engine.release import Asset, Release
    from src.services.browser import cores

    archive = Path(os.environ["CORE_QA_ARCHIVE"])
    asset = Asset(
        archive.as_uri(),
        hashlib.sha256(archive.read_bytes()).hexdigest(),
        archive.stat().st_size,
        "zip",
        "chrome",
    )
    other = Asset(archive.as_uri(), OTHER_DIGEST, 18, "zip", "chrome.exe")
    cores.RELEASES = {
        "999.0.0.1": Release("999.0.0.1", {"test": asset, "other": other}),
        "148.0.7778.215": Release("148.0.7778.215", {"test": asset}),
    }
    import chrome_engine.release as release_mod

    release_mod.default_version = lambda host=None: "148.0.7778.215"
    cores._host_asset = lambda *_: asset
    cores._camoufox_inventory = lambda: {
        "engine": "camoufox",
        "selected_version": "fixture-existing",
        "installed": True,
    }
    cores._stack = lambda: dict(cores.PAIRED_STACK)
    old = archive.parent / "old-browser-fixture"
    old.write_bytes(b"old browser fixture")
    fetch.installed_executable = lambda *_: old
    install = fetch.install_release

    def held_install(*args, **kwargs):
        if (archive.parent / "hold-for-cancel").exists():
            if not kwargs["cancel_event"].wait(20):
                raise RuntimeError("Timed out waiting for the second tab to cancel")
            raise fetch.InstallCancelled("cancelled")
        return install(*args, **kwargs)

    fetch.install_release = held_install


def check_two_tab_cancel(page, origin, temp):
    hold = temp / "hold-for-cancel"
    hold.touch()
    other = page.context.new_page()
    try:
        other.goto(origin)
        other.locator("#cores-btn").click()
        other.locator("#core-choice").select_option("chrome:999.0.0.1")
        other.locator("#core-confirm").check()
        with other.expect_response("**/cores/stage/start") as start:
            other.locator("#core-stage").click()
        job = start.value.json()
        assert job["status"] == "running"
        page.locator("#core-choice").select_option("chrome:999.0.0.1")
        page.locator("#core-confirm").check()
        with page.expect_response("**/cores/stage/start") as conflict:
            page.locator("#core-stage").click()
        assert conflict.value.status == 409
        status = "**/cores/stage/status"
        refresh = page.locator("#core-refresh")
        cancel = page.locator("#core-cancel-stage")
        warning = page.locator("#core-result")
        page.route(status, lambda route: route.abort())
        refresh.click()
        expect(warning).to_contain_text("Status may be outdated")
        page.unroute(status)
        refresh.click()
        expect(cancel).to_be_visible()
        page.route(status, lambda route: route.abort())
        expect(warning).to_contain_text("Status may be outdated")
        expect(cancel).to_have_count(0)
        page.unroute(status)
        refresh.click()
        cancel.focus()
        # A second poll cannot start before the first has updated the DOM.
        for _ in range(2):
            with page.expect_response(status):
                pass
        expect(cancel).to_be_focused()
        with page.expect_request("**/cores/stage/cancel") as request:
            page.keyboard.press("Enter")
        assert request.value.post_data_json == {"job_id": job["job_id"]}
        for tab in (page, other):
            expect(tab.locator("#core-result")).to_contain_text("Download cancelled")
            expect(tab.locator("#core-refresh")).to_be_enabled()
    finally:
        other.close()
        hold.unlink()


def main(hold=False, out_dir: Path | None = None):
    with tempfile.TemporaryDirectory(prefix="ronc-core-qa-") as directory:
        temp = Path(directory)
        out = Path(out_dir) if out_dir is not None else temp / "artifacts"
        out.mkdir(parents=True, exist_ok=True)
        archive = temp / "fixture.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("chrome", b"installer fixture only, not an executable browser")
        env = {
            k: v for k, v in os.environ.items() if not k.startswith(("RONCPROFILE_", "FOXPROFILE_"))
        }
        env["PYTHONPATH"] = str(ROOT)
        env["RONCPROFILE_IGNORE_DOTENV"] = "1"
        for name in [
            "PROFILES_FILE",
            "PROXY_POOL_FILE",
            "WARMING_FILE",
            "EXTENSIONS_FILE",
            "EXTENSIONS_DIR",
            "TOTP_VAULT_FILE",
            "SECRETS_VAULT_FILE",
            "PREFERENCES_FILE",
            "DATA_DIR",
            "LOG_DIR",
            "TUNNEL_HOME",
            "LEASE_DIR",
            "CORE_HOME",
            "CHROME_HOME",
            "CORE_BACKUP_HOME",
        ]:
            env["RONCPROFILE_" + name] = str(temp / name.lower())
        env["CORE_QA_ARCHIVE"] = str(archive)
        env["RONCPROFILE_API_TOKEN"] = "t" * 32
        env["RONCPROFILE_LANG"] = "en"
        env["RONCPROFILE_HEADLESS"] = "true"
        env["RONCPROFILE_RESTORE_TABS"] = "false"
        foreign = temp / "core_home/chrome/999.0.0.1"
        foreign.mkdir(parents=True)
        (foreign / "chrome.exe").write_bytes(b"other host fixture")
        (foreign / ".installed").write_text(
            json.dumps(
                {"version": foreign.name, "sha256": OTHER_DIGEST, "executable": "chrome.exe"}
            )
        )
        sentinel = temp / "data_dir" / "core-qa" / "session.fixture"
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        with (out / "server.log").open("w") as log:
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "--serve", str(port)],
                env=env,
                cwd=ROOT,
                stdout=log,
                stderr=log,
            )
            try:
                for _ in range(100):
                    if proc.poll() is not None:
                        raise RuntimeError("isolated server exited")
                    try:
                        urllib.request.urlopen(origin + "/api/v1/info", timeout=1).close()
                        break
                    except OSError:
                        time.sleep(0.1)
                else:
                    raise RuntimeError("server unavailable")
                assert sentinel.is_file(), "fixture sentinel was not created after add_profile"
                before = sentinel.read_bytes()
                assert before == SENTINEL_BYTES
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(
                        executable_path="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                        headless=True,
                    )
                    try:
                        context = browser.new_context(viewport={"width": 1440, "height": 1000})
                        page = context.new_page()
                        page.goto(origin)
                        page.locator("#token").fill("t" * 32)
                        page.locator("#login-form button").click()
                        page.locator("#cores-btn").click()
                        dialog = page.get_by_role("dialog")
                        expect(dialog.get_by_role("heading")).to_have_text("Browser cores")
                        expect(dialog.locator('[data-core="camoufox"]')).to_contain_text(
                            "fixture-existing"
                        )
                        expect(dialog.locator("#core-stage")).to_be_disabled()
                        expect(dialog.locator("#core-apply")).to_be_disabled()
                        reason = dialog.locator('[data-core="chrome"] .core-stat-err').filter(
                            has_text="another operating system"
                        )
                        expect(reason).to_be_visible()
                        expect(reason).to_contain_text("RONCPROFILE_CORE_HOME")
                        parked = temp / "other-host"
                        foreign.rename(parked)
                        dialog.locator("#core-refresh").click()
                        expect(reason).to_have_count(0)
                        dialog.locator("#core-choice").select_option("chrome:999.0.0.1")
                        dialog.locator("#core-confirm").check()
                        expect(dialog.locator("#core-stage")).to_be_enabled()
                        parked.rename(foreign)
                        dialog.locator("#core-refresh").click()
                        expect(reason).to_be_visible()
                        expect(dialog.locator("#core-confirm")).not_to_be_checked()
                        expect(dialog.locator("#core-stage")).to_be_disabled()
                        expect(dialog.locator("#core-choice")).to_have_value("")
                        foreign.rename(parked)
                        dialog.locator("#core-refresh").click()
                        expect(reason).to_have_count(0)
                        check_two_tab_cancel(page, origin, temp)
                        dialog.locator("#core-choice").select_option("chrome:999.0.0.1")
                        expect(dialog.locator("#core-stage")).to_be_disabled()
                        dialog.locator("#core-confirm").check()
                        dialog.locator("#core-stage").click()
                        expect(dialog.locator("#core-status-dock")).to_be_visible()
                        expect(dialog.locator("#core-result")).to_have_text(
                            "Download verified and staged. Active core and profiles are unchanged."
                        )
                        expect(dialog.locator("#core-status-dock")).to_have_class(
                            "core-status-dock is-ok"
                        )
                        expect(dialog.locator("#core-choice option:checked")).to_contain_text(
                            "Staged, not activated"
                        )
                        dock_box = dialog.locator("#core-status-dock").bounding_box()
                        grid_box = dialog.locator(".core-grid").bounding_box()
                        assert dock_box is not None and grid_box is not None
                        assert dock_box["y"] < grid_box["y"], (
                            f"Expected status dock above core grid: {dock_box} vs {grid_box}"
                        )
                        page.set_viewport_size({"width": 1280, "height": 620})
                        scroll_top = dialog.evaluate(
                            "(el) => { el.scrollTop = el.scrollHeight; return el.scrollTop; }"
                        )
                        assert scroll_top > 0, f"Expected dialog to scroll at 620px: {scroll_top}"
                        modal_box_scrolled = dialog.bounding_box()
                        dock_box_scrolled = dialog.locator("#core-status-dock").bounding_box()
                        grid_box_scrolled = dialog.locator(".core-grid").bounding_box()
                        assert (
                            modal_box_scrolled is not None
                            and dock_box_scrolled is not None
                            and grid_box_scrolled is not None
                        )
                        assert (
                            modal_box_scrolled["y"] - 1
                            <= dock_box_scrolled["y"]
                            <= modal_box_scrolled["y"] + 24
                        ), (
                            f"Expected sticky dock pinned near modal top: "
                            f"{dock_box_scrolled} vs {modal_box_scrolled}"
                        )
                        assert grid_box_scrolled["y"] < dock_box_scrolled["y"], (
                            f"Expected grid scrolled behind sticky dock: "
                            f"{grid_box_scrolled} vs {dock_box_scrolled}"
                        )
                        page.set_viewport_size({"width": 1440, "height": 1000})
                        expect(dialog.locator("#core-stage")).to_be_disabled()
                        expect(dialog.locator("#core-confirm")).not_to_be_checked()
                        headers = {"Authorization": "Bearer " + "t" * 32}
                        assert (
                            page.request.post(
                                origin + "/api/v1/cores/activate",
                                headers=headers,
                                data={
                                    "name": "core-qa",
                                    "engine": "chrome",
                                    "version": "999.0.0.1",
                                },
                            ).status
                            == 409
                        )
                        assert (
                            page.request.post(
                                origin + "/api/v1/cores/stage",
                                headers=headers,
                                data={
                                    "engine": "chrome",
                                    "version": "latest",
                                    "confirm_download": True,
                                },
                            ).status
                            == 409
                        )
                        assert page.request.get(origin + "/api/v1/cores").status == 401
                        dialog.locator("#core-profile").select_option("core-qa")
                        expect(dialog.locator("#core-apply")).to_be_disabled()
                        dialog.locator("#core-backup").check()
                        expect(dialog.locator("#core-apply")).to_be_disabled()
                        dialog.locator("#core-apply-ack").check()
                        dialog.locator("#core-apply").click()
                        expect(dialog.locator("#core-result")).to_contain_text(
                            "Core bound for next launch"
                        )
                        backups = list((temp / "core_backup_home").rglob("*.zip"))
                        assert len(backups) == 1
                        expect(dialog.locator("#core-backup")).not_to_be_checked()
                        dialog.locator("#core-backup").check()
                        dialog.locator("#core-apply-ack").check()
                        dialog.locator("#core-apply").click()
                        expect(dialog.locator("#core-status-title")).to_have_text(
                            "Core already bound"
                        )
                        expect(dialog.locator("#core-result")).to_have_text(
                            "No changes were made. No new backup was created."
                        )
                        assert list((temp / "core_backup_home").rglob("*.zip")) == backups
                        expect(dialog.locator("#core-prune")).to_be_disabled()
                        dialog.locator("#core-prune-ack").check()
                        expect(dialog.locator("#core-prune")).to_be_enabled()
                        dialog.locator("#core-prune").click()
                        expect(dialog.locator("#core-result")).to_contain_text(
                            "Pruned 0 unused core(s) and 0 old backup(s)."
                        )
                        expect(dialog.locator("#core-prune")).to_be_disabled()
                        bound = page.request.get(
                            origin + "/api/v1/profiles/core-qa", headers=headers
                        ).json()
                        assert bound["core_version"] == "999.0.0.1"
                        assert not bound["is_running"]
                        backups = list((temp / "core_backup_home").rglob("*.zip"))
                        assert len(backups) == 1
                        with zipfile.ZipFile(backups[0]) as z:
                            assert z.read("data/session.fixture") == before
                        assert sentinel.read_bytes() == before
                        assert not (temp / "chrome_home").exists()
                        assert (temp / "core_home/chrome/999.0.0.1/.installed").exists()
                        page.screenshot(
                            path=str(out / "panel-en.png"), full_page=True, animations="disabled"
                        )
                        dialog.locator(".modal-foot").get_by_role(
                            "button", name="Close", exact=True
                        ).click()
                        # Unseen background stage error surfaces once on reopen, then stays dismissed.
                        err_route = "**/api/v1/cores/stage/status"
                        page.route(
                            err_route,
                            lambda route: route.fulfill(
                                status=200,
                                content_type="application/json",
                                body=json.dumps(
                                    {
                                        "active": False,
                                        "job": {
                                            "job_id": "bg-err-e2e",
                                            "engine": "camoufox",
                                            "version": "159.0-beta.48",
                                            "status": "error",
                                            "phase": "error",
                                            "error": "Simulated background failure",
                                            "staged": False,
                                        },
                                    }
                                ),
                            ),
                        )
                        page.locator("#cores-btn").click()
                        err_dialog = page.get_by_role("dialog")
                        expect(err_dialog.locator("#core-status-dock")).to_have_class(
                            "core-status-dock is-err"
                        )
                        expect(err_dialog.locator("#core-result")).to_have_text(
                            "Simulated background failure"
                        )
                        err_dialog.locator("#core-dismiss-status").click()
                        expect(err_dialog.locator("#core-status-dock")).to_have_class(
                            "core-status-dock hidden"
                        )
                        err_dialog.locator(".modal-foot").get_by_role(
                            "button", name="Close", exact=True
                        ).click()
                        page.locator("#cores-btn").click()
                        expect(
                            page.get_by_role("dialog").locator("#core-status-dock")
                        ).to_have_class("core-status-dock hidden")
                        page.get_by_role("dialog").locator(".modal-foot").get_by_role(
                            "button", name="Close", exact=True
                        ).click()
                        page.unroute(err_route)
                        page.locator("#prefs-btn").click()
                        page.locator("#lang-select-btn").click()
                        page.locator('[data-lang="vi"]').click()
                        page.locator("#prefs-btn").click()
                        page.locator("#cores-btn").click()
                        expect(page.get_by_role("dialog").get_by_role("heading")).to_have_text(
                            "Quản lý core"
                        )
                        page.screenshot(
                            path=str(out / "panel-vi.png"), full_page=True, animations="disabled"
                        )
                        result = {
                            "passed": True,
                            "real_api_dom": True,
                            "two_tab_status_recovery_and_focused_cancel": True,
                            "archive": "synthetic checksum-pinned zip, NOT a real core",
                            "confirmation_guard": True,
                            "backup_and_apply": True,
                            "repeat_apply_no_backup": True,
                            "dual_confirmation": True,
                            "unapproved_rejected": True,
                            "auth_guard": True,
                            "synthetic_session_unchanged": True,
                            "active_cache_absent": True,
                            "only_synthetic_profile_applied": True,
                            "vi_en": True,
                            "browser": browser.version,
                        }
                        (out / "result.json").write_text(json.dumps(result, indent=2))
                        print(json.dumps(result), flush=True)
                        if hold:
                            print("HOLD", origin, flush=True)
                            until = time.monotonic() + 180
                            while time.monotonic() < until and not (out / "stop").exists():
                                time.sleep(1)
                    finally:
                        browser.close()
            finally:
                proc.terminate()
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    print("owned temporary runtime removed", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--serve", type=int)
    parser.add_argument("--hold", action="store_true")
    parser.add_argument("--out-dir", type=Path)
    args = parser.parse_args()
    if args.serve:
        fixture_service()
        import uvicorn

        from src.api.app import create_app
        from src.core.container import Container

        container = Container()
        created = container.profile_manager.add_profile("core-qa", "None", "macos", engine="chrome")
        if not created:
            raise RuntimeError("Failed to create synthetic core-qa profile")
        sentinel = Path(os.environ["RONCPROFILE_DATA_DIR"]) / "core-qa" / "session.fixture"
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_bytes(SENTINEL_BYTES)
        uvicorn.run(create_app(container), host="127.0.0.1", port=args.serve, log_level="warning")
    else:
        main(args.hold, out_dir=args.out_dir)
