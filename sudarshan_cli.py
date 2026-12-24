#!/usr/bin/env python3
"""The ``sudarshan`` command line: estimate, build, follow, and steer durable builds.

Each command is a thin layer over library modules. ``cli_common`` resolves
flags, profiles, providers, pricing, the spend ledger, notifications, and web
tools; ``autonomous_engine`` runs the build; ``console_ui`` prints progress
and status; ``dashboard`` and ``mcp_server`` provide the web and MCP
surfaces. Build settings are saved (without secrets) in
``WORKSPACE/.sudarshan/run_config.json`` so ``resume`` continues with the same
provider, limits, and connectors. Exit codes are listed in ``EXIT_CODES``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlencode, urlsplit

import cli_common
from autonomous_engine import AutonomousEngine, EngineConfig
from console_ui import (
    EventPrinter,
    clean_text,
    follow,
    load_factory_state,
    load_ledger_summary,
    prompt_human,
    read_events,
    redact_obj,
    render_ledger,
    render_status,
    resolve_state_dir,
)
from estimator import estimate_build, load_project_brief
from pricing import Pricing, lookup_pricing
from protocol_assets import load_version, templates_root
from providers import PROVIDER_KINDS, list_presets, resolve_preset
from run_lease import process_alive, read_lease


ROOT = Path(__file__).resolve().parent
STATE_DIR_NAME = ".sudarshan"
RUN_CONFIG_SCHEMA_VERSION = 2

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_BUDGET = 3
EXIT_WAITING = 4
EXIT_INTERRUPTED = 130

EXIT_CODES = """exit codes:
  0    completed, or paused on request (stop, --max-runtime, --max-new-steps)
  1    the build failed or reached --max-steps (doctor: not ready)
  2    usage or configuration error; nothing ran
  3    budget exceeded (--max-cost, a token ceiling, or the ledger cap)
  4    the build waits for human input and no answer could be asked inline
  130  interrupted with Ctrl-C; the build is paused and resumable"""

RUNNING_STATUSES = frozenset({"READY", "RUNNING", "WAITING_RETRY"})
# Same set as the dashboard: a process asking a question inline pauses after the answer.
STOPPABLE_STATUSES = RUNNING_STATUSES | {"WAITING_HUMAN"}
REOPENABLE_STATUSES = frozenset({"FAILED", "BUDGET_EXCEEDED", "MAX_STEPS"})
CORE_FILES = (
    "autonomous_engine.py",
    "cli_common.py",
    "console_ui.py",
    "engine_plugins.py",
    "engine_tools.py",
    "estimator.py",
    "pricing.py",
    "process_runner.py",
    "providers.py",
    "quality_gate.py",
    "run_lease.py",
    "spend_ledger.py",
    "taskmanager.py",
)

_V1_KEY_DEFAULTS = {
    "openai-compatible": "SUDARSHAN_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
}
# run_config "engine" key -> argparse destination.
_ENGINE_FIELDS = (
    ("max_steps", "max_steps"),
    ("max_cost", "max_cost"),
    ("max_input_tokens", "max_input_tokens"),
    ("max_output_tokens", "max_output_tokens"),
    ("max_output_per_call", "max_output_per_call"),
    ("input_price", "input_price"),
    ("output_price", "output_price"),
    ("price_cache_read", "price_cache_read"),
    ("price_cache_write", "price_cache_write"),
    ("ledger_path", "ledger"),
    ("ledger_label", "ledger_label"),
    ("retry_initial", "retry_initial"),
    ("retry_max", "retry_max"),
    ("max_retries", "max_retries"),
    ("retry_window_seconds", "retry_window_seconds"),
    ("retry_forever", "retry_forever"),
    ("command_timeout", "command_timeout"),
    ("allow_host_commands", "allow_host_commands"),
    ("command_user", "command_user"),
    ("pass_env", "pass_env"),
    ("legacy_projection", "legacy_projection"),
)
_PROVIDER_OPTION_FIELDS = (
    ("timeout_seconds", "provider_timeout"),
    ("api_version", "api_version"),
    ("reasoning_effort", "reasoning_effort"),
    ("service_tier", "service_tier"),
    ("transport", "transport"),
    ("json_response", "json_response"),
)
_RESUME_DEFAULTS: Dict[str, object] = {
    "max_steps": 200,
    "max_output_per_call": 8192,
    "retry_initial": 5.0,
    "retry_max": 300.0,
    "max_retries": -1,
    "retry_window_seconds": 21_600.0,
    "retry_forever": False,
    "command_timeout": 300.0,
    "allow_host_commands": False,
    "json_response": False,
    "legacy_projection": False,
    "web_fetch": False,
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _print_json(value: object) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=True))


def _one_line(value: object) -> str:
    return " ".join(str(value).split())


def _shell_quote(text: str) -> str:
    """Quote a value for a copy-and-paste command hint on this platform."""
    if re.fullmatch(r"[A-Za-z0-9_./:=@%+,\\-]+", text):
        return text
    if os.name == "nt":
        return '"' + text.replace('"', '\\"') + '"'
    return shlex.quote(text)


def _usd(value: object) -> str:
    try:
        amount = float(value or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "$?"
    if amount == 0:
        return "$0.00"
    if abs(amount) < 0.01:
        return f"${amount:.6f}"
    if abs(amount) < 1:
        return f"${amount:.4f}"
    return f"${amount:,.2f}"


def _tokens(value: object) -> str:
    try:
        count = int(value or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "?"
    if count >= 1_000_000:
        return f"{count / 1_000_000:.2f}M"
    if count >= 10_000:
        return f"{count / 1000:.0f}k"
    return f"{count:,}"


def _is_tty(stream: object) -> bool:
    try:
        return bool(stream is not None and stream.isatty())  # type: ignore[attr-defined]
    except (AttributeError, ValueError, OSError):
        return False


def _stdin_is_tty() -> bool:
    return _is_tty(sys.stdin)


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _workspace_path(value: str) -> Path:
    return Path(os.path.expanduser(value)).resolve()


def _state_dir(workspace: Path) -> Path:
    return workspace / STATE_DIR_NAME


def _read_state(workspace: Path, state_dir: Optional[str] = None) -> Optional[Dict[str, object]]:
    """Raw engine state, ``None`` when missing; ValueError when unreadable."""
    path = resolve_state_dir(workspace, state_dir) / "engine_state.json"
    for attempt in range(3):
        if not path.is_file():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except PermissionError:  # Windows briefly denies reads during an atomic replace
            if attempt == 2:
                raise
            time.sleep(0.05)
            continue
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"engine state is unreadable: {path}: {exc}") from None
        if not isinstance(value, dict):
            raise ValueError(f"engine state is corrupt: {path}")
        return value
    return None


def _require_state(workspace: Path, state_dir: Optional[str] = None) -> Dict[str, object]:
    state = _read_state(workspace, state_dir)
    if state is None:
        directory = resolve_state_dir(workspace, state_dir)
        raise FileNotFoundError(f"no Sudarshan build found at {directory}; start one with `sudarshan build`")
    return state


def _lease_holder(state_dir: Path) -> Optional[object]:
    """PID of the live process holding the engine's run lease, or None (read-only check)."""
    lease = read_lease(str(state_dir / "engine_run.lock"))
    if not lease:
        return None
    expires = lease.get("expires_at")
    if isinstance(expires, bool) or not isinstance(expires, (int, float)) or time.time() >= float(expires):
        return None
    pid = lease.get("pid")
    if lease.get("hostname") == socket.gethostname() and process_alive(pid) is False:
        return None
    return pid if pid is not None else "unknown"


def _ensure_not_running(workspace: Path) -> None:
    """Fail before saving anything when a live process holds the build's run lease.

    The engine enforces the lease itself; this check only keeps a rejected
    ``resume`` from rewriting ``run_config.json`` first.
    """
    pid = _lease_holder(_state_dir(workspace))
    if pid is None:
        return
    target = _shell_quote(str(workspace))
    raise ValueError(
        f"another Sudarshan process (pid {pid}) is running this build; follow it with "
        f"`sudarshan watch --workspace {target}` or pause it with `sudarshan stop --workspace {target}`"
    )


def _write_stop_file(state_dir: Path, source: str) -> Path:
    path = state_dir / "STOP"
    cli_common._write_json_atomic(
        str(path), {"requested_at": _timestamp(), "pid": os.getpid(), "requested_by": source}
    )
    return path


def _clear_stop_file(state_dir: Path) -> None:
    try:
        (state_dir / "STOP").unlink()
    except FileNotFoundError:
        pass


def _exit_code(state: Optional[Mapping[str, object]]) -> int:
    status = (state or {}).get("status")
    if status == "COMPLETED" or status in RUNNING_STATUSES or status == "PAUSED" or status is None:
        return EXIT_OK
    if status == "WAITING_HUMAN":
        return EXIT_WAITING
    if status == "BUDGET_EXCEEDED":
        return EXIT_BUDGET
    return EXIT_FAILED


class _NoopProvider:
    """Provider for commands that change state without calling a model (input, reopen)."""

    model = "noop"

    def complete(self, _messages, **_kwargs):
        raise RuntimeError("this command never calls a model")


# ---------------------------------------------------------------------------
# Briefs, estimates, and pricing
# ---------------------------------------------------------------------------


def _add_input_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("brief (exactly one)")
    choice = group.add_mutually_exclusive_group(required=True)
    choice.add_argument("--idea", metavar="TEXT", help="Inline project idea or requirements")
    choice.add_argument("--prd", metavar="PATH", help="Product requirements document")
    choice.add_argument("--spec", metavar="PATH", help="Technical specification")


def _load_brief(args: argparse.Namespace):
    return load_project_brief(idea=args.idea, prd_path=args.prd, spec_path=args.spec)


def _pricing_source(args: argparse.Namespace, pricing: Optional[Pricing]) -> Optional[str]:
    if pricing is None:
        return None
    if (getattr(args, "input_price", None) or 0) > 0 or (getattr(args, "output_price", None) or 0) > 0:
        return "explicit"
    return "built-in"


def _estimate(brief, model: str, pricing: Optional[Pricing], source: Optional[str], concurrency: int):
    estimate = estimate_build(
        brief,
        model=model,
        input_price_per_million=float(pricing.input_per_million) if pricing else 0.0,
        output_price_per_million=float(pricing.output_per_million) if pricing else 0.0,
        concurrency=concurrency,
    )
    details = estimate.setdefault("pricing", {})
    details["source"] = source or "none"
    if pricing is not None:
        details["cache_read_per_million"] = float(pricing.effective_cache_read_per_million)
        details["cache_write_per_million"] = float(pricing.effective_cache_write_per_million)
    return estimate


def _pricing_text(pricing: Optional[Pricing], source: Optional[str], spec: Mapping[str, object]) -> str:
    if pricing is None:
        return "none; pass --input-price and --output-price (USD per 1M tokens) for cost figures"
    text = (
        f"${float(pricing.input_per_million):.2f} in / ${float(pricing.output_per_million):.2f} out"
        f" / ${float(pricing.effective_cache_read_per_million):.2f} cache read"
        f" / ${float(pricing.effective_cache_write_per_million):.2f} cache write per 1M tokens"
    )
    if source == "built-in":
        tier = (spec.get("options") or {}).get("service_tier") or "default"  # type: ignore[union-attr]
        text += f" (built-in {spec.get('kind')} price, {tier} tier)"
    return text


def _ranges(estimate: Mapping[str, object]) -> Mapping[str, Mapping[str, float]]:
    return estimate["ranges"]  # type: ignore[return-value]


def _apply_profile(args: argparse.Namespace) -> Tuple[str, ...]:
    """Apply ``--profile`` and return the destinations it filled (for error messages)."""
    profile = cli_common.load_profile(getattr(args, "profile", None))
    unset = {key for key in profile if getattr(args, key, None) is None}
    cli_common.apply_profile(args, profile)
    return tuple(sorted(key for key in unset if getattr(args, key, None) is not None))


def _check_prices_for_limits(
    args: argparse.Namespace,
    pricing: Optional[Pricing],
    spec: Mapping[str, object],
    state_cost_limit: Optional[object] = None,
    from_profile: Sequence[str] = (),
) -> None:
    """--max-cost and --ledger need prices; fail before any file is written."""
    if pricing is not None:
        return

    def flag(name: str, dest: str) -> str:
        return f"{name} (from profile {args.profile!r})" if dest in from_profile else name

    needs = []
    if getattr(args, "max_cost", None) is not None:
        needs.append(flag("--max-cost", "max_cost"))
    elif state_cost_limit is not None:
        needs.append("the build's saved cost limit")
    if cli_common._text(getattr(args, "ledger", None)):
        needs.append(flag("--ledger", "ledger"))
    if needs:
        raise ValueError(
            f"{' and '.join(needs)} {'needs' if len(needs) == 1 else 'need'} prices, and no built-in price is "
            f"known for {spec.get('kind')} model {spec.get('model')}; pass --input-price and --output-price "
            "(USD per 1M tokens)"
        )


def _parse_verification_commands(values: Sequence[str]) -> Tuple[Tuple[str, ...], ...]:
    commands = []
    for raw in values:
        try:
            command = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"verification command must be a JSON argument array: {exc.msg}") from None
        if not isinstance(command, list) or not command or any(
            not isinstance(value, str) or not value for value in command
        ):
            raise ValueError("verification command must be a non-empty JSON argument array")
        commands.append(tuple(command))
    return tuple(commands)


def _check_command_user(user: Optional[str]) -> None:
    if not user:
        return
    if os.name != "posix":
        raise ValueError("--command-user needs a POSIX host (Linux or macOS)")
    if os.geteuid() != 0:  # type: ignore[attr-defined]
        raise ValueError("--command-user needs Sudarshan to run as root so it can switch model commands to that user")
    import pwd

    try:
        pwd.getpwnam(user)
    except KeyError:
        raise ValueError(f"--command-user: no such user: {user}") from None


# ---------------------------------------------------------------------------
# run_config.json (schema 2; schema 1 from 16.9 is read and upgraded)
# ---------------------------------------------------------------------------


def _run_config_path(workspace: Path) -> Path:
    return _state_dir(workspace) / "run_config.json"


def _upgrade_run_config_v1(saved: Mapping[str, object]) -> Dict[str, object]:
    provider = saved.get("provider") if isinstance(saved.get("provider"), dict) else {}
    engine = dict(saved.get("engine") or {}) if isinstance(saved.get("engine"), dict) else {}
    kind = str(provider.get("kind") or "openai-compatible")  # type: ignore[union-attr]
    options: Dict[str, object] = {}
    for key in ("timeout_seconds", "api_version", "command", "cwd"):
        if provider.get(key) is not None:  # type: ignore[union-attr]
            options[key] = provider[key]  # type: ignore[index]
    if provider.get("json_response"):  # type: ignore[union-attr]
        options["json_response"] = True
    spec = {
        "kind": kind,
        "model": None,
        "api_key_env": provider.get("api_key_env", _V1_KEY_DEFAULTS.get(kind)),  # type: ignore[union-attr]
        "base_url": provider.get("base_url"),  # type: ignore[union-attr]
        "region": None,
        "options": options,
    }
    engine.setdefault("legacy_projection", True)  # 16.9 builds always wrote the projection
    return {"schema_version": 1, "provider": spec, "engine": engine, "connectors": {}}


def _read_run_config(workspace: Path) -> Dict[str, object]:
    """The saved run configuration in schema-2 shape; ``{}`` when there is none."""
    path = _run_config_path(workspace)
    if not path.is_file():
        return {}
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"cannot read run configuration {path}: {exc}") from None
    if not isinstance(saved, dict):
        raise ValueError(f"unsupported run configuration at {path}")
    if saved.get("schema_version") == 1:
        return _upgrade_run_config_v1(saved)
    if saved.get("schema_version") != RUN_CONFIG_SCHEMA_VERSION:
        raise ValueError(f"unsupported run configuration at {path}")
    return saved


def _saved_ledger_path(workspace: Path) -> Optional[str]:
    try:
        engine = _read_run_config(workspace).get("engine")
    except ValueError:
        return None
    value = engine.get("ledger_path") if isinstance(engine, dict) else None
    return value if isinstance(value, str) and value else None


def _fill(args: argparse.Namespace, name: str, value: object) -> None:
    if value is not None and hasattr(args, name) and getattr(args, name) is None:
        setattr(args, name, value)


def _apply_saved_run_config(args: argparse.Namespace) -> Dict[str, object]:
    """Fill unset resume flags from ``run_config.json``, then from the defaults.

    Flags given on the command line (and profile values applied before this)
    win. Choosing a different preset or provider kind than the saved one
    drops every saved provider setting (URL, key variable, region, options)
    so nothing leaks from one provider to another. Returns the saved config.
    """
    saved = _read_run_config(_workspace_path(args.workspace))
    spec = saved.get("provider") if isinstance(saved.get("provider"), dict) else {}
    engine = saved.get("engine") if isinstance(saved.get("engine"), dict) else {}
    connectors = saved.get("connectors") if isinstance(saved.get("connectors"), dict) else {}
    saved_kind = resolve_preset(str(spec.get("kind") or "openai-compatible")).name  # type: ignore[union-attr]
    selected = getattr(args, "preset", None) or getattr(args, "provider", None)
    switched = selected is not None and resolve_preset(str(selected)).name != saved_kind
    if not switched:
        if selected is None:
            if saved_kind in PROVIDER_KINDS:
                args.provider = saved_kind
            else:
                args.preset = saved_kind
        options = spec.get("options") if isinstance(spec.get("options"), dict) else {}  # type: ignore[union-attr]
        for key in ("base_url", "api_key_env", "region"):
            _fill(args, key, spec.get(key))  # type: ignore[union-attr]
        for option, attribute in _PROVIDER_OPTION_FIELDS:
            _fill(args, attribute, options.get(option))  # type: ignore[union-attr]
        if options.get("command") is not None:  # type: ignore[union-attr]
            _fill(args, "provider_command_json", json.dumps(options["command"]))  # type: ignore[index]
        _fill(args, "provider_command_cwd", options.get("cwd"))  # type: ignore[union-attr]
        headers = options.get("extra_header_envs")  # type: ignore[union-attr]
        if isinstance(headers, dict) and headers:
            _fill(args, "header", [f"{name}={env}" for name, env in headers.items()])
    for key, attribute in _ENGINE_FIELDS:
        _fill(args, attribute, engine.get(key))  # type: ignore[union-attr]
    _fill(
        args,
        "verify_command_json",
        [json.dumps(command) for command in engine.get("required_verification_commands", [])],  # type: ignore[union-attr]
    )
    _fill(args, "web_search", connectors.get("web_search"))  # type: ignore[union-attr]
    _fill(args, "web_fetch", connectors.get("web_fetch"))  # type: ignore[union-attr]
    notify = connectors.get("notify")  # type: ignore[union-attr]
    if isinstance(notify, dict):
        _apply_notify_config(args, notify)
    for name, value in _RESUME_DEFAULTS.items():
        _fill(args, name, value)
    kind = resolve_preset(str(getattr(args, "preset", None) or getattr(args, "provider", None) or saved_kind)).kind
    _fill(args, "provider_timeout", 300.0 if kind == "bedrock" else 120.0)
    return saved


def _apply_notify_config(args: argparse.Namespace, notify: Mapping[str, object]) -> None:
    for attribute, key in cli_common._NOTIFY_URL_FLAGS:
        _fill(args, attribute, notify.get(key))
    email = notify.get("email")
    if isinstance(email, dict):
        for attribute, key in cli_common._NOTIFY_EMAIL_FLAGS:
            value = email.get(key)
            if key == "to" and isinstance(value, str):
                value = [value]
            _fill(args, attribute, value)
    events = notify.get("events")
    if isinstance(events, list) and events:
        _fill(args, "notify_events", ",".join(str(item) for item in events))
    _fill(args, "notify_summary_interval", notify.get("summary_interval_seconds"))


def _save_run_config(
    workspace: Path,
    args: argparse.Namespace,
    spec: Mapping[str, object],
    pricing: Optional[Pricing],
    config: EngineConfig,
) -> None:
    """Persist every secret-free setting so a plain ``resume`` repeats this run."""
    data = {
        "schema_version": RUN_CONFIG_SCHEMA_VERSION,
        "saved_at": _timestamp(),
        "provider": dict(spec),
        "engine": {
            "max_steps": config.max_steps,
            "max_cost": args.max_cost,
            "max_input_tokens": args.max_input_tokens,
            "max_output_tokens": args.max_output_tokens,
            "max_output_per_call": config.max_output_tokens_per_call,
            "input_price": args.input_price,
            "output_price": args.output_price,
            "price_cache_read": args.price_cache_read,
            "price_cache_write": args.price_cache_write,
            "pricing": pricing.to_dict() if pricing is not None else None,
            "pricing_source": _pricing_source(args, pricing),
            "ledger_path": config.ledger_path,
            "ledger_label": config.ledger_label or None,
            "retry_initial": config.retry_initial_seconds,
            "retry_max": config.retry_max_seconds,
            "max_retries": args.max_retries,
            "retry_window_seconds": args.retry_window_seconds,
            "retry_forever": bool(args.retry_forever),
            "command_timeout": config.command_timeout_seconds,
            "allow_host_commands": bool(config.allow_host_commands),
            "required_verification_commands": [list(command) for command in config.required_verification_commands],
            "command_user": config.command_user,
            "pass_env": list(config.pass_env),
            "legacy_projection": bool(config.legacy_projection),
        },
        "connectors": {
            "web_search": cli_common._text(args.web_search),
            "web_fetch": bool(args.web_fetch),
            "notify": cli_common._notify_config(args),
        },
    }
    cli_common._write_json_atomic(str(_run_config_path(workspace)), data)


# ---------------------------------------------------------------------------
# Engine wiring, the run loop, and reporting
# ---------------------------------------------------------------------------


def _engine_config(
    args: argparse.Namespace,
    *,
    workspace: Path,
    directive: str,
    model: str,
    spec: Mapping[str, object],
    pricing: Optional[Pricing],
    required_commands: Optional[Sequence[Sequence[str]]] = None,
) -> EngineConfig:
    ledger = cli_common._text(args.ledger)
    label = cli_common._text(args.ledger_label) or workspace.name or "build"
    hidden: List[str] = []
    for name in cli_common.secret_env_names(dict(spec)) + cli_common._notify_env_names(cli_common._notify_config(args)):
        if name not in hidden:
            hidden.append(name)
    passed = tuple(args.pass_env or ())
    blocked = sorted(name for name in passed if name in hidden)
    if blocked:
        print(
            f"WARNING: --pass-env {', '.join(blocked)} holds credentials and is never passed to model commands",
            file=sys.stderr,
        )
    if required_commands is None:
        required_commands = _parse_verification_commands(args.verify_command_json or [])
    max_retries = args.max_retries
    return EngineConfig(
        workspace_root=str(workspace),
        directive=directive,
        model=model,
        max_steps=args.max_steps,
        max_cost_usd=args.max_cost,
        max_input_tokens=args.max_input_tokens,
        max_output_tokens=args.max_output_tokens,
        max_output_tokens_per_call=args.max_output_per_call,
        retry_initial_seconds=args.retry_initial,
        retry_max_seconds=args.retry_max,
        max_retry_attempts=None if max_retries is None or max_retries < 0 else max_retries,
        max_retry_elapsed_seconds=None if args.retry_forever else args.retry_window_seconds,
        command_timeout_seconds=args.command_timeout,
        allow_host_commands=bool(args.allow_host_commands),
        required_verification_commands=tuple(tuple(command) for command in required_commands),
        pricing=pricing,
        ledger_path=os.path.abspath(os.path.expanduser(ledger)) if ledger else None,
        ledger_label=label[:200],
        command_user=cli_common._text(args.command_user),
        pass_env=passed,
        secret_env_names=tuple(hidden),
        legacy_projection=bool(args.legacy_projection),
    )


def _progress_printer(args: argparse.Namespace, budget_cap: Optional[float]) -> Optional[EventPrinter]:
    if getattr(args, "quiet", False):
        return None
    if not (getattr(args, "progress", False) or _is_tty(sys.stderr)):
        return None
    return EventPrinter(
        sys.stderr,
        color=False if getattr(args, "no_color", False) else None,
        budget_cap=budget_cap,
    )


def _interactive(args: argparse.Namespace) -> bool:
    return not getattr(args, "no_input", False) and _stdin_is_tty()


def _interrupt_message(workspace: str) -> str:
    return f"Interrupted; the build is paused. Resume with: sudarshan resume --workspace {_shell_quote(workspace)}"


def _drive(
    args: argparse.Namespace,
    config: EngineConfig,
    provider,
    *,
    notifier,
    tools: Mapping[str, object],
    budget_cap: Optional[float],
) -> int:
    """Run the engine with progress lines, notifications, and inline answers; return the exit code."""
    workspace = config.workspace_root
    printer = _progress_printer(args, budget_cap)
    interrupted: List[bool] = []
    pause_reason: List[str] = []
    holder: Dict[str, AutonomousEngine] = {}

    def on_event(event: Dict[str, object]) -> None:
        kind = event.get("kind")
        observation = event.get("observation") if isinstance(event.get("observation"), dict) else {}
        if kind == "paused":
            reason = str(observation.get("reason") or "")  # type: ignore[union-attr]
            if reason == "keyboard interrupt":
                interrupted.append(True)
            pause_reason[:] = [reason]
        elif kind == "stop_requested":
            pause_reason[:] = ["stop requested"]
        if printer is not None:
            printer(event)
        if notifier is not None:
            engine = holder.get("engine")
            notifier.handle_event(event, engine.state if engine is not None else None)

    try:
        engine = AutonomousEngine(config, provider, on_event=on_event, tools=dict(tools) or None)
        holder["engine"] = engine
        state = _run_loop(args, engine, interrupted)
    except KeyboardInterrupt:
        print("\n" + _interrupt_message(workspace), file=sys.stderr)
        return EXIT_INTERRUPTED
    _report(args, state, workspace, config.ledger_path, pause_reason=pause_reason[0] if pause_reason else None)
    return _exit_code(state)


def _run_loop(args: argparse.Namespace, engine: AutonomousEngine, interrupted: List[bool]) -> Dict[str, object]:
    interactive = _interactive(args)
    deadline = time.monotonic() + float(args.max_runtime) if getattr(args, "max_runtime", None) else None
    start_step = int(engine.state.get("step") or 0)
    state = engine.state
    while True:
        if state.get("status") == "WAITING_HUMAN":
            if not interactive:
                return state
            request = state.get("human_request") if isinstance(state.get("human_request"), dict) else {}
            answer = prompt_human(request.get("question"), input_fn=input)  # type: ignore[union-attr]
            if not answer:
                return state
            engine.provide_human_input(answer)
            state = engine.state
        remaining_steps = None
        if args.max_new_steps is not None:
            remaining_steps = int(args.max_new_steps) - (int(state.get("step") or 0) - start_step)
            if remaining_steps <= 0:
                return state
        remaining_time = None
        if deadline is not None:
            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0:
                return state
        state = engine.run(max_new_steps=remaining_steps, max_runtime_seconds=remaining_time)
        if interrupted:
            raise KeyboardInterrupt
        if state.get("status") != "WAITING_HUMAN" or not interactive:
            return state


def _summary_line(state: Mapping[str, object], ledger: Optional[Mapping[str, object]] = None) -> str:
    usage = state.get("usage") if isinstance(state.get("usage"), dict) else {}
    limits = state.get("limits") if isinstance(state.get("limits"), dict) else {}
    cost = float(usage.get("cost_usd") or 0.0)  # type: ignore[union-attr]
    max_steps = limits.get("max_steps")  # type: ignore[union-attr]
    parts = [
        f"Sudarshan {state.get('status')}",
        f"steps {int(state.get('step') or 0)}" + (f"/{max_steps}" if max_steps else ""),
        f"tokens {int(usage.get('input_tokens') or 0):,} in ({int(usage.get('cached_input_tokens') or 0):,} cached)"  # type: ignore[union-attr]
        f" / {int(usage.get('output_tokens') or 0):,} out",  # type: ignore[union-attr]
        f"cost {_usd(cost)}",
    ]
    cap = limits.get("max_cost_usd")  # type: ignore[union-attr]
    if cap is None:
        parts.append("budget: no cost cap")
    elif float(cap) > 0:  # type: ignore[arg-type]
        parts.append(f"budget {cost / float(cap) * 100:.1f}% of {_usd(cap)}")  # type: ignore[arg-type]
    else:
        parts.append("budget: $0.00 cap")
    if ledger:
        text = f"ledger {_usd(ledger.get('spent_usd'))} spent"
        if ledger.get("cap_usd") is not None:
            text += f" of {_usd(ledger.get('cap_usd'))}"
        parts.append(text)
    return " | ".join(parts)


def _next_steps(state: Mapping[str, object], workspace: str, pause_reason: Optional[str] = None) -> List[str]:
    target = _shell_quote(workspace)
    status = state.get("status")
    error = clean_text(state.get("last_error"), 300)
    if status == "COMPLETED":
        return [f"Report: {os.path.join(workspace, 'COMPLETION_REPORT.md')}"]
    if status == "WAITING_HUMAN":
        request = state.get("human_request") if isinstance(state.get("human_request"), dict) else {}
        question = clean_text(request.get("question"), 2000) or "(no question text)"  # type: ignore[union-attr]
        return [
            f"Human input required: {question}",
            f'Answer with: sudarshan input --workspace {target} --value "YOUR ANSWER"',
            f"Then continue: sudarshan resume --workspace {target}",
        ]
    if status == "PAUSED":
        why = {"max_runtime_seconds reached": "--max-runtime reached"}.get(str(pause_reason), pause_reason)
        lines = [f"Paused{f' ({why})' if why else ''}. Resume with: sudarshan resume --workspace {target}"]
        if error:
            lines.insert(0, f"Reason: {error}")
        return lines
    if status in RUNNING_STATUSES:
        return [f"Stopped after the requested steps. Resume with: sudarshan resume --workspace {target}"]
    if status == "BUDGET_EXCEEDED":
        reason = error or "limit reached"
        if "ledger" in reason:
            return [
                f"Budget exceeded: {reason}",
                "The shared spend ledger is full. Raise its cap, then continue:",
                f"  sudarshan reopen --workspace {target}",
                f"  sudarshan resume --workspace {target} --ledger-cap USD --raise-ledger-cap",
            ]
        if "token" in reason:
            return [
                f"Budget exceeded: {reason}",
                f"Allow more tokens with: sudarshan reopen --workspace {target} --max-input-tokens N --max-output-tokens N",
            ]
        return [
            f"Budget exceeded: {reason}",
            f"Give it more budget with: sudarshan reopen --workspace {target} --max-cost USD",
        ]
    if status == "MAX_STEPS":
        return [f"Step limit reached. Allow more with: sudarshan reopen --workspace {target} --max-steps N"]
    if status == "FAILED":
        return [
            f"Failed: {error or 'unknown error'}",
            f"After fixing the cause: sudarshan reopen --workspace {target}, then sudarshan resume --workspace {target}",
        ]
    return []


def _report(
    args: argparse.Namespace,
    state: Mapping[str, object],
    workspace: str,
    ledger_path: Optional[str],
    *,
    pause_reason: Optional[str] = None,
) -> None:
    if args.json:
        _print_json(state)
        return
    ledger = load_ledger_summary(ledger_path) if ledger_path else None
    print(_summary_line(state, ledger))
    for line in _next_steps(state, workspace, pause_reason):
        print(line)


# ---------------------------------------------------------------------------
# build / resume
# ---------------------------------------------------------------------------


def _budget_line(label: str, limit: float, costs: Mapping[str, float]) -> str:
    if limit >= costs["high"]:
        return f"{label} {_usd(limit)} covers the high estimate"
    if limit >= costs["likely"]:
        return f"{label} {_usd(limit)} covers the likely estimate but not the high one ({_usd(costs['high'])})"
    return (
        f"WARNING: {label} {_usd(limit)} is below the likely estimate ({_usd(costs['likely'])}); "
        "expect BUDGET_EXCEEDED"
    )


def _plan_lines(
    args: argparse.Namespace,
    workspace: Path,
    spec: Mapping[str, object],
    estimate: Mapping[str, object],
    pricing: Optional[Pricing],
    source: Optional[str],
    ledger: Optional[Mapping[str, object]],
    ledger_path: Optional[str],
) -> List[str]:
    ranges = _ranges(estimate)
    tokens, minutes, costs = ranges["total_tokens"], ranges["elapsed_minutes"], ranges["cost_usd"]
    where = "existing folder" if workspace.exists() else "new folder"
    provider = f"{spec.get('kind')} / {spec.get('model')}"
    if spec.get("region"):
        provider += f" / {spec.get('region')}"
    lines = [
        "Sudarshan build plan",
        f"  Workspace  {workspace} ({where})",
        f"  Provider   {provider}",
        f"  Estimate   {_tokens(tokens['likely'])} tokens likely ({_tokens(tokens['low'])} to {_tokens(tokens['high'])}),"
        f" about {int(minutes['likely'])} min ({int(minutes['low'])} to {int(minutes['high'])})",
    ]
    if pricing is None:
        lines.append("  Cost       unknown: no prices (pass --input-price and --output-price)")
    else:
        lines.append(
            f"  Cost       {_usd(costs['likely'])} likely ({_usd(costs['low'])} to {_usd(costs['high'])})"
            + (" at built-in prices" if source == "built-in" else "")
        )
    if args.max_cost is not None:
        lines.append("  Budget     " + _budget_line("--max-cost", float(args.max_cost), costs))
    else:
        lines.append("  Budget     no per-build cost cap (set one with --max-cost)")
    if ledger_path:
        if ledger:
            cap = ledger.get("cap_usd")
            remaining = ledger.get("remaining_usd")
            text = f"{_usd(ledger.get('spent_usd'))} spent"
            if cap is not None:
                text += f" of {_usd(cap)}, {_usd(remaining)} left"
                if pricing is not None and remaining is not None and float(remaining) < costs["high"]:  # type: ignore[arg-type]
                    text += " (WARNING: less than the high estimate)"
            else:
                text += ", no cap"
            lines.append(f"  Ledger     {text} ({ledger_path})")
        else:
            cap = getattr(args, "ledger_cap", None)
            lines.append(
                f"  Ledger     new ledger at {ledger_path}"
                + (f" with cap {_usd(cap)}" if cap is not None else " without a cap (tracking only)")
            )
    lines.append("  Commands   model-requested commands run with your user privileges (not an OS sandbox)")
    return lines


def _peek_ledger(path: Optional[str]) -> Optional[Dict[str, object]]:
    """Read a spend ledger without locking or rewriting it (for the plan and dry runs)."""
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, ValueError):
        raise ValueError(f"spend ledger is unreadable: {path}") from None
    if not isinstance(data, dict):
        raise ValueError(f"spend ledger is corrupt: {path}")

    def amount(value: object) -> float:
        try:
            return float(Decimal(str(value)))
        except (ArithmeticError, ValueError):
            return 0.0

    reservations = data.get("reservations") if isinstance(data.get("reservations"), dict) else {}
    reserved = sum(amount(item.get("amount_usd")) for item in reservations.values() if isinstance(item, dict))  # type: ignore[union-attr]
    spent = amount(data.get("spent_usd", "0"))
    cap = None if data.get("cap_usd") is None else amount(data.get("cap_usd"))
    return {
        "cap_usd": cap,
        "cap_set": bool(data.get("cap_set")),
        "spent_usd": spent,
        "reserved_usd": reserved,
        "remaining_usd": None if cap is None else max(0.0, cap - spent - reserved),
    }


def _check_ledger_cap(args: argparse.Namespace, ledger: Optional[Mapping[str, object]], path: Optional[str]) -> None:
    """Refuse a different --ledger-cap before anything is written (SpendLedger checks again under its lock)."""
    requested = getattr(args, "ledger_cap", None)
    if requested is None or ledger is None or getattr(args, "raise_ledger_cap", None):
        return
    stored = ledger.get("cap_usd")
    if stored is None and not ledger.get("cap_set"):
        return
    if stored is None or Decimal(str(stored)) != Decimal(str(requested)):
        shown = "unlimited" if stored is None else _usd(stored)
        raise ValueError(
            f"spend ledger cap is {shown}; refusing to change it to {_usd(requested)} (ledger {path}); "
            "pass --raise-ledger-cap to change it"
        )


def _confirm(lines: Sequence[str]) -> bool:
    for line in lines:
        print(line, file=sys.stderr)
    sys.stderr.write("Start the build? [y/N] ")
    sys.stderr.flush()
    try:
        answer = input()
    except EOFError:
        answer = ""
    return answer.strip().lower() in {"y", "yes"}


def cmd_build(args: argparse.Namespace) -> int:
    if args.concurrency != 1:
        raise ValueError(
            "the standalone engine is sequential; use `sudarshan estimate --concurrency` "
            "only for hypothetical multi-worker host planning"
        )
    from_profile = _apply_profile(args)
    if not cli_common._text(args.model):
        raise ValueError("--model is required (or use --profile NAME with a model; see `sudarshan init`)")
    brief = _load_brief(args)
    spec = cli_common.provider_spec_from_args(args, args.model)
    pricing = cli_common.pricing_from_args(args, spec)
    source = _pricing_source(args, pricing)
    _check_prices_for_limits(args, pricing, spec, from_profile=from_profile)
    if args.ledger_cap is not None and not cli_common._text(args.ledger):
        raise ValueError("--ledger-cap needs --ledger PATH")
    tools = cli_common.tools_from_args(args)
    workspace = _workspace_path(args.workspace)
    estimate = _estimate(brief, spec["model"], pricing, source, args.concurrency)  # type: ignore[arg-type]
    ledger_path = cli_common._text(args.ledger)
    ledger_path = os.path.abspath(os.path.expanduser(ledger_path)) if ledger_path else None
    ledger = _peek_ledger(ledger_path)
    _check_ledger_cap(args, ledger, ledger_path)
    if args.dry_run:
        cli_common.notifier_from_args(args, str(workspace))
        report = {
            "dry_run": True,
            "workspace": str(workspace),
            "estimate": estimate,
            "provider": spec,
            "pricing": pricing.to_dict() if pricing is not None else None,
        }
        if args.json:
            _print_json(report)
        else:
            print("Dry run only; no files were written and no model was called.")
            for line in _plan_lines(args, workspace, spec, estimate, pricing, source, ledger, ledger_path)[1:-1]:
                print(line)
        return EXIT_OK

    if workspace.exists() and not workspace.is_dir():
        raise ValueError(f"workspace is not a directory: {workspace}")
    state_path = _state_dir(workspace) / "engine_state.json"
    if state_path.exists():
        raise ValueError(
            f"workspace already has a build ({state_path}); continue it with: "
            f"sudarshan resume --workspace {_shell_quote(str(workspace))}"
        )
    notifier = cli_common.notifier_from_args(args, str(workspace))
    api_key = cli_common.resolve_api_key(args, spec)
    provider = cli_common.provider_from_spec(spec, api_key=api_key)
    if not args.allow_host_commands:
        raise ValueError(
            "host commands are not OS-sandboxed; review the risk and pass --allow-host-commands"
        )
    _check_command_user(args.command_user)
    config = _engine_config(args, workspace=workspace, directive=brief.text, model=spec["model"], spec=spec, pricing=pricing)  # type: ignore[arg-type]
    if not args.yes:
        if not _stdin_is_tty():
            raise ValueError(
                "stdin is not a terminal, so the build cannot ask for confirmation; review the plan with "
                "`sudarshan build --dry-run` (or `sudarshan estimate`) and pass --yes"
            )
        if not _confirm(_plan_lines(args, workspace, spec, estimate, pricing, source, ledger, ledger_path)):
            print("Build cancelled; nothing was written.", file=sys.stderr if args.json else sys.stdout)
            return EXIT_OK
    if ledger_path:
        cli_common.ledger_from_args(args)  # creates the ledger on first use and stores its cap
    workspace.mkdir(parents=True, exist_ok=True)
    cli_common._write_json_atomic(str(_state_dir(workspace) / "estimate.json"), estimate)
    _save_run_config(workspace, args, spec, pricing, config)
    _clear_stop_file(_state_dir(workspace))
    return _drive(args, config, provider, notifier=notifier, tools=tools, budget_cap=args.max_cost)


def cmd_resume(args: argparse.Namespace) -> int:
    workspace = _workspace_path(args.workspace)
    state = _require_state(workspace)
    status = state.get("status")
    ledger_hint = _saved_ledger_path(workspace)
    if status == "COMPLETED" or status in REOPENABLE_STATUSES:
        if status == "COMPLETED" and not args.json:
            print("This build already completed.")
        _report(args, state, str(workspace), ledger_hint)
        return _exit_code(state)
    if status == "WAITING_HUMAN" and not _interactive(args):
        _report(args, state, str(workspace), ledger_hint)
        return EXIT_WAITING
    model = str(state.get("model") or "")
    args.model = model  # the build's model is fixed; a profile for another model lends no prices
    from_profile = _apply_profile(args)
    _apply_saved_run_config(args)
    if not args.allow_host_commands:
        raise ValueError(
            "host commands are not OS-sandboxed; pass --allow-host-commands after reviewing the risk"
        )
    spec = cli_common.provider_spec_from_args(args, model)
    pricing = cli_common.pricing_from_args(args, spec)
    limits = state.get("limits") if isinstance(state.get("limits"), dict) else {}
    _check_prices_for_limits(args, pricing, spec, limits.get("max_cost_usd"), from_profile)  # type: ignore[union-attr]
    tools = cli_common.tools_from_args(args)
    notifier = cli_common.notifier_from_args(args, str(workspace))
    api_key = cli_common.resolve_api_key(args, spec)
    provider = cli_common.provider_from_spec(spec, api_key=api_key)
    _check_command_user(args.command_user)
    saved_commands = state.get("required_verification_commands")
    required = None
    if isinstance(saved_commands, list):
        required = [list(command) for command in saved_commands if isinstance(command, list)]
        given = [list(command) for command in _parse_verification_commands(args.verify_command_json or [])]
        if given != required:
            print(
                "WARNING: required verification commands are fixed when a build starts; "
                "--verify-command-json is ignored on resume",
                file=sys.stderr,
            )
    config = _engine_config(
        args,
        workspace=workspace,
        directive=str(state.get("directive") or ""),
        model=model,
        spec=spec,
        pricing=pricing,
        required_commands=required,
    )
    _ensure_not_running(workspace)
    if config.ledger_path:
        cli_common.ledger_from_args(args)
    _save_run_config(workspace, args, spec, pricing, config)
    _clear_stop_file(_state_dir(workspace))
    budget_cap = args.max_cost if args.max_cost is not None else limits.get("max_cost_usd")  # type: ignore[union-attr]
    return _drive(args, config, provider, notifier=notifier, tools=tools, budget_cap=budget_cap)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# estimate / status / input / reopen / stop
# ---------------------------------------------------------------------------


def cmd_estimate(args: argparse.Namespace) -> int:
    _apply_profile(args)
    model = cli_common._text(args.model) or "unspecified"
    brief = _load_brief(args)
    spec = {
        "kind": resolve_preset(cli_common._selected_preset(args)).name,
        "model": model,
        "options": {"service_tier": cli_common._text(args.service_tier)},
    }
    pricing = cli_common.pricing_from_args(args, spec)
    source = _pricing_source(args, pricing)
    estimate = _estimate(brief, model, pricing, source, args.concurrency)
    if args.output:
        cli_common._write_json_atomic(os.path.abspath(args.output), estimate)
    if args.json:
        _print_json(estimate)
        return EXIT_OK
    ranges = _ranges(estimate)
    tokens, minutes, costs = ranges["total_tokens"], ranges["elapsed_minutes"], ranges["cost_usd"]
    print(f"Model: {estimate['model']} | Confidence: {estimate['confidence']}")
    print(f"Tokens (likely): {tokens['likely']:,} [{tokens['low']:,} - {tokens['high']:,}]")
    print(f"Elapsed (likely): {minutes['likely']} minutes [{minutes['low']} - {minutes['high']}]")
    if pricing is None:
        print("Cost (likely): unknown")
    else:
        print(f"Cost (likely): ${costs['likely']:.4f} [${costs['low']:.4f} - ${costs['high']:.4f}]")
    print(f"Pricing: {_pricing_text(pricing, source, spec)}")
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    workspace = _workspace_path(args.workspace)
    state = _read_state(workspace, args.state_dir)
    factory = load_factory_state(workspace)
    if state is None and factory is None:
        directory = resolve_state_dir(workspace, args.state_dir)
        raise FileNotFoundError(f"no Sudarshan build found at {directory}; start one with `sudarshan build`")
    if args.json:
        _print_json(state if state is not None else factory)
        return EXIT_OK
    ledger = args.ledger or _saved_ledger_path(workspace)
    print(render_status(state, ledger=ledger, factory=factory, workspace=workspace))
    return EXIT_OK


def _legacy_projection_for(workspace: Path) -> bool:
    try:
        engine = _read_run_config(workspace).get("engine")
    except ValueError:
        return False
    return bool(engine.get("legacy_projection")) if isinstance(engine, dict) else False


def cmd_input(args: argparse.Namespace) -> int:
    workspace = _workspace_path(args.workspace)
    state = AutonomousEngine.load_state(str(workspace), args.state_dir)
    if state is None:
        directory = resolve_state_dir(workspace, args.state_dir)
        raise FileNotFoundError(f"no Sudarshan build found at {directory}")
    if state.get("status") != "WAITING_HUMAN":
        raise ValueError(f"the build is not waiting for human input (status {state.get('status')})")
    # Recording an answer never calls a provider, so no pricing or limits are needed.
    config = EngineConfig(
        workspace_root=str(workspace),
        directive=str(state["directive"]),
        model=str(state["model"]),
        state_dir=args.state_dir,
        legacy_projection=_legacy_projection_for(workspace),
    )
    engine = AutonomousEngine(config, _NoopProvider())
    engine.provide_human_input(args.value)
    print(
        "Human input recorded. Continue with: "
        f"sudarshan resume --workspace {_shell_quote(str(workspace))}"
    )
    return EXIT_OK


def _saved_pricing(workspace: Path, model: str) -> Optional[Pricing]:
    """Pricing implied by the saved run configuration (explicit prices or the built-in table)."""
    namespace = build_parser().parse_args(["resume", "--workspace", str(workspace)])
    _apply_saved_run_config(namespace)
    spec = {
        "kind": resolve_preset(cli_common._selected_preset(namespace)).name,
        "model": model,
        "options": {"service_tier": namespace.service_tier},
    }
    return cli_common.pricing_from_args(namespace, spec)


def cmd_reopen(args: argparse.Namespace) -> int:
    workspace = _workspace_path(args.workspace)
    state = _require_state(workspace)
    model = str(state.get("model") or "")
    pricing = _saved_pricing(workspace, model)
    if args.max_cost is not None and pricing is None:
        raise ValueError(
            "--max-cost needs prices and this build has none; reopen without --max-cost, then run "
            "sudarshan resume with --input-price, --output-price, and --max-cost"
        )
    config = EngineConfig(
        workspace_root=str(workspace),
        directive=str(state.get("directive") or ""),
        model=model,
        pricing=pricing,
        legacy_projection=_legacy_projection_for(workspace),
    )
    engine = AutonomousEngine(config, _NoopProvider())
    previous = engine.state.get("status")
    engine.reopen(
        max_steps=args.max_steps,
        max_cost_usd=args.max_cost,
        max_input_tokens=args.max_input_tokens,
        max_output_tokens=args.max_output_tokens,
        reason=args.reason or "",
    )
    limits = engine.state.get("limits") if isinstance(engine.state.get("limits"), dict) else {}
    shown = []
    for key, label in (
        ("max_steps", "max steps"),
        ("max_cost_usd", "max cost"),
        ("max_input_tokens", "max input tokens"),
        ("max_output_tokens", "max output tokens"),
    ):
        value = limits.get(key)  # type: ignore[union-attr]
        if value is not None:
            shown.append(f"{label} {_usd(value) if key == 'max_cost_usd' else value}")
    print(f"Reopened {previous} -> READY ({', '.join(shown) or 'limits unchanged'}).")
    print(f"Continue with: sudarshan resume --workspace {_shell_quote(str(workspace))}")
    return EXIT_OK


def cmd_stop(args: argparse.Namespace) -> int:
    workspace = _workspace_path(args.workspace)
    state = _read_state(workspace, args.state_dir)
    factory = load_factory_state(workspace)
    if state is None and factory is None:
        raise FileNotFoundError(f"no Sudarshan run found in {workspace}")
    target = _shell_quote(str(workspace))
    if state is not None:
        status = state.get("status")
        directory = resolve_state_dir(workspace, args.state_dir)
        if status in STOPPABLE_STATUSES:
            _write_stop_file(directory, "cli")
            if status == "WAITING_HUMAN":
                print("Stop requested; the build waits for its answer and pauses once the answer is given.")
            else:
                print("Stop requested; the build pauses before its next model call.")
                if _lease_holder(directory) is None:
                    print("No live process holds this build right now; if it was interrupted, `sudarshan resume` continues it.")
            print(f"Check it with: sudarshan status --workspace {target}")
        else:
            print(f"The build is not running (status {status}); nothing to stop.")
    if factory is not None and factory.get("status") in {"RUNNING", "WAITING_HUMAN"}:
        inbox = workspace / STATE_DIR_NAME / "factory" / "inbox"
        name = f"{int(time.time() * 1000)}-{os.urandom(4).hex()}.json"
        cli_common._write_json_atomic(str(inbox / name), {"type": "stop"})
        print("Stop queued for the factory controller.")
    return EXIT_OK


# ---------------------------------------------------------------------------
# watch / logs / budget / providers / dashboard / mcp
# ---------------------------------------------------------------------------


def _json_line_printer(stream) -> Callable[[Dict[str, object]], None]:
    def emit(event: Dict[str, object]) -> None:
        stream.write(json.dumps(redact_obj(event), ensure_ascii=True, separators=(",", ":"), default=str) + "\n")
        stream.flush()

    return emit


def cmd_watch(args: argparse.Namespace) -> int:
    workspace = _workspace_path(args.workspace)
    if not workspace.is_dir():
        raise FileNotFoundError(f"workspace does not exist: {workspace}")
    initial = _read_state(workspace, args.state_dir)
    if initial is None:
        print(f"Waiting for a build to start in {workspace} (Ctrl-C stops watching)...", file=sys.stderr)
    limits = initial.get("limits") if initial and isinstance(initial.get("limits"), dict) else {}
    printer = EventPrinter(
        sys.stdout,
        color=False if args.no_color else None,
        budget_cap=limits.get("max_cost_usd"),  # type: ignore[union-attr]
    )
    try:
        final = follow(
            workspace,
            state_dir=args.state_dir,
            stream=sys.stdout,
            poll_interval=args.interval,
            timeout=args.timeout,
            printer=printer,
        )
    except KeyboardInterrupt:
        print(
            "\nStopped watching; the build itself keeps running. "
            f"Check it with: sudarshan status --workspace {_shell_quote(str(workspace))}",
            file=sys.stderr,
        )
        return EXIT_INTERRUPTED
    final = final or _read_state(workspace, args.state_dir)
    if printer.lines_written:
        print()
    ledger = _saved_ledger_path(workspace)
    print(render_status(final, ledger=ledger, factory=load_factory_state(workspace), workspace=workspace))
    return _exit_code(final)


def cmd_logs(args: argparse.Namespace) -> int:
    workspace = _workspace_path(args.workspace)
    directory = resolve_state_dir(workspace, args.state_dir)
    if not directory.is_dir():
        raise FileNotFoundError(f"no Sudarshan run found in {workspace} ({directory} does not exist)")
    emit = (
        _json_line_printer(sys.stdout)
        if args.json
        else EventPrinter(sys.stdout, color=False if args.no_color else None)
    )
    if not args.follow:
        events = read_events(workspace, args.state_dir)
        if args.limit is not None:
            events = events[-args.limit:] if args.limit else []
        for event in events:
            emit(event)
        if not events and not args.json:
            print("No events yet.", file=sys.stderr)
        return EXIT_OK
    threshold: Optional[int] = None
    if args.limit is not None:
        existing = [event for event in read_events(workspace, args.state_dir) if isinstance(event.get("event_id"), int)]
        window = existing[-args.limit:] if args.limit else []
        if window:
            threshold = int(window[0]["event_id"])  # type: ignore[arg-type]
        elif existing:
            threshold = int(existing[-1]["event_id"]) + 1  # type: ignore[arg-type]

    def filtered(event: Dict[str, object]) -> None:
        event_id = event.get("event_id")
        if threshold is not None and isinstance(event_id, int) and not isinstance(event_id, bool) and event_id < threshold:
            return
        emit(event)

    try:
        follow(
            workspace,
            state_dir=args.state_dir,
            stream=sys.stdout,
            from_start=True,
            json_lines=args.json,
            printer=None if (args.json and threshold is None) else filtered,
        )
    except KeyboardInterrupt:
        print("\nStopped following the log.", file=sys.stderr)
        return EXIT_INTERRUPTED
    return EXIT_OK


def cmd_budget(args: argparse.Namespace) -> int:
    path = cli_common._text(args.ledger)
    if not path and args.profile:
        path = cli_common._text(cli_common.load_profile(args.profile).get("ledger"))
    if not path:
        raise ValueError("pass --ledger PATH (or --profile NAME for a profile that sets a ledger)")
    resolved = os.path.abspath(os.path.expanduser(path))
    summary = load_ledger_summary(resolved)
    if args.json:
        _print_json({"path": resolved, "found": summary is not None, **(summary or {})})
    elif summary is None:
        print(f"No spend ledger at {resolved}; the first build run with --ledger {_shell_quote(resolved)} creates it.")
    else:
        print(render_ledger(summary))
        print(f"  File       {resolved}")
    return EXIT_OK if summary is not None else EXIT_USAGE


def _preset_rows() -> List[Dict[str, object]]:
    rows = []
    for preset in list_presets():
        rows.append(
            {
                "name": preset.name,
                "kind": preset.kind,
                "base_url": preset.base_url,
                "api_key_env": preset.api_key_env,
                "api_key_set": bool(preset.api_key_env and os.environ.get(preset.api_key_env, "").strip()),
                "description": preset.description,
                "defaults": dict(preset.defaults),
            }
        )
    return rows


def cmd_providers(args: argparse.Namespace) -> int:
    rows = _preset_rows()
    if args.json:
        _print_json(rows)
        return EXIT_OK
    import textwrap

    width = max(60, min(shutil.get_terminal_size(fallback=(100, 24)).columns, 120))
    print("Provider presets (use one with --preset NAME):")
    print()
    print(f"  {'NAME':<18} {'KIND':<18} KEY VARIABLE")
    for row in rows:
        key = row["api_key_env"]
        key_text = f"{key} ({'set' if row['api_key_set'] else 'not set'})" if key else "none needed"
        print(f"  {row['name']:<18} {row['kind']:<18} {key_text}")
        for line in textwrap.wrap(str(row["description"]), width=width - 22):
            print(f"  {'':<18} {line}")
    print()
    print("Bedrock also accepts SigV4 credentials (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY) and needs a region.")
    return EXIT_OK


def cmd_dashboard(args: argparse.Namespace) -> int:
    import dashboard

    argv = ["--workspace", str(_workspace_path(args.workspace)), "--port", str(args.port), "--host", args.host]
    if args.state_dir:
        argv += ["--state-dir", args.state_dir]
    if args.ledger:
        argv += ["--ledger", os.path.abspath(os.path.expanduser(args.ledger))]
    if args.open:
        argv.append("--open")
    if args.allow_remote:
        argv.append("--allow-remote")
    return int(dashboard.main(argv))


def cmd_mcp(args: argparse.Namespace) -> int:
    import mcp_server

    argv = ["--workspace-root", os.path.abspath(os.path.expanduser(args.workspace_root))]
    for url in args.allow_base_url or []:
        argv += ["--allow-base-url", url]
    for name in args.allow_api_key_env or []:
        argv += ["--allow-api-key-env", name]
    argv += ["--log-level", args.log_level]
    return int(mcp_server.main(argv))


# ---------------------------------------------------------------------------
# init (profiles)
# ---------------------------------------------------------------------------


class _WizardAborted(Exception):
    pass


def _ask(prompt: str, *, default: Optional[str] = None, required: bool = True, validate=None) -> Optional[str]:
    """Ask one wizard question on stderr; ``none`` clears an optional default."""
    suffix = f" [{default}]" if default else ""
    for _attempt in range(5):
        sys.stderr.write(f"{prompt}{suffix}: ")
        sys.stderr.flush()
        try:
            raw = input()
        except EOFError:
            raise _WizardAborted() from None
        value = raw.strip()
        if not required and value.lower() in {"none", "-"}:
            return None
        value = value or (default or "")
        if not value:
            if not required:
                return None
            print("  Please enter a value.", file=sys.stderr)
            continue
        if validate is None:
            return value
        try:
            return validate(value)
        except (ValueError, argparse.ArgumentTypeError) as exc:
            print(f"  {exc}", file=sys.stderr)
    raise ValueError("too many invalid answers; nothing was saved")


def _validated_preset(value: str) -> str:
    presets = [preset.name for preset in list_presets()]
    if value.isdigit() and 1 <= int(value) <= len(presets):
        return presets[int(value) - 1]
    return resolve_preset(value).name


def _validated_env_name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", value):
        raise ValueError(
            "enter the NAME of the environment variable that holds the key (for example OPENAI_API_KEY), "
            "never the key itself"
        )
    return value


def _validated_region(value: str) -> str:
    if not re.fullmatch(r"[a-z]{2}(-[a-z]+)+-\d", value):
        raise ValueError("a region looks like us-east-1")
    return value


def _validated_amount(value: str) -> str:
    return str(cli_common._non_negative_float(value))


def _validated_token(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value):
        raise ValueError("use letters, digits, '.', '_' or '-', for example high")
    return value


def _validated_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("enter an http(s) URL such as http://127.0.0.1:8080")
    return value


def _key_status(preset_name: str, key_env: Optional[str]) -> str:
    preset = resolve_preset(preset_name)
    if preset.kind == "command" or not key_env:
        return "no API key needed"
    if os.environ.get(key_env, "").strip():
        return f"{key_env} is set"
    if preset.kind == "bedrock" and os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY"):
        return f"{key_env} is not set; AWS SigV4 credentials from AWS_ACCESS_KEY_ID will be used"
    return f"{key_env} is not set yet; export it before building"


def _init_wizard(args: argparse.Namespace, existing: Mapping[str, object], path: str) -> Optional[Dict[str, object]]:
    current = dict(existing)
    print("Sudarshan setup saves a provider profile. API keys are never stored.", file=sys.stderr)
    print(f"Profiles file: {path}", file=sys.stderr)
    if current and not args.force:
        replace = _ask(f"Profile {args.name!r} exists. Replace it? [y/N]", required=False)
        if (replace or "").lower() not in {"y", "yes"}:
            return None
    presets = list_presets()
    print("", file=sys.stderr)
    for number, preset in enumerate(presets, start=1):
        print(f"  {number:>2}. {preset.name:<18} {preset.description[:70]}", file=sys.stderr)
    preset_name = _ask(
        "Preset (number or name)",
        default=args.preset or current.get("preset"),  # type: ignore[arg-type]
        validate=_validated_preset,
    )
    preset = resolve_preset(str(preset_name))
    profile: Dict[str, object] = {"preset": preset.name}
    same = current.get("preset") == preset.name
    suggested_model = args.model or (current.get("model") if same else None)
    if not suggested_model and preset.kind == "bedrock":
        suggested_model = "global.moonshotai.kimi-k3.1"
    profile["model"] = _ask("Model ID", default=suggested_model)  # type: ignore[arg-type]
    if preset.kind == "bedrock":
        profile["region"] = _ask(
            "AWS region",
            default=args.region or (current.get("region") if same else None) or os.environ.get("AWS_REGION") or "us-east-1",  # type: ignore[arg-type]
            validate=_validated_region,
        )
    if preset.kind == "openai-compatible":
        base_url = _ask(
            "Base URL",
            default=args.base_url or (current.get("base_url") if same else None) or preset.base_url,  # type: ignore[arg-type]
            validate=_validated_url,
        )
        if base_url and base_url.rstrip("/") != (preset.base_url or "").rstrip("/"):
            profile["base_url"] = base_url
    if preset.kind != "command":
        key_default = args.api_key_env or (current.get("api_key_env") if same else None) or preset.api_key_env
        key_env = _ask(
            "Environment variable that holds the API key" + ("" if preset.api_key_env else " (none for local servers)"),
            default=key_default,  # type: ignore[arg-type]
            required=bool(preset.api_key_env),
            validate=_validated_env_name,
        )
        if key_env:
            profile["api_key_env"] = key_env
        print(f"  {_key_status(preset.name, key_env)}", file=sys.stderr)
    if preset.kind in ("openai-compatible", "bedrock"):
        profile["reasoning_effort"] = _ask(
            "Reasoning effort (blank for the provider default)",
            default=args.reasoning_effort or (current.get("reasoning_effort") if same else None),  # type: ignore[arg-type]
            required=False,
            validate=_validated_token,
        )
        profile["service_tier"] = _ask(
            "Service tier (blank for default)",
            default=args.service_tier or (current.get("service_tier") if same else None),  # type: ignore[arg-type]
            required=False,
            validate=_validated_token,
        )
    budget = _ask(
        "Default budget per build in USD (blank for none)",
        default=_amount_text(args.max_cost if args.max_cost is not None else current.get("max_cost")),
        required=False,
        validate=_validated_amount,
    )
    if budget is not None:
        profile["max_cost"] = float(budget)
    ledger_default = args.ledger or current.get("ledger")
    if not ledger_default and preset.api_key_env:  # paid APIs get a shared ledger by default
        ledger_default = os.path.join(cli_common._config_dir(), "ledger.json")
    ledger = _ask(
        "Spend ledger file shared by every build ('none' to skip)",
        default=str(ledger_default) if ledger_default else None,
        required=False,
    )
    if ledger:
        profile["ledger"] = os.path.abspath(os.path.expanduser(ledger))
    known = lookup_pricing(preset.name, str(profile["model"]), profile.get("service_tier"))  # type: ignore[arg-type]
    if known is None and (budget is not None or ledger):
        print(
            f"  No built-in price is known for {profile['model']}; budgets and the ledger need prices.",
            file=sys.stderr,
        )
        for key, label in (("input_price", "Input price per 1M tokens (USD)"), ("output_price", "Output price per 1M tokens (USD)")):
            value = _ask(
                label,
                default=_amount_text(getattr(args, key) if getattr(args, key) is not None else (current.get(key) if same else None)),
                validate=_validated_amount,
            )
            profile[key] = float(value)  # type: ignore[arg-type]
    web = _ask(
        "SearXNG URL for web search (blank to skip)",
        default=args.web_search or current.get("web_search"),  # type: ignore[arg-type]
        required=False,
        validate=_validated_url,
    )
    if web:
        profile["web_search"] = web
    return {key: value for key, value in profile.items() if value is not None}


def _amount_text(value: object) -> Optional[str]:
    if value is None:
        return None
    return f"{float(value):g}"  # type: ignore[arg-type]


def _init_from_flags(args: argparse.Namespace) -> Dict[str, object]:
    if not args.preset or not args.model:
        raise ValueError("--non-interactive needs at least --preset and --model")
    preset = resolve_preset(args.preset)
    profile: Dict[str, object] = {"preset": preset.name}
    for key in cli_common._PROFILE_KEYS:
        if key == "preset":
            continue
        value = getattr(args, key, None)
        if value is not None:
            profile[key] = value
    if "ledger" in profile:
        profile["ledger"] = os.path.abspath(os.path.expanduser(str(profile["ledger"])))
    for key, check in (
        ("reasoning_effort", _validated_token),
        ("service_tier", _validated_token),
        ("base_url", _validated_url),
        ("web_search", _validated_url),
    ):
        if key in profile:
            try:
                check(str(profile[key]))
            except ValueError as exc:
                raise ValueError(f"--{key.replace('_', '-')}: {exc}") from None
    if preset.kind == "bedrock" and "region" in profile:
        _validated_region(str(profile["region"]))
    if preset.kind != "bedrock" and "region" in profile:
        raise ValueError("--region applies only to Bedrock presets")
    if preset.kind == "openai-compatible" and not preset.base_url and "base_url" not in profile:
        raise ValueError(f"preset {preset.name!r} needs --base-url ({preset.description})")
    return profile


def cmd_init(args: argparse.Namespace) -> int:
    path = cli_common._profiles_path()
    profiles = cli_common._read_profiles(path)
    existing = profiles.get(args.name, {})
    if args.non_interactive or not _stdin_is_tty():
        if existing and not args.force:
            raise ValueError(f"profile {args.name!r} already exists in {path}; pass --force to replace it")
        profile = _init_from_flags(args)
    else:
        try:
            profile = _init_wizard(args, existing, path)
        except _WizardAborted:
            print("\nSetup cancelled; nothing was saved.", file=sys.stderr)
            return EXIT_USAGE
        if profile is None:
            print("Nothing changed.", file=sys.stderr)
            return EXIT_OK
    cli_common._save_profile(args.name, profile, path)
    if args.json:
        _print_json({"path": path, "name": args.name, "profile": profile})
        return EXIT_OK
    print(f"Saved profile {args.name!r} to {path}")
    for key in sorted(profile):
        print(f"  {key:<16} {profile[key]}")
    print(f"Key: {_key_status(str(profile['preset']), profile.get('api_key_env'))}")  # type: ignore[arg-type]
    print(f"Next: sudarshan doctor --profile {args.name}")
    print(f'      sudarshan build --profile {args.name} --idea "..." --workspace ./builds/app --allow-host-commands')
    return EXIT_OK


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def _probe_version(executable: str, args: Sequence[str] = ("--version",)) -> Optional[str]:
    try:
        completed = subprocess.run(
            [executable, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    text = (completed.stdout or completed.stderr).strip().splitlines()
    return text[0].strip()[:120] if text else ""


def _doctor_tool(name: str, purpose: str) -> Tuple[str, str]:
    executable = shutil.which(name)
    if executable is None:
        return "MISSING", f"not on PATH (optional: {purpose})"
    version = _probe_version(executable)
    if version is None:
        return "WARN", f"found at {executable} but `{name} --version` failed"
    if name == "node":
        match = re.match(r"v?(\d+)", version)
        if match and int(match.group(1)) < 18:
            return "WARN", f"{version}; Node 18 or newer is needed ({purpose})"
    return "OK", version


def _doctor_ledger(path: str) -> Tuple[str, str]:
    resolved = os.path.abspath(os.path.expanduser(path))
    if os.path.isdir(resolved):
        return "MISSING", f"{resolved} is a directory, not a ledger file"
    if os.path.isfile(resolved):
        directory = os.path.dirname(resolved)
        if not (os.access(resolved, os.R_OK | os.W_OK) and os.access(directory, os.W_OK)):
            return "MISSING", f"{resolved} is not writable"
        try:
            with open(resolved, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            cap, spent = data.get("cap_usd"), data.get("spent_usd")
            detail = f"writable: {resolved} (spent {_usd(spent)}" + (f" of {_usd(cap)})" if cap is not None else ", no cap)")
        except (OSError, ValueError, AttributeError):
            return "MISSING", f"{resolved} is not a readable spend ledger"
        return "OK", detail
    parent = os.path.dirname(resolved)
    while parent and not os.path.isdir(parent):
        next_parent = os.path.dirname(parent)
        if next_parent == parent:
            break
        parent = next_parent
    if parent and os.access(parent, os.W_OK):
        return "OK", f"{resolved} will be created on first use"
    return "MISSING", f"cannot create {resolved}: {parent or 'its directory'} is not writable"


def _doctor_searxng(url: str) -> Tuple[str, str]:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "WARN", f"{url} is not an http(s) URL"
    target = url.rstrip("/") + "/search?" + urlencode({"q": "sudarshan doctor", "format": "json"})
    request = urllib.request.Request(target, headers={"Accept": "application/json", "User-Agent": "SudarshanDoctor"})
    handlers: List[urllib.request.BaseHandler] = []
    if cli_common._is_loopback_url(url):
        handlers.append(urllib.request.ProxyHandler({}))  # a local instance is never reached through a proxy
    try:
        with urllib.request.build_opener(*handlers).open(request, timeout=8) as response:
            data = json.loads(response.read(2_000_000).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            return "WARN", f"{url} refused JSON output; enable json under search.formats in settings.yml"
        return "WARN", f"{url} answered HTTP {exc.code}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        return "WARN", f"{url} is unreachable: {_one_line(reason)[:160]}"
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return "WARN", f"{url} did not return SearXNG JSON results"
    return "OK", f"{url} reachable ({len(data['results'])} results for a test query)"


def _doctor_playwright(path: str) -> Tuple[str, str]:
    if not os.path.isdir(path):
        return "WARN", f"PLAYWRIGHT_BROWSERS_PATH={path} does not exist"
    browsers = sorted(
        name for name in os.listdir(path) if name.split("-", 1)[0] in {"chromium", "firefox", "webkit", "chromium_headless_shell"}
    )
    if not browsers:
        return "WARN", f"no browsers in {path}; run `npx playwright install chromium`"
    return "OK", ", ".join(browsers[:6]) + (f" (+{len(browsers) - 6} more)" if len(browsers) > 6 else "")


def _doctor_provider(args: argparse.Namespace, add) -> None:
    try:
        preset = resolve_preset(str(args.preset))
    except ValueError as exc:
        add("provider", "MISSING", str(exc), required=True)
        return
    key_env = args.api_key_env or preset.api_key_env
    label = f"{preset.name} ({preset.kind})"
    if preset.kind == "command":
        add("provider", "OK", f"{label}: no API key needed", required=True)
    elif preset.kind == "bedrock":
        if key_env and os.environ.get(key_env, "").strip():
            add("provider", "OK", f"{label}: {key_env} is set (Bedrock API key)", required=True)
        elif os.environ.get("AWS_ACCESS_KEY_ID", "").strip() and os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip():
            add("provider", "OK", f"{label}: {key_env} not set; AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY are set (SigV4)", required=True)
        else:
            add("provider", "MISSING", f"{label}: set {key_env} (Bedrock API key) or AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY", required=True)
        region = args.region or os.environ.get("AWS_REGION", "").strip() or os.environ.get("AWS_DEFAULT_REGION", "").strip()
        if region:
            add("region", "OK", region, required=True)
        else:
            add("region", "MISSING", "pass --region, set AWS_REGION, or add region to the profile", required=True)
    elif not key_env:
        add("provider", "OK", f"{label}: no API key needed", required=True)
    else:
        base_url = getattr(args, "base_url", None) or preset.base_url
        if os.environ.get(key_env, "").strip():
            add("provider", "OK", f"{label}: {key_env} is set", required=True)
        elif cli_common._is_loopback_url(base_url) and preset.kind == "openai-compatible":
            add("provider", "OK", f"{label}: {key_env} not set; not needed for the local endpoint {base_url}", required=True)
        else:
            add("provider", "MISSING", f"{label}: {key_env} is not set; export it before building", required=True)
    if args.model:
        spec = {"kind": preset.name, "model": args.model, "options": {"service_tier": args.service_tier}}
        try:
            pricing = cli_common.pricing_from_args(args, spec)
        except ValueError as exc:
            add("pricing", "WARN", str(exc))
            return
        if pricing is None:
            add("pricing", "WARN", f"no built-in price for {args.model}; --max-cost and --ledger need --input-price and --output-price")
        else:
            add("pricing", "OK", f"{args.model}: {_pricing_text(pricing, _pricing_source(args, pricing), spec)}")


def cmd_doctor(args: argparse.Namespace) -> int:
    checks: List[Dict[str, object]] = []

    def add(name: str, status: str, detail: str, *, required: bool = False) -> None:
        checks.append({"name": name, "status": status, "detail": detail, "required": required})

    python_ok = sys.version_info >= (3, 9)
    version = ".".join(str(value) for value in sys.version_info[:3])
    add("python", "OK" if python_ok else "MISSING", f"{version} (3.9 or newer required)", required=True)
    missing = [name for name in CORE_FILES if not (ROOT / name).exists()]
    if not Path(templates_root()).is_dir():
        missing.append("templates")
    add("core_files", "OK" if not missing else "MISSING", "all present" if not missing else "missing: " + ", ".join(missing), required=True)
    profiles_path = cli_common._profiles_path()
    if args.profile:
        try:
            cli_common.apply_profile(args, cli_common.load_profile(args.profile))
            add("profile", "OK", f"{args.profile} ({profiles_path})", required=True)
        except ValueError as exc:
            add("profile", "MISSING", str(exc), required=True)
    else:
        try:
            names = sorted(cli_common._read_profiles(profiles_path))
            if names:
                add("profiles", "OK", f"{', '.join(names)} in {profiles_path}")
            else:
                add("profiles", "MISSING", f"none yet; create one with `sudarshan init` ({profiles_path})")
        except ValueError as exc:
            add("profiles", "WARN", str(exc))
    if args.preset:
        _doctor_provider(args, add)
    if args.ledger:
        status, detail = _doctor_ledger(args.ledger)
        add("ledger", status, detail, required=True)
    searxng_url = args.web_search or os.environ.get("SEARXNG_URL", "").strip() or None
    searxng = "not_checked"
    if searxng_url:
        status, detail = _doctor_searxng(searxng_url)
        searxng = "reachable" if status == "OK" else "unreachable"
        add("searxng", status, detail)
    tools: Dict[str, Dict[str, object]] = {}
    for name, purpose in (
        ("node", "search.js and Playwright checks need Node 18+"),
        ("git", "phase tags and greenlight commits"),
        ("docker", "the bundled SearXNG stack"),
    ):
        status, detail = _doctor_tool(name, purpose)
        add(name, status, detail)
        tools[name] = {"required": False, "available": status != "MISSING", "status": status, "detail": detail}
    playwright = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if playwright:
        status, detail = _doctor_playwright(playwright)
        add("playwright", status, detail)
        tools["playwright"] = {"required": False, "available": status == "OK", "status": status, "detail": detail}
    ready = all(check["status"] == "OK" for check in checks if check["required"])
    report = {
        "version": load_version(),
        "ready": ready,
        "checks": checks,
        "requirements": {
            "python": {"status": "ready" if python_ok else "unsupported", "version": version, "minimum": "3.9"},
            "core_files": {"status": "ready" if not missing else "missing", "missing": missing},
            "openclaw": False,
        },
        "optional": {
            **tools,
            "searxng": {"required": False, "status": searxng, "url": searxng_url},
        },
    }
    if args.json:
        _print_json(report)
    else:
        print(f"Sudarshan {report['version']} doctor: {'READY' if ready else 'NOT READY'}")
        print()
        for check in checks:
            note = "" if check["required"] or check["status"] == "OK" else " (optional)"
            print(f"  {check['status']:<8} {str(check['name']).replace('_', ' '):<11} {check['detail']}{note}")
        print()
        if ready:
            print("Optional tools never block a build. OpenClaw, Docker, Node, and SearXNG are optional.")
        else:
            print("Fix the required MISSING items above, then run `sudarshan doctor` again.")
        if not args.profile and not args.preset:
            print("Tip: `sudarshan doctor --profile NAME` (or --preset NAME) also checks provider credentials.")
    return EXIT_OK if ready else EXIT_FAILED


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

_COMMAND_GROUPS = (
    ("Get started", ("init", "doctor", "providers", "estimate")),
    ("Run a build", ("build", "resume", "input", "reopen", "stop")),
    ("Follow a build", ("status", "watch", "logs", "budget", "dashboard")),
    ("Integrations", ("mcp",)),
)

_TOP_EXAMPLES = """examples:
  sudarshan init                                    # save a provider profile
  sudarshan doctor --profile default                # check keys, ledger, and tools
  sudarshan estimate --profile default --spec SPEC.md
  sudarshan build --profile default --spec SPEC.md --workspace ./builds/app --allow-host-commands
  sudarshan watch --workspace ./builds/app          # follow it from another terminal
  sudarshan resume --workspace ./builds/app

Run `sudarshan COMMAND --help` for the options of one command."""


def _formatter(prog: str) -> argparse.HelpFormatter:
    return argparse.RawDescriptionHelpFormatter(prog, max_help_position=32)


def _add_command(
    commands,
    name: str,
    summary: str,
    description: str,
    examples: Sequence[str],
    *,
    usage: Optional[str] = None,
) -> argparse.ArgumentParser:
    epilog = "examples:\n" + "\n".join(f"  {line}" for line in examples)
    options: Dict[str, object] = {}
    if usage:
        options["usage"] = usage
    return commands.add_parser(
        name,
        help=summary,
        description=f"{summary}.\n\n{description}" if description else f"{summary}.",
        epilog=epilog,
        formatter_class=_formatter,
        **options,
    )


def _workspace_argument(parser: argparse.ArgumentParser, *, state_dir: bool = False) -> None:
    group = parser.add_argument_group("workspace")
    group.add_argument("--workspace", required=True, metavar="DIR", help="Build workspace directory")
    if state_dir:
        group.add_argument(
            "--state-dir",
            metavar="DIR",
            help="Engine state directory, absolute or relative to the workspace (default: .sudarshan)",
        )


def _overview(commands) -> str:
    summaries: Dict[str, str] = {}
    for action in getattr(commands, "_choices_actions", []):
        summaries[action.dest] = action.help or ""
    for name, parser in commands.choices.items():
        summaries.setdefault(name, (parser.description or "").split("\n", 1)[0])
    lines = [
        "Sudarshan drives a model through a durable, verification-gated software build.",
        "State lives in WORKSPACE/.sudarshan, so a build can be paused, inspected, and resumed.",
    ]
    listed = set()
    for title, names in _COMMAND_GROUPS:
        present = [name for name in names if name in commands.choices]
        if not present:
            continue
        lines.append("")
        lines.append(f"{title}:")
        for name in present:
            lines.append(f"  {name:<11} {summaries.get(name, '')}")
            listed.add(name)
    extra = [name for name in commands.choices if name not in listed]
    if extra:
        lines.append("")
        lines.append("More:")
        for name in extra:
            lines.append(f"  {name:<11} {summaries.get(name, '')}")
    return "\n".join(lines)


def _register_optional_commands(commands) -> None:
    """Let optional modules add subcommands (the factory adds ``sudarshan factory``).

    When ``factory_cli`` can be imported, ``factory_cli.register(commands)`` is
    called with this parser's subparsers action. Registered parsers must set
    ``handler`` with ``set_defaults(handler=fn)``, where ``fn(args)`` returns
    the exit code. A missing module is not an error.
    """
    try:
        import factory_cli  # type: ignore[import-not-found]
    except ImportError:
        return
    register = getattr(factory_cli, "register", None)
    if callable(register):
        register(commands)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sudarshan",
        usage="sudarshan [-h] [--version] COMMAND [options]",
        epilog=EXIT_CODES + "\n\n" + _TOP_EXAMPLES,
        formatter_class=_formatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {load_version()}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", prog="sudarshan", help=argparse.SUPPRESS)
    commands.required = True

    # init ------------------------------------------------------------------
    init = _add_command(
        commands,
        "init",
        "Save a provider profile (wizard, or flags with --non-interactive)",
        "Profiles hold secret-free defaults (preset, model, region, key variable name, budget, ledger,\n"
        "reasoning effort, service tier, web search URL) for --profile NAME on build, resume, and\n"
        "estimate. They live in $SUDARSHAN_CONFIG_DIR/profiles.json, else\n"
        "$XDG_CONFIG_HOME/sudarshan/profiles.json, else ~/.config/sudarshan/profiles.json\n"
        "(%APPDATA%\\sudarshan\\profiles.json on Windows). The wizard runs when stdin is a terminal.",
        [
            "sudarshan init",
            "sudarshan init --non-interactive --name kimi --preset bedrock \\",
            "    --model global.moonshotai.kimi-k3.1 --region us-east-1 --max-cost 25 \\",
            "    --ledger ~/.config/sudarshan/ledger.json",
        ],
        usage="sudarshan init [--name NAME] [--non-interactive] [--force] [profile values]",
    )
    group = init.add_argument_group("profile options")
    group.add_argument("--name", default="default", type=_profile_name_arg, metavar="NAME", help="Profile name (default: default)")
    group.add_argument("--non-interactive", action="store_true", help="Never prompt; use only the flags below")
    group.add_argument("--force", action="store_true", help="Replace an existing profile with the same name")
    group.add_argument("--json", action="store_true", help="Print the saved profile as JSON")
    values = init.add_argument_group("profile values (the wizard suggests these as defaults)")
    values.add_argument("--preset", metavar="NAME", help="Provider preset (see `sudarshan providers`)")
    values.add_argument("--model", metavar="ID", help="Model identifier")
    values.add_argument("--region", metavar="REGION", help="AWS region for Bedrock presets")
    values.add_argument("--api-key-env", type=cli_common._env_name, metavar="NAME", help="Environment variable that holds the API key")
    values.add_argument("--base-url", metavar="URL", help="Provider base URL (required for azure-foundry)")
    values.add_argument("--api-version", metavar="VERSION", help="api-version for Azure-style endpoints")
    values.add_argument("--transport", choices=("chat", "converse"), help="Bedrock transport")
    values.add_argument("--reasoning-effort", metavar="LEVEL", help="Reasoning effort, e.g. high")
    values.add_argument("--service-tier", metavar="TIER", help="Service tier, e.g. default or flex")
    values.add_argument("--max-cost", type=cli_common._non_negative_float, metavar="USD", help="Default budget for each build")
    values.add_argument("--ledger", metavar="PATH", help="Spend ledger file shared by every build")
    values.add_argument("--input-price", type=cli_common._non_negative_float, metavar="USD", help="Input price per 1M tokens")
    values.add_argument("--output-price", type=cli_common._non_negative_float, metavar="USD", help="Output price per 1M tokens")
    values.add_argument("--price-cache-read", type=cli_common._non_negative_float, metavar="USD", help="Cached-input price per 1M tokens")
    values.add_argument("--price-cache-write", type=cli_common._non_negative_float, metavar="USD", help="Cache-write price per 1M tokens")
    values.add_argument("--web-search", metavar="URL", help="SearXNG URL for the search_web action")
    init.set_defaults(handler=cmd_init)

    # doctor ----------------------------------------------------------------
    doctor = _add_command(
        commands,
        "doctor",
        "Check Python, provider credentials, the ledger, and optional tools",
        "Prints one OK, WARN, or MISSING line per check. Only Python, the core files, and what you\n"
        "select (profile, preset, ledger) are required; Node 18+, git, Docker, SearXNG, and\n"
        "Playwright browsers (when PLAYWRIGHT_BROWSERS_PATH is set) are optional. Key values are\n"
        "never printed. Exits 1 when a required check fails.",
        ["sudarshan doctor", "sudarshan doctor --profile default", "sudarshan doctor --preset bedrock --region us-east-1 --json"],
    )
    group = doctor.add_argument_group("what to check")
    group.add_argument("--profile", metavar="NAME", help="Check this profile's preset, key variable, ledger, and SearXNG")
    group.add_argument("--preset", metavar="NAME", help="Check this preset's key variable")
    group.add_argument("--model", metavar="ID", help="Also report whether the model has a built-in price")
    group.add_argument("--api-key-env", type=cli_common._env_name, metavar="NAME", help="Key variable to check instead of the preset's")
    group.add_argument("--region", metavar="REGION", help="Bedrock region to assume")
    group.add_argument("--base-url", metavar="URL", help="Endpoint to assume (local endpoints need no key)")
    group.add_argument("--service-tier", metavar="TIER", help="Service tier for the price lookup")
    group.add_argument("--ledger", metavar="PATH", help="Check that this spend ledger is writable")
    group.add_argument("--web-search", metavar="URL", help="Check this SearXNG instance (default: $SEARXNG_URL)")
    doctor.add_argument("--json", action="store_true", help="Print the report as JSON")
    # Profile values with no doctor flag still need attributes so apply_profile can fill them.
    doctor.set_defaults(
        handler=cmd_doctor,
        input_price=None,
        output_price=None,
        price_cache_read=None,
        price_cache_write=None,
    )

    # providers -------------------------------------------------------------
    providers = _add_command(
        commands,
        "providers",
        "List provider presets and their key variables",
        "Shows whether each preset's key variable is set, never its value.",
        ["sudarshan providers", "sudarshan providers --json"],
    )
    providers.add_argument("--json", action="store_true", help="Print the presets as JSON")
    providers.set_defaults(handler=cmd_providers)

    # estimate --------------------------------------------------------------
    estimate = _add_command(
        commands,
        "estimate",
        "Estimate tokens, cost, and time without calling a model",
        "Without --input-price and --output-price, known models (for example Bedrock Kimi with\n"
        "--preset bedrock) are priced from the built-in table.",
        [
            "sudarshan estimate --spec SPEC.md --preset bedrock --model global.moonshotai.kimi-k3.1",
            "sudarshan estimate --idea \"A tested REST API\" --model my-model --input-price 1 --output-price 4 --json",
        ],
        usage="sudarshan estimate (--idea TEXT | --prd PATH | --spec PATH) [options]",
    )
    _add_input_arguments(estimate)
    group = estimate.add_argument_group("model and pricing")
    group.add_argument("--profile", metavar="NAME", help="Fill unset flags from a saved profile")
    select = group.add_mutually_exclusive_group()
    select.add_argument("--preset", metavar="NAME", help="Provider preset used for the built-in price lookup")
    select.add_argument("--provider", choices=PROVIDER_KINDS, help="Generic provider kind")
    group.add_argument("--model", metavar="ID", help="Model identifier (default: unspecified)")
    group.add_argument("--service-tier", metavar="TIER", help="Service tier for the price lookup (default, flex, priority)")
    group.add_argument("--input-price", type=cli_common._non_negative_float, metavar="USD", help="Input price per 1M tokens")
    group.add_argument("--output-price", type=cli_common._non_negative_float, metavar="USD", help="Output price per 1M tokens")
    group.add_argument("--price-cache-read", type=cli_common._non_negative_float, metavar="USD", help="Cached-input price per 1M tokens")
    group.add_argument("--price-cache-write", type=cli_common._non_negative_float, metavar="USD", help="Cache-write price per 1M tokens")
    group = estimate.add_argument_group("output options")
    group.add_argument("--concurrency", type=cli_common._positive_int, default=1, metavar="N", help="Hypothetical parallel workers (default: 1)")
    group.add_argument("--output", metavar="PATH", help="Also write the estimate JSON to this file")
    group.add_argument("--json", action="store_true", help="Print the estimate as JSON")
    estimate.set_defaults(handler=cmd_estimate)

    # build -----------------------------------------------------------------
    build = _add_command(
        commands,
        "build",
        "Estimate, confirm, and start a new build",
        "Shows the plan (estimate, cost range against --max-cost, ledger remaining) and asks for\n"
        "confirmation unless --yes is given; without a terminal on stdin, --yes is required. Progress\n"
        "lines go to stderr when it is a terminal (or with --progress). When the model asks a question\n"
        "and stdin is a terminal, the build asks inline and continues. Settings are saved to\n"
        "WORKSPACE/.sudarshan/run_config.json without secrets, so `sudarshan resume` repeats them.",
        [
            "sudarshan build --profile default --spec SPEC.md --workspace ./builds/app --allow-host-commands",
            "sudarshan build --preset bedrock --region us-east-1 --model global.moonshotai.kimi-k3.1 \\",
            "    --spec SPEC.md --workspace ./builds/app --max-cost 20 --ledger ~/.config/sudarshan/ledger.json \\",
            "    --ledger-cap 200 --allow-host-commands",
            "sudarshan build --provider command --provider-command-json '[\"python\",\"examples/demo_command_bridge.py\"]' \\",
            "    --model demo --spec examples/demo_spec.md --workspace ./builds/demo --allow-host-commands --yes",
        ],
        usage="sudarshan build (--idea TEXT | --prd PATH | --spec PATH) --workspace DIR [options]",
    )
    _add_input_arguments(build)
    group = build.add_argument_group("workspace")
    group.add_argument("--workspace", required=True, metavar="DIR", help="Directory to build in (created when missing)")
    group.add_argument("--yes", action="store_true", help="Start without the confirmation prompt")
    group.add_argument("--dry-run", action="store_true", help="Show the plan and validate flags; write nothing and call no model")
    group.add_argument(
        "--concurrency",
        type=cli_common._positive_int,
        default=1,
        metavar="N",
        help="Standalone execution concurrency (fixed at 1)",
    )
    cli_common.add_provider_arguments(build)
    cli_common.add_budget_arguments(build)
    cli_common.add_runtime_arguments(build)
    cli_common.add_connector_arguments(build)
    cli_common.add_output_arguments(build)
    build.set_defaults(handler=cmd_build)

    # resume ----------------------------------------------------------------
    resume = _add_command(
        commands,
        "resume",
        "Continue a paused, interrupted, or waiting build",
        "Flags left out are restored from WORKSPACE/.sudarshan/run_config.json; flags you give are\n"
        "saved there so the next plain resume keeps them. A waiting question is asked inline when\n"
        "stdin is a terminal. FAILED, BUDGET_EXCEEDED, and MAX_STEPS builds need `sudarshan reopen`\n"
        "first.",
        [
            "sudarshan resume --workspace ./builds/app",
            "sudarshan resume --workspace ./builds/app --max-runtime 2h --max-cost 40",
        ],
        usage="sudarshan resume --workspace DIR [options]",
    )
    group = resume.add_argument_group("workspace")
    group.add_argument("--workspace", required=True, metavar="DIR", help="Build workspace directory")
    cli_common.add_provider_arguments(resume, resume=True)
    cli_common.add_budget_arguments(resume, resume=True)
    cli_common.add_runtime_arguments(resume, resume=True)
    cli_common.add_connector_arguments(resume, resume=True)
    cli_common.add_output_arguments(resume)
    resume.set_defaults(handler=cmd_resume)

    # input -----------------------------------------------------------------
    human_input = _add_command(
        commands,
        "input",
        "Answer the build's pending question",
        "Records the answer without calling a model; continue with `sudarshan resume`.",
        ['sudarshan input --workspace ./builds/app --value "Use PostgreSQL"'],
    )
    _workspace_argument(human_input, state_dir=True)
    human_input.add_argument("--value", required=True, metavar="TEXT", help="The answer (use --value=TEXT when it starts with '-')")
    human_input.set_defaults(handler=cmd_input)

    # reopen ----------------------------------------------------------------
    reopen = _add_command(
        commands,
        "reopen",
        "Give a FAILED, BUDGET_EXCEEDED, or MAX_STEPS build new limits",
        "Moves the build back to READY with the limits given (they persist across resumes);\n"
        "COMPLETED builds are final. Continue with `sudarshan resume`.",
        [
            "sudarshan reopen --workspace ./builds/app --max-steps 400",
            "sudarshan reopen --workspace ./builds/app --max-cost 40 --reason \"approved more budget\"",
        ],
    )
    _workspace_argument(reopen)
    group = reopen.add_argument_group("new limits")
    group.add_argument("--max-steps", type=cli_common._positive_int, metavar="N", help="New total step limit")
    group.add_argument("--max-cost", type=cli_common._non_negative_float, metavar="USD", help="New cost ceiling (needs prices)")
    group.add_argument("--max-input-tokens", type=cli_common._non_negative_int, metavar="N", help="New input token ceiling")
    group.add_argument("--max-output-tokens", type=cli_common._non_negative_int, metavar="N", help="New output token ceiling")
    group.add_argument("--reason", metavar="TEXT", help="Why the build is reopened (recorded in the event log)")
    reopen.set_defaults(handler=cmd_reopen)

    # stop ------------------------------------------------------------------
    stop = _add_command(
        commands,
        "stop",
        "Ask a running build to pause before its next model call",
        "Writes WORKSPACE/.sudarshan/STOP (and a factory inbox stop when a factory run is active).\n"
        "The build exits with code 0 as PAUSED; `sudarshan resume` clears the request and continues.",
        ["sudarshan stop --workspace ./builds/app"],
    )
    _workspace_argument(stop, state_dir=True)
    stop.set_defaults(handler=cmd_stop)

    # status ----------------------------------------------------------------
    status = _add_command(
        commands,
        "status",
        "Show state, plan, usage, verification, and any question",
        "Includes the spend ledger (from --ledger or the build's saved ledger) and the factory view\n"
        "when a factory run exists. --json prints the raw engine state.",
        ["sudarshan status --workspace ./builds/app", "sudarshan status --workspace ./builds/app --json"],
    )
    _workspace_argument(status, state_dir=True)
    status.add_argument("--ledger", metavar="PATH", help="Spend ledger to show (default: the build's saved ledger)")
    status.add_argument("--json", action="store_true", help="Print the engine state as JSON")
    status.set_defaults(handler=cmd_status)

    # watch -----------------------------------------------------------------
    watch = _add_command(
        commands,
        "watch",
        "Follow a running build live, then show its status",
        "Prints one line per new event until the build completes, fails, pauses, or waits for\n"
        "input, then prints the status. The exit code follows the final status. Ctrl-C stops\n"
        "watching only; the build keeps running.",
        ["sudarshan watch --workspace ./builds/app", "sudarshan watch --workspace ./builds/app --timeout 10m"],
    )
    _workspace_argument(watch, state_dir=True)
    group = watch.add_argument_group("watch options")
    group.add_argument("--timeout", type=cli_common._duration, metavar="DURATION", help="Stop watching after this long")
    group.add_argument("--interval", type=cli_common._positive_float, default=0.5, metavar="SECONDS", help="Poll interval (default: 0.5)")
    group.add_argument("--no-color", action="store_true", help="Plain output")
    watch.set_defaults(handler=cmd_watch)

    # logs ------------------------------------------------------------------
    logs = _add_command(
        commands,
        "logs",
        "Print or follow the event log",
        "Prints events from WORKSPACE/.sudarshan/events.jsonl as one line each (or JSON lines).\n"
        "--follow keeps printing new events until the build completes, fails, pauses, or waits.",
        [
            "sudarshan logs --workspace ./builds/app --limit 20",
            "sudarshan logs --workspace ./builds/app --follow",
            "sudarshan logs --workspace ./builds/app --json | jq .kind",
        ],
    )
    _workspace_argument(logs, state_dir=True)
    group = logs.add_argument_group("log options")
    group.add_argument("--follow", "-f", action="store_true", help="Keep printing new events")
    group.add_argument("--limit", type=cli_common._non_negative_int, metavar="N", help="Only the last N events")
    group.add_argument("--json", action="store_true", help="JSON lines (secret-looking values redacted)")
    group.add_argument("--no-color", action="store_true", help="Plain output")
    logs.set_defaults(handler=cmd_logs)

    # budget ----------------------------------------------------------------
    budget = _add_command(
        commands,
        "budget",
        "Show the spend ledger",
        "Spent, reserved, and remaining amounts with breakdowns by run and label.",
        ["sudarshan budget --ledger ~/.config/sudarshan/ledger.json", "sudarshan budget --profile default --json"],
    )
    group = budget.add_argument_group("ledger")
    group.add_argument("--ledger", metavar="PATH", help="Spend ledger file")
    group.add_argument("--profile", metavar="NAME", help="Use the ledger named in this profile")
    budget.add_argument("--json", action="store_true", help="Print the summary as JSON")
    budget.set_defaults(handler=cmd_budget)

    # dashboard -------------------------------------------------------------
    dashboard_parser = _add_command(
        commands,
        "dashboard",
        "Serve the local web dashboard",
        "Serves status, plan, live events, budget, verification, human input, and factory phases on\n"
        "loopback with a random access token in the printed URL. Ctrl-C stops it.",
        ["sudarshan dashboard --workspace ./builds/app --open", "sudarshan dashboard --workspace ./builds/app --port 8765"],
    )
    _workspace_argument(dashboard_parser, state_dir=True)
    group = dashboard_parser.add_argument_group("server options")
    group.add_argument("--port", type=_port_or_zero, default=0, metavar="PORT", help="Port (default: 0, any free port)")
    group.add_argument("--host", default="127.0.0.1", metavar="HOST", help="Bind address (default: 127.0.0.1)")
    group.add_argument("--open", action="store_true", help="Open the page in a browser")
    group.add_argument("--ledger", metavar="PATH", help="Spend ledger for the budget panel (default: the build's)")
    group.add_argument("--allow-remote", action="store_true", help="Allow a non-loopback --host (plain HTTP; anyone with the URL controls the build)")
    dashboard_parser.set_defaults(handler=cmd_dashboard)

    # mcp -------------------------------------------------------------------
    mcp = _add_command(
        commands,
        "mcp",
        "Run the MCP server on stdio for AI clients",
        "JSON-RPC 2.0 over stdin/stdout (MCP 2025-06-18 and 2025-03-26). Every workspace must be\n"
        "inside --workspace-root. Clients may only pick loopback base URLs, URLs allowed with\n"
        "--allow-base-url, and key variables ending in _API_KEY, AWS_BEARER_TOKEN_BEDROCK, or\n"
        "names allowed with --allow-api-key-env.",
        [
            "sudarshan mcp --workspace-root ~/builds",
            "sudarshan mcp --workspace-root ~/builds --allow-base-url https://openrouter.ai/api/v1 --allow-api-key-env MY_KEY",
        ],
    )
    group = mcp.add_argument_group("server options")
    group.add_argument("--workspace-root", required=True, metavar="DIR", help="Directory that must contain every workspace")
    group.add_argument("--allow-base-url", action="append", metavar="URL", help="Remote provider base URL clients may select; repeatable")
    group.add_argument("--allow-api-key-env", action="append", type=cli_common._env_name, metavar="NAME", help="Extra key variable name clients may select; repeatable")
    group.add_argument("--log-level", default="WARNING", choices=("DEBUG", "INFO", "WARNING", "ERROR"), help="Log level on stderr (default: WARNING)")
    mcp.set_defaults(handler=cmd_mcp)

    _register_optional_commands(commands)
    parser.description = _overview(commands)
    return parser


def _profile_name_arg(text: str) -> str:
    try:
        return cli_common._check_profile_name(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _port_or_zero(text: str) -> int:
    value = cli_common._integer(text)
    if not 0 <= value < 65536:
        raise argparse.ArgumentTypeError("must be a port from 0 to 65535")
    return value


def main(argv: Optional[Sequence[str]] = None) -> int:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        try:  # model-written text must never fail to print on a narrow console encoding
            reconfigure(errors="replace")
        except (OSError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return EXIT_INTERRUPTED
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {_one_line(exc)}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
