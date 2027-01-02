"""Bearer-token authentication for the REST API.

When RONCPROFILE_API_TOKEN (or legacy FOXPROFILE_API_TOKEN) is set every /api/v1 route except /health requires
`Authorization: Bearer <token>` (or `X-API-Key: <token>`). Without a token the
API only accepts connections from the local machine; see `check_bind_safety`.
"""

import ipaddress
import secrets
import socket

from fastapi import HTTPException, Request

from ..core.config import API_TOKEN

# Not str.strip(): its Unicode whitespace would eat a UTF-8 token's last byte (0xA0, 0x85).
HEADER_SPACE = " \t"


def _presented_token(request: Request) -> str:
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip(HEADER_SPACE)
    return request.headers.get("X-API-Key", "").strip(HEADER_SPACE)


def token_matches(presented: str, expected: str) -> bool:
    """Constant-time comparison of a header value (decoded as latin-1) with the token."""
    # compare_digest raises TypeError on non-ASCII str, so compare the raw bytes.
    raw = presented.encode("latin-1", "replace")
    matched = secrets.compare_digest(raw, expected.encode("utf-8"))
    try:
        # Browsers and http.client send header text as latin-1, not UTF-8.
        latin1 = expected.encode("latin-1")
    except UnicodeEncodeError:
        return matched
    return secrets.compare_digest(raw, latin1) or matched


def require_token(request: Request) -> None:
    """FastAPI dependency: reject the request unless it carries the API token."""
    if not API_TOKEN:
        return
    if not token_matches(_presented_token(request), API_TOKEN):
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid API token",
            headers={"WWW-Authenticate": "Bearer"},
        )


def is_loopback(host: str) -> bool:
    """True if every address `host` resolves to is a loopback address."""
    if host == "":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    return bool(infos) and all(ipaddress.ip_address(i[4][0]).is_loopback for i in infos)


def check_bind_safety(host: str, token: str = API_TOKEN) -> None:
    """Refuse to expose the API beyond this machine without a token."""
    if not is_loopback(host) and not token:
        raise SystemExit(
            f"Refusing to listen on {host} without RONCPROFILE_API_TOKEN: anyone who can "
            "reach this port could control every profile and read every cookie. "
            "Set RONCPROFILE_API_TOKEN (at least 24 random characters) or use 127.0.0.1.",
        )
    if token and len(token) < 24:
        raise SystemExit("RONCPROFILE_API_TOKEN must be at least 24 characters long.")
