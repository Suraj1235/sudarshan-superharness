#!/usr/bin/env python3
"""Run the Node.js tests for skills/os_search/search.js when Node.js 18+ is available."""

import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
NODE_TESTS = ROOT / "tests" / "node"


def _node_major(node):
    try:
        output = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.match(r"v?(\d+)", output)
    return int(match.group(1)) if match else None


class TestSearchJs(unittest.TestCase):
    def test_node_suite_passes(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        major = _node_major(node)
        if major is None or major < 18:
            self.skipTest(f"search.js needs Node.js 18+, found {major}")
        # Explicit file paths: Node 22+ treats a directory argument as a module path, not a test folder.
        files = sorted(str(path) for path in NODE_TESTS.glob("*.test.mjs"))
        self.assertTrue(files, "no Node tests found")
        env = {key: value for key, value in os.environ.items() if key != "SEARXNG_URL"}
        env["SUDARSHAN_PYTHON"] = sys.executable
        result = subprocess.run(
            [node, "--test", *files],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            env=env,
        )
        self.assertEqual(result.returncode, 0, msg=(result.stdout + "\n" + result.stderr)[-6000:])
        self.assertRegex(result.stdout, r"(?m)^\D*fail 0\s*$")

    def test_search_js_parses_on_the_installed_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        result = subprocess.run(
            [node, "--check", str(ROOT / "skills" / "os_search" / "search.js")],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)


if __name__ == "__main__":
    unittest.main()
