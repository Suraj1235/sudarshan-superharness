#!/usr/bin/env python3
"""Install, repair, or uninstall Sudarshan in a supported OpenClaw agent root.

Runs from a source checkout (``python install.py``), an installed overlay, or a
wheel install (``python -m install``). The agent root must contain
``agent_config.json``. The installer:

1. validates the agent root, the config (an in-memory patch), and the asset bundle;
2. stages the overlay in a temporary directory inside the agent root;
3. backs up ``agent_config.json``, patches it, and swaps the staged overlay into
   ``<agent-root>/sudarshan``; if any step fails, the config backup is restored;
4. keeps ``<agent-root>/workspace`` (creating it when missing).

``--dry-run`` performs every validation step and prints the plan without writing.
``--noninteractive`` is accepted for compatibility; the installer never prompts.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import os
import re
import shlex
import shutil
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from openclaw_patcher import (
    COMMAND_HANDLERS,
    build_patched_config,
    build_unpatched_config,
    expected_identity,
    read_agent_config,
    write_agent_config,
)
from platform_harness import resolve_under_root, system_intercepts
from protocol_assets import (
    copy_required_bundle_directories,
    copy_required_plugin_files,
    copy_required_root_files,
    ensure_required_directories,
    load_install_manifest,
    load_version,
    repo_root,
    root_file_source,
)


INSTALL_SUBDIR = "sudarshan"
WORKSPACE_SUBDIR = "workspace"
CONFIG_NAME = "agent_config.json"
CONFIG_BACKUP_SUFFIX = ".sudarshan-backup"
SEARXNG_DIR = ("infrastructure", "searxng")
SEARXNG_DEFAULT_URL = "http://127.0.0.1:8080"


class InstallError(Exception):
    """A validation or install step failed; the message is safe to print."""


def _print(msg: str = "") -> None:
    print(msg, flush=True)


@dataclass
class InstallPlan:
    agent_root: str
    config_path: str
    install_root: str
    workspace_root: str
    version: str
    config: Dict[str, Any]
    patched_config: Dict[str, Any]
    root_files: List[str] = field(default_factory=list)
    template_files: List[str] = field(default_factory=list)
    plugin_files: List[str] = field(default_factory=list)
    bundle_directories: List[str] = field(default_factory=list)
    bundle_file_count: int = 0


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _validate_agent_root(agent_root: str) -> str:
    agent_root = os.path.abspath(agent_root)
    if not os.path.isdir(agent_root):
        raise InstallError(f"Agent root does not exist or is not a directory: {agent_root}")
    config_path = os.path.join(agent_root, CONFIG_NAME)
    if not os.path.isfile(config_path):
        raise InstallError(f"Unsupported agent root (missing {CONFIG_NAME}): {agent_root}")
    return config_path


def _load_config(config_path: str) -> Dict[str, Any]:
    try:
        return read_agent_config(config_path)
    except (OSError, ValueError) as exc:
        raise InstallError(f"Invalid or unsupported {CONFIG_NAME}: {exc}") from exc


def _contained(agent_root: str, relative: str, label: str) -> str:
    try:
        return resolve_under_root(agent_root, relative, label)
    except ValueError as exc:
        raise InstallError(f"{label} {relative!r} must resolve inside the agent root: {exc}") from exc


def _count_files(directory: str) -> int:
    total = 0
    for current, dirs, files in os.walk(directory):
        dirs[:] = [name for name in dirs if name not in ("__pycache__", "node_modules")]
        total += sum(1 for name in files if not name.endswith((".pyc", ".pyo")))
    return total


def plan_install(agent_root: str) -> InstallPlan:
    """Run every install validation without writing anything."""
    config_path = _validate_agent_root(agent_root)
    agent_root = os.path.dirname(config_path)
    config = _load_config(config_path)
    try:
        patched = build_patched_config(copy.deepcopy(config), install_subdir=INSTALL_SUBDIR, workspace_subdir=WORKSPACE_SUBDIR)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise InstallError(f"Invalid or unsupported {CONFIG_NAME}: {exc}") from exc

    install_root = _contained(agent_root, INSTALL_SUBDIR, "install root")
    workspace_root = _contained(agent_root, WORKSPACE_SUBDIR, "workspace root")
    if os.path.lexists(install_root) and not os.path.isdir(install_root):
        raise InstallError(f"Install root exists and is not a directory: {install_root}")
    if os.path.lexists(workspace_root) and not os.path.isdir(workspace_root):
        raise InstallError(f"Workspace root exists and is not a directory: {workspace_root}")

    try:
        manifest = load_install_manifest()
        version = load_version()
        for relative in manifest["required_root_files"]:
            root_file_source(relative)
        assets = repo_root()
        missing = [
            relative
            for relative in manifest["required_template_files"] + manifest["required_openclaw_plugin_files"]
            if not os.path.isfile(os.path.join(assets, relative))
        ]
        missing += [
            relative + "/"
            for relative in manifest.get("required_bundle_directories", [])
            if not os.path.isdir(os.path.join(assets, relative))
        ]
    except (OSError, ValueError, KeyError) as exc:
        raise InstallError(f"Sudarshan asset bundle is incomplete: {exc}") from exc
    if missing:
        raise InstallError("Sudarshan asset bundle is incomplete: missing " + ", ".join(missing))

    bundles = list(manifest.get("required_bundle_directories", []))
    return InstallPlan(
        agent_root=agent_root,
        config_path=config_path,
        install_root=install_root,
        workspace_root=workspace_root,
        version=version,
        config=config,
        patched_config=patched,
        root_files=list(manifest["required_root_files"]),
        template_files=list(manifest["required_template_files"]),
        plugin_files=list(manifest["required_openclaw_plugin_files"]),
        bundle_directories=bundles,
        bundle_file_count=sum(_count_files(os.path.join(assets, relative)) for relative in bundles),
    )


# ---------------------------------------------------------------------------
# Filesystem steps
# ---------------------------------------------------------------------------


def _stage_install_tree(stage_root: str) -> None:
    ensure_required_directories(stage_root)
    copy_required_root_files(stage_root, overwrite=True)
    copy_required_plugin_files(stage_root, overwrite=True)
    copy_required_bundle_directories(stage_root, overwrite=True)


def _unique_sibling(path: str, prefix: str) -> str:
    parent = os.path.dirname(path)
    while True:
        candidate = os.path.join(parent, f"{prefix}{uuid.uuid4().hex[:12]}")
        if not os.path.lexists(candidate):
            return candidate


def _remove_tree(path: str) -> None:
    if os.path.islink(path) or os.path.isfile(path):
        os.unlink(path)
    elif os.path.isdir(path):
        shutil.rmtree(path)


def _replace_tree(source: str, destination: str) -> None:
    """Move ``source`` to ``destination``, putting the old tree back if the move fails."""
    backup_path = None
    if os.path.lexists(destination):
        backup_path = _unique_sibling(destination, ".sudarshan-old-")
        os.replace(destination, backup_path)
    try:
        os.replace(source, destination)
    except BaseException:
        if backup_path and not os.path.lexists(destination):
            os.replace(backup_path, destination)
        raise
    if backup_path:
        with contextlib.suppress(OSError):
            _remove_tree(backup_path)


def _restore_config(backup_path: str, config_path: str) -> bool:
    try:
        os.replace(backup_path, config_path)
        return True
    except OSError as exc:
        _print(f"ERROR: could not restore {CONFIG_NAME} ({exc}); the original is kept at {backup_path}")
        return False


# ---------------------------------------------------------------------------
# SearXNG
# ---------------------------------------------------------------------------

SEARXNG_FILES = (
    "docker-compose.yml",
    "searxng/settings.yml",
    "searxng/limiter.toml",
    "native/settings.yml",
    "README.md",
)
_JSON_FORMAT = re.compile(r"^\s*-\s*json\s*$", re.M)


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def check_searxng_bundle(root: str) -> List[str]:
    """Return problems with the bundled SearXNG config under ``root`` (empty when it is usable)."""
    base = os.path.join(root, *SEARXNG_DIR)
    problems = [f"missing {'/'.join(SEARXNG_DIR)}/{name}" for name in SEARXNG_FILES if not os.path.isfile(os.path.join(base, *name.split("/")))]
    if problems:
        return problems
    compose = _read(os.path.join(base, "docker-compose.yml"))
    docker_settings = _read(os.path.join(base, "searxng", "settings.yml"))
    native_settings = _read(os.path.join(base, "native", "settings.yml"))
    limiter = _read(os.path.join(base, "searxng", "limiter.toml"))
    checks = (
        ("127.0.0.1:8080:8080" in compose, "docker-compose.yml must publish 127.0.0.1:8080:8080 only"),
        ("${SEARXNG_SECRET:?" in compose, "docker-compose.yml must require SEARXNG_SECRET"),
        (":latest" not in compose, "docker-compose.yml must pin image tags"),
        ("./searxng:/etc/searxng:ro" in compose, "docker-compose.yml must mount ./searxng read-only"),
        ("limiter: true" in docker_settings, "searxng/settings.yml must enable the limiter"),
        ("valkey://valkey:6379/0" in docker_settings, "searxng/settings.yml must use the valkey service"),
        (bool(_JSON_FORMAT.search(docker_settings)), "searxng/settings.yml must enable the json format"),
        ("pass_ip" in limiter and "127.0.0.0/8" in limiter, "searxng/limiter.toml must pass loopback clients"),
        ('bind_address: "127.0.0.1"' in native_settings, "native/settings.yml must bind 127.0.0.1"),
        ("limiter: false" in native_settings, "native/settings.yml must disable the limiter"),
        (bool(_JSON_FORMAT.search(native_settings)), "native/settings.yml must enable the json format"),
    )
    problems = [message for passed, message in checks if not passed]
    try:
        import tomllib  # Python 3.11+
    except ModuleNotFoundError:
        tomllib = None
    if tomllib is not None:
        try:
            tomllib.loads(limiter)
        except ValueError as exc:
            problems.append(f"searxng/limiter.toml does not parse: {exc}")
    return problems


def searxng_start_commands(overlay_root: str) -> List[str]:
    base = os.path.join(overlay_root, *SEARXNG_DIR)
    readme = os.path.join(base, "README.md")
    if os.name == "nt":
        return [
            "SearXNG (optional local research stack). The installer did not start anything.",
            "  Docker with Compose v2 (PowerShell):",
            f"    Set-Location '{base}'",
            "    $env:SEARXNG_SECRET = (python -c \"import secrets; print(secrets.token_hex(32))\")",
            "    docker compose up -d",
            f"  Native without Docker: SearXNG targets Linux and macOS; run the steps in {readme} inside WSL.",
            f"  Check: Invoke-WebRequest {SEARXNG_DEFAULT_URL}/healthz",
            f"  search.js and verify_installation.py read SEARXNG_URL (default {SEARXNG_DEFAULT_URL}).",
        ]
    quoted_base = shlex.quote(base)
    native_settings = shlex.quote(os.path.join(base, "native", "settings.yml"))
    secret = "export SEARXNG_SECRET=\"$(python3 -c 'import secrets; print(secrets.token_hex(32))')\""
    return [
        "SearXNG (optional local research stack). The installer did not start anything.",
        "  Docker with Compose v2:",
        f"    cd {quoted_base}",
        f"    {secret}",
        "    docker compose up -d",
        f"  Native without Docker (Python 3.10+; details in {shlex.quote(readme)}):",
        "    git clone https://github.com/searxng/searxng.git \"$HOME/searxng-src\"",
        "    python3 -m venv \"$HOME/searxng-venv\"",
        "    \"$HOME/searxng-venv/bin/python\" -m pip install -U pip setuptools wheel",
        "    \"$HOME/searxng-venv/bin/python\" -m pip install -r \"$HOME/searxng-src/requirements.txt\"",
        "    (cd \"$HOME/searxng-src\" && \"$HOME/searxng-venv/bin/python\" -m pip install --use-pep517 --no-build-isolation -e .)",
        f"    {secret}",
        f"    export SEARXNG_SETTINGS_PATH={native_settings}",
        "    \"$HOME/searxng-venv/bin/python\" -m searx.webapp",
        f"  Check: curl -fsS {SEARXNG_DEFAULT_URL}/healthz",
        f"  search.js and verify_installation.py read SEARXNG_URL (default {SEARXNG_DEFAULT_URL}).",
    ]


def _report_searxng(root: str, overlay_root: str, *, with_searxng: bool, skip_searxng: bool) -> int:
    if skip_searxng:
        _print("SearXNG setup skipped by request (--skip-searxng).")
        return 0
    if not with_searxng:
        _print("NOTE: SearXNG is optional and never started by the installer; "
               "--with-searxng checks the bundled config and prints start commands.")
        return 0
    problems = check_searxng_bundle(root)
    if problems:
        for problem in problems:
            _print(f"ERROR: SearXNG config: {problem}")
        return 1
    _print("SearXNG config verified: loopback-only port, required secret, pinned images, json format.")
    for line in searxng_start_commands(overlay_root):
        _print(line)
    return 0


# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------


def _print_plan(plan: InstallPlan) -> None:
    overlay_state = "would be replaced" if os.path.lexists(plan.install_root) else "would be created"
    workspace_state = "exists and is kept" if os.path.isdir(plan.workspace_root) else "would be created"
    _print(f"DRY RUN: install Sudarshan {plan.version} into {plan.agent_root}")
    _print(f"  Config:    {plan.config_path} (valid; would be backed up, then patched)")
    _print(f"  Overlay:   {plan.install_root} ({overlay_state})")
    _print(f"  Workspace: {plan.workspace_root} ({workspace_state})")
    _print(
        f"  Files:     {len(plan.root_files)} root files, {len(plan.template_files)} templates, "
        f"{len(plan.plugin_files)} plugin schemas, {len(plan.bundle_directories)} bundle directories "
        f"({plan.bundle_file_count} files)"
    )
    _print(f"  Commands:  {', '.join(COMMAND_HANDLERS)} -> openclaw_router_bridge")
    _print(f"  Signals:   {len(system_intercepts())} system intercepts from SUDARSHAN_HOST_CONTRACT.json")
    identity = plan.config.get("identity") if isinstance(plan.config.get("identity"), dict) else {}
    for key, managed in expected_identity(INSTALL_SUBDIR).items():
        _print(f"  Identity:  {key}: {identity.get(key)} -> {managed}")


def install_into_agent(
    agent_root: str,
    skip_searxng: bool = False,
    *,
    with_searxng: bool = False,
    dry_run: bool = False,
) -> int:
    try:
        plan = plan_install(agent_root)
    except InstallError as exc:
        _print(f"ERROR: {exc}")
        return 1

    if dry_run:
        _print_plan(plan)
        status = _report_searxng(repo_root(), plan.install_root, with_searxng=with_searxng, skip_searxng=skip_searxng)
        if status == 0:
            _print("DRY RUN complete: validation passed; no files were written.")
        return status

    backup_path = plan.config_path + CONFIG_BACKUP_SUFFIX
    stage_root: Optional[str] = None
    created_workspace = False
    config_patched = False
    try:
        shutil.copy2(plan.config_path, backup_path)
        stage_root = tempfile.mkdtemp(prefix=".sudarshan-stage-", dir=plan.agent_root)
        _stage_install_tree(stage_root)
        if not os.path.isdir(plan.workspace_root):
            os.makedirs(plan.workspace_root)
            created_workspace = True
        config_patched = True
        write_agent_config(plan.config_path, plan.patched_config)
        _replace_tree(stage_root, plan.install_root)
        stage_root = None
    except Exception as exc:
        if stage_root:
            shutil.rmtree(stage_root, ignore_errors=True)
        restored = True
        if config_patched and os.path.exists(backup_path):
            restored = _restore_config(backup_path, plan.config_path)
        if created_workspace:
            with contextlib.suppress(OSError):
                os.rmdir(plan.workspace_root)
        if restored:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(backup_path)
        _print(f"ERROR: Install failed: {exc}")
        if config_patched and restored:
            _print(f"{CONFIG_NAME} was restored from the backup taken before patching.")
        return 1
    with contextlib.suppress(FileNotFoundError):
        os.unlink(backup_path)

    _print(f"Installed Sudarshan {plan.version} into {plan.install_root}")
    _print(f"Workspace ready at {plan.workspace_root}")
    _print(f"Patched {plan.config_path}; original identity paths are recorded under sudarshan.previous_identity.")
    return _report_searxng(plan.install_root, plan.install_root, with_searxng=with_searxng, skip_searxng=skip_searxng)


# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------


def uninstall_from_agent(agent_root: str, *, dry_run: bool = False) -> int:
    """Restore the previous identity paths, remove Sudarshan keys and the overlay, keep the workspace."""
    try:
        config_path = _validate_agent_root(agent_root)
        agent_root = os.path.dirname(config_path)
        config = _load_config(config_path)
        sudarshan = config.get("sudarshan")
        if not isinstance(sudarshan, dict):
            _print(f"Sudarshan is not installed in {agent_root} (no 'sudarshan' block in {CONFIG_NAME}); nothing to do.")
            return 0
        install_root = _contained(agent_root, str(sudarshan.get("install_root", INSTALL_SUBDIR)), "install root")
        workspace_root = _contained(agent_root, str(sudarshan.get("workspace_root", WORKSPACE_SUBDIR)), "workspace root")
        install_real = os.path.normcase(os.path.realpath(install_root))
        workspace_real = os.path.normcase(os.path.realpath(workspace_root))
        if install_real == os.path.normcase(os.path.realpath(agent_root)):
            raise InstallError("install root is the agent root; refusing to delete it")
        if os.path.commonpath([workspace_real, install_real]) == install_real:
            raise InstallError(f"workspace {workspace_root} is inside the overlay {install_root}; refusing to delete it")
        unpatched = build_unpatched_config(copy.deepcopy(config))
    except (InstallError, ValueError) as exc:
        _print(f"ERROR: {exc}")
        return 1

    overlay_present = os.path.lexists(install_root)
    if dry_run:
        _print(f"DRY RUN: uninstall Sudarshan from {agent_root}")
        _print(f"  Config:    {config_path} (Sudarshan keys removed, previous identity paths restored)")
        _print(f"  Overlay:   {install_root} ({'would be deleted' if overlay_present else 'already absent'})")
        _print(f"  Workspace: {workspace_root} (kept)")
        _print("DRY RUN complete: validation passed; no files were written.")
        return 0

    backup_path = config_path + CONFIG_BACKUP_SUFFIX
    trash: Optional[str] = None
    try:
        shutil.copy2(config_path, backup_path)
        if overlay_present:
            trash = _unique_sibling(install_root, ".sudarshan-removed-")
            os.replace(install_root, trash)
        write_agent_config(config_path, unpatched)
    except Exception as exc:
        if trash and not os.path.lexists(install_root):
            with contextlib.suppress(OSError):
                os.replace(trash, install_root)
        if _restore_config(backup_path, config_path):
            _print(f"ERROR: Uninstall failed and was rolled back: {exc}")
        else:
            _print(f"ERROR: Uninstall failed: {exc}")
        return 1
    with contextlib.suppress(FileNotFoundError):
        os.unlink(backup_path)
    if trash:
        try:
            _remove_tree(trash)
        except OSError as exc:
            _print(f"WARNING: the overlay moved to {trash} could not be deleted: {exc}")
    _print(f"Uninstalled Sudarshan from {agent_root}")
    _print(f"Restored {config_path}; workspace kept at {workspace_root}")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install.py",
        description="Install, repair, or uninstall Sudarshan in an OpenClaw-style agent root "
                    "(a directory with agent_config.json).",
    )
    parser.add_argument("--agent-root", required=True, help="Path to the agent root that contains agent_config.json")
    parser.add_argument(
        "--noninteractive",
        action="store_true",
        help="Accepted for scripted installs. No effect: the installer never prompts.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--repair", action="store_true", help="Re-install the overlay, then run verify_installation")
    mode.add_argument(
        "--uninstall",
        action="store_true",
        help="Restore the previous identity paths, remove Sudarshan keys and the overlay; keep the workspace",
    )
    searxng = parser.add_mutually_exclusive_group()
    searxng.add_argument(
        "--with-searxng",
        action="store_true",
        help="Check the bundled SearXNG config and print native and Docker start commands (starts nothing)",
    )
    searxng.add_argument("--skip-searxng", action="store_true", help="Skip the SearXNG note")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run every validation step and print the plan without writing files",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.uninstall:
        if args.with_searxng or args.skip_searxng:
            parser.error("--with-searxng and --skip-searxng do not apply to --uninstall")
        return uninstall_from_agent(args.agent_root, dry_run=args.dry_run)

    status = install_into_agent(
        args.agent_root,
        skip_searxng=args.skip_searxng,
        with_searxng=args.with_searxng,
        dry_run=args.dry_run,
    )
    if status != 0 or not args.repair:
        return status
    if args.dry_run:
        _print("DRY RUN: --repair would run verify_installation after the install.")
        return 0

    import verify_installation

    _print("Repair: verifying the installation")
    return verify_installation.validate_installed_agent(os.path.abspath(args.agent_root))


if __name__ == "__main__":
    sys.exit(main())
