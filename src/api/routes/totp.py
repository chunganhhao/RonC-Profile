"""REST API routes for the built-in 2FA Authenticator Vault."""

from __future__ import annotations

import base64
import re
import time
from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query

from ...services.browser.launcher import BrowserControlError
from ...services.totp.vault import (
    VaultCorruptionError,
    VaultLockedError,
    VaultPairingError,
    VaultPassphraseError,
)
from ...services.vault.crypto import (
    VaultConflictError,
    VaultExportLimitError,
    VaultThrottleError,
    VaultValidationError,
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
    get_vault_coordinator,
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
    from ...services.vault.coordinator import VaultCoordinator

router = APIRouter(prefix="/totp", tags=["totp"])

_SAFE_LOCK_REASONS = frozenset(
    {"session_required", "totp_password_mismatch", "totp_locked", "vault_locked"}
)


def _handle_vault_error(exc: Exception) -> HTTPException:
    if isinstance(exc, VaultValidationError):
        raise exc
    if isinstance(exc, VaultLockedError):
        raw = str(exc)
        headers = {"X-Vault-Reason": raw} if raw in _SAFE_LOCK_REASONS else None
        return HTTPException(status_code=423, detail=raw, headers=headers)
    if isinstance(exc, VaultPassphraseError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, VaultThrottleError):
        return HTTPException(
            status_code=429,
            detail="Too many failed attempts; retry later",
            headers={
                "Retry-After": str(exc.retry_after),
                "X-Vault-Reason": "throttled",
            },
        )
    if isinstance(exc, VaultConflictError):
        return HTTPException(
            status_code=409,
            detail=exc.code,
            headers={"X-Vault-Reason": exc.code},
        )
    if isinstance(exc, VaultPairingError):
        raw = str(exc)
        reason = raw if raw in ("secrets_missing", "totp_missing") else "pairing_conflict"
        return HTTPException(
            status_code=409,
            detail=reason,
            headers={"X-Vault-Reason": reason},
        )
    if isinstance(exc, VaultExportLimitError):
        return HTTPException(
            status_code=413,
            detail=exc.code,
            headers={"X-Vault-Reason": exc.code},
        )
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


def _totp_caller_token(
    x_vault_session: str | None = Header(default=None, alias="X-Vault-Session"),
    x_totp_session: str | None = Header(default=None, alias="X-Totp-Session"),
) -> tuple[str | None, str | None]:
    return (x_vault_session, x_totp_session)


def _require_totp_session_read_poll(
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
) -> str | None:
    """FastAPI dependency: enforce paired session guard (polling-safe, no idle touch)."""
    vault_tok, totp_tok = tokens
    try:
        paired = vc.authorize_totp_route(vault_tok, totp_tok, touch=False)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if not paired:
        return None
    return vault_tok or totp_tok


def _require_totp_session_active(
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
) -> str | None:
    """FastAPI dependency: enforce paired session guard BEFORE route body executes (§22.1)."""
    vault_tok, totp_tok = tokens
    try:
        paired = vc.authorize_totp_route(vault_tok, totp_tok, touch=True)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if not paired:
        return None
    return vault_tok or totp_tok


@router.get("/status")
def totp_status(
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    x_totp_password_op: str | None = Header(default=None, alias="X-Totp-Password-Op"),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    pm: IProfileManager = Depends(get_profile_manager),
) -> dict:
    return vc.get_totp_status(
        tokens[0],
        pm=pm,
        totp_session_token=tokens[1],
        password_op_id=x_totp_password_op,
    )


@router.get("/entries")
def list_totp_entries(
    profile_name: str | None = None,
    group: str | None = None,
    q: str | None = None,
    favorites_only: bool = False,
    scope: Literal["all", "linked", "standalone"] = Query("all"),
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    _auth: str | None = Depends(_require_totp_session_read_poll),
    vault: TotpVaultService = Depends(get_totp_vault),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
) -> dict:
    try:
        with vc.authorized_totp_op(tokens[0], tokens[1], touch=False):
            items = vault.list_entries(
                profile_name=profile_name,
                group=group,
                query=q,
                favorites_only=favorites_only,
                linked_only=(scope == "linked"),
                standalone_only=(scope == "standalone"),
            )
            st = vc.get_totp_status(tokens[0], pm=None, totp_session_token=tokens[1])
            existing_secrets = vault._snapshot_existing_secrets_locked()
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    unsynced_profiles = (
        vault._count_unsynced_profiles_for_secrets(pm, existing_secrets)
        if existing_secrets is not None
        else 0
    )
    running = sorted(bl.running_profile_names())
    return {
        "entries": items,
        "total": len(items),
        "locked": False,
        "encrypted": st["encrypted"],
        "groups": st["groups"],
        "unsynced_profiles": unsynced_profiles,
        "running_profiles": running,
    }


@router.post("/entries", status_code=201)
def create_totp_entry(
    body: TotpEntryCreateRequest,
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    _auth: str | None = Depends(_require_totp_session_active),
    vault: TotpVaultService = Depends(get_totp_vault),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump(exclude_unset=True)
    require_encodable(payload)
    try:
        with vc.authorized_totp_op(tokens[0], tokens[1], touch=True):
            entry = vault.add_entry(**payload)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return entry.to_public_dict()


@router.patch("/entries/{entry_id}")
def update_totp_entry(
    entry_id: str,
    body: TotpEntryUpdateRequest,
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    _auth: str | None = Depends(_require_totp_session_active),
    vault: TotpVaultService = Depends(get_totp_vault),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump(exclude_unset=True)
    require_encodable(payload)
    try:
        with vc.authorized_totp_op(tokens[0], tokens[1], touch=True):
            entry = vault.update_entry(entry_id, **payload)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return entry.to_public_dict()


@router.delete("/entries/{entry_id}")
def delete_totp_entry(
    entry_id: str,
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    _auth: str | None = Depends(_require_totp_session_active),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    try:
        deleted = vc.delete_totp_entry_authorized(tokens[0], tokens[1], entry_id)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail=f"2FA entry '{entry_id}' not found")
    eb.emit()
    return {"deleted": True, "id": entry_id}


@router.get("/entries/{entry_id}/secret")
def get_totp_entry_secret(
    entry_id: str,
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    _auth: str | None = Depends(_require_totp_session_active),
    vault: TotpVaultService = Depends(get_totp_vault),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
) -> dict:
    try:
        with vc.authorized_totp_op(tokens[0], tokens[1], touch=True):
            return vault.get_entry_secret(entry_id)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc


@router.post("/entries/{entry_id}/hotp-next")
def increment_hotp_entry(
    entry_id: str,
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    _auth: str | None = Depends(_require_totp_session_active),
    vault: TotpVaultService = Depends(get_totp_vault),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    try:
        with vc.authorized_totp_op(tokens[0], tokens[1], touch=True):
            res = vault.increment_hotp(entry_id)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return res


@router.post("/entries/{entry_id}/autofill")
def autofill_totp_entry(
    entry_id: str,
    body: TotpAutofillRequest,
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    _auth: str | None = Depends(_require_totp_session_active),
    vault: TotpVaultService = Depends(get_totp_vault),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
) -> dict:
    require_encodable(body.model_dump())
    try:
        # Hold gate only for auth + secret read; release BEFORE browser I/O (#6).
        with vc.authorized_totp_op(tokens[0], tokens[1], touch=True):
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
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    _auth: str | None = Depends(_require_totp_session_active),
    vault: TotpVaultService = Depends(get_totp_vault),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    require_encodable(body.model_dump())
    try:
        with vc.authorized_totp_op(tokens[0], tokens[1], touch=True):
            res = vault.import_text(body.text, group=body.group, profile_name=body.profile_name)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if res["imported"] > 0:
        eb.emit()
    return res


@router.post("/import-profiles")
def import_totp_from_profiles(
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    _auth: str | None = Depends(_require_totp_session_active),
    vault: TotpVaultService = Depends(get_totp_vault),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    pm: IProfileManager = Depends(get_profile_manager),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    # Snapshot profiles before acquiring authorized_totp_op() / store locks.
    profiles = pm.list_profiles()
    try:
        with vc.authorized_totp_op(tokens[0], tokens[1], touch=True):
            res = vault.import_from_profiles(pm, profiles=profiles)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if res["imported"] > 0:
        eb.emit()
    return res


@router.post("/decode-qr")
def decode_totp_qr(
    body: TotpDecodeQRRequest,
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    _auth: str | None = Depends(_require_totp_session_active),
    vault: TotpVaultService = Depends(get_totp_vault),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    require_encodable(body.model_dump())
    raw_b64 = body.image_base64.strip()
    if "," in raw_b64 and raw_b64.startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1]
    try:
        image_bytes = base64.b64decode(re.sub(r"\s+", "", raw_b64), validate=True)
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
            # Revalidate session under gate after QR decoding (#6).
            with vc.authorized_totp_op(tokens[0], tokens[1], touch=True):
                imp = vault.import_text(raw_text, group=body.group, profile_name=body.profile_name)
        except Exception as exc:
            raise _handle_vault_error(exc) from exc
        if imp["imported"] > 0:
            eb.emit()
        result["import_result"] = imp
    return result


@router.post("/lock")
def lock_totp_vault(
    standalone_only: bool = False,
    vault: TotpVaultService = Depends(get_totp_vault),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    pm: IProfileManager = Depends(get_profile_manager),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    # Emergency loopback lock: allowed without session when paired (§12.2 #3).
    try:
        if standalone_only:
            vault.lock(standalone_only=True)
        else:
            vault.lock()
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return vc.get_totp_status(None, pm=pm)


@router.post("/unlock")
def unlock_totp_vault(
    body: TotpUnlockRequest,
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    pm: IProfileManager = Depends(get_profile_manager),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    require_encodable(body.model_dump())
    try:
        with vc.standalone_totp_op():
            paired, res = vc.unlock_totp_api(body.password)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    if paired:
        return {
            **vc.get_totp_status(None, pm=pm, totp_session_token=res["totp_session_token"]),
            **res,
        }
    return {**vc.get_totp_status(None, pm=pm), **res}


@router.post("/password")
def update_totp_password(
    body: TotpPasswordUpdateRequest,
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    x_totp_password_op: str | None = Header(default=None, alias="X-Totp-Password-Op"),
    _auth: str | None = Depends(_require_totp_session_active),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    pm: IProfileManager = Depends(get_profile_manager),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    try:
        with vc.track_standalone_password_op(x_totp_password_op):
            require_encodable(body.model_dump())
            with vc.standalone_totp_op():
                vc.update_totp_password_authorized(
                    tokens[0],
                    tokens[1],
                    body.current_password,
                    body.new_password,
                    remove=body.remove,
                )
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return vc.get_totp_status(None, pm=pm, password_op_id=x_totp_password_op)


@router.post("/password/cancel")
def cancel_totp_password_op(
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    x_totp_password_op: str | None = Header(default=None, alias="X-Totp-Password-Op"),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    pm: IProfileManager = Depends(get_profile_manager),
) -> dict:
    try:
        return vc.cancel_standalone_password_op(
            x_totp_password_op,
            session_token=tokens[0],
            pm=pm,
            totp_session_token=tokens[1],
        )
    except Exception as exc:
        raise _handle_vault_error(exc) from exc


@router.post("/backup/export")
def export_totp_backup(
    body: TotpBackupExportRequest,
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    _auth: str | None = Depends(_require_totp_session_active),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
) -> dict:
    require_encodable(body.model_dump())
    try:
        backup = vc.export_totp_backup_authorized(tokens[0], tokens[1], body.passphrase)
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
    tokens: tuple[str | None, str | None] = Depends(_totp_caller_token),
    _auth: str | None = Depends(_require_totp_session_active),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    require_encodable(body.model_dump())
    try:
        res = vc.import_totp_backup_authorized(tokens[0], tokens[1], body.backup, body.passphrase)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if res["imported"] > 0:
        eb.emit()
    return res
