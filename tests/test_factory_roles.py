#!/usr/bin/env python3
"""factory_roles: catalog, persona mapping, prompts, and one valid and one invalid artifact per role."""

import json
import os
import re
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import factory_helpers as fh  # noqa: E402
import factory_roles  # noqa: E402
from scripted_roles import Scenario, ui_spec  # noqa: E402
from taskmanager import TaskWorkspace  # noqa: E402

MASTER_GUIDE = os.path.join(fh.REPO_ROOT, "SUDARSHAN_Guide_V7_Master.md")


class _Workspace:
    """A bootstrapped workspace where scripted role artifacts can be written."""

    def __init__(self, testcase) -> None:
        self.root = fh.temp_dir(testcase)
        TaskWorkspace(self.root, echo=None).init(fh.DIRECTIVE, skip_preflight=True, frontend_only=True)
        self.scenario = Scenario({"python": sys.executable, "origin": "http://127.0.0.1:9", "env_key": None,
                                  "debate_rounds": 2})

    def apply(self, role: str, **header: str) -> None:
        header = {"role": role, **header}
        system = header.pop("system", "")
        for action in getattr(self.scenario, "_" + role)(header, {}, system):
            if action["action"] == "write_file":
                self.write(action["path"], action["content"])

    def write(self, relative: str, content: str) -> None:
        path = os.path.join(self.root, *relative.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)

    def write_json(self, relative: str, value: object) -> None:
        self.write(relative, json.dumps(value, indent=2))

    def read_json(self, relative: str):
        with open(os.path.join(self.root, *relative.split("/")), "r", encoding="utf-8") as handle:
            return json.load(handle)

    def validate(self, role: str, **ctx: object):
        return factory_roles.validate_artifact(role, self.root, **ctx)

    def git_init(self) -> None:
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def log(self, state_dir: str, name: str, entries) -> None:
        os.makedirs(state_dir, exist_ok=True)
        with open(os.path.join(state_dir, name), "w", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(json.dumps(entry) + "\n")


class CatalogTests(unittest.TestCase):
    def test_every_master_guide_persona_maps_to_a_role(self):
        with open(MASTER_GUIDE, "r", encoding="utf-8") as handle:
            guide = handle.read()
        table = re.findall(r"^\| ([A-Za-z ]+) \| `([a-z-]+)` \| (?:Phase|All phases)", guide, re.M)
        self.assertEqual(len(table), 7)
        for persona, skill in table:
            roles = factory_roles.PERSONA_ROLES.get((persona.strip(), skill))
            self.assertTrue(roles, f"{persona} / {skill} has no factory role")
            for name in roles:
                self.assertEqual(factory_roles.ROLES[name].skill, skill)
                self.assertEqual(factory_roles.ROLES[name].persona, persona.strip())
        section_roles = re.findall(r"^### 2\.\d+ The ([A-Za-z ]+?)(?: \(|$)", guide, re.M)
        names = {persona for persona, _skill in factory_roles.PERSONA_ROLES}
        for persona in section_roles:
            label = {"Grunts": "Grunt", "PM Node": "PM Node"}.get(persona.strip(), persona.strip())
            self.assertIn(label, names, f"Master Guide section 2 role {persona!r} has no factory role")

    def test_roles_without_skills_match_the_guide(self):
        for name in ("grunt", "grunt_data", "staff_engineer", "judge_probe"):
            self.assertIsNone(factory_roles.ROLES[name].skill, name)
        self.assertTrue(factory_roles.ROLES["judge_probe"].single_turn)
        for name, spec in factory_roles.ROLES.items():
            self.assertIn(spec.persona, factory_roles.PERSONAS, name)
            if spec.skill:
                self.assertTrue(factory_roles.skill_text(spec.skill), spec.skill)

    def test_prompt_has_header_persona_skill_contract_and_finish_gate(self):
        prompt = factory_roles.build_role_prompt(
            "red_team", session={"agent_id": "a3_x", "task_id": "N1", "review_round": 2},
            writable=["enterprise_state/reviews/N1.json"], finish_commands=[["python", "-V"]], contract="CONTRACT")
        for text in ("FACTORY SESSION", "role: red_team", "review_round: 2", "PERSONA", "SKILL (adversarial-auditor)",
                     "RUNTIME MAPPING", "WRITABLE PATHS", "CONTRACT", "FINISH GATE", '["python", "-V"]'):
            self.assertIn(text, prompt)
        grunt = factory_roles.build_role_prompt("grunt", session={}, writable=["a.py"], finish_commands=[])
        self.assertNotIn("SKILL (", grunt)

    def test_validation_command_runs_the_module_by_path(self):
        command = factory_roles.validation_command("pm_scope", "--json")
        self.assertEqual(command[:4], [sys.executable, factory_roles.validator_script(), "validate", "pm_scope"])
        self.assertTrue(os.path.isabs(command[1]))

    def test_schema_subset(self):
        schema = factory_roles.judge_output_schema()
        self.assertEqual(factory_roles.schema_problems(
            {"sources_consulted": 1, "ambiguities_remaining": [], "coverage_gaps": [], "verdict": "LOCK_PHASE_0"}, schema), [])
        problems = factory_roles.schema_problems({"sources_consulted": "1", "verdict": "MAYBE"}, schema)
        self.assertTrue(any("integer" in p for p in problems))
        self.assertTrue(any("one of" in p for p in problems))
        self.assertTrue(any("ambiguities_remaining is required" in p for p in problems))

    def test_unknown_role_and_cli_exit_codes(self):
        with self.assertRaises(ValueError):
            factory_roles.resolve_role("chef")
        self.assertEqual(factory_roles.resolve_role("judge").name, "judge_probe")
        self.assertEqual(factory_roles.main(["validate", "chef"]), 2)
        root = fh.temp_dir(self)
        self.assertEqual(factory_roles.main(["validate", "pm_scope", "--workspace", root]), 1)


class ValidatorTests(unittest.TestCase):
    def setUp(self):
        self.ws = _Workspace(self)

    def assertValid(self, role, **ctx):
        ok, problems = self.ws.validate(role, **ctx)
        self.assertTrue(ok, problems)

    def assertInvalid(self, role, fragment, **ctx):
        ok, problems = self.ws.validate(role, **ctx)
        self.assertFalse(ok)
        self.assertTrue(any(fragment in p for p in problems), problems)

    def _research(self):
        self.ws.scenario.origin = "https://docs.example.org"
        self.ws.apply("orchestrator_research")

    def test_research(self):
        self._research()
        self.assertValid("orchestrator_research")
        state = os.path.join(self.ws.root, ".sudarshan", "agents", "a1")
        urls = [f"https://docs.example.org/doc/{i}" for i in range(1, 11)]
        self.ws.log(state, "research_log.jsonl", [{"ok": True, "urls": urls[:9]}])
        self.assertInvalid("orchestrator_research", "neither search results nor fetched",
                           state_dir=state, require_source_evidence=True)
        self.ws.log(state, "fetch_log.jsonl", [{"ok": True, "url": urls[9], "final_url": urls[9]}])
        self.assertValid("orchestrator_research", state_dir=state, require_source_evidence=True)
        manifest = self.ws.read_json("enterprise_state/RESEARCH_MANIFEST.json")
        manifest["sources"][1]["id"] = manifest["sources"][0]["id"]
        manifest["env_manifest"] = [{"key": "MAPS_KEY", "provided": "no"}]
        self.ws.write_json("enterprise_state/RESEARCH_MANIFEST.json", manifest)
        self.ws.write_json("STRICT_CONSTRAINTS.json", [{"rule": "x", "source": "SRC-999"}])
        ok, problems = self.ws.validate("orchestrator_research")
        self.assertFalse(ok)
        for fragment in ("duplicated", "boolean provided", "not a manifest source"):
            self.assertTrue(any(fragment in p for p in problems), (fragment, problems))

    def test_scope(self):
        self.ws.apply("pm_scope")
        self.assertValid("pm_scope")
        scope = self.ws.read_json("enterprise_state/SCOPE_MANIFEST.json")
        scope["node_count_estimate"] = 16
        self.ws.write_json("enterprise_state/SCOPE_MANIFEST.json", scope)
        self.assertInvalid("pm_scope", "integer from 1 to 15")

    def test_judge(self):
        self._research()
        verdict = {"sources_consulted": 10, "ambiguities_remaining": [], "coverage_gaps": [], "verdict": "LOCK_PHASE_0"}
        self.ws.write_json("enterprise_state/RESEARCH_VERDICT.json", verdict)
        self.assertValid("judge_probe")
        self.ws.write_json("enterprise_state/RESEARCH_VERDICT.json", {**verdict, "sources_consulted": 9,
                                                                       "coverage_gaps": ["db"]})
        ok, problems = self.ws.validate("judge_probe")
        self.assertFalse(ok)
        self.assertTrue(any("lists 10" in p for p in problems))
        self.assertTrue(any("LOCK_PHASE_0 requires" in p for p in problems))

    def test_foundation_runs_gate_1(self):
        self.ws.apply("pm_foundation")
        self.assertInvalid("pm_foundation", ".git exists")
        self.ws.git_init()
        self.assertValid("pm_foundation")
        self.ws.write(".gitignore", ".env\n")
        self.assertInvalid("pm_foundation", "ignore .sudarshan/")

    def test_dag_rejects_unsafe_nodes(self):
        self.ws.apply("orchestrator_dag")
        self.assertValid("orchestrator_dag")
        dag = self.ws.read_json("enterprise_state/JIRA_DAG.json")
        dag["nodes"][0]["files"] = ["*.md"]
        dag["nodes"][0]["verify"] = [["rm", "-rf", "/"]]
        dag["nodes"][1]["files"] = ["data/*.json"]
        dag["nodes"][2]["acceptance"] = []
        self.ws.write_json("enterprise_state/JIRA_DAG.json", dag)
        ok, problems = self.ws.validate("orchestrator_dag")
        self.assertFalse(ok)
        for fragment in ("protected path", "not allowed", "literal .json", "acceptance"):
            self.assertTrue(any(fragment in p for p in problems), (fragment, problems))

    def test_dag_rationale_needs_every_edge(self):
        self.ws.apply("orchestrator_dag")
        self.ws.write("DAG_RATIONALE.md", "## Edge: N1 -> N2: math\nN3 is data.\n" + "x" * 300)
        self.assertInvalid("orchestrator_dag", "edge N3 -> N2")

    def test_plan_v2_runs_gate_2(self):
        self.ws.apply("pm_foundation")
        self.ws.apply("orchestrator_dag")
        self.assertInvalid("orchestrator_plan_v2", "EXECUTION_PLAN_V2.md")
        self.ws.apply("orchestrator_plan_v2")
        self.assertValid("orchestrator_plan_v2")
        self.assertValid("orchestrator_plan_v2", revision=True)

    def test_audit(self):
        self.ws.apply("pm_foundation")
        self.ws.apply("orchestrator_dag")
        self.ws.apply("orchestrator_plan_v2")
        self.ws.apply("pm_audit", round="1")
        self.assertValid("pm_audit")
        report = self.ws.read_json("enterprise_state/PM_AUDIT_REPORT.json")
        report["AA3"]["evidence"] = ""
        self.ws.write_json("enterprise_state/PM_AUDIT_REPORT.json", report)
        self.assertInvalid("pm_audit", "AA3.evidence")
        report["AA3"]["evidence"] = "ok"
        report["AA2"]["result"] = "FAIL"
        self.ws.write_json("enterprise_state/PM_AUDIT_REPORT.json", report)
        self.assertInvalid("pm_audit", "contradicts FAIL")
        report["overall_verdict"] = "REJECT"
        self.ws.write_json("enterprise_state/PM_AUDIT_REPORT.json", report)
        self.assertInvalid("pm_audit", "required_changes")
        report["required_changes"] = ["bound the scan"]
        self.ws.write_json("enterprise_state/PM_AUDIT_REPORT.json", report)
        self.assertValid("pm_audit")

    def test_contracts(self):
        self.assertValid("pm_contracts", frontend_only=True)
        self.assertInvalid("pm_contracts", "openapi.yaml filled in")

    def test_creative_director_rounds(self):
        self.ws.apply("creative_director", round="1")
        self.assertValid("creative_director", round=1)
        spec = self.ws.read_json("UI_SPEC_DRAFT.json")
        spec["component_library"] = "Acme UI"
        self.ws.write_json("UI_SPEC_DRAFT.json", spec)
        self.assertInvalid("creative_director", "not built in", round=1)
        spec["component_library"] = {"name": "Acme UI", "components": ["Card", "Input", "Button"]}
        self.ws.write_json("UI_SPEC_DRAFT.json", spec)
        self.assertValid("creative_director", round=1)
        self.ws.apply("pm_delta", round="1")
        self.assertInvalid("creative_director", "DELTA_RESPONSE_2.json", round=2)
        self.ws.apply("creative_director", round="2")
        self.assertValid("creative_director", round=2)

    def test_pm_delta(self):
        self.ws.apply("creative_director", round="1")
        self.ws.apply("pm_delta", round="1")
        self.assertValid("pm_delta", round=1)
        self.ws.write_json("DELTA_RULING.json", {"verdict": "ACCEPT"})
        self.assertInvalid("pm_delta", "only when accepting", round=1)
        os.remove(os.path.join(self.ws.root, "DELTA_RULING.json"))
        self.ws.apply("creative_director", round="2")
        self.ws.apply("pm_delta", round="2")
        self.assertValid("pm_delta", round=2)
        ruling = self.ws.read_json("DELTA_RULING.json")
        ruling["final_spec_file"] = "UI_SPEC_DRAFT.json"
        self.ws.write_json("DELTA_RULING.json", ruling)
        self.assertInvalid("pm_delta", "final_spec_file must be UI_SPEC_V2.json", round=2)

    def test_ui_spec_problems_agree_with_gate_4b(self):
        ws = TaskWorkspace(self.ws.root, echo=None)
        for library, components in (("shadcn/ui", ["Card"]), ("radix-ui", ["Card", "Sparkle"]), ("Acme", ["Card"])):
            spec = ui_spec(False)
            spec["component_library"] = library
            spec["pages"][0]["components"] = components
            self.ws.write_json("enterprise_state/UI_SPEC.json", spec)
            gate_ok = ws.check_gate("ui-spec", advance_phase=False).passed
            self.assertEqual(not factory_roles.ui_spec_problems(spec), gate_ok, library)

    def test_node_files_and_data_nodes(self):
        self.assertInvalid("grunt", "does not exist yet", node="N1", node_files=["citykit/distance.py"])
        self.ws.apply("grunt", task_id="N1", attempt="2")
        self.assertValid("grunt", node="N1", node_files=["citykit/*.py", "tests/test_distance.py"])
        self.assertValid("staff_engineer", node="N1", node_files=["citykit/distance.py"])
        self.ws.write("data/cities.json", json.dumps([{"name": "Lisbon"}]))
        self.assertInvalid("grunt_data", "sources list", node="N3", node_files=["data/cities.json"])
        self.ws.apply("grunt_data", task_id="N3")
        self.assertValid("grunt_data", node="N3", node_files=["data/cities.json"])
        self.ws.write("citykit/secret.py", "TOKEN = 'ghp_" + "a" * 30 + "'\n")
        self.assertInvalid("grunt", "secret value", node="N1", node_files=["citykit/*.py"])

    def test_red_team_review_must_match_commands_it_ran(self):
        header = {"task_id": "N1", "review_round": "1", "system": "--require-autopsy"}
        self.ws.scenario.config["reviews"] = {"N1": ["REJECT"]}
        self.ws.apply("red_team", **header)
        state = os.path.join(self.ws.root, ".sudarshan", "agents", "a9")
        self.assertInvalid("red_team", "was not run in this review session", node="N1", state_dir=state)
        review = self.ws.read_json("enterprise_state/reviews/N1.json")
        self.ws.log(state, "events.jsonl", [{"kind": "model_action",
                                             "action": {"action": "run_command", "argv": review["checked_commands"][0]}}])
        self.assertValid("red_team", node="N1", state_dir=state, require_autopsy=True)
        del review["autopsy"]
        self.ws.write_json("enterprise_state/reviews/N1.json", review)
        self.assertInvalid("red_team", "include an autopsy", node="N1", state_dir=state, require_autopsy=True)
        review["findings"] = []
        self.ws.write_json("enterprise_state/reviews/N1.json", review)
        self.assertInvalid("red_team", "REJECT needs at least one", node="N1")
        review.update({"verdict": "GREEN_LIGHT", "findings": [{"severity": "HIGH", "title": "t", "evidence": "e",
                                                              "reproduction": "r"}]})
        self.ws.write_json("enterprise_state/reviews/N1.json", review)
        self.assertInvalid("red_team", "GREEN_LIGHT cannot carry", node="N1")

    def test_observer(self):
        self.ws.apply("orchestrator_dag")
        self.ws.apply("observer", agent_id="a1")
        self.assertValid("observer", prior_events=0)
        self.assertInvalid("observer", "kept 1 of 5", prior_events=5)
        self.ws.write("enterprise_state/ARCHITECTURE_STATE.md", "# map\n## System Architecture\n")
        ok, problems = self.ws.validate("observer")
        self.assertFalse(ok)
        self.assertTrue(any("Component Registry" in p for p in problems))

    def test_delivery(self):
        self.assertInvalid("delivery", "README.md is missing")
        self.ws.apply("delivery")
        self.assertValid("delivery")
        self.assertInvalid("delivery", "docker-compose.prod.yml is required", require_compose=True)
        self.ws.scenario.config["services"] = True
        self.ws.apply("delivery")
        self.assertValid("delivery", require_compose=True)

    def test_validator_cli_runs_as_a_script_with_a_restricted_environment(self):
        self.ws.apply("pm_scope")
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run(factory_roles.validation_command("pm_scope"), cwd=self.ws.root, env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("VALID pm_scope", result.stdout)
        os.remove(os.path.join(self.ws.root, "enterprise_state", "SCOPE_MANIFEST.json"))
        result = subprocess.run(factory_roles.validation_command("pm_scope"), cwd=self.ws.root, env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 1)
        self.assertIn("INVALID pm_scope", result.stdout)


class SkillDocsTests(unittest.TestCase):
    """The SKILL.md contracts name the fields and rules the validators enforce."""

    def read(self, skill):
        return factory_roles.skill_text(skill) or ""

    def test_skill_contracts_match_the_validators(self):
        expectations = {
            "research-commander": ["SRC-", "\"provided\"", "\"rule\"", "\"source\"", "http(s)", "search_web"],
            "scope-validator": ["node_count_estimate", "1 to 15", "ui_required"],
            "dag-architect": ["acceptance", "dependencies", "dag_validator.py --strict", "Gate 2", "files", "verify",
                              "kind"],
            "architecture-auditor": ["evidence", "recorded by the controller", "required_changes"],
            "ui-scout": ["ACCEPT_WITH_MODS", "ACCEPT_WITH_REVISIONS", "\"components\"", "DELTA_RESPONSE_"],
            "adversarial-auditor": ["controller", "GREEN_LIGHT", "checked_commands", "autopsy", "reviews/<node>.json"],
            "global-cartographer": ["Component Registry", "Contract Surface", "Known Issues"],
        }
        for skill, phrases in expectations.items():
            text = self.read(skill)
            for phrase in phrases:
                self.assertIn(phrase, text, f"{skill} should mention {phrase!r}")


if __name__ == "__main__":
    unittest.main()
