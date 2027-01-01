"""Regression tests for Windows MAX_PATH extended-length staged delete handling (#139)."""

from __future__ import annotations

import os
import pathlib
import stat

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.routes import profiles as profiles_route
from src.core import config
from src.core.container import Container
from src.services.profile import manager as manager_module


def _build_deep_profile_tree(data_root: pathlib.Path, profile_name: str, marker: bytes) -> str:
    """Create nested subdirectories whose absolute file path exceeds 260 characters.

    Uses extended-length helpers for creation on Windows CI.
    Returns the relative path from the profile directory to the deepest leaf file.
    """
    segments = [
        "Cache",
        "WidevineCdm_4_10_2710_0_platform_specific_win_x64",
        "nested_segment_alpha_0123456789abcdef",
        "nested_segment_beta_0123456789abcdef",
        "nested_segment_gamma_0123456789abcdef",
        "nested_segment_delta_0123456789abcdef",
    ]
    rel_dir = pathlib.PurePosixPath(*segments)
    rel_file = str(rel_dir / "deep_payload_artifact_verified.bin")
    full_dir = data_root / profile_name / pathlib.Path(*segments)
    # Ensure total path length comfortably exceeds Windows MAX_PATH (260 chars),
    # even without counting STAGING_DIR_NAME + slot prefix.
    while len(str(full_dir / "deep_payload_artifact_verified.bin")) <= 290:
        extra = "nested_extra_segment_0123456789abcdef"
        segments.append(extra)
        rel_dir = pathlib.PurePosixPath(*segments)
        rel_file = str(rel_dir / "deep_payload_artifact_verified.bin")
        full_dir = data_root / profile_name / pathlib.Path(*segments)

    full_dir_lp = config._win_long_path(full_dir)
    full_dir_lp.mkdir(parents=True, exist_ok=True)
    leaf_lp = full_dir_lp / "deep_payload_artifact_verified.bin"
    leaf_lp.write_bytes(marker)
    return rel_file


def _cleanup_deep_tree(root: pathlib.Path) -> None:
    if os.path.lexists(config._win_long_path_str(root)):
        config._rmtree_win_long(root, ignore_errors=True)


def _setup_api_env(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    profiles_file = tmp_path / "profiles.json"
    data_root = tmp_path / "data"
    config._win_long_path(data_root).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(manager_module, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(manager_module, "DATA_DIR", str(data_root))
    monkeypatch.setattr(config, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(profiles_route, "DATA_DIR", str(data_root))

    pm = manager_module.ProfileManager()
    container = Container()
    container._instances["pm"] = pm
    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    return pm, client, profiles_file, data_root


# ---------------------------------------------------------------------------
# Slice 1: pure Windows extended-length path normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        (r"C:\data\ProfA", r"\\?\C:\data\ProfA"),
        (r"C:/data/sub/../ProfA", r"\\?\C:\data\ProfA"),
        ("C:\\", "\\\\?\\C:\\"),
        (r"C:\data\ProfA\\", r"\\?\C:\data\ProfA"),
        (r"\\server\share\profiles\ProfA", r"\\?\UNC\server\share\profiles\ProfA"),
        ("//server/share/a/../profiles/ProfA", r"\\?\UNC\server\share\profiles\ProfA"),
        (r"\\?\C:\already\extended\path", r"\\?\C:\already\extended\path"),
        (r"\\?\UNC\server\share\already", r"\\?\UNC\server\share\already"),
        (r"\\.\pipe\ronc-test", r"\\.\pipe\ronc-test"),
    ],
)
def test_to_win_extended_path_cases(raw: str, expected: str) -> None:
    assert config._to_win_extended_path(raw) == expected


def test_to_win_extended_path_relative_path_left_alone_on_posix() -> None:
    if os.name == "nt":
        result = config._to_win_extended_path(r"relative\profile")
        assert result.startswith("\\\\?\\")
    else:
        assert config._to_win_extended_path(r"relative\profile") == r"relative\profile"
        assert config._to_win_extended_path(r"C:relative\profile") == r"C:relative\profile"


def test_win_long_path_str_respects_os_name(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = r"C:/synthetic/data/ProfA"
    monkeypatch.setattr(config.os, "name", "posix")
    assert config._win_long_path_str(raw) == raw

    monkeypatch.setattr(config.os, "name", "nt")
    assert config._win_long_path_str(raw) == r"\\?\C:\synthetic\data\ProfA"


# ---------------------------------------------------------------------------
# Slice 2: _rmtree_win_long & PinnedStorageRoot Windows syscall boundaries
# ---------------------------------------------------------------------------


def test_rmtree_win_long_clears_readonly_and_preserves_monkeypatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config.os, "name", "nt")
    win_target = r"C:\synthetic\data\ProfA"

    # 1. Default shutil.rmtree path uses \\?\ prefix and clears read-only on PermissionError.
    chmod_calls: list[tuple[str, int]] = []
    retry_calls: list[str] = []
    rmtree_calls: list[tuple[tuple, dict]] = []

    def fake_chmod(path: str, mode: int) -> None:
        chmod_calls.append((path, mode))

    def failing_op(path: str) -> None:
        retry_calls.append(path)

    def fake_orig_rmtree(*args, **kwargs):
        rmtree_calls.append((args, kwargs))
        handler = kwargs.get("onexc") or kwargs.get("onerror")
        assert handler is not None
        assert kwargs.get("ignore_errors") is False
        exc = PermissionError(13, "Access is denied", args[0])
        if "onexc" in kwargs:
            handler(failing_op, args[0], exc)
        else:
            handler(failing_op, args[0], (PermissionError, exc, None))

    monkeypatch.setattr(config, "_ORIG_SHUTIL_RMTREE", fake_orig_rmtree)
    monkeypatch.setattr(config.os, "chmod", fake_chmod)

    config._rmtree_win_long(win_target, ignore_errors=False, rmtree_fn=fake_orig_rmtree)
    assert rmtree_calls[0][0][0] == r"\\?\C:\synthetic\data\ProfA"
    assert chmod_calls == [(r"\\?\C:\synthetic\data\ProfA", stat.S_IWRITE | stat.S_IREAD)]
    assert retry_calls == [r"\\?\C:\synthetic\data\ProfA"]

    # Non-PermissionError is swallowed when ignore_errors=True and raised when False.
    def fake_orig_rmtree_fnf(*args, **kwargs):
        handler = kwargs.get("onexc") or kwargs.get("onerror")
        exc = FileNotFoundError(2, "Missing", args[0])
        if "onexc" in kwargs:
            handler(failing_op, args[0], exc)
        else:
            handler(failing_op, args[0], (FileNotFoundError, exc, None))

    monkeypatch.setattr(config, "_ORIG_SHUTIL_RMTREE", fake_orig_rmtree_fnf)
    config._rmtree_win_long(win_target, ignore_errors=True, rmtree_fn=fake_orig_rmtree_fnf)
    with pytest.raises(FileNotFoundError):
        config._rmtree_win_long(win_target, ignore_errors=False, rmtree_fn=fake_orig_rmtree_fnf)

    # 2. Monkeypatched rmtree_fn preserves exact call signatures.
    monkey_calls: list[tuple[tuple, dict]] = []

    def custom_rmtree(*args, **kwargs):
        monkey_calls.append((args, kwargs))

    config._rmtree_win_long(
        win_target, ignore_errors=False, rmtree_fn=custom_rmtree, pass_ignore_errors=False
    )
    config._rmtree_win_long(
        win_target, ignore_errors=True, rmtree_fn=custom_rmtree, pass_ignore_errors=True
    )
    assert monkey_calls[0][1] == {}
    assert monkey_calls[1][1] == {"ignore_errors": True}
    assert os.fspath(monkey_calls[0][0][0]) == r"\\?\C:\synthetic\data\ProfA"


def _fake_os(**overrides):
    real_os = os

    class _OsProxy:
        def __getattr__(self, attr: str):
            return overrides[attr] if attr in overrides else getattr(real_os, attr)

    return _OsProxy()


def _fake_identity(real_path: str) -> config.StorageIdentity:
    return config.StorageIdentity(
        real_path=real_path,
        volume_uuid=None,
        fsid=1,
        dev=1,
        ino=42,
        birthtime=None,
    )


def test_pinned_root_windows_rename_uses_extended_paths_and_respects_patch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = pathlib.Path(r"C:\synthetic\data")
    renames: list[tuple[str, str]] = []
    unlinks: list[str] = []
    rmdirs: list[str] = []
    mkdirs: list[str] = []
    written: list[tuple[str, bytes]] = []

    monkeypatch.setattr(
        config, "os", _fake_os(name="nt", rename=lambda src, dst: renames.append((src, dst)))
    )
    monkeypatch.setattr(
        config.pathlib.Path,
        "mkdir",
        lambda self, *args, **kwargs: mkdirs.append(os.fspath(self)),
    )
    monkeypatch.setattr(
        config.pathlib.Path,
        "write_bytes",
        lambda self, data: written.append((os.fspath(self), data)) or len(data),
    )
    monkeypatch.setattr(
        config.pathlib.Path,
        "unlink",
        lambda self, missing_ok=False: unlinks.append(os.fspath(self)),
    )
    monkeypatch.setattr(
        config.pathlib.Path,
        "rmdir",
        lambda self: rmdirs.append(os.fspath(self)),
    )
    monkeypatch.setattr(config.pathlib.Path, "is_symlink", lambda self: False)
    monkeypatch.setattr(config.pathlib.Path, "is_dir", lambda self: True)

    removed_trees: list[str] = []

    def fake_rmtree(path, *args, **kwargs):
        removed_trees.append(os.fspath(path))

    with config.PinnedStorageRoot(
        data_dir,
        mount_check=lambda p: pathlib.Path(p),
        identity_fn=lambda p: _fake_identity(os.fspath(p)),
    ) as pinned:
        assert pinned.fd is None
        entry = pinned.stage_profile_for_delete("ProfA")
        assert entry.verified is True
        assert entry.slot_name is not None
        assert not os.fspath(entry.path).startswith("\\\\?\\")
        assert entry.path.parent == data_dir / config.STAGING_DIR_NAME
        assert len(config.STAGING_DIR_NAME) > 64

        assert renames[-1][0] == r"\\?\C:\synthetic\data\ProfA"
        assert renames[-1][1].startswith(r"\\?\C:\synthetic\data\\"[:-1] + config.STAGING_DIR_NAME)
        assert renames[-1][1].endswith(r"\payload")
        assert written[-1][0].startswith("\\\\?\\")
        assert all(p.startswith("\\\\?\\") for p in mkdirs)

        rmdirs.clear()
        pinned.restore_staged_delete(entry, "ProfA")
        assert renames[-1][0].startswith("\\\\?\\")
        assert renames[-1][0].endswith(r"\payload")
        assert renames[-1][1] == r"\\?\C:\synthetic\data\ProfA"
        assert any(p.endswith(entry.slot_name) and p.startswith("\\\\?\\") for p in rmdirs)
        assert rmdirs[-1] == r"\\?\C:\synthetic\data\\"[:-1] + config.STAGING_DIR_NAME

        rmdirs.clear()
        pinned.remove_staged_delete(entry, rmtree_fn=fake_rmtree)
        assert removed_trees[-1].startswith("\\\\?\\")
        assert removed_trees[-1].endswith(r"\payload")
        assert rmdirs[-1] == r"\\?\C:\synthetic\data\\"[:-1] + config.STAGING_DIR_NAME

        # Auxiliary rename helpers also emit extended paths.
        renames.clear()
        pinned.rename_child("A", "B")
        pinned.rename_child_into_subdir("B", config.STAGING_DIR_NAME, "slot")
        pinned.rename_from_subdir((config.STAGING_DIR_NAME, "slot"), "payload", "A")
        assert renames == [
            (r"\\?\C:\synthetic\data\A", r"\\?\C:\synthetic\data\B"),
            (
                r"\\?\C:\synthetic\data\B",
                r"\\?\C:\synthetic\data\\"[:-1] + config.STAGING_DIR_NAME + r"\slot",
            ),
            (
                r"\\?\C:\synthetic\data\\"[:-1] + config.STAGING_DIR_NAME + r"\slot\payload",
                r"\\?\C:\synthetic\data\A",
            ),
        ]

    # When pathlib.Path.rename is monkeypatched, PinnedStorageRoot delegates to it.
    patched_renames: list[tuple[str, str]] = []
    orig_rename = config.pathlib.Path.rename

    def fake_path_rename(self: pathlib.Path, target: pathlib.Path) -> pathlib.Path:
        patched_renames.append((os.fspath(self), os.fspath(target)))
        return target

    monkeypatch.setattr(config.pathlib.Path, "rename", fake_path_rename)
    renames.clear()
    with config.PinnedStorageRoot(
        data_dir,
        mount_check=lambda p: pathlib.Path(p),
        identity_fn=lambda p: _fake_identity(os.fspath(p)),
    ) as pinned:
        entry = pinned.stage_profile_for_delete("ProfB")
        pinned.restore_staged_delete(entry, "ProfB")
        pinned.rename_child("ProfB", "ProfC")
        pinned.rename_child_into_subdir("ProfC", config.STAGING_DIR_NAME, "slot2")
        pinned.rename_from_subdir((config.STAGING_DIR_NAME, "slot2"), "payload", "ProfB")
    assert renames == []
    assert len(patched_renames) == 5
    assert config.pathlib.Path.rename is not orig_rename


def test_pinned_root_windows_syscalls_and_scan_prefix_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = pathlib.Path(r"C:\synthetic\data")
    lstat_paths: list[str] = []
    stat_paths: list[str] = []
    scandir_paths: list[str] = []
    open_paths: list[str] = []
    mkdir_paths: list[str] = []
    rmdir_paths: list[str] = []
    unlink_paths: list[str] = []

    fake_st = os.stat_result((stat.S_IFDIR | 0o700, 10, 1, 1, 0, 0, 0, 0, 0, 0))

    class _EmptyScan:
        def __enter__(self):
            return iter(())

        def __exit__(self, *_exc):
            return False

    monkeypatch.setattr(
        config,
        "os",
        _fake_os(
            name="nt",
            lstat=lambda path, dir_fd=None: lstat_paths.append(os.fspath(path)) or fake_st,
            stat=lambda path, dir_fd=None: stat_paths.append(os.fspath(path)) or fake_st,
            scandir=lambda path: scandir_paths.append(os.fspath(path)) or _EmptyScan(),
        ),
    )
    monkeypatch.setattr(config.pathlib.Path, "is_symlink", lambda self: False)
    monkeypatch.setattr(config.pathlib.Path, "is_dir", lambda self: True)
    monkeypatch.setattr(config.pathlib.Path, "is_file", lambda self: False)
    monkeypatch.setattr(
        config.pathlib.Path,
        "mkdir",
        lambda self, *args, **kwargs: mkdir_paths.append(os.fspath(self)),
    )
    monkeypatch.setattr(
        config.pathlib.Path,
        "rmdir",
        lambda self: rmdir_paths.append(os.fspath(self)),
    )
    monkeypatch.setattr(
        config.pathlib.Path,
        "unlink",
        lambda self, missing_ok=False: unlink_paths.append(os.fspath(self)),
    )

    class _DummyFile:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    monkeypatch.setattr(
        "builtins.open",
        lambda path, *args, **kwargs: open_paths.append(os.fspath(path)) or _DummyFile(),
    )
    monkeypatch.setattr(
        config.pathlib.Path,
        "write_bytes",
        lambda self, data: open_paths.append(os.fspath(self)) or len(data),
    )
    monkeypatch.setattr(
        config.pathlib.Path,
        "replace",
        lambda self, target: open_paths.append(os.fspath(target)) or target,
    )

    # scan_pending_deletes must scan extended-length stage root & root.
    config.scan_pending_deletes(data_dir, known_profiles=())
    assert len(scandir_paths) == 2
    assert all(p.startswith("\\\\?\\") for p in scandir_paths)

    with config.PinnedStorageRoot(
        data_dir,
        mount_check=lambda p: pathlib.Path(p),
        identity_fn=lambda p: _fake_identity(os.fspath(p)),
    ) as pinned:
        assert pinned.exists_or_symlink("ProfA") is True
        assert pinned.exists("ProfA") is True
        assert pinned.same_entry("ProfA", "ProfB") is True
        pinned.mkdir_child("ProfC")
        assert pinned.read_file_bytes(("ProfA",), "meta.json") is None
        pinned.write_file_atomic(("ProfA",), "meta.json", b"{}")
        with pinned.open_file_write(("ProfA",), "out.bin"):
            pass
        assert pinned.unlink_file(("ProfA",), "out.bin") is True
        pinned.rmdir_if_empty(("ProfA", "empty"))

    assert all(p.startswith("\\\\?\\") for p in lstat_paths)
    assert all(p.startswith("\\\\?\\") for p in stat_paths)
    assert all(p.startswith("\\\\?\\") for p in mkdir_paths)
    assert all(p.startswith("\\\\?\\") for p in rmdir_paths)
    assert all(p.startswith("\\\\?\\") for p in unlink_paths)
    assert all(p.startswith("\\\\?\\") for p in open_paths)


# ---------------------------------------------------------------------------
# Slice 3: real >260-char nested tree end-to-end tests (3-OS CI including Windows)
# ---------------------------------------------------------------------------


def test_single_delete_deep_over_260_chars_with_readonly_leaf(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pm, client, _profiles_file, data_root = _setup_api_env(tmp_path, monkeypatch)
    try:
        assert pm.add_profile("DeepSingle", "", "windows", engine="chrome")
        rel_file = _build_deep_profile_tree(data_root, "DeepSingle", b"deep-single-payload")
        leaf = data_root / "DeepSingle" / pathlib.Path(rel_file)
        assert len(str(leaf)) > 260
        leaf_lp = config._win_long_path(leaf)
        os.chmod(leaf_lp, stat.S_IREAD)

        resp = client.delete("/api/v1/profiles/DeepSingle")
        assert resp.status_code == 200, resp.text
        assert not os.path.lexists(config._win_long_path_str(data_root / "DeepSingle"))
        assert not os.path.lexists(config._win_long_path_str(data_root / config.STAGING_DIR_NAME))
        assert "DeepSingle" not in pm.profiles
    finally:
        _cleanup_deep_tree(data_root)


def test_sequential_bulk_delete_deep_over_260_chars(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pm, client, _profiles_file, data_root = _setup_api_env(tmp_path, monkeypatch)
    try:
        names = ["DeepBulkOne", "DeepBulkTwo", "DeepBulkThree"]
        for idx, name in enumerate(names):
            assert pm.add_profile(name, "", "windows", engine="chrome")
            rel_file = _build_deep_profile_tree(data_root, name, f"bulk-{idx}".encode())
            assert len(str(data_root / name / pathlib.Path(rel_file))) > 260

        for name in names:
            resp = client.delete(f"/api/v1/profiles/{name}")
            assert resp.status_code == 200, f"{name}: {resp.text}"
            assert not os.path.lexists(config._win_long_path_str(data_root / name))

        assert not os.path.lexists(config._win_long_path_str(data_root / config.STAGING_DIR_NAME))
        assert set(names).isdisjoint(pm.profiles.keys())
    finally:
        _cleanup_deep_tree(data_root)


def test_delete_rollback_restores_complete_deep_tree_on_save_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pm, client, _profiles_file, data_root = _setup_api_env(tmp_path, monkeypatch)
    try:
        assert pm.add_profile("DeepRollback", "", "windows", engine="chrome")
        marker = b"must-survive-rollback-intact-0123456789"
        rel_file = _build_deep_profile_tree(data_root, "DeepRollback", marker)
        leaf = data_root / "DeepRollback" / pathlib.Path(rel_file)
        assert len(str(leaf)) > 260

        def fail_save(*args, **kwargs):
            raise OSError(5, "Simulated persistence failure")

        monkeypatch.setattr(pm, "save_profiles", fail_save)
        with pytest.raises(OSError, match="Simulated persistence failure"):
            pm.delete_profile("DeepRollback")

        assert "DeepRollback" in pm.profiles
        assert config._win_long_path(leaf).read_bytes() == marker
        assert config.scan_pending_deletes(data_root, known_profiles=pm.profiles.keys()) == {}
        if os.name == "nt":
            assert not os.path.lexists(
                config._win_long_path_str(data_root / config.STAGING_DIR_NAME)
            )
    finally:
        _cleanup_deep_tree(data_root)


def test_legacy_and_verified_staged_delete_deep_trees_fence_restore_and_retry(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pm, client, _profiles_file, data_root = _setup_api_env(tmp_path, monkeypatch)
    try:
        # 1. Pre-existing legacy sibling .deleting_<32hex>_<name> with >260-char content.
        legacy_name = "LegacyDeep"
        assert pm.add_profile(legacy_name, "", "windows", engine="chrome")
        legacy_marker = b"legacy-staged-data-keep"
        legacy_dir_name = f"{config.STAGED_DELETE_PREFIX}{'a' * 32}_{legacy_name}"
        legacy_rel = _build_deep_profile_tree(data_root, legacy_dir_name, legacy_marker)
        legacy_leaf = data_root / legacy_dir_name / pathlib.Path(legacy_rel)
        assert len(str(legacy_leaf)) > 260

        # Active profile dir also exists -> fenced with 409 and legacy data preserved.
        _build_deep_profile_tree(data_root, legacy_name, b"active-legacy")
        entries = config.find_pending_delete_entries(
            data_root, legacy_name, known_profiles=pm.profiles.keys()
        )
        assert len(entries) == 1
        assert entries[0].verified is False
        assert entries[0].path == data_root / legacy_dir_name
        assert not os.fspath(entries[0].path).startswith("\\\\?\\")

        r_data_dir = client.get(f"/api/v1/profiles/{legacy_name}/data-dir")
        assert r_data_dir.status_code == 409
        r_del_fenced = client.delete(f"/api/v1/profiles/{legacy_name}")
        assert r_del_fenced.status_code == 409
        assert config._win_long_path(legacy_leaf).read_bytes() == legacy_marker

        # 2. Pre-existing verified staged delete slot with >260-char content.
        retry_name = "RetryDeep"
        assert pm.add_profile(retry_name, "", "windows", engine="chrome")
        retry_marker = b"verified-staged-retry-payload"
        retry_rel = _build_deep_profile_tree(data_root, retry_name, retry_marker)
        retry_leaf = data_root / retry_name / pathlib.Path(retry_rel)
        assert len(str(retry_leaf)) > 260

        with config.PinnedStorageRoot(data_root) as pinned:
            staged = pinned.stage_profile_for_delete(retry_name)
        assert not os.fspath(staged.path).startswith("\\\\?\\")

        # Restore works cleanly on >260-char payload and leaves zero empty staging dir on Windows.
        with config.PinnedStorageRoot(data_root) as pinned:
            pinned.restore_staged_delete(staged, retry_name)
        assert config._win_long_path(retry_leaf).read_bytes() == retry_marker
        if os.name == "nt":
            assert not os.path.lexists(
                config._win_long_path_str(data_root / config.STAGING_DIR_NAME)
            )

        # Stage again (simulating interrupted pre-commit delete) and retry DELETE -> HTTP 200.
        with config.PinnedStorageRoot(data_root) as pinned:
            pinned.stage_profile_for_delete(retry_name)
        r_retry = client.delete(f"/api/v1/profiles/{retry_name}")
        assert r_retry.status_code == 200, r_retry.text
        assert retry_name not in pm.profiles
        assert not os.path.lexists(config._win_long_path_str(data_root / retry_name))
        assert not os.path.lexists(config._win_long_path_str(data_root / config.STAGING_DIR_NAME))
    finally:
        _cleanup_deep_tree(data_root)


def test_reserved_names_and_posix_dir_fd_unchanged(tmp_path: pathlib.Path) -> None:
    assert len(config.STAGING_DIR_NAME) > 64
    assert config.is_reserved_profile_name(config.STAGING_DIR_NAME) is True
    assert config.is_reserved_profile_name(f"{config.STAGED_DELETE_PREFIX}{'0' * 32}") is True
    assert config.is_reserved_profile_name("NormalProfile") is False

    data_root = tmp_path / "data"
    data_root.mkdir()
    with config.PinnedStorageRoot(data_root) as pinned:
        if os.name != "nt" and os.rename in os.supports_dir_fd:
            assert pinned.fd is not None
        else:
            assert pinned.fd is None


# ---------------------------------------------------------------------------
# Slice 4: long-root (>=260 char) rename & import journal fences (Round 2 #139)
# ---------------------------------------------------------------------------


def _make_long_win_data_root() -> pathlib.Path:
    base = r"C:\synthetic"
    while (
        len(base + "\\" + config.STAGING_DIR_NAME + "\\.pending_rename_" + "a" * 32 + ".json") < 268
    ):
        base += r"\long_root_segment_0123456789"
    return pathlib.Path(base)


def test_long_root_interrupted_rename_keeps_both_names_fenced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import json

    data_root = _make_long_win_data_root()
    stage_dir = data_root / config.STAGING_DIR_NAME
    files: dict[str, bytes] = {}
    dirs: dict[str, int] = {
        config._to_win_extended_path(str(data_root)): 100,
        config._to_win_extended_path(str(stage_dir)): 101,
        config._to_win_extended_path(str(data_root / "ProfA")): 555,
    }
    inodes: dict[str, int] = dict(dirs)
    next_ino = 1000

    def _check_len(raw: object) -> str:
        s = os.fspath(raw)
        if not s.startswith("\\\\?\\") and len(s) >= 260:
            raise FileNotFoundError(2, f"MAX_PATH exceeded without prefix: {len(s)}", s)
        return s

    def _norm(raw: object) -> str:
        return config._to_win_extended_path(_check_len(raw))

    def fake_lstat(path, dir_fd=None):
        norm = _norm(path)
        if norm in dirs:
            return os.stat_result((stat.S_IFDIR | 0o700, dirs[norm], 1, 1, 0, 0, 0, 0, 0, 0))
        if norm in files:
            return os.stat_result(
                (stat.S_IFREG | 0o600, inodes[norm], 1, 1, 0, 0, len(files[norm]), 0, 0, 0)
            )
        raise FileNotFoundError(2, "No such file", norm)

    class _ScanEntry:
        def __init__(self, name: str):
            self.name = name

    class _ScanCtx:
        def __init__(self, entries: list[_ScanEntry]):
            self._entries = entries

        def __enter__(self):
            return iter(self._entries)

        def __exit__(self, *_exc):
            return False

    def fake_scandir(path):
        norm = _norm(path)
        prefix = norm.rstrip("\\") + "\\"
        names: set[str] = set()
        for key in (*dirs, *files):
            if key.startswith(prefix):
                rest = key[len(prefix) :]
                if rest and "\\" not in rest:
                    names.add(rest)
        return _ScanCtx([_ScanEntry(n) for n in sorted(names)])

    def fake_rename(src, dst):
        s_norm, d_norm = _norm(src), _norm(dst)
        if s_norm in dirs:
            dirs[d_norm] = dirs.pop(s_norm)
            inodes[d_norm] = inodes.pop(s_norm)
        elif s_norm in files:
            files[d_norm] = files.pop(s_norm)
            inodes[d_norm] = inodes.pop(s_norm)
        else:
            raise FileNotFoundError(2, "Missing rename source", s_norm)

    def fake_unlink(self, missing_ok=False):
        norm = _norm(self)
        if norm in files:
            del files[norm]
            inodes.pop(norm, None)
        elif not missing_ok:
            raise FileNotFoundError(2, "Missing unlink target", norm)

    monkeypatch.setattr(
        config,
        "os",
        _fake_os(
            name="nt",
            lstat=fake_lstat,
            stat=fake_lstat,
            scandir=fake_scandir,
            rename=fake_rename,
        ),
    )
    monkeypatch.setattr(config.pathlib.Path, "is_symlink", lambda self: False)
    monkeypatch.setattr(config.pathlib.Path, "is_dir", lambda self: _norm(self) in dirs)
    monkeypatch.setattr(config.pathlib.Path, "is_file", lambda self: _norm(self) in files)
    monkeypatch.setattr(
        config.pathlib.Path,
        "mkdir",
        lambda self, *args, **kwargs: dirs.setdefault(_norm(self), 200),
    )
    monkeypatch.setattr(config.pathlib.Path, "unlink", fake_unlink)

    def fake_write_bytes(self, data: bytes) -> int:
        nonlocal next_ino
        norm = _norm(self)
        files[norm] = bytes(data)
        next_ino += 1
        inodes[norm] = next_ino
        return len(data)

    def fake_replace(self, target):
        s_norm, t_norm = _norm(self), _norm(target)
        files[t_norm] = files.pop(s_norm)
        inodes[t_norm] = inodes.pop(s_norm)
        return target

    def fake_read_text(self, encoding="utf-8"):
        norm = _norm(self)
        if norm not in files:
            raise FileNotFoundError(2, "Missing read target", norm)
        return files[norm].decode(encoding)

    def fake_open(path, *args, **kwargs):
        norm = _norm(path)
        if norm not in files:
            raise FileNotFoundError(2, "Missing open target", norm)
        return io.BytesIO(files[norm])

    monkeypatch.setattr(config.pathlib.Path, "write_bytes", fake_write_bytes)
    monkeypatch.setattr(config.pathlib.Path, "replace", fake_replace)
    monkeypatch.setattr(config.pathlib.Path, "read_text", fake_read_text)
    monkeypatch.setattr("builtins.open", fake_open)

    with config.PinnedStorageRoot(
        data_root,
        mount_check=lambda p: pathlib.Path(p),
        identity_fn=lambda p: _fake_identity(os.fspath(p)),
    ) as pinned:
        assert pinned.fd is None
        journal_name = pinned.record_pending_rename("ProfA", "ProfB")
        assert journal_name is not None
        assert len(str(stage_dir / journal_name)) >= 260
        pinned.rename_child("ProfA", "ProfB")

    # Simulate crash before store commit: store still claims ProfA only.
    scanned = config.scan_pending_deletes(data_root, known_profiles=("ProfA",))
    assert "profa" in scanned and "profb" in scanned
    for key in ("profa", "profb"):
        assert scanned[key][0].kind == "rename"
        assert not os.fspath(scanned[key][0].path).startswith("\\\\?\\")
    assert config.find_pending_delete_entries(data_root, "ProfA", known_profiles=("ProfA",))
    assert config.find_pending_delete_entries(data_root, "ProfB", known_profiles=("ProfA",))

    # Import journal record/scan/clear also work at >=260-char root with clean returned paths.
    tmp_name = ".import_" + "b" * 32
    incoming_dir = data_root / tmp_name / "incoming" / "ProfC"
    dirs[config._to_win_extended_path(str(data_root / tmp_name))] = 600
    dirs[config._to_win_extended_path(str(data_root / tmp_name / "incoming"))] = 601
    dirs[config._to_win_extended_path(str(incoming_dir))] = 777
    with config.PinnedStorageRoot(
        data_root,
        mount_check=lambda p: pathlib.Path(p),
        identity_fn=lambda p: _fake_identity(os.fspath(p)),
    ) as pinned:
        imp_journal = pinned.record_pending_import("ProfA", "ProfC", tmp_name)
        assert len(str(stage_dir / imp_journal)) >= 260
        imp_key = config._to_win_extended_path(str(stage_dir / imp_journal))
        parsed_imp = json.loads(files[imp_key].decode("utf-8"))
        assert parsed_imp["prev_ino"] is None
        assert parsed_imp["incoming_ino"] == 777
        # Remove ProfA from store and place committed ProfC dir to make journal resolved.
        dirs[config._to_win_extended_path(str(data_root / "ProfC"))] = 777
        store_path = data_root.parent / "profiles.json"
        files[config._to_win_extended_path(str(store_path))] = json.dumps(
            {"ProfC": {"_import_tx": parsed_imp["tx_id"]}}
        ).encode("utf-8")
        # While uncommitted (ProfA still in known_profiles, ProfC missing), scan fences it.
        monkeypatch.setattr(config.pathlib.Path, "exists", lambda self: _norm(self) in files)
        # Clear resolved import journal under long root succeeds without MAX_PATH failure.
        pinned.clear_resolved_import_journals(("ProfC",), profiles_file=store_path, strict=True)
        assert imp_key not in files

        # Re-add unresolved import journal and confirm scan_pending_deletes reads & fences it.
        unresolved_name = f"{config._PENDING_IMPORT_PREFIX}{'c' * 32}.json"
        unresolved_path = stage_dir / unresolved_name
        files[config._to_win_extended_path(str(unresolved_path))] = json.dumps(
            {
                "ronc_pending_import": 1,
                "tx_id": "c" * 32,
                "existing_name": None,
                "target_name": "ProfD",
                "temp_name": ".import_" + "d" * 32,
                "prev_ino": None,
                "incoming_ino": 888,
            }
        ).encode("utf-8")
        dirs[config._to_win_extended_path(str(data_root / "ProfD"))] = 888
        imp_scan = config.scan_pending_deletes(
            data_root, known_profiles=(), profiles_file=store_path
        )
        assert "profd" in imp_scan
        assert imp_scan["profd"][0].kind == "import"
        assert not os.fspath(imp_scan["profd"][0].path).startswith("\\\\?\\")
