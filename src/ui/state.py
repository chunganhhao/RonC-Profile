import threading
import time

from ..core.strings import get_string, localize_launch_error

PAGE_SIZE_OPTIONS: tuple[int, ...] = (5, 10, 20, 50, 100, 200)
ITEMS_PER_PAGE = 20
_LOG_FLUSH_INTERVAL = 0.15


def _display_log_line(message: str) -> str:
    if "LAUNCH_FAILED:" in message:
        message = localize_launch_error(message)
    return f"> {message}"


class AppState:
    def __init__(self) -> None:
        self.current_page: int = 1
        self.items_per_page: int = ITEMS_PER_PAGE
        self.search_query: str = ""
        self.include_recovery_search: bool = False
        self.log_collapsed: bool = False

        self._log_lines: list[str] = []
        self._loading_profiles: set[str] = set()
        self._stopping_profiles: set[str] = set()
        # Profiles whose last launch exited before it was ready.
        self.failed: dict[str, str] = {}
        self._loading_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._last_log_ui_update: float = 0.0
        self._log_flush_at: float | None = None
        self._refresh_requested = threading.Event()
        self._last_running_snapshot: set[str] = set()
        self._ui_update_lock = threading.Lock()
        self._selected_profiles: set[str] = set()
        self._selection_lock = threading.Lock()

    def is_loading(self, name: str) -> bool:
        with self._loading_lock:
            return name in self._loading_profiles

    def set_loading(self, name: str, value: bool) -> None:
        with self._loading_lock:
            if value:
                self._loading_profiles.add(name)
            else:
                self._loading_profiles.discard(name)

    def is_stopping(self, name: str) -> bool:
        with self._loading_lock:
            return name in self._stopping_profiles

    def set_stopping(self, name: str, value: bool) -> None:
        with self._loading_lock:
            if value:
                self._stopping_profiles.add(name)
            else:
                self._stopping_profiles.discard(name)

    def schedule_refresh(self) -> None:
        self._refresh_requested.set()

    def consume_refresh(self) -> bool:
        if self._refresh_requested.is_set():
            self._refresh_requested.clear()
            return True
        return False

    def add_log(self, message: str) -> bool:
        force = (
            message == get_string("browser_started")
            or message.startswith(get_string("session_ended", name=""))
            or "LAUNCH_FAILED:" in message
            or "Error" in message
        )
        now = time.monotonic()
        with self._log_lock:
            self._log_lines.append(message)
            if force or now - self._last_log_ui_update >= _LOG_FLUSH_INTERVAL:
                self._log_flush_at = now
                return True
            if self._log_flush_at is None:
                self._log_flush_at = self._last_log_ui_update + _LOG_FLUSH_INTERVAL
        return False

    def flush_log(self) -> str | None:
        with self._log_lock:
            now = time.monotonic()
            if self._log_flush_at is None or now < self._log_flush_at:
                return None
            self._log_flush_at = None
            self._last_log_ui_update = now
            return "\n".join(_display_log_line(message) for message in self._log_lines[-50:])

    def get_all_log_lines(self) -> list[str]:
        with self._log_lock:
            return [_display_log_line(message) for message in self._log_lines]

    def toggle_selection(self, name: str) -> None:
        with self._selection_lock:
            if name in self._selected_profiles:
                self._selected_profiles.discard(name)
            else:
                self._selected_profiles.add(name)

    def is_selected(self, name: str) -> bool:
        with self._selection_lock:
            return name in self._selected_profiles

    def selected_names(self) -> set[str]:
        with self._selection_lock:
            return set(self._selected_profiles)

    def clear_selection(self) -> None:
        with self._selection_lock:
            self._selected_profiles.clear()

    def select_all(self, names: list[str]) -> None:
        with self._selection_lock:
            self._selected_profiles.update(names)
