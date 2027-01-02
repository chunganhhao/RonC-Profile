"""Download, verify and unpack a pinned fingerprint-chromium build.

Layout under the engine home (see `engine_home`):

    <home>/<version>/            the unpacked browser
    <home>/<version>/.installed  JSON marker written last; no marker, no install

An install is built in a temporary sibling directory and renamed into place,
so an interrupted download or extraction never leaves a half-usable browser.
"""

from __future__ import annotations

import contextlib
import errno
import fnmatch
import hashlib
import http.client
import io
import json
import os
import select
import selectors
import shutil
import socket
import ssl
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

from .release import Asset, Release, default_version, get_release, host_platform

MARKER = ".installed"
_CHUNK = 1 << 20
_EXECUTABLE_NAMES = ("chrome.exe", "chrome", "Chromium")

Progress = Callable[[int, int], None]


class FetchError(RuntimeError):
    pass


class InstallCancelled(FetchError):
    """Raised when an in-progress download or install is cancelled."""


_ORIG_URLOPEN = urllib.request.urlopen


def _raise_if_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InstallCancelled("Chrome engine install cancelled")


def _sleep_cancellable(seconds: float, cancel_event: threading.Event | None) -> None:
    if cancel_event is None:
        time.sleep(seconds)
        return
    if cancel_event.wait(seconds):
        raise InstallCancelled("Chrome engine install cancelled")


def _copy_stream(src, dst, cancel_event: threading.Event | None = None) -> None:
    while True:
        _raise_if_cancelled(cancel_event)
        chunk = src.read(_CHUNK)
        if not chunk:
            return
        _raise_if_cancelled(cancel_event)
        dst.write(chunk)


class _DownloadCancelTracker:
    """Abort active HTTP sockets/responses promptly when `cancel_event` fires."""

    def __init__(self, cancel_event: threading.Event) -> None:
        self._cancel_event = cancel_event
        self._lock = threading.Lock()
        self._socks: list[socket.socket] = []
        self._resps: list[object] = []
        self._closed = False
        self._done = threading.Event()
        self._watcher: threading.Thread | None = None

    def register_sock(self, sock: socket.socket | None) -> None:
        if sock is None:
            return
        with self._lock:
            if self._closed or self._cancel_event.is_set():
                self._abort_sock(sock)
                raise InstallCancelled("Chrome engine install cancelled")
            self._socks.append(sock)

    def unregister_sock(self, sock: socket.socket) -> None:
        with self._lock, contextlib.suppress(ValueError):
            self._socks.remove(sock)

    def register_response(self, resp: object) -> None:
        with self._lock:
            if self._closed or self._cancel_event.is_set():
                with contextlib.suppress(OSError):
                    resp.close()  # type: ignore[attr-defined]
                raise InstallCancelled("Chrome engine install cancelled")
            self._resps.append(resp)

    @staticmethod
    def _abort_sock(sock: socket.socket) -> None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            sock.close()

    def abort_all(self) -> None:
        with self._lock:
            self._closed = True
            socks = list(self._socks)
            resps = list(self._resps)
            self._socks.clear()
            self._resps.clear()
        for sock in socks:
            self._abort_sock(sock)
        for resp in resps:
            with contextlib.suppress(OSError):
                resp.close()  # type: ignore[attr-defined]

    def __enter__(self) -> _DownloadCancelTracker:
        def _watch() -> None:
            while not self._done.is_set():
                if self._cancel_event.wait(0.02):
                    self.abort_all()
                    return

        self._watcher = threading.Thread(target=_watch, daemon=True)
        self._watcher.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._done.set()
        if self._watcher is not None:
            self._watcher.join(timeout=0.5)


class _CancellableSocketIO(io.RawIOBase):
    """Readable RawIOBase wrapper that polls `cancel_event` via short socket timeouts."""

    def __init__(self, owner: _CancellableSocket) -> None:
        self._owner = owner

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        timeout = self._owner._timeout
        deadline = None if timeout is None else time.monotonic() + timeout
        sock = self._owner._sock
        cancel_event = self._owner._cancel_event
        while True:
            _raise_if_cancelled(cancel_event)
            wait = 0.05 if deadline is None else min(0.05, deadline - time.monotonic())
            if wait <= 0:
                raise TimeoutError("timed out")
            sock.settimeout(wait)
            try:
                return sock.recv_into(b)
            except TimeoutError:
                _raise_if_cancelled(cancel_event)
                if deadline is not None and time.monotonic() >= deadline:
                    raise

    def close(self) -> None:
        if self.closed:
            return
        super().close()
        self._owner._decref_socketios()


class _CancellableSocket:
    """Socket wrapper for Windows Winsock where shutdown/close may not wake recv()."""

    def __init__(
        self,
        sock: socket.socket,
        cancel_event: threading.Event,
        timeout: float | None,
    ) -> None:
        self._sock = sock
        self._cancel_event = cancel_event
        self._timeout = timeout
        self._ref_lock = threading.Lock()
        self._io_refs = 0
        self._closed = False

    def _decref_socketios(self) -> None:
        should_close = False
        with self._ref_lock:
            if self._io_refs > 0:
                self._io_refs -= 1
            if self._closed and self._io_refs == 0:
                should_close = True
        if should_close:
            self._sock.close()

    def makefile(self, mode: str = "r", buffering: int | None = None, *args: Any, **kwargs: Any):
        if "r" in mode and "w" not in mode and "+" not in mode:
            with self._ref_lock:
                self._io_refs += 1
            raw = _CancellableSocketIO(self)
            try:
                if buffering == 0:
                    return raw
                bufsize = (
                    buffering
                    if isinstance(buffering, int) and buffering > 0
                    else io.DEFAULT_BUFFER_SIZE
                )
                return io.BufferedReader(raw, bufsize)
            except BaseException:
                raw.close()
                raise
        return self._sock.makefile(mode, buffering, *args, **kwargs)

    def recv(self, bufsize: int, flags: int = 0) -> bytes:
        deadline = None if self._timeout is None else time.monotonic() + self._timeout
        while True:
            _raise_if_cancelled(self._cancel_event)
            wait = 0.05 if deadline is None else min(0.05, deadline - time.monotonic())
            if wait <= 0:
                raise TimeoutError("timed out")
            self._sock.settimeout(wait)
            try:
                return self._sock.recv(bufsize, flags)
            except TimeoutError:
                _raise_if_cancelled(self._cancel_event)
                if deadline is not None and time.monotonic() >= deadline:
                    raise

    def recv_into(self, buffer: Any, nbytes: int = 0, flags: int = 0) -> int:
        deadline = None if self._timeout is None else time.monotonic() + self._timeout
        while True:
            _raise_if_cancelled(self._cancel_event)
            wait = 0.05 if deadline is None else min(0.05, deadline - time.monotonic())
            if wait <= 0:
                raise TimeoutError("timed out")
            self._sock.settimeout(wait)
            try:
                if nbytes == 0 and flags == 0:
                    return self._sock.recv_into(buffer)
                return self._sock.recv_into(buffer, nbytes, flags)
            except TimeoutError:
                _raise_if_cancelled(self._cancel_event)
                if deadline is not None and time.monotonic() >= deadline:
                    raise

    def sendall(self, data: Any, flags: int = 0) -> None:
        _raise_if_cancelled(self._cancel_event)
        self._sock.settimeout(self._timeout)
        self._sock.sendall(data, flags)

    def settimeout(self, timeout: float | None) -> None:
        self._timeout = timeout
        self._sock.settimeout(timeout)

    def gettimeout(self) -> float | None:
        return self._timeout

    def close(self) -> None:
        should_close = False
        with self._ref_lock:
            self._closed = True
            if self._io_refs == 0:
                should_close = True
        if should_close:
            self._sock.close()

    def shutdown(self, how: int) -> None:
        self._sock.shutdown(how)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


_CONNECT_IN_PROGRESS_ERRNOS = frozenset(
    err
    for err in (
        errno.EINPROGRESS,
        errno.EALREADY,
        errno.EWOULDBLOCK,
        errno.EAGAIN,
        getattr(errno, "WSAEWOULDBLOCK", None),
        getattr(errno, "WSAEINPROGRESS", None),
        getattr(errno, "WSAEALREADY", None),
    )
    if err is not None
)


def _resolve_host_cancellable(
    host: str,
    port: int | str | None,
    timeout: float | None,
    cancel_event: threading.Event,
) -> list[tuple[Any, ...]]:
    """Resolve `host`/`port` on a daemon thread so cancellation does not block on DNS."""
    _raise_if_cancelled(cancel_event)
    done = threading.Event()
    result: list[tuple[Any, ...]] = []
    error: list[BaseException] = []

    def _lookup() -> None:
        try:
            result.extend(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM))
        except BaseException as exc:
            error.append(exc)
        finally:
            done.set()

    threading.Thread(target=_lookup, daemon=True).start()
    deadline = None if timeout is None else time.monotonic() + timeout
    while not done.wait(0.02):
        _raise_if_cancelled(cancel_event)
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("timed out")
    _raise_if_cancelled(cancel_event)
    if error:
        raise error[0]
    return result


def _wait_connect_cancellable(
    sock: socket.socket,
    deadline: float | None,
    cancel_event: threading.Event,
) -> None:
    """Wait for a non-blocking TCP connect to finish while polling `cancel_event`."""
    if os.name == "nt":
        while True:
            _raise_if_cancelled(cancel_event)
            wait = 0.05 if deadline is None else min(0.05, deadline - time.monotonic())
            if wait <= 0:
                raise TimeoutError("timed out")
            _, writable, errored = select.select([], [sock], [sock], wait)
            if writable or errored:
                return
    with selectors.DefaultSelector() as sel:
        sel.register(sock, selectors.EVENT_WRITE)
        while True:
            _raise_if_cancelled(cancel_event)
            wait = 0.05 if deadline is None else min(0.05, deadline - time.monotonic())
            if wait <= 0:
                raise TimeoutError("timed out")
            if sel.select(timeout=wait):
                return


def _handshake_cancellable(sock: ssl.SSLSocket, cancel_event: threading.Event) -> None:
    timeout = sock.gettimeout()
    deadline = None if timeout is None else time.monotonic() + timeout
    sock.setblocking(False)
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(sock, selectors.EVENT_READ)
            while True:
                _raise_if_cancelled(cancel_event)
                try:
                    sock.do_handshake()
                    return
                except ssl.SSLWantReadError:
                    sel.modify(sock, selectors.EVENT_READ)
                except ssl.SSLWantWriteError:
                    sel.modify(sock, selectors.EVENT_WRITE)
                while True:
                    _raise_if_cancelled(cancel_event)
                    wait = 0.05 if deadline is None else min(0.05, deadline - time.monotonic())
                    if wait <= 0:
                        raise TimeoutError("TLS handshake timed out")
                    if sel.select(timeout=wait):
                        break
    finally:
        sock.settimeout(timeout)


def _create_connection_cancellable(
    address: tuple[str, int | str | None],
    timeout: float | None,
    source_address: tuple[str, int] | None,
    tracker: _DownloadCancelTracker,
    cancel_event: threading.Event,
) -> socket.socket:
    """Connect to `address` with cancellable DNS resolution and non-blocking TCP connect."""
    host, port = address
    effective_timeout = (
        socket.getdefaulttimeout() if timeout is socket._GLOBAL_DEFAULT_TIMEOUT else timeout
    )
    infos = _resolve_host_cancellable(host, port, effective_timeout, cancel_event)
    if not infos:
        raise OSError("getaddrinfo returns an empty list")
    last_err: OSError | None = None
    for af, socktype, proto, _canonname, sa in infos:
        _raise_if_cancelled(cancel_event)
        sock: socket.socket | None = None
        try:
            sock = socket.socket(af, socktype, proto)
            tracker.register_sock(sock)
            if source_address:
                sock.bind(source_address)
            sock.setblocking(False)
            err = sock.connect_ex(sa)
            if err in _CONNECT_IN_PROGRESS_ERRNOS:
                deadline = (
                    None if effective_timeout is None else time.monotonic() + effective_timeout
                )
                _wait_connect_cancellable(sock, deadline, cancel_event)
                _raise_if_cancelled(cancel_event)
                so_err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if so_err != 0:
                    raise OSError(so_err, os.strerror(so_err))
            elif err not in (0, errno.EISCONN):
                raise OSError(err, os.strerror(err))
            sock.settimeout(effective_timeout)
            return sock
        except InstallCancelled:
            if sock is not None:
                tracker.unregister_sock(sock)
                with contextlib.suppress(OSError):
                    sock.close()
            raise
        except (OSError, ValueError) as exc:
            if sock is not None:
                tracker.unregister_sock(sock)
                with contextlib.suppress(OSError):
                    sock.close()
            _raise_if_cancelled(cancel_event)
            last_err = exc if isinstance(exc, OSError) else OSError(str(exc))
    assert last_err is not None
    raise last_err


def engine_home() -> Path:
    """Where browser builds are kept. RONCPROFILE_CHROME_HOME overrides it."""
    from src.core.env import env_get

    override = env_get("CHROME_HOME")
    if override:
        return Path(override)
    if sys.platform.startswith("win"):
        base = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.getenv("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "foxprofile" / "chrome"


def installed_executable(version: str | None = None, home: Path | None = None) -> Path | None:
    """The browser executable of an installed version, or None."""
    return installed_release(get_release(version), home or engine_home())


def _require_mounted(home: Path) -> None:
    from src.core.config import require_data_dir_mounted

    require_data_dir_mounted(home)


def _pin_storage_root(home: Path):
    from src.core.config import PinnedStorageRoot

    return PinnedStorageRoot(home)


def _existing_ancestor(home: Path) -> tuple[Path, tuple[str, ...]]:
    missing: list[str] = []
    cur = home
    while not (cur.exists() or cur.is_symlink()) and cur.parent != cur:
        missing.append(cur.name)
        cur = cur.parent
    missing.reverse()
    return cur, tuple(missing)


def _verify_descendant_pin(ancestor_pin, home_pin, missing: tuple[str, ...]) -> None:
    from src.core.config import StorageVolumeUnmountedError

    ancestor_pin.verify()
    home_pin.verify()
    if (
        ancestor_pin.identity is not None
        and home_pin.identity is not None
        and (
            home_pin.identity.volume_uuid != ancestor_pin.identity.volume_uuid
            or home_pin.identity.fsid != ancestor_pin.identity.fsid
        )
    ):
        raise StorageVolumeUnmountedError(
            errno.ENODEV,
            f"External storage volume or data root '{home_pin.data_dir}' changed during "
            "initialization; aborting",
            str(home_pin.data_dir),
        )
    if ancestor_pin.fd is not None and home_pin.fd is not None:
        try:
            with ancestor_pin._subdir_fd(missing, create=False) as leaf_fd:
                st_leaf = os.fstat(leaf_fd)
            st_home = os.fstat(home_pin.fd)
        except OSError as exc:
            ancestor_pin.verify()
            raise StorageVolumeUnmountedError(
                errno.ENODEV,
                f"External storage volume or data root '{home_pin.data_dir}' changed during "
                f"initialization: {exc.strerror or exc}",
                str(home_pin.data_dir),
            ) from exc
        if (st_home.st_dev, st_home.st_ino) != (st_leaf.st_dev, st_leaf.st_ino):
            raise StorageVolumeUnmountedError(
                errno.ENODEV,
                f"External storage volume or data root '{home_pin.data_dir}' changed during "
                "initialization; aborting",
                str(home_pin.data_dir),
            )


def _is_unmounted_volumes_ancestor(home: Path, ancestor: Path, missing: tuple[str, ...]) -> bool:
    return (
        bool(missing)
        and len(home.parts) >= 2
        and home.parts[0] == "/"
        and home.parts[1].lower() == "volumes"
        and len(ancestor.parts) < 3
    )


@contextlib.contextmanager
def _open_pinned_home(home: Path):
    ancestor, missing = _existing_ancestor(home)
    if _is_unmounted_volumes_ancestor(home, ancestor, missing):
        _require_mounted(home)
    with _pin_storage_root(ancestor) as ancestor_pin:
        _require_mounted(home)
        ancestor_pin.verify()
        if not missing:
            yield ancestor_pin
            return
        ancestor_pin.ensure_subdir(missing)
        ancestor_pin.verify()
        with _pin_storage_root(home) as home_pin:
            _verify_descendant_pin(ancestor_pin, home_pin, missing)
            yield home_pin


def _stat_child_id(pinned, name: str) -> tuple[int, int] | None:
    pinned.verify()
    try:
        st = (
            os.lstat(name, dir_fd=pinned.fd)
            if pinned.fd is not None
            else os.lstat(pinned.data_dir / name)
        )
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino)


def _unlink_verified_child(
    pinned,
    name: str,
    expected_id: tuple[int, int] | None,
    *,
    suppress_unmounted: bool = True,
) -> None:
    def _do_unlink() -> None:
        pinned.verify()
        if pinned.fd is not None:
            st = os.lstat(name, dir_fd=pinned.fd)
        else:
            st = os.lstat(pinned.data_dir / name)
        if expected_id is not None and (st.st_dev, st.st_ino) != expected_id:
            return
        pinned.verify()
        if pinned.fd is not None:
            os.unlink(name, dir_fd=pinned.fd)
        else:
            os.unlink(pinned.data_dir / name)

    if suppress_unmounted:
        with contextlib.suppress(OSError):
            _do_unlink()
    else:
        with contextlib.suppress(FileNotFoundError, IsADirectoryError):
            _do_unlink()


def _remove_verified_dir_cleanup(pinned, name: str) -> None:
    with contextlib.suppress(OSError):
        pinned.verify()
        pinned.remove_child_tree(name, ignore_errors=True)


def _open_archive_pinned(pinned, name: str):
    pinned.verify()
    flags = (
        os.O_CREAT
        | os.O_TRUNC
        | os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = (
        os.open(name, flags, 0o600, dir_fd=pinned.fd)
        if pinned.fd is not None
        else os.open(pinned.data_dir / name, flags, 0o600)
    )
    try:
        st = os.fstat(fd)
        return os.fdopen(fd, "w+b"), (st.st_dev, st.st_ino)
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise


def _parse_marker_bytes(raw: bytes | None, release: Release) -> tuple[str, ...] | None:
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != release.version:
        return None
    if data.get("sha256") not in {asset.sha256 for asset in release.assets.values()}:
        return None
    relative = data.get("executable")
    if not isinstance(relative, str):
        return None
    try:
        return _safe_member_parts(relative)
    except FetchError:
        return None


def _installed_release_pinned(release: Release, pinned) -> Path | None:
    pinned.verify()
    try:
        if pinned.fd is not None:
            st = os.lstat(release.version, dir_fd=pinned.fd)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                return None
            raw = pinned.read_file_bytes((release.version,), MARKER)
        else:
            version_dir = pinned.data_dir / release.version
            if version_dir.is_symlink() or not version_dir.is_dir():
                return None
            marker = version_dir / MARKER
            if marker.is_symlink() or not marker.is_file():
                return None
            raw = marker.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        pinned.verify()
        return None
    parts = _parse_marker_bytes(raw, release)
    if not parts:
        return None
    try:
        if pinned.fd is not None:
            with pinned._subdir_fd((release.version, *parts[:-1]), create=False) as parent_fd:
                st_exe = os.stat(parts[-1], dir_fd=parent_fd)
            if not stat.S_ISREG(st_exe.st_mode):
                return None
            return (pinned.data_dir / release.version).joinpath(*parts)
        version_root = (pinned.data_dir / release.version).resolve()
        exe = version_root.joinpath(*parts).resolve()
        return exe if exe.is_relative_to(version_root) and exe.is_file() else None
    except FileNotFoundError:
        return None
    except OSError:
        pinned.verify()
        return None


def installed_release(release: Release, home: Path) -> Path | None:
    """Inspect an approved release without resolving or downloading another core."""
    from src.core.config import StorageVolumeUnmountedError

    try:
        _require_mounted(home)
    except StorageVolumeUnmountedError:
        return None
    marker = home / release.version / MARKER
    if marker.parent.is_symlink() or marker.is_symlink():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != release.version:
        return None
    if data.get("sha256") not in {asset.sha256 for asset in release.assets.values()}:
        return None
    relative = data.get("executable")
    if not isinstance(relative, str):
        return None
    exe = (marker.parent / relative).resolve()
    return exe if exe.is_relative_to(marker.parent.resolve()) and exe.is_file() else None


def install(
    version: str | None = None,
    home: Path | None = None,
    progress: Progress | None = None,
    host: str | None = None,
    *,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Install a pinned build if needed and return its executable.

    Safe across processes (RonC Profile prefetches while runners may launch): one
    process holds `<version>.lock` and installs; the others wait for it, then
    use its install instead of downloading the build again.
    """
    _raise_if_cancelled(cancel_event)
    release = get_release(version or default_version(host))
    asset = release.asset_for(host or host_platform())
    home = home or engine_home()
    existing = installed_release(release, home)
    if existing:
        return existing
    return install_release(release, asset, home, progress, cancel_event=cancel_event)


def install_release(
    release: Release,
    asset: Asset,
    home: Path,
    progress: Progress | None = None,
    prepare: Callable[[Path, Path], None] | None = None,
    *,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Stage a caller-approved, checksum-pinned release beside existing builds."""
    _raise_if_cancelled(cancel_event)
    with _open_pinned_home(home) as pinned:
        lock_name = f"{release.version}.lock"
        retry_attempts = 0
        while True:
            _raise_if_cancelled(cancel_event)
            state, owner, lock_id, lock_fd = _try_acquire_lock_pinned(pinned, lock_name)
            if state == "acquired":
                assert lock_id is not None and lock_fd is not None
                break
            pinned.verify()
            existing = _installed_release_pinned(release, pinned)
            if existing:
                return existing
            if state in ("live", "busy"):
                retry_attempts = 0
                if progress and state == "live" and owner is not None:
                    part_name = f"{release.version}.{asset.kind}.{owner}.part"
                    with contextlib.suppress(OSError):
                        st = (
                            os.lstat(part_name, dir_fd=pinned.fd)
                            if pinned.fd is not None
                            else os.lstat(pinned.data_dir / part_name)
                        )
                        progress(min(st.st_size, asset.size), asset.size)
                _sleep_cancellable(
                    min(0.05, _POLL_SECONDS) if state == "busy" else _POLL_SECONDS, cancel_event
                )
            else:
                retry_attempts += 1
                if retry_attempts >= _MAX_LOCK_TAKEOVER_ATTEMPTS:
                    raise FetchError(f"Unable to acquire install lock '{lock_name}'")
                if retry_attempts > 1:
                    _sleep_cancellable(0.05, cancel_event)
            pinned.verify()
            existing = _installed_release_pinned(release, pinned)
            if existing:
                return existing
        try:
            _raise_if_cancelled(cancel_event)
            pinned.verify()
            existing = _installed_release_pinned(release, pinned)
            if existing:
                return existing
            _remove_leftovers_pinned(pinned, release.version)
            archive_name = f"{release.version}.{asset.kind}.{os.getpid()}.part"
            archive = home / archive_name
            out_file, archive_id = _open_archive_pinned(pinned, archive_name)
            try:
                _raise_if_cancelled(cancel_event)
                pinned.verify()
                if download is _ORIG_DOWNLOAD:
                    download(
                        asset,
                        archive,
                        progress,
                        _out_file=out_file,
                        _pinned=pinned,
                        cancel_event=cancel_event,
                    )
                    _raise_if_cancelled(cancel_event)
                    pinned.verify()
                    out_file.seek(0)
                    return unpack(
                        release,
                        asset,
                        archive,
                        home,
                        prepare=prepare,
                        _pinned=pinned,
                        _archive_file=out_file,
                        cancel_event=cancel_event,
                    )
                out_file.close()
                download(asset, archive, progress)
                _raise_if_cancelled(cancel_event)
                pinned.verify()
                archive_id = _stat_child_id(pinned, archive_name) or archive_id
                return unpack(
                    release,
                    asset,
                    archive,
                    home,
                    prepare=prepare,
                    _pinned=pinned,
                    cancel_event=cancel_event,
                )
            finally:
                with contextlib.suppress(OSError):
                    out_file.close()
                _unlink_verified_child(pinned, archive_name, archive_id, suppress_unmounted=True)
        finally:
            if os.name == "nt":
                _unlock_and_close_fd(lock_fd)
                _unlink_verified_child(pinned, lock_name, lock_id, suppress_unmounted=True)
            else:
                try:
                    _unlink_verified_child(pinned, lock_name, lock_id, suppress_unmounted=True)
                finally:
                    _unlock_and_close_fd(lock_fd)


_POLL_SECONDS = 1.0
_RENAME_ATTEMPTS = 10
_RENAME_DELAY = 0.5
_MAX_LOCK_TAKEOVER_ATTEMPTS = 8
_SYMLINK_REAP_GUARD = ".install-lock-reap.guard"
_SYMLINK_REAP_TIMEOUT = 10.0
# A lock older than this is abandoned even if its PID was reused by another process.
_LOCK_MAX_AGE = 3600


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform.startswith("win"):
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_pid_fd(fd: int) -> int:
    os.lseek(fd, 0, os.SEEK_SET)
    raw = os.read(fd, 64).decode("utf-8", errors="ignore").strip()
    try:
        pid = int(raw)
    except ValueError:
        return 0
    return pid if pid > 0 else 0


def _write_all_fd(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    written = 0
    while written < len(payload):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError(errno.EIO, "Short write on install lock")
        written += n


def _lock_fd_nonblocking(fd: int, home_display: Path, lock_name: str) -> bool:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except PermissionError:
            return False
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EDEADLK):
                return False
            raise FetchError(
                f"Filesystem at '{home_display}' does not support exclusive locking "
                f"for '{lock_name}': {exc}"
            ) from exc
    if fcntl is None:
        raise FetchError(f"Exclusive file locking unavailable for '{home_display}'")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    except OSError as exc:
        if exc.errno in (
            errno.ENOTSUP,
            errno.EOPNOTSUPP,
            getattr(errno, "ENOSYS", -1),
        ):
            raise FetchError(
                f"Filesystem at '{home_display}' does not support exclusive locking "
                f"for '{lock_name}': {exc}"
            ) from exc
        raise


def _unlock_and_close_fd(fd: int) -> None:
    if fd < 0:
        return
    if os.name == "nt":
        import msvcrt

        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    with contextlib.suppress(OSError):
        os.close(fd)


@contextlib.contextmanager
def _symlink_reap_lease(pinned, lock_name: str):
    """Serialize symlink lock cleanup across processes sharing the pinned cache."""
    guard_name = _SYMLINK_REAP_GUARD
    flags = (
        os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    deadline = time.monotonic() + _SYMLINK_REAP_TIMEOUT
    while True:
        pinned.verify()
        if os.name == "nt" or not hasattr(os, "O_NOFOLLOW"):
            with contextlib.suppress(FileNotFoundError):
                st_pre = (
                    os.lstat(guard_name, dir_fd=pinned.fd)
                    if pinned.fd is not None
                    else os.lstat(pinned.data_dir / guard_name)
                )
                if not stat.S_ISREG(st_pre.st_mode):
                    raise FetchError(
                        f"Invalid install lock guard '{guard_name}': expected regular file"
                    )
        try:
            fd = (
                os.open(guard_name, flags, 0o600, dir_fd=pinned.fd)
                if pinned.fd is not None
                else os.open(pinned.data_dir / guard_name, flags, 0o600)
            )
        except FileNotFoundError as exc:
            pinned.verify()
            if time.monotonic() >= deadline:
                raise FetchError(
                    f"Timed out waiting to open install lock guard '{guard_name}'"
                ) from exc
            time.sleep(0.01)
            continue
        except IsADirectoryError as exc:
            raise FetchError(
                f"Invalid install lock guard '{guard_name}': expected regular file"
            ) from exc
        except OSError as exc:
            if exc.errno == getattr(errno, "ELOOP", None):
                raise FetchError(
                    f"Invalid install lock guard '{guard_name}': expected regular file"
                ) from exc
            pinned.verify()
            raise FetchError(f"Cannot open install lock guard '{guard_name}': {exc}") from exc

        locked = False
        keep_fd = False
        try:
            st_fd = os.fstat(fd)
            if not stat.S_ISREG(st_fd.st_mode):
                raise FetchError(
                    f"Invalid install lock guard '{guard_name}': expected regular file"
                )
            guard_id = (st_fd.st_dev, st_fd.st_ino)
            while True:
                pinned.verify()
                try:
                    if _lock_fd_nonblocking(fd, pinned.data_dir, guard_name):
                        locked = True
                        break
                except OSError as exc:
                    pinned.verify()
                    raise FetchError(
                        f"Cannot lock install lock guard '{guard_name}': {exc}"
                    ) from exc
                if time.monotonic() >= deadline:
                    raise FetchError(f"Timed out waiting to clear lock symlink '{lock_name}'")
                time.sleep(0.01)

            pinned.verify()
            try:
                st_path = (
                    os.lstat(guard_name, dir_fd=pinned.fd)
                    if pinned.fd is not None
                    else os.lstat(pinned.data_dir / guard_name)
                )
            except FileNotFoundError:
                st_path = None
            if st_path is None or (st_path.st_dev, st_path.st_ino) != guard_id:
                if time.monotonic() >= deadline:
                    raise FetchError(f"Timed out waiting to clear lock symlink '{lock_name}'")
                time.sleep(0.01)
                continue
            keep_fd = True
            break
        finally:
            if not keep_fd:
                if locked:
                    _unlock_and_close_fd(fd)
                else:
                    with contextlib.suppress(OSError):
                        os.close(fd)
    try:
        yield
    finally:
        _unlock_and_close_fd(fd)


def _reap_symlink_lock_pinned(pinned, lock_name: str) -> None:
    with _symlink_reap_lease(pinned, lock_name):
        pinned.verify()
        try:
            st = (
                os.lstat(lock_name, dir_fd=pinned.fd)
                if pinned.fd is not None
                else os.lstat(pinned.data_dir / lock_name)
            )
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st.st_mode):
            pinned.verify()
            with contextlib.suppress(FileNotFoundError):
                if pinned.fd is not None:
                    os.unlink(lock_name, dir_fd=pinned.fd)
                else:
                    os.unlink(pinned.data_dir / lock_name)


def _try_acquire_lock_pinned(
    pinned, lock_name: str
) -> tuple[str, int | None, tuple[int, int] | None, int | None]:
    """Attempt non-blocking exclusive ownership of `lock_name` without unlinking regular files."""
    pinned.verify()
    if os.name == "nt" or not hasattr(os, "O_NOFOLLOW"):
        with contextlib.suppress(FileNotFoundError):
            st_pre = (
                os.lstat(lock_name, dir_fd=pinned.fd)
                if pinned.fd is not None
                else os.lstat(pinned.data_dir / lock_name)
            )
            if stat.S_ISLNK(st_pre.st_mode):
                _reap_symlink_lock_pinned(pinned, lock_name)
                return "retry", None, None, None
            if not stat.S_ISREG(st_pre.st_mode):
                raise FetchError(f"Invalid install lock entry '{lock_name}': expected regular file")
    flags = (
        os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = (
            os.open(lock_name, flags, 0o600, dir_fd=pinned.fd)
            if pinned.fd is not None
            else os.open(pinned.data_dir / lock_name, flags, 0o600)
        )
    except FileNotFoundError:
        pinned.verify()
        return "retry", None, None, None
    except IsADirectoryError as exc:
        raise FetchError(
            f"Invalid install lock entry '{lock_name}': expected regular file"
        ) from exc
    except OSError as exc:
        if exc.errno == getattr(errno, "ELOOP", None):
            _reap_symlink_lock_pinned(pinned, lock_name)
            return "retry", None, None, None
        pinned.verify()
        raise FetchError(f"Cannot open install lock '{lock_name}': {exc}") from exc

    keep_fd = False
    try:
        st_fd = os.fstat(fd)
        if not stat.S_ISREG(st_fd.st_mode):
            raise FetchError(f"Invalid install lock entry '{lock_name}': expected regular file")
        lock_id = (st_fd.st_dev, st_fd.st_ino)
        if not _lock_fd_nonblocking(fd, pinned.data_dir, lock_name):
            owner = 0 if os.name == "nt" else _read_pid_fd(fd)
            return ("live" if owner > 0 else "busy"), (owner if owner > 0 else None), lock_id, None

        # Post-lock path/inode verification: abort if another process unlinked/recreated lock_name
        # between our open() and our kernel lock acquisition.
        pinned.verify()
        try:
            st_path = (
                os.lstat(lock_name, dir_fd=pinned.fd)
                if pinned.fd is not None
                else os.lstat(pinned.data_dir / lock_name)
            )
        except FileNotFoundError:
            return "retry", None, None, None
        if (st_path.st_dev, st_path.st_ino) != lock_id:
            return "retry", None, None, None

        existing_pid = _read_pid_fd(fd)
        age = time.time() - st_fd.st_mtime
        if (
            existing_pid > 0
            and existing_pid != os.getpid()
            and _pid_alive(existing_pid)
            and age < _LOCK_MAX_AGE
        ):
            return "live", existing_pid, lock_id, None

        payload = f"{os.getpid()}\n".encode("ascii")
        os.lseek(fd, 0, os.SEEK_SET)
        _write_all_fd(fd, payload)
        os.ftruncate(fd, len(payload))
        pinned.verify()
        keep_fd = True
        return "acquired", os.getpid(), lock_id, fd
    finally:
        if not keep_fd:
            _unlock_and_close_fd(fd)


def _remove_leftovers_pinned(pinned, version: str) -> None:
    """Delete partial downloads and staging dirs left by killed installs on `pinned`.

    Only called while holding the install lock, so nothing here is in use.
    """
    pinned.verify()
    names = os.listdir(pinned.fd) if pinned.fd is not None else os.listdir(pinned.data_dir)
    for name in names:
        if fnmatch.fnmatchcase(name, f"{version}.*.part"):
            pinned.verify()
            try:
                st = (
                    os.lstat(name, dir_fd=pinned.fd)
                    if pinned.fd is not None
                    else os.lstat(pinned.data_dir / name)
                )
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(st.st_mode):
                _unlink_verified_child(
                    pinned, name, (st.st_dev, st.st_ino), suppress_unmounted=False
                )
        elif fnmatch.fnmatchcase(name, f".{version}-*"):
            pinned.verify()
            try:
                st = (
                    os.lstat(name, dir_fd=pinned.fd)
                    if pinned.fd is not None
                    else os.lstat(pinned.data_dir / name)
                )
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(st.st_mode):
                pinned.remove_child_tree(name, ignore_errors=True)


def download(
    asset: Asset,
    dest: Path,
    progress: Progress | None = None,
    *,
    _out_file=None,
    _pinned=None,
    cancel_event: threading.Event | None = None,
) -> None:
    """Stream `asset` to `dest`, failing unless its SHA-256 matches the pin."""
    from src.core.config import StorageVolumeUnmountedError

    _raise_if_cancelled(cancel_event)
    digest = hashlib.sha256()
    done = 0
    request = urllib.request.Request(
        asset.url, headers={"User-Agent": "ronc-profile-chrome-engine"}
    )
    try:
        tracker_ctx = (
            _DownloadCancelTracker(cancel_event)
            if cancel_event is not None
            else contextlib.nullcontext(None)
        )
        with tracker_ctx as tracker:
            if tracker is not None and urllib.request.urlopen is _ORIG_URLOPEN:
                assert cancel_event is not None

                class _CancelHTTPConnection(http.client.HTTPConnection):
                    def connect(self) -> None:
                        self.sock = _create_connection_cancellable(
                            (self.host, self.port),
                            self.timeout,
                            self.source_address,
                            tracker,
                            cancel_event,
                        )
                        try:
                            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        except OSError as exc:
                            if exc.errno != errno.ENOPROTOOPT:
                                raise
                        if self._tunnel_host:
                            self._tunnel()
                        if os.name == "nt":
                            eff = (
                                socket.getdefaulttimeout()
                                if self.timeout is socket._GLOBAL_DEFAULT_TIMEOUT
                                else self.timeout
                            )
                            self.sock = _CancellableSocket(self.sock, cancel_event, eff)

                class _CancelHTTPSConnection(http.client.HTTPSConnection):
                    def connect(self) -> None:
                        self.sock = _create_connection_cancellable(
                            (self.host, self.port),
                            self.timeout,
                            self.source_address,
                            tracker,
                            cancel_event,
                        )
                        try:
                            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        except OSError as exc:
                            if exc.errno != errno.ENOPROTOOPT:
                                raise
                        if self._tunnel_host:
                            self._tunnel()
                        server_hostname = self._tunnel_host if self._tunnel_host else self.host
                        ssl_sock = self._context.wrap_socket(
                            self.sock,
                            server_hostname=server_hostname,
                            do_handshake_on_connect=False,
                        )
                        tracker.unregister_sock(self.sock)
                        self.sock = ssl_sock
                        _handshake_cancellable(ssl_sock, cancel_event)
                        tracker.register_sock(ssl_sock)
                        if os.name == "nt":
                            eff = (
                                socket.getdefaulttimeout()
                                if self.timeout is socket._GLOBAL_DEFAULT_TIMEOUT
                                else self.timeout
                            )
                            self.sock = _CancellableSocket(ssl_sock, cancel_event, eff)

                class _CancelHTTPHandler(urllib.request.HTTPHandler):
                    def http_open(self, req):
                        return self.do_open(_CancelHTTPConnection, req)

                class _CancelHTTPSHandler(urllib.request.HTTPSHandler):
                    def https_open(self, req):
                        return self.do_open(_CancelHTTPSConnection, req, context=self._context)

                opener = urllib.request.build_opener(_CancelHTTPHandler, _CancelHTTPSHandler)
                resp_cm = opener.open(request, timeout=60)
            else:
                resp_cm = urllib.request.urlopen(request, timeout=60)

            with resp_cm as resp:
                if tracker is not None:
                    tracker.register_response(resp)
                _raise_if_cancelled(cancel_event)
                if _pinned is not None:
                    _pinned.verify()
                total = int(resp.headers.get("Content-Length") or asset.size)
                with contextlib.ExitStack() as stack:
                    out = (
                        _out_file
                        if _out_file is not None
                        else stack.enter_context(open(dest, "wb"))
                    )
                    while True:
                        _raise_if_cancelled(cancel_event)
                        chunk = resp.read(_CHUNK)
                        _raise_if_cancelled(cancel_event)
                        if not chunk:
                            break
                        if _pinned is not None:
                            _pinned.verify()
                        out.write(chunk)
                        digest.update(chunk)
                        done += len(chunk)
                        if progress:
                            progress(done, total)
                    _raise_if_cancelled(cancel_event)
                    if _pinned is not None:
                        _pinned.verify()
                    out.flush()
    except InstallCancelled:
        raise
    except StorageVolumeUnmountedError:
        raise
    except (OSError, http.client.HTTPException) as e:
        if cancel_event is not None and cancel_event.is_set():
            raise InstallCancelled("Chrome engine install cancelled") from e
        if _pinned is not None:
            _pinned.verify()
        raise FetchError(f"Download failed: {asset.url}: {e}") from e
    _raise_if_cancelled(cancel_event)
    if digest.hexdigest() != asset.sha256:
        raise FetchError(
            f"Checksum mismatch for {asset.url}: expected {asset.sha256}, got {digest.hexdigest()}"
        )


_ORIG_DOWNLOAD = download


def unpack(
    release: Release,
    asset: Asset,
    archive: Path,
    home: Path,
    *,
    prepare: Callable[[Path, Path], None] | None = None,
    _pinned=None,
    _archive_file=None,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Extract a verified archive into <home>/<version> and return the executable."""
    from src.core.config import StorageVolumeUnmountedError

    _raise_if_cancelled(cancel_event)
    pin_ctx = _open_pinned_home(home) if _pinned is None else contextlib.nullcontext(_pinned)

    with pin_ctx as pinned:
        pinned.verify()
        target = home / release.version
        staging_name = f".{release.version}-{uuid.uuid4().hex[:12]}"
        staging = pinned.mkdir_child(staging_name, mode=0o700)
        try:
            _raise_if_cancelled(cancel_event)
            archive_src = _archive_file if _archive_file is not None else archive
            if asset.kind == "zip":
                with zipfile.ZipFile(archive_src) as zf:
                    _check_members(zf.namelist())
                    _extract_zip_pinned(zf, pinned, staging_name, cancel_event=cancel_event)
            elif asset.kind == "tar.xz":
                with (
                    tarfile.open(fileobj=_archive_file, mode="r:xz")
                    if _archive_file is not None
                    else tarfile.open(archive, "r:xz")
                ) as tf:
                    _check_members(tf.getnames())
                    _extract_tar_pinned(
                        tf,
                        pinned,
                        staging_name,
                        staging,
                        strip_appledouble=_is_macos_app_tar_asset(release, asset),
                        cancel_event=cancel_event,
                    )
            elif asset.kind == "dmg":
                _extract_dmg_pinned(archive, pinned, staging_name, cancel_event=cancel_event)
            else:
                raise FetchError(f"Unknown archive kind {asset.kind}")

            _raise_if_cancelled(cancel_event)
            pinned.verify()
            rel_parts = _locate_executable_pinned(pinned, staging_name, asset.executable)
            _make_executable_pinned(pinned, (staging_name, *rel_parts[:-1]), rel_parts[-1])
            exe = staging.joinpath(*rel_parts)
            if prepare:
                _raise_if_cancelled(cancel_event)
                pinned.verify()
                prepare(staging, exe)
            _raise_if_cancelled(cancel_event)
            pinned.verify()
            relative = "/".join(rel_parts)
            # Another process finished first: keep its copy, which may already be running.
            finished = _installed_release_pinned(release, pinned)
            if finished:
                pinned.remove_child_tree(staging_name, ignore_errors=True)
                return finished
            _raise_if_cancelled(cancel_event)
            pinned.verify()
            pinned.write_file_atomic(
                (staging_name,),
                MARKER,
                json.dumps(
                    {"version": release.version, "sha256": asset.sha256, "executable": relative}
                ).encode("utf-8"),
            )
            _raise_if_cancelled(cancel_event)
            pinned.verify()
            # A target without a marker is an unfinished copy; one with a marker is
            # in use and is never removed.
            if pinned.exists_or_symlink(release.version) and not _installed_release_pinned(
                release, pinned
            ):
                pinned.remove_child_tree(release.version, ignore_errors=True)
            for attempt in range(_RENAME_ATTEMPTS):
                _raise_if_cancelled(cancel_event)
                try:
                    pinned.rename_child(staging_name, release.version)
                    break
                except StorageVolumeUnmountedError:
                    raise
                except OSError:
                    pinned.verify()
                    finished = _installed_release_pinned(release, pinned)
                    if finished:
                        pinned.remove_child_tree(staging_name, ignore_errors=True)
                        return finished
                    if attempt == _RENAME_ATTEMPTS - 1:
                        raise
                    # Antivirus and indexers hold freshly extracted files for a moment.
                    _sleep_cancellable(_RENAME_DELAY, cancel_event)
            pinned.verify()
            return target.joinpath(*rel_parts)
        except BaseException:
            _remove_verified_dir_cleanup(pinned, staging_name)
            raise


def _safe_member_parts(name: str) -> tuple[str, ...]:
    path = Path(name)
    if path.is_absolute() or ".." in path.parts:
        raise FetchError(f"Unsafe path in archive: {name}")
    return tuple(part for part in path.parts if part not in ("", "."))


def _check_members(names: list[str]) -> None:
    # The archive is pinned by hash, but refuse path traversal anyway.
    for name in names:
        _safe_member_parts(name)


def _chmod_pinned(pinned, rel_dir: tuple[str, ...], filename: str, mode: int) -> None:
    if sys.platform.startswith("win"):
        return
    pinned.verify()
    if pinned.fd is not None:
        with pinned._subdir_fd(rel_dir, create=False) as parent_fd:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            fd = os.open(filename, flags, dir_fd=parent_fd)
            try:
                os.fchmod(fd, mode)
            finally:
                os.close(fd)
        return
    pinned.data_dir.joinpath(*rel_dir, filename).chmod(mode)


def _create_symlink_pinned(pinned, parent_parts: tuple[str, ...], name: str, target: str) -> None:
    pinned.verify()
    if pinned.fd is not None and os.symlink in os.supports_dir_fd:
        with pinned._subdir_fd(parent_parts, create=True) as parent_fd:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=parent_fd)
            os.symlink(target, name, dir_fd=parent_fd)
        return
    parent = pinned.ensure_subdir(parent_parts)
    dst = parent / name
    if dst.is_symlink() or dst.exists():
        dst.unlink()
    dst.symlink_to(target)


def _create_hardlink_pinned(
    pinned,
    src_dir_parts: tuple[str, ...],
    src_name: str,
    dst_dir_parts: tuple[str, ...],
    dst_name: str,
) -> None:
    pinned.verify()
    if pinned.fd is not None and os.link in os.supports_dir_fd:
        with (
            pinned._subdir_fd(src_dir_parts, create=False) as src_fd,
            pinned._subdir_fd(dst_dir_parts, create=True) as dst_fd,
        ):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(dst_name, dir_fd=dst_fd)
            os.link(src_name, dst_name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
        return
    src = pinned.data_dir.joinpath(*src_dir_parts, src_name)
    dst = pinned.ensure_subdir(dst_dir_parts) / dst_name
    if dst.is_symlink() or dst.exists():
        dst.unlink()
    os.link(src, dst)


def _extract_zip_pinned(
    zf: zipfile.ZipFile,
    pinned,
    staging_name: str,
    *,
    cancel_event: threading.Event | None = None,
) -> None:
    for info in zf.infolist():
        _raise_if_cancelled(cancel_event)
        pinned.verify()
        parts = _safe_member_parts(info.filename)
        if info.is_dir():
            if parts:
                pinned.ensure_subdir((staging_name, *parts), mode=0o755)
            continue
        if not parts:
            raise FetchError(f"Unsafe path in archive: {info.filename}")
        parent_parts = (staging_name, *parts[:-1])
        with zf.open(info, "r") as src, pinned.open_file_write(parent_parts, parts[-1]) as dst:
            _copy_stream(src, dst, cancel_event)


_APPLEDOUBLE_MAGIC = 0x00051607
_APPLEDOUBLE_VERSION = 0x00020000
_APPLEDOUBLE_FILLERS = (b"Mac OS X        ", b"\x00" * 16)
_APPLEDOUBLE_HEADER_SIZE = 26
_APPLEDOUBLE_ENTRY_SIZE = 12
_APPLEDOUBLE_MAX_ENTRIES = 64


def _is_macos_app_tar_asset(release: Release, asset: Asset) -> bool:
    if asset.kind != "tar.xz":
        return False
    parts = _safe_member_parts(asset.executable)
    if not (
        len(parts) >= 4
        and parts[-4].endswith(".app")
        and parts[-3] == "Contents"
        and parts[-2] == "MacOS"
    ):
        return False
    host_keys = [k for k, v in release.assets.items() if v == asset]
    return not (host_keys and all(k.startswith(("linux", "windows")) for k in host_keys))


def _peek_appledouble(src, size: int) -> tuple[bool, bytes]:
    """Return (is_valid_rfc1740_v2, buffered_prefix) without losing stream bytes."""
    if size < _APPLEDOUBLE_HEADER_SIZE:
        return False, b""
    prefix = src.read(_APPLEDOUBLE_HEADER_SIZE)
    if len(prefix) != _APPLEDOUBLE_HEADER_SIZE:
        return False, prefix
    magic, version, filler, count = struct.unpack(">II16sH", prefix)
    if (
        magic != _APPLEDOUBLE_MAGIC
        or version != _APPLEDOUBLE_VERSION
        or filler not in _APPLEDOUBLE_FILLERS
        or not (1 <= count <= _APPLEDOUBLE_MAX_ENTRIES)
    ):
        return False, prefix
    header_end = _APPLEDOUBLE_HEADER_SIZE + _APPLEDOUBLE_ENTRY_SIZE * count
    if header_end > size:
        return False, prefix
    table = src.read(_APPLEDOUBLE_ENTRY_SIZE * count)
    buffered = prefix + table
    if len(table) != _APPLEDOUBLE_ENTRY_SIZE * count:
        return False, buffered
    seen_ids: set[int] = set()
    spans: list[tuple[int, int]] = []
    for idx in range(count):
        entry_id, offset, length = struct.unpack_from(">III", table, idx * _APPLEDOUBLE_ENTRY_SIZE)
        # RFC 1740 Appendix B forbids Entry ID 0 (invalid) and 1 (Data Fork) in AppleDouble headers.
        if entry_id <= 1 or entry_id in seen_ids or offset < header_end or offset + length > size:
            return False, buffered
        seen_ids.add(entry_id)
        spans.append((offset, offset + length))
    spans.sort()
    for (_, prev_end), (next_start, _) in zip(spans, spans[1:], strict=False):
        if prev_end > next_start:
            return False, buffered
    if max(end for _, end in spans) != size:
        return False, buffered
    return True, b""


def _extract_tar_pinned(
    tf: tarfile.TarFile,
    pinned,
    staging_name: str,
    staging: Path,
    *,
    strip_appledouble: bool = False,
    cancel_event: threading.Event | None = None,
) -> None:
    has_filter = hasattr(tarfile, "data_filter")
    members = tf.getmembers()
    if strip_appledouble and not has_filter and any(m.issym() or m.islnk() for m in members):
        raise FetchError(
            "Unpacking a macOS .app tar.xz archive requires Python 3.10.12+ "
            "(tarfile.data_filter) to preserve bundle links"
        )
    member_paths = {_safe_member_parts(m.name) for m in members} if strip_appledouble else set()
    for member in members:
        _raise_if_cancelled(cancel_event)
        pinned.verify()
        if has_filter:
            try:
                member = tarfile.data_filter(member, str(staging))
            except tarfile.FilterError as exc:
                raise FetchError(f"Unsafe archive member '{member.name}': {exc}") from exc
        elif not (member.isfile() or member.isdir()):
            # Python < 3.10.12 / 3.11.4: no filters, so keep only plain files and dirs.
            continue
        parts = _safe_member_parts(member.name)
        if member.isdir():
            if parts:
                dir_mode = (member.mode & 0o777) if member.mode is not None else 0o755
                pinned.ensure_subdir((staging_name, *parts), mode=dir_mode or 0o755)
            continue
        if not parts:
            raise FetchError(f"Unsafe path in archive: {member.name}")
        parent_parts = (staging_name, *parts[:-1])
        if member.issym():
            _create_symlink_pinned(pinned, parent_parts, parts[-1], member.linkname)
        elif member.islnk():
            link_parts = _safe_member_parts(member.linkname)
            if not link_parts:
                raise FetchError(f"Unsafe hardlink target in archive: {member.linkname}")
            _create_hardlink_pinned(
                pinned, (staging_name, *link_parts[:-1]), link_parts[-1], parent_parts, parts[-1]
            )
        elif member.isfile():
            src = tf.extractfile(member)
            if src is None:
                continue
            mode = ((member.mode & 0o777) if member.mode is not None else 0o644) or 0o644
            with src:
                head = b""
                if (
                    strip_appledouble
                    and parts[-1].startswith("._")
                    and len(parts[-1]) > 2
                    and (*parts[:-1], parts[-1][2:]) in member_paths
                ):
                    is_sidecar, head = _peek_appledouble(src, member.size)
                    if is_sidecar:
                        continue
                with pinned.open_file_write(parent_parts, parts[-1], mode=mode) as dst:
                    if head:
                        dst.write(head)
                    _copy_stream(src, dst, cancel_event)
            if not sys.platform.startswith("win") and (mode & 0o111):
                _chmod_pinned(pinned, parent_parts, parts[-1], mode)


def _extract_dmg_pinned(
    archive: Path,
    pinned,
    staging_name: str,
    *,
    cancel_event: threading.Event | None = None,
) -> None:
    if sys.platform != "darwin":
        raise FetchError("A .dmg build can only be unpacked on macOS")
    _raise_if_cancelled(cancel_event)
    pinned.verify()
    mount = Path(tempfile.mkdtemp(prefix="fpchrome-mnt-"))
    attached = False
    try:
        subprocess.run(
            [
                "hdiutil",
                "attach",
                "-nobrowse",
                "-readonly",
                "-mountpoint",
                str(mount),
                str(archive),
            ],
            check=True,
            capture_output=True,
        )
        attached = True
        apps = list(mount.glob("*.app"))
        if not apps:
            raise FetchError("No .app bundle in the disk image")
        app_root = apps[0]
        root_name = app_root.name
        pinned.ensure_subdir((staging_name, root_name), mode=0o755)
        for dirpath, dirnames, filenames in os.walk(app_root, topdown=True, followlinks=False):
            _raise_if_cancelled(cancel_event)
            pinned.verify()
            cur = Path(dirpath)
            rel_dir = cur.relative_to(app_root).parts
            parent_parts = (staging_name, root_name, *rel_dir)
            kept_dirs: list[str] = []
            for dname in dirnames:
                _raise_if_cancelled(cancel_event)
                src_dir = cur / dname
                if src_dir.is_symlink():
                    _create_symlink_pinned(pinned, parent_parts, dname, os.readlink(src_dir))
                else:
                    pinned.ensure_subdir((*parent_parts, dname), mode=0o755)
                    kept_dirs.append(dname)
            dirnames[:] = kept_dirs
            for fname in filenames:
                _raise_if_cancelled(cancel_event)
                src_file = cur / fname
                if src_file.is_symlink():
                    _create_symlink_pinned(pinned, parent_parts, fname, os.readlink(src_file))
                else:
                    st_src = src_file.lstat()
                    mode = (st_src.st_mode & 0o777) or 0o644
                    with (
                        open(src_file, "rb") as src,
                        pinned.open_file_write(parent_parts, fname, mode=mode) as dst,
                    ):
                        _copy_stream(src, dst, cancel_event)
                    if mode & 0o111:
                        _chmod_pinned(pinned, parent_parts, fname, mode)
    finally:
        if attached:
            subprocess.run(["hdiutil", "detach", str(mount), "-force"], capture_output=True)
        shutil.rmtree(mount, ignore_errors=True)


def _iter_tree_files_pinned(pinned, root_parts: tuple[str, ...]):
    if pinned.fd is not None:
        open_flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )

        def _walk_fd(cur_fd: int, prefix: tuple[str, ...]):
            for entry in sorted(os.listdir(cur_fd)):
                st = os.lstat(entry, dir_fd=cur_fd)
                rel = (*prefix, entry)
                if stat.S_ISDIR(st.st_mode):
                    sub_fd = os.open(entry, open_flags, dir_fd=cur_fd)
                    try:
                        yield from _walk_fd(sub_fd, rel)
                    finally:
                        with contextlib.suppress(OSError):
                            os.close(sub_fd)
                elif stat.S_ISREG(st.st_mode):
                    yield rel

        with pinned._subdir_fd(root_parts, create=False) as root_fd:
            yield from _walk_fd(root_fd, ())
        return
    base = pinned.data_dir.joinpath(*root_parts)
    for candidate in sorted(base.rglob("*")):
        if not candidate.is_symlink() and candidate.is_file():
            yield candidate.relative_to(base).parts


def _locate_executable_pinned(pinned, staging_name: str, expected: str) -> tuple[str, ...]:
    expected_parts = _safe_member_parts(expected)
    if expected_parts:
        try:
            if pinned.fd is not None:
                with pinned._subdir_fd((staging_name, *expected_parts[:-1]), create=False) as fd:
                    st = os.lstat(expected_parts[-1], dir_fd=fd)
                if stat.S_ISREG(st.st_mode):
                    return expected_parts
            else:
                exe = pinned.data_dir.joinpath(staging_name, *expected_parts)
                if not exe.is_symlink() and exe.is_file():
                    return expected_parts
        except OSError:
            pinned.verify()
    # Release layouts have changed between versions; fall back to a search.
    all_files = list(_iter_tree_files_pinned(pinned, (staging_name,)))
    for name in _EXECUTABLE_NAMES:
        for rel in all_files:
            if rel[-1] == name and (name != "Chromium" or (len(rel) >= 2 and rel[-2] == "MacOS")):
                return rel
    raise FetchError(f"Browser executable not found in the archive (expected {expected})")


def _make_executable_pinned(pinned, rel_dir: tuple[str, ...], filename: str) -> None:
    if sys.platform.startswith("win"):
        return
    pinned.verify()
    if pinned.fd is not None:
        with pinned._subdir_fd(rel_dir, create=False) as parent_fd:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            fd = os.open(filename, flags, dir_fd=parent_fd)
            try:
                st = os.fstat(fd)
                os.fchmod(fd, st.st_mode | 0o755)
            finally:
                os.close(fd)
        return
    path = pinned.data_dir.joinpath(*rel_dir, filename)
    path.chmod(path.stat().st_mode | 0o755)


def uninstall(version: str | None = None, home: Path | None = None) -> bool:
    release = get_release(version)
    target_home = home or engine_home()
    ancestor, missing = _existing_ancestor(target_home)
    if missing:
        if _is_unmounted_volumes_ancestor(target_home, ancestor, missing):
            _require_mounted(target_home)
        with _pin_storage_root(ancestor) as ancestor_pin:
            _require_mounted(target_home)
            ancestor_pin.verify()
            return False
    with _pin_storage_root(target_home) as pinned:
        _require_mounted(target_home)
        pinned.verify()
        if not pinned.exists_or_symlink(release.version):
            return False
        pinned.remove_child_tree(release.version)
        return True
