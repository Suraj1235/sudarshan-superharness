#!/usr/bin/env python3
"""Tests for the Sudarshan MCP server (stdio JSON-RPC 2.0)."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

import mcp_server  # noqa: E402
from mcp_server import INVALID_PARAMS, METHOD_NOT_FOUND, McpServer  # noqa: E402
from protocol_assets import load_version  # noqa: E402

TOOL_NAMES = {
    "sudarshan_estimate",
    "sudarshan_build",
    "sudarshan_status",
    "sudarshan_events",
    "sudarshan_input",
    "sudarshan_resume",
    "sudarshan_stop",
    "sudarshan_reopen",
    "sudarshan_factory_status",
}


def write_json(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(value, handle)


def engine_state(**overrides):
    state = {
        "schema_version": 1,
        "engine_id": "engine_0123456789abcdef",
        "created_at": "2026-12-24T00:00:00+00:00",
        "updated_at": "2026-12-24T01:00:00+00:00",
        "status": "RUNNING",
        "directive": "Build a shop. " + "x" * 900,
        "directive_sha256": "0" * 64,
        "model": "test-model",
        "step": 7,
        "event_count": 30,
        "plan": [
            {"id": "T1", "description": "scaffold", "status": "done", "depends_on": []},
            {"id": "T2", "description": "api", "status": "in_progress", "depends_on": ["T1"]},
        ],
        "usage": {"input_tokens": 1000, "output_tokens": 200, "cost_usd": 0.12},
        "limits": {"max_steps": 50, "max_cost_usd": 2.0},
        "human_request": None,
        "completion": None,
        "last_error": None,
        "recent_events": [{"kind": "model_action"}],
    }
    state.update(overrides)
    return state


def factory_state(**overrides):
    state = {
        "schema_version": 1,
        "run_id": "factory_ab12cd34",
        "status": "RUNNING",
        "phase": "phase_2_execution",
        "phase_history": [{"phase": "phase_0_research", "started_at": "2026-12-24T00:00:00Z", "ended_at": None}],
        "gates": {"0": {"passed": True, "exit_code": 0, "checked_at": "2026-12-24T00:10:00Z", "checks": [["label", True, "ok"]]}},
        "agents": [{"agent_id": f"a{i}", "role": "grunt", "status": "done"} for i in range(60)],
        "signals": [{"at": "2026-12-24T00:20:00Z", "signal": "HAAS_REQUEST", "source": "taskmanager"}],
        "strikes": {"by_worker": {"N3": 1}, "staff_interventions": 0, "pm_rejections": 0},
        "human_request": None,
        "budget": {"cap_usd": 60.0, "spent_usd": 3.2, "by_phase": {}},
        "updated_at": "2026-12-24T00:30:00Z",
    }
    state.update(overrides)
    return state


class McpProcess:
    """Runs ``python -m mcp_server`` and exchanges newline-delimited messages."""

    def __init__(self, root, *extra):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        self.process = subprocess.Popen(
            [sys.executable, "-m", "mcp_server", "--workspace-root", root, *extra],
            cwd=REPO_ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self.lines = queue.Queue()
        self.stderr = []
        self._next_id = 0
        threading.Thread(target=self._pump, args=(self.process.stdout, self.lines), daemon=True).start()
        threading.Thread(target=self._drain, daemon=True).start()

    @staticmethod
    def _pump(stream, sink):
        for line in iter(stream.readline, b""):
            sink.put(line)
        sink.put(None)

    def _drain(self):
        for line in iter(self.process.stderr.readline, b""):
            self.stderr.append(line)

    def send_raw(self, text):
        self.process.stdin.write(text.encode("utf-8") + b"\n")
        self.process.stdin.flush()

    def send(self, message):
        self.send_raw(json.dumps(message))

    def receive(self, timeout=60):
        line = self.lines.get(timeout=timeout)
        if line is None:
            raise AssertionError("server closed stdout; stderr: " + b"".join(self.stderr).decode("utf-8", "replace"))
        return json.loads(line.decode("utf-8"))

    def request(self, method, params=None):
        self._next_id += 1
        message = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        response = self.receive()
        assert response.get("id") == self._next_id, response
        return response

    def call(self, name, arguments):
        return self.request("tools/call", {"name": name, "arguments": arguments})

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process.stdout.close()
        self.process.stderr.close()


def tool_payload(response):
    result = response["result"]
    assert result["content"][0]["type"] == "text"
    return json.loads(result["content"][0]["text"]), result["isError"]


class TestMcpOverStdio(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temp = tempfile.TemporaryDirectory()
        cls.root = os.path.realpath(cls._temp.name)
        cls.workspace = os.path.join(cls.root, "shop")
        state_dir = os.path.join(cls.workspace, ".sudarshan")
        write_json(os.path.join(state_dir, "engine_state.json"), engine_state())
        with open(os.path.join(state_dir, "events.jsonl"), "w", encoding="utf-8") as handle:
            for event_id in range(1, 31):
                handle.write(json.dumps({"event_id": event_id, "kind": "model_action", "observation": {"big": "y" * 5000}}) + "\n")
            handle.write("{broken\n")
        cls.factory_ws = os.path.join(cls.root, "factory")
        write_json(os.path.join(cls.factory_ws, ".sudarshan", "factory", "controller_state.json"), factory_state())
        cls.outside = tempfile.TemporaryDirectory()
        cls.server = McpProcess(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls.server.close()
        cls.outside.cleanup()
        cls._temp.cleanup()

    def test_initialize_negotiates_protocol_versions(self):
        for requested, expected in (("2025-03-26", "2025-03-26"), ("2025-06-18", "2025-06-18"), ("2024-11-05", "2025-06-18"), (None, "2025-06-18")):
            with self.subTest(requested=requested):
                params = {"capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
                if requested:
                    params["protocolVersion"] = requested
                result = self.server.request("initialize", params)["result"]
                self.assertEqual(result["protocolVersion"], expected)
                self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
                self.assertEqual(result["serverInfo"], {"name": "sudarshan", "version": load_version()})
        self.server.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(self.server.request("ping")["result"], {})

    def test_tools_list_describes_every_tool_with_a_schema(self):
        tools = self.server.request("tools/list", {})["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, TOOL_NAMES)
        for tool in tools:
            with self.subTest(tool=tool["name"]):
                schema = tool["inputSchema"]
                self.assertEqual(schema["type"], "object")
                self.assertFalse(schema["additionalProperties"])
                self.assertTrue(tool["description"])
                self.assertTrue(set(schema.get("required", [])) <= set(schema["properties"]))
                if tool["name"] != "sudarshan_estimate":
                    self.assertIn("workspace", schema["required"])

    def test_protocol_errors(self):
        self.assertEqual(self.server.request("resources/list")["error"]["code"], METHOD_NOT_FOUND)
        self.server.send_raw("this is not json")
        self.assertEqual(self.server.receive(), {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
        self.server.send({"jsonrpc": "2.0", "id": "x1"})
        self.assertEqual(self.server.receive()["error"]["code"], -32600)
        self.server.send({"id": "x2", "method": "ping"})
        response = self.server.receive()
        self.assertEqual((response["id"], response["error"]["code"]), ("x2", -32600))
        self.server.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
        self.server.send([{"jsonrpc": "2.0", "id": "b1", "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/x"}])
        self.assertEqual(self.server.receive(), [{"jsonrpc": "2.0", "id": "b1", "result": {}}])
        self.assertEqual(self.server.request("tools/call", {"name": "no_such_tool", "arguments": {}})["error"]["code"], INVALID_PARAMS)
        self.assertEqual(self.server.request("tools/call", ["not", "an", "object"])["error"]["code"], INVALID_PARAMS)

    def test_status_summarizes_engine_state(self):
        payload, is_error = tool_payload(self.server.call("sudarshan_status", {"workspace": "shop"}))
        self.assertFalse(is_error)
        self.assertTrue(payload["found"])
        self.assertEqual(payload["workspace"], self.workspace)
        self.assertEqual((payload["status"], payload["step"], payload["model"]), ("RUNNING", 7, "test-model"))
        self.assertEqual(len(payload["directive"]), 500)
        self.assertTrue(payload["directive_truncated"])
        self.assertEqual(payload["usage"]["cost_usd"], 0.12)
        self.assertEqual(payload["limits"]["max_cost_usd"], 2.0)
        self.assertEqual(payload["plan"]["by_status"], {"done": 1, "in_progress": 1})
        self.assertNotIn("recent_events", payload)
        absolute, _ = tool_payload(self.server.call("sudarshan_status", {"workspace": self.workspace}))
        self.assertEqual(absolute["step"], 7)

    def test_events_tail_after_and_limit(self):
        payload, _ = tool_payload(self.server.call("sudarshan_events", {"workspace": "shop"}))
        self.assertEqual(payload["count"], 30)
        self.assertFalse(payload["has_more"])
        self.assertEqual(payload["skipped_lines"], 1)
        tail, _ = tool_payload(self.server.call("sudarshan_events", {"workspace": "shop", "limit": 5}))
        self.assertEqual([event["event_id"] for event in tail["events"]], [26, 27, 28, 29, 30])
        self.assertTrue(tail["has_more"])
        self.assertLess(len(tail["events"][0]["observation"]["big"]), 2100)
        page, _ = tool_payload(self.server.call("sudarshan_events", {"workspace": "shop", "after": 10, "limit": 3}))
        self.assertEqual([event["event_id"] for event in page["events"]], [11, 12, 13])
        self.assertEqual(page["next_after"], 13)
        self.assertTrue(page["has_more"])
        done, _ = tool_payload(self.server.call("sudarshan_events", {"workspace": "shop", "after": 30}))
        self.assertEqual((done["count"], done["next_after"], done["has_more"]), (0, 30, False))
        for bad in ({"limit": 0}, {"limit": 501}, {"after": -1}, {"limit": "5"}, {"source": "other"}):
            with self.subTest(arguments=bad):
                self.assertEqual(self.server.call("sudarshan_events", {"workspace": "shop", **bad})["error"]["code"], INVALID_PARAMS)

    def test_factory_status(self):
        payload, is_error = tool_payload(self.server.call("sudarshan_factory_status", {"workspace": "factory"}))
        self.assertFalse(is_error)
        self.assertEqual((payload["run_id"], payload["phase"]), ("factory_ab12cd34", "phase_2_execution"))
        self.assertEqual(len(payload["agents"]), 50)
        self.assertEqual(payload["agent_count"], 60)
        self.assertEqual(payload["budget"]["cap_usd"], 60.0)
        missing, _ = tool_payload(self.server.call("sudarshan_factory_status", {"workspace": "shop"}))
        self.assertFalse(missing["found"])

    def test_stop_writes_stop_file_and_factory_inbox_request(self):
        payload, is_error = tool_payload(self.server.call("sudarshan_stop", {"workspace": "factory"}))
        self.assertFalse(is_error)
        self.assertTrue(os.path.isfile(os.path.join(self.factory_ws, ".sudarshan", "STOP")))
        inbox = os.path.join(self.factory_ws, ".sudarshan", "factory", "inbox")
        (name,) = os.listdir(inbox)
        self.assertRegex(name, r"^\d{13}-[0-9a-f]{8}\.json$")
        with open(os.path.join(inbox, name), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle), {"type": "stop"})
        self.assertEqual(payload["factory_inbox_file"], os.path.join(inbox, name))
        engine_only, _ = tool_payload(self.server.call("sudarshan_stop", {"workspace": "shop"}))
        self.assertIsNone(engine_only["factory_inbox_file"])
        self.assertTrue(os.path.isfile(os.path.join(self.workspace, ".sudarshan", "STOP")))

    def test_workspaces_are_confined_to_the_root(self):
        escapes = ["..", "../elsewhere", self.outside.name, os.path.join(self.root, "shop", "..", "..")]
        link = os.path.join(self.root, "sneaky-link")
        try:
            os.symlink(self.outside.name, link)
            escapes.append("sneaky-link")
        except (OSError, NotImplementedError):
            pass
        for tool in ("sudarshan_status", "sudarshan_events", "sudarshan_stop", "sudarshan_factory_status", "sudarshan_input", "sudarshan_reopen"):
            for workspace in escapes:
                with self.subTest(tool=tool, workspace=workspace):
                    arguments = {"workspace": workspace}
                    if tool == "sudarshan_input":
                        arguments["value"] = "yes"
                    response = self.server.call(tool, arguments)
                    self.assertEqual(response["error"]["code"], INVALID_PARAMS)
                    self.assertIn("inside the workspace root", response["error"]["message"])
        self.assertEqual(os.listdir(self.outside.name), [])

    def test_argument_validation_errors(self):
        cases = [
            ("sudarshan_status", {}),
            ("sudarshan_status", {"workspace": 5}),
            ("sudarshan_status", {"workspace": "shop", "extra": 1}),
            ("sudarshan_input", {"workspace": "shop"}),
            ("sudarshan_input", {"workspace": "shop", "value": ""}),
            ("sudarshan_reopen", {"workspace": "shop", "max_steps": 0}),
            ("sudarshan_reopen", {"workspace": "shop", "max_cost": -1}),
            ("sudarshan_resume", {"workspace": "shop", "allow_host_commands": False}),
            ("sudarshan_estimate", {}),
            ("sudarshan_estimate", {"idea": "a", "spec": "b"}),
            ("sudarshan_estimate", {"spec": "../outside.md"}),
            ("sudarshan_build", {"workspace": "new", "idea": "x", "model": "m"}),
            ("sudarshan_build", {"workspace": "new", "idea": "x", "model": "m", "allow_host_commands": False}),
        ]
        for tool, arguments in cases:
            with self.subTest(tool=tool, arguments=arguments):
                self.assertEqual(self.server.call(tool, arguments)["error"]["code"], INVALID_PARAMS)

    def test_missing_workspace_and_state_are_tool_errors(self):
        payload, is_error = tool_payload(self.server.call("sudarshan_status", {"workspace": "not-created"}))
        self.assertTrue(is_error)
        self.assertIn("does not exist", payload["error"])
        payload, is_error = tool_payload(self.server.call("sudarshan_resume", {"workspace": "factory"}))
        self.assertTrue(is_error)
        self.assertIn("no engine state", payload["error"])

    def test_estimate_uses_the_estimator(self):
        payload, is_error = tool_payload(
            self.server.call(
                "sudarshan_estimate",
                {"idea": "Build a dashboard with an API, a database, and tests", "model": "m-1", "input_price": 1, "output_price": 2},
            )
        )
        self.assertFalse(is_error)
        self.assertEqual(payload["model"], "m-1")
        self.assertEqual(payload["pricing"], {"input_per_million": 1.0, "output_per_million": 2.0})
        self.assertGreater(payload["ranges"]["total_tokens"]["likely"], 0)
        spec = os.path.join(self.root, "spec.md")
        with open(spec, "w", encoding="utf-8") as handle:
            handle.write("# Spec\n- REST API\n- frontend\n")
        from_file, _ = tool_payload(self.server.call("sudarshan_estimate", {"spec": "spec.md"}))
        self.assertEqual(from_file["brief"]["source_kind"], "spec")

    def test_reopen_returns_cli_output_and_exit_code(self):
        payload, is_error = tool_payload(self.server.call("sudarshan_reopen", {"workspace": "shop", "max_steps": 80, "max_cost": 4.5}))
        self.assertIsInstance(payload["exit_code"], int)
        self.assertEqual(is_error, payload["exit_code"] != 0)
        self.assertIsInstance(payload["stdout"], str)
        self.assertIsInstance(payload["stderr"], str)


class FakeProcess:
    def __init__(self, pid):
        self.pid = pid

    def poll(self):
        return 0


class TestMcpInProcess(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self._temp.name)
        self.launched = []
        self.ran = []
        self.run_result = {"exit_code": 0, "stdout": "Human input recorded.", "stderr": ""}
        self.server = McpServer(
            self.root,
            launcher=self.fake_launch,
            runner=self.fake_run,
            allowed_base_urls=["https://api.example.com/v1/"],
            allowed_api_key_envs=["TEAM_TOKEN"],
            python_executable="/usr/bin/python3-test",
        )

    def tearDown(self):
        self._temp.cleanup()

    def fake_launch(self, argv, *, cwd, log_path):
        self.launched.append({"argv": list(argv), "cwd": cwd, "log_path": log_path})
        return FakeProcess(4242)

    def fake_run(self, argv, *, cwd, timeout):
        self.ran.append({"argv": list(argv), "cwd": cwd, "timeout": timeout})
        return dict(self.run_result)

    def call(self, name, arguments):
        response = self.server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        )
        if "error" in response:
            return None, response["error"]
        payload, is_error = tool_payload(response)
        return (payload, is_error), None

    def ok(self, name, arguments):
        result, error = self.call(name, arguments)
        self.assertIsNone(error)
        payload, is_error = result
        self.assertFalse(is_error, payload)
        return payload

    def invalid(self, name, arguments, fragment=""):
        result, error = self.call(name, arguments)
        self.assertIsNotNone(error, result)
        self.assertEqual(error["code"], INVALID_PARAMS)
        self.assertIn(fragment, error["message"])

    def test_build_launches_a_detached_cli_with_whitelisted_options(self):
        payload = self.ok(
            "sudarshan_build",
            {
                "workspace": "shop",
                "idea": "-leading dash idea\nwith two lines",
                "model": "global.moonshotai.kimi-k3.1",
                "provider": "openai-compatible",
                "base_url": "http://127.0.0.1:11434/v1",
                "api_key_env": "OPENAI_API_KEY",
                "max_cost": 2.5,
                "input_price": 4,
                "output_price": 20.0,
                "max_steps": 60,
                "verify_commands": [["python", "-m", "pytest", "-q"], ["ruff", "check", "."]],
                "allow_host_commands": True,
            },
        )
        workspace = os.path.join(self.root, "shop")
        log_path = os.path.join(workspace, ".sudarshan", "mcp_build.log")
        self.assertEqual(payload, {"started": True, "pid": 4242, "log": log_path})
        (launch,) = self.launched
        self.assertEqual(os.path.realpath(launch["cwd"]), os.path.realpath(REPO_ROOT))
        self.assertTrue(os.path.isfile(os.path.join(launch["cwd"], "sudarshan_cli.py")))
        self.assertEqual(launch["log_path"], log_path)
        self.assertEqual(
            launch["argv"],
            [
                "/usr/bin/python3-test",
                "-m",
                "sudarshan_cli",
                "build",
                f"--workspace={workspace}",
                "--idea=-leading dash idea\nwith two lines",
                "--model=global.moonshotai.kimi-k3.1",
                "--provider=openai-compatible",
                "--base-url=http://127.0.0.1:11434/v1",
                "--api-key-env=OPENAI_API_KEY",
                "--max-cost=2.5",
                "--input-price=4",
                "--output-price=20.0",
                "--max-steps=60",
                '--verify-command-json=["python", "-m", "pytest", "-q"]',
                '--verify-command-json=["ruff", "check", "."]',
                "--allow-host-commands",
                "--yes",
                "--json",
            ],
        )
        self.assertTrue(os.path.isdir(os.path.join(workspace, ".sudarshan")))

    def test_build_from_spec_inside_root(self):
        spec = os.path.join(self.root, "docs", "spec.md")
        os.makedirs(os.path.dirname(spec))
        with open(spec, "w", encoding="utf-8") as handle:
            handle.write("spec")
        self.ok("sudarshan_build", {"workspace": "w", "spec": "docs/spec.md", "model": "m", "allow_host_commands": True})
        self.assertIn(f"--spec={spec}", self.launched[0]["argv"])
        outside = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False)
        outside.close()
        self.addCleanup(os.unlink, outside.name)
        self.invalid("sudarshan_build", {"workspace": "w2", "prd": outside.name, "model": "m", "allow_host_commands": True}, "inside the workspace root")
        self.invalid("sudarshan_build", {"workspace": "w2", "prd": "missing.md", "model": "m", "allow_host_commands": True}, "does not exist")

    def test_build_rejects_unsafe_or_invalid_options(self):
        base = {"workspace": "shop", "idea": "x", "model": "m", "allow_host_commands": True}
        self.invalid("sudarshan_build", {**base, "allow_host_commands": False}, "allow_host_commands must be true")
        self.invalid("sudarshan_build", {k: v for k, v in base.items() if k != "allow_host_commands"}, "allow_host_commands is required")
        self.invalid("sudarshan_build", {k: v for k, v in base.items() if k != "idea"}, "exactly one of idea, spec, or prd")
        self.invalid("sudarshan_build", {**base, "spec": "s.md"}, "exactly one")
        self.invalid("sudarshan_build", {**base, "base_url": "https://evil.example/v1"}, "--allow-base-url")
        self.invalid("sudarshan_build", {**base, "base_url": "file:///etc/passwd"}, "http or https")
        self.invalid("sudarshan_build", {**base, "base_url": "https://user:pw@api.example.com/v1"}, "credentials")
        self.invalid("sudarshan_build", {**base, "api_key_env": "GITHUB_TOKEN"}, "api_key_env")
        self.invalid("sudarshan_build", {**base, "api_key_env": "BAD NAME"}, "invalid format")
        self.invalid("sudarshan_build", {**base, "provider": "command"}, "command provider")
        self.invalid("sudarshan_build", {**base, "provider": "Bad Provider"}, "invalid format")
        self.invalid("sudarshan_build", {**base, "model": "m\n--yes"}, "invalid format")
        self.invalid("sudarshan_build", {**base, "verify_commands": [[]]}, "verify_commands[0]")
        self.invalid("sudarshan_build", {**base, "verify_commands": ["pytest"]}, "must be an array")
        self.invalid("sudarshan_build", {**base, "provider_command_json": "[]"}, "unknown argument")
        self.invalid("sudarshan_build", {**base, "max_steps": 1.5}, "integer")
        self.invalid("sudarshan_build", {**base, "max_cost": True}, "number")
        self.invalid("sudarshan_build", {**base, "workspace": "../escape"}, "inside the workspace root")
        self.assertEqual(self.launched, [])

    def test_build_allows_operator_listed_endpoints_and_key_names(self):
        base = {"workspace": "shop", "idea": "x", "model": "m", "allow_host_commands": True}
        self.ok("sudarshan_build", {**base, "base_url": "https://API.example.com/v1", "api_key_env": "TEAM_TOKEN"})
        self.ok("sudarshan_build", {**base, "workspace": "shop2", "api_key_env": "AWS_BEARER_TOKEN_BEDROCK", "base_url": "http://localhost:8000"})
        self.assertIn("--base-url=https://API.example.com/v1", self.launched[0]["argv"])
        self.assertIn("--api-key-env=AWS_BEARER_TOKEN_BEDROCK", self.launched[1]["argv"])

    def test_build_refuses_existing_engine_state(self):
        write_json(os.path.join(self.root, "shop", ".sudarshan", "engine_state.json"), engine_state())
        (payload, is_error), error = self.call("sudarshan_build", {"workspace": "shop", "idea": "x", "model": "m", "allow_host_commands": True})
        self.assertIsNone(error)
        self.assertTrue(is_error)
        self.assertIn("sudarshan_resume", payload["error"])
        self.assertEqual(self.launched, [])

    def test_resume_launches_detached_and_checks_state(self):
        state_path = os.path.join(self.root, "shop", ".sudarshan", "engine_state.json")
        write_json(state_path, engine_state(status="PAUSED"))
        payload = self.ok(
            "sudarshan_resume",
            {"workspace": "shop", "max_steps": 300, "max_cost": 9, "max_new_steps": 10, "allow_host_commands": True},
        )
        self.assertTrue(payload["started"])
        workspace = os.path.join(self.root, "shop")
        self.assertEqual(
            self.launched[0]["argv"],
            [
                "/usr/bin/python3-test",
                "-m",
                "sudarshan_cli",
                "resume",
                f"--workspace={workspace}",
                "--max-steps=300",
                "--max-cost=9",
                "--max-new-steps=10",
                "--allow-host-commands",
                "--json",
            ],
        )
        write_json(state_path, engine_state(status="WAITING_HUMAN", human_request={"question": "Postgres or SQLite?"}))
        (payload, is_error), _ = self.call("sudarshan_resume", {"workspace": "shop"})
        self.assertTrue(is_error)
        self.assertIn("Postgres or SQLite?", payload["error"])
        self.assertEqual(len(self.launched), 1)

    def test_input_runs_the_cli_or_writes_a_factory_answer(self):
        os.makedirs(os.path.join(self.root, "shop"))
        payload = self.ok("sudarshan_input", {"workspace": "shop", "value": "--use sqlite"})
        self.assertEqual(payload["delivered_to"], "engine")
        self.assertEqual(payload["exit_code"], 0)
        workspace = os.path.join(self.root, "shop")
        self.assertEqual(
            self.ran[0]["argv"],
            ["/usr/bin/python3-test", "-m", "sudarshan_cli", "input", f"--workspace={workspace}", "--value=--use sqlite"],
        )
        self.assertEqual(os.path.realpath(self.ran[0]["cwd"]), os.path.realpath(REPO_ROOT))

        self.run_result = {"exit_code": 2, "stdout": "", "stderr": "ERROR: engine is not waiting for human input"}
        (payload, is_error), _ = self.call("sudarshan_input", {"workspace": "shop", "value": "yes"})
        self.assertTrue(is_error)
        self.assertIn("not waiting", payload["stderr"])

        factory_dir = os.path.join(self.root, "shop", ".sudarshan", "factory")
        write_json(
            os.path.join(factory_dir, "controller_state.json"),
            factory_state(status="WAITING_HUMAN", human_request={"question": "Ship it?", "asked_at": "x", "asked_by": "pm"}),
        )
        payload = self.ok("sudarshan_input", {"workspace": "shop", "value": "Ship it."})
        self.assertEqual(payload["delivered_to"], "factory_inbox")
        with open(payload["inbox_file"], encoding="utf-8") as handle:
            self.assertEqual(json.load(handle), {"type": "answer", "text": "Ship it."})
        self.assertEqual(len(self.ran), 2)
        self.run_result = {"exit_code": 0, "stdout": "", "stderr": ""}
        forced = self.ok("sudarshan_input", {"workspace": "shop", "value": "engine please", "target": "engine"})
        self.assertEqual(forced["delivered_to"], "engine")
        self.assertEqual(len(self.ran), 3)

    def test_reopen_passes_limits(self):
        os.makedirs(os.path.join(self.root, "shop"))
        self.run_result = {"exit_code": 0, "stdout": "Reopened", "stderr": ""}
        payload = self.ok("sudarshan_reopen", {"workspace": "shop", "max_steps": 400, "max_cost": 12.5})
        self.assertEqual(payload["stdout"], "Reopened")
        workspace = os.path.join(self.root, "shop")
        self.assertEqual(
            self.ran[0]["argv"],
            ["/usr/bin/python3-test", "-m", "sudarshan_cli", "reopen", f"--workspace={workspace}", "--max-steps=400", "--max-cost=12.5"],
        )

    def test_status_without_state_shows_build_log_tail(self):
        log_dir = os.path.join(self.root, "shop", ".sudarshan")
        os.makedirs(log_dir)
        with open(os.path.join(log_dir, "mcp_build.log"), "w", encoding="utf-8") as handle:
            handle.write("starting\nERROR: provider API key is missing; set environment variable OPENAI_API_KEY\n")
        payload = self.ok("sudarshan_status", {"workspace": "shop"})
        self.assertFalse(payload["found"])
        self.assertIn("provider API key is missing", payload["build_log_tail"][-1])

    def test_stop_requires_a_run_directory(self):
        os.makedirs(os.path.join(self.root, "empty"))
        (payload, is_error), _ = self.call("sudarshan_stop", {"workspace": "empty"})
        self.assertTrue(is_error)
        self.assertIn("no Sudarshan run", payload["error"])

    def test_message_handling_edge_cases(self):
        self.assertIsNone(self.server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertTrue(self.server.initialized)
        self.assertIsNone(self.server.handle_message({"jsonrpc": "2.0", "id": 9, "result": {}}))
        self.assertEqual(self.server.handle_message([])["error"]["code"], -32600)
        self.assertEqual(self.server.handle_message({"jsonrpc": "2.0", "id": None, "method": "ping"})["error"]["code"], -32600)
        self.assertEqual(self.server.handle_message({"jsonrpc": "2.0", "id": True, "method": "ping"})["error"]["code"], -32600)
        self.assertEqual(self.server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": []})["error"]["code"], INVALID_PARAMS)
        self.assertEqual(self.server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": "x"})["error"]["code"], INVALID_PARAMS)

    def test_serve_loop_handles_oversized_lines_and_closed_clients(self):
        import io

        reader = io.BytesIO(
            b"\n"
            + b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
            + b"x" * (mcp_server.MAX_MESSAGE_BYTES + 10)
            + b"\n"
            + b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
        )
        writer = io.BytesIO()
        self.assertEqual(self.server.serve(reader, writer), 0)
        replies = [json.loads(line) for line in writer.getvalue().splitlines()]
        self.assertEqual(replies[0], {"jsonrpc": "2.0", "id": 1, "result": {}})
        self.assertEqual(replies[1]["error"]["code"], -32700)
        self.assertEqual(replies[2], {"jsonrpc": "2.0", "id": 2, "result": {}})

        class ClosedWriter:
            def write(self, _data):
                raise BrokenPipeError()

            def flush(self):
                pass

        self.assertEqual(self.server.serve(io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'), ClosedWriter()), 0)

    def test_constructor_validates_operator_options(self):
        with self.assertRaises(ValueError):
            McpServer(os.path.join(self.root, "missing"))
        with self.assertRaises(ValueError):
            McpServer(self.root, allowed_base_urls=["ftp://x"])
        with self.assertRaises(ValueError):
            McpServer(self.root, allowed_api_key_envs=["NOT VALID"])

    def test_main_rejects_a_missing_root(self):
        stderr = sys.stderr
        with open(os.devnull, "w") as sink:
            sys.stderr = sink
            try:
                self.assertEqual(mcp_server.main(["--workspace-root", os.path.join(self.root, "missing")]), 2)
            finally:
                sys.stderr = stderr


class TestProcessHelpers(unittest.TestCase):
    def test_cli_directory_contains_the_cli(self):
        self.assertTrue(os.path.isfile(os.path.join(mcp_server.cli_directory(), "sudarshan_cli.py")))

    def test_launch_detached_writes_output_to_the_log_and_detaches(self):
        with tempfile.TemporaryDirectory() as root:
            log_path = os.path.join(root, ".sudarshan", "mcp_build.log")
            script = "import os, sys; print('child says hi'); print('session', os.getsid(0) if hasattr(os, 'getsid') else 'n/a'); sys.stdout.flush()"
            process = mcp_server.launch_detached([sys.executable, "-c", script], cwd=root, log_path=log_path)
            self.assertEqual(process.wait(timeout=60), 0)
            with open(log_path, encoding="utf-8") as handle:
                content = handle.read()
            self.assertIn("mcp_server: starting", content)
            self.assertIn("child says hi", content)
            if os.name != "nt":
                self.assertIn(f"session {process.pid}", content)
                self.assertNotEqual(os.getsid(0), process.pid)

    def test_run_cli_captures_output_and_timeouts(self):
        result = mcp_server.run_cli([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"], cwd=REPO_ROOT)
        self.assertEqual(result, {"exit_code": 3, "stdout": "out\n", "stderr": "err\n"})
        started = time.monotonic()
        slow = mcp_server.run_cli([sys.executable, "-c", "import time; time.sleep(30)"], cwd=REPO_ROOT, timeout=0.5)
        self.assertTrue(slow["timed_out"])
        self.assertIsNone(slow["exit_code"])
        self.assertLess(time.monotonic() - started, 20)


if __name__ == "__main__":
    unittest.main()
