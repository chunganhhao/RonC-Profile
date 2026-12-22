import errno
import hashlib
import json
import sys
import zipfile
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chrome_engine import fetch
from chrome_engine.release import Asset, Release
from src.services.browser import cores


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
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", "/Volumes/NONEXISTENT_CODEX_S8_TEST_VOL/chrome")
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", "/Volumes/NONEXISTENT_CODEX_S8_TEST_VOL/camoufox")
    monkeypatch.setattr(app_config.sys, "platform", "darwin")
    monkeypatch.setattr(chrome_release.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(app_config.os.path, "ismount", lambda _p: False)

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
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setattr(cores, "host_platform", lambda: "macos")
    monkeypatch.setattr(cores.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(cores.platform, "system", lambda: "Darwin")

    def _stage_bundle(ver: str) -> Path:
        root = staging / "camoufox" / ver
        exe = root / "Camoucat.app" / "Contents" / "MacOS" / "camoucat"
        res = root / "Camoucat.app" / "Contents" / "Resources"
        exe.parent.mkdir(parents=True, exist_ok=True)
        res.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(f"bin-{ver}".encode())
        (res / "application.ini").write_text(f"[App]\nVersion={ver}\n", encoding="utf-8")
        marker = root / ".ronc-core.json"
        rel = cores.CAMOUFOX_RELEASES[ver]
        marker.write_text(
            json.dumps(
                {
                    "version": ver,
                    "sha256": rel.asset_for("macos").sha256,
                    "executable": "Camoucat.app/Contents/MacOS/camoucat",
                }
            )
        )
        return exe

    exe_158 = _stage_bundle(cores.CAMOUFOX_LEGACY_VERSION)
    exe_159 = _stage_bundle(cores.CAMOUFOX_VERSION)
    monkeypatch.setattr(
        cores,
        "fetch",
        type(
            "F",
            (),
            {
                "engine_home": staticmethod(lambda: tmp_path / "chrome_home"),
                "installed_executable": staticmethod(lambda ver=None: None),
                "installed_release": staticmethod(
                    lambda rel, sroot: (
                        (sroot / rel.version / "Camoucat.app/Contents/MacOS/camoucat")
                        if (sroot / rel.version / ".ronc-core.json").is_file()
                        else None
                    )
                ),
            },
        ),
    )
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
    from src.ui.actions import cookies as cookie_actions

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

    # 3. Desktop on_reset_fingerprint refuses while pending without deleting fingerprint.json.
    logs = []
    reset_cb = []
    confirm_cb = []
    monkeypatch.setattr(cookie_actions, "DATA_DIR", str(data))
    monkeypatch.setattr(
        cookie_actions,
        "open_cookie_dialog",
        lambda _page, _name, _fp_line, _on_exp, _on_imp, on_reset: reset_cb.append(on_reset),
    )
    monkeypatch.setattr(
        cookie_actions,
        "open_confirm_dialog",
        lambda _page, _name, fn, **_kw: confirm_cb.append(fn),
    )
    cookie_actions.manage_cookies(
        SimpleNamespace(), "pend_r", SimpleNamespace(), pm, bl, logs.append
    )
    assert len(reset_cb) == 1
    reset_cb[0]()
    assert len(confirm_cb) == 1
    confirm_cb[0]()
    assert (pdir / "fingerprint.json").is_file()
    assert any("pending" in m.lower() for m in logs)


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
