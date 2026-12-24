#!/usr/bin/env python3
"""Unit tests for dag_subgraph.py"""
import json
import os
import shutil
import sys
import tempfile
import unittest

# Add parent directory to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from dag_subgraph import SubgraphError, extract_subgraph, parallel_plan  # noqa: E402
from legacy_fixtures import run_cli  # noqa: E402


class TestDAGSubgraph(unittest.TestCase):

    def setUp(self):
        """Create a standard test DAG."""
        self.dag = {"nodes": [
            {"id": "SETUP", "dependencies": []},
            {"id": "BACKEND", "dependencies": ["SETUP"]},
            {"id": "FRONTEND", "dependencies": ["SETUP"]},
            {"id": "DB", "dependencies": ["BACKEND"]},
            {"id": "INTEGRATION", "dependencies": ["BACKEND", "FRONTEND", "DB"]}
        ]}

    @staticmethod
    def ids(nodes):
        return [node["id"] for node in nodes]

    def test_target_with_parents_and_children(self):
        """BACKEND has parent SETUP and children DB, INTEGRATION."""
        result = extract_subgraph(self.dag, "BACKEND")
        self.assertEqual(result["target_node"]["id"], "BACKEND")
        self.assertEqual(self.ids(result["dependencies_1_degree"]), ["SETUP"])
        self.assertEqual(self.ids(result["dependents_1_degree"]), ["DB", "INTEGRATION"])

    def test_root_node(self):
        result = extract_subgraph(self.dag, "SETUP")
        self.assertEqual(result["dependencies_1_degree"], [])
        self.assertEqual(self.ids(result["dependents_1_degree"]), ["BACKEND", "FRONTEND"])

    def test_leaf_node(self):
        result = extract_subgraph(self.dag, "INTEGRATION")
        self.assertEqual(self.ids(result["dependencies_1_degree"]), ["BACKEND", "FRONTEND", "DB"])
        self.assertEqual(result["dependents_1_degree"], [])

    def test_nonexistent_node(self):
        with self.assertRaises(SubgraphError):
            extract_subgraph(self.dag, "GHOST")

    def test_dict_format_dag_is_not_mutated(self):
        dag = {"nodes": {
            "A": {"dependencies": []},
            "B": {"dependencies": ["A"]},
            "C": ["B"],
        }}
        result = extract_subgraph(dag, "B")
        self.assertEqual(self.ids(result["dependencies_1_degree"]), ["A"])
        self.assertEqual(self.ids(result["dependents_1_degree"]), ["C"])
        self.assertNotIn("id", dag["nodes"]["A"])

    def test_depends_on_key_and_suspect_key_warning(self):
        dag = {"nodes": [{"id": "A"}, {"id": "B", "depends_on": ["A"]}, {"id": "C", "requires": ["A"]}]}
        result = extract_subgraph(dag, "A")
        self.assertEqual(self.ids(result["dependents_1_degree"]), ["B"])
        self.assertTrue(any("'C'" in warning for warning in result["warnings"]))


class TestParallelPlan(unittest.TestCase):
    def test_speedup_cases(self):
        chain = {"nodes": [{"id": "A", "dependencies": []}, {"id": "B", "dependencies": ["A"]},
                           {"id": "C", "dependencies": ["B"]}, {"id": "D", "dependencies": ["C"]}]}
        independent = {"nodes": [{"id": name, "dependencies": []} for name in "DCBA"]}
        fan_in = {"nodes": [{"id": "A", "dependencies": []}, {"id": "B", "dependencies": []},
                            {"id": "C", "dependencies": []}, {"id": "D", "dependencies": ["A", "B", "C"]}]}
        cases = ((chain, 1.0, 1, [["A"], ["B"], ["C"], ["D"]]),
                 (independent, 4.0, 4, [["A", "B", "C", "D"]]),
                 (fan_in, 2.0, 3, [["A", "B", "C"], ["D"]]))
        for dag, speedup, width, batches in cases:
            with self.subTest(batches=batches):
                plan = parallel_plan(dag)
                self.assertEqual(plan.batches, batches)
                self.assertEqual(plan.speedup, speedup)
                self.assertEqual(plan.max_parallelism, width)
                self.assertEqual(plan.unscheduled, [])

    def test_unscheduled_nodes_are_reported(self):
        dag = {"nodes": [
            {"id": "A", "dependencies": ["B"]}, {"id": "B", "dependencies": ["A"]},
            {"id": "C", "dependencies": ["GHOST"]}, {"id": "D", "dependencies": ["C"]},
            {"id": "E", "dependencies": []},
        ]}
        plan = parallel_plan(dag)
        self.assertEqual(plan.batches, [["E"]])
        self.assertEqual(plan.unscheduled, ["A", "B", "C", "D"])
        self.assertIn("missing dependency GHOST", plan.unscheduled_reasons["C"])
        self.assertIn("cycle", plan.unscheduled_reasons["A"])

    def test_ordering_is_deterministic(self):
        nodes = [{"id": f"N{index}", "dependencies": []} for index in (5, 3, 9, 1)]
        self.assertEqual(parallel_plan({"nodes": nodes}).batches, [["N1", "N3", "N5", "N9"]])
        self.assertEqual(parallel_plan({"nodes": list(reversed(nodes))}).batches, [["N1", "N3", "N5", "N9"]])

    def test_cli_exit_codes(self):
        temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp_dir, True)
        good = os.path.join(temp_dir, "good.json")
        bad = os.path.join(temp_dir, "bad.json")
        with open(good, "w", encoding="utf-8") as handle:
            json.dump({"nodes": [{"id": "A", "dependencies": []}, {"id": "B", "dependencies": ["A"]}]}, handle)
        with open(bad, "w", encoding="utf-8") as handle:
            json.dump({"nodes": [{"id": "A", "dependencies": ["A"]}]}, handle)
        result = run_cli("dag_subgraph.py", "--parallel", good)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(json.loads(result.stdout)["estimated_speedup"], 1.0)
        result = run_cli("dag_subgraph.py", "--parallel", bad)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["unscheduled"], ["A"])
        self.assertEqual(run_cli("dag_subgraph.py", good, "B").returncode, 0)
        self.assertEqual(run_cli("dag_subgraph.py", good, "GHOST").returncode, 1)


if __name__ == "__main__":
    unittest.main()
