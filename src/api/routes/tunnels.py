"""REST API routes for built-in VPN tunnels (usque / Cloudflare WARP and wireproxy / WireGuard)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from ...services.browser.lease import StoreLeaseTimeout
from ...services.proxy.geo_check import (
    extract_ip_from_proxy_message,
    format_proxy_geo_hint,
    lookup_proxy_geo_hint,
)
from ...services.tunnels import (
    TunnelBinaryNotInstalledError,
    TunnelConflictError,
    TunnelError,
    TunnelNotFoundError,
    TunnelStoreError,
    WireGuardConfigError,
    install_binary,
)
from ..dependencies import get_event_bus, get_profile_manager, get_proxy_service, get_tunnel_manager
from ..helpers import require_encodable

if TYPE_CHECKING:
    from ...core.events import EventBus
    from ...interfaces import IProfileManager, IProxyService
    from ...services.tunnels import TunnelManager

router = APIRouter(prefix="/tunnels", tags=["tunnels"])


class InstallTunnelBinaryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: Literal["usque", "wireproxy"]
    confirm_download: StrictBool = False


class StartWarpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accept_tos: StrictBool = False


class StopWarpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    force: StrictBool = False


class ImportWireGuardRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=64)
    config_text: str = Field(..., min_length=1, max_length=32_768)


def _probe_proxy(ps: IProxyService, proxy_url: str, timeout: int = 12) -> dict:
    ok, message = ps.check_proxy_sync(proxy_url, timeout)
    if not ok:
        return {"success": False, "message": message}
    try:
        geo = lookup_proxy_geo_hint(message, allow_remote=True, proxy=proxy_url, https_only=True)
    except Exception:
        geo = None
    if geo is not None:
        ip, country, timezone, locale, city = geo
        label, tip = format_proxy_geo_hint(*geo)
        return {
            "success": True,
            "message": message,
            "ip": ip,
            "country": country or None,
            "city": city or None,
            "timezone": timezone or None,
            "locale": locale or None,
            "location": label or None,
            "geo_tooltip": tip or None,
        }
    return {
        "success": True,
        "message": message,
        "ip": extract_ip_from_proxy_message(message),
    }


def _require_tm(tm: TunnelManager | None) -> TunnelManager:
    if tm is None:
        raise HTTPException(status_code=503, detail="VPN tunnel manager is not configured")
    return tm


@router.get("")
def get_tunnels(
    tm: TunnelManager | None = Depends(get_tunnel_manager),
    pm: IProfileManager = Depends(get_profile_manager),
) -> dict:
    return _require_tm(tm).status_snapshot(pm)


@router.post("/binaries/install")
def install_tunnel_binary(
    body: InstallTunnelBinaryRequest,
    tm: TunnelManager | None = Depends(get_tunnel_manager),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    manager = _require_tm(tm)
    if not body.confirm_download:
        raise HTTPException(
            status_code=400,
            detail="confirm_download=true is required to download a tunnel binary",
        )
    try:
        status = install_binary(body.tool, confirm_download=True, home=manager.home_dir)
    except TunnelError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    eb.emit()
    return status


@router.post("/warp/start")
def start_warp(
    body: StartWarpRequest | None = None,
    tm: TunnelManager | None = Depends(get_tunnel_manager),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    manager = _require_tm(tm)
    accept_tos = body.accept_tos if body is not None else False
    try:
        status = manager.start_warp(accept_tos=accept_tos)
    except TunnelBinaryNotInstalledError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (TunnelConflictError, StoreLeaseTimeout, BlockingIOError) as exc:
        raise HTTPException(status_code=409, detail=str(exc) or "Tunnel store is busy") from exc
    except TunnelError as exc:
        msg = str(exc)
        code = 400 if ("Terms of Service" in msg or "not supported on platform" in msg) else 502
        raise HTTPException(status_code=code, detail=msg) from exc
    eb.emit()
    return status


@router.post("/warp/stop")
def stop_warp(
    body: StopWarpRequest | None = None,
    tm: TunnelManager | None = Depends(get_tunnel_manager),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    manager = _require_tm(tm)
    force = body.force if body is not None else False
    try:
        status = manager.stop_warp(force=force)
    except (TunnelConflictError, StoreLeaseTimeout, BlockingIOError) as exc:
        raise HTTPException(status_code=409, detail=str(exc) or "Tunnel store is busy") from exc
    eb.emit()
    return status


@router.post("/warp/test")
def test_warp(
    tm: TunnelManager | None = Depends(get_tunnel_manager),
    ps: IProxyService = Depends(get_proxy_service),
) -> dict:
    manager = _require_tm(tm)
    try:
        proxy_url = manager.get_warp_proxy_url()
    except TunnelError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _probe_proxy(ps, proxy_url)


@router.post("/wireguard", status_code=201)
def import_wireguard(
    body: ImportWireGuardRequest,
    tm: TunnelManager | None = Depends(get_tunnel_manager),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    manager = _require_tm(tm)
    require_encodable({"name": body.name, "config_text": body.config_text})
    try:
        record = manager.import_wireguard(body.name, body.config_text)
    except TunnelStoreError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except (WireGuardConfigError, TunnelError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    eb.emit()
    return record


@router.delete("/wireguard/{tunnel_id}")
def delete_wireguard(
    tunnel_id: str,
    tm: TunnelManager | None = Depends(get_tunnel_manager),
    pm: IProfileManager = Depends(get_profile_manager),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    manager = _require_tm(tm)
    try:
        result = manager.delete_wireguard(tunnel_id, pm=pm)
    except TunnelNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (TunnelConflictError, StoreLeaseTimeout, BlockingIOError) as exc:
        raise HTTPException(status_code=409, detail=str(exc) or "Tunnel store is busy") from exc
    except TunnelError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    eb.emit()
    return result


@router.post("/wireguard/{tunnel_id}/test")
def test_wireguard(
    tunnel_id: str,
    tm: TunnelManager | None = Depends(get_tunnel_manager),
    ps: IProxyService = Depends(get_proxy_service),
) -> dict:
    manager = _require_tm(tm)
    try:
        with manager.ephemeral_proxy(tunnel_id) as proxy_url:
            return _probe_proxy(ps, proxy_url)
    except TunnelNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TunnelBinaryNotInstalledError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (TunnelConflictError, StoreLeaseTimeout, BlockingIOError) as exc:
        raise HTTPException(status_code=409, detail=str(exc) or "Tunnel store is busy") from exc
    except TunnelError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
