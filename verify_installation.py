#!/usr/bin/env python3
"""Read-only verifier for the Sudarshan source tree or installed agents.

``--workspace`` points at a source tree (``install_manifest.json`` plus
``taskmanager.py``) or an agent root (``agent_config.json``). The target's own
manifest, VERSION, and host contract are used when present. Optional runtime
dependencies (Node.js 18+, Docker, SearXNG at ``SEARXNG_URL``) produce warnings;
``--strict`` counts warnings as errors. Exit code 0 means no errors.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterable, List, Optional, Tuple

from openclaw_patcher import COMMAND_HANDLERS, expected_identity
from platform_harness import load_signal_registry, resolve_under_root
from protocol_assets import host_contract_path, load_install_manifest, load_version


SEARXNG_DEFAULT_URL = "http://127.0.0.1:8080"
NODE_MINIMUM_MAJOR = 18
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}

_IMPORT_CHECK = r"""
import importlib, inspect, json, os, sys
overlay, agent_root, specs = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
sys.path.insert(0, overlay)
overlay_real = os.path.normcase(os.path.realpath(overlay))
results = {}
for spec in specs:
    module_name, _, attribute = spec.rpartition(".")
    entry = {"ok": False}
    try:
        module = importlib.import_module(module_name)
        origin = os.path.normcase(os.path.realpath(getattr(module, "__file__", None) or ""))
        if os.path.commonpath([overlay_real, origin]) != overlay_real:
            entry["error"] = "imported from " + origin + ", outside the overlay"
        else:
            target = getattr(module, attribute, None)
            if not callable(target):
                entry["error"] = attribute + " is missing or not callable"
            else:
                try:
                    inspect.signature(target).bind(agent_root, "")
                    entry["ok"] = True
                except TypeError as exc:
                    entry["error"] = "does not accept (agent_root, raw_command): " + str(exc)
                except ValueError:
                    entry["ok"] = True
    except Exception as exc:
        entry["error"] = type(exc).__name__ + ": " + str(exc)
    results[spec] = entry
print(json.dumps(results))
"""


def ensure_utf8_stdio() -> None:
    if sys.platform != "win32":
        return
    import io

    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "buffer"):
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")


def ok(msg: str) -> None:
    print(f"  OK: {msg}")


def warn(msg: str) -> None:
    print(f"  WARN: {msg}")


def fail(msg: str) -> None:
    print(f"  FAIL: {msg}")


class Report:
    def __init__(self) -> None:
        self.errors = 0
        self.warnings = 0

    def ok(self, msg: str) -> None:
        ok(msg)

    def warn(self, msg: str) -> None:
        warn(msg)
        self.warnings += 1

    def fail(self, msg: str) -> None:
        fail(msg)
        self.errors += 1

    def check(self, passed: bool, ok_msg: str, fail_msg: str) -> bool:
        (self.ok if passed else self.fail)(ok_msg if passed else fail_msg)
        return passed

    def finish(self, strict: bool) -> int:
        print("\nVerification complete.")
        print(f"Errors: {self.errors}  Warnings: {self.warnings}")
        failed = self.errors > 0
        if strict and self.warnings:
            print(f"Strict mode: {self.warnings} warning(s) counted as errors.")
            failed = True
        print("")
        return 1 if failed else 0


def _read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _banner(title: str, label: str, root: str, version: str) -> None:
    print("\n============================================================")
    print(f" Sudarshan {version} - {title}")
    print(f" {label}: {root}")
    print("============================================================\n")


def _detect_mode(root: str) -> str:
    if os.path.exists(os.path.join(root, "agent_config.json")):
        return "agent"
    if os.path.exists(os.path.join(root, "install_manifest.json")) and os.path.exists(os.path.join(root, "taskmanager.py")):
        return "source"
    return "unknown"


def _target_assets(root: str, report: Report) -> Tuple[Dict[str, Any], str, str]:
    """Manifest, VERSION, and host contract path of the tree being verified."""
    if os.path.isfile(os.path.join(root, "install_manifest.json")) and os.path.isfile(os.path.join(root, "VERSION")):
        try:
            manifest = load_install_manifest(root)
            version = load_version(root)
            report.ok(f"manifest and VERSION {version} of {root}")
            return manifest, version, os.path.join(root, "SUDARSHAN_HOST_CONTRACT.json")
        except (OSError, ValueError) as exc:
            report.fail(f"manifest or VERSION of {root} is invalid: {exc}")
    else:
        report.fail(f"{root} has no install_manifest.json and VERSION; checking against the verifier's own copies")
    return load_install_manifest(), load_version(), host_contract_path()


def _contained_path(base: str, relative: str) -> Optional[str]:
    try:
        return resolve_under_root(base, relative, relative)
    except ValueError:
        return None


def _check_paths(report: Report, base_root: str, relative_paths: Iterable[str], kind: str = "file") -> None:
    for relative_path in relative_paths:
        path = _contained_path(base_root, relative_path)
        if path is None:
            report.fail(f"{relative_path} resolves outside {base_root}")
        elif (os.path.isdir(path) if kind == "directory" else os.path.isfile(path)):
            report.ok(relative_path + ("/" if kind == "directory" else ""))
        else:
            report.fail(f"missing {relative_path}{'/' if kind == 'directory' else ''}")


def _check_plugin_schemas(report: Report, base_root: str, relative_paths: Iterable[str]) -> None:
    for relative_path in relative_paths:
        path = _contained_path(base_root, relative_path)
        if path is None or not os.path.isfile(path):
            continue  # reported by _check_paths
        stem = os.path.splitext(os.path.basename(relative_path))[0]
        try:
            schema = _read_json(path)
        except (OSError, ValueError) as exc:
            report.fail(f"plugin schema {relative_path} does not parse: {exc}")
            continue
        valid = isinstance(schema, dict) and schema.get("name") == stem and isinstance(schema.get("parameters"), dict)
        report.check(valid, f"plugin schema {relative_path} parses", f"plugin schema {relative_path} needs name '{stem}' and a parameters object")


def _check_registry(report: Report, contract_path: str) -> Dict[str, Dict[str, Any]]:
    try:
        registry = load_signal_registry(contract_path)
        contract = _read_json(contract_path)
    except (OSError, ValueError) as exc:
        report.fail(f"host contract {contract_path} is invalid: {exc}")
        return {}
    derived = {f"[SYSTEM: {name}]": entry["handler"] for name, entry in registry.items()}
    listed = contract.get("system_intercepts")
    report.check(
        listed is None or listed == derived,
        f"host contract defines {len(registry)} signals",
        "host contract system_intercepts disagree with its signals registry",
    )
    return registry


def _check_python(report: Report) -> None:
    if shutil.which("python") or shutil.which("python3"):
        report.ok("Python available")
    else:
        report.fail("Python missing from PATH")


def _check_node(report: Report) -> None:
    node = shutil.which("node")
    if not node:
        report.warn("runtime dependency missing: node (skills/os_search/search.js needs Node.js 18+)")
        return
    try:
        result = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10)
        match = re.match(r"v?(\d+)", result.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        match = None
    if not match:
        report.warn("runtime dependency degraded: could not read the Node.js version")
    elif int(match.group(1)) < NODE_MINIMUM_MAJOR:
        report.warn(f"runtime dependency degraded: Node.js {result.stdout.strip()} found; search.js needs 18+")
    else:
        report.ok(f"runtime dependency available: node {result.stdout.strip()}")


def _check_docker(report: Report) -> None:
    docker = shutil.which("docker")
    if not docker:
        report.warn("runtime dependency missing: docker (optional; SearXNG can also run natively)")
        return
    try:
        proc = subprocess.run([docker, "info"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        report.warn("runtime dependency degraded: docker daemon check failed")
        return
    if proc.returncode == 0:
        report.ok("runtime dependency available: docker daemon")
    else:
        report.warn("runtime dependency degraded: docker daemon not responding")


def searxng_target(env: Optional[Dict[str, str]] = None) -> Tuple[str, str, Dict[str, str]]:
    """Return ``(health_url, display_url, headers)`` for SEARXNG_URL; credentials never appear in display_url."""
    raw = ((env if env is not None else os.environ).get("SEARXNG_URL") or SEARXNG_DEFAULT_URL).strip()
    parts = urllib.parse.urlsplit(raw)
    headers: Dict[str, str] = {}
    if parts.username or parts.password:
        user = urllib.parse.unquote(parts.username or "")
        password = urllib.parse.unquote(parts.password or "")
        headers["Authorization"] = "Basic " + base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    host = parts.hostname or ""
    netloc = f"[{host}]" if ":" in host else host
    if parts.port:
        netloc += f":{parts.port}"
    base = urllib.parse.urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))
    return base + "/healthz", base, headers


def _check_searxng(report: Report) -> None:
    try:
        url, display, headers = searxng_target()
    except ValueError:
        report.warn("SEARXNG_URL is not a valid URL")
        return
    scheme = urllib.parse.urlsplit(url).scheme
    if scheme not in ("http", "https"):
        report.warn("SEARXNG_URL must use http or https")
        return
    handlers = []
    if (urllib.parse.urlsplit(url).hostname or "") in _LOOPBACK_HOSTS:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with opener.open(request, timeout=3) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        report.warn(f"runtime dependency degraded: SearXNG not reachable at {display} (set SEARXNG_URL to override)")
        return
    if status == 200:
        report.ok(f"runtime dependency available: SearXNG at {display}")
    else:
        report.warn(f"runtime dependency degraded: SearXNG health endpoint at {display} returned HTTP {status}")


def check_handler_imports(overlay_root: str, agent_root: str, specs: List[str], timeout: float = 60.0) -> Dict[str, Dict[str, Any]]:
    """Import each ``module.attribute`` from the overlay in a separate interpreter (no bytecode written)."""
    if not specs:
        return {}
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _IMPORT_CHECK, overlay_root, agent_root, json.dumps(specs)],
            cwd=overlay_root,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        results = json.loads(proc.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
        return {spec: {"ok": False, "error": f"import check could not run: {exc}"} for spec in specs}
    return {spec: results.get(spec, {"ok": False, "error": "no result"}) for spec in specs}


def validate_source_tree(root: str, strict: bool = False) -> int:
    report = Report()
    _banner("Source Tree Verification", "Root", root, load_version())
    manifest, _version, contract_path = _target_assets(root, report)

    for section_name, paths in (
        ("Core files", manifest["required_root_files"]),
        ("Template files", manifest["required_template_files"]),
        ("Plugin files", manifest["required_openclaw_plugin_files"]),
    ):
        print(f"{section_name}:")
        _check_paths(report, root, paths)
        print("")
    _check_paths(report, root, manifest.get("required_bundle_directories", []), kind="directory")
    _check_plugin_schemas(report, root, manifest["required_openclaw_plugin_files"])
    _check_registry(report, contract_path)
    _check_python(report)
    _check_node(report)
    return report.finish(strict)


def validate_installed_agent(root: str, strict: bool = False) -> int:
    report = Report()
    _banner("Installed Agent Verification", "Agent root", root, load_version())

    config_path = os.path.join(root, "agent_config.json")
    try:
        config = _read_json(config_path)
        if not isinstance(config, dict):
            raise ValueError("not a JSON object")
        report.ok("agent_config.json parse")
    except (OSError, ValueError) as exc:
        report.fail(f"agent_config.json unreadable: {exc}")
        return report.finish(strict)

    sudarshan = config.get("sudarshan") if isinstance(config.get("sudarshan"), dict) else {}
    install_subdir = sudarshan.get("install_root", "sudarshan")
    workspace_subdir = sudarshan.get("workspace_root", "workspace")
    try:
        install_root = resolve_under_root(root, install_subdir, "install_root")
        workspace_root = resolve_under_root(root, workspace_subdir, "workspace_root")
    except (TypeError, ValueError) as exc:
        report.fail(f"path escapes the agent root: {exc}")
        return report.finish(strict)

    if not os.path.isdir(install_root):
        report.fail(f"missing overlay directory: {install_subdir}/")
        return report.finish(strict)
    manifest, overlay_version, contract_path = _target_assets(install_root, report)

    report.check(sudarshan.get("enabled") is True, "Sudarshan enabled in agent config", "Sudarshan not enabled in agent config")
    report.check(
        sudarshan.get("version") == overlay_version,
        f"configured version matches the overlay VERSION {overlay_version}",
        f"configured version {sudarshan.get('version')!r} does not match the overlay VERSION {overlay_version}",
    )
    if load_version() != overlay_version:
        report.warn(f"this verifier is version {load_version()}; the overlay is {overlay_version}")

    _check_paths(report, install_root, manifest["required_root_files"])
    _check_paths(report, install_root, manifest["required_template_files"])
    _check_paths(report, install_root, manifest["required_openclaw_plugin_files"])
    _check_paths(report, install_root, manifest.get("required_bundle_directories", []), kind="directory")
    _check_plugin_schemas(report, install_root, manifest["required_openclaw_plugin_files"])

    identity = config.get("identity") if isinstance(config.get("identity"), dict) else {}
    for key, expected in expected_identity(install_subdir).items():
        report.check(identity.get(key) == expected, f"identity mapping {key}", f"identity mapping {key} mismatch")

    commands = config.get("commands") if isinstance(config.get("commands"), dict) else {}
    import_specs: List[str] = []
    for command_name, expected_handler in COMMAND_HANDLERS.items():
        command = commands.get(command_name)
        if not isinstance(command, dict):
            report.fail(f"missing command hook {command_name}")
        elif command.get("handler") != expected_handler:
            report.fail(f"command hook {command_name} handler mismatch")
        else:
            report.ok(f"command hook {command_name}")
            import_specs.append(expected_handler)
    for spec, result in check_handler_imports(install_root, root, import_specs).items():
        report.check(
            bool(result.get("ok")),
            f"handler {spec} imports from the overlay and is callable",
            f"handler {spec} failed the import check: {result.get('error')}",
        )

    registry = _check_registry(report, contract_path)
    intercepts = config.get("system_intercepts") if isinstance(config.get("system_intercepts"), dict) else {}
    for name, entry in registry.items():
        signal = f"[SYSTEM: {name}]"
        report.check(
            intercepts.get(signal) == entry["handler"],
            f"system intercept {signal}",
            f"missing or incorrect system intercept {signal} (expected {entry['handler']})",
        )

    policy = config.get("tool_policy_defaults") if isinstance(config.get("tool_policy_defaults"), dict) else {}
    deny_list = policy.get("deny") if isinstance(policy.get("deny"), list) else []
    report.check("web_search" in deny_list, "web_search denied by default tool policy", "web_search not denied by default tool policy")

    report.check(
        os.path.isdir(workspace_root),
        f"workspace directory present: {workspace_subdir}/",
        f"missing workspace directory: {workspace_subdir}/",
    )

    plugins = config.get("plugins") if isinstance(config.get("plugins"), list) else []
    for plugin_path in manifest["required_openclaw_plugin_files"]:
        plugin_name = os.path.splitext(os.path.basename(plugin_path))[0]
        report.check(plugin_name in plugins, f"plugin registered: {plugin_name}", f"missing registered plugin: {plugin_name}")

    _check_node(report)
    _check_docker(report)
    _check_searxng(report)
    return report.finish(strict)


def main(argv: Optional[List[str]] = None) -> int:
    ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Read-only verifier for Sudarshan source trees and installed agents")
    parser.add_argument("--workspace", default=".", help="Path to the Sudarshan source tree or installed agent root")
    parser.add_argument("--strict", action="store_true", help="Treat warnings (optional runtime dependencies) as errors")
    args = parser.parse_args(argv)

    root = os.path.abspath(args.workspace)
    mode = _detect_mode(root)
    if mode == "source":
        return validate_source_tree(root, strict=args.strict)
    if mode == "agent":
        return validate_installed_agent(root, strict=args.strict)

    fail(f"Could not detect verification mode for {root}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
