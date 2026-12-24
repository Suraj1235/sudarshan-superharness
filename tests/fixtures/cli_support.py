"""Helpers for the CLI tests: isolated environments, CLI runners, and fake endpoints.

Nothing here contacts a real provider or the internet: builds use the scripted
command bridge in ``cli_bridge.py`` or local HTTP servers.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from unittest import mock


FIXTURES = os.path.dirname(os.path.abspath(__file__))
TESTS = os.path.dirname(FIXTURES)
ROOT = os.path.dirname(TESTS)
CLI = os.path.join(ROOT, "sudarshan_cli.py")
BRIDGE = os.path.join(FIXTURES, "cli_bridge.py")

# Variables a developer machine may set that would change provider, notification,
# or doctor behavior; every test removes them.
ISOLATED_NAMES = frozenset(
    {
        "SUDARSHAN_BASE_URL",
        "SUDARSHAN_API_KEY",
        "SUDARSHAN_CONFIG_DIR",
        "XDG_CONFIG_HOME",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_REGION",
        "AWS_DEFAULT_REGION",
        "AWS_PROFILE",
        "SEARXNG_URL",
        "PLAYWRIGHT_BROWSERS_PATH",
        "NO_COLOR",
    }
)
ISOLATED_PREFIXES = ("SUDARSHAN_NOTIFY_",)


def _isolated(name: str) -> bool:
    return name in ISOLATED_NAMES or name.startswith(ISOLATED_PREFIXES)


def clean_env(extra: Optional[Dict[str, str]] = None, *, config_dir: Optional[str] = None) -> Dict[str, str]:
    """A copy of the environment for subprocess runs, without provider or notification settings."""
    env = {key: value for key, value in os.environ.items() if not _isolated(key)}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if config_dir:
        env["SUDARSHAN_CONFIG_DIR"] = config_dir
    env.update(extra or {})
    return env


@contextlib.contextmanager
def isolated_environment(**extra: str):
    """Patch ``os.environ`` for in-process runs (restored afterwards)."""
    with mock.patch.dict(os.environ, {}, clear=False):
        for key in [name for name in os.environ if _isolated(name)]:
            os.environ.pop(key, None)
        os.environ.update(extra)
        yield


def run_cli(
    *args: str,
    env: Optional[Dict[str, str]] = None,
    stdin_text: Optional[str] = None,
    timeout: float = 180,
) -> subprocess.CompletedProcess:
    """Run ``sudarshan_cli.py`` in a subprocess; stdin is empty (not a terminal) unless text is given."""
    options = {"input": stdin_text} if stdin_text is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run(
        [sys.executable, CLI, *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env if env is not None else clean_env(),
        timeout=timeout,
        **options,
    )


def bridge_json(*options: str) -> str:
    return json.dumps([sys.executable, BRIDGE, *options])


def command_build_args(workspace: str, *extra: str, bridge: Sequence[str] = ()) -> List[str]:
    """``sudarshan build`` arguments for the scripted bridge (non-interactive, consenting)."""
    return [
        "build",
        "--idea",
        "Build a tested calculator library",
        "--workspace",
        workspace,
        "--model",
        "demo-model",
        "--provider",
        "command",
        "--provider-command-json",
        bridge_json(*bridge),
        "--allow-host-commands",
        "--yes",
        *extra,
    ]


class FakeTTY(io.StringIO):
    """A stdin replacement that claims to be a terminal."""

    def isatty(self) -> bool:
        return True


def run_main(
    argv: Sequence[str],
    *,
    stdin: Optional[object] = None,
    inputs: Optional[Iterable[str]] = None,
) -> Tuple[int, str, str]:
    """Run ``sudarshan_cli.main`` in-process; returns (exit code, stdout, stderr).

    ``inputs`` replaces ``builtins.input`` with scripted answers (EOF when they
    run out); ``stdin`` replaces ``sys.stdin`` (use ``FakeTTY()`` for a terminal).
    """
    import sudarshan_cli

    out, err = io.StringIO(), io.StringIO()
    with contextlib.ExitStack() as stack:
        stack.enter_context(contextlib.redirect_stdout(out))
        stack.enter_context(contextlib.redirect_stderr(err))
        if stdin is not None:
            stack.enter_context(mock.patch.object(sys, "stdin", stdin))
        if inputs is not None:
            answers = iter(list(inputs))

            def scripted(_prompt: str = "") -> str:
                try:
                    return next(answers)
                except StopIteration:
                    raise EOFError() from None

            stack.enter_context(mock.patch("builtins.input", scripted))
        try:
            code = sudarshan_cli.main(list(argv))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return int(code), out.getvalue(), err.getvalue()


def load_json(path: str) -> Dict[str, object]:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def state_of(workspace: str) -> Dict[str, object]:
    return load_json(os.path.join(workspace, ".sudarshan", "engine_state.json"))


def run_config_of(workspace: str) -> Dict[str, object]:
    return load_json(os.path.join(workspace, ".sudarshan", "run_config.json"))


def event_kinds(workspace: str) -> List[str]:
    with open(os.path.join(workspace, ".sudarshan", "events.jsonl"), "r", encoding="utf-8") as handle:
        return [json.loads(line)["kind"] for line in handle if line.strip()]


def all_text_under(directory: str) -> str:
    """Concatenated text of every file below ``directory`` (to prove a secret was never written)."""
    chunks = []
    for base, _dirs, files in os.walk(directory):
        for name in files:
            try:
                with open(os.path.join(base, name), "r", encoding="utf-8", errors="replace") as handle:
                    chunks.append(handle.read())
            except OSError:
                pass
    return "\n".join(chunks)


def chat_reply(action: Dict[str, object], *, prompt: int = 100, completion: int = 20, cached: int = 0, cache_write: int = 0) -> Dict[str, object]:
    """An OpenAI-compatible Chat Completions response carrying one JSON action."""
    return {
        "choices": [{"message": {"content": json.dumps(action)}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "prompt_tokens_details": {"cached_tokens": cached, "cache_write_tokens": cache_write},
        },
    }


PLAN_ACTION = {
    "action": "set_plan",
    "tasks": [{"id": "T1", "description": "Build it", "status": "in_progress", "depends_on": []}],
}
LIST_ACTION = {"action": "list_files", "path": "."}
