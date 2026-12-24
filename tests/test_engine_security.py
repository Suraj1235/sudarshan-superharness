"""Engine-level safety: reserved paths, git guard, environment, plug-ins, command_user."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import autonomous_engine
from autonomous_engine import AutonomousEngine, EngineConfig


def response(action, input_tokens=100, output_tokens=25):
    return SimpleNamespace(
        text=json.dumps(action), input_tokens=input_tokens, output_tokens=output_tokens
    )


class ScriptedProvider:
    model = "scripted-model"

    def __init__(self, actions):
        self.actions = list(actions)
        self.calls = []

    def complete(self, messages, **kwargs):
        self.calls.append(messages)
        item = self.actions.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item if isinstance(item, SimpleNamespace) else response(item)


PLAN = {
    "action": "set_plan",
    "tasks": [{"id": "T1", "description": "Build", "status": "in_progress"}],
}
PLAN_DONE = {
    "action": "set_plan",
    "tasks": [{"id": "T1", "description": "Build", "status": "done"}],
}


class EngineTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace = os.path.join(self.temp_dir.name, "ws")
        os.makedirs(self.workspace)

    def tearDown(self):
        self.temp_dir.cleanup()

    def config(self, **overrides):
        values = {
            "workspace_root": self.workspace,
            "directive": "Build a tested calculator",
            "model": "scripted-model",
            "max_steps": 50,
            "allow_host_commands": True,
            "legacy_projection": False,
        }
        values.update(overrides)
        return EngineConfig(**values)

    def run_actions(self, actions, *, tools=None, **overrides):
        provider = ScriptedProvider(actions)
        engine = AutonomousEngine(self.config(**overrides), provider, tools=tools)
        state = engine.run(max_new_steps=len(actions))
        return engine, provider, state

    @staticmethod
    def observations(state, kind="model_action"):
        return [event["observation"] for event in state["recent_events"] if event["kind"] == kind]


class TestReservedPathsThroughTheEngine(EngineTestCase):
    def test_traversal_into_state_and_git_is_an_error_observation(self):
        os.makedirs(os.path.join(self.workspace, ".git"))
        engine, _provider, state = self.run_actions(
            [
                PLAN,
                {"action": "write_file", "path": "a/../.sudarshan/events.jsonl", "content": "forged"},
                {"action": "delete_file", "path": "a/../.sudarshan/engine_state.json"},
                {"action": "write_file", "path": ".git/config", "content": "[alias]\n"},
                {"action": "edit_file", "path": "x/../.sudarshan/events.jsonl", "old_text": "{", "new_text": "["},
            ]
        )
        results = self.observations(state)[1:]
        self.assertEqual([item["ok"] for item in results], [False, False, False, False])
        self.assertTrue(all("reserved" in item["error"] for item in results))
        self.assertEqual(state["status"], "RUNNING")
        with open(os.path.join(self.workspace, ".sudarshan", "events.jsonl"), encoding="utf-8") as handle:
            lines = [json.loads(line) for line in handle]
        self.assertEqual(len(lines), 5)
        self.assertFalse(os.path.exists(os.path.join(self.workspace, ".git", "config")))

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_symlink_to_outside_directory_is_blocked(self):
        outside = os.path.join(self.temp_dir.name, "outside")
        os.makedirs(outside)
        os.symlink(outside, os.path.join(self.workspace, "link"))
        _engine, _provider, state = self.run_actions(
            [PLAN, {"action": "write_file", "path": "link/escape.txt", "content": "x"}]
        )
        self.assertIn("outside", self.observations(state)[-1]["error"])
        self.assertEqual(os.listdir(outside), [])

    def test_custom_state_dir_inside_the_workspace_is_reserved_and_holds_engine_files(self):
        engine, _provider, state = self.run_actions(
            [PLAN, {"action": "write_file", "path": "agents/a7/engine_state.json", "content": "{}"}],
            state_dir="agents/a7",
        )
        self.assertIn("reserved", self.observations(state)[-1]["error"])
        state_dir = os.path.join(self.workspace, "agents", "a7")
        self.assertEqual(str(engine.state_dir), state_dir)
        for name in ("engine_state.json", "events.jsonl"):
            self.assertTrue(os.path.isfile(os.path.join(state_dir, name)))
        self.assertFalse(os.path.exists(os.path.join(self.workspace, ".sudarshan", "engine_state.json")))
        self.assertEqual(AutonomousEngine.load_state(self.workspace, "agents/a7")["step"], 2)
        self.assertIsNone(AutonomousEngine.load_state(self.workspace))

    def test_git_guard_applies_to_model_commands(self):
        _engine, _provider, state = self.run_actions(
            [
                PLAN,
                {"action": "run_command", "argv": ["git", "-C", ".", "reset", "--hard"]},
                {"action": "run_command", "argv": ["git", "--no-pager", "clean", "-fd"]},
                {"action": "set_verification", "commands": [["git", "push", "--force"]]},
            ]
        )
        for observation in self.observations(state)[1:]:
            self.assertFalse(observation["ok"])
            self.assertIn("blocked by policy", observation["error"])


class TestCommandEnvironmentThroughTheEngine(EngineTestCase):
    def test_secret_env_names_never_reach_commands_even_if_passed(self):
        script = (
            "import json, os; print(json.dumps({k: os.environ.get(k) for k in "
            "['AWS_BEARER_TOKEN_BEDROCK', 'SUDARSHAN_API_KEY', 'AZURE_FOUNDRY_KEY', 'PROJECT_FLAG', 'PATH']}))"
        )
        secrets = {
            "AWS_BEARER_TOKEN_BEDROCK": "bedrock-secret",
            "SUDARSHAN_API_KEY": "engine-secret",
            "AZURE_FOUNDRY_KEY": "foundry-secret",
            "PROJECT_FLAG": "on",
        }
        with mock.patch.dict(os.environ, secrets):
            _engine, _provider, state = self.run_actions(
                [PLAN, {"action": "run_command", "argv": [sys.executable, "-c", script]}],
                pass_env=("PROJECT_FLAG", "AWS_BEARER_TOKEN_BEDROCK"),
                secret_env_names=("AWS_BEARER_TOKEN_BEDROCK", "SUDARSHAN_API_KEY"),
            )
        seen = json.loads(self.observations(state)[-1]["result"]["stdout"])
        self.assertIsNone(seen["AWS_BEARER_TOKEN_BEDROCK"])
        self.assertIsNone(seen["SUDARSHAN_API_KEY"])
        self.assertIsNone(seen["AZURE_FOUNDRY_KEY"])
        self.assertEqual(seen["PROJECT_FLAG"], "on")
        self.assertEqual(seen["PATH"], os.environ["PATH"])
        events_text = open(os.path.join(self.workspace, ".sudarshan", "events.jsonl"), encoding="utf-8").read()
        for value in secrets.values():
            if value != "on":
                self.assertNotIn(value, events_text)


class EchoTool:
    name = "echo_tool"
    prompt_example = '{"action":"echo_tool","text":"hello"}'
    requires_plan = False

    def __init__(self):
        self.contexts = []

    def validate(self, action):
        if not isinstance(action.get("text"), str):
            raise ValueError("echo_tool requires text")

    def run(self, action, ctx):
        self.contexts.append(ctx)
        if action["text"] == "explode":
            raise RuntimeError("tool exploded")
        if action["text"] == "unserializable":
            return {"value": object()}
        if action["text"] == "bad-log":
            ctx.record("../escape", {"x": 1})
        ctx.record("echo_log", {"text": action["text"], "step": ctx.step})
        return {"echo": action["text"]}


class PlanTool(EchoTool):
    name = "plan_tool"
    prompt_example = '{"action":"plan_tool","text":"x"}'
    requires_plan = True


class TestPlugins(EngineTestCase):
    def test_custom_tool_runs_logs_and_is_listed_in_the_system_prompt(self):
        tool = EchoTool()
        engine, provider, state = self.run_actions(
            [{"action": "echo_tool", "text": "hi"}], tools={"echo_tool": tool}
        )
        self.assertEqual(self.observations(state)[-1], {"ok": True, "result": {"echo": "hi"}})
        self.assertIn(EchoTool.prompt_example, provider.calls[0][0]["content"])
        context = tool.contexts[0]
        self.assertEqual(context.workspace_root, os.path.abspath(self.workspace))
        self.assertEqual(context.state_dir, str(engine.state_dir))
        self.assertEqual(context.step, 1)
        with open(os.path.join(str(engine.state_dir), "echo_log.jsonl"), encoding="utf-8") as handle:
            self.assertEqual([json.loads(line) for line in handle], [{"text": "hi", "step": 1}])

    def test_validation_errors_exceptions_and_bad_results_become_observations(self):
        _engine, _provider, state = self.run_actions(
            [
                {"action": "echo_tool", "text": 5},
                {"action": "echo_tool", "text": "explode"},
                {"action": "echo_tool", "text": "unserializable"},
                {"action": "echo_tool", "text": "bad-log"},
            ],
            tools={"echo_tool": EchoTool()},
        )
        errors = [item["error"] for item in self.observations(state)]
        self.assertIn("requires text", errors[0])
        self.assertIn("tool exploded", errors[1])
        self.assertIn("JSON-serializable", errors[2])
        self.assertIn("invalid tool record name", errors[3])
        self.assertEqual(state["status"], "RUNNING")
        self.assertEqual(state["step"], 4)

    def test_requires_plan_is_honored(self):
        _engine, _provider, state = self.run_actions(
            [{"action": "plan_tool", "text": "x"}, PLAN, {"action": "plan_tool", "text": "x"}],
            tools={"plan_tool": PlanTool()},
        )
        observations = self.observations(state)
        self.assertIn("set_plan is required", observations[0]["error"])
        self.assertTrue(observations[2]["ok"])

    def test_allowed_actions_filters_built_ins_and_plugins(self):
        engine, provider, state = self.run_actions(
            [
                {"action": "echo_tool", "text": "hi"},
                {"action": "write_file", "path": "a.txt", "content": "x"},
                {"action": "list_files"},
            ],
            tools={"echo_tool": EchoTool()},
            allowed_actions=("list_files", "set_plan", "finish"),
        )
        observations = self.observations(state)
        self.assertIn("not allowed in this session", observations[0]["error"])
        self.assertIn("not allowed in this session", observations[1]["error"])
        self.assertTrue(observations[2]["ok"])
        system = provider.calls[0][0]["content"]
        self.assertNotIn('"action":"write_file"', system)
        self.assertNotIn("echo_tool", system)
        self.assertIn('"action":"list_files"', system)
        with self.assertRaisesRegex(ValueError, "unknown actions"):
            AutonomousEngine(self.config(allowed_actions=("teleport",)), ScriptedProvider([]))

    def test_writable_globs_limit_model_writes_but_not_the_completion_report(self):
        _engine, _provider, state = self.run_actions(
            [
                PLAN,
                {"action": "write_file", "path": "src/app.py", "content": "X = 1\n"},
                {"action": "write_file", "path": "README.md", "content": "nope"},
                PLAN_DONE,
                {"action": "set_verification", "commands": [[sys.executable, "-c", "pass"]]},
                {"action": "finish", "summary": "done"},
            ],
            writable_globs=("src/*",),
            auto_verification=False,
        )
        observations = self.observations(state)
        self.assertTrue(observations[1]["ok"])
        self.assertIn("not writable in this session", observations[2]["error"])
        self.assertEqual(state["status"], "COMPLETED")
        self.assertTrue(os.path.isfile(os.path.join(self.workspace, "COMPLETION_REPORT.md")))
        self.assertFalse(os.path.exists(os.path.join(self.workspace, "README.md")))

    def test_invalid_plugin_registrations_are_rejected(self):
        class Bad(EchoTool):
            name = "write_file"

        with self.assertRaisesRegex(ValueError, "collides"):
            AutonomousEngine(self.config(), ScriptedProvider([]), tools={"write_file": Bad()})
        with self.assertRaisesRegex(ValueError, "must equal"):
            AutonomousEngine(self.config(), ScriptedProvider([]), tools={"other_name": EchoTool()})


class TestPromptLayout(EngineTestCase):
    def test_role_and_pinned_context_are_in_the_system_message_and_directive_leads(self):
        provider = ScriptedProvider([{"action": "list_files"}])
        engine = AutonomousEngine(
            self.config(
                role_prompt="You are the red-team reviewer.",
                pinned_context=(("Contract", "GET /items returns 200"),),
            ),
            provider,
        )
        engine.run(max_new_steps=1)
        system, user = provider.calls[0][0]["content"], provider.calls[0][1]["content"]
        self.assertIn("\nROLE\nYou are the red-team reviewer.", system)
        self.assertIn("PINNED CONTEXT\n## Contract\nGET /items returns 200", system)
        self.assertLess(system.index("ROLE"), system.index("PINNED CONTEXT"))
        snapshot = json.loads(user.split("\n", 1)[1])
        self.assertEqual(
            list(snapshot)[:9],
            [
                "directive",
                "notes",
                "human_answers",
                "plan",
                "verification_policy",
                "step",
                "max_steps",
                "usage",
                "workspace",
            ],
        )
        self.assertEqual(provider.calls[0][0]["content"], engine.system_prompt)


@unittest.skipUnless(os.name == "posix" and hasattr(os, "geteuid"), "POSIX only")
class TestCommandUser(EngineTestCase):
    def test_command_user_requires_root(self):
        with mock.patch.object(autonomous_engine.os, "geteuid", return_value=1000):
            with self.assertRaisesRegex(ValueError, "root"):
                AutonomousEngine(self.config(command_user="nobody"), ScriptedProvider([]))

    def test_unknown_command_user_is_rejected(self):
        if os.geteuid() != 0:
            self.skipTest("requires root")
        with self.assertRaisesRegex(ValueError, "does not exist"):
            AutonomousEngine(self.config(command_user="no-such-user-sudarshan"), ScriptedProvider([]))

    def _nobody_python(self):
        if os.geteuid() != 0:
            self.skipTest("requires root")
        try:
            import pwd

            pwd.getpwnam("nobody")
        except KeyError:
            self.skipTest("user nobody does not exist")
        candidates = [sys.executable, shutil.which("python3", path="/usr/bin:/bin"), "/usr/bin/python3"]
        for candidate in candidates:
            if not candidate:
                continue
            try:
                probe = subprocess.run(
                    [candidate, "-c", "pass"], user=65534, cwd="/", capture_output=True, timeout=30
                )
            except OSError:
                continue
            if probe.returncode == 0:
                return candidate
        self.skipTest("no Python interpreter is executable by nobody")

    def test_model_commands_run_as_the_command_user_with_private_state(self):
        python = self._nobody_python()
        os.chmod(self.temp_dir.name, 0o755)
        os.chmod(self.workspace, 0o755)
        with open(os.path.join(self.workspace, "existing.txt"), "w") as handle:
            handle.write("from root\n")
        probe = (
            "import json, os\n"
            "open('made_by_command.txt', 'w').write('x')\n"
            "open(os.path.join(os.environ['HOME'], 'home.txt'), 'w').write('h')\n"
            "try:\n"
            "    open('/proc/%d/environ' % os.getppid()).read()\n"
            "    environ = 'readable'\n"
            "except OSError:\n"
            "    environ = 'denied'\n"
            "print(json.dumps({'uid': os.geteuid(), 'environ': environ, 'home': os.environ['HOME']}))\n"
        )
        engine, _provider, state = self.run_actions(
            [
                PLAN,
                {"action": "run_command", "argv": [python, "-c", probe]},
                {"action": "write_file", "path": "src/pkg/new.py", "content": "X = 1\n"},
                PLAN_DONE,
                {
                    "action": "set_verification",
                    "commands": [[python, "-c", "import os, sys; sys.exit(0 if os.geteuid() == 65534 else 3)"]],
                },
                {"action": "finish", "summary": "done"},
            ],
            command_user="nobody",
            auto_verification=False,
        )
        self.assertEqual(state["status"], "COMPLETED", state["recent_events"][-1])
        report = json.loads(self.observations(state)[1]["result"]["stdout"])
        state_dir = str(engine.state_dir)
        self.assertEqual(report["uid"], 65534)
        self.assertEqual(report["environ"], "denied")
        self.assertEqual(report["home"], os.path.join(state_dir, "home"))

        def owner(*parts):
            return os.lstat(os.path.join(self.workspace, *parts)).st_uid

        for parts in (("made_by_command.txt",), ("existing.txt",), ("src",), ("src", "pkg"), ("src", "pkg", "new.py")):
            with self.subTest(path=parts):
                self.assertEqual(owner(*parts), 65534)
        info = os.lstat(state_dir)
        self.assertEqual(info.st_uid, 0)
        self.assertEqual(stat.S_IMODE(info.st_mode) & 0o077, 0o011)
        home = os.lstat(os.path.join(state_dir, "home"))
        self.assertEqual((home.st_uid, stat.S_IMODE(home.st_mode)), (65534, 0o700))
        for name in ("engine_state.json", "events.jsonl"):
            path_info = os.lstat(os.path.join(state_dir, name))
            self.assertEqual((path_info.st_uid, stat.S_IMODE(path_info.st_mode)), (0, 0o600))


if __name__ == "__main__":
    unittest.main()
