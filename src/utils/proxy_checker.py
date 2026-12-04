import asyncio
from urllib.parse import quote

try:
    import aiohttp

    AIOHTTP_AVAILABLE = True
except ImportError:
    AIOHTTP_AVAILABLE = False

from ..core.strings import get_string
from .proxy_parser import parse_proxy

_CHECK_URL = "https://httpbin.org/ip"
_REMOTE_DNS_SCHEMES = {"socks5": "socks5h", "socks4": "socks4a"}


def _check_socks_proxy_sync(proxy_config: dict, timeout: int, url: str) -> tuple[bool, str]:
    endpoint = proxy_config["server"]
    scheme, rest = endpoint.split("://", 1)
    remote_scheme = _REMOTE_DNS_SCHEMES[scheme.lower()]
    try:
        import requests
        import socks  # noqa: F401
    except ImportError:
        return False, get_string("proxy_check_socks_unavailable", endpoint=endpoint)

    if "username" in proxy_config:
        user = quote(proxy_config["username"], safe="")
        password = quote(proxy_config.get("password", ""), safe="")
        internal_url = f"{remote_scheme}://{user}:{password}@{rest}"
    else:
        internal_url = f"{remote_scheme}://{rest}"

    try:
        resp = requests.get(
            url,
            proxies={"http": internal_url, "https": internal_url},
            timeout=timeout,
        )
        if resp.status_code == 200:
            data = resp.json()
            return True, get_string("proxy_check_success", ip=data.get("origin", "unknown"))
        return False, get_string("proxy_check_status", endpoint=endpoint, status=resp.status_code)
    except requests.exceptions.Timeout:
        return False, get_string("proxy_check_timeout")
    except requests.exceptions.ProxyError as e:
        low = str(e).lower()
        if "auth" in low or "username" in low or "0x05" in low:
            return False, get_string("proxy_check_auth", endpoint=endpoint)
        return False, get_string("proxy_check_connect", endpoint=endpoint)
    except Exception:
        return False, get_string("proxy_check_endpoint_error", endpoint=endpoint)


async def check_proxy(proxy_str: str, timeout: int = 10) -> tuple[bool, str]:
    proxy_config = parse_proxy(proxy_str)
    if not proxy_config:
        return False, get_string("validation_invalid_proxy")

    endpoint = proxy_config["server"]
    scheme = endpoint.split("://", 1)[0].lower()
    if scheme in _REMOTE_DNS_SCHEMES:
        return await asyncio.to_thread(_check_socks_proxy_sync, proxy_config, timeout, _CHECK_URL)
    if scheme not in ("http", "https"):
        return False, get_string("proxy_check_scheme", scheme=scheme)

    if not AIOHTTP_AVAILABLE:
        return True, get_string("proxy_check_skipped")

    proxy_headers = (
        {
            "Proxy-Authorization": aiohttp.encode_basic_auth(
                proxy_config["username"], proxy_config.get("password", "")
            )
        }
        if "username" in proxy_config
        else None
    )

    try:
        timeout_obj = aiohttp.ClientTimeout(total=timeout)
        async with (
            aiohttp.ClientSession(timeout=timeout_obj) as session,
            session.get(
                _CHECK_URL,
                proxy=endpoint,
                proxy_headers=proxy_headers,
            ) as response,
        ):
            if response.status == 200:
                data = await response.json()
                return True, get_string("proxy_check_success", ip=data.get("origin", "unknown"))
            return False, get_string(
                "proxy_check_status", endpoint=endpoint, status=response.status
            )
    except asyncio.TimeoutError:
        return False, get_string("proxy_check_timeout")
    except aiohttp.ClientHttpProxyError as e:
        if e.status == 407:
            return False, get_string("proxy_check_auth_http", endpoint=endpoint)
        return False, get_string("proxy_check_status", endpoint=endpoint, status=e.status)
    except (aiohttp.ClientProxyConnectionError, aiohttp.ClientConnectorError, OSError):
        return False, get_string("proxy_check_connect", endpoint=endpoint)
    except Exception:
        return False, get_string("proxy_check_endpoint_error", endpoint=endpoint)


def check_proxy_sync(proxy_str: str, timeout: int = 10) -> tuple[bool, str]:
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(check_proxy(proxy_str, timeout))
        finally:
            loop.close()
    except Exception:
        return False, get_string("proxy_check_unexpected")
