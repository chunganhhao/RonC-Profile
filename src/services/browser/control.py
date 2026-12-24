"""Remote control of a running profile's pages.

runner.py starts `serve()` next to the browser. It listens on 127.0.0.1 on a
random port, requires a random per-launch token, and announces itself on
stdout as "CONTROL:<port>:<token>" so the launcher can forward API calls.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import hashlib
import inspect
import json
import math
import random
import re
import secrets
import time
from typing import Any
from urllib.parse import unquote, urlparse

from aiohttp import web

try:
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
except ImportError:  # pragma: no cover
    PlaywrightTimeoutError = ()  # type: ignore[assignment]

try:
    from playwright._impl._errors import TargetClosedError as PlaywrightTargetClosedError
except ImportError:  # pragma: no cover
    PlaywrightTargetClosedError = ()  # type: ignore[assignment]

ALLOWED_SCHEMES = ("http", "https", "about")
DEFAULT_CANCEL_GRACE_SECONDS = 1.5
MAX_FULL_PAGE_HEIGHT = 16_384
MAX_TEXT = 40_000
TOKEN_HEADER = "X-Control-Token"
_NON_MUTATING_TIMEOUT_ACTIONS = frozenset({"wait_for", "snapshot", "text", "tabs", "screenshot"})
_TAB_SWITCH_ACTIONS = frozenset({"tab_new", "tab_select", "tab_close"})
_REQUIRE_CURRENT: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_control_require_current", default=False
)
_TARGET_PAGE_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_control_target_page_id", default=None
)
_monotonic = time.monotonic


class ControlError(Exception):
    pass


class PartialActionError(Exception):
    """Raised when a multi-step action fails after an earlier sub-step mutated page state."""


class PreActionTimeoutError(Exception):
    """Raised when waiting for a target locator times out before any page mutation occurs."""


_SCHEME = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):(.*)$", re.S)


def _check_url(url: str) -> str:
    url = url.strip()
    # "%66ile:" or "java%73cript:" would miss _SCHEME and get https:// prepended;
    # decode a percent-encoded scheme and check it like any other.
    colon = url.find(":")
    slash = url.find("/")
    if colon != -1 and "%" in url[:colon] and (slash == -1 or colon < slash):
        decoded_scheme = unquote(url[:colon]).lower()
        if decoded_scheme not in ALLOWED_SCHEMES:
            raise ControlError(f"URL scheme '{decoded_scheme}' is not allowed")

    match = _SCHEME.match(url)
    # "localhost:8080/x" looks like a scheme but is host:port; bare hosts get https.
    if not match or re.match(r"\d+(/|$)", match.group(2)):
        url = "https://" + url
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError as e:  # e.g. an unclosed IPv6 bracket: "[::1"
        raise ControlError(f"Malformed URL: {e}") from e
    scheme = parsed.scheme.lower()
    if scheme in ("http", "https") and not host:
        # Older Python versions parse "https://[]" without raising.
        raise ControlError("Malformed URL: no host")
    if scheme not in ALLOWED_SCHEMES:
        # file:, view-source:, chrome: etc. would let a remote caller read
        # local files or browser internals through the snapshot.
        raise ControlError(f"URL scheme '{scheme}' is not allowed")
    if scheme == "about" and url.lower() != "about:blank":
        # about:config, about:logins etc. expose or change browser internals.
        raise ControlError("Only about:blank is allowed among about: pages")
    return url


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


class PageController:
    """Executes control actions against a Playwright BrowserContext."""

    def __init__(self, context: Any) -> None:
        self._context = context
        self._current: Any = None
        self._page_ids: dict[int, tuple[Any, str]] = {}

    # --- page selection ---------------------------------------------------

    def _open_pages(self) -> list[Any]:
        return [p for p in self._context.pages if not p.is_closed()]

    def _page_id(self, page: Any) -> str:
        existing = self._page_ids.get(id(page))
        if existing is not None and existing[0] is page:
            return existing[1]
        self._page_ids = {
            k: v
            for k, v in self._page_ids.items()
            if not (callable(getattr(v[0], "is_closed", None)) and v[0].is_closed())
        }
        pid = secrets.token_hex(8)
        self._page_ids[id(page)] = (page, pid)
        return pid

    def current_page_id(self) -> str | None:
        if self._current is None or self._current.is_closed():
            return None
        return self._page_id(self._current)

    async def _page(self) -> Any:
        expected_page_id = _TARGET_PAGE_ID.get()
        if expected_page_id is not None:
            if (
                self._current is None
                or self._current.is_closed()
                or self._page_id(self._current) != expected_page_id
            ):
                raise PartialActionError("Active target tab changed or is no longer open")
            return self._current
        if _REQUIRE_CURRENT.get():
            if self._current is None or self._current.is_closed():
                raise PartialActionError("Active target tab is no longer open")
            return self._current
        pages = self._open_pages()
        if self._current is not None and not self._current.is_closed():
            return self._current
        if pages:
            self._current = pages[-1]
            return self._current
        self._current = await self._context.new_page()
        return self._current

    async def _describe(self, page: Any) -> dict[str, Any]:
        return {"url": page.url, "title": await page.title()}

    async def _describe_after_mutation(self, page: Any) -> dict[str, Any]:
        if page.is_closed():
            raise PartialActionError("Target page closed during action")
        try:
            return await self._describe(page)
        except Exception as exc:
            raise PartialActionError(f"{type(exc).__name__}: {exc}") from exc

    async def _tabs_after_mutation(self, expected_current: Any = None) -> dict[str, Any]:
        if expected_current is not None and expected_current.is_closed():
            raise PartialActionError("Target tab closed during action")
        try:
            pages = self._open_pages()
            current = expected_current if expected_current is not None else await self._page()
            tabs = [
                {
                    "index": i,
                    "url": p.url,
                    "title": await p.title(),
                    "active": p is current,
                    "page_id": self._page_id(p),
                }
                for i, p in enumerate(pages)
            ]
        except Exception as exc:
            raise PartialActionError(f"{type(exc).__name__}: {exc}") from exc
        if expected_current is not None and expected_current.is_closed():
            raise PartialActionError("Target tab closed during action")
        return {"tabs": tabs}

    # --- actions ----------------------------------------------------------

    async def navigate(
        self,
        url: str,
        wait_until: str = "load",
        expected_source_url: str | None = None,
    ) -> dict[str, Any]:
        target_url = _check_url(url)
        if expected_source_url is not None and (
            not isinstance(expected_source_url, str) or not expected_source_url.strip()
        ):
            raise ControlError("expected_source_url must be a non-empty string")
        page = await self._page()
        if expected_source_url is not None and page.url != expected_source_url:
            raise RuntimeError("Source page URL changed before navigation")
        await page.goto(target_url, wait_until=wait_until)
        return await self._describe_after_mutation(page)

    async def back(self) -> dict[str, Any]:
        page = await self._page()
        await page.go_back()
        return await self._describe_after_mutation(page)

    async def reload(self) -> dict[str, Any]:
        page = await self._page()
        _check_url(page.url)
        await page.reload()
        return await self._describe_after_mutation(page)

    async def snapshot(self, max_chars: int = MAX_TEXT) -> dict[str, Any]:
        """Accessibility tree of the page: roles, names and text, compact."""
        page = await self._page()
        aria = await page.locator("body").aria_snapshot()
        aria, truncated = _truncate(aria, max_chars)
        return {**await self._describe(page), "snapshot": aria, "truncated": truncated}

    async def text(self, selector: str = "body", max_chars: int = MAX_TEXT) -> dict[str, Any]:
        page = await self._page()
        content = await page.locator(selector).first.inner_text()
        content, truncated = _truncate(content, max_chars)
        return {"text": content, "truncated": truncated}

    async def _wait_locator_visible(self, locator: Any, timeout: int) -> int:
        """Wait for `locator` to become visible before mutating; return remaining ms."""
        wait_fn = getattr(locator, "wait_for", None)
        if not callable(wait_fn):
            return timeout
        t0 = _monotonic()
        try:
            await wait_fn(state="visible", timeout=timeout)
        except TypeError:
            # Minimal test doubles may define wait_for(timeout=...) without `state`.
            return timeout
        except (TimeoutError, PlaywrightTimeoutError) as exc:
            raise PreActionTimeoutError(str(exc)) from exc
        elapsed_ms = int((_monotonic() - t0) * 1000)
        return max(min(100, max(1, timeout)), timeout - elapsed_ms)

    async def click(
        self,
        selector: str,
        timeout: int = 10_000,
        humanize: bool = False,
        random_within: int = 1,
        exclude_indices: list[int] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(humanize, bool):
            raise ControlError("humanize must be a boolean")
        if (
            isinstance(random_within, bool)
            or not isinstance(random_within, int)
            or not 1 <= random_within <= 50
        ):
            raise ControlError("random_within must be an integer between 1 and 50")
        excluded: set[int] = set()
        if exclude_indices is not None:
            if not isinstance(exclude_indices, list) or len(exclude_indices) > 100:
                raise ControlError("exclude_indices must be a list of up to 100 integers")
            for item in exclude_indices:
                if isinstance(item, bool) or not isinstance(item, int) or item < 0:
                    raise ControlError("exclude_indices items must be non-negative integers")
                excluded.add(item)

        page = await self._page()
        all_matches = page.locator(selector)
        target = all_matches.first
        remaining_ms = await self._wait_locator_visible(target, timeout)
        matched_index = 0
        if (
            (random_within > 1 or excluded)
            and callable(getattr(all_matches, "count", None))
            and callable(getattr(all_matches, "nth", None))
        ):
            total = int(await all_matches.count())
            pool = [i for i in range(min(total, random_within)) if i not in excluded]
            if not pool:
                raise PreActionTimeoutError("No remaining unopened matching element")
            matched_index = random.choice(pool)
            target = all_matches.nth(matched_index)
            if matched_index > 0:
                remaining_ms = await self._wait_locator_visible(target, remaining_ms)
        if humanize:
            from chrome_engine.stealth import human_click_locator

            await human_click_locator(page, target, timeout_ms=remaining_ms)
        else:
            await target.click(timeout=remaining_ms)
        res = await self._describe_after_mutation(page)
        if random_within > 1 or exclude_indices is not None:
            res["matched_index"] = matched_index
        return res

    async def type(
        self,
        selector: str,
        text: str,
        submit: bool = False,
        clear: bool = True,
        timeout: int = 10_000,
    ) -> dict[str, Any]:
        page = await self._page()
        field = page.locator(selector).first
        remaining_ms = await self._wait_locator_visible(field, timeout)
        if clear:
            await field.fill(text, timeout=remaining_ms)
        else:
            await field.press_sequentially(text, timeout=remaining_ms)
        if submit:
            try:
                await field.press("Enter")
            except Exception as exc:
                raise PartialActionError(f"{type(exc).__name__}: {exc}") from exc
        return await self._describe_after_mutation(page)

    async def press(self, key: str, selector: str | None = None) -> dict[str, Any]:
        page = await self._page()
        if selector:
            await page.locator(selector).first.press(key)
        else:
            await page.keyboard.press(key)
        return await self._describe_after_mutation(page)

    async def click_at(self, x: float, y: float, humanize: bool = False) -> dict[str, Any]:
        """Click viewport coordinates, as seen on a screenshot of the active tab."""
        page = await self._page()
        if humanize:
            from chrome_engine.stealth import human_click_at

            await human_click_at(page, x, y)
        else:
            await page.mouse.click(x, y)
        return await self._describe_after_mutation(page)

    async def keyboard_type(self, text: str, humanize: bool = False) -> dict[str, Any]:
        """Type into whatever element has focus."""
        page = await self._page()
        if humanize:
            from chrome_engine.stealth import human_type

            await human_type(page, text)
        else:
            await page.keyboard.type(text)
        return await self._describe_after_mutation(page)

    async def scroll(
        self,
        delta_y: float = 380.0,
        delta_x: float = 0.0,
        steps: int = 6,
        humanize: bool = True,
    ) -> dict[str, Any]:
        """Scroll the active page using wheel increments or smooth window.scrollBy."""
        page = await self._page()
        if humanize:
            from chrome_engine.stealth import human_scroll

            await human_scroll(page, delta_y=delta_y, delta_x=delta_x, steps=steps)
        else:
            mouse = getattr(page, "mouse", None)
            wheel_fn = getattr(mouse, "wheel", None) if mouse is not None else None
            if callable(wheel_fn):
                await wheel_fn(float(delta_x), float(delta_y))
            else:
                await page.evaluate(f"window.scrollBy({float(delta_x)}, {float(delta_y)}); true;")
        return await self._describe_after_mutation(page)

    async def wait_for(self, selector: str, timeout: int = 15_000) -> dict[str, Any]:
        page = await self._page()
        await page.locator(selector).first.wait_for(timeout=timeout)
        return await self._describe(page)

    async def screenshot(
        self, full_page: bool = False, include_tabs_revision: bool = False
    ) -> dict[str, Any]:
        page = await self._page()
        if full_page:
            height = await page.evaluate("() => document.documentElement.scrollHeight")
            if height > MAX_FULL_PAGE_HEIGHT:
                raise ControlError(
                    f"Page is {height}px tall; full-page screenshots are limited to "
                    f"{MAX_FULL_PAGE_HEIGHT}px. Scroll and take viewport screenshots instead.",
                )
        shot_kwargs: dict[str, Any] = {"full_page": full_page, "type": "png"}
        try:
            sig = inspect.signature(page.screenshot)
            if "scale" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                shot_kwargs["scale"] = "css"
        except (TypeError, ValueError):
            pass
        png = await page.screenshot(**shot_kwargs)
        result = {**await self._describe(page), "png_base64": base64.b64encode(png).decode()}
        if include_tabs_revision:
            # Inspect other tabs without requesting a title from each renderer on every frame.
            state = [(self._page_id(tab), tab.url) for tab in self._open_pages()]
            state.append((self._page_id(page), result["title"]))
            result["tabs_revision"] = hashlib.blake2s(
                repr(state).encode(), digest_size=8
            ).hexdigest()
            result["page_id"] = self._page_id(page)
        return result

    async def evaluate(self, script: str) -> dict[str, Any]:
        page = await self._page()
        return {"result": await page.evaluate(script)}

    async def tabs(self) -> dict[str, Any]:
        current = await self._page()
        pages = self._open_pages()
        return {
            "tabs": [
                {
                    "index": i,
                    "url": p.url,
                    "title": await p.title(),
                    "active": p is current,
                    "page_id": self._page_id(p),
                }
                for i, p in enumerate(pages)
            ],
        }

    async def tab_new(self, url: str | None = None) -> dict[str, Any]:
        checked = _check_url(url) if url else None
        target = await self._context.new_page()
        self._current = target
        if checked:
            try:
                await target.goto(checked)
            except Exception as exc:
                raise PartialActionError(f"{type(exc).__name__}: {exc}") from exc
        return await self._tabs_after_mutation(expected_current=target)

    async def tab_select(self, index: int, page_id: str | None = None) -> dict[str, Any]:
        pages = self._open_pages()
        if page_id is not None:
            if not isinstance(page_id, str) or not page_id.strip():
                raise ControlError("page_id must be a non-empty string")
            target = next((p for p in pages if self._page_id(p) == page_id), None)
            if target is None:
                raise ControlError(f"Tab '{page_id}' is no longer open")
        else:
            if not 0 <= index < len(pages):
                raise ControlError(f"No tab at index {index}")
            target = pages[index]
        try:
            await target.bring_to_front()
        except Exception as exc:
            if target.is_closed():
                self._current = target
                raise PartialActionError(f"{type(exc).__name__}: {exc}") from exc
            raise
        self._current = target
        return await self._tabs_after_mutation(expected_current=target)

    async def fill_otp(self, code: str, submit: bool = False) -> dict[str, Any]:
        """Locate the active/best 2FA OTP field on the current tab and fill it via real input events."""
        if not isinstance(code, str) or not re.fullmatch(r"\d{4,10}", code):
            raise ControlError("OTP code must be 4-10 digits")
        if not isinstance(submit, bool):
            raise ControlError("submit must be a boolean")

        page = await self._page()
        marker = secrets.token_hex(8)
        detect_script = r"""({ length, marker }) => {
  const ALLOWED_TYPES = new Set(["", "text", "tel", "number", "password"]);
  const OTP_RE = /(?:^|[^a-z])(otp|totp|2fa|mfa|one.?time|passcode|auth.?code|verif(?:y|ication)?.?code|security.?code|confirmation.?code|login.?code|two.?factor|2.?factor|authenticator|m[ãa]\s*(?:xác|otp|2fa))(?=$|[^a-z])/i;
  const NON_OTP_RE = /(?:^|[^a-z])(user.?name|email|e-mail|login|passwd|password|search|query|phone|mobile|address|postal(?:.?code)?|post.?code|zip(?:.?code)?|credit.?card|card.?number|iban|ssn|date.?of.?birth)(?=$|[^a-z])/i;
  const ANCESTOR_ID_NON_OTP_RE = /(?:^|[^a-z])(user.?name|email|e-mail|passwd|password|search|query|phone|mobile|address|postal(?:.?code)?|post.?code|zip(?:.?code)?|credit.?card|card.?number|iban|ssn|date.?of.?birth)(?=$|[^a-z])/i;
  const NON_OTP_AC = new Set([
    "username", "email", "current-password", "new-password", "name",
    "given-name", "family-name", "organization", "street-address", "postal-code", "cc-number", "search"
  ]);
  const isVisible = (el) => {
    if (!el || el.disabled || el.readOnly) return false;
    const t = String(el.getAttribute("type") || "").toLowerCase();
    if (!ALLOWED_TYPES.has(t)) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity || "1") === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 4 && r.height > 4;
  };
  const normText = (s) =>
    String(s || "")
      .replace(/([a-z])([A-Z])/g, "$1 $2")
      .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
      .replace(/\s+/g, " ")
      .trim();
  const readLabelledBy = (el) => {
    const raw = el.getAttribute("aria-labelledby");
    if (!raw) return "";
    return raw.split(/\s+/).filter(Boolean).map((id) => {
      const target = document.getElementById(id);
      return target ? normText(target.textContent) : "";
    }).filter(Boolean).join(" ");
  };
  const ownFieldMeta = (el) =>
    [
      el.name,
      el.id,
      el.getAttribute("placeholder"),
      el.getAttribute("aria-label"),
      el.getAttribute("title"),
      readLabelledBy(el),
      ...Array.from(el.labels || []).map((l) => l.textContent || ""),
    ].map(normText).filter(Boolean).join(" ");
  const isSingleCharBox = (el) => el.maxLength === 1;
  const pushScope = (scopes, text, fromId = false) => {
    const norm = normText(text);
    if (norm) scopes.push({ text: norm, fromId });
  };
  const fieldScopes = (el) => {
    const ownerForm = el.form || null;
    const scopes = [];
    let boundaryUnclear = false;
    pushScope(scopes, ownFieldMeta(el));

    let cur = el.parentElement;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      if (cur.tagName === "FORM") {
        if (cur !== ownerForm) boundaryUnclear = true;
        break;
      }
      if (cur.tagName === "FIELDSET") {
        if ((cur.form || null) !== ownerForm) {
          boundaryUnclear = true;
          break;
        }
        pushScope(scopes, readLabelledBy(cur));
        pushScope(scopes, cur.getAttribute("aria-label"));
        const legend = cur.querySelector(":scope > legend");
        pushScope(scopes, legend ? legend.textContent : "");
        pushScope(scopes, cur.getAttribute("title"));
        pushScope(scopes, cur.getAttribute("name"));
        pushScope(scopes, cur.id, true);
      } else {
        const curFs = cur.closest("fieldset");
        const curForm = cur.closest("form") || null;
        const inForeignFieldset = Boolean(curFs && (curFs.form || null) !== ownerForm);
        if (inForeignFieldset || (!curFs && curForm && curForm !== ownerForm)) {
          boundaryUnclear = true;
          break;
        }
        pushScope(scopes, readLabelledBy(cur));
        pushScope(scopes, cur.getAttribute("aria-label"));
        pushScope(scopes, cur.getAttribute("title"));
        pushScope(scopes, cur.id, true);
      }
      cur = cur.parentElement;
    }
    return { scopes, boundaryUnclear };
  };
  const classifyScopes = (scopes, allowIdOtp = true) => {
    for (const s of scopes) {
      if (OTP_RE.test(s.text) && (allowIdOtp || !s.fromId)) return "otp";
      const nonOtpRe = s.fromId ? ANCESTOR_ID_NON_OTP_RE : NON_OTP_RE;
      if (nonOtpRe.test(s.text)) return "non_otp";
    }
    return "neutral";
  };
  const hasOtpAc = (el) => String(el.getAttribute("autocomplete") || "").toLowerCase().split(/\s+/).includes("one-time-code");
  const classifyField = (el) => {
    if (hasOtpAc(el)) return "otp";
    const t = String(el.getAttribute("type") || "").toLowerCase();
    const acTokens = String(el.getAttribute("autocomplete") || "").toLowerCase().split(/\s+/).filter(Boolean);
    if (acTokens.some((tok) => NON_OTP_AC.has(tok))) return "non_otp";
    const { scopes, boundaryUnclear } = fieldScopes(el);
    const cls = classifyScopes(scopes, t !== "password");
    if (cls === "non_otp") return "non_otp";
    if (cls === "neutral" && boundaryUnclear) return "non_otp";
    if (t === "password" && cls !== "otp") return "non_otp";
    return cls;
  };
  const isNonOtpField = (el) => classifyField(el) === "non_otp";
  const hasOtpHeuristic = (el) => classifyField(el) === "otp";
  const allInputs = Array.from(document.querySelectorAll("input")).filter(isVisible);
  const splitBoxes = (el) => {
    if (!isSingleCharBox(el)) return null;
    const ownerForm = el.form || null;
    let node = el.parentElement;
    for (let depth = 0; depth < 3 && node; depth += 1) {
      const group = Array.from(node.querySelectorAll("input")).filter(
        (i) =>
          isVisible(i) &&
          isSingleCharBox(i) &&
          (i.form || null) === ownerForm
      );
      if (group.length > length) return null;
      if (group.length === length) {
        if (group.some(isNonOtpField)) return null;
        return {
          els: group,
          hasOtp: group.some(hasOtpHeuristic),
        };
      }
      if (ownerForm && node === ownerForm) break;
      node = node.parentElement;
    }
    return null;
  };
  const markSingle = (el, strategy) => {
    el.setAttribute("data-ronc-otp-target", marker);
    el.setAttribute("data-ronc-otp-idx", "0");
    return { mode: "single", strategy };
  };
  const markSplit = (group, strategy) => {
    group.forEach((el, idx) => {
      el.setAttribute("data-ronc-otp-target", marker);
      el.setAttribute("data-ronc-otp-idx", String(idx));
    });
    return { mode: "split", strategy };
  };
  const active = document.activeElement;
  const activeInput = (active && active.tagName === "INPUT" && isVisible(active)) ? active : null;
  const pickUnique = (candidates) => {
    if (candidates.length === 0) return null;
    if (activeInput) {
      const focusedMatch = candidates.find((c) =>
        c.mode === "split" ? c.els.includes(activeInput) : c.el === activeInput
      );
      if (focusedMatch) {
        return focusedMatch.mode === "split"
          ? markSplit(focusedMatch.els, focusedMatch.strategy)
          : markSingle(focusedMatch.el, focusedMatch.strategy);
      }
    }
    if (candidates.length === 1) {
      const only = candidates[0];
      return only.mode === "split"
        ? markSplit(only.els, only.strategy)
        : markSingle(only.el, only.strategy);
    }
    return { ambiguous: true };
  };

  const seenFirst = new Set();
  const splitGroups = [];
  for (const el of allInputs) {
    const group = splitBoxes(el);
    if (group && !seenFirst.has(group.els[0])) {
      seenFirst.add(group.els[0]);
      splitGroups.push(group);
    }
  }
  const isSingleBoxCapable = (i) => !isSingleCharBox(i);
  const splitMembers = new Set(splitGroups.flatMap((g) => g.els));
  const singleInputs = allInputs.filter((i) => !splitMembers.has(i) && isSingleBoxCapable(i));

  // 1. Explicit autocomplete="one-time-code" across both split groups and single inputs.
  const acCandidates = [
    ...splitGroups.filter((g) => g.els.some(hasOtpAc)).map((g) => ({ mode: "split", els: g.els, strategy: "autocomplete_split" })),
    ...singleInputs.filter(hasOtpAc).map((el) => ({ mode: "single", el, strategy: "autocomplete" })),
  ];
  const acMatch = pickUnique(acCandidates);
  if (acMatch) return acMatch;

  // 2. Explicit OTP metadata heuristic across both split groups and single inputs.
  const heuristicCandidates = [
    ...splitGroups.filter((g) => g.hasOtp).map((g) => ({ mode: "split", els: g.els, strategy: "split_group_heuristic" })),
    ...singleInputs.filter(hasOtpHeuristic).map((el) => ({ mode: "single", el, strategy: "heuristic" })),
  ];
  const heuristicMatch = pickUnique(heuristicCandidates);
  if (heuristicMatch) return heuristicMatch;

  // 3. Focused plausible target only when no explicit OTP field exists.
  if (activeInput) {
    const activeGroup = splitGroups.find((g) => g.els.includes(activeInput));
    if (activeGroup) return markSplit(activeGroup.els, "focused_split");
    if (!isNonOtpField(activeInput) && isSingleBoxCapable(activeInput)) {
      const t = String(activeInput.getAttribute("type") || "").toLowerCase();
      if (t !== "password") return markSingle(activeInput, "focused");
    }
  }

  // 4. Unified unlabeled fallback across split groups and numeric OTP-length single inputs.
  const numericInputs = singleInputs.filter((i) => {
    if (isNonOtpField(i)) return false;
    const im = String(i.getAttribute("inputmode") || "").toLowerCase();
    const ml = parseInt(i.getAttribute("maxlength") || "0", 10);
    return im === "numeric" && (!ml || (ml >= 4 && ml <= 12));
  });
  const fallbackCandidates = [
    ...splitGroups.map((g) => ({ mode: "split", els: g.els, strategy: "split_group" })),
    ...numericInputs.map((el) => ({ mode: "single", el, strategy: "numeric" })),
  ];
  const fallbackMatch = pickUnique(fallbackCandidates);
  if (fallbackMatch) return fallbackMatch;

  // 5. Sole visible input on the page (non-password, non-credential).
  if (allInputs.length === 1 && !isNonOtpField(allInputs[0]) && isSingleBoxCapable(allInputs[0])) {
    const t = String(allInputs[0].getAttribute("type") || "").toLowerCase();
    if (t === "" || t === "text" || t === "tel" || t === "number") {
      return markSingle(allInputs[0], "sole_input");
    }
  }
  return null;
}"""
        target = await page.evaluate(detect_script, {"length": len(code), "marker": marker})
        if not isinstance(target, dict) or target.get("ambiguous"):
            raise ControlError(
                "Could not uniquely identify a 2FA/OTP input field on the active tab; "
                "click inside the code box first and retry"
            )
        if target.get("mode") not in ("single", "split"):
            raise ControlError(
                "No 2FA/OTP input field found on the active tab; click inside the code box first and retry"
            )
        mode = str(target["mode"])
        strategy = str(target.get("strategy") or "unknown")
        read_values_script = """({ marker, count }) => {
  const vals = [];
  for (let i = 0; i < count; i += 1) {
    const el = document.querySelector(`[data-ronc-otp-target="${marker}"][data-ronc-otp-idx="${i}"]`);
    vals.push(el ? String(el.value || "") : "");
  }
  return vals;
}"""
        try:
            if mode == "single":
                field = page.locator(
                    f'[data-ronc-otp-target="{marker}"][data-ronc-otp-idx="0"]'
                ).first
                await field.click(timeout=5_000)
                await field.fill(code, timeout=5_000)
                actual_vals = await page.evaluate(
                    read_values_script, {"marker": marker, "count": 1}
                )
                actual = re.sub(r"[\s\-]+", "", "".join(actual_vals or []))
                if actual != code:
                    raise ControlError("OTP field did not accept the full code")
            else:
                first_box = page.locator(
                    f'[data-ronc-otp-target="{marker}"][data-ronc-otp-idx="0"]'
                ).first
                await first_box.click(timeout=5_000)
                await page.keyboard.type(code, delay=20)
                actual_vals = await page.evaluate(
                    read_values_script, {"marker": marker, "count": len(code)}
                )
                if "".join(actual_vals or []) != code:
                    for idx, ch in enumerate(code):
                        box = page.locator(
                            f'[data-ronc-otp-target="{marker}"][data-ronc-otp-idx="{idx}"]'
                        ).first
                        await box.click(timeout=5_000)
                        await box.fill(ch, timeout=5_000)
                    actual_vals = await page.evaluate(
                        read_values_script, {"marker": marker, "count": len(code)}
                    )
                    if "".join(actual_vals or []) != code:
                        raise ControlError("Split OTP inputs did not accept all digits")
            if submit:
                await page.keyboard.press("Enter")
            return {
                "filled": True,
                "mode": mode,
                "strategy": strategy,
                **await self._describe_after_mutation(page),
            }
        finally:
            with contextlib.suppress(Exception):
                await page.evaluate(
                    "(m) => document.querySelectorAll(`[data-ronc-otp-target=\"${m}\"]`).forEach((el) => { el.removeAttribute('data-ronc-otp-target'); el.removeAttribute('data-ronc-otp-idx'); })",
                    marker,
                )

    async def tab_close(self, index: int) -> dict[str, Any]:
        pages = self._open_pages()
        if not 0 <= index < len(pages):
            raise ControlError(f"No tab at index {index}")
        if len(pages) == 1:
            # Closing the last tab closes the profile's browser.
            raise ControlError("Cannot close the last tab; stop the profile instead")
        await pages[index].close()
        self._current = None
        return await self._tabs_after_mutation()

    ACTIONS = (
        "navigate",
        "back",
        "reload",
        "snapshot",
        "text",
        "click",
        "type",
        "press",
        "click_at",
        "keyboard_type",
        "scroll",
        "wait_for",
        "screenshot",
        "evaluate",
        "tabs",
        "tab_new",
        "tab_select",
        "tab_close",
        "fill_otp",
    )

    async def dispatch(
        self,
        action: str,
        params: dict[str, Any],
        *,
        require_current: bool = False,
        target_page_id: str | None = None,
    ) -> Any:
        if action not in self.ACTIONS:
            raise ControlError(f"Unknown action '{action}'")
        strict = require_current and action not in _TAB_SWITCH_ACTIONS
        pinned = (
            target_page_id
            if (target_page_id is not None and action not in _TAB_SWITCH_ACTIONS)
            else None
        )
        token = _REQUIRE_CURRENT.set(strict)
        pid_token = _TARGET_PAGE_ID.set(pinned)
        try:
            return await getattr(self, action)(**params)
        except TypeError as e:
            raise ControlError(f"Invalid parameters for '{action}': {e}") from e
        finally:
            _TARGET_PAGE_ID.reset(pid_token)
            _REQUIRE_CURRENT.reset(token)


def build_app(controller: PageController, token: str) -> web.Application:
    action_lock = asyncio.Lock()

    def _release_on_done(done_task: asyncio.Task[Any]) -> None:
        if not done_task.cancelled():
            with contextlib.suppress(BaseException):
                done_task.exception()
        if action_lock.locked():
            action_lock.release()

    async def handle(request: web.Request) -> web.Response:
        # compare_digest raises TypeError on non-ASCII str, so compare the raw bytes.
        presented = request.headers.get(TOKEN_HEADER, "").encode("utf-8", "surrogateescape")
        if not secrets.compare_digest(presented, token.encode("utf-8")):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        try:
            body = await request.json()
        except Exception as e:
            return web.json_response({"ok": False, "error": f"Invalid JSON: {e}"}, status=400)
        if not isinstance(body, dict):
            return web.json_response(
                {"ok": False, "error": "Request body must be a JSON object"}, status=400
            )
        raw_require_current = body.get("require_current", False)
        if not isinstance(raw_require_current, bool):
            return web.json_response(
                {"ok": False, "error": "require_current must be a boolean"}, status=400
            )
        raw_target_page_id = body.get("target_page_id")
        if raw_target_page_id is not None and (
            not isinstance(raw_target_page_id, str) or not raw_target_page_id.strip()
        ):
            return web.json_response(
                {"ok": False, "error": "target_page_id must be a non-empty string"}, status=400
            )

        raw_timeout_ms = body.get("timeout_ms")
        timeout_s: float | None = None
        if raw_timeout_ms is not None:
            if isinstance(raw_timeout_ms, bool) or not isinstance(raw_timeout_ms, (int, float)):
                return web.json_response(
                    {"ok": False, "error": "timeout_ms must be a positive number"}, status=400
                )
            try:
                timeout_val = float(raw_timeout_ms)
            except OverflowError:
                return web.json_response(
                    {"ok": False, "error": "timeout_ms is out of range"}, status=400
                )
            if not math.isfinite(timeout_val) or timeout_val <= 0:
                return web.json_response(
                    {"ok": False, "error": "timeout_ms must be a positive number"}, status=400
                )
            timeout_s = timeout_val / 1000.0
        deadline = _monotonic() + timeout_s if timeout_s is not None else None

        if timeout_s is not None:
            try:
                await asyncio.wait_for(action_lock.acquire(), timeout=timeout_s)
            except asyncio.TimeoutError:
                return web.json_response(
                    {
                        "ok": False,
                        "error": "TimeoutError: Previous browser action is still running",
                        "error_code": "action_busy",
                        "unknown_state": False,
                        "settled": False,
                    },
                    status=504,
                )
        else:
            await action_lock.acquire()

        lock_handed_off = False
        task: asyncio.Task[Any] | None = None
        try:
            action = body.get("action", "")
            params = body.get("params") or {}
            remaining: float | None = None
            if deadline is not None:
                remaining = deadline - _monotonic()
                if remaining <= 0:
                    return web.json_response(
                        {
                            "ok": False,
                            "error": f"TimeoutError: Deadline expired before '{action}' started",
                            "error_code": "deadline_expired",
                            "unknown_state": False,
                            "settled": True,
                        },
                        status=504,
                    )
            coro = (
                controller.dispatch(
                    action,
                    params,
                    require_current=raw_require_current,
                    target_page_id=raw_target_page_id,
                )
                if (raw_require_current or raw_target_page_id is not None)
                else controller.dispatch(action, params)
            )
            task = asyncio.create_task(coro)
            if remaining is not None:
                done, _ = await asyncio.wait({task}, timeout=remaining)
                if not done:
                    task.cancel()
                    grace = min(DEFAULT_CANCEL_GRACE_SECONDS, max(0.15, (timeout_s or 1.0) * 0.25))
                    done_after, _ = await asyncio.wait({task}, timeout=grace)
                    settled = bool(done_after)
                    if settled:
                        if not task.cancelled():
                            with contextlib.suppress(BaseException):
                                task.exception()
                    else:
                        # Keep action_lock held until the uninterruptible action finishes
                        # so subsequent commands cannot interleave with its late side effects.
                        lock_handed_off = True
                        task.add_done_callback(_release_on_done)
                    return web.json_response(
                        {
                            "ok": False,
                            "error": f"TimeoutError: Action '{action}' timed out",
                            "error_code": "state_uncertain",
                            "unknown_state": True,
                            "settled": settled,
                        },
                        status=504,
                    )
            result = await task
        except ControlError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        except Exception as e:  # Playwright timeouts, navigation errors, JS errors
            message = " ".join(str(e).split())
            if "Call log:" in message:
                message = message.split("Call log:", 1)[0].strip()
            current = getattr(controller, "_current", None)
            page_closed = bool(
                current is not None
                and callable(getattr(current, "is_closed", None))
                and current.is_closed()
            )
            is_partial = isinstance(e, PartialActionError)
            is_pre_timeout = isinstance(e, PreActionTimeoutError)
            is_timeout = is_pre_timeout or isinstance(e, (TimeoutError, PlaywrightTimeoutError))
            is_target_closed = isinstance(e, PlaywrightTargetClosedError) or page_closed
            unknown_state = (
                is_partial
                or is_target_closed
                or (
                    is_timeout
                    and not is_pre_timeout
                    and action not in _NON_MUTATING_TIMEOUT_ACTIONS
                )
            )
            error_code = (
                "state_uncertain"
                if unknown_state
                else ("action_timeout" if is_timeout else "action_error")
            )
            err_body: dict[str, Any] = {
                "ok": False,
                "error": f"{type(e).__name__}: {message[:500]}",
                "error_code": error_code,
                "unknown_state": unknown_state,
            }
            err_page_id = controller.current_page_id() if not unknown_state else None
            if err_page_id is not None:
                err_body["page_id"] = err_page_id
            return web.json_response(err_body, status=422)
        finally:
            if not lock_handed_off:
                if task is not None and not task.done():
                    task.cancel()
                    task.add_done_callback(_release_on_done)
                elif action_lock.locked():
                    action_lock.release()
        return web.json_response(
            {"ok": True, "result": result, "page_id": controller.current_page_id()}
        )

    async def handle_screencast(request: web.Request) -> web.StreamResponse:
        presented = request.headers.get(TOKEN_HEADER, "").encode("utf-8", "surrogateescape")
        if not secrets.compare_digest(presented, token.encode("utf-8")):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        ctx = getattr(controller, "_context", None)
        new_cdp = getattr(ctx, "new_cdp_session", None)
        if not callable(new_cdp):
            return web.json_response(
                {"ok": False, "error_code": "screencast_unsupported"}, status=501
            )

        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=2)
        bg_tasks: set[asyncio.Task[Any]] = set()
        cdp: Any = None
        attached_page: Any = None
        attached_page_id: str | None = None
        attach_gen = 0

        def _spawn_ack(session_obj: Any, session_id: Any) -> None:
            async def _ack() -> None:
                with contextlib.suppress(Exception):
                    await session_obj.send("Page.screencastFrameAck", {"sessionId": session_id})

            t = asyncio.create_task(_ack())
            bg_tasks.add(t)
            t.add_done_callback(bg_tasks.discard)

        def _drain_queue() -> None:
            while True:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

        def _tabs_rev() -> str:
            pages = controller._open_pages()
            state: list[tuple[str, Any]] = [
                (controller._page_id(tab), getattr(tab, "url", "")) for tab in pages
            ]
            # Include active tab so SSE revisions change even when tab IDs and URLs are unchanged.
            state.append(("active", controller.current_page_id()))
            return hashlib.blake2s(repr(state).encode(), digest_size=8).hexdigest()

        async def _detach() -> None:
            nonlocal cdp, attached_page, attached_page_id, attach_gen
            attach_gen += 1
            session_obj = cdp
            cdp = None
            attached_page = None
            attached_page_id = None
            _drain_queue()
            if session_obj is None:
                return
            with contextlib.suppress(Exception):
                await session_obj.send("Page.stopScreencast")
            with contextlib.suppress(Exception):
                await session_obj.detach()

        async def _attach(target_page: Any) -> None:
            nonlocal cdp, attached_page, attached_page_id, attach_gen
            await _detach()
            gen = attach_gen
            pid = controller._page_id(target_page)
            session_obj = await new_cdp(target_page)
            cdp = session_obj
            attached_page = target_page
            attached_page_id = pid
            try:

                def _on_frame(event: dict[str, Any]) -> None:
                    # Reject stale callbacks before spawning ACK tasks so detached sessions cannot leak work.
                    if gen != attach_gen or cdp is not session_obj:
                        return
                    session_id = event.get("sessionId")
                    if session_id is not None:
                        _spawn_ack(session_obj, session_id)
                    cur_page = getattr(controller, "_current", None)
                    if cur_page is not None and cur_page is not target_page:
                        return
                    data = event.get("data")
                    if not data:
                        return
                    meta = event.get("metadata") or {}
                    payload = {
                        "data": data,
                        "width": meta.get("deviceWidth"),
                        "height": meta.get("deviceHeight"),
                        "tabs_revision": _tabs_rev(),
                        "page_id": pid,
                    }
                    if queue.full():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            queue.get_nowait()
                    with contextlib.suppress(asyncio.QueueFull):
                        queue.put_nowait(payload)

                session_obj.on("Page.screencastFrame", _on_frame)
                await session_obj.send(
                    "Page.startScreencast",
                    {"format": "jpeg", "quality": 80, "everyNthFrame": 1},
                )
            except BaseException:
                attach_gen += 1
                if cdp is session_obj:
                    cdp = None
                    attached_page = None
                    attached_page_id = None
                    _drain_queue()
                with contextlib.suppress(Exception):
                    await session_obj.detach()
                raise

        # Verify active page and CDP screencast support BEFORE committing HTTP 200.
        open_pages = controller._open_pages()
        if not open_pages:
            return web.json_response(
                {"ok": False, "error_code": "screencast_unsupported"}, status=501
            )
        cur = getattr(controller, "_current", None)
        initial_page = cur if (cur is not None and cur in open_pages) else open_pages[0]
        prepared = False
        try:
            try:
                await _attach(initial_page)
            except Exception:
                return web.json_response(
                    {"ok": False, "error_code": "screencast_unsupported"}, status=501
                )
            await resp.prepare(request)
            prepared = True
            while True:
                # Follow active tab switches without blocking action_lock.
                current = getattr(controller, "_current", None)
                if (
                    current is not None
                    and current is not attached_page
                    and current in controller._open_pages()
                ):
                    try:
                        await _attach(current)
                    except Exception:
                        with contextlib.suppress(Exception):
                            await resp.write(
                                b'event: error\ndata: {"reason":"reattach_failed"}\n\n'
                            )
                        break
                try:
                    frame = await asyncio.wait_for(queue.get(), timeout=1.0)
                    active_now = getattr(controller, "_current", None)
                    if frame.get("page_id") != attached_page_id or (
                        active_now is not None and active_now is not attached_page
                    ):
                        continue
                    chunk = f"event: frame\ndata: {json.dumps(frame)}\n\n".encode()
                except asyncio.TimeoutError:
                    chunk = b": ping\n\n"
                await resp.write(chunk)
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError, RuntimeError):
            if not prepared:
                raise
        except Exception:
            if not prepared:
                raise
            with contextlib.suppress(Exception):
                await resp.write(b"event: error\ndata: {}\n\n")
        finally:
            await _detach()
            while bg_tasks:
                pending = list(bg_tasks)
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            if prepared:
                with contextlib.suppress(Exception):
                    await resp.write_eof()
        return resp

    app = web.Application(client_max_size=4 * 1024 * 1024)
    app.router.add_post("/action", handle)
    app.router.add_get("/screencast", handle_screencast)
    return app


async def serve(context: Any) -> tuple[web.AppRunner, int, str]:
    """Start the control server for a context. Returns (runner, port, token)."""
    token = secrets.token_urlsafe(24)
    runner = web.AppRunner(build_app(PageController(context), token), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, port, token
