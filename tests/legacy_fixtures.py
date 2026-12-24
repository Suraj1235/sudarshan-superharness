"""Shared helpers for the legacy toolkit tests (not collected as a test module)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from protocol_assets import load_template_text  # noqa: E402
from taskmanager import TaskWorkspace  # noqa: E402

GIT = shutil.which("git")


def make_temp_dir(testcase) -> str:
    path = tempfile.mkdtemp(prefix="sudarshan-legacy-")
    testcase.addCleanup(shutil.rmtree, path, True)
    return path


def write_json(root: str, relative: str, data) -> str:
    path = os.path.join(root, *relative.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
    return path


def read_json(root: str, relative: str):
    with open(os.path.join(root, *relative.split("/")), "r", encoding="utf-8") as handle:
        return json.load(handle)


def write_text(root: str, relative: str, text: str) -> str:
    path = os.path.join(root, *relative.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    return path


def new_workspace(testcase, directive: str = "Build a todo REST API with auth", **kwargs):
    """A bootstrapped workspace (silent) and its root."""
    root = make_temp_dir(testcase)
    workspace = TaskWorkspace(root, echo=None)
    workspace.init(directive, skip_preflight=True, **kwargs)
    return workspace, root


def read_lock(root: str):
    return read_json(root, ".swarm_lock")


def set_lock_fields(root: str, **fields) -> None:
    lock = read_lock(root)
    lock.update(fields)
    write_json(root, ".swarm_lock", lock)


FILLER = (
    "This section was written for the test project. It records concrete decisions, the reasons "
    "behind them, the owners of each risk, and the checks that prove the mitigation works in CI. "
)


def fill_gate0(root: str, sources: int = 10, consulted=None, env_manifest=None) -> None:
    manifest = read_json(root, "enterprise_state/RESEARCH_MANIFEST.json")
    manifest["sources"] = [
        {"id": f"SRC-{index:03d}", "url": f"https://example.com/source/{index}", "title": f"Source {index}"}
        for index in range(1, sources + 1)
    ]
    manifest["env_manifest"] = env_manifest or []
    write_json(root, "enterprise_state/RESEARCH_MANIFEST.json", manifest)
    write_json(root, "enterprise_state/RESEARCH_VERDICT.json", {
        "sources_consulted": sources if consulted is None else consulted,
        "ambiguities_remaining": [],
        "coverage_gaps": [],
        "verdict": "LOCK_PHASE_0",
    })
    scope = read_json(root, "enterprise_state/SCOPE_MANIFEST.json")
    scope.update({"core": ["Todo CRUD API", "Token auth"], "node_count_estimate": 3})
    write_json(root, "enterprise_state/SCOPE_MANIFEST.json", scope)
    write_json(root, "STRICT_CONSTRAINTS.json", [
        {"rule": "Rate limit: 100 requests per minute per user", "source": "SRC-001"},
    ])


DAG_NODES = [
    {"id": "N1", "title": "Database schema", "squad": "backend", "status": "PENDING",
     "dependencies": [], "acceptance": ["migrations apply cleanly"]},
    {"id": "N2", "title": "Todo API", "squad": "backend", "status": "PENDING",
     "dependencies": ["N1"], "acceptance": ["CRUD endpoints return 2xx"]},
    {"id": "N3", "title": "Auth middleware", "squad": "backend", "status": "PENDING",
     "dependencies": ["N1"], "acceptance": ["unauthenticated requests get 401"]},
]


def fill_dag(root: str, nodes=None) -> None:
    write_json(root, "enterprise_state/JIRA_DAG.json", {"nodes": nodes if nodes is not None else DAG_NODES})


def fill_plan_document(root: str, name: str, template: str) -> None:
    write_text(root, name, load_template_text(template) + "\n## Filled In\n" + FILLER * 2 + "\n")


def fill_gate1(root: str) -> None:
    os.makedirs(os.path.join(root, ".git"), exist_ok=True)
    write_text(root, ".gitignore", "node_modules/\n.env\n")


def fill_gate2(root: str) -> None:
    fill_dag(root)
    write_text(root, "DAG_RATIONALE.md",
               "## Edge: N1 → N2: the API reads tables that N1 creates.\n"
               "## Edge: N1 → N3: middleware stores sessions in N1's tables.\n" + FILLER * 2)
    fill_plan_document(root, "PRE_MORTEM.md", "workspace/PRE_MORTEM.md")
    fill_plan_document(root, "EXECUTION_PLAN.md", "workspace/EXECUTION_PLAN.md")
    fill_plan_document(root, "EXECUTION_PLAN_V2.md", "workspace/EXECUTION_PLAN_V2.md")


def fill_gate3(root: str) -> None:
    report = read_json(root, "enterprise_state/PM_AUDIT_REPORT.json")
    for step in ("AA1", "AA2", "AA3", "AA4", "AA5"):
        report[step].update({"result": "PASS", "evidence": f"{step} checked against the plan", "source": "SRC-001"})
    report["overall_verdict"] = "APPROVE"
    write_json(root, "enterprise_state/PM_AUDIT_REPORT.json", report)


OPENAPI = """openapi: 3.0.3
info:
  title: Todo API
  version: 1.0.0
paths:
  /todos:
    get:
      responses:
        '200':
          description: OK
"""


def fill_gate4(root: str) -> None:
    write_text(root, "openapi.yaml", OPENAPI)
    write_text(root, "DATA_CONTRACT.md", load_template_text("workspace/DATA_CONTRACT.md")
               + "\nTodo(id uuid, title text, done bool, owner uuid) stored in Postgres.\n")


def fill_ui_spec(root: str, library="shadcn/ui", components=("Button", "Card")) -> None:
    spec = read_json(root, "enterprise_state/UI_SPEC.json")
    spec["pages"] = [{"name": "Home", "components": list(components)}]
    spec["design_system"]["colors"]["primary"] = "#2255ff"
    spec["design_system"]["typography"]["font_family"] = "Inter"
    spec["component_library"] = library
    spec["responsive_breakpoints"] = ["sm", "md", "lg"]
    write_json(root, "enterprise_state/UI_SPEC.json", spec)


def make_fake_tool(directory: str, name: str, *, exit_code: int = 0, log_path: str = "", stdout: str = "") -> str:
    """Create an executable named ``name`` on any OS that logs argv and cwd as JSON lines."""
    os.makedirs(directory, exist_ok=True)
    script = os.path.join(directory, f"_{name}_impl.py")
    with open(script, "w", encoding="utf-8") as handle:
        handle.write(
            "import json, os, sys\n"
            f"log = {log_path!r}\n"
            "if log:\n"
            "    with open(log, 'a', encoding='utf-8') as out:\n"
            "        out.write(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd()}) + '\\n')\n"
            f"sys.stdout.write({stdout!r})\n"
            f"sys.exit({exit_code})\n"
        )
    if os.name == "nt":
        path = os.path.join(directory, f"{name}.cmd")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        path = os.path.join(directory, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        os.chmod(path, 0o755)
    return path


def read_log(path: str):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def git(root: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([GIT, *args], cwd=root, capture_output=True, text=True, timeout=60)


def init_git_repo(root: str) -> None:
    git(root, "init", "-q")
    git(root, "config", "user.name", "Sudarshan Test")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "commit.gpgsign", "false")


def run_cli(*args: str, cwd: str = REPO_ROOT, env=None, timeout: int = 60) -> subprocess.CompletedProcess:
    full_env = dict(os.environ)
    full_env["PYTHONDONTWRITEBYTECODE"] = "1"
    full_env["PYTHONIOENCODING"] = "utf-8"
    if env:
        full_env.update(env)
    return subprocess.run([sys.executable, *args], cwd=cwd, env=full_env, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=timeout)


class FakeHost:
    """In-memory HostHooks implementation for heartbeat and observer tests."""

    def __init__(self, agents=None, respawn_result=True, with_respawn=True):
        self.agents = list(agents or [])
        self.killed = []
        self.kill_all_calls = 0
        self.respawn_payloads = []
        self._respawn_result = respawn_result
        if not with_respawn:
            self.respawn_orchestrator = None  # attribute present but not callable

    def list_subagents(self):
        return [dict(agent) for agent in self.agents]

    def kill_subagent(self, agent_id):
        self.killed.append(agent_id)
        return True

    def kill_all_subagents(self):
        self.kill_all_calls += 1
        count = len(self.agents)
        self.agents = []
        return count

    def respawn_orchestrator(self, payload):  # noqa: F811 - replaced per instance when disabled
        self.respawn_payloads.append(payload)
        return self._respawn_result
