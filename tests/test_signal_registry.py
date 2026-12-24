#!/usr/bin/env python3
"""SUDARSHAN_HOST_CONTRACT.json is the single source of truth for [SYSTEM: ...] signals."""

import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import platform_harness  # noqa: E402  # type: ignore
from openclaw_patcher import build_patched_config  # noqa: E402  # type: ignore
from platform_harness import (  # noqa: E402  # type: ignore
    build_generic_spawn_request,
    load_signal_registry,
    parse_signals,
    required_host_capabilities,
    signal_handler,
    system_intercepts,
)


EXPECTED_HANDLERS = {
    "HAAS_REQUEST": "spawn_observer",
    "RELAY_BATON": "resume_orchestrator",
    "JUDGE_PROBE_READY": "spawn_judge_probe",
    "BUDGET_WARNING": "notify_l1",
    "BUDGET_EXCEEDED": "halt_swarm",
    "TASK_COMPLETE": "deliver_completion_report",
    "ESCALATE_TO_STAFF_ENGINEER": "spawn_staff_engineer",
    "12_STRIKE_CEILING_HIT": "halt_and_escalate",
    "L1_ESCALATION": "notify_l1",
    "HOURLY_UPDATE": "notify_l1",
    "PHASE_0_SEARCH_LIMIT_HIT": "force_gate_0",
    "PHASE_TIMEOUT": "force_gate_check",
    "SEARXNG_OFFLINE": "notify_l1",
    "SEARXNG_TIMEOUT": "notify_l1",
    "CONTRACT_MUTATION_EVENT": "halt_downstream_squads",
}
CAPABILITIES = [
    "spawn_subagent",
    "list_subagents",
    "kill_subagent",
    "kill_all_subagents",
    "stream_output",
    "intercept_system_signals",
    "workspace_filesystem_rw",
    "shell_exec",
]
SKIP_DIRS = {
    ".git", ".hg", "node_modules", "build", "dist", "__pycache__", ".venv", "venv",
    ".sudarshan", ".tox", ".mypy_cache", ".ruff_cache", ".pytest_cache",
}
SOURCE_SUFFIXES = (".py", ".js", ".mjs", ".cjs")
# A line carrying this marker may contain a deliberately unregistered signal (test fixtures only).
IGNORE_PRAGMA = "signal-registry: ignore"
MARKER = re.compile(r"\[SYSTEM: ([A-Z0-9_]+)\]")


def _unregistered(name):
    # Built at runtime so the source scan never sees a literal unregistered marker.
    return "[SYSTEM: " + name + "]"


def _scan_tree():
    found = {}
    for current, dirs, files in os.walk(ROOT):
        dirs[:] = [name for name in dirs if name not in SKIP_DIRS and not name.endswith(".egg-info")]
        for name in files:
            if not name.endswith(SOURCE_SUFFIXES):
                continue
            path = Path(current) / name
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if IGNORE_PRAGMA in line:
                    continue
                for match in MARKER.finditer(line):
                    found.setdefault(match.group(1), []).append(f"{path.relative_to(ROOT).as_posix()}:{number}")
    return found


class TestSignalRegistry(unittest.TestCase):
    def test_every_signal_in_python_and_javascript_sources_is_registered(self):
        found = _scan_tree()
        registry = load_signal_registry()
        self.assertIn("SEARXNG_OFFLINE", found, "the scan should see search.js")
        unregistered = {name: places for name, places in found.items() if name not in registry}
        self.assertEqual(unregistered, {}, "add these signals to SUDARSHAN_HOST_CONTRACT.json 'signals'")

    def test_registry_covers_required_signals_with_their_handlers(self):
        registry = load_signal_registry()
        for name, handler in EXPECTED_HANDLERS.items():
            with self.subTest(signal=name):
                self.assertIn(name, registry)
                self.assertEqual(registry[name]["handler"], handler)
                self.assertTrue(registry[name]["description"].strip())
                self.assertTrue(registry[name]["emitted_by"])
                self.assertTrue(all(isinstance(item, str) and item for item in registry[name]["emitted_by"]))

    def test_contract_json_intercepts_and_pattern_are_derived_from_signals(self):
        contract = json.loads((ROOT / "SUDARSHAN_HOST_CONTRACT.json").read_text(encoding="utf-8"))
        derived = {f"[SYSTEM: {name}]": entry["handler"] for name, entry in contract["signals"].items()}
        self.assertEqual(contract["system_intercepts"], derived)
        self.assertEqual(system_intercepts(), derived)
        self.assertEqual(contract["signal_pattern"], platform_harness.SIGNAL_PATTERN.pattern)

    def test_required_capabilities_come_from_the_contract(self):
        self.assertEqual(required_host_capabilities(), CAPABILITIES)

    def test_registry_results_are_copies(self):
        registry = load_signal_registry()
        registry["HAAS_REQUEST"]["handler"] = "tampered"
        registry.pop("TASK_COMPLETE")
        self.assertEqual(load_signal_registry()["HAAS_REQUEST"]["handler"], "spawn_observer")
        self.assertIn("TASK_COMPLETE", load_signal_registry())

    def test_signal_handler_accepts_marker_or_bare_name(self):
        self.assertEqual(signal_handler("[SYSTEM: L1_ESCALATION]"), "notify_l1")
        self.assertEqual(signal_handler("PHASE_TIMEOUT"), "force_gate_check")
        self.assertIsNone(signal_handler(_unregistered("NOT_A_SIGNAL")))

    def test_consumers_use_the_registry(self):
        patched = build_patched_config({})
        self.assertEqual(patched["system_intercepts"], system_intercepts())
        request = build_generic_spawn_request(task="Build", model="default", workspace_root="/workspace")
        self.assertEqual(request["signals"], system_intercepts())
        self.assertEqual(request["required_capabilities"], CAPABILITIES)

    def test_a_different_contract_file_is_loaded_and_reloaded(self):
        temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp_dir, True)
        path = os.path.join(temp_dir, "SUDARSHAN_HOST_CONTRACT.json")
        contract = json.loads((ROOT / "SUDARSHAN_HOST_CONTRACT.json").read_text(encoding="utf-8"))
        contract["signals"]["HOURLY_UPDATE"]["handler"] = "post_summary"
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(contract, handle)
        self.assertEqual(load_signal_registry(path)["HOURLY_UPDATE"]["handler"], "post_summary")
        self.assertEqual(system_intercepts(path)["[SYSTEM: HOURLY_UPDATE]"], "post_summary")

        contract["signals"]["HOURLY_UPDATE"]["handler"] = "post_digest"
        contract["signals"]["EXTRA_SIGNAL_FOR_TEST"] = {"handler": "noop", "emitted_by": ["test"], "description": "test"}
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(contract, handle, indent=2)
        reloaded = load_signal_registry(path)
        self.assertEqual(reloaded["HOURLY_UPDATE"]["handler"], "post_digest")
        self.assertIn("EXTRA_SIGNAL_FOR_TEST", reloaded)

    def test_malformed_contract_is_rejected(self):
        temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp_dir, True)
        base = json.loads((ROOT / "SUDARSHAN_HOST_CONTRACT.json").read_text(encoding="utf-8"))
        broken_entries = (
            {"emitted_by": ["x"], "description": "no handler"},
            {"handler": "ok", "emitted_by": [], "description": "no emitters"},
            {"handler": "ok", "emitted_by": ["x"], "description": " "},
            {"handler": "bad handler", "emitted_by": ["x"], "description": "space in handler"},
        )
        for index, entry in enumerate(broken_entries):
            with self.subTest(entry=entry):
                contract = json.loads(json.dumps(base))
                contract["signals"]["BROKEN"] = entry
                path = os.path.join(temp_dir, f"contract_{index}.json")
                with open(path, "w", encoding="utf-8") as handle:
                    json.dump(contract, handle)
                with self.assertRaises(ValueError):
                    load_signal_registry(path)
        contract = json.loads(json.dumps(base))
        contract["signals"] = {"lower_case": {"handler": "x", "emitted_by": ["x"], "description": "x"}}
        path = os.path.join(temp_dir, "lower.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(contract, handle)
        with self.assertRaises(ValueError):
            load_signal_registry(path)


class TestParseSignals(unittest.TestCase):
    def test_detail_is_the_rest_of_the_line_without_a_leading_separator(self):
        self.assertEqual(
            parse_signals("[SYSTEM: HAAS_REQUEST] \u2014 12_STRIKE_CEILING_HIT. Swarm should halt."),
            [("HAAS_REQUEST", "12_STRIKE_CEILING_HIT. Swarm should halt.")],
        )
        self.assertEqual(parse_signals("[SYSTEM: BUDGET_WARNING] At 85.0%"), [("BUDGET_WARNING", "At 85.0%")])
        self.assertEqual(parse_signals("[SYSTEM: RELAY_BATON]: resume now"), [("RELAY_BATON", "resume now")])
        self.assertEqual(parse_signals("[SYSTEM: PHASE_TIMEOUT]"), [("PHASE_TIMEOUT", "")])

    def test_multiple_lines_and_markers_keep_their_order(self):
        text = (
            "SEARCH #40/40\r\n"
            "  [SYSTEM: ESCALATE_TO_STAFF_ENGINEER] grunt_N3\n"
            "noise without signals\n"
            "[SYSTEM: 12_STRIKE_CEILING_HIT] [SYSTEM: HAAS_REQUEST] halt the swarm\n"
        )
        self.assertEqual(
            parse_signals(text),
            [
                ("ESCALATE_TO_STAFF_ENGINEER", "grunt_N3"),
                ("12_STRIKE_CEILING_HIT", ""),
                ("HAAS_REQUEST", "halt the swarm"),
            ],
        )

    def test_markers_inside_json_and_prose_are_found(self):
        line = '{"error":"[SYSTEM: SEARXNG_OFFLINE] SearXNG is unreachable at http://127.0.0.1:8080."}'
        self.assertEqual(parse_signals(line), [("SEARXNG_OFFLINE", 'SearXNG is unreachable at http://127.0.0.1:8080."}')])
        self.assertEqual(parse_signals("Emitting [SYSTEM: L1_ESCALATION] now"), [("L1_ESCALATION", "now")])

    def test_unregistered_names_are_returned_for_the_caller_to_check(self):
        parsed = parse_signals(_unregistered("SOMETHING_NEW") + " detail")
        self.assertEqual(parsed, [("SOMETHING_NEW", "detail")])
        self.assertNotIn(parsed[0][0], load_signal_registry())

    def test_malformed_markers_and_empty_input_yield_nothing(self):
        for text in ("", None, "[system: haas_request]", "[SYSTEM:HAAS_REQUEST]", "[SYSTEM: HAAS REQUEST]",
                     "[SYSTEM: haas_request]", "SYSTEM: HAAS_REQUEST"):
            with self.subTest(text=text):
                self.assertEqual(parse_signals(text), [])

    def test_long_details_are_bounded(self):
        parsed = parse_signals("[SYSTEM: HOURLY_UPDATE] " + "x" * 5000)
        self.assertEqual(parsed[0][0], "HOURLY_UPDATE")
        self.assertLessEqual(len(parsed[0][1]), 1000)


if __name__ == "__main__":
    unittest.main()
