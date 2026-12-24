#!/usr/bin/env python3
"""Fresh-agent install, dry-run, rollback, repair, uninstall, and wrapper tests."""

import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock


REPO_ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
FIXTURE_ROOT = os.path.join(os.path.dirname(__file__), "fixtures", "openclaw_blank_agent")
sys.path.insert(0, REPO_ROOT)

import install  # noqa: E402  # type: ignore
from platform_harness import system_intercepts  # noqa: E402  # type: ignore


def _snapshot(root):
    entries = []
    for current_root, dirs, files in os.walk(root):
        for name in dirs:
            entries.append((os.path.relpath(os.path.join(current_root, name), root), "dir", None))
        for name in files:
            path = os.path.join(current_root, name)
            with open(path, "rb") as handle:
                entries.append((os.path.relpath(path, root), "file", handle.read()))
    return sorted(entries)


def _leftovers(root):
    return sorted(
        name for name in os.listdir(root)
        if name.startswith((".sudarshan-", "sudarshan-stage-")) or name.endswith((".sudarshan-backup", ".tmp"))
    )


class InstallTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.agent_root = os.path.join(self.temp_dir, "agent")
        shutil.copytree(FIXTURE_ROOT, self.agent_root)
        self.config_path = os.path.join(self.agent_root, "agent_config.json")
        with open(self.config_path, "rb") as handle:
            self.original_bytes = handle.read()
        self.original_config = json.loads(self.original_bytes.decode("utf-8"))

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def run_install(self, *args, env=None, cwd=REPO_ROOT):
        return subprocess.run(
            [sys.executable, os.path.join(REPO_ROOT, "install.py"), *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )

    def install(self, *extra):
        result = self.run_install("--agent-root", self.agent_root, "--noninteractive", "--skip-searxng", *extra)
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        return result

    def config(self):
        with open(self.config_path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def call_in_process(self, function, *args, **kwargs):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            status = function(*args, **kwargs)
        return status, buffer.getvalue()


class TestInstallFreshAgent(InstallTestCase):
    def test_install_seeds_sudarshan_overlay_and_router_hooks(self):
        self.install()

        install_root = os.path.join(self.agent_root, "sudarshan")
        self.assertTrue(os.path.exists(os.path.join(install_root, "VERSION")))
        self.assertTrue(os.path.exists(os.path.join(install_root, "openclaw_plugins", "patch_identity.json")))
        self.assertTrue(os.path.exists(os.path.join(install_root, "examples", "demo_command_bridge.py")))
        self.assertTrue(os.path.exists(os.path.join(install_root, "infrastructure", "searxng", "native", "settings.yml")))
        for packaging_only in ("setup.py", "MANIFEST.in"):
            self.assertFalse(os.path.exists(os.path.join(install_root, packaging_only)), packaging_only)
        self.assertTrue(os.path.exists(os.path.join(install_root, "pyproject.toml")))
        self.assertEqual(_leftovers(self.agent_root), [])

        config = self.config()
        self.assertTrue(config["sudarshan"]["enabled"])
        self.assertIn("/taskmanager", config["commands"])
        self.assertIn("!status", config["commands"])
        self.assertIn("!input", config["commands"])
        self.assertIn("spawn_subagent", config["plugins"])
        self.assertEqual(config["system_intercepts"], system_intercepts())
        self.assertEqual(config["identity"]["persona_path"], "sudarshan/SOUL.md")
        self.assertEqual(config["sudarshan"]["previous_identity"], self.original_config["identity"])

    def test_install_rolls_back_when_agent_config_is_invalid(self):
        with open(self.config_path, "w", encoding="utf-8") as handle:
            handle.write("{ this is not valid json")

        result = self.run_install("--agent-root", self.agent_root, "--noninteractive", "--skip-searxng")

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.agent_root, "sudarshan", "VERSION")))
        self.assertFalse(os.path.exists(os.path.join(self.agent_root, "workspace")))

    def test_reinstall_is_idempotent_and_keeps_the_original_identity_record(self):
        self.install()
        first = self.config()
        self.install()
        self.assertEqual(self.config(), first)
        self.assertEqual(self.config()["sudarshan"]["previous_identity"]["router_rules_path"], "identity/IDENTITY.md")

    def test_noninteractive_is_documented_as_a_no_op(self):
        result = self.run_install("--help")
        self.assertEqual(result.returncode, 0)
        help_text = " ".join(result.stdout.split())
        self.assertIn("--noninteractive", help_text)
        self.assertIn("never prompts", help_text)
        for flag in ("--repair", "--uninstall", "--with-searxng", "--skip-searxng", "--dry-run"):
            self.assertIn(flag, help_text)

    def test_conflicting_flags_are_rejected(self):
        for args in (("--with-searxng", "--skip-searxng"), ("--repair", "--uninstall"), ("--uninstall", "--with-searxng")):
            with self.subTest(args=args):
                result = self.run_install("--agent-root", self.agent_root, *args)
                self.assertEqual(result.returncode, 2)
        self.assertEqual(_snapshot(self.agent_root), _snapshot(os.path.join(FIXTURE_ROOT)))

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_config_file_mode_is_preserved(self):
        os.chmod(self.config_path, 0o600)
        self.install()
        self.assertEqual(stat.S_IMODE(os.stat(self.config_path).st_mode), 0o600)

    @unittest.skipIf(os.name == "nt", "symlinks need extra privileges on Windows")
    def test_install_root_symlink_outside_the_agent_is_refused(self):
        outside = os.path.join(self.temp_dir, "outside")
        os.makedirs(outside)
        os.symlink(outside, os.path.join(self.agent_root, "sudarshan"))
        result = self.run_install("--agent-root", self.agent_root, "--skip-searxng")
        self.assertEqual(result.returncode, 1)
        self.assertIn("inside the agent root", result.stdout)
        self.assertEqual(os.listdir(outside), [])
        with open(self.config_path, "rb") as handle:
            self.assertEqual(handle.read(), self.original_bytes)


class TestDryRun(InstallTestCase):
    def test_dry_run_validates_prints_the_plan_and_writes_nothing(self):
        before = _snapshot(self.temp_dir)
        result = self.run_install("--agent-root", self.agent_root, "--dry-run", "--with-searxng")
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertEqual(_snapshot(self.temp_dir), before)
        self.assertIn("DRY RUN", result.stdout)
        self.assertIn("no files were written", result.stdout)
        self.assertIn(os.path.join(self.agent_root, "sudarshan"), result.stdout)
        self.assertIn("identity/IDENTITY.md -> sudarshan/IDENTITY.md", result.stdout)
        self.assertIn("docker compose up -d", result.stdout)

    def test_dry_run_fails_for_missing_roots_and_unsupported_configs(self):
        missing = self.run_install("--agent-root", os.path.join(self.temp_dir, "does-not-exist"), "--dry-run")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("does not exist", missing.stdout)

        os.remove(self.config_path)
        no_config = self.run_install("--agent-root", self.agent_root, "--dry-run")
        self.assertEqual(no_config.returncode, 1)
        self.assertIn("missing agent_config.json", no_config.stdout)

        for content in ("[]", '{"plugins": {}}', '{"identity": "x"}', '{"tool_policy_defaults": {"deny": "web_search"}}', "{oops"):
            with self.subTest(content=content):
                with open(self.config_path, "w", encoding="utf-8") as handle:
                    handle.write(content)
                before = _snapshot(self.temp_dir)
                result = self.run_install("--agent-root", self.agent_root, "--dry-run")
                self.assertEqual(result.returncode, 1, msg=result.stdout)
                self.assertIn("Invalid or unsupported agent_config.json", result.stdout)
                self.assertEqual(_snapshot(self.temp_dir), before)


class TestRollback(InstallTestCase):
    def test_failure_after_patching_restores_the_config_backup(self):
        with mock.patch.object(install, "_replace_tree", side_effect=OSError("simulated swap failure")):
            status, output = self.call_in_process(install.install_into_agent, self.agent_root, skip_searxng=True)
        self.assertEqual(status, 1)
        self.assertIn("simulated swap failure", output)
        self.assertIn("restored from the backup", output)
        with open(self.config_path, "rb") as handle:
            self.assertEqual(handle.read(), self.original_bytes)
        self.assertFalse(os.path.exists(os.path.join(self.agent_root, "sudarshan")))
        self.assertFalse(os.path.exists(os.path.join(self.agent_root, "workspace")))
        self.assertEqual(_leftovers(self.agent_root), [])

    def test_failure_while_staging_leaves_the_install_untouched(self):
        self.install()
        installed_config = self.config()
        overlay_before = _snapshot(os.path.join(self.agent_root, "sudarshan"))
        with mock.patch.object(install, "copy_required_bundle_directories", side_effect=OSError("disk full")):
            status, output = self.call_in_process(install.install_into_agent, self.agent_root, skip_searxng=True)
        self.assertEqual(status, 1)
        self.assertIn("disk full", output)
        self.assertEqual(self.config(), installed_config)
        self.assertEqual(_snapshot(os.path.join(self.agent_root, "sudarshan")), overlay_before)
        self.assertEqual(_leftovers(self.agent_root), [])

    def test_failed_reinstall_keeps_the_previous_overlay_and_config(self):
        self.install()
        installed_config = self.config()
        overlay_before = _snapshot(os.path.join(self.agent_root, "sudarshan"))
        real_replace = os.replace
        calls = []

        def flaky_replace(source, destination):
            calls.append((source, destination))
            if os.path.basename(source).startswith(".sudarshan-stage-"):
                raise OSError("simulated rename failure")
            return real_replace(source, destination)

        with mock.patch.object(install.os, "replace", side_effect=flaky_replace):
            status, _output = self.call_in_process(install.install_into_agent, self.agent_root, skip_searxng=True)
        self.assertEqual(status, 1)
        self.assertTrue(calls)
        self.assertEqual(self.config(), installed_config)
        self.assertEqual(_snapshot(os.path.join(self.agent_root, "sudarshan")), overlay_before)
        self.assertEqual(_leftovers(self.agent_root), [])


class TestRepairAndUninstall(InstallTestCase):
    def test_repair_reinstalls_and_runs_verification(self):
        self.install()
        soul = os.path.join(self.agent_root, "sudarshan", "SOUL.md")
        os.remove(soul)
        config = self.config()
        config["system_intercepts"].pop("[SYSTEM: PHASE_TIMEOUT]")
        with open(self.config_path, "w", encoding="utf-8") as handle:
            json.dump(config, handle)

        result = self.run_install("--agent-root", self.agent_root, "--repair", "--skip-searxng")
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertTrue(os.path.exists(soul))
        self.assertIn("Installed Agent Verification", result.stdout)
        self.assertRegex(result.stdout, r"Errors: 0\b")
        self.assertEqual(self.config()["system_intercepts"]["[SYSTEM: PHASE_TIMEOUT]"], "force_gate_check")

    def test_repair_reports_verification_failures(self):
        self.install()
        with mock.patch("verify_installation.validate_installed_agent", return_value=1) as verify:
            status, _output = self.call_in_process(install.main, ["--agent-root", self.agent_root, "--repair", "--skip-searxng"])
        self.assertEqual(status, 1)
        verify.assert_called_once()

    def test_uninstall_restores_identity_removes_keys_and_keeps_the_workspace(self):
        self.install()
        note = os.path.join(self.agent_root, "workspace", "notes.md")
        with open(note, "w", encoding="utf-8") as handle:
            handle.write("keep me")

        dry = self.run_install("--agent-root", self.agent_root, "--uninstall", "--dry-run")
        self.assertEqual(dry.returncode, 0, msg=dry.stdout)
        self.assertTrue(os.path.isdir(os.path.join(self.agent_root, "sudarshan")))
        self.assertIn("sudarshan", self.config())

        result = self.run_install("--agent-root", self.agent_root, "--uninstall")
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertEqual(self.config(), self.original_config)
        self.assertFalse(os.path.exists(os.path.join(self.agent_root, "sudarshan")))
        with open(note, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "keep me")
        self.assertEqual(_leftovers(self.agent_root), [])

        again = self.run_install("--agent-root", self.agent_root, "--uninstall")
        self.assertEqual(again.returncode, 0)
        self.assertIn("nothing to do", again.stdout)

    def test_uninstall_restores_host_entries_that_install_replaced(self):
        config = dict(self.original_config)
        config["commands"] = {"/taskmanager": {"handler": "host.tasks"}, "/help": {"handler": "host.help"}}
        config["system_intercepts"] = {"[SYSTEM: HOURLY_UPDATE]": "host_digest", "[SYSTEM: CUSTOM_HOST]": "host_custom"}  # signal-registry: ignore
        config["plugins"] = ["spawn_subagent", "host_plugin"]
        config["tool_policy_defaults"] = {"deny": ["web_search", "shell"]}
        with open(self.config_path, "w", encoding="utf-8") as handle:
            json.dump(config, handle, indent=2)

        self.install()
        installed = self.config()
        self.assertEqual(installed["commands"]["/taskmanager"]["handler"], "openclaw_router_bridge.handle_taskmanager")
        self.assertEqual(installed["plugins"].count("spawn_subagent"), 1)

        result = self.run_install("--agent-root", self.agent_root, "--uninstall")
        self.assertEqual(result.returncode, 0, msg=result.stdout)
        self.assertEqual(self.config(), config)

    def test_uninstall_refuses_a_workspace_inside_the_overlay(self):
        self.install()
        config = self.config()
        config["sudarshan"]["workspace_root"] = "sudarshan/workspace"
        with open(self.config_path, "w", encoding="utf-8") as handle:
            json.dump(config, handle)
        result = self.run_install("--agent-root", self.agent_root, "--uninstall")
        self.assertEqual(result.returncode, 1)
        self.assertIn("refusing", result.stdout)
        self.assertTrue(os.path.isdir(os.path.join(self.agent_root, "sudarshan")))


class TestSearXNGOption(InstallTestCase):
    def test_with_searxng_checks_the_bundle_and_prints_commands_without_starting_anything(self):
        fake_bin = os.path.join(self.temp_dir, "bin")
        os.makedirs(fake_bin)
        marker = os.path.join(self.temp_dir, "docker-was-called")
        env = dict(os.environ)
        if os.name != "nt":
            docker = os.path.join(fake_bin, "docker")
            with open(docker, "w", encoding="utf-8") as handle:
                handle.write(f"#!/bin/sh\ntouch '{marker}'\n")
            os.chmod(docker, 0o755)
            env["PATH"] = fake_bin + os.pathsep + env.get("PATH", "")

        result = self.run_install("--agent-root", self.agent_root, "--with-searxng", env=env)
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        overlay_searxng = os.path.join(self.agent_root, "sudarshan", "infrastructure", "searxng")
        self.assertIn("SearXNG config verified", result.stdout)
        self.assertIn("docker compose up -d", result.stdout)
        self.assertIn(overlay_searxng, result.stdout)
        if os.name != "nt":
            self.assertIn("SEARXNG_SETTINGS_PATH=", result.stdout)
            self.assertIn("native/settings.yml", result.stdout)
            self.assertIn("pip install -r", result.stdout)
        self.assertFalse(os.path.exists(marker), "the installer must not run docker")

    def test_searxng_bundle_problems_are_reported(self):
        self.assertEqual(install.check_searxng_bundle(REPO_ROOT), [])
        copy_root = os.path.join(self.temp_dir, "bundle")
        shutil.copytree(os.path.join(REPO_ROOT, "infrastructure"), os.path.join(copy_root, "infrastructure"))
        compose = os.path.join(copy_root, "infrastructure", "searxng", "docker-compose.yml")
        with open(compose, "r", encoding="utf-8") as handle:
            text = handle.read()
        with open(compose, "w", encoding="utf-8") as handle:
            handle.write(text.replace("valkey:8.1.8-alpine3.23", "valkey:latest").replace("127.0.0.1:8080:8080", "8080:8080"))
        os.remove(os.path.join(copy_root, "infrastructure", "searxng", "native", "settings.yml"))
        problems = install.check_searxng_bundle(copy_root)
        self.assertTrue(any("native/settings.yml" in problem for problem in problems), problems)
        with open(os.path.join(copy_root, "infrastructure", "searxng", "native", "settings.yml"), "w", encoding="utf-8") as handle:
            handle.write("server:\n  limiter: true\n")
        problems = " ".join(install.check_searxng_bundle(copy_root))
        for expected in ("pin image tags", "127.0.0.1:8080:8080", "bind 127.0.0.1", "disable the limiter"):
            self.assertIn(expected, problems)


class TestWrappers(InstallTestCase):
    def test_install_ps1_checks_python_and_does_not_assign_to_args(self):
        with open(os.path.join(REPO_ROOT, "install.ps1"), "r", encoding="utf-8") as handle:
            script = handle.read()
        self.assertIsNone(re.search(r"\$args\s*(\+?=)", script, re.IGNORECASE), "assigning to automatic $args")
        self.assertIn("sys.version_info >= (3, 9)", script)
        for flag in ("--noninteractive", "--repair", "--uninstall", "--with-searxng", "--skip-searxng", "--dry-run"):
            self.assertIn(f"'{flag}'", script)
        self.assertIn("exit $LASTEXITCODE", script)

    @unittest.skipIf(os.name == "nt" or not shutil.which("sh"), "POSIX shell wrapper")
    def test_install_sh_requires_python_39_and_forwards_arguments(self):
        env = dict(os.environ, SUDARSHAN_PYTHON=sys.executable)
        result = subprocess.run(
            ["sh", os.path.join(REPO_ROOT, "install.sh"), "--agent-root", self.agent_root, "--dry-run"],
            capture_output=True, text=True, timeout=120, env=env,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertIn("DRY RUN", result.stdout)

        old_python = os.path.join(self.temp_dir, "python-too-old")
        with open(old_python, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\nexit 1\n")
        os.chmod(old_python, 0o755)
        env["SUDARSHAN_PYTHON"] = old_python
        result = subprocess.run(
            ["sh", os.path.join(REPO_ROOT, "install.sh"), "--agent-root", self.agent_root],
            capture_output=True, text=True, timeout=60, env=env,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("3.9 or newer", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.agent_root, "sudarshan")))


if __name__ == "__main__":
    unittest.main()
