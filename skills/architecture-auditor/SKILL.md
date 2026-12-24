---
name: architecture-auditor
description: >
  Adversarial architecture audit for Phase 1 Gate 3. Activate when auditing
  the Orchestrator's EXECUTION_PLAN_V2.md and JIRA_DAG.json. Produces PM_AUDIT_REPORT.json.
  The same PM persona then locks the contracts for Gate 4.
---

## Steps

[AA1] DEPENDENCY HEALTH AUDIT:
  For every npm/pip/external package in the plan:
  - `node skills/os_search/search.js "{package}@{version} CVE vulnerability {year}"`
  - `node skills/os_search/search.js "{package} last commit date maintained"`
  FAIL if: any critical CVE unaddressed, or package has no commit in 90+ days

[AA2] SCALABILITY AUDIT against the 100k-user Pre-Mortem:
  - Identify any endpoint that queries without pagination
  - Identify any DB query that could produce N+1 (e.g., loop + findMany inside)
  - Identify any missing index on a foreign key or frequently-filtered column
  WARN if any found. FAIL if > 3 unfixed warnings.

[AA3] OWASP LLM + AGENT SECURITY AUDIT (from OWASP Top 10 2025):
  NOTE: In Phase 1, this audit targets the EXECUTION_PLAN_V2 and architecture documents,
  NOT source code (which doesn't exist yet). Verify the plan explicitly mandates env vars
  for all secrets. Code-level credential scanning is deferred to Red Team (RT2-RT3) in Phase 3.
  Check for these OWASP risks in the architecture plan:
  - LLM01 (Prompt Injection): Any user-controlled input passed to LLM without sanitization?
  - LLM02 (Sensitive Data): Any API keys or PII in logs, error messages, or response bodies?
  - LLM06 (Excessive Agency): Does any component have more permissions than its task requires?
  - General: Are auth tokens hardcoded anywhere in the plan? (instant FAIL)
  - General: Are environment variables used for ALL secrets? (must be YES to pass)

[AA4] CONTRACT COMPLETENESS AUDIT:
  At Gate 3 the contract is still the openapi.yaml scaffold (Gate 4 comes after this audit), so audit
  the planned endpoints in EXECUTION_PLAN_V2.md and the DAG against these rules, which the Gate 4
  contract must then satisfy:
  - Every endpoint must define: 200 response schema, 400 response schema, 500 response schema
  - List endpoints must have: limit, offset or cursor pagination parameters
  - POST endpoints must have: request body schema with required fields marked
  FAIL if any planned endpoint cannot meet these. For a frontend-only build, PASS with the evidence
  "no custom backend API".

[AA5] DEPLOYMENT REALITY AUDIT:
  Cross-reference plan against deployment_constraints[] in RESEARCH_MANIFEST.json
  Examples:
  - If deploying to Vercel: flag any use of fs.writeFile (forbidden — read-only filesystem)
  - If deploying to Vercel: flag any WebSocket server (not supported on serverless)
  - If deploying to Railway: check memory limits vs. expected RAM footprint
  FAIL if any constraint is violated in the architecture

[AA6] Output enterprise_state/PM_AUDIT_REPORT.json:
  Each step AA1-AA5: `{ "step": "...", "result": "PASS|WARN|FAIL", "evidence": "...", "source": "..." }`
  - `evidence` is required and non-empty for every step (Gate 3 rejects a step without it);
    `source` is a string naming the file, SRC id or url the evidence comes from.
  - `"overall_verdict"`: "APPROVE" when every step is PASS or WARN, "REJECT" when any step is FAIL
    (the two must agree).
  - A REJECT carries `"required_changes": ["..."]`, the concrete changes the Orchestrator must make.
  Rejections are recorded by the controller (`TaskWorkspace.record_pm_rejection`, the
  `--record-pm-rejection` ledger entry); do not edit STRIKE_LEDGER.json. After a REJECT the
  Orchestrator revises the DAG and EXECUTION_PLAN_V2.md, Gate 2 runs again, and you audit again.
  The third active rejection halts the factory for a human (HaaS, RECOVERY_MANIFEST.json).

[AA7] CONTRACT LOCK (Gate 4, after APPROVE; skipped for frontend-only builds):
  Write openapi.yaml (replace the scaffold) meeting the AA4 rules and the data contract:
  DATA_CONTRACT.md filled in, or schema.prisma when Prisma is the chosen stack.
  Gate 4 lints openapi.yaml with Spectral (`.spectral.yaml`, `@stoplight/spectral-cli@6`) and needs
  a data contract; it must exit 0.

## Factory runtime (Sudarshan 17)

- `pm_audit` writes PM_AUDIT_REPORT.json (web tools available for AA1); its finish gate runs
  `factory_roles.py validate pm_audit` (the AA6 rules above, and Gate 3 for an APPROVE).
- `pm_contracts` writes the contracts; its finish gate runs Gate 4.
- `node skills/os_search/search.js "q"` is the engine action `{"action":"search_web","query":"q"}`.
