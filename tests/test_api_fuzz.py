"""Fuzz every mutating REST route with hostile input: none may answer HTTP 500.

Routes and request bodies are read from the OpenAPI schema, so a new
POST/PATCH/DELETE route is fuzzed without touching this file.
"""

from __future__ import annotations

import base64
import contextlib
import io
import itertools
import json
import socket
import unicodedata
import zipfile
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from src.api import auth
from src.api.app import create_app
from src.core import config
from src.core.container import Container
from src.services.browser import chrome_prefetch, cookies
from src.services.profile import manager

MUTATING = ("post", "patch", "delete", "put")
TOKEN = "fuzz-token-0123456789-abcdefghij"

LONE_SURROGATE = "\ud800"
NFC = unicodedata.normalize("NFC", "Tiếng Việt é")
NFD = unicodedata.normalize("NFD", "Tiếng Việt é")
LONG = "A" * 300_000

STRINGS = [
    "",
    " ",
    LONE_SURROGATE,
    "ok" + LONE_SURROGATE + "\udfff",
    NFC,
    NFD,
    "../../../etc/passwd",
    "..\\..\\windows\\system32",
    "/etc/passwd",
    "a/b",
    "nul\x00byte",
    "line\r\nbreak",
    "CON",
    "😀\u202e\ufeff",
    "%2e%2e%2f%00",
    "'; DROP TABLE profiles; --",
    LONG,
]
WRONG_TYPES: list[Any] = [
    None,
    0,
    -1,
    10**400,
    1.5,
    True,
    [],
    {},
    [LONE_SURROGATE],
    {LONE_SURROGATE: LONE_SURROGATE},
    [[[[[[]]]]]],
    [None, 1, "x", {"a": [LONE_SURROGATE]}],
]
RAW_BODIES = [
    b"",
    b"null",
    b"[]",
    b'"text"',
    b"123",
    b"{",
    b"\xff\xfe\x00",
    b'{"a": NaN}',
    b'{"a": 1e999}',
    b'{"name": "a", "name": "b"}',
    b"[" * 3000 + b"]" * 3000,
    b'{"name": "\\ud800"}',
]
# surrogatepass sends the lone surrogate as its raw (invalid UTF-8) bytes, %ED%A0%80.
# The HTTP client refuses a URL over 65536 characters before it is sent.
PATH_VALUES = [quote(s[:60_000], safe="", errors="surrogatepass") for s in STRINGS if s] + [
    "%FF%FE",
    "..%2F..%2Fetc%2Fpasswd",
    "%252e%252e",
    "-1",
    "1.5",
    "99999999999999999999999",
]
HEADERS = [
    {"X-Fuzz": "é".encode()},
    {"X-Fuzz": b"\xff\xfe"},
    {"Authorization": "Bearer mật-khẩu".encode()},
    {"Authorization": b"Bearer \xff\xfe"},
    {"X-API-Key": "khóa-😀".encode()},
    {"Content-Type": b"application/json; charset=\xff"},
    {"Content-Type": "văn-bản/json".encode()},
    {"Accept-Language": "vi-VN,é;q=0.9".encode()},
    {"Origin": "http://ví-dụ.test".encode()},
    {"User-Agent": b"\x80\x81" * 2000},
]


def _extension_zip() -> str:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "manifest.json", json.dumps({"manifest_version": 3, "name": "Fuzz", "version": "1.0"})
        )
    return base64.b64encode(buffer.getvalue()).decode()


class Api:
    """A test client on an isolated store, with seed records for the routes to act on."""

    def __init__(self, token: str = "") -> None:
        self.container = Container()
        self.auth = {"Authorization": f"Bearer {token}"} if token else {}
        self.client = TestClient(
            create_app(self.container),
            client=("127.0.0.1", 50000),
            base_url="http://127.0.0.1",
            raise_server_exceptions=False,
            headers=self.auth,
        )
        self.operations = [
            (method.upper(), path, operation)
            for path, methods in self.client.app.openapi()["paths"].items()
            for method, operation in methods.items()
            if method in MUTATING
        ]
        self.schemas = self.client.app.openapi().get("components", {}).get("schemas", {})
        self.ids: dict[str, str] = {}
        self._serial = itertools.count()

    def seed(self) -> None:
        """(Re)create what a previous request may have deleted."""
        c = self.client
        if c.get("/api/v1/profiles/seed").status_code == 404:
            assert c.post("/api/v1/profiles", json={"name": "seed"}).status_code == 201
        if not c.get("/api/v1/proxy/pool").json()["proxies"]:
            c.post("/api/v1/proxy/pool/bulk", json={"text": "192.0.2.10:8080"})
        self.ids["proxy_id"] = c.get("/api/v1/proxy/pool").json()["proxies"][0]["id"]
        tasks = c.get("/api/v1/warming/tasks").json()["tasks"]
        if not tasks:
            created = c.post(
                "/api/v1/warming/tasks",
                json={"name": "seed", "profile_names": ["seed"], "enabled": False},
            )
            assert created.status_code == 201, created.text
            tasks = [created.json()]
        self.ids["task_id"] = tasks[0]["id"]
        extensions = c.get("/api/v1/extensions").json()["extensions"]
        if not extensions:
            created = c.post(
                "/api/v1/extensions/upload",
                json={"filename": "fuzz.zip", "zip_base64": _extension_zip()},
            )
            assert created.status_code == 201, created.text
            extensions = [created.json()]
        self.ids["ext_id"] = extensions[0]["id"]
        vc = self.container.vault_coordinator
        if vc.is_paired_on_disk():
            import os

            for p in (config.SECRETS_VAULT_FILE, vc.marker_path, vc.journal_path):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(p)
            vc.lock_all()
            self.container.secrets_vault._last_store_key = None
        totp_status = c.get("/api/v1/totp/status").json()
        if totp_status.get("encrypted") or totp_status.get("locked"):
            vault_path = config.TOTP_VAULT_FILE
            with contextlib.suppress(FileNotFoundError):
                import os

                os.unlink(vault_path)
            self.container.totp_vault.reload()
        totp_entries = c.get("/api/v1/totp/entries").json()["entries"]
        if not totp_entries:
            created = c.post(
                "/api/v1/totp/entries",
                json={
                    "secret": "JBSWY3DPEHPK3PXP",
                    "issuer": "seed",
                    "account": "seed@example.test",
                },
            )
            assert created.status_code == 201, created.text
            totp_entries = [created.json()]
        self.ids["entry_id"] = totp_entries[0]["id"]
        self.ids.setdefault("item_id", "seed-item")
        self.ids.setdefault("vault_id", "seed-vault")
        self.ids.setdefault("tunnel_id", "wg_0123456789")

    def url(self, path: str, **overrides: str) -> str:
        values = {"name": "seed", "index": "0", **self.ids, **overrides}
        for key, value in values.items():
            path = path.replace("{" + key + "}", value)
        assert "{" not in path, f"unknown path parameter in {path}"
        return path

    def _resolve(self, schema: dict[str, Any]) -> dict[str, Any]:
        while "$ref" in schema:
            schema = self.schemas[schema["$ref"].rsplit("/", 1)[1]]
        for key in ("anyOf", "oneOf"):
            if key in schema:
                return self._resolve(
                    next(s for s in schema[key] if s.get("type") != "null") or schema[key][0]
                )
        return schema

    def _example(self, schema: dict[str, Any], name: str = "") -> Any:
        schema = self._resolve(schema)
        if "enum" in schema:
            return schema["enum"][0]
        kind = schema.get("type")
        if kind == "object":
            return {
                key: self._example(sub, key) for key, sub in schema.get("properties", {}).items()
            }
        if kind == "array":
            return [self._example(schema.get("items", {}), name)]
        if kind == "boolean":
            return False
        if kind in ("integer", "number"):
            return schema.get("minimum", 1)
        if name in ("profile_names", "assigned_profiles"):
            return "seed"
        return f"fuzz{next(self._serial)}"

    def body(self, operation: dict[str, Any]) -> dict[str, Any] | None:
        content = operation.get("requestBody", {}).get("content", {})
        if "application/json" not in content:
            return None
        return self._example(content["application/json"]["schema"])

    def send(self, method: str, url: str, payload: Any = None, **kwargs: Any):
        if isinstance(payload, bytes):
            kwargs["content"] = payload
        elif payload is not None:
            # ensure_ascii keeps a lone surrogate as a "\ud800" escape: valid JSON on the wire.
            kwargs["content"] = json.dumps(payload).encode("ascii")
        kwargs.setdefault("headers", {"Content-Type": "application/json"})
        return self.client.request(method, url, **kwargs)


@pytest.fixture
def make_api(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(manager, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(config, "PROXY_POOL_FILE", str(tmp_path / "proxies.json"))
    monkeypatch.setattr(config, "WARMING_FILE", str(tmp_path / "warming.json"))
    monkeypatch.setattr(config, "EXTENSIONS_FILE", str(tmp_path / "extensions.json"))
    monkeypatch.setattr(config, "EXTENSIONS_DIR", str(tmp_path / "extensions"))
    monkeypatch.setattr(config, "TOTP_VAULT_FILE", str(tmp_path / "totp_vault.json"))
    monkeypatch.setattr(config, "SECRETS_VAULT_FILE", str(tmp_path / "secrets_vault.json"))
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "core-staging"))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(tmp_path / "core-backups"))
    monkeypatch.setattr(chrome_prefetch, "start", lambda log=None: False)

    # The routes run for real, but nothing may leave the machine or start a browser.
    def no_network(*_args, **_kwargs):
        raise OSError("network disabled in fuzz tests")

    real_connect = socket.socket.connect

    def loopback_only(sock, address):
        # The Windows event loop builds its self-pipe from a loopback socket pair.
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1"):
            no_network()
        return real_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_only)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)

    def no_cookie_tool(*_args, **_kwargs):
        raise cookies.CookieError("cookie tool disabled in fuzz tests")

    monkeypatch.setattr(cookies, "_call_tool", no_cookie_tool)

    with contextlib.ExitStack() as stack:

        def build(token: str = "") -> Api:
            monkeypatch.setattr(auth, "API_TOKEN", token)
            api = Api(token)
            monkeypatch.setattr(
                api.container.browser_launcher, "start_thread", lambda *a, **k: False
            )
            # Reuse one portal/event loop per test instead of spawning one per fuzzed request.
            stack.enter_context(api.client)
            api.seed()
            return api

        yield build


def _is_unexpected_5xx(path: str, status_code: int) -> bool:
    # 501 is the intentional capability response when no local QR decoder is installed on CI.
    # 502 on tunnel binary install is expected because fuzz tests block outbound network calls.
    if status_code == 501 and path == "/api/v1/totp/decode-qr":
        return False
    if status_code == 502 and path == "/api/v1/tunnels/binaries/install":
        return False
    return status_code >= 500


def _report(failures: list[str]) -> str:
    return f"{len(failures)} request(s) answered HTTP 5xx:\n" + "\n".join(failures[:40])


def _short(value: Any) -> str:
    text = ascii(value)
    return text if len(text) <= 60 else text[:57] + "..."


def test_every_router_is_fuzzed(make_api):
    paths = {path for _, path, _ in make_api().operations}
    for prefix in (
        "profiles",
        "browser",
        "proxy",
        "tunnels",
        "extensions",
        "warming",
        "cores",
        "totp",
        "vault",
    ):
        assert any(p.startswith(f"/api/v1/{prefix}") for p in paths), prefix


def test_hostile_path_parameters_never_return_500(make_api):
    api = make_api()
    failures = []
    for method, path, operation in api.operations:
        params = [p["name"] for p in operation.get("parameters", []) if p["in"] == "path"]
        for param, value in itertools.product(params, PATH_VALUES):
            api.seed()
            response = api.send(method, api.url(path, **{param: value}), api.body(operation))
            if _is_unexpected_5xx(path, response.status_code):
                failures.append(f"{response.status_code} {method} {path} {param}={_short(value)}")
    assert not failures, _report(failures)


def test_hostile_strings_in_every_body_field_never_return_500(make_api):
    api = make_api()
    failures = []
    for method, path, operation in api.operations:
        base = api.body(operation)
        if not base:
            continue
        for field, value in itertools.product(base, STRINGS):
            api.seed()
            current = base[field]
            mutated = [value] if isinstance(current, list) else value
            response = api.send(method, api.url(path), {**api.body(operation), field: mutated})
            if _is_unexpected_5xx(path, response.status_code):
                failures.append(f"{response.status_code} {method} {path} {field}={_short(value)}")
    assert not failures, _report(failures)


def test_wrong_json_types_never_return_500(make_api):
    api = make_api()
    failures = []
    for method, path, operation in api.operations:
        base = api.body(operation)
        if base is None:
            continue
        cases: list[tuple[str, Any]] = [(f"body={_short(raw)}", raw) for raw in RAW_BODIES]
        cases += [(f"body={_short(value)}", value) for value in WRONG_TYPES]
        cases += [
            (f"{field}={_short(value)}", {**base, field: value})
            for field, value in itertools.product(base, WRONG_TYPES)
        ]
        cases.append(("extra field", {**base, LONE_SURROGATE: LONE_SURROGATE, "__proto__": {}}))
        for label, payload in cases:
            api.seed()
            response = api.send(method, api.url(path), payload)
            if _is_unexpected_5xx(path, response.status_code):
                failures.append(f"{response.status_code} {method} {path} {label}")
    assert not failures, _report(failures)


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("POST", "/api/v1/warming/tasks", {"name": LONE_SURROGATE, "profile_names": ["seed"]}),
        (
            "POST",
            "/api/v1/warming/tasks",
            {"name": "w", "profile_names": ["seed"], "custom_urls": [LONE_SURROGATE]},
        ),
        ("POST", "/api/v1/proxy/check", {"proxy": LONE_SURROGATE}),
        ("POST", "/api/v1/proxy/geo-check", {"locale": LONE_SURROGATE}),
        ("POST", "/api/v1/proxy/pool/bulk", {"text": "192.0.2.10:8080", "default_label": "\udfff"}),
        ("POST", "/api/v1/proxy/pool/bulk", {"text": LONE_SURROGATE}),
        ("POST", "/api/v1/proxy/pool/assign", {"profile_names": [LONE_SURROGATE]}),
        ("POST", "/api/v1/extensions/upload", {"filename": LONE_SURROGATE, "zip_base64": "QQ=="}),
        ("PATCH", "/api/v1/extensions/{ext_id}", {"profile_names": [LONE_SURROGATE]}),
        ("PATCH", "/api/v1/extensions/{ext_id}", {"pin_mode": LONE_SURROGATE}),
        (
            "POST",
            "/api/v1/totp/entries",
            {"secret": "JBSWY3DPEHPK3PXP", "issuer": LONE_SURROGATE},
        ),
        ("POST", "/api/v1/totp/import", {"text": LONE_SURROGATE}),
        ("POST", "/api/v1/totp/password", {"new_password": LONE_SURROGATE + "abcdef"}),
        ("POST", "/api/v1/vault/setup", {"master_password": LONE_SURROGATE + "12345678"}),
        ("POST", "/api/v1/vault/unlock", {"password": LONE_SURROGATE + "12345678"}),
        (
            "POST",
            "/api/v1/vault/import",
            {"format": "env", "text": "KEY=" + LONE_SURROGATE},
        ),
        ("POST", "/api/v1/profiles/parse-account", {"text": LONE_SURROGATE}),
    ],
)
def test_lone_surrogate_is_rejected_before_it_is_stored(make_api, method, path, payload):
    api = make_api()
    response = api.send(method, api.url(path), payload)
    # 422 when pydantic refuses the string itself (length-constrained fields), 400 from the route.
    assert response.status_code in (400, 422), response.text
    if response.status_code == 400:
        assert "invalid Unicode characters" in response.json()["detail"]
    for listing in ("/api/v1/warming/tasks", "/api/v1/proxy/pool", "/api/v1/extensions"):
        assert api.client.get(listing).status_code == 200


@pytest.mark.parametrize("token", ["", TOKEN], ids=["local-only", "token"])
def test_non_ascii_headers_never_return_500(make_api, token):
    api = make_api(token)
    failures = []
    for (method, path, operation), extra in itertools.product(api.operations, HEADERS):
        api.seed()
        headers = {"Content-Type": "application/json", **extra}
        response = api.send(method, api.url(path), api.body(operation), headers=headers)
        if _is_unexpected_5xx(path, response.status_code):
            failures.append(f"{response.status_code} {method} {path} {_short(extra)}")
    assert not failures, _report(failures)


def test_empty_export_dir_still_means_the_working_directory(make_api, tmp_path):
    api = make_api()
    response = api.send("POST", "/api/v1/profiles/seed/export", {"export_dir": ""})
    assert response.status_code == 200, response.text
    assert response.json()["success"] is True
    assert list(tmp_path.glob("*.zip"))
