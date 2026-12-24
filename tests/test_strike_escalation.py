#!/usr/bin/env python3
"""12-strike ceiling and PM-rejection escalation flows."""

import os
import unittest

from legacy_fixtures import (
    GIT,
    fill_gate3,
    git,
    init_git_repo,
    new_workspace,
    read_json,
    run_cli,
    write_json,
    write_text,
)
from taskmanager import StateFileError, TaskWorkspace


def events(root):
    return [event["signal"] for event in TaskWorkspace(root, echo=None).read_events()]


class StrikeTests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self)

    def test_third_strike_escalates_and_staff_resets_the_worker(self):
        lines = []
        ws = TaskWorkspace(self.root, echo=lines.append)
        for attempt in range(3):
            result = ws.record_strike("N3", f"tests failed #{attempt}")
        self.assertTrue(result["escalate"])
        self.assertEqual(result["worker_strikes"], 3)
        self.assertIn("  [SYSTEM: ESCALATE_TO_STAFF_ENGINEER] N3", lines)
        self.assertIn("ESCALATE_TO_STAFF_ENGINEER", events(self.root))
        staff = ws.record_staff("Rewrote the failing query")
        self.assertEqual(staff["workers_reset"], ["N3"])
        self.assertFalse(ws.record_strike("N3", "new failure")["escalate"])
        ledger = read_json(self.root, "enterprise_state/STRIKE_LEDGER.json")
        self.assertEqual(ledger["total_strikes"], 4)
        self.assertEqual(len(ledger["strikes"]), 4)
        self.assertEqual(ledger["consecutive_strikes"]["N3"], 1)

    def test_null_lists_are_repaired(self):
        ledger = read_json(self.root, "enterprise_state/STRIKE_LEDGER.json")
        ledger.update({"strikes": None, "staff_interventions": None, "pm_audit_rejections": None,
                       "token_usage": None, "total_strikes": None})
        write_json(self.root, "enterprise_state/STRIKE_LEDGER.json", ledger)
        self.assertEqual(self.ws.record_strike("W1", "boom")["total_strikes"], 1)
        self.assertEqual(self.ws.record_staff("look")["staff_interventions"], 1)
        self.assertEqual(self.ws.record_pm_rejection("no")["pm_rejections"], 1)

    def test_corrupt_ledger_is_refused_not_overwritten(self):
        write_text(self.root, "enterprise_state/STRIKE_LEDGER.json", "{not json")
        with self.assertRaises(StateFileError):
            self.ws.record_strike("W1", "boom")
        result = run_cli("taskmanager.py", "--workspace", self.root, "--record-strike", "W1", "boom")
        self.assertEqual(result.returncode, 1)
        with open(os.path.join(self.root, "enterprise_state", "STRIKE_LEDGER.json"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "{not json")


class CeilingTests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self)
        baton = read_json(self.root, "enterprise_state/BATON_STATE.json")
        baton.update({"status": "RUNNING", "completed_nodes": ["N1"], "failed_nodes": ["N3"],
                      "pending_nodes": ["N4"]})
        write_json(self.root, "enterprise_state/BATON_STATE.json", baton)
        for worker in ("N3", "N3", "N3", "N4"):
            self.ws.record_strike(worker, "build failed")

    def test_fourth_staff_intervention_halts_with_exit_4(self):
        for index in range(3):
            self.assertEqual(self.ws.record_staff(f"fix {index}")["exit_code"], 0)
        result = run_cli("taskmanager.py", "--workspace", self.root, "--record-staff", "fix 3")
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertIn("[SYSTEM: 12_STRIKE_CEILING_HIT]", result.stdout)
        self.assertIn("[SYSTEM: HAAS_REQUEST]", result.stdout)
        board = read_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json")
        self.assertEqual((board["status"], board["blocker_type"]), ("BLOCKED_AWAITING_HUMAN", "12_strike"))
        self.assertTrue(board["blocked_since"])
        baton = read_json(self.root, "enterprise_state/BATON_STATE.json")
        self.assertEqual((baton["status"], baton["completed_nodes"], baton["pending_nodes"]),
                         ("HALTED", ["N1"], ["N4"]))
        manifest = read_json(self.root, "RECOVERY_MANIFEST.json")
        self.assertEqual(manifest["blocker_type"], "12_strike")
        self.assertEqual(manifest["failed_nodes"], ["N3", "N4"])
        self.assertEqual(manifest["strike_counts"], {"N3": 3, "N4": 1})
        self.assertIn("12-strike ceiling", manifest["reason"])
        self.assertTrue(manifest["timestamp"])
        self.assertIsNone(manifest["git"]["commit"])
        self.assertEqual(manifest["git"]["dirty_paths"], [])
        signals = events(self.root)
        self.assertIn("12_STRIKE_CEILING_HIT", signals)
        self.assertIn("HAAS_REQUEST", signals)

    @unittest.skipIf(GIT is None, "git is not installed")
    def test_recovery_manifest_records_commit_and_dirty_paths(self):
        init_git_repo(self.root)
        write_text(self.root, "README.md", "hello\n")
        git(self.root, "add", "README.md")
        git(self.root, "commit", "-q", "-m", "init")
        write_text(self.root, "README.md", "changed\n")
        head = git(self.root, "rev-parse", "HEAD").stdout.strip()
        for index in range(4):
            self.ws.record_staff(f"fix {index}")
        manifest = read_json(self.root, "RECOVERY_MANIFEST.json")
        self.assertEqual(manifest["git"]["commit"], head)
        self.assertIn("README.md", manifest["git"]["dirty_paths"])
        self.assertTrue(os.path.exists(os.path.join(self.root, "README.md")))

    def test_human_input_resets_the_ceiling_but_keeps_history(self):
        for index in range(4):
            self.ws.record_staff(f"fix {index}")
        write_text(self.root, "isolated_tasks/HUMAN_INPUT.txt", "Use the mock payment provider.\n")
        self.assertEqual(self.ws.resume()["status"], "resumed")
        ledger = read_json(self.root, "enterprise_state/STRIKE_LEDGER.json")
        self.assertEqual(ledger["total_staff_engineer_interventions"], 4)
        self.assertTrue(all(entry.get("resolved_at") for entry in ledger["staff_interventions"]))
        self.assertEqual(ledger["consecutive_strikes"], {})
        self.assertEqual(self.ws.record_staff("next fix")["exit_code"], 0)
        self.assertEqual(self.ws.status()["active_staff_interventions"], 1)


class PmRejectionTests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self)

    def test_third_rejection_halts_with_exit_4(self):
        self.assertEqual(self.ws.record_pm_rejection("N+1 queries")["exit_code"], 0)
        self.assertEqual(self.ws.record_pm_rejection("no pagination")["exit_code"], 0)
        result = run_cli("taskmanager.py", "--workspace", self.root, "--record-pm-rejection", "still no pagination")
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertIn("[SYSTEM: HAAS_REQUEST]", result.stdout)
        board = read_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json")
        self.assertEqual((board["status"], board["blocker_type"]), ("BLOCKED_AWAITING_HUMAN", "pm_rejections"))
        manifest = read_json(self.root, "RECOVERY_MANIFEST.json")
        self.assertEqual(manifest["blocker_type"], "pm_rejections")
        self.assertEqual(manifest["pm_rejections"], 3)

    def test_resolved_rejections_let_gate_3_pass_again(self):
        fill_gate3(self.root)
        for index in range(3):
            self.ws.record_pm_rejection(f"reject {index}")
        self.assertFalse(self.ws.check_gate("3", advance_phase=False).passed)
        write_text(self.root, "isolated_tasks/HUMAN_INPUT.txt", "Approve the simpler architecture.\n")
        baton = read_json(self.root, "enterprise_state/BATON_STATE.json")
        self.assertEqual(baton["status"], "HALTED")
        self.assertEqual(self.ws.resume()["status"], "resumed")
        self.assertTrue(self.ws.check_gate("3", advance_phase=False).passed)
        self.assertEqual(len(read_json(self.root, "enterprise_state/STRIKE_LEDGER.json")["pm_audit_rejections"]), 3)


if __name__ == "__main__":
    unittest.main()
