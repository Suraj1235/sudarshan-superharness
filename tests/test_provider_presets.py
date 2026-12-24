import dataclasses
import sys
import tempfile
import unittest

from provider_fakes import LocalServer
from providers import (
    PROVIDER_KINDS,
    PROVIDER_PRESETS,
    AnthropicProvider,
    BedrockProvider,
    CommandProvider,
    GeminiProvider,
    OpenAICompatibleProvider,
    ProviderPreset,
    build_provider,
    list_presets,
    resolve_preset,
)

KIMI = "global.moonshotai.kimi-k3.1"
BEDROCK_URL = "https://bedrock-runtime.{region}.amazonaws.com"
EXPECTED = {
    "openai": ("openai-compatible", "https://api.openai.com/v1", "OPENAI_API_KEY"),
    "azure-foundry": ("openai-compatible", None, "AZURE_FOUNDRY_KEY"),
    "openrouter": ("openai-compatible", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "groq": ("openai-compatible", "https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "together": ("openai-compatible", "https://api.together.xyz/v1", "TOGETHER_API_KEY"),
    "deepseek": ("openai-compatible", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"),
    "moonshot": ("openai-compatible", "https://api.moonshot.ai/v1", "MOONSHOT_API_KEY"),
    "ollama": ("openai-compatible", "http://127.0.0.1:11434/v1", None),
    "lmstudio": ("openai-compatible", "http://127.0.0.1:1234/v1", None),
    "vllm": ("openai-compatible", "http://127.0.0.1:8000/v1", None),
    "bedrock": ("bedrock", BEDROCK_URL, "AWS_BEARER_TOKEN_BEDROCK"),
    "bedrock-converse": ("bedrock", BEDROCK_URL, "AWS_BEARER_TOKEN_BEDROCK"),
    "anthropic": ("anthropic", "https://api.anthropic.com", "ANTHROPIC_API_KEY"),
    "gemini": ("gemini", "https://generativelanguage.googleapis.com/v1beta", "GEMINI_API_KEY"),
    "command": ("command", None, None),
}


class TestPresetTable(unittest.TestCase):
    def test_required_presets_have_the_documented_values(self):
        for name, (kind, base_url, key_env) in EXPECTED.items():
            with self.subTest(name=name):
                preset = PROVIDER_PRESETS[name]
                self.assertIsInstance(preset, ProviderPreset)
                self.assertEqual(preset.name, name)
                self.assertEqual((preset.kind, preset.base_url, preset.api_key_env), (kind, base_url, key_env))
                self.assertTrue(preset.description.strip())
                self.assertIsInstance(preset.defaults, dict)

    def test_preset_defaults_and_kinds(self):
        self.assertEqual(PROVIDER_PRESETS["azure-foundry"].defaults, {"json_response": True})
        self.assertEqual(PROVIDER_PRESETS["bedrock"].defaults, {"transport": "chat"})
        self.assertEqual(PROVIDER_PRESETS["bedrock-converse"].defaults, {"transport": "converse"})
        for preset in PROVIDER_PRESETS.values():
            self.assertIn(preset.kind, PROVIDER_KINDS)
        for kind in PROVIDER_KINDS:
            self.assertEqual(PROVIDER_PRESETS[kind].kind, kind)

    def test_presets_are_frozen(self):
        with self.assertRaises(dataclasses.FrozenInstanceError):
            PROVIDER_PRESETS["openai"].base_url = "https://attacker.example/v1"

    def test_list_presets_returns_every_preset_in_display_order(self):
        presets = list_presets()
        self.assertEqual([preset.name for preset in presets], list(PROVIDER_PRESETS))
        presets.clear()
        self.assertEqual(len(list_presets()), len(PROVIDER_PRESETS))

    def test_resolve_preset_is_case_insensitive_and_lists_valid_names(self):
        self.assertIs(resolve_preset(" Bedrock "), PROVIDER_PRESETS["bedrock"])
        with self.assertRaises(ValueError) as raised:
            resolve_preset("bedrok")
        for name in PROVIDER_PRESETS:
            self.assertIn(name, str(raised.exception))
        with self.assertRaises(ValueError):
            resolve_preset(None)


class TestBuildProvider(unittest.TestCase):
    def test_hosted_openai_compatible_presets_use_their_urls(self):
        for name, (kind, base_url, key_env) in EXPECTED.items():
            if kind != "openai-compatible" or base_url is None:
                continue
            with self.subTest(name=name):
                provider = build_provider(name, model="m", api_key="key-value")
                self.assertIsInstance(provider, OpenAICompatibleProvider)
                self.assertEqual(provider.base_url, base_url)
        self.assertEqual(
            build_provider("openai", model="m", api_key="k").max_tokens_field, "max_completion_tokens"
        )
        self.assertEqual(
            build_provider("openai-compatible", model="m", api_key="k").base_url,
            "https://api.openai.com/v1",
        )

    def test_local_presets_need_no_key_and_hosted_ones_do(self):
        for name in ("ollama", "lmstudio", "vllm"):
            with self.subTest(name=name):
                self.assertEqual(build_provider(name, model="m").api_key, "")
        with self.assertRaisesRegex(ValueError, "OPENAI_API_KEY"):
            build_provider("openai", model="m")
        with self.assertRaisesRegex(ValueError, "ANTHROPIC_API_KEY"):
            build_provider("anthropic", model="m")
        loopback = build_provider("openai", model="m", base_url="http://127.0.0.1:9/v1")
        self.assertEqual(loopback.base_url, "http://127.0.0.1:9/v1")

    def test_azure_foundry_requires_base_url_and_defaults_to_json_mode(self):
        with self.assertRaisesRegex(ValueError, "base_url"):
            build_provider("azure-foundry", model="m", api_key="k")
        url = "https://YOUR_RESOURCE.services.ai.azure.com/models"
        provider = build_provider(
            "azure-foundry", model="m", api_key="k", base_url=url, api_version="2024-05-01-preview"
        )
        self.assertTrue(provider.json_response)
        self.assertEqual(provider.endpoint, f"{url}/chat/completions?api-version=2024-05-01-preview")
        plain = build_provider("azure-foundry", model="m", api_key="k", base_url=url, json_response=False)
        self.assertFalse(plain.json_response)

    def test_openai_compatible_options_reach_the_adapter(self):
        provider = build_provider(
            "openrouter", model="m", api_key="k", reasoning_effort="high", service_tier="flex",
            extra_body={"top_k": 3}, extra_headers={"X-Title": "Sudarshan"}, omit_temperature=True,
            max_tokens_field="max_completion_tokens", timeout_seconds=5, json_response=True,
            max_response_bytes=1000,
        )
        self.assertEqual((provider.reasoning_effort, provider.service_tier), ("high", "flex"))
        self.assertEqual(provider.extra_body, {"top_k": 3})
        self.assertEqual(provider.extra_headers, {"X-Title": "Sudarshan"})
        self.assertTrue(provider.omit_temperature and provider.json_response)
        self.assertEqual((provider.max_tokens_field, provider.timeout_seconds), ("max_completion_tokens", 5.0))
        self.assertEqual(provider.max_response_bytes, 1000)

    def test_unknown_unsupported_and_invalid_options_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "unknown provider option.*temprature.*accepted options"):
            build_provider("openai", model="m", api_key="k", temprature=0.2)
        with self.assertRaisesRegex(ValueError, "does not support.*json_response"):
            build_provider("anthropic", model="m", api_key="k", json_response=True)
        with self.assertRaisesRegex(ValueError, "does not support.*extra_headers"):
            build_provider("bedrock", model=KIMI, api_key="k", region="us-east-1", extra_headers={})
        with self.assertRaisesRegex(ValueError, "region"):
            build_provider("openai", model="m", api_key="k", region="us-east-1")
        with self.assertRaisesRegex(ValueError, "max_tokens_field"):
            build_provider("openai", model="m", api_key="k", max_tokens_field="bad")
        with self.assertRaisesRegex(ValueError, "model"):
            build_provider("openai", model=" ", api_key="k")
        with self.assertRaisesRegex(ValueError, "valid presets"):
            build_provider("not-a-provider", model="m")

    def test_none_options_are_ignored(self):
        provider = build_provider(
            "anthropic", model="claude", api_key="k", json_response=None, reasoning_effort=None,
            transport=None, timeout_seconds=None, region=None,
        )
        self.assertIsInstance(provider, AnthropicProvider)
        self.assertEqual(provider.timeout_seconds, 120.0)

    def test_bedrock_presets(self):
        chat = build_provider("bedrock", model=KIMI, api_key="k", region="us-east-1",
                              reasoning_effort="max", service_tier="flex")
        self.assertIsInstance(chat, BedrockProvider)
        self.assertEqual((chat.transport, chat.auth, chat.endpoint_url), ("chat", "bearer", None))
        self.assertEqual(chat.endpoint, "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/chat/completions")
        self.assertEqual((chat.reasoning_effort, chat.service_tier), ("max", "flex"))
        converse = build_provider("bedrock-converse", model=KIMI, region="eu-west-1",
                                  aws_access_key_id="AKIDEXAMPLE", aws_secret_access_key="example-secret")
        self.assertEqual((converse.transport, converse.auth), ("converse", "sigv4"))
        switched = build_provider("bedrock-converse", model=KIMI, api_key="k", region="us-east-1",
                                  transport="chat")
        self.assertEqual(switched.transport, "chat")
        vpc = build_provider("bedrock", model=KIMI, api_key="k", region="us-east-1",
                             base_url="https://vpce-1.bedrock-runtime.{region}.vpce.amazonaws.com")
        self.assertEqual(
            vpc.endpoint,
            "https://vpce-1.bedrock-runtime.us-east-1.vpce.amazonaws.com/openai/v1/chat/completions",
        )
        with self.assertRaisesRegex(ValueError, "region"):
            build_provider("bedrock", model=KIMI, api_key="k")
        with self.assertRaisesRegex(ValueError, "AWS_BEARER_TOKEN_BEDROCK"):
            build_provider("bedrock", model=KIMI, region="us-east-1")

    def test_command_and_native_presets(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            bridge = build_provider("command", model="m", command=[sys.executable, "-V"], cwd=temp_dir,
                                    timeout_seconds=5)
            self.assertIsInstance(bridge, CommandProvider)
            self.assertEqual(bridge.timeout_seconds, 5.0)
        with self.assertRaisesRegex(ValueError, "command"):
            build_provider("command", model="m")
        with self.assertRaisesRegex(ValueError, "api_key or base_url"):
            build_provider("command", model="m", command=[sys.executable], api_key="k")
        anthropic = build_provider("anthropic", model="claude", api_key="k", anthropic_version="2023-06-01")
        self.assertEqual(anthropic.base_url, "https://api.anthropic.com")
        gemini = build_provider("gemini", model="models/gemini-x", api_key="k", default_max_output_tokens=100)
        self.assertIsInstance(gemini, GeminiProvider)
        self.assertEqual((gemini.model, gemini.default_max_output_tokens), ("gemini-x", 100))


class TestBuildProviderEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = LocalServer()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()

    def setUp(self):
        self.server.reset()

    def test_local_preset_calls_the_server_without_credentials(self):
        self.server.reply(200, {"choices": [{"message": {"content": '{"action":"finish"}'},
                                             "finish_reason": "stop"}],
                                "usage": {"prompt_tokens": 3, "completion_tokens": 2}})
        provider = build_provider("vllm", model="local-model", base_url=f"{self.server.origin}/v1")
        response = provider.complete([{"role": "user", "content": "hi"}])
        request = self.server.requests[0]
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertNotIn("authorization", request["headers"])
        self.assertEqual((response.input_tokens, response.output_tokens), (3, 2))

    def test_bedrock_presets_reach_both_transports(self):
        self.server.reply(200, {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]})
        self.server.reply(200, {"output": {"message": {"content": [{"text": "{}"}]}},
                                "stopReason": "end_turn", "usage": {"inputTokens": 1, "outputTokens": 1}})
        for name in ("bedrock", "bedrock-converse"):
            build_provider(name, model=KIMI, api_key="k", region="us-east-1",
                           base_url=self.server.origin, reasoning_effort="high").complete(
                [{"role": "user", "content": "hi"}]
            )
        chat, converse = self.server.requests
        self.assertEqual(chat["path"], "/openai/v1/chat/completions")
        self.assertEqual(chat["body"]["reasoning_effort"], "high")
        self.assertEqual(converse["path"], f"/model/{KIMI}/converse")
        self.assertEqual(converse["body"]["additionalModelRequestFields"], {"reasoning_effort": "high"})


if __name__ == "__main__":
    unittest.main()
