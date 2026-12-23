"""REST API routes for the built-in 2FA Authenticator Vault."""

from __future__ import annotations

import base64
import time
from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from ...services.browser.launcher import BrowserControlError
from ...services.totp.vault import (
    VaultCorruptionError,
    VaultLockedError,
    VaultPassphraseError,
)
from ...utils.qr_decode import (
    MAX_QR_IMAGE_BYTES,
    QRDecodeError,
    QRDecodeUnavailableError,
    QRNotFoundError,
    decode_qr_image_bytes,
)
from ...utils.totp import parse_import_payload
from ..dependencies import (
    get_browser_launcher,
    get_event_bus,
    get_profile_manager,
    get_totp_vault,
)
from ..helpers import require_encodable
from ..schemas.totp import (
    TotpAutofillRequest,
    TotpBackupExportRequest,
    TotpBackupImportRequest,
    TotpDecodeQRRequest,
    TotpEntryCreateRequest,
    TotpEntryUpdateRequest,
    TotpImportTextRequest,
    TotpPasswordUpdateRequest,
    TotpUnlockRequest,
)

if TYPE_CHECKING:
    from ...core.events import EventBus
    from ...interfaces import IBrowserLauncher, IProfileManager
    from ...services.totp.vault import TotpVaultService

router = APIRouter(prefix="/totp", tags=["totp"])


def _handle_vault_error(exc: Exception) -> HTTPException:
    if isinstance(exc, VaultLockedError):
        return HTTPException(status_code=423, detail=str(exc))
    if isinstance(exc, VaultPassphraseError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail=str(exc).strip("'\""))
    if isinstance(exc, VaultCorruptionError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, QRDecodeUnavailableError):
        return HTTPException(status_code=501, detail=str(exc))
    if isinstance(exc, QRNotFoundError):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, QRDecodeError):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


@router.get("/status")
def totp_status(
    vault: TotpVaultService = Depends(get_totp_vault),
    pm: IProfileManager = Depends(get_profile_manager),
) -> dict:
    st = vault.status()
    return {
        **st,
        "unsynced_profiles": vault.count_unsynced_profiles(pm),
    }


@router.get("/entries")
def list_totp_entries(
    profile_name: str | None = None,
    group: str | None = None,
    q: str | None = None,
    favorites_only: bool = False,
    scope: Literal["all", "linked", "standalone"] = Query("all"),
    vault: TotpVaultService = Depends(get_totp_vault),
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
) -> dict:
    try:
        items = vault.list_entries(
            profile_name=profile_name,
            group=group,
            query=q,
            favorites_only=favorites_only,
            linked_only=(scope == "linked"),
            standalone_only=(scope == "standalone"),
        )
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    st = vault.status()
    running = sorted(bl.running_profile_names())
    return {
        "entries": items,
        "total": len(items),
        "locked": False,
        "encrypted": st["encrypted"],
        "groups": st["groups"],
        "unsynced_profiles": vault.count_unsynced_profiles(pm),
        "running_profiles": running,
    }


@router.post("/entries", status_code=201)
def create_totp_entry(
    body: TotpEntryCreateRequest,
    vault: TotpVaultService = Depends(get_totp_vault),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump(exclude_unset=True)
    require_encodable(payload)
    try:
        entry = vault.add_entry(**payload)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return entry.to_public_dict()


@router.patch("/entries/{entry_id}")
def update_totp_entry(
    entry_id: str,
    body: TotpEntryUpdateRequest,
    vault: TotpVaultService = Depends(get_totp_vault),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump(exclude_unset=True)
    require_encodable(payload)
    try:
        entry = vault.update_entry(entry_id, **payload)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return entry.to_public_dict()


@router.delete("/entries/{entry_id}")
def delete_totp_entry(
    entry_id: str,
    vault: TotpVaultService = Depends(get_totp_vault),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    try:
        deleted = vault.delete_entry(entry_id)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail=f"2FA entry '{entry_id}' not found")
    eb.emit()
    return {"deleted": True, "id": entry_id}


@router.get("/entries/{entry_id}/secret")
def get_totp_entry_secret(
    entry_id: str,
    vault: TotpVaultService = Depends(get_totp_vault),
) -> dict:
    try:
        return vault.get_entry_secret(entry_id)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc


@router.post("/entries/{entry_id}/hotp-next")
def increment_hotp_entry(
    entry_id: str,
    vault: TotpVaultService = Depends(get_totp_vault),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    try:
        res = vault.increment_hotp(entry_id)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return res


@router.post("/entries/{entry_id}/autofill")
def autofill_totp_entry(
    entry_id: str,
    body: TotpAutofillRequest,
    vault: TotpVaultService = Depends(get_totp_vault),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
) -> dict:
    require_encodable(body.model_dump())
    try:
        entry = vault.get_entry(entry_id)
        if entry is None:
            raise KeyError(f"2FA entry '{entry_id}' not found")
        running = sorted(bl.running_profile_names())
        target = (body.profile_name or "").strip() or (entry.profile_name or "").strip()
        if not target:
            if len(running) == 1:
                target = running[0]
            elif not running:
                raise HTTPException(
                    status_code=409, detail="No running browser profile to autofill"
                )
            else:
                raise HTTPException(
                    status_code=400,
                    detail="Multiple profiles are running; choose a target profile for autofill",
                )
        if not bl.is_running(target):
            raise HTTPException(
                status_code=409,
                detail=f"Profile '{target}' is not running; launch it before autofilling OTP",
            )
        code, _remaining = vault.get_entry_code(entry_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise _handle_vault_error(exc) from exc

    try:
        res = bl.control(target, "fill_otp", {"code": code, "submit": body.submit})
    except BrowserControlError as exc:
        headers = (
            {"X-Browser-Error-Code": "no_cdp_mode"} if exc.error_code == "no_cdp_mode" else None
        )
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=headers) from exc

    return {
        "filled": True,
        "profile_name": target,
        "mode": res.get("mode", "single"),
        "strategy": res.get("strategy", ""),
        "url": res.get("url", ""),
    }


@router.post("/import")
def import_totp_text(
    body: TotpImportTextRequest,
    vault: TotpVaultService = Depends(get_totp_vault),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    require_encodable(body.model_dump())
    try:
        res = vault.import_text(body.text, group=body.group, profile_name=body.profile_name)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if res["imported"] > 0:
        eb.emit()
    return res


@router.post("/import-profiles")
def import_totp_from_profiles(
    vault: TotpVaultService = Depends(get_totp_vault),
    pm: IProfileManager = Depends(get_profile_manager),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    try:
        res = vault.import_from_profiles(pm)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if res["imported"] > 0:
        eb.emit()
    return res


@router.post("/decode-qr")
def decode_totp_qr(
    body: TotpDecodeQRRequest,
    vault: TotpVaultService = Depends(get_totp_vault),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    require_encodable(body.model_dump())
    raw_b64 = body.image_base64.strip()
    if "," in raw_b64 and raw_b64.startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1]
    try:
        image_bytes = base64.b64decode(raw_b64, validate=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid base64 image: {exc}") from exc
    if len(image_bytes) > MAX_QR_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail="Image exceeds 10 MB limit")

    try:
        payloads = decode_qr_image_bytes(image_bytes)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc

    raw_text = "\n".join(payloads)
    parsed, errors = parse_import_payload(raw_text)
    result: dict = {
        "payloads": payloads,
        "parsed_count": len(parsed),
        "errors": errors,
        "preview": [
            {
                "issuer": p.issuer,
                "account": p.account,
                "otp_type": p.otp_type,
                "algorithm": p.algorithm,
                "digits": p.digits,
                "period": p.period,
            }
            for p in parsed
        ],
        "raw_text": raw_text,
    }
    if body.auto_import:
        try:
            imp = vault.import_text(raw_text, group=body.group, profile_name=body.profile_name)
        except Exception as exc:
            raise _handle_vault_error(exc) from exc
        if imp["imported"] > 0:
            eb.emit()
        result["import_result"] = imp
    return result


@router.post("/lock")
def lock_totp_vault(
    vault: TotpVaultService = Depends(get_totp_vault),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    try:
        vault.lock()
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return vault.status()


@router.post("/unlock")
def unlock_totp_vault(
    body: TotpUnlockRequest,
    vault: TotpVaultService = Depends(get_totp_vault),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    require_encodable(body.model_dump())
    try:
        count = vault.unlock(body.password)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return {**vault.status(), "unlocked_entries": count}


@router.post("/password")
def update_totp_password(
    body: TotpPasswordUpdateRequest,
    vault: TotpVaultService = Depends(get_totp_vault),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    require_encodable(body.model_dump())
    try:
        if body.remove:
            vault.remove_master_password(body.current_password or "")
        else:
            vault.set_master_password(
                body.new_password or "",
                current_password=body.current_password,
            )
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return vault.status()


@router.post("/backup/export")
def export_totp_backup(
    body: TotpBackupExportRequest,
    vault: TotpVaultService = Depends(get_totp_vault),
) -> dict:
    require_encodable(body.model_dump())
    try:
        backup = vault.export_encrypted_backup(body.passphrase)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return {
        "backup": backup,
        "filename": f"ronc-2fa-backup-{stamp}.ronc2fa.json",
    }


@router.post("/backup/import")
def import_totp_backup(
    body: TotpBackupImportRequest,
    vault: TotpVaultService = Depends(get_totp_vault),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    require_encodable(body.model_dump())
    try:
        res = vault.import_encrypted_backup(body.backup, body.passphrase)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if res["imported"] > 0:
        eb.emit()
    return res
