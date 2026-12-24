#!/usr/bin/env python3
"""Tests for release/version/install manifest parity."""

import inspect
import json
import os
import sys
import unittest

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.9 and 3.10
    import tomli as tomllib


REPO_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, REPO_ROOT)

import protocol_assets  # noqa: E402  # type: ignore
from openclaw_patcher import patch_agent  # noqa: E402  # type: ignore
from protocol_assets import load_install_manifest, load_version, repo_root  # noqa: E402  # type: ignore


# Build-only files; pyproject.toml stays in required_root_files as reference metadata.
PACKAGING_ONLY = ("setup.py", "MANIFEST.in")


class TestReleaseManifest(unittest.TestCase):
    def test_version_matches_manifest(self):
        manifest = load_install_manifest()
        self.assertEqual(load_version(), manifest["version"])

    def test_required_root_files_exist(self):
        manifest = load_install_manifest()
        root = repo_root()
        for relative_path in manifest["required_root_files"]:
            with self.subTest(path=relative_path):
                self.assertTrue(
                    os.path.exists(os.path.join(root, relative_path)),
                    msg=f"Missing required root file: {relative_path}",
                )

    def test_packaging_files_are_not_part_of_the_overlay(self):
        manifest = load_install_manifest()
        for name in PACKAGING_ONLY:
            self.assertNotIn(name, manifest["required_root_files"])

    def test_python_root_files_are_packaged_modules(self):
        manifest = load_install_manifest()
        with open(os.path.join(REPO_ROOT, "pyproject.toml"), "rb") as handle:
            modules = set(tomllib.load(handle)["tool"]["setuptools"]["py-modules"])
        missing = [
            relative for relative in manifest["required_root_files"]
            if relative.endswith(".py") and relative[:-3] not in modules
        ]
        self.assertEqual(missing, [], "add these modules to pyproject.toml py-modules so the wheel installer can copy them")

    def test_required_templates_exist(self):
        manifest = load_install_manifest()
        root = repo_root()
        for relative_path in manifest["required_template_files"]:
            with self.subTest(path=relative_path):
                self.assertTrue(
                    os.path.exists(os.path.join(root, relative_path)),
                    msg=f"Missing required template file: {relative_path}",
                )

    def test_bundle_directories_include_examples(self):
        manifest = load_install_manifest()
        for directory in ("docs/assets", "skills", "infrastructure", "templates", "examples"):
            self.assertIn(directory, manifest["required_bundle_directories"])
            self.assertTrue(os.path.isdir(os.path.join(repo_root(), directory)), directory)

    def test_example_path_finds_bundled_examples_and_rejects_escapes(self):
        bridge = protocol_assets.example_path("demo_command_bridge.py")
        self.assertTrue(os.path.isfile(bridge))
        self.assertEqual(os.path.basename(os.path.dirname(bridge)), "examples")
        self.assertTrue(os.path.isfile(protocol_assets.example_path("fresh_openclaw_demo/README.md")))
        with self.assertRaises(FileNotFoundError):
            protocol_assets.example_path("no_such_example.py")
        for unsafe in ("../VERSION", "/etc/passwd", "C:\\Windows", "", "a/../../VERSION"):
            with self.subTest(name=unsafe), self.assertRaises(ValueError):
                protocol_assets.example_path(unsafe)

    def test_required_plugin_schemas_exist(self):
        manifest = load_install_manifest()
        root = repo_root()
        for relative_path in manifest["required_openclaw_plugin_files"]:
            with self.subTest(path=relative_path):
                path = os.path.join(root, relative_path)
                self.assertTrue(os.path.exists(path), msg=f"Missing plugin schema: {relative_path}")
                with open(path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                self.assertIn("name", data)
                self.assertIn("parameters", data)
                self.assertEqual(data["name"], os.path.splitext(os.path.basename(relative_path))[0])

    def test_plugin_schemas_match_the_code(self):
        with open(os.path.join(REPO_ROOT, "openclaw_plugins", "spawn_subagent.json"), encoding="utf-8") as handle:
            spawn = json.load(handle)["parameters"]["properties"]
        for key in ("task", "model", "thinking", "timeoutSeconds", "toolPolicy", "contextSharing", "workspace_root", "read_first"):
            self.assertIn(key, spawn)
        with open(os.path.join(REPO_ROOT, "openclaw_plugins", "patch_identity.json"), encoding="utf-8") as handle:
            patch_params = set(json.load(handle)["parameters"]["properties"])
        self.assertEqual(patch_params, set(inspect.signature(patch_agent).parameters))


if __name__ == "__main__":
    unittest.main()
