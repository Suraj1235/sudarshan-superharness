#!/usr/bin/env python3
"""factory_host.LocalHost: spawn, list, kill, kill-all, registry, restart recovery, secrets."""

import json
import os
import socket
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import factory_helpers as fh  # noqa: E402
from factory_host import API_KEY_ENV_VAR, LocalHost  # noqa: E402
from factory_signals import SignalRouter  # noqa: E402
from platform_harness import required_host_capabilities  # noqa: E402
from provider_fakes import LocalServer  # noqa: E402
from run_lease import process_alive  # noqa: E402

PLAN, FINISH, ListProvider, spec, wait_for = fh.PLAN, fh.FINISH, fh.ListProvider, fh.worker_spec, fh.wait_for
SECRET = "test-secret-value-0123456789abcdef"


def sleepy_provider(pid_file):
    code = f"import os, time; open({pid_file!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    return {"kind": "command", "model": "m", "options": {"command": [sys.executable, "-c", code], "timeout_seconds": 120}}


class HostTests(unittest.TestCase):
    def setUp(self):
        self.workspace = fh.temp_dir(self)

    def test_capabilities_cover_the_host_contract(self):
        capabilities = LocalHost.capabilities()
        self.assertEqual(sorted(capabilities), sorted(required_host_capabilities()))
        self.assertIn("engine", capabilities["workspace_filesystem_rw"])
        self.assertIn("run_command", capabilities["shell_exec"])

    def test_thread_worker_runs_streams_and_persists_the_registry(self):
        host = LocalHost(self.workspace, mode="thread")
        agent = host.spawn_subagent("grunt", "T1", spec(self.workspace, "a1", {"kind": "command", "model": "m",
                                                                               "options": {"command": ["x"]}}),
                                    provider_factory=lambda s: ListProvider([PLAN, FINISH]))
        self.assertEqual(agent, "a1")
        self.assertEqual(host.wait("a1", 30)["status"], "done")
        entry = host.agent("a1")
        self.assertEqual((entry["result_status"], entry["exit_code"]), ("COMPLETED", 0))
        text, offset = host.stream_output("a1", 0)
        self.assertIn("finished COMPLETED", text)
        self.assertEqual(offset, os.path.getsize(host.log_path("a1")))
        self.assertEqual(host.stream_output("a1", offset), ("", offset))
        reloaded = LocalHost(self.workspace, mode="thread")
        self.assertEqual(reloaded.agent("a1")["status"], "done")
        listed = {item["agent_id"]: item for item in reloaded.list_subagents()}
        self.assertEqual(listed["a1"]["role"], "grunt")
        self.assertNotIn("controller", listed)
        reloaded.attach_controller("factory_x")
        self.assertEqual({item["agent_id"] for item in reloaded.list_subagents()}, {"a1", "controller"})
        self.assertTrue(reloaded.respawn_orchestrator("RESUME SEQUENCE"))
        reloaded.detach_controller()
        self.assertFalse(reloaded.respawn_orchestrator("RESUME SEQUENCE"))

    def test_thread_kill_is_cooperative(self):
        host = LocalHost(self.workspace, mode="thread")
        notes = [PLAN] + [{"action": "remember", "note": f"note {i}"} for i in range(200)]
        host.spawn_subagent("grunt", "T1", spec(self.workspace, "a1", {"kind": "command", "model": "m",
                                                                       "options": {"command": ["x"]}}),
                            provider_factory=lambda s: ListProvider(notes, delay=0.02))
        self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(host.state_dir("a1"), "events.jsonl"))))
        self.assertTrue(host.kill_subagent("a1"))
        self.assertEqual(host.wait("a1", 30)["status"], "killed")
        self.assertEqual(host.agent("a1")["result_status"], "PAUSED")
        self.assertFalse(host.kill_subagent("a1"))

    @unittest.skipIf(os.name == "nt", "process-group signals are POSIX")
    def test_subprocess_kill_and_kill_all_stop_the_process_group(self):
        host = LocalHost(self.workspace, mode="subprocess", kill_grace_seconds=5)
        pids = {}
        for agent in ("a1", "a2"):
            pid_file = os.path.join(self.workspace, f"{agent}.pid")
            host.spawn_subagent("grunt", "T1", spec(self.workspace, agent, sleepy_provider(pid_file)))
            self.assertTrue(wait_for(lambda: os.path.exists(pid_file) and open(pid_file).read().strip()))
            pids[agent] = int(open(pid_file).read())
        self.assertEqual(sorted(host.running()), ["a1", "a2"])
        worker_pid = host.agent("a1")["pid"]
        self.assertTrue(host.kill_subagent("a1"))
        self.assertEqual(host.agent("a1")["status"], "killed")
        self.assertFalse(process_alive(worker_pid))
        self.assertTrue(wait_for(lambda: process_alive(pids["a1"]) is False, 10))
        self.assertEqual(host.kill_all_subagents(), 1)
        self.assertEqual(host.running(), [])
        self.assertTrue(wait_for(lambda: process_alive(pids["a2"]) is False, 10))
        with open(host.registry_path, "r", encoding="utf-8") as handle:
            registry = json.load(handle)
        self.assertEqual({a["status"] for a in registry["agents"].values()}, {"killed"})

    def test_restart_marks_dead_workers_interrupted_and_finalizes_finished_ones(self):
        host = LocalHost(self.workspace, mode="subprocess")
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        now = time.time()
        for agent in ("a1", "a2"):
            host._agents[agent] = {"agent_id": agent, "role": "grunt", "task_id": "T1", "mode": "subprocess",
                                   "status": "running", "pid": dead.pid, "hostname": socket.gethostname(),
                                   "started_at": "2026-01-01T00:00:00+00:00"}
        os.makedirs(host.state_dir("a2"), exist_ok=True)
        with open(os.path.join(host.state_dir("a2"), "worker_result.json"), "w", encoding="utf-8") as handle:
            json.dump({"status": "COMPLETED", "exit_code": 0, "finished_at": "2026-01-01T00:01:00+00:00"}, handle)
        host._save_registry()
        restarted = LocalHost(self.workspace, mode="subprocess")
        self.assertEqual(sorted(restarted.recover()), ["a1", "a2"])
        self.assertEqual(restarted.agent("a1")["status"], "interrupted")
        self.assertEqual(restarted.agent("a2")["status"], "done")
        self.assertLess(now, time.time() + 1)
        thread_host = LocalHost(self.workspace, mode="thread")
        thread_host._agents["a3"] = {"agent_id": "a3", "mode": "thread", "status": "running",
                                     "started_at": "2026-01-01T00:00:00+00:00"}
        self.assertEqual(thread_host.recover(), ["a3"])
        self.assertEqual(thread_host.agent("a3")["status"], "interrupted")

    @unittest.skipIf(os.name == "nt", "process-group signals are POSIX")
    def test_restart_adopts_a_live_worker_and_can_kill_it(self):
        first = LocalHost(self.workspace, mode="subprocess", kill_grace_seconds=5)
        pid_file = os.path.join(self.workspace, "a1.pid")
        first.spawn_subagent("grunt", "T1", spec(self.workspace, "a1", sleepy_provider(pid_file)))
        self.assertTrue(wait_for(lambda: os.path.exists(pid_file) and open(pid_file).read().strip()))
        second = LocalHost(self.workspace, mode="subprocess", kill_grace_seconds=5)
        self.assertEqual(second.recover(), [])
        self.assertTrue(second.agent("a1")["adopted"])
        self.assertEqual(second.poll(), [])
        self.assertTrue(second.kill_subagent("a1"))
        first._procs["a1"].wait(timeout=15)
        self.assertEqual(second.agent("a1")["status"], "killed")

    def test_intercept_system_signals_feeds_the_router(self):
        host = LocalHost(self.workspace, mode="thread")
        host._agents["a1"] = {"agent_id": "a1", "status": "done", "mode": "thread"}
        with open(host.log_path("a1"), "w", encoding="utf-8") as handle:
            handle.write("[SYSTEM: SEARXNG_OFFLINE] agent a1: unreachable\n[SYSTEM: BUDGET_WARN")
        seen = []

        class Handlers:
            def notify_l1(self, record):
                seen.append(record.signal)
                return "noted"

        router = SignalRouter(Handlers())
        self.assertEqual([r.signal for r in host.intercept_system_signals(router)], ["SEARXNG_OFFLINE"])
        self.assertEqual(host.intercept_system_signals(router), [])
        self.assertEqual(seen, ["SEARXNG_OFFLINE"])

    def test_spec_with_secret_fields_is_refused(self):
        host = LocalHost(self.workspace, mode="thread")
        bad = spec(self.workspace, "a1", {"kind": "command", "model": "m", "api_key": "x" * 20,
                                          "options": {"command": ["x"]}})
        with self.assertRaises(Exception):
            host.spawn_subagent("grunt", "T1", bad)
        leaky = spec(self.workspace, "a2", {"kind": "command", "model": "m", "options": {"command": ["x"]}},
                     directive=f"use {SECRET}")
        with self.assertRaises(Exception):
            host.spawn_subagent("grunt", "T1", leaky, api_key=SECRET)


class SecretTests(unittest.TestCase):
    def test_api_key_reaches_the_provider_only(self):
        workspace = fh.temp_dir(self)
        server = LocalServer()
        self.addCleanup(server.close)
        check = [sys.executable, "-c", "import os; print(sorted(os.environ))"]
        for action in (PLAN, {"action": "run_command", "argv": check}, FINISH):
            server.reply(200, {"choices": [{"message": {"role": "assistant", "content": json.dumps(action)},
                                            "finish_reason": "stop"}],
                               "usage": {"prompt_tokens": 50, "completion_tokens": 5}, "model": "m"})
        provider = {"kind": "openai-compatible", "model": "m", "api_key_env": "OPENAI_API_KEY",
                    "base_url": server.origin + "/v1", "options": {"timeout_seconds": 30}}
        host = LocalHost(workspace, mode="subprocess")
        host.spawn_subagent("grunt", "T1", spec(workspace, "a1", provider), api_key=SECRET)
        entry = host.wait("a1", 60)
        self.assertEqual(entry["result_status"], "COMPLETED", open(host.log_path("a1")).read())
        self.assertTrue(all(r["headers"].get("authorization") == f"Bearer {SECRET}" for r in server.requests))
        with open(os.path.join(host.state_dir("a1"), "events.jsonl"), "r", encoding="utf-8") as handle:
            events = [json.loads(line) for line in handle]
        command_event = next(e for e in events if (e.get("action") or {}).get("action") == "run_command")
        stdout = command_event["observation"]["result"]["stdout"]
        self.assertNotIn(API_KEY_ENV_VAR, stdout)
        self.assertNotIn(SECRET, stdout)
        for directory, _dirs, files in os.walk(workspace):
            for name in files:
                with open(os.path.join(directory, name), "rb") as handle:
                    self.assertNotIn(SECRET.encode(), handle.read(), os.path.join(directory, name))


if __name__ == "__main__":
    unittest.main()
