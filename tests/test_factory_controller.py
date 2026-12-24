#!/usr/bin/env python3
"""factory_controller: config, inbox, load/resume, leases, budget shares, crash recovery, CLI."""

import io
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import factory_controller  # noqa: E402
import factory_helpers as fh  # noqa: E402
from factory_controller import (  # noqa: E402
    DEFAULT_PHASE_SHARES,
    FactoryBusyError,
    FactoryConfig,
    FactoryController,
    FactoryError,
    patterns_overlap,
    read_status,
    write_inbox,
)
from pricing import Pricing  # noqa: E402
from run_lease import RunLease  # noqa: E402

PROVIDER = {"kind": "command", "model": "m", "options": {"command": ["unused"]}}
PRICING = Pricing.from_dict({"input_per_million": "3", "output_per_million": "15"})


def config(workspace, **overrides):
    values = dict(workspace=workspace, directive="Build a tiny library.", provider_spec=PROVIDER,
                  allow_host_commands=True, worker_mode="thread", poll_interval_seconds=0.01)
    values.update(overrides)
    return FactoryConfig(**values)


def inbox(workspace):
    return sorted(os.listdir(os.path.join(workspace, ".sudarshan", "factory", "inbox")))


def events(workspace):
    with open(os.path.join(workspace, ".sudarshan", "factory", "events.jsonl"), "r", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def kinds(workspace, kind):
    return [event for event in events(workspace) if event["kind"] == kind]


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.workspace = fh.temp_dir(self)

    def test_round_trip_through_json(self):
        original = config(self.workspace, pricing=PRICING, budget_cap_usd=12, max_role_steps={"grunt": 9},
                          role_reasoning_effort={"red_team": "HIGH"}, pass_env=["CITYKIT_KEY"],
                          required_verification_commands=[["python", "-m", "pytest", "-q"]],
                          phase_budget_shares={"phase_2_execution": 0.5, "phase_3_cicd": 0.5})
        self.assertEqual(original.role_reasoning_effort, {"red_team": "high"})
        self.assertEqual(original.phase_budget_shares["phase_0_research"], 0.0)
        data = json.loads(json.dumps(original.to_dict()))
        self.assertEqual(FactoryConfig.from_dict(data), original)
        self.assertEqual(FactoryConfig(workspace=self.workspace, directive="x", provider_spec=PROVIDER)
                         .phase_budget_shares, DEFAULT_PHASE_SHARES)

    def test_invalid_configs_are_rejected(self):
        cases = {
            "cap without pricing": {"budget_cap_usd": 5},
            "ledger without pricing": {"ledger_path": "/tmp/ledger.json"},
            "negative cap": {"pricing": PRICING, "budget_cap_usd": -1},
            "shares above one": {"phase_budget_shares": {"phase_0_research": 0.6, "phase_1_contract": 0.6}},
            "unknown phase": {"phase_budget_shares": {"phase_9": 0.1}},
            "secret in provider": {"provider_spec": dict(PROVIDER, api_key="sk-test-0123456789")},
            "unknown provider kind": {"provider_spec": {"kind": "nope", "model": "m"}},
            "unknown role": {"max_role_steps": {"intern": 3}},
            "bad effort": {"role_reasoning_effort": {"grunt": "extreme"}},
            "worker mode": {"worker_mode": "docker"},
            "searxng url": {"searxng_url": "ftp://search"},
            "engine option": {"engine_options": {"allow_everything": True}},
            "web option": {"web_tool_options": {"proxy": "x"}},
            "commands": {"e2e_commands": ["pytest -q"]},
            "parallel workers": {"max_parallel_workers": 0},
            "empty directive": {"directive": " "},
        }
        for name, change in cases.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    config(self.workspace, **change)
        with self.assertRaises(ValueError):
            FactoryConfig.from_dict(dict(config(self.workspace).to_dict(), surprise=1))

    def test_run_requires_host_commands(self):
        controller = FactoryController(config(self.workspace, allow_host_commands=False))
        with self.assertRaises(FactoryError):
            controller.run()

    def test_a_config_carrying_the_api_key_is_never_saved(self):
        with self.assertRaises(FactoryError):
            FactoryController(config(self.workspace, directive="use key factory-key-0123456789"),
                              api_key="factory-key-0123456789")
        self.assertFalse(os.path.exists(os.path.join(self.workspace, ".sudarshan", "factory", "config.json")))


class PatternTests(unittest.TestCase):
    def test_patterns_overlap(self):
        cases = [
            (["src/a.py"], ["src/a.py"], True),
            (["src/a.py"], ["src/b.py"], False),
            (["src/*.py"], ["src/a.py"], True),
            (["src/a.py"], ["src/*.py"], True),
            (["src/*"], ["src/sub/deep.py"], True),
            (["src/*.py"], ["tests/*.py"], False),
            (["data/*.json"], ["data/raw/*.csv"], True),
            (["README.md"], ["docs/*"], False),
        ]
        for first, second, expected in cases:
            with self.subTest(first=first, second=second):
                self.assertIs(patterns_overlap(first, second), expected)


class InboxAndLoadTests(unittest.TestCase):
    def setUp(self):
        self.workspace = fh.temp_dir(self)

    def test_stop_request_pauses_before_any_step(self):
        controller = FactoryController(config(self.workspace))
        controller.request_stop()
        state = controller.run()
        self.assertEqual((state["status"], state["step"], state["stop_reason"]), ("PAUSED", "p0.init", "stop requested"))
        self.assertEqual(state["agents"], [])
        self.assertEqual(inbox(self.workspace), [])
        self.assertEqual(len(kinds(self.workspace, "stop_requested")), 1)
        self.assertEqual(read_status(self.workspace)["status"], "PAUSED")

    def test_stray_answers_and_malformed_files_are_ignored_and_consumed(self):
        controller = FactoryController(config(self.workspace))
        write_inbox(self.workspace, {"type": "answer", "text": "nobody asked"})
        write_inbox(self.workspace, {"type": "reboot"})
        directory = os.path.join(self.workspace, ".sudarshan", "factory", "inbox")
        with open(os.path.join(directory, "0-broken.json"), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with open(os.path.join(directory, "notes.txt"), "w", encoding="utf-8") as handle:
            handle.write("not an inbox message")
        controller.request_stop()
        self.assertEqual(controller.run()["status"], "PAUSED")
        self.assertEqual(inbox(self.workspace), ["notes.txt"])
        answers = kinds(self.workspace, "human_answer")
        self.assertEqual(len(answers), 1)
        self.assertTrue(answers[0]["detail"]["ignored"])
        warnings = " | ".join(event["detail"]["message"] for event in kinds(self.workspace, "warning"))
        self.assertIn("malformed inbox file 0-broken.json", warnings)
        self.assertIn("unknown type", warnings)
        self.assertEqual(controller.status()["human_answers"], [])
        with self.assertRaises(ValueError):
            controller.answer("   ")

    def test_stop_file_is_honored_and_removed(self):
        controller = FactoryController(config(self.workspace))
        stop_file = os.path.join(self.workspace, ".sudarshan", "STOP")
        open(stop_file, "w").close()
        state = controller.run()
        self.assertEqual((state["status"], state["stop_reason"]), ("PAUSED", "stop requested (.sudarshan/STOP)"))
        self.assertFalse(os.path.exists(stop_file))

    def test_load_resumes_the_saved_run_and_rejects_another_directive(self):
        first = FactoryController(config(self.workspace, pricing=PRICING, budget_cap_usd=7))
        seen = []
        loaded = FactoryController.load(self.workspace, worker_mode="subprocess", on_event=seen.append)
        self.assertEqual(loaded.run_id, first.run_id)
        self.assertEqual((loaded.config.worker_mode, loaded.config.budget_cap_usd, loaded.config.pricing),
                         ("subprocess", 7.0, PRICING))
        self.assertEqual(loaded.on_event, seen.append)
        with self.assertRaises(FactoryError):
            FactoryController(config(self.workspace, directive="Build something else."))
        with self.assertRaises(FactoryError):
            FactoryController.load(fh.temp_dir(self))

    def test_a_second_controller_is_refused(self):
        controller = FactoryController(config(self.workspace))
        lease = RunLease(os.path.join(self.workspace, ".sudarshan", "factory", "controller.lock"),
                         owner="another-controller", ttl_seconds=60)
        lease.acquire()
        self.addCleanup(lease.release)
        with self.assertRaises(FactoryBusyError):
            controller.run()

    def test_status_is_a_copy(self):
        controller = FactoryController(config(self.workspace))
        controller.status()["data"]["poisoned"] = True
        self.assertNotIn("poisoned", controller.status()["data"])


class LeaseTests(unittest.TestCase):
    def test_stale_leases_from_a_dead_controller_are_cleared(self):
        workspace = fh.temp_dir(self)
        controller = FactoryController(config(workspace))
        self.assertTrue(controller._acquire_leases("a1_x", ["RED_TEAM_POC.md"]))
        lock_file = controller._lease_key("RED_TEAM_POC.md") + ".lock"
        self.assertTrue(os.path.exists(lock_file))
        controller._save()
        # a new process: its own refresher state, the old lock file still on disk
        restarted = FactoryController.load(workspace)
        self.assertFalse(restarted._acquire_leases("a2_x", ["RED_TEAM_POC.md"]))
        restarted._recover_leases()
        self.assertEqual(restarted.state["leases"], {})
        self.assertTrue(restarted._acquire_leases("a2_x", ["RED_TEAM_POC.md"]))
        restarted._release_leases("a2_x")
        self.assertFalse(os.path.exists(lock_file))
        controller._release_leases("a1_x")


class BudgetTests(unittest.TestCase):
    def controller(self, **overrides):
        values = dict(pricing=PRICING, budget_cap_usd=10.0, max_parallel_workers=2)
        values.update(overrides)
        return FactoryController(config(fh.temp_dir(self), **values))

    @staticmethod
    def agent(controller, agent_id, phase, cost, allocation=None, running=False):
        controller.state["agents"].append({"agent_id": agent_id, "phase": phase, "role": "grunt",
                                           "label": f"factory:{agent_id}", "engine_cost_usd": cost,
                                           "allocation_usd": allocation, "allocation_base_usd": 0.0})
        if running:
            controller.host._agents[agent_id] = {"agent_id": agent_id, "status": "running", "mode": "thread"}

    def test_allocation_is_the_smaller_of_phase_share_and_cap(self):
        controller = self.controller()
        self.assertEqual(controller._allocate("phase_0_research"), (True, 1.0))
        self.assertEqual(controller._allocate("phase_2_execution"), (True, 1.5))  # split over two worker slots
        self.agent(controller, "x1", "phase_0_research", 0.7)
        self.assertEqual(controller._allocate("phase_0_research"), (True, 0.3))
        self.agent(controller, "x2", "phase_0_research", 0.25)
        ok, left = controller._allocate("phase_0_research")
        self.assertFalse(ok)
        self.assertAlmostEqual(left, 0.05)
        self.agent(controller, "x3", "phase_1_contract", 8.6)
        self.assertEqual(controller._allocate("phase_2_execution"), (True, 0.225))  # cap-bound: 0.45 left
        self.assertEqual(controller.state["budget"]["remaining_usd"], 0.45)
        unpriced = FactoryController(config(fh.temp_dir(self)))
        self.assertEqual(unpriced._allocate("phase_2_execution"), (True, None))

    def test_running_agents_hold_their_unspent_allocation(self):
        controller = self.controller()
        self.agent(controller, "x1", "phase_2_execution", 0.5, allocation=1.5, running=True)
        self.assertEqual(controller._allocate("phase_2_execution"), (True, 1.5))  # 3.0 - 0.5 spent - 1.0 promised
        self.assertTrue(controller._phase_running("phase_2_execution"))
        zero = self.controller(phase_budget_shares=dict(DEFAULT_PHASE_SHARES, phase_5_delivery=0.0))
        self.assertEqual(zero._allocate("phase_5_delivery"), (False, 0.0))

    def test_exhausted_share_asks_and_a_raise_continues(self):
        fx = fh.FactoryFixture(self, env_key=None)
        shares = dict(DEFAULT_PHASE_SHARES, phase_0_research=0.01)
        controller = fx.controller(fx.config(pricing=PRICING, budget_cap_usd=1.0, phase_budget_shares=shares))
        state = controller.run(max_runtime_seconds=60)
        self.assertEqual((state["status"], state["human_request"]["kind"]), ("WAITING_HUMAN", "budget"),
                         state.get("last_error"))
        self.assertIn("raise", state["human_request"]["question"])
        self.assertEqual(state["agents"], [])
        self.assertIn("BUDGET_EXCEEDED", [s["signal"] for s in state["signals"]])
        controller.answer("raise 0.5")
        state = controller.run(max_runtime_seconds=60)
        self.assertEqual(state["status"], "WAITING_HUMAN")
        self.assertIn("must be above the current cap", state["human_request"]["question"])
        controller.answer("raise 80")
        state = controller.run(max_runtime_seconds=1.5)
        self.assertNotEqual((state.get("human_request") or {}).get("kind"), "budget")
        self.assertEqual(state["budget"]["cap_usd"], 80.0)
        spawned = kinds(fx.workspace, "agent_spawned")
        self.assertEqual((spawned[0]["role"], spawned[0]["detail"]["allocation_usd"]), ("orchestrator_research", 0.8))
        self.assertEqual(kinds(fx.workspace, "budget_raised")[0]["detail"], {"from_usd": 1.0, "to_usd": 80.0})
        with open(os.path.join(fx.workspace, ".sudarshan", "factory", "specs", spawned[0]["agent_id"] + ".json")) as handle:
            self.assertEqual(json.load(handle)["limits"]["max_cost_usd"], 0.8)


class ResumeTests(unittest.TestCase):
    def test_chunked_runs_with_fresh_controllers_complete(self):
        fx = fh.FactoryFixture(self, env_key=None, pm_rejections=0, reviews={}, relay_node=None, debate_rounds=1)
        state = fx.controller().run(max_runtime_seconds=2.5)
        chunks = 1
        while state["status"] == "PAUSED" and chunks < 40:
            controller = FactoryController.load(fx.workspace, on_event=fx.events.append,
                                                provider_factory=lambda spec: fh.ScriptedProvider(fx.scenario))
            state = controller.run(max_runtime_seconds=2.5)
            chunks += 1
        self.assertEqual(state["status"], "COMPLETED", (state.get("last_error"), state.get("human_request"), fx.script_log()[-3000:]))
        self.assertGreaterEqual(chunks, 3)
        self.assertGreaterEqual(len([e for e in fx.events if e["kind"] == "resumed"]), chunks)
        self.assertTrue(any(e["kind"] == "agents_paused" for e in fx.events))
        self.assertEqual({n["status"] for n in state["nodes"].values()}, {"DONE"})


@unittest.skipIf(os.name == "nt", "SIGKILL is POSIX")
class CrashTests(unittest.TestCase):
    def test_kill_9_during_a_review_then_resume(self):
        fx = fh.FactoryFixture(self, env_key=None, pm_rejections=0, reviews={"N1": ["REJECT", "GREEN_LIGHT"]},
                               relay_node=None, debate_rounds=1)
        path = os.path.join(fx.root, "config.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(fx.config(worker_mode="subprocess", observer_llm=False).to_dict(), handle)
        log = open(os.path.join(fx.root, "controller.log"), "w")
        self.addCleanup(log.close)
        process = subprocess.Popen([sys.executable, "-m", "factory_controller", "run", "--config", path],
                                   cwd=fh.REPO_ROOT, stdout=log, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        events_path = os.path.join(fx.workspace, ".sudarshan", "factory", "events.jsonl")

        def red_team_running():
            try:
                return any(e["kind"] == "agent_spawned" and e.get("role") == "red_team" for e in events(fx.workspace))
            except (OSError, ValueError):
                return False
        self.assertTrue(fh.wait_for(red_team_running, 120), open(log.name).read()[-3000:])
        os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=30)
        self.assertEqual(read_status(fx.workspace)["status"], "RUNNING")
        self.assertTrue(os.path.exists(events_path))
        started = time.monotonic()
        controller = FactoryController.load(fx.workspace)
        state = controller.run(max_runtime_seconds=150)
        self.assertEqual(state["status"], "COMPLETED", (state.get("last_error"), open(log.name).read()[-2000:]))
        self.assertLess(time.monotonic() - started, 120)  # a stale lease would have blocked for its 180 s TTL
        recovered = kinds(fx.workspace, "leases_recovered")
        self.assertTrue(recovered and (recovered[0]["detail"]["stale_removed"] or recovered[0]["detail"]["retaken_for"]))
        self.assertEqual({n["status"] for n in state["nodes"].values()}, {"DONE"})
        self.assertEqual([a for a in controller.host.list_subagents() if a.get("status") == "running"], [])


class CommandLineTests(unittest.TestCase):
    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = factory_controller.main(list(argv))
        return code, out.getvalue() + err.getvalue()

    def test_status_answer_stop_run_and_resume(self):
        workspace = fh.temp_dir(self)
        self.assertEqual(self.main("status", "--workspace", workspace)[0], 1)
        self.assertEqual(self.main("answer", "--workspace", workspace, "yes")[0], 1)
        path = os.path.join(fh.temp_dir(self), "config.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(config(workspace).to_dict(), handle)
        os.makedirs(os.path.join(workspace, ".sudarshan"), exist_ok=True)
        open(os.path.join(workspace, ".sudarshan", "STOP"), "w").close()
        code, output = self.main("run", "--config", path)
        self.assertEqual(code, 7, output)
        self.assertIn("PAUSED", output)
        code, output = self.main("status", "--workspace", workspace)
        self.assertEqual(code, 0)
        self.assertIn("PAUSED in phase_0_research (step p0.init)", output)
        code, output = self.main("status", "--workspace", workspace, "--json")
        self.assertEqual(json.loads(output)["status"], "PAUSED")
        code, output = self.main("answer", "--workspace", workspace, "provided")
        self.assertEqual(code, 0)
        with open(output.strip(), "r", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle), {"type": "answer", "text": "provided"})
        code, output = self.main("stop", "--workspace", workspace)
        self.assertEqual(code, 0)
        code, output = self.main("resume", "--workspace", workspace)
        self.assertEqual(code, 7, output)
        self.assertEqual(inbox(workspace), [])
        bad = os.path.join(os.path.dirname(path), "bad.json")
        with open(bad, "w", encoding="utf-8") as handle:
            json.dump(dict(config(workspace).to_dict(), allow_host_commands=False), handle)
        code, output = self.main("run", "--config", bad)
        self.assertEqual(code, 2)
        self.assertIn("allow_host_commands", output)


if __name__ == "__main__":
    unittest.main()
