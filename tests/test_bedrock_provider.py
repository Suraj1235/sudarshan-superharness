import hashlib
import hmac
import os
import re
import time
import unittest
from unittest import mock
from urllib.parse import quote

from provider_fakes import LocalServer
from providers import BedrockProvider, ProviderError, sigv4_sign

KIMI = "global.moonshotai.kimi-k3.1"
ACCESS_KEY = "AKIDEXAMPLE"
SECRET_KEY = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"
SESSION_TOKEN = "session-token-EXAMPLE/abc+def=="
BEARER = "bedrock-api-key-EXAMPLE-value"
ACTION = '{"action":"finish"}'
USER = [{"role": "user", "content": "hello"}]
REQUEST_ID = "11111111-2222-3333-4444-555555555555"
_AUTHORIZATION = re.compile(
    r"AWS4-HMAC-SHA256 Credential=(?P<key>[^/]+)/(?P<date>\d{8})/(?P<region>[^/]+)/"
    r"(?P<service>[^/]+)/aws4_request, SignedHeaders=(?P<signed>[a-z0-9;-]+), "
    r"Signature=(?P<signature>[0-9a-f]{64})"
)


def _hmac(key, text):
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def _verify_received_sigv4(test, request, *, secret=SECRET_KEY, region="us-east-1"):
    """Recompute SigV4 from the bytes the server received, independently of providers.py."""
    headers = request["headers"]
    match = _AUTHORIZATION.fullmatch(headers["authorization"])
    test.assertIsNotNone(match, headers["authorization"])
    test.assertEqual(match.group("key"), ACCESS_KEY)
    test.assertEqual((match.group("region"), match.group("service")), (region, "bedrock"))
    test.assertRegex(headers["x-amz-date"], r"\A\d{8}T\d{6}Z\Z")
    test.assertEqual(match.group("date"), headers["x-amz-date"][:8])
    test.assertEqual(headers["x-amz-content-sha256"], hashlib.sha256(request["raw_body"]).hexdigest())
    signed = match.group("signed").split(";")
    path, _, query = request["path"].partition("?")
    canonical_request = "\n".join(
        [
            request["method"],
            quote(path, safe="/~"),
            query,
            "".join(f"{name}:{' '.join(headers[name].split())}\n" for name in signed),
            match.group("signed"),
            hashlib.sha256(request["raw_body"]).hexdigest(),
        ]
    )
    scope = f"{match.group('date')}/{region}/bedrock/aws4_request"
    string_to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", headers["x-amz-date"], scope,
         hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()]
    )
    key = ("AWS4" + secret).encode("utf-8")
    for part in (match.group("date"), region, "bedrock", "aws4_request"):
        key = _hmac(key, part)
    expected = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    test.assertEqual(match.group("signature"), expected)
    return signed


class TestSigV4(unittest.TestCase):
    def test_matches_the_published_aws_example(self):
        headers = sigv4_sign(
            "GET",
            "https://iam.amazonaws.com/?Action=ListUsers&Version=2010-05-08",
            region="us-east-1",
            service="iam",
            access_key_id=ACCESS_KEY,
            secret_access_key=SECRET_KEY,
            headers={"content-type": "application/x-www-form-urlencoded; charset=utf-8"},
            amz_date="20150830T123600Z",
            content_sha256_header=False,
        )
        self.assertEqual(
            headers["Authorization"],
            "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/iam/aws4_request, "
            "SignedHeaders=content-type;host;x-amz-date, "
            "Signature=5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7",
        )
        self.assertEqual(headers["X-Amz-Date"], "20150830T123600Z")
        self.assertEqual(headers["Host"], "iam.amazonaws.com")
        self.assertNotIn("X-Amz-Content-Sha256", headers)

    def test_payload_hash_and_session_token_are_signed(self):
        body = b'{"messages":[]}'
        headers = sigv4_sign(
            "POST",
            "https://bedrock-runtime.us-east-1.amazonaws.com/model/x/converse",
            region="us-east-1",
            service="bedrock",
            access_key_id=ACCESS_KEY,
            secret_access_key=SECRET_KEY,
            body=body,
            session_token=SESSION_TOKEN,
            amz_date="20261224T101500Z",
        )
        self.assertIn(
            "SignedHeaders=host;x-amz-content-sha256;x-amz-date;x-amz-security-token,",
            headers["Authorization"],
        )
        self.assertEqual(headers["X-Amz-Content-Sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(headers["X-Amz-Security-Token"], SESSION_TOKEN)
        self.assertNotIn(SECRET_KEY, " ".join(headers.values()))

    def test_caller_auth_headers_are_replaced_and_body_changes_the_signature(self):
        common = dict(
            region="us-east-1", service="bedrock", access_key_id=ACCESS_KEY,
            secret_access_key=SECRET_KEY, amz_date="20261224T101500Z",
            headers={"Authorization": "Bearer stale", "Host": "spoofed.example"},
        )
        url = "https://bedrock-runtime.us-east-1.amazonaws.com/model/x/converse"
        first = sigv4_sign("POST", url, body=b"a", **common)
        second = sigv4_sign("POST", url, body=b"b", **common)
        self.assertEqual(first["Host"], "bedrock-runtime.us-east-1.amazonaws.com")
        self.assertTrue(first["Authorization"].startswith("AWS4-HMAC-SHA256 "))
        self.assertNotEqual(first["Authorization"], second["Authorization"])
        self.assertEqual(sum(1 for name in first if name.lower() == "host"), 1)

    def test_rejects_invalid_signing_input(self):
        url = "https://bedrock-runtime.us-east-1.amazonaws.com/"
        base = dict(region="us-east-1", service="bedrock", access_key_id=ACCESS_KEY,
                    secret_access_key=SECRET_KEY)
        for overrides in ({"secret_access_key": ""}, {"amz_date": "2026-12-24"},
                          {"region": "us east 1"}, {"service": ""}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                sigv4_sign("POST", url, **{**base, **overrides})
        with self.assertRaises(ValueError):
            sigv4_sign("POST", "/relative/path", **base)


def _chat_body(content=ACTION, usage=None, finish_reason="stop", **extra):
    body = {
        "choices": [{"message": {"role": "assistant", "content": content,
                                 "reasoning_content": "private reasoning"},
                     "finish_reason": finish_reason}],
        "usage": usage or {"prompt_tokens": 10, "completion_tokens": 5},
    }
    body.update(extra)
    return body


def _converse_body(blocks=None, stop_reason="end_turn", usage=None, **extra):
    body = {
        "output": {"message": {"role": "assistant",
                               "content": blocks if blocks is not None else [{"text": ACTION}]}},
        "stopReason": stop_reason,
        "usage": usage or {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
        "metrics": {"latencyMs": 12},
    }
    body.update(extra)
    return body


class _BedrockServerCase(unittest.TestCase):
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

    def bedrock(self, **options):
        options.setdefault("model", KIMI)
        options.setdefault("region", "us-east-1")
        options.setdefault("endpoint_url", self.server.origin)
        options.setdefault("timeout_seconds", 2)
        if "aws_access_key_id" not in options:
            options.setdefault("api_key", BEARER)
        return BedrockProvider(**options)

    def sigv4(self, **options):
        options.setdefault("aws_access_key_id", ACCESS_KEY)
        options.setdefault("aws_secret_access_key", SECRET_KEY)
        return self.bedrock(**options)

    def raises(self, provider, messages=USER):
        with self.assertRaises(ProviderError) as raised:
            provider.complete(messages)
        return raised.exception


class TestBedrockChatTransport(_BedrockServerCase):
    def test_request_shape_with_reasoning_effort_and_service_tier(self):
        usage = {
            "prompt_tokens": 2000, "completion_tokens": 500,
            "prompt_tokens_details": {"cached_tokens": 1200, "cache_write_tokens": 300},
            "completion_tokens_details": {"reasoning_tokens": 400},
        }
        self.server.reply(200, _chat_body(usage=usage, service_tier="flex"))
        provider = self.bedrock(reasoning_effort="max", service_tier="flex")
        messages = [{"role": "system", "content": "Return JSON."}, *USER]

        response = provider.complete(messages, max_output_tokens=256)

        request = self.server.requests[0]
        self.assertEqual(request["path"], "/openai/v1/chat/completions")
        self.assertEqual(request["headers"]["authorization"], f"Bearer {BEARER}")
        body = request["body"]
        self.assertEqual(body["model"], KIMI)
        self.assertEqual(body["messages"], messages)
        self.assertEqual(body["reasoning_effort"], "max")
        self.assertEqual(body["service_tier"], "flex")
        self.assertEqual(body["max_tokens"], 256)
        self.assertEqual(body["temperature"], 0.1)
        self.assertEqual(response.text, ACTION)
        self.assertEqual(response.provider, "bedrock")
        self.assertEqual(response.model, KIMI)
        self.assertEqual(
            (response.input_tokens, response.output_tokens, response.cached_input_tokens,
             response.cache_write_input_tokens, response.reasoning_tokens),
            (2000, 500, 1200, 300, 400),
        )
        self.assertEqual((response.service_tier, response.finish_reason), ("flex", "stop"))
        self.assertIsInstance(response.latency_seconds, float)

    def test_unset_options_are_not_sent(self):
        self.server.reply(200, _chat_body())
        response = self.bedrock().complete(USER)
        body = self.server.requests[0]["body"]
        self.assertNotIn("reasoning_effort", body)
        self.assertNotIn("service_tier", body)
        self.assertIsNone(response.service_tier)

    def test_sigv4_signed_chat_request_verifies_on_the_server(self):
        self.server.reply(200, _chat_body())
        provider = self.sigv4(aws_session_token=SESSION_TOKEN)
        self.assertEqual(provider.auth, "sigv4")

        provider.complete(USER)

        request = self.server.requests[0]
        signed = _verify_received_sigv4(self, request)
        for name in ("content-type", "host", "x-amz-content-sha256", "x-amz-date",
                     "x-amz-security-token"):
            self.assertIn(name, signed)
        self.assertEqual(request["headers"]["x-amz-security-token"], SESSION_TOKEN)
        self.assertEqual(request["headers"]["host"], self.server.origin.split("//", 1)[1])

    def test_sigv4_without_session_token_omits_the_token_header(self):
        self.server.reply(200, _chat_body())
        self.sigv4().complete(USER)
        request = self.server.requests[0]
        signed = _verify_received_sigv4(self, request)
        self.assertNotIn("x-amz-security-token", signed)
        self.assertNotIn("x-amz-security-token", request["headers"])


class TestBedrockConverseTransport(_BedrockServerCase):
    def test_request_shape_merges_roles_and_maps_options(self):
        self.server.reply(200, _converse_body())
        provider = self.bedrock(transport="converse", reasoning_effort="high", service_tier="priority")
        messages = [
            {"role": "system", "content": "A"},
            {"role": "user", "content": "a"},
            {"role": "system", "content": "B"},
            {"role": "user", "content": "b"},
            {"role": "assistant", "content": "c"},
            {"role": "user", "content": "d"},
        ]

        provider.complete(messages, temperature=0.2, max_output_tokens=512)

        request = self.server.requests[0]
        self.assertEqual(request["path"], f"/model/{KIMI}/converse")
        self.assertEqual(request["headers"]["authorization"], f"Bearer {BEARER}")
        self.assertEqual(
            request["body"],
            {
                "messages": [
                    {"role": "user", "content": [{"text": "a"}, {"text": "b"}]},
                    {"role": "assistant", "content": [{"text": "c"}]},
                    {"role": "user", "content": [{"text": "d"}]},
                ],
                "system": [{"text": "A"}, {"text": "B"}],
                "inferenceConfig": {"maxTokens": 512, "temperature": 0.2},
                "additionalModelRequestFields": {"reasoning_effort": "high"},
                "serviceTier": {"type": "priority"},
            },
        )

    def test_optional_converse_fields_are_omitted_when_unset(self):
        self.server.reply(200, _converse_body())
        self.bedrock(transport="converse").complete(USER)
        body = self.server.requests[0]["body"]
        self.assertEqual(body["inferenceConfig"], {"temperature": 0.1})
        for absent in ("system", "additionalModelRequestFields", "serviceTier"):
            self.assertNotIn(absent, body)

    def test_model_id_is_url_quoted_in_the_path(self):
        model = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/global.x"
        self.server.reply(200, _converse_body())
        provider = self.sigv4(transport="converse", model=model)
        provider.complete(USER)
        request = self.server.requests[0]
        self.assertEqual(request["path"], f"/model/{quote(model, safe='')}/converse")
        self.assertIn("%3A", request["path"])
        self.assertIn("%2F", request["path"])
        _verify_received_sigv4(self, request)

    def test_signed_converse_request_with_session_token(self):
        self.server.reply(200, _converse_body())
        self.sigv4(transport="converse", aws_session_token=SESSION_TOKEN).complete(USER)
        request = self.server.requests[0]
        signed = _verify_received_sigv4(self, request)
        self.assertIn("x-amz-security-token", signed)
        self.assertEqual(request["headers"]["x-amz-security-token"], SESSION_TOKEN)
        self.assertNotIn("bearer", request["headers"]["authorization"].lower())

    def test_response_text_skips_reasoning_and_usage_totals_the_prompt(self):
        blocks = [{"reasoningContent": {"reasoningText": {"text": "hidden", "signature": "s"}}},
                  {"text": ACTION}]
        usage = {"inputTokens": 100, "outputTokens": 50, "totalTokens": 1150,
                 "cacheReadInputTokens": 800, "cacheWriteInputTokens": 200}
        self.server.reply(200, _converse_body(blocks=blocks, usage=usage))

        response = self.bedrock(transport="converse", service_tier="flex").complete(USER)

        self.assertEqual(response.text, ACTION)
        self.assertEqual(
            (response.input_tokens, response.cached_input_tokens,
             response.cache_write_input_tokens, response.output_tokens),
            (1100, 800, 200, 50),
        )
        self.assertEqual(response.finish_reason, "end_turn")
        self.assertEqual(response.provider, "bedrock")
        self.assertEqual(response.service_tier, "flex")
        self.assertIsInstance(response.latency_seconds, float)

    def test_echoed_service_tier_wins_over_the_requested_one(self):
        self.server.reply(200, _converse_body(serviceTier={"type": "default"}))
        response = self.bedrock(transport="converse", service_tier="flex").complete(USER)
        self.assertEqual(response.service_tier, "default")

    def test_max_tokens_without_text_is_retryable_with_usage(self):
        blocks = [{"reasoningContent": {"reasoningText": {"text": "long"}}}]
        usage = {"inputTokens": 30, "outputTokens": 4096, "cacheReadInputTokens": 70}
        self.server.reply(200, _converse_body(blocks=blocks, stop_reason="max_tokens", usage=usage))
        error = self.raises(self.bedrock(transport="converse"))
        self.assertTrue(error.retryable)
        self.assertEqual((error.input_tokens, error.output_tokens, error.cached_input_tokens),
                         (100, 4096, 70))

    def test_guardrail_and_empty_responses_are_permanent(self):
        for blocks, stop_reason, fragment in (
            ([{"text": "Sorry, blocked."}], "guardrail_intervened", "guardrail_intervened"),
            ([], "content_filtered", "content_filtered"),
            ([{"toolUse": {"name": "x"}}], "tool_use", "tool call"),
            ([], "end_turn", "empty text"),
        ):
            with self.subTest(stop_reason=stop_reason):
                self.server.reply(200, _converse_body(blocks=blocks, stop_reason=stop_reason))
                error = self.raises(self.bedrock(transport="converse"))
                self.assertFalse(error.retryable)
                self.assertIn(fragment, str(error))
                self.assertEqual(error.input_tokens, 10)

    def test_malformed_converse_response_is_permanent(self):
        self.server.reply(200, {"output": {"message": {"content": "text"}}})
        error = self.raises(self.bedrock(transport="converse"))
        self.assertFalse(error.retryable)
        self.assertIn("malformed", str(error))


class TestBedrockErrors(_BedrockServerCase):
    CASES = (
        (429, "ThrottlingException", True),
        (503, "ServiceUnavailableException", True),
        (500, "InternalServerException", True),
        (429, "ModelNotReadyException", True),
        (424, "ModelErrorException", True),
        (408, "ModelTimeoutException", True),
        (400, "ValidationException", False),
        (403, "AccessDeniedException", False),
        (404, "ResourceNotFoundException", False),
    )

    def test_error_classes_for_both_transports(self):
        for transport in ("chat", "converse"):
            for status, error_type, retryable in self.CASES:
                with self.subTest(transport=transport, error_type=error_type):
                    self.server.reply(
                        status,
                        {"message": f"{error_type} happened"},
                        {"x-amzn-ErrorType": f"{error_type}:http://internal.amazon.com/coral/com.amazon.bedrock/",
                         "x-amzn-RequestId": REQUEST_ID},
                    )
                    error = self.raises(self.bedrock(transport=transport))
                    self.assertEqual(error.status_code, status)
                    self.assertEqual(error.retryable, retryable)
                    self.assertIn(error_type, str(error))
                    self.assertIn(f"request id {REQUEST_ID}", str(error))
                    self.assertIn("happened", str(error))

    def test_error_type_falls_back_to_the_body_then_the_status(self):
        self.server.reply(429, {"__type": "com.amazon.coral.validate#ValidationException",
                                "message": "bad input"})
        error = self.raises(self.bedrock(transport="converse"))
        self.assertFalse(error.retryable)
        self.assertIn("ValidationException", str(error))
        for status, retryable in ((424, True), (408, True), (409, True), (401, False)):
            with self.subTest(status=status):
                self.server.reply(status, {"message": "no type"})
                self.assertEqual(self.raises(self.bedrock()).retryable, retryable)

    def test_openai_style_error_bodies_are_understood(self):
        self.server.reply(400, {"error": {"message": "unsupported reasoning_effort",
                                          "type": "invalid_request_error"}})
        error = self.raises(self.bedrock())
        self.assertFalse(error.retryable)
        self.assertIn("unsupported reasoning_effort", str(error))

    def test_retry_after_is_honored(self):
        self.server.reply(429, {"message": "slow"}, {"x-amzn-ErrorType": "ThrottlingException",
                                                     "Retry-After": "5"})
        self.assertEqual(self.raises(self.bedrock(transport="converse")).retry_after_seconds, 5.0)

    def test_redirects_are_refused_for_both_transports(self):
        for transport in ("chat", "converse"):
            for status in (302, 307):
                with self.subTest(transport=transport, status=status):
                    self.server.reply(status, {}, {"Location": f"{self.other.origin}/steal"})
                    error = self.raises(self.sigv4(transport=transport))
                    self.assertFalse(error.retryable)
                    self.assertIn("redirect", str(error))
        self.assertEqual(self.other.requests, [])

    def test_response_size_cap_and_timeout(self):
        self.server.reply(200, raw=b"{" + b" " * 500 + b"}")
        error = self.raises(self.bedrock(transport="converse", max_response_bytes=100))
        self.assertFalse(error.retryable)
        self.assertIn("size limit", str(error))
        self.server.reply(200, _chat_body(), delay=1.5)
        started = time.monotonic()
        error = self.raises(self.bedrock(timeout_seconds=0.3))
        self.assertTrue(error.retryable)
        self.assertLess(time.monotonic() - started, 1.4)

    def test_secrets_never_appear_in_errors(self):
        sigv4_secrets = (SECRET_KEY, SESSION_TOKEN, ACCESS_KEY, quote(SECRET_KEY, safe=""))
        for transport in ("chat", "converse"):
            for provider, secrets in (
                (self.bedrock(transport=transport), (BEARER,)),
                (self.sigv4(transport=transport, aws_session_token=SESSION_TOKEN), sigv4_secrets),
            ):
                with self.subTest(transport=transport, auth=provider.auth):
                    self.server.reply(403, {"message": "echo " + " ".join(secrets)},
                                      {"x-amzn-ErrorType": "AccessDeniedException"})
                    error = self.raises(provider)
                    for secret in secrets:
                        self.assertNotIn(secret, str(error))
                        self.assertNotIn(secret, repr(error))
                    self.assertIn("<redacted>", str(error))

    def test_credentials_unused_by_the_chosen_auth_mode_are_redacted_too(self):
        for transport in ("chat", "converse"):
            with self.subTest(transport=transport):
                provider = self.bedrock(transport=transport, api_key=BEARER,
                                        aws_access_key_id=ACCESS_KEY, aws_secret_access_key=SECRET_KEY)
                self.assertEqual(provider.auth, "bearer")
                self.server.reply(400, {"message": f"echo {SECRET_KEY} {BEARER}"})
                error = self.raises(provider)
                self.assertNotIn(SECRET_KEY, str(error))
                self.assertNotIn(BEARER, str(error))
                self.assertEqual(self.server.requests[-1]["headers"]["authorization"], f"Bearer {BEARER}")


class TestBedrockConfiguration(unittest.TestCase):
    def test_region_validation(self):
        for region in ("us-east-1", "eu-central-1", "ap-southeast-2", "us-gov-west-1"):
            with self.subTest(region=region):
                BedrockProvider(model=KIMI, region=region, api_key=BEARER)
        for region in ("US-EAST-1", "us-east", "useast1", "us-east-1\n", "us-east-12", "",
                       "us_east_1", "x-east-1", "us-east-1.evil.example", None):
            with self.subTest(region=region), self.assertRaisesRegex(ValueError, "region"):
                BedrockProvider(model=KIMI, region=region, api_key=BEARER)

    def test_endpoint_url_allows_http_only_on_loopback(self):
        for url in ("http://127.0.0.1:9", "http://localhost:9", "http://[::1]:9",
                    "https://vpce-1.bedrock-runtime.us-east-1.vpce.amazonaws.com"):
            with self.subTest(url=url):
                provider = BedrockProvider(model=KIMI, region="us-east-1", api_key=BEARER,
                                           endpoint_url=url)
                self.assertTrue(provider.endpoint.startswith(url))
        for url in ("http://example.com", "http://10.0.0.5:8080", "https://h.example/?q=1",
                    "https://user:pw@h.example", "ftp://h.example"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "endpoint_url"):
                BedrockProvider(model=KIMI, region="us-east-1", api_key=BEARER, endpoint_url=url)

    def test_default_endpoints(self):
        chat = BedrockProvider(model=KIMI, region="us-west-2", api_key=BEARER)
        converse = BedrockProvider(model=KIMI, region="us-west-2", api_key=BEARER,
                                   transport="converse")
        self.assertEqual(
            chat.endpoint,
            "https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1/chat/completions",
        )
        self.assertEqual(
            converse.endpoint,
            f"https://bedrock-runtime.us-west-2.amazonaws.com/model/{KIMI}/converse",
        )
        self.assertEqual((chat.timeout_seconds, chat.transport, chat.auth), (300.0, "chat", "bearer"))

    def test_transport_model_and_credential_validation(self):
        with self.assertRaisesRegex(ValueError, "transport"):
            BedrockProvider(model=KIMI, region="us-east-1", api_key=BEARER, transport="invoke")
        with self.assertRaisesRegex(ValueError, "model"):
            BedrockProvider(model="bad model", region="us-east-1", api_key=BEARER)
        with self.assertRaisesRegex(ValueError, "AWS_BEARER_TOKEN_BEDROCK"):
            BedrockProvider(model=KIMI, region="us-east-1")
        with self.assertRaisesRegex(ValueError, "both"):
            BedrockProvider(model=KIMI, region="us-east-1", aws_access_key_id=ACCESS_KEY)
        with self.assertRaisesRegex(ValueError, "api_key"):
            BedrockProvider(model=KIMI, region="us-east-1", api_key="line\nbreak")
        for value in ("high; x", "a" * 70):
            with self.subTest(value=value), self.assertRaises(ValueError):
                BedrockProvider(model=KIMI, region="us-east-1", api_key=BEARER, reasoning_effort=value)
        with self.assertRaises(ValueError):
            BedrockProvider(model=KIMI, region="us-east-1", api_key=BEARER, timeout_seconds=0)

    def test_from_environment_prefers_the_bedrock_api_key(self):
        environment = {"AWS_BEARER_TOKEN_BEDROCK": f" {BEARER}\n", "AWS_ACCESS_KEY_ID": ACCESS_KEY,
                       "AWS_SECRET_ACCESS_KEY": SECRET_KEY, "AWS_REGION": "us-east-2",
                       "AWS_DEFAULT_REGION": "eu-west-1"}
        with mock.patch.dict(os.environ, environment, clear=True):
            provider = BedrockProvider.from_environment(KIMI, reasoning_effort="low", api_key=None)
        self.assertEqual((provider.auth, provider.region, provider.transport), ("bearer", "us-east-2", "chat"))
        self.assertEqual(provider.reasoning_effort, "low")

    def test_from_environment_falls_back_to_sigv4_and_default_region(self):
        environment = {"AWS_ACCESS_KEY_ID": ACCESS_KEY, "AWS_SECRET_ACCESS_KEY": SECRET_KEY,
                       "AWS_SESSION_TOKEN": SESSION_TOKEN, "AWS_DEFAULT_REGION": "eu-west-1"}
        with mock.patch.dict(os.environ, environment, clear=True):
            provider = BedrockProvider.from_environment(KIMI, transport="converse")
            explicit = BedrockProvider.from_environment(KIMI, region="ap-south-1", api_key=BEARER)
        self.assertEqual((provider.auth, provider.region, provider.transport), ("sigv4", "eu-west-1", "converse"))
        self.assertEqual((explicit.auth, explicit.region), ("bearer", "ap-south-1"))

    def test_from_environment_requires_a_region_and_credentials(self):
        with mock.patch.dict(os.environ, {"AWS_BEARER_TOKEN_BEDROCK": BEARER}, clear=True):
            with self.assertRaisesRegex(ValueError, "AWS_REGION"):
                BedrockProvider.from_environment(KIMI)
        with mock.patch.dict(os.environ, {"AWS_REGION": "us-east-1"}, clear=True):
            with self.assertRaisesRegex(ValueError, "AWS_ACCESS_KEY_ID"):
                BedrockProvider.from_environment(KIMI)

    def test_repr_and_str_never_include_credentials(self):
        providers = (
            BedrockProvider(model=KIMI, region="us-east-1", api_key=BEARER),
            BedrockProvider(model=KIMI, region="us-east-1", transport="converse",
                            aws_access_key_id=ACCESS_KEY, aws_secret_access_key=SECRET_KEY,
                            aws_session_token=SESSION_TOKEN),
        )
        for provider in providers:
            for text in (repr(provider), str(provider), repr(provider._signer), repr(provider._chat)):
                for secret in (BEARER, SECRET_KEY, SESSION_TOKEN, ACCESS_KEY):
                    self.assertNotIn(secret, text)
            self.assertIn(KIMI, repr(provider))


if __name__ == "__main__":
    unittest.main()
