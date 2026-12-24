#!/usr/bin/env python3
"""Unit tests for dag_validator.py"""
import json, os, shutil, sys, unittest, tempfile

# Add parent directory to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from dag_validator import validate, validate_dag
from legacy_fixtures import run_cli


class TestDAGValidator(unittest.TestCase):

    def test_valid_list_dag(self):
        """Valid DAG with list format should pass."""
        dag = {"nodes": [
            {"id": "A", "dependencies": []},
            {"id": "B", "dependencies": ["A"]},
            {"id": "C", "dependencies": ["A", "B"]}
        ]}
        self.assertTrue(validate_dag(dag))

    def test_valid_dict_dag(self):
        """Valid DAG with dict format should pass."""
        dag = {"nodes": {
            "A": {"dependencies": []},
            "B": {"dependencies": ["A"]},
            "C": {"dependencies": ["B"]}
        }}
        self.assertTrue(validate_dag(dag))

    def test_cycle_detection(self):
        """DAG with a cycle should exit with code 1."""
        dag = {"nodes": [
            {"id": "A", "dependencies": ["C"]},
            {"id": "B", "dependencies": ["A"]},
            {"id": "C", "dependencies": ["B"]}
        ]}
        with self.assertRaises(SystemExit) as ctx:
            validate_dag(dag)
        self.assertEqual(ctx.exception.code, 1)

    def test_dangling_dependency(self):
        """DAG with a dependency on a non-existent node should exit."""
        dag = {"nodes": [
            {"id": "A", "dependencies": []},
            {"id": "B", "dependencies": ["GHOST_NODE"]}
        ]}
        with self.assertRaises(SystemExit) as ctx:
            validate_dag(dag)
        self.assertEqual(ctx.exception.code, 1)

    def test_single_node(self):
        """Single node with no dependencies should pass."""
        dag = {"nodes": [{"id": "SOLO", "dependencies": []}]}
        self.assertTrue(validate_dag(dag))

    def test_self_cycle(self):
        """Node depending on itself should be detected as a cycle."""
        dag = {"nodes": [{"id": "A", "dependencies": ["A"]}]}
        with self.assertRaises(SystemExit) as ctx:
            validate_dag(dag)
        self.assertEqual(ctx.exception.code, 1)

    def test_alternate_key_names(self):
        """DAG using 'tasks' and 'depends_on' keys should also work."""
        dag = {"tasks": [
            {"task_id": "X", "depends_on": []},
            {"task_id": "Y", "depends_on": ["X"]}
        ]}
        self.assertTrue(validate_dag(dag))

    def test_empty_dag(self):
        """Empty DAG should pass (no nodes = no cycles)."""
        dag = {"nodes": []}
        self.assertTrue(validate_dag(dag))



class TestValidateLibrary(unittest.TestCase):
    def test_validate_never_exits(self):
        result = validate({"nodes": [{"id": "A", "dependencies": ["A"]}]})
        self.assertFalse(result.ok)
        self.assertIn("Cycle detected", result.errors[0])
        self.assertFalse(validate("not a dag").ok)

    def test_duplicate_ids(self):
        result = validate({"nodes": [{"id": "A", "dependencies": []}, {"id": "A", "dependencies": []}]})
        self.assertIn("Duplicate node id 'A'.", result.errors)

    def test_null_string_and_non_list_dependencies(self):
        nodes = [{"id": "A", "dependencies": None}, {"id": "B", "dependencies": "A"},
                 {"id": "C", "dependencies": {"A": True}}, {"id": "D", "dependencies": [None]}]
        errors = " ".join(validate({"nodes": nodes}).errors)
        for fragment in ("'A' has null", "'B' has a string", "'C' has 'dependencies' of type dict",
                         "'D' lists an invalid dependency"):
            self.assertIn(fragment, errors)

    def test_empty_dependencies_cannot_hide_depends_on(self):
        result = validate({"nodes": [{"id": "A"}, {"id": "B", "dependencies": [], "depends_on": ["A"]}]})
        self.assertFalse(result.ok)

    def test_unknown_dependency(self):
        result = validate({"nodes": [{"id": "A", "dependencies": ["GHOST"]}]})
        self.assertTrue(any("GHOST" in error for error in result.errors))

    def test_suspect_keys(self):
        alone = validate({"nodes": [{"id": "A"}, {"id": "B", "requires": ["A"]}]})
        self.assertFalse(alone.ok)
        beside = validate({"nodes": [{"id": "A"}, {"id": "B", "dependencies": ["A"], "needs": ["A"]}]})
        self.assertTrue(beside.ok)
        self.assertTrue(any("needs" in warning for warning in beside.warnings))

    def test_five_thousand_node_chain(self):
        count = 5000
        nodes = [{"id": f"N{i}", "dependencies": [f"N{i - 1}"] if i else []} for i in range(count)]
        self.assertTrue(validate({"nodes": list(reversed(nodes))}).ok)
        nodes[0]["dependencies"] = [f"N{count - 1}"]
        result = validate({"nodes": list(reversed(nodes))})
        self.assertFalse(result.ok)
        self.assertLess(len(result.errors[0]), 400)

    def test_strict_schema(self):
        good = {"id": "A", "title": "Build", "dependencies": [], "acceptance": ["tests pass"]}
        self.assertTrue(validate({"nodes": [good]}, strict=True).ok)
        self.assertFalse(validate({"nodes": []}, strict=True).ok)
        for broken in ({"id": "A", "dependencies": [], "acceptance": ["x"]},
                       {"id": "A", "title": "t", "acceptance": ["x"]},
                       {"id": "A", "title": "t", "dependencies": [], "acceptance": []},
                       {"id": "A", "description": "d", "dependencies": [], "acceptance": "x"}):
            with self.subTest(node=broken):
                self.assertFalse(validate({"nodes": [broken]}, strict=True).ok)

    def test_cli(self):
        temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp_dir, True)
        path = os.path.join(temp_dir, "dag.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"nodes": [{"id": "A", "dependencies": []}]}, handle)
        self.assertEqual(run_cli("dag_validator.py", path).returncode, 0)
        self.assertEqual(run_cli("dag_validator.py", "--strict", path).returncode, 1)
        self.assertEqual(run_cli("dag_validator.py", "--help").returncode, 0)
        self.assertEqual(run_cli("dag_validator.py", os.path.join(temp_dir, "missing.json")).returncode, 1)


if __name__ == "__main__":
    unittest.main()
