from __future__ import annotations

import contextlib
import json
import pathlib
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, Literal

from fastapi import Depends, FastAPI, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict

from chrome_engine.persona import (
    MACOS_CPU_COUNTS_BY_SLOT,
    SEED_MAX,
    WINDOWS_CPU_COUNTS_BY_SLOT,
)
from chrome_engine.release import default_version, host_os

from ..core import preferences
from ..core.config import (
    API_PORT,
    API_TOKEN,
    HEADLESS,
    PendingProfileDeleteError,
    StorageVolumeUnmountedError,
)
from ..core.logging import get_logger
from ..core.version import APP_VERSION
from ..services.browser.camoucat_loader import ensure_camoucat_ready
from ..services.profile.manager import ProfileStoreChangedError
from ..services.vault.crypto import VaultValidationError
from . import mcp_http
from .auth import require_token
from .dependencies import get_update_checker
from .guard import (
    SENSITIVE_422_ALLOWED_FIELDS,
    LocalOnlyGuard,
    VaultSecurityMiddleware,
    is_sensitive_vault_path,
    redact_validation_errors,
)
from .routes import (
    browser_router,
    extensions_router,
    mcp_setup_router,
    page_router,
    profiles_router,
    proxy_router,
    totp_router,
    tunnels_router,
    vault_router,
    warming_router,
)
from .routes.cores import router as cores_router
from .schemas.common import SuccessResponse

if TYPE_CHECKING:
    from ..core.container import Container

logger = get_logger("api")
_WG_422_ALLOWED_FIELDS = frozenset({"body", "name", "config_text"})

API_PREFIX = "/api/v1"
VERSION = APP_VERSION
_PANEL = pathlib.Path(__file__).resolve().parents[1] / "web" / "index.html"
_FONTS = pathlib.Path(__file__).resolve().parents[1] / "assets" / "fonts"
# Served to the panel without a token: it needs them before login.
_FONT_FILES = {f.name: f for f in _FONTS.glob("*.ttf")}


class _PreferencesPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: Literal["en", "vi"] | None = None
    theme: Literal["light", "dark"] | None = None
    accent: Literal["slate", "blue", "green", "orange"] | None = None
    page_size: Literal[5, 10, 20, 50, 100, 200] | None = None


def create_app(
    container: Container,
    self_url: str | None = None,
    preferences_file: str | pathlib.Path | None = None,
) -> FastAPI:
    """Build the FastAPI application.

    `self_url` is where this process's own API is reachable over loopback; the
    MCP endpoint's tools call back into it.
    """
    mcp_route, mcp_lifespan = mcp_http.build(
        self_url or f"http://127.0.0.1:{API_PORT}",
        API_TOKEN,
    )

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        with contextlib.suppress(ImportError):
            ensure_camoucat_ready()
        container.warming_scheduler.start_daemon(
            container.profile_manager,
            container.browser_launcher,
            on_update=container.event_bus.emit,
        )
        try:
            async with mcp_lifespan:
                yield
        finally:
            ws = getattr(container, "warming_scheduler", None)
            bl = getattr(container, "browser_launcher", None)
            tm = getattr(container, "tunnel_manager", None)
            try:
                if ws is not None:
                    ws.stop_daemon()
            finally:
                retain_profiles: set[str] = set()
                try:
                    if bl is not None:
                        begin_shutdown = getattr(bl, "begin_shutdown", None)
                        if callable(begin_shutdown):
                            begin_shutdown()
                        drained = bl.shutdown_all()
                        if drained is False:
                            pending_fn = getattr(bl, "pending_tunnel_profiles", None)
                            if callable(pending_fn):
                                retain_profiles = set(pending_fn())
                finally:
                    if tm is not None:
                        if retain_profiles:
                            tm.shutdown_all(retain_profiles=retain_profiles)
                        else:
                            tm.shutdown_all()

    app = FastAPI(
        lifespan=lifespan,
        title="RonC Profile API",
        description=(
            "REST API for RonC Profile (dual-engine anti-detect browser profile manager). When "
            "RONCPROFILE_API_TOKEN (or legacy FOXPROFILE_API_TOKEN) is set, send it as "
            "`Authorization: Bearer <token>`."
        ),
        version=VERSION,
    )
    app.state.container = container

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        errors = exc.errors()
        if is_sensitive_vault_path(request.url.path):
            # Fixed codes + allowlisted field names only (zero raw secret/key/msg echoes).
            return JSONResponse(
                status_code=422,
                content={"detail": redact_validation_errors(errors)},
            )
        if request.url.path == "/api/v1/tunnels/wireguard":
            # Fixed allowlisted field names only; never echo rejected keys or private keys.
            detail = [
                {
                    "type": error["type"],
                    "loc": [
                        part if part in _WG_422_ALLOWED_FIELDS else "field"
                        for part in error["loc"]
                        if isinstance(part, str)
                    ]
                    or ["body"],
                }
                for error in errors
            ]
            return JSONResponse(status_code=422, content={"detail": detail})
        if request.url.path == "/api/v1/profiles/parse-account":
            # Never echo rejected secrets, passphrases, or request bodies in 422 responses.
            detail = [
                {
                    "type": error["type"],
                    "loc": [
                        part.encode("utf-8", "replace").decode() if isinstance(part, str) else part
                        for part in error["loc"]
                    ],
                    "msg": error["msg"].encode("utf-8", "replace").decode(),
                }
                for error in errors
            ]
            return JSONResponse(status_code=422, content={"detail": detail})
        try:
            detail = jsonable_encoder(errors)
            json.dumps(detail, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, RecursionError):
            # The rejected input (lone surrogate, NaN, deep nesting) cannot be echoed as JSON.
            detail = [
                {
                    "type": error["type"],
                    "loc": [
                        part.encode("utf-8", "replace").decode() if isinstance(part, str) else part
                        for part in error["loc"]
                    ],
                    "msg": error["msg"].encode("utf-8", "replace").decode(),
                }
                for error in errors
            ]
        return JSONResponse(status_code=422, content={"detail": detail})

    @app.exception_handler(ProfileStoreChangedError)
    async def stale_store(_request, exc):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(BlockingIOError)
    async def busy_store(_request, _exc):
        return JSONResponse(
            status_code=409,
            content={"detail": "Profile/store is busy; retry after the current operation finishes"},
        )

    @app.exception_handler(StorageVolumeUnmountedError)
    async def unmounted_storage(_request, exc):
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(VaultValidationError)
    async def vault_validation_error(_request, exc: VaultValidationError):
        field = exc.field if exc.field in SENSITIVE_422_ALLOWED_FIELDS else "body"
        return JSONResponse(
            status_code=422,
            content={"detail": [{"code": exc.code, "field": field}]},
        )

    @app.exception_handler(PendingProfileDeleteError)
    async def pending_delete(_request, exc):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    if not API_TOKEN:
        # Token-less means local-only: block CSRF and DNS rebinding from websites.
        app.add_middleware(LocalOnlyGuard)
    # Added AFTER LocalOnlyGuard so it is OUTERMOST: wraps 401/403/409/413/422/423/429/500.
    app.add_middleware(VaultSecurityMiddleware)

    protected = [Depends(require_token)]
    app.include_router(profiles_router, prefix=API_PREFIX, dependencies=protected)
    app.include_router(browser_router, prefix=API_PREFIX, dependencies=protected)
    app.include_router(page_router, prefix=API_PREFIX, dependencies=protected)
    app.include_router(proxy_router, prefix=API_PREFIX, dependencies=protected)
    app.include_router(tunnels_router, prefix=API_PREFIX, dependencies=protected)
    app.include_router(extensions_router, prefix=API_PREFIX, dependencies=protected)
    app.include_router(totp_router, prefix=API_PREFIX, dependencies=protected)
    app.include_router(vault_router, prefix=API_PREFIX, dependencies=protected)
    app.include_router(warming_router, prefix=API_PREFIX, dependencies=protected)
    app.include_router(mcp_setup_router, prefix=API_PREFIX, dependencies=protected)
    app.include_router(cores_router, prefix=API_PREFIX, dependencies=protected)
    app.router.routes.append(mcp_route)

    @app.get(f"{API_PREFIX}/fingerprint-options", dependencies=protected, tags=["profiles"])
    def fingerprint_options() -> dict:
        """Return OS-coherent screen, GPU, and CPU core options (outside /profiles/{name})."""
        from ..services.browser import fingerprint

        by_os: dict[str, dict] = {}
        for os_name in ("windows", "macos", "linux"):
            gpus = [
                {"vendor": vendor, "renderer": renderer}
                for vendor, renderer in fingerprint.available_gpus(os_name)
            ]
            by_os[os_name] = {
                "screens": list(fingerprint.COMMON_SCREENS.get(os_name, ["auto", "1920x1080"])),
                "gpus": gpus,
                "cores": fingerprint.available_cores(os_name),
            }
        return {"os_options": by_os}

    @app.get(f"{API_PREFIX}/health", response_model=SuccessResponse, tags=["health"])
    def health_check() -> SuccessResponse:
        return SuccessResponse(message="RonC Profile API is running")

    @app.get(f"{API_PREFIX}/info", tags=["health"])
    def info() -> dict:
        """Public, secret-free facts the web panel needs before logging in."""
        return {
            "name": "RonC Profile",
            "version": VERSION,
            "auth_required": bool(API_TOKEN),
            "headless": HEADLESS,
            "host_os": host_os(),
            "chrome_default_version": default_version(),
            "mcp_path": mcp_http.MCP_PATH,
        }

    @app.get(f"{API_PREFIX}/updates", dependencies=protected, tags=["health"])
    def check_updates(
        refresh: bool = False,
        uc=Depends(get_update_checker),
    ) -> JSONResponse:
        """Read-only check against GitHub Releases (cached 6h; never auto-modifies files)."""
        if uc is None:
            from ..services.updates import UpdateCheckerService

            payload = UpdateCheckerService(enabled=False).cached_status()
        else:
            payload = uc.check(refresh=refresh)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    if preferences_file is not None:
        prefs_path = pathlib.Path(preferences_file)

        @app.patch(
            f"{API_PREFIX}/preferences",
            dependencies=protected,
            include_in_schema=False,
        )
        def update_preferences(body: _PreferencesPatch) -> dict[str, Any]:
            saved = preferences.update(
                prefs_path,
                language=body.language,
                theme=body.theme,
                accent=body.accent,
                page_size=body.page_size,
            )
            if saved is None:
                raise HTTPException(status_code=500, detail="Could not save preferences")
            return {
                "language": saved.language,
                "theme": saved.theme,
                "accent": saved.accent,
                "page_size": saved.page_size,
            }

    @app.get("/", include_in_schema=False)
    def panel() -> HTMLResponse:
        hardware = json.dumps(
            {
                "macCpuCounts": MACOS_CPU_COUNTS_BY_SLOT,
                "winCpuCounts": WINDOWS_CPU_COUNTS_BY_SLOT,
                "seedMax": SEED_MAX,
            }
        )
        panel_prefs: dict[str, Any] = {}
        if preferences_file is not None:
            saved = preferences.load(preferences_file)
            panel_prefs = {"persist": True}
            if saved.language is not None:
                panel_prefs["language"] = saved.language
            if saved.theme is not None:
                panel_prefs["theme"] = saved.theme
            if saved.accent is not None:
                panel_prefs["accent"] = saved.accent
            if saved.page_size is not None:
                panel_prefs["page_size"] = saved.page_size
        html = (
            _PANEL.read_text(encoding="utf-8")
            .replace("/* panel hardware */ {}", hardware, 1)
            .replace("/* panel prefs */ {}", json.dumps(panel_prefs), 1)
        )
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @app.get("/assets/fonts/{name}", include_in_schema=False)
    def font(name: str) -> FileResponse:
        path = _FONT_FILES.get(name)
        if path is None:
            raise HTTPException(status_code=404)
        return FileResponse(
            path, media_type="font/ttf", headers={"Cache-Control": "public, max-age=604800"}
        )

    @app.get("/assets/icon.png", include_in_schema=False)
    def brand_icon() -> FileResponse:
        return FileResponse(_FONTS.parent / "icon.png", media_type="image/png")

    @app.get("/assets/logo.png", include_in_schema=False)
    def brand_logo() -> FileResponse:
        return FileResponse(_FONTS.parent / "logo.png", media_type="image/png")

    @app.get("/assets/logo-light.png", include_in_schema=False)
    def brand_logo_light() -> FileResponse:
        return FileResponse(_FONTS.parent / "logo-light.png", media_type="image/png")

    logger.info("FastAPI application created")
    return app
