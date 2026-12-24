#!/usr/bin/env python3
"""End-to-end factory runs (phases 0-5) with the scripted model, offline.

The scripted project "citykit" has three DAG nodes: N1 (haversine module and
test), N3 (``kind: data``: ``data/cities.json`` built from a page fetched from
the local web fixture) and N2 (nearest-city lookup, depends on N1 and N3).
"""

import io
import json
import os
import sys
import time
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import factory_controller  # noqa: E402
import factory_helpers as fh  # noqa: E402
from pricing import Pricing  # noqa: E402
from spend_ledger import SpendLedger  # noqa: E402

PRICING = Pricing.from_dict({"input_per_million": "3", "output_per_million": "15"})
SECRET = "factory-e2e-secret-0123456789"
ENV_KEY = "CITYKIT_DEMO_MAPS_KEY"
REPORT_SECTIONS = ("## Summary", "## Phases", "## Gates", "## DAG nodes", "## Agents", "## Invoice",
                   "## Strike ledger", "## Verification", "## Evidence")


def of_kind(events, event_kind, /, **detail):
    return [e for e in events if e["kind"] == event_kind and all(e["detail"].get(k) == v for k, v in detail.items())]


def read(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


class ThreadModeTests(unittest.TestCase):
    def test_full_run_with_rejections_strikes_staff_engineer_env_key_and_relay(self):
        fx = fh.FactoryFixture(self)
        controller = fx.controller(fx.config(pricing=PRICING, budget_cap_usd=50.0))
        started = time.monotonic()

        state = controller.run(max_runtime_seconds=120)
        request = state["human_request"]
        self.assertEqual((state["status"], state["step"]), ("WAITING_HUMAN", "p0.gate"), state.get("last_error"))
        self.assertEqual((request["kind"], request["context"]), ("env_keys", {"keys": [ENV_KEY]}))
        self.assertIn(ENV_KEY, request["question"])
        with redirect_stdout(io.StringIO()):  # the answer travels through the inbox, as from another process
            self.assertEqual(factory_controller.main(["answer", "--workspace", fx.workspace, "provided"]), 0)
        state = controller.run(max_runtime_seconds=240)
        elapsed = time.monotonic() - started
        self.assertEqual(state["status"], "COMPLETED", (state.get("last_error"), state.get("human_request"),
                                                        fx.script_log()[-3000:]))
        self.assertLess(elapsed, 120)
        events = fx.factory_events()

        # missing environment key, answered through the inbox
        self.assertEqual(of_kind(events, "env_keys_confirmed")[0]["detail"]["keys"], [ENV_KEY])
        manifest = fx.read_json("enterprise_state", "RESEARCH_MANIFEST.json")
        self.assertEqual([(e["key"], e["provided"]) for e in manifest["env_manifest"]], [(ENV_KEY, True)])
        self.assertEqual(state["human_answers"][0]["kind"], "env_keys")
        self.assertEqual(of_kind(events, "gate_checked", gate="0")[-1]["detail"]["passed"], True)

        # one PM rejection, then approval (Gate 3)
        rejection = of_kind(events, "strike_recorded", worker_id="PM_AUDIT", kind="pm_rejection")
        self.assertEqual(len(rejection), 1)
        self.assertEqual(state["strikes"]["pm_rejections"], 1)
        self.assertEqual(len(of_kind(events, "agent_spawned", session="p1.audit.2")), 1)
        self.assertTrue(state["gates"]["3"]["passed"])
        self.assertEqual(fx.read_json("enterprise_state", "PM_AUDIT_REPORT.json")["overall_verdict"], "APPROVE")
        ledger = fx.read_json("enterprise_state", "STRIKE_LEDGER.json")
        self.assertEqual(len(ledger["pm_audit_rejections"]), 1)

        # one Red Team rejection, then GREEN_LIGHT (N1)
        n1_strike = of_kind(events, "strike_recorded", worker_id="N1")
        n1_green = of_kind(events, "green_light", node="N1")
        self.assertEqual([e["detail"]["count"] for e in n1_strike], [1])
        self.assertEqual(n1_green[0]["detail"]["review_round"], 2)
        self.assertLess(n1_strike[0]["event_id"], n1_green[0]["event_id"])

        # three strikes on N2: the Staff Engineer runs, then GREEN_LIGHT
        self.assertEqual([e["detail"]["count"] for e in of_kind(events, "strike_recorded", worker_id="N2")], [1, 2, 3])
        staff = of_kind(events, "staff_intervention", node="N2")
        self.assertEqual(len(staff), 1)
        staff_agents = [e for e in of_kind(events, "agent_spawned") if e.get("role") == "staff_engineer"]
        self.assertEqual(len(staff_agents), 1)
        self.assertLess(staff[0]["event_id"], staff_agents[0]["event_id"])
        self.assertEqual(of_kind(events, "green_light", node="N2")[0]["detail"]["review_round"], 4)
        self.assertIn("ESCALATE_TO_STAFF_ENGINEER", [s["signal"] for s in state["signals"]])
        self.assertEqual(len(ledger["staff_interventions"]), 1)
        self.assertIn("## Escalation Round 1", read(fx.path("AUTOPSY.md")))

        # relay baton: N1's first grunt used its step budget; a fresh agent continued
        relay = of_kind(events, "relay", session="node.N1.build.1")
        self.assertEqual([(e["detail"]["relay"], e["detail"]["relay_count"]) for e in relay], [(1, 1)])
        self.assertEqual(len(state["sessions"]["node.N1.build.1"]["agents"]), 2)
        self.assertIn("Relay 1 of 2", state["sessions"]["node.N1.build.1"]["baton"])
        self.assertEqual(fx.read_json("enterprise_state", "BATON_STATE.json")["relay_count"], 1)

        # the data node fetched its source page from the local web fixture
        self.assertIn("/cities.html", fx.web.requests)
        self.assertEqual(state["nodes"]["N3"]["kind"], "data")
        cities = fx.read_json("data", "cities.json")
        self.assertTrue(cities)
        self.assertIn(fx.web.origin, json.dumps(cities))

        # completion: report with gates and invoice, TASK_COMPLETE, tags, autosave commits, evidence
        report = read(fx.path("COMPLETION_REPORT.md"))
        for section in REPORT_SECTIONS:
            self.assertIn(section, report)
        for gate in ("0", "1", "2", "3", "4", "ui-spec", "dag", "ports"):
            self.assertIn(f"| {gate} | PASS |", report)
        self.assertIn("of a $50.00 cap", report)
        self.assertGreater(state["budget"]["spent_usd"], 0)
        self.assertIn(f"${state['budget']['spent_usd']:.6f}", report)
        complete = [s for s in state["signals"] if s["signal"] == "TASK_COMPLETE"]
        self.assertEqual(complete[0]["handler"], "deliver_completion_report")
        self.assertIn("COMPLETION_REPORT.md delivered", complete[0]["outcome"])
        legacy = [json.loads(line) for line in read(fx.path("enterprise_state", "EVENTS.jsonl")).splitlines() if line]
        self.assertIn(("TASK_COMPLETE", "factory_controller"), [(e["signal"], e["source"]) for e in legacy])
        tags = fx.git("tag").stdout.split()
        self.assertEqual(tags, [f"sudarshan/phase{n}-complete" for n in range(6)])
        log = fx.git("log", "--format=%s").stdout
        for node, title in (("N1", "Haversine"), ("N2", "Nearest"), ("N3", "dataset")):
            self.assertRegex(log, rf"Red Team green light: {node} .*{title}")
        self.assertEqual(len(of_kind(events, "autosave_commit")), 4)
        # everything is committed; only the TASK_COMPLETE line was appended after the final tag
        self.assertEqual(fx.git("status", "--porcelain").stdout.strip(), "M enterprise_state/EVENTS.jsonl")
        tracked = fx.git("ls-files").stdout.split()
        for path in (".gitignore", "COMPLETION_REPORT.md", "evidence/EVIDENCE_INDEX.json", "data/cities.json",
                     "DELTA_RESPONSE_2.json"):
            self.assertIn(path, tracked)
        self.assertTrue(any(path.startswith("enterprise_state/reviews/") for path in tracked))
        self.assertFalse(any(path.startswith((".sudarshan/", "isolated_tasks/")) for path in tracked))
        index = fx.read_json("evidence", "EVIDENCE_INDEX.json")
        self.assertTrue(index)
        self.assertFalse(os.path.exists(fx.path(".swarm_lock")))
        dag = fx.read_json("enterprise_state", "JIRA_DAG.json")
        self.assertEqual({n["id"]: n["status"] for n in dag["nodes"]}, {"N1": "DONE", "N2": "DONE", "N3": "DONE"})
        self.assertEqual(state["phase"], "completed")
        self.assertEqual([a for a in controller.host.list_subagents() if a["status"] == "running"], [])
        # a completed run stays completed
        self.assertEqual(controller.run()["status"], "COMPLETED")


class SubprocessModeTests(unittest.TestCase):
    def test_subprocess_workers_complete_and_the_key_is_never_stored(self):
        fx = fh.FactoryFixture(self, env_key=None, pm_rejections=0, reviews={"N2": ["REJECT", "GREEN_LIGHT"]},
                               relay_node=None, debate_rounds=1)
        ledger_path = os.path.join(fx.root, "ledger", "spend.json")
        config = fx.config(worker_mode="subprocess", observer_llm=False, pricing=PRICING, ledger_path=ledger_path)
        controller = fx.controller(config, provider_factory=None, api_key=SECRET)
        state = controller.run(max_runtime_seconds=240)
        self.assertEqual(state["status"], "COMPLETED", (state.get("last_error"), fx.script_log()[-3000:]))

        registry = fx.read_json(".sudarshan", "factory", "agents.json")["agents"]
        workers = [entry for agent_id, entry in registry.items() if agent_id != "controller"]
        self.assertGreater(len(workers), 10)
        self.assertEqual({(w["mode"], w["status"]) for w in workers}, {("subprocess", "done")})
        self.assertTrue(all(isinstance(w["pid"], int) for w in workers))
        for worker in workers:
            spec = fx.read_json(*worker["spec_path"].split("/"))
            self.assertEqual(spec["api_key_env_var"], "SUDARSHAN_FACTORY_API_KEY")

        summary = SpendLedger(ledger_path).summary()
        self.assertGreater(summary["spent_usd"], 0)
        self.assertAlmostEqual(float(summary["spent_usd"]), state["budget"]["spent_usd"], places=4)
        self.assertIn("Ledger totals (all runs)", read(fx.path("COMPLETION_REPORT.md")))

        secret = SECRET.encode()
        for directory, _dirs, files in os.walk(fx.root):
            for name in files:
                path = os.path.join(directory, name)
                with open(path, "rb") as handle:
                    self.assertNotIn(secret, handle.read(), path)


if __name__ == "__main__":
    unittest.main()
