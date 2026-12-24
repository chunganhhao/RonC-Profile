"""Where do GeoIP databases place a profile's exit IP, and does the browser agree?

Camoufox looks up the exit IP through the proxy on every launch and derives the
timezone and locale from its own GeoIP database. Sites use other databases, so
this check asks Cloudflare, ipinfo and ip-api about the same exit and reports
where they disagree with the timezone / locale the profile will present.
"""

from __future__ import annotations

import ipaddress
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any

from ...core.strings import get_string
from ...utils.proxy_parser import require_proxy

# (connect, read) per request, and the overall budget for one check: the exit
# IP lookup walks up to six services and must not hold a UI or API call for a minute.
_TIMEOUT = (5, 8)
_DEADLINE = 20
_CREDENTIALS = re.compile(r"//[^/@\s]+@")
_IP_AFTER_LABEL = re.compile(r"\bIP\s*:\s*(.+)$", re.IGNORECASE)
_ROOT_CAUSE = re.compile(
    r"(\[Errno -?\d+\][^'\")]*|Tunnel connection failed: [^'\")]*|(?:Read|Connect) timed out|Name or service not known|nodename nor servname provided)"
)


@dataclass
class SourceResult:
    source: str
    ip: str | None = None
    country: str | None = None
    city: str | None = None
    timezone: str | None = None
    hosting: bool | None = None
    error: str | None = None


@dataclass
class GeoWarning:
    code: str
    params: dict[str, Any] = field(default_factory=dict)

    @property
    def message(self) -> str:
        return get_string(f"geo_warn_{self.code}", **self.params)


@dataclass
class GeoCheckResult:
    exit_ip: str | None
    # What Camoufox derives from the exit IP (its own GeoIP database).
    country: str | None
    auto_timezone: str | None
    suggested_locale: str | None
    # What the browser will actually present: the pinned value, else the automatic one.
    timezone: str | None
    timezone_pinned: bool
    locale: str | None
    locale_pinned: bool
    sources: list[SourceResult]
    warnings: list[GeoWarning]
    error: str | None = None


# requests resolves hostnames locally for socks5:// and socks4://, so every
# lookup would reach the machine's own DNS resolver (its ISP) outside the proxy.
# The h/a variants make the proxy resolve them, as the browser itself does.
_REMOTE_DNS_SCHEMES = {"socks5": "socks5h", "socks4": "socks4a"}


def requests_proxy_url(proxy: str | None) -> str | None:
    """The profile's proxy as a requests URL whose DNS lookups go through the proxy."""
    cfg = require_proxy(proxy)
    if not cfg:
        return None
    from camoucore.ip import Proxy

    url = Proxy(**cfg).as_string()
    scheme, sep, rest = url.partition("://")
    return f"{_REMOTE_DNS_SCHEMES.get(scheme.lower(), scheme)}{sep}{rest}"


def _requests_proxies(proxy: str | None) -> dict[str, str] | None:
    url = requests_proxy_url(proxy)
    return {"http": url, "https": url} if url else None


def _get(url: str, proxies: dict[str, str] | None) -> Any:
    import requests

    resp = requests.get(url, proxies=proxies, timeout=_TIMEOUT)
    resp.raise_for_status()
    return resp


def _exit_ip(proxy: str | None) -> str:
    """The exit IP exactly as the runner resolves it at launch (IPv4 preferred)."""
    from camoucore.ip import public_ip

    # public_ip is lru_cached for the whole process; a check must be fresh.
    lookup = getattr(public_ip, "__wrapped__", public_ip)
    return lookup(requests_proxy_url(proxy))


def _locale_for_country(country: str, fallback: str = "") -> str:
    from camoucore.locales import SELECTOR, normalize_locale

    if not country:
        return fallback
    try:
        # Private API: the language shares Camoufox draws the automatic locale from.
        languages, probabilities = SELECTOR._load_territory_data(country)
        language = str(languages[int(probabilities.argmax())]).replace("_", "-")
        return normalize_locale(f"{language}-{country}").as_string
    except Exception:
        return fallback or SELECTOR.from_region(country).as_string


def _camoufox_geo(ip: str) -> tuple[str, str, str]:
    """(country, timezone, most likely locale) from Camoufox's database."""
    from camoucore.geolocation import get_geolocation

    geo = get_geolocation(ip)
    country = geo.locale.region or ""
    return country, geo.timezone, _locale_for_country(country, geo.locale.as_string)


def _extract_city(resp: dict[str, Any], paths: dict[str, Any]) -> str:
    from camoucore.geolocation import _find_in

    city_path = paths.get("city")
    raw = _find_in(resp, city_path) if isinstance(city_path, str) and city_path else None
    if not isinstance(raw, str) or not raw.strip():
        city_block = resp.get("city")
        if isinstance(city_block, dict):
            names = city_block.get("names")
            if isinstance(names, dict):
                raw = names.get("en") or next(
                    (v for v in names.values() if isinstance(v, str) and v.strip()), None
                )
        elif isinstance(city_block, str):
            raw = city_block
    return raw.strip() if isinstance(raw, str) and raw.strip() else ""


def _camoufox_geo_cached(ip: str) -> tuple[str, str, str, str] | None:
    """Read (country, timezone, locale, city) from local MMDB only; never downloads."""
    import maxminddb
    from camoucore.geolocation import _find_in, get_mmdb_path, load_geoip_config

    config = load_geoip_config()
    ip_version = "ipv6" if ":" in ip else "ipv4"
    mmdb_path = get_mmdb_path(ip_version, config)
    if not mmdb_path.is_file():
        return None
    paths = config.get("paths") or {}
    with maxminddb.open_database(str(mmdb_path)) as reader:
        resp = reader.get(ip)
    if not isinstance(resp, dict):
        return None
    raw_country = _find_in(resp, paths["iso_code"]) if "iso_code" in paths else None
    country = str(raw_country).upper() if raw_country else ""
    raw_tz = _find_in(resp, paths["timezone"]) if "timezone" in paths else None
    timezone = str(raw_tz) if raw_tz else ""
    locale = _locale_for_country(country) if country else ""
    city = _extract_city(resp, paths)
    if not country and not locale:
        return None
    return country, timezone, locale, city


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _cloudflare(proxies: dict[str, str] | None) -> SourceResult:
    text = _get("https://www.cloudflare.com/cdn-cgi/trace", proxies).text
    data = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    return SourceResult("cloudflare", ip=data.get("ip"), country=data.get("loc"))


def _ipinfo(proxies: dict[str, str] | None) -> SourceResult:
    data = _get("https://ipinfo.io/json", proxies).json()
    if not isinstance(data, dict):
        return SourceResult("ipinfo", error="unexpected response")
    return SourceResult(
        "ipinfo",
        ip=_opt_str(data.get("ip")),
        country=_opt_str(data.get("country")),
        city=_opt_str(data.get("city")),
        timezone=_opt_str(data.get("timezone")),
    )


def _ipapi(proxies: dict[str, str] | None) -> SourceResult:
    # The free ip-api endpoint is HTTP only.
    fields = "status,message,query,countryCode,city,timezone,hosting"
    data = _get(f"http://ip-api.com/json?fields={fields}", proxies).json()
    if not isinstance(data, dict):
        return SourceResult("ip-api", error="unexpected response")
    if data.get("status") != "success":
        return SourceResult("ip-api", error=str(data.get("message") or data))
    return SourceResult(
        "ip-api",
        ip=_opt_str(data.get("query")),
        country=_opt_str(data.get("countryCode")),
        city=_opt_str(data.get("city")),
        timezone=_opt_str(data.get("timezone")),
        hosting=bool(data.get("hosting")),
    )


_SOURCES = {"cloudflare": _cloudflare, "ipinfo": _ipinfo, "ip-api": _ipapi}


def _short_error(exc: BaseException) -> str:
    """The innermost cause (refused, timed out, 407...), without proxy credentials."""
    while True:
        inner = exc.__cause__ or exc.__context__
        reason = getattr(exc.args[0], "reason", None) if exc.args else None
        if isinstance(reason, BaseException):
            inner = inner or reason
        if inner is None or inner is exc:
            break
        exc = inner
    text = " ".join(f"{type(exc).__name__}: {exc}".split()) if str(exc) else type(exc).__name__
    # requests flattens the cause into a long message; keep only the useful tail.
    found = _ROOT_CAUSE.findall(text)
    if found:
        text = f"{type(exc).__name__}: {found[-1].strip()}"
    text = _CREDENTIALS.sub("//***@", text)
    return text if len(text) <= 200 else text[:200] + "..."


def _query_source(name: str, proxies: dict[str, str] | None) -> SourceResult:
    try:
        return _SOURCES[name](proxies)
    except Exception as e:
        return SourceResult(name, error=_short_error(e))


def _is_v6(ip: str) -> bool:
    return ":" in ip


def compare(
    exit_ip: str | None,
    country: str | None,
    timezone: str | None,
    locale: str | None,
    locale_pinned: bool,
    sources: list[SourceResult],
) -> list[GeoWarning]:
    """Everything a site could see that does not line up with the profile."""
    warnings: list[GeoWarning] = []
    for s in sources:
        if s.error:
            continue
        # Cloudflare reports XX (unknown) and T1 (Tor) instead of a country.
        if country and s.country and s.country.upper() not in (country, "XX", "T1"):
            warnings.append(
                GeoWarning(
                    "country_mismatch", {"source": s.source, "got": s.country, "expected": country}
                )
            )
        if timezone and s.timezone and s.timezone != timezone:
            warnings.append(
                GeoWarning(
                    "timezone_mismatch",
                    {"source": s.source, "got": s.timezone, "expected": timezone},
                )
            )
        if s.hosting:
            warnings.append(GeoWarning("hosting", {"source": s.source}))
        # Dual-stack proxy: Camoufox derives the timezone and WebRTC address from
        # the IPv4 exit, but the browser reaches sites over IPv6 (or vice versa).
        if s.source == "cloudflare" and exit_ip and s.ip and _is_v6(s.ip) != _is_v6(exit_ip):
            warnings.append(GeoWarning("ip_differs", {"exit_ip": exit_ip, "seen_ip": s.ip}))
    region = (locale or "").rsplit("-", 1)[-1]
    # Numeric regions such as es-419 (Latin America) span several countries.
    if locale_pinned and country and region and not region.isdigit() and region != country:
        warnings.append(GeoWarning("locale_country", {"locale": locale, "country": country}))
    return warnings


def check_geo(
    proxy: str | None,
    timezone: str | None = None,
    locale: str | None = None,
    profile_dir: str | None = None,
) -> GeoCheckResult:
    """Look up the exit IP through `proxy` and compare GeoIP sources (blocking, <= ~20s).

    With `profile_dir`, an automatic locale is the one that profile keeps for the
    exit IP's country, when it has launched there before.
    """
    proxies = _requests_proxies(proxy)
    pool = ThreadPoolExecutor(max_workers=len(_SOURCES) + 1)
    deadline = time.monotonic() + _DEADLINE

    def remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    try:
        exit_future = pool.submit(_exit_ip, proxy)
        source_futures = {name: pool.submit(_query_source, name, proxies) for name in _SOURCES}
        sources = []
        for name, future in source_futures.items():
            try:
                sources.append(future.result(timeout=remaining()))
            except FutureTimeout:
                sources.append(SourceResult(name, error="timed out"))
        try:
            exit_ip: str | None = exit_future.result(timeout=remaining())
            error = None
        except FutureTimeout:
            exit_ip, error = None, f"no answer within {_DEADLINE}s"
        except Exception as e:
            exit_ip, error = None, _short_error(e)
    finally:
        # Do not wait for a lookup stuck on a dead proxy; it ends on its own timeout.
        pool.shutdown(wait=False, cancel_futures=True)

    country = auto_timezone = suggested_locale = None
    if exit_ip:
        try:
            country, auto_timezone, suggested_locale = _camoufox_geo(exit_ip)
        except Exception as e:
            error = _short_error(e)

    effective_tz = timezone or auto_timezone
    warnings = compare(exit_ip, country, effective_tz, locale, bool(locale), sources)
    if not locale and profile_dir:
        from chrome_engine.geo import kept_locale

        kept = kept_locale(profile_dir, country)
    else:
        kept = None
    return GeoCheckResult(
        exit_ip=exit_ip,
        country=country,
        auto_timezone=auto_timezone,
        suggested_locale=suggested_locale,
        timezone=effective_tz,
        timezone_pinned=bool(timezone),
        locale=locale or kept,
        locale_pinned=bool(locale),
        sources=sources,
        warnings=warnings,
        error=error,
    )


def _valid_ip(token: str) -> str | None:
    cleaned = token.strip().strip("[](),;.")
    if not cleaned:
        return None
    try:
        return str(ipaddress.ip_address(cleaned))
    except ValueError:
        return None


def extract_ip_from_proxy_message(message: str | None) -> str | None:
    """Extract the exit IP from a proxy-check message (supports single IP or XFF list)."""
    if not isinstance(message, str) or not message.strip():
        return None
    match = _IP_AFTER_LABEL.search(message)
    if match:
        tail = match.group(1)
        for part in tail.replace(",", " ").split():
            ip = _valid_ip(part)
            if ip is not None:
                return ip
    for token in message.replace(",", " ").split():
        ip = _valid_ip(token)
        if ip is not None:
            return ip
    return None


_REMOTE_GEO_CACHE: dict[str, tuple[str, str, str, str]] = {}
_REMOTE_GEO_LOCK = threading.Lock()
_REMOTE_GEO_CACHE_MAX = 512


def _remote_geo_lookup_cached(ip: str) -> tuple[str, str, str, str] | None:
    """Fast direct GeoIP fallback for an already-known exit IP when local MMDB is absent.

    Caches only successful lookups so transient timeouts or rate-limits do not stick as None.
    """
    with _REMOTE_GEO_LOCK:
        hit = _REMOTE_GEO_CACHE.get(ip)
    if hit is not None:
        return hit

    import requests

    def _finish(country: str, tz: str, city: str) -> tuple[str, str, str, str] | None:
        c = country.strip().upper()
        t = tz.strip()
        ci = city.strip()
        loc = _locale_for_country(c) if c else ""
        return (c, t, loc, ci) if (c or loc) else None

    found: tuple[str, str, str, str] | None = None
    try:
        resp = requests.get(
            f"http://ip-api.com/json/{ip}?fields=status,countryCode,city,timezone",
            timeout=(1.5, 2.5),
        )
        if resp.ok:
            data = resp.json()
            if isinstance(data, dict) and data.get("status") == "success":
                found = _finish(
                    str(data.get("countryCode") or ""),
                    str(data.get("timezone") or ""),
                    str(data.get("city") or ""),
                )
    except Exception:
        pass
    if found is None:
        try:
            resp = requests.get(f"https://ipinfo.io/{ip}/json", timeout=(1.5, 2.5))
            if resp.ok:
                data = resp.json()
                if isinstance(data, dict):
                    found = _finish(
                        str(data.get("country") or ""),
                        str(data.get("timezone") or ""),
                        str(data.get("city") or ""),
                    )
        except Exception:
            pass
    if found is not None:
        with _REMOTE_GEO_LOCK:
            if len(_REMOTE_GEO_CACHE) >= _REMOTE_GEO_CACHE_MAX:
                _REMOTE_GEO_CACHE.clear()
            _REMOTE_GEO_CACHE[ip] = found
    return found


def lookup_proxy_geo_hint(
    message_or_ip: str | None, *, allow_remote: bool = False
) -> tuple[str, str, str, str, str] | None:
    """Resolve (exit_ip, country, timezone, locale, city) from local MMDB (and optional remote)."""
    ip = extract_ip_from_proxy_message(message_or_ip)
    if ip is None or not ipaddress.ip_address(ip).is_global:
        return None
    cached: tuple[str, str, str, str] | None = None
    try:
        cached = _camoufox_geo_cached(ip)
    except Exception:
        cached = None
    if cached is None and allow_remote:
        try:
            cached = _remote_geo_lookup_cached(ip)
        except Exception:
            cached = None
    if cached is None:
        return None
    country, timezone, locale, city = cached
    return ip, country, timezone, locale, city


def format_proxy_geo_hint(
    ip: str, country: str, timezone: str, locale: str, city: str = ""
) -> tuple[str, str]:
    """Return compact (label, localized_tooltip) for the row Proxy cell."""
    city_clean = city.strip()
    if country and city_clean and city_clean.casefold() != country.casefold():
        location = f"{country} · {city_clean}"
    else:
        location = country or city_clean
    label = f"{location} · {locale}" if location and locale else (location or locale)
    tooltip = get_string(
        "proxy_geo_tooltip",
        ip=ip,
        location=location or country or "—",
        tz=timezone or "—",
        locale=locale or "—",
    )
    return label, tooltip
