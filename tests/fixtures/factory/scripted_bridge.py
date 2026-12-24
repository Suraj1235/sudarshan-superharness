#!/usr/bin/env python3
"""Command-provider bridge for the factory tests: ``scripted_bridge.py --scenario FILE``.

Reads the provider request JSON on stdin and prints ``{"text", "input_tokens",
"output_tokens"}`` from ``scripted_roles.Scenario``. A script error exits 1
with a non-retryable error on stderr, so the session fails loudly. So does
seeing the factory API key variable: a model bridge must never receive it.
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from scripted_roles import ScriptError, load_scenario  # noqa: E402

KEY_VARIABLE = "SUDARSHAN_FACTORY_API_KEY"  # factory_host.API_KEY_ENV_VAR


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", required=True)
    args = parser.parse_args()
    request = json.load(sys.stdin)
    if KEY_VARIABLE in os.environ:
        print(json.dumps({"error": f"{KEY_VARIABLE} reached the model bridge", "retryable": False}), file=sys.stderr)
        return 1
    messages = request.get("messages") or []
    try:
        text = load_scenario(args.scenario).respond(messages)
    except ScriptError as exc:
        print(json.dumps({"error": str(exc)[:3000], "retryable": False}), file=sys.stderr)
        return 1
    prompt = sum(len(str(m.get("content") or "")) for m in messages)
    print(json.dumps({"text": text, "input_tokens": max(1, prompt // 4), "output_tokens": max(1, len(text) // 4)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
