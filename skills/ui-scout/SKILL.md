---
name: ui-scout
description: >
  Evidence-based UI/UX design research and structured Delta-Debate for Phase 1.
  Activate when the Creative Director begins Phase 1 design work.
  Produces UI_SPEC.json through a 5-round adversarial debate with the PM Node.
  Delta-Debate produces: DELTA_CRITIQUE_<N>.json (PM), UI_SPEC_V<N>.json and DELTA_RESPONSE_<N>.json
  (Creative Director), and DELTA_RULING.json (PM).
---

## Part A: Design Research (Before the Debate)

[US1] PRECEDENT RESEARCH — find 3 production applications with similar UX goals:
  Query pattern: `"{app_type} {industry} best UI design examples 2025"`
  Example for a SaaS dashboard: "SaaS analytics dashboard UI design Dribbble 2025"
  CRITICAL STEP: Synthesize the **Aesthetic Vector**:
  - Analyze the 3 precedents and generate an Aesthetic Vector (e.g., `["Data-Dense", "Monochrome", "High-Contrast"]` for Enterprise, or `["Airy", "Playful", "Rounded"]` for Consumer).
  - IF the User provided explicit UI instructions or references in the Super Prompt directive, you MUST prioritize their vision over the precedents when creating the Aesthetic Vector.
  → Write UI_REFERENCES.json with annotated findings and the synthesized Aesthetic Vector:
    `{"precedents": [{"name": "...", "url": "https://..." or "notes": "..."}, ... 3 named entries],
      "aesthetic_vector": ["Data-Dense", "Monochrome"]}`

[US2] TREND VALIDATION — verify the reference aesthetic is current:
  For each major UI choice from precedents:
  - `node skills/os_search/search.js "{framework} best component library bundle size 2025"`
  - Evaluate: bundle size, weekly npm downloads, TypeScript support, accessibility score
  Selection criteria (in order of priority):
    1. Actively maintained (last release < 60 days)
    2. TypeScript-first
    3. WCAG AA accessible out of the box
    4. Bundle size < 50KB gzipped for core
  Shortlist: Evaluate `shadcn/ui`, `Radix UI`, `Mantine`, `Chakra UI v3`, `HeroUI`. Select the ONE that BEST aligns with your Aesthetic Vector.
  Gate 4b knows the components of `shadcn/ui`, `chakra-ui`, `mantine` and `radix-ui` (any case and
  common aliases). For any other library (HeroUI, ...) write
  `"component_library": {"name": "HeroUI", "components": ["Button", "Card", ...]}` so every
  page component can be checked.

[US3] ANIMATION STRATEGY — define interaction language:
  Evaluate framer-motion vs. GSAP vs. CSS transitions based on complexity:
  - Simple hover/fade: CSS transitions (zero bundle cost)
  - Page transitions, component reveals: framer-motion (~45KB)
  - Complex sequences, scroll-driven: GSAP (~100KB, worth it for premium feel)
  Decision → animation_library in UI_SPEC_DRAFT.json

[US4] DESIGN SYSTEM CONSTRUCTION — build the token set:
  COLOR SYSTEM:
  - Choose a primary hue and build a full scale (50→950) using HSL
  - Choose semantic roles: primary, secondary, destructive, muted, background, surface, border
  - Verify 4.5:1 contrast ratio for text on background (WCAG AA)
  - Dark mode variant required: documented as CSS custom properties

  TYPOGRAPHY SYSTEM:
  - Font pair: Display font (headers) + Body font (paragraph text)
  - Query: `node skills/os_search/search.js "best Google Fonts pairing {aesthetic_vector} 2025"`
  - Define scale dynamically based on the Aesthetic Vector (e.g., dense vectors require smaller baselines like 12px, airy vectors allow 16px+ baselines).

  SPACING SYSTEM:
  - Base unit: 4px or 8px (never mix)
  - Multiply the base unit dynamically based on the Aesthetic Vector to generate restrictive (data-dense) or expansive (airy) scales.

  COMPONENT STATES:
  For EVERY interactive component: define default, hover, focus, active, disabled, error states.

[US5] COMPONENT INVENTORY — list every distinct component needed:
  Walk through each page in SCOPE_MANIFEST.json:
  For each page → list all visual elements → group into reusable components
  For each component: name, which pages use it, props/variants, interactive states
  Classify as: LIBRARY (from component_library), CUSTOM (need to build)
  MINIMIZE custom components — each custom = 1 DAG node for the Frontend Squad

[US6] MOTION DESIGN SPECIFICATION — define the interaction grammar:
  - Page entry: fade-in + slide-up 20px, 300ms ease-out
  - List item stagger: 50ms delay between items, max 5 items animated
  - Button press: scale(0.97), 100ms
  - Modal enter: scale(0.95)→scale(1), opacity 0→1, 200ms
  - Success state: checkmark draw animation, 400ms
  Document these as animation_tokens in UI_SPEC_DRAFT.json

## Part B: Delta-Debate Protocol (at most 5 rounds with the PM Node)

> Files never collide: in round N the Creative Director writes only the spec of the round
> (UI_SPEC_DRAFT.json in round 1, UI_SPEC_V<N>.json later) and, from round 2, DELTA_RESPONSE_<N>.json;
> the PM Node writes only DELTA_CRITIQUE_<N>.json and, when the debate ends, DELTA_RULING.json.
> SHORT-CIRCUIT: an accepting PM verdict in any round ends the debate.

### ROUND 1 (Creative Director opens)

[US7] Output UI_SPEC_DRAFT.json, the opening proposal, following the schema of
  enterprise_state/UI_SPEC.json: `pages` ([{"name", "components": [...]}], non-empty),
  `design_system.colors.primary`, `design_system.typography.font_family`, `component_library`,
  `custom_components`, `responsive_breakpoints` (non-empty), animation tokens and accessibility.
  Every page component must exist in the library (or its declared `components`) or in
  `custom_components`. Do not write a critique file; the PM answers in DELTA_CRITIQUE_1.json.

### PM Node critique (every round)

[US8] PM Node reads the round's spec and writes DELTA_CRITIQUE_<N>.json:
  `{ "round": N, "role": "pm_node",
     "verdict": "ACCEPT" | "ACCEPT_WITH_MODS" | "ACCEPT_WITH_REVISIONS" | "REVISIONS_REQUIRED" | "REJECT",
     "issues": [{ "section": "...", "finding": "...", "severity": "BLOCKER|MAJOR|MINOR" }],
     "binding_modifications": [{ "section": "...", "required_change": "..." }] }`
  - ACCEPT, ACCEPT_WITH_MODS and ACCEPT_WITH_REVISIONS allow no BLOCKER issue; the two
    "with" variants need binding_modifications (implementers must apply them).
  - REVISIONS_REQUIRED and REJECT need at least one BLOCKER or MAJOR issue and start the next round.

### ROUNDS 2–5 (Creative Director revises)

[US9] Read DELTA_CRITIQUE_<N-1>.json. Address every BLOCKER and MAJOR finding in UI_SPEC_V<N>.json,
  then write DELTA_RESPONSE_<N>.json:
  `{ "round": N, "role": "creative_director", "verdict": "REVISIONS_ADDRESSED",
     "changes": [{ "original_issue": "...", "how_addressed": "..." }] }` (one change per BLOCKER/MAJOR issue).
- [US10] Round 3: UI_SPEC_V3.json, DELTA_RESPONSE_3.json, PM critique DELTA_CRITIQUE_3.json
- [US11] Round 4: UI_SPEC_V4.json, DELTA_RESPONSE_4.json, PM critique DELTA_CRITIQUE_4.json
- [US12] Round 5: UI_SPEC_V5.json, DELTA_RESPONSE_5.json, PM critique DELTA_CRITIQUE_5.json

If the PM still does not accept in round 5, the PM writes DELTA_RULING.json with
verdict "ESCALATE_TO_ORCHESTRATOR" and an escalation_note.

### DELTA_RULING (Final)

[US13] PM Node issues DELTA_RULING.json only when accepting (any round) or after round 5:
  `{ "verdict": "ACCEPT" | "ACCEPT_WITH_MODS" | "ACCEPT_WITH_REVISIONS" | "ESCALATE_TO_ORCHESTRATOR",
     "final_spec_file": "UI_SPEC_DRAFT.json" | "UI_SPEC_V2.json" | ... | "UI_SPEC_V5.json",
     "debate_rounds_completed": N,
     "binding_modifications": [{ "section": "...", "required_change": "..." }],
     "escalation_note": "..." }`
  - The ruling's verdict equals the accepting critique verdict; `final_spec_file` is the spec of
    the round (UI_SPEC_DRAFT.json in round 1); `debate_rounds_completed` is the round number.
  - Gate 4b accepts ACCEPT, ACCEPT_WITH_MODS and ACCEPT_WITH_REVISIONS. ESCALATE_TO_ORCHESTRATOR is
    settled by the Chief Orchestrator: the factory controller locks the latest spec and rewrites the
    ruling as ACCEPT_WITH_REVISIONS with every outstanding BLOCKER/MAJOR issue as a binding
    modification (the PM's ruling is kept under `escalated_ruling`).

[US14] The final spec becomes enterprise_state/UI_SPEC.json:
  The factory controller copies `final_spec_file` there and runs Gate 4b
  (`taskmanager.py --check-gate ui-spec`). A Gate 4b failure before round 5 starts another round with
  the failures pinned for the Creative Director.

## Factory runtime (Sudarshan 17)

- `creative_director` (web tools available) writes the round's proposal; its finish gate runs
  `factory_roles.py validate creative_director --round N` (the US1, US7 and US9 rules and the Gate 4b
  schema checks on the round's spec).
- `pm_delta` writes the critique and ruling; its finish gate runs `validate pm_delta --round N`.
- Binding modifications are pinned into the context of every Grunt that builds a UI node.
- When SCOPE_MANIFEST.json says `"ui_required": false`, the debate and Gate 4b are skipped.
