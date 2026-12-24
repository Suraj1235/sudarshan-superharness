#!/usr/bin/env python3
"""Router bridge for Sudarshan command hooks inside a patched OpenClaw agent.

The installer registers these handlers in ``agent_config.json``. A host calls
each one as ``handler(agent_root, raw_command)``. Parsing is shared with
``generic_router_bridge``; see that module for the command syntax.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from generic_router_bridge import (
    parse_command,
    parse_input_command,
    parse_status_command,
    run_launch_command,
)
from openclaw_adapter import OpenClawAdapter
from platform_harness import TASKMANAGER_TIMEOUT_SECONDS


TASKMANAGER_COMMANDS = frozenset({"/taskmanager"})


def parse_taskmanager_command(raw_command: str) -> Dict[str, str]:
    parsed = parse_command(raw_command, commands=TASKMANAGER_COMMANDS)
    return {"model": parsed["model"], "directive": parsed["directive"] or "abort"}


def handle_taskmanager(
    agent_root: str,
    raw_command: str,
    *,
    taskmanager_path: Optional[str] = None,
    timeout_seconds: float = TASKMANAGER_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Run ``taskmanager.py --init`` (or ``--abort``) and return the OpenClaw spawn request."""
    parsed = parse_command(raw_command, commands=TASKMANAGER_COMMANDS)
    adapter = OpenClawAdapter(agent_root, taskmanager_path=taskmanager_path)
    return run_launch_command(
        adapter.harness,
        parsed,
        platform="openclaw",
        timeout_seconds=timeout_seconds,
        convert_spawn_request=adapter.convert_spawn_request,
    )


def handle_status(agent_root: str, raw_command: Optional[str] = None) -> Dict[str, Any]:
    if raw_command is not None:
        parse_status_command(raw_command)
    return OpenClawAdapter(agent_root).read_live_status()


def handle_input(agent_root: str, raw_command: str) -> Dict[str, Any]:
    text = parse_input_command(raw_command)
    return OpenClawAdapter(agent_root).append_human_input(text)
