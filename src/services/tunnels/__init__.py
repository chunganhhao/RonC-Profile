"""Built-in userspace VPN tunnels (Cloudflare WARP via usque, WireGuard via wireproxy)."""

from .binaries import (
    TUNNEL_BINARIES,
    binary_path,
    binary_status,
    host_binary_platform,
    install_binary,
    tunnel_home,
)
from .errors import (
    TunnelBinaryNotInstalledError,
    TunnelConflictError,
    TunnelError,
    TunnelNotFoundError,
    TunnelStoreError,
    WireGuardConfigError,
)
from .manager import TunnelManager
from .wireguard import (
    WireGuardConfig,
    WireGuardPeer,
    extract_public_metadata,
    parse_wireguard_conf,
    render_sanitized_wg_conf,
    render_wireproxy_runtime_conf,
)

__all__ = [
    "TUNNEL_BINARIES",
    "TunnelBinaryNotInstalledError",
    "TunnelConflictError",
    "TunnelError",
    "TunnelManager",
    "TunnelNotFoundError",
    "TunnelStoreError",
    "WireGuardConfig",
    "WireGuardConfigError",
    "WireGuardPeer",
    "binary_path",
    "binary_status",
    "extract_public_metadata",
    "host_binary_platform",
    "install_binary",
    "parse_wireguard_conf",
    "render_sanitized_wg_conf",
    "render_wireproxy_runtime_conf",
    "tunnel_home",
]
