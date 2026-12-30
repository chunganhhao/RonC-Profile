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
    zip_data = _make_zip_bytes({usque_name: (b"#!/bin/sh\necho ok\n", stat.S_IFREG | 0o755)})
    zip_sha = hashlib.sha256(zip_data).hexdigest()

    from src.services.tunnels import binaries as bin_mod

    release_u = TUNNEL_BINARIES["usque"]
    plat_key = usque_status["platform"]
    orig_u = release_u.assets[plat_key]
    orig_map_u = dict(release_u.assets)
    release_u.assets[plat_key] = bin_mod.BinaryAsset(orig_u.url, zip_sha, orig_u.binary)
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
    tgz_data = _make_targz_bytes(
        [(f"wireproxy_dir/{wp_name}", b"#!/bin/sh\necho wp\n", 0o755, "file")]
    )
    tgz_sha = hashlib.sha256(tgz_data).hexdigest()
    release_w = TUNNEL_BINARIES["wireproxy"]
    orig_w = release_w.assets[wp_status["platform"]]
    orig_map_w = dict(release_w.assets)
    release_w.assets[wp_status["platform"]] = bin_mod.BinaryAsset(
        orig_w.url, tgz_sha, orig_w.binary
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
def test_tunnel_manager_lifecycle_with_stub_binaries(tmp_path):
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

    class _FakeProc:
        def __init__(self, args):
            self.args = args
            self.pid = 12345
            self.stdout = None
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

    def _fake_run(cmd, **_kw):
        cfg_path = Path(cmd[cmd.index("-c") + 1])
        cfg_path.write_text('{"enrolled": true}', encoding="utf-8")
        return MagicMock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(mgr_mod.subprocess, "run", _fake_run)
    monkeypatch.setattr(mgr_mod.subprocess, "Popen", lambda cmd, **_kw: _FakeProc(cmd))
    monkeypatch.setattr(mgr_mod, "_assign_win32_job", lambda _proc: None)

    rec = tm.import_wireguard("CrossOS-WG", VALID_WG_CONF)
    tid = rec["id"]
    url = tm.acquire_for_profile("alice", tid)
    assert url.startswith("http://") and "@127.0.0.1:" in url
    with pytest.raises(TunnelConflictError):
        tm.delete_wireguard(tid)
    tm.release_for_profile("alice")
    assert tm.active_proxy_for_profile("alice") is None
    assert list(tm.runtime_dir.glob("wp_*.conf")) == []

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
    assert tm.stop_warp(force=True)["running"] is False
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

    # (a) Missing job object
    proc_a = _make_fake_proc(handle=1234)
    monkeypatch.setattr(mgr_mod.subprocess, "Popen", lambda *_a, **_kw: proc_a)
    monkeypatch.setattr(mgr_mod, "_ensure_win32_job_object", lambda: None)
    with pytest.raises(TunnelError, match="Windows Job Object"):
        mgr_mod._spawn_supervised(["dummy.exe"], cwd=tmp_path, env={})
    proc_a.terminate.assert_called_once()
    proc_a.wait.assert_called_once()
    proc_a.stdin.close.assert_called_once()
    proc_a.stdout.close.assert_called_once()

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
