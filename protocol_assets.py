#!/usr/bin/env python3
"""Shared release/install/template assets for Sudarshan.

Assets (VERSION, install_manifest.json, templates, skills, plugin schemas,
examples, the host contract) are found in one of these layouts:

- source checkout or editable install: next to this module;
- installed overlay (``<agent>/sudarshan/``): next to this module;
- wheel install: in the ``sudarshan_assets`` package beside this module in
  site-packages (located directly or through ``importlib.resources``).
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterator, List, Optional, Union


_CODE_ROOT = Path(__file__).resolve().parent
_BUNDLE_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "node_modules")

PathLike = Union[str, "os.PathLike[str]"]


def _is_asset_root(candidate: Path) -> bool:
    return (
        (candidate / "VERSION").is_file()
        and (candidate / "install_manifest.json").is_file()
        and (candidate / "templates").is_dir()
    )


def _packaged_asset_dir() -> Optional[Path]:
    try:
        from importlib.resources import files

        packaged = Path(str(files("sudarshan_assets")))
    except (ImportError, TypeError, ValueError):
        return None
    return packaged if packaged.is_dir() else None


def _asset_root_candidates() -> Iterator[Path]:
    """Candidate asset roots in priority order; the package import happens only if needed."""
    seen: List[Path] = []
    for candidate in (_CODE_ROOT, _CODE_ROOT / "sudarshan_assets"):
        seen.append(candidate)
        yield candidate
    packaged = _packaged_asset_dir()
    if packaged is not None and packaged not in seen:
        yield packaged


def _find_asset_root() -> Path:
    searched: List[str] = []
    for candidate in _asset_root_candidates():
        if _is_asset_root(candidate):
            return candidate
        searched.append(str(candidate))
    raise RuntimeError(f"Sudarshan runtime assets are missing from this installation (searched: {', '.join(searched)})")


_ASSET_ROOT = _find_asset_root()


def _root(root: Optional[PathLike]) -> Path:
    return Path(root) if root is not None else _ASSET_ROOT


def code_root() -> str:
    """Directory holding the Python modules (source tree, overlay, or site-packages)."""
    return str(_CODE_ROOT)


def repo_root() -> str:
    """Directory holding the runtime assets."""
    return str(_ASSET_ROOT)


def repo_path(*parts: str) -> str:
    return str(_ASSET_ROOT.joinpath(*parts))


def templates_root() -> str:
    return repo_path("templates")


def load_version(root: Optional[PathLike] = None) -> str:
    return _root(root).joinpath("VERSION").read_text(encoding="utf-8").strip()


def load_install_manifest(root: Optional[PathLike] = None) -> Dict[str, Any]:
    base = _root(root)
    data = json.loads((base / "install_manifest.json").read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("install_manifest.json must contain a JSON object")
    if data.get("version") != load_version(base):
        raise ValueError("install_manifest.json version does not match VERSION")
    return data


def host_contract_path(root: Optional[PathLike] = None) -> str:
    return str(_root(root) / "SUDARSHAN_HOST_CONTRACT.json")


def load_host_contract(path: Optional[PathLike] = None) -> Dict[str, Any]:
    contract_path = Path(path) if path is not None else Path(host_contract_path())
    data = json.loads(contract_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{contract_path.name} must contain a JSON object")
    return data


def _relative_parts(value: str, field_name: str) -> List[str]:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError(f"{field_name} must be a non-empty relative path")
    portable = value.replace("\\", "/")
    if portable.startswith("/") or (len(portable) > 1 and portable[1] == ":"):
        raise ValueError(f"{field_name} must be a relative path: {value}")
    parts = [part for part in PurePosixPath(portable).parts if part not in ("", ".")]
    if not parts or ".." in parts:
        raise ValueError(f"{field_name} must stay inside the examples directory: {value}")
    return parts


def example_path(name: str) -> str:
    """Return the path of a bundled example (for example ``demo_command_bridge.py``).

    Works from a checkout, an installed overlay, and a wheel install, where the
    examples ship as ``sudarshan_assets/examples/``.
    """
    parts = _relative_parts(name, "example name")
    candidate = _ASSET_ROOT.joinpath("examples", *parts)
    if candidate.exists():
        return str(candidate)
    for root in _asset_root_candidates():
        candidate = root.joinpath("examples", *parts)
        if root != _ASSET_ROOT and candidate.exists():
            return str(candidate)
    raise FileNotFoundError(f"Sudarshan example not found: {name}")


def template_path(relative_path: str) -> str:
    clean = relative_path.replace("\\", "/")
    if clean.startswith("templates/"):
        clean = clean.split("templates/", 1)[1]
    return repo_path("templates", *clean.split("/"))


def _render_text(raw: str) -> str:
    return raw.replace("{{VERSION}}", load_version())


def load_template_text(relative_path: str) -> str:
    path = Path(template_path(relative_path))
    return _render_text(path.read_text(encoding="utf-8"))


def load_template_json(relative_path: str) -> Dict[str, Any]:
    return json.loads(load_template_text(relative_path))


def write_text(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Path(path).write_text(content, encoding="utf-8")


def write_json(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Path(path).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def install_template(relative_path: str, destination_path: str, overwrite: bool = False) -> bool:
    if os.path.exists(destination_path) and not overwrite:
        return False
    if relative_path.endswith(".json"):
        write_json(destination_path, load_template_json(relative_path))
    else:
        write_text(destination_path, load_template_text(relative_path))
    return True


def install_required_templates(workspace_root: str, overwrite: bool = False) -> Dict[str, bool]:
    manifest = load_install_manifest()
    results: Dict[str, bool] = {}
    for relative_path in manifest["required_template_files"]:
        relative_template = relative_path.split("templates/", 1)[1]
        if relative_template.startswith("enterprise_state/"):
            destination = os.path.join(workspace_root, relative_template)
        elif relative_template.startswith("workspace/"):
            destination = os.path.join(workspace_root, relative_template.split("workspace/", 1)[1])
        else:
            destination = os.path.join(workspace_root, relative_template)
        results[relative_template] = install_template(relative_template, destination, overwrite=overwrite)
    return results


def root_file_source(relative_path: str) -> str:
    """Locate a required root file.

    Python modules come from the module directory (site-packages for a wheel),
    every other file from the asset root.
    """
    parts = relative_path.replace("\\", "/").split("/")
    candidates = []
    if relative_path.endswith(".py"):
        candidates.append(_CODE_ROOT.joinpath(*parts))
    candidates.append(_ASSET_ROOT.joinpath(*parts))
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    searched = ", ".join(str(candidate.parent) for candidate in candidates)
    raise FileNotFoundError(f"Required file {relative_path} is missing from this installation (searched: {searched})")


def copy_required_root_files(destination_root: str, overwrite: bool = False) -> Dict[str, bool]:
    manifest = load_install_manifest()
    copied: Dict[str, bool] = {}
    for relative_path in manifest["required_root_files"]:
        source = root_file_source(relative_path)
        destination = os.path.join(destination_root, relative_path)
        if os.path.exists(destination) and not overwrite:
            copied[relative_path] = False
            continue
        os.makedirs(os.path.dirname(destination) or destination_root, exist_ok=True)
        shutil.copy2(source, destination)
        copied[relative_path] = True
    return copied


def copy_required_plugin_files(destination_root: str, overwrite: bool = False) -> Dict[str, bool]:
    manifest = load_install_manifest()
    copied: Dict[str, bool] = {}
    for relative_path in manifest["required_openclaw_plugin_files"]:
        source = os.path.join(repo_root(), relative_path)
        if not os.path.isfile(source):
            raise FileNotFoundError(f"Required plugin schema {relative_path} is missing from this installation")
        destination = os.path.join(destination_root, relative_path)
        if os.path.exists(destination) and not overwrite:
            copied[relative_path] = False
            continue
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        shutil.copy2(source, destination)
        copied[relative_path] = True
    return copied


def copy_required_bundle_directories(destination_root: str, overwrite: bool = True) -> Dict[str, bool]:
    manifest = load_install_manifest()
    copied: Dict[str, bool] = {}
    for relative_path in manifest.get("required_bundle_directories", []):
        source = os.path.join(repo_root(), relative_path)
        if not os.path.isdir(source):
            raise FileNotFoundError(f"Required directory {relative_path}/ is missing from this installation")
        destination = os.path.join(destination_root, relative_path)
        if os.path.exists(destination) and not overwrite:
            copied[relative_path] = False
            continue
        shutil.copytree(source, destination, dirs_exist_ok=True, ignore=_BUNDLE_IGNORE)
        copied[relative_path] = True
    return copied


def ensure_required_directories(destination_root: str) -> None:
    manifest = load_install_manifest()
    for relative_path in manifest["required_directories"]:
        os.makedirs(os.path.join(destination_root, relative_path), exist_ok=True)
