import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from src.api import auth

TOKEN = "t" * 32


def _client(monkeypatch, token):
    monkeypatch.setattr(auth, "API_TOKEN", token)
    app = FastAPI()

    @app.get("/secret", dependencies=[Depends(auth.require_token)])
    def secret():
        return {"ok": True}

    return TestClient(app)


def test_no_token_configured_allows_requests(monkeypatch):
    assert _client(monkeypatch, "").get("/secret").status_code == 200


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 401),
        ({"Authorization": "Bearer wrong"}, 401),
        ({"Authorization": f"Bearer {TOKEN}"}, 200),
        ({"Authorization": f"bearer {TOKEN}"}, 200),
        ({"X-API-Key": TOKEN}, 200),
        ({"X-API-Key": "wrong"}, 401),
    ],
)
def test_token_required(monkeypatch, headers, status):
    assert _client(monkeypatch, TOKEN).get("/secret", headers=headers).status_code == status


@pytest.mark.parametrize(
    "configured",
    [TOKEN, "mật-khẩu-đủ-dài-cho-api-token-0123", "token-kết-thúc-bằng-chữ-à"],
)
def test_non_ascii_tokens_are_compared_instead_of_crashing(monkeypatch, configured):
    client = _client(monkeypatch, configured)
    wrong = {"Authorization": "Bearer sai-mật-khẩu".encode()}
    assert client.get("/secret", headers=wrong).status_code == 401
    assert client.get("/secret", headers={"X-API-Key": configured.encode()}).status_code == 200
    bearer = {"Authorization": f"Bearer {configured}".encode()}
    assert client.get("/secret", headers=bearer).status_code == 200


def test_token_sent_as_latin1_by_browsers_is_accepted(monkeypatch):
    configured = "café-token-du-dai-0123456789"
    client = _client(monkeypatch, configured)
    sent = {"Authorization": f"Bearer {configured}".encode("latin-1")}
    assert client.get("/secret", headers=sent).status_code == 200


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", ""])
def test_loopback_without_token_is_allowed(host):
    auth.check_bind_safety(host, "")


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "::", "my-vps.example.com"])
def test_public_bind_without_token_refused(host):
    with pytest.raises(SystemExit):
        auth.check_bind_safety(host, "")


def test_short_token_refused():
    with pytest.raises(SystemExit):
        auth.check_bind_safety("0.0.0.0", "short")
    auth.check_bind_safety("0.0.0.0", TOKEN)


def test_mcp_server_registers_expected_tools():
    import asyncio

    from src.mcp_server.server import mcp

    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert {
        "list_profiles",
        "launch_profile",
        "browser_navigate",
        "browser_snapshot",
        "browser_click",
        "browser_screenshot",
    } <= names
    assert "delete_profile" not in names  # deliberately not exposed to agents


def test_mcp_tool_reports_api_error_text_to_agent(monkeypatch):
    import asyncio

    from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

    from src.mcp_server import server

    monkeypatch.setattr(server, "BASE_URL", "http://127.0.0.1:1")
    with pytest.raises(ToolError) as caught:
        asyncio.run(server.mcp.call_tool("list_profiles", {}))
    # mcp 2.x replaces the text of an unexpected exception with a bare
    # "Error executing tool"; the API's own message has to reach the agent.
    assert not isinstance(caught.value, UnexpectedToolError)
    assert "Cannot reach RonC Profile" in str(caught.value)


def _guarded_client():
    from src.api.guard import LocalOnlyGuard

    app = FastAPI()
    app.add_middleware(LocalOnlyGuard)

    @app.post("/launch")
    def launch():
        return {"ok": True}

    return TestClient(app)


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Host": "127.0.0.1:8000"}, 200),
        ({"Host": "localhost:8000"}, 200),
        ({"Host": "[::1]:8000"}, 200),
        ({"Host": "127.0.0.1:8000", "Origin": "http://127.0.0.1:8000"}, 200),
        ({"Host": "evil.example.com:8000"}, 403),  # DNS rebinding
        ({"Host": "127.0.0.1.evil.com"}, 403),
        ({"Host": "127.0.0.1:8000", "Origin": "https://evil.example.com"}, 403),  # CSRF
        ({"Host": "127.0.0.1:8000", "Origin": "http://["}, 403),  # unparsable Origin
        ({"Host": "127.0.0.1:8000", "Origin": "null"}, 403),  # sandboxed iframe / file page
    ],
)
def test_local_only_guard(headers, status):
    assert _guarded_client().post("/launch", headers=headers).status_code == status


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_mcp_client_reaches_loopback_api_without_the_env_proxy(monkeypatch, host):
    import http.server
    import threading

    from src.mcp_server import server

    class Api(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"profiles": [], "total": 0}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    api = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    # A dead proxy: any request routed through it fails.
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    # urlopen caches its opener, with the proxies read when it was first used.
    monkeypatch.setattr(server.urllib.request, "_opener", None)
    monkeypatch.setattr(server, "BASE_URL", f"http://{host}:{api.server_port}/api/v1")
    try:
        assert server._request("GET", "/profiles") == {"profiles": [], "total": 0}
    finally:
        api.shutdown()
        api.server_close()


@pytest.mark.parametrize(
    ("url", "loopback"),
    [
        ("http://127.0.0.1:8000/api/v1", True),
        ("http://LOCALHOST:8000/api/v1", True),
        ("http://[::1]:8000/api/v1", True),
        ("http://192.0.2.10:8000/api/v1", False),
        ("https://localhost.example.test/api/v1", False),
    ],
)
def test_mcp_client_only_bypasses_the_proxy_for_loopback(url, loopback):
    from src.mcp_server import server

    assert server._is_loopback(url) is loopback
