#!/usr/bin/env python3
"""Tests for template loading and parity."""

import os
import sys
import unittest


sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from protocol_assets import (  # type: ignore
    load_install_manifest,
    load_version,
    load_template_json,
    load_template_text,
    repo_root,
)


class TestTemplates(unittest.TestCase):
    def test_json_templates_parse(self):
        manifest = load_install_manifest()
        for relative_path in manifest["required_template_files"]:
            if not relative_path.endswith(".json"):
                continue
            relative_template = relative_path.split("templates/", 1)[1]
            with self.subTest(path=relative_template):
                data = load_template_json(relative_template)
                self.assertIsInstance(data, (dict, list))

    def test_text_templates_are_nonempty(self):
        manifest = load_install_manifest()
        for relative_path in manifest["required_template_files"]:
            if relative_path.endswith(".json"):
                continue
            relative_template = relative_path.split("templates/", 1)[1]
            with self.subTest(path=relative_template):
                content = load_template_text(relative_template)
                self.assertTrue(content.strip())

    def test_architecture_template_uses_current_version(self):
        content = load_template_text("enterprise_state/ARCHITECTURE_STATE.md")
        self.assertIn(load_version(), content)

    def test_manifest_template_paths_resolve_under_repo_root(self):
        manifest = load_install_manifest()
        root = repo_root()
        for relative_path in manifest["required_template_files"]:
            with self.subTest(path=relative_path):
                self.assertTrue(os.path.isfile(os.path.join(root, relative_path)))


    def test_spectral_ruleset_template_extends_oas(self):
        path = os.path.join(repo_root(), "templates", "workspace", ".spectral.yaml")
        with open(path, "r", encoding="utf-8") as handle:
            content = handle.read()
        self.assertIn("extends:", content)
        self.assertIn("spectral:oas", content)

    def test_unfilled_templates_are_detectable(self):
        import taskmanager  # type: ignore
        from dag_validator import validate  # type: ignore

        dag = load_template_json("enterprise_state/JIRA_DAG.json")
        self.assertTrue(validate(dag).ok)
        self.assertFalse(validate(dag, strict=True).ok)
        for relative in ("workspace/PRE_MORTEM.md", "workspace/EXECUTION_PLAN.md",
                         "workspace/EXECUTION_PLAN_V2.md", "workspace/DATA_CONTRACT.md", "workspace/openapi.yaml"):
            with self.subTest(template=relative):
                text = load_template_text(relative)
                self.assertTrue(taskmanager._same_as_template(text.replace("\n", "\r\n"), text))
                self.assertEqual(taskmanager._new_content_chars(text, text), 0)
        self.assertEqual(load_template_json("workspace/STRICT_CONSTRAINTS.json"), [])
        self.assertIsNone(load_template_json("enterprise_state/RESEARCH_VERDICT.json")["verdict"])

    def test_blackboard_knobs_match_code_defaults(self):
        import taskmanager  # type: ignore

        metadata = load_template_json("enterprise_state/BLACKBOARD_STATUS.json")["metadata"]
        self.assertEqual(metadata["research"]["min_sources"], taskmanager.MIN_SOURCES)
        self.assertEqual(metadata["scope"]["max_nodes"], taskmanager.DEFAULT_MAX_SCOPE_NODES)
        self.assertIsNone(metadata["contracts"]["data_contract"])

    def test_architecture_event_log_sits_before_the_footer(self):
        content = load_template_text("enterprise_state/ARCHITECTURE_STATE.md")
        self.assertLess(content.index("## Known Issues & Event Log"), content.rindex("\n---\n"))


if __name__ == "__main__":
    unittest.main()
