#!/usr/bin/env python3
"""Observer change log, persistence, HaaS branches and zombie handling."""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest


sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from legacy_fixtures import FakeHost, run_cli  # type: ignore  # noqa: E402
from observer import BRITTLE_CLI_PATTERNS, ObserverNode, insert_event_entry, matches_brittle_cli  # type: ignore  # noqa: E402
from protocol_assets import install_required_templates  # type: ignore  # noqa: E402
from safe_edit import file_lease  # type: ignore  # noqa: E402
from taskmanager import TaskWorkspace  # type: ignore  # noqa: E402


class ObserverTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        install_required_templates(self.temp_dir, overwrite=False)
        os.makedirs(os.path.join(self.temp_dir, "isolated_tasks"), exist_ok=True)
        self.enterprise_state = os.path.join(self.temp_dir, "enterprise_state")
        self.architecture = os.path.join(self.enterprise_state, "ARCHITECTURE_STATE.md")
        self.now = int(time.time())
        self._write_json(".swarm_lock", {"last_active_timestamp": self.now - 5, "created_at": self.now - 100,
                                         "session_id": "session_1", "phase": "phase_3_cicd"})

    def _write_json(self, relative_path, data):
        path = os.path.join(self.temp_dir, relative_path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)

    def _read_json(self, relative_path):
        with open(os.path.join(self.temp_dir, relative_path), "r", encoding="utf-8") as handle:
            return json.load(handle)

    def observer(self, host=None):
        return ObserverNode(self.temp_dir, host, echo=None)

    def signals(self):
        return [event["signal"] for event in TaskWorkspace(self.temp_dir, echo=None).read_events()]

    def block(self, blocker_type, description):
        board = self._read_json("enterprise_state/BLACKBOARD_STATUS.json")
        board.update({"status": "BLOCKED_AWAITING_HUMAN", "blocker_type": blocker_type,
                      "blocker_description": description, "observer_attempts": 0, "escalated_to_l1": False})
        self._write_json("enterprise_state/BLACKBOARD_STATUS.json", board)

    def ledger_with_strikes(self, descriptions):
        ledger = self._read_json("enterprise_state/STRIKE_LEDGER.json")
        ledger["strikes"] = [{"worker_id": "grunt_cli", "description": d} for d in descriptions]
        ledger["total_strikes"] = len(descriptions)
        ledger["total_staff_engineer_interventions"] = 4
        ledger["consecutive_strikes"] = {"grunt_cli": len(descriptions)}
        self._write_json("enterprise_state/STRIKE_LEDGER.json", ledger)


class ChangeLogTests(ObserverTestCase):
    def test_observer_does_not_observe_its_own_architecture_log(self):
        observer = self.observer()
        observer.update_architecture_state(observer.detect_changes())
        follow_up = observer.detect_changes()
        self.assertNotIn("ARCHITECTURE_STATE.md", [change["basename"] for change in follow_up])

    def test_hashes_persist_between_runs(self):
        first = self.observer().run_once()
        self.assertTrue(first["changes"])
        self.assertTrue(os.path.exists(os.path.join(self.enterprise_state, ".observer_state.json")))
        self.assertEqual(self.observer().run_once()["changes"], [])
        ledger = self._read_json("enterprise_state/STRIKE_LEDGER.json")
        ledger["total_strikes"] = 2
        self._write_json("enterprise_state/STRIKE_LEDGER.json", ledger)
        os.remove(os.path.join(self.enterprise_state, "UI_SPEC.json"))
        changes = self.observer().run_once()["changes"]
        self.assertEqual(sorted((c["basename"], c["type"]) for c in changes),
                         [("STRIKE_LEDGER.json", "modified"), ("UI_SPEC.json", "deleted")])

    def test_cli_once_twice_adds_one_entry(self):
        run_cli("observer.py", "--workspace", self.temp_dir, "--once")
        with open(self.architecture, encoding="utf-8") as handle:
            after_first = handle.read()
        result = run_cli("observer.py", "--workspace", self.temp_dir, "--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(self.architecture, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), after_first)

    def test_entries_go_into_the_event_log_section(self):
        self.observer().run_once()
        with open(self.architecture, encoding="utf-8") as handle:
            content = handle.read()
        section = content.index("## Known Issues & Event Log")
        footer = content.rindex("\n---\n")
        entry = content.index("- [")
        self.assertTrue(section < entry < footer, content)
        self.assertNotIn("- [", content[footer:])
        self.assertNotIn("## Observer Update", content)

    def test_insert_without_section_or_with_crlf(self):
        text = "# Title\r\n\r\n## Other\r\ntext\r\n\r\n---\r\n\r\n*footer*\r\n"
        updated = insert_event_entry(text, "- entry")
        self.assertIn("## Known Issues & Event Log\r\n\r\n- entry\r\n", updated)
        self.assertLess(updated.index("- entry"), updated.rindex("---"))
        self.assertNotIn("\n- entry\n", updated.replace("\r\n", "\r"))

    def test_non_utf8_architecture_state_is_left_untouched(self):
        with open(self.architecture, "wb") as handle:
            handle.write(b"# ARCHITECTURE\n\xff\xfe broken\n")
        observer = self.observer()
        self.assertFalse(observer.update_architecture_state(observer.detect_changes()))
        with open(self.architecture, "rb") as handle:
            self.assertEqual(handle.read(), b"# ARCHITECTURE\n\xff\xfe broken\n")

    def test_update_waits_for_the_safe_edit_lease(self):
        observer = self.observer()
        changes = observer.detect_changes()
        with open(self.architecture, encoding="utf-8") as handle:
            before = handle.read()
        done = threading.Event()
        with file_lease(self.architecture, "cartographer"):
            worker = threading.Thread(target=lambda: (observer.update_architecture_state(changes), done.set()))
            worker.start()
            time.sleep(0.3)
            with open(self.architecture, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), before)
            self.assertFalse(done.is_set())
        worker.join(timeout=10)
        self.assertTrue(done.is_set())


class HaasTests(ObserverTestCase):
    def test_macro_breaker_blocks_escalate_without_reset(self):
        for blocker in ("12_strike", "pm_rejections"):
            with self.subTest(blocker=blocker):
                self.ledger_with_strikes(["command not found: prism"] * 3)
                self.block(blocker, "ceiling hit")
                lines = []
                result = ObserverNode(self.temp_dir, echo=lines.append).check_haas_request()
                self.assertEqual(result["action"], "l1_escalation")
                self.assertTrue(any(line.startswith("[SYSTEM: L1_ESCALATION]") for line in lines))
                ledger = self._read_json("enterprise_state/STRIKE_LEDGER.json")
                self.assertEqual((ledger["total_strikes"], ledger["consecutive_strikes"]), (3, {"grunt_cli": 3}))
                board = self._read_json("enterprise_state/BLACKBOARD_STATUS.json")
                self.assertEqual((board["status"], board["escalated_to_l1"]), ("BLOCKED_AWAITING_HUMAN", True))
                self.assertEqual(self.observer().check_haas_request()["action"], "awaiting_human")
        self.assertEqual(self.signals().count("L1_ESCALATION"), 2)

    def test_brittle_cli_failure_is_relayed(self):
        self.ledger_with_strikes(["command not found: prism", "cli syntax failure", "permission denied"])
        self.block("cli_failure", "npx: command not found while starting the Prism CLI")
        lines = []
        result = ObserverNode(self.temp_dir, echo=lines.append).check_haas_request()
        self.assertEqual(result["action"], "relay_baton")
        self.assertEqual(result["workers_reset"], ["grunt_cli"])
        self.assertTrue(any(line.startswith("[SYSTEM: RELAY_BATON]") for line in lines))
        ledger = self._read_json("enterprise_state/STRIKE_LEDGER.json")
        self.assertEqual(ledger["consecutive_strikes"], {})
        self.assertEqual(len(ledger["strikes"]), 3)
        self.assertEqual(ledger["total_staff_engineer_interventions"], 4)
        baton = self._read_json("enterprise_state/BATON_STATE.json")
        self.assertEqual(baton["status"], "RELAY_PENDING")
        self.assertIsInstance(baton["metadata"]["relay_pending_since"], int)
        self.assertGreaterEqual(self._read_json(".swarm_lock")["last_active_timestamp"], self.now - 1)
        self.assertEqual(self._read_json("enterprise_state/BLACKBOARD_STATUS.json")["status"], "RESOLVED_BY_OBSERVER")
        self.assertIn("RELAY_BATON", self.signals())

    def test_cli_failure_without_known_pattern_escalates(self):
        for description in ("The client rejected the request", "User declined the OAuth consent"):
            with self.subTest(description=description):
                self.ledger_with_strikes(["x"])
                self.block("cli_failure", description)
                self.assertEqual(self.observer().check_haas_request()["action"], "l1_escalation")
                self.assertEqual(self._read_json("enterprise_state/STRIKE_LEDGER.json")["consecutive_strikes"],
                                 {"grunt_cli": 1})

    def test_pattern_list(self):
        self.assertGreaterEqual(len(BRITTLE_CLI_PATTERNS), 5)
        for text in ("bash: prism: command not found", "spawn npx ENOENT", "EACCES: permission denied",
                     "npm CLI crashed", "'npx' is not recognized as an internal or external command",
                     "error: unknown option '--fast'", "exited with code 127"):
            self.assertTrue(matches_brittle_cli(text), text)
        for text in ("client timeout", "declined", "inclined plane", "clipboard empty", None):
            self.assertFalse(matches_brittle_cli(text), text)

    def test_not_blocked_does_nothing(self):
        self.assertEqual(self.observer().check_haas_request(), {"triggered": False, "action": "none"})


class ZombieTests(ObserverTestCase):
    def test_zombie_is_reported_without_host_and_pruned_with_host(self):
        self._write_json(".swarm_lock", {"last_active_timestamp": self.now - 2000, "phase": "phase_2_execution"})
        self.assertEqual(self.observer().check_zombie_lock()["action"], "reported")
        self.assertTrue(os.path.exists(os.path.join(self.temp_dir, ".swarm_lock")))
        host = FakeHost([{"agent_id": "g1", "role": "grunt"}])
        result = self.observer(host).check_zombie_lock()
        self.assertEqual(result["action"], "pruned")
        self.assertEqual(host.kill_all_calls, 1)
        self.assertFalse(os.path.exists(os.path.join(self.temp_dir, ".swarm_lock")))

    def test_no_lock_means_inactive(self):
        os.remove(os.path.join(self.temp_dir, ".swarm_lock"))
        self.assertFalse(self.observer().run_once()["active"])


if __name__ == "__main__":
    unittest.main()
