"""Shared helpers for API routes (DRY)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from chrome_engine.release import infer_unbound_chrome_version

from ..core.config import DATA_DIR
from .schemas.profiles import ProfileResponse

if TYPE_CHECKING:
    from ..interfaces import IBrowserLauncher, IProfileManager
    from ..models.profile import Profile


def require_encodable(fields: dict[str, Any]) -> None:
    """Refuse text with unpaired surrogates or excessive nesting before storage."""
    for field, value in fields.items():
        try:
            json.dumps(value, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError as exc:
            raise HTTPException(
                status_code=400, detail=f"{field} contains invalid Unicode characters"
            ) from exc
        except RecursionError as exc:
            raise HTTPException(status_code=400, detail=f"{field} is too deeply nested") from exc


def require_profile(name: str, pm: IProfileManager) -> Profile:
    """The profile, or 404. Use the returned object rather than indexing
    pm.profiles again: a concurrent delete can remove it in between."""
    profile = pm.get_profile(name)
    if profile is None:
        raise HTTPException(status_code=404, detail=f"Profile '{name}' not found")
    return profile


def build_profile_response(
    name: str,
    pm: IProfileManager,
    bl: IBrowserLauncher,
) -> ProfileResponse:
    """Build a ProfileResponse DTO for the given profile name."""
    return profile_response(require_profile(name, pm), bl)


def effective_chrome_core_version(profile: Profile, data_dir: str) -> str | None:
    if profile.engine != "chrome":
        return None
    if profile.core_version:
        return profile.core_version
    try:
        return infer_unbound_chrome_version(Path(data_dir))
    except ValueError:
        return None


def profile_response(profile: Profile, bl: IBrowserLauncher) -> ProfileResponse:
    data_dir = os.path.join(os.getcwd(), DATA_DIR, profile.name)
    return ProfileResponse(
        name=profile.name,
        proxy=profile.proxy,
        tunnel_id=profile.tunnel_id,
        os_type=profile.os_type,
        timezone=profile.timezone,
        locale=profile.locale,
        engine=profile.engine,
        core_version=profile.core_version,
        effective_core_version=effective_chrome_core_version(profile, data_dir),
        group=profile.group,
        tags=profile.effective_tags,
        extension_ids=list(profile.extension_ids),
        display_order=profile.display_order,
        account_uid=profile.account_uid,
        recovery_email=profile.effective_recovery_email or None,
        notes=profile.effective_notes or None,
        start_url=profile.start_url,
        webrtc_mode=profile.webrtc_mode,
        canvas_mode=profile.canvas_mode,
        has_password=bool(profile.account_password),
        has_2fa=bool(profile.two_fa_secret),
        has_backup_codes=bool(profile.backup_codes),
        last_launched_at=profile.last_launched_at,
        last_stopped_at=profile.last_stopped_at,
        data_dir=data_dir,
        is_running=bl.is_running(profile.name),
    )
