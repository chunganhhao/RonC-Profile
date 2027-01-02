"""Cross-process lease shared by profile runners and explicit core migrations."""

import errno
import hashlib
import ipaddress
import os
import socket
import stat
import tempfile
import threading
import time
import unicodedata
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from ...core.env import env_get

LEASE_OWNER_ENV = "RONC_LEASE_OWNER"


def _lease_owner_file(profile_dir) -> Path:
    return _lease_file(profile_dir).with_suffix(".owner")


def write_lease_owner(profile_dir, owner: str) -> None:
    owner_path = _lease_owner_file(profile_dir)
    tmp_path = owner_path.with_name(f"{owner_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    data = f"{owner}\n".encode("ascii")
    fd = os.open(
        tmp_path,
        os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        for attempt in range(5):
            try:
                os.replace(tmp_path, owner_path)
                return
            except PermissionError:
                if os.name != "nt" or attempt == 4:
                    raise
                time.sleep(0.002)
    except Exception:
        with suppress(OSError):
            os.unlink(tmp_path)
        raise


def read_lease_owner(profile_dir) -> str | None:
    owner_path = _lease_owner_file(profile_dir)
    try:
        fd = os.open(owner_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    try:
        raw = os.read(fd, 128).decode("ascii", errors="ignore").strip()
    finally:
        os.close(fd)
    return raw or None


def _lease_key(path) -> str:
    target = path if isinstance(path, Path) else Path(path)
    return unicodedata.normalize("NFC", str(target.resolve()))


def _logical_lease_key(path) -> str:
    target = path if isinstance(path, Path) else Path(path)
    abs_target = target if target.is_absolute() else (Path.cwd() / target)
    if abs_target.parent == abs_target:
        return unicodedata.normalize("NFC", str(abs_target))
    return unicodedata.normalize("NFC", str(abs_target.parent.resolve() / abs_target.name))


def _raw_lease_key(path) -> str:
    target = path if isinstance(path, Path) else Path(path)
    return unicodedata.normalize("NFC", os.path.abspath(target))


def _lease_file(profile_dir) -> Path:
    override = env_get("LEASE_DIR")
    if override:
        raw = Path(override)
        if not raw.is_absolute():
            raise RuntimeError("Unsafe core lease directory")
        root = raw
    elif os.name != "nt":
        root = Path(os.path.realpath("/tmp")) / f"ronc-core-leases-{os.getuid()}"
    else:
        base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        root = Path(base) / f"ronc-core-leases-{getattr(os, 'getuid', lambda: 0)()}"
    if not root.exists():
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Windows st_mode synthesizes 0777 regardless of the real ACL. Leases
    # contain no secrets; POSIX mode enforcement must not disable Windows CRUD.
    if root.is_symlink() or (os.name != "nt" and root.stat().st_mode & 0o077):
        raise RuntimeError("Unsafe core lease directory")
    if os.name != "nt":
        st = root.stat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise RuntimeError("Unsafe core lease directory")
    key = hashlib.sha256(_lease_key(profile_dir).encode()).hexdigest()
    return root / (key + ".lock")


_HELD_LEASE_LOCK = threading.Lock()
_HELD_PROFILE_LEASES: dict[tuple[int, str], list[object]] = {}
_UNSET_VERSION = object()


def _dir_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return None
    return (st.st_dev, st.st_ino)


def pin_profile_lease_dir(
    profile_dir, *, identity: tuple[int, int] | None = None
) -> tuple[int, int] | None:
    """Pin the on-disk directory identity for a lease already held by this thread."""
    target = profile_dir if isinstance(profile_dir, Path) else Path(profile_dir)
    if target.is_symlink():
        return None
    found = _lookup_held_lease_entry(target)
    if found is None:
        return None
    _, entry = found
    with _HELD_LEASE_LOCK:
        if entry[1] is None:
            ident = identity if identity is not None else _dir_identity(target)
            if ident is not None:
                entry[1] = ident
        return entry[1]  # type: ignore[return-value]


def held_profile_lease_identity(profile_dir) -> tuple[bool, tuple[int, int] | None]:
    """Return `(held_by_thread, pinned_dir_identity)` rejecting symlink roots."""
    target = profile_dir if isinstance(profile_dir, Path) else Path(profile_dir)
    if target.is_symlink():
        return False, None
    key = (threading.get_ident(), _lease_key(target))
    with _HELD_LEASE_LOCK:
        entry = _HELD_PROFILE_LEASES.get(key)
        if entry is None or int(entry[0]) <= 0:  # type: ignore[arg-type]
            return False, None
        return True, entry[1]  # type: ignore[return-value]


def pin_profile_lease_version(
    profile_dir, data_version: str | None, *, migration_digest: str | None = None
) -> bool:
    """Record the inspected Camoufox version (None = new) and optional migration digest."""
    target = profile_dir if isinstance(profile_dir, Path) else Path(profile_dir)
    if target.is_symlink():
        return False
    found = _lookup_held_lease_entry(target)
    if found is None:
        return False
    _, entry = found
    with _HELD_LEASE_LOCK:
        while len(entry) < 5:
            entry.append(_UNSET_VERSION if len(entry) == 3 else None)
        entry[3] = data_version
        entry[4] = migration_digest
    return True


def held_profile_lease_version(profile_dir) -> tuple[bool, str | None]:
    """Return `(has_pinned_version, data_version)` for a held lease, rejecting symlinks."""
    target = profile_dir if isinstance(profile_dir, Path) else Path(profile_dir)
    if target.is_symlink():
        return False, None
    found = _lookup_held_lease_entry(target)
    if found is None:
        return False, None
    _, entry = found
    with _HELD_LEASE_LOCK:
        if len(entry) < 4 or entry[3] is _UNSET_VERSION:
            return False, None
        return True, entry[3]  # type: ignore[return-value]


def held_profile_lease_migration_digest(profile_dir) -> str | None:
    """Return the approved pending-migration tree digest for a held lease, rejecting symlinks."""
    target = profile_dir if isinstance(profile_dir, Path) else Path(profile_dir)
    if target.is_symlink():
        return None
    found = _lookup_held_lease_entry(target)
    if found is None:
        return None
    _, entry = found
    with _HELD_LEASE_LOCK:
        if len(entry) < 5 or not isinstance(entry[4], str):
            return None
        return entry[4]


def has_profile_lease(profile_dir) -> bool:
    """Return True iff this thread holds the lease and directory identity still matches."""
    held, pinned_id = held_profile_lease_identity(profile_dir)
    if not held:
        return False
    if pinned_id is not None:
        target = profile_dir if isinstance(profile_dir, Path) else Path(profile_dir)
        return _dir_identity(target) == pinned_id
    return True


def _lookup_held_lease_entry(target: Path) -> tuple[str, list[object]] | None:
    tid = threading.get_ident()
    is_sym = target.is_symlink()
    logical = _logical_lease_key(target)
    raw = _raw_lease_key(target)
    resolved = None if is_sym else _lease_key(target)
    with _HELD_LEASE_LOCK:
        entry = _HELD_PROFILE_LEASES.get((tid, logical))
        if entry is not None and int(entry[0]) > 0:  # type: ignore[arg-type]
            return logical, entry
        if resolved is not None:
            entry = _HELD_PROFILE_LEASES.get((tid, resolved))
            if entry is not None and int(entry[0]) > 0:  # type: ignore[arg-type]
                return resolved, entry
        for (k_tid, k_path), candidate in _HELD_PROFILE_LEASES.items():
            if (
                k_tid == tid
                and int(candidate[0]) > 0  # type: ignore[arg-type]
                and len(candidate) >= 3
                and candidate[2] == raw
            ):
                return k_path, candidate
    return None


def is_profile_lease_held(profile_dir) -> bool:
    """Return True iff this thread holds an active lease matching `profile_dir`."""
    target = profile_dir if isinstance(profile_dir, Path) else Path(profile_dir)
    return _lookup_held_lease_entry(target) is not None


def verify_profile_lease_dir(profile_dir, *, require_lease: bool = False) -> None:
    """Raise RuntimeError if this thread holds a lease whose directory changed or turned symlink."""
    target = profile_dir if isinstance(profile_dir, Path) else Path(profile_dir)
    is_sym = target.is_symlink()
    found = _lookup_held_lease_entry(target)
    if found is None:
        if require_lease:
            raise RuntimeError("Profile lease is not held or profile path changed")
        return
    matched_key, entry = found
    pinned_id = entry[1]
    if is_sym:
        raise RuntimeError("Profile directory became a symbolic link under active lease")
    if _logical_lease_key(target) != matched_key:
        raise RuntimeError("Profile directory path changed under active lease")
    if pinned_id is not None and _dir_identity(target) != pinned_id:
        raise RuntimeError("Profile directory identity changed under active lease")


@contextmanager
def profile_lease(profile_dir, *, session_owner: str | None = None):
    """Take the profile lock; an empty session owner defers marker publication."""
    fd = os.open(
        _lease_file(profile_dir), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600
    )
    locked = False
    held_key: tuple[int, str] | None = None
    try:
        if os.name == "nt":
            import msvcrt

            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            os.lseek(fd, 0, 0)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except PermissionError as exc:
                raise BlockingIOError(errno.EAGAIN, "Lease is held by another process") from exc
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = True
        target = profile_dir if isinstance(profile_dir, Path) else Path(profile_dir)
        initial_id = _dir_identity(target)
        raw_key = _raw_lease_key(target)
        held_key = (threading.get_ident(), _lease_key(target))
        with _HELD_LEASE_LOCK:
            entry = _HELD_PROFILE_LEASES.get(held_key)
            if entry is None:
                _HELD_PROFILE_LEASES[held_key] = [1, initial_id, raw_key, _UNSET_VERSION, None]
            else:
                entry[0] = int(entry[0]) + 1  # type: ignore[arg-type]
                if entry[1] is None and initial_id is not None:
                    entry[1] = initial_id
                if len(entry) < 3:
                    entry.append(raw_key)
                if len(entry) < 4:
                    entry.append(_UNSET_VERSION)
                if len(entry) < 5:
                    entry.append(None)
        owner = session_owner if session_owner is not None else os.environ.get(LEASE_OWNER_ENV)
        if owner:
            write_lease_owner(profile_dir, owner)
        yield
    finally:
        if held_key is not None:
            with _HELD_LEASE_LOCK:
                entry = _HELD_PROFILE_LEASES.get(held_key)
                if entry is not None:
                    remaining = int(entry[0]) - 1  # type: ignore[arg-type]
                    if remaining <= 0:
                        _HELD_PROFILE_LEASES.pop(held_key, None)
                    else:
                        entry[0] = remaining
        if locked:
            if os.name == "nt":
                os.lseek(fd, 0, 0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def publish_ready_lease_owner(profile_dir) -> None:
    """Publish a ready runner's owner before announcing readiness, with its lease held."""
    if owner := os.environ.get(LEASE_OWNER_ENV):
        write_lease_owner(profile_dir, owner)


def _acquire_firefox_native_locks(
    stack: ExitStack, source: Path, engine: str, *, dir_fd: int | None = None
) -> None:
    """Acquire Firefox's persistent native lock(s) without deleting or truncating them."""
    for name in (".parentlock", "parent.lock"):
        if dir_fd is not None:
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode):
                raise RuntimeError("Legacy/symlink browser lock requires manual verification")
            if engine != "camoufox" or not stat.S_ISREG(st.st_mode):
                raise RuntimeError("Unexpected browser lock artifact present")
            import fcntl

            fd = os.open(
                name,
                os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                dir_fd=dir_fd,
            )
            stack.callback(os.close, fd)
            # Firefox uses a POSIX record lock, NOT flock. Do not open/close
            # this inode elsewhere in-process while it is held.
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            continue
        p = source / name
        if p.is_symlink():
            raise RuntimeError("Legacy/symlink browser lock requires manual verification")
        if not p.exists():
            continue
        if engine != "camoufox" or not p.is_file():
            raise RuntimeError("Unexpected browser lock artifact present")
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            api = ctypes.WinDLL("kernel32", use_last_error=True)
            api.CreateFileW.argtypes = [
                wintypes.LPCWSTR,
                wintypes.DWORD,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.HANDLE,
            ]
            api.CreateFileW.restype = wintypes.HANDLE
            api.CloseHandle.argtypes = [wintypes.HANDLE]
            # dwDesiredAccess=0 bypasses Win32 share-mode checks; request read/write without truncating.
            handle = api.CreateFileW(str(p), 0xC0000000, 0, None, 3, 0, None)
            if handle == ctypes.c_void_p(-1).value:
                raise OSError("Firefox native lock is held or cannot be inspected")
            stack.callback(api.CloseHandle, handle)
        else:
            import fcntl

            fd = os.open(p, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
            stack.callback(os.close, fd)
            # Firefox uses a POSIX record lock, NOT flock. Do not open/close
            # this inode elsewhere in-process while it is held.
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _is_local_lock_host(host: str) -> bool:
    host_clean = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if host_clean.lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host_clean)
    except ValueError:
        with suppress(OSError):
            return host_clean.lower() == socket.gethostname().lower()
        return False
    if ip.is_loopback:
        return True
    with suppress(OSError):
        infos = socket.getaddrinfo(socket.gethostname(), None)
        return str(ip) in {info[4][0].split("%")[0] for info in infos}
    return False


_MAX_POSIX_PID = 0x7FFF_FFFF
_MAX_WIN_PID = 0xFFFF_FFFF


def _max_os_pid() -> int:
    return _MAX_WIN_PID if os.name == "nt" else _MAX_POSIX_PID


def _is_local_pid_alive(pid: int) -> bool | None:
    if pid <= 0 or pid > _max_os_pid():
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        api.OpenProcess.restype = wintypes.HANDLE
        api.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        api.GetExitCodeProcess.restype = wintypes.BOOL
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = api.OpenProcess(0x1000, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            if err == 5:
                return True
            if err == 87:
                return False
            return None
        try:
            code = wintypes.DWORD()
            if not api.GetExitCodeProcess(handle, ctypes.byref(code)):
                return None
            return code.value == 259
        finally:
            api.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return None


def _read_firefox_lock_symlink(
    source: Path, *, dir_fd: int | None = None
) -> tuple[int, int, str] | None:
    """Return `(st_dev, st_ino, target)` for symlink `lock`, or None if absent/non-symlink."""
    try:
        st = (
            os.stat("lock", dir_fd=dir_fd, follow_symlinks=False)
            if dir_fd is not None
            else os.lstat(source / "lock")
        )
    except FileNotFoundError:
        return None
    if not stat.S_ISLNK(st.st_mode):
        return None
    try:
        target = (
            os.readlink("lock", dir_fd=dir_fd)
            if dir_fd is not None
            else os.readlink(source / "lock")
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.EINVAL:
            return None
        raise RuntimeError(f"Cannot inspect Firefox symlink lock: {exc}") from exc
    return (st.st_dev, st.st_ino, target)


def _verify_firefox_symlink_lock_stale(
    source: Path, *, dir_fd: int | None = None
) -> tuple[int, int, str] | None:
    """Reject live or uncertain Gecko symlink-only fallback locks (<host>:<pid> without '+')."""
    snapshot = _read_firefox_lock_symlink(source, dir_fd=dir_fd)
    if snapshot is None:
        return None
    _, _, target = snapshot
    host, sep, rest = target.rpartition(":")
    max_pid = _max_os_pid()
    # Gecko prefixes record-lock companion symlinks with '+'; .parentlock was already verified free.
    if (
        sep
        and host
        and rest.startswith("+")
        and rest[1:].isascii()
        and rest[1:].isdigit()
        and len(rest) <= 11
        and 1 <= int(rest[1:]) <= max_pid
    ):
        return snapshot
    if sep and host and rest.isascii() and rest.isdigit():
        if len(rest) > 10:
            raise RuntimeError(f"Firefox symlink lock PID is out of range: {target!r}")
        pid = int(rest)
        if pid <= 0 or pid > max_pid:
            raise RuntimeError(f"Firefox symlink lock PID is out of range: {target!r}")
        if not _is_local_lock_host(host):
            raise RuntimeError(f"Firefox symlink lock owner is remote or uncertain: {target!r}")
        alive = _is_local_pid_alive(pid)
        if alive is False:
            # Re-verify link identity/target right after PID probing so a swap cannot reuse stale proof.
            if _read_firefox_lock_symlink(source, dir_fd=dir_fd) != snapshot:
                raise RuntimeError("Firefox symlink lock changed during PID verification")
            return snapshot
        if alive is True:
            raise RuntimeError(f"Firefox symlink lock is held by live PID {rest}")
        raise RuntimeError(f"Firefox symlink lock PID {rest} status is uncertain")
    raise RuntimeError(f"Firefox symlink lock target is unrecognized or uncertain: {target!r}")


@contextmanager
def firefox_native_lock_guard(source: Path, *, dir_fd: int | None = None):
    """Hold Firefox's persistent native lock without rejecting transient lock symlinks."""
    with ExitStack() as stack:
        _acquire_firefox_native_locks(stack, source, "camoufox", dir_fd=dir_fd)
        yield _verify_firefox_symlink_lock_stale(source, dir_fd=dir_fd)


@contextmanager
def native_profile_guard(source: Path, engine: str):
    """Hold Firefox's persistent native lock without deleting/truncating it."""
    with ExitStack() as stack:
        for name in ("lock", "SingletonLock", "SingletonCookie", "SingletonSocket"):
            p = source / name
            if p.exists() or p.is_symlink():
                raise RuntimeError(
                    "Browser lock artifact present; close and verify the profile first"
                )
        _acquire_firefox_native_locks(stack, source, engine)
        yield


# A store transaction calls save_profiles inside itself. Re-enter only that
# metadata lease, never a profile's runner lease (which must remain exclusive).
_STORE_MUTEX_MAP_LOCK = threading.Lock()
_STORE_MUTEXES: dict[str, list] = {}  # lease_key -> [RLock, refcount]
_STORE_OWNER = threading.local()


def replace_file(src, dst, attempts: int = 10) -> None:
    """os.replace, retried briefly: on Windows it fails with a sharing violation
    while another process (antivirus, indexer, a reader) has the target open."""
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.02 * (i + 1))


class StoreLeaseTimeout(TimeoutError):
    pass


def discard_lease(path) -> None:
    """Delete a lease's lock file once what it guards is gone; keep it while anyone holds it.

    Callers must make sure no process can take this lease meanwhile, or two processes
    could end up holding different files under the same name.
    """
    lock_file = _lease_file(path)
    if not lock_file.exists():
        return
    try:
        with profile_lease(path):
            pass
    except (BlockingIOError, PermissionError):
        return
    # Unlinked after release: Windows refuses to delete a file that is still open.
    with suppress(OSError):
        os.unlink(lock_file)


@contextmanager
def waiting_lease(path, timeout: float):
    """profile_lease, retried until `timeout` seconds pass while another process holds it."""
    with _retry_lease(lambda _: profile_lease(path), timeout):
        yield


@contextmanager
def _retry_lease(acquire, timeout: float, timeout_error: type[TimeoutError] | None = None):
    deadline = time.monotonic() + timeout
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(acquire(deadline))
                break
            # flock reports a held lock as BlockingIOError, msvcrt.locking as PermissionError.
            except (BlockingIOError, PermissionError) as exc:
                if (
                    timeout_error is not None
                    and isinstance(exc, PermissionError)
                    and os.name != "nt"
                ):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if timeout_error is not None:
                        raise timeout_error() from exc
                    raise
                time.sleep(min(0.01, remaining))
        yield


def _path_identity_key(path) -> tuple[int, int, tuple[str, ...]]:
    """Return a physical identity key catching symlinks, hard links, and case variants."""
    raw = Path(path)
    # Resolve existing symlinks first; strict=False handles dangling/uncreated leaves.
    resolved = raw.resolve(strict=False)
    parts_after: list[str] = []
    cur = resolved
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            break
        parts_after.append(unicodedata.normalize("NFC", cur.name).casefold())
        cur = parent
    st = os.stat(cur)
    return (st.st_dev, st.st_ino, tuple(reversed(parts_after)))


def assert_distinct_physical_files(paths) -> list[str]:
    """Validate that paired vault paths refer to distinct physical files."""
    path_list = [str(p) for p in paths]
    seen_keys: list[str] = []
    seen_identities: list[tuple[int, int, tuple[str, ...]]] = []
    seen_existing: list[str] = []
    for p in path_list:
        key = _lease_key(p)
        if key in seen_keys:
            raise ValueError("Paired vault paths must refer to distinct physical files")
        if os.path.exists(p):
            for ex in seen_existing:
                try:
                    if os.path.samefile(p, ex):
                        raise ValueError("Paired vault paths must refer to distinct physical files")
                except FileNotFoundError:
                    pass
            seen_existing.append(p)
        ident = _path_identity_key(p)
        if ident in seen_identities:
            raise ValueError("Paired vault paths must refer to distinct physical files")
        seen_keys.append(key)
        seen_identities.append(ident)
    return path_list


def _thread_held_keys() -> set[str]:
    keys = getattr(_STORE_OWNER, "keys", None)
    if keys is None:
        keys = set()
        _STORE_OWNER.keys = keys
    return keys


@contextmanager
def _acquire_store_mutex(key: str, deadline: float | None = None):
    with _STORE_MUTEX_MAP_LOCK:
        entry = _STORE_MUTEXES.get(key)
        if entry is None:
            entry = [threading.RLock(), 0]
            _STORE_MUTEXES[key] = entry
        entry[1] += 1
        mutex = entry[0]
    acquired = False
    try:
        if deadline is None:
            mutex.acquire()
            acquired = True
        else:
            acquired = mutex.acquire(timeout=max(0.0, deadline - time.monotonic()))
            if not acquired:
                raise StoreLeaseTimeout()
        yield
    finally:
        if acquired:
            mutex.release()
        with _STORE_MUTEX_MAP_LOCK:
            entry[1] -= 1
            if entry[1] == 0 and _STORE_MUTEXES.get(key) is entry:
                del _STORE_MUTEXES[key]


@contextmanager
def _store_lease_once(path, deadline: float | None = None):
    key = _lease_key(path)
    with _acquire_store_mutex(key, deadline):
        held = _thread_held_keys()
        if key in held:
            yield
        else:
            with profile_lease(path):
                held.add(key)
                try:
                    yield
                finally:
                    held.discard(key)


@contextmanager
def store_lease(path, *, timeout: float = 0):
    with (
        _retry_lease(lambda deadline: _store_lease_once(path, deadline), timeout, StoreLeaseTimeout)
        if timeout
        else _store_lease_once(path)
    ):
        yield


@contextmanager
def _multi_store_lease_once(sorted_items: list[tuple[str, str]], deadline: float | None = None):
    with ExitStack() as stack:
        for key, _ in sorted_items:
            stack.enter_context(_acquire_store_mutex(key, deadline))
        held = _thread_held_keys()
        for key, p in sorted_items:
            if key in held:
                continue
            stack.enter_context(profile_lease(p))
            held.add(key)
            stack.callback(held.discard, key)
        yield


@contextmanager
def multi_store_lease(paths, *, timeout: float = 0):
    """Acquire leases for multiple distinct physical files in deterministic sorted order."""
    path_list = assert_distinct_physical_files(paths)
    sorted_items = sorted(((_lease_key(p), p) for p in path_list), key=lambda item: item[0])
    with (
        _retry_lease(
            lambda deadline: _multi_store_lease_once(sorted_items, deadline),
            timeout,
            StoreLeaseTimeout,
        )
        if timeout
        else _multi_store_lease_once(sorted_items)
    ):
        yield


_SEQ_MUTEX = threading.Lock()


def next_store_generation(store_path, *, minimum: int = 0, timeout: float = 2.0) -> int:
    """Allocate a strictly increasing generation across processes for `store_path`."""
    seq_path = _lease_file(store_path).with_suffix(".seq")
    deadline = time.monotonic() + max(0.0, timeout)
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not _SEQ_MUTEX.acquire(timeout=remaining):
        raise StoreLeaseTimeout(f"Timed out waiting for sequence mutex for {store_path}")
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StoreLeaseTimeout(f"Timed out waiting for sequence lease for {store_path}")
        with _retry_lease(lambda _: profile_lease(seq_path), remaining, StoreLeaseTimeout):
            fd = os.open(
                seq_path,
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                raw = os.read(fd, 64).decode("ascii", errors="ignore").strip()
                try:
                    current = max(0, int(raw)) if raw else 0
                except ValueError:
                    current = 0
                nxt = max(current, minimum, 0) + 1
                data = f"{nxt}\n".encode("ascii")
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, data)
                os.ftruncate(fd, len(data))
                return nxt
            finally:
                os.close(fd)
    finally:
        _SEQ_MUTEX.release()
