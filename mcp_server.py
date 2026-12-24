#!/usr/bin/env python3
"""Model Context Protocol server for Sudarshan (stdio transport).

Run ``python -m mcp_server --workspace-root DIR``. Messages are
newline-delimited JSON-RPC 2.0 objects on stdin and stdout; logs go only to
stderr. Supported protocol versions: 2025-06-18 and 2025-03-26.

Tools: ``sudarshan_estimate``, ``sudarshan_build`` (starts a detached build and
returns at once), ``sudarshan_status``, ``sudarshan_events``,
``sudarshan_input``, ``sudarshan_resume``, ``sudarshan_stop``,
``sudarshan_reopen``, and ``sudarshan_factory_status``.

Every workspace, spec, and PRD path must resolve (after symlinks) inside
``--workspace-root``. Invalid arguments are JSON-RPC ``-32602`` errors; tool
failures are results with ``isError: true``. Because a client could otherwise
point a build at any endpoint with any environment variable as its API key,
``base_url`` must be a loopback URL or one allowed with ``--allow-base-url``,
and ``api_key_env`` must end in ``_API_KEY``, be ``AWS_BEARER_TOKEN_BEDROCK``,
or be allowed with ``--allow-api-key-env``.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit


LOGGER = logging.getLogger("sudarshan.mcp")

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26")
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

MAX_MESSAGE_BYTES = 4_000_000
DIRECTIVE_LIMIT = 500
EVENTS_DEFAULT_LIMIT = 50
EVENTS_MAX_LIMIT = 500
SYNC_TIMEOUT_SECONDS = 120.0
MAX_IDEA_CHARS = 16_000
MAX_INPUT_CHARS = 10_000
MAX_OUTPUT_CHARS = 20_000

STATE_DIR_NAME = ".sudarshan"
ENGINE_STATE = "engine_state.json"
ENGINE_EVENTS = "events.jsonl"
BUILD_LOG = "mcp_build.log"
STOP_FILE = "STOP"
FACTORY_DIR = "factory"
CONTROLLER_STATE = "controller_state.json"
FACTORY_EVENTS = "events.jsonl"
INBOX_DIR = "inbox"

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_BUILT_IN_KEY_ENVS = frozenset({"AWS_BEARER_TOKEN_BEDROCK"})


class JsonRpcError(Exception):
    def __init__(self, code: int, message: str, data: object = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class ToolArgumentError(ValueError):
    """Tool arguments are invalid (reported as JSON-RPC -32602)."""


class ToolExecutionError(RuntimeError):
    """The tool ran and failed (reported as a result with isError true)."""


@dataclass(frozen=True)
class _Outcome:
    payload: Dict[str, object]
    is_error: bool = False


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clip(value: object, limit: int) -> Optional[str]:
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= limit else text[:limit]


def _bounded(value: object, *, max_string: int = 2000, max_items: int = 200, depth: int = 0) -> object:
    """Copy JSON data with long strings and lists shortened."""
    if depth > 12:
        return "[nested too deeply]"
    if isinstance(value, str):
        return value if len(value) <= max_string else value[:max_string] + "...[truncated]"
    if isinstance(value, list):
        items = [_bounded(item, max_string=max_string, max_items=max_items, depth=depth + 1) for item in value[:max_items]]
        if len(value) > max_items:
            items.append(f"...[{len(value) - max_items} more items]")
        return items
    if isinstance(value, dict):
        return {
            str(key): _bounded(item, max_string=max_string, max_items=max_items, depth=depth + 1)
            for key, item in value.items()
        }
    return value


def _is_within(path: str, root: str) -> bool:
    path_n = os.path.normcase(path)
    root_n = os.path.normcase(root)
    try:
        return os.path.commonpath([path_n, root_n]) == root_n
    except ValueError:  # different drives on Windows
        return False


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _normalize_base_url(value: str) -> str:
    parts = urlsplit(value.strip())
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path.rstrip('/')}"


def _format_number(value: object) -> str:
    return str(int(value)) if isinstance(value, int) else repr(float(value))  # type: ignore[arg-type]


def _read_json(path: str) -> Optional[object]:
    """Read a JSON file written by atomic replace; ``None`` when missing."""
    for attempt in range(3):
        try:
            with open(path, encoding="utf-8") as handle:
                return json.load(handle)
        except FileNotFoundError:
            return None
        except (ValueError, PermissionError) as exc:
            if attempt == 2:
                raise ToolExecutionError(f"could not read {os.path.basename(path)}: {exc}") from None
            time.sleep(0.05)
    return None


def _write_text_atomic(path: str, text: str) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _tail_lines(path: str, count: int, max_bytes: int = 65_536) -> List[str]:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            data = handle.read()
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").splitlines()
    return [_clip(line, 500) or "" for line in lines[-count:]]


def _clip_output(value: object) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    text = value or ""
    if len(text) > MAX_OUTPUT_CHARS:
        return text[: MAX_OUTPUT_CHARS // 2] + "\n...[truncated]...\n" + text[-MAX_OUTPUT_CHARS // 2 :]
    return text  # type: ignore[return-value]


# --------------------------------------------------------------------------
# Process helpers (replaceable in tests)
# --------------------------------------------------------------------------


def _child_env() -> Dict[str, str]:
    return dict(os.environ, PYTHONUNBUFFERED="1")


def cli_directory() -> str:
    """Directory that contains ``sudarshan_cli.py`` (the cwd for CLI children)."""
    spec = importlib.util.find_spec("sudarshan_cli")
    if spec is None or not spec.origin or not os.path.isfile(spec.origin):
        raise ToolExecutionError("the sudarshan_cli module cannot be found by this server")
    return os.path.dirname(os.path.abspath(spec.origin))


def launch_detached(argv: Sequence[str], *, cwd: str, log_path: str) -> "subprocess.Popen[bytes]":
    """Start ``argv`` in its own session/process group with output in ``log_path``."""
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "ab") as log:
        label = " ".join(str(part) for part in argv[2:4])
        log.write(f"[{_utc_now()}] mcp_server: starting {label}\n".encode("utf-8"))
        log.flush()
        options: Dict[str, object] = {
            "cwd": cwd,
            "stdin": subprocess.DEVNULL,
            "stdout": log,
            "stderr": subprocess.STDOUT,
            "close_fds": True,
            "env": _child_env(),
        }
        if os.name == "nt":
            options["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200) | getattr(
                subprocess, "DETACHED_PROCESS", 0x00000008
            )
        else:
            options["start_new_session"] = True
        return subprocess.Popen(list(argv), **options)  # type: ignore[call-overload]


def run_cli(argv: Sequence[str], *, cwd: str, timeout: float = SYNC_TIMEOUT_SECONDS) -> Dict[str, object]:
    """Run a short CLI command and capture its output."""
    try:
        completed = subprocess.run(
            list(argv),
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_child_env(),
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "exit_code": None,
            "timed_out": True,
            "stdout": _clip_output(exc.stdout),
            "stderr": _clip_output(exc.stderr),
        }
    return {
        "exit_code": completed.returncode,
        "stdout": _clip_output(completed.stdout),
        "stderr": _clip_output(completed.stderr),
    }


# --------------------------------------------------------------------------
# Argument schemas (also used for validation)
# --------------------------------------------------------------------------

_WORKSPACE = {
    "type": "string",
    "minLength": 1,
    "maxLength": 4096,
    "description": "Workspace directory, absolute or relative to the server's workspace root; it must resolve inside the root.",
}
_BRIEF = {
    "idea": {
        "type": "string",
        "minLength": 1,
        "maxLength": MAX_IDEA_CHARS,
        "description": "Inline project idea. Provide exactly one of idea, spec, or prd.",
    },
    "spec": {"type": "string", "minLength": 1, "maxLength": 4096, "description": "Path to a technical specification inside the workspace root."},
    "prd": {"type": "string", "minLength": 1, "maxLength": 4096, "description": "Path to a product requirements document inside the workspace root."},
}
_MODEL = {
    "type": "string",
    "minLength": 1,
    "maxLength": 200,
    "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:/@+\-]*$",
    "description": "Model identifier, for example gpt-4.1 or global.moonshotai.kimi-k3.1.",
}
_PRICE = {"type": "number", "minimum": 0, "maximum": 100000, "description": "USD per million tokens."}
_MAX_STEPS = {"type": "integer", "minimum": 1, "maximum": 100000}
_MAX_COST = {"type": "number", "minimum": 0, "maximum": 1000000, "description": "Cost ceiling in USD."}

TOOL_DEFINITIONS: List[Dict[str, object]] = [
    {
        "name": "sudarshan_estimate",
        "description": "Estimate tokens, cost, and elapsed time for a build brief without calling a model.",
        "inputSchema": {
            "type": "object",
            "properties": {**_BRIEF, "model": _MODEL, "input_price": _PRICE, "output_price": _PRICE},
            "additionalProperties": False,
        },
        "annotations": {"title": "Estimate a build", "readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "sudarshan_build",
        "description": (
            "Start a new autonomous build in a workspace and return immediately with the process id and log path. "
            "The model runs host commands with this server's user privileges (not OS-sandboxed), so "
            "allow_host_commands must be true. Poll sudarshan_status and sudarshan_events for progress."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": _WORKSPACE,
                **_BRIEF,
                "model": _MODEL,
                "provider": {
                    "type": "string",
                    "pattern": r"^[a-z][a-z0-9-]{0,39}$",
                    "description": "Provider kind accepted by `sudarshan build --provider`, for example openai-compatible.",
                },
                "base_url": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 2048,
                    "description": "Provider base URL: loopback, or allowed by the operator with --allow-base-url.",
                },
                "api_key_env": {
                    "type": "string",
                    "pattern": r"^[A-Za-z_][A-Za-z0-9_]{0,127}$",
                    "description": "Name of the environment variable holding the API key (never the key).",
                },
                "max_cost": _MAX_COST,
                "input_price": _PRICE,
                "output_price": _PRICE,
                "max_steps": _MAX_STEPS,
                "verify_commands": {
                    "type": "array",
                    "maxItems": 20,
                    "description": "Operator verification commands as argument arrays, for example [[\"python\", \"-m\", \"pytest\"]].",
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 64,
                        "items": {"type": "string", "minLength": 1, "maxLength": 4096},
                    },
                },
                "allow_host_commands": {
                    "type": "boolean",
                    "description": "Must be true to acknowledge that model-requested commands run unsandboxed on this host.",
                },
            },
            "required": ["workspace", "model", "allow_host_commands"],
            "additionalProperties": False,
        },
        "annotations": {"title": "Start a build", "readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    },
    {
        "name": "sudarshan_status",
        "description": "Summarize a workspace's engine state: status, step, usage, limits, plan, and any pending question.",
        "inputSchema": {"type": "object", "properties": {"workspace": _WORKSPACE}, "required": ["workspace"], "additionalProperties": False},
        "annotations": {"title": "Build status", "readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "sudarshan_events",
        "description": (
            "Read recent events. Without after, returns the last `limit` events; with after, returns up to `limit` "
            "events whose event_id (or line number when ids are not integers) is greater than after."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": _WORKSPACE,
                "limit": {"type": "integer", "minimum": 1, "maximum": EVENTS_MAX_LIMIT, "default": EVENTS_DEFAULT_LIMIT},
                "after": {"type": "integer", "minimum": 0},
                "source": {"type": "string", "enum": ["engine", "factory"], "default": "engine"},
            },
            "required": ["workspace"],
            "additionalProperties": False,
        },
        "annotations": {"title": "Build events", "readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "sudarshan_input",
        "description": (
            "Answer a pending human question. With target auto, a waiting factory run receives the answer through "
            "its inbox; otherwise `sudarshan input` records it for the engine. Resume the engine afterwards."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": _WORKSPACE,
                "value": {"type": "string", "minLength": 1, "maxLength": MAX_INPUT_CHARS},
                "target": {"type": "string", "enum": ["auto", "engine", "factory"], "default": "auto"},
            },
            "required": ["workspace", "value"],
            "additionalProperties": False,
        },
        "annotations": {"title": "Answer a question", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "sudarshan_resume",
        "description": "Continue a paused or interrupted build in a detached process; returns the process id and log path.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": _WORKSPACE,
                "max_steps": _MAX_STEPS,
                "max_cost": _MAX_COST,
                "max_new_steps": _MAX_STEPS,
                "allow_host_commands": {"type": "boolean", "description": "When given it must be true."},
            },
            "required": ["workspace"],
            "additionalProperties": False,
        },
        "annotations": {"title": "Resume a build", "readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    },
    {
        "name": "sudarshan_stop",
        "description": "Request a graceful pause: writes .sudarshan/STOP and, for factory runs, an inbox stop request.",
        "inputSchema": {"type": "object", "properties": {"workspace": _WORKSPACE}, "required": ["workspace"], "additionalProperties": False},
        "annotations": {"title": "Stop a build", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "sudarshan_reopen",
        "description": "Reopen a FAILED, BUDGET_EXCEEDED, or MAX_STEPS build with new limits via `sudarshan reopen`.",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": _WORKSPACE, "max_steps": _MAX_STEPS, "max_cost": _MAX_COST},
            "required": ["workspace"],
            "additionalProperties": False,
        },
        "annotations": {"title": "Reopen a build", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "sudarshan_factory_status",
        "description": "Summarize a factory run: status, phase, gates, agents, signals, strikes, human request, and budget.",
        "inputSchema": {"type": "object", "properties": {"workspace": _WORKSPACE}, "required": ["workspace"], "additionalProperties": False},
        "annotations": {"title": "Factory status", "readOnlyHint": True, "openWorldHint": False},
    },
]


def _matches(pattern: str, value: str) -> bool:
    # Schema patterns are anchored with ^...$; Python's $ also matches before a
    # trailing newline, so match the unanchored body against the whole value.
    body = pattern[1:] if pattern.startswith("^") else pattern
    body = body[:-1] if body.endswith("$") else body
    return re.fullmatch(body, value) is not None


def _check_value(name: str, spec: Mapping[str, object], value: object) -> object:
    kind = spec.get("type")
    if kind == "string":
        if not isinstance(value, str):
            raise ToolArgumentError(f"{name} must be a string")
        if "\x00" in value:
            raise ToolArgumentError(f"{name} must not contain NUL characters")
        if len(value) < int(spec.get("minLength", 0)) or len(value) > int(spec.get("maxLength", 10**9)):
            raise ToolArgumentError(
                f"{name} must be {spec.get('minLength', 0)} to {spec.get('maxLength', 'any')} characters"
            )
        if "enum" in spec and value not in spec["enum"]:  # type: ignore[operator]
            raise ToolArgumentError(f"{name} must be one of: {', '.join(spec['enum'])}")  # type: ignore[arg-type]
        if "pattern" in spec and not _matches(str(spec["pattern"]), value):
            raise ToolArgumentError(f"{name} has an invalid format")
        return value
    if kind in ("integer", "number"):
        if kind == "integer" and isinstance(value, float) and value.is_integer():
            value = int(value)
        valid_type = (int,) if kind == "integer" else (int, float)
        if isinstance(value, bool) or not isinstance(value, valid_type):
            raise ToolArgumentError(f"{name} must be {'an integer' if kind == 'integer' else 'a number'}")
        if not math.isfinite(float(value)):
            raise ToolArgumentError(f"{name} must be finite")
        if "minimum" in spec and value < spec["minimum"]:  # type: ignore[operator]
            raise ToolArgumentError(f"{name} must be at least {spec['minimum']}")
        if "maximum" in spec and value > spec["maximum"]:  # type: ignore[operator]
            raise ToolArgumentError(f"{name} must be at most {spec['maximum']}")
        return value
    if kind == "boolean":
        if not isinstance(value, bool):
            raise ToolArgumentError(f"{name} must be true or false")
        return value
    if kind == "array":
        if not isinstance(value, list):
            raise ToolArgumentError(f"{name} must be an array")
        if len(value) < int(spec.get("minItems", 0)) or len(value) > int(spec.get("maxItems", 10**9)):
            raise ToolArgumentError(f"{name} must have {spec.get('minItems', 0)} to {spec.get('maxItems', 'any')} items")
        item_spec = spec.get("items", {})
        return [_check_value(f"{name}[{index}]", item_spec, item) for index, item in enumerate(value)]  # type: ignore[arg-type]
    raise ToolArgumentError(f"{name} has an unsupported schema")


def validate_arguments(schema: Mapping[str, object], arguments: object) -> Dict[str, object]:
    """Validate tool arguments against the subset of JSON Schema used here."""
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ToolArgumentError("arguments must be an object")
    properties: Mapping[str, Mapping[str, object]] = schema.get("properties", {})  # type: ignore[assignment]
    unknown = sorted(set(arguments) - set(properties))
    if unknown:
        raise ToolArgumentError(f"unknown argument(s): {', '.join(unknown)}")
    cleaned = {key: value for key, value in arguments.items() if value is not None}
    for name in schema.get("required", []):  # type: ignore[union-attr]
        if name not in cleaned:
            raise ToolArgumentError(f"{name} is required")
    return {name: _check_value(name, properties[name], value) for name, value in cleaned.items()}


def _tool_result(payload: Dict[str, object], *, is_error: bool = False) -> Dict[str, object]:
    text = json.dumps(payload, ensure_ascii=False, default=str)
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def _error_response(request_id: object, code: int, message: str, data: object = None) -> Dict[str, object]:
    error: Dict[str, object] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _valid_id(value: object) -> bool:
    return isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def _server_version() -> str:
    try:
        from protocol_assets import load_version

        return load_version()
    except Exception:  # assets missing from a partial install
        return "unknown"


# --------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------

Launcher = Callable[..., object]
Runner = Callable[..., Dict[str, object]]


class McpServer:
    """Stateless request handler plus a stdio serving loop."""

    def __init__(
        self,
        workspace_root: str,
        *,
        launcher: Optional[Launcher] = None,
        runner: Optional[Runner] = None,
        allowed_base_urls: Sequence[str] = (),
        allowed_api_key_envs: Sequence[str] = (),
        python_executable: Optional[str] = None,
    ) -> None:
        root = os.path.realpath(os.path.abspath(workspace_root))
        if not os.path.isdir(root):
            raise ValueError(f"workspace root is not a directory: {root}")
        self.workspace_root = root
        self._launcher = launcher or launch_detached
        self._runner = runner or run_cli
        self._python = python_executable or sys.executable
        for url in allowed_base_urls:
            parts = urlsplit(url.strip())
            if parts.scheme.lower() not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
                raise ValueError(f"--allow-base-url must be an http(s) URL without credentials: {url}")
        self._allowed_base_urls = {_normalize_base_url(url) for url in allowed_base_urls}
        for name in allowed_api_key_envs:
            if not _ENV_NAME.fullmatch(name):
                raise ValueError(f"--allow-api-key-env must be an environment variable name: {name}")
        self._allowed_key_envs = set(allowed_api_key_envs)
        self._children: List[object] = []
        self.protocol_version: Optional[str] = None
        self.initialized = False
        self._handlers: Dict[str, Callable[[Dict[str, object]], object]] = {
            "sudarshan_estimate": self._tool_estimate,
            "sudarshan_build": self._tool_build,
            "sudarshan_status": self._tool_status,
            "sudarshan_events": self._tool_events,
            "sudarshan_input": self._tool_input,
            "sudarshan_resume": self._tool_resume,
            "sudarshan_stop": self._tool_stop,
            "sudarshan_reopen": self._tool_reopen,
            "sudarshan_factory_status": self._tool_factory_status,
        }
        self._schemas = {str(tool["name"]): tool["inputSchema"] for tool in TOOL_DEFINITIONS}

    # JSON-RPC ----------------------------------------------------------------
    def handle_message(self, message: object) -> Optional[object]:
        """Handle one decoded message (or batch); return the response or ``None``."""
        if isinstance(message, list):
            if not message:
                return _error_response(None, INVALID_REQUEST, "Invalid Request: empty batch")
            responses = [response for response in (self._handle_single(item) for item in message) if response is not None]
            return responses or None
        return self._handle_single(message)

    def _handle_single(self, message: object) -> Optional[Dict[str, object]]:
        if not isinstance(message, dict):
            return _error_response(None, INVALID_REQUEST, "Invalid Request")
        has_id = "id" in message
        request_id = message.get("id")
        reply_id = request_id if _valid_id(request_id) else None
        method = message.get("method")
        if message.get("jsonrpc") != "2.0":
            return _error_response(reply_id, INVALID_REQUEST, "Invalid Request: jsonrpc must be \"2.0\"")
        if not isinstance(method, str):
            if has_id and ("result" in message or "error" in message):
                return None  # a response to a request this server never sends
            return _error_response(reply_id, INVALID_REQUEST, "Invalid Request: method must be a string")
        if not has_id:
            self._handle_notification(method)
            return None
        if not _valid_id(request_id):
            return _error_response(None, INVALID_REQUEST, "Invalid Request: id must be a string or an integer")
        try:
            result = self._dispatch(method, message.get("params"))
        except JsonRpcError as exc:
            return _error_response(request_id, exc.code, exc.message, exc.data)
        except Exception:
            LOGGER.exception("internal error while handling %s", method)
            return _error_response(request_id, INTERNAL_ERROR, "Internal error")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _handle_notification(self, method: str) -> None:
        if method == "notifications/initialized":
            self.initialized = True
        else:
            LOGGER.debug("ignoring notification %s", method)

    def _dispatch(self, method: str, params: object) -> object:
        self._reap_children()
        if method == "initialize":
            return self._initialize(params)
        if method == "ping":
            return {}
        if method == "tools/list":
            if params is not None and not isinstance(params, dict):
                raise JsonRpcError(INVALID_PARAMS, "tools/list params must be an object")
            return {"tools": [dict(tool) for tool in TOOL_DEFINITIONS]}
        if method == "tools/call":
            return self._call_tool(params)
        raise JsonRpcError(METHOD_NOT_FOUND, f"Method not found: {method}")

    def _initialize(self, params: object) -> Dict[str, object]:
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise JsonRpcError(INVALID_PARAMS, "initialize params must be an object")
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        self.protocol_version = str(version)
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "sudarshan", "version": _server_version()},
            "instructions": (
                f"Sudarshan runs durable autonomous software builds. Workspaces must be inside {self.workspace_root}. "
                "Estimate with sudarshan_estimate, start with sudarshan_build, follow with sudarshan_status and "
                "sudarshan_events, answer questions with sudarshan_input, and pause with sudarshan_stop."
            ),
        }

    def _call_tool(self, params: object) -> Dict[str, object]:
        if not isinstance(params, dict):
            raise JsonRpcError(INVALID_PARAMS, "tools/call params must be an object")
        name = params.get("name")
        if not isinstance(name, str) or name not in self._handlers:
            raise JsonRpcError(INVALID_PARAMS, f"Unknown tool: {name}")
        try:
            arguments = validate_arguments(self._schemas[name], params.get("arguments"))
            outcome = self._handlers[name](arguments)
        except ToolArgumentError as exc:
            raise JsonRpcError(INVALID_PARAMS, f"Invalid arguments for {name}: {exc}") from None
        except ToolExecutionError as exc:
            return _tool_result({"error": str(exc)}, is_error=True)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            LOGGER.warning("tool %s failed: %s", name, exc)
            return _tool_result({"error": f"{type(exc).__name__}: {exc}"}, is_error=True)
        if isinstance(outcome, _Outcome):
            return _tool_result(outcome.payload, is_error=outcome.is_error)
        return _tool_result(outcome)  # type: ignore[arg-type]

    # stdio loop --------------------------------------------------------------
    def serve(self, reader=None, writer=None) -> int:
        """Serve newline-delimited JSON-RPC until end of input."""
        reader = reader or sys.stdin.buffer
        writer = writer or sys.stdout.buffer
        while True:
            line = reader.readline(MAX_MESSAGE_BYTES + 1)
            if not line:
                return 0
            if len(line) > MAX_MESSAGE_BYTES and not line.endswith(b"\n"):
                while True:  # drain the rest of the oversized line
                    rest = reader.readline(MAX_MESSAGE_BYTES)
                    if not rest or rest.endswith(b"\n"):
                        break
                self._write(writer, _error_response(None, PARSE_ERROR, "Parse error: message too large"))
                continue
            if not line.strip():
                continue
            try:
                message = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._write(writer, _error_response(None, PARSE_ERROR, "Parse error"))
                continue
            with contextlib.redirect_stdout(sys.stderr):  # stray prints must not corrupt the protocol
                response = self.handle_message(message)
            if response is not None:
                try:
                    self._write(writer, response)
                except (BrokenPipeError, ConnectionResetError, ValueError):
                    LOGGER.info("client closed the connection")  # ValueError: writer already closed
                    return 0

    @staticmethod
    def _write(writer, message: object) -> None:
        data = json.dumps(message, ensure_ascii=False, separators=(",", ":"), default=str)
        writer.write(data.encode("utf-8") + b"\n")
        writer.flush()

    # Shared helpers ----------------------------------------------------------
    def _reap_children(self) -> None:
        alive = []
        for child in self._children:
            poll = getattr(child, "poll", None)
            try:
                if poll is not None and poll() is None:
                    alive.append(child)
            except OSError:
                pass
        self._children = alive

    def resolve_path(self, value: str, label: str) -> str:
        """Resolve a client path (relative paths start at the root) inside the root."""
        candidate = value if os.path.isabs(value) else os.path.join(self.workspace_root, value)
        try:
            resolved = os.path.realpath(os.path.abspath(candidate))
        except (OSError, ValueError):
            raise ToolArgumentError(f"{label} is not a valid path") from None
        if not _is_within(resolved, self.workspace_root):
            raise ToolArgumentError(f"{label} must be inside the workspace root {self.workspace_root}")
        return resolved

    def _existing_workspace(self, value: str) -> str:
        workspace = self.resolve_path(value, "workspace")
        if not os.path.isdir(workspace):
            raise ToolExecutionError(f"workspace does not exist: {workspace}")
        return workspace

    def _brief(self, args: Mapping[str, object]) -> Tuple[str, str]:
        chosen = [key for key in ("idea", "spec", "prd") if key in args]
        if len(chosen) != 1:
            raise ToolArgumentError("provide exactly one of idea, spec, or prd")
        key = chosen[0]
        value = str(args[key])
        if key == "idea":
            if not value.strip():
                raise ToolArgumentError("idea must not be empty")
            return key, value
        path = self.resolve_path(value, key)
        if not os.path.isfile(path):
            raise ToolArgumentError(f"{key} file does not exist: {path}")
        return key, path

    def _check_base_url(self, value: str) -> str:
        try:
            parts = urlsplit(value.strip())
            host = parts.hostname
            parts.port  # raises for invalid ports
        except ValueError:
            raise ToolArgumentError("base_url is not a valid URL") from None
        if parts.scheme.lower() not in ("http", "https") or not host or "@" in parts.netloc:
            raise ToolArgumentError("base_url must be an http or https URL without credentials")
        if _is_loopback_host(host) or _normalize_base_url(value) in self._allowed_base_urls:
            return value.strip()
        raise ToolArgumentError(
            "base_url must be a loopback URL or one the operator allowed with --allow-base-url"
        )

    def _check_key_env(self, value: str) -> str:
        if value in self._allowed_key_envs or value in _BUILT_IN_KEY_ENVS or value.endswith("_API_KEY"):
            return value
        raise ToolArgumentError(
            "api_key_env must end with _API_KEY, be AWS_BEARER_TOKEN_BEDROCK, or be allowed by the operator "
            "with --allow-api-key-env"
        )

    def _cli(self, command: str, workspace: str) -> List[str]:
        return [self._python, "-m", "sudarshan_cli", command, f"--workspace={workspace}"]

    def _start(self, argv: List[str], workspace: str) -> Dict[str, object]:
        cwd = cli_directory()
        state_dir = os.path.join(workspace, STATE_DIR_NAME)
        os.makedirs(state_dir, exist_ok=True)
        log_path = os.path.join(state_dir, BUILD_LOG)
        process = self._launcher(argv, cwd=cwd, log_path=log_path)
        pid = getattr(process, "pid", process)
        if hasattr(process, "poll"):
            self._children.append(process)
        return {"started": True, "pid": int(pid), "log": log_path}  # type: ignore[arg-type]

    def _run(self, argv: List[str]) -> Dict[str, object]:
        return self._runner(argv, cwd=cli_directory(), timeout=SYNC_TIMEOUT_SECONDS)

    def _write_inbox(self, workspace: str, payload: Dict[str, object]) -> str:
        inbox = os.path.join(workspace, STATE_DIR_NAME, FACTORY_DIR, INBOX_DIR)
        name = f"{int(time.time() * 1000)}-{secrets.token_hex(4)}.json"
        path = os.path.join(inbox, name)
        _write_text_atomic(path, json.dumps(payload, ensure_ascii=True) + "\n")
        return path

    def _factory_state_path(self, workspace: str) -> str:
        return os.path.join(workspace, STATE_DIR_NAME, FACTORY_DIR, CONTROLLER_STATE)

    # Tools -------------------------------------------------------------------
    def _tool_estimate(self, args: Dict[str, object]) -> Dict[str, object]:
        key, value = self._brief(args)
        import estimator

        brief = estimator.load_project_brief(
            idea=value if key == "idea" else None,
            spec_path=value if key == "spec" else None,
            prd_path=value if key == "prd" else None,
        )
        return estimator.estimate_build(
            brief,
            model=str(args.get("model", "unspecified")),
            input_price_per_million=float(args.get("input_price", 0.0)),  # type: ignore[arg-type]
            output_price_per_million=float(args.get("output_price", 0.0)),  # type: ignore[arg-type]
        )

    def _tool_build(self, args: Dict[str, object]) -> Dict[str, object]:
        if args.get("allow_host_commands") is not True:
            raise ToolArgumentError(
                "allow_host_commands must be true: model-requested commands run with this server's user "
                "privileges and are not OS-sandboxed"
            )
        workspace = self.resolve_path(str(args["workspace"]), "workspace")
        if os.path.exists(workspace) and not os.path.isdir(workspace):
            raise ToolArgumentError(f"workspace is not a directory: {workspace}")
        key, value = self._brief(args)
        provider = args.get("provider")
        if provider == "command":
            raise ToolArgumentError("the command provider needs a provider bridge and is not available through MCP")
        argv = self._cli("build", workspace) + [f"--{key}={value}", f"--model={args['model']}"]
        if provider is not None:
            argv.append(f"--provider={provider}")
        if "base_url" in args:
            argv.append(f"--base-url={self._check_base_url(str(args['base_url']))}")
        if "api_key_env" in args:
            argv.append(f"--api-key-env={self._check_key_env(str(args['api_key_env']))}")
        for flag, name in (("--max-cost", "max_cost"), ("--input-price", "input_price"), ("--output-price", "output_price")):
            if name in args:
                argv.append(f"{flag}={_format_number(args[name])}")
        if "max_steps" in args:
            argv.append(f"--max-steps={int(args['max_steps'])}")  # type: ignore[arg-type]
        for command in args.get("verify_commands", []):  # type: ignore[union-attr]
            argv.append("--verify-command-json=" + json.dumps(command, ensure_ascii=True))
        argv += ["--allow-host-commands", "--yes", "--json"]
        if os.path.exists(os.path.join(workspace, STATE_DIR_NAME, ENGINE_STATE)):
            raise ToolExecutionError("workspace already has an engine state; use sudarshan_resume or sudarshan_reopen")
        return self._start(argv, workspace)

    def _tool_status(self, args: Dict[str, object]) -> Dict[str, object]:
        workspace = self._existing_workspace(str(args["workspace"]))
        state_dir = os.path.join(workspace, STATE_DIR_NAME)
        state = _read_json(os.path.join(state_dir, ENGINE_STATE))
        if state is None:
            result: Dict[str, object] = {"workspace": workspace, "found": False, "message": "no engine state yet"}
            tail = _tail_lines(os.path.join(state_dir, BUILD_LOG), 20)
            if tail:
                result["build_log_tail"] = tail
            return result
        if not isinstance(state, dict):
            raise ToolExecutionError("engine_state.json is not a JSON object")
        directive = str(state.get("directive") or "")
        plan = state.get("plan") if isinstance(state.get("plan"), list) else []
        by_status: Dict[str, int] = {}
        tasks = []
        for task in plan:  # type: ignore[union-attr]
            if not isinstance(task, dict):
                continue
            status = str(task.get("status"))
            by_status[status] = by_status.get(status, 0) + 1
            if len(tasks) < 50:
                tasks.append({"id": task.get("id"), "status": status, "description": _clip(task.get("description"), 200)})
        completion = state.get("completion")
        summary = {
            "workspace": workspace,
            "found": True,
            "status": state.get("status"),
            "step": state.get("step"),
            "engine_id": state.get("engine_id"),
            "model": state.get("model"),
            "directive": directive[:DIRECTIVE_LIMIT],
            "directive_truncated": len(directive) > DIRECTIVE_LIMIT,
            "created_at": state.get("created_at"),
            "updated_at": state.get("updated_at"),
            "event_count": state.get("event_count"),
            "usage": state.get("usage") if isinstance(state.get("usage"), dict) else {},
            "limits": state.get("limits") if isinstance(state.get("limits"), dict) else {},
            "human_request": state.get("human_request"),
            "last_error": _clip(state.get("last_error"), 1000),
            "completion": (
                {"completed_at": completion.get("completed_at"), "summary": _clip(completion.get("summary"), 1000)}
                if isinstance(completion, dict)
                else None
            ),
            "retry": state.get("retry") if isinstance(state.get("retry"), dict) else None,
            "plan": {"total": len(plan), "by_status": by_status, "tasks": tasks},  # type: ignore[arg-type]
            "stop_requested": os.path.exists(os.path.join(state_dir, STOP_FILE)),
        }
        return _bounded(summary)  # type: ignore[return-value]

    def _tool_events(self, args: Dict[str, object]) -> Dict[str, object]:
        workspace = self._existing_workspace(str(args["workspace"]))
        source = str(args.get("source", "engine"))
        if source == "factory":
            path = os.path.join(workspace, STATE_DIR_NAME, FACTORY_DIR, FACTORY_EVENTS)
        else:
            path = os.path.join(workspace, STATE_DIR_NAME, ENGINE_EVENTS)
        limit = int(args.get("limit", EVENTS_DEFAULT_LIMIT))  # type: ignore[arg-type]
        after = args.get("after")
        events: List[object] = []
        tail: "deque[Tuple[int, object]]" = deque(maxlen=limit)
        skipped = 0
        total = 0
        has_more = False
        found = os.path.isfile(path)
        if found:
            with open(path, "rb") as handle:
                for number, raw in enumerate(handle, start=1):
                    if not raw.strip():
                        continue
                    try:
                        event = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        skipped += 1
                        continue
                    if not isinstance(event, dict):
                        skipped += 1
                        continue
                    event_id = event.get("event_id")
                    sequence = event_id if isinstance(event_id, int) and not isinstance(event_id, bool) else number
                    total += 1
                    if after is None:
                        tail.append((sequence, event))
                    elif sequence > after:  # type: ignore[operator]
                        if len(events) >= limit:
                            has_more = True
                            break
                        events.append((sequence, event))
        selected = list(tail) if after is None else events
        if after is None:
            has_more = total > len(selected)
        next_after = selected[-1][0] if selected else after  # type: ignore[index]
        return {
            "workspace": workspace,
            "source": source,
            "found": found,
            "events": [_bounded(event) for _sequence, event in selected],  # type: ignore[misc]
            "count": len(selected),
            "has_more": has_more,
            "next_after": next_after,
            "skipped_lines": skipped,
        }

    def _tool_input(self, args: Dict[str, object]) -> object:
        workspace = self._existing_workspace(str(args["workspace"]))
        value = str(args["value"])
        if not value.strip():
            raise ToolArgumentError("value must not be empty")
        target = str(args.get("target", "auto"))
        factory_state = _read_json(self._factory_state_path(workspace))
        factory_waiting = isinstance(factory_state, dict) and bool(
            factory_state.get("human_request") or factory_state.get("status") == "WAITING_HUMAN"
        )
        if target == "factory" or (target == "auto" and factory_waiting):
            if not isinstance(factory_state, dict):
                raise ToolExecutionError("no factory run in this workspace")
            path = self._write_inbox(workspace, {"type": "answer", "text": value})
            return {"delivered_to": "factory_inbox", "inbox_file": path}
        outcome = self._run(self._cli("input", workspace) + [f"--value={value}"])
        return _Outcome({"delivered_to": "engine", **outcome}, is_error=outcome.get("exit_code") != 0)

    def _tool_resume(self, args: Dict[str, object]) -> Dict[str, object]:
        workspace = self._existing_workspace(str(args["workspace"]))
        if "allow_host_commands" in args and args["allow_host_commands"] is not True:
            raise ToolArgumentError("allow_host_commands must be true when given")
        state = _read_json(os.path.join(workspace, STATE_DIR_NAME, ENGINE_STATE))
        if not isinstance(state, dict):
            raise ToolExecutionError("no engine state in this workspace; start one with sudarshan_build")
        if state.get("status") == "WAITING_HUMAN":
            question = (state.get("human_request") or {}).get("question") if isinstance(state.get("human_request"), dict) else None
            raise ToolExecutionError(
                f"the build is waiting for human input ({_clip(question, 500)}); answer it with sudarshan_input first"
            )
        argv = self._cli("resume", workspace)
        if "max_steps" in args:
            argv.append(f"--max-steps={int(args['max_steps'])}")  # type: ignore[arg-type]
        if "max_cost" in args:
            argv.append(f"--max-cost={_format_number(args['max_cost'])}")
        if "max_new_steps" in args:
            argv.append(f"--max-new-steps={int(args['max_new_steps'])}")  # type: ignore[arg-type]
        if args.get("allow_host_commands") is True:
            argv.append("--allow-host-commands")
        argv.append("--json")
        return self._start(argv, workspace)

    def _tool_stop(self, args: Dict[str, object]) -> Dict[str, object]:
        workspace = self._existing_workspace(str(args["workspace"]))
        state_dir = os.path.join(workspace, STATE_DIR_NAME)
        if not os.path.isdir(state_dir):
            raise ToolExecutionError("no Sudarshan run in this workspace")
        stop_path = os.path.join(state_dir, STOP_FILE)
        _write_text_atomic(stop_path, json.dumps({"requested_at": _utc_now(), "requested_by": "mcp"}) + "\n")
        inbox_file = None
        if os.path.isfile(self._factory_state_path(workspace)):
            inbox_file = self._write_inbox(workspace, {"type": "stop"})
        return {"stop_requested": True, "stop_file": stop_path, "factory_inbox_file": inbox_file}

    def _tool_reopen(self, args: Dict[str, object]) -> _Outcome:
        workspace = self._existing_workspace(str(args["workspace"]))
        argv = self._cli("reopen", workspace)
        if "max_steps" in args:
            argv.append(f"--max-steps={int(args['max_steps'])}")  # type: ignore[arg-type]
        if "max_cost" in args:
            argv.append(f"--max-cost={_format_number(args['max_cost'])}")
        outcome = self._run(argv)
        return _Outcome(dict(outcome), is_error=outcome.get("exit_code") != 0)

    def _tool_factory_status(self, args: Dict[str, object]) -> Dict[str, object]:
        workspace = self._existing_workspace(str(args["workspace"]))
        state = _read_json(self._factory_state_path(workspace))
        if state is None:
            return {"workspace": workspace, "found": False}
        if not isinstance(state, dict):
            raise ToolExecutionError("controller_state.json is not a JSON object")
        summary: Dict[str, object] = {"workspace": workspace, "found": True}
        for key in (
            "schema_version",
            "run_id",
            "status",
            "phase",
            "phase_history",
            "gates",
            "strikes",
            "human_request",
            "budget",
            "updated_at",
        ):
            summary[key] = state.get(key)
        for key in ("agents", "signals"):
            items = state.get(key) if isinstance(state.get(key), list) else []
            summary[key] = items[-50:]  # type: ignore[index]
            summary[f"{key[:-1]}_count"] = len(items)  # type: ignore[arg-type]
        return _bounded(summary)  # type: ignore[return-value]


def _configure_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    LOGGER.handlers[:] = [handler]
    LOGGER.setLevel(level)
    LOGGER.propagate = False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mcp_server", description="Sudarshan MCP server (stdio, JSON-RPC 2.0)")
    parser.add_argument("--workspace-root", required=True, help="Directory that must contain every workspace")
    parser.add_argument(
        "--allow-base-url",
        action="append",
        default=[],
        metavar="URL",
        help="Remote provider base URL that clients may select; repeatable (loopback URLs are always allowed)",
    )
    parser.add_argument(
        "--allow-api-key-env",
        action="append",
        default=[],
        metavar="NAME",
        help="Extra environment variable name clients may select as api_key_env; repeatable",
    )
    parser.add_argument("--log-level", default="WARNING", choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    _configure_logging(args.log_level)
    try:
        server = McpServer(
            args.workspace_root,
            allowed_base_urls=args.allow_base_url,
            allowed_api_key_envs=args.allow_api_key_env,
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    LOGGER.info("serving MCP over stdio for %s", server.workspace_root)
    try:
        return server.serve()
    except KeyboardInterrupt:
        return 0


__all__ = [
    "DEFAULT_PROTOCOL_VERSION",
    "McpServer",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "TOOL_DEFINITIONS",
    "cli_directory",
    "launch_detached",
    "main",
    "run_cli",
    "validate_arguments",
]


if __name__ == "__main__":
    raise SystemExit(main())
