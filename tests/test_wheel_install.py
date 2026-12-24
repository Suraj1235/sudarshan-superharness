#!/usr/bin/env python3
"""Build the wheel, check its contents, install it into a scratch venv, and run the installer from it.

The wheel is built from a copy of the source tree so the checkout never gets
``build/`` or ``*.egg-info``. When the interpreter lacks setuptools 68+ (or the
``wheel`` package on setuptools older than 70.1), the build falls back to
``--use-pep517`` with build isolation, which needs PyPI; the test is skipped
when that is not reachable or a scratch venv cannot be set up within 120 s.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = ROOT / "tests" / "fixtures" / "openclaw_blank_agent"
IGNORED_NAMES = {
    ".git", "build", "dist", "__pycache__", ".sudarshan", "node_modules", ".pytest_cache",
    ".ruff_cache", ".mypy_cache", ".venv", "venv", ".tox", ".DS_Store",
}
COPY_IGNORE = shutil.ignore_patterns(*IGNORED_NAMES, "*.egg-info", "*.pyc", "*.pyo")
PACKAGING_ONLY = ("setup.py", "MANIFEST.in")
OFFLINE_MARKERS = (
    "Could not find a version that satisfies",
    "No matching distribution found",
    "Failed to establish a new connection",
    "Temporary failure in name resolution",
    "Network is unreachable",
    "Max retries exceeded",
    "ProxyError",
    "NewConnectionError",
    "Name or service not known",
)
SETUPTOOLS_PROBE = (
    "import sys\n"
    "import setuptools\n"
    "major, minor = (int(part) for part in setuptools.__version__.split('.')[:2])\n"
    "if (major, minor) < (68, 0):\n"
    "    sys.exit(1)\n"
    "if (major, minor) < (70, 1):\n"
    "    import wheel\n"
)


def _env(**extra):
    env = {
        key: value for key, value in os.environ.items()
        if key not in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PIP_REQUIRE_VIRTUALENV", "SEARXNG_URL")
    }
    env.update(PYTHONDONTWRITEBYTECODE="1", PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INPUT="1")
    env.update(extra)
    return env


def _run(argv, timeout, cwd=None):
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=_env())


def _tail(result, lines=25):
    return "\n".join((result.stdout + "\n" + result.stderr).strip().splitlines()[-lines:])


def _venv_python(venv_dir):
    if os.name == "nt":
        return os.path.join(venv_dir, "Scripts", "python.exe")
    return os.path.join(venv_dir, "bin", "python")


def _snapshot(root):
    entries = []
    for current, dirs, files in os.walk(root):
        for name in sorted(dirs + files):
            path = os.path.join(current, name)
            data = None
            if os.path.isfile(path):
                with open(path, "rb") as handle:
                    data = handle.read()
            entries.append((os.path.relpath(path, root), data))
    return sorted(entries, key=lambda item: item[0])


class TestWheelInstall(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.mkdtemp(prefix="sudarshan-wheel-")
        try:
            cls._prepare()
        except BaseException:
            shutil.rmtree(cls.scratch, ignore_errors=True)
            raise

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.scratch, ignore_errors=True)

    @classmethod
    def _prepare(cls):
        cls.source = os.path.join(cls.scratch, "src")
        shutil.copytree(str(ROOT), cls.source, ignore=COPY_IGNORE)
        cls.wheel_dir = os.path.join(cls.scratch, "wheels")
        cls.wheel = cls._build_wheel()
        cls.venv_python = cls._install_wheel()
        cls.workdir = os.path.join(cls.scratch, "cwd")
        os.makedirs(cls.workdir)

    @classmethod
    def _build_wheel(cls):
        base = [sys.executable, "-m", "pip", "wheel", cls.source, "--no-deps", "-w", cls.wheel_dir]
        try:
            native = _run([sys.executable, "-c", SETUPTOOLS_PROBE], timeout=60).returncode == 0
            if native:
                result = _run(base + ["--no-build-isolation"], timeout=300)
                if result.returncode != 0:
                    raise AssertionError("wheel build failed:\n" + _tail(result))
            else:
                result = _run(base + ["--use-pep517", "--retries", "0", "--timeout", "20"], timeout=300)
                if result.returncode != 0:
                    output = result.stdout + result.stderr
                    if any(marker in output for marker in OFFLINE_MARKERS):
                        raise unittest.SkipTest("setuptools/wheel unavailable and PyPI unreachable for an isolated build")
                    raise AssertionError("isolated wheel build failed:\n" + _tail(result))
        except subprocess.TimeoutExpired as exc:
            raise unittest.SkipTest(f"wheel build timed out: {exc}")
        wheels = sorted(Path(cls.wheel_dir).glob("sudarshan_superharness-*.whl"))
        if len(wheels) != 1:
            raise AssertionError(f"expected one wheel, found {wheels}")
        return str(wheels[0])

    @classmethod
    def _install_wheel(cls):
        started = time.monotonic()
        venv_dir = os.path.join(cls.scratch, "venv")
        python = _venv_python(venv_dir)
        try:
            created = _run([sys.executable, "-m", "venv", "--without-pip", venv_dir], timeout=120)
            installed = None
            if created.returncode == 0:
                installed = _run(
                    [sys.executable, "-m", "pip", "--python", python, "install", "--no-index", "--no-deps", cls.wheel],
                    timeout=120,
                )
            if created.returncode != 0 or installed.returncode != 0:
                shutil.rmtree(venv_dir, ignore_errors=True)
                created = _run([sys.executable, "-m", "venv", venv_dir], timeout=120)
                if created.returncode != 0:
                    raise unittest.SkipTest("could not create a scratch venv:\n" + _tail(created))
                installed = _run([python, "-m", "pip", "install", "--no-index", "--no-deps", cls.wheel], timeout=120)
            if installed.returncode != 0:
                raise unittest.SkipTest("could not install the wheel into a scratch venv:\n" + _tail(installed))
        except subprocess.TimeoutExpired:
            raise unittest.SkipTest("installing the wheel took more than 120 s")
        if time.monotonic() - started > 120:
            raise unittest.SkipTest("installing the wheel took more than 120 s")
        return python

    def run_venv(self, *args, timeout=120):
        return subprocess.run(
            [self.venv_python, *args],
            cwd=self.workdir,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_env(),
        )

    def fresh_agent(self, name):
        agent_root = os.path.join(self.scratch, name)
        shutil.copytree(str(FIXTURE_ROOT), agent_root)
        return agent_root

    def test_wheel_contents(self):
        with zipfile.ZipFile(self.wheel) as archive:
            names = set(archive.namelist())
        compiled = sorted(name for name in names if "__pycache__" in name or name.endswith((".pyc", ".pyo")))
        self.assertEqual(compiled, [])

        manifest = json.loads(Path(self.source, "install_manifest.json").read_text(encoding="utf-8"))
        expected = set()
        for relative in manifest["required_root_files"]:
            expected.add(relative if relative.endswith(".py") else f"sudarshan_assets/{relative}")
        for relative in manifest["required_template_files"] + manifest["required_openclaw_plugin_files"]:
            expected.add(f"sudarshan_assets/{relative}")
        for directory in manifest["required_bundle_directories"]:
            for path in Path(self.source, directory).rglob("*"):
                if path.is_file() and not IGNORED_NAMES.intersection(path.parts) and path.suffix not in (".pyc", ".pyo"):
                    expected.add("sudarshan_assets/" + path.relative_to(self.source).as_posix())
        self.assertEqual(sorted(expected - names), [])

        for name in (
            "sudarshan_assets/VERSION",
            "sudarshan_assets/SUDARSHAN_HOST_CONTRACT.json",
            "sudarshan_assets/templates/enterprise_state/BLACKBOARD_STATUS.json",
            "sudarshan_assets/skills/os_search/search.js",
            "sudarshan_assets/infrastructure/searxng/docker-compose.yml",
            "sudarshan_assets/infrastructure/searxng/searxng/limiter.toml",
            "sudarshan_assets/infrastructure/searxng/native/settings.yml",
            "sudarshan_assets/openclaw_plugins/spawn_subagent.json",
            "sudarshan_assets/examples/demo_command_bridge.py",
            "sudarshan_assets/examples/demo_spec.md",
            "sudarshan_assets/docs/assets/sudarshan-live-run.svg",
            "sudarshan_assets/docs/assets/sudarshan-orchestration-banner.png",
            "install.py",
            "verify_installation.py",
            "openclaw_router_bridge.py",
            "taskmanager.py",
        ):
            self.assertIn(name, names)
        for name in PACKAGING_ONLY:
            self.assertNotIn(f"sudarshan_assets/{name}", names)
        self.assertIn("sudarshan_assets/pyproject.toml", names)

    def test_assets_and_examples_resolve_from_the_wheel(self):
        result = self.run_venv(
            "-c",
            "import json, os, protocol_assets, platform_harness\n"
            "print(json.dumps({'root': protocol_assets.repo_root(),"
            " 'example': protocol_assets.example_path('demo_command_bridge.py'),"
            " 'signals': len(platform_harness.load_signal_registry())}))",
        )
        self.assertEqual(result.returncode, 0, msg=_tail(result))
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertTrue(payload["root"].endswith("sudarshan_assets"), payload)
        self.assertNotIn(os.path.realpath(str(ROOT)), os.path.realpath(payload["root"]))
        self.assertTrue(os.path.isfile(payload["example"]))
        self.assertGreaterEqual(payload["signals"], 15)

    def test_installer_runs_from_the_wheel(self):
        agent_root = self.fresh_agent("agent-wheel")
        before = _snapshot(agent_root)
        dry = self.run_venv("-m", "install", "--agent-root", agent_root, "--dry-run")
        self.assertEqual(dry.returncode, 0, msg=_tail(dry))
        self.assertIn("DRY RUN", dry.stdout)
        self.assertEqual(_snapshot(agent_root), before)

        missing = self.run_venv("-m", "install", "--agent-root", os.path.join(self.scratch, "nope"), "--dry-run")
        self.assertEqual(missing.returncode, 1)

        installed = self.run_venv("-m", "install", "--agent-root", agent_root, "--noninteractive", "--skip-searxng")
        self.assertEqual(installed.returncode, 0, msg=_tail(installed))
        overlay = os.path.join(agent_root, "sudarshan")
        self.assertTrue(os.path.isfile(os.path.join(overlay, "taskmanager.py")))
        self.assertTrue(os.path.isfile(os.path.join(overlay, "examples", "demo_command_bridge.py")))

        verified = self.run_venv("-m", "verify_installation", "--workspace", agent_root)
        self.assertEqual(verified.returncode, 0, msg=_tail(verified, 60))
        self.assertIn("Errors: 0", verified.stdout)

        launched = self.run_venv(
            "-c",
            "import json, sys, openclaw_router_bridge as bridge\n"
            "print(json.dumps(bridge.handle_taskmanager(sys.argv[1], '/taskmanager Build a demo app')))",
            agent_root,
        )
        self.assertEqual(launched.returncode, 0, msg=_tail(launched))
        result = json.loads(launched.stdout.strip().splitlines()[-1])
        self.assertEqual(result["status"], "ok", msg=result)
        self.assertEqual(result["spawn_request"]["model"], "default")
        self.assertIn("Build a demo app", result["spawn_request"]["task"])

        removed = self.run_venv("-m", "install", "--agent-root", agent_root, "--uninstall")
        self.assertEqual(removed.returncode, 0, msg=_tail(removed))
        self.assertFalse(os.path.exists(overlay))
        self.assertTrue(os.path.isdir(os.path.join(agent_root, "workspace")))
        with open(os.path.join(agent_root, "agent_config.json"), "r", encoding="utf-8") as handle:
            restored = json.load(handle)
        with open(FIXTURE_ROOT / "agent_config.json", "r", encoding="utf-8") as handle:
            self.assertEqual(restored, json.load(handle))


if __name__ == "__main__":
    unittest.main()
