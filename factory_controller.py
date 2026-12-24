#!/usr/bin/env python3
"""Deterministic, resumable phase machine for the Sudarshan factory (design section 9).

``FactoryController`` drives the nine-role factory of the Master Guide through
phases 0-5. It owns progression, gates, strikes, git commits, budgets and the
legacy ``enterprise_state`` files; LLM roles (``factory_roles``) only produce
artifacts, each through one engine session run by ``factory_host.LocalHost``.

Files (``<workspace>/.sudarshan/factory/``): ``config.json`` (secret-free
config), ``controller_state.json`` (section 9.1, written atomically),
``events.jsonl`` (one JSON object per line, ``event_id`` first), ``agents.json``
(host registry), ``inbox/`` (answers and stop requests from any surface),
``logs/``, ``specs/``, ``integration/``.

Every loop iteration processes the inbox, reaps workers, routes signals
(``factory_signals.SignalRouter``), runs the heartbeat every
``heartbeat_interval_seconds`` and advances the current step. ``run()`` returns
when the run completes, halts, waits for a human, is stopped, or reaches
``max_runtime_seconds``; ``FactoryController.load(workspace)`` resumes from disk,
also after ``kill -9``.
"""

from __future__ import annotations

import argparse
import copy
import fnmatch
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import factory_roles
import protocol_assets
from factory_host import API_KEY_ENV_VAR, LocalHost
from factory_signals import SignalRecord, SignalRouter, neutralize
from factory_worker import find_secret_keys, read_result, secret_env_names
from pricing import Pricing, lookup_pricing
from run_lease import LeaseBusyError, RunLease, write_json_atomic


SCHEMA_VERSION = 1
PHASES = (
    "phase_0_research",
    "phase_1_contract",
    "phase_2_execution",
    "phase_3_cicd",
    "phase_4_integration",
    "phase_5_delivery",
)
STATUSES = ("RUNNING", "WAITING_HUMAN", "PAUSED", "COMPLETED", "HALTED", "FAILED")
FINAL_STATUSES = ("COMPLETED", "HALTED")
DEFAULT_PHASE_SHARES: Dict[str, float] = {
    "phase_0_research": 0.10,
    "phase_1_contract": 0.20,
    "phase_2_execution": 0.30,
    "phase_3_cicd": 0.25,
    "phase_4_integration": 0.10,
    "phase_5_delivery": 0.05,
}
MAX_PHASE0_SEARCHES = 40
MAX_RESEARCH_EXPANSIONS = 2
MAX_ROLE_ATTEMPTS = 2
MAX_GATE_RETRIES = 2
MAX_INTEGRATION_ATTEMPTS = 3
MAX_RELAUNCHES = 8
MAX_BUDGET_REALLOCATIONS = 3
PARALLEL_PHASES = ("phase_2_execution", "phase_3_cicd")
MAX_SIGNALS = 500
MAX_PIN_CHARS = 12_000
BUDGET_WARNING_FRACTION = 0.8
STOP_WORDS = ("stop", "halt", "abort", "cancel")
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
WEB_OPTION_KEYS = ("allow_private_networks", "respect_robots", "min_interval_seconds", "timeout_seconds",
                   "max_queries", "max_fetches")
FACTORY_DIR = os.path.join(".sudarshan", "factory")
# deliverables committed before each phase tag in addition to TaskWorkspace.tag_phase's list
FACTORY_ARTIFACTS = (".gitignore", "DELTA_RESPONSE_*.json", "enterprise_state/reviews", "evidence")
RUNTIME_EXCLUDES = (".sudarshan/", ".swarm_lock", "isolated_tasks/", "enterprise_state/.*_state.json",
                    "enterprise_state/*.tmp", "enterprise_state/*.lock")
GLOB_CHARS = re.compile(r"[*?\[]")


class FactoryError(RuntimeError):
    """The factory cannot continue; the message says why."""


class FactoryBusyError(FactoryError):
    """Another controller process is running this workspace."""


def _utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _argv_tuple(values: object, name: str) -> Tuple[Tuple[str, ...], ...]:
    if values is None:
        return ()
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
        raise ValueError(f"{name} must be a list of argument arrays")
    commands = []
    for command in values:
        if isinstance(command, (str, bytes)) or not isinstance(command, (list, tuple)) or not command:
            raise ValueError(f"{name} entries must be non-empty argument arrays")
        if any(not isinstance(item, str) or not item or "\x00" in item for item in command):
            raise ValueError(f"{name} arguments must be non-empty strings")
        commands.append(tuple(command))
    return tuple(commands)


@dataclass(frozen=True)
class FactoryConfig:
    """Factory run configuration (design 9.0). Every field is secret-free.

    Fields after ``worker_mode`` are additive extensions: web tool options for
    tests and private SearXNG setups, whitelisted engine options, loop timing
    and the Phase 4 command timeout.
    """

    workspace: str
    directive: str
    provider_spec: Dict[str, object]
    pricing: Optional[Pricing] = None
    ledger_path: Optional[str] = None
    budget_cap_usd: Optional[float] = None
    phase_budget_shares: Dict[str, float] = field(default_factory=lambda: dict(DEFAULT_PHASE_SHARES))
    role_reasoning_effort: Dict[str, str] = field(default_factory=dict)
    max_parallel_workers: int = 2
    allow_host_commands: bool = False
    command_user: Optional[str] = None
    pass_env: Tuple[str, ...] = ()
    searxng_url: Optional[str] = None
    enable_fetch: bool = True
    frontend_only: Optional[bool] = None
    required_verification_commands: Tuple[Tuple[str, ...], ...] = ()
    e2e_commands: Tuple[Tuple[str, ...], ...] = ()
    max_role_steps: Dict[str, int] = field(default_factory=dict)
    max_relays_per_task: int = 2
    observer_llm: bool = True
    notify: Optional[Dict[str, object]] = None
    worker_mode: str = "subprocess"
    web_tool_options: Dict[str, object] = field(default_factory=dict)
    engine_options: Dict[str, object] = field(default_factory=dict)
    poll_interval_seconds: float = 0.5
    heartbeat_interval_seconds: float = 30.0
    stop_grace_seconds: float = 30.0
    integration_timeout_seconds: float = 900.0

    def __post_init__(self) -> None:
        import providers

        set_ = object.__setattr__
        if not isinstance(self.workspace, str) or not self.workspace.strip():
            raise ValueError("workspace is required")
        set_(self, "workspace", os.path.abspath(self.workspace))
        if not isinstance(self.directive, str) or not self.directive.strip():
            raise ValueError("directive is required")
        if len(self.directive) > 20_000:
            raise ValueError("directive must be at most 20000 characters")
        spec = self.provider_spec
        if not isinstance(spec, dict) or not isinstance(spec.get("model"), str) or not str(spec["model"]).strip():
            raise ValueError("provider_spec must be an object with kind and model")
        providers.resolve_preset(str(spec.get("kind") or ""))
        secrets = find_secret_keys(spec, "provider_spec")
        if secrets:
            raise ValueError("provider_spec must be secret-free (use *_env names): " + ", ".join(secrets[:3]))
        set_(self, "provider_spec", json.loads(json.dumps(spec)))
        pricing = self.pricing
        if isinstance(pricing, dict):
            pricing = Pricing.from_dict(pricing)
        if pricing is None:
            options = spec.get("options") if isinstance(spec.get("options"), dict) else {}
            pricing = lookup_pricing(str(spec.get("kind") or ""), str(spec["model"]), options.get("service_tier"))  # type: ignore[union-attr]
        if pricing is not None and not isinstance(pricing, Pricing):
            raise ValueError("pricing must be a pricing.Pricing instance")
        set_(self, "pricing", pricing)
        if self.budget_cap_usd is not None:
            if isinstance(self.budget_cap_usd, bool) or not isinstance(self.budget_cap_usd, (int, float)) \
                    or not self.budget_cap_usd > 0:
                raise ValueError("budget_cap_usd must be a positive number")
            if pricing is None:
                raise ValueError("budget_cap_usd requires pricing (no known price for this model)")
            set_(self, "budget_cap_usd", float(self.budget_cap_usd))
        if self.ledger_path is not None:
            if not isinstance(self.ledger_path, str) or not self.ledger_path.strip():
                raise ValueError("ledger_path must be a path")
            if pricing is None:
                raise ValueError("ledger_path requires pricing")
            set_(self, "ledger_path", os.path.abspath(self.ledger_path))
        shares = dict(self.phase_budget_shares or {})
        for key, value in shares.items():
            if key not in PHASES:
                raise ValueError(f"unknown phase in phase_budget_shares: {key}")
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
                raise ValueError("phase_budget_shares values must be fractions from 0 to 1")
        if sum(float(v) for v in shares.values()) > 1.0 + 1e-9:
            raise ValueError("phase_budget_shares must sum to at most 1")
        set_(self, "phase_budget_shares", {key: float(shares.get(key, 0.0)) for key in PHASES})
        efforts = {}
        for role, effort in dict(self.role_reasoning_effort or {}).items():
            name = factory_roles.resolve_role(str(role)).name
            if not isinstance(effort, str) or effort.strip().lower() not in EFFORTS:
                raise ValueError(f"reasoning effort for {role} must be one of {', '.join(EFFORTS)}")
            efforts[name] = effort.strip().lower()
        set_(self, "role_reasoning_effort", efforts)
        steps = {}
        for role, value in dict(self.max_role_steps or {}).items():
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError("max_role_steps values must be positive integers")
            steps[factory_roles.resolve_role(str(role)).name] = value
        set_(self, "max_role_steps", steps)
        for name in ("max_parallel_workers",):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if isinstance(self.max_relays_per_task, bool) or not isinstance(self.max_relays_per_task, int) \
                or self.max_relays_per_task < 0:
            raise ValueError("max_relays_per_task must be a non-negative integer")
        if self.worker_mode not in ("subprocess", "thread"):
            raise ValueError("worker_mode must be subprocess or thread")
        if self.searxng_url is not None and not re.match(r"^https?://", str(self.searxng_url)):
            raise ValueError("searxng_url must be an http(s) URL")
        if self.frontend_only is not None and not isinstance(self.frontend_only, bool):
            raise ValueError("frontend_only must be true, false or null")
        set_(self, "pass_env", tuple(str(name) for name in self.pass_env or ()))
        set_(self, "required_verification_commands",
             _argv_tuple(self.required_verification_commands, "required_verification_commands"))
        set_(self, "e2e_commands", _argv_tuple(self.e2e_commands, "e2e_commands"))
        options = dict(self.web_tool_options or {})
        unknown = sorted(set(options) - set(WEB_OPTION_KEYS))
        if unknown:
            raise ValueError(f"unknown web_tool_options: {', '.join(unknown)}")
        set_(self, "web_tool_options", options)
        from factory_worker import ENGINE_OPTION_KEYS

        engine = dict(self.engine_options or {})
        unknown = sorted(set(engine) - set(ENGINE_OPTION_KEYS) - {"max_output_tokens_per_call"})
        if unknown:
            raise ValueError(f"unknown engine_options: {', '.join(unknown)}")
        set_(self, "engine_options", engine)
        if self.notify is not None and not isinstance(self.notify, dict):
            raise ValueError("notify must be an object")
        for name in ("poll_interval_seconds", "heartbeat_interval_seconds", "stop_grace_seconds",
                     "integration_timeout_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ValueError(f"{name} must be a non-negative number")

    def to_dict(self) -> Dict[str, object]:
        data: Dict[str, object] = {}
        for item in fields(self):
            value = getattr(self, item.name)
            if isinstance(value, Pricing):
                value = value.to_dict()
            elif isinstance(value, tuple):
                value = [list(v) if isinstance(v, tuple) else v for v in value]
            data[item.name] = copy.deepcopy(value)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, object], **overrides: object) -> "FactoryConfig":
        if not isinstance(data, Mapping):
            raise ValueError("factory config must be an object")
        known = {item.name for item in fields(cls)}
        values = {key: value for key, value in data.items() if key in known}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(f"unknown factory config key(s): {', '.join(unknown)}")
        values.update(overrides)
        if isinstance(values.get("pricing"), dict):
            values["pricing"] = Pricing.from_dict(values["pricing"])  # type: ignore[arg-type]
        if isinstance(values.get("pass_env"), list):
            values["pass_env"] = tuple(values["pass_env"])  # type: ignore[arg-type]
        return cls(**values)  # type: ignore[arg-type]


def _literal_prefix(pattern: str) -> str:
    match = GLOB_CHARS.search(pattern)
    return pattern if match is None else pattern[: match.start()]


def patterns_overlap(first: Iterable[str], second: Iterable[str]) -> bool:
    """Conservative overlap test for workspace path patterns (``*`` also matches ``/``)."""
    second = list(second)
    for a in first:
        for b in second:
            if a == b:
                return True
            a_glob, b_glob = bool(GLOB_CHARS.search(a)), bool(GLOB_CHARS.search(b))
            if not a_glob and not b_glob:
                continue
            if not a_glob:
                if fnmatch.fnmatchcase(a, b):
                    return True
                continue
            if not b_glob:
                if fnmatch.fnmatchcase(b, a):
                    return True
                continue
            pa, pb = _literal_prefix(a), _literal_prefix(b)
            if pa.startswith(pb) or pb.startswith(pa):
                return True
    return False


def bounded(text: object, limit: int = MAX_PIN_CHARS) -> str:
    value = "" if text is None else str(text)
    if len(value) <= limit:
        return value
    head = limit * 2 // 3
    tail = limit - head - 60
    return value[:head] + f"\n...[{len(value) - head - tail} characters omitted]...\n" + value[-tail:]


def _is_stop(text: str) -> bool:
    words = re.findall(r"[a-z]+", text.lower())
    return bool(words) and words[0] in STOP_WORDS


class FactoryController:
    """Resumable phase machine for one factory run (one workspace)."""

    def __init__(
        self,
        config: FactoryConfig,
        *,
        api_key: Optional[str] = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        on_event: Optional[Callable[[Dict[str, object]], None]] = None,
        provider_factory: Optional[Callable[[Dict[str, object]], object]] = None,
    ) -> None:
        if not isinstance(config, FactoryConfig):
            raise TypeError("config must be a FactoryConfig")
        self.config = config
        self.api_key = api_key or None
        self.clock = clock
        self.sleep = sleep
        self.on_event = on_event
        self.provider_factory = provider_factory
        self.workspace = config.workspace
        os.makedirs(self.workspace, exist_ok=True)
        self.factory_dir = os.path.join(self.workspace, FACTORY_DIR)
        self.inbox_dir = os.path.join(self.factory_dir, "inbox")
        self.state_path = os.path.join(self.factory_dir, "controller_state.json")
        self.events_path = os.path.join(self.factory_dir, "events.jsonl")
        self.config_path = os.path.join(self.factory_dir, "config.json")
        for directory in (self.factory_dir, self.inbox_dir, os.path.join(self.factory_dir, "locks")):
            os.makedirs(directory, exist_ok=True)
        self.host = LocalHost(self.workspace, mode=config.worker_mode, clock=clock)
        self.state = self._load_or_create_state()
        self._write_config()
        self.router = SignalRouter(
            self,
            events_path=os.path.join(self.workspace, "enterprise_state", "EVENTS.jsonl"),
            on_record=self._on_signal,
            state=self.state.get("router") if isinstance(self.state.get("router"), dict) else None,
            clock=clock,
        )
        self.notifier = None
        if config.notify:
            from notifier import Notifier

            notify = dict(config.notify)
            notify.setdefault("workspace", self.workspace)
            self.notifier = Notifier.from_config(notify)
        self._dirty = False
        self._stop_reason: Optional[str] = None
        self._last_heartbeat = 0.0
        self._last_touch = 0.0
        self._ledger = None

    # -- construction -------------------------------------------------------------
    @classmethod
    def load(cls, workspace: str, *, api_key: Optional[str] = None, **overrides: object) -> "FactoryController":
        """Resume the factory run saved in ``workspace`` (config.json + controller_state.json).

        ``overrides`` may replace config fields (for example ``worker_mode`` or
        ``budget_cap_usd``) and the constructor keywords ``clock``, ``sleep``,
        ``on_event`` and ``provider_factory``.
        """
        path = os.path.join(os.path.abspath(workspace), FACTORY_DIR, "config.json")
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            raise FactoryError(f"no factory run in {workspace} (missing {path})") from None
        except (OSError, ValueError) as exc:
            raise FactoryError(f"factory config is unreadable: {exc}") from None
        keywords = {key: overrides.pop(key) for key in ("clock", "sleep", "on_event", "provider_factory") if key in overrides}
        data = dict(data)
        data["workspace"] = os.path.abspath(workspace)
        config = FactoryConfig.from_dict(data, **overrides)
        return cls(config, api_key=api_key, **keywords)  # type: ignore[arg-type]

    def _write_config(self) -> None:
        data = self.config.to_dict()
        if find_secret_keys(data, "config") or (self.api_key and self.api_key in json.dumps(data)):
            raise FactoryError("refusing to save a factory config that carries a secret")
        write_json_atomic(self.config_path, data)

    def _new_state(self) -> Dict[str, object]:
        now = _utc(self.clock())
        run_id = f"factory_{uuid.uuid4().hex[:8]}"
        return {
            "schema_version": SCHEMA_VERSION,
            "run_id": run_id,
            "status": "RUNNING",
            "phase": PHASES[0],
            "phase_history": [],
            "gates": {},
            "agents": [],
            "signals": [],
            "strikes": {"by_worker": {}, "staff_interventions": 0, "pm_rejections": 0},
            "human_request": None,
            "budget": {"cap_usd": self.config.budget_cap_usd, "spent_usd": 0.0, "by_phase": {},
                       "shares": dict(self.config.phase_budget_shares)},
            "updated_at": now,
            "created_at": now,
            "workspace": self.workspace,
            "directive_sha256": hashlib.sha256(self.config.directive.strip().encode("utf-8")).hexdigest(),
            "step": "p0.init",
            "data": {},
            "sessions": {},
            "nodes": {},
            "node_order": [],
            "human_answers": [],
            "pins": {},
            "blocker": None,
            "flags": {},
            "contract_mutations": [],
            "integration": [],
            "agent_seq": 0,
            "event_count": 0,
            "mirrored_costs": {},
            "leases": {},
            "warned": [],
            "last_error": None,
            "stop_reason": None,
            "completion": None,
        }

    def _load_or_create_state(self) -> Dict[str, object]:
        try:
            with open(self.state_path, "r", encoding="utf-8") as handle:
                state = json.load(handle)
        except FileNotFoundError:
            state = self._new_state()
            self._event_count = 0
            write_json_atomic(self.state_path, state)
            return state
        except (OSError, ValueError) as exc:
            raise FactoryError(f"controller_state.json is unreadable: {exc}") from None
        if not isinstance(state, dict) or state.get("schema_version") != SCHEMA_VERSION:
            raise FactoryError("controller_state.json has an unsupported format")
        digest = hashlib.sha256(self.config.directive.strip().encode("utf-8")).hexdigest()
        if state.get("directive_sha256") != digest:
            raise FactoryError("this workspace holds a factory run for a different directive")
        template = self._new_state()
        for key, value in template.items():
            state.setdefault(key, value)
        self._event_count = max(int(state.get("event_count") or 0), self._last_event_id())
        return state

    def _last_event_id(self) -> int:
        try:
            with open(self.events_path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 65536))
                tail = handle.read().splitlines()
        except OSError:
            return 0
        for raw in reversed(tail):
            try:
                event = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(event, dict) and isinstance(event.get("event_id"), int):
                return int(event["event_id"])
        return 0

    # -- persistence and events -----------------------------------------------------
    @property
    def run_id(self) -> str:
        return str(self.state["run_id"])

    @property
    def data(self) -> Dict[str, Any]:
        return self.state["data"]  # type: ignore[return-value]

    def _save(self) -> None:
        self.state["updated_at"] = _utc(self.clock())
        self.state["router"] = self.router.to_state() if hasattr(self, "router") else {}
        self.state["event_count"] = self._event_count
        write_json_atomic(self.state_path, self.state)
        self._dirty = False

    def _event(self, kind: str, detail: Optional[Mapping[str, object]] = None, *, agent_id: Optional[str] = None,
               role: Optional[str] = None, phase: Optional[str] = None) -> Dict[str, object]:
        self._event_count += 1
        event: Dict[str, object] = {
            "event_id": self._event_count,
            "timestamp": _utc(self.clock()),
            "kind": kind,
            "phase": phase or self.state.get("phase"),
        }
        if agent_id:
            event["agent_id"] = agent_id
        if role:
            event["role"] = role
        event["detail"] = json.loads(json.dumps(dict(detail or {}), default=str))
        line = json.dumps(event, ensure_ascii=True, separators=(",", ":")) + "\n"
        fd = os.open(self.events_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        self._dirty = True
        if self.on_event is not None:
            try:
                self.on_event(copy.deepcopy(event))
            except Exception:
                pass
        if self.notifier is not None:
            try:
                self.notifier.handle_event(event, self.state)
            except Exception:
                pass
        return event

    def _warn(self, message: str, **detail: object) -> None:
        self._event("warning", {"message": str(message)[:1000], **detail})

    def _ws(self):
        from taskmanager import TaskWorkspace

        return TaskWorkspace(self.workspace, clock=self.clock, echo=None)

    def _rel(self, path: str) -> str:
        return os.path.relpath(path, self.workspace).replace(os.sep, "/")

    def _read_text(self, relative: str, limit: int = MAX_PIN_CHARS) -> str:
        try:
            with open(os.path.join(self.workspace, *relative.split("/")), "r", encoding="utf-8", errors="replace") as handle:
                return bounded(handle.read(limit * 4 + 1), limit)
        except OSError:
            return ""

    def _read_json(self, relative: str) -> Any:
        try:
            with open(os.path.join(self.workspace, *relative.split("/")), "r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, ValueError):
            return None

    def _write_json(self, relative: str, data: object) -> None:
        path = os.path.join(self.workspace, *relative.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, path)

    # -- public API -------------------------------------------------------------------
    def status(self) -> Dict[str, object]:
        """A copy of the controller state (section 9.1)."""
        return copy.deepcopy(self.state)

    def answer(self, text: str) -> None:
        """Queue an answer through the inbox (works for a controller in this or another process)."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("the answer must be non-empty text")
        write_inbox(self.workspace, {"type": "answer", "text": text})

    def request_stop(self) -> None:
        """Queue a graceful stop through the inbox; the run pauses at the next loop iteration."""
        write_inbox(self.workspace, {"type": "stop"})

    def run(self, *, max_runtime_seconds: Optional[float] = None) -> Dict[str, object]:
        """Advance the factory until it completes, halts, waits for a human, pauses, or runs out of time."""
        if not self.config.allow_host_commands:
            raise FactoryError("allow_host_commands must be True: every factory role verifies its artifact with a command")
        if max_runtime_seconds is not None and not max_runtime_seconds > 0:
            raise ValueError("max_runtime_seconds must be positive")
        lease = RunLease(os.path.join(self.factory_dir, "controller.lock"), owner=self.run_id,
                         ttl_seconds=120.0, acquire_timeout_seconds=0.5)
        try:
            lease.acquire()
        except LeaseBusyError as exc:
            raise FactoryBusyError(f"another factory controller is running this workspace: {exc}") from None
        lease.start_refresher()
        self.host.attach_controller(self.run_id)
        deadline = self.clock() + float(max_runtime_seconds) if max_runtime_seconds else None
        try:
            if self.state["status"] in FINAL_STATUSES:
                return self.status()
            self._prepare()
            self._process_inbox()
            if self.state["status"] == "WAITING_HUMAN":
                return self.status()
            if self._stop_reason is None:
                self._set_status("RUNNING")
                self._event("resumed", {"step": self.state["step"]})
            while self._stop_reason is None:
                progressed = self._tick()
                self._process_inbox()
                if self.state["status"] in FINAL_STATUSES or self.state["status"] == "WAITING_HUMAN":
                    break
                if self.state["status"] == "FAILED":
                    break
                if deadline is not None and self.clock() >= deadline:
                    self._stop_reason = "max_runtime_seconds reached"
                    break
                if not progressed:
                    self.sleep(self.config.poll_interval_seconds)
            if self._stop_reason is not None and self.state["status"] not in FINAL_STATUSES:
                self._pause(self._stop_reason)
            elif self.state["status"] == "WAITING_HUMAN":
                self._pause_agents("waiting for a human answer")
        except KeyboardInterrupt:
            self._pause("keyboard interrupt")
        except Exception as exc:
            self._fail(exc)
        finally:
            self._stop_reason = None
            self.host.detach_controller()
            try:
                self._save()
            finally:
                lease.release()
        return self.status()

    # -- loop pieces --------------------------------------------------------------------
    def _prepare(self) -> None:
        recovered = self.host.recover()
        if recovered:
            self._event("agents_recovered", {"agents": recovered})
        for entry in self.host.agents():
            self._sync_agent(entry)
        self._recover_leases()
        if self.data.get("init_done"):
            self._restore_lock()

    def _tick(self) -> bool:
        progressed = False
        for entry in self.host.poll():
            self._on_agent_finished(entry)
            progressed = True
        self.host.intercept_system_signals(self.router)
        if self.router.scan_events():
            progressed = True
        now = self.clock()
        if self.data.get("init_done") and now - self._last_heartbeat >= self.config.heartbeat_interval_seconds:
            self._last_heartbeat = now
            self._heartbeat()
        if self.data.get("init_done") and now - self._last_touch >= 20:
            self._last_touch = now
            try:
                self._ws().touch()
            except Exception:
                pass
        if self.state["status"] == "RUNNING":
            if self._advance():
                progressed = True
        if self._dirty:
            self._save()
        return progressed

    def _advance(self) -> bool:
        progressed = False
        for _ in range(60):
            if self.state["status"] != "RUNNING" or self._stop_reason is not None:
                break
            if self.state.get("blocker") and not self.state.get("human_request"):
                outcome = self._blocker_step()
            else:
                step = str(self.state["step"])
                handler = getattr(self, "_step_" + step.replace(".", "_"), None)
                if handler is None:
                    raise FactoryError(f"unknown factory step {step}")
                outcome = handler()
            if outcome != "next":
                break
            progressed = True
        return progressed

    def _set_status(self, status: str, error: Optional[str] = None) -> None:
        if self.state["status"] != status:
            self.state["status"] = status
            self._dirty = True
        if error is not None:
            self.state["last_error"] = error

    def _process_inbox(self) -> None:
        stop_file = os.path.join(self.workspace, ".sudarshan", "STOP")
        if os.path.exists(stop_file):
            try:
                os.remove(stop_file)
            except OSError:
                pass
            if self.state["status"] not in FINAL_STATUSES:
                self._stop_reason = "stop requested (.sudarshan/STOP)"
        try:
            names = sorted(name for name in os.listdir(self.inbox_dir) if name.endswith(".json"))
        except OSError:
            names = []
        for name in names:
            path = os.path.join(self.inbox_dir, name)
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    message = json.load(handle)
            except (OSError, ValueError):
                message = None
            try:
                os.remove(path)
            except OSError:
                pass
            if not isinstance(message, dict):
                self._warn(f"ignored a malformed inbox file {name}")
                continue
            kind = message.get("type")
            if kind == "stop":
                if self.state["status"] not in FINAL_STATUSES:
                    self._stop_reason = "stop requested"
                    self._event("stop_requested", {"source": "inbox"})
            elif kind == "answer" and isinstance(message.get("text"), str) and message["text"].strip():
                self._handle_answer(message["text"])
            else:
                self._warn(f"ignored an inbox file with an unknown type ({name})")
        if self._dirty:
            self._save()

    def _pause_agents(self, reason: str) -> None:
        running = self.host.running()
        if not running:
            return
        for agent_id in running:
            self.host.request_stop(agent_id)
            session = self._session_for_agent(agent_id)
            if session is not None:
                session["paused_by_controller"] = True
        deadline = time.monotonic() + self.config.stop_grace_seconds
        while time.monotonic() < deadline:
            for entry in self.host.poll():
                self._on_agent_finished(entry)
            if not self.host.running():
                break
            time.sleep(0.02)
        for agent_id in self.host.running():
            self.host.kill_subagent(agent_id)
        for entry in self.host.poll():
            self._on_agent_finished(entry)
        self._event("agents_paused", {"reason": reason, "agents": running})

    def _pause(self, reason: str) -> None:
        self._pause_agents(reason)
        if self.state["status"] not in FINAL_STATUSES and self.state["status"] != "WAITING_HUMAN":
            self._set_status("PAUSED")
        self.state["stop_reason"] = reason
        self._event("paused", {"reason": reason, "step": self.state["step"]})

    def _fail(self, exc: BaseException) -> None:
        message = f"{type(exc).__name__}: {exc}"
        if self.api_key:
            message = message.replace(self.api_key, "[REDACTED]")
        try:
            self._pause_agents("controller error")
        except Exception:
            pass
        self._set_status("FAILED", error=message[:2000])
        self._event("error", {"error": message[:2000], "step": self.state.get("step")})

    def _halt(self, reason: str) -> None:
        self._pause_agents("halted")
        ws = self._ws()
        try:
            ws.serialize_baton("HALTED", reason[:300])
            if ws._read_lock() is not None:
                ws.update_phase("halted")
        except Exception as exc:
            self._warn(f"legacy halt bookkeeping failed: {exc}")
        self._set_phase("halted")
        self.state["human_request"] = None
        self._set_status("HALTED", error=reason)
        self._event("halted", {"reason": reason})
        self._live("HALTED", reason)

    def _live(self, status: str, message: str) -> None:
        try:
            self._ws().write_live_status(status, message[:300], phase=str(self.state.get("phase")))
        except Exception:
            pass

    def _heartbeat(self) -> None:
        from heartbeat_daemon import HeartbeatDaemon

        try:
            results = HeartbeatDaemon(self.workspace, self.host, echo=None).run_once(int(self.clock()))
        except Exception as exc:
            self._warn(f"heartbeat failed: {exc}")
            return
        notable = [r for r in results if r.get("action") not in ("none", "ok", "not_due", "skipped", "waiting", "touched")]
        if notable:
            self._event("heartbeat", {"results": notable})

    # -- phases, gates, git ---------------------------------------------------------------
    def _set_phase(self, phase: str) -> None:
        history = self.state["phase_history"]
        now = _utc(self.clock())
        if history and history[-1].get("ended_at") is None:
            if history[-1].get("phase") == phase:
                return
            history[-1]["ended_at"] = now
        self.state["phase"] = phase
        if phase in PHASES:
            history.append({"phase": phase, "started_at": now, "ended_at": None})
            self._event("phase_started", {"phase": phase}, phase=phase)
        self._dirty = True

    def _enter_phase(self, phase: str) -> None:
        ws = self._ws()
        lock = ws._read_lock() or {}
        if lock.get("phase") != phase:
            from taskmanager import PhaseTransitionError

            try:
                ws.update_phase(phase)
            except PhaseTransitionError:
                ws.update_phase(phase, force=True)
                self._warn(f"forced the legacy phase from {lock.get('phase')} to {phase}")
        self._set_phase(phase)
        self._live("RUNNING", f"factory entered {phase}")

    def _check_gate(self, gate: str, **kwargs: object):
        ws = self._ws()
        result = ws.check_gate(gate, **kwargs)
        record = {
            "passed": result.passed,
            "exit_code": result.exit_code,
            "checked_at": _utc(self.clock()),
            "checks": [[label, ok, detail] for label, ok, detail in result.checks],
        }
        self.state["gates"][result.gate] = record
        self._event("gate_checked", {"gate": result.gate, "passed": result.passed, "exit_code": result.exit_code,
                                     "failed": [label for label, ok, _d in result.checks if not ok][:10]})
        self.router.scan_events()
        return result

    @staticmethod
    def _gate_failures(result) -> List[str]:
        return [f"{label}: {detail}" if detail else label for label, ok, detail in result.checks if not ok]

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        git = shutil.which("git")
        if not git:
            raise FactoryError("git is required by the factory (Gate 1, phase tags and autosave commits)")
        return subprocess.run([git, *args], cwd=self.workspace, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=120)

    def _ensure_git(self) -> None:
        if not os.path.exists(os.path.join(self.workspace, ".git")):
            result = self._git("init", "-q")
            if result.returncode != 0:
                raise FactoryError("git init failed: " + (result.stderr or result.stdout).strip()[-300:])
            self._event("git_initialized", {})
        if self._git("config", "user.email").returncode != 0 or not self._git("config", "user.email").stdout.strip():
            self._git("config", "user.email", "factory@sudarshan.invalid")
            self._git("config", "user.name", "Sudarshan Factory")
            self._event("git_identity_set", {"scope": "repository", "email": "factory@sudarshan.invalid"})
        self._exclude_runtime_files()

    def _exclude_runtime_files(self) -> None:
        """Keep controller and legacy runtime files out of ``git status`` (local ``.git/info/exclude``)."""
        path = os.path.join(self.workspace, ".git", "info", "exclude")
        try:
            with open(path, "r", encoding="utf-8") as handle:
                present = {line.strip() for line in handle}
        except OSError:
            present = set()
        missing = [entry for entry in RUNTIME_EXCLUDES if entry not in present]
        if not missing:
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write("\n# Sudarshan factory runtime state\n" + "".join(f"{entry}\n" for entry in missing))
        except OSError as exc:
            self._warn(f"could not update .git/info/exclude: {exc}")

    def _commit_factory_artifacts(self, number: int) -> None:
        """Commit deliverables that ``TaskWorkspace.tag_phase`` does not list (it skips dot-files and subfolders)."""
        paths = []
        for pattern in FACTORY_ARTIFACTS:
            for match in sorted(glob.glob(os.path.join(self.workspace, *pattern.split("/")))):
                paths.append(self._rel(match))
        ignored = self._git("check-ignore", "--", *paths).stdout.splitlines() if paths else []
        paths = [path for path in paths if path not in ignored]  # the project's .gitignore wins
        if not paths:
            return
        added = self._git("add", "--", *paths)
        if added.returncode != 0:
            self._warn("git add of factory artifacts failed: " + (added.stderr or added.stdout).strip()[-300:])
            return
        if self._git("diff", "--cached", "--quiet", "--", *paths).returncode == 1:
            result = self._git("commit", "-q", "-m", f"SUDARSHAN: Phase {number} factory artifacts", "--", *paths)
            if result.returncode != 0:
                self._warn("factory artifact commit failed: " + (result.stderr or result.stdout).strip()[-300:])

    def _tag(self, number: int) -> None:
        from taskmanager import TaskManagerError

        tag = f"sudarshan/phase{number}-complete"
        if self._git("rev-parse", "-q", "--verify", f"refs/tags/{tag}").returncode == 0:
            return
        self._commit_factory_artifacts(number)
        try:
            result = self._ws().tag_phase(number)
        except TaskManagerError as exc:
            if "already exists" in str(exc):
                return
            raise FactoryError(f"tag_phase({number}) failed: {exc}") from None
        self.data.setdefault("tags", {})[str(number)] = result.get("commit")
        self._event("phase_tagged", {"tag": tag, "commit": result.get("commit"), "committed": result.get("committed")})

    def _restore_lock(self) -> None:
        """Recreate .swarm_lock from controller state when something removed it (zombie prune)."""
        ws = self._ws()
        if ws._read_lock() is not None or self.state["status"] in FINAL_STATUSES:
            return
        from taskmanager import StateManager, locked_path

        saved = dict(self.data.get("swarm_lock") or {})
        saved.update({
            "last_active_timestamp": int(self.clock()),
            "phase": self.state["phase"] if self.state["phase"] in PHASES else saved.get("phase", PHASES[0]),
            "gates_passed": [gate for gate, record in self.state["gates"].items() if record.get("passed")],
            "frontend_only": bool(self.data.get("frontend_only")),
        })
        with locked_path(ws.swarm_lock):
            StateManager._write_json_unlocked(ws.swarm_lock, saved)
        self._event("swarm_lock_restored", {"phase": saved.get("phase")})

    def _boundary(self, done: str, nxt: str, next_step: str) -> str:
        history = self.state["phase_history"]
        if history and history[-1].get("phase") == done and history[-1].get("ended_at") is None:
            history[-1]["ended_at"] = _utc(self.clock())
        self._event("phase_completed", {"phase": done}, phase=done)
        self.data["boundary"] = {"from": done, "to": nxt, "next": next_step, "observer_done": False}
        self._observer_node()
        self.state["step"] = "boundary"
        self._dirty = True
        return "next"

    def _observer_node(self) -> None:
        if any(self._session_role(a) == "observer" for a in self.host.running()):
            return
        from observer import ObserverNode

        try:
            result = ObserverNode(self.workspace, self.host, echo=None, clock=self.clock).run_once()
        except Exception as exc:
            self._warn(f"observer.py run failed: {exc}")
            return
        self._event("observer", {"active": result.get("active"), "changes": len(result.get("changes") or []),
                                 "haas": (result.get("haas") or {}).get("action")})
        self.router.scan_events()

    def _step_boundary(self) -> str:
        boundary = self.data["boundary"]
        if self.config.observer_llm and not boundary.get("observer_done"):
            outcome = self._session(f"observer.{boundary['from']}", "observer", task_id=f"map-{boundary['from']}",
                                    context={"mode": "phase_boundary", "boundary": boundary["from"]}, max_attempts=1)
            if outcome in ("wait", "blocked"):
                return outcome
            if outcome == "failed":
                self._warn("the observer could not update ARCHITECTURE_STATE.md at this boundary; continuing")
            boundary["observer_done"] = True
        self._enter_phase(boundary["to"])
        self.state["step"] = boundary["next"]
        self._dirty = True
        return "next"

    # -- human requests ---------------------------------------------------------------------
    def _ask(self, kind: str, question: str, *, asked_by: str = "controller", **context: object) -> str:
        request = {
            "question": neutralize(question)[:4000],
            "asked_at": _utc(self.clock()),
            "asked_by": asked_by,
            "kind": kind,
            "context": json.loads(json.dumps(context, default=str)),
        }
        self.state["human_request"] = request
        self._set_status("WAITING_HUMAN")
        self._event("human_request", {"question": request["question"], "kind": kind, "asked_by": asked_by})
        try:
            self._ws().merge_blackboard(
                {"blocker_type": kind, "blocker_description": request["question"][:500],
                 "blocked_since": request["asked_at"], "awaiting": "L1", "escalated_to_l1": True},
                status="BLOCKED_AWAITING_HUMAN", event="[SYSTEM: HAAS_REQUEST]", force=True,
            )
        except Exception as exc:
            self._warn(f"could not mark the blackboard blocked: {exc}")
        self._live("WAITING_HUMAN", request["question"][:200])
        return "blocked"

    def _clear_blackboard_block(self, resolution: str) -> None:
        try:
            self._ws().merge_blackboard(
                {"blocker_type": None, "blocker_description": None, "blocked_since": None, "awaiting": None,
                 "escalated_to_l1": False, "resolution": resolution[:300]},
                status="RESOLVED", force=True,
            )
        except Exception:
            pass

    def _pin(self, context_key: str, title: str, text: str) -> None:
        pins = self.state["pins"].setdefault(context_key, [])
        pins.append([title, bounded(text, 4000)])
        del pins[:-6]
        self._dirty = True

    def _pins(self, context_key: str) -> List[Tuple[str, str]]:
        return [(str(a), str(b)) for a, b in self.state["pins"].get(context_key, [])]

    def _handle_answer(self, text: str) -> None:
        request = self.state.get("human_request")
        if not request:
            self._event("human_answer", {"text": "(ignored: nothing is waiting for an answer)", "ignored": True})
            return
        from taskmanager import redact_preview

        kind = str(request.get("kind") or "question")
        context = request.get("context") if isinstance(request.get("context"), dict) else {}
        recorded = redact_preview(text, 300) if kind == "env_keys" else neutralize(text.strip())[:2000]
        self._event("human_answer", {"text": recorded, "kind": kind, "question": request.get("question", "")[:500]})
        answers = self.state["human_answers"]
        answers.append({"question": request.get("question", "")[:1000], "answer": recorded, "kind": kind,
                        "asked_by": request.get("asked_by"), "answered_at": _utc(self.clock())})
        del answers[:-20]
        self.state["human_request"] = None
        self._set_status("RUNNING")
        self.state["stop_reason"] = None
        if kind not in ("12_strike", "pm_rejections"):
            self._clear_blackboard_block(f"human answered ({kind})")
        if _is_stop(text):
            self._halt(f"the operator chose to stop ({kind})")
            return
        handler = getattr(self, f"_answer_{kind}", None)
        if handler is None:
            self._warn(f"no answer handler for {kind}; the answer was recorded")
            return
        handler(text, recorded, context)
        self._save()

    def _answer_worker_question(self, text: str, recorded: str, context: Mapping[str, object]) -> None:
        session = self.state["sessions"].get(str(context.get("session")))
        if session is not None:
            session["human_input"] = text.strip()[:2000]
            session["relaunch"] = True

    def _answer_env_keys(self, text: str, recorded: str, context: Mapping[str, object]) -> None:
        keys = [str(key) for key in context.get("keys") or []]
        self._mark_env_provided(keys, "operator answer")

    def _mark_env_provided(self, keys: Sequence[str], via: str) -> None:
        manifest = self._read_json("enterprise_state/RESEARCH_MANIFEST.json")
        if not isinstance(manifest, dict) or not isinstance(manifest.get("env_manifest"), list):
            return
        changed = False
        for entry in manifest["env_manifest"]:
            if isinstance(entry, dict) and str(entry.get("key")) in keys and entry.get("provided") is False:
                entry["provided"] = True
                entry["provided_via"] = via
                entry["confirmed_at"] = _utc(self.clock())
                changed = True
        if changed:
            self._write_json("enterprise_state/RESEARCH_MANIFEST.json", manifest)
            self._event("env_keys_confirmed", {"keys": list(keys), "via": via})

    def _answer_budget(self, text: str, recorded: str, context: Mapping[str, object]) -> None:
        match = re.search(r"(\d+(?:\.\d+)?)", text.replace(",", ""))
        current = self._cap()
        if match:
            new_cap = float(match.group(1))
            if current is not None and new_cap <= current:
                self._ask("budget", f"The new budget must be above the current cap of ${current:.2f}. Answer with "
                          "a new total in USD (for example 'raise 80') or 'stop'.", **dict(context))
                return
            self._raise_cap(new_cap)
        elif "continue" not in text.lower():
            self._ask("budget", "Answer with a new total budget in USD (for example 'raise 80'), 'continue' after "
                      "raising the account ledger cap, or 'stop'.", **dict(context))
            return
        session = self.state["sessions"].get(str(context.get("session") or ""))
        if session is not None:
            session["reopen"] = True
            session["relaunch"] = True
        self.state["flags"].pop("budget_blocked", None)

    def _answer_research_escalation(self, text: str, recorded: str, context: Mapping[str, object]) -> None:
        self._pin("research", "OPERATOR ANSWER", text)
        self.data["research_round"] = int(self.data.get("research_round") or 1) + 1
        self.data["expansions_allowed"] = int(self.data.get("expansions_allowed") or MAX_RESEARCH_EXPANSIONS) + 1
        self.state["flags"].pop("search_limit_hit", None)
        self.state["step"] = "p0.research"

    _answer_research_stalled = _answer_research_escalation

    def _answer_role_failure(self, text: str, recorded: str, context: Mapping[str, object]) -> None:
        session = self.state["sessions"].get(str(context.get("session") or ""))
        if session is not None:
            session["status"] = "retry"
            self._pin(session["key"], "OPERATOR GUIDANCE", text)

    def _answer_gate_failure(self, text: str, recorded: str, context: Mapping[str, object]) -> None:
        counter = str(context.get("counter") or "")
        prefix = str(context.get("prefix") or "")
        if counter:
            attempt = int(self.data.get(counter) or 1) + 1
            self.data[counter] = attempt
            if prefix:
                self._pin(f"{prefix}.{attempt}", "OPERATOR GUIDANCE", text)
        if context.get("step"):
            self.state["step"] = str(context["step"])

    def _answer_integration(self, text: str, recorded: str, context: Mapping[str, object]) -> None:
        self.data["integration_attempt"] = int(self.data.get("integration_attempt") or 1) + 1
        self.data["integration_fix_pending"] = True
        self.data["integration_limit"] = int(self.data.get("integration_attempt")) + MAX_INTEGRATION_ATTEMPTS - 1
        self._pin("integration", "OPERATOR GUIDANCE", text)

    def _answer_12_strike(self, text: str, recorded: str, context: Mapping[str, object]) -> None:
        self._resolve_legacy_block(text, "12_strike")
        blocker = self.state.get("blocker") or {}
        node = self.state["nodes"].get(str(blocker.get("node") or context.get("node") or ""))
        self.state["blocker"] = None
        self.state["strikes"]["staff_interventions"] = 0
        if node is not None:
            node["status"] = "FIXING"
            node["consecutive_strikes"] = 0
            node["session"] = None
            self.state["strikes"]["by_worker"][node["id"]] = 0
            self._pin(f"node:{node['id']}", "OPERATOR GUIDANCE AFTER THE 12-STRIKE HALT", text)

    def _answer_pm_rejections(self, text: str, recorded: str, context: Mapping[str, object]) -> None:
        self._resolve_legacy_block(text, "pm_rejections")
        self.state["blocker"] = None
        self.state["strikes"]["pm_rejections"] = 0
        self._pin("revision", "OPERATOR GUIDANCE AFTER THREE PM REJECTIONS", text)
        self.data["revision"] = int(self.data.get("revision") or 0) + 1
        self.state["step"] = "p1.revise"

    def _answer_observer_l1(self, text: str, recorded: str, context: Mapping[str, object]) -> None:
        self._resolve_legacy_block(text, str((self.state.get("blocker") or {}).get("type") or ""))
        self.state["blocker"] = None

    def _resolve_legacy_block(self, text: str, blocker_type: str) -> None:
        """Deliver the answer the legacy way: HUMAN_INPUT.txt then TaskWorkspace.resume() (deletes it)."""
        ws = self._ws()
        try:
            os.makedirs(ws.isolated_tasks, exist_ok=True)
            with open(ws.human_input, "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"timestamp": _utc(self.clock()), "text": text[:4000]}) + "\n")
            outcome = ws.resume(consume_human_input=True)
            self._event("legacy_resume", {"status": outcome.get("status"), "relay_count": outcome.get("relay_count")})
        except Exception as exc:
            self._warn(f"legacy resume failed: {exc}")
        finally:
            try:
                os.remove(ws.human_input)
            except OSError:
                pass
        try:
            snapshot = ws.status()
            if (blocker_type == "12_strike" and snapshot["active_staff_interventions"] > 0) or (
                    blocker_type == "pm_rejections" and snapshot["active_pm_rejections"] > 0):
                ws._resolve_block(blocker_type)
        except Exception as exc:
            self._warn(f"could not resolve the legacy {blocker_type} block: {exc}")
        self._clear_blackboard_block("human input received")

    # -- budget -------------------------------------------------------------------------------
    def _cap(self) -> Optional[float]:
        cap = self.state["budget"].get("cap_usd")
        return float(cap) if cap is not None else None

    def _ledger_path(self) -> Optional[str]:
        if self.config.pricing is None:
            return None
        if self.config.ledger_path:
            return self.config.ledger_path
        if self._cap() is not None:
            return os.path.join(self.factory_dir, "spend_ledger.json")
        return None

    def ledger(self):
        """The shared SpendLedger (or a run-local one when only a cap is configured)."""
        path = self._ledger_path()
        if path is None:
            return None
        if self._ledger is None:
            from spend_ledger import SpendLedger

            if self.config.ledger_path:
                self._ledger = SpendLedger(path)
            else:
                self._ledger = SpendLedger(path, cap_usd=Decimal(str(self._cap())), raise_cap=True)
        return self._ledger

    def _spend(self) -> Tuple[float, Dict[str, float], Dict[str, float]]:
        ledger = self.ledger()
        by_label = ledger.summary()["by_label"] if ledger is not None else {}
        total = 0.0
        by_phase: Dict[str, float] = {}
        by_agent: Dict[str, float] = {}
        for agent in self.state["agents"]:
            label = agent.get("label")
            if ledger is not None and isinstance(by_label.get(label), dict):
                cost = float(by_label[label]["spent_usd"])
            else:
                cost = float(agent.get("engine_cost_usd") or 0.0)
            by_agent[str(agent["agent_id"])] = cost
            phase = str(agent.get("phase") or "")
            by_phase[phase] = by_phase.get(phase, 0.0) + cost
            total += cost
        return total, by_phase, by_agent

    def _refresh_budget(self) -> Tuple[float, Dict[str, float], Dict[str, float]]:
        total, by_phase, by_agent = self._spend()
        for agent in self.state["agents"]:
            agent["cost_usd"] = round(by_agent.get(str(agent["agent_id"]), 0.0), 6)
        budget = self.state["budget"]
        cap = self._cap()
        budget.update({
            "spent_usd": round(total, 6),
            "by_phase": {phase: round(cost, 6) for phase, cost in by_phase.items() if phase},
            "shares": dict(self.config.phase_budget_shares),
            "remaining_usd": None if cap is None else round(max(0.0, cap - total), 6),
            "ledger_path": self._ledger_path(),
        })
        self._budget_warnings(total, by_phase)
        self._dirty = True
        return total, by_phase, by_agent

    def _budget_warnings(self, total: float, by_phase: Mapping[str, float]) -> None:
        cap = self._cap()
        if cap is None:
            return
        warned = self.state["warned"]
        checks = [("total", total, cap)] + [
            (phase, by_phase.get(phase, 0.0), cap * share)
            for phase, share in self.config.phase_budget_shares.items() if share > 0
        ]
        for name, spent, limit in checks:
            if limit > 0 and spent >= BUDGET_WARNING_FRACTION * limit and name not in warned:
                warned.append(name)
                detail = f"{name} spend ${spent:.4f} reached {spent / limit:.0%} of ${limit:.2f}"
                self._event("budget_warning", {"scope": name, "spent_usd": round(spent, 6), "limit_usd": round(limit, 6)})
                self._emit_signal("BUDGET_WARNING", detail)

    def _min_allocation(self) -> float:
        pricing = self.config.pricing
        if pricing is None:
            return 0.0
        output = int(self.config.engine_options.get("max_output_tokens_per_call") or 8192)
        return float(pricing.worst_case_usd(input_tokens=20_000, output_tokens=min(output, 4096)))

    def _allocate(self, phase: str) -> Tuple[bool, Optional[float]]:
        """Budget for a new agent launch: min(remaining phase share, remaining run cap).

        Money promised to running agents (allocation minus what they spent since
        their launch) counts as spent. In the parallel phases (2 and 3) the
        remainder is split across the free worker slots, so one agent cannot
        starve the others; an agent that runs out is re-allocated from what is
        left (``_session_outcome``) before anyone is asked.
        """
        cap = self._cap()
        if cap is None:
            return True, None
        total, by_phase, by_agent = self._refresh_budget()
        running = set(self.host.running())
        outstanding_total = outstanding_phase = 0.0
        running_in_phase = 0
        for agent in self.state["agents"]:
            if agent["agent_id"] not in running or agent.get("allocation_usd") is None:
                continue
            spent_since = by_agent.get(str(agent["agent_id"]), 0.0) - float(agent.get("allocation_base_usd") or 0.0)
            left = max(0.0, float(agent["allocation_usd"]) - max(0.0, spent_since))
            outstanding_total += left
            if agent.get("phase") == phase:
                outstanding_phase += left
                running_in_phase += 1
        share = cap * self.config.phase_budget_shares.get(phase, 0.0)
        remaining = min(share - by_phase.get(phase, 0.0) - outstanding_phase, cap - total - outstanding_total)
        floor = self._min_allocation()
        if remaining <= 0 or remaining < floor:
            return False, max(0.0, remaining)
        allocation = remaining
        if phase in PARALLEL_PHASES:
            slots = max(1, self.config.max_parallel_workers - running_in_phase)
            allocation = max(remaining / slots, floor)
        return True, round(allocation, 6)

    def _phase_running(self, phase: str) -> bool:
        running = set(self.host.running())
        return any(agent["agent_id"] in running and agent.get("phase") == phase and agent.get("allocation_usd") is not None
                   for agent in self.state["agents"])

    def _budget_block(self, session: Mapping[str, object], remaining: Optional[float]) -> str:
        phase = str(session.get("phase"))
        cap = self._cap() or 0.0
        share = cap * self.config.phase_budget_shares.get(phase, 0.0)
        self.state["flags"]["budget_blocked"] = {"phase": phase, "session": session.get("key")}
        detail = f"{phase} share exhausted: ${float(remaining or 0):.4f} left of ${share:.2f} (cap ${cap:.2f})"
        self._emit_signal("BUDGET_EXCEEDED", detail)
        if not self.state.get("human_request"):
            self._ask("budget", f"The {phase} budget share is exhausted (${float(remaining or 0):.4f} left of "
                      f"${share:.2f}; run cap ${cap:.2f}). Answer 'raise <new total USD>' to continue or 'stop'.",
                      session=session.get("key"), phase=phase)
        return "blocked"

    def _raise_cap(self, new_cap: float) -> None:
        old = self._cap()
        self.state["budget"]["cap_usd"] = float(new_cap)
        if not self.config.ledger_path and self._ledger_path():
            from spend_ledger import SpendLedger

            SpendLedger(self._ledger_path(), cap_usd=Decimal(str(new_cap)), raise_cap=True)  # type: ignore[arg-type]
        self._ledger = None
        self.state["warned"] = [name for name in self.state["warned"] if name != "total"]
        ws = self._ws()
        try:
            def mutate(board: Dict[str, Any]) -> Dict[str, Any]:
                meta = board.setdefault("metadata", {})
                budget = meta.setdefault("budget", {})
                budget["max_session_token_burn_usd"] = float(new_cap)
                return board
            ws._update(ws.blackboard, mutate, dict)
            lock = ws._read_lock() or {}
            if lock.get("phase") == "halted" and self.state["phase"] in PHASES:
                ws.update_phase(str(self.state["phase"]), force=True)
        except Exception as exc:
            self._warn(f"could not update the legacy budget: {exc}")
        self._event("budget_raised", {"from_usd": old, "to_usd": new_cap})

    def _mirror_cost(self, agent: Dict[str, object], usage: Mapping[str, object]) -> None:
        """Copy this agent's new spend into the legacy STRIKE_LEDGER (invoice, --check-budget, heartbeat)."""
        mirrored = self.state["mirrored_costs"].setdefault(str(agent["agent_id"]), {"cost": 0.0, "in": 0, "out": 0})
        cost = float(agent.get("cost_usd") or 0.0)
        tokens_in = int(usage.get("input_tokens") or 0)
        tokens_out = int(usage.get("output_tokens") or 0)
        delta = (round(cost - float(mirrored["cost"]), 6), max(0, tokens_in - int(mirrored["in"])),
                 max(0, tokens_out - int(mirrored["out"])))
        if delta == (0.0, 0, 0):
            return
        ws = self._ws()
        stamp = _utc(self.clock())

        def mutate(ledger: Dict[str, Any]) -> None:
            ledger["total_session_cost_usd"] = round(float(ledger["total_session_cost_usd"]) + delta[0], 6)
            ledger["token_usage"].append({
                "phase": agent.get("phase"), "role": agent.get("role"), "agent_id": agent.get("agent_id"),
                "input_tokens": delta[1], "output_tokens": delta[2], "cost_usd": delta[0],
                "pricing": "factory spend ledger", "timestamp": stamp,
            })
        try:
            ws._update_ledger(mutate)
            mirrored.update({"cost": cost, "in": tokens_in, "out": tokens_out})
        except Exception as exc:
            self._warn(f"could not mirror spend into STRIKE_LEDGER.json: {exc}")

    # -- sessions -------------------------------------------------------------------------
    def _new_agent_id(self) -> str:
        self.state["agent_seq"] = int(self.state.get("agent_seq") or 0) + 1
        return f"a{self.state['agent_seq']}_{self.run_id[-8:]}"

    def _session_for_agent(self, agent_id: str) -> Optional[Dict[str, Any]]:
        for session in self.state["sessions"].values():
            if session.get("current") == agent_id:
                return session
        return None

    def _session_role(self, agent_id: str) -> Optional[str]:
        entry = self.host.agent(agent_id)
        return str(entry.get("role")) if entry else None

    def _session(self, key: str, role: str, *, task_id: str, context: Optional[Mapping[str, object]] = None,
                 max_attempts: int = MAX_ROLE_ATTEMPTS) -> str:
        """Drive one role session: spawn, wait, relaunch, relay, retry. Returns
        ``wait``, ``blocked``, ``done``, ``failed`` or ``stopped``."""
        sessions = self.state["sessions"]
        session = sessions.get(key)
        if session is None:
            session = {
                "key": key, "role": role, "task_id": task_id, "phase": self.state["phase"],
                "context": dict(context or {}), "status": "pending", "agents": [], "current": None,
                "attempt": 1, "relay": 0, "relaunches": 0, "max_attempts": max_attempts,
                "created_at": _utc(self.clock()), "result": None, "failure": None, "human_input": None,
                "reopen": False, "relaunch": False, "paused_by_controller": False, "force_stopped": False,
                "last_error": None, "directive": None, "baton": None,
            }
            sessions[key] = session
            self._dirty = True
        status = session["status"]
        if status in ("done", "failed", "stopped"):
            return status
        if status == "retry":
            session.update({"status": "pending", "attempt": 1, "relay": 0, "relaunches": 0, "current": None,
                            "failure": None})
        agent_id = session.get("current")
        if agent_id is None:
            return self._spawn(session, new_agent=True)
        entry = self.host.agent(agent_id)
        if entry is None:
            return self._spawn(session, new_agent=False)
        if entry.get("status") == "running":
            return "wait"
        if session.get("relaunch"):
            session["relaunch"] = False
            return self._spawn(session, new_agent=False)
        return self._session_outcome(session, entry)

    def _session_outcome(self, session: Dict[str, Any], entry: Mapping[str, object]) -> str:
        agent_id = str(entry["agent_id"])
        result = read_result(self.host.state_dir(agent_id)) or {}
        status = entry.get("result_status") or result.get("status")
        if session.get("force_stopped") and (entry.get("status") in ("killed", "paused") or status == "PAUSED"):
            session["status"] = "stopped"
            self._dirty = True
            return "stopped"
        if entry.get("status") in ("killed", "interrupted") or status == "PAUSED":
            session["paused_by_controller"] = False
            if session["relaunches"] >= MAX_RELAUNCHES:
                return self._session_failed(session, "the agent was interrupted too many times")
            session["relaunches"] += 1
            self._event("agent_relaunch", {"session": session["key"], "reason": entry.get("status")},
                        agent_id=agent_id, role=session["role"])
            return self._spawn(session, new_agent=False)
        if status == "COMPLETED":
            session["status"] = "done"
            session["result"] = {"summary": str(result.get("summary") or "")[:2000], "steps": result.get("steps"),
                                 "agent_id": agent_id}
            self._dirty = True
            return "done"
        if status == "WAITING_HUMAN":
            request = result.get("human_request") if isinstance(result.get("human_request"), dict) else {}
            question = str(request.get("question") or "The agent asked for input.")
            return self._ask("worker_question", f"{session['role']} ({session['task_id']}) asks: {question}",
                             asked_by=f"{session['role']}:{agent_id}", session=session["key"])
        if status == "BUDGET_EXCEEDED":
            reason = str(result.get("error") or "budget exhausted")
            if self._cap() is not None and int(session.get("budget_reallocations") or 0) < MAX_BUDGET_REALLOCATIONS:
                ok, allocation = self._allocate(str(session["phase"]))
                if ok:  # its allocation ran out but the phase share still has money: continue without asking
                    session["budget_reallocations"] = int(session.get("budget_reallocations") or 0) + 1
                    session["reopen"] = True
                    self._event("budget_reallocated", {"session": session["key"], "allocation_usd": allocation,
                                                       "reason": reason[:300]}, agent_id=agent_id, role=session["role"])
                    return self._spawn(session, new_agent=False)
                if self._phase_running(str(session["phase"])):
                    return "wait"  # running agents of this phase may hand unspent money back
            self.state["flags"]["budget_blocked"] = {"phase": session["phase"], "session": session["key"]}
            self._emit_signal("BUDGET_EXCEEDED", f"{session['role']} {agent_id}: {reason}")
            if not self.state.get("human_request"):
                self._ask("budget", f"{session['role']} ({session['task_id']}) stopped: {reason}. Answer 'raise "
                          "<new total USD>' to continue (or 'continue' after raising the account ledger cap), or 'stop'.",
                          session=session["key"], phase=session["phase"])
            return "blocked"
        if status == "MAX_STEPS":
            if session["relay"] < self.config.max_relays_per_task:
                self._relay(session, agent_id)
                session["relay"] += 1
                return self._spawn(session, new_agent=True)
            return self._session_failed(
                session, f"did not finish within its step budget after {session['relay']} relay(s)")
        error = str(result.get("error") or f"worker exited with code {entry.get('exit_code')}")
        session["last_error"] = error[:2000]
        if session["attempt"] < session["max_attempts"]:
            session["attempt"] += 1
            session["relay"] = 0
            self._event("session_retry", {"session": session["key"], "error": error[:500]}, role=session["role"])
            return self._spawn(session, new_agent=True)
        return self._session_failed(session, error)

    def _session_failed(self, session: Dict[str, Any], reason: str) -> str:
        session["status"] = "failed"
        session["failure"] = str(reason)[:2000]
        self._event("session_failed", {"session": session["key"], "reason": session["failure"]}, role=session["role"])
        return "failed"

    def _role_failure(self, session_key: str, what: str) -> str:
        session = self.state["sessions"][session_key]
        return self._ask(
            "role_failure",
            f"{what} could not be completed by {session['role']}: {session.get('failure')}. Answer with guidance to "
            "retry the session, or 'stop' to halt.",
            session=session_key,
        )

    def _relay(self, session: Dict[str, Any], agent_id: str) -> None:
        """Relay baton: serialize BATON_STATE.json and pin a summary for the fresh session."""
        from autonomous_engine import AutonomousEngine

        try:
            state = AutonomousEngine.load_state(self.workspace, self._rel(self.host.state_dir(agent_id))) or {}
        except ValueError:
            state = {}
        notes = [str(note.get("note")) for note in state.get("notes") or [] if isinstance(note, dict)][-20:]
        plan = [f"{task.get('id')} [{task.get('status')}] {task.get('description')}"
                for task in state.get("plan") or [] if isinstance(task, dict)]
        node = self.state["nodes"].get(str(session["context"].get("node") or ""))
        lines = [f"Relay {session['relay'] + 1} of {self.config.max_relays_per_task}: the previous session ({agent_id}) "
                 f"used its {state.get('step')} steps without finishing. Continue from its progress; do not restart."]
        if notes:
            lines.append("Progress notes:\n" + "\n".join(f"- {note}" for note in notes))
        if plan:
            lines.append("Previous plan:\n" + "\n".join(f"- {item}" for item in plan[:40]))
        if node is not None:
            lines.append("Remaining acceptance items (verify each):\n" + "\n".join(
                f"- {item}" for item in node.get("acceptance") or []))
            present = factory_roles.concrete_files(self.workspace, node["files"])
            lines.append("Node files present: " + ", ".join(sorted({p for paths in present.values() for p in paths})))
        session["baton"] = bounded("\n\n".join(lines), 8000)
        ws = self._ws()
        try:
            ws.serialize_baton("RELAY_PENDING", f"{session['role']} {session['task_id']} reached max steps")

            def mutate(baton: Dict[str, Any]) -> None:
                baton["current_task_node_id"] = session["context"].get("node") or session["task_id"]
                context = baton.get("serialized_context")
                if not isinstance(context, dict):
                    context = baton["serialized_context"] = {}
                context["last_orchestrator_notes"] = bounded("\n".join(notes), 4000)
                baton["metadata"]["relay_pending_since"] = int(self.clock())
            ws._update_baton(mutate)
            outcome = ws.resume(consume_human_input=False)
            relay_count = outcome.get("relay_count")
        except Exception as exc:
            relay_count = None
            self._warn(f"legacy relay bookkeeping failed: {exc}")
        self._event("relay", {"session": session["key"], "from_agent": agent_id, "relay": session["relay"] + 1,
                              "relay_count": relay_count}, role=session["role"])

    # -- spawning -------------------------------------------------------------------------------
    def _spawn(self, session: Dict[str, Any], *, new_agent: bool) -> str:
        role = factory_roles.resolve_role(session["role"])
        ok, allocation = self._allocate(str(session["phase"]))
        if not ok:
            if self._phase_running(str(session["phase"])):
                return "wait"  # running agents of this phase may hand unspent money back
            return self._budget_block(session, allocation)
        if new_agent or session.get("current") is None:
            agent_id = self._new_agent_id()
            session["agents"].append(agent_id)
            session["current"] = agent_id
            session["directive"] = None
        agent_id = str(session["current"])
        plan = self._plan(session)
        if session.get("directive") is None:
            session["directive"] = plan["directive"]
        if not self._acquire_leases(agent_id, plan.get("leases") or []):
            if new_agent:
                session["agents"].remove(agent_id)
                session["current"] = None
            return "wait"
        spec = self._spec(session, agent_id, plan, allocation)
        self.host.spawn_subagent(role.name, str(session["task_id"]), spec, agent_id=agent_id, api_key=self.api_key,
                                 provider_factory=self.provider_factory)
        self._record_spawn(agent_id, session, allocation)
        session["human_input"] = None
        session["reopen"] = False
        session["paused_by_controller"] = False
        session["status"] = "running"
        self._dirty = True
        return "wait"

    def _spec(self, session: Mapping[str, Any], agent_id: str, plan: Mapping[str, Any],
              allocation: Optional[float]) -> Dict[str, object]:
        role = factory_roles.resolve_role(session["role"])
        state_dir = self._rel(self.host.state_dir(agent_id))
        spent = self._agent_cost(agent_id)
        max_cost = None if allocation is None else round(spent + allocation, 6)
        limits: Dict[str, object] = {
            "max_steps": int(plan.get("max_steps") or self.config.max_role_steps.get(role.name) or role.max_steps),
            "max_cost_usd": max_cost,
        }
        if self.config.engine_options.get("max_output_tokens_per_call"):
            limits["max_output_tokens_per_call"] = int(self.config.engine_options["max_output_tokens_per_call"])
        engine_options = {k: v for k, v in self.config.engine_options.items() if k != "max_output_tokens_per_call"}
        context = session.get("context") or {}
        header = {"agent_id": agent_id, "task_id": session["task_id"], "phase": session["phase"],
                  "attempt": context.get("attempt") or session.get("attempt"), "relay": session.get("relay"),
                  "round": context.get("round"), "review_round": context.get("review_round"), "mode": context.get("mode")}
        role_prompt = factory_roles.build_role_prompt(role.name, session=header, writable=plan.get("writable") or [],
                                                      finish_commands=plan.get("verify") or [],
                                                      contract=plan.get("contract") or "")
        actions = list(plan.get("allowed_actions") or role.allowed_actions)
        tools = plan.get("tools")
        if not tools or not tools.get("searxng_url"):
            actions = [a for a in actions if a != "search_web"]
        if not tools or not tools.get("enable_fetch"):
            actions = [a for a in actions if a != "fetch_url"]
        spec: Dict[str, object] = {
            "schema_version": 1,
            "role": role.name,
            "agent_id": agent_id,
            "task_id": str(session["task_id"]),
            "workspace": self.workspace,
            "state_dir": state_dir,
            "directive": session.get("directive") or plan["directive"],
            "role_prompt": role_prompt,
            "pinned_context": [[str(a), bounded(b, 20_000)] for a, b in plan.get("pinned") or []],
            "allowed_actions": actions,
            "writable_globs": list(plan.get("writable") or []) or None,
            "tools": tools or None,
            "limits": limits,
            "pricing": self.config.pricing.to_dict() if self.config.pricing else None,
            "ledger_path": self._ledger_path(),
            "ledger_label": f"factory:{session['phase']}:{role.name}:{agent_id}",
            "required_verification_commands": [list(c) for c in plan.get("verify") or []],
            "auto_verification": False,
            "allow_host_commands": True,
            "command_user": self.config.command_user,
            "pass_env": list(self.config.pass_env),
            "secret_env_names": secret_env_names(self.config.provider_spec, API_KEY_ENV_VAR),
            "provider_spec": copy.deepcopy(self.config.provider_spec),
            "api_key_env_var": None,
            "reasoning_effort": self.config.role_reasoning_effort.get(role.name) or role.reasoning_effort,
            "engine_options": engine_options or None,
            "human_input": session.get("human_input"),
            "reopen": {"max_cost_usd": max_cost, "reason": "budget raised by the operator"} if session.get("reopen") else None,
            "single_turn": role.single_turn,
            "output_schema": plan.get("output_schema"),
            "output_path": plan.get("output_path"),
        }
        if role.single_turn:
            spec["allowed_actions"] = None
            spec["writable_globs"] = None
            spec["required_verification_commands"] = []
        return spec

    def _agent_cost(self, agent_id: str) -> float:
        for agent in self.state["agents"]:
            if agent["agent_id"] == agent_id:
                return float(agent.get("cost_usd") or 0.0)
        return 0.0

    def _agent_entry(self, agent_id: str) -> Optional[Dict[str, Any]]:
        for agent in self.state["agents"]:
            if agent["agent_id"] == agent_id:
                return agent
        return None

    def _record_spawn(self, agent_id: str, session: Mapping[str, Any], allocation: Optional[float]) -> None:
        entry = self._agent_entry(agent_id)
        title = str(session.get("context", {}).get("title") or "")
        task = f"{session['task_id']} {title}".strip()
        if entry is None:
            entry = {"agent_id": agent_id, "role": session["role"], "task": task[:200], "status": "running",
                     "started_at": _utc(self.clock()), "ended_at": None, "cost_usd": 0.0, "steps": 0,
                     "state_dir": self._rel(self.host.state_dir(agent_id)), "phase": session["phase"],
                     "label": f"factory:{session['phase']}:{session['role']}:{agent_id}", "session": session["key"],
                     "allocation_usd": allocation, "launches": 0, "engine_cost_usd": 0.0}
            self.state["agents"].append(entry)
        entry.update({"status": "running", "ended_at": None, "allocation_usd": allocation,
                      "allocation_base_usd": self._agent_cost(agent_id)})
        entry["launches"] = int(entry.get("launches") or 0) + 1
        self._event("agent_spawned", {"task": task[:200], "session": session["key"], "allocation_usd": allocation,
                                      "launch": entry["launches"]}, agent_id=agent_id, role=str(session["role"]))

    def _sync_agent(self, host_entry: Mapping[str, object]) -> None:
        """Account for an agent that stopped while no controller was polling it (crash, restart)."""
        entry = self._agent_entry(str(host_entry.get("agent_id")))
        if entry is not None and entry.get("status") == "running" and host_entry.get("status") != "running":
            self._on_agent_finished(host_entry)

    def _agent_usage(self, agent_id: str, result: Mapping[str, object]) -> Dict[str, object]:
        usage = result.get("usage")
        if isinstance(usage, dict) and usage:
            return usage
        from autonomous_engine import AutonomousEngine

        try:  # no worker_result.json (killed): the durable engine state still has the usage
            state = AutonomousEngine.load_state(self.workspace, self._rel(self.host.state_dir(agent_id))) or {}
        except (OSError, ValueError):
            state = {}
        return dict(state.get("usage") or {}) if isinstance(state.get("usage"), dict) else {}

    def _on_agent_finished(self, host_entry: Mapping[str, object]) -> None:
        agent_id = str(host_entry["agent_id"])
        self._release_leases(agent_id)
        entry = self._agent_entry(agent_id)
        if entry is None:
            return
        result = read_result(self.host.state_dir(agent_id)) or {}
        usage = self._agent_usage(agent_id, result)
        entry.update({
            "status": str(host_entry.get("status")),
            "ended_at": host_entry.get("ended_at"),
            "steps": int(result.get("steps") or entry.get("steps") or 0),
            # engine usage is cumulative across relaunches of one agent, so never move it backwards
            "engine_cost_usd": max(float(usage.get("cost_usd") or 0.0), float(entry.get("engine_cost_usd") or 0.0)),
            "exit_code": host_entry.get("exit_code"),
            "result_status": host_entry.get("result_status"),
        })
        self._refresh_budget()
        self._mirror_cost(entry, usage)
        self._event("agent_finished", {"task": entry.get("task"), "status": entry["status"],
                                       "result_status": entry.get("result_status"), "cost_usd": entry.get("cost_usd"),
                                       "steps": entry.get("steps"), "exit_code": entry.get("exit_code"),
                                       "error": neutralize(str(result.get("error") or ""))[:300] or None},
                    agent_id=agent_id, role=str(entry.get("role")))

    # -- shared-file leases ------------------------------------------------------------------------
    def _lease_key(self, pattern: str) -> str:
        digest = hashlib.sha1(pattern.encode("utf-8")).hexdigest()[:20]
        return os.path.join(self.factory_dir, "locks", digest)

    def _acquire_leases(self, agent_id: str, patterns: Sequence[str]) -> bool:
        from safe_edit import file_lease

        held = getattr(self, "_held_leases", None)
        if held is None:
            held = self._held_leases = {}
        if agent_id in held:
            return True
        acquired = []
        for pattern in patterns:
            manager = file_lease(self._lease_key(pattern), f"{self.run_id}:{agent_id}", acquire_timeout_seconds=0.2)
            try:
                manager.__enter__()
            except TimeoutError:
                for other in acquired:
                    other.__exit__(None, None, None)
                return False
            acquired.append(manager)
        held[agent_id] = acquired
        if patterns:
            self.state["leases"][agent_id] = list(patterns)
            self._dirty = True
        return True

    def _release_leases(self, agent_id: str) -> None:
        held = getattr(self, "_held_leases", None) or {}
        for manager in held.pop(agent_id, []):
            try:
                manager.__exit__(None, None, None)
            except Exception:
                pass
        if self.state["leases"].pop(agent_id, None) is not None:
            self._dirty = True

    def _recover_leases(self) -> None:
        """Clear leases left by a controller process that died; re-take those of adopted live agents.

        Only this controller uses ``locks/`` and it holds the controller lease,
        so a lock file this process does not hold is stale (its refresher died
        with the old process; it would otherwise block for up to its TTL).
        """
        held = getattr(self, "_held_leases", None) or {}
        keep = {self._lease_key(pattern) + ".lock" for agent_id in held
                for pattern in self.state["leases"].get(agent_id, [])}
        directory = os.path.join(self.factory_dir, "locks")
        try:
            names = os.listdir(directory)
        except OSError:
            names = []
        removed = 0
        for name in names:
            path = os.path.join(directory, name)
            if name.endswith(".lock") and path not in keep:
                try:
                    os.remove(path)
                    removed += 1
                except OSError:
                    pass
        running = set(self.host.running())
        retaken = []
        for agent_id, patterns in list(self.state["leases"].items()):
            if agent_id in held:
                continue
            self.state["leases"].pop(agent_id, None)
            if agent_id in running and self._acquire_leases(agent_id, patterns):
                retaken.append(agent_id)
        if removed or retaken:
            self._event("leases_recovered", {"stale_removed": removed, "retaken_for": retaken})

    def _emit_signal(self, name: str, detail: str) -> None:
        """Emit a controller signal on the legacy channel (EVENTS.jsonl) and route it now."""
        try:
            self._ws().emit(name, detail, source="factory_controller", quiet=True)
        except Exception as exc:
            self._warn(f"could not emit {name}: {exc}")
        self.router.scan_events()

    def _on_signal(self, record: SignalRecord) -> None:
        signals = self.state["signals"]
        signals.append(record.to_dict())
        del signals[:-MAX_SIGNALS]
        self._event("signal", {"signal": record.signal, "source": record.source, "handler": record.handler,
                               "detail": record.detail, "outcome": record.outcome})

    # -- role plans -----------------------------------------------------------------------------
    def _plan(self, session: Dict[str, Any]) -> Dict[str, Any]:
        plan = getattr(self, "_plan_" + str(session["role"]))(session)
        pinned = list(plan.get("pinned") or [])
        pinned.extend(self._pins(str(session["key"])))
        if session.get("baton"):
            pinned.append(("RELAY BATON", str(session["baton"])))
        if session.get("last_error") and int(session.get("attempt") or 1) > 1:
            pinned.append(("PREVIOUS ATTEMPT FAILED", bounded(session["last_error"], 3000)))
        plan["pinned"] = [(title, text) for title, text in pinned if text and str(text).strip()]
        text = factory_roles.OUTPUT_CONTRACTS.get(str(session["role"]), "")
        for key, value in (plan.get("contract_values") or {}).items():
            text = text.replace("{" + key + "}", str(value))
        plan["contract"] = text
        return plan

    def _validator(self, role: str, *options: str) -> List[str]:
        return factory_roles.validation_command(role, *options)

    def _abs_state_dir(self, agent_id: Optional[str]) -> str:
        return self.host.state_dir(str(agent_id))

    def _web_tools(self, *, max_queries: Optional[int] = None) -> Optional[Dict[str, object]]:
        if not self.config.searxng_url and not self.config.enable_fetch:
            return None
        options = dict(self.config.web_tool_options)
        queries = int(options.pop("max_queries", 20)) if max_queries is None else int(max_queries)
        tools: Dict[str, object] = {
            "searxng_url": self.config.searxng_url if queries > 0 else None,
            "enable_fetch": bool(self.config.enable_fetch),
            "max_queries": max(1, queries),
            "max_fetches": int(options.pop("max_fetches", 200)),
        }
        tools.update(options)
        if not tools["searxng_url"] and not tools["enable_fetch"]:
            return None
        return tools

    def _super_prompt(self) -> str:
        text = str(self.data.get("super_prompt") or "")
        keep = []
        for section in re.split(r"(?m)^(?=## )", text):
            heading = section.splitlines()[0].strip().lower() if section.strip() else ""
            if heading.startswith(("## directive", "## auto-detected scope", "## success criteria")):
                keep.append(section.strip())
        return "\n\n".join(keep) or self.config.directive.strip()

    def _max_nodes(self) -> int:
        return factory_roles.metadata_int(self.workspace, "scope", "max_nodes", factory_roles.DEFAULT_MAX_NODES, 1)

    def _phase0_searches(self, exclude: Iterable[str] = ()) -> int:
        excluded = set(exclude)
        total = 0
        for session in self.state["sessions"].values():
            if session["role"] != "orchestrator_research":
                continue
            for agent_id in session["agents"]:
                if agent_id in excluded:
                    continue
                total += _count_lines(os.path.join(self.host.state_dir(agent_id), "research_log.jsonl"))
        return total

    def _research_dirs(self) -> List[str]:
        return [self.host.state_dir(agent_id) for session in self.state["sessions"].values()
                if session["role"] == "orchestrator_research" for agent_id in session["agents"]]

    def _plan_orchestrator_research(self, session: Dict[str, Any]) -> Dict[str, Any]:
        round_number = int(session["context"].get("round") or 1)
        agent_id = str(session["current"])
        remaining = max(0, MAX_PHASE0_SEARCHES - self._phase0_searches(exclude=[agent_id]))
        tools = self._web_tools(max_queries=remaining) if not self.state["flags"].get("search_limit_hit") else None
        options = ["--state-dir", self._abs_state_dir(agent_id)]
        for directory in self._research_dirs():
            if directory != self._abs_state_dir(agent_id):
                options.append(f"--fetch-log={directory}")
        if tools:
            options.append("--require-source-evidence")
        pinned = [("DIRECTIVE (compiled Super Prompt)", self._super_prompt())]
        if round_number > 1:
            pinned.append(("PREVIOUS RESEARCH_VERDICT.json", self._read_text("enterprise_state/RESEARCH_VERDICT.json", 6000)))
            gate = self.state["gates"].get("0") or {}
            failed = [f"{label}: {detail}" for label, ok, detail in gate.get("checks") or [] if not ok]
            if failed:
                pinned.append(("GATE 0 FAILURES", "\n".join(failed)))
        pinned.extend(self._pins("research"))
        return {
            "directive": (f"Phase 0 research, round {round_number}, for the factory directive below. Follow the "
                          "research-commander playbook and the OUTPUT CONTRACT, then finish.\n\nDIRECTIVE:\n"
                          + self.config.directive.strip()),
            "pinned": pinned,
            "writable": factory_roles.role_globs("orchestrator_research"),
            "verify": [self._validator("orchestrator_research", *options)],
            "tools": tools,
            "contract_values": {"min_sources": factory_roles.metadata_int(
                self.workspace, "research", "min_sources", factory_roles.DEFAULT_MIN_SOURCES, 0), "max_queries": remaining},
        }

    def _plan_pm_scope(self, session: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "directive": ("Phase 0 scope validation for the factory directive below. Follow the scope-validator "
                          "playbook (SV1-SV5) and write SCOPE_MANIFEST.json, then finish.\n\nDIRECTIVE:\n"
                          + self.config.directive.strip()),
            "pinned": [("DIRECTIVE (compiled Super Prompt)", self._super_prompt()),
                       ("RESEARCH_MANIFEST.json", self._read_text("enterprise_state/RESEARCH_MANIFEST.json", 15000)),
                       ("STRICT_CONSTRAINTS.json", self._read_text("STRICT_CONSTRAINTS.json", 5000))],
            "writable": factory_roles.role_globs("pm_scope"),
            "verify": [self._validator("pm_scope")],
            "contract_values": {"max_nodes": self._max_nodes()},
        }

    def _plan_judge_probe(self, session: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "directive": ("JUDGE PROBE MANDATE: evaluate the Phase 0 research. Do not research. Count "
                          "RESEARCH_MANIFEST.sources (sources_consulted), list each directive requirement with no "
                          "matching finding (ambiguities_remaining), list each stack technology with no version "
                          "finding (coverage_gaps), and issue the verdict.\n\nDIRECTIVE:\n" + self.config.directive.strip()),
            "pinned": [("RESEARCH_MANIFEST.json", self._read_text("enterprise_state/RESEARCH_MANIFEST.json", 30000)),
                       ("STRICT_CONSTRAINTS.json", self._read_text("STRICT_CONSTRAINTS.json", 6000)),
                       ("SCOPE_MANIFEST.json", self._read_text("enterprise_state/SCOPE_MANIFEST.json", 6000))],
            "writable": [],
            "verify": [],
            "output_schema": factory_roles.judge_output_schema(),
            "output_path": "enterprise_state/RESEARCH_VERDICT.json",
        }

    def _plan_pm_foundation(self, session: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "directive": ("Phase 1 Gate 1 and the pre-mortem: write the stack-specific .gitignore and the adversarial "
                          "PRE_MORTEM.md for the factory directive below, then finish.\n\nDIRECTIVE:\n"
                          + self.config.directive.strip()),
            "pinned": [("DIRECTIVE (compiled Super Prompt)", self._super_prompt()),
                       ("SCOPE_MANIFEST.json", self._read_text("enterprise_state/SCOPE_MANIFEST.json", 6000)),
                       ("RESEARCH_MANIFEST.json", self._read_text("enterprise_state/RESEARCH_MANIFEST.json", 10000))],
            "writable": factory_roles.role_globs("pm_foundation"),
            "verify": [self._validator("pm_foundation")],
        }

    def _flags_text(self) -> str:
        return (f"frontend_only: {bool(self.data.get('frontend_only'))} (Gate 4 contracts "
                f"{'skipped' if self.data.get('frontend_only') else 'required'})\n"
                f"ui_required: {self._ui_required()}\n"
                f"max_nodes: {self._max_nodes()}\n"
                f"python for verify commands: python3 (or {sys.executable})")

    def _plan_orchestrator_dag(self, session: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "directive": ("Phase 1 architecture: build the atomic DAG (dag-architect DA1-DA7) with its rationale and "
                          "the execution plan for the factory directive below, then finish.\n\nDIRECTIVE:\n"
                          + self.config.directive.strip()),
            "pinned": [("FACTORY FLAGS", self._flags_text()),
                       ("SCOPE_MANIFEST.json", self._read_text("enterprise_state/SCOPE_MANIFEST.json", 6000)),
                       ("RESEARCH_MANIFEST.json", self._read_text("enterprise_state/RESEARCH_MANIFEST.json", 10000)),
                       ("STRICT_CONSTRAINTS.json", self._read_text("STRICT_CONSTRAINTS.json", 5000)),
                       ("PRE_MORTEM.md", self._read_text("PRE_MORTEM.md", 8000))],
            "writable": factory_roles.role_globs("orchestrator_dag"),
            "verify": [self._validator("orchestrator_dag")],
            "contract_values": {"max_nodes": self._max_nodes()},
        }

    def _plan_orchestrator_plan_v2(self, session: Dict[str, Any]) -> Dict[str, Any]:
        revision = session["context"].get("mode") == "revision"
        pinned = [("PRE_MORTEM.md", self._read_text("PRE_MORTEM.md", 8000)),
                  ("EXECUTION_PLAN.md", self._read_text("EXECUTION_PLAN.md", 8000)),
                  ("JIRA_DAG.json", self._read_text("enterprise_state/JIRA_DAG.json", 12000))]
        writable = factory_roles.role_globs("orchestrator_plan_v2")
        options: List[str] = []
        if revision:
            pinned.append(("PM_AUDIT_REPORT.json (rejected)", str(self.data.get("last_rejection") or "")))
            pinned.extend(self._pins("revision"))
            writable = writable + ["enterprise_state/JIRA_DAG.json", "DAG_RATIONALE.md", "EXECUTION_PLAN.md"]
            options.append("--revision")
        pinned.extend(self._pins("plan_v2"))
        directive = ("Phase 1 self-patch: read PRE_MORTEM.md and patch EXECUTION_PLAN.md into EXECUTION_PLAN_V2.md, "
                     "mapping every pre-mortem risk to a mitigation, then finish.")
        if revision:
            directive = ("Phase 1 revision after a PM architecture rejection: address every FAIL and required change "
                         "of the PM audit in JIRA_DAG.json, DAG_RATIONALE.md and EXECUTION_PLAN_V2.md, then finish.")
        return {"directive": directive + "\n\nDIRECTIVE:\n" + self.config.directive.strip(), "pinned": pinned,
                "writable": writable, "verify": [self._validator("orchestrator_plan_v2", *options)],
                "contract_values": {"max_nodes": self._max_nodes()}}

    def _plan_pm_audit(self, session: Dict[str, Any]) -> Dict[str, Any]:
        round_number = int(session["context"].get("round") or 1)
        pinned = [("EXECUTION_PLAN_V2.md", self._read_text("EXECUTION_PLAN_V2.md", 10000)),
                  ("JIRA_DAG.json", self._read_text("enterprise_state/JIRA_DAG.json", 12000)),
                  ("DAG_RATIONALE.md", self._read_text("DAG_RATIONALE.md", 6000)),
                  ("RESEARCH_MANIFEST.json", self._read_text("enterprise_state/RESEARCH_MANIFEST.json", 8000))]
        if round_number > 1 and self.data.get("last_rejection"):
            pinned.append(("YOUR PREVIOUS REJECTION (verify the revision fixed it)", str(self.data["last_rejection"])))
        return {
            "directive": (f"Phase 1 Gate 3 architecture audit, round {round_number}: run AA1-AA6 of the "
                          "architecture-auditor playbook against the plan and DAG, write PM_AUDIT_REPORT.json, then "
                          "finish.\n\nDIRECTIVE:\n" + self.config.directive.strip()),
            "pinned": pinned,
            "writable": factory_roles.role_globs("pm_audit"),
            "verify": [self._validator("pm_audit")],
            "tools": self._web_tools(max_queries=10),
        }

    def _plan_pm_contracts(self, session: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "directive": ("Phase 1 Gate 4 contract lock: write openapi.yaml and the data contract for the approved "
                          "architecture, then finish.\n\nDIRECTIVE:\n" + self.config.directive.strip()),
            "pinned": [("EXECUTION_PLAN_V2.md", self._read_text("EXECUTION_PLAN_V2.md", 10000)),
                       ("JIRA_DAG.json", self._read_text("enterprise_state/JIRA_DAG.json", 12000)),
                       ("PM_AUDIT_REPORT.json", self._read_text("enterprise_state/PM_AUDIT_REPORT.json", 6000))],
            "writable": factory_roles.role_globs("pm_contracts"),
            "verify": [self._validator("pm_contracts")],
        }

    def _plan_creative_director(self, session: Dict[str, Any]) -> Dict[str, Any]:
        round_number = int(session["context"].get("round") or 1)
        pinned = [("DIRECTIVE (compiled Super Prompt)", self._super_prompt()),
                  ("SCOPE_MANIFEST.json", self._read_text("enterprise_state/SCOPE_MANIFEST.json", 6000)),
                  ("UI_SPEC.json schema (template)", self._read_text("enterprise_state/UI_SPEC.json", 4000))]
        writable = ["UI_REFERENCES.json", "UI_SPEC_DRAFT.json"]
        if round_number > 1:
            previous = factory_roles.debate_spec_file(round_number - 1)
            pinned.append((f"DELTA_CRITIQUE_{round_number - 1}.json",
                           self._read_text(f"DELTA_CRITIQUE_{round_number - 1}.json", 8000)))
            pinned.append((previous, self._read_text(previous, 12000)))
            writable = ["UI_REFERENCES.json", f"UI_SPEC_V{round_number}.json", f"DELTA_RESPONSE_{round_number}.json"]
        pinned.extend(self._pins("ui"))
        return {
            "directive": (f"Phase 1 UI design, Delta-Debate round {round_number} of {factory_roles.MAX_DEBATE_ROUNDS}: "
                          "follow the ui-scout playbook and the OUTPUT CONTRACT, then finish.\n\nDIRECTIVE:\n"
                          + self.config.directive.strip()),
            "pinned": pinned,
            "writable": writable,
            "verify": [self._validator("creative_director", f"--round={round_number}")],
            "tools": self._web_tools(max_queries=10),
            "contract_values": {"round": round_number},
        }

    def _plan_pm_delta(self, session: Dict[str, Any]) -> Dict[str, Any]:
        round_number = int(session["context"].get("round") or 1)
        spec_file = factory_roles.debate_spec_file(round_number)
        pinned = [(spec_file, self._read_text(spec_file, 15000)),
                  ("SCOPE_MANIFEST.json", self._read_text("enterprise_state/SCOPE_MANIFEST.json", 6000))]
        for previous in range(1, round_number):
            pinned.append((f"DELTA_CRITIQUE_{previous}.json", self._read_text(f"DELTA_CRITIQUE_{previous}.json", 4000)))
        return {
            "directive": (f"Phase 1 Delta-Debate round {round_number}: critique {spec_file} as the PM Node and rule on "
                          "it per the OUTPUT CONTRACT, then finish.\n\nDIRECTIVE:\n" + self.config.directive.strip()),
            "pinned": pinned,
            "writable": [f"DELTA_CRITIQUE_{round_number}.json", "DELTA_RULING.json"],
            "verify": [self._validator("pm_delta", f"--round={round_number}")],
            "contract_values": {"round": round_number, "spec_file": spec_file},
        }

    def _dag(self) -> Any:
        return self._read_json("enterprise_state/JIRA_DAG.json")

    def _node_brief(self, node: Mapping[str, Any]) -> str:
        lines = [f"Node {node['id']}: {node.get('title') or ''}".strip()]
        if node.get("description"):
            lines.append(str(node["description"]))
        lines.append("Acceptance criteria:")
        lines.extend(f"- {item}" for item in node.get("acceptance") or [])
        lines.append("Files this node owns: " + ", ".join(node["files"]))
        if node.get("verify"):
            lines.append("Verify commands: " + "; ".join(json.dumps(command) for command in node["verify"]))
        return "\n".join(lines)

    def _ui_excerpt(self, node: Mapping[str, Any]) -> str:
        spec = self._read_json("enterprise_state/UI_SPEC.json")
        if not isinstance(spec, dict) or not spec.get("pages"):
            return ""
        text = " ".join(str(node.get(key) or "") for key in ("title", "description")).lower()
        text += " " + " ".join(str(item) for item in node.get("acceptance") or []).lower()
        pages = [page for page in spec.get("pages") or [] if isinstance(page, dict)
                 and str(page.get("name") or "").lower() and str(page.get("name")).lower() in text]
        if not pages and str(node.get("squad") or "").lower() != "frontend":
            return ""
        excerpt = {key: spec.get(key) for key in ("design_system", "component_library", "custom_components",
                                                  "animation_library", "animation_tokens", "responsive_breakpoints",
                                                  "accessibility")}
        excerpt["pages"] = pages or spec.get("pages")
        mods = self.data.get("ui_binding_modifications") or []
        if mods:
            excerpt["binding_modifications"] = mods
        return bounded(json.dumps(excerpt, indent=2), 10000)

    def _node_pins(self, node: Mapping[str, Any]) -> List[Tuple[str, str]]:
        from dag_subgraph import SubgraphError, extract_subgraph

        pins: List[Tuple[str, str]] = []
        try:
            subgraph = extract_subgraph(self._dag(), node["id"])
            pins.append(("1-DEGREE SUBGRAPH (dag_subgraph.extract_subgraph)", bounded(json.dumps(subgraph, indent=2), 12000)))
        except (SubgraphError, TypeError, ValueError):
            pass
        pins.append(("ARCHITECTURE_STATE.md", self._read_text("enterprise_state/ARCHITECTURE_STATE.md", 8000)))
        pins.append(("STRICT_CONSTRAINTS.json", self._read_text("STRICT_CONSTRAINTS.json", 6000)))
        excerpt = self._ui_excerpt(node)
        if excerpt:
            pins.append(("UI_SPEC EXCERPT", excerpt))
        for mutation in node.get("mutations") or []:
            pins.append(("CONTRACT MUTATION (binding)", json.dumps(mutation)))
        pins.extend(self._pins(f"node:{node['id']}"))
        return pins

    def _node_file_options(self, node: Mapping[str, Any]) -> List[str]:
        return ["--node", str(node["id"]), *[f"--node-file={pattern}" for pattern in node["files"]]]

    def _evidence_command(self, node: Mapping[str, Any], agent_id: str) -> List[str]:
        command = [sys.executable, os.path.join(protocol_assets.code_root(), "evidence_check.py")]
        for pattern in node["files"]:
            command += ["--data", pattern]
        directories = [self.host.state_dir(a) for a in node.get("agents") or []]
        if self.host.state_dir(agent_id) not in directories:
            directories.append(self.host.state_dir(agent_id))
        for directory in directories:
            command += ["--fetch-log", directory]
        return command + ["--require-name-match"]

    def _node_verify(self, node: Dict[str, Any], role: str, agent_id: str) -> List[List[str]]:
        verify = [list(command) for command in node.get("verify") or []]
        if node["kind"] == "data":
            verify.append(self._evidence_command(node, agent_id))
        verify.append(self._validator(role, *self._node_file_options(node)))
        return verify

    def _node_shared(self, node: Mapping[str, Any]) -> List[str]:
        others = [other for other in self.state["nodes"].values() if other["id"] != node["id"]]
        return [pattern for pattern in node["files"] if any(patterns_overlap([pattern], o["files"]) for o in others)]

    def _plan_grunt(self, session: Dict[str, Any]) -> Dict[str, Any]:
        node = self.state["nodes"][session["context"]["node"]]
        agent_id = str(session["current"])
        if agent_id not in node.setdefault("agents", []):
            node["agents"].append(agent_id)
        pinned = self._node_pins(node)
        if node.get("findings"):
            pinned.append(("RED TEAM FINDINGS TO FIX", bounded(json.dumps(node["findings"], indent=2), 8000)))
        if node.get("failure"):
            pinned.append(("PREVIOUS BUILD FAILURE", bounded(node["failure"], 3000)))
        role = str(session["role"])
        tools = self._web_tools() if role == "grunt_data" else None
        return {
            "directive": f"Build DAG node {node['id']} (attempt {session['context'].get('attempt', 1)}).\n\n"
                         + self._node_brief(node),
            "pinned": pinned,
            "writable": list(node["files"]),
            "verify": self._node_verify(node, role, agent_id),
            "tools": tools,
            "leases": self._node_shared(node),
            "contract_values": {"node": node["id"]},
        }

    _plan_grunt_data = _plan_grunt

    def _plan_staff_engineer(self, session: Dict[str, Any]) -> Dict[str, Any]:
        context = session["context"]
        if context.get("mode") == "integration":
            failures = [item for item in (self.state["integration"][-1]["results"] if self.state["integration"] else [])
                        if not item.get("ok")]
            files = sorted({pattern for node in self.state["nodes"].values() for pattern in node["files"]})
            pinned = [("INTEGRATION FAILURES", bounded(json.dumps(failures, indent=2), 12000)),
                      ("ARCHITECTURE_STATE.md", self._read_text("enterprise_state/ARCHITECTURE_STATE.md", 8000)),
                      ("JIRA_DAG.json", self._read_text("enterprise_state/JIRA_DAG.json", 10000))]
            pinned.extend(self._pins("integration"))
            verify = [list(item["argv"]) for item in failures] or [list(c) for c in self.config.required_verification_commands]
            return {
                "directive": f"Phase 4 integration fix, attempt {context.get('attempt')}: make every failing integration "
                             "command pass without mocks, changing only the node files.",
                "pinned": pinned,
                "writable": files,
                "verify": verify,
                "contract_values": {"node": "the integrated build"},
            }
        node = self.state["nodes"][context["node"]]
        agent_id = str(session["current"])
        if agent_id not in node.setdefault("agents", []):
            node["agents"].append(agent_id)
        pinned = [("AUTOPSY.md", self._read_text("AUTOPSY.md", 10000))] + self._node_pins(node)
        if node.get("findings"):
            pinned.append(("LATEST RED TEAM FINDINGS", bounded(json.dumps(node["findings"], indent=2), 8000)))
        if node.get("failure"):
            pinned.append(("LATEST BUILD FAILURE", bounded(node["failure"], 3000)))
        return {
            "directive": f"Staff Engineer intervention {context.get('staff_round', 1)} on DAG node {node['id']}.\n\n"
                         + self._node_brief(node),
            "pinned": pinned,
            "writable": list(node["files"]),
            "verify": self._node_verify(node, "staff_engineer", agent_id),
            "tools": self._web_tools() if node["kind"] == "data" else None,
            "allowed_actions": list(factory_roles.ROLES["grunt_data" if node["kind"] == "data" else "staff_engineer"].allowed_actions),
            "leases": self._node_shared(node),
            "contract_values": {"node": node["id"]},
        }

    def _plan_red_team(self, session: Dict[str, Any]) -> Dict[str, Any]:
        node = self.state["nodes"][session["context"]["node"]]
        agent_id = str(session["current"])
        strikes = int(node.get("consecutive_strikes") or 0)
        options = ["--node", node["id"], "--state-dir", self._abs_state_dir(agent_id)]
        if strikes >= 2:
            options.append("--require-autopsy")
        pinned = [("NODE UNDER REVIEW", self._node_brief(node))] + self._node_pins(node)
        if node.get("findings"):
            pinned.append(("PREVIOUS REVIEW FINDINGS (RT7: verify they are fixed)", bounded(json.dumps(node["findings"], indent=2), 8000)))
        return {
            "directive": (f"Red Team review {session['context'].get('review_round', 1)} of DAG node {node['id']}: "
                          f"{node.get('title') or ''}. Run RT1-RT9, actually execute the node's verify commands, and "
                          "write the review per the OUTPUT CONTRACT, then finish."),
            "pinned": pinned,
            "writable": factory_roles.role_globs("red_team", node=node["id"]),
            "verify": [self._validator("red_team", *options)],
            "leases": ["RED_TEAM_POC.md"],
            "contract_values": {"node": node["id"], "strikes": strikes},
        }

    def _plan_observer(self, session: Dict[str, Any]) -> Dict[str, Any]:
        current = self._read_text("enterprise_state/ARCHITECTURE_STATE.md", 400_000)
        prior = factory_roles.event_bullets(current)
        statuses = "\n".join(f"- {node['id']}: {node['status']} ({', '.join(node['files'])})"
                             for node in self.state["nodes"].values()) or "(no DAG nodes scheduled yet)"
        pinned = [("FACTORY STATUS", f"phase: {self.state['phase']}\nstep: {self.state['step']}\nnode statuses:\n{statuses}"),
                  ("JIRA_DAG.json", self._read_text("enterprise_state/JIRA_DAG.json", 12000)),
                  ("UI_SPEC.json", self._read_text("enterprise_state/UI_SPEC.json", 6000)),
                  ("openapi.yaml", self._read_text("openapi.yaml", 6000))]
        directive = "Update the global semantic map enterprise_state/ARCHITECTURE_STATE.md (global-cartographer GC1-GC4.5), then finish."
        if session["context"].get("mode") == "blocker":
            blocker = self.state.get("blocker") or {}
            pinned.append(("HAAS BLOCKER (GC5)", json.dumps(blocker, default=str)))
            pinned.append(("AUTOPSY.md", self._read_text("AUTOPSY.md", 8000)))
            pinned.append(("RECOVERY_MANIFEST.json", self._read_text("RECOVERY_MANIFEST.json", 6000)))
            directive = ("GC5 HaaS intercept: record in ARCHITECTURE_STATE.md (Known Issues) the system state, what was "
                         "in progress, what failed and the architectural context a human needs to resolve the blocker, "
                         "then finish.")
        return {
            "directive": directive + "\n\nDIRECTIVE:\n" + self.config.directive.strip(),
            "pinned": pinned,
            "writable": factory_roles.role_globs("observer"),
            "verify": [self._validator("observer", f"--prior-events={prior}")],
        }

    def _plan_delivery(self, session: Dict[str, Any]) -> Dict[str, Any]:
        services = not self.data.get("frontend_only")
        writable = [glob for glob in factory_roles.role_globs("delivery")
                    if services or glob != "docker-compose.prod.yml"]
        last = self.state["integration"][-1] if self.state["integration"] else {}
        verification = "\n".join(f"- PASS {json.dumps(item['argv'])}" for item in last.get("results") or [] if item.get("ok"))
        nodes = "\n".join(f"- {node['id']} {node.get('title') or ''}: {', '.join(node['files'])}"
                          for node in self.state["nodes"].values())
        rule = ("Write docker-compose.prod.yml with a services: section for the project's services."
                if services else "Do not write docker-compose.prod.yml: this project has no services.")
        return {
            "directive": ("Phase 5 delivery (DevSecOps): document and package the verified build for the factory "
                          "directive below, then finish.\n\nDIRECTIVE:\n" + self.config.directive.strip()),
            "pinned": [("DAG NODES AND FILES", nodes), ("PHASE 4 VERIFICATION", verification or "(none recorded)"),
                       ("SCOPE_MANIFEST.json", self._read_text("enterprise_state/SCOPE_MANIFEST.json", 6000))],
            "writable": writable,
            "verify": [self._validator("delivery", *(["--require-compose"] if services else []))],
            "contract_values": {"compose_rule": rule},
        }

    # -- Phase 0 ---------------------------------------------------------------------------------
    def _step_p0_init(self) -> str:
        if not self.data.get("init_done"):
            from taskmanager import StateManager, SwarmLockActive, locked_path

            if shutil.which("git") is None:
                raise FactoryError("git is required by the factory (Gate 1, phase tags and autosave commits)")
            ws = self._ws()
            model = str(self.config.provider_spec["model"])[:200]
            try:
                boot = ws.init(self.config.directive, frontend_only=bool(self.config.frontend_only), model_id=model,
                               skip_preflight=True)
            except SwarmLockActive as exc:
                raise FactoryError(f"another swarm holds .swarm_lock in this workspace: {exc}") from None
            frontend_only = bool(boot["frontend_only"]) if self.config.frontend_only is None else bool(self.config.frontend_only)
            with locked_path(ws.swarm_lock):
                lock = ws._read_lock() or {}
                lock["frontend_only"] = frontend_only
                lock["factory_run_id"] = self.run_id
                StateManager._write_json_unlocked(ws.swarm_lock, lock)
            cap = self._cap()

            def board(state: Dict[str, Any]) -> Dict[str, Any]:
                meta = state.setdefault("metadata", {})
                meta["budget"] = {"max_session_token_burn_usd": float(cap) if cap is not None else 1e9,
                                  "alert_threshold_percent": 80, "hard_kill_on_exceed": cap is not None,
                                  "source": "factory_controller"}
                meta["factory"] = {"run_id": self.run_id, "controller": "factory_controller",
                                   "worker_mode": self.config.worker_mode}
                return state
            ws._update(ws.blackboard, board, dict)
            self.data["frontend_only"] = frontend_only
            self.data["super_prompt"] = boot["super_prompt"]
            self.data["swarm_lock"] = ws._read_lock()
            self.data["init_done"] = True
            self._set_phase("phase_0_research")
            self._event("workspace_initialized", {"frontend_only": frontend_only, "session_id": boot["session_id"],
                                                  "prompt_hash": boot["prompt_hash"]})
        self.state["step"] = "p0.research"
        self._dirty = True
        return "next"

    def _sync_search_counts(self) -> None:
        searches = self._phase0_searches()
        fetches = sum(_count_lines(os.path.join(d, "fetch_log.jsonl")) for d in self._research_dirs())
        ws = self._ws()

        def mutate(manifest: Dict[str, Any]) -> None:
            manifest["search_query_count"] = searches
            manifest["web_fetch_count"] = fetches
        try:
            if os.path.isfile(ws.research_manifest):
                ws._update(ws.research_manifest, mutate, dict)
        except Exception as exc:
            self._warn(f"could not record the search counts: {exc}")
        if searches >= MAX_PHASE0_SEARCHES and not self.state["flags"].get("search_limit_hit"):
            self._emit_signal("PHASE_0_SEARCH_LIMIT_HIT", f"{searches} searches used (limit {MAX_PHASE0_SEARCHES})")
            self.state["flags"]["search_limit_hit"] = True

    def _step_p0_research(self) -> str:
        round_number = int(self.data.get("research_round") or 1)
        key = f"p0.research.{round_number}"
        outcome = self._session(key, "orchestrator_research", task_id=f"research-{round_number}",
                                context={"round": round_number})
        if outcome in ("wait", "blocked"):
            return outcome
        if outcome == "failed":
            return self._role_failure(key, "Phase 0 research")
        self._sync_search_counts()
        self.state["step"] = "p0.judge" if self.data.get("scope_done") else "p0.scope"
        self._dirty = True
        return "next"

    def _step_p0_scope(self) -> str:
        return self._simple_role_step("scope_attempt", "p0.scope", "pm_scope", "scope", "p0.judge",
                                      "Phase 0 scope validation", after=lambda: self.data.__setitem__("scope_done", True))

    def _step_p0_judge(self) -> str:
        round_number = int(self.data.get("research_round") or 1)
        key = f"p0.judge.{round_number}"
        outcome = self._session(key, "judge_probe", task_id=f"judge-{round_number}")
        if outcome in ("wait", "blocked"):
            return outcome
        if outcome == "failed":
            return self._role_failure(key, "The Judge Probe verdict")
        self.state["step"] = "p0.gate"
        self._dirty = True
        return "next"

    def _missing_env_keys(self) -> List[str]:
        manifest = self._read_json("enterprise_state/RESEARCH_MANIFEST.json")
        entries = manifest.get("env_manifest") if isinstance(manifest, dict) else None
        return [str(entry.get("key")) for entry in entries or []
                if isinstance(entry, dict) and entry.get("provided") is False and entry.get("key")]

    def _step_p0_gate(self) -> str:
        result = self._check_gate("0")
        if result.passed:
            self.state["step"] = "p0.tag"
            self._dirty = True
            return "next"
        verdict_data = self._read_json("enterprise_state/RESEARCH_VERDICT.json")
        verdict_data = verdict_data if isinstance(verdict_data, dict) else {}
        verdict = verdict_data.get("verdict")
        missing = self._missing_env_keys()
        if result.exit_code == 2 and missing and verdict == "LOCK_PHASE_0":
            present = [key for key in missing if os.environ.get(key)]
            if present:
                self._mark_env_provided(present, "environment")
                missing = [key for key in missing if key not in present]
                if not missing:
                    return "next"
            return self._ask(
                "env_keys",
                "Phase 0 found environment keys that are not provided: " + ", ".join(missing) + ". Set them as "
                "environment variables for the build (add them to pass_env when tests need them) and answer "
                "'provided'. Do not paste secret values here. Answer 'stop' to halt.",
                keys=missing,
            )
        if verdict == "ESCALATE_TO_L1":
            questions = [str(item) for item in verdict_data.get("ambiguities_remaining") or []][:10]
            return self._ask("research_escalation", "The Judge Probe escalated Phase 0 to you. Open questions:\n"
                             + "\n".join(f"- {item}" for item in questions)
                             + "\nAnswer them (the answer is pinned into the next research round), or 'stop'.")
        allowed = int(self.data.get("expansions_allowed") or MAX_RESEARCH_EXPANSIONS)
        expansions = int(self.data.get("expansions") or 0)
        if expansions < allowed and not self.state["flags"].get("search_limit_hit"):
            self.data["expansions"] = expansions + 1
            self.data["research_round"] = int(self.data.get("research_round") or 1) + 1
            self._event("research_expanded", {"round": self.data["research_round"], "verdict": verdict})
            self.state["step"] = "p0.research"
            self._dirty = True
            return "next"
        failures = self._gate_failures(result)
        return self._ask("research_stalled", f"Phase 0 could not lock after {expansions} research expansion(s). "
                         "Gate 0 failures:\n- " + "\n- ".join(failures[:10])
                         + "\nAnswer with guidance for one more research round, or 'stop'.")

    def _step_p0_tag(self) -> str:
        self._ensure_git()
        self._tag(0)
        return self._boundary("phase_0_research", "phase_1_contract", "p1.foundation")

    # -- Phase 1 -----------------------------------------------------------------------------------
    def _simple_role_step(self, counter: str, prefix: str, role: str, task_id: str, next_step: str, what: str,
                          context: Optional[Mapping[str, object]] = None,
                          after: Optional[Callable[[], None]] = None) -> str:
        attempt = int(self.data.get(counter) or 1)
        key = f"{prefix}.{attempt}"
        outcome = self._session(key, role, task_id=task_id, context=context)
        if outcome in ("wait", "blocked"):
            return outcome
        if outcome == "failed":
            return self._role_failure(key, what)
        if after is not None:
            after()
        self.state["step"] = next_step
        self._dirty = True
        return "next"

    def _gate_step(self, gate: str, counter: str, prefix: str, retry_step: str, next_step: str, what: str) -> str:
        result = self._check_gate(gate)
        if result.passed:
            self.state["step"] = next_step
            self._dirty = True
            return "next"
        failures = self._gate_failures(result)
        attempt = int(self.data.get(counter) or 1)
        if attempt < MAX_GATE_RETRIES:
            self.data[counter] = attempt + 1
            self._pin(f"{prefix}.{attempt + 1}", f"GATE {gate} FAILURES", "\n".join(failures))
            self.state["step"] = retry_step
            return "next"
        return self._ask("gate_failure", f"Gate {gate} ({what}) still fails after {attempt} attempt(s):\n- "
                         + "\n- ".join(failures[:10]) + "\nAnswer with guidance to retry, or 'stop'.",
                         counter=counter, prefix=prefix, step=retry_step)

    def _step_p1_foundation(self) -> str:
        self._ensure_git()
        return self._simple_role_step("foundation_attempt", "p1.foundation", "pm_foundation", "foundation",
                                      "p1.gate1", "The Gate 1 foundation")

    def _step_p1_gate1(self) -> str:
        return self._gate_step("1", "foundation_attempt", "p1.foundation", "p1.foundation", "p1.dag", "git foundation")

    def _step_p1_dag(self) -> str:
        return self._simple_role_step("dag_attempt", "p1.dag", "orchestrator_dag", "dag", "p1.plan_v2", "The DAG")

    def _step_p1_plan_v2(self) -> str:
        return self._simple_role_step("plan_attempt", "p1.plan_v2", "orchestrator_plan_v2", "plan-v2", "p1.gate2",
                                      "EXECUTION_PLAN_V2.md", context={"mode": "plan"})

    def _step_p1_gate2(self) -> str:
        return self._gate_step("2", "plan_attempt", "p1.plan_v2", "p1.plan_v2", "p1.audit", "pre-mortem and plans")

    def _step_p1_audit(self) -> str:
        round_number = int(self.data.get("audit_round") or 1)
        key = f"p1.audit.{round_number}"
        if key not in self.state["sessions"] and round_number > 1:
            self._archive("enterprise_state/PM_AUDIT_REPORT.json", f"PM_AUDIT_REPORT.round{round_number - 1}.json",
                          reset_template="enterprise_state/PM_AUDIT_REPORT.json")
        outcome = self._session(key, "pm_audit", task_id=f"audit-{round_number}", context={"round": round_number})
        if outcome in ("wait", "blocked"):
            return outcome
        if outcome == "failed":
            return self._role_failure(key, "The PM architecture audit")
        report = self._read_json("enterprise_state/PM_AUDIT_REPORT.json")
        report = report if isinstance(report, dict) else {}
        if report.get("overall_verdict") == "APPROVE":
            self.state["step"] = "p1.gate3"
            self._dirty = True
            return "next"
        failed = [f"{step}: {(report.get(step) or {}).get('evidence')}" for step in factory_roles.AUDIT_STEPS
                  if (report.get(step) or {}).get("result") == "FAIL"]
        changes = [str(item) for item in report.get("required_changes") or []]
        reason = "; ".join(failed + [f"required: {item}" for item in changes])[:3900] or "PM audit rejected the architecture"
        self.data["last_rejection"] = bounded(json.dumps(report, indent=2), 6000)
        outcome_record = self._ws().record_pm_rejection(reason)
        self.state["strikes"]["pm_rejections"] = int(outcome_record["pm_rejections"])
        self._event("strike_recorded", {"worker_id": "PM_AUDIT", "count": outcome_record["pm_rejections"],
                                        "description": reason[:500], "kind": "pm_rejection"})
        if outcome_record.get("halted"):
            self._set_blocker("pm_rejections", f"The PM rejected the architecture {outcome_record['pm_rejections']} times",
                              round=round_number)
            self.router.scan_events()
            return "next"
        self.router.scan_events()
        self.data["revision"] = int(self.data.get("revision") or 0) + 1
        self.state["step"] = "p1.revise"
        self._dirty = True
        return "next"

    def _step_p1_revise(self) -> str:
        revision = int(self.data.get("revision") or 1)
        key = f"p1.revise.{revision}"
        outcome = self._session(key, "orchestrator_plan_v2", task_id=f"revision-{revision}", context={"mode": "revision"})
        if outcome in ("wait", "blocked"):
            return outcome
        if outcome == "failed":
            return self._role_failure(key, "The architecture revision")
        result = self._check_gate("2")
        if not result.passed:
            return self._ask("gate_failure", "Gate 2 fails after the architecture revision:\n- "
                             + "\n- ".join(self._gate_failures(result)[:10]) + "\nAnswer with guidance, or 'stop'.",
                             counter="revision", prefix="p1.revise", step="p1.revise")
        self.data["audit_round"] = int(self.data.get("audit_round") or 1) + 1
        self.state["step"] = "p1.audit"
        self._dirty = True
        return "next"

    def _step_p1_gate3(self) -> str:
        result = self._check_gate("3")
        if result.passed:
            self.state["step"] = "p1.contracts"
            self._dirty = True
            return "next"
        round_number = int(self.data.get("audit_round") or 1)
        self.data["audit_round"] = round_number + 1
        self._pin(f"p1.audit.{round_number + 1}", "GATE 3 FAILURES", "\n".join(self._gate_failures(result)))
        if round_number >= 4:
            return self._ask("gate_failure", "Gate 3 keeps failing:\n- " + "\n- ".join(self._gate_failures(result)[:10])
                             + "\nAnswer with guidance, or 'stop'.", counter="audit_round", prefix="p1.audit",
                             step="p1.audit")
        self.state["step"] = "p1.audit"
        return "next"

    def _step_p1_contracts(self) -> str:
        if self.data.get("frontend_only"):
            self.state["step"] = "p1.gate4"
            return "next"
        return self._simple_role_step("contracts_attempt", "p1.contracts", "pm_contracts", "contracts", "p1.gate4",
                                      "The API contract")

    def _step_p1_gate4(self) -> str:
        return self._gate_step("4", "contracts_attempt", "p1.contracts", "p1.contracts", "p1.ui", "contract lint")

    def _ui_required(self) -> bool:
        scope = self._read_json("enterprise_state/SCOPE_MANIFEST.json")
        return not (isinstance(scope, dict) and scope.get("ui_required") is False)

    def _remove(self, relative: str) -> None:
        try:
            os.remove(os.path.join(self.workspace, *relative.split("/")))
        except OSError:
            pass

    def _archive(self, relative: str, name: str, *, reset_template: Optional[str] = None) -> None:
        """Move a round's artifact into .sudarshan/factory/archive so the next session must write a fresh one."""
        source = os.path.join(self.workspace, *relative.split("/"))
        if not os.path.isfile(source):
            return
        archive = os.path.join(self.factory_dir, "archive")
        os.makedirs(archive, exist_ok=True)
        shutil.copy2(source, os.path.join(archive, name))
        if reset_template:
            try:
                template = protocol_assets.load_template_text(reset_template)
            except (OSError, ValueError):
                template = None
            if template is not None:
                with open(source, "w", encoding="utf-8") as handle:
                    handle.write(template)
                return
        self._remove(relative)

    def _step_p1_ui(self) -> str:
        if not self._ui_required():
            self.data["ui_skipped"] = True
            self.state["gates"]["ui-spec"] = {
                "passed": True, "exit_code": 0, "checked_at": _utc(self.clock()), "skipped": True,
                "checks": [["Gate 4b skipped: SCOPE_MANIFEST.ui_required is false", True, ""]],
            }
            self._event("gate_checked", {"gate": "ui-spec", "passed": True, "exit_code": 0, "skipped": True})
            self.state["step"] = "p1.gate_dag"
            self._dirty = True
            return "next"
        round_number = int(self.data.get("debate_round") or 1)
        if (self.data.get("debate_sub") or "cd") == "cd":
            key = f"p1.ui.cd.{round_number}"
            if key not in self.state["sessions"] and round_number > 1:
                self._archive("DELTA_RULING.json", f"DELTA_RULING.round{round_number - 1}.json")
            outcome = self._session(key, "creative_director", task_id=f"ui-round-{round_number}",
                                    context={"round": round_number})
            if outcome in ("wait", "blocked"):
                return outcome
            if outcome == "failed":
                return self._role_failure(key, f"Delta-Debate round {round_number} (Creative Director)")
            self.data["debate_sub"] = "pm"
            self._dirty = True
            return "next"
        key = f"p1.ui.pm.{round_number}"
        outcome = self._session(key, "pm_delta", task_id=f"delta-round-{round_number}", context={"round": round_number})
        if outcome in ("wait", "blocked"):
            return outcome
        if outcome == "failed":
            return self._role_failure(key, f"Delta-Debate round {round_number} (PM critique)")
        critique = self._read_json(f"DELTA_CRITIQUE_{round_number}.json")
        verdict = critique.get("verdict") if isinstance(critique, dict) else None
        self._event("delta_round", {"round": round_number, "verdict": verdict})
        if verdict in factory_roles.RULING_ACCEPT or round_number >= factory_roles.MAX_DEBATE_ROUNDS:
            self.state["step"] = "p1.gate_ui"
        else:
            self.data["debate_round"] = round_number + 1
            self.data["debate_sub"] = "cd"
        self._dirty = True
        return "next"

    def _settle_debate(self, round_number: int, ruling: Mapping[str, object]) -> Dict[str, object]:
        """The controller acts as the Chief Orchestrator's arbiter for an escalated Delta-Debate."""
        critique = self._read_json(f"DELTA_CRITIQUE_{round_number}.json")
        issues = critique.get("issues") if isinstance(critique, dict) else []
        outstanding = [{"section": issue.get("section"), "required_change": issue.get("finding")}
                       for issue in issues or [] if isinstance(issue, dict) and issue.get("severity") in ("BLOCKER", "MAJOR")]
        settled = {
            "verdict": "ACCEPT_WITH_REVISIONS",
            "final_spec_file": factory_roles.debate_spec_file(round_number),
            "debate_rounds_completed": round_number,
            "binding_modifications": list(ruling.get("binding_modifications") or []) + outstanding,
            "escalation_note": (f"Settled by the factory controller (Chief Orchestrator) after round {round_number}: "
                                "the latest spec is locked and every outstanding PM issue is a binding modification "
                                "for the implementers."),
            "escalated_ruling": dict(ruling) or None,
            "settled_by": "factory_controller",
            "settled_at": _utc(self.clock()),
        }
        self._write_json("DELTA_RULING.json", settled)
        self._event("ui_debate_settled", {"round": round_number, "binding_modifications": len(settled["binding_modifications"])})
        return settled

    def _step_p1_gate_ui(self) -> str:
        round_number = int(self.data.get("debate_round") or 1)
        ruling = self._read_json("DELTA_RULING.json")
        ruling = ruling if isinstance(ruling, dict) else {}
        if ruling.get("verdict") not in factory_roles.RULING_ACCEPT:
            ruling = self._settle_debate(round_number, ruling)
        spec_file = str(ruling.get("final_spec_file") or factory_roles.debate_spec_file(round_number))
        if spec_file not in ("UI_SPEC_DRAFT.json", *[f"UI_SPEC_V{n}.json" for n in range(2, 6)]):
            spec_file = factory_roles.debate_spec_file(round_number)
        spec = self._read_json(spec_file)
        if isinstance(spec, dict):
            self._write_json("enterprise_state/UI_SPEC.json", spec)
        self.data["ui_binding_modifications"] = list(ruling.get("binding_modifications") or [])
        result = self._check_gate("ui-spec")
        if result.passed:
            self.state["step"] = "p1.gate_dag"
            self._dirty = True
            return "next"
        failures = self._gate_failures(result)
        if round_number < factory_roles.MAX_DEBATE_ROUNDS:
            self._pin("ui", f"GATE 4B FAILURES AFTER ROUND {round_number}", "\n".join(failures))
            self.data["debate_round"] = round_number + 1
            self.data["debate_sub"] = "cd"
            self.state["step"] = "p1.ui"
            return "next"
        return self._ask("gate_failure", "Gate 4b (UI spec) fails after five Delta-Debate rounds:\n- "
                         + "\n- ".join(failures[:10]) + "\nAnswer with UI direction to run another round, or 'stop'.",
                         counter="debate_round", prefix="p1.ui.cd", step="p1.ui")

    def _step_p1_gate_dag(self) -> str:
        result = self._check_gate("dag")
        if result.passed:
            self.state["step"] = "p1.tag"
            self._dirty = True
            return "next"
        return self._ask("gate_failure", "Gate dag fails:\n- " + "\n- ".join(self._gate_failures(result)[:10])
                         + "\nAnswer with guidance for an architecture revision, or 'stop'.",
                         counter="revision", prefix="p1.revise", step="p1.revise")

    def _step_p1_tag(self) -> str:
        from taskmanager import PhaseTransitionError

        ws = self._ws()
        if (ws._read_lock() or {}).get("phase") != "phase_2_execution":
            try:
                ws.update_phase("phase_2_execution")
            except PhaseTransitionError as exc:
                if not self.data.get("ui_skipped"):
                    raise FactoryError(f"Phase 1 cannot lock: {exc}") from None
                ws.update_phase("phase_2_execution", force=True)
                self._event("phase_forced", {"to": "phase_2_execution", "reason": "Gate 4b skipped (no UI in scope)"})
        self._tag(1)
        return self._boundary("phase_1_contract", "phase_2_execution", "p2.execute")

    # -- blockers (12-strike ceiling, three PM rejections) ------------------------------------------------
    def _set_blocker(self, kind: str, description: str, **detail: object) -> None:
        self.state["blocker"] = {
            "type": kind, "description": description, "since": _utc(self.clock()),
            "observer": "pending" if self.config.observer_llm else "skipped", **detail,
        }
        self._pause_agents(f"{kind} halt")
        self._event("blocker", {"type": kind, "description": description, **detail})
        self._live("BLOCKED_AWAITING_HUMAN", description)
        self._dirty = True

    def _blocker_step(self) -> str:
        blocker = self.state["blocker"]
        if blocker.get("observer") == "pending":
            key = f"observer.blocker.{blocker['type']}.{len(self.state['signals'])}"
            blocker["observer_session"] = blocker.get("observer_session") or key
            outcome = self._session(blocker["observer_session"], "observer", task_id=f"haas-{blocker['type']}",
                                    context={"mode": "blocker"}, max_attempts=1)
            if outcome in ("wait", "blocked"):
                return outcome
            blocker["observer"] = "done" if outcome == "done" else "failed"
            self._dirty = True
        return self._ask_blocker()

    def _ask_blocker(self) -> str:
        blocker = self.state["blocker"]
        if self.state.get("human_request"):
            return "blocked"
        total, _by_phase, _agents = self._refresh_budget()
        snapshot = self._ws().status()
        lines = [f"{blocker['description']}.",
                 f"Session cost so far: ${total:.4f}. Strikes: {snapshot['strikes']} total, "
                 f"{snapshot['staff_interventions']} Staff Engineer intervention(s), {snapshot['pm_rejections']} PM rejection(s).",
                 "RECOVERY_MANIFEST.json records the git state; no workspace file was deleted."]
        if blocker.get("observer") == "done":
            lines.append("The Observer's diagnosis is in enterprise_state/ARCHITECTURE_STATE.md (Known Issues).")
        if blocker["type"] == "12_strike":
            lines.append(f"Recovery options: answer with guidance to reset the strike ledger and retry node "
                         f"{blocker.get('node')}, or 'stop' to halt.")
        else:
            lines.append("Recovery options: answer with architecture guidance to reset the rejection count and revise, "
                         "or 'stop' to halt.")
        return self._ask(str(blocker["type"]), "\n".join(lines), asked_by="observer" if blocker.get("observer") == "done"
                         else "controller", node=blocker.get("node"))

    # -- Phases 2 and 3: DAG nodes ---------------------------------------------------------------------
    def _init_nodes(self) -> None:
        from dag_subgraph import parallel_plan
        from dag_validator import normalize_nodes

        dag = self._dag()
        problems = factory_roles.factory_dag_problems(dag, self.workspace, max_nodes=self._max_nodes())
        if problems:
            raise FactoryError("JIRA_DAG.json is not schedulable: " + "; ".join(problems[:5]))
        nodes, _errors, _warnings = normalize_nodes(dag)
        plan = parallel_plan(dag)
        if plan.unscheduled:
            raise FactoryError(f"DAG nodes cannot be scheduled: {plan.unscheduled_reasons}")
        wave = {str(node_id): index for index, batch in enumerate(plan.batches) for node_id in batch}
        for node in nodes:
            data = node.data
            node_id = str(node.id)
            self.state["nodes"][node_id] = {
                "id": node_id, "title": str(data.get("title") or ""), "description": str(data.get("description") or ""),
                "squad": data.get("squad"), "kind": factory_roles.node_kind(data), "files": factory_roles.node_files(data),
                "verify": [list(c) for c in data.get("verify") or [] if isinstance(c, list)],
                "acceptance": [str(a) for a in data.get("acceptance") or []],
                "deps": [str(d) for d in node.dependencies], "wave": wave.get(node_id, 0), "status": "PENDING",
                "built_once": False, "build_attempt": 0, "review_round": 0, "staff_round": 0,
                "consecutive_strikes": 0, "strikes": 0, "findings": [], "failure": None, "session": None,
                "active": None, "agents": [], "mutations": [], "green_light": None,
            }
        self.state["node_order"] = [str(node_id) for batch in plan.batches for node_id in batch]
        self.data["parallel_plan"] = plan.to_dict()
        try:
            self._ws().parallel_info()
        except Exception:
            pass
        self._event("dag_scheduled", plan.to_dict())
        self._update_baton_nodes()

    def _ordered_nodes(self) -> List[Dict[str, Any]]:
        return [self.state["nodes"][node_id] for node_id in self.state["node_order"]]

    def _resources(self, node: Mapping[str, Any], kind: str) -> List[Tuple[str, str]]:
        if kind == "review":
            return [(p, "r") for p in node["files"]] + [("RED_TEAM_POC.md", "w"),
                                                         (f"enterprise_state/reviews/{node['id']}.json", "w")]
        return [(p, "w") for p in node["files"]]

    def _conflicts(self, node: Mapping[str, Any], resources: Sequence[Tuple[str, str]]) -> bool:
        for other in self.state["nodes"].values():
            if other["id"] == node["id"] or not other.get("session") or not other.get("active"):
                continue
            for pattern, mode in resources:
                for other_pattern, other_mode in self._resources(other, other["active"]):
                    if (mode == "w" or other_mode == "w") and patterns_overlap([pattern], [other_pattern]):
                        return True
        return False

    def _set_node_status(self, node: Dict[str, Any], status: str) -> None:
        node["status"] = status
        self._dirty = True
        legacy = {"DONE": "DONE", "BLOCKED": "BLOCKED", "PENDING": "PENDING"}.get(status, "IN_PROGRESS")
        ws = self._ws()

        def mutate(dag: Dict[str, Any]) -> None:
            for item in dag.get("nodes") or []:
                if isinstance(item, dict) and str(item.get("id")) == node["id"]:
                    item["status"] = legacy
                    if node.get("green_light"):
                        item["green_light"] = node["green_light"]
        try:
            ws._update(ws.jira_dag, mutate, dict)
        except Exception as exc:
            self._warn(f"could not update JIRA_DAG.json: {exc}")
        self._event("node_status", {"node": node["id"], "status": status})
        self._update_baton_nodes()

    def _update_baton_nodes(self) -> None:
        nodes = self.state["nodes"].values()
        completed = [n["id"] for n in nodes if n["status"] == "DONE"]
        failed = [n["id"] for n in nodes if n["status"] == "BLOCKED"]
        pending = [n["id"] for n in nodes if n["status"] not in ("DONE", "BLOCKED")]
        current = next((n["id"] for n in nodes if n.get("session")), None)

        def mutate(baton: Dict[str, Any]) -> None:
            baton.update({"completed_nodes": completed, "failed_nodes": failed, "pending_nodes": pending,
                          "current_task_node_id": current})
        try:
            self._ws()._update_baton(mutate)
        except Exception:
            pass

    def _start_node_session(self, node: Dict[str, Any], kind: str) -> str:
        title = node.get("title") or ""
        if kind == "build":
            node["build_attempt"] += 1
            role = "grunt_data" if node["kind"] == "data" else "grunt"
            key = f"node.{node['id']}.build.{node['build_attempt']}"
            context = {"node": node["id"], "attempt": node["build_attempt"], "title": title}
            status, max_attempts = ("FIXING" if node["built_once"] else "BUILDING"), 1
        elif kind == "staff":
            node["staff_round"] += 1
            role, key = "staff_engineer", f"node.{node['id']}.staff.{node['staff_round']}"
            context = {"node": node["id"], "staff_round": node["staff_round"], "title": title, "mode": "node"}
            status, max_attempts = "STAFF", 1
        else:
            node["review_round"] += 1
            self._archive(f"enterprise_state/reviews/{node['id']}.json",
                          f"review.{node['id']}.{node['review_round'] - 1}.json")
            role, key = "red_team", f"node.{node['id']}.review.{node['review_round']}"
            context = {"node": node["id"], "review_round": node["review_round"], "title": title}
            status, max_attempts = "REVIEWING", MAX_ROLE_ATTEMPTS
        node["session"] = key
        node["active"] = "review" if kind == "review" else "build"
        self._set_node_status(node, status)
        return self._session(key, role, task_id=node["id"], context=context, max_attempts=max_attempts)

    def _poll_node(self, node: Dict[str, Any]) -> str:
        key = node.get("session")
        session = self.state["sessions"].get(key) if key else None
        if session is None:
            return "idle"
        outcome = self._session(key, session["role"], task_id=node["id"], context=session["context"])
        if outcome in ("wait", "blocked"):
            return outcome
        node["session"] = None
        node["active"] = None
        if session["role"] == "red_team":
            return self._on_review(node, outcome, session)
        if outcome == "done":
            node["built_once"] = True
            node["failure"] = None
            self._set_node_status(node, "BUILT")
            return "progress"
        if outcome == "stopped":
            self._set_node_status(node, "FIXING" if node["built_once"] else "PENDING")
            return "progress"
        what = "Staff Engineer fix" if session["role"] == "staff_engineer" else "build"
        node["failure"] = f"{what} attempt failed: {session.get('failure')}"
        return self._strike(node, node["failure"])

    def _strike(self, node: Dict[str, Any], description: str) -> str:
        result = self._ws().record_strike(node["id"], description[:3900])
        node["consecutive_strikes"] = int(result["worker_strikes"])
        node["strikes"] = int(node.get("strikes") or 0) + 1
        self.state["strikes"]["by_worker"][node["id"]] = int(result["worker_strikes"])
        self._event("strike_recorded", {"worker_id": node["id"], "count": result["worker_strikes"],
                                        "description": neutralize(description)[:500]})
        self._set_node_status(node, "NEEDS_STAFF" if result["escalate"] else "FIXING")
        self.router.scan_events()
        return "progress"

    def _staff(self, node: Dict[str, Any]) -> str:
        reason = node.get("failure") or "; ".join(
            f"{f.get('severity')} {f.get('title')}" for f in node.get("findings") or [] if isinstance(f, dict))
        if not node.get("autopsy_appended"):
            self._append_autopsy(node, {"failure_type": "Other", "root_cause": reason or "repeated failures",
                                        "proof_of_concept": "see the node's verify commands and the latest failure",
                                        "attempted_fixes": f"{node['build_attempt']} build attempt(s)",
                                        "resolution_plan": "Staff Engineer to reproduce and repair"}, source="controller")
        node["autopsy_appended"] = False
        summary = f"Staff Engineer escalation for {node['id']} after {node['consecutive_strikes']} strikes: {reason}"
        result = self._ws().record_staff(summary[:3900])
        self.state["strikes"]["staff_interventions"] = int(result["staff_interventions"])
        node["consecutive_strikes"] = 0
        self.state["strikes"]["by_worker"][node["id"]] = 0
        self._event("staff_intervention", {"node": node["id"], "count": result["staff_interventions"],
                                           "ceiling_hit": result["ceiling_hit"]})
        if result["ceiling_hit"]:
            self._set_node_status(node, "BLOCKED")
            self._set_blocker("12_strike", f"12-strike ceiling hit on node {node['id']}: "
                              f"{result['staff_interventions']} Staff Engineer interventions", node=node["id"],
                              recovery_manifest=self._rel(str(result.get("recovery_manifest") or "RECOVERY_MANIFEST.json")))
            self.router.scan_events()
            return "blocked"
        self._set_node_status(node, "STAFF_READY")
        self.router.scan_events()
        return "progress"

    def _append_autopsy(self, node: Mapping[str, Any], autopsy: Mapping[str, object], *, source: str) -> None:
        path = os.path.join(self.workspace, "AUTOPSY.md")
        try:
            with open(path, "r", encoding="utf-8") as handle:
                current = handle.read()
        except OSError:
            current = ""
        template = ""
        try:
            template = protocol_assets.load_template_text("workspace/AUTOPSY.md")
        except (OSError, ValueError):
            pass
        if not current.strip() or current.strip() == template.strip():
            current = "# AUTOPSY - Red Team Failure Analysis\n\nRead by the Staff Engineer before every intervention.\n"
        round_number = len(re.findall(r"(?m)^## Escalation Round ", current)) + 1
        attempted = autopsy.get("attempted_fixes")
        if isinstance(attempted, list):
            attempted = "\n".join(f"- {item}" for item in attempted)
        findings = "; ".join(f"{f.get('severity')} {f.get('title')}" for f in node.get("findings") or [] if isinstance(f, dict))
        section = "\n".join([
            "", f"## Escalation Round {round_number}", "",
            f"- DAG node: {node['id']} {node.get('title') or ''}".rstrip(),
            f"- Workers: {', '.join(node.get('agents') or []) or 'n/a'}",
            f"- Red Team finding: {findings or 'n/a'}",
            f"- Failure type: {autopsy.get('failure_type')}",
            f"- Written by: {source} at {_utc(self.clock())}", "",
            "### Root cause", str(autopsy.get("root_cause") or ""), "",
            "### Proof of concept", "```", str(autopsy.get("proof_of_concept") or ""), "```", "",
            "### Fixes attempted", str(attempted or ""), "",
            "### Staff Engineer resolution plan", str(autopsy.get("resolution_plan") or ""), "",
            "### Contract mutations", str(autopsy.get("contract_mutations") or "none"), "",
        ])
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(current.rstrip("\n") + "\n" + neutralize(section))
        self._event("autopsy_appended", {"node": node["id"], "round": round_number, "source": source})

    def _on_review(self, node: Dict[str, Any], outcome: str, session: Mapping[str, Any]) -> str:
        if outcome == "failed":
            self._set_node_status(node, "BUILT")
            return self._role_failure(str(session["key"]), f"The Red Team review of {node['id']}")
        if outcome == "stopped":
            self._set_node_status(node, "BUILT")
            return "progress"
        review = self._read_json(f"enterprise_state/reviews/{node['id']}.json")
        review = review if isinstance(review, dict) else {}
        for mutation in review.get("contract_mutations") or []:
            if isinstance(mutation, dict):
                self._contract_mutation(node, mutation)
        if review.get("verdict") == "GREEN_LIGHT":
            commit = self._greenlight(node)
            node["green_light"] = {"commit": commit, "at": _utc(self.clock()), "review_round": node["review_round"]}
            node["findings"] = []
            self._set_node_status(node, "DONE")
            self._event("green_light", {"node": node["id"], "commit": commit, "review_round": node["review_round"]})
            return "progress"
        node["findings"] = [f for f in review.get("findings") or [] if isinstance(f, dict)][:20]
        if isinstance(review.get("autopsy"), dict):
            self._append_autopsy(node, review["autopsy"], source=f"red_team {session.get('current')}")
            node["autopsy_appended"] = True
        blocking = [f"{f.get('severity')} {f.get('title')}" for f in node["findings"]
                    if f.get("severity") in factory_roles.BLOCKING_SEVERITIES]
        node["failure"] = None
        return self._strike(node, f"Red Team REJECT (review {node['review_round']}): " + "; ".join(blocking))

    def _node_paths(self, node: Mapping[str, Any]) -> List[str]:
        listing = factory_roles.workspace_files(self.workspace)
        return sorted({path for path in listing for pattern in node["files"] if fnmatch.fnmatchcase(path, pattern)})

    def _greenlight(self, node: Mapping[str, Any], message: Optional[str] = None) -> Optional[str]:
        from safe_edit import GreenlightError, greenlight

        paths = self._node_paths(node) if node.get("files") else []
        if not paths:
            return None
        message = message or f"Red Team green light: {node['id']} {node.get('title') or ''}".strip()
        for attempt in range(3):
            try:
                result = greenlight(paths, message=message, cwd=self.workspace)
                break
            except GreenlightError as exc:
                if "index.lock" in str(exc) and attempt < 2:
                    time.sleep(0.2)
                    continue
                raise FactoryError(f"autosave commit for {node.get('id')} failed: {exc}") from None
        self._event("autosave_commit", {"node": node.get("id"), "commit": result.get("commit"),
                                        "committed": result.get("committed"), "paths": paths[:50]})
        return result.get("commit")  # type: ignore[return-value]

    def _schedule(self, *, review_phase: bool) -> Tuple[bool, bool]:
        progressed = False
        for node in self._ordered_nodes():
            if node.get("session"):
                outcome = self._poll_node(node)
                if outcome == "blocked":
                    return True, True
                progressed = progressed or outcome == "progress"
        for node in self._ordered_nodes():
            if node["status"] == "NEEDS_STAFF":
                progressed = True
                if self._staff(node) == "blocked":
                    return True, True
        running = sum(1 for node in self.state["nodes"].values() if node.get("session"))
        capacity = self.config.max_parallel_workers - running
        for node in self._ordered_nodes():
            if capacity <= 0:
                break
            if node.get("session"):
                continue
            deps = [self.state["nodes"].get(dep) for dep in node["deps"]]
            kind = None
            if node["status"] in ("PENDING", "FIXING") and all(dep and dep["built_once"] for dep in deps):
                kind = "build"
            elif node["status"] == "STAFF_READY":
                kind = "staff"
            elif review_phase and node["status"] == "BUILT" and all(dep and dep["status"] == "DONE" for dep in deps):
                kind = "review"
            if kind is None or self._conflicts(node, self._resources(node, kind)):
                continue
            outcome = self._start_node_session(node, kind)
            progressed = True
            if outcome == "blocked":
                return True, True
            if node.get("session"):
                capacity -= 1
        return progressed, False

    def _node_step_result(self, progressed: bool, blocked: bool) -> str:
        if blocked:
            return "next" if self.state.get("blocker") and not self.state.get("human_request") else "blocked"
        return "next" if progressed else "wait"

    def _step_p2_execute(self) -> str:
        if not self.state["nodes"]:
            self._init_nodes()
        progressed, blocked = self._schedule(review_phase=False)
        if not blocked and all(node["status"] == "BUILT" for node in self.state["nodes"].values()):
            self._tag(2)
            return self._boundary("phase_2_execution", "phase_3_cicd", "p3.review")
        return self._node_step_result(progressed, blocked)

    def _step_p3_review(self) -> str:
        progressed, blocked = self._schedule(review_phase=True)
        if not blocked and all(node["status"] == "DONE" for node in self.state["nodes"].values()):
            self._tag(3)
            return self._boundary("phase_3_cicd", "phase_4_integration", "p4.integration")
        return self._node_step_result(progressed, blocked)

    def _contract_mutation(self, node: Mapping[str, Any], mutation: Mapping[str, object]) -> None:
        record = {
            "id": f"M{len(self.state['contract_mutations']) + 1}",
            "from_node": node["id"],
            "contract": str(mutation.get("contract") or "")[:300],
            "change": str(mutation.get("change") or "")[:1000],
            "affected_nodes": [str(n) for n in mutation.get("affected_nodes") or [] if str(n) in self.state["nodes"]],
            "handled": False,
        }
        self.state["contract_mutations"].append(record)
        self._emit_signal("CONTRACT_MUTATION_EVENT", f"{record['id']} {record['contract']}: {record['change']}"[:900])

    # -- Phase 4: integration in a clean copy -----------------------------------------------------------
    def _integration_commands(self, root: str) -> List[Tuple[str, List[str]]]:
        from quality_gate import detect_verification_commands

        commands: List[Tuple[str, List[str]]] = []
        seen = set()
        for source, items in (("required", [list(c) for c in self.config.required_verification_commands]),
                              ("automatic", detect_verification_commands(root)),
                              ("e2e", [list(c) for c in self.config.e2e_commands])):
            for command in items:
                if tuple(command) not in seen:
                    seen.add(tuple(command))
                    commands.append((source, command))
        return commands

    def _integration(self, attempt: int) -> Dict[str, object]:
        from engine_tools import WorkspaceTools
        from quality_gate import isolated_python_environment, zero_tests_reason

        run_dir = os.path.join(self.factory_dir, "integration", f"{self.run_id}-{attempt}")
        if os.path.exists(run_dir):
            shutil.rmtree(run_dir, ignore_errors=True)
        root = self.workspace

        def ignore(directory: str, names: List[str]) -> List[str]:
            skipped = {"node_modules", "__pycache__", ".git"}
            if os.path.abspath(directory) == root:
                skipped |= {".sudarshan", ".swarm_lock", ".resume_lock"}
            return [name for name in names if name in skipped]

        shutil.copytree(root, run_dir, ignore=ignore, symlinks=True)
        tools = WorkspaceTools(run_dir, pass_env=self.config.pass_env,
                               hidden_env=secret_env_names(self.config.provider_spec, API_KEY_ENV_VAR),
                               command_user=self.config.command_user,
                               home_dir=os.path.join(run_dir, ".home") if self.config.command_user else None)
        if self.config.command_user:
            tools.chown_workspace()
        results: List[Dict[str, object]] = []
        for source, command in self._integration_commands(run_dir):
            entry: Dict[str, object] = {"argv": command, "source": source}
            if any("prism" in os.path.basename(part).lower() for part in command[:3]):
                entry.update({"ok": False, "reason": "mocks are banned in Phase 4 (Prism mock server)"})
                results.append(entry)
                continue
            with isolated_python_environment(tools._uid, tools._gid) as overrides:
                extra = dict(overrides)
                extra.update({"SUDARSHAN_PHASE": "phase_4_integration", "SUDARSHAN_MOCKS_BANNED": "1"})
                try:
                    run = tools.run_command(command, timeout_seconds=self.config.integration_timeout_seconds,
                                            max_output_chars=20_000, policy="operator", extra_env=extra)
                except Exception as exc:
                    entry.update({"ok": False, "reason": f"could not run: {exc}"})
                    results.append(entry)
                    continue
            reason = None
            if run["timed_out"]:
                reason = "timed out"
            elif run["returncode"] != 0:
                reason = f"exit code {run['returncode']}"
            else:
                reason = zero_tests_reason(command, run["returncode"], str(run["stdout"]), str(run["stderr"]))
            entry.update({"ok": reason is None, "reason": reason, "returncode": run["returncode"],
                          "duration_seconds": run["duration_seconds"],
                          "stdout_tail": bounded(run["stdout"], 3000), "stderr_tail": bounded(run["stderr"], 3000)})
            results.append(entry)
        record = {"attempt": attempt, "at": _utc(self.clock()), "copy": self._rel(run_dir),
                  "ok": bool(results) and all(item.get("ok") for item in results), "results": results}
        if not results:
            record["reason"] = "no verification commands were configured or detected"
        write_json_atomic(os.path.join(self.factory_dir, "integration", f"{self.run_id}-{attempt}.json"), record)
        shutil.rmtree(run_dir, ignore_errors=True)
        self.state["integration"].append({key: record[key] for key in ("attempt", "at", "ok", "results")})
        self._event("integration_run", {"attempt": attempt, "ok": record["ok"],
                                        "failed": [item["argv"] for item in results if not item.get("ok")][:5]})
        return record

    def _step_p4_integration(self) -> str:
        attempt = int(self.data.get("integration_attempt") or 1)
        if self.data.get("integration_fix_pending"):
            key = f"p4.fix.{attempt - 1}"
            outcome = self._session(key, "staff_engineer", task_id=f"integration-{attempt - 1}",
                                    context={"mode": "integration", "attempt": attempt - 1}, max_attempts=1)
            if outcome in ("wait", "blocked"):
                return outcome
            self.data["integration_fix_pending"] = False
            self.data["integration_fixed"] = True
        record = self._integration(attempt)
        if record["ok"]:
            if self.data.get("integration_fixed"):
                for node in self._ordered_nodes():
                    self._greenlight(node, message=f"Phase 4 integration fix verified: {node['id']}")
            self._tag(4)
            return self._boundary("phase_4_integration", "phase_5_delivery", "p5.delivery")
        limit = int(self.data.get("integration_limit") or MAX_INTEGRATION_ATTEMPTS)
        if attempt < limit:
            self.data["integration_attempt"] = attempt + 1
            self.data["integration_fix_pending"] = True
            self._dirty = True
            return "next"
        failed = [f"{json.dumps(item['argv'])}: {item.get('reason')}" for item in record["results"] if not item.get("ok")]
        return self._ask("integration", f"Phase 4 integration still fails after {attempt} attempt(s):\n- "
                         + "\n- ".join(failed[:10] or [str(record.get('reason'))])
                         + "\nAnswer with guidance for another Staff Engineer fix, or 'stop'.")

    # -- Phase 5: delivery ---------------------------------------------------------------------------
    def _step_p5_delivery(self) -> str:
        attempt = int(self.data.get("delivery_attempt") or 1)
        key = f"p5.delivery.{attempt}"
        outcome = self._session(key, "delivery", task_id="delivery")
        if outcome in ("wait", "blocked"):
            return outcome
        if outcome == "failed":
            return self._role_failure(key, "Phase 5 delivery")
        node = {"id": "delivery", "title": "README, docs and CI", "files": factory_roles.role_globs("delivery")}
        self._greenlight(node, message="Phase 5 delivery: README, docs and CI")
        self.state["step"] = "p5.report"
        self._dirty = True
        return "next"

    def _copy_evidence(self) -> Dict[str, object]:
        from platform_harness import redact_secrets

        evidence = os.path.join(self.workspace, "evidence")
        os.makedirs(evidence, exist_ok=True)
        copied: List[str] = []

        def clean(text: str) -> str:
            text = redact_secrets(text)
            return text.replace(self.api_key, "[REDACTED]") if self.api_key else text

        for agent in self.state["agents"]:
            source = self.host.state_dir(str(agent["agent_id"]))
            for name in ("research_log.jsonl", "fetch_log.jsonl"):
                path = os.path.join(source, name)
                if not os.path.isfile(path):
                    continue
                target_dir = os.path.join(evidence, str(agent["agent_id"]))
                os.makedirs(target_dir, exist_ok=True)
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    text = clean(handle.read())
                with open(os.path.join(target_dir, name), "w", encoding="utf-8") as handle:
                    handle.write(text)
                copied.append(self._rel(os.path.join(target_dir, name)))
        summary = {"run_id": self.run_id, "copied_at": _utc(self.clock()), "files": copied,
                   "integration": self.state["integration"][-1] if self.state["integration"] else None,
                   "note": "Search and fetch logs of every agent, secret-redacted. Fetched page texts stay in each agent's "
                           ".sudarshan/agents/<id>/fetch_cache (hash-checked by evidence_check)."}
        with open(os.path.join(evidence, "EVIDENCE_INDEX.json"), "w", encoding="utf-8") as handle:
            handle.write(clean(json.dumps(summary, indent=2, default=str)) + "\n")
        self._event("evidence_copied", {"files": len(copied)})
        return summary

    def _step_p5_report(self) -> str:
        ws = self._ws()
        evidence = self._copy_evidence()
        busy = [port for port, hosts in ws.port_status().items() if any(state == "in_use" for state in hosts.values())]
        if busy:
            cleanup = ws.cleanup_ports(busy)
            self._event("ports_cleaned", {"busy": busy, "still_busy": cleanup.get("busy")})
        self._check_gate("ports")
        self._refresh_budget()
        history = self.state["phase_history"]
        if history and history[-1].get("ended_at") is None:
            history[-1]["ended_at"] = _utc(self.clock())
        report = self._completion_report(evidence)
        with open(os.path.join(self.workspace, "COMPLETION_REPORT.md"), "w", encoding="utf-8") as handle:
            handle.write(report)
        self._observer_node()  # before the tag, so the final ARCHITECTURE_STATE.md is in the tagged commit
        self._tag(5)
        self._event("phase_completed", {"phase": "phase_5_delivery"})
        ws.update_phase("completed")
        self._set_phase("completed")
        self.state["completion"] = {"completed_at": _utc(self.clock()), "report": "COMPLETION_REPORT.md",
                                    "summary": f"{len(self.state['nodes'])} DAG node(s) delivered with Red Team green lights"}
        self._set_status("COMPLETED")
        self.state["step"] = "done"
        self._emit_signal("TASK_COMPLETE", f"factory run {self.run_id} delivered; see COMPLETION_REPORT.md")
        self._event("completed", {"summary": self.state["completion"]["summary"], "report": "COMPLETION_REPORT.md",
                                  "cost_usd": self.state["budget"].get("spent_usd")})
        self._live("COMPLETED", "factory run completed")
        return "done"

    def _step_done(self) -> str:
        return "done"

    def _completion_report(self, evidence: Mapping[str, object]) -> str:
        state = self.state
        budget = state["budget"]
        ledger = self.ledger()
        summary = ledger.summary() if ledger is not None else None
        lines = ["# Sudarshan Factory Completion Report", "", "## Summary", "",
                 f"- Directive: {neutralize(self.config.directive.strip())[:2000]}",
                 f"- Run id: {state['run_id']}", "- Status: COMPLETED",
                 f"- Started: {state.get('created_at')}", f"- Completed: {_utc(self.clock())}",
                 f"- Model: {self.config.provider_spec.get('model')} (one model for every role)",
                 f"- DAG nodes delivered: {len(state['nodes'])}, all with a Red Team GREEN_LIGHT",
                 f"- Agents: {len(state['agents'])}; relays: {sum(int(s.get('relay') or 0) for s in state['sessions'].values())}",
                 "", "## Phases", "", "| Phase | Started | Ended | Duration (s) |", "|---|---|---|---|"]
        for entry in state["phase_history"]:
            duration = ""
            try:
                start = datetime.fromisoformat(str(entry["started_at"]))
                end = datetime.fromisoformat(str(entry.get("ended_at") or _utc(self.clock())))
                duration = f"{(end - start).total_seconds():.1f}"
            except (KeyError, ValueError):
                pass
            lines.append(f"| {entry['phase']} | {entry.get('started_at')} | {entry.get('ended_at')} | {duration} |")
        lines += ["", "## Gates", "", "| Gate | Result | Exit code | Checked at |", "|---|---|---|---|"]
        for gate in ("0", "1", "2", "3", "4", "ui-spec", "dag", "ports"):
            record = state["gates"].get(gate)
            if record:
                result = "SKIPPED" if record.get("skipped") else ("PASS" if record.get("passed") else "FAIL")
                lines.append(f"| {gate} | {result} | {record.get('exit_code')} | {record.get('checked_at')} |")
        lines += ["", "## DAG nodes", "", "| Node | Kind | Status | Strikes | Green light commit |", "|---|---|---|---|---|"]
        for node in self._ordered_nodes():
            commit = (node.get("green_light") or {}).get("commit") or ""
            lines.append(f"| {node['id']} | {node['kind']} | {node['status']} | {node.get('strikes', 0)} | {str(commit)[:12]} |")
        lines += ["", "## Agents", "", "| Agent | Role | Task | Status | Steps | Cost (USD) |", "|---|---|---|---|---|---|"]
        by_role: Dict[str, float] = {}
        for agent in state["agents"]:
            cost = float(agent.get("cost_usd") or 0.0)
            by_role[str(agent["role"])] = by_role.get(str(agent["role"]), 0.0) + cost
            lines.append(f"| {agent['agent_id']} | {agent['role']} | {neutralize(agent.get('task') or '')[:60]} | "
                         f"{agent.get('status')} | {agent.get('steps', 0)} | {cost:.6f} |")
        lines += ["", "## Invoice", "",
                  f"- Ledger: {budget.get('ledger_path') or ('none (costs from engine usage)' if self.config.pricing else 'none (no pricing configured)')}",
                  f"- Total spend for this run: ${float(budget.get('spent_usd') or 0):.6f}"
                  + (f" of a ${float(budget['cap_usd']):.2f} cap" if budget.get("cap_usd") else " (no cap)")]
        if summary is not None:
            lines.append(f"- Ledger totals (all runs): ${summary['spent_usd']:.6f} spent, {summary['calls']} call(s)")
        lines += ["", "| Phase | Cost (USD) |", "|---|---|"]
        for phase in PHASES:
            lines.append(f"| {phase} | {float((budget.get('by_phase') or {}).get(phase, 0.0)):.6f} |")
        lines += ["", "| Role | Cost (USD) |", "|---|---|"]
        for role, cost in sorted(by_role.items(), key=lambda item: -item[1]):
            lines.append(f"| {role} | {cost:.6f} |")
        snapshot = self._ws().status()
        lines += ["", "## Strike ledger", "",
                  f"- Grunt strikes: {snapshot['strikes']}", f"- Staff Engineer interventions: {snapshot['staff_interventions']}",
                  f"- PM rejections: {snapshot['pm_rejections']}", "", "## Verification", ""]
        last = state["integration"][-1] if state["integration"] else {"results": []}
        for item in last.get("results") or []:
            lines.append(f"- {'PASS' if item.get('ok') else 'FAIL'} ({item.get('source')}): `{json.dumps(item.get('argv'))}`"
                         + (f" ({item.get('duration_seconds')}s)" if item.get("duration_seconds") is not None else ""))
        lines += ["", "## Evidence", "",
                  f"- evidence/EVIDENCE_INDEX.json lists {len(evidence.get('files') or [])} search and fetch log(s).",
                  "- Red Team reviews: enterprise_state/reviews/; Phase 4 runs: .sudarshan/factory/integration/;",
                  "  factory events: .sudarshan/factory/events.jsonl; phase tags: sudarshan/phase0-complete ... phase5-complete."]
        mods = self.data.get("ui_binding_modifications") or []
        if mods:
            lines += ["", "## Binding UI modifications (from the Delta-Debate)", ""]
            lines += [f"- {neutralize(json.dumps(item))[:300]}" for item in mods[:20]]
        return "\n".join(lines) + "\n"

    # -- signal handlers (names come from the host contract's signal registry) ------------------------------
    def spawn_observer(self, record: SignalRecord) -> str:
        """HAAS_REQUEST: run observer.py now; with observer_llm, the observer role diagnoses the blocker first."""
        self._observer_node()
        blocker = self.state.get("blocker")
        if blocker and blocker.get("observer") == "pending":
            return f"observer.py ran; the observer role will diagnose the {blocker['type']} blocker"
        return "observer.py ran"

    def resume_orchestrator(self, record: SignalRecord) -> str:
        """RELAY_BATON: consume a pending baton; the controller is the orchestrator and keeps running."""
        baton = self._read_json("enterprise_state/BATON_STATE.json")
        if not isinstance(baton, dict) or baton.get("status") != "RELAY_PENDING":
            return "ignored: no pending relay baton"
        try:
            outcome = self._ws().resume(consume_human_input=False)
        except Exception as exc:
            return f"resume failed: {exc}"
        blocker = self.state.get("blocker")
        if blocker and blocker.get("type") == "cli_failure":
            self.state["blocker"] = None
        return f"baton consumed ({outcome.get('status')}, relay #{outcome.get('relay_count')})"

    def spawn_judge_probe(self, record: SignalRecord) -> str:
        self.state["flags"]["judge_ready"] = True
        self._dirty = True
        return "judge probe runs after the scope validation"

    def notify_l1(self, record: SignalRecord) -> str:
        blocker = self.state.get("blocker")
        if record.signal == "L1_ESCALATION" and blocker:
            if blocker.get("observer") == "pending":
                return "deferred: the human request follows the observer attempt"
            if not self.state.get("human_request"):
                self._ask_blocker()
            return "human request raised for the blocker"
        if self.notifier is not None:
            try:
                self.notifier.send(f"Sudarshan factory {record.signal}", f"{record.signal}: {record.detail}",
                                   level="warning" if "BUDGET" in record.signal or "SEARXNG" in record.signal else "info")
            except Exception:
                pass
            return "operator notified"
        return "recorded (no notifier configured)"

    def halt_swarm(self, record: SignalRecord) -> str:
        """BUDGET_EXCEEDED: verified against the factory's own budget view before anything stops."""
        flagged = self.state["flags"].get("budget_blocked")
        legacy = None
        try:
            legacy = self._ws().check_budget(emit=False)
        except Exception:
            pass
        if not flagged and not (legacy and legacy.get("status") == "EXCEEDED"):
            return "ignored: the factory ledger shows budget remaining"
        self._pause_agents("budget exceeded")
        try:
            self._ws().serialize_baton("HALTED", "budget_exceeded")
        except Exception:
            pass
        if not self.state.get("human_request"):
            cap = self._cap()
            self._ask("budget", f"The budget is exhausted ({record.detail}). Answer 'raise <new total USD>' to continue"
                      + (f" (current cap ${cap:.2f})" if cap is not None else "") + ", or 'stop'.",
                      session=(flagged or {}).get("session"), phase=(flagged or {}).get("phase"))
        return "workers stopped; operator asked to raise the budget or stop"

    def deliver_completion_report(self, record: SignalRecord) -> str:
        if self.state.get("phase") != "completed" or not record.source.endswith("factory_controller"):
            return "ignored: the factory has not completed"
        ws = self._ws()
        from taskmanager import locked_path

        with locked_path(ws.swarm_lock):
            try:
                os.remove(ws.swarm_lock)
            except FileNotFoundError:
                pass
        if self.notifier is not None:
            try:
                self.notifier.send("Sudarshan factory TASK_COMPLETE",
                                   f"Run {self.run_id} completed. Report: {os.path.join(self.workspace, 'COMPLETION_REPORT.md')}")
            except Exception:
                pass
        return ".swarm_lock removed; COMPLETION_REPORT.md delivered"

    def spawn_staff_engineer(self, record: SignalRecord) -> str:
        worker = (record.detail.split() or [""])[0]
        node = self.state["nodes"].get(worker)
        if node is None:
            return f"ignored: {worker or 'unknown worker'} is not a DAG node"
        if node["status"] in ("NEEDS_STAFF", "STAFF_READY", "STAFF", "DONE", "BLOCKED"):
            return f"staff engineer already scheduled for {worker}"
        if int(node.get("consecutive_strikes") or 0) < 3:
            return f"ignored: {worker} has fewer than 3 consecutive strikes"
        self._set_node_status(node, "NEEDS_STAFF")
        return f"staff engineer scheduled for {worker}"

    def halt_and_escalate(self, record: SignalRecord) -> str:
        if int(self.state["strikes"].get("staff_interventions") or 0) < 4:
            return "ignored: the controller counts fewer than 4 Staff Engineer interventions"
        if not self.state.get("blocker"):
            self._set_blocker("12_strike", "12-strike ceiling hit", node=None)
        self._pause_agents("12-strike ceiling")
        return "swarm halted; RECOVERY_MANIFEST.json written by taskmanager"

    def _force_research_stop(self, flag: str) -> str:
        if self.state.get("phase") != "phase_0_research" or not str(self.state.get("step", "")).startswith("p0."):
            return "ignored: not in Phase 0"
        self.state["flags"][flag] = True
        stopped = []
        for session in self.state["sessions"].values():
            if session["role"] == "orchestrator_research" and session.get("status") == "running":
                session["force_stopped"] = True
                if session.get("current") and self.host.request_stop(str(session["current"])):
                    stopped.append(str(session["current"]))
        self._dirty = True
        return "research stopped; scope, judge and Gate 0 run next" if stopped else "no research session to stop; Gate 0 runs next"

    def force_gate_0(self, record: SignalRecord) -> str:
        self.state["flags"]["search_limit_hit"] = True
        return self._force_research_stop("search_limit_hit")

    def force_gate_check(self, record: SignalRecord) -> str:
        try:
            self._ws().merge_blackboard({"blocker_description": "Phase timeout: gate check forced"}, status=None)
        except Exception:
            pass
        return self._force_research_stop("phase_timeout")

    def halt_downstream_squads(self, record: SignalRecord) -> str:
        """CONTRACT_MUTATION_EVENT: stop and re-sync only the nodes that consume the changed contract."""
        pending = [m for m in self.state["contract_mutations"] if not m.get("handled")]
        if not pending:
            return "ignored: no recorded contract mutation"
        touched = set()
        for mutation in pending:
            mutation["handled"] = True
            source = self.state["nodes"].get(mutation["from_node"])
            affected = set(mutation.get("affected_nodes") or [])
            affected |= {n["id"] for n in self.state["nodes"].values() if source and source["id"] in n["deps"]}
            for node_id in sorted(affected):
                node = self.state["nodes"].get(node_id)
                if node is None:
                    continue
                node.setdefault("mutations", []).append({k: mutation[k] for k in ("id", "contract", "change", "from_node")})
                session = self.state["sessions"].get(node.get("session") or "")
                if session and session.get("status") == "running" and session.get("current"):
                    self.host.request_stop(str(session["current"]))
                elif node["status"] == "DONE":
                    self._set_node_status(node, "BUILT")
                touched.add(node_id)
        self._dirty = True
        return f"re-synced downstream node(s): {', '.join(sorted(touched)) or 'none'}"


def write_inbox(workspace: str, message: Mapping[str, object]) -> str:
    """Write ``.sudarshan/factory/inbox/<epoch_ms>-<random>.json`` atomically; returns the path."""
    inbox = os.path.join(os.path.abspath(workspace), FACTORY_DIR, "inbox")
    os.makedirs(inbox, exist_ok=True)
    path = os.path.join(inbox, f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}.json")
    write_json_atomic(path, dict(message))
    return path


def read_status(workspace: str) -> Optional[Dict[str, object]]:
    """controller_state.json of a workspace, or None."""
    try:
        with open(os.path.join(os.path.abspath(workspace), FACTORY_DIR, "controller_state.json"), "r",
                  encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _count_lines(path: str) -> int:
    try:
        with open(path, "rb") as handle:
            return sum(1 for line in handle if line.strip())
    except OSError:
        return 0


# ---------------------------------------------------------------------------
# command line

EXIT_FOR_STATUS = {"COMPLETED": 0, "HALTED": 4, "WAITING_HUMAN": 5, "FAILED": 6, "PAUSED": 7, "RUNNING": 7}


def _api_key(args: argparse.Namespace, provider_spec: Mapping[str, object]) -> Optional[str]:
    import providers

    name = args.api_key_env or provider_spec.get("api_key_env")
    if not name:
        try:
            name = providers.resolve_preset(str(provider_spec.get("kind") or "")).api_key_env
        except ValueError:
            name = None
    return os.environ.get(str(name)) if name else None


def _summary(state: Mapping[str, object]) -> str:
    lines = [f"run {state.get('run_id')}: {state.get('status')} in {state.get('phase')} (step {state.get('step')})"]
    request = state.get("human_request")
    if isinstance(request, dict):
        lines.append(f"waiting for an answer ({request.get('kind')}): {request.get('question')}")
    budget = state.get("budget") if isinstance(state.get("budget"), dict) else {}
    lines.append(f"spend ${float(budget.get('spent_usd') or 0):.4f}" + (
        f" of ${float(budget['cap_usd']):.2f}" if budget.get("cap_usd") else ""))
    agents = state.get("agents") if isinstance(state.get("agents"), list) else []
    lines.append(f"agents: {len(agents)}; gates passed: "
                 + ", ".join(g for g, r in (state.get("gates") or {}).items() if isinstance(r, dict) and r.get("passed")))
    if state.get("last_error"):
        lines.append(f"last error: {state.get('last_error')}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="factory_controller", description="Run the Sudarshan factory controller")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="start (or continue) a factory run from a JSON config")
    run.add_argument("--config", required=True)
    run.add_argument("--max-runtime", type=float)
    run.add_argument("--api-key-env")
    resume = sub.add_parser("resume", help="resume the factory run saved in a workspace")
    resume.add_argument("--workspace", required=True)
    resume.add_argument("--max-runtime", type=float)
    resume.add_argument("--api-key-env")
    status = sub.add_parser("status", help="print the controller state")
    status.add_argument("--workspace", required=True)
    status.add_argument("--json", action="store_true")
    answer = sub.add_parser("answer", help="answer the pending human request")
    answer.add_argument("--workspace", required=True)
    answer.add_argument("text")
    stop = sub.add_parser("stop", help="ask a running controller to pause")
    stop.add_argument("--workspace", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            state = read_status(args.workspace)
            if state is None:
                print("no factory run in this workspace", file=sys.stderr)
                return 1
            print(json.dumps(state, indent=2) if args.json else _summary(state))
            return 0
        if args.command == "answer":
            if read_status(args.workspace) is None:
                print("no factory run in this workspace", file=sys.stderr)
                return 1
            print(write_inbox(args.workspace, {"type": "answer", "text": args.text}))
            return 0
        if args.command == "stop":
            print(write_inbox(args.workspace, {"type": "stop"}))
            return 0
        if args.command == "run":
            with open(args.config, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            config = FactoryConfig.from_dict(data)
            controller = FactoryController(config, api_key=_api_key(args, config.provider_spec))
        else:
            saved = read_status(args.workspace)
            if saved is None:
                print("no factory run in this workspace", file=sys.stderr)
                return 1
            with open(os.path.join(os.path.abspath(args.workspace), FACTORY_DIR, "config.json"), "r",
                      encoding="utf-8") as handle:
                spec = json.load(handle).get("provider_spec") or {}
            controller = FactoryController.load(args.workspace, api_key=_api_key(args, spec))
        state = controller.run(max_runtime_seconds=args.max_runtime)
    except (OSError, ValueError, FactoryError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(_summary(state))
    return EXIT_FOR_STATUS.get(str(state.get("status")), 6)


__all__ = [
    "DEFAULT_PHASE_SHARES",
    "FactoryBusyError",
    "FactoryConfig",
    "FactoryController",
    "FactoryError",
    "PHASES",
    "main",
    "patterns_overlap",
    "read_status",
    "write_inbox",
]


if __name__ == "__main__":
    raise SystemExit(main())
