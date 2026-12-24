#!/usr/bin/env python3
"""Tests for the OpenClaw adapter helpers."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
FIXTURE_ROOT = os.path.join(os.path.dirname(__file__), "fixtures", "openclaw_blank_agent")
sys.path.insert(0, REPO_ROOT)

import openclaw_adapter  # noqa: E402  # type: ignore
from openclaw_adapter import OpenClawAdapter  # noqa: E402  # type: ignore
from platform_harness import system_intercepts  # noqa: E402  # type: ignore


class TestOpenClawAdapter(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.agent_root = os.path.join(self.temp_dir, "agent")
        shutil.copytree(FIXTURE_ROOT, self.agent_root)
        install_result = subprocess.run(
            [
                sys.executable,
                "install.py",
                "--agent-root",
                self.agent_root,
                "--noninteractive",
                "--skip-searxng",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if install_result.returncode != 0:
            raise RuntimeError(install_result.stderr or install_result.stdout)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _rewrite_config(self, mutate):
        config_path = os.path.join(self.agent_root, "agent_config.json")
        with open(config_path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
        mutate(config)
        with open(config_path, "w", encoding="utf-8") as handle:
            json.dump(config, handle, indent=2)
            handle.write("\n")

    def test_build_spawn_request_applies_sudarshan_policy_defaults(self):
        adapter = OpenClawAdapter(self.agent_root)
        request = adapter.build_spawn_request("Audit the DAG", model="gpt-4o")

        self.assertEqual(request["task"], "Audit the DAG")
        self.assertEqual(request["model"], "gpt-4o")
        self.assertEqual(request["thinking"], "max")
        self.assertEqual(request["timeoutSeconds"], 3600)
        self.assertEqual(request["contextSharing"], "none")
        self.assertIn("web_search", request["toolPolicy"]["deny"])

    def test_spawn_request_keeps_workspace_root_and_read_first(self):
        self._rewrite_config(lambda config: config["tool_policy_defaults"]["deny"].append("browser"))
        adapter = OpenClawAdapter(self.agent_root)
        request = adapter.build_spawn_request("Audit the DAG", model="default")

        self.assertEqual(request["workspace_root"], os.path.join(self.agent_root, "workspace"))
        self.assertEqual(request["read_first"][0], os.path.join(self.agent_root, "sudarshan", "SUDARSHAN.md"))
        for path in request["read_first"]:
            self.assertTrue(os.path.isabs(path) and os.path.isfile(path), path)
        self.assertEqual(request["toolPolicy"]["deny"].count("web_search"), 1)
        self.assertIn("browser", request["toolPolicy"]["deny"])

    def test_intercept_lookup_uses_agent_config_then_registry(self):
        adapter = OpenClawAdapter(self.agent_root)
        self.assertEqual(adapter.intercept_action("[SYSTEM: TASK_COMPLETE]"), "deliver_completion_report")
        self.assertEqual(adapter.intercept_action("[SYSTEM: L1_ESCALATION]"), "notify_l1")
        self.assertEqual(adapter.intercept_action("CONTRACT_MUTATION_EVENT"), "halt_downstream_squads")
        self.assertEqual(adapter.config["system_intercepts"], system_intercepts())

        self._rewrite_config(lambda config: config.update(system_intercepts={"[SYSTEM: HOURLY_UPDATE]": "post_to_slack"}))
        adapter = OpenClawAdapter(self.agent_root)
        self.assertEqual(adapter.intercept_action("[SYSTEM: HOURLY_UPDATE]"), "post_to_slack")
        self.assertEqual(adapter.intercept_action("[SYSTEM: PHASE_TIMEOUT]"), "force_gate_check")
        self.assertIsNone(adapter.intercept_action(""))

    def test_live_status_and_human_input_write_to_workspace(self):
        adapter = OpenClawAdapter(self.agent_root)
        adapter.write_live_status({"timestamp": 1234, "phase": "phase_1_contract"})
        result = adapter.write_human_input("Approved. Continue.")

        self.assertEqual(adapter.read_live_status()["phase"], "phase_1_contract")
        self.assertEqual(result["status"], "ok")
        with open(adapter.human_input_path, "r", encoding="utf-8") as handle:
            entries = [json.loads(line) for line in handle if line.strip()]
        self.assertEqual([entry["text"] for entry in entries], ["Approved. Continue."])

    def test_workspace_path_cannot_escape_agent_root(self):
        self._rewrite_config(lambda config: config["sudarshan"].update(workspace_root="..\\escaped_workspace"))
        with self.assertRaises(ValueError):
            OpenClawAdapter(self.agent_root)

    def test_install_root_cannot_escape_agent_root(self):
        self._rewrite_config(lambda config: config["sudarshan"].update(install_root="../elsewhere"))
        with self.assertRaises(ValueError):
            OpenClawAdapter(self.agent_root)

    def test_config_must_be_an_object(self):
        with open(os.path.join(self.agent_root, "agent_config.json"), "w", encoding="utf-8") as handle:
            handle.write("[]")
        with self.assertRaises(ValueError):
            OpenClawAdapter(self.agent_root)

    def test_command_handler_uses_bridge_targets(self):
        adapter = OpenClawAdapter(self.agent_root)
        handler = adapter.command_handler("/taskmanager")
        self.assertEqual(handler["handler"], "openclaw_router_bridge.handle_taskmanager")
        self.assertIsNone(adapter.command_handler("/unknown"))

    def test_dead_workspace_resolver_was_removed(self):
        self.assertFalse(hasattr(openclaw_adapter, "_resolve_workspace_root"))


if __name__ == "__main__":
    unittest.main()
