import hashlib
import io
import json
import os
import tarfile
import time
import zipfile

import pytest

from chrome_engine import fetch, release
from chrome_engine.fetch import FetchError
from chrome_engine.release import Asset, Release


def _zip(path, files):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)


def _tar_xz(path, files):
    with tarfile.open(path, "w:xz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))


def _release(archive, kind, executable, version="1.0.0", sha=None):
    data = archive.read_bytes()
    asset = Asset(
        url=archive.as_uri(),
        sha256=sha or hashlib.sha256(data).hexdigest(),
        size=len(data),
        kind=kind,
        executable=executable,
    )
    return Release(version=version, assets={"test": asset})


@pytest.fixture
def fake_release(monkeypatch):
    registered = {}

    def register(rel):
        registered[rel.version] = rel
        return rel

    monkeypatch.setattr(release, "RELEASES", registered)
    monkeypatch.setattr(
        fetch, "get_release", lambda v=None: registered[v or next(iter(registered))]
    )
    return register


def test_install_zip(tmp_path, fake_release):
    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome-win/chrome.exe": b"MZ", "chrome-win/chrome.dll": b"x"})
    rel = fake_release(_release(archive, "zip", "chrome-win/chrome.exe"))
    home = tmp_path / "home"
    progress = []
    exe = fetch.install(
        rel.version, home=home, host="test", progress=lambda d, t: progress.append((d, t))
    )
    assert exe == home / "1.0.0" / "chrome-win" / "chrome.exe"
    assert exe.read_bytes() == b"MZ"
    assert progress and progress[-1][0] == progress[-1][1]
    marker = json.loads((home / "1.0.0" / fetch.MARKER).read_text())
    assert marker["executable"] == "chrome-win/chrome.exe"
    assert fetch.installed_executable(rel.version, home) == exe
    assert not list(home.glob("*.part"))


def test_install_tar_xz_and_fallback_executable_search(tmp_path, fake_release):
    archive = tmp_path / "b.tar.xz"
    _tar_xz(archive, {"renamed-dir/chrome": b"#!bin", "renamed-dir/lib.so": b"x"})
    rel = fake_release(_release(archive, "tar.xz", "expected-dir/chrome"))
    exe = fetch.install(rel.version, home=tmp_path / "home", host="test")
    assert exe.name == "chrome"
    assert exe.parent.name == "renamed-dir"


def test_install_is_idempotent(tmp_path, fake_release, monkeypatch):
    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome.exe": b"MZ"})
    rel = fake_release(_release(archive, "zip", "chrome.exe"))
    home = tmp_path / "home"
    first = fetch.install(rel.version, home=home, host="test")
    monkeypatch.setattr(fetch, "download", lambda *a, **k: pytest.fail("downloaded twice"))
    assert fetch.install(rel.version, home=home, host="test") == first


def test_checksum_mismatch_leaves_nothing(tmp_path, fake_release):
    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome.exe": b"MZ"})
    rel = fake_release(_release(archive, "zip", "chrome.exe", sha="0" * 64))
    home = tmp_path / "home"
    with pytest.raises(FetchError, match="Checksum mismatch"):
        fetch.install(rel.version, home=home, host="test")
    assert fetch.installed_executable(rel.version, home) is None
    assert list(home.iterdir()) == []


def test_missing_executable_rolls_back(tmp_path, fake_release):
    archive = tmp_path / "b.zip"
    _zip(archive, {"readme.txt": b"no browser here"})
    rel = fake_release(_release(archive, "zip", "chrome.exe"))
    home = tmp_path / "home"
    with pytest.raises(FetchError, match="not found"):
        fetch.install(rel.version, home=home, host="test")
    assert not (home / rel.version).exists()
    assert list(home.iterdir()) == []


def test_path_traversal_is_refused(tmp_path, fake_release):
    archive = tmp_path / "b.zip"
    _zip(archive, {"../evil.exe": b"MZ", "chrome.exe": b"MZ"})
    rel = fake_release(_release(archive, "zip", "chrome.exe"))
    with pytest.raises(FetchError, match="Unsafe path"):
        fetch.install(rel.version, home=tmp_path / "home", host="test")
    assert not (tmp_path / "evil.exe").exists()


def test_download_error_is_wrapped(tmp_path, fake_release):
    missing = tmp_path / "missing.zip"
    asset = Asset(url=missing.as_uri(), sha256="0" * 64, size=1, kind="zip", executable="x")
    fake_release(Release(version="2.0.0", assets={"test": asset}))
    with pytest.raises(FetchError, match="Download failed"):
        fetch.install("2.0.0", home=tmp_path / "home", host="test")


def test_marker_without_executable_is_not_installed(tmp_path, fake_release):
    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome.exe": b"MZ"})
    rel = fake_release(_release(archive, "zip", "chrome.exe"))
    home = tmp_path / "home"
    exe = fetch.install(rel.version, home=home, host="test")
    exe.unlink()
    assert fetch.installed_executable(rel.version, home) is None


def test_uninstall(tmp_path, fake_release):
    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome.exe": b"MZ"})
    rel = fake_release(_release(archive, "zip", "chrome.exe"))
    home = tmp_path / "home"
    fetch.install(rel.version, home=home, host="test")
    assert fetch.uninstall(rel.version, home=home) is True
    assert fetch.uninstall(rel.version, home=home) is False


def test_engine_home_override(monkeypatch, tmp_path):
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", str(tmp_path))
    assert fetch.engine_home() == tmp_path


@pytest.mark.filterwarnings("ignore:Python 3.14 will:DeprecationWarning")
def test_old_python_extraction_skips_links(tmp_path, fake_release, monkeypatch):
    """Without tarfile filters, symlinks and devices are dropped, not followed."""
    archive = tmp_path / "b.tar.xz"
    with tarfile.open(archive, "w:xz") as tf:
        link = tarfile.TarInfo("dir/escape")
        link.type = tarfile.SYMTYPE
        link.linkname = str(tmp_path / "outside")
        tf.addfile(link)
        info = tarfile.TarInfo("dir/chrome")
        info.size = 2
        tf.addfile(info, io.BytesIO(b"#!"))
    rel = fake_release(_release(archive, "tar.xz", "dir/chrome"))
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    exe = fetch.install(rel.version, home=tmp_path / "home", host="test")
    assert exe.read_bytes() == b"#!"
    assert not (exe.parent / "escape").exists()
    assert not (exe.parent / "escape").is_symlink()


def test_unpack_keeps_a_copy_another_process_finished_first(tmp_path, fake_release):
    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome-win/chrome.exe": b"MZ"})
    rel = fake_release(_release(archive, "zip", "chrome-win/chrome.exe"))
    home = tmp_path / "home"
    first = fetch.install(rel.version, home=home, host="test")
    (first.parent / "in-use").write_text("running")
    # A second installer that downloaded in parallel must not replace it.
    again = fetch.unpack(rel, rel.assets["test"], archive, home)
    assert again == first
    assert (first.parent / "in-use").exists()
    assert [p.name for p in home.iterdir() if p.name.startswith(".")] == []


def test_install_removes_leftovers_of_killed_installs(tmp_path, fake_release):
    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome-win/chrome.exe": b"MZ"})
    rel = fake_release(_release(archive, "zip", "chrome-win/chrome.exe"))
    home = tmp_path / "home"
    home.mkdir()
    part = home / "1.0.0.zip.111.part"
    part.write_bytes(b"x")
    staging = home / ".1.0.0-abc123"
    (staging / "chrome-win").mkdir(parents=True)
    fetch.install(rel.version, home=home, host="test")
    assert not part.exists()
    assert not staging.exists()
    assert not (home / "1.0.0.lock").exists()


def test_install_waits_for_the_process_holding_the_lock(tmp_path, fake_release, monkeypatch):
    import threading

    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome-win/chrome.exe": b"MZ"})
    rel = fake_release(_release(archive, "zip", "chrome-win/chrome.exe"))
    home = tmp_path / "home"
    home.mkdir()
    # Another live process (our parent) holds the install lock and is downloading.
    lock = home / "1.0.0.lock"
    lock.write_text(str(os.getppid()))
    (home / f"1.0.0.zip.{os.getppid()}.part").write_bytes(b"x" * 10)
    monkeypatch.setattr(fetch, "_POLL_SECONDS", 0.05)

    def finish_other():
        time.sleep(0.3)
        fetch.unpack(rel, rel.assets["test"], archive, home)
        lock.unlink()

    downloads = []
    monkeypatch.setattr(fetch, "download", lambda *a, **k: downloads.append(1))
    threading.Thread(target=finish_other).start()
    progress = []
    exe = fetch.install(
        rel.version, home=home, host="test", progress=lambda d, t: progress.append(d)
    )
    assert exe == home / "1.0.0" / "chrome-win" / "chrome.exe"
    assert downloads == []  # waited instead of downloading again
    assert progress and progress[0] == 10


def test_lock_of_a_dead_process_is_taken_over(tmp_path, fake_release, monkeypatch):
    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome-win/chrome.exe": b"MZ"})
    rel = fake_release(_release(archive, "zip", "chrome-win/chrome.exe"))
    home = tmp_path / "home"
    home.mkdir()
    (home / "1.0.0.lock").write_text("999999")
    monkeypatch.setattr(fetch, "_pid_alive", lambda pid: False)
    exe = fetch.install(rel.version, home=home, host="test")
    assert exe.read_bytes() == b"MZ"
    assert not (home / "1.0.0.lock").exists()


def test_unpack_never_removes_a_finished_install(tmp_path, fake_release, monkeypatch):
    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome-win/chrome.exe": b"MZ"})
    rel = fake_release(_release(archive, "zip", "chrome-win/chrome.exe"))
    home = tmp_path / "home"
    first = fetch.install(rel.version, home=home, host="test")
    # Pretend the finished-install check raced: the rename must still not delete it.
    calls = iter([None])
    real = fetch.installed_executable
    monkeypatch.setattr(fetch, "installed_executable", lambda *a, **k: next(calls, real(*a, **k)))
    again = fetch.unpack(rel, rel.assets["test"], archive, home)
    assert again == first
    assert first.read_bytes() == b"MZ"


def test_external_volume_unmounted_refused(tmp_path, fake_release, monkeypatch):
    from pathlib import Path

    from src.core import config as app_config

    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome": b"ELF"})
    rel = fake_release(_release(archive, "zip", "chrome"))
    missing_vol_home = Path("/Volumes/RONC_MISSING_TEST_VOL/chrome")

    monkeypatch.setattr(app_config.sys, "platform", "darwin")
    monkeypatch.setattr(app_config.os.path, "ismount", lambda _p: False)
    assert fetch.installed_release(rel, missing_vol_home) is None
    with pytest.raises(app_config.StorageVolumeUnmountedError):
        fetch.install_release(rel, rel.assets["test"], missing_vol_home)
    with pytest.raises(app_config.StorageVolumeUnmountedError):
        fetch.uninstall(rel.version, home=missing_vol_home)
    assert not missing_vol_home.exists()


def test_install_release_volume_swap_preserves_replacement_lock_and_fails_closed(
    tmp_path, fake_release, monkeypatch
):
    from src.core import config as app_config

    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome": b"ELF"})
    rel = fake_release(_release(archive, "zip", "chrome"))

    vol_a = tmp_path / "vol_a" / "chrome"
    vol_b = tmp_path / "vol_b" / "chrome"
    vol_a.mkdir(parents=True)
    vol_b.mkdir(parents=True)
    (vol_b / "1.0.0.lock").write_text("other-volume-owner", encoding="utf-8")
    (vol_b / "sentinel.txt").write_text("keep-me", encoding="utf-8")

    # Simulate an unpinned root path swapping to vol_b mid-install while PinnedStorageRoot
    # retains an open FD + original StorageIdentity for vol_a and rejects the swap.
    mount_dir = tmp_path / "mnt_chrome"
    mount_dir.symlink_to(vol_a)
    real_pin = fetch._pin_storage_root
    swapped = [False]

    class _SwapAwarePinnedRoot:
        def __init__(self, target):
            self._inner = real_pin(target.resolve() if target == mount_dir else target)
            self.data_dir = target

        def __enter__(self):
            self._inner.__enter__()
            self.fd = self._inner.fd
            self.identity = self._inner.identity
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def verify(self):
            if swapped[0]:
                raise app_config.StorageVolumeUnmountedError("volume swapped mid-operation")
            return self._inner.verify()

        def exists_or_symlink(self, name: str) -> bool:
            self.verify()
            return self._inner.exists_or_symlink(name)

        def rename_child(self, src_name: str, dst_name: str) -> None:
            self.verify()
            self._inner.rename_child(src_name, dst_name)

        def remove_child_tree(self, name: str, *, ignore_errors: bool = False, **kwargs) -> None:
            self.verify()
            self._inner.remove_child_tree(name, ignore_errors=ignore_errors, **kwargs)

        def __getattr__(self, name: str):
            self.verify()
            return getattr(self._inner, name)

    monkeypatch.setattr(fetch, "_require_mounted", lambda _home: None)
    monkeypatch.setattr(fetch, "_pin_storage_root", lambda target: _SwapAwarePinnedRoot(target))

    def _swap_during_prepare(_staging, _exe):
        mount_dir.unlink()
        mount_dir.symlink_to(vol_b)
        swapped[0] = True

    with pytest.raises(app_config.StorageVolumeUnmountedError):
        fetch.install_release(rel, rel.assets["test"], mount_dir, prepare=_swap_during_prepare)

    # Replacement volume B's own lock and sentinel are completely untouched and no build was published.
    assert (vol_b / "1.0.0.lock").read_text(encoding="utf-8") == "other-volume-owner"
    assert (vol_b / "sentinel.txt").read_text(encoding="utf-8") == "keep-me"
    assert not (vol_b / "1.0.0").exists()
    assert [p.name for p in vol_b.iterdir()] in (
        ["1.0.0.lock", "sentinel.txt"],
        ["sentinel.txt", "1.0.0.lock"],
    )

    # Direct uninstall against a swapped root also fails closed without deleting vol_b's version dir.
    (vol_b / "1.0.0").mkdir()
    (vol_b / "1.0.0" / "chrome").write_bytes(b"vol-b-build")
    mount_dir.unlink()
    mount_dir.symlink_to(vol_a)
    (vol_a / "1.0.0").mkdir()
    swapped[0] = False

    class _UninstallSwapPin(_SwapAwarePinnedRoot):
        def exists_or_symlink(self, name: str) -> bool:
            res = super().exists_or_symlink(name)
            swapped[0] = True
            mount_dir.unlink()
            mount_dir.symlink_to(vol_b)
            return res

    monkeypatch.setattr(fetch, "_pin_storage_root", lambda target: _UninstallSwapPin(target))
    with pytest.raises(app_config.StorageVolumeUnmountedError):
        fetch.uninstall(rel.version, home=mount_dir)
    assert (vol_b / "1.0.0" / "chrome").read_bytes() == b"vol-b-build"


def test_install_release_volume_swap_during_http_wait_writes_zero_bytes_to_replacement(
    tmp_path, fake_release, monkeypatch
):
    import http.server
    import threading

    from src.core import config as app_config

    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome": b"ELF" * 2048})
    payload = archive.read_bytes()
    rel = fake_release(_release(archive, "zip", "chrome"))

    vol_a = tmp_path / "vol_a" / "chrome"
    vol_b = tmp_path / "vol_b" / "chrome"
    vol_a.mkdir(parents=True)
    vol_b.mkdir(parents=True)
    (vol_b / "1.0.0.lock").write_text("other-volume-owner", encoding="utf-8")
    (vol_b / "sentinel.txt").write_text("keep-me", encoding="utf-8")

    def _snapshot(root):
        return sorted(
            (p.relative_to(root).as_posix(), p.read_bytes()) for p in root.rglob("*") if p.is_file()
        )

    vol_b_before = _snapshot(vol_b)

    mount_dir = tmp_path / "mnt_http_chrome"
    mount_dir.symlink_to(vol_a)
    real_pin = fetch._pin_storage_root
    swapped = [False]

    class _SwapAwarePin:
        def __init__(self, target):
            self._inner = real_pin(target.resolve() if target == mount_dir else target)
            self.data_dir = target

        def __enter__(self):
            self._inner.__enter__()
            self.fd = self._inner.fd
            self.identity = self._inner.identity
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def verify(self):
            if swapped[0]:
                raise app_config.StorageVolumeUnmountedError("volume swapped during HTTP wait")
            return self._inner.verify()

        def __getattr__(self, name: str):
            self.verify()
            return getattr(self._inner, name)

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            # Swap volume BEFORE sending HTTP headers (after urlopen has entered flight).
            mount_dir.unlink()
            mount_dir.symlink_to(vol_b)
            swapped[0] = True
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        http_asset = Asset(
            url=f"http://127.0.0.1:{server.server_port}/chrome.zip",
            sha256=rel.assets["test"].sha256,
            size=len(payload),
            kind="zip",
            executable="chrome",
        )
        http_rel = Release(version="1.0.0", assets={"test": http_asset})
        monkeypatch.setattr(fetch, "_require_mounted", lambda _home: None)
        monkeypatch.setattr(fetch, "_pin_storage_root", lambda target: _SwapAwarePin(target))
        with pytest.raises(app_config.StorageVolumeUnmountedError):
            fetch.install_release(http_rel, http_asset, mount_dir)
    finally:
        server.shutdown()
        server.server_close()

    assert _snapshot(vol_b) == vol_b_before
    assert not any(p.name.endswith(".part") for p in vol_b.iterdir())
    assert not (vol_b / "1.0.0").exists()


def test_install_release_py310_rmtree_fallback_uninstall_and_leftovers(
    tmp_path, fake_release, monkeypatch
):
    from src.core import config as app_config

    archive = tmp_path / "b.zip"
    _zip(archive, {"nested/chrome": b"MZ", "nested/sub/data.bin": b"123"})
    rel = fake_release(_release(archive, "zip", "nested/chrome"))

    victim = tmp_path / "outside_victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("must-survive", encoding="utf-8")

    home = tmp_path / "home"
    stale = home / ".1.0.0-stale"
    (stale / "nested" / "sub").mkdir(parents=True)
    (stale / "nested" / "sub" / "junk.txt").write_text("junk", encoding="utf-8")
    (stale / "nested" / "escape").symlink_to(victim)
    (home / "1.0.0.zip.111.part").write_bytes(b"partial")

    monkeypatch.setattr(app_config, "_SHUTIL_RMTREE_SUPPORTS_DIR_FD", False)
    exe = fetch.install(rel.version, home=home, host="test")
    assert exe.is_file()
    assert not stale.exists()
    assert not (home / "1.0.0.zip.111.part").exists()
    assert (victim / "keep.txt").read_text(encoding="utf-8") == "must-survive"

    (home / "1.0.0" / "escape_link").symlink_to(victim)
    assert fetch.uninstall(rel.version, home=home) is True
    assert not (home / "1.0.0").exists()
    assert (victim / "keep.txt").read_text(encoding="utf-8") == "must-survive"

    # Also exercise remove_staged_delete with the Python 3.10 fallback.
    data_root = tmp_path / "profiles"
    (data_root / "p1" / "sub").mkdir(parents=True)
    (data_root / "p1" / "sub" / "cookie.db").write_bytes(b"sqlite")
    (data_root / "p1" / "escape").symlink_to(victim)
    with app_config.PinnedStorageRoot(data_root) as pinned:
        entry = pinned.stage_profile_for_delete("p1")
        pinned.remove_staged_delete(entry)
    assert not (data_root / "p1").exists()
    assert (victim / "keep.txt").read_text(encoding="utf-8") == "must-survive"


def test_install_release_dangling_lock_symlink_and_invalid_lock_do_not_hang(tmp_path, fake_release):
    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome.exe": b"MZ"})
    rel = fake_release(_release(archive, "zip", "chrome.exe"))

    # Case 1: dangling lock symlink is safely removed via verified dir_fd and install succeeds.
    home1 = tmp_path / "home1"
    home1.mkdir()
    (home1 / "1.0.0.lock").symlink_to(tmp_path / "does_not_exist")
    exe1 = fetch.install(rel.version, home=home1, host="test")
    assert exe1.read_bytes() == b"MZ"
    assert not (home1 / "1.0.0.lock").exists()

    # Case 2: symlink lock pointing at an outside file removes only the symlink, not its target.
    home2 = tmp_path / "home2"
    home2.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("protected", encoding="utf-8")
    (home2 / "1.0.0.lock").symlink_to(victim)
    exe2 = fetch.install(rel.version, home=home2, host="test")
    assert exe2.read_bytes() == b"MZ"
    assert victim.read_text(encoding="utf-8") == "protected"

    # Case 3: directory lock fails finitely with FetchError instead of spinning.
    home3 = tmp_path / "home3"
    home3.mkdir()
    (home3 / "1.0.0.lock").mkdir()
    with pytest.raises(FetchError, match="Invalid install lock entry"):
        fetch.install(rel.version, home=home3, host="test")
    assert (home3 / "1.0.0.lock").is_dir()


def test_install_release_and_unpack_volume_swap_before_initial_mkdir_fail_closed(
    tmp_path, fake_release, monkeypatch
):
    import http.server
    import threading

    from src.core import config as app_config

    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome": b"ELF"})
    payload = archive.read_bytes()
    rel = fake_release(_release(archive, "zip", "chrome"))

    vol_a = tmp_path / "vol_a_root"
    vol_b = tmp_path / "vol_b_root"
    vol_a.mkdir()
    vol_b.mkdir()
    (vol_b / "sentinel.txt").write_text("keep-me", encoding="utf-8")

    def _snapshot(root):
        return sorted(
            (p.relative_to(root).as_posix(), p.read_bytes() if p.is_file() else None)
            for p in root.rglob("*")
        )

    vol_b_before = _snapshot(vol_b)

    mount_dir = tmp_path / "mnt_pre_mkdir"
    mount_dir.symlink_to(vol_a)
    nested_home = mount_dir / "RonC-Profile-Storage" / "chrome"
    real_pin = fetch._pin_storage_root
    swapped = [False]

    class _SwapAwarePin:
        def __init__(self, target):
            resolved = (
                target.resolve()
                if target == mount_dir or target.parent.parent == mount_dir
                else target
            )
            self._inner = real_pin(resolved)
            self.data_dir = target

        def __enter__(self):
            self._inner.__enter__()
            self.fd = self._inner.fd
            self.identity = self._inner.identity
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def verify(self):
            if swapped[0]:
                raise app_config.StorageVolumeUnmountedError("volume swapped before initial mkdir")
            return self._inner.verify()

        def __getattr__(self, name: str):
            self.verify()
            return getattr(self._inner, name)

    gets = [0]

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            gets[0] += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            return

    def _swap_right_after_mount_check(_home):
        if not swapped[0]:
            mount_dir.unlink()
            mount_dir.symlink_to(vol_b)
            swapped[0] = True

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        http_asset = Asset(
            url=f"http://127.0.0.1:{server.server_port}/chrome.zip",
            sha256=rel.assets["test"].sha256,
            size=len(payload),
            kind="zip",
            executable="chrome",
        )
        http_rel = Release(version="1.0.0", assets={"test": http_asset})
        monkeypatch.setattr(fetch, "_require_mounted", _swap_right_after_mount_check)
        monkeypatch.setattr(fetch, "_pin_storage_root", lambda target: _SwapAwarePin(target))

        with pytest.raises(app_config.StorageVolumeUnmountedError):
            fetch.install_release(http_rel, http_asset, nested_home)
        assert _snapshot(vol_b) == vol_b_before
        assert gets[0] == 0

        # Direct unpack() against non-existent home also fails closed on pre-mkdir swap.
        mount_dir.unlink()
        mount_dir.symlink_to(vol_a)
        swapped[0] = False
        with pytest.raises(app_config.StorageVolumeUnmountedError):
            fetch.unpack(rel, rel.assets["test"], archive, nested_home)
        assert _snapshot(vol_b) == vol_b_before
    finally:
        server.shutdown()
        server.server_close()


def test_install_release_concurrent_two_processes_single_download_and_no_part_deletion(tmp_path):
    import http.server
    import subprocess
    import sys
    import threading
    from pathlib import Path

    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome-win/chrome.exe": b"MZ" * 1024})
    payload = archive.read_bytes()
    sha = hashlib.sha256(payload).hexdigest()

    gets = [0]
    get_lock = threading.Lock()

    class _SlowHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            with get_lock:
                gets[0] += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            half = len(payload) // 2
            self.wfile.write(payload[:half])
            self.wfile.flush()
            time.sleep(0.3)
            self.wfile.write(payload[half:])

        def log_message(self, *_args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    home = tmp_path / "shared_home"
    home.mkdir()
    go_flag = tmp_path / "go.flag"
    child_code = f"""
import sys, time
from pathlib import Path
from chrome_engine import fetch
from chrome_engine.release import Asset, Release

home = Path({str(home)!r})
go = Path({str(go_flag)!r})
ready = Path(sys.argv[1])
ready.write_text("1")
while not go.exists():
    time.sleep(0.01)
asset = Asset(
    url="http://127.0.0.1:{server.server_port}/chrome.zip",
    sha256={sha!r},
    size={len(payload)},
    kind="zip",
    executable="chrome-win/chrome.exe",
)
rel = Release(version="1.0.0", assets={{"test": asset}})
exe = fetch.install_release(rel, asset, home)
print(str(exe))
"""
    repo_root = str(Path(__file__).resolve().parents[2])
    env = {**os.environ, "PYTHONPATH": repo_root}
    try:
        ready_a = tmp_path / "ready_a"
        ready_b = tmp_path / "ready_b"
        p_a = subprocess.Popen(
            [sys.executable, "-c", child_code, str(ready_a)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        p_b = subprocess.Popen(
            [sys.executable, "-c", child_code, str(ready_b)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        deadline = time.monotonic() + 10.0
        while not (ready_a.exists() and ready_b.exists()) and time.monotonic() < deadline:
            time.sleep(0.01)
        go_flag.write_text("go")
        out_a, err_a = p_a.communicate(timeout=20)
        out_b, err_b = p_b.communicate(timeout=20)
    finally:
        server.shutdown()
        server.server_close()

    assert p_a.returncode == 0, f"proc A failed: {err_a}"
    assert p_b.returncode == 0, f"proc B failed: {err_b}"
    expected_exe = str(home / "1.0.0" / "chrome-win" / "chrome.exe")
    assert out_a.strip() == expected_exe
    assert out_b.strip() == expected_exe
    assert gets[0] == 1
    assert (home / "1.0.0" / "chrome-win" / "chrome.exe").read_bytes() == b"MZ" * 1024
    assert [p.name for p in sorted(home.iterdir())] == ["1.0.0"]


def _run_two_process_http_race(
    tmp_path,
    home,
    payload,
    sha,
    *,
    script_a,
    script_b=None,
    delay_s=0.25,
    env_a=None,
    env_b=None,
):
    import http.server
    import subprocess
    import sys
    import threading
    from pathlib import Path

    gets = [0]
    get_lock = threading.Lock()

    class _SlowHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            with get_lock:
                gets[0] += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            half = len(payload) // 2
            self.wfile.write(payload[:half])
            self.wfile.flush()
            time.sleep(delay_s)
            self.wfile.write(payload[half:])

        def log_message(self, *_args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    repo_root = str(Path(__file__).resolve().parents[2])
    base_env = {**os.environ, "PYTHONPATH": repo_root}
    proc_env_a = {**base_env, **(env_a or {})}
    proc_env_b = {**base_env, **(env_b or {})}
    try:
        p_a = subprocess.Popen(
            [sys.executable, "-c", script_a.replace("__PORT__", str(server.server_port))],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=proc_env_a,
        )
        p_b = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (script_b or script_a).replace("__PORT__", str(server.server_port)),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=proc_env_b,
        )
        out_a, err_a = p_a.communicate(timeout=30)
        out_b, err_b = p_b.communicate(timeout=30)
    finally:
        server.shutdown()
        server.server_close()
    assert p_a.returncode == 0, f"proc A failed: {err_a}"
    assert p_b.returncode == 0, f"proc B failed: {err_b}"
    return out_a.strip(), out_b.strip(), gets[0]


def test_install_release_two_processes_contending_on_stale_lock_single_download(tmp_path):
    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome-win/chrome.exe": b"MZ" * 1024})
    payload = archive.read_bytes()
    sha = hashlib.sha256(payload).hexdigest()

    home = tmp_path / "stale_race_home"
    home.mkdir()
    (home / "1.0.0.lock").write_text("999999", encoding="utf-8")

    def _mk_child(tag):
        return f"""
import time
from pathlib import Path
from chrome_engine import fetch
from chrome_engine.release import Asset, Release

home = Path({str(home)!r})
Path({str(tmp_path / f"ready_{tag}")!r}).write_text("1")
go = Path({str(tmp_path / "go.flag")!r})
while not (Path({str(tmp_path / "ready_a")!r}).exists() and Path({str(tmp_path / "ready_b")!r}).exists()):
    time.sleep(0.005)
asset = Asset(
    url="http://127.0.0.1:__PORT__/chrome.zip",
    sha256={sha!r},
    size={len(payload)},
    kind="zip",
    executable="chrome-win/chrome.exe",
)
rel = Release(version="1.0.0", assets={{"test": asset}})
print(str(fetch.install_release(rel, asset, home)))
"""

    out_a, out_b, gets = _run_two_process_http_race(
        tmp_path, home, payload, sha, script_a=_mk_child("a"), script_b=_mk_child("b")
    )
    expected_exe = str(home / "1.0.0" / "chrome-win" / "chrome.exe")
    assert out_a == expected_exe and out_b == expected_exe
    assert gets == 1
    assert (home / "1.0.0" / "chrome-win" / "chrome.exe").read_bytes() == b"MZ" * 1024
    assert [p.name for p in sorted(home.iterdir())] == ["1.0.0"]


def test_install_release_paused_before_flock_beyond_old_grace_single_download(tmp_path):
    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome-win/chrome.exe": b"MZ" * 1024})
    payload = archive.read_bytes()
    sha = hashlib.sha256(payload).hexdigest()

    home = tmp_path / "paused_pre_flock_home"
    home.mkdir()
    a_opened = tmp_path / "a_opened.flag"

    script_a = f"""
import errno, time
from pathlib import Path
from chrome_engine import fetch
from chrome_engine.release import Asset, Release

fetch.os.link = lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.ENOTSUP, "no link"))
if fetch.fcntl is not None:
    real_flock = fetch.fcntl.flock
    paused = [False]
    def _paused_flock(fd, op):
        if not paused[0] and op == (fetch.fcntl.LOCK_EX | fetch.fcntl.LOCK_NB):
            paused[0] = True
            Path({str(a_opened)!r}).write_text("1")
            time.sleep(2.5)
        return real_flock(fd, op)
    fetch.fcntl.flock = _paused_flock
elif fetch.os.name == "nt":
    import msvcrt
    real_locking = msvcrt.locking
    paused = [False]
    def _paused_locking(fd, mode, nbytes):
        if not paused[0] and mode == msvcrt.LK_NBLCK:
            paused[0] = True
            Path({str(a_opened)!r}).write_text("1")
            time.sleep(2.5)
        return real_locking(fd, mode, nbytes)
    msvcrt.locking = _paused_locking

home = Path({str(home)!r})
asset = Asset(
    url="http://127.0.0.1:__PORT__/chrome.zip",
    sha256={sha!r},
    size={len(payload)},
    kind="zip",
    executable="chrome-win/chrome.exe",
)
rel = Release(version="1.0.0", assets={{"test": asset}})
print(str(fetch.install_release(rel, asset, home)))
"""
    script_b = f"""
import errno, time
from pathlib import Path
from chrome_engine import fetch
from chrome_engine.release import Asset, Release

fetch.os.link = lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.ENOTSUP, "no link"))
opened = Path({str(a_opened)!r})
while not opened.exists():
    time.sleep(0.01)

home = Path({str(home)!r})
asset = Asset(
    url="http://127.0.0.1:__PORT__/chrome.zip",
    sha256={sha!r},
    size={len(payload)},
    kind="zip",
    executable="chrome-win/chrome.exe",
)
rel = Release(version="1.0.0", assets={{"test": asset}})
print(str(fetch.install_release(rel, asset, home)))
"""
    out_a, out_b, gets = _run_two_process_http_race(
        tmp_path, home, payload, sha, script_a=script_a, script_b=script_b, delay_s=0.2
    )
    expected_exe = str(home / "1.0.0" / "chrome-win" / "chrome.exe")
    assert out_a == expected_exe and out_b == expected_exe
    assert gets == 1
    assert (home / "1.0.0" / "chrome-win" / "chrome.exe").read_bytes() == b"MZ" * 1024
    assert [p.name for p in sorted(home.iterdir())] == ["1.0.0"]


def test_install_release_two_processes_contending_on_dangling_lock_symlink_single_download(
    tmp_path,
):
    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome-win/chrome.exe": b"MZ" * 1024})
    payload = archive.read_bytes()
    sha = hashlib.sha256(payload).hexdigest()

    home = tmp_path / "symlink_race_home"
    home.mkdir()
    (home / "1.0.0.lock").symlink_to(tmp_path / "missing_target")

    def _mk_child(tag):
        return f"""
import time
from pathlib import Path
from chrome_engine import fetch
from chrome_engine.release import Asset, Release

home = Path({str(home)!r})
Path({str(tmp_path / f"sym_ready_{tag}")!r}).write_text("1")
while not (Path({str(tmp_path / "sym_ready_a")!r}).exists() and Path({str(tmp_path / "sym_ready_b")!r}).exists()):
    time.sleep(0.005)
asset = Asset(
    url="http://127.0.0.1:__PORT__/chrome.zip",
    sha256={sha!r},
    size={len(payload)},
    kind="zip",
    executable="chrome-win/chrome.exe",
)
rel = Release(version="1.0.0", assets={{"test": asset}})
print(str(fetch.install_release(rel, asset, home)))
"""

    out_a, out_b, gets = _run_two_process_http_race(
        tmp_path, home, payload, sha, script_a=_mk_child("a"), script_b=_mk_child("b")
    )
    expected_exe = str(home / "1.0.0" / "chrome-win" / "chrome.exe")
    assert out_a == expected_exe and out_b == expected_exe
    assert gets == 1
    assert not (home / "1.0.0.lock").exists()
    assert [p.name for p in sorted(home.iterdir())] == sorted(["1.0.0", fetch._SYMLINK_REAP_GUARD])


def test_install_release_dangling_lock_symlink_distinct_tmpdir_interleaved_single_download(
    tmp_path,
):
    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome-win/chrome.exe": b"MZ" * 1024})
    payload = archive.read_bytes()
    sha = hashlib.sha256(payload).hexdigest()

    home = tmp_path / "distinct_tmp_symlink_home"
    home.mkdir()
    (home / "1.0.0.lock").symlink_to(tmp_path / "missing_target")
    tmp_a = tmp_path / "tmp_a"
    tmp_b = tmp_path / "tmp_b"
    tmp_a.mkdir()
    tmp_b.mkdir()
    a_in_reap = tmp_path / "a_in_reap.flag"

    script_a = f"""
import stat, time
from pathlib import Path
from chrome_engine import fetch
from chrome_engine.release import Asset, Release

real_lstat = fetch.os.lstat
paused = [False]
skip_first = fetch.os.name == "nt" or not hasattr(fetch.os, "O_NOFOLLOW")
seen = [0]

def _interleaved_lstat(path, *args, **kwargs):
    st = real_lstat(path, *args, **kwargs)
    if not paused[0] and str(path).endswith("1.0.0.lock") and stat.S_ISLNK(st.st_mode):
        seen[0] += 1
        if not skip_first or seen[0] >= 2:
            paused[0] = True
            Path({str(a_in_reap)!r}).write_text("1")
            time.sleep(0.5)
    return st

fetch.os.lstat = _interleaved_lstat
home = Path({str(home)!r})
asset = Asset(
    url="http://127.0.0.1:__PORT__/chrome.zip",
    sha256={sha!r},
    size={len(payload)},
    kind="zip",
    executable="chrome-win/chrome.exe",
)
rel = Release(version="1.0.0", assets={{"test": asset}})
print(str(fetch.install_release(rel, asset, home)))
"""
    script_b = f"""
import time
from pathlib import Path
from chrome_engine import fetch
from chrome_engine.release import Asset, Release

flag = Path({str(a_in_reap)!r})
while not flag.exists():
    time.sleep(0.005)
home = Path({str(home)!r})
asset = Asset(
    url="http://127.0.0.1:__PORT__/chrome.zip",
    sha256={sha!r},
    size={len(payload)},
    kind="zip",
    executable="chrome-win/chrome.exe",
)
rel = Release(version="1.0.0", assets={{"test": asset}})
print(str(fetch.install_release(rel, asset, home)))
"""

    env_a = {"TMPDIR": str(tmp_a), "TEMP": str(tmp_a), "TMP": str(tmp_a)}
    env_b = {"TMPDIR": str(tmp_b), "TEMP": str(tmp_b), "TMP": str(tmp_b)}
    out_a, out_b, gets = _run_two_process_http_race(
        tmp_path,
        home,
        payload,
        sha,
        script_a=script_a,
        script_b=script_b,
        delay_s=0.5,
        env_a=env_a,
        env_b=env_b,
    )
    expected_exe = str(home / "1.0.0" / "chrome-win" / "chrome.exe")
    assert out_a == expected_exe and out_b == expected_exe
    assert gets == 1
    assert (home / "1.0.0" / "chrome-win" / "chrome.exe").read_bytes() == b"MZ" * 1024
    assert not (home / "1.0.0.lock").exists()
    assert [p.name for p in sorted(home.iterdir())] == sorted(["1.0.0", fetch._SYMLINK_REAP_GUARD])


def test_install_release_symlink_lock_invalid_guard_and_unsupported_flock_fail_closed(
    tmp_path, fake_release, monkeypatch
):
    import errno

    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome.exe": b"MZ"})
    rel = fake_release(_release(archive, "zip", "chrome.exe"))

    home1 = tmp_path / "symlink_guard_home"
    home1.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    (home1 / "1.0.0.lock").symlink_to(tmp_path / "missing")
    (home1 / fetch._SYMLINK_REAP_GUARD).symlink_to(victim)
    with pytest.raises(FetchError, match="Invalid install lock guard"):
        fetch.install(rel.version, home=home1, host="test")
    assert (home1 / "1.0.0.lock").is_symlink()
    assert victim.read_text(encoding="utf-8") == "keep"

    home2 = tmp_path / "dir_guard_home"
    home2.mkdir()
    (home2 / "1.0.0.lock").symlink_to(tmp_path / "missing")
    (home2 / fetch._SYMLINK_REAP_GUARD).mkdir()
    with pytest.raises(FetchError, match="Invalid install lock guard"):
        fetch.install(rel.version, home=home2, host="test")
    assert (home2 / "1.0.0.lock").is_symlink()

    if fetch.fcntl is not None:
        home3 = tmp_path / "no_flock_guard_home"
        home3.mkdir()
        (home3 / "1.0.0.lock").symlink_to(tmp_path / "missing")
        monkeypatch.setattr(
            fetch.fcntl,
            "flock",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.ENOTSUP, "flock unsupported")),
        )
        with pytest.raises(FetchError, match="does not support exclusive locking"):
            fetch.install(rel.version, home=home3, host="test")
        assert (home3 / "1.0.0.lock").is_symlink()


def test_install_release_refuses_filesystem_without_exclusive_locking(
    tmp_path, fake_release, monkeypatch
):
    import errno

    archive = tmp_path / "b.zip"
    _zip(archive, {"chrome.exe": b"MZ"})
    rel = fake_release(_release(archive, "zip", "chrome.exe"))
    home = tmp_path / "no_flock_home"

    if fetch.fcntl is not None:
        monkeypatch.setattr(
            fetch.fcntl,
            "flock",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.ENOTSUP, "flock unsupported")),
        )
        with pytest.raises(FetchError, match="does not support exclusive locking"):
            fetch.install(rel.version, home=home, host="test")
        assert not (home / "1.0.0").exists()
