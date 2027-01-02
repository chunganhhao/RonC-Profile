import errno
import hashlib
import json
import os
import sys
import zipfile
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chrome_engine import fetch
from chrome_engine.release import Asset, Release
from src.services.browser import cores


@pytest.fixture(autouse=True)
def _isolate_primary_core_env(monkeypatch):
    for key in ("CORE_HOME", "CORE_BACKUP_HOME", "CHROME_HOME"):
        monkeypatch.delenv(f"RONCPROFILE_{key}", raising=False)


@pytest.fixture
def fixture_core(tmp_path, monkeypatch):
    archive = tmp_path / "fixture.zip"
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("chrome", b"not a real browser; installer fixture only")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    asset = Asset(archive.as_uri(), digest, archive.stat().st_size, "zip", "chrome")
    release = Release("fixture-1", {"test": asset})
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", str(tmp_path / "installed"))
    monkeypatch.setattr(cores, "RELEASES", {"fixture-1": release})
    monkeypatch.setattr(cores, "_host_asset", lambda *_: asset)
    monkeypatch.setattr(
        cores,
        "_camoufox_inventory",
        lambda: {"engine": "camoufox", "selected_version": "old", "installed": True},
    )
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    return release, asset


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_inventory_is_readonly_even_with_incomplete_stage(tmp_path, fixture_core, monkeypatch):
    monkeypatch.setattr(fetch, "installed_executable", lambda: None)
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    data = cores.inventory()
    assert data["activation_allowed"] is True
    assert data["cores"][0]["selected_version"] == "old"
    assert not any(c["staged"] for c in data["candidates"])
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before


def test_stage_is_separate_idempotent_and_never_activates(tmp_path, fixture_core):
    release, _ = fixture_core
    profiles = tmp_path / "production"
    profiles.mkdir()
    cookies = profiles / "cookies.sqlite"
    cookies.write_bytes(b"private fixture")
    before = cookies.read_bytes()
    result = cores.stage("chrome", release.version, confirm_download=True)
    assert result == {
        "engine": "chrome",
        "version": "fixture-1",
        "staged": True,
        "activated": False,
    }
    exe = fetch.installed_release(release, cores.staging_home() / "chrome")
    assert exe.is_file()
    mtime = exe.stat().st_mtime_ns
    assert cores.stage("chrome", release.version, confirm_download=True) == result
    assert exe.stat().st_mtime_ns == mtime
    assert cookies.read_bytes() == before
    assert not (tmp_path / "installed").exists()


@pytest.mark.parametrize(
    "engine,version,confirm",
    [("chrome", "fixture-1", False), ("chrome", "latest", True), ("../escape", "fixture-1", True)],
)
def test_unconfirmed_or_unapproved_rejected(tmp_path, fixture_core, engine, version, confirm):
    with pytest.raises(cores.CoreError):
        cores.stage(engine, version, confirm_download=confirm)
    assert not cores.staging_home().exists()


def test_mismatched_stack_rejected(tmp_path, fixture_core, monkeypatch):
    monkeypatch.setattr(cores, "_stack", lambda: {})
    with pytest.raises(cores.CoreError, match="Runtime libraries"):
        cores.stage("chrome", "fixture-1", confirm_download=True)
    assert not cores.staging_home().exists()


def test_busy_stage_rejected(fixture_core):
    cores._STAGE_LOCK.acquire()
    try:
        with pytest.raises(cores.CoreError, match="already running"):
            cores.stage("chrome", "fixture-1", confirm_download=True)
    finally:
        cores._STAGE_LOCK.release()


def test_profile_directory_cannot_be_staging(fixture_core, monkeypatch):
    from src.core import config

    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(Path(config.DATA_DIR) / "cores"))
    with pytest.raises(cores.CoreError, match="separate"):
        cores.stage("chrome", "fixture-1", confirm_download=True)


def test_checksum_failure_leaves_no_install(fixture_core, monkeypatch):
    release, asset = fixture_core
    bad = Release(
        release.version,
        {"test": Asset(asset.url, "0" * 64, asset.size, asset.kind, asset.executable)},
    )
    monkeypatch.setattr(cores, "RELEASES", {bad.version: bad})
    monkeypatch.setattr(cores, "_host_asset", lambda *_: bad.assets["test"])
    with pytest.raises(fetch.FetchError, match="Checksum mismatch"):
        cores.stage("chrome", bad.version, confirm_download=True)
    assert fetch.installed_release(bad, cores.staging_home() / "chrome") is None
    assert not list(cores.staging_home().rglob("*.part"))


def test_marker_escape_or_wrong_hash_is_not_installed(tmp_path, fixture_core):
    release, asset = fixture_core
    root = tmp_path / release.version
    root.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("no")
    marker = root / fetch.MARKER
    for data in [
        [],
        {"version": release.version, "sha256": asset.sha256, "executable": "../outside"},
        {"version": release.version, "sha256": "wrong", "executable": "../outside"},
    ]:
        marker.write_text(json.dumps(data))
        assert fetch.installed_release(release, tmp_path) is None


def test_camoufox_inventory_does_not_use_mutable_resolver(tmp_path, monkeypatch):
    from camoucat import multiversion, pkgman

    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    config = tmp_path / "config.json"
    config.write_text("{}")
    monkeypatch.setattr(multiversion, "CONFIG_FILE", config)
    monkeypatch.setattr(multiversion, "BROWSERS_DIR", tmp_path / "browsers")
    monkeypatch.setattr(multiversion, "list_installed", lambda: [])
    monkeypatch.setattr(multiversion, "get_active_path", lambda: pytest.fail("mutable resolver"))
    monkeypatch.setattr(
        pkgman, "camoucat_path", lambda *_: pytest.fail("download/cleanup resolver")
    )
    monkeypatch.setattr(cores, "_camoufox_cache_dirs", lambda: (tmp_path, tmp_path / "legacy"))
    monkeypatch.delenv("CAMOUCAT_EXECUTABLE_PATH", raising=False)
    monkeypatch.delenv("CAMOUFOX_EXECUTABLE_PATH", raising=False)
    before = config.stat().st_mtime_ns
    assert cores._camoufox_inventory()["installed"] is False
    assert config.read_text() == "{}"
    assert config.stat().st_mtime_ns == before


def test_api_auth_confirmation_and_activation_block(tmp_path, monkeypatch, fixture_core):
    from src.api import app
    from src.core.container import Container

    monkeypatch.setattr(app, "API_TOKEN", "x" * 32)
    # require_token reads its own module constant.
    from src.api import auth

    monkeypatch.setattr(auth, "API_TOKEN", "x" * 32)
    monkeypatch.setattr(fetch, "installed_executable", lambda: None)
    client = TestClient(app.create_app(Container()))
    assert client.get("/api/v1/cores").status_code == 401
    headers = {"Authorization": "Bearer " + "x" * 32}
    assert client.get("/api/v1/cores", headers=headers).status_code == 200
    assert (
        client.post(
            "/api/v1/cores/stage",
            headers=headers,
            json={"engine": "chrome", "version": "fixture-1"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/api/v1/cores/stage",
            headers=headers,
            json={"engine": "chrome", "version": "fixture-1", "url": "https://evil"},
        ).status_code
        == 422
    )
    assert client.post("/api/v1/cores/activate", headers=headers).status_code == 422
    assert not cores.staging_home().exists()


@pytest.mark.parametrize("where", ["engine", "version"])
def test_stage_rejects_symlink_into_profiles(tmp_path, fixture_core, monkeypatch, where):
    from src.core import config

    protected = tmp_path / "profiles"
    protected.mkdir()
    sentinel = protected / "session.fixture"
    sentinel.write_bytes(b"unchanged")
    monkeypatch.setattr(config, "DATA_DIR", str(protected))
    home = cores.staging_home()
    home.mkdir()
    if where == "engine":
        (home / "chrome").symlink_to(protected, target_is_directory=True)
    else:
        (home / "chrome").mkdir()
        (home / "chrome" / "fixture-1").symlink_to(protected, target_is_directory=True)
    with pytest.raises(cores.CoreError, match="symbolic links"):
        cores.stage("chrome", "fixture-1", confirm_download=True)
    assert sorted(p.name for p in protected.iterdir()) == ["session.fixture"]
    assert sentinel.read_bytes() == b"unchanged"


def test_stage_cannot_alias_active_cache(tmp_path, fixture_core, monkeypatch):
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path))
    with pytest.raises(cores.CoreError, match="active core caches"):
        cores.stage("chrome", "fixture-1", confirm_download=True)
    assert not (tmp_path / "installed").exists()


def test_api_checksum_failure_is_actionable(tmp_path, fixture_core, monkeypatch):
    from fastapi import FastAPI

    from src.api.routes.cores import router

    release, asset = fixture_core
    bad_asset = Asset(asset.url, "0" * 64, asset.size, asset.kind, asset.executable)
    monkeypatch.setattr(cores, "_host_asset", lambda *_: bad_asset)
    api = FastAPI()
    api.include_router(router)
    response = TestClient(api).post(
        "/cores/stage",
        json={"engine": "chrome", "version": release.version, "confirm_download": True},
    )
    assert response.status_code == 409
    assert "Checksum mismatch" in response.json()["detail"]
    assert fetch.installed_release(release, cores.staging_home() / "chrome") is None


@pytest.fixture
def apply_fixture(tmp_path, monkeypatch):
    from src.core import config, container
    from src.services.browser.launcher import BrowserLauncher
    from src.services.profile import manager

    data = tmp_path / "data"
    monkeypatch.setattr(manager, "DATA_DIR", str(data))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(config, "DATA_DIR", str(data))
    monkeypatch.setattr(config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(container, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(tmp_path / "backups"))
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", str(tmp_path / "installed"))
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    old = tmp_path / "old-browser"
    old.write_bytes(b"old executable fixture")
    monkeypatch.setattr(fetch, "installed_executable", lambda *_: old)
    pm = manager.ProfileManager()
    assert pm.add_profile("qa", "None", "macos", engine="chrome")
    source = data / "qa"
    source.mkdir(exist_ok=True)
    (source / "session.fixture").write_bytes(b"synthetic cookies and session")
    (source / "persona.json").write_text('{"seed":123}')
    archive = tmp_path / "next.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("chrome", b"new executable fixture")
    asset = Asset(
        archive.as_uri(),
        hashlib.sha256(archive.read_bytes()).hexdigest(),
        archive.stat().st_size,
        "zip",
        "chrome",
    )
    release = Release("999.0.0.1", {"test": asset})
    default_rel = Release("148.0.7778.215", {"test": asset})
    monkeypatch.setattr("chrome_engine.release.default_version", lambda host=None: "148.0.7778.215")
    monkeypatch.setattr(
        cores, "RELEASES", {release.version: release, default_rel.version: default_rel}
    )
    monkeypatch.setattr(cores, "_host_asset", lambda *_: asset)
    cores.stage("chrome", release.version, confirm_download=True)
    return pm, BrowserLauncher(), source, release


def apply_call(fixture, **kwargs):
    pm, bl, source, release = fixture
    return cores.backup_and_apply(
        pm, bl, "qa", "chrome", release.version, confirm_backup=True, confirm_apply=True, **kwargs
    )


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_backed_up_apply_only_changes_future_binding(apply_fixture, tmp_path):
    from src.services.profile import manager

    pm, bl, source, release = apply_fixture
    before = {p.name: p.read_bytes() for p in source.iterdir()}
    result = apply_call(apply_fixture)
    assert (
        result["applied"] and not result["browser_started"] and not result["profile_data_changed"]
    )
    assert {p.name: p.read_bytes() for p in source.iterdir()} == before
    backup = Path(result["backup_path"])
    assert backup.stat().st_mode & 0o777 == 0o600
    assert backup.parent.stat().st_mode & 0o777 == 0o700
    with zipfile.ZipFile(backup) as z:
        assert z.read("data/session.fixture") == before["session.fixture"]
        assert json.loads(z.read("profile.json"))["core_version"] is None
    assert json.loads((backup.parent / "recovery.json").read_text())["previous_executable"]
    assert pm.profiles["qa"].core_version == release.version
    assert manager.ProfileManager().profiles["qa"].core_version == release.version
    from src.services.browser.process import runner_command

    assert runner_command(pm.profiles["qa"])[-1] == release.version
    assert not bl.running_profile_names()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
@pytest.mark.parametrize("dirname", ["WidevineCdm", "widevinecdm"])
def test_backup_and_apply_excludes_root_widevine_cdm_without_removing_it(apply_fixture, dirname):
    _, _, source, _ = apply_fixture
    cdm = source / dirname / "libwidevinecdm.dylib"
    cdm.parent.mkdir()
    cdm.write_bytes(b"local Widevine fixture")
    nested = source / "Default" / dirname / "keep"
    nested.parent.mkdir(parents=True)
    nested.write_bytes(b"profile data")

    result = apply_call(apply_fixture)
    assert result["applied"]
    assert cdm.read_bytes() == b"local Widevine fixture"
    with zipfile.ZipFile(result["backup_path"]) as archive:
        assert f"data/{dirname}/{cdm.name}" not in archive.namelist()
        assert archive.read(f"data/Default/{dirname}/keep") == b"profile data"


@pytest.mark.parametrize("backup,apply", [(False, False), (True, False), (False, True)])
def test_apply_needs_both_confirmations(apply_fixture, tmp_path, backup, apply):
    pm, bl, source, release = apply_fixture
    with pytest.raises(cores.CoreError, match="Separate"):
        cores.backup_and_apply(
            pm, bl, "qa", "chrome", release.version, confirm_backup=backup, confirm_apply=apply
        )
    assert pm.profiles["qa"].core_version is None
    assert not (tmp_path / "backups").exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
@pytest.mark.parametrize("artifact", [".parentlock", "SingletonLock"])
def test_apply_refuses_native_browser_lock(apply_fixture, tmp_path, artifact):
    pm, bl, source, release = apply_fixture
    (source / artifact).write_text("held or stale: never remove")
    with pytest.raises((cores.CoreError, RuntimeError), match="[Bb]rowser lock"):
        apply_call(apply_fixture)
    assert (source / artifact).exists()
    assert pm.profiles["qa"].core_version is None
    assert not (tmp_path / "backups").exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_apply_refuses_running_or_busy_profile(apply_fixture, tmp_path):
    from src.services.browser.launcher import ProfileBusyError

    pm, bl, source, release = apply_fixture
    with bl.exclusive("qa"), pytest.raises(ProfileBusyError):
        apply_call(apply_fixture)
    assert not (tmp_path / "backups").exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_apply_refuses_shared_process_lease(apply_fixture, tmp_path):
    from src.services.browser.lease import profile_lease

    pm, bl, source, release = apply_fixture
    with profile_lease(source), pytest.raises(OSError):
        apply_call(apply_fixture)
    assert pm.profiles["qa"].core_version is None
    assert not (tmp_path / "backups").exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_apply_rolls_back_binding_when_persistence_fails(apply_fixture, tmp_path, monkeypatch):
    from src.services.profile import manager

    pm, bl, source, release = apply_fixture
    original = Path(manager.PROFILES_FILE).read_bytes()

    def fail(*_):
        raise OSError("disk full")

    monkeypatch.setattr(manager, "_replace", fail)
    with pytest.raises(OSError, match="disk full"):
        apply_call(apply_fixture)
    assert pm.profiles["qa"].core_version is None
    assert Path(manager.PROFILES_FILE).read_bytes() == original
    assert list((tmp_path / "backups").rglob("*.zip"))  # recovery retained


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_apply_refuses_changed_metadata_from_other_process(apply_fixture, tmp_path):
    from src.services.profile import manager

    pm, bl, source, release = apply_fixture
    other = manager.ProfileManager()
    other.profiles["qa"].notes = "concurrent edit"
    other.save_profiles(strict=True)
    before = Path(manager.PROFILES_FILE).read_bytes()
    with pytest.raises(RuntimeError, match="another process"):
        apply_call(apply_fixture)
    assert pm.profiles["qa"].core_version is None
    assert Path(manager.PROFILES_FILE).read_bytes() == before


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_apply_refuses_downgrade_or_different_engine(apply_fixture, tmp_path):
    pm, bl, source, release = apply_fixture
    pm.profiles["qa"].engine = "camoufox"
    with pytest.raises(cores.CoreError, match="Cross-engine"):
        apply_call(apply_fixture)
    pm.profiles["qa"].engine = "chrome"
    pm.profiles["qa"].core_version = "1000.0.0.1"
    # Missing previous bound binary fails closed even before comparing downgrade.
    with pytest.raises(cores.CoreError):
        apply_call(apply_fixture)
    assert not (tmp_path / "backups").exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_apply_refuses_symlinked_profile_content(apply_fixture, tmp_path):
    pm, bl, source, release = apply_fixture
    (source / "outside").symlink_to(tmp_path / "secret")
    with pytest.raises(cores.CoreError, match="symbolic links"):
        apply_call(apply_fixture)
    assert not (tmp_path / "backups").exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_binding_survives_edit_rename_and_export_import(apply_fixture, tmp_path):
    from src.services.profile.transfer import export_to_zip, import_from_zip

    pm, bl, source, release = apply_fixture
    apply_call(apply_fixture)
    assert pm.update_profile("qa", "renamed", "None", "macos")
    assert pm.profiles["renamed"].core_version == release.version
    export = tmp_path / "export"
    export.mkdir()
    ok, path = export_to_zip(pm.profiles["renamed"], str(source.parent / "renamed"), str(export))
    assert ok
    ok, profile = import_from_zip(path, str(tmp_path / "imported"))
    assert ok and profile.core_version == release.version


def test_missing_bound_core_does_not_touch_fingerprint_or_download(tmp_path, monkeypatch):
    import asyncio

    from chrome_engine import runner as chrome_runner
    from src.services.browser import runner

    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "missing"))
    monkeypatch.setattr(
        runner,
        "load_or_create",
        lambda *_, **__: pytest.fail("identity mutation before validation"),
    )
    monkeypatch.setattr(fetch, "install", lambda *_: pytest.fail("silent core fallback/download"))
    assert (
        asyncio.run(runner.run_browser("qa", "None", "macos", core_version=cores.CAMOUFOX_VERSION))
        == 1
    )
    assert (
        asyncio.run(chrome_runner.run_browser("qa", "None", "macos", core_version="unapproved"))
        == 1
    )
    assert not (tmp_path / "missing").exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_stale_normal_save_cannot_erase_applied_core(apply_fixture):
    from src.services.profile import manager

    pm, bl, source, release = apply_fixture
    stale = manager.ProfileManager()
    old_reference = stale.profiles["qa"]
    apply_call(apply_fixture)
    stale.profiles["qa"].notes = "stale edit"
    with pytest.raises(manager.ProfileStoreChangedError, match="another process"):
        stale.save_profiles()
    assert stale.profiles["qa"].core_version == release.version
    assert manager.ProfileManager().profiles["qa"].core_version == release.version
    assert old_reference.core_version is None
    assert cores.launch_binding("qa", "chrome") == release.version


def test_launch_binding_retries_busy_profile_store(tmp_path, monkeypatch):
    from src.core import config
    from src.services.browser import lease

    path = tmp_path / "profiles.json"
    path.write_text('{"qa": {"engine": "chrome", "core_version": "approved"}}', encoding="utf-8")
    monkeypatch.setattr(config, "PROFILES_FILE", str(path))
    real_lease = lease.profile_lease
    attempts = []

    @contextmanager
    def initially_busy(target):
        attempts.append(target)
        if len(attempts) == 1:
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        with real_lease(target):
            yield

    monkeypatch.setattr(lease, "profile_lease", initially_busy)
    assert cores.launch_binding("qa", "chrome") == "approved"
    assert attempts == [path, path]


def test_busy_store_retry_does_not_block_an_unrelated_store(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from src.services.browser import lease

    busy = tmp_path / "profiles.json"
    other = tmp_path / "proxies.json"
    real_lease = lease.profile_lease
    real_monotonic = lease.time.monotonic
    retrying = False

    @contextmanager
    def initially_busy(path):
        if path == busy and not retrying:
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        with real_lease(path):
            yield

    def use_other_store():
        with lease.store_lease(other):
            return True

    with ThreadPoolExecutor(max_workers=1) as pool:

        def during_retry(_delay):
            nonlocal retrying
            assert pool.submit(use_other_store).result(timeout=2)
            retrying = True

        monkeypatch.setattr(lease, "profile_lease", initially_busy)
        monkeypatch.setattr(
            lease, "time", SimpleNamespace(monotonic=real_monotonic, sleep=during_retry)
        )
        with lease.store_lease(busy, timeout=5):
            assert retrying


def test_chrome_runner_reports_busy_profile_store_after_timeout(tmp_path, monkeypatch, capsys):
    import asyncio
    from types import SimpleNamespace

    from chrome_engine import runner
    from src.core import config, strings
    from src.services.browser import lease

    path = tmp_path / "profiles.json"
    real_lease = lease.profile_lease
    attempts = []
    times = iter((0.0, 0.0, 1.0, 1.0, 5.0))

    @contextmanager
    def busy_store(target):
        if target == path:
            attempts.append(target)
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        with real_lease(target):
            yield

    monkeypatch.setattr(config, "PROFILES_FILE", str(path))
    monkeypatch.setattr(runner, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(runner, "watch_launcher", lambda *_: None)
    monkeypatch.setattr(runner, "run_browser", lambda *_: pytest.fail("browser must not start"))
    monkeypatch.setattr(lease, "profile_lease", busy_store)
    monkeypatch.setattr(
        lease, "time", SimpleNamespace(monotonic=lambda: next(times), sleep=lambda _: None)
    )
    monkeypatch.setattr(strings, "_ACTIVE", strings.STRINGS["vi"])

    assert asyncio.run(runner._async_main(["qa", "None", "macos"])) == 1
    assert attempts == [path, path]
    (message,) = [
        line for line in capsys.readouterr().out.splitlines() if line.startswith("LAUNCH_FAILED:")
    ]
    assert message == ("LAUNCH_FAILED: Kho profile đang bận. Hãy thử lại sau giây lát.")


def test_timed_store_lease_expires_while_another_thread_owns_mutex(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from src.services.browser import lease

    path = tmp_path / "profiles.json"

    def try_timed_lease():
        with pytest.raises(lease.StoreLeaseTimeout), lease.store_lease(path, timeout=0.02):
            pytest.fail("a second thread acquired the store lease")

    with ThreadPoolExecutor(max_workers=1) as pool, lease.store_lease(path):
        pool.submit(try_timed_lease).result(timeout=2)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_stale_rename_rejected_before_moving_data(apply_fixture):
    from src.services.profile import manager

    pm, bl, source, release = apply_fixture
    stale = manager.ProfileManager()
    apply_call(apply_fixture)
    with pytest.raises(manager.ProfileStoreChangedError):
        stale.update_profile("qa", "moved", "None", "macos")
    assert source.exists() and not source.with_name("moved").exists()
    assert stale.profiles["qa"].core_version == release.version


def test_corrupt_existing_binding_store_fails_before_browser_mutation(tmp_path, monkeypatch):
    import asyncio

    from chrome_engine import runner as chrome_runner
    from src.core import config
    from src.services.browser import runner

    store = tmp_path / "profiles.json"
    store.write_text("{invalid json")
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(runner, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(chrome_runner, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(runner, "load_or_create", lambda *_, **__: pytest.fail("identity mutation"))
    monkeypatch.setattr(fetch, "install", lambda *_: pytest.fail("fallback download"))
    monkeypatch.setattr(runner, "_setup_signals", lambda *_: None)
    monkeypatch.setattr("sys.argv", ["runner", "qa", "None", "macos"])
    assert asyncio.run(runner._async_main()) == 1
    assert asyncio.run(chrome_runner._async_main(["qa", "None", "macos"])) == 1
    assert not (tmp_path / "data").exists()


@pytest.mark.skipif(__import__("os").name == "nt", reason="POSIX record lock test")
def test_firefox_persistent_lock_allows_stopped_and_refuses_held(tmp_path):
    import subprocess
    import sys

    from src.services.browser.lease import native_profile_guard

    lock = tmp_path / ".parentlock"
    lock.write_bytes(b"unchanged lock content")
    before = lock.read_bytes()
    code = 'import fcntl,sys; f=open(sys.argv[1],"r+"); fcntl.lockf(f,fcntl.LOCK_EX|fcntl.LOCK_NB)'
    with native_profile_guard(tmp_path, "camoufox"):
        child = subprocess.run([sys.executable, "-c", code, str(lock)], capture_output=True)
        assert child.returncode != 0
    assert lock.read_bytes() == before
    child = subprocess.run([sys.executable, "-c", code, str(lock)], capture_output=True)
    assert child.returncode == 0


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_backup_excludes_persistent_native_lock_without_removing_it(
    apply_fixture, tmp_path, monkeypatch
):
    pm, bl, source, release = apply_fixture
    pm.profiles["qa"].engine = "camoufox"
    (source / "compatibility.ini").write_text(
        "[Compatibility]\nLastVersion=158.0.1-beta.41_1/1\n", encoding="utf-8"
    )
    old_browser = tmp_path / "old-browser"
    old_browser.write_bytes(b"old-bin")
    monkeypatch.setattr(cores, "approved", lambda *_: release)
    monkeypatch.setattr(
        cores,
        "resolve_camoufox_executable",
        lambda **_kw: (old_browser, "158.0.1-beta.41"),
    )
    original = cores.bound_executable("chrome", release.version)
    monkeypatch.setattr(cores, "bound_executable", lambda *_: original)
    lock = source / ".parentlock"
    lock.write_bytes(b"original native lock")
    result = cores.backup_and_apply(
        pm, bl, "qa", "camoufox", release.version, confirm_backup=True, confirm_apply=True
    )
    assert result["applied"]
    assert lock.read_bytes() == b"original native lock"
    with zipfile.ZipFile(result["backup_path"]) as archive:
        assert "data/.parentlock" not in archive.namelist()
        assert archive.read("data/session.fixture") == b"synthetic cookies and session"


def test_store_lease_spans_filesystem_rename_transaction(apply_fixture, monkeypatch):
    from src.services.browser.lease import profile_lease
    from src.services.profile import manager

    pm, bl, source, release = apply_fixture
    original_save = pm.save_profiles

    def guarded_save(*args, **kwargs):
        # A different OS-lock holder cannot enter between rename and commit.
        with pytest.raises(OSError), profile_lease(Path(manager.PROFILES_FILE)):
            pytest.fail("store lease missing across filesystem mutation")
        return original_save(*args, **kwargs)

    monkeypatch.setattr(pm, "save_profiles", guarded_save)
    assert pm.update_profile("qa", "renamed", "None", "macos")
    disk = manager.ProfileManager()
    assert "renamed" in disk.profiles
    assert source.with_name("renamed").exists() and not source.exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_crlf_store_load_edit_and_apply_is_not_stale(apply_fixture):
    from src.services.profile import manager

    pm, bl, source, release = apply_fixture
    path = Path(manager.PROFILES_FILE)
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    fresh = manager.ProfileManager()
    assert fresh.update_profile("qa", "qa", "None", "macos", notes="first edit")
    assert fresh.update_profile("qa", "qa", "None", "macos", notes="second edit")
    assert cores.backup_and_apply(
        fresh, bl, "qa", "chrome", release.version, confirm_backup=True, confirm_apply=True
    )["applied"]
    assert manager.ProfileManager().profiles["qa"].core_version == release.version


def test_failed_prepare_never_publishes_ready_marker(tmp_path, fixture_core):
    release, asset = fixture_core

    def fail(*_):
        raise OSError("prepare failed")

    with pytest.raises(OSError, match="prepare failed"):
        fetch.install_release(release, asset, tmp_path / "prepare", prepare=fail)
    assert fetch.installed_release(release, tmp_path / "prepare") is None
    assert not list((tmp_path / "prepare").glob(".*"))


def test_generic_lease_windows_mode_does_not_reject_synthetic_0777(tmp_path, monkeypatch):
    # Exercise the platform-specific mode decision without invoking Win32 locks.
    import ast
    import inspect

    from src.services.browser import lease

    source = inspect.getsource(lease._lease_file)
    condition = next(
        n.test
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.If) and "root.is_symlink" in ast.unparse(n.test)
    )
    import types

    fake_root = types.SimpleNamespace(
        is_symlink=lambda: False, stat=lambda: types.SimpleNamespace(st_mode=0o777)
    )
    assert (
        eval(
            compile(ast.Expression(condition), "<lease-mode>", "eval"),
            {"root": fake_root, "os": types.SimpleNamespace(name="nt")},
        )
        is False
    )
    assert eval(
        compile(ast.Expression(condition), "<lease-mode>", "eval"),
        {"root": fake_root, "os": types.SimpleNamespace(name="posix")},
    )


def test_windows_apply_fails_closed_before_backup_or_profile_access(monkeypatch):
    import types

    monkeypatch.setattr(cores, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        cores,
        "bound_executable",
        lambda *_: pytest.fail("must not access core/profile before ACL guard"),
    )
    with pytest.raises(cores.CoreError, match="ACL verification"):
        cores.backup_and_apply(
            None, None, "unused", "chrome", "unused", confirm_backup=True, confirm_apply=True
        )


def test_unsupported_host_disables_candidates_without_losing_inventory(tmp_path, monkeypatch):
    from chrome_engine.release import UnsupportedPlatformError

    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "missing"))
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", str(tmp_path / "installed"))
    monkeypatch.setattr(
        cores,
        "_camoufox_inventory",
        lambda: {"engine": "camoufox", "selected_version": "existing", "installed": True},
    )

    def unsupported():
        raise UnsupportedPlatformError("unsupported host fixture")

    monkeypatch.setattr(cores, "host_platform", unsupported)
    data = cores.inventory()
    assert data["cores"][0]["installed"]
    assert not any(c["can_stage"] for c in data["candidates"])
    with pytest.raises(cores.CoreError, match="unsupported host"):
        cores.stage("chrome", "148.0.7778.215", confirm_download=True)
    assert not (tmp_path / "missing").exists()


def test_external_storage_root_selected_when_mounted_and_writable(tmp_path, monkeypatch):
    monkeypatch.delenv("FOXPROFILE_CORE_HOME", raising=False)
    monkeypatch.delenv("FOXPROFILE_CORE_BACKUP_HOME", raising=False)
    monkeypatch.delenv("FOXPROFILE_CHROME_HOME", raising=False)
    ext_volume = tmp_path / "KINGSTON"
    ext_volume.mkdir()
    ext_root = ext_volume / "RonC-Profile-Storage"
    monkeypatch.setattr(cores, "EXTERNAL_STORAGE_ROOT", ext_root)
    assert cores.staging_home() == ext_root / "core-staging"
    assert cores.backup_home() == ext_root / "core-backups"

    unmounted = tmp_path / "NO_DRIVE" / "RonC-Profile-Storage"
    monkeypatch.setattr(cores, "EXTERNAL_STORAGE_ROOT", unmounted)
    assert cores.staging_home() == fetch.engine_home().parent / "core-staging"
    assert cores.backup_home() == fetch.engine_home().parent / "core-backups"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_prune_unused_removes_superseded_backups_and_unbound_cores(
    apply_fixture, tmp_path, monkeypatch
):
    pm, bl, source, release1 = apply_fixture

    def make_release(ver: str) -> Release:
        zpath = tmp_path / f"archive-{ver}.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("chrome", f"binary-{ver}".encode())
        asset = Asset(
            zpath.as_uri(),
            hashlib.sha256(zpath.read_bytes()).hexdigest(),
            zpath.stat().st_size,
            "zip",
            "chrome",
        )
        return Release(ver, {"test": asset})

    release2 = make_release("999.0.0.2")
    release3 = make_release("999.0.0.3")
    release_unused = make_release("999.0.0.4")
    all_releases = {r.version: r for r in (release1, release2, release3, release_unused)}
    monkeypatch.setattr(cores, "RELEASES", all_releases)
    monkeypatch.setattr(cores, "_host_asset", lambda _eng, rel: next(iter(rel.assets.values())))

    for rel in (release2, release3, release_unused):
        cores.stage("chrome", rel.version, confirm_download=True)

    # Upgrade path: default -> 999.0.0.1 -> 999.0.0.2 -> 999.0.0.3
    for rel in (release1, release2, release3):
        res = cores.backup_and_apply(
            pm, bl, "qa", "chrome", rel.version, confirm_backup=True, confirm_apply=True
        )
        assert res["applied"]

    with pytest.raises(cores.CoreError, match="Explicit prune confirmation"):
        cores.prune_unused(pm, bl, confirm_prune=False)

    with bl.exclusive("qa"), pytest.raises(cores.CoreError, match="Stop all running"):
        cores.prune_unused(pm, bl, confirm_prune=True)

    pruned = cores.prune_unused(pm, bl, confirm_prune=True)
    assert pruned["pruned"] is True
    assert pruned["removed_backups"] == 2
    assert set(pruned["removed_cores"]) == {"chrome:999.0.0.1", "chrome:999.0.0.4"}
    assert pruned["freed_bytes"] > 0

    # Active bound core (999.0.0.3) and rollback core of kept latest backup (999.0.0.2) remain
    assert (cores.staging_home() / "chrome" / "999.0.0.3").is_dir()
    assert (cores.staging_home() / "chrome" / "999.0.0.2").is_dir()
    assert not (cores.staging_home() / "chrome" / "999.0.0.1").exists()
    assert not (cores.staging_home() / "chrome" / "999.0.0.1.lock").exists()
    assert not (cores.staging_home() / "chrome" / "999.0.0.4").exists()
    assert not (cores.staging_home() / "chrome" / "999.0.0.4.lock").exists()
    remaining_backups = [p for p in cores.backup_home().iterdir() if p.name.startswith("core-")]
    assert len(remaining_backups) == 1


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_prune_refuses_corrupt_backup_without_deleting_anything(apply_fixture, tmp_path):
    pm, bl, source, release = apply_fixture
    apply_call(apply_fixture)
    corrupt = cores.backup_home() / "core-corrupt"
    corrupt.mkdir(parents=True)
    for bad_manifest in ("{bad json", "[]", '{"engine": "chrome"}'):
        (corrupt / "recovery.json").write_text(bad_manifest)
        with pytest.raises(cores.CoreError, match="unreadable snapshot"):
            cores.prune_unused(pm, bl, confirm_prune=True)
    assert (cores.staging_home() / "chrome" / release.version).is_dir()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_prune_rejects_corrupt_payload_and_preserves_all_recovery(apply_fixture):
    import shutil
    import struct

    pm, bl, _, release = apply_fixture
    apply_call(apply_fixture)
    latest = next(cores.backup_home().glob("core-*"))
    older = cores.backup_home() / "core-older"
    shutil.copytree(latest, older)
    meta = json.loads((older / "recovery.json").read_text())
    meta["created_at"] = "2000-01-01T00:00:00+00:00"
    (older / "recovery.json").write_text(json.dumps(meta))
    archive = next(latest.glob("*.zip"))
    with zipfile.ZipFile(archive) as zf:
        members = {name: zf.read(name) for name in zf.namelist()}
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    with zipfile.ZipFile(archive) as zf:
        offset = zf.getinfo("data/session.fixture").header_offset
    raw = bytearray(archive.read_bytes())
    name_len, extra_len = struct.unpack_from("<HH", raw, offset + 26)
    raw[offset + 30 + name_len + extra_len] ^= 1
    archive.write_bytes(raw)
    with zipfile.ZipFile(archive) as zf:
        assert zf.testzip() == "data/session.fixture"
        assert json.loads(zf.read("profile.json"))["name"] == "qa"
    unused = cores.staging_home() / "chrome" / "unused-rollback"
    unused.mkdir()
    (unused / "chrome").write_bytes(b"synthetic rollback core")
    before = {
        p: p.read_bytes()
        for root in (cores.backup_home(), cores.staging_home())
        for p in root.rglob("*")
        if p.is_file()
    }
    with pytest.raises(cores.CoreError, match="unreadable snapshot"):
        cores.prune_unused(pm, bl, confirm_prune=True)
    assert all(p.is_file() and p.read_bytes() == data for p, data in before.items())
    assert (cores.staging_home() / "chrome" / release.version).is_dir()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
@pytest.mark.parametrize("operation", ["stage", "prune"])
def test_storage_operations_refuse_other_process_lease(apply_fixture, operation, tmp_path):
    import os
    import subprocess
    import sys

    pm, bl, _, release = apply_fixture
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            """
import sys
from src.services.browser.lease import profile_lease
with profile_lease(sys.argv[1]):
    print('locked', flush=True)
    sys.stdin.read()
""",
            str(cores.staging_home()),
        ],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "locked"
        before = {p: p.read_bytes() for p in cores.staging_home().rglob("*") if p.is_file()}
        with pytest.raises(BlockingIOError):
            if operation == "stage":
                cores.stage("chrome", release.version, confirm_download=True)
            else:
                cores.prune_unused(pm, bl, confirm_prune=True)
        assert all(p.is_file() and p.read_bytes() == data for p, data in before.items())
    finally:
        child.communicate(timeout=10)
    # Both the process-local and storage leases are released after rejection.
    assert cores.stage("chrome", release.version, confirm_download=True)["staged"]
    assert cores.prune_unused(pm, bl, confirm_prune=True)["pruned"]


@pytest.mark.skipif(sys.platform == "win32", reason="macOS /Volumes mount guard needs POSIX paths")
def test_cores_api_unmounted_external_volume_get_200_and_stage_409(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from chrome_engine import fetch as chrome_fetch
    from chrome_engine import release as chrome_release
    from src.api.app import create_app
    from src.core import config as app_config
    from src.core.container import Container
    from src.services.profile import manager as pm_mod

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    missing = Path("/Volumes/NONEXISTENT_CODEX_S8_TEST_VOL")
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", str(missing / "chrome"))
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(missing / "camoufox"))
    monkeypatch.setattr(app_config.sys, "platform", "darwin")
    monkeypatch.setattr(chrome_release.platform, "machine", lambda: "arm64")
    # The test's own profile data can live on another mounted /Volumes disk.
    ismount = app_config.os.path.ismount
    monkeypatch.setattr(app_config.os.path, "ismount", lambda p: Path(p) != missing and ismount(p))

    container = Container()
    with TestClient(create_app(container), base_url="http://127.0.0.1") as client:
        res_get = client.get("/api/v1/cores")
        assert res_get.status_code == 200
        res_stage = client.post(
            "/api/v1/cores/stage",
            json={
                "engine": "chrome",
                "version": chrome_fetch.get_release().version,
                "confirm_download": True,
            },
        )
        assert res_stage.status_code == 409
        assert "not mounted" in str(res_stage.json().get("detail", "")).lower()


def test_new_profile_import_rejects_prebound_core_version_and_preserves_overwrite_rules(
    tmp_path, monkeypatch
):
    import zipfile

    from src.core import config as app_config
    from src.models.profile import Profile
    from src.services.profile import manager as pm_mod
    from src.services.profile.transfer import export_to_zip

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    profiles_file = tmp_path / "profiles.json"
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(app_config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(app_config, "PROFILES_FILE", str(profiles_file))

    pm = pm_mod.ProfileManager()
    pm.save_profiles(strict=True)
    before_store = profiles_file.read_bytes()

    def _make_zip(name: str, core_version: str | None) -> Path:
        zpath = tmp_path / f"{name}_{core_version or 'unbound'}.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr(
                "profile.json",
                json.dumps(
                    {
                        "name": name,
                        "engine": "chrome",
                        "os_type": "macos",
                        "core_version": core_version,
                    }
                ),
            )
            zf.writestr("data/Default/Web Data", b"sqlite")
        return zpath

    # 1. New import with pre-bound canary core fails closed (both overwrite=False and True).
    prebound_zip = _make_zip("canary-imp", "158.0.8127.89")
    for overwrite in (False, True):
        ok, msg = pm.import_profile(str(prebound_zip), overwrite=overwrite)
        assert ok is False
        assert "Core Manager" in msg
        assert "canary-imp" not in pm.profiles
        assert not (data_dir / "canary-imp").exists()
        assert profiles_file.read_bytes() == before_store

    # 2. TOCTOU guard: archive says None, mocked import_from_zip returns pre-bound Profile.
    unbound_toctou = _make_zip("toctou-imp", None)
    orig_import = pm_mod.import_from_zip
    monkeypatch.setattr(
        pm_mod,
        "import_from_zip",
        lambda *_a, **_kw: (
            True,
            Profile("toctou-imp", engine="chrome", os_type="macos", core_version="158.0.8127.89"),
        ),
    )
    ok_toctou, msg_toctou = pm.import_profile(str(unbound_toctou))
    monkeypatch.setattr(pm_mod, "import_from_zip", orig_import)
    assert ok_toctou is False
    assert "binding changed" in msg_toctou
    assert "toctou-imp" not in pm.profiles
    assert not (data_dir / "toctou-imp").exists()

    # 3. Existing-profile overwrite rules remain intact:
    #    - unbound local profile rejects overwrite with pre-bound archive
    #    - locally opted-in profile accepts overwrite with matching core_version
    unbound_new = _make_zip("existing-unbound", None)
    assert pm.import_profile(str(unbound_new)) == (True, "existing-unbound")
    assert pm.profiles["existing-unbound"].core_version is None
    assert pm.import_profile(
        str(_make_zip("existing-unbound", "158.0.8127.89")), overwrite=True
    ) == (
        False,
        "Cannot change an existing core binding through import; use backed-up core management",
    )
    pm.profiles["existing-unbound"].core_version = "158.0.8127.89"
    pm.save_profiles(strict=True)
    ok_same, _ = pm.import_profile(
        str(_make_zip("existing-unbound", "158.0.8127.89")), overwrite=True
    )
    assert ok_same is True
    assert pm.profiles["existing-unbound"].core_version == "158.0.8127.89"

    # Round-trip export/import of unbound profile preserves core_version=None.
    ok_exp, exp_zip = export_to_zip(
        Profile("unbound-rt", engine="chrome", os_type="macos", core_version=None),
        str(data_dir / "unbound-rt"),
        str(tmp_path),
    )
    assert ok_exp
    assert pm.import_profile(exp_zip) == (True, "unbound-rt")
    assert pm.profiles["unbound-rt"].core_version is None


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_prune_unused_protects_staged_legacy_148_for_unbound_profile_without_backup(
    tmp_path, monkeypatch
):
    from chrome_engine import release as release_mod
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser.launcher import BrowserLauncher
    from src.services.profile import manager

    data = tmp_path / "data"
    profiles_file = tmp_path / "profiles.json"
    staging = tmp_path / "staging"
    backups = tmp_path / "backups"
    installed = tmp_path / "installed"
    data.mkdir()
    installed.mkdir()
    monkeypatch.setattr(manager, "DATA_DIR", str(data))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(config, "DATA_DIR", str(data))
    monkeypatch.setattr(config, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(staging))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(backups))
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", str(installed))
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setattr(release_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr(release_mod, "default_version", lambda host=None: "158.0.8127.89")

    def _make_rel(ver: str, exe_rel: str) -> Release:
        archive = tmp_path / f"rel-{ver}.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr(exe_rel, f"bin-{ver}".encode())
        asset = Asset(
            archive.as_uri(),
            hashlib.sha256(archive.read_bytes()).hexdigest(),
            archive.stat().st_size,
            "zip",
            exe_rel,
        )
        return Release(ver, {"macos": asset})

    rel_148 = _make_rel("148.0.7778.215", "Chromium.app/Contents/MacOS/Chromium")
    rel_unused = _make_rel("999.0.0.4", "chrome")
    monkeypatch.setattr(
        cores, "RELEASES", {rel_148.version: rel_148, rel_unused.version: rel_unused}
    )
    monkeypatch.setattr(cores, "_host_asset", lambda _eng, rel: rel.assets["macos"])

    cores.stage("chrome", rel_148.version, confirm_download=True)
    cores.stage("chrome", rel_unused.version, confirm_download=True)
    monkeypatch.setattr(fetch, "installed_executable", lambda ver=None: None)

    pm = manager.ProfileManager()
    pm.profiles["leg_unbound"] = Profile(
        "leg_unbound", os_type="macos", engine="chrome", core_version=None
    )
    pm.save_profiles(strict=True)
    leg_dir = data / "leg_unbound"
    (leg_dir / "Default").mkdir(parents=True)
    (leg_dir / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "148.0.7778.215"}}), encoding="utf-8"
    )
    (leg_dir / "Default" / "Cookies").write_bytes(b"sqlite")

    # Case A: Staged-only 148 + stopped unbound 148 profile + no backup -> keeps 148, removes 999.0.0.4.
    bl = BrowserLauncher()
    res_a = cores.prune_unused(pm, bl, confirm_prune=True)
    assert res_a["removed_cores"] == ["chrome:999.0.0.4"]
    assert (staging / "chrome" / "148.0.7778.215").is_dir()

    # Case B: Active 148 installed -> redundant staged 148 is pruned.
    active_148_exe = (
        installed / "148.0.7778.215" / "Chromium.app" / "Contents" / "MacOS" / "Chromium"
    )
    active_148_exe.parent.mkdir(parents=True)
    active_148_exe.write_bytes(b"active-148")
    monkeypatch.setattr(
        fetch,
        "installed_executable",
        lambda ver=None: active_148_exe if ver == "148.0.7778.215" else None,
    )
    res_b = cores.prune_unused(pm, bl, confirm_prune=True)
    assert res_b["removed_cores"] == ["chrome:148.0.7778.215"]
    assert not (staging / "chrome" / "148.0.7778.215").exists()

    # Case C: Re-stage 148, switch unbound profile to fresh/158 -> staged 148 is pruned.
    cores.stage("chrome", rel_148.version, confirm_download=True)
    monkeypatch.setattr(fetch, "installed_executable", lambda ver=None: None)
    (leg_dir / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "158.0.8127.89"}}), encoding="utf-8"
    )
    res_c = cores.prune_unused(pm, bl, confirm_prune=True)
    assert res_c["removed_cores"] == ["chrome:148.0.7778.215"]
    assert not (staging / "chrome" / "148.0.7778.215").exists()

    # Case D: Corrupt unbound profile provenance -> prune fails closed without deleting anything.
    cores.stage("chrome", rel_148.version, confirm_download=True)
    (leg_dir / "Default" / "Preferences").write_text("{corrupt", encoding="utf-8")
    with pytest.raises(cores.CoreError, match="Cannot determine effective core"):
        cores.prune_unused(pm, bl, confirm_prune=True)
    assert (staging / "chrome" / "148.0.7778.215").is_dir()


def _camoufox_test_env(tmp_path, monkeypatch):
    from src.core import config
    from src.services.browser.launcher import BrowserLauncher
    from src.services.profile import manager

    data = tmp_path / "data"
    store = tmp_path / "profiles.json"
    staging = tmp_path / "staging"
    backups = tmp_path / "backups"
    data.mkdir(exist_ok=True)
    monkeypatch.setattr(manager, "DATA_DIR", str(data))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(store))
    monkeypatch.setattr(config, "DATA_DIR", str(data))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(staging))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(backups))
    monkeypatch.delenv("CAMOUCAT_EXECUTABLE_PATH", raising=False)
    monkeypatch.delenv("CAMOUFOX_EXECUTABLE_PATH", raising=False)
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setattr(cores, "host_platform", lambda: "macos")
    monkeypatch.setattr(cores.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(cores.platform, "system", lambda: "Darwin")

    def _stage_bundle(ver: str) -> Path:
        root = staging / "camoufox" / ver
        asset = cores.CAMOUFOX_RELEASES[ver].asset_for("macos")
        exe = root / asset.executable
        res = exe.parent.parent / "Resources"
        exe.parent.mkdir(parents=True, exist_ok=True)
        res.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(f"bin-{ver}".encode())
        (res / "application.ini").write_text(f"[App]\nVersion={ver}\n", encoding="utf-8")
        marker = root / fetch.MARKER
        marker.write_text(
            json.dumps(
                {
                    "version": ver,
                    "sha256": asset.sha256,
                    "executable": asset.executable,
                }
            )
        )
        return exe

    exe_158 = _stage_bundle(cores.CAMOUFOX_LEGACY_VERSION)
    exe_159 = _stage_bundle(cores.CAMOUFOX_VERSION)
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", str(tmp_path / "chrome_home"))
    monkeypatch.setattr(
        cores, "_camoufox_cache_dirs", lambda: (tmp_path / "cc_empty", tmp_path / "cf_empty")
    )
    return (
        manager.ProfileManager(),
        BrowserLauncher(),
        data,
        store,
        staging,
        backups,
        exe_158,
        exe_159,
    )


def test_camoufox_strict_provenance_and_stage_marker_mismatch(tmp_path, monkeypatch):
    _, _, _, _, staging, _, _, exe_159 = _camoufox_test_env(tmp_path, monkeypatch)

    # New / IDENTITY_FILES + tabs.json only => None.
    d_new = tmp_path / "newp"
    assert cores.inspect_camoufox_profile_version(d_new) is None
    d_new.mkdir()
    for name in ("fingerprint.json", "chrome_persona.json", "geo_locale.json", "tabs.json"):
        (d_new / name).write_text("{}")
    assert cores.inspect_camoufox_profile_version(d_new) is None

    # Recognized INI => exact version.
    d_158 = tmp_path / "p158"
    d_158.mkdir()
    (d_158 / "compatibility.ini").write_text("[Compatibility]\nLastVersion=158.0.1-beta.41_1/1\n")
    assert cores.inspect_camoufox_profile_version(d_158) == cores.CAMOUFOX_LEGACY_VERSION

    # Browser data without INI, tabs.json + native data, unexpected file, corrupt/symlink INI => fail closed.
    for idx, setup in enumerate(
        (
            lambda p: (p / "places.sqlite").write_bytes(b"db"),
            lambda p: (
                (p / "tabs.json").write_text("[]"),
                (p / "cookies.sqlite").write_bytes(b"c"),
            ),
            lambda p: (p / "session.json").write_text("{}"),
            lambda p: (p / "compatibility.ini").write_text("[broken"),
            lambda p: (p / "compatibility.ini").write_text(
                "[Compatibility]\nLastVersion=999.0_1/1\n"
            ),
        )
    ):
        bad = tmp_path / f"bad-{idx}"
        bad.mkdir()
        setup(bad)
        with pytest.raises(ValueError):
            cores.inspect_camoufox_profile_version(bad)

    # Symlinked INI rejected.
    sym_dir = tmp_path / "sym"
    sym_dir.mkdir()
    (sym_dir / "compatibility.ini").symlink_to(d_158 / "compatibility.ini")
    with pytest.raises(ValueError):
        cores.inspect_camoufox_profile_version(sym_dir)

    # Stage marker claiming 159 while application.ini says 158 must fail closed.
    ini = exe_159.parent.parent / "Resources" / "application.ini"
    ini.write_text("[App]\nVersion=158.0.1-beta.41\n")
    with pytest.raises(cores.CoreError, match="does not match expected"):
        cores.bound_executable("camoufox", cores.CAMOUFOX_VERSION)


@pytest.mark.skipif(sys.platform == "win32", reason="No pruning on Windows")
def test_foreign_stage_survives_prune_for_unbound_profiles(tmp_path, monkeypatch):
    from chrome_engine import release
    from src.models.profile import Profile

    pm, bl, data, _, staging, _, mac, _ = _camoufox_test_env(tmp_path, monkeypatch)
    old = cores.CAMOUFOX_LEGACY_VERSION
    assert cores.resolve_camoufox_executable(version=old) == (mac, old)
    for engine in ("camoufox", "chrome"):
        pm.profiles[engine] = Profile(engine, os_type="macos", engine=engine)
        (data / engine).mkdir()
    pm.save_profiles(strict=True)
    (data / "camoufox/compatibility.ini").write_text(f"[Compatibility]\nLastVersion={old}_1/1\n")
    ver = release.LEGACY_148_VERSION
    (data / "chrome/Default").mkdir()
    (data / "chrome/Default/Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": ver}})
    )
    (data / "chrome/Default/Cookies").write_bytes(b"fixture")
    asset = cores.RELEASES[ver].asset_for("macos")
    root = staging / "chrome" / ver
    exe = root / asset.executable
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"fixture")
    (root / fetch.MARKER).write_text(
        json.dumps(dict(version=ver, sha256=asset.sha256, executable=asset.executable))
    )
    with monkeypatch.context() as mp:
        mp.setattr(cores, "host_platform", lambda: "linux-x64")
        mp.setattr(release, "default_version", lambda: "158.0.8127.89")
        assert cores.resolve_camoufox_executable(version=old) == (None, None)
        assert cores.resolve_legacy_unbound_chrome_executable(ver) is None
        result = cores.prune_unused(pm, bl, confirm_prune=True)
        assert result["removed_cores"] == [f"camoufox:{cores.CAMOUFOX_VERSION}"]
    assert cores.resolve_camoufox_executable(version=old) == (mac, old)
    assert fetch.installed_release(cores.RELEASES[ver], root.parent) == exe


@pytest.mark.skipif(sys.platform == "win32", reason="No pruning on Windows")
def test_prune_skips_unstaged_other_host_chrome_version(tmp_path, monkeypatch):
    from chrome_engine import release
    from src.models.profile import Profile

    pm, bl, data, _, staging, _, _, _ = _camoufox_test_env(tmp_path, monkeypatch)
    # Mac-created unbound Fury 158 profile (macOS-only release, active cache only, not staged).
    pdir = data / "mac_fury_158"
    (pdir / "Default").mkdir(parents=True)
    (pdir / "Last Version").write_text("158.0.8127.89", encoding="utf-8")
    (pdir / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "158.0.8127.89"}}), encoding="utf-8"
    )
    (pdir / "Default" / "Cookies").write_bytes(b"fixture")
    pm.profiles["mac_fury_158"] = Profile("mac_fury_158", os_type="macos", engine="chrome")
    pm.save_profiles(strict=True)

    unused = staging / "chrome" / "148.0.7778.215"
    unused.mkdir(parents=True)
    (unused / "chrome").write_bytes(b"fixture")

    with monkeypatch.context() as mp:
        mp.setattr(cores, "host_platform", lambda: "linux-x64")
        mp.setattr(release, "host_platform", lambda: "linux-x64")
        assert cores.resolve_legacy_unbound_chrome_executable("158.0.8127.89") is None
        result = cores.prune_unused(pm, bl, confirm_prune=True)
        assert "chrome:148.0.7778.215" in result["removed_cores"]
    assert not unused.exists()


@pytest.mark.parametrize("explicit", [False, True])
def test_staged_camoufox_stack_drift_blocks_launch_not_retention(tmp_path, monkeypatch, explicit):
    from src.models.profile import Profile
    from src.services.browser.lease import profile_lease

    pm, bl, data, _, _, _, _, exe = _camoufox_test_env(tmp_path, monkeypatch)
    pm.profiles["qa"] = Profile("qa", os_type="macos", engine="camoufox")
    pm.save_profiles(strict=True)
    profile = data / "qa"
    profile.mkdir()
    if explicit:
        (profile / "compatibility.ini").write_text(
            f"[Compatibility]\nLastVersion={cores.CAMOUFOX_VERSION}_1/1\n"
        )
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK, camoucore="0.10.0"))
    with profile_lease(profile), pytest.raises(cores.CoreError, match="reviewed runtime stack"):
        cores.resolve_camoufox_launch_target("qa", profile, "")
    if sys.platform != "win32":
        cores.prune_unused(pm, bl, confirm_prune=True)
        assert exe.is_file()


def test_invalid_camoufox_ini_blocks_inventory_sync_and_async_reuse(tmp_path, monkeypatch):
    import time

    _, _, _, _, _, _, _, exe = _camoufox_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr(cores, "_camoufox_inventory", lambda: {"engine": "camoufox"})
    monkeypatch.setattr(cores, "_STAGE_JOB", None)
    monkeypatch.setattr(cores, "_STAGE_CANCEL", None)
    monkeypatch.setattr(fetch, "download", lambda *a, **kw: pytest.fail("unexpected download"))
    version = cores.CAMOUFOX_VERSION
    ini = exe.parent.parent / "Resources/application.ini"
    ini.write_text("[App]\nVersion=158.0.1-beta.41\n")
    row = cores.inventory()["candidates"][0]
    assert not row["staged"] and not row["can_stage"] and not row["can_activate"]
    assert "does not match expected" in row["blocked_reason"]
    with pytest.raises(cores.CoreError, match="does not match expected"):
        cores.stage("camoufox", version, confirm_download=True)
    cores.start_stage("camoufox", version, confirm_download=True)
    deadline = time.monotonic() + 3
    while cores._STAGE_LOCK.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    job = cores.stage_status()["job"]
    assert job["status"] == "error" and not job["staged"]
    assert "does not match expected" in job["error"]
    assert exe.is_file()
    ini.write_text(f"[App]\nVersion={version}\n")
    assert cores.stage("camoufox", version, confirm_download=True)["staged"]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_camoufox_apply_receipt_prune_11tuple_retry_and_cutover(tmp_path, monkeypatch):
    import shutil

    from src.models.profile import Profile

    pm, bl, data, store, staging, backups, exe_158, exe_159 = _camoufox_test_env(
        tmp_path, monkeypatch
    )
    ini_158 = "[Compatibility]\nLastVersion=158.0.1-beta.41_1/1\n"
    ini_159 = "[Compatibility]\nLastVersion=159.0-beta.48_1/1\n"

    # Legacy 158 is rejected by both stage() and backup_and_apply().
    with pytest.raises(cores.CoreError, match="recovery-only"):
        cores.stage("camoufox", cores.CAMOUFOX_LEGACY_VERSION, confirm_download=True)
    with pytest.raises(cores.CoreError, match="recovery-only"):
        cores.backup_and_apply(
            pm,
            bl,
            "alice",
            "camoufox",
            cores.CAMOUFOX_LEGACY_VERSION,
            confirm_backup=True,
            confirm_apply=True,
        )

    # Setup unbound 158 profile + global 159 override: apply must still infer previous=158!
    monkeypatch.setenv("CAMOUCAT_EXECUTABLE_PATH", str(exe_159))
    monkeypatch.delenv("CAMOUFOX_EXECUTABLE_PATH", raising=False)
    pm.profiles["alice"] = Profile("alice", os_type="macos", engine="camoufox", core_version=None)
    pm._profile_instance_id["alice"] = "inst-alice"
    pm.save_profiles(strict=True)
    alice = data / "alice"
    alice.mkdir()
    (alice / "compatibility.ini").write_text(ini_158)
    (alice / "prefs.js").write_text("v1")

    # Apply 159 fails with injected CAMOUCAT_EXECUTABLE_PATH=159 mismatch for version=158!
    with pytest.raises(cores.CoreError, match="does not match required"):
        cores.backup_and_apply(
            pm,
            bl,
            "alice",
            "camoufox",
            cores.CAMOUFOX_VERSION,
            confirm_backup=True,
            confirm_apply=True,
        )

    # Clear override: resolve_camoufox_executable(version="158.0.1-beta.41") picks staged 158.
    monkeypatch.delenv("CAMOUCAT_EXECUTABLE_PATH", raising=False)
    orig_save = pm.save_profiles

    # 1. Fail first store save -> edit 158 data -> retry on SAME _instance_id.
    def fail_once(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(pm, "save_profiles", fail_once)
    with pytest.raises(OSError, match="disk full"):
        cores.backup_and_apply(
            pm,
            bl,
            "alice",
            "camoufox",
            cores.CAMOUFOX_VERSION,
            confirm_backup=True,
            confirm_apply=True,
        )
    assert pm.profiles["alice"].core_version is None
    assert pm._profile_instance_id["alice"] == "inst-alice"

    (alice / "prefs.js").write_text("last-edit")
    monkeypatch.setattr(pm, "save_profiles", orig_save)
    res = cores.backup_and_apply(
        pm, bl, "alice", "camoufox", cores.CAMOUFOX_VERSION, confirm_backup=True, confirm_apply=True
    )
    assert res["applied"] is True
    assert Path(res["recovery_manifest"]).is_file()
    receipt = json.loads(Path(res["recovery_manifest"]).read_text())
    assert receipt["previous_core"] == cores.CAMOUFOX_LEGACY_VERSION
    assert receipt["target_core"] == cores.CAMOUFOX_VERSION
    assert receipt["previous_executable"] == str(exe_158)
    assert receipt["profile_instance_id"] == "inst-alice"
    assert receipt["archive_name"] == Path(res["backup_path"]).name

    # Exact-copy duplicate created; prune removes redundant copy while keeping both DISTINCT edits.
    dup_dir = backups / "core-zz-dup"
    shutil.copytree(Path(res["recovery_manifest"]).parent, dup_dir)
    # Pending verification succeeds even though earlier failed-save snapshot exists.
    from src.services.browser.lease import profile_lease

    with profile_lease(alice):
        cores.verify_pending_camoufox_migration(
            "alice", alice, cores.CAMOUFOX_LEGACY_VERSION, cores.CAMOUFOX_VERSION
        )

    # Pending guard blocks rename / OS change / initial_fingerprint while metadata edit works.
    assert pm.update_profile("alice", "alice", "", "macos", notes="ok-meta")
    with pytest.raises(cores.CoreError, match="pending"):
        pm.update_profile("alice", "alice-renamed", "", "macos")
    with pytest.raises(cores.CoreError, match="pending"):
        pm.update_profile("alice", "alice", "", "linux")
    with pytest.raises(cores.CoreError, match="pending"):
        pm.update_profile("alice", "alice", "", "macos", initial_fingerprint={"navigator": {}})

    # Prune removes only the 1 byte-identical duplicate, retaining BOTH distinct snapshots + 158 runtime.
    pruned = cores.prune_unused(pm, bl, confirm_prune=True)
    assert pruned["removed_backups"] == 1
    assert len(list(backups.glob("core-*"))) == 2
    assert (staging / "camoufox" / cores.CAMOUFOX_LEGACY_VERSION).is_dir()

    # Sibling valid ZIP swap (clean CRC, different content) is refused by verify_pending_camoufox_migration.
    # Scan surviving backup whose archive matches the receipt.
    surviving_matches = [
        p
        for p in sorted(backups.glob("core-*"))
        if json.loads((p / "recovery.json").read_text())["data_sha256"] == receipt["data_sha256"]
    ]
    assert len(surviving_matches) == 1
    orig_bkp = surviving_matches[0] / receipt["archive_name"]
    saved_zip_bytes = orig_bkp.read_bytes()
    with zipfile.ZipFile(orig_bkp, "w") as zf:
        zf.writestr("profile.json", json.dumps({"name": "alice"}))
        zf.writestr("data/prefs.js", "tampered")
    with profile_lease(alice), pytest.raises(cores.CoreError, match="No matching verified"):
        cores.verify_pending_camoufox_migration(
            "alice", alice, cores.CAMOUFOX_LEGACY_VERSION, cores.CAMOUFOX_VERSION
        )
    orig_bkp.write_bytes(saved_zip_bytes)

    # Legacy 0.5.9 snapshot blocks prune with ZERO deletions until moved out.
    leg_snap = backups / "core-legacy059"
    leg_snap.mkdir()
    (leg_snap / "recovery.json").write_text(
        json.dumps({"engine": "camoufox", "previous_core": "158.0.1-beta.41"})
    )
    with pytest.raises(cores.CoreError, match="Legacy pre-0.5.12"):
        cores.prune_unused(pm, bl, confirm_prune=True)
    assert len(list(backups.glob("core-*"))) == 3
    shutil.move(str(leg_snap), str(tmp_path / "archived-legacy059"))

    # Copied _instance_id across two distinct profile rows + rename -> name reuse retain all distinct backups.
    pm.profiles["p2"] = Profile("p2", os_type="macos", engine="camoufox", core_version=None)
    pm._profile_instance_id["p2"] = "inst-alice"  # Copied ID!
    pm.save_profiles(strict=True)
    p2_dir = data / "p2"
    p2_dir.mkdir()
    (p2_dir / "compatibility.ini").write_text(ini_158)
    (p2_dir / "prefs.js").write_text("p2-data")
    cores.backup_and_apply(
        pm, bl, "p2", "camoufox", cores.CAMOUFOX_VERSION, confirm_backup=True, confirm_apply=True
    )
    assert pm._profile_instance_id["alice"] == "inst-alice"
    assert pm._profile_instance_id["p2"] == "inst-alice"
    pruned2 = cores.prune_unused(pm, bl, confirm_prune=True)
    assert pruned2["removed_backups"] == 0
    assert len(list(backups.glob("core-*"))) == 3

    # After simulated 159 launch, pending guard unlocks rename/edits.
    (alice / "compatibility.ini").write_text(ini_159)
    assert cores.is_pending_camoufox_migration(alice, cores.CAMOUFOX_VERSION) is False
    assert pm.update_profile("alice", "alice-moved", "", "macos")


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_camoufox_unchanged_data_changed_override_11field_key(tmp_path, monkeypatch):
    from src.models.profile import Profile

    pm, bl, data, store, staging, backups, exe_158, _ = _camoufox_test_env(tmp_path, monkeypatch)
    priv_root = tmp_path / "priv158"
    priv_exe = priv_root / "Camoufox.app" / "Contents" / "MacOS" / "camoufox"
    priv_res = priv_root / "Camoufox.app" / "Contents" / "Resources"
    priv_exe.parent.mkdir(parents=True)
    priv_res.mkdir(parents=True)
    priv_exe.write_bytes(b"priv-158")
    (priv_res / "application.ini").write_text("[App]\nVersion=158.0.1-beta.41\n")

    pm.profiles["u"] = Profile("u", os_type="macos", engine="camoufox", core_version=None)
    pm._profile_instance_id["u"] = "inst-u"
    pm.save_profiles(strict=True)
    udir = data / "u"
    udir.mkdir()
    (udir / "compatibility.ini").write_text("[Compatibility]\nLastVersion=158.0.1-beta.41_1/1\n")
    (udir / "prefs.js").write_text("same-data")

    orig_save = pm.save_profiles
    monkeypatch.setattr(
        pm, "save_profiles", lambda *a, **kw: (_ for _ in ()).throw(OSError("fail"))
    )
    with pytest.raises(OSError, match="fail"):
        cores.backup_and_apply(
            pm, bl, "u", "camoufox", cores.CAMOUFOX_VERSION, confirm_backup=True, confirm_apply=True
        )

    # Switch unbound override to private copy and retry WITHOUT editing profile data.
    monkeypatch.setenv("CAMOUFOX_EXECUTABLE_PATH", str(priv_exe))
    monkeypatch.setattr(pm, "save_profiles", orig_save)
    res = cores.backup_and_apply(
        pm, bl, "u", "camoufox", cores.CAMOUFOX_VERSION, confirm_backup=True, confirm_apply=True
    )
    receipt = json.loads(Path(res["recovery_manifest"]).read_text())
    manifests = [json.loads(p.read_text()) for p in sorted(backups.glob("core-*/recovery.json"))]
    assert len(manifests) == 2
    fields_7 = (
        "profile_name",
        "profile_instance_id",
        "archive_sha256",
        "data_sha256",
        "previous_core",
        "target_core",
        "previous_binding",
    )
    fields_11 = fields_7 + ("store_path", "engine", "source_dir", "previous_executable")
    assert sum(all(m[k] == receipt[k] for k in fields_7) for m in manifests) == 2
    matches_11 = [m for m in manifests if all(m[k] == receipt[k] for k in fields_11)]
    assert len(matches_11) == 1
    assert matches_11[0]["previous_executable"] == str(priv_exe)
    assert cores.prune_unused(pm, bl, confirm_prune=True)["removed_backups"] == 0


def test_lease_dir_shared_across_split_tmpdir_and_validation(tmp_path, monkeypatch):
    import subprocess
    import sys

    from src.services.browser import lease

    monkeypatch.setenv("FOXPROFILE_LEASE_DIR", "relative/path")
    with pytest.raises(RuntimeError, match="Unsafe core lease directory"):
        lease._lease_file(tmp_path / "p")

    shared = tmp_path / "shared-leases"
    monkeypatch.setenv("FOXPROFILE_LEASE_DIR", str(shared))
    target = tmp_path / "profile"
    code = (
        "import os, sys; from src.services.browser import lease; "
        "os.environ['TMPDIR'] = sys.argv[1]; "
        "print(lease._lease_file(sys.argv[2]))"
    )
    out_a = subprocess.check_output(
        [sys.executable, "-c", code, str(tmp_path / "t_a"), str(target)], text=True
    ).strip()
    out_b = subprocess.check_output(
        [sys.executable, "-c", code, str(tmp_path / "t_b"), str(target)], text=True
    ).strip()
    assert out_a == out_b

    # Same check with FOXPROFILE_LEASE_DIR unset (POSIX /tmp realpath private root).
    env_no_override = {
        k: v for k, v in __import__("os").environ.items() if k != "FOXPROFILE_LEASE_DIR"
    }
    out_c = subprocess.check_output(
        [sys.executable, "-c", code, str(tmp_path / "t_a"), str(target)],
        text=True,
        env=env_no_override,
    ).strip()
    out_d = subprocess.check_output(
        [sys.executable, "-c", code, str(tmp_path / "t_b"), str(target)],
        text=True,
        env=env_no_override,
    ).strip()
    assert out_c == out_d


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_camoufox_prune_refuses_while_profile_lease_held(tmp_path, monkeypatch):
    from src.models.profile import Profile
    from src.services.browser.lease import profile_lease

    pm, bl, data, _, staging, _, _, _ = _camoufox_test_env(tmp_path, monkeypatch)
    pm.profiles["busy"] = Profile("busy", os_type="macos", engine="camoufox", core_version=None)
    pm.save_profiles(strict=True)
    bdir = data / "busy"
    bdir.mkdir()
    with profile_lease(bdir), pytest.raises(cores.CoreError, match="busy in another process"):
        cores.prune_unused(pm, bl, confirm_prune=True)
    assert (staging / "camoufox" / cores.CAMOUFOX_LEGACY_VERSION).is_dir()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_split_store_lease_allows_unrelated_launch_and_rechecks_mutation(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from src.models.profile import Profile
    from src.services.browser import lease

    pm, bl, data, store, _, backups, _, _ = _camoufox_test_env(tmp_path, monkeypatch)
    pm.profiles["a"] = Profile("a", os_type="macos", engine="camoufox", core_version=None)
    pm.profiles["b"] = Profile("b", os_type="macos", engine="camoufox", core_version=None)
    pm._profile_instance_id["a"] = "inst-a"
    pm.save_profiles(strict=True)
    adir = data / "a"
    adir.mkdir()
    (adir / "compatibility.ini").write_text("[Compatibility]\nLastVersion=158.0.1-beta.41_1/1\n")
    (adir / "prefs.js").write_text("data-a")
    cores.backup_and_apply(
        pm, bl, "a", "camoufox", cores.CAMOUFOX_VERSION, confirm_backup=True, confirm_apply=True
    )

    real_digest = cores._compute_profile_tree_digest
    seen_b = []

    def _paused_digest(src):
        # While A hashes its tree, unrelated B must acquire store_lease immediately!
        with ThreadPoolExecutor(max_workers=1) as pool:
            seen_b.append(
                pool.submit(lambda: cores.launch_binding("b", "camoufox")).result(timeout=2)
            )
        # Mutate A's instance ID in store mid-verification => recheck must fail!
        raw = json.loads(store.read_text())
        raw["a"]["_instance_id"] = "inst-mutated"
        store.write_text(json.dumps(raw))
        return real_digest(src)

    monkeypatch.setattr(cores, "_compute_profile_tree_digest", _paused_digest)
    with lease.profile_lease(adir), pytest.raises(cores.CoreError, match="identity changed"):
        cores.verify_pending_camoufox_migration(
            "a", adir, cores.CAMOUFOX_LEGACY_VERSION, cores.CAMOUFOX_VERSION
        )
    assert seen_b == [""]


def test_managed_runners_fail_closed_on_missing_store(tmp_path, monkeypatch):
    import asyncio

    from chrome_engine import runner as chrome_runner
    from src.core import config
    from src.services.browser import runner

    missing = tmp_path / "no-profiles.json"
    monkeypatch.setattr(config, "PROFILES_FILE", str(missing))
    monkeypatch.setattr(runner, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(chrome_runner, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(runner, "watch_launcher", lambda *_: True)
    monkeypatch.setattr(chrome_runner, "watch_launcher", lambda *_: True)
    monkeypatch.setattr(runner, "_setup_signals", lambda *_: None)
    monkeypatch.setattr("sys.argv", ["runner", "qa", "None", "macos", "", "", "159.0-beta.48"])
    assert asyncio.run(runner._async_main()) == 1
    assert (
        asyncio.run(chrome_runner._async_main(["qa", "None", "macos", "", "", "158.0.8127.89"]))
        == 1
    )


def test_camoufox_cache_shadow_and_linux_binary_resolution(tmp_path, monkeypatch):
    from src.services.browser import cores as c

    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    monkeypatch.delenv("CAMOUCAT_EXECUTABLE_PATH", raising=False)
    monkeypatch.delenv("CAMOUFOX_EXECUTABLE_PATH", raising=False)
    monkeypatch.setattr(c.platform, "system", lambda: "Darwin")

    empty_cat = tmp_path / "camoucat"
    empty_cat.mkdir()
    fox = tmp_path / "camoufox"
    ver_dir = fox / "browsers" / "official" / "158.0.1-beta.41-9038f86d"
    exe_158 = ver_dir / "Camoufox.app" / "Contents" / "MacOS" / "camoufox"
    res_158 = ver_dir / "Camoufox.app" / "Contents" / "Resources"
    exe_158.parent.mkdir(parents=True)
    res_158.mkdir(parents=True)
    exe_158.write_bytes(b"158")
    (ver_dir / "version.json").write_text('{"version": "158.0.1", "build": "beta.41"}')
    (res_158 / "application.ini").write_text("[App]\nVersion=158.0.1-beta.41\n")
    (fox / "config.json").write_text(
        json.dumps({"active_version": "browsers/official/158.0.1-beta.41-9038f86d"})
    )

    monkeypatch.setattr(c, "_camoufox_cache_dirs", lambda: (empty_cat, fox))
    # Empty camoucat shadow dir MUST NOT hide populated camoufox 158 cache!
    resolved, ver = c.resolve_camoufox_executable()
    assert resolved == exe_158
    assert ver == "158.0.1-beta.41"
    resolved_158, ver_158 = c.resolve_camoufox_executable(version="158.0.1-beta.41")
    assert resolved_158 == exe_158 and ver_158 == "158.0.1-beta.41"
    assert c.resolve_camoufox_executable(version="159.0-beta.48") == (None, None)

    # Linux binary names check.
    monkeypatch.setattr(c.platform, "system", lambda: "Linux")
    monkeypatch.setattr(c.os, "name", "posix")
    lin_root = tmp_path / "lin"
    lin_root.mkdir()
    for bin_name in ("camoucat-bin", "camoufox-bin"):
        p = lin_root / bin_name
        p.write_bytes(b"elf")
        assert c._find_camoufox_binary(lin_root) in {
            lin_root / "camoucat-bin",
            lin_root / "camoufox-bin",
        }
        p.unlink()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_pending_migration_blocks_api_reset_fingerprint_and_activate_158(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from src.api import app, auth
    from src.api.routes import profiles as profiles_route
    from src.models.profile import Profile

    pm, bl, data, _, _, _, _, _ = _camoufox_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr(profiles_route, "DATA_DIR", str(data))
    pm.profiles["pend"] = Profile("pend", os_type="macos", engine="camoufox", core_version=None)
    pm.save_profiles(strict=True)
    pdir = data / "pend"
    pdir.mkdir()
    (pdir / "compatibility.ini").write_text("[Compatibility]\nLastVersion=158.0.1-beta.41_1/1\n")
    (pdir / "fingerprint.json").write_text('{"os": "macos", "fingerprint": {}}')
    cores.backup_and_apply(
        pm, bl, "pend", "camoufox", cores.CAMOUFOX_VERSION, confirm_backup=True, confirm_apply=True
    )

    token = "y" * 32
    monkeypatch.setattr(app, "API_TOKEN", token)
    monkeypatch.setattr(auth, "API_TOKEN", token)
    c = SimpleNamespace(profile_manager=pm, browser_launcher=bl)
    client = TestClient(app.create_app(c))
    headers = {"Authorization": f"Bearer {token}"}

    # API reset_fingerprint returns 409 and preserves fingerprint.json while pending.
    r_reset = client.delete("/api/v1/profiles/pend/fingerprint", headers=headers)
    assert r_reset.status_code == 409
    assert (pdir / "fingerprint.json").exists()

    # Direct POST /api/v1/cores/activate rejects already-staged legacy 158.
    r_act = client.post(
        "/api/v1/cores/activate",
        headers=headers,
        json={
            "name": "pend",
            "engine": "camoufox",
            "version": cores.CAMOUFOX_LEGACY_VERSION,
            "confirm_download": True,
            "confirm_backup": True,
            "confirm_apply": True,
        },
    )
    assert r_act.status_code == 409
    assert "recovery-only" in r_act.json()["detail"]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_pending_migration_runner_retry_and_desktop_reset_guard(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from src.models.profile import Profile
    from src.services.browser import runner

    pm, bl, data, _, _, _, _, exe_159 = _camoufox_test_env(tmp_path, monkeypatch)
    pm.profiles["pend_r"] = Profile("pend_r", os_type="macos", engine="camoufox", core_version=None)
    pm.save_profiles(strict=True)
    pdir = data / "pend_r"
    pdir.mkdir()
    (pdir / "compatibility.ini").write_text("[Compatibility]\nLastVersion=158.0.1-beta.41_1/1\n")
    cores.backup_and_apply(
        pm,
        bl,
        "pend_r",
        "camoufox",
        cores.CAMOUFOX_VERSION,
        confirm_backup=True,
        confirm_apply=True,
    )

    # 1. Pre-start failure on pending migration must leave fingerprint.json & geo_locale.json absent.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "DATA_DIR", str(data))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(runner, "HEADLESS", True)
    monkeypatch.setattr(runner, "RESTORE_TABS", False)
    monkeypatch.setattr(runner, "_read_profile_extra", lambda _: {})
    monkeypatch.setattr(runner, "exit_ip", lambda *_: "198.51.100.1")
    monkeypatch.setattr(runner, "pin_geoip_locale", lambda _: None)
    monkeypatch.setattr(runner, "ensure_google_search", lambda executable="": False)
    monkeypatch.setattr(
        "camoucore.geolocation.get_geolocation",
        lambda _ip: SimpleNamespace(
            locale=SimpleNamespace(region="US", as_string="en-US"), timezone="UTC"
        ),
    )
    monkeypatch.setattr(
        "camoucat.fingerprints.generate_fingerprint",
        lambda os=None: {
            "navigator": {"userAgent": "Firefox/159.0"},
            "screen": {"width": 1440, "height": 900},
        },
    )
    monkeypatch.setattr(runner, "_shutdown", asyncio.Event())

    def fail_start(**_kw):
        raise RuntimeError("pre-start crash")

    monkeypatch.setattr(runner, "_async_camoucat", fail_start)
    assert (
        asyncio.run(
            runner.run_browser("pend_r", "None", "macos", core_version=cores.CAMOUFOX_VERSION)
        )
        == 1
    )
    assert not (pdir / "fingerprint.json").exists()
    assert not (pdir / "geo_locale.json").exists()

    # 2. Retry succeeds and flushes both files after _async_camoucat enters.
    page = SimpleNamespace(on=lambda *_: None, is_closed=lambda: False)
    ctx = SimpleNamespace(pages=[page], on=lambda *_: None)

    class OkBrowser:
        async def __aenter__(self):
            assert not (pdir / "fingerprint.json").exists()
            assert not (pdir / "geo_locale.json").exists()
            return ctx

        async def __aexit__(self, *_):
            return False

    async def fake_serve(_):
        runner._shutdown.set()
        return SimpleNamespace(cleanup=lambda: asyncio.sleep(0)), 1234, "tok"

    monkeypatch.setattr(runner, "_async_camoucat", lambda **_: OkBrowser())
    monkeypatch.setattr(runner.control, "serve", fake_serve)
    assert (
        asyncio.run(
            runner.run_browser("pend_r", "None", "macos", core_version=cores.CAMOUFOX_VERSION)
        )
        == 0
    )
    assert (pdir / "fingerprint.json").is_file()
    assert (pdir / "geo_locale.json").is_file()


def test_resolve_launch_target_rejects_unrecognized_version_on_new_profile(tmp_path, monkeypatch):
    _, _, data, _, _, _, _, _ = _camoufox_test_env(tmp_path, monkeypatch)
    new_dir = data / "brand_new"
    new_dir.mkdir()
    bad_exe = tmp_path / "camoucat-159.0-beta.50"
    bad_exe.write_bytes(b"bin")
    monkeypatch.setattr(
        cores,
        "resolve_camoufox_executable",
        lambda **_kw: (bad_exe, "159.0-beta.50"),
    )
    with pytest.raises(cores.CoreError, match="Unsupported Camoufox runtime version"):
        cores.resolve_camoufox_launch_target("brand_new", new_dir, "")


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_backup_and_apply_rejects_symlinked_backup_home(tmp_path, monkeypatch):
    from src.models.profile import Profile

    pm, bl, data, store, _, backups, _, _ = _camoufox_test_env(tmp_path, monkeypatch)
    real_bkp = tmp_path / "real_backups"
    real_bkp.mkdir()
    link_bkp = tmp_path / "link_backups"
    link_bkp.symlink_to(real_bkp)
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(link_bkp))

    pm.profiles["sym"] = Profile("sym", os_type="macos", engine="camoufox", core_version=None)
    pm.save_profiles(strict=True)
    pdir = data / "sym"
    pdir.mkdir()
    (pdir / "compatibility.ini").write_text("[Compatibility]\nLastVersion=158.0.1-beta.41_1/1\n")

    with pytest.raises(cores.CoreError, match="symbolic link"):
        cores.backup_and_apply(
            pm,
            bl,
            "sym",
            "camoufox",
            cores.CAMOUFOX_VERSION,
            confirm_backup=True,
            confirm_apply=True,
        )
    assert list(real_bkp.iterdir()) == []
    assert not backups.exists() or list(backups.iterdir()) == []
    assert json.loads(store.read_text())["sym"]["core_version"] is None


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
@pytest.mark.parametrize("override", [False, True])
def test_camoufox_apply_refuses_unknown_previous_version(tmp_path, monkeypatch, override):
    from src.models.profile import Profile

    pm, bl, data, store, _, backups, _, _ = _camoufox_test_env(tmp_path, monkeypatch)
    pm.profiles["qa"] = Profile("qa", os_type="macos", engine="camoufox")
    pm.save_profiles(strict=True)
    (data / "qa").mkdir()
    before = store.read_bytes()
    cache = tmp_path / "cc_empty/browsers/official/current"
    exe = cache / "Camoucat.app/Contents/MacOS/camoucat"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"fixture")
    if override:
        monkeypatch.setenv("CAMOUCAT_EXECUTABLE_PATH", str(exe))
    else:
        (cache / "version.json").write_text("{}")
        ini = exe.parent.parent / "Resources/application.ini"
        ini.parent.mkdir()
        ini.write_text("not an INI")
    assert cores.resolve_camoufox_executable() == (exe, None)
    with pytest.raises(cores.CoreError, match="Cannot establish current/target"):
        cores.backup_and_apply(
            pm,
            bl,
            "qa",
            "camoufox",
            cores.CAMOUFOX_VERSION,
            confirm_backup=True,
            confirm_apply=True,
        )
    assert pm.profiles["qa"].core_version is None
    assert store.read_bytes() == before
    assert not list(backups.glob("core-*"))
    assert cores.prune_unused(pm, bl, confirm_prune=True)["removed_backups"] == 0


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_camoufox_legacy_158_backup_and_apply_allowed_without_old_binary(tmp_path, monkeypatch):
    import shutil

    from src.models.profile import Profile
    from src.services.browser.lease import profile_lease

    pm, bl, data, _, staging, backups, _, _ = _camoufox_test_env(tmp_path, monkeypatch)
    # Remove legacy 158 runtime to mirror a host that only has Camoucat 159.
    shutil.rmtree(staging / "camoufox" / cores.CAMOUFOX_LEGACY_VERSION)
    pm.profiles["legacy_user"] = Profile(
        "legacy_user", os_type="macos", engine="camoufox", core_version=None
    )
    pm._profile_instance_id["legacy_user"] = "inst-legacy"
    pm.save_profiles(strict=True)
    pdir = data / "legacy_user"
    pdir.mkdir()
    (pdir / "compatibility.ini").write_text("[Compatibility]\nLastVersion=158.0.1-beta.41_1/1\n")
    (pdir / "prefs.js").write_text("legacy-prefs")

    # Direct launch still refuses silent 158->159 upgrade with actionable guidance.
    with profile_lease(pdir), pytest.raises(cores.CoreError) as exc_info:
        cores.resolve_camoufox_launch_target("legacy_user", pdir, "")
    msg = str(exc_info.value)
    assert "Required Camoufox runtime (158.0.1-beta.41) is not installed" in msg
    assert "Browser cores" in msg
    assert cores.CAMOUFOX_VERSION in msg

    # Windows gives accurate guidance instead of pointing to a disabled Back up and apply action.
    with profile_lease(pdir), monkeypatch.context() as mp:
        mp.setattr(cores, "resolve_camoufox_executable", lambda **_kw: (None, None))
        mp.setattr(cores.os, "name", "nt")
        with pytest.raises(cores.CoreError) as win_exc:
            cores.resolve_camoufox_launch_target("legacy_user", pdir, "")
    win_msg = str(win_exc.value)
    assert "Required Camoufox runtime (158.0.1-beta.41) is not installed" in win_msg
    assert "Back up and apply" not in win_msg
    assert "Windows" in win_msg
    assert "Staging alone" in win_msg

    # Backed-up upgrade to 159 succeeds and writes a valid receipt with previous_executable=None.
    res = cores.backup_and_apply(
        pm,
        bl,
        "legacy_user",
        "camoufox",
        cores.CAMOUFOX_VERSION,
        confirm_backup=True,
        confirm_apply=True,
    )
    assert res["applied"] is True
    receipt = json.loads(Path(res["recovery_manifest"]).read_text(encoding="utf-8"))
    assert receipt["previous_core"] == cores.CAMOUFOX_LEGACY_VERSION
    assert receipt["target_core"] == cores.CAMOUFOX_VERSION
    assert receipt["previous_executable"] is None
    assert Path(res["backup_path"]).is_file()

    # Pending migration launch guard and prune both accept previous_executable=None.
    with profile_lease(pdir):
        cores.verify_pending_camoufox_migration(
            "legacy_user", pdir, cores.CAMOUFOX_LEGACY_VERSION, cores.CAMOUFOX_VERSION
        )
    pruned = cores.prune_unused(pm, bl, confirm_prune=True)
    assert pruned["removed_backups"] == 0
    assert len(list(backups.glob("core-*"))) == 1


def test_camoufox_new_user_staged_fallback_without_overriding_active_or_legacy(
    tmp_path, monkeypatch
):
    from camoucat import multiversion

    from src.services.browser.lease import profile_lease

    _, _, data, _, staging, _, exe_158, exe_159 = _camoufox_test_env(tmp_path, monkeypatch)
    # Isolate camoucat.multiversion from host ~/Library/Caches/camoucat.
    empty_mv = tmp_path / "cc_empty"
    empty_mv.mkdir(exist_ok=True)
    monkeypatch.setattr(multiversion, "CONFIG_FILE", empty_mv / "config.json")
    monkeypatch.setattr(multiversion, "BROWSERS_DIR", empty_mv / "browsers")
    monkeypatch.setattr(multiversion, "list_installed", lambda: [])
    monkeypatch.delenv("CAMOUCAT_EXECUTABLE_PATH", raising=False)
    monkeypatch.delenv("CAMOUFOX_EXECUTABLE_PATH", raising=False)
    # Empty active caches, only staged 159 present.
    import shutil

    shutil.rmtree(staging / "camoufox" / cores.CAMOUFOX_LEGACY_VERSION)
    inv = cores._camoufox_inventory()
    assert inv["installed"] is True
    assert inv["selected_version"] == cores.CAMOUFOX_VERSION
    assert Path(inv["executable"]) == exe_159

    # New empty profile resolves to staged 159.
    new_dir = data / "brand_new"
    new_dir.mkdir()
    with profile_lease(new_dir):
        resolved, pending = cores.resolve_camoufox_launch_target("brand_new", new_dir, "")
    assert resolved == exe_159
    assert pending is False

    # Legacy 158 profile STILL refuses silent fallback to staged 159.
    old_dir = data / "old_158"
    old_dir.mkdir()
    (old_dir / "compatibility.ini").write_text("[Compatibility]\nLastVersion=158.0.1-beta.41_1/1\n")
    with profile_lease(old_dir), pytest.raises(cores.CoreError, match="158.0.1-beta.41"):
        cores.resolve_camoufox_launch_target("old_158", old_dir, "")

    # Active cache always takes priority over staged fallback.
    fox = tmp_path / "cf_active"
    ver_dir = fox / "browsers" / "official" / "158.0.1-beta.41-9038f86d"
    act_exe = ver_dir / "Camoufox.app" / "Contents" / "MacOS" / "camoufox"
    act_res = ver_dir / "Camoufox.app" / "Contents" / "Resources"
    act_exe.parent.mkdir(parents=True)
    act_res.mkdir(parents=True)
    act_exe.write_bytes(b"active-158")
    (ver_dir / "version.json").write_text('{"version": "158.0.1", "build": "beta.41"}')
    (act_res / "application.ini").write_text("[App]\nVersion=158.0.1-beta.41\n")
    (fox / "config.json").write_text(
        json.dumps({"active_version": "browsers/official/158.0.1-beta.41-9038f86d"})
    )
    monkeypatch.setattr(cores, "_camoufox_cache_dirs", lambda: (tmp_path / "cc_empty", fox))
    assert cores.resolve_camoufox_executable() == (act_exe, cores.CAMOUFOX_LEGACY_VERSION)


@pytest.mark.parametrize(
    "plat,expected_exe,expected_size",
    [
        ("macos", "Camoucat.app/Contents/MacOS/camoucat", 1329434980),
        ("windows-x64", "camoucat.exe", 1354248940),
        ("linux-x64", "camoucat-bin", 1339237509),
    ],
)
def test_camoufox_cross_os_staging_assets_win_and_linux(
    tmp_path, monkeypatch, plat, expected_exe, expected_size
):
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", str(tmp_path / "chrome"))
    monkeypatch.setattr(cores, "host_platform", lambda: plat)
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setattr(
        cores,
        "_camoufox_inventory",
        lambda: {"engine": "camoufox", "selected_version": None, "installed": False},
    )
    monkeypatch.setattr(fetch, "installed_executable", lambda: None)
    data = cores.inventory()
    cam = next(c for c in data["candidates"] if c["engine"] == "camoufox")
    assert cam["can_stage"] is True
    assert cam["blocked_reason"] is None
    assert cam["size_bytes"] == expected_size
    assert cores.CAMOUFOX_RELEASE.asset_for(plat).executable == expected_exe


def test_async_stage_job_progress_cancel_and_api_endpoints(tmp_path, monkeypatch, fixture_core):
    import threading
    import time
    from unittest.mock import patch

    from src.api import app, auth
    from src.core import config
    from src.core.container import Container
    from src.services.profile import manager

    for module in (config, manager):
        monkeypatch.setattr(module, "PROFILES_FILE", str(tmp_path / "profiles.json"))
        monkeypatch.setattr(module, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(tmp_path / "backups"))
    release, asset = fixture_core
    token = "z" * 32
    monkeypatch.setattr(app, "API_TOKEN", token)
    monkeypatch.setattr(auth, "API_TOKEN", token)
    monkeypatch.setattr(fetch, "installed_executable", lambda: None)
    monkeypatch.setattr(cores, "_STAGE_JOB", None)
    monkeypatch.setattr(cores, "_STAGE_CANCEL", None)

    started_ev = threading.Event()
    allow_finish_ev = threading.Event()
    mode = {"cancel": False}

    def fake_install_release(rel, ast, dest, *, prepare=None, progress=None, cancel_event=None):
        if progress:
            progress(ast.size // 2, ast.size)
        started_ev.set()
        if mode["cancel"]:
            assert cancel_event is not None
            assert cancel_event.wait(timeout=3.0)
            raise fetch.InstallCancelled("cancelled")
        allow_finish_ev.wait(timeout=3.0)
        if progress:
            progress(ast.size, ast.size)
        exe = dest / rel.version / ast.executable
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"bin")
        if prepare:
            prepare(dest / rel.version, exe)
        return exe

    monkeypatch.setattr(fetch, "install_release", fake_install_release)
    client = TestClient(app.create_app(Container()))
    headers = {"Authorization": f"Bearer {token}"}

    # Auth guard + validation errors.
    assert client.get("/api/v1/cores/stage/status").status_code == 401
    assert (
        client.post(
            "/api/v1/cores/stage/start",
            headers=headers,
            json={"engine": "chrome", "version": release.version, "confirm_download": False},
        ).status_code
        == 409
    )

    # 1. Start async stage -> poll mid-flight progress -> complete.
    r_start = client.post(
        "/api/v1/cores/stage/start",
        headers=headers,
        json={"engine": "chrome", "version": release.version, "confirm_download": True},
    )
    assert r_start.status_code == 200
    job = r_start.json()
    assert job["status"] == "running"
    assert job["total_bytes"] == asset.size
    assert started_ev.wait(timeout=3.0)

    mid = client.get("/api/v1/cores/stage/status", headers=headers).json()
    assert mid["active"] is True
    assert mid["job"]["job_id"] == job["job_id"]
    assert mid["job"]["downloaded_bytes"] == asset.size // 2
    assert mid["job"]["percent"] > 0

    allow_finish_ev.set()
    for _ in range(50):
        st = client.get("/api/v1/cores/stage/status", headers=headers).json()
        if not st["active"]:
            break
        time.sleep(0.02)
    assert st["active"] is False
    assert st["job"]["status"] == "done"
    assert st["job"]["percent"] == 100.0
    assert st["job"]["staged"] is True

    # 2. Start another async stage -> cancel cleanly (plus wrong-ID, empty-body, stale-ID, 422).
    started_ev.clear()
    mode["cancel"] = True
    r_start2 = client.post(
        "/api/v1/cores/stage/start",
        headers=headers,
        json={"engine": "chrome", "version": release.version, "confirm_download": True},
    )
    assert r_start2.status_code == 200
    job2 = r_start2.json()
    assert started_ev.wait(timeout=3.0)
    # Wrong job_id is a no-op; running job remains active.
    r_wrong = client.post(
        "/api/v1/cores/stage/cancel",
        headers=headers,
        json={"job_id": "wrong-job-id"},
    )
    assert r_wrong.status_code == 200
    assert r_wrong.json()["cancelling"] is False
    assert client.get("/api/v1/cores/stage/status", headers=headers).json()["active"] is True
    # Unknown field rejected with 422; non-strict confirm_download rejected with 422.
    assert (
        client.post(
            "/api/v1/cores/stage/cancel",
            headers=headers,
            json={"extra": 1},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/cores/stage/start",
            headers=headers,
            json={"engine": "chrome", "version": release.version, "confirm_download": "true"},
        ).status_code
        == 422
    )
    # Empty body cancels the currently running job via the API's optional-body contract.
    r_cancel = client.post("/api/v1/cores/stage/cancel", headers=headers)
    assert r_cancel.status_code == 200
    assert r_cancel.json()["cancelling"] is True
    for _ in range(50):
        st2 = client.get("/api/v1/cores/stage/status", headers=headers).json()
        if not st2["active"]:
            break
        time.sleep(0.02)
    assert st2["active"] is False
    assert st2["job"]["status"] == "cancelled"
    # Stale job_id after completion is a no-op.
    r_stale = client.post(
        "/api/v1/cores/stage/cancel",
        headers=headers,
        json={"job_id": job2["job_id"]},
    )
    assert r_stale.status_code == 200
    assert r_stale.json()["cancelling"] is False

    # Setup exceptions must not publish a phantom worker or block Prune/Start.
    with patch.object(cores, "uuid") as ids:
        ids.uuid4.side_effect = OSError("UUID unavailable")
        failure = client.post(
            "/api/v1/cores/stage/start",
            headers=headers,
            json={"engine": "chrome", "version": release.version, "confirm_download": True},
        )
        assert failure.status_code == 409 and "UUID unavailable" in failure.json()["detail"]
    assert not cores._STAGE_LOCK.locked()
    with patch.object(cores, "time", wraps=time) as clock:
        clock.monotonic.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            cores.start_stage("chrome", release.version, confirm_download=True)
    assert cores.stage_status() == st2
    if sys.platform != "win32":
        assert (
            client.post(
                "/api/v1/cores/prune", headers=headers, json={"confirm_prune": True}
            ).status_code
            == 200
        )

    # 3. One-shot Thread.start() RuntimeError maps to HTTP 409, releases lock, allows retry.
    orig_start = threading.Thread.start
    injected = {"boom": True}

    def flaky_start(self):
        if injected["boom"] and self.name.startswith("core-stage-"):
            injected["boom"] = False
            raise RuntimeError("can't start new thread")
        return orig_start(self)

    monkeypatch.setattr(threading.Thread, "start", flaky_start)
    r_fail = client.post(
        "/api/v1/cores/stage/start",
        headers=headers,
        json={"engine": "chrome", "version": release.version, "confirm_download": True},
    )
    assert r_fail.status_code == 409
    assert "can't start new thread" in r_fail.json()["detail"]
    st_fail = client.get("/api/v1/cores/stage/status", headers=headers).json()
    assert st_fail["active"] is False
    assert st_fail["job"]["status"] == "error"

    mode["cancel"] = False
    allow_finish_ev.set()
    r_retry = client.post(
        "/api/v1/cores/stage/start",
        headers=headers,
        json={"engine": "chrome", "version": release.version, "confirm_download": True},
    )
    assert r_retry.status_code == 200
    for _ in range(50):
        st_retry = client.get("/api/v1/cores/stage/status", headers=headers).json()
        if not st_retry["active"]:
            break
        time.sleep(0.02)
    assert st_retry["job"]["status"] == "done"


@pytest.mark.parametrize("worker_first", [False, True])
def test_interrupted_stage_start_has_one_lock_owner(fixture_core, monkeypatch, worker_first):
    import threading

    release, _ = fixture_core
    entered = threading.Event()
    resume = threading.Event()
    workers = []
    start = threading.Thread.start

    def execute(*args, **kwargs):
        entered.set()
        assert resume.wait(5)
        raise fetch.InstallCancelled("fixture")

    def interrupted_start(thread):
        workers.append(thread)
        if worker_first:
            start(thread)
            assert entered.wait(5)
        raise KeyboardInterrupt

    lock = threading.Lock()
    monkeypatch.setattr(cores, "_STAGE_LOCK", lock)
    monkeypatch.setattr(cores, "_STAGE_JOB", None)
    monkeypatch.setattr(cores, "_STAGE_CANCEL", None)
    monkeypatch.setattr(cores, "_execute_stage_locked", execute)
    monkeypatch.setattr(threading.Thread, "start", interrupted_start)
    try:
        with pytest.raises(KeyboardInterrupt):
            cores.start_stage("chrome", release.version, confirm_download=True)
        assert cores.stage_status()["active"] is worker_first
        assert lock.locked() is worker_first
        if not worker_first:
            # A subsequent operation owns the lock before the late worker runs.
            assert lock.acquire(blocking=False)
            start(workers[0])
    finally:
        resume.set()
        if workers and workers[0].ident is not None:
            workers[0].join(5)
            assert not workers[0].is_alive()
    assert entered.is_set() is worker_first
    assert lock.locked() is not worker_first
    assert cores.stage_status()["job"]["status"] == ("cancelled" if worker_first else "error")


def test_camoufox_real_marker_rejects_foreign_os_and_protects_prune(tmp_path, monkeypatch):
    from camoucat import multiversion

    from src.core import config
    from src.models.profile import Profile
    from src.services.browser.launcher import BrowserLauncher
    from src.services.profile import manager

    data = tmp_path / "data"
    store = tmp_path / "profiles.json"
    staging = tmp_path / "staging"
    backups = tmp_path / "backups"
    empty_mv = tmp_path / "cc_empty"
    data.mkdir()
    empty_mv.mkdir()
    monkeypatch.setattr(manager, "DATA_DIR", str(data))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(store))
    monkeypatch.setattr(config, "DATA_DIR", str(data))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(staging))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(backups))
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", str(tmp_path / "chrome_home"))
    monkeypatch.delenv("CAMOUCAT_EXECUTABLE_PATH", raising=False)
    monkeypatch.delenv("CAMOUFOX_EXECUTABLE_PATH", raising=False)
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setattr(cores, "_camoufox_cache_dirs", lambda: (empty_mv, tmp_path / "cf_empty"))
    monkeypatch.setattr(multiversion, "CONFIG_FILE", empty_mv / "config.json")
    monkeypatch.setattr(multiversion, "BROWSERS_DIR", empty_mv / "browsers")
    monkeypatch.setattr(multiversion, "list_installed", lambda: [])
    monkeypatch.setattr(fetch, "installed_executable", lambda ver=None: None)

    def _write_real_stage(plat: str) -> tuple[Path, Path]:
        rel = cores.CAMOUFOX_RELEASE
        asset = rel.asset_for(plat)
        root = staging / "camoufox" / rel.version
        if root.exists():
            import shutil

            shutil.rmtree(root)
        exe = root / asset.executable
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(f"bin-{plat}".encode())
        (root / "application.ini").write_text(f"[App]\nVersion={rel.version}\n", encoding="utf-8")
        marker = root / fetch.MARKER
        marker.write_text(
            json.dumps(
                {
                    "version": rel.version,
                    "sha256": asset.sha256,
                    "executable": asset.executable,
                }
            ),
            encoding="utf-8",
        )
        return exe, marker

    # 1. Stage valid Windows 159 build (real .installed marker), then inspect from Linux.
    win_exe, win_marker = _write_real_stage("windows-x64")
    monkeypatch.setattr(cores, "host_platform", lambda: "linux-x64")
    monkeypatch.setattr(cores.platform, "system", lambda: "Linux")

    assert cores.resolve_camoufox_executable() == (None, None)
    assert cores.resolve_camoufox_executable(version=cores.CAMOUFOX_VERSION) == (None, None)
    inv_foreign = cores.inventory()
    cam_foreign = next(c for c in inv_foreign["candidates"] if c["engine"] == "camoufox")
    assert cam_foreign["staged"] is False
    assert cam_foreign["can_stage"] is False
    assert "another operating system" in (cam_foreign["blocked_reason"] or "")

    with pytest.raises(cores.CoreError, match="another operating system"):
        cores.bound_executable("camoufox", cores.CAMOUFOX_VERSION)

    download_called = {"n": 0}
    monkeypatch.setattr(
        fetch,
        "download",
        lambda *a, **kw: download_called.__setitem__("n", download_called["n"] + 1),
    )
    with pytest.raises(cores.CoreError, match="another operating system"):
        cores.stage("camoufox", cores.CAMOUFOX_VERSION, confirm_download=True)
    assert download_called["n"] == 0
    assert win_exe.is_file() and win_marker.is_file()

    # 2. Matching Linux build with real .installed marker resolves, reuses, and is protected on prune.
    lin_exe, _ = _write_real_stage("linux-x64")
    inv_ok = cores.inventory()
    cam_ok = next(c for c in inv_ok["candidates"] if c["engine"] == "camoufox")
    assert cam_ok["staged"] is True
    assert cam_ok["can_stage"] is True
    assert cores.resolve_camoufox_executable() == (lin_exe.resolve(), cores.CAMOUFOX_VERSION)
    assert cores.resolve_camoufox_executable(version=cores.CAMOUFOX_VERSION) == (
        lin_exe.resolve(),
        cores.CAMOUFOX_VERSION,
    )
    reused = cores.stage("camoufox", cores.CAMOUFOX_VERSION, confirm_download=True)
    assert reused["staged"] is True
    assert download_called["n"] == 0

    if sys.platform != "win32":
        pm = manager.ProfileManager()
        bl = BrowserLauncher()
        pm.profiles["new_unbound"] = Profile(
            "new_unbound", os_type="linux", engine="camoufox", core_version=None
        )
        pm.save_profiles(strict=True)
        (data / "new_unbound").mkdir()
        kept = cores.prune_unused(pm, bl, confirm_prune=True)
        assert kept["removed_cores"] == []
        assert lin_exe.is_file()

        del pm.profiles["new_unbound"]
        pm.save_profiles(strict=True)
        removed = cores.prune_unused(pm, bl, confirm_prune=True)
        assert removed["removed_cores"] == [f"camoufox:{cores.CAMOUFOX_VERSION}"]
        assert not lin_exe.exists()


def test_camoufox_active_cache_wins_over_staged_for_unbound_and_allows_prune(tmp_path, monkeypatch):
    import shutil

    from camoucat import multiversion

    from src.models.profile import Profile
    from src.services.browser.lease import profile_lease

    pm, bl, data, _, staging, _, _, stg_159 = _camoufox_test_env(tmp_path, monkeypatch)
    shutil.rmtree(staging / "camoufox" / cores.CAMOUFOX_LEGACY_VERSION)
    ver = cores.CAMOUFOX_VERSION
    cc_active = tmp_path / "cc_active"
    ver_dir = cc_active / "browsers" / "official" / f"{ver}-active"
    act_exe = ver_dir / "Camoucat.app" / "Contents" / "MacOS" / "camoucat"
    act_res = ver_dir / "Camoucat.app" / "Contents" / "Resources"
    act_exe.parent.mkdir(parents=True)
    act_res.mkdir(parents=True)
    act_exe.write_bytes(b"active-159")
    (ver_dir / "version.json").write_text('{"version": "159.0", "build": "beta.48"}')
    (act_res / "application.ini").write_text(f"[App]\nVersion={ver}\n")
    (cc_active / "config.json").write_text(
        json.dumps({"active_version": f"browsers/official/{ver}-active"})
    )
    monkeypatch.setattr(cores, "_camoufox_cache_dirs", lambda: (cc_active, tmp_path / "cf_empty"))
    monkeypatch.setattr(multiversion, "CONFIG_FILE", cc_active / "config.json")
    monkeypatch.setattr(multiversion, "BROWSERS_DIR", cc_active / "browsers")
    monkeypatch.setattr(multiversion, "list_installed", lambda: [])

    pdir = data / "unbound_159"
    pdir.mkdir()
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
    pm.profiles["unbound_159"] = Profile(
        "unbound_159", os_type="macos", engine="camoufox", core_version=None
    )
    pm.save_profiles(strict=True)

    # Active cache wins over staged copy for explicit version, even under stack drift.
    with monkeypatch.context() as mp:
        mp.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK, camoucore="0.10.0"))
        assert cores.resolve_camoufox_executable(version=ver) == (act_exe, ver)
        with profile_lease(pdir):
            resolved, pending = cores.resolve_camoufox_launch_target("unbound_159", pdir, "")
        assert resolved == act_exe
        assert pending is False

    # Because active cache serves the unbound profile, prune can reclaim unused staged 159.
    if sys.platform != "win32":
        pruned = cores.prune_unused(pm, bl, confirm_prune=True)
        assert pruned["removed_cores"] == [f"camoufox:{ver}"]
        assert not stg_159.exists()
        assert act_exe.is_file()

        # Without active cache, staged 159 still serves unbound 159 and is protected on prune.
        shutil.rmtree(cc_active)
        asset = cores.CAMOUFOX_RELEASE.asset_for("macos")
        root = staging / "camoufox" / ver
        exe = root / asset.executable
        res = exe.parent.parent / "Resources"
        exe.parent.mkdir(parents=True)
        res.mkdir(parents=True)
        exe.write_bytes(b"staged-159")
        (res / "application.ini").write_text(f"[App]\nVersion={ver}\n")
        (root / fetch.MARKER).write_text(
            json.dumps({"version": ver, "sha256": asset.sha256, "executable": asset.executable})
        )
        with profile_lease(pdir):
            assert cores.resolve_camoufox_launch_target("unbound_159", pdir, "") == (
                exe.resolve(),
                False,
            )
        kept = cores.prune_unused(pm, bl, confirm_prune=True)
        assert kept["removed_cores"] == []
        assert exe.is_file()


@pytest.mark.skipif(sys.platform == "win32", reason="No pruning on Windows")
def test_chrome_unbound_staged_stack_drift_retains_on_prune(tmp_path, monkeypatch):
    from chrome_engine import release
    from src.models.profile import Profile

    pm, bl, data, _, staging, _, _, _ = _camoufox_test_env(tmp_path, monkeypatch)
    ver = release.LEGACY_148_VERSION
    pdir = data / "unbound_chrome_148"
    (pdir / "Default").mkdir(parents=True)
    (pdir / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": ver}})
    )
    (pdir / "Default" / "Cookies").write_bytes(b"fixture")
    pm.profiles["unbound_chrome_148"] = Profile(
        "unbound_chrome_148", os_type="macos", engine="chrome", core_version=None
    )
    pm.save_profiles(strict=True)

    asset = cores.RELEASES[ver].asset_for("macos")
    root = staging / "chrome" / ver
    exe = root / asset.executable
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"bin-148")
    (root / fetch.MARKER).write_text(
        json.dumps({"version": ver, "sha256": asset.sha256, "executable": asset.executable})
    )
    unused = staging / "chrome" / release.FURY_159_VERSION
    unused.mkdir(parents=True)
    (unused / "chrome").write_bytes(b"unused")

    monkeypatch.setattr(release, "host_platform", lambda: "macos")
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK, camoucore="0.10.0"))
    monkeypatch.setattr(fetch, "installed_executable", lambda *_a, **_k: None)
    res = cores.prune_unused(pm, bl, confirm_prune=True)
    assert res["pruned"] is True
    assert f"chrome:{ver}" not in res["removed_cores"]
    assert f"chrome:{release.FURY_159_VERSION}" in res["removed_cores"]
    assert exe.is_file()
    assert not unused.exists()


def _make_symlink(link: Path, target: str | Path) -> None:
    try:
        link.symlink_to(target)
    except FileExistsError:
        raise
    except OSError as exc:
        pytest.skip(f"Symlinks unavailable on this platform: {exc}")


def test_has_profile_lease_tracks_current_thread_and_rejects_symlink_root(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from src.services.browser.lease import has_profile_lease, profile_lease

    pdir = tmp_path / "profile_a"
    pdir.mkdir()
    sym_root = tmp_path / "profile_sym"
    _make_symlink(sym_root, pdir)

    assert has_profile_lease(pdir) is False
    assert has_profile_lease(sym_root) is False
    with profile_lease(pdir):
        assert has_profile_lease(pdir) is True
        assert has_profile_lease(sym_root) is False
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(has_profile_lease, pdir).result() is False
    assert has_profile_lease(pdir) is False


def test_camoufox_transient_lock_symlink_inspection_and_cleanup(tmp_path):
    from src.services.browser.lease import profile_lease

    ver = cores.CAMOUFOX_VERSION
    pdir = tmp_path / "p_with_ini"
    pdir.mkdir()
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
    _make_symlink(pdir / "lock", "127.0.0.1:+12345")
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        _make_symlink(pdir / name, "stale-target")

    # Default stays fail-closed for backup/ZIP inspection.
    with pytest.raises(ValueError, match="symbolic link"):
        cores.inspect_camoufox_profile_version(pdir)

    # Explicit opt-in tolerates only allowlisted transient lock symlinks.
    assert cores.inspect_camoufox_profile_version(pdir, allow_transient_lockfiles=True) == ver

    # Fresh profile with only a dangling lock symlink returns None when opted in.
    fresh = tmp_path / "fresh_locked"
    fresh.mkdir()
    (fresh / "fingerprint.json").write_text("{}")
    _make_symlink(fresh / "lock", "127.0.0.1:+99999")
    assert cores.inspect_camoufox_profile_version(fresh, allow_transient_lockfiles=True) is None

    # Regular file named `lock` without compatibility.ini still fails closed.
    reg_lock_dir = tmp_path / "reg_lock_no_ini"
    reg_lock_dir.mkdir()
    (reg_lock_dir / "lock").write_bytes(b"not-a-symlink")
    with pytest.raises(ValueError, match="without a valid compatibility.ini"):
        cores.inspect_camoufox_profile_version(reg_lock_dir, allow_transient_lockfiles=True)

    # Symlinked profile root, non-allowlisted symlink, compatibility.ini, and .parentlock fail closed.
    sym_root = tmp_path / "sym_root"
    _make_symlink(sym_root, pdir)
    with pytest.raises(ValueError, match="symbolic link"):
        cores.inspect_camoufox_profile_version(sym_root, allow_transient_lockfiles=True)

    for bad_name in ("places.sqlite", "compatibility.ini", ".parentlock", "parent.lock", "evil"):
        bad = tmp_path / f"bad_{bad_name}"
        bad.mkdir()
        (bad / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
        if bad_name == "compatibility.ini":
            (bad / bad_name).unlink()
        _make_symlink(bad / bad_name, tmp_path / "target")
        with pytest.raises(ValueError, match="symbolic link"):
            cores.inspect_camoufox_profile_version(bad, allow_transient_lockfiles=True)

    # Cleanup refuses without holding profile_lease.
    with pytest.raises(cores.CoreError, match="exclusive profile lease"):
        cores.cleanup_stale_transient_lockfiles(pdir)
    assert (pdir / "lock").is_symlink()

    # Absent dir, file, and symlinked root return [] without touching targets.
    assert cores.cleanup_stale_transient_lockfiles(tmp_path / "absent") == []
    not_dir = tmp_path / "file.txt"
    not_dir.write_text("x")
    assert cores.cleanup_stale_transient_lockfiles(not_dir) == []
    with profile_lease(pdir):
        assert cores.cleanup_stale_transient_lockfiles(sym_root) == []
        assert (pdir / "lock").is_symlink()

        # Regular file/dir named like transient locks and .parentlock symlink are never unlinked.
        keep_dir = tmp_path / "keep_non_symlinks"
        keep_dir.mkdir()
        (keep_dir / "lock").write_bytes(b"regular")
        (keep_dir / "SingletonLock").mkdir()
        _make_symlink(keep_dir / ".parentlock", "parent-target")
        _make_symlink(keep_dir / "other", "other-target")
        with profile_lease(keep_dir):
            assert cores.cleanup_stale_transient_lockfiles(keep_dir) == []
        assert (keep_dir / "lock").is_file()
        assert (keep_dir / "SingletonLock").is_dir()
        assert (keep_dir / ".parentlock").is_symlink()
        assert (keep_dir / "other").is_symlink()

        removed = cores.cleanup_stale_transient_lockfiles(pdir)
        assert removed == ["lock", "SingletonLock", "SingletonCookie", "SingletonSocket"]
        for name in removed:
            assert not (pdir / name).is_symlink()
            assert not (pdir / name).exists()


def test_camoufox_launch_recovery_and_strict_pending_and_backup_guards(tmp_path, monkeypatch):
    from src.models.profile import Profile
    from src.services.browser.lease import profile_lease

    pm, bl, data, _, _, _, _, exe_159 = _camoufox_test_env(tmp_path, monkeypatch)
    # Non-pending profile with stale lock symlink recovers under lease, rejects without lease.
    pdir = data / "linux_relaunch"
    pdir.mkdir()
    (pdir / "compatibility.ini").write_text(
        f"[Compatibility]\nLastVersion={cores.CAMOUFOX_VERSION}_1/1\n"
    )
    _make_symlink(pdir / "lock", "127.0.0.1:+43210")
    pm.profiles["linux_relaunch"] = Profile(
        "linux_relaunch", os_type="linux", engine="camoufox", core_version=cores.CAMOUFOX_VERSION
    )
    pm.save_profiles(strict=True)

    with pytest.raises(cores.CoreError, match="symbolic link"):
        cores.resolve_camoufox_launch_target("linux_relaunch", pdir, cores.CAMOUFOX_VERSION)
    assert (pdir / "lock").is_symlink()

    with profile_lease(pdir):
        exe, pending = cores.resolve_camoufox_launch_target(
            "linux_relaunch", pdir, cores.CAMOUFOX_VERSION
        )
    assert exe == exe_159
    assert pending is False
    assert not (pdir / "lock").is_symlink()

    # Non-allowlisted and .parentlock symlinks still fail closed even WITH lease.
    for bad_name in ("evil_link", ".parentlock"):
        _make_symlink(pdir / bad_name, "bad-target")
        with profile_lease(pdir), pytest.raises(cores.CoreError, match="symbolic link"):
            cores.resolve_camoufox_launch_target("linux_relaunch", pdir, cores.CAMOUFOX_VERSION)
        (pdir / bad_name).unlink()

    # Symlinked profile root fails closed even WITH lease.
    sym_root = data / "linux_relaunch_sym"
    _make_symlink(sym_root, pdir)
    with profile_lease(pdir), pytest.raises(cores.CoreError, match="symbolic link"):
        cores.resolve_camoufox_launch_target("linux_relaunch_sym", sym_root, cores.CAMOUFOX_VERSION)

    # Pending 158 -> 159 migration stays True and digest/backup checks still refuse active lock.
    pend = data / "pend_158"
    pend.mkdir()
    (pend / "compatibility.ini").write_text(
        f"[Compatibility]\nLastVersion={cores.CAMOUFOX_LEGACY_VERSION}_1/1\n"
    )
    _make_symlink(pend / "lock", "127.0.0.1:+54321")
    pm.profiles["pend_158"] = Profile(
        "pend_158", os_type="linux", engine="camoufox", core_version=cores.CAMOUFOX_VERSION
    )
    pm._profile_instance_id["pend_158"] = "inst-pend-158"
    pm.save_profiles(strict=True)
    assert cores.is_pending_camoufox_migration(pend, cores.CAMOUFOX_VERSION) is True
    with pytest.raises(cores.CoreError, match="Browser lock artifact present"):
        cores._compute_profile_tree_digest(pend)
    with profile_lease(pend), pytest.raises(cores.CoreError, match="Browser lock artifact present"):
        cores.resolve_camoufox_launch_target("pend_158", pend, cores.CAMOUFOX_VERSION)
    assert (pend / "lock").is_symlink()

    if sys.platform != "win32":
        bkp_158 = data / "bound_158_locked"
        bkp_158.mkdir()
        (bkp_158 / "compatibility.ini").write_text(
            f"[Compatibility]\nLastVersion={cores.CAMOUFOX_LEGACY_VERSION}_1/1\n"
        )
        _make_symlink(bkp_158 / "lock", "127.0.0.1:+54322")
        pm.profiles["bound_158_locked"] = Profile(
            "bound_158_locked",
            os_type="linux",
            engine="camoufox",
            core_version=cores.CAMOUFOX_LEGACY_VERSION,
        )
        pm.save_profiles(strict=True)
        with pytest.raises((cores.CoreError, RuntimeError), match="Browser lock artifact present"):
            cores.backup_and_apply(
                pm,
                bl,
                "bound_158_locked",
                "camoufox",
                cores.CAMOUFOX_VERSION,
                confirm_backup=True,
                confirm_apply=True,
            )
        assert (bkp_158 / "lock").is_symlink()

        unbound_158 = data / "unbound_158_locked"
        unbound_158.mkdir()
        (unbound_158 / "compatibility.ini").write_text(
            f"[Compatibility]\nLastVersion={cores.CAMOUFOX_LEGACY_VERSION}_1/1\n"
        )
        _make_symlink(unbound_158 / "lock", "127.0.0.1:+54323")
        pm.profiles["unbound_158_locked"] = Profile(
            "unbound_158_locked", os_type="linux", engine="camoufox", core_version=None
        )
        pm.save_profiles(strict=True)
        with pytest.raises(cores.CoreError, match="symbolic link"):
            cores.backup_and_apply(
                pm,
                bl,
                "unbound_158_locked",
                "camoufox",
                cores.CAMOUFOX_VERSION,
                confirm_backup=True,
                confirm_apply=True,
            )
        assert (unbound_158 / "lock").is_symlink()


@pytest.mark.skipif(sys.platform == "win32", reason="No pruning on Windows")
def test_camoufox_prune_tolerates_stale_transient_lock_symlink(tmp_path, monkeypatch):
    from src.models.profile import Profile

    pm, bl, data, _, _, _, exe_158, _ = _camoufox_test_env(tmp_path, monkeypatch)
    pdir = data / "unbound_locked"
    pdir.mkdir()
    (pdir / "compatibility.ini").write_text(
        f"[Compatibility]\nLastVersion={cores.CAMOUFOX_LEGACY_VERSION}_1/1\n"
    )
    _make_symlink(pdir / "lock", "127.0.0.1:+11111")
    pm.profiles["unbound_locked"] = Profile(
        "unbound_locked", os_type="linux", engine="camoufox", core_version=None
    )
    pm.save_profiles(strict=True)

    res = cores.prune_unused(pm, bl, confirm_prune=True)
    assert res["pruned"] is True
    assert exe_158.is_file()


def _hold_native_lock_subprocess(lock_path: Path):
    """Spawn a child process holding Firefox's native lock until stdin closes."""
    import subprocess

    script = (
        "import os, sys, time\n"
        "p = sys.argv[1]\n"
        "if os.name == 'nt':\n"
        "    import ctypes\n"
        "    from ctypes import wintypes\n"
        "    api = ctypes.WinDLL('kernel32', use_last_error=True)\n"
        "    api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, "
        "ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]\n"
        "    api.CreateFileW.restype = wintypes.HANDLE\n"
        "    api.CloseHandle.argtypes = [wintypes.HANDLE]\n"
        "    h = api.CreateFileW(p, 0xC0000000, 0, None, 3, 0, None)\n"
        "    assert h != ctypes.c_void_p(-1).value, 'lock failed'\n"
        "    print('LOCKED', flush=True)\n"
        "    sys.stdin.read()\n"
        "    api.CloseHandle(h)\n"
        "else:\n"
        "    import fcntl\n"
        "    fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o600)\n"
        "    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    print('LOCKED', flush=True)\n"
        "    sys.stdin.read()\n"
        "    os.close(fd)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    ready = proc.stdout.readline().strip() if proc.stdout else ""
    if ready != "LOCKED":
        err = proc.stderr.read() if proc.stderr else ""
        proc.kill()
        proc.wait(timeout=5)
        raise AssertionError(f"Helper failed to acquire native lock: ready={ready!r} err={err!r}")
    return proc


def test_cleanup_skips_same_path_replacement_directory(tmp_path):
    from src.services.browser.lease import has_profile_lease, pin_profile_lease_dir, profile_lease

    pdir = tmp_path / "profile_replace"
    pdir.mkdir()
    _make_symlink(pdir / "lock", "127.0.0.1:+10001")
    moved = tmp_path / "profile_orig_moved"
    replacement = tmp_path / "profile_replacement_src"
    replacement.mkdir()
    _make_symlink(replacement / "lock", "127.0.0.1:+10002")

    with profile_lease(pdir):
        assert has_profile_lease(pdir) is True
        pdir.rename(moved)
        replacement.rename(pdir)
        assert has_profile_lease(pdir) is False
        assert cores.cleanup_stale_transient_lockfiles(pdir) == []
        assert (pdir / "lock").is_symlink()
        assert os.readlink(pdir / "lock") == "127.0.0.1:+10002"

    # Brand-new profile created after entering lease gets pinned via pin_profile_lease_dir.
    new_pdir = tmp_path / "profile_brand_new"
    new_moved = tmp_path / "profile_new_moved"
    new_repl = tmp_path / "profile_new_repl"
    new_repl.mkdir()
    _make_symlink(new_repl / "lock", "127.0.0.1:+10003")
    with profile_lease(new_pdir):
        new_pdir.mkdir()
        assert pin_profile_lease_dir(new_pdir) is not None
        assert has_profile_lease(new_pdir) is True
        new_pdir.rename(new_moved)
        new_repl.rename(new_pdir)
        assert has_profile_lease(new_pdir) is False
        assert cores.cleanup_stale_transient_lockfiles(new_pdir) == []
        assert (new_pdir / "lock").is_symlink()


def test_cleanup_respects_live_native_lock_and_recovers_after_release(tmp_path, monkeypatch):
    from src.models.profile import Profile
    from src.services.browser.lease import native_profile_guard, profile_lease

    pm, _bl, data, _, _, _, _, exe_159 = _camoufox_test_env(tmp_path, monkeypatch)
    pdir = data / "native_busy"
    pdir.mkdir()
    (pdir / "compatibility.ini").write_text(
        f"[Compatibility]\nLastVersion={cores.CAMOUFOX_VERSION}_1/1\n"
    )
    lock_name = "parent.lock" if os.name == "nt" else ".parentlock"
    native_lock = pdir / lock_name
    native_lock.write_bytes(b"")
    pm.profiles["native_busy"] = Profile(
        "native_busy", os_type="linux", engine="camoufox", core_version=cores.CAMOUFOX_VERSION
    )
    pm.save_profiles(strict=True)

    proc = _hold_native_lock_subprocess(native_lock)
    try:
        _make_symlink(pdir / "lock", f"127.0.0.1:+{proc.pid}")
        with profile_lease(pdir):
            with pytest.raises(cores.CoreError, match="native profile lock"):
                cores.cleanup_stale_transient_lockfiles(pdir)
            with pytest.raises(cores.CoreError, match="native profile lock"):
                cores.resolve_camoufox_launch_target("native_busy", pdir, cores.CAMOUFOX_VERSION)
        assert (pdir / "lock").is_symlink()
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=5)

    # Once native lock is released, stale transient lock symlink recovers cleanly.
    with profile_lease(pdir):
        exe, pending = cores.resolve_camoufox_launch_target(
            "native_busy", pdir, cores.CAMOUFOX_VERSION
        )
    assert exe == exe_159
    assert pending is False
    assert not (pdir / "lock").is_symlink()

    # native_profile_guard itself remains strictly fail-closed on transient lock symlinks.
    _make_symlink(pdir / "lock", "127.0.0.1:+99999")
    with (
        pytest.raises(RuntimeError, match="Browser lock artifact present"),
        native_profile_guard(pdir, "camoufox"),
    ):
        pass
    assert (pdir / "lock").is_symlink()


@pytest.mark.skipif(os.name == "nt", reason="POSIX dir_fd test")
def test_cleanup_dir_fd_survives_mid_cleanup_swap(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from src.services.browser.lease import profile_lease

    assert cores._SUPPORTS_CLEANUP_DIR_FD is True

    pdir = tmp_path / "dirfd_orig"
    pdir.mkdir()
    (pdir / ".parentlock").write_bytes(b"")
    _make_symlink(pdir / "lock", "127.0.0.1:+10001")

    moved = tmp_path / "dirfd_moved"
    replacement = tmp_path / "dirfd_replacement"
    replacement.mkdir()
    _make_symlink(replacement / "lock", "127.0.0.1:+10002")

    orig_guard = cores.firefox_native_lock_guard
    swapped = False

    @contextmanager
    def swapping_guard(source: Path, *, dir_fd: int | None = None):
        nonlocal swapped
        with orig_guard(source, dir_fd=dir_fd) as verified_lock:
            if not swapped:
                swapped = True
                pdir.rename(moved)
                replacement.rename(pdir)
            yield verified_lock

    monkeypatch.setattr(cores, "firefox_native_lock_guard", swapping_guard)
    with profile_lease(pdir):
        removed = cores.cleanup_stale_transient_lockfiles(pdir)
    assert swapped is True
    assert removed == ["lock"]
    assert not (moved / "lock").is_symlink()
    assert (pdir / "lock").is_symlink()
    assert os.readlink(pdir / "lock") == "127.0.0.1:+10002"


def test_cleanup_respects_symlink_only_firefox_lock_and_recovers_after_exit(tmp_path, monkeypatch):
    import subprocess

    from src.models.profile import Profile
    from src.services.browser.lease import profile_lease

    pm, _bl, data, _, _, _, _, exe_159 = _camoufox_test_env(tmp_path, monkeypatch)
    pdir = data / "symlink_only_busy"
    pdir.mkdir()
    (pdir / "compatibility.ini").write_text(
        f"[Compatibility]\nLastVersion={cores.CAMOUFOX_VERSION}_1/1\n"
    )
    pm.profiles["symlink_only_busy"] = Profile(
        "symlink_only_busy",
        os_type="linux",
        engine="camoufox",
        core_version=cores.CAMOUFOX_VERSION,
    )
    pm.save_profiles(strict=True)

    lock_name = "parent.lock" if os.name == "nt" else ".parentlock"
    native_lock = pdir / lock_name

    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for with_parentlock in (False, True):
            if with_parentlock:
                native_lock.write_bytes(b"")
            lock_path = pdir / "lock"
            if lock_path.is_symlink():
                lock_path.unlink()
            _make_symlink(lock_path, f"127.0.0.1:{proc.pid}")
            with profile_lease(pdir):
                with pytest.raises(cores.CoreError, match="native profile lock"):
                    cores.cleanup_stale_transient_lockfiles(pdir)
                with pytest.raises(cores.CoreError, match="native profile lock"):
                    cores.resolve_camoufox_launch_target(
                        "symlink_only_busy", pdir, cores.CAMOUFOX_VERSION
                    )
            assert lock_path.is_symlink()

        # Remote/uncertain and unrecognized targets fail closed without deleting the symlink.
        for target in ("198.51.100.42:12345", "unexpected-format"):
            lock_path = pdir / "lock"
            if lock_path.is_symlink():
                lock_path.unlink()
            _make_symlink(lock_path, target)
            with (
                profile_lease(pdir),
                pytest.raises(cores.CoreError, match="native profile lock"),
            ):
                cores.cleanup_stale_transient_lockfiles(pdir)
            assert lock_path.is_symlink()
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=5)

    # Once the local PID has exited, the stale fallback symlink recovers cleanly.
    lock_path = pdir / "lock"
    if lock_path.is_symlink():
        lock_path.unlink()
    _make_symlink(lock_path, f"127.0.0.1:{proc.pid}")
    with profile_lease(pdir):
        exe, pending = cores.resolve_camoufox_launch_target(
            "symlink_only_busy", pdir, cores.CAMOUFOX_VERSION
        )
    assert exe == exe_159
    assert pending is False
    assert not lock_path.is_symlink()


def test_cleanup_refuses_lock_swapped_during_pid_probe(tmp_path, monkeypatch):
    import subprocess
    from contextlib import contextmanager

    from src.models.profile import Profile
    from src.services.browser import lease
    from src.services.browser.lease import profile_lease

    pm, _bl, data, _, _, _, _, _exe_159 = _camoufox_test_env(tmp_path, monkeypatch)
    pdir = data / "swap_during_pid"
    pdir.mkdir()
    (pdir / "compatibility.ini").write_text(
        f"[Compatibility]\nLastVersion={cores.CAMOUFOX_VERSION}_1/1\n"
    )
    pm.profiles["swap_during_pid"] = Profile(
        "swap_during_pid",
        os_type="linux",
        engine="camoufox",
        core_version=cores.CAMOUFOX_VERSION,
    )
    pm.save_profiles(strict=True)

    dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_proc.wait(timeout=5)
    live_proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    orig_guard = cores.firefox_native_lock_guard
    try:
        modes = [False] if os.name == "nt" else [True, False]
        for use_dir_fd in modes:
            monkeypatch.setattr(cores, "_SUPPORTS_CLEANUP_DIR_FD", use_dir_fd)
            lock_path = pdir / "lock"
            if lock_path.is_symlink():
                lock_path.unlink()
            _make_symlink(lock_path, f"127.0.0.1:{dead_proc.pid}")

            swapped = False

            def fake_pid_alive(_pid, _live=live_proc.pid, _lp=lock_path):
                nonlocal swapped
                if not swapped:
                    swapped = True
                    _lp.unlink()
                    _make_symlink(_lp, f"127.0.0.1:{_live}")
                return False

            monkeypatch.setattr(lease, "_is_local_pid_alive", fake_pid_alive)
            with (
                profile_lease(pdir),
                pytest.raises(cores.CoreError, match="native profile lock"),
            ):
                cores.resolve_camoufox_launch_target(
                    "swap_during_pid", pdir, cores.CAMOUFOX_VERSION
                )
            assert swapped is True
            assert lock_path.is_symlink()
            assert os.readlink(lock_path) == f"127.0.0.1:{live_proc.pid}"

            # Also refuse when link is replaced after the guard yields, right before unlink.
            monkeypatch.setattr(lease, "_is_local_pid_alive", lambda _pid: False)
            lock_path.unlink()
            _make_symlink(lock_path, f"127.0.0.1:{dead_proc.pid}")
            swapped_after = False

            @contextmanager
            def post_guard_swap(source: Path, *, dir_fd: int | None = None, _lp=lock_path):
                nonlocal swapped_after
                with orig_guard(source, dir_fd=dir_fd) as verified_lock:
                    if not swapped_after:
                        swapped_after = True
                        _lp.unlink()
                        _make_symlink(_lp, f"127.0.0.1:{live_proc.pid}")
                    yield verified_lock

            monkeypatch.setattr(cores, "firefox_native_lock_guard", post_guard_swap)
            with (
                profile_lease(pdir),
                pytest.raises(cores.CoreError, match="native profile lock"),
            ):
                cores.resolve_camoufox_launch_target(
                    "swap_during_pid", pdir, cores.CAMOUFOX_VERSION
                )
            assert swapped_after is True
            assert lock_path.is_symlink()
            assert os.readlink(lock_path) == f"127.0.0.1:{live_proc.pid}"
            monkeypatch.setattr(cores, "firefox_native_lock_guard", orig_guard)
    finally:
        if live_proc.stdin:
            live_proc.stdin.close()
        live_proc.wait(timeout=5)


def test_cleanup_rejects_out_of_range_pids_without_unlink(tmp_path, monkeypatch):
    from src.services.browser import lease
    from src.services.browser.lease import profile_lease

    pdir = tmp_path / "pid_bounds"
    pdir.mkdir()
    lock_path = pdir / "lock"

    # POSIX signed 32-bit boundary: 2147483648+ must fail closed without OverflowError or os.kill.
    monkeypatch.setattr(lease, "_max_os_pid", lambda: 0x7FFF_FFFF)
    kill_calls: list[int] = []

    def spy_kill(pid: int, sig: int) -> None:
        kill_calls.append(pid)
        raise ProcessLookupError(pid)

    if os.name != "nt":
        monkeypatch.setattr(lease.os, "kill", spy_kill)

    for bad_pid in ("2147483648", "4294967296", "99999999999999999999", "0"):
        if lock_path.is_symlink():
            lock_path.unlink()
        _make_symlink(lock_path, f"127.0.0.1:{bad_pid}")
        with (
            profile_lease(pdir),
            pytest.raises(cores.CoreError, match="native profile lock"),
        ):
            cores.cleanup_stale_transient_lockfiles(pdir)
        assert lock_path.is_symlink()
    assert kill_calls == []
    assert lease._is_local_pid_alive(2147483648) is None
    assert lease._is_local_pid_alive(0) is None

    if os.name != "nt":
        lock_path.unlink()
        _make_symlink(lock_path, "127.0.0.1:2147483647")
        with profile_lease(pdir):
            assert cores.cleanup_stale_transient_lockfiles(pdir) == ["lock"]
        assert kill_calls == [2147483647]
        assert not lock_path.is_symlink()

    # Windows unsigned 32-bit boundary: 4294967296 must be rejected before probing; 4294967295 allowed.
    monkeypatch.setattr(lease, "_max_os_pid", lambda: 0xFFFF_FFFF)
    probed: list[int] = []

    def fake_probe(pid: int) -> bool | None:
        probed.append(pid)
        return False

    monkeypatch.setattr(lease, "_is_local_pid_alive", fake_probe)
    if lock_path.is_symlink():
        lock_path.unlink()
    _make_symlink(lock_path, "127.0.0.1:4294967296")
    with (
        profile_lease(pdir),
        pytest.raises(cores.CoreError, match="native profile lock"),
    ):
        cores.cleanup_stale_transient_lockfiles(pdir)
    assert probed == []
    assert lock_path.is_symlink()

    lock_path.unlink()
    _make_symlink(lock_path, "127.0.0.1:4294967295")
    with profile_lease(pdir):
        assert cores.cleanup_stale_transient_lockfiles(pdir) == ["lock"]
    assert probed == [4294967295]
    assert not lock_path.is_symlink()


def test_strict_cleanup_probes_busy_parentlock_without_transient_symlinks(tmp_path, monkeypatch):
    from src.models.profile import Profile
    from src.services.browser.lease import profile_lease

    pm, _bl, data, _, _, _, _, exe_159 = _camoufox_test_env(tmp_path, monkeypatch)
    pdir = data / "busy_parent_only"
    pdir.mkdir()
    (pdir / "compatibility.ini").write_text(
        f"[Compatibility]\nLastVersion={cores.CAMOUFOX_VERSION}_1/1\n"
    )
    lock_name = "parent.lock" if os.name == "nt" else ".parentlock"
    native_lock = pdir / lock_name
    native_lock.write_bytes(b"")
    pm.profiles["busy_parent_only"] = Profile(
        "busy_parent_only",
        os_type="linux",
        engine="camoufox",
        core_version=cores.CAMOUFOX_VERSION,
    )
    pm.save_profiles(strict=True)

    proc = _hold_native_lock_subprocess(native_lock)
    try:
        with (
            profile_lease(pdir),
            pytest.raises(cores.CoreError, match="native profile lock"),
        ):
            cores.resolve_camoufox_launch_target("busy_parent_only", pdir, cores.CAMOUFOX_VERSION)
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=5)

    with profile_lease(pdir):
        exe, pending = cores.resolve_camoufox_launch_target(
            "busy_parent_only", pdir, cores.CAMOUFOX_VERSION
        )
    assert exe == exe_159
    assert pending is False
