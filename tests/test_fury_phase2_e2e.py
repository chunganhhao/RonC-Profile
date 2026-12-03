"""Live macOS arm64 Phase-2 pre-production release gate tests for Fury 158 adapter.

All checks run strictly against disposable `tmp_path` profiles and local loopback
(`127.0.0.1` / `::1`) origins/proxies. Never modifies `profiles.json`, `proxies.json`,
installed production cores, or sends traffic to external sites.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.server
import json
import os
import platform
import re
import selectors
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

from chrome_engine import engine as engine_mod
from chrome_engine import fetch
from chrome_engine.engine import ChromeEngine
from chrome_engine.native_bundle import bundle_sha256
from chrome_engine.persona import Persona
from chrome_engine.release import (
    FURY_158_MACOS_BUNDLE_SHA256,
    FURY_158_VERSION,
    Asset,
    Release,
)
from src.core import config
from src.services.browser import cores
from src.services.browser.launcher import BrowserLauncher
from src.services.profile import manager

PINNED_ARCHIVE = Path("/tmp/fury-158-test/fury-core-0.7.5-macos-arm64.tar.xz")
PINNED_148_VERSION = "148.0.7778.215"
_SCRATCH_148_EXE = Path(
    "/tmp/fury-158-test/chromium-148/148.0.7778.215/Chromium.app/Contents/MacOS/Chromium"
)
PINNED_148_EXE = Path(
    "/Volumes/KINGSTON/RonC-Profile-Storage/chrome/148.0.7778.215/Chromium.app/Contents/MacOS/Chromium"
)


def _resolve_148_exe() -> Path | None:
    env_148 = os.environ.get("RONC_TEST_148_EXECUTABLE")
    for candidate in (Path(env_148) if env_148 else None, _SCRATCH_148_EXE, PINNED_148_EXE):
        if candidate is not None and candidate.is_file():
            return candidate
    return None


pytestmark = pytest.mark.skipif(
    sys.platform != "darwin"
    or platform.machine().lower() not in ("arm64", "aarch64")
    or not PINNED_ARCHIVE.is_file(),
    reason="Requires macOS arm64 and retained /tmp/fury-158-test/fury-core-0.7.5-macos-arm64.tar.xz",
)


class _StunResponders:
    """Minimal RFC 5389 UDP STUN Binding responders on 127.0.0.1 and ::1."""

    def __init__(self) -> None:
        self.v4_packets = 0
        self.v6_packets = 0
        self._stop = False
        self.sock4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock4.bind(("127.0.0.1", 0))
        self.sock4.settimeout(0.2)
        self.port4 = self.sock4.getsockname()[1]

        self.sock6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        self.sock6.bind(("::1", 0))
        self.sock6.settimeout(0.2)
        self.port6 = self.sock6.getsockname()[1]

    @staticmethod
    def _build_reply(req: bytes, addr: tuple) -> bytes | None:
        if len(req) < 20:
            return None
        cookie = req[4:8]
        txid = req[8:20]
        port = addr[1] ^ 0x2112
        if ":" in addr[0]:
            raw_ip = socket.inet_pton(socket.AF_INET6, addr[0])
            xip = bytes(b ^ k for b, k in zip(raw_ip, cookie + txid, strict=False))
            attr_val = struct.pack("!BBH", 0, 0x02, port) + xip
        else:
            raw_ip = socket.inet_aton(addr[0])
            xip = bytes(b ^ k for b, k in zip(raw_ip, cookie, strict=False))
            attr_val = struct.pack("!BBH", 0, 0x01, port) + xip
        attr = struct.pack("!HH", 0x0020, len(attr_val)) + attr_val
        return struct.pack("!HH", 0x0101, len(attr)) + cookie + txid + attr

    def _serve(self, sock: socket.socket, is_v6: bool) -> None:
        while not self._stop:
            try:
                data, addr = sock.recvfrom(2048)
            except TimeoutError:
                continue
            except OSError:
                break
            if is_v6:
                self.v6_packets += 1
            else:
                self.v4_packets += 1
            rep = self._build_reply(data, addr)
            if rep:
                with contextlib.suppress(OSError):
                    sock.sendto(rep, addr)

    def start(self) -> _StunResponders:
        threading.Thread(target=self._serve, args=(self.sock4, False), daemon=True).start()
        threading.Thread(target=self._serve, args=(self.sock6, True), daemon=True).start()
        return self

    def reset(self) -> None:
        self.v4_packets = 0
        self.v6_packets = 0

    def close(self) -> None:
        self._stop = True
        with contextlib.suppress(OSError):
            self.sock4.close()
        with contextlib.suppress(OSError):
            self.sock6.close()


class _LocalTestProxy:
    """Loopback HTTP proxy injecting X-Phase2-Via-Proxy: 1 on forwarded requests."""

    def __init__(self) -> None:
        self.server: asyncio.base_events.Server | None = None
        self.port = 0
        self.requests = 0

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_req = await reader.readuntil(b"\r\n\r\n")
        except Exception:
            writer.close()
            return
        self.requests += 1
        head_lines = raw_req.decode("latin1").split("\r\n")
        method, target, proto = head_lines[0].split(" ", 2)
        if method.upper() == "CONNECT":
            host, p_str = target.rsplit(":", 1)
            try:
                up_r, up_w = await asyncio.open_connection(host, int(p_str))
            except Exception:
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                await writer.drain()
                writer.close()
                return
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(
                self._pipe(reader, up_w), self._pipe(up_r, writer), return_exceptions=True
            )
            return

        match = re.match(r"^https?://([^/]+)(/.*)$", target)
        host_port = match.group(1) if match else "127.0.0.1:80"
        path = match.group(2) if match else target
        host, port_s = host_port.rsplit(":", 1) if ":" in host_port else (host_port, "80")
        hdrs = [
            ln for ln in head_lines[1:] if ln and not ln.lower().startswith("proxy-connection:")
        ]
        hdrs.append("X-Phase2-Via-Proxy: 1")
        hdrs.append("Connection: close")
        req_bytes = (f"{method} {path} {proto}\r\n" + "\r\n".join(hdrs) + "\r\n\r\n").encode(
            "latin1"
        )
        up_r, up_w = await asyncio.open_connection(host, int(port_s))
        up_w.write(req_bytes)
        await up_w.drain()
        while chunk := await up_r.read(65536):
            writer.write(chunk)
            await writer.drain()
        up_w.close()
        writer.close()

    @staticmethod
    async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while data := await src.read(65536):
                dst.write(data)
                await dst.drain()
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                dst.close()

    async def start(self) -> _LocalTestProxy:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(self.server.wait_closed(), timeout=2.0)
            self.server = None


def _stage_pinned_fury(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    archive_sha = hashlib.sha256(PINNED_ARCHIVE.read_bytes()).hexdigest()
    orig_fury = cores.RELEASES[FURY_158_VERSION]
    orig_asset = orig_fury.asset_for("macos")
    local_asset = Asset(
        url=PINNED_ARCHIVE.as_uri(),
        sha256=archive_sha,
        size=PINNED_ARCHIVE.stat().st_size,
        kind="tar.xz",
        executable=orig_asset.executable,
        bundle_sha256=orig_asset.bundle_sha256,
    )
    local_rel = Release(
        FURY_158_VERSION,
        {"macos": local_asset},
        activation_blocked_reason=orig_fury.activation_blocked_reason,
    )
    patched_releases = dict(cores.RELEASES)
    patched_releases[FURY_158_VERSION] = local_rel

    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(tmp_path / "backups"))
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", str(tmp_path / "installed"))
    monkeypatch.setattr(cores, "RELEASES", patched_releases)
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))

    staged = cores.stage("chrome", FURY_158_VERSION, confirm_download=True)
    assert staged == {
        "engine": "chrome",
        "version": FURY_158_VERSION,
        "staged": True,
        "activated": False,
    }
    exe = cores.bound_executable("chrome", FURY_158_VERSION)
    assert exe.is_file()
    return exe


def _ronc_temp_wrappers() -> list[Path]:
    return sorted(Path(tempfile.gettempdir()).glob("ronc-fury-*"))


def test_fury_158_activation_gate_and_roundtrip_148_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    baseline_148_exe = _resolve_148_exe()
    if baseline_148_exe is None:
        pytest.skip(f"Baseline 148 core missing: {_SCRATCH_148_EXE} / {PINNED_148_EXE}")
    fury_exe = _stage_pinned_fury(tmp_path, monkeypatch)
    app_dir = fury_exe.parents[2]
    assert list(app_dir.parent.rglob("._*")) == []
    assert bundle_sha256(app_dir) == FURY_158_MACOS_BUNDLE_SHA256
    verify = subprocess.run(
        ["codesign", "--verify", "--deep", "--strict", str(app_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verify.returncode == 0, verify.stderr
    gk = subprocess.run(
        ["spctl", "-a", "-vv", str(app_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    gk_out = f"{gk.stdout}\n{gk.stderr}"
    assert gk.returncode == 0 and "accepted" in gk_out, gk_out

    # Verify P1-1 gate on inventory, normal backup_and_apply, bound_executable, and runner.
    monkeypatch.setattr(
        fetch,
        "installed_executable",
        lambda ver=None, *_a, **_kw: baseline_148_exe if ver == PINNED_148_VERSION else fury_exe,
    )
    orig_installed_release = fetch.installed_release
    monkeypatch.setattr(
        fetch,
        "installed_release",
        lambda rel, home: (
            baseline_148_exe
            if rel.version == PINNED_148_VERSION
            else orig_installed_release(rel, home)
        ),
    )
    inv = cores.inventory()
    cand_158 = next(c for c in inv["candidates"] if c["version"] == FURY_158_VERSION)
    assert cand_158["staged"] is True
    assert cand_158["can_stage"] is True
    assert cand_158["can_activate"] is True
    assert cand_158["activation_blocked_reason"] is None
    assert cores.bound_executable("chrome", FURY_158_VERSION) == fury_exe

    data_dir = tmp_path / "data"
    profiles_file = tmp_path / "profiles.json"
    monkeypatch.setattr(manager, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(profiles_file))

    pm = manager.ProfileManager()
    pm.profiles["fury_e2e_prof"] = manager.Profile(
        "fury_e2e_prof",
        os_type="macos",
        engine="chrome",
        core_version=None,
    )
    pm.save_profiles(strict=True)
    bl = BrowserLauncher()

    # Real round-trip P2-4: open disposable profile on pinned 148-029 -> upgrade to 158 ->
    # mutate state on 158 -> verify downgrade blocked with no data/binding change ->
    # restore ZIP in-place into prof_dir + reset binding -> restart via normal chrome_engine.runner.
    class RoundTripHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            if self.path.startswith("/verify"):
                body = (
                    b'<!doctype html><html><body><pre id="out"></pre><script>'
                    b"document.getElementById('out').textContent = JSON.stringify({"
                    b"ua: navigator.userAgent, "
                    b"key: localStorage.getItem('roundtrip_key'), "
                    b"cookie: document.cookie"
                    b"});"
                    b"</script></body></html>"
                )
            else:
                body = b"<!doctype html><html><body>roundtrip</body></html>"
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RoundTripHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    origin_url = f"http://127.0.0.1:{srv.server_address[1]}"

    prof_dir = data_dir / "fury_e2e_prof"
    (prof_dir / "Default").mkdir(parents=True)
    (prof_dir / "Default" / "Web Data").write_bytes(b"sqlite")

    async def launch_seed_148() -> None:
        eng_148 = ChromeEngine(
            prof_dir,
            platform="macos",
            version=PINNED_148_VERSION,
            executable=baseline_148_exe,
            headless=True,
            geoip=False,
        )
        try:
            ctx = await eng_148.start()
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(f"{origin_url}/seed", wait_until="domcontentloaded")
            ua = await page.evaluate(
                """() => {
                  document.cookie = 'roundtrip_token=v148_before_upgrade; path=/; max-age=3600';
                  localStorage.setItem('roundtrip_key', 'from_148');
                  return navigator.userAgent;
                }"""
            )
            assert "Chrome/148." in ua, ua
        finally:
            await asyncio.wait_for(eng_148.stop(), timeout=10.0)

    try:
        asyncio.run(launch_seed_148())

        res = cores.backup_and_apply(
            pm,
            bl,
            "fury_e2e_prof",
            "chrome",
            FURY_158_VERSION,
            confirm_backup=True,
            confirm_apply=True,
        )
        assert res["applied"] is True
        assert res["version"] == FURY_158_VERSION
        assert res["browser_started"] is False
        assert res["profile_data_changed"] is False
        backup_zip = Path(res["backup_path"])
        assert backup_zip.is_file()
        assert (backup_zip.stat().st_mode & 0o077) == 0
        recovery_path = backup_zip.parent / "recovery.json"
        assert recovery_path.is_file()
        recovery = json.loads(recovery_path.read_text(encoding="utf-8"))
        assert recovery["previous_core"] == PINNED_148_VERSION
        assert recovery["target_core"] == FURY_158_VERSION
        assert recovery["previous_binding"] is None

        # Open upgraded profile on real Fury 158 and mutate cookie + localStorage.
        async def launch_mutate_158() -> None:
            eng_158 = ChromeEngine(
                prof_dir,
                platform="macos",
                version=FURY_158_VERSION,
                executable=fury_exe,
                headless=True,
                geoip=False,
            )
            try:
                ctx = await eng_158.start()
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.goto(f"{origin_url}/upgraded", wait_until="domcontentloaded")
                state = await page.evaluate(
                    """() => {
                      const prevKey = localStorage.getItem('roundtrip_key');
                      const prevCookie = document.cookie;
                      localStorage.setItem('roundtrip_key', 'mutated_on_158');
                      document.cookie = 'roundtrip_token=v158_migrated; path=/; max-age=3600';
                      return {ua: navigator.userAgent, mem: navigator.deviceMemory, prevKey, prevCookie};
                    }"""
                )
                assert "Chrome/158." in state["ua"], state
                assert state["mem"] == 8
                assert state["prevKey"] == "from_148"
                assert "roundtrip_token=v148_before_upgrade" in state["prevCookie"], state
                # Verify both 158 writes persisted via independent navigation readback.
                await page.goto(f"{origin_url}/verify", wait_until="domcontentloaded")
                mutated = json.loads(await page.locator("#out").inner_text())
                assert "Chrome/158." in mutated["ua"], mutated
                assert mutated["key"] == "mutated_on_158", mutated
                assert "roundtrip_token=v158_migrated" in mutated["cookie"], mutated
            finally:
                await asyncio.wait_for(eng_158.stop(), timeout=10.0)

        asyncio.run(launch_mutate_158())

        def _dir_snapshot(root: Path) -> dict[str, str]:
            snap: dict[str, str] = {}
            for p in sorted(root.rglob("*")):
                if p.is_file() and not p.is_symlink():
                    snap[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
            return snap

        # After 158 mutation, attempting an in-place downgrade must fail closed with zero mutations.
        pre_downgrade_files = _dir_snapshot(prof_dir)
        pre_downgrade_store = profiles_file.read_bytes()
        with pytest.raises(cores.CoreError, match="downgrade is blocked"):
            cores.backup_and_apply(
                pm,
                bl,
                "fury_e2e_prof",
                "chrome",
                PINNED_148_VERSION,
                confirm_backup=True,
                confirm_apply=True,
            )
        assert pm.profiles["fury_e2e_prof"].core_version == FURY_158_VERSION
        assert profiles_file.read_bytes() == pre_downgrade_store
        assert _dir_snapshot(prof_dir) == pre_downgrade_files

        # Restore backup snapshot IN-PLACE into prof_dir + restore persisted binding,
        # then restart via real normal chrome_engine.runner (no injected executable/version).
        shutil.rmtree(prof_dir)
        prof_dir.mkdir(parents=True)
        with zipfile.ZipFile(backup_zip) as zf:
            for member in zf.namelist():
                if not member.startswith("data/") or member.endswith("/"):
                    continue
                rel = Path(member).relative_to("data")
                dest = (prof_dir / rel).resolve()
                assert dest.is_relative_to(prof_dir.resolve())
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(zf.read(member))

        pm.profiles["fury_e2e_prof"].core_version = recovery["previous_binding"]
        pm.save_profiles(strict=True)
        reloaded_pm = manager.ProfileManager()
        assert reloaded_pm.profiles["fury_e2e_prof"].core_version is None

        runner_env = dict(os.environ)
        runner_env.update(
            {
                "FOXPROFILE_IGNORE_DOTENV": "1",
                "FOXPROFILE_DATA_DIR": str(data_dir),
                "FOXPROFILE_PROFILES_FILE": str(profiles_file),
                "FOXPROFILE_CORE_HOME": str(cores.staging_home()),
                "FOXPROFILE_CHROME_HOME": str(baseline_148_exe.parents[4]),
                "FOXPROFILE_LOG_DIR": str(tmp_path / "runner_logs"),
                "FOXPROFILE_HEADLESS": "true",
                "FOXPROFILE_RESTORE_TABS": "false",
            }
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "chrome_engine.runner",
                "fury_e2e_prof",
                "None",
                "macos",
                "UTC",
                "en-US",
            ],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=runner_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        lines: list[str] = []
        try:
            deadline = time.monotonic() + 30.0
            assert proc.stdout is not None
            fd = proc.stdout.fileno()
            buf = b""
            with selectors.DefaultSelector() as sel:
                sel.register(fd, selectors.EVENT_READ)
                while time.monotonic() < deadline and "BROWSER_STARTED" not in lines:
                    remaining = max(0.0, deadline - time.monotonic())
                    if not sel.select(timeout=remaining):
                        break
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        raw_line, buf = buf.split(b"\n", 1)
                        lines.append(raw_line.decode("utf-8", "replace").strip())
                        if lines[-1] == "BROWSER_STARTED":
                            break
            assert "BROWSER_STARTED" in lines, lines
            ctrl_line = next(ln for ln in lines if ln.startswith("CONTROL:"))
            _, port_s, ctrl_token = ctrl_line.split(":", 2)
            control_url = f"http://127.0.0.1:{port_s}/action"

            def _ctrl(action: str, params: dict) -> dict:
                req = urllib.request.Request(
                    control_url,
                    data=json.dumps({"action": action, "params": params}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Control-Token": ctrl_token,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            nav_res = _ctrl("navigate", {"url": f"{origin_url}/verify"})
            assert nav_res["ok"] is True, nav_res
            txt_res = _ctrl("text", {"selector": "#out"})
            assert txt_res["ok"] is True, txt_res
            restored_state = json.loads(txt_res["result"]["text"])
            assert "Chrome/148." in restored_state["ua"], restored_state
            assert restored_state["key"] == "from_148", restored_state
            assert "roundtrip_token=v148_before_upgrade" in restored_state["cookie"], restored_state

            proc.terminate()
            proc.wait(timeout=15)
            assert proc.returncode == 0, "\n".join(lines)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_fury_158_engine_mid_session_proxy_drop_new_ice_and_defense_in_depth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fury_exe = _stage_pinned_fury(tmp_path, monkeypatch)
    stun = _StunResponders().start()
    origin_hits = {"via_proxy": 0, "direct": 0}

    class OriginHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.headers.get("X-Phase2-Via-Proxy") == "1":
                origin_hits["via_proxy"] += 1
            else:
                origin_hits["direct"] += 1
            if self.path.startswith("/probe"):
                html = f"""<!doctype html><script>
window.__gatherIce = () => new Promise((resolve) => {{
  const cands = [];
  let pc = null, settled = false;
  const finish = (status) => {{
    if (settled) return;
    settled = true;
    const gs = pc ? pc.iceGatheringState : null;
    try {{ if (pc) pc.close(); }} catch (_) {{}}
    resolve({{status, candidates: cands, gatheringState: gs}});
  }};
  pc = new RTCPeerConnection({{iceServers: [
    {{urls: 'stun:127.0.0.1:{stun.port4}'}},
    {{urls: 'stun:[::1]:{stun.port6}'}}
  ]}});
  pc.createDataChannel('p2');
  const maybe = () => {{ if (pc && pc.iceGatheringState === 'complete') finish('complete'); }};
  pc.onicecandidate = (e) => {{
    if (e.candidate === null) {{ maybe(); return; }}
    if (typeof e.candidate.candidate !== 'string' || e.candidate.candidate === '') return;
    cands.push(e.candidate.candidate);
  }};
  pc.onicegatheringstatechange = maybe;
  pc.createOffer().then(o => pc.setLocalDescription(o)).then(maybe).catch(() => finish('error'));
  setTimeout(() => finish('timeout'), 4000);
}});
</script>""".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(html)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ORIGIN_OK")

        def log_message(self, *_args: object) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OriginHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    origin_url = f"http://127.0.0.1:{srv.server_address[1]}"

    async def scenario() -> None:
        lproxy = await _LocalTestProxy().start()
        prof = tmp_path / "prof-drop"
        (prof / "Default").mkdir(parents=True)
        (prof / "Default" / "Web Data").write_bytes(b"sqlite")
        (prof / "Default" / "Preferences").write_text(
            json.dumps({"webrtc": {"ip_handling_policy": "default"}}), encoding="utf-8"
        )
        eng = ChromeEngine(
            prof,
            platform="macos",
            persona=Persona(seed=300, platform="macos", platform_version="15.6.1"),
            proxy=f"http://u:p@127.0.0.1:{lproxy.port}",
            headless=True,
            geoip=False,
            version=FURY_158_VERSION,
            executable=fury_exe,
            extra_args=["--proxy-bypass-list=<-loopback>"],
        )
        try:
            ctx = await eng.start()
            assert eng._fury_launch is None
            prefs = json.loads((prof / "Default" / "Preferences").read_text(encoding="utf-8"))
            assert prefs["webrtc"]["ip_handling_policy"] == engine_mod.WEBRTC_POLICY_PROXY
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(f"{origin_url}/probe", wait_until="domcontentloaded")
            assert origin_hits["via_proxy"] >= 1
            assert origin_hits["direct"] == 0

            metrics = await page.evaluate(
                "() => ({mem: navigator.deviceMemory, wd: navigator.webdriver})"
            )
            assert metrics == {"mem": 8, "wd": False}

            pre_ice = await page.evaluate("() => window.__gatherIce()")
            assert pre_ice["candidates"] == []
            assert pre_ice["gatheringState"] == "complete"
            assert stun.v4_packets == 0
            assert stun.v6_packets == 0

            # Drop production ProxyBridge mid-session while leaving /probe page alive.
            assert eng.bridge is not None
            await asyncio.wait_for(eng.bridge.stop(), timeout=3.0)
            stun.reset()
            origin_hits["via_proxy"] = 0
            origin_hits["direct"] = 0

            post_ice = await page.evaluate("() => window.__gatherIce()")
            assert post_ice["candidates"] == []
            assert post_ice["gatheringState"] == "complete"
            assert stun.v4_packets == 0
            assert stun.v6_packets == 0
            assert origin_hits["direct"] == 0

            # Subsequent navigation must fail closed without falling back to direct origin.
            nav_err = ""
            try:
                await page.goto(f"{origin_url}/after_drop", timeout=5000)
            except Exception as exc:
                nav_err = str(exc)
            assert "ERR_PROXY_CONNECTION_FAILED" in nav_err, nav_err
            assert origin_hits["direct"] == 0
            assert stun.v4_packets == 0
            assert stun.v6_packets == 0
        finally:
            await asyncio.wait_for(eng.stop(), timeout=10.0)
            await lproxy.stop()

        # Defense-in-depth: omit webrtc from Fury JSON while ChromeEngine keeps Prefs restrictive.
        orig_builder = engine_mod.build_fury_config

        def stripped_webrtc(persona: Persona, *, webrtc_policy: str, geo=None):
            cfg = orig_builder(persona, webrtc_policy=webrtc_policy, geo=geo)
            cfg.pop("webrtc", None)
            return cfg

        monkeypatch.setattr(engine_mod, "build_fury_config", stripped_webrtc)
        lproxy2 = await _LocalTestProxy().start()
        stun.reset()
        origin_hits["via_proxy"] = 0
        origin_hits["direct"] = 0
        prof_def = tmp_path / "prof-defense"
        (prof_def / "Default").mkdir(parents=True)
        (prof_def / "Default" / "Web Data").write_bytes(b"sqlite")
        eng2 = ChromeEngine(
            prof_def,
            platform="macos",
            persona=Persona(seed=303, platform="macos", platform_version="15.6.1"),
            proxy=f"http://u:p@127.0.0.1:{lproxy2.port}",
            headless=True,
            geoip=False,
            version=FURY_158_VERSION,
            executable=fury_exe,
            extra_args=["--proxy-bypass-list=<-loopback>"],
        )
        try:
            ctx2 = await eng2.start()
            page2 = ctx2.pages[0] if ctx2.pages else await ctx2.new_page()
            await page2.goto(f"{origin_url}/probe", wait_until="domcontentloaded")
            def_ice = await page2.evaluate("() => window.__gatherIce()")
            assert origin_hits["via_proxy"] >= 1
            assert origin_hits["direct"] == 0
            assert def_ice["candidates"] == []
            assert stun.v4_packets == 0
            assert stun.v6_packets == 0
        finally:
            await asyncio.wait_for(eng2.stop(), timeout=10.0)
            await lproxy2.stop()

    try:
        asyncio.run(scenario())
    finally:
        stun.close()
        srv.shutdown()
        srv.server_close()


def test_fury_158_concurrent_launches_cancellation_and_runner_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fury_exe = _stage_pinned_fury(tmp_path, monkeypatch)
    before_wrappers = set(_ronc_temp_wrappers())

    class OkHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<!doctype html><html><body>ok</body></html>")

        def log_message(self, *_args: object) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OkHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    local_url = f"http://127.0.0.1:{srv.server_address[1]}/"

    async def concurrent_and_cancel() -> None:
        p1 = tmp_path / "conc-1"
        p2 = tmp_path / "conc-2"
        for p in (p1, p2):
            (p / "Default").mkdir(parents=True)
            (p / "Default" / "Web Data").write_bytes(b"sqlite")

        e1 = ChromeEngine(
            p1,
            platform="macos",
            persona=Persona(
                seed=300,
                platform="macos",
                platform_version="15.6.1",
                locale="de-DE",
                timezone="Europe/Berlin",
                screen_width=1512,
                screen_height=982,
            ),
            headless=True,
            geoip=False,
            version=FURY_158_VERSION,
            executable=fury_exe,
        )
        e2 = ChromeEngine(
            p2,
            platform="macos",
            persona=Persona(
                seed=306,
                platform="macos",
                platform_version="15.6.1",
                locale="en-US",
                timezone="America/New_York",
                screen_width=1728,
                screen_height=1117,
            ),
            headless=True,
            geoip=False,
            version=FURY_158_VERSION,
            executable=fury_exe,
        )
        try:
            c1, c2 = await asyncio.gather(e1.start(), e2.start())
            pg1 = c1.pages[0] if c1.pages else await c1.new_page()
            pg2 = c2.pages[0] if c2.pages else await c2.new_page()
            await asyncio.gather(pg1.goto(local_url), pg2.goto(local_url))
            expr = """() => {
              const cv = document.createElement('canvas');
              cv.width = 120; cv.height = 40;
              const x = cv.getContext('2d');
              const g = x.createLinearGradient(0, 0, 120, 40);
              g.addColorStop(0, '#123456'); g.addColorStop(1, '#abcdef');
              x.fillStyle = g; x.fillRect(0, 0, 120, 40);
              x.fillStyle = '#fff'; x.fillText('p2', 8, 22);
              return {
                w: screen.width,
                mem: navigator.deviceMemory,
                tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
                loc: Intl.DateTimeFormat().resolvedOptions().locale,
                canvas: cv.toDataURL().slice(-32),
              };
            }"""
            m1, m2 = await asyncio.gather(pg1.evaluate(expr), pg2.evaluate(expr))
            assert m1["w"] == 1512 and m2["w"] == 1728
            assert m1["mem"] == 8 and m2["mem"] == 8
            assert m1["tz"] == "Europe/Berlin" and m2["tz"] == "America/New_York"
            assert m1["loc"] == "de-DE" and m2["loc"] == "en-US"
            assert m1["canvas"] != m2["canvas"]
        finally:
            await asyncio.gather(
                asyncio.wait_for(e1.stop(), timeout=10.0),
                asyncio.wait_for(e2.stop(), timeout=10.0),
            )

        # Deterministic mid-FD-5-launch cancellation + mid-driver cancellation regression.
        orig_prepare = engine_mod.prepare_fury_launch
        created_dirs: list[Path] = []
        wrapper_ready = asyncio.Event()

        def tracked_prepare(executable: Path, config: dict):
            wrapper = orig_prepare(executable, config)
            created_dirs.append(wrapper.launch_dir)
            wrapper_ready.set()
            return wrapper

        monkeypatch.setattr(engine_mod, "prepare_fury_launch", tracked_prepare)
        p3 = tmp_path / "cancel-prof"
        (p3 / "Default").mkdir(parents=True)
        (p3 / "Default" / "Web Data").write_bytes(b"sqlite")
        e3 = ChromeEngine(
            p3,
            platform="macos",
            headless=True,
            geoip=False,
            version=FURY_158_VERSION,
            executable=fury_exe,
        )
        task = asyncio.create_task(e3.start())
        await asyncio.wait_for(wrapper_ready.wait(), timeout=15.0)
        assert created_dirs and created_dirs[0].is_dir()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(e3.stop(), timeout=5.0)
        assert e3._fury_launch is None
        assert not created_dirs[0].exists()
        monkeypatch.setattr(engine_mod, "prepare_fury_launch", orig_prepare)

        p4 = tmp_path / "cancel-driver-prof"
        (p4 / "Default").mkdir(parents=True)
        (p4 / "Default" / "Web Data").write_bytes(b"sqlite")
        e4 = ChromeEngine(
            p4,
            platform="macos",
            headless=True,
            geoip=False,
            version=FURY_158_VERSION,
            executable=fury_exe,
        )
        drv_task = asyncio.create_task(e4.start())
        await asyncio.sleep(0.05)
        drv_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await drv_task
        await asyncio.wait_for(e4.stop(), timeout=5.0)
        assert e4._fury_launch is None

    try:
        asyncio.run(concurrent_and_cancel())
    finally:
        srv.shutdown()
        srv.server_close()

    assert set(_ronc_temp_wrappers()) <= before_wrappers

    # Real chrome_engine.runner subprocess lifecycle + profile_lease contention.
    data_dir = tmp_path / "runner_data"
    prof_name = "fury_runner_prof"
    prof_dir = data_dir / prof_name / "Default"
    prof_dir.mkdir(parents=True)
    # Seed Web Data so headless subprocess closes cleanly without extra settings tab latency.
    (prof_dir / "Web Data").write_bytes(b"sqlite")
    profiles_file = tmp_path / "runner_profiles.json"
    profiles_file.write_text(
        json.dumps(
            {
                prof_name: {
                    "name": prof_name,
                    "os_type": "macos",
                    "engine": "chrome",
                    "core_version": FURY_158_VERSION,
                }
            }
        ),
        encoding="utf-8",
    )

    env = dict(os.environ)
    env.update(
        {
            "FOXPROFILE_IGNORE_DOTENV": "1",
            "FOXPROFILE_DATA_DIR": str(data_dir),
            "FOXPROFILE_PROFILES_FILE": str(profiles_file),
            "FOXPROFILE_CORE_HOME": str(cores.staging_home()),
            "FOXPROFILE_CHROME_HOME": str(tmp_path / "installed"),
            "FOXPROFILE_LOG_DIR": str(tmp_path / "logs"),
            "FOXPROFILE_HEADLESS": "true",
            "FOXPROFILE_RESTORE_TABS": "false",
        }
    )

    cmd = [
        sys.executable,
        "-m",
        "chrome_engine.runner",
        prof_name,
        "None",
        "macos",
        "UTC",
        "en-US",
    ]
    proc1 = subprocess.Popen(
        cmd,
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    lines: list[str] = []
    try:
        deadline = time.monotonic() + 30.0
        assert proc1.stdout is not None
        fd = proc1.stdout.fileno()
        buf = b""
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            while time.monotonic() < deadline and "BROWSER_STARTED" not in lines:
                remaining = max(0.0, deadline - time.monotonic())
                if not sel.select(timeout=remaining):
                    break
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    lines.append(raw_line.decode("utf-8", "replace").strip())
                    if lines[-1] == "BROWSER_STARTED":
                        break
        assert any(ln.startswith("CONTROL:") for ln in lines), lines
        assert "BROWSER_STARTED" in lines, lines
        ctrl_idx = next(i for i, ln in enumerate(lines) if ln.startswith("CONTROL:"))
        started_idx = lines.index("BROWSER_STARTED")
        assert ctrl_idx < started_idx

        # Second concurrent runner on the same profile must fail on lease/profile lock.
        proc2 = subprocess.run(
            cmd,
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc2.returncode != 0 or "LAUNCH_FAILED" in proc2.stdout

        proc1.terminate()
        proc1.wait(timeout=15)
        assert proc1.returncode == 0, "\n".join(lines)
    finally:
        if proc1.poll() is None:
            proc1.kill()
            proc1.wait(timeout=5)
        if proc1.stdout is not None:
            proc1.stdout.close()

    assert set(_ronc_temp_wrappers()) <= before_wrappers


def test_fury_158_web_core_manager_dom_opt_in_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import uvicorn

    from src.api import app as api_app
    from src.api import auth as api_auth
    from src.core.container import Container
    from src.models.profile import Profile

    fury_exe = _stage_pinned_fury(tmp_path, monkeypatch)
    orig_installed_release = fetch.installed_release
    stub_148 = tmp_path / "stub_148" / "Chromium.app" / "Contents" / "MacOS" / "Chromium"
    stub_148.parent.mkdir(parents=True)
    stub_148.write_bytes(b"INERT-148-FIXTURE")

    monkeypatch.setattr(
        fetch,
        "installed_release",
        lambda rel, home: (
            stub_148 if rel.version == PINNED_148_VERSION else orig_installed_release(rel, home)
        ),
    )
    monkeypatch.setattr(fetch, "installed_executable", lambda *_a, **_kw: fury_exe)
    monkeypatch.setattr(
        cores,
        "_camoufox_inventory",
        lambda: {"engine": "camoufox", "selected_version": "fixture", "installed": True},
    )

    data_dir = tmp_path / "web_data"
    profiles_file = tmp_path / "web_profiles.json"
    (data_dir / "mac-prof" / "Default").mkdir(parents=True)
    (data_dir / "mac-prof" / "Default" / "Preferences").write_text("{}", encoding="utf-8")
    (data_dir / "mac-prof-untouched" / "Default").mkdir(parents=True)
    monkeypatch.setattr(manager, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(config, "PROXY_POOL_FILE", str(tmp_path / "web_proxies.json"))
    monkeypatch.setattr(config, "WARMING_FILE", str(tmp_path / "web_warming.json"))
    monkeypatch.setattr(config, "EXTENSIONS_DIR", str(tmp_path / "web_extensions"))
    monkeypatch.setattr(config, "LOG_DIR", str(tmp_path / "web_logs"))
    monkeypatch.setattr(api_app, "API_TOKEN", "")
    monkeypatch.setattr(api_auth, "API_TOKEN", "")

    pm = manager.ProfileManager()
    pm.profiles["mac-prof"] = Profile("mac-prof", os_type="macos", engine="chrome")
    pm.profiles["mac-prof-untouched"] = Profile(
        "mac-prof-untouched", os_type="macos", engine="chrome"
    )
    pm.save_profiles(strict=True)
    bl = BrowserLauncher()
    container = Container()
    container._instances["pm"] = pm
    container._instances["bl"] = bl

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    uv_config = uvicorn.Config(
        api_app.create_app(container),
        host="127.0.0.1",
        port=port,
        log_level="warning",
    )
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()
    base_url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            with urllib.request.urlopen(f"{base_url}/api/v1/info", timeout=1) as resp:
                if resp.status == 200:
                    break
        except OSError:
            time.sleep(0.05)
    else:
        server.should_exit = True
        srv_thread.join(timeout=5)
        pytest.fail("Loopback FastAPI server did not become ready")

    async def verify_dom() -> None:
        prof = tmp_path / "web-dom-prof"
        (prof / "Default").mkdir(parents=True)
        (prof / "Default" / "Web Data").write_bytes(b"sqlite")
        eng = ChromeEngine(
            prof,
            platform="macos",
            version=FURY_158_VERSION,
            executable=fury_exe,
            headless=True,
            geoip=False,
        )
        try:
            ctx = await eng.start()
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(base_url, wait_until="domcontentloaded")
            await page.wait_for_selector("#cores-btn", state="visible")
            await page.click("#cores-btn")
            await page.wait_for_selector("#core-choice", state="visible")

            # Unlocked candidate (158.0.8127.89): Stage enabled, no WAN/DNS block, Apply enabled with acks.
            await page.select_option("#core-choice", f"chrome:{FURY_158_VERSION}")
            await page.check("#core-confirm")
            assert await page.is_disabled("#core-stage") is False
            await page.select_option("#core-profile", "mac-prof")
            assert (await page.inner_text("#core-result")).strip() == ""
            await page.check("#core-backup")
            await page.check("#core-apply-ack")
            assert await page.is_disabled("#core-apply") is False
            opt_text = await page.eval_on_selector(
                f'#core-choice option[value="chrome:{FURY_158_VERSION}"]',
                "el => el.textContent",
            )
            assert "WAN/DNS" not in (opt_text or "")
        finally:
            await asyncio.wait_for(eng.stop(), timeout=10.0)

    try:
        asyncio.run(verify_dom())

        # Direct loopback POST /api/v1/cores/activate opts in mac-prof only, leaving mac-prof-untouched on default.
        req = urllib.request.Request(
            f"{base_url}/api/v1/cores/activate",
            data=json.dumps(
                {
                    "name": "mac-prof",
                    "engine": "chrome",
                    "version": FURY_158_VERSION,
                    "confirm_backup": True,
                    "confirm_apply": True,
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
        assert body["applied"] is True
        assert body["version"] == FURY_158_VERSION
        assert Path(body["backup_path"]).is_file()
        assert pm.profiles["mac-prof"].core_version == FURY_158_VERSION
        assert pm.profiles["mac-prof-untouched"].core_version is None
        saved_store = json.loads(profiles_file.read_text(encoding="utf-8"))
        assert saved_store["mac-prof"]["core_version"] == FURY_158_VERSION
        assert saved_store["mac-prof-untouched"].get("core_version") is None
    finally:
        server.should_exit = True
        srv_thread.join(timeout=5)


def test_fury_158_import_consent_gate_and_optin_runner_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import signal

    import uvicorn

    from chrome_engine import release as release_mod
    from src.api import app as api_app
    from src.api import auth as api_auth
    from src.core.container import Container

    fury_exe = _stage_pinned_fury(tmp_path, monkeypatch)
    orig_installed_release = fetch.installed_release
    stub_148 = tmp_path / "stub_148" / "Chromium.app" / "Contents" / "MacOS" / "Chromium"
    stub_148.parent.mkdir(parents=True)
    stub_148.write_bytes(b"INERT-148-FIXTURE")

    monkeypatch.setattr(
        fetch,
        "installed_release",
        lambda rel, home: (
            stub_148 if rel.version == PINNED_148_VERSION else orig_installed_release(rel, home)
        ),
    )
    monkeypatch.setattr(fetch, "installed_executable", lambda *_a, **_kw: fury_exe)
    monkeypatch.setattr(
        cores,
        "_camoufox_inventory",
        lambda: {"engine": "camoufox", "selected_version": "fixture", "installed": True},
    )

    data_dir = tmp_path / "imp_data"
    data_dir.mkdir(parents=True)
    profiles_file = tmp_path / "imp_profiles.json"
    monkeypatch.setattr(manager, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(config, "PROXY_POOL_FILE", str(tmp_path / "imp_proxies.json"))
    monkeypatch.setattr(config, "WARMING_FILE", str(tmp_path / "imp_warming.json"))
    monkeypatch.setattr(config, "EXTENSIONS_DIR", str(tmp_path / "imp_extensions"))
    monkeypatch.setattr(config, "LOG_DIR", str(tmp_path / "imp_logs"))
    monkeypatch.setattr(api_app, "API_TOKEN", "")
    monkeypatch.setattr(api_auth, "API_TOKEN", "")

    pm = manager.ProfileManager()
    pm.save_profiles(strict=True)
    bl = BrowserLauncher()
    container = Container()
    container._instances["pm"] = pm
    container._instances["bl"] = bl

    # Loopback HTTP target to confirm which core User-Agent launches for opted-in profile.
    ua_hits: list[str] = []
    ua_event = threading.Event()

    class ProbeHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            ua_hits.append(self.headers.get("User-Agent", ""))
            ua_event.set()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<!doctype html><html><body>ok</body></html>")

        def log_message(self, *_args: object) -> None:
            return

    probe_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ProbeHandler)
    threading.Thread(target=probe_srv.serve_forever, daemon=True).start()
    probe_url = f"http://127.0.0.1:{probe_srv.server_address[1]}/probe"

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        api_port = sock.getsockname()[1]

    uv_config = uvicorn.Config(
        api_app.create_app(container),
        host="127.0.0.1",
        port=api_port,
        log_level="warning",
    )
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()
    base_url = f"http://127.0.0.1:{api_port}"
    for _ in range(100):
        try:
            with urllib.request.urlopen(f"{base_url}/api/v1/info", timeout=1) as resp:
                if resp.status == 200:
                    break
        except OSError:
            time.sleep(0.05)
    else:
        server.should_exit = True
        srv_thread.join(timeout=5)
        probe_srv.shutdown()
        probe_srv.server_close()
        pytest.fail("Loopback FastAPI server did not become ready")

    def _build_zip(name: str, core_version: str | None, start_url: str | None = None) -> Path:
        zpath = tmp_path / f"{name}.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr(
                "profile.json",
                json.dumps(
                    {
                        "name": name,
                        "engine": "chrome",
                        "os_type": "macos",
                        "core_version": core_version,
                        "start_url": start_url,
                    }
                ),
            )
            zf.writestr("data/Default/Preferences", "{}")
        return zpath

    def _post_json(path: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"{base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    runner_env = dict(os.environ)
    runner_env.update(
        {
            "FOXPROFILE_IGNORE_DOTENV": "1",
            "FOXPROFILE_DATA_DIR": str(data_dir),
            "FOXPROFILE_PROFILES_FILE": str(profiles_file),
            "FOXPROFILE_CORE_HOME": str(cores.staging_home()),
            "FOXPROFILE_CORE_BACKUP_HOME": str(cores.backup_home()),
            "FOXPROFILE_CHROME_HOME": str(fury_exe.parents[4]),
            "FOXPROFILE_LOG_DIR": str(tmp_path / "runner_logs"),
            "FOXPROFILE_HEADLESS": "true",
            "FOXPROFILE_RESTORE_TABS": "false",
        }
    )

    try:
        # 1. Pre-bound Fury 158 ZIP must be rejected on import without touching store or data_dir.
        prebound_zip = _build_zip("imported-fury", FURY_158_VERSION, probe_url)
        st, imp_res = _post_json("/api/v1/profiles/import", {"zip_path": str(prebound_zip)})
        assert st == 200
        assert imp_res["success"] is False
        assert "Core Manager" in imp_res["error"]
        assert not (data_dir / "imported-fury").exists()
        assert "imported-fury" not in json.loads(profiles_file.read_text(encoding="utf-8"))

        # Runner must also fail closed for the rejected profile name (never runs Fury).
        blocked_proc = subprocess.run(
            [sys.executable, "-m", "chrome_engine.runner", "imported-fury", "None", "macos"],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=runner_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert blocked_proc.returncode == 1
        assert "LAUNCH_FAILED:" in blocked_proc.stdout
        assert not ua_hits

        # 2. Positive control: import unbound profiles -> opt-in one via Core Manager -> launch Fury.
        optin_zip = _build_zip("imported-optin", None, probe_url)
        untouched_zip = _build_zip("imported-untouched", None, None)
        for zpath, pname in ((optin_zip, "imported-optin"), (untouched_zip, "imported-untouched")):
            st, res = _post_json("/api/v1/profiles/import", {"zip_path": str(zpath)})
            assert st == 200 and res["success"] is True and res["profile_name"] == pname
            assert pm.profiles[pname].core_version is None

        st, act = _post_json(
            "/api/v1/cores/activate",
            {
                "name": "imported-optin",
                "engine": "chrome",
                "version": FURY_158_VERSION,
                "confirm_backup": True,
                "confirm_apply": True,
            },
        )
        assert st == 200 and act["applied"] is True and act["version"] == FURY_158_VERSION
        backup_zip = Path(act["backup_path"])
        assert backup_zip.is_file() and (backup_zip.stat().st_mode & 0o077) == 0
        assert pm.profiles["imported-optin"].core_version == FURY_158_VERSION
        assert pm.profiles["imported-untouched"].core_version is None
        assert release_mod.DEFAULT_VERSION == FURY_158_VERSION

        before_wrappers = set(_ronc_temp_wrappers())
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "chrome_engine.runner",
                "imported-optin",
                "None",
                "macos",
                "UTC",
                "en-US",
            ],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=runner_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        lines: list[str] = []
        try:
            deadline = time.monotonic() + 30.0
            assert proc.stdout is not None
            fd = proc.stdout.fileno()
            buf = b""
            with selectors.DefaultSelector() as sel:
                sel.register(fd, selectors.EVENT_READ)
                while time.monotonic() < deadline and "BROWSER_STARTED" not in lines:
                    rem = max(0.0, deadline - time.monotonic())
                    if not sel.select(timeout=rem):
                        break
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        raw_line, buf = buf.split(b"\n", 1)
                        lines.append(raw_line.decode("utf-8", "replace").strip())
                        if lines[-1] == "BROWSER_STARTED":
                            break
            assert "BROWSER_STARTED" in lines, lines
            ctrl_idx = next((i for i, ln in enumerate(lines) if ln.startswith("CONTROL:")), -1)
            assert 0 <= ctrl_idx < lines.index("BROWSER_STARTED"), lines
            assert ua_event.wait(timeout=15.0), "Opted-in Fury runner did not load probe start_url"
            assert any("Chrome/158." in ua for ua in ua_hits), ua_hits
            assert fury_exe.is_file()
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=15)
            with contextlib.suppress(Exception):
                proc.stdout.close()
        assert proc.returncode == 0, lines
        assert set(_ronc_temp_wrappers()) <= before_wrappers
    finally:
        server.should_exit = True
        srv_thread.join(timeout=5)
        probe_srv.shutdown()
        probe_srv.server_close()


def test_fury_158_cookie_key_mode_preserves_v10_and_prefixed_v11_and_blocks_mixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import sqlite3

    from chrome_engine import engine as engine_mod
    from chrome_engine import fury as fury_mod
    from chrome_engine import release as release_mod
    from chrome_engine.engine import EngineError

    fury_exe = _stage_pinned_fury(tmp_path, monkeypatch)

    class CookieHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            if self.path == "/set-v11":
                self.send_header("Set-Cookie", "fury_tok=prefixed_v11; Max-Age=86400; Path=/")
            elif self.path == "/set-v10":
                self.send_header("Set-Cookie", "fury_tok=mock_v10; Max-Age=86400; Path=/")
            self.end_headers()
            self.wfile.write(
                b'<!doctype html><html><body><pre id="c"></pre><script>'
                b'document.getElementById("c").textContent = document.cookie;'
                b"</script></body></html>"
            )

        def log_message(self, *_args: object) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CookieHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"

    def _prefixes(pdir: Path) -> list[tuple[str, bytes]]:
        cdb = pdir / "Default" / "Cookies"
        assert cdb.is_file()
        con = sqlite3.connect(f"file:{cdb}?mode=ro", uri=True)
        try:
            return [
                (name, bytes(pref))
                for name, pref in con.execute(
                    "SELECT name, substr(encrypted_value, 1, 3) FROM cookies"
                ).fetchall()
            ]
        finally:
            con.close()

    async def exercise() -> None:
        # 1. Pre-fix Fury launch (without disabling KeychainKeyProviderUserDataDirProtection)
        # writes a real v11 cookie.
        p_v11_src = tmp_path / "p_v11_src"
        (p_v11_src / "Default").mkdir(parents=True)
        (p_v11_src / "Default" / "Web Data").write_bytes(b"sqlite")
        orig_build = engine_mod.build_fury_args
        monkeypatch.setattr(
            engine_mod,
            "build_fury_args",
            lambda *a, **kw: orig_build(*a, **{**kw, "disable_keychain_udir_protection": False}),
        )
        eng_prefix = ChromeEngine(
            p_v11_src,
            platform="macos",
            version=FURY_158_VERSION,
            executable=fury_exe,
            headless=True,
            geoip=False,
        )
        async with eng_prefix as ctx:
            pg = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await pg.goto(f"{url}/set-v11")
            await pg.goto(f"{url}/get")
            assert "fury_tok=prefixed_v11" in await pg.locator("#c").inner_text()
        monkeypatch.setattr(engine_mod, "build_fury_args", orig_build)
        assert _prefixes(p_v11_src) == [("fury_tok", b"v11")]

        # 2. Reopening a copy via normal ChromeEngine must detect v11, omit the v10 switch,
        # read the cookie back, and NOT delete its SQLite row.
        p_v11_copy = tmp_path / "p_v11_copy"
        shutil.copytree(p_v11_src, p_v11_copy)
        eng_v11 = ChromeEngine(
            p_v11_copy,
            platform="macos",
            version=FURY_158_VERSION,
            executable=fury_exe,
            headless=True,
            geoip=False,
        )
        async with eng_v11 as ctx:
            assert not any(fury_mod.FURY_V10_KEYCHAIN_FEATURE in a for a in eng_v11.args), (
                eng_v11.args
            )
            pg = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await pg.goto(f"{url}/get")
            assert "fury_tok=prefixed_v11" in await pg.locator("#c").inner_text()
        assert _prefixes(p_v11_copy) == [("fury_tok", b"v11")]

        # 3. Fresh profile via normal ChromeEngine writes v10 (without DeviceBoundSessions),
        # and persists across reopen.
        p_v10 = tmp_path / "p_v10"
        (p_v10 / "Default").mkdir(parents=True)
        (p_v10 / "Default" / "Web Data").write_bytes(b"sqlite")
        eng_v10 = ChromeEngine(
            p_v10,
            platform="macos",
            version=FURY_158_VERSION,
            executable=fury_exe,
            headless=True,
            geoip=False,
        )
        async with eng_v10 as ctx:
            assert f"--disable-features={fury_mod.FURY_V10_KEYCHAIN_FEATURE}" in eng_v10.args
            assert all("DeviceBoundSessions" not in a for a in eng_v10.args)
            pg = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await pg.goto(f"{url}/set-v10")
            await pg.goto(f"{url}/get")
            assert "fury_tok=mock_v10" in await pg.locator("#c").inner_text()
        assert _prefixes(p_v10) == [("fury_tok", b"v10")]

        eng_v10_reopen = ChromeEngine(
            p_v10,
            platform="macos",
            version=FURY_158_VERSION,
            executable=fury_exe,
            headless=True,
            geoip=False,
        )
        async with eng_v10_reopen as ctx:
            pg = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await pg.goto(f"{url}/get")
            assert "fury_tok=mock_v10" in await pg.locator("#c").inner_text()

        # 4. Mixed v10 + v11 DB fails closed BEFORE browser startup and preserves rows.
        p_mixed = tmp_path / "p_mixed"
        shutil.copytree(p_v10, p_mixed)
        con = sqlite3.connect(p_mixed / "Default" / "Cookies")
        try:
            con.execute(
                "INSERT INTO cookies SELECT "
                "creation_utc + 1, host_key, top_frame_site_key, 'v11_row', value, "
                "CAST(X'763131706179' AS BLOB), path, expires_utc, is_secure, is_httponly, "
                "last_access_utc, has_expires, is_persistent, priority, samesite, source_scheme, "
                "source_port, last_update_utc, source_type, has_cross_site_ancestor "
                "FROM cookies LIMIT 1"
            )
            con.commit()
        finally:
            con.close()

        eng_mixed = ChromeEngine(
            p_mixed,
            platform="macos",
            version=FURY_158_VERSION,
            executable=fury_exe,
            headless=True,
            geoip=False,
        )
        with pytest.raises(EngineError, match="mixes v10 and v11"):
            await eng_mixed.start()
        assert sorted(name for name, _ in _prefixes(p_mixed)) == ["fury_tok", "v11_row"]

        # 5. Last-used non-default subprofile ("Profile 1") keeps v11 cookie + 158 inference
        # on normal reopen WITHOUT --profile-directory, and conflicting Default+Profile 1 fails closed.
        p_sub_src = tmp_path / "p_sub_src"
        orig_build2 = engine_mod.build_fury_args
        monkeypatch.setattr(
            engine_mod,
            "build_fury_args",
            lambda *a, **kw: orig_build2(*a, **{**kw, "disable_keychain_udir_protection": False}),
        )
        eng_sub_prefix = ChromeEngine(
            p_sub_src,
            platform="macos",
            version=FURY_158_VERSION,
            executable=fury_exe,
            headless=True,
            geoip=False,
            extra_args=("--profile-directory=Profile 1",),
        )
        async with eng_sub_prefix as ctx:
            pg = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await pg.goto(f"{url}/set-v11")
            await pg.goto(f"{url}/get")
            assert "fury_tok=prefixed_v11" in await pg.locator("#c").inner_text()
        monkeypatch.setattr(engine_mod, "build_fury_args", orig_build2)
        assert (
            json.loads((p_sub_src / "Local State").read_text("utf-8"))["profile"]["last_used"]
            == "Profile 1"
        )
        assert release_mod.infer_unbound_chrome_version(p_sub_src) == FURY_158_VERSION

        p_sub_copy = tmp_path / "p_sub_copy"
        shutil.copytree(p_sub_src, p_sub_copy)
        eng_sub_reopen = ChromeEngine(
            p_sub_copy,
            platform="macos",
            executable=fury_exe,
            headless=True,
            geoip=False,
        )
        async with eng_sub_reopen as ctx:
            assert eng_sub_reopen._target_version() == FURY_158_VERSION
            assert not any(fury_mod.FURY_V10_KEYCHAIN_FEATURE in a for a in eng_sub_reopen.args)
            pg = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await pg.goto(f"{url}/get")
            assert "fury_tok=prefixed_v11" in await pg.locator("#c").inner_text()
        con_sub = sqlite3.connect(f"file:{p_sub_copy / 'Profile 1' / 'Cookies'}?mode=ro", uri=True)
        try:
            assert [
                (n, bytes(p))
                for n, p in con_sub.execute(
                    "SELECT name, substr(encrypted_value, 1, 3) FROM cookies"
                ).fetchall()
            ] == [("fury_tok", b"v11")]
        finally:
            con_sub.close()

        # Adding a v10 Default DB alongside Profile 1 v11 DB fails closed before Playwright.
        p_sub_conflict = tmp_path / "p_sub_conflict"
        shutil.copytree(p_sub_copy, p_sub_conflict)
        shutil.copytree(p_v10 / "Default", p_sub_conflict / "Default", dirs_exist_ok=True)
        eng_sub_conflict = ChromeEngine(
            p_sub_conflict,
            platform="macos",
            version=FURY_158_VERSION,
            executable=fury_exe,
            headless=True,
            geoip=False,
        )
        with pytest.raises(EngineError, match="mixes v10 and v11"):
            await eng_sub_conflict.start()

    try:
        asyncio.run(exercise())
    finally:
        srv.shutdown()
        srv.server_close()


def test_fury_158_staging_only_148_roundtrip_restore_and_runner_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from chrome_engine import release as release_mod

    baseline_148_exe = _resolve_148_exe()
    if baseline_148_exe is None:
        pytest.skip(f"Baseline 148 core missing: {_SCRATCH_148_EXE} / {PINNED_148_EXE}")
    fury_exe = _stage_pinned_fury(tmp_path, monkeypatch)

    data_dir = tmp_path / "data"
    profiles_file = tmp_path / "profiles.json"
    active_chrome_home = tmp_path / "active_chrome"
    staging_home = cores.staging_home()
    backup_home = cores.backup_home()
    data_dir.mkdir()
    active_chrome_home.mkdir()
    staging_chrome = staging_home / "chrome"
    staging_chrome.mkdir(parents=True, exist_ok=True)

    # Copy real pinned 148 ONLY into staging (active_chrome_home has ONLY Fury 158) with real .installed marker.
    staged_148_ver_dir = staging_chrome / PINNED_148_VERSION
    shutil.copytree(baseline_148_exe.parents[3], staged_148_ver_dir, symlinks=True)
    staged_148_exe = staged_148_ver_dir / "Chromium.app" / "Contents" / "MacOS" / "Chromium"
    assert staged_148_exe.is_file()
    rel_148 = release_mod.get_release(PINNED_148_VERSION)
    asset_148 = rel_148.asset_for("macos")
    (staged_148_ver_dir / fetch.MARKER).write_text(
        json.dumps(
            {
                "version": PINNED_148_VERSION,
                "sha256": asset_148.sha256,
                "executable": asset_148.executable,
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(manager, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setenv("FOXPROFILE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("FOXPROFILE_PROFILES_FILE", str(profiles_file))
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", str(active_chrome_home))

    orig_installed = fetch.installed_executable
    monkeypatch.setattr(
        fetch,
        "installed_executable",
        lambda ver=None, *_a, **_kw: (
            fury_exe if (ver or FURY_158_VERSION) == FURY_158_VERSION else None
        ),
    )

    pm = manager.ProfileManager()
    assert pm.add_profile("staged_148_prof", "", "macos", engine="chrome")
    prof_dir = data_dir / "staged_148_prof"

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                b'<!doctype html><html><body><pre id="out"></pre><script>'
                b"document.getElementById('out').textContent = JSON.stringify({"
                b"ua: navigator.userAgent, cookie: document.cookie"
                b"});</script></body></html>"
            )

        def log_message(self, *_a: object) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    origin_url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:

        async def _seed_148() -> None:
            async with ChromeEngine(
                prof_dir,
                platform="macos",
                version=PINNED_148_VERSION,
                executable=staged_148_exe,
                headless=True,
                geoip=False,
            ) as ctx:
                pg = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await pg.goto(f"{origin_url}/seed", wait_until="domcontentloaded")
                await pg.evaluate(
                    "() => { document.cookie = 'staged148_tok=keep_me; path=/; max-age=3600'; }"
                )

        asyncio.run(_seed_148())

        res = cores.backup_and_apply(
            pm,
            BrowserLauncher(),
            "staged_148_prof",
            "chrome",
            FURY_158_VERSION,
            confirm_backup=True,
            confirm_apply=True,
        )
        assert res["applied"] is True
        backup_zip = Path(res["backup_path"])
        recovery = json.loads((backup_zip.parent / "recovery.json").read_text("utf-8"))
        assert recovery["previous_core"] == PINNED_148_VERSION
        assert recovery["previous_binding"] is None
        assert recovery["previous_executable"] == str(staged_148_exe)

        # Simulate restore back to null binding and launch via real chrome_engine.runner subprocess
        # with ONLY staged 148 present (no active 148).
        shutil.rmtree(prof_dir)
        prof_dir.mkdir(parents=True)
        with zipfile.ZipFile(backup_zip) as zf:
            for member in zf.infolist():
                if not member.filename.startswith("data/") or member.is_dir():
                    continue
                rel = Path(member.filename.removeprefix("data/"))
                target = prof_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(member.filename))
        pm.profiles["staged_148_prof"].core_version = None
        pm.save_profiles(strict=True)

        runner_env = os.environ.copy()
        runner_env.update(
            {
                "FOXPROFILE_IGNORE_DOTENV": "1",
                "FOXPROFILE_DATA_DIR": str(data_dir),
                "FOXPROFILE_PROFILES_FILE": str(profiles_file),
                "FOXPROFILE_CORE_HOME": str(staging_home),
                "FOXPROFILE_CORE_BACKUP_HOME": str(backup_home),
                "FOXPROFILE_CHROME_HOME": str(active_chrome_home),
                "FOXPROFILE_LOG_DIR": str(tmp_path / "runner_logs"),
                "FOXPROFILE_HEADLESS": "true",
                "FOXPROFILE_RESTORE_TABS": "false",
            }
        )

        proc = subprocess.Popen(
            [sys.executable, "-m", "chrome_engine.runner", "staged_148_prof", "None", "macos"],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=runner_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        lines: list[str] = []
        try:
            deadline = time.monotonic() + 30.0
            assert proc.stdout is not None
            while time.monotonic() < deadline and "BROWSER_STARTED" not in lines:
                line = proc.stdout.readline()
                if not line:
                    break
                lines.append(line.strip())
            assert "BROWSER_STARTED" in lines, lines
            ctrl_line = next(ln for ln in lines if ln.startswith("CONTROL:"))
            _, port_s, ctrl_token = ctrl_line.split(":", 2)
            req = urllib.request.Request(
                f"http://127.0.0.1:{port_s}/action",
                data=json.dumps(
                    {"action": "navigate", "params": {"url": f"{origin_url}/verify"}}
                ).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Control-Token": ctrl_token},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                assert json.loads(resp.read().decode("utf-8"))["ok"] is True
            req_txt = urllib.request.Request(
                f"http://127.0.0.1:{port_s}/action",
                data=json.dumps({"action": "text", "params": {"selector": "#out"}}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Control-Token": ctrl_token},
                method="POST",
            )
            with urllib.request.urlopen(req_txt, timeout=15) as resp:
                txt_res = json.loads(resp.read().decode("utf-8"))
            state = json.loads(txt_res["result"]["text"])
            assert "Chrome/148." in state["ua"], state
            assert "staged148_tok=keep_me" in state["cookie"], state
            proc.terminate()
            proc.wait(timeout=15)
            assert proc.returncode == 0, lines
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
    finally:
        monkeypatch.setattr(fetch, "installed_executable", orig_installed)
        srv.shutdown()
        srv.server_close()


def test_fury_158_historical_148_default_plus_158_profile1_v11_unbound_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from chrome_engine import fury as fury_mod
    from chrome_engine import release as release_mod

    baseline_148_exe = _resolve_148_exe()
    if baseline_148_exe is None:
        pytest.skip(f"Baseline 148 core missing: {_SCRATCH_148_EXE} / {PINNED_148_EXE}")
    fury_exe = _stage_pinned_fury(tmp_path, monkeypatch)

    # Expose BOTH real pinned 148 and Fury 158 through active cache for unbound ChromeEngine.
    monkeypatch.setattr(
        fetch,
        "installed_executable",
        lambda ver=None: (
            baseline_148_exe
            if ver == PINNED_148_VERSION
            else (fury_exe if (ver or FURY_158_VERSION) == FURY_158_VERSION else None)
        ),
    )

    class _CookieHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            if self.path == "/set-v11":
                self.send_header("Set-Cookie", "fury_tok=hist_v11; Path=/; Max-Age=3600")
            elif self.path == "/set-v10":
                self.send_header("Set-Cookie", "def_tok=hist_v10; Path=/; Max-Age=3600")
            self.end_headers()
            self.wfile.write(
                b"<!doctype html><html><body><pre id='c'></pre>"
                b"<script>document.getElementById('c').textContent=document.cookie;</script>"
                b"</body></html>"
            )

        def log_message(self, *_a: object) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CookieHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"

    def _rows(db_path: Path) -> list[tuple[str, bytes]]:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            return [
                (n, bytes(p))
                for n, p in con.execute(
                    "SELECT name, substr(encrypted_value, 1, 3) FROM cookies ORDER BY name"
                ).fetchall()
            ]
        finally:
            con.close()

    async def _exercise() -> None:
        from chrome_engine.engine import EngineError

        hist_src = tmp_path / "hist_src"
        # 1. Seed Default in real pinned 148.
        async with ChromeEngine(
            hist_src,
            platform="macos",
            version=PINNED_148_VERSION,
            executable=baseline_148_exe,
            headless=True,
            geoip=False,
        ) as ctx:
            pg = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await pg.goto(f"{url}/")

        # 2. Reopen same dir in pre-fix Fury 158 on Profile 1 and write a persistent v11 cookie.
        orig_build = engine_mod.build_fury_args
        monkeypatch.setattr(
            engine_mod,
            "build_fury_args",
            lambda *a, **kw: orig_build(*a, **{**kw, "disable_keychain_udir_protection": False}),
        )
        try:
            async with ChromeEngine(
                hist_src,
                platform="macos",
                version=FURY_158_VERSION,
                executable=fury_exe,
                headless=True,
                geoip=False,
                extra_args=("--profile-directory=Profile 1",),
            ) as ctx:
                pg = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await pg.goto(f"{url}/set-v11")
                await pg.goto(f"{url}/get")
                assert "fury_tok=hist_v11" in await pg.locator("#c").inner_text()
        finally:
            monkeypatch.setattr(engine_mod, "build_fury_args", orig_build)

        assert (hist_src / "Last Version").read_text("utf-8").strip() == FURY_158_VERSION
        assert (
            json.loads((hist_src / "Local State").read_text("utf-8"))["profile"]["last_used"]
            == "Profile 1"
        )
        assert (
            json.loads((hist_src / "Default" / "Preferences").read_text("utf-8"))["extensions"][
                "last_chrome_version"
            ]
            == PINNED_148_VERSION
        )
        assert (
            json.loads((hist_src / "Profile 1" / "Preferences").read_text("utf-8"))["extensions"][
                "last_chrome_version"
            ]
            == FURY_158_VERSION
        )
        assert _rows(hist_src / "Profile 1" / "Cookies") == [("fury_tok", b"v11")]
        assert release_mod.infer_unbound_chrome_version(hist_src) == FURY_158_VERSION

        # 3. Unbound launch without --profile-directory chooses Fury 158 and preserves v11 cookie.
        hist_reopen = tmp_path / "hist_reopen"
        shutil.copytree(hist_src, hist_reopen)
        eng_unbound = ChromeEngine(hist_reopen, platform="macos", headless=True, geoip=False)
        async with eng_unbound as ctx:
            assert eng_unbound._target_version() == FURY_158_VERSION
            assert not any(fury_mod.FURY_V10_KEYCHAIN_FEATURE in a for a in eng_unbound.args)
            pg = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await pg.goto(f"{url}/get")
            assert "fury_tok=hist_v11" in await pg.locator("#c").inner_text()
        assert _rows(hist_reopen / "Profile 1" / "Cookies") == [("fury_tok", b"v11")]

        # 3b. Codex §14.1: on mixed root=158, Default=148 (last_used), Profile 1=158 (v11),
        # split '--profile-directory' fails before any preference writes, while '--profile-directory=Profile 1'
        # opens real Fury 158 on Profile 1 and preserves its v11 cookie.
        hist_split = tmp_path / "hist_split"
        shutil.copytree(hist_src, hist_split)
        ls_path = hist_split / "Local State"
        ls_data = json.loads(ls_path.read_text("utf-8"))
        ls_data["profile"]["last_used"] = "Default"
        ls_path.write_text(json.dumps(ls_data), encoding="utf-8")
        default_prefs_bytes = (hist_split / "Default" / "Preferences").read_bytes()
        split_before = {p: p.read_bytes() for p in hist_split.rglob("*") if p.is_file()}

        for bad_args in (
            ("--profile-directory", "Profile 1"),
            ("--profile-directory=Profile 1", "-profile-directory=Default"),
        ):
            eng_split = ChromeEngine(
                hist_split,
                platform="macos",
                headless=True,
                geoip=False,
                extra_args=bad_args,
            )
            with pytest.raises(EngineError, match="--profile-directory=<name>"):
                await eng_split.start()
            assert (hist_split / "Default" / "Preferences").read_bytes() == default_prefs_bytes
            assert {p: p.read_bytes() for p in hist_split.rglob("*") if p.is_file()} == split_before

        # Codex §16.1: single-dash alone with last_used="Profile 1" also rejects before any writes.
        hist_single = tmp_path / "hist_single_dash"
        shutil.copytree(hist_src, hist_single)
        single_before = {p: p.read_bytes() for p in hist_single.rglob("*") if p.is_file()}
        eng_single = ChromeEngine(
            hist_single,
            platform="macos",
            headless=True,
            geoip=False,
            extra_args=("-profile-directory=Default",),
        )
        with pytest.raises(EngineError, match="--profile-directory=<name>"):
            await eng_single.start()
        assert {p: p.read_bytes() for p in hist_single.rglob("*") if p.is_file()} == single_before

        # Codex §18.1 #1: end-of-options '--' terminator rejects before any profile/persona writes.
        for term_args in (("--",), ("--", "--profile-directory=Profile 1")):
            eng_term = ChromeEngine(
                hist_split,
                platform="macos",
                headless=True,
                geoip=False,
                locale="vi-VN",
                extra_args=term_args,
            )
            with pytest.raises(EngineError, match="argument terminator"):
                await eng_term.start()
            assert (hist_split / "Default" / "Preferences").read_bytes() == default_prefs_bytes
            assert {p: p.read_bytes() for p in hist_split.rglob("*") if p.is_file()} == split_before

        # Codex §18.1 #2: forbidden v11 feature switch rejects before persisting persona locale/file.
        from chrome_engine import persona as personas_mod

        hist_v11_saved = tmp_path / "hist_v11_saved_persona"
        shutil.copytree(hist_src, hist_v11_saved)
        personas_mod.load_or_create(hist_v11_saved, "macos", locale="en-US")
        v11_saved_before = {p: p.read_bytes() for p in hist_v11_saved.rglob("*") if p.is_file()}
        eng_v11_saved = ChromeEngine(
            hist_v11_saved,
            platform="macos",
            version=FURY_158_VERSION,
            executable=fury_exe,
            headless=True,
            geoip=False,
            locale="vi-VN",
            extra_args=(f"-disable-features={fury_mod.FURY_V10_KEYCHAIN_FEATURE}",),
        )
        with pytest.raises(EngineError, match="v11 cookie profile"):
            await eng_v11_saved.start()
        assert {p: p.read_bytes() for p in hist_v11_saved.rglob("*") if p.is_file()} == (
            v11_saved_before
        )
        assert (
            json.loads((hist_v11_saved / "chrome_persona.json").read_text("utf-8"))["locale"]
            == "en-US"
        )

        hist_v11_no_persona = tmp_path / "hist_v11_no_persona"
        shutil.copytree(hist_src, hist_v11_no_persona)
        (hist_v11_no_persona / "chrome_persona.json").unlink(missing_ok=True)
        v11_no_persona_before = {
            p: p.read_bytes() for p in hist_v11_no_persona.rglob("*") if p.is_file()
        }
        eng_v11_no_persona = ChromeEngine(
            hist_v11_no_persona,
            platform="macos",
            version=FURY_158_VERSION,
            executable=fury_exe,
            headless=True,
            geoip=False,
            locale="vi-VN",
            extra_args=(f"-disable-features={fury_mod.FURY_V10_KEYCHAIN_FEATURE}",),
        )
        with pytest.raises(EngineError, match="v11 cookie profile"):
            await eng_v11_no_persona.start()
        assert not (hist_v11_no_persona / "chrome_persona.json").exists()
        assert {p: p.read_bytes() for p in hist_v11_no_persona.rglob("*") if p.is_file()} == (
            v11_no_persona_before
        )

        # Codex §20.1 (P1): outer-whitespace CLI tokens reject before profile/persona writes.
        hist_padded = tmp_path / "hist_padded"
        shutil.copytree(hist_src, hist_padded)
        (hist_padded / "chrome_persona.json").unlink(missing_ok=True)
        (hist_padded / "Profile 1 ").mkdir(parents=True)
        shutil.copy2(
            hist_padded / "Profile 1" / "Preferences",
            hist_padded / "Profile 1 " / "Preferences",
        )
        (hist_padded / "Profile 1" / "Preferences").write_text(
            json.dumps({"extensions": {"last_chrome_version": PINNED_148_VERSION}}),
            encoding="utf-8",
        )
        padded_ls_path = hist_padded / "Local State"
        padded_ls = json.loads(padded_ls_path.read_text("utf-8"))
        padded_ls["profile"]["last_used"] = "Default"
        padded_ls_path.write_text(json.dumps(padded_ls), encoding="utf-8")
        padded_before = {p: p.read_bytes() for p in hist_padded.rglob("*") if p.is_file()}

        for target_dir, before_map in ((hist_split, split_before), (hist_padded, padded_before)):
            for padded_args in (
                (" -- ",),
                (" -- ", "--profile-directory=Profile 1"),
                ("--profile-directory=Profile 1 ",),
                (" --profile-directory=Profile 1",),
            ):
                eng_padded = ChromeEngine(
                    target_dir,
                    platform="macos",
                    headless=True,
                    geoip=False,
                    locale="vi-VN",
                    extra_args=padded_args,
                )
                with pytest.raises(EngineError, match="outer whitespace"):
                    await eng_padded.start()
                assert {p: p.read_bytes() for p in target_dir.rglob("*") if p.is_file()} == (
                    before_map
                )
        assert not (hist_padded / "chrome_persona.json").exists()

        eng_eq = ChromeEngine(
            hist_split,
            platform="macos",
            headless=True,
            geoip=False,
            extra_args=("--profile-directory=Profile 1",),
        )
        async with eng_eq as ctx:
            assert eng_eq._target_version() == FURY_158_VERSION
            pg = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await pg.goto("chrome://version")
            profile_path_text = await pg.locator("#profile_path").inner_text()
            assert profile_path_text.strip().endswith("/Profile 1")
            await pg.goto(f"{url}/get")
            assert "fury_tok=hist_v11" in await pg.locator("#c").inner_text()
        assert _rows(hist_split / "Profile 1" / "Cookies") == [("fury_tok", b"v11")]
        assert (
            json.loads((hist_split / "Default" / "Preferences").read_text("utf-8"))["extensions"][
                "last_chrome_version"
            ]
            == PINNED_148_VERSION
        )

        # 4. Unbound launch explicitly targeting stale Default fails closed BEFORE browser writes.
        hist_def = tmp_path / "hist_def"
        shutil.copytree(hist_src, hist_def)
        eng_def = ChromeEngine(
            hist_def,
            platform="macos",
            headless=True,
            geoip=False,
            extra_args=("--profile-directory=Default",),
        )
        with pytest.raises(EngineError, match="Conflicting Chromium version provenance"):
            await eng_def.start()
        assert _rows(hist_def / "Profile 1" / "Cookies") == [("fury_tok", b"v11")]

        # 5. Adding a real v10 cookie in Default fails closed BEFORE Playwright startup, keeping both rows.
        hist_mixed = tmp_path / "hist_mixed"
        shutil.copytree(hist_src, hist_mixed)
        async with ChromeEngine(
            hist_mixed,
            platform="macos",
            version=PINNED_148_VERSION,
            executable=baseline_148_exe,
            headless=True,
            geoip=False,
            extra_args=("--profile-directory=Default",),
        ) as ctx:
            pg = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await pg.goto(f"{url}/set-v10")
        assert _rows(hist_mixed / "Default" / "Cookies") == [("def_tok", b"v10")]

        eng_mixed_unbound = ChromeEngine(hist_mixed, platform="macos", headless=True, geoip=False)
        with pytest.raises(EngineError, match="Conflicting Chromium version provenance"):
            await eng_mixed_unbound.start()
        eng_mixed_fury = ChromeEngine(
            hist_mixed,
            platform="macos",
            version=FURY_158_VERSION,
            executable=fury_exe,
            headless=True,
            geoip=False,
        )
        with pytest.raises(EngineError, match="mixes v10 and v11"):
            await eng_mixed_fury.start()
        assert _rows(hist_mixed / "Default" / "Cookies") == [("def_tok", b"v10")]
        assert _rows(hist_mixed / "Profile 1" / "Cookies") == [("fury_tok", b"v11")]

    try:
        asyncio.run(_exercise())
    finally:
        srv.shutdown()
        srv.server_close()


def test_fury_158_staging_only_148_unbound_protected_across_prune_and_runner_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from chrome_engine import release as release_mod

    baseline_148_exe = _resolve_148_exe()
    if baseline_148_exe is None:
        pytest.skip(f"Baseline 148 core missing: {_SCRATCH_148_EXE} / {PINNED_148_EXE}")
    fury_exe = _stage_pinned_fury(tmp_path, monkeypatch)

    data_dir = tmp_path / "data"
    profiles_file = tmp_path / "profiles.json"
    active_chrome_home = tmp_path / "active_chrome"
    staging_home = cores.staging_home()
    backup_home = cores.backup_home()
    data_dir.mkdir()
    active_chrome_home.mkdir()
    staging_chrome = staging_home / "chrome"
    staging_chrome.mkdir(parents=True, exist_ok=True)

    staged_148_ver_dir = staging_chrome / PINNED_148_VERSION
    shutil.copytree(baseline_148_exe.parents[3], staged_148_ver_dir, symlinks=True)
    staged_148_exe = staged_148_ver_dir / "Chromium.app" / "Contents" / "MacOS" / "Chromium"
    rel_148 = release_mod.get_release(PINNED_148_VERSION)
    asset_148 = rel_148.asset_for("macos")
    (staged_148_ver_dir / fetch.MARKER).write_text(
        json.dumps(
            {
                "version": PINNED_148_VERSION,
                "sha256": asset_148.sha256,
                "executable": asset_148.executable,
            }
        ),
        encoding="utf-8",
    )
    unused_dir = staging_chrome / "999.0.0.4"
    unused_dir.mkdir()
    (unused_dir / "chrome").write_bytes(b"unused-core")

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(manager, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setenv("FOXPROFILE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("FOXPROFILE_PROFILES_FILE", str(profiles_file))
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", str(active_chrome_home))

    orig_installed = fetch.installed_executable
    monkeypatch.setattr(
        fetch,
        "installed_executable",
        lambda ver=None, *_a, **_kw: (
            fury_exe if (ver or FURY_158_VERSION) == FURY_158_VERSION else None
        ),
    )

    pm = manager.ProfileManager()
    assert pm.add_profile("staged_148_prune", "", "macos", engine="chrome")
    prof_dir = data_dir / "staged_148_prune"

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                b'<!doctype html><html><body><pre id="out"></pre><script>'
                b"document.getElementById('out').textContent = JSON.stringify({"
                b"ua: navigator.userAgent, cookie: document.cookie"
                b"});</script></body></html>"
            )

        def log_message(self, *_a: object) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    origin_url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:

        async def _seed_148() -> None:
            async with ChromeEngine(
                prof_dir,
                platform="macos",
                version=PINNED_148_VERSION,
                executable=staged_148_exe,
                headless=True,
                geoip=False,
            ) as ctx:
                pg = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await pg.goto(f"{origin_url}/seed", wait_until="domcontentloaded")
                await pg.evaluate(
                    "() => { document.cookie = 'prune_148_tok=still_here; path=/; max-age=3600'; }"
                )

        asyncio.run(_seed_148())

        # No backup exists; staged-only 148 MUST survive prune while unbound staged 158 and 999.0.0.4 are removed.
        assert not backup_home.exists() or not any(backup_home.glob("core-*"))
        pruned = cores.prune_unused(pm, BrowserLauncher(), confirm_prune=True)
        assert set(pruned["removed_cores"]) == {"chrome:158.0.8127.89", "chrome:999.0.0.4"}
        assert staged_148_exe.is_file()

        runner_env = os.environ.copy()
        runner_env.update(
            {
                "FOXPROFILE_IGNORE_DOTENV": "1",
                "FOXPROFILE_DATA_DIR": str(data_dir),
                "FOXPROFILE_PROFILES_FILE": str(profiles_file),
                "FOXPROFILE_CORE_HOME": str(staging_home),
                "FOXPROFILE_CORE_BACKUP_HOME": str(backup_home),
                "FOXPROFILE_CHROME_HOME": str(active_chrome_home),
                "FOXPROFILE_LOG_DIR": str(tmp_path / "runner_logs"),
                "FOXPROFILE_HEADLESS": "true",
                "FOXPROFILE_RESTORE_TABS": "false",
            }
        )
        proc = subprocess.Popen(
            [sys.executable, "-m", "chrome_engine.runner", "staged_148_prune", "None", "macos"],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=runner_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        lines: list[str] = []
        try:
            deadline = time.monotonic() + 30.0
            assert proc.stdout is not None
            while time.monotonic() < deadline and "BROWSER_STARTED" not in lines:
                line = proc.stdout.readline()
                if not line:
                    break
                lines.append(line.strip())
            assert "BROWSER_STARTED" in lines, lines
            ctrl_line = next(ln for ln in lines if ln.startswith("CONTROL:"))
            _, port_s, ctrl_token = ctrl_line.split(":", 2)
            req = urllib.request.Request(
                f"http://127.0.0.1:{port_s}/action",
                data=json.dumps(
                    {"action": "navigate", "params": {"url": f"{origin_url}/verify"}}
                ).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Control-Token": ctrl_token},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                assert json.loads(resp.read().decode("utf-8"))["ok"] is True
            req_txt = urllib.request.Request(
                f"http://127.0.0.1:{port_s}/action",
                data=json.dumps({"action": "text", "params": {"selector": "#out"}}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Control-Token": ctrl_token},
                method="POST",
            )
            with urllib.request.urlopen(req_txt, timeout=15) as resp:
                txt_res = json.loads(resp.read().decode("utf-8"))
            state = json.loads(txt_res["result"]["text"])
            assert "Chrome/148." in state["ua"], state
            assert "prune_148_tok=still_here" in state["cookie"], state
            proc.terminate()
            proc.wait(timeout=15)
            assert proc.returncode == 0, lines
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
    finally:
        monkeypatch.setattr(fetch, "installed_executable", orig_installed)
        srv.shutdown()
        srv.server_close()
