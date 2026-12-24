#!/usr/bin/env python3
"""Tests for the framework-neutral Sudarshan router bridge."""

import json
import os
import shutil
import sys
import tempfile
import textwrap
import unittest
from unittest import mock


REPO_ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

from generic_router_bridge import (  # noqa: E402  # type: ignore
    _looks_like_model,
    handle_input,
    handle_launch,
    handle_status,
    parse_command,
    parse_input_command,
    parse_launch_command,
)


FAKE_TASKMANAGER = textwrap.dedent(
    """
    import argparse, json, os, sys, time
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace")
    parser.add_argument("--init")
    parser.add_argument("--abort", action="store_true")
    parser.add_argument("--skip-preflight", action="store_true")
    parser.add_argument("--frontend-only", action="store_true")
    args = parser.parse_args()
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "calls.jsonl"), "a", encoding="utf-8") as log:
        log.write(json.dumps(sys.argv[1:]) + "\\n")
    mode = os.environ.get("FAKE_TM_MODE", "ok")
    if mode == "fail":
        print("Traceback (most recent call last): boom")
        print("leaked OPENAI_API_KEY=" + os.environ.get("FAKE_TM_SECRET", ""))
        print("x" * 20000)
        sys.exit(3)
    if mode == "sleep":
        time.sleep(30)
    if mode == "nopayload":
        print("init finished without a payload")
        sys.exit(0)
    if args.abort:
        print("aborted")
        sys.exit(0)
    print("=" * 60)
    print(" BOOT PAYLOAD (pass this to your Orchestrator spawn):")
    print("=" * 60)
    print("BOOT SEQUENCE: compiled for " + args.init)
    print("frontend_only=" + str(args.frontend_only))
    print("=" * 60)
    """
)


class BridgeTestCase(unittest.TestCase):
    def setUp(self):
        self.agent_root = tempfile.mkdtemp()
        self.workspace = os.path.join(self.agent_root, "workspace")
        os.makedirs(os.path.join(self.workspace, "isolated_tasks"), exist_ok=True)
        self.fake_dir = tempfile.mkdtemp()
        self.fake_taskmanager = os.path.join(self.fake_dir, "taskmanager.py")
        with open(self.fake_taskmanager, "w", encoding="utf-8") as handle:
            handle.write(FAKE_TASKMANAGER)

    def tearDown(self):
        shutil.rmtree(self.agent_root, ignore_errors=True)
        shutil.rmtree(self.fake_dir, ignore_errors=True)

    def fake_calls(self):
        path = os.path.join(self.fake_dir, "calls.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, "r", encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def human_entries(self):
        with open(os.path.join(self.workspace, "isolated_tasks", "HUMAN_INPUT.txt"), encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]


class TestParsing(unittest.TestCase):
    def test_parse_launch_command_accepts_sudarshan_and_taskmanager_aliases(self):
        self.assertEqual(
            parse_launch_command('/sudarshan gpt-5 "Build a fintech app"'),
            {"model": "gpt-5", "directive": "Build a fintech app"},
        )
        self.assertEqual(
            parse_launch_command('/taskmanager "Build a dashboard"'),
            {"model": "default", "directive": "Build a dashboard"},
        )
        self.assertEqual(
            parse_launch_command("/taskmanager Build a dashboard"),
            {"model": "default", "directive": "Build a dashboard"},
        )
        self.assertEqual(
            parse_launch_command("/sudarshan --model local/qwen Build a dashboard"),
            {"model": "local/qwen", "directive": "Build a dashboard"},
        )
        self.assertEqual(
            parse_launch_command("taskmanager --model=ollama:llama3 Build it"),
            {"model": "ollama:llama3", "directive": "Build it"},
        )

    def test_first_word_is_a_model_only_when_it_looks_like_one(self):
        cases = {
            "/taskmanager Build a demo app": ("default", "Build a demo app"),
            "/taskmanager Command line tool for git": ("default", "Command line tool for git"),
            "/taskmanager Gemini integration for chat": ("default", "Gemini integration for chat"),
            "/taskmanager Fix: login bug": ("default", "Fix: login bug"),
            "/taskmanager https://example.com scrape it": ("default", "https://example.com scrape it"),
            "/taskmanager gpt-4o Build a dashboard": ("gpt-4o", "Build a dashboard"),
            "/taskmanager o3-mini Build a dashboard": ("o3-mini", "Build a dashboard"),
            "/taskmanager claude-3-5-sonnet Build X": ("claude-3-5-sonnet", "Build X"),
            "/taskmanager global.moonshotai.kimi-k3.1 Build X": ("global.moonshotai.kimi-k3.1", "Build X"),
            "/taskmanager default Build X": ("default", "Build X"),
            "/taskmanager gpt-4o": ("default", "gpt-4o"),
        }
        for raw, (model, directive) in cases.items():
            with self.subTest(raw=raw):
                parsed = parse_command(raw)
                self.assertEqual((parsed["model"], parsed["directive"]), (model, directive))
        for word in ("Build", "Command", "Llama", "commander", "gpt", "Fix:", "a/b/"):
            with self.subTest(word=word):
                self.assertFalse(_looks_like_model(word))

    def test_apostrophes_and_unbalanced_quotes_never_crash_or_get_munged(self):
        cases = {
            "/taskmanager Build Bob's demo app": "Build Bob's demo app",
            "/taskmanager Fix Bob's and Alice's bug": "Fix Bob's and Alice's bug",
            "/taskmanager 'Build Bob's app'": "Build Bob's app",
            '/taskmanager say "hi': 'say "hi',
            "/taskmanager it's \"quoted\" and 'odd": "it's \"quoted\" and 'odd",
            '/taskmanager "a" and "b"': '"a" and "b"',
            "/taskmanager Build X\nwith two lines": "Build X\nwith two lines",
        }
        for raw, directive in cases.items():
            with self.subTest(raw=raw):
                parsed = parse_command(raw)
                self.assertEqual(parsed["action"], "launch")
                self.assertEqual(parsed["directive"], directive)

    def test_abort_force_and_frontend_only_flags(self):
        self.assertEqual(parse_command("/taskmanager abort")["action"], "abort")
        self.assertEqual(parse_command("/taskmanager ABORT")["action"], "abort")
        self.assertEqual(parse_command("/taskmanager --force")["action"], "abort")
        forced = parse_command("/taskmanager --force Build again")
        self.assertEqual((forced["action"], forced["directive"], forced["force"]), ("restart", "Build again", True))
        self.assertEqual(parse_command("/taskmanager Abort handling for payments")["action"], "launch")
        self.assertEqual(parse_command("/taskmanager Fix the git push --force bug")["action"], "launch")

        flagged = parse_command("/taskmanager Build a landing page --frontend-only")
        self.assertTrue(flagged["frontend_only"])
        self.assertEqual(flagged["directive"], "Build a landing page")
        self.assertTrue(parse_command("/taskmanager --frontend-only gpt-4o Build a page")["frontend_only"])
        self.assertFalse(parse_command("/taskmanager Build a page")["frontend_only"])

    def test_malformed_commands_raise_value_error(self):
        for raw in ("", "   ", "/other Build", "/taskmanager", "/taskmanager --frontend-only",
                    "/taskmanager --model", "/taskmanager --model gpt-4o", "/taskmanager --model= Build"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_command(raw)

    def test_input_text_is_taken_raw(self):
        self.assertEqual(parse_input_command('!input Use "PostgreSQL" {db: postgres}'), 'Use "PostgreSQL" {db: postgres}')
        self.assertEqual(parse_input_command("!input   Bob's  call\nline two  "), "Bob's  call\nline two")
        for raw in ("!input", "!input   ", "!inputx data", "input data"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_input_command(raw)


class TestGenericRouterBridge(BridgeTestCase):
    def test_handle_launch_runs_taskmanager_and_returns_the_boot_payload(self):
        result = handle_launch(self.agent_root, "/sudarshan gpt-5 Build Bob's dashboard")

        self.assertEqual(result["status"], "ok", msg=result)
        self.assertEqual(result["command"], "/sudarshan")
        self.assertEqual(result["workspace_root"], self.workspace)
        request = result["spawn_request"]
        self.assertEqual(request["platform"], "generic")
        self.assertEqual(request["model"], "gpt-5")
        self.assertEqual(request["context"]["workspace_root"], self.workspace)
        self.assertIn("Build Bob's dashboard", request["task"])
        self.assertNotEqual(request["task"], "Build Bob's dashboard")
        self.assertTrue(os.path.exists(os.path.join(self.workspace, ".swarm_lock")))
        self.assertIn(os.path.join(REPO_ROOT, "SUDARSHAN.md"), request["context"]["read_first"])
        for path in request["context"]["read_first"]:
            self.assertTrue(os.path.isabs(path) and os.path.isfile(path), path)
        self.assertEqual(request["signals"]["[SYSTEM: PHASE_TIMEOUT]"], "force_gate_check")

    def test_handle_launch_argv_and_frontend_only(self):
        result = handle_launch(self.agent_root, "/taskmanager Build a page --frontend-only", taskmanager_path=self.fake_taskmanager)
        self.assertEqual(result["status"], "ok", msg=result)
        self.assertTrue(result["frontend_only"])
        self.assertIn("frontend_only=True", result["spawn_request"]["task"])
        self.assertEqual(
            self.fake_calls(),
            [["--workspace", self.workspace, "--skip-preflight", "--frontend-only", "--init", "Build a page"]],
        )

        handle_launch(self.agent_root, "/taskmanager -1 is not an option", taskmanager_path=self.fake_taskmanager)
        self.assertEqual(self.fake_calls()[-1][-1], "--init=-1 is not an option")

    def test_handle_launch_abort_and_force(self):
        aborted = handle_launch(self.agent_root, "/taskmanager abort", taskmanager_path=self.fake_taskmanager)
        self.assertEqual(aborted["status"], "aborted")
        self.assertEqual(self.fake_calls(), [["--workspace", self.workspace, "--abort"]])

        forced = handle_launch(self.agent_root, "/sudarshan --force", taskmanager_path=self.fake_taskmanager)
        self.assertEqual(forced["status"], "aborted")

        restarted = handle_launch(self.agent_root, "/taskmanager --force Build again", taskmanager_path=self.fake_taskmanager)
        self.assertEqual(restarted["status"], "ok")
        self.assertTrue(restarted["aborted_previous"])
        self.assertEqual([call[2] for call in self.fake_calls()[-2:]], ["--abort", "--skip-preflight"])

    def test_handle_launch_abort_with_real_taskmanager_removes_the_lock(self):
        self.assertEqual(handle_launch(self.agent_root, "/taskmanager Build a demo app")["status"], "ok")
        self.assertTrue(os.path.exists(os.path.join(self.workspace, ".swarm_lock")))
        self.assertEqual(handle_launch(self.agent_root, "/taskmanager abort")["status"], "aborted")
        self.assertFalse(os.path.exists(os.path.join(self.workspace, ".swarm_lock")))

    def test_failing_taskmanager_returns_truncated_secret_free_output(self):
        secret = "sk-" + "proj-" + "abcdefghijklmnopqrstuvwxyz123456"  # split so the repo secret scan ignores it
        with mock.patch.dict(os.environ, {"FAKE_TM_MODE": "fail", "FAKE_TM_SECRET": secret}):
            result = handle_launch(self.agent_root, "/taskmanager Build a demo app", taskmanager_path=self.fake_taskmanager)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["exit_code"], 3)
        self.assertIn("Traceback", result["output"])
        self.assertNotIn(secret, json.dumps(result))
        self.assertLess(len(result["output"]), 5000)
        self.assertNotIn("spawn_request", result)

    def test_missing_payload_and_timeout_are_errors(self):
        with mock.patch.dict(os.environ, {"FAKE_TM_MODE": "nopayload"}):
            result = handle_launch(self.agent_root, "/taskmanager Build", taskmanager_path=self.fake_taskmanager)
        self.assertEqual(result["status"], "error")
        self.assertIn("boot payload", result["error"])

        with mock.patch.dict(os.environ, {"FAKE_TM_MODE": "sleep"}):
            result = handle_launch(self.agent_root, "/taskmanager Build", taskmanager_path=self.fake_taskmanager, timeout_seconds=1)
        self.assertEqual(result["status"], "error")
        self.assertIsNone(result["exit_code"])
        self.assertIn("timed out", result["error"])

    def test_handle_status_and_input_use_workspace_files(self):
        status_path = os.path.join(self.workspace, "isolated_tasks", "live_status.json")
        with open(status_path, "w", encoding="utf-8") as handle:
            json.dump({"status": "BOOTSTRAPPED"}, handle)

        self.assertEqual(handle_status(self.agent_root)["status"], "BOOTSTRAPPED")
        self.assertEqual(handle_status(self.agent_root, "!status")["status"], "BOOTSTRAPPED")

        result = handle_input(self.agent_root, "!input Ship the smallest useful core")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["bytes"], len("Ship the smallest useful core"))
        self.assertNotIn("Ship", json.dumps(result))
        handle_input(self.agent_root, "!input Bob's \"second\" answer")
        self.assertEqual([entry["text"] for entry in self.human_entries()], ["Ship the smallest useful core", "Bob's \"second\" answer"])

    def test_handle_status_reports_unknown_for_missing_or_corrupt_status(self):
        missing = handle_status(self.agent_root)
        self.assertEqual(missing["status"], "unknown")
        self.assertIn("error", missing)
        with open(os.path.join(self.workspace, "isolated_tasks", "live_status.json"), "w", encoding="utf-8") as handle:
            handle.write("{truncated")
        corrupt = handle_status(self.agent_root)
        self.assertEqual(corrupt["status"], "unknown")
        self.assertIn("error", corrupt)
        with self.assertRaises(ValueError):
            handle_status(self.agent_root, "!input nope")


if __name__ == "__main__":
    unittest.main()
