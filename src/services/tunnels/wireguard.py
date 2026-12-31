"""Strict WireGuard .conf parser, validator, sanitizer, and wireproxy renderer.

Blocks shell hooks (PreUp/PostUp/PreDown/PostDown), arbitrary wireproxy sections
([Socks5]/[http]/[TCPClientTunnel]/etc.), root WGConfig includes, and $ENV
expansion that could leak host secrets into a tunnel config.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import re
from dataclasses import dataclass

from .errors import WireGuardConfigError

MAX_WG_CONF_BYTES = 32_768
MAX_WG_PEERS = 8

_ALLOWED_SECTIONS = frozenset({"interface", "peer"})
_HOOK_KEYS = frozenset({"preup", "postup", "predown", "postdown"})
_IGNORED_META_KEYS = {
    "table": "Table",
    "saveconfig": "SaveConfig",
    "fwmark": "FwMark",
    "listenport": "ListenPort",
}
_INTERFACE_KEYS = frozenset({"privatekey", "address", "dns", "mtu"})
_PEER_KEYS = frozenset(
    {"publickey", "presharedkey", "endpoint", "allowedips", "persistentkeepalive"}
)

_SECTION_RE = re.compile(r"^\[([^\[\]]+)\]$")
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_ASCII_UINT_RE = re.compile(r"^[0-9]{1,10}$")
_ALNUM_CRED_RE = re.compile(r"^[A-Za-z0-9]+$")


@dataclass(frozen=True)
class WireGuardPeer:
    public_key: str
    endpoint: str
    preshared_key: str = ""
    allowed_ips: tuple[str, ...] = ("0.0.0.0/0", "::/0")
    persistent_keepalive: int | None = None


@dataclass(frozen=True)
class WireGuardConfig:
    private_key: str
    addresses: tuple[str, ...]
    peers: tuple[WireGuardPeer, ...]
    dns: tuple[str, ...] = ("1.1.1.1",)
    mtu: int | None = None
    warnings: tuple[str, ...] = ()


def _line_suffix(lineno: int | None) -> str:
    return f" on line {lineno}" if lineno is not None else ""


def _parse_bounded_ascii_uint(
    raw: str,
    *,
    field: str,
    min_val: int,
    max_val: int,
    lineno: int | None = None,
) -> int:
    token = raw.strip()
    if not _ASCII_UINT_RE.fullmatch(token):
        raise WireGuardConfigError(f"Invalid {field} value{_line_suffix(lineno)}")
    try:
        value = int(token, 10)
    except ValueError as exc:
        raise WireGuardConfigError(f"Invalid {field} value{_line_suffix(lineno)}") from exc
    if not min_val <= value <= max_val:
        raise WireGuardConfigError(
            f"{field} out of range ({min_val}-{max_val}){_line_suffix(lineno)}"
        )
    return value


def _validate_wg_key(raw: str, field_name: str, *, lineno: int | None = None) -> str:
    value = raw.strip()
    suffix = _line_suffix(lineno)
    if "$" in value:
        raise WireGuardConfigError(f"{field_name} cannot reference environment variables{suffix}")
    try:
        decoded = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise WireGuardConfigError(f"{field_name} is not valid base64{suffix}") from exc
    if len(decoded) != 32:
        raise WireGuardConfigError(f"{field_name} must decode to exactly 32 bytes{suffix}")
    return base64.b64encode(decoded).decode("ascii")


def _validate_endpoint(raw: str, *, lineno: int | None = None) -> str:
    value = raw.strip()
    suffix = _line_suffix(lineno)
    if not value or any(ch.isspace() for ch in value) or "$" in value:
        raise WireGuardConfigError(f"Invalid peer Endpoint{suffix}")
    if value.startswith("["):
        host, sep, port_str = value[1:].partition("]:")
        if not sep:
            raise WireGuardConfigError(f"Invalid IPv6 Endpoint{suffix}")
        if "%" in host:
            raise WireGuardConfigError(f"Invalid IPv6 address in Endpoint{suffix}")
        try:
            addr = ipaddress.IPv6Address(host)
        except ValueError as exc:
            raise WireGuardConfigError(f"Invalid IPv6 address in Endpoint{suffix}") from exc
        if getattr(addr, "scope_id", None) is not None:
            raise WireGuardConfigError(f"Invalid IPv6 address in Endpoint{suffix}")
        norm_host = f"[{addr}]"
    else:
        host, sep, port_str = value.rpartition(":")
        if not sep or not host or ":" in host:
            raise WireGuardConfigError(f"Invalid Endpoint (expected host:port){suffix}")
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            if not _HOSTNAME_RE.match(host):
                raise WireGuardConfigError(f"Invalid hostname in Endpoint{suffix}") from None
        norm_host = host
    port = _parse_bounded_ascii_uint(
        port_str, field="Endpoint port", min_val=1, max_val=65535, lineno=lineno
    )
    return f"{norm_host}:{port}"


def _parse_addresses(raw: str, *, lineno: int | None = None) -> list[str]:
    result: list[str] = []
    suffix = _line_suffix(lineno)
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        if "%" in token:
            raise WireGuardConfigError(f"Invalid Address entry{suffix}")
        try:
            iface = ipaddress.ip_interface(token)
        except ValueError as exc:
            raise WireGuardConfigError(f"Invalid Address entry{suffix}") from exc
        if getattr(iface.ip, "scope_id", None) is not None:
            raise WireGuardConfigError(f"Invalid Address entry{suffix}")
        result.append(str(iface))
    return result


def _parse_dns(raw: str, *, lineno: int | None = None) -> list[str]:
    result: list[str] = []
    suffix = _line_suffix(lineno)
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        if "%" in token:
            raise WireGuardConfigError(f"Invalid DNS entry{suffix}")
        try:
            addr = ipaddress.ip_address(token)
        except ValueError as exc:
            raise WireGuardConfigError(f"Invalid DNS entry{suffix}") from exc
        if getattr(addr, "scope_id", None) is not None:
            raise WireGuardConfigError(f"Invalid DNS entry{suffix}")
        result.append(str(addr))
    return result


def _parse_allowed_ips(raw: str, *, lineno: int | None = None) -> list[str]:
    result: list[str] = []
    suffix = _line_suffix(lineno)
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        if "%" in token:
            raise WireGuardConfigError(f"Invalid AllowedIPs entry{suffix}")
        try:
            net = ipaddress.ip_network(token, strict=False)
        except ValueError as exc:
            raise WireGuardConfigError(f"Invalid AllowedIPs entry{suffix}") from exc
        if getattr(net.network_address, "scope_id", None) is not None:
            raise WireGuardConfigError(f"Invalid AllowedIPs entry{suffix}")
        result.append(str(net))
    return result


def parse_wireguard_conf(raw_text: str) -> WireGuardConfig:
    """Strictly parse and sanitize a WireGuard .conf payload."""
    if not isinstance(raw_text, str):
        raise WireGuardConfigError("WireGuard config must be text")
    try:
        encoded = raw_text.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise WireGuardConfigError("WireGuard config contains invalid Unicode characters") from exc
    if not encoded.strip():
        raise WireGuardConfigError("WireGuard config is empty")
    if len(encoded) > MAX_WG_CONF_BYTES:
        raise WireGuardConfigError(f"WireGuard config exceeds {MAX_WG_CONF_BYTES} bytes")
    for ch in raw_text:
        code = ord(ch)
        if (code < 32 and ch not in ("\t", "\r", "\n")) or code == 127:
            raise WireGuardConfigError("WireGuard config contains invalid control characters")

    current_section: str | None = None
    interface_blocks: list[dict[str, list[tuple[int, str]]]] = []
    peer_blocks: list[dict[str, list[tuple[int, str]]]] = []
    warnings: list[str] = []

    for lineno, raw_line in enumerate(raw_text.splitlines(), start=1):
        # Strip inline comments only outside values containing '#' (WireGuard values never use '#').
        line = raw_line.split("#", 1)[0].split(";", 1)[0].strip()
        if not line:
            continue
        sec_match = _SECTION_RE.match(line)
        if sec_match:
            sec_name = sec_match.group(1).strip().lower()
            if sec_name not in _ALLOWED_SECTIONS:
                raise WireGuardConfigError(f"Disallowed section on line {lineno}")
            current_section = sec_name
            if sec_name == "interface":
                interface_blocks.append({})
            else:
                if len(peer_blocks) >= MAX_WG_PEERS:
                    raise WireGuardConfigError(f"Too many [Peer] sections (max {MAX_WG_PEERS})")
                peer_blocks.append({})
            continue

        if current_section is None:
            raise WireGuardConfigError(
                f"Directives outside [Interface]/[Peer] are not allowed (line {lineno})"
            )
        key, sep, val = line.partition("=")
        if not sep:
            raise WireGuardConfigError(f"Malformed directive on line {lineno}")
        key_clean = key.strip()
        key_lower = key_clean.lower()
        val_clean = val.strip()

        if val_clean.startswith("$") or "$" in val_clean:
            raise WireGuardConfigError(
                f"Environment variable references ('$') are not allowed (line {lineno})"
            )
        if key_lower in _HOOK_KEYS:
            raise WireGuardConfigError(
                "Shell hooks (PreUp/PostUp/PreDown/PostDown) are not allowed"
            )
        canonical_meta = _IGNORED_META_KEYS.get(key_lower)
        if canonical_meta is not None:
            warnings.append(f"Ignored wg-quick setting '{canonical_meta}'")
            continue

        allowed_keys = _INTERFACE_KEYS if current_section == "interface" else _PEER_KEYS
        if key_lower not in allowed_keys:
            raise WireGuardConfigError(
                f"Unsupported key in [{current_section.title()}] on line {lineno}"
            )
        target_block = interface_blocks[-1] if current_section == "interface" else peer_blocks[-1]
        target_block.setdefault(key_lower, []).append((lineno, val_clean))

    if len(interface_blocks) != 1:
        raise WireGuardConfigError("Exactly one [Interface] section is required")
    if not peer_blocks:
        raise WireGuardConfigError("At least one [Peer] section is required")

    iface = interface_blocks[0]
    priv_vals = iface.get("privatekey") or []
    if len(priv_vals) != 1:
        raise WireGuardConfigError("[Interface] must contain exactly one PrivateKey")
    priv_line, priv_raw = priv_vals[0]
    private_key = _validate_wg_key(priv_raw, "PrivateKey", lineno=priv_line)

    addresses: list[str] = []
    for addr_line, raw_addr in iface.get("address", []):
        addresses.extend(_parse_addresses(raw_addr, lineno=addr_line))
    if not addresses:
        raise WireGuardConfigError("[Interface] must contain at least one valid Address")

    dns_list: list[str] = []
    for dns_line, raw_dns in iface.get("dns", []):
        dns_list.extend(_parse_dns(raw_dns, lineno=dns_line))
    dns = tuple(dns_list) if dns_list else ("1.1.1.1",)

    mtu: int | None = None
    mtu_vals = iface.get("mtu") or []
    if len(mtu_vals) > 1:
        raise WireGuardConfigError("[Interface] must contain at most one MTU")
    if mtu_vals:
        mtu_line, mtu_raw = mtu_vals[0]
        mtu = _parse_bounded_ascii_uint(
            mtu_raw, field="MTU", min_val=576, max_val=65535, lineno=mtu_line
        )

    peers: list[WireGuardPeer] = []
    for idx, pblock in enumerate(peer_blocks, start=1):
        pub_vals = pblock.get("publickey") or []
        if len(pub_vals) != 1:
            raise WireGuardConfigError(f"[Peer #{idx}] must contain exactly one PublicKey")
        pub_line, pub_raw = pub_vals[0]
        public_key = _validate_wg_key(pub_raw, "PublicKey", lineno=pub_line)

        psk_vals = pblock.get("presharedkey") or []
        if len(psk_vals) > 1:
            raise WireGuardConfigError(f"[Peer #{idx}] must contain at most one PresharedKey")
        if psk_vals:
            psk_line, psk_raw = psk_vals[0]
            preshared_key = _validate_wg_key(psk_raw, "PresharedKey", lineno=psk_line)
        else:
            preshared_key = ""

        ep_vals = pblock.get("endpoint") or []
        if len(ep_vals) > 1:
            raise WireGuardConfigError(f"[Peer #{idx}] must contain at most one Endpoint")
        if ep_vals:
            ep_line, ep_raw = ep_vals[0]
            endpoint = _validate_endpoint(ep_raw, lineno=ep_line)
        else:
            endpoint = ""

        allowed_list: list[str] = []
        for allowed_line, raw_allowed in pblock.get("allowedips", []):
            allowed_list.extend(_parse_allowed_ips(raw_allowed, lineno=allowed_line))
        allowed_ips = tuple(allowed_list) if allowed_list else ("0.0.0.0/0", "::/0")

        ka_vals = pblock.get("persistentkeepalive") or []
        if len(ka_vals) > 1:
            raise WireGuardConfigError(
                f"[Peer #{idx}] must contain at most one PersistentKeepalive"
            )
        keepalive: int | None = None
        if ka_vals:
            ka_line, ka_raw = ka_vals[0]
            if ka_raw.lower() != "off":
                parsed_ka = _parse_bounded_ascii_uint(
                    ka_raw, field="PersistentKeepalive", min_val=0, max_val=65535, lineno=ka_line
                )
                keepalive = parsed_ka if parsed_ka > 0 else None

        peers.append(
            WireGuardPeer(
                public_key=public_key,
                endpoint=endpoint,
                preshared_key=preshared_key,
                allowed_ips=allowed_ips,
                persistent_keepalive=keepalive,
            )
        )

    if not any(peer.endpoint for peer in peers):
        raise WireGuardConfigError("At least one [Peer] must specify an Endpoint")

    return WireGuardConfig(
        private_key=private_key,
        addresses=tuple(addresses),
        peers=tuple(peers),
        dns=dns,
        mtu=mtu,
        warnings=tuple(dict.fromkeys(warnings)),
    )


def render_sanitized_wg_conf(cfg: WireGuardConfig) -> str:
    """Render a canonical, sanitized WireGuard .conf file."""
    lines = [
        "[Interface]",
        f"PrivateKey = {cfg.private_key}",
        f"Address = {', '.join(cfg.addresses)}",
        f"DNS = {', '.join(cfg.dns)}",
    ]
    if cfg.mtu is not None:
        lines.append(f"MTU = {cfg.mtu}")
    for peer in cfg.peers:
        lines.extend(["", "[Peer]", f"PublicKey = {peer.public_key}"])
        if peer.preshared_key:
            lines.append(f"PresharedKey = {peer.preshared_key}")
        if peer.endpoint:
            lines.append(f"Endpoint = {peer.endpoint}")
        lines.append(f"AllowedIPs = {', '.join(peer.allowed_ips)}")
        if peer.persistent_keepalive is not None:
            lines.append(f"PersistentKeepalive = {peer.persistent_keepalive}")
    return "\n".join(lines) + "\n"


def render_wireproxy_runtime_conf(
    cfg: WireGuardConfig,
    *,
    bind_port: int,
    username: str,
    password: str,
) -> str:
    """Render a runtime wireproxy config exposing an authenticated loopback HTTP CONNECT proxy."""
    if not 1 <= int(bind_port) <= 65535:
        raise WireGuardConfigError(f"Invalid bind_port: {bind_port}")
    if not _ALNUM_CRED_RE.match(username) or not _ALNUM_CRED_RE.match(password):
        raise WireGuardConfigError("Runtime proxy credentials must be alphanumeric")
    base = render_sanitized_wg_conf(cfg)
    http_section = [
        "",
        "[http]",
        f"BindAddress = 127.0.0.1:{int(bind_port)}",
        f"Username = {username}",
        f"Password = {password}",
    ]
    return base + "\n".join(http_section) + "\n"


def extract_public_metadata(cfg: WireGuardConfig) -> dict:
    """Return strictly non-secret metadata suitable for API responses and persistence."""
    primary_endpoint = next((p.endpoint for p in cfg.peers if p.endpoint), "")
    return {
        "endpoint": primary_endpoint,
        "address": ", ".join(cfg.addresses),
        "dns": ", ".join(cfg.dns),
        "mtu": cfg.mtu,
        "peer_count": len(cfg.peers),
        "warnings": list(cfg.warnings),
    }
