import http.client
import json
import os
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from provider_fakes import LocalServer
from providers import (
    MAX_RETRY_AFTER_SECONDS,
    AnthropicProvider,
    CommandProvider,
    GeminiProvider,
    ModelResponse,
    OpenAICompatibleProvider,
    ProviderError,
    _parse_retry_after,
    _retry_after_from_headers,
)

USER = [{"role": "user", "content": "hello"}]
ACTION = '{"action":"finish"}'


def _unused_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _chat_reply(content=ACTION, usage=None, finish_reason="stop", **extra):
    message = {"role": "assistant", "content": content}
    message.update(extra.pop("message_extra", {}))
    body = {"choices": [{"message": message, "finish_reason": finish_reason}]}
    body["usage"] = usage if usage is not None else {"prompt_tokens": 10, "completion_tokens": 5}
    body.update(extra)
    return body


class _ProviderHandler(BaseHTTPRequestHandler):
    responses = []
    requests = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8")
        type(self).requests.append(
            {
                "path": self.path,
                "headers": dict(self.headers.items()),
                "body": json.loads(body),
            }
        )
        status, headers, payload = type(self).responses.pop(0)
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_args):
        return


class TestOpenAICompatibleProvider(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _ProviderHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}/v1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        _ProviderHandler.responses = []
        _ProviderHandler.requests = []

    def test_sends_chat_request_and_normalizes_usage(self):
        _ProviderHandler.responses.append(
            (
                200,
                {},
                {
                    "choices": [{"message": {"content": '{"action":"finish"}'}}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 30},
                },
            )
        )
        provider = OpenAICompatibleProvider(
            api_key="secret-value",
            base_url=self.base_url,
            model="test-model",
            timeout_seconds=2,
        )

        response = provider.complete([{"role": "user", "content": "hello"}])

        self.assertEqual(response.text, '{"action":"finish"}')
        self.assertEqual(response.input_tokens, 120)
        self.assertEqual(response.output_tokens, 30)
        request = _ProviderHandler.requests[0]
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertEqual(request["body"]["model"], "test-model")
        self.assertEqual(request["body"]["messages"][0]["content"], "hello")
        self.assertEqual(request["headers"]["Authorization"], "Bearer secret-value")
        self.assertNotIn("secret-value", repr(provider))

    def test_appends_a_valid_api_version_to_the_chat_endpoint(self):
        _ProviderHandler.responses.append(
            (
                200,
                {},
                {
                    "choices": [{"message": {"content": '{"action":"list_files"}'}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            )
        )
        provider = OpenAICompatibleProvider(
            api_key="secret-value",
            base_url=self.base_url,
            model="test-model",
            api_version="2024-05-01-preview",
        )

        provider.complete([{"role": "user", "content": "hello"}])

        self.assertEqual(
            _ProviderHandler.requests[0]["path"],
            "/v1/chat/completions?api-version=2024-05-01-preview",
        )

    def test_rejects_api_version_query_injection(self):
        with self.assertRaisesRegex(ValueError, "api_version"):
            OpenAICompatibleProvider(
                api_key="key",
                base_url="https://example.com/v1",
                model="test-model",
                api_version="2024-05-01-preview&api-key=secret",
            )

    def test_requests_a_single_json_object_when_json_response_is_enabled(self):
        _ProviderHandler.responses.append(
            (
                200,
                {},
                {
                    "choices": [{"message": {"content": '{"action":"list_files"}'}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            )
        )
        provider = OpenAICompatibleProvider(
            api_key="secret-value",
            base_url=self.base_url,
            model="test-model",
            json_response=True,
        )

        provider.complete([{"role": "user", "content": "hello"}])

        self.assertEqual(
            _ProviderHandler.requests[0]["body"]["response_format"],
            {"type": "json_object"},
        )

    def test_rate_limit_is_retryable_and_honors_retry_after(self):
        _ProviderHandler.responses.append(
            (429, {"Retry-After": "7"}, {"error": {"message": "slow down secret-value"}})
        )
        provider = OpenAICompatibleProvider(
            api_key="secret-value", base_url=self.base_url, model="test-model"
        )

        with self.assertRaises(ProviderError) as raised:
            provider.complete([{"role": "user", "content": "hello"}])

        error = raised.exception
        self.assertTrue(error.retryable)
        self.assertEqual(error.status_code, 429)
        self.assertEqual(error.retry_after_seconds, 7.0)
        self.assertNotIn("secret-value", str(error))

    def test_authentication_failure_is_permanent(self):
        _ProviderHandler.responses.append((401, {}, {"error": {"message": "bad key"}}))
        provider = OpenAICompatibleProvider(
            api_key="bad-key", base_url=self.base_url, model="test-model"
        )

        with self.assertRaises(ProviderError) as raised:
            provider.complete([{"role": "user", "content": "hello"}])

        self.assertFalse(raised.exception.retryable)
        self.assertEqual(raised.exception.status_code, 401)

    def test_malformed_success_response_fails_without_retry(self):
        _ProviderHandler.responses.append((200, {}, {"choices": []}))
        provider = OpenAICompatibleProvider(
            api_key="key", base_url=self.base_url, model="test-model"
        )

        with self.assertRaises(ProviderError) as raised:
            provider.complete([{"role": "user", "content": "hello"}])

        self.assertFalse(raised.exception.retryable)
        self.assertIn("malformed", str(raised.exception).lower())

    def test_empty_length_limited_reasoning_response_is_retryable(self):
        _ProviderHandler.responses.append(
            (
                200,
                {},
                {
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {
                                "content": "",
                                "reasoning_content": "still reasoning",
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 100},
                },
            )
        )
        provider = OpenAICompatibleProvider(
            api_key="key", base_url=self.base_url, model="reasoning-model"
        )

        with self.assertRaises(ProviderError) as raised:
            provider.complete([{"role": "user", "content": "hello"}])

        self.assertTrue(raised.exception.retryable)
        self.assertIn("output limit", str(raised.exception).lower())
        self.assertEqual(raised.exception.input_tokens, 20)
        self.assertEqual(raised.exception.output_tokens, 100)

    def test_response_body_is_bounded(self):
        _ProviderHandler.responses.append((200, {}, b"{" + (b"x" * 500) + b"}"))
        provider = OpenAICompatibleProvider(
            api_key="key",
            base_url=self.base_url,
            model="test-model",
            max_response_bytes=100,
        )

        with self.assertRaisesRegex(ProviderError, "size limit"):
            provider.complete([{"role": "user", "content": "hello"}])

    def test_plain_http_is_limited_to_local_endpoints(self):
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            OpenAICompatibleProvider(
                api_key="key", base_url="http://example.com/v1", model="test-model"
            )

    def test_provider_base_url_rejects_missing_hosts_queries_and_fragments(self):
        for base_url in (
            "https:///v1",
            "https://example.com/v1?token=value",
            "https://example.com/v1#fragment",
        ):
            with self.subTest(base_url=base_url), self.assertRaises(ValueError):
                OpenAICompatibleProvider(
                    api_key="key", base_url=base_url, model="test-model"
                )

    def test_provider_timeouts_must_be_finite(self):
        factories = (
            lambda: OpenAICompatibleProvider(
                api_key="key",
                base_url="https://example.com/v1",
                model="test-model",
                timeout_seconds=float("nan"),
            ),
            lambda: AnthropicProvider(
                api_key="key", model="test-model", timeout_seconds=float("inf")
            ),
            lambda: GeminiProvider(
                api_key="key", model="test-model", timeout_seconds=float("nan")
            ),
            lambda: CommandProvider(
                command=[sys.executable, "-V"],
                model="test-model",
                timeout_seconds=float("inf"),
            ),
        )
        for factory in factories:
            with self.subTest(factory=factory), self.assertRaises(ValueError):
                factory()


class TestCommandProvider(unittest.TestCase):
    def test_non_finite_retry_delay_is_discarded(self):
        error = ProviderError("bad delay", retryable=True, retry_after_seconds=float("inf"))
        self.assertIsNone(error.retry_after_seconds)

    def test_bridge_response_is_rejected_at_the_streaming_size_limit(self):
        provider = CommandProvider(
            command=[sys.executable, "-c", "print('x' * 10000)"],
            model="framework-model",
            timeout_seconds=2,
            max_response_chars=100,
        )
        with self.assertRaisesRegex(ProviderError, "size limit"):
            provider.complete([{"role": "user", "content": "hello"}])

    def test_normalizes_framework_bridge_response(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            script = os.path.join(temp_dir, "bridge.py")
            with open(script, "w", encoding="utf-8") as handle:
                handle.write(
                    "import json, sys\n"
                    "request = json.load(sys.stdin)\n"
                    "print(json.dumps({'text': json.dumps({'action': 'finish', 'summary': request['model']}), "
                    "'input_tokens': 12, 'output_tokens': 4}))\n"
                )
            provider = CommandProvider(
                command=[sys.executable, script], model="framework-model", timeout_seconds=2
            )

            response = provider.complete([{"role": "user", "content": "hello"}])

            self.assertIn("framework-model", response.text)
            self.assertEqual(response.input_tokens, 12)
            self.assertEqual(response.output_tokens, 4)
            self.assertEqual(response.provider, "command-bridge")

    def test_bridge_can_report_retryable_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            script = os.path.join(temp_dir, "bridge.py")
            with open(script, "w", encoding="utf-8") as handle:
                handle.write(
                    "import json, sys\n"
                    "print(json.dumps({'error': 'framework busy', 'retryable': True, "
                    "'status_code': 429, 'retry_after_seconds': 2}), file=sys.stderr)\n"
                    "raise SystemExit(75)\n"
                )
            provider = CommandProvider(
                command=[sys.executable, script], model="framework-model", timeout_seconds=2
            )

            with self.assertRaises(ProviderError) as raised:
                provider.complete([{"role": "user", "content": "hello"}])

            self.assertTrue(raised.exception.retryable)
            self.assertEqual(raised.exception.status_code, 429)
            self.assertEqual(raised.exception.retry_after_seconds, 2.0)


class TestNativeProviders(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _ProviderHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.origin = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        _ProviderHandler.responses = []
        _ProviderHandler.requests = []

    def test_anthropic_messages_contract_and_usage(self):
        _ProviderHandler.responses.append(
            (
                200,
                {},
                {
                    "content": [{"type": "text", "text": '{"action":"list_files"}'}],
                    "usage": {
                        "input_tokens": 100,
                        "cache_creation_input_tokens": 10,
                        "cache_read_input_tokens": 5,
                        "output_tokens": 25,
                    },
                },
            )
        )
        provider = AnthropicProvider(
            api_key="anthropic-secret",
            base_url=self.origin,
            model="claude-test",
            timeout_seconds=2,
        )

        response = provider.complete(
            [
                {"role": "system", "content": "Return JSON."},
                {"role": "user", "content": "Build it."},
            ],
            max_output_tokens=500,
        )

        request = _ProviderHandler.requests[0]
        headers = {key.lower(): value for key, value in request["headers"].items()}
        self.assertEqual(request["path"], "/v1/messages")
        self.assertEqual(headers["x-api-key"], "anthropic-secret")
        self.assertEqual(request["body"]["system"], "Return JSON.")
        self.assertEqual(request["body"]["messages"], [{"role": "user", "content": "Build it."}])
        self.assertEqual(request["body"]["max_tokens"], 500)
        self.assertEqual(response.input_tokens, 115)
        self.assertEqual(response.output_tokens, 25)
        self.assertNotIn("anthropic-secret", repr(provider))

    def test_gemini_generate_content_contract_and_usage(self):
        _ProviderHandler.responses.append(
            (
                200,
                {},
                {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [{"text": '{"action":"list_files"}'}],
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 90,
                        "candidatesTokenCount": 20,
                        "thoughtsTokenCount": 7,
                    },
                },
            )
        )
        provider = GeminiProvider(
            api_key="gemini-secret",
            base_url=f"{self.origin}/v1beta",
            model="gemini-test",
            timeout_seconds=2,
        )

        response = provider.complete(
            [
                {"role": "system", "content": "Return JSON."},
                {"role": "user", "content": "Build it."},
            ],
            max_output_tokens=500,
        )

        request = _ProviderHandler.requests[0]
        headers = {key.lower(): value for key, value in request["headers"].items()}
        self.assertEqual(request["path"], "/v1beta/models/gemini-test:generateContent")
        self.assertEqual(headers["x-goog-api-key"], "gemini-secret")
        self.assertEqual(request["body"]["systemInstruction"]["parts"][0]["text"], "Return JSON.")
        self.assertEqual(request["body"]["contents"][0]["role"], "user")
        self.assertEqual(request["body"]["generationConfig"]["maxOutputTokens"], 500)
        self.assertEqual(response.input_tokens, 90)
        self.assertEqual(response.output_tokens, 27)
        self.assertNotIn("gemini-secret", repr(provider))


class _ServerTestCase(unittest.TestCase):
    """Starts one scripted local server plus a second one used as a redirect target."""

    @classmethod
    def setUpClass(cls):
        cls.server = LocalServer()
        cls.other = LocalServer()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()
        cls.other.close()

    def setUp(self):
        self.server.reset()
        self.other.reset()

    def openai(self, **options):
        options.setdefault("api_key", "sk-test-secret-value")
        options.setdefault("base_url", f"{self.server.origin}/v1")
        options.setdefault("model", "test-model")
        options.setdefault("timeout_seconds", 2)
        return OpenAICompatibleProvider(**options)

    def raises(self, provider, messages=USER):
        with self.assertRaises(ProviderError) as raised:
            provider.complete(messages)
        return raised.exception


class TestOpenAICompatibleUsageAndOptions(_ServerTestCase):
    def test_usage_maps_cache_and_reasoning_fields_and_response_metadata(self):
        usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 300,
            "prompt_tokens_details": {"cached_tokens": 600, "cache_write_tokens": 150},
            "completion_tokens_details": {"reasoning_tokens": 120},
        }
        self.server.reply(
            200,
            _chat_reply(
                usage=usage,
                service_tier="flex",
                message_extra={"reasoning_content": "private chain of thought"},
            ),
        )

        response = self.openai().complete(USER)

        self.assertEqual(response.text, ACTION)
        self.assertEqual(
            (
                response.input_tokens,
                response.output_tokens,
                response.cached_input_tokens,
                response.cache_write_input_tokens,
                response.reasoning_tokens,
            ),
            (1000, 300, 600, 150, 120),
        )
        self.assertEqual(response.finish_reason, "stop")
        self.assertEqual(response.service_tier, "flex")
        self.assertEqual(response.provider, "openai-compatible")
        self.assertIsInstance(response.latency_seconds, float)
        self.assertGreaterEqual(response.latency_seconds, 0.0)

    def test_latency_covers_the_time_spent_waiting_for_the_server(self):
        self.server.reply(200, _chat_reply(), delay=0.2)
        response = self.openai().complete(USER)
        self.assertGreaterEqual(response.latency_seconds, 0.15)

    def test_new_options_shape_the_request_and_extra_body_merges_last(self):
        self.server.reply(200, _chat_reply())
        provider = self.openai(
            reasoning_effort="high",
            service_tier="priority",
            omit_temperature=True,
            max_tokens_field="max_completion_tokens",
            extra_body={"top_p": 0.5, "reasoning_effort": "low"},
            extra_headers={"X-Trace": "abc"},
        )

        provider.complete(USER, max_output_tokens=64)

        request = self.server.requests[0]
        body = request["body"]
        self.assertEqual(body["model"], "test-model")
        self.assertEqual(body["messages"], USER)
        self.assertNotIn("temperature", body)
        self.assertNotIn("max_tokens", body)
        self.assertEqual(body["max_completion_tokens"], 64)
        self.assertEqual(body["service_tier"], "priority")
        self.assertEqual(body["top_p"], 0.5)
        self.assertEqual(body["reasoning_effort"], "low")
        self.assertEqual(request["headers"]["x-trace"], "abc")

    def test_defaults_send_temperature_and_max_tokens_only(self):
        self.server.reply(200, _chat_reply())
        self.openai().complete(USER, max_output_tokens=32)
        body = self.server.requests[0]["body"]
        self.assertEqual(body["temperature"], 0.1)
        self.assertEqual(body["max_tokens"], 32)
        for absent in ("max_completion_tokens", "reasoning_effort", "service_tier", "response_format"):
            self.assertNotIn(absent, body)

    def test_invalid_options_are_rejected_at_construction(self):
        cases = (
            {"max_tokens_field": "max_output"},
            {"extra_body": {"model": "other"}},
            {"extra_body": {"messages": []}},
            {"extra_body": {"stream": True}},
            {"extra_body": {"bad": object()}},
            {"extra_body": ["not", "a", "mapping"]},
            {"reasoning_effort": "high; drop"},
            {"service_tier": "a" * 80},
            {"extra_headers": {"X-Bad": "line\r\nInjected: 1"}},
            {"extra_headers": {"Bad Name": "value"}},
            {"api_key": "two words"},
            {"base_url": "https://example.com/v 1"},
        )
        for options in cases:
            with self.subTest(options=repr(options)), self.assertRaises(ValueError):
                self.openai(**options)

    def test_tool_calls_without_content_are_permanent_and_keep_usage(self):
        tool_call = {"id": "1", "type": "function", "function": {"name": "x", "arguments": "{}"}}
        self.server.reply(
            200,
            _chat_reply(
                content=None,
                finish_reason="tool_calls",
                usage={"prompt_tokens": 50, "completion_tokens": 9},
                message_extra={"tool_calls": [tool_call]},
            ),
        )
        error = self.raises(self.openai())
        self.assertFalse(error.retryable)
        self.assertIn("tool calls instead of text", str(error))
        self.assertEqual((error.input_tokens, error.output_tokens), (50, 9))

    def test_content_filter_without_content_is_permanent_and_keeps_usage(self):
        self.server.reply(
            200,
            _chat_reply(
                content="", finish_reason="content_filter",
                usage={"prompt_tokens": 7, "completion_tokens": 1},
            ),
        )
        error = self.raises(self.openai())
        self.assertFalse(error.retryable)
        self.assertIn("content_filter", str(error))
        self.assertEqual(error.input_tokens, 7)

    def test_length_limited_empty_content_is_retryable_with_cache_usage(self):
        usage = {
            "prompt_tokens": 40,
            "completion_tokens": 64,
            "prompt_tokens_details": {"cached_tokens": 30, "cache_write_tokens": 6},
            "completion_tokens_details": {"reasoning_tokens": 64},
        }
        self.server.reply(
            200,
            _chat_reply(
                content=None, finish_reason="length", usage=usage,
                message_extra={"reasoning_content": "thinking"},
            ),
        )
        error = self.raises(self.openai())
        self.assertTrue(error.retryable)
        self.assertEqual((error.input_tokens, error.output_tokens), (40, 64))
        self.assertEqual((error.cached_input_tokens, error.cache_write_input_tokens), (30, 6))

    def test_content_parts_skip_reasoning_parts(self):
        parts = [{"type": "reasoning", "text": "hidden"}, {"type": "text", "text": ACTION}]
        self.server.reply(200, _chat_reply(content=parts))
        self.assertEqual(self.openai().complete(USER).text, ACTION)

    def test_unusual_usage_shapes_never_crash(self):
        for usage in ("lots", ["x"], {"prompt_tokens": "12", "completion_tokens": -4, "prompt_tokens_details": 3}):
            with self.subTest(usage=usage):
                self.server.reply(200, _chat_reply(usage=usage))
                response = self.openai().complete(USER)
                self.assertGreaterEqual(response.input_tokens, 0)
                self.assertEqual(response.output_tokens, 0)

    def test_cached_counts_never_exceed_the_reported_prompt_total(self):
        usage = {"prompt_tokens": 5, "completion_tokens": 1,
                 "prompt_tokens_details": {"cached_tokens": 8, "cache_write_tokens": 2}}
        self.server.reply(200, _chat_reply(usage=usage))
        response = self.openai().complete(USER)
        self.assertEqual(response.input_tokens, 10)
        self.assertEqual(response.cached_input_tokens + response.cache_write_input_tokens, 10)


class TestOpenAICompatibleErrors(_ServerTestCase):
    def test_transient_statuses_are_retryable_and_others_permanent(self):
        for status, retryable in (
            (408, True), (409, True), (425, True), (429, True), (500, True), (502, True),
            (503, True), (504, True), (529, True), (400, False), (401, False), (403, False),
            (404, False), (422, False),
        ):
            with self.subTest(status=status):
                self.server.reply(status, {"error": {"message": f"status {status}"}})
                error = self.raises(self.openai())
                self.assertEqual(error.status_code, status)
                self.assertEqual(error.retryable, retryable)
                self.assertIn(f"HTTP {status}", str(error))

    def test_insufficient_quota_is_permanent_even_on_429(self):
        self.server.reply(
            429,
            {"error": {"message": "quota", "type": "insufficient_quota", "code": "insufficient_quota"}},
        )
        error = self.raises(self.openai())
        self.assertEqual(error.status_code, 429)
        self.assertFalse(error.retryable)

    def test_retry_after_variants_over_http(self):
        soon = formatdate(time.time() + 120, usegmt=True)
        cases = (
            ({"Retry-After": "7"}, 7.0),
            ({"retry-after-ms": "1500"}, 1.5),
            ({"retry-after-ms": "250", "Retry-After": "9"}, 0.25),
            ({"Retry-After": "-5"}, None),
            ({"Retry-After": "NaN"}, None),
            ({"Retry-After": "99999999999"}, MAX_RETRY_AFTER_SECONDS),
            ({"Retry-After": soon}, 120.0),
        )
        for headers, expected in cases:
            with self.subTest(headers=headers):
                self.server.reply(429, {"error": {"message": "slow down"}}, headers)
                error = self.raises(self.openai())
                if expected is None:
                    self.assertIsNone(error.retry_after_seconds)
                else:
                    self.assertAlmostEqual(error.retry_after_seconds, expected, delta=2.0)

    def test_redirects_are_refused_without_contacting_the_target(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                self.server.reply(
                    status, {}, {"Location": f"{self.other.origin}/v1/chat/completions"}
                )
                error = self.raises(self.openai())
                self.assertFalse(error.retryable)
                self.assertEqual(error.status_code, status)
                self.assertIn("redirect", str(error))
        self.assertEqual(self.other.requests, [])
        self.assertEqual(len(self.server.requests), 5)

    def test_connection_refused_is_retryable(self):
        provider = self.openai(base_url=f"http://127.0.0.1:{_unused_port()}/v1")
        error = self.raises(provider)
        self.assertTrue(error.retryable)
        self.assertIsNone(error.status_code)

    def test_timeout_is_retryable(self):
        self.server.reply(200, _chat_reply(), delay=1.5)
        started = time.monotonic()
        error = self.raises(self.openai(timeout_seconds=0.3))
        self.assertTrue(error.retryable)
        self.assertIn("timed out", str(error))
        self.assertLess(time.monotonic() - started, 1.4)

    def test_low_level_network_exceptions_are_retryable(self):
        for exc in (
            http.client.IncompleteRead(b"partial"),
            http.client.RemoteDisconnected("closed"),
            ssl.SSLError("bad record mac"),
            ConnectionResetError("reset"),
            urllib.error.URLError("name resolution failed"),
            socket.timeout("timed out"),
            TimeoutError("slow"),
        ):
            with self.subTest(exc=type(exc).__name__), mock.patch(
                "urllib.request.OpenerDirector.open", side_effect=exc
            ):
                error = self.raises(self.openai())
                self.assertTrue(error.retryable)
                self.assertIsNone(error.status_code)

    def test_http_protocol_errors_are_retryable(self):
        for status_line in (b"garbage\r\n\r\n", b""):
            with self.subTest(status_line=status_line):
                self.server.reply(status_line=status_line)
                error = self.raises(self.openai())
                self.assertTrue(error.retryable)

    def test_truncated_body_is_retryable(self):
        self.server.reply(200, _chat_reply(), content_length=5000)
        error = self.raises(self.openai())
        self.assertTrue(error.retryable)
        self.assertIn("truncated", str(error))

    def test_oversized_error_body_is_bounded(self):
        self.server.reply(503, raw=b"x" * 500)
        error = self.raises(self.openai(max_response_bytes=100))
        self.assertTrue(error.retryable)
        self.assertIn("size limit", str(error))

    def test_secrets_never_appear_in_errors_repr_or_str(self):
        secret = "sk-test-secret-value"
        header_secret = "azure-header-secret"
        provider = self.openai(api_key=secret, extra_headers={"api-key": header_secret})
        self.server.reply(
            401,
            {"error": {"message": f"bad key {secret} / {header_secret} / {json.dumps(secret)}"}},
        )
        error = self.raises(provider)
        for text in (str(error), repr(error), repr(provider), str(provider)):
            self.assertNotIn(secret, text)
            self.assertNotIn(header_secret, text)
        self.assertIn("<redacted>", str(error))
        headers = self.server.requests[0]["headers"]
        self.assertEqual(headers["authorization"], f"Bearer {secret}")
        self.assertEqual(headers["api-key"], header_secret)


class TestRetryAfterAndDataTypes(unittest.TestCase):
    def test_retry_after_accepts_seconds_and_http_dates(self):
        now = 1_700_000_000.0
        self.assertEqual(_parse_retry_after("12", now=now), 12.0)
        self.assertEqual(_parse_retry_after(" 2.5 ", now=now), 2.5)
        self.assertEqual(_parse_retry_after(formatdate(now + 90, usegmt=True), now=now), 90.0)
        self.assertEqual(_parse_retry_after(formatdate(now - 90, usegmt=True), now=now), 0.0)
        self.assertEqual(
            _parse_retry_after(formatdate(now + 86400, usegmt=True), now=now),
            MAX_RETRY_AFTER_SECONDS,
        )
        self.assertEqual(_parse_retry_after("1e9", now=now), MAX_RETRY_AFTER_SECONDS)

    def test_retry_after_rejects_negative_nan_and_garbage(self):
        for value in ("-1", "nan", "inf", "-inf", "soon", "", "   ", None):
            with self.subTest(value=value):
                self.assertIsNone(_parse_retry_after(value))

    def test_milliseconds_header_wins_and_invalid_values_fall_back(self):
        self.assertEqual(
            _retry_after_from_headers({"retry-after-ms": "2500", "Retry-After": "9"}), 2.5
        )
        self.assertEqual(
            _retry_after_from_headers({"Retry-After-Ms": "-3", "retry-after": "4"}), 4.0
        )
        self.assertIsNone(_retry_after_from_headers({"retry-after-ms": "nan"}))
        self.assertEqual(
            _retry_after_from_headers({"retry-after-ms": "999999999999"}), MAX_RETRY_AFTER_SECONDS
        )
        self.assertIsNone(_retry_after_from_headers({}))

    def test_provider_error_bounds_delays_and_defaults_new_fields(self):
        self.assertEqual(
            ProviderError("x", retry_after_seconds=1e9).retry_after_seconds, MAX_RETRY_AFTER_SECONDS
        )
        self.assertIsNone(ProviderError("x", retry_after_seconds=-1).retry_after_seconds)
        self.assertIsNone(ProviderError("x", retry_after_seconds=float("nan")).retry_after_seconds)
        error = ProviderError("x", input_tokens=5)
        self.assertEqual((error.cached_input_tokens, error.cache_write_input_tokens), (0, 0))
        self.assertEqual(ProviderError("x", status_code="429").status_code, 429)
        self.assertIsNone(ProviderError("x", status_code="abc").status_code)
        self.assertEqual(
            ProviderError("x", cached_input_tokens="7", cache_write_input_tokens=-2).cached_input_tokens, 7
        )

    def test_model_response_new_fields_default_for_existing_callers(self):
        response = ModelResponse(text="x", input_tokens=1, output_tokens=2, provider="p", model="m")
        self.assertEqual(
            (response.cached_input_tokens, response.cache_write_input_tokens, response.reasoning_tokens),
            (0, 0, 0),
        )
        self.assertIsNone(response.finish_reason)
        self.assertIsNone(response.service_tier)
        self.assertIsNone(response.latency_seconds)


class TestAnthropicV17(_ServerTestCase):
    def anthropic(self, **options):
        options.setdefault("api_key", "anthropic-secret-value")
        options.setdefault("base_url", self.server.origin)
        options.setdefault("model", "claude-test")
        options.setdefault("timeout_seconds", 2)
        return AnthropicProvider(**options)

    def test_usage_maps_cache_fields_and_skips_thinking_blocks(self):
        self.server.reply(200, {
            "content": [{"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": ACTION}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 100, "cache_creation_input_tokens": 40,
                      "cache_read_input_tokens": 60, "output_tokens": 25, "service_tier": "standard"},
        })
        response = self.anthropic().complete(USER)
        self.assertEqual(response.text, ACTION)
        self.assertEqual((response.input_tokens, response.cached_input_tokens,
                          response.cache_write_input_tokens, response.output_tokens), (200, 60, 40, 25))
        self.assertEqual(response.finish_reason, "end_turn")
        self.assertEqual(response.service_tier, "standard")
        self.assertEqual(response.provider, "anthropic")
        self.assertIsInstance(response.latency_seconds, float)

    def test_overload_and_transient_errors_are_retryable(self):
        overloaded = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
        for status, body, retryable in (
            (529, overloaded, True),
            (400, overloaded, True),
            (500, {"type": "error", "error": {"type": "api_error", "message": "boom"}}, True),
            (401, {"type": "error", "error": {"type": "authentication_error", "message": "no"}}, False),
        ):
            with self.subTest(status=status, body=body["error"]["type"]):
                self.server.reply(status, body, {"retry-after": "3"})
                error = self.raises(self.anthropic())
                self.assertEqual(error.retryable, retryable)
                self.assertEqual(error.status_code, status)
                self.assertEqual(error.retry_after_seconds, 3.0)

    def test_max_tokens_without_text_is_retryable_with_usage(self):
        self.server.reply(200, {
            "content": [{"type": "thinking", "thinking": "long"}], "stop_reason": "max_tokens",
            "usage": {"input_tokens": 10, "cache_read_input_tokens": 5, "output_tokens": 4096},
        })
        error = self.raises(self.anthropic())
        self.assertTrue(error.retryable)
        self.assertEqual((error.input_tokens, error.output_tokens, error.cached_input_tokens), (15, 4096, 5))

    def test_empty_text_for_other_stop_reasons_is_permanent_with_usage(self):
        self.server.reply(200, {"content": [], "stop_reason": "end_turn",
                                "usage": {"input_tokens": 3, "output_tokens": 0}})
        error = self.raises(self.anthropic())
        self.assertFalse(error.retryable)
        self.assertEqual(error.input_tokens, 3)

    def test_redirect_is_refused_and_errors_are_redacted(self):
        self.server.reply(307, {}, {"Location": f"{self.other.origin}/v1/messages"})
        error = self.raises(self.anthropic())
        self.assertFalse(error.retryable)
        self.assertEqual(self.other.requests, [])
        self.server.reply(400, {"error": {"type": "invalid_request_error",
                                          "message": "key anthropic-secret-value rejected"}})
        error = self.raises(self.anthropic())
        self.assertNotIn("anthropic-secret-value", str(error))


class TestGeminiV17(_ServerTestCase):
    def gemini(self, **options):
        options.setdefault("api_key", "gemini-secret-value")
        options.setdefault("base_url", f"{self.server.origin}/v1beta")
        options.setdefault("model", "gemini-test")
        options.setdefault("timeout_seconds", 2)
        return GeminiProvider(**options)

    def test_usage_maps_cached_and_thinking_tokens_and_skips_thought_parts(self):
        self.server.reply(200, {
            "candidates": [{"content": {"parts": [{"text": "hidden", "thought": True}, {"text": ACTION}]},
                            "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 900, "cachedContentTokenCount": 700,
                              "candidatesTokenCount": 40, "thoughtsTokenCount": 60},
        })
        response = self.gemini().complete(USER)
        self.assertEqual(response.text, ACTION)
        self.assertEqual((response.input_tokens, response.cached_input_tokens,
                          response.output_tokens, response.reasoning_tokens), (900, 700, 100, 60))
        self.assertEqual(response.finish_reason, "STOP")
        self.assertEqual(response.provider, "gemini")
        self.assertIsInstance(response.latency_seconds, float)

    def test_max_tokens_without_text_is_retryable_with_usage(self):
        self.server.reply(200, {
            "candidates": [{"content": {"role": "model"}, "finishReason": "MAX_TOKENS"}],
            "usageMetadata": {"promptTokenCount": 9000, "thoughtsTokenCount": 64},
        })
        error = self.raises(self.gemini())
        self.assertTrue(error.retryable)
        self.assertEqual((error.input_tokens, error.output_tokens), (9000, 64))

    def test_blocked_finish_reasons_are_permanent_and_named(self):
        for reason in ("SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"):
            with self.subTest(reason=reason):
                self.server.reply(200, {
                    "candidates": [{"finishReason": reason}],
                    "usageMetadata": {"promptTokenCount": 12},
                })
                error = self.raises(self.gemini())
                self.assertFalse(error.retryable)
                self.assertIn(reason, str(error))
                self.assertEqual(error.input_tokens, 12)

    def test_blocked_prompt_names_the_block_reason(self):
        self.server.reply(200, {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"},
                                "usageMetadata": {"promptTokenCount": 8}})
        error = self.raises(self.gemini())
        self.assertFalse(error.retryable)
        self.assertIn("PROHIBITED_CONTENT", str(error))
        self.assertEqual(error.input_tokens, 8)

    def test_unavailable_is_retryable_and_redirects_are_refused(self):
        self.server.reply(503, {"error": {"code": 503, "message": "busy", "status": "UNAVAILABLE"}})
        self.assertTrue(self.raises(self.gemini()).retryable)
        self.server.reply(302, {}, {"Location": f"{self.other.origin}/v1beta/models/x:generateContent"})
        error = self.raises(self.gemini())
        self.assertFalse(error.retryable)
        self.assertEqual(self.other.requests, [])


class TestCommandProviderUsageFields(unittest.TestCase):
    def _bridge(self, temp_dir, source):
        script = os.path.join(temp_dir, "bridge.py")
        with open(script, "w", encoding="utf-8") as handle:
            handle.write(source)
        return CommandProvider(command=[sys.executable, script], model="framework-model", timeout_seconds=5)

    def test_bridge_can_report_cache_reasoning_and_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            provider = self._bridge(temp_dir, (
                "import json\n"
                "print(json.dumps({'text': '{\"action\":\"finish\"}', 'input_tokens': 100, "
                "'output_tokens': 20, 'cached_input_tokens': 60, 'cache_write_input_tokens': 10, "
                "'reasoning_tokens': 5, 'finish_reason': 'stop', 'service_tier': 'flex'}))\n"
            ))
            response = provider.complete(USER)
        self.assertEqual(
            (response.input_tokens, response.output_tokens, response.cached_input_tokens,
             response.cache_write_input_tokens, response.reasoning_tokens),
            (100, 20, 60, 10, 5),
        )
        self.assertEqual((response.finish_reason, response.service_tier), ("stop", "flex"))
        self.assertIsInstance(response.latency_seconds, float)

    def test_bridge_failure_can_report_usage_and_a_bounded_delay(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            provider = self._bridge(temp_dir, (
                "import json, sys\n"
                "print(json.dumps({'error': 'busy', 'retryable': True, 'input_tokens': 30, "
                "'output_tokens': 4, 'cached_input_tokens': 10, 'retry_after_seconds': 99999}), "
                "file=sys.stderr)\n"
                "raise SystemExit(75)\n"
            ))
            with self.assertRaises(ProviderError) as raised:
                provider.complete(USER)
        error = raised.exception
        self.assertTrue(error.retryable)
        self.assertEqual((error.input_tokens, error.output_tokens, error.cached_input_tokens), (30, 4, 10))
        self.assertEqual(error.retry_after_seconds, MAX_RETRY_AFTER_SECONDS)


if __name__ == "__main__":
    unittest.main()
