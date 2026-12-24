#!/usr/bin/env python3
"""Gate pass and fail paths for TaskWorkspace.check_gate."""

import os
import unittest
from unittest import mock

from legacy_fixtures import (
    DAG_NODES,
    FILLER,
    fill_dag,
    fill_gate0,
    fill_gate1,
    fill_gate2,
    fill_gate3,
    fill_gate4,
    fill_ui_spec,
    make_fake_tool,
    make_temp_dir,
    new_workspace,
    read_json,
    read_log,
    write_json,
    write_text,
)
from protocol_assets import load_template_text
import taskmanager


def labels(result, ok=None):
    return [label for label, passed, _detail in result.checks if ok is None or passed is ok]


def details(result):
    return " | ".join(f"{label}: {detail}" for label, _ok, detail in result.checks)


class Gate0Tests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self)

    def test_template_workspace_fails(self):
        result = self.ws.check_gate("0", advance_phase=False)
        self.assertFalse(result.passed)
        self.assertEqual(result.exit_code, 1)

    def test_complete_research_passes(self):
        fill_gate0(self.root)
        result = self.ws.check_gate(0, advance_phase=False)
        self.assertTrue(result.passed, details(result))
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.gate, "0")

    def test_self_reported_count_must_match_manifest(self):
        fill_gate0(self.root, sources=10, consulted=12)
        result = self.ws.check_gate("0", advance_phase=False)
        self.assertFalse(result.passed)
        self.assertIn("sources_consulted matches RESEARCH_MANIFEST.sources", labels(result, ok=False))

    def test_minimum_sources_from_blackboard(self):
        fill_gate0(self.root, sources=3)
        self.assertFalse(self.ws.check_gate("0", advance_phase=False).passed)
        board = read_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json")
        board["metadata"]["research"] = {"min_sources": 3}
        write_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json", board)
        result = self.ws.check_gate("0", advance_phase=False)
        self.assertTrue(result.passed, details(result))

    def test_sources_need_id_and_http_url(self):
        fill_gate0(self.root)
        manifest = read_json(self.root, "enterprise_state/RESEARCH_MANIFEST.json")
        manifest["sources"][0]["url"] = "ftp://example.com/file"
        manifest["sources"][1].pop("id")
        write_json(self.root, "enterprise_state/RESEARCH_MANIFEST.json", manifest)
        result = self.ws.check_gate("0", advance_phase=False)
        self.assertIn("Every source has an id and an http(s) url", labels(result, ok=False))

    def test_verdict_and_field_types_are_checked(self):
        fill_gate0(self.root)
        verdict = read_json(self.root, "enterprise_state/RESEARCH_VERDICT.json")
        verdict.update({"verdict": "lock it", "sources_consulted": "10", "coverage_gaps": "none"})
        write_json(self.root, "enterprise_state/RESEARCH_VERDICT.json", verdict)
        result = self.ws.check_gate("0", advance_phase=False)
        failed = labels(result, ok=False)
        self.assertIn("Judge verdict valid", failed)
        self.assertIn("sources_consulted is an integer", failed)
        self.assertIn("coverage_gaps is a list", failed)
        self.assertEqual(result.exit_code, 1)

    def test_ambiguities_and_gaps_must_be_empty(self):
        fill_gate0(self.root)
        verdict = read_json(self.root, "enterprise_state/RESEARCH_VERDICT.json")
        verdict["ambiguities_remaining"] = ["Which payment provider?"]
        write_json(self.root, "enterprise_state/RESEARCH_VERDICT.json", verdict)
        self.assertIn("No ambiguities remaining", labels(self.ws.check_gate("0", advance_phase=False), ok=False))

    def test_scope_core_and_node_cap(self):
        fill_gate0(self.root)
        scope = read_json(self.root, "enterprise_state/SCOPE_MANIFEST.json")
        scope["node_count_estimate"] = 16
        write_json(self.root, "enterprise_state/SCOPE_MANIFEST.json", scope)
        self.assertIn("node_count_estimate between 1 and 15",
                      labels(self.ws.check_gate("0", advance_phase=False), ok=False))
        scope.update({"node_count_estimate": 4, "core": []})
        write_json(self.root, "enterprise_state/SCOPE_MANIFEST.json", scope)
        self.assertIn("SCOPE_MANIFEST.core populated", labels(self.ws.check_gate("0", advance_phase=False), ok=False))

    def test_strict_constraints_need_rule_and_source(self):
        fill_gate0(self.root)
        for bad in ([], [{"rule": "x"}], {"rule": "x", "source": "y"}):
            write_json(self.root, "STRICT_CONSTRAINTS.json", bad)
            with self.subTest(constraints=bad):
                result = self.ws.check_gate("0", advance_phase=False)
                self.assertIn("STRICT_CONSTRAINTS.json lists constraints with rule and source",
                              labels(result, ok=False))

    def test_missing_env_keys_escalate_with_exit_2(self):
        fill_gate0(self.root, env_manifest=[
            {"key": "STRIPE_SECRET_KEY", "service": "Stripe", "provided": False},
            {"key": "SENDGRID_API_KEY", "provided": True},
        ])
        result = self.ws.check_gate("0", advance_phase=False)
        self.assertFalse(result.passed)
        self.assertEqual(result.exit_code, 2)
        self.assertIn("STRIPE_SECRET_KEY", details(result))
        self.assertNotIn("SENDGRID_API_KEY", details(result))

    def test_env_entries_without_boolean_provided_fail(self):
        fill_gate0(self.root, env_manifest=[{"key": "X_KEY"}])
        result = self.ws.check_gate("0", advance_phase=False)
        self.assertEqual(result.exit_code, 1)

    def test_verdict_outcomes(self):
        fill_gate0(self.root)
        for verdict, code in (("EXPAND_RESEARCH", 1), ("ESCALATE_TO_L1", 2), ("LOCK_PHASE_0", 0)):
            data = read_json(self.root, "enterprise_state/RESEARCH_VERDICT.json")
            data["verdict"] = verdict
            write_json(self.root, "enterprise_state/RESEARCH_VERDICT.json", data)
            with self.subTest(verdict=verdict):
                self.assertEqual(self.ws.check_gate("0", advance_phase=False).exit_code, code)


class Gate1Tests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self)

    def test_fresh_workspace_fails_without_git(self):
        failed = labels(self.ws.check_gate("1", advance_phase=False), ok=False)
        self.assertIn(".git exists", failed)
        self.assertIn(".gitignore exists", failed)

    def test_passes_with_git_and_env_ignore(self):
        fill_gate1(self.root)
        result = self.ws.check_gate("1", advance_phase=False)
        self.assertTrue(result.passed, details(result))

    def test_gitignore_must_be_nonempty_and_ignore_env(self):
        fill_gate1(self.root)
        for content, label in (("", ".gitignore is non-empty"), ("# only a comment\n", ".gitignore is non-empty"),
                               ("node_modules/\n", ".gitignore ignores .env"),
                               (".env\n!.env\n", ".gitignore ignores .env")):
            write_text(self.root, ".gitignore", content)
            with self.subTest(content=content):
                self.assertIn(label, labels(self.ws.check_gate("1", advance_phase=False), ok=False))
        for content in (".env*\n", "*.env\n", "/.env\n", "**/.env\n"):
            write_text(self.root, ".gitignore", content)
            with self.subTest(content=content):
                self.assertTrue(self.ws.check_gate("1", advance_phase=False).passed)

    def test_invalid_strike_ledger_fails(self):
        fill_gate1(self.root)
        write_json(self.root, "enterprise_state/STRIKE_LEDGER.json", {"ledger_version": "x", "strikes": None})
        self.assertIn("STRIKE_LEDGER.json valid", labels(self.ws.check_gate("1", advance_phase=False), ok=False))


class Gate2Tests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self)

    def test_unchanged_templates_are_rejected(self):
        fill_dag(self.root)
        write_text(self.root, "DAG_RATIONALE.md", "N1 N2 N3 " + FILLER * 2)
        result = self.ws.check_gate("2", advance_phase=False)
        failed = labels(result, ok=False)
        self.assertIn("PRE_MORTEM.md filled in", failed)
        self.assertIn("EXECUTION_PLAN.md filled in", failed)
        self.assertIn("EXECUTION_PLAN_V2.md filled in", failed)
        self.assertIn("unchanged from its template", details(result))

    def test_filled_documents_pass(self):
        fill_gate2(self.root)
        result = self.ws.check_gate("2", advance_phase=False)
        self.assertTrue(result.passed, details(result))

    def test_trivial_edits_are_not_enough(self):
        fill_gate2(self.root)
        write_text(self.root, "EXECUTION_PLAN.md", load_template_text("workspace/EXECUTION_PLAN.md") + "\nTBD\n")
        self.assertIn("EXECUTION_PLAN.md has at least 200 characters of new content",
                      labels(self.ws.check_gate("2", advance_phase=False), ok=False))

    def test_rationale_must_mention_every_node(self):
        fill_gate2(self.root)
        write_text(self.root, "DAG_RATIONALE.md", "## Edge: N10 → N2\n" + FILLER * 2)
        result = self.ws.check_gate("2", advance_phase=False)
        self.assertIn("DAG_RATIONALE.md mentions every DAG node", labels(result, ok=False))
        self.assertIn("missing: N1, N3", details(result))

    def test_pre_mortem_only_required_above_two_nodes(self):
        fill_gate2(self.root)
        fill_dag(self.root, DAG_NODES[:2])
        write_text(self.root, "PRE_MORTEM.md", load_template_text("workspace/PRE_MORTEM.md"))
        self.assertTrue(self.ws.check_gate("2", advance_phase=False).passed)
        fill_dag(self.root)
        self.assertFalse(self.ws.check_gate("2", advance_phase=False).passed)


class Gate3Tests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self)

    def test_template_fails_and_filled_report_passes(self):
        self.assertFalse(self.ws.check_gate("3", advance_phase=False).passed)
        fill_gate3(self.root)
        result = self.ws.check_gate("3", advance_phase=False)
        self.assertTrue(result.passed, details(result))

    def test_evidence_is_required(self):
        fill_gate3(self.root)
        report = read_json(self.root, "enterprise_state/PM_AUDIT_REPORT.json")
        report["AA2"]["evidence"] = None
        report["AA4"]["result"] = "WARN"
        write_json(self.root, "enterprise_state/PM_AUDIT_REPORT.json", report)
        self.assertEqual(labels(self.ws.check_gate("3", advance_phase=False), ok=False), ["AA2 has evidence"])

    def test_fail_result_and_reject_verdict(self):
        fill_gate3(self.root)
        report = read_json(self.root, "enterprise_state/PM_AUDIT_REPORT.json")
        report["AA5"]["result"] = "FAIL"
        report["overall_verdict"] = "REJECT"
        write_json(self.root, "enterprise_state/PM_AUDIT_REPORT.json", report)
        failed = labels(self.ws.check_gate("3", advance_phase=False), ok=False)
        self.assertIn("Overall verdict is APPROVE", failed)
        self.assertTrue(any(label.startswith("AA5") for label in failed))

    def test_three_pm_rejections_fail_the_gate(self):
        fill_gate3(self.root)
        for index in range(3):
            self.ws.record_pm_rejection(f"rejection {index}")
        self.assertIn("PM audit rejections fewer than 3",
                      labels(self.ws.check_gate("3", advance_phase=False), ok=False))


class Gate4Tests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self)
        self.bin = os.path.join(make_temp_dir(self), "bin")
        self.log = os.path.join(self.bin, "calls.jsonl")

    def path_env(self):
        return mock.patch.dict(os.environ, {"PATH": self.bin})

    def test_frontend_only_is_persisted_in_the_lock(self):
        ws, root = new_workspace(self, "Build a landing page with React", frontend_only=True)
        self.assertTrue(read_json(root, ".swarm_lock")["frontend_only"])
        result = ws.check_gate("4", advance_phase=False)
        self.assertTrue(result.passed)
        self.assertIn(".swarm_lock", details(result))

    def test_unchanged_openapi_and_data_contract_fail(self):
        make_fake_tool(self.bin, "spectral", log_path=self.log)
        with self.path_env():
            result = self.ws.check_gate("4", advance_phase=False)
        failed = labels(result, ok=False)
        self.assertIn("openapi.yaml filled in", failed)
        self.assertIn("Data contract present", failed)

    def test_installed_spectral_runs_with_ruleset_in_workspace(self):
        fill_gate4(self.root)
        make_fake_tool(self.bin, "spectral", log_path=self.log)
        make_fake_tool(self.bin, "npx", log_path=self.log + ".npx")
        with self.path_env():
            result = self.ws.check_gate("4", advance_phase=False)
        self.assertTrue(result.passed, details(result))
        calls = read_log(self.log)
        self.assertEqual(len(calls), 1)
        argv = calls[0]["argv"]
        self.assertEqual(argv[0], "lint")
        self.assertEqual(argv[argv.index("--ruleset") + 1], os.path.join(self.root, ".spectral.yaml"))
        self.assertEqual(os.path.realpath(calls[0]["cwd"]), os.path.realpath(self.root))
        self.assertEqual(read_log(self.log + ".npx"), [])
        with open(os.path.join(self.root, ".spectral.yaml"), encoding="utf-8") as handle:
            self.assertIn("spectral:oas", handle.read())

    def test_npx_fallback_pins_spectral_6(self):
        fill_gate4(self.root)
        make_fake_tool(self.bin, "npx", log_path=self.log)
        with self.path_env():
            result = self.ws.check_gate("4", advance_phase=False)
        self.assertTrue(result.passed, details(result))
        argv = read_log(self.log)[0]["argv"]
        self.assertEqual(argv[:3], ["--yes", "@stoplight/spectral-cli@6", "lint"])
        self.assertIn("--ruleset", argv)

    def test_lint_failure_fails_the_gate(self):
        fill_gate4(self.root)
        make_fake_tool(self.bin, "spectral", exit_code=1, stdout="oas3-schema error")
        with self.path_env():
            result = self.ws.check_gate("4", advance_phase=False)
        self.assertEqual(result.exit_code, 1)
        self.assertIn("oas3-schema", details(result))

    def test_spectral_unavailable_is_reported(self):
        fill_gate4(self.root)
        os.makedirs(self.bin, exist_ok=True)
        with self.path_env():
            result = self.ws.check_gate("4", advance_phase=False)
        self.assertFalse(result.passed)
        self.assertIn("Spectral unavailable", details(result))

    def test_schema_prisma_or_declared_contract_counts(self):
        fill_gate4(self.root)
        write_text(self.root, "DATA_CONTRACT.md", load_template_text("workspace/DATA_CONTRACT.md"))
        make_fake_tool(self.bin, "spectral")
        with self.path_env():
            self.assertFalse(self.ws.check_gate("4", advance_phase=False).passed)
            write_text(self.root, "prisma/schema.prisma", "model Todo { id String @id }\n")
            self.assertTrue(self.ws.check_gate("4", advance_phase=False).passed)
            os.remove(os.path.join(self.root, "prisma", "schema.prisma"))
            board = read_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json")
            board["metadata"]["contracts"] = {"data_contract": "docs/model.sql"}
            write_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json", board)
            self.assertFalse(self.ws.check_gate("4", advance_phase=False).passed)
            write_text(self.root, "docs/model.sql", "CREATE TABLE todo (id uuid primary key);\n")
            self.assertTrue(self.ws.check_gate("4", advance_phase=False).passed)
            board["metadata"]["contracts"] = {"data_contract": "../outside.sql"}
            write_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json", board)
            self.assertFalse(self.ws.check_gate("4", advance_phase=False).passed)


class GateDagTests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self)

    def test_template_dag_is_rejected(self):
        result = self.ws.check_gate("dag", advance_phase=False)
        self.assertFalse(result.passed)
        self.assertIn("unchanged from its template", details(result))

    def test_valid_dag_passes_without_validator_in_workspace(self):
        fill_dag(self.root)
        self.assertFalse(os.path.exists(os.path.join(self.root, "dag_validator.py")))
        result = self.ws.check_gate("dag", advance_phase=False)
        self.assertTrue(result.passed, details(result))

    def test_schema_requirements(self):
        nodes = [
            {"id": "A", "depends_on": [], "description": "uses depends_on", "acceptance": ["ok"]},
            {"id": "B", "title": "no acceptance", "dependencies": ["A"]},
            {"id": "C", "acceptance": ["x"], "dependencies": []},
            {"id": "D", "title": "bad acceptance", "dependencies": [], "acceptance": [""]},
            {"id": "E", "title": "no dependency list", "acceptance": ["x"]},
        ]
        fill_dag(self.root, nodes)
        text = details(self.ws.check_gate("dag", advance_phase=False))
        self.assertNotIn("Node 'A'", text)
        for node in ("B", "C", "D", "E"):
            self.assertIn(f"Node '{node}'", text)

    def test_cycles_and_unknown_dependencies_fail(self):
        nodes = [dict(node) for node in DAG_NODES]
        nodes[0]["dependencies"] = ["N3"]
        nodes[1]["dependencies"] = ["GHOST"]
        fill_dag(self.root, nodes)
        text = details(self.ws.check_gate("dag", advance_phase=False))
        self.assertIn("Cycle detected", text)
        self.assertIn("GHOST", text)


class GateUiSpecTests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self)

    def test_template_fails_and_filled_spec_passes(self):
        self.assertFalse(self.ws.check_gate("ui-spec", advance_phase=False).passed)
        fill_ui_spec(self.root)
        result = self.ws.check_gate("ui-spec", advance_phase=False)
        self.assertTrue(result.passed, details(result))

    def test_library_aliases_are_case_insensitive(self):
        for library in ("shadcn", "Shadcn/UI", "Chakra UI v3", "chakra", "Mantine", "Radix UI", "radix"):
            fill_ui_spec(self.root, library=library, components=("Button",))
            with self.subTest(library=library):
                result = self.ws.check_gate("ui-spec", advance_phase=False)
                self.assertTrue(result.passed, details(result))

    def test_known_library_rejects_unknown_components(self):
        fill_ui_spec(self.root, library="mantine", components=("Button", "HoloDeck"))
        result = self.ws.check_gate("ui-spec", advance_phase=False)
        self.assertFalse(result.passed)
        self.assertIn("HoloDeck", details(result))

    def test_unknown_library_requires_declared_components(self):
        fill_ui_spec(self.root, library="HeroUI", components=("Button",))
        result = self.ws.check_gate("ui-spec", advance_phase=False)
        self.assertIn("Components declared for 'HeroUI'", labels(result, ok=False))
        spec = read_json(self.root, "enterprise_state/UI_SPEC.json")
        spec["component_library"] = {"name": "HeroUI", "components": ["Button", "Navbar"]}
        spec["pages"] = [{"name": "Home", "components": ["Button", {"name": "Navbar"}]}]
        write_json(self.root, "enterprise_state/UI_SPEC.json", spec)
        self.assertTrue(self.ws.check_gate("ui-spec", advance_phase=False).passed)
        spec["pages"][0]["components"].append("MadeUpWidget")
        write_json(self.root, "enterprise_state/UI_SPEC.json", spec)
        self.assertIn("MadeUpWidget", details(self.ws.check_gate("ui-spec", advance_phase=False)))

    def test_delta_ruling_verdicts(self):
        fill_ui_spec(self.root)
        write_json(self.root, "DELTA_CRITIQUE_1.json", {"round": 1, "verdict": "REVISIONS_REQUIRED"})
        self.assertFalse(self.ws.check_gate("ui-spec", advance_phase=False).passed)
        for verdict, code in (("ACCEPT", 0), ("ACCEPT_WITH_MODS", 0), ("ACCEPT_WITH_REVISIONS", 0),
                              ("ESCALATE_TO_ORCHESTRATOR", 2), ("REJECT", 1)):
            write_json(self.root, "DELTA_RULING.json", {"verdict": verdict})
            with self.subTest(verdict=verdict):
                self.assertEqual(self.ws.check_gate("ui-spec", advance_phase=False).exit_code, code)


class GatePortsTests(unittest.TestCase):
    def test_ports_gate_checks_both_hosts_and_never_advances(self):
        ws, root = new_workspace(self)
        probes = []

        def fake_probe(host, port, timeout=0.5):
            probes.append((host, port))
            return "in_use" if port == 4000 and host == "::1" else "refused"

        with mock.patch.object(taskmanager, "_probe_port", fake_probe):
            result = ws.check_gate("ports")
        self.assertEqual({port for _host, port in probes}, {3000, 3001, 4000, 5000, 5173, 8000})
        self.assertEqual({host for host, _port in probes}, {"127.0.0.1", "::1"})
        self.assertEqual(labels(result, ok=False), ["Port 4000 IN USE"])
        with mock.patch.object(taskmanager, "_probe_port", lambda host, port, timeout=0.5: "refused"):
            result = ws.check_gate("ports")
        self.assertTrue(result.passed)
        self.assertIsNone(result.advanced_to)
        self.assertEqual(read_json(root, ".swarm_lock")["phase"], "phase_0_research")


class GateNameTests(unittest.TestCase):
    def test_unknown_gate_raises_and_aliases_work(self):
        ws, _root = new_workspace(self)
        with self.assertRaises(ValueError):
            ws.check_gate("9")
        self.assertEqual(ws.check_gate("4b", advance_phase=False).gate, "ui-spec")
        self.assertEqual(taskmanager.GateResult("0", True, 0).to_dict()["checks"], [])


if __name__ == "__main__":
    unittest.main()
