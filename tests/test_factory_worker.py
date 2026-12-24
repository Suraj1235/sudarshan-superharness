#!/usr/bin/env python3
"""factory_worker: spec validation, engine and single-turn sessions, result file, exit codes, CLI."""

import io
import json
import os
import signal
import sys
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import factory_helpers as fh  # noqa: E402
import factory_roles  # noqa: E402
import factory_worker  # noqa: E402
from factory_host import API_KEY_ENV_VAR  # noqa: E402
from factory_worker import EXIT_CODES, SpecError, find_secret_keys, read_result, run_spec, validate_spec  # noqa: E402
from run_lease import RunLease  # noqa: E402

SECRET = "worker-test-secret-0123456789abcdef"
COMMAND = {"kind": "command", "model": "m", "options": {"command": ["unused"]}}


def judge_spec(workspace, agent_id="j1", **overrides):
    values = dict(
        role="judge_probe", single_turn=True, allowed_actions=None, required_verification_commands=[],
        output_path="enterprise_state/RESEARCH_VERDICT.json", output_schema=factory_roles.judge_output_schema(),
        directive="Judge the research manifest.",
    )
    values.update(overrides)
    return fh.worker_spec(workspace, agent_id, COMMAND, **values)


def verdict(sources=2, decision="LOCK_PHASE_0", **extra):
    value = {"sources_consulted": sources, "ambiguities_remaining": [], "coverage_gaps": [], "verdict": decision}
    value.update(extra)
    return json.dumps(value)


class SpecTests(unittest.TestCase):
    def setUp(self):
        self.workspace = fh.temp_dir(self)

    def test_valid_spec_is_normalized(self):
        spec = fh.worker_spec(self.workspace, "a1", COMMAND, pinned_context=[("title", "text")])
        self.assertEqual(validate_spec(spec)["pinned_context"], [["title", "text"]])

    def test_invalid_specs_are_rejected(self):
        cases = {
            "schema": {"schema_version": 2},
            "agent id": {"agent_id": "../escape"},
            "relative workspace": {"workspace": "relative/dir"},
            "empty directive": {"directive": "  "},
            "secret in provider": {"provider_spec": dict(COMMAND, api_key=SECRET)},
            "nested secret": {"provider_spec": dict(COMMAND, options={"headers": {"authorization": "Bearer x"}})},
            "token field": {"tools": {"token": SECRET}},
            "limit key": {"limits": {"max_steps": 3, "max_dollars": 1}},
            "tool key": {"tools": {"searxng_url": None, "proxy": "x"}},
            "engine option": {"engine_options": {"allow_everything": True}},
            "pinned": {"pinned_context": [["only-title"]]},
            "commands": {"required_verification_commands": ["python -c pass"]},
            "env var": {"api_key_env_var": "NOT A NAME"},
            "single turn path": {"single_turn": True, "output_schema": {"type": "object"}},
            "single turn schema": {"single_turn": True, "output_path": "x.json"},
        }
        for name, change in cases.items():
            with self.subTest(name):
                with self.assertRaises(SpecError):
                    validate_spec(fh.worker_spec(self.workspace, "a1", COMMAND, **change))
        with self.assertRaises(SpecError):
            validate_spec(["not", "an", "object"])

    def test_secret_detection_allows_env_names_and_empty_values(self):
        clean = {"api_key_env": "OPENAI_API_KEY", "api_key": None, "options": {"token": ""}}
        self.assertEqual(find_secret_keys(clean), [])
        self.assertEqual(find_secret_keys({"a": [{"password": "x"}]}), ["spec.a[0].password"])

    def test_secret_env_names_cover_provider_presets_and_headers(self):
        names = factory_worker.secret_env_names(
            {"kind": "openai-compatible", "model": "m", "api_key_env": "MY_KEY",
             "options": {"extra_header_envs": {"X-Org": "MY_ORG_TOKEN"}}}, API_KEY_ENV_VAR)
        for name in (API_KEY_ENV_VAR, "MY_KEY", "MY_ORG_TOKEN", "AWS_SECRET_ACCESS_KEY"):
            self.assertIn(name, names)
        self.assertEqual(len(names), len(set(names)))


class EngineSessionTests(unittest.TestCase):
    def setUp(self):
        self.workspace = fh.temp_dir(self)
        self.lines = []

    def run_actions(self, actions, agent_id="a1", **overrides):
        provider = fh.ListProvider(actions)
        spec = fh.worker_spec(self.workspace, agent_id, COMMAND, **overrides)
        result = run_spec(spec, provider_factory=lambda s: provider, log=self.lines.append)
        return result, provider

    def test_completed_session_writes_the_result_file(self):
        result, _provider = self.run_actions([fh.PLAN, fh.FINISH], role="orchestrator_research", task_id="P0")
        self.assertEqual((result["status"], result["exit_code"]), ("COMPLETED", 0))
        stored = read_result(os.path.join(self.workspace, ".sudarshan", "agents", "a1"))
        for key in ("schema_version", "agent_id", "role", "task_id", "status", "exit_code", "steps", "usage",
                    "error", "human_request", "summary", "notes", "plan", "finished_at"):
            self.assertIn(key, stored)
        self.assertEqual((stored["agent_id"], stored["role"], stored["steps"]), ("a1", "orchestrator_research", 2))
        self.assertEqual(stored["usage"]["provider_calls"], 2)
        text = "\n".join(self.lines)
        self.assertIn("[SYSTEM: JUDGE_PROBE_READY]", text)
        self.assertIn("finished COMPLETED exit 0", text)
        # the shared workspace's COMPLETION_REPORT.md belongs to the controller (EngineConfig.completion_report=None)
        self.assertFalse(os.path.exists(os.path.join(self.workspace, "COMPLETION_REPORT.md")))

    def test_max_steps_and_waiting_human_exit_codes(self):
        notes = [fh.PLAN] + [{"action": "remember", "note": f"n{i}"} for i in range(10)]
        result, _provider = self.run_actions(notes, agent_id="a2", limits={"max_steps": 3})
        self.assertEqual((result["status"], result["exit_code"]), ("MAX_STEPS", EXIT_CODES["MAX_STEPS"]))
        ask = {"action": "request_human", "question": "Which region should the dataset cover?"}
        result, _provider = self.run_actions([fh.PLAN, ask], agent_id="a3")
        self.assertEqual((result["status"], result["exit_code"]), ("WAITING_HUMAN", 5))
        self.assertIn("Which region", result["human_request"]["question"])
        result, provider = self.run_actions([fh.FINISH], agent_id="a3", human_input="Iberia only")
        self.assertEqual(result["status"], "COMPLETED", result["error"])
        self.assertIn("Iberia only", json.dumps(provider.requests[0]))

    def test_failures_are_results_and_the_key_is_redacted(self):
        def broken(_spec):
            raise RuntimeError(f"cannot reach the provider with {SECRET}")

        spec = fh.worker_spec(self.workspace, "a4", COMMAND)
        result = run_spec(spec, api_key=SECRET, provider_factory=broken, log=self.lines.append)
        self.assertEqual((result["status"], result["exit_code"]), ("FAILED", 6))
        self.assertIn("[REDACTED]", result["error"])
        self.assertNotIn(SECRET, json.dumps(read_result(os.path.join(self.workspace, ".sudarshan", "agents", "a4"))))
        self.assertNotIn(SECRET, "\n".join(self.lines))

    def test_a_second_worker_for_the_same_agent_is_refused(self):
        state_dir = os.path.join(self.workspace, ".sudarshan", "agents", "a5")
        os.makedirs(state_dir)
        lease = RunLease(os.path.join(state_dir, "worker.lock"), owner="someone-else", ttl_seconds=60)
        lease.acquire()
        self.addCleanup(lease.release)
        result, provider = self.run_actions([fh.PLAN, fh.FINISH], agent_id="a5")
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("another worker owns this agent", result["error"])
        self.assertEqual(provider.requests, [])


class SingleTurnTests(unittest.TestCase):
    def setUp(self):
        self.workspace = fh.temp_dir(self)
        os.makedirs(os.path.join(self.workspace, "enterprise_state"))
        manifest = {"sources": [{"id": "S1", "url": "https://a.example"}, {"id": "S2", "url": "https://b.example"}]}
        with open(os.path.join(self.workspace, "enterprise_state", "RESEARCH_MANIFEST.json"), "w") as handle:
            json.dump(manifest, handle)
        self.output = os.path.join(self.workspace, "enterprise_state", "RESEARCH_VERDICT.json")

    def judge(self, texts, **overrides):
        provider = fh.ListProvider(texts, texts=True)
        result = run_spec(judge_spec(self.workspace, **overrides), provider_factory=lambda s: provider, log=lambda line: None)
        return result, provider

    def test_valid_verdict_is_written_with_metadata(self):
        result, provider = self.judge([verdict()])
        self.assertEqual((result["status"], result["steps"]), ("COMPLETED", 1))
        with open(self.output, "r", encoding="utf-8") as handle:
            stored = json.load(handle)
        self.assertEqual(stored["verdict"], "LOCK_PHASE_0")
        self.assertEqual((stored["metadata"]["agent_id"], stored["metadata"]["role"]), ("j1", "judge_probe"))
        self.assertIn('"sources_consulted"', provider.requests[0][1]["content"])

    def test_invalid_verdict_is_retried_once_with_the_problems(self):
        fenced = "```json\n" + verdict() + "\n```"
        result, provider = self.judge([verdict(sources=7), fenced])
        self.assertEqual((result["status"], result["steps"]), ("COMPLETED", 2), result["error"])
        retry = provider.requests[1][1]["content"]
        self.assertIn("Your previous output was rejected", retry)
        self.assertIn("sources_consulted is 7 but RESEARCH_MANIFEST.sources lists 2", retry)

    def test_invalid_twice_fails(self):
        locked_with_gaps = verdict(decision="LOCK_PHASE_0", coverage_gaps=["pricing"])
        result, _provider = self.judge(["no json here", locked_with_gaps])
        self.assertEqual((result["status"], result["exit_code"]), ("FAILED", 6))
        self.assertIn("invalid twice", result["error"])
        self.assertIn("LOCK_PHASE_0 requires empty", result["error"])
        self.assertFalse(os.path.exists(self.output))

    def test_output_path_is_confined_to_the_workspace(self):
        for path in ("../outside.json", "/tmp/x.json", ".sudarshan/state.json", ".git/config"):
            with self.subTest(path):
                result, provider = self.judge([verdict()], output_path=path)
                self.assertEqual(result["status"], "FAILED")
                self.assertIn("output_path", result["error"])
                self.assertEqual(provider.requests, [])

    def test_cost_ceiling_stops_before_the_call(self):
        pricing = {"input_per_million": "3", "output_per_million": "15"}
        result, provider = self.judge([verdict()], pricing=pricing, limits={"max_cost_usd": 0.000001})
        self.assertEqual((result["status"], result["exit_code"]), ("BUDGET_EXCEEDED", 3))
        self.assertEqual(provider.requests, [])
        result, _provider = self.judge([verdict()], agent_id="j2", pricing=pricing, limits={"max_cost_usd": 1.0})
        self.assertEqual(result["status"], "COMPLETED")
        self.assertGreater(result["usage"]["cost_usd"], 0)


class CommandLineTests(unittest.TestCase):
    def setUp(self):
        self.workspace = fh.temp_dir(self)
        os.makedirs(os.path.join(self.workspace, "enterprise_state"))
        with open(os.path.join(self.workspace, "enterprise_state", "RESEARCH_MANIFEST.json"), "w") as handle:
            json.dump({"sources": [{"id": "S1"}, {"id": "S2"}]}, handle)
        previous = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        self.addCleanup(os.environ.pop, API_KEY_ENV_VAR, None)

    def main(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = factory_worker.main(list(argv))
        return code, out.getvalue()

    def test_main_runs_a_spec_and_drops_the_key_variable(self):
        reply = json.dumps({"text": verdict(), "input_tokens": 5, "output_tokens": 5})
        code = f"import sys, os; sys.stdin.read(); assert {API_KEY_ENV_VAR!r} not in os.environ; print({reply!r})"
        provider = {"kind": "command", "model": "m", "options": {"command": [sys.executable, "-c", code]}}
        spec = judge_spec(self.workspace, provider_spec=provider, api_key_env_var=API_KEY_ENV_VAR)
        path = os.path.join(self.workspace, "spec.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(spec, handle)
        os.environ[API_KEY_ENV_VAR] = SECRET
        code, output = self.main("--spec", path)
        self.assertEqual(code, 0, output)
        self.assertNotIn(API_KEY_ENV_VAR, os.environ)
        self.assertNotIn(SECRET, output)
        self.assertNotIn(SECRET, json.dumps(read_result(os.path.join(self.workspace, ".sudarshan", "agents", "j1"))))

    def test_invalid_spec_file_exits_failed(self):
        path = os.path.join(self.workspace, "bad.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"schema_version": 1, "role": "grunt"}, handle)
        code, output = self.main("--spec", path)
        self.assertEqual(code, EXIT_CODES["FAILED"])
        self.assertIn("[worker] invalid spec", output)


if __name__ == "__main__":
    unittest.main()
