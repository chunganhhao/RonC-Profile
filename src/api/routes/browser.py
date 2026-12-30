from __future__ import annotations

import contextlib
import dataclasses
import os
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from chrome_engine.release import RELEASES, UnsupportedPlatformError, host_platform

from ...core import config
from ...core.config import LAUNCH_WAIT_TIMEOUT
from ...core.logging import get_logger
from ...services.browser.launcher import ProfileBusyError, create_session_timestamp_hooks
from ..dependencies import get_browser_launcher, get_event_bus, get_profile_manager
from ..helpers import effective_chrome_core_version, require_profile
from ..schemas.browser import (
    BrowserStatusResponse,
    LaunchResponse,
    RunningBrowsersResponse,
)
from ..schemas.common import ErrorResponse, SuccessResponse

if TYPE_CHECKING:
    from ...core.events import EventBus
    from ...interfaces import IBrowserLauncher, IProfileManager
    from ...models.profile import Profile

logger = get_logger("api.browser")

router = APIRouter(prefix="/browser", tags=["browser"])


def _api_log(msg: str) -> None:
    logger.info("[browser] %s", msg)


class _StaleLaunchProfileError(RuntimeError):
    """Profile was removed, renamed, or modified between snapshot and launch reservation."""


def _require_no_cdp_launch_supported(profile: Profile) -> None:
    headless = (
        config._headless(os.environ["FOXPROFILE_HEADLESS"])
        if "FOXPROFILE_HEADLESS" in os.environ
        else config.HEADLESS
    )
    if headless:
        raise HTTPException(
            status_code=400,
            detail="control=false (No-CDP manual launch) is not supported in headless mode",
        )
    if profile.engine != "chrome":
        raise HTTPException(
            status_code=400,
            detail=(
                "control=false (No-CDP manual launch) is only supported for Chrome/Fury profiles"
                f", not '{profile.engine}'"
            ),
        )
    data_root = os.getenv("FOXPROFILE_DATA_DIR", config.DATA_DIR)
    profile_data_dir = os.path.join(os.getcwd(), data_root, profile.name)
    eff = effective_chrome_core_version(profile, profile_data_dir)
    rel = RELEASES.get(eff) if eff else None
    try:
        host: str | None = host_platform()
    except UnsupportedPlatformError:
        host = None
    asset = rel.assets.get(host) if (rel and host) else None
    if asset is None or asset.bundle_sha256 is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "control=false (No-CDP manual launch) requires a supported Fury core "
                f"(resolved: {eff or 'unknown'} on {host or 'unsupported-host'})"
            ),
        )


@router.get("", response_model=RunningBrowsersResponse)
def list_running(
    bl: IBrowserLauncher = Depends(get_browser_launcher),
) -> RunningBrowsersResponse:
    names = sorted(bl.running_profile_names())
    return RunningBrowsersResponse(running=names, count=len(names))


@router.get(
    "/{name}/status",
    response_model=BrowserStatusResponse,
    responses={404: {"model": ErrorResponse}},
)
def browser_status(
    name: str,
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
) -> BrowserStatusResponse:
    require_profile(name, pm)
    return BrowserStatusResponse(name=name, is_running=bl.is_running(name))


@router.post(
    "/{name}/launch",
    response_model=LaunchResponse,
    responses={
        400: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        502: {"model": LaunchResponse},
    },
)
def launch_browser(
    name: str,
    response: Response,
    wait: bool = Query(
        True,
        description=(
            "If true (default), block until the browser is ready or has failed, "
            f"up to {LAUNCH_WAIT_TIMEOUT}s (FOXPROFILE_LAUNCH_TIMEOUT). "
            "Pass wait=false to return 202 immediately and poll GET /{name}/status."
        ),
    ),
    control: bool = Query(
        True,
        description=(
            "If true (default), launch with the local page-control channel enabled "
            "(required for automation, MCP, and the Web Panel live viewer). "
            "Pass control=false for direct No-CDP manual launch."
        ),
    ),
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
    bus: EventBus = Depends(get_event_bus),
) -> LaunchResponse:
    get_instance_id = getattr(pm, "current_profile_instance_id", None)
    pm_lock = getattr(pm, "_lock", None) or contextlib.nullcontext()
    with pm_lock:
        prof = require_profile(name, pm)
        profile = dataclasses.replace(prof) if dataclasses.is_dataclass(prof) else prof
        initial_instance_id = get_instance_id(name) if callable(get_instance_id) else None
    if not control:
        _require_no_cdp_launch_supported(profile)
    if bl.is_running(name):
        raise HTTPException(status_code=409, detail="Browser already running")

    def _verify_launch_snapshot() -> None:
        with pm_lock:
            current = pm.get_profile(name)
            current_instance_id = get_instance_id(name) if callable(get_instance_id) else None
            if (
                current is None
                or current.name != name
                or current_instance_id != initial_instance_id
                or current.engine != profile.engine
                or current.proxy != profile.proxy
                or current.tunnel_id != profile.tunnel_id
                or current.core_version != profile.core_version
            ):
                raise _StaleLaunchProfileError("Profile changed while starting; retry launch")

    on_session_ready, record_launch_ready, record_session_stop = create_session_timestamp_hooks(
        pm, bl, name, log=logger
    )

    def _on_ready() -> None:
        record_launch_ready()
        bus.emit()

    def _on_stop() -> None:
        bus.emit()

    try:
        started = bl.start_thread(
            profile,
            _api_log,
            on_start=_verify_launch_snapshot,
            on_ready=_on_ready,
            on_stop=_on_stop,
            on_session_ready=on_session_ready,
            on_session_stop=record_session_stop,
            **({} if control else {"control": False}),
        )
    except _StaleLaunchProfileError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ProfileBusyError as e:
        raise HTTPException(status_code=409, detail="Profile is busy") from e
    if not started:
        raise HTTPException(status_code=409, detail="Browser already running")
    logger.info("API launched browser for: %s", name)
    bus.emit()

    if not wait:
        response.status_code = 202
        return LaunchResponse(success=True, message=f"Browser launching for '{name}'")

    ok, error = bl.wait_for_launch(name, LAUNCH_WAIT_TIMEOUT)
    if ok:
        return LaunchResponse(success=True, message=f"Browser started for '{name}'")
    if error == "timeout":
        response.status_code = 202
        return LaunchResponse(
            success=True,
            message=f"Browser for '{name}' is still starting",
        )
    response.status_code = 502
    return LaunchResponse(success=False, message=f"Launch failed: {error}")


@router.post(
    "/{name}/stop",
    response_model=SuccessResponse,
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
def stop_browser(
    name: str,
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
    bus: EventBus = Depends(get_event_bus),
) -> SuccessResponse:
    require_profile(name, pm)
    if not bl.is_running(name):
        raise HTTPException(status_code=409, detail="Browser is not running")

    bl.stop_profile(name)
    logger.info("API stopped browser for: %s", name)
    bus.emit()
    return SuccessResponse(message=f"Browser stopped for '{name}'")
