"""Read or write a stopped profile's cookies through its headless browser engine.

Run as a subprocess (like runner.py) so the async browser gets its own event
loop. Usage:
    python cookie_tool.py export <profile> <os> [engine]
    python cookie_tool.py import <profile> <os> [engine]   (Playwright cookies JSON on stdin)

engine is "camoufox" (default) or "chrome".

The last stdout line is "RESULT:<json>".
"""

import asyncio
import contextlib
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(
    0,
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
)

from src.core.config import (
    DATA_DIR,
    PinnedStorageRoot,
    ensure_data_dir,
    require_data_dir_mounted,
    require_no_pending_delete,
    storage_root_identity,
)
from src.models.profile import ENGINES
from src.services.browser.camoucat_loader import ensure_camoucat_ready
from src.services.browser.cores import (
    CoreError,
    ProfileStoreBusyError,
    cleanup_stale_transient_lockfiles,
    ensure_pinned_new_profile_dir,
    resolve_camoufox_launch_target,
    verify_profile_ready_for_camoufox,
)
from src.services.browser.fingerprint import (
    fingerprint_path,
    load_or_create,
    save_fingerprint,
)
from src.services.browser.lease import (
    has_profile_lease,
    pin_profile_lease_dir,
    profile_lease,
    verify_profile_lease_dir,
)
from src.utils.validation import validate_profile_name


def _async_camoucat(**kwargs: Any) -> Any:
    ensure_camoucat_ready()
    from camoucat.async_api import AsyncCamoucat

    return AsyncCamoucat(**kwargs)


def _open(
    profile_dir: str,
    os_type: str,
    engine: str,
    *,
    executable: Path | None = None,
    fp: dict[str, Any] | None = None,
) -> Any:
    if engine == "chrome":
        from chrome_engine import ChromeEngine
        from chrome_engine.release import default_version, infer_unbound_chrome_version
        from src.services.browser.cores import (
            bound_executable,
            launch_binding,
            resolve_legacy_unbound_chrome_executable,
        )

        version = launch_binding(os.path.basename(profile_dir), "chrome", require_store=True)
        effective_version = version or infer_unbound_chrome_version(Path(profile_dir))
        kwargs: dict[str, Any] = {"version": effective_version}
        if version:
            kwargs["executable"] = bound_executable("chrome", version)
        elif effective_version != default_version():
            legacy_exe = resolve_legacy_unbound_chrome_executable(effective_version)
            if legacy_exe is not None:
                kwargs["executable"] = legacy_exe
        # No proxy: cookies need no network, and no exit-IP lookup is made.
        return ChromeEngine(profile_dir, platform=os_type, headless=True, **kwargs)
    if executable is None:
        from src.services.browser.cores import launch_binding

        version = launch_binding(os.path.basename(profile_dir), "camoufox", require_store=True)
        executable, _ = resolve_camoufox_launch_target(
            os.path.basename(profile_dir), Path(profile_dir), version
        )
    if fp is None:
        fp = load_or_create(profile_dir, os_type)
    return _async_camoucat(
        headless=True,
        os=os_type,
        fingerprint=fp,
        user_data_dir=profile_dir,
        persistent_context=True,
        executable_path=str(executable),
        telemetry=False,
    )


async def _run(
    action: str, profile_name: str, os_type: str, payload: list, engine: str = "camoufox"
) -> dict:
    require_data_dir_mounted(DATA_DIR)
    profile_dir = os.path.join(os.getcwd(), DATA_DIR, profile_name)
    require_no_pending_delete(profile_dir)

    def _prepare_storage() -> None:
        require_no_pending_delete(profile_dir)
        data_root = ensure_data_dir(DATA_DIR)
        with PinnedStorageRoot(
            data_root,
            mount_check=require_data_dir_mounted,
            identity_fn=storage_root_identity,
        ) as pinned:
            pinned.clear_resolved_import_journals((profile_name,), strict=True)

    with profile_lease(profile_dir):
        pending_migration = False
        had_fp = False
        fp: dict[str, Any] | None = None
        browser_launch_attempted = False
        if engine == "chrome":
            ctx_mgr = _open(profile_dir, os_type, engine)
            if hasattr(ctx_mgr, "_before_profile_access"):
                ctx_mgr._before_profile_access = _prepare_storage
            else:
                _prepare_storage()
        else:
            from src.services.browser.cores import launch_binding

            version = launch_binding(profile_name, "camoufox", require_store=True)
            try:
                verify_profile_lease_dir(profile_dir, require_lease=True)
            except RuntimeError as exc:
                raise CoreError(str(exc)) from exc
            executable, pending_migration = resolve_camoufox_launch_target(
                profile_name, Path(profile_dir), version
            )
            _prepare_storage()
            verify_profile_ready_for_camoufox(Path(profile_dir), require_lease=True)
            if not pending_migration:
                ensure_pinned_new_profile_dir(Path(profile_dir), require_lease=True)
            had_fp = Path(fingerprint_path(profile_dir)).exists()
            fp = load_or_create(profile_dir, os_type, persist=not pending_migration)
            pin_profile_lease_dir(profile_dir)
            verify_profile_ready_for_camoufox(Path(profile_dir), require_lease=True)
            ctx_mgr = _open(profile_dir, os_type, engine, executable=executable, fp=fp)
        try:
            browser_launch_attempted = True
            async with ctx_mgr as context:
                pin_profile_lease_dir(profile_dir)
                try:
                    verify_profile_lease_dir(profile_dir, require_lease=True)
                except RuntimeError as exc:
                    raise CoreError(str(exc)) from exc
                if pending_migration and not had_fp and isinstance(fp, dict):
                    save_fingerprint(profile_dir, os_type, fp, expect_absent=True)
                try:
                    verify_profile_lease_dir(profile_dir, require_lease=True)
                except RuntimeError as exc:
                    raise CoreError(str(exc)) from exc
                if action == "export":
                    return {"cookies": await context.cookies()}
                await context.add_cookies(payload)
                return {"imported": len(payload)}
        finally:
            if engine == "camoufox" and browser_launch_attempted and has_profile_lease(profile_dir):
                with contextlib.suppress(OSError, CoreError):
                    cleanup_stale_transient_lockfiles(Path(profile_dir))


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    if len(sys.argv) not in (4, 5) or sys.argv[1] not in ("export", "import"):
        print('RESULT:{"error": "usage: cookie_tool.py export|import <profile> <os> [engine]"}')
        return 2

    action, profile_name, os_type = sys.argv[1:4]
    engine = sys.argv[4] if len(sys.argv) == 5 else "camoufox"
    valid, msg = validate_profile_name(profile_name, allow_reserved=True)
    if not valid or os_type not in ("windows", "macos", "linux") or engine not in ENGINES:
        print("RESULT:" + json.dumps({"error": msg or f"invalid os/engine {os_type!r}/{engine!r}"}))
        return 2
    payload = json.loads(sys.stdin.read() or "[]") if action == "import" else []
    try:
        result = asyncio.run(_run(action, profile_name, os_type, payload, engine))
    except ProfileStoreBusyError as exc:
        print("RESULT:" + json.dumps({"error": str(exc)}))
        return 1
    except Exception as e:
        print("RESULT:" + json.dumps({"error": f"{type(e).__name__}: {e}"}))
        return 1
    print("RESULT:" + json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
