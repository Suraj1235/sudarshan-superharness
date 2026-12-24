"""End-to-end CLI build flows: confirmation, budgets and the shared ledger, run_config v2,
resume overrides, reopen, stop, --max-runtime, Ctrl-C, inline questions, progress
lines, providers (Bedrock, key files, headers), and exit codes."""

import json
import os
import signal
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures"))

import sudarshan_cli  # noqa: E402
from cli_support import (  # noqa: E402
    FakeTTY,
    LIST_ACTION,
    PLAN_ACTION,
    all_text_under,
    chat_reply,
    clean_env,
    command_build_args,
    event_kinds,
    isolated_environment,
    run_cli,
    run_config_of,
    run_main,
    state_of,
)
from provider_fakes import LocalServer  # noqa: E402
from providers import ModelResponse  # noqa: E402


class _Workspace(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def path(self, *parts):
        return os.path.join(self.temp.name, *parts)


class ConfirmationAndValidationTests(_Workspace):
    def test_without_a_terminal_build_needs_yes_and_writes_nothing(self):
        workspace = self.path("app")
        args = [arg for arg in command_build_args(workspace) if arg != "--yes"]
        result = run_cli(*args)
        self.assertEqual(result.returncode, 2)
        self.assertIn("stdin is not a terminal", result.stderr)
        self.assertIn("--yes", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(len(result.stderr.strip().splitlines()), 1)
        self.assertFalse(os.path.exists(workspace))

    def test_confirmation_shows_cost_range_budget_and_ledger(self):
        workspace, ledger = self.path("app"), self.path("ledger.json")
        args = [arg for arg in command_build_args(workspace, "--input-price", "1", "--output-price", "4", "--max-cost", "0.01",
                                                  "--ledger", ledger, "--ledger-cap", "50") if arg != "--yes"]
        with isolated_environment():
            code, out, err = run_main(args, stdin=FakeTTY(), inputs=["n"])
        self.assertEqual(code, 0)
        self.assertIn("Build cancelled; nothing was written.", out)
        self.assertRegex(err, r"Cost\s+\$\S+ likely \(\$\S+ to \$\S+\)")
        self.assertIn("WARNING: --max-cost $0.0100 is below the likely estimate", err)
        self.assertIn(f"new ledger at {ledger} with cap $50.00", err)
        self.assertIn("Start the build? [y/N]", err)
        self.assertFalse(os.path.exists(workspace))
        self.assertFalse(os.path.exists(ledger))
        with isolated_environment():
            code, out, err = run_main(args, stdin=FakeTTY(), inputs=["yes"])
        self.assertEqual(code, 0, err)  # the demo spends a fraction of a cent
        self.assertEqual(state_of(workspace)["status"], "COMPLETED")
        self.assertTrue(os.path.isfile(ledger))
        self.assertIn("budget 1.8% of $0.0100", out)

    def test_max_cost_without_prices_is_rejected_before_any_file_is_written(self):
        workspace, ledger = self.path("app"), self.path("ledger.json")
        for extra in (["--max-cost", "5"], ["--ledger", ledger]):
            with self.subTest(extra=extra):
                result = run_cli(*command_build_args(workspace, *extra))
                self.assertEqual(result.returncode, 2)
                self.assertIn("need", result.stderr)
                self.assertIn("--input-price and --output-price", result.stderr)
                self.assertFalse(os.path.exists(workspace))
                self.assertFalse(os.path.exists(ledger))
        dry = run_cli(*command_build_args(workspace, "--max-cost", "5", "--dry-run"))
        self.assertEqual(dry.returncode, 2)

    def test_a_profile_budget_without_prices_names_the_profile(self):
        import cli_common

        config = self.path("config")
        with isolated_environment(SUDARSHAN_CONFIG_DIR=config):
            cli_common._save_profile("team", {"preset": "bedrock", "model": "global.moonshotai.kimi-k3.1", "max_cost": 20})
        workspace = self.path("app")
        result = run_cli(*command_build_args(workspace, "--profile", "team"), env=clean_env(config_dir=config))
        self.assertEqual(result.returncode, 2)
        self.assertIn("--max-cost (from profile 'team') needs prices", result.stderr)
        self.assertFalse(os.path.exists(workspace))
        priced = run_cli(*command_build_args(workspace, "--profile", "team", "--input-price", "1", "--output-price", "1"),
                         env=clean_env(config_dir=config))
        self.assertEqual(priced.returncode, 0, priced.stderr)
        self.assertEqual(state_of(workspace)["limits"]["max_cost_usd"], 20.0)

    def test_dry_run_reports_provider_and_built_in_pricing(self):
        workspace = self.path("app")
        result = run_cli("build", "--idea", "x", "--workspace", workspace, "--preset", "bedrock", "--region", "us-east-1",
                         "--model", "global.moonshotai.kimi-k3.1", "--max-cost", "5", "--dry-run", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["provider"]["kind"], "bedrock")
        self.assertEqual(report["pricing"]["input_per_million"], "4.00")
        self.assertEqual(report["estimate"]["pricing"]["source"], "built-in")
        self.assertFalse(os.path.exists(workspace))

    def test_a_second_build_in_the_same_workspace_points_to_resume(self):
        workspace = self.path("app")
        with isolated_environment():
            self.assertEqual(run_main(command_build_args(workspace, "--max-new-steps", "1"))[0], 0)
            code, _out, err = run_main(command_build_args(workspace))
        self.assertEqual(code, 2)
        self.assertIn("sudarshan resume --workspace", err)


class LedgerTests(_Workspace):
    def test_two_builds_share_one_ledger_and_its_cap(self):
        ledger = self.path("account", "ledger.json")
        # Input is free and output costs $0.001 per token: each call reserves $0.01
        # (10 output tokens) and spends $0.005 (5 output tokens).
        prices = ("--input-price", "0", "--output-price", "1000", "--max-output-per-call", "10", "--ledger", ledger)
        first = run_cli(*command_build_args(self.path("one"), *prices, "--ledger-cap", "0.04"))
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("ledger $0.0300 spent of $0.0400", first.stdout)
        second = run_cli(*command_build_args(self.path("two"), *prices))
        self.assertEqual(second.returncode, 3, second.stderr)
        self.assertIn("BUDGET_EXCEEDED", second.stdout)
        self.assertIn("--raise-ledger-cap", second.stdout)
        state = state_of(self.path("two"))
        self.assertEqual(state["step"], 1)
        self.assertIn("ledger cap reached", state["last_error"])
        budget = json.loads(run_cli("budget", "--ledger", ledger, "--json").stdout)
        self.assertEqual((budget["cap_usd"], budget["spent_usd"], budget["calls"]), (0.04, 0.035, 7))
        self.assertEqual(sorted(budget["by_label"]), ["one", "two"])
        self.assertEqual(run_config_of(self.path("two"))["engine"]["ledger_path"], ledger)

        changed = run_cli(*command_build_args(self.path("three"), *prices, "--ledger-cap", "1"))
        self.assertEqual(changed.returncode, 2)
        self.assertIn("pass --raise-ledger-cap", changed.stderr)
        self.assertFalse(os.path.exists(self.path("three")))
        reopened = run_cli("reopen", "--workspace", self.path("two"))
        self.assertEqual(reopened.returncode, 0, reopened.stderr)
        resumed = run_cli("resume", "--workspace", self.path("two"), "--ledger-cap", "1", "--raise-ledger-cap")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(state_of(self.path("two"))["status"], "COMPLETED")
        self.assertEqual(json.loads(run_cli("budget", "--ledger", ledger, "--json").stdout)["cap_usd"], 1.0)


class RunConfigTests(_Workspace):
    def test_run_config_v2_round_trip_with_connectors_and_persisted_resume_overrides(self):
        hook = LocalServer()
        self.addCleanup(hook.close)
        for _ in range(5):
            hook.reply(200, {"ok": True})
        workspace = self.path("app")
        env = clean_env({"TEAM_HOOK_URL": f"{hook.origin}/hook"})
        built = run_cli(*command_build_args(
            workspace, "--max-new-steps", "1", "--max-steps", "40", "--input-price", "1", "--output-price", "2",
            "--max-cost", "5", "--web-search", "http://127.0.0.1:8888", "--web-fetch", "--notify-webhook-env", "TEAM_HOOK_URL",
            "--notify-events", "COMPLETED", "--retry-initial", "0", "--command-timeout", "60", "--pass-env", "TEAM_FLAG",
            "--verify-command-json", json.dumps([sys.executable, "-c", "pass"]),
        ), env=env)
        self.assertEqual(built.returncode, 0, built.stderr)
        config = run_config_of(workspace)
        self.assertEqual(config["schema_version"], 2)
        self.assertEqual(config["provider"]["kind"], "command")
        self.assertEqual(config["connectors"], {
            "web_search": "http://127.0.0.1:8888", "web_fetch": True,
            "notify": {"webhook_url_env": "TEAM_HOOK_URL", "events": ["COMPLETED"]},
        })
        engine = config["engine"]
        self.assertEqual((engine["max_steps"], engine["max_cost"], engine["input_price"], engine["retry_initial"]), (40, 5.0, 1.0, 0.0))
        self.assertEqual((engine["pricing_source"], engine["pass_env"], engine["legacy_projection"]), ("explicit", ["TEAM_FLAG"], False))
        self.assertEqual(engine["required_verification_commands"], [[sys.executable, "-c", "pass"]])
        self.assertNotIn(hook.origin, json.dumps(config))

        overridden = run_cli("resume", "--workspace", workspace, "--max-new-steps", "1", "--max-steps", "50",
                             "--max-cost", "6", "--no-web-fetch", "--notify-events", "COMPLETED,FAILED", env=env)
        self.assertEqual(overridden.returncode, 0, overridden.stderr)
        saved = run_config_of(workspace)
        self.assertEqual((saved["engine"]["max_steps"], saved["engine"]["max_cost"]), (50, 6.0))
        self.assertEqual(saved["connectors"]["web_fetch"], False)
        self.assertEqual(saved["connectors"]["notify"]["events"], ["COMPLETED", "FAILED"])
        self.assertEqual(state_of(workspace)["limits"]["max_steps"], 50)

        finished = run_cli("resume", "--workspace", workspace, env=env)  # plain resume keeps the overrides
        self.assertEqual(finished.returncode, 0, finished.stderr)
        state = state_of(workspace)
        self.assertEqual(state["status"], "COMPLETED")
        self.assertEqual((state["limits"]["max_steps"], state["limits"]["max_cost_usd"]), (50, 6.0))
        posts = [request for request in hook.requests if request["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["body"]["event"], "COMPLETED")

        args = sudarshan_cli.build_parser().parse_args(["resume", "--workspace", workspace])
        sudarshan_cli._apply_saved_run_config(args)
        self.assertEqual((args.provider, args.max_steps, args.web_search, args.web_fetch), ("command", 50, "http://127.0.0.1:8888", False))
        self.assertEqual((args.notify_webhook_env, args.notify_events), ("TEAM_HOOK_URL", "COMPLETED,FAILED"))
        self.assertEqual(args.verify_command_json, [json.dumps([sys.executable, "-c", "pass"])])

    def test_resume_restores_a_bedrock_spec_and_drops_it_when_switching_provider(self):
        workspace = self.path("app")
        os.makedirs(os.path.join(workspace, ".sudarshan"))
        with open(os.path.join(workspace, ".sudarshan", "run_config.json"), "w", encoding="utf-8") as handle:
            json.dump({"schema_version": 2, "provider": {
                "kind": "bedrock-converse", "model": "global.moonshotai.kimi-k3", "api_key_env": "TEAM_BEDROCK_KEY",
                "base_url": None, "region": "us-west-2",
                "options": {"reasoning_effort": "high", "service_tier": "priority", "extra_header_envs": {"X-Team": "TEAM_ENV"}},
            }, "engine": {"max_steps": 9}, "connectors": {"web_search": "http://127.0.0.1:1"}}, handle)
        args = sudarshan_cli.build_parser().parse_args(["resume", "--workspace", workspace])
        sudarshan_cli._apply_saved_run_config(args)
        self.assertEqual((args.preset, args.provider, args.region, args.api_key_env), ("bedrock-converse", None, "us-west-2", "TEAM_BEDROCK_KEY"))
        self.assertEqual((args.reasoning_effort, args.service_tier, args.header), ("high", "priority", ["X-Team=TEAM_ENV"]))
        self.assertEqual((args.provider_timeout, args.max_steps, args.web_search), (300.0, 9, "http://127.0.0.1:1"))
        switched = sudarshan_cli.build_parser().parse_args(["resume", "--workspace", workspace, "--preset", "openai"])
        sudarshan_cli._apply_saved_run_config(switched)
        self.assertEqual((switched.region, switched.api_key_env, switched.header, switched.reasoning_effort), (None, None, None, None))
        self.assertEqual((switched.provider_timeout, switched.max_steps), (120.0, 9))


class LifecycleTests(_Workspace):
    def test_reopen_after_max_steps_then_resume_completes(self):
        workspace = self.path("app")
        first = run_cli(*command_build_args(workspace, "--max-steps", "2"))
        self.assertEqual(first.returncode, 1)
        self.assertIn("sudarshan reopen --workspace", first.stdout)
        blocked = run_cli("resume", "--workspace", workspace)
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("Step limit reached", blocked.stdout)
        too_few = run_cli("reopen", "--workspace", workspace, "--max-steps", "2")
        self.assertEqual(too_few.returncode, 2)
        self.assertIn("above the current step", too_few.stderr)
        reopened = run_cli("reopen", "--workspace", workspace, "--max-steps", "10", "--reason", "needs more steps")
        self.assertEqual(reopened.returncode, 0, reopened.stderr)
        self.assertIn("Reopened MAX_STEPS -> READY (max steps 10)", reopened.stdout)
        state = state_of(workspace)
        self.assertEqual((state["status"], state["limits"]["max_steps"]), ("READY", 10))
        resumed = run_cli("resume", "--workspace", workspace)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(state_of(workspace)["status"], "COMPLETED")
        final = run_cli("reopen", "--workspace", workspace, "--max-steps", "20")
        self.assertEqual(final.returncode, 2)
        self.assertIn("COMPLETED build is final", final.stderr)
        again = run_cli("resume", "--workspace", workspace)
        self.assertEqual(again.returncode, 0)
        self.assertIn("already completed", again.stdout)

    def test_reopen_with_max_cost_needs_prices(self):
        workspace = self.path("app")
        self.assertEqual(run_cli(*command_build_args(workspace, "--max-steps", "1")).returncode, 1)
        result = run_cli("reopen", "--workspace", workspace, "--max-cost", "3")
        self.assertEqual(result.returncode, 2)
        self.assertIn("this build has none", result.stderr)
        priced = self.path("priced")
        self.assertEqual(run_cli(*command_build_args(priced, "--max-steps", "1", "--input-price", "1", "--output-price", "1")).returncode, 1)
        result = run_cli("reopen", "--workspace", priced, "--max-cost", "3", "--max-steps", "9")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(state_of(priced)["limits"]["max_cost_usd"], 3.0)

    def test_stop_from_another_process_pauses_and_resume_clears_it(self):
        workspace = self.path("app")
        result = run_cli(*command_build_args(workspace, bridge=("--stop-at", "2", "--workspace", workspace)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Paused (stop requested)", result.stdout)
        state = state_of(workspace)
        self.assertEqual((state["status"], state["step"]), ("PAUSED", 3))
        self.assertIn("stop_requested", event_kinds(workspace))
        idle = run_cli("stop", "--workspace", workspace)
        self.assertEqual(idle.returncode, 0)
        self.assertIn("not running (status PAUSED)", idle.stdout)
        with open(os.path.join(workspace, ".sudarshan", "STOP"), "w", encoding="utf-8") as handle:
            handle.write("{}\n")  # a stale request must not pause the next resume
        resumed = run_cli("resume", "--workspace", workspace)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(state_of(workspace)["status"], "COMPLETED")
        missing = run_cli("stop", "--workspace", self.path("nothing"))
        self.assertEqual(missing.returncode, 2)

    def test_resume_refuses_a_build_another_live_process_holds(self):
        import socket
        import time

        workspace = self.path("app")
        self.assertEqual(run_cli(*command_build_args(workspace, "--max-new-steps", "1")).returncode, 0)
        before = run_config_of(workspace)
        lock = os.path.join(workspace, ".sudarshan", "engine_run.lock")
        with open(lock, "w", encoding="utf-8") as handle:  # this test process plays the live owner
            json.dump({"pid": os.getpid(), "hostname": socket.gethostname(), "token": "t", "owner": "test",
                       "acquired_at": time.time(), "expires_at": time.time() + 300}, handle)
        busy = run_cli("resume", "--workspace", workspace, "--max-steps", "99")
        self.assertEqual(busy.returncode, 2)
        self.assertIn(f"another Sudarshan process (pid {os.getpid()}) is running this build", busy.stderr)
        self.assertEqual(run_config_of(workspace), before)  # the rejected override was not saved
        stopped = run_cli("stop", "--workspace", workspace)
        self.assertEqual(stopped.returncode, 0)
        self.assertNotIn("No live process", stopped.stdout)
        os.unlink(lock)
        stale = run_cli("stop", "--workspace", workspace)
        self.assertIn("No live process holds this build", stale.stdout)

    def test_max_runtime_pauses_and_resume_continues(self):
        workspace = self.path("app")
        result = run_cli(*command_build_args(workspace, "--max-runtime", "1", bridge=("--sleep", "0.6")))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Paused (--max-runtime reached)", result.stdout)
        state = state_of(workspace)
        self.assertEqual(state["status"], "PAUSED")
        self.assertLess(state["step"], 6)
        self.assertIn("paused", event_kinds(workspace))
        resumed = run_cli("resume", "--workspace", workspace)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(state_of(workspace)["status"], "COMPLETED")

    @unittest.skipUnless(hasattr(signal, "SIGINT") and os.name == "posix", "POSIX signals")
    def test_ctrl_c_pauses_the_build_and_exits_130(self):
        workspace = self.path("app")
        result = run_cli(*command_build_args(workspace, bridge=("--sigint-at", "1")))
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertIn("the build is paused. Resume with: sudarshan resume --workspace", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(state_of(workspace)["status"], "PAUSED")


class HumanInputTests(_Workspace):
    def test_inline_answer_with_a_terminal_keeps_the_build_running(self):
        workspace = self.path("app")
        with isolated_environment():
            code, out, err = run_main(
                command_build_args(workspace, "--progress", "--no-color", bridge=("--script", "human")),
                stdin=FakeTTY(),
                inputs=["Use SQLite"],
            )
        self.assertEqual(code, 0, err)
        self.assertIn("Sudarshan needs your input:", err)
        self.assertIn("Which storage should the calculator use?", err)
        self.assertIn("answer> ", err)
        self.assertRegex(err, r"\[001\] question\s+Which storage")
        self.assertRegex(err, r"answer\s+Use SQLite")
        self.assertIn("Sudarshan COMPLETED", out)
        state = state_of(workspace)
        self.assertEqual(state["human_answers"][0]["answer"], "Use SQLite")
        with open(os.path.join(workspace, "calc.py"), encoding="utf-8") as handle:
            self.assertIn("# decided: Use SQLite", handle.read())

    def test_without_a_terminal_the_question_is_printed_and_the_exit_code_is_4(self):
        workspace = self.path("app")
        result = run_cli(*command_build_args(workspace, bridge=("--script", "human")))
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("Human input required: Which storage should the calculator use?", result.stdout)
        self.assertIn('sudarshan input --workspace', result.stdout)
        no_input = run_cli("resume", "--workspace", workspace)
        self.assertEqual(no_input.returncode, 4)
        answered = run_cli("input", f"--workspace={workspace}", "--value=--use postgres")
        self.assertEqual(answered.returncode, 0, answered.stderr)
        self.assertIn("Human input recorded", answered.stdout)
        not_waiting = run_cli("input", "--workspace", workspace, "--value", "again")
        self.assertEqual(not_waiting.returncode, 2)
        self.assertIn("not waiting for human input", not_waiting.stderr)
        self.assertEqual(run_cli("resume", "--workspace", workspace).returncode, 0)
        self.assertEqual(state_of(workspace)["human_answers"][0]["answer"], "--use postgres")

    def test_resume_asks_a_waiting_question_inline_and_an_empty_answer_exits_4(self):
        workspace = self.path("app")
        self.assertEqual(run_cli(*command_build_args(workspace, bridge=("--script", "human"))).returncode, 4)
        with isolated_environment():
            code, out, _err = run_main(["resume", "--workspace", workspace], stdin=FakeTTY(), inputs=[""])
            self.assertEqual(code, 4)
            self.assertIn("Human input required", out)
            code, out, _err = run_main(["resume", "--workspace", workspace, "--no-input"], stdin=FakeTTY(), inputs=["unused"])
            self.assertEqual(code, 4)
            code, out, err = run_main(["resume", "--workspace", workspace], stdin=FakeTTY(), inputs=["Use files"])
        self.assertEqual(code, 0, err)
        self.assertEqual(state_of(workspace)["status"], "COMPLETED")

    def test_input_records_answers_in_a_custom_state_dir(self):
        workspace = self.path("app")
        self.assertEqual(run_cli(*command_build_args(workspace, bridge=("--script", "human"))).returncode, 4)
        state_dir = self.path("moved-state")
        os.rename(os.path.join(workspace, ".sudarshan"), state_dir)
        result = run_cli("input", "--workspace", workspace, "--value", "Use SQLite", "--state-dir", state_dir)
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(os.path.join(state_dir, "engine_state.json"), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["status"], "RUNNING")


class ProgressTests(_Workspace):
    def test_progress_lines_quiet_and_non_terminal_default(self):
        with isolated_environment():
            code, _out, err = run_main(command_build_args(self.path("a"), "--progress", "--no-color"))
            self.assertEqual(code, 0, err)
            self.assertRegex(err, r"\[001\] set_plan\s+2 tasks")
            self.assertRegex(err, r"\[002\] write_file\s+calc\.py\s+ok")
            self.assertIn("completed", err)
            self.assertNotIn("\x1b[", err)
            code, _out, err = run_main(command_build_args(self.path("b")))  # stderr is not a terminal
            self.assertEqual((code, err), (0, ""))
            tty = FakeTTY()
            with mock.patch.object(sys, "stderr", tty):
                code = sudarshan_cli.main(command_build_args(self.path("c"), "--quiet", "--json"))
            self.assertEqual(code, 0)
            self.assertEqual(tty.getvalue(), "")

    def test_summary_line_shows_status_steps_tokens_cost_and_budget(self):
        line = sudarshan_cli._summary_line(
            {"status": "COMPLETED", "step": 6, "limits": {"max_steps": 200, "max_cost_usd": 10.0},
             "usage": {"input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 300, "cost_usd": 1.5}},
            {"spent_usd": 3.25, "cap_usd": 50.0},
        )
        self.assertEqual(line, "Sudarshan COMPLETED | steps 6/200 | tokens 1,200 in (800 cached) / 300 out | cost $1.50"
                               " | budget 15.0% of $10.00 | ledger $3.25 spent of $50.00")


class ProviderFlowTests(_Workspace):
    def setUp(self):
        super().setUp()
        self.server = LocalServer()
        self.addCleanup(self.server.close)

    def test_preset_bedrock_build_uses_the_fake_endpoint_and_built_in_kimi_prices(self):
        self.server.reply(200, chat_reply(PLAN_ACTION, prompt=1000, completion=100, cached=600, cache_write=200))
        self.server.reply(200, chat_reply(LIST_ACTION, prompt=1000, completion=100))
        workspace, token = self.path("app"), "bedrock-bearer-" + "t" * 20
        result = run_cli(
            "build", "--idea", "Build a tested API", "--workspace", workspace, "--preset", "bedrock", "--region", "us-east-1",
            "--base-url", self.server.origin, "--model", "global.moonshotai.kimi-k3.1", "--reasoning-effort", "high",
            "--service-tier", "flex", "--max-cost", "5", "--max-new-steps", "2", "--allow-host-commands", "--yes",
            env=clean_env({"AWS_BEARER_TOKEN_BEDROCK": token}),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("tokens 2,000 in (600 cached) / 200 out", result.stdout)
        self.assertEqual([request["path"] for request in self.server.requests], ["/openai/v1/chat/completions"] * 2)
        first = self.server.requests[0]
        self.assertEqual(first["headers"]["authorization"], f"Bearer {token}")
        self.assertEqual((first["body"]["reasoning_effort"], first["body"]["service_tier"]), ("high", "flex"))
        state = state_of(workspace)
        # Flex Kimi K3.1: $2.00 in, $10.00 out, $0.10 cache read, $2.50 cache write per 1M tokens.
        expected = (200 * 2.0 + 600 * 0.10 + 200 * 2.50 + 100 * 10.0) / 1e6 + (1000 * 2.0 + 100 * 10.0) / 1e6
        self.assertAlmostEqual(state["usage"]["cost_usd"], expected, places=9)
        config = run_config_of(workspace)
        self.assertEqual(config["provider"], {
            "kind": "bedrock", "model": "global.moonshotai.kimi-k3.1", "api_key_env": "AWS_BEARER_TOKEN_BEDROCK",
            "base_url": self.server.origin, "region": "us-east-1",
            "options": {"reasoning_effort": "high", "service_tier": "flex"},
        })
        self.assertEqual(config["engine"]["pricing_source"], "built-in")
        self.assertNotIn(token, all_text_under(workspace) + result.stdout + result.stderr)

    def test_api_key_file_and_header_reach_the_endpoint_but_never_disk_or_output(self):
        for _ in range(2):
            self.server.reply(200, chat_reply(PLAN_ACTION))
        workspace = self.path("app")
        key_file = self.path("provider-key.txt")
        key, header_value = "file-key-" + "k" * 24, "org-" + "h" * 24
        with open(key_file, "w", encoding="utf-8") as handle:
            handle.write(key + "\n")
        if os.name == "posix":
            os.chmod(key_file, 0o600)
        result = run_cli(
            "build", "--idea", "Build a tested API", "--workspace", workspace, "--model", "gpt-test",
            "--base-url", f"{self.server.origin}/v1", "--api-key-file", key_file, "--header", "X-Org=TEAM_ORG_HEADER",
            "--max-new-steps", "1", "--allow-host-commands", "--yes", "--json",
            env=clean_env({"TEAM_ORG_HEADER": header_value}),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        headers = self.server.requests[0]["headers"]
        self.assertEqual((headers["authorization"], headers["x-org"]), (f"Bearer {key}", header_value))
        config = run_config_of(workspace)
        self.assertEqual(config["provider"]["options"]["extra_header_envs"], {"X-Org": "TEAM_ORG_HEADER"})
        everything = all_text_under(workspace) + result.stdout + result.stderr
        self.assertNotIn(key, everything)
        self.assertNotIn(header_value, everything)
        self.assertNotIn("provider-key.txt", json.dumps(config))
        missing = run_cli("resume", "--workspace", workspace, "--max-new-steps", "1", env=clean_env())
        self.assertEqual(missing.returncode, 2)
        self.assertIn("TEAM_ORG_HEADER", missing.stderr)


class ExitCodeTests(_Workspace):
    def test_exit_codes(self):
        self.assertEqual(run_cli(*command_build_args(self.path("done"))).returncode, 0)
        self.assertEqual(run_cli(*command_build_args(self.path("steps"), "--max-steps", "1")).returncode, 1)
        failed = run_cli(*command_build_args(self.path("failed"), bridge=("--fail-at", "1")))
        self.assertEqual(failed.returncode, 1)
        self.assertIn("Failed: scripted permanent failure", failed.stdout)
        self.assertEqual(run_cli("build", "--no-such-flag").returncode, 2)
        self.assertEqual(run_cli(*command_build_args(self.path("tokens"), "--max-output-tokens", "8")).returncode, 3)
        self.assertEqual(run_cli(*command_build_args(self.path("ask"), bridge=("--script", "human"))).returncode, 4)

    def test_interrupt_inside_the_provider_exits_130(self):
        class Interrupting:
            model = "demo-model"

            def complete(self, _messages, **_kwargs):
                raise KeyboardInterrupt

        workspace = self.path("app")
        with isolated_environment(), mock.patch("cli_common.provider_from_spec", return_value=Interrupting()):
            code, _out, err = run_main(command_build_args(workspace))
        self.assertEqual(code, 130)
        self.assertIn("the build is paused", err)
        self.assertEqual(state_of(workspace)["status"], "PAUSED")

    def test_engine_events_reach_the_notifier_with_the_engine_state(self):
        class Finisher:
            model = "demo-model"

            def complete(self, _messages, **_kwargs):
                return ModelResponse(text=json.dumps({"action": "request_human", "question": "Ship it?"}), input_tokens=1, output_tokens=1)

        seen = []

        class Recorder:
            sink_names = ["recorder"]

            def handle_event(self, event, state):
                seen.append((event.get("kind"), (state or {}).get("status")))

        with isolated_environment(), mock.patch("cli_common.provider_from_spec", return_value=Finisher()), \
                mock.patch("cli_common.notifier_from_args", return_value=Recorder()):
            code, _out, _err = run_main(command_build_args(self.path("app")))
        self.assertEqual(code, 4)
        self.assertIn(("status", "RUNNING"), seen)
        self.assertIn(("model_action", "WAITING_HUMAN"), seen)


if __name__ == "__main__":
    unittest.main()
