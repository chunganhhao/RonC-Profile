"""Tests for dual-prefix RONCPROFILE_* env vars with legacy FOXPROFILE_* fallback."""

from __future__ import annotations

import ast
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from src.api.app import create_app
from src.core import config as app_config
from src.core.container import Container
from src.core.env import env_get, env_get_optional, env_has, env_set, env_setdefault

REPO_ROOT = Path(__file__).resolve().parents[1]


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RONCPROFILE_", "FOXPROFILE_"))}
    env["PYTHONPATH"] = str(REPO_ROOT)
    if extra:
        env.update(extra)
    return env


def test_env_helpers_precedence_and_mutation():
    # Primary only
    d = {"RONCPROFILE_FOO": "new"}
    assert env_get("FOO", "default", environ=d) == "new"
    assert env_get_optional("FOO", environ=d) == "new"
    assert env_has("FOO", environ=d) is True

    # Legacy fallback only
    d = {"FOXPROFILE_FOO": "old"}
    assert env_get("FOO", "default", environ=d) == "old"
    assert env_get_optional("FOO", environ=d) == "old"
    assert env_has("FOO", environ=d) is True

    # Both set -> primary wins, including explicit empty string
    d = {"RONCPROFILE_FOO": "new", "FOXPROFILE_FOO": "old"}
    assert env_get("FOO", "default", environ=d) == "new"
    assert env_get_optional("FOO", environ=d) == "new"
    d = {"RONCPROFILE_FOO": "", "FOXPROFILE_FOO": "old"}
    assert env_get("FOO", "default", environ=d) == ""
    assert env_get_optional("FOO", environ=d) == ""

    # Neither set
    d = {}
    assert env_get("FOO", "default", environ=d) == "default"
    assert env_get_optional("FOO", environ=d) is None
    assert env_has("FOO", environ=d) is False

    # env_set writes primary and clears conflicting legacy
    d = {"FOXPROFILE_FOO": "old"}
    env_set("FOO", "new", environ=d)
    assert d == {"RONCPROFILE_FOO": "new"}

    # env_setdefault preserves primary or legacy, otherwise sets primary
    d = {"RONCPROFILE_FOO": "new", "FOXPROFILE_FOO": "old"}
    assert env_setdefault("FOO", "fallback", environ=d) == "new"
    d = {"FOXPROFILE_FOO": "virtual"}
    assert env_setdefault("FOO", "true", environ=d) == "virtual"
    assert d == {"FOXPROFILE_FOO": "virtual"}
    d = {}
    assert env_setdefault("FOO", "true", environ=d) == "true"
    assert d == {"RONCPROFILE_FOO": "true"}


@pytest.mark.parametrize(
    "extra,expected",
    [
        (
            {"RONCPROFILE_DATA_DIR": "primary_data", "RONCPROFILE_API_PORT": "9101"},
            "primary_data|9101",
        ),
        ({"FOXPROFILE_DATA_DIR": "legacy_data", "FOXPROFILE_API_PORT": "9102"}, "legacy_data|9102"),
        (
            {
                "RONCPROFILE_DATA_DIR": "primary_wins",
                "FOXPROFILE_DATA_DIR": "legacy_loses",
                "RONCPROFILE_API_PORT": "9103",
                "FOXPROFILE_API_PORT": "9999",
            },
            "primary_wins|9103",
        ),
    ],
)
def test_config_import_respects_dual_prefix(tmp_path: Path, extra: dict[str, str], expected: str):
    probe = "from src.core import config; print(f'{config.DATA_DIR}|{config.API_PORT}')"
    res = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=tmp_path,
        env=_clean_env({"RONCPROFILE_IGNORE_DOTENV": "1", **extra}),
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.stdout.strip() == expected


def test_config_ignores_dotenv_for_either_prefix(tmp_path: Path):
    (tmp_path / ".env").write_text("RONCPROFILE_DATA_DIR=from_dotenv\n", encoding="utf-8")
    probe = "from src.core import config; print(config.DATA_DIR)"

    for flag in ("RONCPROFILE_IGNORE_DOTENV", "FOXPROFILE_IGNORE_DOTENV"):
        res = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=tmp_path,
            env=_clean_env({flag: "1"}),
            capture_output=True,
            text=True,
            check=True,
        )
        assert res.stdout.strip() == "camoufox_data"

    res_loaded = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=tmp_path,
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_loaded.stdout.strip() == "from_dotenv"


def test_server_and_webview_headless_precedence(tmp_path: Path):
    srv_probe = (
        "import os, sys, uvicorn, src.server as srv\n"
        "sys.argv = ['server']\n"
        "def _fake_run(*a, **k):\n"
        "    from src.core import config\n"
        '    print(f\'{config.HEADLESS}|{os.environ.get("RONCPROFILE_HEADLESS")}|{os.environ.get("FOXPROFILE_HEADLESS")}\')\n'
        "uvicorn.run = _fake_run\n"
        "srv.main()\n"
    )
    # Default server mode sets RONCPROFILE_HEADLESS=true.
    res_def = subprocess.run(
        [sys.executable, "-c", srv_probe],
        cwd=tmp_path,
        env=_clean_env({"RONCPROFILE_IGNORE_DOTENV": "1"}),
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_def.stdout.strip().endswith("True|true|None")

    # Legacy FOXPROFILE_HEADLESS=virtual is preserved.
    res_legacy_virt = subprocess.run(
        [sys.executable, "-c", srv_probe],
        cwd=tmp_path,
        env=_clean_env({"RONCPROFILE_IGNORE_DOTENV": "1", "FOXPROFILE_HEADLESS": "virtual"}),
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_legacy_virt.stdout.strip().endswith("virtual|None|virtual")

    # --headed clears conflicting legacy FOXPROFILE_HEADLESS.
    headed_probe = srv_probe.replace("sys.argv = ['server']", "sys.argv = ['server', '--headed']")
    res_headed = subprocess.run(
        [sys.executable, "-c", headed_probe],
        cwd=tmp_path,
        env=_clean_env({"RONCPROFILE_IGNORE_DOTENV": "1", "FOXPROFILE_HEADLESS": "virtual"}),
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_headed.stdout.strip().endswith("False|false|None")

    # Desktop webview_app.main() preserves legacy FOXPROFILE_HEADLESS=virtual and honors IGNORE_DOTENV.
    wv_probe = (
        "import os, sys, types, src.webview_app as wv\n"
        "sys.argv = ['webview_app', '--browser']\n"
        "def _stop(*a, **k):\n"
        "    from src.core import config\n"
        '    print(f\'{config.HEADLESS}|{os.environ.get("RONCPROFILE_HEADLESS")}|{os.environ.get("FOXPROFILE_HEADLESS")}\')\n'
        "    raise SystemExit(0)\n"
        "sys.modules['src.api.app'] = types.SimpleNamespace(create_app=_stop)\n"
        "wv.main()\n"
    )
    res_wv_default = subprocess.run(
        [sys.executable, "-c", wv_probe],
        cwd=tmp_path,
        env=_clean_env({"RONCPROFILE_IGNORE_DOTENV": "1"}),
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_wv_default.stdout.strip() == "False|false|None"

    res_wv_legacy = subprocess.run(
        [sys.executable, "-c", wv_probe],
        cwd=tmp_path,
        env=_clean_env({"RONCPROFILE_IGNORE_DOTENV": "1", "FOXPROFILE_HEADLESS": "virtual"}),
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_wv_legacy.stdout.strip() == "virtual|None|virtual"

    (tmp_path / ".env").write_text("RONCPROFILE_HEADLESS=virtual\n", encoding="utf-8")
    res_wv_dotenv = subprocess.run(
        [sys.executable, "-c", wv_probe],
        cwd=tmp_path,
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_wv_dotenv.stdout.strip() == "virtual|virtual|None"

    for ignore_flag in ("RONCPROFILE_IGNORE_DOTENV", "FOXPROFILE_IGNORE_DOTENV"):
        res_wv_ignored = subprocess.run(
            [sys.executable, "-c", wv_probe],
            cwd=tmp_path,
            env=_clean_env({ignore_flag: "1"}),
            capture_output=True,
            text=True,
            check=True,
        )
        assert res_wv_ignored.stdout.strip() == "False|false|None"


def test_mcp_server_dual_prefix(tmp_path: Path):
    probe = "from src.mcp_server import server as s; print(f'{s.BASE_URL}|{s.TOKEN}')"
    res_primary = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=tmp_path,
        env=_clean_env(
            {
                "RONCPROFILE_URL": "http://127.0.0.1:9001",
                "FOXPROFILE_URL": "http://127.0.0.1:9002",
                "RONCPROFILE_API_TOKEN": "tok-primary",
                "FOXPROFILE_API_TOKEN": "tok-legacy",
            }
        ),
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_primary.stdout.strip() == "http://127.0.0.1:9001/api/v1|tok-primary"

    res_legacy = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=tmp_path,
        env=_clean_env(
            {
                "FOXPROFILE_URL": "http://127.0.0.1:9002",
                "FOXPROFILE_API_TOKEN": "tok-legacy",
            }
        ),
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_legacy.stdout.strip() == "http://127.0.0.1:9002/api/v1|tok-legacy"


def test_runtime_env_readers_support_primary_and_legacy(tmp_path: Path, monkeypatch):
    from chrome_engine import engine as engine_mod
    from chrome_engine import fetch as fetch_mod
    from chrome_engine import fury as fury_mod
    from src.services.browser import cores, lease
    from src.services.tunnels import binaries as tunnel_bins

    for key in (
        "CHROME_HOME",
        "CORE_HOME",
        "CORE_BACKUP_HOME",
        "WINDOW_SCALE",
        "CHROME_SANDBOX",
        "LEASE_DIR",
        "TUNNEL_HOME",
        "ALLOW_UNMANAGED_TUNNEL_BINARIES",
    ):
        monkeypatch.delenv(f"RONCPROFILE_{key}", raising=False)
        monkeypatch.delenv(f"FOXPROFILE_{key}", raising=False)

    # Legacy fallback works
    legacy_chrome = tmp_path / "legacy_chrome"
    legacy_core = tmp_path / "legacy_core"
    legacy_backup = tmp_path / "legacy_backup"
    legacy_lease = tmp_path / "legacy_lease"
    legacy_tunnel = tmp_path / "legacy_tunnel"
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", str(legacy_chrome))
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(legacy_core))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(legacy_backup))
    monkeypatch.setenv("FOXPROFILE_WINDOW_SCALE", "0.75")
    monkeypatch.setenv("FOXPROFILE_CHROME_SANDBOX", "0")
    monkeypatch.setenv("FOXPROFILE_LEASE_DIR", str(legacy_lease))
    monkeypatch.setenv("FOXPROFILE_TUNNEL_HOME", str(legacy_tunnel))
    monkeypatch.setenv("FOXPROFILE_ALLOW_UNMANAGED_TUNNEL_BINARIES", "1")

    assert fetch_mod.engine_home() == legacy_chrome
    assert cores.staging_home() == legacy_core
    assert cores.backup_home() == legacy_backup
    assert fury_mod.headed_window_scale() == pytest.approx(0.75)
    assert engine_mod._sandbox_env_override() is False
    assert lease._lease_file(tmp_path / "p").parent == legacy_lease
    assert tunnel_bins.tunnel_home() == legacy_tunnel.resolve()
    assert tunnel_bins.allow_unmanaged_binaries() is True

    # Primary overrides legacy
    primary_chrome = tmp_path / "primary_chrome"
    primary_core = tmp_path / "primary_core"
    primary_backup = tmp_path / "primary_backup"
    primary_lease = tmp_path / "primary_lease"
    primary_tunnel = tmp_path / "primary_tunnel"
    monkeypatch.setenv("RONCPROFILE_CHROME_HOME", str(primary_chrome))
    monkeypatch.setenv("RONCPROFILE_CORE_HOME", str(primary_core))
    monkeypatch.setenv("RONCPROFILE_CORE_BACKUP_HOME", str(primary_backup))
    monkeypatch.setenv("RONCPROFILE_WINDOW_SCALE", "0.90")
    monkeypatch.setenv("RONCPROFILE_CHROME_SANDBOX", "1")
    monkeypatch.setenv("RONCPROFILE_LEASE_DIR", str(primary_lease))
    monkeypatch.setenv("RONCPROFILE_TUNNEL_HOME", str(primary_tunnel))
    monkeypatch.setenv("RONCPROFILE_ALLOW_UNMANAGED_TUNNEL_BINARIES", "0")

    assert fetch_mod.engine_home() == primary_chrome
    assert cores.staging_home() == primary_core
    assert cores.backup_home() == primary_backup
    assert fury_mod.headed_window_scale() == pytest.approx(0.90)
    assert engine_mod._sandbox_env_override() is True
    assert lease._lease_file(tmp_path / "p").parent == primary_lease
    assert tunnel_bins.tunnel_home() == primary_tunnel.resolve()
    assert tunnel_bins.allow_unmanaged_binaries() is False


def test_web_ui_login_hint_and_mcp_modal_live_chromium(tmp_path: Path, monkeypatch):
    pw_mod = pytest.importorskip("playwright.sync_api")
    from tests.test_vault_live_e2e import _find_chromium_binary

    chromium_bin = _find_chromium_binary()
    if chromium_bin is None:
        pytest.skip("No Playwright Chromium binary found locally")

    token = "synthetic-ui-token-at-least-24-chars"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "PROXY_POOL_FILE", str(tmp_path / "proxies.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_FILE", str(tmp_path / "extensions.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_DIR", str(tmp_path / "extensions_data"))
    monkeypatch.setattr(app_config, "WARMING_FILE", str(tmp_path / "warming.json"))
    monkeypatch.setattr(app_config, "TOTP_VAULT_FILE", str(tmp_path / "totp_vault.json"))
    monkeypatch.setattr(app_config, "SECRETS_VAULT_FILE", str(tmp_path / "secrets_vault.json"))
    monkeypatch.setattr(app_config, "PREFERENCES_FILE", str(tmp_path / "preferences.json"))
    monkeypatch.setattr(app_config, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(app_config, "API_TOKEN", token)
    import src.api.app as app_mod
    import src.api.auth as auth_mod
    import src.api.routes.mcp_setup as mcp_setup_route
    import src.core.container as container_mod
    import src.services.profile.manager as pm_mod
    from src.services.tunnels import binaries as tunnel_bins

    monkeypatch.setattr(container_mod, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_mod, "API_TOKEN", token)
    monkeypatch.setattr(auth_mod, "API_TOKEN", token)
    monkeypatch.setattr(mcp_setup_route, "API_TOKEN", token)

    container = Container()
    assert (
        Path(container.profile_manager.profiles_file).resolve().is_relative_to(tmp_path.resolve())
    )
    assert Path(pm_mod.DATA_DIR).resolve().is_relative_to(tmp_path.resolve())
    assert tunnel_bins.tunnel_home().resolve().is_relative_to(tmp_path.resolve())

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    base_url = f"http://127.0.0.1:{port}"
    app = create_app(container, self_url=base_url)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started

    errors: list[str] = []
    try:
        with pw_mod.sync_playwright() as p:
            browser = p.chromium.launch(headless=True, executable_path=chromium_bin)
            page = browser.new_page()
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.on(
                "console",
                lambda m: (
                    errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None
                ),
            )

            page.goto(base_url, wait_until="domcontentloaded")
            page.locator("#login").wait_for(state="visible", timeout=10000)
            login_text = page.locator("#login").inner_text()
            assert "RONCPROFILE_API_TOKEN" in login_text
            assert "FOXPROFILE_API_TOKEN" not in login_text

            # Switch to Vietnamese and confirm the login hint stays aligned.
            page.evaluate("() => { localStorage.setItem('foxprofile.lang', 'vi'); }")
            page.reload(wait_until="domcontentloaded")
            page.locator("#login").wait_for(state="visible", timeout=10000)
            login_text_vi = page.locator("#login").inner_text()
            assert "RONCPROFILE_API_TOKEN" in login_text_vi
            assert "FOXPROFILE_API_TOKEN" not in login_text_vi

            # Log in and confirm MCP setup modal shows <RONCPROFILE_API_TOKEN> placeholder.
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#mcp-btn").wait_for(state="visible", timeout=10000)
            page.locator("#mcp-btn").click()
            page.locator("pre.code").wait_for(state="visible", timeout=5000)
            code_text = page.locator("pre.code").inner_text()
            assert "<RONCPROFILE_API_TOKEN>" in code_text
            assert "<FOXPROFILE_API_TOKEN>" not in code_text
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
    assert errors == [], errors


def test_isolated_child_blocks_inherited_and_dotenv_tunnel_sentinels(tmp_path: Path):
    inherited_sentinel = tmp_path / "inherited_tunnel_sentinel"
    dotenv_sentinel = tmp_path / "dotenv_tunnel_sentinel"
    legacy_dotenv_sentinel = tmp_path / "legacy_dotenv_tunnel_sentinel"
    isolated_tunnel = tmp_path / "isolated_tunnels"
    cwd = tmp_path / "work"
    cwd.mkdir()
    (cwd / ".env").write_text(
        f"RONCPROFILE_TUNNEL_HOME={dotenv_sentinel}\n"
        f"FOXPROFILE_TUNNEL_HOME={legacy_dotenv_sentinel}\n",
        encoding="utf-8",
    )
    env = _clean_env(
        {
            "RONCPROFILE_TUNNEL_HOME": str(inherited_sentinel),
            "FOXPROFILE_TUNNEL_HOME": str(legacy_dotenv_sentinel),
        }
    )
    # Mirror the scrub + IGNORE_DOTENV + temp TUNNEL_HOME pattern used by owned scripts/E2E fixtures.
    for key in list(env):
        if key.startswith(("RONCPROFILE_", "FOXPROFILE_")):
            env.pop(key, None)
    env["RONCPROFILE_IGNORE_DOTENV"] = "1"
    env["RONCPROFILE_TUNNEL_HOME"] = str(isolated_tunnel)
    probe = (
        "from src.core import config; from src.services.tunnels import binaries as b; "
        "print(f'{config.TUNNEL_HOME}|{b.tunnel_home().resolve()}')"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    cfg_val, resolved_val = res.stdout.strip().split("|", 1)
    assert cfg_val == str(isolated_tunnel)
    assert Path(resolved_val) == isolated_tunnel.resolve()
    assert not inherited_sentinel.exists()
    assert not dotenv_sentinel.exists()
    assert not legacy_dotenv_sentinel.exists()


def test_live_browser_resolvers_use_dual_prefix(tmp_path: Path, monkeypatch):
    from chrome_engine import fetch as fetch_mod
    from tests import test_totp_vault as totp_mod
    from tests import test_warming_live_chromium as warm_mod

    primary_exe = tmp_path / "primary-chrome"
    legacy_exe = tmp_path / "legacy-chrome"
    primary_exe.write_bytes(b"p")
    legacy_exe.write_bytes(b"l")
    home_dir = tmp_path / "chrome-home"
    home_exe = home_dir / "chrome-bin"
    home_dir.mkdir()
    home_exe.write_bytes(b"h")

    for resolver in (warm_mod._resolve_live_chrome_exe, totp_mod._resolve_headless_chromium):
        monkeypatch.delenv("RONCPROFILE_CHROME_EXECUTABLE", raising=False)
        monkeypatch.delenv("FOXPROFILE_CHROME_EXECUTABLE", raising=False)
        monkeypatch.delenv("RONCPROFILE_CHROME_HOME", raising=False)
        monkeypatch.delenv("FOXPROFILE_CHROME_HOME", raising=False)

        monkeypatch.setenv("RONCPROFILE_CHROME_EXECUTABLE", str(primary_exe))
        assert resolver() == str(primary_exe)

        monkeypatch.setenv("FOXPROFILE_CHROME_EXECUTABLE", str(legacy_exe))
        assert resolver() == str(primary_exe)

        monkeypatch.delenv("RONCPROFILE_CHROME_EXECUTABLE", raising=False)
        assert resolver() == str(legacy_exe)

    monkeypatch.delenv("RONCPROFILE_CHROME_EXECUTABLE", raising=False)
    monkeypatch.delenv("FOXPROFILE_CHROME_EXECUTABLE", raising=False)
    monkeypatch.setenv("RONCPROFILE_CHROME_HOME", str(home_dir))
    monkeypatch.delenv("FOXPROFILE_CHROME_HOME", raising=False)
    monkeypatch.setattr(fetch_mod, "installed_executable", lambda: home_exe)
    assert warm_mod._resolve_live_chrome_exe() == str(home_exe)


def _foxprofile_key_label(node: ast.AST) -> str | None:
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith("FOXPROFILE_")
    ):
        return repr(node.value)
    if (
        isinstance(node, ast.JoinedStr)
        and node.values
        and isinstance(node.values[0], ast.Constant)
        and isinstance(node.values[0].value, str)
        and node.values[0].value.startswith("FOXPROFILE_")
    ):
        return f"f{node.values[0].value!r}..."
    if (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Add)
        and isinstance(node.left, ast.Constant)
        and isinstance(node.left.value, str)
        and node.left.value.startswith("FOXPROFILE_")
    ):
        return f"{node.left.value!r}+..."
    return None


def _find_direct_foxprofile_env_access(source: str, relpath: str) -> list[str]:
    tree = ast.parse(source, filename=relpath)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn_label: str | None = None
            if isinstance(node.func, ast.Attribute) and node.func.attr in {
                "getenv",
                "get",
                "pop",
                "setdefault",
            }:
                fn_label = f".{node.func.attr}"
            elif isinstance(node.func, ast.Name) and node.func.id == "getenv":
                fn_label = "getenv"
            if fn_label is not None:
                key_nodes: list[ast.AST] = []
                if node.args:
                    key_nodes.append(node.args[0])
                key_nodes.extend(kw.value for kw in node.keywords if kw.arg == "key")
                for key_node in key_nodes:
                    label = _foxprofile_key_label(key_node)
                    if label is not None:
                        hits.append(f"{relpath}:{node.lineno} ({fn_label}({label}))")
        elif isinstance(node, ast.Subscript):
            label = _foxprofile_key_label(node.slice)
            if label is not None:
                hits.append(f"{relpath}:{node.lineno} ([{label}])")
        elif isinstance(node, ast.Compare) and any(
            isinstance(op, (ast.In, ast.NotIn)) for op in node.ops
        ):
            label = _foxprofile_key_label(node.left)
            if label is not None:
                hits.append(f"{relpath}:{node.lineno} ({label} in ...)")
    return hits


_IGNORE_DOTENV_KEYS = ("RONCPROFILE_IGNORE_DOTENV", "FOXPROFILE_IGNORE_DOTENV")


def _ignore_dotenv_key_name(node: ast.AST | None) -> str | None:
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value in _IGNORE_DOTENV_KEYS
    ):
        return node.value
    return None


def _const_str_or_none(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _extract_literal_mapping_ignore_dotenv(node: ast.AST) -> dict[str, str | None]:
    state: dict[str, str | None] = {}
    if isinstance(node, ast.Dict):
        for k, v in zip(node.keys, node.values, strict=True):
            if k is None:
                state.update(_extract_literal_mapping_ignore_dotenv(v))
            else:
                key_name = _ignore_dotenv_key_name(k)
                if key_name is not None:
                    state[key_name] = _const_str_or_none(v)
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        if node.args:
            state.update(_extract_literal_mapping_ignore_dotenv(node.args[0]))
        for kw in node.keywords:
            if kw.arg is None:
                state.update(_extract_literal_mapping_ignore_dotenv(kw.value))
            elif kw.arg in _IGNORE_DOTENV_KEYS:
                state[kw.arg] = _const_str_or_none(kw.value)
    return state


def _extract_dict_ignore_dotenv(dict_node: ast.Dict) -> dict[str, str | None]:
    return _extract_literal_mapping_ignore_dotenv(dict_node)


def _has_effective_ignore_dotenv(state: dict[str, str | None]) -> bool:
    # Match src/core/env.py precedence: primary overrides legacy even when "0" or "".
    if "RONCPROFILE_IGNORE_DOTENV" in state:
        return state["RONCPROFILE_IGNORE_DOTENV"] == "1"
    return state.get("FOXPROFILE_IGNORE_DOTENV") == "1"


def _is_prefix_scrub_dictcomp(node: ast.AST, source: str) -> bool:
    if not isinstance(node, ast.DictComp):
        return False
    seg = ast.get_source_segment(source, node) or ""
    return (
        ("os.environ" in seg or "env." in seg)
        and "startswith" in seg
        and ("RONCPROFILE_" in seg or "FOXPROFILE_" in seg)
    )


_SUBPROCESS_SPAWN_ATTRS = frozenset(
    {
        "Popen",
        "run",
        "call",
        "check_call",
        "check_output",
        "create_subprocess_exec",
        "create_subprocess_shell",
    }
)
_SUBPROCESS_SPAWN_BARE_NAMES = frozenset(
    {
        "Popen",
        "check_call",
        "check_output",
        "create_subprocess_exec",
        "create_subprocess_shell",
    }
)


def _mapping_key(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    ):
        return "os.environ"
    return None


def _is_subprocess_spawn(call: ast.Call) -> bool:
    if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name):
        return (
            call.func.value.id in {"subprocess", "asyncio"}
            and call.func.attr in _SUBPROCESS_SPAWN_ATTRS
        )
    return isinstance(call.func, ast.Name) and call.func.id in _SUBPROCESS_SPAWN_BARE_NAMES


def _eval_env_expr_state(
    expr: ast.AST,
    tracked: dict[str, tuple[int, dict[str, str | None]]],
    consumed_names: list[ast.Name] | None = None,
) -> dict[str, str | None] | None:
    key = _mapping_key(expr)
    if key is not None:
        entry = tracked.get(key)
        if entry is None:
            return None
        if consumed_names is not None and isinstance(expr, ast.Name):
            consumed_names.append(expr)
        return dict(entry[1])
    if isinstance(expr, ast.Dict):
        used = False
        merged: dict[str, str | None] = {}
        for k, v in zip(expr.keys, expr.values, strict=True):
            if k is None:
                sub = _eval_env_expr_state(v, tracked, consumed_names)
                if sub is not None:
                    used = True
                    merged.update(sub)
                else:
                    merged.update(_extract_literal_mapping_ignore_dotenv(v))
            else:
                key_name = _ignore_dotenv_key_name(k)
                if key_name is not None:
                    merged[key_name] = _const_str_or_none(v)
        return merged if used else None
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
        left_state = _eval_env_expr_state(expr.left, tracked, consumed_names)
        right_state = _eval_env_expr_state(expr.right, tracked, consumed_names)
        if left_state is None and right_state is None:
            return None
        merged = (
            dict(left_state)
            if left_state is not None
            else _extract_literal_mapping_ignore_dotenv(expr.left)
        )
        if right_state is not None:
            merged.update(right_state)
        else:
            merged.update(_extract_literal_mapping_ignore_dotenv(expr.right))
        return merged
    if isinstance(expr, ast.Call):
        if (
            isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "copy"
            and not expr.args
            and not expr.keywords
        ):
            return _eval_env_expr_state(expr.func.value, tracked, consumed_names)
        if isinstance(expr.func, ast.Name) and expr.func.id == "dict":
            used = False
            merged = {}
            if expr.args:
                base = _eval_env_expr_state(expr.args[0], tracked, consumed_names)
                if base is not None:
                    used = True
                    merged.update(base)
                else:
                    merged.update(_extract_literal_mapping_ignore_dotenv(expr.args[0]))
            for kw in expr.keywords:
                if kw.arg is None:
                    sub = _eval_env_expr_state(kw.value, tracked, consumed_names)
                    if sub is not None:
                        used = True
                        merged.update(sub)
                    else:
                        merged.update(_extract_literal_mapping_ignore_dotenv(kw.value))
                elif kw.arg in _IGNORE_DOTENV_KEYS:
                    merged[kw.arg] = _const_str_or_none(kw.value)
            return merged if used else None
    return None


def _mutation_receiver_ids(
    stmt: ast.stmt,
    tracked: dict[str, tuple[int, dict[str, str | None]]],
) -> set[int]:
    ids: set[int] = set()
    if isinstance(stmt, (ast.Assign, ast.Delete)):
        for tgt in stmt.targets:
            if (
                isinstance(tgt, ast.Subscript)
                and isinstance(tgt.value, ast.Name)
                and tgt.value.id in tracked
            ):
                ids.add(id(tgt.value))
    elif (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Attribute)
        and stmt.value.func.attr in {"setdefault", "update", "pop", "clear"}
        and isinstance(stmt.value.func.value, ast.Name)
        and stmt.value.func.value.id in tracked
    ):
        ids.add(id(stmt.value.func.value))
    return ids


def _for_loop_scrub_target(node: ast.For, source: str) -> str | None:
    seg = ast.get_source_segment(source, node) or ""
    if "startswith" not in seg or ("RONCPROFILE_" not in seg and "FOXPROFILE_" not in seg):
        return None
    for sub in ast.walk(node):
        if (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Attribute)
            and sub.func.attr == "pop"
        ):
            target = _mapping_key(sub.func.value)
            if target is not None:
                return target
        elif isinstance(sub, ast.Delete):
            for tgt in sub.targets:
                if isinstance(tgt, ast.Subscript):
                    target = _mapping_key(tgt.value)
                    if target is not None:
                        return target
    return None


def _iter_scope_stmts(stmts: list[ast.stmt]):
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield stmt
        if isinstance(stmt, (ast.If, ast.While, ast.For, ast.AsyncFor)):
            yield from _iter_scope_stmts(stmt.body)
            yield from _iter_scope_stmts(stmt.orelse)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            yield from _iter_scope_stmts(stmt.body)
        elif isinstance(stmt, ast.Try) or (
            hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)
        ):
            yield from _iter_scope_stmts(stmt.body)
            for handler in stmt.handlers:
                yield from _iter_scope_stmts(handler.body)
            yield from _iter_scope_stmts(stmt.orelse)
            yield from _iter_scope_stmts(stmt.finalbody)
        elif isinstance(stmt, ast.Match):
            for case in stmt.cases:
                yield from _iter_scope_stmts(case.body)


def _apply_mapping_mutation(
    stmt: ast.stmt,
    tracked: dict[str, tuple[int, dict[str, str | None]]],
) -> None:
    if isinstance(stmt, ast.Assign):
        for tgt in stmt.targets:
            if isinstance(tgt, ast.Subscript):
                mapping = _mapping_key(tgt.value)
                entry = tracked.get(mapping) if mapping is not None else None
                key_name = _ignore_dotenv_key_name(tgt.slice)
                if entry is not None and key_name is not None:
                    entry[1][key_name] = _const_str_or_none(stmt.value)
    elif isinstance(stmt, ast.Delete):
        for tgt in stmt.targets:
            if isinstance(tgt, ast.Subscript):
                mapping = _mapping_key(tgt.value)
                entry = tracked.get(mapping) if mapping is not None else None
                key_name = _ignore_dotenv_key_name(tgt.slice)
                if entry is not None and key_name is not None:
                    entry[1].pop(key_name, None)
    elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        call = stmt.value
        if isinstance(call.func, ast.Attribute):
            mapping = _mapping_key(call.func.value)
            entry = tracked.get(mapping) if mapping is not None else None
            if entry is None:
                return
            if call.func.attr == "setdefault" and len(call.args) >= 2:
                key_name = _ignore_dotenv_key_name(call.args[0])
                if key_name is not None and key_name not in entry[1]:
                    entry[1][key_name] = _const_str_or_none(call.args[1])
            elif call.func.attr == "update":
                if call.args and isinstance(call.args[0], ast.Dict):
                    entry[1].update(_extract_literal_mapping_ignore_dotenv(call.args[0]))
                for kw in call.keywords:
                    if kw.arg is None:
                        entry[1].update(_extract_literal_mapping_ignore_dotenv(kw.value))
                    elif kw.arg in _IGNORE_DOTENV_KEYS:
                        entry[1][kw.arg] = _const_str_or_none(kw.value)
            elif call.func.attr == "pop" and call.args:
                key_name = _ignore_dotenv_key_name(call.args[0])
                if key_name is not None:
                    entry[1].pop(key_name, None)


def _find_missing_ignore_dotenv_scrubs(source: str, relpath: str) -> list[str]:
    allowlist = {
        ("tests/test_env_vars.py", "_clean_env"),
        ("tests/test_audit_storage_proxy.py", "test_ignore_dotenv_isolates_tests_and_subprocesses"),
        (
            "tests/test_audit_storage_proxy.py",
            "test_root_conftest_overrides_ignore_dotenv_zero_and_scrubs_inherited_storage_env",
        ),
    }
    tree = ast.parse(source, filename=relpath)
    hits: list[str] = []

    def check_scope(name: str, stmts: list[ast.stmt]) -> None:
        if (relpath, name) in allowlist:
            return
        tracked: dict[str, tuple[int, dict[str, str | None]]] = {}
        inline_failures: list[int] = []
        launch_failures: list[int] = []
        owned_scrub_ids: set[int] = set()
        used_in_env_kw: set[str] = set()
        escaped_vars: set[str] = set()
        checked_env_name_ids: set[int] = set()

        for stmt in _iter_scope_stmts(stmts):
            if isinstance(stmt, ast.For):
                target_var = _for_loop_scrub_target(stmt, source)
                if target_var is not None:
                    # Reset any prior value: setting IGNORE_DOTENV before scrubbing is wiped out.
                    tracked[target_var] = (stmt.lineno, {})
                    continue

            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
            ):
                var_name = stmt.targets[0].id
                val = stmt.value
                if _is_prefix_scrub_dictcomp(val, source):
                    owned_scrub_ids.add(id(val))
                    tracked[var_name] = (val.lineno, {})
                    continue
                if isinstance(val, ast.Dict):
                    unpacked_scrubs = [
                        v
                        for k, v in zip(val.keys, val.values, strict=True)
                        if k is None and _is_prefix_scrub_dictcomp(v, source)
                    ]
                    if unpacked_scrubs:
                        owned_scrub_ids.add(id(val))
                        for u in unpacked_scrubs:
                            owned_scrub_ids.add(id(u))
                        tracked[var_name] = (val.lineno, _extract_dict_ignore_dotenv(val))
                        continue

            # Track mutations on already-scrubbed named mappings.
            _apply_mapping_mutation(stmt, tracked)
            checked_env_name_ids.update(_mutation_receiver_ids(stmt, tracked))

            # Check inline/anonymous scrubs inside this statement's own expressions only
            # (compound bodies are yielded separately by _iter_scope_stmts; never enter defs).
            if isinstance(
                stmt,
                (
                    ast.If,
                    ast.While,
                    ast.For,
                    ast.AsyncFor,
                    ast.With,
                    ast.AsyncWith,
                    ast.Try,
                    ast.Match,
                ),
            ) or (hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)):
                roots: list[ast.AST] = []
                for field, child in ast.iter_fields(stmt):
                    if field in {"body", "orelse", "finalbody", "handlers", "cases"}:
                        continue
                    if isinstance(child, ast.AST):
                        roots.append(child)
                    elif isinstance(child, list):
                        roots.extend(item for item in child if isinstance(item, ast.AST))
            else:
                roots = list(ast.iter_child_nodes(stmt))
            queue: list[ast.AST] = roots
            while queue:
                cur = queue.pop(0)
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if id(cur) in owned_scrub_ids:
                    continue
                if isinstance(cur, ast.Dict):
                    unpacked_scrubs = [
                        v
                        for k, v in zip(cur.keys, cur.values, strict=True)
                        if k is None and _is_prefix_scrub_dictcomp(v, source)
                    ]
                    if unpacked_scrubs:
                        for u in unpacked_scrubs:
                            owned_scrub_ids.add(id(u))
                        if not _has_effective_ignore_dotenv(_extract_dict_ignore_dotenv(cur)):
                            inline_failures.append(cur.lineno)
                        continue
                if isinstance(cur, ast.Call):
                    env_kws = [kw for kw in cur.keywords if kw.arg == "env"]
                    if env_kws:
                        for kw in env_kws:
                            consumed: list[ast.Name] = []
                            env_state = _eval_env_expr_state(kw.value, tracked, consumed)
                            if env_state is not None:
                                for name_node in consumed:
                                    checked_env_name_ids.add(id(name_node))
                                    used_in_env_kw.add(name_node.id)
                            if (
                                env_state is not None
                                and not _has_effective_ignore_dotenv(env_state)
                            ) or (
                                isinstance(kw.value, ast.Constant)
                                and kw.value.value is None
                                and _is_subprocess_spawn(cur)
                                and "os.environ" in tracked
                                and not _has_effective_ignore_dotenv(tracked["os.environ"][1])
                            ):
                                launch_failures.append(cur.lineno)
                    elif (
                        _is_subprocess_spawn(cur)
                        and "os.environ" in tracked
                        and not _has_effective_ignore_dotenv(tracked["os.environ"][1])
                    ):
                        launch_failures.append(cur.lineno)
                if (
                    isinstance(cur, ast.Name)
                    and isinstance(cur.ctx, ast.Load)
                    and cur.id in tracked
                    and id(cur) not in checked_env_name_ids
                ):
                    escaped_vars.add(cur.id)
                if _is_prefix_scrub_dictcomp(cur, source):
                    inline_failures.append(cur.lineno)
                    continue
                queue.extend(ast.iter_child_nodes(cur))

        bad_lines = [*inline_failures, *launch_failures]
        for var_name, (lineno, state) in tracked.items():
            if (
                var_name != "os.environ"
                and var_name in used_in_env_kw
                and var_name not in escaped_vars
            ):
                continue
            if not _has_effective_ignore_dotenv(state):
                bad_lines.append(lineno)
        for lineno in sorted(set(bad_lines)):
            hits.append(f"{relpath}:{lineno} ({name})")

    check_scope("<module>", tree.body)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            check_scope(node.name, node.body)
    return hits


def test_runtime_has_no_direct_foxprofile_env_access():
    # Self-check positional, keyword, f-string, concat, subscript, and membership variants.
    for snippet in (
        'import os\nx = os.getenv("FOXPROFILE_X")\n',
        'import os\nx = os.getenv(key="FOXPROFILE_DATA_DIR")\n',
        'import os\nx = os.getenv(f"FOXPROFILE_{key}", default)\n',
        'import os\nx = os.environ.get(key="FOXPROFILE_X")\n',
        'import os\nx = os.environ[f"FOXPROFILE_{key}"]\n',
        'import os\nx = os.environ["FOXPROFILE_" + key]\n',
        'from os import getenv\nx = getenv("FOXPROFILE_X")\n',
        'x = "FOXPROFILE_X" in env\n',
    ):
        assert _find_direct_foxprofile_env_access(snippet, "t.py"), snippet
    assert not _find_direct_foxprofile_env_access(
        'from src.core.env import env_get\nenv_get("X")\n', "t.py"
    )

    violations: list[str] = []
    for base in (REPO_ROOT / "src", REPO_ROOT / "chrome_engine"):
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel == "src/core/env.py" or rel.startswith(
                ("chrome_engine/tests/", "chrome_engine/e2e/")
            ):
                continue
            violations.extend(
                _find_direct_foxprofile_env_access(path.read_text(encoding="utf-8"), rel)
            )
    assert violations == [], f"Use src.core.env helpers instead of direct reads: {violations}"


def test_prefix_scrubbing_subprocesses_restore_ignore_dotenv():
    cases_flagged = [
        (
            "bad",
            "import os\n"
            "def bad():\n"
            "    env = {k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}\n"
            "    return env\n",
            ["synthetic.py:3 (bad)"],
        ),
        (
            "bad_pop",
            "import os\n"
            "def bad_pop():\n"
            "    env = {k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}\n"
            "    env.pop('RONCPROFILE_IGNORE_DOTENV', None)\n"
            "    return env\n",
            ["synthetic.py:3 (bad_pop)"],
        ),
        (
            "bad_nested",
            "import os\n"
            "def bad_nested():\n"
            "    env = {k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}\n"
            "    if True:\n"
            "        def inner():\n"
            "            env['RONCPROFILE_IGNORE_DOTENV'] = '1'\n"
            "        return inner\n",
            ["synthetic.py:3 (bad_nested)"],
        ),
        (
            "bad_zero",
            "import os\n"
            "def bad_zero():\n"
            "    env = {k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}\n"
            "    env['FOXPROFILE_IGNORE_DOTENV'] = '0'\n"
            "    return env\n",
            ["synthetic.py:3 (bad_zero)"],
        ),
        (
            "bad_blank",
            "import os\n"
            "def bad_blank():\n"
            "    env = {k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}\n"
            "    env['FOXPROFILE_IGNORE_DOTENV'] = ''\n"
            "    return env\n",
            ["synthetic.py:3 (bad_blank)"],
        ),
        (
            "bad_inline_zero",
            "import os\n"
            "def bad_inline_zero():\n"
            "    env = {**{k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}, 'FOXPROFILE_IGNORE_DOTENV': '0'}\n"
            "    return env\n",
            ["synthetic.py:3 (bad_inline_zero)"],
        ),
        (
            "bad_primary_zero_beats_legacy",
            "import os\n"
            "def bad_primary_zero_beats_legacy():\n"
            "    env = {**{k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}, 'FOXPROFILE_IGNORE_DOTENV': '1', 'RONCPROFILE_IGNORE_DOTENV': '0'}\n"
            "    return env\n",
            ["synthetic.py:3 (bad_primary_zero_beats_legacy)"],
        ),
        (
            "bad_other_mapping",
            "import os\n"
            "def bad_other_mapping():\n"
            "    other = {}\n"
            "    env = {k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}\n"
            "    other['RONCPROFILE_IGNORE_DOTENV'] = '1'\n"
            "    return env\n",
            ["synthetic.py:4 (bad_other_mapping)"],
        ),
        (
            "bad_set_before_scrub",
            "import os\n"
            "def bad_set_before_scrub():\n"
            "    env = dict(os.environ)\n"
            "    env['RONCPROFILE_IGNORE_DOTENV'] = '1'\n"
            "    for k in list(env):\n"
            "        if k.startswith(('RONCPROFILE_', 'FOXPROFILE_')):\n"
            "            env.pop(k, None)\n"
            "    return env\n",
            ["synthetic.py:5 (bad_set_before_scrub)"],
        ),
        (
            "bad_os_environ_loop_missing",
            "import os\n"
            "def bad_os_environ_loop_missing():\n"
            "    for k in list(os.environ):\n"
            "        if k.startswith(('RONCPROFILE_', 'FOXPROFILE_')):\n"
            "            os.environ.pop(k, None)\n",
            ["synthetic.py:3 (bad_os_environ_loop_missing)"],
        ),
        (
            "bad_os_environ_loop_zero",
            "import os\n"
            "def bad_os_environ_loop_zero():\n"
            "    for k in list(os.environ):\n"
            "        if k.startswith(('RONCPROFILE_', 'FOXPROFILE_')):\n"
            "            os.environ.pop(k, None)\n"
            "    os.environ['RONCPROFILE_IGNORE_DOTENV'] = '0'\n",
            ["synthetic.py:3 (bad_os_environ_loop_zero)"],
        ),
        (
            "bad_set_after_launch_comp",
            "import os, subprocess\n"
            "def bad_set_after_launch_comp():\n"
            "    env = {**{k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}}\n"
            "    workers = [subprocess.Popen(['x'], env=env) for _ in range(2)]\n"
            "    env['FOXPROFILE_IGNORE_DOTENV'] = '1'\n"
            "    return workers\n",
            ["synthetic.py:4 (bad_set_after_launch_comp)"],
        ),
        (
            "bad_unpacked_literal_override",
            "import os, subprocess\n"
            "def bad_unpacked_literal_override():\n"
            "    env = {**{k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}, 'FOXPROFILE_IGNORE_DOTENV': '1'}\n"
            "    return subprocess.Popen(['x'], env={**env, **{'RONCPROFILE_IGNORE_DOTENV': '0'}})\n",
            ["synthetic.py:4 (bad_unpacked_literal_override)"],
        ),
        (
            "bad_dict_unpacked_literal_override",
            "import os, subprocess\n"
            "def bad_dict_unpacked_literal_override():\n"
            "    env = {**{k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}, 'FOXPROFILE_IGNORE_DOTENV': '1'}\n"
            "    return subprocess.Popen(['x'], env=dict(env, **{'RONCPROFILE_IGNORE_DOTENV': '0'}))\n",
            ["synthetic.py:4 (bad_dict_unpacked_literal_override)"],
        ),
        (
            "bad_first_launch_then_guarded_derived",
            "import os, subprocess\n"
            "def bad_first_launch_then_guarded_derived():\n"
            "    env = {**{k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}}\n"
            "    subprocess.Popen(['x'], env={**env, **{'RONCPROFILE_IGNORE_DOTENV': '0'}})\n"
            "    subprocess.Popen(['y'], env={**env, 'RONCPROFILE_IGNORE_DOTENV': '1'})\n",
            ["synthetic.py:4 (bad_first_launch_then_guarded_derived)"],
        ),
        (
            "bad_derived_launch_plus_return",
            "import os, subprocess\n"
            "def bad_derived_launch_plus_return():\n"
            "    env = {**{k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}}\n"
            "    subprocess.Popen(['x'], env={**env, 'RONCPROFILE_IGNORE_DOTENV': '1'})\n"
            "    return env\n",
            ["synthetic.py:3 (bad_derived_launch_plus_return)"],
        ),
    ]
    for label, snippet, expected in cases_flagged:
        assert _find_missing_ignore_dotenv_scrubs(snippet, "synthetic.py") == expected, label

    cases_ok = [
        (
            "good_assign",
            "import os\n"
            "def good():\n"
            "    env = {k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}\n"
            "    env['RONCPROFILE_IGNORE_DOTENV'] = '1'\n"
            "    return env\n",
        ),
        (
            "good_update",
            "import os\n"
            "def good_update():\n"
            "    env = {k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}\n"
            "    env.update({'RONCPROFILE_IGNORE_DOTENV': '1'})\n"
            "    return env\n",
        ),
        (
            "good_inline",
            "import os\n"
            "def good_inline():\n"
            "    env = {**{k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}, 'FOXPROFILE_IGNORE_DOTENV': '1'}\n"
            "    return env\n",
        ),
        (
            "good_os_environ_loop",
            "import os\n"
            "def good_os_environ_loop():\n"
            "    for k in list(os.environ):\n"
            "        if k.startswith(('RONCPROFILE_', 'FOXPROFILE_')):\n"
            "            os.environ.pop(k, None)\n"
            "    os.environ['RONCPROFILE_IGNORE_DOTENV'] = '1'\n",
        ),
        (
            "good_set_before_launch_comp",
            "import os, subprocess\n"
            "def good_set_before_launch_comp():\n"
            "    env = {**{k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}}\n"
            "    env['FOXPROFILE_IGNORE_DOTENV'] = '1'\n"
            "    workers = [subprocess.Popen(['x'], env=env) for _ in range(2)]\n"
            "    return workers\n",
        ),
        (
            "good_base_used_only_for_guarded_derived_launches",
            "import os, subprocess\n"
            "def good_base_used_only_for_guarded_derived_launches():\n"
            "    env = {**{k: v for k, v in os.environ.items() if not k.startswith(('RONCPROFILE_', 'FOXPROFILE_'))}}\n"
            "    env['PYTHONPATH'] = '/x'\n"
            "    workers = [subprocess.Popen(['x'], env={**env, 'RONCPROFILE_IGNORE_DOTENV': '1'}) for _ in range(2)]\n"
            "    other = subprocess.Popen(['y'], env=dict(env, **{'RONCPROFILE_IGNORE_DOTENV': '1'}))\n"
            "    return workers, other\n",
        ),
    ]
    for label, snippet in cases_ok:
        assert _find_missing_ignore_dotenv_scrubs(snippet, "synthetic.py") == [], label

    violations: list[str] = []
    for base in (REPO_ROOT / "tests", REPO_ROOT / "chrome_engine" / "tests", REPO_ROOT / "scripts"):
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            violations.extend(
                _find_missing_ignore_dotenv_scrubs(path.read_text(encoding="utf-8"), rel)
            )
    assert violations == [], (
        f"Restore RONCPROFILE_IGNORE_DOTENV='1' after prefix-scrubbing os.environ: {violations}"
    )
