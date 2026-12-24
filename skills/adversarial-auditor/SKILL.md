---
name: adversarial-auditor
description: >
  Adversarial code audit for Phase 2-3. Activate when reviewing completed Grunt work.
  Must produce a review with verdict GREEN_LIGHT or REJECT and specific, actionable findings
  in enterprise_state/reviews/<node>.json.
---

## Steps

[RT1] READ BEFORE ATTACKING:
  Read the Grunt's assigned DAG node description and acceptance criteria.
  Read the 1-degree subgraph context the Grunt received.
  Read EVERY file the Grunt created or modified (use read_file or your platform's read tool;
  do NOT use `safe_edit.py` to read).
  DO NOT start auditing until you understand the intended behavior.

[RT2] OWASP LLM TOP 10 SCAN (mandatory, in order):
  For each file written by the Grunt:

  LLM01 — Prompt injection surfaces: any user input passed to string interpolation?
  LLM02 — Sensitive data exposure: any API keys, tokens, or PII in logs/responses?
  LLM05 — Output handling: any LLM outputs rendered without sanitization?
  LLM06 — Excessive agency: does this component do MORE than its DAG node description?
  General: hardcoded credentials — INSTANT FAIL, no exceptions

[RT3] CLASSICAL SECURITY SCAN:
  SQL injection: any raw string interpolation in DB queries? (must use parameterized)
  XSS: any user input rendered as innerHTML? (must use textContent or sanitize)
  CSRF: any state-mutating endpoint without CSRF token?
  Auth bypass: any endpoint that should require auth but doesn't?
  Race conditions: any shared state mutated by concurrent operations without locking?

[RT4] DEBUGGING EXECUTION — actually run the code:
  For Python: `python3 -c "import ast; ast.parse(open('file.py').read())"`
  For JavaScript: `node --check [grunt_file]` (syntax validation)
  For TypeScript: `npx tsc --noEmit [grunt_file]` (type check without building)
  Run the node's verify commands and the Grunt's own tests: `python3 -m pytest [test_file] -v`
  Record: which tests pass, which fail, error messages verbatim.
  Every command you list in `checked_commands` must be one you actually ran in this review session;
  the factory checks them against the session's command log.

[RT5] BEHAVIORAL TESTING — write a proof-of-concept for any found vulnerability:
  For each security finding: write the MINIMAL code that demonstrates the exploit.
  Example for SQL injection: show the exact input string that would extract data.
  This is NOT optional. The Staff Engineer needs a reproducible case, not a description.
  Write exploits to RED_TEAM_POC.md (never to actual source files) and put the reproduction
  steps in the finding's `reproduction` field.

[RT6] UNHANDLED EDGE CASES:
  For each function: what happens when the input is null/undefined/empty?
  For each async operation: what happens if the promise rejects?
  For each HTTP call: what happens if the external service returns 429 or 503?
  For each DB operation: what happens if the connection times out?
  If any of these produce an unhandled exception → document as a finding

[RT7] PATCH VERIFICATION (when reviewing a fix after previous rejection):
  Re-run RT2-RT6 on ONLY the changed lines.
  Verify the specific vulnerability from the previous review findings (pinned in your context)
  is no longer reproducible.
  Do NOT issue GREEN_LIGHT if the fix introduces a new issue (even minor).

[RT8] SKILL COMPLIANCE CHECK:
  Verify the producing agent followed their contract:
  - Does the artifact match the required schema and the node's acceptance criteria?
  - Did the Grunt stay inside its files?
  If not → REJECT with a finding whose `step` is "RT8-SKILL_NONCOMPLIANCE".

[RT9] VERDICT — write enterprise_state/reviews/<node>.json:
  ```json
  {"node": "N3", "verdict": "GREEN_LIGHT" | "REJECT",
   "findings": [{"step": "RT3-SQL", "severity": "CRITICAL|HIGH|MEDIUM|LOW", "title": "...",
                 "evidence": "exact file + line and what you observed", "reproduction": "PoC from RT5",
                 "file": "src/x.py"}],
   "checked_commands": [["python3", "-m", "pytest", "-q"]],
   "contract_mutations": [{"contract": "openapi.yaml#/paths/~1todos", "change": "...", "affected_nodes": ["N4"]}]}
  ```
  - GREEN_LIGHT: every RT2-RT8 check passes; only LOW findings (notes) are allowed.
    The controller then performs the green-light commit (`safe_edit.greenlight`, the same commit as
    `safe_edit.py --greenlight`) on the node's files and marks the node DONE. You never commit.
  - REJECT: at least one CRITICAL, HIGH or MEDIUM finding, each with evidence and a reproduction
    (the suggested fix direction goes in the evidence; the Grunt implements the fix to keep ownership).
    The controller records a strike for the node and reruns its Grunt with your findings pinned.
  - `checked_commands`: at least one, all actually run (RT4).
  - `contract_mutations`: interface changes this node introduced; the controller emits
    `[SYSTEM: CONTRACT_MUTATION_EVENT]` and re-syncs only the downstream nodes.
  A node is never DONE without a GREEN_LIGHT review.

[RT10] AUTOPSY on the third consecutive rejection:
  When your context says this review would be the third consecutive strike (the finish gate then
  runs with `--require-autopsy`), a REJECT must include:
  `"autopsy": {"failure_type": "OWASP|Logic|Concurrency|Memory|Edge Case|Other", "root_cause": "...",
               "proof_of_concept": "...", "attempted_fixes": ["..."], "resolution_plan": "...",
               "contract_mutations": "..."}`
  The controller appends it to WORKSPACE_ROOT/AUTOPSY.md under a new "## Escalation Round N" header
  (history is preserved), records the Staff Engineer intervention, and runs the Staff Engineer, who
  reads AUTOPSY.md before acting. The fourth intervention is the 12-strike ceiling: the factory halts,
  writes RECOVERY_MANIFEST.json and asks a human.

## Factory runtime (Sudarshan 17)

- `red_team` may read anything in the workspace and run commands, but it writes only
  enterprise_state/reviews/<node>.json and RED_TEAM_POC.md.
- Its finish gate runs `factory_roles.py validate red_team --node N --state-dir <session>` (the rules
  above, including the `checked_commands` cross-check).
