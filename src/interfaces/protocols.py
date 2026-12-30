from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any, Protocol

from ..models.profile import Profile


class IProfileManager(Protocol):
    profiles: dict[str, Profile]

    def add_profile(
        self,
        name: str,
        proxy: str,
        os_type: str,
        timezone: str | None = None,
        locale: str | None = None,
        engine: str = "camoufox",
        *,
        tunnel_id: str | None = None,
        group: str | None = None,
        tags: list[str] | None = None,
        extension_ids: list[str] | None = None,
        display_order: int | None = None,
        account_uid: str | None = None,
        account_password: str | None = None,
        two_fa_secret: str | None = None,
        recovery_email: str | None = None,
        backup_codes: str | None = None,
        notes: str | None = None,
        start_url: str | None = None,
        webrtc_mode: str = "proxy",
        canvas_mode: str = "auto",
        initial_fingerprint: dict[str, Any] | None = None,
    ) -> bool: ...

    def update_profile(
        self,
        original_name: str,
        new_name: str,
        new_proxy: str,
        new_os: str,
        new_timezone: str | None = None,
        new_locale: str | None = None,
        *,
        tunnel_id: Any = ...,
        group: str | None = None,
        tags: list[str] | None = None,
        extension_ids: list[str] | None = None,
        display_order: int | None = None,
        account_uid: str | None = None,
        account_password: str | None = None,
        two_fa_secret: str | None = None,
        recovery_email: str | None = None,
        backup_codes: str | None = None,
        notes: str | None = None,
        start_url: str | None = None,
        webrtc_mode: str | None = None,
        canvas_mode: str | None = None,
        initial_fingerprint: dict[str, Any] | None = None,
    ) -> bool: ...

    def patch_profile(self, original_name: str, **changes: Any) -> bool: ...

    def delete_profile(self, name: str) -> bool: ...

    def list_profiles(self) -> list[Profile]: ...

    def set_extension_assignments(self, extension_id: str, profile_names: set[str]) -> int: ...

    def get_profile(self, name: str) -> Profile | None: ...

    def export_profile(
        self,
        name: str,
        export_path: str,
        include_data: bool = True,
    ) -> tuple[bool, str]: ...

    def import_profile(
        self,
        zip_path: str,
        overwrite: bool = False,
        *,
        target_guard: Callable[[str], AbstractContextManager[Any]] | None = None,
    ) -> tuple[bool, str]: ...


class IBrowserLauncher(Protocol):
    def start_thread(
        self,
        profile: Profile,
        log_callback: Callable[[str], None],
        on_start: Callable[[], None] | None = None,
        on_ready: Callable[[], None] | None = None,
        on_stop: Callable[[], None] | None = None,
        *,
        headless: bool | None = None,
        control: bool = True,
        on_session_ready: Callable[..., None] | None = None,
        on_session_stop: Callable[[float], None] | None = None,
    ) -> bool: ...

    def stop_profile(self, profile_name: str, timeout: int = 8) -> bool: ...

    def running_profile_names(self) -> set[str]: ...

    def running_count(self) -> int: ...

    def is_running(self, profile_name: str) -> bool: ...

    def exclusive(self, profile_name: str) -> AbstractContextManager[None]: ...

    def control(
        self,
        profile_name: str,
        action: str,
        params: dict[str, Any] | None = None,
        timeout: float = 60,
    ) -> Any: ...

    def wait_for_launch(
        self,
        profile_name: str,
        timeout: float,
    ) -> tuple[bool, str | None]: ...


class IProxyService(Protocol):
    def check_proxy_sync(
        self,
        proxy_str: str,
        timeout: int = 10,
    ) -> tuple[bool, str]: ...
