#!/usr/bin/env python3
"""Verification tests for installed Sudarshan agents and the source tree."""

import base64
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


REPO_ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
FIXTURE_ROOT = os.path.join(os.path.dirname(__file__), "fixtures", "openclaw_blank_agent")
sys.path.insert(0, REPO_ROOT)

from verify_installation import searxng_target  # noqa: E402  # type: ignore


def _snapshot_files(root):
    paths = []
    for current_root, dirs, files in os.walk(root):
        for name in dirs:
            paths.append((os.path.relpath(os.path.join(current_root, name), root), "dir", 0))
        for name in files:
            path = os.path.join(current_root, name)
            rel = os.path.relpath(path, root)
            with open(path, "rb") as handle:
                content = handle.read()
            paths.append((rel, os.path.getsize(path), hash(content)))
    return sorted(paths)


def _closed_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _HealthServer:
    """Local stand-in for SearXNG's /healthz that records requests."""

    def __init__(self, status=200):
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                owner.requests.append((self.path, self.headers.get("Authorization")))
                body = b"OK"
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class VerifyTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.agent_root = os.path.join(self.temp_dir, "agent")
        self.overlay = os.path.join(self.agent_root, "sudarshan")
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

    def verify(self, *extra, env=None, root=None):
        run_env = dict(os.environ) if env is None else dict(env)
        if env is None or "SEARXNG_URL" not in env:
            run_env["SEARXNG_URL"] = f"http://127.0.0.1:{_closed_port()}"
        return subprocess.run(
            [sys.executable, "verify_installation.py", "--workspace", root or self.agent_root, *extra],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=120,
            env=run_env,
        )

    def edit_config(self, mutate):
        config_path = os.path.join(self.agent_root, "agent_config.json")
        with open(config_path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
        mutate(config)
        with open(config_path, "w", encoding="utf-8") as handle:
            json.dump(config, handle, indent=2)
            handle.write("\n")


class TestVerifyInstallation(VerifyTestCase):
    def test_verify_read_only_mode_does_not_mutate_install(self):
        before = _snapshot_files(self.agent_root)
        result = self.verify()
        after = _snapshot_files(self.agent_root)

        self.assertEqual(result.returncode, 0, msg=result.stderr or result.stdout)
        self.assertEqual(before, after)
        self.assertIn("imports from the overlay and is callable", result.stdout)
        self.assertIn("system intercept [SYSTEM: CONTRACT_MUTATION_EVENT]", result.stdout)

    def test_verify_fails_when_router_handler_is_wrong(self):
        self.edit_config(lambda config: config["commands"]["/taskmanager"].update(handler="broken_handler"))
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)

    def test_verify_fails_when_required_bundle_directory_is_missing(self):
        shutil.rmtree(os.path.join(self.overlay, "skills"))
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)

    def test_verify_fails_when_a_registry_intercept_is_missing(self):
        self.edit_config(lambda config: config["system_intercepts"].pop("[SYSTEM: SEARXNG_TIMEOUT]"))
        result = self.verify()
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing or incorrect system intercept [SYSTEM: SEARXNG_TIMEOUT]", result.stdout)


class TestVerifierChecks(VerifyTestCase):
    def test_strict_mode_turns_warnings_into_errors(self):
        relaxed = self.verify()
        self.assertEqual(relaxed.returncode, 0, msg=relaxed.stdout)
        warnings = int(re.search(r"Warnings: (\d+)", relaxed.stdout).group(1))
        self.assertGreater(warnings, 0)
        self.assertIn("SearXNG not reachable", relaxed.stdout)

        strict = self.verify("--strict")
        self.assertEqual(strict.returncode, 1)
        self.assertIn("Strict mode", strict.stdout)

    @unittest.skipIf(os.name == "nt", "uses a POSIX shell stub for docker")
    def test_strict_mode_passes_when_every_optional_dependency_answers(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        version = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip()
        if int(re.match(r"v?(\d+)", version).group(1)) < 18:
            self.skipTest("node is older than 18")
        fake_bin = os.path.join(self.temp_dir, "bin")
        os.makedirs(fake_bin)
        docker = os.path.join(fake_bin, "docker")
        with open(docker, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\nexit 0\n")
        os.chmod(docker, 0o755)
        server = _HealthServer()
        self.addCleanup(server.close)
        env = dict(os.environ)
        env["PATH"] = fake_bin + os.pathsep + env.get("PATH", "")
        env["SEARXNG_URL"] = f"http://127.0.0.1:{server.port}"

        result = self.verify("--strict", env=env)
        self.assertEqual(result.returncode, 0, msg=result.stdout)
        self.assertIn("Warnings: 0", result.stdout)

    def test_searxng_url_is_honored_and_credentials_are_not_printed(self):
        server = _HealthServer()
        self.addCleanup(server.close)
        env = dict(os.environ, SEARXNG_URL=f"http://agent:s3cret-pass-word@127.0.0.1:{server.port}/searx/")
        result = self.verify(env=env)
        self.assertEqual(result.returncode, 0, msg=result.stdout)
        self.assertIn(f"SearXNG at http://127.0.0.1:{server.port}/searx", result.stdout)
        self.assertNotIn("s3cret-pass-word", result.stdout + result.stderr)
        expected_auth = "Basic " + base64.b64encode(b"agent:s3cret-pass-word").decode("ascii")
        self.assertEqual(server.requests, [("/searx/healthz", expected_auth)])

        failing = _HealthServer(status=503)
        self.addCleanup(failing.close)
        result = self.verify(env=dict(os.environ, SEARXNG_URL=f"http://127.0.0.1:{failing.port}"))
        self.assertIn("returned HTTP 503", result.stdout)

    def test_searxng_target_strips_credentials(self):
        url, display, headers = searxng_target({"SEARXNG_URL": "https://u:p%40ss@search.example:8443/base/?x=1"})
        self.assertEqual(url, "https://search.example:8443/base/healthz")
        self.assertEqual(display, "https://search.example:8443/base")
        self.assertEqual(headers["Authorization"], "Basic " + base64.b64encode(b"u:p@ss").decode("ascii"))
        self.assertEqual(searxng_target({})[0], "http://127.0.0.1:8080/healthz")

    @unittest.skipIf(os.name == "nt", "symlinks need extra privileges on Windows")
    def test_workspace_symlink_escape_fails(self):
        outside = os.path.join(self.temp_dir, "outside")
        os.makedirs(outside)
        workspace = os.path.join(self.agent_root, "workspace")
        shutil.rmtree(workspace)
        os.symlink(outside, workspace)
        result = self.verify()
        self.assertEqual(result.returncode, 1)
        self.assertIn("escapes the agent root", result.stdout)

    @unittest.skipIf(os.name == "nt", "symlinks need extra privileges on Windows")
    def test_overlay_file_symlink_escape_fails(self):
        outside_file = os.path.join(self.temp_dir, "SOUL.md")
        with open(outside_file, "w", encoding="utf-8") as handle:
            handle.write("# outside")
        soul = os.path.join(self.overlay, "SOUL.md")
        os.remove(soul)
        os.symlink(outside_file, soul)
        result = self.verify()
        self.assertEqual(result.returncode, 1)
        self.assertIn("SOUL.md resolves outside", result.stdout)

    def test_import_check_fails_for_a_broken_handler_module(self):
        with open(os.path.join(self.overlay, "openclaw_router_bridge.py"), "a", encoding="utf-8") as handle:
            handle.write("\ndef broken(:\n")
        result = self.verify()
        self.assertEqual(result.returncode, 1)
        self.assertIn("failed the import check", result.stdout)
        self.assertIn("SyntaxError", result.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.overlay, "__pycache__")))

    def test_import_check_fails_for_a_non_callable_or_wrong_signature_handler(self):
        bridge = os.path.join(self.overlay, "openclaw_router_bridge.py")
        with open(bridge, "a", encoding="utf-8") as handle:
            handle.write("\nhandle_status = None\n\ndef handle_input():\n    return {}\n")
        result = self.verify()
        self.assertEqual(result.returncode, 1)
        self.assertIn("handler openclaw_router_bridge.handle_status failed the import check: handle_status is missing or not callable", result.stdout)
        self.assertIn("openclaw_router_bridge.handle_input failed the import check: does not accept (agent_root, raw_command)", result.stdout)

    def test_plugin_files_must_parse(self):
        with open(os.path.join(self.overlay, "openclaw_plugins", "kill_subagent.json"), "w", encoding="utf-8") as handle:
            handle.write("{")
        with open(os.path.join(self.overlay, "openclaw_plugins", "list_subagents.json"), "w", encoding="utf-8") as handle:
            json.dump({"name": "other", "parameters": {}}, handle)
        result = self.verify()
        self.assertEqual(result.returncode, 1)
        self.assertIn("plugin schema openclaw_plugins/kill_subagent.json does not parse", result.stdout)
        self.assertIn("openclaw_plugins/list_subagents.json needs name 'list_subagents'", result.stdout)

    def test_the_overlay_manifest_and_version_are_used(self):
        for name in ("VERSION",):
            with open(os.path.join(self.overlay, name), "w", encoding="utf-8") as handle:
                handle.write("99.0.0\n")
        manifest_path = os.path.join(self.overlay, "install_manifest.json")
        with open(manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
        manifest["version"] = "99.0.0"
        manifest["required_root_files"].append("EXTRA_ONLY_IN_OVERLAY.md")
        with open(manifest_path, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle)
        self.edit_config(lambda config: config["sudarshan"].update(version="99.0.0"))

        result = self.verify()
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing EXTRA_ONLY_IN_OVERLAY.md", result.stdout)
        self.assertIn("configured version matches the overlay VERSION 99.0.0", result.stdout)
        self.assertIn("the overlay is 99.0.0", result.stdout)

        with open(os.path.join(self.overlay, "EXTRA_ONLY_IN_OVERLAY.md"), "w", encoding="utf-8") as handle:
            handle.write("present")
        self.assertEqual(self.verify().returncode, 0)
        self.assertEqual(self.verify("--strict").returncode, 1)

    def test_source_tree_verification_passes(self):
        result = self.verify(root=REPO_ROOT)
        self.assertEqual(result.returncode, 0, msg=result.stdout)
        self.assertIn("Source Tree Verification", result.stdout)
        self.assertIn("host contract defines", result.stdout)


if __name__ == "__main__":
    unittest.main()
