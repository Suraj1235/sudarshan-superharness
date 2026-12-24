#!/usr/bin/env python3
"""Scripted command-provider bridge for the CLI tests (never calls a real model).

It reads the provider request on stdin, takes the engine step from the
prompt, and answers with the next action of a small calculator build:

    --script demo     six actions: plan, write calc.py, plan, write the test, plan, finish
    --script human    asks one question first, then runs the demo; calc.py records the answer
    --sleep S         wait S seconds before answering
    --stop-at N       at step N, run `sudarshan stop --workspace W` (needs --workspace)
    --sigint-at N     at step N, send SIGINT to the calling process (POSIX)
    --fail-at N       at step N, fail with a permanent provider error
    --input-tokens N, --output-tokens N
                      usage reported per call (default 10 and 5)
    --log PATH        append each request's step and human answers as JSON lines
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time


CLI = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "sudarshan_cli.py")

PLAN = [
    {"id": "T1", "description": "Implement calculator", "status": "in_progress", "depends_on": []},
    {"id": "T2", "description": "Test calculator", "status": "pending", "depends_on": ["T1"]},
]
TEST_FILE = (
    "import unittest\n\n"
    "from calc import add\n\n\n"
    "class TestAdd(unittest.TestCase):\n"
    "    def test_add(self):\n"
    "        self.assertEqual(add(2, 3), 5)\n\n\n"
    "if __name__ == '__main__':\n"
    "    unittest.main()\n"
)


def demo_actions(note: str = "") -> list:
    header = f"# decided: {note}\n" if note else ""
    return [
        {"action": "set_plan", "tasks": PLAN},
        {"action": "write_file", "path": "calc.py", "content": header + "def add(a, b):\n    return a + b\n"},
        {"action": "set_plan", "tasks": [dict(PLAN[0], status="done"), dict(PLAN[1], status="in_progress")]},
        {"action": "write_file", "path": "test_calc.py", "content": TEST_FILE},
        {"action": "set_plan", "tasks": [dict(PLAN[0], status="done"), dict(PLAN[1], status="done")]},
        {"action": "finish", "summary": "Calculator library implemented and verified."},
    ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--script", default="demo", choices=("demo", "human"))
    parser.add_argument("--sleep", type=float, default=0.0)
    parser.add_argument("--stop-at", type=int)
    parser.add_argument("--sigint-at", type=int)
    parser.add_argument("--fail-at", type=int)
    parser.add_argument("--workspace")
    parser.add_argument("--input-tokens", type=int, default=10)
    parser.add_argument("--output-tokens", type=int, default=5)
    parser.add_argument("--log")
    options = parser.parse_args()

    request = json.load(sys.stdin)
    state = json.loads(request["messages"][1]["content"].split("\n", 1)[1])
    step = int(state["step"])
    answers = [item.get("answer") for item in state.get("human_answers") or []]
    if options.log:
        with open(options.log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"step": step, "human_answers": answers}) + "\n")
    if options.sleep:
        time.sleep(options.sleep)
    if options.fail_at is not None and step == options.fail_at:
        print(json.dumps({"error": "scripted permanent failure", "retryable": False, "status_code": 400}), file=sys.stderr)
        return 2
    if options.stop_at is not None and step == options.stop_at:
        subprocess.run(
            [sys.executable, CLI, "stop", "--workspace", options.workspace],
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
    if options.sigint_at is not None and step == options.sigint_at:
        os.kill(os.getppid(), signal.SIGINT)
        time.sleep(30)  # the caller is interrupted while it waits for this answer

    if options.script == "human":
        if step == 0:
            action = {"action": "request_human", "question": "Which storage should the calculator use?"}
        else:
            actions = demo_actions(answers[-1] if answers else "")
            action = actions[min(step - 1, len(actions) - 1)]
    else:
        actions = demo_actions()
        if step >= len(actions):
            print(json.dumps({"error": f"no scripted action for step {step}"}), file=sys.stderr)
            return 2
        action = actions[step]
    print(
        json.dumps(
            {
                "text": json.dumps(action),
                "input_tokens": options.input_tokens,
                "output_tokens": options.output_tokens,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
