import asyncio
from collections.abc import Callable

import flet as ft

from ...core.strings import get_string
from ...interfaces.protocols import IProfileManager
from ...services.profile.manager import (
    ProfileExportUnavailable,
    ProfileImportBusy,
    ProfileImportConflict,
    ProfileStoreChangedError,
)
from ..dialogs import open_export_dialog


async def import_profile(
    file_picker: ft.FilePicker,
    pm: IProfileManager,
    log: Callable[[str], None],
    refresh: Callable[[], None],
) -> list[str]:
    files = await file_picker.pick_files(
        allow_multiple=True,
        allowed_extensions=["zip"],
        dialog_title=get_string("import_profile"),
    )
    ok_count = 0
    errors = []
    for f in files or ():
        if f.path:
            try:
                success, result = await asyncio.to_thread(pm.import_profile, f.path)
            except (ProfileStoreChangedError, OSError) as exc:
                success, result = False, str(exc) or "Profile/store is busy; refresh and retry"
            if success:
                ok_count += 1
                log(get_string("import_success") + f": {result}")
            else:
                if isinstance(result, ProfileImportBusy):
                    errors.append(get_string("import_profile_busy", name=result.name))
                    continue
                if isinstance(result, ProfileImportConflict):
                    result = get_string("import_profile_exists", name=result.name)
                    errors.append(result)
                log(get_string("import_error", error=result))
    if ok_count:
        refresh()
    return errors


def export_profile(
    page: ft.Page,
    file_picker: ft.FilePicker,
    pm: IProfileManager,
    log: Callable[[str], None],
) -> None:
    profiles = pm.list_profiles()
    if not profiles:
        return

    async def on_complete(names: list[str], dir_path: str, include_data: bool) -> str | None:
        errors = []
        for name in names:
            success, result = await asyncio.to_thread(
                pm.export_profile, name, dir_path, include_data
            )
            if success:
                log(get_string("export_success") + f": {result}")
            else:
                log(get_string("export_error", error=result))
                if isinstance(result, ProfileExportUnavailable):
                    errors.append(str(result))
        return "\n".join(errors) or None

    open_export_dialog(page, file_picker, profiles, on_complete)
