#!/usr/bin/env python3
"""Deterministic validation for Sudarshan JIRA_DAG.json files.

Library use::

    from dag_validator import validate
    result = validate(dag)            # graph checks only
    result = validate(dag, strict=True)  # graph checks plus the Gate dag node schema
    if not result.ok:
        print(result.errors)

``validate`` never exits the interpreter; only the command-line entry point
does.  Supported DAG shapes:

* ``{"nodes": [{"id": "A", "dependencies": []}, ...]}`` (``tasks`` also works,
  and ``task_id`` / ``name`` are accepted as node ids);
* ``{"nodes": {"A": {"dependencies": []}, "B": ["A"]}}`` (mapping form, where a
  value is either a node object or a dependency list);
* a bare list of node objects, or a bare mapping without ``nodes``/``tasks``.

Dependencies are read from ``dependencies`` or ``depends_on``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

KNOWN_DEP_KEYS: Tuple[str, ...] = ("dependencies", "depends_on")
SUSPECT_DEP_KEYS: Tuple[str, ...] = (
    "requires",
    "blocked_by",
    "after",
    "needs",
    "prereqs",
    "blockers",
)
ID_KEYS: Tuple[str, ...] = ("id", "task_id", "name")
DEFAULT_DAG_PATH = os.path.join("enterprise_state", "JIRA_DAG.json")


@dataclass
class DagNode:
    """One normalized DAG node."""

    id: Any
    dependencies: List[Any]
    data: Dict[str, Any]
    dependency_key: Optional[str] = None


@dataclass
class DagValidation:
    """Result of :func:`validate`.  ``ok`` is True when ``errors`` is empty."""

    ok: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    node_ids: List[Any] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "node_ids": list(self.node_ids),
        }


def _is_valid_id(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return isinstance(value, int)


def _label(value: Any) -> str:
    return repr(value) if not isinstance(value, str) else f"'{value}'"


def _node_container(dag: Any) -> Any:
    if isinstance(dag, dict):
        if "nodes" in dag:
            return dag["nodes"]
        if "tasks" in dag:
            return dag["tasks"]
        return dag
    return dag


def _read_dependencies(
    node_id: Any, node: Dict[str, Any], errors: List[str], warnings: List[str]
) -> Tuple[List[Any], Optional[str]]:
    present = [key for key in KNOWN_DEP_KEYS if key in node]
    suspects = sorted(key for key in SUSPECT_DEP_KEYS if key in node)
    label = _label(node_id)

    if suspects and not present:
        errors.append(
            f"Node {label} uses unrecognized dependency key(s) {suspects}; "
            "use 'dependencies' (or 'depends_on')."
        )
    elif suspects:
        warnings.append(
            f"Node {label} has suspect key(s) {suspects} next to '{present[0]}'; "
            "only 'dependencies'/'depends_on' are scheduled."
        )

    if not present:
        return [], None

    if len(present) == 2 and node["dependencies"] != node["depends_on"]:
        errors.append(
            f"Node {label} has both 'dependencies' and 'depends_on' with different values."
        )
    elif len(present) == 2:
        warnings.append(f"Node {label} repeats its dependencies under both keys.")

    key = present[0]
    raw = node[key]
    if raw is None:
        errors.append(f"Node {label} has null '{key}'; use an empty list.")
        return [], key
    if isinstance(raw, str):
        errors.append(f"Node {label} has a string '{key}'; it must be a list of node ids.")
        return [], key
    if not isinstance(raw, list):
        errors.append(
            f"Node {label} has '{key}' of type {type(raw).__name__}; it must be a list."
        )
        return [], key

    deps: List[Any] = []
    seen = set()
    for item in raw:
        if not _is_valid_id(item):
            errors.append(f"Node {label} lists an invalid dependency {item!r}.")
            continue
        if item in seen:
            warnings.append(f"Node {label} lists dependency {_label(item)} more than once.")
            continue
        seen.add(item)
        deps.append(item)
    return deps, key


def normalize_nodes(dag: Any) -> Tuple[List[DagNode], List[str], List[str]]:
    """Return ``(nodes, errors, warnings)`` for any supported DAG shape."""
    errors: List[str] = []
    warnings: List[str] = []
    nodes: List[DagNode] = []
    container = _node_container(dag)

    if isinstance(container, list):
        for index, node in enumerate(container):
            if not isinstance(node, dict):
                errors.append(f"Node #{index} is not an object.")
                continue
            node_id = next((node[key] for key in ID_KEYS if key in node), None)
            if not _is_valid_id(node_id):
                errors.append(f"Node #{index} has no valid id (expected 'id').")
                continue
            deps, dep_key = _read_dependencies(node_id, node, errors, warnings)
            nodes.append(DagNode(node_id, deps, node, dep_key))
    elif isinstance(container, dict):
        for node_id, value in container.items():
            if not _is_valid_id(node_id):
                errors.append(f"Node key {node_id!r} is not a valid id.")
                continue
            if isinstance(value, dict):
                deps, dep_key = _read_dependencies(node_id, value, errors, warnings)
                nodes.append(DagNode(node_id, deps, value, dep_key))
            elif isinstance(value, list):
                deps, dep_key = _read_dependencies(
                    node_id, {"dependencies": value}, errors, warnings
                )
                nodes.append(DagNode(node_id, deps, {"dependencies": value}, dep_key))
            else:
                errors.append(
                    f"Node {_label(node_id)} must be an object or a dependency list, "
                    f"not {type(value).__name__}."
                )
    else:
        errors.append("Invalid DAG format: expected a list or mapping of nodes.")
    return nodes, errors, warnings


def find_cycle(graph: Dict[Any, List[Any]], order: Optional[Iterable[Any]] = None) -> Optional[List[Any]]:
    """Return one dependency cycle as ``[a, b, ..., a]`` or None (iterative DFS)."""
    white, gray, black = 0, 1, 2
    color = {node: white for node in graph}
    parent: Dict[Any, Any] = {}
    for start in order if order is not None else graph:
        if color.get(start) != white:
            continue
        color[start] = gray
        stack = [(start, iter(graph[start]))]
        while stack:
            node, neighbours = stack[-1]
            advanced = False
            for nxt in neighbours:
                state = color.get(nxt)
                if state is None or state == black:
                    continue
                if state == white:
                    color[nxt] = gray
                    parent[nxt] = node
                    stack.append((nxt, iter(graph[nxt])))
                    advanced = True
                    break
                path = [node]
                current = node
                while current != nxt:
                    current = parent[current]
                    path.append(current)
                path.reverse()
                path.append(nxt)
                return path
            if not advanced:
                color[node] = black
                stack.pop()
    return None


def _schema_errors(node: DagNode) -> List[str]:
    label = _label(node.id)
    data = node.data
    problems: List[str] = []
    title = data.get("title")
    description = data.get("description")
    if not (
        (isinstance(title, str) and title.strip())
        or (isinstance(description, str) and description.strip())
    ):
        problems.append(f"Node {label} needs a non-empty 'title' or 'description'.")
    if node.dependency_key is None:
        problems.append(f"Node {label} needs a 'dependencies' list (use [] for none).")
    acceptance = data.get("acceptance")
    if (
        not isinstance(acceptance, list)
        or not acceptance
        or not all(isinstance(item, str) and item.strip() for item in acceptance)
    ):
        problems.append(
            f"Node {label} needs 'acceptance': a non-empty list of non-empty strings."
        )
    return problems


def validate(dag: Any, *, strict: bool = False) -> DagValidation:
    """Validate a DAG object.  Never raises for malformed input and never exits.

    Errors: malformed nodes, missing or duplicate ids, null/string/non-list
    dependencies, unknown dependencies, dependency cycles, and (only with
    ``strict=True``) the Gate dag node schema: ``title`` or ``description``, a
    dependency list, and a non-empty ``acceptance`` list of strings.
    Warnings: suspect dependency keys such as ``requires`` next to a real
    dependency key, repeated dependencies.
    """
    nodes, errors, warnings = normalize_nodes(dag)
    graph: Dict[Any, List[Any]] = {}
    order: List[Any] = []
    for node in nodes:
        if node.id in graph:
            errors.append(f"Duplicate node id {_label(node.id)}.")
            continue
        graph[node.id] = node.dependencies
        order.append(node.id)

    for node_id in order:
        for dep in graph[node_id]:
            if dep not in graph:
                errors.append(
                    f"Dangling dependency: {_label(node_id)} depends on {_label(dep)}, "
                    "which does not exist."
                )

    cycle = find_cycle(graph, order)
    if cycle:
        shown = [str(item) for item in cycle]
        if len(shown) > 12:
            shown = shown[:6] + [f"... ({len(cycle) - 11} more) ..."] + shown[-5:]
        errors.append(
            "Cycle detected: " + " -> ".join(shown) + " (each node depends on the next)."
        )

    if strict:
        if not nodes and not errors:
            errors.append("DAG has no nodes.")
        for node in nodes:
            errors.extend(_schema_errors(node))

    return DagValidation(ok=not errors, errors=errors, warnings=warnings, node_ids=order)


def validate_dag(dag: Any) -> bool:
    """Legacy wrapper: print problems and ``sys.exit(1)`` on errors, else return True."""
    result = validate(dag)
    for warning in result.warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    if not result.ok:
        for error in result.errors:
            print(f"ERROR: {error}")
        sys.exit(1)
    return True


def load_dag_file(path: str) -> Any:
    """Read a DAG file strictly as UTF-8 JSON (raises OSError/ValueError)."""
    with open(path, "rb") as handle:
        raw = handle.read()
    return json.loads(raw.decode("utf-8"))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Validate a Sudarshan JIRA_DAG.json")
    parser.add_argument("dag_path", nargs="?", default=DEFAULT_DAG_PATH, help="Path to the DAG JSON file")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Also enforce the Gate dag node schema (title/description, dependencies, acceptance)",
    )
    parser.add_argument("--json", action="store_true", help="Print the result as JSON")
    args = parser.parse_args(argv)

    if not os.path.exists(args.dag_path):
        print(f"ERROR: DAG file {args.dag_path} not found.")
        return 1
    try:
        dag = load_dag_file(args.dag_path)
    except UnicodeDecodeError:
        print("ERROR: DAG file is not valid UTF-8.")
        return 1
    except json.JSONDecodeError:
        print("ERROR: Invalid JSON format in DAG.")
        return 1
    except OSError as error:
        print(f"ERROR: Could not read DAG: {error}")
        return 1

    result = validate(dag, strict=args.strict)
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, default=str))
        return 0 if result.ok else 1
    for warning in result.warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    if not result.ok:
        for error in result.errors:
            print(f"ERROR: {error}")
        return 1
    print("SUCCESS: DAG validated mathematically. No circular or dangling dependencies found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
