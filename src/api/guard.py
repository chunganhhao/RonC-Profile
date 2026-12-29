"""Protect the token-less local API from websites open in the user's own browser.

Without a token, two attacks work from any page the user visits:
- CSRF: a simple cross-origin POST (no preflight) launches or stops profiles.
- DNS rebinding: a domain re-resolved to 127.0.0.1 can read responses, so it
  could export cookies or run JavaScript inside a profile.

The middleware rejects requests whose Host is not a loopback name (defeats
rebinding) and requests whose Origin is not a loopback origin (defeats CSRF).
With a token configured neither attack applies: browsers cannot attach the
Authorization header cross-origin without a CORS grant, which the API never gives.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlparse

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..core.logging import get_logger
from ..services.vault.coordinator import VaultCoordinator

logger = get_logger("api.guard")

_LOOPBACK_NAMES = {"127.0.0.1", "localhost", "::1", "[::1]"}
_HOST_PORT = re.compile(r"^(\[[^\]]+\]|[^:]+)(?::\d+)?$")

# Static top-level allowlist for redacted 422 responses on /api/v1/vault* and /api/v1/totp*.
# Unknown dict keys, nested locations, and raw Pydantic error messages are never echoed.
SENSITIVE_422_ALLOWED_FIELDS: frozenset[str] = frozenset(
    {
        "body",
        "payload",
        "items",
        "vaults",
        "totp_entries",
        "deleted_at",
        "item_id",
        "vault_id",
        "entry_id",
        "move_to_vault_id",
        "permanent",
        "poll",
        "master_password",
        "current_totp_password",
        "current_password",
        "new_password",
        "old_totp_password",
        "recovery_key",
        "confirm_text",
        "password",
        "passphrase",
        "remove",
        "auto_lock_minutes",
        "type",
        "title",
        "tags",
        "favorite",
        "archived",
        "watchtower_ignored",
        "notes",
        "custom_fields",
        "username",
        "urls",
        "totp_entry_id",
        "provider",
        "environment",
        "endpoint_url",
        "credentials",
        "expires_at",
        "content",
        "name",
        "icon",
        "mode",
        "length",
        "words",
        "separator",
        "include_symbols",
        "include_digits",
        "include_upper",
        "format",
        "text",
        "dry_run",
        "skip_invalid",
        "preview_token",
        "include_totp",
        "backup",
        "conflict_policy",
        "secret",
        "issuer",
        "account",
        "otp_type",
        "algorithm",
        "digits",
        "period",
        "counter",
        "group",
        "profile_name",
        "image_base64",
        "auto_import",
        "submit",
        "scope",
        "favorites_only",
        "q",
        "item_type",
        "tag",
        "trash",
        "watchtower_only",
    }
)

_SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"cache-control", b"no-store"),
    (b"pragma", b"no-cache"),
    (b"referrer-policy", b"no-referrer"),
)
_SECURITY_HEADER_NAMES: frozenset[bytes] = frozenset(k for k, _ in _SECURITY_HEADERS)
_MUTATING_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_BODY_LIMIT_DEFAULT = 256 * 1024  # 256 KiB
_BODY_LIMIT_ROUTES: dict[tuple[str, str], int] = {
    ("POST", "/api/v1/totp/import"): 1 * 1024 * 1024,  # 1 MiB
    ("POST", "/api/v1/totp/backup/import"): 12 * 1024 * 1024,  # 12 MiB (§14.5)
    ("POST", "/api/v1/totp/decode-qr"): 16 * 1024 * 1024,  # 16 MiB
    ("POST", "/api/v1/vault/import"): 8 * 1024 * 1024,  # 8 MiB
    ("POST", "/api/v1/vault/backup/import"): 24 * 1024 * 1024,  # 24 MiB
}


def is_sensitive_vault_path(path: str) -> bool:
    return (
        path == "/api/v1/vault"
        or path.startswith("/api/v1/vault/")
        or path == "/api/v1/totp"
        or path.startswith("/api/v1/totp/")
    )


def _is_vault_path(path: str) -> bool:
    return path == "/api/v1/vault" or path.startswith("/api/v1/vault/")


def _is_tunnels_path(path: str) -> bool:
    return path == "/api/v1/tunnels" or path.startswith("/api/v1/tunnels/")


def _sensitive_body_limit(method: str, path: str) -> int:
    return _BODY_LIMIT_ROUTES.get((method.upper(), path), _BODY_LIMIT_DEFAULT)


def is_loopback_peer(host: str | None) -> bool:
    """Strictly parse a numeric peer IP literal; never performs DNS lookup or accepts placeholders."""
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host.strip().strip("[]"))
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def redact_validation_errors(errors: list[dict]) -> list[dict[str, str]]:
    """Return fixed machine codes and allowlisted field names only (zero raw input echoes)."""
    detail: list[dict[str, str]] = []
    for err in errors:
        loc = err.get("loc") or ()
        field = "body"
        if (
            len(loc) >= 2
            and loc[0] in ("body", "query", "path", "header")
            and isinstance(loc[1], str)
            and loc[1] in SENSITIVE_422_ALLOWED_FIELDS
        ):
            field = loc[1]
        detail.append({"code": "validation_error", "field": field})
    return detail or [{"code": "validation_error", "field": "body"}]


def _host_name(host: str) -> str:
    match = _HOST_PORT.match(host.strip().lower())
    return match.group(1) if match else ""


def is_loopback_host_header(host: str) -> bool:
    return _host_name(host) in _LOOPBACK_NAMES


def is_loopback_origin(origin: str) -> bool:
    try:
        parsed = urlparse(origin.strip().lower())
        hostname = parsed.hostname or ""
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and hostname in {"127.0.0.1", "localhost", "::1"}


class LocalOnlyGuard:
    """ASGI middleware; install it only when the API runs without a token."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        origin = headers.get("origin")
        reason = None
        if not is_loopback_host_header(headers.get("host", "")):
            reason = "Host header is not a loopback address"
        elif origin is not None and not is_loopback_origin(origin):
            # Includes Origin: null (sandboxed iframes, file:// pages).
            reason = "Cross-origin requests are not allowed"
        if reason:
            await JSONResponse({"detail": reason}, status_code=403)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _with_security_headers(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    filtered = [(k, v) for k, v in headers if k.lower() not in _SECURITY_HEADER_NAMES]
    return [*filtered, *_SECURITY_HEADERS]


class VaultSecurityMiddleware:
    """Outermost ASGI middleware for /api/v1/vault* and /api/v1/totp* (§10.4.3, §12.2, §12.4.4).

    Guarantees on every response (200/401/403/409/413/422/423/429/500):
    - `Cache-Control: no-store`, `Pragma: no-cache`, `Referrer-Policy: no-referrer`
    - Strict loopback-only enforcement for all `/api/v1/vault*` and paired `/api/v1/totp*`
    - Streaming pre-parse body byte limits (Content-Length and chunked transfer)
    - Safe 500 fallback with no-store headers and zero secret/body logging
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    def _is_paired_request(self, scope: Scope) -> bool:
        app_obj = scope.get("app")
        state = getattr(app_obj, "state", None)
        container = getattr(state, "container", None)
        if container is None:
            return False
        try:
            return bool(container.vault_coordinator.is_paired_on_disk())
        except Exception:
            # Fail closed on unexpected state error when deciding loopback restriction.
            return True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if _is_tunnels_path(path):

            async def send_tunnels_headers(message: Message) -> None:
                if message["type"] == "http.response.start":
                    raw_headers = list(message.get("headers") or ())
                    message = {**message, "headers": _with_security_headers(raw_headers)}
                await send(message)

            await self.app(scope, receive, send_tunnels_headers)
            return
        if not is_sensitive_vault_path(path):
            await self.app(scope, receive, send)
            return

        response_started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                raw_headers = list(message.get("headers") or ())
                message = {**message, "headers": _with_security_headers(raw_headers)}
            await send(message)

        try:
            header_map: dict[str, list[str]] = {}
            for raw_k, raw_v in scope.get("headers", ()):
                k = raw_k.decode("latin-1").lower()
                header_map.setdefault(k, []).append(raw_v.decode("latin-1"))
            method = scope.get("method", "GET").upper()

            # Loopback-only: always for /api/v1/vault*, and for /api/v1/totp* when paired (§12.2 #3).
            if _is_vault_path(path) or self._is_paired_request(scope):
                client = scope.get("client")
                client_host = client[0] if isinstance(client, (tuple, list)) and client else None
                hosts = header_map.get("host", [])
                origins = header_map.get("origin", [])
                deny_reason = None
                if not is_loopback_peer(client_host):
                    deny_reason = "Vault access is restricted to loopback clients"
                elif len(hosts) != 1 or not is_loopback_host_header(hosts[0]):
                    deny_reason = "Host header is not a loopback address"
                elif any(not is_loopback_origin(o) for o in origins):
                    deny_reason = "Cross-origin requests are not allowed"
                if deny_reason:
                    await JSONResponse({"detail": deny_reason}, status_code=403)(
                        scope, receive, send_with_headers
                    )
                    return

            # Reserve before reading the body or dispatching any sync FastAPI dependency.
            if method == "PATCH" and path == "/api/v1/vault/settings":
                scope.setdefault("state", {})["vault_settings_order"] = (
                    VaultCoordinator.reserve_settings_order()
                )

            # Pre-parse body limit enforcement for mutating methods (handles chunked transfer).
            replay_receive = receive
            if method in _MUTATING_METHODS:
                limit = _sensitive_body_limit(method, path)
                cl_values = header_map.get("content-length", [])
                te_values = header_map.get("transfer-encoding", [])
                if cl_values and te_values:
                    await JSONResponse(
                        {"detail": [{"code": "conflicting_framing_headers", "field": "body"}]},
                        status_code=400,
                    )(scope, receive, send_with_headers)
                    return
                if cl_values:
                    parsed_lengths: list[int] = []
                    for cl_raw in cl_values:
                        try:
                            cl_val = int(cl_raw.strip())
                        except ValueError:
                            await JSONResponse(
                                {"detail": [{"code": "invalid_content_length", "field": "body"}]},
                                status_code=400,
                            )(scope, receive, send_with_headers)
                            return
                        if cl_val < 0:
                            await JSONResponse(
                                {"detail": [{"code": "invalid_content_length", "field": "body"}]},
                                status_code=400,
                            )(scope, receive, send_with_headers)
                            return
                        parsed_lengths.append(cl_val)
                    if len(set(parsed_lengths)) > 1:
                        await JSONResponse(
                            {"detail": [{"code": "invalid_content_length", "field": "body"}]},
                            status_code=400,
                        )(scope, receive, send_with_headers)
                        return
                    if parsed_lengths[0] > limit:
                        await JSONResponse(
                            {"detail": [{"code": "payload_too_large", "field": "body"}]},
                            status_code=413,
                        )(scope, receive, send_with_headers)
                        return

                chunks: list[bytes] = []
                total = 0
                while True:
                    msg = await receive()
                    msg_type = msg.get("type")
                    if msg_type == "http.disconnect":
                        return
                    body_part = msg.get("body", b"")
                    if body_part:
                        total += len(body_part)
                        if total > limit:
                            await JSONResponse(
                                {"detail": [{"code": "payload_too_large", "field": "body"}]},
                                status_code=413,
                            )(scope, receive, send_with_headers)
                            return
                        chunks.append(body_part)
                    if not msg.get("more_body", False):
                        break

                idx = 0

                async def _replay() -> Message:
                    nonlocal idx
                    if idx < len(chunks):
                        part = chunks[idx]
                        idx += 1
                        return {
                            "type": "http.request",
                            "body": part,
                            "more_body": idx < len(chunks),
                        }
                    if idx == len(chunks):
                        idx += 1
                        if not chunks:
                            return {"type": "http.request", "body": b"", "more_body": False}
                    return await receive()

                replay_receive = _replay

            await self.app(scope, replay_receive, send_with_headers)
        except Exception as exc:
            # Never log request bodies or secret markers.
            logger.error(
                "Unhandled error on sensitive route %s %s: %s",
                scope.get("method", "?"),
                path,
                type(exc).__name__,
            )
            if response_started:
                raise
            await JSONResponse({"detail": "Internal server error"}, status_code=500)(
                scope, receive, send_with_headers
            )
