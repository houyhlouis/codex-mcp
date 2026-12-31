#!/usr/bin/env python3
"""Exercise Glama's public browser Inspector with local stdio discovery.

Requires Playwright and Chromium. Fetch anonymous public assets once, then
replay in offline contexts. The hosted proxy and registry are never contacted.
"""

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
from importlib.metadata import version
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from scripts.audit_v050.capture import compact, digest, save
from scripts.audit_v050.public import require

ORIGIN = "https://glama.ai"
PAGE = ORIGIN + "/mcp/inspector"
DEMO = "https://mcp-test.glama.ai/mcp"
PROXY = ORIGIN + "/api/inspector-proxy?" + urlencode({"url": DEMO})
# Same public demo server, with the Inspector's "Use proxy" setting unchecked.
DIRECT = PAGE + "?" + urlencode({"servers": compact([{
    "authType": "none", "headerNames": [], "id": "test", "name": "test", "oauthClientId": "",
    "requestTimeout": 10000, "url": DEMO, "useProxy": False,
}])})
PROTOCOL = "2025-11-25"
COUNTS = {"full": 29, "core": 16}
CORS = {"Access-Control-Allow-Origin": ORIGIN, "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type,MCP-Protocol-Version"}
DNT = {"DNT": "1"}
SERVER = """
import asyncio, sys
sys.path.insert(0, sys.argv[1])
from codex_local_mcp import mcp
if sys.argv[3] == "provisional":
    mcp.MCP_LEGACY_CATALOG_BUDGET, mcp.MCP_MODERN_CATALOG_BUDGET = 45056, 61440
asyncio.run(mcp.MCP(None, sys.argv[2]).run())
"""


def public_asset(request):
    if request.method != "GET":
        return False
    if request.resource_type == "document":
        return request.url == PAGE
    suffix = {"script": "js", "stylesheet": "css", "font": "woff2"}.get(request.resource_type)
    return bool(suffix and re.fullmatch(r"https://glama\.ai/client/(?:[\w-]+/)*[\w-][\w.-]*\." + suffix,
                                        request.url, re.ASCII))


async def offline(browser, handler):
    context = await browser.new_context(offline=True, service_workers="block", extra_http_headers=DNT)
    await context.route_web_socket("**/*", lambda socket: socket.close())
    await context.route("**/*", handler)
    return context


async def fetch_inspector(playwright, browser):
    """Only a separate, anonymous GET client has network access, before any bridge starts."""
    assets = {}
    client = await playwright.request.new_context(extra_http_headers=DNT)
    slots = asyncio.Semaphore(12)

    async def fetch(route):
        if not public_asset(route.request):
            return await route.abort()
        url = route.request.url
        async with slots:
            response = await client.get(url, headers={"Cookie": ""}, max_redirects=0)
            require(response.status == 200, f"Public asset returned {response.status}")
            headers = {k: v for k, v in response.headers.items() if k in
                       ("content-type", "content-security-policy", "permissions-policy", "x-content-type-options")}
            assets[url] = {"body": await response.body(), "headers": headers}
        await route.fulfill(**assets[url])

    context = await offline(browser, fetch)
    try:
        page = await context.new_page()
        async with page.expect_request(lambda r: r.url in (PROXY, DEMO), timeout=90000):
            await page.goto(PAGE, wait_until="domcontentloaded", timeout=90000)
    finally:
        await context.close()
        await client.dispose()
    return assets


def discovery(request):
    message = request.post_data_json
    accept = {part.strip() for part in request.headers.get("accept", "").split(",")}
    require(request.method == "POST" and request.headers.get("origin") == ORIGIN and
            request.headers.get("content-type") == "application/json" and
            {"application/json", "text/event-stream"} <= accept and
            request.headers.get("dnt") == "1" and isinstance(message, dict) and
            message.get("jsonrpc") == "2.0", "Unexpected demo request")
    method = message.get("method")
    require(method in ("initialize", "notifications/initialized", "tools/list") and
            (("id" in message) == (method != "notifications/initialized")), "Only discovery is allowed")
    if method == "initialize":
        params = message["params"]
        require(params["protocolVersion"] == PROTOCOL and params["clientInfo"]["name"] == "glama-mcp-inspector",
                "Inspector or protocol changed")
    require(request.headers.get("mcp-protocol-version", PROTOCOL) == PROTOCOL, "Conflicting protocol header")
    return message


def verify(export, requests, responses, rows, profile):
    """Require exact parsed messages, including every nested schema and annotation."""
    methods = [request["method"] for request in requests]
    require(methods[:2] == ["initialize", "notifications/initialized"] and
            methods[2:] == ["tools/list"] * (len(responses) - 1) and len(responses) >= 3 and
            len(export) == len(requests) + len(responses), "Incomplete discovery exchange")
    for direction, expected in (("outgoing", requests), ("incoming", responses)):
        actual = [row["message"] for row in export if row["direction"] == direction]
        require(Counter(map(compact, actual)) == Counter(map(compact, expected)), "Protocol Log differs from stdio")
    hello, *listings = responses
    result = listings[0]["result"]
    require(result.keys() == {"tools"} and
            all(compact(reply["result"]) == compact(result) for reply in listings),
            "Expected complete, repeatable, one-frame listings")
    tools = result["tools"]
    names = [tool["name"] for tool in tools]
    require(len(names) == len(set(names)) == COUNTS[profile] and all("outputSchema" in t for t in tools),
            "Incomplete catalog or duplicate tool")
    expected = [t["name"] + " " + t["description"] for t in tools]
    require([" ".join(row.split()) for row in rows] == [" ".join(row.split()) for row in expected],
            "Inspector tool buttons differ from stdio")
    info = hello["result"]
    require(info["protocolVersion"] == PROTOCOL and info["capabilities"] == {"tools": {"listChanged": False}},
            "Unexpected server discovery")
    return {"client": requests[0]["params"]["clientInfo"], "server": info["serverInfo"], "protocol": PROTOCOL,
            "instructions_sha256": digest(info["instructions"].encode()),
            "instructions_bytes": len(info["instructions"].encode()), "ui_names": names,
            "listing_ids": [reply["id"] for reply in listings], "result_bytes": len(compact(result)),
            "result_sha256": digest(compact(result, sort=True))}


async def inspect(browser, assets, source, profile, policy, direct, evidence):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-IBS", "-c", SERVER, str(source.resolve()), profile, policy,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    lock = asyncio.Lock()
    requests, responses, frames, methods = [], [], [], []
    endpoint = DEMO if direct else PROXY

    async def handle(route):
        request = route.request
        if request.url != endpoint:
            url = PAGE if direct and request.url == DIRECT else request.url
            if request.method == "GET" and url in assets:
                return await route.fulfill(**assets[url])
            return await route.abort()
        methods.append({"method": request.method, "protocol_header": request.headers.get("mcp-protocol-version")})
        if request.method in ("GET", "OPTIONS"):
            return await route.fulfill(status=405 if request.method == "GET" else 204, headers=CORS)
        message = discovery(request)
        async with lock:
            requests.append(message)
            process.stdin.write(compact(message) + b"\n")
            await process.stdin.drain()
            if "id" not in message:
                return await route.fulfill(status=202, headers=CORS)
            raw = await asyncio.wait_for(process.stdout.readline(), timeout=10)
            reply = json.loads(raw)
            require(reply["id"] == message["id"] and "result" in reply, f"Failed {message['method']}")
            responses.append(reply)
            frames.append(raw)
            await route.fulfill(body=raw, content_type="application/json", headers=CORS)

    context = await offline(browser, handle)
    try:
        page = await context.new_page()
        await page.goto(DIRECT if direct else PAGE, wait_until="domcontentloaded")
        await page.get_by_role("heading", name=f"Tools ({COUNTS[profile]})", exact=True).wait_for()
        await page.get_by_role("button", name="response tools/list #").nth(1).wait_for()
        buttons = page.get_by_role("tabpanel").get_by_role("button", name=re.compile("^codex_"))
        rows = await buttons.all_inner_texts()
        async with page.expect_download() as event:
            await page.get_by_role("button", name="Download", exact=True).click()
        download = await event.value
        log = (await download.path()).read_bytes()
        report = verify(json.loads(log), requests, responses, rows, profile)
        evidence.with_suffix(".protocol.json").write_bytes(log)
        evidence.with_suffix(".stdio.jsonl").write_bytes(b"".join(frames))
        report.update(http=methods, frames=[{"bytes": len(raw), "sha256": digest(raw)} for raw in frames],
                      protocol_log_sha256=digest(log))
        return report, compact(responses[1]["result"], sort=True)
    finally:
        await context.close()
        process.stdin.close()
        await asyncio.wait_for(process.wait(), timeout=10)
        require(process.returncode == 0, "stdio process failed")


async def main(args):
    from playwright.async_api import async_playwright

    args.out.mkdir(parents=True)
    sources = {"candidate": (ROOT, "provisional" if args.provisional else "production")}
    if args.v05:
        sources["v05"] = args.v05, "production"
    report = {"page": PAGE, "playwright": version("playwright"), "registry": "unverified", "runs": {},
              "probe_sha256": digest(Path(__file__).read_bytes()), "local_routes": [PROXY, DEMO]}
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        assets = await fetch_inspector(playwright, browser)
        hashes = {url: digest(asset["body"]) for url, asset in assets.items()}
        save(args.out / "assets.json", hashes)
        report.update(chromium=browser.version, assets_sha256=digest(compact(hashes, sort=True)),
                      fetched_at=datetime.now(timezone.utc).isoformat())
        for label, (root, policy) in sources.items():
            for profile in COUNTS:
                name = f"{label}-{profile}"
                runs = report["runs"][name] = {"policy": policy}
                for mode in ("proxy", "direct"):
                    runs[mode], catalog = await inspect(browser, assets, root, profile, policy, mode == "direct",
                                                        args.out / f"{name}-{mode}")
                require(all(runs["proxy"][k] == runs["direct"][k] for k in
                            ("result_sha256", "instructions_sha256", "server", "client")), "Discovery changed")
                if label == "v05":
                    frozen = ROOT / "tests" / "fixtures" / "audit-v0.5.0"
                    require(catalog == (frozen / f"tools-list-{profile}.json").read_bytes() and
                            runs["direct"]["server"]["version"] == "0.5.0" and
                            runs["direct"]["instructions_sha256"] ==
                            digest((frozen / f"instructions-{profile}.txt").read_bytes()), "v0.5.0 mismatch")
                (args.out / f"{name}.json").write_bytes(catalog)
        await browser.close()
    save(args.out / "summary.json", report)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="New directory for reports and lint inputs")
    parser.add_argument("--v05", type=Path, help="Also exercise a trusted, extracted v0.5.0 checkout")
    parser.add_argument("--provisional", action="store_true", help="Use candidate 45,056/61,440 test limits")
    asyncio.run(main(parser.parse_args()))
