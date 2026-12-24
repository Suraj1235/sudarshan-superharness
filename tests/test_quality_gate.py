import json
import os
import subprocess
import sys
import tempfile
import unittest

from quality_gate import (
    _COMPILEALL_EXCLUDE,
    detect_verification_commands,
    isolated_python_environment,
    zero_tests_reason,
)


def _write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)


class TestQualityGate(unittest.TestCase):
    def test_python_project_gets_compile_and_test_commands(self):
        # Changed in 17.0: compileall now excludes vendored and build trees (-x).
        with tempfile.TemporaryDirectory() as workspace:
            _write(os.path.join(workspace, "app.py"), "VALUE = 1\n")
            _write(os.path.join(workspace, "test_app.py"), "import unittest\n")

            commands = detect_verification_commands(workspace)

            self.assertIn(
                [sys.executable, "-m", "compileall", "-q", "-x", _COMPILEALL_EXCLUDE, "."], commands
            )
            self.assertIn([sys.executable, "-m", "unittest", "discover", "-q"], commands)

    def test_package_scripts_are_detected_without_shell_strings(self):
        with tempfile.TemporaryDirectory() as workspace:
            with open(os.path.join(workspace, "package.json"), "w", encoding="utf-8") as handle:
                json.dump(
                    {"scripts": {"lint": "eslint .", "test": "vitest", "build": "vite build"}},
                    handle,
                )

            commands = detect_verification_commands(workspace)

            self.assertEqual(
                commands,
                [["npm", "run", "lint"], ["npm", "test", "--", "--run"], ["npm", "run", "build"]],
            )

    def test_malformed_package_json_never_crashes_detection(self):
        for content in ("[]", "null", '{"scripts": []}', '{"scripts": null}', "{broken", '"text"'):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as workspace:
                _write(os.path.join(workspace, "package.json"), content)
                self.assertEqual(detect_verification_commands(workspace), [])

    def test_only_the_npm_placeholder_test_script_is_skipped(self):
        with tempfile.TemporaryDirectory() as workspace:
            package = os.path.join(workspace, "package.json")
            _write(package, json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}))
            self.assertEqual(detect_verification_commands(workspace), [])
            _write(package, json.dumps({"scripts": {"test": "jest --ci # was: no test specified"}}))
            self.assertEqual(detect_verification_commands(workspace), [["npm", "test"]])

    def test_vendored_trees_are_not_walked_or_detected(self):
        with tempfile.TemporaryDirectory() as workspace:
            _write(os.path.join(workspace, "node_modules", "pkg", "test_x.py"), "x = 1\n")
            _write(os.path.join(workspace, "target", "gen.py"), "x = 1\n")
            _write(os.path.join(workspace, "build", "Cargo.toml"), "")
            self.assertEqual(detect_verification_commands(workspace), [])

    def test_compileall_skips_broken_vendored_code(self):
        with tempfile.TemporaryDirectory() as workspace:
            _write(os.path.join(workspace, "app.py"), "VALUE = 1\n")
            _write(os.path.join(workspace, ".venv", "lib", "py2.py"), "print 'python 2'\n")
            command = detect_verification_commands(workspace)[0]
            with isolated_python_environment() as overrides:
                env = dict(os.environ, **overrides)
                result = subprocess.run(command, cwd=workspace, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(os.path.exists(os.path.join(workspace, "__pycache__")))


class TestZeroTests(unittest.TestCase):
    def test_recognizes_each_runner(self):
        cases = [
            ([sys.executable, "-m", "unittest"], 0, "", "\n----\nRan 0 tests in 0.000s\n\nOK\n"),
            ([sys.executable, "-m", "unittest"], 5, "", "Ran 0 tests in 0.000s\n\nNO TESTS RAN\n"),
            ([sys.executable, "-m", "pytest", "-q"], 5, "", ""),
            (["pytest"], 0, "\n==== no tests ran in 0.01s ====\n", ""),
            (["node", "--test"], 0, "# tests 0\n# suites 0\n# pass 0\n", ""),
            (["npm", "test"], 0, "\u2139 tests 0\n\u2139 pass 0\n", ""),
            (["npx", "jest"], 1, "", "No tests found, exiting with code 1\n"),
            (["npx", "vitest", "run"], 1, "No test files found, exiting with code 1\n", ""),
        ]
        for argv, code, stdout, stderr in cases:
            with self.subTest(argv=argv, stdout=stdout, stderr=stderr):
                self.assertIsNotNone(zero_tests_reason(argv, code, stdout, stderr))

    def test_real_test_runs_and_non_test_commands_pass(self):
        cases = [
            ([sys.executable, "-m", "unittest"], 0, "", "Ran 3 tests in 0.001s\n\nOK\n"),
            (["pytest"], 0, "3 passed in 0.02s\n", ""),
            (["node", "--test"], 0, "# tests 10\n# pass 10\n", ""),
            (["make", "lint"], 5, "", ""),
            ([sys.executable, "-m", "compileall", "-q", "."], 0, "", ""),
        ]
        for argv, code, stdout, stderr in cases:
            with self.subTest(argv=argv):
                self.assertIsNone(zero_tests_reason(argv, code, stdout, stderr))

    def test_real_unittest_discovery_of_nothing_is_detected(self):
        with tempfile.TemporaryDirectory() as workspace:
            _write(os.path.join(workspace, "tests", "test_app.py"), "def test_x():\n    assert False\n")
            command = [sys.executable, "-m", "unittest", "discover", "-q"]
            result = subprocess.run(command, cwd=workspace, capture_output=True, text=True)
            self.assertIsNotNone(
                zero_tests_reason(command, result.returncode, result.stdout, result.stderr)
            )


class TestStaleBytecode(unittest.TestCase):
    def test_same_size_same_mtime_rewrite_cannot_pass_on_stale_bytecode(self):
        with tempfile.TemporaryDirectory() as workspace:
            calc = os.path.join(workspace, "calc.py")
            _write(calc, "def add(a, b):\n    return a + b\n")
            _write(
                os.path.join(workspace, "test_calc.py"),
                "import unittest\nfrom calc import add\n\n"
                "class T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
            )
            subprocess.run([sys.executable, "-m", "compileall", "-q", "."], cwd=workspace, check=True)
            before = os.stat(calc)
            _write(calc, "def add(a, b):\n    return a - b\n")
            os.utime(calc, ns=(before.st_atime_ns, before.st_mtime_ns))
            after = os.stat(calc)
            self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))
            command = [sys.executable, "-m", "unittest", "discover", "-q"]

            env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
            control = subprocess.run(command, cwd=workspace, env=env, capture_output=True, text=True)
            self.assertEqual(control.returncode, 0, "control run should reuse the stale bytecode")

            with isolated_python_environment() as overrides:
                isolated = subprocess.run(
                    command, cwd=workspace, env=dict(env, **overrides), capture_output=True, text=True
                )
                prefix = overrides["PYTHONPYCACHEPREFIX"]
                self.assertEqual(os.listdir(prefix), [])
            self.assertNotEqual(isolated.returncode, 0)
            self.assertIn("FAILED", isolated.stderr)
            self.assertFalse(os.path.exists(prefix))


if __name__ == "__main__":
    unittest.main()
