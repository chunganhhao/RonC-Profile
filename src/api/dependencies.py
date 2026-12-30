from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import Depends, Request

if TYPE_CHECKING:
    from ..core.container import Container
    from ..core.events import EventBus
    from ..interfaces import IBrowserLauncher, IProfileManager, IProxyService


def _container(request: Request) -> Container:
    return request.app.state.container


def get_profile_manager(
    container: Container = Depends(_container),
) -> IProfileManager:
    return container.profile_manager


def get_browser_launcher(
    container: Container = Depends(_container),
) -> IBrowserLauncher:
    return container.browser_launcher


def get_proxy_service(
    container: Container = Depends(_container),
) -> IProxyService:
    return container.proxy_service


def get_event_bus(
    container: Container = Depends(_container),
) -> EventBus:
    return container.event_bus


def get_proxy_pool(
    container: Container = Depends(_container),
):
    return container.proxy_pool


def get_tunnel_manager(request: Request):
    container = getattr(request.app.state, "container", None)
    return getattr(container, "tunnel_manager", None) if container is not None else None


def get_warming_scheduler(
    container: Container = Depends(_container),
):
    return container.warming_scheduler


def get_extension_service(
    container: Container = Depends(_container),
):
    return container.extension_service


def get_totp_vault(
    container: Container = Depends(_container),
):
    return container.totp_vault


def get_vault_coordinator(
    container: Container = Depends(_container),
):
    return container.vault_coordinator


def get_update_checker(request: Request):
    container = getattr(request.app.state, "container", None)
    return getattr(container, "update_checker", None) if container is not None else None
