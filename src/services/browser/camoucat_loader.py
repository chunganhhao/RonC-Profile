"""Thread-safe cold-start loader for the ``camoucat`` alias package.

``camoucat/__init__.py`` imports ``camoucore.camoucat`` before appending its
``_Alias`` meta-path finder to ``sys.meta_path``. Under CPython, once
``"camoucat"`` enters ``sys.modules``, concurrent threads importing
``camoucat.<submodule>`` bypass the parent module lock and fail with
``ModuleNotFoundError`` until ``_Alias`` is registered.
"""

from __future__ import annotations

import importlib
import sys
import threading
from types import ModuleType

_CAMOUCAT_IMPORT_LOCK = threading.RLock()
_CAMOUCAT_ALIAS_KEY = "camoucat."


def _has_camoucat_alias() -> bool:
    return any(
        getattr(finder, "camoucore_alias", None) == _CAMOUCAT_ALIAS_KEY for finder in sys.meta_path
    )


def ensure_camoucat_ready() -> ModuleType:
    """Import ``camoucat`` and guarantee its ``_Alias`` finder is registered.

    Strictly read-only (no network or filesystem writes) and never reloads an
    already-present module (preserving test-monkeypatched fakes).
    """
    mod = sys.modules.get("camoucat")
    if mod is not None and _has_camoucat_alias():
        return mod
    with _CAMOUCAT_IMPORT_LOCK:
        mod = sys.modules.get("camoucat")
        if mod is not None and _has_camoucat_alias():
            return mod
        mod = importlib.import_module("camoucat")
        if not _has_camoucat_alias():
            alias_cls = getattr(mod, "_Alias", None)
            if alias_cls is not None:
                sys.meta_path.append(alias_cls())
        return mod
