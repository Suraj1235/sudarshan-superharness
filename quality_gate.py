#!/usr/bin/env python3
"""Deterministic, model-independent verification support for the finish gate.

* ``detect_verification_commands`` infers stack checks from the workspace,
  pruning vendored and build directories without walking them.
* ``isolated_python_environment`` gives each verification command
  ``PYTHONDONTWRITEBYTECODE=1`` and a fresh, empty ``PYTHONPYCACHEPREFIX``
  directory, so stale ``__pycache__`` bytecode can never satisfy a check.
* ``zero_tests_reason`` recognizes test runs that executed no tests.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from engine_tools import LISTING_IGNORED_DIRECTORIES


_IGNORED_PARTS = set(LISTING_IGNORED_DIRECTORIES)
MAX_DETECTION_FILES = 50_000
_COMPILEALL_EXCLUDE = (
    r"(^|[\\/])("
    + "|".join(re.escape(name) for name in sorted(_IGNORED_PARTS))
    + r")([\\/]|$)"
)
_NPM_DEFAULT_TEST = re.compile(
    r"""^\s*echo\s+["']?Error:\s*no test specified["']?\s*&&\s*exit\s+1\s*$""", re.I
)

_ZERO_TEST_PATTERNS: Tuple[Tuple["re.Pattern[str]", str], ...] = (
    (re.compile(r"^Ran 0 tests? in ", re.M), "unittest reported 'Ran 0 tests'"),
    (re.compile(r"\bNO TESTS RAN\b"), "unittest reported 'NO TESTS RAN'"),
    (re.compile(r"\bno tests ran\b", re.I), "pytest reported 'no tests ran'"),
    (re.compile(r"^\s*(?:#|\u2139)\s*tests 0\s*$", re.M), "node --test reported 'tests 0'"),
    (re.compile(r"\bNo tests? (?:files )?found\b", re.I), "test runner reported 'No tests found'"),
)


def _project_files(root: Path) -> Iterator[Tuple[Path, Path]]:
    count = 0
    for current, dirnames, filenames in os.walk(str(root), topdown=True, followlinks=False):
        dirnames[:] = sorted(name for name in dirnames if name not in _IGNORED_PARTS)
        base = Path(current)
        for name in sorted(filenames):
            path = base / name
            yield path, path.relative_to(root)
            count += 1
            if count >= MAX_DETECTION_FILES:
                return


def _package_scripts(package_path: Path) -> Dict[str, object]:
    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(package, dict):
        return {}
    scripts = package.get("scripts")
    return scripts if isinstance(scripts, dict) else {}


def detect_verification_commands(workspace_root: str) -> List[List[str]]:
    """Return stack-aware checks the model cannot remove from the finish gate."""
    root = Path(workspace_root).resolve()
    files = list(_project_files(root))
    relative_names = {relative.as_posix() for _, relative in files}
    commands: List[List[str]] = []

    python_files = [relative for path, relative in files if path.suffix == ".py"]
    if python_files:
        commands.append([sys.executable, "-m", "compileall", "-q", "-x", _COMPILEALL_EXCLUDE, "."])
        has_python_tests = any(
            relative.name.startswith("test_") or relative.name.endswith("_test.py")
            for relative in python_files
        )
        if has_python_tests:
            pytest_configured = any(
                name in relative_names for name in ("pytest.ini", "tox.ini", "setup.cfg", "conftest.py")
            )
            pyproject = root / "pyproject.toml"
            try:
                if pyproject.is_file() and "pytest" in pyproject.read_text(
                    encoding="utf-8", errors="ignore"
                ).lower():
                    pytest_configured = True
            except OSError:
                pass
            if pytest_configured:
                commands.append([sys.executable, "-m", "pytest", "-q"])
            else:
                commands.append([sys.executable, "-m", "unittest", "discover", "-q"])

    package_path = root / "package.json"
    if package_path.is_file():
        scripts = _package_scripts(package_path)
        if scripts.get("lint"):
            commands.append(["npm", "run", "lint"])
        test_script = scripts.get("test")
        if test_script and not _NPM_DEFAULT_TEST.match(str(test_script)):
            command = ["npm", "test"]
            if "vitest" in str(test_script).lower():
                command.extend(["--", "--run"])
            commands.append(command)
        if scripts.get("build"):
            commands.append(["npm", "run", "build"])

    if "Cargo.toml" in relative_names:
        commands.append(["cargo", "test"])
    if "go.mod" in relative_names:
        commands.append(["go", "test", "./..."])
    if "pom.xml" in relative_names:
        commands.append(["mvn", "test"])
    if "build.gradle" in relative_names or "build.gradle.kts" in relative_names:
        wrapper = "gradlew" if os.name == "nt" else "./gradlew"
        commands.append([wrapper, "test"])

    unique: List[List[str]] = []
    seen = set()
    for command in commands:
        key = tuple(command)
        if key not in seen:
            unique.append(command)
            seen.add(key)
    return unique


def _is_pytest(argv: Sequence[str]) -> bool:
    if not argv:
        return False
    executable = os.path.basename(str(argv[0]).replace("\\", "/")).lower()
    if executable in {"pytest", "pytest.exe", "py.test"}:
        return True
    items = [str(item) for item in argv]
    for index, item in enumerate(items[:-1]):
        if item == "-m" and items[index + 1] == "pytest":
            return True
    return False


def zero_tests_reason(
    argv: Sequence[str],
    returncode: Optional[int],
    stdout: str,
    stderr: str,
) -> Optional[str]:
    """Return why a verification run counts as having executed zero tests, or None."""
    if _is_pytest(argv) and returncode == 5:
        return "pytest collected no tests (exit code 5)"
    output = f"{stdout or ''}\n{stderr or ''}"
    for pattern, reason in _ZERO_TEST_PATTERNS:
        if pattern.search(output):
            return reason
    return None


@contextmanager
def isolated_python_environment(owner_uid: Optional[int] = None, owner_gid: Optional[int] = None) -> Iterator[Dict[str, str]]:
    """Yield env overrides with no bytecode writes and a fresh, empty pycache prefix."""
    prefix = tempfile.mkdtemp(prefix="sudarshan-pycache-")
    try:
        if owner_uid is not None and hasattr(os, "chown"):
            try:
                os.chown(prefix, owner_uid, -1 if owner_gid is None else owner_gid)
            except OSError:
                pass
        yield {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": prefix}
    finally:
        shutil.rmtree(prefix, ignore_errors=True)


__all__ = [
    "detect_verification_commands",
    "isolated_python_environment",
    "zero_tests_reason",
]
