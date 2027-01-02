"""Drive RonC Profile's MCP endpoint over Streamable HTTP, as Claude Code / Cursor would."""

import asyncio
import base64
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
from src.core.env import env_get

URL = env_get("URL", "http://127.0.0.1:8000").rstrip("/") + "/mcp"
TOKEN = env_get("API_TOKEN", "")
ENGINE = os.getenv("E2E_ENGINE", "chrome")
HOST_OS = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
OS_TYPE = os.getenv("E2E_OS_TYPE", HOST_OS)
results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{str(detail)[:140]}]" if detail else ""))


for _ in range(60):
    try:
        urllib.request.urlopen(
            env_get("URL", "http://127.0.0.1:8000").rstrip("/") + "/api/v1/health",
            timeout=2,
        )
        break
    except Exception:
        time.sleep(1)

req = urllib.request.Request(
    URL, data=b"{}", method="POST", headers={"Content-Type": "application/json"}
)
try:
    urllib.request.urlopen(req, timeout=10)
    check("/mcp without token -> 401", False)
except urllib.error.HTTPError as e:
    check("/mcp without token -> 401", e.code == 401, e.code)


def text(r):
    return "".join(c.text for c in r.content if getattr(c, "type", "") == "text")


async def main():
    http_client = httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {TOKEN}"},
        timeout=httpx2.Timeout(30, read=300),
    )
    async with (
        http_client,
        streamable_http_client(URL, http_client=http_client) as (read, write),
        ClientSession(read, write) as s,
    ):
        init = await s.initialize()
        check("initialize over HTTP", init.server_info.name == "RonC Profile")
        tools = (await s.list_tools()).tools
        check("29 tools over HTTP", len(tools) == 29, len(tools))

        async def call(tool, **args):
            r = await s.call_tool(tool, args)
            return r, text(r)

        await call("stop_profile", name="http-demo")
        await call("create_profile", name="http-demo", os_type=OS_TYPE, engine=ENGINE)
        t0 = time.time()
        r, txt = await call("launch_profile", name="http-demo")
        check(
            "launch_profile (tool calls back into same server, no deadlock)",
            not r.is_error,
            f"{txt[:60]} {time.time() - t0:.1f}s",
        )
        r, txt = await call("browser_navigate", profile="http-demo", url="https://example.com")
        check("browser_navigate", "Example Domain" in txt, txt)
        r, txt = await call("browser_snapshot", profile="http-demo")
        check("browser_snapshot has link", "link" in txt and "Learn more" in txt, txt[:160])
        r, txt = await call("browser_click", profile="http-demo", selector="role=link")
        check("browser_click follows link", "iana.org" in txt, txt)
        r, _ = await call("browser_screenshot", profile="http-demo")
        img = [c for c in r.content if c.type == "image"]
        check(
            "browser_screenshot returns PNG image",
            img
            and img[0].mime_type == "image/png"
            and base64.b64decode(img[0].data)[:8] == b"\x89PNG\r\n\x1a\n",
            img and img[0].mime_type,
        )
        r, txt = await call("browser_tab_new", profile="http-demo", url="https://example.org")
        check("browser_tab_new", not r.is_error and "example.org" in txt, txt[:120])
        r, txt = await call("stop_profile", name="http-demo")
        check("stop_profile", not r.is_error, txt[:60])


asyncio.run(main())
print(f"\n{sum(results)}/{len(results)} checks passed")
sys.exit(0 if all(results) else 1)
