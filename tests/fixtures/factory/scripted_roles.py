"""Scripted model for the factory end-to-end tests (no real provider, no network).

The model reads the ``FACTORY SESSION`` header of the role prompt (role,
task_id, attempt, relay, round, review_round) and the engine's durable state
snapshot (plan, workspace listing, recent events), then returns the first
action of the role's script that has not happened yet. Scripts are idempotent:
a resumed or relaunched session continues where the last one stopped.

The test project is ``citykit``: N1 a haversine module with tests, N3 a data
node whose records are fetched from a local page, N2 a nearest-city module
that depends on both.
"""

from __future__ import annotations

import json
import os
from typing import Dict, List, Mapping, Optional, Sequence, Tuple


class ScriptError(RuntimeError):
    """The script cannot continue (raised so the session fails loudly)."""


def parse_request(messages: Sequence[Mapping[str, str]]) -> Tuple[str, Dict[str, object]]:
    system = str(messages[0].get("content") or "") if messages else ""
    user = str(messages[-1].get("content") or "") if messages else ""
    snapshot: Dict[str, object] = {}
    if user.startswith("CURRENT DURABLE BUILD STATE"):
        try:
            snapshot = json.loads(user.split("\n", 1)[1])
        except (IndexError, ValueError):
            snapshot = {}
    return system, snapshot


def session_header(system: str) -> Dict[str, str]:
    header: Dict[str, str] = {}
    lines = system.splitlines()
    try:
        start = lines.index("FACTORY SESSION")
    except ValueError:
        return header
    for line in lines[start + 1:]:
        if not line.strip():
            break
        key, _, value = line.partition(":")
        header[key.strip()] = value.strip()
    return header


def pinned_section(system: str, title: str) -> str:
    marker = f"## {title}\n"
    start = system.find(marker)
    if start < 0:
        return ""
    body = system[start + len(marker):]
    end = body.find("\n## ")
    return body if end < 0 else body[:end]


FILLER = (
    "The decision is recorded with its reason, the owner of the risk, and the check that proves the "
    "mitigation in continuous integration. Every claim here is tied to a test or a measured limit. "
)


def _plan(*names: str) -> Dict[str, object]:
    return {"action": "set_plan", "tasks": [{"id": f"T{i + 1}", "description": name, "status": "done",
                                             "depends_on": []} for i, name in enumerate(names)]}


def _write(path: str, content: str) -> Dict[str, object]:
    return {"action": "write_file", "path": path, "content": content}


def _json_write(path: str, value: object) -> Dict[str, object]:
    return _write(path, json.dumps(value, indent=2) + "\n")


DISTANCE_V1 = '''"""Great-circle distance."""

import math

EARTH_RADIUS_KM = 6371.0088


def haversine_km(lat1, lon1, lat2, lon2):
    """Distance in kilometres between two latitude/longitude points."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))
'''

DISTANCE_V2 = '''"""Great-circle distance with input validation."""

import math

EARTH_RADIUS_KM = 6371.0088


def _number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise TypeError(f"{name} must be a finite number")
    return float(value)


def haversine_km(lat1, lon1, lat2, lon2):
    """Distance in kilometres between two latitude/longitude points."""
    lat1, lon1 = _number(lat1, "lat1"), _number(lon1, "lon1")
    lat2, lon2 = _number(lat2, "lat2"), _number(lon2, "lon2")
    if not (-90 <= lat1 <= 90 and -90 <= lat2 <= 90):
        raise ValueError("latitude must be between -90 and 90")
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))
'''

TEST_DISTANCE = '''import unittest

from citykit.distance import haversine_km


class HaversineTests(unittest.TestCase):
    def test_lisbon_porto(self):
        self.assertAlmostEqual(haversine_km(38.72, -9.14, 41.15, -8.61), 274.0, delta=5.0)

    def test_same_point_is_zero(self):
        self.assertEqual(haversine_km(10.0, 20.0, 10.0, 20.0), 0.0)


if __name__ == "__main__":
    unittest.main()
'''

NEAREST = '''"""Nearest city from the curated dataset."""

import json
import os

from citykit.distance import haversine_km

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "cities.json")


def load_cities(path=DATA):
    with open(path, "r", encoding="utf-8") as handle:
        records = json.load(handle)
    return [record for record in records if isinstance(record, dict) and record.get("name")]


def nearest_city(lat, lon, path=DATA):
    """Name of the dataset city closest to the point."""
    cities = load_cities(path)
    if not cities:
        raise ValueError("the city dataset is empty")
    return min(cities, key=lambda c: haversine_km(lat, lon, c["lat"], c["lon"]))["name"]
'''

TEST_NEAREST = '''import unittest

from citykit.nearest import load_cities, nearest_city


class NearestTests(unittest.TestCase):
    def test_lisbon_is_nearest_to_belem(self):
        self.assertEqual(nearest_city(38.69, -9.21), "Lisbon")

    def test_dataset_has_three_cities(self):
        self.assertEqual(len(load_cities()), 3)


if __name__ == "__main__":
    unittest.main()
'''

CITIES = [("Lisbon", 38.72, -9.14), ("Porto", 41.15, -8.61), ("Madrid", 40.42, -3.70)]


def cities_page() -> str:
    rows = "".join(f"<tr><td>{name}</td><td>{lat}</td><td>{lon}</td></tr>" for name, lat, lon in CITIES)
    return (f"<html><head><title>Iberian cities</title></head><body><h1>Iberian cities</h1>"
            f"<table><tr><th>City</th><th>Lat</th><th>Lon</th></tr>{rows}</table></body></html>")


def ui_spec(revised: bool) -> Dict[str, object]:
    return {
        "schema_version": "1.0",
        "pages": [{"name": "Nearest City", "components": ["Card", "Input", "Button"] + (["Alert"] if revised else [])}],
        "design_system": {
            "aesthetic_vector": ["Data-Dense", "High-Contrast"],
            "colors": {"primary": "#1f4fd1", "secondary": "#0f766e", "background": "#ffffff", "surface": "#f6f7f9",
                       "destructive": "#b91c1c", "muted": "#6b7280", "border": "#d1d5db"},
            "typography": {"font_family": "Inter", "display_font": "Inter", "body_font": "Inter", "scale": [12, 14, 16, 20]},
            "spacing_unit": "4px", "border_radius": "6px", "shadow_system": "subtle",
        },
        "component_library": "shadcn/ui",
        "custom_components": [],
        "animation_library": "css",
        "animation_tokens": [],
        "responsive_breakpoints": ["sm", "md", "lg"],
        "accessibility": {"wcag_level": "AA", "focus_visible": True},
    }


class Scenario:
    """Deterministic role scripts. ``config`` keys:

    ``python`` (interpreter for verify commands), ``origin`` (local HTTP
    server), ``env_key`` (an env manifest key left unprovided, or None),
    ``pm_rejections`` (audit rounds that REJECT), ``reviews`` ({node: [verdicts
    by review round]}), ``relay_node`` (node whose first build dawdles until
    MAX_STEPS), ``dawdle_steps``, ``debate_rounds`` (1 or 2), ``ui_required``,
    ``services`` (write docker-compose.prod.yml), ``log`` (optional debug file).
    """

    def __init__(self, config: Mapping[str, object]) -> None:
        self.config = dict(config)
        self.python = str(self.config.get("python") or "python3")
        self.origin = str(self.config.get("origin") or "http://127.0.0.1:9")

    # -- entry point -----------------------------------------------------------------
    def respond(self, messages: Sequence[Mapping[str, str]]) -> str:
        system, snapshot = parse_request(messages)
        header = session_header(system)
        role = header.get("role", "")
        if role == "judge_probe":
            return json.dumps({"sources_consulted": 10, "ambiguities_remaining": [], "coverage_gaps": [],
                               "verdict": "LOCK_PHASE_0"})
        script = getattr(self, "_" + role, None)
        if script is None:
            raise ScriptError(f"no script for role {role!r}")
        actions = script(header, snapshot, system)
        action = self._next(actions, snapshot, header)
        self._log(header, snapshot, action)
        return json.dumps(action)

    def _log(self, header: Mapping[str, str], snapshot: Mapping[str, object], action: Mapping[str, object]) -> None:
        path = self.config.get("log")
        if not path:
            return
        with open(str(path), "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"role": header.get("role"), "task": header.get("task_id"),
                                     "agent": header.get("agent_id"), "step": snapshot.get("step"),
                                     "action": action.get("action"), "path": action.get("path")}) + "\n")

    # -- script engine -------------------------------------------------------------------
    @staticmethod
    def _events(snapshot: Mapping[str, object]) -> List[Dict[str, object]]:
        events = snapshot.get("recent_events")
        return [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []

    def _done(self, action: Mapping[str, object], snapshot: Mapping[str, object]) -> bool:
        name = action["action"]
        if name == "set_plan":
            return bool(snapshot.get("plan"))
        if name == "remember":
            return any(n.get("note") == action["note"] for n in snapshot.get("notes") or [] if isinstance(n, dict))
        key_fields = {"write_file": "path", "fetch_url": "url", "search_web": "query", "run_command": "argv",
                      "list_files": "path", "read_file": "path"}
        field = key_fields.get(str(name))
        if field is None:
            return False
        marker = action.get("marker")
        for event in self._events(snapshot):
            done = event.get("action") if isinstance(event.get("action"), dict) else {}
            observation = event.get("observation") if isinstance(event.get("observation"), dict) else {}
            if done.get("action") == name and done.get(field) == action[field] and observation.get("ok"):
                if marker is None or done.get("marker") == marker:
                    return True
        return False

    def _next(self, actions: List[Dict[str, object]], snapshot: Mapping[str, object],
              header: Mapping[str, str]) -> Dict[str, object]:
        for action in actions:
            if action["action"] == "finish" or not self._done(action, snapshot):
                failures = [e for e in self._events(snapshot) if isinstance(e.get("action"), dict)
                            and e["action"].get("action") == action["action"]
                            and not (e.get("observation") or {}).get("ok")
                            and all(e["action"].get(k) == action.get(k) for k in ("path", "url", "query", "argv"))]
                if len(failures) >= 2:
                    observation = failures[-1].get("observation") or {}
                    detail = f"{observation.get('error')} {json.dumps(observation.get('result'), default=str)}"
                    raise ScriptError(f"{header.get('role')} {header.get('task_id')}: {action['action']} failed twice: "
                                      f"{detail[:3000]}")
                return dict(action)
        return {"action": "finish", "summary": "done"}

    def _finish(self, text: str) -> Dict[str, object]:
        return {"action": "finish", "summary": text}

    # -- Phase 0 -----------------------------------------------------------------------------
    def _orchestrator_research(self, header, snapshot, system):
        urls = [f"{self.origin}/doc/{index}" for index in range(1, 11)]
        env = []
        if self.config.get("env_key"):
            env.append({"key": self.config["env_key"], "service": "demo maps API", "purpose": "geocoding",
                        "provided": False})
        manifest = {
            "manifest_version": "17", "super_prompt_hash": None,
            "sources": [{"id": f"SRC-{i:03d}", "url": url, "title": f"Reference {i}"} for i, url in enumerate(urls, 1)],
            "stack_matrix": {"python": {"version": "3.11", "incompatibilities": []}},
            "env_manifest": env, "anti_patterns_found": ["float equality in geo tests"],
            "deployment_constraints": ["library only; no server"], "open_ambiguities": [],
            "search_query_count": 0, "web_fetch_count": 0, "metadata": {"created_at": None, "last_updated_at": None},
        }
        return [
            _plan("search the stack", "fetch the reference", "write the manifest"),
            {"action": "search_web", "query": "python haversine great circle distance", "max_results": 10},
            {"action": "fetch_url", "url": urls[0], "max_chars": 4000},
            _json_write("enterprise_state/RESEARCH_MANIFEST.json", manifest),
            _json_write("STRICT_CONSTRAINTS.json", [{"rule": "Distances use the mean Earth radius 6371.0088 km",
                                                     "source": "SRC-001"}]),
            self._finish("research manifest written"),
        ]

    def _pm_scope(self, header, snapshot, system):
        return [
            _plan("classify features", "estimate nodes"),
            _json_write("enterprise_state/SCOPE_MANIFEST.json", {
                "scope_version": "17", "core": ["haversine distance", "curated city dataset", "nearest city lookup"],
                "nice_to_have": ["CLI"], "v2_backlog": [], "node_count_estimate": 3,
                "ui_required": bool(self.config.get("ui_required", True)),
                "metadata": {"validated_by": "scope-validator", "created_at": None}}),
            self._finish("scope locked"),
        ]

    # -- Phase 1 -------------------------------------------------------------------------------
    def _pm_foundation(self, header, snapshot, system):
        pre_mortem = ("# PRE-MORTEM\n\n## Top 5 Likely Failure Modes\n\n"
                      "1. Coordinates outside valid ranges crash the haversine math (N1).\n"
                      "2. The city dataset cites pages that were never fetched (N3).\n"
                      "3. Nearest-city lookups load an empty dataset (N2).\n"
                      "4. Floating point tolerances make tests flaky (N1, N2).\n"
                      "5. Path handling breaks when the package is installed (N2).\n\n" + FILLER * 2)
        return [
            _plan("write gitignore", "write pre-mortem"),
            _write(".gitignore", ".env\n.env.*\n.sudarshan/\n__pycache__/\n"),
            _write("PRE_MORTEM.md", pre_mortem),
            self._finish("foundation ready"),
        ]

    def _dag(self) -> Dict[str, object]:
        py = self.python
        return {"nodes": [
            {"id": "N1", "title": "Haversine distance module", "description": "citykit.distance.haversine_km",
             "squad": "backend", "status": "PENDING", "priority": "P1", "dependencies": [], "assigned_to": None,
             "acceptance": ["haversine_km returns kilometres", "invalid input raises"],
             "files": ["citykit/__init__.py", "citykit/distance.py", "tests/__init__.py", "tests/test_distance.py"],
             "verify": [[py, "-m", "unittest", "-q", "tests.test_distance"]], "kind": "code"},
            {"id": "N3", "title": "Curated city dataset", "description": "data/cities.json from a fetched page",
             "squad": "data", "status": "PENDING", "priority": "P1", "dependencies": [], "assigned_to": None,
             "acceptance": ["every record cites a fetched page"], "files": ["data/cities.json"], "verify": [],
             "kind": "data"},
            {"id": "N2", "title": "Nearest city lookup", "description": "citykit.nearest.nearest_city",
             "squad": "backend", "status": "PENDING", "priority": "P2", "dependencies": ["N1", "N3"],
             "assigned_to": None, "acceptance": ["returns the closest dataset city"],
             "files": ["citykit/nearest.py", "tests/test_nearest.py"],
             "verify": [[py, "-m", "unittest", "-q", "tests.test_nearest"]], "kind": "code"},
        ], "metadata": {"project": "citykit", "total_nodes": 3}}

    def _orchestrator_dag(self, header, snapshot, system):
        rationale = ("# DAG Rationale\n\n## Edge: N1 -> N2: nearest_city calls haversine_km from N1.\n"
                     "## Edge: N3 -> N2: nearest_city reads data/cities.json that N3 curates.\n\n" + FILLER * 2)
        plan = "# EXECUTION PLAN\n\n## Overview\nThree nodes: N1 math, N3 data, N2 lookup.\n\n" + FILLER * 2
        return [
            _plan("write the DAG", "write the rationale", "write the plan"),
            _json_write("enterprise_state/JIRA_DAG.json", self._dag()),
            _write("DAG_RATIONALE.md", rationale),
            _write("EXECUTION_PLAN.md", plan),
            self._finish("DAG ready"),
        ]

    def _orchestrator_plan_v2(self, header, snapshot, system):
        revision = header.get("mode") == "revision"
        text = ("# EXECUTION PLAN V2\n\n## Original Risk -> Resolution Table\n"
                "| Invalid coordinates | N1 validates input | done |\n"
                "| Unfetched citations | N3 evidence gate | done |\n\n" + FILLER * 2)
        if revision:
            text += "\n## Revision\nThe dataset loader now bounds memory and paginates scans (AA2).\n" + FILLER
        return [
            _plan("patch the plan" + (" after the audit" if revision else "")),
            {**_write("EXECUTION_PLAN_V2.md", text), "marker": "rev" if revision else "plan"},
            self._finish("plan v2 written"),
        ]

    def _pm_audit(self, header, snapshot, system):
        round_number = int(header.get("round") or 1)
        reject = round_number <= int(self.config.get("pm_rejections", 0))
        report = {"audit_version": "17"}
        for step in ("AA1", "AA2", "AA3", "AA4", "AA5"):
            report[step] = {"step": step, "result": "PASS", "evidence": f"{step} checked against EXECUTION_PLAN_V2.md",
                            "source": "EXECUTION_PLAN_V2.md"}
        if reject:
            report["AA2"] = {"step": "AA2", "result": "FAIL", "evidence": "the loader scans the whole dataset per call",
                             "source": "EXECUTION_PLAN_V2.md"}
            report["overall_verdict"] = "REJECT"
            report["required_changes"] = ["bound the dataset scan"]
        else:
            report["overall_verdict"] = "APPROVE"
        report["metadata"] = {"audited_at": None, "skill_version": "architecture-auditor"}
        return [
            _plan(f"audit round {round_number}"),
            {**_json_write("enterprise_state/PM_AUDIT_REPORT.json", report), "marker": f"r{round_number}"},
            self._finish("audit written"),
        ]

    def _pm_contracts(self, header, snapshot, system):
        openapi = ("openapi: 3.0.3\ninfo:\n  title: citykit\n  version: 1.0.0\npaths:\n  /nearest:\n    get:\n"
                   "      responses:\n        '200':\n          description: OK\n        '400':\n          description: Bad\n"
                   "        '500':\n          description: Error\n")
        contract = "# DATA CONTRACT\n\n## Primary Entities\nCity(name text, lat real, lon real, sources list)\n"
        return [_plan("write contracts"), _write("openapi.yaml", openapi), _write("DATA_CONTRACT.md", contract),
                self._finish("contracts written")]

    def _creative_director(self, header, snapshot, system):
        round_number = int(header.get("round") or 1)
        if round_number == 1:
            return [
                _plan("research precedents", "draft the spec"),
                _json_write("UI_REFERENCES.json", {"precedents": [{"name": n, "notes": "clean data card"} for n in
                                                                  ("Maps", "Weather", "Transit")],
                                                   "aesthetic_vector": ["Data-Dense", "High-Contrast"]}),
                _json_write("UI_SPEC_DRAFT.json", ui_spec(False)),
                self._finish("draft proposed"),
            ]
        return [
            _plan(f"revise for round {round_number}"),
            _json_write(f"UI_SPEC_V{round_number}.json", ui_spec(True)),
            _json_write(f"DELTA_RESPONSE_{round_number}.json", {
                "round": round_number, "role": "creative_director", "verdict": "REVISIONS_ADDRESSED",
                "changes": [{"original_issue": "no error state", "how_addressed": "added an Alert for errors"}]}),
            self._finish("revision proposed"),
        ]

    def _pm_delta(self, header, snapshot, system):
        round_number = int(header.get("round") or 1)
        rounds = int(self.config.get("debate_rounds", 2))
        if round_number < rounds:
            return [
                _plan(f"critique round {round_number}"),
                _json_write(f"DELTA_CRITIQUE_{round_number}.json", {
                    "round": round_number, "role": "pm_node", "verdict": "REVISIONS_REQUIRED",
                    "issues": [{"section": "pages", "finding": "no error state", "severity": "MAJOR"}],
                    "binding_modifications": []}),
                self._finish("revisions required"),
            ]
        spec_file = "UI_SPEC_DRAFT.json" if round_number == 1 else f"UI_SPEC_V{round_number}.json"
        return [
            _plan(f"rule on round {round_number}"),
            _json_write(f"DELTA_CRITIQUE_{round_number}.json", {
                "round": round_number, "role": "pm_node", "verdict": "ACCEPT", "issues": [],
                "binding_modifications": []}),
            _json_write("DELTA_RULING.json", {"verdict": "ACCEPT", "final_spec_file": spec_file,
                                              "debate_rounds_completed": round_number, "binding_modifications": []}),
            self._finish("accepted"),
        ]

    def _observer(self, header, snapshot, system):
        path = "enterprise_state/ARCHITECTURE_STATE.md"
        bullets: List[str] = []
        for event in self._events(snapshot):
            action = event.get("action") if isinstance(event.get("action"), dict) else {}
            result = (event.get("observation") or {}).get("result") or {}
            if action.get("action") == "read_file" and action.get("path") == path and isinstance(result, dict):
                bullets = [line for line in str(result.get("content") or "").splitlines() if line.startswith("- [")]
        text = ("# ARCHITECTURE STATE\n\n## System Architecture\n```\n[N1 distance] --> [N2 nearest] <-- [N3 data]\n```\n\n"
                "## Component Registry\n| Component | Path | Status |\n|---|---|---|\n"
                "| N1 | citykit/distance.py | tracked |\n| N2 | citykit/nearest.py | tracked |\n"
                "| N3 | data/cities.json | tracked |\n\n## Contract Surface\n- nearest_city(lat, lon) -> name\n\n"
                "## Known Issues & Event Log\n" + "\n".join(bullets + ["- [observer] map refreshed"]) + "\n")
        marker = header.get("agent_id")
        return [_plan("refresh the map"), {"action": "read_file", "path": path, "marker": marker},
                {**_write(path, text), "marker": marker}, self._finish("map updated")]

    # -- Phases 2-5 ----------------------------------------------------------------------------
    def _grunt(self, header, snapshot, system):
        node = header.get("task_id")
        attempt = int(header.get("attempt") or 1)
        relay = int(header.get("relay") or 0)
        if node == self.config.get("relay_node") and attempt == 1 and relay == 0:
            steps = int(self.config.get("dawdle_steps") or 8)
            return [{"action": "list_files", "path": ".", "marker": i} for i in range(steps)]
        if node == "N1":
            distance = DISTANCE_V1 if attempt == 1 else DISTANCE_V2
            return [
                _plan(f"build N1 attempt {attempt}"),
                _write("citykit/__init__.py", '"""citykit: tiny geo helpers."""\n'),
                {**_write("citykit/distance.py", distance), "marker": f"a{attempt}"},
                _write("tests/__init__.py", ""),
                _write("tests/test_distance.py", TEST_DISTANCE),
                {"action": "run_command", "argv": [self.python, "-m", "unittest", "-q", "tests.test_distance"]},
                self._finish(f"N1 built (attempt {attempt})"),
            ]
        if node == "N2":
            return [
                _plan(f"build N2 attempt {attempt}"),
                {**_write("citykit/nearest.py", NEAREST), "marker": f"a{attempt}"},
                _write("tests/test_nearest.py", TEST_NEAREST),
                self._finish(f"N2 built (attempt {attempt})"),
            ]
        raise ScriptError(f"no grunt script for {node}")

    def _grunt_data(self, header, snapshot, system):
        url = f"{self.origin}/cities.html"
        records = [{"name": name, "lat": lat, "lon": lon, "sources": [{"url": url}]} for name, lat, lon in CITIES]
        return [
            _plan("fetch the source", "write the dataset"),
            {"action": "fetch_url", "url": url, "max_chars": 4000},
            _json_write("data/cities.json", records),
            self._finish("dataset curated"),
        ]

    def _staff_engineer(self, header, snapshot, system):
        node = header.get("task_id")
        if str(node).startswith("integration"):
            return [_plan("fix integration"), self._finish("integration fixed")]
        if node == "N2":
            return [_plan("apply the autopsy fix"),
                    {**_write("citykit/nearest.py", NEAREST + "\n# Staff Engineer: dataset validated on load.\n"),
                     "marker": "staff"},
                    self._finish("N2 fixed by the Staff Engineer")]
        if node == "N1":
            return [_plan("apply the fix"), {**_write("citykit/distance.py", DISTANCE_V2), "marker": "staff"},
                    self._finish("N1 fixed")]
        raise ScriptError(f"no staff script for {node}")

    def _red_team(self, header, snapshot, system):
        node = str(header.get("task_id"))
        round_number = int(header.get("review_round") or 1)
        verdicts = (self.config.get("reviews") or {}).get(node) or ["GREEN_LIGHT"]
        verdict = verdicts[min(round_number, len(verdicts)) - 1]
        test = {"N1": "tests.test_distance", "N2": "tests.test_nearest"}.get(node)
        command = [self.python, "-m", "unittest", "-q", test] if test else [self.python, "-c", "import json; json.load(open('data/cities.json'))"]
        review: Dict[str, object] = {"node": node, "verdict": verdict, "checked_commands": [command],
                                     "contract_mutations": []}
        if verdict == "REJECT":
            review["findings"] = [{"step": "RT6-INPUT", "severity": "MEDIUM", "title": f"{node} edge case {round_number}",
                                   "evidence": "unvalidated input reaches the math", "reproduction": "call with None",
                                   "file": "citykit"}]
            if "--require-autopsy" in system:
                review["autopsy"] = {"failure_type": "Edge Case", "root_cause": "inputs are never validated",
                                     "proof_of_concept": f"{node}: call with None", "attempted_fixes": ["rebuild x2"],
                                     "resolution_plan": "validate inputs at the boundary", "contract_mutations": "none"}
        else:
            review["findings"] = [{"step": "RT8", "severity": "LOW", "title": "style note", "evidence": "fine",
                                   "reproduction": ""}]
        return [
            _plan(f"review {node} round {round_number}"),
            {"action": "run_command", "argv": command},
            {**_json_write(f"enterprise_state/reviews/{node}.json", review), "marker": f"r{round_number}"},
            self._finish(f"{verdict} for {node}"),
        ]

    def _delivery(self, header, snapshot, system):
        readme = ("# citykit\n\nTiny geo helpers: haversine distance and a nearest-city lookup over a curated, "
                  "source-cited dataset.\n\n## Setup\n`python -m pip install -e .`\n\n## Test\n"
                  "`python -m unittest discover -q`\n\n## Data\n`data/cities.json` cites the fetched pages.\n")
        workflow = ("name: ci\non:\n  push:\n  pull_request:\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n"
                    "      - uses: actions/checkout@v4\n      - run: python -m unittest discover -q\n")
        actions = [_plan("write docs", "write ci"), _write("README.md", readme),
                   _write(".github/workflows/ci.yml", workflow)]
        if self.config.get("services"):
            actions.append(_write("docker-compose.prod.yml", "services:\n  app:\n    image: citykit:latest\n"))
        return actions + [self._finish("delivered")]


class ScriptedProvider:
    """In-process provider for thread-mode tests."""

    def __init__(self, scenario: Scenario, model: str = "scripted-model") -> None:
        self.scenario = scenario
        self.model = model
        self.calls = 0

    def complete(self, messages, *, temperature: float = 0.1, max_output_tokens: Optional[int] = None):
        from providers import ModelResponse, ProviderError

        self.calls += 1
        try:
            text = self.scenario.respond(messages)
        except ScriptError as exc:
            raise ProviderError(str(exc), retryable=False) from None
        prompt = sum(len(str(m.get("content") or "")) for m in messages)
        return ModelResponse(text=text, input_tokens=max(1, prompt // 4), output_tokens=max(1, len(text) // 4),
                             provider="scripted", model=self.model)


def load_scenario(path: str) -> Scenario:
    with open(path, "r", encoding="utf-8") as handle:
        return Scenario(json.load(handle))


def write_scenario(path: str, config: Mapping[str, object]) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(dict(config), handle)
    return path
