import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PANEL = (Path(__file__).parents[1] / "src/web/index.html").read_text(encoding="utf-8")


def run_js(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed for panel JavaScript tests")
    result = subprocess.run(
        [node, "--input-type=module"],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("current", ["", None, True]),
        ("new_login", ["fake-B", "fake-B", False]),
        ("other_tab", ["", "fake-B", True]),
    ],
)
def test_panel_401_only_drops_the_rejected_login(scenario, expected):
    storage = PANEL[PANEL.index("const store = {") : PANEL.index("function applyTheme()")]
    api = PANEL[PANEL.index("let authEpoch = 0;") : PANEL.index("const enc =")]
    boot = PANEL[PANEL.index("let listTimer = null;") : PANEL.index("async function openCores()")]
    result = run_js(
        f"""
        const scenario = {json.dumps(scenario)};
        const data = new Map([['foxprofile.token', 'fake-A']]);
        const localStorage = {{
          getItem: key => data.get(key) ?? null,
          setItem: (key, value) => data.set(key, value),
          removeItem: key => data.delete(key),
        }};
        let loginVisible = false;
        const nodes = {{
          app: {{classList: {{add() {{}}, remove() {{}}}}}},
          viewer: {{classList: {{add() {{}}}}}},
          login: {{classList: {{add() {{ loginVisible = false; }}, remove() {{ loginVisible = true; }}}}}},
          token: {{value: 'fake-B', focus() {{}}}},
          'login-form': {{}},
          'login-err': {{}},
          'logout-btn': {{classList: {{toggle() {{}}}}}},
        }};
        const $ = id => nodes[id];
        const t = key => key;
        let viewing = null, rejectOld, lastRender = '';
        const rowProxyChecks = new Map();
        const resetViewer = () => {{ viewing = null; }};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const refresh = async () => {{}};
        async function fetch(_, {{headers}}) {{
          if (headers.Authorization === 'Bearer fake-A') {{
            return new Promise(resolve => rejectOld = () => resolve({{status: 401}}));
          }}
          return {{ok: true, headers: {{get: () => 'application/json'}}, json: async () => ({{}})}};
        }}
        {storage}
        {api}
        {boot}
        const pending = api('GET', '/profiles').catch(error => error.status);
        if (scenario === 'new_login') {{
          $('logout-btn').onclick();
          await $('login-form').onsubmit({{preventDefault() {{}}}});
        }}
        if (scenario === 'other_tab') localStorage.setItem('foxprofile.token', 'fake-B');
        rejectOld();
        console.log(JSON.stringify([await pending, token, localStorage.getItem('foxprofile.token'), loginVisible]));
        """
    )
    assert result == [401, *expected]


@pytest.mark.parametrize("overlay", ["modal", "viewer", None])
@pytest.mark.parametrize("tag", ["BUTTON", "INPUT", "TEXTAREA"])
def test_search_shortcut_only_focuses_search_when_no_modal_is_open(overlay, tag):
    start = PANEL.index('document.addEventListener("keydown", (e) => {')
    handler = PANEL[start:].split("\n});", 1)[0] + "\n});"
    result = run_js(
        f"""
        const overlay = {json.dumps(overlay)};
        let keydown, focused = false, prevented = false;
        const document = {{
          activeElement: {{tagName: {json.dumps(tag)}}},
          addEventListener: (_, fn) => keydown = fn,
        }};
        const nodes = {{
          app: {{classList: {{contains: () => false}}}},
          'modal-root': {{lastElementChild: overlay === 'modal' ? {{}} : null}},
          viewer: {{classList: {{contains: () => overlay !== 'viewer'}}}},
          search: {{focus: () => focused = true}},
        }};
        const $ = id => nodes[id];
        {handler}
        keydown({{key: '/', preventDefault: () => prevented = true}});
        console.log(JSON.stringify([focused, prevented]));
        """
    )
    assert result == [tag == "BUTTON" and overlay is None, tag == "BUTTON"]


def test_extension_settings_can_retry_after_a_profile_rename():
    settings = PANEL.split("function openExtensionSettingsModal(", 1)[1].split(
        "\nasync function openExtensionsModal", 1
    )[0]
    result = run_js(
        f"""
        const entry = {{id: 'demo', name: 'Demo', assigned_profiles: ['Alice']}};
        let profiles = [{{name: 'Alice', engine: 'chrome', extension_ids: ['demo']}}];
        let confirm, closed = 0;
        const calls = [], messages = [], enc = encodeURIComponent, t = key => key;
        const toast = message => messages.push(message);
        const modal = render => render(() => closed++);
        const modalHead = () => {{}};
        function h(tag, attrs, ...children) {{
          if (tag === 'button' && children[0] === 'ext_confirm_btn') confirm = attrs.onclick;
          return attrs;
        }}
        async function refresh() {{
          profiles = [{{name: 'Alicia', engine: 'chrome', extension_ids: ['demo']}}];
        }}
        async function api(method, path, body) {{
          calls.push(body.profile_names);
          if (body.profile_names.includes('Alice')) throw {{status: 409}};
        }}
        function openExtensionSettingsModal({settings}
        openExtensionSettingsModal(entry);
        await confirm();
        // The extension card still holds the old name even with the fresh profile list.
        openExtensionSettingsModal(entry);
        await confirm();
        console.log(JSON.stringify([calls, messages, closed]));
        """
    )
    assert result == [[["Alice"], ["Alicia"]], ["ext_selection_changed", "saved"], 1]


@pytest.mark.parametrize("action", ["launch", "stop"])
def test_bulk_browser_action_refreshes_lists_once(action):
    refresh = PANEL.split("async function refresh() {", 1)[1].split("\nconst FILTERS", 1)[0]
    actions = PANEL.split("async function bulk(action) {", 1)[1].split("\nfunction modal", 1)[0]
    result = run_js(
        f"""
        const action = {json.dumps(action)};
        let profiles = ['One', 'Two', 'Three'].map(name => ({{ name }}));
        const selected = new Set(profiles.map(p => p.name));
        let running = action === 'stop' ? new Set(selected) : new Set();
        let extensions = [];
        const busy = new Map(), failed = new Map(), liveSince = new Map(), justLanded = new Set();
        const calls = [];
        const render = () => {{}}, toast = () => {{}}, $ = () => null;
        const t = key => key, enc = encodeURIComponent, localizeLaunchError = text => text;
        async function api(method, path) {{
          calls.push([method, path]);
          if (path === '/profiles?panel=true') return {{ profiles }};
          if (path === '/browser') return {{ running: [...running] }};
          if (path === '/extensions') return {{ extensions }};
          if (path === `/browser/Two/${{action}}`) throw new Error('profile action failed');
          return {{ message: 'started' }};
        }}
        async function refresh() {{{refresh}
        async function bulk(action) {{{actions}
        await bulk(action);
        console.log(JSON.stringify(calls));
        """
    )
    assert result == [
        *[["POST", f"/browser/{name}/{action}"] for name in ("One", "Two", "Three")],
        ["GET", "/profiles?panel=true"],
        ["GET", "/browser"],
        ["GET", "/extensions"],
    ]


@pytest.mark.parametrize("host", ["windows", "macos", "linux"])
def test_editor_uses_server_host_for_chrome(host):
    handler = re.search(r"engine.onchange = \(\) => \{(.*?)\n    \};", PANEL, re.S)[1]
    assert 'fetch("/api/v1/info")' in PANEL
    assert "hostOS = info.host_os" in PANEL
    result = run_js(
        f"""
        const hostOS = {json.dumps(host)}, os = {{value: 'macos'}}, engine = {{value: 'chrome'}};
        const coresSelect = {{value: ''}};
        let p = null, hwChanged = false, osChanged = false;
        function syncCoreOptions() {{}}
        function renderHwNote() {{}}
        function change() {{{handler}}}
        change();
        const chrome = os.value;
        engine.value = 'camoufox'; change();
        const camoufox = os.value;
        p = {{}}; os.value = 'windows'; engine.value = 'chrome'; change();
        console.log(JSON.stringify([chrome, camoufox, os.value]));
        """
    )
    assert result == [host, "macos", "windows"]
    assert "os_type: os.value," in PANEL
    assert '[["", t("geo_auto")], ["windows", "Windows"]' not in PANEL
    assert "initial_fingerprint: (isChrome && (!p || hwChanged)) ? fpPayload : undefined" in PANEL


def test_engine_change_preserves_explicit_os():
    engine_handler = re.search(r"engine.onchange = \(\) => \{(.*?)\n    \};", PANEL, re.S)[1]
    os_handler = re.search(r"os.onchange = \(\) => \{(.*?)\n    \};", PANEL, re.S)[1]
    result = run_js(
        f"""
        const hostOS = 'linux', os = {{value: 'windows'}}, engine = {{value: 'camoufox'}};
        const p = null, coresSelect = {{value: ''}};
        let osChanged = false, hwChanged = false, seedRolled = false;
        let coresOverridden = false, currentSeed = 123456789;
        function syncCoreOptions() {{}}
        function renderHwNote() {{}}
        function pickOS() {{{os_handler}}}
        function changeEngine() {{{engine_handler}}}
        pickOS();
        engine.value = 'chrome'; changeEngine();
        const chromeOS = os.value;
        engine.value = 'camoufox'; changeEngine();
        console.log(JSON.stringify([chromeOS, os.value]));
        """
    )
    assert result == ["windows", "windows"]


def test_editor_offers_only_m2_cpu_counts():
    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container

    response = TestClient(create_app(Container()), base_url="http://127.0.0.1").get("/")
    assert response.status_code == 200
    html = response.text
    hardware = re.search(r"const panelHardware = .*;", html)
    controls = html.split("    const existingFp = p?.fingerprint;", 1)[1].split(
        "    const webrtcSelect", 1
    )[0]
    assert run_js(
        f"""
        {hardware[0] if hardware else ""}
        const p = {{fingerprint: {{seed: 495, hardware_concurrency: 14}}}};
        const existingFp = p.fingerprint;
        const engine = {{value: 'chrome'}}, os = {{value: 'macos'}};
        function h(tag, attrs, children = []) {{
          return {{...attrs, children, replaceChildren(...items) {{this.children = items;}}}};
        }}
        {controls}
        console.log(JSON.stringify(coresSelect.children.map(option => option.value)));
        """
    ) == ["", "8"]


def test_seedless_mac_chrome_editor_saves_compatible_manual_cpu_without_roll():
    from chrome_engine.persona import MACOS_CPU_COUNTS_BY_SLOT, SEED_MAX, macos_cpu_counts_for_seed

    controls = PANEL.split("    const existingFp = p?.fingerprint;", 1)[1].split(
        "    const webrtcSelect", 1
    )[0]
    payload = PANEL.split('const isChrome = engine.value === "chrome";')[-1].split(
        "const rawBackup"
    )[0]
    expression = re.search(r"initial_fingerprint: (.*),", PANEL)[1]
    seed = 100_000_000
    counts = macos_cpu_counts_for_seed(seed)
    result = run_js(
        f"""
        const panelHardware = {{macCpuCounts: {json.dumps(MACOS_CPU_COUNTS_BY_SLOT)}, seedMax: {SEED_MAX}}};
        const p = {{fingerprint: null}}, existingFp = p.fingerprint;
        const engine = {{value: 'chrome'}}, os = {{value: 'macos'}}, isChrome = true;
        Math.random = () => 0;
        function h(tag, attrs, children = []) {{
          return {{...attrs, children, replaceChildren(...items) {{this.children = items;}}}};
        }}
        {controls}
        let hwChanged = false;
        function prepare() {{
          {payload}
          return {expression};
        }}
        const unchanged = prepare();
        const choices = coresSelect.children.map(option => option.value);
        coresSelect.value = choices[1];
        coresOverridden = Boolean(coresSelect.value);
        hwChanged = true;
        console.log(JSON.stringify([choices, unchanged, prepare()]));
        """
    )
    assert result == [
        ["", *map(str, counts)],
        None,
        {"platform": "macos", "seed": seed, "hardware_concurrency": counts[0]},
    ]


@pytest.mark.parametrize("failure", ["network", "http", "json"])
def test_info_failure_prevents_editor_access(failure):
    boot = PANEL[PANEL.rindex("(async () => {") :].split("</script>")[0]
    result = run_js(
        f"""
        let hostOS, token = '', appShown = false, errorShown = false;
        function applyI18n() {{}}
        function applyTheme() {{}}
        function h() {{}}
        function t(key) {{ return key; }}
        function showApp() {{ appShown = true; }}
        const document = {{body: {{replaceChildren() {{ errorShown = true; }}}}}};
        async function fetch() {{
          if ({json.dumps(failure)} === 'network') throw new Error('offline');
          return {{ok: {json.dumps(failure != "http")}, status: 500, statusText: 'error',
            async json() {{ throw new Error('invalid JSON'); }} }};
        }}
        await {boot.rstrip().rstrip(";")};
        console.log(JSON.stringify([appShown, errorShown]));
        """
    )
    assert result == [False, True]


@pytest.mark.parametrize("editing,changed", [(False, False), (True, True), (True, False)])
def test_editor_sends_concrete_os_and_keeps_chrome_seed_and_cores(editing, changed):
    payload = PANEL.split('const isChrome = engine.value === "chrome";')[-1].split(
        "const rawBackup"
    )[0]
    expression = re.search(r"initial_fingerprint: (.*),", PANEL)[1]
    result = run_js(
        f"""
        const engine = {{value: 'chrome'}}, os = {{value: 'linux'}};
        const p = {"{}" if editing else "null"}, hwChanged = {json.dumps(changed)};
        const seedRolled = true, currentSeed = 123456789, coresOverridden = true;
        const coresSelect = {{value: '12'}}, isChrome = true;
        {payload}
        console.log(JSON.stringify({{os_type: os.value, initial_fingerprint: {expression}}}));
        """
    )
    expected = {"os_type": "linux"}
    if not editing or changed:
        expected["initial_fingerprint"] = {
            "platform": "linux",
            "seed": 123456789,
            "hardware_concurrency": 12,
        }
    assert result == expected


@pytest.mark.parametrize(
    ("initial", "value", "expected"),
    [
        ("https://example.test/start", "https://example.test/start", {}),
        ("https://example.test/start", "", {"start_url": ""}),
        (
            "https://example.test/start",
            " https://example.test/new ",
            {"start_url": "https://example.test/new"},
        ),
        ("", "https://example.test/start", {"start_url": "https://example.test/start"}),
    ],
)
def test_editor_only_sends_changed_startup_url(initial, value, expected):
    editor = PANEL.split("function openEditor(", 1)[1]
    expression = re.search(r"^\s*start_url: (.*),$", editor, re.M)[1]
    assert (
        run_js(
            f"""
        const initialStartUrl = {json.dumps(initial)}, startUrl = {{value: {json.dumps(value)}}};
        console.log(JSON.stringify({{start_url: {expression}}}));
        """
        )
        == expected
    )


@pytest.mark.parametrize("language", ["en", "vi"])
def test_panel_localizes_cross_os_error(language):
    function = re.search(r"function localizeLaunchError\(message\) \{.*?\n\}", PANEL, re.S)[0]
    messages = re.findall(r'chrome_cross_os: (".*?")', PANEL)
    template = json.loads(messages[0 if language == "en" else 1])
    result = run_js(
        rf"""
        const template = {json.dumps(template)};
        function t(key, values) {{
          return template.replace(/\{{(\w+)\}}/g, (_, k) => values[k]);
        }}
        {function}
        console.log(JSON.stringify([
          localizeLaunchError('Launch failed: EngineError: A windows persona cannot be presented consistently on a linux host: native worker WebGPU'),
          localizeLaunchError('EngineError: Could not start'),
          localizeLaunchError(''),
          localizeLaunchError('Connection refused')
        ]));
        """
    )
    assert "Windows" in result[0] and "Linux" in result[0]
    assert "EngineError" not in result[0]
    assert (
        "hệ điều hành" if language == "vi" else "Chrome profiles must use the same OS"
    ) in result[0]
    assert "WebGPU" not in result[0]
    assert result[1:] == ["Could not start", "", "Connection refused"]


def test_editor_offers_only_windows_slot_cpu_counts():
    from fastapi.testclient import TestClient

    from chrome_engine.persona import windows_cpu_counts_for_seed
    from src.api.app import create_app
    from src.core.container import Container

    response = TestClient(create_app(Container()), base_url="http://127.0.0.1").get("/")
    assert response.status_code == 200
    html = response.text
    hardware = re.search(r"const panelHardware = .*;", html)
    assert hardware is not None and "winCpuCounts" in hardware[0]
    controls = html.split("    const existingFp = p?.fingerprint;", 1)[1].split(
        "    const webrtcSelect", 1
    )[0]
    expected = ["", *map(str, windows_cpu_counts_for_seed(6))]
    assert (
        run_js(
            f"""
        {hardware[0]}
        const p = {{fingerprint: {{seed: 6, hardware_concurrency: 20}}}};
        const existingFp = p.fingerprint;
        const engine = {{value: 'chrome'}}, os = {{value: 'windows'}};
        function h(tag, attrs, children = []) {{
          return {{...attrs, children, replaceChildren(...items) {{this.children = items;}}}};
        }}
        {controls}
        console.log(JSON.stringify(coresSelect.children.map(option => option.value)));
        """
        )
        == expected
    )


def test_webview_app_helpers(tmp_path):
    from src import webview_app

    port = webview_app._pick_free_port()
    assert isinstance(port, int) and 1024 <= port <= 65535

    missing = tmp_path / "missing.json"
    assert webview_app._initial_bg_color(missing) == "#FAFAFA"

    dark_prefs = tmp_path / "dark.json"
    dark_prefs.write_text('{"theme": "dark"}', encoding="utf-8")
    assert webview_app._initial_bg_color(dark_prefs) == "#09090B"

    light_prefs = tmp_path / "light.json"
    light_prefs.write_text('{"theme": "light"}', encoding="utf-8")
    assert webview_app._initial_bg_color(light_prefs) == "#FAFAFA"

    bad_prefs = tmp_path / "bad.json"
    bad_prefs.write_text("{not-json", encoding="utf-8")
    assert webview_app._initial_bg_color(bad_prefs) == "#FAFAFA"
    assert webview_app._initial_theme(missing) == "light"
    assert webview_app._initial_theme(dark_prefs) == "dark"
    assert webview_app._initial_theme(light_prefs) == "light"
    assert webview_app._initial_theme(bad_prefs) == "light"
    assert webview_app._apply_macos_chrome(None, "dark") is False

    calls = []

    class FakeTitlebarView:
        def setBackgroundColor_(self, color):
            calls.append(("titlebar_bg", color))

    class FakeOverlayView:
        def setBackgroundColor_(self, color):
            calls.append(("overlay_bg", color))

    class FakeContentView:
        def __init__(self, parent):
            self._parent = parent

        def superview(self):
            return self._parent

    class FakeSuperview:
        def __init__(self):
            self.content = FakeContentView(self)
            self.titlebar = FakeTitlebarView()
            self.overlay = FakeOverlayView()

        def subviews(self):
            return [self.content, self.titlebar, self.overlay]

    class FakeWindow:
        def __init__(self):
            self._super = FakeSuperview()

        def styleMask(self):
            return 0x7

        def setStyleMask_(self, mask):
            calls.append(("style_mask", mask))

        def setTitlebarAppearsTransparent_(self, val):
            calls.append(("transparent", val))

        def setTitleVisibility_(self, val):
            calls.append(("title_visibility", val))

        def setToolbarStyle_(self, val):
            calls.append(("toolbar_style", val))

        def setAppearance_(self, val):
            calls.append(("appearance", val))

        def setBackgroundColor_(self, color):
            calls.append(("bg", color))

        def contentView(self):
            return self._super.content

    class FakeAppKit:
        NSWindowStyleMaskFullSizeContentView = 1 << 15
        NSWindowTitleHidden = 1
        NSWindowToolbarStyleUnified = 3
        NSAppearanceNameDarkAqua = "DarkAqua"
        NSAppearanceNameAqua = "Aqua"

        class NSAppearance:
            @staticmethod
            def appearanceNamed_(name):
                return f"appearance:{name}"

        class NSColor:
            @staticmethod
            def colorWithSRGBRed_green_blue_alpha_(r, g, b, a):
                return (round(r, 3), round(g, 3), round(b, 3), a)

            @staticmethod
            def clearColor():
                return "CLEAR"

    assert webview_app._apply_macos_chrome(FakeWindow(), "dark", _appkit=FakeAppKit) is True
    assert ("style_mask", 0x7 | (1 << 15)) in calls
    assert ("transparent", True) in calls
    assert ("title_visibility", 1) in calls
    assert ("toolbar_style", 3) in calls
    assert ("appearance", "appearance:DarkAqua") in calls
    assert ("titlebar_bg", "CLEAR") in calls
    assert not any(k == "overlay_bg" for k, _ in calls)


def test_desktop_bridge_toggle_zoom(monkeypatch):
    import sys
    import threading
    import types

    from src import webview_app

    bridge = webview_app._DesktopBridge()
    # Unbound bridge safely no-ops.
    bridge.toggle_zoom()

    zoom_calls = []

    class FakeNative:
        def zoom_(self, sender):
            zoom_calls.append(("zoom", sender, threading.current_thread().name))

    class FakeWin:
        native = FakeNative()

    monkeypatch.setattr(sys, "platform", "darwin")
    bridge._bind(FakeWin())

    scheduled = []
    fake_app_helper = types.SimpleNamespace(
        callAfter=lambda fn, *args: scheduled.append((fn, args))
    )
    fake_pyobjc_tools = types.SimpleNamespace(AppHelper=fake_app_helper)
    monkeypatch.setitem(sys.modules, "PyObjCTools", fake_pyobjc_tools)

    bridge.toggle_zoom()
    assert len(scheduled) == 1
    scheduled[0][0](*scheduled[0][1])
    assert len(zoom_calls) == 1 and zoom_calls[0][1] is None

    # When AppHelper.callAfter raises on a worker thread, zoom_ must NOT run off the main thread.
    def boom(*_a, **_kw):
        raise RuntimeError("no run loop")

    monkeypatch.setattr(fake_app_helper, "callAfter", boom)
    worker = threading.Thread(target=bridge.toggle_zoom, name="worker-test")
    worker.start()
    worker.join(timeout=2.0)
    assert len(zoom_calls) == 1

    # On the main thread, fallback invokes zoom_(None).
    bridge.toggle_zoom()
    assert len(zoom_calls) == 2 and zoom_calls[1][1] is None


def test_viewer_confirms_only_after_image_load_and_rejects_corrupt_or_stale_frames():
    state_and_helpers = PANEL[
        PANEL.index("// --- Remote viewer ---") : PANEL.index("function setViewerBadge(")
    ]
    result = run_js(
        f"""
        let viewing = 'P1', viewGeneration = 1, shotUrl = null, viewerFrameW = 0, viewerFrameH = 0;
        let viewerSwitchEpoch = 1, viewerTabSelectPendingEpoch = 0, viewerShotSeq = 0, viewerAppliedShotSeq = 0;
        let viewerTargetPageId = 'pid-C', viewerRenderedPageId = null, viewerStalePageId = null, viewerScreenConfirmed = false;
        let viewerSelectRunning = false, viewerQueuedTab = null, viewerReconciling = false, viewerNeedsVerify = false;
        let viewerFrameAttemptSeq = 0, viewerAppliedFrameSeq = 0, viewerSwappingFrameSeq = 0, viewerPendingShotSeq = 0, viewerScreenSwapCancel = null;
        let wheelAccumX = 0, wheelAccumY = 0, wheelFlushTimer = null, activeTab = null;
        const viewerTabPageIds = new Map(), seenTabsRevisions = new Set();
        const revoked = [], classes = {{ 'v-screen': new Set(), 'v-retry-bar': new Set(['hidden']) }};
        const makeClassList = (id) => ({{
          add(c) {{ classes[id].add(c); }},
          remove(c) {{ classes[id].delete(c); }},
          toggle(c, on) {{ if (on === undefined) {{ classes[id].has(c) ? classes[id].delete(c) : classes[id].add(c); }} else if (on) {{ classes[id].add(c); }} else {{ classes[id].delete(c); }} }},
          contains(c) {{ return classes[id].has(c); }},
        }});
        function makeImg() {{
          const listeners = {{ load: [], error: [] }};
          return {{
            _src: '',
            complete: false,
            naturalWidth: 0,
            naturalHeight: 0,
            onload: null,
            onerror: null,
            classList: makeClassList('v-screen'),
            attrs: {{}},
            setAttribute(k, v) {{ this.attrs[k] = v; }},
            getAttribute(k) {{ return k === 'src' ? this._src : (this.attrs[k] ?? null); }},
            addEventListener(ev, fn) {{ listeners[ev].push(fn); }},
            removeEventListener(ev, fn) {{ listeners[ev] = listeners[ev].filter(f => f !== fn); }},
            _emit(ev) {{
              for (const fn of [...listeners[ev]]) {{ listeners[ev] = listeners[ev].filter(f => f !== fn); fn(); }}
              if (ev === 'load' && this.onload) this.onload();
              if (ev === 'error' && this.onerror) this.onerror();
            }},
            set src(v) {{
              this._src = v;
              this.complete = false;
              this.naturalWidth = 0;
              this.naturalHeight = 0;
              const behavior = behaviors.get(v) || 'ok';
              if (behavior === 'pending') return;
              queueMicrotask(() => {{
                if (behavior === 'corrupt') {{
                  this.complete = true;
                  this._emit('error');
                }} else {{
                  this.complete = true;
                  this.naturalWidth = 1280;
                  this.naturalHeight = 720;
                  this._emit('load');
                }}
              }});
            }},
            get src() {{ return this._src; }},
            decode() {{
              const behavior = behaviors.get(this._src) || 'ok';
              if (behavior === 'corrupt') return Promise.reject(new Error('decode_error'));
              if (behavior === 'pending' || behavior === 'slow_decode') return pendingDecodes.get(this._src) || Promise.resolve();
              return Promise.resolve();
            }},
          }};
        }}
        const behaviors = new Map();
        const pendingDecodes = new Map();
        const screen = makeImg();
        const nodes = {{
          'v-screen': screen,
          'v-retry-bar': {{ classList: makeClassList('v-retry-bar') }},
          'v-retry-msg': {{ textContent: '' }},
          'v-scroll-up': {{ disabled: false }},
          'v-scroll-down': {{ disabled: false }},
        }};
        const $ = (id) => nodes[id] || null;
        const document = {{ querySelector: () => null, querySelectorAll: () => [] }};
        const t = (k) => k;
        const URL = {{ revokeObjectURL: (u) => revoked.push(u) }};
        const fitViewerScreen = () => {{}};
        const updateTabs = async () => true;
        const updateScreen = async () => true;
        class Image {{ constructor() {{ return makeImg(); }} }}
        const {{ viewerCanInteract, syncViewerInteractable, enterViewerVerify, decodeImageUrl, applyImageToScreen, isViewerFrameFresh, commitViewerImage }} = (() => {{
          {state_and_helpers.split("let viewerTargetPageId")[0].split("let viewing =")[0]}
          {state_and_helpers[state_and_helpers.index("function cancelPendingWheel(") :]}
          return {{ viewerCanInteract, syncViewerInteractable, enterViewerVerify, decodeImageUrl, applyImageToScreen, isViewerFrameFresh, commitViewerImage }};
        }})();

        // 1. Corrupt PNG blob while locked stays locked, shows retry, revokes blob, and never overwrites src.
        behaviors.set('blob:bad-png', 'corrupt');
        const badShot = await commitViewerImage('blob:bad-png', {{
          generation: 1, switchEpoch: 1, pageId: 'pid-C', isBlob: true, shotSeq: 1, allowMissingPageId: true,
        }});
        const afterBadShot = [badShot, viewerCanInteract(), classes['v-retry-bar'].has('hidden'), revoked.includes('blob:bad-png'), screen._src];

        // 2. Corrupt SSE while locked stays locked & keeps retry visible.
        behaviors.set('data:image/jpeg;base64,BAD', 'corrupt');
        const badSseLocked = await commitViewerImage('data:image/jpeg;base64,BAD', {{
          generation: 1, switchEpoch: 1, pageId: 'pid-C', isBlob: false, allowMissingPageId: false,
        }});
        const afterBadSseLocked = [badSseLocked, viewerCanInteract(), classes['v-retry-bar'].has('hidden')];

        // 3. Valid PNG confirms ONLY after visible #v-screen loads (pending remains locked).
        behaviors.set('blob:good-c', 'ok');
        const goodPromise = commitViewerImage('blob:good-c', {{
          generation: 1, switchEpoch: 1, pageId: 'pid-C', isBlob: true, shotSeq: 2, allowMissingPageId: true,
        }});
        const midState = viewerCanInteract();
        const goodShot = await goodPromise;
        const afterGoodShot = [goodShot, viewerCanInteract(), classes['v-retry-bar'].has('hidden'), viewerRenderedPageId, screen._src];

        // 4. Corrupt SSE while already confirmed on same tab does NOT break screen or show retry.
        const badSseSameTab = await commitViewerImage('data:image/jpeg;base64,BAD', {{
          generation: 1, switchEpoch: 1, pageId: 'pid-C', isBlob: false, allowMissingPageId: false,
        }});
        const afterBadSseConfirmed = [badSseSameTab, viewerCanInteract(), classes['v-retry-bar'].has('hidden'), screen._src];

        // 5. Authoritative screenshot resync (allowMissingPageId: true) accepts server's real tab B when target cleared on 422; SSE (allowMissingPageId: false) rejects it.
        activeTab = {{ index: 2, page_id: 'pid-C' }};
        viewerTabPageIds.set(1, 'pid-B');
        viewerTabPageIds.set(2, 'pid-C');
        viewerTargetPageId = null;
        viewerScreenConfirmed = false;
        behaviors.set('blob:resync-b', 'ok');
        const sseOtherTab = await commitViewerImage('data:image/jpeg;base64,OK', {{
          generation: 1, switchEpoch: 1, pageId: 'pid-B', isBlob: false, allowMissingPageId: false,
        }});
        const shotResyncB = await commitViewerImage('blob:resync-b', {{
          generation: 1, switchEpoch: 1, pageId: 'pid-B', isBlob: true, shotSeq: 3, allowMissingPageId: true,
        }});
        const afterResync = [sseOtherTab, shotResyncB, viewerCanInteract(), viewerRenderedPageId, viewerTargetPageId];

        // 6. B -> C clears viewerStalePageId on commit so later 422 drift back to B can resync.
        viewerTargetPageId = 'pid-C';
        viewerStalePageId = 'pid-B';
        behaviors.set('blob:c-clears-stale', 'ok');
        await commitViewerImage('blob:c-clears-stale', {{
          generation: 1, switchEpoch: 1, pageId: 'pid-C', isBlob: true, shotSeq: 4, allowMissingPageId: true,
        }});
        const staleClearedOnCommit = viewerStalePageId === null;
        viewerTargetPageId = null;
        viewerScreenConfirmed = false;
        behaviors.set('blob:drift-b', 'ok');
        const driftResync = await commitViewerImage('blob:drift-b', {{
          generation: 1, switchEpoch: 1, pageId: 'pid-B', isBlob: true, shotSeq: 5, allowMissingPageId: true,
        }});
        const afterDriftResync = [staleClearedOnCommit, driftResync, viewerCanInteract(), viewerRenderedPageId];

        // 7. Concurrent force shots: older shotSeq=6 cannot supersede/cancel newer in-flight shotSeq=7.
        let releaseNewer;
        behaviors.set('blob:shot-7', 'slow_decode');
        pendingDecodes.set('blob:shot-7', new Promise((r) => {{ releaseNewer = r; }}));
        behaviors.set('blob:shot-6', 'ok');
        const p7 = commitViewerImage('blob:shot-7', {{
          generation: 1, switchEpoch: 1, pageId: 'pid-B', isBlob: true, shotSeq: 7, allowMissingPageId: true,
        }});
        const p6 = await commitViewerImage('blob:shot-6', {{
          generation: 1, switchEpoch: 1, pageId: 'pid-B', isBlob: true, shotSeq: 6, allowMissingPageId: true,
        }});
        releaseNewer();
        const p7Ok = await p7;
        const afterShotOrder = [p6, revoked.includes('blob:shot-6'), p7Ok, viewerAppliedShotSeq];

        // 8. Stale epoch frame advancing during #v-screen swap transfers shotUrl ownership (0 leak) and never unlocks tab D.
        let swapCalls = 0;
        let releaseSwapScreen;
        const origScreenDecode = screen.decode.bind(screen);
        screen.decode = () => {{
          if (screen._src === 'blob:swap-stale') {{
            swapCalls += 1;
            return new Promise((r) => {{ releaseSwapScreen = r; }});
          }}
          return origScreenDecode();
        }};
        behaviors.set('blob:swap-stale', 'ok');
        const oldCommit = commitViewerImage('blob:swap-stale', {{
          generation: 1, switchEpoch: 1, pageId: 'pid-B', isBlob: true, shotSeq: 8, allowMissingPageId: true,
        }});
        while (!releaseSwapScreen) await Promise.resolve();
        viewerSwitchEpoch = 2;
        viewerTargetPageId = 'pid-D';
        viewerScreenConfirmed = false;
        releaseSwapScreen();
        const staleOk = await oldCommit;
        const afterStale = [swapCalls, staleOk, viewerCanInteract(), viewerRenderedPageId, shotUrl, revoked.includes('blob:shot-7')];

        // 9. P1: enterViewerVerify invalidates pending frames & blocks SSE and ID-less shots until authoritative screenshot confirms target (incl. reconfirming old ID).
        viewerSwitchEpoch = 3;
        viewerTargetPageId = 'pid-B';
        viewerRenderedPageId = 'pid-B';
        viewerScreenConfirmed = true;
        await enterViewerVerify(1, 3);
        const verifyState = [viewerNeedsVerify, viewerSwitchEpoch, viewerCanInteract(), classes['v-retry-bar'].has('hidden')];
        behaviors.set('data:image/jpeg;base64,LATE_SSE', 'ok');
        const sseBlockedDuringVerify = await commitViewerImage('data:image/jpeg;base64,LATE_SSE', {{
          generation: 1, switchEpoch: viewerSwitchEpoch, pageId: 'pid-B', isBlob: false, allowMissingPageId: false,
        }});
        behaviors.set('blob:no-pid', 'ok');
        const shotNoPidBlocked = await commitViewerImage('blob:no-pid', {{
          generation: 1, switchEpoch: viewerSwitchEpoch, pageId: null, isBlob: true, shotSeq: 9, allowMissingPageId: true,
        }});
        behaviors.set('blob:reconfirm-b', 'ok');
        const shotReconfirmB = await commitViewerImage('blob:reconfirm-b', {{
          generation: 1, switchEpoch: viewerSwitchEpoch, pageId: 'pid-B', isBlob: true, shotSeq: 10, allowMissingPageId: true,
        }});
        const afterVerify = [verifyState, sseBlockedDuringVerify, shotNoPidBlocked, shotReconfirmB, viewerNeedsVerify, viewerCanInteract(), viewerRenderedPageId];

        // 10. P2: Older SSE #2 (offscreen decode held) cannot cancel newer swapping SSE #3; corrupt #4 cannot drop #3.
        let releaseSse2, releaseSse3;
        behaviors.set('data:image/jpeg;base64,RED2', 'slow_decode');
        pendingDecodes.set('data:image/jpeg;base64,RED2', new Promise((r) => {{ releaseSse2 = r; }}));
        behaviors.set('data:image/jpeg;base64,GREEN3', 'ok');
        screen.decode = () => {{
          if (screen._src === 'data:image/jpeg;base64,GREEN3') {{
            return new Promise((r) => {{ releaseSse3 = r; }});
          }}
          return origScreenDecode();
        }};
        const sse2Promise = commitViewerImage('data:image/jpeg;base64,RED2', {{
          generation: 1, switchEpoch: viewerSwitchEpoch, pageId: 'pid-B', isBlob: false, allowMissingPageId: false,
        }});
        const sse3Promise = commitViewerImage('data:image/jpeg;base64,GREEN3', {{
          generation: 1, switchEpoch: viewerSwitchEpoch, pageId: 'pid-B', isBlob: false, allowMissingPageId: false,
        }});
        while (!releaseSse3) await Promise.resolve();
        const corrupt4Ok = await commitViewerImage('data:image/jpeg;base64,BAD', {{
          generation: 1, switchEpoch: viewerSwitchEpoch, pageId: 'pid-B', isBlob: false, allowMissingPageId: false,
        }});
        releaseSse2();
        const sse2Ok = await sse2Promise;
        releaseSse3();
        const sse3Ok = await sse3Promise;
        const afterSseOrder = [sse2Ok, corrupt4Ok, sse3Ok, screen._src, viewerCanInteract()];

        console.log(JSON.stringify({{ afterBadShot, afterBadSseLocked, midState, afterGoodShot, afterBadSseConfirmed, afterResync, afterDriftResync, afterShotOrder, afterStale, afterVerify, afterSseOrder }}));
        """
    )
    assert result["afterBadShot"] == [False, False, False, True, ""]
    assert result["afterBadSseLocked"] == [False, False, False]
    assert result["midState"] is False
    assert result["afterGoodShot"] == [True, True, True, "pid-C", "blob:good-c"]
    assert result["afterBadSseConfirmed"] == [False, True, True, "blob:good-c"]
    assert result["afterResync"] == [False, True, True, "pid-B", "pid-B"]
    assert result["afterDriftResync"] == [True, True, True, "pid-B"]
    assert result["afterShotOrder"] == [False, True, True, 7]
    assert result["afterStale"] == [1, False, False, "pid-B", "blob:swap-stale", True]
    assert result["afterVerify"] == [
        [True, 4, False, False],
        False,
        False,
        True,
        False,
        True,
        "pid-B",
    ]
    assert result["afterSseOrder"] == [False, False, True, "data:image/jpeg;base64,GREEN3", True]


def test_viewer_newtab_422_blocks_stale_sse_until_verified():
    viewer_block = PANEL[PANEL.index("// --- Remote viewer ---") : PANEL.index("// --- Boot ---")]
    result = run_js(
        f"""
        const makeClassList = (initial = []) => {{
          const s = new Set(initial);
          return {{
            add(c) {{ s.add(c); }},
            remove(c) {{ s.delete(c); }},
            toggle(c, on) {{ if (on === undefined) {{ s.has(c) ? s.delete(c) : s.add(c); }} else if (on) {{ s.add(c); }} else {{ s.delete(c); }} }},
            contains(c) {{ return s.has(c); }},
          }};
        }};
        const makeEl = (id, initialClasses = []) => ({{
          id,
          value: '',
          textContent: '',
          disabled: false,
          inert: false,
          style: {{}},
          dataset: {{}},
          clientWidth: 1280,
          clientHeight: 720,
          clientLeft: 0,
          clientTop: 0,
          attrs: {{}},
          children: [],
          classList: makeClassList(initialClasses),
          setAttribute(k, v) {{ this.attrs[k] = String(v); }},
          getAttribute(k) {{ return this.attrs[k] ?? null; }},
          removeAttribute(k) {{ delete this.attrs[k]; }},
          focus() {{}},
          replaceChildren(...items) {{ this.children = items; }},
          addEventListener() {{}},
          removeEventListener() {{}},
          querySelectorAll() {{ return []; }},
          getBoundingClientRect() {{ return {{ left: 0, top: 0, width: 1280, height: 720 }}; }},
        }});
        const makeImg = (id) => {{
          const el = makeEl(id);
          const listeners = {{ load: [], error: [] }};
          el._src = '';
          el.complete = false;
          el.naturalWidth = 0;
          el.naturalHeight = 0;
          el.onload = null;
          el.onerror = null;
          el.getAttribute = (k) => (k === 'src' ? el._src : (el.attrs[k] ?? null));
          el.addEventListener = (ev, fn) => (listeners[ev] ||= []).push(fn);
          el.removeEventListener = (ev, fn) => {{ if (listeners[ev]) listeners[ev] = listeners[ev].filter(f => f !== fn); }};
          const emit = (ev) => {{
            for (const fn of [...listeners[ev]]) {{ listeners[ev] = listeners[ev].filter(f => f !== fn); fn(); }}
            if (ev === 'load' && el.onload) el.onload();
            if (ev === 'error' && el.onerror) el.onerror();
          }};
          Object.defineProperty(el, 'src', {{
            get() {{ return el._src; }},
            set(v) {{
              el._src = v;
              el.complete = false;
              el.naturalWidth = 0;
              el.naturalHeight = 0;
              if (!v) return;
              queueMicrotask(() => {{
                el.complete = true;
                el.naturalWidth = 1280;
                el.naturalHeight = 720;
                emit('load');
              }});
            }},
          }});
          el.decode = () => Promise.resolve();
          return el;
        }};
        const typeSubmit = makeEl('v-type-submit');
        const navSubmit = makeEl('v-nav-submit');
        const nodes = {{
          app: makeEl('app'),
          viewer: makeEl('viewer', ['hidden']),
          'v-name': makeEl('v-name'),
          'v-close': makeEl('v-close'),
          'v-retry-btn': makeEl('v-retry-btn'),
          'v-retry-bar': makeEl('v-retry-bar', ['hidden']),
          'v-retry-msg': makeEl('v-retry-msg'),
          'v-zoom': makeEl('v-zoom'),
          'v-back': makeEl('v-back'),
          'v-reload': makeEl('v-reload'),
          'v-newtab': makeEl('v-newtab'),
          'v-url': makeEl('v-url'),
          'v-nav': makeEl('v-nav'),
          'v-screen': makeImg('v-screen'),
          'v-scroll-up': makeEl('v-scroll-up'),
          'v-scroll-down': makeEl('v-scroll-down'),
          'v-type': makeEl('v-type'),
          'v-text': makeEl('v-text'),
          'v-tabs': makeEl('v-tabs'),
          'v-stream-badge': makeEl('v-stream-badge', ['hidden']),
        }};
        const $ = (id) => nodes[id] || null;
        const document = {{
          hidden: false,
          activeElement: null,
          querySelector: (sel) => (sel === '#v-type button[type="submit"]' ? typeSubmit : sel === '#v-nav button' ? navSubmit : null),
          querySelectorAll: () => [],
        }};
        const enc = encodeURIComponent;
        const t = (k) => k;
        const toast = () => {{}};
        const refresh = async () => {{}};
        const h = (tag, attrs, ...children) => ({{ tag, attrs, children }});
        const URL = {{ createObjectURL: () => 'blob:shot-' + (++blobSeq), revokeObjectURL: () => {{}} }};
        const CSS = {{ escape: (s) => s }};
        class Image {{ constructor() {{ return makeImg('probe'); }} }}
        let blobSeq = 0, shotCalls = 0, kbCalls = [], selectCalls = [];
        let sseChunks = [], sseWaiters = [];
        const pushSse = (pageId, rev) => {{
          const bytes = new TextEncoder().encode(
            `event: frame\\ndata: ${{JSON.stringify({{ page_id: pageId, tabs_revision: rev, width: 1280, height: 720, data: 'OK' }})}}\\n\\n`
          );
          if (sseWaiters.length) sseWaiters.shift()({{ value: bytes, done: false }});
          else sseChunks.push(bytes);
        }};
        const closeSse = () => {{
          while (sseWaiters.length) sseWaiters.shift()({{ value: undefined, done: true }});
        }};
        const makeShotResp = (pid, rev) => ({{
          ok: true,
          status: 200,
          headers: {{ get: (k) => (k === 'X-Viewer-Page-Id' ? pid : k === 'X-Viewer-Tabs-Revision' ? rev : null) }},
          blob: async () => ({{}}),
        }});
        let tabsData = [];
        let apiImpl = async () => ({{}});
        const api = (method, path, body, opts) => apiImpl(method, path, body, opts);
        const flush = async (n = 6) => {{ for (let i = 0; i < n; i++) await Promise.resolve(); }};

        {viewer_block}

        async function startFixture(scenarioTabs) {{
          resetViewer();
          tabsData = scenarioTabs;
          shotCalls = 0;
          kbCalls = [];
          selectCalls = [];
          sseChunks = [];
          sseWaiters = [];
          apiImpl = async (method, path, body) => {{
            if (method === 'GET' && path.endsWith('/page/tabs')) return {{ tabs: tabsData }};
            if (method === 'GET' && path.endsWith('/page/stream')) {{
              return {{
                ok: true,
                body: {{
                  getReader: () => ({{
                    read: () => sseChunks.length
                      ? Promise.resolve({{ value: sseChunks.shift(), done: false }})
                      : new Promise((resolve) => sseWaiters.push(resolve)),
                  }}),
                }},
              }};
            }}
            if (method === 'GET' && path.endsWith('/page/screenshot')) {{
              shotCalls += 1;
              return makeShotResp('pid-B', 'rev-B');
            }}
            if (method === 'POST' && path.endsWith('/page/keyboard')) {{
              kbCalls.push(body);
              return {{ url: 'https://example.com' }};
            }}
            return {{}};
          }};
          await openViewer('P1');
          await flush();
        }}

        // 1. New Tab 422 -> held screenshot D -> late SSE B same rev-B -> Enter sends 0 POSTs; D release unlocks D.
        await startFixture([
          {{ index: 0, url: 'https://a', title: 'A', active: false, page_id: 'pid-A' }},
          {{ index: 1, url: 'https://b', title: 'B', active: true, page_id: 'pid-B' }},
        ]);
        let releaseShotD, holdNextShot = true;
        apiImpl = async (method, path, body) => {{
          if (method === 'POST' && path.endsWith('/page/tabs')) {{
            tabsData = [
              {{ index: 0, url: 'https://a', title: 'A', active: false, page_id: 'pid-A' }},
              {{ index: 1, url: 'https://b', title: 'B', active: false, page_id: 'pid-B' }},
              {{ index: 2, url: 'https://d', title: 'D', active: true, page_id: 'pid-D' }},
            ];
            throw {{ status: 422, code: 'state_uncertain', message: 'uncertain' }};
          }}
          if (method === 'GET' && path.endsWith('/page/screenshot')) {{
            shotCalls += 1;
            if (holdNextShot) {{
              holdNextShot = false;
              return new Promise((resolve) => {{ releaseShotD = () => resolve(makeShotResp('pid-D', 'rev-D')); }});
            }}
            return makeShotResp('pid-D', 'rev-D');
          }}
          if (method === 'GET' && path.endsWith('/page/tabs')) return {{ tabs: tabsData }};
          if (method === 'POST' && path.endsWith('/page/keyboard')) {{
            kbCalls.push(body);
            return {{ url: 'https://d' }};
          }}
          return {{}};
        }};
        nodes['v-text'].value = 'kept';
        const nt1 = nodes['v-newtab'].onclick();
        await flush();
        pushSse('pid-B', 'rev-B');
        await flush(10);
        await nodes['v-type'].onsubmit({{ preventDefault() {{}} }});
        const r1Before = [viewerCanInteract(), typeSubmit.disabled, nodes['v-text'].value, kbCalls.length, shotCalls];
        releaseShotD();
        await nt1;
        await flush(10);
        await nodes['v-type'].onsubmit({{ preventDefault() {{}} }});
        const r1After = [viewerCanInteract(), viewerRenderedPageId, kbCalls.length, kbCalls[0]?.target_page_id, kbCalls[0]?.text];
        resetViewer(); closeSse();

        // 2. New Tab 422 -> screenshot 503 -> late SSE B same rev-B keeps Retry visible & locked -> Retry confirms B.
        await startFixture([
          {{ index: 0, url: 'https://a', title: 'A', active: false, page_id: 'pid-A' }},
          {{ index: 1, url: 'https://b', title: 'B', active: true, page_id: 'pid-B' }},
        ]);
        let failShot = true;
        apiImpl = async (method, path, body) => {{
          if (method === 'POST' && path.endsWith('/page/tabs')) {{
            throw {{ status: 422, code: 'state_uncertain', message: 'uncertain' }};
          }}
          if (method === 'GET' && path.endsWith('/page/screenshot')) {{
            shotCalls += 1;
            if (failShot) throw {{ status: 503, message: 'busy' }};
            return makeShotResp('pid-B', 'rev-B');
          }}
          if (method === 'GET' && path.endsWith('/page/tabs')) return {{ tabs: tabsData }};
          if (method === 'POST' && path.endsWith('/page/keyboard')) {{
            kbCalls.push(body);
            return {{ url: 'https://b' }};
          }}
          return {{}};
        }};
        nodes['v-text'].value = 'kept2';
        await nodes['v-newtab'].onclick();
        await flush();
        pushSse('pid-B', 'rev-B');
        await flush(10);
        await nodes['v-type'].onsubmit({{ preventDefault() {{}} }});
        const r2Before = [viewerCanInteract(), nodes['v-retry-bar'].classList.contains('hidden'), nodes['v-text'].value, kbCalls.length, shotCalls];
        failShot = false;
        nodes['v-retry-btn'].onclick();
        await flush(10);
        await nodes['v-type'].onsubmit({{ preventDefault() {{}} }});
        const r2After = [viewerCanInteract(), nodes['v-retry-bar'].classList.contains('hidden'), kbCalls.length, kbCalls[0]?.target_page_id];
        resetViewer(); closeSse();

        // 3. Held select A (before mutation) -> queued select B -> New Tab serializes select A THEN New Tab -> ends on D.
        await startFixture([
          {{ index: 0, url: 'https://a', title: 'A', active: false, page_id: 'pid-A' }},
          {{ index: 1, url: 'https://b', title: 'B', active: true, page_id: 'pid-B' }},
        ]);
        let controllerActiveIdx = 1;
        let newTabCalls = 0, navCalls = [], backCalls = [], reloadCalls = [];
        let releaseSelect0;
        const makeTabsSnap = () => tabsData.map((tab, i) => ({{ ...tab, index: i, active: i === controllerActiveIdx }}));
        apiImpl = async (method, path, body) => {{
          const m = path.match(/\\/page\\/tabs\\/(\\d+)\\/select$/);
          if (method === 'POST' && m) {{
            const idx = Number(m[1]);
            selectCalls.push(idx);
            if (idx === 0) {{
              return new Promise((resolve) => {{
                releaseSelect0 = () => {{
                  controllerActiveIdx = 0;
                  resolve({{ tabs: makeTabsSnap() }});
                }};
              }});
            }}
            controllerActiveIdx = idx;
            return {{ tabs: makeTabsSnap() }};
          }}
          if (method === 'POST' && path.endsWith('/page/tabs')) {{
            newTabCalls += 1;
            tabsData.push({{ index: tabsData.length, url: 'about:blank', title: 'D', active: false, page_id: 'pid-D' }});
            controllerActiveIdx = tabsData.length - 1;
            return {{ tabs: makeTabsSnap() }};
          }}
          if (method === 'POST' && path.endsWith('/page/navigate')) {{
            navCalls.push(body);
            tabsData[controllerActiveIdx].url = body.url;
            return {{ url: body.url }};
          }}
          if (method === 'GET' && path.endsWith('/page/screenshot')) {{
            const cur = tabsData[controllerActiveIdx];
            return makeShotResp(cur.page_id, 'rev-' + cur.page_id);
          }}
          if (method === 'GET' && path.endsWith('/page/tabs')) return {{ tabs: makeTabsSnap() }};
          return {{}};
        }};
        selectViewerTab({{ index: 0, page_id: 'pid-A' }}, viewGeneration);
        selectViewerTab({{ index: 1, page_id: 'pid-B' }}, viewGeneration);
        const nt3 = nodes['v-newtab'].onclick();
        await flush();
        nodes['v-url'].value = 'https://local-check/early';
        await nodes['v-nav'].onsubmit({{ preventDefault() {{}} }});
        const r3Held = [
          selectCalls.slice(),
          newTabCalls,
          viewerCanInteract(),
          nodes['v-back'].disabled,
          nodes['v-reload'].disabled,
          navSubmit.disabled,
          navCalls.length,
          nodes['v-url'].value,
        ];
        releaseSelect0();
        await nt3;
        await flush(10);
        nodes['v-url'].value = 'https://local-check/d';
        await nodes['v-nav'].onsubmit({{ preventDefault() {{}} }});
        await flush(10);
        const r3 = [
          r3Held,
          selectCalls,
          newTabCalls,
          controllerActiveIdx,
          viewerCanInteract(),
          viewerRenderedPageId,
          navCalls,
          tabsData.map((tab) => tab.url),
        ];
        resetViewer(); closeSse();

        // 4. Reverse order: held New Tab (before mutation) -> select A executes AFTER New Tab -> ends on A.
        await startFixture([
          {{ index: 0, url: 'https://a', title: 'A', active: false, page_id: 'pid-A' }},
          {{ index: 1, url: 'https://b', title: 'B', active: true, page_id: 'pid-B' }},
        ]);
        controllerActiveIdx = 1;
        newTabCalls = 0;
        navCalls = [];
        let releaseNewTab4;
        apiImpl = async (method, path, body) => {{
          if (method === 'POST' && path.endsWith('/page/tabs')) {{
            newTabCalls += 1;
            return new Promise((resolve) => {{
              releaseNewTab4 = () => {{
                tabsData.push({{ index: tabsData.length, url: 'about:blank', title: 'D', active: false, page_id: 'pid-D' }});
                controllerActiveIdx = tabsData.length - 1;
                resolve({{ tabs: makeTabsSnap() }});
              }};
            }});
          }}
          const m = path.match(/\\/page\\/tabs\\/(\\d+)\\/select$/);
          if (method === 'POST' && m) {{
            const idx = Number(m[1]);
            selectCalls.push(idx);
            controllerActiveIdx = idx;
            return {{ tabs: makeTabsSnap() }};
          }}
          if (method === 'POST' && path.endsWith('/page/navigate')) {{
            navCalls.push(body);
            tabsData[controllerActiveIdx].url = body.url;
            return {{ url: body.url }};
          }}
          if (method === 'GET' && path.endsWith('/page/screenshot')) {{
            const cur = tabsData[controllerActiveIdx];
            return makeShotResp(cur.page_id, 'rev-' + cur.page_id);
          }}
          if (method === 'GET' && path.endsWith('/page/tabs')) return {{ tabs: makeTabsSnap() }};
          return {{}};
        }};
        const nt4 = nodes['v-newtab'].onclick();
        await flush();
        const sel4 = selectViewerTab({{ index: 0, page_id: 'pid-A' }}, viewGeneration);
        await flush();
        const r4WhileHeld = [newTabCalls, selectCalls.slice()];
        releaseNewTab4();
        await nt4;
        await sel4;
        await flush(10);
        nodes['v-url'].value = 'https://a-only/x';
        await nodes['v-nav'].onsubmit({{ preventDefault() {{}} }});
        await flush(10);
        const r4 = [
          r4WhileHeld,
          selectCalls,
          controllerActiveIdx,
          viewerCanInteract(),
          viewerRenderedPageId,
          navCalls,
          tabsData.map((tab) => tab.url),
        ];
        resetViewer(); closeSse();

        // 4b. Close A while select B (index 1, pid-B) queued behind held New Tab -> selects B at index 0, NOT C at index 1.
        await startFixture([
          {{ index: 0, url: 'https://a', title: 'A', active: false, page_id: 'pid-A' }},
          {{ index: 1, url: 'https://b', title: 'B', active: false, page_id: 'pid-B' }},
          {{ index: 2, url: 'https://c', title: 'C', active: true, page_id: 'pid-C' }},
        ]);
        controllerActiveIdx = 2;
        navCalls = [];
        let selectBodies4b = [], releaseNewTab4b;
        apiImpl = async (method, path, body) => {{
          if (method === 'POST' && path.endsWith('/page/tabs')) {{
            return new Promise((resolve) => {{
              releaseNewTab4b = () => {{
                tabsData.push({{ index: tabsData.length, url: 'about:blank', title: 'D', active: false, page_id: 'pid-D' }});
                controllerActiveIdx = tabsData.length - 1;
                resolve({{ tabs: makeTabsSnap() }});
              }};
            }});
          }}
          const m = path.match(/\\/page\\/tabs\\/(\\d+)\\/select$/);
          if (method === 'POST' && m) {{
            selectBodies4b.push([Number(m[1]), body]);
            const idx = body?.page_id
              ? tabsData.findIndex((tab) => tab.page_id === body.page_id)
              : Number(m[1]);
            if (idx < 0) throw {{ status: 400, message: 'Tab is no longer open' }};
            controllerActiveIdx = idx;
            return {{ tabs: makeTabsSnap() }};
          }}
          if (method === 'POST' && path.endsWith('/page/navigate')) {{
            navCalls.push(body);
            const cur = tabsData[controllerActiveIdx];
            if (body?.target_page_id && body.target_page_id !== cur.page_id) {{
              throw {{ status: 422, code: 'state_uncertain', message: 'drift' }};
            }}
            cur.url = body.url;
            return {{ url: body.url }};
          }}
          if (method === 'GET' && path.endsWith('/page/screenshot')) {{
            const cur = tabsData[controllerActiveIdx];
            return makeShotResp(cur.page_id, 'rev-' + cur.page_id);
          }}
          if (method === 'GET' && path.endsWith('/page/tabs')) return {{ tabs: makeTabsSnap() }};
          return {{}};
        }};
        const nt4b = nodes['v-newtab'].onclick();
        await flush();
        const sel4b = selectViewerTab({{ index: 1, page_id: 'pid-B' }}, viewGeneration);
        await flush();
        // Close A before New Tab finishes -> B shifts to index 0, C shifts to index 1.
        tabsData.shift();
        releaseNewTab4b();
        await nt4b;
        await sel4b;
        await flush(10);
        nodes['v-url'].value = 'https://for-b';
        await nodes['v-nav'].onsubmit({{ preventDefault() {{}} }});
        await flush(10);
        const r4b = [
          selectBodies4b,
          controllerActiveIdx,
          viewerCanInteract(),
          viewerRenderedPageId,
          viewerTabPageIds.size,
          tabsData.map((tab) => tab.url),
        ];
        resetViewer(); closeSse();

        // 4c. Close B itself while select B (index 1, pid-B) queued behind held New Tab -> rejects 400, NEVER selects C, resyncs D.
        await startFixture([
          {{ index: 0, url: 'https://a', title: 'A', active: false, page_id: 'pid-A' }},
          {{ index: 1, url: 'https://b', title: 'B', active: false, page_id: 'pid-B' }},
          {{ index: 2, url: 'https://c', title: 'C', active: true, page_id: 'pid-C' }},
        ]);
        controllerActiveIdx = 2;
        navCalls = [];
        let selectBodies4c = [], releaseNewTab4c;
        apiImpl = async (method, path, body) => {{
          if (method === 'POST' && path.endsWith('/page/tabs')) {{
            return new Promise((resolve) => {{
              releaseNewTab4c = () => {{
                tabsData.push({{ index: tabsData.length, url: 'about:blank', title: 'D', active: false, page_id: 'pid-D' }});
                controllerActiveIdx = tabsData.length - 1;
                resolve({{ tabs: makeTabsSnap() }});
              }};
            }});
          }}
          const m = path.match(/\\/page\\/tabs\\/(\\d+)\\/select$/);
          if (method === 'POST' && m) {{
            selectBodies4c.push([Number(m[1]), body]);
            const idx = body?.page_id
              ? tabsData.findIndex((tab) => tab.page_id === body.page_id)
              : Number(m[1]);
            if (idx < 0) throw {{ status: 400, message: 'Tab is no longer open' }};
            controllerActiveIdx = idx;
            return {{ tabs: makeTabsSnap() }};
          }}
          if (method === 'GET' && path.endsWith('/page/screenshot')) {{
            const cur = tabsData[controllerActiveIdx];
            return makeShotResp(cur.page_id, 'rev-' + cur.page_id);
          }}
          if (method === 'GET' && path.endsWith('/page/tabs')) return {{ tabs: makeTabsSnap() }};
          return {{}};
        }};
        const nt4c = nodes['v-newtab'].onclick();
        await flush();
        const sel4c = selectViewerTab({{ index: 1, page_id: 'pid-B' }}, viewGeneration);
        await flush();
        // Close B before New Tab finishes -> C shifts into index 1.
        tabsData.splice(1, 1);
        releaseNewTab4c();
        await nt4c;
        await sel4c;
        await flush(10);
        const r4c = [
          selectBodies4c,
          controllerActiveIdx,
          viewerCanInteract(),
          viewerRenderedPageId,
          viewerTabPageIds.size,
          tabsData.map((tab) => tab.url),
          nodes['v-tabs'].children.map((btn) => btn.children[0]),
        ];
        resetViewer(); closeSse();

        // 5. Nav/Back/Reload lock during verify, target_page_id pinning, and 422 drift re-verify.
        await startFixture([
          {{ index: 0, url: 'https://a', title: 'A', active: false, page_id: 'pid-A' }},
          {{ index: 1, url: 'https://b', title: 'B', active: true, page_id: 'pid-B' }},
        ]);
        controllerActiveIdx = 1;
        navCalls = [];
        backCalls = [];
        reloadCalls = [];
        let failShot5 = true;
        apiImpl = async (method, path, body) => {{
          if (method === 'POST' && path.endsWith('/page/tabs')) {{
            tabsData.push({{ index: tabsData.length, url: 'about:blank', title: 'D', active: false, page_id: 'pid-D' }});
            controllerActiveIdx = 2;
            throw {{ status: 422, code: 'state_uncertain', message: 'uncertain' }};
          }}
          if (method === 'GET' && path.endsWith('/page/screenshot')) {{
            if (failShot5) throw {{ status: 503, message: 'busy' }};
            const cur = tabsData[controllerActiveIdx];
            return makeShotResp(cur.page_id, 'rev-' + cur.page_id);
          }}
          if (method === 'GET' && path.endsWith('/page/tabs')) return {{ tabs: makeTabsSnap() }};
          if (method === 'POST' && path.endsWith('/page/navigate')) {{
            navCalls.push(body);
            const cur = tabsData[controllerActiveIdx];
            if (body?.target_page_id && body.target_page_id !== cur.page_id) {{
              throw {{ status: 422, code: 'state_uncertain', message: 'drift' }};
            }}
            cur.url = body.url;
            return {{ url: body.url }};
          }}
          if (method === 'POST' && path.endsWith('/page/back')) {{
            backCalls.push(body);
            return {{ url: tabsData[controllerActiveIdx].url }};
          }}
          if (method === 'POST' && path.endsWith('/page/reload')) {{
            reloadCalls.push(body);
            return {{ url: tabsData[controllerActiveIdx].url }};
          }}
          return {{}};
        }};
        await nodes['v-newtab'].onclick();
        await flush();
        pushSse('pid-B', 'rev-B');
        await flush(10);
        nodes['v-url'].value = 'https://blocked/during-verify';
        await nodes['v-nav'].onsubmit({{ preventDefault() {{}} }});
        await nodes['v-back'].onclick();
        await nodes['v-reload'].onclick();
        const r5Locked = [
          viewerCanInteract(),
          viewerNeedsVerify,
          nodes['v-back'].disabled,
          nodes['v-reload'].disabled,
          navSubmit.disabled,
          navCalls.length,
          backCalls.length,
          reloadCalls.length,
          nodes['v-url'].value,
          tabsData.map((tab) => tab.url),
        ];
        // Retry confirms D -> unlocks nav/back/reload and pins target_page_id=pid-D.
        failShot5 = false;
        nodes['v-retry-btn'].onclick();
        await flush(10);
        await nodes['v-back'].onclick();
        await nodes['v-reload'].onclick();
        nodes['v-url'].value = 'https://ok/d';
        await nodes['v-nav'].onsubmit({{ preventDefault() {{}} }});
        await flush(10);
        // Drift backend to A while viewer shows D -> 422 triggers verify + resync to A, keeps draft & locks while shot fails.
        controllerActiveIdx = 0;
        failShot5 = true;
        nodes['v-url'].value = 'https://drift/draft';
        await nodes['v-nav'].onsubmit({{ preventDefault() {{}} }});
        await flush(10);
        const r5DriftLocked = [
          viewerCanInteract(),
          viewerNeedsVerify,
          nodes['v-back'].disabled,
          nodes['v-reload'].disabled,
          navSubmit.disabled,
          nodes['v-retry-bar'].classList.contains('hidden'),
          nodes['v-url'].value,
          tabsData[0].url,
        ];
        failShot5 = false;
        nodes['v-retry-btn'].onclick();
        await flush(10);
        const r5 = [
          r5Locked,
          backCalls,
          reloadCalls,
          navCalls,
          r5DriftLocked,
          viewerCanInteract(),
          viewerRenderedPageId,
        ];
        resetViewer(); closeSse();

        console.log(JSON.stringify({{ r1Before, r1After, r2Before, r2After, r3, r4, r4b, r4c, r5 }}));
        """
    )
    assert result["r1Before"] == [False, True, "kept", 0, 2]
    assert result["r1After"] == [True, "pid-D", 1, "pid-D", "kept"]
    assert result["r2Before"] == [False, False, "kept2", 0, 2]
    assert result["r2After"] == [True, True, 1, "pid-B"]
    assert result["r3"] == [
        [[0], 0, False, True, True, True, 0, "https://local-check/early"],
        [0],
        1,
        2,
        True,
        "pid-D",
        [{"url": "https://local-check/d", "target_page_id": "pid-D"}],
        ["https://a", "https://b", "https://local-check/d"],
    ]
    assert result["r4"] == [
        [1, []],
        [0],
        0,
        True,
        "pid-A",
        [{"url": "https://a-only/x", "target_page_id": "pid-A"}],
        ["https://a-only/x", "https://b", "about:blank"],
    ]
    assert result["r4b"] == [
        [[1, {"page_id": "pid-B"}]],
        0,
        True,
        "pid-B",
        3,
        ["https://for-b", "https://c", "about:blank"],
    ]
    assert result["r4c"] == [
        [[1, {"page_id": "pid-B"}]],
        2,
        True,
        "pid-D",
        3,
        ["https://a", "https://c", "about:blank"],
        ["A", "C", "D"],
    ]
    assert result["r5"] == [
        [
            False,
            True,
            True,
            True,
            True,
            0,
            0,
            0,
            "https://blocked/during-verify",
            ["https://a", "https://b", "about:blank"],
        ],
        [{"target_page_id": "pid-D"}],
        [{"target_page_id": "pid-D"}],
        [
            {"url": "https://ok/d", "target_page_id": "pid-D"},
            {"url": "https://drift/draft", "target_page_id": "pid-D"},
        ],
        [False, True, True, True, True, False, "https://drift/draft", "https://a"],
        True,
        "pid-A",
    ]


def test_core_preferences_does_not_import_flet():
    import sys

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from src.core import preferences; assert 'flet' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr


def test_panel_preferences_round_trip_and_isolation(tmp_path):
    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container

    prefs_path = tmp_path / "preferences.json"
    prefs_path.write_text(
        json.dumps(
            {
                "language": "vi",
                "theme": "dark",
                "accent": "slate",
                "page_size": 50,
                "window": {"left": 10.0, "top": 20.0, "width": 1200.0, "height": 800.0},
            }
        ),
        encoding="utf-8",
    )

    desktop_client = TestClient(
        create_app(Container(), preferences_file=prefs_path),
        base_url="http://127.0.0.1",
    )
    html_res = desktop_client.get("/")
    assert html_res.status_code == 200
    match = re.search(r"const panelPrefs = (.*?);", html_res.text)
    assert match is not None
    assert json.loads(match[1]) == {
        "persist": True,
        "language": "vi",
        "theme": "dark",
        "accent": "slate",
        "page_size": 50,
    }

    patch_res = desktop_client.patch(
        "/api/v1/preferences",
        json={"theme": "light", "accent": "orange", "page_size": 100},
    )
    assert patch_res.status_code == 200
    assert patch_res.json() == {
        "language": "vi",
        "theme": "light",
        "accent": "orange",
        "page_size": 100,
    }
    saved_before_bad = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert saved_before_bad["window"] == {
        "left": 10.0,
        "top": 20.0,
        "width": 1200.0,
        "height": 800.0,
    }
    assert saved_before_bad["language"] == "vi"

    for raw_body in (
        b'{"theme": "neon"}',
        b'{"accent": "pink"}',
        b'{"language": "fr"}',
        b'{"page_size": 7}',
        b'{"page_size": true}',
        b'{"unknown": 1}',
        b'{"theme": "ok\\ud800"}',
    ):
        bad = desktop_client.patch(
            "/api/v1/preferences",
            content=raw_body,
            headers={"Content-Type": "application/json"},
        )
        assert bad.status_code == 422, (raw_body, bad.status_code, bad.text)
    assert json.loads(prefs_path.read_text(encoding="utf-8")) == saved_before_bad

    server_client = TestClient(create_app(Container()), base_url="http://127.0.0.1")
    server_html = server_client.get("/")
    assert server_html.status_code == 200
    server_match = re.search(r"const panelPrefs = (.*?);", server_html.text)
    assert server_match is not None and json.loads(server_match[1]) == {}
    assert server_client.patch("/api/v1/preferences", json={"theme": "dark"}).status_code == 404


def test_persist_preferences_coalesces_rapid_updates():
    snippet = PANEL[PANEL.index("let prefSaveInFlight = false;") : PANEL.index("const enc =")]
    result = run_js(
        f"""
        const panelPrefs = {{ persist: true }};
        let lang = "en", theme = "light", accent = "blue", pageSize = 20;
        const calls = [];
        const toasts = [];
        const t = (k, vars = {{}}) => `${{k}}:${{vars.keys || ""}}`;
        const toast = (msg, isErr) => toasts.push([msg, isErr]);
        let releaseFirst, rejectThird, maxInFlight = 0, inFlight = 0;
        async function api(method, path, body, opts) {{
          calls.push([method, path, body, opts]);
          inFlight += 1;
          maxInFlight = Math.max(maxInFlight, inFlight);
          try {{
            if (calls.length === 1) {{
              await new Promise((resolve) => {{ releaseFirst = resolve; }});
            }} else if (calls.length === 3) {{
              await new Promise((_, reject) => {{ rejectThird = reject; }});
            }}
          }} finally {{
            inFlight -= 1;
          }}
        }}
        {snippet}
        theme = "dark";
        persistPreferences({{ theme: "dark" }});
        theme = "light";
        persistPreferences({{ theme: "light" }});
        theme = "dark";
        persistPreferences({{ theme: "dark" }});
        accent = "orange";
        persistPreferences({{ accent: "orange" }});
        releaseFirst();
        await new Promise((r) => setTimeout(r, 20));
        // Verify a rejected in-flight call drains new edits, marks only failed keys unsaved, and supports explicit retry.
        lang = "vi";
        persistPreferences({{ language: "vi" }});
        pageSize = 50;
        persistPreferences({{ page_size: 50 }});
        rejectThird(new Error("transient"));
        await new Promise((r) => setTimeout(r, 20));
        const unsavedAfterFailure = [...prefUnsavedKeys];
        retryUnsavedPreferences();
        await new Promise((r) => setTimeout(r, 20));
        console.log(JSON.stringify({{ calls, maxInFlight, toasts, unsavedAfterFailure, unsavedAfterRetry: [...prefUnsavedKeys] }}));
        """
    )
    assert result["maxInFlight"] == 1
    assert result["calls"] == [
        ["PATCH", "/preferences", {"theme": "dark"}, {"keepalive": True}],
        ["PATCH", "/preferences", {"theme": "dark", "accent": "orange"}, {"keepalive": True}],
        ["PATCH", "/preferences", {"language": "vi"}, {"keepalive": True}],
        ["PATCH", "/preferences", {"page_size": 50}, {"keepalive": True}],
        ["PATCH", "/preferences", {"language": "vi"}, {"keepalive": True}],
    ]
    assert result["unsavedAfterFailure"] == ["language"]
    assert result["unsavedAfterRetry"] == []
    assert result["toasts"] == [["prefs_save_failed:prefs_lang_title:", True]]


def test_panel_preferences_two_tab_partial_patch_preserves_other_tab(tmp_path):
    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container

    prefs_path = tmp_path / "preferences.json"
    window = {"left": 100.0, "top": 80.0, "width": 1200.0, "height": 800.0}
    prefs_path.write_text(
        json.dumps(
            {
                "language": "en",
                "theme": "light",
                "accent": "blue",
                "page_size": 20,
                "window": window,
            }
        ),
        encoding="utf-8",
    )
    client = TestClient(
        create_app(Container(), preferences_file=prefs_path),
        base_url="http://127.0.0.1",
    )
    res_a = client.patch("/api/v1/preferences", json={"theme": "dark"})
    assert res_a.status_code == 200
    res_b = client.patch("/api/v1/preferences", json={"accent": "orange"})
    assert res_b.status_code == 200
    saved = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert saved == {
        "language": "en",
        "theme": "dark",
        "accent": "orange",
        "page_size": 20,
        "window": window,
    }


def test_persist_preferences_retry_ignores_double_click_and_closes_popover():
    snippet = PANEL[PANEL.index("let prefSaveInFlight = false;") : PANEL.index("const enc =")]
    result = run_js(
        f"""
        const panelPrefs = {{ persist: true }};
        let lang = "en", theme = "light", accent = "blue", pageSize = 20;
        let closeCalls = 0;
        const calls = [];
        const waiters = [];
        const bannerState = {{ hidden: true, btnDisabled: null }};
        const bannerEl = {{
          classList: {{
            add: (c) => {{ if (c === "hidden") bannerState.hidden = true; }},
            remove: (c) => {{ if (c === "hidden") bannerState.hidden = false; }},
          }},
          replaceChildren: (...kids) => {{
            const btn = kids.find((k) => k && k.id === "pref-retry-btn");
            bannerState.btnDisabled = btn ? Boolean(btn.disabled) : null;
          }},
        }};
        const $ = (id) => (id === "pref-save-error" ? bannerEl : null);
        const h = (tag, props = {{}}, ...children) => ({{ tag, ...props, children }});
        const icon = (name) => ({{ icon: name }});
        const t = (k, vars = {{}}) => `${{k}}:${{vars.keys || ""}}`;
        const toast = () => {{}};
        const closeAppearance = () => {{ closeCalls += 1; }};
        async function api(method, path, body, opts) {{
          const idx = calls.length;
          calls.push([method, path, body, opts]);
          if (idx === 0 || idx === 2 || idx === 3) {{
            throw new Error("forced-500");
          }}
          if (idx === 1 || idx === 4) {{
            await new Promise((resolve) => waiters.push({{ idx, resolve }}));
          }}
        }}
        {snippet}
        // 1. Initial accent=green save fails -> closes popover, keeps Retry enabled.
        accent = "green";
        persistPreferences({{ accent: "green" }});
        await new Promise((r) => setTimeout(r, 20));
        const afterFail1 = {{
          closeCalls,
          unsaved: [...prefUnsavedKeys],
          hidden: bannerState.hidden,
          btnDisabled: bannerState.btnDisabled,
        }};

        // 2. Double-click Retry while first retry is held -> button disabled, second click ignored.
        retryUnsavedPreferences();
        const whileRetryHeld = {{
          inFlight: prefSaveInFlight,
          btnDisabled: bannerState.btnDisabled,
          callsSoFar: calls.length,
        }};
        retryUnsavedPreferences();
        const callsAfterSecondClick = calls.length;
        waiters.shift().resolve();
        await new Promise((r) => setTimeout(r, 20));
        const afterRetryOk = {{
          unsaved: [...prefUnsavedKeys],
          hidden: bannerState.hidden,
          btnDisabled: bannerState.btnDisabled,
          totalCalls: calls.length,
        }};

        // 3. Repeated failure on retry re-enables Retry and closes popover again.
        accent = "orange";
        persistPreferences({{ accent: "orange" }});
        await new Promise((r) => setTimeout(r, 20));
        const beforeRetryFail = {{ closeCalls, btnDisabled: bannerState.btnDisabled }};
        retryUnsavedPreferences();
        await new Promise((r) => setTimeout(r, 20));
        const afterRetryFail = {{
          closeCalls,
          unsaved: [...prefUnsavedKeys],
          btnDisabled: bannerState.btnDisabled,
        }};

        // 4. Ordinary rapid edits still coalesce while a call is in flight.
        theme = "dark";
        persistPreferences({{ theme: "dark" }});
        pageSize = 50;
        persistPreferences({{ page_size: 50 }});
        theme = "light";
        persistPreferences({{ theme: "light" }});
        waiters.shift().resolve();
        await new Promise((r) => setTimeout(r, 20));

        console.log(JSON.stringify({{
          calls,
          afterFail1,
          whileRetryHeld,
          callsAfterSecondClick,
          afterRetryOk,
          beforeRetryFail,
          afterRetryFail,
        }}));
        """
    )
    assert result["afterFail1"] == {
        "closeCalls": 1,
        "unsaved": ["accent"],
        "hidden": False,
        "btnDisabled": False,
    }
    assert result["whileRetryHeld"] == {
        "inFlight": True,
        "btnDisabled": True,
        "callsSoFar": 2,
    }
    assert result["callsAfterSecondClick"] == 2
    assert result["afterRetryOk"] == {
        "unsaved": [],
        "hidden": True,
        "btnDisabled": None,
        "totalCalls": 2,
    }
    assert result["beforeRetryFail"] == {"closeCalls": 2, "btnDisabled": False}
    assert result["afterRetryFail"] == {
        "closeCalls": 3,
        "unsaved": ["accent"],
        "btnDisabled": False,
    }
    assert result["calls"] == [
        ["PATCH", "/preferences", {"accent": "green"}, {"keepalive": True}],
        ["PATCH", "/preferences", {"accent": "green"}, {"keepalive": True}],
        ["PATCH", "/preferences", {"accent": "orange"}, {"keepalive": True}],
        ["PATCH", "/preferences", {"accent": "orange"}, {"keepalive": True}],
        ["PATCH", "/preferences", {"theme": "dark"}, {"keepalive": True}],
        ["PATCH", "/preferences", {"page_size": 50, "theme": "light"}, {"keepalive": True}],
    ]


def _extract_vault_block() -> str:
    start = PANEL.index("// --- Unified Secrets Vault V1 (Phase 3")
    end = PANEL.index('$("vault-btn").onclick = openVaultOverlay;')
    return PANEL[start:end]


def test_vault_late_detail_reply_discarded_after_lock():
    block = _extract_vault_block()
    result = run_js(
        f"""
        const rendered = [];
        let modalsClosed = 0;
        const closeAllModals = () => {{ modalsClosed += 1; }};
        const nodes = {{
          'vault-overlay': {{
            classList: {{ add() {{}}, remove() {{}} }},
            querySelectorAll: () => [],
            querySelector: () => null,
            replaceChildren: (...args) => rendered.push(['gate', args.length]),
          }},
          'vault-count': {{ textContent: '' }},
          'vlt-rail': null,
          'vlt-list-pane': {{ replaceChildren() {{}} }},
          'vlt-detail-pane': {{ replaceChildren: (...args) => rendered.push(['detail', args]) }},
        }};
        const $ = id => nodes[id] ?? null;
        const h = (tag, props = {{}}, ...children) => ({{ tag, props, children }});
        const icon = (name) => ({{ icon: name }});
        const toast = () => {{}};
        const t = (k) => k;
        const enc = encodeURIComponent;
        const field = (lbl, el) => ({{ lbl, el }});
        const modal = () => {{}};
        const copyText = async () => true;
        const openTotpVaultModal = () => {{}};
        const refreshTotpCount = async () => {{}};
        const window = {{ addEventListener() {{}} }};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const setTimeout = () => 1;
        const clearTimeout = () => {{}};
        let resolveLate;
        const api = (method, path) => {{
          if (path === '/vault/items/secret-1') {{
            return new Promise((resolve) => {{ resolveLate = resolve; }});
          }}
          return Promise.resolve({{}});
        }};
        {block}
        vaultOverlayOpen = true;
        vaultSessionToken = 'sess-1';
        const p = openVaultItemDetail('secret-1');
        enterVaultLockedState(null);
        const renderedAfterLock = rendered.length;
        resolveLate({{ id: 'secret-1', type: 'login', title: 'Bank', password: 'LEAKED-SECRET' }});
        await p;
        console.log(JSON.stringify({{
          sessionToken: vaultSessionToken,
          detailAfterLate: vaultSelectedDetail,
          detailRenders: rendered.slice(renderedAfterLock).filter(([kind]) => kind === 'detail').length,
          modalsClosed,
        }}));
        """
    )
    assert result == {
        "sessionToken": None,
        "detailAfterLate": None,
        "detailRenders": 0,
        "modalsClosed": 1,
    }


def test_vault_clipboard_auto_clear_guard():
    block = _extract_vault_block()
    result = run_js(
        f"""
        let clipVal = '';
        let readMode = 'ok';
        let writeCalls = [];
        let toasts = [];
        const timers = [];
        const navigator = {{
          clipboard: {{
            readText: async () => {{
              if (readMode === 'deny') throw new Error('NotAllowedError');
              return clipVal;
            }},
            writeText: async (v) => {{ writeCalls.push(v); clipVal = v; }},
          }},
        }};
        const copyText = async (v) => {{ clipVal = v; return true; }};
        const toast = (m) => toasts.push(m);
        const t = (k, vars = {{}}) => k + (vars.lbl ? ':' + vars.lbl : '');
        const $ = () => null;
        const window = {{ addEventListener() {{}} }};
        const setTimeout = (fn) => {{ timers.push(fn); return timers.length; }};
        const clearTimeout = () => {{}};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const api = async () => ({{}});
        {block}

        // Case A: matching secret is cleared to ""
        await copyVaultSecret('secret-A', 'Password');
        await timers.pop()();
        const afterA = {{ clipVal, writeCalls: [...writeCalls], mem: vaultLastCopiedSecret }};

        // Case B: user copied B after A -> B is NOT wiped when clearing A
        writeCalls = [];
        await copyVaultSecret('secret-A', 'Password');
        const clearA = timers.pop();
        clipVal = 'user-copied-B';
        await clearA();
        const afterB = {{ clipVal, writeCalls: [...writeCalls], mem: vaultLastCopiedSecret }};

        // Case C: readText() denied -> clipboard NOT overwritten & non-destructive toast shown
        writeCalls = [];
        toasts = [];
        readMode = 'deny';
        await copyVaultSecret('secret-C', 'API Key');
        await timers.pop()();
        const afterDeny = {{ clipVal, writeCalls: [...writeCalls], mem: vaultLastCopiedSecret, toasts: [...toasts] }};

        console.log(JSON.stringify({{ afterA, afterB, afterDeny }}));
        """
    )
    assert result["afterA"] == {"clipVal": "", "writeCalls": [""], "mem": None}
    assert result["afterB"] == {"clipVal": "user-copied-B", "writeCalls": [], "mem": None}
    assert result["afterDeny"] == {
        "clipVal": "secret-C",
        "writeCalls": [],
        "mem": None,
        "toasts": ["vlt_copied_clear:API Key", "vlt_clip_skip"],
    }


def test_vault_url_safety_helpers():
    block = _extract_vault_block()
    result = run_js(
        f"""
        const $ = () => null;
        const window = {{ addEventListener() {{}} }};
        const api = async () => ({{}});
        {block}
        const cases = [
          'https://github.com/settings/security',
          'http://example.com',
          'javascript:alert(1)',
          'data:text/html,<script>alert(1)</script>',
          'https://user:pass@example.com/reset',
          '',
        ];
        console.log(JSON.stringify(cases.map((u) => [u, isSafeHttpsUrl(u), isSafeHttpUrl(u)])));
        """
    )
    assert result == [
        ["https://github.com/settings/security", True, True],
        ["http://example.com", False, True],
        ["javascript:alert(1)", False, False],
        ["data:text/html,<script>alert(1)</script>", False, False],
        ["https://user:pass@example.com/reset", False, False],
        ["", False, False],
    ]


def test_search_shortcut_ignores_main_search_when_vault_open():
    start = PANEL.index('document.addEventListener("keydown", (e) => {')
    handler = PANEL[start:].split("\n});", 1)[0] + "\n});"
    result = run_js(
        f"""
        let keydown, focused = false, prevented = false;
        const document = {{
          activeElement: {{ tagName: 'BUTTON' }},
          addEventListener: (_, fn) => keydown = fn,
        }};
        const nodes = {{
          app: {{ classList: {{ contains: () => false }} }},
          'modal-root': {{ lastElementChild: null }},
          viewer: {{ classList: {{ contains: () => true }} }},
          'vault-overlay': {{ classList: {{ contains: () => false }} }},
          search: {{ focus: () => focused = true }},
        }};
        const $ = id => nodes[id];
        {handler}
        keydown({{ key: '/', preventDefault: () => prevented = true }});
        console.log(JSON.stringify([focused, prevented]));
        """
    )
    assert result == [False, True]


def test_vault_clipboard_delayed_read_races():
    block = _extract_vault_block()
    result = run_js(
        f"""
        let clipVal = '';
        let writeCalls = [];
        const pendingReads = [];
        const timers = [];
        const navigator = {{
          clipboard: {{
            readText: () => new Promise((resolve) => pendingReads.push(resolve)),
            writeText: async (v) => {{ writeCalls.push(v); clipVal = v; }},
          }},
        }};
        const copyText = async (v) => {{ clipVal = v; return true; }};
        const toast = () => {{}};
        const t = (k) => k;
        const $ = () => null;
        const window = {{ addEventListener() {{}} }};
        const setTimeout = (fn) => {{ timers.push(fn); return timers.length; }};
        const clearTimeout = () => {{}};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const api = async () => ({{}});
        {block}

        // Case A -> B: old delayed readText() resolves "A" after B is copied -> B survives
        await copyVaultSecret('A', 'pw');
        const pClearA = timers.pop()();
        await copyVaultSecret('B', 'pw');
        pendingReads.shift()('A');
        await pClearA;
        const afterAB = {{ clipVal, writeCalls: [...writeCalls], mem: vaultLastCopiedSecret }};

        // Case A -> A: old delayed readText() resolves "A" after fresh A is copied -> fresh A survives
        writeCalls = [];
        await copyVaultSecret('A', 'pw');
        const pClearOldA = timers.pop()();
        await copyVaultSecret('A', 'pw');
        pendingReads.shift()('A');
        await pClearOldA;
        const afterAA = {{ clipVal, writeCalls: [...writeCalls], mem: vaultLastCopiedSecret }};

        console.log(JSON.stringify({{ afterAB, afterAA }}));
        """
    )
    assert result["afterAB"] == {"clipVal": "B", "writeCalls": [], "mem": "B"}
    assert result["afterAA"] == {"clipVal": "A", "writeCalls": [], "mem": "A"}


def test_vault_pagehide_synchronous_teardown_and_relock_resets_search():
    block = _extract_vault_block()
    result = run_js(
        f"""
        const listeners = {{}};
        const hiddenAdded = [];
        let modalsClosed = 0;
        let wipedInputs = 0;
        const closeAllModals = () => {{ modalsClosed += 1; }};
        const nodes = {{
          'vault-overlay': {{
            classList: {{ add: (c) => hiddenAdded.push(c), remove() {{}} }},
            querySelectorAll: () => [{{ value: 'secret-pw', set value(v) {{ if (v === '') wipedInputs += 1; }} }}],
            querySelector: () => null,
            replaceChildren() {{}},
          }},
          'vault-count': {{ textContent: '3' }},
        }};
        const $ = id => nodes[id] ?? null;
        const h = (tag, props = {{}}, ...children) => ({{ tag, props, children }});
        const icon = (name) => ({{ icon: name }});
        const toast = () => {{}};
        const t = (k) => k;
        const window = {{ addEventListener: (ev, fn) => {{ listeners[ev] = fn; }} }};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const setTimeout = () => 1;
        const clearTimeout = () => {{}};
        const api = async () => ({{}});
        {block}

        vaultOverlayOpen = true;
        vaultSessionToken = 'tok-1';
        totpSessionToken = 'totp-1';
        vaultStatusState = {{ locked: false, unlocked_for_client: true }};
        vaultSelectedDetail = {{ id: 'item-1', password: 'LEAK' }};
        vaultQuery = 'bank-secret';
        vaultSection = 'login';
        const genBefore = vaultUiGeneration;

        listeners.pagehide({{ persisted: true }});
        const afterPagehide = {{
          vaultSessionToken,
          totpSessionToken,
          genAdvanced: vaultUiGeneration > genBefore,
          vaultOverlayOpen,
          locked: vaultStatusState.locked,
          detail: vaultSelectedDetail,
          query: vaultQuery,
          section: vaultSection,
          modalsClosed,
          wipedInputs,
          hiddenAdded,
        }};

        // Also check normal relock resets search/section
        vaultOverlayOpen = true;
        vaultSessionToken = 'tok-2';
        vaultQuery = 'api-key-search';
        vaultSection = 'api_key';
        enterVaultLockedState(null);
        const afterRelock = {{ query: vaultQuery, section: vaultSection, locked: vaultStatusState.locked }};

        console.log(JSON.stringify({{ afterPagehide, afterRelock }}));
        """
    )
    assert result["afterPagehide"] == {
        "vaultSessionToken": None,
        "totpSessionToken": None,
        "genAdvanced": True,
        "vaultOverlayOpen": False,
        "locked": True,
        "detail": None,
        "query": "",
        "section": "all",
        "modalsClosed": 1,
        "wipedInputs": 1,
        "hiddenAdded": ["hidden"],
    }
    assert result["afterRelock"] == {"query": "", "section": "all", "locked": True}


def test_vault_late_watchtower_refresh_does_not_clobber_lock_screen():
    block = _extract_vault_block()
    result = run_js(
        f"""
        let workspaceRenders = 0;
        let totpCalls = 0;
        const nodes = {{
          'vault-overlay': {{
            classList: {{ add() {{}}, remove() {{}} }},
            querySelectorAll: () => [],
            querySelector: () => null,
            replaceChildren: (...args) => {{
              if (args.some((a) => a && a.props && a.props.class === 'vault-panes')) workspaceRenders += 1;
            }},
          }},
          'vault-count': {{ textContent: '' }},
          'vlt-rail': null,
        }};
        const $ = id => nodes[id] ?? null;
        const h = (tag, props = {{}}, ...children) => ({{ tag, props, children }});
        const icon = (name) => ({{ icon: name }});
        const toast = () => {{}};
        const t = (k) => k;
        const enc = encodeURIComponent;
        const field = (lbl, el) => ({{ lbl, el }});
        const modal = () => {{}};
        const copyText = async () => true;
        const openTotpVaultModal = () => {{}};
        const refreshTotpCount = async () => {{}};
        const window = {{ addEventListener() {{}} }};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const setTimeout = () => 1;
        const clearTimeout = () => {{}};
        let wtResolve, wtReject;
        let wtMode = 'resolve';
        const api = (method, path) => {{
          if (path === '/vault/status') return Promise.resolve({{ locked: false, needs_setup: false, corrupted: false, item_count: 1 }});
          if (path.startsWith('/vault/vaults')) return Promise.resolve({{ vaults: [] }});
          if (path.startsWith('/vault/items')) return Promise.resolve({{ items: [] }});
          if (path.startsWith('/vault/watchtower')) {{
            return new Promise((res, rej) => {{ wtResolve = res; wtReject = rej; }});
          }}
          if (path.startsWith('/totp/entries')) {{
            totpCalls += 1;
            return Promise.resolve({{ entries: [] }});
          }}
          return Promise.resolve({{}});
        }};
        {block}

        async function runCase(mode) {{
          workspaceRenders = 0;
          totpCalls = 0;
          vaultOverlayOpen = true;
          vaultSessionToken = 's';
          vaultStatusState = {{ locked: false, needs_setup: false, corrupted: false }};
          const p = loadVaultData();
          await new Promise((r) => Promise.resolve().then(() => Promise.resolve().then(r)));
          enterVaultLockedState(null);
          if (mode === 'resolve') wtResolve({{ total_flagged: 0 }});
          else wtReject(Object.assign(new Error('Aborted'), {{ name: 'AbortError' }}));
          await p;
          return {{ locked: vaultStatusState.locked, workspaceRenders, totpCalls }};
        }}
        const resOk = await runCase('resolve');
        const resAbort = await runCase('abort');
        console.log(JSON.stringify({{ resOk, resAbort }}));
        """
    )
    assert result == {
        "resOk": {"locked": True, "workspaceRenders": 0, "totpCalls": 0},
        "resAbort": {"locked": True, "workspaceRenders": 0, "totpCalls": 0},
    }


def test_vault_pending_selection_clears_old_detail_and_ignores_out_of_order():
    block = _extract_vault_block()
    result = run_js(
        f"""
        const nodes = {{
          'vlt-list-pane': {{ replaceChildren() {{}}, querySelector: () => null }},
          'vlt-detail-pane': {{ replaceChildren() {{}}, scrollTop: 0 }},
        }};
        const $ = id => nodes[id] ?? null;
        const h = (tag, props = {{}}, ...children) => ({{ tag, props, children }});
        const icon = (name) => ({{ icon: name }});
        const toast = () => {{}};
        const t = (k) => k;
        const enc = encodeURIComponent;
        const field = (lbl, el) => ({{ lbl, el }});
        const modal = () => {{}};
        const copyText = async () => true;
        const openTotpVaultModal = () => {{}};
        const refreshTotpCount = async () => {{}};
        const window = {{ addEventListener() {{}} }};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const setTimeout = () => 1;
        const clearTimeout = () => {{}};
        const resolvers = {{}};
        const api = (method, path) => new Promise((res) => {{ resolvers[path] = res; }});
        {block}

        vaultOverlayOpen = true;
        vaultSessionToken = 's';
        vaultSelectedDetail = {{ id: 'second', type: 'login', title: 'Second' }};

        // Select First -> Second cleared immediately; enter Edit draft -> late First ignored
        const p1 = openVaultItemDetail('first');
        const clearedImmediately = vaultSelectedDetail === null;
        vaultEditing = {{ mode: 'create', type: 'login', item: null }};
        resolvers['/vault/items/first']({{ id: 'first', type: 'login', title: 'First' }});
        await p1;
        const draftKept = vaultEditing?.mode === 'create' && vaultSelectedDetail === null;

        // Out-of-order: First slow, Second fast -> Second stays displayed
        const pSlow = openVaultItemDetail('first');
        const slowRes = resolvers['/vault/items/first'];
        const pFast = openVaultItemDetail('second');
        resolvers['/vault/items/second']({{ id: 'second', type: 'login', title: 'Second' }});
        await pFast;
        slowRes({{ id: 'first', type: 'login', title: 'First' }});
        await pSlow;
        const finalId = vaultSelectedDetail?.id || null;

        console.log(JSON.stringify({{ clearedImmediately, draftKept, finalId }}));
        """
    )
    assert result == {"clearedImmediately": True, "draftKept": True, "finalId": "second"}


def test_vault_no_literal_null_in_rail_or_generator():
    block = _extract_vault_block()
    result = run_js(
        f"""
        const railKids = [];
        let genKids = [];
        const nodes = {{
          'vlt-rail': {{ replaceChildren: (...args) => railKids.push(...args) }},
          'vlt-detail-pane': {{ replaceChildren: () => {{}}, scrollTop: 0 }},
        }};
        const $ = id => nodes[id] ?? null;
        const h = (tag, props = {{}}, ...children) => ({{
          tag, props, children,
          replaceChildren: (...args) => {{ if (props.id === 've-gen-box') genKids = args; }},
          classList: {{ toggle() {{}} }},
        }});
        const icon = (name) => ({{ icon: name }});
        const toast = () => {{}};
        const t = (k) => k;
        const enc = encodeURIComponent;
        const field = (lbl, el) => ({{ lbl, el }});
        const modal = () => {{}};
        const copyText = async () => true;
        const openTotpVaultModal = () => {{}};
        const refreshTotpCount = async () => {{}};
        const window = {{ addEventListener() {{}} }};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const setTimeout = () => 1;
        const clearTimeout = () => {{}};
        const api = async () => ({{}});
        {block}

        vaultItems = [];
        vaultFolders = [];
        vaultTotpEntries = [];
        renderVaultRail();
        vaultEditing = {{ mode: 'create', type: 'login', item: null }};
        renderVaultEditor(nodes['vlt-detail-pane']);
        console.log(JSON.stringify({{
          railNulls: railKids.filter((k) => k === null || k === undefined).length,
          genNulls: genKids.filter((k) => k === null || k === undefined).length,
        }}));
        """
    )
    assert result == {"railNulls": 0, "genNulls": 0}


def _run_vault_detail_js(scenario):
    block = _extract_vault_block()
    return run_js(
        f"""
        const byId = {{}};
        const mkEl = (tag, props = {{}}, ...children) => {{
            const el = {{
              tag, props, children, value: props.value ?? '', checked: false,
              disabled: !!props.disabled, isConnected: true, style: {{}},
              onsubmit: props.onsubmit, onclick: props.onclick,
              dataset: {{}}, classList: {{ add() {{}}, remove() {{}}, toggle() {{}} }},
              replaceChildren(...kids) {{ this.children = kids; }},
              addEventListener() {{}},
              querySelector() {{ return null; }},
            }};
          if (props.id) byId[props.id] = el;
          return el;
        }};
        const nodes = {{
          'vlt-rail': mkEl('aside', {{ id: 'vlt-rail' }}),
          'vlt-list-pane': mkEl('section', {{ id: 'vlt-list-pane' }}),
          'vlt-detail-pane': mkEl('section', {{ id: 'vlt-detail-pane' }}),
          'vault-count': mkEl('span', {{ id: 'vault-count' }}),
        }};
        const $ = (id) => nodes[id] ?? byId[id] ?? null;
        const h = mkEl;
        const icon = (n) => ({{ icon: n }});
        const toast = () => {{}};
        const t = (k) => k;
        const enc = encodeURIComponent;
        const field = (lbl, el) => mkEl('div', {{}}, lbl, el);
        let dialog;
        const modal = build => {{ dialog = build(() => {{}}); }};
        const copyText = async () => true;
        const openTotpVaultModal = () => {{}};
        const refreshTotpCount = async () => {{}};
        const window = {{ addEventListener() {{}} }};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const setTimeout = () => 1;
        const clearTimeout = () => {{}};
        const pending = [];
        let api = (method, path, body) => {{
          if (method === 'PATCH') return new Promise((res) => pending.push({{ path, body, res }}));
          if (path === '/vault/status') return Promise.resolve({{ locked: false, needs_setup: false, corrupted: false, item_count: 2 }});
          if (path.startsWith('/vault/vaults')) return Promise.resolve({{ vaults: [] }});
          if (path.startsWith('/vault/items?')) return Promise.resolve({{ items: [] }});
          if (path.startsWith('/vault/watchtower')) return Promise.resolve({{ total_flagged: 0 }});
          if (path.startsWith('/totp/entries')) return Promise.resolve({{ entries: [] }});
          return Promise.resolve({{}});
        }};
        {block}

        vaultOverlayOpen = true;
        vaultSessionToken = 's';
        vaultStatusState = {{ locked: false, needs_setup: false, corrupted: false }};
        vaultSelectedId = 'first';
        vaultSelectedDetail = {{ id: 'first', type: 'login', title: 'First', favorite: false, tags: [] }};
        renderVaultDetail();
        {scenario}
        """
    )


def test_vault_late_favorite_and_save_do_not_clobber_switched_item():
    result = _run_vault_detail_js(
        """
        const pFav = byId['vlt-fav-btn'].onclick();

        // User switches to Second while First Favorite PATCH is still in flight
        vaultDetailReqId += 1;
        vaultSelectedId = 'second';
        vaultSelectedDetail = { id: 'second', type: 'login', title: 'Second', favorite: false, tags: [] };
        renderVaultDetail();
        pending.shift().res({ id: 'first', type: 'login', title: 'First', favorite: true, tags: [] });
        await pFav;
        const afterLateFav = vaultSelectedDetail?.id;

        // Now test late Save PATCH after switching away to a different item
        vaultEditing = { mode: 'edit', type: 'login', item: { id: 'first', type: 'login', title: 'First', tags: [] } };
        renderVaultEditor(nodes['vlt-detail-pane']);
        const pSave = byId['vlt-editor-form'].onsubmit({ preventDefault() {} });
        vaultDetailReqId += 1;
        vaultEditing = null;
        vaultSelectedId = 'second';
        vaultSelectedDetail = { id: 'second', type: 'login', title: 'Second', favorite: false, tags: [] };
        pending.shift().res({ id: 'first', type: 'login', title: 'FirstEdited', tags: [] });
        await pSave;
        const afterLateSave = vaultSelectedDetail?.id;

        console.log(JSON.stringify({ afterLateFav, afterLateSave }));
        """
    )
    assert result == {"afterLateFav": "second", "afterLateSave": "second"}


def test_vault_pending_save_cannot_restore_stale_password():
    result = _run_vault_detail_js(
        """
        const submit = () => byId['vlt-editor-form'].onsubmit({ preventDefault() {} });
        byId['vlt-edit-btn'].onclick();
        byId['ve-pass'].value = 'changed';
        const saving = submit();
        byId['ve-cancel-btn'].onclick();
        const stayed = !!vaultEditing && byId['ve-cancel-btn'].disabled;
        const first = pending.shift();
        first.res({ id: 'first', type: 'login', ...first.body });
        await saving;
        byId['vlt-edit-btn'].onclick();
        byId['ve-title'].value = 'Rename only';
        const rename = submit();
        const second = pending.shift();
        second.res({ id: 'first', type: 'login', ...second.body });
        await rename;
        console.log(JSON.stringify([stayed, second.body.password, vaultSelectedDetail.title]));
        """
    )
    assert result == [True, "changed", "Rename only"]


def test_vault_watchtower_cannot_reopen_pending_edit():
    result = _run_vault_detail_js(
        """
        byId['vlt-edit-btn'].onclick();
        byId['ve-pass'].value = 'changed';
        const saving = byId['vlt-editor-form'].onsubmit({ preventDefault() {} });
        const patch = pending.shift();
        vaultDetailReqId++;
        vaultEditing = vaultSelectedId = null;
        vaultSection = 'watchtower';
        const wt = { total_flagged: 1, weak_passwords: [{ id: 'first', title: 'First' }],
          reused_passwords: [], expired_api_keys: [], expiring_api_keys: [] };
        vaultWatchtower = wt;
        renderVaultDetail();
        let reads = 0;
        const original = api;
        api = (m, p) => {
          if (p === '/vault/watchtower') return Promise.resolve(wt);
          if (p !== '/vault/items/first') return original(m, p);
          reads++;
          return Promise.resolve({ id: 'first', type: 'login', ...patch.body });
        };
        const edit = el => el?.tag === 'button' ? el : el?.children?.map(edit).find(Boolean);
        await edit(byId['vlt-watchtower-view']).onclick();
        const before = [reads, vaultSelectedId];
        patch.res({ id: 'first', type: 'login', ...patch.body });
        await saving;
        await edit(byId['vlt-watchtower-view']).onclick();
        console.log(JSON.stringify([...before, reads, vaultSelectedDetail.password]));
        """
    )
    assert result == [0, None, 1, "changed"]


def test_vault_same_item_actions_wait_for_each_other():
    result = _run_vault_detail_js(
        """
        const fav = byId['vlt-fav-btn'].onclick();
        renderVaultDetail();
        byId['vlt-arch-btn'].onclick();
        const count = pending.length;
        pending.shift().res({ ...vaultSelectedDetail, favorite: true });
        await fav;
        const archive = byId['vlt-arch-btn'].onclick();
        pending.shift().res({ ...vaultSelectedDetail, archived: true });
        await archive;
        console.log(JSON.stringify([count, vaultSelectedDetail.favorite, vaultSelectedDetail.archived,
          byId['vlt-item-detail'].inert]));
        """
    )
    assert result == [1, True, True, False]


def test_vault_linked_advance_blocks_edit_and_other_writes_until_refreshed():
    result = _run_vault_detail_js(
        """
        const item = { ...vaultSelectedDetail, totp_entry_id: 'h',
          linked_totp: { id: 'h', otp_type: 'hotp', counter: 2, code: '111111' } };
        vaultSelectedDetail = item;
        renderVaultDetail();
        const original = api;
        let finish, reads = 0;
        api = (method, path) => {
          if (path.endsWith('/hotp-next')) return new Promise(resolve => { finish = resolve; });
          if (method === 'GET' && path === '/vault/items/first') {
            reads++;
            return Promise.resolve({ ...item, linked_totp: { ...item.linked_totp, counter: 3, code: '222222' } });
          }
          return original(method, path);
        };
        const next = byId['vlt-linked-hotp-next'].onclick();
        byId['vlt-edit-btn'].onclick();
        byId['vlt-fav-btn'].onclick();
        const blocked = !vaultEditing && pending.length === 0 && byId['vlt-item-detail'].inert;
        finish({});
        await next;
        const fresh = vaultSelectedDetail?.linked_totp?.counter;
        byId['vlt-edit-btn'].onclick();
        const canEdit = !!vaultEditing;
        await byId['ve-cancel-btn'].onclick();
        console.log(JSON.stringify([blocked, fresh, canEdit, reads, vaultSelectedDetail.linked_totp.counter]));
        """
    )
    assert result == [True, 3, True, 2, 3]


def test_vault_cancel_edit_refetches_otp_before_copy():
    result = _run_vault_detail_js(
        """
        const login = { ...vaultSelectedDetail, totp_entry_id: 'otp',
          linked_totp: { id: 'otp', otp_type: 'hotp', counter: 2, code: '111111' } };
        vaultSelectedDetail = login;
        renderVaultDetail();
        byId['vlt-edit-btn'].onclick();
        let finish;
        api = () => new Promise(resolve => { finish = resolve; });
        const refresh = byId['ve-cancel-btn'].onclick();
        const cleared = !vaultSelectedDetail && !!byId['vlt-detail-loading'];
        finish({ ...login, linked_totp: { ...login.linked_totp, counter: 3, code: '222222' } });
        await refresh;
        console.log(JSON.stringify([cleared, vaultSelectedDetail.linked_totp.counter]));
        """
    )
    assert result == [True, 3]


@pytest.mark.parametrize("chosen,expected", [("work", "shared"), ("other", "other")])
def test_vault_move_folder_preserves_editor(chosen, expected):
    result = _run_vault_detail_js(
        """
        vaultFolders = ['work', 'other', 'shared'].map(id => ({ id, name: id }));
        vaultSelectedDetail.vault_id = 'work';
        byId['vlt-edit-btn'].onclick();
        const title = byId['ve-title'];
        title.value = 'Unsaved';
        byId['ve-vault'].value = CHOICE;
        openVaultFolderDeleteModal(vaultFolders[0]);
        byId['vf-move-to'].value = 'shared';
        const original = api;
        api = (m, p) => p === '/vault/vaults' ? Promise.resolve({ vaults: vaultFolders }) : original(m, p);
        await dialog.onsubmit({ preventDefault() {} });
        console.log(JSON.stringify([!!vaultEditing, byId['ve-title'] === title,
          title.value, byId['ve-vault'].value, vaultFolders.length]));
        """.replace("CHOICE", json.dumps(chosen))
    )
    assert result == [True, True, "Unsaved", expected, 2]


def test_vault_lock_wipes_immediately_even_if_server_fails():
    result = _run_vault_detail_js(
        """
        let reject, options;
        vaultAbortCtrl = new AbortController();
        const signal = vaultAbortCtrl.signal;
        api = (method, path, body, opts) => new Promise((_, fail) => { reject = fail; options = opts; });
        const request = lockVault();
        const now = [!vaultSessionToken, !vaultSelectedDetail, vaultStatusState.locked,
          signal.aborted, options.signal, options.extraHeaders['X-Vault-Session']];
        reject(Error('offline'));
        await request;
        console.log(JSON.stringify([...now, vaultStatusState.locked]));
        """
    )
    assert result == [True, True, True, True, None, "s", True]


def test_vault_hotp_old_poll_and_reverse_polls_do_not_roll_back_counter():
    block = _extract_vault_block()
    result = run_js(
        f"""
        const byId = {{}};
        const mkEl = (id) => {{
          const el = {{ id, textContent: '', disabled: false }};
          byId[id] = el;
          return el;
        }};
        mkEl('vlt-linked-otp-code');
        mkEl('vlt-linked-otp-rem');
        mkEl('vlt-linked-otp-copy');
        mkEl('vlt-linked-hotp-next');
        const $ = (id) => byId[id] ?? null;
        const h = () => ({{}});
        const icon = () => ({{}});
        const toast = () => {{}};
        const t = (k) => k;
        const enc = encodeURIComponent;
        const openTotpVaultModal = () => {{}};
        const window = {{ addEventListener() {{}} }};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const setTimeout = () => 1;
        const clearTimeout = () => {{}};
        const polls = [];
        const api = (method, path) => new Promise((res) => polls.push({{ path, res }}));
        {block}

        vaultOverlayOpen = true;
        vaultSessionToken = 's';
        vaultStatusState = {{ locked: false, needs_setup: false, corrupted: false }};
        vaultSelectedId = 'login-1';
        vaultSelectedDetail = {{
          id: 'login-1', type: 'login', totp_entry_id: 'h1', linked_totp_locked: false,
          linked_totp: {{ id: 'h1', otp_type: 'hotp', counter: 3, code: '333333', formatted_code: '333 333' }},
        }};

        // Two overlapping polls resolve in reverse order: #2 (slow) then #4 (fast) -> #4 must win
        const pOld = loadVaultTotpOnly();
        const pNew = loadVaultTotpOnly();
        polls[1].res({{ entries: [{{ id: 'h1', otp_type: 'hotp', counter: 4, code: '444444', formatted_code: '444 444' }}] }});
        await pNew;
        polls[0].res({{ entries: [{{ id: 'h1', otp_type: 'hotp', counter: 2, code: '222222', formatted_code: '222 222' }}] }});
        await pOld;
        const afterReverse = {{
          ctr: vaultSelectedDetail.linked_totp.counter,
          code: byId['vlt-linked-otp-code'].textContent,
          rem: byId['vlt-linked-otp-rem'].textContent,
        }};

        // Simulate poll started before Next invalidated vaultTotpReqId -> ignored
        const pBeforeNext = loadVaultTotpOnly();
        vaultTotpReqId += 1;
        vaultSelectedDetail.linked_totp = {{ id: 'h1', otp_type: 'hotp', counter: 5, code: '555555', formatted_code: '555 555' }};
        polls[2].res({{ entries: [{{ id: 'h1', otp_type: 'hotp', counter: 4, code: '444444', formatted_code: '444 444' }}] }});
        await pBeforeNext;
        console.log(JSON.stringify({{ afterReverse, afterNext: vaultSelectedDetail.linked_totp.counter }}));
        """
    )
    assert result == {
        "afterReverse": {"ctr": 4, "code": "444 444", "rem": "#4"},
        "afterNext": 5,
    }


def test_vault_clipboard_failed_write_and_late_write_after_lock():
    block = _extract_vault_block()
    result = run_js(
        f"""
        let clipVal = '';
        let writeCalls = [];
        let pendingWriteB = null;
        let failNext = false;
        const timers = [];
        const navigator = {{
          clipboard: {{
            readText: async () => clipVal,
            writeText: async (v) => {{ writeCalls.push(v); clipVal = v; }},
          }},
        }};
        const copyText = (v) => {{
          if (failNext) return Promise.resolve(false);
          if (v === 'C') return new Promise((res) => {{ pendingWriteB = () => {{ clipVal = 'C'; res(true); }}; }});
          clipVal = v;
          return Promise.resolve(true);
        }};
        const toast = () => {{}};
        const t = (k) => k;
        const $ = () => null;
        const window = {{ addEventListener() {{}} }};
        const setTimeout = (fn) => {{ timers.push(fn); return timers.length; }};
        const clearTimeout = () => {{}};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const api = async () => ({{}});
        {block}

        // Case 1: Copy A succeeds, failed B must NOT cancel A's timer or clear A tracking
        await copyVaultSecret('A', 'pw');
        const timerA = timers.pop();
        failNext = true;
        const bOk = await copyVaultSecret('B', 'pw');
        failNext = false;
        const keptA = vaultLastCopiedSecret === 'A';
        await timerA();
        const clearedA = clipVal === '' && writeCalls[0] === '';

        // Case 2: Start C, Lock fires before C finishes, then C finishes -> C immediately cleared
        writeCalls = [];
        clipVal = '';
        const pC = copyVaultSecret('C', 'pw');
        enterVaultLockedState(null);
        pendingWriteB();
        await pC;
        const lateCCleared = clipVal === '' && writeCalls.includes('');

        // Case 3: Start C, Lock fires, user copies unrelated 'OUTSIDE' before C finishes -> OUTSIDE preserved
        writeCalls = [];
        clipVal = '';
        const pC2 = copyVaultSecret('C', 'pw');
        enterVaultLockedState(null);
        const origFn = pendingWriteB;
        origFn();
        clipVal = 'OUTSIDE';
        await pC2;
        const outsidePreserved = clipVal === 'OUTSIDE' && !writeCalls.includes('');

        const old = copyVaultSecret('C');
        const newer = copyVaultSecret('D');
        pendingWriteB();
        await Promise.all([old, newer]);
        const newestWins = clipVal === 'D' && vaultLastCopiedSecret === 'D';
        let resume;
        navigator.clipboard.readText = () => new Promise(resolve => {{ resume = resolve; }});
        const lockClear = clearVaultClipboardIfMatches({{ teardown: true }});
        await clearVaultClipboardIfMatches({{ teardown: true }});
        resume(clipVal);
        await lockClear;
        const clearedAfterBack = clipVal === '' && vaultClipboardTimer === null;
        console.log(JSON.stringify({{ bOk, keptA, clearedA, lateCCleared, outsidePreserved, newestWins, clearedAfterBack }}));
        """
    )
    assert result == {
        "bOk": False,
        "keptA": True,
        "clearedA": True,
        "lateCCleared": True,
        "outsidePreserved": True,
        "newestWins": True,
        "clearedAfterBack": True,
    }


def test_vault_draft_survives_2fa_poll_and_folder_refresh():
    block = _extract_vault_block()
    result = run_js(
        f"""
        let editorRebuilds = 0;
        const vaultSelEl = {{
          id: 've-vault', value: 'v1', children: [],
          replaceChildren(...kids) {{ this.children = kids; }},
        }};
        const nodes = {{
          'vlt-rail': {{ replaceChildren() {{}} }},
          'vlt-list-pane': {{ replaceChildren() {{}}, querySelector: () => null }},
          'vlt-detail-pane': {{ replaceChildren() {{ editorRebuilds += 1; }}, scrollTop: 0 }},
          've-vault': vaultSelEl,
          'vault-count': {{ textContent: '' }},
        }};
        const $ = (id) => nodes[id] ?? null;
        const h = (tag, props = {{}}, ...children) => ({{ tag, props, children, value: props.value ?? '' }});
        const icon = () => ({{}});
        const toast = () => {{}};
        const t = (k) => k;
        const enc = encodeURIComponent;
        const openTotpVaultModal = () => {{}};
        const window = {{ addEventListener() {{}} }};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const setTimeout = () => 1;
        const clearTimeout = () => {{}};
        let resolveTotp;
        const api = (method, path) => {{
          if (path === '/vault/status') return Promise.resolve({{ locked: false, needs_setup: false, corrupted: false, item_count: 1 }});
          if (path.startsWith('/vault/vaults')) return Promise.resolve({{ vaults: [{{ id: 'v1', name: 'Work' }}, {{ id: 'v2', name: 'Extra' }}] }});
          if (path.startsWith('/vault/items?')) return Promise.resolve({{ items: [] }});
          if (path.startsWith('/vault/watchtower')) return Promise.resolve({{ total_flagged: 0 }});
          if (path.startsWith('/totp/entries')) return new Promise((res) => {{ resolveTotp = res; }});
          return Promise.resolve({{}});
        }};
        {block}

        vaultOverlayOpen = true;
        vaultSessionToken = 's';
        vaultSection = 'totp';
        vaultStatusState = {{ locked: false, needs_setup: false, corrupted: false }};
        const pTotp = loadVaultTotpOnly();
        vaultEditing = {{ mode: 'create', type: 'login', item: null }};
        resolveTotp({{ entries: [] }});
        await pTotp;
        const afterTotpPoll = editorRebuilds;

        // Non-silent loadVaultData during editing updates #ve-vault in place without rebuilding editor
        resolveTotp = null;
        const pFull = loadVaultData({{ silent: false }});
        for (let i = 0; i < 10 && !resolveTotp; i += 1) await Promise.resolve();
        if (resolveTotp) resolveTotp({{ entries: [] }});
        await pFull;
        console.log(JSON.stringify({{
          afterTotpPoll,
          afterFullLoad: editorRebuilds,
          folderVal: vaultSelEl.value,
          folderCount: vaultSelEl.children.length,
        }}));
        """
    )
    assert result == {
        "afterTotpPoll": 0,
        "afterFullLoad": 0,
        "folderVal": "v1",
        "folderCount": 2,
    }


def test_vault_reverse_section_and_search_discard_stale_list():
    block = _extract_vault_block()
    result = run_js(
        f"""
        const nodes = {{
          'vlt-rail': {{ replaceChildren() {{}} }},
          'vlt-list-pane': {{ replaceChildren() {{}}, querySelector: () => null }},
          'vlt-detail-pane': {{ replaceChildren() {{}}, scrollTop: 0 }},
          'vault-count': {{ textContent: '' }},
        }};
        const $ = (id) => nodes[id] ?? null;
        const h = (tag, props = {{}}, ...children) => ({{ tag, props, children }});
        const icon = () => ({{}});
        const toast = () => {{}};
        const t = (k) => k;
        const enc = encodeURIComponent;
        const openTotpVaultModal = () => {{}};
        const window = {{ addEventListener() {{}} }};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const setTimeout = () => 1;
        const clearTimeout = () => {{}};
        const itemResolvers = {{}};
        const api = (method, path) => {{
          if (path === '/vault/status') return Promise.resolve({{ locked: false, needs_setup: false, corrupted: false, item_count: 1 }});
          if (path.startsWith('/vault/vaults')) return Promise.resolve({{ vaults: [] }});
          if (path.startsWith('/vault/watchtower')) return Promise.resolve({{ total_flagged: 0 }});
          if (path.startsWith('/totp/entries')) return Promise.resolve({{ entries: [] }});
          if (path.startsWith('/vault/items?')) {{
            return new Promise((res) => {{ itemResolvers[path] = res; }});
          }}
          return Promise.resolve({{}});
        }};
        {block}

        vaultOverlayOpen = true;
        vaultSessionToken = 's';
        vaultStatusState = {{ locked: false, needs_setup: false, corrupted: false }};

        // Start Logins load, switch to Notes, Notes completes, then stale Logins completes
        vaultSection = 'login';
        const pLogin = loadVaultData({{ silent: true }});
        await Promise.resolve();
        await Promise.resolve();
        vaultSection = 'note';
        const pNote = loadVaultData({{ silent: true }});
        await Promise.resolve();
        await Promise.resolve();
        itemResolvers['/vault/items?item_type=note']({{ items: [] }});
        await pNote;
        itemResolvers['/vault/items?item_type=login']({{ items: [{{ id: 'l1', type: 'login', title: 'StaleLogin' }}] }});
        await pLogin;
        const afterSwitch = vaultItems.length;

        // Start query "First", change query to "Second", "Second" completes, stale "First" completes
        vaultSection = 'all';
        vaultQuery = 'First';
        const pQ1 = loadVaultData({{ silent: true }});
        await Promise.resolve();
        await Promise.resolve();
        vaultQuery = 'Second';
        const pQ2 = loadVaultData({{ silent: true }});
        await Promise.resolve();
        await Promise.resolve();
        itemResolvers['/vault/items?q=Second']({{ items: [{{ id: 's2', type: 'login', title: 'Second' }}] }});
        await pQ2;
        itemResolvers['/vault/items?q=First']({{ items: [{{ id: 'f1', type: 'login', title: 'First' }}] }});
        await pQ1;
        console.log(JSON.stringify({{ afterSwitch, ids: vaultItems.map((i) => i.id) }}));
        """
    )
    assert result == {"afterSwitch": 0, "ids": ["s2"]}


def test_vault_double_click_save_and_hotp_next_single_flight():
    block = _extract_vault_block()
    result = run_js(
        f"""
        const byId = {{}};
        const mkEl = (tag, props = {{}}, ...children) => {{
            const el = {{
              tag, props, children, value: props.value ?? '', checked: false,
              disabled: !!props.disabled, isConnected: true, style: {{}},
              onsubmit: props.onsubmit, onclick: props.onclick,
              dataset: {{}}, classList: {{ add() {{}}, remove() {{}}, toggle() {{}} }},
              replaceChildren(...kids) {{ this.children = kids; }},
              addEventListener() {{}},
              querySelector() {{ return null; }},
            }};
          if (props.id) byId[props.id] = el;
          return el;
        }};
        const nodes = {{
          'vlt-rail': mkEl('aside', {{ id: 'vlt-rail' }}),
          'vlt-list-pane': mkEl('section', {{ id: 'vlt-list-pane' }}),
          'vlt-detail-pane': mkEl('section', {{ id: 'vlt-detail-pane' }}),
          'vault-count': mkEl('span', {{ id: 'vault-count' }}),
        }};
        const $ = (id) => nodes[id] ?? byId[id] ?? null;
        const h = mkEl;
        const icon = (n) => ({{ icon: n }});
        const toast = () => {{}};
        const t = (k) => k;
        const enc = encodeURIComponent;
        const field = (lbl, el) => mkEl('div', {{}}, lbl, el);
        const modal = () => {{}};
        const copyText = async () => true;
        const openTotpVaultModal = () => {{}};
        const refreshTotpCount = async () => {{}};
        const window = {{ addEventListener() {{}} }};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const setTimeout = () => 1;
        const clearTimeout = () => {{}};
        let savePosts = 0, hotpPosts = 0;
        let resolveSave, resolveHotp;
        const api = (method, path) => {{
          if (method === 'POST' && path === '/vault/items') {{
            savePosts += 1;
            return new Promise((res) => {{ resolveSave = res; }});
          }}
          if (method === 'POST' && path.endsWith('/hotp-next')) {{
            hotpPosts += 1;
            return new Promise((res) => {{ resolveHotp = res; }});
          }}
          if (path === '/vault/status') return Promise.resolve({{ locked: false, needs_setup: false, corrupted: false, item_count: 1 }});
          if (path.startsWith('/vault/vaults')) return Promise.resolve({{ vaults: [] }});
          if (path.startsWith('/vault/items?')) return Promise.resolve({{ items: [] }});
          if (path.startsWith('/vault/items/')) return Promise.resolve({{ id: 'l1', type: 'login', totp_entry_id: 'h1', linked_totp: {{ id: 'h1', otp_type: 'hotp', counter: 3, code: '333333', formatted_code: '333 333' }} }});
          if (path.startsWith('/vault/watchtower')) return Promise.resolve({{ total_flagged: 0 }});
          if (path.startsWith('/totp/entries')) return Promise.resolve({{ entries: [] }});
          return Promise.resolve({{}});
        }};
        {block}

        vaultOverlayOpen = true;
        vaultSessionToken = 's';
        vaultStatusState = {{ locked: false, needs_setup: false, corrupted: false }};
        vaultEditing = {{ mode: 'create', type: 'login', item: null }};
        renderVaultEditor(nodes['vlt-detail-pane']);
        byId['ve-title'].value = 'OnlyOne';
        const pS1 = byId['vlt-editor-form'].onsubmit({{ preventDefault() {{}} }});
        const pS2 = byId['vlt-editor-form'].onsubmit({{ preventDefault() {{}} }});
        resolveSave({{ id: 'new1', type: 'login', title: 'OnlyOne', tags: [] }});
        await Promise.all([pS1, pS2]);

        vaultSelectedId = 'l1';
        vaultSelectedDetail = {{
          id: 'l1', type: 'login', title: 'HotpLogin', totp_entry_id: 'h1', linked_totp_locked: false,
          linked_totp: {{ id: 'h1', otp_type: 'hotp', counter: 2, code: '222222', formatted_code: '222 222' }},
        }};
        renderVaultDetail();
        const pH1 = byId['vlt-linked-hotp-next'].onclick();
        const pH2 = byId['vlt-linked-hotp-next'].onclick();
        resolveHotp({{}});
        await Promise.all([pH1, pH2]);

        console.log(JSON.stringify({{ savePosts, hotpPosts }}));
        """
    )
    assert result == {"savePosts": 1, "hotpPosts": 1}


def _extract_download_fn() -> str:
    start = PANEL.index("async function download(filename, text, type) {")
    end = PANEL.index("function openCookies(p) {")
    return PANEL[start:end]


def test_vault_backup_export_uses_desktop_save_bridge_and_handles_cancel_error():
    dl_fn = _extract_download_fn()
    block = _extract_vault_block()
    result = run_js(
        f"""
        const byId = {{}};
        const appended = [];
        const removed = [];
        const clicked = [];
        const mkEl = (tag, props = {{}}, ...kids) => {{
          const el = {{
            tag,
            value: props.value ?? '',
            checked: Boolean(props.checked),
            disabled: Boolean(props.disabled),
            className: props.class || '',
            style: {{ display: 'none' }},
            dataset: {{}},
            type: props.type || '',
            id: props.id || '',
            href: props.href || '',
            download: props.download || '',
            textContent: '',
            children: [],
            isConnected: true,
            classList: {{
              add() {{}}, remove() {{}},
              contains: () => false,
            }},
            addEventListener() {{}},
            setAttribute() {{}},
            replaceChildren(...c) {{
              this.children = c;
              const reg = (node) => {{
                if (!node || typeof node !== 'object') return;
                if (node.id) byId[node.id] = node;
                if (Array.isArray(node.children)) node.children.forEach(reg);
              }};
              c.forEach(reg);
            }},
            click() {{ clicked.push({{ tag: this.tag, href: this.href, download: this.download, attached: appended.includes(this) }}); }},
            remove() {{ removed.push(this); }},
          }};
          for (const [k, v] of Object.entries(props)) {{
            if (k.startsWith('on')) el[k] = v;
          }}
          if (kids.length === 1 && typeof kids[0] === 'string') el.textContent = kids[0];
          else el.children = kids.filter(Boolean);
          if (el.id) byId[el.id] = el;
          return el;
        }};
        const h = mkEl;
        const field = (label, input) => mkEl('div', {{}}, label, input);
        const icon = () => mkEl('span', {{}});
        let modalRoot = null;
        let modalOpts = null;
        const modal = (builder, opts = {{}}) => {{ modalOpts = opts; modalRoot = builder(() => opts.onClose?.()); }};
        const t = (k) => k;
        const toast = () => {{}};
        const $ = () => null;
        const document = {{ body: {{ append(el) {{ appended.push(el); }} }} }};
        const Blob = class {{ constructor(parts, opts) {{ this.parts = parts; this.opts = opts; }} }};
        const URL = {{ createObjectURL: () => 'blob:fallback-1', revokeObjectURL: () => {{}} }};
        const setTimeout = () => 1;
        const clearTimeout = () => {{}};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        let saveMode = 'cancel';
        let saveCalls = 0;
        let exportPosts = 0;
        let resolveSave;
        let holdExportPost = null;
        const window = {{
          addEventListener() {{}},
          pywebview: {{
            api: {{
              save_file: async (filename, content) => {{
                saveCalls += 1;
                if (saveMode === 'cancel') return {{ saved: false, cancelled: true }};
                if (saveMode === 'error') return {{ saved: false, cancelled: false, error: 'disk full' }};
                if (saveMode === 'empty_error') return {{ saved: false, cancelled: false, error: '' }};
                if (saveMode === 'malformed') return {{}};
                if (saveMode === 'null') return null;
                if (saveMode === 'false_only') return {{ saved: false }};
                if (saveMode === 'hold') return new Promise((res) => {{ resolveSave = () => res({{ saved: true, cancelled: false, filename: 'picked.roncvault.json' }}); }});
                return {{ saved: true, cancelled: false, filename }};
              }},
            }},
          }},
        }};
        const api = async (method, path) => {{
          if (method === 'POST' && path === '/vault/backup/export') {{
            exportPosts += 1;
            if (holdExportPost) return holdExportPost();
            return {{ filename: 'server.roncvault.json', backup: {{ encrypted: true }} }};
          }}
          return {{}};
        }};
        {dl_fn}
        {block}

        vaultOverlayOpen = true;
        vaultSessionToken = 's';
        vaultStatusState = {{ locked: false, needs_setup: false, corrupted: false }};
        openVaultBackupModal();
        const findMsgNode = (root) => {{
          if (!root || typeof root !== 'object') return null;
          if (typeof root.className === 'string' && root.className.split(' ').includes('msg')) return root;
          for (const k of (root.children || [])) {{
            const got = findMsgNode(k);
            if (got) return got;
          }}
          return null;
        }};
        const msgEl = findMsgNode(modalRoot);
        byId['vb-exp-pw'].value = 'BackupPass!1';
        await byId['vb-export-btn'].onclick();
        const afterCancel = {{ pw: byId['vb-exp-pw'].value, cls: msgEl.className, txt: msgEl.textContent }};

        // Error -> passphrase preserved, error shown
        saveMode = 'error';
        await byId['vb-export-btn'].onclick();
        const afterError = {{ pw: byId['vb-exp-pw'].value, cls: msgEl.className, txt: msgEl.textContent }};

        // Empty error / malformed / null / saved:false -> always msg err with fallback text & passphrase preserved
        const badResults = {{}};
        for (const mode of ['empty_error', 'malformed', 'null', 'false_only']) {{
          saveMode = mode;
          byId['vb-exp-pw'].value = 'BackupPass!Bad';
          await byId['vb-export-btn'].onclick();
          badResults[mode] = {{ pw: byId['vb-exp-pw'].value, cls: msgEl.className, nonEmpty: Boolean(msgEl.textContent) }};
        }}

        // Double click while pending -> only 1 POST (exportPosts goes 6 -> 7)
        byId['vb-exp-pw'].value = 'BackupPass!1';
        saveMode = 'hold';
        const p1 = byId['vb-export-btn'].onclick();
        const p2 = byId['vb-export-btn'].onclick();
        await new Promise((r) => Promise.resolve().then(() => Promise.resolve().then(r)));
        const frozenDuringSave = byId['vb-exp-pw'].disabled === true && byId['vb-inc-totp'].disabled === true && byId['vb-export-btn'].disabled === true;
        resolveSave();
        await Promise.all([p1, p2]);
        const thawedAfterSave = byId['vb-exp-pw'].disabled === false && byId['vb-inc-totp'].disabled === false && byId['vb-export-btn'].disabled === false;
        const afterOk = {{ pw: byId['vb-exp-pw'].value, cls: msgEl.className, txt: msgEl.textContent }};
        const postsAfterDbl = exportPosts;

        // Tab switch while export pending -> inputs stay disabled and re-enable on finish
        byId['vb-exp-pw'].value = 'BackupPass!2';
        saveMode = 'hold';
        const pTab = byId['vb-export-btn'].onclick();
        await new Promise((r) => Promise.resolve().then(() => Promise.resolve().then(r)));
        const oldBtn = byId['vb-export-btn'];
        oldBtn.isConnected = false;
        byId['vb-tab-imp'].onclick({{ target: byId['vb-tab-imp'] }});
        byId['vb-tab-exp'].onclick({{ target: byId['vb-tab-exp'] }});
        const rebuiltBtn = byId['vb-export-btn'];
        const disabledWhilePending = rebuiltBtn !== oldBtn && rebuiltBtn.disabled === true && byId['vb-exp-pw'].disabled === true && byId['vb-inc-totp'].disabled === true;
        resolveSave();
        await pTab;
        const reenabledAfterTabSwitch = rebuiltBtn.disabled === false && byId['vb-exp-pw'].disabled === false && byId['vb-inc-totp'].disabled === false;

        // Closing modal mid-POST skips opening OS Save dialog and wipes passphrase
        const saveCallsBeforeClose = saveCalls;
        let finishPost;
        holdExportPost = () => new Promise((res) => {{ finishPost = () => res({{ filename: 'late.roncvault.json', backup: {{ encrypted: true }} }}); }});
        byId['vb-exp-pw'].value = 'BackupPass!3';
        const pClose = byId['vb-export-btn'].onclick();
        modalOpts.onClose();
        const pwClearedOnClose = byId['vb-exp-pw'].value === '';
        finishPost();
        await pClose;
        holdExportPost = null;
        const skippedSaveAfterClose = saveCalls === saveCallsBeforeClose;

        // Without pywebview -> falls back to <a download> attached to document.body
        delete window.pywebview;
        const fb = await download('fb.json', '{{}}', 'application/json');
        const fallbackAttached = clicked.length === 1 && clicked[0].attached === true && clicked[0].download === 'fb.json' && removed.length === 1;

        console.log(JSON.stringify({{ afterCancel, afterError, badResults, frozenDuringSave, thawedAfterSave, afterOk, postsAfterDbl, disabledWhilePending, reenabledAfterTabSwitch, pwClearedOnClose, skippedSaveAfterClose, fb, fallbackAttached }}));
        """
    )
    assert result == {
        "afterCancel": {"pw": "BackupPass!1", "cls": "msg info", "txt": "vlt_bk_cancelled"},
        "afterError": {"pw": "BackupPass!1", "cls": "msg err", "txt": "disk full"},
        "badResults": {
            mode: {"pw": "BackupPass!Bad", "cls": "msg err", "nonEmpty": True}
            for mode in ("empty_error", "malformed", "null", "false_only")
        },
        "frozenDuringSave": True,
        "thawedAfterSave": True,
        "afterOk": {"pw": "", "cls": "msg ok", "txt": "picked.roncvault.json"},
        "postsAfterDbl": 7,
        "disabledWhilePending": True,
        "reenabledAfterTabSwitch": True,
        "pwClearedOnClose": True,
        "skippedSaveAfterClose": True,
        "fb": {"saved": True, "cancelled": False, "filename": "fb.json"},
        "fallbackAttached": True,
    }


def test_cookies_export_rejects_empty_and_malformed_save_error():
    dl_fn = _extract_download_fn()
    start = PANEL.index("function openCookies(p) {")
    end = PANEL.index("// --- MCP setup guide")
    cookies_fn = PANEL[start:end]
    result = run_js(
        f"""
        const toasts = [];
        const mkEl = (tag, props = {{}}, ...kids) => {{
          const el = {{
            tag,
            value: props.value ?? '',
            disabled: Boolean(props.disabled),
            className: props.class || '',
            style: {{}},
            dataset: {{}},
            textContent: '',
            children: [],
            isConnected: true,
            classList: {{ add() {{}}, remove() {{}}, contains: () => false }},
            replaceChildren(...c) {{ this.children = c; }},
            append(...c) {{ this.children.push(...c); }},
          }};
          for (const [k, v] of Object.entries(props)) {{
            if (k.startsWith('on')) el[k] = v;
          }}
          if (kids.length === 1 && typeof kids[0] === 'string') el.textContent = kids[0];
          else el.children = kids.filter(Boolean);
          return el;
        }};
        const h = mkEl;
        const icon = () => mkEl('span', {{}});
        const modalHead = () => mkEl('div', {{}});
        const t = (k) => k;
        const toast = (m, isErr) => toasts.push({{ m, isErr: Boolean(isErr) }});
        const enc = encodeURIComponent;
        const running = new Set();
        const profiles = [{{ name: 'demo', fingerprint: null }}];
        let storageOffline = false;
        let storageError = '';
        let lang = 'en';
        let syncOpenCookies = null;
        let modalRoot = null;
        const modal = (builder) => {{ modalRoot = builder(() => {{}}); }};
        const api = async () => ({{
          text: async () => '[]',
          headers: {{ get: () => '2' }},
        }});
        let saveRes = {{ saved: false, cancelled: false, error: '' }};
        const window = {{
          pywebview: {{ api: {{ save_file: async () => saveRes }} }},
        }};
        const findNodes = (root, pred, out = []) => {{
          if (!root || typeof root !== 'object') return out;
          if (pred(root)) out.push(root);
          for (const k of (root.children || [])) findNodes(k, pred, out);
          return out;
        }};
        {dl_fn}
        {cookies_fn}

        openCookies({{ name: 'demo', fingerprint: null }});
        const btns = findNodes(modalRoot, (n) => n.tag === 'button');
        const msgEl = findNodes(modalRoot, (n) => n.className === 'msg')[0];

        saveRes = {{ saved: false, cancelled: false, error: '' }};
        await btns[0].onclick();
        const emptyErr = {{ cls: msgEl.className, nonEmpty: Boolean(msgEl.textContent), toasts: toasts.length }};

        saveRes = {{}};
        await btns[0].onclick();
        const malformedErr = {{ cls: msgEl.className, nonEmpty: Boolean(msgEl.textContent), toasts: toasts.length }};

        saveRes = {{ saved: false, cancelled: true }};
        await btns[0].onclick();
        const cancelled = {{ cls: msgEl.className, txt: msgEl.textContent, toasts: toasts.length }};

        saveRes = {{ saved: true, cancelled: false, filename: 'demo_cookies.json' }};
        await btns[0].onclick();
        const ok = {{ toasts: toasts.slice() }};

        console.log(JSON.stringify({{ emptyErr, malformedErr, cancelled, ok }}));
        """
    )
    assert result == {
        "emptyErr": {"cls": "msg err", "nonEmpty": True, "toasts": 0},
        "malformedErr": {"cls": "msg err", "nonEmpty": True, "toasts": 0},
        "cancelled": {"cls": "msg info", "txt": "", "toasts": 0},
        "ok": {"toasts": [{"m": "exported", "isErr": False}]},
    }


def test_totp_modal_backup_export_tab_switch_and_lock_guard():
    dl_fn = _extract_download_fn()
    start = PANEL.index('const TOTP_LOCK_MARKER_KEY = "foxprofile.totpLockUnresolved";')
    end = PANEL.index("// --- Unified Secrets Vault V1 (Phase 3")
    totp_fn = PANEL[start:end]
    result = run_js(
        f"""
        const byId = {{}};
        const allButtons = [];
        const pendingModals = new Set();
        const mkEl = (tag, props = {{}}, ...kids) => {{
          const el = {{
            tag,
            value: props.value ?? '',
            checked: Boolean(props.checked),
            disabled: Boolean(props.disabled),
            className: props.class || '',
            style: {{ display: 'none' }},
            dataset: {{}},
            type: props.type || '',
            id: props.id || '',
            textContent: '',
            children: [],
            isConnected: true,
            classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains: () => false }},
            addEventListener() {{}},
            setAttribute() {{}},
            replaceChildren(...c) {{
              this.children = c;
              const reg = (node) => {{
                if (!node || typeof node !== 'object') return;
                if (node.id) byId[node.id] = node;
                if (node.tag === 'button') allButtons.push(node);
                if (Array.isArray(node.children)) node.children.forEach(reg);
              }};
              c.forEach(reg);
            }},
            append(...c) {{ this.children.push(...c); }},
            querySelector: () => null,
            querySelectorAll: () => [],
            focus() {{}},
          }};
          for (const [k, v] of Object.entries(props)) {{
            if (k.startsWith('on')) el[k] = v;
          }}
          if (kids.length === 1 && typeof kids[0] === 'string') el.textContent = kids[0];
          else el.children = kids.filter(Boolean);
          if (el.id) byId[el.id] = el;
          if (el.tag === 'button') allButtons.push(el);
          return el;
        }};
        const h = mkEl;
        const field = (label, input) => mkEl('div', {{}}, label, input);
        const icon = () => mkEl('span', {{}});
        const t = (k) => k;
        const toast = () => {{}};
        const $ = () => null;
        const setTimeout = () => 1;
        const clearTimeout = () => {{}};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const refreshTotpCount = () => {{}};
        let modalOpts = null;
        let modalRoot = null;
        const modal = (builder, opts = {{}}) => {{ modalOpts = opts; modalRoot = builder(() => opts.onDismiss?.()); }};
        const findNodes = (root, pred, out = []) => {{
          if (!root || typeof root !== 'object') return out;
          if (pred(root)) out.push(root);
          for (const k of (root.children || [])) findNodes(k, pred, out);
          return out;
        }};
        const refresh = () => {{}};
        let saveMode = 'ok';
        let saveCalls = 0;
        let resolveSave;
        let holdExportPost = null;
        let holdLockPost = null;
        let importFileClicks = 0;
        const window = {{
          pywebview: {{
            api: {{
              save_file: async (filename) => {{
                saveCalls += 1;
                if (saveMode === 'cancel') return {{ saved: false, cancelled: true }};
                if (saveMode === 'error') return {{ saved: false, cancelled: false, error: 'io err' }};
                if (saveMode === 'empty_error') return {{ saved: false, cancelled: false, error: '' }};
                if (saveMode === 'malformed') return {{}};
                if (saveMode === 'hold') return new Promise((res) => {{ resolveSave = () => res({{ saved: true, cancelled: false, filename }}); }});
                if (saveMode === 'hold_cancel') return new Promise((res) => {{ resolveSave = () => res({{ saved: false, cancelled: true }}); }});
                return {{ saved: true, cancelled: false, filename }};
              }},
            }},
          }},
        }};
        let vaultSessionToken = null;
        let totpSessionToken = 't';
        let statusCalls = 0;
        let entriesCalls = 0;
        let exportPosts = 0;
        let unlockPosts = 0;
        let serverLocked = false;
        const api = async (method, path) => {{
          if (path === '/totp/status') {{
            statusCalls += 1;
            return {{ encrypted: true, paired: false, locked: serverLocked, entry_count: 0, groups: [], unsynced_profiles: 0 }};
          }}
          if (path.startsWith('/totp/entries')) {{
            entriesCalls += 1;
            return {{ entries: [], encrypted: true }};
          }}
          if (path === '/browser/running') return {{ running: [] }};
          if (method === 'POST' && path === '/totp/unlock') {{
            unlockPosts += 1;
            serverLocked = false;
            return {{ locked: false, paired: false }};
          }}
          if (method === 'POST' && path === '/totp/lock?standalone_only=true') {{
            if (holdLockPost) return holdLockPost();
            serverLocked = true;
            return {{ locked: true, encrypted: true, paired: false }};
          }}
          if (method === 'POST' && path === '/totp/backup/import') {{
            return {{ imported: 1, skipped: 0 }};
          }}
          if (method === 'POST' && path === '/totp/backup/export') {{
            exportPosts += 1;
            if (holdExportPost) return holdExportPost();
            return {{ filename: 't.ronc2fa.json', backup: {{ entry_count: 1, encrypted: true }} }};
          }}
          return {{}};
        }};
        const totpApi = (method, path, body, opts) => api(method, path, body, opts);
        const clearToast = () => {{}};
        {dl_fn}
        {totp_fn}

        const flush = async () => {{ for (let i = 0; i < 20; i++) await Promise.resolve(); }};
        openTotpVaultModal();
        await flush();
        // Fresh document gate: encrypted unpaired store must require explicit unlock before fetching entries
        if (entriesCalls !== 0 || !byId['tv-unlock-pw']) throw new Error('expected fresh-doc lock gate');
        byId['tv-unlock-pw'].value = 'legacy';
        await findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
        await flush();
        const tabs = findNodes(modalRoot, (n) => n.className.split(' ').includes('totp-tab'));
        const getExportBtn = () => findNodes(modalRoot, (n) => n.tag === 'button' && n.children.includes('totp_bk_export'))[0];
        const getImportBtn = () => findNodes(modalRoot, (n) => n.tag === 'button' && n.children.includes('totp_bk_import'))[0];
        const getMsgEl = () => findNodes(modalRoot, (n) => n.className === 'msg' || n.className.startsWith('msg '))[0];
        const getFileIn = () => findNodes(modalRoot, (n) => n.tag === 'input' && n.type === 'file')[0];

        tabs[2].onclick(); // Security tab
        byId['tv-bk-pw'].value = 'TotpBackup!1';
        saveMode = 'cancel';
        await getExportBtn().onclick();
        const afterCancel = {{ pw: byId['tv-bk-pw'].value, cls: getMsgEl().className, txt: getMsgEl().textContent }};

        saveMode = 'error';
        await getExportBtn().onclick();
        const afterError = {{ pw: byId['tv-bk-pw'].value, cls: getMsgEl().className, txt: getMsgEl().textContent }};

        saveMode = 'empty_error';
        await getExportBtn().onclick();
        const afterEmptyError = {{ pw: byId['tv-bk-pw'].value, cls: getMsgEl().className, nonEmpty: Boolean(getMsgEl().textContent) }};

        saveMode = 'malformed';
        await getExportBtn().onclick();
        const afterMalformed = {{ pw: byId['tv-bk-pw'].value, cls: getMsgEl().className, nonEmpty: Boolean(getMsgEl().textContent) }};

        // Tab switch mid-export: persistent pw kept, controls frozen & import blocked, then Cancel preserves pw!
        saveMode = 'hold_cancel';
        byId['tv-bk-pw'].value = 'KeepAcrossTabs!9';
        const persistentPwEl = byId['tv-bk-pw'];
        const oldBtn = getExportBtn();
        const pTab = oldBtn.onclick();
        await flush();
        oldBtn.isConnected = false;
        tabs[0].onclick();
        tabs[2].onclick();
        const newBtn = getExportBtn();
        const newImpBtn = getImportBtn();
        const newFileIn = getFileIn();
        newFileIn.click = () => {{ importFileClicks += 1; }};
        newImpBtn.onclick();
        const disabledAfterSwitch = (
          newBtn !== oldBtn &&
          newBtn.disabled === true &&
          newImpBtn.disabled === true &&
          newFileIn.disabled === true &&
          persistentPwEl.disabled === true &&
          importFileClicks === 0
        );
        resolveSave();
        await pTab;
        const afterTabCancel = {{
          reenabled: newBtn.disabled === false && newImpBtn.disabled === false && newFileIn.disabled === false && persistentPwEl.disabled === false,
          pw: persistentPwEl.value,
          sameInput: byId['tv-bk-pw'] === persistentPwEl,
          cls: getMsgEl().className,
        }};

        // Success while detached on Codes tab clears persistent pw
        saveMode = 'hold';
        persistentPwEl.value = 'ClearWhenDetached!9';
        const pDetOk = newBtn.onclick();
        await flush();
        tabs[0].onclick();
        resolveSave();
        await pDetOk;
        const clearedWhileDetached = persistentPwEl.value === '';

        // Close mid-POST prevents save_file and clears persistent pw even if detached
        tabs[2].onclick();
        const savesBeforeClose = saveCalls;
        let finishPost;
        holdExportPost = () => new Promise((res) => {{ finishPost = () => res({{ filename: 'late.ronc2fa.json', backup: {{ entry_count: 1 }} }}); }});
        persistentPwEl.value = 'TotpBackup!2';
        const pClose = getExportBtn().onclick();
        tabs[0].onclick();
        modalOpts.onDismiss();
        const clearedOnClose = persistentPwEl.value === '';
        finishPost();
        await pClose;
        holdExportPost = null;
        const skippedSaveOnClose = saveCalls === savesBeforeClose;

        // Finding #3: encrypted unpaired 2FA Lock button racing completed Export POST
        pendingModals.clear();
        openTotpVaultModal();
        await flush();
        const tabs2 = findNodes(modalRoot, (n) => n.className.split(' ').includes('totp-tab'));
        tabs2[2].onclick();
        const exp2 = getExportBtn();
        const lockPwEl = byId['tv-bk-pw'];
        const lockBtn = findNodes(modalRoot, (n) => n.tag === 'button' && n.children.includes('totp_lock'))[0];
        if (!lockBtn) throw new Error('missing lock button');
        const savesBeforeLock = saveCalls;
        let finishLockPost;
        let finishServerLock;
        holdExportPost = () => new Promise((res) => {{ finishLockPost = () => res({{ filename: 'locked.ronc2fa.json', backup: {{ entry_count: 1 }} }}); }});
        holdLockPost = () => new Promise((_res, rej) => {{ finishServerLock = () => rej(new Error('lock 500')); }});
        lockPwEl.value = 'TotpBackup!3';
        const pLock = exp2.onclick();
        lockBtn.onclick();
        const clearedImmediatelyOnLock = lockPwEl.value === '';
        finishLockPost();
        await pLock;
        const skippedSaveOnLock = saveCalls === savesBeforeLock;
        // §6 #1 Case A: dismiss (Esc) & reopen while Lock failed (500) -> no entries fetch, unlock blocked, Retry Lock shown
        modalOpts.onDismiss();
        finishServerLock();
        await flush();
        const statusBeforeReopenFail = statusCalls;
        const entriesBeforeReopenFail = entriesCalls;
        openTotpVaultModal();
        await flush();
        const lockFailMsgShown = getMsgEl().className === 'msg err' && getMsgEl().textContent === 'lock 500' && lockPwEl.value === '';
        const reopenFailBlocked = (
          statusCalls === statusBeforeReopenFail &&
          entriesCalls === entriesBeforeReopenFail &&
          byId['tv-unlock-pw'].disabled === true &&
          byId['tv-unlock-btn'].disabled === true &&
          Boolean(byId['tv-lock-retry-btn'])
        );
        // Attempt submit while failed -> blocked
        const unlockBeforeBlocked = unlockPosts;
        const failForm = findNodes(modalRoot, (n) => n.tag === 'form')[0];
        await failForm.onsubmit({{ preventDefault() {{}} }});
        const submitBlockedWhileFailed = unlockPosts === unlockBeforeBlocked;
        // Retry Lock -> pending blocks reopen too, then 200 enables Unlock (still locked!)
        let finishRetryLock;
        holdLockPost = () => new Promise((res) => {{ finishRetryLock = () => {{ serverLocked = true; res({{ locked: true }}); }}; }});
        byId['tv-lock-retry-btn'].onclick();
        modalOpts.onDismiss();
        const statusBeforeReopenPending = statusCalls;
        const entriesBeforeReopenPending = entriesCalls;
        openTotpVaultModal();
        await flush();
        const reopenPendingBlocked = (
          statusCalls === statusBeforeReopenPending &&
          entriesCalls === entriesBeforeReopenPending &&
          byId['tv-unlock-pw'].disabled === true &&
          byId['tv-unlock-btn'].disabled === true
        );
        finishRetryLock();
        await flush();
        const unlockEnabledAfterLockOk = (
          byId['tv-unlock-pw'].disabled === false &&
          byId['tv-unlock-btn'].disabled === false &&
          findNodes(modalRoot, (n) => n.id === 'tv-lock-retry-btn').length === 0
        );
        // Explicit Unlock succeeds & loads entries
        byId['tv-unlock-pw'].value = 'legacy';
        const okForm = findNodes(modalRoot, (n) => n.tag === 'form')[0];
        await okForm.onsubmit({{ preventDefault() {{}} }});
        await flush();
        const unlockedExplicitly = unlockPosts === unlockBeforeBlocked + 1 && entriesCalls > entriesBeforeReopenPending;
        holdExportPost = null;
        holdLockPost = null;

        // §6 #3: Successful 2FA backup import clears persistent bkPwIn (attached AND detached)
        const tabs3 = findNodes(modalRoot, (n) => n.className.split(' ').includes('totp-tab'));
        tabs3[2].onclick();
        const impPwEl = byId['tv-bk-pw'];
        impPwEl.value = 'SenderBackup!1';
        const exportsBeforeImp = exportPosts;
        const impFile = getFileIn();
        await impFile.onchange({{ target: {{ files: [{{ text: async () => '{{}}' }}], value: 'x' }} }});
        await flush();
        tabs3[2].onclick();
        const attachedImpCleared = byId['tv-bk-pw'].value === '';
        await getExportBtn().onclick();
        const exportBlockedAfterAttachedImp = exportPosts === exportsBeforeImp;

        // Detached import (file read completes after switching to Codes)
        impPwEl.value = 'SenderBackup!2';
        let finishRead;
        const pDetImp = impFile.onchange({{ target: {{ files: [{{ text: () => new Promise((res) => {{ finishRead = () => res('{{}}'); }}) }}], value: 'x' }} }});
        tabs3[0].onclick();
        finishRead();
        await pDetImp;
        await flush();
        tabs3[2].onclick();
        const detachedImpCleared = byId['tv-bk-pw'].value === '';
        await getExportBtn().onclick();
        const exportBlockedAfterDetachedImp = exportPosts === exportsBeforeImp;

        console.log(JSON.stringify({{
          afterCancel, afterError, afterEmptyError, afterMalformed,
          disabledAfterSwitch, afterTabCancel, clearedWhileDetached,
          clearedOnClose, skippedSaveOnClose,
          clearedImmediatelyOnLock, skippedSaveOnLock, lockFailMsgShown,
          reopenFailBlocked, submitBlockedWhileFailed, reopenPendingBlocked,
          unlockEnabledAfterLockOk, unlockedExplicitly,
          attachedImpCleared, exportBlockedAfterAttachedImp,
          detachedImpCleared, exportBlockedAfterDetachedImp,
        }}));
        """
    )
    assert result == {
        "afterCancel": {"pw": "TotpBackup!1", "cls": "msg info", "txt": "vlt_bk_cancelled"},
        "afterError": {"pw": "TotpBackup!1", "cls": "msg err", "txt": "io err"},
        "afterEmptyError": {"pw": "TotpBackup!1", "cls": "msg err", "nonEmpty": True},
        "afterMalformed": {"pw": "TotpBackup!1", "cls": "msg err", "nonEmpty": True},
        "disabledAfterSwitch": True,
        "afterTabCancel": {
            "reenabled": True,
            "pw": "KeepAcrossTabs!9",
            "sameInput": True,
            "cls": "msg info",
        },
        "clearedWhileDetached": True,
        "clearedOnClose": True,
        "skippedSaveOnClose": True,
        "clearedImmediatelyOnLock": True,
        "skippedSaveOnLock": True,
        "lockFailMsgShown": True,
        "reopenFailBlocked": True,
        "submitBlockedWhileFailed": True,
        "reopenPendingBlocked": True,
        "unlockEnabledAfterLockOk": True,
        "unlockedExplicitly": True,
        "attachedImpCleared": True,
        "exportBlockedAfterAttachedImp": True,
        "detachedImpCleared": True,
        "exportBlockedAfterDetachedImp": True,
    }


def test_totp_standalone_unlock_lock_serialization_and_reload_persistence():
    start = PANEL.index('const TOTP_LOCK_MARKER_KEY = "foxprofile.totpLockUnresolved";')
    end = PANEL.index("// --- Unified Secrets Vault V1 (Phase 3")
    totp_fn = PANEL[start:end]

    def _run_doc(storage_seed, server_opts):
        return run_js(
            f"""
            const memStorage = new Map(Object.entries({json.dumps(storage_seed)}));
            const sessionStorage = {{
              getItem: (k) => memStorage.has(k) ? memStorage.get(k) : null,
              setItem: (k, v) => memStorage.set(k, String(v)),
              removeItem: (k) => memStorage.delete(k),
            }};
            const byId = {{}};
            const pendingModals = new Set();
            const mkEl = (tag, props = {{}}, ...kids) => {{
              const el = {{
                tag, value: props.value ?? '', checked: Boolean(props.checked),
                disabled: Boolean(props.disabled), className: props.class || '',
                style: {{ display: 'none' }}, dataset: {{}}, type: props.type || '',
                id: props.id || '', textContent: '', children: [], isConnected: true,
                classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains: () => false }},
                addEventListener() {{}}, setAttribute() {{}},
                replaceChildren(...c) {{
                  this.children = c;
                  const reg = (n) => {{
                    if (!n || typeof n !== 'object') return;
                    if (n.id) byId[n.id] = n;
                    if (Array.isArray(n.children)) n.children.forEach(reg);
                  }};
                  c.forEach(reg);
                }},
                append(...c) {{ this.children.push(...c); }},
                querySelector: () => null, querySelectorAll: () => [], focus() {{}},
              }};
              for (const [k, v] of Object.entries(props)) if (k.startsWith('on')) el[k] = v;
              if (kids.length === 1 && typeof kids[0] === 'string') el.textContent = kids[0];
              else el.children = kids.filter(Boolean);
              if (el.id) byId[el.id] = el;
              return el;
            }};
            const h = mkEl;
            const field = (label, input) => mkEl('div', {{}}, label, input);
            const icon = () => mkEl('span', {{}});
            const t = (k) => k;
            const toast = () => {{}};
            const clearToast = () => {{}};
            const $ = () => null;
            const refresh = () => {{}};
            const setTimeout = () => 1;
            const clearTimeout = () => {{}};
            const setInterval = () => 1;
            const clearInterval = () => {{}};
            let modalOpts = null;
            let modalRoot = null;
            const modal = (builder, opts = {{}}) => {{ modalOpts = opts; modalRoot = builder(() => opts.onDismiss?.()); }};
            const findNodes = (root, pred, out = []) => {{
              if (!root || typeof root !== 'object') return out;
              if (pred(root)) out.push(root);
              for (const k of (root.children || [])) findNodes(k, pred, out);
              return out;
            }};
            const opts = {json.dumps(server_opts)};
            let vaultSessionToken = null;
            let totpSessionToken = null;
            let serverLocked = Boolean(opts.locked);
            let entriesCalls = 0;
            let unlockCalls = 0;
            let lockCalls = 0;
            let holdUnlock = null;
            let holdLock = null;
            const order = [];
            const totpApi = async (method, path) => {{
              if (path === '/totp/status') return {{ encrypted: Boolean(opts.encrypted), paired: false, locked: serverLocked, entry_count: 1, groups: [], unsynced_profiles: 0 }};
              if (path.startsWith('/totp/entries')) {{ entriesCalls += 1; return {{ entries: [], encrypted: Boolean(opts.encrypted) }}; }}
              if (method === 'POST' && path === '/totp/unlock') {{
                unlockCalls += 1;
                if (holdUnlock) await holdUnlock();
                serverLocked = false;
                order.push('unlock_200');
                return {{ locked: false }};
              }}
              if (method === 'POST' && path === '/totp/lock?standalone_only=true') {{
                lockCalls += 1;
                if (holdLock) await holdLock();
                serverLocked = true;
                order.push('lock_200');
                return {{ locked: true }};
              }}
              return {{}};
            }};
            {totp_fn}
            const flush = async () => {{ for (let i = 0; i < 25; i++) await Promise.resolve(); }};
            const runScenario = async () => {{
              if (opts.scenario === 'orders_ab') {{
                openTotpVaultModal();
                await flush();
                // Order A: double submit sends only 1 unlock
                let relU1;
                holdUnlock = () => new Promise((r) => {{ relU1 = r; }});
                byId['tv-unlock-pw'].value = 'pw';
                const f = findNodes(modalRoot, (n) => n.tag === 'form')[0];
                const pU1 = f.onsubmit({{ preventDefault() {{}} }});
                const pU2 = f.onsubmit({{ preventDefault() {{}} }});
                const orderA = {{ unlockCalls, pwDisabled: byId['tv-unlock-pw'].disabled, btnDisabled: byId['tv-unlock-btn'].disabled }};
                relU1();
                await Promise.all([pU1, pU2]);
                await flush();
                const lockBtn = findNodes(modalRoot, (n) => n.tag === 'button' && n.children.includes('totp_lock'))[0];
                lockBtn.onclick();
                await flush();
                const orderALocked = serverLocked === true;

                // Order B: Esc while outgoing Unlock #1 held -> reopen blocked -> Unlock #1 lands -> confirming Lock wins last!
                order.length = 0;
                const uBeforeB = unlockCalls;
                let relB;
                holdUnlock = () => new Promise((r) => {{ relB = r; }});
                byId['tv-unlock-pw'].value = 'pw';
                const fB = findNodes(modalRoot, (n) => n.tag === 'form')[0];
                const pB = fB.onsubmit({{ preventDefault() {{}} }});
                modalOpts.onDismiss();
                const eBeforeReopen = entriesCalls;
                openTotpVaultModal();
                await flush();
                const reopenBlocked = entriesCalls === eBeforeReopen && byId['tv-unlock-pw'].disabled === true && unlockCalls === uBeforeB + 1;
                relB();
                await pB;
                await flush();
                const orderB = {{ reopenBlocked, serverLocked, unlockCallsDiff: unlockCalls - uBeforeB, lastOp: order[order.length - 1], marker: sessionStorage.getItem('foxprofile.totpLockUnresolved') }};
                console.log(JSON.stringify({{ orderA, orderALocked, orderB }}));
              }} else if (opts.scenario === 'reload_marker') {{
                openTotpVaultModal();
                await flush();
                const beforeRetry = {{
                  status: totpLockStatus,
                  entriesCalls,
                  pwDisabled: byId['tv-unlock-pw'].disabled,
                  hasRetry: findNodes(modalRoot, (n) => n.id === 'tv-lock-retry-btn').length === 1,
                }};
                byId['tv-lock-retry-btn'].onclick();
                await flush();
                const afterRetry = {{
                  status: totpLockStatus,
                  marker: sessionStorage.getItem('foxprofile.totpLockUnresolved'),
                  pwDisabled: byId['tv-unlock-pw'].disabled,
                  serverLocked,
                }};
                console.log(JSON.stringify({{ beforeRetry, afterRetry }}));
              }} else if (opts.scenario === 'fresh_doc_encrypted') {{
                openTotpVaultModal();
                await flush();
                console.log(JSON.stringify({{ entriesCalls, hasPw: Boolean(byId['tv-unlock-pw']), pwDisabled: byId['tv-unlock-pw']?.disabled }}));
              }} else if (opts.scenario === 'fresh_doc_plaintext') {{
                openTotpVaultModal();
                await flush();
                console.log(JSON.stringify({{ entriesCalls, hasPw: findNodes(modalRoot, (n) => n.id === 'tv-unlock-pw').length > 0 }}));
              }} else if (opts.scenario === 'paired_supersedes') {{
                openTotpVaultModal();
                await flush();
                let relU;
                holdUnlock = () => new Promise((r) => {{ relU = r; }});
                byId['tv-unlock-pw'].value = 'pw';
                const fP = findNodes(modalRoot, (n) => n.tag === 'form')[0];
                const pU = fP.onsubmit({{ preventDefault() {{}} }});
                modalOpts.onDismiss();
                const locksAfterFirst = lockCalls;
                // Simulate /vault/setup or /vault/unlock superseding the pending standalone lock
                vaultSessionToken = 'new-paired-session';
                ++totpLockReqSeq;
                ++totpLockGen;
                totpStandaloneDocAuthed = false;
                totpLockStatus = 'idle';
                totpLockError = '';
                _setTotpLockMarker(null);
                relU();
                await pU;
                await flush();
                console.log(JSON.stringify({{
                  confirmingLockSkipped: lockCalls === locksAfterFirst,
                  status: totpLockStatus,
                  marker: sessionStorage.getItem('foxprofile.totpLockUnresolved'),
                }}));
              }}
            }};
            await runScenario();
            """
        )

    assert _run_doc({}, {"scenario": "orders_ab", "encrypted": True, "locked": True}) == {
        "orderA": {"unlockCalls": 1, "pwDisabled": True, "btnDisabled": True},
        "orderALocked": True,
        "orderB": {
            "reopenBlocked": True,
            "serverLocked": True,
            "unlockCallsDiff": 1,
            "lastOp": "lock_200",
            "marker": None,
        },
    }
    for marker in ("failed", "pending"):
        assert _run_doc(
            {"foxprofile.totpLockUnresolved": marker},
            {"scenario": "reload_marker", "encrypted": True, "locked": False},
        ) == {
            "beforeRetry": {
                "status": "failed",
                "entriesCalls": 0,
                "pwDisabled": True,
                "hasRetry": True,
            },
            "afterRetry": {
                "status": "idle",
                "marker": None,
                "pwDisabled": False,
                "serverLocked": True,
            },
        }
    assert _run_doc(
        {}, {"scenario": "fresh_doc_encrypted", "encrypted": True, "locked": False}
    ) == {
        "entriesCalls": 0,
        "hasPw": True,
        "pwDisabled": False,
    }
    assert _run_doc(
        {}, {"scenario": "fresh_doc_plaintext", "encrypted": False, "locked": False}
    ) == {"entriesCalls": 1, "hasPw": False}
    assert _run_doc({}, {"scenario": "paired_supersedes", "encrypted": True, "locked": True}) == {
        "confirmingLockSkipped": True,
        "status": "idle",
        "marker": None,
    }


def test_totp_password_lock_and_paired_setup_serialization():
    start = PANEL.index('const TOTP_LOCK_MARKER_KEY = "foxprofile.totpLockUnresolved";')
    end = PANEL.index('$("vault-btn").onclick = openVaultOverlay;')
    combined_js = PANEL[start:end]

    def _run(opts):
        return run_js(
            f"""
            const memStorage = new Map();
            const sessionStorage = {{
              getItem: (k) => memStorage.has(k) ? memStorage.get(k) : null,
              setItem: (k, v) => memStorage.set(k, String(v)),
              removeItem: (k) => memStorage.delete(k),
            }};
            const byId = {{}};
            const pendingModals = new Set();
            const mkEl = (tag, props = {{}}, ...kids) => {{
              const el = {{
                tag, value: props.value ?? '', checked: Boolean(props.checked),
                disabled: Boolean(props.disabled), className: props.class || '',
                style: {{ display: 'none' }}, dataset: {{}}, type: props.type || '',
                id: props.id || '', textContent: '', children: [], isConnected: true,
                classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains: () => false }},
                addEventListener() {{}}, setAttribute() {{}},
                replaceChildren(...c) {{
                  this.children = c.filter(Boolean);
                  const reg = (n) => {{
                    if (!n || typeof n !== 'object') return;
                    if (n.id) byId[n.id] = n;
                    if (Array.isArray(n.children)) n.children.forEach(reg);
                  }};
                  this.children.forEach(reg);
                }},
                append(...c) {{ this.children.push(...c); }},
                querySelector: () => null, querySelectorAll: () => [], focus() {{}},
              }};
              for (const [k, v] of Object.entries(props)) if (k.startsWith('on')) el[k] = v;
              if (kids.length === 1 && typeof kids[0] === 'string') el.textContent = kids[0];
              else el.children = kids.filter(Boolean);
              if (el.id) byId[el.id] = el;
              return el;
            }};
            const h = mkEl;
            const field = (label, input) => mkEl('div', {{}}, label, input);
            const icon = () => mkEl('span', {{}});
            const t = (k) => k;
            const toast = () => {{}};
            const clearToast = () => {{}};
            const overlay = mkEl('div', {{ id: 'vault-overlay' }});
            const $ = (id) => id === 'vault-overlay' ? overlay : (byId[id] || null);
            const refresh = () => {{}};
            const setTimeout = () => 1;
            const clearTimeout = () => {{}};
            const setInterval = () => 1;
            const clearInterval = () => {{}};
            let modalOpts = null;
            let modalRoot = null;
            const modal = (builder, opts = {{}}) => {{ modalOpts = opts; modalRoot = builder(() => opts.onDismiss?.()); }};
            const findNodes = (root, pred, out = []) => {{
              if (!root || typeof root !== 'object') return out;
              if (pred(root)) out.push(root);
              for (const k of (root.children || [])) findNodes(k, pred, out);
              return out;
            }};
            const window = {{ addEventListener() {{}} }};
            const opts = {json.dumps(opts)};
            let serverLocked = Boolean(opts.locked);
            let serverEncrypted = true;
            let lockCalls = 0;
            let setupCalls = 0;
            let pwCalls = 0;
            let holdPw = null;
            let holdUnlock = null;
            let holdLockFns = [];
            let failNextLock = Boolean(opts.failFirstLock);
            let loadCalls = 0;
            const order = [];
            const api = async (method, path, body) => {{
              if (path === '/totp/status') return {{ encrypted: serverEncrypted, paired: false, locked: serverLocked, entry_count: 1, groups: [], unsynced_profiles: 0 }};
              if (path.startsWith('/totp/entries')) {{ loadCalls += 1; return {{ entries: [], encrypted: serverEncrypted }}; }}
              if (method === 'POST' && path === '/totp/unlock') {{
                if (holdUnlock) await holdUnlock();
                serverLocked = false;
                order.push('unlock_200');
                return {{ locked: false }};
              }}
              if (method === 'POST' && path === '/totp/password') {{
                pwCalls += 1;
                if (holdPw) await holdPw();
                if (body?.remove) serverEncrypted = false;
                order.push('pw_200');
                return {{ encrypted: serverEncrypted, locked: false, paired: false }};
              }}
              if (method === 'POST' && path === '/totp/lock?standalone_only=true') {{
                lockCalls += 1;
                const idx = lockCalls;
                const hook = holdLockFns.shift();
                if (hook) await hook(idx);
                if (failNextLock) {{
                  failNextLock = false;
                  order.push(`lock_${{idx}}_500`);
                  const err = new Error('lock_500');
                  err.status = 500;
                  throw err;
                }}
                serverLocked = true;
                order.push(`lock_${{idx}}_200`);
                return {{ locked: true }};
              }}
              if (method === 'POST' && path === '/vault/setup') {{
                setupCalls += 1;
                order.push('setup_200');
                return {{ session_token: 'v-tok', paired: true, needs_setup: false, locked: false }};
              }}
              if (path === '/vault/items') return {{ items: [] }};
              if (path === '/vault/folders') return {{ folders: [] }};
              return {{}};
            }};
            {combined_js}
            const flush = async () => {{ for (let i = 0; i < 30; i++) await Promise.resolve(); }};
            // Stub workspace renderer to avoid requiring unrelated DOM helpers.
            loadVaultData = async () => {{ order.push('workspace_loaded'); }};

            if (opts.scenario === 'pw_save_lock' || opts.scenario === 'pw_remove_lock') {{
              openTotpVaultModal();
              await flush();
              byId['tv-unlock-pw'].value = 'orig123';
              findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              const secTab = findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0];
              secTab.onclick();
              await flush();
              let relPw;
              holdPw = () => new Promise((r) => {{ relPw = r; }});
              const pwInputs = findNodes(modalRoot, (n) => n.tag === 'input' && n.type === 'password');
              pwInputs[0].value = 'orig123';
              if (opts.scenario === 'pw_save_lock') {{
                pwInputs[1].value = 'newpass9';
                pwInputs[2].value = 'newpass9';
              }}
              const btnId = opts.scenario === 'pw_save_lock' ? 'tv-pw-save-btn' : 'tv-pw-remove-btn';
              const pAction = byId[btnId].onclick();
              const disabledDuringPw = byId[btnId].disabled === true;
              const loadsBeforeLock = loadCalls;
              const lockBtn = findNodes(modalRoot, (n) => n.tag === 'button' && n.children.includes('totp_lock'))[0];
              lockBtn.onclick();
              await flush();
              const locksBeforePwDone = lockCalls;
              relPw();
              await pAction;
              await flush();
              console.log(JSON.stringify({{
                pwCalls,
                disabledDuringPw,
                locksBeforePwDone,
                lockCalls,
                serverLocked,
                docAuthed: totpStandaloneDocAuthed,
                noExtraLoad: loadCalls === loadsBeforeLock,
                hasUnlockPrompt: Boolean(byId['tv-unlock-pw']),
                lastOp: order[order.length - 1],
              }}));
            }} else if (opts.scenario === 'setup_waits_first_lock') {{
              openTotpVaultModal();
              await flush();
              byId['tv-unlock-pw'].value = 'orig123';
              findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              let relL1;
              holdLockFns.push(() => new Promise((r) => {{ relL1 = r; }}));
              findNodes(modalRoot, (n) => n.tag === 'button' && n.children.includes('totp_lock'))[0].onclick();
              modalOpts.onDismiss();
              vaultOverlayOpen = true;
              vaultStatusState = {{ needs_setup: true, setup_state: 'state_b' }};
              renderVaultGate();
              byId['vlt-setup-cur-totp'].value = 'orig123';
              byId['vlt-setup-pw'].value = 'MasterPass!9';
              byId['vlt-setup-conf'].value = 'MasterPass!9';
              const pSetup = byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              const setupBeforeLockDone = setupCalls;
              relL1();
              await pSetup;
              await flush();
              console.log(JSON.stringify({{ setupBeforeLockDone, setupCalls, order, sessionSet: Boolean(vaultSessionToken) }}));
            }} else if (opts.scenario === 'setup_waits_both_locks') {{
              openTotpVaultModal();
              await flush();
              let relU, relL1, relL2;
              holdUnlock = () => new Promise((r) => {{ relU = r; }});
              holdLockFns.push(() => new Promise((r) => {{ relL1 = r; }}));
              holdLockFns.push(() => new Promise((r) => {{ relL2 = r; }}));
              byId['tv-unlock-pw'].value = 'orig123';
              const pU = findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              modalOpts.onDismiss();
              vaultOverlayOpen = true;
              vaultStatusState = {{ needs_setup: true, setup_state: 'state_b' }};
              renderVaultGate();
              byId['vlt-setup-cur-totp'].value = 'orig123';
              byId['vlt-setup-pw'].value = 'MasterPass!9';
              byId['vlt-setup-conf'].value = 'MasterPass!9';
              const pSetup = byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              const setupAtStart = setupCalls;
              relL1();
              relU();
              await pU;
              await flush();
              const setupAfterFirstAndUnlock = setupCalls;
              relL2();
              await pSetup;
              await flush();
              console.log(JSON.stringify({{ setupAtStart, setupAfterFirstAndUnlock, setupCalls, lockCalls, sessionSet: Boolean(vaultSessionToken), lastTwo: order.slice(-2) }}));
            }} else if (opts.scenario === 'setup_retry_after_lock_500') {{
              openTotpVaultModal();
              await flush();
              byId['tv-unlock-pw'].value = 'orig123';
              findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              findNodes(modalRoot, (n) => n.tag === 'button' && n.children.includes('totp_lock'))[0].onclick();
              await flush();
              modalOpts.onDismiss();
              vaultOverlayOpen = true;
              vaultStatusState = {{ needs_setup: true, setup_state: 'state_b' }};
              renderVaultGate();
              byId['vlt-setup-cur-totp'].value = 'orig123';
              byId['vlt-setup-pw'].value = 'MasterPass!9';
              byId['vlt-setup-conf'].value = 'MasterPass!9';
              // First submit retries Lock -> still fails -> setupCalls stays 0, button re-enabled
              failNextLock = true;
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              const afterFail = {{ setupCalls, status: totpLockStatus, btnDisabled: byId['vlt-setup-submit'].disabled }};
              // Second submit retries Lock -> succeeds -> runs /vault/setup
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              console.log(JSON.stringify({{ afterFail, setupCalls, lockCalls, status: totpLockStatus, sessionSet: Boolean(vaultSessionToken) }}));
            }}
            """
        )

    assert _run({"scenario": "pw_save_lock", "locked": True}) == {
        "pwCalls": 1,
        "disabledDuringPw": True,
        "locksBeforePwDone": 1,
        "lockCalls": 2,
        "serverLocked": True,
        "docAuthed": False,
        "noExtraLoad": True,
        "hasUnlockPrompt": True,
        "lastOp": "lock_2_200",
    }
    assert _run({"scenario": "pw_remove_lock", "locked": True}) == {
        "pwCalls": 1,
        "disabledDuringPw": True,
        "locksBeforePwDone": 1,
        "lockCalls": 2,
        "serverLocked": True,
        "docAuthed": False,
        "noExtraLoad": True,
        "hasUnlockPrompt": True,
        "lastOp": "lock_2_200",
    }
    assert _run({"scenario": "setup_waits_first_lock", "locked": True}) == {
        "setupBeforeLockDone": 0,
        "setupCalls": 1,
        "order": ["unlock_200", "lock_1_200", "setup_200", "workspace_loaded"],
        "sessionSet": True,
    }
    assert _run({"scenario": "setup_waits_both_locks", "locked": True}) == {
        "setupAtStart": 0,
        "setupAfterFirstAndUnlock": 0,
        "setupCalls": 1,
        "lockCalls": 2,
        "sessionSet": True,
        "lastTwo": ["setup_200", "workspace_loaded"],
    }
    assert _run(
        {"scenario": "setup_retry_after_lock_500", "locked": True, "failFirstLock": True}
    ) == {
        "afterFail": {"setupCalls": 0, "status": "failed", "btnDisabled": False},
        "setupCalls": 1,
        "lockCalls": 3,
        "status": "idle",
        "sessionSet": True,
    }


def test_r7_form_freeze_and_remove_before_lock_recovery():
    start = PANEL.index('const TOTP_LOCK_MARKER_KEY = "foxprofile.totpLockUnresolved";')
    end = PANEL.index('$("vault-btn").onclick = openVaultOverlay;')
    combined_js = PANEL[start:end]

    def _run(opts):
        return run_js(
            f"""
            const memStorage = new Map();
            const sessionStorage = {{
              getItem: (k) => memStorage.has(k) ? memStorage.get(k) : null,
              setItem: (k, v) => memStorage.set(k, String(v)),
              removeItem: (k) => memStorage.delete(k),
            }};
            const byId = {{}};
            const pendingModals = new Set();
            const mkEl = (tag, props = {{}}, ...kids) => {{
              const el = {{
                tag, value: props.value ?? '', checked: Boolean(props.checked),
                disabled: Boolean(props.disabled), className: props.class || '',
                style: {{ display: 'none' }}, dataset: {{}}, type: props.type || '',
                id: props.id || '', textContent: '', children: [], isConnected: true,
                classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains: () => false }},
                addEventListener() {{}}, setAttribute() {{}},
                replaceChildren(...c) {{
                  this.children = c.filter(Boolean);
                  const reg = (n) => {{
                    if (!n || typeof n !== 'object') return;
                    if (n.id) byId[n.id] = n;
                    if (Array.isArray(n.children)) n.children.forEach(reg);
                  }};
                  this.children.forEach(reg);
                }},
                append(...c) {{ this.children.push(...c); }},
                querySelector: () => null, querySelectorAll: () => [], focus() {{}},
              }};
              for (const [k, v] of Object.entries(props)) if (k.startsWith('on')) el[k] = v;
              if (kids.length === 1 && typeof kids[0] === 'string') el.textContent = kids[0];
              else el.children = kids.filter(Boolean);
              if (el.id) byId[el.id] = el;
              return el;
            }};
            const h = mkEl;
            const field = (label, input) => mkEl('div', {{}}, label, input);
            const icon = () => mkEl('span', {{}});
            const t = (k) => k;
            const toast = () => {{}};
            const clearToast = () => {{}};
            const overlay = mkEl('div', {{ id: 'vault-overlay' }});
            const $ = (id) => id === 'vault-overlay' ? overlay : (byId[id] || null);
            const refresh = () => {{}};
            const setTimeout = () => 1;
            const clearTimeout = () => {{}};
            const setInterval = () => 1;
            const clearInterval = () => {{}};
            let modalOpts = null;
            let modalRoot = null;
            const modal = (builder, opts = {{}}) => {{ modalOpts = opts; modalRoot = builder(() => opts.onDismiss?.()); }};
            const findNodes = (root, pred, out = []) => {{
              if (!root || typeof root !== 'object') return out;
              if (pred(root)) out.push(root);
              for (const k of (root.children || [])) findNodes(k, pred, out);
              return out;
            }};
            const window = {{ addEventListener() {{}} }};
            const opts = {json.dumps(opts)};
            let entriesCalls = 0;
            let serverStatus = opts.serverStatus || {{ encrypted: true, paired: false, corrupted: false, locked: true, entry_count: 1, groups: [], unsynced_profiles: 0 }};
            let holdLock = null;
            let holdPw = null;
            let failPw = Boolean(opts.failPw);
            let failSetup = Boolean(opts.failSetup);
            const api = async (method, path) => {{
              if (path === '/totp/status') return {{ ...serverStatus }};
              if (path.startsWith('/totp/entries')) {{ entriesCalls += 1; return {{ entries: [], encrypted: serverStatus.encrypted }}; }}
              if (method === 'POST' && path === '/totp/unlock') {{
                serverStatus.locked = false;
                return {{ locked: false }};
              }}
              if (method === 'POST' && path === '/totp/lock?standalone_only=true') {{
                if (holdLock) await holdLock();
                if (opts.lock400) {{
                  const e = new Error('Set a master password before locking the vault');
                  e.status = 400;
                  throw e;
                }}
                serverStatus.locked = true;
                return {{ locked: true }};
              }}
              if (method === 'POST' && path === '/totp/password') {{
                if (holdPw) await holdPw();
                if (failPw) {{
                  const e = new Error('bad pw');
                  e.status = 403;
                  throw e;
                }}
                return {{ encrypted: true, locked: false, paired: false }};
              }}
              if (method === 'POST' && path === '/vault/setup') {{
                if (failSetup) {{
                  const e = new Error('bad totp pw');
                  e.status = 403;
                  throw e;
                }}
                return {{ session_token: 'v-tok', paired: true, needs_setup: false, locked: false }};
              }}
              return {{}};
            }};
            {combined_js}
            const flush = async () => {{ for (let i = 0; i < 30; i++) await Promise.resolve(); }};
            loadVaultData = async () => {{}};

            if (opts.scenario === 'setup_freeze') {{
              openTotpVaultModal();
              await flush();
              byId['tv-unlock-pw'].value = 'orig123';
              findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              let relL;
              holdLock = () => new Promise((r) => {{ relL = r; }});
              findNodes(modalRoot, (n) => n.tag === 'button' && n.children.includes('totp_lock'))[0].onclick();
              modalOpts.onDismiss();
              vaultOverlayOpen = true;
              vaultStatusState = {{ needs_setup: true, setup_state: 'state_b' }};
              renderVaultGate();
              byId['vlt-setup-cur-totp'].value = 'orig123';
              byId['vlt-setup-pw'].value = 'MasterPass!A';
              byId['vlt-setup-conf'].value = 'MasterPass!A';
              const pS = byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              const frozen = {{
                cur: byId['vlt-setup-cur-totp'].disabled,
                reuse: byId['vlt-setup-reuse'].disabled,
                pw: byId['vlt-setup-pw'].disabled,
                conf: byId['vlt-setup-conf'].disabled,
                btn: byId['vlt-setup-submit'].disabled,
              }};
              relL();
              await pS;
              await flush();
              const restored = {{
                cur: byId['vlt-setup-cur-totp'].disabled,
                reuse: byId['vlt-setup-reuse'].disabled,
                pw: byId['vlt-setup-pw'].disabled,
                conf: byId['vlt-setup-conf'].disabled,
                btn: byId['vlt-setup-submit'].disabled,
                pwVal: byId['vlt-setup-pw'].value,
              }};
              console.log(JSON.stringify({{ frozen, restored }}));
            }} else if (opts.scenario === 'pw_freeze_redraw') {{
              openTotpVaultModal();
              await flush();
              byId['tv-unlock-pw'].value = 'orig123';
              findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              const secTab = findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0];
              secTab.onclick();
              await flush();
              let relPw;
              holdPw = () => new Promise((r) => {{ relPw = r; }});
              byId['tv-pw-cur'].value = 'orig123';
              byId['tv-pw-new'].value = 'NewPass!A';
              byId['tv-pw-conf'].value = 'NewPass!A';
              const pPw = byId['tv-pw-save-btn'].onclick();
              const lockBtn = findNodes(modalRoot, (n) => n.tag === 'button' && n.children.includes('totp_lock'))[0];
              const frozenNow = {{
                cur: byId['tv-pw-cur'].disabled,
                nw: byId['tv-pw-new'].disabled,
                cf: byId['tv-pw-conf'].disabled,
                save: byId['tv-pw-save-btn'].disabled,
                rm: byId['tv-pw-remove-btn'].disabled,
                lockEnabled: !lockBtn.disabled,
              }};
              // Switch tab Codes -> Security: controls remain disabled & draft preserved
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_codes')[0].onclick();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              const frozenAfterTab = {{
                cur: byId['tv-pw-cur'].disabled,
                nw: byId['tv-pw-new'].disabled,
                cf: byId['tv-pw-conf'].disabled,
                save: byId['tv-pw-save-btn'].disabled,
                rm: byId['tv-pw-remove-btn'].disabled,
              }};
              // Close and reopen while still in flight: new modal inputs also start disabled
              modalOpts.onDismiss();
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              const frozenOnReopen = {{
                cur: byId['tv-pw-cur'].disabled,
                save: byId['tv-pw-save-btn'].disabled,
              }};
              relPw();
              await pPw;
              await flush();
              const restored = {{
                cur: byId['tv-pw-cur'].disabled,
                nw: byId['tv-pw-new'].disabled,
                cf: byId['tv-pw-conf'].disabled,
                save: byId['tv-pw-save-btn'].disabled,
                rm: byId['tv-pw-remove-btn'].disabled,
              }};
              console.log(JSON.stringify({{ frozenNow, frozenAfterTab, frozenOnReopen, restored }}));
            }} else if (opts.scenario === 'lock_400_recovery') {{
              openTotpVaultModal();
              await flush();
              byId['tv-unlock-pw'].value = 'orig123';
              findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              const entriesBefore = entriesCalls;
              // Simulate Remove already completed on server before Lock returned 400
              serverStatus = opts.afterLockStatus;
              findNodes(modalRoot, (n) => n.tag === 'button' && n.children.includes('totp_lock'))[0].onclick();
              await flush();
              const beforeClick = {{
                status: totpLockStatus,
                marker: sessionStorage.getItem('foxprofile.totpLockUnresolved'),
                unlockDisabled: byId['tv-unlock-pw']?.disabled,
                hasRecoverBtn: findNodes(modalRoot, (n) => n.id === 'tv-lock-security-btn').length === 1,
                hasRetryBtn: findNodes(modalRoot, (n) => n.id === 'tv-lock-retry-btn').length === 1,
                extraEntries: entriesCalls - entriesBefore,
              }};
              let afterClick = null;
              const recBtn = findNodes(modalRoot, (n) => n.id === 'tv-lock-security-btn')[0];
              if (recBtn) {{
                await recBtn.onclick();
                await flush();
                afterClick = {{
                  status: totpLockStatus,
                  marker: sessionStorage.getItem('foxprofile.totpLockUnresolved'),
                  extraEntries: entriesCalls - entriesBefore,
                  hasNewPw: findNodes(modalRoot, (n) => n.id === 'tv-pw-new').length === 1,
                }};
              }}
              console.log(JSON.stringify({{ beforeClick, afterClick }}));
            }}
            """
        )

    assert _run({"scenario": "setup_freeze", "failSetup": True}) == {
        "frozen": {"cur": True, "reuse": True, "pw": True, "conf": True, "btn": True},
        "restored": {
            "cur": False,
            "reuse": False,
            "pw": False,
            "conf": False,
            "btn": False,
            "pwVal": "MasterPass!A",
        },
    }
    assert _run({"scenario": "pw_freeze_redraw", "failPw": True}) == {
        "frozenNow": {
            "cur": True,
            "nw": True,
            "cf": True,
            "save": True,
            "rm": True,
            "lockEnabled": True,
        },
        "frozenAfterTab": {"cur": True, "nw": True, "cf": True, "save": True, "rm": True},
        "frozenOnReopen": {"cur": True, "save": True},
        "restored": {"cur": False, "nw": False, "cf": False, "save": False, "rm": False},
    }
    # Intact unpaired plaintext -> explicit recovery to Security, zero entries read
    assert _run(
        {
            "scenario": "lock_400_recovery",
            "lock400": True,
            "afterLockStatus": {
                "encrypted": False,
                "corrupted": False,
                "paired": False,
                "locked": False,
                "entry_count": 2,
                "groups": [],
                "unsynced_profiles": 0,
            },
        }
    ) == {
        "beforeClick": {
            "status": "unencrypted",
            "marker": "failed",
            "unlockDisabled": True,
            "hasRecoverBtn": True,
            "hasRetryBtn": False,
            "extraEntries": 0,
        },
        "afterClick": {
            "status": "idle",
            "marker": None,
            "extraEntries": 0,
            "hasNewPw": True,
        },
    }
    # Corrupt or still-encrypted 400 -> stays blocked (no recovery button)
    for bad_status in (
        {"encrypted": False, "corrupted": True, "paired": False, "error": "bad json"},
        {"encrypted": True, "corrupted": False, "paired": False, "locked": True},
    ):
        assert _run(
            {
                "scenario": "lock_400_recovery",
                "lock400": True,
                "afterLockStatus": bad_status,
            }
        ) == {
            "beforeClick": {
                "status": "failed",
                "marker": "failed",
                "unlockDisabled": True,
                "hasRecoverBtn": False,
                "hasRetryBtn": True,
                "extraEntries": 0,
            },
            "afterClick": None,
        }


def test_r8_reopened_security_setup_sync_and_open_2fa_freeze():
    start = PANEL.index('const TOTP_LOCK_MARKER_KEY = "foxprofile.totpLockUnresolved";')
    end = PANEL.index('$("vault-btn").onclick = openVaultOverlay;')
    combined_js = PANEL[start:end]

    def _run(opts):
        return run_js(
            f"""
            const memStorage = new Map();
            const sessionStorage = {{
              getItem: (k) => memStorage.has(k) ? memStorage.get(k) : null,
              setItem: (k, v) => memStorage.set(k, String(v)),
              removeItem: (k) => memStorage.delete(k),
            }};
            const byId = {{}};
            const pendingModals = new Set();
            const mkEl = (tag, props = {{}}, ...kids) => {{
              const el = {{
                tag, value: props.value ?? '', checked: Boolean(props.checked),
                disabled: Boolean(props.disabled), className: props.class || '',
                style: {{ display: 'none' }}, dataset: {{}}, type: props.type || '',
                id: props.id || '', textContent: '', children: [], isConnected: true,
                classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains: () => false }},
                addEventListener() {{}}, setAttribute() {{}},
                replaceChildren(...c) {{
                  this.children = c.filter(Boolean);
                  const reg = (n) => {{
                    if (!n || typeof n !== 'object') return;
                    if (n.id) byId[n.id] = n;
                    if (Array.isArray(n.children)) n.children.forEach(reg);
                  }};
                  this.children.forEach(reg);
                }},
                append(...c) {{ this.children.push(...c); }},
                querySelector: () => null, querySelectorAll: () => [], focus() {{}},
              }};
              for (const [k, v] of Object.entries(props)) if (k.startsWith('on')) el[k] = v;
              if (kids.length === 1 && typeof kids[0] === 'string') el.textContent = kids[0];
              else el.children = kids.filter(Boolean);
              if (el.id) byId[el.id] = el;
              return el;
            }};
            const h = mkEl;
            const field = (label, input) => mkEl('div', {{}}, label, input);
            const icon = () => mkEl('span', {{}});
            const t = (k) => k;
            const toast = () => {{}};
            const clearToast = () => {{}};
            const overlay = mkEl('div', {{ id: 'vault-overlay' }});
            const $ = (id) => id === 'vault-overlay' ? overlay : (byId[id] || null);
            const refresh = () => {{}};
            const setTimeout = () => 1;
            const clearTimeout = () => {{}};
            const setInterval = () => 1;
            const clearInterval = () => {{}};
            let modalOpts = null;
            let modalRoot = null;
            const modal = (builder, opts = {{}}) => {{ modalOpts = opts; modalRoot = builder(() => opts.onDismiss?.()); }};
            const findNodes = (root, pred, out = []) => {{
              if (!root || typeof root !== 'object') return out;
              if (pred(root)) out.push(root);
              for (const k of (root.children || [])) findNodes(k, pred, out);
              return out;
            }};
            const hasText = (root, txt) => findNodes(root, (n) => n.textContent === txt || (Array.isArray(n.children) && n.children.includes(txt))).length > 0;
            const window = {{ addEventListener() {{}} }};
            const opts = {json.dumps(opts)};
            let entriesCalls = 0;
            let setupBodies = [];
            let pwBodies = [];
            let serverEncrypted = Boolean(opts.startEncrypted);
            let serverLocked = Boolean(opts.startEncrypted);
            let holdPw = null;
            let holdLock = null;
            const api = async (method, path, body) => {{
              if (path === '/totp/status') {{
                return {{ encrypted: serverEncrypted, paired: false, corrupted: false, locked: serverLocked, entry_count: 2, groups: [], unsynced_profiles: 0 }};
              }}
              if (path === '/vault/status') {{
                return {{
                  initialized: false,
                  needs_setup: true,
                  setup_state: serverEncrypted ? 'state_b' : 'state_a',
                  encrypted: false,
                  paired: false,
                  locked: true,
                  corrupted: false,
                }};
              }}
              if (path.startsWith('/totp/entries')) {{
                entriesCalls += 1;
                return {{ entries: [], encrypted: serverEncrypted }};
              }}
              if (method === 'POST' && path === '/totp/unlock') {{
                serverLocked = false;
                return {{ locked: false }};
              }}
              if (method === 'POST' && path === '/totp/lock?standalone_only=true') {{
                if (holdLock) await holdLock();
                serverLocked = true;
                return {{ locked: true }};
              }}
              if (method === 'POST' && path === '/totp/password') {{
                pwBodies.push(body || {{}});
                if (holdPw) await holdPw();
                serverEncrypted = !body?.remove;
                return {{ encrypted: serverEncrypted, locked: false, paired: false }};
              }}
              if (method === 'POST' && path === '/vault/setup') {{
                setupBodies.push(body || {{}});
                if (opts.failSetup) {{
                  const e = new Error('bad');
                  e.status = 403;
                  throw e;
                }}
                return {{ session_token: 'v-tok', paired: true, needs_setup: false, locked: false }};
              }}
              return {{}};
            }};
            {combined_js}
            const flush = async () => {{ for (let i = 0; i < 40; i++) await Promise.resolve(); }};
            loadVaultData = async () => {{}};

            if (opts.scenario === 'reopen_remove_sync') {{
              openTotpVaultModal();
              await flush();
              byId['tv-unlock-pw'].value = 'orig123';
              findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              let relPw;
              holdPw = () => new Promise((r) => {{ relPw = r; }});
              byId['tv-pw-cur'].value = 'orig123';
              const pPw = byId['tv-pw-remove-btn'].onclick();
              modalOpts.onDismiss();
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              byId['tv-bk-pw'].value = 'bk-draft-1';
              const entriesBefore = entriesCalls;
              relPw();
              await pPw;
              await flush();
              console.log(JSON.stringify({{
                noticeOff: hasText(modalRoot, 'totp_sec_off'),
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
                hasCurPw: findNodes(modalRoot, (n) => n.id === 'tv-pw-cur').length > 0,
                hasRemoveBtn: findNodes(modalRoot, (n) => n.id === 'tv-pw-remove-btn').length > 0,
                saveDisabled: byId['tv-pw-save-btn'].disabled,
                newDisabled: byId['tv-pw-new'].disabled,
                bkDraft: byId['tv-bk-pw'].value,
                extraEntries: entriesCalls - entriesBefore,
              }}));
            }} else if (opts.scenario === 'reopen_set_first_pw_sync') {{
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              let relPw;
              holdPw = () => new Promise((r) => {{ relPw = r; }});
              byId['tv-pw-new'].value = 'firstpw1';
              byId['tv-pw-conf'].value = 'firstpw1';
              const pPw = byId['tv-pw-save-btn'].onclick();
              modalOpts.onDismiss();
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              const entriesBefore = entriesCalls;
              relPw();
              await pPw;
              await flush();
              holdPw = null;
              byId['tv-pw-cur'].value = 'firstpw1';
              byId['tv-pw-new'].value = 'secondpw2';
              byId['tv-pw-conf'].value = 'secondpw2';
              await byId['tv-pw-save-btn'].onclick();
              await flush();
              console.log(JSON.stringify({{
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
                hasCurPw: findNodes(modalRoot, (n) => n.id === 'tv-pw-cur').length > 0,
                hasRemoveBtn: findNodes(modalRoot, (n) => n.id === 'tv-pw-remove-btn').length > 0,
                extraEntries: entriesCalls - entriesBefore,
                secondCurrentPw: pwBodies[1]?.current_password,
              }}));
            }} else if (opts.scenario === 'setup_sync_a_to_b') {{
              vaultOverlayOpen = true;
              vaultStatusState = {{ needs_setup: true, setup_state: 'state_a' }};
              renderVaultGate();
              byId['vlt-setup-pw'].value = 'MasterPass!B';
              byId['vlt-setup-conf'].value = 'MasterPass!B';
              byId['vlt-open-2fa-btn'].onclick();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              let relPw;
              holdPw = () => new Promise((r) => {{ relPw = r; }});
              byId['tv-pw-new'].value = 'totppwA';
              byId['tv-pw-conf'].value = 'totppwA';
              const pPw = byId['tv-pw-save-btn'].onclick();
              modalOpts.onDismiss();
              const midFlight = {{
                submitDisabled: byId['vlt-setup-submit'].disabled,
                open2faDisabled: byId['vlt-open-2fa-btn'].disabled,
              }};
              relPw();
              await pPw;
              await flush();
              const after = {{
                hasCurTotp: findNodes(overlay, (n) => n.id === 'vlt-setup-cur-totp').length === 1,
                hasReuse: findNodes(overlay, (n) => n.id === 'vlt-setup-reuse').length === 1,
                pwDraft: byId['vlt-setup-pw'].value,
                confDraft: byId['vlt-setup-conf'].value,
                submitDisabled: byId['vlt-setup-submit'].disabled,
              }};
              byId['vlt-setup-cur-totp'].value = 'totppwA';
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              console.log(JSON.stringify({{ midFlight, after, setupBody: setupBodies[0] }}));
            }} else if (opts.scenario === 'setup_sync_b_to_a') {{
              vaultOverlayOpen = true;
              vaultStatusState = {{ needs_setup: true, setup_state: 'state_b' }};
              renderVaultGate();
              byId['vlt-setup-pw'].value = 'MasterPass!B';
              byId['vlt-setup-conf'].value = 'MasterPass!B';
              byId['vlt-open-2fa-btn'].onclick();
              await flush();
              byId['tv-unlock-pw'].value = 'orig123';
              findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              let relPw;
              holdPw = () => new Promise((r) => {{ relPw = r; }});
              byId['tv-pw-cur'].value = 'orig123';
              const pPw = byId['tv-pw-remove-btn'].onclick();
              modalOpts.onDismiss();
              relPw();
              await pPw;
              await flush();
              const after = {{
                hasCurTotp: findNodes(overlay, (n) => n.id === 'vlt-setup-cur-totp').length === 1,
                hasReuse: findNodes(overlay, (n) => n.id === 'vlt-setup-reuse').length === 1,
                pwDraft: byId['vlt-setup-pw'].value,
                confDraft: byId['vlt-setup-conf'].value,
                submitDisabled: byId['vlt-setup-submit'].disabled,
              }};
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              console.log(JSON.stringify({{ after, setupBody: setupBodies[0] }}));
            }} else if (opts.scenario === 'open_2fa_disabled_during_setup') {{
              openTotpVaultModal();
              await flush();
              byId['tv-unlock-pw'].value = 'orig123';
              findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              let relL;
              holdLock = () => new Promise((r) => {{ relL = r; }});
              findNodes(modalRoot, (n) => n.tag === 'button' && n.children.includes('totp_lock'))[0].onclick();
              modalOpts.onDismiss();
              vaultOverlayOpen = true;
              vaultStatusState = {{ needs_setup: true, setup_state: 'state_b' }};
              renderVaultGate();
              byId['vlt-setup-cur-totp'].value = 'orig123';
              byId['vlt-setup-pw'].value = 'MasterPass!A';
              byId['vlt-setup-conf'].value = 'MasterPass!A';
              const pS = byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              byId['vlt-open-2fa-btn'].onclick();
              const mid = {{
                open2faDisabled: byId['vlt-open-2fa-btn'].disabled,
                modalOpen: pendingModals.has('totp'),
              }};
              relL();
              await pS;
              await flush();
              console.log(JSON.stringify({{ mid, restored: !byId['vlt-open-2fa-btn'].disabled }}));
            }}
            """
        )

    assert _run({"scenario": "reopen_remove_sync", "startEncrypted": True}) == {
        "noticeOff": True,
        "noticeOn": False,
        "hasLockBtn": False,
        "hasCurPw": False,
        "hasRemoveBtn": False,
        "saveDisabled": False,
        "newDisabled": False,
        "bkDraft": "bk-draft-1",
        "extraEntries": 0,
    }
    assert _run({"scenario": "reopen_set_first_pw_sync", "startEncrypted": False}) == {
        "noticeOn": True,
        "hasLockBtn": True,
        "hasCurPw": True,
        "hasRemoveBtn": True,
        "extraEntries": 0,
        "secondCurrentPw": "firstpw1",
    }
    assert _run({"scenario": "setup_sync_a_to_b", "startEncrypted": False}) == {
        "midFlight": {"submitDisabled": True, "open2faDisabled": False},
        "after": {
            "hasCurTotp": True,
            "hasReuse": True,
            "pwDraft": "MasterPass!B",
            "confDraft": "MasterPass!B",
            "submitDisabled": False,
        },
        "setupBody": {"master_password": "MasterPass!B", "current_totp_password": "totppwA"},
    }
    assert _run({"scenario": "setup_sync_b_to_a", "startEncrypted": True}) == {
        "after": {
            "hasCurTotp": False,
            "hasReuse": False,
            "pwDraft": "MasterPass!B",
            "confDraft": "MasterPass!B",
            "submitDisabled": False,
        },
        "setupBody": {"master_password": "MasterPass!B"},
    }
    assert _run(
        {"scenario": "open_2fa_disabled_during_setup", "startEncrypted": True, "failSetup": True}
    ) == {
        "mid": {"open2faDisabled": True, "modalOpen": False},
        "restored": True,
    }


def test_r9_response_ordering_unknown_status_and_first_save_poll():
    start = PANEL.index('const TOTP_LOCK_MARKER_KEY = "foxprofile.totpLockUnresolved";')
    end = PANEL.index('$("vault-btn").onclick = openVaultOverlay;')
    combined_js = PANEL[start:end]

    def _run(opts):
        return run_js(
            f"""
            const memStorage = new Map();
            const sessionStorage = {{
              getItem: (k) => memStorage.has(k) ? memStorage.get(k) : null,
              setItem: (k, v) => memStorage.set(k, String(v)),
              removeItem: (k) => memStorage.delete(k),
            }};
            const byId = {{}};
            const pendingModals = new Set();
            const intervals = [];
            const mkEl = (tag, props = {{}}, ...kids) => {{
              const el = {{
                tag, value: props.value ?? '', checked: Boolean(props.checked),
                disabled: Boolean(props.disabled), className: props.class || '',
                style: {{ display: 'none' }}, dataset: {{}}, type: props.type || '',
                id: props.id || '', textContent: '', children: [], isConnected: false,
                classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains: () => false }},
                addEventListener() {{}}, setAttribute() {{}},
                replaceChildren(...c) {{
                  this.children = c.filter(Boolean);
                  const reg = (n) => {{
                    if (!n || typeof n !== 'object') return;
                    n.isConnected = true;
                    if (n.id) byId[n.id] = n;
                    if (Array.isArray(n.children)) n.children.forEach(reg);
                  }};
                  this.children.forEach(reg);
                }},
                append(...c) {{ this.children.push(...c); }},
                querySelector: () => null, querySelectorAll: () => [], focus() {{}},
              }};
              for (const [k, v] of Object.entries(props)) if (k.startsWith('on')) el[k] = v;
              if (kids.length === 1 && typeof kids[0] === 'string') el.textContent = kids[0];
              else el.children = kids.filter(Boolean);
              if (el.id) byId[el.id] = el;
              return el;
            }};
            const h = mkEl;
            const field = (label, input) => mkEl('div', {{}}, label, input);
            const icon = () => mkEl('span', {{}});
            const t = (k) => k;
            const toast = () => {{}};
            const clearToast = () => {{}};
            const overlay = mkEl('div', {{ id: 'vault-overlay' }});
            const $ = (id) => id === 'vault-overlay' ? overlay : (byId[id] || null);
            const refresh = () => {{}};
            const profiles = [];
            const refreshTotpCount = () => {{}};
            const closeAllModals = () => {{ if (modalOpts?.onDismiss) modalOpts.onDismiss(); }};
            const setTimeout = () => 1;
            const clearTimeout = () => {{}};
            const setInterval = (fn) => {{ intervals.push(fn); return intervals.length; }};
            const clearInterval = () => {{}};
            let modalOpts = null;
            let modalRoot = null;
            const modal = (builder, mOpts = {{}}) => {{ modalOpts = mOpts; modalRoot = builder(() => mOpts.onDismiss?.()); }};
            const findNodes = (root, pred, out = []) => {{
              if (!root || typeof root !== 'object') return out;
              if (pred(root)) out.push(root);
              for (const k of (root.children || [])) findNodes(k, pred, out);
              return out;
            }};
            const hasText = (root, txt) => findNodes(root, (n) => n.textContent === txt || (Array.isArray(n.children) && n.children.includes(txt))).length > 0;
            const window = {{ addEventListener() {{}} }};
            const opts = {json.dumps(opts)};
            let entriesCalls = 0;
            let pwPostCalls = 0;
            let setupBodies = [];
            let serverEncrypted = Boolean(opts.startEncrypted);
            let serverLocked = Boolean(opts.startEncrypted);
            let blockTotpStatus = false;
            let holdTotpStatus = null;
            let holdVaultStatus = null;
            let holdPwReplyAfterCommit = null;
            let holdPwBeforeCommit = null;
            let dropPwReplyAfterCommit = false;
            let serverOpState = null;
            const api = async (method, path, body, reqOpts = {{}}) => {{
              const hdrOp = reqOpts?.extraHeaders?.['X-Totp-Password-Op'] || null;
              if (path === '/totp/status') {{
                if (holdTotpStatus) await holdTotpStatus();
                if (blockTotpStatus) throw new Error('status blocked');
                const snap = {{ encrypted: serverEncrypted, paired: false, corrupted: false, locked: serverLocked, entry_count: 2, groups: [], unsynced_profiles: 0 }};
                if (hdrOp && serverOpState) snap.totp_password_op_state = serverOpState;
                return snap;
              }}
              if (path === '/vault/status') {{
                const snap = {{
                  initialized: false,
                  needs_setup: true,
                  setup_state: serverEncrypted ? 'state_b' : 'state_a',
                  encrypted: false,
                  paired: false,
                  locked: true,
                  corrupted: false,
                }};
                if (holdVaultStatus) await holdVaultStatus(snap);
                return snap;
              }}
              if (path.startsWith('/totp/entries')) {{
                entriesCalls += 1;
                return {{ entries: [{{ id: 'e1', issuer: 'Acme', account: 'a@b', code: '123456', formatted_code: '123 456', remaining: 20, period: 30, otp_type: 'totp', algorithm: 'SHA1', digits: 6 }}], encrypted: serverEncrypted }};
              }}
              if (method === 'POST' && path === '/totp/unlock') {{
                serverLocked = false;
                return {{ locked: false }};
              }}
              if (method === 'POST' && path === '/totp/password') {{
                pwPostCalls += 1;
                if (globalThis.__r9_fail400) globalThis.__r9_fail400();
                if (holdPwBeforeCommit) await holdPwBeforeCommit();
                serverEncrypted = !body?.remove;
                if (holdPwReplyAfterCommit) await holdPwReplyAfterCommit();
                if (dropPwReplyAfterCommit) throw new Error('network dropped');
                return {{ encrypted: serverEncrypted, locked: false, paired: false, entry_count: 2 }};
              }}
              if (method === 'POST' && path === '/vault/setup') {{
                setupBodies.push(body || {{}});
                return {{ session_token: 'v-tok', paired: true, needs_setup: false, locked: false }};
              }}
              return {{}};
            }};
            {combined_js}
            const flush = async () => {{ for (let i = 0; i < 40; i++) await Promise.resolve(); }};
            // Keep original loadVaultData for setup_reopen_stale_status; stub only workspace render.
            renderVaultWorkspace = () => {{}};

            if (opts.scenario === 'remove_200_status_blocked') {{
              openTotpVaultModal();
              await flush();
              byId['tv-unlock-pw'].value = 'orig123';
              findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              let relPw;
              holdPwBeforeCommit = () => new Promise((r) => {{ relPw = r; }});
              byId['tv-pw-cur'].value = 'orig123';
              const pPw = byId['tv-pw-remove-btn'].onclick();
              modalOpts.onDismiss();
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              byId['tv-bk-pw'].value = 'bk-keep-1';
              const entriesBefore = entriesCalls;
              blockTotpStatus = true;
              relPw();
              await pPw;
              await flush();
              console.log(JSON.stringify({{
                noticeOff: hasText(modalRoot, 'totp_sec_off'),
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
                hasCurPw: findNodes(modalRoot, (n) => n.id === 'tv-pw-cur').length > 0,
                hasRemoveBtn: findNodes(modalRoot, (n) => n.id === 'tv-pw-remove-btn').length > 0,
                bkDraft: byId['tv-bk-pw'].value,
                extraEntries: entriesCalls - entriesBefore,
              }}));
            }} else if (opts.scenario === 'dropped_post_unknown_and_retry') {{
              openTotpVaultModal();
              await flush();
              byId['tv-unlock-pw'].value = 'orig123';
              findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              const entriesBefore = entriesCalls;
              blockTotpStatus = true;
              dropPwReplyAfterCommit = true;
              byId['tv-pw-cur'].value = 'orig123';
              await byId['tv-pw-remove-btn'].onclick();
              await flush();
              const whileBlocked = {{
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                hasRetryBtn: findNodes(modalRoot, (n) => n.id === 'tv-sec-retry-btn').length === 1,
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
                extraEntries: entriesCalls - entriesBefore,
              }};
              blockTotpStatus = false;
              await byId['tv-sec-retry-btn'].onclick();
              await flush();
              const afterRetry = {{
                noticeOff: hasText(modalRoot, 'totp_sec_off'),
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
                extraEntries: entriesCalls - entriesBefore,
              }};
              console.log(JSON.stringify({{ whileBlocked, afterRetry }}));
            }} else if (opts.scenario === 'setup_reopen_stale_status') {{
              openVaultOverlay();
              await flush();
              byId['vlt-open-2fa-btn'].onclick();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              let relPw;
              holdPwBeforeCommit = () => new Promise((r) => {{ relPw = r; }});
              byId['tv-pw-new'].value = 'totppwA';
              byId['tv-pw-conf'].value = 'totppwA';
              const pPw = byId['tv-pw-save-btn'].onclick();
              await flush();
              modalOpts.onDismiss();
              closeVaultOverlay();
              let relSt;
              let firstHeld = true;
              holdVaultStatus = () => {{
                if (!firstHeld) return Promise.resolve();
                firstHeld = false;
                return new Promise((r) => {{ relSt = r; }});
              }};
              const pOpen = openVaultOverlay();
              await flush();
              relPw();
              await pPw;
              await flush();
              relSt();
              await pOpen;
              await flush();
              const hasCurTotp = findNodes(overlay, (n) => n.id === 'vlt-setup-cur-totp').length === 1;
              const hasReuse = findNodes(overlay, (n) => n.id === 'vlt-setup-reuse').length === 1;
              byId['vlt-setup-cur-totp'].value = 'totppwA';
              byId['vlt-setup-pw'].value = 'MasterPass!B';
              byId['vlt-setup-conf'].value = 'MasterPass!B';
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              console.log(JSON.stringify({{ hasCurTotp, hasReuse, setupBody: setupBodies[0] }}));
            }} else if (opts.scenario === 'setup_dropped_post_reply') {{
              openVaultOverlay();
              await flush();
              byId['vlt-setup-pw'].value = 'MasterPass!B';
              byId['vlt-setup-conf'].value = 'MasterPass!B';
              byId['vlt-open-2fa-btn'].onclick();
              await flush();
              if (opts.startEncrypted) {{
                byId['tv-unlock-pw'].value = 'orig123';
                findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
                await flush();
              }}
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              dropPwReplyAfterCommit = true;
              if (opts.startEncrypted) {{
                byId['tv-pw-cur'].value = 'orig123';
                await byId['tv-pw-remove-btn'].onclick();
              }} else {{
                byId['tv-pw-new'].value = 'totppwA';
                byId['tv-pw-conf'].value = 'totppwA';
                await byId['tv-pw-save-btn'].onclick();
              }}
              modalOpts.onDismiss();
              await flush();
              const hasCurTotp = findNodes(overlay, (n) => n.id === 'vlt-setup-cur-totp').length === 1;
              const pwDraft = byId['vlt-setup-pw'].value;
              if (!opts.startEncrypted) byId['vlt-setup-cur-totp'].value = 'totppwA';
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              console.log(JSON.stringify({{ hasCurTotp, pwDraft, pwPostCalls, setupBody: setupBodies[0] }}));
            }} else if (opts.scenario === 'first_save_poll_after_commit_before_reply') {{
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_add')[0].onclick();
              await flush();
              byId['tv-issuer'].value = 'DraftIssuer';
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              byId['tv-bk-pw'].value = 'bk-draft-9';
              let relReply;
              holdPwReplyAfterCommit = () => new Promise((r) => {{ relReply = r; }});
              byId['tv-pw-new'].value = 'firstpw1';
              byId['tv-pw-conf'].value = 'firstpw1';
              const pPw = byId['tv-pw-save-btn'].onclick();
              await flush();
              // Poll fires AFTER server committed encrypted=true, BEFORE POST reply arrives
              await intervals[intervals.length - 1]();
              await flush();
              const mid = {{
                hasUnlock: findNodes(modalRoot, (n) => n.id === 'tv-unlock-pw').length > 0,
                bkDraft: byId['tv-bk-pw'].value,
                issuerDraft: byId['tv-issuer'].value,
              }};
              if (opts.dropReply) {{
                dropPwReplyAfterCommit = true;
              }}
              relReply();
              await pPw;
              await flush();
              const after = {{
                hasUnlock: findNodes(modalRoot, (n) => n.id === 'tv-unlock-pw').length > 0,
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
                hasCurPw: findNodes(modalRoot, (n) => n.id === 'tv-pw-cur').length > 0,
                bkDraft: byId['tv-bk-pw'].value,
                issuerDraft: byId['tv-issuer'].value,
              }};
              console.log(JSON.stringify({{ mid, after }}));
            }} else if (opts.scenario === 'tab_switch_during_delayed_status_read') {{
              openTotpVaultModal();
              await flush();
              byId['tv-unlock-pw'].value = 'orig123';
              findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              let relPw;
              holdPwBeforeCommit = () => new Promise((r) => {{ relPw = r; }});
              byId['tv-pw-cur'].value = 'orig123';
              const pPw = byId['tv-pw-remove-btn'].onclick();
              modalOpts.onDismiss();
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              let relSt;
              holdTotpStatus = () => new Promise((r) => {{ relSt = r; }});
              holdPwBeforeCommit = null;
              dropPwReplyAfterCommit = true;
              relPw();
              await pPw;
              await flush();
              // Switch Security -> Add -> Security while GET /totp/status is held
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_add')[0].onclick();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              const disabledDuringRead = {{
                nw: byId['tv-pw-new'] ? byId['tv-pw-new'].disabled : null,
                saveCount: findNodes(modalRoot, (n) => n.id === 'tv-pw-save-btn').length,
                rmCount: findNodes(modalRoot, (n) => n.id === 'tv-pw-remove-btn').length,
                retry: findNodes(modalRoot, (n) => n.id === 'tv-sec-retry-btn')[0]?.disabled ?? null,
              }};
              relSt();
              await flush();
              const afterRead = {{
                nw: byId['tv-pw-new']?.disabled ?? null,
                save: findNodes(modalRoot, (n) => n.id === 'tv-pw-save-btn')[0]?.disabled ?? null,
                retryCount: findNodes(modalRoot, (n) => n.id === 'tv-sec-retry-btn').length,
              }};
              console.log(JSON.stringify({{ disabledDuringRead, afterRead }}));
            }} else if (opts.scenario === 'tab_switch_known_delayed_read') {{
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              let relSt;
              holdTotpStatus = () => new Promise((r) => {{ relSt = r; }});
              // Simulate set_first failing with 400 so totpStatusUnknown stays false while refreshPw runs
              let failFirst400 = true;
              dropPwReplyAfterCommit = false;
              const runBtn = findNodes(modalRoot, (n) => n.id === 'tv-pw-save-btn')[0];
              byId['tv-pw-new'].value = 'firstpw1';
              byId['tv-pw-conf'].value = 'firstpw1';
              // Temporarily override totpApi for this single call via a global hook flag
              globalThis.__r9_fail400 = () => {{ if (failFirst400) {{ failFirst400 = false; const e = new Error('rejected'); e.status = 400; throw e; }} }};
              await runBtn.onclick();
              await flush();
              // Switch Security -> Add -> Security while GET /totp/status (refreshPw) is held
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_add')[0].onclick();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              const disabledDuringRead = {{
                nw: findNodes(modalRoot, (n) => n.id === 'tv-pw-new')[0]?.disabled ?? null,
                save: findNodes(modalRoot, (n) => n.id === 'tv-pw-save-btn')[0]?.disabled ?? null,
              }};
              relSt();
              await flush();
              const afterRead = {{
                nw: findNodes(modalRoot, (n) => n.id === 'tv-pw-new')[0]?.disabled ?? null,
                save: findNodes(modalRoot, (n) => n.id === 'tv-pw-save-btn')[0]?.disabled ?? null,
              }};
              console.log(JSON.stringify({{ disabledDuringRead, afterRead }}));
            }}
            """
        )

    assert _run({"scenario": "remove_200_status_blocked", "startEncrypted": True}) == {
        "noticeOff": True,
        "noticeOn": False,
        "hasLockBtn": False,
        "hasCurPw": False,
        "hasRemoveBtn": False,
        "bkDraft": "bk-keep-1",
        "extraEntries": 0,
    }
    assert _run({"scenario": "dropped_post_unknown_and_retry", "startEncrypted": True}) == {
        "whileBlocked": {
            "noticeUnknown": True,
            "noticeOn": False,
            "hasRetryBtn": True,
            "hasLockBtn": False,
            "extraEntries": 0,
        },
        "afterRetry": {
            "noticeOff": True,
            "noticeUnknown": False,
            "hasLockBtn": False,
            "extraEntries": 0,
        },
    }
    assert _run({"scenario": "setup_reopen_stale_status", "startEncrypted": False}) == {
        "hasCurTotp": True,
        "hasReuse": True,
        "setupBody": {"master_password": "MasterPass!B", "current_totp_password": "totppwA"},
    }
    assert _run({"scenario": "setup_dropped_post_reply", "startEncrypted": False}) == {
        "hasCurTotp": True,
        "pwDraft": "MasterPass!B",
        "pwPostCalls": 1,
        "setupBody": {"master_password": "MasterPass!B", "current_totp_password": "totppwA"},
    }
    assert _run({"scenario": "setup_dropped_post_reply", "startEncrypted": True}) == {
        "hasCurTotp": False,
        "pwDraft": "MasterPass!B",
        "pwPostCalls": 1,
        "setupBody": {"master_password": "MasterPass!B"},
    }
    assert _run(
        {"scenario": "first_save_poll_after_commit_before_reply", "startEncrypted": False}
    ) == {
        "mid": {"hasUnlock": False, "bkDraft": "bk-draft-9", "issuerDraft": "DraftIssuer"},
        "after": {
            "hasUnlock": False,
            "noticeOn": True,
            "hasLockBtn": True,
            "hasCurPw": True,
            "bkDraft": "bk-draft-9",
            "issuerDraft": "DraftIssuer",
        },
    }
    # Failed/dropped first write after commit must still require Unlock verification
    dropped_first = _run(
        {
            "scenario": "first_save_poll_after_commit_before_reply",
            "startEncrypted": False,
            "dropReply": True,
        }
    )
    assert dropped_first["mid"]["hasUnlock"] is False
    assert dropped_first["after"]["hasUnlock"] is True
    # Tab switch during delayed status read keeps Retry button disabled (unknown) and unlocks after read
    assert _run({"scenario": "tab_switch_during_delayed_status_read", "startEncrypted": True}) == {
        "disabledDuringRead": {"nw": True, "saveCount": 0, "rmCount": 0, "retry": True},
        "afterRead": {"nw": False, "save": False, "retryCount": 0},
    }
    # Tab switch during delayed status read on known state keeps Save and New Password disabled
    assert _run({"scenario": "tab_switch_known_delayed_read", "startEncrypted": False}) == {
        "disabledDuringRead": {"nw": True, "save": True},
        "afterRead": {"nw": False, "save": False},
    }


def test_r10_early_disconnect_blank_reopen_and_header_lock_unknown():
    """Cover Codex §18 #1-#4 deterministically: early disconnect before commit, Setup sync, blank reopen on 403, and header Lock on Add/Codes."""
    start = PANEL.index('const TOTP_LOCK_MARKER_KEY = "foxprofile.totpLockUnresolved";')
    end = PANEL.index('$("vault-btn").onclick = openVaultOverlay;')
    combined_js = PANEL[start:end]

    def _run(opts: dict):
        return run_js(
            f"""
            const memStorage = new Map();
            const sessionStorage = {{
              getItem: (k) => memStorage.has(k) ? memStorage.get(k) : null,
              setItem: (k, v) => memStorage.set(k, String(v)),
              removeItem: (k) => memStorage.delete(k),
            }};
            const byId = {{}};
            const pendingModals = new Set();
            const intervals = [];
            const mkEl = (tag, props = {{}}, ...kids) => {{
              const el = {{
                tag, value: props.value ?? '', checked: Boolean(props.checked),
                disabled: Boolean(props.disabled), className: props.class || '',
                style: {{ display: 'none' }}, dataset: {{}}, type: props.type || '',
                id: props.id || '', textContent: '', children: [], isConnected: false,
                classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains: () => false }},
                addEventListener() {{}}, setAttribute() {{}},
                replaceChildren(...c) {{
                  this.children = c.filter(Boolean);
                  const reg = (n) => {{
                    if (!n || typeof n !== 'object') return;
                    n.isConnected = true;
                    if (n.id) byId[n.id] = n;
                    if (Array.isArray(n.children)) n.children.forEach(reg);
                  }};
                  this.children.forEach(reg);
                }},
                append(...c) {{ this.children.push(...c); }},
                querySelector: () => null, querySelectorAll: () => [], focus() {{}},
              }};
              for (const [k, v] of Object.entries(props)) if (k.startsWith('on')) el[k] = v;
              if (kids.length === 1 && typeof kids[0] === 'string') el.textContent = kids[0];
              else el.children = kids.filter(Boolean);
              if (el.id) byId[el.id] = el;
              return el;
            }};
            const h = mkEl;
            const field = (label, input) => mkEl('div', {{}}, label, input);
            const icon = () => mkEl('span', {{}});
            const t = (k) => k;
            const toast = () => {{}};
            const clearToast = () => {{}};
            const overlay = mkEl('div', {{ id: 'vault-overlay' }});
            const $ = (id) => id === 'vault-overlay' ? overlay : (byId[id] || null);
            const refresh = () => {{}};
            const profiles = [];
            const refreshTotpCount = () => {{}};
            const closeAllModals = () => {{ if (modalOpts?.onDismiss) modalOpts.onDismiss(); }};
            const setTimeout = () => 1;
            const clearTimeout = () => {{}};
            const setInterval = (fn) => {{ intervals.push(fn); return intervals.length; }};
            const clearInterval = () => {{}};
            let modalOpts = null;
            let modalRoot = null;
            const modal = (builder, mOpts = {{}}) => {{ modalOpts = mOpts; modalRoot = builder(() => mOpts.onDismiss?.()); }};
            const findNodes = (root, pred, out = []) => {{
              if (!root || typeof root !== 'object') return out;
              if (pred(root)) out.push(root);
              for (const k of (root.children || [])) findNodes(k, pred, out);
              return out;
            }};
            const hasText = (root, txt) => findNodes(root, (n) => n.textContent === txt || (Array.isArray(n.children) && n.children.includes(txt))).length > 0;
            const window = {{ addEventListener() {{}} }};
            const opts = {json.dumps(opts)};
            let entriesCalls = 0;
            let pwPostCalls = 0;
            let setupBodies = [];
            let serverEncrypted = Boolean(opts.startEncrypted);
            let serverLocked = Boolean(opts.startEncrypted);
            let blockTotpStatus = false;
            let holdTotpStatus = null;
            let holdTotpEntries = null;
            let holdPwReject403 = null;
            let dropPwBeforeCommit = false;
            let dropPwReplyAfterCommit = false;
            let holdPwReplyAfterCommit = null;
            let holdLock = null;
            let serverOpState = null;
            const api = async (method, path, body, reqOpts = {{}}) => {{
              const hdrOp = reqOpts?.extraHeaders?.['X-Totp-Password-Op'] || null;
              if (path === '/totp/status') {{
                if (holdTotpStatus) await holdTotpStatus();
                if (blockTotpStatus) throw new Error('status blocked');
                const snap = {{ encrypted: serverEncrypted, paired: false, corrupted: false, locked: serverLocked, entry_count: 2, groups: [], unsynced_profiles: 0 }};
                if (hdrOp && serverOpState) snap.totp_password_op_state = serverOpState;
                return snap;
              }}
              if (path === '/vault/status') {{
                return {{
                  initialized: false,
                  needs_setup: true,
                  setup_state: serverEncrypted ? 'state_b' : 'state_a',
                  encrypted: false,
                  paired: false,
                  locked: true,
                  corrupted: false,
                }};
              }}
              if (path.startsWith('/totp/entries')) {{
                entriesCalls += 1;
                if (holdTotpEntries) await holdTotpEntries();
                return {{ entries: [
                  {{ id: 'e1', issuer: 'Acme', account: 'a@b', code: '111111', formatted_code: '111 111', remaining: 20, period: 30, otp_type: 'totp', algorithm: 'SHA1', digits: 6 }},
                  {{ id: 'e2', issuer: 'Beta', account: 'b@c', code: '222222', formatted_code: '222 222', remaining: 20, period: 30, otp_type: 'totp', algorithm: 'SHA1', digits: 6 }},
                ], encrypted: serverEncrypted }};
              }}
              if (method === 'POST' && path === '/totp/unlock') {{
                serverLocked = false;
                return {{ locked: false }};
              }}
              if (method === 'POST' && path.startsWith('/totp/lock')) {{
                if (holdLock) await holdLock();
                serverLocked = true;
                return {{ locked: true }};
              }}
              if (method === 'POST' && path === '/totp/password') {{
                pwPostCalls += 1;
                if (holdPwReject403) {{
                  await holdPwReject403();
                  const e = new Error('wrong password');
                  e.status = 403;
                  throw e;
                }}
                if (dropPwBeforeCommit) throw new Error('early disconnect');
                serverEncrypted = !body?.remove;
                if (holdPwReplyAfterCommit) await holdPwReplyAfterCommit();
                if (dropPwReplyAfterCommit) throw new Error('network dropped');
                return {{ encrypted: serverEncrypted, locked: false, paired: false, entry_count: 2 }};
              }}
              if (method === 'POST' && path === '/vault/setup') {{
                setupBodies.push(body || {{}});
                return {{ session_token: 'v-tok', paired: true, needs_setup: false, locked: false }};
              }}
              return {{}};
            }};
            {combined_js}
            const flush = async () => {{ for (let i = 0; i < 40; i++) await Promise.resolve(); }};
            renderVaultWorkspace = () => {{}};

            const openAndUnlockToSecurity = async () => {{
              openTotpVaultModal();
              await flush();
              if (opts.startEncrypted) {{
                byId['tv-unlock-pw'].value = 'orig123';
                findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
                await flush();
              }}
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
            }};

            if (opts.scenario === 'early_disconnect_remove_keeps_unknown') {{
              await openAndUnlockToSecurity();
              const entriesBefore = entriesCalls;
              // Disconnect BEFORE commit; automatic status read returns old encrypted=true
              dropPwBeforeCommit = true;
              byId['tv-pw-cur'].value = 'orig123';
              await byId['tv-pw-remove-btn'].onclick();
              await flush();
              const afterEarlyRead = {{
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
                hasRemoveBtn: findNodes(modalRoot, (n) => n.id === 'tv-pw-remove-btn').length > 0,
                hasRetryBtn: findNodes(modalRoot, (n) => n.id === 'tv-sec-retry-btn').length === 1,
                extraEntries: entriesCalls - entriesBefore,
              }};
              // Server commits late, then next 2 status reads fail
              serverEncrypted = false;
              blockTotpStatus = true;
              await intervals[intervals.length - 1]();
              await intervals[intervals.length - 1]();
              await flush();
              const afterFailedReads = {{
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
                hasRemoveBtn: findNodes(modalRoot, (n) => n.id === 'tv-pw-remove-btn').length > 0,
                hasRetryBtn: findNodes(modalRoot, (n) => n.id === 'tv-sec-retry-btn').length === 1,
                extraEntries: entriesCalls - entriesBefore,
              }};
              // Restore status reads -> poll transitions to plaintext
              blockTotpStatus = false;
              await intervals[intervals.length - 1]();
              await flush();
              const afterRestore = {{
                noticeOff: hasText(modalRoot, 'totp_sec_off'),
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
                extraEntries: entriesCalls - entriesBefore,
              }};
              console.log(JSON.stringify({{ afterEarlyRead, afterFailedReads, afterRestore }}));
            }} else if (opts.scenario === 'early_disconnect_remove_manual_retry_still_encrypted') {{
              await openAndUnlockToSecurity();
              dropPwBeforeCommit = true;
              byId['tv-pw-cur'].value = 'orig123';
              await byId['tv-pw-remove-btn'].onclick();
              await flush();
              const beforeRetry = {{
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
              }};
              // Server explicitly reports op rejected (still encrypted=true); Retry resolves it
              serverOpState = 'rejected';
              await byId['tv-sec-retry-btn'].onclick();
              await flush();
              const afterRetry = {{
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
              }};
              console.log(JSON.stringify({{ beforeRetry, afterRetry }}));
            }} else if (opts.scenario === 'early_disconnect_setup_open_dialog') {{
              openVaultOverlay();
              await flush();
              byId['vlt-setup-pw'].value = 'MasterPass!B';
              byId['vlt-setup-conf'].value = 'MasterPass!B';
              byId['vlt-open-2fa-btn'].onclick();
              await flush();
              if (opts.startEncrypted) {{
                byId['tv-unlock-pw'].value = 'orig123';
                findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
                await flush();
              }}
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              // Disconnect before commit; early status reads still see old state
              dropPwBeforeCommit = true;
              if (opts.startEncrypted) {{
                byId['tv-pw-cur'].value = 'orig123';
                await byId['tv-pw-remove-btn'].onclick();
              }} else {{
                byId['tv-pw-new'].value = 'totppwA';
                byId['tv-pw-conf'].value = 'totppwA';
                await byId['tv-pw-save-btn'].onclick();
              }}
              await flush();
              // Late server commit happens while 2FA modal is still open
              serverEncrypted = !opts.startEncrypted;
              await intervals[intervals.length - 1]();
              await flush();
              modalOpts.onDismiss();
              await flush();
              const hasCurTotp = findNodes(overlay, (n) => n.id === 'vlt-setup-cur-totp').length === 1;
              const hasReuse = findNodes(overlay, (n) => n.id === 'vlt-setup-reuse').length === 1;
              const pwDraft = byId['vlt-setup-pw'].value;
              if (!opts.startEncrypted) byId['vlt-setup-cur-totp'].value = 'totppwA';
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              console.log(JSON.stringify({{ hasCurTotp, hasReuse, pwDraft, pwPostCalls, setupBody: setupBodies[0] }}));
            }} else if (opts.scenario === 'early_disconnect_setup_closed_dialog') {{
              openVaultOverlay();
              await flush();
              byId['vlt-setup-pw'].value = 'MasterPass!B';
              byId['vlt-setup-conf'].value = 'MasterPass!B';
              byId['vlt-open-2fa-btn'].onclick();
              await flush();
              if (opts.startEncrypted) {{
                byId['tv-unlock-pw'].value = 'orig123';
                findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
                await flush();
              }}
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              dropPwBeforeCommit = true;
              if (opts.startEncrypted) {{
                byId['tv-pw-cur'].value = 'orig123';
                await byId['tv-pw-remove-btn'].onclick();
              }} else {{
                byId['tv-pw-new'].value = 'totppwA';
                byId['tv-pw-conf'].value = 'totppwA';
                await byId['tv-pw-save-btn'].onclick();
              }}
              // Close 2FA modal BEFORE server commits
              modalOpts.onDismiss();
              await flush();
              serverEncrypted = !opts.startEncrypted;
              // First submit MUST refresh Setup instead of sending stale POST /vault/setup
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              const staleSetupSent = setupBodies.length;
              const hasCurTotp = findNodes(overlay, (n) => n.id === 'vlt-setup-cur-totp').length === 1;
              const pwDraft = byId['vlt-setup-pw'].value;
              if (!opts.startEncrypted) byId['vlt-setup-cur-totp'].value = 'totppwA';
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              console.log(JSON.stringify({{ staleSetupSent, hasCurTotp, pwDraft, pwPostCalls, setupBody: setupBodies[0] }}));
            }} else if (opts.scenario === 'rejected_write_beats_reopen_load') {{
              await openAndUnlockToSecurity();
              let rel403;
              holdPwReject403 = () => new Promise((r) => {{ rel403 = r; }});
              byId['tv-pw-cur'].value = 'wrong';
              let pPw;
              if (opts.op === 'change') {{
                byId['tv-pw-new'].value = 'newpass1';
                byId['tv-pw-conf'].value = 'newpass1';
                pPw = byId['tv-pw-save-btn'].onclick();
              }} else {{
                pPw = byId['tv-pw-remove-btn'].onclick();
              }}
              await flush();
              // Reopen standalone 2FA and hold opening status OR entries response
              modalOpts.onDismiss();
              let relLoad;
              if (opts.holdTarget === 'entries') {{
                holdTotpEntries = () => new Promise((r) => {{ relLoad = r; }});
              }} else {{
                holdTotpStatus = () => new Promise((r) => {{ relLoad = r; }});
              }}
              openTotpVaultModal();
              await flush();
              // Deliver 403 FIRST while opening read is still pending
              holdTotpStatus = null;
              holdTotpEntries = null;
              rel403();
              try {{ await pPw; }} catch {{}}
              await flush();
              if (relLoad) relLoad();
              await flush();
              const tabCount = findNodes(modalRoot, (n) => n.tag === 'button' && n.className?.includes('totp-tab')).length;
              const rowCount = findNodes(modalRoot, (n) => n.className?.includes('totp-row')).length;
              const hasUnlock = findNodes(modalRoot, (n) => n.id === 'tv-unlock-pw').length > 0;
              console.log(JSON.stringify({{ tabCount, rowCount, hasUnlock }}));
            }} else if (opts.scenario === 'rejected_write_drawn_security_no_entries') {{
              await openAndUnlockToSecurity();
              const entriesBefore = entriesCalls;
              holdPwReject403 = () => Promise.resolve();
              byId['tv-pw-cur'].value = 'wrong';
              try {{ await byId['tv-pw-remove-btn'].onclick(); }} catch {{}}
              await flush();
              console.log(JSON.stringify({{ extraEntries: entriesCalls - entriesBefore }}));
            }} else if (opts.scenario === 'rejected_write_lock_precedence') {{
              await openAndUnlockToSecurity();
              let rel403;
              holdPwReject403 = () => new Promise((r) => {{ rel403 = r; }});
              byId['tv-pw-cur'].value = 'wrong';
              const pPw = byId['tv-pw-remove-btn'].onclick();
              await flush();
              modalOpts.onDismiss();
              let relLock;
              holdLock = () => new Promise((r) => {{ relLock = r; }});
              const pLock = requestStandaloneTotpLock();
              openTotpVaultModal();
              await flush();
              const entriesBefore = entriesCalls;
              rel403();
              try {{ await pPw; }} catch {{}}
              await flush();
              const mid = {{ hasUnlock: findNodes(modalRoot, (n) => n.id === 'tv-unlock-pw').length > 0, extraEntries: entriesCalls - entriesBefore }};
              holdLock = null;
              relLock();
              await pLock;
              await flush();
              console.log(JSON.stringify({{ mid, finalUnlock: findNodes(modalRoot, (n) => n.id === 'tv-unlock-pw').length > 0 }}));
            }} else if (opts.scenario === 'unknown_hides_header_lock_on_tab') {{
              await openAndUnlockToSecurity();
              let relReply;
              holdPwReplyAfterCommit = () => new Promise((r) => {{ relReply = r; }});
              byId['tv-pw-cur'].value = 'orig123';
              const pPw = byId['tv-pw-remove-btn'].onclick();
              await flush();
              // Switch to Add or Codes while Remove is in flight
              const tabKey = opts.tab === 'add' ? 'totp_tab_add' : 'totp_tab_codes';
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === tabKey)[0].onclick();
              await flush();
              dropPwReplyAfterCommit = true;
              blockTotpStatus = true;
              relReply();
              await pPw;
              await flush();
              const onTab = {{
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
              }};
              // Switch to Security -> shows unknown + Retry, still no Lock
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              const onSecurity = {{
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                hasRetryBtn: findNodes(modalRoot, (n) => n.id === 'tv-sec-retry-btn').length === 1,
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
              }};
              blockTotpStatus = false;
              await intervals[intervals.length - 1]();
              await flush();
              const afterRestore = {{
                noticeOff: hasText(modalRoot, 'totp_sec_off'),
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
              }};
              console.log(JSON.stringify({{ onTab, onSecurity, afterRestore }}));
            }} else if (opts.scenario === 'closed_vault_setup_reopen_codes_not_blank') {{
              // Gatekeeper R10 P1 regression: open+close Vault Setup (stale setup_state),
              // toggle standalone password externally (epoch still equals verifiedEpoch),
              // reopen standalone 2FA on Codes tab -> must NOT self-invalidate its own entries load.
              openVaultOverlay();
              await flush();
              closeVaultOverlay();
              await flush();
              serverEncrypted = !opts.startEncrypted;
              serverLocked = serverEncrypted;
              const epochBefore = totpWriteEpoch;
              openTotpVaultModal();
              await flush();
              if (serverEncrypted) {{
                byId['tv-unlock-pw'].value = 'totppwA';
                findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
                await flush();
              }}
              const firstOpen = {{
                tabCount: findNodes(modalRoot, (n) => n.tag === 'button' && n.className?.includes('totp-tab')).length,
                rowCount: findNodes(modalRoot, (n) => n.className?.includes('totp-row')).length,
                hasUnlock: findNodes(modalRoot, (n) => n.id === 'tv-unlock-pw').length > 0,
                epochBumped: totpWriteEpoch === epochBefore + 1,
              }};
              // Subsequent poll must NOT keep bumping totpWriteEpoch
              const epochMid = totpWriteEpoch;
              await intervals[intervals.length - 1]();
              await flush();
              console.log(JSON.stringify({{ firstOpen, epochStableOnPoll: totpWriteEpoch === epochMid }}));
            }}
            """
        )

    assert _run({"scenario": "early_disconnect_remove_keeps_unknown", "startEncrypted": True}) == {
        "afterEarlyRead": {
            "noticeUnknown": True,
            "noticeOn": False,
            "hasLockBtn": False,
            "hasRemoveBtn": False,
            "hasRetryBtn": True,
            "extraEntries": 0,
        },
        "afterFailedReads": {
            "noticeUnknown": True,
            "noticeOn": False,
            "hasLockBtn": False,
            "hasRemoveBtn": False,
            "hasRetryBtn": True,
            "extraEntries": 0,
        },
        "afterRestore": {
            "noticeOff": True,
            "noticeUnknown": False,
            "hasLockBtn": False,
            "extraEntries": 0,
        },
    }
    assert _run(
        {"scenario": "early_disconnect_remove_manual_retry_still_encrypted", "startEncrypted": True}
    ) == {
        "beforeRetry": {"noticeUnknown": True, "hasLockBtn": False},
        "afterRetry": {"noticeOn": True, "noticeUnknown": False, "hasLockBtn": True},
    }
    assert _run({"scenario": "early_disconnect_setup_open_dialog", "startEncrypted": False}) == {
        "hasCurTotp": True,
        "hasReuse": True,
        "pwDraft": "MasterPass!B",
        "pwPostCalls": 1,
        "setupBody": {"master_password": "MasterPass!B", "current_totp_password": "totppwA"},
    }
    assert _run({"scenario": "early_disconnect_setup_open_dialog", "startEncrypted": True}) == {
        "hasCurTotp": False,
        "hasReuse": False,
        "pwDraft": "MasterPass!B",
        "pwPostCalls": 1,
        "setupBody": {"master_password": "MasterPass!B"},
    }
    assert _run({"scenario": "early_disconnect_setup_closed_dialog", "startEncrypted": False}) == {
        "staleSetupSent": 0,
        "hasCurTotp": True,
        "pwDraft": "MasterPass!B",
        "pwPostCalls": 1,
        "setupBody": {"master_password": "MasterPass!B", "current_totp_password": "totppwA"},
    }
    assert _run({"scenario": "early_disconnect_setup_closed_dialog", "startEncrypted": True}) == {
        "staleSetupSent": 0,
        "hasCurTotp": False,
        "pwDraft": "MasterPass!B",
        "pwPostCalls": 1,
        "setupBody": {"master_password": "MasterPass!B"},
    }
    assert _run(
        {
            "scenario": "rejected_write_beats_reopen_load",
            "startEncrypted": True,
            "op": "remove",
            "holdTarget": "status",
        }
    ) == {"tabCount": 3, "rowCount": 2, "hasUnlock": False}
    assert _run(
        {
            "scenario": "rejected_write_beats_reopen_load",
            "startEncrypted": True,
            "op": "change",
            "holdTarget": "entries",
        }
    ) == {"tabCount": 3, "rowCount": 2, "hasUnlock": False}
    assert _run(
        {"scenario": "rejected_write_drawn_security_no_entries", "startEncrypted": True}
    ) == {"extraEntries": 0}
    assert _run({"scenario": "rejected_write_lock_precedence", "startEncrypted": True}) == {
        "mid": {"hasUnlock": True, "extraEntries": 0},
        "finalUnlock": True,
    }
    for tab in ("add", "codes"):
        assert _run(
            {"scenario": "unknown_hides_header_lock_on_tab", "startEncrypted": True, "tab": tab}
        ) == {
            "onTab": {"hasLockBtn": False},
            "onSecurity": {"noticeUnknown": True, "hasRetryBtn": True, "hasLockBtn": False},
            "afterRestore": {"noticeOff": True, "noticeUnknown": False, "hasLockBtn": False},
        }
    # Gatekeeper R10 P1 regression: stale closed Vault Setup must not blank Codes reopen/unlock
    for start_enc in (False, True):
        assert _run(
            {
                "scenario": "closed_vault_setup_reopen_codes_not_blank",
                "startEncrypted": start_enc,
            }
        ) == {
            "firstOpen": {
                "tabCount": 3,
                "rowCount": 2,
                "hasUnlock": False,
                "epochBumped": True,
            },
            "epochStableOnPoll": True,
        }


def test_r11_op_settlement_reload_init_error_and_setup_coalesce():
    """Cover Codex §20 #1-#4 deterministically: Retry/reload pending op, Setup wait, init error Retry panel, and Setup refresh coalescing."""
    start = PANEL.index('const TOTP_LOCK_MARKER_KEY = "foxprofile.totpLockUnresolved";')
    end = PANEL.index('$("vault-btn").onclick = openVaultOverlay;')
    combined_js = PANEL[start:end]

    def _run(opts: dict):
        return run_js(
            f"""
            const opts = {json.dumps(opts)};
            const memStorage = new Map();
            if (opts.seedPendingOp) {{
              memStorage.set('foxprofile.totpPwOpPending', JSON.stringify(opts.seedPendingOp));
            }}
            const sessionStorage = {{
              getItem: (k) => memStorage.has(k) ? memStorage.get(k) : null,
              setItem: (k, v) => memStorage.set(k, String(v)),
              removeItem: (k) => memStorage.delete(k),
            }};
            const byId = {{}};
            const pendingModals = new Set();
            const intervals = [];
            const timeouts = [];
            const mkEl = (tag, props = {{}}, ...kids) => {{
              const el = {{
                tag, value: props.value ?? '', checked: Boolean(props.checked),
                disabled: Boolean(props.disabled), className: props.class || '',
                style: {{ display: 'none' }}, dataset: {{}}, type: props.type || '',
                id: props.id || '', textContent: '', children: [], isConnected: false,
                classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains: () => false }},
                addEventListener() {{}}, setAttribute() {{}},
                replaceChildren(...c) {{
                  this.children = c.filter(Boolean);
                  const reg = (n) => {{
                    if (!n || typeof n !== 'object') return;
                    n.isConnected = true;
                    if (n.id) byId[n.id] = n;
                    if (Array.isArray(n.children)) n.children.forEach(reg);
                  }};
                  this.children.forEach(reg);
                }},
                append(...c) {{ this.children.push(...c); }},
                querySelector: () => null, querySelectorAll: () => [], focus() {{}},
              }};
              for (const [k, v] of Object.entries(props)) if (k.startsWith('on')) el[k] = v;
              if (kids.length === 1 && typeof kids[0] === 'string') el.textContent = kids[0];
              else el.children = kids.filter(Boolean);
              if (el.id) byId[el.id] = el;
              return el;
            }};
            const h = mkEl;
            const field = (label, input) => mkEl('div', {{}}, label, input);
            const icon = () => mkEl('span', {{}});
            const t = (k) => k;
            const toast = () => {{}};
            const clearToast = () => {{}};
            const overlay = mkEl('div', {{ id: 'vault-overlay' }});
            const $ = (id) => id === 'vault-overlay' ? overlay : (byId[id] || null);
            const refresh = () => {{}};
            const profiles = [];
            const refreshTotpCount = () => {{}};
            const closeAllModals = () => {{ if (modalOpts?.onDismiss) modalOpts.onDismiss(); }};
            const setTimeout = (fn) => {{ timeouts.push(fn); return timeouts.length; }};
            const clearTimeout = () => {{}};
            const setInterval = (fn) => {{ intervals.push(fn); return intervals.length; }};
            const clearInterval = () => {{}};
            let modalOpts = null;
            let modalRoot = null;
            const modal = (builder, mOpts = {{}}) => {{ modalOpts = mOpts; modalRoot = builder(() => mOpts.onDismiss?.()); }};
            const findNodes = (root, pred, out = []) => {{
              if (!root || typeof root !== 'object') return out;
              if (pred(root)) out.push(root);
              for (const k of (root.children || [])) findNodes(k, pred, out);
              return out;
            }};
            const hasText = (root, txt) => findNodes(root, (n) => n.textContent === txt || (Array.isArray(n.children) && n.children.includes(txt))).length > 0;
            const window = {{ addEventListener() {{}} }};
            let serverEncrypted = Boolean(opts.startEncrypted);
            let serverLocked = Boolean(opts.startEncrypted);
            let serverOpPending = Boolean(opts.startOpPending);
            let serverOpState = opts.startOpState || null;
            let blockTotpStatus = false;
            let failNextTotpStatus = 0;
            let holdTotpStatus = null;
            let holdVaultStatus = null;
            let vaultStatusCalls = 0;
            let holdPwReject403 = null;
            let holdPwReplyAfterCommit = null;
            let dropPwBeforeCommit = false;
            let dropPwReplyAfterCommit = false;
            let holdLock = null;
            let setupBodies = [];
            let lastOpHeader = null;
            const api = async (method, path, body, reqOpts = {{}}) => {{
              const hdrOp = reqOpts?.extraHeaders?.['X-Totp-Password-Op'] || null;
              if (hdrOp) lastOpHeader = hdrOp;
              if (path === '/totp/status') {{
                if (holdTotpStatus) await holdTotpStatus();
                if (failNextTotpStatus > 0) {{ failNextTotpStatus -= 1; throw new Error('temp read failure'); }}
                if (blockTotpStatus) throw new Error('status blocked');
                const snap = {{
                  encrypted: serverEncrypted, paired: false, corrupted: false,
                  locked: serverLocked, entry_count: 2, groups: [], unsynced_profiles: 0,
                  totp_password_op_pending: serverOpPending,
                }};
                if (hdrOp && serverOpState) snap.totp_password_op_state = serverOpState;
                return snap;
              }}
              if (path === '/vault/status') {{
                vaultStatusCalls += 1;
                if (holdVaultStatus) await holdVaultStatus();
                return {{
                  initialized: false,
                  needs_setup: true,
                  setup_state: serverEncrypted ? 'state_b' : 'state_a',
                  encrypted: false,
                  paired: false,
                  locked: true,
                  corrupted: false,
                  totp_password_op_pending: serverOpPending,
                }};
              }}
              if (path.startsWith('/totp/entries')) {{
                return {{ entries: [
                  {{ id: 'e1', issuer: 'Acme', account: 'a@b', code: '111111', formatted_code: '111 111', remaining: 20, period: 30, otp_type: 'totp', algorithm: 'SHA1', digits: 6 }},
                  {{ id: 'e2', issuer: 'Beta', account: 'b@c', code: '222222', formatted_code: '222 222', remaining: 20, period: 30, otp_type: 'totp', algorithm: 'SHA1', digits: 6 }},
                ], encrypted: serverEncrypted }};
              }}
              if (method === 'POST' && path === '/totp/unlock') {{
                serverLocked = false;
                return {{ locked: false }};
              }}
              if (method === 'POST' && path.startsWith('/totp/lock')) {{
                if (holdLock) await holdLock();
                serverLocked = true;
                return {{ locked: true }};
              }}
              if (method === 'POST' && path === '/totp/password') {{
                if (holdPwReject403) {{
                  await holdPwReject403();
                  const e = new Error('wrong password');
                  e.status = 403;
                  throw e;
                }}
                if (dropPwBeforeCommit) throw new Error('early disconnect');
                serverEncrypted = !body?.remove;
                if (holdPwReplyAfterCommit) await holdPwReplyAfterCommit();
                if (dropPwReplyAfterCommit) throw new Error('network dropped');
                return {{ encrypted: serverEncrypted, locked: false, paired: false, entry_count: 2 }};
              }}
              if (method === 'POST' && path === '/vault/setup') {{
                setupBodies.push(body || {{}});
                return {{ session_token: 'v-tok', paired: true, needs_setup: false, locked: false }};
              }}
              return {{}};
            }};
            {combined_js}
            const flush = async () => {{ for (let i = 0; i < 40; i++) await Promise.resolve(); }};
            renderVaultWorkspace = () => {{}};

            const openAndUnlockToSecurity = async () => {{
              openTotpVaultModal();
              await flush();
              if (opts.startEncrypted) {{
                byId['tv-unlock-pw'].value = 'orig123';
                findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
                await flush();
              }}
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
            }};

            if (opts.scenario === 'retry_held_prewrite_pending_keeps_unknown') {{
              await openAndUnlockToSecurity();
              dropPwBeforeCommit = true;
              serverOpPending = true;
              serverOpState = 'pending';
              byId['tv-pw-cur'].value = 'orig123';
              await byId['tv-pw-remove-btn'].onclick();
              await flush();
              // Server commits while manual Retry response is held with old pending snapshot
              let relRetry;
              holdTotpStatus = () => new Promise((r) => {{ relRetry = r; }});
              const pRetry = byId['tv-sec-retry-btn'].onclick();
              await flush();
              relRetry();
              await pRetry;
              await flush();
              const afterRetry = {{
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
                hasRetryBtn: findNodes(modalRoot, (n) => n.id === 'tv-sec-retry-btn').length === 1,
                markerKept: memStorage.has('foxprofile.totpPwOpPending'),
              }};
              // Next poll sees committed plaintext -> resolves and clears sessionStorage marker
              holdTotpStatus = null;
              serverEncrypted = false;
              serverOpPending = false;
              serverOpState = 'committed';
              await intervals[intervals.length - 1]();
              await flush();
              const afterCommitted = {{
                noticeOff: hasText(modalRoot, 'totp_sec_off'),
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
                markerCleared: !memStorage.has('foxprofile.totpPwOpPending'),
              }};
              console.log(JSON.stringify({{ afterRetry, afterCommitted }}));
            }} else if (opts.scenario === 'reload_unlock_before_commit_keeps_unknown') {{
              await openAndUnlockToSecurity();
              const beforeFail = {{
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
                hasRetryBtn: findNodes(modalRoot, (n) => n.id === 'tv-sec-retry-btn').length === 1,
                sentOpHeader: lastOpHeader,
              }};
              blockTotpStatus = true;
              await intervals[intervals.length - 1]();
              await intervals[intervals.length - 1]();
              await flush();
              const afterFailedPolls = {{
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
              }};
              blockTotpStatus = false;
              serverEncrypted = false;
              serverOpPending = false;
              serverOpState = 'committed';
              await intervals[intervals.length - 1]();
              await flush();
              console.log(JSON.stringify({{
                beforeFail,
                afterFailedPolls,
                afterCommitted: {{
                  noticeOff: hasText(modalRoot, 'totp_sec_off'),
                  markerCleared: !memStorage.has('foxprofile.totpPwOpPending'),
                }},
              }}));
            }} else if (opts.scenario === 'confirmed_rejected_recovers_security_and_setup') {{
              openVaultOverlay();
              await flush();
              byId['vlt-setup-pw'].value = 'MasterPass!B';
              byId['vlt-setup-conf'].value = 'MasterPass!B';
              serverOpPending = false;
              serverOpState = 'rejected';
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              console.log(JSON.stringify({{
                setupBody: setupBodies[0],
                markerCleared: !memStorage.has('foxprofile.totpPwOpPending'),
              }}));
            }} else if (opts.scenario === 'setup_submit_held_prewrite_pending_waits_no_stale_post') {{
              openVaultOverlay();
              await flush();
              byId['vlt-setup-pw'].value = 'MasterPass!B';
              byId['vlt-setup-conf'].value = 'MasterPass!B';
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              const duringWait = {{
                staleSetupSent: setupBodies.length,
                waitShown: hasText(overlay, 'vlt_setup_wait_totp'),
                draftKept: byId['vlt-setup-pw'].value === 'MasterPass!B',
                hasCurTotp: findNodes(overlay, (n) => n.id === 'vlt-setup-cur-totp').length === 1,
              }};
              // Server commits A -> scheduled recheck updates form to state_b keeping draft B
              serverEncrypted = true;
              serverOpPending = false;
              serverOpState = 'committed';
              await timeouts[timeouts.length - 1]();
              await flush();
              const afterRecheck = {{
                hasCurTotp: findNodes(overlay, (n) => n.id === 'vlt-setup-cur-totp').length === 1,
                draftKept: byId['vlt-setup-pw'].value === 'MasterPass!B',
              }};
              byId['vlt-setup-cur-totp'].value = 'totppwA';
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              console.log(JSON.stringify({{ duringWait, afterRecheck, setupBody: setupBodies[0] }}));
            }} else if (opts.scenario === 'failed_replacement_get_renders_init_retry_panel') {{
              await openAndUnlockToSecurity();
              let relPw;
              if (opts.mode === 'reject403') {{
                holdPwReject403 = () => new Promise((r) => {{ relPw = r; }});
              }} else {{
                holdPwReplyAfterCommit = () => new Promise((r) => {{ relPw = r; }});
                dropPwReplyAfterCommit = true;
              }}
              byId['tv-pw-cur'].value = 'orig123';
              const pPw = byId['tv-pw-remove-btn'].onclick();
              await flush();
              modalOpts.onDismiss();
              let relOld;
              holdTotpStatus = () => new Promise((r) => {{ relOld = r; }});
              openTotpVaultModal();
              await flush();
              // Deliver 403 / dropped 200 first, fail ONLY the replacement GET, then release older GET
              holdTotpStatus = null;
              failNextTotpStatus = 1;
              relPw();
              try {{ await pPw; }} catch {{}}
              await flush();
              if (relOld) relOld();
              await flush();
              const onErrorPanel = {{
                hasInitRetry: findNodes(modalRoot, (n) => n.id === 'tv-init-retry-btn').length === 1,
                tabCount: findNodes(modalRoot, (n) => n.tag === 'button' && n.className?.includes('totp-tab')).length,
                rowCount: findNodes(modalRoot, (n) => n.className?.includes('totp-row')).length,
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
              }};
              // Clicking Retry recovers cleanly
              await byId['tv-init-retry-btn'].onclick();
              await flush();
              const afterRetry = {{
                tabCount: findNodes(modalRoot, (n) => n.tag === 'button' && n.className?.includes('totp-tab')).length,
                rowCount: findNodes(modalRoot, (n) => n.className?.includes('totp-row')).length,
                hasUnlock: findNodes(modalRoot, (n) => n.id === 'tv-unlock-pw').length > 0,
              }};
              console.log(JSON.stringify({{ onErrorPanel, afterRetry }}));
            }} else if (opts.scenario === 'slow_setup_refresh_coalesces_across_polls') {{
              openVaultOverlay();
              await flush();
              byId['vlt-open-2fa-btn'].onclick();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              const callsBefore = vaultStatusCalls;
              let relVaultStatus;
              holdVaultStatus = () => new Promise((r) => {{ relVaultStatus = r; }});
              byId['tv-pw-new'].value = 'totppwA';
              byId['tv-pw-conf'].value = 'totppwA';
              await byId['tv-pw-save-btn'].onclick();
              await flush();
              // Two 1s polls fire while GET /vault/status is still in flight
              await intervals[intervals.length - 1]();
              await intervals[intervals.length - 1]();
              await flush();
              const callsMid = vaultStatusCalls - callsBefore;
              relVaultStatus();
              await flush();
              console.log(JSON.stringify({{
                callsMid,
                callsAfter: vaultStatusCalls - callsBefore,
                hasCurTotp: findNodes(overlay, (n) => n.id === 'vlt-setup-cur-totp').length === 1,
                submitDisabled: byId['vlt-setup-submit'].disabled,
              }}));
            }}
            """
        )

    assert _run(
        {"scenario": "retry_held_prewrite_pending_keeps_unknown", "startEncrypted": True}
    ) == {
        "afterRetry": {
            "noticeUnknown": True,
            "noticeOn": False,
            "hasLockBtn": False,
            "hasRetryBtn": True,
            "markerKept": True,
        },
        "afterCommitted": {
            "noticeOff": True,
            "noticeUnknown": False,
            "hasLockBtn": False,
            "markerCleared": True,
        },
    }
    assert _run(
        {
            "scenario": "reload_unlock_before_commit_keeps_unknown",
            "startEncrypted": True,
            "startOpPending": True,
            "startOpState": "pending",
            "seedPendingOp": {"opId": "op_reload_1", "kind": "remove"},
        }
    ) == {
        "beforeFail": {
            "noticeUnknown": True,
            "noticeOn": False,
            "hasLockBtn": False,
            "hasRetryBtn": True,
            "sentOpHeader": "op_reload_1",
        },
        "afterFailedPolls": {
            "noticeUnknown": True,
            "noticeOn": False,
            "hasLockBtn": False,
        },
        "afterCommitted": {
            "noticeOff": True,
            "markerCleared": True,
        },
    }
    assert _run(
        {
            "scenario": "confirmed_rejected_recovers_security_and_setup",
            "startEncrypted": False,
            "startOpPending": False,
            "startOpState": "rejected",
            "seedPendingOp": {"opId": "op_rej_1", "kind": "set_first"},
        }
    ) == {
        "setupBody": {"master_password": "MasterPass!B"},
        "markerCleared": True,
    }
    assert _run(
        {
            "scenario": "setup_submit_held_prewrite_pending_waits_no_stale_post",
            "startEncrypted": False,
            "startOpPending": True,
            "startOpState": "pending",
            "seedPendingOp": {"opId": "op_set_wait", "kind": "set_first"},
        }
    ) == {
        "duringWait": {
            "staleSetupSent": 0,
            "waitShown": True,
            "draftKept": True,
            "hasCurTotp": False,
        },
        "afterRecheck": {
            "hasCurTotp": True,
            "draftKept": True,
        },
        "setupBody": {"master_password": "MasterPass!B", "current_totp_password": "totppwA"},
    }
    for mode in ("reject403", "dropped200"):
        res = _run(
            {
                "scenario": "failed_replacement_get_renders_init_retry_panel",
                "startEncrypted": True,
                "mode": mode,
            }
        )
        assert res["onErrorPanel"] == {
            "hasInitRetry": True,
            "tabCount": 0,
            "rowCount": 0,
            "hasLockBtn": False,
        }
        assert res["afterRetry"]["tabCount"] == 3
        assert res["afterRetry"]["rowCount"] == 2
        assert res["afterRetry"]["hasUnlock"] is False
    assert _run(
        {"scenario": "slow_setup_refresh_coalesces_across_polls", "startEncrypted": False}
    ) == {
        "callsMid": 1,
        "callsAfter": 1,
        "hasCurTotp": True,
        "submitDisabled": False,
    }


def test_r12_pre_reg_not_seen_cancel_and_setup_recheck_recovery():
    """Cover Codex §22 #1-#3 and Gatekeeper R11 P3 #1 deterministically."""
    start = PANEL.index('const TOTP_LOCK_MARKER_KEY = "foxprofile.totpLockUnresolved";')
    end = PANEL.index('$("vault-btn").onclick = openVaultOverlay;')
    combined_js = PANEL[start:end]

    def _run(opts: dict):
        return run_js(
            f"""
            const opts = {json.dumps(opts)};
            const memStorage = new Map();
            if (opts.seedPendingOp) {{
              memStorage.set('foxprofile.totpPwOpPending', JSON.stringify(opts.seedPendingOp));
            }}
            const sessionStorage = {{
              getItem: (k) => memStorage.has(k) ? memStorage.get(k) : null,
              setItem: (k, v) => memStorage.set(k, String(v)),
              removeItem: (k) => memStorage.delete(k),
            }};
            const byId = {{}};
            const pendingModals = new Set();
            const intervals = [];
            const timeouts = [];
            const mkEl = (tag, props = {{}}, ...kids) => {{
              const el = {{
                tag, value: props.value ?? '', checked: Boolean(props.checked),
                disabled: Boolean(props.disabled), className: props.class || '',
                style: {{ display: 'none' }}, dataset: {{}}, type: props.type || '',
                id: props.id || '', textContent: '', children: [], isConnected: false,
                classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains() {{ return false; }} }},
                addEventListener(ev, fn) {{ el['on' + ev] = fn; }},
                removeEventListener() {{}},
                focus() {{}},
                click() {{ return el.onclick?.({{ preventDefault() {{}} }}); }},
                querySelector() {{ return null; }},
                querySelectorAll() {{ return []; }},
                replaceChildren(...n) {{
                  el.children = n.flat().filter((x) => x !== null && x !== undefined && x !== false);
                  el.textContent = el.children.filter((x) => typeof x === 'string').join('');
                  const reg = (node) => {{
                    if (!node || typeof node !== 'object') return;
                    node.isConnected = true;
                    if (node.id) byId[node.id] = node;
                    if (Array.isArray(node.children)) node.children.forEach(reg);
                  }};
                  el.children.forEach(reg);
                }},
                append(...n) {{ el.children.push(...n.flat().filter(Boolean)); }},
              }};
              for (const [k, v] of Object.entries(props || {{}})) {{
                if (k.startsWith('on')) el[k] = v;
              }}
              if (el.id) byId[el.id] = el;
              el.replaceChildren(...kids);
              return el;
            }};
            const overlay = mkEl('div', {{ id: 'vault-overlay' }});
            const $ = (id) => id === 'vault-overlay' ? overlay : (byId[id] || null);
            const h = mkEl;
            const icon = () => mkEl('span');
            const field = (_lbl, input) => mkEl('label', {{}}, input);
            const t = (k) => k;
            const toast = () => {{}};
            const clearToast = () => {{}};
            const refresh = () => {{}};
            const clearInterval = () => {{}};
            const setInterval = (fn) => {{ intervals.push(fn); return intervals.length; }};
            const setTimeout = (fn) => {{ timeouts.push(fn); return timeouts.length; }};
            const clearTimeout = () => {{}};
            let modalOpts = null;
            let modalRoot = null;
            const modal = (builder, mOpts = {{}}) => {{ modalOpts = mOpts; modalRoot = builder(() => mOpts.onDismiss?.()); }};
            const findNodes = (root, pred, out = []) => {{
              if (!root || typeof root !== 'object') return out;
              if (pred(root)) out.push(root);
              for (const k of (root.children || [])) findNodes(k, pred, out);
              return out;
            }};
            const hasText = (root, txt) => findNodes(root, (n) => n.textContent === txt || (Array.isArray(n.children) && n.children.includes(txt))).length > 0;
            const window = {{ addEventListener() {{}} }};
            let serverEncrypted = Boolean(opts.startEncrypted);
            let serverLocked = Boolean(opts.startEncrypted);
            let serverOpPending = Boolean(opts.startOpPending);
            let serverOpState = opts.startOpState || null;
            let failVaultStatus = 0;
            let holdTotpStatus = null;
            let cancelCalls = 0;
            let setupBodies = [];
            let onCancel = null;
            const api = async (method, path, body, reqOpts = {{}}) => {{
              const hdrOp = reqOpts?.extraHeaders?.['X-Totp-Password-Op'] || null;
              if (method === 'POST' && path === '/totp/password/cancel') {{
                cancelCalls += 1;
                if (onCancel) return onCancel(hdrOp);
                serverOpPending = false;
                serverOpState = 'cancelled';
                return {{
                  encrypted: serverEncrypted, paired: false, corrupted: false,
                  locked: serverLocked, entry_count: 2, groups: [], unsynced_profiles: 0,
                  totp_password_op_pending: false, totp_password_op_state: 'cancelled',
                }};
              }}
              if (path === '/totp/status') {{
                if (holdTotpStatus) await holdTotpStatus(hdrOp);
                const snap = {{
                  encrypted: serverEncrypted, paired: false, corrupted: false,
                  locked: serverLocked, entry_count: 2, groups: [], unsynced_profiles: 0,
                  totp_password_op_pending: serverOpPending,
                }};
                if (hdrOp && serverOpState) snap.totp_password_op_state = serverOpState;
                return snap;
              }}
              if (path === '/vault/status') {{
                if (failVaultStatus > 0) {{ failVaultStatus -= 1; throw new Error('recheck failed'); }}
                return {{
                  initialized: false,
                  needs_setup: true,
                  setup_state: serverEncrypted ? 'state_b' : 'state_a',
                  encrypted: false,
                  paired: false,
                  locked: true,
                  corrupted: false,
                  totp_password_op_pending: serverOpPending,
                }};
              }}
              if (path.startsWith('/totp/entries')) {{
                return {{ entries: [], encrypted: serverEncrypted }};
              }}
              if (method === 'POST' && path === '/totp/unlock') {{
                serverLocked = false;
                return {{ locked: false }};
              }}
              if (method === 'POST' && path === '/totp/password') {{
                throw new Error('early disconnect');
              }}
              if (method === 'POST' && path === '/vault/setup') {{
                setupBodies.push(body || {{}});
                return {{ session_token: 'v-tok', paired: true, needs_setup: false, locked: false }};
              }}
              return {{}};
            }};
            {combined_js}
            const flush = async () => {{ for (let i = 0; i < 40; i++) await Promise.resolve(); }};
            renderVaultWorkspace = () => {{}};

            if (opts.scenario === 'pre_reg_not_seen_retry_keeps_unknown_until_cancel') {{
              openTotpVaultModal();
              await flush();
              byId['tv-unlock-pw'].value = 'orig123';
              findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              serverOpPending = false;
              serverOpState = 'not_seen';
              byId['tv-pw-cur'].value = 'orig123';
              await byId['tv-pw-remove-btn'].onclick();
              await flush();
              await byId['tv-sec-retry-btn'].onclick();
              await flush();
              const afterRetry = {{
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
                hasCancelBtn: findNodes(modalRoot, (n) => n.id === 'tv-sec-cancel-op-btn').length === 1,
                markerKept: memStorage.has('foxprofile.totpPwOpPending'),
              }};
              await byId['tv-sec-cancel-op-btn'].onclick();
              await flush();
              const afterCancel = {{
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                hasLockBtn: hasText(modalRoot, 'totp_lock'),
                markerCleared: !memStorage.has('foxprofile.totpPwOpPending'),
                cancelCalls,
              }};
              console.log(JSON.stringify({{ afterRetry, afterCancel }}));
            }} else if (opts.scenario === 'pre_reg_setup_not_seen_never_clears_or_sends_stale') {{
              openVaultOverlay();
              await flush();
              byId['vlt-setup-pw'].value = 'MasterPass!B';
              byId['vlt-setup-conf'].value = 'MasterPass!B';
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              const afterNotSeen = {{
                staleSetupSent: setupBodies.length,
                waitShown: hasText(overlay, 'vlt_setup_wait_totp'),
                hasCancelBtn: findNodes(overlay, (n) => n.id === 'vlt-setup-cancel-op-btn').length === 1,
                markerKept: memStorage.has('foxprofile.totpPwOpPending'),
                draftKept: byId['vlt-setup-pw'].value === 'MasterPass!B',
              }};
              // Clicking Submit again while still not_seen still refuses to send stale Setup POST
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              const afterSecondClick = {{ staleSetupSent: setupBodies.length }};
              if (opts.resolveBy === 'commit') {{
                serverEncrypted = true;
                serverOpPending = false;
                serverOpState = 'committed';
                await timeouts[timeouts.length - 1]();
                await flush();
                const hasCurTotp = findNodes(overlay, (n) => n.id === 'vlt-setup-cur-totp').length === 1;
                byId['vlt-setup-cur-totp'].value = 'totppwA';
                await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
                await flush();
                console.log(JSON.stringify({{ afterNotSeen, afterSecondClick, hasCurTotp, setupBody: setupBodies[0] }}));
              }} else {{
                await byId['vlt-setup-cancel-op-btn'].onclick();
                await flush();
                await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
                await flush();
                console.log(JSON.stringify({{ afterNotSeen, afterSecondClick, cancelCalls, setupBody: setupBodies[0], markerCleared: !memStorage.has('foxprofile.totpPwOpPending') }}));
              }}
            }} else if (opts.scenario === 'setup_recheck_error_recovery') {{
              openVaultOverlay();
              await flush();
              byId['vlt-setup-pw'].value = 'MasterPass!B';
              byId['vlt-setup-conf'].value = 'MasterPass!B';
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              // Server commits while automatic rechecks fail
              serverEncrypted = true;
              serverOpPending = false;
              serverOpState = 'committed';
              failVaultStatus = opts.failCount;
              await timeouts[timeouts.length - 1]();
              await flush();
              if (opts.failCount === 1) {{
                // 1st failure schedules 1 automatic retry
                await timeouts[timeouts.length - 1]();
                await flush();
                console.log(JSON.stringify({{
                  hasCurTotp: findNodes(overlay, (n) => n.id === 'vlt-setup-cur-totp').length === 1,
                  draftKept: byId['vlt-setup-pw'].value === 'MasterPass!B',
                  autoSubmitted: setupBodies.length,
                }}));
              }} else {{
                await timeouts[timeouts.length - 1]();
                await flush();
                const onErr = {{
                  errShown: hasText(overlay, 'vlt_setup_recheck_failed'),
                  hasRetryCheck: findNodes(overlay, (n) => n.id === 'vlt-setup-retry-check-btn').length === 1,
                  autoSubmitted: setupBodies.length,
                }};
                await byId['vlt-setup-retry-check-btn'].onclick();
                await flush();
                console.log(JSON.stringify({{
                  onErr,
                  afterClick: {{
                    hasCurTotp: findNodes(overlay, (n) => n.id === 'vlt-setup-cur-totp').length === 1,
                    draftKept: byId['vlt-setup-pw'].value === 'MasterPass!B',
                    autoSubmitted: setupBodies.length,
                  }},
                }}));
              }}
            }} else if (opts.scenario === 'refresh_second_get_stale_op_id_does_not_clear_newer_op') {{
              openVaultOverlay();
              await flush();
              let relGet;
              let holdOnce = true;
              holdTotpStatus = (hdrOp) => {{
                if (!holdOnce) {{
                  if (hdrOp === 'op_newer_2') serverOpState = 'not_seen';
                  return Promise.resolve();
                }}
                holdOnce = false;
                return new Promise((r) => {{ relGet = r; }});
              }};
              const pRef = vaultSetupGateHook.refreshFromServer();
              await flush();
              // Simulate a newer op2 replacing op1 while op1's follow-up GET is still in flight
              _setTotpPendingOp({{ opId: 'op_newer_2', kind: 'set_first' }});
              serverOpState = 'rejected';
              relGet();
              await pRef;
              await flush();
              console.log(JSON.stringify({{
                opStillNewer: totpPendingOp?.opId === 'op_newer_2',
                markerKept: memStorage.has('foxprofile.totpPwOpPending'),
              }}));
            }} else if (opts.scenario === 'setup_settled_rejected_clears_security_unknown') {{
              openVaultOverlay();
              await flush();
              // Simulate early disconnect settled as rejected by Setup overlay before opening 2FA modal
              const afterSetup = {{
                unknownFlag: totpStatusUnknown,
                uncertainKind: totpUncertainWriteKind,
                markerCleared: !memStorage.has('foxprofile.totpPwOpPending'),
              }};
              // Subsequent 2FA open sends headerless GET /totp/status and must NOT stick on unknown
              serverOpState = null;
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              const onSecurity = {{
                unknownFlag: totpStatusUnknown,
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                noticeOff: hasText(modalRoot, 'totp_sec_off'),
                hasSaveBtn: findNodes(modalRoot, (n) => n.id === 'tv-pw-save-btn').length === 1,
              }};
              console.log(JSON.stringify({{ afterSetup, onSecurity }}));
            }}
            """
        )

    assert _run(
        {
            "scenario": "pre_reg_not_seen_retry_keeps_unknown_until_cancel",
            "startEncrypted": True,
        }
    ) == {
        "afterRetry": {
            "noticeUnknown": True,
            "noticeOn": False,
            "hasLockBtn": False,
            "hasCancelBtn": True,
            "markerKept": True,
        },
        "afterCancel": {
            "noticeOn": True,
            "noticeUnknown": False,
            "hasLockBtn": True,
            "markerCleared": True,
            "cancelCalls": 1,
        },
    }
    assert _run(
        {
            "scenario": "pre_reg_setup_not_seen_never_clears_or_sends_stale",
            "startEncrypted": False,
            "startOpPending": False,
            "startOpState": "not_seen",
            "seedPendingOp": {"opId": "op_ns_setup", "kind": "set_first"},
            "resolveBy": "commit",
        }
    ) == {
        "afterNotSeen": {
            "staleSetupSent": 0,
            "waitShown": True,
            "hasCancelBtn": True,
            "markerKept": True,
            "draftKept": True,
        },
        "afterSecondClick": {"staleSetupSent": 0},
        "hasCurTotp": True,
        "setupBody": {"master_password": "MasterPass!B", "current_totp_password": "totppwA"},
    }
    assert _run(
        {
            "scenario": "pre_reg_setup_not_seen_never_clears_or_sends_stale",
            "startEncrypted": False,
            "startOpPending": False,
            "startOpState": "not_seen",
            "seedPendingOp": {"opId": "op_ns_cancel", "kind": "set_first"},
            "resolveBy": "cancel",
        }
    ) == {
        "afterNotSeen": {
            "staleSetupSent": 0,
            "waitShown": True,
            "hasCancelBtn": True,
            "markerKept": True,
            "draftKept": True,
        },
        "afterSecondClick": {"staleSetupSent": 0},
        "cancelCalls": 1,
        "setupBody": {"master_password": "MasterPass!B"},
        "markerCleared": True,
    }
    assert _run(
        {
            "scenario": "setup_recheck_error_recovery",
            "startEncrypted": False,
            "startOpPending": True,
            "startOpState": "pending",
            "seedPendingOp": {"opId": "op_rc_1", "kind": "set_first"},
            "failCount": 1,
        }
    ) == {"hasCurTotp": True, "draftKept": True, "autoSubmitted": 0}
    assert _run(
        {
            "scenario": "setup_recheck_error_recovery",
            "startEncrypted": False,
            "startOpPending": True,
            "startOpState": "pending",
            "seedPendingOp": {"opId": "op_rc_2", "kind": "set_first"},
            "failCount": 2,
        }
    ) == {
        "onErr": {"errShown": True, "hasRetryCheck": True, "autoSubmitted": 0},
        "afterClick": {"hasCurTotp": True, "draftKept": True, "autoSubmitted": 0},
    }
    assert _run(
        {
            "scenario": "refresh_second_get_stale_op_id_does_not_clear_newer_op",
            "startEncrypted": False,
            "startOpPending": False,
            "startOpState": "not_seen",
            "seedPendingOp": {"opId": "op_older_1", "kind": "set_first"},
        }
    ) == {"opStillNewer": True, "markerKept": True}
    assert _run(
        {
            "scenario": "setup_settled_rejected_clears_security_unknown",
            "startEncrypted": False,
            "startOpPending": False,
            "startOpState": "rejected",
            "seedPendingOp": {"opId": "op_rej_setup_first", "kind": "set_first"},
        }
    ) == {
        "afterSetup": {"unknownFlag": False, "uncertainKind": None, "markerCleared": True},
        "onSecurity": {
            "unknownFlag": False,
            "noticeUnknown": False,
            "noticeOff": True,
            "hasSaveBtn": True,
        },
    }


def test_r13_cross_dialog_sync_two_writes_and_cancel_races():
    start = PANEL.index('const TOTP_LOCK_MARKER_KEY = "foxprofile.totpLockUnresolved";')
    end = PANEL.index('$("vault-btn").onclick = openVaultOverlay;')
    combined_js = PANEL[start:end]

    def _run(opts):
        return run_js(
            f"""
            const memStorage = new Map();
            const sessionStorage = {{
              getItem: (k) => memStorage.has(k) ? memStorage.get(k) : null,
              setItem: (k, v) => memStorage.set(k, String(v)),
              removeItem: (k) => memStorage.delete(k),
            }};
            const opts = {json.dumps(opts)};
            if (opts.seedPendingOp) {{
              memStorage.set('foxprofile.totpPwOpPending', JSON.stringify(opts.seedPendingOp));
            }}
            const byId = {{}};
            function makeEl(tag, props = {{}}, ...children) {{
              const el = {{
                tag,
                className: props.class || props.className || '',
                id: props.id || '',
                value: props.value !== undefined ? String(props.value) : '',
                checked: !!props.checked,
                disabled: !!props.disabled,
                type: props.type || '',
                style: {{ display: '' }},
                dataset: {{}},
                textContent: '',
                isConnected: true,
                children: [],
                listeners: {{}},
                classList: {{
                  add(c) {{ if (!el.className.split(/\\s+/).includes(c)) el.className = (el.className + ' ' + c).trim(); }},
                  remove(c) {{ el.className = el.className.split(/\\s+/).filter((x) => x !== c).join(' '); }},
                  toggle(c, force) {{
                    const has = el.className.split(/\\s+/).includes(c);
                    const next = force === undefined ? !has : !!force;
                    if (next) this.add(c); else this.remove(c);
                  }},
                }},
                addEventListener(ev, fn) {{ (el.listeners[ev] ||= []).push(fn); }},
                focus() {{}},
                click() {{ if (this.onclick) return this.onclick({{ preventDefault() {{}} }}); }},
                appendChild(c) {{ if (c) this.children.push(c); return c; }},
                replaceChildren(...cs) {{
                  this.children = cs.filter((c) => c !== null && c !== undefined && c !== false);
                  this.textContent = '';
                  for (const c of this.children) {{
                    if (typeof c === 'string') this.textContent += c;
                  }}
                }},
                querySelector() {{ return null; }},
                querySelectorAll() {{ return []; }},
              }};
              for (const [k, v] of Object.entries(props)) {{
                if (k.startsWith('on') && typeof v === 'function') el[k] = v;
              }}
              el.replaceChildren(...children.flat());
              if (el.id) byId[el.id] = el;
              return el;
            }}
            function findNodes(root, pred, out = []) {{
              if (!root || typeof root !== 'object') return out;
              if (pred(root)) out.push(root);
              for (const c of root.children || []) findNodes(c, pred, out);
              return out;
            }}
            function hasText(root, needle) {{
              if (!root) return false;
              if (typeof root === 'string') return root.includes(needle);
              if ((root.textContent || '').includes(needle)) return true;
              return (root.children || []).some((c) => hasText(c, needle));
            }}
            const overlay = makeEl('div', {{ id: 'vault-overlay' }});
            byId['vault-overlay'] = overlay;
            const $ = (id) => id === 'vault-overlay' ? overlay : (byId[id] || null);
            const h = makeEl;
            const icon = () => makeEl('span');
            const field = (lbl, inp) => makeEl('label', {{}}, lbl, inp);
            const t = (k) => k;
            const enc = encodeURIComponent;
            const refresh = () => {{}};
            const toast = () => {{}};
            const clearToast = () => {{}};
            const confirmModal = async () => true;
            const profiles = [];
            const pendingModals = new Set();
            const timeouts = [];
            const setTimeout = (fn) => {{ timeouts.push(fn); return timeouts.length; }};
            const clearTimeout = () => {{}};
            const setInterval = () => 1;
            const clearInterval = () => {{}};
            const window = {{ addEventListener() {{}}, removeEventListener() {{}} }};
            const document = {{ activeElement: null, body: {{ appendChild() {{}}, classList: {{ add() {{}}, remove() {{}} }} }}, addEventListener() {{}}, removeEventListener() {{}} }};
            const navigator = {{ clipboard: {{ writeText: async () => {{}} }} }};
            let serverEncrypted = !!opts.startEncrypted;
            let serverOpPending = !!opts.startOpPending;
            let serverOpState = opts.startOpState ?? null;
            let failTotpStatus = 0;
            let cancelCalls = 0;
            let vaultStatusCalls = 0;
            let totpPostCalls = 0;
            let setupBodies = [];
            let holdTotpStatus = null;
            let holdVaultStatus = null;
            let holdTotpPost = null;
            let dropNextTotpPost = false;
            let releaseCancel;
            let modalRoot = null;
            const modal = (builder, mOpts = {{}}) => {{ modalRoot = builder(() => mOpts.onDismiss?.()); }};
            const api = async (method, path, body, reqOpts = {{}}) => {{
              const hdrOp = reqOpts?.extraHeaders?.['X-Totp-Password-Op'] || null;
              if (method === 'GET' && path === '/vault/status') {{
                vaultStatusCalls++;
                if (holdVaultStatus) await holdVaultStatus(vaultStatusCalls);
                return {{
                  initialized: false,
                  needs_setup: true,
                  setup_state: serverEncrypted ? 'state_b' : 'state_a',
                  encrypted: false,
                  paired: false,
                  locked: true,
                  corrupted: false,
                  totp_password_op_pending: serverOpPending,
                }};
              }}
              if (method === 'POST' && path === '/vault/setup') {{
                setupBodies.push(body);
                return {{ session_token: 'tok-ok', paired: true, needs_setup: false, locked: false }};
              }}
              if (method === 'GET' && path === '/totp/status') {{
                if (holdTotpStatus) await holdTotpStatus(hdrOp);
                if (failTotpStatus > 0) {{ failTotpStatus--; throw Object.assign(new Error('net'), {{ status: 0 }}); }}
                const out = {{
                  encrypted: serverEncrypted,
                  locked: false,
                  paired: false,
                  corrupted: false,
                  entry_count: 1,
                  groups: [],
                  unsynced_profiles: 0,
                  totp_password_op_pending: serverOpPending,
                }};
                if (hdrOp) out.totp_password_op_state = serverOpState ?? 'not_seen';
                return out;
              }}
              if (method === 'GET' && path.startsWith('/totp/entries')) {{
                if (failTotpStatus > 0) {{ throw Object.assign(new Error('net'), {{ status: 0 }}); }}
                return {{ encrypted: serverEncrypted, entries: [], running_profiles: [], groups: [], unsynced_profiles: 0 }};
              }}
              if (method === 'POST' && path === '/totp/password/cancel') {{
                cancelCalls++;
                if (opts.holdCancel) await new Promise((resolve) => {{ releaseCancel = resolve; }});
                serverOpPending = false;
                serverOpState = opts.outcome || 'cancelled';
                return {{
                  encrypted: serverEncrypted,
                  locked: false,
                  paired: false,
                  corrupted: false,
                  entry_count: 1,
                  groups: [],
                  unsynced_profiles: 0,
                  totp_password_op_pending: false,
                  totp_password_op_state: serverOpState,
                }};
              }}
              if (method === 'POST' && path === '/totp/password') {{
                totpPostCalls++;
                if (holdTotpPost) await holdTotpPost(body, totpPostCalls);
                if (dropNextTotpPost) {{
                  dropNextTotpPost = false;
                  throw Object.assign(new Error('drop'), {{ status: 0 }});
                }}
                serverEncrypted = !body.remove;
                serverOpPending = false;
                serverOpState = 'committed';
                return {{
                  encrypted: serverEncrypted,
                  locked: false,
                  paired: false,
                  corrupted: false,
                  entry_count: 1,
                  groups: [],
                  unsynced_profiles: 0,
                  totp_password_op_pending: false,
                  totp_password_op_state: 'committed',
                }};
              }}
              return {{}};
            }};
            const flush = async (n = 8) => {{ for (let i = 0; i < n; i++) await Promise.resolve(); }};
            {combined_js}

            if (opts.scenario === 'change_before_setup_catches_up') {{
              openVaultOverlay();
              await flush();
              let releaseFirst;
              holdVaultStatus = () => new Promise(resolve => {{ releaseFirst = resolve; }});
              await submitTotpPassword({{ new_password: 'first-2fa' }});
              const before = vaultSetupGateHook.isStateB();
              holdVaultStatus = null;
              await submitTotpPassword({{ current_password: 'first-2fa', new_password: 'second-2fa' }});
              await flush();
              releaseFirst();
              await flush();
              console.log(JSON.stringify({{
                before, after: vaultSetupGateHook.isStateB(), totpPostCalls,
                result: hasText(overlay, 'totp_change_committed'),
                hint: hasText(overlay, 'vlt_setup_b_hint'),
              }}));
            }} else if (opts.scenario === 'change') {{
              openVaultOverlay();
              await flush();
              const cur = byId['vlt-setup-cur-totp'];
              cur.value = 'old-2fa';
              byId['vlt-setup-pw'].value = byId['vlt-setup-conf'].value = 'vault-draft';
              const submit = () => byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              totpStandaloneDocAuthed = true;
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, n => n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              const fields = ['tv-pw-cur', 'tv-pw-new', 'tv-pw-conf'].map(id => byId[id]);
              fields[0].value = 'old-2fa';
              fields[1].value = fields[2].value = 'new-2fa';
              dropNextTotpPost = opts.via !== 'save';
              await byId['tv-pw-save-btn'].onclick();
              await flush(20);
              let disabled = false;
              if (opts.via === 'security') {{
                const cancel = byId['tv-sec-cancel-op-btn'].onclick();
                totpLockActiveModal.syncLockState({{ checkStatus: true }});
                await flush();
                disabled = byId['tv-sec-cancel-op-btn'].disabled;
                byId['tv-sec-cancel-op-btn'].onclick();
                releaseCancel();
                if (cancelCalls === 1) await cancel;
              }} else if (opts.via === 'setup') {{
                await submit();
                await byId['vlt-setup-cancel-op-btn'].onclick();
              }} else if (opts.via === 'poll') {{
                serverOpState = opts.outcome;
                totpLockActiveModal.syncLockState({{ checkStatus: true }});
              }} else if (opts.via === 'recheck') {{
                serverOpState = opts.outcome;
                cur.value = 'new-2fa';
                cur.oninput();
                await vaultSetupGateHook.refreshFromServer();
              }}
              await flush(20);
              const key = 'totp_change_' + opts.outcome;
              const result = {{
                cancelCalls, disabled,
                security: hasText(modalRoot, key),
                setup: hasText(overlay, key),
                fields: fields.map(el => !!el.value),
                current: cur.value === 'old-2fa' ? 'old' : cur.value === 'new-2fa' ? 'new' : cur.value ? 'other' : 'empty',
                draft: ['vlt-setup-pw', 'vlt-setup-conf'].every(id => byId[id].value === 'vault-draft'),
              }};
              await submit();
              result.posts = setupBodies.length;
              console.log(JSON.stringify(result));
            }} else if (opts.scenario === 'f1a_held_not_seen_after_setup_remove') {{
              totpStandaloneDocAuthed = true;
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              // Hold an automatic not_seen status read before Setup settles Remove
              let relHeld;
              holdTotpStatus = () => new Promise((r) => {{ relHeld = r; }});
              const pOld = totpLockActiveModal.syncLockState({{ checkStatus: true }});
              await flush();
              // Now Remove finishes on server and Setup settles it
              holdTotpStatus = null;
              serverEncrypted = false;
              serverOpPending = false;
              serverOpState = 'committed';
              failTotpStatus = 99;
              openVaultOverlay();
              await flush();
              // Deliver stale held not_seen reply -> must be discarded
              relHeld();
              await pOld;
              await flush();
              const afterStale = {{
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                hasRemoveBtn: findNodes(modalRoot, (n) => n.id === 'tv-pw-remove-btn').length === 1,
                hasRetryBtn: findNodes(modalRoot, (n) => n.id === 'tv-sec-retry-btn').length === 1,
              }};
              // Next good read recovers plaintext
              failTotpStatus = 0;
              byId['tv-sec-retry-btn'].onclick();
              await flush();
              const afterGood = {{
                noticeOff: hasText(modalRoot, 'totp_sec_off'),
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                hasSaveBtn: findNodes(modalRoot, (n) => n.id === 'tv-pw-save-btn').length === 1,
              }};
              console.log(JSON.stringify({{ afterStale, afterGood }}));
            }} else if (opts.scenario === 'f1b_add_to_security_after_setup_with_failed_reads') {{
              totpStandaloneDocAuthed = !!opts.startEncrypted;
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_add')[0].onclick();
              await flush();
              serverEncrypted = opts.targetEncrypted;
              serverOpPending = false;
              serverOpState = 'committed';
              failTotpStatus = 99;
              openVaultOverlay();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              console.log(JSON.stringify({{
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                noticeOff: hasText(modalRoot, 'totp_sec_off'),
                hasRetryBtn: findNodes(modalRoot, (n) => n.id === 'tv-sec-retry-btn').length === 1,
              }}));
            }} else if (opts.scenario === 'f1c_normal_remove_200_survives_failed_followups') {{
              totpStandaloneDocAuthed = true;
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              openVaultOverlay();
              await flush();
              failTotpStatus = 99;
              byId['tv-pw-cur'].value = 'oldpw';
              await byId['tv-pw-remove-btn'].onclick();
              await flush();
              console.log(JSON.stringify({{
                noticeOff: hasText(modalRoot, 'totp_sec_off'),
                noticeOn: hasText(modalRoot, 'totp_sec_on'),
                noticeUnknown: hasText(modalRoot, 'totp_sec_unknown'),
                hasCurInput: findNodes(modalRoot, (n) => n.id === 'tv-pw-cur').length === 1,
              }}));
            }} else if (opts.scenario === 'f2_two_writes_delayed_first_setup_reply') {{
              openVaultOverlay();
              await flush();
              // Write #1 succeeds, but Setup's vault/status refresh is delayed
              let relVs;
              holdVaultStatus = (n) => (n === 2 ? new Promise((r) => {{ relVs = r; }}) : Promise.resolve());
              serverEncrypted = opts.firstEncrypted;
              serverOpPending = false;
              serverOpState = 'committed';
              const p1 = vaultSetupGateHook.refreshFromServer();
              await flush();
              // Write #2 starts and disconnects before registration (not_seen)
              _setTotpPendingOp({{ opId: 'op_second_ns', kind: opts.secondKind }});
              totpStatusUnknown = true;
              totpUncertainWriteKind = opts.secondKind;
              vaultSetupAmbiguous = true;
              serverOpPending = false;
              serverOpState = 'not_seen';
              holdVaultStatus = null;
              relVs();
              await p1;
              await flush();
              const afterFirstCatchup = {{
                formIsStateB: vaultSetupGateHook.isStateB(),
                markerKept: totpPendingOp?.opId === 'op_second_ns',
              }};
              // Clicking Setup submit reads state matching Write #1, MUST keep Write #2 marker & offer Cancel!
              byId['vlt-setup-pw'].value = 'MasterPass!2';
              byId['vlt-setup-conf'].value = 'MasterPass!2';
              if (byId['vlt-setup-cur-totp']) byId['vlt-setup-cur-totp'].value = 'totp1';
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              const afterSubmitAttempt = {{
                staleSetupSent: setupBodies.length,
                markerKept: totpPendingOp?.opId === 'op_second_ns',
                hasCancelBtn: findNodes(overlay, (n) => n.id === 'vlt-setup-cancel-op-btn').length === 1,
                waitShown: hasText(overlay, 'vlt_setup_wait_totp'),
              }};
              // Now Write #2 finishes on server -> Setup catches up & clears marker
              serverEncrypted = opts.secondEncrypted;
              serverOpState = 'committed';
              await vaultSetupGateHook.refreshFromServer();
              await flush();
              console.log(JSON.stringify({{
                afterFirstCatchup,
                afterSubmitAttempt,
                finalStateB: vaultSetupGateHook.isStateB(),
                finalMarkerCleared: !memStorage.has('foxprofile.totpPwOpPending'),
              }}));
            }} else if (opts.scenario === 'f3_setup_cancel_during_slow_recheck') {{
              openVaultOverlay();
              await flush();
              // First submit discovers not_seen and renders Cancel button
              byId['vlt-setup-pw'].value = 'MasterPass!3';
              byId['vlt-setup-conf'].value = 'MasterPass!3';
              if (byId['vlt-setup-cur-totp']) byId['vlt-setup-cur-totp'].value = 'totp3';
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              let relSlowVs;
              let holdOne = true;
              holdVaultStatus = () => {{
                if (!holdOne) return Promise.resolve();
                holdOne = false;
                return new Promise((r) => {{ relSlowVs = r; }});
              }};
              const pSlow = timeouts[timeouts.length - 1]();
              await flush();
              const btn = byId['vlt-setup-cancel-op-btn'];
              const btnEnabledDuringCheck = btn && !btn.disabled;
              await btn.onclick();
              await flush();
              const cancelsSent = cancelCalls;
              holdVaultStatus = null;
              if (relSlowVs) relSlowVs();
              await pSlow;
              await flush();
              console.log(JSON.stringify({{
                btnEnabledDuringCheck,
                cancelsSent,
                markerCleared: !memStorage.has('foxprofile.totpPwOpPending'),
                waitCleared: !hasText(overlay, 'vlt_setup_wait_totp'),
              }}));
            }} else if (opts.scenario === 'f4_security_cancel_clears_setup_wait_preserves_errors') {{
              openVaultOverlay();
              await flush();
              byId['vlt-setup-pw'].value = 'MasterPass!4';
              byId['vlt-setup-conf'].value = 'MasterPass!4';
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              const waitShownBefore = hasText(overlay, 'vlt_setup_wait_totp');
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.className?.includes('totp-tab') && n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              await byId['tv-sec-cancel-op-btn'].onclick();
              await flush();
              const afterSecCancel = {{
                waitShownBefore,
                waitCleared: !hasText(overlay, 'vlt_setup_wait_totp'),
                hintShown: hasText(overlay, 'vlt_setup_a_hint'),
                hasCancelBtn: findNodes(overlay, (n) => n.id === 'vlt-setup-cancel-op-btn').length === 1,
                draftKept: byId['vlt-setup-pw'].value === 'MasterPass!4',
                autoSubmitted: setupBodies.length,
              }};
              // Unrelated validation error MUST NOT be clobbered by background refresh
              byId['vlt-setup-pw'].value = '123';
              await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
              await flush();
              await vaultSetupGateHook.refreshFromServer();
              await flush();
              console.log(JSON.stringify({{
                afterSecCancel,
                shortErrKept: hasText(overlay, 'vlt_setup_short'),
              }}));
            }}
            """
        )

    assert _run(
        {
            "scenario": "f1a_held_not_seen_after_setup_remove",
            "startEncrypted": True,
            "startOpPending": False,
            "startOpState": "not_seen",
            "seedPendingOp": {"opId": "op_f1a_rm", "kind": "remove"},
        }
    ) == {
        "afterStale": {
            "noticeUnknown": True,
            "noticeOn": False,
            "hasRemoveBtn": False,
            "hasRetryBtn": True,
        },
        "afterGood": {"noticeOff": True, "noticeUnknown": False, "hasSaveBtn": True},
    }
    assert _run(
        {
            "scenario": "f1b_add_to_security_after_setup_with_failed_reads",
            "startEncrypted": True,
            "targetEncrypted": False,
            "startOpPending": False,
            "startOpState": "not_seen",
            "seedPendingOp": {"opId": "op_f1b_rm", "kind": "remove"},
        }
    ) == {"noticeUnknown": True, "noticeOn": False, "noticeOff": False, "hasRetryBtn": True}
    assert _run(
        {
            "scenario": "f1b_add_to_security_after_setup_with_failed_reads",
            "startEncrypted": False,
            "targetEncrypted": True,
            "startOpPending": False,
            "startOpState": "not_seen",
            "seedPendingOp": {"opId": "op_f1b_sf", "kind": "set_first"},
        }
    ) == {"noticeUnknown": True, "noticeOn": False, "noticeOff": False, "hasRetryBtn": True}
    assert _run(
        {
            "scenario": "f1c_normal_remove_200_survives_failed_followups",
            "startEncrypted": True,
        }
    ) == {"noticeOff": True, "noticeOn": False, "noticeUnknown": False, "hasCurInput": False}
    assert _run(
        {
            "scenario": "f2_two_writes_delayed_first_setup_reply",
            "startEncrypted": False,
            "firstEncrypted": True,
            "secondKind": "remove",
            "secondEncrypted": False,
        }
    ) == {
        "afterFirstCatchup": {"formIsStateB": True, "markerKept": True},
        "afterSubmitAttempt": {
            "staleSetupSent": 0,
            "markerKept": True,
            "hasCancelBtn": True,
            "waitShown": True,
        },
        "finalStateB": False,
        "finalMarkerCleared": True,
    }
    assert _run(
        {
            "scenario": "f2_two_writes_delayed_first_setup_reply",
            "startEncrypted": True,
            "firstEncrypted": False,
            "secondKind": "set_first",
            "secondEncrypted": True,
        }
    ) == {
        "afterFirstCatchup": {"formIsStateB": False, "markerKept": True},
        "afterSubmitAttempt": {
            "staleSetupSent": 0,
            "markerKept": True,
            "hasCancelBtn": True,
            "waitShown": True,
        },
        "finalStateB": True,
        "finalMarkerCleared": True,
    }
    assert _run(
        {
            "scenario": "f3_setup_cancel_during_slow_recheck",
            "startEncrypted": True,
            "startOpPending": False,
            "startOpState": "not_seen",
            "seedPendingOp": {"opId": "op_f3_rm", "kind": "remove"},
        }
    ) == {
        "btnEnabledDuringCheck": True,
        "cancelsSent": 1,
        "markerCleared": True,
        "waitCleared": True,
    }
    assert _run(
        {
            "scenario": "f3_setup_cancel_during_slow_recheck",
            "startEncrypted": False,
            "startOpPending": False,
            "startOpState": "not_seen",
            "seedPendingOp": {"opId": "op_f3_sf", "kind": "set_first"},
        }
    ) == {
        "btnEnabledDuringCheck": True,
        "cancelsSent": 1,
        "markerCleared": True,
        "waitCleared": True,
    }
    assert _run(
        {
            "scenario": "f4_security_cancel_clears_setup_wait_preserves_errors",
            "startEncrypted": False,
            "startOpPending": False,
            "startOpState": "not_seen",
            "seedPendingOp": {"opId": "op_f4_sf", "kind": "set_first"},
        }
    ) == {
        "afterSecCancel": {
            "waitShownBefore": True,
            "waitCleared": True,
            "hintShown": True,
            "hasCancelBtn": False,
            "draftKept": True,
            "autoSubmitted": 0,
        },
        "shortErrKept": True,
    }

    assert _run({"scenario": "change_before_setup_catches_up"}) == {
        "before": False,
        "after": True,
        "totpPostCalls": 2,
        "result": True,
        "hint": True,
    }
    for via in ("save", "security", "setup", "poll", "recheck"):
        for outcome in ("committed", "cancelled", "rejected"):
            if via == "save" and outcome != "committed":
                continue
            committed = outcome == "committed"
            current = "new" if via == "recheck" else "empty" if committed else "old"
            assert _run(
                {
                    "scenario": "change",
                    "via": via,
                    "outcome": outcome,
                    "startEncrypted": True,
                    "holdCancel": via == "security",
                }
            ) == {
                "cancelCalls": int(via in ("security", "setup")),
                "disabled": via == "security",
                "security": True,
                "setup": True,
                "fields": [not committed] * 3,
                "current": current,
                "draft": True,
                "posts": int(current != "empty"),
            }, (via, outcome)


def test_vault_clipboard_native_bridge_and_fallback_races():
    block = _extract_vault_block()
    result = run_js(
        f"""
        let nativeClip = null;
        let nativeSupported = true;
        let failNextNative = false;
        let holdNativeWrite = null;
        let holdNativeClear = null;
        let webClip = '';
        const toasts = [];
        const timers = [];
        const navigator = {{
          clipboard: {{
            readText: async () => {{ throw new Error('NotAllowedError'); }},
            writeText: async (v) => {{ webClip = v; }},
          }},
        }};
        const copyText = async (v) => {{ webClip = v; return true; }};
        const toast = (m) => toasts.push(m);
        const t = (k) => k;
        const $ = () => null;
        const setTimeout = (fn) => {{ timers.push(fn); return timers.length; }};
        const clearTimeout = () => {{}};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const api = async () => ({{}});
        const window = {{
          addEventListener() {{}},
          pywebview: {{
            api: {{
              clipboard_write: (v) => {{
                if (!nativeSupported) return Promise.resolve({{ supported: false, ok: false }});
                if (failNextNative) return Promise.resolve({{ supported: true, ok: false }});
                if (holdNativeWrite) return holdNativeWrite(v);
                nativeClip = v;
                return Promise.resolve({{ supported: true, ok: true }});
              }},
              clipboard_clear_if_matches: (exp) => {{
                if (!nativeSupported) return Promise.resolve({{ supported: false, ok: false, cleared: false }});
                if (holdNativeClear) return holdNativeClear(exp);
                const cleared = nativeClip === exp;
                if (cleared) nativeClip = null;
                return Promise.resolve({{ supported: true, ok: true, cleared }});
              }},
            }},
          }},
        }};
        {block}

        // 1. Even with navigator.clipboard.readText throwing NotAllowedError, native bridge clears A
        await copyVaultSecret('A', 'pw');
        const wroteA = nativeClip === 'A';
        await timers.pop()();
        const clearedA = nativeClip === null && toasts.includes('vlt_clip_cleared');

        // 2. External clipboard text preserved
        await copyVaultSecret('A', 'pw');
        nativeClip = 'OUTSIDE';
        await timers.pop()();
        const preservedOutside = nativeClip === 'OUTSIDE';

        // 3. Failed write B keeps A's timer & clears A
        nativeClip = null;
        await copyVaultSecret('A', 'pw');
        const timerA = timers.pop();
        failNextNative = true;
        const bOk = await copyVaultSecret('B', 'pw');
        failNextNative = false;
        const keptA = vaultLastCopiedSecret === 'A' && nativeClip === 'A';
        await timerA();
        const clearedAAfterFailedB = nativeClip === null;

        // 4. Late write C after Lock immediately cleared via native bridge
        let finishC;
        holdNativeWrite = (v) => new Promise((res) => {{ finishC = () => {{ nativeClip = v; res({{ supported: true, ok: true }}); }}; }});
        const pC = copyVaultSecret('C', 'pw');
        holdNativeWrite = null;
        enterVaultLockedState(null);
        finishC();
        await pC;
        const lateCCleared = nativeClip === null;

        // 5. Repeated teardown keeps in-flight native clear alive
        await copyVaultSecret('D', 'pw');
        let finishClear;
        holdNativeClear = (exp) => new Promise((res) => {{
          finishClear = () => {{
            const cleared = nativeClip === exp;
            if (cleared) nativeClip = null;
            res({{ supported: true, ok: true, cleared }});
          }};
        }});
        const lock1 = clearVaultClipboardIfMatches({{ teardown: true }});
        await clearVaultClipboardIfMatches({{ teardown: true }});
        finishClear();
        await lock1;
        holdNativeClear = null;
        const clearedAfterRepeatTeardown = nativeClip === null;

        // 6. Unsupported native bridge falls back to copyText / navigator.clipboard
        nativeSupported = false;
        const fbOk = await copyVaultSecret('E', 'pw');
        const fellBackToWeb = fbOk && webClip === 'E' && vaultLastCopiedNative === false;

        console.log(JSON.stringify({{
          wroteA, clearedA, preservedOutside, bOk, keptA,
          clearedAAfterFailedB, lateCCleared, clearedAfterRepeatTeardown, fellBackToWeb,
        }}));
        """
    )
    assert result == {
        "wroteA": True,
        "clearedA": True,
        "preservedOutside": True,
        "bOk": False,
        "keptA": True,
        "clearedAAfterFailedB": True,
        "lateCCleared": True,
        "clearedAfterRepeatTeardown": True,
        "fellBackToWeb": True,
    }


def _r15_combined_js() -> str:
    start = PANEL.index('const TOTP_LOCK_MARKER_KEY = "foxprofile.totpLockUnresolved";')
    end = PANEL.index('$("vault-btn").onclick = openVaultOverlay;')
    return PANEL[start:end]


def _r15_dom_preamble(opts: dict) -> str:
    return f"""
            const memStorage = new Map();
            const sessionStorage = {{
              getItem: (k) => memStorage.has(k) ? memStorage.get(k) : null,
              setItem: (k, v) => memStorage.set(k, String(v)),
              removeItem: (k) => memStorage.delete(k),
            }};
            const opts = {json.dumps(opts)};
            if (opts.seedPendingOp) {{
              memStorage.set('foxprofile.totpPwOpPending', JSON.stringify(opts.seedPendingOp));
            }}
            const byId = {{}};
            const toasts = [];
            function makeEl(tag, props = {{}}, ...children) {{
              const el = {{
                tag,
                className: props.class || props.className || '',
                id: props.id || '',
                value: props.value !== undefined ? String(props.value) : '',
                checked: !!props.checked,
                disabled: !!props.disabled,
                type: props.type || '',
                style: {{ display: '' }},
                dataset: {{}},
                textContent: '',
                isConnected: true,
                children: [],
                listeners: {{}},
                classList: {{
                  add(c) {{ if (!el.className.split(/\\s+/).includes(c)) el.className = (el.className + ' ' + c).trim(); }},
                  remove(c) {{ el.className = el.className.split(/\\s+/).filter((x) => x !== c).join(' '); }},
                  toggle(c, force) {{
                    const has = el.className.split(/\\s+/).includes(c);
                    const next = force === undefined ? !has : !!force;
                    if (next) this.add(c); else this.remove(c);
                  }},
                }},
                addEventListener(ev, fn) {{ (el.listeners[ev] ||= []).push(fn); }},
                focus() {{}},
                click() {{ if (this.onclick) return this.onclick({{ preventDefault() {{}} }}); }},
                appendChild(c) {{ if (c) this.children.push(c); return c; }},
                replaceChildren(...cs) {{
                  this.children = cs.filter((c) => c !== null && c !== undefined && c !== false);
                  this.textContent = '';
                  for (const c of this.children) {{
                    if (typeof c === 'string') this.textContent += c;
                  }}
                }},
                querySelector() {{ return null; }},
                querySelectorAll() {{ return []; }},
              }};
              for (const [k, v] of Object.entries(props)) {{
                if (k.startsWith('on') && typeof v === 'function') el[k] = v;
              }}
              el.replaceChildren(...children.flat());
              if (el.id) byId[el.id] = el;
              return el;
            }}
            function findNodes(root, pred, out = []) {{
              if (!root || typeof root !== 'object') return out;
              if (pred(root)) out.push(root);
              for (const c of root.children || []) findNodes(c, pred, out);
              return out;
            }}
            function hasText(root, needle) {{
              if (!root) return false;
              if (typeof root === 'string') return root.includes(needle);
              if ((root.textContent || '').includes(needle)) return true;
              return (root.children || []).some((c) => hasText(c, needle));
            }}
            const overlay = makeEl('div', {{ id: 'vault-overlay' }});
            byId['vault-overlay'] = overlay;
            const $ = (id) => id === 'vault-overlay' ? overlay : (byId[id] || null);
            const h = makeEl;
            const icon = () => makeEl('span');
            const field = (lbl, inp) => makeEl('label', {{}}, lbl, inp);
            const t = (k) => k;
            const enc = encodeURIComponent;
            const refresh = () => {{}};
            const toast = (m, isErr = false) => toasts.push({{ m, isErr }});
            const clearToast = () => {{}};
            const profiles = [];
            const pendingModals = new Set();
            const timeouts = [];
            const setTimeout = (fn, ms = 0) => {{ fn._ms = ms; timeouts.push(fn); return timeouts.length; }};
            const clearTimeout = () => {{}};
            const setInterval = () => 1;
            const clearInterval = () => {{}};
            const document = {{ activeElement: null, body: {{ appendChild() {{}}, classList: {{ add() {{}}, remove() {{}} }} }}, addEventListener() {{}}, removeEventListener() {{}} }};
            let modalRoot = null;
            let modalOpts = {{}};
            const modal = (builder, mOpts = {{}}) => {{
              modalOpts = mOpts;
              modalRoot = builder(() => {{
                mOpts.onClose?.();
                mOpts.onDismiss?.();
              }});
            }};
            const closeAllModals = () => {{
              if (modalOpts.onClose) modalOpts.onClose();
              if (modalOpts.onDismiss) modalOpts.onDismiss();
              modalRoot = null;
              modalOpts = {{}};
            }};
            const flush = async (n = 16) => {{ for (let i = 0; i < n; i++) await Promise.resolve(); }};
    """


def test_r15_totp_modal_copy_uses_vault_clipboard_and_clears_on_lock():
    combined_js = _r15_combined_js()
    result = run_js(
        f"""
        {_r15_dom_preamble({})}
        let nativeClip = null;
        let nativeWrites = 0;
        let nativeClears = 0;
        let failWrite = false;
        let webWrites = 0;
        const copyText = async () => {{ webWrites++; return true; }};
        const navigator = {{
          clipboard: {{
            readText: async () => {{ throw new Error('NotAllowedError'); }},
            writeText: async () => {{ webWrites++; }},
          }},
        }};
        const window = {{
          addEventListener() {{}},
          pywebview: {{
            api: {{
              clipboard_write: async (v) => {{
                nativeWrites++;
                if (failWrite) return {{ supported: true, ok: false }};
                nativeClip = v;
                return {{ supported: true, ok: true }};
              }},
              clipboard_clear_if_matches: async (exp) => {{
                nativeClears++;
                const cleared = nativeClip === exp;
                if (cleared) nativeClip = null;
                return {{ supported: true, ok: true, cleared }};
              }},
            }},
          }},
        }};
        const api = async (method, path) => {{
          if (method === 'GET' && path === '/totp/status') {{
            return {{ encrypted: true, locked: false, paired: false, corrupted: false, entry_count: 1, groups: [], unsynced_profiles: 0 }};
          }}
          if (method === 'GET' && path.startsWith('/totp/entries')) {{
            return {{
              encrypted: true,
              entries: [{{ id: 'e1', issuer: 'Demo', account: 'a@b.c', code: '123456', formatted_code: '123 456', otp_type: 'totp', algorithm: 'SHA1', digits: 6, period: 30, remaining: 25 }}],
              running_profiles: [],
              groups: [],
              unsynced_profiles: 0,
            }};
          }}
          if (method === 'POST' && path.startsWith('/totp/lock')) {{
            return {{ encrypted: true, locked: true, paired: false, corrupted: false, entry_count: 1 }};
          }}
          return {{}};
        }};
        {combined_js}

        totpStandaloneDocAuthed = true;
        openTotpVaultModal();
        await flush();

        // 1. Copy inside modal uses native bridge + tracks secret for 30s auto-clear
        const codeBox = () => findNodes(modalRoot, (n) => (n.className || '').includes('totp-code-box'))[0];
        await codeBox().onclick();
        await flush();
        const afterCopy = {{ nativeWrites, webWrites, nativeClip, tracked: vaultLastCopiedSecret === '123456' }};
        await timeouts.find((fn) => fn._ms === VAULT_CLIPBOARD_CLEAR_MS)();
        await flush();
        const afterTimer = {{ nativeClip, nativeClears }};

        // 2. Copy again, then Lock clears immediately via native bridge
        await codeBox().onclick();
        await flush();
        const clipBeforeLock = nativeClip;
        const clearsBeforeLock = nativeClears;
        requestStandaloneTotpLock();
        await flush();
        const afterLock = {{ clipBeforeLock, nativeClip, clearsDelta: nativeClears - clearsBeforeLock }};

        // 3. Failed write shows totp_copy_fail once (no duplicate copy_failed toast)
        closeAllModals();
        totpLockStatus = 'idle';
        totpStandaloneDocAuthed = true;
        openTotpVaultModal();
        await flush();
        toasts.length = 0;
        failWrite = true;
        await codeBox().onclick();
        await flush();
        const failToasts = toasts.map((x) => x.m);

        console.log(JSON.stringify({{ afterCopy, afterTimer, afterLock, failToasts }}));
        """
    )
    assert result == {
        "afterCopy": {"nativeWrites": 1, "webWrites": 0, "nativeClip": "123456", "tracked": True},
        "afterTimer": {"nativeClip": None, "nativeClears": 1},
        "afterLock": {"clipBeforeLock": "123456", "nativeClip": None, "clearsDelta": 1},
        "failToasts": ["totp_copy_fail"],
    }


def test_r15_locked_card_change_outcome_and_setup_open_wait():
    combined_js = _r15_combined_js()

    def _run(opts):
        return run_js(
            f"""
            {_r15_dom_preamble(opts)}
            const window = {{ addEventListener() {{}} }};
            const navigator = {{ clipboard: {{ writeText: async () => {{}} }} }};
            const copyText = async () => true;
            let serverEncrypted = true;
            let serverOpPending = false;
            let serverOpState = opts.serverOpState ?? null;
            let holdPwPost = null;
            let releasePwPost = null;
            const api = async (method, path, body, reqOpts = {{}}) => {{
              const hdrOp = reqOpts?.extraHeaders?.['X-Totp-Password-Op'] || null;
              if (method === 'GET' && path === '/vault/status') {{
                return {{
                  initialized: false,
                  needs_setup: true,
                  setup_state: serverEncrypted ? 'state_b' : 'state_a',
                  encrypted: false,
                  paired: false,
                  locked: true,
                  corrupted: false,
                  totp_password_op_pending: serverOpPending,
                }};
              }}
              if (method === 'GET' && path === '/totp/status') {{
                const out = {{
                  encrypted: serverEncrypted,
                  locked: false,
                  paired: false,
                  corrupted: false,
                  entry_count: 1,
                  groups: [],
                  unsynced_profiles: 0,
                  totp_password_op_pending: serverOpPending,
                }};
                if (hdrOp) out.totp_password_op_state = serverOpState ?? 'not_seen';
                return out;
              }}
              if (method === 'GET' && path.startsWith('/totp/entries')) {{
                return {{ encrypted: serverEncrypted, entries: [], running_profiles: [], groups: [], unsynced_profiles: 0 }};
              }}
              if (method === 'POST' && path === '/totp/unlock') {{
                return {{ locked: false, paired: false, unlocked_entries: 1 }};
              }}
              if (method === 'POST' && path === '/totp/lock?standalone_only=true') {{
                return {{ locked: true, encrypted: serverEncrypted, paired: false }};
              }}
              if (method === 'POST' && path === '/totp/password') {{
                if (holdPwPost) await new Promise((r) => {{ releasePwPost = r; }});
                serverOpState = 'committed';
                return {{
                  encrypted: true,
                  locked: false,
                  paired: false,
                  corrupted: false,
                  entry_count: 1,
                  groups: [],
                  unsynced_profiles: 0,
                  totp_password_op_pending: false,
                  totp_password_op_state: 'committed',
                }};
              }}
              return {{}};
            }};
            {combined_js}

            if (opts.scenario === 'reload_settled_on_lock_card') {{
              openTotpVaultModal();
              await flush();
              const onLock = {{
                hasUnlock: !!byId['tv-unlock-pw'],
                markerCleared: !memStorage.has('foxprofile.totpPwOpPending'),
                hasOutcome: hasText(modalRoot, 'totp_change_' + opts.serverOpState),
              }};
              byId['tv-unlock-pw'].value = 'pw';
              await findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              findNodes(modalRoot, (n) => n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              console.log(JSON.stringify({{
                onLock,
                afterUnlockHasOutcome: hasText(modalRoot, 'totp_change_' + opts.serverOpState),
              }}));
            }} else if (opts.scenario === 'lock_during_inflight_change') {{
              totpStandaloneDocAuthed = true;
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              byId['tv-pw-cur'].value = 'oldpw';
              byId['tv-pw-new'].value = byId['tv-pw-conf'].value = 'newpw!';
              holdPwPost = true;
              const pSave = byId['tv-pw-save-btn'].onclick();
              await flush();
              const pLock = requestStandaloneTotpLock();
              await flush();
              releasePwPost();
              await Promise.all([pSave, pLock]);
              await flush();
              const hasOutcomeOnLock = hasText(modalRoot, 'totp_change_committed');
              byId['tv-unlock-pw'].value = 'newpw!';
              await findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              findNodes(modalRoot, (n) => n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              console.log(JSON.stringify({{
                hasOutcomeOnLock,
                staleAfterUnlock: hasText(modalRoot, 'totp_change_committed'),
              }}));
            }} else if (opts.scenario === 'normal_change_lock_unlock') {{
              totpStandaloneDocAuthed = true;
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              byId['tv-pw-cur'].value = 'oldpw';
              byId['tv-pw-new'].value = byId['tv-pw-conf'].value = 'newpw!';
              await byId['tv-pw-save-btn'].onclick();
              await flush();
              const shownRightAfter = hasText(modalRoot, 'totp_change_committed');
              requestStandaloneTotpLock();
              await flush();
              const shownOnLock = hasText(modalRoot, 'totp_change_committed');
              byId['tv-unlock-pw'].value = 'newpw!';
              await findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              findNodes(modalRoot, (n) => n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              console.log(JSON.stringify({{
                shownRightAfter,
                shownOnLock,
                staleAfterUnlock: hasText(modalRoot, 'totp_change_committed'),
              }}));
            }} else if (opts.scenario === 'setup_open_shows_wait_and_cancel') {{
              openVaultOverlay();
              await flush();
              console.log(JSON.stringify({{
                waitShown: hasText(overlay, 'vlt_setup_wait_totp'),
                hasCancelBtn: findNodes(overlay, (n) => n.id === 'vlt-setup-cancel-op-btn').length === 1,
              }}));
            }}
            """
        )

    for state in ("committed", "rejected"):
        assert _run(
            {
                "scenario": "reload_settled_on_lock_card",
                "seedPendingOp": {"opId": f"op_rel_{state}", "kind": "change"},
                "serverOpState": state,
            }
        ) == {
            "onLock": {"hasUnlock": True, "markerCleared": True, "hasOutcome": True},
            "afterUnlockHasOutcome": False,
        }
    assert _run({"scenario": "lock_during_inflight_change"}) == {
        "hasOutcomeOnLock": True,
        "staleAfterUnlock": False,
    }
    assert _run({"scenario": "normal_change_lock_unlock"}) == {
        "shownRightAfter": True,
        "shownOnLock": False,
        "staleAfterUnlock": False,
    }
    assert _run(
        {
            "scenario": "setup_open_shows_wait_and_cancel",
            "seedPendingOp": {"opId": "op_open_ns", "kind": "change"},
            "serverOpState": "not_seen",
        }
    ) == {"waitShown": True, "hasCancelBtn": True}


def test_r15_vault_settings_and_resync_busy_guard_and_close_wipe():
    combined_js = _r15_combined_js()
    result = run_js(
        f"""
        {_r15_dom_preamble({})}
        const window = {{ addEventListener() {{}} }};
        const navigator = {{ clipboard: {{ writeText: async () => {{}} }} }};
        const copyText = async () => true;
        let rotPosts = 0;
        let resyncPosts = 0;
        let releaseRot = null;
        let releaseResync = null;
        const api = async (method, path) => {{
          if (method === 'POST' && path === '/vault/password') {{
            rotPosts++;
            await new Promise((r) => {{ releaseRot = r; }});
            return {{ ok: true }};
          }}
          if (method === 'POST' && path === '/vault/resync-totp') {{
            resyncPosts++;
            await new Promise((r) => {{ releaseResync = r; }});
            return {{ locked: false, needs_setup: false, corrupted: false }};
          }}
          if (method === 'GET' && path === '/vault/status') {{
            return {{ locked: false, needs_setup: false, corrupted: false, item_count: 0 }};
          }}
          if (method === 'GET' && path.startsWith('/vault/vaults')) return {{ vaults: [] }};
          if (method === 'GET' && path.startsWith('/vault/items')) return {{ items: [] }};
          if (method === 'GET' && path.startsWith('/vault/watchtower')) return {{ total_flagged: 0, weak_passwords: [], reused_passwords: [], expired_api_keys: [], expiring_api_keys: [] }};
          if (method === 'GET' && path.startsWith('/totp/entries')) return {{ entries: [], running_profiles: [] }};
          return {{}};
        }};
        {combined_js}

        // 1. Settings rotate double-click sends only 1 POST and locks with vlt_rot_ok
        vaultSessionToken = 'sess-1';
        vaultOverlayOpen = true;
        openVaultSettingsModal();
        byId['vs-rot-cur'].value = 'MasterOld!1';
        byId['vs-rot-new'].value = 'MasterNew!2';
        const pRot1 = byId['vs-rot-btn'].onclick();
        const rotDisabled = byId['vs-rot-btn'].disabled;
        const rotInputsDisabled = byId['vs-rot-cur'].disabled && byId['vs-rot-new'].disabled;
        await byId['vs-rot-btn'].onclick();
        releaseRot();
        await pRot1;
        await flush();
        const rotGateOk = hasText(overlay, 'vlt_rot_ok');

        // 2. Settings close wipes password inputs
        openVaultSettingsModal();
        const sCur = byId['vs-rot-cur'];
        const sNew = byId['vs-rot-new'];
        sCur.value = 'draft-cur';
        sNew.value = 'draft-new';
        closeAllModals();
        const settingsWiped = sCur.value === '' && sNew.value === '';

        // 3. Resync double-submit sends only 1 POST
        vaultSessionToken = 'sess-2';
        openVaultResyncModal();
        const resyncForm = findNodes(modalRoot, (n) => n.tag === 'form')[0];
        byId['vr-master'].value = 'MasterNew!2';
        byId['vr-old-totp'].value = 'old2fa';
        const pRes1 = resyncForm.onsubmit({{ preventDefault() {{}} }});
        const resyncDisabled = byId['vr-submit'].disabled;
        const resyncInputsDisabled = byId['vr-master'].disabled && byId['vr-old-totp'].disabled;
        await resyncForm.onsubmit({{ preventDefault() {{}} }});
        releaseResync();
        await pRes1;
        await flush();

        // 4. Resync close wipes password inputs
        openVaultResyncModal();
        const rM = byId['vr-master'];
        const rO = byId['vr-old-totp'];
        rM.value = 'm-draft';
        rO.value = 'o-draft';
        closeAllModals();
        const resyncWiped = rM.value === '' && rO.value === '';

        console.log(JSON.stringify({{
          rotPosts, rotDisabled, rotInputsDisabled, rotGateOk, settingsWiped,
          resyncPosts, resyncDisabled, resyncInputsDisabled, resyncWiped,
        }}));
        """
    )
    assert result == {
        "rotPosts": 1,
        "rotDisabled": True,
        "rotInputsDisabled": True,
        "rotGateOk": True,
        "settingsWiped": True,
        "resyncPosts": 1,
        "resyncDisabled": True,
        "resyncInputsDisabled": True,
        "resyncWiped": True,
    }


def test_r16_settings_save_serialized_across_escape_reopen():
    combined_js = _r15_combined_js()
    result = run_js(
        f"""
        {_r15_dom_preamble({})}
        const window = {{ addEventListener() {{}} }};
        const navigator = {{ clipboard: {{ writeText: async () => {{}} }} }};
        const copyText = async () => true;
        const refreshTotpCount = () => {{}};
        const patchBodies = [];
        const releasePatches = [];
        let lockPosts = 0;
        const api = async (method, path, body) => {{
          if (method === 'PATCH' && path === '/vault/settings') {{
            patchBodies.push(body.auto_lock_minutes);
            await new Promise((r) => {{ releasePatches.push(r); }});
            return {{ auto_lock_minutes: body.auto_lock_minutes }};
          }}
          if (method === 'POST' && path === '/vault/lock') {{
            lockPosts++;
            return {{ locked: true, needs_setup: false, corrupted: false }};
          }}
          if (method === 'GET' && path === '/vault/status') {{
            return {{ locked: false, needs_setup: false, corrupted: false, item_count: 0, auto_lock_minutes: patchBodies[patchBodies.length - 1] ?? 15 }};
          }}
          if (method === 'GET' && path.startsWith('/vault/vaults')) return {{ vaults: [] }};
          if (method === 'GET' && path.startsWith('/vault/items')) return {{ items: [] }};
          if (method === 'GET' && path.startsWith('/vault/watchtower')) return {{ total_flagged: 0, weak_passwords: [], reused_passwords: [], expired_api_keys: [], expiring_api_keys: [] }};
          if (method === 'GET' && path.startsWith('/totp/entries')) return {{ entries: [], running_profiles: [] }};
          return {{}};
        }};
        {combined_js}

        // 1. Hold PATCH Off (0), Escape/close modal, reopen -> controls stay disabled, 2nd click sends 0 extra PATCHes
        vaultSessionToken = 'sess-1';
        vaultOverlayOpen = true;
        vaultStatusState = {{ locked: false, needs_setup: false, corrupted: false, auto_lock_minutes: 15 }};
        openVaultSettingsModal();
        byId['vs-autolock'].value = '0';
        const pSave1 = byId['vs-save-btn'].onclick();
        closeAllModals();
        openVaultSettingsModal();
        const reopenState = {{
          saveDisabled: byId['vs-save-btn'].disabled,
          selDisabled: byId['vs-autolock'].disabled,
          rotDisabled: byId['vs-rot-btn'].disabled,
          workingShown: hasText(modalRoot, 'working'),
        }};
        byId['vs-autolock'].value = '5';
        await byId['vs-save-btn'].onclick();
        const patchesBeforeRelease = [...patchBodies];
        releasePatches[0]();
        await pSave1;
        await flush();
        const afterFirstSettled = {{
          selValue: byId['vs-autolock'].value,
          savedShown: hasText(modalRoot, 'vlt_set_saved'),
          saveReenabled: !byId['vs-save-btn'].disabled,
          stateAutoLock: vaultStatusState.auto_lock_minutes,
        }};

        // 2. Subsequent Save 5m succeeds and updates server/state
        byId['vs-autolock'].value = '5';
        const pSave2 = byId['vs-save-btn'].onclick();
        releasePatches[1]();
        await pSave2;
        await flush();
        const afterSecond = {{
          patchBodies: [...patchBodies],
          selValue: byId['vs-autolock'].value,
          stateAutoLock: vaultStatusState.auto_lock_minutes,
        }};

        // 3. Close wipes password drafts and Lock works while Save is in flight
        const curDraft = byId['vs-rot-cur'];
        const newDraft = byId['vs-rot-new'];
        curDraft.value = 'old-draft';
        newDraft.value = 'new-draft';
        byId['vs-autolock'].value = '30';
        const pSave3 = byId['vs-save-btn'].onclick();
        await lockVault(false);
        await flush();
        const lockWorks = lockPosts === 1 && !vaultSessionToken && curDraft.value === '' && newDraft.value === '';
        releasePatches[2]();
        await pSave3;
        await flush();
        const stillLocked = !vaultSessionToken && findNodes(overlay, (n) => n.id === 'vlt-unlock-pw').length === 1;

        console.log(JSON.stringify({{
          reopenState, patchesBeforeRelease, afterFirstSettled, afterSecond, lockWorks, stillLocked,
        }}));
        """
    )
    assert result == {
        "reopenState": {
            "saveDisabled": True,
            "selDisabled": True,
            "rotDisabled": True,
            "workingShown": True,
        },
        "patchesBeforeRelease": [0],
        "afterFirstSettled": {
            "selValue": "0",
            "savedShown": True,
            "saveReenabled": True,
            "stateAutoLock": 0,
        },
        "afterSecond": {
            "patchBodies": [0, 5],
            "selValue": "5",
            "stateAutoLock": 5,
        },
        "lockWorks": True,
        "stillLocked": True,
    }


def test_r16_rotation_survives_poll_lock_lost_reply_and_new_unlock():
    combined_js = _r15_combined_js()

    def _run(scenario):
        return run_js(
            f"""
            {_r15_dom_preamble({"scenario": scenario})}
            const window = {{ addEventListener() {{}} }};
            const navigator = {{ clipboard: {{ writeText: async () => {{}} }} }};
            const copyText = async () => true;
            const refreshTotpCount = () => {{}};
            let releaseRot = null;
            let rejectRot = null;
            let settingsPatches = 0;
            const api = async (method, path) => {{
              if (method === 'POST' && path === '/vault/password') {{
                return await new Promise((resolve, reject) => {{ releaseRot = resolve; rejectRot = reject; }});
              }}
              if (method === 'PATCH' && path === '/vault/settings') {{
                settingsPatches++;
                return {{ auto_lock_minutes: 0 }};
              }}
              if (method === 'POST' && path === '/vault/unlock') {{
                return {{ session_token: 'sess-new', locked: false, needs_setup: false, corrupted: false }};
              }}
              if (method === 'GET' && path === '/vault/status') {{
                return {{ locked: false, needs_setup: false, corrupted: false, item_count: 0 }};
              }}
              if (method === 'GET' && path.startsWith('/vault/vaults')) return {{ vaults: [] }};
              if (method === 'GET' && path.startsWith('/vault/items')) return {{ items: [] }};
              if (method === 'GET' && path.startsWith('/vault/watchtower')) return {{ total_flagged: 0, weak_passwords: [], reused_passwords: [], expired_api_keys: [], expiring_api_keys: [] }};
              if (method === 'GET' && path.startsWith('/totp/entries')) return {{ entries: [], running_profiles: [] }};
              return {{}};
            }};
            {combined_js}

            vaultSessionToken = 'sess-1';
            vaultOverlayOpen = true;
            openVaultSettingsModal();
            byId['vs-rot-cur'].value = 'MasterOld!1';
            byId['vs-rot-new'].value = 'MasterNew!2';
            const pRot = byId['vs-rot-btn'].onclick();
            const saveDisabledDuringRot = byId['vs-save-btn'].disabled;
            await byId['vs-save-btn'].onclick();

            if (opts.scenario === 'poll_lock_then_200') {{
              enterVaultLockedState({{ locked: true, needs_setup: false, corrupted: false }});
              const duringLock = {{
                hasWorking: hasText(overlay, 'working'),
                hasOkEarly: hasText(overlay, 'vlt_rot_ok'),
              }};
              releaseRot({{ locked: true, rotated: true }});
              await pRot;
              await flush();
              console.log(JSON.stringify({{
                saveDisabledDuringRot, settingsPatches, duringLock,
                hasOkAfter: hasText(overlay, 'vlt_rot_ok'),
              }}));
            }} else if (opts.scenario === 'poll_lock_then_500') {{
              enterVaultLockedState({{ locked: true, needs_setup: false, corrupted: false }});
              rejectRot(Object.assign(new Error('Server down'), {{ status: 500 }}));
              await pRot;
              await flush();
              console.log(JSON.stringify({{
                saveDisabledDuringRot, settingsPatches,
                hasUnconfirmed: hasText(overlay, 'vlt_rot_unconfirmed'),
                hasOk: hasText(overlay, 'vlt_rot_ok'),
              }}));
            }} else if (opts.scenario === 'direct_network_error') {{
              rejectRot(new Error('Failed to fetch'));
              await pRot;
              await flush();
              console.log(JSON.stringify({{
                saveDisabledDuringRot, settingsPatches,
                locked: !vaultSessionToken,
                hasUnconfirmed: hasText(overlay, 'vlt_rot_unconfirmed'),
                hasOk: hasText(overlay, 'vlt_rot_ok'),
              }}));
            }} else if (opts.scenario === 'poll_lock_then_403') {{
              enterVaultLockedState({{ locked: true, needs_setup: false, corrupted: false }});
              rejectRot(Object.assign(new Error('bad pw'), {{ status: 403, vaultReason: 'invalid_passphrase' }}));
              await pRot;
              await flush();
              console.log(JSON.stringify({{
                saveDisabledDuringRot, settingsPatches,
                hasErr: hasText(overlay, 'vlt_unlock_err'),
                hasOk: hasText(overlay, 'vlt_rot_ok'),
              }}));
            }} else if (opts.scenario === 'poll_lock_unlock_new_then_late_200') {{
              enterVaultLockedState({{ locked: true, needs_setup: false, corrupted: false }});
              byId['vlt-unlock-pw'].value = 'MasterNew!2';
              await findNodes(overlay, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              releaseRot({{ locked: true, rotated: true }});
              await pRot;
              await flush();
              console.log(JSON.stringify({{
                saveDisabledDuringRot, settingsPatches,
                token: vaultSessionToken,
                hasOk: hasText(overlay, 'vlt_rot_ok'),
              }}));
            }}
            """
        )

    assert _run("poll_lock_then_200") == {
        "saveDisabledDuringRot": True,
        "settingsPatches": 0,
        "duringLock": {"hasWorking": True, "hasOkEarly": False},
        "hasOkAfter": True,
    }
    assert _run("poll_lock_then_500") == {
        "saveDisabledDuringRot": True,
        "settingsPatches": 0,
        "hasUnconfirmed": True,
        "hasOk": False,
    }
    assert _run("direct_network_error") == {
        "saveDisabledDuringRot": True,
        "settingsPatches": 0,
        "locked": True,
        "hasUnconfirmed": True,
        "hasOk": False,
    }
    assert _run("poll_lock_then_403") == {
        "saveDisabledDuringRot": True,
        "settingsPatches": 0,
        "hasErr": True,
        "hasOk": False,
    }
    assert _run("poll_lock_unlock_new_then_late_200") == {
        "saveDisabledDuringRot": True,
        "settingsPatches": 0,
        "token": "sess-new",
        "hasOk": False,
    }


def test_r16_reload_setup_first_race_and_direct_403_during_lock():
    combined_js = _r15_combined_js()

    def _run(opts):
        return run_js(
            f"""
            {_r15_dom_preamble(opts)}
            const window = {{ addEventListener() {{}} }};
            const navigator = {{ clipboard: {{ writeText: async () => {{}} }} }};
            const copyText = async () => true;
            const statusResolvers = [];
            let releasePw = null;
            let rejectPw = null;
            let serverOpState = opts.serverOpState ?? 'not_seen';
            let holdStatus = !!opts.holdStatus;
            const api = async (method, path, body, reqOpts = {{}}) => {{
              const hdrOp = reqOpts?.extraHeaders?.['X-Totp-Password-Op'] || null;
              if (method === 'GET' && path === '/vault/status') {{
                return {{
                  initialized: false,
                  needs_setup: true,
                  setup_state: 'state_b',
                  encrypted: false,
                  paired: false,
                  locked: true,
                  corrupted: false,
                  totp_password_op_pending: false,
                }};
              }}
              if (method === 'GET' && path === '/totp/status') {{
                if (holdStatus) {{
                  await new Promise((r) => {{ statusResolvers.push(r); }});
                }}
                const out = {{
                  encrypted: true,
                  locked: false,
                  paired: false,
                  corrupted: false,
                  entry_count: 1,
                  groups: [],
                  unsynced_profiles: 0,
                  totp_password_op_pending: false,
                }};
                if (hdrOp) out.totp_password_op_state = serverOpState;
                return out;
              }}
              if (method === 'GET' && path.startsWith('/totp/entries')) {{
                return {{ encrypted: true, entries: [], running_profiles: [], groups: [], unsynced_profiles: 0 }};
              }}
              if (method === 'POST' && path === '/totp/password/cancel') {{
                serverOpState = 'cancelled';
                return {{
                  encrypted: true,
                  locked: false,
                  paired: false,
                  corrupted: false,
                  entry_count: 1,
                  groups: [],
                  unsynced_profiles: 0,
                  totp_password_op_pending: false,
                  totp_password_op_state: 'cancelled',
                }};
              }}
              if (method === 'POST' && path === '/totp/unlock') {{
                return {{ locked: false, paired: false, unlocked_entries: 1 }};
              }}
              if (method === 'POST' && path === '/totp/lock?standalone_only=true') {{
                return {{ locked: true, encrypted: true, paired: false }};
              }}
              if (method === 'POST' && path === '/totp/password') {{
                return await new Promise((resolve, reject) => {{ releasePw = resolve; rejectPw = reject; }});
              }}
              return {{}};
            }};
            {combined_js}

            if (opts.scenario === 'setup_first_race') {{
              openVaultOverlay();
              await flush();
              openTotpVaultModal();
              await flush();
              // Release Setup's /totp/status read FIRST, then 2FA dialog's read
              statusResolvers[0]();
              await flush();
              const afterSetupFirst = {{
                setupHas: hasText(overlay, 'totp_change_' + opts.serverOpState),
                lockHas: hasText(modalRoot, 'totp_change_' + opts.serverOpState),
              }};
              statusResolvers[1]();
              await flush();
              holdStatus = false;
              byId['tv-unlock-pw'].value = 'pw';
              await findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              findNodes(modalRoot, (n) => n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              console.log(JSON.stringify({{
                afterSetupFirst,
                afterUnlockHas: hasText(modalRoot, 'totp_change_' + opts.serverOpState),
              }}));
            }} else if (opts.scenario === 'setup_cancel_with_lock_card') {{
              openVaultOverlay();
              await flush();
              openTotpVaultModal();
              await flush();
              await byId['vlt-setup-cancel-op-btn'].onclick();
              await flush();
              console.log(JSON.stringify({{
                setupHas: hasText(overlay, 'totp_change_cancelled'),
                lockHas: hasText(modalRoot, 'totp_change_cancelled'),
              }}));
            }} else if (opts.scenario === 'direct_reject_during_lock') {{
              openVaultOverlay();
              await flush();
              totpStandaloneDocAuthed = true;
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              byId['tv-pw-cur'].value = 'wrong';
              byId['tv-pw-new'].value = byId['tv-pw-conf'].value = 'newpw!';
              const pSave = byId['tv-pw-save-btn'].onclick();
              await flush();
              const pLock = requestStandaloneTotpLock();
              await flush();
              rejectPw(Object.assign(new Error('Invalid TOTP vault passphrase'), {{ status: opts.status }}));
              await Promise.all([pSave, pLock]);
              await flush();
              console.log(JSON.stringify({{
                markerPresent: memStorage.has('foxprofile.totpPwOpPending'),
                lockHasRejected: hasText(modalRoot, 'totp_change_rejected'),
                setupHasRejected: hasText(overlay, 'totp_change_rejected'),
              }}));
            }} else if (opts.scenario === 'direct_403_no_lock') {{
              openVaultOverlay();
              await flush();
              totpStandaloneDocAuthed = true;
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              byId['tv-pw-cur'].value = 'wrong';
              byId['tv-pw-new'].value = byId['tv-pw-conf'].value = 'newpw!';
              const pSave = byId['tv-pw-save-btn'].onclick();
              await flush();
              rejectPw(Object.assign(new Error('Invalid TOTP vault passphrase'), {{ status: 403 }}));
              await pSave;
              await flush();
              console.log(JSON.stringify({{
                hasSpecificErr: hasText(modalRoot, 'Invalid TOTP vault passphrase'),
                hasDupRejected: hasText(modalRoot, 'totp_change_rejected'),
              }}));
            }}
            """
        )

    for state in ("committed", "rejected"):
        assert _run(
            {
                "scenario": "setup_first_race",
                "holdStatus": True,
                "seedPendingOp": {"opId": f"op_race_{state}", "kind": "change"},
                "serverOpState": state,
            }
        ) == {
            "afterSetupFirst": {"setupHas": True, "lockHas": True},
            "afterUnlockHas": False,
        }
    assert _run(
        {
            "scenario": "setup_cancel_with_lock_card",
            "seedPendingOp": {"opId": "op_cancel_lc", "kind": "change"},
            "serverOpState": "not_seen",
        }
    ) == {"setupHas": True, "lockHas": True}
    assert _run({"scenario": "direct_reject_during_lock", "status": 403}) == {
        "markerPresent": False,
        "lockHasRejected": True,
        "setupHasRejected": True,
    }
    assert _run({"scenario": "direct_reject_during_lock", "status": 500}) == {
        "markerPresent": True,
        "lockHasRejected": False,
        "setupHasRejected": False,
    }
    assert _run({"scenario": "direct_reject_during_lock", "status": 409}) == {
        "markerPresent": False,
        "lockHasRejected": False,
        "setupHasRejected": False,
    }
    assert _run({"scenario": "direct_403_no_lock"}) == {
        "hasSpecificErr": True,
        "hasDupRejected": False,
    }


def test_r17_settings_back_to_profiles_and_lost_reply_recheck():
    combined_js = _r15_combined_js()
    result = run_js(
        f"""
        {_r15_dom_preamble({})}
        const window = {{ addEventListener() {{}} }};
        const navigator = {{ clipboard: {{ writeText: async () => {{}} }} }};
        const copyText = async () => true;
        const refreshTotpCount = () => {{}};
        const patchBodies = [];
        const releasePatches = [];
        let patchMode = 'hold'; // 'hold' | 'drop'
        let serverAutoLock = 15;
        let statusMode = 'ok'; // 'ok' | 'fail' | 'hold'
        let releaseStatus = null;
        let lockPosts = 0;
        const api = async (method, path, body) => {{
          if (method === 'PATCH' && path === '/vault/settings') {{
            patchBodies.push(body.auto_lock_minutes);
            if (patchMode === 'drop') {{
              serverAutoLock = body.auto_lock_minutes;
              throw new Error('Failed to fetch');
            }}
            await new Promise((r) => {{ releasePatches.push(r); }});
            serverAutoLock = body.auto_lock_minutes;
            return {{ auto_lock_minutes: body.auto_lock_minutes }};
          }}
          if (method === 'POST' && path === '/vault/lock') {{
            lockPosts++;
            return {{ locked: true, needs_setup: false, corrupted: false }};
          }}
          if (method === 'GET' && path === '/vault/status') {{
            if (statusMode === 'fail') throw new Error('Status down');
            if (statusMode === 'hold') {{
              await new Promise((r) => {{ releaseStatus = r; }});
            }}
            return {{ locked: false, needs_setup: false, corrupted: false, item_count: 0, auto_lock_minutes: serverAutoLock }};
          }}
          if (method === 'GET' && path.startsWith('/vault/vaults')) return {{ vaults: [] }};
          if (method === 'GET' && path.startsWith('/vault/items')) return {{ items: [] }};
          if (method === 'GET' && path.startsWith('/vault/watchtower')) return {{ total_flagged: 0, weak_passwords: [], reused_passwords: [], expired_api_keys: [], expiring_api_keys: [] }};
          if (method === 'GET' && path.startsWith('/totp/entries')) return {{ entries: [], running_profiles: [] }};
          return {{}};
        }};
        {combined_js}

        // #1: Hold PATCH Off (0), Escape -> Back to Profiles -> Vault -> Settings keeps controls disabled
        vaultSessionToken = 'sess-1';
        vaultOverlayOpen = true;
        vaultStatusState = {{ locked: false, needs_setup: false, corrupted: false, auto_lock_minutes: 15 }};
        openVaultSettingsModal();
        byId['vs-autolock'].value = '0';
        const pSave1 = byId['vs-save-btn'].onclick();
        closeAllModals();
        closeVaultOverlay();
        openVaultOverlay();
        await flush();
        openVaultSettingsModal();
        const afterBackReopen = {{
          saveDisabled: byId['vs-save-btn'].disabled,
          selDisabled: byId['vs-autolock'].disabled,
          selValue: byId['vs-autolock'].value,
          workingShown: hasText(modalRoot, 'working'),
        }};
        byId['vs-autolock'].value = '5';
        await byId['vs-save-btn'].onclick();
        const patchesWhileHeld = [...patchBodies];
        releasePatches[0]();
        await pSave1;
        await flush();
        const afterRelease0 = {{
          selValue: byId['vs-autolock'].value,
          stateAutoLock: vaultStatusState.auto_lock_minutes,
          savedShown: hasText(modalRoot, 'vlt_set_saved'),
          saveReenabled: !byId['vs-save-btn'].disabled,
        }};
        byId['vs-autolock'].value = '5';
        const pSave2 = byId['vs-save-btn'].onclick();
        releasePatches[1]();
        await pSave2;
        await flush();
        const afterSave5 = {{ patchBodies: [...patchBodies], selValue: byId['vs-autolock'].value, serverAutoLock }};

        // #2a: Lost Save reply (server committed 0) does NOT revert to 15; failed recheck shows retry -> Retry syncs to 0
        patchMode = 'drop';
        statusMode = 'fail';
        byId['vs-autolock'].value = '0';
        await byId['vs-save-btn'].onclick();
        await flush();
        const afterLostAndFailRecheck = {{
          selValue: byId['vs-autolock'].value,
          recheckVisible: byId['vs-recheck-btn'].style.display === '',
          unconfirmedShown: hasText(modalRoot, 'vlt_set_unconfirmed'),
        }};
        statusMode = 'ok';
        await byId['vs-recheck-btn'].onclick();
        await flush();
        const afterRetryRecheck = {{
          selValue: byId['vs-autolock'].value,
          stateAutoLock: vaultStatusState.auto_lock_minutes,
          recheckHidden: byId['vs-recheck-btn'].style.display === 'none',
          savedShown: hasText(modalRoot, 'vlt_set_saved'),
        }};

        // #2b: Newer user edit (30) while recheck is held is NOT overwritten by server 0
        statusMode = 'hold';
        byId['vs-autolock'].value = '0';
        await byId['vs-save-btn'].onclick();
        await flush();
        byId['vs-autolock'].value = '30';
        for (const fn of (byId['vs-autolock'].listeners.change || [])) fn({{ target: byId['vs-autolock'] }});
        releaseStatus();
        await flush();
        const afterDirtyRecheck = {{
          selValue: byId['vs-autolock'].value,
          stateAutoLock: vaultStatusState.auto_lock_minutes,
          syncedShown: hasText(modalRoot, 'vlt_set_synced'),
        }};

        // #1b: Lock during in-flight PATCH ignores late reply and mounts exactly 1 unlock input
        patchMode = 'hold';
        statusMode = 'ok';
        byId['vs-autolock'].value = '60';
        const pSave3 = byId['vs-save-btn'].onclick();
        await lockVault(false);
        await flush();
        releasePatches[2]();
        await pSave3;
        await flush();
        const lockOk = lockPosts === 1 && !vaultSessionToken && findNodes(overlay, (n) => n.id === 'vlt-unlock-pw').length === 1;

        console.log(JSON.stringify({{
          afterBackReopen, patchesWhileHeld, afterRelease0, afterSave5,
          afterLostAndFailRecheck, afterRetryRecheck, afterDirtyRecheck, lockOk,
        }}));
        """
    )
    assert result == {
        "afterBackReopen": {
            "saveDisabled": True,
            "selDisabled": True,
            "selValue": "0",
            "workingShown": True,
        },
        "patchesWhileHeld": [0],
        "afterRelease0": {
            "selValue": "0",
            "stateAutoLock": 0,
            "savedShown": True,
            "saveReenabled": True,
        },
        "afterSave5": {"patchBodies": [0, 5], "selValue": "5", "serverAutoLock": 5},
        "afterLostAndFailRecheck": {
            "selValue": "0",
            "recheckVisible": True,
            "unconfirmedShown": True,
        },
        "afterRetryRecheck": {
            "selValue": "0",
            "stateAutoLock": 0,
            "recheckHidden": True,
            "savedShown": True,
        },
        "afterDirtyRecheck": {
            "selValue": "30",
            "stateAutoLock": 0,
            "syncedShown": True,
        },
        "lockOk": True,
    }


def test_r17_rotation_delivery_while_on_profiles():
    combined_js = _r15_combined_js()

    def _run(mode):
        return run_js(
            f"""
            {_r15_dom_preamble({"mode": mode})}
            const window = {{ addEventListener() {{}} }};
            const navigator = {{ clipboard: {{ writeText: async () => {{}} }} }};
            const copyText = async () => true;
            const refreshTotpCount = () => {{}};
            let releaseRot = null;
            let rejectRot = null;
            let serverLocked = false;
            const api = async (method, path) => {{
              if (method === 'POST' && path === '/vault/password') {{
                return await new Promise((resolve, reject) => {{ releaseRot = resolve; rejectRot = reject; }});
              }}
              if (method === 'POST' && path === '/vault/unlock') {{
                serverLocked = false;
                return {{ session_token: 'sess-new', locked: false, needs_setup: false, corrupted: false }};
              }}
              if (method === 'GET' && path === '/vault/status') {{
                return {{ locked: serverLocked, needs_setup: false, corrupted: false, item_count: 0 }};
              }}
              if (method === 'GET' && path.startsWith('/vault/vaults')) return {{ vaults: [] }};
              if (method === 'GET' && path.startsWith('/vault/items')) return {{ items: [] }};
              if (method === 'GET' && path.startsWith('/vault/watchtower')) return {{ total_flagged: 0, weak_passwords: [], reused_passwords: [], expired_api_keys: [], expiring_api_keys: [] }};
              if (method === 'GET' && path.startsWith('/totp/entries')) return {{ entries: [], running_profiles: [] }};
              return {{}};
            }};
            {combined_js}

            vaultSessionToken = 'sess-1';
            vaultOverlayOpen = true;
            openVaultSettingsModal();
            byId['vs-rot-cur'].value = 'MasterOld!1';
            byId['vs-rot-new'].value = 'MasterNew!2';
            const pRot = byId['vs-rot-btn'].onclick();
            closeAllModals();
            closeVaultOverlay();

            serverLocked = true;
            if (opts.mode === 'ok') {{
              releaseRot({{ locked: true, rotated: true }});
            }} else if (opts.mode === 'drop') {{
              rejectRot(new Error('Failed to fetch'));
            }}
            await pRot;
            await flush();

            await openVaultOverlay();
            await flush();
            const firstOpen = {{
              hasOk: hasText(overlay, 'vlt_rot_ok'),
              hasUnconfirmed: hasText(overlay, 'vlt_rot_unconfirmed'),
              hasUnlockInput: findNodes(overlay, (n) => n.id === 'vlt-unlock-pw').length === 1,
            }};

            // Closing and reopening again must NOT replay the consumed outcome
            closeVaultOverlay();
            await openVaultOverlay();
            await flush();
            const secondOpen = {{
              hasOk: hasText(overlay, 'vlt_rot_ok'),
              hasUnconfirmed: hasText(overlay, 'vlt_rot_unconfirmed'),
            }};

            console.log(JSON.stringify({{ firstOpen, secondOpen }}));
            """
        )

    assert _run("ok") == {
        "firstOpen": {"hasOk": True, "hasUnconfirmed": False, "hasUnlockInput": True},
        "secondOpen": {"hasOk": False, "hasUnconfirmed": False},
    }
    assert _run("drop") == {
        "firstOpen": {"hasOk": False, "hasUnconfirmed": True, "hasUnlockInput": True},
        "secondOpen": {"hasOk": False, "hasUnconfirmed": False},
    }


def test_r17_dialog_first_third_read_and_delayed_backup_error():
    combined_js = _r15_combined_js()

    def _run(opts):
        return run_js(
            f"""
            {_r15_dom_preamble(opts)}
            const window = {{ addEventListener() {{}} }};
            const navigator = {{ clipboard: {{ writeText: async () => {{}} }} }};
            const copyText = async () => true;
            const statusResolvers = [];
            let statusCallCount = 0;
            let rejectBk = null;
            let releasePw = null;
            const serverOpState = opts.serverOpState ?? 'committed';
            let holdStatusNow = !!opts.holdStatus;
            const api = async (method, path, body, reqOpts = {{}}) => {{
              const hdrOp = reqOpts?.extraHeaders?.['X-Totp-Password-Op'] || null;
              if (method === 'GET' && path === '/vault/status') {{
                return {{
                  initialized: false,
                  needs_setup: true,
                  setup_state: 'state_b',
                  encrypted: false,
                  paired: false,
                  locked: true,
                  corrupted: false,
                  totp_password_op_pending: false,
                }};
              }}
              if (method === 'GET' && path === '/totp/status') {{
                statusCallCount++;
                const idx = statusCallCount;
                if (holdStatusNow) {{
                  await new Promise((r) => {{ statusResolvers.push({{ r, idx }}); }});
                }}
                const out = {{
                  encrypted: true,
                  locked: false,
                  paired: false,
                  corrupted: false,
                  entry_count: 1,
                  groups: [],
                  unsynced_profiles: 0,
                  totp_password_op_pending: false,
                }};
                // Plain 3rd read returns NO totp_password_op_state
                if (hdrOp && idx <= 2) out.totp_password_op_state = serverOpState;
                return out;
              }}
              if (method === 'GET' && path.startsWith('/totp/entries')) {{
                return {{ encrypted: true, entries: [], running_profiles: [], groups: [], unsynced_profiles: 0 }};
              }}
              if (method === 'POST' && path === '/totp/unlock') {{
                return {{ locked: false, paired: false, unlocked_entries: 1 }};
              }}
              if (method === 'POST' && path === '/totp/lock?standalone_only=true') {{
                return {{ locked: true, encrypted: true, paired: false }};
              }}
              if (method === 'POST' && path === '/totp/backup/import') {{
                return await new Promise((_, reject) => {{ rejectBk = reject; }});
              }}
              if (method === 'POST' && path === '/totp/password') {{
                return await new Promise((resolve) => {{ releasePw = resolve; }});
              }}
              return {{}};
            }};
            {combined_js}

            if (opts.scenario === 'dialog_first_third_read') {{
              openVaultOverlay();
              await flush();
              openTotpVaultModal();
              await flush();
              // Dialog-first: release index 1 (Dialog) FIRST, then index 0 (Setup), then force 3rd plain GET
              statusResolvers[1].r();
              await flush();
              const afterDialog = {{
                setupHas: hasText(overlay, 'totp_change_' + serverOpState),
                lockHas: hasText(modalRoot, 'totp_change_' + serverOpState),
              }};
              statusResolvers[0].r();
              await flush();
              // Force a 3rd plain GET /totp/status (no op header, no totp_password_op_state) through Setup hook
              vaultSetupAmbiguous = true;
              const pThird = vaultSetupGateHook.refreshFromServer();
              await flush();
              while (statusResolvers.length > 0) {{
                const next = statusResolvers.shift();
                if (next && next.idx >= 3) next.r();
              }}
              await pThird;
              await flush();
              const afterThird = {{
                statusCallCount,
                setupHas: hasText(overlay, 'totp_change_' + serverOpState),
                lockHas: hasText(modalRoot, 'totp_change_' + serverOpState),
              }};
              // Unlock clears lock card notice
              holdStatusNow = false;
              byId['tv-unlock-pw'].value = 'pw';
              await findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
              await flush();
              findNodes(modalRoot, (n) => n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              console.log(JSON.stringify({{
                afterDialog, afterThird,
                afterUnlockHas: hasText(modalRoot, 'totp_change_' + serverOpState),
              }}));
            }} else if (opts.scenario === 'delayed_backup_error') {{
              openVaultOverlay();
              await flush();
              totpStandaloneDocAuthed = true;
              openTotpVaultModal();
              await flush();
              findNodes(modalRoot, (n) => n.textContent === 'totp_tab_security')[0].onclick();
              await flush();
              byId['tv-bk-pw'].value = '12345678';
              const fileInput = findNodes(modalRoot, (n) => n.tag === 'input' && n.type === 'file')[0];
              const pBk = fileInput.onchange({{ target: {{ files: [{{ text: async () => '{{}}' }}], value: 'x' }} }});
              await flush();
              byId['tv-pw-cur'].value = 'oldpw!';
              byId['tv-pw-new'].value = byId['tv-pw-conf'].value = 'newpw!';
              const pSave = byId['tv-pw-save-btn'].onclick();
              await flush();
              releasePw({{ encrypted: true, paired: false, corrupted: false, entry_count: 1, groups: [], unsynced_profiles: 0 }});
              await pSave;
              await flush();
              rejectBk(Object.assign(new Error('Invalid backup format'), {{ status: 400 }}));
              await pBk;
              await flush();
              console.log(JSON.stringify({{
                secHasCommitted: hasText(modalRoot, 'totp_change_committed'),
                setupHasCommitted: hasText(overlay, 'totp_change_committed'),
                hasBackupErr: hasText(modalRoot, 'Invalid backup format'),
              }}));
            }}
            """
        )

    for state in ("committed", "rejected"):
        res = _run(
            {
                "scenario": "dialog_first_third_read",
                "holdStatus": True,
                "seedPendingOp": {"opId": f"op_df_{state}", "kind": "change"},
                "serverOpState": state,
            }
        )
        assert res["afterDialog"] == {"setupHas": True, "lockHas": True}
        assert res["afterThird"]["setupHas"] is True
        assert res["afterThird"]["lockHas"] is True
        assert res["afterThird"]["statusCallCount"] >= 3
        assert res["afterUnlockHas"] is False

    assert _run({"scenario": "delayed_backup_error", "holdStatus": False}) == {
        "secHasCommitted": True,
        "setupHasCommitted": True,
        "hasBackupErr": True,
    }


def test_r18_settings_save_seq_header_reopen_render_stale_poll_and_superseded_recheck():
    combined_js = _r15_combined_js()
    result = run_js(
        f"""
        {_r15_dom_preamble({})}
        const window = {{ addEventListener() {{}} }};
        const navigator = {{ clipboard: {{ writeText: async () => {{}} }} }};
        const copyText = async () => true;
        const refreshTotpCount = () => {{}};
        const sentSeqs = [];
        const sentVersions = [];
        let serverAutoLock = 15;
        let serverSettingsVersion = 0;
        let patchMode = 'ok'; // 'ok' | 'drop' | 'hold'
        let rotMode = 'ok'; // 'ok' | 'hold_403'
        const patchQueue = [];
        const rotQueue = [];
        const statusQueue = [];
        const vaultsQueue = [];
        let statusBehavior = 'ok'; // 'ok' | 'fail' | 'hold' | '423'
        let vaultsBehavior = 'ok'; // 'ok' | 'hold'
        const api = async (method, path, body, reqOpts = {{}}) => {{
          if (method === 'PATCH' && path === '/vault/settings') {{
            sentSeqs.push(reqOpts?.extraHeaders?.['X-Vault-Save-Seq'] || null);
            sentVersions.push(reqOpts?.extraHeaders?.['X-Vault-Settings-Version'] ?? null);
            if (patchMode === 'hold') {{
              return await new Promise((resolve, reject) => {{
                patchQueue.push({{ body, resolve, reject }});
              }});
            }}
            if (patchMode === 'drop') {{
              serverAutoLock = body.auto_lock_minutes;
              serverSettingsVersion += 1;
              throw new Error('Failed to fetch');
            }}
            serverAutoLock = body.auto_lock_minutes;
            serverSettingsVersion += 1;
            return {{ auto_lock_minutes: body.auto_lock_minutes, settings_version: serverSettingsVersion }};
          }}
          if (method === 'POST' && path === '/vault/password' && rotMode === 'hold_403') {{
            return await new Promise((_resolve, reject) => {{
              rotQueue.push(() => {{
                const err = new Error('invalid_passphrase');
                err.status = 403;
                err.vaultReason = 'invalid_passphrase';
                reject(err);
              }});
            }});
          }}
          if (method === 'GET' && path === '/vault/status') {{
            if (statusBehavior === 'fail') throw new Error('Status down');
            if (statusBehavior === '423') {{
              const err = new Error('locked');
              err.status = 423;
              throw err;
            }}
            if (statusBehavior === 'hold') {{
              return await new Promise((resolve, reject) => {{ statusQueue.push({{ resolve, reject }}); }});
            }}
            return {{ locked: false, needs_setup: false, corrupted: false, item_count: 0, auto_lock_minutes: serverAutoLock, settings_version: serverSettingsVersion }};
          }}
          if (method === 'GET' && path.startsWith('/vault/vaults')) {{
            if (vaultsBehavior === 'hold') {{
              return await new Promise((resolve, reject) => {{ vaultsQueue.push({{ resolve, reject }}); }});
            }}
            return {{ vaults: [] }};
          }}
          if (method === 'GET' && path.startsWith('/vault/items')) return {{ items: [] }};
          if (method === 'GET' && path.startsWith('/vault/watchtower')) return {{ total_flagged: 0, weak_passwords: [], reused_passwords: [], expired_api_keys: [], expiring_api_keys: [] }};
          if (method === 'GET' && path.startsWith('/totp/entries')) return {{ entries: [], running_profiles: [] }};
          return {{}};
        }};
        {combined_js}

        // #1: Strictly increasing X-Vault-Save-Seq header on PATCH /vault/settings
        vaultSessionToken = 'sess-1';
        vaultOverlayOpen = true;
        vaultStatusState = {{ locked: false, needs_setup: false, corrupted: false, auto_lock_minutes: 15 }};
        openVaultSettingsModal();
        byId['vs-autolock'].value = '5';
        await byId['vs-save-btn'].onclick();
        await flush();
        byId['vs-autolock'].value = '15';
        await byId['vs-save-btn'].onclick();
        await flush();
        const seqHeaders = [...sentSeqs];
        const strictlyIncreasing = seqHeaders.length === 2 && Number(seqHeaders[1]) > Number(seqHeaders[0]);

        // #2: Delayed recheck resolving while reopen /vault/vaults is held must NOT blank workspace
        const reopenResults = {{}};
        for (const order of ['recheck_first', 'vaults_first']) {{
          statusQueue.length = 0;
          vaultsQueue.length = 0;
          patchMode = 'drop';
          statusBehavior = 'hold';
          vaultsBehavior = 'ok';
          openVaultSettingsModal();
          byId['vs-autolock'].value = '0';
          await byId['vs-save-btn'].onclick();
          await flush();
          closeAllModals();
          closeVaultOverlay();
          statusBehavior = 'ok';
          vaultsBehavior = 'hold';
          const pOpen = openVaultOverlay();
          await flush();
          if (order === 'recheck_first') {{
            statusQueue.shift().resolve({{ locked: false, needs_setup: false, corrupted: false, item_count: 0, auto_lock_minutes: 0 }});
            await flush();
            vaultsQueue.shift().resolve({{ vaults: [] }});
          }} else {{
            vaultsQueue.shift().resolve({{ vaults: [] }});
            await flush();
            statusQueue.shift().resolve({{ locked: false, needs_setup: false, corrupted: false, item_count: 0, auto_lock_minutes: 0 }});
          }}
          await pOpen;
          await flush();
          reopenResults[order] = {{
            childCount: overlay.children.length,
            hasBack: findNodes(overlay, (n) => n.id === 'vlt-back-btn').length === 1,
            hasLock: findNodes(overlay, (n) => n.id === 'vlt-lock-btn').length === 1,
          }};
          statusBehavior = 'ok';
          vaultsBehavior = 'ok';
        }}

        // Without versions use request order. With versions the first request can read last.
        const reopenedPolicies = [];
        for (const [versioned, order] of [[false,[0,1]], [false,[1,0]], [true,[0,1]], [true,[1,0]]]) {{
          vaultStatusState.auto_lock_minutes = 15;
          patchMode = 'drop';
          statusBehavior = 'hold';
          openVaultSettingsModal();
          byId['vs-autolock'].value = '0';
          await byId['vs-save-btn'].onclick();
          await flush();
          closeAllModals();
          closeVaultOverlay();
          const reopening = openVaultOverlay();
          await flush();
          const reads = statusQueue.splice(0);
          for (const i of order) {{
            const latest = versioned ? i === 0 : i === 1;
            reads[i].resolve({{ locked: false, needs_setup: false, corrupted: false,
              auto_lock_minutes: latest ? 0 : 15,
              ...(versioned ? {{ settings_version: serverSettingsVersion - (latest ? 0 : 1) }} : {{}}) }});
            await flush();
          }}
          await reopening;
          openVaultSettingsModal();
          reopenedPolicies.push([vaultStatusState.auto_lock_minutes, byId['vs-autolock'].value,
            hasText(byId['vlt-autolock-pill'], 'vlt_autolock_off'),
            !versioned || (vaultSettingsVersion === serverSettingsVersion &&
              vaultStatusState.settings_version === serverSettingsVersion)]);
          closeAllModals();
        }}

        // #3: Pre-Save poll returning 15m after lost Off (0) + failed recheck must NOT clear unconfirmed
        serverAutoLock = 15;
        vaultStatusState.auto_lock_minutes = 15;
        statusQueue.length = 0;
        statusBehavior = 'hold';
        const pOldPoll = loadVaultData({{ silent: true, fromPoll: true }});
        await flush();
        openVaultSettingsModal();
        patchMode = 'drop';
        statusBehavior = 'fail';
        byId['vs-autolock'].value = '0';
        await byId['vs-save-btn'].onclick();
        await flush();
        // Even a higher revision cannot settle a different save generation.
        statusQueue.shift().resolve({{ locked: false, needs_setup: false, corrupted: false, item_count: 0,
          auto_lock_minutes: 15, settings_version: serverSettingsVersion }});
        await pOldPoll;
        await flush();
        const afterOldPoll = {{
          selValue: byId['vs-autolock'].value,
          stateAutoLock: vaultStatusState.auto_lock_minutes,
          recheckVisible: byId['vs-recheck-btn'].style.display === '',
          unconfirmedShown: hasText(modalRoot, 'vlt_set_unconfirmed'),
          syncedShown: hasText(modalRoot, 'vlt_set_synced'),
        }};
        // Next fresh poll settles to 0
        statusBehavior = 'ok';
        await loadVaultData({{ silent: true, fromPoll: true }});
        await flush();
        const afterFreshPoll = {{
          selValue: byId['vs-autolock'].value,
          stateAutoLock: vaultStatusState.auto_lock_minutes,
          recheckHidden: byId['vs-recheck-btn'].style.display === 'none',
          savedShown: hasText(modalRoot, 'vlt_set_saved'),
        }};

        // #4a: Held recheck failing AFTER newer poll already settled Off must NOT restore warning or Retry
        statusQueue.length = 0;
        statusBehavior = 'hold';
        patchMode = 'drop';
        byId['vs-autolock'].value = '0';
        await byId['vs-save-btn'].onclick();
        await flush();
        statusBehavior = 'ok';
        await loadVaultData({{ silent: true, fromPoll: true }});
        await flush();
        statusQueue.shift().reject(new Error('late timeout'));
        await flush();
        const afterLateRecheckFail = {{
          selValue: byId['vs-autolock'].value,
          recheckHidden: byId['vs-recheck-btn'].style.display === 'none',
          savedShown: hasText(modalRoot, 'vlt_set_saved'),
          unconfirmedShown: hasText(modalRoot, 'vlt_set_unconfirmed'),
        }};
        await loadVaultData({{ silent: true, fromPoll: true }});
        await flush();
        const afterNextCleanPoll = {{
          recheckHidden: byId['vs-recheck-btn'].style.display === 'none',
          savedShown: hasText(modalRoot, 'vlt_set_saved'),
          unconfirmedShown: hasText(modalRoot, 'vlt_set_unconfirmed'),
        }};

        // #4b: Held recheck returning authoritative 423 still locks the Vault
        statusQueue.length = 0;
        statusBehavior = 'hold';
        patchMode = 'drop';
        byId['vs-autolock'].value = '0';
        await byId['vs-save-btn'].onclick();
        await flush();
        const err423 = new Error('locked');
        err423.status = 423;
        statusQueue.shift().reject(err423);
        await flush();
        const lockedOn423 = !vaultSessionToken && findNodes(overlay, (n) => n.id === 'vlt-unlock-pw').length === 1;

        // R20 (§35 #3): Changing selection clears prior success, poll preserves edit, pending Save shows working
        vaultSessionToken = 'sess-r20';
        vaultOverlayOpen = true;
        serverAutoLock = 15;
        serverSettingsVersion = 0;
        vaultStatusState = {{ locked: false, needs_setup: false, corrupted: false, auto_lock_minutes: 15, settings_version: 0 }};
        vaultSettingsVersion = 0;
        statusBehavior = 'ok';
        patchMode = 'ok';
        openVaultSettingsModal();
        byId['vs-autolock'].value = '0';
        await byId['vs-save-btn'].onclick();
        await flush();
        const versionHeadersSent = sentVersions.slice(-1)[0];
        const savedAfterOff = hasText(byId['vs-policy-msg'], 'vlt_set_saved') && byId['vs-policy-msg'].className.includes('ok');
        byId['vs-autolock'].value = '5';
        for (const fn of (byId['vs-autolock'].listeners.change || [])) fn({{ target: byId['vs-autolock'] }});
        await loadVaultData({{ silent: true, fromPoll: true }});
        await flush();
        const dirtyEditClearedSaved = byId['vs-autolock'].value === '5' && byId['vs-policy-msg'].style.display === 'none' && !hasText(byId['vs-policy-msg'], 'vlt_set_saved');
        patchMode = 'hold';
        const pHoldSave = byId['vs-save-btn'].onclick();
        await flush();
        const pendingSaveWorking = byId['vs-save-btn'].disabled && hasText(byId['vs-policy-msg'], 'working') && byId['vs-policy-msg'].className.includes('info');
        const heldPatch = patchQueue.shift();
        serverAutoLock = heldPatch.body.auto_lock_minutes;
        serverSettingsVersion += 1;
        heldPatch.resolve({{ auto_lock_minutes: serverAutoLock, settings_version: serverSettingsVersion }});
        await pHoldSave;
        await flush();
        const settledSaveOk = !byId['vs-save-btn'].disabled && hasText(byId['vs-policy-msg'], 'vlt_set_saved');

        // R20 (§35 #4): Delayed policy recheck must NOT overwrite password validation error in #vs-rotation-msg
        patchMode = 'drop';
        statusBehavior = 'hold';
        statusQueue.length = 0;
        byId['vs-autolock'].value = '0';
        await byId['vs-save-btn'].onclick();
        await flush();
        byId['vs-rot-new'].value = 'short';
        await byId['vs-rot-btn'].onclick();
        await flush();
        statusQueue.shift().resolve({{ locked: false, needs_setup: false, corrupted: false, item_count: 0, auto_lock_minutes: 0, settings_version: serverSettingsVersion }});
        await flush();
        const separatedMsgs = {{
          policySaved: hasText(byId['vs-policy-msg'], 'vlt_set_saved'),
          rotShortErr: hasText(byId['vs-rotation-msg'], 'vlt_setup_short'),
          draftKept: byId['vs-rot-new'].value === 'short',
        }};

        // R20 Finding #1A: Reopen Settings while recheck is in flight keeps info style (not err)
        statusQueue.length = 0;
        byId['vs-autolock'].value = '5';
        await byId['vs-save-btn'].onclick();
        await flush();
        closeAllModals();
        openVaultSettingsModal();
        const reopenRecheck = {{
          isInfo: byId['vs-policy-msg'].className.includes('info'),
          isErr: byId['vs-policy-msg'].className.includes('err'),
          hasText: hasText(byId['vs-policy-msg'], 'vlt_set_rechecking'),
        }};
        statusQueue.shift().reject(new Error('recheck down'));
        await flush();

        // R20 Finding #1B: Reopen Settings during held Rotate 403 while policy unconfirmed preserves #vs-policy-msg + Retry
        rotMode = 'hold_403';
        byId['vs-rot-cur'].value = 'WrongPass!9';
        byId['vs-rot-new'].value = 'NewValid!99';
        const pRot = byId['vs-rot-btn'].onclick();
        await flush();
        closeAllModals();
        openVaultSettingsModal();
        rotQueue.shift()();
        await pRot;
        await flush();
        const reopenRotUnconfirmed = {{
          recheckVisible: byId['vs-recheck-btn'].style.display === '',
          policyVisible: byId['vs-policy-msg'].style.display === 'block',
          policyIsErr: byId['vs-policy-msg'].className.includes('err'),
          policyText: hasText(byId['vs-policy-msg'], 'vlt_set_unconfirmed'),
          rotErr: hasText(byId['vs-rotation-msg'], 'vlt_unlock_err'),
        }};
        rotMode = 'ok';
        statusBehavior = 'ok';
        patchMode = 'ok';

        console.log(JSON.stringify({{
          seqHeaders, strictlyIncreasing, reopenResults, reopenedPolicies, afterOldPoll, afterFreshPoll,
          afterLateRecheckFail, afterNextCleanPoll, lockedOn423,
          versionHeadersSent, savedAfterOff, dirtyEditClearedSaved, pendingSaveWorking, settledSaveOk,
          separatedMsgs, reopenRecheck, reopenRotUnconfirmed,
        }}));
        """
    )
    assert result["strictlyIncreasing"] is True
    assert result["reopenedPolicies"] == [[0, "0", True, True]] * 4
    assert result["reopenResults"] == {
        "recheck_first": {"childCount": 2, "hasBack": True, "hasLock": True},
        "vaults_first": {"childCount": 2, "hasBack": True, "hasLock": True},
    }
    assert result["afterOldPoll"] == {
        "selValue": "0",
        "stateAutoLock": 15,
        "recheckVisible": True,
        "unconfirmedShown": True,
        "syncedShown": False,
    }
    assert result["afterFreshPoll"] == {
        "selValue": "0",
        "stateAutoLock": 0,
        "recheckHidden": True,
        "savedShown": True,
    }
    assert result["afterLateRecheckFail"] == {
        "selValue": "0",
        "recheckHidden": True,
        "savedShown": True,
        "unconfirmedShown": False,
    }
    assert result["afterNextCleanPoll"] == {
        "recheckHidden": True,
        "savedShown": True,
        "unconfirmedShown": False,
    }
    assert result["lockedOn423"] is True
    assert result["versionHeadersSent"] == "0"
    assert result["savedAfterOff"] is True
    assert result["dirtyEditClearedSaved"] is True
    assert result["pendingSaveWorking"] is True
    assert result["settledSaveOk"] is True
    assert result["separatedMsgs"] == {
        "policySaved": True,
        "rotShortErr": True,
        "draftKept": True,
    }
    assert result["reopenRecheck"] == {"isInfo": True, "isErr": False, "hasText": True}
    assert result["reopenRotUnconfirmed"] == {
        "recheckVisible": True,
        "policyVisible": True,
        "policyIsErr": True,
        "policyText": True,
        "rotErr": True,
    }


def _extract_qr_and_totp_js() -> tuple[str, str, str]:
    max_start = PANEL.index("const MAX_QR_IMAGE_BYTES =")
    max_end = PANEL.index("\n", max_start)
    max_line = PANEL[max_start:max_end]

    dec_start = PANEL.index("async function decodeQrImageFile(")
    dec_end = PANEL.index('const TOTP_LOCK_MARKER_KEY = "foxprofile.totpLockUnresolved";')
    decode_fn = PANEL[dec_start:dec_end]

    totp_end = PANEL.index(
        "// --- Unified Secrets Vault V1 (Phase 3 — 3-Pane Obra Nova UI) ----------------"
    )
    totp_block = PANEL[dec_end:totp_end]

    api_start = PANEL.index("function totpApi(method, path, body, opts = {})")
    api_end = PANEL.index("\nasync function _writeVaultClipboard", api_start)
    totp_api_fn = PANEL[api_start:api_end]

    return f"{max_line}\n{decode_fn}", totp_block, totp_api_fn


def test_totp_qr_drop_and_paste_auth_and_guards():
    decode_js, totp_block, totp_api_fn = _extract_qr_and_totp_js()
    result = run_js(
        f"""
        const makeClassList = () => {{
          const s = new Set();
          return {{
            add: (...xs) => xs.forEach((x) => s.add(x)),
            remove: (...xs) => xs.forEach((x) => s.delete(x)),
            contains: (x) => s.has(x),
          }};
        }};
        const makeEl = (tag, props = {{}}, ...children) => {{
          const el = {{
            tag,
            id: props.id || '',
            type: props.type || '',
            value: props.value || '',
            placeholder: props.placeholder || '',
            className: props.class || '',
            style: {{ display: '', width: '' }},
            textContent: '',
            children: [],
            classList: makeClassList(),
            dataset: {{}},
            isConnected: true,
            disabled: Boolean(props.disabled),
            setAttribute() {{}},
            removeAttribute() {{}},
            addEventListener(k, fn) {{ el['on' + k] = fn; }},
            removeEventListener() {{}},
            contains(other) {{
              if (other === el) return true;
              return el.children.some((c) => c && typeof c === 'object' && c.contains?.(other));
            }},
            click() {{ if (typeof el.onclick === 'function') el.onclick({{ preventDefault() {{}}, stopPropagation() {{}} }}); }},
            replaceChildren(...xs) {{
              el.children = xs.flat().filter((x) => x !== null && x !== undefined);
              el.textContent = el.children.map((x) => (typeof x === 'string' ? x : (x.textContent || ''))).join('');
            }},
            querySelectorAll() {{ return []; }},
            focus() {{}},
          }};
          for (const [k, v] of Object.entries(props)) {{
            if (k.startsWith('on')) el[k] = v;
          }}
          el.replaceChildren(...children);
          if (el.id) byId[el.id] = el;
          return el;
        }};
        const findNodes = (root, pred, out = []) => {{
          if (!root || typeof root !== 'object') return out;
          if (pred(root)) out.push(root);
          for (const c of root.children || []) findNodes(c, pred, out);
          return out;
        }};
        const makeEvent = (extra = {{}}) => {{
          const ev = {{
            defaultPrevented: false,
            stopped: false,
            preventDefault() {{ ev.defaultPrevented = true; }},
            stopPropagation() {{ ev.stopped = true; }},
            ...extra,
          }};
          return ev;
        }};
        const makeBus = () => {{
          const map = new Map();
          return {{
            addEventListener(type, fn) {{
              if (!map.has(type)) map.set(type, []);
              map.get(type).push(fn);
            }},
            removeEventListener(type, fn) {{
              const arr = map.get(type);
              if (!arr) return;
              const idx = arr.indexOf(fn);
              if (idx >= 0) arr.splice(idx, 1);
            }},
            dispatch(type, ev) {{
              for (const fn of [...(map.get(type) || [])]) fn(ev);
              return ev;
            }},
            count(type) {{ return (map.get(type) || []).length; }},
          }};
        }};

        let fileReadCount = 0;
        let holdFileRead = null;
        class FileReader {{
          readAsDataURL(f) {{
            fileReadCount += 1;
            const b64 = `data:image/png;base64,${{f && f.name ? f.name : 'img'}}`;
            Promise.resolve().then(async () => {{
              if (holdFileRead) await holdFileRead(f);
              this.result = b64;
              if (typeof this.onload === 'function') this.onload();
            }});
          }}
        }}

        let byId = {{}};
        let modalRoot = null;
        let modalOpts = {{}};
        const winBus = makeBus();
        const docBus = makeBus();
        const window = {{
          addEventListener: (...a) => winBus.addEventListener(...a),
          removeEventListener: (...a) => winBus.removeEventListener(...a),
        }};
        const document = {{
          addEventListener: (...a) => docBus.addEventListener(...a),
          removeEventListener: (...a) => docBus.removeEventListener(...a),
        }};
        const $ = (id) => byId[id] || null;
        const h = makeEl;
        const icon = () => makeEl('span');
        const field = (lbl, inp) => makeEl('div', {{}}, makeEl('label', {{}}, lbl), inp);
        const t = (k, vars) => (vars ? `${{k}}:${{JSON.stringify(vars)}}` : k);
        const enc = encodeURIComponent;
        const toast = () => {{}};
        const clearToast = () => {{}};
        const profiles = [{{ name: 'one' }}, {{ name: 'two' }}];
        const pendingModals = new Set();
        let tickCb = null;
        const setInterval = (fn) => {{ tickCb = fn; return 1; }};
        const clearInterval = () => {{ tickCb = null; }};
        const setTimeout = () => 1;
        const clearTimeout = () => {{}};
        let refreshCalls = 0;
        const refresh = () => {{ refreshCalls += 1; }};
        const modal = (builder, opts = {{}}) => {{
          modalOpts = opts;
          modalRoot = builder(() => {{
            modalRoot = null;
            modalOpts = {{}};
          }});
        }};

        let vaultSessionToken = null;
        let totpSessionToken = null;
        let calls = [];
        let serverLocked = false;
        let serverPaired = true;
        let serverEncrypted = true;
        let serverEntries = [];
        let holdDecode = null;
        let decodeHandler = null;
        let holdStatus = null;
        let importHook = null;

        const api = async (method, path, body, opts = {{}}) => {{
          const headers = {{ ...(opts.extraHeaders || {{}}) }};
          calls.push({{ method, path, headers, body }});
          if (path === '/totp/status') {{
            if (holdStatus) await holdStatus();
            return {{
              encrypted: serverEncrypted,
              paired: serverPaired,
              locked: serverLocked,
              entry_count: serverEntries.length || 1,
              groups: [],
              unsynced_profiles: 0,
            }};
          }}
          if (path.startsWith('/totp/entries')) {{
            return {{ entries: serverEntries, encrypted: serverEncrypted, groups: [], unsynced_profiles: 0, running_profiles: [] }};
          }}
          if (method === 'POST' && path === '/totp/unlock') {{
            serverLocked = false;
            return {{ locked: false, encrypted: true, paired: serverPaired, totp_session_token: 'ttok' }};
          }}
          if (method === 'POST' && path === '/totp/decode-qr') {{
            if (decodeHandler) return decodeHandler(body, headers);
            if (holdDecode) await holdDecode();
            if (serverPaired && !headers['X-Vault-Session']) {{
              throw Object.assign(new Error('session_required'), {{ status: 423 }});
            }}
            if (!serverPaired && serverEncrypted && !headers['X-Totp-Session']) {{
              throw Object.assign(new Error('session_required'), {{ status: 423 }});
            }}
            return {{ payloads: ['otpauth://totp/Google:a@b.com?secret=JBSWY3DPEHPK3PXP&issuer=Google'] }};
          }}
          if (method === 'POST' && path === '/totp/import') {{
            if (importHook) importHook(body);
            return {{ imported: 1, skipped: 0, errors: [] }};
          }}
          return {{}};
        }};

        {totp_api_fn}
        {decode_js}
        {totp_block}

        const flush = async (n = 30) => {{ for (let i = 0; i < n; i++) await Promise.resolve(); }};
        const getTabs = () => findNodes(modalRoot, (n) => n.className.split(' ').includes('totp-tab'));
        const getDropZone = () => findNodes(modalRoot, (n) => n.className.split(' ').includes('totp-drop'))[0];
        const getImportPanel = () => findNodes(modalRoot, (n) => n.className === 'totp-panel')[1];
        const isTabActive = (idx) => getTabs()[idx]?.className.includes('active');
        const closeCurrent = () => {{ if (modalOpts.onDismiss) modalOpts.onDismiss(); }};

        // 1. Paired mode: drop onto .totp-drop sends X-Vault-Session, imports, stays unlocked
        byId = {{}}; calls = []; serverPaired = true; serverEncrypted = true; serverLocked = false;
        vaultSessionToken = 'vtok'; totpSessionToken = null;
        openTotpVaultModal();
        await flush();
        getTabs()[1].click();
        const dropZone1 = getDropZone();
        const importPanel1 = getImportPanel();
        const pngFile = {{ name: 'qr.png', type: 'image/png', size: 128 }};
        const ev1Over = makeEvent({{ dataTransfer: {{ types: ['Files'], files: [pngFile], items: [] }} }});
        dropZone1.ondragover(ev1Over);
        const dragAdded = dropZone1.classList.contains('drag');
        const ev1 = makeEvent({{ dataTransfer: {{ types: ['Files'], files: [pngFile], items: [] }} }});
        dropZone1.ondrop(ev1);
        // Simulate bubbling to importPanel and window — must NOT double-import
        importPanel1.ondrop(ev1);
        winBus.dispatch('drop', ev1);
        await flush();
        const s1Decode = calls.filter((c) => c.path === '/totp/decode-qr');
        const s1Import = calls.filter((c) => c.path === '/totp/import');
        const s1 = {{
          dragAdded,
          prevented: ev1Over.defaultPrevented && ev1.defaultPrevented,
          decodeCount: s1Decode.length,
          authHeader: s1Decode[0]?.headers['X-Vault-Session'] || null,
          importCount: s1Import.length,
          backOnCodes: isTabActive(0),
          lockedUi: Boolean(byId['tv-unlock-pw']),
        }};
        closeCurrent();
        const listenersAfterClose = {{
          dragover: winBus.count('dragover'),
          dragleave: winBus.count('dragleave'),
          drop: winBus.count('drop'),
          paste: docBus.count('paste'),
        }};

        // 2. Standalone encrypted mode: sends X-Totp-Session on /totp/decode-qr
        byId = {{}}; calls = []; serverPaired = false; serverEncrypted = true; serverLocked = false;
        vaultSessionToken = null; totpSessionToken = null; totpStandaloneDocAuthed = false;
        openTotpVaultModal();
        await flush();
        byId['tv-unlock-pw'].value = 'legacy-pw';
        await findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit(makeEvent());
        await flush();
        getTabs()[1].click();
        const ev2 = makeEvent({{ dataTransfer: {{ types: ['Files'], files: [pngFile], items: [] }} }});
        getDropZone().ondrop(ev2);
        await flush();
        const s2Decode = calls.filter((c) => c.path === '/totp/decode-qr');
        const s2 = {{
          decodeCount: s2Decode.length,
          totpHeader: s2Decode[0]?.headers['X-Totp-Session'] || null,
          importCount: calls.filter((c) => c.path === '/totp/import').length,
          backOnCodes: isTabActive(0),
        }};
        closeCurrent();

        // 3. Empty MIME file (macOS drag) + dataTransfer.items fallback
        byId = {{}}; calls = []; serverPaired = true; serverEncrypted = true; serverLocked = false;
        vaultSessionToken = 'vtok'; totpSessionToken = null;
        openTotpVaultModal();
        await flush();
        getTabs()[1].click();
        const macFile = {{ name: 'Screenshot 2026-12-28.png', type: '', size: 256 }};
        const ev3 = makeEvent({{
          dataTransfer: {{
            types: ['Files'],
            files: [],
            items: [{{ kind: 'file', getAsFile: () => macFile }}],
          }},
        }});
        getDropZone().ondrop(ev3);
        await flush();
        const s3 = {{
          decodeCount: calls.filter((c) => c.path === '/totp/decode-qr').length,
          importCount: calls.filter((c) => c.path === '/totp/import').length,
          backOnCodes: isTabActive(0),
        }};
        closeCurrent();

        // 4. Drop on importPanel / window on Add tab imports once; window drop on Codes tab prevents nav without importing
        byId = {{}}; calls = []; serverPaired = true; serverEncrypted = true; serverLocked = false;
        vaultSessionToken = 'vtok';
        openTotpVaultModal();
        await flush();
        const codesDropEv = makeEvent({{ dataTransfer: {{ types: ['Files'], files: [pngFile], items: [] }} }});
        winBus.dispatch('drop', codesDropEv);
        await flush();
        const codesDropImports = calls.filter((c) => c.path === '/totp/import').length;

        getTabs()[1].click();
        const panelEv = makeEvent({{ dataTransfer: {{ types: ['Files'], files: [pngFile], items: [] }} }});
        getImportPanel().ondrop(panelEv);
        winBus.dispatch('drop', panelEv);
        await flush();
        const s4 = {{
          codesPrevented: codesDropEv.defaultPrevented,
          codesDropImports,
          panelPrevented: panelEv.defaultPrevented,
          panelImportCount: calls.filter((c) => c.path === '/totp/import').length,
          backOnCodes: isTabActive(0),
        }};
        closeCurrent();

        // 5. Document paste image on Add tab imports once; plain text paste is NOT prevented
        byId = {{}}; calls = []; serverPaired = true; serverEncrypted = true; serverLocked = false;
        vaultSessionToken = 'vtok';
        openTotpVaultModal();
        await flush();
        getTabs()[1].click();
        const txtPaste = makeEvent({{ clipboardData: {{ items: [{{ kind: 'string', type: 'text/plain', getAsFile: () => null }}] }} }});
        docBus.dispatch('paste', txtPaste);
        const imgPaste = makeEvent({{ clipboardData: {{ items: [{{ kind: 'file', type: 'image/png', getAsFile: () => pngFile }}] }} }});
        getImportPanel().onpaste(imgPaste);
        docBus.dispatch('paste', imgPaste);
        await flush();
        const s5 = {{
          txtPrevented: txtPaste.defaultPrevented,
          imgPrevented: imgPaste.defaultPrevented,
          importCount: calls.filter((c) => c.path === '/totp/import').length,
        }};
        // Also test direct document paste (when importBox isn't focused)
        getTabs()[1].click();
        const docOnlyPaste = makeEvent({{ clipboardData: {{ items: [{{ kind: 'file', type: 'image/png', getAsFile: () => pngFile }}] }} }});
        docBus.dispatch('paste', docOnlyPaste);
        await flush();
        s5.docOnlyPrevented = docOnlyPaste.defaultPrevented;
        s5.totalImports = calls.filter((c) => c.path === '/totp/import').length;
        closeCurrent();

        // 6. Stale lock race: locking while decodeQrImageFile is pending ignores late response
        byId = {{}}; calls = []; serverPaired = false; serverEncrypted = true; serverLocked = false;
        vaultSessionToken = null; totpSessionToken = null; totpStandaloneDocAuthed = false;
        let releaseDecode = null;
        holdDecode = () => new Promise((res) => {{ releaseDecode = res; }});
        openTotpVaultModal();
        await flush();
        byId['tv-unlock-pw'].value = 'legacy-pw';
        await findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit(makeEvent());
        await flush();
        getTabs()[1].click();
        const raceEv = makeEvent({{ dataTransfer: {{ types: ['Files'], files: [pngFile], items: [] }} }});
        getDropZone().ondrop(raceEv);
        await flush(6);
        const lockBtn = findNodes(modalRoot, (n) => n.tag === 'button' && n.children.includes('totp_lock'))[0];
        lockBtn.click();
        await flush();
        if (releaseDecode) releaseDecode();
        holdDecode = null;
        await flush();
        const s6 = {{
          importsAfterLock: calls.filter((c) => c.path === '/totp/import').length,
          staysLocked: Boolean(byId['tv-unlock-pw']),
        }};
        closeCurrent();

        // 7. P1: Destination (group/profile) captured synchronously before any await
        const deferred = () => {{
          let res;
          const p = new Promise((r) => {{ res = r; }});
          return {{ p, res }};
        }};
        const runDestOrder = async (releaseFirst) => {{
          byId = {{}}; calls = []; serverPaired = true; serverEncrypted = true; serverLocked = false; serverEntries = [];
          vaultSessionToken = 'vtok'; totpSessionToken = null;
          const gates = {{}};
          decodeHandler = async (body) => {{
            const tag = String(body.image_base64 || '').split(',').pop();
            gates[tag] = deferred();
            await gates[tag].p;
            return {{ payloads: [`otpauth://totp/${{tag}}:${{tag}}@example.com?secret=JBSWY3DPEHPK3PXP&issuer=${{tag}}`] }};
          }};
          openTotpVaultModal();
          await flush();
          getTabs()[1].click();
          byId['tv-group'].value = 'A';
          byId['tv-profile'].value = 'one';
          winBus.dispatch('drop', makeEvent({{ dataTransfer: {{ types: ['Files'], files: [{{ name: 'qrA.png', type: 'image/png', size: 10 }}], items: [] }} }}));
          await flush(6);
          byId['tv-group'].value = 'B';
          byId['tv-profile'].value = 'two';
          winBus.dispatch('drop', makeEvent({{ dataTransfer: {{ types: ['Files'], files: [{{ name: 'qrB.png', type: 'image/png', size: 10 }}], items: [] }} }}));
          await flush(6);
          if (releaseFirst === 'A') {{
            gates['qrA.png'].res();
            await flush(10);
            gates['qrB.png'].res();
          }} else {{
            gates['qrB.png'].res();
            await flush(10);
            gates['qrA.png'].res();
          }}
          await flush(20);
          const out = calls.filter((c) => c.path === '/totp/import').map((c) => [c.body.text.includes('qrA.png') ? 'A' : 'B', c.body.group, c.body.profile_name]);
          decodeHandler = null;
          closeCurrent();
          return out;
        }};
        const s7OrderAB = await runDestOrder('A');
        const s7OrderBA = await runDestOrder('B');
        // Single drop followed by selection change
        byId = {{}}; calls = []; serverPaired = true; serverEncrypted = true; serverLocked = false; serverEntries = [];
        vaultSessionToken = 'vtok'; totpSessionToken = null;
        let singleGate = null;
        decodeHandler = async () => {{
          singleGate = deferred();
          await singleGate.p;
          return {{ payloads: ['otpauth://totp/E:e@example.com?secret=JBSWY3DPEHPK3PXP&issuer=E'] }};
        }};
        openTotpVaultModal();
        await flush();
        getTabs()[1].click();
        byId['tv-group'].value = 'A';
        byId['tv-profile'].value = 'one';
        docBus.dispatch('paste', makeEvent({{ clipboardData: {{ items: [{{ kind: 'file', type: 'image/png', getAsFile: () => ({{ name: 'qrE.png', type: 'image/png', size: 10 }}) }}] }} }}));
        await flush(6);
        byId['tv-group'].value = 'B';
        byId['tv-profile'].value = 'two';
        singleGate.res();
        await flush(20);
        const s7Single = calls.filter((c) => c.path === '/totp/import').map((c) => [c.body.group, c.body.profile_name]);
        decodeHandler = null;
        closeCurrent();
        const s7 = {{ orderAB: s7OrderAB, orderBA: s7OrderBA, single: s7Single }};

        // 8. P2: Close/lock during local FileReader or delayed BarcodeDetector miss sends 0 fallback POSTs
        // 8a: FileReader + close
        byId = {{}}; calls = []; serverPaired = true; serverEncrypted = true; serverLocked = false; serverEntries = [];
        vaultSessionToken = 'vtok'; totpSessionToken = null;
        let frGate = deferred();
        holdFileRead = () => frGate.p;
        openTotpVaultModal();
        await flush();
        getTabs()[1].click();
        getDropZone().ondrop(makeEvent({{ dataTransfer: {{ types: ['Files'], files: [pngFile], items: [] }} }}));
        await flush(4);
        closeCurrent();
        let r0 = refreshCalls;
        frGate.res();
        await flush(20);
        holdFileRead = null;
        const s8FrClose = {{
          decodeCount: calls.filter((c) => c.path === '/totp/decode-qr').length,
          importCount: calls.filter((c) => c.path === '/totp/import').length,
          refreshDelta: refreshCalls - r0,
        }};

        // 8b: FileReader + lock
        byId = {{}}; calls = []; serverPaired = false; serverEncrypted = true; serverLocked = false; serverEntries = [];
        vaultSessionToken = null; totpSessionToken = null; totpStandaloneDocAuthed = false;
        frGate = deferred();
        holdFileRead = () => frGate.p;
        openTotpVaultModal();
        await flush();
        byId['tv-unlock-pw'].value = 'legacy-pw';
        await findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit(makeEvent());
        await flush();
        getTabs()[1].click();
        getDropZone().ondrop(makeEvent({{ dataTransfer: {{ types: ['Files'], files: [pngFile], items: [] }} }}));
        await flush(4);
        findNodes(modalRoot, (n) => n.tag === 'button' && n.children.includes('totp_lock'))[0].click();
        await flush();
        r0 = refreshCalls;
        frGate.res();
        await flush(20);
        holdFileRead = null;
        const s8FrLock = {{
          decodeCount: calls.filter((c) => c.path === '/totp/decode-qr').length,
          importCount: calls.filter((c) => c.path === '/totp/import').length,
          refreshDelta: refreshCalls - r0,
          staysLocked: Boolean(byId['tv-unlock-pw']),
        }};
        closeCurrent();

        // 8c & 8d: Delayed BarcodeDetector miss + close / lock (closes bitmap, 0 FileReader reads, 0 POSTs)
        const runBdCancel = async (action) => {{
          byId = {{}}; calls = []; fileReadCount = 0; serverEntries = [];
          serverPaired = action === 'close';
          serverEncrypted = true;
          serverLocked = false;
          vaultSessionToken = action === 'close' ? 'vtok' : null;
          totpSessionToken = null;
          totpStandaloneDocAuthed = false;
          let bmpClosed = false;
          const bdGate = deferred();
          const prevCreateBitmap = globalThis.createImageBitmap;
          window.BarcodeDetector = class {{
            async detect() {{
              await bdGate.p;
              return [];
            }}
          }};
          globalThis.createImageBitmap = async () => ({{ close() {{ bmpClosed = true; }} }});
          try {{
            openTotpVaultModal();
            await flush();
            if (action === 'lock') {{
              byId['tv-unlock-pw'].value = 'legacy-pw';
              await findNodes(modalRoot, (n) => n.tag === 'form')[0].onsubmit(makeEvent());
              await flush();
            }}
            getTabs()[1].click();
            getDropZone().ondrop(makeEvent({{ dataTransfer: {{ types: ['Files'], files: [pngFile], items: [] }} }}));
            await flush(6);
            if (action === 'close') {{
              closeCurrent();
            }} else {{
              findNodes(modalRoot, (n) => n.tag === 'button' && n.children.includes('totp_lock'))[0].click();
              await flush();
            }}
            bdGate.res();
            await flush(20);
            const res = {{
              bmpClosed,
              fileReads: fileReadCount,
              decodeCount: calls.filter((c) => c.path === '/totp/decode-qr').length,
              importCount: calls.filter((c) => c.path === '/totp/import').length,
            }};
            if (action === 'lock') res.staysLocked = Boolean(byId['tv-unlock-pw']);
            return res;
          }} finally {{
            delete window.BarcodeDetector;
            if (prevCreateBitmap === undefined) delete globalThis.createImageBitmap;
            else globalThis.createImageBitmap = prevCreateBitmap;
            closeCurrent();
          }}
        }};
        const s8 = {{
          frClose: s8FrClose,
          frLock: s8FrLock,
          bdClose: await runBdCancel('close'),
          bdLock: await runBdCancel('lock'),
        }};

        // 9. P2: 1s poll interleaving during post-import loadState() keeps Codes visible and ignores late paste
        byId = {{}}; calls = []; serverPaired = true; serverEncrypted = true; serverLocked = false; serverEntries = [];
        vaultSessionToken = 'vtok'; totpSessionToken = null;
        openTotpVaultModal();
        await flush();
        getTabs()[1].click();
        let statusGate = null;
        let holdNextStatus = false;
        importHook = () => {{
          holdNextStatus = true;
          serverEntries = [{{
            id: 'e-imp',
            issuer: 'GitHub',
            account: 'poll@example.com',
            group: '',
            profile_name: null,
            favorite: false,
            otp_type: 'totp',
            algorithm: 'SHA1',
            digits: 6,
            period: 30,
            counter: 0,
            code: '123456',
            formatted_code: '123 456',
            remaining: 20,
            badge: {{ glyph: 'G', bg: '#334155', fg: '#FFFFFF' }},
          }}];
        }};
        holdStatus = () => {{
          if (!holdNextStatus) return null;
          holdNextStatus = false;
          statusGate = deferred();
          return statusGate.p;
        }};
        getDropZone().ondrop(makeEvent({{ dataTransfer: {{ types: ['Files'], files: [pngFile], items: [] }} }}));
        await flush(15);
        const s9HeldSync = {{
          codesActive: isTabActive(0),
          addActive: isTabActive(1),
          hasDropZone: Boolean(getDropZone()),
        }};
        // 1s poll fires while the post-import status reply is still held
        if (tickCb) tickCb();
        await flush(10);
        if (statusGate) statusGate.res();
        await flush(20);
        if (tickCb) tickCb();
        await flush(20);
        holdStatus = null;
        importHook = null;
        const latePaste = makeEvent({{ clipboardData: {{ items: [{{ kind: 'file', type: 'image/png', getAsFile: () => pngFile }}] }} }});
        docBus.dispatch('paste', latePaste);
        await flush(10);
        const s9 = {{
          heldSync: s9HeldSync,
          codesActive: isTabActive(0),
          addActive: isTabActive(1),
          hasDropZone: Boolean(getDropZone()),
          hasAccountText: findNodes(modalRoot, (n) => (n.textContent || '').includes('poll@example.com')).length > 0,
          importCount: calls.filter((c) => c.path === '/totp/import').length,
          pastePrevented: latePaste.defaultPrevented,
        }};
        closeCurrent();

        console.log(JSON.stringify({{ s1, listenersAfterClose, s2, s3, s4, s5, s6, s7, s8, s9 }}));
        """
    )
    assert result["s1"] == {
        "dragAdded": True,
        "prevented": True,
        "decodeCount": 1,
        "authHeader": "vtok",
        "importCount": 1,
        "backOnCodes": True,
        "lockedUi": False,
    }
    assert result["listenersAfterClose"] == {
        "dragover": 0,
        "dragleave": 0,
        "drop": 0,
        "paste": 0,
    }
    assert result["s2"] == {
        "decodeCount": 1,
        "totpHeader": "ttok",
        "importCount": 1,
        "backOnCodes": True,
    }
    assert result["s3"] == {
        "decodeCount": 1,
        "importCount": 1,
        "backOnCodes": True,
    }
    assert result["s4"] == {
        "codesPrevented": True,
        "codesDropImports": 0,
        "panelPrevented": True,
        "panelImportCount": 1,
        "backOnCodes": True,
    }
    assert result["s5"] == {
        "txtPrevented": False,
        "imgPrevented": True,
        "importCount": 1,
        "docOnlyPrevented": True,
        "totalImports": 2,
    }
    assert result["s6"] == {
        "importsAfterLock": 0,
        "staysLocked": True,
    }
    assert result["s7"] == {
        "orderAB": [["A", "A", "one"], ["B", "B", "two"]],
        "orderBA": [["B", "B", "two"], ["A", "A", "one"]],
        "single": [["A", "one"]],
    }
    assert result["s8"] == {
        "frClose": {"decodeCount": 0, "importCount": 0, "refreshDelta": 0},
        "frLock": {
            "decodeCount": 0,
            "importCount": 0,
            "refreshDelta": 0,
            "staysLocked": True,
        },
        "bdClose": {
            "bmpClosed": True,
            "fileReads": 0,
            "decodeCount": 0,
            "importCount": 0,
        },
        "bdLock": {
            "bmpClosed": True,
            "fileReads": 0,
            "decodeCount": 0,
            "importCount": 0,
            "staysLocked": True,
        },
    }
    assert result["s9"] == {
        "heldSync": {"codesActive": True, "addActive": False, "hasDropZone": False},
        "codesActive": True,
        "addActive": False,
        "hasDropZone": False,
        "hasAccountText": True,
        "importCount": 1,
        "pastePrevented": False,
    }


def test_core_manager_obra_nova_and_onboarding():
    cores_js = PANEL[
        PANEL.index("let _openCoresOnClose = null;") : PANEL.index(
            "function openExtensionSettingsModal"
        )
    ]
    editor_start = PANEL.index("function openEditor(p)")
    editor_end = PANEL.index("function geoLines(")
    editor_js = PANEL[editor_start:editor_end]
    i18n_js = (
        PANEL[PANEL.index("const I18N = {") : PANEL.index("let lang =")]
        + "\n"
        + PANEL[PANEL.index("Object.assign(I18N.en, {") : PANEL.index("const PAGE_SIZES =")]
    )
    result = run_js(
        f"""
        {i18n_js}
        let lang = 'en';
        const t = (k, vars = {{}}) => {{
          let s = (I18N[lang] && I18N[lang][k]) ?? (I18N.en && I18N.en[k]) ?? k;
          for (const [vk, vv] of Object.entries(vars)) s = s.replaceAll('{{' + vk + '}}', String(vv));
          return s;
        }};
        function makeEl(tag, attrs = {{}}, ...children) {{
          const el = {{
            tag,
            className: attrs.class || '',
            attrs: {{}},
            dataset: {{}},
            children: [],
            isConnected: true,
            disabled: Boolean(attrs.disabled),
            checked: Boolean(attrs.checked),
            value: attrs.value ?? '',
            textContent: '',
            options: [],
            style: {{}},
            addEventListener(ev, fn) {{ this['on' + ev] = fn; }},
            setAttribute(k, v) {{ this.attrs[k] = String(v); }},
            removeAttribute(k) {{ delete this.attrs[k]; }},
            replaceChildren(...next) {{
              this.children = [];
              this.options = [];
              for (const c of next.flat()) {{
                if (c === null || c === undefined || c === false) continue;
                if (typeof c === 'string' || typeof c === 'number') this.children.push({{ tag: '#text', textContent: String(c), children: [] }});
                else {{
                  this.children.push(c);
                  if (c.tag === 'option') this.options.push(c);
                }}
              }}
              this.textContent = this.children.map((c) => c.textContent || '').join('');
              if (this.tag === 'select' && !this.options.some((o) => o.value === this.value) && this.options.length) {{
                this.value = this.options[0].value;
              }}
            }},
            focus() {{}},
            querySelector() {{ return null; }},
          }};
          for (const [k, v] of Object.entries(attrs)) {{
            if (k === 'class') el.className = v;
            else if (k === 'onclick' || k === 'onchange' || k === 'oninput' || k === 'onsubmit') el[k] = v;
            else if (k.startsWith('data-')) el.attrs[k] = String(v);
            else if (k !== 'disabled' && k !== 'checked' && k !== 'value' && k !== 'selected') el.attrs[k] = String(v);
          }}
          if (attrs.id) byId[attrs.id] = el;
          if (attrs.value !== undefined) el.value = String(attrs.value);
          el.replaceChildren(...children);
          return el;
        }}
        function findAll(root, pred, out = []) {{
          if (!root || typeof root !== 'object') return out;
          if (pred(root)) out.push(root);
          for (const c of (root.children || [])) findAll(c, pred, out);
          return out;
        }}
        let byId = {{}};
        let modalRoot = {{ lastElementChild: null, children: [] }};
        const $ = (id) => (id === 'modal-root' ? modalRoot : byId[id] || null);
        const h = makeEl;
        const icon = (name) => makeEl('svg', {{ 'data-icon': name }});
        const modalHead = (title, sub, close) => makeEl('div', {{ class: 'modal-head' }}, makeEl('h2', {{}}, title), makeEl('p', {{}}, sub));
        const field = (label, input, hint) => makeEl('div', {{ class: 'field' }}, makeEl('label', {{}}, label), input, hint ? makeEl('div', {{ class: 'hint' }}, hint) : null);
        const enc = encodeURIComponent;
        const toast = () => {{}};
        const pendingModals = new Set();
        let authEpoch = 1;
        let hostOS = 'macos';
        let chromeDefaultMajor = '158';
        let profiles = [];
        let extensions = [];
        const panelHardware = {{}};
        const document = {{ activeElement: null }};
        let modalTree = null;
        let lastModalOpts = null;
        const modal = (build, opts = {{}}) => {{
          lastModalOpts = opts;
          const close = () => {{
            modalRoot.lastElementChild = null;
            if (typeof opts.onClose === 'function') opts.onClose();
          }};
          modalTree = build(close);
          modalRoot.lastElementChild = modalTree;
        }};
        let coresResponse = {{
          cores: [
            {{ engine: 'camoufox', selected_version: '159.0-beta.48', installed: true }},
            {{ engine: 'chrome', selected_version: '158.0.8127.89', installed: true }},
          ],
          candidates: [
            {{ engine: 'camoufox', version: '159.0-beta.48', size_bytes: 1329434980, staged: false, can_stage: true, can_activate: true, blocked_reason: null, activation_blocked_reason: null }},
            {{ engine: 'chrome', version: '148.0.7778.215', size_bytes: 140187500, staged: false, can_stage: true, can_activate: true, blocked_reason: null, activation_blocked_reason: null }},
            {{ engine: 'chrome', version: '158.0.8127.89', size_bytes: 109460412, staged: true, can_stage: true, can_activate: true, blocked_reason: null, activation_blocked_reason: null }},
            {{ engine: 'chrome', version: '159.0.8154.59', size_bytes: 109902420, staged: false, can_stage: true, can_activate: false, blocked_reason: null, activation_blocked_reason: 'Fury 159 is staged for live Windows/macOS audit; Core Manager activation unlocks after Wave 3 signoff' }},
          ],
          storage_home: '/tmp/ronc-core-staging',
          free_bytes: 53687091200,
          activation_allowed: true,
          activation_blocked_reason: null,
        }};
        let stageStatusResponse = {{ active: false, job: null }};
        let failCores = false;
        const api = async (method, path) => {{
          if (path === '/cores') {{
            if (failCores) throw new Error('offline');
            return JSON.parse(JSON.stringify(coresResponse));
          }}
          if (path === '/cores/stage/status') {{
            return JSON.parse(JSON.stringify(stageStatusResponse));
          }}
          if (path === '/profiles') {{
            return {{ profiles: [{{ name: 'shop-1', engine: 'camoufox', is_running: false }}, {{ name: 'ads-1', engine: 'chrome', is_running: false }}] }};
          }}
          return {{ os_options: {{}}, proxies: [] }};
        }};
        const openExtensionsModal = () => {{}};
        const openProxyPoolModal = () => {{}};
        const normalizeBackupText = (x) => x;
        const computeClientTotp = async () => null;
        const clearInterval = () => {{}};
        const setInterval = () => 1;
        const flush = async (n = 8) => {{ for (let i = 0; i < n; i++) await Promise.resolve(); }};

        {cores_js}
        {editor_js}

        (async () => {{
          // 1. Browser Cores modal layout, short labels, friendly preview call-out, engine mismatch, prune visible
          await openCores();
          const headings = findAll(modalTree, (n) => ['h1', 'h2', 'h3', 'h4'].includes(n.tag)).map((n) => n.textContent);
          const optTexts = byId['core-choice'].options.map((o) => o.textContent);
          const hasFreeSpace = findAll(modalTree, (n) => n.className === 'core-free').map((n) => n.textContent);
          byId['core-choice'].value = 'chrome:159.0.8154.59';
          byId['core-choice'].onchange();
          const previewNote = byId['core-candidate-note'].textContent;
          const previewNoteHidden = byId['core-candidate-note'].className.includes('hidden');
          const resultOnSelect = byId['core-result'].textContent;
          const stageDisabledBeforeAck = byId['core-stage'].disabled;
          byId['core-confirm'].checked = true;
          byId['core-confirm'].onchange();
          const stageEnabledAfterAck = !byId['core-stage'].disabled;
          byId['core-profile'].value = 'shop-1';
          byId['core-profile'].onchange();
          const mismatchText = byId['core-mismatch-note'].textContent;
          const mismatchHidden = byId['core-mismatch-note'].className.includes('hidden');
          const pruneVisible = Boolean(byId['core-prune-ack'] && byId['core-prune']);
          const wideModal = Boolean(lastModalOpts && lastModalOpts.wide);
          const dockIdx = modalTree.children.findIndex((c) => c.attrs && c.attrs.id === 'core-status-dock');
          const bodyIdx = modalTree.children.findIndex((c) => c.className === 'modal-body');
          const dockAboveBody = dockIdx >= 0 && bodyIdx >= 0 && dockIdx < bodyIdx;
          const dockHiddenInitially = byId['core-status-dock'].className.includes('hidden');
          modalRoot.lastElementChild = null;

          // 1b. Reopening Browser Cores while a background stage job runs reconnects live dock & cancel button
          byId = {{}};
          stageStatusResponse = {{
            active: true,
            job: {{
              job_id: 'job-live-1',
              engine: 'camoufox',
              version: '159.0-beta.48',
              status: 'running',
              phase: 'downloading',
              downloaded_bytes: 524288000,
              total_bytes: 1329434980,
              percent: 39.4,
              speed_bps: 10485760,
              eta_seconds: 76,
            }},
          }};
          await openCores();
          const dockRunning = byId['core-status-dock'].className.includes('is-running');
          const dockStatsText = byId['core-status-stats'].textContent;
          const dockHasCancel = Boolean(byId['core-cancel-stage']);
          const dockProgressPct = byId['core-progress-fill'].style.width;
          const phasesCount = byId['core-phases'].children.length;
          const stageBtnBusy = byId['core-stage'].attrs['aria-busy'] === 'true';
          const viErrTitle = I18N.vi.core_status_err_title;
          modalRoot.lastElementChild = null;
          stageStatusResponse = {{ active: false, job: null }};

          // 2. Onboarding in openEditor(null): Camoufox missing -> warning + Open Browser cores + CLI command
          byId = {{}};
          coresResponse.cores[0].installed = false;
          coresResponse.cores[1].installed = false;
          openEditor(null);
          await flush(12);
          const camMissingAttr = byId['f-core-hint'].attrs['data-core-missing'] || '';
          const camMissingHasOpenBtn = Boolean(byId['f-open-cores-btn']);
          const camMissingHasCopyBtn = Boolean(byId['f-copy-camoucat-cmd']);
          const camMissingText = byId['f-core-hint'].textContent;

          // Switch to Chrome while missing -> chrome onboarding note
          byId['f-engine'].value = 'chrome';
          byId['f-engine'].onchange();
          const chrMissingAttr = byId['f-core-hint'].attrs['data-core-missing'] || '';
          const chrMissingText = byId['f-core-hint'].textContent;

          // Camoufox installed -> calm ready note
          byId = {{}};
          coresResponse.cores[0].installed = true;
          openEditor(null);
          await flush(12);
          const camReadyClass = byId['f-core-hint'].className;
          const camReadyText = byId['f-core-hint'].textContent;

          // /cores fails -> no false alarm on Camoufox OR Chrome (#11)
          byId = {{}};
          failCores = true;
          openEditor(null);
          await flush(12);
          const failHidden = byId['f-core-hint'].className.includes('hidden');
          const failCamNoAttr = !byId['f-core-hint'].attrs['data-core-missing'];
          byId['f-engine'].value = 'chrome';
          byId['f-engine'].onchange();
          const failChromeHidden = byId['f-core-hint'].className.includes('hidden');
          const failChromeNoAttr = !byId['f-core-hint'].attrs['data-core-missing'];

          console.log(JSON.stringify({{
            headings,
            optTexts,
            hasFreeSpace,
            previewNote,
            previewNoteHidden,
            resultOnSelect,
            stageDisabledBeforeAck,
            stageEnabledAfterAck,
            mismatchText,
            mismatchHidden,
            pruneVisible,
            wideModal,
            dockAboveBody,
            dockHiddenInitially,
            dockRunning,
            dockStatsText,
            dockHasCancel,
            dockProgressPct,
            phasesCount,
            stageBtnBusy,
            viErrTitle,
            camMissingAttr,
            camMissingHasOpenBtn,
            camMissingHasCopyBtn,
            camMissingText,
            chrMissingAttr,
            chrMissingText,
            camReadyClass,
            camReadyText,
            failHidden,
            failCamNoAttr,
            failChromeHidden,
            failChromeNoAttr,
          }}));
        }})();
        """
    )
    assert result["headings"] == ["Browser cores"]
    assert result["wideModal"] is True
    assert result["pruneVisible"] is True
    assert result["dockAboveBody"] is True
    assert result["dockHiddenInitially"] is True
    assert result["dockRunning"] is True
    assert "500 MB / 1.2 GB" in result["dockStatsText"]
    assert "10 MB/s" in result["dockStatsText"]
    assert result["dockHasCancel"] is True
    assert result["dockProgressPct"] == "39.4%"
    assert result["phasesCount"] == 3
    assert result["stageBtnBusy"] is True
    assert result["viErrTitle"] == "Lỗi thao tác"
    assert "{" not in result["viErrTitle"]
    assert result["hasFreeSpace"] == ["50 GB free"]
    assert all("Wave 3" not in o and "signoff" not in o for o in result["optTexts"])
    assert any("Active · Not staged" in o for o in result["optTexts"])
    assert any("(Preview)" in o for o in result["optTexts"])
    assert any("(Legacy)" in o for o in result["optTexts"])
    assert any("(Default)" in o for o in result["optTexts"])
    assert result["previewNoteHidden"] is False
    assert "Preview build" in result["previewNote"]
    assert "Wave 3" not in result["previewNote"]
    assert result["resultOnSelect"] == ""
    assert result["stageDisabledBeforeAck"] is True
    assert result["stageEnabledAfterAck"] is True
    assert result["mismatchHidden"] is False
    assert "camoufox" in result["mismatchText"] and "chrome" in result["mismatchText"]
    assert result["camMissingAttr"] == "camoufox"
    assert result["camMissingHasOpenBtn"] is True
    assert result["camMissingHasCopyBtn"] is True
    assert "python -m camoucat fetch" in result["camMissingText"]
    assert result["chrMissingAttr"] == "chrome"
    assert "auto-download" in result["chrMissingText"]
    assert result["camReadyClass"] and "calm" in result["camReadyClass"]
    assert "159.0-beta.48" in result["camReadyText"]
    assert result["failHidden"] is True
    assert result["failCamNoAttr"] is True
    assert result["failChromeHidden"] is True
    assert result["failChromeNoAttr"] is True


def test_core_manager_async_races_cancel_prune_and_adoption():
    cores_js = PANEL[
        PANEL.index("let _openCoresOnClose = null;") : PANEL.index(
            "function openExtensionSettingsModal"
        )
    ]
    i18n_js = (
        PANEL[PANEL.index("const I18N = {") : PANEL.index("let lang =")]
        + "\n"
        + PANEL[PANEL.index("Object.assign(I18N.en, {") : PANEL.index("const PAGE_SIZES =")]
    )
    result = run_js(
        f"""
        {i18n_js}
        let lang = 'en';
        const t = (k, vars = {{}}) => {{
          let s = (I18N[lang] && I18N[lang][k]) ?? (I18N.en && I18N.en[k]) ?? k;
          for (const [vk, vv] of Object.entries(vars)) s = s.replaceAll('{{' + vk + '}}', String(vv));
          return s;
        }};
        function deferred() {{
          let resolve, reject;
          const promise = new Promise((res, rej) => {{ resolve = res; reject = rej; }});
          return {{ promise, resolve, reject }};
        }}
        function makeEl(tag, attrs = {{}}, ...children) {{
          const el = {{
            tag,
            className: attrs.class || '',
            attrs: {{}},
            dataset: {{}},
            children: [],
            isConnected: true,
            disabled: Boolean(attrs.disabled),
            checked: Boolean(attrs.checked),
            value: attrs.value ?? '',
            textContent: '',
            options: [],
            style: {{}},
            addEventListener(ev, fn) {{ this['on' + ev] = fn; }},
            setAttribute(k, v) {{ this.attrs[k] = String(v); }},
            removeAttribute(k) {{ delete this.attrs[k]; }},
            replaceChildren(...next) {{
              this.children = [];
              this.options = [];
              for (const c of next.flat()) {{
                if (c === null || c === undefined || c === false) continue;
                if (typeof c === 'string' || typeof c === 'number') this.children.push({{ tag: '#text', textContent: String(c), children: [] }});
                else {{
                  this.children.push(c);
                  if (c.tag === 'option') this.options.push(c);
                }}
              }}
              this.textContent = this.children.map((c) => c.textContent || '').join('');
              if (this.tag === 'select' && !this.options.some((o) => o.value === this.value) && this.options.length) {{
                this.value = this.options[0].value;
              }}
            }},
            focus() {{}},
            querySelector() {{ return null; }},
          }};
          for (const [k, v] of Object.entries(attrs)) {{
            if (k === 'class') el.className = v;
            else if (k === 'onclick' || k === 'onchange' || k === 'oninput' || k === 'onsubmit') el[k] = v;
            else if (k.startsWith('data-')) el.attrs[k] = String(v);
            else if (k !== 'disabled' && k !== 'checked' && k !== 'value' && k !== 'selected') el.attrs[k] = String(v);
          }}
          if (attrs.id) byId[attrs.id] = el;
          if (attrs.value !== undefined) el.value = String(attrs.value);
          el.replaceChildren(...children);
          return el;
        }}
        function findAll(root, pred, out = []) {{
          if (!root || typeof root !== 'object') return out;
          if (pred(root)) out.push(root);
          for (const c of (root.children || [])) findAll(c, pred, out);
          return out;
        }}
        let byId = {{}};
        let modalRoot = {{ lastElementChild: null, children: [] }};
        const $ = (id) => (id === 'modal-root' ? modalRoot : byId[id] || null);
        const h = makeEl;
        const icon = (name) => makeEl('svg', {{ 'data-icon': name }});
        const modalHead = (title, sub) => makeEl('div', {{ class: 'modal-head' }}, makeEl('h2', {{}}, title), makeEl('p', {{}}, sub));
        const toast = () => {{}};
        const pendingModals = new Set();
        let authEpoch = 1;
        let hostOS = 'macos';
        const document = {{ activeElement: null }};
        let modalTree = null;
        let lastClose = null;
        const modal = (build, opts = {{}}) => {{
          const close = () => {{
            modalRoot.lastElementChild = null;
            if (typeof opts.onClose === 'function') opts.onClose();
          }};
          lastClose = close;
          modalTree = build(close);
          modalRoot.lastElementChild = modalTree;
        }};
        let timerQueue = [];
        const setTimeout = (fn) => {{
          const id = timerQueue.length + 1;
          timerQueue.push({{ id, fn, cleared: false }});
          return id;
        }};
        const clearTimeout = (id) => {{
          const row = timerQueue.find((r) => r.id === id);
          if (row) row.cleared = true;
        }};
        const runNextTimer = () => {{
          const row = timerQueue.find((r) => !r.cleared);
          if (!row) throw new Error('No pending poll timer');
          row.cleared = true;
          return row.fn();
        }};
        const flush = async (n = 16) => {{ for (let i = 0; i < n; i++) await Promise.resolve(); }};

        const baseCores = (overrides = {{}}) => ({{
          cores: [
            {{ engine: 'camoufox', selected_version: '159.0-beta.48', installed: true }},
            {{ engine: 'chrome', selected_version: '158.0.8127.89', installed: true }},
          ],
          candidates: [
            {{ engine: 'camoufox', version: '159.0-beta.48', size_bytes: 1329434980, staged: true, can_stage: true, can_activate: true, blocked_reason: null, activation_blocked_reason: null }},
            {{ engine: 'chrome', version: '148.0.7778.215', size_bytes: 140187500, staged: true, can_stage: true, can_activate: true, blocked_reason: null, activation_blocked_reason: null }},
            {{ engine: 'chrome', version: '158.0.8127.89', size_bytes: 109460412, staged: true, can_stage: true, can_activate: true, blocked_reason: null, activation_blocked_reason: null }},
            {{ engine: 'chrome', version: '159.0.8154.59', size_bytes: 109902420, staged: false, can_stage: true, can_activate: false, blocked_reason: null, activation_blocked_reason: 'Wave 3 signoff pending' }},
          ],
          storage_home: '/tmp/ronc-core-staging',
          free_bytes: 53687091200,
          activation_allowed: true,
          activation_blocked_reason: null,
          ...overrides,
        }});
        let apiImpl = async () => ({{}});
        const api = (method, path, body) => apiImpl(method, path, body);

        {cores_js}

        (async () => {{
          const resetModal = () => {{
            if (modalRoot.lastElementChild) modalRoot.lastElementChild = null;
            byId = {{}};
            timerQueue = [];
          }};

          // === P2 #2: Cancel retired synchronously when Job A completes; zero cancel POSTs; late failed cancel cannot re-enable Cancel for Job B ===
          resetModal();
          let cancelCalls = [];
          let refreshHold = null;
          let statusReplies = [];
          apiImpl = async (method, path, body) => {{
            if (path === '/cores') return refreshHold ? refreshHold.promise : baseCores();
            if (path === '/profiles') return {{ profiles: [{{ name: 'shop-1', engine: 'camoufox', is_running: false }}] }};
            if (path === '/cores/stage/status') return statusReplies.shift() || {{ active: false, job: null }};
            if (path === '/cores/stage/cancel') {{
              cancelCalls.push(body);
              return {{ cancelling: true }};
            }}
            return {{}};
          }};
          statusReplies.push({{
            active: true,
            job: {{ job_id: 'job-A', engine: 'camoufox', version: '159.0-beta.48', status: 'running', phase: 'downloading', downloaded_bytes: 100, total_bytes: 1000, percent: 10 }},
          }});
          await openCores();
          const dockActs = findAll(byId['core-status-dock'], (n) => n.className === 'core-status-acts')[0];
          const cancelAttachedBeforeDone = dockActs.children.includes(byId['core-cancel-stage']);
          refreshHold = deferred();
          statusReplies.push({{
            active: false,
            job: {{ job_id: 'job-A', engine: 'camoufox', version: '159.0-beta.48', status: 'done', phase: 'done', downloaded_bytes: 1000, total_bytes: 1000, percent: 100 }},
          }});
          const pollDonePromise = runNextTimer();
          await flush(8);
          const cancelAttachedWhileRefreshing = dockActs.children.includes(byId['core-cancel-stage']);
          const cancelDisabledWhileRefreshing = byId['core-cancel-stage'].disabled;
          await byId['core-cancel-stage'].onclick();
          const cancelCallsAfterDoneClick = cancelCalls.length;
          refreshHold.resolve(baseCores());
          await pollDonePromise;
          await flush(8);
          refreshHold = null;

          // Late failed cancel for Job A must not re-enable Cancel after adopting Job B.
          resetModal();
          const cancelADef = deferred();
          cancelCalls = [];
          statusReplies = [
            {{ active: true, job: {{ job_id: 'job-A', engine: 'camoufox', version: '159.0-beta.48', status: 'running', phase: 'downloading', downloaded_bytes: 100, total_bytes: 1000, percent: 10 }} }},
            {{ active: true, job: {{ job_id: 'job-B', engine: 'chrome', version: '148.0.7778.215', status: 'running', phase: 'downloading', downloaded_bytes: 50, total_bytes: 500, percent: 10 }} }},
          ];
          apiImpl = async (method, path, body) => {{
            if (path === '/cores') return baseCores();
            if (path === '/profiles') return {{ profiles: [] }};
            if (path === '/cores/stage/status') return statusReplies.shift() || {{ active: false, job: null }};
            if (path === '/cores/stage/cancel') {{ cancelCalls.push(body); return cancelADef.promise; }}
            return {{}};
          }};
          await openCores();
          const buttonA = byId['core-cancel-stage'];
          const clickA = buttonA.onclick();
          await runNextTimer();
          await flush(8);
          const adoptedBSelected = byId['core-choice'].value;
          const adoptedBCancelEnabled = !byId['core-cancel-stage'].disabled && byId['core-cancel-stage'] !== buttonA;
          await buttonA.onclick(); // delayed click on the detached button must not target B
          cancelADef.reject(new Error('late timeout'));
          await clickA;
          await flush(8);
          const cancelCallsPayload = cancelCalls;
          // === P2 #5: cross-engine (above), same-engine version change, and unlisted candidate clearing ===
          statusReplies.push({{
            active: true,
            job: {{ job_id: 'job-C', engine: 'chrome', version: '159.0.8154.59', status: 'running', phase: 'downloading', downloaded_bytes: 10, total_bytes: 500, percent: 2 }},
          }});
          await runNextTimer();
          await flush(8);
          const adoptedCSelected = byId['core-choice'].value;
          const adoptedCNoteVisible = !byId['core-candidate-note'].className.includes('hidden');
          statusReplies.push({{
            active: true,
            job: {{ job_id: 'job-D', engine: 'chrome', version: '999.0.0.1', status: 'running', phase: 'downloading', downloaded_bytes: 10, total_bytes: 500, percent: 2 }},
          }});
          await runNextTimer();
          await flush(8);
          const adoptedDSelected = byId['core-choice'].value;
          const adoptedDNoteHidden = byId['core-candidate-note'].className.includes('hidden');

          // A finished, but the single status slot already belongs to a completed B.
          const replaced = [];
          for (const stale of [false, true]) {{
            resetModal();
            const initial = baseCores();
            initial.candidates[0].staged = false;
            const pending = deferred();
            let reads = 0;
            const a = {{ job_id: 'A', engine: 'camoufox', version: '159.0-beta.48', status: 'running' }};
            const b = {{ job_id: 'B', engine: 'chrome', version: '148.0.7778.215', status: 'done' }};
            statusReplies = [{{active:true, job:a}}, {{active:false, job:b}}];
            apiImpl = async (method, path) => {{
              if (path === '/cores') return ++reads === 1 ? initial : pending.promise;
              if (path === '/profiles') return {{profiles: []}};
              if (path === '/cores/stage/status') return statusReplies.shift();
              throw new Error(path);
            }};
            await openCores();
            const poll = runNextTimer();
            await flush();
            const locked = byId['core-refresh'].disabled && byId['core-cancel-stage'].disabled;
            if (stale && reads === 2) pending.reject(new Error('offline'));
            else pending.resolve(baseCores());
            await poll;
            const choice = byId['core-choice'];
            replaced.push({{
              reads, locked, selection: choice.value,
              option: choice.options.find(o => o.value === choice.value).textContent,
              tone: byId['core-status-dock'].className,
              title: byId['core-status-title'].textContent,
              message: byId['core-result'].textContent,
              unlocked: !byId['core-refresh'].disabled && !choice.disabled,
            }});
          }}

          // === P2 #3: Apply awaits refresh before unlock & stale GET cannot overwrite newer Prune ===
          resetModal();
          const applyRefresh = deferred();
          let coresCalls = 0;
          apiImpl = async (method, path) => {{
            if (path === '/cores') {{
              coresCalls += 1;
              if (coresCalls === 1) return baseCores();
              return applyRefresh.promise;
            }}
            if (path === '/profiles') return {{ profiles: [{{ name: 'shop-1', engine: 'camoufox', is_running: false }}] }};
            if (path === '/cores/stage/status') return {{ active: false, job: null }};
            if (path === '/cores/activate') return {{ applied: true, backup_path: '/tmp/bkp.zip' }};
            return {{}};
          }};
          await openCores();
          byId['core-choice'].value = 'camoufox:159.0-beta.48';
          byId['core-profile'].value = 'shop-1';
          byId['core-backup'].checked = true;
          byId['core-apply-ack'].checked = true;
          byId['core-backup'].onchange();
          const applyPromise = byId['core-apply'].onclick();
          await flush(8);
          const refreshDisabledDuringApplyRefresh = byId['core-refresh'].disabled;
          const pruneAckDisabledDuringApplyRefresh = byId['core-prune-ack'].disabled;
          const staleAfterPrune = baseCores();
          staleAfterPrune.candidates[1].staged = true;
          applyRefresh.resolve(staleAfterPrune);
          await applyPromise;
          await flush(8);
          const refreshEnabledAfterApplyRefresh = !byId['core-refresh'].disabled;

          // Also verify refreshSeq drops a stale earlier refresh resolved after a newer refresh.
          resetModal();
          const firstRefresh = deferred();
          const secondRefresh = deferred();
          let rc = 0;
          apiImpl = async (method, path) => {{
            if (path === '/cores') {{
              rc += 1;
              if (rc === 1) return baseCores();
              if (rc === 2) return firstRefresh.promise;
              return secondRefresh.promise;
            }}
            if (path === '/profiles') return {{ profiles: [] }};
            if (path === '/cores/stage/status') return {{ active: false, job: null }};
            if (path === '/cores/prune') return {{ pruned: true, removed_cores: ['chrome:148.0.7778.215'], removed_backups: 0 }};
            return {{}};
          }};
          await openCores();
          const staleRefreshPromise = byId['core-refresh'].onclick();
          await flush(4);
          byId['core-prune-ack'].checked = true;
          byId['core-prune'].disabled = false;
          const pruneSeqPromise = byId['core-prune'].onclick();
          await flush(4);
          const freshAfterPrune = baseCores();
          freshAfterPrune.candidates[1].staged = false;
          secondRefresh.resolve(freshAfterPrune);
          await pruneSeqPromise;
          await flush(4);
          const staleData = baseCores();
          staleData.candidates[1].staged = true;
          firstRefresh.resolve(staleData);
          await staleRefreshPromise;
          await flush(4);
          const chr148OptAfterStaleResolve = byId['core-choice'].options.find((o) => o.value === 'chrome:148.0.7778.215').textContent;
          resetModal();
          let pruneCoresCount = 0;
          const afterPruneNoCache = baseCores({{
            cores: [
              {{ engine: 'camoufox', selected_version: null, installed: false }},
              {{ engine: 'chrome', selected_version: '158.0.8127.89', installed: true }},
            ],
            candidates: [
              {{ engine: 'camoufox', version: '159.0-beta.48', size_bytes: 1329434980, staged: false, can_stage: true, can_activate: true, blocked_reason: null, activation_blocked_reason: null }},
              {{ engine: 'chrome', version: '148.0.7778.215', size_bytes: 140187500, staged: false, can_stage: true, can_activate: true, blocked_reason: null, activation_blocked_reason: null }},
            ],
          }});
          apiImpl = async (method, path) => {{
            if (path === '/cores') {{
              pruneCoresCount += 1;
              return pruneCoresCount === 1 ? baseCores() : afterPruneNoCache;
            }}
            if (path === '/profiles') return {{ profiles: [] }};
            if (path === '/cores/stage/status') return {{ active: false, job: null }};
            if (path === '/cores/prune') return {{ pruned: true, removed_cores: ['camoufox:159.0-beta.48'], removed_backups: 0 }};
            return {{}};
          }};
          await openCores();
          byId['core-prune-ack'].checked = true;
          byId['core-prune-ack'].onchange();
          await byId['core-prune'].onclick();
          await flush(8);
          const camCardNoCache = findAll(modalTree, (n) => n.attrs && n.attrs['data-core'] === 'camoufox')[0].textContent;
          const camOptNoCache = byId['core-choice'].options.find((o) => o.value === 'camoufox:159.0-beta.48').textContent;

          // Prune with separate active cache stays Installed.
          resetModal();
          let p2Count = 0;
          const afterPruneActiveCache = baseCores({{
            cores: [
              {{ engine: 'camoufox', selected_version: '159.0-beta.48', installed: true }},
              {{ engine: 'chrome', selected_version: '158.0.8127.89', installed: true }},
            ],
            candidates: [
              {{ engine: 'camoufox', version: '159.0-beta.48', size_bytes: 1329434980, staged: false, can_stage: true, can_activate: true, blocked_reason: null, activation_blocked_reason: null }},
            ],
          }});
          apiImpl = async (method, path) => {{
            if (path === '/cores') {{
              p2Count += 1;
              return p2Count === 1 ? baseCores() : afterPruneActiveCache;
            }}
            if (path === '/profiles') return {{ profiles: [] }};
            if (path === '/cores/stage/status') return {{ active: false, job: null }};
            if (path === '/cores/prune') return {{ pruned: true, removed_cores: ['camoufox:159.0-beta.48'], removed_backups: 0 }};
            return {{}};
          }};
          await openCores();
          byId['core-prune-ack'].checked = true;
          byId['core-prune-ack'].onchange();
          await byId['core-prune'].onclick();
          await flush(8);
          const camCardActiveCache = findAll(modalTree, (n) => n.attrs && n.attrs['data-core'] === 'camoufox')[0].textContent;
          const camOptActiveCache = byId['core-choice'].options.find((o) => o.value === 'camoufox:159.0-beta.48').textContent;

          // Prune succeeds but follow-up /cores refresh fails -> card marked missing/stale, NOT Installed or Active · Not staged.
          resetModal();
          let p3Count = 0;
          apiImpl = async (method, path) => {{
            if (path === '/cores') {{
              p3Count += 1;
              if (p3Count === 1) return baseCores();
              throw new Error('refresh boom');
            }}
            if (path === '/profiles') return {{ profiles: [] }};
            if (path === '/cores/stage/status') return {{ active: false, job: null }};
            if (path === '/cores/prune') return {{ pruned: true, removed_cores: ['camoufox:159.0-beta.48'], removed_backups: 0 }};
            return {{}};
          }};
          await openCores();
          byId['core-prune-ack'].checked = true;
          byId['core-prune-ack'].onchange();
          await byId['core-prune'].onclick();
          await flush(8);
          const camCardStale = findAll(modalTree, (n) => n.attrs && n.attrs['data-core'] === 'camoufox')[0].textContent;
          const camOptStale = byId['core-choice'].options.find((o) => o.value === 'camoufox:159.0-beta.48').textContent;
          const staleDockMsg = byId['core-result'].textContent;

          // === #2: Card errors suppress expected OS limits on healthy Win/Linux, preserve foreign-OS, dedup stack drift ===
          const cardErrsFor = async (inv) => {{
            resetModal();
            apiImpl = async (method, path) => {{
              if (path === '/cores') return inv;
              if (path === '/profiles') return {{ profiles: [] }};
              if (path === '/cores/stage/status') return {{ active: false, job: null }};
              return {{}};
            }};
            await openCores();
            const card = findAll(modalTree, (n) => n.attrs && n.attrs['data-core'] === 'chrome')[0];
            return findAll(card, (n) => n.className === 'core-stat-err').map((n) => n.textContent);
          }};
          const winHealthyErrs = await cardErrsFor(baseCores({{
            candidates: [
              {{ engine: 'chrome', version: '148.0.7778.215', size_bytes: 1, staged: false, can_stage: true, can_activate: false, blocked_reason: null, activation_blocked_reason: null }},
              {{ engine: 'chrome', version: '158.0.8127.89', size_bytes: null, staged: false, can_stage: false, can_activate: false, blocked_reason: 'fingerprint-chromium 158.0.8127.89 has no build for windows-x64; available: macos', activation_blocked_reason: null }},
            ],
          }}));
          const intelMacAllBlockedErrs = await cardErrsFor(baseCores({{
            candidates: [
              {{ engine: 'chrome', version: '148.0.7778.215', size_bytes: null, staged: false, can_stage: false, can_activate: false, blocked_reason: 'Unsupported platform darwin/x86_64 has no build for darwin', activation_blocked_reason: null }},
            ],
          }}));
          const foreignBuildErrs = await cardErrsFor(baseCores({{
            candidates: [
              {{ engine: 'chrome', version: '148.0.7778.215', size_bytes: 1, staged: false, can_stage: true, can_activate: true, blocked_reason: null, activation_blocked_reason: null }},
              {{ engine: 'chrome', version: '999.0.0.1', size_bytes: 1, staged: false, can_stage: false, can_activate: false, blocked_reason: 'Staged chrome 999.0.0.1 belongs to another operating system; RONCPROFILE_CORE_HOME', activation_blocked_reason: null }},
            ],
          }}));
          const stackDriftReason = 'Runtime libraries differ from the reviewed stack; re-review required';
          const stackDriftErrs = await cardErrsFor(baseCores({{
            candidates: [
              {{ engine: 'chrome', version: '148.0.7778.215', size_bytes: 1, staged: false, can_stage: false, can_activate: false, blocked_reason: stackDriftReason, activation_blocked_reason: null }},
              {{ engine: 'chrome', version: '158.0.8127.89', size_bytes: 1, staged: false, can_stage: false, can_activate: false, blocked_reason: stackDriftReason, activation_blocked_reason: null }},
              {{ engine: 'chrome', version: '159.0.8154.59', size_bytes: 1, staged: false, can_stage: false, can_activate: false, blocked_reason: stackDriftReason, activation_blocked_reason: null }},
            ],
          }}));

          // Missing ID or missing running status must not leave a busy dock or mark staged.
          resetModal();
          let startReply = {{ ok: true }};
          apiImpl = async (method, path) => {{
            if (path === '/cores') return baseCores({{
              candidates: [
                {{ engine: 'camoufox', version: '159.0-beta.48', size_bytes: 1329434980, staged: false, can_stage: true, can_activate: true, blocked_reason: null, activation_blocked_reason: null }},
              ],
            }});
            if (path === '/profiles') return {{ profiles: [] }};
            if (path === '/cores/stage/status') return {{ active: false, job: null }};
            if (path === '/cores/stage/start') return startReply;
            return {{}};
          }};
          await openCores();
          byId['core-choice'].value = 'camoufox:159.0-beta.48';
          byId['core-confirm'].checked = true;
          byId['core-confirm'].onchange();
          await byId['core-stage'].onclick();
          await flush(8);
          const noJobDockCls = byId['core-status-dock'].className;
          const noJobResultMatches = byId['core-result'].textContent === I18N.en.core_stage_failed;
          const noJobConfirmChecked = byId['core-confirm'].checked;
          const noJobRefreshDisabled = byId['core-refresh'].disabled;
          const noJobStageDisabled = byId['core-stage'].disabled;
          const noJobStageBusy = Boolean(byId['core-stage'].attrs['aria-busy']);
          const noJobOptText = byId['core-choice'].options.find((o) => o.value === 'camoufox:159.0-beta.48').textContent;
          startReply = {{job_id:'id-only'}};
          byId['core-confirm'].checked = true;
          byId['core-confirm'].onchange();
          await byId['core-stage'].onclick();
          const idOnlyReset = byId['core-status-dock'].className.includes('is-err')
            && byId['core-result'].textContent === I18N.en.core_stage_failed
            && !byId['core-confirm'].checked && !byId['core-refresh'].disabled
            && !byId['core-stage'].attrs['aria-busy'] && byId['core-stage'].disabled
            && !timerQueue.length;

          // Multi-tab Refresh: 409 -> Refresh reconnects to active background stage job, completes, idle Refresh clears dock.
          resetModal();
          let stagedB = false;
          const chromeOption = () => byId['core-choice'].options.find(o => o.value === 'chrome:148.0.7778.215').textContent;
          statusReplies = [
            {{ active: false, job: null }},
            {{ active: true, job: {{ job_id: 'job-tab-b', engine: 'chrome', version: '148.0.7778.215', status: 'running', phase: 'downloading', downloaded_bytes: 50, total_bytes: 500, percent: 10 }} }},
            {{ active: false, job: {{ job_id: 'job-tab-b', engine: 'chrome', version: '148.0.7778.215', status: 'done', staged: true, phase: 'done', downloaded_bytes: 500, total_bytes: 500, percent: 100 }} }},
            {{ active: false, job: null }},
          ];
          apiImpl = async (method, path) => {{
            if (path === '/cores') return baseCores({{
              candidates: [
                {{ engine: 'camoufox', version: '159.0-beta.48', size_bytes: 1329434980, staged: false, can_stage: true, can_activate: true, blocked_reason: null, activation_blocked_reason: null }},
                {{ engine: 'chrome', version: '148.0.7778.215', size_bytes: 140187500, staged: stagedB, can_stage: true, can_activate: true, blocked_reason: null, activation_blocked_reason: null }},
              ],
            }});
            if (path === '/profiles') return {{ profiles: [] }};
            if (path === '/cores/stage/status') return statusReplies.shift() || {{ active: false, job: null }};
            if (path === '/cores/stage/start') throw new Error('Another core download is already running; refresh before retrying');
            return {{}};
          }};
          await openCores();
          byId['core-choice'].value = 'camoufox:159.0-beta.48';
          byId['core-confirm'].checked = true;
          byId['core-confirm'].onchange();
          await byId['core-stage'].onclick();
          await flush(8);
          const refreshErrShown = byId['core-status-dock'].className.includes('is-err')
            && byId['core-result'].textContent.includes('Another core download is already running')
            && !byId['core-refresh'].disabled;
          await byId['core-refresh'].onclick();
          await flush(8);
          const refreshAttachedRunning = byId['core-status-dock'].className.includes('is-running')
            && !byId['core-status-dock'].className.includes('hidden')
            && byId['core-choice'].value === 'chrome:148.0.7778.215'
            && byId['core-refresh'].disabled === true
            && byId['core-choice'].disabled === true
            && !byId['core-cancel-stage'].disabled
            && timerQueue.some((r) => !r.cleared);
          stagedB = true;
          await runNextTimer();
          await flush(8);
          const refreshAttachedDone = byId['core-status-dock'].className.includes('is-ok')
            && byId['core-choice'].value === 'chrome:148.0.7778.215' && chromeOption().includes(I18N.en.core_staged)
            && !byId['core-refresh'].disabled;
          await byId['core-refresh'].onclick();
          await flush(8);
          const refreshIdleCleared = byId['core-status-dock'].className.includes('hidden')
            && !byId['core-refresh'].disabled;

          // Inventory is captured before B finishes. Read once more; a later Prune wins.
          const reconciled = [];
          for (const mode of ['open', 'refresh', 'pruned', 'offline']) {{
            let reads = 0;
            apiImpl = async (method, path) => {{
              if (path === '/cores') {{
                const snapshot = baseCores();
                if (++reads === 2 && mode === 'offline') throw new Error('offline');
                snapshot.candidates[1].staged = reads > 1 && mode !== 'pruned';
                return snapshot;
              }}
              if (path === '/cores/stage/status') return {{active:false, job:{{
                job_id:'B', status:'done', staged:true, engine:'chrome', version:'148.0.7778.215'
              }}}};
              return {{profiles:[]}};
            }};
            if (mode === 'open') {{ resetModal(); await openCores(); }}
            else await byId['core-refresh'].onclick();
            reconciled.push([reads, chromeOption().includes(I18N.en.core_staged),
              byId['core-result'].textContent === I18N.en.core_status_refresh_stale,
              byId['core-refresh'].disabled]);
          }}

          // Unseen background stage error shows once on reopen, suppresses after dismiss/close, resets on new job or authEpoch.
          const bgErrInv = (jobId) => async (method, path) => {{
            if (path === '/cores') return baseCores();
            if (path === '/profiles') return {{ profiles: [] }};
            if (path === '/cores/stage/status') return {{
              active: false,
              job: {{ job_id: jobId, engine: 'camoufox', version: '159.0-beta.48', status: 'error', phase: 'error', error: 'Connection reset' }},
            }};
            return {{}};
          }};
          resetModal();
          apiImpl = bgErrInv('bg-err-1');
          await openCores();
          const bgErr1Visible = byId['core-status-dock'].className.includes('is-err')
            && byId['core-result'].textContent === 'Connection reset';
          byId['core-dismiss-status'].onclick();
          const bgErr1Cleared = byId['core-status-dock'].className.includes('hidden');
          resetModal();
          apiImpl = bgErrInv('bg-err-1');
          await openCores();
          const bgErr1Suppressed = byId['core-status-dock'].className.includes('hidden');
          resetModal();
          apiImpl = bgErrInv('bg-err-2');
          await openCores();
          const bgErr2Visible = byId['core-status-dock'].className.includes('is-err')
            && byId['core-result'].textContent === 'Connection reset';
          lastClose();
          resetModal();
          apiImpl = bgErrInv('bg-err-2');
          await openCores();
          const bgErr2SuppressedAfterClose = byId['core-status-dock'].className.includes('hidden');
          authEpoch += 1;
          resetModal();
          apiImpl = bgErrInv('bg-err-2');
          await openCores();
          const bgErr2ShownAfterRelogin = byId['core-status-dock'].className.includes('is-err');

          // Follow-up /cores failure after Apply or backup-only Prune shows stale hint.
          resetModal();
          let applyReads = 0;
          apiImpl = async (method, path) => {{
            if (path === '/cores') {{
              applyReads += 1;
              if (applyReads === 1) return baseCores();
              throw new Error('cores offline');
            }}
            if (path === '/profiles') return {{ profiles: [{{ name: 'p1', engine: 'camoufox', is_running: false }}] }};
            if (path === '/cores/stage/status') return {{ active: false, job: null }};
            if (path === '/cores/activate') return {{ applied: true, backup_path: '/tmp/bkp-1.zip' }};
            return {{}};
          }};
          await openCores();
          byId['core-choice'].value = 'camoufox:159.0-beta.48';
          byId['core-profile'].value = 'p1';
          byId['core-backup'].checked = true;
          byId['core-apply-ack'].checked = true;
          byId['core-apply-ack'].onchange();
          await byId['core-apply'].onclick();
          await flush(8);
          const applyStaleHintOk = byId['core-status-dock'].className.includes('is-ok')
            && byId['core-result'].textContent.includes('/tmp/bkp-1.zip')
            && byId['core-status-hint'].className === 'core-status-hint'
            && byId['core-status-hint'].textContent === I18N.en.core_status_refresh_stale;

          resetModal();
          let pruneBkpReads = 0;
          apiImpl = async (method, path) => {{
            if (path === '/cores') {{
              pruneBkpReads += 1;
              if (pruneBkpReads === 1) return baseCores();
              throw new Error('cores offline');
            }}
            if (path === '/profiles') return {{ profiles: [] }};
            if (path === '/cores/stage/status') return {{ active: false, job: null }};
            if (path === '/cores/prune') return {{ pruned: true, removed_cores: [], removed_backups: 1 }};
            return {{}};
          }};
          await openCores();
          byId['core-prune-ack'].checked = true;
          byId['core-prune-ack'].onchange();
          await byId['core-prune'].onclick();
          await flush(8);
          const pruneBackupOnlyStaleHintOk = byId['core-status-dock'].className.includes('is-ok')
            && byId['core-result'].textContent.includes('1 old backup(s)')
            && byId['core-status-hint'].className === 'core-status-hint'
            && byId['core-status-hint'].textContent === I18N.en.core_status_refresh_stale;

          console.log(JSON.stringify({{
            replaced, idOnlyReset, reconciled,
            bgErr1Visible, bgErr1Cleared, bgErr1Suppressed, bgErr2Visible, bgErr2SuppressedAfterClose, bgErr2ShownAfterRelogin,
            applyStaleHintOk, pruneBackupOnlyStaleHintOk,
            refreshErrShown,
            refreshAttachedRunning,
            refreshAttachedDone,
            refreshIdleCleared,
            cancelAttachedBeforeDone,
            cancelAttachedWhileRefreshing,
            cancelDisabledWhileRefreshing,
            cancelCallsAfterDoneClick,
            adoptedBSelected,
            adoptedBCancelEnabled,
            cancelCallsPayload,
            adoptedCSelected,
            adoptedCNoteVisible,
            adoptedDSelected,
            adoptedDNoteHidden,
            refreshDisabledDuringApplyRefresh,
            pruneAckDisabledDuringApplyRefresh,
            refreshEnabledAfterApplyRefresh,
            chr148OptAfterStaleResolve,
            camCardNoCache,
            camOptNoCache,
            camCardActiveCache,
            camOptActiveCache,
            camCardStale,
            camOptStale,
            staleDockMsg,
            winHealthyErrs,
            intelMacAllBlockedErrs,
            foreignBuildErrs,
            stackDriftErrs,
            noJobDockCls,
            noJobResultMatches,
            noJobConfirmChecked,
            noJobRefreshDisabled,
            noJobStageDisabled,
            noJobStageBusy,
            noJobOptText,
          }}));
        }})();
        """
    )
    assert result["refreshErrShown"] is True
    assert result["refreshAttachedRunning"] is True
    assert result["refreshAttachedDone"] is True
    assert result["refreshIdleCleared"] is True
    assert result["reconciled"] == [
        [2, True, False, False],
        [2, True, False, False],
        [2, False, False, False],
        [2, False, True, False],
    ]
    assert result["cancelAttachedBeforeDone"] is True
    assert result["cancelAttachedWhileRefreshing"] is False
    assert result["cancelDisabledWhileRefreshing"] is True
    assert result["cancelCallsAfterDoneClick"] == 0
    assert result["cancelCallsPayload"] == [{"job_id": "job-A"}]
    assert result["adoptedBSelected"] == "chrome:148.0.7778.215"
    assert result["adoptedBCancelEnabled"] is True
    assert result["adoptedCSelected"] == "chrome:159.0.8154.59"
    assert result["adoptedCNoteVisible"] is True
    assert result["adoptedDSelected"] == ""
    assert result["adoptedDNoteHidden"] is True
    refreshed, stale = result["replaced"]
    for state in (refreshed, stale):
        assert state["reads"] == 2 and state["locked"] and state["unlocked"]
        assert state["selection"] == "camoufox:159.0-beta.48"
        assert "is-warn" in state["tone"]
        assert state["title"] == "Download result unavailable"
    assert "Staged" in refreshed["option"]
    assert "Inventory refreshed" in refreshed["message"]
    assert "Not staged" in stale["option"]
    assert "Refresh to verify" in stale["message"]
    assert result["idOnlyReset"] is True
    assert result["refreshDisabledDuringApplyRefresh"] is True
    assert result["pruneAckDisabledDuringApplyRefresh"] is True
    assert result["refreshEnabledAfterApplyRefresh"] is True
    assert "Not staged" in result["chr148OptAfterStaleResolve"]
    assert "Staged" not in result["chr148OptAfterStaleResolve"]
    assert "Not installed" in result["camCardNoCache"]
    assert "Not staged" in result["camOptNoCache"]
    assert "Installed" in result["camCardActiveCache"]
    assert "Active · Not staged" in result["camOptActiveCache"]
    assert "Not installed" in result["camCardStale"]
    assert "Refresh to verify" in result["camCardStale"]
    assert "Active · Not staged" not in result["camOptStale"]
    assert "Not staged" in result["camOptStale"]
    assert "Pruned 1 unused core(s)" in result["staleDockMsg"]
    assert result["winHealthyErrs"] == []
    assert len(result["intelMacAllBlockedErrs"]) == 1
    assert "Unsupported platform" in result["intelMacAllBlockedErrs"][0]
    assert result["foreignBuildErrs"] == [
        "999.0.0.1: Staged chrome 999.0.0.1 belongs to another operating system; RONCPROFILE_CORE_HOME"
    ]
    assert result["stackDriftErrs"] == [
        "Runtime libraries differ from the reviewed stack; re-review required"
    ]
    assert "is-err" in result["noJobDockCls"]
    assert result["noJobResultMatches"] is True
    assert result["noJobConfirmChecked"] is False
    assert result["noJobRefreshDisabled"] is False
    assert result["noJobStageDisabled"] is True
    assert result["noJobStageBusy"] is False
    assert "Not staged" in result["noJobOptText"]
    assert result["bgErr1Visible"] is True
    assert result["bgErr1Cleared"] is True
    assert result["bgErr1Suppressed"] is True
    assert result["bgErr2Visible"] is True
    assert result["bgErr2SuppressedAfterClose"] is True
    assert result["bgErr2ShownAfterRelogin"] is True
    assert result["applyStaleHintOk"] is True
    assert result["pruneBackupOnlyStaleHintOk"] is True


def test_vault_recovery_key_and_reset_ui():
    block = _extract_vault_block()
    i18n_js = (
        PANEL[PANEL.index("const I18N = {") : PANEL.index("let lang =")]
        + "\n"
        + PANEL[PANEL.index("Object.assign(I18N.en, {") : PANEL.index("const PAGE_SIZES =")]
    )
    result = run_js(
        f"""
        {i18n_js}
        let lang = 'en';
        const t = (k, vars = {{}}) => {{
          let s = (I18N[lang] && I18N[lang][k]) ?? (I18N.en && I18N.en[k]) ?? k;
          for (const [vk, vv] of Object.entries(vars)) s = s.replaceAll('{{' + vk + '}}', String(vv));
          return s;
        }};
        let byId = {{}};
        const makeClassList = () => {{
          const s = new Set();
          return {{
            add: (...xs) => xs.forEach((x) => s.add(x)),
            remove: (...xs) => xs.forEach((x) => s.delete(x)),
            toggle: (x, f) => (f === undefined ? (s.has(x) ? s.delete(x) : s.add(x)) : (f ? s.add(x) : s.delete(x))),
            contains: (x) => s.has(x),
          }};
        }};
        const makeEl = (tag, attrs = {{}}, ...children) => {{
          const el = {{
            tag,
            id: attrs.id || '',
            type: attrs.type || '',
            value: attrs.value ?? '',
            className: attrs.class || '',
            classList: makeClassList(),
            style: {{ display: attrs.style?.includes('display:block') ? 'block' : attrs.style?.includes('display:none') ? 'none' : '' }},
            attrs: {{}},
            children: [],
            isConnected: true,
            disabled: Boolean(attrs.disabled),
            checked: Boolean(attrs.checked),
            textContent: '',
            addEventListener(k, fn) {{ this['on' + k] = fn; }},
            removeEventListener() {{}},
            setAttribute(k, v) {{ this.attrs[k] = String(v); }},
            removeAttribute(k) {{ delete this.attrs[k]; }},
            focus() {{}},
            querySelector() {{ return null; }},
            querySelectorAll() {{ return []; }},
            remove() {{
              if (this.id && byId[this.id] === this) delete byId[this.id];
              this.isConnected = false;
              for (const c of (this.children || [])) if (typeof c.remove === 'function') c.remove();
            }},
            insertBefore(node, ref) {{
              const idx = this.children.indexOf(ref);
              if (idx >= 0) this.children.splice(idx, 0, node);
              else this.children.push(node);
              return node;
            }},
            replaceChildren(...next) {{
              this.children = [];
              for (const c of next.flat()) {{
                if (c === null || c === undefined || c === false) continue;
                if (typeof c === 'string' || typeof c === 'number') this.children.push({{ tag: '#text', textContent: String(c), children: [] }});
                else this.children.push(c);
              }}
              this.textContent = this.children.map((c) => c.textContent || '').join('');
            }},
          }};
          for (const [k, v] of Object.entries(attrs)) {{
            if (['onclick', 'onchange', 'oninput', 'onsubmit'].includes(k)) el[k] = v;
            else if (k !== 'class' && k !== 'id' && k !== 'type' && k !== 'value' && k !== 'disabled' && k !== 'checked') el.attrs[k] = String(v);
          }}
          if (el.id) byId[el.id] = el;
          el.replaceChildren(...children);
          return el;
        }};
        const overlay = makeEl('div', {{ id: 'vault-overlay' }});
        const modalRoot = makeEl('div', {{ id: 'modal-root' }});
        modalRoot.lastElementChild = null;
        const $ = (id) => (id === 'vault-overlay' ? overlay : id === 'modal-root' ? modalRoot : byId[id] || null);
        const h = makeEl;
        const icon = (n) => makeEl('svg', {{ 'data-icon': n }});
        const field = (lbl, el) => makeEl('div', {{ class: 'field' }}, makeEl('label', {{}}, lbl), el);
        const modalHead = (title) => makeEl('div', {{ class: 'modal-head' }}, makeEl('h2', {{}}, title));
        const enc = encodeURIComponent;
        const toast = () => {{}};
        const refreshTotpCount = () => {{}};
        const window = {{ addEventListener() {{}}, pywebview: null }};
        const document = {{ addEventListener() {{}}, querySelector: () => null, getElementById: $ }};
        const navigator = {{ clipboard: {{ writeText: async () => {{}}, readText: async () => '' }} }};
        let lastDownload = null;
        const download = async (name, text, type) => {{ lastDownload = {{ name, text, type }}; return {{ saved: true, filename: name }}; }};
        let lastModalClose = null;
        const closeAllModals = () => {{ if (lastModalClose) {{ const fn = lastModalClose; lastModalClose = null; fn(); }} modalRoot.lastElementChild = null; }};
        const modal = (build, opts = {{}}) => {{
          const close = () => {{
            modalRoot.lastElementChild = null;
            if (typeof opts.onClose === 'function') opts.onClose();
          }};
          lastModalClose = close;
          const dom = build(close);
          modalRoot.lastElementChild = dom;
        }};
        const calls = [];
        let holdRecGen = null;
        let failRecGen = null;
        let holdReset = null;
        let failReset = null;
        let failSetup = null;
        let lockedStatus = null;
        let failNextStatus = false;
        let nextRecKey = 'RONC-AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-2222';
        const api = async (method, path, body) => {{
          calls.push({{ method, path, body }});
          if (path === '/vault/status') {{
            if (failNextStatus) {{ failNextStatus = false; throw Object.assign(new Error('offline'), {{ status: 503 }}); }}
            if (lockedStatus) return lockedStatus;
            return {{ needs_setup: false, locked: false, corrupted: false, has_recovery_key: true, auto_lock_minutes: 15, item_count: 0 }};
          }}
          if (path === '/vault/setup') {{
            if (failSetup) {{ const err = failSetup; failSetup = null; throw err; }}
            lockedStatus = null;
            return {{ session_token: 'stok1', recovery_key: 'RONC-0000-1111-2222-3333-4444-5555-6666', needs_setup: false, locked: false, corrupted: false, has_recovery_key: true, auto_lock_minutes: 15 }};
          }}
          if (path === '/vault/vaults') return {{ vaults: [] }};
          if (path.startsWith('/vault/items')) return {{ items: [] }};
          if (path.startsWith('/vault/watchtower')) return {{}};
          if (path === '/totp/entries') return {{ entries: [], running_profiles: [] }};
          if (path === '/vault/recover') {{
            lockedStatus = {{ locked: true, encrypted: true, paired: true }};
            return {{ ...lockedStatus, recovered: true, totp_recovered: true }};
          }}
          if (path === '/vault/reset') {{
            if (holdReset) await holdReset();
            if (failReset) {{ const err = failReset; failReset = null; throw err; }}
            lockedStatus = {{ needs_setup: true, setup_state: 'fresh', locked: true }};
            return {{ ...lockedStatus, reset: true, archive_name: 'vault-archived-20261229-test' }};
          }}
          if (path === '/vault/recovery-key') {{
            if (holdRecGen) await holdRecGen();
            if (failRecGen) throw failRecGen;
            return {{ recovery_key: nextRecKey, has_recovery_key: true }};
          }}
          return {{}};
        }};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const setTimeout = () => 1;
        const clearTimeout = () => {{}};
        let totpLockReqSeq = 0;
        let totpLockGen = 0;
        let totpStandaloneDocAuthed = false;
        let totpLockStatus = 'idle';
        let totpLockError = '';
        let vaultSetupAmbiguous = false;
        const _setTotpLockMarker = () => {{}};
        const _clearTotpPendingOp = () => {{}};
        const flush = async (n = 8) => {{ for (let i = 0; i < n; i++) await Promise.resolve(); }};

        {block}

        (async () => {{
          // 1. Recovery banner renders key, downloads kit, clears RAM on lock
          vaultOverlayOpen = true;
          vaultSessionToken = 'vtok';
          vaultStatusState = {{ locked: false, needs_setup: false, corrupted: false, has_recovery_key: true, auto_lock_minutes: 15 }};
          vaultPendingRecoveryKey = 'RONC-1111-2222-3333-4444-5555-6666-7777';
          const banners = renderVaultBanners();
          const hasBanner = banners.some((b) => b.id === 'vlt-recovery-banner');
          await byId['vlt-rec-dl-btn'].onclick();
          const kitOk = Boolean(lastDownload && lastDownload.text.includes('RONC-1111-2222-3333-4444-5555-6666-7777'));
          enterVaultLockedState(null);
          const wipedOnLock = vaultPendingRecoveryKey === null;

          // 2. Locked gate has eye toggle and Forgot Master Password button
          const eyeExists = Boolean(byId['vlt-unlock-pw'] && byId['vlt-unlock-pw-eye'] && byId['vlt-forgot-btn']);
          byId['vlt-unlock-pw-eye'].onclick();
          const eyeShown = byId['vlt-unlock-pw'].type === 'text';
          byId['vlt-unlock-pw-eye'].onclick();
          const eyeHidden = byId['vlt-unlock-pw'].type === 'password';

          // 3. Recovery modal recovers and clears inputs
          byId['vlt-forgot-btn'].onclick();
          byId['vr-key'].value = 'RONC-1111-2222-3333-4444-5555-6666-7777';
          byId['vr-new-pw'].value = 'NewPass!123';
          byId['vr-conf-pw'].value = 'NewPass!123';
          await byId['vr-recover-btn'].onclick();
          await flush();
          const recoverCalled = calls.some((c) => c.path === '/vault/recover');

          // 4. Reset tab requires exact RESET and navigates to setup
          byId['vlt-forgot-btn'].onclick();
          byId['vr-tab-reset'].onclick();
          const resetDisabledBefore = byId['vr-reset-btn'].disabled;
          byId['vr-reset-confirm'].value = 'RESET';
          byId['vr-reset-confirm'].oninput();
          const resetEnabledAfter = !byId['vr-reset-btn'].disabled;
          await byId['vr-reset-btn'].onclick();
          await flush();
          const resetCalled = calls.some((c) => c.path === '/vault/reset' && c.body.confirm_text === 'RESET');
          const backToSetup = Boolean(byId['vlt-setup-pw']);

          // 5. Vault Settings generates Recovery Key, invalidates old banner before dispatch,
          //    tracks vaultRecGenInFlight across close+reopen, preserves open editor drafts (#1,#2,#5)
          vaultSessionToken = 'vtok2';
          vaultStatusState = sanitizeVaultStatus({{ locked: false, needs_setup: false, corrupted: false, has_recovery_key: true, auto_lock_minutes: 15 }});
          vaultPendingRecoveryKey = 'RONC-OLD0-OLD0-OLD0-OLD0-OLD0-OLD0-OLD0';
          renderVaultWorkspace();
          // Open new-item editor draft and confirm banner dismiss does NOT wipe draft
          vaultEditing = {{ mode: 'create', type: 'login' }};
          renderVaultDetail();
          byId['ve-title'].value = 'Keep Title';
          byId['ve-pass'].value = 'KeepPass!1';
          byId['vlt-rec-dismiss-btn'].onclick();
          const draftKeptOnDismiss = byId['ve-title'].value === 'Keep Title' && byId['ve-pass'].value === 'KeepPass!1';
          // Put old banner back, start Settings key gen, close & reopen while in-flight
          vaultPendingRecoveryKey = 'RONC-OLD0-OLD0-OLD0-OLD0-OLD0-OLD0-OLD0';
          syncVaultBanners();
          openVaultSettingsModal();
          let releaseRecGen = null;
          holdRecGen = () => new Promise((r) => {{ releaseRecGen = r; }});
          byId['vs-rec-cur-pw'].value = 'CurrentPass!1';
          const genPromise = byId['vs-rec-gen-btn'].onclick();
          const oldBannerClearedOnDispatch = !vaultPendingRecoveryKey && !byId['vlt-recovery-banner'];
          const mutexLocksRotAndSave = Boolean(byId['vs-rot-btn'].disabled && byId['vs-save-btn'].disabled && byId['vs-rec-gen-btn'].disabled);
          // Close & reopen Settings while write is in-flight (#2)
          closeAllModals();
          openVaultSettingsModal();
          const mutexPersistsOnReopen = Boolean(byId['vs-rot-btn'].disabled && byId['vs-save-btn'].disabled && byId['vs-rec-gen-btn'].disabled);
          releaseRecGen();
          await genPromise;
          holdRecGen = null;
          await flush();
          const settingsKeyShown = byId['vs-rec-key-val']?.textContent === 'RONC-AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-2222';
          const mutexReleased = Boolean(!byId['vs-rot-btn'].disabled && !byId['vs-save-btn'].disabled && !byId['vs-rec-gen-btn'].disabled);
          const draftKeptOnGen = byId['ve-title'].value === 'Keep Title' && byId['ve-pass'].value === 'KeepPass!1';
          closeAllModals();
          const settingsPwWiped = byId['vs-rec-cur-pw'].value === '';

          // 5b. Uncertain 500 error shows unconfirmed banner, never old key
          nextRecKey = 'RONC-FAIL-FAIL-FAIL-FAIL-FAIL-FAIL-FAIL';
          failRecGen = Object.assign(new Error('boom'), {{ status: 500 }});
          openVaultSettingsModal();
          byId['vs-rec-cur-pw'].value = 'CurrentPass!1';
          await byId['vs-rec-gen-btn'].onclick();
          failRecGen = null;
          const unconfirmedShown = vaultRecGenUnconfirmed === true && vaultPendingRecoveryKey === null && Boolean(byId['vlt-rec-unconfirmed-banner']);
          closeAllModals();

          // 5c. Post-setup failed status refresh keeps workspace + retry + zero secrets in vaultStatusState (#3)
          enterVaultLockedState({{ needs_setup: true, setup_state: 'fresh', locked: true }});
          delete byId['vlt-rail'];
          delete byId['vlt-banners'];
          failNextStatus = true;
          byId['vlt-setup-pw'].value = 'SetupPass!9';
          byId['vlt-setup-conf'].value = 'SetupPass!9';
          await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
          await flush();
          const statusHasNoSecrets = !('recovery_key' in vaultStatusState) && !('session_token' in vaultStatusState);
          const loadRetryVisible = Boolean(byId['vlt-load-retry-banner'] && byId['vlt-recovery-banner']);
          await byId['vlt-load-retry-btn'].onclick();
          await flush();
          const loadRetryCleared = !overlay.children.some((c) => c.id === 'vlt-banners' && (c.children || []).some((b) => b.id === 'vlt-load-retry-banner')) && vaultLoadError === '';
          resetVaultSessionState({{ closeOverlay: true }});
          const teardownClean = vaultPendingRecoveryKey === null && !('recovery_key' in vaultStatusState) && !('session_token' in vaultStatusState);

          // 6. Recovery modal eye toggle remasks on tab switch & freezes tabs during submit (#6,#7)
          vaultOverlayOpen = true;
          enterVaultLockedState({{ needs_setup: false, locked: true, encrypted: true, paired: true }});
          byId['vlt-forgot-btn'].onclick();
          byId['vr-new-pw-eye'].onclick();
          const recEyeShown = byId['vr-new-pw'].type === 'text';
          byId['vr-tab-reset'].onclick();
          byId['vr-tab-recover'].onclick();
          const recEyeRemasked = byId['vr-new-pw'].type === 'password' && byId['vr-new-pw-eye'].attrs['aria-label'] === t('acct_pw_show');
          byId['vr-new-pw-eye'].onclick();
          const recEyeFirstClickWorks = byId['vr-new-pw'].type === 'text';
          byId['vr-tab-reset'].onclick();
          byId['vr-reset-confirm'].value = 'RESET';
          byId['vr-reset-confirm'].oninput();
          let releaseReset = null;
          holdReset = () => new Promise((r) => {{ releaseReset = r; }});
          const resetPromise = byId['vr-reset-btn'].onclick();
          const tabsFrozenWhileBusy = Boolean(byId['vr-tab-recover'].disabled && byId['vr-tab-reset'].disabled);
          // Even if modal closed while in flight, completion still transitions locked gate to setup
          closeAllModals();
          releaseReset();
          await resetPromise;
          holdReset = null;
          await flush();
          const resetCompletedAfterClose = Boolean(byId['vlt-setup-pw']);

          // 7. 409 reset_unverified on reset (while status is fresh) and setup shows vlt_reset_incomplete
          const findGateMsg = () => {{
            const stack = [...(overlay.children || [])];
            while (stack.length) {{
              const n = stack.shift();
              if (!n) continue;
              if (n.id === 'vlt-setup-form') {{
                return (n.children || []).find((c) => c.className?.includes?.('msg'))?.textContent || '';
              }}
              if (Array.isArray(n.children)) stack.push(...n.children);
            }}
            return '';
          }};
          lockedStatus = {{ needs_setup: true, setup_state: 'fresh', locked: true }};
          enterVaultLockedState({{ needs_setup: false, locked: true, encrypted: true, paired: true, corrupted: true }});
          byId['vlt-corrupt-reset-btn'].onclick();
          byId['vr-reset-confirm'].value = 'RESET';
          byId['vr-reset-confirm'].oninput();
          failReset = Object.assign(new Error('reset_unverified'), {{ status: 409, vaultReason: 'reset_unverified' }});
          await byId['vr-reset-btn'].onclick();
          await flush();
          const resetMsgAfter409 = findGateMsg();
          const reset409UsesIncomplete = resetMsgAfter409 === t('vlt_reset_incomplete') && resetMsgAfter409 !== t('vlt_reset_unknown');
          byId['vlt-setup-pw'].value = 'SetupPass!9';
          byId['vlt-setup-conf'].value = 'SetupPass!9';
          failSetup = Object.assign(new Error('reset_unverified'), {{ status: 409, vaultReason: 'reset_unverified' }});
          await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
          await flush();
          const setupMsgAfter409 = findGateMsg();
          const setup409UsesIncomplete = setupMsgAfter409 === t('vlt_reset_incomplete');
          // 7a. Closing AFTER 409 warning is visible still shows warning on reopen in EN and after EN->VI switch
          closeVaultOverlay();
          await openVaultOverlay();
          await flush();
          const reset409KeptOnReopenEn = findGateMsg() === t('vlt_reset_incomplete');
          closeVaultOverlay();
          lang = 'vi';
          await openVaultOverlay();
          await flush();
          const reset409KeptOnReopenVi = findGateMsg() === t('vlt_reset_incomplete') && findGateMsg().includes('Chưa xác nhận được');
          lang = 'en';

          // 7b. 503 reset_unverified preserves incomplete warning across Retry Check & BOTH close timings without replaying Reset
          const resetPostsBefore503 = calls.filter((c) => c.path === '/vault/reset').length;
          lockedStatus = {{ needs_setup: true, setup_state: 'fresh', locked: true }};
          enterVaultLockedState({{ needs_setup: false, locked: true, encrypted: true, paired: true, corrupted: true }});
          byId['vlt-corrupt-reset-btn'].onclick();
          byId['vr-reset-confirm'].value = 'RESET';
          byId['vr-reset-confirm'].oninput();
          failNextStatus = true;
          failReset = Object.assign(new Error('reset_unverified'), {{ status: 503, vaultReason: 'reset_unverified' }});
          await byId['vr-reset-btn'].onclick();
          await flush();
          const recheckVisibleAfter503 = Boolean(byId['vlt-recovery-recheck']);
          closeVaultOverlay();
          await openVaultOverlay();
          await flush();
          const recheckVisibleAfterReopen = Boolean(byId['vlt-recovery-recheck']);
          await byId['vlt-recovery-recheck'].onclick();
          await flush();
          const resetMsgAfter503 = findGateMsg();
          const reset503UsesIncomplete = (
            resetMsgAfter503 === t('vlt_reset_incomplete')
            && resetMsgAfter503 !== t('vlt_reset_unknown')
            && resetMsgAfter503 !== 'reset_unverified'
          );
          closeVaultOverlay();
          await openVaultOverlay();
          await flush();
          const reset503KeptOnReopenEn = findGateMsg() === t('vlt_reset_incomplete');
          closeVaultOverlay();
          lang = 'vi';
          await openVaultOverlay();
          await flush();
          const reset503KeptOnReopenVi = findGateMsg() === t('vlt_reset_incomplete') && findGateMsg().includes('Chưa xác nhận được');
          lang = 'en';
          const reset503NoReplay = calls.filter((c) => c.path === '/vault/reset').length === resetPostsBefore503 + 1;

          // Successful setup clears unresolved reason so reopen shows no stale warning
          byId['vlt-setup-pw'].value = 'SetupPass!9';
          byId['vlt-setup-conf'].value = 'SetupPass!9';
          failSetup = null;
          await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
          await flush();
          const clearedAfterSetup = vaultUnresolvedResetReason === null;
          closeVaultOverlay();
          await openVaultOverlay();
          await flush();
          const noStaleAfterSetupReopen = findGateMsg() === '';

          // 7c. Distinct lost-reply control: generic 503 without reset_unverified keeps vlt_reset_unknown & clears unresolved reason
          lockedStatus = {{ needs_setup: true, setup_state: 'fresh', locked: true }};
          enterVaultLockedState({{ needs_setup: false, locked: true, encrypted: true, paired: true, corrupted: true }});
          byId['vlt-corrupt-reset-btn'].onclick();
          byId['vr-reset-confirm'].value = 'RESET';
          byId['vr-reset-confirm'].oninput();
          failReset = Object.assign(new Error('offline'), {{ status: 503 }});
          await byId['vr-reset-btn'].onclick();
          await flush();
          const generic503UsesUnknown = findGateMsg() === t('vlt_reset_unknown');

          console.log(JSON.stringify({{
            hasBanner,
            kitOk,
            wipedOnLock,
            eyeExists,
            eyeShown,
            eyeHidden,
            recoverCalled,
            resetDisabledBefore,
            resetEnabledAfter,
            resetCalled,
            backToSetup,
            draftKeptOnDismiss,
            oldBannerClearedOnDispatch,
            mutexLocksRotAndSave,
            mutexPersistsOnReopen,
            settingsKeyShown,
            mutexReleased,
            draftKeptOnGen,
            settingsPwWiped,
            unconfirmedShown,
            statusHasNoSecrets,
            loadRetryVisible,
            loadRetryCleared,
            teardownClean,
            recEyeShown,
            recEyeRemasked,
            recEyeFirstClickWorks,
            tabsFrozenWhileBusy,
            resetCompletedAfterClose,
            reset409UsesIncomplete,
            setup409UsesIncomplete,
            reset409KeptOnReopenEn,
            reset409KeptOnReopenVi,
            recheckVisibleAfter503,
            recheckVisibleAfterReopen,
            reset503UsesIncomplete,
            reset503KeptOnReopenEn,
            reset503KeptOnReopenVi,
            reset503NoReplay,
            clearedAfterSetup,
            noStaleAfterSetupReopen,
            generic503UsesUnknown,
          }}));
        }})();
        """
    )
    assert result == {
        "hasBanner": True,
        "kitOk": True,
        "wipedOnLock": True,
        "eyeExists": True,
        "eyeShown": True,
        "eyeHidden": True,
        "recoverCalled": True,
        "resetDisabledBefore": True,
        "resetEnabledAfter": True,
        "resetCalled": True,
        "backToSetup": True,
        "draftKeptOnDismiss": True,
        "oldBannerClearedOnDispatch": True,
        "mutexLocksRotAndSave": True,
        "mutexPersistsOnReopen": True,
        "settingsKeyShown": True,
        "mutexReleased": True,
        "draftKeptOnGen": True,
        "settingsPwWiped": True,
        "unconfirmedShown": True,
        "statusHasNoSecrets": True,
        "loadRetryVisible": True,
        "loadRetryCleared": True,
        "teardownClean": True,
        "recEyeShown": True,
        "recEyeRemasked": True,
        "recEyeFirstClickWorks": True,
        "tabsFrozenWhileBusy": True,
        "resetCompletedAfterClose": True,
        "reset409UsesIncomplete": True,
        "setup409UsesIncomplete": True,
        "reset409KeptOnReopenEn": True,
        "reset409KeptOnReopenVi": True,
        "recheckVisibleAfter503": True,
        "recheckVisibleAfterReopen": True,
        "reset503UsesIncomplete": True,
        "reset503KeptOnReopenEn": True,
        "reset503KeptOnReopenVi": True,
        "reset503NoReplay": True,
        "clearedAfterSetup": True,
        "noStaleAfterSetupReopen": True,
        "generic503UsesUnknown": True,
    }


def test_totp_modal_and_setup_reset_unverified_sync():
    i18n_js = (
        PANEL[PANEL.index("const I18N = {") : PANEL.index("let lang =")]
        + "\n"
        + PANEL[PANEL.index("Object.assign(I18N.en, {") : PANEL.index("const PAGE_SIZES =")]
    )
    totp_and_vault = PANEL[
        PANEL.index("const TOTP_LOCK_MARKER_KEY =") : PANEL.index(
            '$("vault-btn").onclick = openVaultOverlay;'
        )
    ]
    result = run_js(
        f"""
        {i18n_js}
        let lang = 'en';
        let authEpoch = 1;
        const t = (k, vars = {{}}) => {{
          let s = (I18N[lang] && I18N[lang][k]) ?? (I18N.en && I18N.en[k]) ?? k;
          for (const [vk, vv] of Object.entries(vars)) s = s.replaceAll('{{' + vk + '}}', String(vv));
          return s;
        }};
        let byId = {{}};
        const makeClassList = () => {{
          const s = new Set();
          return {{
            add: (...xs) => xs.forEach((x) => s.add(x)),
            remove: (...xs) => xs.forEach((x) => s.delete(x)),
            toggle: (x, f) => (f === undefined ? (s.has(x) ? s.delete(x) : s.add(x)) : (f ? s.add(x) : s.delete(x))),
            contains: (x) => s.has(x),
          }};
        }};
        const makeEl = (tag, attrs = {{}}, ...children) => {{
          const el = {{
            tag,
            id: attrs.id || '',
            type: attrs.type || '',
            value: attrs.value ?? '',
            placeholder: attrs.placeholder || '',
            className: attrs.class || '',
            classList: makeClassList(),
            style: {{ display: attrs.style?.includes('display:block') ? 'block' : attrs.style?.includes('display:none') ? 'none' : '' }},
            attrs: {{}},
            dataset: {{}},
            children: [],
            isConnected: true,
            disabled: Boolean(attrs.disabled),
            checked: Boolean(attrs.checked),
            textContent: '',
            addEventListener(k, fn) {{ this['on' + k] = fn; }},
            removeEventListener() {{}},
            setAttribute(k, v) {{ this.attrs[k] = String(v); }},
            removeAttribute(k) {{ delete this.attrs[k]; }},
            focus() {{}},
            click() {{ if (this.onclick) this.onclick({{ preventDefault() {{}} }}); }},
            contains() {{ return false; }},
            querySelector() {{ return null; }},
            querySelectorAll() {{ return []; }},
            append(...xs) {{ this.children.push(...xs.filter((c) => c != null && c !== false)); }},
            remove() {{
              if (this.id && byId[this.id] === this) delete byId[this.id];
              this.isConnected = false;
            }},
            replaceChildren(...next) {{
              this.children = [];
              for (const c of next.flat()) {{
                if (c === null || c === undefined || c === false) continue;
                this.children.push(typeof c === 'object' ? c : {{ textContent: String(c), children: [] }});
              }}
              this.textContent = this.children.map((c) => c.textContent || '').join('');
            }},
          }};
          for (const [k, v] of Object.entries(attrs)) {{
            if (['onclick', 'onchange', 'oninput', 'onsubmit', 'ondragover', 'ondragleave', 'ondrop', 'onpaste'].includes(k)) el[k] = v;
            else if (k !== 'class' && k !== 'id' && k !== 'type' && k !== 'value' && k !== 'disabled' && k !== 'checked' && k !== 'placeholder') el.attrs[k] = String(v);
          }}
          if (el.id) byId[el.id] = el;
          el.replaceChildren(...children);
          return el;
        }};
        const findNodes = (root, pred, out = []) => {{
          if (!root || typeof root !== 'object') return out;
          if (pred(root)) out.push(root);
          for (const c of (root.children || [])) findNodes(c, pred, out);
          return out;
        }};
        const overlay = makeEl('div', {{ id: 'vault-overlay' }});
        const modalRoot = makeEl('div', {{ id: 'modal-root' }});
        modalRoot.lastElementChild = null;
        const $ = (id) => (id === 'vault-overlay' ? overlay : id === 'modal-root' ? modalRoot : byId[id] || null);
        const h = makeEl;
        const icon = (n) => makeEl('svg', {{ 'data-icon': n }});
        const field = (lbl, el) => makeEl('div', {{ class: 'field' }}, makeEl('label', {{}}, lbl), el);
        const enc = encodeURIComponent;
        const toast = () => {{}};
        const refresh = () => {{}};
        const refreshTotpCount = () => {{}};
        const profiles = [];
        const pendingModals = new Set();
        const memStore = new Map();
        const window = {{ addEventListener() {{}}, removeEventListener() {{}}, pywebview: null }};
        const document = {{ addEventListener() {{}}, removeEventListener() {{}}, querySelector: () => null, getElementById: $ }};
        const navigator = {{ clipboard: {{ writeText: async () => {{}}, readText: async () => '' }} }};
        const timers = new Map();
        let nextTimerId = 1;
        const setTimeout = (fn) => {{ const id = nextTimerId++; timers.set(id, fn); return id; }};
        const clearTimeout = (id) => {{ timers.delete(id); }};
        const runTimers = async () => {{
          const pending = [...timers.values()];
          timers.clear();
          for (const fn of pending) await fn();
          await flush();
        }};
        const setInterval = () => 1;
        const clearInterval = () => {{}};
        const parseOtpAuthUriClient = () => null;
        let lastDismiss = null;
        const closeAllModals = () => {{
          if (lastDismiss) {{ const fn = lastDismiss; lastDismiss = null; fn(); }}
          modalRoot.lastElementChild = null;
        }};
        const modal = (build, opts = {{}}) => {{
          const close = () => {{
            modalRoot.lastElementChild = null;
            if (typeof opts.onClose === 'function') opts.onClose();
          }};
          lastDismiss = opts.onDismiss || close;
          modalRoot.lastElementChild = build(close);
        }};
        const closeTopModal = () => {{
          if (lastDismiss) {{ const fn = lastDismiss; lastDismiss = null; fn(); }}
        }};
        const flush = async () => {{ for (let i = 0; i < 8; i++) await Promise.resolve(); }};

        let serverVaultState = {{ needs_setup: true, setup_state: 'fresh', locked: true, paired: false, encrypted: false, corrupted: false }};
        let serverTotpState = {{ encrypted: false, locked: false, paired: false, corrupted: false, entry_count: 0, groups: [], unsynced_profiles: 0 }};
        let totpEntriesErr = null;
        let totpPasswordErr = null;
        let holdTotpEntries = null;
        let holdVaultStatus = null;
        let vaultStatusFailCount = 0;
        let vaultStatusCalls = 0;
        let totpEntriesPosts = 0;
        let totpStatusOverride = null;
        let syncGate = null;
        const api = async (method, path, body) => {{
          if (path === '/vault/status') {{
            vaultStatusCalls += 1;
            if (holdVaultStatus) {{
              const h = holdVaultStatus;
              holdVaultStatus = null;
              return await h.promise;
            }}
            if (vaultStatusFailCount > 0) {{
              vaultStatusFailCount -= 1;
              throw new Error('status network down');
            }}
            return {{ ...serverVaultState }};
          }}
          if (path === '/totp/status') return totpStatusOverride ? {{ ...totpStatusOverride }} : {{ ...serverTotpState }};
          if (path === '/totp/entries' && method === 'GET') return {{ entries: [], running_profiles: [], groups: [], entry_count: 0, unsynced_profiles: 0 }};
          if (path === '/totp/entries' && method === 'POST') {{
            totpEntriesPosts += 1;
            if (holdTotpEntries) await holdTotpEntries.promise;
            if (totpEntriesErr) throw totpEntriesErr;
            serverVaultState = {{ ...serverVaultState, setup_state: 'state_a' }};
            serverTotpState = {{ ...serverTotpState, entry_count: 1 }};
            return {{ id: 'e1', issuer: 'Acme' }};
          }}
          if (path === '/totp/import-profiles' && method === 'POST') {{
            if (syncGate) await syncGate;
            return {{ imported: 0, skipped: 0, total: 0 }};
          }}
          if (path === '/totp/import' && method === 'POST') {{
            serverVaultState = {{ ...serverVaultState, setup_state: 'state_a' }};
            serverTotpState = {{ ...serverTotpState, entry_count: 1 }};
            return {{ imported: 1, skipped: 0, errors: [] }};
          }}
          if (path === '/totp/password' && method === 'POST') {{
            if (totpPasswordErr) throw totpPasswordErr;
            serverVaultState = {{ ...serverVaultState, setup_state: 'state_b', totp_encrypted: true }};
            serverTotpState = {{ ...serverTotpState, encrypted: true, locked: false }};
            return {{ encrypted: true, locked: false, paired: false, totp_password_op_state: 'committed' }};
          }}
          return {{}};
        }};

        {totp_and_vault}

        const getSetupMsgEl = () => findNodes(byId['vlt-setup-form'], (n) => (n.className || '').includes('msg'))[0];
        const hasRetryBtn = () => findNodes(byId['vlt-setup-form'], (n) => n.id === 'vlt-setup-retry-check-btn').length > 0;
        const clickBtn = (root, text) => findNodes(root, (n) => n.tag === 'button' && (n.textContent || '').includes(text))[0];

        (async () => {{
          // #1a: active reset_unverified + draft preserved; Add 201 clears Setup warning immediately
          vaultOverlayOpen = true;
          vaultUnresolvedResetReason = 'reset_unverified';
          enterVaultLockedState({{ ...serverVaultState }});
          byId['vlt-setup-pw'].value = 'KeepDraft!1';
          const warnBeforeAdd = getSetupMsgEl().textContent === t('vlt_reset_incomplete') && getSetupMsgEl().style.display === 'block';
          openTotpVaultModal();
          await flush();
          clickBtn(modalRoot.lastElementChild, t('totp_tab_add')).onclick();
          byId['tv-issuer'].value = 'Acme';
          byId['tv-account'].value = 'u@example.com';
          byId['tv-secret'].value = 'JBSWY3DPEHPK3PXP';
          await findNodes(modalRoot.lastElementChild, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
          await flush();
          closeTopModal();
          const clearedAfterAdd = getSetupMsgEl().textContent === '' && getSetupMsgEl().style.display === 'none' && vaultUnresolvedResetReason === null;
          const draftPreserved = byId['vlt-setup-pw'].value === 'KeepDraft!1';

          // #1b: active reset_unverified; Set First Password 200 clears Setup warning and reveals state_b field
          serverVaultState = {{ needs_setup: true, setup_state: 'fresh', locked: true, paired: false, encrypted: false, corrupted: false }};
          serverTotpState = {{ encrypted: false, locked: false, paired: false, corrupted: false, entry_count: 0, groups: [], unsynced_profiles: 0 }};
          vaultUnresolvedResetReason = 'reset_unverified';
          enterVaultLockedState({{ ...serverVaultState }});
          openTotpVaultModal();
          await flush();
          clickBtn(modalRoot.lastElementChild, t('totp_tab_security')).onclick();
          await flush();
          byId['tv-pw-new'].value = 'FirstPw!99';
          byId['tv-pw-conf'].value = 'FirstPw!99';
          await byId['tv-pw-save-btn'].onclick();
          await flush();
          closeTopModal();
          const clearedAfterPw = getSetupMsgEl().textContent === '' && getSetupMsgEl().style.display === 'none' && vaultUnresolvedResetReason === null;
          const stateBVisible = Boolean(byId['vlt-setup-cur-totp']?.isConnected);

          // #1c: non-reset validation error (vlt_setup_short) is NOT cleared by fresh -> state_a refresh
          serverVaultState = {{ needs_setup: true, setup_state: 'fresh', locked: true, paired: false, encrypted: false, corrupted: false }};
          serverTotpState = {{ encrypted: false, locked: false, paired: false, corrupted: false, entry_count: 0, groups: [], unsynced_profiles: 0 }};
          vaultUnresolvedResetReason = null;
          enterVaultLockedState({{ ...serverVaultState }});
          byId['vlt-setup-pw'].value = 'short';
          byId['vlt-setup-conf'].value = 'short';
          await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
          const shortBefore = getSetupMsgEl().textContent === t('vlt_setup_short');
          serverVaultState = {{ ...serverVaultState, setup_state: 'state_a' }};
          await vaultSetupGateHook.refreshFromServer();
          const validationPreserved = shortBefore && getSetupMsgEl().textContent === t('vlt_setup_short') && getSetupMsgEl().style.display === 'block';

          // #2a: fresh Setup + Add 409 reset_unverified -> forwarded immediately & survives EN/VI reopen
          serverVaultState = {{ needs_setup: true, setup_state: 'fresh', locked: true, paired: false, encrypted: false, corrupted: false }};
          serverTotpState = {{ encrypted: false, locked: false, paired: false, corrupted: false, entry_count: 0, groups: [], unsynced_profiles: 0 }};
          vaultUnresolvedResetReason = null;
          enterVaultLockedState({{ ...serverVaultState }});
          totpEntriesErr = Object.assign(new Error('reset_unverified'), {{ status: 409, vaultReason: 'reset_unverified' }});
          openTotpVaultModal();
          await flush();
          clickBtn(modalRoot.lastElementChild, t('totp_tab_add')).onclick();
          byId['tv-issuer'].value = 'Acme';
          byId['tv-account'].value = 'u@example.com';
          byId['tv-secret'].value = 'JBSWY3DPEHPK3PXP';
          await findNodes(modalRoot.lastElementChild, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
          await flush();
          closeTopModal();
          const add409Immediate = getSetupMsgEl().textContent === t('vlt_reset_incomplete') && vaultUnresolvedResetReason === 'reset_unverified';
          closeVaultOverlay();
          lang = 'vi';
          await openVaultOverlay();
          await flush();
          const add409ViReopen = getSetupMsgEl().textContent === t('vlt_reset_incomplete') && getSetupMsgEl().textContent.includes('Chưa xác nhận được');
          lang = 'en';
          totpEntriesErr = null;

          // #2b: fresh Setup + Password 409 reset_unverified -> forwarded immediately
          vaultUnresolvedResetReason = null;
          enterVaultLockedState({{ ...serverVaultState }});
          totpPasswordErr = Object.assign(new Error('reset_unverified'), {{ status: 409, vaultReason: 'reset_unverified' }});
          openTotpVaultModal();
          await flush();
          clickBtn(modalRoot.lastElementChild, t('totp_tab_security')).onclick();
          await flush();
          byId['tv-pw-new'].value = 'FirstPw!99';
          byId['tv-pw-conf'].value = 'FirstPw!99';
          await byId['tv-pw-save-btn'].onclick();
          await flush();
          closeTopModal();
          const pw409Immediate = getSetupMsgEl().textContent === t('vlt_reset_incomplete') && vaultUnresolvedResetReason === 'reset_unverified';
          totpPasswordErr = null;

          // Control: generic 2FA error (500) never sets vaultUnresolvedResetReason or Setup warning
          vaultUnresolvedResetReason = null;
          enterVaultLockedState({{ ...serverVaultState }});
          totpEntriesErr = Object.assign(new Error('disk boom'), {{ status: 500 }});
          openTotpVaultModal();
          await flush();
          clickBtn(modalRoot.lastElementChild, t('totp_tab_add')).onclick();
          byId['tv-issuer'].value = 'Acme';
          byId['tv-account'].value = 'u@example.com';
          byId['tv-secret'].value = 'JBSWY3DPEHPK3PXP';
          await findNodes(modalRoot.lastElementChild, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
          await flush();
          closeTopModal();
          const genericIgnored = vaultUnresolvedResetReason === null && getSetupMsgEl().textContent === '';
          totpEntriesErr = null;

          // Stale-dialog control: close 2FA + reopen Vault while POST /totp/entries is in flight -> late 409 ignored
          vaultUnresolvedResetReason = null;
          enterVaultLockedState({{ ...serverVaultState }});
          let rejectHeld;
          holdTotpEntries = {{ promise: new Promise((_, rej) => {{ rejectHeld = rej; }}) }};
          openTotpVaultModal();
          await flush();
          clickBtn(modalRoot.lastElementChild, t('totp_tab_add')).onclick();
          byId['tv-issuer'].value = 'Acme';
          byId['tv-account'].value = 'u@example.com';
          byId['tv-secret'].value = 'JBSWY3DPEHPK3PXP';
          const pHeld = findNodes(modalRoot.lastElementChild, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
          closeTopModal();
          closeVaultOverlay();
          await openVaultOverlay();
          await flush();
          rejectHeld(Object.assign(new Error('reset_unverified'), {{ status: 409, vaultReason: 'reset_unverified' }}));
          await pHeld;
          await flush();
          const staleIgnored = vaultUnresolvedResetReason === null && getSetupMsgEl().textContent === '';
          holdTotpEntries = null;

          // §21/§22 CI #1: Password 409 holds fresh GET /vault/status -> Add 201 forces new GET (state_a)
          timers.clear();
          totpStatusOverride = null;
          vaultStatusFailCount = 0;
          serverVaultState = {{ needs_setup: true, setup_state: 'fresh', locked: true, paired: false, encrypted: false, corrupted: false }};
          serverTotpState = {{ encrypted: false, locked: false, paired: false, corrupted: false, entry_count: 0, groups: [], unsynced_profiles: 0 }};
          vaultUnresolvedResetReason = null;
          enterVaultLockedState({{ ...serverVaultState }});
          byId['vlt-setup-pw'].value = 'KeepOrder!1';
          let resolveOldStatus;
          holdVaultStatus = {{ promise: new Promise((res) => {{ resolveOldStatus = res; }}) }};
          totpPasswordErr = Object.assign(new Error('reset_unverified'), {{ status: 409, vaultReason: 'reset_unverified' }});
          openTotpVaultModal();
          await flush();
          clickBtn(modalRoot.lastElementChild, t('totp_tab_security')).onclick();
          await flush();
          byId['tv-pw-new'].value = 'FirstPw!99';
          byId['tv-pw-conf'].value = 'FirstPw!99';
          const pwCallsBefore = vaultStatusCalls;
          await byId['tv-pw-save-btn'].onclick();
          await flush();
          const warnAfterPw409 = getSetupMsgEl().textContent === t('vlt_reset_incomplete') && vaultStatusCalls === pwCallsBefore + 1;
          totpPasswordErr = null;
          clickBtn(modalRoot.lastElementChild, t('totp_tab_add')).onclick();
          byId['tv-issuer'].value = 'Acme';
          byId['tv-account'].value = 'u@example.com';
          byId['tv-secret'].value = 'JBSWY3DPEHPK3PXP';
          await findNodes(modalRoot.lastElementChild, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
          await flush();
          const clearedBeforeOld = vaultStatusCalls === pwCallsBefore + 2 && getSetupMsgEl().textContent === '' && byId['vlt-setup-pw'].value === 'KeepOrder!1';
          resolveOldStatus({{ needs_setup: true, setup_state: 'fresh', locked: true, paired: false, encrypted: false, corrupted: false }});
          await flush();
          closeTopModal();
          const oldStatusIgnoredAfterAdd = warnAfterPw409 && clearedBeforeOld && getSetupMsgEl().textContent === '' && vaultUnresolvedResetReason === null;

          // §21/§22 CI #2: Double submit blocked while pending + overlapping Import Text repair beats late Add 409
          timers.clear();
          serverVaultState = {{ needs_setup: true, setup_state: 'fresh', locked: true, paired: false, encrypted: false, corrupted: false }};
          serverTotpState = {{ encrypted: false, locked: false, paired: false, corrupted: false, entry_count: 0, groups: [], unsynced_profiles: 0 }};
          vaultUnresolvedResetReason = null;
          enterVaultLockedState({{ ...serverVaultState }});
          let rejectOverlap;
          holdTotpEntries = {{ promise: new Promise((_, rej) => {{ rejectOverlap = rej; }}) }};
          openTotpVaultModal();
          await flush();
          clickBtn(modalRoot.lastElementChild, t('totp_tab_add')).onclick();
          byId['tv-issuer'].value = 'Acme';
          byId['tv-account'].value = 'u@example.com';
          byId['tv-secret'].value = 'JBSWY3DPEHPK3PXP';
          const addForm = findNodes(modalRoot.lastElementChild, (n) => n.tag === 'form')[0];
          const saveBtn = findNodes(addForm, (n) => n.tag === 'button' && n.type === 'submit')[0];
          const postsBefore = totpEntriesPosts;
          const pFirst = addForm.onsubmit({{ preventDefault() {{}} }});
          await flush();
          const btnDisabledInFlight = saveBtn.disabled === true;
          await addForm.onsubmit({{ preventDefault() {{}} }});
          const noSecondPost = totpEntriesPosts === postsBefore + 1;
          await clickBtn(modalRoot.lastElementChild, t('totp_import_btn')).onclick();
          await flush();
          rejectOverlap(Object.assign(new Error('reset_unverified'), {{ status: 409, vaultReason: 'reset_unverified' }}));
          await pFirst;
          await flush();
          const modalMsgOverlap = findNodes(modalRoot.lastElementChild, (n) => (n.className || '').includes('msg'))[0];
          const btnReenabled = saveBtn.disabled === false;
          closeTopModal();
          const doubleSubmitBlockedAndOverlapIgnored = (
            btnDisabledInFlight && noSecondPost && btnReenabled
            && !modalMsgOverlap.textContent.includes(t('vlt_reset_incomplete'))
            && getSetupMsgEl().textContent === '' && vaultUnresolvedResetReason === null
          );
          holdTotpEntries = null;

          // §23: Save stays busy across Escape, including direct submission on the reopened form.
          const openAdd = async () => {{
            openTotpVaultModal();
            await flush();
            clickBtn(modalRoot.lastElementChild, t('totp_tab_add')).onclick();
            const form = findNodes(modalRoot.lastElementChild, n => n.tag === 'form')[0];
            return {{
              save: findNodes(form, n => n.tag === 'button' && n.type === 'submit')[0],
              submit: () => form.onsubmit({{ preventDefault() {{}} }}),
            }};
          }};
          let finishSave;
          holdTotpEntries = {{ promise: new Promise(resolve => {{ finishSave = resolve; }}) }};
          const beforeReopen = totpEntriesPosts;
          const firstSave = (await openAdd()).submit();
          closeTopModal();
          const reopened = await openAdd();
          const busyOnReopen = reopened.save.disabled;
          const duplicate = reopened.submit();
          finishSave();
          await Promise.all([firstSave, duplicate]);
          holdTotpEntries = null;
          const guardedReopen = busyOnReopen && !reopened.save.disabled && totpEntriesPosts === beforeReopen + 1;
          closeTopModal();

          // The same confirmed empty sync must clear a delivered error and suppress a delayed one.
          const syncProfiles = () => clickBtn(modalRoot.lastElementChild, t('totp_sync_short')).onclick();
          const acrossDialogs = async (errorFirst) => {{
            serverVaultState.setup_state = 'fresh';
            serverTotpState.entry_count = 0;
            vaultUnresolvedResetReason = null;
            enterVaultLockedState({{ ...serverVaultState }});
            openTotpVaultModal();
            await flush();
            let finishSync, rejectAdd;
            syncGate = new Promise(resolve => {{ finishSync = resolve; }});
            const syncing = syncProfiles();
            closeTopModal();
            holdTotpEntries = {{ promise: new Promise((_, reject) => {{ rejectAdd = reject; }}) }};
            const adding = (await openAdd()).submit();
            const reject = async () => {{
              rejectAdd(Object.assign(new Error('reset_unverified'), {{ status: 409 }}));
              await adding;
            }};
            if (errorFirst) await reject();
            const before = getSetupMsgEl().textContent === (errorFirst ? t('vlt_reset_incomplete') : '');
            finishSync();
            await syncing;
            if (!errorFirst) await reject();
            const currentMsg = findNodes(modalRoot.lastElementChild, n => (n.className || '').includes('msg'))[0];
            closeTopModal();
            syncGate = holdTotpEntries = null;
            return before && vaultUnresolvedResetReason === null && !getSetupMsgEl().textContent
              && !currentMsg.textContent.includes(t('vlt_reset_incomplete'));
          }};
          const crossEarly = await acrossDialogs(true);
          const crossLate = await acrossDialogs(false);

          // §22 CI #3 (Finding #2): Sync from Profiles (imported: 0) advances repairVersion and blocks late Add 409
          timers.clear();
          serverVaultState = {{ needs_setup: true, setup_state: 'fresh', locked: true, paired: false, encrypted: false, corrupted: false }};
          serverTotpState = {{ encrypted: false, locked: false, paired: false, corrupted: false, entry_count: 0, groups: [], unsynced_profiles: 0 }};
          vaultUnresolvedResetReason = null;
          enterVaultLockedState({{ ...serverVaultState }});
          let rejectSync0;
          holdTotpEntries = {{ promise: new Promise((_, rej) => {{ rejectSync0 = rej; }}) }};
          openTotpVaultModal();
          await flush();
          clickBtn(modalRoot.lastElementChild, t('totp_tab_add')).onclick();
          byId['tv-issuer'].value = 'Acme';
          byId['tv-account'].value = 'u@example.com';
          byId['tv-secret'].value = 'JBSWY3DPEHPK3PXP';
          const pSync0 = findNodes(modalRoot.lastElementChild, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
          await flush();
          clickBtn(modalRoot.lastElementChild, t('totp_tab_codes')).onclick();
          await flush();
          await clickBtn(modalRoot.lastElementChild, t('totp_sync_short')).onclick();
          await flush();
          rejectSync0(Object.assign(new Error('reset_unverified'), {{ status: 409, vaultReason: 'reset_unverified' }}));
          await pSync0;
          await flush();
          const modalMsgSync0 = findNodes(modalRoot.lastElementChild, (n) => (n.className || '').includes('msg'))[0];
          closeTopModal();
          const sync0BlocksLate409 = (
            !modalMsgSync0.textContent.includes(t('vlt_reset_incomplete'))
            && getSetupMsgEl().textContent === '' && vaultUnresolvedResetReason === null
          );
          holdTotpEntries = null;

          // §21/§22 CI #4: Dropped GET retries once then shows Retry Check; manual click clears warning & button
          timers.clear();
          serverVaultState = {{ needs_setup: true, setup_state: 'fresh', locked: true, paired: false, encrypted: false, corrupted: false }};
          serverTotpState = {{ encrypted: false, locked: false, paired: false, corrupted: false, entry_count: 0, groups: [], unsynced_profiles: 0 }};
          vaultUnresolvedResetReason = 'reset_unverified';
          enterVaultLockedState({{ ...serverVaultState }});
          openTotpVaultModal();
          await flush();
          clickBtn(modalRoot.lastElementChild, t('totp_tab_add')).onclick();
          byId['tv-issuer'].value = 'Acme';
          byId['tv-account'].value = 'u@example.com';
          byId['tv-secret'].value = 'JBSWY3DPEHPK3PXP';
          vaultStatusFailCount = 1;
          await findNodes(modalRoot.lastElementChild, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
          await flush();
          const keptAfter1Drop = getSetupMsgEl().textContent === t('vlt_reset_incomplete') && timers.size === 1;
          await runTimers();
          closeTopModal();
          const clearedAfterAutoRetry = keptAfter1Drop && getSetupMsgEl().textContent === '' && vaultUnresolvedResetReason === null;
          // Now fail 2 GETs and verify manual Retry Check
          timers.clear();
          serverVaultState = {{ needs_setup: true, setup_state: 'fresh', locked: true, paired: false, encrypted: false, corrupted: false }};
          vaultUnresolvedResetReason = 'reset_unverified';
          enterVaultLockedState({{ ...serverVaultState }});
          openTotpVaultModal();
          await flush();
          clickBtn(modalRoot.lastElementChild, t('totp_tab_add')).onclick();
          byId['tv-issuer'].value = 'Acme';
          byId['tv-account'].value = 'u@example.com';
          byId['tv-secret'].value = 'JBSWY3DPEHPK3PXP';
          vaultStatusFailCount = 2;
          await findNodes(modalRoot.lastElementChild, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
          await flush();
          await runTimers();
          const retryBtnShown = hasRetryBtn() && getSetupMsgEl().textContent === t('vlt_reset_incomplete');
          await byId['vlt-setup-retry-check-btn'].onclick();
          await flush();
          closeTopModal();
          const dropRetryAndManualRetryCheck = clearedAfterAutoRetry && retryBtnShown && !hasRetryBtn() && getSetupMsgEl().textContent === '';

          // §21/§22 CI #5: Short Setup password validation cancels reset auto-retry timer and preserves draft
          timers.clear();
          serverVaultState = {{ needs_setup: true, setup_state: 'fresh', locked: true, paired: false, encrypted: false, corrupted: false }};
          vaultUnresolvedResetReason = 'reset_unverified';
          enterVaultLockedState({{ ...serverVaultState }});
          byId['vlt-setup-pw'].value = 'abc';
          openTotpVaultModal();
          await flush();
          clickBtn(modalRoot.lastElementChild, t('totp_tab_add')).onclick();
          byId['tv-issuer'].value = 'Acme';
          byId['tv-account'].value = 'u@example.com';
          byId['tv-secret'].value = 'JBSWY3DPEHPK3PXP';
          vaultStatusFailCount = 1;
          await findNodes(modalRoot.lastElementChild, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
          await flush();
          closeTopModal();
          const callsBeforeVal = vaultStatusCalls;
          await byId['vlt-setup-form'].onsubmit({{ preventDefault() {{}} }});
          await runTimers();
          const validationCancelsResetRetry = (
            vaultStatusCalls === callsBeforeVal
            && getSetupMsgEl().textContent === t('vlt_setup_short')
            && byId['vlt-setup-pw'].value === 'abc'
            && !hasRetryBtn()
          );

          // §22 CI #6 (Finding #1): Pending password op clears Retry Check button along with reset warning
          timers.clear();
          serverVaultState = {{ needs_setup: true, setup_state: 'fresh', locked: true, paired: false, encrypted: false, corrupted: false }};
          serverTotpState = {{ encrypted: false, locked: false, paired: false, corrupted: false, entry_count: 0, groups: [], unsynced_profiles: 0 }};
          vaultUnresolvedResetReason = 'reset_unverified';
          enterVaultLockedState({{ ...serverVaultState }});
          openTotpVaultModal();
          await flush();
          clickBtn(modalRoot.lastElementChild, t('totp_tab_add')).onclick();
          byId['tv-issuer'].value = 'Acme';
          byId['tv-account'].value = 'u@example.com';
          byId['tv-secret'].value = 'JBSWY3DPEHPK3PXP';
          vaultStatusFailCount = 2;
          await findNodes(modalRoot.lastElementChild, (n) => n.tag === 'form')[0].onsubmit({{ preventDefault() {{}} }});
          await flush();
          await runTimers();
          const retryBeforePending = hasRetryBtn();
          totpPasswordErr = new Error('network dropped');
          totpStatusOverride = {{ ...serverTotpState, totp_password_op_state: 'not_seen' }};
          clickBtn(modalRoot.lastElementChild, t('totp_tab_security')).onclick();
          await flush();
          byId['tv-pw-new'].value = 'FirstPw!99';
          byId['tv-pw-conf'].value = 'FirstPw!99';
          await byId['tv-pw-save-btn'].onclick();
          await flush();
          closeTopModal();
          const orphanRetryClearedOnPendingOp = (
            retryBeforePending
            && !hasRetryBtn()
            && getSetupMsgEl().textContent === ''
            && vaultUnresolvedResetReason === null
          );
          totpPasswordErr = null;
          totpStatusOverride = null;

          // §24 Hướng 2 #1: empty Sync proof retires on Setup dispose() even when post-write GET fails;
          // and server reset_pending boolean is authoritative on fresh status.
          timers.clear();
          _clearTotpPendingOp?.();
          vaultSetupAmbiguous = false;
          totpStatusUnknown = false;
          totpUncertainWriteKind = null;
          serverVaultState = {{ needs_setup: true, setup_state: 'fresh', locked: true, paired: false, encrypted: false, corrupted: false }};
          serverTotpState = {{ encrypted: false, locked: false, paired: false, corrupted: false, entry_count: 0, groups: [], unsynced_profiles: 0 }};
          vaultUnresolvedResetReason = 'reset_unverified';
          enterVaultLockedState({{ ...serverVaultState }});
          openTotpVaultModal();
          await flush();
          vaultStatusFailCount = 2;
          await syncProfiles();
          await flush();
          closeTopModal();
          closeVaultOverlay();
          const reasonAfterDispose = vaultUnresolvedResetReason;
          vaultStatusFailCount = 0;
          await openVaultOverlay();
          await flush();
          const clearedAfterEmptyDispose = reasonAfterDispose === null && getSetupMsgEl().textContent === '';
          // Authoritative reset_pending boolean: false clears, true preserves.
          vaultUnresolvedResetReason = 'reset_unverified';
          enterVaultLockedState({{ ...serverVaultState, reset_pending: false }});
          const falseClearsReason = vaultUnresolvedResetReason === null && getSetupMsgEl().textContent === '';
          vaultUnresolvedResetReason = 'reset_unverified';
          enterVaultLockedState({{ ...serverVaultState, reset_pending: true }});
          const trueKeepsReason = vaultUnresolvedResetReason === 'reset_unverified' && getSetupMsgEl().textContent === t('vlt_reset_incomplete');
          const emptyRepairSurvivesTeardownAndResetPendingFalse = clearedAfterEmptyDispose && falseClearsReason && trueKeepsReason;

          // §24 Hướng 2 #2: module-scoped manual Save lock survives Escape + Back -> Vault reopen.
          timers.clear();
          vaultUnresolvedResetReason = null;
          enterVaultLockedState({{ ...serverVaultState, reset_pending: false }});
          let finishCrossOverlaySave;
          holdTotpEntries = {{ promise: new Promise((resolve) => {{ finishCrossOverlaySave = resolve; }}) }};
          const postsBeforeBack = totpEntriesPosts;
          const pCrossOverlay = (await openAdd()).submit();
          closeTopModal();
          closeVaultOverlay();
          await openVaultOverlay();
          await flush();
          const reopenedAfterBack = await openAdd();
          const busyAfterBack = reopenedAfterBack.save.disabled;
          const dupAfterBack = reopenedAfterBack.submit();
          finishCrossOverlaySave();
          await Promise.all([pCrossOverlay, dupAfterBack]);
          await flush();
          holdTotpEntries = null;
          const saveBusyAcrossBackAndReopen = (
            busyAfterBack
            && !reopenedAfterBack.save.disabled
            && totpEntriesPosts === postsBeforeBack + 1
          );
          closeTopModal();

          console.log(JSON.stringify({{
            warnBeforeAdd,
            clearedAfterAdd,
            draftPreserved,
            clearedAfterPw,
            stateBVisible,
            validationPreserved,
            add409Immediate,
            add409ViReopen,
            pw409Immediate,
            genericIgnored,
            staleIgnored,
            oldStatusIgnoredAfterAdd,
            doubleSubmitBlockedAndOverlapIgnored,
            guardedReopen,
            crossEarly,
            crossLate,
            sync0BlocksLate409,
            dropRetryAndManualRetryCheck,
            validationCancelsResetRetry,
            orphanRetryClearedOnPendingOp,
            emptyRepairSurvivesTeardownAndResetPendingFalse,
            saveBusyAcrossBackAndReopen,
          }}));
        }})();
        """
    )
    assert result == {
        "warnBeforeAdd": True,
        "clearedAfterAdd": True,
        "draftPreserved": True,
        "clearedAfterPw": True,
        "stateBVisible": True,
        "validationPreserved": True,
        "add409Immediate": True,
        "add409ViReopen": True,
        "pw409Immediate": True,
        "genericIgnored": True,
        "staleIgnored": True,
        "oldStatusIgnoredAfterAdd": True,
        "doubleSubmitBlockedAndOverlapIgnored": True,
        "guardedReopen": True,
        "crossEarly": True,
        "crossLate": True,
        "sync0BlocksLate409": True,
        "dropRetryAndManualRetryCheck": True,
        "validationCancelsResetRetry": True,
        "orphanRetryClearedOnPendingOp": True,
        "emptyRepairSurvivesTeardownAndResetPendingFalse": True,
        "saveBusyAcrossBackAndReopen": True,
    }


def test_editor_setup_recommendations_and_cross_os_warning():
    editor_start = PANEL.index("function openEditor(p)")
    editor_end = PANEL.index("function geoLines(")
    editor_js = PANEL[editor_start:editor_end]
    i18n_js = (
        PANEL[PANEL.index("const I18N = {") : PANEL.index("let lang =")]
        + "\n"
        + PANEL[PANEL.index("Object.assign(I18N.en, {") : PANEL.index("const PAGE_SIZES =")]
    )
    guide_keys = [
        "os_this_device",
        "guide_chrome_title",
        "guide_chrome_desc",
        "guide_camoufox_title",
        "guide_camoufox_desc",
        "guide_camoufox_macos_note",
        "guide_switch_fury",
        "guide_os_safe_title",
        "guide_os_safe_desc",
        "guide_os_cross_title",
        "guide_os_cross_chrome",
        "guide_os_cross_camoufox",
        "guide_os_match_btn",
    ]
    result = run_js(
        f"""
        {i18n_js}
        let lang = 'en';
        const t = (k, vars = {{}}) => {{
          let s = (I18N[lang] && I18N[lang][k]) ?? (I18N.en && I18N.en[k]) ?? k;
          for (const [vk, vv] of Object.entries(vars)) s = s.replaceAll('{{' + vk + '}}', String(vv));
          return s;
        }};
        const placeholders = (s) => [...String(s).matchAll(/\\{{([^}}]+)\\}}/g)].map((m) => m[1]).sort();
        const guideKeys = {json.dumps(guide_keys)};
        const i18nParity = guideKeys.every((k) => (
          typeof I18N.vi[k] === 'string' && I18N.vi[k].length > 0 &&
          typeof I18N.en[k] === 'string' && I18N.en[k].length > 0 &&
          JSON.stringify(placeholders(I18N.vi[k])) === JSON.stringify(placeholders(I18N.en[k]))
        ));
        let byId = {{}};
        let modalRoot = {{ lastElementChild: null, children: [] }};
        function makeEl(tag, attrs = {{}}, ...children) {{
          const el = {{
            tag,
            className: attrs.class || '',
            attrs: {{}},
            dataset: {{}},
            children: [],
            isConnected: true,
            disabled: Boolean(attrs.disabled),
            checked: Boolean(attrs.checked),
            value: attrs.value ?? '',
            textContent: '',
            options: [],
            style: {{}},
            addEventListener(ev, fn) {{ this['on' + ev] = fn; }},
            setAttribute(k, v) {{ this.attrs[k] = String(v); }},
            removeAttribute(k) {{ delete this.attrs[k]; }},
            replaceChildren(...next) {{
              this.children = [];
              this.options = [];
              for (const c of next.flat()) {{
                if (c === null || c === undefined || c === false) continue;
                if (typeof c === 'string' || typeof c === 'number') this.children.push({{ tag: '#text', textContent: String(c), children: [] }});
                else {{
                  this.children.push(c);
                  if (c.tag === 'option') this.options.push(c);
                }}
              }}
              this.textContent = this.children.map((c) => c.textContent || '').join('');
              if (this.tag === 'select' && !this.options.some((o) => o.value === this.value) && this.options.length) {{
                const sel = this.options.find((o) => o.selected);
                this.value = sel ? sel.value : this.options[0].value;
              }}
            }},
            focus() {{}},
            querySelector() {{ return null; }},
          }};
          for (const [k, v] of Object.entries(attrs)) {{
            if (k === 'class') el.className = v;
            else if (k === 'onclick' || k === 'onchange' || k === 'oninput' || k === 'onsubmit') el[k] = v;
            else if (k === 'selected') el.selected = Boolean(v);
            else if (k.startsWith('data-')) el.attrs[k] = String(v);
            else if (k !== 'disabled' && k !== 'checked' && k !== 'value') el.attrs[k] = String(v);
          }}
          if (attrs.id) byId[attrs.id] = el;
          if (attrs.value !== undefined) el.value = String(attrs.value);
          el.replaceChildren(...children);
          return el;
        }}
        const $ = (id) => (id === 'modal-root' ? modalRoot : byId[id] || null);
        const h = makeEl;
        const icon = (name) => makeEl('svg', {{ 'data-icon': name }});
        const modalHead = (title, sub) => makeEl('div', {{ class: 'modal-head' }}, makeEl('h2', {{}}, title), makeEl('p', {{}}, sub));
        const field = (label, input, hint) => makeEl('div', {{ class: 'field' }}, makeEl('label', {{}}, label), input, hint ? makeEl('div', {{ class: 'hint' }}, hint) : null);
        const enc = encodeURIComponent;
        const toast = () => {{}};
        let authEpoch = 1;
        let hostOS = 'macos';
        let chromeDefaultMajor = '158';
        let profiles = [];
        let extensions = [];
        const panelHardware = {{}};
        const openExtensionsModal = () => {{}};
        const openCoresWithCallback = () => {{}};
        const copyText = async () => true;
        const normalizeBackupText = (x) => x;
        const computeClientTotp = async () => null;
        const clearInterval = () => {{}};
        const setInterval = () => 1;
        const api = async () => ({{ cores: [], candidates: [], os_options: {{}}, proxies: [] }});
        const modal = (build) => {{ const t = build(() => {{}}); modalRoot.lastElementChild = t; return t; }};

        {editor_js}

        const hasEl = (root, id) => {{
          if (!root || typeof root !== 'object') return false;
          if (root.attrs && root.attrs.id === id) return true;
          return (root.children || []).some((c) => hasEl(c, id));
        }};
        // 1. macOS host, new profile (starts on camoufox + macos)
        byId = {{}};
        openEditor(null);
        const macOpt = byId['f-os'].options.find((o) => o.value === 'macos');
        const macOptRecommended = macOpt.textContent.includes(I18N.en.os_this_device);
        const macCamInitial = {{
          hasMacNote: byId['f-setup-guide'].textContent.includes('macOS note'),
          hasSwitchBtn: hasEl(byId['f-setup-guide'], 'f-switch-fury'),
          switchBtnNoAct: !(byId['f-switch-fury'].className || byId['f-switch-fury'].attrs?.class || '').includes('btn-act'),
          crossAttr: byId['f-setup-guide'].attrs['data-cross-os'] || '',
          safeTitle: byId['f-setup-guide'].textContent.includes('Safe OS match (macOS)'),
        }};

        // 2. Click "Switch to Chrome (Fury)"
        byId['f-switch-fury'].onclick();
        const afterSwitch = {{
          engine: byId['f-engine'].value,
          hasChromeTitle: byId['f-setup-guide'].textContent.includes('Chrome (Fury) — Recommended'),
          hasSwitchBtn: hasEl(byId['f-setup-guide'], 'f-switch-fury'),
        }};

        // 3. Pick Windows on macOS host -> Chrome cross-OS warning + 1-click reset
        byId['f-os'].value = 'windows';
        byId['f-os'].onchange();
        const chromeCross = {{
          isWarn: byId['f-setup-guide'].className.includes('is-warn'),
          crossAttr: byId['f-setup-guide'].attrs['data-cross-os'] || '',
          hasChromeCrossText: byId['f-setup-guide'].textContent.includes('Chrome (Fury) profiles should match'),
          hasMatchBtn: hasEl(byId['f-setup-guide'], 'f-match-host-os'),
          matchBtnNoAct: !(byId['f-match-host-os'].className || byId['f-match-host-os'].attrs?.class || '').includes('btn-act'),
        }};
        byId['f-match-host-os'].onclick();
        const afterMatch = {{
          os: byId['f-os'].value,
          isWarn: byId['f-setup-guide'].className.includes('is-warn'),
          crossAttr: byId['f-setup-guide'].attrs['data-cross-os'] || '',
        }};

        // 4. Windows host, new profile (camoufox + default macos -> cross-OS canvas noise warning, no macOS note)
        byId = {{}};
        hostOS = 'windows';
        openEditor(null);
        const winOpt = byId['f-os'].options.find((o) => o.value === 'windows');
        const winCamCross = {{
          winOptRecommended: winOpt.textContent.includes(I18N.en.os_this_device),
          isWarn: byId['f-setup-guide'].className.includes('is-warn'),
          hasCanvasText: byId['f-setup-guide'].textContent.includes('random canvas noise'),
          hasMacNote: byId['f-setup-guide'].textContent.includes('macOS note'),
          hasMatchBtn: hasEl(byId['f-setup-guide'], 'f-match-host-os'),
        }};

        // 5. Edit mode on macOS host: engine switch button hidden, cross-OS match button still available
        byId = {{}};
        hostOS = 'macos';
        openEditor({{ name: 'old-mac', engine: 'camoufox', os_type: 'windows' }});
        const editMode = {{
          hasSwitchBtn: hasEl(byId['f-setup-guide'], 'f-switch-fury'),
          isWarn: byId['f-setup-guide'].className.includes('is-warn'),
          hasMatchBtn: hasEl(byId['f-setup-guide'], 'f-match-host-os'),
        }};

        console.log(JSON.stringify({{
          i18nParity,
          macOptRecommended,
          macCamInitial,
          afterSwitch,
          chromeCross,
          afterMatch,
          winCamCross,
          editMode,
        }}));
        """
    )
    assert result == {
        "i18nParity": True,
        "macOptRecommended": True,
        "macCamInitial": {
            "hasMacNote": True,
            "hasSwitchBtn": True,
            "switchBtnNoAct": True,
            "crossAttr": "",
            "safeTitle": True,
        },
        "afterSwitch": {
            "engine": "chrome",
            "hasChromeTitle": True,
            "hasSwitchBtn": False,
        },
        "chromeCross": {
            "isWarn": True,
            "crossAttr": "true",
            "hasChromeCrossText": True,
            "hasMatchBtn": True,
            "matchBtnNoAct": True,
        },
        "afterMatch": {
            "os": "macos",
            "isWarn": False,
            "crossAttr": "",
        },
        "winCamCross": {
            "winOptRecommended": True,
            "isWarn": True,
            "hasCanvasText": True,
            "hasMacNote": False,
            "hasMatchBtn": True,
        },
        "editMode": {
            "hasSwitchBtn": False,
            "isWarn": True,
            "hasMatchBtn": True,
        },
    }


def test_profile_clipboard_uses_native_bridge_when_webkit_blocks():
    copy_helpers_start = PANEL.index("async function copyUser(p) {")
    copy_helpers_end = PANEL.index("function openFieldEditor(p, key) {")
    copy_text_start = PANEL.index("async function copyText(text, { secret = false } = {}) {")
    copy_text_end = PANEL.index("async function openMcpGuide() {")
    js_block = (
        PANEL[copy_helpers_start:copy_helpers_end] + "\n" + PANEL[copy_text_start:copy_text_end]
    )
    result = run_js(
        f"""
        let nativeCalls = [];
        let webWrites = [];
        let execCalls = 0;
        let nativeResp = {{ supported: true, ok: true }};
        let webShouldSucceed = false;
        let execShouldSucceed = false;
        const flashes = [];
        const toasts = [];
        let authEpoch = 1;
        const enc = encodeURIComponent;
        const t = (k, vars) => (vars ? `${{k}}:${{JSON.stringify(vars)}}` : k);
        const $ = () => ({{ classList: {{ contains: () => true }} }});
        const flashFeedback = (name, key) => flashes.push(`${{name}}:${{key}}`);
        const toast = (m, isErr = false) => toasts.push({{ m, isErr }});
        const h = (tag, props = {{}}) => ({{
          tag,
          style: props.style || '',
          value: '',
          select() {{}},
          remove() {{}},
        }});
        const document = {{
          activeElement: {{ focus() {{}} }},
          body: {{ append() {{}} }},
          execCommand(cmd) {{
            if (cmd === 'copy') execCalls += 1;
            return execShouldSucceed;
          }},
        }};
        const navigator = {{
          clipboard: {{
            writeText: async (v) => {{
              webWrites.push(v);
              if (!webShouldSucceed) throw new Error('NotAllowedError');
            }},
          }},
        }};
        const window = {{
          pywebview: {{
            api: {{
              clipboard_write: async (v, secret) => {{
                nativeCalls.push({{ v, secret }});
                return typeof nativeResp === 'function' ? nativeResp(v, secret) : nativeResp;
              }},
            }},
          }},
        }};
        const api = async (_method, path) => {{
          if (path.endsWith('/password')) return {{ account_password: 'pw-123' }};
          if (path.endsWith('/totp-code')) return {{ code: '654321', remaining: 18 }};
          return {{}};
        }};
        {js_block}

        (async () => {{
          const p = {{ name: 'acc1', account_uid: 'u@example.com', recovery_email: 'rec@example.com' }};

          // 1. Secret password uses native bridge first even when WKWebView blocks web clipboard
          await copyPassword(p);
          const pwCheck = {{
            nativeCalls: [...nativeCalls],
            webWrites: [...webWrites],
            execCalls,
            flashes: [...flashes],
            toasts: [...toasts],
          }};

          // 2. Secret 2FA uses native bridge first
          nativeCalls = []; webWrites = []; execCalls = 0; flashes.length = 0; toasts.length = 0;
          await copy2fa(p);
          const tfaCheck = {{
            nativeCalls: [...nativeCalls],
            webWrites: [...webWrites],
            execCalls,
            flashes: [...flashes],
            toasts: [...toasts],
          }};

          // 3. Non-secret copyUser falls back to native bridge with secret=false when web clipboard fails
          nativeCalls = []; webWrites = []; execCalls = 0; flashes.length = 0; toasts.length = 0;
          await copyUser(p);
          const userCheck = {{
            nativeCalls: [...nativeCalls],
            webWrites: [...webWrites],
            execCalls,
            flashes: [...flashes],
            toasts: [...toasts],
          }};

          // 4. Native failure for secret fails closed (no fallback to navigator.clipboard even if it succeeds)
          nativeCalls = []; webWrites = []; execCalls = 0; flashes.length = 0; toasts.length = 0;
          webShouldSucceed = true;
          execShouldSucceed = true;
          nativeResp = {{ supported: true, ok: false }};
          await copyPassword(p);
          const failClosedCheck = {{
            nativeCalls: [...nativeCalls],
            webWrites: [...webWrites],
            execCalls,
            flashes: [...flashes],
            toasts: [...toasts],
          }};

          // 5. Unsupported native bridge (Windows/Linux) falls back to navigator.clipboard
          nativeCalls = []; webWrites = []; execCalls = 0; flashes.length = 0; toasts.length = 0;
          nativeResp = {{ supported: false, ok: false }};
          await copyPassword(p);
          const unsupportedFallbackCheck = {{
            nativeCalls: [...nativeCalls],
            webWrites: [...webWrites],
            execCalls,
            flashes: [...flashes],
            toasts: [...toasts],
          }};

          console.log(JSON.stringify({{
            pwCheck,
            tfaCheck,
            userCheck,
            failClosedCheck,
            unsupportedFallbackCheck,
          }}));
        }})();
        """
    )
    assert result["pwCheck"] == {
        "nativeCalls": [{"v": "pw-123", "secret": True}],
        "webWrites": [],
        "execCalls": 0,
        "flashes": ["acc1:copy_pass"],
        "toasts": [{"m": "copied_pass", "isErr": False}],
    }
    assert result["tfaCheck"] == {
        "nativeCalls": [{"v": "654321", "secret": True}],
        "webWrites": [],
        "execCalls": 0,
        "flashes": ["acc1:copy_2fa"],
        "toasts": [{"m": 'copied_2fa:{"rem":18}', "isErr": False}],
    }
    assert result["userCheck"] == {
        "nativeCalls": [{"v": "u@example.com", "secret": False}],
        "webWrites": ["u@example.com"],
        "execCalls": 1,
        "flashes": ["acc1:copy_user"],
        "toasts": [{"m": "copied_user", "isErr": False}],
    }
    assert result["failClosedCheck"] == {
        "nativeCalls": [{"v": "pw-123", "secret": True}],
        "webWrites": [],
        "execCalls": 0,
        "flashes": [],
        "toasts": [{"m": "copy_failed", "isErr": True}],
    }
    assert result["unsupportedFallbackCheck"] == {
        "nativeCalls": [{"v": "pw-123", "secret": True}],
        "webWrites": ["pw-123"],
        "execCalls": 0,
        "flashes": ["acc1:copy_pass"],
        "toasts": [{"m": "copied_pass", "isErr": False}],
    }
