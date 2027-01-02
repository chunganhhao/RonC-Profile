"""On-demand, SHA-256-pinned binary allowlist and safe extractor for tunnel engines.

Downloads never happen implicitly; callers must pass confirm_download=True.
Only approved upstream release archives with exact SHA-256 pins are accepted.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import re
import stat
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ...core import config as app_config
from ...core.env import env_get
from .errors import TunnelError

MAX_ARCHIVE_BYTES = 64 * 1024 * 1024  # 64 MiB
MAX_BINARY_BYTES = 64 * 1024 * 1024  # 64 MiB
MAX_TAR_MEMBERS = 256
_DOWNLOAD_TIMEOUT = 60
_CHUNK_SIZE = 256 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_INSTALL_LOCKS: dict[str, threading.Lock] = {}
_INSTALL_LOCKS_GUARD = threading.Lock()


@dataclass(frozen=True)
class BinaryAsset:
    url: str
    sha256: str
    binary: str
    binary_sha256: str = ""


@dataclass(frozen=True)
class BinaryRelease:
    tool: str
    version: str
    license: str
    repo: str
    archive_format: str  # "zip" | "tar.gz"
    assets: dict[str, BinaryAsset]


TUNNEL_BINARIES: dict[str, BinaryRelease] = {
    "usque": BinaryRelease(
        tool="usque",
        version="5.0.0",
        license="MIT",
        repo="https://github.com/Diniboy1123/usque",
        archive_format="zip",
        assets={
            "darwin-arm64": BinaryAsset(
                "https://github.com/Diniboy1123/usque/releases/download/v5.0.0/usque_5.0.0_darwin_arm64.zip",
                "839cf55b34e16ea3b5746c5a097b569f3f89302681cd1cf293e42d5928ec6fa0",
                "usque",
                "614e658906894d6ccbc75d6bf96d771472b9607030d0e216307d4942db71b429",
            ),
            "darwin-amd64": BinaryAsset(
                "https://github.com/Diniboy1123/usque/releases/download/v5.0.0/usque_5.0.0_darwin_amd64.zip",
                "c8e9e9aafdda82d3c38a1a18032dc59d47fcd520e280e88bd9aa599e34a495a9",
                "usque",
                "0c4f54c8d941b2a161ec29bb2c75e75de125e685bb901cf22c471b514ccbaac2",
            ),
            "linux-amd64": BinaryAsset(
                "https://github.com/Diniboy1123/usque/releases/download/v5.0.0/usque_5.0.0_linux_amd64.zip",
                "5a59df1db181e4bb3b8f362534c033d5a547477656c231b6bea906b01ce7be72",
                "usque",
                "685eaae54fb08cbc4f4723032801b00ab519ab7216deaa28d9adf403c27f7084",
            ),
            "linux-arm64": BinaryAsset(
                "https://github.com/Diniboy1123/usque/releases/download/v5.0.0/usque_5.0.0_linux_arm64.zip",
                "8139041c0eaf372c2dd5408c3be0bfee56b736d50aba4d03ef1856b135783531",
                "usque",
                "4687a8aa4a1a7f897ffffffef8133ee34532b5713c9263601601678f8f320b4a",
            ),
            "windows-amd64": BinaryAsset(
                "https://github.com/Diniboy1123/usque/releases/download/v5.0.0/usque_5.0.0_windows_amd64.zip",
                "0d0f9d9083386a3e73922839d9ade8bcdd1347d12534a5b944e1850865484dd3",
                "usque.exe",
                "e4e2dad55da5527b40a726d7baa22684ceb389f25ad25a1987052b04703e59ff",
            ),
            "windows-arm64": BinaryAsset(
                "https://github.com/Diniboy1123/usque/releases/download/v5.0.0/usque_5.0.0_windows_arm64.zip",
                "8c20edf97429bc94991bacb95f8569d3869a3b840078b7d1bcce5b6a2ba924f7",
                "usque.exe",
                "3dbd90d63614bf01543bba4d656b9d81b01a8f836cdcaafd310f9863053b60f7",
            ),
        },
    ),
    "wireproxy": BinaryRelease(
        tool="wireproxy",
        version="1.1.3",
        license="ISC",
        repo="https://github.com/windtf/wireproxy",
        archive_format="tar.gz",
        assets={
            "darwin-arm64": BinaryAsset(
                "https://github.com/windtf/wireproxy/releases/download/v1.1.3/wireproxy_darwin_arm64.tar.gz",
                "28d34342c48c309b628d9c06ab4efc05b82fba49821f360605c02139c02547a5",
                "wireproxy",
                "37889c2f0ea4a9f2f59fc1bfefc372b24ffc4e56e2e34a0188aabe3a4e8c1ec3",
            ),
            "darwin-amd64": BinaryAsset(
                "https://github.com/windtf/wireproxy/releases/download/v1.1.3/wireproxy_darwin_amd64.tar.gz",
                "5d89742a0f381d9508d3ad828a0d300dceee24fa49015427eaff42a23f7a50bd",
                "wireproxy",
                "1e76b051e47fa34d40904712484ae94b82d9a9ee01afe0a5ceb8f7eac555c7b4",
            ),
            "linux-amd64": BinaryAsset(
                "https://github.com/windtf/wireproxy/releases/download/v1.1.3/wireproxy_linux_amd64.tar.gz",
                "e88c1d090740373fc606c1bafd81d9a5eadc642cce5667616e20e9d7a444f51c",
                "wireproxy",
                "70ae5e52223dac7974af8d98a321f14a0e1689d2b14655ebc8dadfa1ec69466d",
            ),
            "linux-arm64": BinaryAsset(
                "https://github.com/windtf/wireproxy/releases/download/v1.1.3/wireproxy_linux_arm64.tar.gz",
                "370e00bd2167960d1ecd1c3c1439715bbaa94a0a110a2040468670c9af6021b6",
                "wireproxy",
                "5852e32671afb8918c39c59330b85f833c187ed41b6b1f683c90b6bfd320f3fa",
            ),
            "windows-amd64": BinaryAsset(
                "https://github.com/windtf/wireproxy/releases/download/v1.1.3/wireproxy_windows_amd64.tar.gz",
                "bce041ea9fe0f8a3351301dcbe29cdf6a523bb25cf9c62f17ebb5699a8051d0f",
                "wireproxy.exe",
                "b176b561fd8bf15d828fcab484cfd5b4fb941cb9f61807901ca64b955af27e1f",
            ),
            # Windows ARM64 runs the x64 binary cleanly under emulation (same pinned SHA-256).
            "windows-arm64": BinaryAsset(
                "https://github.com/windtf/wireproxy/releases/download/v1.1.3/wireproxy_windows_amd64.tar.gz",
                "bce041ea9fe0f8a3351301dcbe29cdf6a523bb25cf9c62f17ebb5699a8051d0f",
                "wireproxy.exe",
                "b176b561fd8bf15d828fcab484cfd5b4fb941cb9f61807901ca64b955af27e1f",
            ),
        },
    ),
}


def _tool_lock(tool: str) -> threading.Lock:
    with _INSTALL_LOCKS_GUARD:
        lock = _INSTALL_LOCKS.get(tool)
        if lock is None:
            lock = _INSTALL_LOCKS[tool] = threading.Lock()
        return lock


def tunnel_home() -> Path:
    """Return the resolved absolute root directory for tunnel binaries, configs, and runtime files."""
    env_override = env_get("TUNNEL_HOME", "").strip()
    if env_override:
        return Path(env_override).resolve()
    cfg_override = getattr(app_config, "TUNNEL_HOME", "").strip()
    if cfg_override:
        return Path(cfg_override).resolve()
    return Path(app_config.DATA_DIR).resolve().parent / "tunnels_data"


def host_binary_platform() -> str:
    """Return the pinned asset platform key for the current OS and CPU architecture."""
    machine = platform.machine().strip().lower()
    if machine in ("arm64", "aarch64"):
        arch = "arm64"
    elif machine in ("x86_64", "amd64", "x64"):
        arch = "amd64"
    else:
        raise TunnelError(
            f"Unsupported CPU architecture for tunnel binaries: {machine or 'unknown'}"
        )

    if sys.platform == "darwin":
        os_key = "darwin"
    elif sys.platform.startswith("linux"):
        os_key = "linux"
    elif sys.platform == "win32":
        os_key = "windows"
    else:
        raise TunnelError(f"Unsupported OS for tunnel binaries: {sys.platform}")
    return f"{os_key}-{arch}"


def _require_release(tool: str) -> BinaryRelease:
    release = TUNNEL_BINARIES.get(tool)
    if release is None:
        raise TunnelError(f"Unknown tunnel binary: {tool!r}")
    return release


def _require_asset(tool: str, plat: str | None = None) -> tuple[BinaryRelease, str, BinaryAsset]:
    release = _require_release(tool)
    platform_key = plat or host_binary_platform()
    asset = release.assets.get(platform_key)
    if asset is None:
        raise TunnelError(f"No pinned {tool} binary available for platform '{platform_key}'")
    return release, platform_key, asset


def binary_path(tool: str, home: Path | None = None, *, plat: str | None = None) -> Path:
    release, _, asset = _require_asset(tool, plat)
    root = (home if home is not None else tunnel_home()).resolve()
    return root / "bin" / release.tool / release.version / asset.binary


def allow_unmanaged_binaries() -> bool:
    """Return True only when the user explicitly opts into unverified pre-staged tunnel binaries."""
    return env_get("ALLOW_UNMANAGED_TUNNEL_BINARIES", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _file_sha256(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    digest = hashlib.sha256()
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise TunnelError("Tunnel binary is not a regular file")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            while chunk := stream.read(_CHUNK_SIZE):
                digest.update(chunk)
    finally:
        if fd >= 0:
            os.close(fd)
    return digest.hexdigest()


def _receipt_path(exe_path: Path) -> Path:
    return exe_path.parent / ".archive.sha256"


def _has_verified_receipt(exe_path: Path, asset: BinaryAsset) -> bool:
    receipt = _receipt_path(exe_path)
    try:
        st = os.lstat(receipt)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    try:
        raw = receipt.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return False
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except ValueError:
            return False
        return (
            isinstance(data, dict)
            and str(data.get("archive_sha256") or "").lower() == asset.sha256.lower()
            and str(data.get("binary_sha256") or "").lower() == asset.binary_sha256.lower()
        )
    # Legacy plain-text archive receipt is accepted only when paired with a matching binary hash.
    return raw.lower() == asset.sha256.lower()


def _is_regular_executable(exe_path: Path) -> tuple[bool, str | None]:
    try:
        st = os.lstat(exe_path)
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        return False, f"Could not inspect tunnel binary: {exc}"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False, "Tunnel binary is not a regular file"
    if os.name != "nt" and not os.access(exe_path, os.X_OK):
        return False, "Tunnel binary is not executable"
    return True, None


def _is_verified_executable(exe_path: Path, asset: BinaryAsset) -> tuple[bool, str | None]:
    ok_file, file_err = _is_regular_executable(exe_path)
    if not ok_file:
        return False, file_err
    expected_bin = asset.binary_sha256.lower()
    if not _SHA256_RE.fullmatch(expected_bin):
        return False, "Missing pinned executable SHA-256"
    if not _has_verified_receipt(exe_path, asset):
        return False, "Missing or invalid installation receipt"
    try:
        actual_bin = _file_sha256(exe_path).lower()
    except (OSError, TunnelError):
        return False, "Failed to verify executable SHA-256"
    if actual_bin != expected_bin:
        return False, "Executable SHA-256 verification failed"
    return True, None


def binary_status(tool: str, home: Path | None = None) -> dict:
    release = _require_release(tool)
    try:
        platform_key = host_binary_platform()
        asset = release.assets.get(platform_key)
    except TunnelError:
        platform_key = f"{sys.platform}-{platform.machine().lower() or 'unknown'}"
        asset = None
    if asset is None:
        return {
            "tool": release.tool,
            "version": release.version,
            "license": release.license,
            "repo": release.repo,
            "platform": platform_key,
            "supported": False,
            "installed": False,
            "verified_receipt": False,
            "unmanaged": False,
            "verification_error": None,
            "path": None,
            "expected_sha256": None,
            "expected_binary_sha256": None,
            "archive_url": None,
        }
    root = (home if home is not None else tunnel_home()).resolve()
    exe_path = root / "bin" / release.tool / release.version / asset.binary
    verified, verify_err = _is_verified_executable(exe_path, asset)
    unmanaged = False
    installed = verified
    if not verified and verify_err is not None and allow_unmanaged_binaries():
        ok_unmanaged, _ = _is_regular_executable(exe_path)
        if ok_unmanaged:
            installed = True
            unmanaged = True
    return {
        "tool": release.tool,
        "version": release.version,
        "license": release.license,
        "repo": release.repo,
        "platform": platform_key,
        "supported": True,
        "installed": installed,
        "verified_receipt": verified,
        "unmanaged": unmanaged,
        "verification_error": verify_err,
        "path": str(exe_path) if installed else None,
        "expected_sha256": asset.sha256,
        "expected_binary_sha256": asset.binary_sha256,
        "archive_url": asset.url,
    }


def _validate_archive_member_name(name: str) -> PurePosixPath:
    if not name or "\x00" in name or "\\" in name:
        raise TunnelError(f"Unsafe archive member name: {name!r}")
    if len(name) >= 2 and name[1] == ":" and name[0].isalpha():
        raise TunnelError(f"Archive member uses a Windows drive prefix: {name!r}")
    posix = PurePosixPath(name)
    if posix.is_absolute() or ".." in posix.parts:
        raise TunnelError(f"Archive member escapes destination: {name!r}")
    return posix


def _download_to_file(url: str, dest: Path) -> str:
    if not url.startswith("https://github.com/"):
        raise TunnelError(f"Refusing non-allowlisted download URL: {url}")
    digest = hashlib.sha256()
    total = 0
    req = urllib.request.Request(url, headers={"User-Agent": "RonC-Profile/tunnels"})
    with urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT) as resp, dest.open("wb") as out:
        while chunk := resp.read(_CHUNK_SIZE):
            total += len(chunk)
            if total > MAX_ARCHIVE_BYTES:
                raise TunnelError("Downloaded archive exceeds maximum allowed size")
            digest.update(chunk)
            out.write(chunk)
    return digest.hexdigest()


def _copy_stream_bounded(src, dest: Path) -> None:
    total = 0
    with dest.open("wb") as out:
        while chunk := src.read(_CHUNK_SIZE):
            total += len(chunk)
            if total > MAX_BINARY_BYTES:
                raise TunnelError("Extracted tunnel binary exceeds maximum allowed size")
            out.write(chunk)


def _extract_zip_binary(archive_path: Path, expected_name: str, dest_path: Path) -> None:
    with zipfile.ZipFile(archive_path, "r") as zf:
        matches: list[zipfile.ZipInfo] = []
        for info in zf.infolist():
            posix = _validate_archive_member_name(info.filename)
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == stat.S_IFLNK:
                raise TunnelError(f"Refusing symlink inside archive: {info.filename!r}")
            if info.is_dir():
                continue
            if posix.name == expected_name and len(posix.parts) <= 2:
                matches.append(info)
        if len(matches) != 1:
            raise TunnelError(
                f"Expected exactly 1 '{expected_name}' binary in archive, found {len(matches)}"
            )
        target = matches[0]
        if target.file_size > MAX_BINARY_BYTES:
            raise TunnelError("Tunnel binary exceeds maximum allowed size")
        with zf.open(target, "r") as src:
            _copy_stream_bounded(src, dest_path)


def _extract_targz_binary(archive_path: Path, expected_name: str, dest_path: Path) -> None:
    with tarfile.open(archive_path, "r:gz") as tf:
        matches: list[tarfile.TarInfo] = []
        member_count = 0
        for member in tf:
            member_count += 1
            if member_count > MAX_TAR_MEMBERS:
                raise TunnelError("Archive contains too many entries")
            posix = _validate_archive_member_name(member.name)
            if (
                member.issym()
                or member.islnk()
                or member.isdev()
                or member.ischr()
                or member.isblk()
                or member.isfifo()
            ):
                raise TunnelError(f"Refusing non-regular member inside archive: {member.name!r}")
            if member.isdir():
                continue
            if not member.isfile():
                raise TunnelError(f"Refusing unsupported member inside archive: {member.name!r}")
            if posix.name == expected_name and len(posix.parts) <= 2:
                matches.append(member)
        if len(matches) != 1:
            raise TunnelError(
                f"Expected exactly 1 '{expected_name}' binary in archive, found {len(matches)}"
            )
        target = matches[0]
        if target.size > MAX_BINARY_BYTES:
            raise TunnelError("Tunnel binary exceeds maximum allowed size")
        src = tf.extractfile(target)
        if src is None:
            raise TunnelError(f"Failed to read '{expected_name}' from archive")
        with src:
            _copy_stream_bounded(src, dest_path)


def install_binary(
    tool: str,
    *,
    confirm_download: bool = False,
    home: Path | None = None,
    downloader: Callable[[str, Path], str] | None = None,
) -> dict:
    """Explicitly download, SHA-256-verify, and install a pinned tunnel binary."""
    if confirm_download is not True:
        raise TunnelError("confirm_download=True is required to download a tunnel binary")
    release, _, asset = _require_asset(tool)
    root = (home if home is not None else tunnel_home()).resolve()
    exe_path = root / "bin" / release.tool / release.version / asset.binary
    lock = _tool_lock(release.tool)
    with lock:
        verified, _ = _is_verified_executable(exe_path, asset)
        if verified:
            return binary_status(release.tool, home=root)
        temp_paths: list[Path] = []
        try:
            exe_path.parent.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                with contextlib.suppress(OSError):
                    os.chmod(root, 0o700)
                    os.chmod(exe_path.parent, 0o700)

            fd_arch, raw_arch = tempfile.mkstemp(
                dir=exe_path.parent, prefix=f".{tool}_", suffix=".dl"
            )
            archive_path = Path(raw_arch)
            temp_paths.append(archive_path)
            os.close(fd_arch)

            fd_bin, raw_bin = tempfile.mkstemp(
                dir=exe_path.parent, prefix=f".{tool}_", suffix=".tmp"
            )
            tmp_bin = Path(raw_bin)
            temp_paths.append(tmp_bin)
            os.close(fd_bin)

            fd_rcp, raw_rcp = tempfile.mkstemp(dir=exe_path.parent, prefix=".rcp_", suffix=".tmp")
            tmp_rcp = Path(raw_rcp)
            temp_paths.append(tmp_rcp)
            os.close(fd_rcp)

            fetch_fn = downloader or _download_to_file
            actual_sha = fetch_fn(asset.url, archive_path)
            if actual_sha.lower() != asset.sha256.lower():
                raise TunnelError(
                    f"SHA-256 mismatch for {tool} {release.version}: "
                    f"expected {asset.sha256}, got {actual_sha}"
                )
            if release.archive_format == "zip":
                _extract_zip_binary(archive_path, asset.binary, tmp_bin)
            elif release.archive_format == "tar.gz":
                _extract_targz_binary(archive_path, asset.binary, tmp_bin)
            else:
                raise TunnelError(f"Unsupported archive format: {release.archive_format}")
            expected_bin_sha = asset.binary_sha256.lower()
            actual_bin_sha = _file_sha256(tmp_bin).lower()
            if not _SHA256_RE.fullmatch(expected_bin_sha) or actual_bin_sha != expected_bin_sha:
                raise TunnelError(
                    f"Extracted binary SHA-256 mismatch for {tool} {release.version}: "
                    f"expected {expected_bin_sha}, got {actual_bin_sha}"
                )
            if os.name != "nt":
                os.chmod(tmp_bin, 0o755)
            os.replace(tmp_bin, exe_path)
            receipt_payload = json.dumps(
                {
                    "archive_sha256": asset.sha256.lower(),
                    "binary_sha256": actual_bin_sha,
                },
                sort_keys=True,
            )
            tmp_rcp.write_text(f"{receipt_payload}\n", encoding="utf-8")
            if os.name != "nt":
                os.chmod(tmp_rcp, 0o600)
            os.replace(tmp_rcp, _receipt_path(exe_path))
        except TunnelError:
            raise
        except (urllib.error.URLError, OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
            raise TunnelError(f"Failed to install {tool} {release.version}: {exc}") from exc
        finally:
            for leftover in temp_paths:
                with contextlib.suppress(OSError):
                    if leftover.exists():
                        leftover.unlink()
    return binary_status(release.tool, home=root)
