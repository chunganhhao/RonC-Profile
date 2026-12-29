"""Unit and API tests for V1-Pro built-in VPN tunnels (usque + wireproxy)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import stat
import sys
import tarfile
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

    def _race_start(_tid, _owner):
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
    tm.acquire_for_profile.assert_called_once_with("vpn-prof", "wg_0123456789")
    tm.release_for_profile.assert_called_once_with("vpn-prof")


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
