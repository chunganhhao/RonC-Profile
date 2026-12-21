import pytest

from src.utils.proxy_parser import normalize_proxy, parse_proxy
from src.utils.validation import normalize_start_url, validate_profile_name, validate_proxy_format


@pytest.mark.parametrize(
    "url", [r"https://\example.test:8443/path", r"https://example.test:8443\path"]
)
def test_normalize_start_url_keeps_backslashes(url):
    assert normalize_start_url(url) == url


def test_normalize_start_url_rejects_invalid_port_before_backslash():
    assert normalize_start_url(r"https://example.test:65536\path") == ""


@pytest.mark.parametrize("suffix", ["?q=1", "#top", "/?q=1", "/path", ""])
def test_normalize_start_url_with_bare_host_port(suffix):
    url = f"example.test:8443{suffix}"
    assert normalize_start_url(url) == f"https://{url}"


@pytest.mark.parametrize("name", ["shop-01", "TikTok US 2", "ads_agency.3", "tài-khoản-1"])
def test_valid_profile_names(name):
    assert validate_profile_name(name) == (True, "")


@pytest.mark.parametrize(
    "name",
    ["", " lead", "trail ", "a/b", "a\\b", "x" * 65, "CON", "com1", ".", "..", "name."],
)
def test_invalid_profile_names(name):
    ok, msg = validate_profile_name(name)
    assert not ok and msg


@pytest.mark.parametrize(
    "proxy",
    [
        "",
        "1.2.3.4:8080",
        "http://h.com:80",
        "socks5://u:p@1.2.3.4:1080",
        "https://proxy.vn:443",
        "1.2.3.4:5062:user:secret",
        "socks5://1.2.3.4:1080:user:secret",
    ],
)
def test_valid_proxies(proxy):
    assert validate_proxy_format(proxy)[0]


@pytest.mark.parametrize(
    "proxy", ["nohost", "ftp://h:21", "h:0", "h:70000", "u:p@h", "1.2.3.4:5062:user:", "h:x:u:p"]
)
def test_invalid_proxies(proxy):
    assert not validate_proxy_format(proxy)[0]


def test_parse_proxy_with_auth():
    assert parse_proxy("socks5://user:pass@1.2.3.4:1080") == {
        "server": "socks5://1.2.3.4:1080",
        "username": "user",
        "password": "pass",
    }


def test_parse_proxy_host_port_user_pass():
    assert parse_proxy("1.2.3.4:5062:user:secret") == {
        "server": "http://1.2.3.4:5062",
        "username": "user",
        "password": "secret",
    }
    assert parse_proxy("socks5://1.2.3.4:1080:user:secret")["server"] == "socks5://1.2.3.4:1080"


def test_parse_proxy_defaults_to_http():
    assert parse_proxy("1.2.3.4:8080") == {"server": "http://1.2.3.4:8080"}


@pytest.mark.parametrize(("prefix", "scheme"), [("", "http"), ("SOCKS5://", "socks5")])
def test_provider_proxy_password_can_contain_scheme_delimiter(prefix, scheme):
    proxy = f"{prefix}192.0.2.10:1080:user:p@ss://word:tail"
    assert validate_proxy_format(proxy)[0]
    assert parse_proxy(proxy) == {
        "server": f"{scheme}://192.0.2.10:1080",
        "username": "user",
        "password": "p@ss://word:tail",
    }


@pytest.mark.parametrize("password", ["p#ss", "p?ss", "p/ss", "p@ss", "@:#%?", "8080:tail"])
@pytest.mark.parametrize(
    ("template", "server"),
    [
        ("user:{}@192.0.2.10:8080", "http://192.0.2.10:8080"),
        ("192.0.2.10:8080:user:{}", "http://192.0.2.10:8080"),
        ("socks5://user:{}@[2001:db8::1]:1080", "socks5://[2001:db8::1]:1080"),
    ],
)
def test_proxy_password_can_contain_url_delimiters(template, server, password):
    from chrome_engine.proxy_bridge import Upstream

    proxy = template.format(password)
    assert validate_proxy_format(proxy)[0]
    assert parse_proxy(proxy) == {"server": server, "username": "user", "password": password}
    upstream = Upstream.parse(proxy)
    assert (upstream.username, upstream.password) == ("user", password)
    assert upstream.host == server.split("://")[1].rsplit(":", 1)[0].strip("[]")


def test_url_proxy_with_numeric_password_prefix_keeps_its_host():
    # user:8080:tail@host:port also fits host:port:user:pass; the trailing @host:port decides.
    proxy = "user:8080:tail@192.0.2.10:3128"
    assert normalize_proxy(proxy) == proxy
    assert parse_proxy(proxy) == {
        "server": "http://192.0.2.10:3128",
        "username": "user",
        "password": "8080:tail",
    }


def test_parse_proxy_empty():
    assert parse_proxy("") is None


# ---------------------------------------------------------------------------
# Proxy host-length and port-range bounds (fix 2)
# ---------------------------------------------------------------------------


def test_proxy_host_exactly_253_chars_valid():
    host = "a" * 63 + "." + "b" * 63 + "." + "c" * 63 + "." + "d" * 61  # 253 chars
    assert len(host) == 253
    ok, _ = validate_proxy_format(f"{host}:8080")
    assert ok


def test_proxy_host_254_chars_rejected():
    host = "a" * 63 + "." + "b" * 63 + "." + "c" * 63 + "." + "d" * 62  # 254 chars
    assert len(host) == 254
    ok, _ = validate_proxy_format(f"{host}:8080")
    assert not ok


def test_proxy_host_9000_chars_rejected():
    host = "x" * 9000
    ok, _ = validate_proxy_format(f"{host}:8080")
    assert not ok


@pytest.mark.parametrize("port", ["0", "99999"])
def test_proxy_port_out_of_range_rejected(port):
    ok, _ = validate_proxy_format(f"192.0.2.1:{port}")
    assert not ok
