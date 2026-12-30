"""Read-only GitHub Releases update checker with TTL cache and zero auto-mutation."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from ..core import config as app_config
from ..core.version import APP_VERSION, GITHUB_SLUG, RELEASES_PAGE_URL, parse_semver

UPGRADE_COMMANDS = {
    "git": "git pull && pip install -r requirements.txt",
    "docker_build": "git pull && docker compose build && docker compose up -d --pull never --wait",
    "docker_ghcr": "docker compose pull && docker compose up -d --pull never --wait",
}
_POSITIVE_CACHE_TTL_SECONDS = 6 * 60 * 60  # 6 hours
_NEGATIVE_CACHE_TTL_SECONDS = 15 * 60  # 15 minutes
_MAX_NOTES_CHARS = 1500
_MAX_RESPONSE_BYTES = 512 * 1024
_ALLOWED_API_PREFIX = "https://api.github.com/"


class _GitHubApiRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Restrict HTTP redirects strictly to https://api.github.com/."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not isinstance(newurl, str) or not newurl.startswith(_ALLOWED_API_PREFIX):
            raise ValueError(f"Blocked redirect outside GitHub API: {newurl!r}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _default_fetch_json(url: str, timeout: float, user_agent: str) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": user_agent,
        },
    )
    opener = urllib.request.build_opener(_GitHubApiRedirectHandler())
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ValueError("GitHub Releases response exceeded size limit")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Unexpected GitHub Releases response format")
    return data


def _clone_payload(payload: dict[str, Any]) -> dict[str, Any]:
    out = dict(payload)
    cmds = payload.get("upgrade_commands")
    if isinstance(cmds, dict):
        out["upgrade_commands"] = dict(cmds)
    return out


class UpdateCheckerService:
    """Checks GitHub Releases API read-only; never downloads or modifies app files."""

    def __init__(
        self,
        *,
        current_version: str = APP_VERSION,
        repo: str = GITHUB_SLUG,
        cache_ttl_seconds: float = _POSITIVE_CACHE_TTL_SECONDS,
        negative_cache_ttl_seconds: float = _NEGATIVE_CACHE_TTL_SECONDS,
        timeout_seconds: float = 5.0,
        enabled: bool | None = None,
        fetcher: Callable[[str, float, str], dict[str, Any]] | None = None,
    ) -> None:
        self._current_version = current_version
        self._repo = repo
        self._api_url = f"https://api.github.com/repos/{repo}/releases/latest"
        self._releases_page_url = f"https://github.com/{repo}/releases"
        self._cache_ttl = float(cache_ttl_seconds)
        self._negative_ttl = float(negative_cache_ttl_seconds)
        self._timeout = float(timeout_seconds)
        self._explicit_enabled = enabled
        self._fetcher = fetcher or _default_fetch_json
        self._lock = threading.RLock()
        self._cached: dict[str, Any] | None = None
        self._cached_at: float = 0.0
        self._cached_ttl: float = 0.0
        self._generation: int = 0
        self._cached_gen: int = 0
        self._inflight: threading.Event | None = None

    def is_enabled(self) -> bool:
        if self._explicit_enabled is not None:
            return self._explicit_enabled
        return bool(getattr(app_config, "UPDATE_CHECK_ENABLED", True))

    def _base_payload(self, status: str) -> dict[str, Any]:
        return {
            "status": status,
            "current_version": self._current_version,
            "latest_version": None,
            "latest_tag": None,
            "update_available": False,
            "release_url": self._releases_page_url,
            "published_at": "",
            "notes": "",
            "checked_at": time.time(),
            "error": None,
            "upgrade_commands": dict(UPGRADE_COMMANDS),
        }

    def _cache_valid_unlocked(self) -> bool:
        return self._cached is not None and (time.monotonic() - self._cached_at) < self._cached_ttl

    def cached_status(self) -> dict[str, Any]:
        if not self.is_enabled():
            return self._base_payload("disabled")
        with self._lock:
            if self._cached is not None:
                return _clone_payload(self._cached)
        return self._base_payload("unchecked")

    def check(self, *, refresh: bool = False) -> dict[str, Any]:
        if not self.is_enabled():
            return self._base_payload("disabled")

        my_event: threading.Event | None = None
        while True:
            wait_event: threading.Event | None = None
            with self._lock:
                if not refresh and self._cache_valid_unlocked():
                    assert self._cached is not None
                    return _clone_payload(self._cached)
                if not refresh and self._inflight is not None:
                    wait_event = self._inflight
                else:
                    self._generation += 1
                    my_gen = self._generation
                    if not refresh:
                        my_event = threading.Event()
                        self._inflight = my_event
                    break
            wait_event.wait(timeout=max(self._timeout * 2, 1.0))
            with self._lock:
                if self._cached is not None:
                    return _clone_payload(self._cached)
                if self._inflight is wait_event:
                    self._generation += 1
                    my_gen = self._generation
                    my_event = threading.Event()
                    self._inflight = my_event
                    break

        try:
            try:
                data = self._fetcher(
                    self._api_url,
                    self._timeout,
                    f"RonC-Profile/{self._current_version}",
                )
                if data.get("draft") or data.get("prerelease"):
                    raise ValueError("Latest release is not a stable release")
                raw_tag = str(data.get("tag_name") or "").strip()
                latest_tuple = parse_semver(raw_tag)
                current_tuple = parse_semver(self._current_version)
                if latest_tuple is None:
                    raise ValueError(f"Unsupported release tag format: {raw_tag!r}")
                latest_version = f"{latest_tuple[0]}.{latest_tuple[1]}.{latest_tuple[2]}"
                update_available = current_tuple is not None and latest_tuple > current_tuple
                body = data.get("body")
                notes = str(body)[:_MAX_NOTES_CHARS] if isinstance(body, str) else ""
                published = data.get("published_at")
                canonical_url = f"{self._releases_page_url}/tag/v{latest_version}"
                payload = self._base_payload(
                    "update_available" if update_available else "up_to_date"
                )
                payload.update(
                    {
                        "latest_version": latest_version,
                        "latest_tag": f"v{latest_version}",
                        "update_available": update_available,
                        "release_url": canonical_url,
                        "published_at": str(published)[:40] if isinstance(published, str) else "",
                        "notes": notes,
                    }
                )
                ttl = self._cache_ttl
            except (urllib.error.URLError, OSError, ValueError, TypeError) as exc:
                payload = self._base_payload("offline")
                payload["error"] = f"{type(exc).__name__}: {exc}"[:240]
                ttl = self._negative_ttl

            with self._lock:
                if my_gen >= self._cached_gen:
                    self._cached = payload
                    self._cached_at = time.monotonic()
                    self._cached_ttl = ttl
                    self._cached_gen = my_gen
                    result = payload
                else:
                    result = self._cached if self._cached is not None else payload
                return _clone_payload(result)
        finally:
            if my_event is not None:
                with self._lock:
                    if self._inflight is my_event:
                        self._inflight = None
                my_event.set()


def default_releases_url() -> str:
    return RELEASES_PAGE_URL
