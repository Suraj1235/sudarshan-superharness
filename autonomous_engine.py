#!/usr/bin/env python3
"""Durable standalone execution loop for Sudarshan software builds.

One provider call produces one JSON action. State lives in ``state_dir``
(default ``<workspace>/.sudarshan``): ``engine_state.json``, the append-only
``events.jsonl``, the run lease ``engine_run.lock``, the ``STOP`` request file
and plug-in logs. Every write verifies the run lease token first, so a process
that lost its lease stops with ``EngineLeaseLost`` instead of overwriting newer
state.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import stat
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from engine_plugins import EngineTool, ToolContext
from engine_tools import ToolPolicyError, WorkspaceTools
from pricing import Pricing
from protocol_runtime import ProtocolStateBridge
from providers import Provider, ProviderError
from quality_gate import detect_verification_commands, isolated_python_environment, zero_tests_reason
from run_lease import LeaseBusyError, LeaseLostError, RunLease
from spend_ledger import BudgetExhausted, SpendLedger


ENGINE_SCHEMA_VERSION = 2
TERMINAL_STATUSES = {"COMPLETED", "FAILED", "BUDGET_EXCEEDED", "MAX_STEPS"}
REOPENABLE_STATUSES = {"FAILED", "BUDGET_EXCEEDED", "MAX_STEPS"}
STATE_REPLACE_ATTEMPTS = 50
STATE_REPLACE_DELAY_SECONDS = 0.02
MAX_RETRY_WAIT_SECONDS = 86_400.0
NOTE_MAX_CHARS = 500
HUMAN_ANSWER_LIMIT = 20
HUMAN_ANSWER_MAX_CHARS = 2000
EVENT_TEXT_LIMIT = 2000
PROMPT_EVENT_FLOOR = 4000
MAX_PLAN_TASKS = 200
MAX_TASK_DESCRIPTION = 1000
CONTEXT_EVENT_KINDS = {"model_action", "human_input", "reopened", "budget_warning"}
LIMIT_KEYS = (
    "max_steps",
    "max_cost_usd",
    "max_input_tokens",
    "max_output_tokens",
    "max_output_tokens_per_call",
)
SUPPORTED_ACTIONS = {
    "delete_file",
    "edit_file",
    "finish",
    "list_files",
    "read_file",
    "remember",
    "request_human",
    "run_command",
    "set_plan",
    "set_verification",
    "write_file",
}
_TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_RECORD_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_RESERVED_RECORD_NAMES = {"events", "engine_state", "engine_run"}

_ACTION_EXAMPLES = (
    ("list_files", '{"action":"list_files","path":"."}'),
    ("read_file", '{"action":"read_file","path":"relative/path","max_chars":12000}'),
    ("write_file", '{"action":"write_file","path":"relative/path","content":"complete file content"}'),
    (
        "edit_file",
        '{"action":"edit_file","path":"relative/path","old_text":"exact existing text",'
        '"new_text":"replacement","expected_replacements":1}',
    ),
    ("delete_file", '{"action":"delete_file","path":"relative/path"}'),
    (
        "run_command",
        '{"action":"run_command","argv":["python","-m","pytest","-q"],"cwd":".","timeout_seconds":120}',
    ),
    (
        "set_plan",
        '{"action":"set_plan","tasks":[{"id":"T1","description":"...",'
        '"status":"pending|in_progress|done|blocked","depends_on":[]}]}',
    ),
    ("set_verification", '{"action":"set_verification","commands":[["python","-m","pytest","-q"]]}'),
    ("remember", '{"action":"remember","note":"short durable decision or fact"}'),
    ("request_human", '{"action":"request_human","question":"one concrete blocker question"}'),
    ("finish", '{"action":"finish","summary":"what was built and verified"}'),
)

_PROMPT_INTRO = """You are the execution model inside Sudarshan, a deterministic software-build harness.
Build the requested software in the provided workspace. Work incrementally, inspect before changing,
keep a concrete plan, write tests, run real verification, and repair failures before finishing.

Return exactly one JSON object per turn. No prose and no Markdown fences. Allowed actions:"""

_PROMPT_RULES = """Rules:
- Set a plan before modifying files or running commands.
- Derive plan items from every material requirement and preserve them; never delete or rewrite
  committed tasks to make the plan appear complete. Dependencies must finish first.
- Inspect existing files and conventions before choosing architecture or dependencies.
- Prefer the smallest complete design that satisfies the brief; avoid placeholder implementations,
  fake integrations, silent exception handling, hardcoded credentials, and unjustified TODOs.
- Treat user input, network data, file paths, and subprocess output as untrusted. Add validation,
  least-privilege defaults, clear errors, and secret-safe configuration where applicable.
- Add tests for acceptance criteria, edge cases, and meaningful failure paths. For applications,
  include the setup/run documentation and deployment or environment configuration users need.
- Run the strongest available lint, type, test, build, and integration checks. A prior successful
  command is stale after relevant code changes; rerun verification before finish.
- Use argument arrays; shell strings are invalid.
- Never claim success from inspection alone. Run the declared verification commands.
- The finish action reruns every command in the verification policy (required, automatic, and
  model commands). A test command that runs zero tests fails. After a green verification with no
  relevant file changes, mark final plan tasks done and call finish instead of repeating checks.
- Older events leave the prompt. Use remember for decisions and facts you will need later; notes
  and human answers stay in every prompt.
- Keep all paths relative to the workspace.
- Mark every plan item done before finish.
- If a tool fails, analyze the observation and repair the cause."""


def build_system_prompt(
    actions: Iterable[str] = tuple(name for name, _ in _ACTION_EXAMPLES),
    tool_examples: Sequence[str] = (),
    role_prompt: str = "",
    pinned_context: Sequence[Tuple[str, str]] = (),
) -> str:
    """Assemble the stable system message: rules, actions, role, pinned context."""
    allowed = set(actions)
    lines = [_PROMPT_INTRO]
    lines.extend(example for name, example in _ACTION_EXAMPLES if name in allowed)
    lines.extend(tool_examples)
    text = "\n".join(lines) + "\n\n" + _PROMPT_RULES + "\n"
    if role_prompt.strip():
        text += "\nROLE\n" + role_prompt.strip() + "\n"
    if pinned_context:
        text += "\nPINNED CONTEXT\n"
        text += "\n\n".join(f"## {title}\n{body}" for title, body in pinned_context) + "\n"
    return text


SYSTEM_PROMPT = build_system_prompt()


class ActionValidationError(ValueError):
    pass


class EngineBusyError(RuntimeError):
    """Raised when another process owns the workspace execution lease."""


class EngineLeaseLost(RuntimeError):
    """Raised when this process lost its lease; it stops without saving state."""


def _positive_int(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 1


def _finite_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _string_tuple(value: object, name: str) -> Tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a sequence of strings")
    items = tuple(value)
    if any(not isinstance(item, str) or not item.strip() for item in items):
        raise ValueError(f"{name} must contain non-empty strings")
    return items


@dataclass(frozen=True)
class EngineConfig:
    workspace_root: str
    directive: str
    model: str
    max_steps: int = 200
    max_cost_usd: Optional[float] = None
    max_input_tokens: Optional[int] = None
    max_output_tokens: Optional[int] = None
    max_output_tokens_per_call: int = 8192
    input_price_per_million: float = 0.0
    output_price_per_million: float = 0.0
    retry_initial_seconds: float = 5.0
    retry_max_seconds: float = 300.0
    max_retry_attempts: Optional[int] = None
    max_retry_elapsed_seconds: Optional[float] = 21_600.0
    command_timeout_seconds: float = 300.0
    recent_event_limit: int = 16
    max_observation_chars: int = 12_000
    allow_host_commands: bool = False
    required_verification_commands: Sequence[Sequence[str]] = ()
    auto_verification: bool = True
    run_lock_timeout_seconds: float = 0.25
    state_dir: Optional[str] = None
    role_prompt: str = ""
    allowed_actions: Optional[Tuple[str, ...]] = None
    writable_globs: Optional[Tuple[str, ...]] = None
    pinned_context: Tuple[Tuple[str, str], ...] = ()
    pricing: Optional[Pricing] = None
    ledger_path: Optional[str] = None
    ledger_label: str = ""
    command_user: Optional[str] = None
    pass_env: Tuple[str, ...] = ()
    secret_env_names: Tuple[str, ...] = ()
    legacy_projection: bool = True
    max_prompt_chars: int = 400_000
    notes_limit: int = 40
    fail_on_zero_tests: bool = True
    verification_timeout_seconds: Optional[float] = None
    # Workspace-relative path of the report written on finish; None writes no
    # file (the summary stays in engine state). Factory workers share one
    # workspace whose COMPLETION_REPORT.md belongs to the controller.
    completion_report: Optional[str] = "COMPLETION_REPORT.md"

    def __post_init__(self) -> None:
        if not isinstance(self.directive, str) or not self.directive.strip():
            raise ValueError("directive is required")
        if self.completion_report is not None and (
            not isinstance(self.completion_report, str) or not self.completion_report.strip()
        ):
            raise ValueError("completion_report must be a non-empty relative path or None")
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("model is required")
        if not _positive_int(self.max_steps):
            raise ValueError("max_steps must be positive")
        if not all(
            _finite_number(value) and value >= 0
            for value in (self.input_price_per_million, self.output_price_per_million)
        ):
            raise ValueError("pricing must be non-negative")
        if self.max_cost_usd is not None and (
            not _finite_number(self.max_cost_usd) or self.max_cost_usd < 0
        ):
            raise ValueError("max_cost_usd must be non-negative")
        if any(
            not _finite_number(value) or value < 0
            for value in (self.retry_initial_seconds, self.retry_max_seconds)
        ):
            raise ValueError("retry delays must be non-negative")
        if self.retry_max_seconds < self.retry_initial_seconds:
            raise ValueError("retry_max_seconds must be at least retry_initial_seconds")
        if self.max_retry_attempts is not None and (
            isinstance(self.max_retry_attempts, bool)
            or not isinstance(self.max_retry_attempts, int)
            or self.max_retry_attempts < 0
        ):
            raise ValueError("max_retry_attempts must be non-negative or None")
        if self.max_retry_elapsed_seconds is not None and (
            not _finite_number(self.max_retry_elapsed_seconds)
            or self.max_retry_elapsed_seconds <= 0
        ):
            raise ValueError("max_retry_elapsed_seconds must be positive or None")
        for token_limit in (self.max_input_tokens, self.max_output_tokens):
            if token_limit is not None and (
                isinstance(token_limit, bool)
                or not isinstance(token_limit, int)
                or token_limit < 0
            ):
                raise ValueError("token ceilings must be non-negative integers or None")
        if not _positive_int(self.max_output_tokens_per_call):
            raise ValueError("per-call output limit must be a positive integer")
        if not _finite_number(self.command_timeout_seconds) or self.command_timeout_seconds <= 0:
            raise ValueError("command timeout must be positive and finite")
        if not _positive_int(self.recent_event_limit):
            raise ValueError("recent_event_limit must be a positive integer")
        if not _positive_int(self.max_observation_chars):
            raise ValueError("max_observation_chars must be a positive integer")
        if not _finite_number(self.run_lock_timeout_seconds) or self.run_lock_timeout_seconds < 0:
            raise ValueError("run_lock_timeout_seconds must be non-negative")
        commands = []
        for command in self.required_verification_commands:
            if (
                isinstance(command, (str, bytes))
                or not command
                or any(not isinstance(value, str) or not value or "\x00" in value for value in command)
            ):
                raise ValueError("required verification commands must be argument arrays")
            commands.append(tuple(command))
        object.__setattr__(self, "required_verification_commands", tuple(commands))
        workspace = os.path.abspath(self.workspace_root)
        object.__setattr__(self, "workspace_root", workspace)
        if self.state_dir is not None and (not isinstance(self.state_dir, str) or not self.state_dir.strip()):
            raise ValueError("state_dir must be a non-empty path")
        state_dir = os.path.abspath(os.path.join(workspace, self.state_dir or ".sudarshan"))
        if os.path.normcase(state_dir) == os.path.normcase(workspace):
            raise ValueError("state_dir must not be the workspace root")
        object.__setattr__(self, "state_dir", state_dir)
        if not isinstance(self.role_prompt, str):
            raise ValueError("role_prompt must be text")
        if self.allowed_actions is not None:
            object.__setattr__(self, "allowed_actions", _string_tuple(self.allowed_actions, "allowed_actions"))
        if self.writable_globs is not None:
            globs = _string_tuple(self.writable_globs, "writable_globs")
            if not globs:
                raise ValueError("writable_globs must not be empty; use None to allow all paths")
            object.__setattr__(self, "writable_globs", globs)
        pinned = []
        for item in self.pinned_context:
            if (
                not isinstance(item, (list, tuple))
                or len(item) != 2
                or not all(isinstance(part, str) for part in item)
            ):
                raise ValueError("pinned_context must contain (title, text) string pairs")
            pinned.append((item[0], item[1]))
        object.__setattr__(self, "pinned_context", tuple(pinned))
        if self.pricing is not None and not isinstance(self.pricing, Pricing):
            raise ValueError("pricing must be a pricing.Pricing instance")
        if self.ledger_path is not None:
            if not isinstance(self.ledger_path, str) or not self.ledger_path.strip():
                raise ValueError("ledger_path must be a non-empty path")
            object.__setattr__(self, "ledger_path", os.path.abspath(self.ledger_path))
        if not isinstance(self.ledger_label, str) or len(self.ledger_label) > 200:
            raise ValueError("ledger_label must be text of at most 200 characters")
        if self.command_user is not None and (
            not isinstance(self.command_user, str) or not self.command_user.strip()
        ):
            raise ValueError("command_user must be a user name")
        object.__setattr__(self, "pass_env", _string_tuple(self.pass_env, "pass_env"))
        object.__setattr__(
            self, "secret_env_names", _string_tuple(self.secret_env_names, "secret_env_names")
        )
        if not _positive_int(self.max_prompt_chars) or self.max_prompt_chars < 10_000:
            raise ValueError("max_prompt_chars must be an integer of at least 10000")
        if not _positive_int(self.notes_limit):
            raise ValueError("notes_limit must be a positive integer")
        if self.verification_timeout_seconds is not None and (
            not _finite_number(self.verification_timeout_seconds)
            or self.verification_timeout_seconds <= 0
        ):
            raise ValueError("verification_timeout_seconds must be positive and finite")


def _decode_json_object(raw: str) -> Dict[str, object]:
    if not isinstance(raw, str) or not raw.strip():
        raise ActionValidationError("model response is empty")
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            text = "\n".join(lines[1:-1]).strip()
    start = text.find("{")
    if start < 0:
        raise ActionValidationError("model response must contain one JSON object")

    def reject_constant(value: str) -> None:
        raise ActionValidationError(f"non-finite JSON number is not allowed: {value}")

    decoder = json.JSONDecoder(parse_constant=reject_constant)
    try:
        value, end = decoder.raw_decode(text[start:])
    except json.JSONDecodeError as exc:
        raise ActionValidationError(f"invalid JSON action: {exc.msg}") from None
    except RecursionError:
        raise ActionValidationError("JSON action is nested too deeply") from None
    if text[start + end :].strip():
        raise ActionValidationError("model response must contain only one JSON object")
    if not isinstance(value, dict):
        raise ActionValidationError("action must be a JSON object")

    def require_finite(item: object, depth: int = 0) -> None:
        if depth > 64:
            raise ActionValidationError("JSON action is nested too deeply")
        if isinstance(item, float) and not math.isfinite(item):
            raise ActionValidationError("non-finite JSON numbers are not allowed")
        if isinstance(item, dict):
            for nested in item.values():
                require_finite(nested, depth + 1)
        elif isinstance(item, list):
            for nested in item:
                require_finite(nested, depth + 1)

    require_finite(value)
    return value


def parse_action(raw: str, *, extra_actions: Iterable[str] = ()) -> Dict[str, object]:
    """Parse one model response into an action; ``extra_actions`` are plug-in names."""
    action = _decode_json_object(raw)
    name = action.get("action")
    plugin_names = set(extra_actions)
    if not isinstance(name, str) or (name not in SUPPORTED_ACTIONS and name not in plugin_names):
        raise ActionValidationError(f"unsupported action: {str(name)[:100]!r}")
    if name not in SUPPORTED_ACTIONS:
        return action
    if name in {"read_file", "write_file", "edit_file", "delete_file"}:
        if not isinstance(action.get("path"), str):
            raise ActionValidationError(f"{name} requires a path string")
    if name == "list_files" and "path" in action and not isinstance(action["path"], str):
        raise ActionValidationError("list_files path must be a string")
    if name == "read_file" and action.get("max_chars") is not None and not _positive_int(
        action.get("max_chars")
    ):
        raise ActionValidationError("read_file max_chars must be a positive integer")
    if name == "write_file" and not isinstance(action.get("content"), str):
        raise ActionValidationError("write_file requires text content")
    if name == "edit_file":
        if not isinstance(action.get("old_text"), str) or not isinstance(
            action.get("new_text"), str
        ):
            raise ActionValidationError("edit_file requires old_text and new_text strings")
        if not _positive_int(action.get("expected_replacements", 1)):
            raise ActionValidationError("edit_file expected_replacements must be positive")
    if name == "run_command":
        argv = action.get("argv")
        if not isinstance(argv, list) or not argv or any(not isinstance(v, str) for v in argv):
            raise ActionValidationError("run_command requires a non-empty argument array")
        if "cwd" in action and not isinstance(action["cwd"], str):
            raise ActionValidationError("run_command cwd must be a string")
        if "timeout_seconds" in action:
            timeout = action["timeout_seconds"]
            if not _finite_number(timeout) or timeout <= 0:
                raise ActionValidationError("run_command timeout_seconds must be positive and finite")
    if name == "set_plan" and not isinstance(action.get("tasks"), list):
        raise ActionValidationError("set_plan requires a tasks array")
    if name == "set_verification" and not isinstance(action.get("commands"), list):
        raise ActionValidationError("set_verification requires a commands array")
    if name == "remember" and not isinstance(action.get("note"), str):
        raise ActionValidationError("remember requires a note string")
    if name == "request_human" and not isinstance(action.get("question"), str):
        raise ActionValidationError("request_human requires a question string")
    if name == "finish" and not isinstance(action.get("summary"), str):
        raise ActionValidationError("finish requires a summary string")
    return action


# ---------------------------------------------------------------------------
# payload bounding


def _truncate_text(text: str, limit: int, marker: str = "truncated") -> str:
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    note = f"\n...[{omitted} chars {marker}]...\n"
    if limit <= len(note) + 20:
        return text[:limit]
    head = (limit - len(note)) * 2 // 3
    tail = limit - len(note) - head
    return text[:head] + note + text[len(text) - tail :]


def _bound(value: object, *, max_chars: int, max_items: int = 200, depth: int = 0) -> object:
    """Bound strings, list lengths, object sizes and nesting; non-finite floats become null."""
    if isinstance(value, str):
        return _truncate_text(value, max_chars)
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if depth >= 8:
        return "[nested value truncated]"
    if isinstance(value, (list, tuple)):
        items = [
            _bound(item, max_chars=max_chars, max_items=max_items, depth=depth + 1)
            for item in list(value)[:max_items]
        ]
        if len(value) > max_items:
            items.append(f"[{len(value) - max_items} more items truncated]")
        return items
    if isinstance(value, dict):
        result: Dict[str, object] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 100:
                result["_truncated_keys"] = len(value) - 100
                break
            result[str(key)[:200]] = _bound(item, max_chars=max_chars, max_items=max_items, depth=depth + 1)
        return result
    return _truncate_text(str(value), max_chars)


def _bounded_action(action: Optional[Dict[str, object]]) -> Optional[Dict[str, object]]:
    if action is None:
        return None
    result: Dict[str, object] = {}
    for key, value in action.items():
        if key in {"content", "old_text", "new_text", "question", "summary", "note"} and isinstance(value, str):
            if len(value) > EVENT_TEXT_LIMIT:
                result[key] = value[:EVENT_TEXT_LIMIT]
                result[f"{key}_truncated"] = True
                result[f"{key}_sha256"] = hashlib.sha256(
                    value.encode("utf-8", errors="surrogatepass")
                ).hexdigest()
            else:
                result[key] = value
        elif key == "argv" and isinstance(value, list):
            bounded = [
                _truncate_text(item, 500) if isinstance(item, str) else item for item in value[:64]
            ]
            if len(value) > 64 or bounded != value:
                result["argv_truncated"] = True
            result[key] = bounded
        else:
            result[key] = _bound(value, max_chars=EVENT_TEXT_LIMIT)
    return result


def _json_size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _shrink_strings(value: object, target: int) -> object:
    """Truncate the largest strings in ``value`` until its JSON size is at most ``target``."""
    result = copy.deepcopy(value)
    for _ in range(40):
        size = _json_size(result)
        if size <= target:
            break
        leaves: List[Tuple[int, List[object], object]] = []

        def collect(node: object, holder: List[object], key: object) -> None:
            if isinstance(node, str):
                leaves.append((len(node), holder, key))
            elif isinstance(node, dict):
                for child_key, child in node.items():
                    collect(child, [node], child_key)
            elif isinstance(node, list):
                for index, child in enumerate(node):
                    collect(child, [node], index)

        collect(result, [], None)
        if not leaves:
            break
        length, holder, key = max(leaves, key=lambda item: item[0])
        if not holder or length <= 200:
            break
        container = holder[0]
        excess = size - target
        new_limit = max(200, length - excess - 64)
        container[key] = _truncate_text(container[key], new_limit, "trimmed from prompt")  # type: ignore[index]
    return result


# ---------------------------------------------------------------------------
# state storage


class _StateStore:
    def __init__(self, workspace_root: str, state_dir: Optional[str] = None) -> None:
        if state_dir is None:
            self.root = Path(workspace_root).resolve() / ".sudarshan"
        else:
            self.root = Path(state_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "engine_state.json"
        self.events_path = self.root / "events.jsonl"

    def load(self) -> Optional[Dict[str, object]]:
        if not self.state_path.is_file():
            return None
        try:
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"engine state is corrupt: {self.state_path}: {exc}") from None
        if not isinstance(value, dict):
            raise ValueError(f"engine state is corrupt: {self.state_path}")
        return value

    def save(self, state: Dict[str, object]) -> None:
        temp_name = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                delete=False,
                dir=str(self.root),
                prefix=".engine_state.",
                suffix=".tmp",
            ) as handle:
                temp_name = handle.name
                json.dump(state, handle, indent=2, ensure_ascii=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            for attempt in range(STATE_REPLACE_ATTEMPTS):
                try:
                    os.replace(temp_name, self.state_path)
                    break
                except PermissionError:
                    if attempt + 1 >= STATE_REPLACE_ATTEMPTS:
                        raise
                    time.sleep(STATE_REPLACE_DELAY_SECONDS)
        finally:
            if temp_name and os.path.exists(temp_name):
                os.unlink(temp_name)

    def append_line(self, path: Path, line: str) -> None:
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        flags |= getattr(os, "O_BINARY", 0)
        fd = os.open(str(path), flags, 0o600)
        try:
            data = line.encode("utf-8")
            while data:
                written = os.write(fd, data)
                data = data[written:]
            os.fsync(fd)
        finally:
            os.close(fd)

    def append_event(self, event: Dict[str, object]) -> None:
        self.append_line(
            self.events_path,
            json.dumps(event, ensure_ascii=True, separators=(",", ":")) + "\n",
        )


def _default_usage() -> Dict[str, object]:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "cached_input_tokens": 0,
        "cache_write_input_tokens": 0,
        "reasoning_tokens": 0,
        "provider_calls": 0,
        "failed_calls": 0,
    }


def _migrate_state(state: Dict[str, object]) -> Dict[str, object]:
    """Upgrade a schema 1 state in place and fill any missing schema 2 fields."""
    version = state.get("schema_version")
    if version not in (1, ENGINE_SCHEMA_VERSION):
        raise ValueError(f"unsupported engine state schema: {version!r}")
    usage = state.get("usage")
    if not isinstance(usage, dict):
        usage = {}
        state["usage"] = usage
    for key, value in _default_usage().items():
        usage.setdefault(key, value)
    recent = state.get("recent_events")
    if not isinstance(recent, list):
        recent = []
        state["recent_events"] = recent
    if not isinstance(state.get("notes"), list):
        state["notes"] = []
    if not isinstance(state.get("human_answers"), list):
        answers = []
        for event in recent:
            if isinstance(event, dict) and event.get("kind") == "human_input":
                observation = event.get("observation") if isinstance(event.get("observation"), dict) else {}
                answers.append(
                    {
                        "question": str(observation.get("question") or "")[:HUMAN_ANSWER_MAX_CHARS],
                        "answer": str(observation.get("input") or "")[:HUMAN_ANSWER_MAX_CHARS],
                        "step": event.get("step", 0),
                        "answered_at": event.get("timestamp"),
                    }
                )
        state["human_answers"] = answers[-HUMAN_ANSWER_LIMIT:]
    if not isinstance(state.get("context_events"), list):
        state["context_events"] = [
            event for event in recent if isinstance(event, dict) and event.get("kind") in CONTEXT_EVENT_KINDS
        ]
    if not isinstance(state.get("plan"), list):
        state["plan"] = []
    if not isinstance(state.get("verification_commands"), list):
        state["verification_commands"] = []
    retry = state.get("retry")
    if not isinstance(retry, dict):
        retry = {}
        state["retry"] = retry
    for key, value in (
        ("consecutive_retries", 0),
        ("total_retries", 0),
        ("next_retry_at", None),
        ("first_retry_at", None),
        ("last_error", None),
    ):
        retry.setdefault(key, value)
    limits = state.get("limits")
    if not isinstance(limits, dict):
        limits = {}
        state["limits"] = limits
    if not isinstance(state.get("config_limits"), dict):
        state["config_limits"] = dict(limits)
    for key, value in (
        ("budget_warning_for", None),
        ("in_flight", None),
        ("projection_error", None),
        ("human_request", None),
        ("completion", None),
        ("last_error", None),
        ("last_prompt", None),
        ("event_count", 0),
        ("step", 0),
    ):
        state.setdefault(key, value)
    if version == 1:
        state["migrated_from_schema"] = 1
    state["schema_version"] = ENGINE_SCHEMA_VERSION
    return state


def _int_value(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return 0


# ---------------------------------------------------------------------------


class AutonomousEngine:
    def __init__(
        self,
        config: EngineConfig,
        provider: Provider,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        on_event: Optional[Callable[[Dict[str, object]], None]] = None,
        tools: Optional[Mapping[str, EngineTool]] = None,
    ) -> None:
        self.config = config
        self.provider = provider
        self.sleep = sleep
        self.clock = clock
        self.on_event = on_event
        self.state_dir = Path(str(config.state_dir))
        self.plugins = self._validate_plugins(tools)
        self.action_names = set(SUPPORTED_ACTIONS) | set(self.plugins)
        if config.allowed_actions is not None:
            unknown = sorted(set(config.allowed_actions) - self.action_names)
            if unknown:
                raise ValueError(f"unknown actions in allowed_actions: {unknown}")
            self.allowed_actions = set(config.allowed_actions)
        else:
            self.allowed_actions = set(self.action_names)
        if config.max_cost_usd is not None and not self._has_pricing():
            raise ValueError("max_cost_usd requires pricing")
        if config.ledger_path and not self._has_pricing():
            raise ValueError("ledger_path requires pricing")
        if config.command_user is not None:
            if os.name != "posix":
                raise ValueError("command_user requires a POSIX host")
            if os.geteuid() != 0:
                raise ValueError("command_user requires running Sudarshan as root")
        self._stop_event = threading.Event()
        self._lease: Optional[RunLease] = None
        self._lease_thread: Optional[int] = None
        self._state_identity: Optional[Tuple[int, int]] = None
        self._deadline: Optional[float] = None
        self._failure_delta: Optional[Dict[str, object]] = None
        self.store = _StateStore(config.workspace_root, str(self.state_dir))
        home_dir = None
        if config.command_user is not None:
            home_dir = str(self.state_dir / "home")
        self.tools = WorkspaceTools(
            config.workspace_root,
            state_dir=str(self.state_dir),
            writable_globs=config.writable_globs,
            pass_env=config.pass_env,
            hidden_env=config.secret_env_names,
            command_user=config.command_user,
            home_dir=home_dir,
        )
        if config.command_user is not None:
            self._prepare_private_state_dir()
        self.protocol = (
            ProtocolStateBridge(config.workspace_root) if config.legacy_projection else None
        )
        self.ledger = SpendLedger(config.ledger_path) if config.ledger_path else None
        examples = [
            " ".join(str(getattr(tool, "prompt_example", "")).split())[:500]
            for name, tool in sorted(self.plugins.items())
            if name in self.allowed_actions
        ]
        self.system_prompt = build_system_prompt(
            [name for name in SUPPORTED_ACTIONS if name in self.allowed_actions],
            [example for example in examples if example],
            config.role_prompt,
            config.pinned_context,
        )
        fixed = len(self.system_prompt) + len(config.directive.strip()) + 8_000
        if fixed > config.max_prompt_chars:
            raise ValueError(
                "system prompt, pinned context and directive exceed max_prompt_chars "
                f"({fixed} > {config.max_prompt_chars})"
            )
        loaded = self.store.load()
        if loaded is None:
            self.state = self._initial_state()
            self._announced_status = self.state.get("status")
            with self._workspace_lease():
                if self.store.load() is None:
                    self._save()
        else:
            self._adopt(loaded)
        self._announced_status = self.state.get("status")

    # -- setup -------------------------------------------------------------
    @staticmethod
    def _validate_plugins(tools: Optional[Mapping[str, EngineTool]]) -> Dict[str, EngineTool]:
        plugins: Dict[str, EngineTool] = {}
        for key, tool in (tools or {}).items():
            if not isinstance(key, str) or not _TOOL_NAME.match(key):
                raise ValueError(f"invalid plug-in tool name: {key!r}")
            if key in SUPPORTED_ACTIONS:
                raise ValueError(f"plug-in tool name collides with a built-in action: {key}")
            if getattr(tool, "name", None) != key:
                raise ValueError(f"plug-in tool key {key!r} must equal its name")
            if not callable(getattr(tool, "validate", None)) or not callable(getattr(tool, "run", None)):
                raise ValueError(f"plug-in tool {key} must define validate() and run()")
            if not isinstance(getattr(tool, "prompt_example", None), str):
                raise ValueError(f"plug-in tool {key} must define prompt_example")
            if not isinstance(getattr(tool, "requires_plan", None), bool):
                raise ValueError(f"plug-in tool {key} must define requires_plan as a bool")
            plugins[key] = tool
        return plugins

    def _has_pricing(self) -> bool:
        if self.config.pricing is not None:
            return True
        return bool(self.config.input_price_per_million or self.config.output_price_per_million)

    def _prepare_private_state_dir(self) -> None:
        """Keep state_dir root-owned; give only ``home`` to the command user.

        The directory is 0711 rather than 0700 so the command user can reach
        ``<state_dir>/home``; it can't list the directory, and engine files
        inside are created 0600.
        """
        os.chown(str(self.state_dir), os.geteuid(), os.getegid())  # type: ignore[attr-defined]
        os.chmod(str(self.state_dir), 0o711)
        home = self.state_dir / "home"
        home.mkdir(exist_ok=True)
        info = os.lstat(str(home))
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("command_user home must be a real directory")
        os.chown(str(home), self.tools._uid, self.tools._gid)  # type: ignore[attr-defined]
        os.chmod(str(home), 0o700)
        for name in ("engine_state.json", "events.jsonl"):
            path = self.state_dir / name
            if path.is_file() and not path.is_symlink():
                os.chmod(str(path), 0o600)

    def _timestamp(self) -> str:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc).isoformat()

    def _config_limits(self) -> Dict[str, object]:
        return {
            "max_steps": self.config.max_steps,
            "max_cost_usd": self.config.max_cost_usd,
            "max_input_tokens": self.config.max_input_tokens,
            "max_output_tokens": self.config.max_output_tokens,
            "max_output_tokens_per_call": self.config.max_output_tokens_per_call,
        }

    def _initial_state(self) -> Dict[str, object]:
        directive = self.config.directive.strip()
        return {
            "schema_version": ENGINE_SCHEMA_VERSION,
            "engine_id": f"engine_{uuid.uuid4().hex[:16]}",
            "created_at": self._timestamp(),
            "updated_at": self._timestamp(),
            "status": "READY",
            "directive": directive,
            "directive_sha256": hashlib.sha256(directive.encode("utf-8")).hexdigest(),
            "model": self.config.model,
            "step": 0,
            "event_count": 0,
            "plan": [],
            "verification_commands": [],
            "required_verification_commands": [
                list(command) for command in self.config.required_verification_commands
            ],
            "usage": _default_usage(),
            "retry": {
                "consecutive_retries": 0,
                "total_retries": 0,
                "next_retry_at": None,
                "first_retry_at": None,
                "last_error": None,
            },
            "human_request": None,
            "human_answers": [],
            "notes": [],
            "completion": None,
            "last_error": None,
            "recent_events": [],
            "context_events": [],
            "limits": self._config_limits(),
            "config_limits": self._config_limits(),
            "budget_warning_for": None,
            "in_flight": None,
            "projection_error": None,
            "last_prompt": None,
        }

    def _validate_loaded_state(self, state: Dict[str, object]) -> None:
        if state.get("schema_version") not in (1, ENGINE_SCHEMA_VERSION):
            raise ValueError("unsupported engine state schema")
        directive_hash = hashlib.sha256(self.config.directive.strip().encode("utf-8")).hexdigest()
        if state.get("directive_sha256") != directive_hash:
            raise ValueError("existing engine state belongs to a different directive")
        if state.get("model") != self.config.model:
            raise ValueError("existing engine state belongs to a different model")

    def _adopt(self, loaded: Dict[str, object]) -> None:
        self._validate_loaded_state(loaded)
        _migrate_state(loaded)
        if not isinstance(loaded.get("required_verification_commands"), list):
            loaded["required_verification_commands"] = [
                list(command) for command in self.config.required_verification_commands
            ]
        self.state = loaded

    @staticmethod
    def load_state(
        workspace_root: str, state_dir: Optional[str] = None
    ) -> Optional[Dict[str, object]]:
        """Read (and migrate in memory) the state of a workspace without taking the lease."""
        workspace = os.path.abspath(workspace_root)
        directory = os.path.abspath(os.path.join(workspace, state_dir or ".sudarshan"))
        path = Path(directory) / "engine_state.json"
        if not path.is_file():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"engine state is corrupt: {path}: {exc}") from None
        if not isinstance(value, dict):
            raise ValueError(f"engine state is corrupt: {path}")
        return _migrate_state(value)

    # -- lease, persistence, events ------------------------------------------
    def _state_dir_identity(self) -> Tuple[int, int]:
        info = os.lstat(str(self.state_dir))
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise EngineLeaseLost("state directory was replaced")
        if self.config.command_user is not None and info.st_uid != os.geteuid():
            raise EngineLeaseLost("state directory ownership changed")
        return (info.st_dev, info.st_ino)

    def _ensure_lease(self) -> None:
        lease = self._lease
        if lease is None:
            raise EngineLeaseLost("engine state can only be written while holding the run lease")
        try:
            lease.verify()
        except LeaseLostError as exc:
            raise EngineLeaseLost(f"run lease lost; stopping without saving: {exc}") from None
        try:
            identity = self._state_dir_identity()
        except FileNotFoundError:
            raise EngineLeaseLost("state directory was removed") from None
        if self._state_identity is not None and identity != self._state_identity and all(identity):
            raise EngineLeaseLost("state directory was replaced")

    @contextmanager
    def _workspace_lease(self) -> Iterator[None]:
        """Own the state directory exclusively and reload canonical state inside it."""
        if self._lease is not None and self._lease_thread == threading.get_ident():
            yield
            return
        lease = RunLease(
            str(self.state_dir / "engine_run.lock"),
            owner=str(getattr(self, "state", {}).get("engine_id", "engine")),
            ttl_seconds=max(300.0, float(self.config.command_timeout_seconds) + 60.0),
            acquire_timeout_seconds=self.config.run_lock_timeout_seconds,
        )
        try:
            lease.acquire()
        except LeaseBusyError as exc:
            raise EngineBusyError(
                f"another Sudarshan process is already running this workspace: {exc}"
            ) from exc
        lease.start_refresher()
        self._lease = lease
        self._lease_thread = threading.get_ident()
        try:
            self._state_identity = self._state_dir_identity()
            current = self.store.load()
            if current is not None:
                self._adopt(current)
                self._announced_status = self.state.get("status")
            yield
        finally:
            self._lease = None
            self._lease_thread = None
            self._state_identity = None
            lease.release()

    def _emit(self, event: Dict[str, object]) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(copy.deepcopy(event))
        except Exception:
            pass

    def _flush_status(self) -> None:
        current = self.state.get("status")
        previous = self._announced_status
        if current == previous:
            return
        self._announced_status = current
        self._emit(
            {
                "kind": "status",
                "from": previous,
                "to": current,
                "timestamp": self._timestamp(),
                "step": self.state.get("step", 0),
                "status": current,
                "reason": self.state.get("last_error"),
                "usage_total": dict(self.state.get("usage") or {}),
            }
        )

    def _projection_failed(self, exc: BaseException) -> None:
        message = f"{type(exc).__name__}: {exc}"[:500]
        if self.state.get("projection_error") == message:
            return
        self.state["projection_error"] = message
        self._record_event("projection_error", observation={"ok": False, "error": message})
        self.store.save(self.state)

    def _save(self) -> None:
        self._ensure_lease()
        self.state["updated_at"] = self._timestamp()
        self.store.save(self.state)
        if self.protocol is not None:
            try:
                self.protocol.sync(self.state)
                if self.state.get("projection_error"):
                    self.state["projection_error"] = None
                    self.store.save(self.state)
            except Exception as exc:  # projection is best-effort
                self._projection_failed(exc)
        self._flush_status()

    def _record_event(
        self,
        kind: str,
        *,
        action: Optional[Dict[str, object]] = None,
        observation: Optional[Dict[str, object]] = None,
        usage_delta: Optional[Dict[str, object]] = None,
    ) -> Dict[str, object]:
        self._ensure_lease()
        event_count = _int_value(self.state.get("event_count", 0)) + 1
        event: Dict[str, object] = {
            "event_id": event_count,
            "timestamp": self._timestamp(),
            "step": self.state.get("step", 0),
            "kind": kind,
            "action": _bounded_action(action),
            "observation": _bound(
                observation or {},
                max_chars=max(EVENT_TEXT_LIMIT, self.config.max_observation_chars),
                max_items=1000,
            ),
        }
        if usage_delta is not None:
            event["usage_delta"] = dict(usage_delta)
        event["usage_total"] = dict(self.state.get("usage") or {})
        event["status"] = self.state.get("status")
        self.state["event_count"] = event_count
        limit = self.config.recent_event_limit
        recent = list(self.state.get("recent_events") or [])
        recent.append(event)
        self.state["recent_events"] = recent[-limit:]
        if kind in CONTEXT_EVENT_KINDS:
            context = list(self.state.get("context_events") or [])
            context.append(event)
            self.state["context_events"] = context[-limit:]
        self.store.append_event(event)
        self._emit(event)
        self._flush_status()
        return event

    def _set_status(self, status: str, *, error: Optional[str] = None) -> None:
        self.state["status"] = status
        if error is not None:
            self.state["last_error"] = error

    # -- prompt ----------------------------------------------------------------
    def _limits(self) -> Dict[str, object]:
        limits = self.state.get("limits")
        if not isinstance(limits, dict):
            limits = self._config_limits()
            self.state["limits"] = limits
        for key, value in self._config_limits().items():
            limits.setdefault(key, value)
        return limits

    def _automatic_commands(self) -> List[List[str]]:
        if not self.config.auto_verification:
            return []
        try:
            return detect_verification_commands(self.config.workspace_root)
        except Exception:
            return []

    def _prompt_events(self) -> List[Dict[str, object]]:
        events = []
        for event in self.state.get("context_events") or []:
            if isinstance(event, dict):
                events.append(
                    {
                        "step": event.get("step"),
                        "kind": event.get("kind"),
                        "action": event.get("action"),
                        "observation": event.get("observation"),
                    }
                )
        return events

    def _snapshot(self) -> Dict[str, object]:
        limits = self._limits()
        try:
            workspace: object = self.tools.list_files(max_entries=300)
        except Exception as exc:
            workspace = {"error": f"workspace listing failed: {type(exc).__name__}: {exc}"[:500]}
        usage = dict(self.state.get("usage") or {})
        usage["limits"] = {
            "max_cost_usd": limits.get("max_cost_usd"),
            "max_input_tokens": limits.get("max_input_tokens"),
            "max_output_tokens": limits.get("max_output_tokens"),
        }
        return {
            "directive": self.state["directive"],
            "notes": list(self.state.get("notes") or []),
            "human_answers": list(self.state.get("human_answers") or []),
            "plan": self.state.get("plan") or [],
            "verification_policy": {
                "required": list(self.state.get("required_verification_commands") or []),
                "automatic": self._automatic_commands(),
                "model": list(self.state.get("verification_commands") or []),
                "finish_runs": "required, then automatic, then model commands (duplicates once)",
                "fail_on_zero_tests": self.config.fail_on_zero_tests,
                "do_not_repeat_unchanged_successful_verification": True,
            },
            "step": self.state.get("step", 0),
            "max_steps": limits.get("max_steps"),
            "usage": usage,
            "workspace": workspace,
            "recent_events": self._prompt_events(),
        }

    def _render(self, snapshot: Dict[str, object]) -> str:
        return "CURRENT DURABLE BUILD STATE\n" + json.dumps(
            snapshot, ensure_ascii=False, separators=(",", ":")
        )

    def _messages(self) -> List[Dict[str, str]]:
        """Build the two prompt messages within ``max_prompt_chars``.

        Over budget, the largest event payloads are cut down to a floor first,
        then the oldest events are dropped, then the workspace listing shrinks,
        and as a last resort the directive keeps only its head and tail. Every
        cut is listed under ``trimmed``.
        """
        budget = self.config.max_prompt_chars
        snapshot = self._snapshot()
        events: List[Dict[str, object]] = list(snapshot.pop("recent_events"))
        trimmed: Dict[str, object] = {}
        snapshot["recent_events"] = []
        base = len(self.system_prompt) + len(self._render(snapshot)) + 64
        sizes = [_json_size(event) + 1 for event in events]

        def total() -> int:
            return base + sum(sizes)

        payloads = 0
        while total() > budget:
            candidates = [index for index, size in enumerate(sizes) if size > PROMPT_EVENT_FLOOR]
            if not candidates:
                break
            index = max(candidates, key=lambda item: sizes[item])
            target = max(PROMPT_EVENT_FLOOR, sizes[index] - (total() - budget))
            shrunk = _shrink_strings(events[index], target)
            new_size = _json_size(shrunk) + 1
            if new_size >= sizes[index]:
                break
            events[index], sizes[index] = shrunk, new_size  # type: ignore[assignment]
            payloads += 1
        dropped = 0
        while total() > budget and events:
            events.pop(0)
            sizes.pop(0)
            dropped += 1
        if payloads:
            trimmed["payloads_truncated"] = payloads
        if dropped:
            trimmed["events_dropped"] = dropped
        snapshot["recent_events"] = events
        if trimmed:
            snapshot["trimmed"] = trimmed
        content = self._render(snapshot)
        workspace = snapshot.get("workspace")
        if len(self.system_prompt) + len(content) > budget and isinstance(workspace, dict):
            files = list(workspace.get("files") or [])
            original = len(files)
            while files and len(self.system_prompt) + len(self._render(snapshot)) > budget:
                files = files[: len(files) // 2]
                workspace["files"] = files
                workspace["truncated"] = True
                trimmed["workspace_entries_dropped"] = original - len(files)
                snapshot["trimmed"] = trimmed
            content = self._render(snapshot)
        overflow = len(self.system_prompt) + len(content) - budget
        if overflow > 0:
            directive = str(snapshot["directive"])
            keep = max(1000, len(directive) - overflow - 200)
            snapshot["directive"] = _truncate_text(directive, keep, "trimmed from prompt; full text in engine state")
            trimmed["directive_truncated"] = True
            snapshot["trimmed"] = trimmed
            content = self._render(snapshot)
        overflow = len(self.system_prompt) + len(content) - budget
        if overflow > 0:
            # Last resort (huge plans or notes with a small budget): cut the
            # largest remaining strings anywhere in the snapshot.
            trimmed["state_strings_truncated"] = True
            snapshot["trimmed"] = trimmed
            target = max(1000, budget - len(self.system_prompt) - 64)
            snapshot = _shrink_strings(snapshot, target)  # type: ignore[assignment]
            content = self._render(snapshot)
        self.state["last_prompt"] = {
            "chars": len(self.system_prompt) + len(content),
            "max_chars": budget,
            "trimmed": trimmed or None,
        }
        return [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": content},
        ]

    # -- budget ------------------------------------------------------------------
    def _effective_pricing(self) -> Pricing:
        """``config.pricing`` when set, else the float prices (no cache discount)."""
        if self.config.pricing is not None:
            return self.config.pricing
        return Pricing(
            input_per_million=Decimal(str(self.config.input_price_per_million)),
            output_per_million=Decimal(str(self.config.output_price_per_million)),
        )

    def _price_per_token(self) -> Tuple[Decimal, Decimal]:
        """Return (worst-case input, output) price per token in USD."""
        pricing = self._effective_pricing()
        million = Decimal(1_000_000)
        return (
            pricing.worst_case_usd(input_tokens=1_000_000, output_tokens=0) / million,
            pricing.output_per_million / million,
        )

    def _worst_case(self, input_tokens: int, output_tokens: int) -> Decimal:
        return self._effective_pricing().worst_case_usd(
            input_tokens=input_tokens, output_tokens=output_tokens
        )

    def _cost(self, *, input_tokens: int, output_tokens: int, cached: int, cache_write: int) -> Decimal:
        if self.config.pricing is not None:
            return self.config.pricing.cost_usd(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_input_tokens=cached,
                cache_write_input_tokens=cache_write,
            )
        return self._effective_pricing().cost_usd(input_tokens=input_tokens, output_tokens=output_tokens)

    def _budget_reason(self) -> Optional[str]:
        usage = self.state["usage"]
        limits = self._limits()
        max_cost = limits.get("max_cost_usd")
        if max_cost is not None and float(usage["cost_usd"]) >= float(max_cost):  # type: ignore[arg-type]
            return f"cost ceiling reached: ${float(usage['cost_usd']):.6f} >= ${float(max_cost):.6f}"  # type: ignore[arg-type]
        max_input = limits.get("max_input_tokens")
        if max_input is not None and int(usage["input_tokens"]) >= int(max_input):  # type: ignore[arg-type]
            return "input token ceiling reached"
        max_output = limits.get("max_output_tokens")
        if max_output is not None and int(usage["output_tokens"]) >= int(max_output):  # type: ignore[arg-type]
            return "output token ceiling reached"
        return None

    @staticmethod
    def _input_token_upper_bound(messages: List[Dict[str, str]]) -> int:
        serialized = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
        return max(1, len(serialized.encode("utf-8", errors="surrogatepass")))

    def _request_budget(self, input_bound: int) -> Tuple[Optional[str], Optional[int]]:
        usage = self.state["usage"]
        limits = self._limits()
        max_output_tokens = int(limits.get("max_output_tokens_per_call") or self.config.max_output_tokens_per_call)
        max_input = limits.get("max_input_tokens")
        if max_input is not None:
            remaining_input = int(max_input) - int(usage["input_tokens"])  # type: ignore[arg-type]
            if input_bound > remaining_input:
                return (
                    "input token ceiling cannot admit next prompt: "
                    f"conservative bound {input_bound} > remaining {remaining_input}",
                    None,
                )
        max_output = limits.get("max_output_tokens")
        if max_output is not None:
            remaining_output = int(max_output) - int(usage["output_tokens"])  # type: ignore[arg-type]
            if remaining_output < 1:
                return "output token ceiling reached", None
            max_output_tokens = min(max_output_tokens, remaining_output)
        max_cost = limits.get("max_cost_usd")
        if max_cost is not None:
            input_price, output_price = self._price_per_token()
            remaining_cost = Decimal(str(max_cost)) - Decimal(str(usage["cost_usd"]))
            input_cost = Decimal(input_bound) * input_price
            if input_cost > remaining_cost:
                return (
                    "cost ceiling cannot admit next prompt: "
                    f"reserved input cost ${input_cost:.6f} > remaining ${remaining_cost:.6f}",
                    None,
                )
            if output_price > 0:
                affordable_output = int(
                    ((remaining_cost - input_cost) / output_price).to_integral_value(rounding=ROUND_FLOOR)
                )
                if affordable_output < 1:
                    return "cost ceiling leaves no output allowance for next provider call", None
                max_output_tokens = min(max_output_tokens, affordable_output)
        return None, max_output_tokens

    def _usage_delta(
        self,
        source: object,
        messages: List[Dict[str, str]],
        *,
        text: str,
        latency: float,
        estimate_output: bool,
    ) -> Dict[str, object]:
        input_tokens = _int_value(getattr(source, "input_tokens", 0))
        output_tokens = _int_value(getattr(source, "output_tokens", 0))
        if input_tokens <= 0:
            input_tokens = math.ceil(sum(len(item.get("content", "")) for item in messages) / 4)
        if output_tokens <= 0 and estimate_output:
            output_tokens = math.ceil(len(text) / 4)
        cached = _int_value(getattr(source, "cached_input_tokens", 0))
        cache_write = _int_value(getattr(source, "cache_write_input_tokens", 0))
        reasoning = _int_value(getattr(source, "reasoning_tokens", 0))
        reported_latency = getattr(source, "latency_seconds", None)
        if _finite_number(reported_latency) and reported_latency >= 0:  # type: ignore[operator]
            latency = float(reported_latency)  # type: ignore[arg-type]
        cost = self._cost(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached=cached,
            cache_write=cache_write,
        )
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_input_tokens": cached,
            "cache_write_input_tokens": cache_write,
            "reasoning_tokens": reasoning,
            "cost_usd": float(cost),
            "latency_seconds": round(float(latency), 3),
            "_cost_decimal": cost,
        }

    def _apply_usage(self, delta: Dict[str, object], *, failed: bool) -> None:
        usage = self.state["usage"]
        for key in ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens", "reasoning_tokens"):
            usage[key] = _int_value(usage.get(key, 0)) + _int_value(delta.get(key, 0))
        cost = delta.get("_cost_decimal")
        if not isinstance(cost, Decimal):
            cost = Decimal(str(delta.get("cost_usd", 0.0)))
        usage["cost_usd"] = float(Decimal(str(usage.get("cost_usd", 0.0))) + cost)
        usage["provider_calls"] = _int_value(usage.get("provider_calls", 0)) + 1
        if failed:
            usage["failed_calls"] = _int_value(usage.get("failed_calls", 0)) + 1

    @staticmethod
    def _public_delta(delta: Optional[Dict[str, object]]) -> Optional[Dict[str, object]]:
        if delta is None:
            return None
        return {key: value for key, value in delta.items() if not key.startswith("_")}

    def _maybe_budget_warning(self) -> None:
        max_cost = self._limits().get("max_cost_usd")
        if max_cost is None or float(max_cost) <= 0:  # type: ignore[arg-type]
            return
        cost = float(self.state["usage"]["cost_usd"])
        if cost < 0.8 * float(max_cost) or self.state.get("budget_warning_for") == max_cost:  # type: ignore[arg-type]
            return
        self.state["budget_warning_for"] = max_cost
        self._record_event(
            "budget_warning",
            observation={
                "ok": True,
                "cost_usd": cost,
                "max_cost_usd": max_cost,
                "fraction": round(cost / float(max_cost), 4),  # type: ignore[arg-type]
            },
        )

    def _budget_stop(self, reason: str) -> None:
        self._set_status("BUDGET_EXCEEDED", error=reason)
        self._record_event("budget_stop", observation={"ok": False, "error": reason})
        self._save()

    def _ledger_reserve(self, input_bound: int, max_output_tokens: int) -> Tuple[Optional[str], Optional[str]]:
        if self.ledger is None:
            return None, None
        amount = self._worst_case(input_bound, max_output_tokens)
        try:
            reservation = self.ledger.reserve(
                run_id=str(self.state.get("engine_id")),
                label=self.config.ledger_label or "engine",
                amount_usd=amount,
            )
        except BudgetExhausted as exc:
            return None, f"ledger cap reached: {exc}"
        except Exception as exc:
            return None, f"ledger cap reached: spend ledger unavailable ({type(exc).__name__}: {exc})"
        return reservation, None

    def _ledger_commit(
        self,
        reservation: Optional[str],
        delta: Optional[Dict[str, object]],
        *,
        outcome: str,
        fallback_amount: Optional[Decimal] = None,
    ) -> None:
        if self.ledger is None or reservation is None:
            return
        if delta is not None:
            amount = delta.get("_cost_decimal")
            if not isinstance(amount, Decimal):
                amount = Decimal(str(delta.get("cost_usd", 0.0)))
        else:
            amount = fallback_amount if fallback_amount is not None else Decimal(0)
        details: Dict[str, object] = {
            "run_id": self.state.get("engine_id"),
            "label": self.config.ledger_label or "engine",
            "model": self.config.model,
            "step": self.state.get("step"),
            "outcome": outcome,
        }
        for key in ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens"):
            if delta is not None:
                details[key] = delta.get(key, 0)
        try:
            self.ledger.commit(reservation, actual_usd=amount, details=details)
        except Exception as exc:
            message = f"ledger commit failed: {type(exc).__name__}: {exc}"[:500]
            self._record_event("ledger_error", observation={"ok": False, "error": message})

    # -- stop / runtime ----------------------------------------------------------
    @property
    def stop_path(self) -> Path:
        return self.state_dir / "STOP"

    def request_stop(self) -> None:
        """Ask a running engine (this or another process) to pause before its next provider call."""
        self._stop_event.set()
        payload = json.dumps({"requested_at": self._timestamp(), "pid": os.getpid()})
        fd, temp_name = tempfile.mkstemp(dir=str(self.state_dir), prefix=".STOP.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload + "\n")
            os.replace(temp_name, str(self.stop_path))
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def _stop_requested(self) -> bool:
        return self._stop_event.is_set() or self.stop_path.exists()

    def _pause_if_requested(self) -> bool:
        if self._stop_requested():
            try:
                self.stop_path.unlink()
            except FileNotFoundError:
                pass
            self._stop_event.clear()
            self._set_status("PAUSED")
            self._record_event("stop_requested", observation={"ok": True, "reason": "stop requested"})
            self._save()
            return True
        if self._deadline is not None and self.clock() >= self._deadline:
            self._set_status("PAUSED")
            self._record_event(
                "paused", observation={"ok": True, "reason": "max_runtime_seconds reached"}
            )
            self._save()
            return True
        return False

    def _sleep(self, seconds: float) -> bool:
        """Sleep; return False when a stop request interrupted the wait."""
        if seconds <= 0:
            return not self._stop_requested()
        if self.sleep is time.sleep:
            deadline = time.monotonic() + seconds
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return True
                if self._stop_requested():
                    return False
                self._stop_event.wait(min(1.0, remaining))
        self.sleep(seconds)
        return True

    # -- provider calls ------------------------------------------------------------
    def _call_provider(
        self, messages: List[Dict[str, str]]
    ) -> Optional[Tuple[object, Dict[str, object]]]:
        """Call the provider with retries; every attempt is budgeted first.

        Returns ``None`` when the run stopped for budget or pause reasons.
        Raises ``ProviderError`` for permanent failures.
        """
        input_bound = self._input_token_upper_bound(messages)
        retry = self.state["retry"]
        while True:
            if self._pause_if_requested():
                return None
            reason = self._budget_reason()
            if reason is None:
                reason, max_output_tokens = self._request_budget(input_bound)
            if reason:
                self._budget_stop(reason)
                return None
            reservation, ledger_reason = self._ledger_reserve(input_bound, int(max_output_tokens))  # type: ignore[arg-type]
            if ledger_reason:
                self._budget_stop(ledger_reason)
                return None
            started = time.monotonic()
            try:
                response = self.provider.complete(
                    messages,
                    temperature=0.1,
                    max_output_tokens=max_output_tokens,
                )
                text = getattr(response, "text", "")
                if not isinstance(text, str):
                    raise ProviderError("provider returned a non-text response", retryable=False)
            except ProviderError as exc:
                latency = time.monotonic() - started
                reported = any(
                    _int_value(getattr(exc, name, 0))
                    for name in ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens")
                )
                delta = None
                if reported:
                    delta = self._usage_delta(exc, messages, text="", latency=latency, estimate_output=False)
                    self._apply_usage(delta, failed=True)
                else:
                    usage = self.state["usage"]
                    usage["provider_calls"] = _int_value(usage.get("provider_calls", 0)) + 1
                    usage["failed_calls"] = _int_value(usage.get("failed_calls", 0)) + 1
                self._ledger_commit(reservation, delta, outcome="error")
                self._failure_delta = self._public_delta(delta)
                if not exc.retryable:
                    raise
                if retry.get("first_retry_at") is None:
                    retry["first_retry_at"] = self.clock()
                retry["consecutive_retries"] = _int_value(retry.get("consecutive_retries", 0)) + 1
                retry["total_retries"] = _int_value(retry.get("total_retries", 0)) + 1
                retry["last_error"] = str(exc)[:1000]
                consecutive = int(retry["consecutive_retries"])
                if (
                    self.config.max_retry_attempts is not None
                    and consecutive > self.config.max_retry_attempts
                ):
                    raise ProviderError(
                        f"retry limit exceeded after {self.config.max_retry_attempts} retries",
                        status_code=exc.status_code,
                        retryable=False,
                    ) from None
                exponential = self.config.retry_initial_seconds * (2 ** min(60, max(0, consecutive - 1)))
                wait_seconds = min(self.config.retry_max_seconds, exponential)
                if exc.retry_after_seconds is not None:
                    wait_seconds = max(wait_seconds, float(exc.retry_after_seconds))
                wait_seconds = min(wait_seconds, MAX_RETRY_WAIT_SECONDS)
                if self.config.max_retry_elapsed_seconds is not None:
                    elapsed = self.clock() - float(retry["first_retry_at"])
                    if elapsed + wait_seconds > self.config.max_retry_elapsed_seconds:
                        raise ProviderError(
                            "retry elapsed-time limit exceeded",
                            status_code=exc.status_code,
                            retryable=False,
                        ) from None
                self._failure_delta = None
                retry["next_retry_at"] = self.clock() + wait_seconds
                self._set_status("WAITING_RETRY")
                self._record_event(
                    "provider_retry",
                    observation={
                        "ok": False,
                        "status_code": exc.status_code,
                        "error": str(exc)[:1000],
                        "input_tokens": exc.input_tokens,
                        "output_tokens": exc.output_tokens,
                        "wait_seconds": wait_seconds,
                        "attempt": consecutive,
                    },
                    usage_delta=self._public_delta(delta),
                )
                self._maybe_budget_warning()
                if self._deadline is not None and self.clock() + wait_seconds > self._deadline:
                    self._set_status("PAUSED")
                    self._record_event(
                        "paused",
                        observation={
                            "ok": True,
                            "reason": "max_runtime_seconds reached during retry backoff",
                            "next_retry_at": retry["next_retry_at"],
                        },
                    )
                    self._save()
                    return None
                self._save()
                completed = self._sleep(wait_seconds)
                self._set_status("RUNNING")
                if completed:
                    retry["next_retry_at"] = None
                self._save()
                continue
            except BaseException:
                # Unknown outcome (interrupt or provider bug): charge the full reservation.
                if reservation is not None:
                    self._ledger_commit(
                        reservation,
                        None,
                        outcome="interrupted",
                        fallback_amount=self._worst_case(input_bound, int(max_output_tokens)),  # type: ignore[arg-type]
                    )
                raise
            latency = time.monotonic() - started
            delta = self._usage_delta(response, messages, text=text, latency=latency, estimate_output=True)
            self._apply_usage(delta, failed=False)
            self._ledger_commit(reservation, delta, outcome="ok")
            retry["consecutive_retries"] = 0
            retry["next_retry_at"] = None
            retry["first_retry_at"] = None
            retry["last_error"] = None
            return response, delta

    def _wait_for_scheduled_retry(self) -> bool:
        """Honor a persisted retry time; return False if the run paused instead."""
        retry = self.state["retry"]
        next_retry_at = retry.get("next_retry_at")
        if next_retry_at is None:
            if self.state.get("status") == "WAITING_RETRY":
                self._set_status("RUNNING")
                self._save()
            return True
        remaining = max(0.0, float(next_retry_at) - self.clock())
        if self._deadline is not None and self.clock() + remaining > self._deadline:
            self._set_status("PAUSED")
            self._record_event(
                "paused",
                observation={
                    "ok": True,
                    "reason": "max_runtime_seconds reached before the scheduled retry",
                    "next_retry_at": next_retry_at,
                },
            )
            self._save()
            return False
        if remaining and not self._sleep(remaining) and self._pause_if_requested():
            return False
        retry["next_retry_at"] = None
        self._set_status("RUNNING")
        self._save()
        return True

    # -- plan -------------------------------------------------------------------------
    @staticmethod
    def _validate_plan(tasks: object) -> List[Dict[str, object]]:
        if not isinstance(tasks, list) or not tasks:
            raise ActionValidationError("plan must contain at least one task")
        if len(tasks) > MAX_PLAN_TASKS:
            raise ActionValidationError(f"plan must contain at most {MAX_PLAN_TASKS} tasks")
        normalized: List[Dict[str, object]] = []
        ids = set()
        for task in tasks:
            if not isinstance(task, dict):
                raise ActionValidationError("each plan task must be an object")
            task_id = task.get("id")
            description = task.get("description")
            status = task.get("status")
            depends_on = task.get("depends_on", [])
            if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 100:
                raise ActionValidationError("each task requires a non-empty id of at most 100 characters")
            if task_id in ids:
                raise ActionValidationError(f"duplicate task id: {task_id}")
            if not isinstance(description, str) or not description.strip():
                raise ActionValidationError(f"task {task_id} requires a description")
            if len(description) > MAX_TASK_DESCRIPTION:
                raise ActionValidationError(
                    f"task {task_id} description exceeds {MAX_TASK_DESCRIPTION} characters"
                )
            if not isinstance(status, str) or status not in {"pending", "in_progress", "done", "blocked"}:
                raise ActionValidationError(f"task {task_id} has invalid status")
            if not isinstance(depends_on, list) or any(not isinstance(v, str) for v in depends_on):
                raise ActionValidationError(f"task {task_id} has invalid dependencies")
            ids.add(task_id)
            normalized.append(
                {
                    "id": task_id,
                    "description": description.strip(),
                    "status": status,
                    "depends_on": list(depends_on),
                }
            )
        for task in normalized:
            missing = [dep for dep in task["depends_on"] if dep not in ids]  # type: ignore[union-attr]
            if missing:
                raise ActionValidationError(f"task {task['id']} has missing dependencies: {missing}")
        graph = {str(task["id"]): list(task["depends_on"]) for task in normalized}  # type: ignore[arg-type]
        state: Dict[str, int] = {}
        for root in graph:
            if state.get(root) == 2:
                continue
            stack: List[Tuple[str, int]] = [(root, 0)]
            state[root] = 1
            while stack:
                node, index = stack.pop()
                children = graph[node]
                if index < len(children):
                    stack.append((node, index + 1))
                    child = children[index]
                    if state.get(child) == 1:
                        raise ActionValidationError("plan contains a dependency cycle")
                    if state.get(child) != 2:
                        state[child] = 1
                        stack.append((child, 0))
                else:
                    state[node] = 2
        statuses = {task["id"]: task["status"] for task in normalized}
        for task in normalized:
            if task["status"] not in {"in_progress", "done"}:
                continue
            unfinished = [
                dependency
                for dependency in task["depends_on"]  # type: ignore[union-attr]
                if statuses[dependency] != "done"
            ]
            if unfinished:
                raise ActionValidationError(
                    f"task {task['id']} has unfinished dependencies: {unfinished}"
                )
        return normalized

    def _validate_plan_update(self, plan: List[Dict[str, object]]) -> None:
        existing = {
            task["id"]: task for task in (self.state.get("plan") or []) if isinstance(task, dict)
        }
        if not existing:
            return
        proposed = {task["id"]: task for task in plan}
        removed = [task_id for task_id in existing if task_id not in proposed]
        if removed:
            raise ActionValidationError(
                f"plan update cannot remove committed tasks: {removed}"
            )
        for task_id, old_task in existing.items():
            new_task = proposed[task_id]
            if new_task["description"] != old_task.get("description"):
                raise ActionValidationError(
                    f"plan update cannot rewrite task {task_id} description"
                )
            if new_task["depends_on"] != old_task.get("depends_on"):
                raise ActionValidationError(
                    f"plan update cannot rewrite task {task_id} dependencies"
                )
            if old_task.get("status") == "done" and new_task["status"] != "done":
                raise ActionValidationError(
                    f"completed task {task_id} cannot return to {new_task['status']}"
                )

    def _require_plan(self) -> None:
        if not self.state.get("plan"):
            raise ActionValidationError("set_plan is required before mutating the workspace")

    # -- dispatch -----------------------------------------------------------------------
    def _parse(self, text: str) -> Dict[str, object]:
        action = parse_action(text, extra_actions=self.plugins.keys())
        name = str(action["action"])
        if name not in self.allowed_actions:
            raise ActionValidationError(
                f"action {name} is not allowed in this session; allowed actions: "
                + ", ".join(sorted(self.allowed_actions))
            )
        return action

    def _tool_record(self, name: str, entry: Dict[str, object]) -> None:
        if not isinstance(name, str) or not _RECORD_NAME.match(name) or name in _RESERVED_RECORD_NAMES:
            raise ValueError(f"invalid tool record name: {name!r}")
        if not isinstance(entry, dict):
            raise ValueError("tool records must be JSON objects")
        line = json.dumps(entry, ensure_ascii=True, separators=(",", ":"), default=str, allow_nan=False)
        self._ensure_lease()
        self.store.append_line(self.state_dir / f"{name}.jsonl", line + "\n")

    def _run_plugin(self, name: str, action: Dict[str, object]) -> Dict[str, object]:
        tool = self.plugins[name]
        if tool.requires_plan:
            self._require_plan()
        tool.validate(action)
        context = ToolContext(
            workspace_root=self.config.workspace_root,
            state_dir=str(self.state_dir),
            step=int(self.state.get("step", 0)),
            record=self._tool_record,
        )
        result = tool.run(action, context)
        try:
            json.dumps(result, allow_nan=True, default=None)
        except (TypeError, ValueError):
            raise ActionValidationError(f"tool {name} returned a result that is not JSON-serializable") from None
        return {"ok": True, "result": result}

    def _dispatch(self, action: Dict[str, object]) -> Dict[str, object]:
        name = str(action["action"])
        if name in self.plugins:
            return self._run_plugin(name, action)
        if name == "list_files":
            return {"ok": True, "result": self.tools.list_files(str(action.get("path") or "."))}
        if name == "read_file":
            requested = action.get("max_chars")
            limit = self.config.max_observation_chars
            if requested is not None:
                limit = min(max(1, int(requested)), limit)  # type: ignore[call-overload]
            return {"ok": True, "result": self.tools.read_file(str(action["path"]), max_chars=limit)}
        if name == "set_plan":
            plan = self._validate_plan(action["tasks"])
            self._validate_plan_update(plan)
            self.state["plan"] = plan
            return {"ok": True, "result": {"tasks": len(plan)}}
        if name == "remember":
            note = str(action["note"]).strip()
            if not note:
                raise ActionValidationError("note must not be empty")
            if len(note) > NOTE_MAX_CHARS:
                raise ActionValidationError(f"note must be at most {NOTE_MAX_CHARS} characters")
            notes = list(self.state.get("notes") or [])
            notes.append({"step": int(self.state.get("step", 0)), "note": note})
            evicted = notes[: max(0, len(notes) - self.config.notes_limit)]
            self.state["notes"] = notes[-self.config.notes_limit :]
            return {
                "ok": True,
                "result": {
                    "stored": True,
                    "notes": len(self.state["notes"]),
                    "notes_limit": self.config.notes_limit,
                    "evicted": [item.get("note") for item in evicted],
                },
            }
        if name == "request_human":
            question = str(action["question"]).strip()
            if not question:
                raise ActionValidationError("human question must not be empty")
            question = question[:HUMAN_ANSWER_MAX_CHARS]
            self.state["human_request"] = {"question": question, "requested_at": self._timestamp()}
            self._set_status("WAITING_HUMAN")
            return {"ok": True, "result": {"paused": True, "question": question}}

        self._require_plan()
        if name == "write_file":
            return {
                "ok": True,
                "result": self.tools.write_file(str(action["path"]), str(action["content"])),
            }
        if name == "edit_file":
            return {
                "ok": True,
                "result": self.tools.edit_file(
                    str(action["path"]),
                    old_text=str(action["old_text"]),
                    new_text=str(action["new_text"]),
                    expected_replacements=int(action.get("expected_replacements", 1)),  # type: ignore[call-overload]
                ),
            }
        if name == "delete_file":
            return {"ok": True, "result": self.tools.delete_file(str(action["path"]))}
        if name == "run_command":
            if not self.config.allow_host_commands:
                raise ActionValidationError("host command authorization is required")
            timeout = min(
                float(action.get("timeout_seconds", self.config.command_timeout_seconds)),  # type: ignore[arg-type]
                self.config.command_timeout_seconds,
            )
            result = self.tools.run_command(
                action["argv"],  # type: ignore[arg-type]
                cwd=str(action.get("cwd", ".")),
                timeout_seconds=timeout,
                max_output_chars=self.config.max_observation_chars,
            )
            return {"ok": result["returncode"] == 0 and not result["timed_out"], "result": result}
        if name == "set_verification":
            commands = action["commands"]
            if not commands:
                raise ActionValidationError("at least one verification command is required")
            normalized: List[List[str]] = []
            for command in commands:  # type: ignore[union-attr]
                if not isinstance(command, list) or not command or any(
                    not isinstance(value, str) for value in command
                ):
                    raise ActionValidationError("each verification command must be an argument array")
                normalized.append(self.tools._validate_command(command))
            self.state["verification_commands"] = normalized
            return {"ok": True, "result": {"commands": len(normalized)}}
        if name == "finish":
            return self._finish(action)
        raise ActionValidationError(f"unsupported action: {name}")

    def _finish(self, action: Dict[str, object]) -> Dict[str, object]:
        if not self.config.allow_host_commands:
            raise ActionValidationError("host command authorization is required for verification")
        incomplete = [
            task.get("id") for task in self.state["plan"] if isinstance(task, dict) and task.get("status") != "done"
        ]
        if incomplete:
            raise ActionValidationError(f"plan is incomplete: {incomplete}")
        summary = str(action["summary"]).strip()
        if not summary:
            raise ActionValidationError("finish summary must not be empty")
        sources = (
            ("required", list(self.state.get("required_verification_commands") or [])),
            ("automatic", self._automatic_commands()),
            ("model", list(self.state.get("verification_commands") or [])),
        )
        commands: List[Tuple[str, List[str]]] = []
        seen = set()
        for source, items in sources:
            for command in items:
                key = tuple(command)
                if key not in seen:
                    commands.append((source, list(command)))
                    seen.add(key)
        if not commands:
            raise ActionValidationError("verification commands are required before finish")
        timeout = self.config.verification_timeout_seconds or self.config.command_timeout_seconds
        verification_results = []
        for source, command in commands:
            with isolated_python_environment(self.tools._uid, self.tools._gid) as overrides:
                result = self.tools.run_command(
                    command,
                    timeout_seconds=timeout,
                    max_output_chars=self.config.max_observation_chars,
                    policy="operator" if source == "required" else "model",
                    extra_env=overrides,
                )
            result["source"] = source
            verification_results.append(result)
            if result["timed_out"] or result["returncode"] != 0:
                return {
                    "ok": False,
                    "error": "verification failed; repair the project before finishing",
                    "result": result,
                }
            if self.config.fail_on_zero_tests:
                reason = zero_tests_reason(
                    command, result["returncode"], str(result["stdout"]), str(result["stderr"])
                )
                if reason:
                    return {
                        "ok": False,
                        "error": (
                            f"verification ran zero tests ({reason}); add real tests or fix "
                            "test discovery before finishing"
                        ),
                        "result": result,
                    }
        usage = self.state["usage"]
        report_lines = [
            "# Sudarshan Completion Report",
            "",
            summary[:20_000],
            "",
            f"- Model: {self.config.model}",
            f"- Steps: {int(self.state['step'])}",
            f"- Input tokens: {usage['input_tokens']}",
            f"- Output tokens: {usage['output_tokens']}",
            f"- Cached input tokens: {usage.get('cached_input_tokens', 0)}",
            f"- Recorded cost (USD): {float(usage['cost_usd']):.6f}",
            "",
            "## Verification",
            "",
        ]
        for result in verification_results:
            report_lines.append(
                f"- PASS ({result['source']}): `{json.dumps(result['argv'], ensure_ascii=True)}` "
                f"({result['duration_seconds']}s)"
            )
        report_lines.append("")
        report = self.config.completion_report
        if report is not None:
            self.tools.write_file(report, "\n".join(report_lines), enforce_policy=False)
        self.state["completion"] = {
            "completed_at": self._timestamp(),
            "summary": summary[:20_000],
            "verification": verification_results,
        }
        self._set_status("COMPLETED")
        return {"ok": True, "result": {"completed": True, "report": report}}

    # -- step ------------------------------------------------------------------------------
    def _execute_step(self) -> None:
        messages = self._messages()
        outcome = self._call_provider(messages)
        if outcome is None:
            return
        response, delta = outcome
        public_delta = self._public_delta(delta)
        self.state["step"] = int(self.state["step"]) + 1
        budget_reason = self._budget_reason()
        if budget_reason:
            self._set_status("BUDGET_EXCEEDED", error=budget_reason)
            self._record_event(
                "model_action",
                observation={"ok": False, "error": f"action discarded: {budget_reason}"},
                usage_delta=public_delta,
            )
            self._maybe_budget_warning()
            self._record_event("budget_stop", observation={"ok": False, "error": budget_reason})
            self._save()
            return

        action = None
        error: Optional[str] = None
        try:
            action = self._parse(str(getattr(response, "text", "")))
        except ActionValidationError as exc:
            error = str(exc)[:2000]
        self.state["in_flight"] = {
            "step": self.state["step"],
            "started_at": self._timestamp(),
            "action": _bounded_action(action),
        }
        self._save()
        if error is not None:
            observation: Dict[str, object] = {"ok": False, "error": error}
        else:
            try:
                observation = self._dispatch(action)  # type: ignore[arg-type]
            except (KeyboardInterrupt, SystemExit, EngineLeaseLost):
                raise
            except (ActionValidationError, ToolPolicyError, ValueError, OSError) as exc:
                observation = {"ok": False, "error": str(exc)[:2000]}
            except Exception as exc:
                observation = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:2000]}
        self.state["in_flight"] = None
        self._record_event("model_action", action=action, observation=observation, usage_delta=public_delta)
        self._maybe_budget_warning()
        self._save()

    def _recover_in_flight(self) -> None:
        in_flight = self.state.get("in_flight")
        if not in_flight:
            return
        self.state["in_flight"] = None
        action = in_flight.get("action") if isinstance(in_flight, dict) else None
        self._record_event(
            "model_action",
            action=action if isinstance(action, dict) else None,
            observation={
                "ok": False,
                "error": "the engine stopped while this action was running; check its effect before repeating it",
                "interrupted": True,
            },
        )

    def _apply_limit_overrides(self) -> None:
        """A config limit that differs from the one seen at the last run is an operator override."""
        limits = self._limits()
        previous = self.state.get("config_limits")
        if not isinstance(previous, dict):
            previous = {}
        current = self._config_limits()
        for key, value in current.items():
            if key not in previous or previous.get(key) != value:
                limits[key] = value
        self.state["config_limits"] = current

    def _run_owned(
        self,
        *,
        max_new_steps: Optional[int] = None,
        max_runtime_seconds: Optional[float] = None,
    ) -> Dict[str, object]:
        if self.state.get("status") in TERMINAL_STATUSES:
            return self.state
        if self.state.get("status") == "WAITING_HUMAN":
            return self.state
        self._apply_limit_overrides()
        limits = self._limits()
        if limits.get("max_cost_usd") is not None and not self._has_pricing():
            raise ValueError("max_cost_usd requires pricing")
        retry = self.state["retry"]
        retry["first_retry_at"] = None
        retry["consecutive_retries"] = 0
        self._deadline = (
            self.clock() + float(max_runtime_seconds) if max_runtime_seconds is not None else None
        )
        self._failure_delta = None
        try:
            if self.config.command_user is not None:
                self.tools.chown_workspace()
            self._recover_in_flight()
            if not self._wait_for_scheduled_retry():
                return self.state
            if self.state.get("status") in {"READY", "PAUSED", "WAITING_RETRY"}:
                self._set_status("RUNNING")
            self._save()
            starting_step = int(self.state["step"])
            while self.state.get("status") == "RUNNING":
                if max_new_steps is not None and int(self.state["step"]) - starting_step >= max_new_steps:
                    break
                max_steps = int(limits.get("max_steps") or self.config.max_steps)  # type: ignore[arg-type]
                if int(self.state["step"]) >= max_steps:
                    self._set_status("MAX_STEPS", error=f"maximum step count reached: {max_steps}")
                    self._record_event(
                        "max_steps",
                        observation={"ok": False, "error": self.state["last_error"]},
                    )
                    self._save()
                    break
                self._execute_step()
        except ProviderError as exc:
            self._set_status("FAILED", error=str(exc)[:1000])
            self._record_event(
                "provider_failure",
                observation={
                    "ok": False,
                    "error": str(exc)[:1000],
                    "status_code": exc.status_code,
                },
                usage_delta=self._failure_delta,
            )
            self._failure_delta = None
            self._save()
        except KeyboardInterrupt:
            self._set_status("PAUSED")
            self._record_event("paused", observation={"ok": True, "reason": "keyboard interrupt"})
            self._save()
        except EngineLeaseLost:
            raise
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"[:1000]
            self._set_status("PAUSED", error=f"engine error: {message}")
            self._record_event(
                "paused", observation={"ok": False, "reason": "engine error", "error": message}
            )
            self._save()
        finally:
            self._deadline = None
        return self.state

    # -- public API ----------------------------------------------------------------------------
    def run(
        self,
        *,
        max_new_steps: Optional[int] = None,
        max_runtime_seconds: Optional[float] = None,
    ) -> Dict[str, object]:
        """Run while holding the single-writer lease for this workspace."""
        if max_new_steps is not None and (
            isinstance(max_new_steps, bool) or not isinstance(max_new_steps, int) or max_new_steps < 0
        ):
            raise ValueError("max_new_steps must be a non-negative integer")
        if max_runtime_seconds is not None and (
            not _finite_number(max_runtime_seconds) or max_runtime_seconds <= 0
        ):
            raise ValueError("max_runtime_seconds must be positive and finite")
        with self._workspace_lease():
            return self._run_owned(
                max_new_steps=max_new_steps, max_runtime_seconds=max_runtime_seconds
            )

    def provide_human_input(self, value: str) -> None:
        if not isinstance(value, str):
            raise ValueError("human input must be text")
        with self._workspace_lease():
            if self.state.get("status") != "WAITING_HUMAN":
                raise ValueError("engine is not waiting for human input")
            answer = value.strip()
            if not answer:
                raise ValueError("human input must not be empty")
            request = self.state.get("human_request") or {}
            question = str(request.get("question") or "")[:HUMAN_ANSWER_MAX_CHARS]
            answers = list(self.state.get("human_answers") or [])
            answers.append(
                {
                    "question": question,
                    "answer": answer[:HUMAN_ANSWER_MAX_CHARS],
                    "step": int(self.state.get("step", 0)),
                    "answered_at": self._timestamp(),
                }
            )
            self.state["human_answers"] = answers[-HUMAN_ANSWER_LIMIT:]
            self.state["human_request"] = None
            self._set_status("RUNNING")
            self._record_event(
                "human_input",
                observation={
                    "ok": True,
                    "question": question,
                    "input": answer[:HUMAN_ANSWER_MAX_CHARS],
                },
            )
            self._save()

    def reopen(
        self,
        *,
        max_steps: Optional[int] = None,
        max_cost_usd: Optional[float] = None,
        max_input_tokens: Optional[int] = None,
        max_output_tokens: Optional[int] = None,
        reason: str = "",
    ) -> None:
        """Move FAILED, BUDGET_EXCEEDED or MAX_STEPS back to READY with new limits.

        COMPLETED is final. Limits passed here replace the effective limits in
        ``state["limits"]`` and persist across later resumes.
        """
        if max_steps is not None and not _positive_int(max_steps):
            raise ValueError("max_steps must be a positive integer")
        if max_cost_usd is not None and (not _finite_number(max_cost_usd) or max_cost_usd < 0):
            raise ValueError("max_cost_usd must be non-negative")
        for value in (max_input_tokens, max_output_tokens):
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                raise ValueError("token ceilings must be non-negative integers")
        if max_cost_usd is not None and not self._has_pricing():
            raise ValueError("max_cost_usd requires pricing")
        if not isinstance(reason, str):
            raise ValueError("reason must be text")
        with self._workspace_lease():
            status = self.state.get("status")
            if status == "COMPLETED":
                raise ValueError("a COMPLETED build is final and cannot be reopened")
            if status not in REOPENABLE_STATUSES:
                raise ValueError(
                    f"only FAILED, BUDGET_EXCEEDED or MAX_STEPS builds can be reopened (status is {status})"
                )
            limits = self._limits()
            effective_steps = max_steps if max_steps is not None else int(limits.get("max_steps") or 0)  # type: ignore[arg-type]
            if status == "MAX_STEPS" and effective_steps <= int(self.state.get("step", 0)):
                raise ValueError(
                    f"reopening MAX_STEPS needs max_steps above the current step ({self.state.get('step')})"
                )
            for key, value in (
                ("max_steps", max_steps),
                ("max_cost_usd", max_cost_usd),
                ("max_input_tokens", max_input_tokens),
                ("max_output_tokens", max_output_tokens),
            ):
                if value is not None:
                    limits[key] = value
            retry = self.state["retry"]
            retry.update(
                {"consecutive_retries": 0, "next_retry_at": None, "first_retry_at": None, "last_error": None}
            )
            previous_error = self.state.get("last_error")
            self.state["last_error"] = None
            self._set_status("READY")
            self._record_event(
                "reopened",
                observation={
                    "ok": True,
                    "from": status,
                    "reason": reason.strip()[:500],
                    "previous_error": previous_error,
                    "limits": dict(limits),
                },
            )
            self._save()


__all__ = [
    "ActionValidationError",
    "AutonomousEngine",
    "CONTEXT_EVENT_KINDS",
    "ENGINE_SCHEMA_VERSION",
    "EngineBusyError",
    "EngineConfig",
    "EngineLeaseLost",
    "SUPPORTED_ACTIONS",
    "SYSTEM_PROMPT",
    "build_system_prompt",
    "parse_action",
]
