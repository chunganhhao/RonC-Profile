"""RonC Profile runner for the Chrome engine.

Same command line and stdout protocol as src/services/browser/runner.py, so
BrowserLauncher can start a Chrome profile exactly like a Camoufox one:

    python -m chrome_engine.runner <name> <proxy> <os> [timezone] [locale]

prints CONTROL:<port>:<token>, then BROWSER_STARTED, and BROWSER_CLOSED when
the last tab closes (or LAUNCH_FAILED: ...). The page-control server, tab
restore and tab snapshots are RonC Profile's own, shared with Camoufox.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import threading
from pathlib import Path
from time import perf_counter
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from chrome_engine import fetch
from chrome_engine.engine import ChromeEngine, EngineError, EngineNotInstalled
from chrome_engine.release import default_version, infer_unbound_chrome_version
from src.core.config import (
    DATA_DIR,
    HEADLESS,
    LOG_DIR,
    LOG_LEVEL,
    RESTORE_TABS,
    PendingProfileDeleteError,
    PinnedStorageRoot,
    StorageVolumeUnmountedError,
    ensure_data_dir,
    require_data_dir_mounted,
    require_no_pending_delete,
    storage_root_identity,
)
from src.core.logging import get_logger, setup_logging
from src.core.strings import LAUNCH_STORE_BUSY_CODE
from src.services.browser import control, session
from src.services.browser.lease import profile_lease, publish_ready_lease_owner
from src.services.browser.process import (
    raise_open_file_limit,
    read_runner_proxy_arg,
    watch_launcher,
)
from src.services.browser.runner import _read_profile_extra, restore_tabs, snapshot_tabs
from src.services.browser.runner import _safe_print as _say
from src.services.browser.timing import launch_stage, report_timing
from src.utils.validation import normalize_start_url

_shutdown = asyncio.Event()


def _compact(exc: BaseException, limit: int = 220) -> str:
    text = " ".join(str(exc).split())
    text = text.split("Call log:", 1)[0].strip()
    return text[:limit] + ("..." if len(text) > limit else "")


_ORIG_FETCH_INSTALL = fetch.install


def _install_progress(cancel_event: threading.Event | None = None) -> fetch.Progress:
    """Report download progress every 10% (the launcher shows these lines in the log)."""
    last = -1

    def report(done: int, total: int) -> None:
        nonlocal last
        if cancel_event is not None and cancel_event.is_set():
            raise fetch.InstallCancelled("Chrome engine install cancelled")
        pct = done * 100 // total if total else 0
        if pct // 10 != last // 10:
            last = pct
            _say(f"Downloading Chrome engine: {pct}% ({done / 1e6:.0f}/{total / 1e6:.0f} MB)")

    return report


async def ensure_installed(version: str | None = None) -> None:
    """Download the pinned default browser build on first use; never silently substitute for legacy."""
    target = version or default_version()
    if fetch.installed_executable(target):
        return
    if target != default_version():
        raise EngineNotInstalled(
            f"Legacy unbound Chrome {target} profile requires installed Chrome {target} "
            f"or a backed-up Core Manager upgrade to {default_version()}"
        )
    _say("Chrome engine is not installed yet; downloading it once...")
    cancel_event = threading.Event()
    install_kwargs: dict[str, Any] = {"progress": _install_progress(cancel_event)}
    if fetch.install is _ORIG_FETCH_INSTALL:
        install_kwargs["cancel_event"] = cancel_event
    install_fut = asyncio.ensure_future(asyncio.to_thread(fetch.install, **install_kwargs))
    try:
        await asyncio.shield(install_fut)
    except asyncio.CancelledError:
        cancel_event.set()
        if not install_fut.done():
            if fetch.install is _ORIG_FETCH_INSTALL:
                with contextlib.suppress(fetch.InstallCancelled, Exception):
                    await install_fut
            else:
                with contextlib.suppress(asyncio.TimeoutError, fetch.InstallCancelled, Exception):
                    await asyncio.wait_for(install_fut, timeout=5.0)
        else:
            with contextlib.suppress(BaseException):
                install_fut.result()
        raise
    except fetch.InstallCancelled as exc:
        raise asyncio.CancelledError() from exc
    _say("Chrome engine installed")


def _headless() -> bool:
    # "virtual" means a hidden Xvfb display for Camoufox; Chrome runs headless instead.
    return HEADLESS in (True, "virtual")


def _no_cdp_enabled() -> bool:
    return os.getenv("RONC_NO_CDP", "").strip().lower() in ("1", "true", "yes")


async def _wait_for_shutdown_signal() -> None:
    try:
        await _shutdown.wait()
    except RuntimeError:
        # In-process multi-asyncio.run() callers may leave module _shutdown bound to a closed loop.
        while not _shutdown.is_set():
            await asyncio.sleep(0.05)


async def _await_until_shutdown(coro: Any) -> Any:
    work_task = asyncio.create_task(coro)
    shutdown_task = asyncio.create_task(_wait_for_shutdown_signal())
    try:
        done, _ = await asyncio.wait(
            [work_task, shutdown_task], return_when=asyncio.FIRST_COMPLETED
        )
        if not work_task.done() and shutdown_task in done:
            work_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await work_task
            raise asyncio.CancelledError()
        return work_task.result()
    finally:
        if not shutdown_task.done():
            shutdown_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await shutdown_task


async def run_browser(
    profile_name: str,
    proxy_str: str,
    os_type: str,
    timezone: str = "",
    locale: str = "",
    core_version: str = "",
) -> int:
    launch_started = perf_counter()
    profile_dir = os.path.join(os.getcwd(), DATA_DIR, profile_name)
    try:
        require_data_dir_mounted(DATA_DIR)
        require_no_pending_delete(profile_dir)
    except (StorageVolumeUnmountedError, PendingProfileDeleteError) as exc:
        _say(f"LAUNCH_FAILED: {_compact(exc, 220)}")
        return 1
    proxy = proxy_str if proxy_str and proxy_str != "None" else None
    with launch_stage("profile_metadata"):
        extra = _read_profile_extra(profile_name)
    if extra.get("core_version"):
        core_version = extra["core_version"]
    try:
        effective_version = core_version or infer_unbound_chrome_version(Path(profile_dir))
    except ValueError as exc:
        _say(f"LAUNCH_FAILED: {_compact(exc, 220)}")
        return 1
    engine_kwargs: dict[str, object] = {"version": effective_version}
    if core_version:
        try:
            from src.services.browser.cores import bound_executable

            with launch_stage("core_resolve"):
                engine_kwargs["executable"] = bound_executable("chrome", core_version)
        except (ValueError, OSError, RuntimeError) as exc:
            _say(f"LAUNCH_FAILED: {_compact(exc, 220)}")
            return 1
    elif effective_version != default_version():
        try:
            from src.services.browser.cores import resolve_legacy_unbound_chrome_executable

            with launch_stage("core_resolve"):
                legacy_exe = resolve_legacy_unbound_chrome_executable(effective_version)
            if legacy_exe is not None:
                engine_kwargs["executable"] = legacy_exe
        except (ValueError, OSError, RuntimeError) as exc:
            _say(f"LAUNCH_FAILED: {_compact(exc, 220)}")
            return 1
    if extra.get("webrtc_mode") == "disable":
        engine_kwargs["block_webrtc"] = True
    no_cdp = _no_cdp_enabled()
    if no_cdp:
        saved_urls = session.load(profile_dir) if RESTORE_TABS else []
        start_url = normalize_start_url(extra.get("start_url"))
        fallback_urls = saved_urls or (session.restorable([start_url]) if start_url else [])
        engine_kwargs["control"] = False
        engine_kwargs["restore_last_session"] = bool(RESTORE_TABS)
        engine_kwargs["startup_urls"] = fallback_urls
    try:
        from src.services.browser.extensions import ExtensionService

        raw_ext_ids = extra.get("extension_ids")
        ext_paths, pinned_ids, unpinned_ids = ExtensionService().resolve_for_profile(
            [str(x) for x in raw_ext_ids if x] if isinstance(raw_ext_ids, list) else None
        )
        if ext_paths:
            engine_kwargs["extensions"] = ext_paths
        if pinned_ids:
            engine_kwargs["pinned_extension_ids"] = pinned_ids
        if unpinned_ids:
            engine_kwargs["unpinned_extension_ids"] = unpinned_ids
    except Exception as exc:
        get_logger("chrome.runner").warning(
            "Failed to resolve extensions for %s: %s", profile_name, exc
        )
        if extra.get("extension_ids"):
            _say(f"Warning: Could not load configured extensions ({_compact(exc, 160)})")
    engine = ChromeEngine(
        profile_dir,
        platform=os_type,
        proxy=proxy,
        headless=_headless(),
        # "" keeps the timezone / locale following the proxy's exit IP.
        timezone=timezone,
        locale=locale,
        **engine_kwargs,
    )
    shutdown_pre_set = _shutdown.is_set()
    _say(f"Starting Chrome engine for {profile_name}...")
    try:
        if not core_version and "executable" not in engine_kwargs:
            with launch_stage("install_check"):
                if effective_version == default_version():
                    await _await_until_shutdown(ensure_installed())
                else:
                    await _await_until_shutdown(ensure_installed(effective_version))
        if not shutdown_pre_set and _shutdown.is_set():
            _say("LAUNCH_CANCELLED")
            await engine.stop()
            return 1

        def _prepare_storage() -> None:
            require_no_pending_delete(profile_dir)
            data_root = ensure_data_dir(DATA_DIR)
            with PinnedStorageRoot(
                data_root,
                mount_check=require_data_dir_mounted,
                identity_fn=storage_root_identity,
            ) as pinned:
                pinned.clear_resolved_import_journals((profile_name,), strict=True)

        if hasattr(engine, "_before_profile_access"):
            engine._before_profile_access = _prepare_storage
        else:
            _prepare_storage()
        with launch_stage("browser_start"):
            context = await _await_until_shutdown(engine.start())
    except asyncio.CancelledError:
        _say("LAUNCH_CANCELLED")
        await engine.stop()
        return 1
    except Exception as e:
        get_logger("chrome.runner").exception("Chrome launch failed")
        reason = _compact(e) if isinstance(e, EngineError) else f"{type(e).__name__}: {_compact(e)}"
        _say(f"LAUNCH_FAILED: {reason}")
        await engine.stop()
        return 1

    try:
        if not shutdown_pre_set and _shutdown.is_set():
            _say("LAUNCH_CANCELLED")
            return 1
        for warning in engine.warnings:
            _say(f"Warning: {warning}")
        if context is None:
            native_proc = engine.native_process
            if native_proc is None:
                raise RuntimeError("Native browser process missing after ChromeEngine.start()")
            try:
                publish_ready_lease_owner(profile_dir)
            except OSError as exc:
                _say(f"LAUNCH_FAILED: {_compact(exc, 220)}")
                return 1
            # CONTROL must precede BROWSER_STARTED (see the Camoufox runner).
            _say("CONTROL:NONE")
            report_timing("launch_ready_total", launch_started)
            _say("BROWSER_STARTED")

            native_wait_task = asyncio.create_task(native_proc.wait())
            shutdown_task = asyncio.create_task(_shutdown.wait())
            done, pending = await asyncio.wait(
                [native_wait_task, shutdown_task], return_when=asyncio.FIRST_COMPLETED
            )
            exited_rc: int | None = None
            if native_wait_task in done:
                exited_rc = native_wait_task.result()
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await engine.stop()
            final_rc = getattr(engine, "native_exit_code", None)
            if final_rc is None:
                final_rc = exited_rc
            if final_rc is None:
                final_rc = getattr(native_proc, "returncode", None)
            if getattr(engine, "native_stop_forced", False):
                _say("Warning: Browser forced to stop; recent profile writes may not be saved")
                return 1
            if final_rc not in (0, None):
                _say(
                    f"Warning: Browser exited unexpectedly (code {final_rc}); "
                    "recent profile writes may not be saved"
                )
                return 1
            if native_wait_task in done:
                _say("BROWSER_CLOSED")
            return 0

        with launch_stage("restore_tabs"):
            if not context.pages:
                await context.new_page()
            restored = 0
            saved_urls = []
            if RESTORE_TABS:
                saved_urls = session.load(profile_dir)
                restored = await restore_tabs(context, saved_urls)
                if restored:
                    _say(f"Restored {restored} tab(s)")
            start_url = normalize_start_url(extra.get("start_url"))
            if not restored and start_url:
                if saved_urls:
                    failed_pages = list(context.pages)
                    await context.new_page()
                    for page in failed_pages:
                        await page.close()
                await restore_tabs(context, session.restorable([start_url]))

        close_event = asyncio.Event()

        def on_page_close(_page: object) -> None:
            if not [p for p in context.pages if not p.is_closed()]:
                close_event.set()

        def watch(page: object) -> None:
            page.on("close", on_page_close)

        for page in context.pages:
            watch(page)
        context.on("page", watch)
        context.on("close", lambda _: close_event.set())

        with launch_stage("control_ready"):
            control_runner, port, token = await control.serve(context)
        try:
            publish_ready_lease_owner(profile_dir)
        except OSError as exc:
            await control_runner.cleanup()
            _say(f"LAUNCH_FAILED: {_compact(exc, 220)}")
            return 1
        # CONTROL must precede BROWSER_STARTED (see the Camoufox runner).
        _say(f"CONTROL:{port}:{token}")
        report_timing("launch_ready_total", launch_started)
        _say("BROWSER_STARTED")

        snapshot_task = (
            asyncio.create_task(snapshot_tabs(context, profile_dir, close_event))
            if RESTORE_TABS
            else None
        )
        close_task = asyncio.create_task(close_event.wait())
        shutdown_task = asyncio.create_task(_shutdown.wait())
        done, pending = await asyncio.wait(
            [close_task, shutdown_task], return_when=asyncio.FIRST_COMPLETED
        )
        if close_task in done:
            _say("BROWSER_CLOSED")
        elif RESTORE_TABS:
            session.save(profile_dir, [p.url for p in context.pages if not p.is_closed()])
        if snapshot_task:
            snapshot_task.cancel()
        await control_runner.cleanup()
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        return 0
    finally:
        await engine.stop()


async def _async_main(argv: list[str]) -> int:
    loop = asyncio.get_running_loop()
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, _shutdown.set)
    except NotImplementedError:
        pass
    args = argv[:5]
    args += [""] * (5 - len(args))
    try:
        args[1] = read_runner_proxy_arg(args[1])
    except ValueError as exc:
        _say(f"LAUNCH_FAILED: {_compact(exc, 220)}")
        return 1
    managed = watch_launcher(_shutdown)
    from src.services.browser.cores import ProfileStoreBusyError, launch_binding

    with profile_lease(os.path.join(os.getcwd(), DATA_DIR, argv[0]), session_owner=""):
        try:
            with launch_stage("launch_binding"):
                version = launch_binding(
                    args[0],
                    "chrome",
                    argv[5] if len(argv) > 5 else "",
                    require_store=bool(managed),
                )
        except ProfileStoreBusyError as exc:
            _say(f"LAUNCH_FAILED: {LAUNCH_STORE_BUSY_CODE if managed else exc}")
            return 1
        except (ValueError, OSError, RuntimeError) as exc:
            _say(f"LAUNCH_FAILED: {_compact(exc, 220)}")
            return 1
        if _shutdown.is_set():
            _say("LAUNCH_CANCELLED")
            return 1
        return await run_browser(*args, version)


def main() -> int:
    raise_open_file_limit()
    try:
        logger = setup_logging(LOG_DIR, getattr(logging, LOG_LEVEL, logging.INFO), console=False)
    except OSError:
        logger = get_logger()
        logger.addHandler(logging.NullHandler())
    logger.propagate = False
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if len(sys.argv) < 4:
        _say("Usage: python -m chrome_engine.runner <name> <proxy> <os> [timezone] [locale]")
        return 1
    try:
        return asyncio.run(_async_main(sys.argv[1:]))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
