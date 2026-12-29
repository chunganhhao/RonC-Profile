"""REST API routes for the Unified Secrets Vault V1 (/api/v1/vault/*)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request

from ...services.vault.coordinator import MAX_SETTINGS_SEQ
from ...services.vault.crypto import (
    VaultConflictError,
    VaultCorruptionError,
    VaultExportLimitError,
    VaultLockedError,
    VaultPairingError,
    VaultPassphraseError,
    VaultThrottleError,
    VaultValidationError,
)
from ..dependencies import get_event_bus, get_vault_coordinator
from ..helpers import require_encodable
from ..schemas.vault import (
    VaultBackupExportRequest,
    VaultBackupImportRequest,
    VaultFolderCreateRequest,
    VaultFolderUpdateRequest,
    VaultGeneratePasswordRequest,
    VaultImportRequest,
    VaultItemCreateRequest,
    VaultItemUpdateRequest,
    VaultPasswordChangeRequest,
    VaultRecoverRequest,
    VaultRecoveryKeyGenerateRequest,
    VaultResetRequest,
    VaultResyncTotpRequest,
    VaultSettingsPatchRequest,
    VaultSetupRequest,
    VaultUnlockRequest,
)

if TYPE_CHECKING:
    from ...core.events import EventBus
    from ...services.vault.coordinator import VaultCoordinator

router = APIRouter(prefix="/vault", tags=["vault"])

_SAFE_LOCK_REASONS = frozenset(
    {"session_required", "totp_password_mismatch", "totp_locked", "vault_locked"}
)


def _handle_vault_error(exc: Exception) -> HTTPException:
    if isinstance(exc, VaultValidationError):
        raise exc
    if isinstance(exc, VaultLockedError):
        raw_reason = str(exc)
        reason = raw_reason if raw_reason in _SAFE_LOCK_REASONS else "vault_locked"
        return HTTPException(
            status_code=423,
            detail=reason,
            headers={"X-Vault-Reason": reason},
        )
    if isinstance(exc, VaultPassphraseError):
        return HTTPException(
            status_code=403,
            detail="invalid_passphrase",
            headers={"X-Vault-Reason": "invalid_passphrase"},
        )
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
        return HTTPException(status_code=404, detail="not_found")
    if isinstance(exc, VaultCorruptionError):
        return HTTPException(status_code=400, detail="vault_corrupted")
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail="invalid_request")
    raise exc


def _vault_session(
    x_vault_session: str | None = Header(default=None, alias="X-Vault-Session"),
) -> str | None:
    return x_vault_session


@router.get("/status")
def vault_status(
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
) -> dict:
    return vc.get_vault_status(session_token)


@router.post("/setup")
def vault_setup(
    body: VaultSetupRequest,
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump(exclude_unset=True)
    require_encodable(payload)
    try:
        res = vc.setup(
            body.master_password,
            current_totp_password=body.current_totp_password,
        )
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return {**vc.get_vault_status(res["session_token"]), **res}


@router.post("/unlock")
def vault_unlock(
    body: VaultUnlockRequest,
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump()
    require_encodable(payload)
    try:
        res = vc.unlock(body.password)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return {**vc.get_vault_status(res["session_token"]), **res}


@router.post("/lock")
def vault_lock(
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    # Emergency loopback lock: does not require X-Vault-Session (§12.2 #3).
    vc.lock_all()
    eb.emit()
    return vc.get_vault_status(None)


@router.post("/touch")
def vault_touch(
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
) -> dict:
    try:
        vc.touch_vault_session(session_token)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    return {"touched": True}


@router.post("/password")
def vault_change_password(
    body: VaultPasswordChangeRequest,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump()
    require_encodable(payload)
    try:
        vc.rotate_master_password(session_token, body.current_password, body.new_password)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    # Rotation revokes ALL sessions and requires clean fresh unlock (§12.2 #2).
    return {**vc.get_vault_status(None), "rotated": True}


@router.post("/resync-totp")
def vault_resync_totp(
    body: VaultResyncTotpRequest,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump()
    require_encodable(payload)
    try:
        res = vc.resync_totp(session_token, body.master_password, body.old_totp_password)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return {**vc.get_vault_status(session_token), **res}


@router.post("/recovery-key")
def vault_generate_recovery_key(
    body: VaultRecoveryKeyGenerateRequest,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump()
    require_encodable(payload)
    try:
        res = vc.generate_recovery_key_for_vault(session_token, body.current_password)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return res


@router.post("/recover")
def vault_recover(
    body: VaultRecoverRequest,
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump()
    require_encodable(payload)
    try:
        res = vc.recover_with_recovery_key(body.recovery_key, body.new_password)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return {**vc.get_vault_status(None), **res}


@router.post("/reset")
def vault_reset(
    body: VaultResetRequest,
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump()
    require_encodable(payload)
    try:
        res = vc.reset_archive(body.confirm_text)
    except OSError as exc:
        raise HTTPException(
            status_code=503,
            detail="reset_unverified",
            headers={"X-Vault-Reason": "reset_unverified"},
        ) from exc
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    status = vc.get_vault_status(None)
    if status.get("setup_state") != "fresh":
        raise HTTPException(
            status_code=409,
            detail="reset_unverified",
            headers={"X-Vault-Reason": "reset_unverified"},
        )
    return {**status, **res}


def _parse_optional_int_header(raw_header: str | None, *, min_val: int, code: str) -> int | None:
    if raw_header is None:
        return None
    raw = raw_header.strip()
    if len(raw) > len(str(MAX_SETTINGS_SEQ)) or not raw.isascii() or not raw.isdigit():
        raise VaultValidationError(code, "body")
    value = int(raw)
    if not min_val <= value <= MAX_SETTINGS_SEQ:
        raise VaultValidationError(code, "body")
    return value


@router.patch("/settings")
def vault_update_settings(
    request: Request,
    body: VaultSettingsPatchRequest,
    x_vault_save_seq: str | None = Header(default=None, alias="X-Vault-Save-Seq"),
    x_vault_settings_version: str | None = Header(default=None, alias="X-Vault-Settings-Version"),
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
) -> dict:
    save_seq = _parse_optional_int_header(x_vault_save_seq, min_val=1, code="invalid_save_seq")
    expected_version = _parse_optional_int_header(
        x_vault_settings_version, min_val=0, code="invalid_settings_version"
    )
    try:
        minutes = vc.set_auto_lock_minutes(
            session_token,
            body.auto_lock_minutes,
            save_seq=save_seq,
            order=request.state.vault_settings_order,
            expected_version=expected_version,
        )
        settings_version = vc.last_settings_result_version()
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    return {"auto_lock_minutes": minutes, "settings_version": settings_version}


# --- Items ----------------------------------------------------------------


@router.get("/items")
def list_vault_items(
    item_type: Literal["login", "api_key", "note"] | None = Query(None),
    vault_id: str | None = None,
    tag: str | None = None,
    q: str | None = None,
    favorites_only: bool = False,
    archived: bool = False,
    trash: bool = False,
    watchtower_only: bool = False,
    poll: bool = False,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
) -> dict:
    try:
        items = vc.list_items(
            session_token,
            poll=poll,
            item_type=item_type,
            vault_id=vault_id,
            tag=tag,
            query=q,
            favorites_only=favorites_only,
            archived=archived,
            trash=trash,
            watchtower_only=watchtower_only,
        )
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    return {"items": items, "total": len(items)}


@router.get("/items/{item_id}")
def get_vault_item(
    item_id: str,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
) -> dict:
    try:
        item = vc.get_item(session_token, item_id)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if item is None:
        raise HTTPException(status_code=404, detail="not_found")
    return item


@router.post("/items", status_code=201)
def create_vault_item(
    body: VaultItemCreateRequest,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump(exclude_unset=True)
    require_encodable(payload)
    try:
        item = vc.create_item(session_token, payload)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return item


@router.patch("/items/{item_id}")
def update_vault_item(
    item_id: str,
    body: VaultItemUpdateRequest,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump(exclude_unset=True)
    require_encodable(payload)
    try:
        item = vc.update_item(session_token, item_id, payload)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return item


@router.delete("/items/{item_id}")
def delete_vault_item(
    item_id: str,
    permanent: bool = False,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    try:
        deleted = vc.delete_item(session_token, item_id, permanent=permanent)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="not_found")
    eb.emit()
    return {"deleted": True, "id": item_id, "permanent": permanent}


@router.post("/items/{item_id}/restore")
def restore_vault_item(
    item_id: str,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    try:
        item = vc.restore_item(session_token, item_id)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return item


@router.post("/trash/empty")
def empty_vault_trash(
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    try:
        purged = vc.empty_trash(session_token)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if purged:
        eb.emit()
    return {"purged": purged}


# --- Watchtower & Generator -----------------------------------------------


@router.get("/watchtower")
def vault_watchtower(
    poll: bool = False,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
) -> dict:
    try:
        return vc.watchtower(session_token, poll=poll)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc


@router.post("/generate-password")
def vault_generate_password(
    body: VaultGeneratePasswordRequest,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
) -> dict:
    payload = body.model_dump()
    require_encodable(payload)
    try:
        return vc.generate_password(session_token, **payload)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc


# --- Vault Folders --------------------------------------------------------


@router.get("/vaults")
def list_vault_folders(
    poll: bool = False,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
) -> dict:
    try:
        vaults = vc.list_vaults(session_token, poll=poll)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    return {"vaults": vaults, "total": len(vaults)}


@router.post("/vaults", status_code=201)
def create_vault_folder(
    body: VaultFolderCreateRequest,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump()
    require_encodable(payload)
    try:
        vault = vc.create_vault(session_token, body.name, icon=body.icon)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return vault


@router.patch("/vaults/{vault_id}")
def update_vault_folder(
    vault_id: str,
    body: VaultFolderUpdateRequest,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump(exclude_unset=True)
    require_encodable(payload)
    try:
        vault = vc.update_vault(session_token, vault_id, name=body.name, icon=body.icon)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    eb.emit()
    return vault


@router.delete("/vaults/{vault_id}")
def delete_vault_folder(
    vault_id: str,
    move_to_vault_id: str | None = None,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    try:
        deleted = vc.delete_vault(session_token, vault_id, move_to_vault_id=move_to_vault_id)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="not_found")
    eb.emit()
    return {"deleted": True, "id": vault_id}


# --- Repair & Bulk Import / Unified Encrypted Backup ----------------------


@router.post("/repair-ids")
def vault_repair_ids(
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    try:
        res = vc.repair_incompatible_ids(session_token)
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if res.get("wrote_disk"):
        eb.emit()
    return res


@router.post("/import")
def vault_import_items(
    body: VaultImportRequest,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump()
    require_encodable(payload)
    try:
        res = vc.import_items(
            session_token,
            body.format,
            body.text,
            vault_id=body.vault_id,
            title=body.title,
            environment=body.environment,
            provider=body.provider,
            dry_run=body.dry_run,
            skip_invalid=body.skip_invalid,
            preview_token=body.preview_token,
        )
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if not res.get("dry_run") and res.get("imported", 0) > 0:
        eb.emit()
    return res


@router.post("/backup/export")
def vault_export_backup(
    body: VaultBackupExportRequest,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
) -> dict:
    payload = body.model_dump()
    require_encodable(payload)
    try:
        backup = vc.export_unified_backup(
            session_token,
            body.passphrase,
            include_totp=body.include_totp,
        )
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return {
        "backup": backup,
        "filename": f"ronc-vault-backup-{stamp}.roncvault.json",
    }


@router.post("/backup/import")
def vault_import_backup(
    body: VaultBackupImportRequest,
    session_token: str | None = Depends(_vault_session),
    vc: VaultCoordinator = Depends(get_vault_coordinator),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    payload = body.model_dump()
    require_encodable(payload)
    try:
        res = vc.import_unified_backup(
            session_token,
            body.backup,
            body.passphrase,
            dry_run=body.dry_run,
            conflict_policy=body.conflict_policy,
            preview_token=body.preview_token,
        )
    except Exception as exc:
        raise _handle_vault_error(exc) from exc
    if not res.get("dry_run") and res.get("wrote_disk"):
        eb.emit()
    return res
