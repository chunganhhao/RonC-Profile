import json
import re
from urllib.parse import quote, unquote, urlparse

# 4095 + '\n' <= 4096 B stays atomic in Windows CreatePipe(nSize=0) and POSIX single-page pipes (python/cpython#158570).
PROXY_IPC_MAX_BYTES = 4095


def encode_proxy_ipc_payload(proxy_str: str) -> bytes:
    """Serialize a proxy string into a bounded UTF-8 JSON payload (excluding '\\n')."""
    encoded = json.dumps(
        {"proxy": str(proxy_str)}, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    if len(encoded) > PROXY_IPC_MAX_BYTES:
        raise ValueError(
            f"Proxy configuration exceeds maximum IPC size ({PROXY_IPC_MAX_BYTES} bytes)"
        )
    return encoded


_SCHEME_PREFIX = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_HOST_PORT = re.compile(r"^(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\]):\d{1,5}$")
# Raw in a URL's userinfo these end the authority early, so urlparse loses the host.
_USERINFO_DELIMITERS = re.compile(r"[@/?#]")


def normalize_proxy(proxy_str: str) -> str:
    """Rewrite the provider format host:port:user:pass as user:pass@host:port.

    Other values keep their contents; URL schemes are normalized to lowercase.
    Passwords may contain '@', ':', '/', '?' or '#'; they are percent-encoded
    so urlparse can decode them correctly, in both formats. A value that fits
    both formats is read as host:port:user:pass.
    """
    proxy_str = proxy_str.strip()
    match = _SCHEME_PREFIX.match(proxy_str)
    prefix = match.group().lower() if match else ""
    rest = proxy_str[match.end() :] if match else proxy_str
    parts = rest.split(":", 3)
    if len(parts) == 4 and parts[1].isdigit() and all(parts) and "@" not in parts[0]:
        host, port, user, password = parts
        quoted_user = quote(user, safe="")
        quoted_pass = quote(password, safe="")
        return f"{prefix}{quoted_user}:{quoted_pass}@{host}:{port}"
    userinfo, at, host_port = rest.rpartition("@")
    if at and _HOST_PORT.match(host_port):
        userinfo = _USERINFO_DELIMITERS.sub(lambda m: quote(m.group(), safe=""), userinfo)
        return f"{prefix}{userinfo}@{host_port}"
    return f"{prefix}{rest}"


def parse_proxy(proxy_str: str) -> dict | None:
    if not proxy_str or proxy_str == "None":
        return None
    try:
        proxy_str = normalize_proxy(proxy_str)
        if not _SCHEME_PREFIX.match(proxy_str):
            proxy_str = "http://" + proxy_str
        p = urlparse(proxy_str)
        if not p.hostname or not p.port:
            return None
        # Preserve brackets for IPv6 addresses in the server URL
        hostname = f"[{p.hostname}]" if ":" in p.hostname else p.hostname
        cfg = {"server": f"{p.scheme}://{hostname}:{p.port}"}
        if p.username:
            cfg["username"] = unquote(p.username)
        if p.password:
            cfg["password"] = unquote(p.password)
        return cfg
    except Exception:
        return None


def mask_proxy(proxy_str: str | None) -> str:
    """Proxy as scheme://host:port, without credentials, for display."""
    cfg = parse_proxy(proxy_str or "")
    return cfg["server"] if cfg else ""


def require_proxy(proxy_str: str | None) -> dict | None:
    """Parse a network-bound proxy; malformed nonempty input must never mean direct."""
    if proxy_str in (None, "", "None"):
        return None
    from .validation import validate_proxy_format

    if not isinstance(proxy_str, str) or not validate_proxy_format(proxy_str)[0]:
        raise ValueError("Invalid proxy configuration; refusing direct connection")
    config = parse_proxy(proxy_str)
    if config is None:
        raise ValueError("Invalid proxy configuration; refusing direct connection")
    return config
