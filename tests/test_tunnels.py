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
    fake_pm.patch_profile.return_value = True
    deleted = tm.delete_wireguard(tid, pm=fake_pm)
    assert deleted == {"deleted": tid, "unbound_profiles": ["stopped-prof"]}
    fake_pm.patch_profile.assert_called_once_with("stopped-prof", tunnel_id=None)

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

    # Deleting tunnel unbinds stopped profile
    r_del = client.delete(f"/api/v1/tunnels/wireguard/{tid}")
    assert r_del.status_code == 200
    assert r_del.json()["unbound_profiles"] == ["vpn-user"]
    assert client.get("/api/v1/profiles/vpn-user").json()["tunnel_id"] is None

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


def test_codex_r1_delete_wireguard_unbind_failure_rolls_back(tmp_path, monkeypatch):
    """#8: Failed unbind during delete preserves both tunnels.json and profile bindings."""
    import src.services.profile.manager as pm_mod
    from src.services.profile.manager import ProfileManager

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = ProfileManager()
    tm = TunnelManager(home=tmp_path / "tunnels")
    tid = tm.import_wireguard("DelWG", VALID_WG_CONF)["id"]
    pm.add_profile("a", "", "windows", engine="camoufox", tunnel_id=tid)
    pm.add_profile("b", "", "windows", engine="camoufox", tunnel_id=tid)

    real_patch = pm.patch_profile
    calls = {"n": 0}

    def _fail_second(name, **kw):
        calls["n"] += 1
        if calls["n"] == 2 and kw.get("tunnel_id") is None:
            return False
        return real_patch(name, **kw)

    monkeypatch.setattr(pm, "patch_profile", _fail_second)
    with pytest.raises(TunnelError, match="Failed to unbind"):
        tm.delete_wireguard(tid, pm=pm)
    assert tm.has_tunnel(tid) is True
    assert pm.profiles["a"].tunnel_id == tid
    assert pm.profiles["b"].tunnel_id == tid
    tm.shutdown_all()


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
