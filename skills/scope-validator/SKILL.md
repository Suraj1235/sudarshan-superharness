---
name: scope-validator
description: >
  Brutal scope reduction for Phase 0. Activate when the Orchestrator finishes
  research and before architecture begins. Produces SCOPE_MANIFEST.json (Phase 0)
  and, at the start of Phase 1, the adversarial PRE_MORTEM.md.
---

## Steps

[SV1] Parse the Super Prompt and list EVERY feature mentioned as a bullet point.
  Be exhaustive — include implicit features (e.g., "user dashboard" implies auth)

[SV2] Classify each feature:
  CORE:          Must ship for the product to be usable. No CORE = no product.
  NICE_TO_HAVE:  Adds value but product works without it.
  OUT_OF_SCOPE:  Not mentioned in the directive — you inferred it. Cut immediately.

[SV3] Estimate DAG node count for CORE features only:
  - 1 simple CRUD endpoint = 1 node
  - Auth system = 3 nodes (setup, middleware, session handling)
  - Frontend page = 1-2 nodes per page
  - DB + migrations = 2 nodes per model cluster
  Total estimate → node_count_estimate

[SV4] SCOPE VIOLENCE RULE: If node_count_estimate > 15, FORCE a cut:
  - Identify the 80/20 split: which CORE features provide >80% of value?
  - Move the remaining CORE features to a "V2 backlog" — they become NICE_TO_HAVE
  - This is not optional — no DAG > 15 nodes for an initial build

[SV5] Output enterprise_state/SCOPE_MANIFEST.json:
  `{ "core": ["..."], "nice_to_have": [], "v2_backlog": [], "node_count_estimate": N, "ui_required": true }`
  - `core` lists at least one feature (strings or objects).
  - `nice_to_have` and `v2_backlog` are lists.
  - `node_count_estimate` is an integer from 1 to 15 (`metadata.scope.max_nodes`, default 15).
    Gate 0 enforces the same range.
  - `ui_required` (optional, default true) is false only when the product has no user interface;
    the factory then skips the Creative Director, the Delta-Debate and Gate 4b.

[SV6] Write PRE_MORTEM.md — PM Node alone is authorized to write this.
  Timing: the factory runs this step in the first Phase 1 session (with the Gate 1 `.gitignore`),
  before the Orchestrator drafts the plan, so the pre-mortem is not anchored by it.
  This is the adversarial anti-anchoring document. Assume the build WILL fail.
  - List the Top 5 most likely failure modes (tech stack, integration, scope)
  - For each: probability, impact, and which node in the DAG would bear it
  - Flag scope creep traps: the 3 features the human will "definitely need"
  - Flag integration landmines: API contracts most likely to break during E2E
  Write to WORKSPACE_ROOT/PRE_MORTEM.md (not enterprise_state/), starting from its template, with at
  least 200 characters of new content (Gate 2 rejects an unchanged template).

## Factory runtime (Sudarshan 17)

- `pm_scope` (Phase 0) writes SCOPE_MANIFEST.json; its finish gate runs
  `factory_roles.py validate pm_scope`.
- `pm_foundation` (Phase 1, Gate 1) writes `.gitignore` and PRE_MORTEM.md. The `.gitignore` must ignore
  `.env` (Gate 1) and `.sudarshan/` (engine and factory state). The controller runs `git init` first;
  the finish gate runs Gate 1 and the pre-mortem check.
