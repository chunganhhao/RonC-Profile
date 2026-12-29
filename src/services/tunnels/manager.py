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
import os
import re
import secrets
import socket
import string
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ...core.logging import get_logger
from ..browser.lease import replace_file, store_lease
from .binaries import binary_status, tunnel_home
from .errors import (
    TunnelBinaryNotInstalledError,
    TunnelConflictError,
    TunnelError,
    TunnelNotFoundError,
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
_CREDS_ALPHABET = string.ascii_letters + string.digits


def _random_cred(length: int = 20) -> str:
    return "".join(secrets.choice(_CREDS_ALPHABET) for _ in range(length))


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


def _atomic_write_private(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    _chmod_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp_", suffix=".part")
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


def _terminate_proc(proc: subprocess.Popen, label: str, timeout: float = _STOP_TIMEOUT) -> None:
    if proc.poll() is not None:
        return
    with contextlib.suppress(OSError):
        proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        logger.warning("Force-killing tunnel process %s (pid=%s)", label, proc.pid)
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=2.0)


def _start_pipe_drainer(proc: subprocess.Popen, label: str) -> collections.deque[str]:
    """Continuously drain proc.stdout on a daemon thread to prevent 64 KiB pipe deadlocks."""
    lines: collections.deque[str] = collections.deque(maxlen=30)
    stream = proc.stdout
    if stream is None:
        return lines

    def _drain() -> None:
        try:
            for raw in iter(stream.readline, b""):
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
        self._explicit_home = Path(home) if home is not None else None
        self._lock = threading.RLock()
        self._warp: _RunningLease | None = None
        self._warp_active_profiles: set[str] = set()
        self._warp_last_error: str | None = None
        self._profile_leases: dict[str, _RunningLease] = {}
        self._starting_tunnels: dict[str, int] = {}
        self._shutdown_epoch = 0
        atexit.register(self.shutdown_all)

    @property
    def home_dir(self) -> Path:
        return self._explicit_home if self._explicit_home is not None else tunnel_home()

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

    def _load_records(self) -> list[dict[str, Any]]:
        path = self.store_file
        if not path.is_file():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.error("Failed to read tunnels store %s: %s", path, exc)
            return []
        items = raw.get("wireguard", []) if isinstance(raw, dict) else []
        if not isinstance(items, list):
            return []
        return [
            item
            for item in items
            if isinstance(item, dict) and _WG_ID_RE.match(str(item.get("id", "")))
        ]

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
            raise TunnelBinaryNotInstalledError(
                f"{tool} v{status['version']} is not installed yet. Install it from VPN Tunnels first."
            )
        return Path(status["path"])

    def has_tunnel(self, tunnel_id: str) -> bool:
        if tunnel_id == WARP_TUNNEL_ID:
            return True
        if not _WG_ID_RE.match(tunnel_id):
            return False
        return self._wg_conf_path(tunnel_id).is_file() and any(
            rec.get("id") == tunnel_id for rec in self._load_records()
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
            if dead.runtime_conf is not None:
                with contextlib.suppress(OSError):
                    dead.runtime_conf.unlink(missing_ok=True)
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
            records = self._load_records()
            _atomic_write_private(conf_path, sanitized, mode=0o600)
            try:
                records.append(record)
                self._save_records(records)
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

    def delete_wireguard(self, tunnel_id: str, pm: IProfileManager | None = None) -> dict[str, Any]:
        if not _WG_ID_RE.match(tunnel_id):
            raise TunnelNotFoundError(f"WireGuard tunnel '{tunnel_id}' not found")
        with self._lock:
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
            with store_lease(str(self.store_file)):
                records = self._load_records()
                remaining = [rec for rec in records if rec.get("id") != tunnel_id]
                if len(remaining) == len(records):
                    raise TunnelNotFoundError(f"WireGuard tunnel '{tunnel_id}' not found")
                self._save_records(remaining)
                with contextlib.suppress(OSError):
                    self._wg_conf_path(tunnel_id).unlink(missing_ok=True)

        unbound: list[str] = []
        if pm is not None:
            for prof in list(pm.list_profiles()):
                if getattr(prof, "tunnel_id", None) == tunnel_id:
                    with contextlib.suppress(Exception):
                        if pm.patch_profile(prof.name, tunnel_id=None):
                            unbound.append(prof.name)
        return {"deleted": tunnel_id, "unbound_profiles": unbound}

    def warp_status(self, pm: IProfileManager | None = None) -> dict[str, Any]:
        usage = self._usage_map(pm)
        b_status = binary_status("usque", home=self.home_dir)
        with self._lock:
            running = self._warp is not None and self._warp.is_alive()
            if self._warp is not None and not running:
                self._warp = None
                self._warp_active_profiles.clear()
            masked = self._warp.masked_url if running and self._warp is not None else None
            active = sorted(self._warp_active_profiles) if running else []
            last_error = self._warp_last_error
        assigned = sorted(usage.get(WARP_TUNNEL_ID, []))
        return {
            "id": WARP_TUNNEL_ID,
            "type": "warp",
            "name": "Cloudflare WARP",
            "installed": b_status["installed"],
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
        with self._lock:
            if self._warp is not None and self._warp.is_alive():
                return self.warp_status()
            if self._warp is not None:
                self._warp = None
                self._warp_active_profiles.clear()

            usque_bin = self._require_binary("usque")
            _chmod_private_dir(self.warp_dir)
            cfg_path = self.warp_config_file
            env = _scrubbed_env(self.warp_dir)

            if not cfg_path.is_file():
                if accept_tos is not True:
                    raise TunnelError(
                        "You must accept Cloudflare WARP Terms of Service before enrolling"
                    )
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
                    self._warp_last_error = "Cloudflare WARP registration timed out"
                    raise TunnelError(self._warp_last_error) from exc
                except OSError as exc:
                    self._warp_last_error = f"Failed to run usque register: {exc}"
                    raise TunnelError(self._warp_last_error) from exc
                if proc.returncode != 0 or not cfg_path.is_file():
                    detail = " ".join((proc.stderr or proc.stdout or "").split())[-300:]
                    self._warp_last_error = f"WARP registration failed (exit {proc.returncode})" + (
                        f": {detail}" if detail else ""
                    )
                    raise TunnelError(self._warp_last_error)
                if os.name != "nt":
                    with contextlib.suppress(OSError):
                        os.chmod(cfg_path, 0o600)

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
                "-u",
                user,
                "-w",
                password,
                "--always-reconnect",
            ]
            try:
                proc_live = subprocess.Popen(
                    cmd,
                    cwd=str(self.warp_dir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
            except OSError as exc:
                self._warp_last_error = f"Failed to start usque: {exc}"
                raise TunnelError(self._warp_last_error) from exc

            log_tail = _start_pipe_drainer(proc_live, "usque")
            ok, err = _wait_for_tcp(port, proc_live, _WARP_START_TIMEOUT, log_tail=log_tail)
            if not ok:
                _terminate_proc(proc_live, "usque")
                self._warp_last_error = f"Cloudflare WARP failed to start: {err}"
                raise TunnelError(self._warp_last_error)

            self._warp = _RunningLease(
                tunnel_id=WARP_TUNNEL_ID,
                port=port,
                username=user,
                password=password,
                proc=proc_live,
            )
            self._warp_last_error = None
            return self.warp_status()

    def stop_warp(self, *, force: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._warp is not None and not self._warp.is_alive():
                self._warp = None
                self._warp_active_profiles.clear()
                return self.warp_status()
            if self._warp is None:
                return self.warp_status()
            if self._warp_active_profiles and not force:
                names = ", ".join(sorted(self._warp_active_profiles))
                raise TunnelConflictError(
                    f"Stop running profile(s) using Cloudflare WARP before stopping it: {names}"
                )
            lease = self._warp
            self._warp = None
            self._warp_active_profiles.clear()
        _terminate_proc(lease.proc, "usque")
        return self.warp_status()

    def get_warp_proxy_url(self) -> str:
        with self._lock:
            if self._warp is None or not self._warp.is_alive():
                self._warp = None
                self._warp_active_profiles.clear()
                raise TunnelError("Cloudflare WARP is not running. Start WARP first.")
            return self._warp.proxy_url

    def _cleanup_lease_unlocked(self, profile_name: str) -> _RunningLease | None:
        self._warp_active_profiles.discard(profile_name)
        return self._profile_leases.pop(profile_name, None)

    def _start_wireproxy(self, tunnel_id: str, owner_key: str) -> _RunningLease:
        wireproxy_bin = self._require_binary("wireproxy")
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
        _chmod_private_dir(self.runtime_dir)
        runtime_conf = self.runtime_dir / f"wp_{uuid.uuid4().hex}.conf"
        _atomic_write_private(runtime_conf, rendered, mode=0o600)
        try:
            proc = subprocess.Popen(
                [str(wireproxy_bin), "-s", "-c", str(runtime_conf)],
                cwd=str(self.runtime_dir),
                env=_scrubbed_env(self.runtime_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        except Exception as exc:
            with contextlib.suppress(OSError):
                runtime_conf.unlink(missing_ok=True)
            raise TunnelError(f"Failed to start wireproxy for '{owner_key}': {exc}") from exc

        log_tail = _start_pipe_drainer(proc, f"wireproxy-{owner_key}")
        ok, err = _wait_for_tcp(port, proc, _WIREPROXY_START_TIMEOUT, log_tail=log_tail)
        if not ok:
            _terminate_proc(proc, f"wireproxy:{owner_key}")
            with contextlib.suppress(OSError):
                runtime_conf.unlink(missing_ok=True)
            raise TunnelError(f"WireGuard tunnel '{tunnel_id}' failed to start: {err}")

        return _RunningLease(
            tunnel_id=tunnel_id,
            port=port,
            username=user,
            password=password,
            proc=proc,
            runtime_conf=runtime_conf,
        )

    def acquire_for_profile(self, profile_name: str, tunnel_id: str) -> str:
        """Start or attach a loopback HTTP proxy lease for one profile."""
        if tunnel_id == WARP_TUNNEL_ID:
            with self._lock:
                url = self.get_warp_proxy_url()
                self._warp_active_profiles.add(profile_name)
                return url
        if not _WG_ID_RE.match(tunnel_id):
            raise TunnelNotFoundError(f"Unknown tunnel ID: {tunnel_id!r}")
        self.release_for_profile(profile_name)
        with self._lock:
            start_epoch = self._shutdown_epoch
            self._starting_tunnels[tunnel_id] = self._starting_tunnels.get(tunnel_id, 0) + 1
        lease: _RunningLease | None = None
        displaced: _RunningLease | None = None
        try:
            lease = self._start_wireproxy(tunnel_id, profile_name)
            with self._lock:
                still_valid = self._shutdown_epoch == start_epoch and self.has_tunnel(tunnel_id)
                if not still_valid:
                    abort_lease = lease
                    lease = None
                else:
                    abort_lease = None
                    displaced = self._profile_leases.get(profile_name)
                    self._profile_leases[profile_name] = lease
            if abort_lease is not None:
                _terminate_proc(abort_lease.proc, f"wireproxy:{profile_name}")
                if abort_lease.runtime_conf is not None:
                    with contextlib.suppress(OSError):
                        abort_lease.runtime_conf.unlink(missing_ok=True)
                raise TunnelError(f"Tunnel '{tunnel_id}' was stopped or deleted while starting")
            if displaced is not None:
                _terminate_proc(displaced.proc, f"wireproxy:{profile_name}:replaced")
                if displaced.runtime_conf is not None:
                    with contextlib.suppress(OSError):
                        displaced.runtime_conf.unlink(missing_ok=True)
            return lease.proxy_url
        finally:
            with self._lock:
                remaining = self._starting_tunnels.get(tunnel_id, 1) - 1
                if remaining <= 0:
                    self._starting_tunnels.pop(tunnel_id, None)
                else:
                    self._starting_tunnels[tunnel_id] = remaining

    def active_proxy_for_profile(self, profile_name: str) -> str | None:
        with self._lock:
            if profile_name in self._warp_active_profiles:
                if self._warp is not None and self._warp.is_alive():
                    return self._warp.proxy_url
                self._warp_active_profiles.discard(profile_name)
            lease = self._profile_leases.get(profile_name)
            if lease is None:
                return None
            if not lease.is_alive():
                self._profile_leases.pop(profile_name, None)
                if lease.runtime_conf is not None:
                    with contextlib.suppress(OSError):
                        lease.runtime_conf.unlink(missing_ok=True)
                return None
            return lease.proxy_url

    def release_for_profile(self, profile_name: str) -> None:
        with self._lock:
            lease = self._cleanup_lease_unlocked(profile_name)
        if lease is not None:
            _terminate_proc(lease.proc, f"wireproxy:{profile_name}")
            if lease.runtime_conf is not None:
                with contextlib.suppress(OSError):
                    lease.runtime_conf.unlink(missing_ok=True)

    @contextlib.contextmanager
    def ephemeral_proxy(self, tunnel_id: str) -> Iterator[str]:
        """Yield a temporary loopback proxy URL for testing/geo-checking a tunnel."""
        if tunnel_id == WARP_TUNNEL_ID:
            yield self.get_warp_proxy_url()
            return
        probe_key = f"__probe_{uuid.uuid4().hex[:8]}"
        lease = self._start_wireproxy(tunnel_id, probe_key)
        try:
            yield lease.proxy_url
        finally:
            _terminate_proc(lease.proc, f"wireproxy:{probe_key}")
            if lease.runtime_conf is not None:
                with contextlib.suppress(OSError):
                    lease.runtime_conf.unlink(missing_ok=True)

    def shutdown_all(self) -> None:
        with self._lock:
            self._shutdown_epoch += 1
            leases = list(self._profile_leases.items())
            self._profile_leases.clear()
            warp = self._warp
            self._warp = None
            self._warp_active_profiles.clear()
        for pname, lease in leases:
            _terminate_proc(lease.proc, f"wireproxy:{pname}")
            if lease.runtime_conf is not None:
                with contextlib.suppress(OSError):
                    lease.runtime_conf.unlink(missing_ok=True)
        if warp is not None:
            _terminate_proc(warp.proc, "usque")
        if self.runtime_dir.is_dir():
            for leftover in self.runtime_dir.glob("wp_*.conf"):
                with contextlib.suppress(OSError):
                    leftover.unlink(missing_ok=True)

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
