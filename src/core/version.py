"""Single runtime source of truth for RonC Profile version and repository identity."""

from __future__ import annotations

import re

APP_VERSION = "2.7.0"
GITHUB_OWNER = "chunganhhao"
GITHUB_REPO = "RonC-Profile"
GITHUB_SLUG = f"{GITHUB_OWNER}/{GITHUB_REPO}"
RELEASES_PAGE_URL = f"https://github.com/{GITHUB_SLUG}/releases"

_SEMVER_RE = re.compile(r"^v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")


def parse_semver(value: str) -> tuple[int, int, int] | None:
    """Parse a strict stable semver string (e.g. '2.6.1' or 'v2.6.1'); reject prereleases."""
    if not isinstance(value, str):
        return None
    match = _SEMVER_RE.fullmatch(value.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))
