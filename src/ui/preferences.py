"""Backward-compatible re-export of pure-stdlib preferences storage."""

import os

from ..core.preferences import (
    ACCENTS,
    PAGE_SIZE_OPTIONS,
    THEMES,
    Bounds,
    Preferences,
    load,
    save,
    update,
    valid_bounds,
)

__all__ = [
    "ACCENTS",
    "PAGE_SIZE_OPTIONS",
    "THEMES",
    "Bounds",
    "Preferences",
    "load",
    "os",
    "save",
    "update",
    "valid_bounds",
]
