#!/usr/bin/env python3
"""Helpers for interacting with a patched OpenClaw agent install."""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

from platform_harness import SudarshanHarness, resolve_under_root, signal_handler, signal_name


class OpenClawAdapter:
    def __init__(self, agent_root: str, *, taskmanager_path: Optional[str] = None):
        self.agent_root = os.path.abspath(agent_root)
        self.config_path = os.path.join(self.agent_root, "agent_config.json")
        if not os.path.exists(self.config_path):
            raise FileNotFoundError(f"Missing agent_config.json under {self.agent_root}")
        self.config = self._read_json(self.config_path)
        sudarshan = self.config.get("sudarshan") or {}
        if not isinstance(sudarshan, dict):
            raise ValueError("agent_config.json 'sudarshan' must be an object")
        self.install_root = resolve_under_root(self.agent_root, sudarshan.get("install_root", "sudarshan"), "install_root")
        protocol_root = self.install_root if os.path.isfile(os.path.join(self.install_root, "SUDARSHAN.md")) else None
        self.harness = SudarshanHarness(
            self.agent_root,
            workspace_subdir=sudarshan.get("workspace_root", "workspace"),
            protocol_root=protocol_root,
            taskmanager_path=taskmanager_path,
        )
        self.workspace_root = self.harness.workspace_root
        self.live_status_path = self.harness.live_status_path
        self.human_input_path = self.harness.human_input_path

    @staticmethod
    def _read_json(path: str) -> Dict[str, Any]:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError(f"{os.path.basename(path)} must contain a JSON object")
        return data

    def denied_tools(self) -> List[str]:
        policy = self.config.get("tool_policy_defaults") or {}
        deny = policy.get("deny") if isinstance(policy, dict) else None
        return [item for item in deny if isinstance(item, str)] if isinstance(deny, list) else []

    def convert_spawn_request(self, neutral: Dict[str, Any]) -> Dict[str, Any]:
        """Translate the neutral envelope into the OpenClaw spawn_subagent shape."""
        deny = list(neutral["tool_policy"]["deny"])
        for tool in self.denied_tools():
            if tool not in deny:
                deny.append(tool)
        return {
            "task": neutral["task"],
            "model": neutral["model"],
            "thinking": neutral["runtime"]["reasoning"],
            "timeoutSeconds": neutral["runtime"]["timeout_seconds"],
            "toolPolicy": {**neutral["tool_policy"], "deny": deny},
            "contextSharing": neutral["context"]["sharing"],
            "workspace_root": neutral["context"]["workspace_root"],
            "read_first": list(neutral["context"]["read_first"]),
        }

    def build_spawn_request(
        self,
        task: str,
        model: str,
        thinking: str = "max",
        timeout_seconds: int = 3600,
        context_sharing: str = "none",
    ) -> Dict[str, Any]:
        neutral = self.harness.build_spawn_request(
            task=task,
            model=model,
            platform="openclaw",
            reasoning=thinking,
            timeout_seconds=timeout_seconds,
            context_sharing=context_sharing,
            denied_tools=self.denied_tools(),
        )
        return self.convert_spawn_request(neutral)

    def intercept_action(self, signal: str) -> Optional[str]:
        """Handler for ``"[SYSTEM: <NAME>]"`` or ``"NAME"``: agent config first, then the signal registry."""
        name = signal_name(signal)
        if not name:
            return None
        intercepts = self.config.get("system_intercepts") or {}
        if isinstance(intercepts, dict):
            configured = intercepts.get(f"[SYSTEM: {name}]")
            if isinstance(configured, str) and configured:
                return configured
        return signal_handler(name)

    def command_handler(self, command_name: str) -> Optional[Dict[str, Any]]:
        commands = self.config.get("commands") or {}
        return commands.get(command_name) if isinstance(commands, dict) else None

    def read_live_status(self) -> Dict[str, Any]:
        return self.harness.read_live_status()

    def write_live_status(self, payload: Dict[str, Any]) -> None:
        self.harness.write_live_status(payload)

    def append_human_input(self, text: str) -> Dict[str, Any]:
        return self.harness.append_human_input(text)

    def write_human_input(self, content: str) -> Dict[str, Any]:
        return self.harness.append_human_input(content)
