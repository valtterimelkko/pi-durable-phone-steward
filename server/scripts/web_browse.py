#!/usr/bin/env python3
"""Headless Chromium for the steward's web_browse tool (protocol A10.5).

stdin: {"url": "...", "steps": [{"action": "scroll"|"click"|"wait", ...}], "maxChars": 12000}
stdout: {"url", "title", "text", "truncated", "steps"}

Safety, in this process as well as in the caller (defence in depth):
- a fresh browser context per call: no cookies, no storage, no logins, nothing persisted;
- Chromium's own sandbox stays on, so a renderer exploit does not reach this process: the
  helper refuses to run as root and Playwright's `chromium_sandbox` default (which passes
  `--no-sandbox`) is overridden to True. Run the steward as an unprivileged user whose
  host permits the sandbox (docs/ADOPTING.md, "Browser sandbox");
- public addresses only: Chromium can reach the network only through this process's
  loopback proxy, which resolves each destination at connect time and dials the checked
  numeric address, so DNS rebinding cannot turn a validated name into loopback, private,
  link-local or metadata traffic;
- GET only: every other request method is aborted, so no form can POST;
- downloads are cancelled, and a click on a submit control, a control inside a form, or a
  download link is refused;
- images, media and fonts are not fetched; the page text is read at the end.
"""
import asyncio
import ipaddress
import json
import os
import re
import socket
import sys
import threading
from urllib.parse import urlparse, urlunparse

ALLOWED = {"scroll", "click", "wait"}
GOAL_TIMEOUT_MS = 20000
MAX_HEAD_BYTES = 65536

# No `--no-sandbox`: the renderer stays behind Chromium's own sandbox. `--disable-dev-shm-usage`
# and `--disable-gpu` are resource choices, not isolation changes.
BROWSER_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]


def browser_launch_options() -> dict:
    """Playwright launch options with Chromium's sandbox on (its default is off)."""
    return {"headless": True, "chromium_sandbox": True, "args": list(BROWSER_ARGS)}


def sandbox_refusal(uid: int) -> str | None:
    """Chromium cannot keep its sandbox as root, so the helper refuses that outright."""
    if uid == 0:
        return (
            "refused: the browser must not run as root; run the steward as an unprivileged "
            "user so Chromium keeps its own sandbox (see docs/ADOPTING.md, Browser sandbox)"
        )
    return None


class ProxyRefusal(Exception):
    """A destination the enforcing proxy must not dial."""


def public_v4_bytes(packed: bytes) -> bool:
    a, b, c, _d = packed
    if a == 0 or a == 10 or a == 127:
        return False
    if a == 100 and 64 <= b <= 127:
        return False
    if a == 169 and b == 254:
        return False
    if a == 172 and 16 <= b <= 31:
        return False
    if a == 192 and b == 168:
        return False
    if a == 192 and b == 0 and (c == 0 or c == 2):
        return False
    if a == 192 and b == 88 and c == 99:
        return False
    if a == 198 and (b == 18 or b == 19):
        return False
    if a == 198 and b == 51 and c == 100:
        return False
    if a == 203 and b == 0 and c == 113:
        return False
    return a < 224


def public_ip(address) -> bool:
    """The browser helper's public-address rule, matching server/src/web-safety.ts."""
    if isinstance(address, ipaddress.IPv4Address):
        return public_v4_bytes(address.packed)
    groups = [int.from_bytes(address.packed[index:index + 2], "big") for index in range(0, 16, 2)]
    g0, g1, g2, g3, g4, g5, g6, g7 = groups
    if all(group == 0 for group in groups):
        return False
    if g0 == 0 and g1 == 0 and g2 == 0 and g3 == 0 and g4 == 0 and g5 == 0 and g6 == 0 and g7 == 1:
        return False
    if g0 == 0 and g1 == 0 and g2 == 0 and g3 == 0 and g4 == 0 and (g5 == 0xffff or g5 == 0):
        return public_v4_bytes(bytes([g6 >> 8, g6 & 255, g7 >> 8, g7 & 255]))
    if g0 == 0x64 and g1 == 0xff9b and g2 == 0 and g3 == 0 and g4 == 0 and g5 == 0:
        return public_v4_bytes(bytes([g6 >> 8, g6 & 255, g7 >> 8, g7 & 255]))
    if (g0 & 0xffc0) == 0xfe80:
        return False
    if (g0 & 0xfe00) == 0xfc00:
        return False
    if (g0 & 0xff00) == 0xff00:
        return False
    if g0 == 0x2001 and g1 == 0x0db8:
        return False
    if g0 == 0x2001 and g1 == 0:
        return False
    if g0 == 0x2002:
        return False
    return bool(address.is_global)


def split_host_port(authority: str, default_port: int) -> tuple[str, int]:
    authority = authority.strip()
    if authority.startswith("["):
        end = authority.find("]")
        if end == -1:
            raise ProxyRefusal("bad IPv6 authority")
        host = authority[1:end]
        rest = authority[end + 1:]
        if rest == "":
            return host, default_port
        if not rest.startswith(":") or not rest[1:].isdigit():
            raise ProxyRefusal("bad authority port")
        port = int(rest[1:])
    elif authority.count(":") == 1:
        host, port_text = authority.rsplit(":", 1)
        if not port_text.isdigit():
            raise ProxyRefusal("bad authority port")
        port = int(port_text)
    else:
        host, port = authority, default_port
    if not host or not (1 <= port <= 65535):
        raise ProxyRefusal("bad authority")
    return host, port


def resolve_public_addresses(host: str, port) -> list[str]:
    """Resolve once for one connection; every answer must be globally routable."""
    host = host.strip("[]")
    if not host:
        raise ProxyRefusal("empty host")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError, ValueError) as error:
        raise ProxyRefusal("host did not resolve") from error
    addresses: list[str] = []
    try:
        for info in infos:
            raw = info[4][0]
            address = ipaddress.ip_address(raw.split("%")[0])
            if not public_ip(address):
                raise ProxyRefusal("host resolves to a non-public address")
            if raw not in addresses:
                addresses.append(raw)
    except ValueError as error:
        raise ProxyRefusal("host returned a bad address") from error
    if not addresses:
        raise ProxyRefusal("host did not resolve")
    return addresses


def public_host(host: str) -> bool:
    try:
        resolve_public_addresses(host, None)
        return True
    except ProxyRefusal:
        return False


async def open_public_connection(host: str, port: int, opener=None):
    """Open one connection to a numeric address validated in this same connection attempt."""
    opener = opener or asyncio.open_connection
    addresses = resolve_public_addresses(host, port)
    last_error = None
    for address in addresses:
        try:
            return await opener(address, port)
        except OSError as error:
            last_error = error
    if last_error is not None:
        raise last_error
    raise ProxyRefusal("host did not resolve")


def rewrite_http_request_head(head: bytes) -> tuple[bytes, tuple[str, int]]:
    """Rewrite an absolute-form GET into origin form and return its upstream target."""
    try:
        text = head.decode("iso-8859-1")
    except UnicodeDecodeError as error:
        raise ProxyRefusal("bad request head") from error
    lines = text.split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3:
        raise ProxyRefusal("bad request line")
    method, target, version = parts
    if method != "GET" or not version.startswith("HTTP/"):
        raise ProxyRefusal("only GET is allowed")
    parsed = urlparse(target)
    if parsed.scheme:
        if parsed.scheme != "http" or not parsed.hostname or parsed.username or parsed.password:
            raise ProxyRefusal("bad proxy target")
        host = parsed.hostname
        try:
            port = parsed.port or 80
        except ValueError as error:
            raise ProxyRefusal("bad proxy target port") from error
        origin = urlunparse(("", "", parsed.path or "/", parsed.params, parsed.query, ""))
    else:
        if not target.startswith("/"):
            raise ProxyRefusal("bad origin-form target")
        host_header = next((line.split(":", 1)[1].strip() for line in lines[1:] if line.lower().startswith("host:") and ":" in line), "")
        host, port = split_host_port(host_header, 80)
        origin = target
    output = [f"{method} {origin} {version}"]
    for line in lines[1:]:
        if line and not line.lower().startswith("proxy-connection:"):
            output.append(line)
    return (("\r\n".join(output) + "\r\n\r\n").encode("iso-8859-1"), (host, port))


async def read_request_head(reader) -> bytes:
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as error:
        raise ProxyRefusal("bad request head") from error
    if len(head) > MAX_HEAD_BYTES:
        raise ProxyRefusal("request head too large")
    return head


async def pipe_bytes(reader, writer) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                return
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        return


async def pipe_http_requests(reader, writer) -> None:
    try:
        while True:
            head = await read_request_head(reader)
            rewritten, _target = rewrite_http_request_head(head)
            writer.write(rewritten)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError, ProxyRefusal):
        return


async def close_writer(writer) -> None:
    try:
        writer.close()
        await writer.wait_closed()
    except (ConnectionError, RuntimeError):
        pass


async def tunnel(client_reader, client_writer, upstream_reader, upstream_writer, client_pipe) -> None:
    to_upstream = asyncio.create_task(client_pipe(client_reader, upstream_writer))
    to_client = asyncio.create_task(pipe_bytes(upstream_reader, client_writer))
    tasks = [to_upstream, to_client]
    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await close_writer(upstream_writer)


async def send_proxy_error(writer, status: int) -> None:
    reason = "Forbidden" if status == 403 else "Bad Request"
    writer.write(f"HTTP/1.1 {status} {reason}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n".encode("ascii"))
    try:
        await writer.drain()
    except ConnectionError:
        pass


class EnforcingProxy:
    """A short-lived loopback proxy: resolves and validates the destination per connection."""

    def __init__(self, opener=None):
        self._opener = opener
        self.loop = None
        self.thread = None
        self.server = None
        self.port = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        if self.thread is not None:
            raise RuntimeError("proxy already started")
        ready = threading.Event()
        errors = []

        def run() -> None:
            loop = asyncio.new_event_loop()
            self.loop = loop
            asyncio.set_event_loop(loop)
            try:
                self.server = loop.run_until_complete(asyncio.start_server(self._handle_client, "127.0.0.1", 0))
                self.port = self.server.sockets[0].getsockname()[1]
                ready.set()
                loop.run_forever()
            except BaseException as error:
                errors.append(error)
                ready.set()
            finally:
                loop.close()

        self.thread = threading.Thread(target=run, name="web-browse-enforcing-proxy", daemon=True)
        self.thread.start()
        if not ready.wait(timeout=5) or self.port == 0:
            self.close()
            raise RuntimeError(f"enforcing proxy did not start: {errors[0] if errors else 'timeout'}")

    async def _shutdown(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        current = asyncio.current_task()
        tasks = [task for task in asyncio.all_tasks() if task is not current]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def close(self) -> None:
        loop = self.loop
        thread = self.thread
        if loop is not None:
            try:
                future = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
                future.result(timeout=5)
            except (RuntimeError, TimeoutError, asyncio.CancelledError):
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if thread is not None:
            thread.join(timeout=5)
        self.loop = None
        self.thread = None
        self.server = None

    async def _open_upstream(self, host: str, port: int):
        return await open_public_connection(host, port, opener=self._opener)

    async def _handle_client(self, reader, writer) -> None:
        try:
            peer = writer.get_extra_info("peername")
            if peer is None or not ipaddress.ip_address(peer[0]).is_loopback:
                return
            head = await read_request_head(reader)
            request_line = head.split(b"\r\n", 1)[0].decode("iso-8859-1")
            parts = request_line.split(" ")
            if len(parts) != 3:
                raise ProxyRefusal("bad request line")
            method, target, _version = parts
            if method == "CONNECT":
                host, port = split_host_port(target, 443)
                try:
                    upstream_reader, upstream_writer = await self._open_upstream(host, port)
                except (ProxyRefusal, OSError):
                    await send_proxy_error(writer, 403)
                    return
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await tunnel(reader, writer, upstream_reader, upstream_writer, pipe_bytes)
            elif method == "GET":
                try:
                    rewritten, (host, port) = rewrite_http_request_head(head)
                    upstream_reader, upstream_writer = await self._open_upstream(host, port)
                except (ProxyRefusal, OSError):
                    await send_proxy_error(writer, 403)
                    return
                upstream_writer.write(rewritten)
                await upstream_writer.drain()
                await tunnel(reader, writer, upstream_reader, upstream_writer, pipe_http_requests)
            else:
                await send_proxy_error(writer, 403)
        except (ProxyRefusal, UnicodeDecodeError):
            await send_proxy_error(writer, 400)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            await close_writer(writer)


def collapse(text: str) -> str:
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def main() -> int:
    refusal = sandbox_refusal(os.geteuid())
    if refusal is not None:
        print(refusal, file=sys.stderr)
        return 3
    request = json.load(sys.stdin)
    url = str(request["url"])
    steps = list(request.get("steps", []))
    max_chars = int(request.get("maxChars", 12000))
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or not public_host(parsed.hostname):
        print("refused: not a public http(s) address", file=sys.stderr)
        return 3
    for step in steps:
        if not isinstance(step, dict) or step.get("action") not in ALLOWED:
            print("refused: step not allowed", file=sys.stderr)
            return 3

    from playwright.sync_api import sync_playwright

    proxy = EnforcingProxy()
    proxy.start()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(proxy={"server": proxy.url}, **browser_launch_options())
            try:
                context = browser.new_context(accept_downloads=False, service_workers="block", viewport={"width": 1280, "height": 900})

                def guard(route, req):
                    target = urlparse(req.url)
                    if req.method != "GET" or target.scheme not in ("http", "https", "data", "blob", "about"):
                        return route.abort()
                    if req.resource_type in ("image", "media", "font"):
                        return route.abort()
                    if target.scheme in ("http", "https") and not (target.hostname and public_host(target.hostname)):
                        return route.abort()
                    return route.continue_()

                context.route("**/*", guard)
                page = context.new_page()
                page.on("download", lambda d: d.cancel())
                page.goto(url, wait_until="domcontentloaded", timeout=GOAL_TIMEOUT_MS)
                done = 0
                for step in steps:
                    action = step["action"]
                    if action == "scroll":
                        amount = max(1, min(int(step.get("amount", 1)), 10))
                        dy = 800 * amount * (-1 if step.get("direction") == "up" else 1)
                        page.mouse.wheel(0, dy)
                        page.wait_for_timeout(300)
                    elif action == "wait":
                        page.wait_for_timeout(max(0, min(int(step.get("ms", 500)), 3000)))
                    elif action == "click":
                        target = page.get_by_text(str(step["text"]), exact=False).first
                        unsafe = target.evaluate(
                            """el => {
                                const t = (el.getAttribute('type') || '').toLowerCase();
                                if (el.tagName === 'INPUT' && ['submit','image','button','reset','password','file'].includes(t)) return true;
                                if (el.hasAttribute('download')) return true;
                                const a = el.closest('a');
                                if (a && a.hasAttribute('download')) return true;
                                const f = el.closest('form');
                                return !!f && (el.tagName === 'BUTTON' || el.closest('button') !== null || el.tagName === 'INPUT');
                            }""",
                            timeout=3000,
                        )
                        if unsafe:
                            print("refused: that control belongs to a form or is a download", file=sys.stderr)
                            return 3
                        target.click(timeout=5000)
                        page.wait_for_timeout(400)
                    done += 1
                title = page.title()
                body = collapse(page.inner_text("body", timeout=5000))
                truncated = len(body) > max_chars
                print(json.dumps({"url": page.url, "title": title, "text": body[:max_chars], "truncated": truncated, "steps": done}))
                return 0
            finally:
                browser.close()
    finally:
        proxy.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"browse failed: {type(error).__name__}: {str(error).splitlines()[0][:200] if str(error) else ''}", file=sys.stderr)
        sys.exit(1)
