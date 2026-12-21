import json
import os
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.models.profile import Profile
from src.services.browser.launcher import BrowserLauncher, ProfileBusyError, _LaunchResult
from src.services.browser.lease import profile_lease
from src.services.profile import manager
from src.services.profile.transfer import export_to_zip, import_from_zip


def _archive(path, name, files):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("profile.json", json.dumps({"name": name, "os_type": "windows"}))
        for arcname, data in files.items():
            z.writestr(arcname, data)
    return str(path)


def test_import_rejects_traversal_profile_name(tmp_path):
    zip_path = _archive(tmp_path / "p.zip", "..", {})
    ok, msg = import_from_zip(zip_path, str(tmp_path / "data"))
    assert not ok and "name" in msg


def test_import_rejects_zip_slip_entry(tmp_path):
    zip_path = _archive(tmp_path / "p.zip", "good", {"data/../../escaped.txt": "x"})
    ok, msg = import_from_zip(zip_path, str(tmp_path / "data"))
    assert not ok and "Unsafe path" in msg
    assert not (tmp_path / "escaped.txt").exists()


def test_import_extracts_normal_archive(tmp_path):
    zip_path = _archive(tmp_path / "p.zip", "good", {"data/fingerprint.json": "{}"})
    ok, profile = import_from_zip(zip_path, str(tmp_path / "data"))
    assert ok and profile.name == "good"
    assert (tmp_path / "data" / "good" / "fingerprint.json").read_text() == "{}"


def test_import_rejects_oversized_profile_json_before_reading_it(tmp_path, monkeypatch):
    from src.services.profile import transfer

    zip_path = tmp_path / "bomb.zip"
    padding = " " * (transfer._MAX_PROFILE_JSON_BYTES + 1)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("profile.json", json.dumps({"name": "bomb"}) + padding)
    monkeypatch.setattr(
        zipfile.ZipFile, "read", lambda *_a, **_kw: pytest.fail("profile.json was inflated")
    )

    assert transfer.read_profile_meta(str(zip_path)) is None
    ok, msg = import_from_zip(str(zip_path), str(tmp_path / "data"))
    assert not ok and "too large" in msg
    assert not (tmp_path / "data").exists()


def test_import_rejects_archive_larger_than_free_disk_space(tmp_path, monkeypatch):
    from src.services.profile import transfer

    zip_path = _archive(
        tmp_path / "p.zip",
        "big",
        {"data/a.bin": "x" * 6, "data/b.bin": "y" * 5, "data/WidevineCdm/skipped.bin": "z" * 50},
    )
    monkeypatch.setattr(
        transfer.shutil, "disk_usage", lambda _path: SimpleNamespace(total=100, used=90, free=10)
    )

    ok, msg = import_from_zip(zip_path, str(tmp_path / "data"))
    assert not ok and "free disk space" in msg
    assert not (tmp_path / "data").exists()

    monkeypatch.setattr(
        transfer.shutil, "disk_usage", lambda _path: SimpleNamespace(total=100, used=89, free=11)
    )
    ok, profile = import_from_zip(zip_path, str(tmp_path / "data"))
    assert ok and (tmp_path / "data" / "big" / "b.bin").read_text() == "y" * 5


def test_exclusive_blocks_second_holder():
    bl = BrowserLauncher()
    with bl.exclusive("p"), pytest.raises(ProfileBusyError), bl.exclusive("p"):
        pass
    with bl.exclusive("p"):  # released after the block
        pass


def test_launch_result_settles_once():
    r = _LaunchResult()
    r.settle(True)
    r.settle(False, "late failure")
    assert r.ok is True and r.error is None


@pytest.mark.parametrize("destination", ["outside", "profile", "nested"])
def test_export_api_does_not_archive_its_output(tmp_path, monkeypatch, destination):
    from src.api.routes import profiles as profiles_route

    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(manager, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(profiles_route, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("src.api.app.API_TOKEN", "")
    monkeypatch.setattr("src.api.auth.API_TOKEN", "")
    pm = manager.ProfileManager()
    assert pm.add_profile("alice", "", "linux", engine="chrome")
    data = tmp_path / "data" / "alice"
    default = data / "Default"
    default.mkdir()
    (default / "Preferences").write_bytes(b'{"fixture": true}')
    outside = tmp_path / "export"
    outside.mkdir()
    export_dir = {"outside": outside, "profile": data, "nested": default}[destination]

    app = create_app(SimpleNamespace(profile_manager=pm))
    client = TestClient(app, base_url="http://127.0.0.1")
    response = client.post(
        "/api/v1/profiles/alice/export", json={"export_dir": str(export_dir), "include_data": True}
    )
    assert response.status_code == 200
    result = response.json()
    assert result["success"], result
    archive_path = Path(result["zip_path"])
    assert archive_path.parent == export_dir
    with zipfile.ZipFile(archive_path) as archive:
        assert archive.namelist() == ["profile.json", "data/Default/Preferences"]
        assert json.loads(archive.read("profile.json"))["engine"] == "chrome"
        assert archive.read("data/Default/Preferences") == b'{"fixture": true}'


def test_export_skips_chromium_lock_links_and_keeps_browser_data(tmp_path):
    data = tmp_path / "profile"
    default = data / "Default"
    default.mkdir(parents=True)
    prefs = default / "Preferences"
    prefs.write_bytes(b'{"fixture": true}')
    (data / "chrome_persona.json").write_bytes(b"{}")
    try:
        (data / "SingletonLock").symlink_to("test-host-123")
        (data / "SingletonCookie").symlink_to("test-cookie")
        (data / "SingletonSocket").symlink_to(prefs)
    except OSError:
        pytest.skip("Symlinks unavailable")

    ok, path = export_to_zip(Profile(name="alice", engine="chrome"), str(data), str(tmp_path))
    assert ok, path
    with zipfile.ZipFile(path) as archive:
        assert set(archive.namelist()) == {
            "profile.json",
            "data/chrome_persona.json",
            "data/Default/Preferences",
        }
        assert archive.read("data/Default/Preferences") == b'{"fixture": true}'


def test_concurrent_exports_do_not_archive_each_others_staging_files(tmp_path, monkeypatch):
    (tmp_path / "Preferences").write_bytes(b"{}")
    walk = os.walk
    both_scanning = Barrier(2)

    def concurrent_walk(path, **kwargs):
        for listing in walk(path, **kwargs):
            both_scanning.wait(timeout=5)
            yield listing

    monkeypatch.setattr(os, "walk", concurrent_walk)
    monkeypatch.setattr(
        "src.services.profile.transfer.datetime",
        SimpleNamespace(now=lambda: datetime(2026, 1, 1)),
    )
    with ThreadPoolExecutor(2) as workers:
        results = list(
            workers.map(
                lambda _: export_to_zip(Profile(name="alice"), str(tmp_path), str(tmp_path)),
                range(2),
            )
        )
    assert all(ok for ok, _ in results), results
    assert results[0][1] != results[1][1]
    for _, path in results:
        with zipfile.ZipFile(path) as archive:
            assert archive.namelist() == ["profile.json", "data/Preferences"]


def test_failed_export_does_not_leave_partial_archive(tmp_path, monkeypatch):
    data = tmp_path / "profile"
    data.mkdir()
    (data / "Preferences").write_bytes(b"{}")

    def fail_write(*_args, **_kwargs):
        raise OSError("injected ZIP write failure")

    monkeypatch.setattr(zipfile.ZipFile, "write", fail_write)
    ok, error = export_to_zip(Profile(name="alice"), str(data), str(tmp_path))
    assert not ok and "injected ZIP write failure" in error
    assert list(tmp_path.iterdir()) == [data]


def test_export_fails_when_a_browser_storage_file_disappears(tmp_path, monkeypatch):
    data = tmp_path / "IndexedDB"
    data.mkdir()
    manifest = data / "MANIFEST-000001"
    manifest.write_text("references 000007.ldb", encoding="utf-8")
    table = data / "000007.ldb"
    table.write_bytes(b"fixture")
    write = zipfile.ZipFile.write

    def compact_before_copy(archive, filename, *args, **kwargs):
        if Path(filename) == table:
            table.unlink()
        return write(archive, filename, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "write", compact_before_copy)
    ok, error = export_to_zip(Profile(name="alice"), str(data), str(tmp_path))
    assert not ok and table.name in error
    assert list(tmp_path.iterdir()) == [data]


@pytest.fixture
def import_api(tmp_path, monkeypatch):
    from fastapi import FastAPI

    from src.api.routes import profiles as profiles_route
    from src.core import config as app_config
    from src.core.events import EventBus

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(manager, "DATA_DIR", str(tmp_path / "camoufox_data"))
    monkeypatch.setattr(profiles_route, "DATA_DIR", str(tmp_path / "camoufox_data"))
    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "camoufox_data"))
    app = FastAPI()
    app.include_router(profiles_route.router, prefix="/api/v1")
    app.state.container = SimpleNamespace(
        profile_manager=manager.ProfileManager(),
        browser_launcher=BrowserLauncher(),
        event_bus=EventBus(),
    )
    return TestClient(app, raise_server_exceptions=False), app


def test_import_api_returns_conflict_for_busy_profile(tmp_path, monkeypatch, import_api):
    _, app = import_api
    monkeypatch.setattr("src.api.app.API_TOKEN", "")
    monkeypatch.setattr("src.api.auth.API_TOKEN", "")
    pm = app.state.container.profile_manager
    assert pm.add_profile("alice", "", "linux", engine="chrome")
    path = _archive(tmp_path / "busy.zip", "alice", {})
    client = TestClient(create_app(app.state.container), base_url="http://127.0.0.1")

    with profile_lease(tmp_path / "camoufox_data" / "alice"):
        response = client.post("/api/v1/profiles/import", json={"zip_path": path})

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Profile/store is busy; retry after the current operation finishes"
    }


@pytest.mark.parametrize(
    "field",
    [
        "name",
        "core_version",
        "proxy",
        "os_type",
        "timezone",
        "locale",
        "engine",
        "group",
        "tags",
        "extension_ids",
        "display_order",
        "account_uid",
        "account_password",
        "two_fa_secret",
        "backup_codes",
        "recovery_email",
        "notes",
        "start_url",
        "webrtc_mode",
        "canvas_mode",
    ],
)
@pytest.mark.parametrize("value", [12345, ["windows"], {"bad": "value"}, True, None])
def test_import_bad_field_keeps_api_list_usable(tmp_path, import_api, field, value):
    client, app = import_api
    if field == "display_order" and type(value) is int:
        value = 0
    path = tmp_path / "bad.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "profile.json", json.dumps({"name": "bad", "engine": "chrome", field: value})
        )
    response = client.post("/api/v1/profiles/import", json={"zip_path": str(path)})
    listed = client.get("/api/v1/profiles")
    saved = dict(app.state.container.profile_manager.profiles)
    app.state.container.profile_manager = manager.ProfileManager()
    reloaded = client.get("/api/v1/profiles")
    body = response.json()
    assert response.status_code == 200
    assert listed.status_code == reloaded.status_code == 200
    if field in ("group", "account_uid", "two_fa_secret", "recovery_email", "notes"):
        assert body["success"] is (value is None)
    if body["success"]:
        assert body["profile_name"] == "bad"
        assert set(saved) == set(app.state.container.profile_manager.profiles) == {"bad"}
        if field == "account_password":
            assert saved["bad"].account_password == value
    else:
        assert isinstance(body["error"], str) and body["error"]
        assert not saved and not app.state.container.profile_manager.profiles
        assert not (tmp_path / "camoufox_data" / "bad").exists()
    if field == "os_type":
        assert body["success"] is (value is None)
        if value is None:
            assert saved["bad"].os_type == "windows"
        else:
            assert body["error"] == "Invalid os_type in archive (must be text)"


@pytest.mark.parametrize("metadata", [12345, ["windows"], True, None, "text"])
def test_import_nonobject_metadata_keeps_api_list_usable(tmp_path, import_api, metadata):
    client, app = import_api
    path = tmp_path / "nonobject.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("profile.json", json.dumps(metadata))
    response = client.post("/api/v1/profiles/import", json={"zip_path": str(path)})
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is False
    assert isinstance(body["error"], str) and body["error"]
    assert not app.state.container.profile_manager.profiles
    assert client.get("/api/v1/profiles").status_code == 200
    app.state.container.profile_manager = manager.ProfileManager()
    assert not app.state.container.profile_manager.profiles
    assert client.get("/api/v1/profiles").status_code == 200
    assert not list((tmp_path / "camoufox_data").iterdir())


def test_import_preserves_nonstandard_string_os_type(tmp_path, import_api):
    client, app = import_api
    path = tmp_path / "custom-os.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "profile.json", json.dumps({"name": "custom", "engine": "chrome", "os_type": "custom"})
        )
    response = client.post("/api/v1/profiles/import", json={"zip_path": str(path)})
    assert response.status_code == 200 and response.json()["success"]
    assert client.get("/api/v1/profiles").status_code == 200
    assert app.state.container.profile_manager.profiles["custom"].os_type == "custom"
    app.state.container.profile_manager = manager.ProfileManager()
    assert client.get("/api/v1/profiles").status_code == 200
    assert app.state.container.profile_manager.profiles["custom"].os_type == "custom"


def test_chromium_export_import_round_trip(tmp_path):
    from src.models.profile import Profile
    from src.services.profile.transfer import export_to_zip

    original = Profile(
        name="chromium",
        engine="chrome",
        os_type="linux",
        proxy="http://localhost:8080",
        timezone="Europe/Paris",
        locale="en-US",
        core_version="148.0.0",
        group="work",
        tags=["work", "personal"],
        extension_ids=["extension"],
        display_order=7,
        account_uid="user",
        account_password="  password  ",
        two_fa_secret="JBSWY3DPEHPK3PXP",
        recovery_email="user@example.com",
        backup_codes="12345678\n87654321",
        notes="notes",
        start_url="https://example.com",
        webrtc_mode="disable",
        canvas_mode="noise",
    )
    ok, path = export_to_zip(original, str(tmp_path / "source"), str(tmp_path))
    assert ok, path
    ok, imported = import_from_zip(path, str(tmp_path / "destination"))
    assert ok, imported
    assert imported.to_dict() == original.to_dict()


@pytest.mark.parametrize("value", [None, "", False, 0, [], {}])
def test_import_legacy_empty_fields(tmp_path, value):
    path = tmp_path / "empty.zip"
    metadata = {"name": "legacy", "engine": "chrome", "proxy": "None"}
    metadata.update(
        dict.fromkeys(
            (
                "group",
                "account_uid",
                "account_password",
                "two_fa_secret",
                "recovery_email",
                "notes",
            ),
            value,
        )
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("profile.json", json.dumps(metadata))
    ok, profile = import_from_zip(str(path), str(tmp_path / "data"))
    assert ok, profile
    assert profile.proxy is None
    assert profile.os_type == "windows"


def test_export_without_data_keeps_the_identity(tmp_path):
    from src.models.profile import Profile
    from src.services.profile.transfer import export_to_zip

    data = tmp_path / "data"
    (data / "Default").mkdir(parents=True)
    for name in ("fingerprint.json", "chrome_persona.json", "geo_locale.json"):
        (data / name).write_text("{}", encoding="utf-8")
    (data / "Default" / "Cookies").write_text("x", encoding="utf-8")
    ok, zip_path = export_to_zip(Profile(name="alice"), str(data), str(tmp_path), False)
    assert ok
    names = set(zipfile.ZipFile(zip_path).namelist())
    assert {"data/fingerprint.json", "data/chrome_persona.json", "data/geo_locale.json"} <= names
    assert "data/Default/Cookies" not in names


def test_export_with_data_excludes_widevine_cdm(tmp_path):
    from src.models.profile import Profile
    from src.services.profile.transfer import export_to_zip

    data = tmp_path / "data"
    (data / "Default").mkdir(parents=True)
    (data / "Default" / "Cookies").write_text("keep-me", encoding="utf-8")
    wv = data / "WidevineCdm" / "4.10.3112.0" / "_platform_specific" / "mac_arm64"
    wv.mkdir(parents=True)
    (wv / "libwidevinecdm.dylib").write_bytes(b"proprietary-blob")
    (data / "WidevineCdm" / "4.10.3112.0" / "manifest.json").write_text("{}", encoding="utf-8")

    ok, zip_path = export_to_zip(
        Profile(name="alice", engine="chrome"), str(data), str(tmp_path), True
    )
    assert ok, zip_path
    names = set(zipfile.ZipFile(zip_path).namelist())
    assert "data/Default/Cookies" in names
    assert not any(n.startswith("data/WidevineCdm/") for n in names), names


def test_export_with_data_excludes_case_variant_widevine_cdm(tmp_path):
    from src.models.profile import Profile
    from src.services.profile.transfer import export_to_zip

    data = tmp_path / "data"
    cdm = data / "widevinecdm"
    cdm.mkdir(parents=True)
    (cdm / "libwidevinecdm.dylib").write_bytes(b"proprietary-blob")
    nested = data / "Default" / "widevinecdm"
    nested.mkdir(parents=True)
    (nested / "keep").write_bytes(b"profile data")

    ok, zip_path = export_to_zip(Profile(name="alice", engine="chrome"), str(data), str(tmp_path))
    assert ok, zip_path
    with zipfile.ZipFile(zip_path) as archive:
        assert "data/Default/widevinecdm/keep" in archive.namelist()
        assert "data/widevinecdm/libwidevinecdm.dylib" not in archive.namelist()


def test_import_from_zip_skips_root_widevine_cdm_in_both_modes(tmp_path):
    from src.core.config import PinnedStorageRoot, storage_root_identity
    from src.models.profile import Profile
    from src.services.profile.transfer import import_from_zip

    archive_path = tmp_path / "incoming.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("profile.json", json.dumps(Profile(name="alice", engine="chrome").to_dict()))
        zf.writestr(
            "data/WidevineCdm/9.9.9.9/_platform_specific/mac_arm64/libwidevinecdm.dylib", b"bad1"
        )
        zf.writestr("data/widevinecdm/9.9.9.9/manifest.json", b"bad2")
        zf.writestr("data/Default/WidevineCdm/keep", b"keep-nested")
        zf.writestr("data/Default/Cookies", b"cookie-bytes")

    # Non-pinned import
    dest_plain = tmp_path / "plain_data"
    dest_plain.mkdir()
    ok1, prof1 = import_from_zip(str(archive_path), str(dest_plain))
    assert ok1, prof1
    assert not (dest_plain / "alice" / "WidevineCdm").exists()
    assert not (dest_plain / "alice" / "widevinecdm").exists()
    assert (
        dest_plain / "alice" / "Default" / "WidevineCdm" / "keep"
    ).read_bytes() == b"keep-nested"
    assert (dest_plain / "alice" / "Default" / "Cookies").read_bytes() == b"cookie-bytes"

    # PinnedStorageRoot import
    dest_pinned = tmp_path / "pinned_data"
    dest_pinned.mkdir()
    with PinnedStorageRoot(
        dest_pinned, mount_check=lambda _p: None, identity_fn=storage_root_identity
    ) as pinned:
        ok2, prof2 = import_from_zip(str(archive_path), str(dest_pinned), pinned=pinned)
    assert ok2, prof2
    assert not (dest_pinned / "alice" / "WidevineCdm").exists()
    assert not (dest_pinned / "alice" / "widevinecdm").exists()
    assert (
        dest_pinned / "alice" / "Default" / "WidevineCdm" / "keep"
    ).read_bytes() == b"keep-nested"
    # Regular file directly at root WidevineCdm / widevinecdm must also be skipped,
    # while nested Default/WidevineCdm stays intact.
    file_archive = tmp_path / "incoming_file_collision.zip"
    with zipfile.ZipFile(file_archive, "w") as zf:
        zf.writestr("profile.json", json.dumps(Profile(name="bob", engine="chrome").to_dict()))
        zf.writestr("data/WidevineCdm", b"blocking-file")
        zf.writestr("data/widevinecdm", b"blocking-file-lower")
        zf.writestr("data/Default/WidevineCdm/keep", b"keep-nested-bob")
        zf.writestr("data/Default/Cookies", b"bob-cookies")

    ok3, prof3 = import_from_zip(str(file_archive), str(dest_plain))
    assert ok3, prof3
    assert not (dest_plain / "bob" / "WidevineCdm").exists()
    assert not (dest_plain / "bob" / "widevinecdm").exists()
    assert (
        dest_plain / "bob" / "Default" / "WidevineCdm" / "keep"
    ).read_bytes() == b"keep-nested-bob"
    assert (dest_plain / "bob" / "Default" / "Cookies").read_bytes() == b"bob-cookies"

    with PinnedStorageRoot(
        dest_pinned, mount_check=lambda _p: None, identity_fn=storage_root_identity
    ) as pinned:
        ok4, prof4 = import_from_zip(str(file_archive), str(dest_pinned), pinned=pinned)
    assert ok4, prof4
    assert not (dest_pinned / "bob" / "WidevineCdm").exists()
    assert not (dest_pinned / "bob" / "widevinecdm").exists()
    assert (
        dest_pinned / "bob" / "Default" / "WidevineCdm" / "keep"
    ).read_bytes() == b"keep-nested-bob"
    assert (dest_pinned / "bob" / "Default" / "Cookies").read_bytes() == b"bob-cookies"


def _make_camoufox_zip(path, name: str, *, core_version=None, files=None):
    from src.models.profile import Profile

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "profile.json",
            json.dumps(Profile(name=name, engine="camoufox", core_version=core_version).to_dict()),
        )
        for rel, content in (files or {}).items():
            zf.writestr(rel, content)
    return str(path)


def test_camoufox_import_rejects_pending_bound_mismatch_and_mixed_data(tmp_path, monkeypatch):
    from src.core import config
    from src.models.profile import Profile
    from src.services.profile import manager as pm_mod

    data = tmp_path / "data"
    store = tmp_path / "profiles.json"
    data.mkdir()
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data))
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(store))
    monkeypatch.setattr(config, "DATA_DIR", str(data))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))

    ini_158 = "[Compatibility]\nLastVersion=158.0.1-beta.41_1/1\n"
    ini_159 = "[Compatibility]\nLastVersion=159.0-beta.48_1/1\n"

    pm = pm_mod.ProfileManager()

    # 1. Pending migration overwrite refused (159-bound 158-INI ZIP -> 159-bound pending 158-INI target).
    pm.profiles["pend"] = Profile("pend", engine="camoufox", core_version="159.0-beta.48")
    pm._profile_instance_id["pend"] = "inst-pend"
    pm.save_profiles(strict=True)
    pend_dir = data / "pend"
    pend_dir.mkdir()
    (pend_dir / "compatibility.ini").write_text(ini_158)
    (pend_dir / "prefs.js").write_text("orig")
    z_pend = _make_camoufox_zip(
        tmp_path / "pend.zip",
        "pend",
        core_version="159.0-beta.48",
        files={"data/compatibility.ini": ini_158, "data/prefs.js": "new"},
    )
    ok, msg = pm.import_profile(z_pend, overwrite=True)
    assert not ok and "pending" in msg.lower()
    assert (pend_dir / "prefs.js").read_text() == "orig"
    assert pm._profile_instance_id["pend"] == "inst-pend"

    # 2. Bound-159 empty/identity-only target + incoming 158 native ZIP -> refused; identity & 159 succeed.
    pm.profiles["b159"] = Profile("b159", engine="camoufox", core_version="159.0-beta.48")
    pm.save_profiles(strict=True)
    b159_dir = data / "b159"
    b159_dir.mkdir()
    (b159_dir / "fingerprint.json").write_text("{}")
    z_b158 = _make_camoufox_zip(
        tmp_path / "b158.zip",
        "b159",
        core_version="159.0-beta.48",
        files={"data/compatibility.ini": ini_158, "data/prefs.js": "old"},
    )
    ok, msg = pm.import_profile(z_b158, overwrite=True)
    assert not ok and "does not match" in msg.lower()
    assert not (b159_dir / "compatibility.ini").exists()

    z_b_id = _make_camoufox_zip(
        tmp_path / "b_id.zip",
        "b159",
        core_version="159.0-beta.48",
        files={"data/fingerprint.json": '{"ok":1}', "data/tabs.json": "[]"},
    )
    assert pm.import_profile(z_b_id, overwrite=True)[0] is True

    z_b159 = _make_camoufox_zip(
        tmp_path / "b159.zip",
        "b159",
        core_version="159.0-beta.48",
        files={"data/compatibility.ini": ini_159, "data/prefs.js": "ok159"},
    )
    assert pm.import_profile(z_b159, overwrite=True)[0] is True

    # 3. Equal-binding mixed data: unbound 158 ZIP -> unbound 159 dir refused.
    pm.profiles["ub"] = Profile("ub", engine="camoufox", core_version=None)
    pm.save_profiles(strict=True)
    ub_dir = data / "ub"
    ub_dir.mkdir()
    (ub_dir / "compatibility.ini").write_text(ini_159)
    (ub_dir / "extra.txt").write_text("keep")
    z_ub158 = _make_camoufox_zip(
        tmp_path / "ub158.zip",
        "ub",
        core_version=None,
        files={"data/compatibility.ini": ini_158, "data/prefs.js": "mix"},
    )
    ok, msg = pm.import_profile(z_ub158, overwrite=True)
    assert not ok and "conflicts" in msg.lower()
    assert (ub_dir / "compatibility.ini").read_text() == ini_159
    assert (ub_dir / "extra.txt").read_text() == "keep"

    # 4. 159-bound pre-first-launch 158-INI ZIP -> 159-launched dir refused.
    z_mix_bound = _make_camoufox_zip(
        tmp_path / "mix_bound.zip",
        "b159",
        core_version="159.0-beta.48",
        files={"data/compatibility.ini": ini_158, "data/prefs.js": "mix"},
    )
    ok, _ = pm.import_profile(z_mix_bound, overwrite=True)
    assert not ok
    assert (b159_dir / "compatibility.ini").read_text() == ini_159

    # 5. Unknown-version browser data without compatibility.ini refused.
    z_unknown = _make_camoufox_zip(
        tmp_path / "unk.zip",
        "ub",
        core_version=None,
        files={"data/places.sqlite": "no-ini"},
    )
    ok, msg = pm.import_profile(z_unknown, overwrite=True)
    assert not ok and "invalid incoming" in msg.lower()

    # 6. IDENTITY_FILES (incl. chrome_persona.json) + tabs.json round-trip succeeds.
    z_roundtrip = _make_camoufox_zip(
        tmp_path / "rt.zip",
        "rt_ok",
        core_version=None,
        files={
            "data/fingerprint.json": "{}",
            "data/chrome_persona.json": "{}",
            "data/geo_locale.json": "{}",
            "data/tabs.json": "[]",
        },
    )
    assert pm.import_profile(z_roundtrip, overwrite=False)[0] is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink regression")
def test_import_profile_does_not_follow_destination_symlinks(tmp_path, monkeypatch):
    from src.core import config
    from src.models.profile import Profile
    from src.services.profile import manager as pm_mod

    data = tmp_path / "data"
    data.mkdir()
    store = tmp_path / "profiles.json"
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data))
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(store))
    monkeypatch.setattr(config, "DATA_DIR", str(data))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(pm_mod, "require_data_dir_mounted", lambda *_: None)

    outside = tmp_path / "outside"
    outside_dir = outside / "subdir"
    outside_dir.mkdir(parents=True)
    outside_file = outside / "victim.txt"
    outside_file.write_text("KEEP-ME", encoding="utf-8")

    pm = pm_mod.ProfileManager()
    pm.profiles["cr"] = Profile("cr", engine="chrome")
    pm.save_profiles(strict=True)
    cr_dir = data / "cr"
    cr_dir.mkdir()
    (cr_dir / "target.txt").symlink_to(outside_file)
    (cr_dir / "sub").symlink_to(outside_dir)

    z_path = tmp_path / "cr.zip"
    with zipfile.ZipFile(z_path, "w") as zf:
        zf.writestr(
            "profile.json",
            json.dumps(
                {
                    "name": "cr",
                    "engine": "chrome",
                    "os_type": "macos",
                    "has_data": True,
                }
            ),
        )
        zf.writestr("data/target.txt", "OVERWRITTEN")
        zf.writestr("data/sub/planted.txt", "PLANTED")

    ok, msg = pm.import_profile(z_path, overwrite=True)
    assert ok is True, msg
    assert outside_file.read_text(encoding="utf-8") == "KEEP-ME"
    assert not (outside_dir / "planted.txt").exists()
    assert not (cr_dir / "target.txt").is_symlink()
    assert (cr_dir / "target.txt").read_text(encoding="utf-8") == "OVERWRITTEN"
    assert not (cr_dir / "sub").is_symlink()
    assert (cr_dir / "sub" / "planted.txt").read_text(encoding="utf-8") == "PLANTED"


def test_import_profile_rejects_file_dir_collisions_and_walk_errors(tmp_path, monkeypatch):
    from src.core import config
    from src.models.profile import Profile
    from src.services.profile import manager as pm_mod

    data = tmp_path / "data"
    data.mkdir()
    store = tmp_path / "profiles.json"
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data))
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(store))
    monkeypatch.setattr(config, "DATA_DIR", str(data))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(pm_mod, "require_data_dir_mounted", lambda *_: None)

    pm = pm_mod.ProfileManager()
    pm.profiles["cr"] = Profile("cr", engine="chrome")
    pm.save_profiles(strict=True)
    cr_dir = data / "cr"
    ldb = cr_dir / "Local Storage" / "leveldb" / "data.ldb"
    ldb.parent.mkdir(parents=True)
    ldb.write_text("KEEP-LDB", encoding="utf-8")
    marker = cr_dir / "marker"
    marker.write_text("KEEP-MARKER", encoding="utf-8")

    # 1. ZIP regular file colliding with existing real directory.
    z_file_vs_dir = tmp_path / "file_vs_dir.zip"
    with zipfile.ZipFile(z_file_vs_dir, "w") as zf:
        zf.writestr(
            "profile.json",
            json.dumps({"name": "cr", "engine": "chrome", "os_type": "macos", "has_data": True}),
        )
        zf.writestr("data/Local Storage", "not-a-dir")
    ok, msg = pm.import_profile(z_file_vs_dir, overwrite=True)
    assert ok is False and "conflicts with directory" in msg
    assert ldb.read_text(encoding="utf-8") == "KEEP-LDB"

    # 2. ZIP directory colliding with existing real file.
    z_dir_vs_file = tmp_path / "dir_vs_file.zip"
    with zipfile.ZipFile(z_dir_vs_file, "w") as zf:
        zf.writestr(
            "profile.json",
            json.dumps({"name": "cr", "engine": "chrome", "os_type": "macos", "has_data": True}),
        )
        zf.writestr("data/marker/sub.txt", "inside-dir")
    ok, msg = pm.import_profile(z_dir_vs_file, overwrite=True)
    assert ok is False and "conflicts with file" in msg
    assert marker.read_text(encoding="utf-8") == "KEEP-MARKER"

    # 3. Directory-listing error inside extracted ZIP aborts import cleanly.
    z_walk_err = tmp_path / "walk_err.zip"
    with zipfile.ZipFile(z_walk_err, "w") as zf:
        zf.writestr(
            "profile.json",
            json.dumps({"name": "newcr", "engine": "chrome", "os_type": "macos", "has_data": True}),
        )
        zf.writestr("data/sub/ok.txt", "hello")

    real_walk = os.walk

    def _failing_walk(top, *args, onerror=None, **kwargs):
        if onerror is not None:
            onerror(OSError("EIO: unreadable directory"))
        return real_walk(top, *args, onerror=onerror, **kwargs)

    monkeypatch.setattr(pm_mod.os, "walk", _failing_walk)
    ok, msg = pm.import_profile(z_walk_err, overwrite=False)
    assert ok is False and "EIO" in msg
    assert "newcr" not in pm.profiles
    assert not (data / "newcr").exists()
