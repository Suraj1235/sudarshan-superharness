#!/usr/bin/env python3
"""Framework-neutral command bridge for Sudarshan hosts.

Every handler takes ``(host_root, raw_command)`` and returns a JSON-serializable
dict. Malformed commands raise ``ValueError``; runtime failures (for example a
failing ``taskmanager.py``) come back as ``{"status": "error", ...}``.

Command syntax::

    /taskmanager [--force] [--frontend-only] [--model MODEL | MODEL] DIRECTIVE
    /taskmanager abort
    /taskmanager --force
    !status
    !input FREE TEXT

The directive is kept as typed (apostrophes and quotes included); one pair of
quotes around the whole directive is removed. ``--frontend-only`` may appear
anywhere. ``--force`` counts only before the directive: alone it aborts the
running swarm, with a directive it aborts and then launches.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from platform_harness import TASKMANAGER_TIMEOUT_SECONDS, SudarshanHarness


LAUNCH_COMMANDS = frozenset({"/sudarshan", "/taskmanager", "sudarshan", "taskmanager"})
FRONTEND_ONLY_FLAG = "--frontend-only"
FORCE_FLAG = "--force"

_OPENAI_REASONING_MODEL = re.compile(r"^o[0-9][a-z0-9._-]*$")
# A family name counts as a model only when followed by a digit or a separator,
# so directives that start with "Command", "Gemini", or "Llama" stay directives.
_MODEL_FAMILY = re.compile(
    r"^(?:gpt|claude|gemini|gemma|llama|mistral|mixtral|codestral|deepseek|qwen|command|phi|kimi|grok|glm)"
    r"(?:[-._][a-z0-9]|[0-9])[a-z0-9._:-]*$"
)
_BEDROCK_MODEL = re.compile(r"^(?:global|us|eu|apac|jp|au|ca|us-gov)\.[a-z0-9-]+\.[a-z0-9][a-z0-9._:-]*$")
_PROVIDER_MODEL = re.compile(r"^[a-z0-9][a-z0-9._-]*(?:[/:][a-z0-9][a-z0-9._-]*)+$")
_INNER_APOSTROPHE = re.compile(r"(?<=\w)'(?=\w)")


def _looks_like_model(value: str) -> bool:
    lowered = value.strip().lower()
    if not lowered:
        return False
    if lowered == "default":
        return True
    if "://" in lowered:
        return False
    return bool(
        _OPENAI_REASONING_MODEL.match(lowered)
        or _MODEL_FAMILY.match(lowered)
        or _BEDROCK_MODEL.match(lowered)
        or _PROVIDER_MODEL.match(lowered)
    )


def _split_first(text: str) -> Tuple[str, str]:
    """Split off the first whitespace-delimited word; the remainder keeps its inner text as typed."""
    parts = text.strip().split(None, 1)
    if not parts:
        return "", ""
    return parts[0], (parts[1] if len(parts) > 1 else "")


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        quote = value[0]
        inner = value[1:-1]
        remaining = _INNER_APOSTROPHE.sub("", inner) if quote == "'" else inner
        if quote not in remaining:
            return inner.strip()
    return value


def _pop_flag_anywhere(text: str, flag: str) -> Tuple[str, bool]:
    pattern = re.compile(r"(?:^|\s)" + re.escape(flag) + r"(?=\s|$)")
    if not pattern.search(text):
        return text, False
    return pattern.sub("", text).strip(), True


def parse_command(raw_command: str, commands: Iterable[str] = LAUNCH_COMMANDS) -> Dict[str, Any]:
    """Parse a launch or override command without shlex.

    Returns ``{"command", "action", "model", "directive", "frontend_only", "force"}``
    where action is ``"launch"``, ``"abort"``, or ``"restart"`` (abort, then launch).
    """
    if not isinstance(raw_command, str):
        raise ValueError("Command must be a string")
    allowed = set(commands)
    command, rest = _split_first(raw_command)
    if command not in allowed:
        raise ValueError("Command must start with " + " or ".join(sorted(allowed)))

    rest, frontend_only = _pop_flag_anywhere(rest, FRONTEND_ONLY_FLAG)
    force = False
    head, tail = _split_first(rest)
    while head == FORCE_FLAG:
        force = True
        rest = tail
        head, tail = _split_first(rest)

    model = "default"
    model_given = False
    if head in ("--model", "-m"):
        value, tail = _split_first(tail)
        value = _unquote(value)
        if not value or value.startswith("-"):
            raise ValueError("--model requires a model and directive")
        model, rest, model_given = value, tail, True
    elif head.startswith("--model="):
        value = _unquote(head.split("=", 1)[1])
        if not value:
            raise ValueError("--model requires a model and directive")
        model, rest, model_given = value, tail, True
    elif head and tail.strip() and _looks_like_model(_unquote(head)):
        model, rest = _unquote(head), tail

    directive = _unquote(rest)
    if directive.lower() == "abort":
        action = "abort"
    elif force:
        action = "restart" if directive else "abort"
    else:
        action = "launch"
    if action == "launch" and not directive:
        raise ValueError("--model requires a model and directive" if model_given else "Directive is required")
    return {
        "command": command,
        "action": action,
        "model": model,
        "directive": directive if action != "abort" else "",
        "frontend_only": frontend_only,
        "force": force,
    }


def parse_launch_command(raw_command: str) -> Dict[str, str]:
    """Backward-compatible ``{"model", "directive"}`` view of :func:`parse_command`."""
    parsed = parse_command(raw_command)
    return {"model": parsed["model"], "directive": parsed["directive"] or "abort"}


def _expect_command(raw_command: str, expected: str) -> str:
    if not isinstance(raw_command, str):
        raise ValueError(f"Command must start with {expected}")
    command, rest = _split_first(raw_command)
    if command != expected:
        raise ValueError(f"Command must start with {expected}")
    return rest


def parse_input_command(raw_command: str) -> str:
    """Return everything after ``!input`` and the first whitespace, as typed."""
    text = _expect_command(raw_command, "!input").strip()
    if not text:
        raise ValueError("!input requires data")
    return text


def parse_status_command(raw_command: str) -> None:
    """Validate a ``!status`` command (any trailing text is ignored)."""
    _expect_command(raw_command, "!status")


def run_launch_command(
    harness: SudarshanHarness,
    parsed: Dict[str, Any],
    *,
    platform: str = "generic",
    timeout_seconds: float = TASKMANAGER_TIMEOUT_SECONDS,
    convert_spawn_request: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Execute a parsed launch, abort, or restart command through ``taskmanager.py``."""
    context = {"command": parsed["command"], "workspace_root": harness.workspace_root}
    if parsed["action"] in ("abort", "restart"):
        aborted = harness.abort(timeout_seconds=timeout_seconds)
        if aborted["status"] != "aborted" or parsed["action"] == "abort":
            return {**aborted, **context}
    result = harness.launch(
        parsed["directive"],
        parsed["model"],
        platform=platform,
        frontend_only=parsed["frontend_only"],
        timeout_seconds=timeout_seconds,
    )
    response = {**result, **context}
    if result["status"] == "ok" and convert_spawn_request is not None:
        response["spawn_request"] = convert_spawn_request(result["spawn_request"])
    if parsed["action"] == "restart":
        response["aborted_previous"] = True
    return response


def handle_launch(
    host_root: str,
    raw_command: str,
    *,
    taskmanager_path: Optional[str] = None,
    timeout_seconds: float = TASKMANAGER_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    parsed = parse_command(raw_command)
    harness = SudarshanHarness(host_root, taskmanager_path=taskmanager_path)
    return run_launch_command(harness, parsed, platform="generic", timeout_seconds=timeout_seconds)


def handle_status(host_root: str, raw_command: Optional[str] = None) -> Dict[str, Any]:
    if raw_command is not None:
        parse_status_command(raw_command)
    return SudarshanHarness(host_root).read_live_status()


def handle_input(host_root: str, raw_command: str) -> Dict[str, Any]:
    text = parse_input_command(raw_command)
    return SudarshanHarness(host_root).append_human_input(text)
