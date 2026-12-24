"""Long-run behavior: budgets, ledger, context, lease, stop/resume, reopen, events, migration."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from autonomous_engine import (
    AutonomousEngine,
    EngineBusyError,
    EngineConfig,
    EngineLeaseLost,
)
from pricing import PRICE_TABLE, Pricing
from providers import ProviderError
from spend_ledger import SpendLedger


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLAN = {"action": "set_plan", "tasks": [{"id": "T1", "description": "Build", "status": "in_progress"}]}
PLAN_DONE = {"action": "set_plan", "tasks": [{"id": "T1", "description": "Build", "status": "done"}]}
LIST = {"action": "list_files"}


def response(action, input_tokens=100, output_tokens=25, **extra):
    return SimpleNamespace(
        text=action if isinstance(action, str) else json.dumps(action),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        **extra,
    )


class ScriptedProvider:
    model = "scripted-model"

    def __init__(self, items, on_call=None):
        self.items = list(items)
        self.calls = []
        self.options = []
        self.on_call = on_call

    def complete(self, messages, **kwargs):
        self.calls.append(messages)
        self.options.append(kwargs)
        if self.on_call is not None:
            self.on_call(len(self.calls), messages, kwargs)
        item = self.items.pop(0) if self.items else LIST
        if callable(item) and not isinstance(item, dict):
            item = item(messages, kwargs)
        if isinstance(item, BaseException):
            raise item
        return item if isinstance(item, SimpleNamespace) else response(item)


def dead_pid():
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


class EngineTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace = os.path.join(self.temp_dir.name, "ws")
        os.makedirs(self.workspace)
        self.now = [1000.0]
        self.sleeps = []

    def tearDown(self):
        self.temp_dir.cleanup()

    def clock(self):
        return self.now[0]

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now[0] += seconds

    def config(self, **overrides):
        values = {
            "workspace_root": self.workspace,
            "directive": "Build a tested calculator",
            "model": "scripted-model",
            "max_steps": 100,
            "allow_host_commands": True,
            "legacy_projection": False,
            "retry_initial_seconds": 1,
            "retry_max_seconds": 10,
        }
        values.update(overrides)
        return EngineConfig(**values)

    def engine(self, provider, **overrides):
        on_event = overrides.pop("on_event", None)
        tools = overrides.pop("tools", None)
        return AutonomousEngine(
            self.config(**overrides),
            provider,
            sleep=self.sleep,
            clock=self.clock,
            on_event=on_event,
            tools=tools,
        )

    def disk_state(self):
        with open(os.path.join(self.workspace, ".sudarshan", "engine_state.json"), encoding="utf-8") as handle:
            return json.load(handle)

    def disk_events(self):
        with open(os.path.join(self.workspace, ".sudarshan", "events.jsonl"), encoding="utf-8") as handle:
            return [json.loads(line) for line in handle]


class TestBudget(EngineTestCase):
    def test_max_cost_requires_pricing(self):
        with self.assertRaisesRegex(ValueError, "max_cost_usd requires pricing"):
            AutonomousEngine(self.config(max_cost_usd=1.0), ScriptedProvider([]))
        AutonomousEngine(
            self.config(max_cost_usd=1.0, pricing=Pricing(input_per_million=1, output_per_million=2)),
            ScriptedProvider([]),
        )

    def test_retry_storm_with_reported_usage_cannot_exceed_max_cost(self):
        def failing(messages, kwargs):
            return ProviderError(
                "output limit reached",
                retryable=True,
                input_tokens=1500,
                output_tokens=kwargs["max_output_tokens"],
            )

        provider = ScriptedProvider([failing] * 50)
        engine = self.engine(
            provider,
            max_cost_usd=0.10,
            pricing=Pricing(input_per_million=Decimal("0.1"), output_per_million=Decimal("10")),
        )
        state = engine.run(max_new_steps=1)
        self.assertEqual(state["status"], "BUDGET_EXCEEDED")
        self.assertLessEqual(state["usage"]["cost_usd"], 0.10)
        self.assertGreaterEqual(len(provider.calls), 2)
        caps = [options["max_output_tokens"] for options in provider.options]
        self.assertEqual(caps, sorted(caps, reverse=True))
        self.assertLess(caps[-1], caps[0])
        retry_events = [event for event in self.disk_events() if event["kind"] == "provider_retry"]
        self.assertTrue(all("usage_delta" in event for event in retry_events))
        self.assertEqual(self.disk_state()["usage"]["cost_usd"], state["usage"]["cost_usd"])

    def test_cache_aware_cost_uses_pricing(self):
        provider = ScriptedProvider(
            [response(LIST, input_tokens=1000, output_tokens=50, cached_input_tokens=800, cache_write_input_tokens=100, reasoning_tokens=20)]
        )
        engine = self.engine(provider, pricing=PRICE_TABLE["bedrock:global.moonshotai.kimi-k3.1:default"])
        state = engine.run(max_new_steps=1)
        expected = (100 * 4 + 800 * 0.2 + 100 * 5 + 50 * 20) / 1_000_000
        self.assertAlmostEqual(state["usage"]["cost_usd"], expected, places=12)
        self.assertEqual(state["usage"]["cached_input_tokens"], 800)
        self.assertEqual(state["usage"]["cache_write_input_tokens"], 100)
        self.assertEqual(state["usage"]["reasoning_tokens"], 20)
        delta = state["recent_events"][-1]["usage_delta"]
        self.assertEqual(
            set(delta),
            {"input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens",
             "reasoning_tokens", "cost_usd", "latency_seconds"},
        )

    def test_budget_warning_fires_once_at_eighty_percent(self):
        def spend(messages, kwargs):
            return response(LIST, input_tokens=10, output_tokens=min(1000, kwargs["max_output_tokens"]))

        provider = ScriptedProvider([spend] * 40)
        engine = self.engine(
            provider,
            max_cost_usd=1.0,
            pricing=Pricing(input_per_million=0, output_per_million=100),
        )
        state = engine.run(max_new_steps=40)
        warnings = [event for event in self.disk_events() if event["kind"] == "budget_warning"]
        self.assertEqual(len(warnings), 1)
        self.assertGreaterEqual(warnings[0]["observation"]["cost_usd"], 0.8)
        self.assertEqual(state["status"], "BUDGET_EXCEEDED")
        self.assertLessEqual(state["usage"]["cost_usd"], 1.0)

    def test_ledger_cap_is_never_exceeded_across_retries_and_steps(self):
        ledger_path = os.path.join(self.temp_dir.name, "account", "ledger.json")
        SpendLedger(ledger_path, Decimal("0.05"))

        def alternate(index):
            def item(messages, kwargs):
                if index % 3 == 0:
                    return ProviderError("busy", retryable=True, input_tokens=50, output_tokens=10)
                return response(LIST, input_tokens=2000, output_tokens=min(400, kwargs["max_output_tokens"]))
            return item

        provider = ScriptedProvider([alternate(index) for index in range(200)])
        engine = self.engine(
            provider,
            ledger_path=ledger_path,
            ledger_label="grunt",
            pricing=Pricing(input_per_million=1, output_per_million=10),
            max_output_tokens_per_call=400,
        )
        state = engine.run(max_new_steps=200)
        summary = SpendLedger(ledger_path).summary()
        self.assertEqual(state["status"], "BUDGET_EXCEEDED")
        self.assertTrue(state["last_error"].startswith("ledger cap reached"))
        self.assertLessEqual(summary["spent_usd"], 0.05)
        self.assertEqual(summary["reserved_usd"], 0.0)
        self.assertAlmostEqual(summary["spent_usd"], state["usage"]["cost_usd"], places=9)
        self.assertEqual(summary["by_label"]["grunt"]["calls"], state["usage"]["provider_calls"])

    def test_ledger_reservation_failure_stops_before_any_call(self):
        ledger_path = os.path.join(self.temp_dir.name, "ledger.json")
        SpendLedger(ledger_path, Decimal("0.000001"))
        provider = ScriptedProvider([LIST])
        engine = self.engine(
            provider, ledger_path=ledger_path, pricing=Pricing(input_per_million=1, output_per_million=1)
        )
        state = engine.run(max_new_steps=1)
        self.assertEqual(state["status"], "BUDGET_EXCEEDED")
        self.assertTrue(state["last_error"].startswith("ledger cap reached"))
        self.assertEqual(provider.calls, [])

    def test_ledger_requires_pricing(self):
        with self.assertRaisesRegex(ValueError, "ledger_path requires pricing"):
            AutonomousEngine(
                self.config(ledger_path=os.path.join(self.temp_dir.name, "l.json")), ScriptedProvider([])
            )


class TestVerificationHardening(EngineTestCase):
    def write(self, name, content):
        path = os.path.join(self.workspace, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def test_stale_bytecode_cannot_satisfy_finish(self):
        calc = self.write("calc.py", "def add(a, b):\n    return a + b\n")
        self.write(
            "test_calc.py",
            "import unittest\nfrom calc import add\n\nclass T(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
        )
        subprocess.run([sys.executable, "-m", "compileall", "-q", "."], cwd=self.workspace, check=True)
        before = os.stat(calc)
        self.write("calc.py", "def add(a, b):\n    return a - b\n")
        os.utime(calc, ns=(before.st_atime_ns, before.st_mtime_ns))
        engine = self.engine(ScriptedProvider([PLAN_DONE, {"action": "finish", "summary": "done"}]))
        state = engine.run(max_new_steps=2)
        self.assertEqual(state["status"], "RUNNING")
        observation = state["recent_events"][-1]["observation"]
        self.assertIn("verification failed", observation["error"])
        self.assertEqual(observation["result"]["source"], "automatic")

    def test_zero_tests_fail_finish_unless_disabled(self):
        self.write("app.py", "VALUE = 1\n")
        self.write("tests/test_app.py", "def test_value():\n    assert False\n")
        actions = [PLAN_DONE, {"action": "finish", "summary": "done"}]
        state = self.engine(ScriptedProvider(actions)).run(max_new_steps=2)
        self.assertEqual(state["status"], "RUNNING")
        self.assertIn("zero tests", state["recent_events"][-1]["observation"]["error"])

    def test_zero_tests_allowed_when_disabled(self):
        self.write("app.py", "VALUE = 1\n")
        self.write("tests/test_app.py", "def test_value():\n    assert False\n")
        actions = [PLAN_DONE, {"action": "finish", "summary": "done"}]
        state = self.engine(ScriptedProvider(actions), fail_on_zero_tests=False).run(max_new_steps=2)
        self.assertEqual(state["status"], "COMPLETED")

    def test_operator_commands_skip_the_model_allowlist_and_are_checked_at_construction(self):
        script = self.write("ci_check.py", "raise SystemExit(0)\n")
        state = self.engine(
            ScriptedProvider([PLAN_DONE, {"action": "finish", "summary": "done"}]),
            required_verification_commands=((sys.executable, script),),
            auto_verification=False,
        ).run(max_new_steps=2)
        self.assertEqual(state["status"], "COMPLETED")
        self.assertEqual(state["completion"]["verification"][0]["source"], "required")
        with self.assertRaises(ValueError):
            self.config(required_verification_commands=(("bash", ""),))
        with self.assertRaises(ValueError):
            self.config(required_verification_commands=("bash ci.sh",))

    def test_verification_timeout_applies_to_finish_commands(self):
        state = self.engine(
            ScriptedProvider(
                [
                    PLAN_DONE,
                    {"action": "set_verification", "commands": [[sys.executable, "-c", "import time; time.sleep(5)"]]},
                    {"action": "finish", "summary": "done"},
                ]
            ),
            auto_verification=False,
            verification_timeout_seconds=0.5,
        ).run(max_new_steps=3)
        result = state["recent_events"][-1]["observation"]["result"]
        self.assertTrue(result["timed_out"])
        self.assertEqual(state["status"], "RUNNING")


class TestRobustness(EngineTestCase):
    def test_malformed_actions_never_crash_and_usage_persists(self):
        self.engine(ScriptedProvider([])).tools.write_file("a.txt", "abc")
        actions = [
            {"action": "read_file", "path": "a.txt", "max_chars": None},
            {"action": "read_file", "path": "a.txt", "max_chars": [1]},
            {"action": "set_plan", "tasks": [{"id": "T1", "description": "x", "status": ["done"]}]},
            {"action": "set_plan", "tasks": [{"id": "T1", "description": "x", "status": {"a": 1}}]},
            "not json at all",
            {"action": "edit_file", "path": "a.txt", "old_text": "a", "new_text": "b", "expected_replacements": True},
            {"action": "list_files", "path": None},
            {"action": "remember", "note": "x" * 600},
            PLAN,
            {"action": "write_file", "path": "package.json", "content": "[]"},
            {"action": "write_file", "path": "enterprise_state/BLACKBOARD_STATUS.json", "content": "[]"},
            {"action": "write_file", "path": "enterprise_state/STRIKE_LEDGER.json", "content": "[]"},
            PLAN_DONE,
            {"action": "set_verification", "commands": [[sys.executable, "-c", "pass"]]},
            {"action": "finish", "summary": "done"},
        ]
        engine = self.engine(ScriptedProvider(actions), legacy_projection=True)
        for index in range(len(actions)):
            state = engine.run(max_new_steps=1)
            on_disk = self.disk_state()
            self.assertEqual(on_disk["step"], index + 1)
            self.assertEqual(on_disk["usage"]["input_tokens"], 100 * (index + 1))
        observations = [event["observation"] for event in self.disk_events() if event["kind"] == "model_action"]
        self.assertTrue(observations[0]["ok"])
        self.assertEqual(observations[0]["result"]["content"], "abc")
        for index in range(1, 8):
            self.assertFalse(observations[index]["ok"], index)
        self.assertEqual(state["status"], "COMPLETED")
        with open(os.path.join(self.workspace, "enterprise_state", "BLACKBOARD_STATUS.json")) as handle:
            self.assertEqual(json.load(handle)["status"], "COMPLETED")

    def test_projection_failures_are_events_and_do_not_stop_the_run(self):
        engine = self.engine(ScriptedProvider([LIST, LIST, LIST]), legacy_projection=True)
        with mock.patch.object(engine.protocol, "sync", side_effect=RuntimeError("disk said no")):
            state = engine.run(max_new_steps=3)
        self.assertEqual(state["step"], 3)
        errors = [event for event in self.disk_events() if event["kind"] == "projection_error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("disk said no", errors[0]["observation"]["error"])

    def test_legacy_projection_off_writes_no_legacy_files(self):
        self.engine(ScriptedProvider([PLAN])).run(max_new_steps=1)
        self.assertEqual(sorted(os.listdir(self.workspace)), [".sudarshan"])

    def test_legacy_projection_uses_legacy_vocabulary_and_effective_budget(self):
        provider = ScriptedProvider([{"action": "request_human", "question": "Which region?"}])
        engine = self.engine(
            provider,
            legacy_projection=True,
            max_cost_usd=42.0,
            pricing=Pricing(input_per_million=0, output_per_million=1),
        )
        engine.run(max_new_steps=1)
        with open(os.path.join(self.workspace, "enterprise_state", "BLACKBOARD_STATUS.json")) as handle:
            blackboard = json.load(handle)
        self.assertEqual(blackboard["status"], "BLOCKED_AWAITING_HUMAN")
        self.assertEqual(blackboard["blocker_description"], "Which region?")
        self.assertEqual(blackboard["metadata"]["budget"]["max_session_token_burn_usd"], 42.0)

    def test_usage_is_saved_before_dispatch_and_interrupted_actions_are_reported(self):
        class Interrupting:
            name = "slow_tool"
            prompt_example = '{"action":"slow_tool"}'
            requires_plan = False

            def validate(self, action):
                return None

            def run(self, action, ctx):
                raise KeyboardInterrupt

        provider = ScriptedProvider([{"action": "slow_tool"}, LIST])
        engine = self.engine(provider, tools={"slow_tool": Interrupting()})
        state = engine.run(max_new_steps=1)
        self.assertEqual(state["status"], "PAUSED")
        on_disk = self.disk_state()
        self.assertEqual(on_disk["usage"]["input_tokens"], 100)
        self.assertEqual(on_disk["step"], 1)
        self.assertEqual(on_disk["in_flight"]["action"]["action"], "slow_tool")
        state = engine.run(max_new_steps=1)
        interrupted = [event for event in state["recent_events"] if event["observation"].get("interrupted")]
        self.assertEqual(len(interrupted), 1)
        self.assertIsNone(state["in_flight"])
        self.assertEqual(state["step"], 2)


class TestReopen(EngineTestCase):
    def test_reopen_after_max_steps_continues_and_limits_persist(self):
        engine = self.engine(ScriptedProvider([LIST] * 10), max_steps=2)
        self.assertEqual(engine.run()["status"], "MAX_STEPS")
        with self.assertRaisesRegex(ValueError, "max_steps above"):
            engine.reopen()
        engine.reopen(max_steps=4, reason="operator granted more steps")
        state = engine.run()
        self.assertEqual(state["status"], "MAX_STEPS")
        self.assertEqual(state["step"], 4)
        self.assertEqual(state["limits"]["max_steps"], 4)
        reopened = [event for event in self.disk_events() if event["kind"] == "reopened"]
        self.assertEqual(reopened[0]["observation"]["from"], "MAX_STEPS")
        self.assertEqual(reopened[0]["observation"]["reason"], "operator granted more steps")
        engine.reopen(max_steps=6)
        resumed = self.engine(ScriptedProvider([LIST] * 10), max_steps=2)
        self.assertEqual(resumed.run()["step"], 6)

    def test_reopen_after_budget_exceeded_continues(self):
        engine = self.engine(ScriptedProvider([LIST] * 5), max_output_tokens=30)
        state = engine.run()
        self.assertEqual(state["status"], "BUDGET_EXCEEDED")
        steps = state["step"]
        engine.reopen(max_output_tokens=10_000)
        state = engine.run(max_new_steps=2)
        self.assertEqual(state["status"], "RUNNING")
        self.assertEqual(state["step"], steps + 2)

    def test_reopen_after_failed_continues_with_a_new_provider(self):
        engine = self.engine(ScriptedProvider([ProviderError("bad key", status_code=401)]))
        self.assertEqual(engine.run()["status"], "FAILED")
        engine.reopen(reason="rotated key")
        resumed = self.engine(ScriptedProvider([PLAN]))
        state = resumed.run(max_new_steps=1)
        self.assertEqual(state["status"], "RUNNING")
        self.assertEqual(state["plan"][0]["id"], "T1")

    def test_completed_and_running_builds_cannot_be_reopened(self):
        engine = self.engine(
            ScriptedProvider(
                [PLAN_DONE, {"action": "set_verification", "commands": [[sys.executable, "-c", "pass"]]},
                 {"action": "finish", "summary": "done"}]
            ),
            auto_verification=False,
        )
        engine.run(max_new_steps=1)
        with self.assertRaisesRegex(ValueError, "only FAILED"):
            engine.reopen(max_steps=10)
        self.assertEqual(engine.run()["status"], "COMPLETED")
        with self.assertRaisesRegex(ValueError, "final"):
            engine.reopen(max_steps=500)

    def test_resume_overrides_persist_in_state_limits(self):
        self.engine(ScriptedProvider([LIST] * 2), max_steps=5).run(max_new_steps=1)
        overridden = self.engine(ScriptedProvider([LIST] * 2), max_steps=8)
        self.assertEqual(overridden.run(max_new_steps=1)["limits"]["max_steps"], 8)
        same = self.engine(ScriptedProvider([LIST] * 2), max_steps=8)
        self.assertEqual(same.run(max_new_steps=1)["limits"]["max_steps"], 8)


class TestContext(EngineTestCase):
    def test_human_answer_and_notes_survive_many_later_events(self):
        provider = ScriptedProvider(
            [{"action": "request_human", "question": "Which region?"}]
            + [{"action": "remember", "note": "Use SQLite for storage"}]
            + [LIST] * 20
        )
        engine = self.engine(provider)
        engine.run(max_new_steps=1)
        engine.provide_human_input("Use eu-west-1 " + "x" * 3000)
        for _ in range(5):
            engine.run(max_new_steps=1)
            provider.items.insert(0, ProviderError("busy", retryable=True))
        engine.run(max_new_steps=17)
        snapshot = json.loads(provider.calls[-1][1]["content"].split("\n", 1)[1])
        self.assertEqual(len(engine.state["human_answers"]), 1)
        answer = snapshot["human_answers"][0]
        self.assertEqual(answer["question"], "Which region?")
        self.assertTrue(answer["answer"].startswith("Use eu-west-1"))
        self.assertEqual(len(answer["answer"]), 2000)
        self.assertEqual(snapshot["notes"][0]["note"], "Use SQLite for storage")
        self.assertNotIn("human_input", [event["kind"] for event in snapshot["recent_events"]])
        self.assertEqual({event["kind"] for event in snapshot["recent_events"]}, {"model_action"})

    def test_notes_are_bounded_by_notes_limit(self):
        provider = ScriptedProvider([{"action": "remember", "note": f"note {index}"} for index in range(5)])
        state = self.engine(provider, notes_limit=3).run(max_new_steps=5)
        self.assertEqual([item["note"] for item in state["notes"]], ["note 2", "note 3", "note 4"])

    def test_prompt_stays_under_max_prompt_chars_with_large_outputs(self):
        big = [sys.executable, "-c", "print('y' * 30000); import sys; print('z' * 30000, file=sys.stderr)"]
        provider = ScriptedProvider([PLAN] + [{"action": "run_command", "argv": big}] * 18 + [LIST])
        engine = self.engine(provider, max_prompt_chars=40_000)
        engine.run(max_new_steps=20)
        for messages in provider.calls:
            self.assertLessEqual(sum(len(item["content"]) for item in messages), 40_000)
        last = json.loads(provider.calls[-1][1]["content"].split("\n", 1)[1])
        self.assertIn("trimmed", last)
        self.assertTrue(last["recent_events"])
        self.assertLessEqual(engine.state["last_prompt"]["chars"], 40_000)

    def test_large_edit_and_argv_payloads_are_bounded_in_events(self):
        engine = self.engine(
            ScriptedProvider(
                [
                    PLAN,
                    {"action": "write_file", "path": "a.txt", "content": "A" * 50_000},
                    {"action": "edit_file", "path": "a.txt", "old_text": "A" * 50_000, "new_text": "B" * 50_000},
                    {"action": "run_command", "argv": [sys.executable, "-c", "pass", "q" * 50_000]},
                    {"action": "request_human", "question": "Q" * 50_000},
                ]
            )
        )
        engine.run(max_new_steps=5)
        for line in open(os.path.join(self.workspace, ".sudarshan", "events.jsonl"), encoding="utf-8"):
            self.assertLess(len(line), 30_000)
        edit = [e for e in self.disk_events() if (e.get("action") or {}).get("action") == "edit_file"][0]
        self.assertTrue(edit["action"]["old_text_truncated"])
        self.assertTrue(edit["action"]["new_text_truncated"])


class TestLeaseInTheEngine(EngineTestCase):
    def lock_path(self):
        return os.path.join(self.workspace, ".sudarshan", "engine_run.lock")

    def test_dead_pid_lock_is_taken_over_immediately(self):
        engine = self.engine(ScriptedProvider([LIST]))
        with open(self.lock_path(), "w", encoding="utf-8") as handle:
            json.dump(
                {"pid": dead_pid(), "hostname": socket.gethostname(), "token": "dead",
                 "acquired_at": time.time(), "expires_at": time.time() + 3600},
                handle,
            )
        started = time.monotonic()
        state = engine.run(max_new_steps=1)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(state["step"], 1)
        self.assertFalse(os.path.exists(self.lock_path()))

    def test_lost_lease_stops_without_overwriting_newer_state(self):
        def steal(index, messages, kwargs):
            if index == 2:
                state_path = os.path.join(self.workspace, ".sudarshan", "engine_state.json")
                with open(state_path, encoding="utf-8") as handle:
                    newer = json.load(handle)
                newer["written_by"] = "newer-owner"
                with open(state_path, "w", encoding="utf-8") as handle:
                    json.dump(newer, handle)
                with open(self.lock_path(), "w", encoding="utf-8") as handle:
                    json.dump({"pid": os.getpid(), "hostname": "other", "token": "thief",
                               "acquired_at": time.time(), "expires_at": time.time() + 3600}, handle)

        engine = self.engine(ScriptedProvider([LIST] * 5, on_call=steal))
        with self.assertRaises(EngineLeaseLost):
            engine.run(max_new_steps=5)
        on_disk = self.disk_state()
        self.assertEqual(on_disk["written_by"], "newer-owner")
        self.assertEqual(on_disk["step"], 1)
        with open(self.lock_path(), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["token"], "thief")

    def test_two_processes_exclude_each_other(self):
        script = textwrap.dedent(
            """
            import json, sys, time
            sys.path.insert(0, sys.argv[1])
            from types import SimpleNamespace
            from autonomous_engine import AutonomousEngine, EngineConfig

            class Slow:
                model = "scripted-model"
                def complete(self, messages, **kwargs):
                    print("calling", flush=True)
                    time.sleep(4)
                    return SimpleNamespace(text=json.dumps({"action": "list_files"}), input_tokens=1, output_tokens=1)

            config = EngineConfig(workspace_root=sys.argv[2], directive="Build a tested calculator",
                                  model="scripted-model", legacy_projection=False)
            AutonomousEngine(config, Slow()).run(max_new_steps=1)
            """
        )
        child = subprocess.Popen(
            [sys.executable, "-c", script, ROOT, self.workspace], stdout=subprocess.PIPE, text=True
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), "calling")
            with self.assertRaises(EngineBusyError):
                AutonomousEngine(self.config(), ScriptedProvider([LIST])).run(max_new_steps=1)
        finally:
            child.wait(timeout=60)
            child.stdout.close()
        self.assertEqual(child.returncode, 0)
        state = AutonomousEngine(self.config(), ScriptedProvider([LIST])).run(max_new_steps=1)
        self.assertEqual(state["step"], 2)


class TestStopAndRuntime(EngineTestCase):
    def test_request_stop_pauses_before_the_next_call_and_resume_continues(self):
        provider = ScriptedProvider([LIST] * 5)
        engine = self.engine(provider)
        engine.run(max_new_steps=1)
        engine.request_stop()
        self.assertTrue(os.path.isfile(os.path.join(self.workspace, ".sudarshan", "STOP")))
        state = engine.run()
        self.assertEqual(state["status"], "PAUSED")
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(state["recent_events"][-1]["kind"], "stop_requested")
        self.assertFalse(os.path.exists(os.path.join(self.workspace, ".sudarshan", "STOP")))
        state = engine.run(max_new_steps=2)
        self.assertEqual(state["status"], "RUNNING")
        self.assertEqual(state["step"], 3)

    def test_stop_file_from_another_process_is_honored_mid_run(self):
        stop_path = os.path.join(self.workspace, ".sudarshan", "STOP")

        def write_stop(index, messages, kwargs):
            if index == 2:
                with open(stop_path, "w") as handle:
                    handle.write("{}")

        provider = ScriptedProvider([LIST] * 10, on_call=write_stop)
        state = self.engine(provider).run()
        self.assertEqual(state["status"], "PAUSED")
        self.assertEqual(state["step"], 2)

    def test_max_runtime_pauses_cleanly_and_resume_continues(self):
        def tick(index, messages, kwargs):
            self.now[0] += 10

        provider = ScriptedProvider([LIST] * 10, on_call=tick)
        engine = self.engine(provider)
        state = engine.run(max_runtime_seconds=25)
        self.assertEqual(state["status"], "PAUSED")
        self.assertEqual(state["step"], 3)
        self.assertEqual(state["recent_events"][-1]["kind"], "paused")
        self.assertIn("max_runtime_seconds", state["recent_events"][-1]["observation"]["reason"])
        state = engine.run(max_new_steps=2)
        self.assertEqual((state["status"], state["step"]), ("RUNNING", 5))

    def test_runtime_limit_during_retry_backoff_keeps_the_scheduled_retry(self):
        provider = ScriptedProvider(
            [ProviderError("slow down", status_code=429, retryable=True, retry_after_seconds=100), LIST]
        )
        engine = self.engine(provider, retry_max_seconds=200)
        state = engine.run(max_runtime_seconds=50)
        self.assertEqual(state["status"], "PAUSED")
        self.assertEqual(self.sleeps, [])
        self.assertEqual(state["retry"]["next_retry_at"], 1100.0)
        state = engine.run(max_new_steps=1)
        self.assertEqual(self.sleeps, [100.0])
        self.assertEqual((state["status"], state["step"]), ("RUNNING", 1))

    def test_resume_resets_the_retry_window(self):
        transient = ProviderError("busy", status_code=503, retryable=True)
        provider = ScriptedProvider([transient, KeyboardInterrupt(), transient, LIST])
        engine = self.engine(provider, max_retry_elapsed_seconds=60)
        self.assertEqual(engine.run(max_new_steps=1)["status"], "PAUSED")
        self.now[0] += 7 * 3600
        state = engine.run(max_new_steps=1)
        self.assertEqual(state["status"], "RUNNING")
        self.assertEqual(state["step"], 1)
        self.assertEqual(state["retry"]["total_retries"], 2)


class TestEvents(EngineTestCase):
    def test_on_event_receives_events_and_status_changes(self):
        received = []
        provider = ScriptedProvider(
            [ProviderError("busy", retryable=True, input_tokens=7, output_tokens=0),
             {"action": "request_human", "question": "Which region?"}]
        )
        engine = self.engine(provider, on_event=received.append)
        engine.run()
        kinds = [event["kind"] for event in received]
        self.assertIn("provider_retry", kinds)
        self.assertIn("model_action", kinds)
        transitions = [(event["from"], event["to"]) for event in received if event["kind"] == "status"]
        self.assertIn(("READY", "RUNNING"), transitions)
        self.assertIn(("RUNNING", "WAITING_RETRY"), transitions)
        self.assertEqual(transitions[-1], ("RUNNING", "WAITING_HUMAN"))
        recorded = [event for event in received if event["kind"] != "status"]
        self.assertEqual(recorded, self.disk_events())
        for event in recorded:
            self.assertIn("usage_total", event)
            self.assertIn("status", event)
        retry = [event for event in recorded if event["kind"] == "provider_retry"][0]
        self.assertEqual(retry["usage_delta"]["input_tokens"], 7)
        action = [event for event in recorded if event["kind"] == "model_action"][0]
        self.assertEqual(action["status"], "WAITING_HUMAN")
        self.assertEqual(action["usage_total"], engine.state["usage"])

    def test_events_without_provider_usage_omit_usage_delta(self):
        provider = ScriptedProvider([ProviderError("busy", retryable=True), LIST])
        engine = self.engine(provider, max_steps=1)
        engine.run()
        for event in self.disk_events():
            if event["kind"] in {"provider_retry", "max_steps"}:
                self.assertNotIn("usage_delta", event)
            if event["kind"] == "model_action":
                self.assertIn("usage_delta", event)

    def test_a_raising_callback_never_stops_the_run(self):
        def explode(_event):
            raise RuntimeError("observer bug")

        state = self.engine(ScriptedProvider([LIST, LIST, LIST]), on_event=explode).run(max_new_steps=3)
        self.assertEqual((state["status"], state["step"]), ("RUNNING", 3))


class TestSchemaMigration(EngineTestCase):
    def test_schema_1_state_migrates_and_resumes(self):
        directive = "Build a tested calculator"
        import hashlib

        legacy = {
            "schema_version": 1,
            "engine_id": "engine_legacy0000000",
            "created_at": "2026-07-18T00:00:00+00:00",
            "updated_at": "2026-07-18T00:00:00+00:00",
            "status": "RUNNING",
            "directive": directive,
            "directive_sha256": hashlib.sha256(directive.encode("utf-8")).hexdigest(),
            "model": "scripted-model",
            "step": 3,
            "event_count": 4,
            "plan": [{"id": "T1", "description": "Build", "status": "in_progress", "depends_on": []}],
            "verification_commands": [],
            "required_verification_commands": [],
            "usage": {"input_tokens": 300, "output_tokens": 75, "cost_usd": 0.0},
            "retry": {"consecutive_retries": 0, "total_retries": 0, "next_retry_at": None,
                      "first_retry_at": None, "last_error": None},
            "human_request": None,
            "completion": None,
            "last_error": None,
            "recent_events": [
                {"event_id": 4, "timestamp": "2026-07-18T00:00:00+00:00", "step": 3, "kind": "human_input",
                 "action": None, "observation": {"ok": True, "question": "Region?", "input": "eu-west-1"}}
            ],
            "limits": {"max_steps": 100, "max_cost_usd": None, "max_input_tokens": None,
                       "max_output_tokens": None, "max_output_tokens_per_call": 8192},
        }
        os.makedirs(os.path.join(self.workspace, ".sudarshan"))
        with open(os.path.join(self.workspace, ".sudarshan", "engine_state.json"), "w") as handle:
            json.dump(legacy, handle)
        loaded = AutonomousEngine.load_state(self.workspace)
        self.assertEqual(loaded["schema_version"], 2)
        provider = ScriptedProvider([LIST])
        state = self.engine(provider).run(max_new_steps=1)
        self.assertEqual(state["step"], 4)
        on_disk = self.disk_state()
        self.assertEqual(on_disk["schema_version"], 2)
        self.assertEqual(on_disk["migrated_from_schema"], 1)
        self.assertEqual(on_disk["usage"]["input_tokens"], 400)
        self.assertEqual(on_disk["usage"]["cached_input_tokens"], 0)
        self.assertEqual(on_disk["human_answers"][0]["answer"], "eu-west-1")
        snapshot = json.loads(provider.calls[0][1]["content"].split("\n", 1)[1])
        self.assertEqual(snapshot["human_answers"][0]["question"], "Region?")

    def test_unknown_schema_is_rejected(self):
        os.makedirs(os.path.join(self.workspace, ".sudarshan"))
        with open(os.path.join(self.workspace, ".sudarshan", "engine_state.json"), "w") as handle:
            json.dump({"schema_version": 99}, handle)
        with self.assertRaisesRegex(ValueError, "schema"):
            AutonomousEngine(self.config(), ScriptedProvider([]))


if __name__ == "__main__":
    unittest.main()
