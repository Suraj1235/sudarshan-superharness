#!/usr/bin/env python3
"""TaskWorkspace phase model, init/resume/abort, budget, tag-phase, ports and CLI behavior."""

import json
import os
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from legacy_fixtures import (
    GIT,
    fill_dag,
    fill_gate0,
    fill_gate1,
    fill_gate2,
    fill_gate3,
    fill_ui_spec,
    git,
    init_git_repo,
    make_fake_tool,
    make_temp_dir,
    new_workspace,
    read_json,
    read_lock,
    read_log,
    run_cli,
    set_lock_fields,
    write_json,
    write_text,
)
import taskmanager
from taskmanager import PhaseTransitionError, SwarmLockActive, SwarmLockMissing, TaskManagerError, TaskWorkspace


def signals(root):
    return [event["signal"] for event in TaskWorkspace(root, echo=None).read_events()]


class PhaseModelTests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self, "Build a dashboard UI with a REST API")

    def test_gate_zero_advances_phase_zero_only(self):
        fill_gate0(self.root)
        result = self.ws.check_gate("0")
        self.assertEqual(result.advanced_to, "phase_1_contract")
        lock = read_lock(self.root)
        self.assertEqual(lock["phase"], "phase_1_contract")
        self.assertIn("0", lock["gates_passed"])
        set_lock_fields(self.root, phase="phase_3_cicd")
        self.assertIsNone(self.ws.check_gate("0").advanced_to)
        self.assertEqual(read_lock(self.root)["phase"], "phase_3_cicd")

    def test_advance_phase_false_records_without_moving(self):
        fill_gate0(self.root)
        result = self.ws.check_gate("0", advance_phase=False)
        self.assertIsNone(result.advanced_to)
        lock = read_lock(self.root)
        self.assertEqual(lock["phase"], "phase_0_research")
        self.assertEqual(lock["gates_passed"], ["0"])

    def test_phase_one_needs_every_contract_gate(self):
        set_lock_fields(self.root, phase="phase_1_contract", gates_passed=["0"])
        fill_gate1(self.root)
        fill_gate2(self.root)
        fill_gate3(self.root)
        fill_ui_spec(self.root)
        for gate in ("1", "2", "3", "ui-spec"):
            result = self.ws.check_gate(gate)
            self.assertTrue(result.passed, result.checks)
            self.assertIsNone(result.advanced_to)
        set_lock_fields(self.root, frontend_only=True)
        result = self.ws.check_gate("dag")
        self.assertTrue(result.passed, result.checks)
        self.assertEqual(result.advanced_to, "phase_2_execution")
        self.assertEqual(read_lock(self.root)["phase"], "phase_2_execution")

    def test_gate_four_required_unless_frontend_only(self):
        set_lock_fields(self.root, phase="phase_1_contract", gates_passed=["0", "1", "2", "3", "ui-spec"])
        fill_dag(self.root)
        self.assertIsNone(self.ws.check_gate("dag").advanced_to)
        self.assertEqual(read_lock(self.root)["phase"], "phase_1_contract")
        self.assertEqual(self.ws.check_gate("4", frontend_only=True).advanced_to, "phase_2_execution")

    def test_failed_gate_is_removed_from_gates_passed(self):
        fill_gate0(self.root)
        self.ws.check_gate("0", advance_phase=False)
        write_json(self.root, "STRICT_CONSTRAINTS.json", [])
        self.ws.check_gate("0", advance_phase=False)
        self.assertEqual(read_lock(self.root)["gates_passed"], [])

    def test_update_phase_rules(self):
        with self.assertRaises(PhaseTransitionError):
            self.ws.update_phase("phase_1_contract")  # gate 0 has not passed
        with self.assertRaises(PhaseTransitionError):
            self.ws.update_phase("phase_3_cicd")
        with self.assertRaises(PhaseTransitionError):
            self.ws.update_phase("not_a_phase")
        self.ws.update_phase("phase_0_research")  # same phase is allowed
        set_lock_fields(self.root, phase="phase_2_execution")
        self.ws.update_phase("phase_3_cicd")
        self.ws.update_phase("phase_4_integration")
        with self.assertRaises(PhaseTransitionError):
            self.ws.update_phase("phase_2_execution")
        self.ws.update_phase("halted")
        lock = read_lock(self.root)
        self.assertEqual((lock["phase"], lock["halted_from_phase"]), ("halted", "phase_4_integration"))
        with self.assertRaises(PhaseTransitionError):
            self.ws.update_phase("phase_5_delivery")
        self.ws.update_phase("phase_5_delivery", force=True)
        self.ws.update_phase("completed")
        self.assertEqual(read_lock(self.root)["phase"], "completed")

    def test_update_phase_without_lock(self):
        os.remove(os.path.join(self.root, ".swarm_lock"))
        with self.assertRaises(SwarmLockMissing):
            self.ws.update_phase("halted")

    def test_cli_update_phase_and_force(self):
        result = run_cli("taskmanager.py", "--workspace", self.root, "--update-phase", "phase_5_delivery")
        self.assertEqual(result.returncode, 1, result.stdout)
        result = run_cli("taskmanager.py", "--workspace", self.root, "--update-phase", "phase_5_delivery", "--force")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(read_lock(self.root)["phase"], "phase_5_delivery")


class InitTests(unittest.TestCase):
    def test_init_writes_lock_fields_and_refuses_live_lock(self):
        ws, root = new_workspace(self, "Build a landing page with React", frontend_only=True)
        lock = read_lock(root)
        self.assertTrue(lock["frontend_only"])
        self.assertTrue(lock["session_id"].startswith("session_"))
        self.assertEqual(lock["gates_passed"], [])
        with self.assertRaises(SwarmLockActive):
            ws.init("Build something else")

    def test_reinit_with_force_or_stale_lock_preserves_identity(self):
        ws, root = new_workspace(self)
        set_lock_fields(root, created_at=1000, session_id="session_keep", phase="phase_1_contract",
                        gates_passed=["0"])
        result = ws.init("Build a todo REST API with auth", force=True)
        lock = read_lock(root)
        self.assertTrue(result["reinit"])
        self.assertEqual((lock["created_at"], lock["session_id"], lock["phase"], lock["gates_passed"]),
                         (1000, "session_keep", "phase_1_contract", ["0"]))
        set_lock_fields(root, last_active_timestamp=int(time.time()) - 5000)
        ws.init("Build a todo REST API with auth")  # stale lock: no --force needed
        self.assertEqual(read_lock(root)["created_at"], 1000)

    def test_terminal_lock_starts_a_new_session(self):
        ws, root = new_workspace(self)
        set_lock_fields(root, created_at=1000, session_id="session_old", phase="completed",
                        last_active_timestamp=int(time.time()) - 600)
        ws.init("Build a todo REST API with auth")
        lock = read_lock(root)
        self.assertEqual(lock["phase"], "phase_0_research")
        self.assertNotEqual(lock["created_at"], 1000)

    def test_blocked_swarm_needs_force(self):
        ws, root = new_workspace(self)
        set_lock_fields(root, last_active_timestamp=int(time.time()) - 5000)
        ws.merge_blackboard({"blocker_type": "12_strike"}, status="BLOCKED_AWAITING_HUMAN")
        with self.assertRaises(SwarmLockActive):
            ws.init("again")
        ws.init("again", force=True)
        self.assertEqual(read_json(root, "enterprise_state/BLACKBOARD_STATUS.json")["status"], "IDLE")

    def test_cli_boot_payload_markers_and_refusal(self):
        root = make_temp_dir(self)
        result = run_cli("taskmanager.py", "--workspace", root, "--skip-preflight", "--init", "Build a todo REST API")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        out = result.stdout
        self.assertIn(" BOOT PAYLOAD (pass this to your Orchestrator spawn):", out)
        self.assertIn("BOOT SEQUENCE: Read SUDARSHAN.md immediately.", out)
        self.assertIn("Execute Phase 0 (Recon Engine), then proceed through all gates.", out)
        self.assertIn("**Task Manager Protocol: Acknowledged.**", out)
        self.assertIn("*Ready to spawn Swarm.*", out)
        again = run_cli("taskmanager.py", "--workspace", root, "--skip-preflight", "--init", "Build a todo REST API")
        self.assertEqual(again.returncode, 1)
        self.assertIn("already running", again.stdout)
        forced = run_cli("taskmanager.py", "--workspace", root, "--skip-preflight", "--force", "--init", "Build it")
        self.assertEqual(forced.returncode, 0, forced.stdout)


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self)
        baton = read_json(self.root, "enterprise_state/BATON_STATE.json")
        baton.update({"status": "HALTED", "current_phase": "phase_3_cicd", "completed_nodes": ["N1"],
                      "pending_nodes": ["N2"], "relay_count": 2})
        write_json(self.root, "enterprise_state/BATON_STATE.json", baton)
        set_lock_fields(self.root, phase="phase_3_cicd", created_at=1234, session_id="session_x")

    def test_idle_baton_has_nothing_to_resume(self):
        baton = read_json(self.root, "enterprise_state/BATON_STATE.json")
        baton["status"] = "IDLE"
        write_json(self.root, "enterprise_state/BATON_STATE.json", baton)
        self.assertEqual(self.ws.resume()["status"], "idle")

    def test_resume_keeps_identity_and_counts_relays(self):
        result = self.ws.resume()
        self.assertEqual((result["status"], result["exit_code"], result["relay_count"]), ("resumed", 0, 3))
        lock = read_lock(self.root)
        self.assertEqual((lock["created_at"], lock["session_id"], lock["phase"]), (1234, "session_x", "phase_3_cicd"))
        baton = read_json(self.root, "enterprise_state/BATON_STATE.json")
        self.assertEqual((baton["status"], baton["completed_nodes"]), ("RESUMED", ["N1"]))
        self.assertIn("SUPER_PROMPT_MUTATIONS.json", result["payload"])

    def test_invalid_baton_phase_uses_lock_phase(self):
        baton = read_json(self.root, "enterprise_state/BATON_STATE.json")
        baton["current_phase"] = "Phase 2"
        write_json(self.root, "enterprise_state/BATON_STATE.json", baton)
        result = self.ws.resume()
        self.assertEqual(result["phase"], "phase_3_cicd")
        self.assertTrue(result["warnings"])

    def test_blocked_swarm_exits_2_until_human_input(self):
        self.ws.merge_blackboard({"blocker_type": "cli_failure", "blocker_description": "x"},
                                 status="BLOCKED_AWAITING_HUMAN")
        os.remove(os.path.join(self.root, "isolated_tasks", "HUMAN_INPUT.txt"))
        self.assertEqual(self.ws.resume()["exit_code"], 2)
        secret = "STRIPE_SECRET_KEY=sk_test_abcdefghijklmnopqrstuvwxyz0123"
        write_text(self.root, "isolated_tasks/HUMAN_INPUT.txt", f"Use this key: {secret}\n")
        result = self.ws.resume()
        self.assertEqual(result["status"], "resumed")
        self.assertIn(secret, result["human_input"])
        self.assertNotIn("abcdefghijklmnop", result["payload"])
        self.assertNotIn("abcdefghijklmnop", result["human_input_preview"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "isolated_tasks", "HUMAN_INPUT.txt")))
        board = read_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json")
        self.assertEqual(board["status"], "RESOLVED")
        self.assertEqual(board["last_blocker"]["type"], "cli_failure")

    def test_cli_resume_never_prints_the_secret(self):
        self.ws.merge_blackboard({"blocker_type": "12_strike"}, status="BLOCKED_AWAITING_HUMAN")
        write_text(self.root, "isolated_tasks/HUMAN_INPUT.txt", "token=abcdefghijklmnopqrstuvwxyz123456\n")
        result = run_cli("taskmanager.py", "--workspace", self.root, "--skip-preflight", "--resume")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", result.stdout)
        events = json.dumps(TaskWorkspace(self.root, echo=None).read_events())
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", events)

    def test_cli_blocked_resume_exits_2(self):
        self.ws.merge_blackboard({"blocker_type": "pm_rejections"}, status="BLOCKED_AWAITING_HUMAN")
        result = run_cli("taskmanager.py", "--workspace", self.root, "--skip-preflight", "--resume")
        self.assertEqual(result.returncode, 2, result.stdout)

    def test_halted_swarm_exits_2(self):
        self.ws.update_phase("halted")
        result = self.ws.resume()
        self.assertEqual((result["status"], result["exit_code"]), ("halted", 2))

    def test_stale_resume_lock_is_recovered(self):
        lock_path = os.path.join(self.root, ".resume_lock")
        with open(lock_path, "w", encoding="utf-8") as handle:
            handle.write(f"999999:{int((time.time() - 301) * 1000)}:dead")
        self.assertEqual(self.ws.resume()["status"], "resumed")
        self.assertFalse(os.path.exists(lock_path))

    def test_live_resume_lock_blocks(self):
        lock_path = os.path.join(self.root, ".resume_lock")
        token = taskmanager._acquire_resume_lock(path=lock_path)
        self.addCleanup(taskmanager._release_resume_lock, token, lock_path)
        self.assertIsNone(taskmanager._acquire_resume_lock(timeout_seconds=0.3, path=lock_path))
        with mock.patch.object(taskmanager, "_acquire_resume_lock", return_value=None):
            with self.assertRaises(taskmanager.ResumeLockBusy):
                self.ws.resume()
        result = run_cli("taskmanager.py", "--workspace", self.root, "--skip-preflight", "--resume", timeout=120)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Another --resume", result.stdout)

    def test_respawn_callback_controls_the_commit(self):
        result = self.ws.resume(respawn=lambda payload: False)
        self.assertEqual(result["status"], "respawn_failed")
        self.assertEqual(read_json(self.root, "enterprise_state/BATON_STATE.json")["status"], "HALTED")
        seen = []
        result = self.ws.resume(respawn=lambda payload: seen.append(payload) or True)
        self.assertEqual(result["status"], "resumed")
        self.assertEqual(seen, [result["payload"]])


class AbortAndBudgetTests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self, model_id="gpt-4o")

    def test_abort_keeps_metadata(self):
        board = read_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json")
        board["metadata"]["budget"]["max_session_token_burn_usd"] = 42.0
        board["metadata"]["model_pricing"] = {"in": 1, "out": 2, "name": "Live"}
        board["status"] = "BLOCKED_AWAITING_HUMAN"
        write_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json", board)
        self.ws.abort()
        self.assertFalse(os.path.exists(os.path.join(self.root, ".swarm_lock")))
        board = read_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json")
        self.assertEqual(board["status"], "IDLE")
        self.assertEqual(board["metadata"]["budget"]["max_session_token_burn_usd"], 42.0)
        self.assertEqual(board["metadata"]["model_pricing"]["name"], "Live")
        self.assertEqual(board["metadata"]["model"], "gpt-4o")

    def _spend(self, amount):
        ledger = read_json(self.root, "enterprise_state/STRIKE_LEDGER.json")
        ledger["total_session_cost_usd"] = amount
        write_json(self.root, "enterprise_state/STRIKE_LEDGER.json", ledger)

    def test_budget_states_and_hard_kill_flag(self):
        self._spend(1.0)
        self.assertEqual(self.ws.check_budget()["status"], "OK")
        self._spend(8.5)
        self.assertEqual(self.ws.check_budget()["status"], "WARNING")
        self._spend(12.0)
        exceeded = self.ws.check_budget()
        self.assertEqual((exceeded["status"], exceeded["exit_code"]), ("EXCEEDED", 3))
        board = read_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json")
        board["metadata"]["budget"]["hard_kill_on_exceed"] = False
        write_json(self.root, "enterprise_state/BLACKBOARD_STATUS.json", board)
        soft = self.ws.check_budget()
        self.assertEqual((soft["status"], soft["exit_code"], soft["exceeded"]), ("WARNING", 0, True))
        result = run_cli("taskmanager.py", "--workspace", self.root, "--check-budget")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("[SYSTEM: BUDGET_WARNING]", result.stdout)
        self.assertIn("BUDGET_EXCEEDED", signals(self.root))

    def test_record_cost_validation_and_invoice_model(self):
        for bad in ("-5", "1.5", "lots"):
            result = run_cli("taskmanager.py", "--workspace", self.root, "--record-cost", "phase_2", "grunt", bad, "10")
            self.assertEqual(result.returncode, 1, bad)
        with self.assertRaises(ValueError):
            self.ws.record_cost("phase_2", "grunt", -1, 10)
        self.ws.record_cost("phase_2", "grunt", 1_000_000, 0)
        self.assertEqual(read_json(self.root, "enterprise_state/STRIKE_LEDGER.json")["total_session_cost_usd"], 5.0)
        self.assertEqual(self.ws.invoice()["total_cost_usd"], 5.0)
        recomputed = self.ws.invoice(model="gpt-4o-mini")
        self.assertEqual(recomputed["total_cost_usd"], 0.15)
        result = run_cli("taskmanager.py", "--workspace", self.root, "--invoice", "--model", "gpt-4o-mini")
        self.assertIn("GPT-4o Mini", result.stdout)

    def test_record_search_limit(self):
        manifest = read_json(self.root, "enterprise_state/RESEARCH_MANIFEST.json")
        manifest["search_query_count"] = 39
        write_json(self.root, "enterprise_state/RESEARCH_MANIFEST.json", manifest)
        result = run_cli("taskmanager.py", "--workspace", self.root, "--record-search")
        self.assertEqual(result.returncode, 1)
        self.assertIn("[SYSTEM: PHASE_0_SEARCH_LIMIT_HIT]", result.stdout)
        self.assertIn("PHASE_0_SEARCH_LIMIT_HIT", signals(self.root))

    def test_status_reports_phase_grace(self):
        set_lock_fields(self.root, phase="phase_5_delivery", last_active_timestamp=int(time.time()) - 1200)
        self.assertFalse(self.ws.status()["lock"]["zombie"])
        set_lock_fields(self.root, phase="phase_2_execution")
        self.assertTrue(self.ws.status()["lock"]["zombie"])


@unittest.skipIf(GIT is None, "git is not installed")
class TagPhaseTests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self)

    def test_outside_a_repo_fails(self):
        with self.assertRaises(TaskManagerError):
            self.ws.tag_phase(0)
        result = run_cli("taskmanager.py", "--workspace", self.root, "--tag-phase", "0")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not inside a git repository", result.stdout)

    def test_commits_only_phase_files_and_tags(self):
        init_git_repo(self.root)
        write_text(self.root, ".gitignore", ".env\nisolated_tasks/\n.swarm_lock\nAUTOPSY.md\n")
        write_text(self.root, "src/app.py", "print('unrelated work')\n")
        git(self.root, "add", "src/app.py")
        write_text(self.root, "RESEARCH_CACHE/SRC-001-notes.md", "# notes\n")
        result = run_cli("taskmanager.py", "--workspace", self.root, "--tag-phase", "0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(git(self.root, "tag", "--list").stdout.strip(), "sudarshan/phase0-complete")
        committed = git(self.root, "show", "--name-only", "--format=", "HEAD").stdout.split()
        self.assertIn("enterprise_state/JIRA_DAG.json", committed)
        self.assertIn("RESEARCH_CACHE/SRC-001-notes.md", committed)
        self.assertNotIn("src/app.py", committed)
        self.assertNotIn("AUTOPSY.md", committed)
        self.assertIn("AUTOPSY.md (ignored by .gitignore)", result.stdout)
        self.assertNotIn(".swarm_lock", committed)
        self.assertFalse(any(name.startswith("isolated_tasks/") for name in committed))
        self.assertIn("A  src/app.py", git(self.root, "status", "--short").stdout)
        again = run_cli("taskmanager.py", "--workspace", self.root, "--tag-phase", "0")
        self.assertEqual(again.returncode, 1)
        self.assertIn("already exists", again.stdout)
        second = self.ws.tag_phase(1)
        self.assertFalse(second["committed"])
        self.assertEqual(second["tag"], "sudarshan/phase1-complete")

    def test_corrupt_core_file_blocks_tagging(self):
        init_git_repo(self.root)
        write_text(self.root, "enterprise_state/JIRA_DAG.json", "{broken")
        with self.assertRaises(TaskManagerError) as ctx:
            self.ws.tag_phase(0)
        self.assertIn("JIRA_DAG.json", str(ctx.exception))
        self.assertEqual(git(self.root, "tag", "--list").stdout.strip(), "")


class CleanupPortsTests(unittest.TestCase):
    def setUp(self):
        self.ws, self.root = new_workspace(self)
        self.bin = os.path.join(make_temp_dir(self), "bin")
        self.log = os.path.join(self.bin, "npx.jsonl")

    def test_busy_port_after_cleanup_exits_1(self):
        make_fake_tool(self.bin, "npx", log_path=self.log)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        with mock.patch.dict(os.environ, {"PATH": self.bin}):
            result = self.ws.cleanup_ports([port])
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["busy"], [port])
        self.assertEqual(read_log(self.log)[0]["argv"], ["--yes", "kill-port@2", str(port)])

    def test_kill_failures_are_reported(self):
        make_fake_tool(self.bin, "npx", exit_code=1, stdout="kill failed")
        with mock.patch.dict(os.environ, {"PATH": self.bin}):
            result = self.ws.cleanup_ports([1])
        self.assertFalse(result["ports"][1]["killed"])
        self.assertTrue(result["ports"][1]["error"])

    def test_cli_runs_kill_port_for_every_dev_port(self):
        make_fake_tool(self.bin, "npx", log_path=self.log)
        result = run_cli("taskmanager.py", "--workspace", self.root, "--cleanup-ports",
                         env={"PATH": self.bin + os.pathsep + os.environ.get("PATH", "")})
        ports = sorted(int(call["argv"][-1]) for call in read_log(self.log))
        self.assertEqual(ports, [3000, 3001, 4000, 5000, 5173, 8000])
        busy = [port for port, hosts in self.ws.port_status().items() if "in_use" in hosts.values()]
        self.assertEqual(result.returncode, 1 if busy else 0, result.stdout)

    def test_missing_npx_is_reported(self):
        os.makedirs(self.bin, exist_ok=True)
        with mock.patch.dict(os.environ, {"PATH": self.bin}):
            result = self.ws.cleanup_ports([1])
        self.assertIn("npx unavailable", result["ports"][1]["error"])


class EventLogTests(unittest.TestCase):
    def test_events_have_the_documented_shape(self):
        ws, root = new_workspace(self)
        ws.emit("TEST_SIGNAL", "detail text")
        events = ws.read_events()
        self.assertEqual(set(events[-1]), {"timestamp", "signal", "source", "detail"})
        self.assertEqual((events[-1]["signal"], events[-1]["source"]), ("TEST_SIGNAL", "taskmanager"))

    def test_parallel_info_cli_and_unscheduled_exit(self):
        ws, root = new_workspace(self)
        fill_dag(root)
        result = run_cli("taskmanager.py", "--workspace", root, "--parallel-info")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["parallel_batches"], [["N1"], ["N2", "N3"]])
        self.assertEqual(payload["estimated_speedup"], 1.5)
        performance = read_json(root, "enterprise_state/BLACKBOARD_STATUS.json")["metadata"]["performance"]
        self.assertEqual(performance["max_parallelism"], 2)
        fill_dag(root, [{"id": "A", "dependencies": ["B"]}, {"id": "B", "dependencies": ["A"]}])
        self.assertEqual(run_cli("taskmanager.py", "--workspace", root, "--parallel-info").returncode, 1)



class _Healthz(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server API
        self.send_response(200 if self.path == "/healthz" else 404)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, *args):
        pass


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.root = make_temp_dir(self)
        self.bin = os.path.join(make_temp_dir(self), "bin")
        make_fake_tool(self.bin, "node", stdout="v20.0.0")
        make_fake_tool(self.bin, "docker")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Healthz)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.env = {"PATH": self.bin + os.pathsep + os.environ.get("PATH", ""),
                    "SEARXNG_URL": f"http://127.0.0.1:{self.server.server_address[1]}"}

    def test_preflight_passes_and_budget_halt_needs_force(self):
        result = run_cli("taskmanager.py", "--workspace", self.root, "--preflight", env=self.env)
        self.assertEqual(result.returncode, 0, result.stdout)
        ok = run_cli("taskmanager.py", "--workspace", self.root, "--init", "Build a todo API", env=self.env)
        self.assertEqual(ok.returncode, 0, ok.stdout)
        ledger = read_json(self.root, "enterprise_state/STRIKE_LEDGER.json")
        ledger["total_session_cost_usd"] = 50.0
        write_json(self.root, "enterprise_state/STRIKE_LEDGER.json", ledger)
        self.assertEqual(run_cli("taskmanager.py", "--workspace", self.root, "--preflight", env=self.env).returncode, 3)
        refused = run_cli("taskmanager.py", "--workspace", self.root, "--init", "Build a todo API", env=self.env)
        self.assertEqual(refused.returncode, 3, refused.stdout)
        forced = run_cli("taskmanager.py", "--workspace", self.root, "--force", "--init", "Build a todo API",
                         env=self.env)
        self.assertEqual(forced.returncode, 0, forced.stdout)

    def test_missing_dependency_exits_1(self):
        env = dict(self.env, SEARXNG_URL="http://127.0.0.1:9")
        result = run_cli("taskmanager.py", "--workspace", self.root, "--preflight", env=env)
        self.assertEqual(result.returncode, 1)
        self.assertIn("SearXNG NOT REACHABLE", result.stdout)
        with mock.patch.dict(os.environ, {"PATH": self.bin, "SEARXNG_URL": "file:///etc/passwd"}):
            report = TaskWorkspace(self.root, echo=None).preflight()
        self.assertEqual(report["exit_code"], 1)
        self.assertIn("http(s)", dict((label, detail) for label, _ok, detail in report["checks"])["SearXNG"])


if __name__ == "__main__":
    unittest.main()
