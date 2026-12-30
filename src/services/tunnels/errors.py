"""Typed error hierarchy for VPN tunnel management."""

from __future__ import annotations


class TunnelError(RuntimeError):
    """Base error for VPN tunnel operations."""


class TunnelBinaryNotInstalledError(TunnelError):
    """Required pinned tunnel binary has not been installed yet."""


class TunnelNotFoundError(TunnelError):
    """Referenced WireGuard tunnel ID does not exist."""


class TunnelConflictError(TunnelError):
    """Operation refused because a tunnel or profile is currently active."""


class TunnelStoreError(TunnelError):
    """Persisted tunnels inventory could not be read or written."""


class WireGuardConfigError(ValueError):
    """WireGuard configuration failed strict validation."""
