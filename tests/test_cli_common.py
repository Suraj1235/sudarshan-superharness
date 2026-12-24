"""Unit tests for cli_common: flags, profiles, provider specs, keys, pricing, ledger, connectors."""

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures"))

import cli_common  # noqa: E402
from cli_support import chat_reply, isolated_environment, PLAN_ACTION  # noqa: E402
from provider_fakes import LocalServer  # noqa: E402
from providers import BedrockProvider, CommandProvider, OpenAICompatibleProvider  # noqa: E402
from sudarshan_cli import build_parser  # noqa: E402


MESSAGES = [{"role": "system", "content": "rules"}, {"role": "user", "content": "state"}]


def build_args(*extra):
    return build_parser().parse_args(["build", "--idea", "x", "--workspace", "w", *extra])


def resume_args(*extra):
    return build_parser().parse_args(["resume", "--workspace", "w", *extra])


class ArgumentGroupTests(unittest.TestCase):
    def test_groups_appear_in_help_and_resume_defaults_are_unset(self):
        parser = argparse.ArgumentParser(prog="factory")
        cli_common.add_provider_arguments(parser, resume=True)
        cli_common.add_budget_arguments(parser, resume=True)
        cli_common.add_runtime_arguments(parser, resume=True)
        cli_common.add_connector_arguments(parser, resume=True)
        cli_common.add_output_arguments(parser)
        text = parser.format_help()
        for title in ("provider options", "budget and pricing options", "runtime options", "connector options", "output options"):
            self.assertIn(title, text)
        self.assertNotIn("--model", text)  # a resumed build keeps its model
        args = parser.parse_args([])
        for name in ("max_steps", "max_output_per_call", "retry_initial", "command_timeout", "json_response",
                     "legacy_projection", "web_fetch", "retry_forever", "preset", "provider", "max_cost"):
            self.assertIsNone(getattr(args, name), name)
        args = parser.parse_args(["--no-web-fetch", "--no-json-response", "--no-legacy-projection"])
        self.assertIs(args.web_fetch, False)
        self.assertIs(args.json_response, False)
        self.assertIs(args.legacy_projection, False)

    def test_build_defaults_and_value_types(self):
        args = build_args()
        self.assertEqual((args.max_steps, args.max_output_per_call, args.command_timeout), (200, 8192, 300.0))
        self.assertIsNone(args.json_response)  # store-true flags are None when off
        self.assertIsNone(args.input_price)
        args = build_args("--max-runtime", "90m", "--notify-summary-interval", "2h", "--max-new-steps", "0")
        self.assertEqual(args.max_runtime, 5400.0)
        self.assertEqual(args.notify_summary_interval, 7200.0)
        self.assertEqual(args.max_new_steps, 0)
        for bad in (["--max-cost", "-1"], ["--max-runtime", "soon"], ["--max-steps", "0"], ["--input-price", "nan"]):
            with self.subTest(bad=bad), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                build_args(*bad)

    def test_rejected_secret_like_values_are_not_echoed(self):
        secret = "sk-live" + "Q" * 24
        for flags in (["--api-key-env", secret], ["--header", f"Authorization=Bearer {secret}"], ["--pass-env", secret]):
            stderr = io.StringIO()
            with self.subTest(flags=flags[0]), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                build_args(*flags)
            self.assertEqual(raised.exception.code, 2)
            self.assertNotIn(secret, stderr.getvalue())
            self.assertIn(flags[0], stderr.getvalue())


class ProviderSpecTests(unittest.TestCase):
    def test_openai_compatible_default_and_scoped_base_url_environment(self):
        with isolated_environment(SUDARSHAN_BASE_URL="https://gateway.example/v1"):
            spec = cli_common.provider_spec_from_args(build_args(), "m-1")
            self.assertEqual(spec, {
                "kind": "openai-compatible", "model": "m-1", "api_key_env": "SUDARSHAN_API_KEY",
                "base_url": "https://gateway.example/v1", "region": None, "options": {},
            })
            # SUDARSHAN_BASE_URL never redirects other presets or kinds.
            self.assertEqual(cli_common.provider_spec_from_args(build_args("--preset", "openai"), "m")["base_url"],
                             "https://api.openai.com/v1")
            anthropic = cli_common.provider_spec_from_args(build_args("--provider", "anthropic"), "m")
            self.assertEqual(anthropic["base_url"], "https://api.anthropic.com")
            self.assertEqual(anthropic["api_key_env"], "ANTHROPIC_API_KEY")
            explicit = cli_common.provider_spec_from_args(build_args("--base-url", "http://127.0.0.1:9/v1"), "m")
            self.assertEqual(explicit["base_url"], "http://127.0.0.1:9/v1")

    def test_options_pass_through_and_are_json_serializable(self):
        with isolated_environment():
            spec = cli_common.provider_spec_from_args(
                build_args("--preset", "openrouter", "--api-key-env", "MY_ROUTER_KEY", "--reasoning-effort", "high",
                           "--service-tier", "flex", "--api-version", "2025-01-01", "--provider-timeout", "45",
                           "--json-response", "--header", "X-Org=ORG_ID", "--header", "X-Team=TEAM_ID"),
                "router/model",
            )
        self.assertEqual(spec["kind"], "openrouter")
        self.assertEqual(spec["api_key_env"], "MY_ROUTER_KEY")
        self.assertEqual(spec["options"], {
            "timeout_seconds": 45.0, "api_version": "2025-01-01", "reasoning_effort": "high", "service_tier": "flex",
            "json_response": True, "extra_header_envs": {"X-Org": "ORG_ID", "X-Team": "TEAM_ID"},
        })
        json.dumps(spec)

    def test_bedrock_region_order_and_validation(self):
        with isolated_environment(AWS_REGION="eu-west-1", AWS_DEFAULT_REGION="ap-south-1"):
            self.assertEqual(cli_common.provider_spec_from_args(build_args("--preset", "bedrock", "--region", "us-east-1"), "m")["region"], "us-east-1")
            spec = cli_common.provider_spec_from_args(build_args("--preset", "bedrock"), "m")
            self.assertEqual(spec["region"], "eu-west-1")
            self.assertEqual(spec["api_key_env"], "AWS_BEARER_TOKEN_BEDROCK")
            self.assertIsNone(spec["base_url"])
        with isolated_environment(AWS_DEFAULT_REGION="ap-south-1"):
            self.assertEqual(cli_common.provider_spec_from_args(build_args("--provider", "bedrock"), "m")["region"], "ap-south-1")
        with isolated_environment():
            spec = cli_common.provider_spec_from_args(build_args("--preset", "bedrock"), "m")
            self.assertIsNone(spec["region"])
            with self.assertRaisesRegex(ValueError, "needs a region"):
                cli_common.provider_from_spec(spec, api_key="k")
            with self.assertRaisesRegex(ValueError, "only to Bedrock"):
                cli_common.provider_spec_from_args(build_args("--preset", "openai", "--region", "us-east-1"), "m")

    def test_command_and_invalid_combinations(self):
        with isolated_environment():
            spec = cli_common.provider_spec_from_args(
                build_args("--provider", "command", "--provider-command-json", '["python", "b.py"]', "--provider-command-cwd", "."),
                "m",
            )
            self.assertEqual(spec["options"]["command"], ["python", "b.py"])
            self.assertEqual(spec["options"]["cwd"], os.path.abspath("."))
            self.assertIsNone(spec["api_key_env"])
            self.assertIsInstance(cli_common.provider_from_spec(spec), CommandProvider)
            cases = [
                (build_args("--provider", "command"), "needs --provider-command-json"),
                (build_args("--provider", "command", "--provider-command-json", "[]"), "non-empty JSON array"),
                (build_args("--provider", "command", "--provider-command-json", '["p"]', "--api-key-env", "K"), "takes no API key"),
                (build_args("--provider-command-json", '["p"]'), "needs --provider command"),
                (build_args("--preset", "azure-foundry"), "needs --base-url"),
                (build_args("--preset", "nope"), "unknown provider preset"),
            ]
            for args, message in cases:
                with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                    cli_common.provider_spec_from_args(args, "m")
            with self.assertRaisesRegex(ValueError, "model is required"):
                cli_common.provider_spec_from_args(build_args(), " ")

    def test_missing_keys_are_actionable_and_loopback_needs_none(self):
        with isolated_environment():
            remote = cli_common.provider_spec_from_args(build_args("--preset", "openai", "--api-key-env", "TEAM_OPENAI_KEY"), "m")
            with self.assertRaisesRegex(ValueError, "TEAM_OPENAI_KEY or pass --api-key-file"):
                cli_common.provider_from_spec(remote, api_key=None)
            local = cli_common.provider_spec_from_args(build_args("--base-url", "http://127.0.0.1:5/v1"), "m")
            self.assertIsInstance(cli_common.provider_from_spec(local), OpenAICompatibleProvider)
            ollama = cli_common.provider_spec_from_args(build_args("--preset", "ollama"), "llama")
            self.assertIsNone(ollama["api_key_env"])
            self.assertIsInstance(cli_common.provider_from_spec(ollama), OpenAICompatibleProvider)
            anthropic = cli_common.provider_spec_from_args(build_args("--provider", "anthropic", "--base-url", "http://127.0.0.1:5"), "m")
            with self.assertRaisesRegex(ValueError, "ANTHROPIC_API_KEY"):
                cli_common.provider_from_spec(anthropic)

    def test_spec_with_credentials_is_refused(self):
        for option in ("api_key", "aws_secret_access_key", "extra_headers"):
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, "must not contain credentials"):
                cli_common.provider_from_spec({"kind": "openai", "model": "m", "options": {option: "x"}}, api_key="k")


class HeaderAndKeyTests(unittest.TestCase):
    def test_header_values_come_from_the_environment(self):
        spec = cli_common.provider_spec_from_args(build_args("--base-url", "http://127.0.0.1:5/v1", "--header", "X-Org=ORG_HEADER_VALUE"), "m")
        self.assertEqual(spec["options"]["extra_header_envs"], {"X-Org": "ORG_HEADER_VALUE"})
        with isolated_environment(ORG_HEADER_VALUE="org-1234"):
            provider = cli_common.provider_from_spec(spec)
            self.assertEqual(provider.extra_headers, {"X-Org": "org-1234"})
            self.assertIn("ORG_HEADER_VALUE", cli_common.secret_env_names(spec))
        with isolated_environment():
            with self.assertRaisesRegex(ValueError, "X-Org reads environment variable ORG_HEADER_VALUE, which is not set"):
                cli_common.provider_from_spec(spec)
        with self.assertRaisesRegex(ValueError, "more than once"):
            cli_common.provider_spec_from_args(build_args("--header", "X-A=ONE", "--header", "x-a=TWO"), "m")

    def test_api_key_file_is_read_once_and_stripped(self):
        with tempfile.TemporaryDirectory() as temp, isolated_environment(SUDARSHAN_API_KEY="from-env"):
            path = os.path.join(temp, "provider-key.txt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("  file-key-123  \n")
            if os.name == "posix":
                os.chmod(path, 0o600)
            args = build_args("--api-key-file", path)
            spec = cli_common.provider_spec_from_args(args, "m")
            self.assertEqual(cli_common.resolve_api_key(args, spec), "file-key-123")
            self.assertNotIn("api_key_file", json.dumps(spec))
            self.assertEqual(cli_common.resolve_api_key(build_args(), spec), "from-env")
            empty = os.path.join(temp, "empty.txt")
            open(empty, "w").close()
            with self.assertRaisesRegex(ValueError, "empty"):
                cli_common.resolve_api_key(build_args("--api-key-file", empty), spec)
            with self.assertRaisesRegex(ValueError, "not found"):
                cli_common.resolve_api_key(build_args("--api-key-file", os.path.join(temp, "missing")), spec)

    @unittest.skipUnless(os.name == "posix", "file modes are POSIX")
    def test_api_key_file_readable_by_others_warns(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "provider-key.txt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("file-key-123\n")
            os.chmod(path, 0o644)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(cli_common._read_key_file(path), "file-key-123")
            self.assertIn("chmod 600", stderr.getvalue())
            self.assertNotIn("file-key-123", stderr.getvalue())

    def test_secret_env_names_cover_keys_bedrock_and_headers(self):
        bedrock = {"kind": "bedrock", "model": "m", "api_key_env": "MY_BEDROCK_KEY", "options": {"extra_header_envs": {"X": "HEADER_ENV"}}}
        names = cli_common.secret_env_names(bedrock)
        for name in ("MY_BEDROCK_KEY", "AWS_BEARER_TOKEN_BEDROCK", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "HEADER_ENV"):
            self.assertIn(name, names)
        self.assertEqual(cli_common.secret_env_names({"kind": "openai", "model": "m", "api_key_env": "TEAM_KEY"}), ("TEAM_KEY", "OPENAI_API_KEY"))
        self.assertEqual(cli_common.secret_env_names({"kind": "command", "model": "m", "api_key_env": None}), ())


class BedrockEndpointTests(unittest.TestCase):
    def setUp(self):
        self.server = LocalServer()
        self.addCleanup(self.server.close)

    def spec(self, *extra):
        with isolated_environment():
            return cli_common.provider_spec_from_args(
                build_args("--preset", "bedrock", "--region", "us-east-1", "--base-url", self.server.origin, *extra),
                "global.moonshotai.kimi-k3.1",
            )

    def test_bearer_key_uses_the_chat_transport(self):
        self.server.reply(200, chat_reply(PLAN_ACTION, prompt=120, completion=30, cached=100))
        provider = cli_common.provider_from_spec(self.spec("--reasoning-effort", "high", "--service-tier", "flex"), api_key="bearer-test-key")
        self.assertIsInstance(provider, BedrockProvider)
        self.assertEqual(provider.auth, "bearer")
        response = provider.complete(MESSAGES, max_output_tokens=64)
        self.assertEqual(json.loads(response.text)["action"], "set_plan")
        self.assertEqual(response.cached_input_tokens, 100)
        (request,) = self.server.requests
        self.assertEqual(request["path"], "/openai/v1/chat/completions")
        self.assertEqual(request["headers"]["authorization"], "Bearer bearer-test-key")
        self.assertEqual(request["body"]["reasoning_effort"], "high")
        self.assertEqual(request["body"]["service_tier"], "flex")
        self.assertEqual(request["body"]["model"], "global.moonshotai.kimi-k3.1")

    def test_without_a_bearer_key_sigv4_comes_from_aws_variables(self):
        self.server.reply(200, chat_reply(PLAN_ACTION))
        with isolated_environment(AWS_ACCESS_KEY_ID="AKIDEXAMPLE", AWS_SECRET_ACCESS_KEY="example-secret-value", AWS_SESSION_TOKEN="session-token-1"):
            provider = cli_common.provider_from_spec(self.spec(), api_key=None)
            self.assertEqual(provider.auth, "sigv4")
            provider.complete(MESSAGES)
        headers = self.server.requests[0]["headers"]
        self.assertTrue(headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/"))
        self.assertIn("/us-east-1/bedrock/aws4_request", headers["authorization"])
        self.assertEqual(headers["x-amz-security-token"], "session-token-1")

    def test_converse_preset_and_missing_credentials(self):
        self.server.reply(200, {"output": {"message": {"content": [{"text": json.dumps(PLAN_ACTION)}]}},
                                "usage": {"inputTokens": 10, "outputTokens": 4}, "stopReason": "end_turn"})
        with isolated_environment():
            spec = cli_common.provider_spec_from_args(
                build_args("--preset", "bedrock-converse", "--region", "us-west-2", "--base-url", self.server.origin), "global.moonshotai.kimi-k3"
            )
        provider = cli_common.provider_from_spec(spec, api_key="bearer-test-key")
        self.assertEqual(provider.transport, "converse")
        provider.complete(MESSAGES)
        self.assertEqual(self.server.requests[0]["path"], "/model/global.moonshotai.kimi-k3/converse")
        with isolated_environment():
            with self.assertRaisesRegex(ValueError, "set AWS_BEARER_TOKEN_BEDROCK .* or set AWS_ACCESS_KEY_ID"):
                cli_common.provider_from_spec(spec, api_key=None)
            with self.assertRaisesRegex(ValueError, "does not support"):
                cli_common.provider_from_spec(dict(spec, options={"json_response": True}), api_key=None)


class PricingLedgerTests(unittest.TestCase):
    def test_explicit_prices_win_and_known_models_are_looked_up(self):
        spec = {"kind": "bedrock", "model": "global.moonshotai.kimi-k3.1", "options": {}}
        pricing = cli_common.pricing_from_args(build_args(), spec)
        self.assertEqual((pricing.input_per_million, pricing.output_per_million), (Decimal("4.00"), Decimal("20.00")))
        self.assertEqual(pricing.cache_read_per_million, Decimal("0.20"))
        flex = cli_common.pricing_from_args(build_args(), dict(spec, options={"service_tier": "flex"}))
        self.assertEqual(flex.input_per_million, Decimal("2.0000"))
        explicit = cli_common.pricing_from_args(build_args("--input-price", "1", "--output-price", "2", "--price-cache-read", "0.1"), spec)
        self.assertEqual((explicit.input_per_million, explicit.output_per_million, explicit.cache_read_per_million),
                         (Decimal("1.0"), Decimal("2.0"), Decimal("0.1")))
        self.assertIsNone(cli_common.pricing_from_args(build_args(), {"kind": "openai", "model": "gpt-x", "options": {}}))
        self.assertIsNone(cli_common.pricing_from_args(build_args(), {"kind": "command", "model": "global.moonshotai.kimi-k3.1", "options": {}}))
        with self.assertRaisesRegex(ValueError, "need --input-price"):
            cli_common.pricing_from_args(build_args("--price-cache-write", "1"), {"kind": "openai", "model": "x", "options": {}})

    def test_ledger_is_created_with_its_cap_and_the_cap_is_protected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "nested", "ledger.json")
            self.assertIsNone(cli_common.ledger_from_args(build_args()))
            with self.assertRaisesRegex(ValueError, "--ledger-cap needs --ledger"):
                cli_common.ledger_from_args(build_args("--ledger-cap", "5"))
            ledger = cli_common.ledger_from_args(build_args("--ledger", path, "--ledger-cap", "5"))
            self.assertEqual(ledger.summary()["cap_usd"], 5.0)
            self.assertEqual(cli_common.ledger_from_args(build_args("--ledger", path)).summary()["cap_usd"], 5.0)
            with self.assertRaisesRegex(ValueError, "pass --raise-ledger-cap"):
                cli_common.ledger_from_args(build_args("--ledger", path, "--ledger-cap", "9"))
            raised = cli_common.ledger_from_args(build_args("--ledger", path, "--ledger-cap", "9", "--raise-ledger-cap"))
            self.assertEqual(raised.summary()["cap_usd"], 9.0)


class ConnectorTests(unittest.TestCase):
    def test_notifier_is_built_from_flags_or_environment_shortcuts(self):
        with isolated_environment():
            self.assertIsNone(cli_common.notifier_from_args(build_args(), "w"))
        with isolated_environment(SUDARSHAN_NOTIFY_NTFY_URL="https://ntfy.example/topic-abc"):
            self.assertEqual(cli_common.notifier_from_args(build_args(), "w").sink_names, ["ntfy"])
        with isolated_environment(TEAM_SLACK_URL="https://hooks.slack.example/T000/B000"):
            notifier = cli_common.notifier_from_args(
                build_args("--notify-slack-env", "TEAM_SLACK_URL", "--notify-events", "COMPLETED, FAILED", "--notify-summary-interval", "1h"), "w"
            )
            self.assertEqual(notifier.sink_names, ["slack"])
            self.assertEqual(notifier.events, frozenset({"COMPLETED", "FAILED"}))
            self.assertEqual(notifier.summary_interval_seconds, 3600.0)
        with isolated_environment():
            with self.assertRaisesRegex(ValueError, "TEAM_SLACK_URL"):
                cli_common.notifier_from_args(build_args("--notify-slack-env", "TEAM_SLACK_URL"), "w")

    def test_email_flags_map_to_the_notifier_email_block(self):
        args = build_args("--notify-email-to", "a@example.com", "--notify-email-to", "b@example.com", "--notify-email-from",
                          "builds@example.com", "--notify-smtp-host", "smtp.example.com", "--notify-smtp-port", "2525",
                          "--notify-smtp-username-env", "SMTP_USER", "--notify-smtp-password-env", "SMTP_PASS")
        config = cli_common._notify_config(args)
        self.assertEqual(config["email"], {"smtp_host": "smtp.example.com", "smtp_port": 2525, "username_env": "SMTP_USER",
                                           "password_env": "SMTP_PASS", "from": "builds@example.com",
                                           "to": ["a@example.com", "b@example.com"]})
        with isolated_environment(SMTP_USER="u", SMTP_PASS="p"):
            self.assertEqual(cli_common.notifier_from_args(args, "w").sink_names, ["email"])
        names = cli_common._notify_env_names(config)
        self.assertIn("SMTP_PASS", names)
        self.assertIn("SUDARSHAN_NOTIFY_SLACK_WEBHOOK", names)
        with self.assertRaisesRegex(ValueError, "starttls"):
            cli_common.notifier_from_args(build_args("--notify-email-to", "a@example.com", "--notify-email-from", "b@example.com",
                                                     "--notify-smtp-host", "smtp.example.com", "--no-notify-smtp-starttls"), "w")

    def test_web_tools(self):
        self.assertEqual(cli_common.tools_from_args(build_args()), {})
        self.assertEqual(sorted(cli_common.tools_from_args(build_args("--web-fetch"))), ["fetch_url"])
        tools = cli_common.tools_from_args(build_args("--web-search", "http://127.0.0.1:8888", "--web-fetch"))
        self.assertEqual(sorted(tools), ["fetch_url", "search_web"])
        self.assertEqual(sorted(cli_common.tools_from_args(build_args("--web-search", "http://127.0.0.1:8888"))), ["search_web"])
        with self.assertRaisesRegex(ValueError, "--web-search"):
            cli_common.tools_from_args(build_args("--web-search", "ftp://example.com"))


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = isolated_environment(SUDARSHAN_CONFIG_DIR=self.temp.name)
        self.env.__enter__()
        self.addCleanup(self.env.__exit__, None, None, None)

    def test_profile_location_order(self):
        self.assertEqual(cli_common._profiles_path(), os.path.join(self.temp.name, "profiles.json"))
        os.environ.pop("SUDARSHAN_CONFIG_DIR")
        os.environ["XDG_CONFIG_HOME"] = os.path.join(self.temp.name, "xdg")
        self.assertEqual(cli_common._profiles_path(), os.path.join(self.temp.name, "xdg", "sudarshan", "profiles.json"))
        os.environ.pop("XDG_CONFIG_HOME")
        with mock.patch.object(cli_common.os, "name", "nt"), mock.patch.dict(os.environ, {"APPDATA": os.path.join(self.temp.name, "roaming")}):
            self.assertEqual(cli_common._config_dir(), os.path.join(self.temp.name, "roaming", "sudarshan"))
        if os.name == "posix":
            self.assertEqual(cli_common._config_dir(), os.path.join(os.path.expanduser("~"), ".config", "sudarshan"))

    def test_write_load_and_apply_fill_only_unset_flags(self):
        self.assertEqual(cli_common.load_profile(None), {})
        with self.assertRaisesRegex(ValueError, "no profiles found .* sudarshan init --name work"):
            cli_common.load_profile("work")
        path = cli_common._save_profile("work", {
            "preset": "bedrock", "model": "global.moonshotai.kimi-k3.1", "region": "us-east-1",
            "api_key_env": "AWS_BEARER_TOKEN_BEDROCK", "max_cost": 25, "ledger": "/ledgers/main.json",
            "reasoning_effort": "high", "service_tier": "flex", "web_search": "http://127.0.0.1:8888",
        })
        with open(path, encoding="utf-8") as handle:
            stored = json.load(handle)
        self.assertEqual(stored["schema_version"], 1)
        self.assertEqual(stored["profiles"]["work"]["max_cost"], 25.0)
        profile = cli_common.load_profile("work")
        args = build_args("--max-cost", "3")
        cli_common.apply_profile(args, profile)
        self.assertEqual((args.preset, args.model, args.region, args.reasoning_effort), ("bedrock", "global.moonshotai.kimi-k3.1", "us-east-1", "high"))
        self.assertEqual(args.max_cost, 3.0)  # the command line wins
        self.assertEqual((args.ledger, args.web_search, args.service_tier), ("/ledgers/main.json", "http://127.0.0.1:8888", "flex"))
        with self.assertRaisesRegex(ValueError, "available: work"):
            cli_common.load_profile("other")

    def test_another_preset_on_the_command_line_skips_provider_specific_values(self):
        profile = {"preset": "bedrock", "model": "kimi", "region": "us-east-1", "api_key_env": "AWS_BEARER_TOKEN_BEDROCK",
                   "max_cost": 10.0, "ledger": "/l.json", "input_price": 1.0}
        args = build_args("--preset", "openai")
        cli_common.apply_profile(args, profile)
        self.assertEqual(args.preset, "openai")
        self.assertIsNone(args.model)
        self.assertIsNone(args.region)
        self.assertIsNone(args.api_key_env)
        self.assertIsNone(args.input_price)
        self.assertEqual((args.max_cost, args.ledger), (10.0, "/l.json"))
        args = build_args("--provider", "bedrock")  # the same preset keeps everything
        cli_common.apply_profile(args, profile)
        self.assertEqual((args.model, args.region, args.input_price), ("kimi", "us-east-1", 1.0))
        args = build_args("--model", "another-model")  # prices belong to the profile's model
        cli_common.apply_profile(args, profile)
        self.assertEqual((args.model, args.region, args.input_price), ("another-model", "us-east-1", None))
        resumed = resume_args()
        cli_common.apply_profile(resumed, profile)
        self.assertFalse(hasattr(resumed, "model"))
        self.assertEqual(resumed.preset, "bedrock")

    def test_profiles_refuse_secrets_and_unknown_keys(self):
        for key, message in (("api_key", "must not hold secrets"), ("aws_secret_access_key", "must not hold secrets"),
                             ("modle", "unknown key 'modle'")):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, message):
                cli_common._save_profile("p", {"preset": "openai", "model": "m", key: "value"})
        for bad in ({"preset": "nope"}, {"max_cost": -1}, {"api_key_env": "not a name"}, {"model": ""}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cli_common._save_profile("p", bad)
        with self.assertRaisesRegex(ValueError, "profile names"):
            cli_common._save_profile("../escape", {"preset": "openai"})
        with open(cli_common._profiles_path(), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with self.assertRaisesRegex(ValueError, "cannot read profiles file"):
            cli_common.load_profile("p")


if __name__ == "__main__":
    unittest.main()
