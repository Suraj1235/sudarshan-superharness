#!/usr/bin/env python3
"""Platform-neutral Sudarshan host harness helpers.

This module is stdlib-only. Agent frameworks call it directly to build a
Sudarshan spawn envelope, route ``[SYSTEM: ...]`` signals, bootstrap a
workspace through ``taskmanager.py``, and exchange status and human input
with a running swarm, without depending on OpenClaw.

The signal registry lives in ``SUDARSHAN_HOST_CONTRACT.json`` and is the only
source of signal names and handler names.
"""

from __future__ import annotations

import contextlib
import copy
import json
import ntpath
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

import protocol_assets


SIGNAL_PATTERN = re.compile(r"\[SYSTEM: ([A-Z0-9_]+)\]")
TASKMANAGER_TIMEOUT_SECONDS = 120.0
OUTPUT_LIMIT_CHARS = 4000
STATE_READ_FIRST = (
    "enterprise_state/BATON_STATE.json",
    "enterprise_state/SUPER_PROMPT_MUTATIONS.json",
)

_SIGNAL_NAME = re.compile(r"^[A-Z0-9_]+$")
_HANDLER_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_DETAIL_LIMIT_CHARS = 1000
_DETAIL_SEPARATOR = re.compile("^[-:\u2013\u2014]+(?=\\s)")
_SEPARATOR_LINE = re.compile(r"^\s*={10,}\s*$")


# ---------------------------------------------------------------------------
# Signal registry
# ---------------------------------------------------------------------------


def _validate_contract(contract: Dict[str, Any], source: str) -> Dict[str, Any]:
    signals = contract.get("signals")
    if not isinstance(signals, dict) or not signals:
        raise ValueError(f"{source}: 'signals' must be a non-empty object")
    for name, entry in signals.items():
        if not isinstance(name, str) or not _SIGNAL_NAME.match(name):
            raise ValueError(f"{source}: invalid signal name {name!r}")
        if not isinstance(entry, dict):
            raise ValueError(f"{source}: signal {name} must be an object")
        handler = entry.get("handler")
        if not isinstance(handler, str) or not _HANDLER_NAME.match(handler):
            raise ValueError(f"{source}: signal {name} needs a handler name")
        emitted_by = entry.get("emitted_by")
        if not isinstance(emitted_by, list) or not emitted_by or not all(
            isinstance(item, str) and item.strip() for item in emitted_by
        ):
            raise ValueError(f"{source}: signal {name} needs a non-empty emitted_by list")
        description = entry.get("description")
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"{source}: signal {name} needs a description")
    capabilities = contract.get("required_capabilities")
    if not isinstance(capabilities, list) or not all(isinstance(item, str) and item for item in capabilities):
        raise ValueError(f"{source}: 'required_capabilities' must be a list of names")
    return contract


@lru_cache(maxsize=16)
def _load_contract_cached(path: str, mtime_ns: int, size: int) -> Dict[str, Any]:
    return _validate_contract(protocol_assets.load_host_contract(path), os.path.basename(path))


def _contract(contract_path: Optional[str] = None) -> Dict[str, Any]:
    path = os.path.abspath(str(contract_path)) if contract_path else protocol_assets.host_contract_path()
    stat = os.stat(path)
    return _load_contract_cached(path, stat.st_mtime_ns, stat.st_size)


def load_signal_registry(contract_path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Return ``{NAME: {"handler", "emitted_by", "description"}}`` from the host contract."""
    return copy.deepcopy(_contract(contract_path)["signals"])


def system_intercepts(contract_path: Optional[str] = None) -> Dict[str, str]:
    """Return the ``{"[SYSTEM: <NAME>]": handler}`` map derived from the registry."""
    return {f"[SYSTEM: {name}]": entry["handler"] for name, entry in load_signal_registry(contract_path).items()}


def required_host_capabilities(contract_path: Optional[str] = None) -> List[str]:
    return list(_contract(contract_path)["required_capabilities"])


def signal_name(signal: str) -> str:
    """Normalize ``"[SYSTEM: <NAME>]"`` or ``"NAME"`` to ``"NAME"``."""
    match = SIGNAL_PATTERN.fullmatch(signal.strip()) if isinstance(signal, str) else None
    return match.group(1) if match else (signal.strip() if isinstance(signal, str) else "")


def signal_handler(signal: str, contract_path: Optional[str] = None) -> Optional[str]:
    entry = load_signal_registry(contract_path).get(signal_name(signal))
    return entry["handler"] if entry else None


def _clean_detail(raw: str) -> str:
    detail = _DETAIL_SEPARATOR.sub("", raw.strip()).strip()
    if len(detail) > _DETAIL_LIMIT_CHARS:
        detail = detail[: _DETAIL_LIMIT_CHARS - 3] + "..."
    return detail


def parse_signals(text: str) -> List[Tuple[str, str]]:
    """Find ``[SYSTEM: <NAME>]`` markers in text.

    Returns ``(NAME, detail)`` pairs in order, where detail is the rest of the
    line after the marker (up to the next marker on the same line), stripped
    of whitespace and a leading dash or colon separator. Unknown names are
    returned too; check them against :func:`load_signal_registry`.
    """
    if not text:
        return []
    found: List[Tuple[str, str]] = []
    for line in str(text).splitlines():
        matches = list(SIGNAL_PATTERN.finditer(line))
        for index, match in enumerate(matches):
            end = matches[index + 1].start() if index + 1 < len(matches) else len(line)
            found.append((match.group(1), _clean_detail(line[match.end():end])))
    return found


# ---------------------------------------------------------------------------
# Paths and spawn envelope
# ---------------------------------------------------------------------------


def resolve_under_root(root: str, relative_path: str, field_name: str = "path") -> str:
    """Resolve a relative path under root, rejecting absolute paths, ``..``, and symlink escapes."""
    if not isinstance(relative_path, str) or not relative_path or "\x00" in relative_path:
        raise ValueError(f"{field_name} must be a non-empty relative path")
    portable = relative_path.replace("\\", "/")
    drive, _tail = ntpath.splitdrive(relative_path)
    if drive or ntpath.isabs(relative_path) or posixpath.isabs(portable):
        raise ValueError(f"{field_name} must be relative to the host root")
    parts = PurePosixPath(portable).parts
    if ".." in parts:
        raise ValueError(f"{field_name} must stay within the host root")
    root_abs = os.path.abspath(root)
    candidate = os.path.abspath(os.path.join(root_abs, *parts))
    root_real = os.path.realpath(root_abs)
    candidate_real = os.path.realpath(candidate)
    try:
        common = os.path.commonpath([root_real, candidate_real])
    except ValueError as exc:
        raise ValueError(f"{field_name} must stay within the host root") from exc
    if os.path.normcase(common) != os.path.normcase(root_real):
        raise ValueError(f"{field_name} must stay within the host root")
    return candidate


def default_read_first(workspace_root: str, protocol_root: Optional[str] = None) -> List[str]:
    """Absolute paths a fresh worker reads first: the protocol's SUDARSHAN.md and workspace state files that exist."""
    candidates = [os.path.join(protocol_root or protocol_assets.repo_root(), "SUDARSHAN.md")]
    candidates.extend(os.path.join(workspace_root, *relative.split("/")) for relative in STATE_READ_FIRST)
    return [os.path.abspath(path) for path in candidates if os.path.isfile(path)]


def build_generic_spawn_request(
    task: str,
    model: str,
    workspace_root: str,
    platform: str = "generic",
    reasoning: str = "max",
    timeout_seconds: int = 3600,
    context_sharing: str = "none",
    denied_tools: Optional[List[str]] = None,
    read_first: Optional[Sequence[str]] = None,
    protocol_root: Optional[str] = None,
) -> Dict[str, Any]:
    if not task or not task.strip():
        raise ValueError("task is required")
    if not model or not model.strip():
        raise ValueError("model is required")

    deny = list(denied_tools or [])
    if "web_search" not in deny:
        deny.append("web_search")

    return {
        "platform": platform,
        "task": task.strip(),
        "model": model.strip(),
        "runtime": {
            "reasoning": reasoning,
            "timeout_seconds": timeout_seconds,
        },
        "context": {
            "sharing": context_sharing,
            "workspace_root": workspace_root,
            "read_first": list(read_first) if read_first is not None else default_read_first(workspace_root, protocol_root),
        },
        "tool_policy": {
            "deny": deny,
        },
        "signals": system_intercepts(),
        "required_capabilities": required_host_capabilities(),
    }


# ---------------------------------------------------------------------------
# Output hygiene
# ---------------------------------------------------------------------------

_SECRET_ENV_HINTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "AUTH", "COOKIE", "PRIVATE")
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
    re.compile(r"\b(?:sk|rk|pk)-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]{12,}"),
)
# key=value or key: value where the key names a secret; values without a letter (token counts) are kept.
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:api[_-]?key|token|secret|password|passwd)[A-Z0-9_]*)(\s*[:=]\s*)(['\"]?)"
    r"(?=[^\s'\"]*[A-Za-z])([^\s'\"]{6,})\3"
)


def redact_secrets(text: str, env: Optional[Mapping[str, str]] = None) -> str:
    """Remove secret-looking values (secret environment values, token formats, key=value secrets) from text."""
    if not text:
        return ""
    environment = os.environ if env is None else env
    values = {
        value
        for name, value in environment.items()
        if value and len(value) >= 8 and any(hint in name.upper() for hint in _SECRET_ENV_HINTS)
    }
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return _SECRET_ASSIGNMENT.sub(lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]", text)


def truncate_output(text: str, limit: int = OUTPUT_LIMIT_CHARS) -> str:
    """Bound text to about ``limit`` characters, keeping both the head and the tail."""
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    omitted = len(text) - head - tail
    return f"{text[:head]}\n... [{omitted} characters omitted] ...\n{text[-tail:]}"


def safe_output(*parts: Optional[str]) -> str:
    combined = "\n".join(part.strip() for part in parts if part and part.strip())
    return truncate_output(redact_secrets(combined))


def extract_boot_payload(stdout: str) -> Optional[str]:
    """Return the boot payload printed by ``taskmanager.py --init``, or None.

    The payload is the block after the ``BOOT PAYLOAD`` banner, between ``=====``
    separator lines. Output that only has a ``BOOT SEQUENCE:`` line is accepted
    too, up to the next separator.
    """
    lines = (stdout or "").splitlines()
    for index, line in enumerate(lines):
        if "BOOT PAYLOAD" not in line.upper():
            continue
        start = index + 1
        while start < len(lines) and _SEPARATOR_LINE.match(lines[start]):
            start += 1
        end = start
        while end < len(lines) and not _SEPARATOR_LINE.match(lines[end]):
            end += 1
        payload = "\n".join(lines[start:end]).strip()
        if payload:
            return payload
    for index, line in enumerate(lines):
        if not line.lstrip().startswith("BOOT SEQUENCE:"):
            continue
        end = index
        while end < len(lines) and not _SEPARATOR_LINE.match(lines[end]):
            end += 1
        payload = "\n".join(lines[index:end]).strip()
        if payload:
            return payload
    return None


# ---------------------------------------------------------------------------
# Atomic file helpers
# ---------------------------------------------------------------------------


def _atomic_write_bytes(path: str, data: bytes) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


@contextlib.contextmanager
def _exclusive_lock(lock_path: str, timeout_seconds: float = 10.0, stale_after_seconds: float = 120.0) -> Iterator[None]:
    deadline = time.monotonic() + timeout_seconds
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock_path) > stale_after_seconds:
                    os.unlink(lock_path)
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"could not lock {lock_path} within {timeout_seconds:g}s")
            time.sleep(0.05)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()}\n")
        break
    try:
        yield
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(lock_path)


def taskmanager_script_path() -> str:
    """``taskmanager.py`` in the same directory as the bridge modules."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "taskmanager.py")


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


class SudarshanHarness:
    """Filesystem, taskmanager, and spawn-envelope helper for any Sudarshan host runtime."""

    def __init__(
        self,
        host_root: str,
        workspace_subdir: str = "workspace",
        *,
        protocol_root: Optional[str] = None,
        taskmanager_path: Optional[str] = None,
    ):
        self.host_root = os.path.abspath(host_root)
        self.workspace_root = resolve_under_root(self.host_root, workspace_subdir, "workspace_subdir")
        self.protocol_root = os.path.abspath(protocol_root) if protocol_root else protocol_assets.repo_root()
        self.taskmanager_path = os.path.abspath(taskmanager_path) if taskmanager_path else taskmanager_script_path()
        self.live_status_path = os.path.join(self.workspace_root, "isolated_tasks", "live_status.json")
        self.human_input_path = os.path.join(self.workspace_root, "isolated_tasks", "HUMAN_INPUT.txt")

    def read_first(self) -> List[str]:
        return default_read_first(self.workspace_root, self.protocol_root)

    def build_spawn_request(
        self,
        task: str,
        model: str,
        platform: str = "generic",
        reasoning: str = "max",
        timeout_seconds: int = 3600,
        context_sharing: str = "none",
        denied_tools: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        return build_generic_spawn_request(
            task=task,
            model=model,
            workspace_root=self.workspace_root,
            platform=platform,
            reasoning=reasoning,
            timeout_seconds=timeout_seconds,
            context_sharing=context_sharing,
            denied_tools=denied_tools,
            read_first=self.read_first(),
        )

    # -- taskmanager -------------------------------------------------------

    def _run_taskmanager(self, args: Sequence[str], timeout_seconds: float) -> Dict[str, Any]:
        if not os.path.isfile(self.taskmanager_path):
            return {
                "status": "error",
                "exit_code": None,
                "output": "",
                "error": f"taskmanager.py not found at {self.taskmanager_path}",
            }
        os.makedirs(self.workspace_root, exist_ok=True)
        argv = [sys.executable, self.taskmanager_path, "--workspace", self.workspace_root, *args]
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            completed = subprocess.run(
                argv,
                cwd=self.workspace_root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            return {
                "status": "error",
                "exit_code": None,
                "output": safe_output(_as_text(exc.stdout), _as_text(exc.stderr)),
                "error": f"taskmanager.py timed out after {timeout_seconds:g}s",
            }
        except OSError as exc:
            return {"status": "error", "exit_code": None, "output": "", "error": f"could not run taskmanager.py: {exc}"}
        return {"status": "completed", "exit_code": completed.returncode, "stdout": completed.stdout, "stderr": completed.stderr}

    def bootstrap(
        self,
        directive: str,
        *,
        frontend_only: bool = False,
        timeout_seconds: float = TASKMANAGER_TIMEOUT_SECONDS,
    ) -> Dict[str, Any]:
        """Run ``taskmanager.py --init`` and return ``{"status": "ok", "boot_payload": ...}`` or an error dict."""
        if not isinstance(directive, str) or not directive.strip():
            raise ValueError("Directive is required")
        directive = directive.strip()
        args: List[str] = ["--skip-preflight"]
        if frontend_only:
            args.append("--frontend-only")
        # "--init=VALUE" keeps a directive that starts with "-" from being read as an option.
        args.extend([f"--init={directive}"] if directive.startswith("-") else ["--init", directive])
        result = self._run_taskmanager(args, timeout_seconds)
        if result["status"] == "error":
            return result
        if result["exit_code"] != 0:
            return {
                "status": "error",
                "exit_code": result["exit_code"],
                "output": safe_output(result["stdout"], result["stderr"]),
                "error": "taskmanager.py --init failed",
            }
        payload = extract_boot_payload(result["stdout"])
        if not payload:
            return {
                "status": "error",
                "exit_code": result["exit_code"],
                "output": safe_output(result["stdout"], result["stderr"]),
                "error": "taskmanager.py --init printed no boot payload",
            }
        return {"status": "ok", "exit_code": 0, "boot_payload": payload}

    def abort(self, *, timeout_seconds: float = TASKMANAGER_TIMEOUT_SECONDS) -> Dict[str, Any]:
        """Run ``taskmanager.py --abort``: deletes ``.swarm_lock`` and resets the blackboard."""
        result = self._run_taskmanager(["--abort"], timeout_seconds)
        if result["status"] == "error":
            return result
        if result["exit_code"] != 0:
            return {
                "status": "error",
                "exit_code": result["exit_code"],
                "output": safe_output(result["stdout"], result["stderr"]),
                "error": "taskmanager.py --abort failed",
            }
        return {
            "status": "aborted",
            "exit_code": 0,
            "workspace_root": self.workspace_root,
            "host_actions": ["kill_all_subagents"],
        }

    def launch(
        self,
        directive: str,
        model: str = "default",
        *,
        platform: str = "generic",
        frontend_only: bool = False,
        timeout_seconds: float = TASKMANAGER_TIMEOUT_SECONDS,
    ) -> Dict[str, Any]:
        """Bootstrap the workspace and return a neutral spawn envelope whose task is the boot payload."""
        boot = self.bootstrap(directive, frontend_only=frontend_only, timeout_seconds=timeout_seconds)
        if boot["status"] != "ok":
            return boot
        return {
            "status": "ok",
            "workspace_root": self.workspace_root,
            "frontend_only": frontend_only,
            "spawn_request": self.build_spawn_request(task=boot["boot_payload"], model=model, platform=platform),
        }

    # -- status and human input -------------------------------------------

    def read_live_status(self) -> Dict[str, Any]:
        path = self.live_status_path
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return {"status": "unknown", "error": "No live status available yet", "path": path}
        except (OSError, ValueError) as exc:
            return {"status": "unknown", "error": f"live_status.json is unreadable ({type(exc).__name__})", "path": path}
        if not isinstance(data, dict):
            return {"status": "unknown", "error": "live_status.json does not contain a JSON object", "path": path}
        return data

    def write_live_status(self, payload: Dict[str, Any]) -> None:
        _atomic_write_bytes(self.live_status_path, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))

    def append_human_input(self, text: str) -> Dict[str, Any]:
        """Append one ``{"timestamp", "text"}`` JSON line to HUMAN_INPUT.txt atomically.

        The result reports the byte count of the text and never echoes the text.
        """
        if not isinstance(text, str) or not text.strip():
            raise ValueError("!input requires data")
        timestamp = datetime.now(timezone.utc).isoformat()
        line = (json.dumps({"timestamp": timestamp, "text": text}) + "\n").encode("utf-8")
        with _exclusive_lock(self.human_input_path + ".lock"):
            try:
                with open(self.human_input_path, "rb") as handle:
                    existing = handle.read()
            except FileNotFoundError:
                existing = b""
            if existing and not existing.endswith(b"\n"):
                existing += b"\n"
            _atomic_write_bytes(self.human_input_path, existing + line)
        return {
            "status": "ok",
            "path": self.human_input_path,
            "bytes": len(text.encode("utf-8")),
            "timestamp": timestamp,
        }

    def write_human_input(self, content: str) -> Dict[str, Any]:
        """Backward-compatible name for :meth:`append_human_input`."""
        return self.append_human_input(content)
