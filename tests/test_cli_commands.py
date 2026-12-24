"""Command-level tests: parser coverage, help, init, doctor, providers, budget, estimate,
status, logs, watch, dashboard, mcp, and the optional factory command hook."""

import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import types
import unittest
import urllib.request
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures"))

import cli_common  # noqa: E402
import sudarshan_cli  # noqa: E402
from cli_support import (  # noqa: E402
    CLI,
    FakeTTY,
    ROOT,
    clean_env,
    command_build_args,
    isolated_environment,
    run_cli,
    run_main,
)
from provider_fakes import LocalServer  # noqa: E402


COMMANDS = ("init", "doctor", "providers", "estimate", "build", "resume", "input", "reopen", "stop",
            "status", "watch", "logs", "budget", "dashboard", "mcp")

_SAMPLES = {
    "_non_negative_float": "1.5",
    "_positive_float": "2.5",
    "_integer": "3",
    "_non_negative_int": "3",
    "_positive_int": "3",
    "_port": "2525",
    "_port_or_zero": "8765",
    "_duration": "2h",
    "_env_name": "SAMPLE_ENV",
    "_header_spec": "X-Sample=SAMPLE_ENV",
    "_profile_name_arg": "sample",
}


def _subparsers(parser):
    return next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))


def _sample_argv(parser):
    """One argv that uses every option of ``parser`` (first member of each exclusive group)."""
    skipped = set()
    for group in parser._mutually_exclusive_groups:
        skipped.update(id(action) for action in group._group_actions[1:])
    argv, expected = [], []
    for action in parser._actions:
        if not action.option_strings or isinstance(action, (argparse._HelpAction, argparse._VersionAction)):
            continue
        if id(action) in skipped:
            continue
        option = action.option_strings[0]
        if action.nargs == 0:
            argv.append(option)
        elif action.choices:
            argv += [option, list(action.choices)[0]]
        else:
            name = getattr(action.type, "__name__", "")
            value = _SAMPLES.get(name, "sample-value")
            if action.dest in {"verify_command_json", "provider_command_json"}:
                value = '["python", "-m", "pytest"]'
            argv.append(f"{option}={value}")
        expected.append(action.dest)
    return argv, expected


class ParserCoverageTests(unittest.TestCase):
    def test_every_command_and_every_flag_parses(self):
        parser = sudarshan_cli.build_parser()
        subparsers = _subparsers(parser)
        self.assertEqual(sorted(subparsers.choices), sorted(COMMANDS))
        for name in COMMANDS:
            with self.subTest(command=name):
                argv, dests = _sample_argv(subparsers.choices[name])
                args = parser.parse_args([name, *argv])
                self.assertEqual(args.command, name)
                for dest in dests:
                    self.assertIsNotNone(getattr(args, dest), dest)
                self.assertTrue(callable(args.handler))

    def test_flags_used_by_the_mcp_server_keep_working(self):
        parser = sudarshan_cli.build_parser()
        build = parser.parse_args([
            "build", "--workspace=/w", "--idea=-leading dash idea", "--model=global.moonshotai.kimi-k3.1",
            "--provider=openai-compatible", "--base-url=http://127.0.0.1:11434/v1", "--api-key-env=OPENAI_API_KEY",
            "--max-cost=2.5", "--input-price=4", "--output-price=20.0", "--max-steps=60",
            '--verify-command-json=["python", "-m", "pytest", "-q"]', "--allow-host-commands", "--yes", "--json",
        ])
        self.assertEqual((build.idea, build.max_cost, build.input_price, build.max_steps), ("-leading dash idea", 2.5, 4.0, 60))
        for brief in ("--spec=/w/spec.md", "--prd=/w/prd.md"):
            parser.parse_args(["build", "--workspace=/w", brief, "--model=m"])
        resume = parser.parse_args(["resume", "--workspace=/w", "--max-steps=10", "--max-cost=1.0", "--max-new-steps=2",
                                    "--allow-host-commands", "--json"])
        self.assertEqual((resume.max_steps, resume.max_cost, resume.max_new_steps, resume.allow_host_commands), (10, 1.0, 2, True))
        self.assertEqual(parser.parse_args(["input", "--workspace=/w", "--value=--use sqlite"]).value, "--use sqlite")
        reopen = parser.parse_args(["reopen", "--workspace=/w", "--max-steps=400", "--max-cost=12.5"])
        self.assertEqual((reopen.max_steps, reopen.max_cost), (400, 12.5))
        dashboard_input = parser.parse_args(["input", "--workspace", "/w", "--value", "answer", "--state-dir", "/w/.sudarshan"])
        self.assertEqual(dashboard_input.state_dir, "/w/.sudarshan")

    def test_conflicting_flags_are_usage_errors(self):
        for argv in (
            ["build", "--workspace", "w", "--idea", "x", "--spec", "s"],
            ["build", "--workspace", "w", "--idea", "x", "--preset", "openai", "--provider", "gemini"],
            ["build", "--workspace", "w", "--idea", "x", "--progress", "--quiet"],
            ["resume"],
            [],
        ):
            with self.subTest(argv=argv):
                code, _out, err = run_main(argv)
                self.assertEqual(code, 2)
                self.assertIn("usage:", err)


class HelpTests(unittest.TestCase):
    def test_top_level_help_groups_commands_and_documents_exit_codes(self):
        code, out, _err = run_main(["--help"])
        self.assertEqual(code, 0)
        for text in ("Get started:", "Run a build:", "Follow a build:", "Integrations:", "exit codes:", "130", "examples:"):
            self.assertIn(text, out)
        for name in COMMANDS:
            self.assertRegex(out, rf"\n  {name}\s+\S")

    def test_every_command_help_has_grouped_options_and_examples(self):
        for name in COMMANDS:
            with self.subTest(command=name):
                code, out, _err = run_main([name, "--help"])
                self.assertEqual(code, 0)
                self.assertIn(f"sudarshan {name}", out)
                self.assertIn("examples:", out)
        _code, out, _err = run_main(["build", "--help"])
        for title in ("provider options", "budget and pricing options", "runtime options", "connector options", "output options"):
            self.assertIn(title, out)

    def test_version(self):
        code, out, _err = run_main(["--version"])
        self.assertEqual(code, 0)
        self.assertRegex(out, r"sudarshan \d+\.\d+")


class FactoryHookTests(unittest.TestCase):
    def test_a_factory_cli_module_can_register_commands(self):
        calls = []
        module = types.ModuleType("factory_cli")

        def register(commands):
            factory = commands.add_parser("factory", help="Run the multi-agent factory")
            factory.add_argument("action", choices=("status",))
            cli_common.add_budget_arguments(factory)
            factory.set_defaults(handler=lambda args: calls.append((args.action, args.max_cost)) or 0)

        module.register = register
        with mock.patch.dict(sys.modules, {"factory_cli": module}):
            code, out, _err = run_main(["factory", "status", "--max-cost", "3"])
            self.assertEqual((code, calls), (0, [("status", 3.0)]))
            _code, help_text, _err = run_main(["--help"])
        self.assertIn("More:", help_text)
        self.assertIn("factory", help_text)
        self.assertIn("Run the multi-agent factory", help_text)

    def test_a_missing_factory_cli_module_is_ignored(self):
        with mock.patch.dict(sys.modules, {"factory_cli": None}):  # import raises ImportError
            parser = sudarshan_cli.build_parser()
        self.assertNotIn("factory", _subparsers(parser).choices)
        module = types.ModuleType("factory_cli")  # no register(): ignored too
        with mock.patch.dict(sys.modules, {"factory_cli": module}):
            self.assertNotIn("factory", _subparsers(sudarshan_cli.build_parser()).choices)


class ProfileCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = os.path.join(self.temp.name, "config")
        environment = isolated_environment(SUDARSHAN_CONFIG_DIR=self.config)
        environment.__enter__()
        self.addCleanup(environment.__exit__, None, None, None)

    def profiles(self):
        with open(os.path.join(self.config, "profiles.json"), encoding="utf-8") as handle:
            return json.load(handle)["profiles"]

    def test_init_non_interactive_writes_a_secret_free_profile(self):
        ledger = os.path.join(self.temp.name, "ledger.json")
        argv = ["init", "--non-interactive", "--name", "kimi", "--preset", "bedrock", "--model", "global.moonshotai.kimi-k3.1",
                "--region", "us-east-1", "--api-key-env", "AWS_BEARER_TOKEN_BEDROCK", "--max-cost", "25", "--ledger", ledger,
                "--reasoning-effort", "high", "--service-tier", "flex", "--web-search", "http://127.0.0.1:8888"]
        code, out, err = run_main(argv)
        self.assertEqual(code, 0, err)
        self.assertIn("Saved profile 'kimi'", out)
        self.assertIn("AWS_BEARER_TOKEN_BEDROCK is not set yet", out)
        self.assertEqual(self.profiles()["kimi"], {
            "preset": "bedrock", "model": "global.moonshotai.kimi-k3.1", "region": "us-east-1",
            "api_key_env": "AWS_BEARER_TOKEN_BEDROCK", "max_cost": 25.0, "ledger": ledger,
            "reasoning_effort": "high", "service_tier": "flex", "web_search": "http://127.0.0.1:8888",
        })
        code, _out, err = run_main(argv)
        self.assertEqual(code, 2)
        self.assertIn("pass --force", err)
        code, _out, _err = run_main(argv[:-2] + ["--force", "--json"])
        self.assertEqual(code, 0)
        self.assertNotIn("web_search", self.profiles()["kimi"])
        code, _out, err = run_main(["init", "--non-interactive", "--preset", "openai"])
        self.assertEqual(code, 2)
        self.assertIn("--preset and --model", err)

    def test_init_without_a_terminal_uses_flags_only(self):
        result = run_cli("init", "--preset", "ollama", "--model", "llama3", env=clean_env(config_dir=self.config))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.profiles()["default"], {"preset": "ollama", "model": "llama3"})
        self.assertIn("no API key needed", result.stdout)

    def test_init_wizard_asks_validates_and_saves(self):
        answers = [
            "bedrock",        # preset
            "",               # model: accept the suggested Kimi model
            "eu-north-1",     # region
            "sk-not a name",  # rejected: looks like a key, not a variable name
            "",               # key variable: accept AWS_BEARER_TOKEN_BEDROCK
            "high",           # reasoning effort
            "",               # service tier: provider default
            "30",             # budget
            "",               # ledger: accept the suggested file
            "",               # no SearXNG
        ]
        code, out, err = run_main(["init", "--name", "wizard"], stdin=FakeTTY(), inputs=answers)
        self.assertEqual(code, 0, err)
        self.assertIn("never the key itself", err)
        self.assertNotIn("sk-not a name", out)
        self.assertEqual(self.profiles()["wizard"], {
            "preset": "bedrock", "model": "global.moonshotai.kimi-k3.1", "region": "eu-north-1",
            "api_key_env": "AWS_BEARER_TOKEN_BEDROCK", "reasoning_effort": "high", "max_cost": 30.0,
            "ledger": os.path.join(self.config, "ledger.json"),
        })
        code, _out, err = run_main(["init", "--name", "wizard"], stdin=FakeTTY(), inputs=["n"])
        self.assertEqual(code, 0)
        self.assertIn("Nothing changed", err)
        code, _out, err = run_main(["init", "--name", "other"], stdin=FakeTTY(), inputs=["openai"])  # then EOF
        self.assertEqual(code, 2)
        self.assertIn("nothing was saved", err)
        self.assertNotIn("other", self.profiles())

    def test_wizard_asks_for_prices_when_the_model_has_none(self):
        answers = ["openai", "gpt-test", "", "", "", "", "10", "none", "1.25", "5", ""]
        code, _out, err = run_main(["init", "--name", "priced"], stdin=FakeTTY(), inputs=answers)
        self.assertEqual(code, 0, err)
        profile = self.profiles()["priced"]
        self.assertEqual((profile["input_price"], profile["output_price"], profile["max_cost"]), (1.25, 5.0, 10.0))
        self.assertNotIn("base_url", profile)  # the preset default is implied, not copied
        self.assertNotIn("ledger", profile)
        code, _out, err = run_main(["init", "--non-interactive", "--name", "bad", "--preset", "openai", "--model", "m",
                                    "--web-search", "ftp://example.com"])
        self.assertEqual(code, 2)
        self.assertIn("--web-search: enter an http(s) URL", err)

    def test_profile_fills_estimate_and_preset_prices_are_looked_up(self):
        cli_common._save_profile("kimi", {"preset": "bedrock", "model": "global.moonshotai.kimi-k3.1", "service_tier": "flex"})
        code, out, err = run_main(["estimate", "--idea", "Build a tested REST API with a database", "--profile", "kimi", "--json"])
        self.assertEqual(code, 0, err)
        estimate = json.loads(out)
        self.assertEqual(estimate["model"], "global.moonshotai.kimi-k3.1")
        self.assertEqual(estimate["pricing"]["source"], "built-in")
        self.assertEqual(estimate["pricing"]["input_per_million"], 2.0)  # flex is half of standard
        self.assertGreater(estimate["ranges"]["cost_usd"]["likely"], 0)
        code, out, _err = run_main(["estimate", "--idea", "x", "--preset", "bedrock", "--model", "global.moonshotai.kimi-k3.1"])
        self.assertEqual(code, 0)
        self.assertIn("built-in bedrock price, default tier", out)
        code, out, _err = run_main(["estimate", "--idea", "x", "--model", "unknown-model"])
        self.assertIn("Cost (likely): unknown", out)
        code, _out, err = run_main(["estimate", "--idea", "x", "--profile", "missing"])
        self.assertEqual(code, 2)
        self.assertIn("profile 'missing' not found", err)


class DoctorProvidersBudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def test_doctor_json_shape_with_profile_ledger_searxng_and_playwright(self):
        searxng = LocalServer()
        self.addCleanup(searxng.close)
        searxng.reply(200, {"results": [{"title": "one"}, {"title": "two"}]})
        browsers = os.path.join(self.temp.name, "browsers")
        os.makedirs(os.path.join(browsers, "chromium-1105"))
        config = os.path.join(self.temp.name, "config")
        ledger = os.path.join(self.temp.name, "ledger.json")
        secret = "bearer-" + "Z" * 24
        with isolated_environment(SUDARSHAN_CONFIG_DIR=config, AWS_BEARER_TOKEN_BEDROCK=secret, PLAYWRIGHT_BROWSERS_PATH=browsers):
            cli_common._save_profile("kimi", {"preset": "bedrock", "model": "global.moonshotai.kimi-k3.1", "region": "us-east-1",
                                              "ledger": ledger, "web_search": searxng.origin})
            code, out, err = run_main(["doctor", "--profile", "kimi", "--json"])
        self.assertEqual(code, 0, err)
        self.assertNotIn(secret, out + err)
        report = json.loads(out)
        self.assertTrue(report["ready"])
        checks = {check["name"]: check for check in report["checks"]}
        for name in ("python", "core_files", "profile", "provider", "region", "pricing", "ledger", "searxng", "node", "git", "docker", "playwright"):
            self.assertIn(name, checks)
            self.assertIn(checks[name]["status"], ("OK", "WARN", "MISSING"))
            self.assertEqual(sorted(checks[name]), ["detail", "name", "required", "status"])
        for name in ("python", "core_files", "profile", "provider", "region", "pricing", "ledger", "searxng", "playwright"):
            self.assertEqual(checks[name]["status"], "OK", checks[name])
        self.assertIn("AWS_BEARER_TOKEN_BEDROCK is set", checks["provider"]["detail"])
        self.assertIn("2 results", checks["searxng"]["detail"])
        self.assertIn("chromium-1105", checks["playwright"]["detail"])
        self.assertIn("will be created", checks["ledger"]["detail"])
        self.assertTrue(searxng.requests[0]["path"].startswith("/search?"))
        self.assertIn("format=json", searxng.requests[0]["path"])
        self.assertEqual(report["requirements"]["python"]["status"], "ready")
        self.assertFalse(report["requirements"]["openclaw"])
        self.assertEqual(report["optional"]["searxng"]["status"], "reachable")
        for name in ("node", "git", "docker"):
            self.assertFalse(report["optional"][name]["required"])

    def test_doctor_flags_missing_credentials_and_unwritable_settings(self):
        with isolated_environment(SUDARSHAN_CONFIG_DIR=os.path.join(self.temp.name, "config")):
            code, out, _err = run_main(["doctor", "--preset", "openai", "--model", "gpt-x", "--ledger", self.temp.name, "--web-search", "http://127.0.0.1:9"])
        self.assertEqual(code, 1)
        self.assertIn("NOT READY", out)
        self.assertRegex(out, r"MISSING\s+provider\s+openai \(openai-compatible\): OPENAI_API_KEY is not set")
        self.assertRegex(out, r"MISSING\s+ledger")
        self.assertRegex(out, r"WARN\s+searxng\s+.*unreachable")
        self.assertRegex(out, r"WARN\s+pricing\s+no built-in price for gpt-x")
        with isolated_environment(AWS_ACCESS_KEY_ID="AKIDEXAMPLE", AWS_SECRET_ACCESS_KEY="example-secret", AWS_REGION="us-west-2"):
            code, out, _err = run_main(["doctor", "--preset", "bedrock", "--json"])
        checks = {check["name"]: check for check in json.loads(out)["checks"]}
        self.assertEqual(code, 0)
        self.assertIn("SigV4", checks["provider"]["detail"])
        self.assertEqual(checks["region"]["detail"], "us-west-2")
        self.assertNotIn("example-secret", out)

    def test_doctor_reports_an_old_node(self):
        with mock.patch.object(sudarshan_cli.shutil, "which", return_value="/usr/bin/node"), \
                mock.patch.object(sudarshan_cli, "_probe_version", return_value="v16.20.0"):
            self.assertEqual(sudarshan_cli._doctor_tool("node", "x")[0], "WARN")
        with mock.patch.object(sudarshan_cli.shutil, "which", return_value=None):
            self.assertEqual(sudarshan_cli._doctor_tool("docker", "x")[0], "MISSING")

    def test_providers_json_shape_never_shows_key_values(self):
        with isolated_environment(OPENAI_API_KEY="sk-test-value-123456"):
            code, out, err = run_main(["providers", "--json"])
            self.assertEqual(code, 0, err)
            self.assertNotIn("sk-test-value-123456", out)
            rows = {row["name"]: row for row in json.loads(out)}
            code, text, _err = run_main(["providers"])
        for name in ("openai", "azure-foundry", "openrouter", "groq", "together", "deepseek", "moonshot", "ollama",
                     "lmstudio", "vllm", "bedrock", "bedrock-converse", "anthropic", "gemini", "command"):
            self.assertIn(name, rows)
            self.assertEqual(sorted(rows[name]), ["api_key_env", "api_key_set", "base_url", "defaults", "description", "kind", "name"])
        self.assertTrue(rows["openai"]["api_key_set"])
        self.assertFalse(rows["anthropic"]["api_key_set"])
        self.assertEqual(rows["bedrock-converse"]["defaults"], {"transport": "converse"})
        self.assertIn("OPENAI_API_KEY (set)", text)
        self.assertNotIn("sk-test-value-123456", text)

    def test_budget_json_shape_and_missing_ledger(self):
        path = os.path.join(self.temp.name, "ledger.json")
        ledger = cli_common.ledger_from_args(argparse.Namespace(ledger=path, ledger_cap=10.0, raise_ledger_cap=None))
        reservation = ledger.reserve(run_id="engine_1", label="shop", amount_usd=Decimal("1"))
        ledger.commit(reservation, actual_usd=Decimal("0.25"), details={})
        code, out, err = run_main(["budget", "--ledger", path, "--json"])
        self.assertEqual(code, 0, err)
        summary = json.loads(out)
        for key in ("path", "found", "cap_usd", "spent_usd", "reserved_usd", "remaining_usd", "calls", "by_run", "by_label"):
            self.assertIn(key, summary)
        self.assertEqual((summary["found"], summary["cap_usd"], summary["spent_usd"], summary["remaining_usd"]), (True, 10.0, 0.25, 9.75))
        self.assertEqual(summary["by_label"]["shop"]["spent_usd"], 0.25)
        code, out, _err = run_main(["budget", "--ledger", path])
        self.assertIn("Spent      $0.25 of $10.00", out)
        code, out, _err = run_main(["budget", "--ledger", os.path.join(self.temp.name, "none.json"), "--json"])
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(out)["found"])
        with isolated_environment(SUDARSHAN_CONFIG_DIR=self.temp.name):
            cli_common._save_profile("p", {"preset": "openai", "ledger": path})
            code, out, _err = run_main(["budget", "--profile", "p", "--json"])
            self.assertEqual((code, json.loads(out)["spent_usd"]), (0, 0.25))
        code, _out, err = run_main(["budget"])
        self.assertEqual(code, 2)
        self.assertIn("pass --ledger PATH", err)


class ObservationCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.workspace = os.path.join(cls.temp.name, "demo")
        with isolated_environment():
            code, _out, err = run_main(command_build_args(cls.workspace))
        assert code == 0, err

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_status_text_and_json(self):
        code, out, _err = run_main(["status", "--workspace", self.workspace])
        self.assertEqual(code, 0)
        self.assertIn("Sudarshan build  COMPLETED", out)
        self.assertIn("Plan (2/2 done)", out)
        code, out, _err = run_main(["status", "--workspace", self.workspace, "--json"])
        self.assertEqual(json.loads(out)["status"], "COMPLETED")
        code, _out, err = run_main(["status", "--workspace", os.path.join(self.temp.name, "nothing")])
        self.assertEqual(code, 2)
        self.assertIn("no Sudarshan build found", err)

    def test_logs_limit_json_and_follow(self):
        code, out, _err = run_main(["logs", "--workspace", self.workspace, "--limit", "2", "--no-color"])
        self.assertEqual(code, 0)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("completed", lines[-1])
        code, out, _err = run_main(["logs", "--workspace", self.workspace, "--json"])
        events = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([event["event_id"] for event in events], list(range(1, len(events) + 1)))
        self.assertNotIn("\x1b[", out)
        code, out, _err = run_main(["logs", "--workspace", self.workspace, "--follow", "--limit", "1", "--no-color"])
        self.assertEqual(code, 0)
        self.assertIn("verify      PASS", out)  # follow attaches the verification results
        self.assertNotIn("set_plan", out)
        code, out, _err = run_main(["logs", "--workspace", self.workspace, "--follow", "--json"])
        self.assertEqual(len(out.splitlines()), len(events))
        code, _out, err = run_main(["logs", "--workspace", os.path.join(self.temp.name, "nothing")])
        self.assertEqual(code, 2)

    def test_watch_on_a_finished_build_prints_the_status(self):
        code, out, _err = run_main(["watch", "--workspace", self.workspace, "--no-color"])
        self.assertEqual(code, 0)
        self.assertIn("Sudarshan build  COMPLETED", out)
        code, _out, err = run_main(["watch", "--workspace", os.path.join(self.temp.name, "nothing")])
        self.assertEqual(code, 2)
        self.assertIn("workspace does not exist", err)

    def test_watch_follows_a_build_started_after_it(self):
        workspace = os.path.join(self.temp.name, "live")
        os.makedirs(workspace)
        env = clean_env()
        watcher = subprocess.Popen(
            [sys.executable, CLI, "watch", "--workspace", workspace, "--no-color", "--interval", "0.1", "--timeout", "120"],
            cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=env,
        )
        try:
            time.sleep(0.5)
            build = run_cli(*command_build_args(workspace, bridge=("--sleep", "0.2")), env=env)
            self.assertEqual(build.returncode, 0, build.stderr)
            out, err = watcher.communicate(timeout=120)
        finally:
            if watcher.poll() is None:
                watcher.kill()
                watcher.communicate()
        self.assertEqual(watcher.returncode, 0, err)
        self.assertIn("Waiting for a build to start", err)
        self.assertIn("write_file  calc.py", out)
        self.assertIn("completed", out)
        self.assertIn("Sudarshan build  COMPLETED", out)


class SurfaceCommandTests(unittest.TestCase):
    def test_dashboard_forwards_its_arguments(self):
        with tempfile.TemporaryDirectory() as workspace, mock.patch("dashboard.main", return_value=0) as main:
            code, _out, _err = run_main(["dashboard", "--workspace", workspace, "--port", "8765", "--open",
                                         "--state-dir", "custom", "--ledger", "ledger.json", "--host", "localhost"])
        self.assertEqual(code, 0)
        (argv,), _kwargs = main.call_args
        self.assertEqual(argv, ["--workspace", os.path.realpath(workspace), "--port", "8765", "--host", "localhost",
                                "--state-dir", "custom", "--ledger", os.path.abspath("ledger.json"), "--open"])

    def test_dashboard_starts_serves_and_stops_in_process(self):
        import dashboard

        out = io.StringIO()
        seen = {}

        def fake_wait():
            url = re.search(r"http://\S+", out.getvalue()).group(0)
            token = url.split("token=", 1)[1]
            base = url.split("/?", 1)[0]
            with urllib.request.urlopen(f"{base}/api/state?token={token}", timeout=10) as response:
                seen["state"] = json.loads(response.read())
            raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as workspace, mock.patch.object(dashboard, "_wait_forever", fake_wait), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = sudarshan_cli.main(["dashboard", "--workspace", workspace])
        self.assertEqual(code, 0)
        self.assertIn("Sudarshan dashboard: http://127.0.0.1:", out.getvalue())
        self.assertFalse(seen["state"]["present"])
        code, _out, err = run_main(["dashboard", "--workspace", ".", "--host", "0.0.0.0"])
        self.assertEqual(code, 2)
        self.assertIn("non-loopback", err)

    def test_mcp_forwards_its_arguments(self):
        with tempfile.TemporaryDirectory() as root, mock.patch("mcp_server.main", return_value=0) as main:
            code, _out, _err = run_main(["mcp", "--workspace-root", root, "--allow-base-url", "https://openrouter.ai/api/v1",
                                         "--allow-base-url", "https://api.example.com/v1", "--allow-api-key-env", "TEAM_KEY",
                                         "--log-level", "INFO"])
        self.assertEqual(code, 0)
        (argv,), _kwargs = main.call_args
        self.assertEqual(argv, ["--workspace-root", os.path.abspath(root), "--allow-base-url", "https://openrouter.ai/api/v1",
                                "--allow-base-url", "https://api.example.com/v1", "--allow-api-key-env", "TEAM_KEY",
                                "--log-level", "INFO"])

    def test_mcp_serves_stdio_until_end_of_input(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        with tempfile.TemporaryDirectory() as root:
            result = run_cli("mcp", "--workspace-root", root, stdin_text="".join(json.dumps(item) + "\n" for item in requests), timeout=60)
            missing = run_cli("mcp", "--workspace-root", os.path.join(root, "missing"), stdin_text="")
        self.assertEqual(result.returncode, 0, result.stderr)
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2025-06-18")
        names = {tool["name"] for tool in responses[1]["result"]["tools"]}
        self.assertIn("sudarshan_build", names)
        self.assertEqual(missing.returncode, 2)


if __name__ == "__main__":
    unittest.main()
