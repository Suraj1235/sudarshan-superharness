#!/usr/bin/env python3
"""
SUDARSHAN — Task Manager Toolkit (taskmanager.py)

Deterministic, stdlib-only tools for the multi-agent factory protocol.  The
library API is :class:`TaskWorkspace` (one instance per workspace root); the
command line is a thin wrapper around it.

Usage:
    python3 taskmanager.py --init "Build an AI dating platform"
    python3 taskmanager.py --resume
    python3 taskmanager.py --check-gate 1
    python3 taskmanager.py --status
    python3 taskmanager.py --abort
    python3 taskmanager.py --record-strike grunt_SETUP "npm install failed"
    python3 taskmanager.py --invoice
    python3 taskmanager.py --cleanup-ports

Every command runs once and exits.  Structured events for every
``[SYSTEM: <NAME>]`` signal are appended to ``enterprise_state/EVENTS.jsonl``.

Dependencies: Python 3.9+ stdlib only (zero external packages).
"""

from __future__ import annotations

import argparse
import errno
import glob
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.error import URLError
from urllib.parse import urlparse

from dag_subgraph import parallel_plan
from dag_validator import normalize_nodes, validate as validate_dag_structure
from protocol_assets import (
    install_required_templates,
    load_template_json,
    load_template_text,
    load_version,
    template_path,
)
from safe_edit import acquire_lock, release_lock


def ensure_utf8_stdio():
    """Fix Windows console encoding at CLI runtime without mutating import-time streams."""
    if sys.platform != "win32":
        return
    import io

    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "buffer"):
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")


# ═══════════════════════════════════════════════════════════════
# CONFIGURATION
# ═══════════════════════════════════════════════════════════════
PROTOCOL_VERSION = load_version()

# Legacy module-level paths (computed from WORKSPACE_ROOT at import).  The CLI
# re-points them for --workspace; TaskWorkspace computes its own paths.
WORKSPACE_ROOT = os.environ.get("SUDARSHAN_WORKSPACE", os.getcwd())
ENTERPRISE_STATE = os.path.join(WORKSPACE_ROOT, "enterprise_state")
ISOLATED_TASKS = os.path.join(WORKSPACE_ROOT, "isolated_tasks")
SWARM_LOCK = os.path.join(WORKSPACE_ROOT, ".swarm_lock")
RESUME_LOCK = os.path.join(WORKSPACE_ROOT, ".resume_lock")
JIRA_DAG = os.path.join(ENTERPRISE_STATE, "JIRA_DAG.json")
STRIKE_LEDGER = os.path.join(ENTERPRISE_STATE, "STRIKE_LEDGER.json")
BATON_STATE = os.path.join(ENTERPRISE_STATE, "BATON_STATE.json")
BLACKBOARD = os.path.join(ENTERPRISE_STATE, "BLACKBOARD_STATUS.json")
ARCHITECTURE_STATE = os.path.join(ENTERPRISE_STATE, "ARCHITECTURE_STATE.md")
RESEARCH_MANIFEST = os.path.join(ENTERPRISE_STATE, "RESEARCH_MANIFEST.json")
RESEARCH_VERDICT = os.path.join(ENTERPRISE_STATE, "RESEARCH_VERDICT.json")
SUPER_PROMPT_MUTATIONS = os.path.join(ENTERPRISE_STATE, "SUPER_PROMPT_MUTATIONS.json")
SCOPE_MANIFEST = os.path.join(ENTERPRISE_STATE, "SCOPE_MANIFEST.json")
UI_SPEC = os.path.join(ENTERPRISE_STATE, "UI_SPEC.json")
PM_AUDIT_REPORT = os.path.join(ENTERPRISE_STATE, "PM_AUDIT_REPORT.json")
EVENTS_LOG = os.path.join(ENTERPRISE_STATE, "EVENTS.jsonl")
HUMAN_INPUT = os.path.join(ISOLATED_TASKS, "HUMAN_INPUT.txt")
LIVE_STATUS = os.path.join(ISOLATED_TASKS, "live_status.json")


def _set_workspace_globals(root: str) -> None:
    """Re-point the legacy module-level paths (used by the CLI for --workspace)."""
    global WORKSPACE_ROOT, ENTERPRISE_STATE, ISOLATED_TASKS, SWARM_LOCK, RESUME_LOCK
    global JIRA_DAG, STRIKE_LEDGER, BATON_STATE, BLACKBOARD, ARCHITECTURE_STATE
    global RESEARCH_MANIFEST, RESEARCH_VERDICT, SUPER_PROMPT_MUTATIONS, SCOPE_MANIFEST
    global UI_SPEC, PM_AUDIT_REPORT, EVENTS_LOG, HUMAN_INPUT, LIVE_STATUS
    WORKSPACE_ROOT = os.path.abspath(root)
    ENTERPRISE_STATE = os.path.join(WORKSPACE_ROOT, "enterprise_state")
    ISOLATED_TASKS = os.path.join(WORKSPACE_ROOT, "isolated_tasks")
    SWARM_LOCK = os.path.join(WORKSPACE_ROOT, ".swarm_lock")
    RESUME_LOCK = os.path.join(WORKSPACE_ROOT, ".resume_lock")
    JIRA_DAG = os.path.join(ENTERPRISE_STATE, "JIRA_DAG.json")
    STRIKE_LEDGER = os.path.join(ENTERPRISE_STATE, "STRIKE_LEDGER.json")
    BATON_STATE = os.path.join(ENTERPRISE_STATE, "BATON_STATE.json")
    BLACKBOARD = os.path.join(ENTERPRISE_STATE, "BLACKBOARD_STATUS.json")
    ARCHITECTURE_STATE = os.path.join(ENTERPRISE_STATE, "ARCHITECTURE_STATE.md")
    RESEARCH_MANIFEST = os.path.join(ENTERPRISE_STATE, "RESEARCH_MANIFEST.json")
    RESEARCH_VERDICT = os.path.join(ENTERPRISE_STATE, "RESEARCH_VERDICT.json")
    SUPER_PROMPT_MUTATIONS = os.path.join(ENTERPRISE_STATE, "SUPER_PROMPT_MUTATIONS.json")
    SCOPE_MANIFEST = os.path.join(ENTERPRISE_STATE, "SCOPE_MANIFEST.json")
    UI_SPEC = os.path.join(ENTERPRISE_STATE, "UI_SPEC.json")
    PM_AUDIT_REPORT = os.path.join(ENTERPRISE_STATE, "PM_AUDIT_REPORT.json")
    EVENTS_LOG = os.path.join(ENTERPRISE_STATE, "EVENTS.jsonl")
    HUMAN_INPUT = os.path.join(ISOLATED_TASKS, "HUMAN_INPUT.txt")
    LIVE_STATUS = os.path.join(ISOLATED_TASKS, "live_status.json")


MAX_STRIKES_PER_GRUNT = 3
MAX_STAFF_INTERVENTIONS = 4
MAX_PM_REJECTIONS = 3
ZOMBIE_TIMEOUT_SECONDS = 900

# Phase 0 research limits
MIN_SOURCES = 10
MAX_SEARCH_QUERIES = 40
MAX_PHASE_0_DURATION_SECONDS = 3600
DEFAULT_MAX_SCOPE_NODES = 15

RESUME_LOCK_STALE_SECONDS = 300
MIN_PLAN_CHARS = 200
MAX_GATE_FILE_BYTES = 5_000_000
SPECTRAL_TIMEOUT_SECONDS = 180
SPECTRAL_PACKAGE = "@stoplight/spectral-cli@6"
KILL_PORT_PACKAGE = "kill-port@2"
DEV_PORTS = (3000, 3001, 4000, 5000, 5173, 8000)  # 8080 is reserved for SearXNG
PORT_HOSTS = ("127.0.0.1", "::1")
EXIT_ESCALATED = 4

RESEARCH_VERDICTS = ("LOCK_PHASE_0", "EXPAND_RESEARCH", "ESCALATE_TO_L1")
RULING_PASS = ("ACCEPT", "ACCEPT_WITH_MODS", "ACCEPT_WITH_REVISIONS")
RULING_ESCALATE = "ESCALATE_TO_ORCHESTRATOR"


# ═══════════════════════════════════════════════════════════════
# PHASE DEFINITIONS (Canonical — single source of truth)
# The string values here ARE the values stored in .swarm_lock["phase"].
# ═══════════════════════════════════════════════════════════════
class Phase(Enum):
    PHASE_0_RESEARCH   = "phase_0_research"
    PHASE_1_CONTRACT   = "phase_1_contract"
    PHASE_2_EXECUTION  = "phase_2_execution"
    PHASE_3_CICD       = "phase_3_cicd"
    PHASE_4_INTEGRATION = "phase_4_integration"
    PHASE_5_DELIVERY   = "phase_5_delivery"
    COMPLETED           = "completed"
    HALTED              = "halted"


PHASE_VALUES = tuple(phase.value for phase in Phase)
PHASE_ORDER = (
    Phase.PHASE_0_RESEARCH.value,
    Phase.PHASE_1_CONTRACT.value,
    Phase.PHASE_2_EXECUTION.value,
    Phase.PHASE_3_CICD.value,
    Phase.PHASE_4_INTEGRATION.value,
    Phase.PHASE_5_DELIVERY.value,
    Phase.COMPLETED.value,
)
TERMINAL_PHASES = (Phase.COMPLETED.value, Phase.HALTED.value)

# Zombie grace periods per phase (HEARTBEAT.md Check 1).
PHASE_GRACE_SECONDS = {
    "phase_0_research": 900,
    "phase_1_contract": 900,
    "phase_2_execution": 900,
    "phase_3_cicd": 900,
    "phase_4_integration": 900,
    "phase_5_delivery": 5400,
    "completed": 60,
    "halted": 60,
}

GATES = ("0", "1", "2", "3", "4", "dag", "ui-spec", "ports")
GATE_ALIASES = {"4b": "ui-spec", "ui_spec": "ui-spec", "uispec": "ui-spec"}
PHASE_1_GATES = ("1", "2", "3", "4", "ui-spec", "dag")

# Blackboard status precedence for daemon writes: a lower-ranked status never
# replaces a higher-ranked one (BUDGET_WARNING cannot hide a HaaS block).
STATUS_RANK = {
    "BLOCKED_AWAITING_HUMAN": 100,
    "BUDGET_EXCEEDED": 90,
    "HALTED": 90,
    "PHASE_TIMEOUT": 70,
    "BUDGET_WARNING": 50,
}

# Fixed price table (USD per 1M tokens); used when no live pricing is recorded.
MODEL_PRICING = {
    "claude-3-5-sonnet": {"in": 3.00, "out": 15.00, "name": "Claude 3.5 Sonnet"},
    "claude-3-5-haiku": {"in": 0.25, "out": 1.25, "name": "Claude 3.5 Haiku"},
    "gpt-4o": {"in": 5.00, "out": 15.00, "name": "GPT-4o"},
    "gpt-4o-mini": {"in": 0.15, "out": 0.60, "name": "GPT-4o Mini"},
    "gemini-1.5-pro": {"in": 3.50, "out": 10.50, "name": "Gemini 1.5 Pro"},
    "gemini-1.5-flash": {"in": 0.35, "out": 1.05, "name": "Gemini 1.5 Flash"},
    "deepseek-coder-v2": {"in": 0.14, "out": 0.28, "name": "DeepSeek Coder V2"},
    "default": {"in": 3.00, "out": 15.00, "name": "Default / Unknown"},
}


# ═══════════════════════════════════════════════════════════════
# ERRORS
# ═══════════════════════════════════════════════════════════════
class TaskManagerError(RuntimeError):
    """A taskmanager operation was refused or failed; the message says why."""


class StateFileError(TaskManagerError):
    """A state file exists but is not valid JSON of the expected shape."""


class SwarmLockActive(TaskManagerError):
    """--init found a live .swarm_lock (or a swarm blocked on human input)."""


class SwarmLockMissing(TaskManagerError):
    """The operation needs a .swarm_lock and there is none."""


class PhaseTransitionError(TaskManagerError, ValueError):
    """update_phase was asked for a transition the phase model does not allow."""


class ResumeLockBusy(TaskManagerError):
    """Another --resume holds .resume_lock."""


class PreflightError(TaskManagerError):
    """Host dependency checks failed; ``result`` holds the check details."""

    def __init__(self, message: str, result: Dict[str, object]):
        super().__init__(message)
        self.result = result


# ═══════════════════════════════════════════════════════════════
# STATE MANAGEMENT (Atomic JSON read/write)
# ═══════════════════════════════════════════════════════════════
class StateManager:
    @staticmethod
    def read_json(path, default=None):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, ValueError):
            return default if default is not None else {}
        except OSError:
            return default if default is not None else {}

    @staticmethod
    def _write_json_unlocked(path, data):
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(dir=parent, suffix=".json.tmp")
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp_path, path)
        finally:
            try:
                os.remove(tmp_path)
            except FileNotFoundError:
                pass

    @staticmethod
    def write_json(path, data):
        """Atomically write JSON while serializing competing writers."""
        worker_id = f"state-write-{os.getpid()}-{uuid.uuid4().hex}"
        lock_id = acquire_lock(path, worker_id)
        try:
            StateManager._write_json_unlocked(path, data)
        finally:
            release_lock(path, worker_id, lock_id)

    @staticmethod
    def update_json(path, mutator, default=None):
        """Apply one read-modify-write transaction under a cross-process lock."""
        worker_id = f"state-{os.getpid()}-{uuid.uuid4().hex}"
        lock_id = acquire_lock(path, worker_id)
        try:
            state = StateManager.read_json(path, default=default)
            updated = mutator(state)
            if updated is None:
                updated = state
            StateManager._write_json_unlocked(path, updated)
            return updated
        finally:
            release_lock(path, worker_id, lock_id)

    @staticmethod
    def append_jsonl(path, record):
        """Append one JSON line under the file's lock (single write, then fsync)."""
        line = (json.dumps(record, ensure_ascii=True, default=str) + "\n").encode("utf-8")
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        worker_id = f"append-{os.getpid()}-{uuid.uuid4().hex}"
        lock_id = acquire_lock(path, worker_id)
        try:
            with open(path, "ab") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            release_lock(path, worker_id, lock_id)

    @staticmethod
    def iso_now():
        return datetime.now(timezone.utc).isoformat()


@contextmanager
def locked_path(path: str) -> Iterator[None]:
    """Hold the safe_edit lease of ``path`` (use the *_unlocked writers inside)."""
    worker_id = f"tm-{os.getpid()}-{uuid.uuid4().hex}"
    lock_id = acquire_lock(path, worker_id)
    try:
        yield
    finally:
        release_lock(path, worker_id, lock_id)


# ═══════════════════════════════════════════════════════════════
# GATE RESULT
# ═══════════════════════════════════════════════════════════════
@dataclass
class GateResult:
    gate: str
    passed: bool
    exit_code: int                      # 0 pass, 1 fail, 2 escalate (gate 0, ui-spec)
    checks: List[Tuple[str, bool, str]] = field(default_factory=list)  # (label, ok, detail)
    advanced_to: Optional[str] = None   # phase written to .swarm_lock by this check

    def to_dict(self) -> Dict[str, object]:
        return {
            "gate": self.gate,
            "passed": self.passed,
            "exit_code": self.exit_code,
            "checks": [[label, ok, detail] for label, ok, detail in self.checks],
            "advanced_to": self.advanced_to,
        }


def normalize_gate(gate: object) -> str:
    """Return the canonical gate name or raise ValueError."""
    name = str(gate).strip().lower()
    name = GATE_ALIASES.get(name, name)
    if name not in GATES:
        raise ValueError(f"Unknown gate: {gate}. Valid: {list(GATES)}")
    return name


# ═══════════════════════════════════════════════════════════════
# SMALL HELPERS
# ═══════════════════════════════════════════════════════════════
def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _clean_text(value: object, limit: int = 2000) -> str:
    text = "" if value is None else str(value)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _human_input_text(raw: str) -> str:
    """Return the operator's answer from ``HUMAN_INPUT.txt``.

    The router bridges append one JSON object per answer
    (``{"timestamp": ..., "text": ...}``); older hosts write plain text.  When
    every non-empty line is such an object the answers are joined in order,
    otherwise the file is treated as plain text.
    """
    lines = [line for line in raw.splitlines() if line.strip()]
    texts = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            return raw.strip()
        if not isinstance(entry, dict) or not isinstance(entry.get("text"), str):
            return raw.strip()
        texts.append(entry["text"].strip())
    return "\n".join(text for text in texts if text)


def _require_text(value: object, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    text = _clean_text(value.strip(), limit=limit + 3)
    if len(text) > limit:
        raise ValueError(f"{name} is longer than {limit} characters")
    return text


_SECRET_ASSIGNMENT = re.compile(r"(?i)\b([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASS|PWD|AUTH)[A-Z0-9_]*)\s*[:=]\s*\S+")
_LONG_TOKEN = re.compile(r"[A-Za-z0-9+/_=.\-]{16,}")


def redact_preview(text: str, limit: int = 60) -> str:
    """Short single-line preview with likely secrets masked (never the full text)."""
    flat = " ".join((text or "").split())
    flat = _SECRET_ASSIGNMENT.sub(lambda m: f"{m.group(1)}=***", flat)
    flat = _LONG_TOKEN.sub("***", flat)
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def _normalize_lines(text: str) -> List[str]:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _rendered_template(relative: str) -> Optional[str]:
    try:
        return load_template_text(relative)
    except (OSError, ValueError):
        return None


def _same_as_template(content: str, template: Optional[str]) -> bool:
    return template is not None and _normalize_lines(content) == _normalize_lines(template)


def _new_content_chars(content: str, template: Optional[str]) -> int:
    """Characters on lines that are not template lines and carry letters/digits."""
    known = set(line.strip() for line in _normalize_lines(template or ""))
    total = 0
    for line in _normalize_lines(content):
        stripped = line.strip()
        if stripped and stripped not in known and re.search(r"[A-Za-z0-9]", stripped):
            total += len(stripped)
    return total


def _read_text_limited(path: str) -> Tuple[Optional[str], str]:
    """Return ``(text, problem)``; text is None when missing, unreadable or too large."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return None, "missing"
    if size > MAX_GATE_FILE_BYTES:
        return None, f"larger than {MAX_GATE_FILE_BYTES} bytes"
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as error:
        return None, f"unreadable: {error}"
    return raw.decode("utf-8", errors="replace"), ""


def _load_json_file(path: str) -> Tuple[Any, str]:
    """Strict JSON read for gates: ``(data, problem)`` with problem '' on success."""
    text, problem = _read_text_limited(path)
    if text is None:
        return None, problem
    try:
        return json.loads(text), ""
    except ValueError as error:
        return None, f"invalid JSON: {error}"


def _resolve_inside(root: str, relative: object) -> Optional[str]:
    """Resolve an untrusted relative path; None if it is absolute or escapes root."""
    if not isinstance(relative, str) or not relative.strip() or "\x00" in relative:
        return None
    portable = relative.replace("\\", "/")
    if os.path.isabs(relative) or portable.startswith("/") or re.match(r"^[A-Za-z]:", portable):
        return None
    if ".." in portable.split("/"):
        return None
    root_real = os.path.realpath(root)
    candidate = os.path.realpath(os.path.join(root_real, *portable.split("/")))
    try:
        if os.path.commonpath([root_real, candidate]) != root_real:
            return None
    except ValueError:
        return None
    return candidate


# ═══════════════════════════════════════════════════════════════
# SUPER PROMPT COMPILER
# ═══════════════════════════════════════════════════════════════
def compile_super_prompt(directive, frontend_only_override=False, model_id="default"):
    """Expand a raw directive into the structured Super Prompt.

    Returns ``(super_prompt, prompt_hash, is_frontend_only)``.  Scope flags are
    detected with keyword patterns so gates and requirements match the task.
    """
    dl = directive.lower()
    has_backend = bool(re.search(
        r'\b(api|backend|server|microservice|database|postgres|mongo|prisma'
        r'|graphql|rest|endpoint|auth|jwt|oauth|webhook)\b', dl))
    has_frontend = bool(re.search(
        r'\b(frontend|ui|ux|react|next|vue|svelte|tailwind|landing|dashboard'
        r'|component|page|layout|responsive)\b', dl))
    is_workflow = bool(re.search(
        r'\b(n8n|workflow|automation|pipeline|zapier|make\.com|cron|scheduler)\b', dl))
    is_massive = bool(re.search(
        r'\b(microservice|multi.?service|warehouse|distributed|monorepo'
        r'|platform|enterprise|protocol|rebuild|commerce)\b', dl))
    references_spec = bool(re.search(
        r'\b(beckn|openapi|swagger|rfc|specification|protocol|standard)\b', dl))
    is_frontend_only = frontend_only_override or (has_frontend and not has_backend)

    sections = [f"# SUPER PROMPT (Compiled by TaskManager)\n## Directive\n{directive}"]

    scope_flags = []
    if is_frontend_only:
        scope_flags.append("FRONTEND_ONLY_MVP=true (Gate 4 Spectral lint skipped)")
    if has_backend:
        scope_flags.append("HAS_BACKEND=true (openapi.yaml + data contract artifact required)")
    if is_massive:
        scope_flags.append("HIGH_COMPLEXITY=true (Pre-Mortem REQUIRED in Phase 1)")
    if is_workflow:
        scope_flags.append("WORKFLOW_MODE=true (lighter DAG, may skip Playwright)")
    if references_spec:
        scope_flags.append("SPEC_REFERENCE=true (Phase 0 MUST deep-research the referenced spec)")
    if scope_flags:
        sections.append("## Auto-Detected Scope\n" + "\n".join(f"- {f}" for f in scope_flags))

    year = datetime.now(timezone.utc).year
    sections.append(
        "## Special Directive: Dynamic Model Pricing Check\n"
        f"Your absolute FIRST action in Phase 0 MUST be to execute: "
        f"`node skills/os_search/search.js \"{model_id} API pricing per 1 million tokens USD {year}\"`\n"
        "Extract the raw input and output cost per 1M tokens in USD. Then, write this exact JSON object into the `metadata` block of `enterprise_state/BLACKBOARD_STATUS.json`:\n"
        "`\"model_pricing\": {\"in\": [input_cost], \"out\": [output_cost], \"name\": \"[Model Name]\"}`\n"
        "This ensures the Phase-Watcher computes accurate invoices."
    )

    constraints = [
        "Write code ONLY via safe_edit.py (ACI mandate)",
        "Context trimming via dag_subgraph.py (hallucinating BANNED)",
        "Research via node skills/os_search/search.js (web_search BANNED)",
        "web_fetch on localhost:8080 BANNED (RAG poisoning)",
        "Sequential Dev Booting until Phase 4",
        "Docker Desktop BANNED — use Native Docker / OrbStack",
        "Playwright browser.close() immediately after screenshots",
    ]
    if not is_frontend_only:
        constraints.append("Frontend mocking via Prism off openapi.yaml until Phase 4")
    if has_backend:
        constraints.append("Gate check: python3 taskmanager.py --check-gate 4 must exit 0")
    sections.append("## Technical Constraints\n" + "\n".join(f"- {c}" for c in constraints))

    criteria = [
        "All DAG nodes DONE with Red Team GREEN LIGHT",
        "Port-based cleanup (npx kill-port) in Phase 5",
        "COMPLETION_REPORT.md generated with invoice",
    ]
    if has_backend:
        criteria.insert(1, "Spectral lint exit 0 on openapi.yaml")
    if not is_workflow:
        criteria.insert(-1, "E2E Playwright QA passes full user journey in Phase 4")
    sections.append("## Success Criteria\n" + "\n".join(f"- {c}" for c in criteria))

    sections.append(
        "## Gate Verification Commands\n"
        "Use these for deterministic binary checks (exit 0 = PASS):\n"
        "- `python3 taskmanager.py --check-gate 0` → Judge Probe verdict + research manifest + scope validation\n"
        "- `python3 taskmanager.py --check-gate 1` → Git foundation (.git, .gitignore with .env) + state files\n"
        "- `python3 taskmanager.py --check-gate 2` → Pre-Mortem + DAG_RATIONALE.md + execution plans\n"
        "- `python3 taskmanager.py --check-gate 3` → PM_AUDIT_REPORT.json AA1-AA5 with evidence\n"
        + ("- `python3 taskmanager.py --check-gate 4` → Spectral lint on openapi.yaml + data contract\n" if has_backend else "")
        + "- `python3 taskmanager.py --check-gate-ui-spec` → UI_SPEC.json validation (Gate 4b)\n"
        "- `python3 taskmanager.py --check-gate dag` → DAG mathematical validation\n"
        "- `python3 taskmanager.py --check-gate ports` → Dev ports clean (Phase 5)\n"
        "- `python3 taskmanager.py --record-search` → Track Phase 0 search count\n"
        "- `python3 taskmanager.py --tag-phase N` → Create phase boundary git tag\n"
        "- `python3 taskmanager.py --update-phase <next_phase>` → Advance one phase "
        "(phase_2_execution → phase_3_cicd → phase_4_integration → phase_5_delivery → completed); "
        "gates advance phase 0 → 1 → 2 automatically"
    )

    super_prompt = "\n\n".join(sections) + "\n"
    prompt_hash = hashlib.sha256(super_prompt.encode()).hexdigest()[:16]
    return super_prompt, prompt_hash, is_frontend_only


# ═══════════════════════════════════════════════════════════════
# RESUME LOCK (O_EXCL file with owner token; stale after 300 s)
# ═══════════════════════════════════════════════════════════════
def _resume_lock_age(path: str, now: float) -> Optional[float]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            token = handle.read().strip()
        millis = int(token.split(":")[1])
        return now - millis / 1000.0
    except (OSError, ValueError, IndexError):
        try:
            return now - os.path.getmtime(path)
        except OSError:
            return None


def _acquire_resume_lock(timeout_seconds=5, path=None, stale_after_seconds=RESUME_LOCK_STALE_SECONDS,
                         clock=time.time):
    """Take the resume lock; recover a lock older than ``stale_after_seconds``.

    Returns the owner token, or None when another live resume holds it.
    """
    lock_path = path or RESUME_LOCK
    token = f"{os.getpid()}:{int(clock() * 1000)}:{uuid.uuid4().hex[:8]}"
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(token)
            return token
        except FileExistsError:
            age = _resume_lock_age(lock_path, clock())
            if age is not None and age > stale_after_seconds:
                try:
                    os.remove(lock_path)
                except OSError:
                    pass
                continue
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.2)


def _release_resume_lock(owner_token=None, path=None):
    lock_path = path or RESUME_LOCK
    try:
        if owner_token is None:
            os.remove(lock_path)
            return True
        with open(lock_path, "r", encoding="utf-8") as f:
            current = f.read().strip()
        if current != owner_token:
            return False
        os.remove(lock_path)
        return True
    except FileNotFoundError:
        return False


# ═══════════════════════════════════════════════════════════════
# TASK WORKSPACE (library API; the CLI is a thin wrapper)
# ═══════════════════════════════════════════════════════════════
class TaskWorkspace:
    """Deterministic state, gates and escalation for one Sudarshan workspace.

    All paths are computed per instance from ``root``.  Human-readable output
    and ``[SYSTEM: <NAME>]`` signal lines go through ``echo`` (``print`` by
    default; pass ``echo=None`` for silent library use).  Every signal is also
    appended to ``enterprise_state/EVENTS.jsonl`` as
    ``{timestamp, signal, source, detail}``.
    """

    def __init__(
        self,
        root: str,
        *,
        clock: Callable[[], float] = time.time,
        echo: Optional[Callable[[str], None]] = print,
    ) -> None:
        if not isinstance(root, str) or not root.strip():
            raise ValueError("root must be a non-empty path")
        self.root = os.path.abspath(root)
        self.enterprise_state = os.path.join(self.root, "enterprise_state")
        self.isolated_tasks = os.path.join(self.root, "isolated_tasks")
        self.research_cache = os.path.join(self.root, "RESEARCH_CACHE")
        self.swarm_lock = os.path.join(self.root, ".swarm_lock")
        self.resume_lock = os.path.join(self.root, ".resume_lock")
        es = self.enterprise_state
        self.jira_dag = os.path.join(es, "JIRA_DAG.json")
        self.strike_ledger = os.path.join(es, "STRIKE_LEDGER.json")
        self.baton_state = os.path.join(es, "BATON_STATE.json")
        self.blackboard = os.path.join(es, "BLACKBOARD_STATUS.json")
        self.architecture_state = os.path.join(es, "ARCHITECTURE_STATE.md")
        self.research_manifest = os.path.join(es, "RESEARCH_MANIFEST.json")
        self.research_verdict = os.path.join(es, "RESEARCH_VERDICT.json")
        self.super_prompt_mutations = os.path.join(es, "SUPER_PROMPT_MUTATIONS.json")
        self.scope_manifest = os.path.join(es, "SCOPE_MANIFEST.json")
        self.ui_spec = os.path.join(es, "UI_SPEC.json")
        self.pm_audit_report = os.path.join(es, "PM_AUDIT_REPORT.json")
        self.events_path = os.path.join(es, "EVENTS.jsonl")
        self.human_input = os.path.join(self.isolated_tasks, "HUMAN_INPUT.txt")
        self.live_status = os.path.join(self.isolated_tasks, "live_status.json")
        self.recovery_manifest = os.path.join(self.root, "RECOVERY_MANIFEST.json")
        self.strict_constraints = os.path.join(self.root, "STRICT_CONSTRAINTS.json")
        self.spectral_ruleset = os.path.join(self.root, ".spectral.yaml")
        self._clock = clock
        self._echo = echo

    # ── output, time and events ──────────────────────────────────
    def _say(self, text: str = "") -> None:
        if self._echo is None:
            return
        try:
            self._echo(text)
        except UnicodeEncodeError:
            self._echo(text.encode("ascii", errors="replace").decode("ascii"))

    def _now(self) -> float:
        return float(self._clock())

    def _iso_now(self) -> str:
        return _iso(self._now())

    def emit(self, signal: str, detail: object = "", *, source: str = "taskmanager",
             text: Optional[str] = None, quiet: bool = False) -> Dict[str, object]:
        """Append ``{timestamp, signal, source, detail}`` to EVENTS.jsonl and echo the signal."""
        event = {
            "timestamp": self._iso_now(),
            "signal": str(signal),
            "source": str(source),
            "detail": _clean_text(detail),
        }
        try:
            StateManager.append_jsonl(self.events_path, event)
        except (OSError, TimeoutError) as error:
            sys.stderr.write(f"WARNING: could not append {signal} to EVENTS.jsonl: {error}\n")
        if not quiet:
            self._say(text if text is not None else f"[SYSTEM: {signal}] {event['detail']}".rstrip())
        return event

    def read_events(self) -> List[Dict[str, object]]:
        events: List[Dict[str, object]] = []
        try:
            with open(self.events_path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict):
                        events.append(record)
        except OSError:
            pass
        return events

    # ── JSON state helpers ───────────────────────────────────────
    @staticmethod
    def _read_json(path: str, default: Any = None) -> Any:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, ValueError):
            return default

    @staticmethod
    def _template(relative: str) -> Dict[str, Any]:
        try:
            data = load_template_json(relative)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _update(self, path: str, mutator: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
                default: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        """Locked, strict read-modify-write of a JSON object file."""
        with locked_path(path):
            if os.path.exists(path):
                data, problem = _load_json_file(path)
                if problem:
                    raise StateFileError(
                        f"{os.path.basename(path)} is {problem}; fix or restore it before continuing"
                    )
                if not isinstance(data, dict):
                    raise StateFileError(f"{os.path.basename(path)} must contain a JSON object")
            else:
                data = default()
            result = mutator(data)
            if result is None:
                result = data
            StateManager._write_json_unlocked(path, result)
            return result

    def _ledger_default(self) -> Dict[str, Any]:
        ledger = self._template("enterprise_state/STRIKE_LEDGER.json") or {"ledger_version": PROTOCOL_VERSION}
        ledger["consecutive_strikes"] = {}
        return ledger

    @staticmethod
    def _repair_ledger(ledger: Dict[str, Any]) -> Dict[str, Any]:
        """Null guards: list fields become lists, counters become integers."""
        for key in ("strikes", "staff_interventions", "pm_audit_rejections", "token_usage"):
            if not isinstance(ledger.get(key), list):
                ledger[key] = []
        if not _is_int(ledger.get("total_strikes")) or ledger["total_strikes"] < 0:
            ledger["total_strikes"] = len(ledger["strikes"])
        if (not _is_int(ledger.get("total_staff_engineer_interventions"))
                or ledger["total_staff_engineer_interventions"] < 0):
            ledger["total_staff_engineer_interventions"] = len(ledger["staff_interventions"])
        if not _is_number(ledger.get("total_session_cost_usd")):
            ledger["total_session_cost_usd"] = round(sum(
                float(e.get("cost_usd", 0)) for e in ledger["token_usage"]
                if isinstance(e, dict) and _is_number(e.get("cost_usd"))
            ), 6)
        if not isinstance(ledger.get("consecutive_strikes"), dict):
            ledger["consecutive_strikes"] = {}
        if not isinstance(ledger.get("metadata"), dict):
            ledger["metadata"] = {}
        ledger.setdefault("ledger_version", PROTOCOL_VERSION)
        return ledger

    def _update_ledger(self, mutator: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
        def apply(ledger: Dict[str, Any]) -> Dict[str, Any]:
            self._repair_ledger(ledger)
            mutator(ledger)
            ledger["metadata"]["last_updated_at"] = self._iso_now()
            return ledger
        return self._update(self.strike_ledger, apply, self._ledger_default)

    def _read_ledger(self) -> Dict[str, Any]:
        ledger = self._read_json(self.strike_ledger, {})
        return self._repair_ledger(ledger if isinstance(ledger, dict) else {})

    @staticmethod
    def _active(entries: List[Any]) -> List[Any]:
        return [e for e in entries if not (isinstance(e, dict) and e.get("resolved_at"))]

    def merge_blackboard(self, updates: Optional[Dict[str, Any]] = None, *, status: Optional[str] = None,
                         event: Optional[str] = None, force: bool = False) -> bool:
        """Merge fields into BLACKBOARD_STATUS.json under its lock.

        With ``status``, the status, ``event`` and ``updates`` are applied only
        when the new status ranks at least as high as the current one (or
        ``force``).  Returns True when they were applied.
        """
        applied = {"value": status is None}

        def mutate(board: Dict[str, Any]) -> Dict[str, Any]:
            current = board.get("status")
            if status is None or force or STATUS_RANK.get(status, 0) >= STATUS_RANK.get(current, 0):
                if status is not None:
                    board["status"] = status
                    applied["value"] = True
                if event is not None:
                    board["event"] = event
                board.update(updates or {})
            if not isinstance(board.get("metadata"), dict):
                board["metadata"] = {}
            board["metadata"]["last_updated_at"] = self._iso_now()
            return board

        self._update(self.blackboard, mutate, lambda: self._template("enterprise_state/BLACKBOARD_STATUS.json"))
        return applied["value"]

    def _update_baton(self, mutator: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
        def apply(baton: Dict[str, Any]) -> Dict[str, Any]:
            if not isinstance(baton.get("metadata"), dict):
                baton["metadata"] = {}
            mutator(baton)
            return baton
        return self._update(self.baton_state, apply, lambda: self._template("enterprise_state/BATON_STATE.json"))

    def serialize_baton(self, status: str, reason: str) -> Dict[str, Any]:
        """Record a halt in BATON_STATE.json, preserving node progress."""
        def mutate(baton: Dict[str, Any]) -> None:
            for key in ("completed_nodes", "pending_nodes", "failed_nodes"):
                if not isinstance(baton.get(key), list):
                    baton[key] = []
            lock = self._read_lock() or {}
            baton["status"] = status
            baton["halt_reason"] = reason
            if lock.get("phase") in PHASE_VALUES and lock.get("phase") != Phase.HALTED.value:
                baton["current_phase"] = lock["phase"]
            baton["metadata"]["last_serialized_at"] = self._iso_now()
        return self._update_baton(mutate)

    # ── .swarm_lock ──────────────────────────────────────────────
    def _read_lock(self) -> Optional[Dict[str, Any]]:
        if not os.path.exists(self.swarm_lock):
            return None
        data = self._read_json(self.swarm_lock, {})
        return data if isinstance(data, dict) else {}

    @staticmethod
    def lock_age(lock: Dict[str, Any], now: float) -> float:
        stamp = lock.get("last_active_timestamp")
        return now - float(stamp) if _is_number(stamp) else float("inf")

    @staticmethod
    def phase_grace(phase: object) -> int:
        return PHASE_GRACE_SECONDS.get(phase, ZOMBIE_TIMEOUT_SECONDS) if isinstance(phase, str) else ZOMBIE_TIMEOUT_SECONDS

    def touch(self) -> bool:
        """Refresh ``last_active_timestamp``; False when there is no lock."""
        if not os.path.exists(self.swarm_lock):
            return False
        with locked_path(self.swarm_lock):
            lock = self._read_lock()
            if lock is None:
                return False
            lock["last_active_timestamp"] = int(self._now())
            StateManager._write_json_unlocked(self.swarm_lock, lock)
        return True

    def write_live_status(self, status: str, message: str, phase: Optional[str] = None,
                          extra: Optional[Dict[str, Any]] = None) -> None:
        lock = self._read_lock() or {}
        payload = {
            "timestamp": int(self._now()),
            "iso_timestamp": self._iso_now(),
            "status": status,
            "phase": phase or lock.get("phase") or "idle",
            "message": message,
        }
        if extra:
            payload.update(extra)
        StateManager.write_json(self.live_status, payload)

    # ── init ─────────────────────────────────────────────────────
    def init(self, directive: str, *, frontend_only: bool = False, model_id: str = "default",
             skip_preflight: bool = True, force: bool = False) -> Dict[str, object]:
        """Bootstrap the workspace, compile the Super Prompt and write .swarm_lock.

        Refuses (``SwarmLockActive``) when a live lock exists or the swarm is
        blocked on human input, unless ``force``.  Re-initializing over an
        existing lock keeps ``created_at``, ``session_id``, ``phase`` and
        ``gates_passed`` (a ``completed``/``halted`` lock starts a new session).
        """
        directive = _require_text(directive, "directive", 20000)
        model_id = _require_text(str(model_id or "default"), "model_id", 200)
        preflight = None
        if not skip_preflight:
            preflight = self.preflight()
            if preflight["exit_code"] == 3 and force:
                self._say("  ⚠️  Budget exceeded; continuing because --force was given.")
            elif preflight["exit_code"] != 0:
                raise PreflightError("Pre-flight checks failed", preflight)

        os.makedirs(self.root, exist_ok=True)
        with locked_path(self.swarm_lock):
            now = int(self._now())
            existing = self._read_lock()
            board = self._read_json(self.blackboard, {})
            board = board if isinstance(board, dict) else {}
            blocked = board.get("status") == "BLOCKED_AWAITING_HUMAN"
            if existing is not None and not force:
                phase = existing.get("phase")
                age = self.lock_age(existing, now)
                grace = self.phase_grace(phase)
                if blocked:
                    raise SwarmLockActive(
                        "Swarm is paused awaiting human input. Write the answer to "
                        "isolated_tasks/HUMAN_INPUT.txt and run --resume, or re-run --init with --force."
                    )
                if age <= grace:
                    raise SwarmLockActive(
                        f"A Swarm is already running (.swarm_lock phase {phase}, last active "
                        f"{int(age)}s ago, grace {grace}s). Wait for completion, run --abort, "
                        "or re-run with --force."
                    )

            self._say(f"\n{'='*60}")
            self._say(f" SUDARSHAN V{PROTOCOL_VERSION} — Workspace Bootstrap")
            self._say(f"{'='*60}\n")
            for directory in (self.enterprise_state, self.isolated_tasks, self.research_cache):
                existed = os.path.isdir(directory)
                os.makedirs(directory, exist_ok=True)
                self._say(f"  {'⏭️  Exists' if existed else '✅ Created'}: {directory}")
            template_results = install_required_templates(self.root, overwrite=False)
            for relative_path, created in sorted(template_results.items()):
                base = os.path.basename(relative_path)
                self._say(f"  ✅ Initialized from template: {base}" if created else f"  ⏭️  Exists: {base}")
            if not os.path.exists(self.human_input):
                with open(self.human_input, "w", encoding="utf-8"):
                    pass
                self._say("  ✅ Created: HUMAN_INPUT.txt")

            reinit = (
                existing is not None
                and existing.get("phase") in PHASE_VALUES
                and existing.get("phase") not in TERMINAL_PHASES
            )
            if reinit:
                created_at = existing.get("created_at") if _is_int(existing.get("created_at")) else now
                session_id = existing.get("session_id") if _nonempty_str(existing.get("session_id")) else f"session_{now}"
                phase = existing["phase"]
                raw_gates = existing.get("gates_passed")
                gates_passed = [g for g in raw_gates if g in GATES] if isinstance(raw_gates, list) else []
            else:
                created_at, session_id = now, f"session_{now}"
                phase, gates_passed = Phase.PHASE_0_RESEARCH.value, []

            def merge_ledger(ledger: Dict[str, Any]) -> None:
                if ledger["metadata"].get("initialized_at") is None:
                    ledger["metadata"]["initialized_at"] = self._iso_now()
                ledger["metadata"]["swarm_session_id"] = session_id
            self._update_ledger(merge_ledger)

            budget_default = self._template("enterprise_state/BLACKBOARD_STATUS.json").get("metadata", {}).get("budget") or {
                "max_session_token_burn_usd": 10.0, "alert_threshold_percent": 80, "hard_kill_on_exceed": True}

            def merge_board(state: Dict[str, Any]) -> Dict[str, Any]:
                if not isinstance(state.get("metadata"), dict):
                    state["metadata"] = {}
                if not isinstance(state["metadata"].get("budget"), dict):
                    state["metadata"]["budget"] = dict(budget_default)
                state["blackboard_version"] = PROTOCOL_VERSION
                state["metadata"]["model"] = model_id
                state["metadata"]["last_updated_at"] = self._iso_now()
                if force and blocked:
                    state.update({"status": "IDLE", "blocker_type": None, "blocker_description": None,
                                  "blocked_since": None, "awaiting": None, "escalated_to_l1": False})
                return state
            self._update(self.blackboard, merge_board,
                         lambda: self._template("enterprise_state/BLACKBOARD_STATUS.json"))
            self._say("  ✅ Updated: BLACKBOARD_STATUS.json (runtime metadata merged)")

            def merge_baton(baton: Dict[str, Any]) -> None:
                baton["baton_version"] = PROTOCOL_VERSION
                meta = baton["metadata"]
                meta["last_serialized_at"] = meta.get("last_serialized_at") or self._iso_now()
                meta["created_at"] = meta.get("created_at") or _iso(created_at)
                meta["swarm_session_id"] = session_id
                meta["swarm_created_epoch"] = created_at
            self._update_baton(merge_baton)
            self._say("  ✅ Updated: BATON_STATE.json (runtime metadata merged)")

            super_prompt, prompt_hash, detected_frontend_only = compile_super_prompt(
                directive, frontend_only_override=frontend_only, model_id=model_id)
            if detected_frontend_only and not frontend_only:
                self._say("  ℹ️  Auto-detected: frontend-only MVP (Gate 4 will be skipped)")
            frontend_only = bool(frontend_only or detected_frontend_only)
            if reinit:
                self._say(f"  ℹ️  Re-init: keeping session {session_id}, phase {phase}, created_at {created_at}")
            self._say(f"\n  Super Prompt compiled (hash: {prompt_hash})")

            lock = {
                "last_active_timestamp": now,
                "created_at": created_at,  # static anchor for the Phase 0 timeout
                "session_id": session_id,
                "phase": phase,
                "directive_hash": prompt_hash,
                "frontend_only": frontend_only,
                "gates_passed": gates_passed,
                "model": model_id,
            }
            StateManager._write_json_unlocked(self.swarm_lock, lock)
            self._say("  ✅ .swarm_lock acquired")

        boot_payload = (
            f"BOOT SEQUENCE: Read SUDARSHAN.md immediately. "
            f"You are the Orchestrator. Your directive is this compiled "
            f"Super Prompt:\n\n{super_prompt}\n\n"
            f"Execute Phase 0 (Recon Engine), then proceed through all gates."
        )
        pricing = self._pricing()
        self._say(f"\n{'='*60}")
        self._say(" BOOT PAYLOAD (pass this to your Orchestrator spawn):")
        self._say(f"{'='*60}")
        self._say(boot_payload)
        self._say(f"{'='*60}\n")
        self._say("**Task Manager Protocol: Acknowledged.**")
        self._say(f"- **Objective:** {directive[:120]}")
        self._say(f"- **Super Prompt Generated:** Yes (hash: {prompt_hash})")
        self._say(f"- **Frontend Only:** {frontend_only}")
        self._say(f"- **Workspace:** {self.root}")
        self._say(f"- **Pricing Map:** {pricing['name']}")
        self._say("*Ready to spawn Swarm.*\n")
        self.write_live_status(
            "BOOTSTRAPPED",
            f"Workspace bootstrapped for directive: {directive[:80]}",
            phase=phase,
            extra={"frontend_only": frontend_only, "workspace": self.root, "directive_hash": prompt_hash},
        )
        return {
            "boot_payload": boot_payload,
            "super_prompt": super_prompt,
            "prompt_hash": prompt_hash,
            "frontend_only": frontend_only,
            "session_id": session_id,
            "created_at": created_at,
            "phase": phase,
            "reinit": reinit,
            "workspace": self.root,
            "model": model_id,
            "pricing": pricing["name"],
            "templates": dict(template_results),
            "preflight": preflight,
        }

    # ── status / abort ───────────────────────────────────────────
    def dag_progress(self) -> Dict[str, int]:
        dag = self._read_json(self.jira_dag, None)
        nodes, _errors, _warnings = normalize_nodes(dag if dag is not None else [])
        counts = {"total": len(nodes), "done": 0, "in_progress": 0, "failed": 0, "pending": 0}
        for node in nodes:
            status = str(node.data.get("status") or "").upper()
            if status in ("COMPLETE", "DONE", "COMPLETED"):
                counts["done"] += 1
            elif status in ("IN_PROGRESS", "WIP", "ACTIVE"):
                counts["in_progress"] += 1
            elif status in ("FAILED", "BLOCKED"):
                counts["failed"] += 1
            else:
                counts["pending"] += 1
        return counts

    def status(self) -> Dict[str, object]:
        """Snapshot of lock, blackboard, ledger, baton, live status and DAG progress."""
        now = self._now()
        lock = self._read_lock()
        board = self._read_json(self.blackboard, {})
        board = board if isinstance(board, dict) else {}
        baton = self._read_json(self.baton_state, {})
        baton = baton if isinstance(baton, dict) else {}
        live = self._read_json(self.live_status, None)
        ledger = self._read_ledger()
        lock_info = None
        if lock is not None:
            age = self.lock_age(lock, now)
            grace = self.phase_grace(lock.get("phase"))
            lock_info = {
                "phase": lock.get("phase"),
                "session_id": lock.get("session_id"),
                "created_at": lock.get("created_at"),
                "age_seconds": None if age == float("inf") else int(age),
                "grace_seconds": grace,
                "zombie": age > grace,
                "frontend_only": bool(lock.get("frontend_only", False)),
                "gates_passed": list(lock.get("gates_passed") or []),
            }
        result = {
            "workspace": self.root,
            "lock": lock_info,
            "blackboard_status": board.get("status", "IDLE"),
            "blocker_type": board.get("blocker_type"),
            "strikes": ledger["total_strikes"],
            "consecutive_strikes": dict(ledger["consecutive_strikes"]),
            "staff_interventions": ledger["total_staff_engineer_interventions"],
            "active_staff_interventions": len(self._active(ledger["staff_interventions"])),
            "pm_rejections": len(ledger["pm_audit_rejections"]),
            "active_pm_rejections": len(self._active(ledger["pm_audit_rejections"])),
            "session_cost_usd": ledger["total_session_cost_usd"],
            "relay_count": baton.get("relay_count", 0),
            "baton_status": baton.get("status", "IDLE"),
            "last_status": live.get("message") if isinstance(live, dict) else None,
            "dag": self.dag_progress(),
        }
        self._say(f"\n{'='*50}")
        self._say(f" SUDARSHAN V{PROTOCOL_VERSION} — System Status")
        self._say(f"{'='*50}")
        self._say(f"  Swarm Lock:     {'ACTIVE' if lock_info else 'NONE'}")
        if lock_info:
            self._say(f"    Phase:        {lock_info['phase'] or '?'}")
            self._say(f"    Age:          {lock_info['age_seconds']}s")
            if lock_info["zombie"]:
                self._say(f"    ⚠️  ZOMBIE (>{lock_info['grace_seconds']}s for this phase)")
            self._say(f"    Gates passed: {', '.join(lock_info['gates_passed']) or 'none'}")
        self._say(f"  Blackboard:     {result['blackboard_status']}")
        self._say(f"  Strikes:        {result['strikes']}")
        self._say(f"  Staff Intrvns:  {result['staff_interventions']} ({result['active_staff_interventions']} active)")
        self._say(f"  PM Rejections:  {result['pm_rejections']} ({result['active_pm_rejections']} active)")
        self._say(f"  Session Cost:   ${result['session_cost_usd']}")
        self._say(f"  Relay Count:    {result['relay_count']}")
        if result["last_status"]:
            self._say(f"  Last Status:    {result['last_status']}")
        dag = result["dag"]
        if dag["total"]:
            self._say(
                f"  DAG Progress:   {dag['done']}/{dag['total']} complete, {dag['in_progress']} in progress, "
                f"{dag['failed']} failed, {dag['pending']} pending"
            )
        self._say(f"{'='*50}\n")
        return result

    def abort(self) -> None:
        """Delete .swarm_lock and reset the blackboard status; keeps ``metadata``.

        Killing workers is the host's job; this method kills nothing.
        """
        removed = False
        with locked_path(self.swarm_lock):
            if os.path.exists(self.swarm_lock):
                os.remove(self.swarm_lock)
                removed = True
        self._say("✅ .swarm_lock deleted." if removed else "ℹ️  No .swarm_lock to delete.")

        def reset(board: Dict[str, Any]) -> Dict[str, Any]:
            metadata = board.get("metadata") if isinstance(board.get("metadata"), dict) else {}
            fresh = self._template("enterprise_state/BLACKBOARD_STATUS.json")
            fresh_meta = fresh.get("metadata") if isinstance(fresh.get("metadata"), dict) else {}
            merged_meta = dict(fresh_meta)
            merged_meta.update(metadata)
            merged_meta["last_updated_at"] = self._iso_now()
            board.update({
                "blackboard_version": PROTOCOL_VERSION,
                "status": "IDLE",
                "blocker_type": None,
                "blocker_description": None,
                "blocked_since": None,
                "awaiting": None,
                "observer_attempts": 0,
                "escalated_to_l1": False,
                "resolution": None,
                "event": None,
                "affected": [],
                "metadata": merged_meta,
            })
            return board

        with locked_path(self.blackboard):
            board = self._read_json(self.blackboard, {})
            board = board if isinstance(board, dict) else {}
            StateManager._write_json_unlocked(self.blackboard, reset(board))
        self.write_live_status("ABORTED", "Swarm aborted and blackboard reset", phase=Phase.HALTED.value)
        self._say("✅ Blackboard reset to IDLE (budget, pricing and model metadata kept).")

    # ── phases ───────────────────────────────────────────────────
    def _phase_1_complete(self, lock: Dict[str, Any]) -> bool:
        passed = set(lock.get("gates_passed") or [])
        required = [g for g in PHASE_1_GATES if not (g == "4" and lock.get("frontend_only"))]
        return all(g in passed for g in required)

    def _missing_phase_1_gates(self, lock: Dict[str, Any]) -> List[str]:
        passed = set(lock.get("gates_passed") or [])
        return [g for g in PHASE_1_GATES if g not in passed and not (g == "4" and lock.get("frontend_only"))]

    def _check_transition(self, current: object, target: str, lock: Dict[str, Any]) -> None:
        if target == current or target == Phase.HALTED.value:
            return
        if current not in PHASE_VALUES:
            raise PhaseTransitionError(f"current phase {current!r} is invalid; use force=True / --force")
        if current in TERMINAL_PHASES:
            raise PhaseTransitionError(
                f"cannot leave {current} without force (allowed: {current}, halted)")
        index = PHASE_ORDER.index(current)
        if index + 1 >= len(PHASE_ORDER) or PHASE_ORDER[index + 1] != target:
            allowed = [current, PHASE_ORDER[index + 1], Phase.HALTED.value] if index + 1 < len(PHASE_ORDER) else [current, Phase.HALTED.value]
            raise PhaseTransitionError(
                f"cannot move from {current} to {target}; allowed: {', '.join(allowed)} "
                "(use force=True / --force to override)")
        if current == Phase.PHASE_0_RESEARCH.value and "0" not in (lock.get("gates_passed") or []):
            raise PhaseTransitionError("phase_1_contract requires Gate 0 to pass first (or --force)")
        if current == Phase.PHASE_1_CONTRACT.value and not self._phase_1_complete(lock):
            raise PhaseTransitionError(
                "phase_2_execution requires gates " + ", ".join(self._missing_phase_1_gates(lock))
                + " to pass first (or --force)")

    def update_phase(self, phase: str, *, force: bool = False) -> None:
        """Move .swarm_lock to ``phase``: same phase, the next phase, or ``halted``.

        The gated transitions (0→1, 1→2) also need their gates in
        ``gates_passed``.  ``force=True`` allows any valid phase.
        """
        if phase not in PHASE_VALUES:
            raise PhaseTransitionError(f"Invalid phase: '{phase}'. Valid values: {', '.join(PHASE_VALUES)}")
        with locked_path(self.swarm_lock):
            lock = self._read_lock()
            if lock is None:
                raise SwarmLockMissing("No .swarm_lock exists to update.")
            current = lock.get("phase")
            if not force:
                self._check_transition(current, phase, lock)
            if phase == Phase.HALTED.value and current != Phase.HALTED.value:
                lock["halted_from_phase"] = current
            lock["phase"] = phase
            lock["phase_updated_at"] = int(self._now())
            StateManager._write_json_unlocked(self.swarm_lock, lock)
        self.write_live_status("PHASE_UPDATED", f"Swarm phase updated to {phase}", phase=phase)
        self._say(f"✅ .swarm_lock phase updated to: {phase}")

    # ── budget and cost ──────────────────────────────────────────
    def _budget_config(self) -> Dict[str, Any]:
        board = self._read_json(self.blackboard, {})
        metadata = board.get("metadata") if isinstance(board, dict) and isinstance(board.get("metadata"), dict) else {}
        budget = metadata.get("budget") if isinstance(metadata.get("budget"), dict) else {}
        max_usd = budget.get("max_session_token_burn_usd", 10.0)
        if not _is_number(max_usd) or max_usd <= 0:
            max_usd = 10.0
        threshold = budget.get("alert_threshold_percent", 80)
        if not _is_number(threshold) or not 0 < threshold <= 100:
            threshold = 80
        hard = budget.get("hard_kill_on_exceed", True)
        if isinstance(hard, str):
            hard = hard.strip().lower() not in ("false", "0", "no", "off")
        elif not isinstance(hard, bool):
            hard = True
        return {"max_session_usd": float(max_usd), "alert_threshold": threshold, "hard_kill": hard}

    def _session_spend(self) -> float:
        return float(self._read_ledger()["total_session_cost_usd"])

    def check_budget(self, *, emit: bool = True) -> Dict[str, object]:
        """Compare ledger spend with ``metadata.budget``.

        ``status`` is OK, WARNING or EXCEEDED; ``exit_code`` is 3 only for an
        exceeded budget with ``hard_kill_on_exceed`` true.  An exceeded budget
        with hard kill disabled is reported as WARNING (``exceeded`` True).
        """
        cfg = self._budget_config()
        spend = self._session_spend()
        max_usd = cfg["max_session_usd"]
        pct = spend / max_usd * 100 if max_usd > 0 else 0.0
        self._say(f"  Budget: ${spend:.2f} / ${max_usd:.2f} ({pct:.1f}%)")
        self._say(f"  Alert threshold: {cfg['alert_threshold']}%")
        exceeded = spend >= max_usd

        def signal(name: str, detail: str, text: str) -> None:
            if emit:
                self.emit(name, detail, text=text)
            else:
                self._say(text)

        if exceeded and cfg["hard_kill"]:
            status, exit_code = "EXCEEDED", 3
            detail = f"${spend:.2f} >= ${max_usd:.2f}"
            signal("BUDGET_EXCEEDED", detail, f"[SYSTEM: BUDGET_EXCEEDED] {detail}")
            self._say("  Hard kill: True")
        elif exceeded:
            status, exit_code = "WARNING", 0
            detail = f"Budget exceeded (${spend:.2f} >= ${max_usd:.2f}) but hard_kill_on_exceed is false"
            signal("BUDGET_WARNING", detail, f"[SYSTEM: BUDGET_WARNING] {detail}")
            self._say("  Hard kill: False (exceeded budget reported as a warning)")
        elif pct >= cfg["alert_threshold"]:
            status, exit_code = "WARNING", 0
            detail = f"At {pct:.1f}% — threshold is {cfg['alert_threshold']}%"
            signal("BUDGET_WARNING", detail, f"[SYSTEM: BUDGET_WARNING] {detail}")
        else:
            status, exit_code = "OK", 0
            self._say(f"[BUDGET_OK] ${spend:.2f} / ${max_usd:.2f} — {pct:.1f}% consumed")
        return {
            "status": status,
            "exceeded": exceeded,
            "hard_kill": cfg["hard_kill"],
            "spend_usd": round(spend, 6),
            "max_session_usd": max_usd,
            "percent": round(pct, 2),
            "alert_threshold": cfg["alert_threshold"],
            "exit_code": exit_code,
        }

    def _pricing(self, model: Optional[str] = None) -> Dict[str, Any]:
        """Pricing for ``model`` from the fixed table, else live Phase 0 pricing, else metadata.model."""
        if model:
            entry = MODEL_PRICING.get(model)
            if entry:
                return dict(entry)
            return {"in": MODEL_PRICING["default"]["in"], "out": MODEL_PRICING["default"]["out"],
                    "name": f"Default / Unknown ({_clean_text(model, 80)})"}
        board = self._read_json(self.blackboard, {})
        meta = board.get("metadata") if isinstance(board, dict) and isinstance(board.get("metadata"), dict) else {}
        live = meta.get("model_pricing")
        if isinstance(live, dict) and _is_number(live.get("in")) and _is_number(live.get("out")) \
                and live["in"] >= 0 and live["out"] >= 0:
            return {"in": float(live["in"]), "out": float(live["out"]),
                    "name": _clean_text(live.get("name") or "Dynamic (Phase 0)", 80)}
        name = meta.get("model", "default")
        return dict(MODEL_PRICING.get(name, MODEL_PRICING["default"])) if isinstance(name, str) else dict(MODEL_PRICING["default"])

    def record_cost(self, phase: str, role: str, input_tokens: int, output_tokens: int, *,
                    model: Optional[str] = None) -> Dict[str, object]:
        """Record token usage; tokens must be non-negative integers."""
        phase = _require_text(phase, "phase", 100)
        role = _require_text(role, "role", 100)
        for name, value in (("input_tokens", input_tokens), ("output_tokens", output_tokens)):
            if not _is_int(value) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
        pricing = self._pricing(model)
        cost = round(input_tokens / 1_000_000 * pricing["in"] + output_tokens / 1_000_000 * pricing["out"], 6)

        def mutate(ledger: Dict[str, Any]) -> None:
            ledger["total_session_cost_usd"] = round(float(ledger["total_session_cost_usd"]) + cost, 6)
            ledger["token_usage"].append({
                "phase": phase,
                "role": role,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": cost,
                "pricing": pricing["name"],
                "timestamp": self._iso_now(),
            })
        ledger = self._update_ledger(mutate)
        total = ledger["total_session_cost_usd"]
        self._say(f"COST: +${cost} ({role} in {phase} | Model: {pricing['name']}) — Total: ${total}")
        return {"cost_usd": cost, "total_session_cost_usd": total, "pricing": pricing["name"]}

    def invoice(self, *, model: Optional[str] = None) -> Dict[str, object]:
        """Cost by phase and role; with ``model``, costs are recomputed at that model's prices."""
        ledger = self._read_ledger()
        pricing = self._pricing(model) if model else None
        by_phase: Dict[str, float] = {}
        by_role: Dict[str, float] = {}
        total = 0.0
        entries = [e for e in ledger["token_usage"] if isinstance(e, dict)]
        for entry in entries:
            if pricing:
                tokens_in = entry.get("input_tokens") if _is_int(entry.get("input_tokens")) else 0
                tokens_out = entry.get("output_tokens") if _is_int(entry.get("output_tokens")) else 0
                cost = tokens_in / 1_000_000 * pricing["in"] + tokens_out / 1_000_000 * pricing["out"]
            else:
                cost = float(entry["cost_usd"]) if _is_number(entry.get("cost_usd")) else 0.0
            total += cost
            phase = str(entry.get("phase", "?"))
            role = str(entry.get("role", "?"))
            by_phase[phase] = round(by_phase.get(phase, 0) + cost, 4)
            by_role[role] = round(by_role.get(role, 0) + cost, 4)
        total = round(total, 4) if pricing else ledger["total_session_cost_usd"]
        self._say(f"\n{'='*50}")
        self._say(f" SUDARSHAN V{PROTOCOL_VERSION} — Execution Invoice")
        self._say(f"{'='*50}")
        if pricing:
            self._say(f"  Pricing:    {pricing['name']} (${pricing['in']}/${pricing['out']} per 1M tokens)")
        self._say(f"  Total USD:  ${total}")
        if by_phase:
            self._say("  By Phase:")
            for phase, cost in by_phase.items():
                self._say(f"    {phase}: ${cost}")
        if by_role:
            self._say("  By Role:")
            for role, cost in sorted(by_role.items(), key=lambda item: -item[1]):
                self._say(f"    {role}: ${cost}")
        self._say(f"  Entries:    {len(entries)}")
        self._say(f"{'='*50}\n")
        return {"total_cost_usd": total, "cost_by_phase": by_phase, "cost_by_role": by_role,
                "entries": len(entries), "pricing_model": pricing["name"] if pricing else None}

    def record_search(self) -> Dict[str, object]:
        """Increment RESEARCH_MANIFEST.search_query_count (locked)."""
        def mutate(manifest: Dict[str, Any]) -> None:
            count = manifest.get("search_query_count")
            manifest["search_query_count"] = (count if _is_int(count) and count >= 0 else 0) + 1
        manifest = self._update(self.research_manifest, mutate,
                                lambda: self._template("enterprise_state/RESEARCH_MANIFEST.json"))
        count = manifest["search_query_count"]
        self._say(f"SEARCH #{count}/{MAX_SEARCH_QUERIES}")
        limit_hit = count >= MAX_SEARCH_QUERIES
        if limit_hit:
            self.emit("PHASE_0_SEARCH_LIMIT_HIT", f"{count} searches recorded (limit {MAX_SEARCH_QUERIES})",
                      text="[SYSTEM: PHASE_0_SEARCH_LIMIT_HIT] Run --check-gate 0 immediately.")
        return {"count": count, "limit": MAX_SEARCH_QUERIES, "limit_hit": limit_hit}

    # ── preflight ────────────────────────────────────────────────
    def preflight(self) -> Dict[str, object]:
        """Check Node, Docker and SearXNG, then the budget.  exit_code 0, 1 (dependency) or 3 (budget)."""
        self._say(f"\n{'='*60}")
        self._say(f" SUDARSHAN V{PROTOCOL_VERSION} — Pre-Flight Target Acquisition Checks")
        self._say(f"{'='*60}")
        checks: List[Tuple[str, bool, str]] = []

        def run(argv: List[str], timeout: float) -> Tuple[bool, str]:
            try:
                result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
            except (OSError, subprocess.SubprocessError) as error:
                return False, str(error)
            return result.returncode == 0, (result.stdout or result.stderr or "").strip()[:200]

        node = shutil.which("node")
        ok, detail = run([node, "-v"], 5) if node else (False, "node not on PATH")
        checks.append(("NodeJS", ok, detail))
        self._say(f"  ✅ NodeJS found: {detail}" if ok else "  ❌ NodeJS NOT FOUND. Required for scripts and frontend build.")

        docker = shutil.which("docker")
        ok, detail = run([docker, "info"], 10) if docker else (False, "docker not on PATH")
        checks.append(("Docker daemon", ok, "running" if ok else detail))
        self._say("  ✅ Docker Daemon running" if ok else "  ❌ Docker Daemon NOT RUNNING. Start Docker Engine or OrbStack.")

        base = os.environ.get("SEARXNG_URL", "http://localhost:8080").strip().rstrip("/")
        url = base + "/healthz"
        if urlparse(url).scheme not in ("http", "https"):
            ok, detail = False, "SEARXNG_URL must be an http(s) URL"
        else:
            try:
                with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=3) as response:
                    ok, detail = response.status == 200, f"HTTP {response.status}"
            except URLError as error:
                ok, detail = False, str(getattr(error, "reason", error))
            except (OSError, ValueError) as error:
                ok, detail = False, str(error)
        checks.append(("SearXNG", ok, detail))
        if ok:
            self._say(f"  ✅ SearXNG endpoint alive at {base}")
        else:
            self._say(f"  ❌ SearXNG NOT REACHABLE at {base}. ({detail})")
            self._say("     See INSTALL_SUDARSHAN.md (set SEARXNG_SECRET, then docker compose up -d in infrastructure/searxng)")

        if not all(ok for _label, ok, _detail in checks):
            return {"ok": False, "checks": checks, "exit_code": 1, "budget": None}
        self._say("  ✅ Target acquisition complete. Platform is GO for launch.\n")
        self._say(f"{'='*60}")
        self._say(" Budget Enforcement Check")
        self._say(f"{'='*60}")
        budget = self.check_budget()
        exit_code = 3 if budget["exit_code"] == 3 else 0
        if exit_code:
            self._say("\n  ❌ SWARM HALTED: Budget exceeded. Override with --force.")
        return {"ok": exit_code == 0, "checks": checks, "exit_code": exit_code, "budget": budget}

    # ── gates ────────────────────────────────────────────────────
    def check_gate(self, gate: object, *, frontend_only: Optional[bool] = None,
                   advance_phase: bool = True) -> GateResult:
        """Run a gate, record it in ``.swarm_lock.gates_passed`` and maybe advance the phase.

        Phase advancement (only with ``advance_phase``): ``phase_0_research`` →
        ``phase_1_contract`` when gate 0 passes; ``phase_1_contract`` →
        ``phase_2_execution`` once gates 1, 2, 3, 4 (or frontend-only),
        ui-spec and dag have all passed.  The ports gate never advances.
        """
        name = normalize_gate(gate)
        runners: Dict[str, Callable[[], GateResult]] = {
            "0": self._gate_0,
            "1": self._gate_1,
            "2": self._gate_2,
            "3": self._gate_3,
            "4": lambda: self._gate_4(frontend_only),
            "dag": self._gate_dag,
            "ui-spec": self._gate_ui_spec,
            "ports": self._gate_ports,
        }
        result = runners[name]()
        self._record_gate(result, advance_phase)
        for label, ok, detail in result.checks:
            self._say(f"  {'✅' if ok else '❌'} {label}" + (f": {detail}" if detail else ""))
        if result.advanced_to:
            self._say(f"  🔄 .swarm_lock phase auto-bumped to: {result.advanced_to}")
        return result

    def _record_gate(self, result: GateResult, advance_phase: bool) -> None:
        if not os.path.exists(self.swarm_lock):
            return
        advanced = None
        with locked_path(self.swarm_lock):
            lock = self._read_lock()
            if lock is None:
                return
            gates = [g for g in (lock.get("gates_passed") or []) if g in GATES] \
                if isinstance(lock.get("gates_passed"), list) else []
            if result.passed and result.gate not in gates:
                gates.append(result.gate)
            elif not result.passed and result.gate in gates:
                gates.remove(result.gate)
            lock["gates_passed"] = gates
            phase = lock.get("phase")
            if advance_phase and result.passed and result.gate != "ports":
                if phase == Phase.PHASE_0_RESEARCH.value and result.gate == "0":
                    advanced = Phase.PHASE_1_CONTRACT.value
                elif phase == Phase.PHASE_1_CONTRACT.value and self._phase_1_complete(lock):
                    advanced = Phase.PHASE_2_EXECUTION.value
            if advanced:
                lock["phase"] = advanced
                lock["phase_updated_at"] = int(self._now())
            StateManager._write_json_unlocked(self.swarm_lock, lock)
        if advanced:
            result.advanced_to = advanced
            self.write_live_status("PHASE_UPDATED", f"Gate {result.gate} passed; phase is now {advanced}",
                                   phase=advanced)

    @staticmethod
    def _result(gate: str, checks: List[Tuple[str, bool, str]], escalate: bool = False) -> GateResult:
        passed = all(ok for _label, ok, _detail in checks)
        exit_code = 0 if passed else (2 if escalate else 1)
        return GateResult(gate=gate, passed=passed, exit_code=exit_code, checks=checks)

    def _metadata_setting(self, section: str, key: str, default: int, minimum: int) -> Tuple[int, str]:
        board = self._read_json(self.blackboard, {})
        meta = board.get("metadata") if isinstance(board, dict) and isinstance(board.get("metadata"), dict) else {}
        block = meta.get(section) if isinstance(meta.get(section), dict) else {}
        value = block.get(key, default)
        if _is_int(value) and value >= minimum:
            return value, ""
        return default, f" (invalid metadata.{section}.{key} {value!r}; using {default})"

    def _gate_0(self) -> GateResult:
        checks: List[Tuple[str, bool, str]] = []
        verdict_data, problem = _load_json_file(self.research_verdict)
        if problem or not isinstance(verdict_data, dict):
            checks.append(("RESEARCH_VERDICT.json readable", False, problem or "must be a JSON object"))
            verdict_data = {}
        verdict = verdict_data.get("verdict")
        verdict_ok = isinstance(verdict, str) and verdict in RESEARCH_VERDICTS
        checks.append(("Judge verdict valid", verdict_ok,
                       f"{verdict!r}" + ("" if verdict_ok else f"; expected one of {', '.join(RESEARCH_VERDICTS)}")))

        manifest, m_problem = _load_json_file(self.research_manifest)
        if m_problem or not isinstance(manifest, dict):
            checks.append(("RESEARCH_MANIFEST.json readable", False, m_problem or "must be a JSON object"))
            manifest = {}
        sources = manifest.get("sources")
        if not isinstance(sources, list):
            checks.append(("RESEARCH_MANIFEST.sources is a list", False, f"got {type(sources).__name__}"))
            sources = []

        min_sources, note = self._metadata_setting("research", "min_sources", MIN_SOURCES, 0)
        consulted = verdict_data.get("sources_consulted")
        if not _is_int(consulted):
            checks.append(("sources_consulted is an integer", False, f"got {consulted!r}"))
        else:
            checks.append(("sources_consulted matches RESEARCH_MANIFEST.sources", consulted == len(sources),
                           f"verdict reports {consulted}, manifest lists {len(sources)}"))
        checks.append((f"At least {min_sources} sources", len(sources) >= min_sources,
                       f"{len(sources)} listed{note}"))

        bad_sources, seen_ids, duplicates = [], set(), []
        for index, source in enumerate(sources):
            if not isinstance(source, dict):
                bad_sources.append(f"#{index} is not an object")
                continue
            source_id = source.get("id")
            url = source.get("url")
            parsed = urlparse(url) if isinstance(url, str) else None
            if not _nonempty_str(source_id):
                bad_sources.append(f"#{index} has no id")
            elif source_id in seen_ids:
                duplicates.append(source_id)
            else:
                seen_ids.add(source_id)
            if parsed is None or parsed.scheme not in ("http", "https") or not parsed.netloc:
                bad_sources.append(f"#{index} ({source_id if _nonempty_str(source_id) else '?'}) has no http(s) url")
        checks.append(("Every source has an id and an http(s) url", not bad_sources,
                       "; ".join(bad_sources[:5]) + (" ..." if len(bad_sources) > 5 else "")))
        checks.append(("Source ids are unique", not duplicates, ", ".join(sorted(set(map(str, duplicates))))))

        for key in ("ambiguities_remaining", "coverage_gaps"):
            value = verdict_data.get(key)
            if not isinstance(value, list):
                checks.append((f"{key} is a list", False, f"got {type(value).__name__}"))
            else:
                checks.append((f"No {key.replace('_', ' ')}", not value, f"{len(value)} listed"))

        scope, s_problem = _load_json_file(self.scope_manifest)
        if s_problem or not isinstance(scope, dict):
            checks.append(("SCOPE_MANIFEST.json readable", False, s_problem or "must be a JSON object"))
            scope = {}
        core = scope.get("core")
        core_ok = isinstance(core, list) and any(
            (isinstance(item, str) and item.strip()) or (isinstance(item, dict) and item) for item in core)
        checks.append(("SCOPE_MANIFEST.core populated", core_ok,
                       f"{len(core)} item(s)" if isinstance(core, list) else f"got {type(core).__name__}"))
        max_nodes, n_note = self._metadata_setting("scope", "max_nodes", DEFAULT_MAX_SCOPE_NODES, 1)
        estimate = scope.get("node_count_estimate")
        estimate_ok = _is_int(estimate) and 1 <= estimate <= max_nodes
        checks.append((f"node_count_estimate between 1 and {max_nodes}", estimate_ok, f"{estimate!r}{n_note}"))

        constraints, c_problem = _load_json_file(self.strict_constraints)
        if c_problem:
            checks.append(("STRICT_CONSTRAINTS.json readable", False, c_problem))
        else:
            valid = isinstance(constraints, list) and bool(constraints) and all(
                isinstance(item, dict) and _nonempty_str(item.get("rule")) and _nonempty_str(item.get("source"))
                for item in constraints)
            detail = (f"{len(constraints)} constraint(s)" if isinstance(constraints, list)
                      else f"got {type(constraints).__name__}")
            checks.append(("STRICT_CONSTRAINTS.json lists constraints with rule and source", valid, detail))

        env_manifest = manifest.get("env_manifest", [])
        missing_keys: List[str] = []
        if not isinstance(env_manifest, list):
            checks.append(("env_manifest is a list", False, f"got {type(env_manifest).__name__}"))
        else:
            malformed = []
            for index, entry in enumerate(env_manifest):
                if not isinstance(entry, dict) or not isinstance(entry.get("provided"), bool):
                    malformed.append(f"#{index}")
                    continue
                if entry["provided"] is False:
                    name = next((entry[k] for k in ("key", "name", "env", "env_var", "variable", "service")
                                 if _nonempty_str(entry.get(k))), f"#{index}")
                    missing_keys.append(_clean_text(name, 80))
            checks.append(("env_manifest entries are objects with a boolean 'provided'", not malformed,
                           ", ".join(malformed)))

        other_ok = all(ok for _label, ok, _detail in checks)
        if missing_keys:
            checks.append(("Environment keys provided", False,
                           "ESCALATE_TO_L1: not provided: " + ", ".join(missing_keys)))
        if verdict == "LOCK_PHASE_0":
            checks.append(("Judge verdict: LOCK_PHASE_0", True, ""))
        elif verdict == "ESCALATE_TO_L1":
            checks.append(("Judge verdict: ESCALATE_TO_L1 (HaaS required)", False, ""))
        elif verdict == "EXPAND_RESEARCH":
            checks.append(("Judge verdict: EXPAND_RESEARCH (more research needed)", False, ""))
        escalate = verdict == "ESCALATE_TO_L1" or (bool(missing_keys) and other_ok and verdict == "LOCK_PHASE_0")
        return self._result("0", checks, escalate=escalate)

    def _gate_1(self) -> GateResult:
        checks: List[Tuple[str, bool, str]] = []
        checks.append((".git exists", os.path.exists(os.path.join(self.root, ".git")),
                       "" if os.path.exists(os.path.join(self.root, ".git")) else "run git init in the workspace"))
        gitignore = os.path.join(self.root, ".gitignore")
        text, problem = _read_text_limited(gitignore)
        if text is None:
            checks.append((".gitignore exists", False, problem))
        else:
            patterns = [line.strip() for line in text.splitlines()
                        if line.strip() and not line.strip().startswith("#")]
            checks.append((".gitignore is non-empty", bool(patterns), f"{len(patterns)} pattern(s)"))
            checks.append((".gitignore ignores .env", _gitignore_ignores(patterns, ".env"),
                           "" if _gitignore_ignores(patterns, ".env") else "add a .env pattern"))
        checks.append(("enterprise_state/ exists", os.path.isdir(self.enterprise_state), ""))
        ledger, l_problem = _load_json_file(self.strike_ledger)
        ledger_problems = [l_problem] if l_problem else _ledger_problems(ledger)
        checks.append(("STRIKE_LEDGER.json valid", not ledger_problems, "; ".join(ledger_problems)))
        checks.append(("ARCHITECTURE_STATE.md exists", os.path.isfile(self.architecture_state), ""))
        return self._result("1", checks)

    def _doc_checks(self, filename: str, template_relative: Optional[str], minimum: int,
                    checks: List[Tuple[str, bool, str]]) -> Optional[str]:
        path = os.path.join(self.root, filename)
        text, problem = _read_text_limited(path)
        if text is None:
            checks.append((f"{filename} exists", False, problem))
            return None
        template = _rendered_template(template_relative) if template_relative else None
        if _same_as_template(text, template):
            checks.append((f"{filename} filled in", False, "unchanged from its template"))
            return text
        new_chars = _new_content_chars(text, template)
        checks.append((f"{filename} has at least {minimum} characters of new content", new_chars >= minimum,
                       f"{new_chars} characters" + (" beyond the template" if template else "")))
        return text

    def _dag_nodes(self) -> Tuple[List[Any], str]:
        dag, problem = _load_json_file(self.jira_dag)
        if problem:
            return [], problem
        nodes, errors, _warnings = normalize_nodes(dag)
        if errors and not nodes:
            return [], errors[0]
        return [node.id for node in nodes], ""

    def _gate_2(self) -> GateResult:
        checks: List[Tuple[str, bool, str]] = []
        node_ids, problem = self._dag_nodes()
        checks.append(("JIRA_DAG.json has nodes", bool(node_ids), problem or f"{len(node_ids)} node(s)"))
        rationale = self._doc_checks("DAG_RATIONALE.md", None, MIN_PLAN_CHARS, checks)
        if rationale is not None and node_ids:
            missing = [str(n) for n in node_ids if not re.search(
                r"(?<![A-Za-z0-9_-])" + re.escape(str(n)) + r"(?![A-Za-z0-9_-])", rationale)]
            checks.append(("DAG_RATIONALE.md mentions every DAG node", not missing,
                           "missing: " + ", ".join(missing[:10]) if missing else f"{len(node_ids)} node(s)"))
        if len(node_ids) > 2:
            self._doc_checks("PRE_MORTEM.md", "workspace/PRE_MORTEM.md", MIN_PLAN_CHARS, checks)
        else:
            checks.append(("PRE_MORTEM.md not required (2 or fewer DAG nodes)", True, ""))
        self._doc_checks("EXECUTION_PLAN.md", "workspace/EXECUTION_PLAN.md", MIN_PLAN_CHARS, checks)
        self._doc_checks("EXECUTION_PLAN_V2.md", "workspace/EXECUTION_PLAN_V2.md", MIN_PLAN_CHARS, checks)
        return self._result("2", checks)

    def _gate_3(self) -> GateResult:
        checks: List[Tuple[str, bool, str]] = []
        report, problem = _load_json_file(self.pm_audit_report)
        if problem or not isinstance(report, dict):
            checks.append(("PM_AUDIT_REPORT.json readable", False, problem or "must be a JSON object"))
            report = {}
        for step in ("AA1", "AA2", "AA3", "AA4", "AA5"):
            data = report.get(step)
            if not isinstance(data, dict):
                checks.append((f"{step} present", False, "missing"))
                continue
            label = f"{step} ({_clean_text(data.get('step') or '?', 60)})"
            result = data.get("result")
            if result not in ("PASS", "WARN"):
                checks.append((f"{label} result is PASS or WARN", False, f"{result!r}"))
            else:
                checks.append((f"{label} result is PASS or WARN", True, result))
            checks.append((f"{step} has evidence", _nonempty_str(data.get("evidence")), ""))
        overall = report.get("overall_verdict")
        checks.append(("Overall verdict is APPROVE", overall == "APPROVE", f"{overall!r}"))
        active = len(self._active(self._read_ledger()["pm_audit_rejections"]))
        checks.append((f"PM audit rejections fewer than {MAX_PM_REJECTIONS}", active < MAX_PM_REJECTIONS,
                       f"{active} active"))
        return self._result("3", checks)

    def _ensure_spectral_ruleset(self) -> Tuple[bool, str]:
        if os.path.isfile(self.spectral_ruleset):
            return True, "present"
        try:
            with open(template_path("workspace/.spectral.yaml"), "rb") as handle:
                data = handle.read()
            with open(self.spectral_ruleset, "xb") as handle:
                handle.write(data)
        except FileExistsError:
            return True, "present"
        except OSError as error:
            return False, f"could not copy the template: {error}"
        return True, "copied from templates/workspace/.spectral.yaml"

    def _data_contract(self) -> Tuple[bool, str]:
        board = self._read_json(self.blackboard, {})
        meta = board.get("metadata") if isinstance(board, dict) and isinstance(board.get("metadata"), dict) else {}
        contracts = meta.get("contracts") if isinstance(meta.get("contracts"), dict) else {}
        declared = contracts.get("data_contract")
        if declared not in (None, ""):
            path = _resolve_inside(self.root, declared)
            if path is None:
                return False, f"metadata.contracts.data_contract {declared!r} must be a relative path inside the workspace"
            text, problem = _read_text_limited(path)
            if text is None or not text.strip():
                return False, f"{declared}: {problem or 'empty'}"
            return True, str(declared)
        for candidate in ("schema.prisma", os.path.join("prisma", "schema.prisma")):
            text, _problem = _read_text_limited(os.path.join(self.root, candidate))
            if text is not None and text.strip():
                return True, candidate.replace(os.sep, "/")
        text, problem = _read_text_limited(os.path.join(self.root, "DATA_CONTRACT.md"))
        if text is None:
            return False, "no DATA_CONTRACT.md, schema.prisma or metadata.contracts.data_contract"
        template = _rendered_template("workspace/DATA_CONTRACT.md")
        if _same_as_template(text, template) or _new_content_chars(text, template) == 0:
            return False, "DATA_CONTRACT.md is unchanged from its template"
        return True, "DATA_CONTRACT.md"

    def _gate_4(self, frontend_only: Optional[bool]) -> GateResult:
        if frontend_only is None:
            lock = self._read_lock() or {}
            frontend_only = bool(lock.get("frontend_only", False))
            source = "frontend_only recorded in .swarm_lock"
        else:
            source = "frontend_only requested by the caller"
        if frontend_only:
            return self._result("4", [("Contract gate skipped (frontend-only MVP)", True, source)])

        checks: List[Tuple[str, bool, str]] = []
        openapi = os.path.join(self.root, "openapi.yaml")
        text, problem = _read_text_limited(openapi)
        if text is None:
            checks.append(("openapi.yaml exists", False, problem))
        elif _same_as_template(text, _rendered_template("workspace/openapi.yaml")):
            checks.append(("openapi.yaml filled in", False, "unchanged from its template"))
        else:
            checks.append(("openapi.yaml filled in", True, ""))
        contract_ok, contract_detail = self._data_contract()
        checks.append(("Data contract present", contract_ok, contract_detail))
        if text is None:
            return self._result("4", checks)

        ruleset_ok, ruleset_detail = self._ensure_spectral_ruleset()
        checks.append(("Spectral ruleset (.spectral.yaml)", ruleset_ok, ruleset_detail))
        spectral = shutil.which("spectral")
        npx = shutil.which("npx")
        if spectral:
            command = [spectral, "lint", "--ruleset", self.spectral_ruleset, openapi]
        elif npx:
            command = [npx, "--yes", SPECTRAL_PACKAGE, "lint", "--ruleset", self.spectral_ruleset, openapi]
        else:
            checks.append(("Spectral lint", False,
                           "Spectral unavailable: install @stoplight/spectral-cli or Node.js (npx)"))
            return self._result("4", checks)
        if not ruleset_ok:
            return self._result("4", checks)
        try:
            run = subprocess.run(command, cwd=self.root, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=SPECTRAL_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            checks.append(("Spectral lint", False, f"timed out after {SPECTRAL_TIMEOUT_SECONDS}s"))
            return self._result("4", checks)
        except OSError as error:
            checks.append(("Spectral lint", False, f"Spectral unavailable: could not start: {error}"))
            return self._result("4", checks)
        output = " ".join((run.stdout + " " + run.stderr).split())
        checks.append(("Spectral lint exit 0", run.returncode == 0,
                       f"exit {run.returncode}" + (f": {output[-600:]}" if run.returncode and output else "")))
        return self._result("4", checks)

    def _gate_dag(self) -> GateResult:
        checks: List[Tuple[str, bool, str]] = []
        dag, problem = _load_json_file(self.jira_dag)
        if problem:
            checks.append(("JIRA_DAG.json readable", False, problem))
            return self._result("dag", checks)
        template = self._template("enterprise_state/JIRA_DAG.json")
        checks.append(("JIRA_DAG.json replaced the template", dag != template,
                       "unchanged from its template" if dag == template else ""))
        result = validate_dag_structure(dag, strict=True)
        if result.ok:
            checks.append(("DAG validation (graph and node schema)", True, f"{len(result.node_ids)} node(s)"))
        for error in result.errors:
            checks.append(("DAG validation", False, error))
        for warning in result.warnings:
            checks.append(("DAG warning (not blocking)", True, warning))
        return self._result("dag", checks)

    def _gate_ui_spec(self) -> GateResult:
        checks: List[Tuple[str, bool, str]] = []
        escalate = False
        ruling_path = os.path.join(self.root, "DELTA_RULING.json")
        critique_path = os.path.join(self.root, "DELTA_CRITIQUE_1.json")
        if os.path.exists(critique_path) or os.path.exists(ruling_path):
            ruling, problem = _load_json_file(ruling_path)
            verdict = ruling.get("verdict") if isinstance(ruling, dict) else None
            if problem or not isinstance(verdict, str):
                checks.append(("DELTA_RULING.json exists with verdict", False, problem or "no verdict"))
            else:
                verdict = verdict.strip().upper()
                if verdict in RULING_PASS:
                    checks.append(("DELTA_RULING verdict accepted", True, verdict))
                elif verdict == RULING_ESCALATE:
                    checks.append(("DELTA_RULING verdict accepted", False,
                                   "ESCALATE_TO_ORCHESTRATOR: the Orchestrator must settle the UI direction"))
                    escalate = True
                else:
                    checks.append(("DELTA_RULING verdict accepted", False, f"{verdict} (UI spec rejected)"))
        else:
            checks.append(("DELTA-Debate: skipped (no critique files)", True, ""))

        spec, problem = _load_json_file(self.ui_spec)
        if problem or not isinstance(spec, dict) or not spec:
            checks.append(("UI_SPEC.json exists", False, problem or "must be a non-empty JSON object"))
            return self._result("ui-spec", checks, escalate=escalate)
        checks.append(("UI_SPEC.json exists", True, ""))
        pages = spec.get("pages") if isinstance(spec.get("pages"), list) else []
        checks.append(("Pages defined", bool(pages), f"{len(pages)} page(s)"))
        design = spec.get("design_system") if isinstance(spec.get("design_system"), dict) else {}
        colors = design.get("colors") if isinstance(design.get("colors"), dict) else {}
        typography = design.get("typography") if isinstance(design.get("typography"), dict) else {}
        checks.append(("Color system populated", colors.get("primary") not in (None, ""), ""))
        checks.append(("Typography defined", typography.get("font_family") not in (None, ""), ""))
        breakpoints = spec.get("responsive_breakpoints")
        checks.append(("Responsive breakpoints defined", isinstance(breakpoints, list) and bool(breakpoints), ""))

        library = spec.get("component_library")
        library_name = library.get("name") if isinstance(library, dict) else library
        declared = library.get("components") if isinstance(library, dict) else None
        if not _nonempty_str(library_name):
            checks.append(("Component library selected", False, "set component_library"))
            return self._result("ui-spec", checks, escalate=escalate)
        canonical = canonical_component_library(library_name)
        checks.append(("Component library selected", True, canonical or library_name))
        available = set()
        if canonical:
            available.update(_component_key(c) for c in KNOWN_COMPONENTS[canonical])
        if isinstance(declared, list):
            available.update(_component_key(c) for c in declared if _component_name(c))
        elif canonical is None:
            checks.append((f"Components declared for '{library_name}'", False,
                           "libraries outside shadcn/ui, chakra-ui, mantine and radix-ui need "
                           "component_library.components"))
            return self._result("ui-spec", checks, escalate=escalate)
        for custom in spec.get("custom_components") or []:
            if _component_name(custom):
                available.add(_component_key(custom))
        problems = []
        for index, page in enumerate(pages):
            if not isinstance(page, dict):
                problems.append(f"page #{index} is not an object")
                continue
            for component in page.get("components") or []:
                name = _component_name(component)
                if not name:
                    problems.append(f"page '{page.get('name', index)}' has an unnamed component")
                elif _component_key(name) not in available:
                    problems.append(f"page '{page.get('name', index)}': '{name}' not in {canonical or library_name}")
        if problems:
            for problem_text in problems[:20]:
                checks.append(("Page component valid", False, problem_text))
        else:
            checks.append(("All page components valid", True, ""))
        return self._result("ui-spec", checks, escalate=escalate)

    def port_status(self, ports: Sequence[int] = DEV_PORTS) -> Dict[int, Dict[str, str]]:
        """Probe each port on 127.0.0.1 and ::1: 'in_use', 'refused' or another reason."""
        report: Dict[int, Dict[str, str]] = {}
        for port in ports:
            report[port] = {host: _probe_port(host, port) for host in PORT_HOSTS}
        return report

    def _gate_ports(self) -> GateResult:
        checks = []
        for port, hosts in self.port_status().items():
            busy = [host for host, state in hosts.items() if state == "in_use"]
            detail = "; ".join(f"{host}: {state}" for host, state in hosts.items())
            checks.append((f"Port {port} {'IN USE' if busy else 'clean'}", not busy, detail))
        return self._result("ports", checks)

    # ── strikes and escalation ───────────────────────────────────
    def record_strike(self, worker_id: str, description: str) -> Dict[str, object]:
        """Record a Grunt failure.  ``escalate`` is True once the worker has 3 consecutive strikes."""
        worker_id = _require_text(worker_id, "worker_id", 200)
        description = _require_text(description, "description", 4000)

        def mutate(ledger: Dict[str, Any]) -> None:
            ledger["total_strikes"] += 1
            ledger["strikes"].append({"worker_id": worker_id, "description": description,
                                      "timestamp": self._iso_now()})
            consecutive = ledger["consecutive_strikes"]
            current = consecutive.get(worker_id)
            consecutive[worker_id] = (current if _is_int(current) and current >= 0 else 0) + 1
        ledger = self._update_ledger(mutate)
        worker_strikes = ledger["consecutive_strikes"][worker_id]
        worker_total = sum(1 for s in ledger["strikes"] if isinstance(s, dict) and s.get("worker_id") == worker_id)
        active_staff = len(self._active(ledger["staff_interventions"]))
        self._say(f"STRIKE RECORDED: {worker_id} — {description}")
        self._say(f"  Worker strikes: {worker_strikes}/{MAX_STRIKES_PER_GRUNT}")
        self._say(f"  Total strikes:  {ledger['total_strikes']}")
        escalate = worker_strikes >= MAX_STRIKES_PER_GRUNT
        ceiling = active_staff >= MAX_STAFF_INTERVENTIONS
        if escalate:
            self.emit("ESCALATE_TO_STAFF_ENGINEER", f"{worker_id} has {worker_strikes} consecutive strikes",
                      text=f"  [SYSTEM: ESCALATE_TO_STAFF_ENGINEER] {worker_id}")
        if ceiling:
            self.emit("12_STRIKE_CEILING_HIT", f"strike recorded after {active_staff} staff interventions",
                      text="  [SYSTEM: 12_STRIKE_CEILING_HIT]")
        return {
            "worker_id": worker_id,
            "worker_strikes": worker_strikes,
            "worker_total_strikes": worker_total,
            "total_strikes": ledger["total_strikes"],
            "staff_interventions": active_staff,
            "escalate": escalate,
            "ceiling_hit": ceiling,
        }

    def record_staff(self, summary: str) -> Dict[str, object]:
        """Record a Staff Engineer intervention; the 4th active one halts for a human (exit 4)."""
        summary = _require_text(summary, "summary", 4000)
        reset_workers: List[str] = []

        def mutate(ledger: Dict[str, Any]) -> None:
            ledger["total_staff_engineer_interventions"] += 1
            consecutive = ledger["consecutive_strikes"]
            for worker, count in list(consecutive.items()):
                if _is_int(count) and count >= MAX_STRIKES_PER_GRUNT:
                    reset_workers.append(worker)
                    consecutive[worker] = 0
            ledger["staff_interventions"].append({"summary": summary, "timestamp": self._iso_now(),
                                                  "workers_reset": list(reset_workers)})
        ledger = self._update_ledger(mutate)
        active = len(self._active(ledger["staff_interventions"]))
        self._say(f"STAFF INTERVENTION #{ledger['total_staff_engineer_interventions']}: {summary}")
        result: Dict[str, object] = {
            "staff_interventions": active,
            "total_staff_interventions": ledger["total_staff_engineer_interventions"],
            "workers_reset": reset_workers,
            "ceiling_hit": False,
            "exit_code": 0,
            "recovery_manifest": None,
        }
        if active >= MAX_STAFF_INTERVENTIONS:
            description = (f"12-strike ceiling: {active} Staff Engineer interventions "
                           f"({ledger['total_strikes']} strikes recorded)")
            manifest = self._block_for_human("12_strike", description)
            self.emit("12_STRIKE_CEILING_HIT", description, text="[SYSTEM: 12_STRIKE_CEILING_HIT]")
            self.emit("HAAS_REQUEST", "12_STRIKE_CEILING_HIT: swarm halted awaiting human input",
                      text="[SYSTEM: HAAS_REQUEST] — 12_STRIKE_CEILING_HIT. Swarm should halt.")
            result.update({"ceiling_hit": True, "exit_code": EXIT_ESCALATED, "recovery_manifest": manifest})
        return result

    def record_pm_rejection(self, reason: str) -> Dict[str, object]:
        """Record a PM architecture rejection; the 3rd active one halts for a human (exit 4)."""
        reason = _require_text(reason, "reason", 4000)

        def mutate(ledger: Dict[str, Any]) -> None:
            ledger["pm_audit_rejections"].append({"reason": reason, "timestamp": self._iso_now()})
        ledger = self._update_ledger(mutate)
        active = len(self._active(ledger["pm_audit_rejections"]))
        self._say(f"PM REJECTION #{len(ledger['pm_audit_rejections'])}: {reason}")
        result: Dict[str, object] = {"pm_rejections": active, "halted": False, "exit_code": 0,
                                     "recovery_manifest": None}
        if active >= MAX_PM_REJECTIONS:
            description = f"PM rejected the architecture {active} times"
            manifest = self._block_for_human("pm_rejections", description)
            self.emit("HAAS_REQUEST", description,
                      text=f"[SYSTEM: HAAS_REQUEST] — PM rejected architecture {active} times.")
            result.update({"halted": True, "exit_code": EXIT_ESCALATED, "recovery_manifest": manifest})
        return result

    def _block_for_human(self, blocker_type: str, description: str) -> str:
        """Write BLOCKED_AWAITING_HUMAN, serialize the baton and write RECOVERY_MANIFEST.json."""
        now_iso = self._iso_now()
        self.merge_blackboard({
            "blocker_type": blocker_type,
            "blocker_description": description,
            "blocked_since": now_iso,
            "awaiting": "L1",
            "observer_attempts": 0,
            "escalated_to_l1": False,
            "resolution": None,
        }, status="BLOCKED_AWAITING_HUMAN", event="[SYSTEM: HAAS_REQUEST]", force=True)
        self.serialize_baton("HALTED", blocker_type)
        return self.write_recovery_manifest(reason=description, blocker_type=blocker_type)

    def _git(self, args: Sequence[str], timeout: float = 30) -> Optional[subprocess.CompletedProcess]:
        git = shutil.which("git")
        if not git:
            return None
        try:
            return subprocess.run([git, *args], cwd=self.root, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None

    def _git_snapshot(self) -> Dict[str, object]:
        info: Dict[str, object] = {"available": False, "commit": None, "branch": None,
                                   "dirty_paths": [], "error": None}
        inside = self._git(["rev-parse", "--is-inside-work-tree"])
        if inside is None:
            info["error"] = "git is not available"
            return info
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            info["error"] = "workspace is not inside a git repository"
            return info
        info["available"] = True
        head = self._git(["rev-parse", "--verify", "-q", "HEAD"])
        if head is not None and head.returncode == 0:
            info["commit"] = head.stdout.strip()
        branch = self._git(["rev-parse", "--abbrev-ref", "HEAD"])
        if branch is not None and branch.returncode == 0:
            info["branch"] = branch.stdout.strip()
        status = self._git(["status", "--porcelain=v1", "-z", "--untracked-files=all", "--", "."])
        if status is not None and status.returncode == 0:
            entries = status.stdout.split("\0")
            paths: List[str] = []
            index = 0
            while index < len(entries):
                entry = entries[index]
                index += 1
                if len(entry) < 4:
                    continue
                paths.append(entry[3:])
                if entry[0] in "RC":
                    index += 1  # skip the rename/copy source path
            info["dirty_paths"] = paths[:500]
            if len(paths) > 500:
                info["dirty_paths_truncated"] = len(paths)
        return info

    def write_recovery_manifest(self, *, reason: str, blocker_type: str) -> str:
        """Write RECOVERY_MANIFEST.json (git commit, dirty paths, failed nodes, reason, timestamp)."""
        ledger = self._read_ledger()
        failed: List[str] = []
        counts: Dict[str, int] = {}
        for strike in ledger["strikes"]:
            if not isinstance(strike, dict) or not _nonempty_str(strike.get("worker_id")):
                continue
            worker = strike["worker_id"]
            if worker not in counts:
                failed.append(worker)
            counts[worker] = counts.get(worker, 0) + 1
        last = next((s for s in reversed(ledger["strikes"]) if isinstance(s, dict)), None)
        lock = self._read_lock() or {}
        baton = self._read_json(self.baton_state, {})
        baton = baton if isinstance(baton, dict) else {}
        manifest = {
            "recovery_version": PROTOCOL_VERSION,
            "timestamp": self._iso_now(),
            "reason": reason,
            "blocker_type": blocker_type,
            "phase": lock.get("phase"),
            "session_id": lock.get("session_id"),
            "git": self._git_snapshot(),
            "failed_nodes": failed,
            "strike_counts": counts,
            "consecutive_strikes": dict(ledger["consecutive_strikes"]),
            "staff_interventions": len(self._active(ledger["staff_interventions"])),
            "pm_rejections": len(self._active(ledger["pm_audit_rejections"])),
            "last_strike": None if last is None else {
                "worker_id": last.get("worker_id"),
                "description": _clean_text(last.get("description"), 300),
                "timestamp": last.get("timestamp"),
            },
            "baton": {key: baton.get(key) for key in
                      ("current_task_node_id", "completed_nodes", "failed_nodes", "pending_nodes")},
            "policy": "Tracked and untracked files are preserved; destructive rollback needs operator approval.",
        }
        StateManager.write_json(self.recovery_manifest, manifest)
        return self.recovery_manifest

    def reset_consecutive_strikes(self, reason: str, *, source: str = "taskmanager") -> List[str]:
        """Zero every worker's consecutive strike count (history is kept)."""
        reset: List[str] = []

        def mutate(ledger: Dict[str, Any]) -> None:
            for worker, count in ledger["consecutive_strikes"].items():
                if _is_int(count) and count > 0:
                    reset.append(worker)
            ledger["consecutive_strikes"] = {}
            resets = ledger.get("strike_resets") if isinstance(ledger.get("strike_resets"), list) else []
            resets.append({"at": self._iso_now(), "by": source, "reason": _clean_text(reason, 300),
                           "workers": list(reset)})
            ledger["strike_resets"] = resets[-50:]
        self._update_ledger(mutate)
        return reset

    def _resolve_block(self, blocker_type: object) -> None:
        """After human input: mark the entries behind the block as resolved."""
        if blocker_type not in ("12_strike", "pm_rejections"):
            return
        stamp = self._iso_now()

        def mutate(ledger: Dict[str, Any]) -> None:
            key = "staff_interventions" if blocker_type == "12_strike" else "pm_audit_rejections"
            for entry in ledger[key]:
                if isinstance(entry, dict) and not entry.get("resolved_at"):
                    entry["resolved_at"] = stamp
            if blocker_type == "12_strike":
                ledger["consecutive_strikes"] = {}
        self._update_ledger(mutate)

    # ── resume ───────────────────────────────────────────────────
    def resume(self, *, respawn: Optional[Callable[[str], bool]] = None,
               consume_human_input: bool = True) -> Dict[str, object]:
        """Consume the relay baton and build the resume payload.

        Returns ``status``: ``idle`` (nothing to resume), ``blocked`` /
        ``halted`` (exit_code 2: a human must act first), ``resumed``, or
        ``respawn_failed``.  When ``respawn`` is given it is called with the
        payload before anything is committed; if it returns False nothing
        changes.  The human input is deleted after use; the full text is only
        returned in ``human_input`` (never printed or stored).  With
        ``consume_human_input=False`` the input file is left for the next
        resume (used by the heartbeat relay watchdog, whose respawn hook only
        receives the payload).
        """
        token = _acquire_resume_lock(path=self.resume_lock, clock=self._clock)
        if not token:
            raise ResumeLockBusy("Another --resume process is running. Wait and retry.")
        try:
            return self._resume_locked(respawn, consume_human_input)
        finally:
            _release_resume_lock(token, path=self.resume_lock)

    def _resume_locked(self, respawn: Optional[Callable[[str], bool]],
                       consume_human_input: bool = True) -> Dict[str, object]:
        baton = self._read_json(self.baton_state, {})
        baton = baton if isinstance(baton, dict) else {}
        status = baton.get("status", "IDLE")
        if status == "IDLE" or not status:
            self._say("ℹ️  No relay-baton pending. Nothing to resume.")
            return {"status": "idle", "exit_code": 0, "message": "No relay-baton pending."}

        lock = self._read_lock()
        meta = baton.get("metadata") if isinstance(baton.get("metadata"), dict) else {}
        warnings: List[str] = []
        baton_phase = baton.get("current_phase")
        if lock is not None and lock.get("phase") in PHASE_VALUES:
            phase = lock["phase"]
            if baton_phase not in (None, phase):
                warnings.append(f"baton phase {baton_phase!r} ignored; .swarm_lock says {phase}")
        elif baton_phase in PHASE_VALUES:
            phase = baton_phase
        else:
            live = self._read_json(self.live_status, {})
            live_phase = live.get("phase") if isinstance(live, dict) else None
            phase = live_phase if live_phase in PHASE_VALUES else Phase.PHASE_0_RESEARCH.value
            if baton_phase is not None:
                warnings.append(f"invalid baton phase {baton_phase!r}; using {phase}")
        session_id = (lock or {}).get("session_id") or meta.get("swarm_session_id")
        relay_count = baton.get("relay_count") if _is_int(baton.get("relay_count")) else 0

        self._say(f"\n{'='*60}")
        self._say(f" SUDARSHAN V{PROTOCOL_VERSION} — Relay-Baton Resume")
        self._say(f"{'='*60}")
        self._say(f"  Baton Status:   {status}")
        self._say(f"  Phase:          {phase}")
        self._say(f"  Relay Count:    {relay_count}")
        self._say(f"  Session:        {session_id or '?'}")
        for warning in warnings:
            self._say(f"  ⚠️  {warning}")

        if phase == Phase.HALTED.value:
            previous = (lock or {}).get("halted_from_phase")
            hint = f"--update-phase {previous} --force" if previous in PHASE_VALUES else "--update-phase <phase> --force"
            self._say(f"  ⚠️  Swarm is halted. Resolve the cause, then run {hint} and --resume.")
            return {"status": "halted", "exit_code": 2, "phase": phase, "message": "swarm is halted",
                    "warnings": warnings}

        board = self._read_json(self.blackboard, {})
        board = board if isinstance(board, dict) else {}
        human_text = ""
        if consume_human_input and os.path.exists(self.human_input):
            try:
                with open(self.human_input, "rb") as handle:
                    raw_text = handle.read(1_000_000).decode("utf-8", errors="replace")
                human_text = _human_input_text(raw_text)
            except OSError:
                human_text = ""
        blocked = board.get("status") == "BLOCKED_AWAITING_HUMAN"
        if blocked and not human_text:
            self._say("\n  ⚠️  Swarm is BLOCKED awaiting human input.")
            self._say(f"  Blocker: {_clean_text(board.get('blocker_description') or '?', 300)}")
            self._say("  Write response to: isolated_tasks/HUMAN_INPUT.txt")
            self._say("  Then re-run --resume")
            return {"status": "blocked", "exit_code": 2, "phase": phase,
                    "blocker_type": board.get("blocker_type"),
                    "blocker_description": board.get("blocker_description"), "warnings": warnings}

        new_relay = relay_count + 1
        completed = baton.get("completed_nodes") if isinstance(baton.get("completed_nodes"), list) else []
        failed = baton.get("failed_nodes") if isinstance(baton.get("failed_nodes"), list) else []
        pending = baton.get("pending_nodes") if isinstance(baton.get("pending_nodes"), list) else []
        current_task = baton.get("current_task_node_id")
        payload = (
            f"RESUME SEQUENCE: Read enterprise_state/BATON_STATE.json, "
            f"enterprise_state/SUPER_PROMPT_MUTATIONS.json (mutations override original assumptions), "
            f"enterprise_state/JIRA_DAG.json, enterprise_state/ARCHITECTURE_STATE.md, "
            f"and enterprise_state/BLACKBOARD_STATUS.json (contains model pricing data). "
            f"You are resuming from {phase} "
            f"(relay #{new_relay}). "
            f"Completed nodes: {completed}. "
            f"Failed nodes: {failed}. "
            f"Pending nodes: {pending}. "
            f"Continue execution from current_task: {current_task or 'next pending node'}."
        )
        preview = redact_preview(human_text) if human_text else None
        if human_text:
            payload += (
                f"\n\nHuman input received ({len(human_text)} chars; preview: \"{preview}\"). "
                "The host passes the full text to the resumed session; it was removed from disk. "
                "Incorporate it and proceed."
            )

        if respawn is not None:
            try:
                accepted = bool(respawn(payload))
            except Exception as error:  # host hooks are untrusted
                accepted = False
                warnings.append(f"respawn failed: {error}")
            if not accepted:
                return {"status": "respawn_failed", "exit_code": 1, "phase": phase, "payload": payload,
                        "warnings": warnings}

        if blocked:
            self._resolve_block(board.get("blocker_type"))
            self.merge_blackboard({
                "resolution": f"Human input received ({len(human_text)} chars)",
                "last_blocker": {"type": board.get("blocker_type"),
                                 "description": board.get("blocker_description"),
                                 "blocked_since": board.get("blocked_since"),
                                 "resolved_at": self._iso_now()},
                "blocker_type": None, "blocker_description": None, "blocked_since": None,
                "awaiting": None, "escalated_to_l1": False,
            }, status="RESOLVED", force=True)
            self._say(f"\n  ✅ Human input detected ({len(human_text)} chars). Clearing block.")

        now = int(self._now())

        def commit_baton(state: Dict[str, Any]) -> None:
            for key, value in (("completed_nodes", completed), ("failed_nodes", failed),
                               ("pending_nodes", pending)):
                state[key] = value
            state["status"] = "RESUMED"
            state["current_phase"] = phase
            state["relay_count"] = new_relay
            state["metadata"]["last_serialized_at"] = self._iso_now()
            state["metadata"]["resumed_at"] = self._iso_now()
            if session_id:
                state["metadata"]["swarm_session_id"] = session_id
            for key in ("relay_pending_since", "relay_watchdog_at", "relay_watchdog_attempts"):
                state["metadata"].pop(key, None)
        self._update_baton(commit_baton)

        with locked_path(self.swarm_lock):
            current = self._read_lock()
            fresh = dict(current) if current else {}
            created_at = fresh.get("created_at") if _is_int(fresh.get("created_at")) else meta.get("swarm_created_epoch")
            fresh.update({
                "last_active_timestamp": now,
                "created_at": created_at if _is_int(created_at) else now,
                "session_id": session_id or f"session_{now}",
                "phase": phase,
            })
            fresh.setdefault("gates_passed", [])
            fresh.setdefault("frontend_only", False)
            StateManager._write_json_unlocked(self.swarm_lock, fresh)

        if human_text:
            try:
                os.remove(self.human_input)
            except OSError:
                warnings.append("could not delete isolated_tasks/HUMAN_INPUT.txt")

        self._say(f"\n{'='*60}")
        self._say(" RESUME PAYLOAD (pass this to your Orchestrator spawn):")
        self._say(f"{'='*60}")
        self._say(payload)
        self._say(f"{'='*60}")
        self._say(f"\n  ✅ Baton consumed. .swarm_lock refreshed. "
                  f"Execution state preserved across {new_relay} relay(s).")
        self._say("  Spawn a fresh Orchestrator with the payload above.\n")
        self.write_live_status("RESUMED", "Relay baton resumed and payload emitted", phase=phase,
                               extra={"relay_count": new_relay, "current_task": current_task})
        return {
            "status": "resumed",
            "exit_code": 0,
            "phase": phase,
            "payload": payload,
            "relay_count": new_relay,
            "session_id": session_id,
            "human_input": human_text or None,
            "human_input_preview": preview,
            "human_input_chars": len(human_text),
            "warnings": warnings,
        }

    # ── phase tags, ports, parallel plan ─────────────────────────
    def tag_phase(self, n: int) -> Dict[str, object]:
        """Commit the state files and phase artifacts that exist, then tag ``sudarshan/phase{n}-complete``."""
        if isinstance(n, str) and n.strip().isdigit():
            n = int(n.strip())
        if not _is_int(n) or not 0 <= n <= 5:
            raise TaskManagerError(f"phase number must be an integer from 0 to 5, got {n!r}")
        tag = f"sudarshan/phase{n}-complete"
        inside = self._git(["rev-parse", "--is-inside-work-tree"])
        if inside is None:
            raise TaskManagerError("git is not available; cannot tag the phase")
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            raise TaskManagerError(f"{self.root} is not inside a git repository; run git init first")
        existing = self._git(["rev-parse", "-q", "--verify", f"refs/tags/{tag}"])
        if existing is not None and existing.returncode == 0:
            raise TaskManagerError(f"tag {tag} already exists; refusing to move it")

        candidates: List[str] = []
        if os.path.isdir(self.enterprise_state):
            for pattern in ("*.json", "*.md", "*.jsonl"):
                candidates.extend(sorted(glob.glob(os.path.join(self.enterprise_state, pattern))))
        for name in ("STRICT_CONSTRAINTS.json", "openapi.yaml", ".spectral.yaml", "DATA_CONTRACT.md",
                     "schema.prisma", "PRE_MORTEM.md", "EXECUTION_PLAN.md", "EXECUTION_PLAN_V2.md",
                     "DAG_RATIONALE.md", "AUTOPSY.md", "COMPLETION_REPORT.md", "DELTA_RULING.json",
                     "UI_REFERENCES.json", "UI_SPEC_DRAFT.json"):
            candidates.append(os.path.join(self.root, name))
        candidates.extend(sorted(glob.glob(os.path.join(self.root, "DELTA_CRITIQUE_*.json"))))
        candidates.extend(sorted(glob.glob(os.path.join(self.root, "UI_SPEC_V[2-5].json"))))
        if os.path.isdir(self.research_cache):
            for directory, _dirs, files in os.walk(self.research_cache):
                candidates.extend(os.path.join(directory, f) for f in sorted(files))

        core = {"JIRA_DAG.json", "RESEARCH_MANIFEST.json", "SCOPE_MANIFEST.json", "UI_SPEC.json"}
        paths: List[str] = []
        skipped: List[str] = []
        for path in candidates:
            base = os.path.basename(path)
            if not os.path.isfile(path) or (base.startswith(".") and base != ".spectral.yaml"):
                continue
            if base.endswith((".tmp", ".lock", ".bak")):
                continue
            if base.endswith(".json"):
                _data, problem = _load_json_file(path)
                if problem:
                    if base in core:
                        raise TaskManagerError(f"core state file {base} is {problem}; fix it before tagging")
                    skipped.append(f"{base} ({problem})")
                    continue
            paths.append(os.path.relpath(path, self.root).replace(os.sep, "/"))
        ignored_paths = self._ignored(paths)
        for path in ignored_paths:
            skipped.append(f"{path} (ignored by .gitignore)")
        paths = [p for p in paths if p not in ignored_paths]

        committed = False
        if paths:
            added = self._git(["add", "--", *paths])
            if added is None or added.returncode != 0:
                raise TaskManagerError("git add failed: " + _last_line(added))
            staged = self._git(["diff", "--cached", "--quiet", "--", *paths])
            if staged is None or staged.returncode not in (0, 1):
                raise TaskManagerError("git diff failed: " + _last_line(staged))
            if staged.returncode == 1:
                result = self._git(["commit", "-m", f"SUDARSHAN: Phase {n} complete", "--", *paths], timeout=60)
                if result is None or result.returncode != 0:
                    raise TaskManagerError("git commit failed: " + _last_line(result))
                committed = True
        head = self._git(["rev-parse", "--verify", "-q", "HEAD"])
        if head is None or head.returncode != 0:
            raise TaskManagerError("nothing to tag: the repository has no commits yet")
        tagged = self._git(["tag", tag])
        if tagged is None or tagged.returncode != 0:
            raise TaskManagerError(f"git tag {tag} failed: " + _last_line(tagged))
        return {"tag": tag, "commit": head.stdout.strip(), "committed": committed, "paths": paths,
                "skipped": skipped}

    def _ignored(self, paths: Sequence[str]) -> List[str]:
        if not paths:
            return []
        git = shutil.which("git")
        if not git:
            return []
        try:
            result = subprocess.run([git, "check-ignore", "-z", "--stdin"], cwd=self.root,
                                    input="\0".join(paths) + "\0", capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=30)
        except (OSError, subprocess.SubprocessError):
            return []
        if result.returncode not in (0, 1):
            return []
        return [p.replace("\\", "/") for p in result.stdout.split("\0") if p]

    def cleanup_ports(self, ports: Optional[Sequence[int]] = None) -> Dict[str, object]:
        """Run ``npx kill-port`` per dev port, then re-probe; exit_code 1 if any port is still busy."""
        ports = list(DEV_PORTS if ports is None else ports)
        npx = shutil.which("npx")
        report: Dict[int, Dict[str, object]] = {}
        for port in ports:
            entry: Dict[str, object] = {"killed": False, "exit_code": None, "error": None}
            if not npx:
                entry["error"] = "npx unavailable (install Node.js)"
            else:
                try:
                    run = subprocess.run([npx, "--yes", KILL_PORT_PACKAGE, str(port)], capture_output=True,
                                         text=True, encoding="utf-8", errors="replace", timeout=60)
                    entry["exit_code"] = run.returncode
                    entry["killed"] = run.returncode == 0
                    if run.returncode != 0:
                        entry["error"] = " ".join((run.stderr or run.stdout or "").split())[-300:] or \
                            f"kill-port exited {run.returncode}"
                except subprocess.TimeoutExpired:
                    entry["error"] = "kill-port timed out after 60s"
                except OSError as error:
                    entry["error"] = f"could not start npx: {error}"
            report[port] = entry
        after = self.port_status(ports)
        busy = []
        for port in ports:
            states = after[port]
            report[port]["busy_after"] = any(state == "in_use" for state in states.values())
            if report[port]["busy_after"]:
                busy.append(port)
            if report[port]["error"]:
                self._say(f"  ⚠️  Port {port}: kill-port failed: {report[port]['error']}")
            if report[port]["busy_after"]:
                self._say(f"  ❌ Port {port} still in use")
            else:
                self._say(f"  ✅ Port {port} clean")
        self._say("  🛡️  Keeping port 8080 (SearXNG) alive.")
        return {"ports": report, "busy": busy, "ok": not busy, "exit_code": 1 if busy else 0}

    def parallel_info(self) -> Dict[str, object]:
        """Parallel plan of JIRA_DAG.json; also merged into blackboard ``metadata.performance``."""
        dag, problem = _load_json_file(self.jira_dag)
        if problem:
            raise TaskManagerError(f"DAG not readable at {self.jira_dag}: {problem}")
        plan = parallel_plan(dag)
        info = plan.to_dict()

        def mutate(board: Dict[str, Any]) -> Dict[str, Any]:
            if not isinstance(board.get("metadata"), dict):
                board["metadata"] = {}
            board["metadata"]["performance"] = {
                "parallel_batches": len(plan.batches),
                "max_parallelism": plan.max_parallelism,
                "estimated_speedup": info["estimated_speedup"],
                "total_dag_nodes": plan.total_nodes + len(plan.unscheduled),
            }
            return board
        try:
            self._update(self.blackboard, mutate, lambda: self._template("enterprise_state/BLACKBOARD_STATUS.json"))
        except (StateFileError, OSError, TimeoutError):
            pass
        return info


# ═══════════════════════════════════════════════════════════════
# MODULE HELPERS USED BY THE GATES
# ═══════════════════════════════════════════════════════════════
def _last_line(result: Optional[subprocess.CompletedProcess]) -> str:
    if result is None:
        return "git is not available"
    lines = (result.stderr or result.stdout or "").strip().splitlines()
    return lines[-1] if lines else f"exit code {result.returncode}"


def _gitignore_ignores(patterns: Sequence[str], name: str) -> bool:
    """Whether a list of .gitignore patterns ignores the top-level file ``name`` (last match wins)."""
    import fnmatch

    ignored = False
    for pattern in patterns:
        negate = pattern.startswith("!")
        body = pattern[1:] if negate else pattern
        body = body.strip()
        if body.endswith("/") or not body:
            continue
        if body.startswith("**/"):
            body = body[3:]
        body = body.lstrip("/")
        if "/" in body:
            continue
        if fnmatch.fnmatchcase(name, body):
            ignored = not negate
    return ignored


def _ledger_problems(ledger: Any) -> List[str]:
    if not isinstance(ledger, dict):
        return ["must contain a JSON object"]
    problems = []
    if not _nonempty_str(ledger.get("ledger_version")):
        problems.append("ledger_version missing")
    for key in ("total_strikes", "total_staff_engineer_interventions"):
        if not _is_int(ledger.get(key)) or ledger[key] < 0:
            problems.append(f"{key} must be a non-negative integer")
    if not _is_number(ledger.get("total_session_cost_usd")):
        problems.append("total_session_cost_usd must be a number")
    for key in ("strikes", "staff_interventions", "pm_audit_rejections", "token_usage"):
        if not isinstance(ledger.get(key), list):
            problems.append(f"{key} must be a list")
    if "consecutive_strikes" in ledger and not isinstance(ledger["consecutive_strikes"], dict):
        problems.append("consecutive_strikes must be an object")
    return problems


LIBRARY_ALIASES = {
    "shadcn": "shadcn/ui", "shadcn/ui": "shadcn/ui", "shadcn-ui": "shadcn/ui", "shadcnui": "shadcn/ui",
    "chakra": "chakra-ui", "chakra-ui": "chakra-ui", "chakraui": "chakra-ui", "@chakra-ui/react": "chakra-ui",
    "mantine": "mantine", "mantine-ui": "mantine", "@mantine/core": "mantine",
    "radix": "radix-ui", "radix-ui": "radix-ui", "radixui": "radix-ui", "radix-themes": "radix-ui",
    "@radix-ui/themes": "radix-ui", "radix-primitives": "radix-ui",
}

KNOWN_COMPONENTS = {
    "shadcn/ui": [
        "Accordion", "Alert", "AlertDialog", "AspectRatio", "Avatar", "Badge", "Breadcrumb", "Button",
        "Calendar", "Card", "Carousel", "Chart", "Checkbox", "Collapsible", "Combobox", "Command",
        "ContextMenu", "DataTable", "DatePicker", "Dialog", "Drawer", "Dropdown", "DropdownMenu", "Form",
        "HoverCard", "Input", "InputOTP", "Label", "Menubar", "NavigationMenu", "Pagination", "Popover",
        "Progress", "RadioGroup", "Resizable", "ScrollArea", "Select", "Separator", "Sheet", "Sidebar",
        "Skeleton", "Slider", "Sonner", "Switch", "Table", "Tabs", "Textarea", "Toast", "Toggle",
        "ToggleGroup", "Tooltip",
    ],
    "chakra-ui": [
        "Accordion", "Alert", "Avatar", "Badge", "Box", "Button", "Card", "Center", "Checkbox", "Container",
        "Dialog", "Divider", "Drawer", "Field", "Flex", "Grid", "Heading", "HStack", "Icon", "IconButton",
        "Image", "Input", "Link", "List", "Menu", "Modal", "NumberInput", "PinInput", "Popover", "Progress",
        "Radio", "Select", "SimpleGrid", "Skeleton", "Slider", "Spacer", "Spinner", "Stack", "Stat",
        "Switch", "Table", "Tabs", "Tag", "Text", "Textarea", "Toast", "Tooltip", "VStack", "Wrap",
    ],
    "mantine": [
        "Accordion", "ActionIcon", "Alert", "Anchor", "AppShell", "Autocomplete", "Avatar", "Badge", "Box",
        "Burger", "Button", "Card", "Center", "Checkbox", "Chip", "Container", "Divider", "Drawer", "Flex",
        "Grid", "Group", "Image", "Indicator", "Loader", "Menu", "Modal", "MultiSelect", "NavLink",
        "Notification", "NumberInput", "Pagination", "Paper", "PasswordInput", "Popover", "Progress",
        "Radio", "ScrollArea", "SegmentedControl", "Select", "SimpleGrid", "Skeleton", "Slider", "Stack",
        "Stepper", "Switch", "Table", "Tabs", "Text", "TextInput", "Textarea", "ThemeIcon", "Title", "Tooltip",
    ],
    "radix-ui": [
        "AccessibleIcon", "Accordion", "AlertDialog", "AspectRatio", "Avatar", "Badge", "Box", "Button",
        "Callout", "Card", "Checkbox", "Code", "Collapsible", "Container", "ContextMenu", "Dialog",
        "DropdownMenu", "Flex", "Form", "Grid", "Heading", "HoverCard", "IconButton", "Label", "Link",
        "Menubar", "NavigationMenu", "Popover", "Portal", "Progress", "RadioGroup", "ScrollArea", "Section",
        "Select", "Separator", "Slider", "Slot", "Switch", "Table", "Tabs", "Text", "TextArea", "TextField",
        "Toast", "Toggle", "ToggleGroup", "Toolbar", "Tooltip", "VisuallyHidden",
    ],
}


def canonical_component_library(name: object) -> Optional[str]:
    """Map a library name (any case, common aliases, version suffix) to a built-in key."""
    if not isinstance(name, str):
        return None
    key = re.sub(r"\s+", "-", name.strip().lower())
    key = re.sub(r"-?v\d+(?:\.\d+)*$", "", key)
    return LIBRARY_ALIASES.get(key)


def _component_name(component: object) -> Optional[str]:
    if isinstance(component, str) and component.strip():
        return component.strip()
    if isinstance(component, dict):
        for key in ("name", "component"):
            if _nonempty_str(component.get(key)):
                return component[key].strip()
    return None


def _component_key(component: object) -> str:
    name = _component_name(component) or ""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _probe_port(host: str, port: int, timeout: float = 0.5) -> str:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
    except OSError:
        return "unsupported"
    try:
        sock.settimeout(timeout)
        code = sock.connect_ex((host, port))
    except OSError as error:
        return f"error ({error.__class__.__name__})"
    finally:
        sock.close()
    if code == 0:
        return "in_use"
    if code in (errno.ECONNREFUSED, 10061):
        return "refused"
    if code in _UNAVAILABLE_ERRNOS:
        return "unavailable"
    if code in _TIMEOUT_ERRNOS:
        return "timeout"
    return f"errno {code}"


_UNAVAILABLE_ERRNOS = {
    getattr(errno, name) for name in ("EADDRNOTAVAIL", "EAFNOSUPPORT", "ENETUNREACH", "EHOSTUNREACH")
    if hasattr(errno, name)
} | {10047, 10049, 10051, 10065}
_TIMEOUT_ERRNOS = {
    getattr(errno, name) for name in ("EAGAIN", "EWOULDBLOCK", "ETIMEDOUT", "EINPROGRESS")
    if hasattr(errno, name)
} | {10035, 10060}


# ═══════════════════════════════════════════════════════════════
# CLI ENTRY POINT (thin wrapper over TaskWorkspace)
# ═══════════════════════════════════════════════════════════════
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=f"SUDARSHAN V{PROTOCOL_VERSION} — Task Manager Toolkit",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python3 taskmanager.py --init \"Build AI dating platform\"\n"
            "  python3 taskmanager.py --resume\n"
            "  python3 taskmanager.py --check-gate 1\n"
            "  python3 taskmanager.py --check-gate dag\n"
            "  python3 taskmanager.py --record-strike grunt_SETUP \"npm install failed\"\n"
            "  python3 taskmanager.py --record-cost phase_2 grunt_SETUP 5000 2000\n"
            "  python3 taskmanager.py --invoice --model gpt-4o\n"
            "  python3 taskmanager.py --status\n"
            "  python3 taskmanager.py --abort\n"
            "  python3 taskmanager.py --cleanup-ports\n"
            "  python3 taskmanager.py --record-search\n"
            "  python3 taskmanager.py --tag-phase 0\n"
            "  python3 taskmanager.py --update-phase phase_3_cicd\n"
            "  python3 taskmanager.py --check-gate-ui-spec\n"
            "  python3 taskmanager.py --check-budget\n"
            "\nExit codes: 0 ok; 1 failed or refused; 2 escalate or still blocked (gate 0, ui-spec, "
            "--resume); 3 budget exceeded; 4 halted for a human (12-strike ceiling, 3 PM rejections)."
        ))
    p.add_argument("--init", metavar="DIRECTIVE", help="Bootstrap workspace and compile Super Prompt")
    p.add_argument("--resume", action="store_true", help="Resume from BATON_STATE.json (Relay-Baton)")
    p.add_argument("--check-gate", metavar="N", help="Run gate validator (0,1,2,3,4,dag,ui-spec,ports)")
    p.add_argument("--status", action="store_true", help="Print current system status")
    p.add_argument("--abort", action="store_true", help="Delete .swarm_lock and reset the blackboard status")
    p.add_argument("--record-strike", nargs=2, metavar=("WORKER_ID", "DESCRIPTION"), help="Record a failure strike")
    p.add_argument("--record-staff", metavar="SUMMARY", help="Record a Staff Engineer intervention")
    p.add_argument("--record-pm-rejection", metavar="REASON", help="Record a PM architecture rejection")
    p.add_argument("--record-cost", nargs=4, metavar=("PHASE", "ROLE", "IN_TOKENS", "OUT_TOKENS"),
                   help="Record token usage and cost")
    p.add_argument("--invoice", action="store_true", help="Generate cost invoice")
    p.add_argument("--cleanup-ports", action="store_true", help="Kill dev servers on common ports (Phase 5)")
    p.add_argument("--check-gate-ui-spec", action="store_true", help="Validate UI_SPEC.json schema (Gate 4b)")
    p.add_argument("--record-search", action="store_true", help="Increment Phase 0 search counter (exit 1 on limit)")
    p.add_argument("--tag-phase", metavar="PHASE_NUM", help="Commit phase artifacts and tag sudarshan/phaseN-complete")
    p.add_argument("--update-phase", metavar="PHASE_NAME", help="Update current phase in .swarm_lock")
    p.add_argument("--frontend-only", action="store_true", help="Skip API contract gate")
    p.add_argument("--workspace", metavar="DIR", help="Override workspace root directory")
    p.add_argument("--model", metavar="MODEL_ID",
                   help="Model ID for pricing (--init, --record-cost, --invoice), e.g. gpt-4o")
    p.add_argument("--preflight", action="store_true",
                   help="Run host dependency checks (Node, Docker, SearXNG) without acquiring a lock")
    p.add_argument("--skip-preflight", action="store_true",
                   help="Skip host dependency checks for offline or degraded smoke tests")
    p.add_argument("--check-budget", action="store_true",
                   help="Check spend vs budget. Exit 0=OK, Exit 3=BUDGET_EXCEEDED")
    p.add_argument("--parallel-info", action="store_true", help="Analyze DAG for parallel execution opportunities")
    p.add_argument("--force", action="store_true",
                   help="Override a live .swarm_lock (--init), phase rules (--update-phase), "
                        "or a pre-flight budget halt")
    return p


def _dispatch(args: argparse.Namespace, ws: TaskWorkspace, parser: argparse.ArgumentParser) -> int:
    if args.preflight:
        return int(ws.preflight()["exit_code"])
    if args.check_budget:
        return int(ws.check_budget()["exit_code"])
    if args.init:
        try:
            ws.init(args.init, frontend_only=args.frontend_only, model_id=args.model or "default",
                    skip_preflight=args.skip_preflight, force=args.force)
        except PreflightError as error:
            return int(error.result.get("exit_code") or 1)
        return 0
    if args.resume:
        if not args.skip_preflight:
            preflight = ws.preflight()
            if preflight["exit_code"] == 1 or (preflight["exit_code"] == 3 and not args.force):
                return int(preflight["exit_code"])
        return int(ws.resume()["exit_code"])
    if args.status:
        ws.status()
        return 0
    if args.abort:
        ws.abort()
        return 0
    if args.check_gate is not None:
        try:
            gate = normalize_gate(args.check_gate)
        except ValueError as error:
            print(str(error))
            return 1
        return _run_gate(ws, gate, args.frontend_only)
    if args.record_strike:
        ws.record_strike(args.record_strike[0], args.record_strike[1])
        return 0
    if args.record_staff:
        return int(ws.record_staff(args.record_staff)["exit_code"])
    if args.record_pm_rejection:
        return int(ws.record_pm_rejection(args.record_pm_rejection)["exit_code"])
    if args.record_cost:
        phase, role, raw_in, raw_out = args.record_cost
        tokens = []
        for label, raw in (("IN_TOKENS", raw_in), ("OUT_TOKENS", raw_out)):
            if not re.fullmatch(r"\d+", raw.strip()):
                print(f"❌ {label} must be a non-negative integer, got {raw!r}")
                return 1
            tokens.append(int(raw.strip()))
        ws.record_cost(phase, role, tokens[0], tokens[1], model=args.model)
        return 0
    if args.invoice:
        ws.invoice(model=args.model)
        return 0
    if args.cleanup_ports:
        return int(ws.cleanup_ports()["exit_code"])
    if args.check_gate_ui_spec:
        return _run_gate(ws, "ui-spec", args.frontend_only)
    if args.record_search:
        return 1 if ws.record_search()["limit_hit"] else 0
    if args.update_phase is not None:
        try:
            ws.update_phase(args.update_phase, force=args.force)
        except SwarmLockMissing:
            print("ℹ️  No .swarm_lock exists to update.")
        return 0
    if args.tag_phase is not None:
        print("  Staging verified artifacts for phase snapshot:")
        result = ws.tag_phase(args.tag_phase)
        for path in result["paths"]:
            print(f"   + {path}")
        for skipped in result["skipped"]:
            print(f"   ⏭️ Skipped {skipped}")
        how = "new commit" if result["committed"] else "no changes; tagged HEAD"
        print(f"✅ Git tag created: {result['tag']} ({how} {str(result['commit'])[:12]})")
        return 0
    if args.parallel_info:
        if not os.path.exists(ws.jira_dag):
            print(f"ERROR: DAG not found at {ws.jira_dag}")
            return 1
        info = ws.parallel_info()
        print(json.dumps(info, indent=2, default=str))
        if info["unscheduled"]:
            print("ERROR: nodes cannot be scheduled: " + ", ".join(map(str, info["unscheduled"])), file=sys.stderr)
            return 1
        return 0
    parser.print_help()
    return 0


def _run_gate(ws: TaskWorkspace, gate: str, frontend_only_flag: bool) -> int:
    result = ws.check_gate(gate, frontend_only=True if frontend_only_flag else None)
    if result.exit_code == 2 and gate == "0":
        print("  GATE_0_HAAS: Escalate to L1 (Judge verdict ESCALATE_TO_L1 or environment keys "
              "not provided). HaaS required.")
    elif result.exit_code == 2:
        print("  GATE_4B_ESCALATION: DELTA_RULING is ESCALATE_TO_ORCHESTRATOR; the Orchestrator decides.")
    return result.exit_code


def main(argv: Optional[Sequence[str]] = None) -> int:
    ensure_utf8_stdio()
    parser = _build_parser()
    args = parser.parse_args(argv)
    root = os.path.abspath(args.workspace or os.environ.get("SUDARSHAN_WORKSPACE") or os.getcwd())
    _set_workspace_globals(root)
    ws = TaskWorkspace(root)
    try:
        return _dispatch(args, ws, parser)
    except (TaskManagerError, ValueError) as error:
        print(f"❌ {error}")
        return 1
    except TimeoutError as error:
        print(f"❌ State file is locked by another process: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
