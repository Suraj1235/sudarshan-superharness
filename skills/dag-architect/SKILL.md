---
name: dag-architect
description: >
  Mathematically sound DAG construction for Phase 1. Activate when building
  the JIRA_DAG.json. Produces JIRA_DAG.json (enterprise_state/), DAG_RATIONALE.md
  and EXECUTION_PLAN.md (workspace root); EXECUTION_PLAN_V2.md after the pre-mortem.
---

## Steps

[DA1] Start from SCOPE_MANIFEST.json → CORE features only.
  Each feature → expand into atomic tasks.
  ATOMICITY RULE: Each node = completable by one Grunt in a single session.
  If a task requires > 3 files to be created or > 200 lines of new code → split it.
  At most `metadata.scope.max_nodes` nodes (default 15, the same limit as SV4).

[DA2] For dependencies, apply the STRICT DEFINITION:
  "Node B depends on Node A" = B literally CANNOT START without A's output files existing.
  NOT: "B is logically related to A" — this is false dependency (costs parallelism).
  NOT: "We should do A before B for safety" — this is caution, not dependency.

[DA3] PARALLELISM CHECK: For every pair of nodes (A, B) that share no dependency:
  Ask: "Can a Grunt start B today while another Grunt works on A?"
  If yes → they should be parallel. Forced sequencing = token waste.
  Nodes whose `files` overlap never run at the same time, so give parallel nodes disjoint files.

[DA4] TOKEN COST ESTIMATION:
  For each node, estimate: input context (subgraph tokens) + expected output tokens.
  Flag any node where input_tokens > 40,000 as "OVERSIZED — needs sub-splitting."
  Oversized nodes cause context overflow when Grunts receive their subgraph.

[DA5] Validate AFTER DA6 has written the file, BEFORE presenting to the PM:
  `python3 dag_validator.py --strict enterprise_state/JIRA_DAG.json`
  `--strict` adds the Gate dag node schema (title or description, a dependencies list,
  a non-empty acceptance list) to the graph checks (cycles, dangling or duplicate ids,
  null or string dependencies, suspect keys such as `requires`).
  If anything fails → fix it. The PM should never see a broken DAG.

[DA6] Write enterprise_state/JIRA_DAG.json (replace the template completely):
  ```json
  {"nodes": [{"id": "N1", "title": "...", "description": "...", "squad": "backend",
              "status": "PENDING", "priority": "P1", "dependencies": [], "assigned_to": null,
              "acceptance": ["testable criterion", "..."],
              "files": ["src/module.py", "tests/test_module.py"],
              "verify": [["python3", "-m", "unittest", "tests.test_module"]],
              "kind": "code"}],
   "metadata": {"project": "...", "total_nodes": 1}}
  ```
  - `id`: unique, matching `[A-Za-z0-9][A-Za-z0-9_.-]*` (it names review files and workers).
  - `title` or `description`: at least one is non-empty.
  - `dependencies`: always present, a list of node ids (use `[]` for none). `depends_on` is
    accepted by the validator but `dependencies` is the canonical key.
  - `acceptance`: a non-empty list of non-empty strings; reviewers check every item.
  - `files`: the paths or globs the node exclusively owns (POSIX, relative, no `..`). They
    become the Grunt's only writable paths. They may never cover factory state or gate
    artifacts: `enterprise_state/`, `isolated_tasks/`, `RESEARCH_CACHE/`, `evidence/`,
    `.gitignore`, `STRICT_CONSTRAINTS.json`, the plans, `DAG_RATIONALE.md`, `AUTOPSY.md`,
    `COMPLETION_REPORT.md`, `RED_TEAM_POC.md`, the Delta-Debate files, `openapi.yaml`,
    `DATA_CONTRACT.md` or `schema.prisma` (contracts are locked in Phase 1).
  - `verify`: argument arrays (never shell strings) using allowlisted executables
    (python, python3, node, npm, npx, pytest, go, cargo, ...); required for `kind: "code"`.
    They are the node's finish gate and must run real tests.
  - `kind`: `"code"` (default) or `"data"`. Data nodes list literal `.json`/`.jsonl` files whose
    records carry `"name"` and `"sources": [{"url": "..."}]`; every record must cite a page
    the Grunt fetched, and its name must appear in that page (evidence gate).
  - `squad`: backend, frontend, integration, devops or data.

[DA7] Write DAG_RATIONALE.md (workspace root):
  For each dependency edge, one line explaining WHY it's a true dependency.
  Format: `## Edge: [Node A] -> [Node B]: [one-sentence justification]`
  Mention every node (a node without edges gets its own line). Gate 2 checks that every node
  is mentioned; the factory validator also requires one line per edge naming both ids.

[DA8] Scaffold openapi.yaml if backend exists:
  If any node has squad=backend, ensure WORKSPACE_ROOT/openapi.yaml exists
  (created as a scaffold by taskmanager.py --init).
  PM Node fills in the paths and schemas during Gate 4 (unless the build is frontend-only).

[DA9] After the PM's PRE_MORTEM.md: self-patch EXECUTION_PLAN.md into EXECUTION_PLAN_V2.md,
  mapping every pre-mortem risk to the mitigation applied. Gate 2 requires DAG nodes,
  DAG_RATIONALE.md, PRE_MORTEM.md (above 2 nodes), EXECUTION_PLAN.md and EXECUTION_PLAN_V2.md,
  each with at least 200 characters of new content beyond its template.
  After a PM rejection (Gate 3), revise JIRA_DAG.json, DAG_RATIONALE.md and EXECUTION_PLAN_V2.md
  to address every FAIL step and `required_changes` item of PM_AUDIT_REPORT.json.

## Factory runtime (Sudarshan 17)

- Sessions: `orchestrator_dag` writes JIRA_DAG.json, DAG_RATIONALE.md and EXECUTION_PLAN.md;
  `orchestrator_plan_v2` writes EXECUTION_PLAN_V2.md (and, in revision mode, may also edit the
  DAG, rationale and plan).
- The finish gate runs `factory_roles.py validate orchestrator_dag` (strict DAG, the node fields
  above, the rationale and plan checks, Gate dag) or `validate orchestrator_plan_v2` (Gate 2).
- The controller runs Gate 2 and Gate dag, extracts each Grunt's 1-degree subgraph with
  `dag_subgraph.extract_subgraph`, and schedules waves from `dag_subgraph.parallel_plan`.
