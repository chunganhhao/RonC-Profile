"""Persistent store and process supervisor for built-in VPN tunnels.

Supports:
- Cloudflare WARP via pinned `usque` (shared loopback HTTP CONNECT proxy)
- Per-profile WireGuard `.conf` via pinned `wireproxy` (isolated loopback HTTP CONNECT proxy)
"""

from __future__ import annotations

import atexit
import collections
import contextlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import string
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import weakref
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ...core.logging import get_logger
from ..browser.lease import multi_store_lease, replace_file, store_lease
from .binaries import binary_status, tunnel_home
from .errors import (
    TunnelBinaryNotInstalledError,
    TunnelConflictError,
    TunnelError,
    TunnelNotFoundError,
    TunnelStoreError,
)
from .wireguard import (
    extract_public_metadata,
    parse_wireguard_conf,
    render_sanitized_wg_conf,
    render_wireproxy_runtime_conf,
)

if TYPE_CHECKING:
    from ...interfaces.protocols import IProfileManager

logger = get_logger("tunnels.manager")

WARP_TUNNEL_ID = "warp"
_WG_ID_RE = re.compile(r"^wg_[0-9a-f]{10}$")
_DELETING_CONF_RE = re.compile(r"^\.deleting_(wg_[0-9a-f]{10})_[0-9a-f]+\.conf$")
_RUNTIME_CONF_RE = re.compile(r"^wp_([0-9a-f]{12})_[0-9a-f]+\.conf$")
_RUNTIME_STAGING_RE = re.compile(r"^\.tmp_([0-9a-f]{12})_[^/\\]+\.part$")
_WIN32_CREATE_SUSPENDED = 0x00000004
_SAFE_ENV_KEYS = (
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "LANG",
    "LC_ALL",
)
_WARP_START_TIMEOUT = 10.0
_WIREPROXY_START_TIMEOUT = 6.0
_WARP_REGISTER_TIMEOUT = 30.0
_STOP_TIMEOUT = 3.0
_PIPE_LINE_LIMIT = 1024
_CREDS_ALPHABET = string.ascii_letters + string.digits
_POSIX_WATCHDOG = (
    "exec 3<&0\n"
    '_wd_u="${_RONC_WD_U-}"\n'
    '_wd_w="${_RONC_WD_W-}"\n'
    "unset _RONC_WD_U _RONC_WD_W\n"
    'if [ -n "$_wd_u" ] || [ -n "$_wd_w" ]; then\n'
    '  "$@" -u "$_wd_u" -w "$_wd_w" </dev/null 3<&- &\n'
    "else\n"
    '  "$@" </dev/null 3<&- &\n'
    "fi\n"
    "child=$!\n"
    "(\n"
    "  cat <&3 >/dev/null 2>&1\n"
    '  kill -TERM "$child" 2>/dev/null || true\n'
    "  i=0\n"
    '  while [ "$i" -lt 10 ] && kill -0 "$child" 2>/dev/null; do\n'
    "    sleep 0.1 2>/dev/null || sleep 1\n"
    "    i=$((i + 1))\n"
    "  done\n"
    '  kill -KILL "$child" 2>/dev/null || true\n'
    ") >/dev/null 2>&1 &\n"
    "watcher=$!\n"
    "exec 3<&-\n"
    'trap \'kill -TERM "$child" "$watcher" 2>/dev/null || true; '
    'wait "$child" 2>/dev/null || true; exit 143\' TERM INT HUP\n'
    'wait "$child"\n'
    "rc=$?\n"
    'kill -TERM "$watcher" 2>/dev/null || true\n'
    'exit "$rc"\n'
)
_WIN32_JOB_LOCK = threading.Lock()
_WIN32_JOB_HANDLE: Any = None


def _ensure_win32_job_object() -> Any:
    """Create a process-wide Win32 Job Object with KILL_ON_JOB_CLOSE (idempotent)."""
    global _WIN32_JOB_HANDLE
    if sys.platform != "win32":
        return None
    with _WIN32_JOB_LOCK:
        if _WIN32_JOB_HANDLE is not None:
            return _WIN32_JOB_HANDLE
        import ctypes
        from ctypes import wintypes

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000; ExtendedLimitInformation class = 9.
        info.BasicLimitInformation.LimitFlags = 0x2000
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle(job)
            return None
        _WIN32_JOB_HANDLE = job
        return _WIN32_JOB_HANDLE


def _assign_win32_job(proc: subprocess.Popen) -> None:
    if sys.platform != "win32":
        return
    job = _ensure_win32_job_object()
    if not job:
        raise TunnelError("Failed to create Windows Job Object for tunnel supervision")
    raw_handle = getattr(proc, "_handle", None)
    if not raw_handle:
        raise TunnelError("Windows subprocess handle unavailable for tunnel supervision")
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        ok = kernel32.AssignProcessToJobObject(job, wintypes.HANDLE(int(raw_handle)))
        if not ok:
            err = ctypes.get_last_error()
            raise TunnelError(
                f"Failed to attach tunnel daemon to Windows Job Object (winerr={err})"
            )
    except (OSError, ValueError) as exc:
        raise TunnelError(f"Failed to attach tunnel daemon to Windows Job Object: {exc}") from exc


def _resume_win32_process(proc: subprocess.Popen) -> None:
    if sys.platform != "win32":
        return
    raw_handle = getattr(proc, "_handle", None)
    if not raw_handle:
        raise TunnelError("Windows subprocess handle unavailable for resume")
    try:
        import ctypes
        from ctypes import wintypes

        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        ntdll.NtResumeProcess.restype = ctypes.c_long
        status = int(ntdll.NtResumeProcess(wintypes.HANDLE(int(raw_handle))))
        if status != 0:
            raise TunnelError(
                f"Failed to resume supervised tunnel daemon (ntstatus=0x{status & 0xFFFFFFFF:08x})"
            )
    except TunnelError:
        raise
    except (OSError, ValueError) as exc:
        raise TunnelError(f"Failed to resume supervised tunnel daemon: {exc}") from exc


def _spawn_supervised(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    secret_args: list[str] | None = None,
) -> subprocess.Popen:
    """Spawn a tunnel daemon tied to the parent process lifetime."""
    if os.name != "nt":
        sh_bin = shutil.which("sh") or "/bin/sh"
        spawn_env = env
        spawn_cmd = list(cmd)
        if secret_args:
            if len(secret_args) == 4 and secret_args[0] == "-u" and secret_args[2] == "-w":
                spawn_env = {**env, "_RONC_WD_U": secret_args[1], "_RONC_WD_W": secret_args[3]}
            else:
                spawn_cmd.extend(secret_args)
        return subprocess.Popen(
            [sh_bin, "-c", _POSIX_WATCHDOG, "_", *spawn_cmd],
            cwd=str(cwd),
            env=spawn_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    if not _ensure_win32_job_object():
        raise TunnelError("Failed to create Windows Job Object for tunnel supervision")
    full_cmd = [*cmd, *secret_args] if secret_args else list(cmd)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | _WIN32_CREATE_SUSPENDED
    proc = subprocess.Popen(
        full_cmd,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=creationflags,
    )
    try:
        _assign_win32_job(proc)
        _resume_win32_process(proc)
    except Exception:
        _terminate_proc(proc, "supervised-init")
        raise
    return proc


def _try_lock_exclusive_fd(fd: int) -> bool:
    """Attempt a non-blocking exclusive OS lock on `fd`."""
    try:
        if os.name == "nt":
            import msvcrt

            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            os.lseek(fd, 0, 0)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except (BlockingIOError, PermissionError, OSError):
        return False


def _unlock_fd(fd: int) -> None:
    with contextlib.suppress(OSError):
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, 0)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)


def _shutdown_weak(ref: weakref.ReferenceType[TunnelManager]) -> None:
    mgr = ref()
    if mgr is not None:
        with contextlib.suppress(Exception):
            mgr.shutdown_all()


def _random_cred(length: int = 20) -> str:
    return "".join(secrets.choice(_CREDS_ALPHABET) for _ in range(length))


def _resolve_profiles_file(pm: Any) -> str | None:
    raw = getattr(pm, "profiles_file", None)
    return os.fspath(raw) if isinstance(raw, (str, os.PathLike)) else None


def _tunnel_store_lease_ctx(profiles_file: str | None, store_file: Path, *, timeout: float = 2.0):
    if profiles_file is not None:
        return multi_store_lease([profiles_file, str(store_file)], timeout=timeout)
    return store_lease(str(store_file), timeout=timeout)


def _pick_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _scrubbed_env(home_dir: Path) -> dict[str, str]:
    """Pass only minimal OS environment variables; never leak API/GitHub tokens."""
    env = {k: os.environ[k] for k in _SAFE_ENV_KEYS if k in os.environ}
    home_str = str(home_dir)
    env["HOME"] = home_str
    if os.name == "nt":
        env["USERPROFILE"] = home_str
    return env


def _chmod_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)


def _atomic_write_private(
    path: Path, data: bytes, *, mode: int = 0o600, tmp_prefix: str = ".tmp_"
) -> None:
    _chmod_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=tmp_prefix, suffix=".part")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(tmp_name, mode)
        replace_file(tmp_name, str(path))
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(path, mode)
    except Exception:
        with contextlib.suppress(OSError):
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        raise


def _is_valid_wg_record(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    tid = item.get("id")
    if not isinstance(tid, str) or not _WG_ID_RE.match(tid):
        return False
    for key in ("name", "endpoint", "address", "dns"):
        val = item.get(key)
        if val is not None and not isinstance(val, str):
            return False
    mtu = item.get("mtu")
    if mtu is not None and (not isinstance(mtu, int) or isinstance(mtu, bool)):
        return False
    peer_count = item.get("peer_count")
    if peer_count is not None and (
        not isinstance(peer_count, int) or isinstance(peer_count, bool) or peer_count < 1
    ):
        return False
    warnings = item.get("warnings")
    if warnings is not None and (
        not isinstance(warnings, list) or not all(isinstance(w, str) for w in warnings)
    ):
        return False
    pending_delete = item.get("pending_delete")
    if pending_delete is not None and not isinstance(pending_delete, bool):
        return False
    created_at = item.get("created_at")
    return created_at is None or (
        isinstance(created_at, (int, float))
        and not isinstance(created_at, bool)
        and math.isfinite(created_at)
    )


def _sanitize_name(name: str) -> str:
    if not isinstance(name, str):
        raise TunnelError("Tunnel name must be text")
    cleaned = name.strip()
    if not cleaned:
        raise TunnelError("Tunnel name cannot be empty")
    if len(cleaned) > 64:
        raise TunnelError("Tunnel name must be at most 64 characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise TunnelError("Tunnel name contains invalid control characters")
    return cleaned


def _close_proc_pipes(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    for attr in ("stdin", "stdout"):
        stream = getattr(proc, attr, None)
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()


def _terminate_proc(proc: subprocess.Popen, label: str, timeout: float = _STOP_TIMEOUT) -> None:
    stdin = getattr(proc, "stdin", None)
    if stdin is not None:
        with contextlib.suppress(OSError):
            stdin.close()
    try:
        if proc.poll() is not None:
            return
        if os.name != "nt":
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                with contextlib.suppress(OSError):
                    proc.terminate()
        else:
            with contextlib.suppress(OSError):
                proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            logger.warning("Force-killing tunnel process %s (pid=%s)", label, proc.pid)
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    with contextlib.suppress(OSError):
                        proc.kill()
            else:
                with contextlib.suppress(OSError):
                    proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=2.0)
    finally:
        stdout = getattr(proc, "stdout", None)
        if stdout is not None:
            with contextlib.suppress(OSError):
                stdout.close()


def _start_pipe_drainer(proc: subprocess.Popen, label: str) -> collections.deque[str]:
    """Continuously drain proc.stdout on a daemon thread with bounded per-line reads."""
    lines: collections.deque[str] = collections.deque(maxlen=30)
    stream = proc.stdout
    if stream is None:
        return lines

    def _drain() -> None:
        try:
            while True:
                raw = stream.readline(_PIPE_LINE_LIMIT)
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
                cleaned = " ".join(text.split())
                if cleaned:
                    lines.append(cleaned)
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                stream.close()

    threading.Thread(target=_drain, name=f"ronc-tunnel-log-{label}", daemon=True).start()
    return lines


def _wait_for_tcp(
    port: int,
    proc: subprocess.Popen,
    timeout: float,
    log_tail: collections.deque[str] | None = None,
) -> tuple[bool, str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            # Give the drainer thread a brief moment to capture the final output line.
            time.sleep(0.05)
            tail = " ".join(log_tail)[-400:] if log_tail else ""
            return False, f"Process exited with code {rc}" + (f": {tail}" if tail else "")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return True, ""
        except OSError:
            time.sleep(0.08)
    return False, f"Timed out after {timeout:.0f}s waiting for 127.0.0.1:{port}"


@dataclass
class _RunningLease:
    tunnel_id: str
    port: int
    username: str
    password: str
    proc: subprocess.Popen
    runtime_conf: Path | None = None
    owner_token: str | None = None

    @property
    def proxy_url(self) -> str:
        return f"http://{self.username}:{self.password}@127.0.0.1:{self.port}"

    @property
    def masked_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def is_alive(self) -> bool:
        return self.proc.poll() is None


class TunnelManager:
    """Manages saved WireGuard configs, Cloudflare WARP daemon, and per-profile leases."""

    def __init__(self, home: Path | None = None) -> None:
        self._home_dir = (Path(home) if home is not None else tunnel_home()).resolve()
        self._lock = threading.RLock()
        self._warp: _RunningLease | None = None
        self._warp_starting = False
        self._warp_active_owners: dict[str, str | None] = {}
        self._warp_last_error: str | None = None
        self._profile_leases: dict[str, _RunningLease] = {}
        self._probe_leases: dict[str, _RunningLease] = {}
        self._owned_runtime_files: set[Path] = set()
        self._starting_tunnels: dict[str, int] = {}
        self._shutdown_epoch = 0
        self._deferred_warp_shutdown = False
        self._deferred_lock_release = False
        self._manager_id = uuid.uuid4().hex[:12]
        self._runtime_mgr_lock_fd: int | None = None
        if self.runtime_dir.is_dir():
            with contextlib.suppress(Exception):
                self._reclaim_abandoned_runtime_files()
        with contextlib.suppress(Exception):
            self._recover_pending_deletes()
        atexit.register(_shutdown_weak, weakref.ref(self))

    @property
    def home_dir(self) -> Path:
        return self._home_dir

    @property
    def store_file(self) -> Path:
        return self.home_dir / "tunnels.json"

    @property
    def wireguard_dir(self) -> Path:
        return self.home_dir / "wireguard"

    @property
    def runtime_dir(self) -> Path:
        return self.home_dir / "runtime"

    @property
    def warp_dir(self) -> Path:
        return self.home_dir / "warp"

    @property
    def warp_config_file(self) -> Path:
        return self.warp_dir / "config.json"

    def _wg_conf_path(self, tunnel_id: str) -> Path:
        if not _WG_ID_RE.match(tunnel_id):
            raise TunnelNotFoundError(f"Invalid WireGuard tunnel ID: {tunnel_id!r}")
        return self.wireguard_dir / f"{tunnel_id}.conf"

    def _unlink_runtime_file(self, path: Path | None) -> bool:
        if path is None:
            return True
        try:
            path.unlink(missing_ok=True)
        except OSError:
            return False
        with self._lock:
            self._owned_runtime_files.discard(path)
        return True

    def _runtime_mgr_lock_path(self, mgr_id: str | None = None) -> Path:
        return self.runtime_dir / f".mgr_{mgr_id or self._manager_id}.lock"

    def _ensure_runtime_mgr_lock(self) -> None:
        with self._lock:
            if self._runtime_mgr_lock_fd is not None:
                return
            _chmod_private_dir(self.runtime_dir)
            lock_path = self._runtime_mgr_lock_path()
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(lock_path, flags, 0o600)
            if not _try_lock_exclusive_fd(fd):
                os.close(fd)
                raise TunnelError("Failed to acquire tunnel manager runtime lock")
            self._runtime_mgr_lock_fd = fd

    def _release_runtime_mgr_lock(self) -> None:
        with self._lock:
            fd = self._runtime_mgr_lock_fd
            self._runtime_mgr_lock_fd = None
        if fd is not None:
            _unlock_fd(fd)
            with contextlib.suppress(OSError):
                os.close(fd)
            with contextlib.suppress(OSError):
                self._runtime_mgr_lock_path().unlink(missing_ok=True)

    def _reclaim_abandoned_runtime_files(self) -> None:
        """Reclaim WireGuard runtime configs left behind by crashed managers (lock-verified)."""
        rdir = self.runtime_dir
        if not rdir.is_dir() or rdir.is_symlink():
            return
        grouped: dict[str, list[Path]] = {}
        try:
            with os.scandir(rdir) as entries:
                for entry in entries:
                    match = _RUNTIME_CONF_RE.fullmatch(entry.name) or _RUNTIME_STAGING_RE.fullmatch(
                        entry.name
                    )
                    if not match:
                        continue
                    if entry.is_symlink():
                        continue
                    mgr_id = match.group(1)
                    if mgr_id == self._manager_id:
                        continue
                    grouped.setdefault(mgr_id, []).append(rdir / entry.name)
        except OSError:
            return
        for mgr_id, paths in grouped.items():
            lock_path = self._runtime_mgr_lock_path(mgr_id)
            fd: int | None = None
            try:
                flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(lock_path, flags, 0o600)
            except OSError:
                continue
            try:
                if not _try_lock_exclusive_fd(fd):
                    continue
                for conf_path in paths:
                    with contextlib.suppress(OSError):
                        if not conf_path.is_symlink():
                            conf_path.unlink(missing_ok=True)
                _unlock_fd(fd)
                os.close(fd)
                fd = None
                with contextlib.suppress(OSError):
                    lock_path.unlink(missing_ok=True)
            finally:
                if fd is not None:
                    with contextlib.suppress(OSError):
                        os.close(fd)

    def _load_records(self, *, strict: bool = False) -> list[dict[str, Any]]:
        path = self.store_file
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return []
        except OSError as exc:
            logger.error("Failed to stat tunnels store %s: %s", path, exc)
            if strict:
                raise TunnelStoreError(f"Failed to stat tunnels inventory: {exc}") from exc
            return []
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            if strict:
                raise TunnelStoreError(f"Tunnels store is not a regular file: {path}")
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.error("Failed to read tunnels store %s: %s", path, exc)
            if strict:
                raise TunnelStoreError(f"Failed to read tunnels inventory: {exc}") from exc
            return []
        if not isinstance(raw, dict):
            if strict:
                raise TunnelStoreError("Tunnels inventory has invalid root structure")
            return []
        items = raw.get("wireguard")
        if items is None:
            if strict:
                raise TunnelStoreError("Tunnels inventory is missing 'wireguard' list")
            return []
        if not isinstance(items, list):
            if strict:
                raise TunnelStoreError("Tunnels inventory 'wireguard' field must be a list")
            return []
        valid: list[dict[str, Any]] = []
        for item in items:
            if _is_valid_wg_record(item):
                valid.append(item)
            elif strict:
                raise TunnelStoreError("Tunnels inventory contains an invalid WireGuard record")
        return valid

    def _save_records(self, records: list[dict[str, Any]]) -> None:
        payload = json.dumps({"wireguard": records}, indent=2, ensure_ascii=False).encode("utf-8")
        _atomic_write_private(self.store_file, payload, mode=0o600)

    def _usage_map(self, pm: IProfileManager | None) -> dict[str, list[str]]:
        usage: dict[str, list[str]] = {}
        if pm is None:
            return usage
        with contextlib.suppress(Exception):
            for prof in pm.list_profiles():
                tid = getattr(prof, "tunnel_id", None)
                if tid:
                    usage.setdefault(tid, []).append(prof.name)
        return usage

    def _require_binary(self, tool: str) -> Path:
        status = binary_status(tool, home=self.home_dir)
        if not status["supported"]:
            raise TunnelError(f"{tool} is not supported on platform '{status['platform']}'")
        if not status["installed"] or not status["path"]:
            reason = status.get("verification_error")
            if reason:
                raise TunnelBinaryNotInstalledError(
                    f"{tool} v{status['version']} failed verification ({reason}). Reinstall it from VPN Tunnels."
                )
            raise TunnelBinaryNotInstalledError(
                f"{tool} v{status['version']} is not installed yet. Install it from VPN Tunnels first."
            )
        if status.get("unmanaged"):
            logger.warning(
                "Using explicitly opted-in unmanaged tunnel binary %s v%s (%s)",
                tool,
                status["version"],
                status.get("verification_error") or "unverified",
            )
        return Path(status["path"])

    def has_tunnel(self, tunnel_id: str) -> bool:
        if tunnel_id == WARP_TUNNEL_ID:
            return True
        if not _WG_ID_RE.match(tunnel_id):
            return False
        with self._lock:
            return self._wg_conf_path(tunnel_id).is_file() and any(
                rec.get("id") == tunnel_id and not rec.get("pending_delete")
                for rec in self._load_records()
            )

    def get_tunnel(self, tunnel_id: str) -> dict[str, Any] | None:
        if tunnel_id == WARP_TUNNEL_ID:
            return self.warp_status()
        for rec in self._load_records():
            if rec.get("id") == tunnel_id:
                return dict(rec)
        return None

    def list_tunnels(self, pm: IProfileManager | None = None) -> list[dict[str, Any]]:
        usage = self._usage_map(pm)
        dead_leases: list[_RunningLease] = []
        with self._lock:
            active_by_tunnel: dict[str, list[str]] = {}
            for pname, lease in list(self._profile_leases.items()):
                if lease.is_alive():
                    active_by_tunnel.setdefault(lease.tunnel_id, []).append(pname)
                else:
                    popped = self._cleanup_lease_unlocked(pname)
                    if popped is not None:
                        dead_leases.append(popped)
            records = self._load_records()
        for dead in dead_leases:
            _close_proc_pipes(dead.proc)
            self._unlink_runtime_file(dead.runtime_conf)
        out: list[dict[str, Any]] = []
        for rec in records:
            tid = str(rec["id"])
            assigned = sorted(usage.get(tid, []))
            active = sorted(active_by_tunnel.get(tid, []))
            out.append(
                {
                    "id": tid,
                    "type": "wireguard",
                    "name": str(rec.get("name") or tid),
                    "endpoint": str(rec.get("endpoint") or ""),
                    "address": str(rec.get("address") or ""),
                    "dns": str(rec.get("dns") or ""),
                    "mtu": rec.get("mtu"),
                    "peer_count": int(rec.get("peer_count") or 1),
                    "warnings": list(rec.get("warnings") or []),
                    "created_at": float(rec.get("created_at") or 0.0),
                    "conf_present": self._wg_conf_path(tid).is_file(),
                    "pending_delete": bool(rec.get("pending_delete")),
                    "assigned_profiles": assigned,
                    "assigned_count": len(assigned),
                    "active_profiles": active,
                    "active_count": len(active),
                }
            )
        return out

    def import_wireguard(self, name: str, config_text: str) -> dict[str, Any]:
        clean_name = _sanitize_name(name)
        cfg = parse_wireguard_conf(config_text)
        sanitized = render_sanitized_wg_conf(cfg).encode("utf-8")
        meta = extract_public_metadata(cfg)
        tunnel_id = f"wg_{uuid.uuid4().hex[:10]}"
        conf_path = self._wg_conf_path(tunnel_id)
        record = {
            "id": tunnel_id,
            "type": "wireguard",
            "name": clean_name,
            "endpoint": meta["endpoint"],
            "address": meta["address"],
            "dns": meta["dns"],
            "mtu": meta["mtu"],
            "peer_count": meta["peer_count"],
            "warnings": meta["warnings"],
            "created_at": time.time(),
        }
        with self._lock, store_lease(str(self.store_file)):
            records = self._load_records(strict=True)
            try:
                _atomic_write_private(conf_path, sanitized, mode=0o600)
            except OSError as exc:
                raise TunnelStoreError(f"Failed to write WireGuard config: {exc}") from exc
            try:
                records.append(record)
                self._save_records(records)
            except OSError as exc:
                with contextlib.suppress(OSError):
                    conf_path.unlink(missing_ok=True)
                raise TunnelStoreError(f"Failed to save tunnels inventory: {exc}") from exc
            except Exception:
                with contextlib.suppress(OSError):
                    conf_path.unlink(missing_ok=True)
                raise
        return {
            **record,
            "conf_present": True,
            "assigned_profiles": [],
            "assigned_count": 0,
            "active_profiles": [],
            "active_count": 0,
        }

    def _assigned_profiles_fresh(self, tunnel_id: str, pm: IProfileManager | None) -> list[str]:
        profiles_file = _resolve_profiles_file(pm)
        if profiles_file is not None and os.path.lexists(profiles_file):
            try:
                st = os.lstat(profiles_file)
            except FileNotFoundError:
                return []
            except OSError as exc:
                raise TunnelStoreError(f"Failed to stat profiles store: {exc}") from exc
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise TunnelStoreError("Profiles store is not a regular file")
            try:
                raw = json.loads(Path(profiles_file).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise TunnelStoreError(f"Failed to read profiles store: {exc}") from exc
            if not isinstance(raw, dict):
                raise TunnelStoreError("Profiles store has invalid root structure")
            return sorted(
                name
                for name, row in raw.items()
                if isinstance(name, str)
                and isinstance(row, dict)
                and row.get("tunnel_id") == tunnel_id
            )
        if pm is None:
            return []
        return sorted(
            prof.name
            for prof in list(pm.list_profiles())
            if getattr(prof, "tunnel_id", None) == tunnel_id
        )

    def _recover_pending_deletes(self) -> None:
        has_store = self.store_file.is_file()
        has_deleting = (
            self.wireguard_dir.is_dir()
            and not self.wireguard_dir.is_symlink()
            and any(self.wireguard_dir.glob(".deleting_*.conf"))
        )
        if not has_store and not has_deleting:
            return
        with store_lease(str(self.store_file), timeout=0.05):
            try:
                records = self._load_records(strict=True)
            except TunnelStoreError:
                return
            known_ids = {str(rec["id"]) for rec in records if isinstance(rec, dict) and "id" in rec}
            kept_records: list[dict[str, Any]] = []
            for rec in records:
                if not rec.get("pending_delete"):
                    kept_records.append(rec)
                    continue
                tid = str(rec.get("id") or "")
                if not _WG_ID_RE.match(tid):
                    kept_records.append(rec)
                    continue
                conf_path = self._wg_conf_path(tid)
                unlink_failed = False
                if conf_path.exists() or conf_path.is_symlink():
                    try:
                        conf_path.unlink(missing_ok=True)
                    except OSError:
                        unlink_failed = True
                if self.wireguard_dir.is_dir() and not self.wireguard_dir.is_symlink():
                    for path in self.wireguard_dir.glob(f".deleting_{tid}_*.conf"):
                        if path.is_symlink():
                            continue
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            unlink_failed = True
                still_has_conf = conf_path.exists() or conf_path.is_symlink()
                still_has_staged = (
                    self.wireguard_dir.is_dir()
                    and not self.wireguard_dir.is_symlink()
                    and any(
                        not p.is_symlink()
                        for p in self.wireguard_dir.glob(f".deleting_{tid}_*.conf")
                    )
                )
                if unlink_failed or still_has_conf or still_has_staged:
                    kept_records.append(rec)
            if self.wireguard_dir.is_dir() and not self.wireguard_dir.is_symlink():
                for path in self.wireguard_dir.iterdir():
                    if path.is_symlink():
                        continue
                    match = _DELETING_CONF_RE.match(path.name)
                    if match and match.group(1) not in known_ids:
                        with contextlib.suppress(OSError):
                            path.unlink(missing_ok=True)
            if kept_records != records:
                with contextlib.suppress(OSError):
                    self._save_records(kept_records)

    def delete_wireguard(self, tunnel_id: str, pm: IProfileManager | None = None) -> dict[str, Any]:
        if not _WG_ID_RE.match(tunnel_id):
            raise TunnelNotFoundError(f"WireGuard tunnel '{tunnel_id}' not found")
        # Strict lock order: pm._lock (outer) -> self._lock (inner) -> multi_store_lease (sorted).
        pm_lock = getattr(pm, "_lock", None) or contextlib.nullcontext()
        profiles_file = _resolve_profiles_file(pm)
        with pm_lock, self._lock:
            if self._starting_tunnels.get(tunnel_id, 0) > 0:
                raise TunnelConflictError(
                    "Wait for the profile starting with this tunnel before deleting"
                )
            active_profiles = [
                pname
                for pname, lease in self._profile_leases.items()
                if lease.tunnel_id == tunnel_id and lease.is_alive()
            ]
            if active_profiles:
                raise TunnelConflictError(
                    f"Stop running profile(s) using this tunnel before deleting: {', '.join(sorted(active_profiles))}"
                )
            active_probes = [
                pkey
                for pkey, lease in self._probe_leases.items()
                if lease.tunnel_id == tunnel_id and lease.is_alive()
            ]
            if active_probes:
                raise TunnelConflictError(
                    "Wait for the active tunnel test to finish before deleting"
                )
            with _tunnel_store_lease_ctx(profiles_file, self.store_file, timeout=2.0):
                assigned = self._assigned_profiles_fresh(tunnel_id, pm)
                records = self._load_records(strict=True)
                remaining = [rec for rec in records if rec.get("id") != tunnel_id]
                if len(remaining) == len(records):
                    raise TunnelNotFoundError(f"WireGuard tunnel '{tunnel_id}' not found")
                if assigned:
                    raise TunnelConflictError(
                        f"Unassign profile(s) using this tunnel before deleting: {', '.join(assigned)}"
                    )
                with contextlib.suppress(Exception):
                    self._reclaim_abandoned_runtime_files()
                # Phase 1: durably record delete intent BEFORE touching key files.
                marked = [
                    {**rec, "pending_delete": True} if rec.get("id") == tunnel_id else rec
                    for rec in records
                ]
                try:
                    self._save_records(marked)
                except OSError as exc:
                    raise TunnelStoreError(f"Failed to save tunnels inventory: {exc}") from exc
                # Phase 2: stage and unlink all key files for tunnel_id.
                conf_path = self._wg_conf_path(tunnel_id)
                staged_files: list[Path] = []
                if self.wireguard_dir.is_dir() and not self.wireguard_dir.is_symlink():
                    staged_files = [
                        p
                        for p in self.wireguard_dir.glob(f".deleting_{tunnel_id}_*.conf")
                        if not p.is_symlink()
                    ]
                if conf_path.exists() or conf_path.is_symlink():
                    staged_path = conf_path.with_name(
                        f".deleting_{tunnel_id}_{uuid.uuid4().hex[:8]}.conf"
                    )
                    try:
                        replace_file(str(conf_path), str(staged_path))
                    except OSError as exc:
                        raise TunnelStoreError(
                            f"Failed to stage WireGuard config for deletion: {exc}"
                        ) from exc
                    staged_files.append(staged_path)
                unlink_error: OSError | None = None
                for target in staged_files:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError as exc:
                        if unlink_error is None:
                            unlink_error = exc
                if unlink_error is not None:
                    raise TunnelStoreError(
                        f"Failed to remove WireGuard config file for '{tunnel_id}': {unlink_error}"
                    ) from unlink_error
                # Phase 3: drop inventory entry ONLY after all key files are deleted.
                try:
                    self._save_records(remaining)
                except OSError as exc:
                    raise TunnelStoreError(f"Failed to save tunnels inventory: {exc}") from exc
        return {"deleted": tunnel_id, "unbound_profiles": []}

    def warp_status(self, pm: IProfileManager | None = None) -> dict[str, Any]:
        usage = self._usage_map(pm)
        b_status = binary_status("usque", home=self.home_dir)
        dead_warp: _RunningLease | None = None
        with self._lock:
            running = self._warp is not None and self._warp.is_alive()
            if self._warp is not None and not running:
                dead_warp = self._warp
                self._warp = None
                self._warp_active_owners.clear()
            masked = self._warp.masked_url if running and self._warp is not None else None
            active = sorted(self._warp_active_owners) if running else []
            last_error = self._warp_last_error
        if dead_warp is not None:
            _close_proc_pipes(dead_warp.proc)
        assigned = sorted(usage.get(WARP_TUNNEL_ID, []))
        return {
            "id": WARP_TUNNEL_ID,
            "type": "warp",
            "name": "Cloudflare WARP",
            "installed": b_status["installed"],
            "verified_receipt": b_status["verified_receipt"],
            "unmanaged": b_status["unmanaged"],
            "supported": b_status["supported"],
            "version": b_status["version"],
            "enrolled": self.warp_config_file.is_file(),
            "running": running,
            "proxy_masked": masked,
            "assigned_profiles": assigned,
            "assigned_count": len(assigned),
            "active_profiles": active,
            "active_count": len(active),
            "last_error": last_error,
        }

    def start_warp(self, *, accept_tos: bool = False) -> dict[str, Any]:
        dead_warp: _RunningLease | None = None
        with self._lock:
            if self._warp is not None and self._warp.is_alive():
                return self.warp_status()
            if self._warp is not None:
                dead_warp = self._warp
                self._warp = None
                self._warp_active_owners.clear()
            if self._warp_starting:
                raise TunnelConflictError("Cloudflare WARP is already starting")
            usque_bin = self._require_binary("usque")
            cfg_path = self.warp_config_file
            needs_register = not cfg_path.is_file()
            if needs_register and accept_tos is not True:
                raise TunnelError(
                    "You must accept Cloudflare WARP Terms of Service before enrolling"
                )
            start_epoch = self._shutdown_epoch
            self._warp_starting = True
        if dead_warp is not None:
            _close_proc_pipes(dead_warp.proc)

        proc_live: subprocess.Popen | None = None
        try:
            _chmod_private_dir(self.warp_dir)
            env = _scrubbed_env(self.warp_dir)

            if needs_register:
                reg_cmd = [str(usque_bin), "-c", str(cfg_path), "register", "--accept-tos"]
                try:
                    proc = subprocess.run(
                        reg_cmd,
                        cwd=str(self.warp_dir),
                        env=env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=_WARP_REGISTER_TIMEOUT,
                    )
                except subprocess.TimeoutExpired as exc:
                    with self._lock:
                        self._warp_last_error = "Cloudflare WARP registration timed out"
                    raise TunnelError("Cloudflare WARP registration timed out") from exc
                except OSError as exc:
                    msg = f"Failed to run usque register: {exc}"
                    with self._lock:
                        self._warp_last_error = msg
                    raise TunnelError(msg) from exc
                if proc.returncode != 0 or not cfg_path.is_file():
                    detail = " ".join((proc.stderr or proc.stdout or "").split())[-300:]
                    msg = f"WARP registration failed (exit {proc.returncode})" + (
                        f": {detail}" if detail else ""
                    )
                    with self._lock:
                        self._warp_last_error = msg
                    raise TunnelError(msg)
                if os.name != "nt":
                    with contextlib.suppress(OSError):
                        os.chmod(cfg_path, 0o600)

            with self._lock:
                if self._shutdown_epoch != start_epoch:
                    raise TunnelError("Cloudflare WARP startup was cancelled by shutdown")

            port = _pick_loopback_port()
            user = _random_cred()
            password = _random_cred()
            cmd = [
                str(usque_bin),
                "-c",
                str(cfg_path),
                "http-proxy",
                "-b",
                "127.0.0.1",
                "-p",
                str(port),
                "--always-reconnect",
            ]
            # ponytail: temporary bypass pending upstream https://github.com/Diniboy1123/usque/blob/v5.0.0/cmd/httpproxy.go
            # Verified Diniboy1123/usque@v5.0.0 and main@671805c: http-proxy accepts proxy auth
            # strictly via -u/-w CLI flags (no config/env/stdin/Unix-socket auth support).
            try:
                proc_live = _spawn_supervised(
                    cmd,
                    cwd=self.warp_dir,
                    env=env,
                    secret_args=["-u", user, "-w", password],
                )
            except (OSError, TunnelError) as exc:
                msg = f"Failed to start usque: {exc}"
                with self._lock:
                    self._warp_last_error = msg
                raise TunnelError(msg) from exc

            log_tail = _start_pipe_drainer(proc_live, "usque")
            ok, err = _wait_for_tcp(port, proc_live, _WARP_START_TIMEOUT, log_tail=log_tail)
            if not ok:
                _terminate_proc(proc_live, "usque")
                proc_live = None
                msg = f"Cloudflare WARP failed to start: {err}"
                with self._lock:
                    self._warp_last_error = msg
                raise TunnelError(msg)

            with self._lock:
                if self._shutdown_epoch != start_epoch:
                    abort_proc = proc_live
                    proc_live = None
                else:
                    abort_proc = None
                    self._warp = _RunningLease(
                        tunnel_id=WARP_TUNNEL_ID,
                        port=port,
                        username=user,
                        password=password,
                        proc=proc_live,
                    )
                    self._deferred_warp_shutdown = False
                    proc_live = None
                    self._warp_last_error = None
            if abort_proc is not None:
                _terminate_proc(abort_proc, "usque")
                raise TunnelError("Cloudflare WARP startup was cancelled by shutdown")
            return self.warp_status()
        finally:
            if proc_live is not None:
                _terminate_proc(proc_live, "usque")
            with self._lock:
                self._warp_starting = False

    def stop_warp(self, *, force: bool = False) -> dict[str, Any]:
        dead_warp: _RunningLease | None = None
        with self._lock:
            if self._warp_starting:
                raise TunnelConflictError(
                    "Wait for Cloudflare WARP startup to finish before stopping"
                )
            if self._warp is not None and not self._warp.is_alive():
                dead_warp = self._warp
                self._warp = None
                self._warp_active_owners.clear()
            elif self._warp is None:
                return self.warp_status()
            elif self._warp_active_owners and not force:
                names = ", ".join(sorted(self._warp_active_owners))
                raise TunnelConflictError(
                    f"Stop running profile(s) using Cloudflare WARP before stopping it: {names}"
                )
            else:
                lease = self._warp
                self._warp = None
                self._warp_active_owners.clear()
                dead_warp = None
        if dead_warp is not None:
            _close_proc_pipes(dead_warp.proc)
            return self.warp_status()
        _terminate_proc(lease.proc, "usque")
        return self.warp_status()

    def get_warp_proxy_url(self) -> str:
        dead_warp: _RunningLease | None = None
        with self._lock:
            if self._warp is None or not self._warp.is_alive():
                dead_warp = self._warp
                self._warp = None
                self._warp_active_owners.clear()
            else:
                return self._warp.proxy_url
        if dead_warp is not None:
            _close_proc_pipes(dead_warp.proc)
        raise TunnelError("Cloudflare WARP is not running. Start WARP first.")

    def _cleanup_lease_unlocked(
        self, profile_name: str, *, owner_token: str | None = None
    ) -> _RunningLease | None:
        if profile_name in self._warp_active_owners and (
            owner_token is None or self._warp_active_owners[profile_name] == owner_token
        ):
            self._warp_active_owners.pop(profile_name, None)
        lease = self._profile_leases.get(profile_name)
        if lease is None:
            return None
        if owner_token is not None and lease.owner_token != owner_token:
            return None
        return self._profile_leases.pop(profile_name, None)

    def _start_wireproxy(
        self, tunnel_id: str, owner_key: str, *, owner_token: str | None = None
    ) -> _RunningLease:
        wireproxy_bin = self._require_binary("wireproxy")
        with self._lock:
            matched = next(
                (rec for rec in self._load_records() if rec.get("id") == tunnel_id), None
            )
        if matched is not None and matched.get("pending_delete"):
            raise TunnelNotFoundError(
                f"WireGuard tunnel '{tunnel_id}' has a pending deletion; delete it again to finish cleanup"
            )
        conf_path = self._wg_conf_path(tunnel_id)
        if not conf_path.is_file():
            raise TunnelNotFoundError(f"WireGuard tunnel '{tunnel_id}' config file is missing")
        raw_conf = conf_path.read_text(encoding="utf-8")
        # Re-validate on every launch so out-of-band edits fail closed.
        parsed = parse_wireguard_conf(raw_conf)
        port = _pick_loopback_port()
        user = _random_cred()
        password = _random_cred()
        rendered = render_wireproxy_runtime_conf(
            parsed, bind_port=port, username=user, password=password
        ).encode("utf-8")
        self._ensure_runtime_mgr_lock()
        _chmod_private_dir(self.runtime_dir)
        runtime_conf = self.runtime_dir / f"wp_{self._manager_id}_{uuid.uuid4().hex}.conf"
        conf_live: Path | None = runtime_conf
        proc_live: subprocess.Popen | None = None
        try:
            _atomic_write_private(
                runtime_conf,
                rendered,
                mode=0o600,
                tmp_prefix=f".tmp_{self._manager_id}_",
            )
            with self._lock:
                self._owned_runtime_files.add(runtime_conf)
            proc_live = _spawn_supervised(
                [str(wireproxy_bin), "-s", "-c", str(runtime_conf)],
                cwd=self.runtime_dir,
                env=_scrubbed_env(self.runtime_dir),
            )
            log_tail = _start_pipe_drainer(proc_live, f"wireproxy-{owner_key}")
            ok, err = _wait_for_tcp(port, proc_live, _WIREPROXY_START_TIMEOUT, log_tail=log_tail)
            if not ok:
                raise TunnelError(f"WireGuard tunnel '{tunnel_id}' failed to start: {err}")
            # wireproxy v1.1.3 finishes reading & closing the config before binding TCP.
            unlinked = self._unlink_runtime_file(conf_live)
            remaining_conf = None if unlinked else conf_live
            conf_live = None
            lease = _RunningLease(
                tunnel_id=tunnel_id,
                port=port,
                username=user,
                password=password,
                proc=proc_live,
                runtime_conf=remaining_conf,
                owner_token=owner_token,
            )
            proc_live = None
            return lease
        except TunnelError:
            raise
        except Exception as exc:
            raise TunnelError(f"Failed to start wireproxy for '{owner_key}': {exc}") from exc
        finally:
            if proc_live is not None:
                _terminate_proc(proc_live, f"wireproxy:{owner_key}")
            if conf_live is not None:
                self._unlink_runtime_file(conf_live)

    def _inc_starting(self, tunnel_id: str) -> int:
        with self._lock:
            start_epoch = self._shutdown_epoch
            self._starting_tunnels[tunnel_id] = self._starting_tunnels.get(tunnel_id, 0) + 1
            return start_epoch

    def _dec_starting(self, tunnel_id: str) -> None:
        with self._lock:
            remaining = self._starting_tunnels.get(tunnel_id, 1) - 1
            if remaining <= 0:
                self._starting_tunnels.pop(tunnel_id, None)
            else:
                self._starting_tunnels[tunnel_id] = remaining

    def acquire_for_profile(
        self, profile_name: str, tunnel_id: str, *, owner_token: str | None = None
    ) -> str:
        """Start or attach a loopback HTTP proxy lease for one profile."""
        if tunnel_id == WARP_TUNNEL_ID:
            displaced: _RunningLease | None = None
            with self._lock:
                if self._deferred_warp_shutdown:
                    raise TunnelError("Cloudflare WARP is shutting down")
                url = self.get_warp_proxy_url()
                displaced = self._profile_leases.pop(profile_name, None)
                self._warp_active_owners[profile_name] = owner_token
            if displaced is not None:
                _terminate_proc(displaced.proc, f"wireproxy:{profile_name}:replaced")
                self._unlink_runtime_file(displaced.runtime_conf)
            return url
        if not isinstance(tunnel_id, str) or not _WG_ID_RE.match(tunnel_id):
            raise TunnelNotFoundError(f"Unknown tunnel ID: {tunnel_id!r}")
        self.release_for_profile(profile_name)
        start_epoch = self._inc_starting(tunnel_id)
        lease: _RunningLease | None = None
        displaced: _RunningLease | None = None
        lease_url = ""
        try:
            lease = self._start_wireproxy(tunnel_id, profile_name, owner_token=owner_token)
            with self._lock:
                still_valid = self._shutdown_epoch == start_epoch and self.has_tunnel(tunnel_id)
                if not still_valid:
                    abort_lease = lease
                    lease = None
                else:
                    abort_lease = None
                    lease_url = lease.proxy_url
                    self._warp_active_owners.pop(profile_name, None)
                    displaced = self._profile_leases.get(profile_name)
                    self._profile_leases[profile_name] = lease
                    lease = None
            if abort_lease is not None:
                _terminate_proc(abort_lease.proc, f"wireproxy:{profile_name}")
                self._unlink_runtime_file(abort_lease.runtime_conf)
                raise TunnelError(f"Tunnel '{tunnel_id}' was stopped or deleted while starting")
            if displaced is not None:
                _terminate_proc(displaced.proc, f"wireproxy:{profile_name}:replaced")
                self._unlink_runtime_file(displaced.runtime_conf)
            return lease_url
        finally:
            if lease is not None:
                _terminate_proc(lease.proc, f"wireproxy:{profile_name}")
                self._unlink_runtime_file(lease.runtime_conf)
            self._dec_starting(tunnel_id)

    def active_proxy_for_profile(
        self, profile_name: str, *, expected_tunnel_id: str | None = None
    ) -> str | None:
        dead_lease: _RunningLease | None = None
        result: str | None = None
        with self._lock:
            if profile_name in self._warp_active_owners:
                if self._warp is not None and self._warp.is_alive():
                    if expected_tunnel_id is None or expected_tunnel_id == WARP_TUNNEL_ID:
                        return self._warp.proxy_url
                    return None
                self._warp_active_owners.pop(profile_name, None)
            lease = self._profile_leases.get(profile_name)
            if lease is None:
                return None
            if not lease.is_alive():
                dead_lease = self._profile_leases.pop(profile_name, None)
            elif expected_tunnel_id is None or lease.tunnel_id == expected_tunnel_id:
                result = lease.proxy_url
        if dead_lease is not None:
            _close_proc_pipes(dead_lease.proc)
            self._unlink_runtime_file(dead_lease.runtime_conf)
        return result

    def release_for_profile(self, profile_name: str, *, owner_token: str | None = None) -> None:
        deferred_warp: _RunningLease | None = None
        release_lock = False
        with self._lock:
            lease = self._cleanup_lease_unlocked(profile_name, owner_token=owner_token)
            if (
                self._deferred_warp_shutdown
                and not self._warp_active_owners
                and self._warp is not None
            ):
                deferred_warp = self._warp
                self._warp = None
                self._deferred_warp_shutdown = False
            release_lock = (
                self._deferred_lock_release
                and not self._profile_leases
                and not self._probe_leases
                and self._warp is None
            )
            if release_lock:
                self._deferred_lock_release = False
        if lease is not None:
            _terminate_proc(lease.proc, f"wireproxy:{profile_name}")
            self._unlink_runtime_file(lease.runtime_conf)
        if deferred_warp is not None:
            _terminate_proc(deferred_warp.proc, "usque")
        if release_lock:
            self._release_runtime_mgr_lock()
            with contextlib.suppress(Exception):
                self._reclaim_abandoned_runtime_files()

    @contextlib.contextmanager
    def ephemeral_proxy(self, tunnel_id: str) -> Iterator[str]:
        """Yield a temporary loopback proxy URL for testing/geo-checking a tunnel."""
        if tunnel_id == WARP_TUNNEL_ID:
            yield self.get_warp_proxy_url()
            return
        if not isinstance(tunnel_id, str) or not _WG_ID_RE.match(tunnel_id):
            raise TunnelNotFoundError(f"Unknown tunnel ID: {tunnel_id!r}")
        probe_key = f"__probe_{uuid.uuid4().hex[:8]}"
        start_epoch = self._inc_starting(tunnel_id)
        starting_held = True
        lease: _RunningLease | None = None
        registered = False
        try:
            lease = self._start_wireproxy(tunnel_id, probe_key)
            with self._lock:
                if self._shutdown_epoch != start_epoch or not self.has_tunnel(tunnel_id):
                    abort_lease = lease
                    lease = None
                else:
                    abort_lease = None
                    self._probe_leases[probe_key] = lease
                    registered = True
                # Transition atomically from starting -> registered probe lease (or aborted).
                self._dec_starting(tunnel_id)
                starting_held = False
            if abort_lease is not None:
                _terminate_proc(abort_lease.proc, f"wireproxy:{probe_key}")
                self._unlink_runtime_file(abort_lease.runtime_conf)
                raise TunnelError(f"Tunnel '{tunnel_id}' was stopped or deleted while starting")
            assert lease is not None
            yield lease.proxy_url
        finally:
            if starting_held:
                self._dec_starting(tunnel_id)
            target: _RunningLease | None = None
            with self._lock:
                if registered:
                    target = self._probe_leases.pop(probe_key, None)
                elif lease is not None:
                    target = lease
            if target is not None:
                _terminate_proc(target.proc, f"wireproxy:{probe_key}")
                self._unlink_runtime_file(target.runtime_conf)

    def shutdown_all(self, *, retain_profiles: set[str] | None = None) -> None:
        retain = set(retain_profiles or ())
        with self._lock:
            self._shutdown_epoch += 1
            leases: list[tuple[str, _RunningLease]] = []
            kept_leases: dict[str, _RunningLease] = {}
            retained_confs: set[Path] = set()
            for pname, lease in self._profile_leases.items():
                if pname in retain:
                    kept_leases[pname] = lease
                    if lease.runtime_conf is not None:
                        retained_confs.add(lease.runtime_conf)
                else:
                    leases.append((pname, lease))
            self._profile_leases = kept_leases
            probes = list(self._probe_leases.items())
            self._probe_leases.clear()
            retained_warp_owners = {
                pname: tok for pname, tok in self._warp_active_owners.items() if pname in retain
            }
            if self._warp is not None and retained_warp_owners:
                warp = None
                self._warp_active_owners = retained_warp_owners
                self._deferred_warp_shutdown = True
            else:
                warp = self._warp
                self._warp = None
                self._warp_active_owners.clear()
                self._deferred_warp_shutdown = False
            owned_files = [p for p in self._owned_runtime_files if p not in retained_confs]
            self._owned_runtime_files = {
                p for p in self._owned_runtime_files if p in retained_confs
            }
            has_retained = bool(self._profile_leases) or (self._warp is not None)
            self._deferred_lock_release = has_retained
        for pname, lease in leases:
            _terminate_proc(lease.proc, f"wireproxy:{pname}")
            with contextlib.suppress(OSError):
                if lease.runtime_conf is not None:
                    lease.runtime_conf.unlink(missing_ok=True)
        for pkey, lease in probes:
            _terminate_proc(lease.proc, f"wireproxy:{pkey}")
            with contextlib.suppress(OSError):
                if lease.runtime_conf is not None:
                    lease.runtime_conf.unlink(missing_ok=True)
        if warp is not None:
            _terminate_proc(warp.proc, "usque")
        for leftover in owned_files:
            with contextlib.suppress(OSError):
                leftover.unlink(missing_ok=True)
        if not has_retained:
            self._release_runtime_mgr_lock()
            with contextlib.suppress(Exception):
                self._reclaim_abandoned_runtime_files()

    def status_snapshot(self, pm: IProfileManager | None = None) -> dict[str, Any]:
        warp = self.warp_status(pm)
        wireguard = self.list_tunnels(pm)
        active_count = (1 if warp["running"] else 0) + sum(
            1 for item in wireguard if item["active_count"] > 0
        )
        return {
            "binaries": {
                "usque": binary_status("usque", home=self.home_dir),
                "wireproxy": binary_status("wireproxy", home=self.home_dir),
            },
            "warp": warp,
            "wireguard": wireguard,
            "active_count": active_count,
        }
