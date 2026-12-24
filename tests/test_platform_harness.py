#!/usr/bin/env python3
"""Tests for platform-neutral Sudarshan host harness helpers."""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock


REPO_ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

from platform_harness import (  # noqa: E402  # type: ignore
    SudarshanHarness,
    build_generic_spawn_request,
    default_read_first,
    extract_boot_payload,
    redact_secrets,
    required_host_capabilities,
    system_intercepts,
    taskmanager_script_path,
    truncate_output,
)


SEPARATOR = "=" * 60


def _read_entries(path):
    with open(path, "r", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


class TestPlatformHarness(unittest.TestCase):
    def setUp(self):
        self.agent_root = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.agent_root, "workspace", "isolated_tasks"), exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.agent_root, ignore_errors=True)

    def test_build_generic_spawn_request_is_platform_neutral(self):
        request = build_generic_spawn_request(
            task="Build a production dashboard",
            model="gpt-5-pro",
            workspace_root="/workspace",
            platform="custom-agent-runtime",
        )

        self.assertEqual(request["task"], "Build a production dashboard")
        self.assertEqual(request["model"], "gpt-5-pro")
        self.assertEqual(request["platform"], "custom-agent-runtime")
        self.assertEqual(request["runtime"]["timeout_seconds"], 3600)
        self.assertEqual(request["runtime"]["reasoning"], "max")
        self.assertEqual(request["context"]["sharing"], "none")
        self.assertEqual(request["context"]["workspace_root"], "/workspace")
        self.assertIn("web_search", request["tool_policy"]["deny"])
        self.assertEqual(request["signals"]["[SYSTEM: RELAY_BATON]"], "resume_orchestrator")
        self.assertEqual(request["signals"]["[SYSTEM: L1_ESCALATION]"], "notify_l1")
        self.assertIn("spawn_subagent", request["required_capabilities"])

    def test_read_first_lists_existing_absolute_paths(self):
        workspace = os.path.join(self.agent_root, "workspace")
        self.assertEqual(default_read_first(workspace), [os.path.join(REPO_ROOT, "SUDARSHAN.md")])

        state = os.path.join(workspace, "enterprise_state")
        os.makedirs(state)
        for name in ("BATON_STATE.json", "SUPER_PROMPT_MUTATIONS.json"):
            with open(os.path.join(state, name), "w", encoding="utf-8") as handle:
                handle.write("{}")
        protocol_root = os.path.join(self.agent_root, "sudarshan")
        os.makedirs(protocol_root)
        with open(os.path.join(protocol_root, "SUDARSHAN.md"), "w", encoding="utf-8") as handle:
            handle.write("# protocol")

        harness = SudarshanHarness(self.agent_root, protocol_root=protocol_root)
        read_first = harness.build_spawn_request(task="Build", model="default")["context"]["read_first"]
        self.assertEqual(
            read_first,
            [
                os.path.join(protocol_root, "SUDARSHAN.md"),
                os.path.join(state, "BATON_STATE.json"),
                os.path.join(state, "SUPER_PROMPT_MUTATIONS.json"),
            ],
        )
        for path in read_first:
            self.assertTrue(os.path.isabs(path) and os.path.isfile(path), path)

    def test_workspace_root_cannot_escape_agent_root(self):
        for unsafe_path in (
            "../outside",
            "..\\outside",
            "/tmp/outside",
            "\\outside",
            "C:\\outside",
            "",
        ):
            with self.subTest(path=unsafe_path), self.assertRaises(ValueError):
                SudarshanHarness(self.agent_root, workspace_subdir=unsafe_path)

    @unittest.skipIf(os.name == "nt", "symlinks need extra privileges on Windows")
    def test_workspace_symlink_escape_is_rejected(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, True)
        os.symlink(outside, os.path.join(self.agent_root, "linked"))
        with self.assertRaises(ValueError):
            SudarshanHarness(self.agent_root, workspace_subdir="linked")

    def test_workspace_root_normalizes_both_separator_styles(self):
        harness = SudarshanHarness(self.agent_root, workspace_subdir="nested\\workspace")
        self.assertEqual(
            harness.workspace_root,
            os.path.join(os.path.abspath(self.agent_root), "nested", "workspace"),
        )

    def test_live_status_round_trip_and_graceful_failures(self):
        harness = SudarshanHarness(self.agent_root)
        missing = harness.read_live_status()
        self.assertEqual(missing["status"], "unknown")
        self.assertIn("error", missing)

        payload = {"status": "BOOTSTRAPPED", "phase": "phase_0_research"}
        harness.write_live_status(payload)
        self.assertEqual(harness.read_live_status(), payload)
        leftovers = [name for name in os.listdir(os.path.dirname(harness.live_status_path)) if name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

        for content in ("{not json", "[1, 2]", "\udcff"):
            with self.subTest(content=content):
                with open(harness.live_status_path, "w", encoding="utf-8", errors="surrogateescape") as handle:
                    handle.write(content)
                result = harness.read_live_status()
                self.assertEqual(result["status"], "unknown")
                self.assertIn("error", result)

    def test_human_input_appends_timestamped_json_lines_without_echoing(self):
        harness = SudarshanHarness(self.agent_root)
        first = harness.append_human_input("Use PostgreSQL, not SQLite")
        second = harness.write_human_input('Bob\'s call: "ship it"\nsecond line \u2014 ok')

        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["bytes"], len("Use PostgreSQL, not SQLite".encode("utf-8")))
        self.assertEqual(second["bytes"], len('Bob\'s call: "ship it"\nsecond line \u2014 ok'.encode("utf-8")))
        for result in (first, second):
            self.assertNotIn("text", result)
            self.assertNotIn("PostgreSQL", json.dumps(result))

        entries = _read_entries(harness.human_input_path)
        self.assertEqual([entry["text"] for entry in entries], ["Use PostgreSQL, not SQLite", 'Bob\'s call: "ship it"\nsecond line \u2014 ok'])
        self.assertTrue(all(entry["timestamp"].endswith("+00:00") for entry in entries))
        with open(harness.human_input_path, "r", encoding="utf-8") as handle:
            self.assertEqual(len(handle.read().splitlines()), 2)

        with self.assertRaises(ValueError):
            harness.append_human_input("   ")

    def test_human_input_keeps_legacy_text_and_survives_concurrent_writers(self):
        harness = SudarshanHarness(self.agent_root)
        with open(harness.human_input_path, "w", encoding="utf-8") as handle:
            handle.write("legacy free text without newline")

        threads = [threading.Thread(target=harness.append_human_input, args=(f"answer {index}",)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        with open(harness.human_input_path, "r", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        self.assertEqual(lines[0], "legacy free text without newline")
        texts = sorted(json.loads(line)["text"] for line in lines[1:])
        self.assertEqual(texts, sorted(f"answer {index}" for index in range(8)))
        self.assertFalse(os.path.exists(harness.human_input_path + ".lock"))

    def test_contract_helpers_are_json_serializable(self):
        payload = {
            "required_capabilities": required_host_capabilities(),
            "system_intercepts": system_intercepts(),
        }
        self.assertIn("spawn_subagent", payload["required_capabilities"])
        self.assertIn("[SYSTEM: HAAS_REQUEST]", payload["system_intercepts"])
        json.dumps(payload)

    def test_taskmanager_is_resolved_next_to_the_bridge_modules(self):
        self.assertEqual(taskmanager_script_path(), os.path.join(REPO_ROOT, "taskmanager.py"))
        self.assertEqual(SudarshanHarness(self.agent_root).taskmanager_path, os.path.join(REPO_ROOT, "taskmanager.py"))

    def test_missing_taskmanager_is_an_error_result(self):
        harness = SudarshanHarness(self.agent_root, taskmanager_path=os.path.join(self.agent_root, "nope.py"))
        result = harness.bootstrap("Build a demo app")
        self.assertEqual(result["status"], "error")
        self.assertIn("not found", result["error"])
        with self.assertRaises(ValueError):
            harness.bootstrap("  ")


class TestOutputHygiene(unittest.TestCase):
    def test_extract_boot_payload_reads_the_banner_block(self):
        stdout = "\n".join([
            "  ok: Created enterprise_state",
            SEPARATOR,
            " BOOT PAYLOAD (pass this to your Orchestrator spawn):",
            SEPARATOR,
            "BOOT SEQUENCE: Read SUDARSHAN.md immediately.",
            "",
            "# SUPER PROMPT",
            "Build Bob's app",
            SEPARATOR,
            "",
            "**Task Manager Protocol: Acknowledged.**",
        ])
        self.assertEqual(
            extract_boot_payload(stdout),
            "BOOT SEQUENCE: Read SUDARSHAN.md immediately.\n\n# SUPER PROMPT\nBuild Bob's app",
        )
        self.assertEqual(extract_boot_payload("noise\nBOOT SEQUENCE: go\nmore\n" + SEPARATOR + "\ntail"), "BOOT SEQUENCE: go\nmore")
        self.assertIsNone(extract_boot_payload("no payload here"))
        self.assertIsNone(extract_boot_payload(""))

    def test_redact_secrets_removes_env_values_and_token_formats(self):
        # Token-shaped values are assembled at runtime so the repository secret scan ignores this file.
        openai_key = "sk-" + "live-" + "abcdefghijklmnopqrstuv"
        aws_key = "AKIA" + "ABCDEFGHIJKLMNOP"
        github_token = "ghp_" + "abcdefghijklmnopqrstuvwxyz0123"
        env = {"MY_SERVICE_TOKEN": "tok-1234567890abcdef", "HOME": "/srv/user-not-secret"}
        text = (
            f"token tok-1234567890abcdef leaked; key {openai_key}; "
            "OPENAI_API_KEY=abc123def456ghi; Authorization: Bearer abcdefghijklmnop.qrst; "
            f"{aws_key}; {github_token}; max_tokens=8192; home /srv/user-not-secret"
        )
        redacted = redact_secrets(text, env=env)
        for secret in ("tok-1234567890abcdef", openai_key, "abc123def456ghi",
                       "abcdefghijklmnop.qrst", aws_key, github_token):
            self.assertNotIn(secret, redacted)
        self.assertIn("max_tokens=8192", redacted)
        self.assertIn("/srv/user-not-secret", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_truncate_output_keeps_head_and_tail(self):
        text = "HEAD" + "x" * 10000 + "TAIL"
        truncated = truncate_output(text, limit=200)
        self.assertTrue(truncated.startswith("HEAD"))
        self.assertTrue(truncated.endswith("TAIL"))
        self.assertIn("characters omitted", truncated)
        self.assertLess(len(truncated), 300)
        self.assertEqual(truncate_output("short", limit=200), "short")

    def test_environment_secret_never_reaches_error_output(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        script = os.path.join(root, "taskmanager.py")
        with open(script, "w", encoding="utf-8") as handle:
            handle.write("import os, sys\nprint('db password is', os.environ['SUDARSHAN_TEST_PASSWORD'])\nsys.exit(2)\n")
        with mock.patch.dict(os.environ, {"SUDARSHAN_TEST_PASSWORD": "correct-horse-battery-staple"}):
            result = SudarshanHarness(root, taskmanager_path=script).bootstrap("Build")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["exit_code"], 2)
        self.assertNotIn("correct-horse-battery-staple", json.dumps(result))
        self.assertIn("db password is", result["output"])


if __name__ == "__main__":
    unittest.main()
