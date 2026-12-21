"""Wave 3 live Windows verification suite for Fury 159 (Chromium 159.0.8154.59).

Run manually or from Devin Windows Devbox VM:
    RONC_LIVE_WINDOWS_FURY=1 pytest tests/test_fury_windows_live.py -v -s
"""

from __future__ import annotations

import asyncio
import functools
import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from chrome_engine import fetch, fury
from chrome_engine import persona as personas
from chrome_engine.engine import ChromeEngine
from chrome_engine.release import FURY_159_VERSION, FURY_159_WINDOWS_BUNDLE_SHA256, get_release

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or os.getenv("RONC_LIVE_WINDOWS_FURY") != "1",
    reason="Live Windows Fury 159 verification; run on Windows VM with RONC_LIVE_WINDOWS_FURY=1",
)

_PROBE_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Fury 159 Windows Probe</title></head>
<body>
<script>
async function collectRealm(label) {
  let uaData = null;
  if (navigator.userAgentData && navigator.userAgentData.getHighEntropyValues) {
    uaData = await navigator.userAgentData.getHighEntropyValues([
      "architecture", "bitness", "model", "platform", "platformVersion",
      "fullVersionList", "wow64", "formFactors"
    ]);
  }
  let glVendor = null, glRenderer = null;
  try {
    const canvas = document.createElement("canvas");
    const gl = canvas.getContext("webgl2") || canvas.getContext("webgl");
    if (gl) {
      const dbg = gl.getExtension("WEBGL_debug_renderer_info");
      if (dbg) {
        glVendor = gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL);
        glRenderer = gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL);
      }
    }
  } catch (e) {}
  return {
    label,
    platform: navigator.platform,
    hardwareConcurrency: navigator.hardwareConcurrency,
    deviceMemory: navigator.deviceMemory,
    userAgent: navigator.userAgent,
    uaData,
    screen: {
      width: screen.width,
      height: screen.height,
      availWidth: screen.availWidth,
      availHeight: screen.availHeight,
      availTop: screen.availTop,
      colorDepth: screen.colorDepth,
      dpr: window.devicePixelRatio,
    },
    glVendor,
    glRenderer,
  };
}
window.__collectAll = async () => {
  const main = await collectRealm("main");
  const iframe = document.createElement("iframe");
  iframe.src = "/iframe.html";
  document.body.appendChild(iframe);
  const iframeData = await new Promise((resolve) => {
    window.addEventListener("message", (ev) => {
      if (ev.data && ev.data.label === "iframe") resolve(ev.data);
    }, { once: true });
  });
  const dedicatedData = await new Promise((resolve) => {
    const w = new Worker("/worker.js");
    w.onmessage = (ev) => { w.terminate(); resolve(ev.data); };
  });
  const sharedData = await new Promise((resolve) => {
    const sw = new SharedWorker("/shared_worker.js");
    sw.port.onmessage = (ev) => resolve(ev.data);
    sw.port.start();
  });
  const fontChecks = (() => {
    const canvas = document.createElement("canvas");
    const ctx = canvas.getContext("2d");
    const sample = "mmmmmmmmmmlliWWWM0123456789@#%&";
    const bases = ["monospace", "sans-serif", "serif"];
    const measure = (fontSpec) => {
      ctx.font = fontSpec;
      const m = ctx.measureText(sample);
      return [
        m.width,
        m.actualBoundingBoxAscent || 0,
        m.actualBoundingBoxDescent || 0,
      ];
    };
    const baseMetrics = Object.fromEntries(bases.map((b) => [b, measure(`72px ${b}`)]));
    const isInstalled = (name) => {
      for (const base of bases) {
        const cur = measure(`72px "${name}", ${base}`);
        const ref = baseMetrics[base];
        if (
          Math.abs(cur[0] - ref[0]) > 0.5 ||
          Math.abs(cur[1] - ref[1]) > 0.5 ||
          Math.abs(cur[2] - ref[2]) > 0.5
        ) {
          return true;
        }
      }
      return false;
    };
    const out = {};
    for (const name of ["Segoe UI", "Segoe UI Variable", "Calibri", "Helvetica Neue", "PingFang SC"]) {
      out[name] = isInstalled(name);
    }
    return out;
  })();
  return { main, iframe: iframeData, worker: dedicatedData, sharedWorker: sharedData, fontChecks };
};
</script>
</body>
</html>
"""

_IFRAME_HTML = """<!doctype html>
<html><body><script>
(async () => {
  let glVendor = null, glRenderer = null;
  try {
    const c = document.createElement("canvas");
    const gl = c.getContext("webgl2") || c.getContext("webgl");
    const dbg = gl && gl.getExtension("WEBGL_debug_renderer_info");
    if (dbg) {
      glVendor = gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL);
      glRenderer = gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL);
    }
  } catch (e) {}
  let uaData = null;
  if (navigator.userAgentData && navigator.userAgentData.getHighEntropyValues) {
    uaData = await navigator.userAgentData.getHighEntropyValues(["platform", "platformVersion", "architecture"]);
  }
  parent.postMessage({
    label: "iframe",
    platform: navigator.platform,
    hardwareConcurrency: navigator.hardwareConcurrency,
    deviceMemory: navigator.deviceMemory,
    uaData,
    glVendor,
    glRenderer,
  }, "*");
})();
</script></body></html>
"""

_WORKER_JS = """
(async () => {
  let uaData = null;
  if (self.navigator.userAgentData && self.navigator.userAgentData.getHighEntropyValues) {
    uaData = await self.navigator.userAgentData.getHighEntropyValues(["platform", "platformVersion", "architecture"]);
  }
  let glVendor = null, glRenderer = null;
  try {
    const c = new OffscreenCanvas(16, 16);
    const gl = c.getContext("webgl2") || c.getContext("webgl");
    const dbg = gl && gl.getExtension("WEBGL_debug_renderer_info");
    if (dbg) {
      glVendor = gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL);
      glRenderer = gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL);
    }
  } catch (e) {}
  self.postMessage({
    label: "worker",
    platform: self.navigator.platform,
    hardwareConcurrency: self.navigator.hardwareConcurrency,
    deviceMemory: self.navigator.deviceMemory,
    uaData,
    glVendor,
    glRenderer,
  });
})();
"""

_SHARED_WORKER_JS = """
onconnect = (event) => {
  const port = event.ports[0];
  (async () => {
    let uaData = null;
    if (self.navigator.userAgentData && self.navigator.userAgentData.getHighEntropyValues) {
      uaData = await self.navigator.userAgentData.getHighEntropyValues(["platform", "platformVersion", "architecture"]);
    }
    port.postMessage({
      label: "sharedWorker",
      platform: self.navigator.platform,
      hardwareConcurrency: self.navigator.hardwareConcurrency,
      deviceMemory: self.navigator.deviceMemory,
      uaData,
    });
  })();
};
"""


class _ProbeHandler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.startswith("/iframe.html"):
            body, ctype = _IFRAME_HTML.encode("utf-8"), "text/html; charset=utf-8"
        elif self.path.startswith("/worker.js"):
            body, ctype = _WORKER_JS.encode("utf-8"), "application/javascript"
        elif self.path.startswith("/shared_worker.js"):
            body, ctype = _SHARED_WORKER_JS.encode("utf-8"), "application/javascript"
        elif self.path.startswith("/cookie-set"):
            self.send_response(200)
            self.send_header("Set-Cookie", "ronc_win_probe=persisted_ok; Path=/; Max-Age=86400")
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"cookie-set")
            return
        elif self.path.startswith("/cookie-get"):
            raw = self.headers.get("Cookie", "")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"cookie": raw}).encode("utf-8"))
            return
        else:
            body, ctype = _PROBE_HTML.encode("utf-8"), "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


def _start_probe_server() -> tuple[http.server.ThreadingHTTPServer, str]:
    handler = functools.partial(_ProbeHandler)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    host, port = srv.server_address
    return srv, f"http://{host}:{port}"


def _host_has_font_prefix(prefix: str) -> bool:
    fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    if not fonts_dir.is_dir():
        return False
    low = prefix.lower()
    return any(p.name.lower().startswith(low) for p in fonts_dir.iterdir())


def _win32_process_cmdlines(pid: int) -> list[str]:
    script = (
        f'Get-CimInstance Win32_Process -Filter "ProcessId={int(pid)}" '
        "| Select-Object -ExpandProperty CommandLine"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


@pytest.fixture(scope="module")
def installed_fury_159(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = tmp_path_factory.mktemp("fury159-win")
    exe = fetch.install(FURY_159_VERSION, home=cache_dir)
    digest = fury.verify_release_executable(get_release(FURY_159_VERSION), exe, host="windows-x64")
    assert digest == FURY_159_WINDOWS_BUNDLE_SHA256
    return exe


def test_live_windows_fury_159_install_and_bundle_digest(installed_fury_159: Path):
    assert installed_fury_159.is_file()
    assert installed_fury_159.name.lower() == "chrome.exe"
    assert installed_fury_159.parent.name.lower() == "fury"


def test_live_windows_fury_159_four_realm_spoofing_and_zero_cmdline_leak(
    installed_fury_159: Path, tmp_path: Path
):
    srv, origin = _start_probe_server()
    try:
        cases = [
            # slot 0 (NVIDIA RTX 4060, Win 11 24H2)
            (
                personas.Persona(
                    seed=3 * 13,
                    platform="windows",
                    platform_version="19.0.0",
                    hardware_concurrency=12,
                    screen_width=1920,
                    screen_height=1080,
                    avail_top=0,
                    avail_height=1032,
                    device_scale_factor=1.0,
                    color_depth=24,
                    color_gamut="srgb",
                    is_internal_display=False,
                    color_scheme="dark",
                ),
                "NVIDIA GeForce RTX 4060",
            ),
            # slot 1 (Intel Iris Xe, Win 10)
            (
                personas.Persona(
                    seed=3 * 13 + 27,
                    platform="windows",
                    platform_version="10.0.0",
                    hardware_concurrency=8,
                    screen_width=1536,
                    screen_height=864,
                    avail_top=0,
                    avail_height=824,
                    device_scale_factor=1.25,
                    color_depth=24,
                    color_gamut="srgb",
                    is_internal_display=True,
                    color_scheme="light",
                ),
                "Intel(R) Iris(R) Xe Graphics",
            ),
            # slot 5 (AMD Radeon RX 6600, Win 11)
            (
                personas.Persona(
                    seed=3 * 13 + 18,
                    platform="windows",
                    platform_version="19.0.0",
                    hardware_concurrency=12,
                    screen_width=2560,
                    screen_height=1440,
                    avail_top=0,
                    avail_height=1392,
                    device_scale_factor=1.0,
                    color_depth=24,
                    color_gamut="srgb",
                    is_internal_display=False,
                    color_scheme="dark",
                ),
                "AMD Radeon RX 6600",
            ),
        ]
        for idx, (persona, expected_gpu) in enumerate(cases):
            slot = personas.windows_slot_for_seed(persona.seed)
            assert expected_gpu in slot.webgl_renderer
            prof_dir = tmp_path / f"slot-{idx}"

            async def _run(
                prof_dir: Path = prof_dir,
                persona: personas.Persona = persona,
                expected_gpu: str = expected_gpu,
            ):
                eng = ChromeEngine(
                    prof_dir,
                    platform="windows",
                    persona=persona,
                    version=FURY_159_VERSION,
                    executable=installed_fury_159,
                    headless=True,
                    geoip=False,
                    control=True,
                )
                ctx = await eng.start()
                try:
                    assert eng._cdp_browser_proc is not None
                    cmdlines = _win32_process_cmdlines(eng._cdp_browser_proc.pid)
                    assert cmdlines, "Expected live Windows Fury command line"
                    joined = " ".join(cmdlines)
                    assert "--fury-fp-file-handle=" in joined
                    assert "--do-not-de-elevate" in joined
                    assert "webglParams" not in joined
                    assert "--use-mock-keychain" not in joined
                    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                    await page.goto(f"{origin}/", wait_until="load")
                    report = await page.evaluate("() => window.__collectAll()")
                    for realm_name in ("main", "iframe", "worker", "sharedWorker"):
                        realm = report[realm_name]
                        assert realm["platform"] == "Win32", (realm_name, realm)
                        assert realm["hardwareConcurrency"] == persona.hardware_concurrency
                        assert realm["deviceMemory"] == 8
                        assert realm["uaData"]["platform"] == "Windows"
                        assert realm["uaData"]["platformVersion"] == persona.platform_version
                    for gl_realm in ("main", "iframe", "worker"):
                        assert expected_gpu in (report[gl_realm]["glRenderer"] or "")
                    scr = report["main"]["screen"]
                    assert scr["width"] == persona.screen_width
                    assert scr["height"] == persona.screen_height
                    assert scr["availHeight"] == persona.avail_height
                    assert scr["availTop"] == 0
                    assert scr["dpr"] == persona.device_scale_factor
                    assert report["fontChecks"]["Segoe UI"] is True, report["fontChecks"]
                    if _host_has_font_prefix("calibri"):
                        assert report["fontChecks"]["Calibri"] is True, report["fontChecks"]
                    assert report["fontChecks"]["Helvetica Neue"] is False, report["fontChecks"]
                    assert report["fontChecks"]["PingFang SC"] is False, report["fontChecks"]
                    if persona.platform_version.startswith("10."):
                        assert report["fontChecks"]["Segoe UI Variable"] is False, report[
                            "fontChecks"
                        ]
                    elif _host_has_font_prefix("seguivar"):
                        assert report["fontChecks"]["Segoe UI Variable"] is True, report[
                            "fontChecks"
                        ]
                finally:
                    await eng.stop()

            asyncio.run(_run())
    finally:
        srv.shutdown()


def test_live_windows_fury_159_nocdp_wm_close_and_cookie_roundtrip(
    installed_fury_159: Path, tmp_path: Path
):
    srv, origin = _start_probe_server()
    try:
        prof_dir = tmp_path / "nocdp-prof"
        persona = personas.generate("windows", seed=39)

        async def _nocdp_round():
            eng = ChromeEngine(
                prof_dir,
                platform="windows",
                persona=persona,
                version=FURY_159_VERSION,
                executable=installed_fury_159,
                headless=False,
                geoip=False,
                control=False,
                startup_urls=(f"{origin}/cookie-set",),
            )
            await eng.start()
            try:
                assert eng.native_process is not None
                cmdlines = _win32_process_cmdlines(eng.native_process.pid)
                joined = " ".join(cmdlines)
                assert "--remote-debugging" not in joined
                assert "--fury-fp-file-handle=" in joined
                assert fury.has_visible_window(eng.native_process.pid) is True
                await asyncio.sleep(2.0)
            finally:
                await eng.stop()
            assert eng.native_stop_forced is False
            assert eng.native_exit_code == 0

        asyncio.run(_nocdp_round())
        assert fury.detect_cookie_key_mode(prof_dir) == "v10"

        async def _verify_cookie():
            eng = ChromeEngine(
                prof_dir,
                platform="windows",
                persona=persona,
                version=FURY_159_VERSION,
                executable=installed_fury_159,
                headless=True,
                geoip=False,
                control=True,
            )
            ctx = await eng.start()
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.goto(f"{origin}/cookie-get", wait_until="load")
                data = json.loads(await page.inner_text("body"))
                assert "ronc_win_probe=persisted_ok" in data["cookie"]
            finally:
                await eng.stop()

        asyncio.run(_verify_cookie())
    finally:
        srv.shutdown()


def test_live_windows_fury_159_widevine_staging_and_eme(installed_fury_159: Path, tmp_path: Path):
    src = fury.find_system_widevine_cdm(platform_dir="win_x64")
    if src is None:
        pytest.skip("Standard Google Chrome widevinecdm.dll not installed on this Windows host")
    prof_dir = tmp_path / "wv-prof"
    staged = fury.stage_widevine_into_profile(prof_dir, platform_dir="win_x64")
    assert staged is not None and staged.is_file()
    assert staged.name == "widevinecdm.dll"

    srv, origin = _start_probe_server()
    try:

        async def _check_eme():
            eng = ChromeEngine(
                prof_dir,
                platform="windows",
                persona=personas.generate("windows", seed=39),
                version=FURY_159_VERSION,
                executable=installed_fury_159,
                headless=True,
                geoip=False,
                control=True,
            )
            ctx = await eng.start()
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.goto(f"{origin}/", wait_until="load")
                ok = await page.evaluate(
                    """async () => {
                        try {
                          const access = await navigator.requestMediaKeySystemAccess(
                            'com.widevine.alpha',
                            [{ initDataTypes: ['cenc'], videoCapabilities: [{ contentType: 'video/mp4; codecs="avc1.42E01E"' }] }]
                          );
                          return access.keySystem === 'com.widevine.alpha';
                        } catch (e) {
                          return String(e);
                        }
                    }"""
                )
                assert ok is True, f"Widevine EME probe failed: {ok}"
            finally:
                await eng.stop()

        asyncio.run(_check_eme())
    finally:
        srv.shutdown()
