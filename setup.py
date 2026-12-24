"""Setuptools hook that places canonical runtime assets inside the wheel.

``install_manifest.json`` drives the copy: non-Python root files, plugin
schemas, and every ``required_bundle_directories`` entry (templates, skills,
infrastructure, docs/assets, examples) land in ``sudarshan_assets/``. Python
root files must be top-level modules (``pyproject.toml`` ``py-modules``) so the
installer can copy them from site-packages; the build fails if one is not.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py


ROOT = Path(__file__).resolve().parent
ALWAYS_SHIPPED = {"VERSION", "install_manifest.json", "LICENSE", "README.md"}
IGNORED = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "node_modules", ".DS_Store")


class BuildPyWithAssets(build_py):
    def run(self):
        super().run()
        manifest = json.loads((ROOT / "install_manifest.json").read_text(encoding="utf-8"))
        root_files = set(manifest.get("required_root_files", [])) | ALWAYS_SHIPPED

        modules = set(self.py_modules or [])
        unpackaged = sorted(
            relative for relative in root_files if relative.endswith(".py") and Path(relative).stem not in modules
        )
        if unpackaged:
            raise RuntimeError(
                "install_manifest.json required_root_files lists Python files that are not "
                "pyproject.toml py-modules: " + ", ".join(unpackaged)
            )

        target = Path(self.build_lib) / "sudarshan_assets"
        target.mkdir(parents=True, exist_ok=True)
        for compiled in (*target.rglob("*.pyc"), *target.rglob("*.pyo")):
            compiled.unlink()
        for cache_dir in sorted(target.rglob("__pycache__"), reverse=True):
            shutil.rmtree(cache_dir)

        for relative in sorted(root_files):
            source = ROOT / relative
            if source.suffix == ".py":
                continue
            if not source.is_file():
                raise RuntimeError(f"install_manifest.json lists a missing root file: {relative}")
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)

        for relative in sorted(set(manifest.get("required_bundle_directories", []))):
            source = ROOT / relative
            if not source.is_dir():
                raise RuntimeError(f"install_manifest.json lists a missing bundle directory: {relative}")
            shutil.copytree(source, target / relative, dirs_exist_ok=True, ignore=IGNORED)

        for relative in manifest.get("required_openclaw_plugin_files", []):
            source = ROOT / relative
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)


setup(cmdclass={"build_py": BuildPyWithAssets})
