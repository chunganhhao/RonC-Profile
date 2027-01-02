"""Live headless Chromium execution test for human-like Warming Script interactions."""

from __future__ import annotations

import asyncio
import http.server
import os
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from src.services.browser import control
from src.services.browser.launcher import BrowserControlError, BrowserLauncher, LaunchRouteMetadata
from src.services.profile import manager as pm_mod
from src.services.warming.scheduler import WarmingSchedulerService

_CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)


def _resolve_live_chrome_exe() -> str | None:
    from src.core.env import env_get

    explicit = env_get("CHROME_EXECUTABLE")
    if explicit and os.path.exists(explicit):
        return explicit
    if env_get("CHROME_HOME"):
        from chrome_engine import fetch

        exe = fetch.installed_executable()
        if exe and exe.exists():
            return str(exe)
    return next((p for p in _CHROME_CANDIDATES if os.path.exists(p)), None)


def _start_fixture_site():
    requests_seen: list[str] = []
    keydowns_seen: list[str] = []
    inbox_scrolls_before_click: list[float] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/event":
                qs = parse_qs(parsed.query)
                if "key" in qs:
                    keydowns_seen.append(qs["key"][0])
                if "inbox_scroll" in qs and "/mail/1" not in requests_seen:
                    inbox_scrolls_before_click.append(float(qs["inbox_scroll"][0]))
                self.send_response(204)
                self.end_headers()
                return

            if parsed.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            if parsed.path in ("/session-expire-inbox", "/return-expire-inbox") and (
                parsed.path in requests_seen
            ):
                requests_seen.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/signed-out")
                self.end_headers()
                return

            requests_seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            if parsed.path == "/":
                body = (
                    "<!doctype html><html><body style='height:2400px'>"
                    "<h1>Fixture Home</h1>"
                    "<form action='/search' method='GET'>"
                    "<input id='searchInput' name='q' type='text'>"
                    "</form>"
                    "</body></html>"
                )
            elif parsed.path == "/search":
                q = parse_qs(parsed.query).get("q", [""])[0]
                body = (
                    "<!doctype html><html><body style='height:2600px'>"
                    f"<div class='results'>Results for: {q}</div>"
                    "<a class='article-link' href='/article'>Read Fixture Article</a>"
                    "<script>"
                    "window.addEventListener('keydown', e => {"
                    "  fetch('/event?key=' + encodeURIComponent(e.key)).catch(() => {});"
                    "});"
                    "</script>"
                    "</body></html>"
                )
            elif parsed.path == "/older":
                body = "<!doctype html><html><body><h1>Older History</h1></body></html>"
            elif parsed.path == "/previous":
                body = "<!doctype html><html><body><h1>Previous History</h1></body></html>"
            elif parsed.path == "/signed-out":
                body = (
                    "<!doctype html><html><body>"
                    "<h1>Sign in to continue</h1><form><input name='email'></form>"
                    "</body></html>"
                )
            elif parsed.path == "/signed-out-table":
                body = (
                    "<!doctype html><html><body>"
                    "<div role='main'><table><tbody>"
                    "<tr><td>Sign in to your account</td></tr>"
                    "</tbody></table></div></body></html>"
                )
            elif parsed.path == "/gmail-empty":
                body = (
                    "<!doctype html><html><head><style>"
                    "html,body{margin:0;height:100vh;overflow:hidden;display:flex;flex-direction:column}"
                    "div[role='main']{flex:1;overflow-y:auto;height:100%}"
                    "</style></head><body>"
                    "<div role='main' id='inbox-pane'><table><tbody>"
                    "<tr><td class='TC'>Your Primary tab is empty.</td></tr>"
                    "</tbody></table></div></body></html>"
                )
            elif parsed.path == "/click2-pending-inbox":
                body = (
                    "<!doctype html><html><head><style>"
                    "html,body{margin:0;height:100vh;overflow:hidden;display:flex;flex-direction:column}"
                    "div[role='main']{flex:1;overflow-y:auto;height:100%}"
                    "tr.zA td{height:100px;border-bottom:1px solid #ddd;cursor:pointer}"
                    "</style></head><body>"
                    "<div role='main' id='inbox-pane'><table><tbody>"
                    "<tr class='zA'><td class='a4W' onclick=\"location.href='/mail/1'\">"
                    "<span class='bog'>Click2 Pending Row 1</span></td></tr>"
                    "<tr class='zA'><td class='a4W' onclick='armSignoutOnScroll()'>"
                    "<span class='bog'>Click2 Pending Row 2</span></td></tr>"
                    "</tbody></table></div>"
                    "<script>"
                    "function armSignoutOnScroll() {"
                    "  fetch('/event?key=click2_executed').catch(() => {});"
                    "  window.addEventListener('wheel', () => {"
                    "    fetch('/event?key=armed_scroll').catch(() => {});"
                    "    location.href = '/signed-out';"
                    "  }, { once: true });"
                    "}"
                    "</script></body></html>"
                )
            elif parsed.path == "/one-mail-inbox":
                body = (
                    "<!doctype html><html><head><style>"
                    "html,body{margin:0;height:100vh;overflow:hidden;display:flex;flex-direction:column}"
                    "div[role='main']{flex:1;overflow-y:auto;height:100%}"
                    "tr.zA td{height:100px;border-bottom:1px solid #ddd;cursor:pointer}"
                    "</style></head><body>"
                    "<div role='main' id='inbox-pane'><table><tbody>"
                    "<tr class='zA'><td class='a4W' onclick=\"location.href='/mail/1'\">"
                    "<span class='bog'>Only One Email</span></td></tr>"
                    "</tbody></table></div></body></html>"
                )
            elif parsed.path == "/recoverable-signout-inbox":
                body = (
                    "<!doctype html><html><head><style>"
                    "html,body{margin:0;height:100vh;overflow:hidden;display:flex;flex-direction:column}"
                    "div[role='main']{flex:1;overflow-y:auto;height:100%}"
                    "tr.zA td{height:100px;border-bottom:1px solid #ddd;cursor:pointer}"
                    "</style></head><body>"
                    "<div role='main' id='inbox-pane'><table><tbody>"
                    "<tr class='zA'><td class='a4W' onclick=\"location.href='/signed-out'\">"
                    "<span class='bog'>Recoverable Signout Row 1</span></td></tr>"
                    "<tr class='zA'><td class='a4W' onclick=\"location.href='/signed-out'\">"
                    "<span class='bog'>Recoverable Signout Row 2</span></td></tr>"
                    "</tbody></table></div></body></html>"
                )
            elif parsed.path == "/scroll-drift-inbox":
                drift_script = (
                    "<script>"
                    "window.addEventListener('wheel', () => {"
                    "  if (!location.pathname.endsWith('/other-message')) {"
                    "    history.pushState(null, '', '/other-message');"
                    "    document.getElementById('inbox-pane').innerHTML = "
                    "      \"<h2 class='hP'>Other Message</h2><div data-message-id='other' class='a3s'>Drifted</div>\";"
                    "  }"
                    "}, { once: true });"
                    "</script>"
                    if requests_seen.count("/scroll-drift-inbox") >= 3
                    else ""
                )
                body = (
                    "<!doctype html><html><head><style>"
                    "html,body{margin:0;height:100vh;overflow:hidden;display:flex;flex-direction:column}"
                    "div[role='main']{flex:1;overflow-y:auto;height:100%}"
                    "tr.zA td{height:100px;border-bottom:1px solid #ddd;cursor:pointer}"
                    "</style></head><body>"
                    "<div role='main' id='inbox-pane'><table><tbody>"
                    + "".join(
                        f"<tr class='zA'><td class='a4W' onclick=\"location.href='/mail/{i}'\">"
                        f"<span class='bog'>Drift Subject {i}</span></td></tr>"
                        for i in range(1, 6)
                    )
                    + "</tbody></table></div>"
                    + drift_script
                    + "</body></html>"
                )
            elif parsed.path == "/session-expire-inbox":
                body = (
                    "<!doctype html><html><head><style>"
                    "html,body{margin:0;height:100vh;overflow:hidden;display:flex;flex-direction:column}"
                    "div[role='main']{flex:1;overflow-y:auto;height:100%}"
                    "tr.zA td{height:100px;border-bottom:1px solid #ddd;cursor:pointer}"
                    "</style></head><body>"
                    "<div role='main' id='inbox-pane'><table><tbody>"
                    "<tr class='zA'><td class='a4W' onclick=\"location.href='/signed-out'\">"
                    "<span class='bog'>Session Expiring Subject 1</span></td></tr>"
                    "</tbody></table></div></body></html>"
                )
            elif parsed.path == "/return-expire-inbox":
                body = (
                    "<!doctype html><html><head><style>"
                    "html,body{margin:0;height:100vh;overflow:hidden;display:flex;flex-direction:column}"
                    "div[role='main']{flex:1;overflow-y:auto;height:100%}"
                    "tr.zA td{height:100px;border-bottom:1px solid #ddd;cursor:pointer}"
                    "</style></head><body>"
                    "<div role='main' id='inbox-pane'><table><tbody>"
                    "<tr class='zA'><td class='a4W' onclick=\"location.href='/mail/1'\">"
                    "<span class='bog'>Return Expiring Subject 1</span></td></tr>"
                    "</tbody></table></div></body></html>"
                )
            elif parsed.path == "/replace-inbox":
                body = (
                    "<!doctype html><html><head><style>"
                    "html,body{margin:0;height:100vh;overflow:hidden;display:flex;flex-direction:column}"
                    "div[role='main']{flex:1;overflow-y:auto;height:100%}"
                    "tr.zA td{height:100px;border-bottom:1px solid #ddd;cursor:pointer}"
                    "</style></head><body>"
                    "<div role='main' id='inbox-pane'><table><tbody>"
                    + "".join(
                        f"<tr class='zA'><td class='a4W' onclick=\"openReplace({i})\">"
                        f"<span class='bog'>Replace Subject {i}</span></td></tr>"
                        for i in range(1, 6)
                    )
                    + "</tbody></table></div>"
                    "<script>"
                    "function openReplace(i) {"
                    "  history.replaceState(null, '', '/mail/' + i);"
                    "  fetch('/event?key=replace_' + i).catch(() => {});"
                    "  document.getElementById('inbox-pane').innerHTML = "
                    '    "<h2 class=\'hP\'>Replace Subject " + i + "</h2>" + '
                    "    \"<div data-message-id='replace-\" + i + \"' class='a3s mail-body' style='height:1800px'>Replaced /mail/\" + i + \"</div>\";"
                    "}"
                    "</script></body></html>"
                )
            elif parsed.path == "/gmail":
                body = (
                    "<!doctype html><html><head><style>"
                    "html,body{margin:0;height:100vh;overflow:hidden;display:flex;flex-direction:column}"
                    ".top-bar{height:56px;flex:none;background:#eee}"
                    ".layout{display:flex;flex:1;min-height:0}"
                    ".side{width:200px;flex:none;background:#f5f5f5}"
                    "div[role='main']{flex:1;overflow-y:auto;height:100%}"
                    "table{width:100%;border-collapse:collapse}"
                    "tr.zA td{height:120px;border-bottom:1px solid #ddd;cursor:pointer}"
                    "</style></head><body>"
                    "<div class='top-bar'>Mail Header</div>"
                    "<div class='layout'><div class='side'>Inbox</div>"
                    "<div role='main' id='inbox-pane'><table><tbody>"
                    + "".join(
                        f"<tr class='zA'><td class='a4W' onclick=\"location.href='/mail/{i}'\">"
                        f"<span class='bog'>Subject {i}</span></td></tr>"
                        for i in range(1, 14)
                    )
                    + "</tbody></table></div></div>"
                    "<script>"
                    "const pane = document.getElementById('inbox-pane');"
                    "pane.addEventListener('scroll', () => {"
                    "  if (pane.scrollTop > 0) {"
                    "    fetch('/event?inbox_scroll=' + pane.scrollTop).catch(() => {});"
                    "  }"
                    "}, { once: true });"
                    "</script></body></html>"
                )
            elif parsed.path == "/unexpected-view":
                body = "<!doctype html><html><body><h1>Unexpected View</h1></body></html>"
            elif parsed.path == "/gmail-wait-drift":
                body = (
                    "<!doctype html><html><head><style>"
                    "html,body{margin:0;height:100vh;overflow:hidden;display:flex;flex-direction:column}"
                    "div[role='main']{flex:1;overflow-y:auto;height:100%}"
                    "tr.zA td{height:120px;border-bottom:1px solid #ddd;cursor:pointer}"
                    "</style></head><body>"
                    "<div role='main' id='inbox-pane'><table><tbody>"
                    + "".join(
                        (
                            f"<tr class='zA'><td class='a4W' onclick=\"location.href='/mail-wait-drift/{i}'\">"
                            if i == 3
                            else f"<tr class='zA'><td class='a4W' onclick=\"location.href='/mail/{i}'\">"
                        )
                        + f"<span class='bog'>Wait Drift Subject {i}</span></td></tr>"
                        for i in range(1, 7)
                    )
                    + "</tbody></table></div></body></html>"
                )
            elif parsed.path == "/mail-wait-drift/3":
                body = (
                    "<!doctype html><html><body style='height:2400px'>"
                    "<div role='main'>"
                    "<h2 class='hP'>Wait Drift Subject 3</h2>"
                    "<div data-message-id='drift-3' class='a3s mail-body'>Opened /mail-wait-drift/3</div>"
                    "</div>"
                    "<script>setTimeout(() => { location.href = '/unexpected-view'; }, 1200);</script>"
                    "</body></html>"
                )
            elif parsed.path.startswith("/mail/"):
                msg_id = parsed.path.rsplit("/", 1)[-1]
                body = (
                    "<!doctype html><html><body style='height:2400px'>"
                    "<div role='main'>"
                    f"<h2 class='hP'>Subject {msg_id}</h2>"
                    f"<div data-message-id='msg-{msg_id}' class='a3s mail-body'>Opened {parsed.path}</div>"
                    "</div></body></html>"
                )
            else:
                body = (
                    "<!doctype html><html><body style='height:2400px'>"
                    "<article class='article-body'>Detailed Fixture Article Body</article>"
                    "</body></html>"
                )
            self.wfile.write(body.encode("utf-8"))

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, requests_seen, keydowns_seen, inbox_scrolls_before_click


@pytest.mark.browser
def test_warming_script_real_chromium_human_interactions(tmp_path, monkeypatch):
    from playwright.async_api import async_playwright

    chrome_exe = _resolve_live_chrome_exe()
    server, site_thread, requests_seen, keydowns_seen, inbox_scrolls_before_click = (
        _start_fixture_site()
    )
    base_url = f"http://127.0.0.1:{server.server_address[1]}"

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    pm.add_profile("real-chrome-warm", "", "macos", engine="chrome")
    ws = WarmingSchedulerService(file_path=str(tmp_path / "warming.json"))

    ready = threading.Event()
    stop_browser = threading.Event()
    bridge: dict[str, object] = {}

    async def _browser_owner():
        async with async_playwright() as pw:
            launch_kwargs: dict[str, object] = {"headless": True}
            if chrome_exe:
                launch_kwargs["executable_path"] = chrome_exe
            try:
                browser = await pw.chromium.launch(**launch_kwargs)
            except Exception as exc:  # pragma: no cover
                bridge["skip"] = str(exc)
                ready.set()
                return
            ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
            page = await ctx.new_page()
            runner, port, token = await control.serve(ctx)
            bridge["port"] = port
            bridge["token"] = token
            bridge["page"] = page
            try:
                ready.set()
                while not stop_browser.is_set():
                    await asyncio.sleep(0.05)
                bridge["final_url"] = page.url
                bridge["scroll_y"] = await page.evaluate("window.scrollY")
                bridge["inbox_scroll_top"] = await page.evaluate(
                    "() => { const el = document.querySelector('#inbox-pane'); return el ? el.scrollTop : -1; }"
                )
            finally:
                await runner.cleanup()
                await ctx.close()
                await browser.close()

    def _run_owner():
        asyncio.run(_browser_owner())

    owner_thread = threading.Thread(target=_run_owner, daemon=True)
    owner_thread.start()
    assert ready.wait(15)
    if "skip" in bridge:
        stop_browser.set()
        owner_thread.join(5)
        server.shutdown()
        server.server_close()
        site_thread.join(5)
        pytest.skip(f"Headless Chromium unavailable: {bridge['skip']}")

    bl = BrowserLauncher()
    bl._active_sessions["real-chrome-warm"] = SimpleNamespace(poll=lambda: None)
    bl._session_routes["real-chrome-warm"] = (
        bl.active_session_id("real-chrome-warm"),
        LaunchRouteMetadata.from_profile(pm.profiles["real-chrome-warm"]),
    )
    bl._controls["real-chrome-warm"] = (int(bridge["port"]), str(bridge["token"]))

    try:
        task = ws.add_task(
            "Real Chromium Human Interaction",
            ["real-chrome-warm"],
            preset="script",
            duration_minutes=2,
            script_steps=[
                {"action": "navigate", "url": f"{base_url}/"},
                {"action": "wait", "seconds": 0.1},
                # Optional missing banner must skip cleanly (PreActionTimeoutError -> unknown_state=False)
                {
                    "action": "click",
                    "selector": "button#nonexistentConsent:visible",
                    "timeout": 400,
                    "optional": True,
                },
                {
                    "action": "type",
                    "selector": "#searchInput",
                    "texts": ["giá vàng hôm nay"],
                    "clear": False,
                    "submit": True,
                },
                {"action": "wait_for", "selector": ".results", "timeout": 5000},
                {"action": "scroll", "delta_y": 600, "steps": 6, "humanize": True},
                {"action": "press", "key": "ArrowDown"},
                {"action": "click", "selector": ".article-link"},
                {"action": "wait_for", "selector": ".article-body", "timeout": 5000},
                {"action": "back"},
                {"action": "wait_for", "selector": ".results", "timeout": 5000},
                # Gmail-like SPA with overflow:hidden body & nested scrollable inbox pane
                {"action": "navigate", "url": f"{base_url}/gmail"},
                {"action": "wait_for", "selector": "tr.zA:visible", "timeout": 5000},
                {"action": "scroll", "delta_y": 500, "steps": 6, "humanize": True},
                {"action": "click", "selector": "tr.zA td.a4W:visible", "timeout": 5000},
                {"action": "wait_for", "selector": ".mail-body", "timeout": 5000},
                {"action": "back"},
                {"action": "wait_for", "selector": "tr.zA:visible", "timeout": 5000},
                {"action": "scroll", "delta_y": 420, "steps": 6, "humanize": True},
                {"action": "wait", "seconds": 0.15},
            ],
        )
        assert task is not None
        assert ws.execute_task_sync(task.id, pm, bl) is True
        assert task.status == "completed"
        assert task.last_result == "OK (1/1 profiles)"
    finally:
        bl._active_sessions.clear()
        bl._controls.clear()
        stop_browser.set()
        owner_thread.join(10)
        server.shutdown()
        server.server_close()
        site_thread.join(5)

    assert any(r == "/" for r in requests_seen)
    assert any(r.startswith("/search?q=") and "v%C3%A0ng" in r for r in requests_seen), (
        requests_seen
    )
    assert "/article" in requests_seen
    assert "/gmail" in requests_seen
    assert "/mail/1" in requests_seen
    assert "ArrowDown" in keydowns_seen
    assert str(bridge.get("final_url", "")).startswith(f"{base_url}/gmail")
    assert float(bridge.get("inbox_scroll_top", 0)) > 0
    # First scroll on /gmail (right after top-left .article-link click on /search, before clicking any mail) must scroll #inbox-pane
    assert any(s > 0 for s in inbox_scrolls_before_click), inbox_scrolls_before_click


@pytest.mark.browser
def test_codex_s7_1_gmail_signed_out_and_empty_inbox_never_back_into_prior_history(
    tmp_path, monkeypatch
):
    from playwright.async_api import async_playwright

    from src.services.warming import scheduler as sched_mod

    chrome_exe = _resolve_live_chrome_exe()
    server, site_thread, requests_seen, _keydowns, _inbox_scrolls = _start_fixture_site()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    pm.add_profile("gmail-hist-prof", "", "macos", engine="chrome")
    ws = WarmingSchedulerService(file_path=str(tmp_path / "warming.json"))

    ready = threading.Event()
    stop_browser = threading.Event()
    bridge: dict[str, object] = {}

    async def _browser_owner():
        async with async_playwright() as pw:
            launch_kwargs: dict[str, object] = {"headless": True}
            if chrome_exe:
                launch_kwargs["executable_path"] = chrome_exe
            try:
                browser = await pw.chromium.launch(**launch_kwargs)
            except Exception as exc:  # pragma: no cover
                bridge["skip"] = str(exc)
                ready.set()
                return
            ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
            page = await ctx.new_page()
            # Prefill prior browser history on a reused tab: /older -> /previous
            await page.goto(f"{base_url}/older", wait_until="domcontentloaded")
            await page.goto(f"{base_url}/previous", wait_until="domcontentloaded")
            runner, port, token = await control.serve(ctx)
            bridge["port"] = port
            bridge["token"] = token
            bridge["page"] = page
            try:
                ready.set()
                while not stop_browser.is_set():
                    await asyncio.sleep(0.05)
                bridge["final_url"] = page.url
            finally:
                await runner.cleanup()
                await ctx.close()
                await browser.close()

    owner_thread = threading.Thread(target=lambda: asyncio.run(_browser_owner()), daemon=True)
    owner_thread.start()
    assert ready.wait(15)
    if "skip" in bridge:
        stop_browser.set()
        owner_thread.join(5)
        server.shutdown()
        server.server_close()
        site_thread.join(5)
        pytest.skip(f"Headless Chromium unavailable: {bridge['skip']}")

    bl = BrowserLauncher()
    bl._active_sessions["gmail-hist-prof"] = SimpleNamespace(poll=lambda: None)
    bl._session_routes["gmail-hist-prof"] = (
        bl.active_session_id("gmail-hist-prof"),
        LaunchRouteMetadata.from_profile(pm.profiles["gmail-hist-prof"]),
    )
    bl._controls["gmail-hist-prof"] = (int(bridge["port"]), str(bridge["token"]))

    def _short_gmail_playbook(entry_url: str) -> list[dict[str, object]]:
        steps = []
        for st in sched_mod.WARMING_SCENARIO_PLAYBOOKS["gmail_trust"]:
            s = dict(st)
            if s["action"] == "navigate":
                s["url"] = entry_url
            elif s["action"] == "click" and "timeout" in s:
                s["timeout"] = 2000
            elif "timeout" in s:
                s["timeout"] = 800
            steps.append(s)
        return steps

    orig_playbooks = dict(sched_mod.WARMING_SCENARIO_PLAYBOOKS)
    try:
        # 1. Signed-out page: fails cleanly, never goes Back into /previous or /older
        requests_seen.clear()
        monkeypatch.setattr(
            sched_mod,
            "WARMING_SCENARIO_PLAYBOOKS",
            {**orig_playbooks, "gmail_trust": _short_gmail_playbook(f"{base_url}/signed-out")},
        )
        t_out = ws.add_task("Signed Out Gmail", ["gmail-hist-prof"], preset="gmail_trust")
        assert ws.execute_task_sync(t_out.id, pm, bl, step_dwell_seconds=0.0) is False
        assert t_out.status == "failed"
        assert "No messages" not in t_out.last_result
        assert "/previous" not in requests_seen and "/older" not in requests_seen
        assert bl.control("gmail-hist-prof", "tabs")["tabs"][0]["url"].endswith("/signed-out")

        # 1b. Codex §9 #2: Sign-in page with generic div[role='main'] table must fail (never "No messages")
        requests_seen.clear()
        monkeypatch.setattr(
            sched_mod,
            "WARMING_SCENARIO_PLAYBOOKS",
            {
                **orig_playbooks,
                "gmail_trust": _short_gmail_playbook(f"{base_url}/signed-out-table"),
            },
        )
        t_out_tbl = ws.add_task("Signed Out Table Gmail", ["gmail-hist-prof"], preset="gmail_trust")
        assert ws.execute_task_sync(t_out_tbl.id, pm, bl, step_dwell_seconds=0.0) is False
        assert t_out_tbl.status == "failed"
        assert "No messages" not in t_out_tbl.last_result
        assert "/previous" not in requests_seen and "/older" not in requests_seen
        assert bl.control("gmail-hist-prof", "tabs")["tabs"][0]["url"].endswith("/signed-out-table")

        # 1c. Codex §11 #1: Session expires during Click 1 (valid inbox row -> /signed-out, subsequent /inbox -> 302 /signed-out)
        # Must fail immediately with zero message loads and no further inbox/message actions after session loss
        requests_seen.clear()
        monkeypatch.setattr(
            sched_mod,
            "WARMING_SCENARIO_PLAYBOOKS",
            {
                **orig_playbooks,
                "gmail_trust": _short_gmail_playbook(f"{base_url}/session-expire-inbox"),
            },
        )
        t_exp_click = ws.add_task(
            "Session Expire Click Gmail", ["gmail-hist-prof"], preset="gmail_trust"
        )
        assert ws.execute_task_sync(t_exp_click.id, pm, bl, step_dwell_seconds=0.0) is False
        assert t_exp_click.status == "failed"
        assert "OK" not in t_exp_click.last_result and "No messages" not in t_exp_click.last_result
        assert requests_seen == ["/session-expire-inbox", "/signed-out"], requests_seen
        assert "/previous" not in requests_seen and "/older" not in requests_seen
        assert bl.control("gmail-hist-prof", "tabs")["tabs"][0]["url"].endswith("/signed-out")

        # 1d. Codex §11 #1: Session expires on Return 1 (/mail/1 opened, Return 1 redirects -> /signed-out)
        # Must fail immediately on return verification with zero Click 2 / further message actions
        requests_seen.clear()
        monkeypatch.setattr(
            sched_mod,
            "WARMING_SCENARIO_PLAYBOOKS",
            {
                **orig_playbooks,
                "gmail_trust": _short_gmail_playbook(f"{base_url}/return-expire-inbox"),
            },
        )
        t_exp_ret = ws.add_task(
            "Session Expire Return Gmail", ["gmail-hist-prof"], preset="gmail_trust"
        )
        assert ws.execute_task_sync(t_exp_ret.id, pm, bl, step_dwell_seconds=0.0) is False
        assert t_exp_ret.status == "failed"
        assert "OK" not in t_exp_ret.last_result and "No messages" not in t_exp_ret.last_result
        assert requests_seen == [
            "/return-expire-inbox",
            "/mail/1",
            "/return-expire-inbox",
            "/signed-out",
        ], requests_seen
        assert "/mail/2" not in requests_seen
        assert "/previous" not in requests_seen and "/older" not in requests_seen
        assert bl.control("gmail-hist-prof", "tabs")["tabs"][0]["url"].endswith("/signed-out")

        # 2. Verified empty inbox: reports "No messages", never goes Back into /previous or /older
        requests_seen.clear()
        monkeypatch.setattr(
            sched_mod,
            "WARMING_SCENARIO_PLAYBOOKS",
            {**orig_playbooks, "gmail_trust": _short_gmail_playbook(f"{base_url}/gmail-empty")},
        )
        t_empty = ws.add_task("Empty Gmail", ["gmail-hist-prof"], preset="gmail_trust")
        assert ws.execute_task_sync(t_empty.id, pm, bl, step_dwell_seconds=0.0) is True
        assert t_empty.status == "completed"
        assert t_empty.last_result == "No messages (1/1 profiles)"
        assert "/previous" not in requests_seen and "/older" not in requests_seen
        assert bl.control("gmail-hist-prof", "tabs")["tabs"][0]["url"].endswith("/gmail-empty")

        # 2b. Codex §9 #1: history.replaceState message click on reused tab never pops into /previous or /older
        requests_seen.clear()
        _keydowns.clear()
        bl.control("gmail-hist-prof", "navigate", {"url": f"{base_url}/older"})
        bl.control("gmail-hist-prof", "navigate", {"url": f"{base_url}/previous"})
        requests_seen.clear()
        monkeypatch.setattr(
            sched_mod,
            "WARMING_SCENARIO_PLAYBOOKS",
            {**orig_playbooks, "gmail_trust": _short_gmail_playbook(f"{base_url}/replace-inbox")},
        )
        t_rep = ws.add_task("ReplaceState Gmail", ["gmail-hist-prof"], preset="gmail_trust")
        assert ws.execute_task_sync(t_rep.id, pm, bl, step_dwell_seconds=0.0) is True
        assert t_rep.status == "completed"
        assert t_rep.last_result == "OK (1/1 profiles)"
        assert "replace_1" in _keydowns and "replace_2" in _keydowns
        assert "/previous" not in requests_seen and "/older" not in requests_seen
        assert bl.control("gmail-hist-prof", "tabs")["tabs"][0]["url"].endswith("/replace-inbox")

        # 2c. Codex §9 #1: Gmail template copied to preset="script" on /gmail-empty never pops prior history
        bl.control("gmail-hist-prof", "navigate", {"url": f"{base_url}/older"})
        bl.control("gmail-hist-prof", "navigate", {"url": f"{base_url}/previous"})
        requests_seen.clear()
        copied_steps = _short_gmail_playbook(f"{base_url}/gmail-empty")
        t_script_empty = ws.add_task(
            "Copied Gmail Script Empty",
            ["gmail-hist-prof"],
            preset="script",
            script_steps=copied_steps,
        )
        assert ws.execute_task_sync(t_script_empty.id, pm, bl, step_dwell_seconds=0.0) is True
        assert t_script_empty.status == "completed"
        assert "/previous" not in requests_seen and "/older" not in requests_seen
        assert bl.control("gmail-hist-prof", "tabs")["tabs"][0]["url"].endswith("/gmail-empty")

        # 2d. Codex §13 #1: Unedited Gmail catalog template copied to preset="script" must ALSO fail closed
        # on auth redirect during Click 1 (even when /inbox recovers) instead of running the rest of the template.
        bl.control("gmail-hist-prof", "navigate", {"url": f"{base_url}/older"})
        bl.control("gmail-hist-prof", "navigate", {"url": f"{base_url}/previous"})
        requests_seen.clear()
        monkeypatch.setattr(sched_mod, "WARMING_SCENARIO_PLAYBOOKS", orig_playbooks)
        catalog_gmail = next(
            s["sample_steps"]
            for s in sched_mod.list_warming_scenarios()
            if s["id"] == "gmail_trust"
        )
        copied_redir_steps = []
        for st in catalog_gmail:
            s = dict(st)
            if s["action"] == "navigate":
                s["url"] = f"{base_url}/recoverable-signout-inbox"
            elif s["action"] == "click" and "timeout" in s:
                s["timeout"] = 2000
            elif "timeout" in s:
                s["timeout"] = 800
            copied_redir_steps.append(s)
        t_script_redir = ws.add_task(
            "Copied Gmail Script Auth Redirect",
            ["gmail-hist-prof"],
            preset="script",
            script_steps=copied_redir_steps,
        )
        assert ws.execute_task_sync(t_script_redir.id, pm, bl, step_dwell_seconds=0.0) is False
        assert t_script_redir.status == "failed"
        assert "OK" not in t_script_redir.last_result
        assert requests_seen == ["/recoverable-signout-inbox", "/signed-out"], requests_seen
        assert "/previous" not in requests_seen and "/older" not in requests_seen
        assert bl.control("gmail-hist-prof", "tabs")["tabs"][0]["url"].endswith("/signed-out")

        # 2e. Codex §13 #2: Final scroll triggers same-origin view change away from verified inbox (/other-message)
        # Must fail immediately without reporting OK or dispatching any late return.
        requests_seen.clear()
        monkeypatch.setattr(
            sched_mod,
            "WARMING_SCENARIO_PLAYBOOKS",
            {
                **orig_playbooks,
                "gmail_trust": _short_gmail_playbook(f"{base_url}/scroll-drift-inbox"),
            },
        )
        t_scroll_drift = ws.add_task(
            "Final Scroll Same-Origin Drift Gmail", ["gmail-hist-prof"], preset="gmail_trust"
        )
        assert ws.execute_task_sync(t_scroll_drift.id, pm, bl, step_dwell_seconds=0.0) is False
        assert t_scroll_drift.status == "failed"
        assert "OK" not in t_scroll_drift.last_result
        assert "/mail/1" in requests_seen and "/mail/2" in requests_seen
        assert requests_seen.count("/scroll-drift-inbox") == 3
        assert bl.control("gmail-hist-prof", "tabs")["tabs"][0]["url"].endswith("/other-message")

        # 2f. Codex §15 #1: Copied Gmail catalog template (preset="script") with an EXECUTED Click 2 whose result
        # stays on /inbox and arms /signed-out on the next scroll must fail at Step 23 with ZERO follow-up scrolls.
        requests_seen.clear()
        _keydowns.clear()
        copied_pending_steps = []
        for st in catalog_gmail:
            s = dict(st)
            if s["action"] == "navigate":
                s["url"] = f"{base_url}/click2-pending-inbox"
            elif "timeout" in s:
                s["timeout"] = 400
            copied_pending_steps.append(s)
        t_script_c2_pending = ws.add_task(
            "Copied Gmail Script Click2 Pending",
            ["gmail-hist-prof"],
            preset="script",
            script_steps=copied_pending_steps,
        )
        assert ws.execute_task_sync(t_script_c2_pending.id, pm, bl, step_dwell_seconds=0.0) is False
        assert t_script_c2_pending.status == "failed"
        assert "OK" not in t_script_c2_pending.last_result
        assert "click2_executed" in _keydowns
        assert "armed_scroll" not in _keydowns
        assert "/signed-out" not in requests_seen
        assert requests_seen == [
            "/click2-pending-inbox",
            "/mail/1",
            "/click2-pending-inbox",
        ], requests_seen

        # 2g. Codex §15 #1: Copied Gmail catalog template (preset="script") where Row 2 is genuinely missing
        # (1-email inbox) accepts the inbox fallback because Click 2 was confirmed not to dispatch (action_timeout).
        requests_seen.clear()
        copied_one_steps = []
        for st in catalog_gmail:
            s = dict(st)
            if s["action"] == "navigate":
                s["url"] = f"{base_url}/one-mail-inbox"
            elif "timeout" in s:
                s["timeout"] = 400
            copied_one_steps.append(s)
        t_script_one = ws.add_task(
            "Copied Gmail Script One Mail",
            ["gmail-hist-prof"],
            preset="script",
            script_steps=copied_one_steps,
        )
        assert ws.execute_task_sync(t_script_one.id, pm, bl, step_dwell_seconds=0.0) is True
        assert t_script_one.status == "completed"
        assert t_script_one.last_result == "OK (1/1 profiles)"
        assert requests_seen == [
            "/one-mail-inbox",
            "/mail/1",
            "/one-mail-inbox",
            "/one-mail-inbox",
        ], requests_seen

        # 2h. Codex §15 #1: Copied Gmail catalog template (preset="script") on normal 2-message /gmail succeeds.
        requests_seen.clear()
        copied_two_steps = []
        for st in catalog_gmail:
            s = dict(st)
            if s["action"] == "navigate":
                s["url"] = f"{base_url}/gmail"
            elif "timeout" in s:
                s["timeout"] = 400
            copied_two_steps.append(s)
        t_script_two = ws.add_task(
            "Copied Gmail Script Two Mails",
            ["gmail-hist-prof"],
            preset="script",
            script_steps=copied_two_steps,
        )
        assert ws.execute_task_sync(t_script_two.id, pm, bl, step_dwell_seconds=0.0) is True
        assert t_script_two.status == "completed"
        assert t_script_two.last_result == "OK (1/1 profiles)"
        assert "/mail/1" in requests_seen and "/mail/2" in requests_seen

        # 2i. Codex §17 #1: Copied Gmail catalog template with an intervening wait between Click 2 and its verifier
        # preserves confirmed no-dispatch missing-row verification on /one-mail-inbox.
        requests_seen.clear()
        copied_one_wait_steps = []
        for st in catalog_gmail:
            s = dict(st)
            if s["action"] == "navigate":
                s["url"] = f"{base_url}/one-mail-inbox"
            elif "timeout" in s:
                s["timeout"] = 400
            if (
                s["action"] == "wait_for"
                and s.get("selector") == sched_mod._GMAIL_CLICK2_VERIFY_SELECTOR
            ):
                copied_one_wait_steps.append({"action": "wait", "seconds": 0})
            copied_one_wait_steps.append(s)
        assert len(copied_one_wait_steps) == len(catalog_gmail) + 1
        t_script_one_wait = ws.add_task(
            "Copied Gmail Script One Mail With Wait",
            ["gmail-hist-prof"],
            preset="script",
            script_steps=copied_one_wait_steps,
        )
        assert ws.execute_task_sync(t_script_one_wait.id, pm, bl, step_dwell_seconds=0.0) is True
        assert t_script_one_wait.status == "completed"
        assert t_script_one_wait.last_result == "OK (1/1 profiles)"
        assert requests_seen == [
            "/one-mail-inbox",
            "/mail/1",
            "/one-mail-inbox",
            "/one-mail-inbox",
        ], requests_seen

        # 2j. Codex §17 #1: Paired executed-but-unverified Click 2 with an intervening wait between Click 2
        # and its verifier still fails closed before any follow-up scroll or return navigation.
        requests_seen.clear()
        _keydowns.clear()
        copied_pending_wait_steps = []
        for st in catalog_gmail:
            s = dict(st)
            if s["action"] == "navigate":
                s["url"] = f"{base_url}/click2-pending-inbox"
            elif "timeout" in s:
                s["timeout"] = 400
            if (
                s["action"] == "wait_for"
                and s.get("selector") == sched_mod._GMAIL_CLICK2_VERIFY_SELECTOR
            ):
                copied_pending_wait_steps.append({"action": "wait", "seconds": 0})
            copied_pending_wait_steps.append(s)
        assert len(copied_pending_wait_steps) == len(catalog_gmail) + 1
        t_script_pending_wait = ws.add_task(
            "Copied Gmail Script Click2 Pending With Wait",
            ["gmail-hist-prof"],
            preset="script",
            script_steps=copied_pending_wait_steps,
        )
        assert (
            ws.execute_task_sync(t_script_pending_wait.id, pm, bl, step_dwell_seconds=0.0) is False
        )
        assert t_script_pending_wait.status == "failed"
        assert "OK" not in t_script_pending_wait.last_result
        assert "click2_executed" in _keydowns
        assert "armed_scroll" not in _keydowns
        assert "/signed-out" not in requests_seen
        assert requests_seen == [
            "/click2-pending-inbox",
            "/mail/1",
            "/click2-pending-inbox",
        ], requests_seen

        # 3. Verified populated inbox: opens /mail/1 and /mail/2 and returns to /gmail without touching /previous
        requests_seen.clear()
        monkeypatch.setattr(
            sched_mod,
            "WARMING_SCENARIO_PLAYBOOKS",
            {**orig_playbooks, "gmail_trust": _short_gmail_playbook(f"{base_url}/gmail")},
        )
        t_ok = ws.add_task("Populated Gmail", ["gmail-hist-prof"], preset="gmail_trust")
        assert ws.execute_task_sync(t_ok.id, pm, bl, step_dwell_seconds=0.0) is True
        assert t_ok.status == "completed"
        assert t_ok.last_result == "OK (1/1 profiles)"
        assert "/mail/1" in requests_seen and "/mail/2" in requests_seen
        assert "/previous" not in requests_seen and "/older" not in requests_seen
        assert bl.control("gmail-hist-prof", "tabs")["tabs"][0]["url"].endswith("/gmail")
    finally:
        bl._active_sessions.clear()
        bl._controls.clear()
        stop_browser.set()
        owner_thread.join(10)
        server.shutdown()
        server.server_close()
        site_thread.join(5)


@pytest.mark.browser
def test_codex_s8_gmail_multipass_cutoff_and_wait_drift_real_chromium(tmp_path, monkeypatch):
    from pathlib import Path

    from playwright.async_api import async_playwright

    from src.core.env import env_get
    from src.services.warming import scheduler as sched_mod

    chrome_exe = _resolve_live_chrome_exe()
    chrome_home = env_get("CHROME_HOME")
    if chrome_home:
        assert chrome_exe is not None
        assert Path(chrome_exe).resolve().is_relative_to(Path(chrome_home).resolve())
    server, site_thread, requests_seen, _keydowns, _inbox_scrolls = _start_fixture_site()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    pm.add_profile("gmail-s8-prof", "", "macos", engine="chrome")
    ws = WarmingSchedulerService(file_path=str(tmp_path / "warming.json"))

    ready = threading.Event()
    stop_browser = threading.Event()
    bridge: dict[str, object] = {}

    async def _browser_owner():
        async with async_playwright() as pw:
            launch_kwargs: dict[str, object] = {"headless": True}
            if chrome_exe:
                launch_kwargs["executable_path"] = chrome_exe
            try:
                browser = await pw.chromium.launch(**launch_kwargs)
            except Exception as exc:  # pragma: no cover
                bridge["skip"] = str(exc)
                ready.set()
                return
            ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
            await ctx.new_page()
            runner, port, token = await control.serve(ctx)
            bridge["port"] = port
            bridge["token"] = token
            try:
                ready.set()
                while not stop_browser.is_set():
                    await asyncio.sleep(0.05)
            finally:
                await runner.cleanup()
                await ctx.close()
                await browser.close()

    owner_thread = threading.Thread(target=lambda: asyncio.run(_browser_owner()), daemon=True)
    owner_thread.start()
    assert ready.wait(15)
    if "skip" in bridge:
        stop_browser.set()
        owner_thread.join(5)
        server.shutdown()
        server.server_close()
        site_thread.join(5)
        pytest.skip(f"Headless Chromium unavailable: {bridge['skip']}")

    bl = BrowserLauncher()
    bl._active_sessions["gmail-s8-prof"] = SimpleNamespace(poll=lambda: None)
    bl._session_routes["gmail-s8-prof"] = (
        bl.active_session_id("gmail-s8-prof"),
        LaunchRouteMetadata.from_profile(pm.profiles["gmail-s8-prof"]),
    )
    bl._controls["gmail-s8-prof"] = (int(bridge["port"]), str(bridge["token"]))

    def _scaled_gmail_steps(
        entry_url: str, *, step10_wait_s: float = 0.05, step24_wait_s: float = 0.05
    ) -> list[dict[str, object]]:
        out: list[dict[str, object]] = []
        for idx, st in enumerate(sched_mod.WARMING_SCENARIO_PLAYBOOKS["gmail_trust"], 1):
            s = dict(st)
            if s["action"] == "navigate":
                s["url"] = entry_url
            elif s["action"] == "wait":
                s.pop("min_s", None)
                s.pop("max_s", None)
                if idx == 10:
                    s["seconds"] = step10_wait_s
                elif idx == 24:
                    s["seconds"] = step24_wait_s
                else:
                    s["seconds"] = 0.05
            elif s["action"] == "scroll":
                s["steps"] = 1
                s["humanize"] = False
            elif s["action"] == "click":
                s["humanize"] = False
            elif "timeout" in s:
                s["timeout"] = 800
            out.append(s)
        return out

    cancel_ev = threading.Event()
    try:
        # 1. Codex §8 #1: Pass 1 cuts off at Step 24 inside /mail/2 (before Pass 1 finishes) -> "timed_out".
        # Budget 30.0s keeps rem >= 15.0s through Step 23, then Step 24 truncates wait 25.0s.
        requests_seen.clear()
        out_p1 = ws._run_script_steps(
            "gmail-s8-prof",
            _scaled_gmail_steps(f"{base_url}/gmail", step10_wait_s=0.05, step24_wait_s=25.0),
            cancel_ev,
            bl,
            lambda _m: None,
            30.0,
            None,
            repeat_until_budget=True,
            require_opened_click=True,
        )
        assert out_p1 == "timed_out"
        assert "/mail/1" in requests_seen and "/mail/2" in requests_seen
        assert bl.control("gmail-s8-prof", "tabs")["tabs"][0]["url"].endswith("/mail/2")

        # 2. Codex §8 #2 (stable): Pass 1 completes all 32 steps, Pass 2 opens /mail/3 and cuts off mid-read -> "ok".
        # Budget 54.0s + step10=21.0s finishes Pass 1 (~20s left), Pass 2 opens /mail/3 with >=15s left,
        # and Step 10 (wait 21.0s) truncates mid-read -> live final probe passes -> "ok".
        requests_seen.clear()
        out_p2_ok = ws._run_script_steps(
            "gmail-s8-prof",
            _scaled_gmail_steps(f"{base_url}/gmail", step10_wait_s=21.0, step24_wait_s=0.05),
            cancel_ev,
            bl,
            lambda _m: None,
            54.0,
            None,
            repeat_until_budget=True,
            require_opened_click=True,
        )
        assert out_p2_ok == "ok"
        assert (
            "/mail/1" in requests_seen and "/mail/2" in requests_seen and "/mail/3" in requests_seen
        )
        assert bl.control("gmail-s8-prof", "tabs")["tabs"][0]["url"].endswith("/mail/3")

        # 3. Codex §8 #2 (wait drift): Pass 2 opens /mail-wait-drift/3, JS redirects to /unexpected-view during final wait -> "failed".
        requests_seen.clear()
        out_p2_drift = ws._run_script_steps(
            "gmail-s8-prof",
            _scaled_gmail_steps(
                f"{base_url}/gmail-wait-drift", step10_wait_s=21.0, step24_wait_s=0.05
            ),
            cancel_ev,
            bl,
            lambda _m: None,
            54.0,
            None,
            repeat_until_budget=True,
            require_opened_click=True,
        )
        assert out_p2_drift == "failed"
        assert "/mail-wait-drift/3" in requests_seen
        assert "/unexpected-view" in requests_seen
        assert bl.control("gmail-s8-prof", "tabs")["tabs"][0]["url"].endswith("/unexpected-view")
    finally:
        bl._active_sessions.clear()
        bl._controls.clear()
        stop_browser.set()
        owner_thread.join(10)
        server.shutdown()
        server.server_close()
        site_thread.join(5)


@pytest.mark.browser
def test_gmail_trust_humanized_bezier_scroll_random_rows_and_spa_back_real_chromium(
    tmp_path, monkeypatch
):
    from urllib.parse import unquote

    from playwright.async_api import async_playwright

    from src.services.warming import scheduler as sched_mod

    requests_seen: list[str] = []
    move_points: list[tuple[float, float]] = []
    click_events: list[dict[str, float]] = []
    wheel_deltas: list[float] = []
    opened_rows: list[int] = []
    return_mode = ["spa"]

    class SpaGmailHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/tel":
                qs = parse_qs(parsed.query)
                kind = qs.get("k", [""])[0]
                if kind == "move":
                    move_points.append((float(qs["x"][0]), float(qs["y"][0])))
                elif kind == "click":
                    row_idx = int(qs["row"][0])
                    opened_rows.append(row_idx)
                    click_events.append(
                        {
                            "row": float(row_idx),
                            "ox": float(qs["ox"][0]),
                            "oy": float(qs["oy"][0]),
                            "w": float(qs["w"][0]),
                            "h": float(qs["h"][0]),
                        }
                    )
                elif kind == "wheel":
                    wheel_deltas.append(float(qs["dy"][0]))
                elif kind == "note":
                    requests_seen.append("note:" + unquote(qs["v"][0]))
                self.send_response(204)
                self.end_headers()
                return
            if parsed.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            if parsed.path == "/entry-redirect-diff":
                requests_seen.append(parsed.path)
                self.send_response(302)
                self.send_header("Location", "/different")
                self.end_headers()
                return
            requests_seen.append(parsed.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            if parsed.path in ("/older", "/previous", "/signed-out"):
                self.wfile.write(f"<html><body><h1>{parsed.path}</h1></body></html>".encode())
                return
            if parsed.path == "/other-view":
                self.wfile.write(
                    b"<!doctype html><html><body>"
                    b"<button id='back-btn' onclick=\"fetch('/tel?k=note&v=other_view_clicked')\">Other</button>"
                    b"</body></html>"
                )
                return
            if parsed.path == "/different":
                self.wfile.write(
                    b"<!doctype html><html><body><div role='main'><table><tbody>"
                    b"<tr class='zA'><td class='a4W'><span class='bog'>Different Folder Mail</span></td></tr>"
                    b"</tbody></table></div></body></html>"
                )
                return
            if parsed.path == "/covered-save-form":
                body = (
                    "<!doctype html><html><body>"
                    "<div style='position:relative;width:240px;height:44px'>"
                    "<button id='save-btn' style='width:240px;height:44px' "
                    "onclick=\"fetch('/tel?k=note&v=save_hit').then(()=>{document.getElementById('saved').textContent='Saved!';});\">"
                    "Save</button>"
                    "<div style='position:absolute;top:0;left:0;width:104px;height:44px;z-index:2'></div>"
                    "<div style='position:absolute;top:0;right:0;width:104px;height:44px;z-index:2'></div>"
                    "</div>"
                    "<div id='saved'></div>"
                    "</body></html>"
                )
                self.wfile.write(body.encode("utf-8"))
                return
            mode_val = return_mode[0]
            rows_html = "".join(
                f"<tr class='zA'><td class='a4W' data-row='{i}' "
                f"onclick='openMsg(event, {i})'><span class='bog'>SPA Mail {i}</span></td></tr>"
                for i in range(1, 9)
            )
            body = (
                "<!doctype html><html><head><style>"
                "html,body{margin:0;height:100vh;overflow:hidden;display:flex;flex-direction:column}"
                "div[role='main']{flex:1;overflow-y:auto;height:100%}"
                "tr.zA td{height:110px;border-bottom:1px solid #ddd;cursor:pointer;padding:12px}"
                ".mail-body{height:1600px;padding:16px}"
                "</style></head><body>"
                "<div role='main' id='pane'></div>"
                "<script>"
                f"const BASE_PATH = {parsed.path!r};"
                f"const RETURN_MODE = {mode_val!r};"
                f"const ROWS_HTML = {rows_html!r};"
                "let moveTick = 0;"
                "window.addEventListener('mousemove', (e) => {"
                "  moveTick += 1;"
                "  if (moveTick <= 80) {"
                "    fetch('/tel?k=move&x=' + e.clientX.toFixed(1) + '&y=' + e.clientY.toFixed(1)).catch(()=>{});"
                "  }"
                "});"
                "window.addEventListener('wheel', (e) => {"
                "  fetch('/tel?k=wheel&dy=' + e.deltaY.toFixed(2)).catch(()=>{});"
                "});"
                "function renderInboxRows() {"
                "  document.getElementById('pane').innerHTML = '<table><tbody>' + ROWS_HTML + '</tbody></table>';"
                "}"
                "function openMsg(ev, idx) {"
                "  const td = ev.currentTarget;"
                "  const r = td.getBoundingClientRect();"
                "  const ox = ev.clientX - r.left;"
                "  const oy = ev.clientY - r.top;"
                "  fetch('/tel?k=click&row=' + idx + '&ox=' + ox.toFixed(2) + '&oy=' + oy.toFixed(2) + '&w=' + r.width.toFixed(2) + '&h=' + r.height.toFixed(2)).catch(()=>{});"
                "  location.hash = '#inbox/msg/' + idx;"
                "  document.getElementById('pane').innerHTML = "
                "    \"<div role='button' aria-label='Back to Inbox' id='back-btn' style='padding:12px;width:140px;background:#eee;cursor:pointer' onclick=\\\"fetch('/tel?k=note&v=decoy_back_clicked')\\\">Back to Inbox</div>\" +"
                '    "<h2 class=\'hP\'>SPA Subject " + idx + "</h2>" +'
                '    "<div data-message-id=\'m-" + idx + "\' class=\'a3s mail-body\'>Body " + idx + "</div>";'
                "}"
                "window.addEventListener('hashchange', () => {"
                "  if (location.hash === '#inbox') {"
                "    if (RETURN_MODE === 'signout') { location.href = '/signed-out'; return; }"
                "    if (RETURN_MODE === 'different') { location.href = '/different'; return; }"
                "    fetch('/tel?k=note&v=hash_spa_return').catch(()=>{});"
                "    renderInboxRows();"
                "  }"
                "});"
                "if (!location.hash) { history.replaceState(null, '', BASE_PATH + '#inbox'); }"
                "renderInboxRows();"
                "</script></body></html>"
            )
            self.wfile.write(body.encode("utf-8"))

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SpaGmailHandler)
    site_thread = threading.Thread(target=server.serve_forever, daemon=True)
    site_thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    from src.core.env import env_get

    chrome_exe = _resolve_live_chrome_exe()
    if env_get("CHROME_HOME"):
        assert chrome_exe is not None

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    pm.add_profile("gmail-stealth-prof", "", "macos", engine="chrome")
    ws = WarmingSchedulerService(file_path=str(tmp_path / "warming.json"))

    ready = threading.Event()
    stop_browser = threading.Event()
    bridge: dict[str, object] = {}

    async def _browser_owner():
        async with async_playwright() as pw:
            launch_kwargs: dict[str, object] = {"headless": True}
            if chrome_exe:
                launch_kwargs["executable_path"] = chrome_exe
            try:
                browser = await pw.chromium.launch(**launch_kwargs)
            except Exception as exc:  # pragma: no cover
                bridge["skip"] = str(exc)
                ready.set()
                return
            ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
            await ctx.new_page()
            runner, port, token = await control.serve(ctx)
            bridge["port"] = port
            bridge["token"] = token
            try:
                ready.set()
                while not stop_browser.is_set():
                    await asyncio.sleep(0.05)
            finally:
                await runner.cleanup()
                await ctx.close()
                await browser.close()

    owner_thread = threading.Thread(target=lambda: asyncio.run(_browser_owner()), daemon=True)
    owner_thread.start()
    assert ready.wait(15)
    if "skip" in bridge:
        stop_browser.set()
        owner_thread.join(5)
        server.shutdown()
        server.server_close()
        site_thread.join(5)
        pytest.skip(f"Headless Chromium unavailable: {bridge['skip']}")

    bl = BrowserLauncher()
    bl._active_sessions["gmail-stealth-prof"] = SimpleNamespace(poll=lambda: None)
    bl._session_routes["gmail-stealth-prof"] = (
        bl.active_session_id("gmail-stealth-prof"),
        LaunchRouteMetadata.from_profile(pm.profiles["gmail-stealth-prof"]),
    )
    bl._controls["gmail-stealth-prof"] = (int(bridge["port"]), str(bridge["token"]))

    def _fast_humanized_gmail(entry_url: str) -> list[dict[str, object]]:
        out: list[dict[str, object]] = []
        for st in sched_mod.WARMING_SCENARIO_PLAYBOOKS["gmail_trust"]:
            s = dict(st)
            if s["action"] == "navigate":
                s["url"] = entry_url
            elif s["action"] == "wait":
                s.pop("min_s", None)
                s.pop("max_s", None)
                s["seconds"] = 0.12
            elif s["action"] == "wait_for" and "timeout" in s:
                s["timeout"] = min(int(s["timeout"]), 2500)
            out.append(s)
        return out

    cancel_ev = threading.Event()
    try:
        # 1. Reused tab with prior history: verify Bezier click off dead-center, inertial wheel, unique rows, and single-GET hash SPA return (0 decoy Back clicks, 0 history.back())
        bl.control("gmail-stealth-prof", "navigate", {"url": f"{base_url}/older"})
        bl.control("gmail-stealth-prof", "navigate", {"url": f"{base_url}/previous"})
        requests_seen.clear()
        move_points.clear()
        click_events.clear()
        wheel_deltas.clear()
        opened_rows.clear()

        out_ok = ws._run_script_steps(
            "gmail-stealth-prof",
            _fast_humanized_gmail(f"{base_url}/gmail-spa#inbox"),
            cancel_ev,
            bl,
            lambda _m: None,
            55.0,
            None,
            repeat_until_budget=True,
            require_opened_click=True,
        )
        assert out_ok == "ok"
        assert requests_seen.count("/gmail-spa") == 1
        assert "note:hash_spa_return" in requests_seen
        assert "note:decoy_back_clicked" not in requests_seen
        assert "/older" not in requests_seen and "/previous" not in requests_seen
        assert len(opened_rows) >= 2
        assert len(opened_rows) == len(set(opened_rows))
        assert len(move_points) >= 8
        assert any(
            abs(ev["ox"] - ev["w"] / 2.0) > 2.0 or abs(ev["oy"] - ev["h"] / 2.0) > 2.0
            for ev in click_events
        )
        assert all(0.0 < ev["ox"] < ev["w"] and 0.0 < ev["oy"] < ev["h"] for ev in click_events)
        assert len(wheel_deltas) >= 6
        assert len({round(abs(d), 1) for d in wheel_deltas if abs(d) > 0.1}) > 1

        # 2. Return hashchange triggers redirect to /signed-out -> fail closed without clicking decoy Back or reloading /gmail-spa-return-signout
        requests_seen.clear()
        return_mode[0] = "signout"
        out_fail = ws._run_script_steps(
            "gmail-stealth-prof",
            _fast_humanized_gmail(f"{base_url}/gmail-spa-return-signout#inbox"),
            cancel_ev,
            bl,
            lambda _m: None,
            55.0,
            None,
            repeat_until_budget=True,
            require_opened_click=True,
        )
        assert out_fail == "failed"
        assert requests_seen == ["/gmail-spa-return-signout", "/signed-out"]
        assert "note:decoy_back_clicked" not in requests_seen

        # 3. Return triggers redirect to wrong same-origin folder (/different) with matching tr.zA rows -> fail closed
        requests_seen.clear()
        return_mode[0] = "different"
        out_diff = ws._run_script_steps(
            "gmail-stealth-prof",
            _fast_humanized_gmail(f"{base_url}/gmail-spa-return-diff#inbox"),
            cancel_ev,
            bl,
            lambda _m: None,
            55.0,
            None,
            repeat_until_budget=True,
            require_opened_click=True,
        )
        assert out_diff == "failed"
        assert requests_seen == ["/gmail-spa-return-diff", "/different"]
        assert bl.control("gmail-stealth-prof", "tabs")["tabs"][0]["url"].endswith("/different")

        # 4. Codex §11 #1: Single explicit navigate removes compound click, rejects removed param, and enforces expected_source_url
        bl.control("gmail-stealth-prof", "navigate", {"url": f"{base_url}/other-view"})
        requests_seen.clear()
        with pytest.raises(BrowserControlError) as exc_entry_drift:
            bl.control(
                "gmail-stealth-prof",
                "navigate",
                {
                    "url": f"{base_url}/gmail-spa#inbox",
                    "expected_source_url": f"{base_url}/gmail-spa#inbox/msg/1",
                },
            )
        assert exc_entry_drift.value.status == 422
        assert "note:other_view_clicked" not in requests_seen
        assert "/gmail-spa" not in requests_seen
        assert bl.control("gmail-stealth-prof", "tabs")["tabs"][0]["url"].endswith("/other-view")

        # 5. Codex §11 #2: Initial entry HTTP 302 same-origin redirect to wrong folder (/different) with tr.zA rows ->
        # fail closed BEFORE Click 1 (0 clicks, 0 extra navigations).
        requests_seen.clear()
        opened_rows.clear()
        out_entry_diff = ws._run_script_steps(
            "gmail-stealth-prof",
            _fast_humanized_gmail(f"{base_url}/entry-redirect-diff"),
            cancel_ev,
            bl,
            lambda _m: None,
            55.0,
            None,
            repeat_until_budget=True,
            require_opened_click=True,
        )
        assert out_entry_diff == "failed"
        assert opened_rows == []
        assert requests_seen == ["/entry-redirect-diff", "/different"]
        assert bl.control("gmail-stealth-prof", "tabs")["tabs"][0]["url"].endswith("/different")

        # 6. Codex §7 #2: Saved custom script click without explicit `humanize` keeps standard center locator click (3/3 Save OK)
        requests_seen.clear()
        t_saved = ws.add_task(
            "Saved Custom Script Save Center",
            ["gmail-stealth-prof"],
            preset="script",
            script_steps=[
                {"action": "navigate", "url": f"{base_url}/covered-save-form"},
                {"action": "click", "selector": "#save-btn", "timeout": 1500},
                {"action": "wait_for", "selector": "#saved:text-is('Saved!')", "timeout": 1500},
            ],
        )
        for _ in range(3):
            assert ws.execute_task_sync(t_saved.id, pm, bl) is True
            assert t_saved.status == "completed"
            assert t_saved.last_result == "OK (1/1 profiles)"
        assert requests_seen.count("note:save_hit") == 3
    finally:
        bl._active_sessions.clear()
        bl._controls.clear()
        stop_browser.set()
        owner_thread.join(10)
        server.shutdown()
        server.server_close()
        site_thread.join(5)
