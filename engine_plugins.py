#!/usr/bin/env python3
"""Plug-in interfaces shared by the engine and optional tool connectors.

A tool plug-in adds one model action (for example ``search_web``) to an
``AutonomousEngine`` session. The engine validates the action name, calls
``validate`` and then ``run``, and turns the returned dictionary into an
``{"ok": True, "result": ...}`` observation. Exceptions become
``{"ok": False, "error": ...}`` observations.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, Protocol, runtime_checkable


@dataclass
class ToolContext:
    """Per-call context handed to a tool plug-in."""

    workspace_root: str
    state_dir: str
    step: int
    record: Callable[[str, Dict[str, object]], None]
    """Append one JSON object to ``<state_dir>/<name>.jsonl``."""


@runtime_checkable
class EngineTool(Protocol):
    """One model action provided by a connector."""

    name: str
    prompt_example: str
    requires_plan: bool

    def validate(self, action: Dict[str, object]) -> None:
        """Raise ``ValueError`` when the action arguments are invalid."""
        ...

    def run(self, action: Dict[str, object], ctx: ToolContext) -> Dict[str, object]:
        """Execute the action and return a JSON-serializable result."""
        ...


__all__ = ["EngineTool", "ToolContext"]
