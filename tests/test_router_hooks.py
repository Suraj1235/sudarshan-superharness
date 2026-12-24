#!/usr/bin/env python3
"""Tests for the OpenClaw router bridge hooks registered by the installer."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock


REPO_ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
FIXTURE_ROOT = os.path.join(os.path.dirname(__file__), "fixtures", "openclaw_blank_agent")
sys.path.insert(0, REPO_ROOT)

from openclaw_router_bridge import (  # noqa: E402  # type: ignore
    handle_input,
    handle_status,
    handle_taskmanager,
    parse_taskmanager_command,
)


FAILING_TASKMANAGER = textwrap.dedent(
    """
    import os, sys
    print("fatal: could not initialize; token=" + os.environ.get("ROUTER_TEST_TOKEN", ""))
    sys.exit(5)
    """
)


class TestRouterHooks(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.agent_root = os.path.join(self.temp_dir, "agent")
        self.workspace = os.path.join(self.agent_root, "workspace")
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

    def test_parse_taskmanager_command_extracts_model_and_directive(self):
        parsed = parse_taskmanager_command("/taskmanager gpt-4o Build a dashboard")
        self.assertEqual(parsed["model"], "gpt-4o")
        self.assertEqual(parsed["directive"], "Build a dashboard")

    def test_parse_taskmanager_command_uses_the_generic_model_heuristic(self):
        self.assertEqual(
            parse_taskmanager_command("/taskmanager Build a demo app"),
            {"model": "default", "directive": "Build a demo app"},
        )
        self.assertEqual(
            parse_taskmanager_command("/taskmanager --model gpt-4o Build Bob's app"),
            {"model": "gpt-4o", "directive": "Build Bob's app"},
        )
        with self.assertRaises(ValueError):
            parse_taskmanager_command("/sudarshan Build a demo app")

    def test_handle_taskmanager_bootstraps_and_returns_the_boot_payload(self):
        result = handle_taskmanager(self.agent_root, "/taskmanager Build a demo app")

        self.assertEqual(result["status"], "ok", msg=result)
        self.assertEqual(result["command"], "/taskmanager")
        request = result["spawn_request"]
        self.assertEqual(request["model"], "default")
        self.assertIn("Build a demo app", request["task"])
        self.assertNotEqual(request["task"], "Build a demo app")
        self.assertEqual(request["thinking"], "max")
        self.assertEqual(request["timeoutSeconds"], 3600)
        self.assertIn("web_search", request["toolPolicy"]["deny"])
        self.assertEqual(request["workspace_root"], self.workspace)
        self.assertEqual(request["read_first"][0], os.path.join(self.agent_root, "sudarshan", "SUDARSHAN.md"))
        self.assertEqual(len(request["read_first"]), 3)
        for path in request["read_first"]:
            self.assertTrue(os.path.isfile(path), path)
        self.assertTrue(os.path.exists(os.path.join(self.workspace, ".swarm_lock")))
        self.assertFalse(os.path.exists(os.path.join(self.agent_root, "sudarshan", ".swarm_lock")))

    def test_handle_taskmanager_survives_apostrophes_and_frontend_only(self):
        result = handle_taskmanager(self.agent_root, "/taskmanager Build Bob's landing page --frontend-only")
        self.assertEqual(result["status"], "ok", msg=result)
        self.assertTrue(result["frontend_only"])
        self.assertIn("Build Bob's landing page", result["spawn_request"]["task"])
        self.assertNotIn("landing page --frontend-only", result["spawn_request"]["task"])

    def test_handle_taskmanager_abort_and_force(self):
        self.assertEqual(handle_taskmanager(self.agent_root, "/taskmanager Build a demo app")["status"], "ok")
        lock = os.path.join(self.workspace, ".swarm_lock")
        self.assertTrue(os.path.exists(lock))

        aborted = handle_taskmanager(self.agent_root, "/taskmanager abort")
        self.assertEqual(aborted["status"], "aborted")
        self.assertFalse(os.path.exists(lock))

        self.assertEqual(handle_taskmanager(self.agent_root, "/taskmanager --force")["status"], "aborted")
        restarted = handle_taskmanager(self.agent_root, "/taskmanager --force Build it again")
        self.assertEqual(restarted["status"], "ok")
        self.assertTrue(restarted["aborted_previous"])
        self.assertTrue(os.path.exists(lock))

    def test_handle_taskmanager_error_is_reported_without_secrets(self):
        fake = os.path.join(self.temp_dir, "taskmanager.py")
        with open(fake, "w", encoding="utf-8") as handle:
            handle.write(FAILING_TASKMANAGER)
        with mock.patch.dict(os.environ, {"ROUTER_TEST_TOKEN": "tok_live_0123456789abcdef"}):
            result = handle_taskmanager(self.agent_root, "/taskmanager Build", taskmanager_path=fake)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["exit_code"], 5)
        self.assertIn("could not initialize", result["output"])
        self.assertNotIn("tok_live_0123456789abcdef", json.dumps(result))

    def test_handle_input_appends_raw_text_entries(self):
        first = handle_input(self.agent_root, "!input Approved continue")
        second = handle_input(self.agent_root, "!input It's fine: use {\"db\": \"postgres\"}")
        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["bytes"], len("Approved continue"))
        self.assertNotIn("postgres", json.dumps(second))
        with open(first["path"], "r", encoding="utf-8") as handle:
            entries = [json.loads(line) for line in handle if line.strip()]
        self.assertEqual([entry["text"] for entry in entries], ["Approved continue", "It's fine: use {\"db\": \"postgres\"}"])
        with self.assertRaises(ValueError):
            handle_input(self.agent_root, "!input   ")

    def test_handle_status_reads_live_status(self):
        live_status_path = os.path.join(self.workspace, "isolated_tasks", "live_status.json")
        os.makedirs(os.path.dirname(live_status_path), exist_ok=True)
        with open(live_status_path, "w", encoding="utf-8") as handle:
            json.dump({"phase": "phase_1_contract", "summary": "working"}, handle)
        self.assertEqual(handle_status(self.agent_root)["phase"], "phase_1_contract")
        self.assertEqual(handle_status(self.agent_root, "!status")["summary"], "working")

    def test_handle_status_handles_missing_and_corrupt_files(self):
        self.assertEqual(handle_status(self.agent_root)["status"], "unknown")
        live_status_path = os.path.join(self.workspace, "isolated_tasks", "live_status.json")
        os.makedirs(os.path.dirname(live_status_path), exist_ok=True)
        with open(live_status_path, "w", encoding="utf-8") as handle:
            handle.write('{"phase": ')
        corrupt = handle_status(self.agent_root)
        self.assertEqual(corrupt["status"], "unknown")
        self.assertIn("error", corrupt)


if __name__ == "__main__":
    unittest.main()
