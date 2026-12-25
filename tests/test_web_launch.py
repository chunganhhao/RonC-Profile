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
        [node, "--input-type=module", "-e", script],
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
    bridge.bind(FakeWin())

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
        let releaseFirst, maxInFlight = 0, inFlight = 0;
        async function api(method, path, body, opts) {{
          calls.push([method, path, body, opts]);
          inFlight += 1;
          maxInFlight = Math.max(maxInFlight, inFlight);
          if (calls.length === 1) {{
            await new Promise((resolve) => {{ releaseFirst = resolve; }});
          }}
          inFlight -= 1;
        }}
        {snippet}
        theme = "dark";
        persistPreferences();
        theme = "light";
        persistPreferences();
        theme = "dark";
        accent = "orange";
        persistPreferences();
        releaseFirst();
        await new Promise((r) => setTimeout(r, 20));
        console.log(JSON.stringify({{ calls, maxInFlight }}));
        """
    )
    assert result["maxInFlight"] == 1
    assert len(result["calls"]) == 2
    assert result["calls"][0] == [
        "PATCH",
        "/preferences",
        {"language": "en", "theme": "dark", "accent": "blue", "page_size": 20},
        {"keepalive": True},
    ]
    assert result["calls"][1] == [
        "PATCH",
        "/preferences",
        {"language": "en", "theme": "dark", "accent": "orange", "page_size": 20},
        {"keepalive": True},
    ]
