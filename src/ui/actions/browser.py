import inspect
import threading
from collections.abc import Callable

from ...core.logging import get_logger
from ...core.strings import ProfileStoreBusyMessage, get_string
from ...interfaces.protocols import IBrowserLauncher, IProfileManager
from ...services.browser.launcher import ProfileBusyError, create_session_timestamp_hooks
from ..state import AppState

logger = get_logger("ui.actions.browser")


def _supports_control_param(bl: IBrowserLauncher) -> bool:
    start_fn = getattr(bl, "start_thread", None)
    if not callable(start_fn):
        return False
    try:
        sig = inspect.signature(start_fn)
    except (TypeError, ValueError):
        return False
    return "control" in sig.parameters or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def launch_or_stop(
    name: str,
    pm: IProfileManager,
    bl: IBrowserLauncher,
    state: AppState,
    log: Callable[[str], None],
) -> None:
    profile = pm.profiles.get(name)
    if not profile or state.is_stopping(name):
        return

    if bl.is_running(name):
        state.set_stopping(name, True)

        def do_stop() -> None:
            try:
                bl.stop_profile(name)
            finally:
                state.failed.pop(name, None)
                state.set_loading(name, False)
                state.set_stopping(name, False)
                state.schedule_refresh()

        try:
            log(get_string("stopping_profile", name=name))
            state.schedule_refresh()
            threading.Thread(target=do_stop, daemon=True).start()
        except Exception:
            state.set_stopping(name, False)
            state.schedule_refresh()
            raise
        return

    try:
        on_session_ready, record_launch_ready, record_session_stop = create_session_timestamp_hooks(
            pm, bl, name, log=logger
        )
    except Exception as exc:
        logger.warning("Failed to prepare launch hooks for %s: %s", name, exc)
        state.failed[name] = str(exc) or get_string("stamp_failed")
        log(get_string("error_starting", error=exc))
        state.schedule_refresh()
        return

    state.set_loading(name, True)
    state.failed.pop(name, None)
    log(get_string("launching_profile", name=name))
    state.schedule_refresh()
    ready = threading.Event()

    def _on_ready() -> None:
        ready.set()
        state.failed.pop(name, None)
        state.set_loading(name, False)
        record_launch_ready()
        state.schedule_refresh()

    def _on_stop() -> None:
        if not ready.is_set() and not state.is_stopping(name):
            state.failed.setdefault(name, get_string("stamp_failed"))
        state.set_loading(name, False)
        state.schedule_refresh()

    def _launch_log(message: str) -> None:
        if "LAUNCH_FAILED:" in message and not state.is_stopping(name):
            reason = (
                ProfileStoreBusyMessage()
                if isinstance(message, ProfileStoreBusyMessage)
                else message.split("LAUNCH_FAILED:", 1)[1].strip()
            )
            state.failed[name] = reason or get_string("stamp_failed")
        log(message)

    try:
        start_kwargs: dict[str, object] = {
            "on_ready": _on_ready,
            "on_stop": _on_stop,
            "on_session_ready": on_session_ready,
            "on_session_stop": record_session_stop,
        }
        if _supports_control_param(bl):
            start_kwargs["control"] = False
        started = bl.start_thread(
            profile,
            _launch_log,
            None,
            **start_kwargs,
        )
    except ProfileBusyError:
        state.set_loading(name, False)
        log(get_string("profile_busy", name=name))
        state.schedule_refresh()
        return
    if not started:
        # Launched elsewhere (API, MCP) since the check above; none of the
        # callbacks will fire for this click.
        state.set_loading(name, False)
        state.schedule_refresh()
