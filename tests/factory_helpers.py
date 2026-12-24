"""Shared helpers for the factory tests (not collected as a test module)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Callable, Dict, List, Optional

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FIXTURES = os.path.join(REPO_ROOT, "tests", "fixtures", "factory")
for _path in (REPO_ROOT, FIXTURES):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from factory_controller import FactoryConfig, FactoryController  # noqa: E402
from factory_host import API_KEY_ENV_VAR  # noqa: E402
from providers import ModelResponse  # noqa: E402
from scripted_roles import Scenario, ScriptedProvider, write_scenario  # noqa: E402
from web_fixture import WebFixture  # noqa: E402

BRIDGE = os.path.join(FIXTURES, "scripted_bridge.py")
DIRECTIVE = ("Build citykit, a tiny Python library: haversine distance, a curated dataset of Iberian cities "
             "with cited sources, and a nearest-city lookup, each with unit tests.")
GIT = shutil.which("git")


PLAN = {"action": "set_plan", "tasks": [{"id": "T1", "description": "factory test", "status": "done", "depends_on": []}]}
FINISH = {"action": "finish", "summary": "done"}


class ListProvider:
    """Replays engine actions (the last one repeats) and records every request."""

    def __init__(self, actions, delay: float = 0.0, texts: bool = False) -> None:
        self.actions = list(actions)
        self.delay = delay
        self.texts = texts
        self.model = "m"
        self.requests: List[List[Dict[str, object]]] = []

    def complete(self, messages, *, temperature=0.1, max_output_tokens=None):
        self.requests.append(list(messages))
        time.sleep(self.delay)
        action = self.actions.pop(0) if len(self.actions) > 1 else self.actions[0]
        text = action if self.texts else json.dumps(action)
        return ModelResponse(text=text, input_tokens=10, output_tokens=5)


def worker_spec(workspace: str, agent_id: str, provider_spec: Dict[str, object], /,
                **overrides: object) -> Dict[str, object]:
    """A minimal valid factory_worker spec (schema_version 1); ``overrides`` replace any field."""
    value: Dict[str, object] = {
        "schema_version": 1, "role": "grunt", "agent_id": agent_id, "task_id": "T1", "workspace": workspace,
        "state_dir": f".sudarshan/agents/{agent_id}", "directive": "factory test", "role_prompt": "role: grunt",
        "pinned_context": [], "allowed_actions": ["set_plan", "run_command", "finish", "remember", "list_files",
                                                  "request_human"],
        "writable_globs": None, "tools": None, "limits": {"max_steps": 20}, "pricing": None, "ledger_path": None,
        "ledger_label": "test", "required_verification_commands": [[sys.executable, "-c", "print('verified')"]],
        "auto_verification": False, "allow_host_commands": True, "command_user": None, "pass_env": [],
        "secret_env_names": [API_KEY_ENV_VAR], "provider_spec": provider_spec, "api_key_env_var": None,
        "reasoning_effort": None, "engine_options": {"retry_initial_seconds": 0, "retry_max_seconds": 0,
                                                     "max_retry_attempts": 0},
        "single_turn": False,
    }
    value.update(overrides)
    return value


def wait_for(predicate: Callable[[], object], timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def temp_dir(testcase, prefix: str = "sudarshan-factory-") -> str:
    path = tempfile.mkdtemp(prefix=prefix)
    testcase.addCleanup(shutil.rmtree, path, True)
    return path


def git_env() -> Dict[str, str]:
    return {"GIT_AUTHOR_NAME": "Factory Test", "GIT_AUTHOR_EMAIL": "factory@example.invalid",
            "GIT_COMMITTER_NAME": "Factory Test", "GIT_COMMITTER_EMAIL": "factory@example.invalid"}


def scenario_config(web: WebFixture, root: str, **overrides: object) -> Dict[str, object]:
    config: Dict[str, object] = {
        "python": sys.executable,
        "origin": web.origin,
        "env_key": "CITYKIT_DEMO_MAPS_KEY",
        "pm_rejections": 1,
        "reviews": {"N1": ["REJECT", "GREEN_LIGHT"], "N2": ["REJECT", "REJECT", "REJECT", "GREEN_LIGHT"],
                    "N3": ["GREEN_LIGHT"]},
        "relay_node": "N1",
        "dawdle_steps": 8,
        "debate_rounds": 2,
        "ui_required": True,
        "services": False,
        "log": os.path.join(root, "script.log"),
    }
    config.update(overrides)
    return config


def provider_spec(scenario_path: str) -> Dict[str, object]:
    return {"kind": "command", "model": "scripted-model",
            "options": {"command": [sys.executable, BRIDGE, "--scenario", scenario_path], "timeout_seconds": 60}}


def factory_config(workspace: str, scenario_path: str, web: WebFixture, **overrides: object) -> FactoryConfig:
    values: Dict[str, object] = dict(
        workspace=workspace,
        directive=DIRECTIVE,
        provider_spec=provider_spec(scenario_path),
        allow_host_commands=True,
        frontend_only=True,
        worker_mode="thread",
        searxng_url=web.origin,
        enable_fetch=True,
        web_tool_options={"allow_private_networks": True, "min_interval_seconds": 0, "timeout_seconds": 10},
        max_role_steps={"grunt": 8},
        max_relays_per_task=2,
        observer_llm=True,
        e2e_commands=[[sys.executable, "-c",
                       "import citykit.nearest as n; assert n.nearest_city(38.7, -9.1) == 'Lisbon'"]],
        engine_options={"retry_initial_seconds": 0, "retry_max_seconds": 0, "max_retry_attempts": 0,
                        "command_timeout_seconds": 120},
        poll_interval_seconds=0.02,
        heartbeat_interval_seconds=0.5,
        stop_grace_seconds=15,
    )
    values.update(overrides)
    return FactoryConfig(**values)  # type: ignore[arg-type]


class FactoryFixture:
    """A workspace, a local web server, a scenario and a controller factory."""

    def __init__(self, testcase, **scenario_overrides: object) -> None:
        self.root = temp_dir(testcase)
        self.workspace = os.path.join(self.root, "workspace")
        os.makedirs(self.workspace)
        self.web = WebFixture()
        testcase.addCleanup(self.web.close)
        self.scenario_path = write_scenario(os.path.join(self.root, "scenario.json"),
                                            scenario_config(self.web, self.root, **scenario_overrides))
        self.scenario = Scenario(json.load(open(self.scenario_path, encoding="utf-8")))
        self.events: List[Dict[str, object]] = []
        previous = {key: os.environ.get(key) for key in git_env()}
        os.environ.update(git_env())

        def restore() -> None:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        testcase.addCleanup(restore)

    def config(self, **overrides: object) -> FactoryConfig:
        return factory_config(self.workspace, self.scenario_path, self.web, **overrides)

    def controller(self, config: Optional[FactoryConfig] = None, **kwargs: object) -> FactoryController:
        kwargs.setdefault("on_event", self.events.append)
        kwargs.setdefault("provider_factory", lambda spec: ScriptedProvider(self.scenario))
        return FactoryController(config or self.config(), **kwargs)  # type: ignore[arg-type]

    def path(self, *parts: str) -> str:
        return os.path.join(self.workspace, *parts)

    def read_json(self, *parts: str):
        with open(self.path(*parts), "r", encoding="utf-8") as handle:
            return json.load(handle)

    def factory_events(self) -> List[Dict[str, object]]:
        path = self.path(".sudarshan", "factory", "events.jsonl")
        with open(path, "r", encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([GIT, *args], cwd=self.workspace, capture_output=True, text=True, timeout=60)

    def script_log(self) -> str:
        try:
            with open(os.path.join(self.root, "script.log"), "r", encoding="utf-8") as handle:
                return handle.read()
        except OSError:
            return ""
