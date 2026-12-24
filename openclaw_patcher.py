#!/usr/bin/env python3
"""Patch, and unpatch, a supported OpenClaw agent config with Sudarshan hooks.

Patching records what it replaces under ``config["sudarshan"]`` so that
``install.py --uninstall`` can restore it:

- ``previous_identity``: original identity paths (``null`` when a key was absent);
- ``previous_commands`` and ``previous_system_intercepts``: entries that existed
  with other values before Sudarshan replaced them;
- ``added_plugins`` and ``added_tool_policy_deny``: list items Sudarshan added.
"""

from __future__ import annotations

import contextlib
import json
import os
import posixpath
import shutil
import tempfile
from typing import Any, Dict, List, Optional

from platform_harness import system_intercepts
from protocol_assets import load_install_manifest, load_version


MANAGED_BY = "Sudarshan installer"
WEB_SEARCH_TOOL = "web_search"

COMMAND_HANDLERS: Dict[str, str] = {
    "/taskmanager": "openclaw_router_bridge.handle_taskmanager",
    "!status": "openclaw_router_bridge.handle_status",
    "!input": "openclaw_router_bridge.handle_input",
}

IDENTITY_FILES: Dict[str, str] = {
    "router_rules_path": "IDENTITY.md",
    "persona_path": "SOUL.md",
    "user_policy_path": "USER.md",
    "heartbeat_path": "HEARTBEAT.md",
}


def read_agent_config(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("agent_config.json must contain a JSON object")
    return data


def write_agent_config(path: str, data: Dict[str, Any]) -> None:
    """Write the config atomically, keeping the existing file mode (it may hold host secrets)."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp_path = tempfile.mkstemp(prefix=".agent_config.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if os.path.exists(path):
            shutil.copymode(path, tmp_path)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def _normalize_relative_subdir(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError(f"{field_name} must not be empty")
    portable = value.replace("\\", "/")
    if portable.startswith("/") or (len(portable) > 1 and portable[1] == ":"):
        raise ValueError(f"{field_name} must stay within agent root: {value}")
    normalized = posixpath.normpath(portable)
    if normalized in (".", "") or normalized == ".." or normalized.startswith("../"):
        raise ValueError(f"{field_name} must stay within agent root: {value}")
    return normalized


def plugin_names(manifest: Optional[Dict[str, Any]] = None) -> List[str]:
    manifest = manifest if manifest is not None else load_install_manifest()
    return [os.path.splitext(os.path.basename(path))[0] for path in manifest["required_openclaw_plugin_files"]]


def expected_identity(install_subdir: str = "sudarshan") -> Dict[str, str]:
    return {key: f"{install_subdir}/{name}" for key, name in IDENTITY_FILES.items()}


def expected_commands(workspace_subdir: str = "workspace") -> Dict[str, Dict[str, str]]:
    return {name: {"handler": handler, "workspace_root": workspace_subdir} for name, handler in COMMAND_HANDLERS.items()}


def _section(config: Dict[str, Any], key: str, kind: type) -> Any:
    value = config.get(key)
    if value is None:
        value = kind()
        config[key] = value
    if not isinstance(value, kind):
        raise ValueError(f"agent_config.json '{key}' must be a JSON {'object' if kind is dict else 'array'}")
    return value


def _record(sudarshan: Dict[str, Any], key: str, kind: type) -> Any:
    value = sudarshan.get(key)
    return value if isinstance(value, kind) else kind()


def _is_managed_command(name: str, entry: Any) -> bool:
    return isinstance(entry, dict) and entry.get("handler") == COMMAND_HANDLERS.get(name)


def build_patched_config(config: Dict[str, Any], install_subdir: str = "sudarshan", workspace_subdir: str = "workspace") -> Dict[str, Any]:
    """Merge the Sudarshan hooks into ``config`` (in place) and return it."""
    if not isinstance(config, dict):
        raise ValueError("agent_config.json must contain a JSON object")
    version = load_version()
    install_subdir = _normalize_relative_subdir(install_subdir, "install_subdir")
    workspace_subdir = _normalize_relative_subdir(workspace_subdir, "workspace_subdir")

    identity = _section(config, "identity", dict)
    sudarshan = _section(config, "sudarshan", dict)
    commands = _section(config, "commands", dict)
    intercepts = _section(config, "system_intercepts", dict)
    policy = _section(config, "tool_policy_defaults", dict)
    deny = _section(policy, "deny", list)
    plugins = _section(config, "plugins", list)
    installed_plugins = plugin_names()

    previous_identity = _record(sudarshan, "previous_identity", dict)
    for key, managed in expected_identity(install_subdir).items():
        current = identity.get(key)
        if key not in previous_identity and current != managed:
            previous_identity[key] = current
        identity[key] = managed

    previous_commands = _record(sudarshan, "previous_commands", dict)
    for name, entry in expected_commands(workspace_subdir).items():
        current = commands.get(name)
        if name not in previous_commands and current is not None and not _is_managed_command(name, current):
            previous_commands[name] = current
        commands[name] = entry

    previous_intercepts = _record(sudarshan, "previous_system_intercepts", dict)
    for signal, handler in system_intercepts().items():
        current = intercepts.get(signal)
        if signal not in previous_intercepts and current is not None and current != handler:
            previous_intercepts[signal] = current
        intercepts[signal] = handler

    added_deny = _record(sudarshan, "added_tool_policy_deny", list)
    if WEB_SEARCH_TOOL not in deny:
        deny.append(WEB_SEARCH_TOOL)
        if WEB_SEARCH_TOOL not in added_deny:
            added_deny.append(WEB_SEARCH_TOOL)

    added_plugins = _record(sudarshan, "added_plugins", list)
    for name in installed_plugins:
        if name not in plugins:
            plugins.append(name)
            if name not in added_plugins:
                added_plugins.append(name)

    sudarshan.update({
        "enabled": True,
        "version": version,
        "install_root": install_subdir,
        "workspace_root": workspace_subdir,
        "managed_by": MANAGED_BY,
        "previous_identity": previous_identity,
        "previous_commands": previous_commands,
        "previous_system_intercepts": previous_intercepts,
        "added_plugins": added_plugins,
        "added_tool_policy_deny": added_deny,
    })
    return config


def build_unpatched_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """Remove the Sudarshan hooks from ``config`` (in place) and restore recorded values.

    Entries the host changed after installation are left alone.
    """
    if not isinstance(config, dict):
        raise ValueError("agent_config.json must contain a JSON object")
    sudarshan = config.get("sudarshan")
    if not isinstance(sudarshan, dict):
        raise ValueError("Sudarshan is not installed in this agent config (no 'sudarshan' block)")
    try:
        install_subdir = _normalize_relative_subdir(sudarshan.get("install_root", "sudarshan"), "install_root")
    except ValueError:
        install_subdir = "sudarshan"

    identity = config.get("identity")
    previous_identity = _record(sudarshan, "previous_identity", dict)
    if isinstance(identity, dict):
        for key, managed in expected_identity(install_subdir).items():
            if identity.get(key) != managed:
                continue
            previous = previous_identity.get(key)
            if isinstance(previous, str):
                identity[key] = previous
            else:
                identity.pop(key, None)

    commands = config.get("commands")
    previous_commands = _record(sudarshan, "previous_commands", dict)
    if isinstance(commands, dict):
        for name in COMMAND_HANDLERS:
            if not _is_managed_command(name, commands.get(name)):
                continue
            if name in previous_commands:
                commands[name] = previous_commands[name]
            else:
                commands.pop(name, None)

    intercepts = config.get("system_intercepts")
    previous_intercepts = _record(sudarshan, "previous_system_intercepts", dict)
    if isinstance(intercepts, dict):
        for signal, handler in system_intercepts().items():
            if intercepts.get(signal) != handler:
                continue
            if signal in previous_intercepts:
                intercepts[signal] = previous_intercepts[signal]
            else:
                intercepts.pop(signal, None)

    policy = config.get("tool_policy_defaults")
    deny = policy.get("deny") if isinstance(policy, dict) else None
    if isinstance(deny, list):
        for tool in _record(sudarshan, "added_tool_policy_deny", list):
            while tool in deny:
                deny.remove(tool)

    plugins = config.get("plugins")
    if isinstance(plugins, list):
        for name in _record(sudarshan, "added_plugins", list):
            while name in plugins:
                plugins.remove(name)

    config.pop("sudarshan", None)
    return config


def patch_agent(agent_root: str, install_subdir: str = "sudarshan", workspace_subdir: str = "workspace") -> Dict[str, Any]:
    agent_config_path = os.path.join(agent_root, "agent_config.json")
    if not os.path.exists(agent_config_path):
        raise FileNotFoundError(f"Unsupported agent root: missing {agent_config_path}")

    config = read_agent_config(agent_config_path)
    patched = build_patched_config(config, install_subdir=install_subdir, workspace_subdir=workspace_subdir)
    write_agent_config(agent_config_path, patched)
    return patched
