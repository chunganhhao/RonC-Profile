"""Cross-platform fingerprint leak audit for RonC Profile (macOS & Windows).

Runs real RonC Profile browser codepaths (Camoucat Firefox & Chrome/Fury) inside
an isolated TemporaryDirectory (never touching real profiles.json), executes a
local 4-realm consistency probe (Window, iframe, Dedicated Worker, Service Worker),
visits external fingerprint verification sites with screenshots, and evaluates
P0/P1/P2 leaks against the captured host hardware baseline.

Usage:
    # macOS host (runs Group B: mac->mac, Group D: mac->win, PR #85 DPR lifecycle):
    .venv/bin/python scripts/fp_audit.py --out ./fp_audit_macos

    # Windows host (runs Group A: win->win, Group C: win->mac):
    .venv\\Scripts\\python.exe scripts\\fp_audit.py --out .\\fp_audit_windows
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit, urlunsplit

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Import config first so .env (e.g. RONCPROFILE_CHROME_HOME) is loaded before resolver imports.
from chrome_engine import fetch as chrome_fetch  # noqa: E402
from chrome_engine import persona as chrome_persona  # noqa: E402
from chrome_engine import release as chrome_release  # noqa: E402
from chrome_engine.engine import ChromeEngine, EngineError, EngineNotInstalled  # noqa: E402
from src.core import config as app_config  # noqa: E402, F401
from src.services.browser import cores  # noqa: E402
from src.services.browser import runner as camou_runner  # noqa: E402
from src.services.browser import session as browser_session  # noqa: E402

WIN_SIG_FONTS = ("Segoe UI", "Calibri", "Cambria", "Consolas", "MS Gothic")
MAC_SIG_FONTS = ("SF Pro", "Helvetica Neue", "Menlo", "Apple Color Emoji", "Lucida Grande")
VM_GPU_MARKERS = (
    "swiftshader",
    "basic render driver",
    "llvmpipe",
    "hyper-v",
    "vmware",
    "virtualbox",
    "qemu",
    "red hat",
    "virtio",
)

EXTERNAL_SITES: tuple[tuple[str, str], ...] = (
    ("sannysoft", "https://bot.sannysoft.com/"),
    ("browserleaks_js", "https://browserleaks.com/javascript"),
    ("browserleaks_webgl", "https://browserleaks.com/webgl"),
    ("browserleaks_webrtc", "https://browserleaks.com/webrtc"),
    ("browserleaks_fonts", "https://browserleaks.com/fonts"),
    ("creepjs", "https://abrahamjuliot.github.io/creepjs/"),
    ("pixelscan", "https://pixelscan.net/fingerprint-check"),
    ("iphey", "https://iphey.com/"),
)
KEY_SITE_IDS = frozenset({"sannysoft", "browserleaks_js", "browserleaks_webgl", "creepjs"})

CHALLENGE_MARKERS = (
    "just a moment",
    "verify you are human",
    "checking your browser",
    "attention required! | cloudflare",
    "cf-turnstile",
    "hcaptcha",
    "recaptcha",
    "access denied",
)


def _redact_proxy(proxy: str | None) -> str | None:
    if not proxy:
        return None
    raw = proxy.strip()
    if not raw:
        return None
    # Scheme-less host:port:user:pass or [ipv6]:port:user:pass
    if "://" not in raw and "@" not in raw:
        m = re.fullmatch(r"(\[[^\]]+\]|[^:@/\s]+):(\d+):([^:@]+):(.+)", raw)
        if m:
            return f"{m.group(1)}:{m.group(2)}:***:***"
    try:
        has_scheme = "://" in raw
        parts = urlsplit(raw if has_scheme else f"http://{raw}")
        if "@" in parts.netloc:
            _, hostport = parts.netloc.rsplit("@", 1)
            if has_scheme:
                return urlunsplit(
                    (parts.scheme, f"***:***@{hostport}", parts.path, parts.query, "")
                )
            query = f"?{parts.query}" if parts.query else ""
            return f"***:***@{hostport}{parts.path}{query}"
    except ValueError:
        pass
    return re.sub(r"(://|^)[^/?#]*@", r"\1***:***@", raw)


def _sha256_if_exists(path: pathlib.Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _host_os_key() -> str:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    return "linux"


def collect_host_baseline() -> dict[str, Any]:
    host_os = _host_os_key()
    tz_name = ""
    with contextlib.suppress(Exception):
        tz_name = time.tzname[0]
        if hasattr(datetime.now().astimezone().tzinfo, "key"):
            tz_name = str(datetime.now().astimezone().tzinfo.key)  # type: ignore[union-attr]
    info: dict[str, Any] = {
        "host_os": host_os,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": sys.version.split()[0],
        "cpu_count": os.cpu_count(),
        "timezone": tz_name,
        "displays": [],
        "gpus": [],
        "captured_at": datetime.now(timezone.utc).isoformat(),
    }
    if host_os == "macos":
        with contextlib.suppress(Exception):
            out = subprocess.check_output(
                ["system_profiler", "SPDisplaysDataType", "-json"],
                text=True,
                timeout=15,
            )
            data = json.loads(out)
            for gpu in data.get("SPDisplaysDataType") or []:
                if model := gpu.get("sppci_model"):
                    info["gpus"].append(str(model))
                for disp in gpu.get("spdisplays_ndrvs") or []:
                    info["displays"].append(
                        {
                            "name": disp.get("_name"),
                            "pixels": disp.get("_spdisplays_pixels"),
                            "resolution": disp.get("_spdisplays_resolution"),
                            "retina": "Retina" in str(disp.get("spdisplays_display_type") or "")
                            or "Retina" in str(disp.get("_spdisplays_resolution") or ""),
                        }
                    )
    elif host_os == "windows":
        with contextlib.suppress(Exception):
            import ctypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            with contextlib.suppress(Exception):
                user32.SetProcessDPIAware()
            w = user32.GetSystemMetrics(0)
            h = user32.GetSystemMetrics(1)
            dpi = 96
            if hasattr(user32, "GetDpiForSystem"):
                dpi = int(user32.GetDpiForSystem() or 96)
            info["displays"].append(
                {"pixels": f"{w} x {h}", "dpi": dpi, "scale": round(dpi / 96.0, 2)}
            )
        with contextlib.suppress(Exception):
            ps = subprocess.check_output(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name",
                ],
                text=True,
                timeout=15,
            )
            info["gpus"] = [line.strip() for line in ps.splitlines() if line.strip()]
    return info


# ---------------------------------------------------------------------------
# Layer 1: Local 4-Realm Consistency Probe Server
# ---------------------------------------------------------------------------

_COMMON_JS_COLLECT = r"""
async function collectCommon(kind) {
  const out = {
    kind,
    userAgent: navigator.userAgent || null,
    platform: navigator.platform || null,
    oscpu: ('oscpu' in navigator) ? navigator.oscpu : null,
    vendor: ('vendor' in navigator) ? navigator.vendor : null,
    webdriver: Boolean(navigator.webdriver),
    languages: Array.isArray(navigator.languages) ? [...navigator.languages] : [],
    language: navigator.language || null,
    timezone: (() => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone; } catch (e) { return null; } })(),
    hardwareConcurrency: navigator.hardwareConcurrency ?? null,
    deviceMemory: navigator.deviceMemory ?? null,
    maxTouchPoints: navigator.maxTouchPoints ?? null,
    userAgentData: null,
    webgl: null,
    webgpu: null,
  };
  if (navigator.userAgentData) {
    out.userAgentData = {
      brands: navigator.userAgentData.brands || [],
      mobile: navigator.userAgentData.mobile,
      platform: navigator.userAgentData.platform,
    };
    try {
      out.userAgentData.highEntropy = await navigator.userAgentData.getHighEntropyValues([
        'architecture', 'bitness', 'model', 'platformVersion', 'uaFullVersion', 'fullVersionList', 'wow64'
      ]);
    } catch (e) {
      out.userAgentData.highEntropyError = String(e);
    }
  }
  try {
    const makeCanvas = () => (typeof OffscreenCanvas !== 'undefined')
      ? new OffscreenCanvas(64, 64)
      : (typeof document !== 'undefined' ? document.createElement('canvas') : null);
    const c1 = makeCanvas();
    if (c1) {
      const gl = c1.getContext('webgl') || c1.getContext('experimental-webgl');
      if (gl) {
        const dbg = gl.getExtension('WEBGL_debug_renderer_info');
        out.webgl = {
          vendor: gl.getParameter(gl.VENDOR),
          renderer: gl.getParameter(gl.RENDERER),
          unmaskedVendor: dbg ? gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL) : null,
          unmaskedRenderer: dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : null,
        };
      }
    }
    const c2 = makeCanvas();
    if (c2) {
      const gl2 = c2.getContext('webgl2');
      if (gl2) {
        const dbg2 = gl2.getExtension('WEBGL_debug_renderer_info');
        out.webgl = out.webgl || {};
        out.webgl.webgl2UnmaskedRenderer = dbg2 ? gl2.getParameter(dbg2.UNMASKED_RENDERER_WEBGL) : null;
      }
    }
  } catch (e) {
    out.webgl = { error: String(e) };
  }
  if (navigator.gpu && navigator.gpu.requestAdapter) {
    try {
      const adapter = await Promise.race([
        navigator.gpu.requestAdapter(),
        new Promise((res) => setTimeout(() => res(null), 1500)),
      ]);
      if (adapter) {
        const info = adapter.info || (adapter.requestAdapterInfo ? await adapter.requestAdapterInfo() : null);
        out.webgpu = info ? {
          vendor: info.vendor || null,
          architecture: info.architecture || null,
          device: info.device || null,
          description: info.description || null,
        } : { available: true };
      } else {
        out.webgpu = { available: false };
      }
    } catch (e) {
      out.webgpu = { error: String(e) };
    }
  }
  return out;
}
"""

_WORKER_JS = (
    _COMMON_JS_COLLECT
    + r"""
self.onmessage = async () => {
  try {
    self.postMessage(await collectCommon('dedicated_worker'));
  } catch (e) {
    self.postMessage({ kind: 'dedicated_worker', error: String(e) });
  }
};
"""
)

_SW_JS = (
    _COMMON_JS_COLLECT
    + r"""
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (ev) => ev.waitUntil(self.clients.claim()));
self.addEventListener('message', async (ev) => {
  let payload;
  try {
    payload = await collectCommon('service_worker');
  } catch (e) {
    payload = { kind: 'service_worker', error: String(e) };
  }
  if (ev.ports && ev.ports[0]) ev.ports[0].postMessage(payload);
});
"""
)

_IFRAME_HTML = f"""<!doctype html><html><body><script>
{_COMMON_JS_COLLECT}
(async () => {{
  const data = await collectCommon('iframe');
  data.devicePixelRatio = window.devicePixelRatio;
  data.screen = {{
    width: screen.width, height: screen.height,
    availWidth: screen.availWidth, availHeight: screen.availHeight,
    availTop: screen.availTop, availLeft: screen.availLeft,
    colorDepth: screen.colorDepth, pixelDepth: screen.pixelDepth,
  }};
  parent.postMessage({{ __ronc_iframe_probe: data }}, '*');
}})();
</script></body></html>"""

_PROBE_HTML = f"""<!doctype html><html><head><meta charset="utf-8"><title>RonC Probe</title></head><body>
<pre id="status">running</pre>
<script>
{_COMMON_JS_COLLECT}

function detectFonts() {{
  const baseFonts = ['monospace', 'sans-serif', 'serif'];
  const testStr = 'mmmmmmmmmmlli1WW@@';
  const canvas = document.createElement('canvas');
  canvas.width = 400; canvas.height = 60;
  const ctx = canvas.getContext('2d');
  const baseWidths = {{}};
  for (const bf of baseFonts) {{
    ctx.font = '48px ' + bf;
    baseWidths[bf] = ctx.measureText(testStr).width;
  }}
  const candidates = {json.dumps(list(WIN_SIG_FONTS + MAC_SIG_FONTS))};
  const found = [];
  for (const font of candidates) {{
    let matched = false;
    for (const bf of baseFonts) {{
      ctx.font = `48px "${{font}}", ${{bf}}`;
      if (Math.abs(ctx.measureText(testStr).width - baseWidths[bf]) > 0.01) {{
        matched = true;
        break;
      }}
    }}
    if (matched) found.push(font);
  }}
  return found;
}}

function canvasHash() {{
  try {{
    const c = document.createElement('canvas');
    c.width = 220; c.height = 40;
    const ctx = c.getContext('2d');
    ctx.textBaseline = 'top';
    ctx.font = '14px Arial';
    ctx.fillStyle = '#f60'; ctx.fillRect(10, 1, 62, 20);
    ctx.fillStyle = '#069'; ctx.fillText('RonC-Probe 123!', 2, 15);
    const data = c.toDataURL();
    let h = 2166136261;
    for (let i = 0; i < data.length; i++) {{
      h ^= data.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }}
    return (h >>> 0).toString(16).padStart(8, '0');
  }} catch (e) {{
    return 'error:' + e;
  }}
}}

function audioInfo() {{
  try {{
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    const ctx = new AC();
    const info = {{ sampleRate: ctx.sampleRate, maxChannelCount: ctx.destination.maxChannelCount }};
    ctx.close().catch(() => {{}});
    return info;
  }} catch (e) {{
    return {{ error: String(e) }};
  }}
}}

function probeWebRTC() {{
  return new Promise((resolve) => {{
    if (typeof RTCPeerConnection === 'undefined') {{
      resolve({{ supported: false, candidates: [] }});
      return;
    }}
    const candidates = [];
    let pc;
    try {{
      pc = new RTCPeerConnection({{ iceServers: [] }});
      pc.createDataChannel('probe');
      pc.onicecandidate = (ev) => {{
        if (ev.candidate && ev.candidate.candidate) candidates.push(ev.candidate.candidate);
      }};
      pc.createOffer().then((offer) => pc.setLocalDescription(offer)).catch(() => {{}});
    }} catch (e) {{
      resolve({{ supported: true, error: String(e), candidates: [] }});
      return;
    }}
    setTimeout(() => {{
      try {{ pc.close(); }} catch (_) {{}}
      resolve({{ supported: true, candidates }});
    }}, 2200);
  }});
}}

function probeIframe() {{
  return new Promise((resolve) => {{
    const timer = setTimeout(() => resolve({{ kind: 'iframe', timeout: true }}), 5000);
    window.addEventListener('message', (ev) => {{
      if (ev.data && ev.data.__ronc_iframe_probe) {{
        clearTimeout(timer);
        resolve(ev.data.__ronc_iframe_probe);
      }}
    }});
    const fr = document.createElement('iframe');
    fr.src = '/iframe';
    fr.style.width = '1px'; fr.style.height = '1px';
    document.body.appendChild(fr);
  }});
}}

function probeWorker() {{
  return new Promise((resolve) => {{
    if (typeof Worker === 'undefined') {{ resolve({{ kind: 'dedicated_worker', unsupported: true }}); return; }}
    const timer = setTimeout(() => resolve({{ kind: 'dedicated_worker', timeout: true }}), 5000);
    try {{
      const w = new Worker('/worker.js');
      w.onmessage = (ev) => {{ clearTimeout(timer); w.terminate(); resolve(ev.data); }};
      w.onerror = (e) => {{ clearTimeout(timer); resolve({{ kind: 'dedicated_worker', error: e.message || 'worker error' }}); }};
      w.postMessage('go');
    }} catch (e) {{
      clearTimeout(timer);
      resolve({{ kind: 'dedicated_worker', error: String(e) }});
    }}
  }});
}}

async function probeServiceWorker() {{
  if (!('serviceWorker' in navigator)) return {{ kind: 'service_worker', unsupported: true }};
  try {{
    const reg = await Promise.race([
      navigator.serviceWorker.register('/sw.js'),
      new Promise((_, rej) => setTimeout(() => rej(new Error('sw register timeout')), 4500)),
    ]);
    await Promise.race([
      navigator.serviceWorker.ready,
      new Promise((_, rej) => setTimeout(() => rej(new Error('sw ready timeout')), 4500)),
    ]);
    const sw = reg.active || navigator.serviceWorker.controller;
    if (!sw) return {{ kind: 'service_worker', error: 'no active sw' }};
    return await new Promise((resolve) => {{
      const timer = setTimeout(() => resolve({{ kind: 'service_worker', timeout: true }}), 4000);
      const ch = new MessageChannel();
      ch.port1.onmessage = (ev) => {{ clearTimeout(timer); resolve(ev.data); }};
      sw.postMessage('go', [ch.port2]);
    }});
  }} catch (e) {{
    return {{ kind: 'service_worker', error: String(e) }};
  }}
}}

(async () => {{
  const win = await collectCommon('window');
  win.devicePixelRatio = window.devicePixelRatio;
  win.dppx = {{}};
  for (const r of [1, 1.25, 1.5, 1.75, 2]) {{
    win.dppx[String(r)] = window.matchMedia(`(resolution: ${{r}}dppx)`).matches;
  }}
  win.screen = {{
    width: screen.width, height: screen.height,
    availWidth: screen.availWidth, availHeight: screen.availHeight,
    availTop: screen.availTop, availLeft: screen.availLeft,
    colorDepth: screen.colorDepth, pixelDepth: screen.pixelDepth,
  }};
  win.windowDims = {{
    outerWidth: window.outerWidth, outerHeight: window.outerHeight,
    innerWidth: window.innerWidth, innerHeight: window.innerHeight,
    screenX: window.screenX, screenY: window.screenY,
  }};
  win.fonts = detectFonts();
  win.canvasHash = canvasHash();
  win.audio = audioInfo();
  win.automationTells = {{
    webdriver: Boolean(navigator.webdriver),
    cdcKeys: Object.keys(window).filter((k) => k.includes('cdc_') || k.includes('__playwright') || k.includes('__pw_')),
    hasDomAutomation: Boolean(window.domAutomation || window.domAutomationController),
  }};
  const [iframe, dedicated_worker, service_worker, webrtc] = await Promise.all([
    probeIframe(),
    probeWorker(),
    probeServiceWorker(),
    probeWebRTC(),
  ]);
  win.webrtc = webrtc;
  const payload = {{ window: win, iframe, dedicated_worker, service_worker }};
  await fetch('/report', {{
    method: 'POST',
    headers: {{ 'content-type': 'application/json' }},
    body: JSON.stringify(payload),
  }});
  document.getElementById('status').textContent = 'done';
}})();
</script></body></html>"""


class ProbeServer:
    def __init__(self) -> None:
        self.reports: list[dict[str, Any]] = []
        self.report_event = threading.Event()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    def reset(self) -> None:
        self.reports.clear()
        self.report_event.clear()

    @property
    def probe_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/probe"

    def start(self) -> None:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                path = urlsplit(self.path).path
                if path == "/probe":
                    self._send(200, _PROBE_HTML.encode("utf-8"), "text/html; charset=utf-8")
                elif path == "/iframe":
                    self._send(200, _IFRAME_HTML.encode("utf-8"), "text/html; charset=utf-8")
                elif path == "/worker.js":
                    self._send(200, _WORKER_JS.encode("utf-8"), "application/javascript")
                elif path == "/sw.js":
                    self._send(200, _SW_JS.encode("utf-8"), "application/javascript")
                else:
                    self._send(404, b"not found", "text/plain")

            def do_POST(self) -> None:
                if urlsplit(self.path).path == "/report":
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    with contextlib.suppress(ValueError):
                        owner.reports.append(json.loads(raw.decode("utf-8", errors="replace")))
                        owner.report_event.set()
                    self._send(200, b'{"ok":true}', "application/json")
                else:
                    self._send(404, b"not found", "text/plain")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def wait_report(self, timeout: float = 20.0) -> dict[str, Any] | None:
        if not self.report_event.wait(timeout=timeout):
            return None
        return self.reports[-1] if self.reports else None


# ---------------------------------------------------------------------------
# Layer 2: External Fingerprint Verification Sites
# ---------------------------------------------------------------------------


def _is_challenge_page(title: str, body_text: str) -> bool:
    combined = f"{title}\n{body_text[:2500]}".lower()
    return any(marker in combined for marker in CHALLENGE_MARKERS)


async def _scroll_and_settle(page: Any, *, steps: int = 8, pause_s: float = 0.45) -> None:
    """Step-scroll down to trigger lazy/IntersectionObserver sections, then return to top."""
    with contextlib.suppress(Exception):
        for i in range(1, steps + 1):
            await page.evaluate(
                """([i, steps]) => {
                    const h = Math.max(
                        document.body ? document.body.scrollHeight : 0,
                        document.documentElement ? document.documentElement.scrollHeight : 0
                    );
                    window.scrollTo(0, Math.round((h * i) / steps));
                    window.dispatchEvent(new Event('scroll'));
                }""",
                [i, steps],
            )
            await asyncio.sleep(pause_s)
        await asyncio.sleep(0.8)
        await page.evaluate("() => window.scrollTo(0, 0)")
        await asyncio.sleep(0.6)


_PIXELSCAN_API_PATHS = frozenset(
    {"/s/api/cbv", "/s/api/cwg", "/s/api/cb", "/s/api/co", "/s/api/gf", "/s/api/a/f"}
)


def _attach_pixelscan_api_capture(
    page: Any,
) -> tuple[dict[str, Any], list[asyncio.Task[Any]]]:
    """Capture compact verdict JSON from Pixelscan's non-IP check endpoints."""
    raw: dict[str, Any] = {}
    pending: list[asyncio.Task[Any]] = []

    async def _handle(response: Any) -> None:
        with contextlib.suppress(Exception):
            url = str(response.url or "")
            parts = urlsplit(url)
            if "pixelscan.net" not in (parts.hostname or "").lower():
                return
            if parts.path not in _PIXELSCAN_API_PATHS:
                return
            req = response.request
            post_json: dict[str, Any] = {}
            with contextlib.suppress(Exception):
                raw_post = req.post_data
                if raw_post:
                    parsed = json.loads(raw_post)
                    if isinstance(parsed, dict):
                        post_json = parsed
            body_json: dict[str, Any] = {}
            with contextlib.suppress(Exception):
                parsed_body = json.loads(await response.text())
                if isinstance(parsed_body, dict):
                    body_json = parsed_body
            raw[parts.path] = {"post": post_json, "resp": body_json}

    def _on_response(response: Any) -> None:
        pending.append(asyncio.create_task(_handle(response)))

    page.on("response", _on_response)
    return raw, pending


def _summarize_pixelscan_api(raw: dict[str, Any]) -> dict[str, Any]:
    """Build a compact, IP-free summary dict from captured Pixelscan API payloads."""
    out: dict[str, Any] = {}
    for key in ("cbv", "cwg", "cb", "co"):
        entry = raw.get(f"/s/api/{key}")
        if entry:
            out[key] = entry["resp"].get("value")
    gf = raw.get("/s/api/gf")
    co = raw.get("/s/api/co")
    if gf:
        gf_post = gf["post"]
        gf_val = gf["resp"].get("value") or {}
        core = gf_val.get("core") if isinstance(gf_val, dict) else None
        extra = gf_val.get("extra") if isinstance(gf_val, dict) else None
        gf_summary: dict[str, Any] = {
            "ic": gf_post.get("ic"),
            "im": gf_post.get("im"),
            "core_count": len(core) if isinstance(core, list) else None,
            "extra_count": len(extra) if isinstance(extra, list) else None,
        }
        sent_fonts = (co or {}).get("post", {}).get("fonts")
        if isinstance(sent_fonts, list):
            gf_summary["sent_fonts_count"] = len(sent_fonts)
            if isinstance(core, list):
                missing = sorted(set(core) - set(sent_fonts))
                gf_summary["missing_core_fonts"] = missing[:40]
        out["gf"] = gf_summary
    af = raw.get("/s/api/a/f")
    if af:
        af_post = af["post"]
        out["af_result"] = {
            "isCheckSuccessfull": af_post.get("isCheckSuccessfull"),
            "speed_of_load_checker": af_post.get("speed_of_load_checker"),
        }
    return out


async def _run_site(
    context: Any,
    site_id: str,
    url: str,
    screenshots_dir: pathlib.Path,
    case_id: str,
    timeout_s: float,
) -> dict[str, Any]:
    page = await context.new_page()
    shot_path = screenshots_dir / f"{case_id}_{site_id}.png"
    started = time.monotonic()
    res: dict[str, Any] = {
        "site": site_id,
        "url": url,
        "status": "OK",
        "screenshot": str(shot_path),
    }
    px_raw: dict[str, Any] = {}
    px_pending: list[asyncio.Task[Any]] = []
    if site_id == "pixelscan":
        px_raw, px_pending = _attach_pixelscan_api_capture(page)
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=int(timeout_s * 1000))
        if site_id == "sannysoft":
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                ready = await page.evaluate(
                    """() => {
                        const rows = document.querySelectorAll('table tr').length;
                        const txt = document.body ? document.body.innerText.toLowerCase() : '';
                        return rows >= 40 && (txt.includes('fp-collect') || txt.includes('canvas1'));
                    }"""
                )
                if ready:
                    break
                await asyncio.sleep(1.0)
            await asyncio.sleep(1.5)
        elif site_id == "browserleaks_js":
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                rows = await page.evaluate("() => document.querySelectorAll('table tr').length")
                if rows >= 60:
                    break
                await asyncio.sleep(1.0)
            await asyncio.sleep(1.5)
        elif site_id == "browserleaks_webgl":
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                ready = await page.evaluate(
                    """() => {
                        const txt = document.body ? document.body.innerText : '';
                        if (txt.includes('WebGL Report Hash') && txt.includes('Unmasked Renderer')) {
                            return true;
                        }
                        return Array.from(document.querySelectorAll('table tr td:first-child'))
                            .some(td => /unmasked/i.test(td.innerText || ''));
                    }"""
                )
                if ready:
                    break
                await asyncio.sleep(1.0)
            await asyncio.sleep(1.5)
        elif site_id == "browserleaks_webrtc":
            deadline = time.monotonic() + min(timeout_s, 15.0)
            while time.monotonic() < deadline:
                ready = await page.evaluate(
                    """() => {
                        const txt = document.body ? document.body.innerText : '';
                        const hasResult = txt.includes('No Leak') || txt.includes('Local IP Address');
                        const hasSdp = /v=0/.test(txt) || Array.from(document.querySelectorAll('textarea'))
                            .some(el => (el.value || '').includes('v=0'));
                        return hasResult && hasSdp;
                    }"""
                )
                if ready:
                    break
                await asyncio.sleep(1.0)
            await asyncio.sleep(1.5)
        elif site_id == "browserleaks_fonts":
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                ready = await page.evaluate(
                    """() => {
                        const txt = document.body ? document.body.innerText : '';
                        const low = txt.toLowerCase();
                        return (low.includes('fonts and') || txt.includes('Font Metrics'))
                            && !low.includes('loading');
                    }"""
                )
                if ready:
                    break
                await asyncio.sleep(1.0)
            await asyncio.sleep(1.5)
        elif site_id == "creepjs":
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                txt = await page.evaluate(
                    "() => document.body ? document.body.innerText.slice(0, 30000) : ''"
                )
                if (
                    "FP ID:" in txt
                    and "Fuzzy:" in txt
                    and "computing" not in txt.lower()
                    and len(txt) >= 2500
                ):
                    break
                await asyncio.sleep(1.5)
            await asyncio.sleep(2.5)
            await _scroll_and_settle(page, steps=6, pause_s=0.35)
        elif site_id == "pixelscan":
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                title = await page.title()
                txt = await page.evaluate(
                    "() => document.body ? document.body.innerText.slice(0, 30000) : ''"
                )
                if _is_challenge_page(title, txt):
                    res["status"] = "BLOCKED"
                    res["reason"] = f"Anti-bot/CAPTCHA challenge detected (title={title!r})"
                    break
                low = txt.lower()
                still_loading = (
                    "is scanning..." in low
                    or "collecting data" in low
                    or "scanning your" in low
                    or bool(
                        re.search(
                            r"\b(scanning|checking|loading)\.\.\.",
                            low,
                        )
                    )
                )
                has_verdict = (
                    "your browser fingerprint is consistent" in low
                    or "your browser fingerprint is inconsistent" in low
                    or "fingerprint is consistent" in low
                    or "fingerprint is inconsistent" in low
                    or "masking your fingerprint" in low
                )
                if has_verdict and not still_loading:
                    break
                await asyncio.sleep(1.5)
            if res["status"] != "BLOCKED":
                await asyncio.sleep(2.0)
                with contextlib.suppress(Exception):
                    await page.wait_for_load_state("networkidle", timeout=6000)
                await _scroll_and_settle(page, steps=10, pause_s=0.5)
        elif site_id == "iphey":
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                title = await page.title()
                txt = await page.evaluate(
                    "() => document.body ? document.body.innerText.slice(0, 30000) : ''"
                )
                if _is_challenge_page(title, txt):
                    res["status"] = "BLOCKED"
                    res["reason"] = f"Anti-bot/CAPTCHA challenge detected (title={title!r})"
                    break
                low = txt.lower()
                hero_ready = bool(
                    re.search(
                        r"your digital identity looks\s+(trustworthy|suspicious|unreliable)",
                        low,
                    )
                )
                if "temporary value" not in low and hero_ready:
                    break
                await asyncio.sleep(1.5)
            if res["status"] != "BLOCKED":
                await asyncio.sleep(2.0)
                await _scroll_and_settle(page, steps=6, pause_s=0.35)

        title = await page.title()
        body_text = await page.evaluate(
            "() => document.body ? document.body.innerText.slice(0, 30000) : ''"
        )
        res["title"] = title
        if res["status"] != "BLOCKED" and _is_challenge_page(title, body_text):
            res["status"] = "BLOCKED"
            res["reason"] = f"Anti-bot/CAPTCHA challenge detected (title={title!r})"

        if res["status"] == "OK":
            if site_id == "sannysoft":
                rows = await page.evaluate(
                    """() => Array.from(document.querySelectorAll('table tr')).map(tr => {
                        const tds = Array.from(tr.querySelectorAll('td'));
                        if (tds.length < 2) return null;
                        return {
                            test: tds[0].innerText.trim(),
                            result: tds[1].innerText.trim().slice(0, 120),
                            cls: tds[1].className || tr.className || ''
                        };
                    }).filter(Boolean)"""
                )
                failed = [r for r in rows if "failed" in r["cls"].lower()]
                res["failed_count"] = len(failed)
                res["failed_rows"] = failed[:25]
                res["total_rows"] = len(rows)
            elif site_id == "browserleaks_js":
                res["summary"] = await page.evaluate(
                    """() => {
                        const m = {};
                        for (const tr of document.querySelectorAll('table tr')) {
                            const tds = tr.querySelectorAll('td');
                            if (tds.length >= 2) {
                                const k = tds[0].innerText.trim();
                                const v = tds[1].innerText.trim().slice(0, 180);
                                if (k && v) m[k] = v;
                            }
                        }
                        return m;
                    }"""
                )
            elif site_id == "browserleaks_webgl":
                res["summary"] = await page.evaluate(
                    """() => {
                        const m = {};
                        for (const tr of document.querySelectorAll('table tr')) {
                            const tds = tr.querySelectorAll('td');
                            if (tds.length >= 2) {
                                const k = tds[0].innerText.trim();
                                if (/unmasked|vendor|renderer|version|shading/i.test(k)) {
                                    m[k] = tds[1].innerText.trim().slice(0, 220);
                                }
                            }
                        }
                        return m;
                    }"""
                )
            elif site_id == "browserleaks_webrtc":
                res["snippet"] = body_text[:2000]
            elif site_id == "browserleaks_fonts":
                res["snippet"] = body_text[:2200]
            elif site_id == "creepjs":
                res["summary"] = await page.evaluate(
                    """() => {
                        const txt = document.body ? document.body.innerText : '';
                        const fpMatch = txt.match(/FP ID:\\s*([^\\n]+)/i);
                        const fuzzyMatch = txt.match(/Fuzzy:\\s*([^\\n]+)/i);
                        const sections = {};
                        const targets = /\\b(headless|stealth|lies|trash|worker|navigator|webgl|fonts|canvas|audio|screen)\\b/i;
                        for (const el of document.querySelectorAll('section, .visitor-info, .col-six, .col-four, .col-twelve, main > div > div')) {
                            const t = (el.innerText || '').trim();
                            if (!t || t.length > 1500) continue;
                            const firstLine = t.split('\\n')[0].trim();
                            const m = firstLine.match(targets);
                            if (m) {
                                const key = m[1].toLowerCase();
                                if (!sections[key] || sections[key].length < t.length) {
                                    sections[key] = t.slice(0, 600);
                                }
                            }
                        }
                        return {
                            fp_id: fpMatch ? fpMatch[1].trim() : null,
                            fuzzy: fuzzyMatch ? fuzzyMatch[1].trim() : null,
                            text_len: txt.length,
                            sections,
                        };
                    }"""
                )
                res["snippet"] = body_text[:8000]
            elif site_id == "pixelscan":
                if px_pending:
                    await asyncio.gather(*px_pending, return_exceptions=True)
                if px_raw:
                    res["api"] = _summarize_pixelscan_api(px_raw)
                low = body_text.lower()
                if "fingerprint is inconsistent" in low or "masking your fingerprint" in low:
                    res["verdict"] = "INCONSISTENT"
                elif "fingerprint is consistent" in low:
                    res["verdict"] = "CONSISTENT"
                elif "is scanning..." in low or "collecting data" in low:
                    res["verdict"] = "TIMEOUT_SCANNING"
                else:
                    res["verdict"] = "UNKNOWN"
                res["cards"] = await page.evaluate(
                    """() => {
                        const out = { hero: [], details: [], flagged: [], buttons_or_tabs: [] };
                        const seen = new Set();
                        const addUnique = (arr, item, limit) => {
                            const k = typeof item === 'string' ? item : JSON.stringify(item);
                            if (!k || seen.has(k) || arr.length >= limit) return;
                            seen.add(k);
                            arr.push(item);
                        };
                        const scanHeadings = Array.from(document.querySelectorAll('h1, h2, h3, h4'));
                        const detailHeading = scanHeadings.find(h =>
                            /what websites see/i.test(h.innerText || '')
                        );
                        // Collect top 5 summary cards and detail section cards
                        for (const el of document.querySelectorAll('section, article, [class*="card"], [class*="tile"], [class*="item"], [class*="grid"] > div')) {
                            const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
                            if (!txt || txt.length < 4 || txt.length > 800) continue;
                            if (/^(Browser|Location|Proxy|Fingerprint|Bot check)$/i.test(txt)) continue;
                            const isHero = /\\b(Browser|Location|Proxy|Fingerprint|Bot check)\\b/i.test(txt)
                                && txt.length < 180
                                && /(on (Mac OS|Windows|Linux)|proxy detected|masking detected|automated behavior|Check Geo API)/i.test(txt);
                            if (isHero) {
                                addUnique(out.hero, txt, 12);
                            }
                            if (detailHeading && (detailHeading.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING)) {
                                if (!/frequently asked questions/i.test(txt) && el.children.length >= 1) {
                                    const cls = String(el.className || '');
                                    if (/card|panel|box|detail|info|grid/i.test(cls) || /hash|fonts|canvas|webgl|audio|navigator|screen|timezone|hardware|os|gpu/i.test(txt)) {
                                        addUnique(out.details, {
                                            text: txt.slice(0, 500),
                                            cls: cls.slice(0, 120),
                                        }, 30);
                                    }
                                }
                            }
                            if (/inconsistent|masking detected|mismatch|spoof|detected|warning|error|red/i.test(txt) && txt.length < 220) {
                                const style = window.getComputedStyle(el);
                                const isWarnCls = /error|warn|danger|red|inconsistent|alert|fail|bad/i.test(String(el.className || ''));
                                if (isWarnCls || /masking detected|inconsistent|mismatch|spoof/i.test(txt)) {
                                    addUnique(out.flagged, {
                                        text: txt,
                                        color: style.color,
                                        cls: String(el.className || '').slice(0, 100),
                                    }, 15);
                                }
                            }
                        }
                        if (detailHeading) {
                            const section = detailHeading.closest('section') || detailHeading.parentElement;
                            if (section) {
                                out.detail_section_text = (section.innerText || '').slice(0, 6000);
                                out.detail_section_children = section.children.length;
                                out.detail_section_html_len = section.innerHTML.length;
                                for (const b of section.querySelectorAll('button, [role="tab"], summary, a')) {
                                    const bt = (b.innerText || '').trim().replace(/\\s+/g, ' ');
                                    if (bt && bt.length < 80) {
                                        addUnique(out.buttons_or_tabs, bt, 20);
                                    }
                                }
                            }
                        }
                        return out;
                    }"""
                )
                # Grab text around the main scan heading instead of the top nav bar.
                idx = low.find("fingerprint scan")
                res["snippet"] = body_text[idx : idx + 8000] if idx >= 0 else body_text[:8000]
            elif site_id == "iphey":
                low = body_text.lower()
                hero_match = re.search(
                    r"your digital identity looks\s+(trustworthy|suspicious|unreliable)",
                    low,
                )
                if "temporary value" in low:
                    res["verdict"] = "TIMEOUT_LOADING"
                elif hero_match:
                    res["verdict"] = hero_match.group(1).upper()
                elif "unreliable" in low:
                    res["verdict"] = "UNRELIABLE"
                elif "trustworthy" in low:
                    res["verdict"] = "TRUSTWORTHY"
                elif "suspicious" in low:
                    res["verdict"] = "SUSPICIOUS"
                else:
                    res["verdict"] = "UNKNOWN"
                res["summary"] = await page.evaluate(
                    """() => {
                        const txt = document.body ? document.body.innerText : '';
                        const mxMatch = txt.match(/(\\d{1,3})\\s+MX SCORE/i) || txt.match(/MX SCORE\\s+(\\d{1,3})/i);
                        const sigIdx = txt.search(/\\bSIGNALS\\b/);
                        const sigText = sigIdx >= 0 ? txt.slice(sigIdx, sigIdx + 600) : null;
                        const hwIdx = txt.search(/\\bHARDWARE\\b/);
                        const hwText = hwIdx >= 0 ? txt.slice(hwIdx, hwIdx + 600) : null;
                        const brIdx = txt.search(/\\bBROWSER\\b/);
                        const cards = [];
                        for (const label of ['BROWSER', 'LOCATION', 'IP ADDRESS', 'HARDWARE', 'SOFTWARE', 'MX SCORE']) {
                            const m = txt.match(new RegExp(label + '\\\\s*\\\\n+([^\\\\n]+)', 'i'));
                            if (m) cards.push({ label, value: m[1].trim().slice(0, 120) });
                        }
                        return {
                            mx_score: mxMatch ? Number(mxMatch[1]) : null,
                            signals_text: sigText,
                            hardware_text: hwText,
                            has_browser_section: brIdx >= 0,
                            cards,
                        };
                    }"""
                )
                res["snippet"] = body_text[:8000]

        with contextlib.suppress(Exception):
            await page.screenshot(
                path=str(shot_path),
                full_page=site_id
                in (
                    "pixelscan",
                    "iphey",
                    "sannysoft",
                    "creepjs",
                    "browserleaks_webgl",
                    "browserleaks_webrtc",
                    "browserleaks_fonts",
                ),
                timeout=25000,
            )
    except Exception as exc:
        res["status"] = "ERROR"
        res["error"] = f"{type(exc).__name__}: {str(exc)[:260]}"
        with contextlib.suppress(Exception):
            await page.screenshot(path=str(shot_path), full_page=False, timeout=8000)
    finally:
        res["elapsed_s"] = round(time.monotonic() - started, 2)
        with contextlib.suppress(Exception):
            await page.close()
    return res


async def run_external_sites(
    context: Any,
    case_id: str,
    screenshots_dir: pathlib.Path,
    timeout_s: float,
    *,
    key_only: bool = False,
) -> list[dict[str, Any]]:
    results = []
    for site_id, url in EXTERNAL_SITES:
        if key_only and site_id not in KEY_SITE_IDS:
            continue
        results.append(await _run_site(context, site_id, url, screenshots_dir, case_id, timeout_s))
    return results


# ---------------------------------------------------------------------------
# Leak Analyzer
# ---------------------------------------------------------------------------


def _expected_platform_token(target_os: str) -> str:
    return {"windows": "Win32", "macos": "MacIntel", "linux": "Linux x86_64"}[target_os]


def _expected_uach_platform(target_os: str) -> str:
    return {"windows": "Windows", "macos": "macOS", "linux": "Linux"}[target_os]


def analyze_case(
    case_result: dict[str, Any],
    host_baseline: dict[str, Any],
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    if case_result.get("error"):
        findings.append({"severity": "P0", "check": "launch", "detail": str(case_result["error"])})
        return findings

    target_os = case_result.get("target_os")
    engine = case_result.get("engine")
    host_os = host_baseline.get("host_os")
    probe = case_result.get("probe")
    if (
        case_result.get("fail_closed") is None
        and "steps" not in case_result
        and not (isinstance(probe, dict) and isinstance(probe.get("window"), dict))
    ):
        findings.append(
            {
                "severity": "P0",
                "check": "probe.missing",
                "expected": "window probe payload",
                "actual": None,
                "detail": "Local 4-realm probe timed out or returned no window data",
            }
        )
    if isinstance(probe, dict) and isinstance(probe.get("window"), dict) and target_os:
        win = probe["window"]
        exp_plat = _expected_platform_token(target_os)
        if win.get("platform") != exp_plat:
            findings.append(
                {
                    "severity": "P0",
                    "check": "navigator.platform",
                    "expected": exp_plat,
                    "actual": win.get("platform"),
                    "detail": f"Platform mismatch on {target_os} profile",
                }
            )
        ua = str(win.get("userAgent") or "")
        if target_os == "windows" and "Windows NT" not in ua:
            findings.append(
                {"severity": "P0", "check": "userAgent", "expected": "Windows NT", "actual": ua}
            )
        if target_os == "macos" and "Macintosh" not in ua:
            findings.append(
                {"severity": "P0", "check": "userAgent", "expected": "Macintosh", "actual": ua}
            )
        if target_os == "macos" and "Windows NT" in ua:
            findings.append(
                {
                    "severity": "P0",
                    "check": "userAgent_os_leak",
                    "expected": "no Windows",
                    "actual": ua,
                }
            )

        if win.get("automationTells", {}).get("webdriver"):
            findings.append(
                {
                    "severity": "P0",
                    "check": "navigator.webdriver",
                    "expected": False,
                    "actual": True,
                    "detail": "Automation flag exposed",
                }
            )
        cdc_keys = win.get("automationTells", {}).get("cdcKeys") or []
        if cdc_keys:
            findings.append(
                {
                    "severity": "P0",
                    "check": "cdc_keys",
                    "expected": [],
                    "actual": cdc_keys,
                }
            )

        # High-entropy UA-CH checks (Chromium/Fury)
        uad = win.get("userAgentData")
        if isinstance(uad, dict):
            exp_uach = _expected_uach_platform(target_os)
            he = uad.get("highEntropy") or {}
            if uad.get("platform") and uad.get("platform") != exp_uach:
                findings.append(
                    {
                        "severity": "P1",
                        "check": "userAgentData.platform",
                        "expected": exp_uach,
                        "actual": uad.get("platform"),
                    }
                )
            if he.get("platform") and he.get("platform") != exp_uach:
                findings.append(
                    {
                        "severity": "P1",
                        "check": "userAgentData.highEntropy.platform",
                        "expected": exp_uach,
                        "actual": he.get("platform"),
                    }
                )

        # DPR / dppx check
        exp_dpr = case_result.get("expected_dpr")
        actual_dpr = win.get("devicePixelRatio")
        if (
            exp_dpr is not None
            and actual_dpr is not None
            and abs(float(actual_dpr) - float(exp_dpr)) > 0.01
        ):
            sev = (
                "P0"
                if (host_os == "macos" and target_os == "windows" and float(actual_dpr) == 2.0)
                else "P1"
            )
            findings.append(
                {
                    "severity": sev,
                    "check": "devicePixelRatio",
                    "expected": exp_dpr,
                    "actual": actual_dpr,
                    "detail": "DPR does not match expected profile DPR (possible host scale leak)",
                }
            )

        # Cross-OS DPR plausibility
        if target_os == "macos" and actual_dpr in (1.25, 1.5, 1.75):
            findings.append(
                {
                    "severity": "P1",
                    "check": "macos_fractional_dpr",
                    "expected": "1 or 2",
                    "actual": actual_dpr,
                }
            )

        # WebGL GPU leak check
        webgl = win.get("webgl") or {}
        unmasked_renderer = str(webgl.get("unmaskedRenderer") or "")
        low_ren = unmasked_renderer.lower()
        for marker in VM_GPU_MARKERS:
            if marker in low_ren:
                findings.append(
                    {
                        "severity": "P0",
                        "check": "webgl.vm_gpu",
                        "expected": "real consumer GPU",
                        "actual": unmasked_renderer,
                    }
                )
                break
        if target_os == "windows" and "apple" in low_ren:
            findings.append(
                {
                    "severity": "P0",
                    "check": "webgl.host_apple_gpu_leak",
                    "expected": "Windows GPU",
                    "actual": unmasked_renderer,
                }
            )
        if target_os == "macos" and ("direct3d" in low_ren or "d3d11" in low_ren):
            findings.append(
                {
                    "severity": "P0",
                    "check": "webgl.host_d3d_gpu_leak",
                    "expected": "macOS GPU",
                    "actual": unmasked_renderer,
                }
            )

        # OS signature font check
        fonts = win.get("fonts") or []
        if target_os == "windows":
            mac_leaks = [f for f in fonts if f in MAC_SIG_FONTS]
            if mac_leaks:
                findings.append(
                    {
                        "severity": "P1",
                        "check": "fonts.macos_leak_on_windows",
                        "expected": [],
                        "actual": mac_leaks,
                        "detail": "macOS-signature fonts detectable on Windows profile",
                    }
                )
        elif target_os == "macos":
            win_leaks = [f for f in fonts if f in WIN_SIG_FONTS]
            if win_leaks:
                findings.append(
                    {
                        "severity": "P1",
                        "check": "fonts.windows_leak_on_macos",
                        "expected": [],
                        "actual": win_leaks,
                        "detail": "Windows-signature fonts detectable on macOS profile",
                    }
                )

        # Touch points
        if win.get("maxTouchPoints") not in (0, None) and target_os == "macos":
            findings.append(
                {
                    "severity": "P1",
                    "check": "maxTouchPoints",
                    "expected": 0,
                    "actual": win.get("maxTouchPoints"),
                }
            )

        # CPU core count leak vs configured fingerprint
        fp_cores = (case_result.get("fp_summary") or {}).get("cores")
        actual_cores = win.get("hardwareConcurrency")
        host_cores = host_baseline.get("cpu_count")
        if (
            fp_cores is not None
            and actual_cores is not None
            and host_cores is not None
            and actual_cores != fp_cores
            and actual_cores == host_cores
        ):
            findings.append(
                {
                    "severity": "P2",
                    "check": "hardwareConcurrency.host_core_count",
                    "expected": fp_cores,
                    "actual": actual_cores,
                    "detail": (
                        f"Reports host CPU count ({host_cores}) instead of drawn profile cores ({fp_cores})"
                    ),
                }
            )

        # 4-realm completeness + consistency
        complete_realms: list[str] = []
        for realm in ("iframe", "dedicated_worker", "service_worker"):
            rdata = probe.get(realm)
            if not isinstance(rdata, dict):
                findings.append(
                    {
                        "severity": "P1",
                        "check": f"realm_incomplete.{realm}",
                        "expected": "probe measurement",
                        "actual": "missing",
                        "detail": f"Realm {realm} returned no data",
                    }
                )
            elif rdata.get("timeout"):
                findings.append(
                    {
                        "severity": "P1",
                        "check": f"realm_incomplete.{realm}",
                        "expected": "probe measurement",
                        "actual": "timeout",
                        "detail": f"Realm {realm} timed out",
                    }
                )
            elif rdata.get("error"):
                findings.append(
                    {
                        "severity": "P1",
                        "check": f"realm_incomplete.{realm}",
                        "expected": "probe measurement",
                        "actual": str(rdata.get("error")),
                        "detail": f"Realm {realm} probe errored",
                    }
                )
            elif rdata.get("unsupported"):
                findings.append(
                    {
                        "severity": "INFO",
                        "check": f"realm_unsupported.{realm}",
                        "expected": "supported",
                        "actual": "unsupported",
                        "detail": f"Realm {realm} unsupported",
                    }
                )
            else:
                complete_realms.append(realm)

        for field in ("userAgent", "platform", "timezone", "hardwareConcurrency", "deviceMemory"):
            base_val = win.get(field)
            for realm in complete_realms:
                rdata = probe[realm]
                if field in rdata and rdata.get(field) != base_val:
                    findings.append(
                        {
                            "severity": "P0",
                            "check": f"realm_mismatch.{realm}.{field}",
                            "expected": base_val,
                            "actual": rdata.get(field),
                        }
                    )

        for realm in ("iframe", "dedicated_worker"):
            rdata = probe.get(realm)
            if not isinstance(rdata, dict) or not isinstance(rdata.get("webgl"), dict):
                continue
            r_ren = rdata["webgl"].get("unmaskedRenderer")
            if r_ren and unmasked_renderer and r_ren != unmasked_renderer:
                findings.append(
                    {
                        "severity": "P0",
                        "check": f"realm_mismatch.{realm}.webgl.unmaskedRenderer",
                        "expected": unmasked_renderer,
                        "actual": r_ren,
                    }
                )

        # WebGPU host leak check
        for realm in ("window", "dedicated_worker", "service_worker"):
            rdata = probe.get(realm)
            if not isinstance(rdata, dict):
                continue
            wgpu = rdata.get("webgpu")
            if isinstance(wgpu, dict):
                wgpu_text = json.dumps(wgpu).lower()
                if target_os == "windows" and "apple" in wgpu_text:
                    findings.append(
                        {
                            "severity": "P0",
                            "check": f"webgpu_apple_leak.{realm}",
                            "expected": "Windows GPU",
                            "actual": wgpu,
                        }
                    )

        # Record engine/realm coverage notes
        if engine == "chrome" and target_os != host_os:
            findings.append(
                {
                    "severity": "INFO",
                    "check": "engine_policy",
                    "detail": "Cross-OS Chrome run with allow_unsupported=True",
                }
            )

    # Layer 2 site checks
    for site in case_result.get("sites") or []:
        sid = site.get("site")
        if site.get("status") != "OK":
            continue
        if sid == "sannysoft" and site.get("failed_count", 0) > 0:
            rows = site.get("failed_rows", [])
            if engine == "camoufox":
                rows = [r for r in rows if "chrome" not in r.get("test", "").lower()]
            if rows:
                findings.append(
                    {
                        "severity": "P1",
                        "check": "site.sannysoft",
                        "expected": "0 failed",
                        "actual": f"{len(rows)} failed: {[r['test'] for r in rows]}",
                    }
                )
        if sid == "pixelscan" and site.get("verdict") == "INCONSISTENT":
            findings.append(
                {
                    "severity": "P1",
                    "check": "site.pixelscan",
                    "expected": "CONSISTENT",
                    "actual": "INCONSISTENT",
                }
            )
        if sid == "iphey" and site.get("verdict") in ("SUSPICIOUS", "UNRELIABLE"):
            findings.append(
                {
                    "severity": "P1",
                    "check": "site.iphey",
                    "expected": "TRUSTWORTHY",
                    "actual": site.get("verdict"),
                }
            )
    return findings


# ---------------------------------------------------------------------------
# Case Execution Helpers
# ---------------------------------------------------------------------------


def _make_camoufox_fp(
    target_os: str, width: int | None = None, height: int | None = None, dpr: float | None = None
) -> dict[str, Any]:
    from camoucat.fingerprints import generate_fingerprint

    fp = generate_fingerprint(os=target_os)
    if width is not None and height is not None:
        taskbar = 48 if target_os == "windows" else 76
        avail_top = 0 if target_os == "windows" else 25
        fp["screen"]["width"] = width
        fp["screen"]["height"] = height
        fp["screen"]["availWidth"] = width
        fp["screen"]["availHeight"] = height - taskbar
        fp["screen"]["availLeft"] = 0
        fp["screen"]["availTop"] = avail_top
        fp["window"]["outerWidth"] = min(width, max(1024, width - 160))
        fp["window"]["outerHeight"] = min(height - taskbar, max(700, height - taskbar - 80))
        fp["window"]["innerWidth"] = fp["window"]["outerWidth"] - 16
        fp["window"]["innerHeight"] = fp["window"]["outerHeight"] - 88
    if dpr is not None:
        fp["window"]["devicePixelRatio"] = dpr
    return fp


def _parse_proxy_for_camoucat(proxy: str | None) -> dict[str, str] | None:
    if not proxy:
        return None
    from src.utils.proxy_parser import require_proxy

    return require_proxy(proxy)


async def run_camoufox_case(
    case_id: str,
    target_os: str,
    camou_exe: pathlib.Path,
    probe_server: ProbeServer,
    screenshots_dir: pathlib.Path,
    *,
    width: int | None = None,
    height: int | None = None,
    dpr: float | None = None,
    headless: bool = False,
    proxy: str | None = None,
    skip_sites: bool = False,
    key_sites_only: bool = False,
    site_timeout: float = 25.0,
) -> dict[str, Any]:
    from camoucat.async_api import AsyncCamoucat

    result: dict[str, Any] = {
        "case_id": case_id,
        "engine": "camoufox",
        "target_os": target_os,
        "expected_dpr": dpr,
        "proxy": _redact_proxy(proxy),
        "probe": None,
        "sites": [],
    }
    tmp = pathlib.Path(tempfile.mkdtemp(prefix=f"ronc_audit_{case_id}_"))
    try:
        fp = _make_camoufox_fp(target_os, width=width, height=height, dpr=dpr)
        result["fp_summary"] = {
            "screen": {
                k: fp.get("screen", {}).get(k)
                for k in ("width", "height", "availWidth", "availHeight", "availTop")
            },
            "dpr": fp.get("window", {}).get("devicePixelRatio"),
            "platform": fp.get("navigator", {}).get("platform"),
            "cores": fp.get("navigator", {}).get("hardwareConcurrency"),
            "webgl_renderer": fp.get("webgl", {}).get("renderer"),
        }
        launch_config: dict[str, Any] = {
            "headless": headless,
            "os": target_os,
            "fingerprint": fp,
            "humanize": True,
            "block_images": False,
            "user_data_dir": str(tmp),
            "persistent_context": True,
            "telemetry": False,
            "executable_path": str(camou_exe),
        }
        if proxy_cfg := _parse_proxy_for_camoucat(proxy):
            launch_config["proxy"] = proxy_cfg
        compact_pin: str | None = None
        if not headless:
            compact_pin = camou_runner._apply_compact_camoufox_window(launch_config, fp, case_id)
        pin_action = camou_runner._apply_cross_os_dpr_pref(
            launch_config, fp, target_os, compact_pinned_dpr=compact_pin, persist=False
        )
        result["launch_meta"] = {
            "compact_pin": compact_pin,
            "pin_action": pin_action,
            "devPixelsPerPx": (launch_config.get("firefox_user_prefs") or {}).get(
                "layout.css.devPixelsPerPx"
            ),
            "cfg_dpr": (launch_config.get("config") or {}).get("window.devicePixelRatio"),
        }

        probe_server.reset()
        async with AsyncCamoucat(**launch_config) as context:
            if pin_action is not None:
                camou_runner._write_pinned_dpr(tmp, pin_action or None)
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(probe_server.probe_url, wait_until="domcontentloaded", timeout=20000)
            report = await asyncio.to_thread(probe_server.wait_report, 18.0)
            result["probe"] = report
            if not skip_sites:
                result["sites"] = await run_external_sites(
                    context,
                    case_id,
                    screenshots_dir,
                    site_timeout,
                    key_only=key_sites_only,
                )
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return result


async def run_chrome_case(
    case_id: str,
    target_os: str,
    chrome_exe: pathlib.Path | None,
    probe_server: ProbeServer,
    screenshots_dir: pathlib.Path,
    *,
    headless: bool = False,
    proxy: str | None = None,
    skip_sites: bool = False,
    key_sites_only: bool = False,
    site_timeout: float = 25.0,
    nocdp_probe: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "case_id": case_id,
        "engine": "chrome_fury_nocdp" if nocdp_probe else "chrome_fury",
        "target_os": target_os,
        "proxy": _redact_proxy(proxy),
        "probe": None,
        "sites": [],
    }
    tmp = pathlib.Path(tempfile.mkdtemp(prefix=f"ronc_audit_{case_id}_"))
    try:
        p = chrome_persona.generate(target_os, coherence_026=True)
        result["expected_dpr"] = p.device_scale_factor
        result["fp_summary"] = {
            "device_model": p.device_model,
            "platform_version": p.platform_version,
            "cores": p.hardware_concurrency,
            "screen": f"{p.screen_width}x{p.screen_height}",
            "avail": f"top={p.avail_top} h={p.avail_height}",
            "dpr": p.device_scale_factor,
        }
        probe_server.reset()
        if nocdp_probe:
            engine = ChromeEngine(
                tmp,
                platform=target_os,
                persona=p,
                proxy=proxy,
                headless=False,
                executable=chrome_exe,
                control=False,
                startup_urls=(probe_server.probe_url,),
            )
            async with engine:
                report = await asyncio.to_thread(probe_server.wait_report, 20.0)
                result["probe"] = report
        else:
            engine = ChromeEngine(
                tmp,
                platform=target_os,
                persona=p,
                proxy=proxy,
                headless=headless,
                executable=chrome_exe,
                control=True,
            )
            async with engine as context:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(
                    probe_server.probe_url, wait_until="domcontentloaded", timeout=20000
                )
                report = await asyncio.to_thread(probe_server.wait_report, 18.0)
                result["probe"] = report
                if not skip_sites:
                    result["sites"] = await run_external_sites(
                        context,
                        case_id,
                        screenshots_dir,
                        site_timeout,
                        key_only=key_sites_only,
                    )
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return result


async def run_chrome_failclosed_case(
    case_id: str,
    target_os: str,
    chrome_exe: pathlib.Path | None,
) -> dict[str, Any]:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix=f"ronc_audit_{case_id}_"))
    try:
        engine = ChromeEngine(
            tmp,
            platform=target_os,
            executable=chrome_exe,
            allow_unsupported=False,
            headless=True,
        )
        try:
            async with engine:
                return {
                    "case_id": case_id,
                    "engine": "chrome_fury",
                    "target_os": target_os,
                    "fail_closed": False,
                    "error": f"Expected EngineError refusing cross-OS {target_os} on {_host_os_key()}",
                }
        except EngineNotInstalled as exc:
            return {
                "case_id": case_id,
                "engine": "chrome_fury",
                "target_os": target_os,
                "fail_closed": False,
                "error": f"Chrome executable unavailable before cross-OS policy check: {exc}",
                "sites": [],
                "probe": None,
            }
        except EngineError as exc:
            msg = str(exc)
            if "cannot be presented consistently" in msg or "same-os" in msg.lower():
                return {
                    "case_id": case_id,
                    "engine": "chrome_fury",
                    "target_os": target_os,
                    "fail_closed": True,
                    "reason": msg,
                    "sites": [],
                    "probe": None,
                }
            return {
                "case_id": case_id,
                "engine": "chrome_fury",
                "target_os": target_os,
                "fail_closed": False,
                "error": f"Unexpected EngineError (not cross-OS policy refusal): {msg}",
                "sites": [],
                "probe": None,
            }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def run_dpr_lifecycle_pr85(
    camou_exe: pathlib.Path,
    probe_server: ProbeServer,
    *,
    headless: bool = False,
) -> dict[str, Any]:
    from camoucat.async_api import AsyncCamoucat

    steps: list[dict[str, Any]] = []
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ronc_audit_dpr_pr85_"))
    prefs_js = tmp / "prefs.js"
    marker = tmp / browser_session.LAUNCHER_DPR_FILE

    async def _launch_and_probe(
        os_type: str, fp: dict[str, Any], *, compact: bool
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        lc: dict[str, Any] = {
            "headless": headless,
            "os": os_type,
            "fingerprint": fp,
            "user_data_dir": str(tmp),
            "persistent_context": True,
            "telemetry": False,
            "executable_path": str(camou_exe),
        }
        compact_pin = (
            camou_runner._apply_compact_camoufox_window(lc, fp, "dpr-lifecycle")
            if (compact and not headless)
            else None
        )
        pin_action = camou_runner._apply_cross_os_dpr_pref(
            lc, fp, os_type, compact_pinned_dpr=compact_pin, persist=False
        )
        probe_server.reset()
        async with AsyncCamoucat(**lc) as context:
            if pin_action is not None:
                camou_runner._write_pinned_dpr(tmp, pin_action or None)
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(probe_server.probe_url, wait_until="domcontentloaded", timeout=20000)
            rep = await asyncio.to_thread(probe_server.wait_report, 15.0)
        return rep, {
            "compact_pin": compact_pin,
            "pin_action": pin_action,
            "marker_after": camou_runner._read_pinned_dpr(tmp),
            "marker_exists": marker.exists(),
            "fup_dev_pixels": (lc.get("firefox_user_prefs") or {}).get("layout.css.devPixelsPerPx"),
        }

    try:
        # Step 1: Windows 1x on macOS host
        win_fp = _make_camoufox_fp("windows", width=1920, height=1080, dpr=1)
        rep1, meta1 = await _launch_and_probe("windows", win_fp, compact=True)
        dpr1 = (rep1 or {}).get("window", {}).get("devicePixelRatio")
        steps.append(
            {
                "step": "1_win_1x_on_mac",
                "passed": dpr1 == 1 and meta1["marker_after"] == "1",
                "dpr": dpr1,
                **meta1,
            }
        )

        # Step 2: Switch to macOS 2x with seeded stale "1" in prefs.js
        prefs_js.write_text('user_pref("layout.css.devPixelsPerPx", "1");\n', encoding="utf-8")
        camou_runner._write_pinned_dpr(tmp, "1")
        mac_fp = _make_camoufox_fp("macos", width=1512, height=982, dpr=2)
        rep2, meta2 = await _launch_and_probe("macos", mac_fp, compact=True)
        dpr2 = (rep2 or {}).get("window", {}).get("devicePixelRatio")
        steps.append(
            {
                "step": "2_switch_to_mac_clears_stale_1",
                "passed": dpr2 is not None
                and meta2["fup_dev_pixels"] == "-1.0"
                and not meta2["marker_exists"],
                "dpr": dpr2,
                **meta2,
            }
        )

        # Step 3: Manual about:config "1.5" is preserved when no launcher pin exists
        prefs_js.write_text('user_pref("layout.css.devPixelsPerPx", "1.5");\n', encoding="utf-8")
        marker.unlink(missing_ok=True)
        rep3, meta3 = await _launch_and_probe("macos", mac_fp, compact=True)
        dpr3 = (rep3 or {}).get("window", {}).get("devicePixelRatio")
        steps.append(
            {
                "step": "3_preserve_manual_about_config_1_5",
                "passed": meta3["fup_dev_pixels"] is None and dpr3 == 1.5,
                "dpr": dpr3,
                **meta3,
            }
        )

        # Step 4: Non-compact zoomed macOS 1.25 -> repaired 1 recorded, cleared by plausible 2.0
        prefs_js.unlink(missing_ok=True)
        zoom_fp = _make_camoufox_fp("macos", width=1920, height=1080, dpr=1.25)
        rep4a, meta4a = await _launch_and_probe("macos", zoom_fp, compact=False)
        prefs_js.write_text('user_pref("layout.css.devPixelsPerPx", "1");\n', encoding="utf-8")
        rep4b, meta4b = await _launch_and_probe("macos", mac_fp, compact=False)
        dpr4a = (rep4a or {}).get("window", {}).get("devicePixelRatio")
        dpr4b = (rep4b or {}).get("window", {}).get("devicePixelRatio")
        steps.append(
            {
                "step": "4_zoom_repair_1_25_to_1_then_cleared_by_2_0",
                "passed": dpr4a == 1
                and dpr4b is not None
                and meta4a["marker_after"] == "1"
                and meta4b["fup_dev_pixels"] == "-1.0"
                and not meta4b["marker_exists"],
                "launch_a_dpr": dpr4a,
                "launch_a_meta": meta4a,
                "launch_b_dpr": dpr4b,
                "launch_b_meta": meta4b,
            }
        )
    except Exception as exc:
        return {
            "case_id": "D4_mac_dpr_lifecycle_pr85",
            "engine": "camoufox",
            "target_os": "macos/windows",
            "error": f"{type(exc).__name__}: {exc}",
            "steps": steps,
            "sites": [],
            "probe": None,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return {
        "case_id": "D4_mac_dpr_lifecycle_pr85",
        "engine": "camoufox",
        "target_os": "macos/windows",
        "steps": steps,
        "all_passed": all(s["passed"] for s in steps),
        "sites": [],
        "probe": None,
    }


# ---------------------------------------------------------------------------
# Report Generator
# ---------------------------------------------------------------------------


def _case_status(case: dict[str, Any], findings: list[dict[str, Any]]) -> str:
    if case.get("error"):
        return "ERROR"
    if case.get("fail_closed") is True:
        return "PASS (fail-closed)"
    if "all_passed" in case:
        return "PASS" if case["all_passed"] else "FAIL"
    sevs = {f["severity"] for f in findings}
    if "P0" in sevs:
        return "FAIL (P0)"
    if "P1" in sevs:
        return "WARN (P1)"
    if "P2" in sevs:
        return "WARN (P2)"
    return "PASS"


def _site_cell(case: dict[str, Any], site_id: str) -> str:
    for s in case.get("sites") or []:
        if s.get("site") == site_id:
            if s["status"] == "BLOCKED":
                return "BLOCKED"
            if s["status"] != "OK":
                return "ERR"
            if site_id == "sannysoft":
                rows = s.get("failed_rows") or []
                if case.get("engine") == "camoufox":
                    rows = [r for r in rows if "chrome" not in r.get("test", "").lower()]
                    return f"FAIL({len(rows)})" if rows else "PASS"
                return f"FAIL({s.get('failed_count')})" if s.get("failed_count") else "PASS"
            if site_id in ("pixelscan", "iphey"):
                return str(s.get("verdict") or "OK")
            return "OK"
    return "—"


def render_report(payload: dict[str, Any]) -> str:
    host = payload["host_baseline"]
    lines = [
        f"# RonC Profile Fingerprint Audit Report ({host['host_os'].upper()})",
        "",
        f"- **Generated:** `{payload['generated_at']}`",
        f"- **Git commit:** `{payload.get('git_commit')}`",
        f"- **Camoucat exe:** `{payload.get('camoufox_exe')}`",
        f"- **Chrome/Fury exe:** `{payload.get('chrome_exe')}`",
        f"- **profiles.json untouched:** `{payload.get('profiles_json_untouched')}`",
        "",
        "## Host Baseline",
        "```json",
        json.dumps(host, indent=2, ensure_ascii=False),
        "```",
        "",
        "## Summary Matrix",
        "",
        "| Case | Engine | Target OS | Status | 4-Realm | Sannysoft | BL JS | BL WebGL | BL WebRTC | BL Fonts | CreepJS | Pixelscan | Iphey |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for c in payload["cases"]:
        findings = c.get("findings") or []
        status = _case_status(c, findings)
        if c.get("fail_closed") is not None:
            realm_status = "refused" if c.get("fail_closed") else "FAIL"
        elif "steps" in c:
            realm_status = "—"
        elif any(f["check"] == "probe.missing" for f in findings) or not c.get("probe"):
            realm_status = "MISSING"
        else:
            realm_bad = [f for f in findings if f["check"].startswith("realm_mismatch")]
            realm_inc = [f for f in findings if f["check"].startswith("realm_incomplete")]
            realm_unsup = [f for f in findings if f["check"].startswith("realm_unsupported")]
            if realm_bad:
                realm_status = f"FAIL({len(realm_bad)})"
            elif realm_inc:
                realm_status = f"INCOMPLETE({len(realm_inc)})"
            elif realm_unsup:
                realm_status = "PASS (partial)"
            else:
                realm_status = "PASS"
        lines.append(
            f"| `{c['case_id']}` | `{c['engine']}` | `{c['target_os']}` | **{status}** | {realm_status} "
            f"| {_site_cell(c, 'sannysoft')} | {_site_cell(c, 'browserleaks_js')} "
            f"| {_site_cell(c, 'browserleaks_webgl')} | {_site_cell(c, 'browserleaks_webrtc')} "
            f"| {_site_cell(c, 'browserleaks_fonts')} | {_site_cell(c, 'creepjs')} "
            f"| {_site_cell(c, 'pixelscan')} | {_site_cell(c, 'iphey')} |"
        )

    lines.extend(["", "## Findings", ""])
    any_findings = False
    for c in payload["cases"]:
        flist = [f for f in (c.get("findings") or []) if f.get("severity") != "INFO"]
        if not flist and "steps" not in c:
            continue
        any_findings = True
        lines.append(f"### `{c['case_id']}` ({c['engine']} -> {c['target_os']})")
        if "steps" in c:
            for st in c["steps"]:
                mark = "PASS" if st["passed"] else "FAIL"
                lines.append(f"- **{mark}** `{st['step']}`: `{json.dumps(st, ensure_ascii=False)}`")
        for f in flist:
            lines.append(
                f"- **[{f['severity']}]** `{f['check']}` — expected=`{f.get('expected')}` "
                f"actual=`{f.get('actual')}` {f.get('detail', '')}"
            )
        lines.append("")
    if not any_findings:
        lines.append("No P0/P1/P2 findings detected by automated checks.")
    return "\n".join(lines) + "\n"


def _cleanup_previous_screenshots(out_dir: pathlib.Path, screenshots_dir: pathlib.Path) -> None:
    raw_path = out_dir / "raw.json"
    if not raw_path.is_file():
        return
    try:
        prev = json.loads(raw_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return
    if not isinstance(prev, dict):
        return
    prev_cases = prev.get("cases")
    if not isinstance(prev_cases, list):
        return
    shots_root = screenshots_dir.resolve()
    for case in prev_cases:
        if not isinstance(case, dict):
            continue
        sites = case.get("sites")
        if not isinstance(sites, list):
            continue
        for site in sites:
            if not isinstance(site, dict):
                continue
            shot = site.get("screenshot")
            if not isinstance(shot, str) or not shot:
                continue
            candidate = pathlib.Path(shot)
            if candidate.is_symlink() or candidate.suffix.lower() != ".png":
                continue
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved.parent == shots_root and resolved.is_file():
                with contextlib.suppress(OSError):
                    candidate.unlink()


async def async_main(args: argparse.Namespace) -> int:
    host_baseline = collect_host_baseline()
    host_os = host_baseline["host_os"]
    out_dir = pathlib.Path(
        args.out or f"fp_audit_out_{host_os}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    ).resolve()
    screenshots_dir = out_dir / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_previous_screenshots(out_dir, screenshots_dir)

    profiles_path = REPO_ROOT / "profiles.json"
    profiles_sha_before = _sha256_if_exists(profiles_path)

    git_commit = "unknown"
    with contextlib.suppress(Exception):
        git_commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT, text=True
        ).strip()

    engines = {e.strip().lower() for e in args.engines.split(",") if e.strip()}
    wanted_cases = {c.strip().lower() for c in args.cases.split(",") if c.strip()}

    camou_exe: pathlib.Path | None = None
    camou_err: str | None = None
    if "camoufox" in engines:
        try:
            exe, _ver = cores.resolve_camoufox_executable()
            if exe:
                camou_exe = pathlib.Path(exe)
            else:
                camou_err = "camoucat executable not installed"
        except Exception as exc:
            camou_err = f"{type(exc).__name__}: {exc}"

    chrome_exe: pathlib.Path | None = None
    chrome_err: str | None = None
    if "chrome" in engines:
        try:
            chrome_exe = chrome_fetch.installed_executable(chrome_release.default_version())
            if chrome_exe is None:
                chrome_err = "fingerprint-chromium not installed"
        except Exception as exc:
            chrome_err = f"{type(exc).__name__}: {exc}"

    print(
        f"[fp_audit] Host={host_os} Camoufox={camou_exe} Chrome={chrome_exe} Out={out_dir}",
        flush=True,
    )

    probe_server = ProbeServer()
    probe_server.start()
    cases_out: list[dict[str, Any]] = []
    missing_requested_engine = False
    try:
        if host_os == "macos":
            if (
                "camoufox" in engines
                and camou_exe is None
                and (wanted_cases & {"same-os", "cross-os", "dpr-lifecycle"})
            ):
                missing_requested_engine = True
                cases_out.append(
                    {
                        "case_id": f"{host_os}_camoufox_unavailable",
                        "engine": "camoufox",
                        "target_os": host_os,
                        "error": f"Requested camoufox engine unavailable: {camou_err}",
                        "sites": [],
                        "probe": None,
                    }
                )
            if "chrome" in engines and chrome_exe is None and "same-os" in wanted_cases:
                missing_requested_engine = True
                cases_out.append(
                    {
                        "case_id": f"{host_os}_chrome_unavailable",
                        "engine": "chrome_fury",
                        "target_os": host_os,
                        "error": f"Requested chrome engine unavailable: {chrome_err}",
                        "sites": [],
                        "probe": None,
                    }
                )
            if "same-os" in wanted_cases:
                if "camoufox" in engines and camou_exe:
                    print("[fp_audit] Running B1_mac_to_mac_camoufox ...", flush=True)
                    cases_out.append(
                        await run_camoufox_case(
                            "B1_mac_to_mac_camoufox",
                            "macos",
                            camou_exe,
                            probe_server,
                            screenshots_dir,
                            width=1728,
                            height=1117,
                            dpr=2,
                            headless=args.headless,
                            proxy=args.proxy,
                            skip_sites=args.skip_sites,
                            site_timeout=args.site_timeout,
                        )
                    )
                if "chrome" in engines and chrome_exe:
                    print("[fp_audit] Running B2_mac_to_mac_chrome_fury ...", flush=True)
                    cases_out.append(
                        await run_chrome_case(
                            "B2_mac_to_mac_chrome_fury",
                            "macos",
                            chrome_exe,
                            probe_server,
                            screenshots_dir,
                            headless=args.headless,
                            proxy=args.proxy,
                            skip_sites=args.skip_sites,
                            site_timeout=args.site_timeout,
                        )
                    )
                    if not args.headless:
                        print("[fp_audit] Running B2_nocdp_mac_chrome_fury ...", flush=True)
                        cases_out.append(
                            await run_chrome_case(
                                "B2_nocdp_mac_chrome_fury",
                                "macos",
                                chrome_exe,
                                probe_server,
                                screenshots_dir,
                                proxy=args.proxy,
                                skip_sites=True,
                                nocdp_probe=True,
                            )
                        )
            if "cross-os" in wanted_cases:
                if "camoufox" in engines and camou_exe:
                    print("[fp_audit] Running D1_mac_to_win_camoufox_1x ...", flush=True)
                    cases_out.append(
                        await run_camoufox_case(
                            "D1_mac_to_win_camoufox_1x",
                            "windows",
                            camou_exe,
                            probe_server,
                            screenshots_dir,
                            width=1920,
                            height=1080,
                            dpr=1,
                            headless=args.headless,
                            proxy=args.proxy,
                            skip_sites=args.skip_sites,
                            site_timeout=args.site_timeout,
                        )
                    )
                    print("[fp_audit] Running D2_mac_to_win_camoufox_125x ...", flush=True)
                    cases_out.append(
                        await run_camoufox_case(
                            "D2_mac_to_win_camoufox_125x",
                            "windows",
                            camou_exe,
                            probe_server,
                            screenshots_dir,
                            width=1536,
                            height=864,
                            dpr=1.25,
                            headless=args.headless,
                            proxy=args.proxy,
                            skip_sites=args.skip_sites,
                            key_sites_only=True,
                            site_timeout=args.site_timeout,
                        )
                    )
                if "chrome" in engines:
                    print("[fp_audit] Running D3_mac_to_win_chrome_failclosed ...", flush=True)
                    cases_out.append(
                        await run_chrome_failclosed_case(
                            "D3_mac_to_win_chrome_failclosed", "windows", chrome_exe
                        )
                    )
            if "dpr-lifecycle" in wanted_cases and "camoufox" in engines and camou_exe:
                print("[fp_audit] Running D4_mac_dpr_lifecycle_pr85 ...", flush=True)
                cases_out.append(
                    await run_dpr_lifecycle_pr85(camou_exe, probe_server, headless=args.headless)
                )
        elif host_os == "windows":
            if (
                "camoufox" in engines
                and camou_exe is None
                and (wanted_cases & {"same-os", "cross-os"})
            ):
                missing_requested_engine = True
                cases_out.append(
                    {
                        "case_id": f"{host_os}_camoufox_unavailable",
                        "engine": "camoufox",
                        "target_os": host_os,
                        "error": f"Requested camoufox engine unavailable: {camou_err}",
                        "sites": [],
                        "probe": None,
                    }
                )
            if "chrome" in engines and chrome_exe is None and "same-os" in wanted_cases:
                missing_requested_engine = True
                cases_out.append(
                    {
                        "case_id": f"{host_os}_chrome_unavailable",
                        "engine": "chrome_fury",
                        "target_os": host_os,
                        "error": f"Requested chrome engine unavailable: {chrome_err}",
                        "sites": [],
                        "probe": None,
                    }
                )
            if "same-os" in wanted_cases:
                if "camoufox" in engines and camou_exe:
                    print("[fp_audit] Running A1_win_to_win_camoufox_1x ...", flush=True)
                    cases_out.append(
                        await run_camoufox_case(
                            "A1_win_to_win_camoufox_1x",
                            "windows",
                            camou_exe,
                            probe_server,
                            screenshots_dir,
                            width=1920,
                            height=1080,
                            dpr=1,
                            headless=args.headless,
                            proxy=args.proxy,
                            skip_sites=args.skip_sites,
                            site_timeout=args.site_timeout,
                        )
                    )
                    print("[fp_audit] Running A2_win_to_win_camoufox_125x ...", flush=True)
                    cases_out.append(
                        await run_camoufox_case(
                            "A2_win_to_win_camoufox_125x",
                            "windows",
                            camou_exe,
                            probe_server,
                            screenshots_dir,
                            width=1536,
                            height=864,
                            dpr=1.25,
                            headless=args.headless,
                            proxy=args.proxy,
                            skip_sites=args.skip_sites,
                            key_sites_only=True,
                            site_timeout=args.site_timeout,
                        )
                    )
                if "chrome" in engines and chrome_exe:
                    print("[fp_audit] Running A3_win_to_win_chrome_fury ...", flush=True)
                    cases_out.append(
                        await run_chrome_case(
                            "A3_win_to_win_chrome_fury",
                            "windows",
                            chrome_exe,
                            probe_server,
                            screenshots_dir,
                            headless=args.headless,
                            proxy=args.proxy,
                            skip_sites=args.skip_sites,
                            site_timeout=args.site_timeout,
                        )
                    )
                    if not args.headless:
                        print("[fp_audit] Running A3_nocdp_win_chrome_fury ...", flush=True)
                        cases_out.append(
                            await run_chrome_case(
                                "A3_nocdp_win_chrome_fury",
                                "windows",
                                chrome_exe,
                                probe_server,
                                screenshots_dir,
                                proxy=args.proxy,
                                skip_sites=True,
                                nocdp_probe=True,
                            )
                        )
            if "cross-os" in wanted_cases:
                if "camoufox" in engines and camou_exe:
                    print("[fp_audit] Running C1_win_to_mac_camoufox_2x ...", flush=True)
                    cases_out.append(
                        await run_camoufox_case(
                            "C1_win_to_mac_camoufox_2x",
                            "macos",
                            camou_exe,
                            probe_server,
                            screenshots_dir,
                            width=1512,
                            height=982,
                            dpr=2,
                            headless=args.headless,
                            proxy=args.proxy,
                            skip_sites=args.skip_sites,
                            site_timeout=args.site_timeout,
                        )
                    )
                    print("[fp_audit] Running C2_win_to_mac_camoufox_1x ...", flush=True)
                    cases_out.append(
                        await run_camoufox_case(
                            "C2_win_to_mac_camoufox_1x",
                            "macos",
                            camou_exe,
                            probe_server,
                            screenshots_dir,
                            width=1920,
                            height=1080,
                            dpr=1,
                            headless=args.headless,
                            proxy=args.proxy,
                            skip_sites=args.skip_sites,
                            key_sites_only=True,
                            site_timeout=args.site_timeout,
                        )
                    )
                if "chrome" in engines:
                    print("[fp_audit] Running C3_win_to_mac_chrome_failclosed ...", flush=True)
                    cases_out.append(
                        await run_chrome_failclosed_case(
                            "C3_win_to_mac_chrome_failclosed", "macos", chrome_exe
                        )
                    )
    finally:
        probe_server.stop()

    for c in cases_out:
        c["findings"] = analyze_case(c, host_baseline)

    profiles_sha_after = _sha256_if_exists(profiles_path)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "git_commit": git_commit,
        "host_baseline": host_baseline,
        "camoufox_exe": str(camou_exe) if camou_exe else None,
        "chrome_exe": str(chrome_exe) if chrome_exe else None,
        "profiles_json_untouched": profiles_sha_before == profiles_sha_after,
        "cases": cases_out,
    }
    raw_path = out_dir / "raw.json"
    report_path = out_dir / "report.md"
    raw_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    report_path.write_text(render_report(payload), encoding="utf-8")
    print(f"[fp_audit] Done. Report: {report_path}", flush=True)
    return 1 if (not cases_out or missing_requested_engine) else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="RonC Profile cross-platform fingerprint audit")
    parser.add_argument(
        "--out", default="", help="Output directory for raw.json, report.md, screenshots/"
    )
    parser.add_argument(
        "--engines", default="camoufox,chrome", help="Comma-separated: camoufox,chrome"
    )
    parser.add_argument(
        "--cases",
        default="same-os,cross-os,dpr-lifecycle",
        help="Comma-separated: same-os,cross-os,dpr-lifecycle",
    )
    parser.add_argument(
        "--proxy", default=None, help="Optional proxy URL (credentials are redacted in reports)"
    )
    parser.add_argument("--skip-sites", action="store_true", help="Run local 4-realm probe only")
    parser.add_argument(
        "--headless", action="store_true", help="Run headless instead of headed desktop"
    )
    parser.add_argument(
        "--site-timeout", type=float, default=45.0, help="Per-site wait timeout (seconds)"
    )
    args = parser.parse_args()
    return asyncio.run(async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
