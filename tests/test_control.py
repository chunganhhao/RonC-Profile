import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.routes import page
from src.models.profile import Profile
from src.services.browser.control import ControlError, PageController, _check_url
from src.services.browser.launcher import BrowserControlError


def test_page_api_preserves_manual_mode_error_code_and_detail():
    detail = "Browser was launched in no-CDP manual mode (page control disabled)."

    def control(*_args):
        raise BrowserControlError(detail, status=409, error_code="no_cdp_mode")

    app = FastAPI()
    app.include_router(page.router)
    app.dependency_overrides[page.get_profile_manager] = lambda: SimpleNamespace(
        get_profile=Profile
    )
    app.dependency_overrides[page.get_browser_launcher] = lambda: SimpleNamespace(control=control)

    response = TestClient(app).get("/browser/manual/page/screenshot")
    assert response.status_code == 409
    assert response.json() == {"detail": detail}
    assert response.headers.get("X-Browser-Error-Code") == "no_cdp_mode"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("example.com", "https://example.com"),
        ("http://a.vn/x", "http://a.vn/x"),
        ("about:blank", "about:blank"),
        ("localhost:8080/x", "https://localhost:8080/x"),
    ],
)
def test_allowed_urls(url, expected):
    assert _check_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "file:///C:/Windows/win.ini",
        "view-source:https://a.com",
        "javascript:alert(1)",
        "chrome://x",
        "about:config",
        "about:logins",
        "data:text/html,<script>alert(1)</script>",
    ],
)
def test_blocked_urls(url):
    with pytest.raises(ControlError):
        _check_url(url)


class FakePage:
    def __init__(self, url="about:blank"):
        self.url = url
        self.closed = False

    def is_closed(self):
        return self.closed

    async def title(self):
        return "T"

    async def goto(self, url, wait_until="load"):
        self.url = url

    async def close(self):
        self.closed = True

    async def bring_to_front(self):
        pass


class FakeContext:
    def __init__(self, n=1):
        self.pages = [FakePage(f"https://p{i}.test/") for i in range(n)]

    async def new_page(self):
        page = FakePage()
        self.pages.append(page)
        return page


def run(coro):
    return asyncio.run(coro)


def test_dispatch_rejects_unknown_action_and_bad_params():
    c = PageController(FakeContext())
    with pytest.raises(ControlError, match="Unknown action"):
        run(c.dispatch("rm_rf", {}))
    with pytest.raises(ControlError, match="Invalid parameters"):
        run(c.dispatch("navigate", {"nope": 1}))


def test_navigate_uses_active_tab():
    ctx = FakeContext(2)
    c = PageController(ctx)
    result = run(c.dispatch("navigate", {"url": "example.com"}))
    assert result == {"url": "https://example.com", "title": "T"}
    assert ctx.pages[-1].url == "https://example.com"


def test_reload_api_reloads_only_the_active_tab_and_checks_its_url():
    ctx = FakeContext(2)
    controller = PageController(ctx)
    run(controller.dispatch("tab_select", {"index": 0}))
    reloaded = []

    async def reload():
        reloaded.append(0)

    ctx.pages[0].reload = reload
    app = FastAPI()
    app.include_router(page.router)
    app.dependency_overrides[page.get_profile_manager] = lambda: SimpleNamespace(
        get_profile=Profile
    )

    def control(_name, action, params):
        try:
            return run(controller.dispatch(action, params))
        except ControlError as exc:
            raise BrowserControlError(str(exc), status=400) from exc

    app.dependency_overrides[page.get_browser_launcher] = lambda: SimpleNamespace(control=control)
    client = TestClient(app, base_url="http://127.0.0.1")
    response = client.post("/browser/demo/page/reload")
    assert response.status_code == 200
    assert response.json() == {"url": "https://p0.test/", "title": "T"}
    ctx.pages[0].url = "file:///tmp/private.html"
    assert client.post("/browser/demo/page/reload").status_code == 400
    assert reloaded == [0]


def test_tabs_select_and_close():
    ctx = FakeContext(2)
    c = PageController(ctx)
    tabs = run(c.dispatch("tab_select", {"index": 0}))["tabs"]
    assert [t["active"] for t in tabs] == [True, False]
    tabs = run(c.dispatch("tab_close", {"index": 0}))["tabs"]
    assert [t["url"] for t in tabs] == ["https://p1.test/"]
    with pytest.raises(ControlError, match="last tab"):
        run(c.dispatch("tab_close", {"index": 0}))
    with pytest.raises(ControlError, match="No tab"):
        run(c.dispatch("tab_select", {"index": 5}))


# ---------------------------------------------------------------------------
# Percent-encoded scheme bypass (fix 3)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "%66ile:///C:/Windows/win.ini",  # decodes to file:///...
        "java%73cript:alert(1)",  # decodes to javascript:...
        "%76iew-source:https://a.com",  # decodes to view-source:...
    ],
)
def test_percent_encoded_blocked_schemes(url):
    """Percent-encoded disallowed schemes must be caught before scheme detection."""
    with pytest.raises(ControlError):
        _check_url(url)


@pytest.mark.parametrize("url", ["[", "[]", "[::1", "http://[::1"])
def test_malformed_url_is_a_control_error(url):
    with pytest.raises(ControlError):
        _check_url(url)


def test_control_server_cancels_timed_out_action_and_serializes_uninterruptible():
    import threading
    from types import SimpleNamespace

    from src.services.browser import control
    from src.services.browser.launcher import BrowserControlError, BrowserLauncher

    release_uninterruptible = threading.Event()
    uninterruptible_entered = threading.Event()

    class TimedPage(FakePage):
        def __init__(self):
            super().__init__("https://start.test/")
            self.events: list[str] = []
            self.block_cancel = False

        async def goto(self, url, wait_until="load"):
            self.events.append("goto-started")
            if self.block_cancel:
                uninterruptible_entered.set()
                while not release_uninterruptible.is_set():
                    try:
                        await asyncio.sleep(0.02)
                    except asyncio.CancelledError:
                        # Simulate a Playwright RPC that ignores cancellation until completion.
                        continue
                self.events.append("goto-uninterruptible-effect")
                return
            await asyncio.sleep(5.0)
            self.events.append("goto-late-effect")

        async def go_back(self):
            self.events.append("back-effect")

    page = TimedPage()
    ctx = SimpleNamespace(pages=[page])
    ready = threading.Event()
    stop_loop = threading.Event()
    info: dict = {}

    def _serve():
        async def _run():
            runner, port, token = await control.serve(ctx)
            info["port"], info["token"] = port, token
            ready.set()
            while not stop_loop.is_set():
                await asyncio.sleep(0.02)
            await runner.cleanup()

        asyncio.run(_run())

    srv = threading.Thread(target=_serve, daemon=True)
    srv.start()
    assert ready.wait(3)

    bl = BrowserLauncher()
    bl._active_sessions["p"] = SimpleNamespace(poll=lambda: None)
    bl._controls["p"] = (info["port"], info["token"])
    try:
        # 1. Cancellable slow step times out deterministically with 504 and leaves no late effect.
        with pytest.raises(BrowserControlError) as exc1:
            bl.control("p", "navigate", {"url": "https://slow.test"}, timeout=0.2)
        assert exc1.value.status == 504
        assert page.events == ["goto-started"]

        # Subsequent action succeeds cleanly after cancellation settled.
        bl.control("p", "back", {}, timeout=1.0)
        assert page.events == ["goto-started", "back-effect"]

        # 2. Uninterruptible step holds action_lock after 504 so next action cannot overlap it.
        page.events.clear()
        page.block_cancel = True
        with pytest.raises(BrowserControlError) as exc2:
            bl.control("p", "navigate", {"url": "https://stuck.test"}, timeout=0.2)
        assert exc2.value.status == 504
        assert uninterruptible_entered.is_set()

        with pytest.raises(BrowserControlError) as exc_busy:
            bl.control("p", "back", {}, timeout=0.15)
        assert exc_busy.value.status == 504
        assert "Previous browser action is still running" in str(exc_busy.value)
        assert page.events == ["goto-started"]

        release_uninterruptible.set()
        # Wait briefly for uninterruptible coroutine to finish and release action_lock.
        for _ in range(50):
            try:
                bl.control("p", "back", {}, timeout=0.5)
                break
            except BrowserControlError:
                threading.Event().wait(0.02)
        assert page.events == ["goto-started", "goto-uninterruptible-effect", "back-effect"]
    finally:
        bl._active_sessions.clear()
        bl._controls.clear()
        release_uninterruptible.set()
        stop_loop.set()
        srv.join(3)


def test_control_server_skips_dispatch_when_deadline_already_expired(monkeypatch):
    import threading
    from types import SimpleNamespace

    from src.services.browser import control
    from src.services.browser.launcher import BrowserControlError, BrowserLauncher

    class WatchPage(FakePage):
        def __init__(self):
            super().__init__("https://start.test/")
            self.events: list[str] = []

        async def go_back(self):
            self.events.append("back-effect")

    page = WatchPage()
    ctx = SimpleNamespace(pages=[page])
    ready = threading.Event()
    stop_loop = threading.Event()
    info: dict = {}

    def _serve():
        async def _run():
            runner, port, token = await control.serve(ctx)
            info["port"], info["token"] = port, token
            ready.set()
            while not stop_loop.is_set():
                await asyncio.sleep(0.02)
            await runner.cleanup()

        asyncio.run(_run())

    srv = threading.Thread(target=_serve, daemon=True)
    srv.start()
    assert ready.wait(3)

    # First call sets deadline = 100.0 + 0.1 = 100.1; second call after lock is 100.101 -> expired.
    ticks = iter([100.0, 100.101])
    monkeypatch.setattr(control, "_monotonic", lambda: next(ticks, 100.2))

    bl = BrowserLauncher()
    bl._active_sessions["p"] = SimpleNamespace(poll=lambda: None)
    bl._controls["p"] = (info["port"], info["token"])
    try:
        with pytest.raises(BrowserControlError) as exc:
            bl.control("p", "back", {}, timeout=0.1)
        assert exc.value.status == 504
        assert exc.value.error_code == "deadline_expired"
        assert page.events == []
    finally:
        bl._active_sessions.clear()
        bl._controls.clear()
        stop_loop.set()
        srv.join(3)


def test_control_server_rejects_closed_target_on_tab_select_and_require_current():
    import threading
    from types import SimpleNamespace

    from src.services.browser import control
    from src.services.browser.launcher import BrowserControlError, BrowserLauncher

    class TabStub:
        def __init__(self, url: str, *, close_on_front: bool = False):
            self.url = url
            self.closed = False
            self.close_on_front = close_on_front
            self.events: list[str] = []

        def is_closed(self):
            return self.closed

        async def title(self):
            return self.url

        async def bring_to_front(self):
            self.events.append("bring_to_front")
            if self.close_on_front:
                self.closed = True

        async def go_back(self):
            self.events.append("back")

    tab0 = TabStub("https://base.test/")
    tab1 = TabStub("https://popup-close.test/", close_on_front=True)
    tab2 = TabStub("https://popup-open.test/")
    ctx = SimpleNamespace(pages=[tab0, tab1, tab2])
    ready = threading.Event()
    stop_loop = threading.Event()
    info: dict = {}

    def _serve():
        async def _run():
            runner, port, token = await control.serve(ctx)
            info["port"], info["token"] = port, token
            ready.set()
            while not stop_loop.is_set():
                await asyncio.sleep(0.02)
            await runner.cleanup()

        asyncio.run(_run())

    srv = threading.Thread(target=_serve, daemon=True)
    srv.start()
    assert ready.wait(3)

    bl = BrowserLauncher()
    bl._active_sessions["p"] = SimpleNamespace(poll=lambda: None)
    bl._controls["p"] = (info["port"], info["token"])
    try:
        # 1. Invalid require_current type -> HTTP 400
        with pytest.raises(BrowserControlError) as exc_bad:
            bl.control("p", "tabs", {}, require_current="yes")  # type: ignore[arg-type]
        assert exc_bad.value.status == 400

        # 2. tab_select silently closes target during bring_to_front -> 422 state_uncertain
        with pytest.raises(BrowserControlError) as exc_sel:
            bl.control("p", "tab_select", {"index": 1})
        assert exc_sel.value.status == 422
        assert exc_sel.value.error_code == "state_uncertain"
        assert exc_sel.value.unknown_state is True
        assert tab0.events == []

        # 3. Selecting open tab2 succeeds; closing it before require_current=True aborts cleanly
        res = bl.control("p", "tab_select", {"index": 1})  # tab1 is closed, so index 1 is tab2
        assert res["tabs"][1]["active"] is True
        tab2.closed = True
        with pytest.raises(BrowserControlError) as exc_pin:
            bl.control("p", "back", {}, require_current=True)
        assert exc_pin.value.status == 422
        assert exc_pin.value.error_code == "state_uncertain"
        assert exc_pin.value.unknown_state is True
        assert tab0.events == []

        # 4. require_current=False still falls back to remaining open tab0
        bl.control("p", "back", {}, require_current=False)
        assert tab0.events == ["back"]

        # 5. target_page_id validates type/non-empty and rejects tab_select switch while open
        with pytest.raises(BrowserControlError) as exc_bad_pid:
            bl.control("p", "tabs", {}, target_page_id="")
        assert exc_bad_pid.value.status == 400

        res_back, pid2 = bl.control("p", "back", {}, return_page_id=True)
        assert res_back["url"] == "https://base.test/"
        assert isinstance(pid2, str) and pid2

        # Open a second tab and switch active tab to index 1 while original tab0 stays open
        ctx.pages = [tab0, TabStub("https://other.test/")]
        tab0_events_before = len(tab0.events)
        _, pid0 = bl.control("p", "tab_select", {"index": 0}, return_page_id=True)
        bl.control("p", "tab_select", {"index": 1})
        with pytest.raises(BrowserControlError) as exc_switched:
            bl.control("p", "back", {}, require_current=True, target_page_id=pid0)
        assert exc_switched.value.status == 422
        assert exc_switched.value.error_code == "state_uncertain"
        assert exc_switched.value.unknown_state is True
        assert ctx.pages[1].events == ["bring_to_front"]
        assert len(tab0.events) == tab0_events_before + 1  # bring_to_front only

        # Switching back to tab0 restores pid0 identity so back succeeds
        bl.control("p", "tab_select", {"index": 0})
        bl.control("p", "back", {}, require_current=True, target_page_id=pid0)
        assert tab0.events[-1] == "back"
    finally:
        bl._active_sessions.clear()
        bl._controls.clear()
        stop_loop.set()
        srv.join(3)


@pytest.mark.parametrize("presented", ["mật-khẩu", "\udcff\udcfe", "wrong", ""])
def test_control_server_answers_401_to_a_wrong_or_non_ascii_token(presented):
    from aiohttp.test_utils import TestClient as AioClient
    from aiohttp.test_utils import TestServer

    from src.services.browser import control

    async def post() -> tuple[int, int]:
        app = control.build_app(control.PageController(SimpleNamespace(pages=[])), "s3cret")
        async with AioClient(TestServer(app)) as client:
            route = next(r.resource.canonical for r in app.router.routes())
            headers = {control.TOKEN_HEADER: presented} if presented else {}
            wrong = await client.post(route, json={}, headers=headers)
            right = await client.post(route, json={}, headers={control.TOKEN_HEADER: "s3cret"})
            return wrong.status, right.status

    wrong, right = asyncio.run(post())
    assert wrong == 401
    assert right != 401


def test_screenshot_passes_css_scale_when_supported_and_falls_back_otherwise():
    calls: list[dict] = []

    class ScaleAwarePage(FakePage):
        async def screenshot(self, *, full_page=False, type="png", scale=None):
            calls.append({"full_page": full_page, "type": type, "scale": scale})
            return b"\x89PNG"

    class LegacyPage(FakePage):
        async def screenshot(self, *, full_page=False, type="png"):
            calls.append({"full_page": full_page, "type": type})
            return b"\x89PNG"

    ctx_scale = SimpleNamespace(pages=[ScaleAwarePage("https://example.test/")])
    res1 = run(PageController(ctx_scale).dispatch("screenshot", {"full_page": False}))
    assert res1["png_base64"]
    assert calls[-1] == {"full_page": False, "type": "png", "scale": "css"}

    ctx_legacy = SimpleNamespace(pages=[LegacyPage("https://example.test/")])
    res2 = run(PageController(ctx_legacy).dispatch("screenshot", {"full_page": False}))
    assert res2["png_base64"]
    assert calls[-1] == {"full_page": False, "type": "png"}


def test_click_at_humanize_calls_human_click_at(monkeypatch):
    seen: list[tuple[float, float]] = []

    async def fake_human_click_at(_page, x, y):
        seen.append((x, y))

    import chrome_engine.stealth as stealth

    monkeypatch.setattr(stealth, "human_click_at", fake_human_click_at)
    ctx = FakeContext(1)
    res = run(PageController(ctx).dispatch("click_at", {"x": 320.5, "y": 144.25, "humanize": True}))
    assert res["url"] == "https://p0.test/"
    assert seen == [(320.5, 144.25)]


def test_screencast_endpoint_streams_frames_and_cleans_up():
    from aiohttp import ClientSession
    from aiohttp.test_utils import TestServer

    from src.services.browser.control import TOKEN_HEADER, build_app

    events: list[str] = []

    class FakeCDP:
        def __init__(self):
            self._handlers: dict[str, list] = {}

        def on(self, name, fn):
            self._handlers.setdefault(name, []).append(fn)

        async def send(self, method, params=None):
            events.append(method)
            if method == "Page.startScreencast":
                for fn in self._handlers.get("Page.screencastFrame", []):
                    fn(
                        {
                            "sessionId": 77,
                            "data": "ZmFrZS1qcGVn",
                            "metadata": {"deviceWidth": 900, "deviceHeight": 520},
                        }
                    )

        async def detach(self):
            events.append("detach")

    class CdpContext(FakeContext):
        async def new_cdp_session(self, _page):
            events.append("new_cdp_session")
            return FakeCDP()

    class FailingCdpContext(FakeContext):
        async def new_cdp_session(self, _page):
            raise RuntimeError("CDP not supported on Firefox")

    async def scenario():
        # Unsupported context returns 501 (both missing method and raising new_cdp_session)
        no_cdp_app = build_app(PageController(FakeContext(1)), "tok")
        async with (
            TestServer(no_cdp_app) as srv,
            ClientSession() as sess,
            sess.get(
                f"http://{srv.host}:{srv.port}/screencast", headers={TOKEN_HEADER: "tok"}
            ) as resp,
        ):
            assert resp.status == 501

        fail_cdp_app = build_app(PageController(FailingCdpContext(1)), "tok")
        async with (
            TestServer(fail_cdp_app) as srv,
            ClientSession() as sess,
            sess.get(
                f"http://{srv.host}:{srv.port}/screencast", headers={TOKEN_HEADER: "tok"}
            ) as resp,
        ):
            assert resp.status == 501

        # CDP context streams frame event, acks, and cleans up on disconnect
        cdp_app = build_app(PageController(CdpContext(1)), "tok")
        async with TestServer(cdp_app) as srv, ClientSession() as sess:
            async with sess.get(
                f"http://{srv.host}:{srv.port}/screencast", headers={TOKEN_HEADER: "wrong"}
            ) as bad_resp:
                assert bad_resp.status == 401
            async with sess.get(
                f"http://{srv.host}:{srv.port}/screencast", headers={TOKEN_HEADER: "tok"}
            ) as resp:
                assert resp.status == 200
                chunk = await resp.content.readuntil(b"\n\n")
                text = chunk.decode("utf-8")
                assert "event: frame" in text
                assert "ZmFrZS1qcGVn" in text
                assert '"width": 900' in text
                assert '"height": 520' in text
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert "new_cdp_session" in events
    assert "Page.startScreencast" in events
    assert "Page.screencastFrameAck" in events
    assert "Page.stopScreencast" in events
    assert "detach" in events


def test_screencast_isolates_tab_switch_frames_and_cleans_up_prepare_error(monkeypatch):
    import contextlib

    import aiohttp
    from aiohttp import ClientSession, web
    from aiohttp.test_utils import TestServer

    from src.services.browser.control import TOKEN_HEADER, build_app

    sessions: list[dict] = []
    ack_cancelled: list[bool] = []

    class MultiCDP:
        def __init__(self, page):
            self.page = page
            self.handlers: dict[str, list] = {}
            self.stopped = 0
            self.detached = 0
            self.info = {
                "page": page,
                "stopped": 0,
                "detached": 0,
                "cdp": self,
            }
            sessions.append(self.info)

        def on(self, name, fn):
            self.handlers.setdefault(name, []).append(fn)

        def emit(self, data: str, session_id: int = 1):
            for fn in self.handlers.get("Page.screencastFrame", []):
                fn(
                    {
                        "sessionId": session_id,
                        "data": data,
                        "metadata": {"deviceWidth": 800, "deviceHeight": 600},
                    }
                )

        async def send(self, method, params=None):
            if method == "Page.startScreencast":
                tag = getattr(self.page, "tag", "X")
                self.emit(f"{tag}0", session_id=10)
                if tag == "A":
                    self.emit("A1", session_id=11)
            elif method == "Page.screencastFrameAck":
                try:
                    await asyncio.sleep(5)
                except asyncio.CancelledError:
                    ack_cancelled.append(True)
                    raise
            elif method == "Page.stopScreencast":
                self.stopped += 1
                self.info["stopped"] += 1

        async def detach(self):
            self.detached += 1
            self.info["detached"] += 1

    class TwoTabCtx(FakeContext):
        def __init__(self, fail_second: bool = False):
            super().__init__(2)
            self.pages[0].tag = "A"
            self.pages[1].tag = "B"
            self.fail_second = fail_second

        async def new_cdp_session(self, page):
            if self.fail_second and getattr(page, "tag", "") == "B":
                raise RuntimeError("reattach boom")
            return MultiCDP(page)

    async def scenario_tab_switch():
        ctx = TwoTabCtx()
        ctrl = PageController(ctx)
        orig_write = web.StreamResponse.write
        switched = {"done": False}

        async def intercept_write(self, data):
            res = await orig_write(self, data)
            if not switched["done"] and b'"data": "A0"' in data:
                switched["done"] = True
                # Switch active tab right after A0 is sent while A1 is still queued.
                ctrl._current = ctx.pages[1]
                # Fire a late callback from old session A too; must be ignored.
                sessions[0]["cdp"].emit("A_LATE", session_id=99)
            return res

        monkeypatch.setattr(web.StreamResponse, "write", intercept_write)
        app = build_app(ctrl, "tok")
        async with (
            TestServer(app) as srv,
            ClientSession() as sess,
            sess.get(
                f"http://{srv.host}:{srv.port}/screencast", headers={TOKEN_HEADER: "tok"}
            ) as resp,
        ):
            assert resp.status == 200
            first = (await resp.content.readuntil(b"\n\n")).decode("utf-8")
            assert '"data": "A0"' in first
            second = (await resp.content.readuntil(b"\n\n")).decode("utf-8")
            assert '"data": "B0"' in second
            assert "A1" not in second and "A_LATE" not in second
        monkeypatch.setattr(web.StreamResponse, "write", orig_write)
        await asyncio.sleep(0.05)

    asyncio.run(scenario_tab_switch())
    assert len(sessions) == 2
    assert sessions[0]["stopped"] == 1 and sessions[0]["detached"] == 1
    assert sessions[1]["stopped"] == 1 and sessions[1]["detached"] == 1
    assert ack_cancelled

    # Reattach failure emits event: error and terminates stream cleanly
    async def scenario_reattach_fail():
        ctx = TwoTabCtx(fail_second=True)
        ctrl = PageController(ctx)
        app = build_app(ctrl, "tok")
        async with (
            TestServer(app) as srv,
            ClientSession() as sess,
            sess.get(
                f"http://{srv.host}:{srv.port}/screencast", headers={TOKEN_HEADER: "tok"}
            ) as resp,
        ):
            assert resp.status == 200
            first = (await resp.content.readuntil(b"\n\n")).decode("utf-8")
            assert '"data": "A0"' in first
            ctrl._current = ctx.pages[1]
            tail = (await resp.content.read()).decode("utf-8")
            assert "event: error" in tail and "reattach_failed" in tail

    asyncio.run(scenario_reattach_fail())

    # Disconnect during resp.prepare() still stops, detaches once, and awaits cancelled ACKs
    prep_sessions: list[dict] = []

    async def boom_prepare(self, request):
        raise ConnectionResetError("client vanished during prepare")

    monkeypatch.setattr(web.StreamResponse, "prepare", boom_prepare)

    async def scenario_prepare_error():
        sessions.clear()
        ctx = TwoTabCtx()
        ctrl = PageController(ctx)
        app = build_app(ctrl, "tok")
        async with TestServer(app) as srv, ClientSession() as sess:
            with contextlib.suppress(aiohttp.ClientError):
                async with sess.get(
                    f"http://{srv.host}:{srv.port}/screencast", headers={TOKEN_HEADER: "tok"}
                ):
                    pass
        prep_sessions.extend(sessions)

    asyncio.run(scenario_prepare_error())
    # Verify every session created before prepare() failure stopped and detached exactly once.
    assert prep_sessions
    assert all(s["stopped"] == 1 and s["detached"] == 1 for s in prep_sessions)


def test_stream_page_sets_sock_read_timeout_and_closes_on_timeout(monkeypatch):
    from types import SimpleNamespace

    import aiohttp
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.api.dependencies import get_browser_launcher, get_profile_manager
    from src.api.routes.page import router as page_router

    captured = {"timeout": None, "released": 0, "closed": 0}

    class FakeContent:
        def iter_any(self):
            async def _it():
                yield b"event: frame\ndata: {}\n\n"
                raise asyncio.TimeoutError("sock_read timeout")

            return _it()

    class FakeResp:
        status = 200
        content = FakeContent()

        def release(self):
            captured["released"] += 1

    class FakeSession:
        def __init__(self, **_kwargs):
            pass

        async def get(self, url, headers=None, timeout=None):
            captured["timeout"] = timeout
            return FakeResp()

        async def close(self):
            captured["closed"] += 1

    monkeypatch.setattr(aiohttp, "ClientSession", FakeSession)

    app = FastAPI()
    app.include_router(page_router, prefix="/api/v1")
    app.dependency_overrides[get_profile_manager] = lambda: SimpleNamespace(
        profiles={"p1": SimpleNamespace(name="p1")}, get_profile=lambda n: SimpleNamespace(name=n)
    )
    app.dependency_overrides[get_browser_launcher] = lambda: SimpleNamespace(
        control_endpoint=lambda _n: (12345, "tok")
    )

    client = TestClient(app, base_url="http://127.0.0.1")
    with client.stream("GET", "/api/v1/browser/p1/page/stream") as resp:
        assert resp.status_code == 200
        body = b"".join(resp.iter_bytes())
    assert b"event: frame" in body
    assert captured["timeout"] is not None
    assert captured["timeout"].sock_connect == 5.0
    assert captured["timeout"].sock_read == 15.0
    assert captured["released"] == 1
    assert captured["closed"] == 1


def test_screencast_start_failure_after_frame_cancels_acks_and_blocks_late_tasks():
    from aiohttp import ClientSession
    from aiohttp.test_utils import TestServer

    from src.services.browser.control import TOKEN_HEADER, build_app

    ack_cancelled = 0
    ack_started = 0
    detached = 0
    holder: dict = {}

    class StartFailCDP:
        def __init__(self, page):
            self.page = page
            self.handlers: dict[str, list] = {}
            holder["cdp"] = self

        def on(self, name, fn):
            self.handlers.setdefault(name, []).append(fn)

        def emit(self, data: str, session_id: int):
            for fn in self.handlers.get("Page.screencastFrame", []):
                fn({"sessionId": session_id, "data": data})

        async def send(self, method, params=None):
            nonlocal ack_cancelled, ack_started
            if method == "Page.startScreencast":
                self.emit("PRE_FAIL_FRAME", session_id=7)
                await asyncio.sleep(0)
                raise RuntimeError("startScreencast boom")
            elif method == "Page.screencastFrameAck":
                ack_started += 1
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    ack_cancelled += 1
                    raise

        async def detach(self):
            nonlocal detached
            detached += 1

    class StartFailCtx(FakeContext):
        async def new_cdp_session(self, page):
            return StartFailCDP(page)

    async def scenario():
        ctrl = PageController(StartFailCtx(1))
        app = build_app(ctrl, "tok")
        before_tasks = set(asyncio.all_tasks())
        async with (
            TestServer(app) as srv,
            ClientSession() as sess,
            sess.get(
                f"http://{srv.host}:{srv.port}/screencast", headers={TOKEN_HEADER: "tok"}
            ) as resp,
        ):
            assert resp.status == 501
        # Late frame after failed start must not spawn any new ACK tasks.
        holder["cdp"].emit("LATE_AFTER_FAIL", session_id=8)
        await asyncio.sleep(0)
        leaked = [t for t in asyncio.all_tasks() - before_tasks if not t.done()]
        assert leaked == []

    asyncio.run(scenario())
    assert detached == 1
    assert ack_started == 1
    assert ack_cancelled == 1


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
def test_stream_page_cleans_up_when_asgi_send_fails_on_start(monkeypatch, spec_version):
    from types import SimpleNamespace

    import aiohttp

    from src.api.routes.page import stream_page

    state = {"released": 0, "closed": 0}

    class FakeContent:
        def iter_any(self):
            async def _it():
                raise AssertionError("generator must not run when start send fails")
                yield b""  # pragma: no cover

            return _it()

    class FakeResp:
        status = 200
        content = FakeContent()

        def release(self):
            state["released"] += 1

    class FakeSession:
        def __init__(self, **_kwargs):
            pass

        async def get(self, url, headers=None, timeout=None):
            return FakeResp()

        async def close(self):
            state["closed"] += 1

    monkeypatch.setattr(aiohttp, "ClientSession", FakeSession)

    async def scenario():
        pm = SimpleNamespace(
            profiles={"p1": SimpleNamespace(name="p1")},
            get_profile=lambda n: SimpleNamespace(name=n),
        )
        bl = SimpleNamespace(control_endpoint=lambda _n: (12345, "tok"))
        resp = await stream_page("p1", pm=pm, bl=bl)

        scope = {"type": "http", "asgi": {"spec_version": spec_version}}

        async def receive():
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

        async def send(msg):
            if msg["type"] == "http.response.start":
                raise OSError("client disconnected before headers")

        from starlette.requests import ClientDisconnect

        with pytest.raises((OSError, ClientDisconnect)):
            await resp(scope, receive, send)

        # Immediate cleanup without relying on GC or generator finalization.
        assert state["released"] == 1
        assert state["closed"] == 1

    asyncio.run(scenario())


def test_tabs_tab_select_and_screenshot_expose_page_id(monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.api.dependencies import get_browser_launcher, get_profile_manager
    from src.api.routes.page import router as page_router

    ctx = FakeContext(2)

    async def _fake_shot(*, full_page=False, type="png"):
        return b"\x89PNG\r\n\x1a\n"

    for p in ctx.pages:
        p.screenshot = _fake_shot
    ctrl = PageController(ctx)

    tabs_res = run(ctrl.dispatch("tabs", {}))
    assert len(tabs_res["tabs"]) == 2
    assert all(isinstance(t.get("page_id"), str) and t["page_id"] for t in tabs_res["tabs"])

    sel_res = run(ctrl.dispatch("tab_select", {"index": 1}))
    assert sel_res["tabs"][1]["active"] is True
    assert sel_res["tabs"][1]["page_id"] == tabs_res["tabs"][1]["page_id"]

    shot_res = run(ctrl.dispatch("screenshot", {"full_page": False, "include_tabs_revision": True}))
    assert shot_res["page_id"] == tabs_res["tabs"][1]["page_id"]

    app = FastAPI()
    app.include_router(page_router, prefix="/api/v1")
    app.dependency_overrides[get_profile_manager] = lambda: SimpleNamespace(
        profiles={"p1": SimpleNamespace(name="p1")}, get_profile=lambda n: SimpleNamespace(name=n)
    )
    app.dependency_overrides[get_browser_launcher] = lambda: SimpleNamespace(
        control=lambda _n, _a, _p: shot_res
    )
    r = TestClient(app).get("/api/v1/browser/p1/page/screenshot")
    assert r.status_code == 200
    assert r.headers.get("X-Viewer-Page-Id") == tabs_res["tabs"][1]["page_id"]
    assert r.headers.get("X-Viewer-Tabs-Revision") == shot_res["tabs_revision"]


def test_page_input_routes_enforce_target_page_id_and_validate():
    import json
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.api.dependencies import get_browser_launcher, get_profile_manager
    from src.core.container import Container
    from src.services.browser.control import PartialActionError
    from src.services.browser.launcher import BrowserControlError

    ctx = FakeContext(2)
    for pg in ctx.pages:
        pg.actions = []

        async def _click(x, y, _pg=pg):
            _pg.actions.append(("click_at", x, y))

        async def _goto(url, wait_until="load", _pg=pg):
            _pg.url = url
            _pg.actions.append(("goto", url))

        async def _go_back(_pg=pg):
            _pg.actions.append(("back",))

        async def _reload(_pg=pg):
            _pg.actions.append(("reload",))

        pg.mouse = SimpleNamespace(click=_click)
        pg.goto = _goto
        pg.go_back = _go_back
        pg.reload = _reload
    ctrl = PageController(ctx)
    tabs = run(ctrl.dispatch("tabs", {}))["tabs"]
    pid_a, pid_b = tabs[0]["page_id"], tabs[1]["page_id"]
    run(ctrl.dispatch("tab_select", {"index": 1}))  # active is B

    calls: list[tuple[str, str | None]] = []

    def _fake_control(_name, action, params=None, *, target_page_id=None):
        calls.append((action, target_page_id))
        try:
            return run(ctrl.dispatch(action, params or {}, target_page_id=target_page_id))
        except PartialActionError as exc:
            raise BrowserControlError(
                str(exc), status=422, error_code="state_uncertain", unknown_state=True
            ) from exc

    app = create_app(Container())
    app.dependency_overrides[get_profile_manager] = lambda: SimpleNamespace(
        profiles={"p1": SimpleNamespace(name="p1")}, get_profile=lambda n: SimpleNamespace(name=n)
    )
    app.dependency_overrides[get_browser_launcher] = lambda: SimpleNamespace(control=_fake_control)
    client = TestClient(app, base_url="http://127.0.0.1")

    # Mismatched target_page_id (A while active is B) must reject with 422 state_uncertain & zero side effects.
    for path, payload in (
        ("/api/v1/browser/p1/page/click-at", {"x": 10, "y": 10, "target_page_id": pid_a}),
        ("/api/v1/browser/p1/page/scroll", {"delta_y": 120, "target_page_id": pid_a}),
        ("/api/v1/browser/p1/page/keyboard", {"text": "hi", "target_page_id": pid_a}),
        ("/api/v1/browser/p1/page/press", {"key": "Enter", "target_page_id": pid_a}),
        (
            "/api/v1/browser/p1/page/navigate",
            {"url": "https://evil.test", "target_page_id": pid_a},
        ),
        ("/api/v1/browser/p1/page/back", {"target_page_id": pid_a}),
        ("/api/v1/browser/p1/page/reload", {"target_page_id": pid_a}),
    ):
        r = client.post(path, json=payload)
        assert r.status_code == 422, (path, r.text)
        assert r.headers.get("X-Browser-Error-Code") == "state_uncertain"
    assert ctx.pages[0].actions == [] and ctx.pages[1].actions == []

    # Whitespace / lone surrogate target_page_id must return 400 or 422 (never 500).
    for path, base in (
        ("/api/v1/browser/p1/page/click-at", {"x": 10, "y": 10}),
        ("/api/v1/browser/p1/page/navigate", {"url": "https://example.test"}),
        ("/api/v1/browser/p1/page/back", {}),
        ("/api/v1/browser/p1/page/reload", {}),
    ):
        for bad in ("   ", "ok\ud800"):
            r = client.post(
                path,
                content=json.dumps({**base, "target_page_id": bad}, ensure_ascii=True),
                headers={"Content-Type": "application/json"},
            )
            assert r.status_code in (400, 422), (path, bad, r.status_code, r.text)

    # Matching target_page_id (B while active is B) succeeds.
    assert (
        client.post(
            "/api/v1/browser/p1/page/click-at",
            json={"x": 10, "y": 10, "humanize": False, "target_page_id": pid_b},
        ).status_code
        == 200
    )
    assert calls[-1] == ("click_at", pid_b)
    assert (
        client.post(
            "/api/v1/browser/p1/page/navigate",
            json={"url": "https://ok.test/b", "target_page_id": pid_b},
        ).status_code
        == 200
    )
    assert calls[-1] == ("navigate", pid_b)
    assert (
        client.post("/api/v1/browser/p1/page/back", json={"target_page_id": pid_b}).status_code
        == 200
    )
    assert calls[-1] == ("back", pid_b)
    assert (
        client.post("/api/v1/browser/p1/page/reload", json={"target_page_id": pid_b}).status_code
        == 200
    )
    assert calls[-1] == ("reload", pid_b)
    # Empty-body back/reload remain backwards-compatible.
    assert client.post("/api/v1/browser/p1/page/back").status_code == 200
    assert calls[-1] == ("back", None)
    assert client.post("/api/v1/browser/p1/page/reload").status_code == 200
    assert calls[-1] == ("reload", None)
    assert ctx.pages[0].actions == []
    assert ctx.pages[1].url == "https://ok.test/b"


def test_screencast_tabs_revision_changes_when_active_tab_changes():
    import json

    from aiohttp import ClientSession
    from aiohttp.test_utils import TestServer

    from src.services.browser.control import TOKEN_HEADER, build_app

    class RevCDP:
        def __init__(self, page):
            self.page = page
            self.handlers: dict[str, list] = {}

        def on(self, name, fn):
            self.handlers.setdefault(name, []).append(fn)

        async def send(self, method, params=None):
            if method == "Page.startScreencast":
                for fn in self.handlers.get("Page.screencastFrame", []):
                    fn({"sessionId": 1, "data": f"F-{getattr(self.page, 'tag', 'X')}"})

        async def detach(self):
            pass

    class TwoTabRevCtx(FakeContext):
        def __init__(self):
            super().__init__(2)
            self.pages[0].tag = "A"
            self.pages[1].tag = "B"
            self.pages[0].url = "https://same.test/"
            self.pages[1].url = "https://same.test/"

        async def new_cdp_session(self, page):
            return RevCDP(page)

    async def scenario():
        ctx = TwoTabRevCtx()
        ctrl = PageController(ctx)
        app = build_app(ctrl, "tok")
        async with (
            TestServer(app) as srv,
            ClientSession() as sess,
            sess.get(
                f"http://{srv.host}:{srv.port}/screencast", headers={TOKEN_HEADER: "tok"}
            ) as resp,
        ):
            assert resp.status == 200
            ev1 = (await resp.content.readuntil(b"\n\n")).decode("utf-8")
            ctrl._current = ctx.pages[1]
            ev2 = ""
            for _ in range(5):
                chunk = (await resp.content.readuntil(b"\n\n")).decode("utf-8")
                if chunk.startswith("event: frame"):
                    ev2 = chunk
                    break
            assert ev2, "did not receive frame after tab switch"
            d1 = json.loads(ev1.split("data: ", 1)[1])
            d2 = json.loads(ev2.split("data: ", 1)[1])
            assert d1["page_id"] != d2["page_id"]
            assert d1["tabs_revision"] != d2["tabs_revision"]

    asyncio.run(scenario())


def test_tab_select_by_page_id_survives_index_shift_and_rejects_closed_tab():
    import json
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.api.dependencies import get_browser_launcher, get_profile_manager
    from src.core.container import Container
    from src.services.browser.launcher import BrowserControlError

    ctx = FakeContext(3)
    ctrl = PageController(ctx)
    tabs_init = run(ctrl.dispatch("tabs", {}))["tabs"]
    _pid_a, pid_b, pid_c = (
        tabs_init[0]["page_id"],
        tabs_init[1]["page_id"],
        tabs_init[2]["page_id"],
    )
    run(ctrl.dispatch("tab_select", {"index": 2}))

    def _fake_control(_name, action, params=None, *, target_page_id=None):
        try:
            return run(ctrl.dispatch(action, params or {}, target_page_id=target_page_id))
        except ControlError as exc:
            raise BrowserControlError(str(exc), status=400) from exc

    app = create_app(Container())
    app.dependency_overrides[get_profile_manager] = lambda: SimpleNamespace(
        profiles={"p1": SimpleNamespace(name="p1")}, get_profile=lambda n: SimpleNamespace(name=n)
    )
    app.dependency_overrides[get_browser_launcher] = lambda: SimpleNamespace(control=_fake_control)
    client = TestClient(app, base_url="http://127.0.0.1")

    # Close A (index 0) -> [B(0), C(1)*]. Selecting stale index 1 with page_id=pid_b picks B, NOT C.
    run(ctx.pages[0].close())
    r = client.post("/api/v1/browser/p1/page/tabs/1/select", json={"page_id": pid_b})
    assert r.status_code == 200, r.text
    assert ctrl.current_page_id() == pid_b
    assert [t["active"] for t in r.json()["tabs"]] == [True, False]

    # Even when stale index 2 is out of bounds (len == 2), matching page_id=pid_c selects C.
    r2 = client.post("/api/v1/browser/p1/page/tabs/2/select", json={"page_id": pid_c})
    assert r2.status_code == 200, r2.text
    assert ctrl.current_page_id() == pid_c

    # Open D -> [B(0), C(1)*, D(2)], select D, close B -> [C(0), D(1)*].
    page_d = run(ctx.new_page())
    pid_d = ctrl._page_id(page_d)
    run(ctrl.dispatch("tab_select", {"index": 2}))
    run(ctx.pages[1].close())
    # Selecting closed B with stale index 0 rejects 400 and NEVER selects replacement tab C.
    r3 = client.post("/api/v1/browser/p1/page/tabs/0/select", json={"page_id": pid_b})
    assert r3.status_code == 400, r3.text
    assert "no longer open" in r3.json()["detail"]
    assert ctrl.current_page_id() == pid_d

    # Invalid page_id values return 400/422 (never 500); direct controller rejects invalid values.
    for bad in ("", "   ", "ok\ud800"):
        rb = client.post(
            "/api/v1/browser/p1/page/tabs/0/select",
            content=json.dumps({"page_id": bad}, ensure_ascii=True),
            headers={"Content-Type": "application/json"},
        )
        assert rb.status_code in (400, 422), (bad, rb.status_code, rb.text)
    for bad_direct in ("   ", 123):
        with pytest.raises(ControlError, match="page_id"):
            run(ctrl.dispatch("tab_select", {"index": 0, "page_id": bad_direct}))

    # Empty-body legacy caller selects by index.
    r_legacy = client.post("/api/v1/browser/p1/page/tabs/0/select")
    assert r_legacy.status_code == 200, r_legacy.text
    assert ctrl.current_page_id() == pid_c
