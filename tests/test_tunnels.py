"""Unit and API tests for V1-Pro built-in VPN tunnels (usque + wireproxy)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.core import config as app_config
from src.core.container import Container
from src.models.profile import Profile
from src.services.browser.launcher import BrowserLauncher
from src.services.tunnels import (
    TUNNEL_BINARIES,
    TunnelBinaryNotInstalledError,
    TunnelConflictError,
    TunnelError,
    TunnelManager,
    WireGuardConfigError,
    binary_status,
    extract_public_metadata,
    install_binary,
    parse_wireguard_conf,
    render_wireproxy_runtime_conf,
)

_PRIV_KEY = base64.b64encode(b"\x11" * 32).decode("ascii")
_PUB_KEY = base64.b64encode(b"\x22" * 32).decode("ascii")
_PSK_KEY = base64.b64encode(b"\x33" * 32).decode("ascii")

VALID_WG_CONF = f"""
# Proton / Mullvad style config
[Interface]
PrivateKey = {_PRIV_KEY}
Address = 10.2.0.2/32, fd00::2/128
DNS = 10.2.0.1, 1.1.1.1
MTU = 1280
Table = auto
ListenPort = 51820

[Peer]
PublicKey = {_PUB_KEY}
PresharedKey = {_PSK_KEY}
Endpoint = us-free-01.example.com:51820
AllowedIPs = 0.0.0.0/0, ::/0
PersistentKeepalive = 25
""".strip()

_EXPECTED_PLATFORMS = {
    "darwin-arm64",
    "darwin-amd64",
    "linux-amd64",
    "linux-arm64",
    "windows-amd64",
    "windows-arm64",
}


def _make_stub_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        script = path.with_suffix(".py")
        script.write_text(body, encoding="utf-8")
        path.with_suffix(".cmd").write_text(
            f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8"
        )
        return path
    # Avoid shebang paths with spaces (macOS kernel truncates #! at the first space).
    script = path.with_suffix(".py")
    script.write_text(body, encoding="utf-8")
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_zip_bytes(entries: dict[str, tuple[bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, (data, mode) in entries.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (mode & 0xFFFF) << 16
            zf.writestr(info, data)
    return buf.getvalue()


def _make_targz_bytes(entries: list[tuple[str, bytes, int, str]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data, mode, kind in entries:
            info = tarfile.TarInfo(name)
            info.mode = mode
            if kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tf.addfile(info)
            else:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_binary_catalog_integrity():
    assert set(TUNNEL_BINARIES) == {"usque", "wireproxy"}
    for tool, rel in TUNNEL_BINARIES.items():
        assert set(rel.assets) == _EXPECTED_PLATFORMS, tool
        for plat, asset in rel.assets.items():
            assert asset.url.startswith("https://github.com/"), (tool, plat, asset.url)
            assert re.fullmatch(r"[0-9a-f]{64}", asset.sha256), (tool, plat, asset.sha256)
            assert asset.binary.startswith(tool)


def test_install_binary_requires_confirmation_and_rejects_unknown(tmp_path):
    with pytest.raises(TunnelError, match="confirm_download"):
        install_binary("usque", confirm_download=False, home=tmp_path)
    with pytest.raises(TunnelError, match="Unknown tunnel binary"):
        install_binary("unknown-tool", confirm_download=True, home=tmp_path)


def test_install_binary_zip_and_targz_verify_sha_and_permissions(tmp_path):
    # usque (zip)
    usque_status = binary_status("usque", home=tmp_path)
    assert usque_status["supported"] and not usque_status["installed"]
    usque_name = "usque.exe" if os.name == "nt" else "usque"
    usque_bytes = b"#!/bin/sh\necho ok\n"
    usque_bin_sha = hashlib.sha256(usque_bytes).hexdigest()
    zip_data = _make_zip_bytes({usque_name: (usque_bytes, stat.S_IFREG | 0o755)})
    zip_sha = hashlib.sha256(zip_data).hexdigest()

    from src.services.tunnels import binaries as bin_mod

    release_u = TUNNEL_BINARIES["usque"]
    plat_key = usque_status["platform"]
    orig_u = release_u.assets[plat_key]
    orig_map_u = dict(release_u.assets)
    release_u.assets[plat_key] = bin_mod.BinaryAsset(
        orig_u.url, zip_sha, orig_u.binary, usque_bin_sha
    )
    try:

        def _fake_dl_bad(_url: str, dest: Path) -> str:
            dest.write_bytes(b"corrupted")
            return hashlib.sha256(b"corrupted").hexdigest()

        with pytest.raises(TunnelError, match="SHA-256 mismatch"):
            install_binary("usque", confirm_download=True, home=tmp_path, downloader=_fake_dl_bad)

        def _fake_dl_ok(_url: str, dest: Path) -> str:
            dest.write_bytes(zip_data)
            return zip_sha

        installed = install_binary(
            "usque", confirm_download=True, home=tmp_path, downloader=_fake_dl_ok
        )
        assert installed["installed"] is True
        exe = Path(installed["path"])
        assert exe.is_file()
        if os.name != "nt":
            assert exe.stat().st_mode & 0o111
    finally:
        release_u.assets.clear()
        release_u.assets.update(orig_map_u)

    # wireproxy (tar.gz)
    wp_status = binary_status("wireproxy", home=tmp_path)
    wp_name = "wireproxy.exe" if os.name == "nt" else "wireproxy"
    wp_bytes = b"#!/bin/sh\necho wp\n"
    wp_bin_sha = hashlib.sha256(wp_bytes).hexdigest()
    tgz_data = _make_targz_bytes([(f"wireproxy_dir/{wp_name}", wp_bytes, 0o755, "file")])
    tgz_sha = hashlib.sha256(tgz_data).hexdigest()
    release_w = TUNNEL_BINARIES["wireproxy"]
    orig_w = release_w.assets[wp_status["platform"]]
    orig_map_w = dict(release_w.assets)
    release_w.assets[wp_status["platform"]] = bin_mod.BinaryAsset(
        orig_w.url, tgz_sha, orig_w.binary, wp_bin_sha
    )
    try:

        def _fake_dl_tgz(_url: str, dest: Path) -> str:
            dest.write_bytes(tgz_data)
            return tgz_sha

        wp_inst = install_binary(
            "wireproxy", confirm_download=True, home=tmp_path, downloader=_fake_dl_tgz
        )
        assert wp_inst["installed"] is True
        assert Path(wp_inst["path"]).is_file()
    finally:
        release_w.assets.clear()
        release_w.assets.update(orig_map_w)


def test_archive_extraction_rejects_traversal_and_symlinks(tmp_path):
    from src.services.tunnels import binaries as bin_mod

    bad_zip = tmp_path / "bad.zip"
    bad_zip.write_bytes(_make_zip_bytes({"../evil": (b"x", stat.S_IFREG | 0o644)}))
    with pytest.raises(TunnelError, match="escapes"):
        bin_mod._extract_zip_binary(bad_zip, "usque", tmp_path / "out")

    sym_zip = tmp_path / "sym.zip"
    sym_zip.write_bytes(_make_zip_bytes({"usque": (b"/etc/passwd", stat.S_IFLNK | 0o777)}))
    with pytest.raises(TunnelError, match="symlink"):
        bin_mod._extract_zip_binary(sym_zip, "usque", tmp_path / "out")

    sym_tgz = tmp_path / "sym.tar.gz"
    sym_tgz.write_bytes(_make_targz_bytes([("wireproxy", b"", 0o777, "symlink")]))
    with pytest.raises(TunnelError, match="non-regular"):
        bin_mod._extract_targz_binary(sym_tgz, "wireproxy", tmp_path / "out")

    trav_tgz = tmp_path / "trav.tar.gz"
    trav_tgz.write_bytes(_make_targz_bytes([("../wireproxy", b"x", 0o755, "file")]))
    with pytest.raises(TunnelError, match="escapes"):
        bin_mod._extract_targz_binary(trav_tgz, "wireproxy", tmp_path / "out")


def test_wireguard_parser_accepts_valid_and_strips_harmless_meta():
    cfg = parse_wireguard_conf(VALID_WG_CONF)
    assert cfg.private_key == _PRIV_KEY
    assert cfg.addresses == ("10.2.0.2/32", "fd00::2/128")
    assert cfg.mtu == 1280
    assert len(cfg.peers) == 1
    assert cfg.peers[0].endpoint == "us-free-01.example.com:51820"
    assert cfg.peers[0].preshared_key == _PSK_KEY
    assert any("Table" in w for w in cfg.warnings)
    assert any("ListenPort" in w for w in cfg.warnings)

    meta = extract_public_metadata(cfg)
    assert meta["endpoint"] == "us-free-01.example.com:51820"
    assert _PRIV_KEY not in json.dumps(meta)
    assert _PSK_KEY not in json.dumps(meta)

    runtime = render_wireproxy_runtime_conf(
        cfg, bind_port=25000, username="abc123", password="xyz789"
    )
    assert "ListenPort" not in runtime
    assert "Table" not in runtime
    assert "[http]" in runtime
    assert "BindAddress = 127.0.0.1:25000" in runtime
    assert "Username = abc123" in runtime
    assert "Password = xyz789" in runtime


@pytest.mark.parametrize(
    "bad_conf,match",
    [
        ("", "empty"),
        ("WGConfig = /etc/passwd\n" + VALID_WG_CONF, "outside"),
        (VALID_WG_CONF.replace("MTU = 1280", "PostUp = id"), "Shell hooks"),
        (VALID_WG_CONF.replace("MTU = 1280", "PreDown = rm -rf /"), "Shell hooks"),
        (VALID_WG_CONF + "\n[Socks5]\nBindAddress = 0.0.0.0:1080\n", "Disallowed section"),
        (VALID_WG_CONF + "\n[http]\nBindAddress = 0.0.0.0:8080\n", "Disallowed section"),
        (VALID_WG_CONF.replace(_PRIV_KEY, "$MY_SECRET"), "Environment variable"),
        (VALID_WG_CONF.replace(_PRIV_KEY, "not-a-valid-key"), "base64"),
        (VALID_WG_CONF.replace(_PRIV_KEY, base64.b64encode(b"short").decode()), "32 bytes"),
        (VALID_WG_CONF + "\n" + ("# padding\n" * 4000), "exceeds"),
    ],
)
def test_wireguard_parser_rejects_dangerous_or_invalid_configs(bad_conf, match):
    with pytest.raises(WireGuardConfigError, match=match):
        parse_wireguard_conf(bad_conf)


@pytest.mark.skipif(os.name == "nt", reason="Uses POSIX #!/bin/sh stub binaries")
def test_tunnel_manager_lifecycle_with_stub_binaries(tmp_path, monkeypatch):
    monkeypatch.delenv("RONCPROFILE_ALLOW_UNMANAGED_TUNNEL_BINARIES", raising=False)
    monkeypatch.setenv("FOXPROFILE_ALLOW_UNMANAGED_TUNNEL_BINARIES", "1")
    tm = TunnelManager(home=tmp_path)
    wp_status = binary_status("wireproxy", home=tmp_path)
    usque_status = binary_status("usque", home=tmp_path)

    # Install fake Python stub binaries at expected paths.
    wp_bin = (
        tmp_path
        / "bin"
        / "wireproxy"
        / wp_status["version"]
        / ("wireproxy.exe" if os.name == "nt" else "wireproxy")
    )
    _make_stub_executable(
        wp_bin,
        """
import re, signal, socket, sys, time
cfg = sys.argv[sys.argv.index("-c") + 1]
text = open(cfg, encoding="utf-8").read()
m = re.search(r"BindAddress\\s*=\\s*127\\.0\\.0\\.1:(\\d+)", text)
port = int(m.group(1))
srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", port))
srv.listen(8)
srv.settimeout(0.2)
running = True
def stop(*_a):
    global running
    running = False
signal.signal(signal.SIGTERM, stop)
while running:
    try:
        conn, _ = srv.accept()
        conn.close()
    except OSError:
        pass
srv.close()
""",
    )
    usque_bin = (
        tmp_path
        / "bin"
        / "usque"
        / usque_status["version"]
        / ("usque.exe" if os.name == "nt" else "usque")
    )
    _make_stub_executable(
        usque_bin,
        """
import json, pathlib, signal, socket, sys
args = sys.argv[1:]
cfg = pathlib.Path(args[args.index("-c") + 1])
if "register" in args:
    assert "--accept-tos" in args
    cfg.write_text(json.dumps({"enrolled": True}), encoding="utf-8")
    sys.exit(0)
port = int(args[args.index("-p") + 1])
srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", port))
srv.listen(8)
srv.settimeout(0.2)
running = True
def stop(*_a):
    global running
    running = False
signal.signal(signal.SIGTERM, stop)
while running:
    try:
        conn, _ = srv.accept()
        conn.close()
    except OSError:
        pass
srv.close()
""",
    )

    try:
        # WireGuard import strips secrets from metadata store
        rec = tm.import_wireguard("Proton US", VALID_WG_CONF)
        tid = rec["id"]
        assert tid.startswith("wg_")
        assert _PRIV_KEY not in json.dumps(rec)
        store_text = tm.store_file.read_text(encoding="utf-8")
        assert _PRIV_KEY not in store_text and _PSK_KEY not in store_text
        if os.name != "nt":
            assert (tm.wireguard_dir / f"{tid}.conf").stat().st_mode & 0o777 == 0o600

        # Acquire & release per-profile wireproxy
        proxy_url = tm.acquire_for_profile("alice", tid)
        assert proxy_url.startswith("http://") and "@127.0.0.1:" in proxy_url
        assert tm.active_proxy_for_profile("alice") == proxy_url
        with pytest.raises(TunnelConflictError):
            tm.delete_wireguard(tid)
        tm.release_for_profile("alice")
        assert tm.active_proxy_for_profile("alice") is None
        assert list(tm.runtime_dir.glob("wp_*.conf")) == []

        # Ephemeral probe cleans up runtime config
        with tm.ephemeral_proxy(tid) as probe_url:
            assert probe_url.startswith("http://")
        assert list(tm.runtime_dir.glob("wp_*.conf")) == []

        # Delete works once stopped
        deleted = tm.delete_wireguard(tid)
        assert deleted["deleted"] == tid
        assert not (tm.wireguard_dir / f"{tid}.conf").exists()

        # WARP requires accept_tos on first enroll
        with pytest.raises(TunnelError, match="Terms of Service"):
            tm.start_warp(accept_tos=False)
        ws = tm.start_warp(accept_tos=True)
        assert ws["running"] is True and ws["enrolled"] is True
        w_url = tm.acquire_for_profile("bob", "warp")
        assert "@127.0.0.1:" in w_url
        with pytest.raises(TunnelConflictError):
            tm.stop_warp(force=False)
        stopped = tm.stop_warp(force=True)
        assert stopped["running"] is False
    finally:
        tm.shutdown_all()


def test_tunnel_manager_lifecycle_mocked_cross_platform(tmp_path, monkeypatch):
    """Cross-platform lifecycle check (runs on Windows, macOS, and Linux)."""
    from src.services.tunnels import manager as mgr_mod

    tm = TunnelManager(home=tmp_path)
    monkeypatch.setattr(tm, "_require_binary", lambda tool: tmp_path / f"{tool}.bin")
    monkeypatch.setattr(mgr_mod, "_wait_for_tcp", lambda *_a, **_kw: (True, ""))

    killpg_calls: list[tuple[int, int]] = []

    def _stub_killpg(pid: int, sig: int) -> None:
        killpg_calls.append((pid, sig))
        raise ProcessLookupError("stubbed")

    monkeypatch.setattr(mgr_mod.os, "killpg", _stub_killpg, raising=False)
    created_procs: list[_FakeProc] = []

    class _FakeProc:
        def __init__(self, args):
            self.args = args
            self.pid = 12345
            self.stdout = None
            self._alive = True
            self.terminated = False

        def poll(self):
            return None if self._alive else 0

        def terminate(self):
            self.terminated = True
            self._alive = False

        def wait(self, timeout=None):
            self._alive = False
            return 0

        def kill(self):
            self._alive = False

    def _fake_popen(cmd, **_kw):
        proc = _FakeProc(cmd)
        created_procs.append(proc)
        return proc

    def _fake_run(cmd, **_kw):
        cfg_path = Path(cmd[cmd.index("-c") + 1])
        cfg_path.write_text('{"enrolled": true}', encoding="utf-8")
        return MagicMock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(mgr_mod.subprocess, "run", _fake_run)
    monkeypatch.setattr(mgr_mod.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(mgr_mod, "_ensure_win32_job_object", lambda: 777)
    monkeypatch.setattr(mgr_mod, "_assign_win32_job", lambda _proc: None)
    monkeypatch.setattr(mgr_mod, "_resume_win32_process", lambda _proc: None)

    rec = tm.import_wireguard("CrossOS-WG", VALID_WG_CONF)
    tid = rec["id"]
    url = tm.acquire_for_profile("alice", tid)
    assert url.startswith("http://") and "@127.0.0.1:" in url
    with pytest.raises(TunnelConflictError):
        tm.delete_wireguard(tid)
    tm.release_for_profile("alice")
    assert tm.active_proxy_for_profile("alice") is None
    assert list(tm.runtime_dir.glob("wp_*.conf")) == []
    assert created_procs[0].terminated is True
    if os.name != "nt":
        assert killpg_calls and killpg_calls[0][0] == 12345

    fake_pm = MagicMock()
    fake_pm.list_profiles.return_value = [Profile(name="stopped-prof", tunnel_id=tid)]
    with pytest.raises(TunnelConflictError, match="stopped-prof"):
        tm.delete_wireguard(tid, pm=fake_pm)
    assert tm.has_tunnel(tid) is True
    fake_pm.patch_profile.assert_not_called()

    fake_pm.list_profiles.return_value = [Profile(name="stopped-prof", tunnel_id=None)]
    deleted = tm.delete_wireguard(tid, pm=fake_pm)
    assert deleted == {"deleted": tid, "unbound_profiles": []}

    with pytest.raises(TunnelError, match="Terms of Service"):
        tm.start_warp(accept_tos=False)
    ws = tm.start_warp(accept_tos=True)
    assert ws["running"] is True and ws["enrolled"] is True
    assert "@127.0.0.1:" in tm.acquire_for_profile("bob", "warp")
    with pytest.raises(TunnelConflictError):
        tm.stop_warp(force=False)
    killpg_calls.clear()
    assert tm.stop_warp(force=True)["running"] is False
    assert created_procs[1].terminated is True
    if os.name != "nt":
        assert killpg_calls and killpg_calls[0][0] == 12345
    tm.shutdown_all()


def test_acquire_aborts_if_shutdown_or_delete_races_during_startup(tmp_path, monkeypatch):
    """P2 regression: shutdown_all() or delete_wireguard() during _start_wireproxy fails closed."""
    from src.services.tunnels import manager as mgr_mod

    tm = TunnelManager(home=tmp_path)
    rec = tm.import_wireguard("RaceWG", VALID_WG_CONF)
    tid = rec["id"]

    terminated: list[int] = []

    class _FakeProc:
        def __init__(self):
            self.pid = 777

        def poll(self):
            return None

    fake_conf = tmp_path / "runtime" / "wp_race.conf"
    fake_conf.parent.mkdir(parents=True, exist_ok=True)
    fake_conf.write_text("secret", encoding="utf-8")

    def _race_start(_tid, _owner, **_kw):
        # Refuse delete while startup is in flight.
        with pytest.raises(TunnelConflictError):
            tm.delete_wireguard(tid)
        tm.shutdown_all()
        return mgr_mod._RunningLease(
            tunnel_id=tid,
            port=44444,
            username="u",
            password="p",
            proc=_FakeProc(),  # type: ignore[arg-type]
            runtime_conf=fake_conf,
        )

    monkeypatch.setattr(tm, "_start_wireproxy", _race_start)
    monkeypatch.setattr(mgr_mod, "_terminate_proc", lambda proc, _lbl: terminated.append(proc.pid))

    with pytest.raises(TunnelError, match="stopped or deleted"):
        tm.acquire_for_profile("alice", tid)
    assert terminated == [777]
    assert not fake_conf.exists()
    assert tm.active_proxy_for_profile("alice") is None


def test_wireguard_import_rejects_lone_surrogate_with_400(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "TUNNEL_HOME", str(tmp_path / "tunnels"))
    monkeypatch.setattr(app_config, "API_TOKEN", "")
    app = create_app(Container())
    client = TestClient(app, base_url="http://127.0.0.1")
    with pytest.raises(WireGuardConfigError, match="invalid Unicode"):
        parse_wireguard_conf(VALID_WG_CONF + "\n# bad \ud800\n")
    raw_json = b'{"name": "bad-uni", "config_text": "[Interface]\\nPrivateKey = \\ud800"}'
    resp = client.post(
        "/api/v1/tunnels/wireguard",
        content=raw_json,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code in (400, 422), resp.text
    assert "\\ud800" not in resp.text and "PrivateKey" not in resp.text
    assert "no-store" in resp.headers.get("cache-control", "").lower()


def test_launcher_acquires_and_releases_tunnel_without_mutating_profile(monkeypatch):
    tm = MagicMock()
    tm.acquire_for_profile.return_value = "http://u:p@127.0.0.1:45123"
    launcher = BrowserLauncher(tunnel_manager=tm)
    prof = Profile(name="vpn-prof", proxy=None, tunnel_id="wg_0123456789", os_type="windows")
    seen: list[Profile] = []

    def _boom(p: Profile, **_kw):
        seen.append(p)
        raise RuntimeError("spawn failed")

    monkeypatch.setattr("src.services.browser.launcher.spawn_browser", _boom)
    assert launcher.start_thread(prof, lambda _m: None) is True
    ok, err = launcher.wait_for_launch("vpn-prof", 5)
    assert ok is False and "spawn failed" in (err or "")
    assert prof.proxy is None  # Stored profile must never be mutated.
    assert seen[0].proxy == "http://u:p@127.0.0.1:45123"
    assert tm.acquire_for_profile.call_count == 1
    assert tm.acquire_for_profile.call_args.args == ("vpn-prof", "wg_0123456789")
    owner_token = tm.acquire_for_profile.call_args.kwargs["owner_token"]
    assert isinstance(owner_token, str) and owner_token
    tm.release_for_profile.assert_called_once_with("vpn-prof", owner_token=owner_token)


def test_tunnels_api_security_mutual_exclusivity_and_zip_strip(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "TUNNEL_HOME", str(tmp_path / "tunnels"))
    monkeypatch.setattr(app_config, "API_TOKEN", "")

    import src.services.profile.manager as pm_mod

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))

    container = Container()
    app = create_app(container)
    client = TestClient(app, base_url="http://127.0.0.1")

    # 422 must never echo rejected WireGuard PrivateKey/config_text
    secret_marker = "SUPER_SECRET_PRIVATE_KEY_DO_NOT_ECHO"
    r422 = client.post(
        "/api/v1/tunnels/wireguard",
        json={"name": "", "config_text": secret_marker},
    )
    assert r422.status_code == 422
    assert secret_marker not in r422.text
    assert "no-store" in r422.headers.get("cache-control", "").lower()

    # Valid import returns public metadata only
    r_imp = client.post(
        "/api/v1/tunnels/wireguard",
        json={"name": "MyWG", "config_text": VALID_WG_CONF},
    )
    assert r_imp.status_code == 201, r_imp.text
    tid = r_imp.json()["id"]
    assert _PRIV_KEY not in r_imp.text and _PSK_KEY not in r_imp.text

    # Reject both proxy and tunnel_id
    r_both = client.post(
        "/api/v1/profiles",
        json={"name": "both", "proxy": "http://127.0.0.1:8080", "tunnel_id": tid},
    )
    assert r_both.status_code == 400

    # Reject unknown tunnel_id
    r_bad = client.post("/api/v1/profiles", json={"name": "badt", "tunnel_id": "wg_deadbeef00"})
    assert r_bad.status_code == 400

    # Create profile with tunnel_id
    r_ok = client.post("/api/v1/profiles", json={"name": "vpn-user", "tunnel_id": tid})
    assert r_ok.status_code == 201, r_ok.text
    assert r_ok.json()["tunnel_id"] == tid
    assert r_ok.json()["proxy"] is None

    # Exported ZIP strips tunnel_id
    exp_dir = tmp_path / "exports"
    exp_dir.mkdir()
    r_exp = client.post(
        "/api/v1/profiles/vpn-user/export",
        json={"export_dir": str(exp_dir), "include_data": False},
    )
    assert r_exp.status_code == 200 and r_exp.json()["success"] is True
    import zipfile as zf_mod

    with zf_mod.ZipFile(r_exp.json()["zip_path"]) as zf:
        meta = json.loads(zf.read("profile.json"))
        assert meta["tunnel_id"] is None

    # Deleting tunnel is refused while a profile is bound; succeeds after explicit unassign.
    r_del_busy = client.delete(f"/api/v1/tunnels/wireguard/{tid}")
    assert r_del_busy.status_code == 409
    assert "vpn-user" in r_del_busy.json()["detail"]
    assert client.get("/api/v1/profiles/vpn-user").json()["tunnel_id"] == tid

    r_unbind = client.patch("/api/v1/profiles/vpn-user", json={"tunnel_id": None})
    assert r_unbind.status_code == 200
    assert r_unbind.json()["tunnel_id"] is None

    r_del = client.delete(f"/api/v1/tunnels/wireguard/{tid}")
    assert r_del.status_code == 200
    assert r_del.json()["unbound_profiles"] == []

    # Binary install refuses confirm_download=false
    r_inst = client.post(
        "/api/v1/tunnels/binaries/install",
        json={"tool": "usque", "confirm_download": False},
    )
    assert r_inst.status_code == 400

    # Starting WARP without binary returns 409
    r_warp = client.post("/api/v1/tunnels/warp/start", json={"accept_tos": True})
    assert r_warp.status_code == 409
    with pytest.raises(TunnelBinaryNotInstalledError):
        container.tunnel_manager.start_warp(accept_tos=True)


def test_codex_r1_store_strict_preserves_corrupt_inventory(tmp_path):
    """#4: Unreadable or malformed tunnels.json must never be overwritten by an import."""
    tm = TunnelManager(home=tmp_path)
    tm.import_wireguard("First", VALID_WG_CONF)
    tm.store_file.write_text("{not valid json", encoding="utf-8")
    before = tm.store_file.read_text(encoding="utf-8")
    with pytest.raises(TunnelError, match="Failed to read tunnels inventory"):
        tm.import_wireguard("Second", VALID_WG_CONF)
    assert tm.store_file.read_text(encoding="utf-8") == before

    tm.store_file.write_text('{"wireguard": [{"id": "bad"}]}', encoding="utf-8")
    before_schema = tm.store_file.read_text(encoding="utf-8")
    with pytest.raises(TunnelError, match="invalid WireGuard record"):
        tm.import_wireguard("Third", VALID_WG_CONF)
    assert tm.store_file.read_text(encoding="utf-8") == before_schema


def test_codex_r1_default_tunnel_dir_gitignored_and_manager_isolation(tmp_path, monkeypatch):
    """#6 & #7: /tunnels_data/ is ignored; managers freeze home and unlink only owned files."""
    repo_root = Path(__file__).resolve().parents[1]
    res = subprocess.run(
        ["git", "check-ignore", "--no-index", "tunnels_data/wireguard/wg_0123456789.conf"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr

    shared = tmp_path / "shared tunnels"
    m1 = TunnelManager(home=shared)
    m2 = TunnelManager(home=shared)
    other_home = tmp_path / "other"
    monkeypatch.setenv("FOXPROFILE_TUNNEL_HOME", str(other_home))
    assert m1.home_dir == shared.resolve()

    runtime = shared / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    f1 = runtime / "wp_owner1.conf"
    f2 = runtime / "wp_owner2.conf"
    f1.write_text("1", encoding="utf-8")
    f2.write_text("2", encoding="utf-8")
    m1._owned_runtime_files.add(f1)
    m2._owned_runtime_files.add(f2)
    m1.shutdown_all()
    assert not f1.exists()
    assert f2.exists()
    m2.shutdown_all()
    assert not f2.exists()


def test_codex_r1_relative_home_and_install_setup_oserror(tmp_path, monkeypatch):
    """#9 & #10: Relative homes resolve to absolute paths; mkdir/mkstemp errors map to TunnelError."""
    from src.services.tunnels import binaries as bin_mod

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FOXPROFILE_TUNNEL_HOME", "local tunnels")
    resolved = bin_mod.tunnel_home()
    assert resolved.is_absolute() and resolved == (tmp_path / "local tunnels").resolve()
    tm = TunnelManager()
    assert tm.home_dir == resolved
    tm.shutdown_all()

    def _boom_mkstemp(*_a, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(bin_mod.tempfile, "mkstemp", _boom_mkstemp)
    with pytest.raises(TunnelError, match="Failed to install"):
        bin_mod.install_binary("usque", confirm_download=True, home=tmp_path / "ro")


def test_codex_r1_bulk_proxy_assign_clears_tunnel_id(tmp_path, monkeypatch):
    """#2: Pool assign clears tunnel_id in the same save and restores both on rollback."""
    from src.services.profile.manager import ProfileManager
    from src.services.proxy.pool import ProxyPoolService

    pf = tmp_path / "profiles.json"
    dd = tmp_path / "data"
    pool_file = tmp_path / "proxies.json"
    import src.services.profile.manager as pm_mod

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(pf))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(dd))

    pm = ProfileManager()
    pm.add_profile("warp-prof", "", "windows", engine="camoufox", tunnel_id="warp")
    pool = ProxyPoolService(str(pool_file))
    added, _ = pool.bulk_import("http://user:pass@1.2.3.4:8080")
    assert added == 1

    # Force save failure -> both proxy and tunnel_id must roll back.
    real_save = pm.save_profiles
    monkeypatch.setattr(
        pm, "save_profiles", lambda **_kw: (_ for _ in ()).throw(OSError("io fail"))
    )
    with pytest.raises(OSError, match="io fail"):
        pool.assign_round_robin(["warp-prof"], pm, only_working=False)
    assert pm.profiles["warp-prof"].tunnel_id == "warp"
    assert not pm.profiles["warp-prof"].proxy

    # Successful assign clears tunnel_id cleanly.
    monkeypatch.setattr(pm, "save_profiles", real_save)
    assert pool.assign_round_robin(["warp-prof"], pm, only_working=False) == 1
    assert pm.profiles["warp-prof"].proxy == "http://user:pass@1.2.3.4:8080"
    assert pm.profiles["warp-prof"].tunnel_id is None


def test_codex_r1_owner_token_fencing_and_launcher_poll_release(monkeypatch):
    """#3: Poll reaping before notify_stopped releases once; old token cannot kill new lease."""
    from src.services.tunnels import manager as mgr_mod

    tm = TunnelManager(home=Path(os.getcwd()) / ".nonexistent-dummy")
    old_proc = MagicMock(pid=101)
    old_proc.poll.return_value = None
    new_proc = MagicMock(pid=202)
    new_proc.poll.return_value = None
    killed: list[int] = []
    monkeypatch.setattr(mgr_mod, "_terminate_proc", lambda p, _l: killed.append(p.pid))

    tm._profile_leases["p1"] = mgr_mod._RunningLease(
        "wg_1111111111", 1001, "u", "p", old_proc, owner_token="tok-1"
    )
    # Reassign to tok-2 before tok-1's release runs.
    tm._profile_leases["p1"] = mgr_mod._RunningLease(
        "wg_2222222222", 1002, "u", "p", new_proc, owner_token="tok-2"
    )
    tm.release_for_profile("p1", owner_token="tok-1")
    assert killed == []
    assert tm.active_proxy_for_profile("p1", expected_tunnel_id="wg_2222222222") is not None
    assert tm.active_proxy_for_profile("p1", expected_tunnel_id="wg_1111111111") is None
    tm.release_for_profile("p1", owner_token="tok-2")
    assert killed == [202]

    # WARP _warp_active_owners fencing: stale tok-1 must not detach tok-2.
    warp_proc = MagicMock(pid=303)
    warp_proc.poll.return_value = None
    tm._warp = mgr_mod._RunningLease("warp", 1003, "u", "p", warp_proc)
    tm._warp_active_owners["pw"] = "tok-2"
    tm.release_for_profile("pw", owner_token="tok-1")
    assert tm._warp_active_owners.get("pw") == "tok-2"
    tm.release_for_profile("pw", owner_token="tok-2")
    assert "pw" not in tm._warp_active_owners
    tm.shutdown_all()

    # Poll-before-notify in BrowserLauncher still releases exact owner_token once.
    mock_tm = MagicMock()
    mock_tm.acquire_for_profile.return_value = "http://u:p@127.0.0.1:45555"
    launcher = BrowserLauncher(tunnel_manager=mock_tm)
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdout = None
    proc.stdin = None
    monkeypatch.setattr("src.services.browser.launcher.spawn_browser", lambda *_a, **_kw: proc)
    monkeypatch.setattr("src.services.browser.launcher.wait_for_exit", lambda *_a: None)
    launcher.start_thread(Profile(name="p-exit", proxy=None, tunnel_id="warp"), lambda _m: None)
    deadline = time.monotonic() + 3
    while not launcher.is_running("p-exit") and time.monotonic() < deadline:
        time.sleep(0.02)
    assert launcher.is_running("p-exit")
    proc.poll.return_value = 0
    assert launcher.is_running("p-exit") is False
    tok = mock_tm.acquire_for_profile.call_args.kwargs["owner_token"]
    mock_tm.release_for_profile.assert_called_once_with("p-exit", owner_token=tok)


def test_codex_r2_delete_wireguard_refuses_assigned_and_persistent_save_error(
    tmp_path, monkeypatch
):
    """R2.2: Deleting an assigned tunnel returns 409; persistent save error returns 500 without losing state."""
    import src.services.profile.manager as pm_mod
    from src.services.profile.manager import ProfileManager

    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "TUNNEL_HOME", str(tmp_path / "tunnels"))
    monkeypatch.setattr(app_config, "PROXY_POOL_FILE", str(tmp_path / "proxies.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_FILE", str(tmp_path / "extensions.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_DIR", str(tmp_path / "extensions_data"))
    monkeypatch.setattr(app_config, "WARMING_FILE", str(tmp_path / "warming.json"))
    monkeypatch.setattr(app_config, "TOTP_VAULT_FILE", str(tmp_path / "totp_vault.json"))
    monkeypatch.setattr(app_config, "SECRETS_VAULT_FILE", str(tmp_path / "secrets_vault.json"))
    monkeypatch.setattr(app_config, "API_TOKEN", "")
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))

    container = Container()
    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    pm = container.profile_manager
    tm = container.tunnel_manager
    tid = tm.import_wireguard("DelWG", VALID_WG_CONF)["id"]
    pm.add_profile("a", "", "windows", engine="camoufox", tunnel_id=tid)
    pm.add_profile("b", "", "windows", engine="camoufox", tunnel_id=tid)

    r_busy = client.delete(f"/api/v1/tunnels/wireguard/{tid}")
    assert r_busy.status_code == 409
    assert "a" in r_busy.json()["detail"] and "b" in r_busy.json()["detail"]

    # Reload both stores from disk: nothing changed.
    reloaded_pm = ProfileManager()
    reloaded_tm = TunnelManager(home=tmp_path / "tunnels")
    assert reloaded_tm.has_tunnel(tid) is True
    assert reloaded_pm.profiles["a"].tunnel_id == tid
    assert reloaded_pm.profiles["b"].tunnel_id == tid

    # Unassign explicitly, then simulate persistent disk-full error on _save_records.
    assert client.patch("/api/v1/profiles/a", json={"tunnel_id": None}).status_code == 200
    assert client.patch("/api/v1/profiles/b", json={"tunnel_id": None}).status_code == 200
    real_save = tm._save_records
    monkeypatch.setattr(
        tm, "_save_records", lambda _records: (_ for _ in ()).throw(OSError("disk full"))
    )
    r_err = client.delete(f"/api/v1/tunnels/wireguard/{tid}")
    assert r_err.status_code == 500
    assert "disk full" in r_err.json()["detail"]

    reloaded_pm2 = ProfileManager()
    reloaded_tm2 = TunnelManager(home=tmp_path / "tunnels")
    assert reloaded_tm2.has_tunnel(tid) is True
    assert reloaded_pm2.profiles["a"].tunnel_id is None
    assert reloaded_pm2.profiles["b"].tunnel_id is None

    # Restore writes -> delete succeeds cleanly.
    monkeypatch.setattr(tm, "_save_records", real_save)
    r_ok = client.delete(f"/api/v1/tunnels/wireguard/{tid}")
    assert r_ok.status_code == 200
    assert r_ok.json() == {"deleted": tid, "unbound_profiles": []}
    assert TunnelManager(home=tmp_path / "tunnels").has_tunnel(tid) is False
    tm.shutdown_all()
    reloaded_tm.shutdown_all()
    reloaded_tm2.shutdown_all()


def test_codex_r1_ip_check_matches_expected_tunnel_id(tmp_path, monkeypatch):
    """#12: Active lease from tunnel A is not reused when saved route changed to B or Direct."""
    from src.services.tunnels import manager as mgr_mod

    tm = TunnelManager(home=tmp_path)
    proc = MagicMock(pid=303)
    proc.poll.return_value = None
    tm._profile_leases["p1"] = mgr_mod._RunningLease("wg_aaaaaaaaaa", 12345, "u", "p", proc)
    assert tm.active_proxy_for_profile("p1", expected_tunnel_id="wg_aaaaaaaaaa") is not None
    assert tm.active_proxy_for_profile("p1", expected_tunnel_id="wg_bbbbbbbbbb") is None
    assert tm.active_proxy_for_profile("p1", expected_tunnel_id="warp") is None
    monkeypatch.setattr(mgr_mod, "_terminate_proc", lambda *_a: None)
    tm.shutdown_all()


def test_codex_r1_start_warp_does_not_hold_lock_during_register(tmp_path, monkeypatch):
    """#17: Unrelated lock consumers proceed while usque register is running."""
    from src.services.tunnels import manager as mgr_mod

    tm = TunnelManager(home=tmp_path)
    bin_path = tmp_path / "usque"
    bin_path.write_text("stub", encoding="utf-8")
    monkeypatch.setattr(tm, "_require_binary", lambda _tool: bin_path)

    entered = threading.Event()
    release = threading.Event()

    def _fake_run(cmd, **_kw):
        entered.set()
        assert release.wait(timeout=5)
        cfg = Path(cmd[cmd.index("-c") + 1])
        cfg.write_text("{}", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    fake_proc = MagicMock(pid=404)
    fake_proc.poll.return_value = None
    fake_proc.stdout = None
    monkeypatch.setattr(mgr_mod.subprocess, "run", _fake_run)
    monkeypatch.setattr(mgr_mod, "_spawn_supervised", lambda *_a, **_kw: fake_proc)
    monkeypatch.setattr(mgr_mod, "_wait_for_tcp", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr(mgr_mod, "_terminate_proc", lambda *_a: None)

    err: list[Exception] = []

    def _worker():
        try:
            tm.start_warp(accept_tos=True)
        except Exception as exc:
            err.append(exc)

    th = threading.Thread(target=_worker)
    th.start()
    assert entered.wait(timeout=5)
    # Must not block waiting for register!
    acquired = tm._lock.acquire(timeout=1.0)
    assert acquired is True
    tm._lock.release()
    with pytest.raises(TunnelConflictError):
        tm.start_warp(accept_tos=True)
    release.set()
    th.join(timeout=5)
    assert not err
    assert tm.warp_status()["running"] is True
    tm.shutdown_all()


@pytest.mark.skipif(os.name == "nt", reason="POSIX parent-pipe watchdog test")
def test_codex_r1_posix_watchdog_kills_child_on_parent_sigkill(tmp_path):
    """#11: Killing the parent with SIGKILL terminates the supervised loopback listener."""
    port_file = tmp_path / "port.txt"
    pid_file = tmp_path / "child.pid"
    child_script = tmp_path / "listener.py"
    child_script.write_text(
        f"""import os, socket, time
s = socket.socket()
s.bind(("127.0.0.1", 0))
s.listen(1)
open({str(pid_file)!r}, "w").write(str(os.getpid()))
open({str(port_file)!r}, "w").write(str(s.getsockname()[1]))
time.sleep(30)
""",
        encoding="utf-8",
    )
    parent_script = tmp_path / "parent.py"
    parent_script.write_text(
        f"""import os, sys, time
from pathlib import Path
from src.services.tunnels.manager import _spawn_supervised
p = _spawn_supervised([{sys.executable!r}, {str(child_script)!r}], cwd=Path({str(tmp_path)!r}), env=os.environ.copy())
time.sleep(30)
""",
        encoding="utf-8",
    )
    repo_root = str(Path(__file__).resolve().parents[1])
    parent_env = {**os.environ, "PYTHONPATH": repo_root}
    parent = subprocess.Popen([sys.executable, str(parent_script)], env=parent_env)
    try:
        deadline = time.monotonic() + 5
        while not port_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert port_file.exists() and pid_file.exists()
        port = int(port_file.read_text(encoding="utf-8"))
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            pass
        os.kill(parent.pid, signal.SIGKILL)
        parent.wait(timeout=3)
        # Watchdog must close the child listener promptly after parent SIGKILL.
        closed = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    time.sleep(0.1)
            except OSError:
                closed = True
                break
        assert closed is True, "Supervised child listener stayed alive after parent SIGKILL"
    finally:
        with contextlib.suppress(Exception):
            parent.kill()


def test_codex_r1_tar_hardlink_and_drive_prefix_rejected(tmp_path):
    """Archive safety: TAR hardlink and Windows drive-prefix entries are rejected."""
    from src.services.tunnels import binaries as bin_mod

    arch = tmp_path / "bad.tar.gz"
    with tarfile.open(arch, "w:gz") as tf:
        lnk = tarfile.TarInfo("wireproxy")
        lnk.type = tarfile.LNKTYPE
        lnk.linkname = "/etc/passwd"
        tf.addfile(lnk)
    with pytest.raises(TunnelError, match="non-regular"):
        bin_mod._extract_targz_binary(arch, "wireproxy", tmp_path / "out")

    with pytest.raises(TunnelError, match="drive prefix"):
        bin_mod._validate_archive_member_name("C:/windows/evil.exe")

    assert bin_mod.TUNNEL_BINARIES["wireproxy"].repo == "https://github.com/windtf/wireproxy"

    # Pipe drainer bounds long lines cleanly without blocking.
    class _FakeStdout:
        def __init__(self):
            self._buf = b"A" * 4096 + b"\n"

        def readline(self, n=-1):
            if not self._buf:
                return b""
            if n is None or n < 0:
                out, self._buf = self._buf, b""
                return out
            nl = self._buf.find(b"\n")
            end = min(n, nl + 1) if nl >= 0 else n
            out, self._buf = self._buf[:end], self._buf[end:]
            return out

        def close(self):
            pass

    proc = MagicMock(stdout=_FakeStdout())
    tail = mgr_drainer_helper(proc)
    assert len(tail) >= 1 and all(len(line) <= 1024 for line in tail)


def test_codex_r1_probe_leases_tracked_in_delete_and_shutdown(tmp_path, monkeypatch):
    """#11: Active ephemeral_proxy blocks delete_wireguard and is terminated on shutdown_all()."""
    from src.services.tunnels import manager as mgr_mod

    tm = TunnelManager(home=tmp_path)
    tid = tm.import_wireguard("ProbeWG", VALID_WG_CONF)["id"]
    fake_proc = MagicMock(pid=888)
    fake_proc.poll.return_value = None
    fake_conf = tmp_path / "runtime" / "wp_probe.conf"
    fake_conf.parent.mkdir(parents=True, exist_ok=True)
    fake_conf.write_text("secret", encoding="utf-8")
    killed: list[int] = []

    def _fake_start(_tid, _owner, **_kw):
        tm._owned_runtime_files.add(fake_conf)
        return mgr_mod._RunningLease(
            tunnel_id=_tid,
            port=44445,
            username="u",
            password="p",
            proc=fake_proc,
            runtime_conf=fake_conf,
        )

    monkeypatch.setattr(tm, "_start_wireproxy", _fake_start)
    monkeypatch.setattr(mgr_mod, "_terminate_proc", lambda proc, _lbl: killed.append(proc.pid))

    with tm.ephemeral_proxy(tid):
        with pytest.raises(TunnelConflictError, match="active tunnel test"):
            tm.delete_wireguard(tid)
        tm.shutdown_all()
        assert 888 in killed
        assert not fake_conf.exists()


def mgr_drainer_helper(proc):
    from src.services.tunnels.manager import _start_pipe_drainer

    tail = _start_pipe_drainer(proc, "test")
    deadline = time.monotonic() + 2
    while not tail and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.05)
    return list(tail)


def test_codex_r2_rename_refused_while_launching_and_key_frozen(tmp_path, monkeypatch):
    """R2.1: Renaming a starting profile returns 409; in-place name mutation still cleans original key."""
    import src.services.browser.launcher as launch_mod
    import src.services.profile.manager as pm_mod

    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "TUNNEL_HOME", str(tmp_path / "tunnels"))
    monkeypatch.setattr(app_config, "PROXY_POOL_FILE", str(tmp_path / "proxies.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_FILE", str(tmp_path / "extensions.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_DIR", str(tmp_path / "extensions_data"))
    monkeypatch.setattr(app_config, "WARMING_FILE", str(tmp_path / "warming.json"))
    monkeypatch.setattr(app_config, "TOTP_VAULT_FILE", str(tmp_path / "totp_vault.json"))
    monkeypatch.setattr(app_config, "SECRETS_VAULT_FILE", str(tmp_path / "secrets_vault.json"))
    monkeypatch.setattr(app_config, "API_TOKEN", "")
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))

    container = Container()
    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    tm = container.tunnel_manager
    bl = container.browser_launcher
    tid = tm.import_wireguard("RaceRenameWG", VALID_WG_CONF)["id"]
    assert client.post("/api/v1/profiles", json={"name": "A", "tunnel_id": tid}).status_code == 201

    entered = threading.Event()
    release = threading.Event()
    released_calls: list[tuple[str, str | None]] = []

    def _paused_acquire(pname, _tid, *, owner_token=None):
        entered.set()
        assert release.wait(timeout=5)
        return "http://u:p@127.0.0.1:45678"

    def _record_release(pname, *, owner_token=None):
        released_calls.append((pname, owner_token))

    monkeypatch.setattr(tm, "acquire_for_profile", _paused_acquire)
    monkeypatch.setattr(tm, "release_for_profile", _record_release)
    monkeypatch.setattr(
        launch_mod,
        "spawn_browser",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("spawn boom")),
    )

    launch_thread = threading.Thread(
        target=lambda: client.post("/api/v1/browser/A/launch?wait=false")
    )
    launch_thread.start()
    assert entered.wait(timeout=5)

    r_ren = client.patch("/api/v1/profiles/A", json={"name": "B"})
    assert r_ren.status_code == 409
    assert "Stop the browser before renaming" in r_ren.json()["detail"]

    release.set()
    launch_thread.join(timeout=5)
    assert "A" not in bl._busy
    assert len(released_calls) == 1 and released_calls[0][0] == "A"

    # Direct start_thread with in-place profile.name mutation during acquire_for_profile.
    released_direct: list[tuple[str, str | None]] = []
    direct_tm = MagicMock()
    direct_bl = BrowserLauncher(tunnel_manager=direct_tm)
    mut_prof = Profile(name="OrigA", tunnel_id=tid)

    def _mutate_acquire(pname, _tid, *, owner_token=None):
        mut_prof.name = "MutatedB"
        return "http://u:p@127.0.0.1:45679"

    direct_tm.acquire_for_profile.side_effect = _mutate_acquire
    direct_tm.release_for_profile.side_effect = lambda pname, owner_token=None: (
        released_direct.append((pname, owner_token))
    )

    assert direct_bl.start_thread(mut_prof, lambda _m: None) is True
    assert "OrigA" not in direct_bl._busy
    assert len(released_direct) == 1 and released_direct[0][0] == "OrigA"
    tm.shutdown_all()


def test_codex_r2_strict_inventory_rejects_empty_dict_symlink_bad_fields_with_500(
    tmp_path, monkeypatch
):
    """R2.3: Strict inventory rejects {}, dangling symlinks, and bad field types with 500; bad conf stays 400."""
    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "TUNNEL_HOME", str(tmp_path / "tunnels"))
    monkeypatch.setattr(app_config, "PROXY_POOL_FILE", str(tmp_path / "proxies.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_FILE", str(tmp_path / "extensions.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_DIR", str(tmp_path / "extensions_data"))
    monkeypatch.setattr(app_config, "WARMING_FILE", str(tmp_path / "warming.json"))
    monkeypatch.setattr(app_config, "TOTP_VAULT_FILE", str(tmp_path / "totp_vault.json"))
    monkeypatch.setattr(app_config, "SECRETS_VAULT_FILE", str(tmp_path / "secrets_vault.json"))
    monkeypatch.setattr(app_config, "API_TOKEN", "")

    container = Container()
    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    tm = container.tunnel_manager
    store = tm.store_file
    store.parent.mkdir(parents=True, exist_ok=True)

    # 1. Empty object {} must be rejected with 500 and preserved.
    store.write_text("{}", encoding="utf-8")
    r_empty = client.post(
        "/api/v1/tunnels/wireguard", json={"name": "Empty", "config_text": VALID_WG_CONF}
    )
    assert r_empty.status_code == 500
    assert store.read_text(encoding="utf-8") == "{}"

    # 2. Invalid WireGuard field types (peer_count, created_at, warnings) -> 500 on import, safe GET list.
    for bad_payload in (
        {"wireguard": [{"id": "wg_0123456789", "name": "BadPeer", "peer_count": "oops"}]},
        {"wireguard": [{"id": "wg_0123456789", "name": "BadTime", "created_at": "NaN"}]},
        {"wireguard": [{"id": "wg_0123456789", "name": "BadWarn", "warnings": "not-a-list"}]},
        {"wireguard": [{"id": "wg_0123456789", "name": "BoolPeer", "peer_count": True}]},
    ):
        raw = json.dumps(bad_payload)
        store.write_text(raw, encoding="utf-8")
        r_bad_field = client.post(
            "/api/v1/tunnels/wireguard", json={"name": "Next", "config_text": VALID_WG_CONF}
        )
        assert r_bad_field.status_code == 500
        assert store.read_text(encoding="utf-8") == raw
        r_list = client.get("/api/v1/tunnels")
        assert r_list.status_code == 200
        assert r_list.json()["wireguard"] == []

    # 3. Dangling symlink must be rejected with 500 and left intact (POSIX).
    if os.name != "nt":
        store.unlink()
        missing_target = tmp_path / "nonexistent-target.json"
        store.symlink_to(missing_target)
        r_link = client.post(
            "/api/v1/tunnels/wireguard", json={"name": "Link", "config_text": VALID_WG_CONF}
        )
        assert r_link.status_code == 500
        assert store.is_symlink()
        assert Path(os.readlink(store)) == missing_target
        store.unlink()

    # 4. Invalid config_text still returns 400 (bad input vs 500 store error).
    r_conf = client.post(
        "/api/v1/tunnels/wireguard", json={"name": "BadConf", "config_text": "not-a-wg-conf"}
    )
    assert r_conf.status_code == 400
    tm.shutdown_all()


def test_codex_r2_win32_job_supervision_fails_closed(tmp_path, monkeypatch):
    """R2.4: Missing job, missing _handle, or failed AssignProcessToJobObject terminate child & raise TunnelError."""
    import ctypes

    from src.services.tunnels import manager as mgr_mod

    monkeypatch.setattr(mgr_mod.sys, "platform", "win32")
    monkeypatch.setattr(mgr_mod.os, "name", "nt")

    def _make_fake_proc(handle=1234):
        proc = MagicMock(pid=999)
        proc._handle = handle
        proc.poll.return_value = None
        proc.stdin = MagicMock()
        proc.stdout = MagicMock()
        return proc

    # (a) Missing job object fails before Popen is even called
    popen_a = MagicMock()
    monkeypatch.setattr(mgr_mod.subprocess, "Popen", popen_a)
    monkeypatch.setattr(mgr_mod, "_ensure_win32_job_object", lambda: None)
    with pytest.raises(TunnelError, match="Windows Job Object"):
        mgr_mod._spawn_supervised(["dummy.exe"], cwd=tmp_path, env={})
    popen_a.assert_not_called()

    # (b) Missing _handle
    proc_b = _make_fake_proc(handle=None)
    monkeypatch.setattr(mgr_mod.subprocess, "Popen", lambda *_a, **_kw: proc_b)
    monkeypatch.setattr(mgr_mod, "_ensure_win32_job_object", lambda: 777)
    with pytest.raises(TunnelError, match="handle unavailable"):
        mgr_mod._spawn_supervised(["dummy.exe"], cwd=tmp_path, env={})
    proc_b.terminate.assert_called_once()
    proc_b.wait.assert_called_once()
    proc_b.stdin.close.assert_called_once()
    proc_b.stdout.close.assert_called_once()

    # (c) AssignProcessToJobObject returns 0
    proc_c = _make_fake_proc(handle=1234)
    monkeypatch.setattr(mgr_mod.subprocess, "Popen", lambda *_a, **_kw: proc_c)
    monkeypatch.setattr(mgr_mod, "_ensure_win32_job_object", lambda: 777)
    fake_k32 = MagicMock()
    fake_k32.AssignProcessToJobObject.return_value = 0
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: fake_k32, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    with pytest.raises(TunnelError, match="winerr=5"):
        mgr_mod._spawn_supervised(["dummy.exe"], cwd=tmp_path, env={})
    proc_c.terminate.assert_called_once()
    proc_c.wait.assert_called_once()
    proc_c.stdin.close.assert_called_once()
    proc_c.stdout.close.assert_called_once()


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows Job Object parent-exit test")
def test_codex_r2_win32_job_kills_child_on_parent_exit(tmp_path):
    """R2.4: Hard-killing the parent process on Windows terminates the Job-attached listener."""
    port_file = tmp_path / "port.txt"
    child_script = tmp_path / "listener.py"
    child_script.write_text(
        f"""import socket, time
s = socket.socket()
s.bind(("127.0.0.1", 0))
s.listen(1)
open({str(port_file)!r}, "w").write(str(s.getsockname()[1]))
time.sleep(30)
""",
        encoding="utf-8",
    )
    parent_script = tmp_path / "parent.py"
    parent_script.write_text(
        f"""import os, sys, time
from pathlib import Path
from src.services.tunnels.manager import _spawn_supervised
p = _spawn_supervised([{sys.executable!r}, {str(child_script)!r}], cwd=Path({str(tmp_path)!r}), env=os.environ.copy())
time.sleep(30)
""",
        encoding="utf-8",
    )
    repo_root = str(Path(__file__).resolve().parents[1])
    parent_env = {**os.environ, "PYTHONPATH": repo_root}
    parent = subprocess.Popen([sys.executable, str(parent_script)], env=parent_env)
    try:
        deadline = time.monotonic() + 5
        while not port_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert port_file.exists()
        port = int(port_file.read_text(encoding="utf-8"))
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            pass
        parent.kill()
        parent.wait(timeout=3)
        closed = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    time.sleep(0.1)
            except OSError:
                closed = True
                break
        assert closed is True, "Supervised child listener stayed alive after parent kill"
    finally:
        with contextlib.suppress(Exception):
            parent.kill()


def test_codex_r2_ip_check_snapshot_survives_concurrent_switch_to_direct(tmp_path, monkeypatch):
    """R2.5: ip-check uses one locked route snapshot when profile switches to Direct mid-request."""
    import src.api.routes.profiles as profiles_route
    import src.services.profile.manager as pm_mod
    from src.services.proxy.geo_check import GeoCheckResult

    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "TUNNEL_HOME", str(tmp_path / "tunnels"))
    monkeypatch.setattr(app_config, "PROXY_POOL_FILE", str(tmp_path / "proxies.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_FILE", str(tmp_path / "extensions.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_DIR", str(tmp_path / "extensions_data"))
    monkeypatch.setattr(app_config, "WARMING_FILE", str(tmp_path / "warming.json"))
    monkeypatch.setattr(app_config, "TOTP_VAULT_FILE", str(tmp_path / "totp_vault.json"))
    monkeypatch.setattr(app_config, "SECRETS_VAULT_FILE", str(tmp_path / "secrets_vault.json"))
    monkeypatch.setattr(app_config, "API_TOKEN", "")
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))

    container = Container()
    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    pm = container.profile_manager
    tm = container.tunnel_manager
    tid = tm.import_wireguard("SnapWG", VALID_WG_CONF)["id"]
    pm.add_profile("snap-p", "", "windows", engine="camoufox", tunnel_id=tid)

    ephemeral_calls: list[str] = []

    def _lookup_miss_then_switch(_pname, expected_tunnel_id=None):
        assert expected_tunnel_id == tid
        pm.patch_profile("snap-p", tunnel_id=None)
        return None

    @contextlib.contextmanager
    def _fake_ephemeral(got_tid):
        ephemeral_calls.append(got_tid)
        yield "http://u:p@127.0.0.1:44111"

    monkeypatch.setattr(tm, "active_proxy_for_profile", _lookup_miss_then_switch)
    monkeypatch.setattr(tm, "ephemeral_proxy", _fake_ephemeral)
    monkeypatch.setattr(
        profiles_route,
        "check_geo",
        lambda *_a, **_kw: GeoCheckResult(
            exit_ip="203.0.113.10",
            country="US",
            auto_timezone="UTC",
            suggested_locale="en-US",
            timezone="UTC",
            timezone_pinned=False,
            locale="en-US",
            locale_pinned=False,
            sources=[],
            warnings=[],
        ),
    )

    resp = client.get("/api/v1/profiles/snap-p/ip-check")
    assert resp.status_code == 200, resp.text
    assert ephemeral_calls == [tid]
    assert pm.profiles["snap-p"].tunnel_id is None
    tm.shutdown_all()


def test_codex_r2_stop_warp_conflict_while_starting(tmp_path, monkeypatch):
    """R2.6: stop_warp returns TunnelConflictError / HTTP 409 while WARP startup is in flight."""
    from src.services.tunnels import manager as mgr_mod

    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "TUNNEL_HOME", str(tmp_path / "tunnels"))
    monkeypatch.setattr(app_config, "PROXY_POOL_FILE", str(tmp_path / "proxies.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_FILE", str(tmp_path / "extensions.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_DIR", str(tmp_path / "extensions_data"))
    monkeypatch.setattr(app_config, "WARMING_FILE", str(tmp_path / "warming.json"))
    monkeypatch.setattr(app_config, "TOTP_VAULT_FILE", str(tmp_path / "totp_vault.json"))
    monkeypatch.setattr(app_config, "SECRETS_VAULT_FILE", str(tmp_path / "secrets_vault.json"))
    monkeypatch.setattr(app_config, "API_TOKEN", "")

    container = Container()
    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    tm = container.tunnel_manager
    tm.warp_dir.mkdir(parents=True, exist_ok=True)
    tm.warp_config_file.write_text("{}", encoding="utf-8")
    bin_path = tmp_path / "usque"
    bin_path.write_text("stub", encoding="utf-8")
    monkeypatch.setattr(tm, "_require_binary", lambda _tool: bin_path)

    entered = threading.Event()
    release = threading.Event()
    fake_proc = MagicMock(pid=505)
    fake_proc.poll.return_value = None
    fake_proc.stdout = None
    monkeypatch.setattr(mgr_mod, "_spawn_supervised", lambda *_a, **_kw: fake_proc)

    def _gated_wait(*_a, **_kw):
        entered.set()
        assert release.wait(timeout=5)
        return True, ""

    monkeypatch.setattr(mgr_mod, "_wait_for_tcp", _gated_wait)
    monkeypatch.setattr(mgr_mod, "_terminate_proc", lambda *_a: None)

    errors: list[Exception] = []

    def _starter():
        try:
            tm.start_warp(accept_tos=True)
        except Exception as exc:
            errors.append(exc)

    th = threading.Thread(target=_starter)
    th.start()
    assert entered.wait(timeout=5)

    with pytest.raises(TunnelConflictError):
        tm.stop_warp()
    r_stop = client.post("/api/v1/tunnels/warp/stop", json={"force": True})
    assert r_stop.status_code == 409

    release.set()
    th.join(timeout=5)
    assert not errors
    assert tm.warp_status()["running"] is True
    assert tm.stop_warp()["running"] is False
    tm.shutdown_all()


def test_codex_r3_replacement_profile_rejected_instead_of_stale_direct_spawn(tmp_path, monkeypatch):
    """R3.1: Rename A->B + recreate A(WG) while previous launch cleans up must reject stale Direct launch with 409."""
    import src.services.browser.launcher as launch_mod
    import src.services.profile.manager as pm_mod

    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "TUNNEL_HOME", str(tmp_path / "tunnels"))
    monkeypatch.setattr(app_config, "PROXY_POOL_FILE", str(tmp_path / "proxies.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_FILE", str(tmp_path / "extensions.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_DIR", str(tmp_path / "extensions_data"))
    monkeypatch.setattr(app_config, "WARMING_FILE", str(tmp_path / "warming.json"))
    monkeypatch.setattr(app_config, "TOTP_VAULT_FILE", str(tmp_path / "totp_vault.json"))
    monkeypatch.setattr(app_config, "SECRETS_VAULT_FILE", str(tmp_path / "secrets_vault.json"))
    monkeypatch.setattr(app_config, "API_TOKEN", "")
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))

    container = Container()
    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    tm = container.tunnel_manager
    bl = container.browser_launcher
    tid = tm.import_wireguard("ReplaceWG", VALID_WG_CONF)["id"]
    assert client.post("/api/v1/profiles", json={"name": "A", "tunnel_id": tid}).status_code == 201
    # Switch A to Direct for next launch while an exited session still needs proxy cleanup.
    assert client.patch("/api/v1/profiles/A", json={"tunnel_id": None}).status_code == 200

    entered = threading.Event()
    release = threading.Event()
    dead_proc = MagicMock(pid=606)
    dead_proc.poll.return_value = 0

    def _paused_releaser():
        entered.set()
        assert release.wait(timeout=5)

    bl._active_sessions["A"] = dead_proc
    bl._tunnel_releasers["A"] = _paused_releaser

    spawned: list[object] = []
    acquired: list[tuple[str, str]] = []
    monkeypatch.setattr(launch_mod, "spawn_browser", lambda p, **_kw: spawned.append(p))
    monkeypatch.setattr(
        tm,
        "acquire_for_profile",
        lambda pname, t_id, **_kw: acquired.append((pname, t_id)) or "http://127.0.0.1:45555",
    )

    resp_box: list[object] = []

    def _launch_old_a():
        resp_box.append(client.post("/api/v1/browser/A/launch?wait=false"))

    th = threading.Thread(target=_launch_old_a)
    try:
        th.start()
        assert entered.wait(timeout=5)

        # Rename A -> B and create a fresh replacement A bound to WireGuard.
        assert client.patch("/api/v1/profiles/A", json={"name": "B"}).status_code == 200
        assert (
            client.post("/api/v1/profiles", json={"name": "A", "tunnel_id": tid}).status_code == 201
        )
    finally:
        release.set()
        th.join(timeout=5)
    assert len(resp_box) == 1
    assert resp_box[0].status_code == 409
    assert "Profile changed while starting" in resp_box[0].json()["detail"]
    assert spawned == []
    assert acquired == []
    assert "A" not in bl._busy
    # Also verify legacy profile (instance_id=None) replaced with a new profile of identical fields is rejected (409).
    pm = container.profile_manager
    with pm._lock:
        pm._profile_instance_id.pop("A", None)
        pm.save_profiles()
    entered.clear()
    release.clear()
    resp_box.clear()
    bl._active_sessions["A"] = dead_proc
    bl._tunnel_releasers["A"] = _paused_releaser
    th_legacy = threading.Thread(target=_launch_old_a)
    try:
        th_legacy.start()
        assert entered.wait(timeout=5)
        assert client.patch("/api/v1/profiles/A", json={"name": "C"}).status_code == 200
        assert (
            client.post("/api/v1/profiles", json={"name": "A", "tunnel_id": tid}).status_code == 201
        )
    finally:
        release.set()
        th_legacy.join(timeout=5)
    assert len(resp_box) == 1
    assert resp_box[0].status_code == 409
    assert spawned == []
    assert acquired == []
    assert "A" not in bl._busy
    tm.shutdown_all()


def test_codex_r3_failed_launch_cleanup_does_not_release_retry_reservation(tmp_path, monkeypatch):
    """R3.2: Failed pre-registration launch keeps _busy until finally (single release) so retries cannot lose it."""
    import src.services.profile.manager as pm_mod
    from src.services.browser.launcher import ProfileBusyError

    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "TUNNEL_HOME", str(tmp_path / "tunnels"))
    monkeypatch.setattr(app_config, "PROXY_POOL_FILE", str(tmp_path / "proxies.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_FILE", str(tmp_path / "extensions.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_DIR", str(tmp_path / "extensions_data"))
    monkeypatch.setattr(app_config, "WARMING_FILE", str(tmp_path / "warming.json"))
    monkeypatch.setattr(app_config, "TOTP_VAULT_FILE", str(tmp_path / "totp_vault.json"))
    monkeypatch.setattr(app_config, "SECRETS_VAULT_FILE", str(tmp_path / "secrets_vault.json"))
    monkeypatch.setattr(app_config, "API_TOKEN", "")
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))

    container = Container()
    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    tm = container.tunnel_manager
    bl = container.browser_launcher
    tid = tm.import_wireguard("BusyRetryWG", VALID_WG_CONF)["id"]
    assert client.post("/api/v1/profiles", json={"name": "A", "tunnel_id": tid}).status_code == 201

    err_log_entered = threading.Event()
    err_log_release = threading.Event()
    retry_entered = threading.Event()
    retry_release = threading.Event()
    attempt = {"n": 0}

    def _acq(_pname, _tid, **_kw):
        attempt["n"] += 1
        if attempt["n"] == 1:
            raise RuntimeError("acq boom")
        retry_entered.set()
        assert retry_release.wait(timeout=5)
        raise RuntimeError("retry done")

    def _log(msg: str):
        if "acq boom" in msg:
            err_log_entered.set()
            assert err_log_release.wait(timeout=5)

    monkeypatch.setattr(tm, "acquire_for_profile", _acq)
    prof = container.profile_manager.get_profile("A")
    assert prof is not None

    t1 = threading.Thread(target=lambda: bl.start_thread(prof, _log))
    try:
        t1.start()
        assert err_log_entered.wait(timeout=5)

        # Attempt 1 is still unwinding inside error_starting log_callback: _busy must stay held.
        assert "A" in bl._busy
        with pytest.raises(ProfileBusyError):
            bl.start_thread(prof, lambda _m: None)
        assert client.patch("/api/v1/profiles/A", json={"name": "B"}).status_code == 409
    finally:
        err_log_release.set()
        t1.join(timeout=5)
    assert "A" not in bl._busy

    # Now Attempt 2 holds _busy while blocked in acquire_for_profile; rename is still refused.
    t2 = threading.Thread(target=lambda: bl.start_thread(prof, lambda _m: None))
    try:
        t2.start()
        assert retry_entered.wait(timeout=5)
        assert "A" in bl._busy
        assert client.patch("/api/v1/profiles/A", json={"name": "B"}).status_code == 409
    finally:
        retry_release.set()
        t2.join(timeout=5)
    assert "A" not in bl._busy
    tm.shutdown_all()


def _setup_r4_isolated_app(tmp_path, monkeypatch):
    import src.services.profile.manager as pm_mod

    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "TUNNEL_HOME", str(tmp_path / "tunnels"))
    monkeypatch.setattr(app_config, "PROXY_POOL_FILE", str(tmp_path / "proxies.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_FILE", str(tmp_path / "extensions.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_DIR", str(tmp_path / "extensions_data"))
    monkeypatch.setattr(app_config, "WARMING_FILE", str(tmp_path / "warming.json"))
    monkeypatch.setattr(app_config, "TOTP_VAULT_FILE", str(tmp_path / "totp_vault.json"))
    monkeypatch.setattr(app_config, "SECRETS_VAULT_FILE", str(tmp_path / "secrets_vault.json"))
    monkeypatch.setattr(app_config, "API_TOKEN", "")
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    container = Container()
    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    return container, client


def test_codex_r4_delete_blocked_during_tunnel_startup_then_succeeds_after_release(
    tmp_path, monkeypatch
):
    """R4.1: DELETE returns 409 while tunnel startup holds bl._busy, then succeeds after stop."""
    import src.services.browser.launcher as launcher_mod

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    tm = container.tunnel_manager
    pm = container.profile_manager
    bl = container.browser_launcher
    tid1 = tm.import_wireguard("DelGuardWG1", VALID_WG_CONF)["id"]
    assert client.post("/api/v1/profiles", json={"name": "A", "tunnel_id": tid1}).status_code == 201
    initial_instance = pm.current_profile_instance_id("A")

    acq_entered = threading.Event()
    acq_release = threading.Event()
    spawned_proxies: list[str] = []

    def _acq(_pname, tid, **_kw):
        acq_entered.set()
        assert acq_release.wait(timeout=5)
        return f"socks5://127.0.0.1:41001#{tid}"

    class _FakeProc:
        def __init__(self):
            self.pid = -1
            self.stdout = io.StringIO("")
            self._alive = True

        def poll(self):
            return None if self._alive else 0

        def terminate(self):
            self._alive = False

        def kill(self):
            self._alive = False

        def wait(self, timeout=None):
            self._alive = False
            return 0

    def _spawn(profile, **_kw):
        spawned_proxies.append(profile.proxy)
        return _FakeProc()

    monkeypatch.setattr(tm, "acquire_for_profile", _acq)
    monkeypatch.setattr(launcher_mod, "spawn_browser", _spawn)

    launch_res: dict[str, int] = {}

    def _run_launch() -> None:
        launch_res["status"] = client.post("/api/v1/browser/A/launch?wait=false").status_code

    t_launch = threading.Thread(target=_run_launch)
    try:
        t_launch.start()
        assert acq_entered.wait(timeout=5)
        assert "A" in bl._busy

        r_del = client.delete("/api/v1/profiles/A")
        assert r_del.status_code == 409
        kept = pm.get_profile("A")
        assert kept is not None
        assert kept.tunnel_id == tid1
        assert pm.current_profile_instance_id("A") == initial_instance
    finally:
        acq_release.set()
        t_launch.join(timeout=5)

    assert launch_res["status"] == 202
    assert spawned_proxies == [f"socks5://127.0.0.1:41001#{tid1}"]
    assert "A" not in bl._busy
    bl.stop_profile("A")
    assert client.delete("/api/v1/profiles/A").status_code == 200
    assert pm.get_profile("A") is None
    tm.shutdown_all()


def test_codex_r4_import_overwrite_blocked_during_tunnel_startup_then_succeeds_after_release(
    tmp_path, monkeypatch
):
    """R4.1: ZIP overwrite (exact and case-variant) returns 409 while tunnel startup holds _busy."""
    import src.services.browser.launcher as launcher_mod

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    tm = container.tunnel_manager
    pm = container.profile_manager
    bl = container.browser_launcher
    tid1 = tm.import_wireguard("ImpGuardWG1", VALID_WG_CONF)["id"]
    assert (
        client.post("/api/v1/profiles", json={"name": "Alpha", "tunnel_id": tid1}).status_code
        == 201
    )
    initial_instance = pm.current_profile_instance_id("Alpha")

    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    ok, exported_zip = pm.export_profile("Alpha", str(export_dir), include_data=False)
    assert ok

    def _rewrite_zip_meta(src_zip: str, dst_zip: Path, **updates) -> str:
        rewritten = False
        with zipfile.ZipFile(src_zip, "r") as zin, zipfile.ZipFile(dst_zip, "w") as zout:
            for item in zin.infolist():
                raw = zin.read(item.filename)
                if item.filename == "profile.json":
                    meta = json.loads(raw.decode("utf-8"))
                    meta.update(updates)
                    raw = json.dumps(meta).encode("utf-8")
                    rewritten = True
                zout.writestr(item, raw)
        assert rewritten, "profile.json not found in exported archive"
        return str(dst_zip)

    from src.services.profile.transfer import read_profile_meta

    exact_zip = _rewrite_zip_meta(exported_zip, tmp_path / "alpha_direct.zip", tunnel_id=None)
    case_zip = _rewrite_zip_meta(
        exported_zip, tmp_path / "alpha_lower.zip", name="alpha", tunnel_id=None
    )
    assert read_profile_meta(exact_zip)["name"] == "Alpha"
    assert read_profile_meta(exact_zip)["tunnel_id"] is None
    assert read_profile_meta(case_zip)["name"] == "alpha"
    assert read_profile_meta(case_zip)["tunnel_id"] is None

    acq_entered = threading.Event()
    acq_release = threading.Event()
    spawned_proxies: list[str] = []

    def _acq(_pname, tid, **_kw):
        acq_entered.set()
        assert acq_release.wait(timeout=5)
        return f"socks5://127.0.0.1:41002#{tid}"

    class _FakeProc:
        def __init__(self):
            self.pid = -1
            self.stdout = io.StringIO("")
            self._alive = True

        def poll(self):
            return None if self._alive else 0

        def terminate(self):
            self._alive = False

        def kill(self):
            self._alive = False

        def wait(self, timeout=None):
            self._alive = False
            return 0

    def _spawn(profile, **_kw):
        spawned_proxies.append(profile.proxy)
        return _FakeProc()

    monkeypatch.setattr(tm, "acquire_for_profile", _acq)
    monkeypatch.setattr(launcher_mod, "spawn_browser", _spawn)

    launch_res: dict[str, int] = {}

    def _run_launch() -> None:
        launch_res["status"] = client.post("/api/v1/browser/Alpha/launch?wait=false").status_code

    t_launch = threading.Thread(target=_run_launch)
    try:
        t_launch.start()
        assert acq_entered.wait(timeout=5)
        assert "Alpha" in bl._busy

        r_exact = client.post(
            "/api/v1/profiles/import", json={"zip_path": exact_zip, "overwrite": True}
        )
        r_case = client.post(
            "/api/v1/profiles/import", json={"zip_path": case_zip, "overwrite": True}
        )
        assert r_exact.status_code == 409
        assert r_case.status_code == 409
        kept = pm.get_profile("Alpha")
        assert kept is not None
        assert kept.tunnel_id == tid1
        assert pm.current_profile_instance_id("Alpha") == initial_instance
    finally:
        acq_release.set()
        t_launch.join(timeout=5)

    assert launch_res["status"] == 202
    assert spawned_proxies == [f"socks5://127.0.0.1:41002#{tid1}"]
    assert "Alpha" not in bl._busy
    bl.stop_profile("Alpha")

    r_after = client.post("/api/v1/profiles/import", json={"zip_path": case_zip, "overwrite": True})
    assert r_after.status_code == 200
    body = r_after.json()
    assert body["success"] is True
    assert body["profile_name"] == "alpha"
    replaced = pm.get_profile("alpha")
    assert replaced is not None
    assert replaced.tunnel_id is None
    assert pm.get_profile("Alpha") is None
    new_instance = pm.current_profile_instance_id("alpha")
    assert new_instance is not None
    assert new_instance != initial_instance
    tm.shutdown_all()


@pytest.mark.parametrize("headless_opt", [True, None])
def test_codex_r4_warming_skips_replaced_profile_during_exit_cleanup(
    tmp_path, monkeypatch, headless_opt
):
    """R4.2: Both warming launch branches skip a target replaced during exited-browser cleanup."""
    import src.services.browser.launcher as launcher_mod
    from src.services.warming.scheduler import WarmingSchedulerService

    container, _client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    tm = container.tunnel_manager
    pm = container.profile_manager
    bl = container.browser_launcher
    tid = tm.import_wireguard("WarmGuardWG", VALID_WG_CONF)["id"]
    assert pm.add_profile("A", "", "windows")

    # Simulate an earlier exited WireGuard launch whose tunnel releaser pauses inside is_running("A").
    cleanup_entered = threading.Event()
    cleanup_release = threading.Event()

    class _ExitedProc:
        def poll(self):
            return 0

    def _blocking_releaser():
        cleanup_entered.set()
        assert cleanup_release.wait(timeout=5)

    with bl._lock:
        bl._active_sessions["A"] = _ExitedProc()
        bl._tunnel_releasers["A"] = _blocking_releaser

    spawned: list[object] = []
    acquired: list[tuple[str, str]] = []
    monkeypatch.setattr(
        tm,
        "acquire_for_profile",
        lambda pname, tid_val, **_kw: acquired.append((pname, tid_val)) or "socks5://127.0.0.1:1",
    )
    monkeypatch.setattr(launcher_mod, "spawn_browser", lambda prof, **_kw: spawned.append(prof))

    ws = WarmingSchedulerService(str(tmp_path / "warming.json"))
    logs: list[str] = []
    task = ws.add_task(
        name="R4 Warm",
        profile_names=["A"],
        preset="custom",
        custom_urls=["https://example.com"],
        duration_minutes=1,
        headless=headless_opt,
    )
    assert task is not None
    cancel_ev = threading.Event()
    ws._cancel_flags[task.id] = cancel_ev

    t = threading.Thread(
        target=lambda: ws._execute_task(task, cancel_ev, pm, bl, logs.append, 0.1, None)
    )
    try:
        t.start()
        assert cleanup_entered.wait(timeout=5)
        assert pm.delete_profile("A") is True
        assert pm.add_profile("A", "", "windows", tunnel_id=tid)
    finally:
        cleanup_release.set()
        t.join(timeout=5)

    assert spawned == []
    assert acquired == []
    assert any("Skipped changed profile 'A'" in line for line in logs), logs
    assert "A" not in bl._busy
    assert "A" not in ws._profile_launched_by_warming
    with ws._lease_lock:
        assert ws._profile_active_users.get("A", 0) == 0
    tm.shutdown_all()


def _start_r5_control_recorder(on_request: threading.Event | None = None):
    """Spin up a loopback HTTP control recorder returning {'ok': True, 'result': {...}, 'page_id': 'p1'}."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    recorded: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except ValueError:
                payload = {}
            recorded.append({"path": self.path, "payload": payload})
            url = (payload.get("params") or {}).get("url") or "https://example.com/"
            body = json.dumps({"ok": True, "result": {"url": url}, "page_id": "p1"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            if on_request is not None:
                on_request.set()

        def log_message(self, _fmt, *_args):
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, thread, recorded


class _R5FakeAliveProc:
    """Fake browser stdout emitting CONTROL + BROWSER_STARTED then waiting for terminate/kill."""

    def __init__(self, control_port: int, token: str = "r5-tok"):
        self.pid = -1
        self._stop_ev = threading.Event()
        self._lines = [f"CONTROL:{control_port}:{token}\n", "BROWSER_STARTED\n"]
        self._idx = 0
        self.stdout = self

    def readline(self) -> str:
        if self._idx < len(self._lines):
            line = self._lines[self._idx]
            self._idx += 1
            return line
        self._stop_ev.wait(timeout=5)
        return ""

    def poll(self):
        return 0 if self._stop_ev.is_set() else None

    def terminate(self):
        self._stop_ev.set()

    def kill(self):
        self._stop_ev.set()

    def wait(self, timeout=None):
        self._stop_ev.wait(timeout=timeout)
        return 0 if self._stop_ev.is_set() else None


@pytest.mark.parametrize("headless_opt", [True, None])
def test_codex_r5_warming_skips_manually_launched_replacement_during_exit_cleanup(
    tmp_path, monkeypatch, headless_opt
):
    """R5.1 (Path B): When manual launch wins during exit cleanup, warming skips without control/stop."""
    import src.services.browser.launcher as launcher_mod
    from src.services.warming.scheduler import WarmingSchedulerService

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    tm = container.tunnel_manager
    pm = container.profile_manager
    bl = container.browser_launcher
    tid = tm.import_wireguard("R5WarmWG", VALID_WG_CONF)["id"]
    assert pm.add_profile("A", "", "windows", tunnel_id=tid)

    cleanup_entered = threading.Event()
    cleanup_release = threading.Event()

    class _ExitedProc:
        def poll(self):
            return 0

    def _blocking_releaser():
        cleanup_entered.set()
        assert cleanup_release.wait(timeout=5)

    with bl._lock:
        bl._active_sessions["A"] = _ExitedProc()
        bl._tunnel_releasers["A"] = _blocking_releaser

    server, ctrl_port, srv_thread, recorded_actions = _start_r5_control_recorder()
    spawned: list[_R5FakeAliveProc] = []

    def _spawn(_profile, **_kw):
        proc = _R5FakeAliveProc(ctrl_port)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(launcher_mod, "spawn_browser", _spawn)

    ws = WarmingSchedulerService(str(tmp_path / "warming.json"))
    logs: list[str] = []
    task = ws.add_task(
        name="R5 Warm Race",
        profile_names=["A"],
        preset="custom",
        custom_urls=["https://example.com"],
        duration_minutes=1,
        headless=headless_opt,
    )
    assert task is not None
    cancel_ev = threading.Event()
    ws._cancel_flags[task.id] = cancel_ev

    t_warm = threading.Thread(
        target=lambda: ws._execute_task(task, cancel_ev, pm, bl, logs.append, 0.1, None)
    )
    try:
        t_warm.start()
        assert cleanup_entered.wait(timeout=5)
        assert client.delete("/api/v1/profiles/A").status_code == 200
        assert client.post("/api/v1/profiles", json={"name": "A"}).status_code == 201
        r_manual = client.post("/api/v1/browser/A/launch?wait=true")
        assert r_manual.status_code == 200
        assert bl.is_running("A") is True
        cleanup_release.set()
        t_warm.join(timeout=5)
        assert not t_warm.is_alive()

        assert recorded_actions == []
        assert len(spawned) == 1
        assert bl.is_running("A") is True
        assert any("Skipped changed profile 'A'" in line for line in logs), logs
        assert "A" not in bl._busy
        assert "A" not in ws._profile_launched_by_warming
        with ws._lease_lock:
            assert ws._profile_active_users.get("A", 0) == 0
            assert "A" not in ws._profile_script_owners
    finally:
        cleanup_release.set()
        if t_warm.is_alive():
            t_warm.join(timeout=5)
        bl.stop_profile("A")
        for p in spawned:
            p.terminate()
        server.shutdown()
        server.server_close()
        srv_thread.join(timeout=5)
        tm.shutdown_all()


@pytest.mark.parametrize("headless_opt", [True, None])
def test_codex_r5_warming_skips_already_running_replacement_before_lease(
    tmp_path, monkeypatch, headless_opt
):
    """R5.1 (Path A): When replacement is already running before lease check, warming skips without control/stop."""
    import src.services.browser.launcher as launcher_mod
    import src.services.warming.scheduler as scheduler_mod
    from src.services.warming.scheduler import WarmingSchedulerService

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    tm = container.tunnel_manager
    pm = container.profile_manager
    bl = container.browser_launcher
    tid = tm.import_wireguard("R5ReuseWG", VALID_WG_CONF)["id"]
    assert pm.add_profile("A", "", "windows", tunnel_id=tid)

    server, ctrl_port, srv_thread, recorded_actions = _start_r5_control_recorder()
    spawned: list[_R5FakeAliveProc] = []

    def _spawn(_profile, **_kw):
        proc = _R5FakeAliveProc(ctrl_port)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(launcher_mod, "spawn_browser", _spawn)

    ws = WarmingSchedulerService(str(tmp_path / "warming.json"))
    snap_done = threading.Event()
    orig_snapshot = scheduler_mod.snapshot_launch_profile

    def _wrapped_snapshot(pm_arg, name_arg):
        res = orig_snapshot(pm_arg, name_arg)
        snap_done.set()
        return res

    monkeypatch.setattr(scheduler_mod, "snapshot_launch_profile", _wrapped_snapshot)

    logs: list[str] = []
    task = ws.add_task(
        name="R5 Warm Already Running",
        profile_names=["A"],
        preset="custom",
        custom_urls=["https://example.com"],
        duration_minutes=1,
        headless=headless_opt,
    )
    assert task is not None
    cancel_ev = threading.Event()
    ws._cancel_flags[task.id] = cancel_ev

    t_warm = threading.Thread(
        target=lambda: ws._execute_task(task, cancel_ev, pm, bl, logs.append, 0.1, None)
    )
    lease_held = False
    try:
        # Hold _lease_lock so warming snapshots old A, then pauses before checking bl.is_running("A").
        ws._lease_lock.acquire()
        lease_held = True
        t_warm.start()
        assert snap_done.wait(timeout=5)
        assert client.delete("/api/v1/profiles/A").status_code == 200
        assert client.post("/api/v1/profiles", json={"name": "A"}).status_code == 201
        r_manual = client.post("/api/v1/browser/A/launch?wait=true")
        assert r_manual.status_code == 200
        assert bl.is_running("A") is True
        ws._lease_lock.release()
        lease_held = False

        t_warm.join(timeout=5)
        assert not t_warm.is_alive()
        assert recorded_actions == []
        assert len(spawned) == 1
        assert bl.is_running("A") is True
        assert any("Skipped changed profile 'A'" in line for line in logs), logs
        assert not any("reusing existing browser window" in line for line in logs), logs
        assert "A" not in bl._busy
        assert "A" not in ws._profile_launched_by_warming
        with ws._lease_lock:
            assert ws._profile_active_users.get("A", 0) == 0
            assert "A" not in ws._profile_script_owners
    finally:
        if lease_held:
            ws._lease_lock.release()
        if t_warm.is_alive():
            t_warm.join(timeout=5)
        bl.stop_profile("A")
        for p in spawned:
            p.terminate()
        server.shutdown()
        server.server_close()
        srv_thread.join(timeout=5)
        tm.shutdown_all()


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def _shutdown_recorders(*entries) -> None:
    for srv, srv_thread in entries:
        srv.shutdown()
        srv.server_close()
        srv_thread.join(timeout=5)


def test_codex_r6_launcher_expected_session_id_guards_control_and_stop(monkeypatch):
    """R6: BrowserLauncher enforces expected_session_id atomically across control, wait, and stop."""
    import src.services.browser.launcher as launcher_mod
    from src.services.browser.launcher import BrowserControlError, BrowserLauncher

    srv1, port1, t1, rec1 = _start_r5_control_recorder()
    srv2, port2, t2, rec2 = _start_r5_control_recorder()
    spawned: list[_R5FakeAliveProc] = []
    ports = [port1, port2]

    def _spawn(_profile, **_kw):
        proc = _R5FakeAliveProc(ports[len(spawned)])
        spawned.append(proc)
        return proc

    monkeypatch.setattr(launcher_mod, "spawn_browser", _spawn)
    bl = BrowserLauncher()
    assigned: list[int] = []
    try:
        assert bl.start_thread(
            Profile(name="A"),
            lambda _m: None,
            on_session_assigned=assigned.append,
        )
        assert len(assigned) == 1
        sid1 = assigned[0]
        assert bl.wait_for_launch("A", 5.0, expected_session_id=sid1) == (True, None)
        assert bl.active_session_id("A") == sid1
        assert bl.wait_for_launch("A", 5.0, expected_session_id=sid1 + 99)[0] is False

        with pytest.raises(BrowserControlError) as exc_ctrl:
            bl.control(
                "A", "navigate", {"url": "https://example.com/"}, expected_session_id=sid1 + 1
            )
        assert exc_ctrl.value.status == 409
        assert exc_ctrl.value.error_code == "session_changed"
        assert exc_ctrl.value.unknown_state is True
        assert rec1 == []

        assert bl.stop_profile("A", expected_session_id=sid1 + 1) is False
        assert bl.is_running("A") is True

        res = bl.control("A", "navigate", {"url": "https://example.com/"}, expected_session_id=sid1)
        assert res == {"url": "https://example.com/"}
        assert len(rec1) == 1

        assert bl.stop_profile("A", expected_session_id=sid1) is True
        assert bl.active_session_id("A") is None

        assert bl.start_thread(
            Profile(name="A"),
            lambda _m: None,
            on_session_assigned=assigned.append,
        )
        sid2 = assigned[1]
        assert sid2 != sid1
        assert bl.wait_for_launch("A", 5.0, expected_session_id=sid2) == (True, None)
        assert bl.stop_profile("A", expected_session_id=sid1) is False
        assert bl.is_running("A") is True
        assert rec2 == []
        assert bl.stop_profile("A", expected_session_id=sid2) is True
        assert bl.is_running("A") is False
    finally:
        bl.stop_profile("A")
        for p in spawned:
            p.terminate()
        _shutdown_recorders((srv1, t1), (srv2, t2))


@pytest.mark.parametrize("headless_opt", [True, None])
def test_codex_r6_delayed_first_action_does_not_hit_replacement_path_a(
    tmp_path, monkeypatch, headless_opt
):
    """R6.1 (Path A): Delayed first action after wait does not navigate a replacement browser."""
    import src.services.browser.launcher as launcher_mod

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    tm = container.tunnel_manager
    bl = container.browser_launcher
    ws = container.warming_scheduler
    tid = tm.import_wireguard("R6PathAWG", VALID_WG_CONF)["id"]
    monkeypatch.setattr(
        tm, "acquire_for_profile", lambda _n, t, **_kw: f"socks5://127.0.0.1:41010#{t}"
    )
    monkeypatch.setattr(tm, "release_for_profile", lambda _n, **_kw: None)
    assert client.post("/api/v1/profiles", json={"name": "A", "tunnel_id": tid}).status_code == 201

    srv1, port1, t1, rec1 = _start_r5_control_recorder()
    srv2, port2, t2, rec2 = _start_r5_control_recorder()
    spawned: list[_R5FakeAliveProc] = []
    ports = [port1, port2]

    def _spawn(_profile, **_kw):
        proc = _R5FakeAliveProc(ports[len(spawned)])
        spawned.append(proc)
        return proc

    monkeypatch.setattr(launcher_mod, "spawn_browser", _spawn)
    try:
        assert client.post("/api/v1/browser/A/launch?wait=true").status_code == 200
        r_task = client.post(
            "/api/v1/warming/tasks",
            json={
                "name": "R6 Delayed Path A",
                "profile_names": ["A"],
                "preset": "script",
                "script_steps": [
                    {"action": "wait", "seconds": 1.2},
                    {"action": "navigate", "url": "https://example.com/"},
                ],
                "duration_minutes": 1,
                "headless": headless_opt,
            },
        )
        assert r_task.status_code == 201
        task_id = r_task.json()["id"]
        assert client.post(f"/api/v1/warming/tasks/{task_id}/run").status_code == 200

        # Waiting for script ownership then acquiring _lease_lock proves snapshot check passed.
        assert _wait_until(lambda: "A" in ws._profile_script_owners)
        with ws._lease_lock:
            pass

        assert client.post("/api/v1/browser/A/stop").status_code == 200
        assert client.delete("/api/v1/profiles/A").status_code == 200
        assert client.post("/api/v1/profiles", json={"name": "A"}).status_code == 201
        assert client.post("/api/v1/browser/A/launch?wait=true").status_code == 200
        assert len(spawned) == 2

        assert _wait_until(lambda: task_id not in ws._cancel_flags, timeout=6.0)
        task = ws.get_task(task_id)
        assert task is not None
        assert rec1 == []
        assert rec2 == []
        assert task.status == "failed"
        assert "Interrupted (0/1 profiles)" in (task.last_result or "")
        assert bl.is_running("A") is True
        assert spawned[1].poll() is None
        assert "A" not in bl._busy
        assert "A" not in ws._profile_launched_by_warming
        with ws._lease_lock:
            assert ws._profile_active_users.get("A", 0) == 0
            assert "A" not in ws._profile_script_owners
    finally:
        bl.stop_profile("A")
        for p in spawned:
            p.terminate()
        _shutdown_recorders((srv1, t1), (srv2, t2))
        tm.shutdown_all()


@pytest.mark.parametrize("headless_opt", [True, None])
def test_codex_r6_delayed_first_action_does_not_hit_replacement_path_b(
    tmp_path, monkeypatch, headless_opt
):
    """R6.1 (Path B): Delayed first action after manual same-profile win does not hit replacement."""
    import src.services.browser.launcher as launcher_mod

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    tm = container.tunnel_manager
    pm = container.profile_manager
    bl = container.browser_launcher
    ws = container.warming_scheduler
    tid = tm.import_wireguard("R6PathBWG", VALID_WG_CONF)["id"]
    monkeypatch.setattr(
        tm, "acquire_for_profile", lambda _n, t, **_kw: f"socks5://127.0.0.1:41011#{t}"
    )
    monkeypatch.setattr(tm, "release_for_profile", lambda _n, **_kw: None)
    assert client.post("/api/v1/profiles", json={"name": "A", "tunnel_id": tid}).status_code == 201

    cleanup_entered = threading.Event()
    cleanup_release = threading.Event()

    class _ExitedProc:
        def poll(self):
            return 0

    def _blocking_releaser():
        cleanup_entered.set()
        assert cleanup_release.wait(timeout=5)

    with bl._lock:
        bl._active_sessions["A"] = _ExitedProc()
        bl._tunnel_releasers["A"] = _blocking_releaser

    srv1, port1, t1, rec1 = _start_r5_control_recorder()
    srv2, port2, t2, rec2 = _start_r5_control_recorder()
    spawned: list[_R5FakeAliveProc] = []
    ports = [port1, port2]

    def _spawn(_profile, **_kw):
        proc = _R5FakeAliveProc(ports[len(spawned)])
        spawned.append(proc)
        return proc

    monkeypatch.setattr(launcher_mod, "spawn_browser", _spawn)
    task = ws.add_task(
        name="R6 Delayed Path B",
        profile_names=["A"],
        preset="script",
        script_steps=[
            {"action": "wait", "seconds": 1.2},
            {"action": "navigate", "url": "https://example.com/"},
        ],
        duration_minutes=1,
        headless=headless_opt,
    )
    assert task is not None
    outcome: list[bool] = []
    t_warm = threading.Thread(target=lambda: outcome.append(ws.execute_task_sync(task.id, pm, bl)))
    try:
        t_warm.start()
        assert cleanup_entered.wait(timeout=5)
        # Same-profile manual launch wins start_thread (returns False for warming).
        assert client.post("/api/v1/browser/A/launch?wait=true").status_code == 200
        cleanup_release.set()

        assert _wait_until(lambda: "A" in ws._profile_script_owners)
        with ws._lease_lock:
            pass
        assert client.post("/api/v1/browser/A/stop").status_code == 200
        assert client.delete("/api/v1/profiles/A").status_code == 200
        assert client.post("/api/v1/profiles", json={"name": "A"}).status_code == 201
        assert client.post("/api/v1/browser/A/launch?wait=true").status_code == 200
        assert len(spawned) == 2

        t_warm.join(timeout=6)
        assert not t_warm.is_alive()
        assert outcome == [False]
        assert rec1 == []
        assert rec2 == []
        assert task.status == "failed"
        assert "Interrupted (0/1 profiles)" in (task.last_result or "")
        assert bl.is_running("A") is True
        assert spawned[1].poll() is None
        assert "A" not in bl._busy
        assert "A" not in ws._profile_launched_by_warming
        with ws._lease_lock:
            assert ws._profile_active_users.get("A", 0) == 0
            assert "A" not in ws._profile_script_owners
    finally:
        cleanup_release.set()
        if t_warm.is_alive():
            t_warm.join(timeout=5)
        bl.stop_profile("A")
        for p in spawned:
            p.terminate()
        _shutdown_recorders((srv1, t1), (srv2, t2))
        tm.shutdown_all()


@pytest.mark.parametrize("headless_opt", [True, None])
def test_codex_r6_warming_cleanup_preserves_manual_relaunch_same_instance(
    tmp_path, monkeypatch, headless_opt
):
    """R6.2: Warming-owned cleanup leaves a manually relaunched browser alive even with unchanged instance ID."""
    import src.services.browser.launcher as launcher_mod

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    tm = container.tunnel_manager
    bl = container.browser_launcher
    ws = container.warming_scheduler
    tid = tm.import_wireguard("R6CleanupWG", VALID_WG_CONF)["id"]
    monkeypatch.setattr(
        tm, "acquire_for_profile", lambda _n, t, **_kw: f"socks5://127.0.0.1:41012#{t}"
    )
    monkeypatch.setattr(tm, "release_for_profile", lambda _n, **_kw: None)
    assert client.post("/api/v1/profiles", json={"name": "A", "tunnel_id": tid}).status_code == 201

    first_action_seen = threading.Event()
    srv1, port1, t1, rec1 = _start_r5_control_recorder(on_request=first_action_seen)
    srv2, port2, t2, rec2 = _start_r5_control_recorder()
    spawned: list[_R5FakeAliveProc] = []
    ports = [port1, port2]

    def _spawn(_profile, **_kw):
        proc = _R5FakeAliveProc(ports[len(spawned)])
        spawned.append(proc)
        return proc

    monkeypatch.setattr(launcher_mod, "spawn_browser", _spawn)
    try:
        r_task = client.post(
            "/api/v1/warming/tasks",
            json={
                "name": "R6 Cleanup Relaunch",
                "profile_names": ["A"],
                "preset": "script",
                "script_steps": [
                    {"action": "navigate", "url": "https://example.com/"},
                    {"action": "wait", "seconds": 1.2},
                ],
                "duration_minutes": 1,
                "headless": headless_opt,
            },
        )
        assert r_task.status_code == 201
        task_id = r_task.json()["id"]
        assert client.post(f"/api/v1/warming/tasks/{task_id}/run").status_code == 200
        assert first_action_seen.wait(timeout=5)

        # Stop and manually relaunch A without deleting it (profile instance_id unchanged).
        assert client.post("/api/v1/browser/A/stop").status_code == 200
        assert client.post("/api/v1/browser/A/launch?wait=true").status_code == 200
        assert len(spawned) == 2

        assert _wait_until(lambda: task_id not in ws._cancel_flags, timeout=6.0)
        assert len(rec1) == 1
        assert rec2 == []
        assert spawned[0].poll() == 0
        assert spawned[1].poll() is None
        assert bl.is_running("A") is True
        assert "A" not in ws._profile_launched_by_warming
        assert "A" not in bl._busy
        with ws._lease_lock:
            assert ws._profile_active_users.get("A", 0) == 0
            assert "A" not in ws._profile_script_owners
    finally:
        bl.stop_profile("A")
        for p in spawned:
            p.terminate()
        _shutdown_recorders((srv1, t1), (srv2, t2))
        tm.shutdown_all()


@pytest.mark.parametrize("headless_opt", [True, None])
def test_codex_r6_warming_owned_wait_first_replacement_no_control_no_stop(
    tmp_path, monkeypatch, headless_opt
):
    """R6.1 + R6.2: Warming-owned wait-first task neither navigates nor stops a replaced profile."""
    import src.services.browser.launcher as launcher_mod

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    tm = container.tunnel_manager
    bl = container.browser_launcher
    ws = container.warming_scheduler
    tid = tm.import_wireguard("R6OwnedWG", VALID_WG_CONF)["id"]
    monkeypatch.setattr(
        tm, "acquire_for_profile", lambda _n, t, **_kw: f"socks5://127.0.0.1:41013#{t}"
    )
    monkeypatch.setattr(tm, "release_for_profile", lambda _n, **_kw: None)
    assert client.post("/api/v1/profiles", json={"name": "A", "tunnel_id": tid}).status_code == 201

    srv1, port1, t1, rec1 = _start_r5_control_recorder()
    srv2, port2, t2, rec2 = _start_r5_control_recorder()
    spawned: list[_R5FakeAliveProc] = []
    ports = [port1, port2]

    def _spawn(_profile, **_kw):
        proc = _R5FakeAliveProc(ports[len(spawned)])
        spawned.append(proc)
        return proc

    monkeypatch.setattr(launcher_mod, "spawn_browser", _spawn)
    try:
        r_task = client.post(
            "/api/v1/warming/tasks",
            json={
                "name": "R6 Owned Wait First",
                "profile_names": ["A"],
                "preset": "script",
                "script_steps": [
                    {"action": "wait", "seconds": 1.2},
                    {"action": "navigate", "url": "https://example.com/"},
                ],
                "duration_minutes": 1,
                "headless": headless_opt,
            },
        )
        assert r_task.status_code == 201
        task_id = r_task.json()["id"]
        assert client.post(f"/api/v1/warming/tasks/{task_id}/run").status_code == 200

        assert _wait_until(lambda: len(spawned) == 1)
        assert bl._launch_results["A"].settled.wait(timeout=5)
        with ws._lease_lock:
            pass

        assert client.post("/api/v1/browser/A/stop").status_code == 200
        assert client.delete("/api/v1/profiles/A").status_code == 200
        assert client.post("/api/v1/profiles", json={"name": "A"}).status_code == 201
        assert client.post("/api/v1/browser/A/launch?wait=true").status_code == 200
        assert len(spawned) == 2

        assert _wait_until(lambda: task_id not in ws._cancel_flags, timeout=6.0)
        task = ws.get_task(task_id)
        assert task is not None
        assert rec1 == []
        assert rec2 == []
        assert task.status == "failed"
        assert "Interrupted (0/1 profiles)" in (task.last_result or "")
        assert bl.is_running("A") is True
        assert spawned[1].poll() is None
        assert "A" not in ws._profile_launched_by_warming
        assert "A" not in bl._busy
        with ws._lease_lock:
            assert ws._profile_active_users.get("A", 0) == 0
            assert "A" not in ws._profile_script_owners
    finally:
        bl.stop_profile("A")
        for p in spawned:
            p.terminate()
        _shutdown_recorders((srv1, t1), (srv2, t2))
        tm.shutdown_all()


def test_codex_r6_custom_url_warming_aborts_on_session_change_and_normal_owned_stop_still_works(
    tmp_path, monkeypatch
):
    """R6: Normal warming-owned launch still stops itself; custom-URL warming aborts on session swap."""
    import src.services.browser.launcher as launcher_mod

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    tm = container.tunnel_manager
    pm = container.profile_manager
    bl = container.browser_launcher
    ws = container.warming_scheduler
    assert client.post("/api/v1/profiles", json={"name": "A"}).status_code == 201

    nav_entered = threading.Event()
    srv1, port1, t1, rec1 = _start_r5_control_recorder()
    srv_swap, port_swap, t_swap, rec_swap = _start_r5_control_recorder(on_request=nav_entered)
    srv3, port3, t3, rec3 = _start_r5_control_recorder()
    spawned: list[_R5FakeAliveProc] = []
    ports = [port1, port_swap, port3]

    def _spawn(_profile, **_kw):
        proc = _R5FakeAliveProc(ports[len(spawned)])
        spawned.append(proc)
        return proc

    monkeypatch.setattr(launcher_mod, "spawn_browser", _spawn)
    try:
        # (a) Normal warming-owned launch stops its own browser when finished.
        normal_task = ws.add_task(
            name="R6 Normal Owned Stop",
            profile_names=["A"],
            preset="script",
            script_steps=[{"action": "navigate", "url": "https://example.com/"}],
            duration_minutes=1,
        )
        assert normal_task is not None
        assert ws.execute_task_sync(normal_task.id, pm, bl) is True
        assert len(rec1) == 1
        assert bl.is_running("A") is False
        assert "A" not in ws._profile_launched_by_warming

        # (b) Custom-URL warming interrupts without sending scroll/navigate to a replacement session.
        custom_task = ws.add_task(
            name="R6 Custom URL Swap",
            profile_names=["A"],
            preset="custom",
            custom_urls=["https://example.com/"],
            duration_minutes=1,
        )
        assert custom_task is not None
        outcome: list[bool] = []
        t_custom = threading.Thread(
            target=lambda: outcome.append(ws.execute_task_sync(custom_task.id, pm, bl))
        )
        t_custom.start()
        assert nav_entered.wait(timeout=5)
        assert client.post("/api/v1/browser/A/stop").status_code == 200
        assert client.post("/api/v1/browser/A/launch?wait=true").status_code == 200
        t_custom.join(timeout=6)
        assert not t_custom.is_alive()
        assert outcome == [False]
        assert len(rec_swap) == 1
        assert rec3 == []
        assert custom_task.status == "failed"
        assert "Interrupted (0/1 profiles)" in (custom_task.last_result or "")
        assert bl.is_running("A") is True
        assert "A" not in ws._profile_launched_by_warming
    finally:
        bl.stop_profile("A")
        for p in spawned:
            p.terminate()
        _shutdown_recorders((srv1, t1), (srv_swap, t_swap), (srv3, t3))
        tm.shutdown_all()


@pytest.mark.parametrize("headless_opt", [True, None])
def test_codex_r7_stale_cleanup_preserves_next_warming_owner_and_releases_tunnel(
    tmp_path, monkeypatch, headless_opt
):
    """R7.1: Stale cleanup from task 1 must not clear task 2's warming owner or leak its tunnel."""
    import src.services.browser.launcher as launcher_mod

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    tm = container.tunnel_manager
    bl = container.browser_launcher
    ws = container.warming_scheduler
    tid = tm.import_wireguard("R7OverlapWG", VALID_WG_CONF)["id"]

    tunnel_lock = threading.Lock()
    active_tunnel_owners: set[str] = set()

    def _acquire(_n, t, owner_token=None, **_kw):
        with tunnel_lock:
            if owner_token is not None:
                active_tunnel_owners.add(owner_token)
        return f"socks5://127.0.0.1:41017#{t}"

    def _release(_n, owner_token=None, **_kw):
        with tunnel_lock:
            if owner_token is not None:
                active_tunnel_owners.discard(owner_token)

    monkeypatch.setattr(tm, "acquire_for_profile", _acquire)
    monkeypatch.setattr(tm, "release_for_profile", _release)
    assert client.post("/api/v1/profiles", json={"name": "A", "tunnel_id": tid}).status_code == 201

    stop_lock = threading.Lock()
    stop_calls: list[tuple[str, int | None, bool]] = []
    orig_stop_profile = bl.stop_profile

    def _wrapped_stop_profile(name: str, timeout: int = 5, *, expected_session_id=None) -> bool:
        res = orig_stop_profile(name, timeout=timeout, expected_session_id=expected_session_id)
        with stop_lock:
            stop_calls.append((name, expected_session_id, res))
        return res

    monkeypatch.setattr(bl, "stop_profile", _wrapped_stop_profile)

    t1_nav_seen = threading.Event()
    t2_nav_seen = threading.Event()
    t1_paused = threading.Event()
    t1_release = threading.Event()
    t2_paused = threading.Event()
    t2_release = threading.Event()
    pause_lock = threading.Lock()
    saw_t1_pause = False
    saw_t2_pause = False
    orig_is_running = bl.is_running

    def _wrapped_is_running(name: str) -> bool:
        nonlocal saw_t1_pause, saw_t2_pause
        live = orig_is_running(name)
        from_scheduler = (
            sys._getframe(1).f_globals.get("__name__") == "src.services.warming.scheduler"
        )
        if name == "A" and from_scheduler:
            pause_ev: threading.Event | None = None
            wait_ev: threading.Event | None = None
            with pause_lock:
                if not live and not saw_t1_pause:
                    saw_t1_pause = True
                    pause_ev, wait_ev = t1_paused, t1_release
                elif live and saw_t1_pause and not saw_t2_pause:
                    saw_t2_pause = True
                    pause_ev, wait_ev = t2_paused, t2_release
            if pause_ev is not None and wait_ev is not None:
                pause_ev.set()
                wait_ev.wait(timeout=10)
        return live

    monkeypatch.setattr(bl, "is_running", _wrapped_is_running)

    srv1, port1, t1_srv, rec1 = _start_r5_control_recorder(on_request=t1_nav_seen)
    srv2, port2, t2_srv, rec2 = _start_r5_control_recorder(on_request=t2_nav_seen)
    spawned: list[_R5FakeAliveProc] = []
    ports = [port1, port2]

    def _spawn(_profile, **_kw):
        proc = _R5FakeAliveProc(ports[len(spawned)])
        spawned.append(proc)
        return proc

    monkeypatch.setattr(launcher_mod, "spawn_browser", _spawn)
    try:
        r_t1 = client.post(
            "/api/v1/warming/tasks",
            json={
                "name": "R7 Task 1",
                "profile_names": ["A"],
                "preset": "script",
                "script_steps": [
                    {"action": "navigate", "url": "https://example.com/1"},
                    {"action": "wait", "seconds": 1.2},
                ],
                "duration_minutes": 1,
                "headless": headless_opt,
            },
        )
        r_t2 = client.post(
            "/api/v1/warming/tasks",
            json={
                "name": "R7 Task 2",
                "profile_names": ["A"],
                "preset": "script",
                "script_steps": [
                    {"action": "navigate", "url": "https://example.com/2"},
                ],
                "duration_minutes": 1,
                "headless": headless_opt,
            },
        )
        assert r_t1.status_code == 201 and r_t2.status_code == 201
        t1_id = r_t1.json()["id"]
        t2_id = r_t2.json()["id"]

        # 1. Task 1 launches session 1, navigates, gets stopped externally, pauses in cleanup.
        assert client.post(f"/api/v1/warming/tasks/{t1_id}/run").status_code == 200
        assert t1_nav_seen.wait(timeout=5)
        assert client.post("/api/v1/browser/A/stop").status_code == 200
        assert t1_paused.wait(timeout=5)

        # 2. Task 2 launches session 2, navigates, and pauses in cleanup with session 2 live.
        assert client.post(f"/api/v1/warming/tasks/{t2_id}/run").status_code == 200
        assert t2_nav_seen.wait(timeout=5)
        assert t2_paused.wait(timeout=5)

        sid2 = ws._profile_launched_by_warming.get("A")
        assert sid2 is not None
        assert len(spawned) == 2
        with tunnel_lock:
            assert len(active_tunnel_owners) == 1

        # 3. Resume task 1 first; it must not pop task 2's ownership record.
        t1_release.set()
        assert _wait_until(lambda: t1_id not in ws._cancel_flags, timeout=6.0)
        assert ws._profile_launched_by_warming.get("A") == sid2
        assert orig_is_running("A") is True
        with tunnel_lock:
            assert len(active_tunnel_owners) == 1

        # 4. Resume task 2; it must close session 2 exactly once and release the tunnel owner.
        t2_release.set()
        assert _wait_until(lambda: t2_id not in ws._cancel_flags, timeout=6.0)

        task1 = ws.get_task(t1_id)
        task2 = ws.get_task(t2_id)
        assert task1 is not None and task2 is not None
        assert task1.status == "completed" and "OK (1/1 profiles)" in (task1.last_result or "")
        assert task2.status == "completed" and "OK (1/1 profiles)" in (task2.last_result or "")
        assert len(rec1) == 1 and len(rec2) == 1
        assert spawned[0].poll() == 0
        assert spawned[1].poll() == 0
        assert orig_is_running("A") is False
        with stop_lock:
            assert len(stop_calls) == 2
            assert [c for c in stop_calls if c[1] == sid2] == [("A", sid2, True)]
        with tunnel_lock:
            assert active_tunnel_owners == set()
        assert "A" not in ws._profile_launched_by_warming
        assert "A" not in bl._busy
        with ws._lease_lock:
            assert ws._profile_active_users.get("A", 0) == 0
            assert "A" not in ws._profile_script_owners
        assert ws._cancel_flags == {}
    finally:
        t1_release.set()
        t2_release.set()
        orig_stop_profile("A")
        for p in spawned:
            p.terminate()
        _shutdown_recorders((srv1, t1_srv), (srv2, t2_srv))
        tm.shutdown_all()


def test_codex_r7_legacy_none_owner_cleanup_still_stops_profile(tmp_path):
    """R7.1: Legacy launchers storing None owner remain distinct from _NO_OWNED_SESSION."""
    from src.services.warming.scheduler import WarmingSchedulerService

    class _FakePM:
        def get_profile(self, name: str):
            return {"name": name} if name == "A" else None

    class _LegacyBL:
        def __init__(self) -> None:
            self.running = False
            self.stops: list[str] = []

        def is_running(self, name: str) -> bool:
            return self.running

        def start_thread(self, profile, log, **_kw) -> bool:
            self.running = True
            return True

        def wait_for_launch(self, name: str, timeout: float = 45.0):
            return True, None

        def control(self, name: str, action: str, payload: dict, timeout: float = 15.0):
            return {"ok": True, "url": payload.get("url", "https://example.com/")}

        def stop_profile(self, name: str) -> bool:
            self.stops.append(name)
            self.running = False
            return True

    ws = WarmingSchedulerService(file_path=str(tmp_path / "warming.json"))
    bl = _LegacyBL()
    task = ws.add_task(
        name="R7 Legacy None Owner",
        profile_names=["A"],
        preset="script",
        script_steps=[{"action": "navigate", "url": "https://example.com/"}],
        duration_minutes=1,
    )
    assert task is not None
    assert ws.execute_task_sync(task.id, _FakePM(), bl) is True
    assert bl.stops == ["A"]
    assert bl.running is False
    assert "A" not in ws._profile_launched_by_warming


def test_app_lifespan_shuts_down_browsers_before_tunnels(tmp_path, monkeypatch):
    """Lifespan teardown terminates browsers before killing userspace VPN tunnels."""
    container, _client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    order: list[str] = []
    orig_bl_shutdown = container.browser_launcher.shutdown_all
    orig_tm_shutdown = container.tunnel_manager.shutdown_all

    def _bl_shutdown() -> None:
        order.append("browser")
        orig_bl_shutdown()

    def _tm_shutdown() -> None:
        order.append("tunnel")
        orig_tm_shutdown()

    monkeypatch.setattr(container.browser_launcher, "shutdown_all", _bl_shutdown)
    monkeypatch.setattr(container.tunnel_manager, "shutdown_all", _tm_shutdown)
    with TestClient(create_app(container), base_url="http://127.0.0.1"):
        pass
    assert order == ["browser", "tunnel"]


# ---------------------------------------------------------------------------
# Codex PR #115 Round 1 fixes (8 P1 + 7 P2) — TDD regression tests
# ---------------------------------------------------------------------------


def test_p1_3_malformed_wireguard_import_redacts_secrets_in_http_400(tmp_path, monkeypatch):
    """P1-3: Malformed WireGuard imports never echo private keys or rejected tokens in HTTP 400."""
    _container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    secret_priv = base64.b64encode(b"\xab" * 32).decode("ascii")
    secret_psk = base64.b64encode(b"\xcd" * 32).decode("ascii")
    secret_tok = "SecretTokenValue987654321"
    bad_payloads = [
        # Missing PrivateKey label (base64 key with '=' parsed as directive name)
        (
            f"[Interface]\n{secret_priv}\nAddress = 10.2.0.2/32\n\n"
            f"[Peer]\nPublicKey = {_PUB_KEY}\nEndpoint = vpn.example.com:51820\n"
        ),
        # Missing newline before PrivateKey across fields
        (
            f"[Interface]\nAddress = 10.2.0.2/32PrivateKey = {secret_priv}\n\n"
            f"[Peer]\nPublicKey = {_PUB_KEY}\nEndpoint = vpn.example.com:51820\n"
        ),
        (
            f"[Interface]\nPrivateKey = {secret_priv}\nAddress = 10.2.0.2/32\n"
            f"DNS = 1.1.1.1PrivateKey = {secret_priv}\n\n"
            f"[Peer]\nPublicKey = {_PUB_KEY}\nEndpoint = vpn.example.com:51820\n"
        ),
        (
            f"[Interface]\nPrivateKey = {secret_priv}\nAddress = 10.2.0.2/32\n"
            f"MTU = 1280PrivateKey = {secret_priv}\n\n"
            f"[Peer]\nPublicKey = {_PUB_KEY}\nEndpoint = vpn.example.com:51820\n"
        ),
        (
            f"[Interface]\nPrivateKey = {secret_priv}\nAddress = 10.2.0.2/32\n\n"
            f"[Peer]\nPublicKey = {_PUB_KEY}\n"
            f"Endpoint = vpn.example.com:51820PrivateKey = {secret_priv}\n"
        ),
        (
            f"[Interface]\nPrivateKey = {secret_priv}\nAddress = 10.2.0.2/32\n\n"
            f"[Peer]\nPublicKey = {_PUB_KEY}\nEndpoint = vpn.example.com:51820\n"
            f"AllowedIPs = 0.0.0.0/0PrivateKey = {secret_priv}\n"
        ),
        (
            f"[Interface]\nPrivateKey = {secret_priv}\nAddress = 10.2.0.2/32\n\n"
            f"[Peer]\nPublicKey = {_PUB_KEY}\nEndpoint = vpn.example.com:51820\n"
            f"PersistentKeepalive = 25PrivateKey = {secret_priv}\n"
        ),
        # Disallowed section name containing a secret token
        (
            f"[{secret_tok}]\nPrivateKey = {secret_priv}\nAddress = 10.2.0.2/32\n\n"
            f"[Peer]\nPublicKey = {_PUB_KEY}\nEndpoint = vpn.example.com:51820\n"
        ),
        # Unsupported key name containing a secret token
        (
            f"[Interface]\nPrivateKey = {secret_priv}\n{secret_tok} = {secret_psk}\n"
            f"Address = 10.2.0.2/32\n\n"
            f"[Peer]\nPublicKey = {_PUB_KEY}\nEndpoint = vpn.example.com:51820\n"
        ),
        # Invalid Endpoint hostname containing secret token
        (
            f"[Interface]\nPrivateKey = {secret_priv}\nAddress = 10.2.0.2/32\n\n"
            f"[Peer]\nPublicKey = {_PUB_KEY}\nEndpoint = bad host {secret_psk}:51820\n"
        ),
    ]
    for bad_conf in bad_payloads:
        resp = client.post(
            "/api/v1/tunnels/wireguard",
            json={"name": "RedactionTest", "config_text": bad_conf},
        )
        assert resp.status_code == 400, (resp.status_code, resp.text)
        body = resp.text
        assert secret_priv not in body
        assert secret_priv[:16] not in body
        assert secret_psk not in body
        assert secret_psk[:16] not in body
        assert secret_tok not in body


@pytest.mark.parametrize("bad_num", ["²", "²²", "١٢٣٤", "9" * 5000, "+25", "1_000"])
@pytest.mark.parametrize("field", ["endpoint_port", "mtu", "keepalive"])
def test_p2_7_wireguard_numeric_settings_reject_unicode_and_huge_digits(
    tmp_path, monkeypatch, field, bad_num
):
    """P2-7: Unicode digits and oversized digit strings raise WireGuardConfigError (HTTP 400), never ValueError/500."""
    _container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    if field == "endpoint_port":
        conf = VALID_WG_CONF.replace(
            "us-free-01.example.com:51820", f"us-free-01.example.com:{bad_num}"
        )
    elif field == "mtu":
        conf = VALID_WG_CONF.replace("MTU = 1280", f"MTU = {bad_num}")
    else:
        conf = VALID_WG_CONF.replace("PersistentKeepalive = 25", f"PersistentKeepalive = {bad_num}")

    with pytest.raises(WireGuardConfigError) as exc_info:
        parse_wireguard_conf(conf)
    assert bad_num[:20] not in str(exc_info.value)

    resp = client.post(
        "/api/v1/tunnels/wireguard",
        json={"name": "NumericTest", "config_text": conf},
    )
    assert resp.status_code == 400, (resp.status_code, resp.text)
    assert bad_num[:20] not in resp.text


def test_p2_6_tunnel_mutations_enforce_streaming_body_limits(tmp_path, monkeypatch):
    """P2-6: /api/v1/tunnels/* mutations enforce pre-parse Content-Length and chunked body limits."""
    import asyncio
    import json as _json

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    app = create_app(container)

    # 1. Oversized Content-Length on POST /tunnels/wireguard -> 413 with security headers
    huge_payload = _json.dumps({"name": "Big", "config_text": "A" * (70 * 1024)}).encode("utf-8")
    r_cl = client.post(
        "/api/v1/tunnels/wireguard",
        content=huge_payload,
        headers={"Content-Type": "application/json"},
    )
    assert r_cl.status_code == 413, r_cl.text
    assert r_cl.headers.get("cache-control") == "no-store"
    assert r_cl.headers.get("pragma") == "no-cache"
    assert r_cl.headers.get("referrer-policy") == "no-referrer"
    assert r_cl.json() == {"detail": [{"code": "payload_too_large", "field": "body"}]}

    # 2. Chunked streaming body (no Content-Length) exceeding 64 KiB -> 413 pre-parse
    sent: list[dict] = []
    chunks = [b'{"name":"Big","config_text":"'] + [b"A" * 16384 for _ in range(5)] + [b'"}']
    chunk_idx = 0

    async def _receive():
        nonlocal chunk_idx
        if chunk_idx < len(chunks):
            part = chunks[chunk_idx]
            chunk_idx += 1
            return {"type": "http.request", "body": part, "more_body": chunk_idx < len(chunks)}
        return {"type": "http.disconnect"}

    async def _send(msg):
        sent.append(msg)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/v1/tunnels/wireguard",
        "raw_path": b"/api/v1/tunnels/wireguard",
        "query_string": b"",
        "headers": [
            (b"host", b"127.0.0.1"),
            (b"content-type", b"application/json"),
            (b"transfer-encoding", b"chunked"),
        ],
        "client": ("127.0.0.1", 12345),
        "app": app,
    }
    asyncio.run(app(scope, _receive, _send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start["headers"]}
    assert start["status"] == 413
    assert headers.get("cache-control") == "no-store"
    assert chunk_idx < len(chunks), "Middleware buffered entire stream before rejecting!"

    # 3. Conflicting Content-Length + Transfer-Encoding -> 400
    sent_conflict: list[dict] = []

    async def _send_conflict(msg):
        sent_conflict.append(msg)

    scope_conflict = {
        **scope,
        "headers": [
            (b"host", b"127.0.0.1"),
            (b"content-type", b"application/json"),
            (b"content-length", b"10"),
            (b"transfer-encoding", b"chunked"),
        ],
    }
    asyncio.run(app(scope_conflict, _receive, _send_conflict))
    start_conflict = next(m for m in sent_conflict if m["type"] == "http.response.start")
    assert start_conflict["status"] == 400

    # 4. Valid ~30 KiB WireGuard config still succeeds with 201
    padding = "# " + ("x" * 98) + "\n"
    big_valid = VALID_WG_CONF + "\n" + (padding * 290)
    assert len(big_valid.encode("utf-8")) < 32_768
    r_ok = client.post(
        "/api/v1/tunnels/wireguard",
        json={"name": "LargeValid", "config_text": big_valid},
    )
    assert r_ok.status_code == 201, r_ok.text

    # 5. Other tunnel mutations enforce 16 KiB limit
    r_warp_big = client.post(
        "/api/v1/tunnels/warp/start",
        content=_json.dumps({"accept_tos": False, "pad": "x" * (20 * 1024)}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    assert r_warp_big.status_code == 413, r_warp_big.text
    assert r_warp_big.headers.get("cache-control") == "no-store"


def test_p1_8_tunnel_ip_test_uses_https_proxy_and_no_direct_fallback(tmp_path, monkeypatch):
    """P1-8: Tunnel IP probes route remote GeoIP strictly via HTTPS through the tested proxy."""
    import requests as requests_mod

    from src.services.proxy import geo_check as geo_mod

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    tm = container.tunnel_manager
    tid = tm.import_wireguard("GeoWG", VALID_WG_CONF)["id"]
    warp_url = "http://wu:wp@127.0.0.1:41001"
    wg_url = "http://gu:gp@127.0.0.1:41002"

    monkeypatch.setattr(tm, "get_warp_proxy_url", lambda: warp_url)

    @contextlib.contextmanager
    def _fake_ephemeral(_tid):
        yield wg_url

    monkeypatch.setattr(tm, "ephemeral_proxy", _fake_ephemeral)
    monkeypatch.setattr(
        container.proxy_service,
        "check_proxy_sync",
        lambda _url, _timeout=12: (True, "Proxy working. IP: 8.8.8.8"),
    )
    monkeypatch.setattr(geo_mod, "_camoufox_geo_cached", lambda _ip: None)
    monkeypatch.setattr(geo_mod, "_locale_for_country", lambda c, fb="": f"en-{c}" if c else fb)
    geo_mod._REMOTE_GEO_CACHE.clear()

    seen_calls: list[tuple[str, dict | None]] = []

    def _fake_get(url, proxies=None, timeout=None):
        seen_calls.append((url, proxies))
        resp = MagicMock(ok=True)
        resp.json.return_value = {"country": "DE", "city": "Frankfurt", "timezone": "Europe/Berlin"}
        return resp

    monkeypatch.setattr(geo_mod, "_camoufox_geo_cached", lambda _ip: None)
    monkeypatch.setattr(geo_mod, "_locale_for_country", lambda c, fb="": f"en-{c}" if c else fb)
    monkeypatch.setattr(requests_mod, "get", _fake_get)

    r_warp = client.post("/api/v1/tunnels/warp/test")
    assert r_warp.status_code == 200, r_warp.text
    assert r_warp.json()["success"] is True
    assert r_warp.json()["country"] == "DE"
    assert seen_calls, "Expected HTTPS GeoIP lookup through WARP proxy"
    for url, proxies in seen_calls:
        assert url.startswith("https://"), f"Non-HTTPS GeoIP request: {url}"
        assert "ip-api.com" not in url
        assert proxies == {"http": warp_url, "https": warp_url}

    # Clear cache and verify WireGuard probe routes through its own isolated proxy URL
    geo_mod._REMOTE_GEO_CACHE.clear()
    geo_mod._REMOTE_GEO_HTTPS_CACHE.clear()
    seen_calls.clear()
    r_wg = client.post(f"/api/v1/tunnels/wireguard/{tid}/test")
    assert r_wg.status_code == 200, r_wg.text
    assert r_wg.json()["success"] is True
    assert seen_calls, "Expected HTTPS GeoIP lookup through WireGuard proxy"
    for url, proxies in seen_calls:
        assert url.startswith("https://"), f"Non-HTTPS GeoIP request: {url}"
        assert "ip-api.com" not in url
        assert proxies == {"http": wg_url, "https": wg_url}

    # Invalid/unparseable proxy fails closed with zero direct HTTP requests
    geo_mod._REMOTE_GEO_CACHE.clear()
    geo_mod._REMOTE_GEO_HTTPS_CACHE.clear()
    seen_calls.clear()
    assert (
        geo_mod.lookup_proxy_geo_hint(
            "Proxy working. IP: 198.51.100.43",
            allow_remote=True,
            proxy="not a valid proxy",
            https_only=True,
        )
        is None
    )
    assert seen_calls == []
    # Empty string proxy with https_only / explicit proxy arg must never fall back to direct
    assert (
        geo_mod.lookup_proxy_geo_hint(
            "Proxy working. IP: 198.51.100.44",
            allow_remote=True,
            proxy="",
            https_only=True,
        )
        is None
    )
    assert seen_calls == []
    tm.shutdown_all()


def test_p1_4_binary_verification_pins_executable_sha256_and_unmanaged_opt_in(
    tmp_path, monkeypatch
):
    """P1-4: Missing receipt, tampered binary, or mismatched extracted exe digest fail closed unless explicitly opted in."""
    from src.services.tunnels import binaries as bin_mod

    monkeypatch.delenv("RONCPROFILE_ALLOW_UNMANAGED_TUNNEL_BINARIES", raising=False)
    monkeypatch.delenv("FOXPROFILE_ALLOW_UNMANAGED_TUNNEL_BINARIES", raising=False)

    # 1. Catalog integrity: every asset pins a valid 64-hex binary_sha256
    for tool, rel in TUNNEL_BINARIES.items():
        for plat, asset in rel.assets.items():
            assert re.fullmatch(r"[0-9a-f]{64}", asset.binary_sha256), (tool, plat)

    release_u = TUNNEL_BINARIES["usque"]
    plat_key = binary_status("usque", home=tmp_path)["platform"]
    orig_u = release_u.assets[plat_key]
    orig_map_u = dict(release_u.assets)

    good_bin = b"#!/bin/sh\necho verified\n"
    good_bin_sha = hashlib.sha256(good_bin).hexdigest()
    good_zip = _make_zip_bytes({orig_u.binary: (good_bin, stat.S_IFREG | 0o755)})
    good_zip_sha = hashlib.sha256(good_zip).hexdigest()

    bad_bin = b"#!/bin/sh\necho evil\n"
    bad_zip = _make_zip_bytes({orig_u.binary: (bad_bin, stat.S_IFREG | 0o755)})
    bad_zip_sha = hashlib.sha256(bad_zip).hexdigest()

    tm = TunnelManager(home=tmp_path)
    exe_path = tmp_path / "bin" / "usque" / release_u.version / orig_u.binary
    exe_path.parent.mkdir(parents=True, exist_ok=True)
    receipt = exe_path.parent / ".archive.sha256"

    try:
        release_u.assets[plat_key] = bin_mod.BinaryAsset(
            orig_u.url, good_zip_sha, orig_u.binary, good_bin_sha
        )

        # 2. Pre-staged binary without receipt is rejected by default
        exe_path.write_bytes(bad_bin)
        if os.name != "nt":
            exe_path.chmod(0o755)
        st = binary_status("usque", home=tmp_path)
        assert st["installed"] is False
        assert st["verified_receipt"] is False
        assert st["unmanaged"] is False
        assert st["path"] is None
        assert st["verification_error"]
        with pytest.raises(TunnelBinaryNotInstalledError):
            tm._require_binary("usque")

        # 3. install_binary MUST NOT return early on unverified binary; it replaces it
        def _dl_good(_url: str, dest: Path) -> str:
            dest.write_bytes(good_zip)
            return good_zip_sha

        installed = install_binary(
            "usque", confirm_download=True, home=tmp_path, downloader=_dl_good
        )
        assert installed["installed"] is True
        assert installed["verified_receipt"] is True
        assert installed["unmanaged"] is False
        assert exe_path.read_bytes() == good_bin
        assert tm._require_binary("usque") == exe_path

        # 4. Replaced/tampered binary with valid archive receipt is rejected
        exe_path.write_bytes(bad_bin)
        if os.name != "nt":
            exe_path.chmod(0o755)
        st_tampered = binary_status("usque", home=tmp_path)
        assert st_tampered["installed"] is False
        assert st_tampered["verified_receipt"] is False
        assert st_tampered["verification_error"]
        with pytest.raises(TunnelBinaryNotInstalledError):
            tm._require_binary("usque")

        # 5. Archive SHA matches but extracted executable digest mismatches -> rejected
        release_u.assets[plat_key] = bin_mod.BinaryAsset(
            orig_u.url, bad_zip_sha, orig_u.binary, good_bin_sha
        )
        exe_path.unlink()
        receipt.unlink(missing_ok=True)

        def _dl_bad_exe(_url: str, dest: Path) -> str:
            dest.write_bytes(bad_zip)
            return bad_zip_sha

        with pytest.raises(TunnelError, match="SHA-256"):
            install_binary("usque", confirm_download=True, home=tmp_path, downloader=_dl_bad_exe)
        assert not exe_path.exists()

        # 6. Explicit opt-in allows unmanaged binary and flags it clearly as unmanaged
        release_u.assets[plat_key] = bin_mod.BinaryAsset(
            orig_u.url, good_zip_sha, orig_u.binary, good_bin_sha
        )
        exe_path.write_bytes(bad_bin)
        if os.name != "nt":
            exe_path.chmod(0o755)
        monkeypatch.setenv("FOXPROFILE_ALLOW_UNMANAGED_TUNNEL_BINARIES", "1")
        st_unmanaged = binary_status("usque", home=tmp_path)
        assert st_unmanaged["installed"] is True
        assert st_unmanaged["verified_receipt"] is False
        assert st_unmanaged["unmanaged"] is True
        assert st_unmanaged["path"] == str(exe_path)
        assert tm._require_binary("usque") == exe_path
    finally:
        release_u.assets.clear()
        release_u.assets.update(orig_map_u)
        tm.shutdown_all()


def test_p1_5_wireproxy_post_spawn_failure_cleans_up_process_and_conf(tmp_path, monkeypatch):
    """P1-5: Post-spawn exceptions (drainer start / readiness probe) terminate wireproxy and remove runtime conf."""
    from src.services.tunnels import manager as mgr_mod

    tm = TunnelManager(home=tmp_path)
    monkeypatch.setattr(tm, "_require_binary", lambda _tool: tmp_path / "wireproxy")
    tid = tm.import_wireguard("PostSpawnFail", VALID_WG_CONF)["id"]

    spawned: list[MagicMock] = []
    killpg_calls: list[tuple[int, int]] = []

    def _stub_killpg(pid: int, sig: int) -> None:
        killpg_calls.append((pid, sig))
        raise ProcessLookupError("stubbed")

    monkeypatch.setattr(mgr_mod.os, "killpg", _stub_killpg, raising=False)

    def _make_spawn(cmd, **_kw):
        proc = MagicMock(pid=777)
        proc.poll.return_value = None
        proc.stdin = MagicMock()
        proc.stdout = MagicMock()
        proc.terminate.side_effect = lambda: setattr(proc.poll, "return_value", 0)
        proc.wait.return_value = 0
        spawned.append(proc)
        return proc

    monkeypatch.setattr(mgr_mod, "_spawn_supervised", _make_spawn)

    # Case 1: _start_pipe_drainer raises
    monkeypatch.setattr(
        mgr_mod,
        "_start_pipe_drainer",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("can't start new thread")),
    )
    with pytest.raises(TunnelError, match="can't start new thread"):
        tm.acquire_for_profile("p1", tid)
    assert len(spawned) == 1
    spawned[0].terminate.assert_called_once()
    if os.name != "nt":
        assert killpg_calls and killpg_calls[0][0] == 777
    assert list(tm.runtime_dir.glob("wp_*.conf")) == []
    assert tm.active_proxy_for_profile("p1") is None

    # Case 2: _wait_for_tcp raises unexpectedly
    killpg_calls.clear()
    monkeypatch.setattr(mgr_mod, "_start_pipe_drainer", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        mgr_mod,
        "_wait_for_tcp",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("socket boom")),
    )
    with pytest.raises(TunnelError, match="socket boom"):
        tm.acquire_for_profile("p2", tid)
    assert len(spawned) == 2
    spawned[1].terminate.assert_called_once()
    if os.name != "nt":
        assert killpg_calls and killpg_calls[0][0] == 777
    assert list(tm.runtime_dir.glob("wp_*.conf")) == []
    assert tm.active_proxy_for_profile("p2") is None
    tm.shutdown_all()


def test_p2_1_runtime_conf_removed_after_ready_and_crash_recovery(tmp_path, monkeypatch):
    """P2-1: Runtime conf is unlinked once daemon listens, and abandoned files from dead managers are reclaimed safely."""
    from src.services.tunnels import manager as mgr_mod

    tm_live = TunnelManager(home=tmp_path)
    monkeypatch.setattr(tm_live, "_require_binary", lambda _tool: tmp_path / "wireproxy")
    monkeypatch.setattr(mgr_mod, "_wait_for_tcp", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr(mgr_mod, "_start_pipe_drainer", lambda *_a, **_kw: [])

    killpg_calls: list[tuple[int, int]] = []

    def _stub_killpg(pid: int, sig: int) -> None:
        killpg_calls.append((pid, sig))
        raise ProcessLookupError("stubbed")

    monkeypatch.setattr(mgr_mod.os, "killpg", _stub_killpg, raising=False)
    created_procs: list[_FakeProc] = []

    class _FakeProc:
        def __init__(self):
            self.pid = 888
            self.stdout = None
            self.stdin = None
            self._alive = True
            self.terminated = False

        def poll(self):
            return None if self._alive else 0

        def terminate(self):
            self.terminated = True
            self._alive = False

        def wait(self, timeout=None):
            self._alive = False
            return 0

        def kill(self):
            self._alive = False

    def _make_fake_proc(*_a, **_kw):
        proc = _FakeProc()
        created_procs.append(proc)
        return proc

    monkeypatch.setattr(mgr_mod, "_spawn_supervised", _make_fake_proc)
    tid = tm_live.import_wireguard("RuntimeCleanup", VALID_WG_CONF)["id"]

    # 1. Immediately after acquire returns (daemon still running), runtime conf is already gone.
    url = tm_live.acquire_for_profile("active-prof", tid)
    assert url.startswith("http://")
    assert list(tm_live.runtime_dir.glob("wp_*.conf")) == []

    # 2. Simulate one abandoned file from a dead manager and one owned by tm_live.
    dead_id = "deadbeef0123"
    abandoned_conf = tm_live.runtime_dir / f"wp_{dead_id}_11111111111111111111111111111111.conf"
    abandoned_lock = tm_live.runtime_dir / f".mgr_{dead_id}.lock"
    abandoned_conf.write_text(VALID_WG_CONF, encoding="utf-8")
    abandoned_lock.write_text("", encoding="utf-8")

    live_conf = (
        tm_live.runtime_dir / f"wp_{tm_live._manager_id}_22222222222222222222222222222222.conf"
    )
    live_conf.write_text(VALID_WG_CONF, encoding="utf-8")

    tm_next = TunnelManager(home=tmp_path)
    try:
        assert not abandoned_conf.exists(), (
            "Abandoned runtime conf from dead manager was not reclaimed"
        )
        assert not abandoned_lock.exists(), (
            "Abandoned lock file from dead manager was not reclaimed"
        )
        assert live_conf.exists(), "Recovery touched a file belonging to a live manager!"
    finally:
        tm_next.shutdown_all()
        tm_live.shutdown_all()
    assert len(created_procs) == 1
    assert created_procs[0].terminated is True
    if os.name != "nt":
        assert killpg_calls and killpg_calls[0][0] == 888


def test_p2_2_delete_wireguard_surfaces_unlink_failure_and_stays_retryable(tmp_path, monkeypatch):
    """P2-2: PermissionError on config unlink returns HTTP 500 and preserves retryable state until retry succeeds."""
    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    tm = container.tunnel_manager
    tid = tm.import_wireguard("LockedWG", VALID_WG_CONF)["id"]
    conf_path = tm._wg_conf_path(tid)
    assert conf_path.is_file()

    orig_unlink = Path.unlink

    def _fail_deleting_unlink(self: Path, missing_ok: bool = False):
        if self.name.startswith(f".deleting_{tid}_") or self == conf_path:
            raise PermissionError("sharing violation")
        return orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _fail_deleting_unlink)
    r_fail = client.delete(f"/api/v1/tunnels/wireguard/{tid}")
    assert r_fail.status_code == 500, r_fail.text
    # Tunnel must still be visible and retryable on disk (not silently dropped from inventory).
    assert any(rec.get("id") == tid for rec in TunnelManager(home=tm.home_dir)._load_records())

    # Once OS lock clears, retrying DELETE removes both inventory record and private-key file.
    monkeypatch.setattr(Path, "unlink", orig_unlink)
    r_ok = client.delete(f"/api/v1/tunnels/wireguard/{tid}")
    assert r_ok.status_code == 200, r_ok.text
    assert not conf_path.exists()
    assert list(tm.wireguard_dir.glob(f".deleting_{tid}_*.conf")) == []
    assert TunnelManager(home=tm.home_dir).has_tunnel(tid) is False
    tm.shutdown_all()


def test_p2_3_win32_spawns_suspended_assigns_job_then_resumes(tmp_path, monkeypatch):
    """P2-3: On Windows, child is created CREATE_SUSPENDED, attached to Job Object, and only then resumed."""
    from src.services.tunnels import manager as mgr_mod

    monkeypatch.setattr(mgr_mod.sys, "platform", "win32")
    monkeypatch.setattr(mgr_mod.os, "name", "nt")

    events: list[str] = []
    seen_flags: list[int] = []

    def _make_proc():
        proc = MagicMock(pid=123)
        proc._handle = 4567
        proc.poll.return_value = None
        proc.stdin = MagicMock()
        proc.stdout = MagicMock()
        proc.terminate.side_effect = lambda: events.append("terminate")
        proc.wait.return_value = 0
        return proc

    def _fake_popen(_cmd, **kw):
        events.append("popen")
        seen_flags.append(int(kw.get("creationflags", 0)))
        return _make_proc()

    monkeypatch.setattr(mgr_mod.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(mgr_mod, "_ensure_win32_job_object", lambda: 777)
    monkeypatch.setattr(mgr_mod, "_assign_win32_job", lambda _p: events.append("assign"))
    monkeypatch.setattr(mgr_mod, "_resume_win32_process", lambda _p: events.append("resume"))

    mgr_mod._spawn_supervised(["wireproxy.exe"], cwd=tmp_path, env={})
    assert events == ["popen", "assign", "resume"]
    assert seen_flags[0] & 0x00000004  # CREATE_SUSPENDED

    # Missing job fails before Popen is even invoked
    events.clear()
    monkeypatch.setattr(mgr_mod, "_ensure_win32_job_object", lambda: None)
    with pytest.raises(TunnelError, match="Windows Job Object"):
        mgr_mod._spawn_supervised(["wireproxy.exe"], cwd=tmp_path, env={})
    assert events == []

    # Assign failure terminates child and never resumes
    events.clear()
    monkeypatch.setattr(mgr_mod, "_ensure_win32_job_object", lambda: 777)
    monkeypatch.setattr(
        mgr_mod,
        "_assign_win32_job",
        lambda _p: (events.append("assign_fail"), (_ for _ in ()).throw(TunnelError("job fail"))),
    )
    with pytest.raises(TunnelError, match="job fail"):
        mgr_mod._spawn_supervised(["wireproxy.exe"], cwd=tmp_path, env={})
    assert events == ["popen", "assign_fail", "terminate"]

    # Resume failure terminates child
    events.clear()
    monkeypatch.setattr(mgr_mod, "_assign_win32_job", lambda _p: events.append("assign"))
    monkeypatch.setattr(
        mgr_mod,
        "_resume_win32_process",
        lambda _p: (
            events.append("resume_fail"),
            (_ for _ in ()).throw(TunnelError("resume fail")),
        ),
    )
    with pytest.raises(TunnelError, match="resume fail"):
        mgr_mod._spawn_supervised(["wireproxy.exe"], cwd=tmp_path, env={})
    assert events == ["popen", "assign", "resume_fail", "terminate"]


@pytest.mark.skipif(
    sys.platform != "win32", reason="Native Windows suspended-attach parent-exit test"
)
def test_p2_3_win32_parent_exit_during_job_attach_prevents_child_run(tmp_path):
    """P2-3: Killing the parent between CREATE_SUSPENDED Job assignment and resume stops the child before it runs."""
    attached_file = tmp_path / "attached.txt"
    ran_file = tmp_path / "child_ran.txt"
    pid_file = tmp_path / "child.pid"
    child_script = tmp_path / "child.py"
    child_script.write_text(
        f"from pathlib import Path\nPath({str(ran_file)!r}).write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )
    parent_script = tmp_path / "parent_attach.py"
    parent_script.write_text(
        f"""import os, sys, time
from pathlib import Path
import src.services.tunnels.manager as mgr
orig_assign = mgr._assign_win32_job
def _pause_after_assign(proc):
    orig_assign(proc)
    Path({str(pid_file)!r}).write_text(str(proc.pid), encoding="utf-8")
    Path({str(attached_file)!r}).write_text("1", encoding="utf-8")
    time.sleep(30)
mgr._assign_win32_job = _pause_after_assign
mgr._spawn_supervised([{sys.executable!r}, {str(child_script)!r}], cwd=Path({str(tmp_path)!r}), env=os.environ.copy())
""",
        encoding="utf-8",
    )
    repo_root = str(Path(__file__).resolve().parents[1])
    parent = subprocess.Popen(
        [sys.executable, str(parent_script)],
        env={**os.environ, "PYTHONPATH": repo_root},
    )
    try:
        deadline = time.monotonic() + 5
        while not attached_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert attached_file.exists()
        assert not ran_file.exists(), "Child executed before parent resumed it!"
        parent.kill()
        parent.wait(timeout=3)
        time.sleep(0.5)
        assert not ran_file.exists(), "Child resumed or ran after parent was killed!"
    finally:
        with contextlib.suppress(Exception):
            parent.kill()


def test_p2_4_cross_process_tunnel_assign_and_delete_are_atomic(tmp_path, monkeypatch):
    """P2-4: Cross-process assign and delete hold multi_store_lease so never both succeed."""
    import src.api.routes.profiles as profiles_route
    import src.services.profile.manager as pm_mod
    from src.services.profile.manager import ProfileManager

    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    tunnel_home = tmp_path / "tunnels"
    monkeypatch.setattr(app_config, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(app_config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(app_config, "TUNNEL_HOME", str(tunnel_home))
    monkeypatch.setattr(app_config, "API_TOKEN", "")
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data_dir))

    # Process A container & Process B container share identical on-disk files, separate in-memory locks.
    c_a = Container()
    c_b = Container()
    client_a = TestClient(create_app(c_a), base_url="http://127.0.0.1")
    client_b = TestClient(create_app(c_b), base_url="http://127.0.0.1")
    try:
        tid = c_a.tunnel_manager.import_wireguard("SharedWG", VALID_WG_CONF)["id"]
        assert c_a.profile_manager.add_profile("race-prof", "", "windows", engine="camoufox")

        # Deterministic interleave: pause A right after _require_tunnel_id succeeds, then run B's DELETE.
        # Under multi_store_lease, B cannot commit while A holds the lease (or B completes before A checks).
        orig_require = profiles_route._require_tunnel_id
        b_outcome: dict[str, int] = {}

        def _interleave_delete(val, tm):
            res = orig_require(val, tm)
            if val == tid and not b_outcome:
                # Run B's delete on a separate thread with its own Container (simulating a peer process).
                def _run_b():
                    try:
                        r = client_b.delete(f"/api/v1/tunnels/wireguard/{tid}")
                        b_outcome["status"] = r.status_code
                    except Exception as exc:
                        b_outcome["error"] = type(exc).__name__

                t = threading.Thread(target=_run_b)
                t.start()
                t.join(timeout=3.0)
            return res

        monkeypatch.setattr(profiles_route, "_require_tunnel_id", _interleave_delete)
        r_a = client_a.patch("/api/v1/profiles/race-prof", json={"tunnel_id": tid})
        assert "status" in b_outcome, f"Process B did not finish cleanly: {b_outcome}"
        assert not (r_a.status_code == 200 and b_outcome["status"] == 200), (
            r_a.status_code,
            b_outcome,
        )
        disk_profiles = json.loads(profiles_file.read_text(encoding="utf-8"))
        bound_tid = disk_profiles["race-prof"].get("tunnel_id")
        if bound_tid == tid:
            assert TunnelManager(home=tunnel_home).has_tunnel(tid) is True
        else:
            assert TunnelManager(home=tunnel_home).has_tunnel(tid) is False

        # Fresh read check on delete_wireguard: even if pm.list_profiles is stale, disk profiles.json wins.
        tid2 = c_a.tunnel_manager.import_wireguard("FreshDiskWG", VALID_WG_CONF)["id"]
        assert c_a.profile_manager.add_profile(
            "disk-owner", "", "windows", engine="camoufox", tunnel_id=tid2
        )
        stale_pm = MagicMock(spec=ProfileManager)
        stale_pm.profiles_file = str(profiles_file)
        stale_pm._lock = threading.RLock()
        stale_pm.list_profiles.return_value = []
        with pytest.raises(TunnelConflictError, match="disk-owner"):
            c_b.tunnel_manager.delete_wireguard(tid2, pm=stale_pm)
        assert TunnelManager(home=tunnel_home).has_tunnel(tid2) is True
    finally:
        c_a.tunnel_manager.shutdown_all()
        c_b.tunnel_manager.shutdown_all()


@pytest.mark.parametrize("engine", ["camoufox", "chrome"])
def test_p1_7_runner_proxy_credentials_sent_via_stdin_ipc_not_argv(tmp_path, monkeypatch, engine):
    """P1-7: Authenticated proxy URLs never appear in runner argv or env; both runners receive them via stdin IPC."""
    from src.services.browser import process

    secret_user = "tunneluser99"
    secret_pass = "supersecretpass88"
    auth_proxy = f"http://{secret_user}:{secret_pass}@127.0.0.1:25000"
    prof = Profile("ipc-prof", proxy=auth_proxy, os_type="macos", engine=engine)

    # 1. runner_command must redact credentials from argv
    cmd = process.runner_command(prof)
    joined = " ".join(cmd)
    assert secret_user not in joined
    assert secret_pass not in joined
    assert "@127.0.0.1" not in joined

    # Other formats are redacted too; unauthenticated proxy stays inline
    assert secret_user not in " ".join(
        process.runner_command(
            Profile("p2", proxy=f"socks5://{secret_user}:{secret_pass}@1.2.3.4:1080")
        )
    )
    assert secret_pass not in " ".join(
        process.runner_command(Profile("p3", proxy=f"1.2.3.4:8080:{secret_user}:{secret_pass}"))
    )
    assert "1.2.3.4:80" in process.runner_command(
        Profile("b", proxy="1.2.3.4:80", os_type="macos", engine="chrome")
    )

    # 2. Missing IPC channel fails closed
    monkeypatch.delenv("RONC_PROXY_STDIN", raising=False)
    with pytest.raises(ValueError, match="IPC"):
        process.read_runner_proxy_arg(cmd[cmd.index(prof.name) + 1])

    # 3. Full real subprocess round-trip for both Camoufox and Chrome runners
    out_file = tmp_path / f"captured_{engine}.json"
    ready_file = tmp_path / f"ready_{engine}"
    stopped_file = tmp_path / f"stopped_{engine}"
    runner_mod = "chrome_engine.runner" if engine == "chrome" else "src.services.browser.runner"
    entry = "r._async_main(sys.argv[1:])" if engine == "chrome" else "r._async_main()"
    child_code = f"""
import asyncio, json, os, sys
from pathlib import Path
from unittest.mock import MagicMock
import {runner_mod} as r
from src.services.browser import cores
cores.launch_binding = lambda *_a, **_kw: ""
async def _fake_run_browser(name, proxy_str, os_type, tz="", loc="", ver=""):
    Path({str(out_file)!r}).write_text(json.dumps({{
        "argv": sys.argv,
        "env_has_user": {secret_user!r} in json.dumps(dict(os.environ)),
        "env_has_pass": {secret_pass!r} in json.dumps(dict(os.environ)),
        "proxy_str": proxy_str,
    }}), encoding="utf-8")
    Path({str(ready_file)!r}).write_text("1", encoding="utf-8")
    await r._shutdown.wait()
    Path({str(stopped_file)!r}).write_text("1", encoding="utf-8")
    return 0
r.run_browser = _fake_run_browser
sys.exit(asyncio.run({entry}))
"""
    monkeypatch.setattr(
        process,
        "runner_command",
        lambda _p: [sys.executable, "-c", child_code, *cmd[-5:]],
    )
    proc = process.spawn_browser(prof)
    try:
        deadline = time.monotonic() + 10
        while not ready_file.exists() and time.monotonic() < deadline:
            assert proc.poll() is None
            time.sleep(0.02)
        assert ready_file.exists(), "Child runner did not become ready"
        data = json.loads(out_file.read_text(encoding="utf-8"))
        assert data["proxy_str"] == auth_proxy
        assert secret_user not in " ".join(data["argv"])
        assert secret_pass not in " ".join(data["argv"])
        assert data["env_has_user"] is False
        assert data["env_has_pass"] is False
        # Closing stdin still triggers watch_launcher shutdown!
        assert proc.stdin is not None
        proc.stdin.close()
        deadline = time.monotonic() + 5
        while not stopped_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert stopped_file.exists(), "watch_launcher did not detect stdin EOF after proxy IPC"
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh watchdog argv redaction test")
def test_p1_7_posix_warp_watchdog_hides_creds_from_sh_argv_and_child_env(tmp_path):
    """P1-7: WARP -u/-w flags stay out of sh watchdog argv and temp env vars are unset before execing usque."""
    from src.services.tunnels import manager as mgr_mod

    out_file = tmp_path / "usque_seen.json"
    stub_py = tmp_path / "fake_usque.py"
    stub_py.write_text(
        f"""import json, os, sys
from pathlib import Path
Path({str(out_file)!r}).write_text(json.dumps({{
    "argv": sys.argv[1:],
    "wd_env": [k for k in os.environ if k.startswith("_RONC_WD_")],
}}), encoding="utf-8")
""",
        encoding="utf-8",
    )
    proc = mgr_mod._spawn_supervised(
        [sys.executable, str(stub_py), "http-proxy"],
        cwd=tmp_path,
        env=mgr_mod._scrubbed_env(tmp_path),
        secret_args=["-u", "warpUserSecret", "-w", "warpPassSecret"],
    )
    try:
        # sh watchdog argv must NOT expose WARP username/password
        assert "warpUserSecret" not in " ".join(proc.args)
        assert "warpPassSecret" not in " ".join(proc.args)
        proc.wait(timeout=5)
        seen = json.loads(out_file.read_text(encoding="utf-8"))
        assert seen["argv"] == ["http-proxy", "-u", "warpUserSecret", "-w", "warpPassSecret"]
        assert seen["wd_env"] == []
    finally:
        if proc.poll() is None:
            mgr_mod._terminate_proc(proc, "test-warp-wd")


def test_p1_1_warming_refuses_reuse_when_running_browser_route_differs(tmp_path, monkeypatch):
    """P1-1: Warming refuses reuse on both Path A and Path B when running browser route differs from saved profile."""
    import src.services.browser.launcher as launcher_mod
    from src.services.profile.manager import ProfileManager
    from src.services.warming.scheduler import WarmingSchedulerService

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    pm: ProfileManager = container.profile_manager
    bl: BrowserLauncher = container.browser_launcher
    ws = WarmingSchedulerService(file_path=str(tmp_path / "warming.json"))
    assert pm.add_profile("direct-p", "", "macos", engine="chrome")

    class _FakeReadyProc:
        def __init__(self):
            self.pid = 4242
            self.stdin = None
            self.stdout = io.StringIO("BROWSER_STARTED\n")
            self._alive = True

        def poll(self):
            return None if self._alive else 0

        def terminate(self):
            self._alive = False

        def wait(self, timeout=None):
            self._alive = False
            return 0

        def kill(self):
            self._alive = False

    fake_proc = _FakeReadyProc()
    monkeypatch.setattr(launcher_mod, "spawn_browser", lambda *_a, **_kw: fake_proc)
    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *_a, **_kw: None)
    control_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        bl,
        "control",
        lambda name, action, *_a, **_kw: control_calls.append((name, action)) or None,
    )

    try:
        # Start profile directly (no proxy, no tunnel_id).
        assert bl.start_thread(pm.profiles["direct-p"], lambda _m: None) is True
        ok, err = bl.wait_for_launch("direct-p", timeout=5.0)
        assert ok is True, err

        # PATCH profile to WARP while direct browser stays open.
        r = client.patch("/api/v1/profiles/direct-p", json={"tunnel_id": "warp"})
        assert r.status_code == 200, r.text

        # Path B: browser already running -> warming MUST refuse reuse, 0 control calls, keep browser alive.
        task_b = ws.add_task(
            name="P1-1 Path B",
            profile_names=["direct-p"],
            preset="script",
            script_steps=[{"action": "navigate", "url": "https://example.com/"}],
            duration_minutes=1,
        )
        assert task_b is not None
        assert ws.execute_task_sync(task_b.id, pm, bl) is False
        assert control_calls == []
        assert bl.is_running("direct-p") is True

        # Path A: active_session_id returns None first, then start_thread returns False (browser appeared mid-race).
        orig_active = bl.active_session_id
        calls_active = {"n": 0}

        def _race_active(name):
            calls_active["n"] += 1
            if calls_active["n"] == 1:
                return None
            return orig_active(name)

        monkeypatch.setattr(bl, "active_session_id", _race_active)
        task_a = ws.add_task(
            name="P1-1 Path A",
            profile_names=["direct-p"],
            preset="script",
            script_steps=[{"action": "navigate", "url": "https://example.com/"}],
            duration_minutes=1,
        )
        assert task_a is not None
        assert ws.execute_task_sync(task_a.id, pm, bl) is False
        assert control_calls == []
        assert bl.is_running("direct-p") is True

        # Restore active_session_id and switch profile back to Direct -> reuse MUST succeed!
        monkeypatch.setattr(bl, "active_session_id", orig_active)
        assert (
            client.patch("/api/v1/profiles/direct-p", json={"tunnel_id": None}).status_code == 200
        )
        task_ok = ws.add_task(
            name="P1-1 Match OK",
            profile_names=["direct-p"],
            preset="script",
            script_steps=[{"action": "navigate", "url": "https://example.com/"}],
            duration_minutes=1,
        )
        assert task_ok is not None
        assert ws.execute_task_sync(task_ok.id, pm, bl) is True
        assert any(c[0] == "direct-p" and c[1] == "navigate" for c in control_calls)
    finally:
        bl.shutdown_all()
        container.tunnel_manager.shutdown_all()


@pytest.mark.parametrize("fail_on_thread", [1, 2])
def test_p1_6_monitor_thread_start_failure_terminates_browser_before_releasing_tunnel(
    monkeypatch, fail_on_thread
):
    """P1-6: If monitor or wait_for_exit Thread.start() raises, exact browser is terminated before tunnel release."""
    import src.services.browser.launcher as launcher_mod

    events: list[str] = []
    mock_tm = MagicMock()
    mock_tm.acquire_for_profile.return_value = "http://u:p@127.0.0.1:25000"
    mock_tm.release_for_profile.side_effect = lambda *_a, **_kw: events.append("release_tunnel")

    bl = BrowserLauncher(tunnel_manager=mock_tm)
    proc = MagicMock(pid=9001)
    proc.poll.return_value = None
    proc.stdout = None
    monkeypatch.setattr(launcher_mod, "spawn_browser", lambda *_a, **_kw: proc)

    def _term_ok(p, _name, *_a, **_kw):
        if p is proc:
            events.append("terminate")
            p.poll.return_value = 0

    monkeypatch.setattr(launcher_mod, "terminate", _term_ok)

    real_start = threading.Thread.start
    seen = {"count": 0}

    def _fail_nth(self):
        seen["count"] += 1
        if seen["count"] == fail_on_thread:
            raise RuntimeError("can't start new thread")
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", _fail_nth)
    stops: list[str] = []
    prof = Profile(name="mon-fail", tunnel_id="warp", os_type="macos", engine="chrome")
    assert bl.start_thread(prof, lambda _m: None, on_stop=lambda: stops.append("stop")) is True

    assert events == ["terminate", "release_tunnel"], events
    assert bl.is_running("mon-fail") is False
    assert "mon-fail" not in bl._busy
    assert "mon-fail" not in bl._active_sessions
    assert "mon-fail" not in bl._session_tokens
    assert "mon-fail" not in bl._tunnel_releasers
    assert stops == ["stop"]
    ok, err = bl.wait_for_launch("mon-fail", timeout=1.0)
    assert ok is False and "can't start new thread" in (err or "")


def test_p1_2_shutdown_fences_pending_launch_and_drains_warming_workers(tmp_path, monkeypatch):
    """P1-2: Shutdown invalidates in-flight spawns, fences new launches, and drains warming workers first."""
    import src.services.browser.launcher as launcher_mod
    from src.services.warming.scheduler import WarmingSchedulerService

    mock_tm = MagicMock()
    mock_tm.acquire_for_profile.return_value = "http://u:p@127.0.0.1:26000"
    events: list[str] = []
    mock_tm.release_for_profile.side_effect = lambda *_a, **_kw: events.append("release_tunnel")

    bl = BrowserLauncher(tunnel_manager=mock_tm)
    in_spawn = threading.Event()
    allow_spawn_return = threading.Event()
    late_proc = MagicMock(pid=7007)
    late_proc.poll.return_value = None
    late_proc.stdout = None

    def _blocked_spawn(_prof, **_kw):
        in_spawn.set()
        allow_spawn_return.wait(timeout=5.0)
        return late_proc

    monkeypatch.setattr(launcher_mod, "spawn_browser", _blocked_spawn)

    def _term_late_ok(p, _name, *_a, **_kw):
        if p is late_proc:
            events.append("terminate")
            p.poll.return_value = 0

    monkeypatch.setattr(launcher_mod, "terminate", _term_late_ok)

    prof = Profile(name="late-prof", tunnel_id="warp", os_type="macos", engine="chrome")
    launch_thread = threading.Thread(target=bl.start_thread, args=(prof, lambda _m: None))
    launch_thread.start()
    assert in_spawn.wait(timeout=3.0)

    # Trigger shutdown while launch is blocked inside spawn_browser (not yet in _active_sessions).
    shut_thread = threading.Thread(target=bl.shutdown_all)
    shut_thread.start()
    time.sleep(0.05)
    # New launch while shutdown is active must be refused.
    with pytest.raises(launcher_mod.ProfileBusyError):
        bl.start_thread(Profile(name="other", os_type="macos", engine="chrome"), lambda _m: None)

    allow_spawn_return.set()
    launch_thread.join(timeout=5.0)
    shut_thread.join(timeout=5.0)
    assert events == ["terminate", "release_tunnel"], events
    assert bl.is_running("late-prof") is False
    assert bl.running_count() == 0

    # begin_shutdown permanently fences further launches.
    bl.begin_shutdown()
    with pytest.raises(launcher_mod.ProfileBusyError):
        bl.start_thread(
            Profile(name="after-close", os_type="macos", engine="chrome"), lambda _m: None
        )

    # Active warming worker is cancelled and joined by stop_daemon() before it returns.
    ws = WarmingSchedulerService(file_path=str(tmp_path / "warming_drain.json"))
    worker_started = threading.Event()
    worker_exited = threading.Event()

    def _slow_exec(_task, cancel_ev, *_a, **_kw):
        worker_started.set()
        cancel_ev.wait(timeout=5.0)
        time.sleep(0.05)
        worker_exited.set()
        return False

    monkeypatch.setattr(ws, "_execute_task", _slow_exec)
    t = ws.add_task(
        name="DrainWorker",
        profile_names=["p"],
        preset="script",
        script_steps=[{"action": "navigate", "url": "https://example.com/"}],
        duration_minutes=1,
    )
    assert t is not None
    assert ws.run_task_async(t.id, MagicMock(), bl) is True
    assert worker_started.wait(timeout=3.0)
    ws.stop_daemon(timeout=3.0)
    assert worker_exited.is_set(), "stop_daemon() returned before active warming worker exited!"

    # App lifespan tears down warming -> browser -> tunnel in strict order.
    container, _client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    order: list[str] = []
    orig_ws_stop = container.warming_scheduler.stop_daemon
    orig_bl_shut = container.browser_launcher.shutdown_all
    orig_tm_shut = container.tunnel_manager.shutdown_all
    monkeypatch.setattr(
        container.warming_scheduler,
        "stop_daemon",
        lambda *_a, **_kw: (order.append("warming"), orig_ws_stop()),
    )
    monkeypatch.setattr(
        container.browser_launcher,
        "shutdown_all",
        lambda: (order.append("browser"), orig_bl_shut()),
    )
    monkeypatch.setattr(
        container.tunnel_manager,
        "shutdown_all",
        lambda: (order.append("tunnel"), orig_tm_shut()),
    )
    with TestClient(create_app(container), base_url="http://127.0.0.1"):
        pass
    assert order == ["warming", "browser", "tunnel"], order


def test_r2_p1_2_wireguard_rejects_ipv6_scope_id_smuggling(tmp_path, monkeypatch):
    """R2-P1-2: Reject IPv6 %<scope_id> across Endpoint/Address/DNS/AllowedIPs with zero secret echo."""
    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    tm = container.tunnel_manager
    secret = "SECRET_LEAK_SCOPE_987654"
    scoped_cases = [
        VALID_WG_CONF.replace("10.2.0.1, 1.1.1.1", f"fe80::1%PresharedKey={secret}"),
        VALID_WG_CONF.replace("10.2.0.2/32, fd00::2/128", f"fe80::2%PrivateKey={secret}/64"),
        VALID_WG_CONF.replace("us-free-01.example.com:51820", f"[fe80::3%{secret}]:51820"),
        VALID_WG_CONF.replace("0.0.0.0/0, ::/0", f"fe80::1%{secret}/128"),
    ]
    for bad_conf in scoped_cases:
        with pytest.raises(WireGuardConfigError) as exc_info:
            parse_wireguard_conf(bad_conf)
        msg = str(exc_info.value)
        assert secret not in msg
        assert "%" not in msg
        resp = client.post(
            "/api/v1/tunnels/wireguard", json={"name": "BadScope", "config_text": bad_conf}
        )
        assert resp.status_code == 400, resp.text
        assert secret not in resp.text
        assert "%" not in resp.text

    valid_v6 = (
        VALID_WG_CONF.replace("10.2.0.2/32, fd00::2/128", "fd00::2/128")
        .replace("10.2.0.1, 1.1.1.1", "2606:4700:4700::1111")
        .replace("us-free-01.example.com:51820", "[2001:db8::1]:51820")
        .replace("0.0.0.0/0, ::/0", "::/0")
    )
    cfg = parse_wireguard_conf(valid_v6)
    meta = extract_public_metadata(cfg)
    assert meta["endpoint"] == "[2001:db8::1]:51820"
    assert meta["address"] == "fd00::2/128"
    assert meta["dns"] == "2606:4700:4700::1111"
    assert cfg.peers[0].allowed_ips == ("::/0",)

    ok_resp = client.post(
        "/api/v1/tunnels/wireguard", json={"name": "GoodV6", "config_text": valid_v6}
    )
    assert ok_resp.status_code == 201, ok_resp.text
    tid = ok_resp.json()["id"]
    stored = json.loads(tm.store_file.read_text(encoding="utf-8"))
    records = stored.get("wireguard", stored) if isinstance(stored, dict) else stored
    rec = next(r for r in records if r["id"] == tid)
    assert rec["endpoint"] == "[2001:db8::1]:51820"
    assert rec["address"] == "fd00::2/128"
    assert rec["dns"] == "2606:4700:4700::1111"
    tm.shutdown_all()


def test_r2_p2_3_non_utf8_receipt_handled_without_crash(tmp_path, monkeypatch):
    """R2-P2-3: Corrupt non-UTF-8 .archive.sha256 receipt yields unverified status and can be overwritten."""
    import hashlib
    import io as _io
    import tarfile

    import src.services.tunnels.binaries as bin_mod

    release, plat_key, asset = bin_mod._require_asset("wireproxy")
    exe_path = bin_mod.binary_path("wireproxy", home=tmp_path)
    exe_path.parent.mkdir(parents=True, exist_ok=True)
    good_bin = b"fake-wireproxy-binary-bytes"
    exe_path.write_bytes(good_bin)
    if os.name != "nt":
        exe_path.chmod(0o755)
    receipt = bin_mod._receipt_path(exe_path)
    receipt.write_bytes(b"\xff\xfe\x80\x00")

    st = binary_status("wireproxy", home=tmp_path)
    assert st["installed"] is False
    assert st["verified_receipt"] is False
    assert st.get("verification_error")

    buf = _io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name=asset.binary)
        info.size = len(good_bin)
        tf.addfile(info, _io.BytesIO(good_bin))
    archive_bytes = buf.getvalue()
    patched_asset = bin_mod.BinaryAsset(
        url=asset.url,
        sha256=hashlib.sha256(archive_bytes).hexdigest(),
        binary=asset.binary,
        binary_sha256=hashlib.sha256(good_bin).hexdigest(),
    )
    orig_map = dict(release.assets)
    release.assets[plat_key] = patched_asset

    class _FakeResp:
        status = 200

        def __init__(self, payload: bytes):
            self._stream = _io.BytesIO(payload)
            self.headers = {"Content-Length": str(len(payload))}

        def read(self, n: int = -1) -> bytes:
            return self._stream.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(
        bin_mod.urllib.request, "urlopen", lambda *_a, **_kw: _FakeResp(archive_bytes)
    )
    try:
        res = bin_mod.install_binary("wireproxy", home=tmp_path, confirm_download=True)
        assert res["installed"] is True
        assert res["verified_receipt"] is True
    finally:
        release.assets.clear()
        release.assets.update(orig_map)


def test_r2_p2_4_https_only_geo_cache_isolated_from_http(monkeypatch):
    """R2-P2-4: https_only=True GeoIP lookups never reuse entries cached by plaintext HTTP."""
    import requests as requests_mod

    from src.services.proxy import geo_check as geo_mod

    geo_mod._REMOTE_GEO_CACHE.clear()
    geo_mod._REMOTE_GEO_HTTPS_CACHE.clear()
    calls: list[tuple[str, dict | None]] = []

    def _fake_get(url, timeout=None, proxies=None, **_kw):
        calls.append((url, proxies))
        resp = MagicMock(ok=True)
        if url.startswith("http://ip-api.com/"):
            resp.json.return_value = {
                "status": "success",
                "countryCode": "FR",
                "timezone": "Europe/Paris",
                "city": "Paris",
            }
        elif url.startswith("https://ipinfo.io/"):
            resp.json.return_value = {
                "country": "DE",
                "timezone": "Europe/Berlin",
                "city": "Berlin",
            }
        else:
            raise AssertionError(f"Unexpected GeoIP URL: {url}")
        return resp

    monkeypatch.setattr(geo_mod, "_camoufox_geo_cached", lambda _ip: None)
    monkeypatch.setattr(geo_mod, "_locale_for_country", lambda c, fb="": f"en-{c}" if c else fb)
    monkeypatch.setattr(requests_mod, "get", _fake_get)
    try:
        hint_http = geo_mod.lookup_proxy_geo_hint("Proxy working. IP: 8.8.8.8", allow_remote=True)
        assert hint_http is not None and hint_http[1] == "FR"
        assert calls[0][0].startswith("http://ip-api.com/")

        hint_https = geo_mod.lookup_proxy_geo_hint(
            "Proxy working. IP: 8.8.8.8",
            allow_remote=True,
            proxy="http://u:p@127.0.0.1:18080",
            https_only=True,
        )
        assert hint_https is not None and hint_https[1] == "DE"
        assert len(calls) == 2
        assert calls[1][0] == "https://ipinfo.io/8.8.8.8/json"
        assert calls[1][1] and calls[1][1].get("https") == "http://u:p@127.0.0.1:18080"
    finally:
        geo_mod._REMOTE_GEO_CACHE.clear()
        geo_mod._REMOTE_GEO_HTTPS_CACHE.clear()


def test_r2_p2_2_monitor_thread_gated_behind_monitors_ready(monkeypatch):
    """R2-P2-2: Thread 1 waits for monitors_ready so thread 2 start failure never publishes BROWSER_STARTED."""
    import src.services.browser.launcher as launcher_mod

    events: list[str] = []
    mock_tm = MagicMock()
    mock_tm.acquire_for_profile.return_value = "http://u:p@127.0.0.1:25123"
    mock_tm.release_for_profile.side_effect = lambda *_a, **_kw: events.append("release_tunnel")

    bl = BrowserLauncher(tunnel_manager=mock_tm)
    proc = MagicMock(pid=9002)
    proc.poll.return_value = None
    proc.stdout = io.StringIO("BROWSER_STARTED\n")
    monkeypatch.setattr(launcher_mod, "spawn_browser", lambda *_a, **_kw: proc)

    def _term_ok(p, _name, *_a, **_kw):
        if p is proc:
            events.append("terminate")
            p.poll.return_value = 0

    monkeypatch.setattr(launcher_mod, "terminate", _term_ok)

    real_start = threading.Thread.start
    seen = {"count": 0}

    def _fail_second(self):
        seen["count"] += 1
        if seen["count"] == 1:
            res = real_start(self)
            time.sleep(0.05)
            return res
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", _fail_second)
    readies: list[str] = []
    stops: list[str] = []
    prof = Profile(name="mon-ready-fail", tunnel_id="warp", os_type="macos", engine="chrome")
    assert (
        bl.start_thread(
            prof,
            lambda _m: None,
            on_ready=lambda: readies.append("ready"),
            on_stop=lambda: stops.append("stop"),
        )
        is True
    )
    assert events == ["terminate", "release_tunnel"], events
    assert readies == []
    assert stops == ["stop"]
    assert bl.is_running("mon-ready-fail") is False
    ok, err = bl.wait_for_launch("mon-ready-fail", timeout=1.0)
    assert ok is False and "can't start new thread" in (err or "")


def test_r2_p2_1_three_phase_delete_and_startup_recovery(tmp_path):
    """R2-P2-1: Fresh TunnelManager recovers crash-mid-delete pending records and orphan .deleting files."""
    # Case 1: crash after staging (pending_delete: True + .deleting_*.conf exists)
    h1 = tmp_path / "case1"
    tm1 = TunnelManager(home=h1)
    tid1 = tm1.import_wireguard("CrashAfterStage", VALID_WG_CONF)["id"]
    conf1 = tm1._wg_conf_path(tid1)
    staged1 = conf1.with_name(f".deleting_{tid1}_abcd1234.conf")
    conf1.rename(staged1)
    store1 = json.loads(tm1.store_file.read_text(encoding="utf-8"))
    for rec in store1["wireguard"]:
        if rec["id"] == tid1:
            rec["pending_delete"] = True
    tm1.store_file.write_text(json.dumps(store1), encoding="utf-8")
    tm1.shutdown_all()

    tm1_rec = TunnelManager(home=h1)
    try:
        assert not staged1.exists()
        assert tm1_rec.has_tunnel(tid1) is False
    finally:
        tm1_rec.shutdown_all()

    # Case 2: crash after Phase 1 before staging (pending_delete: True + <tid>.conf exists)
    h2 = tmp_path / "case2"
    tm2 = TunnelManager(home=h2)
    tid2 = tm2.import_wireguard("CrashBeforeStage", VALID_WG_CONF)["id"]
    conf2 = tm2._wg_conf_path(tid2)
    store2 = json.loads(tm2.store_file.read_text(encoding="utf-8"))
    for rec in store2["wireguard"]:
        if rec["id"] == tid2:
            rec["pending_delete"] = True
    tm2.store_file.write_text(json.dumps(store2), encoding="utf-8")
    tm2.shutdown_all()

    tm2_rec = TunnelManager(home=h2)
    try:
        assert not conf2.exists()
        assert tm2_rec.has_tunnel(tid2) is False
    finally:
        tm2_rec.shutdown_all()

    # Case 3: orphan .deleting_<wg_id>_*.conf with no inventory record
    h3 = tmp_path / "case3"
    wg_dir3 = h3 / "wireguard"
    wg_dir3.mkdir(parents=True)
    orphan = wg_dir3 / ".deleting_wg_deadbeef12_aaaa1111.conf"
    orphan.write_text(VALID_WG_CONF, encoding="utf-8")
    tm3_rec = TunnelManager(home=h3)
    try:
        assert not orphan.exists()
    finally:
        tm3_rec.shutdown_all()


def test_r2_p1_3_shutdown_retains_tunnels_until_slow_stop_or_spawn_finishes(tmp_path, monkeypatch):
    """R2-P1-3: Lifespan shutdown keeps WG/WARP tunnels alive until slow stop_profile or spawn_browser exits."""
    # Default drain timeouts must exceed STOP_TIMEOUT_SECONDS.
    import inspect

    import src.services.browser.launcher as launcher_mod
    from src.services.browser.process import STOP_TIMEOUT_SECONDS
    from src.services.tunnels import manager as mgr_mod
    from src.services.warming.scheduler import WarmingSchedulerService

    ws_sig = inspect.signature(WarmingSchedulerService.stop_daemon)
    assert ws_sig.parameters["timeout"].default > STOP_TIMEOUT_SECONDS

    killpg_calls: list[tuple[int, int]] = []

    def _stub_killpg(pid: int, sig: int) -> None:
        killpg_calls.append((pid, sig))
        raise ProcessLookupError("stubbed")

    monkeypatch.setattr(mgr_mod.os, "killpg", _stub_killpg, raising=False)

    # Case A1: Slow stop_profile on WireGuard
    tm_wg = TunnelManager(home=tmp_path / "wg")
    tid = tm_wg.import_wireguard("SlowStopWG", VALID_WG_CONF)["id"]
    wg_proc = MagicMock(pid=31001)
    wg_proc.poll.return_value = None
    wg_proc.terminate.side_effect = lambda: setattr(wg_proc.poll, "return_value", 0)
    wg_proc.wait.return_value = 0
    monkeypatch.setattr(tm_wg, "_require_binary", lambda _t: tmp_path / "wireproxy")
    monkeypatch.setattr(mgr_mod, "_spawn_supervised", lambda *_a, **_kw: wg_proc)
    monkeypatch.setattr(mgr_mod, "_start_pipe_drainer", lambda *_a, **_kw: [])
    monkeypatch.setattr(mgr_mod, "_wait_for_tcp", lambda *_a, **_kw: (True, ""))

    bl_wg = BrowserLauncher(tunnel_manager=tm_wg)
    term_entered = threading.Event()
    allow_term_exit = threading.Event()
    browser_proc = MagicMock(pid=31002)
    browser_proc.poll.return_value = None
    browser_proc.stdout = None
    monkeypatch.setattr(launcher_mod, "spawn_browser", lambda *_a, **_kw: browser_proc)
    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *_a, **_kw: None)

    def _slow_terminate(p, _name, *_a, **_kw):
        if p is browser_proc:
            term_entered.set()
            allow_term_exit.wait(timeout=5.0)
            p.poll.return_value = 0

    monkeypatch.setattr(launcher_mod, "terminate", _slow_terminate)
    prof_wg = Profile(name="slow-wg", tunnel_id=tid, os_type="macos", engine="chrome")
    assert bl_wg.start_thread(prof_wg, lambda _m: None) is True
    deadline = time.monotonic() + 3.0
    while not bl_wg.is_running("slow-wg") and time.monotonic() < deadline:
        time.sleep(0.01)
    assert bl_wg.is_running("slow-wg")

    stop_t = threading.Thread(target=bl_wg.stop_profile, args=("slow-wg",))
    stop_t.start()
    assert term_entered.wait(timeout=3.0)

    drained = bl_wg.shutdown_all(timeout=0.1)
    assert drained is False
    retain = bl_wg.pending_tunnel_profiles()
    assert "slow-wg" in retain
    tm_wg.shutdown_all(retain_profiles=retain)
    assert wg_proc.terminate.call_count == 0, "Retained WG lease terminated while browser stopping!"
    allow_term_exit.set()
    stop_t.join(timeout=5.0)
    assert wg_proc.terminate.call_count == 1

    # Case A2: Slow stop_profile on shared WARP daemon
    tm_warp = TunnelManager(home=tmp_path / "warp")
    warp_cfg = tm_warp.warp_config_file
    warp_cfg.parent.mkdir(parents=True, exist_ok=True)
    warp_cfg.write_text("{}", encoding="utf-8")
    warp_proc = MagicMock(pid=32001)
    warp_proc.poll.return_value = None
    warp_proc.terminate.side_effect = lambda: setattr(warp_proc.poll, "return_value", 0)
    warp_proc.wait.return_value = 0
    monkeypatch.setattr(tm_warp, "_require_binary", lambda _t: tmp_path / "usque")
    monkeypatch.setattr(mgr_mod, "_spawn_supervised", lambda *_a, **_kw: warp_proc)
    tm_warp.start_warp(accept_tos=True)

    term_entered.clear()
    allow_term_exit.clear()
    browser_proc.poll.return_value = None
    bl_warp = BrowserLauncher(tunnel_manager=tm_warp)
    prof_warp = Profile(name="slow-warp", tunnel_id="warp", os_type="macos", engine="chrome")
    assert bl_warp.start_thread(prof_warp, lambda _m: None) is True
    deadline = time.monotonic() + 3.0
    while not bl_warp.is_running("slow-warp") and time.monotonic() < deadline:
        time.sleep(0.01)
    assert bl_warp.is_running("slow-warp")

    stop_w = threading.Thread(target=bl_warp.stop_profile, args=("slow-warp",))
    stop_w.start()
    assert term_entered.wait(timeout=3.0)
    assert bl_warp.shutdown_all(timeout=0.1) is False
    retain_w = bl_warp.pending_tunnel_profiles()
    assert "slow-warp" in retain_w
    tm_warp.shutdown_all(retain_profiles=retain_w)
    assert warp_proc.terminate.call_count == 0, (
        "Deferred WARP daemon terminated while browser stopping!"
    )
    allow_term_exit.set()
    stop_w.join(timeout=5.0)
    assert warp_proc.terminate.call_count == 1

    # Case B: Slow spawn_browser past drain timeout retains WG lease until spawn finishes
    tm_sp = TunnelManager(home=tmp_path / "spawn")
    tid_sp = tm_sp.import_wireguard("SlowSpawnWG", VALID_WG_CONF)["id"]
    wg_sp = MagicMock(pid=33001)
    wg_sp.poll.return_value = None
    wg_sp.terminate.side_effect = lambda: setattr(wg_sp.poll, "return_value", 0)
    wg_sp.wait.return_value = 0
    monkeypatch.setattr(tm_sp, "_require_binary", lambda _t: tmp_path / "wireproxy")
    monkeypatch.setattr(mgr_mod, "_spawn_supervised", lambda *_a, **_kw: wg_sp)

    bl_sp = BrowserLauncher(tunnel_manager=tm_sp)
    spawn_entered = threading.Event()
    allow_spawn_exit = threading.Event()
    late_browser = MagicMock(pid=33002)
    late_browser.poll.return_value = None
    late_browser.stdout = None
    order_b: list[str] = []

    def _blocked_spawn(_p, **_kw):
        spawn_entered.set()
        allow_spawn_exit.wait(timeout=5.0)
        return late_browser

    def _record_term(p, _name, *_a, **_kw):
        if p is late_browser:
            order_b.append("terminate_browser")
            p.poll.return_value = 0

    monkeypatch.setattr(launcher_mod, "spawn_browser", _blocked_spawn)
    monkeypatch.setattr(launcher_mod, "terminate", _record_term)
    wg_sp.terminate.side_effect = lambda: (
        order_b.append("terminate_wg"),
        setattr(wg_sp.poll, "return_value", 0),
    )

    prof_sp = Profile(name="slow-spawn", tunnel_id=tid_sp, os_type="macos", engine="chrome")
    sp_t = threading.Thread(target=bl_sp.start_thread, args=(prof_sp, lambda _m: None))
    sp_t.start()
    assert spawn_entered.wait(timeout=3.0)
    assert bl_sp.shutdown_all(timeout=0.1) is False
    retain_sp = bl_sp.pending_tunnel_profiles()
    assert "slow-spawn" in retain_sp
    tm_sp.shutdown_all(retain_profiles=retain_sp)
    assert wg_sp.terminate.call_count == 0
    allow_spawn_exit.set()
    sp_t.join(timeout=5.0)
    assert order_b == ["terminate_browser", "terminate_wg"], order_b


def test_r2_p1_4_ip_check_expected_tunnel_id_guards_stale_route(tmp_path, monkeypatch):
    """R2-P1-4: GET /profiles/{name}/ip-check?expected_tunnel_id=... returns 409 with 0 geo calls on mismatch."""
    import contextlib

    import src.api.routes.profiles as profiles_route
    from src.services.proxy.geo_check import GeoCheckResult

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    pm = container.profile_manager
    tm = container.tunnel_manager
    tid1 = tm.import_wireguard("TunnelOne", VALID_WG_CONF)["id"]
    tid2 = tm.import_wireguard(
        "TunnelTwo", VALID_WG_CONF.replace("us-free-01.example.com", "us-free-02.example.com")
    )["id"]
    assert pm.add_profile("ip-stale-p", "", "macos", engine="chrome")
    assert client.patch("/api/v1/profiles/ip-stale-p", json={"tunnel_id": tid1}).status_code == 200

    geo_calls: list[tuple[str | None, bool]] = []

    def _fake_check_geo(proxy, tz, loc, _dir, *, https_only=False):
        geo_calls.append((proxy, https_only))
        return GeoCheckResult(
            exit_ip="203.0.113.10",
            country="US",
            auto_timezone="America/New_York",
            suggested_locale="en-US",
            timezone=tz or "America/New_York",
            timezone_pinned=bool(tz),
            locale=loc or "en-US",
            locale_pinned=bool(loc),
            sources=[],
            warnings=[],
        )

    @contextlib.contextmanager
    def _fake_ephemeral(tid):
        yield "http://u:p@127.0.0.1:41000" if tid else ""

    monkeypatch.setattr(profiles_route, "check_geo", _fake_check_geo)
    monkeypatch.setattr(tm, "ephemeral_proxy", _fake_ephemeral)
    monkeypatch.setattr(tm, "active_proxy_for_profile", lambda *_a, **_kw: None)

    # Matching expected_tunnel_id -> 200
    r_ok = client.get(f"/api/v1/profiles/ip-stale-p/ip-check?expected_tunnel_id={tid1}")
    assert r_ok.status_code == 200, r_ok.text
    assert len(geo_calls) == 1
    assert geo_calls[0][1] is True

    # Switch to Direct -> stale expected_tunnel_id returns 409, 0 geo calls!
    assert (
        client.patch("/api/v1/profiles/ip-stale-p", json={"tunnel_id": "", "proxy": ""}).status_code
        == 200
    )
    geo_calls.clear()
    r_direct_stale = client.get(f"/api/v1/profiles/ip-stale-p/ip-check?expected_tunnel_id={tid1}")
    assert r_direct_stale.status_code == 409, r_direct_stale.text
    assert geo_calls == []

    # Switch to tid2 -> stale expected_tunnel_id=tid1 returns 409, 0 geo calls!
    assert client.patch("/api/v1/profiles/ip-stale-p", json={"tunnel_id": tid2}).status_code == 200
    r_switch_stale = client.get(f"/api/v1/profiles/ip-stale-p/ip-check?expected_tunnel_id={tid1}")
    assert r_switch_stale.status_code == 409, r_switch_stale.text
    assert geo_calls == []

    # Omitting expected_tunnel_id preserves existing behavior (200)
    r_omitted = client.get("/api/v1/profiles/ip-stale-p/ip-check")
    assert r_omitted.status_code == 200, r_omitted.text
    assert len(geo_calls) == 1
    assert geo_calls[0][1] is True
    tm.shutdown_all()


def test_r3_p2_3_tunnel_profile_ip_check_uses_https_only_sources(tmp_path, monkeypatch):
    """R3-P2-3: Tunnel-backed /profiles/{name}/ip-check excludes plaintext http://ip-api.com."""
    import contextlib

    import requests as requests_mod

    from src.services.proxy import geo_check as geo_mod

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    pm = container.profile_manager
    tm = container.tunnel_manager
    tid = tm.import_wireguard("HttpsGeoWG", VALID_WG_CONF)["id"]
    assert pm.add_profile("https-geo-p", "", "macos", engine="chrome")
    assert client.patch("/api/v1/profiles/https-geo-p", json={"tunnel_id": tid}).status_code == 200

    seen: list[tuple[str, dict | None]] = []

    def _fake_get(url, proxies=None, timeout=None):
        seen.append((url, proxies))
        resp = MagicMock(ok=True)
        resp.raise_for_status.return_value = None
        if "cloudflare.com" in url:
            resp.text = "ip=203.0.113.20\nloc=US\n"
        else:
            resp.json.return_value = {
                "status": "success",
                "ip": "203.0.113.20",
                "query": "203.0.113.20",
                "country": "US",
                "countryCode": "US",
                "city": "New York",
                "timezone": "America/New_York",
            }
        return resp

    monkeypatch.setattr(requests_mod, "get", _fake_get)
    monkeypatch.setattr(geo_mod, "_exit_ip", lambda _p: "203.0.113.20")
    monkeypatch.setattr(
        geo_mod, "_camoufox_geo_cached", lambda _ip: ("US", "America/New_York", "en-US", "New York")
    )

    # Branch 1: active lease proxy
    active_url = "http://u:p@127.0.0.1:41111"
    monkeypatch.setattr(tm, "active_proxy_for_profile", lambda *_a, **_kw: active_url)
    r_active = client.get("/api/v1/profiles/https-geo-p/ip-check")
    assert r_active.status_code == 200, r_active.text
    assert sorted(u for u, _ in seen) == [
        "https://ipinfo.io/json",
        "https://www.cloudflare.com/cdn-cgi/trace",
    ]
    assert all(p == {"http": active_url, "https": active_url} for _, p in seen)

    # Branch 2: ephemeral proxy
    seen.clear()
    eph_url = "http://u:p@127.0.0.1:41222"

    @contextlib.contextmanager
    def _fake_eph(_tid):
        yield eph_url

    monkeypatch.setattr(tm, "active_proxy_for_profile", lambda *_a, **_kw: None)
    monkeypatch.setattr(tm, "ephemeral_proxy", _fake_eph)
    r_eph = client.get("/api/v1/profiles/https-geo-p/ip-check")
    assert r_eph.status_code == 200, r_eph.text
    assert sorted(u for u, _ in seen) == [
        "https://ipinfo.io/json",
        "https://www.cloudflare.com/cdn-cgi/trace",
    ]
    assert all(p == {"http": eph_url, "https": eph_url} for _, p in seen)

    # Non-tunnel default still queries all 3 sources including ip-api.com
    seen.clear()
    geo_mod.check_geo(None)
    assert any(u.startswith("http://ip-api.com/") for u, _ in seen)
    tm.shutdown_all()


def test_r3_p2_4_runtime_staging_files_reclaimed_after_crash_preserving_live_manager(
    tmp_path, monkeypatch
):
    """R3-P2-4: Runtime staging .tmp_<mgr_id>_*.part files are reclaimed safely after manager crash."""
    from src.services.tunnels import manager as mgr_mod

    tm_live = TunnelManager(home=tmp_path)
    monkeypatch.setattr(tm_live, "_require_binary", lambda _t: tmp_path / "wireproxy")
    monkeypatch.setattr(mgr_mod, "_wait_for_tcp", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr(mgr_mod, "_start_pipe_drainer", lambda *_a, **_kw: [])

    killpg_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        mgr_mod.os,
        "killpg",
        lambda pid, sig: (
            killpg_calls.append((pid, sig)),
            (_ for _ in ()).throw(ProcessLookupError("stubbed")),
        ),
        raising=False,
    )

    staged_names: list[str] = []
    orig_replace = mgr_mod.replace_file

    def _spy_replace(src: str, dst: str) -> None:
        staged_names.append(Path(src).name)
        orig_replace(src, dst)

    monkeypatch.setattr(mgr_mod, "replace_file", _spy_replace)
    fake_proc = MagicMock(pid=44001)
    fake_proc.poll.return_value = None
    fake_proc.stdin = None
    fake_proc.stdout = None
    fake_proc.wait.return_value = 0
    monkeypatch.setattr(mgr_mod, "_spawn_supervised", lambda *_a, **_kw: fake_proc)

    tid = tm_live.import_wireguard("StagingWG", VALID_WG_CONF)["id"]
    tm_live.acquire_for_profile("stg-prof", tid)
    assert any(n.startswith(f".tmp_{tm_live._manager_id}_") for n in staged_names), staged_names

    dead_id = "deadbeef0123"
    dead_stage = tm_live.runtime_dir / f".tmp_{dead_id}_abc987.part"
    dead_lock = tm_live.runtime_dir / f".mgr_{dead_id}.lock"
    dead_stage.write_text(VALID_WG_CONF, encoding="utf-8")
    dead_lock.write_text("", encoding="utf-8")

    live_stage = tm_live.runtime_dir / f".tmp_{tm_live._manager_id}_xyz123.part"
    live_stage.write_text(VALID_WG_CONF, encoding="utf-8")

    tm_next = TunnelManager(home=tmp_path)
    try:
        assert not dead_stage.exists()
        assert not dead_lock.exists()
        assert live_stage.exists()
    finally:
        tm_next.shutdown_all()
        tm_live.shutdown_all()


def test_r3_p1_2_failed_termination_retains_tunnel_until_confirmed_exit_reap(tmp_path, monkeypatch):
    """R3-P1-2: Unconfirmed process exit keeps tunnel alive, returns clean=False, and reaps once after exit."""
    import src.services.browser.launcher as launcher_mod
    from src.services.tunnels import manager as mgr_mod

    monkeypatch.setattr(
        mgr_mod.os,
        "killpg",
        lambda *_a: (_ for _ in ()).throw(ProcessLookupError("stubbed")),
        raising=False,
    )
    monkeypatch.setattr(mgr_mod, "_start_pipe_drainer", lambda *_a, **_kw: [])
    monkeypatch.setattr(mgr_mod, "_wait_for_tcp", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *_a, **_kw: None)

    def _make_stubborn_pair(pid_wg: int, pid_br: int):
        wg = MagicMock(pid=pid_wg)
        wg.poll.return_value = None
        wg.stdin = None
        wg.stdout = None
        wg.terminate.side_effect = lambda: setattr(wg.poll, "return_value", 0)
        wg.wait.return_value = 0
        br = MagicMock(pid=pid_br)
        br.poll.return_value = None
        br.stdout = None
        return wg, br

    # Case 1: shutdown_all with stubborn browser
    tm1 = TunnelManager(home=tmp_path / "c1")
    tid1 = tm1.import_wireguard("StubbornShutdown", VALID_WG_CONF)["id"]
    wg1, br1 = _make_stubborn_pair(51001, 51002)
    monkeypatch.setattr(tm1, "_require_binary", lambda _t: tmp_path / "wireproxy")
    monkeypatch.setattr(mgr_mod, "_spawn_supervised", lambda *_a, **_kw: wg1)
    monkeypatch.setattr(launcher_mod, "spawn_browser", lambda *_a, **_kw: br1)
    monkeypatch.setattr(launcher_mod, "terminate", lambda *_a, **_kw: None)

    bl1 = BrowserLauncher(tunnel_manager=tm1)
    assert bl1.start_thread(Profile(name="s1", tunnel_id=tid1, os_type="macos"), lambda _m: None)
    deadline = time.monotonic() + 3.0
    while not bl1.is_running("s1") and time.monotonic() < deadline:
        time.sleep(0.01)
    assert bl1.shutdown_all(timeout=0.05) is False
    retain1 = bl1.pending_tunnel_profiles()
    assert "s1" in retain1
    tm1.shutdown_all(retain_profiles=retain1)
    assert wg1.terminate.call_count == 0
    with pytest.raises(launcher_mod.ProfileBusyError), bl1.exclusive("s1"):
        pass
    # Once process finally exits, reap releases the exact tunnel owner once.
    br1.poll.return_value = 0
    bl1.reap_terminating_sessions()
    assert wg1.terminate.call_count == 1
    assert bl1.pending_tunnel_profiles() == set()

    # Case 2: stop_profile with stubborn browser
    tm2 = TunnelManager(home=tmp_path / "c2")
    tid2 = tm2.import_wireguard("StubbornStop", VALID_WG_CONF)["id"]
    wg2, br2 = _make_stubborn_pair(52001, 52002)
    monkeypatch.setattr(tm2, "_require_binary", lambda _t: tmp_path / "wireproxy")
    monkeypatch.setattr(mgr_mod, "_spawn_supervised", lambda *_a, **_kw: wg2)
    monkeypatch.setattr(launcher_mod, "spawn_browser", lambda *_a, **_kw: br2)

    bl2 = BrowserLauncher(tunnel_manager=tm2)
    assert bl2.start_thread(Profile(name="s2", tunnel_id=tid2, os_type="macos"), lambda _m: None)
    deadline = time.monotonic() + 3.0
    while not bl2.is_running("s2") and time.monotonic() < deadline:
        time.sleep(0.01)
    assert bl2.stop_profile("s2", timeout=0.05) is False
    assert wg2.terminate.call_count == 0
    assert "s2" in bl2.pending_tunnel_profiles()
    with pytest.raises(launcher_mod.ProfileBusyError):
        bl2.start_thread(Profile(name="s2", tunnel_id=tid2, os_type="macos"), lambda _m: None)
    br2.poll.return_value = 0
    bl2.reap_terminating_sessions()
    bl2.reap_terminating_sessions()
    assert wg2.terminate.call_count == 1
    assert bl2.pending_tunnel_profiles() == set()

    # Case 3: post-spawn Thread.start failure with stubborn browser
    tm3 = MagicMock()
    tm3.acquire_for_profile.return_value = "http://u:p@127.0.0.1:43000"
    br3 = MagicMock(pid=53002)
    br3.poll.return_value = None
    br3.stdout = None
    monkeypatch.setattr(launcher_mod, "spawn_browser", lambda *_a, **_kw: br3)
    real_start = threading.Thread.start

    def _boom_thread(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(threading.Thread, "start", _boom_thread)
    bl3 = BrowserLauncher(tunnel_manager=tm3)
    assert bl3.start_thread(Profile(name="s3", tunnel_id="warp", os_type="macos"), lambda _m: None)
    monkeypatch.setattr(threading.Thread, "start", real_start)
    assert tm3.release_for_profile.call_count == 0
    assert "s3" in bl3.pending_tunnel_profiles()
    br3.poll.return_value = 0
    bl3.reap_terminating_sessions()
    assert tm3.release_for_profile.call_count == 1
    assert bl3.pending_tunnel_profiles() == set()


def test_r3_p2_1_relaunch_and_exclusive_blocked_while_profile_terminating(monkeypatch):
    """R3-P2-1: Same-profile relaunch and exclusive() are rejected while previous VPN browser is stopping."""
    import src.services.browser.launcher as launcher_mod

    mock_tm = MagicMock()
    mock_tm.acquire_for_profile.return_value = "http://u:p@127.0.0.1:44000"
    bl = BrowserLauncher(tunnel_manager=mock_tm)
    proc = MagicMock(pid=54001)
    proc.poll.return_value = None
    proc.stdout = None
    monkeypatch.setattr(launcher_mod, "spawn_browser", lambda *_a, **_kw: proc)
    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *_a, **_kw: None)

    term_entered = threading.Event()
    allow_term = threading.Event()

    def _blocking_terminate(p, _name, *_a, **_kw):
        if p is proc:
            term_entered.set()
            allow_term.wait(timeout=5.0)
            p.poll.return_value = 0

    monkeypatch.setattr(launcher_mod, "terminate", _blocking_terminate)
    prof = Profile(name="vpn-stop-race", tunnel_id="warp", os_type="macos", engine="chrome")
    assert bl.start_thread(prof, lambda _m: None) is True
    deadline = time.monotonic() + 3.0
    while not bl.is_running("vpn-stop-race") and time.monotonic() < deadline:
        time.sleep(0.01)

    stop_t = threading.Thread(target=bl.stop_profile, args=("vpn-stop-race",))
    stop_t.start()
    assert term_entered.wait(timeout=3.0)

    with pytest.raises(launcher_mod.ProfileBusyError):
        bl.start_thread(prof, lambda _m: None)
    with pytest.raises(launcher_mod.ProfileBusyError), bl.exclusive("vpn-stop-race"):
        pass
    assert mock_tm.acquire_for_profile.call_count == 1

    allow_term.set()
    stop_t.join(timeout=5.0)
    assert mock_tm.release_for_profile.call_count == 1
    assert bl.start_thread(prof, lambda _m: None) is True
    bl.shutdown_all()


def test_r3_p2_2_shutdown_all_bounds_multiple_slow_active_browsers_by_shared_deadline(monkeypatch):
    """R3-P2-2: shutdown_all shares one remaining deadline across multiple slow active browsers."""
    import src.services.browser.launcher as launcher_mod

    bl = BrowserLauncher()
    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *_a, **_kw: None)
    procs = {}
    for idx in range(3):
        name = f"slow-{idx}"
        p = MagicMock(pid=55000 + idx)
        p.poll.return_value = None
        p.stdout = None
        bl._active_sessions[name] = p
        procs[name] = p

    # Charge one second for dispatch without freezing the shutdown deadline.
    clock = MagicMock(wraps=time)
    start = iter([time.monotonic() - 1.0])
    clock.monotonic.side_effect = lambda: next(start, time.monotonic())
    rendezvous = threading.Barrier(len(procs), timeout=3)
    seen_timeouts: dict[str, float] = {}

    def _slow_term(_p, name, timeout=8):
        seen_timeouts[name] = timeout
        with contextlib.suppress(threading.BrokenBarrierError):
            rendezvous.wait()

    monkeypatch.setattr(launcher_mod, "terminate", _slow_term)
    with monkeypatch.context() as timing:
        timing.setattr(launcher_mod, "time", clock)
        assert bl.shutdown_all(timeout=2.0) is False
    assert not rendezvous.broken
    assert seen_timeouts.keys() == procs.keys()
    assert all(0 < t <= 1.0 for t in seen_timeouts.values()), seen_timeouts
    assert bl.pending_tunnel_profiles() == {"slow-0", "slow-1", "slow-2"}
    for p in procs.values():
        p.poll.return_value = 0
    deadline = time.monotonic() + 1.0
    while bl.pending_tunnel_profiles() and time.monotonic() < deadline:
        bl.reap_terminating_sessions()
        time.sleep(0.01)
    assert bl.pending_tunnel_profiles() == set()


def test_r4_p1_1_wait_for_exit_error_retains_live_session_and_tunnel(monkeypatch):
    """R4-P1-1: If proc.wait() raises while process is alive, session and tunnel remain owned until exit."""
    import src.services.browser.launcher as launcher_mod

    mock_tm = MagicMock()
    mock_tm.acquire_for_profile.return_value = "http://u:p@127.0.0.1:46000"
    bl = BrowserLauncher(tunnel_manager=mock_tm)
    proc = MagicMock(pid=61001)
    proc.poll.return_value = None
    proc.stdout = None
    proc.wait.side_effect = OSError("EINTR")
    monkeypatch.setattr(launcher_mod, "spawn_browser", lambda *_a, **_kw: proc)

    prof = Profile(name="wait-err-p", tunnel_id="warp", os_type="macos", engine="chrome")
    assert bl.start_thread(prof, lambda _m: None) is True
    deadline = time.monotonic() + 3.0
    while not bl.is_running("wait-err-p") and time.monotonic() < deadline:
        time.sleep(0.01)

    time.sleep(0.1)
    assert mock_tm.release_for_profile.call_count == 0
    assert bl.is_running("wait-err-p") is True
    assert "wait-err-p" in bl.pending_tunnel_profiles()

    proc.poll.return_value = 0
    deadline = time.monotonic() + 2.0
    while (
        mock_tm.release_for_profile.call_count == 0 or bl.pending_tunnel_profiles()
    ) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert mock_tm.release_for_profile.call_count == 1
    assert bl.is_running("wait-err-p") is False
    assert bl.pending_tunnel_profiles() == set()


def test_r4_p2_1_failed_stop_returns_409_and_retry_stop_targets_terminating_session(
    tmp_path, monkeypatch
):
    """R4-P2-1: Failed stop returns 409 (not 200), retains session, and retry stop targets terminating proc."""
    import src.services.browser.launcher as launcher_mod

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    pm = container.profile_manager
    bl = container.browser_launcher
    assert pm.add_profile("retry-stop-p", "", "macos", engine="chrome")
    assert (
        client.patch("/api/v1/profiles/retry-stop-p", json={"tunnel_id": "warp"}).status_code == 200
    )

    monkeypatch.setattr(
        container.tunnel_manager,
        "acquire_for_profile",
        lambda *_a, **_kw: "http://u:p@127.0.0.1:46100",
    )
    released: list[str | None] = []
    monkeypatch.setattr(
        container.tunnel_manager,
        "release_for_profile",
        lambda _name, owner_token=None: released.append(owner_token),
    )

    proc = MagicMock(pid=62001)
    proc.poll.return_value = None
    proc.stdout = None
    monkeypatch.setattr(launcher_mod, "spawn_browser", lambda *_a, **_kw: proc)
    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *_a, **_kw: None)

    term_state = {"succeed": False, "calls": 0}

    def _term(p, _name, *_a, **_kw):
        if p is proc:
            term_state["calls"] += 1
            if term_state["succeed"]:
                p.poll.return_value = 0

    monkeypatch.setattr(launcher_mod, "terminate", _term)
    assert bl.start_thread(pm.profiles["retry-stop-p"], lambda _m: None) is True
    deadline = time.monotonic() + 3.0
    while not bl.is_running("retry-stop-p") and time.monotonic() < deadline:
        time.sleep(0.01)

    r1 = client.post("/api/v1/browser/retry-stop-p/stop")
    assert r1.status_code == 409, r1.text
    assert "still terminating" in r1.json()["detail"].lower()
    assert released == []
    assert bl.has_live_terminating("retry-stop-p") is True
    # R5-P2-3: Failed stop stays visible in status/running/profile while warming reuse stays ineligible.
    assert client.get("/api/v1/browser/retry-stop-p/status").json()["is_running"] is True
    assert "retry-stop-p" in client.get("/api/v1/browser").json()["running"]
    assert client.get("/api/v1/profiles/retry-stop-p").json()["is_running"] is True
    assert bl.active_session_id("retry-stop-p") is None
    with pytest.raises(launcher_mod.ProfileBusyError):
        bl.start_thread(pm.profiles["retry-stop-p"], lambda _m: None)

    term_state["succeed"] = True
    r2 = client.post("/api/v1/browser/retry-stop-p/stop")
    assert r2.status_code == 200, r2.text
    assert term_state["calls"] == 2
    assert len(released) == 1
    assert bl.has_live_terminating("retry-stop-p") is False
    assert client.get("/api/v1/browser/retry-stop-p/status").json()["is_running"] is False
    assert "retry-stop-p" not in client.get("/api/v1/browser").json()["running"]
    assert bl.pending_tunnel_profiles() == set()


def test_r4_p2_2_shutdown_bounds_slow_releasers_and_real_terminate_budget(monkeypatch):
    """R4-P2-2: shutdown_all bounds slow tunnel releasers, and process.terminate obeys remaining deadline."""
    import src.services.browser.launcher as launcher_mod
    from src.services.browser import process as proc_mod

    bl = BrowserLauncher()
    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *_a, **_kw: None)

    def _exit_now(p, _name, *_a, **_kw):
        p.poll.return_value = 0

    monkeypatch.setattr(launcher_mod, "terminate", _exit_now)
    released: list[str] = []
    rel_unblock = threading.Event()
    for idx in range(3):
        name = f"rel-{idx}"
        p = MagicMock(pid=63000 + idx)
        p.poll.return_value = None
        p.stdout = None
        bl._active_sessions[name] = p

        def _slow_rel(n=name):
            rel_unblock.wait(timeout=5.0)
            released.append(n)

        bl._tunnel_releasers[name] = _slow_rel

    try:
        t0 = time.monotonic()
        clean = bl.shutdown_all(timeout=0.05)
        elapsed = time.monotonic() - t0
        assert clean is False
        assert released == []
        assert elapsed < 1.0, f"shutdown_all blocked on slow releasers: {elapsed:.3f}s"
        assert bl.pending_tunnel_profiles()
    finally:
        rel_unblock.set()

    deadline = time.monotonic() + 2.0
    while (len(released) < 3 or bl.pending_tunnel_profiles()) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert set(released) == {"rel-0", "rel-1", "rel-2"}
    assert bl.pending_tunnel_profiles() == set()

    # Subcase B: check the requested wait even if the killed child exits immediately.
    waits = []
    clock = MagicMock(wraps=time)
    clock.monotonic.return_value = 0.0

    class _SlowHungProc:
        pid = 63999
        stdin = None

        def __init__(self):
            self._killed = False

        def poll(self):
            return -9 if self._killed else None

        def terminate(self):
            pass

        def kill(self):
            self._killed = True

        def wait(self, timeout=None):
            waits.append(timeout)
            if not self._killed:
                clock.monotonic.return_value += timeout
                raise subprocess.TimeoutExpired("slow", timeout)
            return -9

    monkeypatch.setattr(proc_mod, "time", clock)
    monkeypatch.setattr(proc_mod, "cleanup", lambda _p, **_kw: None)
    proc_mod.terminate(_SlowHungProc(), "slow-hung", timeout=0.25)
    assert len(waits) == 2 and waits[0] == 0.25 and 0 <= waits[1] <= 0.02


def test_r4_p2_3_tunnel_ip_check_never_downloads_mmdb(tmp_path, monkeypatch):
    """R4-P2-3: Tunnel-backed check_geo(https_only=True) never calls download_mmdb even when DB is missing or stale."""
    import contextlib

    import camoucore.geolocation as camou_geo
    import requests as requests_mod

    from src.services.proxy import geo_check as geo_mod

    mmdb_dir = tmp_path / "mmdb"
    mmdb_dir.mkdir()
    monkeypatch.setattr(camou_geo, "MMDB_DIR", mmdb_dir)

    def _forbid_download(*_a, **_kw):
        raise AssertionError("Direct MMDB download is forbidden for tunnel checks")

    monkeypatch.setattr(camou_geo, "download_mmdb", _forbid_download, raising=False)
    monkeypatch.setattr(camou_geo, "webdl", _forbid_download, raising=False)
    geo_mod._REMOTE_GEO_CACHE.clear()
    geo_mod._REMOTE_GEO_HTTPS_CACHE.clear()

    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    pm = container.profile_manager
    tm = container.tunnel_manager
    tid = tm.import_wireguard("NoDlWG", VALID_WG_CONF)["id"]
    assert pm.add_profile("nodl-p", "", "macos", engine="chrome")
    assert client.patch("/api/v1/profiles/nodl-p", json={"tunnel_id": tid}).status_code == 200

    seen: list[tuple[str, dict | None]] = []

    def _fake_get(url, proxies=None, timeout=None):
        seen.append((url, proxies))
        resp = MagicMock(ok=True)
        resp.raise_for_status.return_value = None
        if "cloudflare.com" in url:
            resp.text = "ip=8.8.8.8\nloc=DE\n"
        else:
            resp.json.return_value = {
                "ip": "8.8.8.8",
                "country": "DE",
                "city": "Frankfurt",
                "timezone": "Europe/Berlin",
            }
        return resp

    eph_url = "http://u:p@127.0.0.1:46200"

    @contextlib.contextmanager
    def _fake_eph(_tid):
        yield eph_url

    monkeypatch.setattr(requests_mod, "get", _fake_get)
    monkeypatch.setattr(geo_mod, "_exit_ip", lambda _p: "8.8.8.8")
    monkeypatch.setattr(tm, "active_proxy_for_profile", lambda *_a, **_kw: None)
    monkeypatch.setattr(tm, "ephemeral_proxy", _fake_eph)

    # Case 1: missing MMDB
    r1 = client.get("/api/v1/profiles/nodl-p/ip-check")
    assert r1.status_code == 200, r1.text
    assert r1.json()["country"] == "DE"
    assert seen and all(u.startswith("https://") for u, _ in seen)
    assert all(p == {"http": eph_url, "https": eph_url} for _, p in seen)

    # Case 2: corrupt/unreadable MMDB file (real exception from local reader falls back to proxied HTTPS)
    geo_mod._REMOTE_GEO_HTTPS_CACHE.clear()
    seen.clear()
    stale_db = mmdb_dir / "geolite2-ipv4.mmdb"
    stale_db.write_bytes(b"not-a-real-mmdb")
    os.utime(stale_db, (946684800, 946684800))
    r2 = client.get("/api/v1/profiles/nodl-p/ip-check")
    assert r2.status_code == 200, r2.text
    assert r2.json()["country"] == "DE"
    assert seen and all(u.startswith("https://") for u, _ in seen)
    assert any(u == "https://ipinfo.io/8.8.8.8/json" for u, _ in seen)
    assert all(p == {"http": eph_url, "https": eph_url} for _, p in seen)

    # Case 3: explicit OSError from _camoufox_geo_cached still falls back cleanly
    geo_mod._REMOTE_GEO_HTTPS_CACHE.clear()
    seen.clear()
    monkeypatch.setattr(
        geo_mod,
        "_camoufox_geo_cached",
        lambda _ip: (_ for _ in ()).throw(OSError("corrupt mmdb")),
    )
    r3 = client.get("/api/v1/profiles/nodl-p/ip-check")
    assert r3.status_code == 200, r3.text
    assert r3.json()["country"] == "DE"
    assert any(u == "https://ipinfo.io/8.8.8.8/json" for u, _ in seen)
    tm.shutdown_all()


def test_r5_p2_1_shutdown_bounds_slow_display_cleanup(monkeypatch):
    """R5-P2-1: Slow display.stop_for_runner does not exceed shutdown_all's shared deadline."""
    import src.services.browser.display as display_mod
    import src.services.browser.launcher as launcher_mod

    disp_done = threading.Event()
    disp_unblock = threading.Event()

    def _slow_stop_for_runner(_pid, grace=2.0):
        disp_unblock.wait(timeout=5.0)
        disp_done.set()
        return True

    monkeypatch.setattr(display_mod, "stop_for_runner", _slow_stop_for_runner)
    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *_a, **_kw: None)
    bl = BrowserLauncher()
    proc = MagicMock(pid=65001)
    proc.poll.return_value = None
    proc.stdin = None
    proc.terminate.side_effect = lambda: setattr(proc.poll, "return_value", 0)
    proc.wait.return_value = 0
    bl._active_sessions["disp-slow"] = proc

    try:
        t0 = time.monotonic()
        clean = bl.shutdown_all(timeout=0.03)
        elapsed = time.monotonic() - t0
        assert clean is False
        assert not disp_done.is_set()
        assert elapsed < 1.0, f"shutdown_all blocked on slow display cleanup: {elapsed:.3f}s"
        assert "disp-slow" in bl.pending_tunnel_profiles()
    finally:
        disp_unblock.set()
    assert disp_done.wait(timeout=2.0)
    deadline = time.monotonic() + 2.0
    while bl.pending_tunnel_profiles() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert bl.pending_tunnel_profiles() == set()


def test_r5_p2_2_pending_tunnel_profiles_is_nonblocking_with_slow_releaser(monkeypatch):
    """R5-P2-2: pending_tunnel_profiles() never blocks on slow releasers after late process exit."""
    import src.services.browser.launcher as launcher_mod

    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *_a, **_kw: None)
    monkeypatch.setattr(launcher_mod, "terminate", lambda *_a, **_kw: None)
    bl = BrowserLauncher()
    proc = MagicMock(pid=65101)
    proc.poll.return_value = None
    proc.stdout = None
    released: list[str] = []
    rel_unblock = threading.Event()

    def _slow_rel():
        rel_unblock.wait(timeout=5.0)
        released.append("late")

    bl._active_sessions["late-rel"] = proc
    bl._tunnel_releasers["late-rel"] = _slow_rel
    assert bl.shutdown_all(timeout=0.03) is False

    # Process exits after final kill; pending_tunnel_profiles must still return immediately.
    try:
        proc.poll.return_value = 0
        t0 = time.monotonic()
        names = bl.pending_tunnel_profiles()
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0, f"pending_tunnel_profiles blocked for {elapsed:.3f}s"
        assert released == []
        assert "late-rel" in names
    finally:
        rel_unblock.set()

    deadline = time.monotonic() + 2.0
    while (not released or bl.pending_tunnel_profiles()) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert released == ["late"]
    assert bl.pending_tunnel_profiles() == set()


def test_r5_p2_5_patch_profile_expected_tunnel_id_precondition(tmp_path, monkeypatch):
    """R5-P2-5: PATCH /profiles/{name} enforces expected_tunnel_id atomically."""
    container, client = _setup_r4_isolated_app(tmp_path, monkeypatch)
    pm = container.profile_manager
    tm = container.tunnel_manager
    tid = tm.import_wireguard("PrecondWG", VALID_WG_CONF)["id"]
    assert pm.add_profile("precond-p", "", "macos", engine="chrome")
    assert client.patch("/api/v1/profiles/precond-p", json={"tunnel_id": tid}).status_code == 200

    # Matching precondition -> 200
    r_ok = client.patch(
        "/api/v1/profiles/precond-p",
        json={"timezone": "Europe/Berlin", "locale": "de-DE", "expected_tunnel_id": tid},
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["timezone"] == "Europe/Berlin"
    assert r_ok.json()["locale"] == "de-DE"

    # Switch to Direct behind the editor, then submit stale expected_tunnel_id -> 409, no overwrite!
    assert (
        client.patch("/api/v1/profiles/precond-p", json={"tunnel_id": "", "proxy": ""}).status_code
        == 200
    )
    r_stale = client.patch(
        "/api/v1/profiles/precond-p",
        json={"timezone": "Asia/Tokyo", "locale": "ja-JP", "expected_tunnel_id": tid},
    )
    assert r_stale.status_code == 409, r_stale.text
    after = client.get("/api/v1/profiles/precond-p").json()
    assert after["tunnel_id"] is None
    assert after["timezone"] == "Europe/Berlin"
    assert after["locale"] == "de-DE"

    # R6-P2-5: Proxy -> WARP direction also rejects stale expected_tunnel_id=None without clearing WARP.
    assert (
        client.patch(
            "/api/v1/profiles/precond-p", json={"proxy": "http://1.2.3.4:8080", "tunnel_id": None}
        ).status_code
        == 200
    )
    assert client.patch("/api/v1/profiles/precond-p", json={"tunnel_id": "warp"}).status_code == 200
    r_proxy_stale = client.patch(
        "/api/v1/profiles/precond-p",
        json={
            "proxy": "http://1.2.3.4:8080",
            "timezone": "UTC",
            "locale": "en-US",
            "expected_tunnel_id": None,
        },
    )
    assert r_proxy_stale.status_code == 409, r_proxy_stale.text
    after_warp = client.get("/api/v1/profiles/precond-p").json()
    assert after_warp["tunnel_id"] == "warp"
    assert after_warp["timezone"] == "Europe/Berlin"
    tm.shutdown_all()


def test_r6_p2_1_shutdown_all_gives_responsive_browsers_graceful_terminate_despite_hung_first(
    monkeypatch,
):
    """R6-P2-1: One hung browser does not deprive subsequent responsive browsers of graceful terminate()."""
    import src.services.browser.launcher as launcher_mod

    bl = BrowserLauncher()
    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *_a, **_kw: None)
    actions: dict[str, list[str]] = {"b0": [], "b1": [], "b2": []}
    responsive_done = threading.Event()
    responsive_lock = threading.Lock()
    responsive_remaining = {"count": 2}

    for idx, name in enumerate(("b0", "b1", "b2")):
        p = MagicMock(pid=71000 + idx)
        p.poll.return_value = None
        p.stdout = None
        p.kill.side_effect = lambda n=name, proc=p: (
            actions[n].append("kill"),
            setattr(proc.poll, "return_value", -9),
        )
        bl._active_sessions[name] = p

    def _term(p, name, timeout=8):
        if name == "b0":
            actions[name].append("graceful")
            responsive_done.wait(timeout=max(0.0, float(timeout)))
            p.kill()
        else:
            actions[name].append("graceful")
            p.poll.return_value = 0
            with responsive_lock:
                responsive_remaining["count"] -= 1
                if responsive_remaining["count"] == 0:
                    responsive_done.set()

    monkeypatch.setattr(launcher_mod, "terminate", _term)
    clean = bl.shutdown_all(timeout=2.0)
    assert responsive_done.is_set()
    assert clean is True
    assert actions["b0"] == ["graceful", "kill"], actions
    assert actions["b1"] == ["graceful"], actions
    assert actions["b2"] == ["graceful"], actions


def test_r6_p2_2_monitor_and_post_spawn_terminating_entries_preserve_session_id(monkeypatch):
    """R6-P2-2: Monitor (BROWSER_CLOSED/LAUNCH_FAILED) and post-spawn failure entries keep session_id."""
    import src.services.browser.launcher as launcher_mod
    from src.services.browser.launcher import _LaunchResult

    # Case 1: BROWSER_CLOSED retains session_id for scoped retry stop_profile
    bl = BrowserLauncher()
    proc1 = MagicMock(pid=72001)
    proc1.poll.return_value = None
    proc1.stdout = io.StringIO("BROWSER_CLOSED\n")
    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *_a, **_kw: None)
    allow_exit = {"ok": False}

    def _term(p, _name, *_a, **_kw):
        if allow_exit["ok"]:
            p.poll.return_value = 0

    monkeypatch.setattr(launcher_mod, "terminate", _term)
    bl._active_sessions["m-closed"] = proc1
    sid1 = bl._session_token_locked("m-closed")
    assert sid1 is not None
    bl._monitor_process(proc1, "m-closed", lambda _m: None, None, lambda: None, _LaunchResult(sid1))
    assert bl.stop_profile("m-closed", expected_session_id=sid1 + 999) is False
    allow_exit["ok"] = True
    assert bl.stop_profile("m-closed", expected_session_id=sid1) is True

    # Case 2: LAUNCH_FAILED retains session_id
    proc2 = MagicMock(pid=72002)
    proc2.poll.return_value = None
    proc2.stdout = io.StringIO("LAUNCH_FAILED: boom\n")
    allow_exit["ok"] = False
    bl._active_sessions["m-fail"] = proc2
    sid2 = bl._session_token_locked("m-fail")
    assert sid2 is not None
    bl._monitor_process(proc2, "m-fail", lambda _m: None, None, lambda: None, _LaunchResult(sid2))
    assert bl.stop_profile("m-fail", expected_session_id=sid2 + 999) is False
    allow_exit["ok"] = True
    assert bl.stop_profile("m-fail", expected_session_id=sid2) is True

    # Case 3: post-spawn startup failure retains session_id
    proc3 = MagicMock(pid=72003)
    proc3.poll.return_value = None
    proc3.stdout = None
    allow_exit["ok"] = False
    monkeypatch.setattr(launcher_mod, "spawn_browser", lambda *_a, **_kw: proc3)
    real_start = threading.Thread.start

    def _fail_start(self):
        raise RuntimeError("no threads")

    monkeypatch.setattr(threading.Thread, "start", _fail_start)
    bl.start_thread(Profile(name="m-spawn", os_type="macos", engine="chrome"), lambda _m: None)
    monkeypatch.setattr(threading.Thread, "start", real_start)
    with bl._lock:
        sids = [
            e.session_id for e in bl._terminating_sessions.values() if e.profile_name == "m-spawn"
        ]
    assert len(sids) == 1 and sids[0] is not None
    assert bl.stop_profile("m-spawn", expected_session_id=sids[0] + 999) is False
    allow_exit["ok"] = True
    assert bl.stop_profile("m-spawn", expected_session_id=sids[0]) is True


def test_r6_p2_3_wait_for_exit_display_cleanup_tracked_by_shutdown_all(monkeypatch):
    """R6-P2-3: Display cleanup started by wait_for_exit is shared with and tracked by shutdown_all."""
    import src.services.browser.display as display_mod
    from src.services.browser import process as proc_mod

    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def _blocked_stop(_pid, grace=2.0):
        calls["n"] += 1
        entered.set()
        release.wait(timeout=5.0)
        return True

    monkeypatch.setattr(display_mod, "stop_for_runner", _blocked_stop)
    bl = BrowserLauncher()
    proc = MagicMock(pid=73001)
    proc.poll.return_value = 0
    proc.stdin = None
    bl._active_sessions["disp-watch"] = proc

    watcher = threading.Thread(target=proc_mod.cleanup, args=(proc,), daemon=True)
    watcher.start()
    try:
        assert entered.wait(timeout=3.0)
        t0 = time.monotonic()
        clean = bl.shutdown_all(timeout=0.03)
        elapsed = time.monotonic() - t0
        assert clean is False
        assert elapsed < 1.0, f"shutdown_all blocked on watcher display cleanup: {elapsed:.3f}s"
        assert "disp-watch" in bl.pending_tunnel_profiles()
        assert calls["n"] == 1
    finally:
        release.set()
        watcher.join(timeout=3.0)
    deadline = time.monotonic() + 2.0
    while bl.pending_tunnel_profiles() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert bl.pending_tunnel_profiles() == set()
    assert calls["n"] == 1


def test_r6_p2_4_thread_start_failure_does_not_block_shutdown_cleanup_inline(monkeypatch):
    """R6-P2-4: Thread.start RuntimeError defers display and tunnel cleanup without blocking shutdown_all."""
    import src.services.browser.display as display_mod
    import src.services.browser.launcher as launcher_mod

    disp_calls: list[int] = []
    rel_calls: list[str] = []
    unblock = threading.Event()

    def _slow_disp(pid, grace=2.0):
        unblock.wait(timeout=5.0)
        disp_calls.append(pid)
        return True

    monkeypatch.setattr(display_mod, "stop_for_runner", _slow_disp)
    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *_a, **_kw: None)

    bl = BrowserLauncher()
    proc = MagicMock(pid=74001)
    proc.poll.return_value = None
    proc.stdin = None
    proc.terminate.side_effect = lambda: setattr(proc.poll, "return_value", 0)
    proc.wait.return_value = 0

    def _slow_rel():
        unblock.wait(timeout=5.0)
        rel_calls.append("rel")

    bl._active_sessions["oom-thread"] = proc
    bl._tunnel_releasers["oom-thread"] = _slow_rel

    real_start = threading.Thread.start

    def _no_threads(self):
        raise RuntimeError("can't start new thread")

    try:
        monkeypatch.setattr(threading.Thread, "start", _no_threads)
        t0 = time.monotonic()
        clean = bl.shutdown_all(timeout=0.03)
        elapsed = time.monotonic() - t0
        monkeypatch.setattr(threading.Thread, "start", real_start)

        assert clean is False
        assert elapsed < 1.0, f"shutdown_all blocked inline on RuntimeError: {elapsed:.3f}s"
        assert disp_calls == []
        assert rel_calls == []
        assert "oom-thread" in bl.pending_tunnel_profiles()
    finally:
        monkeypatch.setattr(threading.Thread, "start", real_start)
        unblock.set()

    # Once threads are available again, reap/background cleanup finishes deferred cleanup.
    deadline = time.monotonic() + 2.0
    while (rel_calls != ["rel"] or bl.pending_tunnel_profiles()) and time.monotonic() < deadline:
        bl.reap_terminating_sessions()
        time.sleep(0.02)
    assert rel_calls == ["rel"]
    assert bl.pending_tunnel_profiles() == set()


def test_r7_p2_1_shutdown_all_not_starved_by_blocked_on_session_ready(monkeypatch):
    """R7-P2-1: A blocked on_session_ready callback holding notify_lock does not starve later browsers."""
    import src.services.browser.launcher as launcher_mod

    bl = BrowserLauncher()
    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *_a, **_kw: None)
    ready_entered = threading.Event()
    release_ready = threading.Event()
    b_events: list[str] = []

    def _slow_ready(*_a, **_kw):
        ready_entered.set()
        release_ready.wait(timeout=5.0)

    proc_a = MagicMock(pid=75001)
    proc_a.poll.return_value = None
    proc_a.stdout = io.StringIO("BROWSER_STARTED\n")
    proc_b = MagicMock(pid=75002)
    proc_b.poll.return_value = None
    proc_b.stdout = None
    procs = iter([proc_a, proc_b])
    monkeypatch.setattr(launcher_mod, "spawn_browser", lambda *_a, **_kw: next(procs))

    def _term(p, _name, *_a, **_kw):
        if p is proc_b:
            b_events.append("graceful")
            p.poll.return_value = 0

    monkeypatch.setattr(launcher_mod, "terminate", _term)
    assert bl.start_thread(
        Profile(name="blk-a", os_type="macos", engine="chrome"),
        lambda _m: None,
        on_session_ready=_slow_ready,
    )
    try:
        assert ready_entered.wait(timeout=3.0)
        assert bl.start_thread(
            Profile(name="rsp-b", os_type="macos", engine="chrome"), lambda _m: None
        )
        assert bl.is_running("rsp-b")
        t0 = time.monotonic()
        clean = bl.shutdown_all(timeout=0.25)
        elapsed = time.monotonic() - t0
        assert clean is False
        assert elapsed < 1.0, f"shutdown_all blocked on blk-a canceller: {elapsed:.3f}s"
        assert b_events == ["graceful"], b_events
    finally:
        proc_a.poll.return_value = 0
        release_ready.set()
    assert _wait_until(lambda: not bl.pending_tunnel_profiles(), timeout=2.0)


def test_r7_p2_2_status_polling_preserves_pending_display_cleanup_for_shutdown(monkeypatch):
    """R7-P2-2: Polling status after exit retains pending display cleanup so shutdown_all returns False."""
    import src.services.browser.display as display_mod
    from src.services.browser import process as proc_mod

    entered = threading.Event()
    release = threading.Event()

    def _blocked_disp(_pid, grace=2.0):
        entered.set()
        release.wait(timeout=5.0)
        return True

    monkeypatch.setattr(display_mod, "stop_for_runner", _blocked_disp)
    bl = BrowserLauncher()
    proc = MagicMock(pid=76001)
    proc.poll.return_value = 0
    proc.stdin = None
    bl._active_sessions["poll-disp"] = proc

    watcher = threading.Thread(target=proc_mod.cleanup, args=(proc,), daemon=True)
    watcher.start()
    assert entered.wait(timeout=3.0)

    # Poll every active-reaping helper BEFORE calling shutdown_all().
    assert "poll-disp" not in bl.running_profile_names()
    assert bl.is_running("poll-disp") is False
    assert bl.active_session_id("poll-disp") is None
    assert "poll-disp" in bl.pending_tunnel_profiles()
    assert bl.shutdown_all(timeout=0.03) is False
    assert "poll-disp" in bl.pending_tunnel_profiles()

    release.set()
    watcher.join(timeout=3.0)
    deadline = time.monotonic() + 1.0
    while bl.pending_tunnel_profiles() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert bl.pending_tunnel_profiles() == set()


def test_r7_p2_3_deferred_display_cleanup_wakes_existing_waiters(monkeypatch):
    """R7-P2-3: Existing cleanup waiter is woken when a subsequent cleanup() completes."""
    import src.services.browser.display as display_mod
    from src.services.browser import process as proc_mod

    disp_ran = threading.Event()
    monkeypatch.setattr(
        display_mod, "stop_for_runner", lambda _pid, grace=2.0: disp_ran.set() or True
    )
    proc = MagicMock(pid=77001)
    proc.poll.return_value = 0
    proc.stdin = None

    real_start = threading.Thread.start
    # Simulate a waiter obtaining the shared Event right before owner Thread.start raises RuntimeError.
    orig_event = proc_mod.threading.Event
    captured: list[threading.Event] = []
    waiter_done = threading.Event()

    def _spy_event():
        ev = orig_event()
        captured.append(ev)
        return ev

    def _fail_start(self):
        # Waiter observes the shared event while it is registered in _PENDING_DISPLAY_CLEANUPS.
        assert proc_mod.pending_cleanup_event(proc) is captured[0]
        raise RuntimeError("no threads")

    monkeypatch.setattr(proc_mod.threading, "Event", _spy_event)
    monkeypatch.setattr(threading.Thread, "start", _fail_start)
    assert proc_mod.cleanup(proc, deadline=time.monotonic() + 0.5) is False
    monkeypatch.setattr(threading.Thread, "start", real_start)
    monkeypatch.setattr(proc_mod.threading, "Event", orig_event)

    shared_ev = captured[0]
    assert proc_mod.has_deferred_cleanup(proc) is True

    def _waiter():
        assert shared_ev.wait(timeout=2.0)
        waiter_done.set()

    wt = threading.Thread(target=_waiter, daemon=True)
    wt.start()
    time.sleep(0.03)
    assert not waiter_done.is_set()
    proc_mod.cleanup(proc, deadline=None)
    assert disp_ran.is_set()
    assert waiter_done.wait(timeout=1.0)
    wt.join(timeout=1.0)


def test_r7_p2_4_post_spawn_failure_retains_deferred_display_cleanup(monkeypatch):
    """R7-P2-4: Post-spawn monitor Thread.start failure retains deferred display teardown."""
    import src.services.browser.display as display_mod
    import src.services.browser.launcher as launcher_mod
    from src.services.browser import process as proc_mod

    disp_calls: list[int] = []
    monkeypatch.setattr(
        display_mod, "stop_for_runner", lambda pid, grace=2.0: disp_calls.append(pid) or True
    )
    bl = BrowserLauncher()
    proc = MagicMock(pid=78001)
    proc.poll.return_value = None
    proc.stdin = None
    proc.stdout = None
    proc.terminate.side_effect = lambda: setattr(proc.poll, "return_value", 0)
    proc.wait.return_value = 0
    monkeypatch.setattr(launcher_mod, "spawn_browser", lambda *_a, **_kw: proc)

    real_start = threading.Thread.start

    def _fail_start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", _fail_start)
    bl.start_thread(Profile(name="post-disp", os_type="macos", engine="chrome"), lambda _m: None)
    assert proc_mod.has_deferred_cleanup(proc) is True
    assert disp_calls == []
    assert bl.shutdown_all(timeout=0.03) is False
    assert "post-disp" in bl.pending_tunnel_profiles()
    monkeypatch.setattr(threading.Thread, "start", real_start)

    deadline = time.monotonic() + 1.0
    while (disp_calls != [78001] or bl.pending_tunnel_profiles()) and time.monotonic() < deadline:
        bl.reap_terminating_sessions()
        time.sleep(0.02)
    assert disp_calls == [78001]
    assert bl.pending_tunnel_profiles() == set()


def test_r8_p2_1_shutdown_tracks_unregistered_and_already_exited_display_cleanup(monkeypatch):
    """R8-P2-1: Unregistered cleanup and already-exited terminate still run/track display teardown."""
    import src.services.browser.display as display_mod
    import src.services.browser.launcher as launcher_mod
    from src.services.browser import process as proc_mod

    disp_entered = threading.Event()
    disp_release = threading.Event()
    disp_calls: list[int] = []

    def _blocked_stop(pid, grace=2.0):
        disp_calls.append(pid)
        disp_entered.set()
        disp_release.wait(timeout=2.0)
        return True

    monkeypatch.setattr(display_mod, "stop_for_runner", _blocked_stop)
    # Part A: Already-exited process passed to terminate() must still run cleanup.
    exited_proc = MagicMock(pid=81001)
    exited_proc.poll.return_value = 0
    exited_proc.stdin = None
    t_term = threading.Thread(target=proc_mod.terminate, args=(exited_proc, "already-gone", 0.05))
    t_term.start()
    assert disp_entered.wait(timeout=1.0)
    assert proc_mod.is_display_cleaned(exited_proc) is False
    assert proc_mod.pending_cleanup_event(exited_proc) is not None
    disp_release.set()
    t_term.join(timeout=1.0)
    assert disp_calls == [81001]
    assert proc_mod.is_display_cleaned(exited_proc) is True

    # Part B: Exited active session with no registered cleanup event must NOT report shutdown clean.
    disp_entered.clear()
    disp_release.clear()
    disp_calls.clear()
    bl = BrowserLauncher()
    proc = MagicMock(pid=81002)
    proc.poll.return_value = 0
    proc.stdin = None
    proc.stdout = None
    bl._active_sessions["unreg-disp"] = proc
    bl._session_tokens["unreg-disp"] = (proc, 1)
    # Status polling pops active session into _terminating_sessions because cleanup has not completed.
    assert bl.active_session_id("unreg-disp") is None
    assert "unreg-disp" in bl.pending_tunnel_profiles()
    assert disp_entered.wait(timeout=1.0)
    assert bl.shutdown_all(timeout=0.05) is False
    disp_release.set()
    deadline = time.monotonic() + 1.0
    while (
        not proc_mod.is_display_cleaned(proc) or bl.pending_tunnel_profiles()
    ) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert proc_mod.is_display_cleaned(proc) is True
    assert bl.shutdown_all(timeout=0.5) is True
    assert disp_calls == [81002]
    # Also sanity-check no leftover monkeypatch requirement on launcher_mod.
    assert launcher_mod.is_display_cleaned(proc) is True


@pytest.mark.parametrize("use_proc_reaper", [False, True])
def test_r8_p2_2_synchronous_reapers_retain_ownership_during_blocked_cleanup(
    monkeypatch, use_proc_reaper
):
    """R8-P2-2: _reap_terminating_sessions and _reap_terminating_proc retain ownership while cleaning."""
    import src.services.browser.display as display_mod
    from src.services.browser import process as proc_mod
    from src.services.browser.launcher import _TerminatingSession

    disp_entered = threading.Event()
    disp_release = threading.Event()
    pid = 82001 if not use_proc_reaper else 82002

    def _blocked_stop(_pid, grace=2.0):
        disp_entered.set()
        disp_release.wait(timeout=2.0)
        return True

    monkeypatch.setattr(display_mod, "stop_for_runner", _blocked_stop)
    bl = BrowserLauncher()
    proc = MagicMock(pid=pid)
    proc.poll.return_value = 0
    proc.stdin = None
    done_ev = threading.Event()
    done_ev.set()
    bl._terminating_sessions[1] = _TerminatingSession(
        profile_name="reap-own",
        proc=proc,
        done=done_ev,
        has_tunnel=False,
        session_id=1,
    )
    reaper = (
        (lambda: bl._reap_terminating_proc(proc))
        if use_proc_reaper
        else bl._reap_terminating_sessions
    )
    t_reap = threading.Thread(target=reaper, daemon=True)
    t_reap.start()
    assert disp_entered.wait(timeout=1.0)
    # While blocked inside display cleanup, ownership must remain visible and shutdown incomplete.
    assert "reap-own" in bl.pending_tunnel_profiles()
    assert bl.shutdown_all(timeout=0.05) is False
    assert proc_mod.is_display_cleaned(proc) is False
    disp_release.set()
    t_reap.join(timeout=1.0)
    assert proc_mod.is_display_cleaned(proc) is True
    assert bl.pending_tunnel_profiles() == set()
    assert bl.shutdown_all(timeout=0.5) is True


def test_r8_p2_3_shutdown_fallback_settles_pending_launch_and_preserves_ready(monkeypatch):
    """R8-P2-3: Thread-start fallback settles pending _LaunchResult without clobbering ready results."""
    import src.services.browser.launcher as launcher_mod
    from src.services.browser import process as proc_mod

    bl = BrowserLauncher()
    pending_proc = MagicMock(pid=83001)
    pending_proc.poll.return_value = 0
    pending_proc.stdin = None
    ready_proc = MagicMock(pid=83002)
    ready_proc.poll.return_value = 0
    ready_proc.stdin = None

    pending_res = launcher_mod._LaunchResult(session_id=1)
    ready_res = launcher_mod._LaunchResult(session_id=2)
    ready_res.settle(True)

    pending_notifier = threading.Event()
    ready_notifier = threading.Event()

    bl._active_sessions["pending-fb"] = pending_proc
    bl._session_tokens["pending-fb"] = (pending_proc, 1)
    bl._stop_notifiers["pending-fb"] = pending_notifier
    bl._launch_results["pending-fb"] = pending_res

    bl._active_sessions["ready-fb"] = ready_proc
    bl._session_tokens["ready-fb"] = (ready_proc, 2)
    bl._stop_notifiers["ready-fb"] = ready_notifier
    bl._launch_results["ready-fb"] = ready_res

    monkeypatch.setattr(proc_mod.display, "stop_for_runner", lambda _pid, grace=2.0: True)

    def _fail_start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", _fail_start)
    bl.shutdown_all(timeout=0.05)

    assert pending_notifier.is_set() is True
    assert ready_notifier.is_set() is True
    assert bl.wait_for_launch("pending-fb", timeout=0.1, expected_session_id=1) == (
        False,
        launcher_mod._STOPPED_BEFORE_READY,
    )
    assert bl.wait_for_launch("ready-fb", timeout=0.1, expected_session_id=2) == (True, None)


def test_r8_p2_5_proxy_ipc_shared_frame_limit_ascii_and_unicode(monkeypatch):
    """R8-P2-5: Sender, validator, and reader enforce one shared UTF-8 JSON IPC frame limit."""
    import io
    import os
    import types

    from src.services.browser import process as proc_mod
    from src.utils.proxy_parser import PROXY_IPC_MAX_BYTES, encode_proxy_ipc_payload
    from src.utils.validation import validate_proxy_format

    prefix = "http://"
    suffix = ":pass@127.0.0.1:8080"
    overhead = len(encode_proxy_ipc_payload(f"{prefix}{suffix}"))
    # Exact boundary (ASCII)
    exact_ascii = f"{prefix}{'u' * (PROXY_IPC_MAX_BYTES - overhead)}{suffix}"
    assert len(encode_proxy_ipc_payload(exact_ascii)) == PROXY_IPC_MAX_BYTES
    assert validate_proxy_format(exact_ascii)[0] is True

    # +1 byte over boundary (ASCII) must fail validation and never spawn a child process.
    over_ascii = f"{prefix}{'u' * (PROXY_IPC_MAX_BYTES - overhead + 1)}{suffix}"
    ok, msg = validate_proxy_format(over_ascii)
    assert ok is False and "IPC" in msg
    spawned = []
    monkeypatch.setattr(proc_mod.subprocess, "Popen", lambda *a, **kw: spawned.append(a))
    with pytest.raises(ValueError, match="IPC"):
        proc_mod.spawn_browser(Profile(name="over-ipc", proxy=over_ascii))
    assert spawned == []

    # Shorter Unicode string whose UTF-8 JSON exceeds PROXY_IPC_MAX_BYTES must also fail validation.
    unicode_proxy = f"{prefix}{'é' * ((PROXY_IPC_MAX_BYTES - overhead) // 2 + 1)}{suffix}"
    assert len(unicode_proxy) < PROXY_IPC_MAX_BYTES
    ok_uni, msg_uni = validate_proxy_format(unicode_proxy)
    assert ok_uni is False and "IPC" in msg_uni

    # Reader accepts exact-boundary UTF-8 payload terminated with '\n', rejects missing '\n' and +1 byte.
    monkeypatch.setattr(proc_mod.sys, "platform", "linux")

    def _run_reader(raw: bytes) -> str:
        # A synchronous pipe write can block before the reader starts on small pipes.
        stream = io.BytesIO(raw)
        monkeypatch.setattr(proc_mod.sys, "stdin", types.SimpleNamespace(fileno=lambda: 0))
        monkeypatch.setenv(proc_mod._PROXY_STDIN_ENV, "1")
        with monkeypatch.context() as reader:
            reader.setattr(os, "read", lambda _fd, size: stream.read(size))
            return proc_mod.read_runner_proxy_arg(proc_mod._PROXY_IPC_SENTINEL)

    valid_frame = encode_proxy_ipc_payload(exact_ascii) + b"\n"
    assert PROXY_IPC_MAX_BYTES == 4095
    assert len(valid_frame) <= 4096
    assert _run_reader(valid_frame) == exact_ascii
    with pytest.raises(ValueError, match="Invalid proxy credentials IPC payload"):
        _run_reader(valid_frame[:-1])
    with pytest.raises(ValueError, match="Invalid proxy credentials IPC payload"):
        _run_reader(b'{"proxy":"' + b"x" * PROXY_IPC_MAX_BYTES + b'"}\n')

    # spawn_browser writes exact UTF-8 bytes via stdin.buffer when available.
    buf = io.BytesIO()
    fake_stdin = types.SimpleNamespace(buffer=buf, write=lambda _s: None, flush=lambda: None)
    fake_proc = types.SimpleNamespace(stdin=fake_stdin)
    monkeypatch.setattr(proc_mod.subprocess, "Popen", lambda *a, **kw: fake_proc)
    uni_ok_proxy = "http://người:mật@127.0.0.1:8080"
    assert validate_proxy_format(uni_ok_proxy)[0] is True
    proc_mod.spawn_browser(Profile(name="uni-ipc", proxy=uni_ok_proxy))
    assert buf.getvalue() == encode_proxy_ipc_payload(uni_ok_proxy) + b"\n"


@pytest.mark.parametrize("poll_exit", [False, True])
def test_r9_exit_tracks_release_and_finalizer_until_done(monkeypatch, poll_exit):
    from src.services.browser import launcher, process

    tm = MagicMock()
    tm.acquire_for_profile.return_value = "http://127.0.0.1:45678"
    bl = BrowserLauncher(tunnel_manager=tm)
    proc = MagicMock(pid=90001, stdin=None, stdout=io.StringIO("BROWSER_STARTED\n"))
    proc.poll.return_value = None
    notify = []
    ready = threading.Event()
    releasing, released = threading.Event(), threading.Event()
    finalizing, finalized = threading.Event(), threading.Event()
    monkeypatch.setattr(launcher, "spawn_browser", lambda *_a: proc)
    monkeypatch.setattr(launcher, "wait_for_exit", lambda _p, _n, cb: notify.append(cb))
    monkeypatch.setattr(process.display, "stop_for_runner", lambda _pid: True)

    def release(*_args, **_kwargs):
        releasing.set()
        released.wait(5)

    def finalize(_ts):
        finalizing.set()
        finalized.wait(5)

    tm.release_for_profile.side_effect = release
    assert bl.start_thread(
        Profile(name="exit", tunnel_id="warp"),
        lambda _msg: None,
        on_ready=ready.set,
        on_session_stop=finalize,
    )
    assert ready.wait(2) and _wait_until(lambda: bool(notify))
    proc.poll.return_value = 0
    process.cleanup(proc)
    worker = threading.Thread(
        target=(lambda: bl.active_session_id("exit")) if poll_exit else notify[0]
    )
    worker.start()
    try:
        assert releasing.wait(2)
        assert not bl.shutdown_all(timeout=0.03)
        assert bl.pending_tunnel_profiles() == {"exit"}
        released.set()
        assert finalizing.wait(2)
        assert not bl.shutdown_all(timeout=0.03)
        assert bl.pending_tunnel_profiles() == {"exit"}
    finally:
        released.set()
        finalized.set()
        worker.join(2)
    if poll_exit:
        notify[0]()
    tm.release_for_profile.assert_called_once()
    assert bl.shutdown_all(timeout=0.2)


def test_r9_fallback_cancel_during_ready_suppresses_success(monkeypatch):
    from src.services.browser import launcher

    bl = BrowserLauncher()
    proc = MagicMock(pid=90002, stdin=None, stdout=io.StringIO("BROWSER_STARTED\n"))
    proc.poll.return_value = None
    proc.terminate.side_effect = lambda: setattr(proc.poll, "return_value", 0)
    entered, release = threading.Event(), threading.Event()
    ready, stopped = MagicMock(), MagicMock()
    monkeypatch.setattr(launcher, "spawn_browser", lambda *_a: proc)
    monkeypatch.setattr(launcher, "wait_for_exit", lambda *_a: None)

    def publish(*_args):
        entered.set()
        release.wait(5)

    assert bl.start_thread(
        Profile(name="cancel"),
        lambda _msg: None,
        on_ready=ready,
        on_session_ready=publish,
        on_session_stop=stopped,
    )
    try:
        assert entered.wait(2)
        with monkeypatch.context() as fallback:
            fallback.setattr(threading.Thread, "start", MagicMock(side_effect=RuntimeError))
            assert not bl.shutdown_all(timeout=0.05)
        assert bl.wait_for_launch("cancel", 0) == (False, launcher._STOPPED_BEFORE_READY)
    finally:
        release.set()
    assert _wait_until(lambda: proc.stdout.closed)
    bl.reap_terminating_sessions()
    ready.assert_not_called()
    stopped.assert_not_called()
    assert bl.shutdown_all(timeout=0.2)


def test_r9_polled_exit_rejects_buffered_ready_before_watcher(monkeypatch):
    from src.services.browser import launcher

    bl = BrowserLauncher()
    proc = MagicMock(pid=90003, stdin=None, stdout=io.StringIO("HOLD\nBROWSER_STARTED\n"))
    proc.poll.return_value = None
    entered, release = threading.Event(), threading.Event()
    ready = MagicMock()
    monkeypatch.setattr(launcher, "spawn_browser", lambda *_a: proc)
    monkeypatch.setattr(launcher, "wait_for_exit", lambda *_a: None)

    def log(msg):
        if "HOLD" in msg:
            entered.set()
            release.wait(5)

    assert bl.start_thread(Profile(name="polled"), log, on_ready=ready)
    try:
        assert entered.wait(2)
        proc.poll.return_value = 0
        assert bl.active_session_id("polled") is None
    finally:
        release.set()
    assert _wait_until(lambda: proc.stdout.closed)
    assert bl.wait_for_launch("polled", 0) == (False, "Browser exited before it was ready")
    ready.assert_not_called()
    assert bl.shutdown_all(timeout=1)


@pytest.mark.parametrize("shutdown", [False, True])
@pytest.mark.parametrize("message", ["BROWSER_STARTED", "LAUNCH_CANCELLED", "LAUNCH_FAILED: late"])
def test_buffered_launch_message_cannot_preempt_claimed_stop(monkeypatch, shutdown, message):
    from src.services.browser import launcher, process

    bl = BrowserLauncher()
    proc = MagicMock(pid=90004, stdin=None, stdout=io.StringIO(f"HOLD\n{message}\n"))
    proc.poll.return_value = None
    proc.wait.return_value = 0
    proc.terminate.side_effect = lambda: setattr(proc.poll, "return_value", 0)
    held, deliver = threading.Event(), threading.Event()
    cancelling, resume = threading.Event(), threading.Event()
    ready = MagicMock()
    monkeypatch.setattr(launcher, "spawn_browser", lambda *_a: proc)
    monkeypatch.setattr(launcher, "wait_for_exit", lambda *_a: None)
    monkeypatch.setattr(process.display, "stop_for_runner", lambda _pid: True)

    def log(msg):
        if "HOLD" in msg:
            held.set()
            deliver.wait(5)

    def pause_cancel():
        cancelling.set()
        resume.wait(5)
        cancel()

    worker = threading.Thread(target=bl.shutdown_all if shutdown else lambda: bl.stop_profile("p"))
    try:
        assert bl.start_thread(Profile(name="p"), log, on_ready=ready)
        assert held.wait(2)
        cancel = bl._stop_cancellers["p"]
        bl._stop_cancellers["p"] = pause_cancel
        worker.start()
        assert cancelling.wait(2)
        deliver.set()
        assert _wait_until(lambda: proc.stdout.closed, timeout=2)
        assert proc.poll() is None
        assert bl.wait_for_launch("p", 0) == (False, "timeout")
    finally:
        deliver.set()
        resume.set()
        if worker.ident is not None:
            worker.join(3)
    assert not worker.is_alive()
    assert bl.wait_for_launch("p", 0) == (False, launcher._STOPPED_BEFORE_READY)
    ready.assert_not_called()
    assert not bl.pending_tunnel_profiles()


def test_watcher_first_keeps_buffered_store_busy_diagnostic(monkeypatch):
    from src.services.browser import launcher, process

    bl = BrowserLauncher()
    output = f"HOLD\nLAUNCH_FAILED: {launcher.LAUNCH_STORE_BUSY_CODE}\n"
    proc = MagicMock(pid=90005, stdin=None, stdout=io.StringIO(output))
    proc.poll.return_value = None
    held, deliver, stopped = threading.Event(), threading.Event(), threading.Event()
    messages = []

    def log(msg):
        messages.append(msg)
        if "HOLD" in msg:
            held.set()
            deliver.wait(5)

    def exit_after_hold():
        held.wait(5)
        proc.poll.return_value = 1
        return 1

    proc.wait.side_effect = exit_after_hold
    monkeypatch.setattr(launcher, "spawn_browser", lambda *_a: proc)
    monkeypatch.setattr(process.display, "stop_for_runner", lambda _pid: True)
    try:
        assert bl.start_thread(Profile(name="p"), log, on_stop=stopped.set)
        assert held.wait(2) and stopped.wait(2)
        result = bl.wait_for_launch("p", 0)
        assert result == (False, "Browser exited before it was ready")
    finally:
        deliver.set()
    assert _wait_until(lambda: proc.stdout.closed, timeout=2)
    assert messages.count(launcher.ProfileStoreBusyMessage("[p] LAUNCH_FAILED: ")) == 1
    assert bl.wait_for_launch("p", 0) == result
    proc.terminate.assert_not_called()
    assert not bl.pending_tunnel_profiles()


def test_r10_concurrent_stop_cannot_claim_inflight_termination(monkeypatch):
    from src.services.browser import launcher, process

    tm = MagicMock()
    tm.acquire_for_profile.return_value = "http://127.0.0.1:45678"
    bl = BrowserLauncher(tunnel_manager=tm)
    proc = MagicMock(pid=91001, stdin=None, stdout=None)
    proc.poll.return_value = None
    entered, allow_exit = threading.Event(), threading.Event()
    releasing, released = threading.Event(), threading.Event()

    def terminate(*_args, **_kwargs):
        if not entered.is_set():
            entered.set()
            allow_exit.wait(5)
        proc.poll.return_value = 0
        process.cleanup(proc)

    def release(*_args, **_kwargs):
        releasing.set()
        released.wait(5)

    tm.release_for_profile.side_effect = release
    monkeypatch.setattr(launcher, "spawn_browser", lambda *_a: proc)
    monkeypatch.setattr(launcher, "wait_for_exit", lambda *_a: None)
    monkeypatch.setattr(launcher, "terminate", terminate)
    monkeypatch.setattr(process.display, "stop_for_runner", lambda _pid: True)
    assert bl.start_thread(Profile(name="overlap", tunnel_id="warp"), lambda _m: None)
    sid = bl.active_session_id("overlap")
    assert sid is not None
    results = []
    first = threading.Thread(target=lambda: results.append(bl.stop_profile("overlap")))
    second = threading.Thread(
        target=lambda: results.append(bl.stop_profile("overlap", expected_session_id=sid))
    )
    first.start()
    try:
        assert entered.wait(2)
        second.start()
        second.join(1)
        assert results == [False]
        allow_exit.set()
        assert releasing.wait(2)
        assert bl.pending_tunnel_profiles() == {"overlap"}
        assert not bl.shutdown_all(timeout=0.03)
    finally:
        allow_exit.set()
        released.set()
        first.join(2)
        if second.ident is not None:
            second.join(2)
    assert results == [False, True]
    tm.release_for_profile.assert_called_once()
    assert bl.shutdown_all(timeout=0.2)


@pytest.mark.parametrize("via_notify", [False, True])
def test_r12_dead_tunnel_exit_preserves_shutdown_ownership_and_allows_replacement(
    monkeypatch, via_notify
):
    from src.services.browser import launcher, process

    tm = MagicMock()
    tm.acquire_for_profile.return_value = "http://127.0.0.1:45678"
    bl = BrowserLauncher(tunnel_manager=tm)
    proc = MagicMock(pid=92001, stdin=None, stdout=io.StringIO("BROWSER_STARTED\n"))
    proc.poll.return_value = None
    notify = []
    ready = threading.Event()
    releasing, released = threading.Event(), threading.Event()
    monkeypatch.setattr(launcher, "spawn_browser", lambda *_a: proc)
    monkeypatch.setattr(launcher, "wait_for_exit", lambda _p, _n, cb: notify.append(cb))
    monkeypatch.setattr(process.display, "stop_for_runner", lambda _pid: True)

    def release(*_args, **_kwargs):
        releasing.set()
        released.wait(5)

    tm.release_for_profile.side_effect = release
    assert bl.start_thread(
        Profile(name="p-wg", tunnel_id="wg-1"),
        lambda _m: None,
        on_ready=ready.set,
    )
    assert ready.wait(2) and _wait_until(lambda: bool(notify))
    proc.poll.return_value = 0
    process.cleanup(proc)
    worker = threading.Thread(
        target=notify[0] if via_notify else (lambda: bl.active_session_id("p-wg"))
    )
    worker.start()
    try:
        assert releasing.wait(2)
        assert bl.pending_tunnel_profiles() == {"p-wg"}
        with bl.exclusive("p-wg"):
            pass
        assert bl.shutdown_all(timeout=0.03) is False
    finally:
        released.set()
        worker.join(2)
    assert bl.pending_tunnel_profiles() == set()
    assert bl.shutdown_all(timeout=0.5) is True


def test_r12_control_endpoint_returns_409_while_stopping(monkeypatch):
    from src.services.browser import launcher, process
    from src.services.browser.launcher import BrowserControlError

    bl = BrowserLauncher()
    proc = MagicMock(pid=92011, stdin=None, stdout=None)
    proc.poll.return_value = None
    entered, allow_exit = threading.Event(), threading.Event()

    def terminate(*_args, **_kwargs):
        entered.set()
        allow_exit.wait(5)
        proc.poll.return_value = 0
        process.cleanup(proc)

    monkeypatch.setattr(launcher, "spawn_browser", lambda *_a: proc)
    monkeypatch.setattr(launcher, "wait_for_exit", lambda *_a: None)
    monkeypatch.setattr(launcher, "terminate", terminate)
    monkeypatch.setattr(process.display, "stop_for_runner", lambda _pid: True)
    assert bl.start_thread(Profile(name="p-stop"), lambda _m: None)
    stopper = threading.Thread(target=lambda: bl.stop_profile("p-stop"))
    stopper.start()
    try:
        assert entered.wait(2)
        with pytest.raises(BrowserControlError) as exc_info:
            bl.control_endpoint("p-stop")
        assert exc_info.value.status == 409
    finally:
        allow_exit.set()
        stopper.join(2)
    assert bl.shutdown_all(timeout=0.5) is True


def test_r12_monitor_browser_closed_does_not_preempt_active_stop(monkeypatch):
    import queue

    from src.services.browser import launcher, process

    class _QueueStdout:
        def __init__(self) -> None:
            self.q: queue.Queue[str] = queue.Queue()
            self.closed = False

        def readline(self) -> str:
            return self.q.get()

        def close(self) -> None:
            self.closed = True

    bl = BrowserLauncher()
    stdout = _QueueStdout()
    proc = MagicMock(pid=92021, stdin=None, stdout=stdout)
    proc.poll.return_value = None
    term_calls: list[int | float] = []
    entered, allow_exit = threading.Event(), threading.Event()
    stopped = threading.Event()

    def terminate(_p, _n, timeout=8, *_args, **_kwargs):
        term_calls.append(timeout)
        entered.set()
        allow_exit.wait(5)
        proc.poll.return_value = 0
        process.cleanup(proc)

    monkeypatch.setattr(launcher, "terminate", terminate)
    monkeypatch.setattr(process.display, "stop_for_runner", lambda _pid: True)
    bl._active_sessions["p-race"] = proc
    bl._session_tokens["p-race"] = (proc, 1)
    monitor = threading.Thread(
        target=bl._monitor_process,
        args=(
            proc,
            "p-race",
            lambda _m: None,
            None,
            stopped.set,
            launcher._LaunchResult(session_id=1),
        ),
        daemon=True,
    )
    monitor.start()
    stopper = threading.Thread(target=lambda: bl.stop_profile("p-race", timeout=8))
    stopper.start()
    try:
        assert entered.wait(2)
        stdout.q.put("BROWSER_CLOSED\n")
        stdout.q.put("")
        monitor.join(2)
        assert not monitor.is_alive()
        assert len(term_calls) == 1
        assert term_calls[0] == 8
        with bl._lock:
            assert len(bl._terminating_sessions) == 1
    finally:
        allow_exit.set()
        stopper.join(2)
    assert term_calls == [8]
    assert bl.shutdown_all(timeout=0.5) is True


@pytest.mark.parametrize("late_exit", [False, True])
def test_r12_watcher_publishes_stop_only_after_monitor_cleanup(monkeypatch, late_exit):
    from src.services.browser import launcher, process

    tm = MagicMock()
    tm.acquire_for_profile.return_value = "http://127.0.0.1:45678"
    bl = BrowserLauncher(tunnel_manager=tm)
    proc = MagicMock(pid=92031, stdin=None, stdout=io.StringIO("BROWSER_STARTED\nBROWSER_CLOSED\n"))
    proc.poll.return_value = None
    releasing, unblock = threading.Event(), threading.Event()
    watching, stopped = threading.Event(), threading.Event()
    events = []

    def release(*_a, **_kw):
        releasing.set()
        unblock.wait(5)
        events.append("released")

    def watch(_proc, _name, notify):
        if late_exit:
            # The monitor gave up while the child was still running.
            assert _wait_until(lambda: bl.has_live_terminating("closing"))
            with bl._lock:
                entry = next(iter(bl._terminating_sessions.values()))
            assert entry.done.wait(3)
            proc.poll.return_value = 0
            process.cleanup(proc)
        else:
            assert releasing.wait(3)
        watching.set()
        notify()

    def on_stop():
        try:
            with bl.exclusive("closing"):
                events.append("stopped")
        except launcher.ProfileBusyError:
            events.append("busy")
        stopped.set()

    tm.release_for_profile.side_effect = release
    proc.terminate.side_effect = lambda: setattr(proc.poll, "return_value", 0)
    proc.wait.return_value = 0
    monkeypatch.setattr(launcher, "spawn_browser", lambda *_a: proc)
    monkeypatch.setattr(launcher, "wait_for_exit", watch)
    monkeypatch.setattr(process.display, "stop_for_runner", lambda _pid: True)
    if late_exit:
        monkeypatch.setattr(launcher, "terminate", lambda *_a, **_kw: None)
        reap = bl._reap_terminating_proc
        worker = threading.Thread(target=bl.reap_terminating_sessions)

        def race_reaper(*args, **kwargs):
            # Force another poller to claim cleanup just before the watcher tries.
            worker.start()
            assert releasing.wait(3)
            reap(*args, **kwargs)

        monkeypatch.setattr(bl, "_reap_terminating_proc", race_reaper)
    assert bl.start_thread(
        Profile(name="closing", tunnel_id="warp"),
        lambda _m: None,
        on_session_stop=lambda _ts: events.append("finalized"),
        on_stop=on_stop,
    )
    try:
        assert watching.wait(3) and releasing.wait(3)
        assert not stopped.wait(0.1)
    finally:
        unblock.set()
        if late_exit and worker.ident is not None:
            worker.join(2)
    assert stopped.wait(2)
    assert bl.shutdown_all(timeout=1)
    assert events == ["released", "finalized", "stopped"]
    tm.release_for_profile.assert_called_once()


@pytest.mark.parametrize("failed_target", ["_monitor_process", "_watch_exit"])
def test_r12_start_failure_does_not_reclaim_concurrent_stop(monkeypatch, failed_target):
    from src.services.browser import launcher, process

    tm = MagicMock()
    tm.acquire_for_profile.return_value = "http://127.0.0.1:45678"
    bl = BrowserLauncher(tunnel_manager=tm)
    proc = MagicMock(pid=92041, stdin=None, stdout=None)
    proc.poll.return_value = None
    stopping, unblock = threading.Event(), threading.Event()
    stopper = threading.Thread(target=bl.stop_profile, args=("rollback",))
    start = threading.Thread.start

    def fail_start(thread):
        if getattr(thread._target, "__name__", None) == failed_target:
            start(stopper)
            if not stopping.wait(3):
                raise AssertionError("stop did not claim the process")
            raise RuntimeError("can't start new thread")
        return start(thread)

    def terminate(*_a, **_kw):
        if threading.current_thread() is stopper:
            stopping.set()
            unblock.wait(5)
        proc.poll.return_value = 0

    terminate_mock = MagicMock(side_effect=terminate)
    monkeypatch.setattr(launcher, "spawn_browser", lambda *_a: proc)
    monkeypatch.setattr(launcher, "terminate", terminate_mock)
    monkeypatch.setattr(process.display, "stop_for_runner", lambda _pid: True)
    monkeypatch.setattr(threading.Thread, "start", fail_start)
    try:
        assert bl.start_thread(Profile(name="rollback", tunnel_id="warp"), lambda _m: None)
        assert stopping.is_set()
        terminate_mock.assert_called_once()
        tm.release_for_profile.assert_not_called()
        assert bl.pending_tunnel_profiles() == {"rollback"}
    finally:
        unblock.set()
        if stopper.ident is not None:
            stopper.join(2)
    assert not stopper.is_alive()
    terminate_mock.assert_called_once()
    tm.release_for_profile.assert_called_once()
    assert bl.shutdown_all(timeout=1)


def test_r12_polled_start_failure_still_notifies_once(monkeypatch):
    from src.services.browser import launcher, process

    bl = BrowserLauncher()
    proc = MagicMock(pid=92051, stdin=None, stdout=None)
    proc.poll.return_value = None
    stopped = MagicMock()

    def fail_after_poll(_thread):
        proc.poll.return_value = 1
        bl.active_session_id("polled")
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(launcher, "spawn_browser", lambda *_a: proc)
    monkeypatch.setattr(process.display, "stop_for_runner", lambda _pid: True)
    monkeypatch.setattr(threading.Thread, "start", fail_after_poll)
    assert bl.start_thread(Profile(name="polled"), lambda _m: None, on_stop=stopped)
    stopped.assert_called_once()
    assert bl.wait_for_launch("polled", 0) == (False, "can't start new thread")
    assert bl.shutdown_all(timeout=1)


@pytest.mark.parametrize("mode", ["stop_releasing", "stop_before_cancel", "shutdown_fallback"])
def test_r12_start_failure_after_fast_stop_does_not_block_log_error_or_notify(monkeypatch, mode):
    from src.services.browser import launcher, process

    tm = MagicMock()
    tm.acquire_for_profile.return_value = "http://127.0.0.1:45678"
    bl = BrowserLauncher(tunnel_manager=tm)
    proc = MagicMock(pid=92061, stdin=None, stdout=None)
    proc.poll.return_value = None
    proc.terminate.side_effect = lambda: setattr(proc.poll, "return_value", 0)
    proc.kill.side_effect = lambda: setattr(proc.poll, "return_value", -9)
    rel_entered, rel_unblock = threading.Event(), threading.Event()
    cancel_entered, cancel_unblock = threading.Event(), threading.Event()
    rel_calls: list[str] = []
    logs: list[str] = []
    stops: list[str] = []
    shutdown_results = []
    notified_before_fallback = []
    real_start = threading.Thread.start
    stopper: threading.Thread | None = None

    def slow_release(*_a, **_kw):
        rel_entered.set()
        rel_unblock.wait(timeout=5.0)
        rel_calls.append("released")

    def fast_terminate(p, *_a, **_kw):
        p.poll.return_value = 0

    def fail_start(thread):
        nonlocal stopper
        if getattr(thread._target, "__name__", None) == "_monitor_process":
            if mode == "stop_releasing":
                stopper = threading.Thread(target=bl.stop_profile, args=("fast-stop",))
                real_start(stopper)
                if not rel_entered.wait(timeout=3.0):
                    raise AssertionError("stop did not reach release_for_profile")
            elif mode == "stop_before_cancel":
                # Pause stop_profile right after popping _active_sessions, before canceller().
                orig_canceller = bl._stop_cancellers["fast-stop"]

                def paused_canceller():
                    proc.poll.return_value = 0
                    cancel_entered.set()
                    cancel_unblock.wait(timeout=5.0)
                    orig_canceller()

                bl._stop_cancellers["fast-stop"] = paused_canceller
                stopper = threading.Thread(target=bl.stop_profile, args=("fast-stop",))
                real_start(stopper)
                if not cancel_entered.wait(timeout=3.0):
                    raise AssertionError("stop did not pause before canceller")
            else:
                notifier = bl._stop_notifiers["fast-stop"]

                def fail_worker(_thread):
                    notified_before_fallback.append(notifier.is_set())
                    raise RuntimeError("can't start new thread")

                monkeypatch.setattr(threading.Thread, "start", fail_worker)
                shutdown_results.append(bl.shutdown_all(timeout=0.03))
            raise RuntimeError("can't start new thread")
        return real_start(thread)

    tm.release_for_profile.side_effect = slow_release
    monkeypatch.setattr(launcher, "spawn_browser", lambda *_a: proc)
    monkeypatch.setattr(launcher, "terminate", fast_terminate)
    monkeypatch.setattr(process.display, "stop_for_runner", lambda _pid: True)
    monkeypatch.setattr(threading.Thread, "start", fail_start)
    try:
        t0 = time.monotonic()
        assert bl.start_thread(
            Profile(name="fast-stop", tunnel_id="warp"),
            logs.append,
            on_stop=lambda: stops.append("stop"),
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0, f"start_thread blocked after {mode}: {elapsed:.3f}s"
        assert rel_calls == []
        assert stops == []
        assert not any("Error starting" in line for line in logs), logs
        # Assertions in fail_start would be caught as launch failures.
        if mode == "shutdown_fallback":
            assert shutdown_results == [False]
            assert notified_before_fallback == [True]
        if mode == "stop_before_cancel":
            assert bl.wait_for_launch("fast-stop", 0) == (False, "timeout")
            cancel_unblock.set()
            assert rel_entered.wait(timeout=3.0)
            assert bl.wait_for_launch("fast-stop", 1.0) == (
                False,
                "Browser was stopped before it was ready",
            )
        else:
            assert bl.wait_for_launch("fast-stop", 0) == (
                False,
                "Browser was stopped before it was ready",
            )
    finally:
        monkeypatch.setattr(threading.Thread, "start", real_start)
        cancel_unblock.set()
        rel_unblock.set()
        if stopper is not None and stopper.ident is not None:
            stopper.join(timeout=3.0)
            assert not stopper.is_alive()

    deadline = time.monotonic() + 2.0
    while (not rel_calls or bl.pending_tunnel_profiles()) and time.monotonic() < deadline:
        bl.reap_terminating_sessions()
        time.sleep(0.01)
    assert rel_calls == ["released"]
    tm.release_for_profile.assert_called_once()
    assert bl.pending_tunnel_profiles() == set()
    assert bl.shutdown_all(timeout=1) is True
