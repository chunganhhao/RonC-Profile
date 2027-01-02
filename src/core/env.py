"""Dual-prefix environment variable helpers (`RONCPROFILE_*` with `FOXPROFILE_*` fallback).

Pure stdlib with zero import side effects so entrypoints (`src.server`,
`src.webview_app`) can resolve env vars before importing `src.core.config`.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, MutableMapping

PRIMARY_PREFIX = "RONCPROFILE_"
LEGACY_PREFIX = "FOXPROFILE_"


def _names(key: str) -> tuple[str, str]:
    return f"{PRIMARY_PREFIX}{key}", f"{LEGACY_PREFIX}{key}"


def env_get(
    key: str,
    default: str = "",
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Read `RONCPROFILE_<key>`, falling back to `FOXPROFILE_<key>`, then *default*."""
    source = os.environ if environ is None else environ
    primary, legacy = _names(key)
    if primary in source:
        return source[primary]
    if legacy in source:
        return source[legacy]
    return default


def env_get_optional(
    key: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Read `RONCPROFILE_<key>`, falling back to `FOXPROFILE_<key>`, or `None`."""
    source = os.environ if environ is None else environ
    primary, legacy = _names(key)
    if primary in source:
        return source[primary]
    if legacy in source:
        return source[legacy]
    return None


def env_has(
    key: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True when either `RONCPROFILE_<key>` or `FOXPROFILE_<key>` is present."""
    source = os.environ if environ is None else environ
    primary, legacy = _names(key)
    return primary in source or legacy in source


def env_set(
    key: str,
    value: str,
    *,
    environ: MutableMapping[str, str] | None = None,
) -> None:
    """Set `RONCPROFILE_<key>` and remove any conflicting legacy `FOXPROFILE_<key>`."""
    target = os.environ if environ is None else environ
    primary, legacy = _names(key)
    target[primary] = value
    target.pop(legacy, None)


def env_setdefault(
    key: str,
    default: str,
    *,
    environ: MutableMapping[str, str] | None = None,
) -> str:
    """Preserve an existing primary or legacy value; otherwise set `RONCPROFILE_<key>`."""
    target = os.environ if environ is None else environ
    primary, legacy = _names(key)
    if primary in target:
        return target[primary]
    if legacy in target:
        return target[legacy]
    target[primary] = default
    return default
