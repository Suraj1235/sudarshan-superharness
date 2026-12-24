#!/usr/bin/env python3
"""DAG context trimming and parallel scheduling for Sudarshan.

Library use::

    from dag_subgraph import extract_subgraph, parallel_plan
    context = extract_subgraph(dag, "N3")   # 1-degree parents and children
    plan = parallel_plan(dag)               # execution waves

Command line::

    python3 dag_subgraph.py <dag_path> <node_id>
    python3 dag_subgraph.py --parallel [dag_path]

``--parallel`` exits 1 when any node cannot be scheduled (dependency cycle,
missing dependency, or a dependency on such a node).
"""

from __future__ import annotations

import copy
import json
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from dag_validator import DEFAULT_DAG_PATH, SUSPECT_DEP_KEYS, load_dag_file, normalize_nodes

KNOWN_DEP_KEYS = {"dependencies", "depends_on"}


class SubgraphError(ValueError):
    """Raised when a DAG is malformed or the requested node does not exist."""


@dataclass
class ParallelPlan:
    """Execution waves for a DAG.

    ``speedup`` is ``N / len(batches)`` where N is the number of scheduled
    nodes: the ideal speedup with equal task durations and unlimited workers.
    """

    batches: List[List[Any]]
    unscheduled: List[Any]
    max_parallelism: int
    speedup: float
    total_nodes: int = 0
    unscheduled_reasons: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_nodes": self.total_nodes,
            "parallel_batches": [list(batch) for batch in self.batches],
            "max_parallelism": self.max_parallelism,
            "estimated_speedup": round(self.speedup, 4),
            "unscheduled": list(self.unscheduled),
            "unscheduled_reasons": dict(self.unscheduled_reasons),
        }


def _sort_key(value: Any):
    return (isinstance(value, str), value)


def parallel_plan(dag: Any) -> ParallelPlan:
    """Group nodes into dependency levels (Kahn's algorithm, sorted per batch)."""
    nodes, _errors, _warnings = normalize_nodes(dag)
    deps: Dict[Any, List[Any]] = {}
    for node in nodes:
        if node.id not in deps:
            deps[node.id] = list(node.dependencies)

    reasons: Dict[Any, str] = {}
    dependents: Dict[Any, List[Any]] = {node_id: [] for node_id in deps}
    remaining: Dict[Any, int] = {}
    for node_id, node_deps in deps.items():
        missing = [dep for dep in node_deps if dep not in deps]
        if missing:
            reasons[node_id] = "missing dependency " + ", ".join(str(dep) for dep in missing)
        remaining[node_id] = len(node_deps)
        for dep in node_deps:
            if dep in dependents:
                dependents[dep].append(node_id)

    batches: List[List[Any]] = []
    ready = sorted((n for n, count in remaining.items() if count == 0), key=_sort_key)
    scheduled = set()
    while ready:
        batches.append(ready)
        scheduled.update(ready)
        next_ready = []
        for done in ready:
            for child in dependents[done]:
                remaining[child] -= 1
                if remaining[child] == 0:
                    next_ready.append(child)
        ready = sorted(next_ready, key=_sort_key)

    unscheduled = sorted((n for n in deps if n not in scheduled), key=_sort_key)
    for node_id in unscheduled:
        if node_id in reasons:
            continue
        blocked_by = [dep for dep in deps[node_id] if dep not in scheduled]
        if any(dep in reasons and reasons[dep].startswith("missing") for dep in blocked_by):
            reasons[node_id] = "depends on unscheduled " + ", ".join(str(d) for d in blocked_by)
        else:
            reasons[node_id] = "dependency cycle (or depends on one): " + ", ".join(
                str(d) for d in blocked_by
            )

    scheduled_count = sum(len(batch) for batch in batches)
    return ParallelPlan(
        batches=batches,
        unscheduled=unscheduled,
        max_parallelism=max((len(batch) for batch in batches), default=0),
        speedup=(scheduled_count / len(batches)) if batches else 0.0,
        total_nodes=scheduled_count,
        unscheduled_reasons={str(node_id): reasons[node_id] for node_id in unscheduled},
    )


def find_parallelizable_nodes(dag: Any) -> List[List[Any]]:
    """Legacy helper: the batches of :func:`parallel_plan`."""
    return parallel_plan(dag).batches


def extract_subgraph(dag: Any, node_id: Any) -> Dict[str, Any]:
    """Return the target node with its 1-degree dependencies and dependents.

    Raises :class:`SubgraphError` for a malformed DAG or an unknown node.
    """
    nodes, errors, _warnings = normalize_nodes(dag)
    if not nodes and errors:
        raise SubgraphError(errors[0])

    node_dict: Dict[Any, Dict[str, Any]] = {}
    node_deps: Dict[Any, List[Any]] = {}
    for node in nodes:
        if node.id in node_dict:
            continue
        data = copy.deepcopy(node.data)
        data.setdefault("id", node.id)
        node_dict[node.id] = data
        node_deps[node.id] = node.dependencies

    if node_id not in node_dict:
        raise SubgraphError(f"Target node '{node_id}' not found in DAG.")

    warnings: List[str] = []
    for n_id, data in node_dict.items():
        if not any(key in data for key in KNOWN_DEP_KEYS):
            suspects = sorted(key for key in SUSPECT_DEP_KEYS if key in data)
            if suspects:
                warnings.append(
                    f"Node '{n_id}' uses unrecognized dependency key(s) {suspects}. "
                    "Expected 'dependencies' or 'depends_on'. Missing context may result."
                )

    parents = [node_dict[dep] for dep in node_deps[node_id] if dep in node_dict]
    children = [node_dict[n_id] for n_id, deps in node_deps.items() if node_id in deps]
    return {
        "target_node": node_dict[node_id],
        "dependencies_1_degree": parents,
        "dependents_1_degree": children,
        "warnings": warnings,
    }


def _load(path: str) -> Any:
    if not os.path.exists(path):
        raise SubgraphError(f"DAG file {path} not found.")
    try:
        return load_dag_file(path)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SubgraphError("Invalid JSON format in DAG.") from error
    except OSError as error:
        raise SubgraphError(f"Could not read DAG: {error}") from error


def get_parallel_info(dag_path: str) -> int:
    """Print the parallel plan as JSON; return 1 when nodes are unscheduled."""
    try:
        dag = _load(dag_path)
    except SubgraphError as error:
        print(f"ERROR: {error}")
        return 1
    plan = parallel_plan(dag)
    print(json.dumps(plan.to_dict(), indent=2, default=str))
    if plan.unscheduled:
        print(
            f"ERROR: {len(plan.unscheduled)} node(s) cannot be scheduled: "
            + ", ".join(str(n) for n in plan.unscheduled),
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--parallel":
        return get_parallel_info(args[1] if len(args) >= 2 else DEFAULT_DAG_PATH)

    if len(args) < 2 or args[0] in {"-h", "--help"}:
        print("Usage: python3 dag_subgraph.py <path_to_dag> <target_node_id>")
        print("       python3 dag_subgraph.py --parallel [dag_path]")
        return 0 if args[:1] in (["-h"], ["--help"]) else 1

    try:
        subgraph = extract_subgraph(_load(args[0]), args[1])
    except SubgraphError as error:
        print(f"ERROR: {error}")
        return 1
    for warning in subgraph["warnings"]:
        print(f"WARNING: {warning}", file=sys.stderr)
    print(json.dumps(subgraph, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
