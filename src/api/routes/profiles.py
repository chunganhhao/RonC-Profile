from __future__ import annotations

import contextlib
import os
import pathlib
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import PlainTextResponse
from pydantic import ValidationError

from ...core.config import (
    DATA_DIR,
    PendingDeleteEntry,
    StorageVolumeUnmountedError,
    format_pending_delete_message,
    require_data_dir_mounted,
    require_no_pending_delete,
    scan_pending_deletes,
)
from ...core.logging import get_logger
from ...core.strings import get_string
from ...models.profile import (
    CANVAS_MODES,
    ENGINES,
    WEBRTC_MODES,
    normalize_backup_codes,
    normalize_tags,
    split_recovery_and_notes,
)
from ...services.browser import chrome_prefetch, cookies, fingerprint
from ...services.browser.launcher import ProfileBusyError
from ...services.browser.lease import StoreLeaseTimeout, multi_store_lease, store_lease
from ...services.profile.manager import ProfileImportBusy
from ...services.proxy.geo_check import check_geo
from ...services.warming.scheduler import WarmingTargetSaveError
from ...utils.proxy_parser import mask_proxy
from ...utils.totp import clean_totp_secret, generate_totp, parse_account_line
from ...utils.validation import (
    start_url_error,
    validate_locale,
    validate_profile_name,
    validate_proxy_format,
    validate_timezone,
)
from ..dependencies import (
    get_browser_launcher,
    get_event_bus,
    get_profile_manager,
    get_tunnel_manager,
)
from ..helpers import (
    build_profile_response,
    profile_response,
    require_encodable,
    require_profile,
)
from ..schemas.common import ErrorResponse, SuccessResponse
from ..schemas.profiles import (
    BackupCodesResponse,
    CookieImportRequest,
    CookieImportResponse,
    DataDirResponse,
    ExportRequest,
    ExportResponse,
    FingerprintResponse,
    ImportRequest,
    ImportResponse,
    PanelProfileListResponse,
    PanelProfileResponse,
    ParseAccountRequest,
    ParseAccountResponse,
    ProfileCreate,
    ProfileListResponse,
    ProfilePasswordResponse,
    ProfileResponse,
    ProfileTotpCodeResponse,
    ProfileTwoFaSecretResponse,
    ProfileUpdate,
)
from ..schemas.proxy import GeoCheckResponse

if TYPE_CHECKING:
    from ...core.events import EventBus
    from ...interfaces import IBrowserLauncher, IProfileManager

logger = get_logger("api.profiles")

router = APIRouter(prefix="/profiles", tags=["profiles"])

_OS_TYPES = ("windows", "macos", "linux")


def _require_os(os_type: str) -> None:
    if os_type not in _OS_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"os_type must be one of: {', '.join(_OS_TYPES)}",
        )


def _require_engine(engine: str) -> None:
    if engine not in ENGINES:
        raise HTTPException(
            status_code=400,
            detail=f"engine must be one of: {', '.join(ENGINES)}",
        )
    if engine == "chrome" and (reason := chrome_prefetch.unsupported_reason()):
        raise HTTPException(status_code=400, detail=f"Chrome engine unavailable here: {reason}")


def _require_tags(tags: list[str] | None) -> None:
    if tags is not None:
        try:
            normalize_tags(tags)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


def _require_backup_codes(backup_codes: str | None) -> None:
    if backup_codes is not None:
        try:
            normalize_backup_codes(backup_codes)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


def _require_geo(timezone: str | None, locale: str | None) -> None:
    for validate, value in ((validate_timezone, timezone), (validate_locale, locale)):
        valid, msg = validate(value or "")
        if not valid:
            raise HTTPException(status_code=400, detail=msg)


def _require_start_url(value: str | None) -> None:
    error = start_url_error(value)
    if error:
        raise HTTPException(status_code=400, detail=get_string(error))


def _require_tunnel_id(value: str | None, tm: object) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if tm is None:
        raise HTTPException(status_code=400, detail="VPN tunnel manager is not configured")
    if not tm.has_tunnel(cleaned):
        raise HTTPException(status_code=400, detail=f"Unknown VPN tunnel '{cleaned}'")
    return cleaned


@contextlib.contextmanager
def _tunnel_profile_tx_lock(pm: object, tm: object, *, needs_tunnel_store: bool):
    """Acquire pm._lock -> tm._lock -> sorted multi_store_lease for atomic tunnel binding."""
    pm_lock = getattr(pm, "_lock", None) or contextlib.nullcontext()
    raw_store = getattr(tm, "store_file", None) if (needs_tunnel_store and tm is not None) else None
    store_file = os.fspath(raw_store) if isinstance(raw_store, (str, os.PathLike)) else None
    tm_lock = (
        getattr(tm, "_lock", None) or contextlib.nullcontext()
        if (needs_tunnel_store and tm is not None)
        else contextlib.nullcontext()
    )
    raw_profiles = getattr(pm, "profiles_file", None)
    profiles_file = (
        os.fspath(raw_profiles) if isinstance(raw_profiles, (str, os.PathLike)) else None
    )
    with pm_lock, tm_lock:
        if store_file is not None and profiles_file is not None:
            with multi_store_lease([profiles_file, store_file], timeout=2.0):
                yield
        elif store_file is not None:
            with store_lease(store_file, timeout=2.0):
                yield
        else:
            yield


@router.get("", response_model=PanelProfileListResponse | ProfileListResponse)
def list_profiles(
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
    panel: bool = False,
) -> PanelProfileListResponse | ProfileListResponse:
    profiles = [profile_response(p, bl) for p in pm.list_profiles()]
    if panel:
        storage_offline = False
        storage_error: str | None = None
        pending_map: dict[str, list[PendingDeleteEntry]] = {}
        known_names = [profile.name for profile in profiles]
        try:
            require_data_dir_mounted(DATA_DIR)
            pending_map = scan_pending_deletes(
                DATA_DIR,
                known_profiles=known_names,
                profiles_file=getattr(pm, "profiles_file", None),
            )
        except StorageVolumeUnmountedError as exc:
            storage_offline = True
            storage_error = str(exc)
        rows = []
        for profile in profiles:
            pending_entries = (
                [] if storage_offline else pending_map.get(profile.name.casefold(), [])
            )
            pending_delete = bool(pending_entries)
            pending_delete_error = (
                format_pending_delete_message(
                    profile.name, os.path.join(DATA_DIR, profile.name), pending_entries
                )
                if pending_entries
                else None
            )
            info = (
                None
                if storage_offline or pending_delete
                else fingerprint.summary(os.path.join(DATA_DIR, profile.name))
            )
            preview = None
            if info is not None:
                with contextlib.suppress(ValidationError):
                    preview = FingerprintResponse(name=profile.name, exists=True, **info)
            rows.append(
                PanelProfileResponse(
                    **profile.model_dump(),
                    proxy_display=mask_proxy(profile.proxy),
                    fingerprint=preview,
                    pending_delete=pending_delete,
                    pending_delete_error=pending_delete_error,
                )
            )
        return PanelProfileListResponse(
            profiles=rows,
            total=len(rows),
            storage_offline=storage_offline,
            storage_error=storage_error,
        )
    return ProfileListResponse(profiles=profiles, total=len(profiles))


@router.post(
    "",
    response_model=ProfileResponse,
    status_code=201,
    responses={400: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
def create_profile(
    body: ProfileCreate,
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
    bus: EventBus = Depends(get_event_bus),
    tm: object = Depends(get_tunnel_manager),
) -> ProfileResponse:
    require_encodable(body.model_dump())
    valid, msg = validate_profile_name(body.name)
    if not valid:
        raise HTTPException(status_code=400, detail=msg)
    _require_os(body.os_type)
    _require_engine(body.engine)
    _require_geo(body.timezone, body.locale)
    _require_tags(body.tags)
    _require_backup_codes(body.backup_codes)

    clean_proxy = (body.proxy or "").strip()
    clean_tunnel = (body.tunnel_id or "").strip()
    if clean_proxy and clean_tunnel:
        raise HTTPException(
            status_code=400,
            detail="Choose either a proxy or a VPN tunnel, not both",
        )
    if clean_proxy:
        valid, msg = validate_proxy_format(clean_proxy)
        if not valid:
            raise HTTPException(status_code=400, detail=msg)
    if (
        body.two_fa_secret
        and body.two_fa_secret.strip()
        and not clean_totp_secret(body.two_fa_secret)
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid 2FA TOTP secret (must be Base32 or standard SHA1/6-digit/30s otpauth://totp URI)",
        )
    _require_start_url(body.start_url)
    if body.webrtc_mode not in WEBRTC_MODES:
        raise HTTPException(
            status_code=400, detail=f"webrtc_mode must be one of: {', '.join(WEBRTC_MODES)}"
        )
    if body.canvas_mode not in CANVAS_MODES:
        raise HTTPException(
            status_code=400, detail=f"canvas_mode must be one of: {', '.join(CANVAS_MODES)}"
        )

    # Strict lock order: pm._lock -> tm._lock -> sorted multi_store_lease.
    try:
        with _tunnel_profile_tx_lock(pm, tm, needs_tunnel_store=bool(clean_tunnel)):
            resolved_tunnel = _require_tunnel_id(clean_tunnel, tm)
            created = pm.add_profile(
                body.name,
                clean_proxy,
                body.os_type,
                body.timezone or None,
                body.locale or None,
                body.engine,
                tunnel_id=resolved_tunnel,
                group=body.group,
                tags=body.tags,
                extension_ids=body.extension_ids,
                display_order=body.display_order,
                account_uid=body.account_uid,
                account_password=body.account_password,
                two_fa_secret=body.two_fa_secret,
                recovery_email=body.recovery_email,
                backup_codes=body.backup_codes,
                notes=body.notes,
                start_url=body.start_url,
                webrtc_mode=body.webrtc_mode,
                canvas_mode=body.canvas_mode,
                initial_fingerprint=body.initial_fingerprint,
            )
    except (BlockingIOError, StoreLeaseTimeout) as exc:
        raise HTTPException(
            status_code=409,
            detail="Profile/store is busy; retry after the current operation finishes",
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not created:
        raise HTTPException(status_code=409, detail="Profile already exists")

    logger.info("API created profile: %s", body.name)
    if body.engine == "chrome":
        chrome_prefetch.start()
    bus.emit()
    return build_profile_response(body.name, pm, bl)


@router.post("/parse-account", response_model=ParseAccountResponse)
def parse_account(body: ParseAccountRequest, response: Response) -> ParseAccountResponse:
    """Parse MMO Quick Paste line (`uid|password|2fa_secret|note` or space-separated)."""
    require_encodable(body.model_dump())
    response.headers["Cache-Control"] = "no-store"
    parsed = parse_account_line(body.text)
    recovery_email, clean_note = split_recovery_and_notes("", parsed["notes"])
    return ParseAccountResponse(
        account_uid=parsed["account_uid"],
        account_password=parsed["account_password"],
        two_fa_secret=parsed["two_fa_secret"],
        recovery_email=recovery_email,
        notes=clean_note,
    )


@router.get(
    "/{name}",
    response_model=ProfileResponse,
    responses={404: {"model": ErrorResponse}},
)
def get_profile(
    name: str,
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
) -> ProfileResponse:
    require_profile(name, pm)
    return build_profile_response(name, pm, bl)


@router.get(
    "/{name}/backup-codes",
    response_model=BackupCodesResponse,
    responses={404: {"model": ErrorResponse}},
)
def get_backup_codes(
    name: str,
    response: Response,
    pm: IProfileManager = Depends(get_profile_manager),
) -> BackupCodesResponse:
    """Explicit on-demand read of a profile's saved 2FA backup codes."""
    profile = require_profile(name, pm)
    response.headers["Cache-Control"] = "no-store"
    return BackupCodesResponse(
        name=profile.name,
        has_backup_codes=bool(profile.backup_codes),
        backup_codes=profile.backup_codes,
    )


@router.get(
    "/{name}/password",
    response_model=ProfilePasswordResponse,
    responses={404: {"model": ErrorResponse}},
)
def get_profile_password(
    name: str,
    response: Response,
    pm: IProfileManager = Depends(get_profile_manager),
) -> ProfilePasswordResponse:
    """Explicit on-demand read of a profile's saved account password."""
    profile = require_profile(name, pm)
    response.headers["Cache-Control"] = "no-store"
    pw = profile.account_password or None
    return ProfilePasswordResponse(
        name=profile.name,
        has_password=bool(pw),
        account_password=pw,
    )


@router.get(
    "/{name}/totp-code",
    response_model=ProfileTotpCodeResponse,
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
def get_profile_totp_code(
    name: str,
    response: Response,
    pm: IProfileManager = Depends(get_profile_manager),
) -> ProfileTotpCodeResponse:
    """Compute the current ephemeral TOTP code for a profile without exposing the raw secret."""
    profile = require_profile(name, pm)
    response.headers["Cache-Control"] = "no-store"
    secret = (profile.two_fa_secret or "").strip()
    if not secret:
        return ProfileTotpCodeResponse(name=profile.name, has_2fa=False)
    res = generate_totp(secret)
    if not res:
        raise HTTPException(status_code=400, detail="Invalid 2FA TOTP secret")
    code, remaining = res
    return ProfileTotpCodeResponse(
        name=profile.name,
        has_2fa=True,
        code=code,
        remaining=remaining,
    )


@router.get(
    "/{name}/two-fa-secret",
    response_model=ProfileTwoFaSecretResponse,
    responses={404: {"model": ErrorResponse}},
)
def get_profile_two_fa_secret(
    name: str,
    response: Response,
    pm: IProfileManager = Depends(get_profile_manager),
) -> ProfileTwoFaSecretResponse:
    """Explicit on-demand read of a profile's saved 2FA TOTP secret."""
    profile = require_profile(name, pm)
    response.headers["Cache-Control"] = "no-store"
    secret = (profile.two_fa_secret or "").strip() or None
    return ProfileTwoFaSecretResponse(
        name=profile.name,
        has_2fa=bool(secret),
        two_fa_secret=secret,
    )


@router.patch(
    "/{name}",
    response_model=ProfileResponse,
    responses={
        400: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
)
def update_profile(
    name: str,
    body: ProfileUpdate,
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
    bus: EventBus = Depends(get_event_bus),
    tm: object = Depends(get_tunnel_manager),
) -> ProfileResponse:
    profile = require_profile(name, pm)
    supplied = body.model_dump(exclude_unset=True)
    require_encodable(supplied)
    _require_tags(body.tags)
    _require_backup_codes(body.backup_codes)

    new_name = supplied.get("name", name)

    if "name" in supplied:
        valid, msg = validate_profile_name(new_name, allow_reserved=(new_name == name))
        if not valid:
            raise HTTPException(status_code=400, detail=msg)
        if new_name != name and bl.is_running(name):
            raise HTTPException(
                status_code=409,
                detail="Stop the browser before renaming",
            )

    if supplied.get("engine") not in (None, profile.engine):
        raise HTTPException(
            status_code=400,
            detail="A profile's engine cannot be changed; create a new profile instead",
        )
    if "os_type" in supplied:
        _require_os(supplied["os_type"])
    _require_geo(supplied.get("timezone"), supplied.get("locale"))

    if (
        "proxy" in supplied
        and "tunnel_id" in supplied
        and (supplied.get("proxy") or "").strip()
        and (supplied.get("tunnel_id") or "").strip()
    ):
        raise HTTPException(
            status_code=400,
            detail="Choose either a proxy or a VPN tunnel, not both",
        )
    if new_proxy := supplied.get("proxy"):
        valid, msg = validate_proxy_format(new_proxy)
        if not valid:
            raise HTTPException(status_code=400, detail=msg)
    if "tunnel_id" in supplied:
        supplied["tunnel_id"] = (supplied.get("tunnel_id") or "").strip() or None
    raw_2fa = supplied.get("two_fa_secret")
    if raw_2fa and raw_2fa.strip() and not clean_totp_secret(raw_2fa):
        raise HTTPException(
            status_code=400,
            detail="Invalid 2FA TOTP secret (must be Base32 or standard SHA1/6-digit/30s otpauth://totp URI)",
        )
    if "start_url" in supplied:
        _require_start_url(supplied.get("start_url"))
    if "webrtc_mode" in supplied and supplied["webrtc_mode"] not in WEBRTC_MODES:
        raise HTTPException(
            status_code=400, detail=f"webrtc_mode must be one of: {', '.join(WEBRTC_MODES)}"
        )
    if "canvas_mode" in supplied and supplied["canvas_mode"] not in CANVAS_MODES:
        raise HTTPException(
            status_code=400, detail=f"canvas_mode must be one of: {', '.join(CANVAS_MODES)}"
        )

    changes = {
        k: supplied[k]
        for k in (
            "name",
            "proxy",
            "tunnel_id",
            "os_type",
            "timezone",
            "locale",
            "group",
            "tags",
            "extension_ids",
            "display_order",
            "account_uid",
            "account_password",
            "two_fa_secret",
            "recovery_email",
            "backup_codes",
            "notes",
            "start_url",
            "webrtc_mode",
            "canvas_mode",
            "initial_fingerprint",
        )
        if k in supplied
    }
    for field, empty in {"notes": "", "account_uid": "", "start_url": "", "tags": []}.items():
        if field in changes and changes[field] is None:
            changes[field] = empty
    exclusive_fn = getattr(bl, "exclusive", None)
    rename_guard = (
        exclusive_fn(name)
        if (new_name != name and callable(exclusive_fn))
        else contextlib.nullcontext()
    )
    has_expected_tunnel = "expected_tunnel_id" in supplied
    expected_tunnel_val = (
        (supplied.get("expected_tunnel_id") or "").strip() if has_expected_tunnel else None
    )
    needs_tunnel_store = bool(
        ("tunnel_id" in changes and changes.get("tunnel_id")) or has_expected_tunnel
    )
    try:
        with rename_guard, _tunnel_profile_tx_lock(pm, tm, needs_tunnel_store=needs_tunnel_store):
            if has_expected_tunnel:
                fresh_profile = require_profile(name, pm)
                if (fresh_profile.tunnel_id or "").strip() != expected_tunnel_val:
                    raise HTTPException(
                        status_code=409,
                        detail="Profile connection route changed; refresh and retry",
                    )
            if "tunnel_id" in changes:
                changes["tunnel_id"] = _require_tunnel_id(changes.get("tunnel_id"), tm)
            if changes.get("tunnel_id") and "proxy" not in changes:
                changes["proxy"] = ""
            elif (changes.get("proxy") or "").strip() and "tunnel_id" not in changes:
                changes["tunnel_id"] = None
            updated = pm.patch_profile(name, **changes)
    except (BlockingIOError, StoreLeaseTimeout) as exc:
        raise HTTPException(
            status_code=409,
            detail="Profile/store is busy; retry after the current operation finishes",
        ) from exc
    except ProfileBusyError as exc:
        raise HTTPException(status_code=409, detail="Stop the browser before renaming") from exc
    except WarmingTargetSaveError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=409, detail="Update failed (name conflict?)")

    logger.info("API updated profile: %s -> %s", name, new_name)
    bus.emit()
    return build_profile_response(new_name, pm, bl)


@router.delete(
    "/{name}",
    response_model=SuccessResponse,
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
def delete_profile(
    name: str,
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
    bus: EventBus = Depends(get_event_bus),
) -> SuccessResponse:
    require_profile(name, pm)
    if bl.is_running(name):
        raise HTTPException(
            status_code=409,
            detail="Stop the browser before deleting",
        )
    exclusive_fn = getattr(bl, "exclusive", None)
    delete_guard = exclusive_fn(name) if callable(exclusive_fn) else contextlib.nullcontext()
    try:
        with delete_guard:
            if bl.is_running(name):
                raise HTTPException(
                    status_code=409,
                    detail="Stop the browser before deleting",
                )
            deleted = pm.delete_profile(name)
    except ProfileBusyError as exc:
        raise HTTPException(
            status_code=409,
            detail="Stop the browser before deleting",
        ) from exc
    if deleted is False:
        raise HTTPException(status_code=404, detail=f"Profile '{name}' not found")
    logger.info("API deleted profile: %s", name)
    bus.emit()
    return SuccessResponse(message=f"Profile '{name}' deleted")


@router.get(
    "/{name}/data-dir",
    response_model=DataDirResponse,
    responses={404: {"model": ErrorResponse}},
)
def get_data_dir(
    name: str,
    pm: IProfileManager = Depends(get_profile_manager),
) -> DataDirResponse:
    require_profile(name, pm)
    require_data_dir_mounted(DATA_DIR)
    data_dir = os.path.join(os.getcwd(), DATA_DIR, name)
    require_no_pending_delete(
        data_dir,
        known_profiles=pm.profiles.keys(),
        profiles_file=getattr(pm, "profiles_file", None),
    )
    return DataDirResponse(
        name=name,
        data_dir=data_dir,
        exists=pathlib.Path(data_dir).exists(),
    )


@router.post(
    "/{name}/export",
    response_model=ExportResponse,
    responses={404: {"model": ErrorResponse}},
)
def export_profile(
    name: str,
    body: ExportRequest,
    pm: IProfileManager = Depends(get_profile_manager),
) -> ExportResponse:
    require_profile(name, pm)
    # "" is the working directory for pathlib; os.path.isdir("") would refuse it.
    if not os.path.isdir(pathlib.Path(body.export_dir)):
        raise HTTPException(status_code=400, detail="export_dir is not a directory")

    success, result = pm.export_profile(name, body.export_dir, body.include_data)
    if success:
        logger.info("API exported profile: %s -> %s", name, result)
        return ExportResponse(success=True, zip_path=result)
    return ExportResponse(success=False, error=result)


@router.post(
    "/import",
    response_model=ImportResponse,
    responses={400: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
def import_profile(
    body: ImportRequest,
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
    bus: EventBus = Depends(get_event_bus),
) -> ImportResponse:
    if not os.path.isfile(body.zip_path):
        raise HTTPException(status_code=400, detail="zip_path is not a file")

    exclusive_fn = getattr(bl, "exclusive", None)
    if callable(exclusive_fn):
        success, result = pm.import_profile(
            body.zip_path,
            body.overwrite,
            target_guard=exclusive_fn,
        )
    else:
        success, result = pm.import_profile(body.zip_path, body.overwrite)
    if isinstance(result, ProfileImportBusy):
        raise HTTPException(
            status_code=409,
            detail="Profile/store is busy; retry after the current operation finishes",
        )
    if success:
        logger.info("API imported profile: %s", result)
        bus.emit()
        return ImportResponse(success=True, profile_name=result)
    return ImportResponse(success=False, error=result)


def _require_stopped(name: str, bl: IBrowserLauncher, action: str) -> None:
    if bl.is_running(name):
        raise HTTPException(status_code=409, detail=f"Stop the browser before {action}")


_BUSY_DETAIL = "Profile is running or busy with another operation"


@router.get(
    "/{name}/cookies",
    response_class=PlainTextResponse,
    responses={
        200: {"content": {"text/plain": {}, "application/json": {}}},
        400: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
)
def export_cookies(
    name: str,
    format: str = Query("json", pattern="^(json|netscape)$"),
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
) -> PlainTextResponse:
    """Export cookies as Cookie-Editor JSON or Netscape cookies.txt."""
    profile = require_profile(name, pm)
    _require_stopped(name, bl, "exporting cookies")
    try:
        with bl.exclusive(name):
            text, count = cookies.export_cookies(name, profile.os_type, format, profile.engine)
    except ProfileBusyError as e:
        raise HTTPException(status_code=409, detail=_BUSY_DETAIL) from e
    except cookies.CookieError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    media = "application/json" if format == "json" else "text/plain"
    return PlainTextResponse(text, media_type=media, headers={"X-Cookie-Count": str(count)})


@router.post(
    "/{name}/cookies",
    response_model=CookieImportResponse,
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
def import_cookies(
    name: str,
    body: CookieImportRequest,
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
) -> CookieImportResponse:
    """Import cookies from JSON or Netscape text into a stopped profile."""
    profile = require_profile(name, pm)
    _require_stopped(name, bl, "importing cookies")
    try:
        with bl.exclusive(name):
            count = cookies.import_cookies(name, profile.os_type, body.content, profile.engine)
    except ProfileBusyError as e:
        raise HTTPException(status_code=409, detail=_BUSY_DETAIL) from e
    except cookies.CookieError as e:
        return CookieImportResponse(success=False, error=str(e))
    logger.info("API imported %d cookies into %s", count, name)
    return CookieImportResponse(success=True, imported=count)


@router.get(
    "/{name}/fingerprint",
    response_model=FingerprintResponse,
    responses={404: {"model": ErrorResponse}},
)
def get_fingerprint(
    name: str,
    pm: IProfileManager = Depends(get_profile_manager),
) -> FingerprintResponse:
    """Show the fingerprint the profile presents on every launch."""
    profile = require_profile(name, pm)
    require_data_dir_mounted(DATA_DIR)
    profile_dir = os.path.join(DATA_DIR, name)
    require_no_pending_delete(
        profile_dir,
        known_profiles=pm.profiles.keys(),
        profiles_file=getattr(pm, "profiles_file", None),
    )
    info = fingerprint.summary(profile_dir)
    if info is None:
        return FingerprintResponse(name=name, exists=False)
    enriched = dict(info)
    saved_fp = fingerprint.load_saved_fingerprint(profile_dir)
    if saved_fp is not None:
        fp_os, fp_dict = saved_fp
        details = fingerprint.extract_details(fp_dict, fp_os)
        for key in (
            "gpu_vendor",
            "gpu_renderer",
            "user_agent",
            "window_inner",
            "color_depth",
            "dpr",
            "audio_sample_rate",
            "fonts_count",
            "trait_hash",
        ):
            if details.get(key) is not None:
                enriched[key] = details[key]
    else:
        persona_path = pathlib.Path(profile_dir) / fingerprint.CHROME_PERSONA_FILE
        if persona_path.exists():
            import json

            with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
                persona_data = json.loads(persona_path.read_text(encoding="utf-8"))
                if isinstance(persona_data, dict):
                    details = fingerprint.extract_chrome_details(
                        persona_data,
                        profile.os_type,
                        core_version=profile.core_version,
                        profile_dir=profile_dir,
                    )
                    for key in (
                        "gpu_vendor",
                        "gpu_renderer",
                        "user_agent",
                        "window_inner",
                        "color_depth",
                        "dpr",
                        "audio_sample_rate",
                        "fonts_count",
                        "trait_hash",
                    ):
                        if details.get(key) is not None:
                            enriched[key] = details[key]
    return FingerprintResponse(name=name, exists=True, **enriched)


@router.delete(
    "/{name}/fingerprint",
    response_model=SuccessResponse,
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
def reset_fingerprint(
    name: str,
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
) -> SuccessResponse:
    """Discard the saved fingerprint; the next launch generates a new device."""
    require_profile(name, pm)
    _require_stopped(name, bl, "resetting the fingerprint")
    profile_dir = os.path.join(DATA_DIR, name)
    from pathlib import Path

    from ...services.browser import cores
    from ...services.browser.lease import profile_lease

    try:
        with bl.exclusive(name), profile_lease(profile_dir):
            cores.require_not_pending_camoufox_migration_by_name(
                pm, name, Path(profile_dir), action="reset fingerprint"
            )
            removed = fingerprint.reset(
                profile_dir,
                profiles_file=getattr(pm, "profiles_file", None),
            )
    except (ProfileBusyError, BlockingIOError, PermissionError) as e:
        raise HTTPException(status_code=409, detail=_BUSY_DETAIL) from e
    except cores.CoreError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    logger.info("API reset fingerprint for %s (existed=%s)", name, removed)
    return SuccessResponse(message=f"Fingerprint reset for '{name}'")


@router.get(
    "/{name}/ip-check",
    response_model=GeoCheckResponse,
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
def check_profile_ip(
    name: str,
    expected_tunnel_id: str | None = Query(default=None),
    pm: IProfileManager = Depends(get_profile_manager),
    tm: object = Depends(get_tunnel_manager),
) -> GeoCheckResponse:
    """Where GeoIP sources place the profile's exit IP vs. the timezone/locale it presents.

    Goes out through the profile's proxy or VPN tunnel to Cloudflare, ipinfo and ip-api (~10s).
    """
    from ...services.tunnels import (
        TunnelBinaryNotInstalledError,
        TunnelError,
        TunnelNotFoundError,
    )

    pm_lock = getattr(pm, "_lock", None) or contextlib.nullcontext()
    with pm_lock:
        profile = require_profile(name, pm)
        snap_name = profile.name
        snap_proxy = profile.proxy
        snap_tunnel_id = profile.tunnel_id
        snap_tz = profile.timezone
        snap_locale = profile.locale
        if (
            expected_tunnel_id is not None
            and (snap_tunnel_id or "").strip() != expected_tunnel_id.strip()
        ):
            raise HTTPException(
                status_code=409,
                detail="Profile connection route changed; refresh and retry IP check",
            )
    data_dir = os.path.join(os.getcwd(), DATA_DIR, snap_name)
    if snap_tunnel_id:
        if tm is None:
            raise HTTPException(status_code=409, detail="VPN tunnel manager is not configured")
        active_proxy = tm.active_proxy_for_profile(snap_name, expected_tunnel_id=snap_tunnel_id)
        if active_proxy:
            return GeoCheckResponse.from_result(
                check_geo(active_proxy, snap_tz, snap_locale, data_dir, https_only=True)
            )
        try:
            with tm.ephemeral_proxy(snap_tunnel_id) as proxy_url:
                return GeoCheckResponse.from_result(
                    check_geo(proxy_url, snap_tz, snap_locale, data_dir, https_only=True)
                )
        except TunnelNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except TunnelBinaryNotInstalledError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except TunnelError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    return GeoCheckResponse.from_result(check_geo(snap_proxy, snap_tz, snap_locale, data_dir))
