#!/usr/bin/env python3
"""One factory role session: ``python -m factory_worker --spec FILE``.

The controller writes a secret-free JSON spec per agent. The worker builds
the provider, runs one ``AutonomousEngine`` session (or one single-turn call
for the Judge Probe), writes ``<state_dir>/worker_result.json`` and exits with
a status code. A relaunch with the same spec resumes the engine state in
``state_dir`` because the engine is durable.

Spec schema (``schema_version`` 1)::

    {
      "schema_version": 1,
      "role": "grunt", "agent_id": "a7_ab12cd34", "task_id": "N3",
      "workspace": "/abs/workspace",
      "state_dir": ".sudarshan/agents/a7_ab12cd34",      # relative to workspace, or absolute
      "directive": "task text (stable for the agent: the engine checks its hash)",
      "role_prompt": "persona + skill + output contract",
      "pinned_context": [["title", "text"], ...],
      "allowed_actions": ["list_files", ...] | null,
      "writable_globs": ["src/*.py"] | null,
      "tools": {"searxng_url": null, "enable_fetch": true, "max_queries": 40, "max_fetches": 200,
                "allow_private_networks": false, "respect_robots": true,
                "min_interval_seconds": 2.0, "timeout_seconds": 20.0} | null,
      "limits": {"max_steps": 60, "max_cost_usd": 1.5, "max_input_tokens": null,
                 "max_output_tokens": null, "max_output_tokens_per_call": 8192,
                 "max_runtime_seconds": null},
      "pricing": {"input_per_million": "4", ...} | null,           # pricing.Pricing.to_dict()
      "ledger_path": "/abs/ledger.json" | null,
      "ledger_label": "factory:<phase>:<role>:<agent_id>",
      "required_verification_commands": [[...], ...],
      "auto_verification": false,
      "allow_host_commands": true,
      "command_user": null, "pass_env": [], "secret_env_names": ["SUDARSHAN_FACTORY_API_KEY"],
      "provider_spec": {"kind": "bedrock", "model": "...", "api_key_env": "...", "base_url": null,
                        "region": "us-east-1", "options": {...}},
      "api_key_env_var": "SUDARSHAN_FACTORY_API_KEY" | null,
      "reasoning_effort": "high" | null,
      "engine_options": {"command_timeout_seconds": 300, ...},       # whitelisted EngineConfig fields
      "human_input": "answer text" | null,      # delivered when the engine waits for a human
      "reopen": {"max_steps": 80, "max_cost_usd": 2.0, "reason": "..."} | null,
      "single_turn": false, "output_schema": {...} | null, "output_path": "enterprise_state/X.json" | null
    }

The API key never appears in the spec. In subprocess mode it arrives in the
environment variable named by ``api_key_env_var``; the worker removes that
variable from its own environment right after reading it, and the engine's
``secret_env_names`` plus the command environment allowlist keep it away from
model commands. It is never written to the spec, the log, or state.

``worker_result.json``: ``{schema_version, agent_id, role, task_id, status,
exit_code, steps, usage, error, human_request, summary, notes, plan,
finished_at}``.

Exit codes: 0 completed, 3 budget exceeded, 4 max steps, 5 waiting for a
human, 6 failed, 7 paused.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from factory_signals import neutralize


SPEC_SCHEMA_VERSION = 1
RESULT_FILE = "worker_result.json"
EXIT_CODES = {
    "COMPLETED": 0,
    "BUDGET_EXCEEDED": 3,
    "MAX_STEPS": 4,
    "WAITING_HUMAN": 5,
    "FAILED": 6,
    "PAUSED": 7,
}
STATUS_FOR_EXIT = {code: status for status, code in EXIT_CODES.items()}
ENGINE_OPTION_KEYS = frozenset(
    {
        "command_timeout_seconds",
        "retry_initial_seconds",
        "retry_max_seconds",
        "max_retry_attempts",
        "max_retry_elapsed_seconds",
        "recent_event_limit",
        "max_observation_chars",
        "max_prompt_chars",
        "notes_limit",
        "verification_timeout_seconds",
        "run_lock_timeout_seconds",
        "fail_on_zero_tests",
    }
)
TOOL_OPTION_KEYS = frozenset(
    {
        "searxng_url",
        "enable_fetch",
        "max_queries",
        "max_fetches",
        "allow_private_networks",
        "respect_robots",
        "min_interval_seconds",
        "timeout_seconds",
    }
)
LIMIT_KEYS = frozenset(
    {
        "max_steps",
        "max_cost_usd",
        "max_input_tokens",
        "max_output_tokens",
        "max_output_tokens_per_call",
        "max_runtime_seconds",
    }
)
_AGENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SECRET_KEYS = re.compile(r"(?i)^(api_?key|key|secret|token|password|passwd|authorization|credentials?)$")


class SpecError(ValueError):
    """The worker spec is invalid."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json_atomic(path: str, data: Mapping[str, object]) -> None:
    from run_lease import write_json_atomic

    write_json_atomic(path, dict(data))


# ---------------------------------------------------------------------------
# spec


def find_secret_keys(value: object, path: str = "spec") -> List[str]:
    """Paths of keys that look like they hold a secret value (names ending in _env are fine)."""
    found: List[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key)
            if _SECRET_KEYS.match(name) and item not in (None, "", [], {}):
                found.append(f"{path}.{name}")
            found.extend(find_secret_keys(item, f"{path}.{name}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(find_secret_keys(item, f"{path}[{index}]"))
    return found


def validate_spec(spec: object) -> Dict[str, object]:
    """Return a normalized copy of ``spec`` or raise ``SpecError``."""
    if not isinstance(spec, dict):
        raise SpecError("the worker spec must be a JSON object")
    if spec.get("schema_version") != SPEC_SCHEMA_VERSION:
        raise SpecError(f"unsupported worker spec schema_version {spec.get('schema_version')!r}")
    for key in ("role", "agent_id", "workspace", "state_dir", "directive"):
        if not isinstance(spec.get(key), str) or not str(spec[key]).strip():
            raise SpecError(f"spec.{key} must be a non-empty string")
    if not _AGENT_ID.match(spec["agent_id"]):
        raise SpecError("spec.agent_id must be a short identifier")
    if not os.path.isabs(spec["workspace"]):
        raise SpecError("spec.workspace must be an absolute path")
    secrets = find_secret_keys(spec)
    if secrets:
        raise SpecError("the worker spec must not carry secrets: " + ", ".join(secrets[:5]))
    provider_spec = spec.get("provider_spec")
    if not isinstance(provider_spec, dict) or not isinstance(provider_spec.get("model"), str):
        raise SpecError("spec.provider_spec must be an object with a model")
    env_var = spec.get("api_key_env_var")
    if env_var is not None and (not isinstance(env_var, str) or not _ENV_NAME.match(env_var)):
        raise SpecError("spec.api_key_env_var must be an environment variable name")
    pinned = spec.get("pinned_context") or []
    if not isinstance(pinned, list) or any(
        not isinstance(item, (list, tuple)) or len(item) != 2 or not all(isinstance(part, str) for part in item)
        for item in pinned
    ):
        raise SpecError("spec.pinned_context must be a list of [title, text] pairs")
    for key, allowed in (("limits", LIMIT_KEYS), ("tools", TOOL_OPTION_KEYS), ("engine_options", ENGINE_OPTION_KEYS)):
        value = spec.get(key)
        if value is None:
            continue
        if not isinstance(value, dict):
            raise SpecError(f"spec.{key} must be an object")
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise SpecError(f"spec.{key} has unknown key(s): {', '.join(unknown)}")
    commands = spec.get("required_verification_commands") or []
    if not isinstance(commands, list) or any(
        not isinstance(command, list) or not command or not all(isinstance(item, str) and item for item in command)
        for command in commands
    ):
        raise SpecError("spec.required_verification_commands must be argument arrays")
    if spec.get("single_turn"):
        if not isinstance(spec.get("output_path"), str) or not spec["output_path"].strip():
            raise SpecError("a single-turn spec needs output_path")
        if not isinstance(spec.get("output_schema"), dict):
            raise SpecError("a single-turn spec needs output_schema")
    normalized = dict(spec)
    normalized["pinned_context"] = [[str(a), str(b)] for a, b in pinned]
    return normalized


def state_dir_path(spec: Mapping[str, object]) -> str:
    workspace = os.path.abspath(str(spec["workspace"]))
    return os.path.abspath(os.path.join(workspace, str(spec["state_dir"])))


def load_spec(path: str) -> Dict[str, object]:
    with open(path, "r", encoding="utf-8") as handle:
        return validate_spec(json.load(handle))


# ---------------------------------------------------------------------------
# provider


def _supports(kind_or_preset: str, option: str) -> bool:
    import providers

    try:
        kind = providers.resolve_preset(kind_or_preset).kind
    except ValueError:
        return False
    options = getattr(providers, "_KIND_OPTIONS", {}).get(kind)
    if options is None:
        return option in {"reasoning_effort", "service_tier"} and kind in ("openai-compatible", "bedrock")
    return option in options


def provider_from_spec(
    provider_spec: Mapping[str, object],
    *,
    api_key: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    environ: Mapping[str, str] = os.environ,
):
    """Build a provider from a secret-free provider spec (the ``cli_common`` shape).

    ``options.extra_header_envs`` maps header names to environment variable
    names; their values are read here and never stored.
    """
    import providers

    kind = str(provider_spec.get("kind") or provider_spec.get("preset") or "").strip()
    model = str(provider_spec.get("model") or "").strip()
    if not kind or not model:
        raise ValueError("provider_spec needs kind and model")
    options = dict(provider_spec.get("options") or {}) if isinstance(provider_spec.get("options"), dict) else {}
    header_envs = options.pop("extra_header_envs", None)
    if isinstance(header_envs, dict) and header_envs:
        headers = dict(options.get("extra_headers") or {})
        for header, variable in header_envs.items():
            value = environ.get(str(variable))
            if value:
                headers[str(header)] = value
        if headers:
            options["extra_headers"] = headers
    if reasoning_effort and _supports(kind, "reasoning_effort"):
        options["reasoning_effort"] = reasoning_effort
    try:
        if providers.resolve_preset(kind).kind == "command":
            api_key = None  # bridges authenticate themselves; build_provider rejects a key here
    except ValueError:
        pass
    return providers.build_provider(
        kind,
        model=model,
        api_key=api_key or None,
        base_url=provider_spec.get("base_url") or None,  # type: ignore[arg-type]
        region=provider_spec.get("region") or None,  # type: ignore[arg-type]
        **options,
    )


def secret_env_names(provider_spec: Mapping[str, object], api_key_env_var: Optional[str] = None) -> List[str]:
    """Environment names that may hold provider secrets (hidden from model commands)."""
    import providers

    names = []
    for candidate in (api_key_env_var, provider_spec.get("api_key_env")):
        if isinstance(candidate, str) and _ENV_NAME.match(candidate):
            names.append(candidate)
    try:
        preset = providers.resolve_preset(str(provider_spec.get("kind") or ""))
        if preset.api_key_env:
            names.append(preset.api_key_env)
    except ValueError:
        pass
    options = provider_spec.get("options") if isinstance(provider_spec.get("options"), dict) else {}
    header_envs = options.get("extra_header_envs") if isinstance(options, dict) else None
    if isinstance(header_envs, dict):
        names.extend(str(value) for value in header_envs.values() if _ENV_NAME.match(str(value)))
    names.extend(["AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_BEARER_TOKEN_BEDROCK"])
    unique: List[str] = []
    for name in names:
        if name not in unique:
            unique.append(name)
    return unique


# ---------------------------------------------------------------------------
# running


class _Log:
    """Sanitized line output; only ``signal`` may print a ``[SYSTEM: ...]`` marker."""

    def __init__(self, sink: Callable[[str], None], agent_id: str) -> None:
        self._sink = sink
        self._agent = agent_id
        self._lock = threading.Lock()
        self._signals: set = set()

    def line(self, text: str) -> None:
        clean = neutralize(" ".join(str(text).split()))[:2000]
        with self._lock:
            try:
                self._sink(f"[agent {self._agent}] {clean}")
            except Exception:
                pass

    def signal(self, name: str, detail: str, *, once: bool = True) -> None:
        if once and name in self._signals:
            return
        self._signals.add(name)
        clean = neutralize(" ".join(str(detail).split()))[:500]
        with self._lock:
            try:
                self._sink(f"[SYSTEM: {name}] agent {self._agent}: {clean}")
            except Exception:
                pass


def _describe_action(event: Mapping[str, object]) -> str:
    action = event.get("action") if isinstance(event.get("action"), dict) else {}
    observation = event.get("observation") if isinstance(event.get("observation"), dict) else {}
    name = str(action.get("action") or "?")
    target = action.get("path") or action.get("url") or action.get("query")
    if name == "run_command" and isinstance(action.get("argv"), list):
        target = " ".join(str(item) for item in action["argv"][:6])
    result = "ok" if observation.get("ok") else f"error: {str(observation.get('error') or '')[:200]}"
    return f"step {event.get('step')} {name} {str(target or '')[:160]} {result}".strip()


def _event_logger(log: _Log, role: str) -> Callable[[Dict[str, object]], None]:
    def handle(event: Dict[str, object]) -> None:
        kind = event.get("kind")
        if kind == "status":
            log.line(f"status {event.get('from')} -> {event.get('to')}")
            return
        if kind == "model_action":
            log.line(_describe_action(event))
            action = event.get("action") if isinstance(event.get("action"), dict) else {}
            observation = event.get("observation") if isinstance(event.get("observation"), dict) else {}
            if action.get("action") == "search_web" and not observation.get("ok"):
                error = str(observation.get("error") or "")
                lowered = error.lower()
                if "limit reached" in lowered:
                    log.signal("PHASE_0_SEARCH_LIMIT_HIT", "search budget used up")
                elif "unreachable" in lowered:
                    log.signal("SEARXNG_OFFLINE", error[:300])
                elif "timed out" in lowered or "timeout" in lowered:
                    log.signal("SEARXNG_TIMEOUT", error[:300])
            return
        if kind == "budget_warning":
            observation = event.get("observation") if isinstance(event.get("observation"), dict) else {}
            log.signal(
                "BUDGET_WARNING",
                f"{role} used {observation.get('fraction')} of its ${observation.get('max_cost_usd')} allocation",
            )
            return
        if kind in ("provider_retry", "provider_failure", "budget_stop", "max_steps", "paused", "stop_requested"):
            observation = event.get("observation") if isinstance(event.get("observation"), dict) else {}
            log.line(f"{kind}: {str(observation.get('error') or observation.get('reason') or '')[:300]}")

    return handle


def _engine_config(spec: Mapping[str, object], tools: Mapping[str, object]):
    from autonomous_engine import SUPPORTED_ACTIONS, EngineConfig
    from pricing import Pricing

    limits = dict(spec.get("limits") or {})
    options = dict(spec.get("engine_options") or {})
    pricing = Pricing.from_dict(spec["pricing"]) if isinstance(spec.get("pricing"), dict) else None  # type: ignore[arg-type]
    allowed = spec.get("allowed_actions")
    if isinstance(allowed, list):
        allowed = tuple(name for name in allowed if name in SUPPORTED_ACTIONS or name in tools)
        if not allowed:
            raise SpecError("spec.allowed_actions leaves no available action")
    globs = spec.get("writable_globs")
    kwargs: Dict[str, object] = {
        "workspace_root": str(spec["workspace"]),
        "directive": str(spec["directive"]),
        "model": str(spec["provider_spec"]["model"]),  # type: ignore[index]
        "max_steps": int(limits.get("max_steps") or 60),
        "max_cost_usd": limits.get("max_cost_usd"),
        "max_input_tokens": limits.get("max_input_tokens"),
        "max_output_tokens": limits.get("max_output_tokens"),
        "max_output_tokens_per_call": int(limits.get("max_output_tokens_per_call") or 8192),
        "allow_host_commands": bool(spec.get("allow_host_commands", True)),
        "required_verification_commands": [list(c) for c in spec.get("required_verification_commands") or []],
        "auto_verification": bool(spec.get("auto_verification", False)),
        "state_dir": str(spec["state_dir"]),
        "role_prompt": str(spec.get("role_prompt") or ""),
        "allowed_actions": allowed,
        "writable_globs": tuple(globs) if isinstance(globs, list) and globs else None,
        "pinned_context": tuple((a, b) for a, b in spec.get("pinned_context") or []),
        "pricing": pricing,
        "ledger_path": spec.get("ledger_path") or None,
        "ledger_label": str(spec.get("ledger_label") or "")[:200],
        "command_user": spec.get("command_user") or None,
        "pass_env": tuple(spec.get("pass_env") or ()),
        "secret_env_names": tuple(spec.get("secret_env_names") or ()),
        "legacy_projection": False,
        "completion_report": None,
    }
    if pricing is None and kwargs["max_cost_usd"] is not None:
        kwargs["max_cost_usd"] = None
    for key, value in options.items():
        if key in ENGINE_OPTION_KEYS and value is not None:
            kwargs[key] = value
    return EngineConfig(**kwargs)  # type: ignore[arg-type]


def _web_tools(spec: Mapping[str, object]) -> Dict[str, object]:
    tools_spec = spec.get("tools")
    if not isinstance(tools_spec, dict):
        return {}
    from web_tools import build_web_tools

    options = {
        key: value
        for key, value in tools_spec.items()
        if key in TOOL_OPTION_KEYS - {"searxng_url", "enable_fetch"} and value is not None
    }
    if not tools_spec.get("searxng_url"):
        options.pop("max_queries", None)
        options.pop("min_interval_seconds", None)
    if not tools_spec.get("enable_fetch", True):
        for key in ("max_fetches", "allow_private_networks", "respect_robots"):
            options.pop(key, None)
    return dict(build_web_tools(tools_spec.get("searxng_url") or None, bool(tools_spec.get("enable_fetch", True)), **options))


def _result(spec: Mapping[str, object], status: str, **fields: object) -> Dict[str, object]:
    result: Dict[str, object] = {
        "schema_version": 1,
        "agent_id": spec.get("agent_id"),
        "role": spec.get("role"),
        "task_id": spec.get("task_id"),
        "status": status,
        "exit_code": EXIT_CODES.get(status, 6),
        "steps": 0,
        "usage": {},
        "error": None,
        "human_request": None,
        "summary": None,
        "notes": [],
        "plan": [],
        "finished_at": _utc_now(),
    }
    result.update(fields)
    return result


def _engine_result(spec: Mapping[str, object], state: Mapping[str, object]) -> Dict[str, object]:
    status = str(state.get("status") or "FAILED")
    if status not in EXIT_CODES:
        status = "PAUSED" if status in ("READY", "RUNNING", "WAITING_RETRY") else "FAILED"
    completion = state.get("completion") if isinstance(state.get("completion"), dict) else {}
    plan = [
        {"id": task.get("id"), "description": str(task.get("description") or "")[:300], "status": task.get("status")}
        for task in state.get("plan") or []
        if isinstance(task, dict)
    ]
    return _result(
        spec,
        status,
        steps=int(state.get("step") or 0),
        usage=dict(state.get("usage") or {}),
        error=state.get("last_error") if status != "COMPLETED" else None,
        human_request=state.get("human_request") if status == "WAITING_HUMAN" else None,
        summary=completion.get("summary") if completion else None,
        notes=[dict(note) for note in state.get("notes") or [] if isinstance(note, dict)][-40:],
        plan=plan[:200],
        engine_id=state.get("engine_id"),
    )


def _run_engine(spec: Mapping[str, object], provider: object, log: _Log) -> Dict[str, object]:
    from autonomous_engine import REOPENABLE_STATUSES, AutonomousEngine

    tools = _web_tools(spec)
    config = _engine_config(spec, tools)
    engine = AutonomousEngine(config, provider, on_event=_event_logger(log, str(spec["role"])), tools=tools)  # type: ignore[arg-type]
    status = engine.state.get("status")
    reopen = spec.get("reopen")
    if isinstance(reopen, dict) and status in REOPENABLE_STATUSES:
        engine.reopen(
            max_steps=reopen.get("max_steps"),  # type: ignore[arg-type]
            max_cost_usd=reopen.get("max_cost_usd"),  # type: ignore[arg-type]
            reason=str(reopen.get("reason") or "factory controller reopened the session")[:500],
        )
        log.line(f"reopened from {status}")
    answer = spec.get("human_input")
    if isinstance(answer, str) and answer.strip() and engine.state.get("status") == "WAITING_HUMAN":
        engine.provide_human_input(answer)
        log.line("human input delivered")
    limits = spec.get("limits") if isinstance(spec.get("limits"), dict) else {}
    runtime = limits.get("max_runtime_seconds") if isinstance(limits, dict) else None
    state = engine.run(max_runtime_seconds=float(runtime) if runtime else None)
    result = _engine_result(spec, state)
    if result["status"] == "COMPLETED":
        import factory_roles

        try:
            signal_name = factory_roles.resolve_role(str(spec["role"])).completion_signal
        except ValueError:
            signal_name = None
        if signal_name:
            log.signal(signal_name, f"{spec['role']} finished {spec.get('task_id') or ''}".strip())
    return result


# -- single turn ---------------------------------------------------------------


def _extract_json(text: str) -> Tuple[Optional[Dict[str, object]], str]:
    body = (text or "").strip()
    if body.startswith("```"):
        lines = body.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            body = "\n".join(lines[1:-1]).strip()
    start = body.find("{")
    if start < 0:
        return None, "the output contains no JSON object"
    try:
        value, end = json.JSONDecoder().raw_decode(body[start:])
    except ValueError as exc:
        return None, f"invalid JSON: {exc}"
    if body[start + end:].strip():
        return None, "the output must contain only one JSON object"
    if not isinstance(value, dict):
        return None, "the output must be a JSON object"
    return value, ""


def _output_path(spec: Mapping[str, object]) -> str:
    workspace = os.path.realpath(str(spec["workspace"]))
    relative = str(spec["output_path"]).replace("\\", "/")
    if relative.startswith("/") or ".." in relative.split("/") or re.match(r"^[A-Za-z]:", relative):
        raise SpecError("output_path must be a relative path inside the workspace")
    target = os.path.realpath(os.path.join(workspace, *relative.split("/")))
    if os.path.commonpath([workspace, target]) != workspace:
        raise SpecError("output_path escapes the workspace")
    first = relative.split("/")[0]
    if first in (".sudarshan", ".git"):
        raise SpecError("output_path must not point into engine or git state")
    return target


def _single_turn_problems(spec: Mapping[str, object], value: Dict[str, object]) -> List[str]:
    import factory_roles

    problems = factory_roles.schema_problems(value, spec["output_schema"])  # type: ignore[arg-type]
    if not problems and spec.get("role") == "judge_probe":
        problems = factory_roles.judge_verdict_problems(value, str(spec["workspace"]))
    return problems


def _run_single_turn(spec: Mapping[str, object], provider: object, log: _Log) -> Dict[str, object]:
    from pricing import Pricing
    from providers import ProviderError
    from spend_ledger import BudgetExhausted, SpendLedger

    limits = dict(spec.get("limits") or {})
    max_output = int(limits.get("max_output_tokens_per_call") or 4096)
    max_cost = limits.get("max_cost_usd")
    pricing = Pricing.from_dict(spec["pricing"]) if isinstance(spec.get("pricing"), dict) else None  # type: ignore[arg-type]
    ledger = SpendLedger(str(spec["ledger_path"])) if spec.get("ledger_path") and pricing else None
    target = _output_path(spec)
    system = str(spec.get("role_prompt") or "")
    pinned = spec.get("pinned_context") or []
    if pinned:
        system += "\n\nPINNED CONTEXT\n" + "\n\n".join(f"## {title}\n{body}" for title, body in pinned)
    user = (
        str(spec["directive"]).strip()
        + "\n\nReturn exactly one JSON object (no prose, no Markdown fences) that matches this JSON schema:\n"
        + json.dumps(spec["output_schema"], indent=2)
    )
    usage: Dict[str, object] = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0,
                                "cache_write_input_tokens": 0, "reasoning_tokens": 0, "cost_usd": 0.0,
                                "provider_calls": 0, "failed_calls": 0}
    spent = Decimal(0)
    previous: Optional[Tuple[str, List[str]]] = None
    run_id = f"single_{spec['agent_id']}"
    for attempt in (1, 2):
        content = user
        if previous is not None:
            content += (
                "\n\nYour previous output was rejected:\n"
                + "\n".join(f"- {problem}" for problem in previous[1][:20])
                + "\nPrevious output (for reference):\n"
                + previous[0][:4000]
                + "\nReturn one corrected JSON object only."
            )
        messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
        bound = max(1, len(json.dumps(messages).encode("utf-8")))
        worst = pricing.worst_case_usd(input_tokens=bound, output_tokens=max_output) if pricing else Decimal(0)
        if max_cost is not None and pricing is not None and spent + worst > Decimal(str(max_cost)):
            return _result(spec, "BUDGET_EXCEEDED", usage=usage, steps=attempt - 1,
                           error=f"cost ceiling cannot admit the call (${float(worst):.4f} needed)")
        reservation = None
        if ledger is not None:
            try:
                reservation = ledger.reserve(run_id=run_id, label=str(spec.get("ledger_label") or ""), amount_usd=worst)
            except BudgetExhausted as exc:
                return _result(spec, "BUDGET_EXCEEDED", usage=usage, steps=attempt - 1, error=f"ledger cap reached: {exc}")
        started = time.monotonic()
        try:
            response = provider.complete(messages, temperature=0.1, max_output_tokens=max_output)  # type: ignore[attr-defined]
            text = str(getattr(response, "text", "") or "")
        except ProviderError as exc:
            usage["provider_calls"] = int(usage["provider_calls"]) + 1  # type: ignore[arg-type]
            usage["failed_calls"] = int(usage["failed_calls"]) + 1  # type: ignore[arg-type]
            if ledger is not None and reservation is not None:
                ledger.release(reservation)
            log.line(f"provider error: {str(exc)[:300]}")
            if exc.retryable and attempt == 1:
                time.sleep(min(5.0, float(exc.retry_after_seconds or 1.0)))
                continue
            return _result(spec, "FAILED", usage=usage, steps=attempt, error=f"provider error: {str(exc)[:500]}")
        latency = time.monotonic() - started
        input_tokens = int(getattr(response, "input_tokens", 0) or 0) or math.ceil(len(json.dumps(messages)) / 4)
        output_tokens = int(getattr(response, "output_tokens", 0) or 0) or math.ceil(len(text) / 4)
        cached = int(getattr(response, "cached_input_tokens", 0) or 0)
        cache_write = int(getattr(response, "cache_write_input_tokens", 0) or 0)
        cost = (
            pricing.cost_usd(input_tokens=input_tokens, output_tokens=output_tokens,
                             cached_input_tokens=cached, cache_write_input_tokens=cache_write)
            if pricing else Decimal(0)
        )
        spent += cost
        for key, value in (("input_tokens", input_tokens), ("output_tokens", output_tokens),
                           ("cached_input_tokens", cached), ("cache_write_input_tokens", cache_write),
                           ("reasoning_tokens", int(getattr(response, "reasoning_tokens", 0) or 0))):
            usage[key] = int(usage[key]) + value  # type: ignore[arg-type]
        usage["provider_calls"] = int(usage["provider_calls"]) + 1  # type: ignore[arg-type]
        usage["cost_usd"] = float(spent)
        if ledger is not None and reservation is not None:
            ledger.commit(reservation, actual_usd=cost, details={
                "run_id": run_id, "label": spec.get("ledger_label"), "model": spec["provider_spec"]["model"],  # type: ignore[index]
                "step": attempt, "outcome": "ok", "input_tokens": input_tokens, "output_tokens": output_tokens,
            })
        log.line(f"single-turn attempt {attempt}: {len(text)} chars in {latency:.2f}s")
        value, problem = _extract_json(text)
        problems = [problem] if value is None else _single_turn_problems(spec, value)
        if not problems and value is not None:
            existing: Dict[str, object] = {}
            try:
                with open(target, "r", encoding="utf-8") as handle:
                    loaded = json.load(handle)
                existing = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                existing = {}
            output = dict(existing)
            output.update(value)
            metadata = dict(existing.get("metadata") or {}) if isinstance(existing.get("metadata"), dict) else {}
            metadata.update({"written_at": _utc_now(), "agent_id": spec["agent_id"], "role": spec["role"]})
            output["metadata"] = metadata
            os.makedirs(os.path.dirname(target), exist_ok=True)
            _write_json_atomic(target, output)
            return _result(spec, "COMPLETED", usage=usage, steps=attempt,
                           summary=f"wrote {spec['output_path']}", output=value)
        log.line("output rejected: " + "; ".join(problems)[:500])
        previous = (text, problems)
    return _result(spec, "FAILED", usage=usage, steps=2,
                   error="single-turn output was invalid twice: " + "; ".join(previous[1] if previous else [])[:800])


# -- entry points ------------------------------------------------------------------


def run_spec(
    spec: Mapping[str, object],
    *,
    api_key: Optional[str] = None,
    provider_factory: Optional[Callable[[Dict[str, object]], object]] = None,
    log: Callable[[str], None] = print,
) -> Dict[str, object]:
    """Run one role session and write ``worker_result.json``; never raises for run failures.

    A graceful stop is a ``STOP`` file in the agent's state directory (the
    engine pauses before its next provider call); the host writes it.
    """
    from run_lease import LeaseBusyError, RunLease

    normalized = validate_spec(dict(spec))
    logger = _Log(log, str(normalized["agent_id"]))
    state_dir = state_dir_path(normalized)
    os.makedirs(state_dir, exist_ok=True)
    result_path = os.path.join(state_dir, RESULT_FILE)
    lease = RunLease(os.path.join(state_dir, "worker.lock"), owner=str(normalized["agent_id"]),
                     ttl_seconds=120.0, acquire_timeout_seconds=2.0)
    try:
        lease.acquire()
    except LeaseBusyError as exc:
        result = _result(normalized, "FAILED", error=f"another worker owns this agent: {exc}")
        logger.line(result["error"])
        return result
    lease.start_refresher()
    try:
        try:
            os.remove(result_path)
        except FileNotFoundError:
            pass
        logger.line(f"start role={normalized['role']} task={normalized.get('task_id')}")
        try:
            if provider_factory is not None:
                provider = provider_factory(dict(normalized))
            else:
                provider = provider_from_spec(
                    normalized["provider_spec"],  # type: ignore[arg-type]
                    api_key=api_key,
                    reasoning_effort=normalized.get("reasoning_effort"),  # type: ignore[arg-type]
                )
            if normalized.get("single_turn"):
                result = _run_single_turn(normalized, provider, logger)
            else:
                result = _run_engine(normalized, provider, logger)
        except KeyboardInterrupt:
            result = _result(normalized, "PAUSED", error="interrupted")
        except Exception as exc:  # report every failure as a result, never as a traceback
            message = f"{type(exc).__name__}: {exc}"
            if api_key:
                message = message.replace(api_key, "[REDACTED]")
            result = _result(normalized, "FAILED", error=message[:1000])
        result["finished_at"] = _utc_now()
        _write_json_atomic(result_path, result)
        logger.line(
            f"finished {result['status']} exit {result['exit_code']} steps {result.get('steps')} "
            f"cost ${float((result.get('usage') or {}).get('cost_usd') or 0.0):.6f}"  # type: ignore[union-attr]
        )
        return result
    finally:
        lease.release()


def read_result(state_dir: str) -> Optional[Dict[str, object]]:
    try:
        with open(os.path.join(state_dir, RESULT_FILE), "r", encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _print(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="factory_worker", description="Run one Sudarshan factory role session")
    parser.add_argument("--spec", required=True, help="worker spec JSON file")
    args = parser.parse_args(argv)
    try:
        spec = load_spec(args.spec)
    except (OSError, ValueError) as exc:
        _print(f"[worker] invalid spec: {neutralize(str(exc))[:500]}")
        return EXIT_CODES["FAILED"]
    api_key = None
    variable = spec.get("api_key_env_var")
    if isinstance(variable, str) and variable:
        api_key = os.environ.pop(variable, None) or None

    def interrupt(_signum, _frame) -> None:
        raise KeyboardInterrupt

    if threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGBREAK"):
            if hasattr(signal, name):
                try:
                    signal.signal(getattr(signal, name), interrupt)
                except (OSError, ValueError):
                    pass
    result = run_spec(spec, api_key=api_key, log=_print)
    return int(result.get("exit_code", EXIT_CODES["FAILED"]))  # type: ignore[arg-type]


__all__ = [
    "EXIT_CODES",
    "RESULT_FILE",
    "SPEC_SCHEMA_VERSION",
    "SpecError",
    "find_secret_keys",
    "load_spec",
    "main",
    "provider_from_spec",
    "read_result",
    "run_spec",
    "secret_env_names",
    "state_dir_path",
    "validate_spec",
]


if __name__ == "__main__":
    raise SystemExit(main())
