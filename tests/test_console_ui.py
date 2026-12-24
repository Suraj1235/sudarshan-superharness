import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import types
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

import console_ui
from console_ui import (
    EventPrinter,
    EventTailer,
    display_width,
    follow,
    format_event,
    load_factory_state,
    load_ledger_summary,
    load_state,
    prompt_human,
    read_events,
    redact,
    redact_obj,
    render_factory,
    render_ledger,
    render_status,
)


ROOT = Path(__file__).resolve().parents[1]
SGR = re.compile(r"\x1b\[[0-9;]*m")
# Built at runtime so the repository never contains token-shaped literals.
FAKE_KEY = "sk-" + "Q" * 6 + "abcdefghijklmnop1234"
FAKE_BEARER = "Zx9" * 8

PLAN_DONE = [
    {"id": "T1", "description": "Implement calculator", "status": "done", "depends_on": []},
    {"id": "T2", "description": "Test calculator", "status": "done", "depends_on": ["T1"]},
]

# Shapes copied from `sudarshan build` with examples/demo_command_bridge.py (paths shortened).
DEMO_EVENTS = [
    {"event_id": 1, "timestamp": "2026-12-24T16:33:23.338446+00:00", "step": 1, "kind": "model_action",
     "action": {"action": "set_plan", "tasks": [
         {"id": "T1", "description": "Implement calculator", "status": "in_progress", "depends_on": []},
         {"id": "T2", "description": "Test calculator", "status": "pending", "depends_on": ["T1"]}]},
     "observation": {"ok": True, "result": {"tasks": 2}}},
    {"event_id": 2, "timestamp": "2026-12-24T16:33:23.409879+00:00", "step": 2, "kind": "model_action",
     "action": {"action": "write_file", "path": "calc.py", "content": "def add(a, b):\n    return a + b\n"},
     "observation": {"ok": True, "result": {"path": "calc.py", "bytes": 32, "sha256": "ba1a531f"}}},
    {"event_id": 3, "timestamp": "2026-12-24T16:33:23.474010+00:00", "step": 3, "kind": "model_action",
     "action": {"action": "set_plan", "tasks": PLAN_DONE[:1] + [dict(PLAN_DONE[1], status="in_progress")]},
     "observation": {"ok": True, "result": {"tasks": 2}}},
    {"event_id": 4, "timestamp": "2026-12-24T16:33:23.551858+00:00", "step": 4, "kind": "model_action",
     "action": {"action": "write_file", "path": "test_calc.py", "content": "import unittest\n"},
     "observation": {"ok": True, "result": {"path": "test_calc.py", "bytes": 186, "sha256": "6fab4bc2"}}},
    {"event_id": 5, "timestamp": "2026-12-24T16:33:23.621684+00:00", "step": 5, "kind": "model_action",
     "action": {"action": "set_plan", "tasks": PLAN_DONE}, "observation": {"ok": True, "result": {"tasks": 2}}},
    {"event_id": 6, "timestamp": "2026-12-24T16:33:23.824817+00:00", "step": 6, "kind": "model_action",
     "action": {"action": "finish", "summary": "Calculator library implemented and verified."},
     "observation": {"ok": True, "result": {"completed": True, "report": "COMPLETION_REPORT.md"}}},
]
VERIFICATION = [
    {"argv": ["python", "-m", "compileall", "-q", "."], "cwd": ".", "returncode": 0, "timed_out": False,
     "duration_seconds": 0.065, "stdout": "", "stderr": "", "stdout_truncated": False, "stderr_truncated": False},
    {"argv": ["python", "-m", "unittest", "discover", "-q"], "cwd": ".", "returncode": 0, "timed_out": False,
     "duration_seconds": 0.065, "stdout": "", "stderr": "Ran 1 test in 0.000s\n\nOK\n",
     "stdout_truncated": False, "stderr_truncated": False},
]
DEMO_STATE = {
    "schema_version": 1, "engine_id": "engine_b4d1070fe6734f21",
    "created_at": "2026-12-24T16:33:23.249606+00:00", "updated_at": "2026-12-24T16:33:23.828984+00:00",
    "status": "COMPLETED",
    "directive": "# Demo Build Specification\n\nBuild a small, production-quality Python package.",
    "directive_sha256": "ee2c32d3", "model": "demo", "step": 6, "event_count": 6, "plan": PLAN_DONE,
    "verification_commands": [], "required_verification_commands": [],
    "usage": {"input_tokens": 60, "output_tokens": 30, "cost_usd": 0.0},
    "retry": {"consecutive_retries": 0, "total_retries": 0, "next_retry_at": None, "first_retry_at": None,
              "last_error": None},
    "human_request": None,
    "completion": {"completed_at": "2026-12-24T16:33:23.824784+00:00",
                   "summary": "Calculator library implemented and verified.", "verification": VERIFICATION},
    "last_error": None, "recent_events": DEMO_EVENTS[-2:],
    "limits": {"max_steps": 200, "max_cost_usd": None, "max_input_tokens": None, "max_output_tokens": None,
               "max_output_tokens_per_call": 8192},
}

FACTORY_STATE = {
    "schema_version": 1, "run_id": "factory_ab12cd34", "status": "WAITING_HUMAN", "phase": "phase_2_execution",
    "phase_history": [
        {"phase": "phase_0_research", "started_at": "2026-12-24T14:00:00+00:00", "ended_at": "2026-12-24T14:22:00+00:00"},
        {"phase": "phase_1_contract", "started_at": "2026-12-24T14:22:00+00:00", "ended_at": "2026-12-24T15:05:00+00:00"},
        {"phase": "phase_2_execution", "started_at": "2026-12-24T15:05:00+00:00", "ended_at": None},
    ],
    "gates": {
        "dag": {"passed": True, "exit_code": 0, "checked_at": "2026-12-24T15:06:00+00:00", "checks": []},
        "2": {"passed": False, "exit_code": 1, "checked_at": "2026-12-24T14:41:00+00:00",
              "checks": [["execution plan v2", False, "template content unchanged"], ["pre-mortem", True, ""]]},
        "0": {"passed": True, "exit_code": 0, "checked_at": "2026-12-24T14:21:00+00:00",
              "checks": [["manifest sources", True, "6 sources"]]},
        "4b": {"passed": True, "exit_code": 0, "checked_at": "2026-12-24T15:01:00+00:00", "checks": []},
    },
    "agents": [
        {"agent_id": "a1", "role": "research-commander", "task": "Market and API research", "status": "done",
         "started_at": "2026-12-24T14:00:00+00:00", "ended_at": "2026-12-24T14:20:00+00:00", "cost_usd": 1.12,
         "steps": 22, "state_dir": ".sudarshan/agents/a1"},
        {"agent_id": "a7", "role": "grunt", "task": "N3 build search page", "status": "running",
         "started_at": "2026-12-24T15:06:00+00:00", "ended_at": None, "cost_usd": 0.12, "steps": 9,
         "state_dir": ".sudarshan/agents/a7"},
        {"agent_id": "a8", "role": "grunt", "task": "N4 ranking service", "status": "failed",
         "started_at": "2026-12-24T15:06:00+00:00", "ended_at": "2026-12-24T15:30:00+00:00", "cost_usd": 0.44,
         "steps": 14, "state_dir": ".sudarshan/agents/a8"},
    ],
    "signals": [
        {"at": "2026-12-24T14:41:00+00:00", "signal": "L1_ESCALATION", "source": "taskmanager",
         "handler": "pm_review", "detail": "Gate 2 failed"},
        {"at": "2026-12-24T15:31:00+00:00", "signal": "HAAS_REQUEST", "source": "factory_controller",
         "handler": "ask_human", "detail": "Ambiguous database choice"},
    ],
    "strikes": {"by_worker": {"N3": 1, "N4": 2}, "staff_interventions": 1, "pm_rejections": 1},
    "human_request": {"question": "Should N4 use Postgres full-text search?", "asked_at": "2026-12-24T15:31:00+00:00",
                      "asked_by": "staff-engineer"},
    "budget": {"cap_usd": 60.0, "spent_usd": 3.2, "by_phase": {"phase_0_research": 1.1}},
    "updated_at": "2026-12-24T15:31:00+00:00",
}


def with_usage(event, *, delta_cost=0.0031, total_cost=0.41):
    result = dict(event)
    result["usage_delta"] = {"input_tokens": 12400, "output_tokens": 300, "cached_input_tokens": 9000,
                             "cache_write_input_tokens": 0, "reasoning_tokens": 40, "cost_usd": delta_cost,
                             "latency_seconds": 2.5}
    result["usage_total"] = {"input_tokens": 50000, "output_tokens": 2000, "cost_usd": total_cost}
    result["status"] = "RUNNING"
    return result


def action_event(action, observation, step=12, **extra):
    event = {"event_id": step, "timestamp": "2026-12-24T16:00:00+00:00", "step": step, "kind": "model_action",
             "action": action, "observation": observation}
    event.update(extra)
    return event


def replace_file(source, target):
    # Windows refuses to replace a file while a reader has it open; retry like the engine does.
    for attempt in range(100):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == 99:
                raise
            time.sleep(0.01)


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    replace_file(tmp, path)


def append_text(path, text):
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()


class FakeTTY(io.StringIO):
    def isatty(self):
        return True


class FormatEventTests(unittest.TestCase):
    def test_write_file_with_usage_shows_target_result_tokens_cost_and_budget(self):
        event = with_usage(action_event({"action": "write_file", "path": "src/app.js", "content": "SECRET_BODY"},
                                        {"ok": True, "result": {"path": "src/app.js", "bytes": 11}}))
        line = format_event(event, budget_cap=60)
        self.assertTrue(line.startswith("[012] write_file"), line)
        for piece in ("src/app.js", " ok", "12.4k/0.3k tok", "$0.0031", "total $0.41 / $60.00"):
            self.assertIn(piece, line)
        self.assertNotIn("SECRET_BODY", line)
        self.assertNotIn("\n", line)

    def test_legacy_event_without_new_fields(self):
        line = format_event(DEMO_EVENTS[1])
        self.assertEqual(line.split(), ["[002]", "write_file", "calc.py", "ok"])
        self.assertNotIn("tok", line)
        self.assertNotIn("$", line)

    def test_every_demo_event_renders_one_line(self):
        for event in DEMO_EVENTS:
            line = format_event(event)
            self.assertIsNotNone(line)
            self.assertNotIn("def add", line)
        self.assertIn("2 tasks (2 done)", format_event(DEMO_EVENTS[4]))

    def test_run_command_success_failure_and_timeout(self):
        argv = ["/opt/tools/bin/python3", "-m", "pytest", "-q"]
        ok = action_event({"action": "run_command", "argv": argv},
                          {"ok": True, "result": {"argv": argv, "returncode": 0, "timed_out": False,
                                                  "duration_seconds": 2.5, "stdout": "FULL OUTPUT " * 50, "stderr": ""}})
        line = format_event(ok)
        self.assertIn("python3 -m pytest -q", line)
        self.assertNotIn("/opt/tools", line)
        self.assertIn("ok", line)
        self.assertIn("2.5s", line)
        self.assertNotIn("FULL OUTPUT", line)

        failed = action_event({"action": "run_command", "argv": argv},
                              {"ok": False, "result": {"argv": argv, "returncode": 1, "timed_out": False,
                                                       "duration_seconds": 3.0,
                                                       "stdout": "secret-stdout-line\n" * 100 + "1 failed, 4 passed in 0.41s\n",
                                                       "stderr": ""}})
        line = format_event(failed)
        self.assertIn("exit 1", line)
        self.assertIn("1 failed, 4 passed in 0.41s", line)
        self.assertNotIn("secret-stdout-line", line)

        timed_out = action_event({"action": "run_command", "argv": argv},
                                 {"ok": False, "result": {"argv": argv, "returncode": -9, "timed_out": True,
                                                          "stdout": "", "stderr": ""}})
        self.assertIn("timeout", format_event(timed_out))

    def test_other_actions_never_print_contents(self):
        read = action_event({"action": "read_file", "path": "notes.txt"},
                            {"ok": True, "result": {"path": "notes.txt", "content": "PRIVATE FILE BODY", "total_chars": 17}})
        line = format_event(read)
        self.assertIn("read_file", line)
        self.assertIn("notes.txt", line)
        self.assertNotIn("PRIVATE FILE BODY", line)
        edit = action_event({"action": "edit_file", "path": "a.py", "old_text": "OLD_TEXT", "new_text": "NEW_TEXT"},
                            {"ok": False, "error": "expected 1 exact match(es), found 0: a.py"})
        line = format_event(edit)
        self.assertIn("error", line)
        self.assertIn("expected 1 exact match(es), found 0", line)
        self.assertNotIn("OLD_TEXT", line)
        listing = action_event({"action": "list_files"}, {"ok": True, "result": {"files": ["a", "b"], "total_files": 2}})
        self.assertIn("2 files", format_event(listing))
        delete = action_event({"action": "delete_file", "path": "old.txt"}, {"ok": True, "result": {"deleted": True}})
        self.assertIn("old.txt", format_event(delete))
        verification = action_event({"action": "set_verification", "commands": [["python", "-m", "pytest", "-q"]]},
                                    {"ok": True, "result": {"commands": 1}})
        self.assertIn("1 command: python -m pytest -q", format_event(verification))
        plugin = action_event({"action": "search_web", "query": "bm25 ranking"}, {"ok": True, "result": {}})
        self.assertIn("bm25 ranking", format_event(plugin))

    def test_invalid_action_question_and_answer(self):
        invalid = action_event(None, {"ok": False, "error": "invalid JSON action: Expecting value"})
        self.assertIn("invalid", format_event(invalid))
        self.assertIn("Expecting value", format_event(invalid))
        question = action_event({"action": "request_human", "question": "Which database?"},
                                {"ok": True, "result": {"paused": True, "question": "Which database?"}})
        line = format_event(question)
        self.assertTrue(line.startswith("[012] question"), line)
        self.assertIn("Which database?", line)
        answer = {"event_id": 13, "step": 12, "kind": "human_input",
                  "observation": {"ok": True, "question": "Which database?", "input": "Postgres"}}
        self.assertIn("answer", format_event(answer))
        self.assertIn("Postgres", format_event(answer))

    def test_finish_prints_verification_per_command_and_completed_line(self):
        event = with_usage(action_event(
            {"action": "finish", "summary": "Built and verified."},
            {"ok": True, "result": {"completed": True, "report": "COMPLETION_REPORT.md", "verification": VERIFICATION}}))
        lines = format_event(event, budget_cap=60).splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("PASS", lines[0])
        self.assertIn("python -m compileall -q .", lines[0])
        self.assertIn("PASS", lines[1])
        self.assertIn("completed", lines[2])
        self.assertIn("Built and verified.", lines[2])
        self.assertIn("COMPLETION_REPORT.md", lines[2])
        self.assertIn("total $0.41 / $60.00", lines[2])

        failing = {"argv": ["python", "-m", "pytest", "-q"], "returncode": 1, "timed_out": False,
                   "duration_seconds": 1.0, "stdout": "E   assert 4 == 5\n1 failed in 0.2s\n", "stderr": ""}
        rejected = action_event({"action": "finish", "summary": "done"},
                                {"ok": False, "error": "verification failed; repair the project before finishing",
                                 "result": failing})
        lines = format_event(rejected).splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("FAIL", lines[0])
        self.assertIn("exit 1", lines[0])
        self.assertIn("1 failed in 0.2s", lines[0])
        self.assertIn("FAIL", lines[1])
        self.assertIn("verification failed", lines[1])

    def test_retry_failure_and_budget_lines(self):
        retry = {"event_id": 7, "step": 12, "kind": "provider_retry",
                 "observation": {"ok": False, "status_code": 429, "error": "rate limited", "wait_seconds": 20, "attempt": 2}}
        line = format_event(retry)
        self.assertIn("[012] retry", line)
        self.assertIn("HTTP 429 \u00b7 waiting 20s (attempt 2)", line)
        network = {"event_id": 8, "step": 12, "kind": "provider_retry",
                   "observation": {"ok": False, "status_code": None, "error": "timed out", "wait_seconds": 5, "attempt": 1}}
        self.assertIn("network error", format_event(network))
        failure = {"event_id": 9, "step": 12, "kind": "provider_failure",
                   "observation": {"ok": False, "status_code": 401, "error": "unauthorized"}}
        self.assertIn("HTTP 401", format_event(failure))
        warning = {"event_id": 10, "step": 30, "kind": "budget_warning",
                   "observation": {"ok": True, "cost_usd": 48.0, "max_cost_usd": 60.0}}
        line = format_event(warning)
        self.assertIn("budget", line)
        self.assertIn("80% used", line)
        self.assertIn("$48.00 of $60.00", line)
        legacy_stop = {"event_id": 11, "step": 31, "kind": "budget_stop",
                       "observation": {"ok": False, "error": "cost ceiling reached: $60.000000 >= $60.000000"}}
        line = format_event(legacy_stop)
        self.assertIn("STOP", line)
        self.assertIn("cost ceiling reached", line)

    def test_status_changes(self):
        self.assertIn("RUNNING \u2192 COMPLETED", format_event({"kind": "status", "from": "RUNNING", "to": "COMPLETED"}))
        self.assertIsNone(format_event({"kind": "status", "from": "RUNNING", "to": "WAITING_RETRY"}))
        self.assertIsNone(format_event({"kind": "status", "from": "WAITING_RETRY", "to": "RUNNING"}))
        self.assertIsNone(format_event({"kind": "status", "from": "PAUSED", "to": "PAUSED"}))
        self.assertIn("READY \u2192 RUNNING", format_event({"kind": "status", "from": "READY", "to": "RUNNING", "step": 0}))

    def test_engine_control_events(self):
        cases = {
            "max_steps": ({"ok": False, "error": "maximum step count reached: 200"}, "maximum step count"),
            "paused": ({"ok": True, "reason": "keyboard interrupt"}, "keyboard interrupt"),
            "stop_requested": ({"ok": True}, "stop requested"),
        }
        for kind, (observation, expected) in cases.items():
            line = format_event({"event_id": 1, "step": 5, "kind": kind, "observation": observation})
            self.assertIn(expected, line, kind)
        reopened = {"event_id": 2, "step": 5, "kind": "reopened",
                    "observation": {"ok": True, "from": "BUDGET_EXCEEDED", "to": "READY", "reason": "more budget",
                                    "limits": {"max_cost_usd": 80.0, "max_steps": 300}}}
        line = format_event(reopened)
        for piece in ("reopened", "BUDGET_EXCEEDED \u2192 READY", "max_cost_usd $80.00", "max_steps 300", "more budget"):
            self.assertIn(piece, line)

    def test_factory_events_and_unknown_kinds(self):
        base = {"event_id": 4, "timestamp": "2026-12-24T15:00:00+00:00", "phase": "phase_1_contract"}
        cases = [
            ({"kind": "phase_started", "detail": {}}, "phase_1_contract started"),
            ({"kind": "gate_checked", "detail": {"gate": "2", "passed": False, "exit_code": 1}}, "gate 2 FAIL (exit 1)"),
            ({"kind": "agent_spawned", "agent_id": "a7", "role": "grunt", "detail": {"task": "N3 page"}}, "a7 grunt spawned"),
            ({"kind": "agent_finished", "agent_id": "a7", "role": "grunt", "detail": {"status": "done", "cost_usd": 0.12}}, "$0.12"),
            ({"kind": "signal", "detail": {"signal": "HAAS_REQUEST", "source": "taskmanager", "handler": "ask"}}, "HAAS_REQUEST from taskmanager"),
            ({"kind": "strike_recorded", "detail": {"worker_id": "N3", "count": 2, "description": "flaky"}}, "N3 strike 2"),
            ({"kind": "human_request", "detail": {"question": "Pick a DB"}}, "Pick a DB"),
            ({"kind": "halted", "detail": {"reason": "12 strike ceiling"}}, "12 strike ceiling"),
            ({"kind": "completed", "detail": {}}, "factory run completed"),
            ({"kind": "mystery_kind", "detail": {"answer": 42}}, "answer=42"),
        ]
        for extra, expected in cases:
            event = dict(base, **extra)
            line = format_event(event)
            self.assertIsNotNone(line, extra["kind"])
            self.assertIn(expected, line, extra["kind"])
            self.assertTrue(line.startswith("#4"), line)
        self.assertIsNone(format_event({"no": "kind"}))
        self.assertIsNone(format_event("not an event"))
        self.assertIsNotNone(format_event({"kind": "model_action", "action": "garbage", "observation": None, "step": "x"}))

    def test_color_on_and_off(self):
        event = with_usage(action_event({"action": "write_file", "path": "a.py"}, {"ok": True, "result": {}}))
        plain = format_event(event, budget_cap=60)
        colored = format_event(event, color=True, budget_cap=60)
        self.assertNotIn("\x1b", plain)
        self.assertIn("\x1b[", colored)
        self.assertEqual(SGR.sub("", colored), plain)
        status = format_event({"kind": "status", "from": "RUNNING", "to": "FAILED"}, color=True)
        self.assertIn("\x1b[1;31m", status)

    def test_errors_are_truncated_to_width(self):
        long_error = "boom " * 200
        event = with_usage(action_event({"action": "edit_file", "path": "src/" + "deep/" * 20 + "file.py"},
                                        {"ok": False, "error": long_error}))
        for width in (40, 60, 80, 120):
            for color in (False, True):
                line = format_event(event, width=width, budget_cap=60, color=color)
                self.assertLessEqual(display_width(SGR.sub("", line)), width, (width, line))
        self.assertIn("file.py", format_event(event, width=80))
        unbounded = format_event(event)
        self.assertLess(len(unbounded), 400)
        wide = action_event({"action": "write_file", "path": "\u6587\u4ef6" * 30 + ".txt"}, {"ok": True})
        self.assertLessEqual(display_width(format_event(wide, width=50)), 50)

    def test_terminal_escape_sequences_are_stripped(self):
        hostile = "evil\x1b]0;pwned title\x07\x1b[2J\x1b[31mred\x9b31m\u202eflip\x00\x08.py"
        event = action_event({"action": "write_file", "path": hostile},
                             {"ok": False, "error": "bad\x1b[1A\x1b[2Kline\nsecond\rthird"})
        for color in (False, True):
            line = format_event(event, color=color)
            remaining = SGR.sub("", line) if color else line
            for char in ("\x1b", "\x07", "\x9b", "\u202e", "\x00", "\x08", "\r"):
                self.assertNotIn(char, remaining)
            self.assertNotIn("\n", line)
            self.assertNotIn("pwned", line)
            self.assertIn("evil", line)
            self.assertIn("red", line)
        question = action_event({"action": "request_human", "question": "\x1b[8mhidden?\x1b[0m Pick one"}, {"ok": True})
        self.assertIn("hidden? Pick one", format_event(question))

    def test_secret_looking_values_are_redacted(self):
        error = (f"request failed with headers {{'Authorization': 'Bearer {FAKE_BEARER}'}} "
                 f"key={FAKE_KEY} x-api-key: abc123secret proxy https://user:pa55word@proxy.local/")
        event = action_event({"action": "run_command", "argv": ["curl", "-H", f"Authorization: Bearer {FAKE_BEARER}"]},
                             {"ok": False, "error": error})
        line = format_event(event)
        for secret in (FAKE_BEARER, FAKE_KEY, "abc123secret", "pa55word"):
            self.assertNotIn(secret, line)
        self.assertIn("[REDACTED]", line)
        self.assertEqual(redact("Authorization: Basic dXNlcjpwYXNz"), "Authorization: Basic [REDACTED]")
        self.assertEqual(redact("plain words and max_tokens=8192"), "plain words and max_tokens=8192")
        cleaned = redact_obj({"api_key": "hunter2", "nested": [{"note": f"token={FAKE_KEY}"}], "count": 3})
        self.assertEqual(cleaned["api_key"], "[REDACTED]")
        self.assertNotIn(FAKE_KEY, json.dumps(cleaned))
        self.assertEqual(cleaned["count"], 3)

    def test_zero_cost_total_shows_tokens(self):
        event = action_event({"action": "write_file", "path": "a"}, {"ok": True},
                             usage_total={"input_tokens": 1500, "output_tokens": 500, "cost_usd": 0.0})
        self.assertIn("total 2.0k tok", format_event(event))


class EventPrinterTests(unittest.TestCase):
    def test_printer_as_on_event_callback(self):
        stream = io.StringIO()
        printer = EventPrinter(stream, color=False, budget_cap=60)
        for event in DEMO_EVENTS:
            printer(with_usage(event))
        printer({"kind": "status", "from": "RUNNING", "to": "WAITING_RETRY"})
        printer({"kind": "status", "from": "RUNNING", "to": "COMPLETED"})
        lines = stream.getvalue().splitlines()
        self.assertEqual(len(lines), 7)
        self.assertEqual(printer.lines_written, 7)
        self.assertTrue(all("total $0.41 / $60.00" in line for line in lines[:6]))
        self.assertIn("RUNNING \u2192 COMPLETED", lines[-1])

    def test_printer_never_raises(self):
        class Broken(io.StringIO):
            def write(self, _text):
                raise OSError("pipe closed")

        printer = EventPrinter(Broken(), color=False)
        printer(DEMO_EVENTS[0])
        printer({"kind": "model_action", "action": {"action": 5}, "observation": [], "usage_delta": "bad"})
        printer(None)

    def test_color_is_automatic_for_tty_without_no_color(self):
        with mock.patch.object(console_ui, "_enable_windows_vt", return_value=True):
            with mock.patch.dict(os.environ, {"TERM": "xterm"}, clear=False):
                os.environ.pop("NO_COLOR", None)
                self.assertTrue(EventPrinter(FakeTTY()).color)
                self.assertFalse(EventPrinter(io.StringIO()).color)
            with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
                self.assertFalse(EventPrinter(FakeTTY()).color)
        stream = FakeTTY()
        EventPrinter(stream, color=True, width=80)(with_usage(DEMO_EVENTS[1]))
        self.assertIn("\x1b[", stream.getvalue())

    def test_ascii_fallback_when_stream_cannot_encode_symbols(self):
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="ascii", errors="strict", newline="\n")
        printer = EventPrinter(stream, color=False)
        printer({"kind": "status", "from": "RUNNING", "to": "COMPLETED"})
        printer({"event_id": 1, "step": 2, "kind": "provider_retry",
                 "observation": {"status_code": 429, "wait_seconds": 20, "attempt": 2}})
        printer(action_event({"action": "write_file", "path": "caf\u00e9/\u6587.txt"}, {"ok": True}))
        stream.flush()
        text = raw.getvalue().decode("ascii")
        self.assertIn("RUNNING -> COMPLETED", text)
        self.assertIn("HTTP 429 - waiting 20s", text)
        self.assertIn("caf?/?.txt", text)


class FollowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = self.tmp.name
        self.state_dir = os.path.join(self.workspace, ".sudarshan")
        self.state_path = os.path.join(self.state_dir, "engine_state.json")
        self.events_path = os.path.join(self.state_dir, "events.jsonl")

    def write_state(self, status, **extra):
        state = dict(DEMO_STATE, status=status, completion=None, **extra)
        write_json(self.state_path, state)

    def start(self, target):
        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        return thread

    def test_follow_prints_appended_events_including_split_lines_and_stops_when_completed(self):
        self.write_state("RUNNING")

        def writer():
            time.sleep(0.1)
            append_text(self.events_path, json.dumps(DEMO_EVENTS[0]) + "\n")
            second = json.dumps(DEMO_EVENTS[1]) + "\n"
            append_text(self.events_path, second[:25])
            time.sleep(0.2)
            append_text(self.events_path, second[25:])
            append_text(self.events_path, json.dumps(DEMO_EVENTS[2]) + "\n")
            time.sleep(0.1)
            self.write_state("COMPLETED")

        self.start(writer)
        stream = io.StringIO()
        state = follow(self.workspace, stream=stream, poll_interval=0.02, timeout=10)
        self.assertEqual(state["status"], "COMPLETED")
        lines = stream.getvalue().splitlines()
        self.assertEqual([line[:5] for line in lines[:3]], ["[001]", "[002]", "[003]"])
        self.assertEqual(sum("calc.py" in line for line in lines), 1)
        self.assertIn("RUNNING \u2192 COMPLETED", lines[-1])

    def test_follow_stops_on_waiting_status(self):
        self.write_state("RUNNING")

        def writer():
            time.sleep(0.1)
            append_text(self.events_path, json.dumps(action_event(
                {"action": "request_human", "question": "Which DB?"}, {"ok": True}, step=3)) + "\n")
            self.write_state("WAITING_HUMAN", human_request={"question": "Which DB?"})

        self.start(writer)
        stream = io.StringIO()
        started = time.monotonic()
        state = follow(self.workspace, stream=stream, poll_interval=0.02, timeout=10)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(state["status"], "WAITING_HUMAN")
        self.assertRegex(stream.getvalue(), r"\[003\] question\s+Which DB\?")

    def test_follow_times_out(self):
        self.write_state("RUNNING")
        started = time.monotonic()
        state = follow(self.workspace, stream=io.StringIO(), poll_interval=0.02, timeout=0.3)
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.3)
        self.assertLess(elapsed, 3)
        self.assertEqual(state["status"], "RUNNING")
        self.assertIsNone(follow(os.path.join(self.workspace, "missing"), stream=io.StringIO(), timeout=0.1))

    def test_follow_waits_for_files_that_appear_late(self):
        def writer():
            time.sleep(0.3)
            self.write_state("RUNNING")
            for event in DEMO_EVENTS[:2]:
                append_text(self.events_path, json.dumps(event) + "\n")
            time.sleep(0.1)
            self.write_state("COMPLETED")

        self.start(writer)
        stream = io.StringIO()
        state = follow(self.workspace, stream=stream, poll_interval=0.02, timeout=10)
        self.assertEqual(state["status"], "COMPLETED")
        output = stream.getvalue()
        self.assertIn("[001] set_plan", output)
        self.assertIn("[002] write_file", output)

    def test_follow_skips_existing_events_unless_from_start_and_handles_replacement(self):
        self.write_state("RUNNING")
        for event in DEMO_EVENTS[:3]:
            append_text(self.events_path, json.dumps(event) + "\n")

        def writer():
            time.sleep(0.15)
            replacement = self.events_path + ".new"
            with open(replacement, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(dict(DEMO_EVENTS[0], timestamp="new-run")) + "\n")
            replace_file(replacement, self.events_path)
            time.sleep(0.15)
            self.write_state("FAILED", last_error="boom")

        self.start(writer)
        stream = io.StringIO()
        state = follow(self.workspace, stream=stream, poll_interval=0.02, timeout=10)
        self.assertEqual(state["status"], "FAILED")
        lines = stream.getvalue().splitlines()
        self.assertEqual(sum(line.startswith("[001]") for line in lines), 1, lines)
        self.assertFalse(any(line.startswith("[002]") for line in lines), lines)

    def test_follow_from_start_json_lines_and_custom_printer(self):
        os.makedirs(self.state_dir)
        write_json(self.state_path, DEMO_STATE)
        for event in DEMO_EVENTS:
            append_text(self.events_path, json.dumps(event) + "\n")
        stream = io.StringIO()
        state = follow(self.workspace, stream=stream, from_start=True, json_lines=True, timeout=5, poll_interval=0.02)
        self.assertEqual(state["status"], "COMPLETED")
        decoded = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual([event["event_id"] for event in decoded], [1, 2, 3, 4, 5, 6])

        human = io.StringIO()
        follow(self.workspace, stream=human, from_start=True, timeout=5, poll_interval=0.02)
        text = human.getvalue()
        self.assertIn("PASS  python -m compileall -q .", text)
        self.assertIn("completed   Calculator library implemented and verified.", text)

        seen = []
        follow(self.workspace, from_start=True, timeout=5, poll_interval=0.02, printer=seen.append)
        self.assertEqual(len(seen), 6)
        self.assertEqual(follow(self.workspace, stream=io.StringIO(), timeout=5)["status"], "COMPLETED")

    def test_follow_can_watch_a_factory_directory(self):
        factory = os.path.join(self.workspace, ".sudarshan", "factory")
        write_json(os.path.join(factory, "controller_state.json"), dict(FACTORY_STATE, status="RUNNING"))

        def writer():
            time.sleep(0.1)
            append_text(os.path.join(factory, "events.jsonl"), json.dumps(
                {"event_id": 1, "kind": "gate_checked", "phase": "phase_1_contract",
                 "detail": {"gate": "1", "passed": True}}) + "\n")
            time.sleep(0.1)
            write_json(os.path.join(factory, "controller_state.json"), dict(FACTORY_STATE, status="HALTED"))

        self.start(writer)
        stream = io.StringIO()
        state = follow(self.workspace, state_dir=os.path.join(".sudarshan", "factory"), stream=stream,
                       poll_interval=0.02, timeout=10)
        self.assertEqual(state["status"], "HALTED")
        self.assertIn("gate 1 PASS", stream.getvalue())


class EventTailerTests(unittest.TestCase):
    def test_tailer_handles_partial_lines_truncation_and_malformed_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "events.jsonl")
            tailer = EventTailer(path)
            self.assertEqual(tailer.poll(), [])
            append_text(path, '{"event_id": 1, "kind": "a"}\nnot json\n{"event_id": 2, "ki')
            self.assertEqual([e["event_id"] for e in tailer.poll()], [1])
            self.assertEqual(tailer.malformed, 1)
            append_text(path, 'nd": "b"}\n')
            self.assertEqual([e["event_id"] for e in tailer.poll()], [2])
            with open(path, "w", encoding="utf-8") as handle:
                handle.write('{"event_id": 1, "kind": "c"}\n')
            self.assertEqual([e["kind"] for e in tailer.poll()], ["c"])
            self.assertEqual(tailer.resets, 1)
            append_text(path, '{"event_id": 2, "kind": "d"}\n{"event_id": 3, "kind": "half')
            late = EventTailer(path, from_end=True)
            append_text(path, '"}\n')
            self.assertEqual([e["event_id"] for e in late.poll()], [3])
            self.assertEqual([e["event_id"] for e in EventTailer(path, after=2).poll()], [3])
            limited = EventTailer(path)
            self.assertEqual([e["event_id"] for e in limited.poll(limit=2)], [1, 2])
            self.assertEqual([e["event_id"] for e in limited.poll(limit=2)], [3])
            self.assertEqual(limited.poll(limit=2), [])


class RenderTests(unittest.TestCase):
    def test_render_status_on_demo_state(self):
        text = render_status(DEMO_STATE)
        for piece in (
            "Sudarshan build  COMPLETED", "Step       6 / 200", "Plan (2/2 done)", "[x] T1", "(after T1)",
            "Tokens     60 in / 30 out", "Required   (none)", "Automatic  python -m compileall -q .  [ran at finish]",
            "             python -m unittest discover -q",
            "PASS python -m compileall -q .", "Calculator library implemented and verified.",
            "Report     COMPLETION_REPORT.md", "Elapsed    0.6s", "Directive  Demo Build Specification",
        ):
            self.assertIn(piece, text)
        self.assertNotIn("recent_events", text)
        self.assertEqual(render_status(None), "No Sudarshan build state found.")

    def test_render_status_waiting_with_limits_ledger_and_factory(self):
        state = dict(
            DEMO_STATE,
            status="WAITING_HUMAN",
            step=41,
            completion=None,
            usage={"input_tokens": 1_284_400, "output_tokens": 61_300, "cost_usd": 41.37,
                   "cached_input_tokens": 902_000, "reasoning_tokens": 18_200},
            limits={"max_steps": 200, "max_cost_usd": 60.0, "max_input_tokens": 5_000_000, "max_output_tokens": None},
            plan=PLAN_DONE + [{"id": "T3", "description": "API \x1b[31mlayer\x1b[0m", "status": "blocked",
                               "depends_on": ["T1", "T2"]}],
            human_request={"question": "Postgres or SQLite?", "requested_at": "2026-12-24T17:41:10+00:00"},
            last_error=f"edit failed; Authorization: Bearer {FAKE_BEARER}",
            retry={"consecutive_retries": 2, "total_retries": 5, "next_retry_at": None, "last_error": "HTTP 429"},
            verification_commands=[["python", "-m", "pytest", "-q"]],
            required_verification_commands=[["python", "-m", "ruff", "check", "."]],
        )
        ledger = {"cap_usd": Decimal("100"), "spent_usd": Decimal("63.10"), "reserved_usd": 1.25, "remaining_usd": 35.65}
        text = render_status(state, ledger=ledger, factory=FACTORY_STATE)
        for piece in (
            "WAITING_HUMAN", "Step       41 / 200", "1.28M in (902.0k cached) / 61.3k out (18.2k reasoning)",
            "Limits     in 5.00M", "Cost       $41.37 of $60.00 (69%)",
            "Ledger     $63.10 spent, $1.25 reserved of $100.00 ($35.65 left)", "[!] T3", "API layer",
            "(after T1, T2)", "Retrying   attempt 2 (5 total)", "Required   python -m ruff check .",
            "Model      python -m pytest -q", "Waiting for human input", "Postgres or SQLite?",
            "Factory factory_ab12cd34  WAITING_HUMAN",
        ):
            self.assertIn(piece, text)
        self.assertNotIn(FAKE_BEARER, text)
        self.assertNotIn("\x1b", text)

    def test_render_status_with_workspace_detects_automatic_commands(self):
        with tempfile.TemporaryDirectory() as workspace:
            Path(workspace, "calc.py").write_text("x = 1\n", encoding="utf-8")
            state = dict(DEMO_STATE, completion=None, status="RUNNING")
            text = render_status(state, workspace=workspace)
            self.assertIn("-m compileall -q", text)
            self.assertIn("[detected now]", text)
            self.assertIn("Workspace", text)

    def test_render_factory(self):
        text = render_factory(FACTORY_STATE)
        lines = text.splitlines()
        self.assertEqual(lines[0], "Factory factory_ab12cd34  WAITING_HUMAN  phase_2_execution")
        self.assertIn("[x] Phase 0 research", text)
        self.assertIn("[>] Phase 2 execution", text)
        self.assertIn("[ ] Phase 5 delivery", text)
        gate_rows = [line.split()[0] for line in lines if re.match(r"^  (0|2|4b|dag)\s", line)]
        self.assertEqual(gate_rows, ["0", "2", "4b", "dag"])
        self.assertIn("execution plan v2: template content unchanged", text)
        self.assertIn("Agents (1 done, 1 failed, 1 running; $1.68 total)", text)
        self.assertRegex(text, r"a7\s+grunt\s+running\s+\$0\.12\s+9\s+N3 build search page")
        self.assertIn("Strikes  N3=1, N4=2  |  staff interventions 1  |  PM rejections 1", text)
        self.assertIn("Budget   $3.20 of $60.00", text)
        self.assertIn("HAAS_REQUEST from factory_controller -> ask_human", text)
        self.assertIn("asked by staff-engineer", text)
        self.assertIn("Should N4 use Postgres full-text search?", text)
        self.assertEqual(render_factory(None), "No factory run found.")
        minimal = render_factory({"status": "RUNNING", "agents": "bad", "gates": [], "signals": None})
        self.assertIn("Agents (none yet)", minimal)


class PromptHumanTests(unittest.TestCase):
    def test_prompt_returns_answer_and_none_on_eof_or_empty(self):
        stream = io.StringIO()
        calls = []

        def answer(prompt):
            calls.append(prompt)
            return "  Use Postgres  "

        self.assertEqual(prompt_human("Which \x1b[2Jdatabase?", input_fn=answer, stream=stream), "Use Postgres")
        self.assertEqual(calls, [""])
        self.assertIn("Which database?", stream.getvalue())
        self.assertNotIn("\x1b", stream.getvalue())
        self.assertIsNone(prompt_human("Q", input_fn=lambda _prompt: "   ", stream=io.StringIO()))

        def eof(_prompt):
            raise EOFError

        self.assertIsNone(prompt_human("Q", input_fn=eof, stream=io.StringIO()))


class LoadHelperTests(unittest.TestCase):
    def test_load_state_read_events_and_factory_state(self):
        with tempfile.TemporaryDirectory() as workspace:
            self.assertIsNone(load_state(workspace))
            self.assertEqual(read_events(workspace), [])
            self.assertIsNone(load_factory_state(workspace))
            state_dir = os.path.join(workspace, ".sudarshan")
            os.makedirs(state_dir)
            Path(state_dir, "engine_state.json").write_text("{broken", encoding="utf-8")
            self.assertIsNone(load_state(workspace))
            write_json(os.path.join(state_dir, "engine_state.json"), DEMO_STATE)
            self.assertEqual(load_state(workspace)["status"], "COMPLETED")
            with open(os.path.join(state_dir, "events.jsonl"), "w", encoding="utf-8") as handle:
                for event in DEMO_EVENTS[:4]:
                    handle.write(json.dumps(event, separators=(",", ":")) + "\n")
                handle.write("garbage line\n\n")
                handle.write(json.dumps(DEMO_EVENTS[4]))  # complete but unterminated
            self.assertEqual([e["event_id"] for e in read_events(workspace)], [1, 2, 3, 4, 5])
            self.assertEqual([e["event_id"] for e in read_events(workspace, after=2, limit=2)], [3, 4])
            self.assertEqual(read_events(workspace, limit=0), [])
            with open(os.path.join(state_dir, "events.jsonl"), "a", encoding="utf-8") as handle:
                handle.write('\n{"event_id": 6, "kind": "trunc')
            self.assertEqual(read_events(workspace)[-1]["event_id"], 5)
            custom = os.path.join(workspace, "custom")
            write_json(os.path.join(custom, "engine_state.json"), dict(DEMO_STATE, status="PAUSED"))
            self.assertEqual(load_state(workspace, "custom")["status"], "PAUSED")
            self.assertEqual(load_state(workspace, custom)["status"], "PAUSED")
            write_json(os.path.join(state_dir, "factory", "controller_state.json"), FACTORY_STATE)
            self.assertEqual(load_factory_state(workspace)["run_id"], "factory_ab12cd34")


class LedgerTests(unittest.TestCase):
    def test_tolerant_ledger_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(load_ledger_summary(None))
            self.assertIsNone(load_ledger_summary(os.path.join(tmp, "missing.json")))
            direct = os.path.join(tmp, "direct.json")
            write_json(direct, {"cap_usd": "60", "spent_usd": 12.5, "reserved_usd": 0.5})
            with mock.patch.dict(sys.modules, {"spend_ledger": None}):
                summary = load_ledger_summary(direct)
            self.assertEqual(summary["cap_usd"], 60.0)
            self.assertEqual(summary["remaining_usd"], 47.0)
            entries = os.path.join(tmp, "entries.json")
            write_json(entries, {"entries": [{"run_id": "r1", "label": "build", "actual_usd": "1.25"},
                                             {"run_id": "r2", "label": "build", "actual_usd": 0.75}, "junk"]})
            with mock.patch.dict(sys.modules, {"spend_ledger": None}):
                summary = load_ledger_summary(entries)
            self.assertEqual(summary["spent_usd"], 2.0)
            self.assertEqual(summary["calls"], 2)
            self.assertEqual(summary["by_label"], {"build": 2.0})
            text = render_ledger(summary)
            self.assertIn("Spent      $2.00", text)
            self.assertIn("r1", text)
            self.assertEqual(render_ledger(None), "No spend ledger found.")

    def test_spend_ledger_module_is_used_when_importable(self):
        calls = []

        class FakeLedger:
            def __init__(self, path):
                calls.append(path)

            def summary(self):
                return {"cap_usd": Decimal("60"), "spent_usd": Decimal("3.20"), "reserved_usd": Decimal("0"),
                        "remaining_usd": Decimal("56.80"), "calls": 4, "by_run": {"r": Decimal("3.2")}, "by_label": {}}

        class BrokenLedger:
            def __init__(self, path):
                raise ValueError("locked")

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.json")
            write_json(path, {"entries": [{"actual_usd": 9.0}]})
            with mock.patch.dict(sys.modules, {"spend_ledger": types.SimpleNamespace(SpendLedger=FakeLedger)}):
                summary = load_ledger_summary(path)
            self.assertEqual(calls, [path])
            self.assertEqual(summary["spent_usd"], 3.2)
            self.assertEqual(summary["source"], "spend_ledger")
            json.dumps(summary)
            with mock.patch.dict(sys.modules, {"spend_ledger": types.SimpleNamespace(SpendLedger=BrokenLedger)}):
                self.assertEqual(load_ledger_summary(path)["spent_usd"], 9.0)


def _load_demo_actions():
    spec = importlib.util.spec_from_file_location("demo_command_bridge", ROOT / "examples" / "demo_command_bridge.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.ACTIONS


class RealEngineIntegrationTests(unittest.TestCase):
    """Drive the real engine with the demo's scripted actions and render its files."""

    def test_printer_follow_and_status_on_a_real_demo_run(self):
        from autonomous_engine import AutonomousEngine, EngineConfig
        from providers import ModelResponse

        actions = _load_demo_actions()

        class ScriptedProvider:
            model = "demo"

            def __init__(self):
                self.calls = 0

            def complete(self, _messages, **_kwargs):
                action = actions[min(self.calls, len(actions) - 1)]
                self.calls += 1
                return ModelResponse(text=json.dumps(action), input_tokens=10, output_tokens=5,
                                     provider="scripted", model="demo")

        spec = (ROOT / "examples" / "demo_spec.md").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as workspace:
            config = EngineConfig(workspace_root=workspace, directive=spec, model="demo", allow_host_commands=True)
            live = io.StringIO()
            printer = EventPrinter(live, color=False)
            try:
                engine = AutonomousEngine(config, ScriptedProvider(), on_event=printer)
            except TypeError:  # engine without the on_event hook yet
                engine = AutonomousEngine(config, ScriptedProvider())
            state = engine.run()
            self.assertEqual(state["status"], "COMPLETED")

            replay = io.StringIO()
            final = follow(workspace, stream=replay, from_start=True, timeout=10, poll_interval=0.02)
            self.assertEqual(final["status"], "COMPLETED")
            text = replay.getvalue()
            self.assertIn("[002] write_file  calc.py", text)
            self.assertIn("PASS", text)
            self.assertIn("completed   Calculator library implemented and verified.", text)
            self.assertNotIn("return a + b", text)
            if live.getvalue():
                self.assertIn("calc.py", live.getvalue())

            status = render_status(load_state(workspace), workspace=workspace)
            self.assertIn("Plan (2/2 done)", status)
            self.assertIn("Calculator library implemented and verified.", status)
            self.assertIn("COMPLETION_REPORT.md", status)


if __name__ == "__main__":
    unittest.main()
