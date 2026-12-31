from __future__ import annotations

import contextlib
import datetime
import hashlib
import inspect
import json
import math
import os
import random
import re
import secrets
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from ...core import config as app_config
from ...core.logging import get_logger
from ..browser.control import ControlError, PartialActionError, _check_url
from ..browser.launcher import (
    BrowserControlError,
    BrowserLauncher,
    LaunchRouteMetadata,
    ProfileBusyError,
    StaleLaunchProfileError,
    snapshot_launch_profile,
)
from ..browser.lease import discard_lease, profile_lease, replace_file, waiting_lease
from ..browser.process import STOP_TIMEOUT_SECONDS, host_supports_headed

if TYPE_CHECKING:
    from ...interfaces.protocols import IBrowserLauncher, IProfileManager

logger = get_logger("warming.scheduler")
_current_thread = threading.current_thread

WARMING_PRESETS: dict[str, list[str]] = {
    "youtube_trust": [
        "https://www.youtube.com",
        "https://www.google.com/search?q=technology+trends",
        "https://news.google.com",
    ],
    "social_news": [
        "https://www.google.com",
        "https://www.wikipedia.org",
        "https://news.ycombinator.com",
    ],
    "gmail_trust": [
        "https://mail.google.com/mail/u/0/#inbox",
    ],
    "ecommerce_cookie": [
        "https://www.amazon.com",
        "https://www.ebay.com",
        "https://www.etsy.com",
    ],
    "custom": [],
    "script": [],
}

MAX_WARMING_STEPS = 100
MAX_SCRIPT_JSON_CHARS = 64_000
MAX_STEP_TIMEOUT_MS = 25_000
MAX_WAIT_SECONDS = 120.0
MAX_SELECTOR_CHARS = 500
MAX_TYPE_TEXT_CHARS = 2_000
MAX_TYPE_TEXT_CHOICES = 30
MAX_KEY_CHARS = 64
MAX_URL_CHARS = 2_048
MAX_STEP_FIELDS = 16
WARMING_ALLOWED_WAIT_UNTIL = ("load", "domcontentloaded", "networkidle", "commit")
WARMING_SCRIPT_ACTIONS = frozenset(
    {
        "navigate",
        "wait",
        "scroll",
        "click",
        "click_at",
        "type",
        "keyboard_type",
        "press",
        "wait_for",
        "back",
        "tab_new",
        "tab_select",
        "tab_close",
    }
)
_TAB_SWITCH_ACTIONS = frozenset({"tab_new", "tab_select", "tab_close"})
SAMPLE_WARMING_SCRIPT: list[dict[str, Any]] = [
    {"action": "navigate", "url": "https://news.google.com"},
    {"action": "wait", "min_s": 3, "max_s": 7},
    {"action": "scroll", "delta_y": 420, "humanize": True},
    {"action": "wait", "min_s": 2, "max_s": 5},
]

_SOCIAL_GOOGLE_QUERIES: list[str] = [
    "giá vàng hôm nay",
    "giá bạc hôm nay",
    "giá cổ phiếu hôm nay",
    "giá nhà đất hôm nay",
    "tin tức nóng hôm nay",
    "drama hôm nay",
    "tin tức hot hôm nay",
    "tỷ giá usd hôm nay",
    "giá xăng dầu hôm nay",
    "thời tiết hôm nay",
    "tin công nghệ mới nhất",
    "tin tức thể thao hôm nay",
]

_WIKI_SEARCH_TOPICS: list[str] = [
    "Vietnam",
    "Gold",
    "Stock market",
    "Artificial intelligence",
    "Coffee",
    "World economy",
    "Cinema",
    "Football",
]

_GMAIL_EMPTY_INBOX_SELECTOR = "div[role='main'] td.TC:visible"
_GMAIL_INBOX_SELECTOR = f"tr.zA:visible, {_GMAIL_EMPTY_INBOX_SELECTOR}"
_GMAIL_ROW_CLICK_SELECTOR = (
    "tr.zA td.a4W:visible, "
    "tr.zA:not(:has(td.a4W)) span.bog:visible, "
    "tr.zA:not(:has(td.a4W)):not(:has(span.bog)) .y6:visible"
)
_INTER_PROFILE_PAUSE_MIN_S = 5.0
_INTER_PROFILE_PAUSE_MAX_S = 16.0
_GMAIL_MESSAGE_VIEW_SELECTOR = (
    "div[role='main'] h2.hP:visible, "
    "div[role='main'] div[data-message-id]:visible, "
    "div[role='main'] .a3s:visible"
)
_GMAIL_CLICK1_VERIFY_SELECTOR = f"{_GMAIL_MESSAGE_VIEW_SELECTOR}, {_GMAIL_EMPTY_INBOX_SELECTOR}"
_GMAIL_CLICK2_VERIFY_SELECTOR = f"{_GMAIL_MESSAGE_VIEW_SELECTOR}, {_GMAIL_INBOX_SELECTOR}"


def _url_origin(url: str | None) -> tuple[str, str, int] | None:
    if not isinstance(url, str) or not url:
        return None
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return None
    port = parsed.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _matches_expected_inbox_url(actual: str, expected: str) -> bool:
    if actual == expected:
        return True
    if _url_origin(actual) != _url_origin(expected):
        return False
    ap = urlparse(actual)
    ep = urlparse(expected)
    if (
        (ap.hostname or "").lower() == "mail.google.com"
        and ep.path.startswith("/mail/u/")
        and ep.fragment == "inbox"
    ):
        return ap.path == ep.path and ap.fragment == "inbox"
    return (
        (ap.path or "/") == (ep.path or "/") and ap.query == ep.query and ap.fragment == ep.fragment
    )


_RAW_SCENARIO_PLAYBOOKS: dict[str, list[dict[str, Any]]] = {
    "youtube_trust": [
        {"action": "navigate", "url": "https://news.google.com"},
        {"action": "wait", "min_s": 5, "max_s": 10},
        {"action": "scroll", "delta_y": 520, "steps": 8, "humanize": True},
        {"action": "wait", "min_s": 6, "max_s": 12},
        {"action": "scroll", "delta_y": -220, "steps": 5, "humanize": True},
        {"action": "wait", "min_s": 3, "max_s": 6},
        {"action": "navigate", "url": "https://www.google.com/search?q=technology+trends"},
        {"action": "wait", "min_s": 5, "max_s": 9},
        {"action": "scroll", "delta_y": 580, "steps": 9, "humanize": True},
        {"action": "wait", "min_s": 5, "max_s": 10},
        {"action": "navigate", "url": "https://www.youtube.com"},
        {"action": "wait", "min_s": 6, "max_s": 12},
        {"action": "scroll", "delta_y": 680, "steps": 10, "humanize": True},
        {"action": "wait", "min_s": 6, "max_s": 11},
    ],
    "social_news": [
        {"action": "navigate", "url": "https://www.google.com"},
        {"action": "wait", "min_s": 3, "max_s": 6},
        {
            "action": "click",
            "selector": (
                "button#L2AGLb:visible, button[aria-label*='Accept all']:visible, "
                "button[aria-label*='Chấp nhận tất cả']:visible"
            ),
            "timeout": 2500,
            "optional": True,
        },
        {
            "action": "type",
            "selector": "textarea[name='q']:visible, input[name='q']:visible",
            "texts": _SOCIAL_GOOGLE_QUERIES,
            "submit": True,
            "clear": False,
            "timeout": 8000,
            "optional": True,
        },
        {"action": "wait", "min_s": 4, "max_s": 8},
        {"action": "scroll", "delta_y": 420, "steps": 7, "humanize": True},
        {"action": "wait", "min_s": 2, "max_s": 5},
        {
            "action": "click",
            "selector": "#search a:has(h3):visible, #rso a[href^='http']:has(h3):visible",
            "timeout": 8000,
            "optional": True,
        },
        {"action": "wait", "min_s": 5, "max_s": 9},
        {"action": "scroll", "delta_y": 540, "steps": 8, "humanize": True},
        {"action": "wait", "min_s": 4, "max_s": 8},
        {"action": "scroll", "delta_y": 480, "steps": 8, "humanize": True},
        {"action": "wait", "min_s": 3, "max_s": 6},
        {"action": "scroll", "delta_y": -220, "steps": 5, "humanize": True},
        {"action": "navigate", "url": "https://www.wikipedia.org"},
        {"action": "wait", "min_s": 3, "max_s": 6},
        {
            "action": "type",
            "selector": "#searchInput",
            "texts": _WIKI_SEARCH_TOPICS,
            "submit": True,
            "clear": False,
            "timeout": 8000,
            "optional": True,
        },
        {"action": "wait", "min_s": 4, "max_s": 7},
        {"action": "scroll", "delta_y": 500, "steps": 8, "humanize": True},
        {"action": "wait", "min_s": 3, "max_s": 6},
        {
            "action": "click",
            "selector": (
                "#mw-content-text .mw-search-result-heading a:visible, "
                "#mw-content-text p a[href^='/wiki/']:not([href*=':']):visible"
            ),
            "timeout": 8000,
            "optional": True,
        },
        {"action": "wait", "min_s": 4, "max_s": 8},
        {"action": "scroll", "delta_y": 560, "steps": 8, "humanize": True},
        {"action": "press", "key": "PageDown", "optional": True},
        {"action": "wait", "min_s": 4, "max_s": 7},
        {"action": "scroll", "delta_y": -240, "steps": 6, "humanize": True},
        {"action": "navigate", "url": "https://news.ycombinator.com"},
        {"action": "wait", "min_s": 3, "max_s": 6},
        {"action": "scroll", "delta_y": 480, "steps": 7, "humanize": True},
        {
            "action": "click",
            "selector": ".titleline > a:visible",
            "timeout": 8000,
            "optional": True,
        },
        {"action": "wait", "min_s": 4, "max_s": 8},
        {"action": "scroll", "delta_y": 520, "steps": 8, "humanize": True},
        {"action": "wait", "min_s": 3, "max_s": 6},
    ],
    "gmail_trust": [
        {"action": "navigate", "url": "https://mail.google.com/mail/u/0/#inbox"},
        {
            "action": "wait_for",
            "selector": _GMAIL_INBOX_SELECTOR,
            "timeout": 15000,
        },
        {"action": "wait", "min_s": 7, "max_s": 13},
        {"action": "scroll", "delta_y": 460, "steps": 8, "humanize": True},
        {"action": "wait", "min_s": 3, "max_s": 6},
        {"action": "scroll", "delta_y": -320, "steps": 6, "humanize": True},
        {"action": "wait", "min_s": 2, "max_s": 5},
        {
            "action": "click",
            "selector": "tr.zA td.a4W:visible, tr.zA span.bog:visible, tr.zA .y6:visible",
            "timeout": 8000,
            "optional": True,
        },
        {
            "action": "wait_for",
            "selector": _GMAIL_CLICK1_VERIFY_SELECTOR,
            "timeout": 8000,
        },
        {"action": "wait", "min_s": 4, "max_s": 8},
        {"action": "scroll", "delta_y": 480, "steps": 8, "humanize": True},
        {"action": "wait", "min_s": 4, "max_s": 8},
        {"action": "scroll", "delta_y": 380, "steps": 7, "humanize": True},
        {"action": "wait", "min_s": 3, "max_s": 6},
        {"action": "scroll", "delta_y": -260, "steps": 6, "humanize": True},
        {"action": "wait", "min_s": 2, "max_s": 5},
        {"action": "navigate", "url": "https://mail.google.com/mail/u/0/#inbox"},
        {
            "action": "wait_for",
            "selector": _GMAIL_INBOX_SELECTOR,
            "timeout": 15000,
        },
        {"action": "wait", "min_s": 3, "max_s": 6},
        {"action": "scroll", "delta_y": 340, "steps": 7, "humanize": True},
        {"action": "wait", "min_s": 2, "max_s": 5},
        {
            "action": "click",
            "selector": "tr.zA:nth-of-type(2) td.a4W:visible, tr.zA:nth-of-type(3) td.a4W:visible",
            "timeout": 8000,
            "optional": True,
        },
        {
            "action": "wait_for",
            "selector": _GMAIL_CLICK2_VERIFY_SELECTOR,
            "timeout": 8000,
        },
        {"action": "wait", "min_s": 4, "max_s": 8},
        {"action": "scroll", "delta_y": 440, "steps": 8, "humanize": True},
        {"action": "wait", "min_s": 4, "max_s": 7},
        {"action": "scroll", "delta_y": -220, "steps": 5, "humanize": True},
        {"action": "navigate", "url": "https://mail.google.com/mail/u/0/#inbox"},
        {
            "action": "wait_for",
            "selector": _GMAIL_INBOX_SELECTOR,
            "timeout": 15000,
        },
        {"action": "wait", "min_s": 2, "max_s": 5},
        {"action": "scroll", "delta_y": -340, "steps": 6, "humanize": True},
        {"action": "wait", "min_s": 2, "max_s": 4},
    ],
    "ecommerce_cookie": [
        {"action": "navigate", "url": "https://www.amazon.com"},
        {"action": "wait", "min_s": 5, "max_s": 10},
        {"action": "scroll", "delta_y": 580, "steps": 9, "humanize": True},
        {"action": "wait", "min_s": 5, "max_s": 10},
        {"action": "scroll", "delta_y": 620, "steps": 9, "humanize": True},
        {"action": "wait", "min_s": 4, "max_s": 8},
        {"action": "scroll", "delta_y": -260, "steps": 6, "humanize": True},
        {"action": "navigate", "url": "https://www.ebay.com"},
        {"action": "wait", "min_s": 5, "max_s": 9},
        {"action": "scroll", "delta_y": 540, "steps": 8, "humanize": True},
        {"action": "wait", "min_s": 5, "max_s": 9},
        {"action": "navigate", "url": "https://www.etsy.com"},
        {"action": "wait", "min_s": 5, "max_s": 10},
        {"action": "scroll", "delta_y": 560, "steps": 8, "humanize": True},
    ],
}

WARMING_SCENARIO_META: dict[str, dict[str, Any]] = {
    "youtube_trust": {"recommended_minutes": 4},
    "social_news": {"recommended_minutes": 5},
    "gmail_trust": {"recommended_minutes": 2},
    "ecommerce_cookie": {"recommended_minutes": 4},
    "custom": {"recommended_minutes": 3},
    "script": {"recommended_minutes": 3},
}

_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
# How often a running task rereads the shared file for a Stop or Delete sent to another process.
SHARED_STOP_POLL_SECONDS = 0.25
# A navigation step can take 25 s before the owner sees a Stop; then it closes the browser.
PEER_STOP_WAIT_SECONDS = 60.0
# A run's result has no caller to retry it, so its save waits out another process's write.
STORE_WAIT_SECONDS = 5.0


class WarmingTargetSaveError(OSError):
    pass


class WarmingTaskNotFound(LookupError):
    pass


class WarmingStopTimeout(TimeoutError):
    pass


_SCRIPT_ALLOWED_KEYS: dict[str, frozenset[str]] = {
    "navigate": frozenset({"action", "url", "wait_until", "optional"}),
    "wait": frozenset({"action", "seconds", "min_s", "max_s"}),
    "scroll": frozenset({"action", "delta_y", "delta_x", "steps", "humanize", "optional"}),
    "click": frozenset({"action", "selector", "timeout", "humanize", "optional"}),
    "click_at": frozenset({"action", "x", "y", "humanize", "optional"}),
    "type": frozenset(
        {"action", "selector", "text", "texts", "submit", "clear", "timeout", "optional"}
    ),
    "keyboard_type": frozenset({"action", "text", "humanize", "optional"}),
    "press": frozenset({"action", "key", "selector", "optional"}),
    "wait_for": frozenset({"action", "selector", "timeout", "optional"}),
    "back": frozenset({"action", "optional"}),
    "tab_new": frozenset({"action", "url", "optional"}),
    "tab_select": frozenset({"action", "index", "optional"}),
    "tab_close": frozenset({"action", "index", "optional"}),
}


def _ensure_utf8(value: str, field_name: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} contains invalid Unicode characters") from exc
    return value


def _validate_script_url(raw: Any, *, field_name: str = "url") -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    _ensure_utf8(raw, field_name)
    if len(raw.strip()) > MAX_URL_CHARS:
        raise ValueError(f"{field_name} exceeds {MAX_URL_CHARS} characters")
    try:
        checked = _check_url(raw)
    except ControlError as exc:
        raise ValueError(str(exc)) from exc
    if len(checked) > MAX_URL_CHARS:
        raise ValueError(f"{field_name} exceeds {MAX_URL_CHARS} characters")
    if urlparse(checked).scheme.lower() not in ("http", "https"):
        raise ValueError(f"Only http/https URLs are allowed for {field_name}")
    return checked


def _require_str(raw: Any, field_name: str, *, max_len: int, allow_empty: bool = False) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be a string")
    _ensure_utf8(raw, field_name)
    if not allow_empty and not raw.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    if len(raw) > max_len:
        raise ValueError(f"{field_name} exceeds {max_len} characters")
    return raw if allow_empty else raw.strip()


def _require_bool(raw: Any, field_name: str) -> bool:
    if not isinstance(raw, bool):
        raise ValueError(f"{field_name} must be a boolean")
    return raw


def _require_int(raw: Any, field_name: str, *, lo: int, hi: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{field_name} must be an integer")
    if not lo <= raw <= hi:
        raise ValueError(f"{field_name} must be between {lo} and {hi}")
    return raw


def _require_number(raw: Any, field_name: str, *, lo: float, hi: float) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{field_name} must be a number")
    if isinstance(raw, int):
        if not lo <= raw <= hi:
            raise ValueError(f"{field_name} must be between {lo} and {hi}")
        return float(raw)
    if not math.isfinite(raw) or not lo <= raw <= hi:
        raise ValueError(f"{field_name} must be between {lo} and {hi}")
    return raw


def _normalize_step(idx: int, step: Any) -> dict[str, Any]:
    if not isinstance(step, dict):
        raise ValueError(f"Step {idx} must be a JSON object")
    if len(step) > MAX_STEP_FIELDS:
        raise ValueError(f"Step {idx} has too many fields (max {MAX_STEP_FIELDS})")
    action = step.get("action")
    if not isinstance(action, str) or action not in WARMING_SCRIPT_ACTIONS:
        raise ValueError(f"Step {idx}: unsupported action {action!a}")
    extra = set(step) - _SCRIPT_ALLOWED_KEYS[action]
    if extra:
        extra_names = ", ".join(ascii(str(k)) for k in sorted(extra, key=str))
        raise ValueError(f"Step {idx} ({action}): unsupported field(s): {extra_names}")

    if action == "wait":
        has_seconds = "seconds" in step
        has_range = "min_s" in step or "max_s" in step
        if has_seconds == has_range:
            raise ValueError(
                f"Step {idx} (wait): specify either 'seconds' or both 'min_s' and 'max_s'"
            )
        if has_seconds:
            return {
                "action": "wait",
                "seconds": _require_number(step["seconds"], "seconds", lo=0.0, hi=MAX_WAIT_SECONDS),
            }
        if "min_s" not in step or "max_s" not in step:
            raise ValueError(f"Step {idx} (wait): both 'min_s' and 'max_s' are required")
        min_s = _require_number(step["min_s"], "min_s", lo=0.0, hi=MAX_WAIT_SECONDS)
        max_s = _require_number(step["max_s"], "max_s", lo=0.0, hi=MAX_WAIT_SECONDS)
        if min_s > max_s:
            raise ValueError(f"Step {idx} (wait): min_s must be <= max_s")
        return {"action": "wait", "min_s": min_s, "max_s": max_s}

    out: dict[str, Any] = {"action": action}
    if action == "navigate":
        out["url"] = _validate_script_url(step.get("url"))
        wait_until = step.get("wait_until", "domcontentloaded")
        if not isinstance(wait_until, str) or wait_until not in WARMING_ALLOWED_WAIT_UNTIL:
            raise ValueError(
                f"Step {idx} (navigate): wait_until must be one of {WARMING_ALLOWED_WAIT_UNTIL}"
            )
        out["wait_until"] = wait_until
    elif action == "scroll":
        out["delta_y"] = _require_number(
            step.get("delta_y", 380.0), "delta_y", lo=-10_000.0, hi=10_000.0
        )
        out["delta_x"] = _require_number(
            step.get("delta_x", 0.0), "delta_x", lo=-10_000.0, hi=10_000.0
        )
        out["steps"] = _require_int(step.get("steps", 6), "steps", lo=1, hi=50)
        out["humanize"] = _require_bool(step.get("humanize", True), "humanize")
    elif action == "click":
        out["selector"] = _require_str(step.get("selector"), "selector", max_len=MAX_SELECTOR_CHARS)
        out["timeout"] = _require_int(
            step.get("timeout", 10_000), "timeout", lo=100, hi=MAX_STEP_TIMEOUT_MS
        )
        if "humanize" in step:
            out["humanize"] = _require_bool(step["humanize"], "humanize")
    elif action == "click_at":
        out["x"] = _require_number(step.get("x"), "x", lo=0.0, hi=10_000.0)
        out["y"] = _require_number(step.get("y"), "y", lo=0.0, hi=10_000.0)
        out["humanize"] = _require_bool(step.get("humanize", True), "humanize")
    elif action == "type":
        out["selector"] = _require_str(step.get("selector"), "selector", max_len=MAX_SELECTOR_CHARS)
        has_text = "text" in step
        has_texts = "texts" in step
        if has_text == has_texts:
            raise ValueError(f"Step {idx} (type): specify either 'text' or 'texts'")
        if has_texts:
            raw_texts = step.get("texts")
            if not isinstance(raw_texts, list) or not (
                1 <= len(raw_texts) <= MAX_TYPE_TEXT_CHOICES
            ):
                raise ValueError(
                    f"Step {idx} (type): texts must be a list of 1 to {MAX_TYPE_TEXT_CHOICES} strings"
                )
            out["texts"] = [
                _require_str(item, "texts[]", max_len=MAX_TYPE_TEXT_CHARS, allow_empty=False)
                for item in raw_texts
            ]
        else:
            out["text"] = _require_str(
                step.get("text"), "text", max_len=MAX_TYPE_TEXT_CHARS, allow_empty=True
            )
        out["submit"] = _require_bool(step.get("submit", False), "submit")
        out["clear"] = _require_bool(step.get("clear", True), "clear")
        out["timeout"] = _require_int(
            step.get("timeout", 10_000), "timeout", lo=100, hi=MAX_STEP_TIMEOUT_MS
        )
    elif action == "keyboard_type":
        out["text"] = _require_str(
            step.get("text"), "text", max_len=MAX_TYPE_TEXT_CHARS, allow_empty=True
        )
        out["humanize"] = _require_bool(step.get("humanize", True), "humanize")
    elif action == "press":
        out["key"] = _require_str(step.get("key"), "key", max_len=MAX_KEY_CHARS)
        if step.get("selector") is not None:
            out["selector"] = _require_str(step["selector"], "selector", max_len=MAX_SELECTOR_CHARS)
    elif action == "wait_for":
        out["selector"] = _require_str(step.get("selector"), "selector", max_len=MAX_SELECTOR_CHARS)
        out["timeout"] = _require_int(
            step.get("timeout", 15_000), "timeout", lo=100, hi=MAX_STEP_TIMEOUT_MS
        )
    elif action == "tab_new":
        if step.get("url") is not None:
            out["url"] = _validate_script_url(step["url"])
    elif action in ("tab_select", "tab_close"):
        out["index"] = _require_int(step.get("index"), "index", lo=0, hi=100)

    if "optional" in step and _require_bool(step["optional"], "optional"):
        out["optional"] = True
    return out


def normalize_warming_steps(steps: list[dict[str, Any]] | str) -> list[dict[str, Any]]:
    """Validate and normalize a local warming JSON script into safe browser steps."""
    if isinstance(steps, str):
        raw_text = steps.strip()
        if not raw_text:
            raise ValueError("Script JSON cannot be empty")
        if len(raw_text) > MAX_SCRIPT_JSON_CHARS:
            raise ValueError(f"Script JSON exceeds {MAX_SCRIPT_JSON_CHARS} characters")
        _ensure_utf8(raw_text, "script")
        try:
            raw_list = json.loads(raw_text)
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"Invalid JSON syntax: {exc}") from exc
    else:
        raw_list = steps

    if not isinstance(raw_list, list) or not (1 <= len(raw_list) <= MAX_WARMING_STEPS):
        raise ValueError(f"Script must be a JSON array of 1 to {MAX_WARMING_STEPS} step(s)")

    normalized = [_normalize_step(idx, step) for idx, step in enumerate(raw_list, 1)]
    if not any(step["action"] != "wait" for step in normalized):
        raise ValueError("Script must include at least one browser action step")
    try:
        encoded = json.dumps(normalized, ensure_ascii=False)
        encoded.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Script JSON contains invalid Unicode characters") from exc
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise ValueError(f"Script JSON cannot be serialized: {type(exc).__name__}") from exc
    if len(encoded) > MAX_SCRIPT_JSON_CHARS:
        raise ValueError(f"Script JSON exceeds {MAX_SCRIPT_JSON_CHARS} characters")
    return normalized


WARMING_SCENARIO_PLAYBOOKS: dict[str, list[dict[str, Any]]] = {
    key: normalize_warming_steps(steps) for key, steps in _RAW_SCENARIO_PLAYBOOKS.items()
}


def _redact_url_for_display(raw: Any, *, empty_label: str = "URL") -> str:
    """Return `host[:port][/path]` without userinfo/query/fragment, or safe fallback."""
    if not isinstance(raw, str):
        return "URL"
    text = raw.strip()
    if not text:
        return empty_label
    try:
        parsed = urlparse(text if "://" in text else f"https://{text}")
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port is not None else ""
        path = parsed.path or ""
    except ValueError:
        return "URL"
    if not host:
        return "URL"
    if len(path) > 22:
        path = path[:19] + "..."
    return f"{host}{port}{path}"


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def describe_warming_step(step: Any) -> tuple[str, str]:
    """Return a short, secret-free `(action, detail)` summary for UI step previews."""
    if not isinstance(step, dict):
        return "step", ""
    raw_action = step.get("action")
    action = raw_action.strip() if isinstance(raw_action, str) and raw_action.strip() else "step"
    if action in ("navigate", "tab_new"):
        raw_url = step.get("url")
        if raw_url is None:
            return action, "Blank tab"
        return action, _redact_url_for_display(raw_url, empty_label="Blank tab")
    if action == "wait":
        sec = _finite_number(step.get("seconds"))
        if sec is not None:
            return "wait", f"{sec:g}s"
        min_s = _finite_number(step.get("min_s"))
        max_s = _finite_number(step.get("max_s"))
        return (
            "wait",
            f"{min_s if min_s is not None else 1:g}-{max_s if max_s is not None else 3:g}s",
        )
    if action == "scroll":
        raw_dy = _finite_number(step.get("delta_y"))
        dy = int(round(raw_dy if raw_dy is not None else 380.0))
        direction = "Down" if dy >= 0 else "Up"
        return "scroll", f"{direction} {abs(dy)}px"
    if action == "type":
        raw_sel = step.get("selector")
        raw_txt = step.get("text")
        raw_texts = step.get("texts")
        sel = raw_sel[:24] if isinstance(raw_sel, str) else ""
        extra_pool = ""
        if isinstance(raw_texts, list):
            valid_choices = [x for x in raw_texts if isinstance(x, str) and x.strip()]
            txt = valid_choices[0][:20] if valid_choices else ""
            if len(valid_choices) > 1:
                extra_pool = f" (+{len(valid_choices) - 1})"
        else:
            txt = raw_txt[:20] if isinstance(raw_txt, str) else ""
        suffix = " + Enter" if step.get("submit") is True else ""
        return "type", f'{sel} "{txt}"{extra_pool}{suffix}'.strip()
    if action == "keyboard_type":
        raw_txt = step.get("text")
        txt = raw_txt[:24] if isinstance(raw_txt, str) else ""
        return "keyboard", f'"{txt}"'
    if action in ("click", "wait_for"):
        raw_sel = step.get("selector")
        return action, raw_sel[:34] if isinstance(raw_sel, str) else ""
    if action == "click_at":
        x = _finite_number(step.get("x"))
        y = _finite_number(step.get("y"))
        return "click_at", f"({int(x if x is not None else 0)}, {int(y if y is not None else 0)})"
    if action == "press":
        raw_key = step.get("key")
        key = raw_key if isinstance(raw_key, str) else ""
        raw_sel = step.get("selector")
        sel = raw_sel[:20] if isinstance(raw_sel, str) else ""
        return "press", f"{key} ({sel})" if sel else key
    if action == "back":
        return "back", "History back"
    if action in ("tab_select", "tab_close"):
        idx = _finite_number(step.get("index"))
        return action, f"Tab #{int(idx if idx is not None else 0)}"
    return action, ""


def _copy_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: list(v) if isinstance(v, list) else v for k, v in s.items()} for s in steps]


def list_warming_scenarios() -> list[dict[str, Any]]:
    """Return metadata and human-like playbooks for every Warming scenario."""
    scenarios: list[dict[str, Any]] = []
    for scenario_id, meta in WARMING_SCENARIO_META.items():
        if scenario_id in WARMING_SCENARIO_PLAYBOOKS:
            sample_steps = _copy_steps(WARMING_SCENARIO_PLAYBOOKS[scenario_id])
        elif scenario_id == "script":
            sample_steps = _copy_steps(SAMPLE_WARMING_SCRIPT)
        else:
            sample_steps = []
        actions: list[str] = []
        for s in sample_steps:
            act = str(s["action"])
            if act not in actions:
                actions.append(act)
        if not actions:
            actions = ["navigate", "scroll", "wait"]
        scenarios.append(
            {
                "id": scenario_id,
                "recommended_minutes": int(meta["recommended_minutes"]),
                "default_urls": list(WARMING_PRESETS.get(scenario_id, [])),
                "sample_steps": sample_steps,
                "interactive_actions": actions,
            }
        )
    return scenarios


def validate_schedule_time(value: str) -> bool:
    val = (value or "").strip()
    if not val:
        return True
    return bool(_TIME_RE.match(val))


def normalize_warming_urls(urls: list[str] | str) -> list[str]:
    raw_list = urls.split() if isinstance(urls, str) else [str(u).strip() for u in urls]
    cleaned: list[str] = []
    for u in raw_list:
        if not u:
            continue
        try:
            checked = _check_url(u)
            parsed = urlparse(checked)
            _ = parsed.port
        except (ControlError, ValueError):
            continue
        if (
            parsed.scheme.lower() in ("http", "https")
            and parsed.hostname
            and "\\" not in parsed.netloc
            and not any(ch.isspace() for ch in parsed.netloc)
        ):
            cleaned.append(checked)
    return cleaned


@dataclass
class WarmingTask:
    id: str
    name: str
    profile_names: list[str] = field(default_factory=list)
    preset: str = "youtube_trust"
    custom_urls: list[str] = field(default_factory=list)
    script_steps: list[dict[str, Any]] = field(default_factory=list)
    duration_minutes: int = 3
    schedule_time: str = ""  # "HH:MM" or "" for manual
    repeat_daily: bool = True
    enabled: bool = True
    headless: bool | None = None
    status: str = "idle"  # "idle" | "running" | "completed" | "failed"
    last_run: float = 0.0
    last_result: str = ""
    last_triggered_slot: str = ""

    def resolved_playbook_steps(self) -> list[dict[str, Any]]:
        """Return interactive playbook steps when executing a script or built-in scenario."""
        if self.preset == "script":
            return _copy_steps(self.script_steps)
        if not self.custom_urls and self.preset in WARMING_SCENARIO_PLAYBOOKS:
            return _copy_steps(WARMING_SCENARIO_PLAYBOOKS[self.preset])
        return []

    def resolved_urls(self) -> list[str]:
        if self.preset == "script":
            return []
        if self.preset == "custom" or self.custom_urls:
            return normalize_warming_urls(self.custom_urls)
        return list(WARMING_PRESETS.get(self.preset) or WARMING_PRESETS["youtube_trust"])

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> WarmingTask | None:
        raw_preset = str(data.get("preset") or "youtube_trust")
        raw_steps = data.get("script_steps")
        name = str(data.get("name") or "").strip()
        if not name:
            if raw_preset == "script" or (raw_steps is not None and raw_steps != []):
                raise ValueError("Script warming task is missing a valid name")
            return None
        tid = str(data.get("id") or secrets.token_hex(5))
        preset = raw_preset if raw_preset in WARMING_PRESETS else "youtube_trust"
        sched = str(data.get("schedule_time") or "").strip()
        if not validate_schedule_time(sched):
            sched = ""
        dur = max(1, min(60, int(data.get("duration_minutes") or 3)))
        pnames = [str(p).strip() for p in (data.get("profile_names") or []) if str(p).strip()]
        raw_custom = data.get("custom_urls") or []
        if isinstance(raw_custom, str):
            raw_tokens = raw_custom.split()
        elif isinstance(raw_custom, list):
            raw_tokens = [str(u).strip() for u in raw_custom if str(u).strip()]
        else:
            raw_tokens = []
        valid_urls = normalize_warming_urls(raw_tokens)
        # Keep legacy unaccepted override tokens intact instead of collapsing to preset defaults.
        urls = valid_urls if len(valid_urls) == len(raw_tokens) else raw_tokens
        raw_steps = data.get("script_steps")
        if preset == "script":
            steps = normalize_warming_steps(raw_steps)
        elif raw_steps is not None and raw_steps != []:
            raise ValueError("script_steps is only valid for preset='script'")
        else:
            steps = []
        status = str(data.get("status") or "idle")
        if status not in ("idle", "running", "completed", "failed"):
            status = "idle"
        return cls(
            id=tid,
            name=name,
            profile_names=pnames,
            preset=preset,
            custom_urls=urls,
            script_steps=steps,
            duration_minutes=dur,
            schedule_time=sched,
            repeat_daily=bool(data.get("repeat_daily", True)),
            enabled=bool(data.get("enabled", True)),
            headless=(
                bool(data["headless"])
                if "headless" in data and data["headless"] is not None
                else None
            ),
            status=status,
            last_run=float(data.get("last_run") or 0.0),
            last_result=str(data.get("last_result") or ""),
            last_triggered_slot=str(data.get("last_triggered_slot") or ""),
        )


_MID_READ_FINAL_PROBE_RESERVE_S = 2.0


@dataclass
class _GmailVerifier:
    """Tracks inbox/message verification across multi-pass gmail_trust and copied script runs."""

    require_opened_click: bool
    verified_opens: int = 0
    completed_passes: int = 0
    inbox_verified: bool = False
    message_verified: bool = False
    pending_message_verify: bool = False
    pending_inbox_reverify: bool = False
    pending_click_origin_url: str | None = None
    expected_inbox_origin: tuple[str, str, int] | None = None
    expected_inbox_url: str | None = None
    verified_inbox_origin: tuple[str, str, int] | None = None
    verified_inbox_url: str | None = None
    verified_message_url: str | None = None

    def mark_pass_completed(self) -> None:
        if self.require_opened_click and self.verified_opens > 0 and self.inbox_verified:
            self.completed_passes += 1

    def can_mid_read_cutoff(self) -> bool:
        return (
            self.require_opened_click
            and self.completed_passes > 0
            and self.verified_opens > 0
            and not self.inbox_verified
            and self.message_verified
            and bool(self.verified_message_url)
            and not self.pending_message_verify
            and not self.pending_inbox_reverify
        )

    def verify_live_message(self, res_url: str | None) -> bool:
        if not self.can_mid_read_cutoff():
            return False
        if (
            res_url is None
            or self.verified_message_url is None
            or res_url != self.verified_message_url
            or (
                self.verified_inbox_origin is not None
                and _url_origin(res_url) != self.verified_inbox_origin
            )
        ):
            self.message_verified = False
            self.verified_message_url = None
            return False
        return True

    def finish_outcome(self, *, budget_cutoff: bool, live_message_verified: bool = False) -> str:
        if not self.require_opened_click:
            return "ok"
        if self.verified_opens == 0:
            return "timed_out" if budget_cutoff else "failed"
        if self.inbox_verified:
            return "ok"
        if budget_cutoff and live_message_verified and self.can_mid_read_cutoff():
            return "ok"
        return "timed_out" if budget_cutoff else "failed"

    def prepare_step(
        self, action: str, step_selector: Any, params: dict[str, Any]
    ) -> tuple[bool, bool]:
        is_gmail_verify_step = action == "wait_for" and step_selector in (
            _GMAIL_CLICK1_VERIFY_SELECTOR,
            _GMAIL_CLICK2_VERIFY_SELECTOR,
        )
        is_gmail_inbox_reverify = is_gmail_verify_step and self.pending_inbox_reverify
        is_gmail_msg_verify = is_gmail_verify_step and not self.pending_inbox_reverify
        if is_gmail_msg_verify:
            params["selector"] = _GMAIL_MESSAGE_VIEW_SELECTOR
        elif is_gmail_inbox_reverify:
            params["selector"] = (
                _GMAIL_EMPTY_INBOX_SELECTOR
                if (
                    not self.require_opened_click and step_selector == _GMAIL_CLICK1_VERIFY_SELECTOR
                )
                else _GMAIL_INBOX_SELECTOR
            )
        return is_gmail_msg_verify, is_gmail_inbox_reverify

    def on_step_success(
        self,
        *,
        action: str,
        step_selector: Any,
        nav_url: str | None,
        prev_url: str | None,
        res_url: str | None,
        is_gmail_msg_verify: bool,
        is_gmail_inbox_reverify: bool,
        prof_name: str,
        step_idx: int,
        total_steps: int,
        log: Callable[[str], None],
    ) -> str | None:
        if is_gmail_msg_verify:
            msg_origin = _url_origin(res_url)
            anchor_origin = (
                self.verified_inbox_origin
                if self.require_opened_click
                else _url_origin(self.pending_click_origin_url)
            )
            if (self.require_opened_click or self.pending_message_verify) and (
                res_url is None
                or self.pending_click_origin_url is None
                or res_url == self.pending_click_origin_url
                or anchor_origin is None
                or msg_origin != anchor_origin
            ):
                log(
                    f"[Warming] [{prof_name}] Step {step_idx}/{total_steps} ({action}) did not open a verified message; stopping"
                )
                return "failed"
            if self.require_opened_click:
                self.verified_opens += 1
                self.message_verified = True
                self.verified_message_url = res_url
            self.pending_message_verify = False
            self.pending_inbox_reverify = False
            self.pending_click_origin_url = None
            return None
        if is_gmail_inbox_reverify and not self.require_opened_click:
            if res_url is None or (
                prev_url is not None and _url_origin(res_url) != _url_origin(prev_url)
            ):
                log(
                    f"[Warming] [{prof_name}] Step {step_idx}/{total_steps} ({action}) failed: unverified inbox origin"
                )
                return "failed"
            self.pending_inbox_reverify = False
            self.pending_message_verify = False
            self.pending_click_origin_url = None
            return None
        if self.require_opened_click:
            if action in ("navigate", "tab_new", "tab_select", "tab_close", "back"):
                self.inbox_verified = False
                self.message_verified = False
                self.verified_message_url = None
                self.pending_message_verify = False
                self.pending_inbox_reverify = False
                self.pending_click_origin_url = None
                if action == "navigate":
                    nav_origin = _url_origin(nav_url)
                    if self.expected_inbox_origin is None and nav_origin is not None:
                        self.expected_inbox_origin = nav_origin
                    if self.expected_inbox_url is None and isinstance(nav_url, str) and nav_url:
                        self.expected_inbox_url = nav_url
            elif action == "wait_for" and (
                step_selector == _GMAIL_INBOX_SELECTOR or is_gmail_inbox_reverify
            ):
                origin = _url_origin(res_url)
                anchor = self.verified_inbox_origin or self.expected_inbox_origin
                if (
                    res_url is None
                    or origin is None
                    or (anchor is not None and origin != anchor)
                    or (self.verified_inbox_url is not None and res_url != self.verified_inbox_url)
                    or (
                        self.verified_inbox_url is None
                        and self.expected_inbox_url is not None
                        and not _matches_expected_inbox_url(res_url, self.expected_inbox_url)
                    )
                ):
                    self.inbox_verified = False
                    self.message_verified = False
                    self.verified_message_url = None
                    log(
                        f"[Warming] [{prof_name}] Step {step_idx}/{total_steps} ({action}) failed: unverified inbox URL/origin"
                    )
                    return "failed"
                self.verified_inbox_origin = origin
                if self.verified_inbox_url is None:
                    self.verified_inbox_url = res_url
                self.inbox_verified = True
                self.message_verified = False
                self.verified_message_url = None
                self.pending_inbox_reverify = False
                self.pending_message_verify = False
                self.pending_click_origin_url = None
            elif action == "click":
                self.inbox_verified = False
                self.message_verified = False
                self.verified_message_url = None
                self.pending_inbox_reverify = False
                self.pending_message_verify = True
                self.pending_click_origin_url = prev_url
            else:
                self.pending_message_verify = False
                self.pending_inbox_reverify = False
                self.pending_click_origin_url = None
                if (
                    res_url is not None
                    and self.verified_inbox_origin is not None
                    and _url_origin(res_url) != self.verified_inbox_origin
                ):
                    self.inbox_verified = False
                    self.message_verified = False
                    self.verified_message_url = None
                    log(
                        f"[Warming] [{prof_name}] Step {step_idx}/{total_steps} ({action}) left verified Gmail origin; stopping"
                    )
                    return "failed"
                if self.inbox_verified and (
                    res_url is None
                    or self.verified_inbox_url is None
                    or res_url != self.verified_inbox_url
                ):
                    self.inbox_verified = False
                    log(
                        f"[Warming] [{prof_name}] Step {step_idx}/{total_steps} ({action}) left verified inbox URL; stopping"
                    )
                    return "failed"
                if self.message_verified and (
                    res_url is None
                    or self.verified_message_url is None
                    or res_url != self.verified_message_url
                ):
                    self.message_verified = False
                    self.verified_message_url = None
                    log(
                        f"[Warming] [{prof_name}] Step {step_idx}/{total_steps} ({action}) left verified message URL; stopping"
                    )
                    return "failed"
            return None
        if action == "click":
            self.pending_inbox_reverify = False
            self.pending_message_verify = True
            self.pending_click_origin_url = prev_url
        else:
            self.pending_message_verify = False
            self.pending_inbox_reverify = False
            self.pending_click_origin_url = None
        return None

    def on_optional_step_error(
        self,
        *,
        action: str,
        step_err: Exception,
        last_seen_url: str | None,
        timeout_ms: int,
        run_probe: Callable[[str, int], tuple[str, str | None]],
        prof_name: str,
        step_idx: int,
        total_steps: int,
        log: Callable[[str], None],
    ) -> str | None:
        if self.require_opened_click and action == "click":
            if getattr(step_err, "error_code", None) != "action_timeout":
                self.inbox_verified = False
                self.message_verified = False
                self.verified_message_url = None
                return "failed"
            probe_ms = min(1500, max(200, timeout_ms))
            if self.verified_opens == 0:
                # Positively verify Gmail's empty-inbox marker instead of inferring empty from a missed click.
                p_status, empty_url = run_probe(_GMAIL_EMPTY_INBOX_SELECTOR, probe_ms)
                if p_status == "budget_cutoff":
                    return self.finish_outcome(budget_cutoff=True)
                if p_status in ("stopped", "timed_out", "interrupted"):
                    return p_status
                if (
                    p_status == "ok"
                    and self.verified_inbox_origin is not None
                    and _url_origin(empty_url) == self.verified_inbox_origin
                    and (self.verified_inbox_url is None or empty_url == self.verified_inbox_url)
                ):
                    log(f"[Warming] [{prof_name}] Verified empty inbox")
                    return "no_messages"
                self.inbox_verified = False
                log(
                    f"[Warming] [{prof_name}] Step {step_idx}/{total_steps} ({action}) missed without verified empty inbox; stopping"
                )
                return "failed"
            # Step immediately following Click 2 (or Pass 2+ click) re-verifies _GMAIL_INBOX_SELECTOR.
            self.inbox_verified = False
            self.message_verified = False
            self.verified_message_url = None
            self.pending_message_verify = False
            self.pending_click_origin_url = None
            self.pending_inbox_reverify = True
            return None
        if action == "click":
            # Only allow inbox fallback when the optional click was confirmed not to dispatch.
            self.pending_inbox_reverify = getattr(step_err, "error_code", None) == "action_timeout"
            self.pending_message_verify = not self.pending_inbox_reverify
            self.pending_click_origin_url = last_seen_url if self.pending_message_verify else None
            return None
        self.pending_message_verify = False
        self.pending_click_origin_url = None
        self.pending_inbox_reverify = False
        return None


_NO_OWNED_SESSION = object()


class WarmingSchedulerService:
    """Manages account warming presets, scheduled tasks, and automated browsing journeys.

    In-process script warming enforces per-profile exclusivity against other warming
    tasks (script<->script and script<->URL); external manual/API/MCP browser actions
    remain serialized per action in control.py rather than locked across sequences.
    """

    def __init__(self, file_path: str | None = None) -> None:
        self._explicit_path = file_path
        self._lock = threading.RLock()
        self._store_locked = False
        self._lease_lock = threading.RLock()
        self._tasks: dict[str, WarmingTask] = {}
        self._saved_tasks: dict[str, dict] = {}
        self._manual_peer_tasks: set[str] = set()
        self._cancel_flags: dict[str, threading.Event] = {}
        self._worker_cancel_flags: set[threading.Event] = set()
        self._live_progress: dict[str, str] = {}
        self._profile_active_users: dict[str, int] = {}
        self._profile_launched_by_warming: dict[str, int | None] = {}
        self._profile_script_owners: dict[str, threading.Event] = {}
        self._daemon_stop = threading.Event()
        self._daemon_thread: threading.Thread | None = None
        self._worker_threads: set[threading.Thread] = set()
        self._shutting_down = False
        self._daemon_log_fn: Callable[[str], None] | None = None
        self._daemon_on_update: Callable[[], None] | None = None
        self.reload()

    @property
    def file_path(self) -> str:
        return self._explicit_path or app_config.WARMING_FILE

    def reload(self) -> None:
        with self._lock:
            try:
                self._tasks = self._read_tasks()
            except OSError as e:
                logger.error("Failed to load warming tasks from %s: %s", self.file_path, e)
                self._tasks = {}
            for task in self._tasks.values():
                if task.status == "running":
                    task.status = "idle"
            self._saved_tasks = self._snapshot()

    def _read_tasks(self) -> dict[str, WarmingTask]:
        try:
            with open(self.file_path, encoding="utf-8") as f:
                raw = json.load(f)
        except FileNotFoundError:
            return {}
        except ValueError as exc:
            raise OSError("Invalid warming task store") from exc
        items = raw.get("tasks", []) if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            raise OSError("Invalid warming task store")
        tasks = {}
        try:
            for index, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                if not item.get("id"):
                    payload = json.dumps([index, item], sort_keys=True).encode()
                    item = {**item, "id": hashlib.sha256(payload).hexdigest()[:10]}
                if (task := WarmingTask.from_dict(item)) is not None:
                    tasks[task.id] = task
        except (TypeError, ValueError, OverflowError) as exc:
            raise OSError("Invalid warming task store") from exc
        return tasks

    def _snapshot(self) -> dict[str, dict]:
        return {tid: task.to_dict() for tid, task in self._tasks.items()}

    @contextlib.contextmanager
    def _store_lease(self, *, timeout: float = STORE_WAIT_SECONDS) -> Iterator[None]:
        with self._lock:
            if self._store_locked:
                yield
                return
            with waiting_lease(self.file_path, timeout):
                self._store_locked = True
                try:
                    yield
                finally:
                    self._store_locked = False

    def _save(self) -> None:
        with self._store_lease():
            disk = {tid: task.to_dict() for tid, task in self._read_tasks().items()}
            current = self._snapshot()
            # Persist only local changes so stale snapshots cannot undo another writer's edits.
            for tid in self._saved_tasks.keys() - current.keys():
                disk.pop(tid, None)
            for tid, task in current.items():
                previous = self._saved_tasks.get(tid)
                if previous is None:
                    disk[tid] = task
                elif tid in disk:
                    disk[tid].update(
                        {key: value for key, value in task.items() if value != previous[key]}
                    )
            self._write_tasks(disk)
            self._saved_tasks = current

    def _write_tasks(self, tasks: dict[str, dict]) -> None:
        path = self.file_path
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".warming_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(list(tasks.values()), f, indent=2, ensure_ascii=False)
            replace_file(tmp_path, path)
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise

    def list_tasks(self) -> list[WarmingTask]:
        with self._lock:
            try:
                with self._store_lease():
                    tasks = self._read_tasks()
            except OSError as exc:
                logger.error("Failed to load warming tasks from %s: %s", self.file_path, exc)
                return list(self._tasks.values())
            for tid, saved in tasks.items():
                if saved.status == "running" and tid not in self._cancel_flags:
                    try:
                        with profile_lease(self._run_lease_path(tid)):
                            saved.status = "idle"
                    except OSError:
                        pass
            for tid in tasks.keys() & self._tasks.keys():
                task = self._tasks[tid]
                changes = {}
                if (previous := self._saved_tasks.get(tid)) is not None:
                    changes = {
                        key: value
                        for key, value in task.to_dict().items()
                        if value != previous[key]
                    }
                if tid in self._cancel_flags:
                    changes["status"] = task.status
                if changes:
                    tasks[tid] = replace(tasks[tid], **changes)
            return list(tasks.values())

    def get_task(self, task_id: str) -> WarmingTask | None:
        with self._lock:
            return self._tasks.get(task_id)

    def live_progress(self, task_id: str) -> str:
        with self._lock:
            return self._live_progress.get(task_id, "")

    @contextlib.contextmanager
    def retarget_profile(self, old_name: str, new_name: str) -> Iterator[None]:
        with contextlib.ExitStack() as lease:
            try:
                lease.enter_context(self._store_lease())
                latest = self._read_tasks()
            except OSError as exc:
                logger.exception("Could not read warming targets for rename")
                raise WarmingTargetSaveError("Could not save renamed warming targets") from exc
            for tid, task in latest.items():
                if task.status == "running" and tid not in self._cancel_flags:
                    task.status = "idle"
                if tid in self._tasks:
                    current = self._tasks[tid]
                    current.__dict__.update(vars(task))
                    latest[tid] = current
            self._tasks = latest
            self._saved_tasks = self._snapshot()
            previous = [
                (task, task.profile_names)
                for task in self._tasks.values()
                if old_name in task.profile_names
            ]
            if not previous:
                yield
                return
            for task, names in previous:
                task.profile_names = [new_name if name == old_name else name for name in names]
            try:
                try:
                    self._save()
                except OSError as exc:
                    logger.exception("Could not save renamed warming targets")
                    raise WarmingTargetSaveError("Could not save renamed warming targets") from exc
            except Exception:
                for task, names in previous:
                    task.profile_names = names
                raise
            try:
                yield
            except Exception:
                for task, names in previous:
                    task.profile_names = names
                self._save()
                raise

    def add_task(
        self,
        name: str,
        profile_names: list[str],
        preset: str = "youtube_trust",
        custom_urls: list[str] | str | None = None,
        duration_minutes: int = 3,
        schedule_time: str = "",
        repeat_daily: bool = True,
        enabled: bool = True,
        script_steps: list[dict[str, Any]] | str | None = None,
        headless: bool | None = None,
    ) -> WarmingTask | None:
        clean_name = (name or "").strip()
        clean_profiles = [p.strip() for p in profile_names if p and p.strip()]
        if not clean_name or not clean_profiles:
            return None
        sched = (schedule_time or "").strip()
        if not validate_schedule_time(sched):
            return None
        if preset not in WARMING_PRESETS:
            preset = "youtube_trust"
        if preset == "script":
            if script_steps is None:
                return None
            try:
                steps = normalize_warming_steps(script_steps)
            except ValueError:
                return None
            urls: list[str] = []
        else:
            if script_steps:
                return None
            steps = []
            raw_tokens = (
                custom_urls.split()
                if isinstance(custom_urls, str)
                else [str(u).strip() for u in (custom_urls or []) if str(u).strip()]
            )
            urls = normalize_warming_urls(raw_tokens)
            if (preset == "custom" or raw_tokens) and not urls:
                return None
        with self._lock:
            tid = secrets.token_hex(5)
            task = WarmingTask(
                id=tid,
                name=clean_name,
                profile_names=clean_profiles,
                preset=preset,
                custom_urls=urls,
                script_steps=steps,
                duration_minutes=max(1, min(60, int(duration_minutes or 3))),
                schedule_time=sched,
                repeat_daily=repeat_daily,
                enabled=enabled,
                headless=bool(headless) if headless is not None else None,
            )
            self._tasks[tid] = task
            try:
                self._save()
            except Exception:
                del self._tasks[tid]
                raise
            return task

    def delete_task(self, task_id: str) -> bool:
        with self._store_lease():
            tasks = self._read_tasks()
            if task_id not in tasks:
                return False
            del tasks[task_id]
            self._write_tasks({tid: task.to_dict() for tid, task in tasks.items()})
            self._tasks.pop(task_id, None)
            self._saved_tasks.pop(task_id, None)
            self._manual_peer_tasks.discard(task_id)
            cancel = self._cancel_flags.pop(task_id, None)
            self._live_progress.pop(task_id, None)
            if cancel:
                cancel.set()
            else:
                # Runs take this lease only under the store lease, after checking the task exists.
                discard_lease(self._run_lease_path(task_id))
            return True

    def stop_task(self, task_id: str) -> bool:
        """Stop a run, waiting for the process that owns it when that is another process."""
        with self._store_lease():
            tasks = self._read_tasks()
            saved = tasks.get(task_id)
            if saved is None:
                return False
            saved.status = "idle"
            self._write_tasks({tid: task.to_dict() for tid, task in tasks.items()})
            if task := self._tasks.get(task_id):
                task.status = "idle"
                if (previous := self._saved_tasks.get(task_id)) is not None:
                    previous["status"] = "idle"
            cancel = self._cancel_flags.get(task_id)
            if cancel:
                cancel.set()
                return True
        try:
            with waiting_lease(self._run_lease_path(task_id), PEER_STOP_WAIT_SECONDS):
                pass
        except (BlockingIOError, PermissionError) as exc:
            raise WarmingStopTimeout(task_id) from exc
        return True

    def _run_lease_path(self, task_id: str) -> str:
        return f"{self.file_path}.run-{task_id}"

    def _own_run(
        self,
        run_lease: contextlib.ExitStack,
        task: WarmingTask,
        cancel_ev: threading.Event,
        *args,
    ) -> bool:
        """Run the task while holding its cross-process run lease, released after the result is saved."""
        with run_lease:
            try:
                threading.Thread(
                    target=self._watch_shared_stop, args=(task.id, cancel_ev), daemon=True
                ).start()
                return self._execute_task(task, cancel_ev, *args)
            finally:
                with self._lock:
                    self._forget_manual_peer_task(task.id)

    def _forget_manual_peer_task(self, task_id: str) -> None:
        if task_id in self._manual_peer_tasks:
            self._manual_peer_tasks.remove(task_id)
            self._tasks.pop(task_id, None)
            self._saved_tasks.pop(task_id, None)
            self._cancel_flags.pop(task_id, None)

    def _watch_shared_stop(self, task_id: str, cancel_ev: threading.Event) -> None:
        """Carry a Stop or Delete that a peer process wrote to the shared file to this run."""
        while True:
            time.sleep(SHARED_STOP_POLL_SECONDS)
            if cancel_ev.is_set() or self._cancel_flags.get(task_id) is not cancel_ev:
                return
            try:
                saved = self._read_tasks().get(task_id)
            except OSError:
                continue
            if saved is None or saved.status != "running":
                cancel_ev.set()
                return

    def execute_task_sync(
        self,
        task_id: str,
        pm: IProfileManager,
        bl: IBrowserLauncher,
        log_fn: Callable[[str], None] | None = None,
        step_dwell_seconds: float | None = None,
        on_update: Callable[[], None] | None = None,
    ) -> bool:
        """Execute a warming task synchronously."""
        with self._store_lease():
            started = self._begin_task(task_id)
        if started is None:
            return False
        task, cancel_ev, _, run_lease = started
        return self._own_run(
            run_lease, task, cancel_ev, pm, bl, log_fn, step_dwell_seconds, on_update
        )

    def _begin_task(
        self, task_id: str, *, scheduled_slot: str | None = None, require_exists: bool = False
    ) -> tuple[WarmingTask, threading.Event, tuple[str, str], contextlib.ExitStack] | None:
        task = self._tasks.get(task_id)
        saved = self._read_tasks().get(task_id)
        if saved is None or (
            scheduled_slot is not None and (task is None or task_id in self._manual_peer_tasks)
        ):
            if require_exists:
                raise WarmingTaskNotFound(task_id)
            return None
        if task is not None and task.status == "running":
            return None
        run_lease = contextlib.ExitStack()
        try:
            run_lease.enter_context(profile_lease(self._run_lease_path(task_id)))
        # Another process is running this task: it owns the result.
        except (BlockingIOError, PermissionError):
            return None
        if task is None:
            task = saved
            self._saved_tasks[task_id] = task.to_dict()
            self._tasks[task_id] = task
            self._manual_peer_tasks.add(task_id)
        previous_state = task.status, task.last_triggered_slot
        task.status = "running"
        if scheduled_slot is not None and scheduled_slot > task.last_triggered_slot:
            task.last_triggered_slot = scheduled_slot
        cancel_ev = threading.Event()
        self._cancel_flags[task_id] = cancel_ev
        try:
            self._save()
        except Exception:
            task.status, task.last_triggered_slot = previous_state
            self._cancel_flags.pop(task_id, None)
            self._forget_manual_peer_task(task_id)
            run_lease.close()
            raise
        run_task = replace(saved, status=task.status, last_triggered_slot=task.last_triggered_slot)
        return run_task, cancel_ev, previous_state, run_lease

    @staticmethod
    def _safe_step_error(exc: Exception) -> str:
        status = getattr(exc, "status", None)
        if isinstance(exc, BrowserControlError) or isinstance(status, int):
            return f"{type(exc).__name__} (HTTP {status})"
        return type(exc).__name__

    @staticmethod
    def _is_unknown_state_error(exc: Exception) -> bool:
        if isinstance(exc, (TimeoutError, PartialActionError)):
            return True
        if getattr(exc, "unknown_state", False) is True:
            return True
        if getattr(exc, "error_code", None) == "state_uncertain":
            return True
        return getattr(exc, "status", None) in (409, 503, 504)

    @staticmethod
    def _supports_require_current(bl: IBrowserLauncher) -> bool:
        ctrl_params = inspect.signature(bl.control).parameters
        return "require_current" in ctrl_params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in ctrl_params.values()
        )

    @staticmethod
    def _supports_page_pin(bl: IBrowserLauncher) -> bool:
        ctrl_params = inspect.signature(bl.control).parameters
        return "target_page_id" in ctrl_params and "return_page_id" in ctrl_params

    @staticmethod
    def _supports_headless_launch(bl: IBrowserLauncher) -> bool:
        start_fn = getattr(bl, "start_thread", None)
        if not callable(start_fn):
            return False
        start_params = inspect.signature(start_fn).parameters
        return "headless" in start_params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in start_params.values()
        )

    @staticmethod
    def _supports_on_start_launch(bl: IBrowserLauncher) -> bool:
        start_fn = getattr(bl, "start_thread", None)
        if not callable(start_fn):
            return False
        start_params = inspect.signature(start_fn).parameters
        return "on_start" in start_params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in start_params.values()
        )

    @staticmethod
    def _supports_kwarg(fn: Any, kw: str) -> bool:
        if not callable(fn):
            return False
        params = inspect.signature(fn).parameters
        return kw in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    def _run_script_steps(
        self,
        prof_name: str,
        steps: list[dict[str, Any]],
        cancel_ev: threading.Event,
        bl: IBrowserLauncher,
        log: Callable[[str], None],
        total_budget_seconds: float,
        step_dwell_seconds: float | None,
        *,
        repeat_until_budget: bool = False,
        require_opened_click: bool = False,
        expected_session_id: int | None = None,
    ) -> str:
        single_pass = step_dwell_seconds is not None
        deadline = time.monotonic() + total_budget_seconds if not single_pass else None
        waited_samples: list[float] = []
        total_steps = len(steps)
        acted_any = False
        has_target = False
        pinned_page_id: str | None = None
        supports_pin = self._supports_require_current(bl)
        supports_page_pin = self._supports_page_pin(bl)
        session_kw: dict[str, Any] = (
            {"expected_session_id": expected_session_id}
            if expected_session_id is not None
            and self._supports_kwarg(bl.control, "expected_session_id")
            else {}
        )
        last_seen_url: str | None = None
        verifier = _GmailVerifier(require_opened_click)
        pass_idx = 0
        exhausted_deeper_rows = False
        opened_gmail_indices: list[int] = []

        def _finish_outcome(*, budget_cutoff: bool) -> str:
            return verifier.finish_outcome(budget_cutoff=budget_cutoff)

        def _dispatch(
            act: str, act_params: dict[str, Any], timeout_s: float, pin_target: bool
        ) -> tuple[bool, Any]:
            nonlocal pinned_page_id
            if supports_page_pin:
                if not pin_target:
                    res = bl.control(
                        prof_name,
                        act,
                        act_params,
                        timeout=timeout_s,
                        return_page_id=True,
                        **session_kw,
                    )
                    pid = res[1] if isinstance(res, tuple) and len(res) == 2 else None
                    if not isinstance(pid, str) or not pid:
                        return False, None
                    pinned_page_id = pid
                    return True, res[0]
                return True, bl.control(
                    prof_name,
                    act,
                    act_params,
                    timeout=timeout_s,
                    require_current=True,
                    target_page_id=pinned_page_id,
                    **session_kw,
                )
            if pin_target and supports_pin:
                return True, bl.control(
                    prof_name,
                    act,
                    act_params,
                    timeout=timeout_s,
                    require_current=True,
                    **session_kw,
                )
            return True, bl.control(prof_name, act, act_params, timeout=timeout_s, **session_kw)

        def _run_gmail_probe(selector: str, timeout_ms: int) -> tuple[str, str | None]:
            if cancel_ev.is_set():
                return "stopped", None
            probe_ctrl_timeout = min(30.0, max(5.0, timeout_ms / 1000.0 + 5.0))
            if deadline is not None:
                wall_rem = deadline - time.monotonic()
                wait_rem = max(0.0, total_budget_seconds - math.fsum(waited_samples))
                probe_rem = min(wait_rem, wall_rem) if repeat_until_budget else wall_rem
                if probe_rem <= 0:
                    return "budget_cutoff", None
                if repeat_until_budget and acted_any and probe_rem < probe_ctrl_timeout:
                    if cancel_ev.wait(probe_rem):
                        return "stopped", None
                    if not single_pass:
                        waited_samples.append(probe_rem)
                    return "budget_cutoff", None
                ctrl_t = min(probe_ctrl_timeout, probe_rem)
                req_ms = max(1, min(timeout_ms, int(probe_rem * 1000)))
            else:
                ctrl_t = probe_ctrl_timeout
                req_ms = timeout_ms
            try:
                probe_has_pid, probe_payload = _dispatch(
                    "wait_for",
                    {"selector": selector, "timeout": req_ms},
                    ctrl_t,
                    has_target,
                )
            except Exception as probe_err:
                if cancel_ev.is_set():
                    return "stopped", None
                if (
                    getattr(probe_err, "error_code", None) == "deadline_expired"
                    and getattr(probe_err, "unknown_state", True) is False
                    and getattr(probe_err, "settled", None) is True
                ):
                    return "timed_out", None
                if self._is_unknown_state_error(probe_err):
                    if deadline is not None and time.monotonic() >= deadline:
                        return "timed_out", None
                    return "interrupted", None
                return "miss", None
            if not probe_has_pid:
                return "interrupted", None
            probe_url = (
                probe_payload.get("url")
                if isinstance(probe_payload, dict) and isinstance(probe_payload.get("url"), str)
                else None
            )
            return "ok", probe_url

        def _finish_mid_read_cutoff() -> str:
            if cancel_ev.is_set():
                return "stopped"
            if not verifier.can_mid_read_cutoff():
                return _finish_outcome(budget_cutoff=True)
            if deadline is not None:
                wall_rem = deadline - time.monotonic()
                wait_rem = max(0.0, total_budget_seconds - math.fsum(waited_samples))
                probe_rem = min(wait_rem, wall_rem) if repeat_until_budget else wall_rem
                if probe_rem <= 0.05:
                    return "timed_out"
                probe_ctrl_t = min(_MID_READ_FINAL_PROBE_RESERVE_S, probe_rem)
                probe_ms = max(50, min(1200, int(probe_ctrl_t * 600)))
            else:
                probe_ctrl_t = _MID_READ_FINAL_PROBE_RESERVE_S
                probe_ms = 1200
            try:
                probe_has_pid, probe_payload = _dispatch(
                    "wait_for",
                    {"selector": _GMAIL_MESSAGE_VIEW_SELECTOR, "timeout": probe_ms},
                    probe_ctrl_t,
                    has_target,
                )
            except Exception as probe_err:
                if cancel_ev.is_set():
                    return "stopped"
                if (
                    getattr(probe_err, "error_code", None) == "deadline_expired"
                    and getattr(probe_err, "unknown_state", True) is False
                    and getattr(probe_err, "settled", None) is True
                ):
                    return "timed_out"
                if self._is_unknown_state_error(probe_err):
                    if deadline is not None and time.monotonic() >= deadline:
                        return "timed_out"
                    return "interrupted"
                verifier.message_verified = False
                verifier.verified_message_url = None
                log(
                    f"[Warming] [{prof_name}] Mid-read cutoff failed live message verification; stopping"
                )
                return "failed"
            if cancel_ev.is_set():
                return "stopped"
            if not probe_has_pid:
                return "interrupted"
            probe_url = (
                probe_payload.get("url")
                if isinstance(probe_payload, dict) and isinstance(probe_payload.get("url"), str)
                else None
            )
            if not verifier.verify_live_message(probe_url):
                log(
                    f"[Warming] [{prof_name}] Mid-read cutoff detected message URL/origin drift; stopping"
                )
                return "failed"
            return verifier.finish_outcome(budget_cutoff=True, live_message_verified=True)

        while not cancel_ev.is_set():
            pass_waited = 0.0
            pass_acted = False
            pass_click_idx = 0
            for step_idx, step in enumerate(steps, 1):
                if cancel_ev.is_set():
                    return "stopped"
                effective_remaining: float | None = None
                if deadline is not None:
                    wall_rem = max(0.0, deadline - time.monotonic())
                    wait_rem = max(0.0, total_budget_seconds - math.fsum(waited_samples))
                    effective_remaining = (
                        min(wait_rem, wall_rem) if repeat_until_budget else wall_rem
                    )
                    if effective_remaining <= 0:
                        if repeat_until_budget and acted_any:
                            if verifier.can_mid_read_cutoff():
                                return _finish_mid_read_cutoff()
                            return _finish_outcome(budget_cutoff=True)
                        log(
                            f"[Warming] [{prof_name}] Script budget reached before step {step_idx}/{total_steps}"
                        )
                        return "timed_out"

                action = step["action"]
                if action not in WARMING_SCRIPT_ACTIONS:
                    log(f"[Warming] [{prof_name}] Rejected unsupported step action '{action}'")
                    return "failed"

                if action == "wait":
                    if step_dwell_seconds is not None:
                        requested_wait = max(0.0, float(step_dwell_seconds))
                    elif "seconds" in step:
                        requested_wait = float(step["seconds"])
                    else:
                        requested_wait = random.uniform(float(step["min_s"]), float(step["max_s"]))
                    reserve_s = (
                        _MID_READ_FINAL_PROBE_RESERVE_S
                        if (repeat_until_budget and verifier.can_mid_read_cutoff())
                        else 0.0
                    )
                    if effective_remaining is not None:
                        wait_cap = max(0.0, effective_remaining - reserve_s)
                        truncated = requested_wait > wait_cap
                        wait_s = min(requested_wait, wait_cap)
                    else:
                        truncated = False
                        wait_s = requested_wait
                    log(
                        f"[Warming] [{prof_name}] Step {step_idx}/{total_steps}: wait ({wait_s:.1f}s)"
                    )
                    if wait_s > 0:
                        if cancel_ev.wait(wait_s):
                            return "stopped"
                    elif cancel_ev.is_set():
                        return "stopped"
                    if not single_pass:
                        waited_samples.append(wait_s)
                    pass_waited += wait_s
                    if truncated or (
                        repeat_until_budget
                        and not single_pass
                        and math.fsum(waited_samples) >= total_budget_seconds
                    ):
                        if repeat_until_budget and acted_any:
                            if verifier.can_mid_read_cutoff():
                                return _finish_mid_read_cutoff()
                            return _finish_outcome(budget_cutoff=True)
                        log(
                            f"[Warming] [{prof_name}] Script budget reached during wait step {step_idx}/{total_steps}"
                        )
                        return "timed_out"
                    # Preserve unconsumed click outcome across no-dispatch waits until verified or invalidated by a real action.
                    continue

                params = {k: v for k, v in step.items() if k not in ("action", "optional")}
                step_timeout_clamped = False
                is_gmail_msg_verify, is_gmail_inbox_reverify = verifier.prepare_step(
                    action, step.get("selector"), params
                )
                if action == "click":
                    want_humanize = (
                        bool(step["humanize"]) if "humanize" in step else repeat_until_budget
                    )
                    if supports_page_pin and ("humanize" in step or repeat_until_budget):
                        params["humanize"] = want_humanize
                    if require_opened_click:
                        if want_humanize and not single_pass and supports_page_pin:
                            params["selector"] = _GMAIL_ROW_CLICK_SELECTOR
                            params["random_within"] = min(20, 6 + 4 * pass_idx)
                            params["exclude_indices"] = list(opened_gmail_indices)
                        elif pass_idx >= 1:
                            if pass_click_idx == 0:
                                row_n = 2 * pass_idx + 1
                                params["selector"] = (
                                    f"tr.zA:nth-of-type({row_n}) td.a4W:visible, "
                                    f"tr.zA:nth-of-type({row_n}) span.bog:visible, "
                                    f"tr.zA:nth-of-type({row_n}) .y6:visible"
                                )
                            else:
                                row_n = 2 * pass_idx + 1 + pass_click_idx
                                params["selector"] = (
                                    f"tr.zA:nth-of-type({row_n}) td.a4W:visible, "
                                    f"tr.zA:nth-of-type({row_n + 1}) td.a4W:visible"
                                )
                        pass_click_idx += 1
                try:
                    if action == "type" and "texts" in params:
                        choices = params.pop("texts")
                        params["text"] = random.choice(choices)
                    if action in ("navigate", "tab_new") and params.get("url") is not None:
                        params["url"] = _validate_script_url(params["url"])
                    if (
                        action == "navigate"
                        and require_opened_click
                        and pass_idx >= 1
                        and verifier.inbox_verified
                        and verifier.verified_inbox_origin is not None
                        and last_seen_url is not None
                        and last_seen_url == verifier.verified_inbox_url
                        and _url_origin(params.get("url")) == verifier.verified_inbox_origin
                        and (
                            params.get("url") == verifier.verified_inbox_url
                            or "#inbox" in str(params.get("url") or "")
                        )
                        and bool(step.get("humanize", True))
                        and supports_page_pin
                    ):
                        log(
                            f"[Warming] [{prof_name}] Step {step_idx}/{total_steps}: navigate (already in inbox)"
                        )
                        continue
                    if (
                        action == "navigate"
                        and require_opened_click
                        and verifier.message_verified
                        and verifier.verified_inbox_origin is not None
                        and verifier.verified_inbox_url is not None
                        and verifier.verified_message_url is not None
                        and _url_origin(params.get("url")) == verifier.verified_inbox_origin
                        and (
                            params.get("url") == verifier.verified_inbox_url
                            or "#inbox" in str(params.get("url") or "")
                        )
                        and supports_page_pin
                    ):
                        params["url"] = verifier.verified_inbox_url
                        params["expected_source_url"] = verifier.verified_message_url
                    if (
                        action == "scroll"
                        and params.get("humanize", True)
                        and repeat_until_budget
                        and not single_pass
                    ):
                        base_dy = float(params.get("delta_y", 380.0))
                        params["delta_y"] = round(
                            max(-10_000.0, min(10_000.0, base_dy * random.uniform(0.76, 1.24))),
                            1,
                        )
                        base_steps = int(params.get("steps", 6))
                        params["steps"] = max(3, min(14, base_steps + random.randint(-2, 2)))
                    if "timeout" in params:
                        base_ctrl_timeout = min(30.0, max(5.0, params["timeout"] / 1000.0 + 5.0))
                    elif action in ("navigate", "tab_new"):
                        base_ctrl_timeout = 25.0
                    else:
                        base_ctrl_timeout = 10.0

                    if deadline is not None:
                        wall_rem = deadline - time.monotonic()
                        wait_rem = max(0.0, total_budget_seconds - math.fsum(waited_samples))
                        rem = min(wait_rem, wall_rem) if repeat_until_budget else wall_rem
                        if rem <= 0:
                            if repeat_until_budget and acted_any:
                                if verifier.can_mid_read_cutoff():
                                    return _finish_mid_read_cutoff()
                                return _finish_outcome(budget_cutoff=True)
                            log(
                                f"[Warming] [{prof_name}] Script budget reached before step {step_idx}/{total_steps}"
                            )
                            return "timed_out"
                        if repeat_until_budget and acted_any and rem < base_ctrl_timeout:
                            # Stop at a safe pre-action boundary rather than clamping a mid-flight browser call.
                            reserve_s = (
                                _MID_READ_FINAL_PROBE_RESERVE_S
                                if verifier.can_mid_read_cutoff()
                                else 0.0
                            )
                            wait_s = max(0.0, rem - reserve_s)
                            if wait_s > 0:
                                if cancel_ev.wait(wait_s):
                                    return "stopped"
                                if not single_pass:
                                    waited_samples.append(wait_s)
                            elif cancel_ev.is_set():
                                return "stopped"
                            log(
                                f"[Warming] [{prof_name}] Duration budget reached safely before step {step_idx}/{total_steps} ({action})"
                            )
                            if verifier.can_mid_read_cutoff():
                                return _finish_mid_read_cutoff()
                            return _finish_outcome(budget_cutoff=True)
                        ctrl_timeout = min(base_ctrl_timeout, rem)
                        if "timeout" in params:
                            clamped_ms = max(1, min(params["timeout"], int(rem * 1000)))
                            step_timeout_clamped = clamped_ms < params["timeout"]
                            params["timeout"] = clamped_ms
                    else:
                        ctrl_timeout = base_ctrl_timeout

                    pin_target = has_target and action not in _TAB_SWITCH_ACTIONS
                    prev_url = last_seen_url
                    has_pid, payload = _dispatch(action, params, ctrl_timeout, pin_target)
                    if not has_pid:
                        log(
                            f"[Warming] [{prof_name}] Step {step_idx}/{total_steps} ({action}) interrupted: missing page identity"
                        )
                        return "interrupted"

                    acted_any = True
                    pass_acted = True
                    has_target = True
                    if (
                        action == "click"
                        and isinstance(payload, dict)
                        and isinstance(payload.get("matched_index"), int)
                        and payload["matched_index"] not in opened_gmail_indices
                    ):
                        opened_gmail_indices.append(payload["matched_index"])

                    res_url = (
                        payload.get("url")
                        if isinstance(payload, dict) and isinstance(payload.get("url"), str)
                        else None
                    )
                    if res_url is not None:
                        last_seen_url = res_url
                    fail_outcome = verifier.on_step_success(
                        action=action,
                        step_selector=step.get("selector"),
                        nav_url=params.get("url"),
                        prev_url=prev_url,
                        res_url=res_url,
                        is_gmail_msg_verify=is_gmail_msg_verify,
                        is_gmail_inbox_reverify=is_gmail_inbox_reverify,
                        prof_name=prof_name,
                        step_idx=step_idx,
                        total_steps=total_steps,
                        log=log,
                    )
                    if fail_outcome is not None:
                        return fail_outcome
                    if require_opened_click and is_gmail_inbox_reverify and pass_idx >= 1:
                        exhausted_deeper_rows = True
                        if step.get("selector") == _GMAIL_CLICK1_VERIFY_SELECTOR:
                            log(
                                f"[Warming] [{prof_name}] Pass {pass_idx + 1}: no more deeper emails in inbox; finishing"
                            )
                            return "ok"

                    # Never log typed text or raw URLs/credentials in warming logs.
                    log(f"[Warming] [{prof_name}] Step {step_idx}/{total_steps}: {action}")
                except Exception as step_err:
                    if cancel_ev.is_set():
                        return "stopped"
                    err_label = self._safe_step_error(step_err)
                    if (
                        getattr(step_err, "error_code", None) == "deadline_expired"
                        and getattr(step_err, "unknown_state", True) is False
                        and getattr(step_err, "settled", None) is True
                    ):
                        budget_done = (deadline is not None and time.monotonic() >= deadline) or (
                            not single_pass and math.fsum(waited_samples) >= total_budget_seconds
                        )
                        log(
                            f"[Warming] [{prof_name}] Step {step_idx}/{total_steps} ({action}) deadline expired: {err_label}"
                        )
                        if repeat_until_budget and acted_any and budget_done:
                            return _finish_outcome(budget_cutoff=True)
                        return "timed_out"
                    if self._is_unknown_state_error(step_err):
                        log(
                            f"[Warming] [{prof_name}] Step {step_idx}/{total_steps} ({action}) interrupted: {err_label}"
                        )
                        if deadline is not None and time.monotonic() >= deadline:
                            return "timed_out"
                        return "interrupted"
                    if step.get("optional"):
                        log(
                            f"[Warming] [{prof_name}] Optional step {step_idx}/{total_steps} ({action}) warning: {err_label}"
                        )
                        if (
                            step_timeout_clamped
                            and getattr(step_err, "error_code", None) == "action_timeout"
                        ):
                            if (
                                repeat_until_budget
                                and acted_any
                                and (
                                    (deadline is not None and time.monotonic() >= deadline)
                                    or (
                                        not single_pass
                                        and math.fsum(waited_samples) >= total_budget_seconds
                                    )
                                )
                            ):
                                return _finish_outcome(budget_cutoff=True)
                            log(
                                f"[Warming] [{prof_name}] Script budget reached on optional step {step_idx}/{total_steps}"
                            )
                            return "timed_out"
                        if getattr(step_err, "error_code", None) in (
                            "action_timeout",
                            "action_error",
                        ):
                            if supports_page_pin and not has_target:
                                err_pid = getattr(step_err, "page_id", None)
                                if isinstance(err_pid, str) and err_pid:
                                    pinned_page_id = err_pid
                                    has_target = True
                                else:
                                    return "interrupted"
                            else:
                                has_target = True
                        opt_outcome = verifier.on_optional_step_error(
                            action=action,
                            step_err=step_err,
                            last_seen_url=last_seen_url,
                            timeout_ms=int(step.get("timeout", 1500)),
                            run_probe=_run_gmail_probe,
                            prof_name=prof_name,
                            step_idx=step_idx,
                            total_steps=total_steps,
                            log=log,
                        )
                        if opt_outcome is not None:
                            return opt_outcome
                        continue
                    log(
                        f"[Warming] [{prof_name}] Step {step_idx}/{total_steps} ({action}) failed: {err_label}"
                    )
                    return "failed"

            verifier.mark_pass_completed()
            pass_idx += 1
            if require_opened_click and verifier.verified_opens == 0:
                break
            if (
                exhausted_deeper_rows
                or not repeat_until_budget
                or single_pass
                or cancel_ev.is_set()
                or math.fsum(waited_samples) >= total_budget_seconds
                or (deadline is not None and time.monotonic() >= deadline)
                or pass_waited <= 0
                or not pass_acted
            ):
                break

        if cancel_ev.is_set():
            return "stopped"
        if not repeat_until_budget and deadline is not None and time.monotonic() > deadline:
            log(f"[Warming] [{prof_name}] Script budget exceeded before completion")
            return "timed_out"
        if not acted_any:
            return "failed"
        return _finish_outcome(budget_cutoff=False)

    def _execute_task(
        self,
        task: WarmingTask,
        cancel_ev: threading.Event,
        pm: IProfileManager,
        bl: IBrowserLauncher,
        log_fn: Callable[[str], None] | None,
        step_dwell_seconds: float | None,
        on_update: Callable[[], None] | None,
    ) -> bool:
        log = log_fn or (lambda m: logger.info(m))
        task_id = task.id
        steps = task.resolved_playbook_steps()
        is_playbook = bool(steps)
        urls = [] if is_playbook else task.resolved_urls()
        invalid_urls = (not is_playbook) and (not urls)
        targets = task.profile_names
        dur_mins = task.duration_minutes
        task_name = task.name
        requested_headless: bool | None = task.headless

        if on_update:
            with contextlib.suppress(Exception):
                on_update()

        kind_desc = f"{len(steps)} step(s)" if is_playbook else f"{len(urls)} sites"
        mode_desc = (
            ", hidden browser"
            if requested_headless is True
            else (", visible browser" if requested_headless is False else "")
        )
        log(
            f"[Warming] Starting '{task_name}' for {len(targets)} profile(s) ({kind_desc}{mode_desc})"
        )

        total_budget_seconds = float(max(1, dur_mins) * 60)
        per_url_dwell = (
            float(step_dwell_seconds)
            if step_dwell_seconds is not None
            else min(20.0, max(2.0, total_budget_seconds / max(1, len(urls))))
        )

        succeeded = 0
        no_message_count = 0
        busy_count = 0
        timed_out_count = 0
        interrupted_count = 0
        launch_failed_count = 0
        if invalid_urls:
            log(
                f"[Warming] Task '{task_name}' has no valid HTTP/HTTPS URLs; update its custom URLs before running"
            )
        try:
            for prof_idx, prof_name in enumerate([] if invalid_urls else targets, 1):
                if cancel_ev.is_set():
                    break
                short_name = prof_name if len(prof_name) <= 18 else f"{prof_name[:17]}…"
                with self._lock:
                    if self._cancel_flags.get(task_id) is cancel_ev:
                        self._live_progress[task_id] = f"{prof_idx}/{len(targets)}: {short_name}"
                if on_update:
                    with contextlib.suppress(Exception):
                        on_update()
                launch_snap = snapshot_launch_profile(pm, prof_name)
                if launch_snap is None:
                    log(f"[Warming] Skipped missing profile '{prof_name}'")
                    continue
                prof, verify_launch_snapshot = launch_snap

                acquired_lease = False
                acquired_script_lock = False
                ran_profile = False
                active_session_fn = getattr(bl, "active_session_id", None)
                supports_session_id = callable(active_session_fn)
                has_route_api = isinstance(bl, BrowserLauncher) or callable(
                    getattr(type(bl), "active_session_route", None)
                )

                def _verify_reusable_route(
                    sid: int | None,
                    _has_api: bool = has_route_api,
                    _name: str = prof_name,
                    _prof: Any = prof,
                ) -> None:
                    if not _has_api:
                        return
                    active_route = bl.active_session_route(_name, expected_session_id=sid)
                    expected_route = LaunchRouteMetadata.from_profile(_prof)
                    if active_route is None or active_route != expected_route:
                        raise StaleLaunchProfileError(
                            "Running browser route differs from configured profile route"
                        )

                bound_session_id: int | None = None
                try:
                    with self._lease_lock:
                        if cancel_ev.is_set():
                            continue
                        active = self._profile_active_users.get(prof_name, 0)
                        script_busy = prof_name in self._profile_script_owners
                        if (is_playbook and (active > 0 or script_busy)) or (
                            not is_playbook and script_busy
                        ):
                            busy_count += 1
                            log(
                                f"[Warming] [{prof_name}] Busy: profile is in use by another warming task"
                            )
                            continue
                        if is_playbook:
                            self._profile_script_owners[prof_name] = cancel_ev
                            acquired_script_lock = True
                        self._profile_active_users[prof_name] = active + 1
                        acquired_lease = True
                        if supports_session_id:
                            bound_session_id = active_session_fn(prof_name)
                            need_launch = bound_session_id is None
                        else:
                            need_launch = not bl.is_running(prof_name)
                        started = False
                        launch_exc: Exception | None = None
                        launch_busy = False
                        launch_stale = False
                        if need_launch:
                            effective_headless = requested_headless
                            if effective_headless is False and not host_supports_headed():
                                inherited = (
                                    os.environ.get("FOXPROFILE_HEADLESS", "").strip().lower()
                                )
                                effective_headless = (
                                    None if inherited in ("1", "true", "yes", "virtual") else True
                                )
                                log(
                                    f"[Warming] [{prof_name}] Host has no display; launching hidden browser"
                                )
                            try:
                                launch_kwargs: dict[str, Any] = {}
                                if (
                                    effective_headless is not None
                                    and self._supports_headless_launch(bl)
                                ):
                                    launch_kwargs["headless"] = effective_headless
                                if self._supports_on_start_launch(bl):
                                    launch_kwargs["on_start"] = verify_launch_snapshot
                                else:
                                    verify_launch_snapshot()
                                if self._supports_kwarg(
                                    getattr(bl, "start_thread", None), "on_session_assigned"
                                ):

                                    def _on_session_assigned(sid: int) -> None:
                                        nonlocal bound_session_id
                                        bound_session_id = sid

                                    launch_kwargs["on_session_assigned"] = _on_session_assigned
                                started = bl.start_thread(prof, log, **launch_kwargs)
                                if not started:
                                    # Capture session identity before checking the snapshot so reuse stays pinned.
                                    if supports_session_id:
                                        bound_session_id = active_session_fn(prof_name)
                                    verify_launch_snapshot()
                                    _verify_reusable_route(bound_session_id)
                            except StaleLaunchProfileError:
                                launch_stale = True
                            except ProfileBusyError:
                                launch_busy = True
                            except Exception as exc:
                                launch_exc = exc
                            if started:
                                self._profile_launched_by_warming[prof_name] = bound_session_id
                        else:
                            try:
                                verify_launch_snapshot()
                                _verify_reusable_route(bound_session_id)
                            except StaleLaunchProfileError:
                                launch_stale = True
                            else:
                                if requested_headless is not None:
                                    log(
                                        f"[Warming] [{prof_name}] Profile is already running; reusing existing browser window (visibility applies only to new launches)"
                                    )

                    if launch_stale:
                        log(f"[Warming] Skipped changed profile '{prof_name}'")
                        continue
                    if launch_busy:
                        busy_count += 1
                        log(f"[Warming] [{prof_name}] Busy: profile is starting or locked")
                        continue
                    if launch_exc is not None:
                        launch_failed_count += 1
                        log(
                            f"[Warming] '{prof_name}' launch failed: {self._safe_step_error(launch_exc)}"
                        )
                        continue
                    if (
                        need_launch
                        and not started
                        and (
                            bound_session_id is None
                            if supports_session_id
                            else not bl.is_running(prof_name)
                        )
                    ):
                        launch_failed_count += 1
                        log(f"[Warming] '{prof_name}' launch failed")
                        continue

                    if need_launch and started:
                        wait_kw: dict[str, Any] = {}
                        if bound_session_id is not None and self._supports_kwarg(
                            getattr(bl, "wait_for_launch", None), "expected_session_id"
                        ):
                            wait_kw["expected_session_id"] = bound_session_id
                        ok, err = bl.wait_for_launch(prof_name, timeout=45.0, **wait_kw)
                        if not ok:
                            launch_failed_count += 1
                            log(f"[Warming] '{prof_name}' launch failed: {err}")
                            continue

                    ran_profile = True
                    if is_playbook:
                        is_builtin = task.preset != "script"
                        outcome = self._run_script_steps(
                            prof_name,
                            steps,
                            cancel_ev,
                            bl,
                            log,
                            total_budget_seconds,
                            step_dwell_seconds,
                            repeat_until_budget=is_builtin,
                            require_opened_click=(
                                task.preset == "gmail_trust" and not task.custom_urls
                            ),
                            expected_session_id=bound_session_id,
                        )
                        if outcome == "ok":
                            succeeded += 1
                        elif outcome == "no_messages":
                            no_message_count += 1
                        elif outcome == "timed_out":
                            timed_out_count += 1
                        elif outcome == "interrupted":
                            interrupted_count += 1
                        continue

                    visited_any = False
                    has_target = False
                    pinned_page_id: str | None = None
                    url_interrupted = False
                    supports_pin = self._supports_require_current(bl)
                    supports_page_pin = self._supports_page_pin(bl)
                    session_kw: dict[str, Any] = (
                        {"expected_session_id": bound_session_id}
                        if bound_session_id is not None
                        and self._supports_kwarg(bl.control, "expected_session_id")
                        else {}
                    )
                    single_pass = step_dwell_seconds is not None
                    remaining_dwell = total_budget_seconds
                    while not cancel_ev.is_set() and not url_interrupted:
                        visited_in_pass = False
                        for url in urls:
                            if cancel_ev.is_set() or (not single_pass and remaining_dwell <= 0):
                                break
                            safe_url = _redact_url_for_display(url)
                            try:
                                nav_params = {"url": url, "wait_until": "domcontentloaded"}
                                if supports_page_pin:
                                    if not has_target:
                                        res = bl.control(
                                            prof_name,
                                            "navigate",
                                            nav_params,
                                            timeout=25.0,
                                            return_page_id=True,
                                            **session_kw,
                                        )
                                        pid = (
                                            res[1]
                                            if isinstance(res, tuple) and len(res) == 2
                                            else None
                                        )
                                        if not isinstance(pid, str) or not pid:
                                            log(
                                                f"[Warming] [{prof_name}] Navigate interrupted on {safe_url}: missing page identity"
                                            )
                                            url_interrupted = True
                                            break
                                        pinned_page_id = pid
                                    else:
                                        bl.control(
                                            prof_name,
                                            "navigate",
                                            nav_params,
                                            timeout=25.0,
                                            require_current=True,
                                            target_page_id=pinned_page_id,
                                            **session_kw,
                                        )
                                elif has_target and supports_pin:
                                    bl.control(
                                        prof_name,
                                        "navigate",
                                        nav_params,
                                        timeout=25.0,
                                        require_current=True,
                                        **session_kw,
                                    )
                                else:
                                    bl.control(
                                        prof_name,
                                        "navigate",
                                        nav_params,
                                        timeout=25.0,
                                        **session_kw,
                                    )
                                visited_any = True
                                visited_in_pass = True
                                has_target = True
                                log(f"[Warming] [{prof_name}] Visited {safe_url}")
                            except Exception as nav_err:
                                if cancel_ev.is_set():
                                    break
                                err_label = self._safe_step_error(nav_err)
                                if self._is_unknown_state_error(nav_err):
                                    log(
                                        f"[Warming] [{prof_name}] Navigate interrupted on {safe_url}: {err_label}"
                                    )
                                    url_interrupted = True
                                    break
                                if supports_page_pin and not has_target:
                                    err_pid = getattr(nav_err, "page_id", None)
                                    if isinstance(err_pid, str) and err_pid:
                                        pinned_page_id = err_pid
                                        has_target = True
                                    else:
                                        log(
                                            f"[Warming] [{prof_name}] Navigate interrupted on {safe_url}: missing page identity"
                                        )
                                        url_interrupted = True
                                        break
                                log(
                                    f"[Warming] [{prof_name}] Navigate warning on {safe_url}: {err_label}"
                                )
                                continue

                            if cancel_ev.is_set():
                                break
                            dwell = (
                                per_url_dwell
                                if single_pass
                                else min(per_url_dwell, remaining_dwell)
                            )
                            if not single_pass:
                                remaining_dwell -= dwell
                            if dwell > 0:
                                t1 = dwell * 0.25
                                t2 = dwell * 0.40
                                scroll_phases: list[tuple[float, dict[str, Any]]] = [
                                    (
                                        t1,
                                        {
                                            "delta_y": random.randint(320, 620),
                                            "steps": random.randint(5, 9),
                                            "humanize": True,
                                        },
                                    ),
                                    (
                                        t2,
                                        {
                                            "delta_y": random.randint(360, 680),
                                            "steps": random.randint(6, 10),
                                            "humanize": True,
                                        },
                                    ),
                                ]
                                if dwell >= 6.0:
                                    scroll_phases.append(
                                        (
                                            0.0,
                                            {
                                                "delta_y": -random.randint(140, 260),
                                                "steps": random.randint(4, 7),
                                                "humanize": True,
                                            },
                                        )
                                    )
                                waited = 0.0
                                for wait_before, scroll_params in scroll_phases:
                                    if cancel_ev.is_set():
                                        break
                                    if wait_before > 0:
                                        if cancel_ev.wait(wait_before):
                                            break
                                        waited += wait_before
                                    if cancel_ev.is_set():
                                        break
                                    try:
                                        if supports_page_pin:
                                            bl.control(
                                                prof_name,
                                                "scroll",
                                                scroll_params,
                                                timeout=8.0,
                                                require_current=True,
                                                target_page_id=pinned_page_id,
                                                **session_kw,
                                            )
                                        elif supports_pin:
                                            bl.control(
                                                prof_name,
                                                "scroll",
                                                scroll_params,
                                                timeout=8.0,
                                                require_current=True,
                                                **session_kw,
                                            )
                                        else:
                                            bl.control(
                                                prof_name,
                                                "scroll",
                                                scroll_params,
                                                timeout=8.0,
                                                **session_kw,
                                            )
                                    except Exception as scroll_err:
                                        if cancel_ev.is_set():
                                            break
                                        if self._is_unknown_state_error(scroll_err):
                                            log(
                                                f"[Warming] [{prof_name}] Scroll interrupted on {safe_url}: {self._safe_step_error(scroll_err)}"
                                            )
                                            url_interrupted = True
                                        break
                                    if cancel_ev.is_set():
                                        break
                                if url_interrupted or cancel_ev.is_set():
                                    break
                                remaining_url_wait = max(0.0, dwell - waited)
                                if remaining_url_wait > 0:
                                    cancel_ev.wait(remaining_url_wait)
                        if (
                            single_pass
                            or url_interrupted
                            or not visited_in_pass
                            or remaining_dwell <= 0
                        ):
                            break

                    if url_interrupted:
                        interrupted_count += 1
                    elif visited_any:
                        succeeded += 1
                except Exception as e:
                    log(f"[Warming] Error warming '{prof_name}': {self._safe_step_error(e)}")
                finally:
                    if acquired_lease:
                        with self._lease_lock:
                            if (
                                acquired_script_lock
                                and self._profile_script_owners.get(prof_name) is cancel_ev
                            ):
                                self._profile_script_owners.pop(prof_name, None)
                            rem = self._profile_active_users.get(prof_name, 1) - 1
                            if rem > 0:
                                self._profile_active_users[prof_name] = rem
                                owned_candidate: Any = _NO_OWNED_SESSION
                            else:
                                self._profile_active_users.pop(prof_name, None)
                                owned_candidate = self._profile_launched_by_warming.get(
                                    prof_name, _NO_OWNED_SESSION
                                )
                        if owned_candidate is not _NO_OWNED_SESSION:
                            is_live = False
                            try:
                                is_live = bl.is_running(prof_name)
                            finally:
                                with self._lease_lock:
                                    if (
                                        self._profile_active_users.get(prof_name, 0) == 0
                                        and self._profile_launched_by_warming.get(
                                            prof_name, _NO_OWNED_SESSION
                                        )
                                        == owned_candidate
                                    ):
                                        owned_session = self._profile_launched_by_warming.pop(
                                            prof_name, _NO_OWNED_SESSION
                                        )
                                        if owned_session is not _NO_OWNED_SESSION and is_live:
                                            with contextlib.suppress(Exception):
                                                if (
                                                    owned_session is not None
                                                    and self._supports_kwarg(
                                                        getattr(bl, "stop_profile", None),
                                                        "expected_session_id",
                                                    )
                                                ):
                                                    bl.stop_profile(
                                                        prof_name,
                                                        expected_session_id=owned_session,
                                                    )
                                                else:
                                                    bl.stop_profile(prof_name)
                    if (
                        step_dwell_seconds is None
                        and ran_profile
                        and prof_idx < len(targets)
                        and not cancel_ev.is_set()
                    ):
                        gap_s = round(
                            random.uniform(_INTER_PROFILE_PAUSE_MIN_S, _INTER_PROFILE_PAUSE_MAX_S),
                            1,
                        )
                        log(f"[Warming] Waiting {gap_s:.1f}s before next profile...")
                        cancel_ev.wait(gap_s)
        finally:
            with self._lock:
                if self._cancel_flags.get(task_id) is cancel_ev:
                    self._live_progress.pop(task_id, None)

        with self._lock:
            is_current_owner = self._cancel_flags.get(task_id) is cancel_ev
            if is_current_owner:
                self._cancel_flags.pop(task_id, None)
                task = self._tasks.get(task_id)
                if task:
                    task.last_run = time.time()
                    if cancel_ev.is_set():
                        task.status = "idle"
                        task.last_result = f"Stopped ({succeeded}/{len(targets)})"
                    elif succeeded > 0:
                        task.status = "completed"
                        issues = []
                        if no_message_count:
                            issues.append(f"{no_message_count} no messages")
                        if interrupted_count:
                            issues.append(f"{interrupted_count} interrupted")
                        if timed_out_count:
                            issues.append(f"{timed_out_count} timed out")
                        if launch_failed_count:
                            issues.append(f"{launch_failed_count} launch failed")
                        if busy_count:
                            issues.append(f"{busy_count} busy")
                        suffix = f"; {', '.join(issues)}" if issues else ""
                        task.last_result = f"OK ({succeeded}/{len(targets)} profiles){suffix}"
                    elif no_message_count > 0:
                        task.status = "completed"
                        issues = []
                        if interrupted_count:
                            issues.append(f"{interrupted_count} interrupted")
                        if timed_out_count:
                            issues.append(f"{timed_out_count} timed out")
                        if launch_failed_count:
                            issues.append(f"{launch_failed_count} launch failed")
                        if busy_count:
                            issues.append(f"{busy_count} busy")
                        suffix = f"; {', '.join(issues)}" if issues else ""
                        task.last_result = (
                            f"No messages ({no_message_count}/{len(targets)} profiles){suffix}"
                        )
                    else:
                        task.status = "failed"
                        n_targets = len(targets)
                        if invalid_urls:
                            task.last_result = "Invalid URLs (update task URLs)"
                        else:
                            extra_issues: list[str] = []
                            if interrupted_count > 0:
                                primary = f"Interrupted (0/{n_targets} profiles)"
                                if timed_out_count:
                                    extra_issues.append(f"{timed_out_count} timed out")
                                if launch_failed_count:
                                    extra_issues.append(f"{launch_failed_count} launch failed")
                                if busy_count:
                                    extra_issues.append(f"{busy_count} busy")
                            elif timed_out_count > 0:
                                primary = f"Timed out (0/{n_targets} profiles)"
                                if launch_failed_count:
                                    extra_issues.append(f"{launch_failed_count} launch failed")
                                if busy_count:
                                    extra_issues.append(f"{busy_count} busy")
                            elif launch_failed_count > 0:
                                primary = f"Launch failed (0/{n_targets} profiles)"
                                if busy_count:
                                    extra_issues.append(f"{busy_count} busy")
                            elif busy_count > 0:
                                primary = f"Busy (0/{n_targets} profiles)"
                            else:
                                primary = f"Failed (0/{n_targets} profiles)"
                            suffix = f"; {', '.join(extra_issues)}" if extra_issues else ""
                            task.last_result = f"{primary}{suffix}"
                    if not task.repeat_daily and task.schedule_time:
                        task.enabled = False
                    with self._store_lease():
                        self._save()

        log(
            f"[Warming] Finished '{task_name}': {succeeded}/{len(targets)} profile(s) warmed"
            + (f" ({no_message_count} no messages)" if no_message_count else "")
            + (f" ({launch_failed_count} launch failed)" if launch_failed_count else "")
        )
        if on_update:
            with contextlib.suppress(Exception):
                on_update()
        return succeeded > 0 or no_message_count > 0

    def run_task_async(
        self,
        task_id: str,
        pm: IProfileManager,
        bl: IBrowserLauncher,
        log_fn: Callable[[str], None] | None = None,
        on_update: Callable[[], None] | None = None,
        *,
        require_exists: bool = False,
        scheduled_slot: str | None = None,
    ) -> bool:
        with self._lock:
            if self._shutting_down:
                return False
        with self._store_lease():
            with self._lock:
                if self._shutting_down:
                    return False
            started = self._begin_task(
                task_id, require_exists=require_exists, scheduled_slot=scheduled_slot
            )
            if started is None:
                return False
            task, cancel_ev, previous_state, run_lease = started

            def _worker() -> None:
                cur = _current_thread()
                try:
                    self._own_run(run_lease, task, cancel_ev, pm, bl, log_fn, None, on_update)
                finally:
                    with self._lock:
                        self._worker_threads.discard(cur)
                        self._worker_cancel_flags.discard(cancel_ev)

            worker = threading.Thread(target=_worker, daemon=True)
            with self._lock:
                if self._shutting_down:
                    current = self._tasks[task_id]
                    current.status, current.last_triggered_slot = previous_state
                    self._cancel_flags.pop(task_id, None)
                    try:
                        self._save()
                    finally:
                        self._forget_manual_peer_task(task_id)
                        run_lease.close()
                    return False
                self._worker_threads.add(worker)
                self._worker_cancel_flags.add(cancel_ev)
            try:
                worker.start()
            except RuntimeError:
                with self._lock:
                    self._worker_threads.discard(worker)
                    self._worker_cancel_flags.discard(cancel_ev)
                current = self._tasks[task_id]
                current.status, current.last_triggered_slot = previous_state
                self._cancel_flags.pop(task_id, None)
                try:
                    self._save()
                finally:
                    self._forget_manual_peer_task(task_id)
                    run_lease.close()
                raise
        return True

    def check_due_tasks(
        self,
        pm: IProfileManager,
        bl: IBrowserLauncher,
        log_fn: Callable[[str], None] | None = None,
        on_update: Callable[[], None] | None = None,
        now: datetime.datetime | None = None,
    ) -> list[str]:
        """Trigger any enabled scheduled task matching current HH:MM that has not run this minute."""
        dt = now or datetime.datetime.now()
        hhmm = dt.strftime("%H:%M")
        slot = dt.strftime("%Y-%m-%d %H:%M")
        triggered: list[str] = []
        with self._store_lease():
            latest = self._read_tasks()
            for task in self._tasks.values():
                saved = latest.get(task.id)
                if (
                    saved is None
                    or task.id in self._manual_peer_tasks
                    or not task.enabled
                    or not saved.enabled
                    or task.schedule_time != hhmm
                    or saved.schedule_time != hhmm
                    or task.last_triggered_slot >= slot
                    or saved.last_triggered_slot >= slot
                ):
                    continue
                if self.run_task_async(
                    task.id, pm, bl, log_fn=log_fn, on_update=on_update, scheduled_slot=slot
                ):
                    triggered.append(task.id)
        return triggered

    def start_daemon(
        self,
        pm: IProfileManager,
        bl: IBrowserLauncher,
        log_fn: Callable[[str], None] | None = None,
        on_update: Callable[[], None] | None = None,
    ) -> None:
        with self._lock:
            self._shutting_down = False
            if log_fn is not None:
                self._daemon_log_fn = log_fn
            if on_update is not None:
                self._daemon_on_update = on_update
            if (
                self._daemon_thread
                and self._daemon_thread.is_alive()
                and not self._daemon_stop.is_set()
            ):
                return
            if self._daemon_stop.is_set():
                self._daemon_stop = threading.Event()
            stop_ev = self._daemon_stop

            def _loop() -> None:
                while not stop_ev.wait(15.0):
                    with contextlib.suppress(Exception):
                        self.check_due_tasks(
                            pm,
                            bl,
                            log_fn=self._daemon_log_fn,
                            on_update=self._daemon_on_update,
                        )

            self._daemon_thread = threading.Thread(target=_loop, daemon=True)
            self._daemon_thread.start()

    def stop_daemon(self, timeout: float = STOP_TIMEOUT_SECONDS + 4.0) -> None:
        deadline = time.monotonic() + max(0.0, timeout)
        current = _current_thread()
        with self._lock:
            self._shutting_down = True
            self._daemon_stop.set()
            for cancel_ev in list(self._worker_cancel_flags):
                cancel_ev.set()
            daemon = self._daemon_thread
            workers = list(self._worker_threads)
        if daemon is not None and daemon is not current:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                daemon.join(timeout=remaining)
        for worker in workers:
            if worker is current:
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            worker.join(timeout=remaining)
