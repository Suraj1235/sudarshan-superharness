#!/usr/bin/env python3
"""Tests for the search_web and fetch_url engine tools (local servers only)."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import socket
import ssl
import sys
import sysconfig
import tempfile
import threading
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import web_tools  # noqa: E402
from engine_plugins import EngineTool, ToolContext  # noqa: E402
from web_tools import (  # noqa: E402
    UNTRUSTED_NOTICE,
    FetchUrlTool,
    SearchWebTool,
    WebToolError,
    build_web_tools,
)


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):  # client hang-ups are expected
        pass


class LocalServer:
    """Threaded HTTP server with programmable routes and a request log."""

    def __init__(self, routes=None, *, ssl_context=None):
        self.routes = dict(routes or {})
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):  # noqa: N802 - http.server API
                outer.requests.append(
                    {
                        "path": self.path,
                        "headers": {key.lower(): value for key, value in self.headers.items()},
                    }
                )
                route = outer.routes.get(urlsplit(self.path).path)
                if route is None:
                    status, headers, body = 404, {"Content-Type": "text/plain"}, b"not found"
                elif callable(route):
                    status, headers, body = route(self)
                else:
                    status, headers, body = route
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                if "Content-Length" not in headers and "Transfer-Encoding" not in headers:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *_args):
                pass

        self.httpd = _QuietServer(("127.0.0.1", 0), Handler)
        if ssl_context is not None:
            self.httpd.socket = ssl_context.wrap_socket(self.httpd.socket, server_side=True)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()

    @property
    def port(self):
        return self.httpd.server_address[1]

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def paths(self):
        return [request["path"] for request in self.requests]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def html(body, status=200, content_type="text/html; charset=utf-8", extra=None):
    headers = {"Content-Type": content_type}
    headers.update(extra or {})
    return status, headers, body.encode("utf-8") if isinstance(body, str) else body


def redirect(location, status=302):
    return status, {"Location": location}, b""


def make_context(root, step=1):
    state_dir = os.path.join(root, ".sudarshan")
    os.makedirs(state_dir, exist_ok=True)

    def record(name, payload):
        with open(os.path.join(state_dir, f"{name}.jsonl"), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload) + "\n")

    return ToolContext(workspace_root=root, state_dir=state_dir, step=step, record=record)


def read_log(ctx, name):
    path = os.path.join(ctx.state_dir, f"{name}.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def addrinfo(address, port=80):
    if ":" in address:
        return (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port, 0, 0))
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))


class FakeTime:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = self._temp.name
        self.ctx = make_context(self.root)
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.close()
        self._temp.cleanup()

    def serve(self, routes=None, **kwargs):
        server = LocalServer(routes, **kwargs)
        self.servers.append(server)
        return server


# ---------------------------------------------------------------------------
# search_web
# ---------------------------------------------------------------------------


def searx_payload(results=(), unresponsive=()):
    return json.dumps(
        {
            "query": "q",
            "results": list(results),
            "answers": [],
            "suggestions": [],
            "unresponsive_engines": [list(item) for item in unresponsive],
        }
    ).encode("utf-8")


def json_response(payload, status=200, extra=None):
    headers = {"Content-Type": "application/json"}
    headers.update(extra or {})
    return status, headers, payload


class TestSearchWebTool(TempDirTestCase):
    def make_tool(self, server, **kwargs):
        self.fake_time = FakeTime()
        options = {"sleep": self.fake_time.sleep, "clock": self.fake_time.clock}
        options.update(kwargs)
        return SearchWebTool(server.base, **options)

    def test_returns_deduplicated_http_results_and_logs_query(self):
        results = [
            {"url": "https://Example.com/a/", "title": "A", "content": "first", "engine": "google"},
            {"url": "https://example.com/a#section", "title": "A again", "content": "dup", "engine": "bing"},
            {"url": "https://example.com:443/a", "title": "A port", "content": "dup", "engine": "bing"},
            {"url": "ftp://files.example.com/x", "title": "ftp", "content": "", "engine": "x"},
            {"url": "javascript:alert(1)", "title": "js", "content": "", "engine": "x"},
            {"url": "http://other.example/b", "title": "  B \n title ", "engines": ["duckduckgo"]},
            {"title": "no url"},
            {"url": "https://third.example/c", "content": "third"},
            "not a dict",
        ]
        payload = gzip.compress(searx_payload(results, [("brave", "timeout")]))
        server = self.serve(
            {"/search": json_response(payload, extra={"Content-Encoding": "gzip"})}
        )
        tool = self.make_tool(server)
        result = tool.run(
            {
                "action": "search_web",
                "query": "  sudarshan \n harness  ",
                "max_results": 3,
                "language": "en-US",
                "pageno": 2,
                "categories": ["general", "it"],
            },
            self.ctx,
        )
        self.assertEqual(result["query"], "sudarshan harness")
        self.assertEqual(result["count"], 3)
        self.assertEqual(
            [item["url"] for item in result["results"]],
            ["https://Example.com/a/", "http://other.example/b", "https://third.example/c"],
        )
        self.assertEqual(
            result["results"][0], {"title": "A", "url": "https://Example.com/a/", "snippet": "first", "engine": "google"}
        )
        self.assertEqual(result["results"][1]["title"], "B title")
        self.assertEqual(result["results"][1]["engine"], "duckduckgo")
        self.assertEqual(result["results"][2]["title"], "https://third.example/c")
        self.assertEqual(result["unresponsive_engines"], [{"engine": "brave", "error": "timeout"}])

        request = server.requests[0]
        query = parse_qs(urlsplit(request["path"]).query)
        self.assertEqual(query["q"], ["sudarshan harness"])
        self.assertEqual(query["format"], ["json"])
        self.assertEqual(query["safesearch"], ["1"])
        self.assertEqual(query["language"], ["en-US"])
        self.assertEqual(query["pageno"], ["2"])
        self.assertEqual(query["categories"], ["general,it"])
        headers = request["headers"]
        self.assertEqual(headers["user-agent"], web_tools.DEFAULT_USER_AGENT)
        self.assertIn("gzip", headers["accept-encoding"])
        self.assertTrue(headers["accept-language"])
        self.assertNotIn("authorization", headers)
        self.assertNotIn("cookie", headers)
        self.assertNotEqual(headers.get("connection", "").lower(), "close")

        log = read_log(self.ctx, "research_log")
        self.assertEqual(len(log), 1)
        self.assertTrue(log[0]["ok"])
        self.assertEqual(log[0]["count"], 3)
        self.assertEqual(log[0]["step"], 1)
        self.assertEqual(log[0]["unresponsive_engines"], ["brave"])
        self.assertEqual(len(log[0]["urls"]), 3)

    def test_retries_retryable_statuses_honoring_retry_after(self):
        responses = iter(
            [
                json_response(b"slow down", status=429, extra={"Retry-After": "7"}),
                json_response(b"bad gateway", status=503),
                json_response(searx_payload([{"url": "https://ok.example/", "title": "ok"}])),
            ]
        )
        server = self.serve({"/search": lambda _handler: next(responses)})
        tool = self.make_tool(server)
        result = tool.run({"action": "search_web", "query": "retry"}, self.ctx)
        self.assertEqual(result["count"], 1)
        self.assertEqual(len(server.requests), 3)
        self.assertEqual(self.fake_time.sleeps, [7.0, 4.0])

    def test_retry_after_is_capped_and_attempts_are_bounded(self):
        server = self.serve(
            {"/search": json_response(b"busy", status=503, extra={"Retry-After": "3600"})}
        )
        tool = self.make_tool(server, max_retry_after_seconds=60)
        with self.assertRaisesRegex(ValueError, "HTTP 503 after 3 attempts"):
            tool.run({"action": "search_web", "query": "busy"}, self.ctx)
        self.assertEqual(len(server.requests), 3)
        self.assertEqual(self.fake_time.sleeps, [60.0, 60.0])
        log = read_log(self.ctx, "research_log")
        self.assertFalse(log[0]["ok"])
        self.assertIn("503", log[0]["error"])

    def test_bad_gateway_and_gateway_timeout_are_retried(self):
        responses = iter(
            [
                json_response(b"", status=502),
                json_response(b"", status=504),
                json_response(searx_payload([{"url": "https://ok.example/", "title": "ok"}])),
            ]
        )
        server = self.serve({"/search": lambda _handler: next(responses)})
        tool = self.make_tool(server)
        self.assertEqual(tool.run({"action": "search_web", "query": "gw"}, self.ctx)["count"], 1)

    def test_retry_after_accepts_seconds_and_http_dates(self):
        now = 1_700_000_000.0
        self.assertEqual(web_tools._retry_after_seconds("12", now), 12.0)
        self.assertEqual(web_tools._retry_after_seconds("Tue, 14 Nov 2023 22:14:00 GMT", now), 40.0)  # now is 22:13:20Z
        self.assertEqual(web_tools._retry_after_seconds("Mon, 01 Jan 2001 00:00:00 GMT", now), 0.0)
        for value in (None, "", "soon", "-3", "nan"):
            with self.subTest(value=value):
                self.assertIsNone(web_tools._retry_after_seconds(value, now))

    def test_minimum_interval_between_queries(self):
        server = self.serve({"/search": json_response(searx_payload([{"url": "https://a.example/"}]))})
        tool = self.make_tool(server, min_interval_seconds=2.0)
        tool.run({"action": "search_web", "query": "one"}, self.ctx)
        self.assertEqual(self.fake_time.sleeps, [])
        self.fake_time.now += 0.5
        tool.run({"action": "search_web", "query": "two"}, self.ctx)
        self.assertEqual(self.fake_time.sleeps, [1.5])
        self.fake_time.now += 5
        tool.run({"action": "search_web", "query": "three"}, self.ctx)
        self.assertEqual(self.fake_time.sleeps, [1.5])

    def test_zero_results_with_unresponsive_engines_is_an_error(self):
        server = self.serve(
            {"/search": json_response(searx_payload([], [("google", "CAPTCHA"), ("bing", "timeout")]))}
        )
        tool = self.make_tool(server)
        with self.assertRaises(ValueError) as caught:
            tool.run({"action": "search_web", "query": "blocked"}, self.ctx)
        self.assertIn("google (CAPTCHA)", str(caught.exception))
        self.assertIn("bing (timeout)", str(caught.exception))
        log = read_log(self.ctx, "research_log")
        self.assertFalse(log[0]["ok"])
        self.assertEqual(log[0]["unresponsive_engines"], ["google", "bing"])

    def test_zero_results_without_unresponsive_engines_is_empty_success(self):
        server = self.serve({"/search": json_response(searx_payload([]))})
        result = self.make_tool(server).run({"action": "search_web", "query": "nothing"}, self.ctx)
        self.assertEqual(result, {"query": "nothing", "results": [], "unresponsive_engines": [], "count": 0})

    def test_max_queries_counts_existing_research_log_on_resume(self):
        with open(os.path.join(self.ctx.state_dir, "research_log.jsonl"), "w", encoding="utf-8") as handle:
            handle.write('{"query": "earlier 1"}\n{"query": "earlier 2"}\n\n')
        server = self.serve({"/search": json_response(searx_payload([{"url": "https://a.example/"}]))})
        tool = self.make_tool(server, max_queries=3)
        tool.run({"action": "search_web", "query": "third"}, self.ctx)
        self.assertEqual(tool.queries_used, 3)
        with self.assertRaisesRegex(ValueError, "search query limit reached: 3 of 3"):
            tool.run({"action": "search_web", "query": "fourth"}, self.ctx)
        resumed = self.make_tool(server, max_queries=3)
        with self.assertRaisesRegex(ValueError, "limit reached"):
            resumed.run({"action": "search_web", "query": "after resume"}, self.ctx)
        self.assertEqual(len(server.requests), 1)

    def test_forbidden_json_api_explains_configuration(self):
        server = self.serve({"/search": json_response(b"forbidden", status=403)})
        with self.assertRaisesRegex(ValueError, "search.formats"):
            self.make_tool(server).run({"action": "search_web", "query": "x"}, self.ctx)

    def test_non_json_reply_and_unreachable_server_are_errors(self):
        server = self.serve({"/search": html("<html>limiter</html>")})
        with self.assertRaisesRegex(ValueError, "did not return JSON"):
            self.make_tool(server).run({"action": "search_web", "query": "x"}, self.ctx)

        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
        probe.close()
        fake_time = FakeTime()
        tool = SearchWebTool(f"http://127.0.0.1:{closed_port}", sleep=fake_time.sleep, clock=fake_time.clock)
        with self.assertRaisesRegex(ValueError, "unreachable"):
            tool.run({"action": "search_web", "query": "x"}, self.ctx)
        self.assertEqual(len(fake_time.sleeps), 2)

    def test_searxng_url_must_not_carry_credentials_or_odd_schemes(self):
        for url in (
            "http://user:secret@127.0.0.1:8080",
            "ftp://127.0.0.1",
            "http://127.0.0.1:8080/?token=x",
            "",
            "127.0.0.1:8080",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                SearchWebTool(url)
        tool = SearchWebTool("http://127.0.0.1:8080/searx/")
        self.assertEqual(tool.searxng_url, "http://127.0.0.1:8080/searx")

    def test_action_validation(self):
        tool = SearchWebTool("http://127.0.0.1:8080")
        tool.validate({"action": "search_web", "query": "ok"})
        tool.validate({"action": "search_web", "query": "x" * 300, "max_results": 20, "categories": "news, it"})
        invalid = [
            {"action": "search_web"},
            {"action": "search_web", "query": ""},
            {"action": "search_web", "query": "   "},
            {"action": "search_web", "query": "x" * 301},
            {"action": "search_web", "query": 5},
            {"action": "search_web", "query": "q", "max_results": 0},
            {"action": "search_web", "query": "q", "max_results": 21},
            {"action": "search_web", "query": "q", "max_results": True},
            {"action": "search_web", "query": "q", "max_results": "5"},
            {"action": "search_web", "query": "q", "language": "english please"},
            {"action": "search_web", "query": "q", "pageno": 0},
            {"action": "search_web", "query": "q", "categories": ["ok", "bad;drop"]},
            {"action": "search_web", "query": "q", "categories": 7},
        ]
        for action in invalid:
            with self.subTest(action=action), self.assertRaises(ValueError):
                tool.validate(action)


# ---------------------------------------------------------------------------
# fetch_url
# ---------------------------------------------------------------------------

SAMPLE_PAGE = """<!doctype html>
<html><head><title>  Sample &amp; Page </title>
<style>body { color: red }</style><script>window.secret = "SCRIPT-TEXT"</script>
</head><body>
<h1>Main   Heading</h1>
<p>First <b>paragraph</b>
continues.<br>After break.</p>
<h2>Second level</h2>
<ul><li>alpha</li><li><a href="/docs/beta#part">Beta link</a></li><li></li></ul>
<noscript>NOSCRIPT-TEXT</noscript>
<svg><title>SVG-TITLE</title><text>SVG-TEXT</text></svg>
<iframe src="https://ads.example/">IFRAME-TEXT</iframe>
<template><p>TEMPLATE-TEXT</p></template>
<p><a href="https://other.example/page">Other   site</a> and
<a href="javascript:alert(1)">script link</a> and <a href="mailto:a@b.example">mail</a>
and <a href="/docs/beta">duplicate</a>.</p>
<table><tr><th>Name</th><th>Value</th></tr><tr><td>x</td><td>1</td></tr></table>
</body></html>"""


class TestFetchUrlTool(TempDirTestCase):
    def local_tool(self, **kwargs):
        options = {"allow_private_networks": True}
        options.update(kwargs)
        return FetchUrlTool(**options)

    def test_html_is_converted_to_text_with_links_cache_and_log(self):
        server = self.serve({"/page": html(SAMPLE_PAGE)})
        result = self.local_tool().run({"action": "fetch_url", "url": server.base + "/page"}, self.ctx)

        self.assertEqual(list(result)[0], "notice")
        self.assertEqual(result["notice"], UNTRUSTED_NOTICE)
        self.assertEqual(result["status"], 200)
        self.assertEqual(result["title"], "Sample & Page")
        self.assertEqual(result["content_type"], "text/html")
        self.assertFalse(result["truncated"])
        text = result["text"]
        self.assertTrue(text.startswith("# Main Heading\n\nFirst paragraph continues.\nAfter break.\n\n## Second level"))
        self.assertIn("\n- alpha\n- Beta link\n", text)
        self.assertIn("Other site and script link and mail and duplicate.", text)
        self.assertIn("Name | Value\nx | 1", text)
        for hidden in ("SCRIPT-TEXT", "NOSCRIPT-TEXT", "SVG-TITLE", "SVG-TEXT", "IFRAME-TEXT", "TEMPLATE-TEXT", "color: red"):
            self.assertNotIn(hidden, text)
        self.assertNotIn("\n\n\n", text)
        self.assertNotIn("  ", text)
        self.assertEqual(
            result["links"],
            [
                {"url": server.base + "/docs/beta", "text": "Beta link"},
                {"url": "https://other.example/page", "text": "Other site"},
            ],
        )
        expected_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        self.assertEqual(result["sha256"], expected_sha)
        with open(os.path.join(self.ctx.state_dir, "fetch_cache", f"{expected_sha}.txt"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), text)

        entry = read_log(self.ctx, "fetch_log")[-1]
        self.assertEqual(
            set(entry),
            {"url", "final_url", "status", "ok", "content_type", "sha256", "chars", "title", "fetched_at", "step"},
        )
        self.assertTrue(entry["ok"])
        self.assertEqual(entry["sha256"], expected_sha)
        self.assertEqual(entry["chars"], len(text))
        self.assertEqual(entry["title"], "Sample & Page")
        self.assertEqual(entry["step"], 1)
        self.assertEqual(entry["final_url"], server.base + "/page")

        headers = server.requests[-1]["headers"]
        self.assertEqual(headers["user-agent"], web_tools.DEFAULT_USER_AGENT)
        self.assertNotIn("cookie", headers)
        self.assertNotIn("authorization", headers)

    def test_max_chars_truncates_returned_text_but_cache_keeps_everything(self):
        body = "<p>" + "word " * 500 + "</p>"
        server = self.serve({"/long": html(body)})
        result = self.local_tool().run({"action": "fetch_url", "url": server.base + "/long", "max_chars": 100}, self.ctx)
        self.assertEqual(len(result["text"]), 100)
        self.assertTrue(result["truncated"])
        with open(os.path.join(self.ctx.state_dir, "fetch_cache", f"{result['sha256']}.txt"), encoding="utf-8") as handle:
            self.assertGreater(len(handle.read()), 2000)

    def test_redirects_are_followed_and_final_url_reported(self):
        server = self.serve(
            {
                "/start": redirect("/middle"),
                "/middle": redirect("final?x=1", status=301),
                "/final": html("<title>Final</title><p>done</p>"),
            }
        )
        result = self.local_tool().run({"action": "fetch_url", "url": server.base + "/start"}, self.ctx)
        self.assertEqual(result["final_url"], server.base + "/final?x=1")
        self.assertEqual(result["url"], server.base + "/start")
        self.assertEqual(result["title"], "Final")
        self.assertEqual(read_log(self.ctx, "fetch_log")[-1]["final_url"], server.base + "/final?x=1")

    def test_too_many_redirects_and_bad_redirect_targets_fail(self):
        server = self.serve(
            {
                "/loop": redirect("/loop"),
                "/to-file": redirect("file:///etc/passwd"),
                "/no-location": (302, {}, b""),
            }
        )
        tool = self.local_tool(respect_robots=False)
        with self.assertRaisesRegex(ValueError, "too many redirects"):
            tool.run({"action": "fetch_url", "url": server.base + "/loop"}, self.ctx)
        self.assertEqual(server.paths().count("/loop"), 6)
        with self.assertRaisesRegex(ValueError, "only http and https"):
            tool.run({"action": "fetch_url", "url": server.base + "/to-file"}, self.ctx)
        with self.assertRaisesRegex(ValueError, "Location"):
            tool.run({"action": "fetch_url", "url": server.base + "/no-location"}, self.ctx)
        log = read_log(self.ctx, "fetch_log")
        self.assertEqual([entry["ok"] for entry in log], [False, False, False])
        self.assertTrue(all(entry["error"] for entry in log))

    def test_redirect_to_private_address_is_refused(self):
        server = self.serve()
        server.routes.update(
            {
                "/start": redirect("http://internal.test/secret"),
                "/loopback": redirect(f"http://127.0.0.1:{server.port}/secret"),
                "/ipv6": redirect("http://[::1]/secret"),
                "/metadata": redirect("http://169.254.169.254/latest/meta-data/"),
            }
        )
        names = {"public.test": "93.184.216.34", "internal.test": "10.0.0.7"}

        def resolver(host, port):
            return [addrinfo(names.get(host, host), port)]  # IP literals resolve to themselves

        def connect_to_local_server(addresses, timeout):
            self.assertEqual(addresses[0][4][0], "93.184.216.34")
            return socket.create_connection(("127.0.0.1", server.port), timeout)

        tool = FetchUrlTool(resolver=resolver)
        with mock.patch.object(web_tools, "_open_pinned_socket", side_effect=connect_to_local_server):
            for path in ("/start", "/loopback", "/ipv6", "/metadata"):
                with self.subTest(path=path):
                    with self.assertRaisesRegex(ValueError, "non-public address"):
                        tool.run({"action": "fetch_url", "url": f"http://public.test:{server.port}{path}"}, self.ctx)
        self.assertNotIn("/secret", server.paths())
        self.assertTrue(all(path in ("/robots.txt", "/start", "/loopback", "/ipv6", "/metadata") for path in server.paths()))
        self.assertEqual(server.requests[0]["headers"]["host"], f"public.test:{server.port}")
        log = read_log(self.ctx, "fetch_log")
        self.assertEqual(len(log), 4)
        self.assertTrue(all(not entry["ok"] and "non-public" in entry["error"] for entry in log))

    def test_connection_is_pinned_to_the_validated_address(self):
        server = self.serve({"/page": html("<p>pinned</p>")})
        calls = []

        def resolver(host, port):
            calls.append(host)
            return [addrinfo("127.0.0.1", port)]

        tool = self.local_tool(resolver=resolver)
        result = tool.run({"action": "fetch_url", "url": f"http://docs.example.test:{server.port}/page"}, self.ctx)
        self.assertEqual(result["text"], "pinned")
        self.assertEqual(calls, ["docs.example.test", "docs.example.test"])  # the page, then robots.txt
        self.assertEqual({request["headers"]["host"] for request in server.requests}, {f"docs.example.test:{server.port}"})

    def test_dns_rebinding_between_requests_is_caught(self):
        server = self.serve({"/page": html("<p>never</p>")})
        answers = iter(["93.184.216.34", "127.0.0.1"])

        def rebinding_resolver(host, port):
            return [addrinfo(next(answers), port)]

        def connect_to_local_server(addresses, timeout):
            return socket.create_connection(("127.0.0.1", server.port), timeout)

        tool = FetchUrlTool(resolver=rebinding_resolver)
        with mock.patch.object(web_tools, "_open_pinned_socket", side_effect=connect_to_local_server):
            with self.assertRaisesRegex(ValueError, "non-public address"):
                tool.run({"action": "fetch_url", "url": f"http://rebind.test:{server.port}/page"}, self.ctx)
        self.assertNotIn("/page", server.paths())

    def test_robots_txt_disallow_blocks_and_is_cached_per_origin(self):
        server = self.serve(
            {
                "/robots.txt": html("User-agent: *\nDisallow: /private\n", content_type="text/plain"),
                "/private/doc": html("<p>secret</p>"),
                "/public": html("<p>open</p>"),
            }
        )
        tool = self.local_tool()
        with self.assertRaisesRegex(ValueError, "blocked by robots.txt"):
            tool.run({"action": "fetch_url", "url": server.base + "/private/doc"}, self.ctx)
        self.assertEqual(tool.run({"action": "fetch_url", "url": server.base + "/public"}, self.ctx)["text"], "open")
        self.assertEqual(server.paths().count("/robots.txt"), 1)
        self.assertNotIn("/private/doc", server.paths())
        log = read_log(self.ctx, "fetch_log")
        self.assertFalse(log[0]["ok"])
        self.assertIn("robots.txt", log[0]["error"])

    def test_robots_rules_for_this_user_agent_apply(self):
        server = self.serve(
            {
                "/robots.txt": html(
                    "User-agent: SudarshanResearch\nDisallow: /\n\nUser-agent: *\nAllow: /\n",
                    content_type="text/plain",
                ),
                "/page": html("<p>x</p>"),
            }
        )
        with self.assertRaisesRegex(ValueError, "blocked by robots.txt"):
            self.local_tool().run({"action": "fetch_url", "url": server.base + "/page"}, self.ctx)
        result = self.local_tool(respect_robots=False).run({"action": "fetch_url", "url": server.base + "/page"}, self.ctx)
        self.assertEqual(result["text"], "x")

    def test_missing_robots_allows_and_unavailable_robots_refuses(self):
        missing = self.serve({"/page": html("<p>allowed</p>")})
        self.assertEqual(self.local_tool().run({"action": "fetch_url", "url": missing.base + "/page"}, self.ctx)["text"], "allowed")
        for status in (500, 503, 403):
            server = self.serve({"/robots.txt": (status, {"Content-Type": "text/plain"}, b"no"), "/page": html("<p>x</p>")})
            with self.subTest(status=status), self.assertRaisesRegex(ValueError, "blocked by robots.txt"):
                self.local_tool().run({"action": "fetch_url", "url": server.base + "/page"}, self.ctx)

    def test_unsupported_content_types_are_refused_by_name(self):
        server = self.serve(
            {
                "/doc.pdf": (200, {"Content-Type": "application/pdf"}, b"%PDF-1.7"),
                "/blob": (200, {}, b"\x00\x01"),
            }
        )
        tool = self.local_tool(respect_robots=False)
        with self.assertRaisesRegex(ValueError, "unsupported content type: application/pdf"):
            tool.run({"action": "fetch_url", "url": server.base + "/doc.pdf"}, self.ctx)
        with self.assertRaisesRegex(ValueError, "unsupported content type: missing"):
            tool.run({"action": "fetch_url", "url": server.base + "/blob"}, self.ctx)
        entry = read_log(self.ctx, "fetch_log")[0]
        self.assertEqual(entry["content_type"], "application/pdf")
        self.assertEqual(entry["status"], 200)
        self.assertFalse(entry["ok"])

    def test_http_errors_are_logged_with_status(self):
        server = self.serve({})
        with self.assertRaisesRegex(ValueError, "HTTP 404"):
            self.local_tool(respect_robots=False).run({"action": "fetch_url", "url": server.base + "/gone"}, self.ctx)
        entry = read_log(self.ctx, "fetch_log")[0]
        self.assertEqual((entry["status"], entry["ok"]), (404, False))
        self.assertIn("HTTP 404", entry["error"])

    def test_body_is_capped_at_max_bytes(self):
        server = self.serve({"/big": (200, {"Content-Type": "text/plain"}, b"a" * 10_000)})
        result = self.local_tool(max_bytes=1000, respect_robots=False).run(
            {"action": "fetch_url", "url": server.base + "/big", "max_chars": 20000}, self.ctx
        )
        self.assertEqual(len(result["text"]), 1000)
        self.assertTrue(result["truncated"])

    def test_gzip_and_deflate_bodies_are_decoded(self):
        page = "<p>compressed body</p>".encode("utf-8")
        raw_deflate = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        raw = raw_deflate.compress(page) + raw_deflate.flush()
        server = self.serve(
            {
                "/gzip": (200, {"Content-Type": "text/html", "Content-Encoding": "gzip"}, gzip.compress(page)),
                "/deflate": (200, {"Content-Type": "text/html", "Content-Encoding": "deflate"}, zlib.compress(page)),
                "/raw-deflate": (200, {"Content-Type": "text/html", "Content-Encoding": "deflate"}, raw),
                "/brotli": (200, {"Content-Type": "text/html", "Content-Encoding": "br"}, b"xx"),
            }
        )
        tool = self.local_tool(respect_robots=False)
        for path in ("/gzip", "/deflate", "/raw-deflate"):
            with self.subTest(path=path):
                result = tool.run({"action": "fetch_url", "url": server.base + path}, self.ctx)
                self.assertEqual(result["text"], "compressed body")
        with self.assertRaisesRegex(ValueError, "unsupported content encoding"):
            tool.run({"action": "fetch_url", "url": server.base + "/brotli"}, self.ctx)
        self.assertIn("gzip", server.requests[0]["headers"]["accept-encoding"])

    def test_chunked_transfer_encoding_with_gzip(self):
        compressed = gzip.compress("<p>chunked and compressed</p>".encode("utf-8"))
        middle = len(compressed) // 2
        chunked = b"".join(
            b"%x\r\n%s\r\n" % (len(part), part) for part in (compressed[:middle], compressed[middle:])
        ) + b"0\r\n\r\n"
        server = self.serve(
            {
                "/chunked": (
                    200,
                    {"Content-Type": "text/html", "Content-Encoding": "gzip", "Transfer-Encoding": "chunked"},
                    chunked,
                )
            }
        )
        result = self.local_tool(respect_robots=False).run({"action": "fetch_url", "url": server.base + "/chunked"}, self.ctx)
        self.assertEqual(result["text"], "chunked and compressed")
        self.assertFalse(result["truncated"])

    def test_decompression_output_is_capped(self):
        bomb = gzip.compress(b"a" * 20_000_000)
        self.assertLess(len(bomb), 100_000)
        server = self.serve({"/bomb": (200, {"Content-Type": "text/plain", "Content-Encoding": "gzip"}, bomb)})
        result = self.local_tool(max_bytes=50_000, respect_robots=False).run(
            {"action": "fetch_url", "url": server.base + "/bomb", "max_chars": 20000}, self.ctx
        )
        self.assertTrue(result["truncated"])
        entry = read_log(self.ctx, "fetch_log")[-1]
        self.assertEqual(entry["chars"], 50_000)

    def test_charset_from_header_meta_and_fallback(self):
        server = self.serve(
            {
                "/header": (200, {"Content-Type": "text/plain; charset=ISO-8859-1"}, "caf\u00e9".encode("latin-1")),
                "/meta": (
                    200,
                    {"Content-Type": "text/html"},
                    b'<html><head><meta charset="windows-1252"></head><body><p>\x93quoted\x94</p></body></html>',
                ),
                "/http-equiv": (
                    200,
                    {"Content-Type": "text/html"},
                    '<meta http-equiv="Content-Type" content="text/html; charset=koi8-r"><p>\u043c\u0438\u0440</p>'.encode("koi8-r"),
                ),
                "/broken": (200, {"Content-Type": "text/plain"}, b"ok \xff\xfe bytes"),
                "/bogus": (200, {"Content-Type": "text/plain; charset=rot13"}, b"plain"),
            }
        )
        tool = self.local_tool(respect_robots=False)

        def fetch(path):
            return tool.run({"action": "fetch_url", "url": server.base + path}, self.ctx)["text"]

        self.assertEqual(fetch("/header"), "caf\u00e9")
        self.assertEqual(fetch("/meta"), "\u201cquoted\u201d")
        self.assertEqual(fetch("/http-equiv"), "\u043c\u0438\u0440")
        self.assertIn("\ufffd", fetch("/broken"))
        self.assertEqual(fetch("/bogus"), "plain")

    def test_json_and_plain_text_are_returned_as_text(self):
        server = self.serve(
            {
                "/data.json": (200, {"Content-Type": "application/json"}, b'{\r\n  "a": 1\r\n}'),
                "/feed.xml": (200, {"Content-Type": "application/xml"}, b"<?xml version='1.0'?><r>v</r>"),
            }
        )
        tool = self.local_tool(respect_robots=False)
        result = tool.run({"action": "fetch_url", "url": server.base + "/data.json"}, self.ctx)
        self.assertEqual(result["text"], '{\n  "a": 1\n}')
        self.assertIsNone(result["title"])
        self.assertEqual(result["links"], [])
        self.assertEqual(result["content_type"], "application/json")
        xml = tool.run({"action": "fetch_url", "url": server.base + "/feed.xml"}, self.ctx)
        self.assertEqual(xml["text"], "<?xml version='1.0'?><r>v</r>")

    def test_max_fetches_counts_existing_fetch_log_on_resume(self):
        with open(os.path.join(self.ctx.state_dir, "fetch_log.jsonl"), "w", encoding="utf-8") as handle:
            handle.write('{"ok": true}\n{"ok": false}\n')
        server = self.serve({"/p": html("<p>x</p>")})
        tool = self.local_tool(max_fetches=3, respect_robots=False)
        tool.run({"action": "fetch_url", "url": server.base + "/p"}, self.ctx)
        with self.assertRaisesRegex(ValueError, "fetch limit reached: 3 of 3"):
            tool.run({"action": "fetch_url", "url": server.base + "/p"}, self.ctx)
        with self.assertRaisesRegex(ValueError, "fetch limit reached"):
            self.local_tool(max_fetches=3).run({"action": "fetch_url", "url": server.base + "/p"}, self.ctx)
        self.assertEqual(len(read_log(self.ctx, "fetch_log")), 3)

    def test_action_validation(self):
        tool = FetchUrlTool()
        tool.validate({"action": "fetch_url", "url": "https://example.com/a b?q=\u00e9", "max_chars": 20000})
        invalid = [
            {"action": "fetch_url"},
            {"action": "fetch_url", "url": 7},
            {"action": "fetch_url", "url": ""},
            {"action": "fetch_url", "url": "ftp://example.com/file"},
            {"action": "fetch_url", "url": "file:///etc/passwd"},
            {"action": "fetch_url", "url": "javascript:alert(1)"},
            {"action": "fetch_url", "url": "/relative/path"},
            {"action": "fetch_url", "url": "https://user:pass@example.com/"},
            {"action": "fetch_url", "url": "https://example.com:99999/"},
            {"action": "fetch_url", "url": "https://exa mple.com/"},
            {"action": "fetch_url", "url": "https://example.com/\x00"},
            {"action": "fetch_url", "url": "https://example.com/" + "a" * 5000},
            {"action": "fetch_url", "url": "https://example.com/", "max_chars": 0},
            {"action": "fetch_url", "url": "https://example.com/", "max_chars": 20001},
            {"action": "fetch_url", "url": "https://example.com/", "max_chars": True},
        ]
        for action in invalid:
            with self.subTest(action=action), self.assertRaises(ValueError):
                tool.validate(action)
        for options in ({"max_fetches": 0}, {"max_bytes": -1}, {"timeout_seconds": 0}, {"user_agent": "bad\r\nX: y"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                FetchUrlTool(**options)

    def test_https_uses_original_host_for_sni_and_certificate_checks(self):
        certdir = _python_test_certdata()
        if certdir is None:
            self.skipTest("CPython test certificates are not installed")
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(os.path.join(certdir, "keycert3.pem"))
        seen_names = []
        server_context.sni_callback = lambda sslsock, name, ctx: seen_names.append(name)
        server = self.serve({"/page": html("<p>secure</p>")}, ssl_context=server_context)
        client_context = ssl.create_default_context(cafile=os.path.join(certdir, "pycacert.pem"))

        def resolver(host, port):
            return [addrinfo("127.0.0.1", port)]

        tool = self.local_tool(resolver=resolver, ssl_context=client_context, respect_robots=False)
        result = tool.run({"action": "fetch_url", "url": f"https://localhost:{server.port}/page"}, self.ctx)
        self.assertEqual(result["text"], "secure")
        self.assertIn("localhost", seen_names)
        with self.assertRaisesRegex(ValueError, "certificate verification failed"):
            tool.run({"action": "fetch_url", "url": f"https://wrong-name.test:{server.port}/page"}, self.ctx)
        self.assertIn("wrong-name.test", seen_names)


def _python_test_certdata():
    stdlib = sysconfig.get_paths()["stdlib"]
    for candidate in (os.path.join(stdlib, "test", "certdata"), os.path.join(stdlib, "test")):
        if os.path.isfile(os.path.join(candidate, "keycert3.pem")) and os.path.isfile(
            os.path.join(candidate, "pycacert.pem")
        ):
            return candidate
    return None


class TestPrivateAddressBlocking(TempDirTestCase):
    BLOCKED = [
        "127.0.0.1",
        "127.10.0.1",
        "10.1.2.3",
        "172.16.5.4",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.251",
        "255.255.255.255",
        "::1",
        "::",
        "fc00::1",
        "fd12:3456::1",
        "fe80::1",
        "ff02::1",
        "::ffff:10.0.0.1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "2002:a00:1::1",
    ]

    def test_every_non_public_resolution_is_blocked_without_connecting(self):
        tool = FetchUrlTool()
        with mock.patch.object(web_tools, "_open_pinned_socket", side_effect=AssertionError("must not connect")):
            for address in self.BLOCKED:
                with self.subTest(address=address):
                    fake = mock.Mock(return_value=[addrinfo(address)])
                    with mock.patch("socket.getaddrinfo", fake):
                        with self.assertRaisesRegex(ValueError, "non-public address"):
                            tool.run({"action": "fetch_url", "url": "http://innocent.example/page"}, self.ctx)
                    self.assertEqual(fake.call_args[0][0], "innocent.example")
        self.assertEqual(len(read_log(self.ctx, "fetch_log")), len(self.BLOCKED))

    def test_any_private_address_in_a_mixed_answer_blocks(self):
        mixed = [addrinfo("93.184.216.34"), addrinfo("10.0.0.5")]
        with mock.patch("socket.getaddrinfo", return_value=mixed), mock.patch.object(
            web_tools, "_open_pinned_socket", side_effect=AssertionError("must not connect")
        ):
            with self.assertRaisesRegex(ValueError, "non-public address \\(private\\)"):
                FetchUrlTool().run({"action": "fetch_url", "url": "https://mixed.example/"}, self.ctx)

    def test_literal_private_hosts_are_blocked(self):
        with mock.patch.object(web_tools, "_open_pinned_socket", side_effect=AssertionError("must not connect")):
            for url in ("http://127.0.0.1/", "http://[::1]:8080/", "http://169.254.169.254/latest/", "http://[::ffff:127.0.0.1]/"):
                with self.subTest(url=url), self.assertRaisesRegex(ValueError, "non-public address"):
                    FetchUrlTool().run({"action": "fetch_url", "url": url}, self.ctx)

    def test_public_addresses_pass_validation(self):
        attempts = []

        def refuse(addresses, timeout):
            attempts.append(addresses[0][4][0])
            raise ConnectionRefusedError()

        for address in ("93.184.216.34", "2606:4700:4700::1111", "::ffff:8.8.8.8"):
            with self.subTest(address=address):
                with mock.patch("socket.getaddrinfo", return_value=[addrinfo(address)]), mock.patch.object(
                    web_tools, "_open_pinned_socket", side_effect=refuse
                ):
                    with self.assertRaisesRegex(ValueError, "connection refused"):
                        FetchUrlTool(respect_robots=False).run(
                            {"action": "fetch_url", "url": "http://public.example/"}, self.ctx
                        )
        self.assertEqual(attempts, ["93.184.216.34", "2606:4700:4700::1111", "::ffff:8.8.8.8"])

    def test_address_classifier(self):
        for address in self.BLOCKED + ["64:ff9b::a00:1", "not-an-ip"]:
            with self.subTest(address=address):
                self.assertIsNotNone(web_tools.address_problem(address))
        for address in ("8.8.8.8", "93.184.216.34", "2606:4700:4700::1111"):
            with self.subTest(address=address):
                self.assertIsNone(web_tools.address_problem(address))
        self.assertEqual(web_tools.address_problem("::ffff:10.0.0.1"), "IPv4-mapped private")
        self.assertEqual(web_tools.address_problem("fe80::1%eth0"), "link-local")

    def test_unresolvable_host_is_reported(self):
        with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror(-2, "Name or service not known")):
            with self.assertRaisesRegex(ValueError, "could not resolve host nowhere.invalid"):
                FetchUrlTool().run({"action": "fetch_url", "url": "http://nowhere.invalid/"}, self.ctx)


class TestBuildWebTools(unittest.TestCase):
    def test_builds_requested_tools_with_routed_options(self):
        tools = build_web_tools(
            "http://127.0.0.1:8080",
            max_queries=5,
            max_fetches=7,
            allow_private_networks=True,
            timeout_seconds=3,
            respect_robots=False,
        )
        self.assertEqual(sorted(tools), ["fetch_url", "search_web"])
        self.assertEqual(tools["search_web"].max_queries, 5)
        self.assertEqual(tools["search_web"].timeout_seconds, 3)
        self.assertEqual(tools["fetch_url"].max_fetches, 7)
        self.assertTrue(tools["fetch_url"].allow_private_networks)
        self.assertFalse(tools["fetch_url"].respect_robots)
        for name, tool in tools.items():
            self.assertIsInstance(tool, EngineTool)
            self.assertEqual(tool.name, name)
            self.assertFalse(tool.requires_plan)
            self.assertEqual(json.loads(tool.prompt_example)["action"], name)

    def test_optional_tools_and_unknown_options(self):
        self.assertEqual(sorted(build_web_tools()), ["fetch_url"])
        self.assertEqual(build_web_tools(enable_fetch=False), {})
        self.assertEqual(sorted(build_web_tools("http://127.0.0.1:8080", enable_fetch=False)), ["search_web"])
        with self.assertRaises(TypeError):
            build_web_tools(max_querys=3)
        with self.assertRaises(ValueError):
            build_web_tools("ftp://nope")

    def test_web_tool_error_is_a_value_error(self):
        self.assertTrue(issubclass(WebToolError, ValueError))


if __name__ == "__main__":
    unittest.main()
