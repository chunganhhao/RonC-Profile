"""Desktop choices that survive a restart. The profile filter is deliberately not
one of them: every launch starts on All."""

import contextlib
import json
import math
import os
import tempfile
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .logging import get_logger
from .strings import STRINGS

logger = get_logger(__name__)

Bounds = tuple[float, float, float, float]
_BOUNDS_KEYS = ("left", "top", "width", "height")
THEMES = ("light", "dark")
ACCENTS = ("slate", "blue", "green", "orange")
PAGE_SIZE_OPTIONS: tuple[int, ...] = (5, 10, 20, 50, 100, 200)
_LOCK = threading.Lock()


@dataclass(frozen=True)
class Preferences:
    language: str | None = None
    theme: str | None = None
    accent: str | None = None
    page_size: int | None = None
    window: Bounds | None = None


def _choice(value: object, options) -> str | None:
    return value if isinstance(value, str) and value in options else None


def _page_size(value: object) -> int | None:
    return value if type(value) is int and value in PAGE_SIZE_OPTIONS else None


def valid_bounds(numbers: Sequence[object]) -> Bounds | None:
    """(left, top, width, height) as floats, or None unless all are finite and the size positive."""
    if len(numbers) != 4 or not all(
        isinstance(n, int | float) and not isinstance(n, bool) and math.isfinite(n) for n in numbers
    ):
        return None
    left, top, width, height = map(float, numbers)
    return (left, top, width, height) if width > 0 and height > 0 else None


def _bounds(value: object) -> Bounds | None:
    if not isinstance(value, dict):
        return None
    return valid_bounds([value.get(key) for key in _BOUNDS_KEYS])


def load(path: str | os.PathLike) -> Preferences:
    """Saved choices; anything missing, unreadable or out of range is left unset."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Preferences()
    except (OSError, ValueError) as e:
        logger.warning("Ignoring unreadable %s: %s", path, e)
        return Preferences()
    if not isinstance(data, dict):
        logger.warning("Ignoring %s: expected a JSON object", path)
        return Preferences()
    return Preferences(
        language=_choice(data.get("language"), STRINGS),
        theme=_choice(data.get("theme"), THEMES),
        accent=_choice(data.get("accent"), ACCENTS),
        page_size=_page_size(data.get("page_size")),
        window=_bounds(data.get("window")),
    )


def save(path: str | os.PathLike, prefs: Preferences) -> bool:
    """Write atomically, so a crash mid-write never leaves a truncated file."""
    path = Path(path)
    data: dict[str, object] = {
        "language": prefs.language,
        "theme": prefs.theme,
        "accent": prefs.accent,
        "page_size": prefs.page_size,
    }
    if prefs.window is not None:
        data["window"] = dict(zip(_BOUNDS_KEYS, prefs.window, strict=True))
    tmp: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f"{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp = Path(f.name)
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError as e:
        logger.warning("Could not save preferences to %s: %s", path, e)
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
        return False
    return True


def update(
    path: str | os.PathLike,
    *,
    language: str | None = None,
    theme: str | None = None,
    accent: str | None = None,
    page_size: int | None = None,
) -> Preferences | None:
    """Thread-safe partial update preserving existing fields such as window bounds."""
    with _LOCK:
        existing = load(path)
        updated = Preferences(
            language=language if language is not None else existing.language,
            theme=theme if theme is not None else existing.theme,
            accent=accent if accent is not None else existing.accent,
            page_size=page_size if page_size is not None else existing.page_size,
            window=existing.window,
        )
        if updated == existing and Path(path).exists():
            return updated
        return updated if save(path, updated) else None
