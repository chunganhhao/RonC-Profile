"""Read or write a stopped profile's cookies through its headless browser engine.

Run as a subprocess (like runner.py) so the async browser gets its own event
loop. Usage:
    python cookie_tool.py export <profile> <os> [engine]
    python cookie_tool.py import <profile> <os> [engine]   (Playwright cookies JSON on stdin)

engine is "camoufox" (default) or "chrome".

The last stdout line is "RESULT:<json>".
"""

import asyncio
import json
import os
import sys
from contextlib import nullcontext
from typing import Any

sys.path.insert(
    0,
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
)

from camoufox.async_api import AsyncCamoufox

from src.core.config import (
    DATA_DIR,
    PinnedStorageRoot,
    ensure_data_dir,
    require_data_dir_mounted,
    require_no_pending_delete,
    storage_root_identity,
)
from src.models.profile import ENGINES
from src.services.browser.cores import ProfileStoreBusyError
from src.services.browser.fingerprint import load_or_create
from src.services.browser.lease import profile_lease
from src.utils.validation import validate_profile_name


def _open(profile_dir: str, os_type: str, engine: str) -> Any:
    if engine == "chrome":
        from pathlib import Path

        from chrome_engine import ChromeEngine
        from chrome_engine.release import default_version, infer_unbound_chrome_version
        from src.services.browser.cores import (
            bound_executable,
            launch_binding,
            resolve_legacy_unbound_chrome_executable,
        )

        version = launch_binding(os.path.basename(profile_dir), "chrome")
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
    return AsyncCamoufox(
        headless=True,
        os=os_type,
        fingerprint=load_or_create(profile_dir, os_type),
        user_data_dir=profile_dir,
        persistent_context=True,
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

    with profile_lease(profile_dir) if engine == "chrome" else nullcontext():
        if engine == "chrome":
            ctx_mgr = _open(profile_dir, os_type, engine)
            if hasattr(ctx_mgr, "_before_profile_access"):
                ctx_mgr._before_profile_access = _prepare_storage
            else:
                _prepare_storage()
        else:
            _prepare_storage()
            ctx_mgr = _open(profile_dir, os_type, engine)
        async with ctx_mgr as context:
            if action == "export":
                return {"cookies": await context.cookies()}
            await context.add_cookies(payload)
            return {"imported": len(payload)}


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
