"""Control the pages of a running profile: navigate, read, click, type, capture."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import aiohttp
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse

from ...services.browser.control import TOKEN_HEADER
from ...services.browser.launcher import BrowserControlError
from ..dependencies import get_browser_launcher, get_profile_manager
from ..helpers import require_encodable, require_profile
from ..schemas.page import (
    ClickAtRequest,
    ClickRequest,
    EvaluateRequest,
    KeyboardTypeRequest,
    NavigateRequest,
    PressRequest,
    ScrollRequest,
    TabNewRequest,
    TabSelectRequest,
    TargetPageRequest,
    TypeRequest,
    WaitRequest,
)

if TYPE_CHECKING:
    from ...interfaces import IBrowserLauncher, IProfileManager

router = APIRouter(prefix="/browser/{name}/page", tags=["page"])


def _run(
    name: str,
    pm: IProfileManager,
    bl: IBrowserLauncher,
    action: str,
    params: dict[str, Any] | None = None,
    *,
    target_page_id: str | None = None,
) -> Any:
    require_profile(name, pm)
    if target_page_id is not None:
        require_encodable({"target_page_id": target_page_id})
        if not target_page_id.strip():
            raise HTTPException(status_code=400, detail="target_page_id must be a non-empty string")
    try:
        if target_page_id is not None:
            return bl.control(name, action, params or {}, target_page_id=target_page_id)
        return bl.control(name, action, params or {})
    except BrowserControlError as e:
        headers = {"X-Browser-Error-Code": e.error_code} if e.error_code else None
        raise HTTPException(status_code=e.status, detail=str(e), headers=headers) from e


_PM = Depends(get_profile_manager)
_BL = Depends(get_browser_launcher)


@router.post("/navigate")
def navigate(name: str, body: NavigateRequest, pm=_PM, bl=_BL) -> dict:
    """Open a URL (http, https or about:) in the active tab."""
    return _run(
        name,
        pm,
        bl,
        "navigate",
        body.model_dump(exclude={"target_page_id"}),
        target_page_id=body.target_page_id,
    )


@router.post("/back")
def back(
    name: str,
    body: TargetPageRequest | None = Body(default=None),
    pm=_PM,
    bl=_BL,
) -> dict:
    return _run(
        name,
        pm,
        bl,
        "back",
        target_page_id=body.target_page_id if body is not None else None,
    )


@router.post("/reload")
def reload(
    name: str,
    body: TargetPageRequest | None = Body(default=None),
    pm=_PM,
    bl=_BL,
) -> dict:
    """Reload the active tab (HTTP, HTTPS, or about:blank)."""
    return _run(
        name,
        pm,
        bl,
        "reload",
        target_page_id=body.target_page_id if body is not None else None,
    )


@router.get("/snapshot")
def snapshot(name: str, max_chars: int = Query(40_000, ge=500, le=200_000), pm=_PM, bl=_BL) -> dict:
    """Accessibility tree of the active tab, the best view for choosing selectors."""
    return _run(name, pm, bl, "snapshot", {"max_chars": max_chars})


@router.get("/text")
def text(
    name: str,
    selector: str = "body",
    max_chars: int = Query(40_000, ge=500, le=200_000),
    pm=_PM,
    bl=_BL,
) -> dict:
    return _run(name, pm, bl, "text", {"selector": selector, "max_chars": max_chars})


@router.post("/click")
def click(name: str, body: ClickRequest, pm=_PM, bl=_BL) -> dict:
    """Click the first element matching a Playwright selector (CSS, text=, role=)."""
    return _run(name, pm, bl, "click", body.model_dump())


@router.post("/type")
def type_text(name: str, body: TypeRequest, pm=_PM, bl=_BL) -> dict:
    return _run(name, pm, bl, "type", body.model_dump())


@router.post("/press")
def press(name: str, body: PressRequest, pm=_PM, bl=_BL) -> dict:
    return _run(
        name,
        pm,
        bl,
        "press",
        body.model_dump(exclude={"target_page_id"}),
        target_page_id=body.target_page_id,
    )


@router.post("/click-at")
def click_at(name: str, body: ClickAtRequest, pm=_PM, bl=_BL) -> dict:
    """Click viewport coordinates (as on a non-full-page screenshot)."""
    return _run(
        name,
        pm,
        bl,
        "click_at",
        body.model_dump(exclude={"target_page_id"}),
        target_page_id=body.target_page_id,
    )


@router.post("/keyboard")
def keyboard_type(name: str, body: KeyboardTypeRequest, pm=_PM, bl=_BL) -> dict:
    """Type text into the focused element."""
    return _run(
        name,
        pm,
        bl,
        "keyboard_type",
        body.model_dump(exclude={"target_page_id"}),
        target_page_id=body.target_page_id,
    )


@router.post("/scroll")
def scroll_page(name: str, body: ScrollRequest, pm=_PM, bl=_BL) -> dict:
    """Scroll the active tab smoothly."""
    return _run(
        name,
        pm,
        bl,
        "scroll",
        body.model_dump(exclude={"target_page_id"}),
        target_page_id=body.target_page_id,
    )


@router.post("/wait")
def wait_for(name: str, body: WaitRequest, pm=_PM, bl=_BL) -> dict:
    return _run(name, pm, bl, "wait_for", body.model_dump())


class _ManagedStreamingResponse(StreamingResponse):
    """Guarantees upstream cleanup even if ASGI send fails before body iteration starts."""

    def __init__(
        self,
        content: Any,
        *,
        cleanup: Callable[[], Awaitable[None]],
        media_type: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(content, media_type=media_type, headers=headers)
        self._cleanup = cleanup

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._cleanup()


@router.get("/stream")
async def stream_page(name: str, pm=_PM, bl=_BL) -> Response:
    """Proxy CDP Page.startScreencast SSE frames from the running browser's control server."""
    require_profile(name, pm)
    get_endpoint = getattr(bl, "control_endpoint", None)
    if not callable(get_endpoint):
        return Response(status_code=501)
    try:
        port, token = get_endpoint(name)
    except BrowserControlError as e:
        headers = {"X-Browser-Error-Code": "no_cdp_mode"} if e.error_code == "no_cdp_mode" else None
        raise HTTPException(status_code=e.status, detail=str(e), headers=headers) from e

    session = aiohttp.ClientSession(trust_env=False)
    try:
        upstream = await session.get(
            f"http://127.0.0.1:{port}/screencast",
            headers={TOKEN_HEADER: token},
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=5.0, sock_read=15.0),
        )
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        await session.close()
        raise HTTPException(status_code=502, detail=f"Stream unavailable: {e}") from e
    except BaseException:
        await session.close()
        raise

    if upstream.status != 200:
        status = upstream.status
        upstream.release()
        await session.close()
        return Response(status_code=status)

    cleaned = False

    async def _cleanup() -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        try:
            upstream.release()
        finally:
            await session.close()

    async def _gen():
        try:
            async for chunk in upstream.content.iter_any():
                if chunk:
                    yield chunk
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return
        finally:
            await _cleanup()

    return _ManagedStreamingResponse(
        _gen(),
        cleanup=_cleanup,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/screenshot", responses={200: {"content": {"image/png": {}}}})
def screenshot(
    name: str,
    full_page: bool = False,
    format: str = Query("png", pattern="^(png|json)$"),
    pm=_PM,
    bl=_BL,
) -> Any:
    """PNG of the active tab; `format=json` returns it base64-encoded with url and title."""
    result = _run(
        name,
        pm,
        bl,
        "screenshot",
        {"full_page": full_page, "include_tabs_revision": format == "png"},
    )
    if format == "json":
        return result
    headers = {"Cache-Control": "no-store"}
    if "tabs_revision" in result:
        headers["X-Viewer-Tabs-Revision"] = result["tabs_revision"]
    if "page_id" in result:
        headers["X-Viewer-Page-Id"] = result["page_id"]
    return Response(
        base64.b64decode(result["png_base64"]),
        media_type="image/png",
        headers=headers,
    )


@router.post("/evaluate")
def evaluate(name: str, body: EvaluateRequest, pm=_PM, bl=_BL) -> dict:
    """Run JavaScript in the active tab and return its JSON-serialisable result."""
    return _run(name, pm, bl, "evaluate", body.model_dump())


@router.get("/tabs")
def tabs(name: str, pm=_PM, bl=_BL) -> dict:
    return _run(name, pm, bl, "tabs")


@router.post("/tabs")
def tab_new(name: str, body: TabNewRequest, pm=_PM, bl=_BL) -> dict:
    return _run(name, pm, bl, "tab_new", body.model_dump())


@router.post("/tabs/{index}/select")
def tab_select(
    name: str,
    index: int,
    body: TabSelectRequest | None = Body(default=None),
    pm=_PM,
    bl=_BL,
) -> dict:
    params: dict[str, Any] = {"index": index}
    if body is not None and body.page_id is not None:
        require_encodable({"page_id": body.page_id})
        if not body.page_id.strip():
            raise HTTPException(status_code=400, detail="page_id must be a non-empty string")
        params["page_id"] = body.page_id
    return _run(name, pm, bl, "tab_select", params)


@router.delete("/tabs/{index}")
def tab_close(name: str, index: int, pm=_PM, bl=_BL) -> dict:
    return _run(name, pm, bl, "tab_close", {"index": index})
