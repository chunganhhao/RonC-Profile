"""Read-only core inventory and explicit, checksum-pinned staging.

Inventory/staging never changes profiles. Explicit apply verifies a private
backup before changing only future core binding; never starts a browser.
"""

from __future__ import annotations

import configparser
import contextlib
import hashlib
import importlib.metadata
import json
import os
import platform
import re
import stat
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path

from chrome_engine import fetch
from chrome_engine.release import RELEASES, Asset, Release, UnsupportedPlatformError, host_platform

from ...core.strings import get_string
from .camoucat_loader import ensure_camoucat_ready
from .lease import (
    _lease_key,
    _read_firefox_lock_symlink,
    firefox_native_lock_guard,
    has_profile_lease,
    held_profile_lease_identity,
    held_profile_lease_migration_digest,
    held_profile_lease_version,
    pin_profile_lease_dir,
    pin_profile_lease_version,
    profile_lease,
    verify_profile_lease_dir,
)

_SUPPORTS_CLEANUP_DIR_FD = (
    os.name != "nt"
    and hasattr(os, "O_DIRECTORY")
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks
    and os.unlink in os.supports_dir_fd
    and os.readlink in os.supports_dir_fd
)

# Reviewed paired stack. Add candidates only after compatibility/E2E review.
CAMOUFOX_LEGACY_VERSION = "158.0.1-beta.41"
CAMOUFOX_LEGACY_SHA = "9038f86d666c9780b6fff199d488737b8596c01f24e3e517845a0ecfb0cf8add"
CAMOUFOX_VERSION = "159.0-beta.48"
CAMOUFOX_SHA = "262d445e35e62294f8dbd83c7f9fc61df8c388440620f84d38c2041c14162047"
CAMOUFOX_RELEASES: dict[str, Release] = {
    CAMOUFOX_LEGACY_VERSION: Release(
        CAMOUFOX_LEGACY_VERSION,
        {
            "macos": Asset(
                "https://github.com/daijro/camoucat/releases/download/v158.0.1-beta.41/camoufox-158.0.1-beta.41-mac.arm64.zip",
                CAMOUFOX_LEGACY_SHA,
                1297694189,
                "zip",
                "Camoufox.app/Contents/MacOS/camoufox",
            ),
            "windows-x64": Asset(
                "https://github.com/daijro/camoucat/releases/download/v158.0.1-beta.41/camoufox-158.0.1-beta.41-win.x86_64.zip",
                "2644bd14f1cc345c768f6a70b576bcc87eb3d0bf0df54856d6fe0bbc3027515f",
                1320075455,
                "zip",
                "camoufox.exe",
            ),
            "linux-x64": Asset(
                "https://github.com/daijro/camoucat/releases/download/v158.0.1-beta.41/camoufox-158.0.1-beta.41-lin.x86_64.zip",
                "3f2eb1d0451fa58e45e43e55f5e6181565069791ae60c0574f0ceb1f01341c33",
                1303577033,
                "zip",
                "camoufox-bin",
            ),
        },
    ),
    CAMOUFOX_VERSION: Release(
        CAMOUFOX_VERSION,
        {
            "macos": Asset(
                "https://github.com/daijro/camoucat/releases/download/v159.0-beta.48/camoucat-159.0-beta.48-mac.arm64.zip",
                CAMOUFOX_SHA,
                1329434980,
                "zip",
                "Camoucat.app/Contents/MacOS/camoucat",
            ),
            "windows-x64": Asset(
                "https://github.com/daijro/camoucat/releases/download/v159.0-beta.48/camoucat-159.0-beta.48-win.x86_64.zip",
                "680adb4fe1f55bfd558a37fe7066ec9f1fa399f618b48e8c0387a24e59661e03",
                1354248940,
                "zip",
                "camoucat.exe",
            ),
            "linux-x64": Asset(
                "https://github.com/daijro/camoucat/releases/download/v159.0-beta.48/camoucat-159.0-beta.48-lin.x86_64.zip",
                "712e6b1c7485e040ac12b37444730c59623b79276260b99bb7c77295ac6d170b",
                1339237509,
                "zip",
                "camoucat-bin",
            ),
        },
    ),
}
CAMOUFOX_RELEASE = CAMOUFOX_RELEASES[CAMOUFOX_VERSION]
PAIRED_STACK = {"camoucat": "0.5.12", "camoucore": "0.8.3", "playwright": "1.62.0"}
_STAGED_STACK_ERROR = (
    "Staged Camoufox requires its reviewed runtime stack; restore the pinned libraries"
)
EXTERNAL_STORAGE_ROOT = Path("/Volumes/KINGSTON/RonC-Profile-Storage")
_STAGE_LOCK = threading.Lock()
_STAGE_JOB_LOCK = threading.Lock()
_STAGE_JOB: dict | None = None
_STAGE_CANCEL: threading.Event | None = None
_LAUNCH_BINDING_WAIT_SECONDS = 5.0
_PERSISTENT_LOCKFILES = frozenset({".parentlock", "parent.lock"})
_TRANSIENT_LOCKFILES = ("lock", "SingletonLock", "SingletonCookie", "SingletonSocket")
_TRANSIENT_LOCKFILES_SET = frozenset(_TRANSIENT_LOCKFILES)
_CAMOUFOX_SNAPSHOT_FIELDS = (
    "archive_name",
    "archive_sha256",
    "profile_name",
    "store_path",
    "source_dir",
    "profile_instance_id",
    "data_sha256",
)


class CoreError(ValueError):
    pass


class ProfileStoreBusyError(CoreError):
    def __init__(self) -> None:
        super().__init__(get_string("launch_store_busy"))


def _default_storage_root() -> Path:
    if not os.environ.get("FOXPROFILE_CHROME_HOME"):
        volume = EXTERNAL_STORAGE_ROOT.parent
        with contextlib.suppress(OSError):
            if volume.is_dir() and os.access(volume, os.W_OK):
                return EXTERNAL_STORAGE_ROOT
    return fetch.engine_home().parent


def staging_home() -> Path:
    return Path(
        os.environ.get("FOXPROFILE_CORE_HOME", str(_default_storage_root() / "core-staging"))
    )


def backup_home() -> Path:
    return Path(
        os.environ.get("FOXPROFILE_CORE_BACKUP_HOME", str(_default_storage_root() / "core-backups"))
    )


def _disk_free_bytes(path: Path) -> int | None:
    import shutil

    probe = path
    try:
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        return shutil.disk_usage(probe).free if probe.exists() else None
    except OSError:
        return None


def version_numbers(text: str) -> tuple[int, ...]:
    match = re.fullmatch(r"(\d+(?:\.\d+)+)(?:-(alpha|beta|rc)[.-]?(\d+))?", text or "")
    if not match:
        raise CoreError("Cannot establish current/target core version safely")
    base = tuple(int(v) for v in match[1].split("."))
    if len(base) > 4:
        raise CoreError("Unknown core version format")
    return (
        base
        + (0,) * (4 - len(base))
        + ({"alpha": 0, "beta": 1, "rc": 2, None: 3}[match[2]], int(match[3] or 0))
    )


def approved(engine: str, version: str) -> Release:
    if engine == "camoufox" and version in CAMOUFOX_RELEASES:
        return CAMOUFOX_RELEASES[version]
    if engine == "chrome" and version in RELEASES:
        return RELEASES[version]
    raise CoreError(
        "Unapproved engine/version; arbitrary URLs and latest downloads are not allowed"
    )


def _host_asset(engine: str, release: Release) -> Asset:
    try:
        host = host_platform()
    except UnsupportedPlatformError as exc:
        raise CoreError(str(exc)) from exc
    try:
        return release.asset_for(host)
    except UnsupportedPlatformError as exc:
        raise CoreError(str(exc)) from exc


def _host_release_view(release: Release, asset: Asset) -> Release:
    host_keys = [k for k, v in release.assets.items() if v == asset]
    key = host_keys[0] if host_keys else "host"
    return Release(release.version, {key: asset}, release.activation_blocked_reason)


def _foreign_staged_error(
    engine: str, release: Release, host_rel: Release, stage_root: Path
) -> str | None:
    if fetch.installed_release(host_rel, stage_root) is not None:
        return None
    if fetch.installed_release(release, stage_root) is not None:
        return (
            f"Staged {engine} {release.version} belongs to another operating system; "
            f"remove '{stage_root / release.version}' or set a host-specific "
            "FOXPROFILE_CORE_HOME before staging again"
        )
    return None


def _stack() -> dict[str, str]:
    return {name: importlib.metadata.version(name) for name in PAIRED_STACK}


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_digest_from_hashes(file_hashes: dict[str, str]) -> str:
    payload = json.dumps(
        sorted((rel.replace(os.sep, "/"), sha) for rel, sha in file_hashes.items()),
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _camoufox_cache_dirs() -> tuple[Path, ...]:
    from camoucore.product import user_cache_dir

    return (Path(user_cache_dir("camoucat")), Path(user_cache_dir("camoufox")))


def _camoufox_bin_candidates(root: Path) -> list[Path]:
    if platform.system() == "Darwin":
        return [
            root / "Camoucat.app/Contents/MacOS/camoucat",
            root / "Camoufox.app/Contents/MacOS/camoufox",
        ]
    if os.name == "nt":
        return [root / "camoucat.exe", root / "camoufox.exe"]
    return [
        root / "camoucat-bin",
        root / "camoucat",
        root / "camoufox-bin",
        root / "camoufox",
    ]


def _find_camoufox_binary(root: Path) -> Path | None:
    for candidate in _camoufox_bin_candidates(root):
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None


def _read_camoufox_app_version(exe: Path) -> str | None:
    ensure_camoucat_ready()
    from camoucat.pkgman import build_file

    ini = build_file(exe, "application.ini")
    if not ini.is_file() or ini.is_symlink():
        return None
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(ini, encoding="utf-8")
    except (configparser.Error, OSError, UnicodeDecodeError):
        return None
    ver = parser.get("App", "Version", fallback=None)
    return ver.strip() if isinstance(ver, str) and ver.strip() else None


def _check_staged_camoufox(exe: Path, version: str) -> None:
    actual = _read_camoufox_app_version(exe)
    if actual != version:
        raise CoreError(
            f"Staged Camoufox binary version {actual!r} does not match expected {version!r}. "
            "Move the damaged version folder out of staging and download again."
        )


def _staged_camoufox(version: str) -> Path | None:
    release = CAMOUFOX_RELEASES.get(version)
    if release is None:
        return None
    try:
        asset = _host_asset("camoufox", release)
    except CoreError:
        return None
    return fetch.installed_release(_host_release_view(release, asset), staging_home() / "camoufox")


def _camoufox_override_raw() -> str | None:
    ensure_camoucat_ready()
    from camoucat.product import PRODUCT

    return PRODUCT.getenv("EXECUTABLE_PATH")


def _scan_cache_entries(
    install_dir: Path, *, use_multiversion: bool = False
) -> tuple[dict, list[tuple[Path, str, str]]]:
    """Read-only scan of a camoucat/camoufox cache dir. Never mutates or downloads."""
    config_file = install_dir / "config.json"
    browsers_dir = install_dir / "browsers"
    if use_multiversion:
        ensure_camoucat_ready()
        from camoucat import multiversion

        config_file = Path(multiversion.CONFIG_FILE)
        browsers_dir = Path(multiversion.BROWSERS_DIR)
        install_dir = config_file.parent
    config: dict = {}
    if config_file.is_file() and not config_file.is_symlink():
        try:
            loaded = json.loads(config_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                config = loaded
        except (OSError, ValueError):
            config = {}
    entries: list[tuple[Path, str, str]] = []
    if use_multiversion:
        ensure_camoucat_ready()
        from camoucat.multiversion import list_installed

        for item in list_installed():
            exe = _find_camoufox_binary(Path(item.path))
            if exe is not None:
                entries.append(
                    (
                        Path(item.path),
                        item.repo_name,
                        f"{item.version.version or ''}-{item.version.build or ''}".strip("-"),
                    )
                )
    elif browsers_dir.is_dir() and not browsers_dir.is_symlink():
        for repo_dir in sorted(browsers_dir.iterdir()):
            if not repo_dir.is_dir() or repo_dir.is_symlink() or repo_dir.name.startswith("."):
                continue
            for ver_dir in sorted(repo_dir.iterdir(), reverse=True):
                if not ver_dir.is_dir() or ver_dir.is_symlink():
                    continue
                if not (ver_dir / "version.json").is_file():
                    continue
                exe = _find_camoufox_binary(ver_dir)
                if exe is not None:
                    entries.append((ver_dir, repo_dir.name, ver_dir.name))
    return config, entries


def _select_active_from_cache(
    install_dir: Path,
    config: dict,
    entries: list[tuple[Path, str, str]],
    *,
    browsers_dir: Path | None = None,
) -> Path | None:
    ensure_camoucat_ready()
    from camoucat.browser_pin import effective_pin, matches

    if not config and not entries:
        return None
    bdir = browsers_dir if browsers_dir is not None else install_dir / "browsers"
    pin = effective_pin(config)
    active: Path | None = None
    if pin:
        for path, repo_name, _ in entries:
            exe = _find_camoufox_binary(path)
            app_ver = _read_camoufox_app_version(exe) if exe else None
            if app_ver:
                ver_part, _, build_part = app_ver.partition("-")
                if matches(pin, repo_name, ver_part, build_part or None):
                    active = path
                    break
    if active is None and config.get("active_version"):
        candidate = (install_dir / config["active_version"]).resolve()
        if (
            bdir.exists()
            and candidate.is_relative_to(bdir.resolve())
            and (candidate / "version.json").is_file()
        ):
            active = candidate
    if active is None and not config.get("channel") and not config.get("pinned") and entries:
        active = entries[0][0]
    return _find_camoufox_binary(active) if active is not None else None


def resolve_camoufox_executable(
    *,
    version: str | None = None,
    bound_core: str | None = None,
    use_multiversion_module: bool = False,
) -> tuple[Path | None, str | None]:
    """Read-only Camoucat/Camoufox binary resolver matching upstream env precedence.

    Never invokes get_active_path() or camoucat_path() (no download/cleanup side effects).
    """
    if bound_core:
        return bound_executable("camoufox", bound_core), bound_core

    raw_override = _camoufox_override_raw()
    if raw_override is not None:
        override = raw_override.strip()
        if override:
            exe = Path(override).absolute()
            if not exe.is_file():
                raise CoreError(f"Configured Camoufox executable not found: {exe}")
            app_ver = _read_camoufox_app_version(exe)
            if version is not None and app_ver != version:
                raise CoreError(
                    f"Configured executable version {app_ver!r} does not match required {version!r}"
                )
            return exe, app_ver

    cache_dirs = _camoufox_cache_dirs()
    if version is not None:
        # Scan active camoucat and camoufox cache dirs first so staging never shadows active caches.
        for idx, cdir in enumerate(cache_dirs):
            config, entries = _scan_cache_entries(
                cdir, use_multiversion=(use_multiversion_module and idx == 0)
            )
            if config.get("active_version"):
                bdir = cdir / "browsers"
                if use_multiversion_module and idx == 0:
                    ensure_camoucat_ready()
                    from camoucat import multiversion

                    bdir = Path(multiversion.BROWSERS_DIR)
                    cdir_eff = Path(multiversion.CONFIG_FILE).parent
                else:
                    cdir_eff = cdir
                candidate = (cdir_eff / config["active_version"]).resolve()
                if (
                    bdir.exists()
                    and candidate.is_relative_to(bdir.resolve())
                    and (candidate / "version.json").is_file()
                ):
                    exe = _find_camoufox_binary(candidate)
                    if exe is not None and _read_camoufox_app_version(exe) == version:
                        return exe, version
            for path, _, _ in entries:
                exe = _find_camoufox_binary(path)
                if exe is not None and _read_camoufox_app_version(exe) == version:
                    return exe, version
    else:
        # No specific version requested: check camoucat cache, then camoufox cache (skip empty shadow).
        for idx, cdir in enumerate(cache_dirs):
            use_mv = use_multiversion_module and idx == 0
            bdir: Path | None = None
            cdir_eff = cdir
            if use_mv:
                ensure_camoucat_ready()
                from camoucat import multiversion

                bdir = Path(multiversion.BROWSERS_DIR)
                cdir_eff = Path(multiversion.CONFIG_FILE).parent
            config, entries = _scan_cache_entries(cdir, use_multiversion=use_mv)
            exe = _select_active_from_cache(cdir_eff, config, entries, browsers_dir=bdir)
            if exe is not None:
                return exe, _read_camoufox_app_version(exe)

    # Fall back to a verified staged copy only when no active cache matches.
    fallback_ver = version if version is not None else CAMOUFOX_VERSION
    staged_exe = _staged_camoufox(fallback_ver)
    if staged_exe is not None:
        if _stack() != PAIRED_STACK:
            raise CoreError(_STAGED_STACK_ERROR)
        if _read_camoufox_app_version(staged_exe) == fallback_ver:
            return staged_exe, fallback_ver
    return None, None


def _parse_camoufox_compat_ini(content: str) -> str:
    parser = configparser.ConfigParser()
    try:
        parser.read_string(content)
    except configparser.Error as exc:
        raise ValueError(f"Unreadable compatibility.ini: {exc}") from exc
    raw = parser.get("Compatibility", "LastVersion", fallback="").strip()
    if not raw:
        raise ValueError("compatibility.ini is missing Compatibility.LastVersion")
    ver = raw.split("_", 1)[0].strip()
    if ver not in CAMOUFOX_RELEASES:
        raise ValueError(f"Unrecognized Camoufox profile version: {ver!r}")
    return ver


def inspect_camoufox_profile_version(
    profile_dir: Path,
    *,
    allow_transient_lockfiles: bool = False,
    dir_fd: int | None = None,
    ignore_names: frozenset[str] = frozenset(),
) -> str | None:
    """Stateless, fail-closed Camoufox on-disk version check via compatibility.ini.

    Returns:
      - None ONLY when `profile_dir` is absent, empty, or contains exclusively regular
        non-symlink identity/session files (`IDENTITY_FILES` + `session.TABS_FILE` +
        `session.LAUNCHER_DPR_FILE`).
      - Normalized release version (e.g. `"158.0.1-beta.41"` or `"159.0-beta.48"`) when
        a regular non-symlink `compatibility.ini` carries a recognized `LastVersion`.
    Raises ValueError for symlinks, browser data without a valid INI, unexpected files,
    corrupt INIs, or unrecognized versions.
    When `allow_transient_lockfiles=True`, symlinks whose names are in
    `_TRANSIENT_LOCKFILES` are ignored; symlinked profile roots, non-allowlisted
    symlinks, and regular files/dirs named like transient lockfiles without a valid
    `compatibility.ini` remain rejected fail-closed.
    """
    from .fingerprint import IDENTITY_FILES
    from .session import LAUNCHER_DPR_FILE, TABS_FILE

    allowed_new_files = frozenset(IDENTITY_FILES) | {TABS_FILE, LAUNCHER_DPR_FILE}
    if (
        dir_fd is not None
        and os.listdir in os.supports_fd
        and os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.stat in os.supports_follow_symlinks
    ):
        stats: dict[str, os.stat_result] = {}
        for name in os.listdir(dir_fd):
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                if allow_transient_lockfiles and name in _TRANSIENT_LOCKFILES_SET:
                    continue
                raise ValueError(f"Profile contains symbolic link: {name}")
            stats[name] = st

        ini_st = stats.get("compatibility.ini")
        if ini_st is not None:
            if not stat.S_ISREG(ini_st.st_mode):
                raise ValueError("compatibility.ini is not a regular file")
            try:
                fd = os.open(
                    "compatibility.ini",
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=dir_fd,
                )
                try:
                    stream = os.fdopen(fd, "r", encoding="utf-8")
                except BaseException:
                    os.close(fd)
                    raise
                with stream:
                    content = stream.read()
            except (OSError, UnicodeDecodeError) as exc:
                raise ValueError(f"Unreadable compatibility.ini: {exc}") from exc
            return _parse_camoufox_compat_ini(content)

        for name, st in stats.items():
            if not stat.S_ISREG(st.st_mode) or (
                name not in allowed_new_files and name not in ignore_names
            ):
                raise ValueError(
                    f"Profile contains browser data without a valid compatibility.ini ({name})"
                )
        return None

    if profile_dir.is_symlink():
        raise ValueError("Profile directory is a symbolic link")
    if not profile_dir.exists():
        return None
    if not profile_dir.is_dir():
        raise ValueError("Profile data path is not a directory")

    entries = list(profile_dir.iterdir())
    for entry in entries:
        if entry.is_symlink():
            if allow_transient_lockfiles and entry.name in _TRANSIENT_LOCKFILES_SET:
                continue
            raise ValueError(f"Profile contains symbolic link: {entry.name}")

    ini = profile_dir / "compatibility.ini"
    if ini.exists():
        if not ini.is_file():
            raise ValueError("compatibility.ini is not a regular file")
        try:
            content = ini.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"Unreadable compatibility.ini: {exc}") from exc
        return _parse_camoufox_compat_ini(content)

    for entry in entries:
        if (
            allow_transient_lockfiles
            and entry.is_symlink()
            and entry.name in _TRANSIENT_LOCKFILES_SET
        ):
            continue
        if not entry.is_file() or (
            entry.name not in allowed_new_files and entry.name not in ignore_names
        ):
            raise ValueError(
                f"Profile contains browser data without a valid compatibility.ini ({entry.name})"
            )
    return None


def _verify_dir_identity_matches(
    profile_dir: Path, expected_id: tuple[int, int], pinned_id: tuple[int, int] | None
) -> bool:
    try:
        st = os.lstat(profile_dir)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    cur_id = (st.st_dev, st.st_ino)
    return cur_id == expected_id and (pinned_id is None or cur_id == pinned_id)


def cleanup_stale_transient_lockfiles(profile_dir: Path, *, strict: bool = False) -> list[str]:
    """Remove leftover transient lock symlinks only while lease and native locks agree."""
    try:
        l_st = os.lstat(profile_dir)
    except FileNotFoundError:
        if strict:
            try:
                verify_profile_lease_dir(profile_dir)
            except RuntimeError as exc:
                raise CoreError(str(exc)) from exc
            _, pinned_id = held_profile_lease_identity(profile_dir)
            if pinned_id is not None:
                raise CoreError(
                    "Profile directory disappeared under active lease; refusing launch"
                ) from None
        return []
    except OSError as exc:
        if strict:
            raise CoreError(
                f"Cannot inspect profile directory for lock verification: {exc}"
            ) from exc
        return []
    if not stat.S_ISDIR(l_st.st_mode):
        if strict:
            raise CoreError("Profile path is not a valid directory during lock verification")
        return []
    lease_held, pinned_id = held_profile_lease_identity(profile_dir)
    if not lease_held:
        raise CoreError(
            "Cannot clean transient browser lockfiles without holding the exclusive profile lease"
        )
    if strict and pinned_id is None:
        raise CoreError(
            "Profile directory appeared unexpectedly during lock verification; refusing launch"
        )
    current_id = (l_st.st_dev, l_st.st_ino)
    if pinned_id is not None and current_id != pinned_id:
        if strict:
            raise CoreError("Profile directory identity changed during lock verification")
        return []
    if _SUPPORTS_CLEANUP_DIR_FD:
        open_flags = (
            os.O_RDONLY
            | os.O_DIRECTORY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            dir_fd = os.open(profile_dir, open_flags)
        except OSError as exc:
            if strict:
                raise CoreError(
                    f"Cannot open profile directory for lock verification: {exc}"
                ) from exc
            return []
        try:
            f_st = os.fstat(dir_fd)
            opened_id = (f_st.st_dev, f_st.st_ino)
            if opened_id != current_id or (pinned_id is not None and opened_id != pinned_id):
                if strict:
                    raise CoreError("Profile directory identity changed during lock verification")
                return []
            candidates: list[str] = []
            for name in _TRANSIENT_LOCKFILES:
                try:
                    entry_st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    if strict:
                        raise CoreError(f"Cannot inspect transient lockfile {name}: {exc}") from exc
                    continue
                if stat.S_ISLNK(entry_st.st_mode):
                    candidates.append(name)
            if not candidates:
                if strict:
                    try:
                        with firefox_native_lock_guard(profile_dir, dir_fd=dir_fd):
                            pass
                    except (OSError, RuntimeError) as exc:
                        raise CoreError(
                            "Refusing launch because native profile lock is busy or uncertain: "
                            f"{exc}"
                        ) from exc
                    if not _verify_dir_identity_matches(profile_dir, opened_id, pinned_id):
                        raise CoreError(
                            "Profile directory identity changed during lock verification; "
                            "refusing launch"
                        )
                return []
            try:
                with firefox_native_lock_guard(profile_dir, dir_fd=dir_fd) as verified_lock:
                    removed: list[str] = []
                    for name in candidates:
                        try:
                            if name == "lock":
                                cur_snap = _read_firefox_lock_symlink(profile_dir, dir_fd=dir_fd)
                                if cur_snap is None:
                                    continue
                                if verified_lock is None or cur_snap != verified_lock:
                                    raise RuntimeError(
                                        "Firefox symlink lock changed before removal"
                                    )
                                os.unlink("lock", dir_fd=dir_fd)
                                removed.append("lock")
                                continue
                            if not stat.S_ISLNK(
                                os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
                            ):
                                continue
                            os.unlink(name, dir_fd=dir_fd)
                            removed.append(name)
                        except FileNotFoundError:
                            continue
            except (OSError, RuntimeError) as exc:
                raise CoreError(
                    "Refusing to clean transient browser lockfiles because native profile lock "
                    f"is busy or uncertain: {exc}"
                ) from exc
            if strict and not _verify_dir_identity_matches(profile_dir, opened_id, pinned_id):
                raise CoreError(
                    "Profile directory identity changed during lock cleanup; refusing launch"
                )
            return removed
        finally:
            os.close(dir_fd)

    candidates = []
    for name in _TRANSIENT_LOCKFILES:
        try:
            entry_st = os.lstat(profile_dir / name)
        except FileNotFoundError:
            continue
        except OSError as exc:
            if strict:
                raise CoreError(f"Cannot inspect transient lockfile {name}: {exc}") from exc
            continue
        if stat.S_ISLNK(entry_st.st_mode):
            candidates.append(name)
    if not candidates:
        if strict:
            try:
                with firefox_native_lock_guard(profile_dir):
                    pass
            except (OSError, RuntimeError) as exc:
                raise CoreError(
                    f"Refusing launch because native profile lock is busy or uncertain: {exc}"
                ) from exc
            if not _verify_dir_identity_matches(profile_dir, current_id, pinned_id):
                raise CoreError(
                    "Profile directory identity changed during lock verification; refusing launch"
                )
        return []
    try:
        with firefox_native_lock_guard(profile_dir) as verified_lock:
            if not _verify_dir_identity_matches(profile_dir, current_id, pinned_id):
                if strict:
                    raise CoreError(
                        "Profile directory identity changed during lock verification; "
                        "refusing launch"
                    )
                return []
            removed = []
            for name in candidates:
                if name == "lock":
                    cur_snap = _read_firefox_lock_symlink(profile_dir)
                    if cur_snap is None:
                        continue
                    if verified_lock is None or cur_snap != verified_lock:
                        raise RuntimeError("Firefox symlink lock changed before removal")
                    if not _verify_dir_identity_matches(profile_dir, current_id, pinned_id):
                        if strict:
                            raise CoreError(
                                "Profile directory identity changed before lock removal; "
                                "refusing launch"
                            )
                        return removed
                    (profile_dir / "lock").unlink(missing_ok=True)
                    removed.append("lock")
                    continue
                if not _verify_dir_identity_matches(profile_dir, current_id, pinned_id):
                    if strict:
                        raise CoreError(
                            "Profile directory identity changed before lock removal; "
                            "refusing launch"
                        )
                    return removed
                candidate = profile_dir / name
                if candidate.is_symlink():
                    candidate.unlink(missing_ok=True)
                    removed.append(name)
    except CoreError:
        raise
    except (OSError, RuntimeError) as exc:
        raise CoreError(
            "Refusing to clean transient browser lockfiles because native profile lock "
            f"is busy or uncertain: {exc}"
        ) from exc
    if strict and not _verify_dir_identity_matches(profile_dir, current_id, pinned_id):
        raise CoreError("Profile directory identity changed during lock cleanup; refusing launch")
    return removed


def _verify_expected_camoufox_version(
    profile_dir: Path,
    *,
    dir_fd: int | None,
    expected_id: tuple[int, int],
    pinned_id: tuple[int, int] | None,
    ignore_names: frozenset[str] = frozenset(),
) -> None:
    has_expected, expected_ver = held_profile_lease_version(profile_dir)
    expected_digest = held_profile_lease_migration_digest(profile_dir)
    if not has_expected and expected_digest is None:
        return
    if has_expected:
        try:
            current_ver = inspect_camoufox_profile_version(
                profile_dir,
                allow_transient_lockfiles=False,
                dir_fd=dir_fd,
                ignore_names=ignore_names,
            )
        except (ValueError, OSError) as exc:
            raise CoreError(f"Profile data changed unexpectedly during launch: {exc}") from exc
        if current_ver != expected_ver:
            raise CoreError(
                f"Profile data version changed during launch ({expected_ver!r} -> {current_ver!r}); "
                "refusing launch"
            )
    if expected_digest is not None:
        try:
            current_digest = _compute_profile_tree_digest(profile_dir)
        except (ValueError, OSError) as exc:
            raise CoreError(f"Profile data changed unexpectedly during launch: {exc}") from exc
        if current_digest != expected_digest:
            raise CoreError(
                "Profile data changed after pending migration backup verification; refusing launch"
            )
    if not _verify_dir_identity_matches(profile_dir, expected_id, pinned_id):
        raise CoreError("Profile directory identity changed before launch")


def verify_pinned_camoufox_version(
    profile_dir: Path,
    *,
    dir_fd: int | None = None,
    ignore_names: frozenset[str] = frozenset(),
) -> None:
    """Re-verify the pinned Camoufox version/digest on an already-leased directory."""
    try:
        verify_profile_lease_dir(profile_dir, require_lease=True)
    except RuntimeError as exc:
        raise CoreError(str(exc)) from exc
    _, pinned_id = held_profile_lease_identity(profile_dir)
    try:
        st = os.fstat(dir_fd) if dir_fd is not None else os.lstat(profile_dir)
    except OSError as exc:
        raise CoreError(f"Cannot inspect profile directory before publication: {exc}") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise CoreError("Profile path is not a valid directory before publication")
    expected_id = (st.st_dev, st.st_ino)
    if pinned_id is not None and expected_id != pinned_id:
        raise CoreError("Profile directory identity changed before launch")
    _verify_expected_camoufox_version(
        profile_dir,
        dir_fd=dir_fd,
        expected_id=expected_id,
        pinned_id=pinned_id,
        ignore_names=ignore_names,
    )


@contextlib.contextmanager
def camoufox_profile_ready_guard(
    profile_dir: Path, *, require_lease: bool = False
) -> Iterator[int | None]:
    """Hold native lock guard + optional `dir_fd` after checking lease, locks, and version."""
    try:
        verify_profile_lease_dir(profile_dir, require_lease=require_lease)
    except RuntimeError as exc:
        raise CoreError(str(exc)) from exc
    held, pinned_id = held_profile_lease_identity(profile_dir)
    try:
        l_st = os.lstat(profile_dir)
    except FileNotFoundError:
        if pinned_id is not None:
            raise CoreError(
                "Profile directory disappeared under active lease; refusing launch"
            ) from None
        yield None
        return
    except OSError as exc:
        raise CoreError(f"Cannot inspect profile directory before launch: {exc}") from exc
    if not stat.S_ISDIR(l_st.st_mode):
        raise CoreError("Profile path is not a valid directory before launch")
    if held and pinned_id is None:
        raise CoreError(
            "Profile directory appeared unexpectedly after version verification; refusing launch"
        )
    current_id = (l_st.st_dev, l_st.st_ino)
    if pinned_id is not None and current_id != pinned_id:
        raise CoreError("Profile directory identity changed before launch")
    if _SUPPORTS_CLEANUP_DIR_FD:
        open_flags = (
            os.O_RDONLY
            | os.O_DIRECTORY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            dir_fd = os.open(profile_dir, open_flags)
        except OSError as exc:
            raise CoreError(f"Cannot open profile directory before launch: {exc}") from exc
        try:
            f_st = os.fstat(dir_fd)
            opened_id = (f_st.st_dev, f_st.st_ino)
            if opened_id != current_id or (pinned_id is not None and opened_id != pinned_id):
                raise CoreError("Profile directory identity changed before launch")
            for name in _TRANSIENT_LOCKFILES:
                try:
                    os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise CoreError(
                        f"Cannot inspect transient lockfile {name} before launch: {exc}"
                    ) from exc
                raise CoreError(
                    f"Refusing launch because browser lock artifact is present ({name}); "
                    "close and verify the profile first"
                )
            with contextlib.ExitStack() as native_stack:
                try:
                    native_stack.enter_context(
                        firefox_native_lock_guard(profile_dir, dir_fd=dir_fd)
                    )
                except (OSError, RuntimeError) as exc:
                    raise CoreError(
                        f"Refusing launch because native profile lock is busy or uncertain: {exc}"
                    ) from exc
                _verify_expected_camoufox_version(
                    profile_dir, dir_fd=dir_fd, expected_id=opened_id, pinned_id=pinned_id
                )
                try:
                    verify_profile_lease_dir(profile_dir, require_lease=require_lease)
                except RuntimeError as exc:
                    raise CoreError(str(exc)) from exc
                if not _verify_dir_identity_matches(profile_dir, opened_id, pinned_id):
                    raise CoreError("Profile directory identity changed before launch")
                yield dir_fd
        finally:
            os.close(dir_fd)
    else:
        for name in _TRANSIENT_LOCKFILES:
            try:
                os.lstat(profile_dir / name)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise CoreError(
                    f"Cannot inspect transient lockfile {name} before launch: {exc}"
                ) from exc
            raise CoreError(
                f"Refusing launch because browser lock artifact is present ({name}); "
                "close and verify the profile first"
            )
        with contextlib.ExitStack() as native_stack:
            try:
                native_stack.enter_context(firefox_native_lock_guard(profile_dir))
            except (OSError, RuntimeError) as exc:
                raise CoreError(
                    f"Refusing launch because native profile lock is busy or uncertain: {exc}"
                ) from exc
            _verify_expected_camoufox_version(
                profile_dir, dir_fd=None, expected_id=current_id, pinned_id=pinned_id
            )
            try:
                verify_profile_lease_dir(profile_dir, require_lease=require_lease)
            except RuntimeError as exc:
                raise CoreError(str(exc)) from exc
            if not _verify_dir_identity_matches(profile_dir, current_id, pinned_id):
                raise CoreError("Profile directory identity changed before launch")
            yield None
    try:
        verify_profile_lease_dir(profile_dir, require_lease=require_lease)
    except RuntimeError as exc:
        raise CoreError(str(exc)) from exc
    if not _verify_dir_identity_matches(profile_dir, current_id, pinned_id):
        raise CoreError("Profile directory identity changed before launch")


def verify_profile_ready_for_camoufox(profile_dir: Path, *, require_lease: bool = False) -> None:
    """Non-deleting pre-write/pre-entry check for lease identity, new locks, and native locks."""
    with camoufox_profile_ready_guard(profile_dir, require_lease=require_lease):
        pass


def ensure_pinned_new_profile_dir(profile_dir: Path, *, require_lease: bool = False) -> None:
    """Exclusively create and pin a brand-new absent profile directory before writes."""
    try:
        verify_profile_lease_dir(profile_dir, require_lease=require_lease)
    except RuntimeError as exc:
        raise CoreError(str(exc)) from exc
    held, pinned_id = held_profile_lease_identity(profile_dir)
    if not held or pinned_id is not None:
        return
    try:
        os.lstat(profile_dir)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise CoreError(f"Cannot inspect absent profile directory before creation: {exc}") from exc
    else:
        raise CoreError(
            "Profile directory appeared unexpectedly after version verification; refusing launch"
        )
    try:
        profile_dir.parent.mkdir(parents=True, exist_ok=True)
        os.mkdir(profile_dir)
    except FileExistsError as exc:
        raise CoreError(
            "Profile directory appeared unexpectedly before initialization; refusing launch"
        ) from exc
    except OSError as exc:
        raise CoreError(f"Cannot create new profile directory: {exc}") from exc
    if _SUPPORTS_CLEANUP_DIR_FD:
        open_flags = (
            os.O_RDONLY
            | os.O_DIRECTORY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            dir_fd = os.open(profile_dir, open_flags)
        except OSError as exc:
            raise CoreError(f"Cannot open new profile directory for pinning: {exc}") from exc
        try:
            f_st = os.fstat(dir_fd)
            opened_id = (f_st.st_dev, f_st.st_ino)
            if os.listdir in os.supports_fd:
                entries = os.listdir(dir_fd)
            else:
                entries = os.listdir(profile_dir)
                l_st = os.lstat(profile_dir)
                if not stat.S_ISDIR(l_st.st_mode) or (l_st.st_dev, l_st.st_ino) != opened_id:
                    raise CoreError("New profile directory changed before pinning; refusing launch")
            if entries:
                raise CoreError(
                    "New profile directory is unexpectedly non-empty before pinning; refusing launch"
                )
        finally:
            os.close(dir_fd)
    else:
        if profile_dir.is_symlink():
            raise CoreError("New profile directory became a symbolic link; refusing launch")
        try:
            l_st = os.lstat(profile_dir)
            entries = os.listdir(profile_dir)
        except OSError as exc:
            raise CoreError(f"Cannot verify new profile directory before pinning: {exc}") from exc
        if not stat.S_ISDIR(l_st.st_mode):
            raise CoreError("New profile path is not a valid directory; refusing launch")
        if entries:
            raise CoreError(
                "New profile directory is unexpectedly non-empty before pinning; refusing launch"
            )
        opened_id = (l_st.st_dev, l_st.st_ino)
    pinned = pin_profile_lease_dir(profile_dir, identity=opened_id)
    if pinned != opened_id:
        raise CoreError("Failed to pin newly created profile directory; refusing launch")
    try:
        verify_profile_lease_dir(profile_dir, require_lease=require_lease)
    except RuntimeError as exc:
        raise CoreError(str(exc)) from exc


def is_pending_camoufox_migration(profile_dir: Path, bound_core: str | None) -> bool:
    """True iff `bound_core` is set and on-disk data is a recognized older version."""
    if not bound_core:
        return False
    try:
        data_ver = inspect_camoufox_profile_version(profile_dir, allow_transient_lockfiles=True)
    except ValueError:
        return False
    if data_ver is None:
        return False
    try:
        return version_numbers(data_ver) < version_numbers(bound_core)
    except CoreError:
        return False


def require_not_pending_camoufox_migration(
    profile_dir: Path, bound_core: str | None, *, action: str = "modify"
) -> None:
    if is_pending_camoufox_migration(profile_dir, bound_core):
        raise CoreError(
            f"Cannot {action} while a Camoufox core migration is pending; "
            "complete the first launch on the target core first"
        )


def require_not_pending_camoufox_migration_by_name(
    pm, name: str, profile_dir: Path, *, action: str = "reset fingerprint"
) -> None:
    from ...core.config import PROFILES_FILE
    from .lease import StoreLeaseTimeout, store_lease

    path = Path(PROFILES_FILE)
    try:
        with store_lease(path, timeout=_LAUNCH_BINDING_WAIT_SECONDS):
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                item = data.get(name)
                if isinstance(item, dict) and item.get("engine", "camoufox") == "camoufox":
                    bound = item.get("core_version")
                    if isinstance(bound, str) and bound:
                        require_not_pending_camoufox_migration(profile_dir, bound, action=action)
                    return
    except StoreLeaseTimeout as exc:
        raise ProfileStoreBusyError() from exc
    profile = pm.profiles.get(name) if pm is not None else None
    if profile is not None and profile.engine == "camoufox":
        require_not_pending_camoufox_migration(profile_dir, profile.core_version, action=action)


def _dir_sig(st: os.stat_result) -> tuple[int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns)


def _file_sig(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _snapshot_profile_tree_metadata(
    source: Path,
) -> tuple[dict[str, tuple[int, int, int, int]], dict[str, tuple[int, int, int, int, int]]]:
    """Strict, no-follow metadata snapshot matching backup_and_apply()'s traversal rules."""
    from ..profile.transfer import is_widevine_cdm_dir_name

    if source.is_symlink():
        raise CoreError("Cannot inspect a symlinked profile directory")
    for lock in _TRANSIENT_LOCKFILES:
        p = source / lock
        if p.exists() or p.is_symlink():
            raise CoreError("Browser lock artifact present; close and verify the profile first")
    if not source.exists():
        return {}, {}
    try:
        root_st = os.lstat(source)
    except OSError as exc:
        raise CoreError(
            f"Profile data became unavailable during verification: {exc.strerror or exc}"
        ) from exc
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise CoreError("Cannot inspect a symlinked or non-directory profile path")

    def _raise_walk_error(exc: OSError) -> None:
        raise CoreError(f"Profile data traversal failed: {exc.strerror or exc}") from exc

    dir_sigs: dict[str, tuple[int, int, int, int]] = {".": _dir_sig(root_st)}
    dir_entries: dict[str, frozenset[str]] = {}
    files: dict[str, tuple[int, int, int, int, int]] = {}
    for base, dirs, names in os.walk(source, followlinks=False, onerror=_raise_walk_error):
        base_path = Path(base)
        rel_base = "." if base_path == source else str(base_path.relative_to(source))
        dir_entries[rel_base] = frozenset(dirs) | frozenset(names)
        item_stats: dict[str, os.stat_result] = {}
        for item in dirs + names:
            item_path = base_path / item
            try:
                st = os.lstat(item_path)
            except OSError as exc:
                raise CoreError(
                    f"Profile data became unavailable during verification: {exc.strerror or exc}"
                ) from exc
            if stat.S_ISLNK(st.st_mode):
                raise CoreError("Profile contains symbolic links; verification refused")
            item_stats[item] = st
        if base_path == source:
            dirs[:] = [d for d in dirs if not is_widevine_cdm_dir_name(d)]
        for d in dirs:
            st = item_stats[d]
            if not stat.S_ISDIR(st.st_mode):
                raise CoreError("Profile contains non-directory entry in directory listing")
            dir_sigs[str((base_path / d).relative_to(source))] = _dir_sig(st)
        for item in names:
            if base_path == source and item in _PERSISTENT_LOCKFILES:
                continue
            st = item_stats[item]
            if not stat.S_ISREG(st.st_mode):
                raise CoreError("Profile contains non-regular files")
            rel = str((base_path / item).relative_to(source))
            files[rel] = _file_sig(st)
    if set(dir_entries) != set(dir_sigs):
        raise CoreError("Profile data changed during migration verification; refusing launch")
    for rel_dir, expected_sig in dir_sigs.items():
        dir_path = source if rel_dir == "." else source / rel_dir
        try:
            post_st = os.lstat(dir_path)
            post_names = frozenset(os.listdir(dir_path))
        except OSError as exc:
            raise CoreError(
                f"Profile data became unavailable during verification: {exc.strerror or exc}"
            ) from exc
        if (
            stat.S_ISLNK(post_st.st_mode)
            or not stat.S_ISDIR(post_st.st_mode)
            or _dir_sig(post_st) != expected_sig
            or post_names != dir_entries[rel_dir]
        ):
            raise CoreError("Profile data changed during migration verification; refusing launch")
    for rel_file, expected_file_sig in files.items():
        try:
            post_st = os.lstat(source / rel_file)
        except OSError as exc:
            raise CoreError(
                f"Profile data became unavailable during verification: {exc.strerror or exc}"
            ) from exc
        if (
            stat.S_ISLNK(post_st.st_mode)
            or not stat.S_ISREG(post_st.st_mode)
            or _file_sig(post_st) != expected_file_sig
        ):
            raise CoreError("Profile data changed during migration verification; refusing launch")
    return dir_sigs, files


def _compute_profile_tree_digest(source: Path) -> str:
    """Compute deterministic SHA-256 matching backup_and_apply()'s snapshot rules."""
    before_dirs, before_files = _snapshot_profile_tree_metadata(source)
    file_hashes: dict[str, str] = {}
    for rel in before_files:
        try:
            file_hashes[rel] = _file_sha256(source / rel)
        except OSError as exc:
            raise CoreError(
                f"Profile data became unavailable during verification: {exc.strerror or exc}"
            ) from exc
    after_dirs, after_files = _snapshot_profile_tree_metadata(source)
    if (after_dirs, after_files) != (before_dirs, before_files):
        raise CoreError("Profile data changed during migration verification; refusing launch")
    return _tree_digest_from_hashes(file_hashes)


def _validate_archive_in_snapshot(entry: Path, meta: dict) -> Path | None:
    archive_name = meta.get("archive_name")
    archive_sha = meta.get("archive_sha256")
    if (
        not isinstance(archive_name, str)
        or not archive_name
        or Path(archive_name).name != archive_name
        or not archive_name.endswith(".zip")
        or not isinstance(archive_sha, str)
        or len(archive_sha) != 64
    ):
        return None
    zips = [z for z in entry.glob("*.zip") if z.is_file() and not z.is_symlink()]
    if len(zips) != 1 or zips[0].name != archive_name:
        return None
    zip_path = zips[0]
    try:
        if _file_sha256(zip_path) != archive_sha:
            return None
        with zipfile.ZipFile(zip_path) as zf:
            if zf.testzip() is not None:
                return None
    except (OSError, zipfile.BadZipFile):
        return None
    return zip_path


def verify_pending_camoufox_migration(
    name: str, profile_dir: Path, data_ver: str, target_ver: str
) -> str:
    """Authorize a one-time 158->159 launch via split store_lease acquisitions.

    Caller MUST hold `profile_lease(profile_dir)`. Holds `store_lease` only for
    two brief reads/rechecks so large-profile hashing never blocks unrelated launches.
    """
    from ...core.config import PROFILES_FILE
    from .lease import StoreLeaseTimeout, store_lease

    store_path = Path(PROFILES_FILE)

    def _read_store_row() -> tuple[str, str]:
        try:
            with store_lease(store_path, timeout=_LAUNCH_BINDING_WAIT_SECONDS):
                if not store_path.exists():
                    raise CoreError("Profile store missing; cannot verify pending migration")
                data = json.loads(store_path.read_text(encoding="utf-8"))
                item = data.get(name)
                if not isinstance(item, dict) or item.get("engine", "camoufox") != "camoufox":
                    raise CoreError("Profile removed or engine changed; refusing migration launch")
                core_ver = item.get("core_version")
                inst_id = item.get("_instance_id")
                if core_ver != target_ver:
                    raise CoreError(
                        f"Stored core binding {core_ver!r} does not match target {target_ver!r}"
                    )
                if not isinstance(inst_id, str) or not inst_id:
                    raise CoreError("Missing profile instance ID; cannot verify pending migration")
                return core_ver, inst_id
        except StoreLeaseTimeout as exc:
            raise ProfileStoreBusyError() from exc

    _, initial_inst_id = _read_store_row()
    expected_store = _lease_key(store_path)
    expected_source = _lease_key(profile_dir)
    current_tree_sha = _compute_profile_tree_digest(profile_dir)

    bkp_root = backup_home()
    matched = False
    if bkp_root.is_dir() and not bkp_root.is_symlink():
        for entry in sorted(bkp_root.iterdir()):
            if not entry.name.startswith("core-") or entry.is_symlink() or not entry.is_dir():
                continue
            manifest = entry / "recovery.json"
            if not manifest.is_file() or manifest.is_symlink():
                continue
            try:
                meta = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            if (
                meta.get("engine") == "camoufox"
                and meta.get("profile_name") == name
                and meta.get("store_path") == expected_store
                and meta.get("source_dir") == expected_source
                and meta.get("profile_instance_id") == initial_inst_id
                and meta.get("previous_core") == data_ver
                and meta.get("target_core") == target_ver
                and meta.get("data_sha256") == current_tree_sha
                and _validate_archive_in_snapshot(entry, meta) is not None
            ):
                matched = True
                break

    if not matched:
        raise CoreError(
            "No matching verified pre-upgrade backup snapshot found for pending "
            f"{data_ver} -> {target_ver} migration"
        )

    _, rechecked_inst_id = _read_store_row()
    if rechecked_inst_id != initial_inst_id:
        raise CoreError("Profile identity changed during migration verification; refusing launch")
    return current_tree_sha


def resolve_camoufox_launch_target(
    name: str, profile_dir: Path, bound_core: str
) -> tuple[Path, bool]:
    """Resolve Camoufox executable and enforce data-vs-target check before writes.

    Returns `(executable_path, pending_migration)`. Caller MUST hold `profile_lease`.
    """
    try:
        verify_profile_lease_dir(profile_dir)
    except RuntimeError as exc:
        raise CoreError(str(exc)) from exc
    lease_held = has_profile_lease(profile_dir)
    if lease_held:
        pin_profile_lease_dir(profile_dir)
    try:
        data_ver = inspect_camoufox_profile_version(
            profile_dir, allow_transient_lockfiles=lease_held
        )
    except ValueError as exc:
        raise CoreError(f"Unknown or corrupt Camoufox profile version: {exc}") from exc

    if bound_core:
        exe = bound_executable("camoufox", bound_core)
        target_ver = bound_core
    else:
        exe, target_ver = resolve_camoufox_executable(version=data_ver)
    if exe is None or not target_ver:
        needed = data_ver or "default"
        if data_ver == CAMOUFOX_LEGACY_VERSION and not bound_core:
            if os.name == "nt":
                raise CoreError(
                    f"Required Camoufox runtime ({needed}) is not installed. "
                    "Staging alone cannot migrate this profile on Windows; "
                    f"install the matching {needed} runtime until backed-up migration is supported."
                )
            raise CoreError(
                f"Required Camoufox runtime ({needed}) is not installed. "
                f"Open Browser cores -> Back up and apply ({CAMOUFOX_VERSION}) to safely upgrade this profile."
            )
        raise CoreError(f"Required Camoufox runtime ({needed}) is not installed")

    if target_ver not in CAMOUFOX_RELEASES:
        raise CoreError(
            f"Unsupported Camoufox runtime version {target_ver!r}; "
            f"expected one of {', '.join(sorted(CAMOUFOX_RELEASES))}"
        )

    if data_ver is not None:
        data_nums = version_numbers(data_ver)
        target_nums = version_numbers(target_ver)
        if data_nums > target_nums:
            raise CoreError(
                f"Refusing downgrade: profile data is {data_ver}, target runtime is {target_ver}"
            )
        if data_nums < target_nums:
            if bound_core != target_ver:
                raise CoreError(
                    f"Refusing unbacked upgrade from {data_ver} to {target_ver}; "
                    "use backed-up Core Manager activation"
                )
            approved_digest = verify_pending_camoufox_migration(
                name, profile_dir, data_ver, target_ver
            )
            try:
                verify_profile_lease_dir(profile_dir)
            except RuntimeError as exc:
                raise CoreError(str(exc)) from exc
            if lease_held:
                pin_profile_lease_version(
                    profile_dir,
                    data_ver,
                    migration_digest=approved_digest if isinstance(approved_digest, str) else None,
                )
            return exe, True
    if lease_held:
        cleanup_stale_transient_lockfiles(profile_dir, strict=True)
        try:
            verify_profile_lease_dir(profile_dir)
        except RuntimeError as exc:
            raise CoreError(str(exc)) from exc
        pin_profile_lease_version(profile_dir, data_ver, migration_digest=None)
    return exe, False


def find_legacy_camoufox_snapshots(backup_root: Path) -> list[Path]:
    """Return pre-0.5.12 Camoufox snapshots lacking the new integrity/identity fields."""
    legacy: list[Path] = []
    if not backup_root.is_dir() or backup_root.is_symlink():
        return legacy
    for entry in sorted(backup_root.iterdir()):
        if not entry.name.startswith("core-") or entry.is_symlink() or not entry.is_dir():
            continue
        manifest = entry / "recovery.json"
        if not manifest.is_file() or manifest.is_symlink():
            continue
        try:
            meta = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(meta, dict)
            and meta.get("engine") == "camoufox"
            and any(field not in meta for field in _CAMOUFOX_SNAPSHOT_FIELDS)
        ):
            legacy.append(entry)
    return legacy


def _camoufox_inventory() -> dict:
    raw_override = _camoufox_override_raw()
    override = bool((raw_override or "").strip())
    exe, version = resolve_camoufox_executable(use_multiversion_module=True)
    return {
        "engine": "camoufox",
        "selected_version": version,
        "installed": bool(exe and exe.is_file()),
        "override": override,
        "source": "binary metadata (not attached live browser)",
        "executable": str(exe) if exe and exe.is_file() else None,
    }


def inventory() -> dict:
    rows = []
    try:
        rows.append(_camoufox_inventory())
    except (OSError, ValueError, KeyError, TypeError) as exc:
        rows.append(
            {"engine": "camoufox", "selected_version": None, "installed": False, "error": str(exc)}
        )
    from chrome_engine.release import default_version

    rows.append(
        {
            "engine": "chrome",
            "selected_version": default_version(),
            "installed": fetch.installed_executable() is not None,
            "override": False,
            "source": "app pin; stock Chrome is not this engine",
        }
    )
    stack = _stack()
    candidates = []
    for engine, releases in (("camoufox", [CAMOUFOX_RELEASE]), ("chrome", RELEASES.values())):
        for release in releases:
            reason = None
            size_bytes: int | None = None
            staged = False
            try:
                asset = _host_asset(engine, release)
                size_bytes = asset.size
                host_rel = _host_release_view(release, asset)
                stage_root = staging_home() / engine
                exe = fetch.installed_release(host_rel, stage_root)
                if exe is not None and engine == "camoufox":
                    _check_staged_camoufox(exe, release.version)
                staged = exe is not None
                if not staged:
                    foreign_err = _foreign_staged_error(engine, release, host_rel, stage_root)
                    if foreign_err:
                        raise CoreError(foreign_err)
                if stack != PAIRED_STACK:
                    raise CoreError(
                        "Runtime libraries differ from the reviewed stack; re-review required"
                    )
            except ValueError as exc:
                reason = str(exc)
            act_blocked = release.activation_blocked_reason
            candidates.append(
                {
                    "engine": engine,
                    "version": release.version,
                    "size_bytes": size_bytes,
                    "staged": staged,
                    "can_stage": reason is None,
                    "blocked_reason": reason,
                    "can_activate": reason is None and os.name != "nt" and act_blocked is None,
                    "activation_blocked_reason": act_blocked,
                }
            )
    return {
        "cores": rows,
        "libraries": stack,
        "candidates": candidates,
        "storage_home": str(staging_home()),
        "backup_home": str(backup_home()),
        "free_bytes": _disk_free_bytes(staging_home()),
        "activation_allowed": os.name != "nt",
        "activation_blocked_reason": "Windows private backup ACL verification is not supported yet"
        if os.name == "nt"
        else None,
        "policy": "per-profile apply only after explicit backup and apply confirmations; no restart or downgrade",
    }


def _prepare_stage_target(
    engine: str, version: str, *, confirm_download: bool = False
) -> tuple[Release, Asset, Path, Path]:
    if not confirm_download:
        raise CoreError("Explicit download confirmation is required")
    if engine == "camoufox" and version == CAMOUFOX_LEGACY_VERSION:
        raise CoreError(
            f"Only Camoufox {CAMOUFOX_VERSION} is approved for new staging; {version!r} is recovery-only"
        )
    release = approved(engine, version)
    asset = _host_asset(engine, release)

    from ...core.config import DATA_DIR

    home = staging_home().resolve()
    destination = home / engine
    if destination.is_symlink() or (destination / release.version).is_symlink():
        raise CoreError("Core staging cannot follow engine/version symbolic links")
    for protected in (
        Path(DATA_DIR).resolve(),
        fetch.engine_home().resolve(),
        *(p.resolve() for p in _camoufox_cache_dirs()),
    ):
        if home.is_relative_to(protected) or protected.is_relative_to(home):
            raise CoreError(
                "Core staging must be separate from profile data and active core caches"
            )
        if destination.resolve().is_relative_to(protected):
            raise CoreError(
                "Core staging must be separate from profile data and active core caches"
            )
    if _stack() != PAIRED_STACK:
        raise CoreError("Runtime libraries differ from the reviewed stack; re-review required")
    host_rel = _host_release_view(release, asset)
    foreign_err = _foreign_staged_error(engine, release, host_rel, destination)
    if foreign_err:
        raise CoreError(foreign_err)
    return release, asset, home, destination


def _execute_stage_locked(
    engine: str,
    version: str,
    release: Release,
    asset: Asset,
    home: Path,
    destination: Path,
    *,
    progress: Callable[[int, int], None] | None = None,
    on_phase: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    def _prepare(root: Path, executable: Path) -> None:
        if on_phase is not None:
            on_phase("preparing")
        if engine == "camoufox":
            # Camoucat's own installer grants execute bits to bundled helpers;
            # ZipFile does not preserve them. Only touch this unactivated tree.
            if os.name != "nt":
                for file in root.rglob("*"):
                    if file.is_file():
                        file.chmod(file.stat().st_mode | 0o111)
            from .search import ensure_google_search

            ensure_google_search(str(executable))

    # Prune in another desktop/API process must not remove a live download.
    with profile_lease(home):
        host_rel = _host_release_view(release, asset)
        foreign_err = _foreign_staged_error(engine, release, host_rel, destination)
        if foreign_err:
            raise CoreError(foreign_err)
        kwargs: dict = {"prepare": _prepare}
        if progress is not None:
            kwargs["progress"] = progress
        if cancel_event is not None:
            kwargs["cancel_event"] = cancel_event
        exe = fetch.install_release(host_rel, asset, destination, **kwargs)
        if engine == "camoufox":
            _check_staged_camoufox(exe, version)
        return exe


def stage(engine: str, version: str, *, confirm_download: bool = False) -> dict:
    release, asset, home, destination = _prepare_stage_target(
        engine, version, confirm_download=confirm_download
    )
    if not _STAGE_LOCK.acquire(blocking=False):
        raise CoreError("Another core download is already running; refresh before retrying")
    try:
        exe = _execute_stage_locked(engine, version, release, asset, home, destination)
        return {"engine": engine, "version": version, "staged": exe.is_file(), "activated": False}
    finally:
        _STAGE_LOCK.release()


def _copy_stage_job(job: dict | None) -> dict | None:
    return dict(job) if job is not None else None


def start_stage(engine: str, version: str, *, confirm_download: bool = False) -> dict:
    global _STAGE_JOB, _STAGE_CANCEL
    release, asset, home, destination = _prepare_stage_target(
        engine, version, confirm_download=confirm_download
    )
    cancel_event = threading.Event()
    now = time.time()
    job_id = uuid.uuid4().hex
    job: dict = {
        "job_id": job_id,
        "engine": engine,
        "version": version,
        "status": "running",
        "phase": "downloading",
        "downloaded_bytes": 0,
        "total_bytes": int(asset.size),
        "percent": 0.0,
        "speed_bps": 0.0,
        "eta_seconds": None,
        "started_at": now,
        "finished_at": None,
        "error": None,
        "staged": False,
    }
    snapshot = dict(job)
    last_sample = [time.monotonic(), 0, 0.0]

    def _update(**fields) -> None:
        with _STAGE_JOB_LOCK:
            if _STAGE_JOB is not None and _STAGE_JOB.get("job_id") == job_id:
                _STAGE_JOB.update(fields)

    def _fail_job(exc: BaseException) -> str:
        msg = str(exc) or type(exc).__name__
        _update(
            status="error",
            phase="error",
            speed_bps=0.0,
            eta_seconds=None,
            error=msg,
            finished_at=time.time(),
        )
        return msg

    def _on_progress(done: int, total: int) -> None:
        eff_total = max(int(total or 0), int(asset.size or 0))
        eff_done = max(0, int(done or 0))
        now_m = time.monotonic()
        dt = now_m - last_sample[0]
        updates: dict = {
            "downloaded_bytes": eff_done,
            "total_bytes": eff_total,
            "percent": round(min(100.0, (eff_done * 100.0 / eff_total)), 1)
            if eff_total > 0
            else 0.0,
        }
        if dt >= 0.08 and eff_done >= last_sample[1]:
            inst_speed = (eff_done - last_sample[1]) / dt
            prev_speed = last_sample[2]
            speed = inst_speed if prev_speed <= 0 else (0.3 * inst_speed + 0.7 * prev_speed)
            updates["speed_bps"] = round(speed, 1)
            remaining = max(0, eff_total - eff_done)
            updates["eta_seconds"] = round(remaining / speed, 1) if speed > 1 else None
            last_sample[0] = now_m
            last_sample[1] = eff_done
            last_sample[2] = speed
        with _STAGE_JOB_LOCK:
            if _STAGE_JOB is not None and _STAGE_JOB.get("job_id") == job_id:
                if (
                    eff_total > 0
                    and eff_done >= eff_total
                    and _STAGE_JOB.get("phase") == "downloading"
                ):
                    updates["phase"] = "extracting"
                _STAGE_JOB.update(updates)

    def _on_phase(phase_name: str) -> None:
        _update(phase=phase_name)

    # Thread.start() can be interrupted after spawning. Only the first claimant
    # may run or fail this job and release the stage lock, even after a retry.
    claimed = False

    def _claim_job() -> bool:
        nonlocal claimed
        with _STAGE_JOB_LOCK:
            if claimed:
                return False
            claimed = True
            return True

    def _run() -> None:
        if not _claim_job():
            return
        try:
            exe = _execute_stage_locked(
                engine,
                version,
                release,
                asset,
                home,
                destination,
                progress=_on_progress,
                on_phase=_on_phase,
                cancel_event=cancel_event,
            )
            eff_total = int(asset.size or 0)
            with _STAGE_JOB_LOCK:
                prev_done = (
                    int(_STAGE_JOB.get("downloaded_bytes") or 0)
                    if _STAGE_JOB and _STAGE_JOB.get("job_id") == job_id
                    else 0
                )
            _update(
                status="done",
                phase="done",
                percent=100.0,
                downloaded_bytes=max(prev_done, eff_total),
                total_bytes=eff_total,
                speed_bps=0.0,
                eta_seconds=0.0,
                staged=exe.is_file(),
                error=None,
                finished_at=time.time(),
            )
        except fetch.InstallCancelled:
            _update(
                status="cancelled",
                phase="cancelled",
                speed_bps=0.0,
                eta_seconds=None,
                error=None,
                finished_at=time.time(),
            )
        except (ValueError, OSError, fetch.FetchError, RuntimeError) as exc:
            _fail_job(exc)
        except BaseException as exc:
            _fail_job(exc)
            raise
        finally:
            _STAGE_LOCK.release()

    if not _STAGE_LOCK.acquire(blocking=False):
        raise CoreError("Another core download is already running; refresh before retrying")
    try:
        with _STAGE_JOB_LOCK:
            _STAGE_JOB = job
            _STAGE_CANCEL = cancel_event
        threading.Thread(target=_run, daemon=True, name=f"core-stage-{engine}").start()
    except BaseException as exc:
        if _claim_job():
            try:
                msg = _fail_job(exc)
            finally:
                _STAGE_LOCK.release()
        else:
            msg = str(exc) or type(exc).__name__
        if isinstance(exc, RuntimeError):
            raise CoreError(msg) from exc
        raise
    return snapshot


def stage_status() -> dict:
    with _STAGE_JOB_LOCK:
        job = _copy_stage_job(_STAGE_JOB)
    return {
        "active": bool(job and job.get("status") == "running"),
        "job": job,
    }


def cancel_stage(job_id: str | None = None) -> dict:
    with _STAGE_JOB_LOCK:
        job = _STAGE_JOB
        ev = _STAGE_CANCEL
        can_cancel = bool(
            job
            and job.get("status") == "running"
            and ev is not None
            and (job_id is None or job.get("job_id") == job_id)
        )
        if can_cancel and ev is not None:
            ev.set()
        snapshot = _copy_stage_job(job)
    return {"cancelling": can_cancel, "job": snapshot}


def bound_executable(engine: str, version: str, *, allow_unreleased: bool = False) -> Path:
    release = approved(engine, version)
    asset = _host_asset(engine, release)
    if release.activation_blocked_reason and not allow_unreleased:
        raise CoreError(release.activation_blocked_reason)
    if _stack() != PAIRED_STACK:
        raise CoreError("Bound core requires its reviewed runtime stack; refusing fallback")
    stage_root = staging_home() / engine
    host_rel = _host_release_view(release, asset)
    exe = fetch.installed_release(host_rel, stage_root)
    if exe is None:
        foreign_err = _foreign_staged_error(engine, release, host_rel, stage_root)
        if foreign_err:
            raise CoreError(foreign_err)
        raise CoreError("Approved core is not staged; download and verify it first")
    if engine == "chrome":
        from chrome_engine.fury import verify_release_executable

        try:
            verify_release_executable(release, exe, expected_root=stage_root / release.version)
        except (OSError, ValueError, RuntimeError) as exc:
            raise CoreError(str(exc)) from exc
    elif engine == "camoufox":
        _check_staged_camoufox(exe, release.version)
    return exe


def resolve_legacy_unbound_chrome_executable(version: str) -> Path | None:
    """Return an active or verified staged executable for an unbound legacy Chrome core."""
    active = fetch.installed_executable(version)
    if active is not None:
        return active
    if version not in RELEASES:
        return None
    release = RELEASES[version]
    try:
        asset = _host_asset("chrome", release)
    except CoreError:
        return None
    if (
        fetch.installed_release(_host_release_view(release, asset), staging_home() / "chrome")
        is None
    ):
        return None
    return bound_executable("chrome", version)


def backup_and_apply(
    pm,
    bl,
    name: str,
    engine: str,
    version: str,
    *,
    confirm_backup=False,
    confirm_apply=False,
    allow_unreleased_activation: bool = False,
) -> dict:
    """Back up one stopped profile, then change only its future core binding.

    Never opens a browser, rewrites browser storage, restores data, or downgrades.
    Backup is local/private and contains credentials; no cloud/Git upload.
    """
    import shutil
    import tempfile
    from datetime import datetime, timezone

    from ..profile.transfer import export_to_zip, is_widevine_cdm_dir_name
    from .lease import native_profile_guard, store_lease

    if not (confirm_backup and confirm_apply):
        raise CoreError("Separate backup and apply confirmations are required")
    if os.name == "nt":
        raise CoreError(
            "Core apply on Windows is blocked until private backup ACL verification is supported; staging is available"
        )
    if engine == "camoufox" and version == CAMOUFOX_LEGACY_VERSION:
        raise CoreError(
            f"Only Camoufox {CAMOUFOX_VERSION} is approved for activation; {version!r} is recovery-only"
        )
    blocked = (
        RELEASES[version].activation_blocked_reason
        if engine == "chrome" and version in RELEASES
        else (
            CAMOUFOX_RELEASE.activation_blocked_reason
            if engine == "camoufox" and version == CAMOUFOX_VERSION
            else None
        )
    )
    if blocked and not allow_unreleased_activation:
        raise CoreError(blocked)

    def _resolve_bound(ver: str) -> Path:
        if allow_unreleased_activation:
            return bound_executable(engine, ver, allow_unreleased=True)
        return bound_executable(engine, ver)

    _resolve_bound(version)
    from ...core.config import PROFILES_FILE

    with bl.exclusive(name), pm._lock, store_lease(PROFILES_FILE):
        pm._check_store_current()
        _resolve_bound(version)
        profile = pm.profiles.get(name)
        if profile is None:
            raise CoreError("Profile not found")
        if profile.engine != engine:
            raise CoreError("Cross-engine migration is not supported")
        if profile.core_version == version:
            return {"applied": False, "reason": "already bound to this core"}
        source = Path(pm._data_path(name))
        current = profile.core_version
        previous_exe = _resolve_bound(current) if current else None
        if current is None:
            if engine == "chrome":
                selected = next(c for c in inventory()["cores"] if c["engine"] == engine)
                default_ver = selected["selected_version"]
                from chrome_engine.fury import verify_release_executable
                from chrome_engine.release import get_release, infer_unbound_chrome_version

                try:
                    current = infer_unbound_chrome_version(source, default=default_ver)
                except ValueError as exc:
                    raise CoreError(str(exc)) from exc
                if current == default_ver:
                    previous_exe = fetch.installed_executable()
                    if previous_exe is not None:
                        try:
                            verify_release_executable(
                                RELEASES.get(current) or get_release(current), previous_exe
                            )
                        except (OSError, ValueError, RuntimeError) as exc:
                            raise CoreError(
                                f"Previous default core binary failed verification: {exc}"
                            ) from exc
                else:
                    try:
                        previous_exe = resolve_legacy_unbound_chrome_executable(current)
                    except CoreError as exc:
                        raise CoreError(
                            f"Previous default core binary failed verification: {exc}"
                        ) from exc
                    if previous_exe is not None:
                        try:
                            verify_release_executable(
                                RELEASES.get(current) or get_release(current), previous_exe
                            )
                        except (OSError, ValueError, RuntimeError) as exc:
                            raise CoreError(
                                f"Previous default core binary failed verification: {exc}"
                            ) from exc
            else:
                try:
                    disk_ver = inspect_camoufox_profile_version(source)
                except ValueError as exc:
                    raise CoreError(
                        f"Cannot establish current Camoufox profile version: {exc}"
                    ) from exc
                if disk_ver is not None:
                    current = disk_ver
                    previous_exe, _ = resolve_camoufox_executable(version=current)
                else:
                    previous_exe, current = resolve_camoufox_executable()

        if version_numbers(version) < version_numbers(current):
            raise CoreError(
                "Core downgrade is blocked; use a separately reviewed snapshot recovery"
            )
        if source.is_symlink():
            raise CoreError("Cannot back up a symlinked profile directory")
        from ...core.config import (
            PendingProfileDeleteError,
            StorageIdentity,
            StorageVolumeUnmountedError,
            require_no_pending_delete,
            require_same_storage_root,
            storage_root_identity,
        )

        root_identity: StorageIdentity | None = None
        known_names = tuple(pm.profiles.keys())

        def _require_source_mounted() -> StorageIdentity:
            nonlocal root_identity
            try:
                if root_identity is None:
                    root_identity = storage_root_identity(source.parent)
                else:
                    require_same_storage_root(source.parent, root_identity)
                require_no_pending_delete(
                    source,
                    known_profiles=known_names,
                    profiles_file=getattr(pm, "profiles_file", None),
                )
            except (StorageVolumeUnmountedError, PendingProfileDeleteError) as exc:
                raise CoreError(str(exc)) from exc
            return root_identity

        def _raise_walk_error(exc: OSError) -> None:
            raise CoreError(f"Profile data traversal failed: {exc.strerror or exc}") from exc

        _require_source_mounted()
        bkp_raw = backup_home()
        if bkp_raw.is_symlink():
            raise CoreError("Backup directory must not be a symbolic link")
        root = bkp_raw.resolve()
        data_root = source.parent.resolve()
        for protected in (data_root, staging_home().resolve(), fetch.engine_home().resolve()):
            if root.is_relative_to(protected) or protected.is_relative_to(root):
                raise CoreError("Backup must be separate from profile data and core caches")

        def snapshot():
            _require_source_mounted()
            for lock in _TRANSIENT_LOCKFILES:
                p = source / lock
                if p.exists() or p.is_symlink():
                    raise CoreError(
                        "Browser lock artifact present; close and verify the profile first (no lock is removed automatically)"
                    )
            files = {}
            if source.exists():
                for base, dirs, names in os.walk(
                    source, followlinks=False, onerror=_raise_walk_error
                ):
                    for item in dirs + names:
                        if (Path(base) / item).is_symlink():
                            raise CoreError("Profile contains symbolic links; backup refused")
                    if Path(base) == source:
                        dirs[:] = [d for d in dirs if not is_widevine_cdm_dir_name(d)]
                    for item in names:
                        if Path(base) == source and item in _PERSISTENT_LOCKFILES:
                            continue
                        p = Path(base) / item
                        try:
                            st = p.stat()
                        except OSError as exc:
                            raise CoreError(
                                f"Profile data became unavailable during snapshot: {exc.strerror or exc}"
                            ) from exc
                        if not p.is_file():
                            raise CoreError("Profile contains non-regular files")
                        files[str(p.relative_to(source))] = (st.st_size, st.st_mtime_ns, st.st_ino)
            _require_source_mounted()
            return files

        with profile_lease(source), native_profile_guard(source, engine):
            before = snapshot()
            # Legacy 158.0.1-beta.41 is a checksum-pinned official release; allow
            # backed-up upgrade to 159 even if the old cache was already removed.
            allow_missing_legacy_camoufox = (
                engine == "camoufox" and current == CAMOUFOX_LEGACY_VERSION
            )
            if (
                before
                and not (previous_exe and previous_exe.is_file())
                and not allow_missing_legacy_camoufox
            ):
                raise CoreError(
                    "Previous core binary is missing; safe recovery cannot be established"
                )
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if root.stat().st_mode & 0o077:
                raise CoreError("Backup root must be private (0700)")
            if shutil.disk_usage(root).free < sum(v[0] for v in before.values()) + 10 * 1024 * 1024:
                raise CoreError("Insufficient free disk space for a complete backup")
            directory = Path(tempfile.mkdtemp(prefix="core-", dir=root))
            verified = False
            try:
                ok, archive = export_to_zip(
                    profile,
                    str(source),
                    str(directory),
                    include_data=True,
                    exclude_files=_PERSISTENT_LOCKFILES,
                    expected_root_identity=root_identity,
                    known_profiles=known_names,
                    profiles_file=getattr(pm, "profiles_file", None),
                )
                if not ok:
                    raise CoreError("Backup failed; core binding was not changed")
                archive = Path(archive)
                archive.chmod(0o600)
                file_hashes: dict[str, str] = {}
                with zipfile.ZipFile(archive) as z:
                    if z.testzip() is not None:
                        raise CoreError("Backup verification failed; binding unchanged")
                    if {
                        n.removeprefix("data/") for n in z.namelist() if n.startswith("data/")
                    } != set(before):
                        raise CoreError("Backup file list mismatch; binding unchanged")

                    def digest(stream):
                        value = hashlib.sha256()
                        while chunk := stream.read(1024 * 1024):
                            value.update(chunk)
                        return value.hexdigest()

                    for relative in before:
                        try:
                            with (
                                (source / relative).open("rb") as original,
                                z.open("data/" + relative.replace(os.sep, "/")) as saved,
                            ):
                                orig_hash = digest(original)
                                saved_hash = digest(saved)
                                if orig_hash != saved_hash:
                                    raise CoreError("Backup content mismatch; binding unchanged")
                                file_hashes[relative] = orig_hash
                        except OSError as exc:
                            raise CoreError(
                                f"Profile data became unavailable during verification: "
                                f"{exc.strerror or exc}"
                            ) from exc
                if snapshot() != before:
                    raise CoreError("Profile data changed during backup; binding unchanged")
                archive_sha256 = _file_sha256(archive)
                data_sha256 = _tree_digest_from_hashes(file_hashes)
                with pm._session_lock:
                    prev_inst_id = pm._profile_instance_id.get(name)
                    inst_id = prev_inst_id or uuid.uuid4().hex
                    pm._profile_instance_id[name] = inst_id
                manifest = directory / "recovery.json"
                manifest_payload = {
                    "engine": engine,
                    "profile_name": name,
                    "store_path": _lease_key(PROFILES_FILE),
                    "source_dir": _lease_key(source),
                    "profile_instance_id": inst_id,
                    "archive_name": archive.name,
                    "archive_sha256": archive_sha256,
                    "data_sha256": data_sha256,
                    "previous_core": current,
                    "target_core": version,
                    "previous_binding": profile.core_version,
                    "excluded_native_lockfiles": list(_PERSISTENT_LOCKFILES),
                    "previous_executable": str(previous_exe) if previous_exe else None,
                    "libraries": _stack(),
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "warning": "Restore requires matching old data snapshot AND old runtime; never open migrated data with old core.",
                }
                manifest.write_text(json.dumps(manifest_payload, indent=2), encoding="utf-8")
                manifest.chmod(0o600)
                _require_source_mounted()
                verified = True
                previous = profile.core_version
                profile.core_version = version
                try:
                    pm.save_profiles(strict=True)
                except Exception:
                    profile.core_version = previous
                    with pm._session_lock:
                        if prev_inst_id is None:
                            pm._profile_instance_id.pop(name, None)
                        else:
                            pm._profile_instance_id[name] = prev_inst_id
                    raise
                return {
                    "applied": True,
                    "version": version,
                    "backup_path": str(archive),
                    "recovery_manifest": str(manifest),
                    "browser_started": False,
                    "profile_data_changed": False,
                }
            finally:
                if not verified:
                    shutil.rmtree(directory, ignore_errors=True)


def launch_binding(
    name: str, engine: str, requested: str = "", *, require_store: bool = False
) -> str:
    """Resolve persisted binding under store lease; refuse corrupt/stale launch data."""
    from ...core.config import PROFILES_FILE
    from .lease import StoreLeaseTimeout, store_lease

    path = Path(PROFILES_FILE)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(store_lease(path, timeout=_LAUNCH_BINDING_WAIT_SECONDS))
        except StoreLeaseTimeout as exc:
            raise ProfileStoreBusyError() from exc
        if not path.exists():
            if require_store:
                raise CoreError("Profile store is missing; refusing launch")
            return requested  # Standalone runner with no managed profile store.
        data = json.loads(path.read_text(encoding="utf-8"))
        item = data.get(name)
        if not isinstance(item, dict) or item.get("engine", "camoufox") != engine:
            raise CoreError("Profile removed or engine changed; refresh before launching")
        version = item.get("core_version")
        if version is not None and not isinstance(version, str):
            raise CoreError("Invalid stored core binding; refusing legacy fallback")
        return version or ""


def _tree_size(path: Path) -> int:
    total = 0
    for base, _, names in os.walk(path, followlinks=False):
        for name in names:
            item = Path(base) / name
            if not item.is_symlink():
                with contextlib.suppress(OSError):
                    total += item.stat().st_size
    return total


def _staged_core_for_executable(
    exe_path: str | None, stage_resolved: Path
) -> tuple[str, str] | None:
    if not exe_path:
        return None
    try:
        resolved = Path(exe_path).resolve()
    except OSError:
        return None
    for engine in ("camoufox", "chrome"):
        edir = stage_resolved / engine
        if edir.is_dir() and resolved.is_relative_to(edir):
            rel = resolved.relative_to(edir)
            if rel.parts:
                return (engine, rel.parts[0])
    return None


def _retain_other_host_stage(engine: str, release: Release, root: Path) -> bool:
    """An installation unusable on this host may still be needed on the original host."""
    try:
        asset = _host_asset(engine, release)
    except CoreError:
        return fetch.installed_release(release, root) is not None
    return (
        _foreign_staged_error(engine, release, _host_release_view(release, asset), root) is not None
    )


def prune_unused(pm, bl, *, confirm_prune: bool = False) -> dict:
    """Remove unbound staged cores and superseded/orphaned backup snapshots."""
    import shutil

    from ...core.config import DATA_DIR, PROFILES_FILE
    from .lease import store_lease

    if not confirm_prune:
        raise CoreError("Explicit prune confirmation is required")
    if os.name == "nt":
        raise CoreError(
            "Core/backup pruning on Windows is blocked until ACL verification is supported"
        )
    if not _STAGE_LOCK.acquire(blocking=False):
        raise CoreError("Another core operation is already running; refresh before retrying")
    try:
        stage_root = staging_home()
        bkp_root = backup_home()
        if stage_root.is_symlink() or bkp_root.is_symlink():
            raise CoreError("Cannot prune symlinked storage roots")
        stage_resolved = stage_root.resolve()
        bkp_resolved = bkp_root.resolve()
        if stage_resolved.is_relative_to(bkp_resolved) or bkp_resolved.is_relative_to(
            stage_resolved
        ):
            raise CoreError("Staging and backup directories must be separate")
        for protected in (
            Path(DATA_DIR).resolve(),
            fetch.engine_home().resolve(),
            *(p.resolve() for p in _camoufox_cache_dirs()),
        ):
            for candidate in (stage_resolved, bkp_resolved):
                if candidate.is_relative_to(protected) or protected.is_relative_to(candidate):
                    raise CoreError(
                        "Storage roots must be separate from profile data and active caches"
                    )
        with (
            profile_lease(stage_resolved),
            pm._lock,
            store_lease(PROFILES_FILE),
            contextlib.ExitStack() as prof_leases,
        ):
            pm._check_store_current()
            if bl and (bl.running_profile_names() or getattr(bl, "_busy", None)):
                raise CoreError("Stop all running profiles before pruning cores or backups")
            for p_name in sorted(pm.profiles):
                try:
                    prof_leases.enter_context(profile_lease(Path(pm._data_path(p_name))))
                except (BlockingIOError, PermissionError) as exc:
                    raise CoreError(
                        f"Profile {p_name!r} is busy in another process; stop all operations before pruning"
                    ) from exc

            protected_cores = {
                (p.engine, p.core_version) for p in pm.profiles.values() if p.core_version
            }
            # Protect any staged Camoufox core referenced by EXECUTABLE_PATH override.
            raw_override = _camoufox_override_raw()
            if raw_override and raw_override.strip():
                ref = _staged_core_for_executable(raw_override.strip(), stage_resolved)
                if ref is not None:
                    protected_cores.add(ref)

            unbound_chrome = [
                p for p in pm.profiles.values() if p.engine == "chrome" and not p.core_version
            ]
            unbound_camoufox = [
                p for p in pm.profiles.values() if p.engine == "camoufox" and not p.core_version
            ]
            stack_blocked = (
                _stack() != PAIRED_STACK if (unbound_chrome or unbound_camoufox) else False
            )
            if unbound_chrome:
                from chrome_engine.release import default_version, infer_unbound_chrome_version

                from ...core.config import StorageVolumeUnmountedError, require_data_dir_mounted

                try:
                    require_data_dir_mounted(Path(pm._data_path(unbound_chrome[0].name)).parent)
                except StorageVolumeUnmountedError as exc:
                    raise CoreError(str(exc)) from exc
                default_ver = default_version()
                for p in unbound_chrome:
                    try:
                        eff_ver = infer_unbound_chrome_version(
                            Path(pm._data_path(p.name)), default=default_ver
                        )
                    except ValueError as exc:
                        raise CoreError(
                            f"Cannot determine effective core for unbound profile {p.name!r}: {exc}; inspect before pruning"
                        ) from exc
                    rel = RELEASES.get(eff_ver)
                    if rel and _retain_other_host_stage("chrome", rel, stage_resolved / "chrome"):
                        protected_cores.add(("chrome", eff_ver))
                    elif eff_ver != default_ver:
                        if stack_blocked:
                            if fetch.installed_executable(eff_ver) is None:
                                protected_cores.add(("chrome", eff_ver))
                            continue
                        exe = resolve_legacy_unbound_chrome_executable(eff_ver)
                        if exe is not None and exe.resolve().is_relative_to(stage_resolved):
                            protected_cores.add(("chrome", eff_ver))

            if unbound_camoufox:
                from ...core.config import StorageVolumeUnmountedError, require_data_dir_mounted

                try:
                    require_data_dir_mounted(Path(pm._data_path(unbound_camoufox[0].name)).parent)
                except StorageVolumeUnmountedError as exc:
                    raise CoreError(str(exc)) from exc
                for p in unbound_camoufox:
                    try:
                        eff_ver = inspect_camoufox_profile_version(
                            Path(pm._data_path(p.name)), allow_transient_lockfiles=True
                        )
                    except ValueError as exc:
                        raise CoreError(
                            f"Cannot determine effective core for unbound profile {p.name!r}: {exc}; inspect before pruning"
                        ) from exc
                    candidate = eff_ver or CAMOUFOX_VERSION
                    if ("camoufox", candidate) in protected_cores:
                        continue
                    if stack_blocked or _retain_other_host_stage(
                        "camoufox", CAMOUFOX_RELEASES[candidate], stage_resolved / "camoufox"
                    ):
                        protected_cores.add(("camoufox", candidate))
                        continue
                    exe, _ = resolve_camoufox_executable(version=eff_ver)
                    if exe is not None:
                        ref = _staged_core_for_executable(str(exe), stage_resolved)
                        if ref is not None:
                            protected_cores.add(ref)

            to_delete_backups: list[Path] = []
            if bkp_resolved.is_dir():
                legacy_camoufox = find_legacy_camoufox_snapshots(bkp_resolved)
                if legacy_camoufox:
                    names = ", ".join(p.name for p in legacy_camoufox)
                    raise CoreError(
                        f"Legacy pre-0.5.12 Camoufox snapshots detected ({names}); "
                        "move these folders and verified copies of their referenced runtimes "
                        "outside backup_home and staging_home before pruning (never backfill archive_sha256)"
                    )

                grouped: dict[
                    tuple, list[tuple[str, int, str, Path, tuple[str, str] | None, str | None]]
                ] = {}
                for entry in sorted(bkp_resolved.iterdir()):
                    if not entry.name.startswith("core-"):
                        continue
                    if entry.is_symlink() or not entry.is_dir():
                        raise CoreError("Backup directory contains an invalid core snapshot entry")
                    zips = [z for z in entry.glob("*.zip") if z.is_file() and not z.is_symlink()]
                    manifest = entry / "recovery.json"
                    group_key: tuple | None = None
                    created_at = ""
                    prev_core_pair: tuple[str, str] | None = None
                    prev_exe_str: str | None = None
                    valid = False
                    if len(zips) == 1 and manifest.is_file() and not manifest.is_symlink():
                        try:
                            meta = json.loads(manifest.read_text(encoding="utf-8"))
                            if isinstance(meta, dict):
                                created_at = str(meta.get("created_at") or "")
                                eng = meta.get("engine")
                                prev_ver = meta.get("previous_core")
                                raw_prev_exe = meta.get("previous_executable")
                                if eng == "camoufox":
                                    req_strs = (
                                        "store_path",
                                        "source_dir",
                                        "profile_instance_id",
                                        "profile_name",
                                        "data_sha256",
                                        "previous_core",
                                        "target_core",
                                        "archive_name",
                                        "archive_sha256",
                                    )
                                    has_req = all(
                                        isinstance(meta.get(k), str) and bool(meta.get(k))
                                        for k in req_strs
                                    )
                                    opt_ok = (
                                        "previous_binding" in meta
                                        and (
                                            meta["previous_binding"] is None
                                            or isinstance(meta["previous_binding"], str)
                                        )
                                        and "previous_executable" in meta
                                        and (raw_prev_exe is None or isinstance(raw_prev_exe, str))
                                    )
                                    if (
                                        has_req
                                        and opt_ok
                                        and _validate_archive_in_snapshot(entry, meta) is not None
                                    ):
                                        with zipfile.ZipFile(zips[0]) as zf:
                                            pdata = json.loads(
                                                zf.read("profile.json").decode("utf-8")
                                            )
                                        if (
                                            isinstance(pdata, dict)
                                            and pdata.get("name") == meta["profile_name"]
                                        ):
                                            prev_core_pair = (eng, prev_ver)
                                            prev_exe_str = raw_prev_exe
                                            group_key = (
                                                "camoufox-exact",
                                                meta["store_path"],
                                                eng,
                                                meta["profile_instance_id"],
                                                meta["profile_name"],
                                                meta["source_dir"],
                                                meta["archive_sha256"],
                                                meta["data_sha256"],
                                                meta["previous_core"],
                                                meta["target_core"],
                                                meta["previous_binding"],
                                                meta["previous_executable"],
                                            )
                                            valid = True
                                elif (
                                    isinstance(eng, str) and isinstance(prev_ver, str) and prev_ver
                                ):
                                    # Chrome snapshot: keep name-based grouping; verify archive hash if present.
                                    archive_ok = True
                                    if "archive_name" in meta or "archive_sha256" in meta:
                                        archive_ok = (
                                            _validate_archive_in_snapshot(entry, meta) is not None
                                        )
                                    if archive_ok:
                                        with zipfile.ZipFile(zips[0]) as zf:
                                            if zf.testzip() is not None:
                                                raise CoreError(
                                                    "Backup payload verification failed"
                                                )
                                            pdata = json.loads(
                                                zf.read("profile.json").decode("utf-8")
                                            )
                                        prof_name = (
                                            pdata.get("name") if isinstance(pdata, dict) else None
                                        )
                                        if isinstance(prof_name, str) and prof_name:
                                            prev_core_pair = (eng, prev_ver)
                                            prev_exe_str = (
                                                raw_prev_exe
                                                if isinstance(raw_prev_exe, str)
                                                else None
                                            )
                                            group_key = ("chrome-name", prof_name)
                                            valid = True
                        except (
                            OSError,
                            ValueError,
                            KeyError,
                            TypeError,
                            AttributeError,
                            zipfile.BadZipFile,
                        ):
                            valid = False
                    if not valid or group_key is None or prev_core_pair is None:
                        raise CoreError(
                            "Backup directory contains an unreadable snapshot; inspect before pruning"
                        )
                    grouped.setdefault(group_key, []).append(
                        (
                            created_at,
                            entry.stat().st_mtime_ns,
                            entry.name,
                            entry,
                            prev_core_pair,
                            prev_exe_str,
                        )
                    )
                for items in grouped.values():
                    items.sort(key=lambda t: (t[0], t[1], t[2]))
                    survivor = items[-1]
                    if survivor[4] is not None:
                        protected_cores.add(survivor[4])
                    exe_ref = _staged_core_for_executable(survivor[5], stage_resolved)
                    if exe_ref is not None:
                        protected_cores.add(exe_ref)
                    to_delete_backups.extend(item[3] for item in items[:-1])
            to_delete_parts: list[Path] = []
            to_delete_cores: list[tuple[str, Path]] = []
            if stage_resolved.is_dir():
                for engine in ("camoufox", "chrome"):
                    edir = stage_resolved / engine
                    if edir.is_symlink():
                        raise CoreError("Staging directory contains symbolic links")
                    if not edir.is_dir():
                        continue
                    for child in sorted(edir.iterdir()):
                        if child.is_symlink():
                            raise CoreError("Staging directory contains symbolic links")
                        if child.is_file() and child.name.endswith(".part"):
                            to_delete_parts.append(child)
                        elif child.is_dir() and (engine, child.name) not in protected_cores:
                            to_delete_cores.append((engine, child))
            removed_backups = 0
            removed_cores: list[str] = []
            freed_bytes = 0
            for folder in to_delete_backups:
                freed_bytes += _tree_size(folder)
                shutil.rmtree(folder)
                removed_backups += 1
            for part in to_delete_parts:
                freed_bytes += part.stat().st_size
                part.unlink(missing_ok=True)
            for engine, child in to_delete_cores:
                freed_bytes += _tree_size(child)
                shutil.rmtree(child)
                for lock_name in (f"{child.name}.lock", f".{child.name}.lock"):
                    lock_file = child.parent / lock_name
                    if lock_file.is_file() and not lock_file.is_symlink():
                        lock_file.unlink(missing_ok=True)
                removed_cores.append(f"{engine}:{child.name}")
            return {
                "pruned": True,
                "removed_cores": removed_cores,
                "removed_backups": removed_backups,
                "freed_bytes": freed_bytes,
            }
    finally:
        _STAGE_LOCK.release()
