import asyncio
import json
import os
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.models.profile import Profile
from src.services.browser import cookies


@pytest.mark.parametrize("version", ["148.0.7778.215", ""])
def test_cookie_tool_chrome_binding(monkeypatch, tmp_path, version):
    import chrome_engine
    from chrome_engine.release import DEFAULT_VERSION
    from src.core import config
    from src.services.browser import cookie_tool, cores

    store = tmp_path / "profiles.json"
    store.write_text(json.dumps({"profile": {"engine": "chrome", "core_version": version}}))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    executable = tmp_path / "staged" / "chrome"
    resolve = Mock(return_value=executable)
    engine = Mock()
    monkeypatch.setattr(cores, "bound_executable", resolve)
    monkeypatch.setattr(chrome_engine, "ChromeEngine", engine)

    cookie_tool._open(str(tmp_path / "profile"), "linux", "chrome")

    kwargs = {"platform": "linux", "headless": True, "version": version or DEFAULT_VERSION}
    if version:
        kwargs["executable"] = executable
        resolve.assert_called_once_with("chrome", version)
    else:
        resolve.assert_not_called()
    engine.assert_called_once_with(str(tmp_path / "profile"), **kwargs)


@pytest.mark.parametrize("failure", ["binding", "executable"])
def test_cookie_tool_binding_errors_use_result(monkeypatch, tmp_path, capsys, failure):
    from src.services.browser import cookie_tool, cores

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cookie_tool.sys, "argv", ["cookie_tool.py", "export", "p", "linux", "chrome"]
    )
    monkeypatch.setattr(cores, "launch_binding", Mock(return_value="148.0.7778.215"))
    monkeypatch.setattr(cores, "bound_executable", Mock())
    target = "launch_binding" if failure == "binding" else "bound_executable"
    monkeypatch.setattr(cores, target, Mock(side_effect=cores.CoreError("binding refused")))

    assert cookie_tool.main() == 1
    assert capsys.readouterr().out == 'RESULT:{"error": "CoreError: binding refused"}\n'


def test_cookie_tool_reports_store_busy_without_internal_metadata(monkeypatch, tmp_path, capsys):
    from src.core import strings
    from src.services.browser import cookie_tool, lease

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cookie_tool.sys, "argv", ["cookie_tool.py", "export", "p", "linux", "chrome"]
    )
    monkeypatch.setattr(strings, "_ACTIVE", strings.STRINGS["vi"])
    monkeypatch.setattr(lease, "store_lease", Mock(side_effect=lease.StoreLeaseTimeout))

    assert cookie_tool.main() == 1
    result = json.loads(capsys.readouterr().out.removeprefix("RESULT:"))
    assert result == {"error": "Kho profile đang bận. Hãy thử lại sau giây lát."}

    def run(*args, env, **kwargs):
        assert env["RONCPROFILE_LANG"] == "vi"
        assert "FOXPROFILE_LANG" not in env
        return SimpleNamespace(stdout=f"RESULT:{json.dumps(result)}")

    monkeypatch.setattr(cookies.subprocess, "run", run)
    with pytest.raises(cookies.CookieError) as caught:
        cookies._call_tool("export", "p", "linux", engine="chrome")
    assert str(caught.value) == result["error"]


def test_cookie_tool_holds_profile_lease(monkeypatch, tmp_path):
    from src.services.browser import cookie_tool
    from src.services.browser.lease import profile_lease

    monkeypatch.chdir(tmp_path)
    entered = []

    def open_profile(profile_dir, os_type, engine):
        with pytest.raises(OSError), profile_lease(profile_dir):
            pytest.fail("profile lease was not held")
        entered.append(profile_dir)
        raise ValueError("stop before browser start")

    monkeypatch.setattr(cookie_tool, "_open", open_profile)
    with pytest.raises(ValueError, match="stop before browser start"):
        asyncio.run(cookie_tool._run("export", "p", "linux", [], "chrome"))
    assert len(entered) == 1
    with profile_lease(entered[0]):
        pass


def _ext_cookie(**overrides):
    base = {
        "domain": ".example.com",
        "hostOnly": False,
        "httpOnly": True,
        "name": "sid",
        "path": "/",
        "sameSite": "lax",
        "secure": True,
        "session": False,
        "expirationDate": 2_000_000_000,
        "value": "abc",
    }
    base.update(overrides)
    return base


def test_parse_extension_json():
    [c] = cookies.parse_cookies(json.dumps([_ext_cookie()]))
    assert c == {
        "name": "sid",
        "value": "abc",
        "domain": ".example.com",
        "path": "/",
        "httpOnly": True,
        "secure": True,
        "sameSite": "Lax",
        "expires": 2_000_000_000.0,
    }


def test_parse_host_only_keeps_bare_domain():
    [c] = cookies.parse_cookies(json.dumps([_ext_cookie(domain="app.example.com", hostOnly=True)]))
    assert c["domain"] == "app.example.com"


def test_parse_non_host_only_adds_leading_dot():
    [c] = cookies.parse_cookies(json.dumps([_ext_cookie(domain="example.com", hostOnly=False)]))
    assert c["domain"] == ".example.com"


def test_same_site_none_forces_secure():
    [c] = cookies.parse_cookies(json.dumps([_ext_cookie(sameSite="no_restriction", secure=False)]))
    assert c["sameSite"] == "None"
    assert c["secure"] is True


def test_session_cookie_gets_long_lifetime():
    [c] = cookies.parse_cookies(json.dumps([_ext_cookie(session=True, expirationDate=None)]))
    assert c["expires"] > time.time() + 300 * 24 * 3600


def test_parse_playwright_layout():
    pw = {
        "name": "a",
        "value": "1",
        "domain": ".x.com",
        "path": "/",
        "expires": 2_000_000_000,
        "httpOnly": False,
        "secure": False,
        "sameSite": "Strict",
    }
    [c] = cookies.parse_cookies(json.dumps({"cookies": [pw]}))
    assert c["sameSite"] == "Strict"
    assert c["expires"] == 2_000_000_000.0


def test_parse_skips_entries_without_name_or_domain():
    parsed = cookies.parse_cookies(json.dumps([{"value": "x"}, _ext_cookie()]))
    assert [c["name"] for c in parsed] == ["sid"]


def test_parse_invalid_json_raises():
    with pytest.raises(cookies.CookieError):
        cookies.parse_cookies("[not json")


def test_parse_netscape_with_http_only_and_session():
    text = (
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.shop.vn\tTRUE\t/\tTRUE\t2000000000\ttoken\tt0k\n"
        ".shop.vn\tTRUE\t/\tFALSE\t0\tvisitor\txyz\n"
        "# a comment\n"
        "malformed line\n"
    )
    token, visitor = cookies.parse_cookies(text)
    assert token["httpOnly"] is True and token["secure"] is True
    assert token["expires"] == 2_000_000_000.0
    assert visitor["httpOnly"] is False
    assert visitor["expires"] > time.time()


def test_netscape_round_trip():
    source = [
        {
            "name": "a",
            "value": "1",
            "domain": ".x.com",
            "path": "/",
            "expires": 2_000_000_000,
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",
        },
        {
            "name": "b",
            "value": "2",
            "domain": "y.com",
            "path": "/p",
            "expires": 2_000_000_000,
            "httpOnly": False,
            "secure": False,
            "sameSite": "Lax",
        },
    ]
    parsed = cookies.parse_cookies(cookies._to_netscape(source))
    assert [(c["name"], c["domain"], c["path"], c["httpOnly"]) for c in parsed] == [
        ("a", ".x.com", "/", True),
        ("b", "y.com", "/p", False),
    ]


def test_netscape_round_trip_keeps_empty_value():
    source = [
        {"name": "filled", "domain": "example.test", "value": "test"},
        {"name": "empty", "domain": "example.test", "value": "", "httpOnly": True},
    ]
    text = cookies._to_netscape(source)
    assert text.splitlines()[-1].endswith("\tempty\t")
    parsed = cookies.parse_cookies(text.replace("\n", "\r\n"))
    assert [(c["name"], c["value"], c["httpOnly"]) for c in parsed] == [
        ("filled", "test", False),
        ("empty", "", True),
    ]


def test_extension_json_round_trip():
    source = [
        {
            "name": "a",
            "value": "1",
            "domain": "y.com",
            "path": "/",
            "expires": -1,
            "httpOnly": False,
            "secure": True,
            "sameSite": "None",
        }
    ]
    [ext] = cookies._to_extension_json(source)
    assert ext["hostOnly"] is True and ext["session"] is True
    assert "expirationDate" not in ext
    assert ext["sameSite"] == "no_restriction"
    [back] = cookies.parse_cookies(json.dumps([ext]))
    assert back["domain"] == "y.com" and back["sameSite"] == "None"


def test_export_rejects_unknown_format():
    with pytest.raises(cookies.CookieError):
        cookies.export_cookies("p", "windows", "xml")


def test_non_numeric_expiry_is_treated_as_session():
    [c] = cookies.parse_cookies(json.dumps([_ext_cookie(expirationDate="session")]))
    assert c["expires"] > time.time() + 300 * 24 * 3600


def _export_cases():
    session_expiry = 1_700_000_000 + 365 * 24 * 3600
    expected = {
        "name": "sid",
        "value": "abc",
        "domain": ".example.com",
        "path": "/",
        "httpOnly": True,
        "secure": True,
        "sameSite": "Lax",
        "expires": 2_000_000_000.0,
    }
    cases = []

    def add(label, data, **changes):
        cases.append((label, json.dumps(data), [dict(expected, **changes)]))

    for same_site, parsed in (
        (None, "None"),
        ("no_restriction", "None"),
        ("lax", "Lax"),
        ("strict", "Strict"),
        ("unspecified", "Lax"),
    ):
        add(
            f"cookie-editor-{same_site}",
            [_ext_cookie(sameSite=same_site, storeId=None)],
            sameSite=parsed,
        )
    session = _ext_cookie(session=True)
    del session["expirationDate"]
    add("cookie-editor-session", [session], expires=session_expiry)
    add(
        "edit-this-cookie",
        [_ext_cookie(id=1, storeId="0", expirationDate=2_000_000_000.5)],
        expires=2_000_000_000.5,
    )
    add("gologin-gpm-extension-layout", [_ext_cookie(storeId="0")])
    add("cookies-wrapper", {"cookies": [_ext_cookie()]})
    add("single-object", _ext_cookie())
    for variant in ("null", "absent", "number"):
        item = _ext_cookie()
        del item["expirationDate"]
        if variant != "absent":
            item["expires"] = None if variant == "null" else 2_000_000_000
        add(
            f"playwright-expires-{variant}",
            [item],
            expires=2_000_000_000.0 if variant == "number" else session_expiry,
        )
    for field in (
        "value",
        "path",
        "sameSite",
        "hostOnly",
        "httpOnly",
        "secure",
        "session",
        "expirationDate",
        "expires",
        "storeId",
        "id",
    ):
        for variant in ("null", "absent"):
            item = _ext_cookie(domain="example.com", secure=False)
            if variant == "null":
                item[field] = None
            else:
                item.pop(field, None)
            changes = {"secure": False}
            if field == "value":
                changes["value"] = "None" if variant == "null" else ""
            elif field == "sameSite":
                changes.update(sameSite="None", secure=True)
            elif field == "hostOnly":
                changes["domain"] = "example.com"
            elif field == "httpOnly":
                changes["httpOnly"] = False
            elif field == "expirationDate":
                changes["expires"] = session_expiry
            add(f"{field}-{variant}", [item], **changes)
    for field in ("name", "domain"):
        for variant in ("null", "absent"):
            item = _ext_cookie()
            if variant == "null":
                item[field] = None
            else:
                del item[field]
            cases.append((f"{field}-{variant}", json.dumps([item]), []))
    for field, value, changes in (
        ("value", 123, {"value": "123"}),
        ("value", {}, {"value": "{}"}),
        ("path", 123, {"path": 123}),
        ("path", [], {"path": "/"}),
        ("sameSite", [], {"sameSite": "Lax"}),
        ("hostOnly", 0, {}),
        ("httpOnly", "false", {}),
        ("secure", [], {"secure": False}),
        ("session", 1, {"expires": session_expiry}),
        ("expirationDate", {}, {"expires": session_expiry}),
        ("expires", [], {}),
        ("name", 123, {"name": 123}),
    ):
        add(f"coerced-{field}-{type(value).__name__}", [_ext_cookie(**{field: value})], **changes)
    cases.append(("non-object-entries", json.dumps([None, 123, [], _ext_cookie()]), [expected]))
    cases.append(("empty", "[]", []))
    cases.append(
        (
            "netscape-http-only-session",
            "# Netscape HTTP Cookie File\n#HttpOnly_.example.com\tTRUE\t/\tTRUE\t0\tsid\tabc\n",
            [dict(expected, expires=session_expiry)],
        )
    )
    return cases


EXPORT_CASES = _export_cases()


@pytest.mark.parametrize("label, text, expected", EXPORT_CASES, ids=[c[0] for c in EXPORT_CASES])
def test_realistic_export_shapes(label, text, expected, monkeypatch):
    monkeypatch.setattr(cookies.time, "time", lambda: 1_700_000_000)
    assert cookies.parse_cookies(text) == expected


INVALID_COOKIES = [
    ([_ext_cookie(domain=123, hostOnly=False)], "domain"),
    ([_ext_cookie(domain=123, hostOnly=True)], "domain"),
    ([_ext_cookie(domain=["example.com"])], "domain"),
    ([_ext_cookie(domain={"host": "example.com"})], "domain"),
    ([_ext_cookie(domain=True)], "domain"),
    ({"cookies": {}}, "list"),
]


@pytest.mark.parametrize("data, message", INVALID_COOKIES)
def test_parse_rejects_wrong_cookie_types(data, message):
    with pytest.raises(cookies.CookieError, match=message):
        cookies.parse_cookies(json.dumps(data))


@pytest.fixture
def cookie_client(monkeypatch):
    monkeypatch.setattr("src.api.app.API_TOKEN", "")
    monkeypatch.setattr("src.api.auth.API_TOKEN", "")
    profile = Profile("p", engine="chrome")
    container = SimpleNamespace(
        profile_manager=SimpleNamespace(profiles={"p": profile}, get_profile={"p": profile}.get),
        browser_launcher=SimpleNamespace(
            is_running=lambda _: False, exclusive=lambda _: nullcontext()
        ),
    )
    return TestClient(
        create_app(container), base_url="http://127.0.0.1", raise_server_exceptions=False
    )


@pytest.mark.parametrize("data, message", INVALID_COOKIES + [([], "No valid cookies")])
def test_cookie_route_rejects_malformed_input(cookie_client, monkeypatch, data, message):
    def unexpected_tool(*args, **kwargs):
        pytest.fail("Malformed input must not reach the browser")

    monkeypatch.setattr(cookies, "_call_tool", unexpected_tool)
    response = cookie_client.post("/api/v1/profiles/p/cookies", json={"content": json.dumps(data)})
    assert response.status_code == 200, response.text
    assert response.json()["success"] is False
    assert message in response.json()["error"]


def test_cookie_route_valid_import(cookie_client, monkeypatch):
    def import_tool(action, name, os_type, payload, engine):
        assert (action, name, engine) == ("import", "p", "chrome")
        assert json.loads(payload)[0]["domain"] == ".example.com"
        return {"imported": 1}

    monkeypatch.setattr(cookies, "_call_tool", import_tool)
    response = cookie_client.post(
        "/api/v1/profiles/p/cookies", json={"content": json.dumps([_ext_cookie()])}
    )
    assert response.status_code == 200
    assert response.json() == {"success": True, "imported": 1, "error": None}


def test_cookie_tool_camoufox_lease_require_store_and_telemetry(monkeypatch, tmp_path):
    from src.core import config
    from src.services.browser import cookie_tool, cores
    from src.services.browser.lease import profile_lease

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    pdir = data_dir / "p"
    pdir.mkdir(parents=True)
    store = tmp_path / "profiles.json"
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))

    # Missing PROFILES_FILE fails closed for BOTH chrome and camoufox.
    for eng in ("chrome", "camoufox"):
        with pytest.raises(cores.CoreError, match="missing"):
            asyncio.run(cookie_tool._run("export", "p", "macos", [], eng))

    # Second-process / held lease blocks camoufox cookie tool before browser start.
    store.write_text(json.dumps({"p": {"engine": "camoufox", "core_version": None}}))
    with profile_lease(pdir), pytest.raises((BlockingIOError, PermissionError)):
        asyncio.run(cookie_tool._run("export", "p", "macos", [], "camoufox"))

    # Pending migration passes persist=False until browser enters, and telemetry=False.
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    captured = {}

    class FakeCtx:
        async def __aenter__(self):
            assert not (pdir / "fingerprint.json").exists()
            return self

        async def __aexit__(self, *_):
            return False

        async def cookies(self):
            return [{"name": "a", "value": "1"}]

    def fake_camoucat(**kwargs):
        captured.update(kwargs)
        return FakeCtx()

    monkeypatch.setattr(cookie_tool, "_async_camoucat", fake_camoucat)
    monkeypatch.setattr(
        cookie_tool, "resolve_camoufox_launch_target", lambda *_a, **_kw: (exe, True)
    )
    monkeypatch.setattr(
        cookie_tool,
        "load_or_create",
        lambda pd, os_t, persist=True: (
            captured.setdefault("persist", persist) and {"navigator": {}} or {"navigator": {}}
        ),
    )
    res = asyncio.run(cookie_tool._run("export", "p", "macos", [], "camoufox"))
    assert res == {"cookies": [{"name": "a", "value": "1"}]}
    assert captured["telemetry"] is False
    assert captured["executable_path"] == str(exe)
    assert captured["persist"] is False
    assert (pdir / "fingerprint.json").exists()

    # Refusal happens before _prepare_storage() / load_or_create().
    monkeypatch.setattr(
        cookie_tool,
        "resolve_camoufox_launch_target",
        Mock(side_effect=cores.CoreError("sibling zip mismatch")),
    )
    monkeypatch.setattr(
        cookie_tool, "load_or_create", lambda *_a, **_kw: pytest.fail("must not write fp")
    )
    with pytest.raises(cores.CoreError, match="sibling zip mismatch"):
        asyncio.run(cookie_tool._run("export", "p", "macos", [], "camoufox"))


@pytest.mark.parametrize(
    "expires",
    ["\u00b2", "9" * 400, "-1", "1.5", ""],
    ids=["superscript", "overflow", "negative", "float", "empty"],
)
def test_netscape_unusable_expiry_becomes_session_cookie(expires):
    before = time.time()
    [cookie] = cookies.parse_cookies(f".example.com\tTRUE\t/\tFALSE\t{expires}\tsid\tv")
    assert before + cookies._SESSION_COOKIE_TTL <= cookie["expires"] < float("inf")


@pytest.mark.parametrize("expiry", ["1e400", "Infinity", "-Infinity", "NaN", '"1e999"', '"inf"'])
@pytest.mark.parametrize("field", ["expirationDate", "expires"])
def test_json_non_finite_expiry_becomes_session_cookie(field, expiry):
    before = time.time()
    [cookie] = cookies.parse_cookies(
        f'[{{"name": "sid", "value": "v", "domain": "example.com", "{field}": {expiry}}}]'
    )
    assert before + cookies._SESSION_COOKIE_TTL <= cookie["expires"] < float("inf")
    json.dumps(cookie, allow_nan=False)


def test_deeply_nested_cookie_json_is_reported_as_invalid_json():
    with pytest.raises(cookies.InvalidCookieJSONError):
        cookies.parse_cookies("[" * 100_000)


@pytest.mark.parametrize(
    "text",
    [
        '\ufeff[{"name": "sid", "value": "v", "domain": ".example.com"}]',
        "\ufeff.example.com\tTRUE\t/\tFALSE\t0\tsid\tv",
    ],
    ids=["json", "netscape"],
)
def test_cookie_text_with_byte_order_mark(text):
    [cookie] = cookies.parse_cookies(text)
    assert (cookie["name"], cookie["domain"]) == ("sid", ".example.com")


def _make_symlink(link, target):
    try:
        link.symlink_to(target)
    except FileExistsError:
        raise
    except OSError as exc:
        pytest.skip(f"Symlinks unavailable on this platform: {exc}")


def test_cookie_export_import_relaunch_cleans_dangling_camoufox_lock(monkeypatch, tmp_path):
    from src.core import config
    from src.services.browser import cookie_tool, cores
    from src.services.browser.lease import profile_lease

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    pdir = data_dir / "p"
    pdir.mkdir(parents=True)
    ver = cores.CAMOUFOX_VERSION
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
    _make_symlink(pdir / "lock", "127.0.0.1:+10001")
    store = tmp_path / "profiles.json"
    store.write_text(json.dumps({"p": {"engine": "camoufox", "core_version": ver}}))
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cores, "bound_executable", lambda _eng, _ver: exe)
    monkeypatch.setattr(cookie_tool, "load_or_create", lambda *_a, **_kw: {"navigator": {}})

    stored_cookies = []
    leave_counter = {"n": 0}

    class FakeCamoucat:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            leave_counter["n"] += 1
            (pdir / "lock").unlink(missing_ok=True)
            _make_symlink(pdir / "lock", f"127.0.0.1:+2000{leave_counter['n']}")
            return False

        async def cookies(self):
            return list(stored_cookies)

        async def add_cookies(self, items):
            stored_cookies.extend(items)

    monkeypatch.setattr(cookie_tool, "_async_camoucat", FakeCamoucat)

    # Export succeeds despite pre-existing stale lock symlink and cleans what browser leaves behind.
    res_exp = asyncio.run(cookie_tool._run("export", "p", "linux", [], "camoufox"))
    assert res_exp == {"cookies": []}
    assert not (pdir / "lock").is_symlink()

    # Import chains cleanly and leaves no stale lock symlink.
    sample = [{"name": "sid", "value": "v1", "domain": ".example.com", "path": "/"}]
    res_imp = asyncio.run(cookie_tool._run("import", "p", "linux", sample, "camoufox"))
    assert res_imp == {"imported": 1}
    assert not (pdir / "lock").is_symlink()

    # Simulate an external leftover lock symlink before relaunching under held lease.
    _make_symlink(pdir / "lock", "127.0.0.1:+30001")
    with profile_lease(pdir):
        resolved_exe, pending = cores.resolve_camoufox_launch_target("p", pdir, ver)
    assert resolved_exe == exe
    assert pending is False
    assert not (pdir / "lock").is_symlink()

    # Browser crash during __aenter__ still cleans transient lock symlink in finally.
    class CrashingCamoucat:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            _make_symlink(pdir / "lock", "127.0.0.1:+40001")
            raise RuntimeError("boom on start")

        async def __aexit__(self, *_):
            return False

    monkeypatch.setattr(cookie_tool, "_async_camoucat", CrashingCamoucat)
    with pytest.raises(RuntimeError, match="boom on start"):
        asyncio.run(cookie_tool._run("export", "p", "linux", [], "camoufox"))
    assert not (pdir / "lock").is_symlink()


def test_runner_cleans_stale_camoufox_lock_symlink_on_exit(monkeypatch, tmp_path):
    from src.core import config
    from src.services.browser import cores, runner
    from src.services.browser.lease import profile_lease

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    pdir = data_dir / "rp"
    pdir.mkdir(parents=True)
    ver = cores.CAMOUFOX_VERSION
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"
    store.write_text(json.dumps({"rp": {"engine": "camoufox", "core_version": ver}}))

    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(runner, "exit_ip", lambda _p: "203.0.113.10")
    monkeypatch.setattr(runner, "stable_locale", lambda *_a, **_kw: "en-US")
    monkeypatch.setattr(runner, "pin_geoip_locale", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "ensure_google_search", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "load_or_create", lambda *_a, **_kw: {"navigator": {}})
    monkeypatch.setattr(runner, "HEADLESS", True)
    monkeypatch.setattr(cores, "resolve_camoufox_launch_target", lambda *_a, **_kw: (exe, False))

    class CrashingRunnerCamoucat:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            _make_symlink(pdir / "lock", "127.0.0.1:+50001")
            raise RuntimeError("runner boom")

        async def __aexit__(self, *_):
            return False

    monkeypatch.setattr(runner, "_async_camoucat", CrashingRunnerCamoucat)
    with profile_lease(pdir):
        rc = asyncio.run(runner.run_browser("rp", "", "linux", "", "en-US", ver))
    assert rc == 1
    assert not (pdir / "lock").is_symlink()


def test_cookie_and_runner_preserve_lock_when_native_lock_busy_or_prelaunch_fails(
    monkeypatch, tmp_path
):
    from src.core import config
    from src.services.browser import cookie_tool, cores, runner
    from src.services.browser.lease import profile_lease
    from tests.test_core_manager import _hold_native_lock_subprocess

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    pdir = data_dir / "busy_p"
    pdir.mkdir(parents=True)
    ver = cores.CAMOUFOX_VERSION
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
    lock_name = "parent.lock" if os.name == "nt" else ".parentlock"
    native_lock = pdir / lock_name
    native_lock.write_bytes(b"")
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"
    store.write_text(json.dumps({"busy_p": {"engine": "camoufox", "core_version": ver}}))

    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cores, "resolve_camoufox_launch_target", lambda *_a, **_kw: (exe, False))
    monkeypatch.setattr(
        cookie_tool, "resolve_camoufox_launch_target", lambda *_a, **_kw: (exe, False)
    )
    monkeypatch.setattr(cookie_tool, "load_or_create", lambda *_a, **_kw: {"navigator": {}})
    monkeypatch.setattr(runner, "load_or_create", lambda *_a, **_kw: {"navigator": {}})
    monkeypatch.setattr(runner, "HEADLESS", True)

    class CrashingCamoucat:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            lock_p = pdir / "lock"
            if not lock_p.is_symlink():
                _make_symlink(lock_p, f"127.0.0.1:+{proc.pid}")
            raise RuntimeError("boom during enter")

        async def __aexit__(self, *_):
            return False

    proc = _hold_native_lock_subprocess(native_lock)
    try:
        # Busy native lock blocks pre-entry writes/entry without needing a companion symlink.
        monkeypatch.setattr(cookie_tool, "_async_camoucat", CrashingCamoucat)
        with pytest.raises(cores.CoreError, match="native profile lock"):
            asyncio.run(cookie_tool._run("export", "busy_p", "linux", [], "camoufox"))

        monkeypatch.setattr(runner, "exit_ip", lambda _p: "203.0.113.10")
        monkeypatch.setattr(runner, "stable_locale", lambda *_a, **_kw: "en-US")
        monkeypatch.setattr(runner, "pin_geoip_locale", lambda *_a, **_kw: None)
        monkeypatch.setattr(runner, "ensure_google_search", lambda *_a, **_kw: None)
        monkeypatch.setattr(runner, "_async_camoucat", CrashingCamoucat)
        with profile_lease(pdir):
            rc = asyncio.run(runner.run_browser("busy_p", "", "linux", "", "en-US", ver))
        assert rc == 1

        # Exit cleanup preserves a companion lock symlink while the native lock is held.
        monkeypatch.setattr(
            cookie_tool, "verify_profile_ready_for_camoufox", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(cores, "verify_profile_ready_for_camoufox", lambda *_a, **_kw: None)
        with pytest.raises(RuntimeError, match="boom during enter"):
            asyncio.run(cookie_tool._run("export", "busy_p", "linux", [], "camoufox"))
        assert (pdir / "lock").is_symlink()

        with profile_lease(pdir):
            rc = asyncio.run(runner.run_browser("busy_p", "", "linux", "", "en-US", ver))
        assert rc == 1
        assert (pdir / "lock").is_symlink()
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=5)

    # Pre-launch failure (before _async_camoucat is entered) does not remove lock symlink.
    def fail_exit_ip(_p):
        raise RuntimeError("proxy dead")

    monkeypatch.setattr(runner, "exit_ip", fail_exit_ip)
    with profile_lease(pdir):
        rc_pre = asyncio.run(runner.run_browser("busy_p", "", "linux", "", "en-US", ver))
    assert rc_pre == 1
    assert (pdir / "lock").is_symlink()


def test_cookie_and_runner_preserve_live_symlink_only_lock_and_clean_stale_on_exit(
    monkeypatch, tmp_path
):
    import subprocess
    import sys

    from src.core import config
    from src.services.browser import cookie_tool, cores, runner
    from src.services.browser.lease import profile_lease

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    pdir = data_dir / "sym_p"
    pdir.mkdir(parents=True)
    ver = cores.CAMOUFOX_VERSION
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"
    store.write_text(json.dumps({"sym_p": {"engine": "camoufox", "core_version": ver}}))

    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cores, "resolve_camoufox_launch_target", lambda *_a, **_kw: (exe, False))
    monkeypatch.setattr(
        cookie_tool, "resolve_camoufox_launch_target", lambda *_a, **_kw: (exe, False)
    )
    monkeypatch.setattr(cookie_tool, "load_or_create", lambda *_a, **_kw: {"navigator": {}})
    monkeypatch.setattr(runner, "load_or_create", lambda *_a, **_kw: {"navigator": {}})
    monkeypatch.setattr(runner, "HEADLESS", True)
    monkeypatch.setattr(runner, "exit_ip", lambda _p: "203.0.113.10")
    monkeypatch.setattr(runner, "stable_locale", lambda *_a, **_kw: "en-US")
    monkeypatch.setattr(runner, "pin_geoip_locale", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "ensure_google_search", lambda *_a, **_kw: None)

    lock_path = pdir / "lock"
    current_target = {"val": ""}

    class CrashingCamoucat:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            if lock_path.is_symlink():
                lock_path.unlink()
            _make_symlink(lock_path, current_target["val"])
            raise RuntimeError("boom during enter")

        async def __aexit__(self, *_):
            return False

    monkeypatch.setattr(cookie_tool, "_async_camoucat", CrashingCamoucat)
    monkeypatch.setattr(runner, "_async_camoucat", CrashingCamoucat)

    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for target in (f"127.0.0.1:{proc.pid}", "198.51.100.99:4242"):
            current_target["val"] = target
            if lock_path.is_symlink():
                lock_path.unlink()
            with pytest.raises(RuntimeError, match="boom during enter"):
                asyncio.run(cookie_tool._run("export", "sym_p", "linux", [], "camoufox"))
            assert lock_path.is_symlink()

            lock_path.unlink()
            with profile_lease(pdir):
                rc = asyncio.run(runner.run_browser("sym_p", "", "linux", "", "en-US", ver))
            assert rc == 1
            assert lock_path.is_symlink()
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=5)

    # Dead local PID fallback symlink is confirmed stale and cleaned up on exit for both paths.
    current_target["val"] = f"127.0.0.1:{proc.pid}"
    if lock_path.is_symlink():
        lock_path.unlink()
    with pytest.raises(RuntimeError, match="boom during enter"):
        asyncio.run(cookie_tool._run("export", "sym_p", "linux", [], "camoufox"))
    assert not lock_path.is_symlink()

    with profile_lease(pdir):
        rc = asyncio.run(runner.run_browser("sym_p", "", "linux", "", "en-US", ver))
    assert rc == 1
    assert not lock_path.is_symlink()


def test_cookie_prelaunch_strict_verification_blocks_writes_and_browser_on_errors_or_swap(
    monkeypatch, tmp_path
):
    import errno
    import sys
    from contextlib import contextmanager
    from pathlib import Path

    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool, cores, fingerprint
    from src.services.profile.manager import ProfileManager

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    pdir = data_dir / "strict_p"
    pdir.mkdir(parents=True)
    ver = cores.CAMOUFOX_VERSION
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    pm = ProfileManager()
    pm.profiles["strict_p"] = Profile(
        "strict_p", os_type="linux", engine="camoufox", core_version=ver
    )
    pm.profiles["NoDirProf"] = Profile(
        "NoDirProf", os_type="linux", engine="camoufox", core_version=ver
    )
    pm.save_profiles(strict=True)
    monkeypatch.setattr(cores, "bound_executable", lambda _eng, _ver: exe)

    fp_writes = 0
    open_calls = 0

    def spy_load_or_create(profile_dir, os_type, *, persist=True):
        nonlocal fp_writes
        if persist:
            fp_writes += 1
        return fingerprint.load_or_create(profile_dir, os_type, persist=persist)

    def spy_open(*_a, **_kw):
        nonlocal open_calls
        open_calls += 1

        class _Ctx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

            async def cookies(self):
                return []

        return _Ctx()

    monkeypatch.setattr(cookie_tool, "load_or_create", spy_load_or_create)
    monkeypatch.setattr(cookie_tool, "_open", spy_open)
    monkeypatch.setattr(fingerprint, "ensure_camoucat_ready", lambda: None)
    monkeypatch.setattr(
        "sys.modules",
        dict(
            sys.modules,
            **{
                "camoucat.fingerprints": type(
                    "FakeFp", (), {"generate_fingerprint": staticmethod(lambda os: {"os": os})}
                )()
            },
        ),
    )

    if os.name != "nt":
        # Sub-case 1: EMFILE on os.open(pdir) raises CoreError with zero writes and zero launches.
        _make_symlink(pdir / "lock", f"127.0.0.1:{os.getpid()}")
        orig_open = cores.os.open

        def emfile_open(path, flags, *args, **kwargs):
            if Path(path) == pdir:
                raise OSError(errno.EMFILE, "Too many open files")
            return orig_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(cores.os, "open", emfile_open)
        with pytest.raises(cores.CoreError, match="Cannot open profile directory"):
            asyncio.run(cookie_tool._run("export", "strict_p", "linux", [], "camoufox"))
        assert fp_writes == 0 and open_calls == 0
        assert (pdir / "lock").is_symlink()
        assert not (pdir / "fingerprint.json").exists()
        monkeypatch.setattr(cores.os, "open", orig_open)

        # Sub-case 2: mismatched os.fstat(dir_fd) raises CoreError with zero writes and zero launches.
        orig_fstat = cores.os.fstat

        def bad_fstat(fd):
            st = orig_fstat(fd)
            return os.stat_result(
                (
                    st.st_mode,
                    st.st_ino + 999,
                    st.st_dev,
                    st.st_nlink,
                    st.st_uid,
                    st.st_gid,
                    st.st_size,
                    st.st_atime,
                    st.st_mtime,
                    st.st_ctime,
                )
            )

        monkeypatch.setattr(cores.os, "fstat", bad_fstat)
        with pytest.raises(cores.CoreError, match="identity changed"):
            asyncio.run(cookie_tool._run("export", "strict_p", "linux", [], "camoufox"))
        assert fp_writes == 0 and open_calls == 0
        assert (pdir / "lock").is_symlink()
        assert not (pdir / "fingerprint.json").exists()
        monkeypatch.setattr(cores.os, "fstat", orig_fstat)

        # Sub-case 3: mid-cleanup dir swap cleans orig/lock but blocks write/launch on replacement.
        (pdir / "lock").unlink()
        _make_symlink(pdir / "lock", "127.0.0.1:+10001")
        moved = tmp_path / "strict_moved"
        replacement = tmp_path / "strict_replacement"
        replacement.mkdir()
        _make_symlink(replacement / "lock", "127.0.0.1:+10002")
        orig_guard = cores.firefox_native_lock_guard
        swapped = False

        @contextmanager
        def swapping_guard(source: Path, *, dir_fd: int | None = None):
            nonlocal swapped
            with orig_guard(source, dir_fd=dir_fd) as verified_lock:
                if not swapped:
                    swapped = True
                    pdir.rename(moved)
                    replacement.rename(pdir)
                yield verified_lock

        monkeypatch.setattr(cores, "firefox_native_lock_guard", swapping_guard)
        with pytest.raises(cores.CoreError, match="identity changed"):
            asyncio.run(cookie_tool._run("export", "strict_p", "linux", [], "camoufox"))
        assert swapped is True
        assert fp_writes == 0 and open_calls == 0
        assert not (moved / "lock").is_symlink()
        assert (pdir / "lock").is_symlink()
        assert not (pdir / "fingerprint.json").exists()
        monkeypatch.setattr(cores, "firefox_native_lock_guard", orig_guard)

        # Restore original profile dir for sub-case 4.
        pdir.rename(replacement)
        moved.rename(pdir)

    # Sub-case 4: pre-write swap right after resolve_camoufox_launch_target blocks write/launch.
    replacement4 = tmp_path / "strict_repl4"
    moved4 = tmp_path / "strict_moved4"
    replacement4.mkdir()
    orig_resolve = cookie_tool.resolve_camoufox_launch_target

    def swapping_resolve(name: str, profile_dir: Path, bound_core: str):
        res = orig_resolve(name, profile_dir, bound_core)
        profile_dir.rename(moved4)
        replacement4.rename(profile_dir)
        return res

    monkeypatch.setattr(cookie_tool, "resolve_camoufox_launch_target", swapping_resolve)
    with pytest.raises(cores.CoreError, match="identity changed"):
        asyncio.run(cookie_tool._run("export", "strict_p", "linux", [], "camoufox"))
    assert fp_writes == 0 and open_calls == 0
    assert not (pdir / "fingerprint.json").exists()
    monkeypatch.setattr(cookie_tool, "resolve_camoufox_launch_target", orig_resolve)

    # Sub-case 5: brand-new absent profile still passes strict verification and launches.
    res = asyncio.run(cookie_tool._run("export", "NoDirProf", "linux", [], "camoufox"))
    assert res == {"cookies": []}
    assert fp_writes == 1 and open_calls == 1


def test_cookie_symlink_replacement_and_busy_or_late_locks_block_writes_and_entry(
    monkeypatch, tmp_path
):
    import sys
    from pathlib import Path

    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool, cores, fingerprint
    from src.services.profile.manager import ProfileManager
    from tests.test_core_manager import _hold_native_lock_subprocess

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    pdir = data_dir / "sym_repl_p"
    pdir.mkdir(parents=True)
    ver = cores.CAMOUFOX_VERSION
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    pm = ProfileManager()
    pm.profiles["sym_repl_p"] = Profile(
        "sym_repl_p", os_type="linux", engine="camoufox", core_version=ver
    )
    pm.save_profiles(strict=True)
    monkeypatch.setattr(cores, "bound_executable", lambda _eng, _ver: exe)

    fp_writes = 0
    open_calls = 0

    def spy_load_or_create(profile_dir, os_type, *, persist=True):
        nonlocal fp_writes
        if persist:
            fp_writes += 1
        return fingerprint.load_or_create(profile_dir, os_type, persist=persist)

    def spy_open(*_a, **_kw):
        nonlocal open_calls
        open_calls += 1

        class _Ctx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

            async def cookies(self):
                return []

        return _Ctx()

    monkeypatch.setattr(cookie_tool, "load_or_create", spy_load_or_create)
    monkeypatch.setattr(cookie_tool, "_open", spy_open)
    monkeypatch.setattr(fingerprint, "ensure_camoucat_ready", lambda: None)
    fake_fp_mod = type(
        "FakeFp", (), {"generate_fingerprint": staticmethod(lambda os: {"os": os})}
    )()
    monkeypatch.setitem(sys.modules, "camoucat.fingerprints", fake_fp_mod)

    # 1. Symlink replacement after resolve blocks writes and browser entry.
    other_102 = tmp_path / "other_102"
    other_102.mkdir()
    moved_orig = tmp_path / "moved_orig_101"
    orig_resolve = cookie_tool.resolve_camoufox_launch_target

    def symlink_swap_resolve(name: str, profile_dir: Path, bound_core: str):
        res = orig_resolve(name, profile_dir, bound_core)
        profile_dir.rename(moved_orig)
        _make_symlink(profile_dir, other_102)
        return res

    monkeypatch.setattr(cookie_tool, "resolve_camoufox_launch_target", symlink_swap_resolve)
    with pytest.raises(cores.CoreError, match="symbolic link"):
        asyncio.run(cookie_tool._run("export", "sym_repl_p", "linux", [], "camoufox"))
    assert fp_writes == 0 and open_calls == 0
    assert not (other_102 / "fingerprint.json").exists()
    monkeypatch.setattr(cookie_tool, "resolve_camoufox_launch_target", orig_resolve)
    pdir.unlink()
    moved_orig.rename(pdir)

    # 1b. Symlink replacement during generate_fingerprint blocks persistence in fingerprint.py.
    def symlink_swap_gen(*, os: str):
        pdir.rename(moved_orig)
        _make_symlink(pdir, other_102)
        return {"os": os}

    fake_fp_mod_swap = type(
        "FakeFp", (), {"generate_fingerprint": staticmethod(symlink_swap_gen)}
    )()
    monkeypatch.setitem(sys.modules, "camoucat.fingerprints", fake_fp_mod_swap)
    with pytest.raises(RuntimeError, match="symbolic link"):
        asyncio.run(cookie_tool._run("export", "sym_repl_p", "linux", [], "camoufox"))
    assert open_calls == 0
    assert not (other_102 / "fingerprint.json").exists()
    monkeypatch.setitem(sys.modules, "camoucat.fingerprints", fake_fp_mod)
    pdir.unlink()
    moved_orig.rename(pdir)

    # 2a. Busy regular .parentlock/parent.lock alone (zero symlinks) blocks writes and entry.
    lock_name = "parent.lock" if os.name == "nt" else ".parentlock"
    native_lock = pdir / lock_name
    native_lock.write_bytes(b"")
    proc = _hold_native_lock_subprocess(native_lock)
    try:
        fp_writes = 0
        with pytest.raises(cores.CoreError, match="native profile lock"):
            asyncio.run(cookie_tool._run("export", "sym_repl_p", "linux", [], "camoufox"))
        assert fp_writes == 0 and open_calls == 0
        assert not (pdir / "fingerprint.json").exists()
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=5)

    # 2b. Live lock symlink appearing after resolve blocks writes/entry and is NOT deleted.
    orig_pinned = cookie_tool.PinnedStorageRoot

    class LateLockPinned(orig_pinned):
        def clear_resolved_import_journals(self, names, *args, **kwargs):
            res = super().clear_resolved_import_journals(names, *args, **kwargs)
            _make_symlink(pdir / "lock", f"127.0.0.1:{os.getpid()}")
            return res

    monkeypatch.setattr(cookie_tool, "PinnedStorageRoot", LateLockPinned)
    with pytest.raises(cores.CoreError, match="browser lock artifact is present"):
        asyncio.run(cookie_tool._run("export", "sym_repl_p", "linux", [], "camoufox"))
    assert fp_writes == 0 and open_calls == 0
    assert (pdir / "lock").is_symlink()
    assert not (pdir / "fingerprint.json").exists()
    monkeypatch.setattr(cookie_tool, "PinnedStorageRoot", orig_pinned)
    (pdir / "lock").unlink()

    # Once released/clean, cookie_tool._run succeeds (proving guard released native lock).
    res = asyncio.run(cookie_tool._run("export", "sym_repl_p", "linux", [], "camoufox"))
    assert res == {"cookies": []}
    assert fp_writes == 1 and open_calls == 1


def test_runner_swap_during_exit_ip_blocks_geo_locale_write_and_launch(monkeypatch, tmp_path):
    from src.core import config
    from src.services.browser import cores, runner
    from src.services.browser.lease import profile_lease

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    pdir = data_dir / "geo_p"
    pdir.mkdir(parents=True)
    moved = tmp_path / "geo_moved_101"
    replacement = tmp_path / "geo_repl_102"
    replacement.mkdir()
    ver = cores.CAMOUFOX_VERSION
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"
    store.write_text(json.dumps({"geo_p": {"engine": "camoufox", "core_version": ver}}))

    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cores, "resolve_camoufox_launch_target", lambda *_a, **_kw: (exe, False))
    monkeypatch.setattr(runner, "load_or_create", lambda *_a, **_kw: {"navigator": {}})
    monkeypatch.setattr(runner, "HEADLESS", True)
    monkeypatch.setattr(runner, "pin_geoip_locale", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "ensure_google_search", lambda *_a, **_kw: None)

    browser_calls = 0

    class ForbiddenCamoucat:
        def __init__(self, **_kwargs):
            nonlocal browser_calls
            browser_calls += 1

        async def __aenter__(self):
            raise AssertionError("browser must not launch after replacement")

        async def __aexit__(self, *_):
            return False

    monkeypatch.setattr(runner, "_async_camoucat", ForbiddenCamoucat)

    def swap_exit_ip(_p):
        pdir.rename(moved)
        replacement.rename(pdir)
        return "203.0.113.10"

    monkeypatch.setattr(runner, "exit_ip", swap_exit_ip)

    from chrome_engine.geo import remembered_locale

    def fake_locale(profile_dir_arg, _ip, *, persist=True):
        return remembered_locale(profile_dir_arg, "US", "en-US", persist=persist), "US"

    monkeypatch.setattr(runner, "_stable_locale_with_region", fake_locale)

    with profile_lease(pdir):
        rc = asyncio.run(runner.run_browser("geo_p", "", "linux", "", "", ver))
    assert rc == 1
    assert not (pdir / "geo_locale.json").exists()
    assert browser_calls == 0


def test_generation_time_locks_block_fingerprint_write_and_browser(monkeypatch, tmp_path):
    """R6 #1: locks acquired during generate_fingerprint block writes and browser entry."""
    import sys

    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool, cores, fingerprint, runner
    from src.services.browser.lease import profile_lease
    from src.services.profile.manager import ProfileManager
    from tests.test_core_manager import _hold_native_lock_subprocess

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    pdir = data_dir / "gen_lock_p"
    pdir.mkdir(parents=True)
    ver = cores.CAMOUFOX_VERSION
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    pm = ProfileManager()
    pm.profiles["gen_lock_p"] = Profile(
        "gen_lock_p", os_type="linux", engine="camoufox", core_version=ver
    )
    pm.save_profiles(strict=True)
    monkeypatch.setattr(cores, "bound_executable", lambda _eng, _ver: exe)
    monkeypatch.setattr(fingerprint, "ensure_camoucat_ready", lambda: None)

    open_calls = 0
    browser_calls = 0
    emitted: list[str] = []

    def spy_open(*_a, **_kw):
        nonlocal open_calls
        open_calls += 1
        raise AssertionError("cookie_tool must not open browser when lock appears during gen")

    class ForbiddenCamoucat:
        def __init__(self, **_kwargs):
            nonlocal browser_calls
            browser_calls += 1

        async def __aenter__(self):
            raise AssertionError("runner must not enter browser when lock appears during gen")

        async def __aexit__(self, *_):
            return False

    monkeypatch.setattr(cookie_tool, "_open", spy_open)
    monkeypatch.setattr(runner, "_async_camoucat", ForbiddenCamoucat)
    monkeypatch.setattr(runner, "_safe_print", emitted.append)
    monkeypatch.setattr(runner, "HEADLESS", True)

    modes = [False]
    if cores._SUPPORTS_CLEANUP_DIR_FD:
        modes.append(True)

    lock_name = "parent.lock" if os.name == "nt" else ".parentlock"
    native_lock = pdir / lock_name
    lock_link = pdir / "lock"

    # Unleased caller continues to work normally.
    unleased_dir = tmp_path / "unleased_fp"
    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type("FakeFp", (), {"generate_fingerprint": staticmethod(lambda os: {"os": os})})(),
    )
    assert fingerprint.load_or_create(str(unleased_dir), "linux", persist=True) == {"os": "linux"}
    assert (unleased_dir / "fingerprint.json").exists()

    held_procs: list = []
    os_pid = os.getpid()
    for use_dir_fd in modes:
        monkeypatch.setattr(cores, "_SUPPORTS_CLEANUP_DIR_FD", use_dir_fd)

        # (a) Busy native .parentlock/parent.lock acquired during generate_fingerprint.
        held_procs.clear()

        def inject_native_lock(*, os: str):
            native_lock.write_bytes(b"")
            held_procs.append(_hold_native_lock_subprocess(native_lock))
            return {"os": os}

        monkeypatch.setitem(
            sys.modules,
            "camoucat.fingerprints",
            type("FakeFp", (), {"generate_fingerprint": staticmethod(inject_native_lock)})(),
        )
        try:
            with pytest.raises(cores.CoreError, match="native profile lock"):
                asyncio.run(cookie_tool._run("export", "gen_lock_p", "linux", [], "camoufox"))
            assert not (pdir / "fingerprint.json").exists()
            assert open_calls == 0
        finally:
            for proc in held_procs:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=5)
            held_procs.clear()

        emitted.clear()
        try:
            with profile_lease(pdir):
                rc = asyncio.run(runner.run_browser("gen_lock_p", "", "linux", "", "", ver))
            assert rc == 1
            assert any(
                line.startswith("LAUNCH_FAILED:") and "native profile lock" in line
                for line in emitted
            )
            assert not (pdir / "fingerprint.json").exists()
            assert browser_calls == 0
        finally:
            for proc in held_procs:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=5)
            held_procs.clear()
        native_lock.unlink(missing_ok=True)

        # (b) Live PID symlink appearing during generate_fingerprint.
        def inject_live_link(*, os: str):
            _make_symlink(lock_link, f"127.0.0.1:{os_pid}")
            return {"os": os}

        monkeypatch.setitem(
            sys.modules,
            "camoucat.fingerprints",
            type("FakeFp", (), {"generate_fingerprint": staticmethod(inject_live_link)})(),
        )
        with pytest.raises(cores.CoreError, match="browser lock artifact is present"):
            asyncio.run(cookie_tool._run("export", "gen_lock_p", "linux", [], "camoufox"))
        assert not (pdir / "fingerprint.json").exists()
        assert lock_link.is_symlink()
        assert open_calls == 0
        lock_link.unlink()

        emitted.clear()
        with profile_lease(pdir):
            rc = asyncio.run(runner.run_browser("gen_lock_p", "", "linux", "", "", ver))
        assert rc == 1
        assert any(
            line.startswith("LAUNCH_FAILED:") and "browser lock artifact" in line
            for line in emitted
        )
        assert not (pdir / "fingerprint.json").exists()
        assert lock_link.is_symlink()
        assert browser_calls == 0
        lock_link.unlink()


def test_absent_profile_exclusive_pin_and_unexpected_158_restore_rejected(monkeypatch, tmp_path):
    """R6 #2: absent profiles exclusively create & pin; unexpected 158 restore fails closed."""
    import sys
    from pathlib import Path

    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool, cores, fingerprint
    from src.services.browser.lease import held_profile_lease_identity, profile_lease
    from src.services.profile.manager import ProfileManager

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    ver = cores.CAMOUFOX_VERSION
    legacy = cores.CAMOUFOX_LEGACY_VERSION
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    pm = ProfileManager()
    for name in ("restored_158", "race_158", "brand_new_ok"):
        pm.profiles[name] = Profile(name, os_type="linux", engine="camoufox", core_version=ver)
    pm.save_profiles(strict=True)
    monkeypatch.setattr(cores, "bound_executable", lambda _eng, _ver: exe)
    monkeypatch.setattr(fingerprint, "ensure_camoucat_ready", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type("FakeFp", (), {"generate_fingerprint": staticmethod(lambda os: {"os": os})})(),
    )

    open_calls = 0

    def spy_open(*_a, **_kw):
        nonlocal open_calls
        open_calls += 1

        class _Ctx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

            async def cookies(self):
                return []

        return _Ctx()

    monkeypatch.setattr(cookie_tool, "_open", spy_open)

    # Outcome A: unlocked 158 directory restored during storage preparation after absent resolve.
    orig_pinned = cookie_tool.PinnedStorageRoot
    restored_dir = data_dir / "restored_158"

    class Restore158Pinned(orig_pinned):
        def clear_resolved_import_journals(self, names, *args, **kwargs):
            res = super().clear_resolved_import_journals(names, *args, **kwargs)
            restored_dir.mkdir()
            (restored_dir / "compatibility.ini").write_text(
                f"[Compatibility]\nLastVersion={legacy}_1/1\n"
            )
            return res

    monkeypatch.setattr(cookie_tool, "PinnedStorageRoot", Restore158Pinned)
    with pytest.raises(cores.CoreError, match="appeared unexpectedly"):
        asyncio.run(cookie_tool._run("export", "restored_158", "linux", [], "camoufox"))
    assert open_calls == 0
    assert not (restored_dir / "fingerprint.json").exists()
    monkeypatch.setattr(cookie_tool, "PinnedStorageRoot", orig_pinned)

    # Outcome B: directory appears right at the os.mkdir race boundary.
    race_dir = data_dir / "race_158"
    orig_mkdir = cores.os.mkdir

    def race_mkdir(path, *args, **kwargs):
        if Path(path) == race_dir:
            orig_mkdir(path, *args, **kwargs)
            (race_dir / "compatibility.ini").write_text(
                f"[Compatibility]\nLastVersion={legacy}_1/1\n"
            )
            raise FileExistsError("simulated concurrent restore")
        return orig_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(cores.os, "mkdir", race_mkdir)
    with (
        profile_lease(race_dir),
        pytest.raises(cores.CoreError, match="appeared unexpectedly"),
    ):
        cores.ensure_pinned_new_profile_dir(race_dir, require_lease=True)
    assert held_profile_lease_identity(race_dir)[1] is None
    assert not (race_dir / "fingerprint.json").exists()
    monkeypatch.setattr(cores.os, "mkdir", orig_mkdir)

    # Outcome C: genuinely brand-new absent profile creates, pins, writes fp, and launches.
    new_dir = data_dir / "brand_new_ok"
    assert not new_dir.exists()
    res = asyncio.run(cookie_tool._run("export", "brand_new_ok", "linux", [], "camoufox"))
    assert res == {"cookies": []}
    assert open_calls == 1
    assert new_dir.is_dir()
    assert (new_dir / "fingerprint.json").exists()


def test_post_entry_directory_swap_blocks_deferred_writes_and_cookies(monkeypatch, tmp_path):
    """R6 #3: swap inside __aenter__ blocks deferred writes/cookies; own native lock succeeds."""
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool, cores, fingerprint, runner
    from src.services.browser.lease import profile_lease
    from src.services.profile.manager import ProfileManager
    from tests.test_core_manager import _hold_native_lock_subprocess

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    pdir = data_dir / "post_entry_p"
    pdir.mkdir(parents=True)
    moved = tmp_path / "post_moved_101"
    replacement = tmp_path / "post_repl_102"
    replacement.mkdir()
    ver = cores.CAMOUFOX_VERSION
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    pm = ProfileManager()
    pm.profiles["post_entry_p"] = Profile(
        "post_entry_p", os_type="linux", engine="camoufox", core_version=ver
    )
    pm.save_profiles(strict=True)
    monkeypatch.setattr(cores, "bound_executable", lambda _eng, _ver: exe)

    # Sub-case A: cookie_tool with pending_migration=True & had_fp=False swaps inside __aenter__.
    monkeypatch.setattr(
        cookie_tool, "resolve_camoufox_launch_target", lambda *_a, **_kw: (exe, True)
    )
    monkeypatch.setattr(cookie_tool, "load_or_create", lambda *_a, **_kw: {"navigator": {}})
    cookies_called = 0

    def swap_open(*_a, **_kw):
        class _Ctx:
            async def __aenter__(self):
                pdir.rename(moved)
                replacement.rename(pdir)
                return self

            async def __aexit__(self, *_):
                return False

            async def cookies(self):
                nonlocal cookies_called
                cookies_called += 1
                return []

        return _Ctx()

    monkeypatch.setattr(cookie_tool, "_open", swap_open)
    with pytest.raises(cores.CoreError, match="identity changed"):
        asyncio.run(cookie_tool._run("export", "post_entry_p", "linux", [], "camoufox"))
    assert not (pdir / "fingerprint.json").exists()
    assert cookies_called == 0
    pdir.rename(replacement)
    moved.rename(pdir)

    # Sub-case B: runner with pending dpr_pin_action + pending_migration swaps inside __aenter__.
    monkeypatch.setattr(cores, "resolve_camoufox_launch_target", lambda *_a, **_kw: (exe, True))
    monkeypatch.setattr(runner, "load_or_create", lambda *_a, **_kw: {"navigator": {}})
    monkeypatch.setattr(runner, "_apply_cross_os_dpr_pref", lambda *_a, **_kw: "2.0")
    monkeypatch.setattr(runner, "HEADLESS", True)
    monkeypatch.setattr(runner, "exit_ip", lambda _p: "203.0.113.10")
    monkeypatch.setattr(runner, "pin_geoip_locale", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "ensure_google_search", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "_stable_locale_with_region", lambda *_a, **_kw: ("en-US", None))
    emitted: list[str] = []
    monkeypatch.setattr(runner, "_safe_print", emitted.append)

    class SwapCamoucat:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            pdir.rename(moved)
            replacement.rename(pdir)
            return self

        async def __aexit__(self, *_):
            return False

    monkeypatch.setattr(runner, "_async_camoucat", SwapCamoucat)
    with profile_lease(pdir):
        rc = asyncio.run(runner.run_browser("post_entry_p", "", "linux", "", "", ver))
    assert rc == 1
    assert any(line.startswith("LAUNCH_FAILED:") for line in emitted)
    assert not (pdir / "launcher_dpr.json").exists()
    assert not (pdir / "fingerprint.json").exists()
    pdir.rename(replacement)
    moved.rename(pdir)

    # Sub-case C: browser holding its own native lock after entry must succeed (identity-only).
    lock_name = "parent.lock" if os.name == "nt" else ".parentlock"
    native_lock = pdir / lock_name
    native_lock.write_bytes(b"")
    proc_holder: list = []

    def lock_holding_open(*_a, **_kw):
        class _Ctx:
            async def __aenter__(self):
                proc_holder.append(_hold_native_lock_subprocess(native_lock))
                return self

            async def __aexit__(self, *_):
                for p in proc_holder:
                    if p.stdin:
                        p.stdin.close()
                    p.wait(timeout=5)
                proc_holder.clear()
                return False

            async def cookies(self):
                nonlocal cookies_called
                cookies_called += 1
                return []

        return _Ctx()

    monkeypatch.setattr(fingerprint, "save_fingerprint", lambda *_a, **_kw: None)
    monkeypatch.setattr(cookie_tool, "_open", lock_holding_open)
    res = asyncio.run(cookie_tool._run("export", "post_entry_p", "linux", [], "camoufox"))
    assert res == {"cookies": []}
    assert cookies_called == 1


def test_runner_fingerprint_symlink_refusal_emits_launch_failed(monkeypatch, tmp_path):
    """R6 #4: symlink refusal inside load_or_create emits LAUNCH_FAILED and exits 1."""
    import sys

    from src.core import config
    from src.services.browser import cores, fingerprint, runner
    from src.services.browser.lease import profile_lease

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    pdir = data_dir / "sym_fp_p"
    pdir.mkdir(parents=True)
    moved = tmp_path / "sym_fp_moved_101"
    other = tmp_path / "sym_fp_other_102"
    other.mkdir()
    ver = cores.CAMOUFOX_VERSION
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"
    store.write_text(json.dumps({"sym_fp_p": {"engine": "camoufox", "core_version": ver}}))

    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cores, "resolve_camoufox_launch_target", lambda *_a, **_kw: (exe, False))
    monkeypatch.setattr(fingerprint, "ensure_camoucat_ready", lambda: None)

    def swap_to_symlink(*, os: str):
        pdir.rename(moved)
        _make_symlink(pdir, other)
        return {"os": os}

    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type("FakeFp", (), {"generate_fingerprint": staticmethod(swap_to_symlink)})(),
    )

    browser_calls = 0

    class ForbiddenCamoucat:
        def __init__(self, **_kwargs):
            nonlocal browser_calls
            browser_calls += 1

    monkeypatch.setattr(runner, "_async_camoucat", ForbiddenCamoucat)
    emitted: list[str] = []
    monkeypatch.setattr(runner, "_safe_print", emitted.append)

    with profile_lease(pdir):
        rc = asyncio.run(runner.run_browser("sym_fp_p", "", "linux", "", "", ver))
    assert rc == 1
    failures = [line for line in emitted if line.startswith("LAUNCH_FAILED:")]
    assert len(failures) == 1
    assert "symbolic link" in failures[0]
    assert not (other / "fingerprint.json").exists()
    assert browser_calls == 0


def test_runner_post_dpr_and_post_fp_swaps_protect_migration_writes(monkeypatch, tmp_path):
    """R7 #1: swaps during DPR or fingerprint migration writes block subsequent writes."""
    from chrome_engine import geo
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cores, runner
    from src.services.browser.lease import profile_lease
    from src.services.profile.manager import ProfileManager

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    pdir = data_dir / "post_dpr_p"
    pdir.mkdir(parents=True)
    moved = tmp_path / "post_dpr_moved_101"
    replacement = tmp_path / "post_dpr_repl_102"
    replacement.mkdir()
    ver = cores.CAMOUFOX_VERSION
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    pm = ProfileManager()
    pm.profiles["post_dpr_p"] = Profile(
        "post_dpr_p", os_type="linux", engine="camoufox", core_version=ver
    )
    pm.save_profiles(strict=True)

    monkeypatch.setattr(cores, "resolve_camoufox_launch_target", lambda *_a, **_kw: (exe, True))
    monkeypatch.setattr(runner, "load_or_create", lambda *_a, **_kw: {"navigator": {}})
    monkeypatch.setattr(runner, "_apply_cross_os_dpr_pref", lambda *_a, **_kw: "2.0")
    monkeypatch.setattr(runner, "HEADLESS", True)
    monkeypatch.setattr(runner, "exit_ip", lambda _p: "203.0.113.10")
    monkeypatch.setattr(runner, "pin_geoip_locale", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "ensure_google_search", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "_stable_locale_with_region", lambda *_a, **_kw: ("fr-FR", "FR"))

    class EnterOk:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    monkeypatch.setattr(runner, "_async_camoucat", EnterOk)

    # Sub-case A: swap 101 -> 102 immediately after replacing launcher_dpr.json.
    fp_sentinel = '{"sentinel":"fp_102"}'
    locale_sentinel = '{"sentinel":"locale_102"}'
    (replacement / "fingerprint.json").write_text(fp_sentinel, encoding="utf-8")
    (replacement / "geo_locale.json").write_text(locale_sentinel, encoding="utf-8")
    real_write_dpr = runner._write_pinned_dpr
    locale_calls = 0

    def spy_locale(*_a, **_kw):
        nonlocal locale_calls
        locale_calls += 1

    def swap_after_dpr(profile_dir, value):
        real_write_dpr(profile_dir, value)
        pdir.rename(moved)
        replacement.rename(pdir)

    monkeypatch.setattr(runner, "_write_pinned_dpr", swap_after_dpr)
    monkeypatch.setattr(geo, "remembered_locale", spy_locale)
    emitted: list[str] = []
    monkeypatch.setattr(runner, "_safe_print", emitted.append)
    with profile_lease(pdir):
        rc = asyncio.run(runner.run_browser("post_dpr_p", "", "linux", "", "", ver))
    assert rc == 1
    assert any(line.startswith("LAUNCH_FAILED:") for line in emitted)
    assert "BROWSER_STARTED" not in emitted
    assert (pdir / "fingerprint.json").read_text(encoding="utf-8") == fp_sentinel
    assert (pdir / "geo_locale.json").read_text(encoding="utf-8") == locale_sentinel
    assert locale_calls == 0
    pdir.rename(replacement)
    moved.rename(pdir)

    # Sub-case B: swap 101 -> 102 inside save_fingerprint (after fp write, before geo_locale).
    real_save_fp = runner.save_fingerprint
    (replacement / "geo_locale.json").write_text(locale_sentinel, encoding="utf-8")
    monkeypatch.setattr(runner, "_write_pinned_dpr", real_write_dpr)

    def swap_after_save_fp(profile_dir, os_type, fp, **kwargs):
        real_save_fp(profile_dir, os_type, fp, **kwargs)
        pdir.rename(moved)
        replacement.rename(pdir)

    monkeypatch.setattr(runner, "save_fingerprint", swap_after_save_fp)
    emitted.clear()
    with profile_lease(pdir):
        rc = asyncio.run(runner.run_browser("post_dpr_p", "", "linux", "", "", ver))
    assert rc == 1
    assert any(line.startswith("LAUNCH_FAILED:") for line in emitted)
    assert "BROWSER_STARTED" not in emitted
    assert (pdir / "geo_locale.json").read_text(encoding="utf-8") == locale_sentinel
    assert locale_calls == 0
    pdir.rename(replacement)
    moved.rename(pdir)


@pytest.mark.parametrize("use_dir_fd", [True, False])
def test_inplace_158_restore_into_same_dir_blocks_write_and_entry(
    monkeypatch, tmp_path, use_dir_fd
):
    """R7 #2: copying a 158 compatibility.ini into the same dir inode aborts without writes."""
    import sys

    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool, cores, fingerprint, runner
    from src.services.browser.lease import profile_lease
    from src.services.profile.manager import ProfileManager

    if use_dir_fd and not cores._SUPPORTS_CLEANUP_DIR_FD:
        pytest.skip("dir_fd not supported on this platform")
    if not use_dir_fd:
        monkeypatch.setattr(cores, "_SUPPORTS_CLEANUP_DIR_FD", False)

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    ver = cores.CAMOUFOX_VERSION
    legacy_ver = cores.CAMOUFOX_LEGACY_VERSION
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cores, "bound_executable", lambda _eng, _ver: exe)
    monkeypatch.setattr(fingerprint, "ensure_camoucat_ready", lambda: None)

    pm = ProfileManager()
    for name in ("inplace_c", "inplace_r", "inplace_late_c"):
        pm.profiles[name] = Profile(name, os_type="linux", engine="camoufox", core_version=ver)
    pm.save_profiles(strict=True)

    browser_calls = 0

    class ForbiddenCamoucat:
        def __init__(self, **_kwargs):
            nonlocal browser_calls
            browser_calls += 1

    def _make_restore_gen(target_dir):
        def gen(*, os: str):
            (target_dir / "compatibility.ini").write_text(
                f"[Compatibility]\nLastVersion={legacy_ver}_1/1\n"
            )
            return {"os": os}

        return gen

    # cookie_tool: 158 restored in-place during generate_fingerprint -> no write, no entry.
    pdir_c = data_dir / "inplace_c"
    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type("FakeFp", (), {"generate_fingerprint": staticmethod(_make_restore_gen(pdir_c))})(),
    )
    monkeypatch.setattr(cookie_tool, "_async_camoucat", ForbiddenCamoucat)
    with pytest.raises(cores.CoreError, match="version changed"):
        asyncio.run(cookie_tool._run("export", "inplace_c", "linux", [], "camoufox"))
    assert not (pdir_c / "fingerprint.json").exists()
    assert browser_calls == 0

    # runner: 158 restored in-place during generate_fingerprint -> rc 1, no write, no entry.
    pdir_r = data_dir / "inplace_r"
    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type("FakeFp", (), {"generate_fingerprint": staticmethod(_make_restore_gen(pdir_r))})(),
    )
    monkeypatch.setattr(runner, "_async_camoucat", ForbiddenCamoucat)
    emitted: list[str] = []
    monkeypatch.setattr(runner, "_safe_print", emitted.append)
    with profile_lease(pdir_r):
        rc = asyncio.run(runner.run_browser("inplace_r", "", "linux", "", "", ver))
    assert rc == 1
    assert any(line.startswith("LAUNCH_FAILED:") for line in emitted)
    assert not (pdir_r / "fingerprint.json").exists()
    assert browser_calls == 0

    # Restore AFTER load_or_create succeeds (before browser entry) -> still blocked.
    pdir_late = data_dir / "inplace_late_c"
    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type("FakeFp", (), {"generate_fingerprint": staticmethod(lambda *, os: {"os": os})})(),
    )
    real_prepare = cookie_tool.load_or_create

    def load_then_restore(*args, **kwargs):
        res = real_prepare(*args, **kwargs)
        (pdir_late / "compatibility.ini").write_text(
            f"[Compatibility]\nLastVersion={legacy_ver}_1/1\n"
        )
        return res

    monkeypatch.setattr(cookie_tool, "load_or_create", load_then_restore)
    with pytest.raises(cores.CoreError, match="version changed"):
        asyncio.run(cookie_tool._run("export", "inplace_late_c", "linux", [], "camoufox"))
    assert browser_calls == 0


@pytest.mark.parametrize("use_dir_fd", [True, False])
def test_fingerprint_write_guard_blocks_busy_lock_and_swap_during_encode(
    monkeypatch, tmp_path, use_dir_fd
):
    """R7 #3: native lock or dir swap injected during json.dumps never writes fingerprint.json."""
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool, cores, fingerprint, runner
    from src.services.browser.lease import profile_lease
    from src.services.profile.manager import ProfileManager
    from tests.test_core_manager import _hold_native_lock_subprocess

    if use_dir_fd and not cores._SUPPORTS_CLEANUP_DIR_FD:
        pytest.skip("dir_fd not supported on this platform")
    if not use_dir_fd:
        monkeypatch.setattr(cores, "_SUPPORTS_CLEANUP_DIR_FD", False)

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    ver = cores.CAMOUFOX_VERSION
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cores, "bound_executable", lambda _eng, _ver: exe)
    monkeypatch.setattr(fingerprint, "ensure_camoucat_ready", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type("FakeFp", (), {"generate_fingerprint": staticmethod(lambda *, os: {"os": os})})(),
    )

    names = ("enc_busy_c", "enc_busy_r", "enc_swap_c", "enc_swap_r")
    pm = ProfileManager()
    for name in names:
        p = data_dir / name
        p.mkdir()
        (p / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
        pm.profiles[name] = Profile(name, os_type="linux", engine="camoufox", core_version=ver)
    pm.save_profiles(strict=True)

    browser_calls = 0

    class ForbiddenCamoucat:
        def __init__(self, **_kwargs):
            nonlocal browser_calls
            browser_calls += 1

    monkeypatch.setattr(cookie_tool, "_async_camoucat", ForbiddenCamoucat)
    monkeypatch.setattr(runner, "_async_camoucat", ForbiddenCamoucat)
    real_json = fingerprint.json

    # (a) Inject busy native lock during json.dumps for both cookie_tool and runner.
    for name, is_runner in (("enc_busy_c", False), ("enc_busy_r", True)):
        pdir = data_dir / name
        native_lock = pdir / ("parent.lock" if os.name == "nt" else ".parentlock")
        held_procs: list = []

        def dumps_with_busy(obj, _lock=native_lock, _procs=held_procs, **kw):
            if isinstance(obj, dict) and "fingerprint" in obj:
                _lock.write_bytes(b"")
                _procs.append(_hold_native_lock_subprocess(_lock))
            return real_json.dumps(obj, **kw)

        monkeypatch.setattr(
            fingerprint, "json", SimpleNamespace(loads=real_json.loads, dumps=dumps_with_busy)
        )
        try:
            if is_runner:
                emitted: list[str] = []
                monkeypatch.setattr(runner, "_safe_print", emitted.append)
                with profile_lease(pdir):
                    rc = asyncio.run(runner.run_browser(name, "", "linux", "", "", ver))
                assert rc == 1
                assert any(line.startswith("LAUNCH_FAILED:") for line in emitted)
            else:
                with pytest.raises(cores.CoreError, match="native profile lock"):
                    asyncio.run(cookie_tool._run("export", name, "linux", [], "camoufox"))
            assert not (pdir / "fingerprint.json").exists()
            assert browser_calls == 0
        finally:
            for proc in held_procs:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=5)

    # (b) Inject 101 -> 102 directory swap during json.dumps for both cookie_tool and runner.
    for name, is_runner in (("enc_swap_c", False), ("enc_swap_r", True)):
        pdir = data_dir / name
        moved = tmp_path / f"{name}_moved_101"
        repl = tmp_path / f"{name}_repl_102"
        repl.mkdir()
        sentinel = '{"sentinel":"keep_102"}'
        (repl / "fingerprint.json").write_text(sentinel, encoding="utf-8")

        def dumps_with_swap(obj, _pdir=pdir, _moved=moved, _repl=repl, **kw):
            if isinstance(obj, dict) and "fingerprint" in obj and not _moved.exists():
                _pdir.rename(_moved)
                _repl.rename(_pdir)
            return real_json.dumps(obj, **kw)

        monkeypatch.setattr(
            fingerprint, "json", SimpleNamespace(loads=real_json.loads, dumps=dumps_with_swap)
        )
        if is_runner:
            emitted = []
            monkeypatch.setattr(runner, "_safe_print", emitted.append)
            with profile_lease(pdir):
                rc = asyncio.run(runner.run_browser(name, "", "linux", "", "", ver))
            assert rc == 1
            assert any(line.startswith("LAUNCH_FAILED:") for line in emitted)
        else:
            with pytest.raises(RuntimeError, match="identity changed"):
                asyncio.run(cookie_tool._run("export", name, "linux", [], "camoufox"))
        assert (pdir / "fingerprint.json").read_text(encoding="utf-8") == sentinel
        assert not (moved / "fingerprint.json").exists()
        assert browser_calls == 0

    # (c) Fallback path: swap 101 -> 102 right before os.replace never overwrites or unlinks 102.
    if not use_dir_fd:
        pdir = data_dir / "enc_mid_replace"
        pdir.mkdir()
        (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
        moved = tmp_path / "enc_mid_moved_101"
        repl = tmp_path / "enc_mid_repl_102"
        repl.mkdir()
        sentinel = '{"sentinel":"mid_102"}'
        (repl / "fingerprint.json").write_text(sentinel, encoding="utf-8")
        monkeypatch.setattr(fingerprint, "json", real_json)
        real_write_all = fingerprint._write_all
        real_close = os.close
        real_unlink = Path.unlink
        unlinked_paths: list[str] = []
        written_fd: list[int] = []

        def record_fd_and_write(fd, payload):
            written_fd.append(fd)
            return real_write_all(fd, payload)

        def close_then_swap(fd):
            real_close(fd)
            if written_fd and fd == written_fd[0]:
                written_fd.clear()
                pdir.rename(moved)
                repl.rename(pdir)

        def spy_unlink(self, *args, **kwargs):
            unlinked_paths.append(str(self))
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(fingerprint, "_write_all", record_fd_and_write)
        monkeypatch.setattr(os, "close", close_then_swap)
        monkeypatch.setattr(Path, "unlink", spy_unlink)
        with profile_lease(pdir), pytest.raises(RuntimeError, match="identity changed"):
            fingerprint.load_or_create(str(pdir), "linux", persist=True)
        assert not written_fd
        assert moved.exists()
        assert (pdir / "fingerprint.json").read_text(encoding="utf-8") == sentinel
        assert not any(str(pdir) in p for p in unlinked_paths)


def test_runner_non_object_fingerprint_emits_launch_failed(monkeypatch, tmp_path):
    """R7 #4: non-object fingerprint JSON emits LAUNCH_FAILED and preserves the file."""
    from src.core import config
    from src.services.browser import cores, runner
    from src.services.browser.lease import profile_lease

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    pdir = data_dir / "list_fp_p"
    pdir.mkdir(parents=True)
    ver = cores.CAMOUFOX_VERSION
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
    fp_path = pdir / "fingerprint.json"
    fp_path.write_text("[]", encoding="utf-8")
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"
    store.write_text(json.dumps({"list_fp_p": {"engine": "camoufox", "core_version": ver}}))

    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cores, "resolve_camoufox_launch_target", lambda *_a, **_kw: (exe, False))

    browser_calls = 0

    class ForbiddenCamoucat:
        def __init__(self, **_kwargs):
            nonlocal browser_calls
            browser_calls += 1

    monkeypatch.setattr(runner, "_async_camoucat", ForbiddenCamoucat)
    emitted: list[str] = []
    monkeypatch.setattr(runner, "_safe_print", emitted.append)

    with profile_lease(pdir):
        rc = asyncio.run(runner.run_browser("list_fp_p", "", "linux", "", "", ver))
    assert rc == 1
    failures = [line for line in emitted if line.startswith("LAUNCH_FAILED:")]
    assert len(failures) == 1
    assert "expected object" in failures[0]
    assert fp_path.read_text(encoding="utf-8") == "[]"
    assert browser_calls == 0


def test_runner_async_main_profile_lease_contention_emits_launch_failed(
    monkeypatch, tmp_path, capsys
):
    """R7 #5: profile lease contention emits a distinct LAUNCH_FAILED line and exits 1."""
    import contextlib
    import errno
    import sys

    from src.core import config
    from src.services.browser import cores, runner

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    store = tmp_path / "profiles.json"
    store.write_text("{}")

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "_setup_signals", lambda *_: None)
    monkeypatch.setattr(runner, "watch_launcher", lambda *_: True)
    monkeypatch.setattr(sys, "argv", ["runner", "busy_cli", "None", "linux"])

    @contextlib.contextmanager
    def busy_profile_lease(*_a, **_kw):
        raise BlockingIOError(errno.EAGAIN, "Lease is held by another process")
        yield  # pragma: no cover

    monkeypatch.setattr(runner, "profile_lease", busy_profile_lease)
    monkeypatch.setattr(
        cores, "launch_binding", lambda *_a, **_kw: pytest.fail("must not bind when busy")
    )
    monkeypatch.setattr(
        runner, "run_browser", lambda *_a, **_kw: pytest.fail("must not start browser")
    )

    rc = asyncio.run(runner._async_main())
    assert rc == 1
    failures = [
        line for line in capsys.readouterr().out.splitlines() if line.startswith("LAUNCH_FAILED:")
    ]
    assert len(failures) == 1
    assert runner.LAUNCH_STORE_BUSY_CODE not in failures[0]
    assert "Profile is already running or busy" in failures[0]


@pytest.mark.parametrize("use_dir_fd", [True, False])
def test_late_inplace_restore_after_temp_close_preserves_fingerprint(
    monkeypatch, tmp_path, use_dir_fd
):
    """R8 #1: restoring 158 INI and/or fingerprint.json after temp close never overwrites it."""
    import sys
    from pathlib import Path

    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool, cores, fingerprint, runner
    from src.services.browser.lease import profile_lease
    from src.services.profile.manager import ProfileManager

    if use_dir_fd and not fingerprint._supports_leased_dir_fd_write():
        pytest.skip("dir_fd rename not supported on this platform")
    if not use_dir_fd:
        monkeypatch.setattr(cores, "_SUPPORTS_CLEANUP_DIR_FD", False)

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    ver = cores.CAMOUFOX_VERSION
    legacy_ver = cores.CAMOUFOX_LEGACY_VERSION
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cores, "bound_executable", lambda _eng, _ver: exe)
    monkeypatch.setattr(fingerprint, "ensure_camoucat_ready", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type("FakeFp", (), {"generate_fingerprint": staticmethod(lambda *, os: {"os": os})})(),
    )

    cases = (
        ("late_158_c", False, True),
        ("late_158_r", True, True),
        ("late_fp_c", False, False),
        ("late_fp_r", True, False),
    )
    pm = ProfileManager()
    for name, _, _ in cases:
        pm.profiles[name] = Profile(name, os_type="linux", engine="camoufox", core_version=ver)
    pm.save_profiles(strict=True)

    browser_calls = 0

    class ForbiddenCamoucat:
        def __init__(self, **_kwargs):
            nonlocal browser_calls
            browser_calls += 1

    monkeypatch.setattr(cookie_tool, "_async_camoucat", ForbiddenCamoucat)
    monkeypatch.setattr(runner, "_async_camoucat", ForbiddenCamoucat)

    real_write_all = fingerprint._write_all
    real_close = os.close

    for name, is_runner, write_legacy_ini in cases:
        pdir = data_dir / name
        restored_fp = f'{{"restored":"{name}"}}'
        written_fd: list[int] = []

        def record_write(fd, payload, _w=written_fd):
            _w.append(fd)
            return real_write_all(fd, payload)

        def close_and_restore(fd, _w=written_fd, _p=pdir, _fp=restored_fp, _ini=write_legacy_ini):
            real_close(fd)
            if _w and fd == _w[0]:
                _w.clear()
                if _ini:
                    (_p / "compatibility.ini").write_text(
                        f"[Compatibility]\nLastVersion={legacy_ver}_1/1\n"
                    )
                (_p / "fingerprint.json").write_text(_fp, encoding="utf-8")

        monkeypatch.setattr(fingerprint, "_write_all", record_write)
        monkeypatch.setattr(os, "close", close_and_restore)
        if is_runner:
            emitted: list[str] = []
            monkeypatch.setattr(runner, "_safe_print", emitted.append)
            with profile_lease(pdir):
                rc = asyncio.run(runner.run_browser(name, "", "linux", "", "", ver))
            assert rc == 1
            assert any(line.startswith("LAUNCH_FAILED:") for line in emitted)
        else:
            expected_exc = cores.CoreError if write_legacy_ini else RuntimeError
            with pytest.raises(expected_exc):
                asyncio.run(cookie_tool._run("export", name, "linux", [], "camoufox"))
        assert not written_fd
        assert (pdir / "fingerprint.json").read_text(encoding="utf-8") == restored_fp
        assert not list(Path(pdir).glob(".fingerprint.json.tmp.*"))
        assert browser_calls == 0


def test_migration_save_fingerprint_swap_during_encode_and_pre_cookie_recheck(
    monkeypatch, tmp_path
):
    """R8 #2: post-entry migration save_fingerprint guards swaps without blocking valid entry."""
    import sys

    from chrome_engine import geo
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import control, cookie_tool, cores, fingerprint, runner
    from src.services.browser.lease import profile_lease
    from src.services.profile.manager import ProfileManager
    from tests.test_core_manager import _hold_native_lock_subprocess

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    ver = cores.CAMOUFOX_VERSION
    legacy_ver = cores.CAMOUFOX_LEGACY_VERSION
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(
        cores,
        "verify_pending_camoufox_migration",
        lambda _name, pdir, *_a, **_kw: cores._compute_profile_tree_digest(pdir),
    )
    monkeypatch.setattr(cores, "bound_executable", lambda _eng, _ver: exe)
    monkeypatch.setattr(fingerprint, "ensure_camoucat_ready", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type("FakeFp", (), {"generate_fingerprint": staticmethod(lambda *, os: {"os": os})})(),
    )
    monkeypatch.setattr(runner, "HEADLESS", True)
    monkeypatch.setattr(runner, "exit_ip", lambda _p: "203.0.113.10")
    monkeypatch.setattr(runner, "_stable_locale_with_region", lambda *_a, **_kw: ("en-US", None))
    monkeypatch.setattr(runner, "ensure_google_search", lambda _e: None)
    monkeypatch.setattr(runner, "publish_ready_lease_owner", lambda _p: None)
    monkeypatch.setattr(geo, "remembered_locale", lambda *_a, **_kw: None)

    names = ("mig_enc_c", "mig_enc_r", "mig_pre_cookie_c", "mig_ok_c")
    pm = ProfileManager()
    for name in names:
        p = data_dir / name
        p.mkdir()
        (p / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={legacy_ver}_1/1\n")
        pm.profiles[name] = Profile(name, os_type="linux", engine="camoufox", core_version=ver)
    pm.save_profiles(strict=True)

    cookie_calls = 0

    class FakeContext:
        pages = []

        async def cookies(self):
            nonlocal cookie_calls
            cookie_calls += 1
            return [{"name": "ok"}]

        def on(self, *_a):
            return None

    class FakeAsyncCamoucat:
        def __init__(self, **_kw):
            self._ctx = FakeContext()

        async def __aenter__(self):
            return self._ctx

        async def __aexit__(self, *_a):
            return False

    monkeypatch.setattr(cookie_tool, "_async_camoucat", FakeAsyncCamoucat)
    monkeypatch.setattr(runner, "_async_camoucat", FakeAsyncCamoucat)

    async def fake_serve(_ctx):
        return None, 1234, "tok"

    monkeypatch.setattr(control, "serve", fake_serve)
    real_json = fingerprint.json

    # (a) Swap 101 -> 102 during json.dumps inside save_fingerprint.
    for name, is_runner in (("mig_enc_c", False), ("mig_enc_r", True)):
        pdir = data_dir / name
        moved = tmp_path / f"{name}_moved_101"
        repl = tmp_path / f"{name}_repl_102"
        repl.mkdir()
        sentinel = '{"sentinel":"mig_102"}'
        (repl / "fingerprint.json").write_text(sentinel, encoding="utf-8")

        def dumps_with_swap(obj, _pdir=pdir, _moved=moved, _repl=repl, **kw):
            if isinstance(obj, dict) and "fingerprint" in obj and not _moved.exists():
                _pdir.rename(_moved)
                _repl.rename(_pdir)
            return real_json.dumps(obj, **kw)

        monkeypatch.setattr(
            fingerprint, "json", SimpleNamespace(loads=real_json.loads, dumps=dumps_with_swap)
        )
        if is_runner:
            emitted: list[str] = []
            monkeypatch.setattr(runner, "_safe_print", emitted.append)
            with profile_lease(pdir):
                rc = asyncio.run(runner.run_browser(name, "", "linux", "", "en-US", ver))
            assert rc == 1
            assert any(line.startswith("LAUNCH_FAILED:") for line in emitted)
            assert "BROWSER_STARTED" not in emitted
        else:
            with pytest.raises(RuntimeError, match="identity changed"):
                asyncio.run(cookie_tool._run("export", name, "linux", [], "camoufox"))
            assert cookie_calls == 0
        assert (pdir / "fingerprint.json").read_text(encoding="utf-8") == sentinel
        assert not (moved / "fingerprint.json").exists()

    # (b) Swap 101 -> 102 right after save_fingerprint and before context.cookies().
    monkeypatch.setattr(fingerprint, "json", real_json)
    pdir_pre = data_dir / "mig_pre_cookie_c"
    moved_pre = tmp_path / "mig_pre_moved_101"
    repl_pre = tmp_path / "mig_pre_repl_102"
    repl_pre.mkdir()
    real_save_fp = cookie_tool.save_fingerprint

    def save_then_swap(profile_dir, os_type, fp, **kwargs):
        real_save_fp(profile_dir, os_type, fp, **kwargs)
        pdir_pre.rename(moved_pre)
        repl_pre.rename(pdir_pre)

    monkeypatch.setattr(cookie_tool, "save_fingerprint", save_then_swap)
    with pytest.raises(cores.CoreError, match="identity changed"):
        asyncio.run(cookie_tool._run("export", "mig_pre_cookie_c", "linux", [], "camoufox"))
    assert cookie_calls == 0

    # (c) Positive control: entered browser holds native lock and upgrades INI to 159.
    monkeypatch.setattr(cookie_tool, "save_fingerprint", real_save_fp)
    pdir_ok = data_dir / "mig_ok_c"
    held_procs: list = []

    class UpgradingCamoucat(FakeAsyncCamoucat):
        async def __aenter__(self):
            (pdir_ok / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
            lock = pdir_ok / ("parent.lock" if os.name == "nt" else ".parentlock")
            lock.write_bytes(b"")
            held_procs.append(_hold_native_lock_subprocess(lock))
            return self._ctx

    monkeypatch.setattr(cookie_tool, "_async_camoucat", UpgradingCamoucat)
    try:
        res = asyncio.run(cookie_tool._run("export", "mig_ok_c", "linux", [], "camoufox"))
    finally:
        for proc in held_procs:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=5)
    assert res == {"cookies": [{"name": "ok"}]}
    assert (pdir_ok / "fingerprint.json").exists()
    assert cookie_calls == 1


def test_pending_migration_revalidates_tree_digest_before_entry(monkeypatch, tmp_path):
    """R8 #3: mutating 158 data after backup approval blocks browser entry outside store_lease."""
    import sys
    import zipfile

    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool, cores, fingerprint, lease, runner
    from src.services.browser.lease import _lease_key, profile_lease
    from src.services.profile.manager import ProfileManager

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    bkp_root = tmp_path / "backups"
    ver = cores.CAMOUFOX_VERSION
    legacy_ver = cores.CAMOUFOX_LEGACY_VERSION
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cores, "backup_home", lambda: bkp_root)
    monkeypatch.setattr(cores, "bound_executable", lambda _eng, _ver: exe)
    monkeypatch.setattr(fingerprint, "ensure_camoucat_ready", lambda: None)
    monkeypatch.setattr(runner, "HEADLESS", True)
    monkeypatch.setattr(runner, "exit_ip", lambda _p: "203.0.113.10")
    monkeypatch.setattr(runner, "ensure_google_search", lambda _e: None)

    def _make_snapshot(name: str, inst_id: str, pdir):
        tree_sha = cores._compute_profile_tree_digest(pdir)
        snap = bkp_root / f"core-{name}"
        snap.mkdir(parents=True)
        archive = snap / "backup.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("compatibility.ini", f"[Compatibility]\nLastVersion={legacy_ver}_1/1\n")
        meta = {
            "engine": "camoufox",
            "profile_name": name,
            "store_path": _lease_key(store),
            "source_dir": _lease_key(pdir),
            "profile_instance_id": inst_id,
            "previous_core": legacy_ver,
            "target_core": ver,
            "data_sha256": tree_sha,
            "archive_name": "backup.zip",
            "archive_sha256": cores._file_sha256(archive),
        }
        (snap / "recovery.json").write_text(json.dumps(meta), encoding="utf-8")

    names = ("dig_fp_c", "dig_fp_r", "dig_search_r", "dig_ok_c")
    pm = ProfileManager()
    for name in names:
        p = data_dir / name
        p.mkdir()
        (p / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={legacy_ver}_1/1\n")
        pm.profiles[name] = Profile(name, os_type="linux", engine="camoufox", core_version=ver)
        pm._profile_instance_id[name] = f"inst-{name}"
    pm.save_profiles(strict=True)
    saved_store = json.loads(store.read_text(encoding="utf-8"))
    for name in names:
        _make_snapshot(name, saved_store[name]["_instance_id"], data_dir / name)

    store_lock_depth = 0
    digest_depths: list[int] = []
    real_store_lease = lease.store_lease
    real_digest = cores._compute_profile_tree_digest

    import contextlib

    @contextlib.contextmanager
    def spy_store_lease(*args, **kwargs):
        nonlocal store_lock_depth
        store_lock_depth += 1
        try:
            with real_store_lease(*args, **kwargs):
                yield
        finally:
            store_lock_depth -= 1

    def spy_digest(source):
        digest_depths.append(store_lock_depth)
        return real_digest(source)

    monkeypatch.setattr(lease, "store_lease", spy_store_lease)
    monkeypatch.setattr(cores, "_compute_profile_tree_digest", spy_digest)

    browser_calls = 0

    class RecordingCamoucat:
        def __init__(self, **_kw):
            nonlocal browser_calls
            browser_calls += 1

        async def __aenter__(self):
            return SimpleNamespace(cookies=self._cookies)

        async def _cookies(self):
            return []

        async def __aexit__(self, *_a):
            return False

    monkeypatch.setattr(cookie_tool, "_async_camoucat", RecordingCamoucat)
    monkeypatch.setattr(runner, "_async_camoucat", RecordingCamoucat)

    def _mutate_gen(target_dir):
        def gen(*, os: str):
            (target_dir / "places.sqlite").write_bytes(b"sqlite")
            return {"os": os}

        return gen

    # Inject places.sqlite during generate_fingerprint for cookie_tool and runner.
    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type(
            "FakeFp",
            (),
            {"generate_fingerprint": staticmethod(_mutate_gen(data_dir / "dig_fp_c"))},
        )(),
    )
    with pytest.raises(cores.CoreError, match="backup verification"):
        asyncio.run(cookie_tool._run("export", "dig_fp_c", "linux", [], "camoufox"))
    assert browser_calls == 0

    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type(
            "FakeFp",
            (),
            {"generate_fingerprint": staticmethod(_mutate_gen(data_dir / "dig_fp_r"))},
        )(),
    )
    emitted: list[str] = []
    monkeypatch.setattr(runner, "_safe_print", emitted.append)
    with profile_lease(data_dir / "dig_fp_r"):
        rc = asyncio.run(runner.run_browser("dig_fp_r", "", "linux", "", "en-US", ver))
    assert rc == 1
    assert any("backup verification" in line for line in emitted)
    assert browser_calls == 0

    # Inject places.sqlite during runner.ensure_google_search.
    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type("FakeFp", (), {"generate_fingerprint": staticmethod(lambda *, os: {"os": os})})(),
    )
    monkeypatch.setattr(
        runner,
        "ensure_google_search",
        lambda _e: (data_dir / "dig_search_r" / "places.sqlite").write_bytes(b"sqlite"),
    )
    emitted.clear()
    with profile_lease(data_dir / "dig_search_r"):
        rc = asyncio.run(runner.run_browser("dig_search_r", "", "linux", "", "en-US", ver))
    assert rc == 1
    assert any("backup verification" in line for line in emitted)
    assert browser_calls == 0

    # Positive control: unmodified 158 snapshot enters cleanly, hashing outside store_lease.
    res = asyncio.run(cookie_tool._run("export", "dig_ok_c", "linux", [], "camoufox"))
    assert res == {"cookies": []}
    assert browser_calls == 1
    assert digest_depths and all(d == 0 for d in digest_depths)


def test_leased_fingerprint_write_uses_native_dir_fd_open_and_rename_on_posix(
    monkeypatch, tmp_path
):
    """R8 #4: POSIX uses dir_fd-relative os.open and os.rename unforced, isolating swaps."""
    if os.name == "nt":
        pytest.skip("dir_fd open/rename check is POSIX-only")

    from src.services.browser import cores, fingerprint
    from src.services.browser.lease import profile_lease

    assert fingerprint._supports_leased_dir_fd_write() is True
    pdir = tmp_path / "dirfd_p"
    moved = tmp_path / "dirfd_moved_101"
    repl = tmp_path / "dirfd_repl_102"
    pdir.mkdir()
    repl.mkdir()
    ver = cores.CAMOUFOX_VERSION
    (pdir / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")

    open_dir_fds: list[int | None] = []
    rename_dir_fds: list[tuple[int | None, int | None]] = []
    real_open = os.open
    real_rename = os.rename

    def spy_open(path, flags, mode=0o777, *, dir_fd=None):
        if isinstance(path, str) and path.startswith(".fingerprint.json.tmp."):
            open_dir_fds.append(dir_fd)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    def spy_rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if dst == fingerprint.FINGERPRINT_FILE:
            rename_dir_fds.append((src_dir_fd, dst_dir_fd))
        return real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "rename", spy_rename)

    # Normal leased write uses real dir_fd for both os.open and os.rename.
    with profile_lease(pdir):
        fingerprint.save_fingerprint(str(pdir), "linux", {"ok": True})
    assert open_dir_fds and all(fd is not None for fd in open_dir_fds)
    assert rename_dir_fds and all(s is not None and d is not None for s, d in rename_dir_fds)

    # Swap 101 -> 102 right as temp os.open runs: replacement 102 gets zero files.
    open_dir_fds.clear()
    rename_dir_fds.clear()

    def swap_on_open(path, flags, mode=0o777, *, dir_fd=None):
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if (
            isinstance(path, str)
            and path.startswith(".fingerprint.json.tmp.")
            and not moved.exists()
        ):
            open_dir_fds.append(dir_fd)
            pdir.rename(moved)
            repl.rename(pdir)
        return fd

    monkeypatch.setattr(os, "open", swap_on_open)
    with profile_lease(pdir), pytest.raises(RuntimeError, match="identity changed"):
        fingerprint.save_fingerprint(str(pdir), "linux", {"ok": False})
    assert open_dir_fds and all(fd is not None for fd in open_dir_fds)
    assert rename_dir_fds == []
    assert list(pdir.iterdir()) == []
    assert not list(moved.glob(".fingerprint.json.tmp.*"))


@pytest.mark.parametrize("pending", [False, True])
def test_runner_rechecks_identity_after_dpr_and_before_readiness_without_deferred_writes(
    monkeypatch, tmp_path, pending
):
    """R8 #5: explicit locale + saved fp still recheck identity after DPR and before readiness."""
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import control, cores, runner
    from src.services.browser.lease import profile_lease
    from src.services.profile.manager import ProfileManager

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    ver = cores.CAMOUFOX_VERSION
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cores, "resolve_camoufox_launch_target", lambda *_a, **_kw: (exe, pending))
    monkeypatch.setattr(runner, "HEADLESS", True)
    monkeypatch.setattr(runner, "exit_ip", lambda _p: "203.0.113.10")
    monkeypatch.setattr(runner, "ensure_google_search", lambda _e: None)
    monkeypatch.setattr(runner, "_apply_cross_os_dpr_pref", lambda *_a, **_kw: "2.0")

    pm = ProfileManager()
    for name in ("ready_dpr", "ready_ctrl"):
        p = data_dir / name
        p.mkdir()
        (p / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
        (p / "fingerprint.json").write_text(
            json.dumps({"os": "linux", "fingerprint": {"id": 1}}), encoding="utf-8"
        )
        pm.profiles[name] = Profile(name, os_type="linux", engine="camoufox", core_version=ver)
    pm.save_profiles(strict=True)

    class OkCamoucat:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            page = SimpleNamespace(on=lambda *_a: None, is_closed=lambda: False, url="about:blank")
            return SimpleNamespace(pages=[page], on=lambda *_a: None)

        async def __aexit__(self, *_a):
            return False

    monkeypatch.setattr(runner, "_async_camoucat", OkCamoucat)
    published: list[str] = []
    monkeypatch.setattr(runner, "publish_ready_lease_owner", published.append)

    # (a) Swap immediately after _write_pinned_dpr.
    pdir_a = data_dir / "ready_dpr"
    moved_a = tmp_path / "ready_dpr_moved"
    repl_a = tmp_path / "ready_dpr_repl"
    repl_a.mkdir()
    real_write_dpr = runner._write_pinned_dpr
    dpr_swaps = 0

    def dpr_then_swap(profile_dir, value):
        nonlocal dpr_swaps
        real_write_dpr(profile_dir, value)
        dpr_swaps += 1
        pdir_a.rename(moved_a)
        repl_a.rename(pdir_a)

    monkeypatch.setattr(runner, "_write_pinned_dpr", dpr_then_swap)
    emitted: list[str] = []
    monkeypatch.setattr(runner, "_safe_print", emitted.append)
    with profile_lease(pdir_a):
        rc = asyncio.run(runner.run_browser("ready_dpr", "", "linux", "", "en-US", ver))
    assert rc == 1
    assert dpr_swaps == 1
    assert any(line.startswith("LAUNCH_FAILED:") and "identity" in line.lower() for line in emitted)
    assert "BROWSER_STARTED" not in emitted
    assert published == []

    # (b) Swap inside control.serve right before readiness publication.
    monkeypatch.setattr(runner, "_write_pinned_dpr", real_write_dpr)
    pdir_b = data_dir / "ready_ctrl"
    moved_b = tmp_path / "ready_ctrl_moved"
    repl_b = tmp_path / "ready_ctrl_repl"
    repl_b.mkdir()
    serve_calls = 0

    async def serve_then_swap(_ctx):
        nonlocal serve_calls
        serve_calls += 1
        pdir_b.rename(moved_b)
        repl_b.rename(pdir_b)
        return None, 4321, "tok"

    monkeypatch.setattr(control, "serve", serve_then_swap)
    emitted.clear()
    with profile_lease(pdir_b):
        rc = asyncio.run(runner.run_browser("ready_ctrl", "", "linux", "", "en-US", ver))
    assert rc == 1
    assert serve_calls == 1
    assert any(line.startswith("LAUNCH_FAILED:") and "identity" in line.lower() for line in emitted)
    assert "BROWSER_STARTED" not in emitted
    assert published == []


def test_runner_async_main_lease_permission_error_not_reported_as_contention(
    monkeypatch, tmp_path, capsys
):
    """R8 #6: EACCES opening the lease file emits an OS error, not busy contention."""
    import errno
    import sys

    from src.core import config
    from src.services.browser import cores, lease, runner

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    store = tmp_path / "profiles.json"
    store.write_text("{}")

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "_setup_signals", lambda *_: None)
    monkeypatch.setattr(runner, "watch_launcher", lambda *_: True)
    monkeypatch.setattr(sys, "argv", ["runner", "perm_cli", "None", "linux"])

    def deny_open(*_a, **_kw):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(lease.os, "open", deny_open)
    monkeypatch.setattr(
        cores, "launch_binding", lambda *_a, **_kw: pytest.fail("must not bind on EACCES")
    )
    monkeypatch.setattr(
        runner, "run_browser", lambda *_a, **_kw: pytest.fail("must not start browser on EACCES")
    )

    rc = asyncio.run(runner._async_main())
    assert rc == 1
    failures = [
        line for line in capsys.readouterr().out.splitlines() if line.startswith("LAUNCH_FAILED:")
    ]
    assert len(failures) == 1
    assert "Permission denied" in failures[0]
    assert "already running or busy" not in failures[0]


@pytest.mark.parametrize("use_dir_fd", [True, False])
def test_restored_fingerprint_preserved_during_migration_and_regeneration(
    monkeypatch, tmp_path, use_dir_fd
):
    """R9 #1: late in-place restore after temp close survives migration save & regeneration."""
    import sys

    from chrome_engine import geo
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import control, cookie_tool, cores, fingerprint, runner
    from src.services.browser.lease import profile_lease
    from src.services.profile.manager import ProfileManager

    if use_dir_fd and not fingerprint._SUPPORTS_LEASED_DIR_FD_WRITE:
        pytest.skip("dir_fd fingerprint write not supported on this platform")
    if not use_dir_fd:
        monkeypatch.setattr(fingerprint, "_supports_leased_dir_fd_write", lambda: False)

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    ver = cores.CAMOUFOX_VERSION
    legacy_ver = cores.CAMOUFOX_LEGACY_VERSION
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(
        cores,
        "verify_pending_camoufox_migration",
        lambda _name, pdir, *_a, **_kw: cores._compute_profile_tree_digest(pdir),
    )
    monkeypatch.setattr(cores, "bound_executable", lambda _eng, _ver: exe)
    monkeypatch.setattr(fingerprint, "ensure_camoucat_ready", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type(
            "FakeFp",
            (),
            {"generate_fingerprint": staticmethod(lambda *, os: {"gen_os": os, "id": 99})},
        )(),
    )
    monkeypatch.setattr(runner, "HEADLESS", True)
    monkeypatch.setattr(runner, "exit_ip", lambda _p: "203.0.113.10")
    monkeypatch.setattr(runner, "_stable_locale_with_region", lambda *_a, **_kw: ("en-US", None))
    monkeypatch.setattr(runner, "ensure_google_search", lambda _e: None)
    monkeypatch.setattr(runner, "publish_ready_lease_owner", lambda _p: None)
    monkeypatch.setattr(geo, "remembered_locale", lambda *_a, **_kw: None)

    restored_bytes = json.dumps({"os": "linux", "fingerprint": {"restored": True, "id": 7}}).encode(
        "utf-8"
    )
    win_bytes = json.dumps({"os": "windows", "fingerprint": {"old_win": True, "id": 1}}).encode(
        "utf-8"
    )

    pm = ProfileManager()
    mig_names = ("r9_mig_exp", "r9_mig_imp", "r9_mig_run")
    regen_names = ("r9_reg_c", "r9_reg_r", "r9_reg_ok")
    for name in mig_names:
        p = data_dir / name
        p.mkdir()
        (p / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={legacy_ver}_1/1\n")
        pm.profiles[name] = Profile(name, os_type="linux", engine="camoufox", core_version=ver)
    for name in regen_names:
        p = data_dir / name
        p.mkdir()
        (p / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
        (p / "fingerprint.json").write_bytes(win_bytes)
        pm.profiles[name] = Profile(name, os_type="linux", engine="camoufox", core_version=ver)
    pm.save_profiles(strict=True)

    cookie_ops = 0
    browser_enters = 0

    class FakeContext:
        def __init__(self):
            self.pages = [
                SimpleNamespace(on=lambda *_a: None, is_closed=lambda: False, url="about:blank")
            ]

        async def cookies(self):
            nonlocal cookie_ops
            cookie_ops += 1
            return [{"name": "ok"}]

        async def add_cookies(self, _items):
            nonlocal cookie_ops
            cookie_ops += 1

        def on(self, *_a):
            return None

    class FakeAsyncCamoucat:
        def __init__(self, **_kw):
            self._ctx = FakeContext()

        async def __aenter__(self):
            nonlocal browser_enters
            browser_enters += 1
            return self._ctx

        async def __aexit__(self, *_a):
            return False

    monkeypatch.setattr(cookie_tool, "_async_camoucat", FakeAsyncCamoucat)
    monkeypatch.setattr(runner, "_async_camoucat", FakeAsyncCamoucat)

    async def fake_serve(_ctx):
        return None, 1234, "tok"

    monkeypatch.setattr(control, "serve", fake_serve)

    real_open = fingerprint.os.open
    real_close = fingerprint.os.close
    tmp_fds: set[int] = set()
    active_hook = [None]
    hook_hits = 0

    def spy_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        base = os.path.basename(os.fsdecode(path))
        if base.startswith(f".{fingerprint.FINGERPRINT_FILE}.tmp.") and (flags & os.O_CREAT):
            tmp_fds.add(fd)
        return fd

    def spy_close(fd):
        nonlocal hook_hits
        real_close(fd)
        if fd in tmp_fds:
            tmp_fds.discard(fd)
            cb = active_hook[0]
            if cb is not None:
                active_hook[0] = None
                hook_hits += 1
                cb()

    monkeypatch.setattr(fingerprint.os, "open", spy_open)
    monkeypatch.setattr(fingerprint.os, "close", spy_close)

    def _restore_to(pdir):
        def _cb():
            (pdir / "fingerprint.json").write_bytes(restored_bytes)

        return _cb

    def _assert_no_tmp(pdir):
        assert not [
            p.name
            for p in pdir.iterdir()
            if p.name.startswith(f".{fingerprint.FINGERPRINT_FILE}.tmp.")
        ]

    # Subcase A: deferred migration save (export, import, runner).
    for name, mode in (
        ("r9_mig_exp", "export"),
        ("r9_mig_imp", "import"),
        ("r9_mig_run", "runner"),
    ):
        pdir = data_dir / name
        active_hook[0] = _restore_to(pdir)
        prev_hits = hook_hits
        if mode == "runner":
            emitted: list[str] = []
            monkeypatch.setattr(runner, "_safe_print", emitted.append)
            with profile_lease(pdir):
                rc = asyncio.run(runner.run_browser(name, "", "linux", "", "en-US", ver))
            assert rc == 1
            assert any(line.startswith("LAUNCH_FAILED:") for line in emitted)
            assert "BROWSER_STARTED" not in emitted
        else:
            prev_ops = cookie_ops
            payload = [{"name": "c", "value": "v", "url": "https://example.com"}]
            with pytest.raises(RuntimeError, match="appeared unexpectedly"):
                asyncio.run(cookie_tool._run(mode, name, "linux", payload, "camoufox"))
            assert cookie_ops == prev_ops
        assert hook_hits == prev_hits + 1
        assert (pdir / "fingerprint.json").read_bytes() == restored_bytes
        _assert_no_tmp(pdir)

    # Subcase B: ordinary Linux regeneration of an existing Windows fingerprint.
    for name, is_runner in (("r9_reg_c", False), ("r9_reg_r", True)):
        pdir = data_dir / name
        prev_enters = browser_enters
        prev_hits = hook_hits
        active_hook[0] = _restore_to(pdir)
        if is_runner:
            emitted = []
            monkeypatch.setattr(runner, "_safe_print", emitted.append)
            with profile_lease(pdir):
                rc = asyncio.run(runner.run_browser(name, "", "linux", "", "en-US", ver))
            assert rc == 1
            assert any(line.startswith("LAUNCH_FAILED:") for line in emitted)
            assert "BROWSER_STARTED" not in emitted
        else:
            with pytest.raises(RuntimeError, match="changed before write"):
                asyncio.run(cookie_tool._run("export", name, "linux", [], "camoufox"))
        assert hook_hits == prev_hits + 1
        assert browser_enters == prev_enters
        assert (pdir / "fingerprint.json").read_bytes() == restored_bytes
        _assert_no_tmp(pdir)

    # Positive control: unchanged Windows fingerprint is intentionally replaced.
    pdir_ok = data_dir / "r9_reg_ok"
    active_hook[0] = None
    res = asyncio.run(cookie_tool._run("export", "r9_reg_ok", "linux", [], "camoufox"))
    assert res == {"cookies": [{"name": "ok"}]}
    saved = json.loads((pdir_ok / "fingerprint.json").read_text(encoding="utf-8"))
    assert saved == {"os": "linux", "fingerprint": {"gen_os": "linux", "id": 99}}
    _assert_no_tmp(pdir_ok)


def test_final_migration_digest_blocks_concurrent_addition_and_walk_error(monkeypatch, tmp_path):
    """R9 #2 / R10 #3-#4: final pre-entry digest (call #3) rejects additions, walk errors, and post-hash root additions."""
    import contextlib
    import errno
    import sys
    import zipfile
    from pathlib import Path

    from chrome_engine import geo
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool, cores, fingerprint, lease, runner
    from src.services.browser.lease import profile_lease
    from src.services.profile.manager import ProfileManager

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    bkp_root = tmp_path / "backups"
    bkp_root.mkdir(mode=0o700)
    ver = cores.CAMOUFOX_VERSION
    legacy_ver = cores.CAMOUFOX_LEGACY_VERSION
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cores, "backup_home", lambda: bkp_root)
    monkeypatch.setattr(cores, "bound_executable", lambda _eng, _ver: exe)
    monkeypatch.setattr(fingerprint, "ensure_camoucat_ready", lambda: None)
    monkeypatch.setattr(runner, "HEADLESS", True)
    monkeypatch.setattr(runner, "exit_ip", lambda _p: "203.0.113.10")
    monkeypatch.setattr(runner, "_stable_locale_with_region", lambda *_a, **_kw: ("en-US", None))
    monkeypatch.setattr(runner, "ensure_google_search", lambda _e: None)
    monkeypatch.setattr(runner, "publish_ready_lease_owner", lambda _p: None)
    monkeypatch.setattr(geo, "remembered_locale", lambda *_a, **_kw: None)

    def _make_snapshot(name: str, inst_id: str, pdir: Path) -> None:
        snap = bkp_root / f"core-{name}"
        snap.mkdir(mode=0o700)
        zip_path = snap / "backup.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            for item in sorted(pdir.rglob("*")):
                if item.is_file():
                    zf.writestr(f"data/{item.relative_to(pdir).as_posix()}", item.read_bytes())
        zip_path.chmod(0o600)
        tree_sha = cores._compute_profile_tree_digest(pdir)
        # Confirm backup digest format stays file-hashes-only (unchanged).
        file_hashes = {
            str(item.relative_to(pdir)): cores._file_sha256(item)
            for item in sorted(pdir.rglob("*"))
            if item.is_file()
        }
        assert tree_sha == cores._tree_digest_from_hashes(file_hashes)
        meta = {
            "engine": "camoufox",
            "profile_name": name,
            "store_path": lease._lease_key(store),
            "source_dir": lease._lease_key(pdir),
            "profile_instance_id": inst_id,
            "previous_core": legacy_ver,
            "target_core": ver,
            "data_sha256": tree_sha,
            "archive_name": zip_path.name,
            "archive_sha256": cores._file_sha256(zip_path),
        }
        (snap / "recovery.json").write_text(json.dumps(meta), encoding="utf-8")

    names = (
        "dig_add_c",
        "dig_add_r",
        "dig_walk_c",
        "dig_walk_r",
        "dig_post_exp",
        "dig_post_imp",
        "dig_post_run",
        "dig_rw_exp",
        "dig_rw_imp",
        "dig_rw_run",
        "dig_ctime_c",
    )
    pm = ProfileManager()
    for name in names:
        p = data_dir / name
        p.mkdir()
        (p / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={legacy_ver}_1/1\n")
        if name.startswith(("dig_post_", "dig_rw_")):
            sub = p / "storage"
            sub.mkdir()
            (sub / "a.dat").write_bytes(b"nested")
        if name.startswith("dig_rw_") or name == "dig_ctime_c":
            (p / "places.sqlite").write_bytes(b"old")
        pm.profiles[name] = Profile(name, os_type="linux", engine="camoufox", core_version=ver)
        pm._profile_instance_id[name] = f"inst-{name}"
    pm.save_profiles(strict=True)
    saved_store = json.loads(store.read_text(encoding="utf-8"))
    for name in names:
        _make_snapshot(name, saved_store[name]["_instance_id"], data_dir / name)

    store_lock_depth = 0
    digest_depths: list[int] = []
    digest_state = {"calls": 0, "armed": False, "gen_calls": 0}
    real_store_lease = lease.store_lease
    real_digest = cores._compute_profile_tree_digest
    real_sha = cores._file_sha256
    real_walk = cores.os.walk

    @contextlib.contextmanager
    def spy_store_lease(*args, **kwargs):
        nonlocal store_lock_depth
        store_lock_depth += 1
        try:
            with real_store_lease(*args, **kwargs):
                yield
        finally:
            store_lock_depth -= 1

    def spy_digest(source):
        digest_state["calls"] += 1
        digest_depths.append(store_lock_depth)
        return real_digest(source)

    def gen_and_arm(*, os):
        digest_state["gen_calls"] += 1
        digest_state["armed"] = True
        return {"os": os}

    monkeypatch.setattr(lease, "store_lease", spy_store_lease)
    monkeypatch.setattr(cores, "_compute_profile_tree_digest", spy_digest)

    browser_calls = 0

    class RecordingCamoucat:
        def __init__(self, **_kw):
            nonlocal browser_calls
            browser_calls += 1

        async def __aenter__(self):
            return SimpleNamespace(cookies=lambda: asyncio.sleep(0, result=[]))

        async def __aexit__(self, *_a):
            return False

    monkeypatch.setattr(cookie_tool, "_async_camoucat", RecordingCamoucat)
    monkeypatch.setattr(runner, "_async_camoucat", RecordingCamoucat)
    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type("FakeFp", (), {"generate_fingerprint": staticmethod(gen_and_arm)})(),
    )

    # Subcase A: add places.sqlite while hashing compatibility.ini on final digest pass (call #3).
    for name, is_runner in (("dig_add_c", False), ("dig_add_r", True)):
        pdir = data_dir / name
        digest_state["calls"] = 0
        digest_state["armed"] = False
        digest_state["gen_calls"] = 0
        inject_count = 0

        def sha_then_add(path, _pdir=pdir):
            nonlocal inject_count
            out = real_sha(path)
            if (
                digest_state["armed"]
                and inject_count == 0
                and Path(path).name == "compatibility.ini"
                and Path(path).parent == _pdir
            ):
                inject_count += 1
                (_pdir / "places.sqlite").write_bytes(b"sqlite")
            return out

        monkeypatch.setattr(cores, "_file_sha256", sha_then_add)
        monkeypatch.setattr(cores.os, "walk", real_walk)
        if is_runner:
            emitted: list[str] = []
            monkeypatch.setattr(runner, "_safe_print", emitted.append)
            with profile_lease(pdir):
                rc = asyncio.run(runner.run_browser(name, "", "linux", "", "en-US", ver))
            assert rc == 1
            assert any("changed during migration verification" in line for line in emitted)
        else:
            with pytest.raises(cores.CoreError, match="changed during migration verification"):
                asyncio.run(cookie_tool._run("export", name, "linux", [], "camoufox"))
        assert digest_state["gen_calls"] == 1
        assert digest_state["calls"] == 3
        assert inject_count == 1
        assert browser_calls == 0

    # Subcase B: inject os.walk PermissionError on a new subtree during final digest pass (call #3).
    monkeypatch.setattr(cores, "_file_sha256", real_sha)
    for name, is_runner in (("dig_walk_c", False), ("dig_walk_r", True)):
        pdir = data_dir / name
        subdir = pdir / "unreadable_sub"
        subdir.mkdir()
        manifest_path = bkp_root / f"core-{name}" / "recovery.json"
        meta = json.loads(manifest_path.read_text(encoding="utf-8"))
        meta["data_sha256"] = real_digest(pdir)
        manifest_path.write_text(json.dumps(meta), encoding="utf-8")

        digest_state["calls"] = 0
        digest_state["armed"] = False
        digest_state["gen_calls"] = 0
        walk_inject_count = 0

        def walk_with_perm_err(top, *args, _pdir=pdir, _sub=subdir, **kwargs):
            nonlocal walk_inject_count
            if digest_state["armed"] and walk_inject_count == 0 and Path(top) == _pdir:
                onerror = kwargs.get("onerror")
                assert onerror is not None
                walk_inject_count += 1
                onerror(PermissionError(errno.EACCES, "Permission denied", str(_sub)))
            return real_walk(top, *args, **kwargs)

        monkeypatch.setattr(cores.os, "walk", walk_with_perm_err)
        if is_runner:
            emitted = []
            monkeypatch.setattr(runner, "_safe_print", emitted.append)
            with profile_lease(pdir):
                rc = asyncio.run(runner.run_browser(name, "", "linux", "", "en-US", ver))
            assert rc == 1
            assert any("traversal failed" in line for line in emitted)
        else:
            with pytest.raises(cores.CoreError, match="traversal failed"):
                asyncio.run(cookie_tool._run("export", name, "linux", [], "camoufox"))
        assert digest_state["gen_calls"] == 1
        assert digest_state["calls"] == 3
        assert walk_inject_count == 1
        assert browser_calls == 0

    # Subcase C (R10 #3) and C2 (R11 #1): on call #3's second (post-hash) walk,
    # add or rewrite root places.sqlite while descending into storage/.
    monkeypatch.setattr(cores, "_file_sha256", real_sha)
    for name, mode in (
        ("dig_post_exp", "export"),
        ("dig_post_imp", "import"),
        ("dig_post_run", "runner"),
        ("dig_rw_exp", "export"),
        ("dig_rw_imp", "import"),
        ("dig_rw_run", "runner"),
    ):
        pdir = data_dir / name
        digest_state["calls"] = 0
        digest_state["armed"] = False
        digest_state["gen_calls"] = 0
        armed_walk_count = 0
        post_inject_count = 0

        def walk_mutate_root_during_subdir(top, *args, _pdir=pdir, **kwargs):
            nonlocal armed_walk_count, post_inject_count
            is_second_walk = False
            if digest_state["armed"] and Path(top) == _pdir:
                armed_walk_count += 1
                is_second_walk = armed_walk_count == 2
            for base, dirs, files in real_walk(top, *args, **kwargs):
                if is_second_walk and post_inject_count == 0 and Path(base) == _pdir / "storage":
                    post_inject_count += 1
                    (_pdir / "places.sqlite").write_bytes(b"sqlite")
                yield base, dirs, files

        monkeypatch.setattr(cores.os, "walk", walk_mutate_root_during_subdir)
        if mode == "runner":
            emitted = []
            monkeypatch.setattr(runner, "_safe_print", emitted.append)
            with profile_lease(pdir):
                rc = asyncio.run(runner.run_browser(name, "", "linux", "", "en-US", ver))
            assert rc == 1
            assert any("changed during migration verification" in line for line in emitted)
        else:
            payload = [{"name": "c", "value": "v", "url": "https://example.com"}]
            with pytest.raises(cores.CoreError, match="changed during migration verification"):
                asyncio.run(cookie_tool._run(mode, name, "linux", payload, "camoufox"))
        assert digest_state["gen_calls"] == 1
        assert digest_state["calls"] == 3
        assert post_inject_count == 1
        assert browser_calls == 0

    # Subcase C3 (R11 #1): POSIX equal-length mtime-preserving rewrite after hashing advances st_ctime_ns.
    if os.name != "nt":
        import time

        pdir = data_dir / "dig_ctime_c"
        digest_state["calls"] = 0
        digest_state["armed"] = False
        digest_state["gen_calls"] = 0
        ctime_inject_count = 0

        def sha_then_rewrite_same_mtime(path, _pdir=pdir):
            nonlocal ctime_inject_count
            out = real_sha(path)
            target = Path(path)
            if (
                digest_state["armed"]
                and ctime_inject_count == 0
                and target == _pdir / "places.sqlite"
            ):
                ctime_inject_count += 1
                orig_st = os.lstat(target)
                time.sleep(0.015)
                with open(target, "r+b") as fh:
                    fh.write(b"new")
                os.utime(target, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
            return out

        monkeypatch.setattr(cores.os, "walk", real_walk)
        monkeypatch.setattr(cores, "_file_sha256", sha_then_rewrite_same_mtime)
        with pytest.raises(cores.CoreError, match="changed during migration verification"):
            asyncio.run(cookie_tool._run("export", "dig_ctime_c", "linux", [], "camoufox"))
        assert digest_state["gen_calls"] == 1
        assert digest_state["calls"] == 3
        assert ctime_inject_count == 1
        assert browser_calls == 0

    assert digest_depths and all(d == 0 for d in digest_depths)


@pytest.mark.parametrize("use_dir_fd", [True, False])
def test_fingerprint_publish_races_and_read_error_fail_closed(monkeypatch, tmp_path, use_dir_fd):
    """R10 #1 & #2: swap during final read, creation before os.link, unsupported link, and first-read denial."""
    import errno
    import sys

    from chrome_engine import geo
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import control, cookie_tool, cores, fingerprint, runner
    from src.services.browser.lease import profile_lease
    from src.services.profile.manager import ProfileManager

    if use_dir_fd and not fingerprint._SUPPORTS_LEASED_DIR_FD_WRITE:
        pytest.skip("dir_fd fingerprint write not supported on this platform")
    if not use_dir_fd:
        monkeypatch.setattr(fingerprint, "_supports_leased_dir_fd_write", lambda: False)

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    ver = cores.CAMOUFOX_VERSION
    legacy_ver = cores.CAMOUFOX_LEGACY_VERSION
    exe = tmp_path / "camoucat"
    exe.write_bytes(b"bin")
    store = tmp_path / "profiles.json"

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(runner, "PROFILES_FILE", str(store))
    monkeypatch.setattr(
        cores,
        "verify_pending_camoufox_migration",
        lambda _name, pdir, *_a, **_kw: cores._compute_profile_tree_digest(pdir),
    )
    monkeypatch.setattr(cores, "bound_executable", lambda _eng, _ver: exe)
    monkeypatch.setattr(fingerprint, "ensure_camoucat_ready", lambda: None)
    gen_calls = 0

    def fake_gen(*, os):
        nonlocal gen_calls
        gen_calls += 1
        return {"gen_os": os, "id": 99}

    monkeypatch.setitem(
        sys.modules,
        "camoucat.fingerprints",
        type("FakeFp", (), {"generate_fingerprint": staticmethod(fake_gen)})(),
    )
    monkeypatch.setattr(runner, "HEADLESS", True)
    monkeypatch.setattr(runner, "exit_ip", lambda _p: "203.0.113.10")
    monkeypatch.setattr(runner, "_stable_locale_with_region", lambda *_a, **_kw: ("en-US", None))
    monkeypatch.setattr(runner, "ensure_google_search", lambda _e: None)
    monkeypatch.setattr(runner, "publish_ready_lease_owner", lambda _p: None)
    monkeypatch.setattr(geo, "remembered_locale", lambda *_a, **_kw: None)

    restored_bytes = json.dumps({"os": "linux", "fingerprint": {"restored": True, "id": 7}}).encode(
        "utf-8"
    )
    win_bytes = json.dumps({"os": "windows", "fingerprint": {"old_win": True, "id": 1}}).encode(
        "utf-8"
    )

    pm = ProfileManager()
    swap_names = ("r10_swap_c", "r10_swap_r")
    link_names = ("r10_lnk_exp", "r10_lnk_imp", "r10_lnk_run")
    eop_name = "r10_lnk_eop"
    deny_names = ("r10_deny_exp", "r10_deny_imp", "r10_deny_run")

    for name in swap_names:
        p = data_dir / name
        p.mkdir()
        (p / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
        (p / "fingerprint.json").write_bytes(win_bytes)
        pm.profiles[name] = Profile(name, os_type="linux", engine="camoufox", core_version=ver)
    for name in (*link_names, eop_name):
        p = data_dir / name
        p.mkdir()
        (p / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={legacy_ver}_1/1\n")
        pm.profiles[name] = Profile(name, os_type="linux", engine="camoufox", core_version=ver)
    for name in deny_names:
        p = data_dir / name
        p.mkdir()
        (p / "compatibility.ini").write_text(f"[Compatibility]\nLastVersion={ver}_1/1\n")
        (p / "fingerprint.json").write_bytes(restored_bytes)
        pm.profiles[name] = Profile(name, os_type="linux", engine="camoufox", core_version=ver)
    pm.save_profiles(strict=True)

    cookie_ops = 0
    browser_enters = 0

    class FakeContext:
        def __init__(self):
            self.pages = [
                SimpleNamespace(on=lambda *_a: None, is_closed=lambda: False, url="about:blank")
            ]

        async def cookies(self):
            nonlocal cookie_ops
            cookie_ops += 1
            return [{"name": "ok"}]

        async def add_cookies(self, _items):
            nonlocal cookie_ops
            cookie_ops += 1

        def on(self, *_a):
            return None

    class FakeAsyncCamoucat:
        def __init__(self, **_kw):
            self._ctx = FakeContext()

        async def __aenter__(self):
            nonlocal browser_enters
            browser_enters += 1
            return self._ctx

        async def __aexit__(self, *_a):
            return False

    monkeypatch.setattr(cookie_tool, "_async_camoucat", FakeAsyncCamoucat)
    monkeypatch.setattr(runner, "_async_camoucat", FakeAsyncCamoucat)

    async def fake_serve(_ctx):
        return None, 1234, "tok"

    monkeypatch.setattr(control, "serve", fake_serve)

    def _assert_no_tmp(pdir):
        assert not [
            p.name
            for p in pdir.iterdir()
            if p.name.startswith(f".{fingerprint.FINGERPRINT_FILE}.tmp.")
        ]

    # Timing A (R10 #1): swap restored file during final stream.read() in _verify_fingerprint_target.
    real_fdopen = fingerprint.os.fdopen

    class SwappingStream:
        def __init__(self, inner, state, target_pdir):
            self._inner = inner
            self._state = state
            self._pdir = target_pdir

        def read(self, *args, **kwargs):
            data = self._inner.read(*args, **kwargs)
            if data == win_bytes:
                self._state["reads"] += 1
                if self._state["reads"] == 3 and not self._state["done"]:
                    assert any(
                        p.name.startswith(f".{fingerprint.FINGERPRINT_FILE}.tmp.")
                        for p in self._pdir.iterdir()
                    )
                    self._state["done"] = True
                    (self._pdir / "fingerprint.json").write_bytes(restored_bytes)
            return data

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

    for name, is_runner in (("r10_swap_c", False), ("r10_swap_r", True)):
        pdir = data_dir / name
        swap_armed = {"done": False, "reads": 0}
        prev_enters = browser_enters

        def spy_fdopen(fd, mode, *args, _state=swap_armed, _pdir=pdir, **kwargs):
            stream = real_fdopen(fd, mode, *args, **kwargs)
            if mode == "rb":
                return SwappingStream(stream, _state, _pdir)
            return stream

        monkeypatch.setattr(fingerprint.os, "fdopen", spy_fdopen)
        if is_runner:
            emitted: list[str] = []
            monkeypatch.setattr(runner, "_safe_print", emitted.append)
            with profile_lease(pdir):
                rc = asyncio.run(runner.run_browser(name, "", "linux", "", "en-US", ver))
            assert rc == 1
            assert any("changed before write" in line for line in emitted)
            assert "BROWSER_STARTED" not in emitted
        else:
            with pytest.raises(RuntimeError, match="changed before write"):
                asyncio.run(cookie_tool._run("export", name, "linux", [], "camoufox"))
        assert swap_armed["done"] is True, f"swap_armed={swap_armed}"
        assert browser_enters == prev_enters
        assert (pdir / "fingerprint.json").read_bytes() == restored_bytes
        _assert_no_tmp(pdir)

    monkeypatch.setattr(fingerprint.os, "fdopen", real_fdopen)

    # Timing B (R10 #1): create missing migration target right before os.link publication.
    real_link = fingerprint.os.link
    for name, mode in (
        ("r10_lnk_exp", "export"),
        ("r10_lnk_imp", "import"),
        ("r10_lnk_run", "runner"),
    ):
        pdir = data_dir / name
        raced = False

        def race_before_link(src, dst, *args, _pdir=pdir, **kwargs):
            nonlocal raced
            if not raced:
                raced = True
                (_pdir / "fingerprint.json").write_bytes(restored_bytes)
            return real_link(src, dst, *args, **kwargs)

        monkeypatch.setattr(fingerprint.os, "link", race_before_link)
        if mode == "runner":
            emitted = []
            monkeypatch.setattr(runner, "_safe_print", emitted.append)
            with profile_lease(pdir):
                rc = asyncio.run(runner.run_browser(name, "", "linux", "", "en-US", ver))
            assert rc == 1
            assert any("appeared unexpectedly" in line for line in emitted)
            assert "BROWSER_STARTED" not in emitted
        else:
            prev_ops = cookie_ops
            payload = [{"name": "c", "value": "v", "url": "https://example.com"}]
            with pytest.raises(RuntimeError, match="appeared unexpectedly"):
                asyncio.run(cookie_tool._run(mode, name, "linux", payload, "camoufox"))
            assert cookie_ops == prev_ops
        assert raced is True
        assert (pdir / "fingerprint.json").read_bytes() == restored_bytes
        _assert_no_tmp(pdir)

    # Timing C (R10 #1): unsupported os.link on absent target fails closed without creating target.
    def fail_link(*_a, **_kw):
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(fingerprint.os, "link", fail_link)
    pdir_eop = data_dir / eop_name
    with pytest.raises(RuntimeError, match="Cannot atomically publish"):
        asyncio.run(cookie_tool._run("export", eop_name, "linux", [], "camoufox"))
    assert not (pdir_eop / "fingerprint.json").exists()
    _assert_no_tmp(pdir_eop)
    monkeypatch.setattr(fingerprint.os, "link", real_link)

    # R10 #2: deny only the first read of a valid Linux fingerprint (directory remains writable).
    real_open = fingerprint.os.open
    for name, mode in (
        ("r10_deny_exp", "export"),
        ("r10_deny_imp", "import"),
        ("r10_deny_run", "runner"),
    ):
        pdir = data_dir / name
        fp_file = pdir / "fingerprint.json"
        denied = False
        prev_gen = gen_calls
        prev_enters = browser_enters

        def deny_first_fp_open(path, flags, *args, _fp=fp_file, **kwargs):
            nonlocal denied
            if not denied and os.fsdecode(path) == str(_fp):
                denied = True
                raise PermissionError(errno.EACCES, "Permission denied", str(_fp))
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(fingerprint.os, "open", deny_first_fp_open)
        if mode == "runner":
            emitted = []
            monkeypatch.setattr(runner, "_safe_print", emitted.append)
            with profile_lease(pdir):
                rc = asyncio.run(runner.run_browser(name, "", "linux", "", "en-US", ver))
            assert rc == 1
            assert any("Permission denied" in line for line in emitted)
            assert "BROWSER_STARTED" not in emitted
        else:
            payload = [{"name": "c", "value": "v", "url": "https://example.com"}]
            with pytest.raises(PermissionError, match="Permission denied"):
                asyncio.run(cookie_tool._run(mode, name, "linux", payload, "camoufox"))
        assert denied is True
        assert gen_calls == prev_gen
        assert browser_enters == prev_enters
        assert fp_file.read_bytes() == restored_bytes
        _assert_no_tmp(pdir)
