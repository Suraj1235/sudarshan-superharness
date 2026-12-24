#!/usr/bin/env python3
"""The six HEARTBEAT.md checks with a fake HostHooks."""

import os
import unittest
from unittest import mock

from heartbeat_daemon import HeartbeatDaemon, is_active_orchestrator
from legacy_fixtures import FakeHost, new_workspace, read_json, set_lock_fields, write_json
from taskmanager import TaskWorkspace

NOW = 2_000_000_000
ORCHESTRATOR = {"agent_id": "orch-1", "role": "orchestrator", "status": "running"}
GRUNT = {"agent_id": "g-1", "role": "grunt", "status": "running"}


def signals(root):
    return [event["signal"] for event in TaskWorkspace(root, echo=None).read_events()]


class HeartbeatTestCase(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self)
        set_lock_fields(self.root, last_active_timestamp=NOW - 10, created_at=NOW - 100, phase="phase_2_execution")

    def daemon(self, host=None):
        return HeartbeatDaemon(self.root, host, echo=None)

    def board(self):
        return read_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json")

    def set_baton(self, **fields):
        baton = read_json(self.root, "enterprise_state/BATON_STATE.json")
        baton.update(fields)
        write_json(self.root, "enterprise_state/BATON_STATE.json", baton)


class ZombiePruneTests(HeartbeatTestCase):
    def test_stale_lock_is_pruned_through_the_host(self):
        set_lock_fields(self.root, last_active_timestamp=NOW - 1000)
        host = FakeHost([GRUNT])
        result = self.daemon(host).check_zombie_prune(NOW)
        self.assertEqual(result["action"], "pruned")
        self.assertEqual(host.kill_all_calls, 1)
        self.assertFalse(os.path.exists(os.path.join(self.root, ".swarm_lock")))
        self.assertIn("ZOMBIE_PRUNED", signals(self.root))

    def test_phase_grace_periods(self):
        set_lock_fields(self.root, last_active_timestamp=NOW - 1000, phase="phase_5_delivery")
        self.assertEqual(self.daemon(FakeHost()).check_zombie_prune(NOW)["action"], "none")
        set_lock_fields(self.root, last_active_timestamp=NOW - 120, phase="completed")
        self.assertEqual(self.daemon(FakeHost()).check_zombie_prune(NOW)["action"], "pruned")

    def test_active_orchestrator_prevents_prune(self):
        set_lock_fields(self.root, last_active_timestamp=NOW - 1000)
        host = FakeHost([ORCHESTRATOR])
        self.assertEqual(self.daemon(host).check_zombie_prune(NOW)["action"], "skipped")
        self.assertEqual(host.kill_all_calls, 0)

    def test_without_host_the_lock_is_still_pruned(self):
        set_lock_fields(self.root, last_active_timestamp=NOW - 1000)
        result = self.daemon().check_zombie_prune(NOW)
        self.assertEqual(result["action"], "pruned")
        self.assertIn("nothing killed", result["detail"])

    def test_kill_failure_keeps_the_lock(self):
        set_lock_fields(self.root, last_active_timestamp=NOW - 1000)
        host = FakeHost()
        host.kill_all_subagents = mock.Mock(side_effect=RuntimeError("host down"))
        self.assertEqual(self.daemon(host).check_zombie_prune(NOW)["action"], "kill_failed")
        self.assertTrue(os.path.exists(os.path.join(self.root, ".swarm_lock")))


class TouchTests(HeartbeatTestCase):
    def test_touch_when_orchestrator_is_active(self):
        result = self.daemon(FakeHost([ORCHESTRATOR, GRUNT])).check_heartbeat_touch(NOW)
        self.assertEqual(result["action"], "touched")
        self.assertEqual(read_json(self.root, ".swarm_lock")["last_active_timestamp"], NOW)

    def test_no_touch_for_finished_or_missing_orchestrators(self):
        done = dict(ORCHESTRATOR, status="done")
        self.assertEqual(self.daemon(FakeHost([done, GRUNT])).check_heartbeat_touch(NOW)["action"], "none")
        self.assertEqual(self.daemon().check_heartbeat_touch(NOW)["action"], "skipped")
        self.assertEqual(read_json(self.root, ".swarm_lock")["last_active_timestamp"], NOW - 10)
        self.assertTrue(is_active_orchestrator({"name": "Chief Orchestrator"}))
        self.assertFalse(is_active_orchestrator({"role": "grunt"}))


class RelayWatchdogTests(HeartbeatTestCase):
    def test_waits_thirty_seconds(self):
        self.set_baton(status="RELAY_PENDING", metadata={"relay_pending_since": NOW - 10})
        self.assertEqual(self.daemon(FakeHost()).check_relay_baton(NOW)["action"], "waiting")

    def test_respawns_with_resume_payload(self):
        self.set_baton(status="RELAY_PENDING", metadata={"relay_pending_since": NOW - 40})
        human_input = os.path.join(self.root, "isolated_tasks", "HUMAN_INPUT.txt")
        with open(human_input, "w", encoding="utf-8") as handle:
            handle.write("Prefer Postgres over SQLite.\n")
        host = FakeHost([GRUNT])
        result = self.daemon(host).check_relay_baton(NOW)
        self.assertEqual(result["action"], "respawned")
        self.assertEqual(len(host.respawn_payloads), 1)
        self.assertIn("RESUME SEQUENCE", host.respawn_payloads[0])
        self.assertIn("SUPER_PROMPT_MUTATIONS.json", host.respawn_payloads[0])
        self.assertEqual(read_json(self.root, "enterprise_state/BATON_STATE.json")["status"], "RESUMED")
        self.assertEqual(read_json(self.root, ".swarm_lock")["last_active_timestamp"], NOW)
        self.assertIn("RELAY_BATON", signals(self.root))
        with open(human_input, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "Prefer Postgres over SQLite.\n")

    def test_host_without_respawn_gets_a_throttled_signal(self):
        self.set_baton(status="RELAY_PENDING", metadata={"relay_pending_since": NOW - 40})
        host = FakeHost(with_respawn=False)
        daemon = self.daemon(host)
        self.assertEqual(daemon.check_relay_baton(NOW)["action"], "signaled")
        self.assertEqual(daemon.check_relay_baton(NOW + 10)["action"], "waiting")
        self.assertEqual(daemon.check_relay_baton(NOW + 41)["action"], "signaled")
        self.assertEqual(daemon.check_relay_baton(NOW + 82)["action"], "signaled")
        self.assertEqual(daemon.check_relay_baton(NOW + 123)["action"], "exhausted")
        self.assertEqual(signals(self.root).count("RELAY_BATON"), 3)
        self.assertEqual(read_json(self.root, "enterprise_state/BATON_STATE.json")["status"], "RELAY_PENDING")

    def test_failed_respawn_keeps_the_baton_pending(self):
        self.set_baton(status="RELAY_PENDING", metadata={"relay_pending_since": NOW - 40})
        result = self.daemon(FakeHost(respawn_result=False)).check_relay_baton(NOW)
        self.assertEqual(result["action"], "respawn_failed")
        self.assertEqual(read_json(self.root, "enterprise_state/BATON_STATE.json")["status"], "RELAY_PENDING")

    def test_active_orchestrator_or_blocked_swarm_skips(self):
        self.set_baton(status="RELAY_PENDING", metadata={"relay_pending_since": NOW - 40})
        self.assertEqual(self.daemon(FakeHost([ORCHESTRATOR])).check_relay_baton(NOW)["action"], "none")
        self.ws.merge_blackboard({"blocker_type": "captcha"}, status="BLOCKED_AWAITING_HUMAN")
        self.assertEqual(self.daemon(FakeHost()).check_relay_baton(NOW)["action"], "blocked")


class BudgetWatchdogTests(HeartbeatTestCase):
    def spend(self, amount):
        ledger = read_json(self.root, "enterprise_state/STRIKE_LEDGER.json")
        ledger["total_session_cost_usd"] = amount
        write_json(self.root, "enterprise_state/STRIKE_LEDGER.json", ledger)

    def test_exceeded_budget_kills_and_halts_once(self):
        self.spend(15.0)
        host = FakeHost([ORCHESTRATOR, GRUNT])
        daemon = self.daemon(host)
        result = daemon.check_budget(NOW)
        self.assertEqual(result["action"], "halted")
        self.assertEqual(host.kill_all_calls, 1)
        lock = read_json(self.root, ".swarm_lock")
        self.assertEqual((lock["phase"], lock["halted_from_phase"]), ("halted", "phase_2_execution"))
        self.assertEqual(self.board()["status"], "BUDGET_EXCEEDED")
        self.assertEqual(self.board()["metadata"]["budget"]["max_session_token_burn_usd"], 10.0)
        self.assertEqual(read_json(self.root, "enterprise_state/BATON_STATE.json")["status"], "HALTED")
        self.assertEqual(daemon.check_budget(NOW + 30)["action"], "already_halted")
        self.assertEqual(signals(self.root).count("BUDGET_EXCEEDED"), 1)

    def test_warning_is_emitted_once_and_never_hides_a_block(self):
        self.spend(8.5)
        self.ws.merge_blackboard({"blocker_type": "12_strike"}, status="BLOCKED_AWAITING_HUMAN")
        daemon = self.daemon()
        self.assertEqual(daemon.check_budget(NOW)["action"], "warned")
        self.assertEqual(daemon.check_budget(NOW + 30)["action"], "warning_active")
        self.assertEqual(self.board()["status"], "BLOCKED_AWAITING_HUMAN")
        self.assertEqual(signals(self.root).count("BUDGET_WARNING"), 1)

    def test_soft_budget_does_not_halt(self):
        self.spend(15.0)
        board = self.board()
        board["metadata"]["budget"]["hard_kill_on_exceed"] = False
        write_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json", board)
        host = FakeHost([GRUNT])
        self.assertEqual(self.daemon(host).check_budget(NOW)["action"], "warned")
        self.assertEqual(host.kill_all_calls, 0)
        self.assertEqual(read_json(self.root, ".swarm_lock")["phase"], "phase_2_execution")


class HourlyStatusTests(HeartbeatTestCase):
    def test_hourly_update_is_persisted_between_daemons(self):
        set_lock_fields(self.root, created_at=NOW - 4000)
        self.assertEqual(self.daemon().check_hourly_status(NOW)["action"], "emitted")
        self.assertEqual(self.daemon().check_hourly_status(NOW + 60)["action"], "not_due")
        state = read_json(self.root, "enterprise_state/.heartbeat_state.json")
        self.assertEqual(state["last_hourly_update"], NOW)
        result = self.daemon().check_hourly_status(NOW + 3600)
        self.assertEqual(result["action"], "emitted")
        self.assertIn("phase=phase_2_execution", result["detail"])
        self.assertEqual(signals(self.root).count("HOURLY_UPDATE"), 2)

    def test_stalled_live_status_is_flagged(self):
        set_lock_fields(self.root, created_at=NOW - 4000)
        live = read_json(self.root, "isolated_tasks/live_status.json")
        live["timestamp"] = NOW - 7200
        write_json(self.root, "isolated_tasks/live_status.json", live)
        self.assertIn("may be stalled", self.daemon().check_hourly_status(NOW)["detail"])


class PhaseTimeoutTests(HeartbeatTestCase):
    def test_phase_zero_timeout_fires_once(self):
        set_lock_fields(self.root, phase="phase_0_research", created_at=NOW - 4000)
        daemon = self.daemon()
        self.assertEqual(daemon.check_phase_timeout(NOW)["action"], "timeout")
        self.assertEqual(daemon.check_phase_timeout(NOW + 30)["action"], "already_signaled")
        board = self.board()
        self.assertEqual((board["status"], board["event"]), ("PHASE_TIMEOUT", "[SYSTEM: PHASE_TIMEOUT]"))
        self.assertEqual(board["affected"], [])
        self.assertEqual(signals(self.root).count("PHASE_TIMEOUT"), 1)

    def test_other_phases_and_young_sessions_are_ignored(self):
        set_lock_fields(self.root, phase="phase_1_contract", created_at=NOW - 4000)
        self.assertEqual(self.daemon().check_phase_timeout(NOW)["action"], "none")
        set_lock_fields(self.root, phase="phase_0_research", created_at=NOW - 100)
        self.assertEqual(self.daemon().check_phase_timeout(NOW)["action"], "none")


class RunOnceTests(HeartbeatTestCase):
    def test_run_once_returns_all_checks_and_isolates_failures(self):
        daemon = self.daemon(FakeHost([ORCHESTRATOR]))
        with mock.patch.object(daemon, "check_relay_baton", side_effect=RuntimeError("boom")):
            results = daemon.run_once(current_epoch=NOW)
        self.assertEqual([r["check"] for r in results], list(HeartbeatDaemon.CHECKS))
        self.assertTrue(all(set(r) == {"check", "action", "detail"} for r in results))
        self.assertEqual(results[2]["action"], "error")
        self.assertEqual(results[1]["action"], "touched")

    def test_legacy_positional_poll_interval(self):
        daemon = HeartbeatDaemon(self.root, 7)
        self.assertEqual((daemon.poll_interval, daemon.host), (7, None))


if __name__ == "__main__":
    unittest.main()
