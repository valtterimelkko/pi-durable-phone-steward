"""Offline tests for web_browse.py's enforcing proxy and its browser sandbox. Run directly or through the vitest wrapper."""
import asyncio
import io
import json
import socket
import sys
import threading
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

import web_browse


def addrinfo(host, port):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, port))]


def addrinfo6(host, port):
    return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (host, port, 0, 0))]


class OpenPublicConnectionTest(unittest.IsolatedAsyncioTestCase):
    async def test_dials_the_validated_ip_address_not_the_hostname(self):
        real_getaddrinfo = socket.getaddrinfo
        calls = []

        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host == "victim.test":
                return addrinfo("93.184.216.34", port or 443)
            return real_getaddrinfo(host, port, *args, **kwargs)

        async def fake_open_connection(ip, port):
            calls.append((ip, port))
            return "reader", "writer"

        with patch.object(web_browse.socket, "getaddrinfo", side_effect=fake_getaddrinfo):
            result = await web_browse.open_public_connection("victim.test", 443, opener=fake_open_connection)

        self.assertEqual(result, ("reader", "writer"))
        self.assertEqual(calls, [("93.184.216.34", 443)])

    async def test_rebind_to_loopback_after_a_public_answer_is_rejected_before_dialling(self):
        real_getaddrinfo = socket.getaddrinfo
        answers = [addrinfo("93.184.216.34", 443), addrinfo("127.0.0.1", 443)]
        calls = []

        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host == "victim.test":
                return answers.pop(0)
            return real_getaddrinfo(host, port, *args, **kwargs)

        async def fake_open_connection(ip, port):
            calls.append((ip, port))
            return "reader", "writer"

        with patch.object(web_browse.socket, "getaddrinfo", side_effect=fake_getaddrinfo):
            await web_browse.open_public_connection("victim.test", 443, opener=fake_open_connection)
            with self.assertRaises(web_browse.ProxyRefusal):
                await web_browse.open_public_connection("victim.test", 443, opener=fake_open_connection)

        self.assertEqual(calls, [("93.184.216.34", 443)])

    async def test_mixed_public_and_private_answers_are_rejected(self):
        real_getaddrinfo = socket.getaddrinfo

        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host == "victim.test":
                return addrinfo("93.184.216.34", port or 443) + addrinfo("192.168.1.20", port or 443)
            return real_getaddrinfo(host, port, *args, **kwargs)

        async def fake_open_connection(ip, port):
            raise AssertionError("must not dial a mixed public/private answer")

        with patch.object(web_browse.socket, "getaddrinfo", side_effect=fake_getaddrinfo):
            with self.assertRaises(web_browse.ProxyRefusal):
                await web_browse.open_public_connection("victim.test", 443, opener=fake_open_connection)


class PublicAddressRulesTest(unittest.TestCase):
    def test_multicast_special_and_translated_internal_addresses_are_rejected(self):
        cases = {
            "224.0.0.1": addrinfo("224.0.0.1", 443),
            "192.88.99.1": addrinfo("192.88.99.1", 443),
            "64:ff9b::7f00:1": addrinfo6("64:ff9b::7f00:1", 443),
            "64:ff9b::a00:1": addrinfo6("64:ff9b::a00:1", 443),
        }
        for ip, answer in cases.items():
            with self.subTest(ip=ip), patch.object(web_browse.socket, "getaddrinfo", return_value=answer):
                with self.assertRaises(web_browse.ProxyRefusal):
                    web_browse.resolve_public_addresses("victim.test", 443)

    def test_nat64_to_a_public_ipv4_address_is_allowed(self):
        with patch.object(web_browse.socket, "getaddrinfo", return_value=addrinfo6("64:ff9b::808:808", 443)):
            self.assertEqual(web_browse.resolve_public_addresses("victim.test", 443), ["64:ff9b::808:808"])


class RewriteTest(unittest.TestCase):
    def test_absolute_get_is_rewritten_to_origin_form_and_proxy_headers_removed(self):
        head = (
            b"GET http://victim.test/path?q=1 HTTP/1.1\r\n"
            b"Host: victim.test\r\n"
            b"Proxy-Connection: keep-alive\r\n"
            b"User-Agent: fixture\r\n"
            b"\r\n"
        )
        rewritten, target = web_browse.rewrite_http_request_head(head)
        self.assertEqual(target, ("victim.test", 80))
        self.assertTrue(rewritten.startswith(b"GET /path?q=1 HTTP/1.1\r\n"))
        self.assertNotIn(b"Proxy-Connection", rewritten)
        self.assertIn(b"Host: victim.test\r\n", rewritten)


class EnforcingProxyRebindingTest(unittest.TestCase):
    def test_connect_uses_the_validated_ip_and_a_later_loopback_rebind_is_refused(self):
        upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        upstream.bind(("127.0.0.1", 0))
        upstream.listen(1)
        upstream_port = upstream.getsockname()[1]
        accepted = threading.Event()

        def serve_once():
            conn, _ = upstream.accept()
            with conn:
                data = conn.recv(1024)
                conn.sendall(b"echo:" + data)
                accepted.set()

        thread = threading.Thread(target=serve_once, daemon=True)
        thread.start()

        real_getaddrinfo = socket.getaddrinfo
        real_open_connection = asyncio.open_connection
        answer = [addrinfo("93.184.216.34", 443)]
        dialled = []

        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host == "victim.test":
                return answer[0]
            return real_getaddrinfo(host, port, *args, **kwargs)

        async def fake_open_connection(ip, port):
            dialled.append((ip, port))
            self.assertEqual((ip, port), ("93.184.216.34", 443))
            return await real_open_connection("127.0.0.1", upstream_port)

        proxy = web_browse.EnforcingProxy(opener=fake_open_connection)
        proxy.start()
        try:
            with patch.object(web_browse.socket, "getaddrinfo", side_effect=fake_getaddrinfo):
                client = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
                with client:
                    client.sendall(b"CONNECT victim.test:443 HTTP/1.1\r\nHost: victim.test:443\r\n\r\n")
                    response = client.recv(4096)
                    self.assertTrue(response.startswith(b"HTTP/1.1 200"), response)
                    client.sendall(b"ping")
                    self.assertEqual(client.recv(1024), b"echo:ping")

                answer[0] = addrinfo("127.0.0.1", 443)
                client = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
                with client:
                    client.sendall(b"CONNECT victim.test:443 HTTP/1.1\r\nHost: victim.test:443\r\n\r\n")
                    response = client.recv(4096)
                    self.assertTrue(response.startswith(b"HTTP/1.1 403"), response)
        finally:
            proxy.close()
            upstream.close()
            thread.join(timeout=2)

        self.assertTrue(accepted.is_set())
        self.assertEqual(dialled, [("93.184.216.34", 443)])


class BrowserSandboxTest(unittest.TestCase):
    """Chromium keeps its own sandbox, and the helper refuses to browse as root."""

    def test_launch_options_do_not_disable_the_sandbox(self):
        options = web_browse.browser_launch_options()
        self.assertNotIn("--no-sandbox", options["args"])
        self.assertNotIn("--no-sandbox", [arg.split("=")[0] for arg in options["args"]])

    def test_launch_options_enable_playwright_chromium_sandbox(self):
        # Playwright defaults chromium_sandbox to False, i.e. it passes --no-sandbox itself.
        options = web_browse.browser_launch_options()
        self.assertIs(options["chromium_sandbox"], True)
        self.assertIs(options["headless"], True)

    def test_launch_option_names_are_accepted_by_python_playwright(self):
        try:
            import inspect

            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright is optional and not installed here")
        with sync_playwright() as p:
            accepted = set(inspect.signature(p.chromium.launch).parameters)
        self.assertLessEqual(set(web_browse.browser_launch_options()), accepted)

    def test_root_is_refused_and_an_unprivileged_user_is_allowed(self):
        refusal = web_browse.sandbox_refusal(0)
        self.assertIsNotNone(refusal)
        self.assertIn("root", refusal)
        self.assertIn("unprivileged", refusal)
        self.assertIsNone(web_browse.sandbox_refusal(1000))

    def test_main_refuses_root_before_resolving_or_launching_anything(self):
        request = json.dumps({"url": "https://example.com/", "steps": []})
        stderr = io.StringIO()
        with patch.object(web_browse.os, "geteuid", return_value=0), \
                patch.object(web_browse, "public_host") as public_host, \
                patch.object(sys, "stdin", io.StringIO(request)), \
                redirect_stderr(stderr):
            code = web_browse.main()
        self.assertEqual(code, 3)
        self.assertIn("refused:", stderr.getvalue())
        self.assertIn("unprivileged", stderr.getvalue())
        public_host.assert_not_called()


if __name__ == "__main__":
    unittest.main()
