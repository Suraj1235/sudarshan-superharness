#!/usr/bin/env python3
"""Shared command line options and wiring for Sudarshan commands (design 7.1a).

``sudarshan build``, ``resume`` and ``estimate`` and the factory commands use
these helpers, so every command takes the same provider, budget, runtime,
connector, and output flags and resolves them the same way:

* ``add_*_arguments`` add one argparse argument group each. With
  ``resume=True`` every default is ``None`` so saved settings can fill the gaps.
* ``load_profile`` and ``apply_profile`` read named, secret-free profiles
  (written by ``sudarshan init``) and fill flags the user left unset.
* ``provider_spec_from_args`` turns flags into a JSON-serializable provider
  spec; ``provider_from_spec`` turns a spec (plus an API key) back into a
  provider. The same spec is stored in ``run_config.json`` and in the factory
  config.
* ``pricing_from_args``, ``ledger_from_args``, ``notifier_from_args``, and
  ``tools_from_args`` build the budget, notification, and web-tool objects.

Secrets never appear in a spec, a profile, or a message from this module:
API keys and header values are read from environment variables (or a key
file named with ``--api-key-file``) at the moment a provider is built.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import re
import stat
import sys
import tempfile
import time
from decimal import Decimal
from typing import Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse

from engine_plugins import EngineTool
from notifier import ENV_SHORTCUTS, Notifier
from pricing import Pricing, lookup_pricing
from providers import PROVIDER_KINDS, BedrockProvider, Provider, build_provider, resolve_preset
from spend_ledger import SpendLedger


__all__ = [
    "add_budget_arguments",
    "add_connector_arguments",
    "add_output_arguments",
    "add_provider_arguments",
    "add_runtime_arguments",
    "apply_profile",
    "ledger_from_args",
    "load_profile",
    "notifier_from_args",
    "pricing_from_args",
    "provider_from_spec",
    "provider_spec_from_args",
    "resolve_api_key",
    "secret_env_names",
    "tools_from_args",
]


DEFAULT_PRESET = "openai-compatible"
PROFILES_FILE = "profiles.json"
PROFILES_SCHEMA_VERSION = 1
BEDROCK_CREDENTIAL_ENVS = (
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
)
MAX_KEY_FILE_BYTES = 64 * 1024

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}\Z")
_PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_DURATION = re.compile(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*\Z", re.IGNORECASE)
_DURATION_UNITS = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_SECRET_WORDS = re.compile(r"key|secret|token|password|passwd|credential", re.IGNORECASE)
_RESUME_NOTE = "\nOn resume, flags you leave out keep the build's saved settings; flags you give are saved."

# Provider-spec option -> argparse destination, passed to the provider as given.
_PASSTHROUGH_OPTIONS = (
    ("timeout_seconds", "provider_timeout"),
    ("api_version", "api_version"),
    ("reasoning_effort", "reasoning_effort"),
    ("service_tier", "service_tier"),
    ("transport", "transport"),
)
# Credentials must never be part of a stored spec.
_FORBIDDEN_SPEC_OPTIONS = frozenset(
    {"api_key", "extra_headers", "aws_access_key_id", "aws_secret_access_key", "aws_session_token"}
)
# Options BedrockProvider.from_environment accepts besides credentials.
_BEDROCK_ENV_OPTIONS = frozenset(
    {"transport", "reasoning_effort", "service_tier", "timeout_seconds", "max_response_bytes"}
)

# Profile keys are argparse destinations; values are the stored types.
_PROFILE_KEYS: Dict[str, type] = {
    "preset": str,
    "model": str,
    "region": str,
    "api_key_env": str,
    "base_url": str,
    "api_version": str,
    "transport": str,
    "reasoning_effort": str,
    "service_tier": str,
    "max_cost": float,
    "ledger": str,
    "input_price": float,
    "output_price": float,
    "price_cache_read": float,
    "price_cache_write": float,
    "web_search": str,
}
# Keys that belong to one provider; skipped when the command line picks another preset.
_PROVIDER_SCOPED_KEYS = frozenset(
    {
        "model",
        "region",
        "api_key_env",
        "base_url",
        "api_version",
        "transport",
        "reasoning_effort",
        "service_tier",
        "input_price",
        "output_price",
        "price_cache_read",
        "price_cache_write",
    }
)

_PRICE_KEYS = frozenset({"input_price", "output_price", "price_cache_read", "price_cache_write"})

# --notify-* destination -> Notifier.from_config key.
_NOTIFY_URL_FLAGS = (
    ("notify_webhook_env", "webhook_url_env"),
    ("notify_slack_env", "slack_webhook_env"),
    ("notify_discord_env", "discord_webhook_env"),
    ("notify_ntfy_env", "ntfy_url_env"),
)
_NOTIFY_EMAIL_FLAGS = (
    ("notify_smtp_host", "smtp_host"),
    ("notify_smtp_port", "smtp_port"),
    ("notify_smtp_username_env", "username_env"),
    ("notify_smtp_password_env", "password_env"),
    ("notify_email_from", "from"),
    ("notify_email_to", "to"),
    ("notify_smtp_starttls", "starttls"),
)


# ---------------------------------------------------------------------------
# argparse value types (messages never echo the rejected value)
# ---------------------------------------------------------------------------


def _number(text: str) -> float:
    try:
        value = float(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("must be a number") from None
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError("must be a finite number")
    return value


def _non_negative_float(text: str) -> float:
    value = _number(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be zero or more")
    return value


def _positive_float(text: str) -> float:
    value = _number(text)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be more than zero")
    return value


def _integer(text: str) -> int:
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("must be a whole number") from None


def _non_negative_int(text: str) -> int:
    value = _integer(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be zero or more")
    return value


def _positive_int(text: str) -> int:
    value = _integer(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def _port(text: str) -> int:
    value = _integer(text)
    if not 0 < value < 65536:
        raise argparse.ArgumentTypeError("must be a port from 1 to 65535")
    return value


def _duration(text: str) -> float:
    """Seconds from ``3600``, ``90s``, ``45m``, ``2h``, or ``1d``."""
    match = _DURATION.match(str(text))
    if not match:
        raise argparse.ArgumentTypeError("must be a duration such as 3600, 90m, 2h, or 1d")
    seconds = float(match.group(1)) * _DURATION_UNITS[match.group(2).lower()]
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("must be a positive duration")
    return seconds


def _env_name(text: str) -> str:
    value = str(text).strip()
    if not _ENV_NAME.match(value):
        raise argparse.ArgumentTypeError(
            "must be the NAME of an environment variable (letters, digits, underscores), never its value"
        )
    return value


def _header_spec(text: str) -> str:
    name, separator, env = str(text).partition("=")
    name, env = name.strip(), env.strip()
    if not separator or not _HEADER_NAME.match(name) or not _ENV_NAME.match(env):
        raise argparse.ArgumentTypeError(
            "use NAME=ENV_VAR, where ENV_VAR names the environment variable that holds the header value"
        )
    return f"{name}={env}"


def _flag(group, option: str, *, resume: bool, help: str) -> None:
    """A boolean flag; on resume it also gets a ``--no-...`` form to turn a saved value off."""
    if resume:
        group.add_argument(option, action=argparse.BooleanOptionalAction, default=None, help=help)
    else:
        group.add_argument(option, action="store_true", default=None, help=help)


# ---------------------------------------------------------------------------
# Argument groups
# ---------------------------------------------------------------------------


def add_provider_arguments(parser, *, resume: bool = False) -> None:
    """Add the "provider options" group: profile, preset or kind, model, endpoint, and keys.

    ``--model`` is only added when ``resume`` is false (a resumed build keeps
    the model recorded in its state). Provider keys are read from the
    environment variable named by ``--api-key-env`` (default: the preset's
    variable) or from ``--api-key-file``; they are never stored.
    """
    group = parser.add_argument_group(
        "provider options",
        "Pick a provider with --preset (see `sudarshan providers`) or --provider.\n"
        "Keys come from environment variables or --api-key-file and are never stored."
        + _RESUME_NOTE * resume,
    )
    group.add_argument(
        "--profile",
        metavar="NAME",
        help="Fill unset flags from a saved profile (create one with `sudarshan init`)",
    )
    select = group.add_mutually_exclusive_group()
    select.add_argument(
        "--preset",
        metavar="NAME",
        help="Provider preset such as bedrock, openai, openrouter, anthropic, or ollama",
    )
    select.add_argument(
        "--provider",
        choices=PROVIDER_KINDS,
        help="Generic provider kind (default: openai-compatible)",
    )
    if not resume:
        group.add_argument(
            "--model",
            metavar="ID",
            help="Model identifier, e.g. global.moonshotai.kimi-k3.1 (required unless the profile sets it)",
        )
    group.add_argument(
        "--base-url",
        metavar="URL",
        help="Provider API base URL; for Bedrock, the runtime endpoint root. "
        "SUDARSHAN_BASE_URL applies to --provider openai-compatible only",
    )
    group.add_argument(
        "--api-key-env",
        type=_env_name,
        metavar="NAME",
        help="Environment variable that holds the API key (default: the preset's variable)",
    )
    group.add_argument(
        "--api-key-file",
        metavar="PATH",
        help="Read the API key from this file instead (read once; never stored or printed)",
    )
    group.add_argument(
        "--region",
        metavar="REGION",
        help="AWS region for Bedrock (default: AWS_REGION, then AWS_DEFAULT_REGION)",
    )
    group.add_argument(
        "--transport",
        choices=("chat", "converse"),
        help="Bedrock API: chat (OpenAI-compatible, the default) or converse",
    )
    group.add_argument(
        "--reasoning-effort",
        metavar="LEVEL",
        help="Reasoning effort sent to the model, e.g. low, medium, high, max",
    )
    group.add_argument(
        "--service-tier",
        metavar="TIER",
        help="Service tier, e.g. default, flex, priority (Bedrock prices follow the tier)",
    )
    group.add_argument(
        "--api-version",
        metavar="VERSION",
        help="api-version query value for OpenAI-compatible endpoints such as Azure AI Foundry",
    )
    _flag(
        group,
        "--json-response",
        resume=resume,
        help="Ask OpenAI-compatible endpoints for one JSON object (response_format json_object)",
    )
    group.add_argument(
        "--header",
        action="append",
        type=_header_spec,
        metavar="NAME=ENV_VAR",
        help="Extra request header whose value is read from environment variable ENV_VAR; repeatable"
        + (" (replaces the saved headers)" if resume else ""),
    )
    group.add_argument(
        "--provider-command-json",
        metavar="JSON",
        help='Command provider bridge as a JSON argument array, e.g. \'["python","bridge.py"]\'',
    )
    group.add_argument(
        "--provider-command-cwd",
        metavar="DIR",
        help="Working directory for the command provider bridge",
    )
    group.add_argument(
        "--provider-timeout",
        type=_positive_float,
        metavar="SECONDS",
        help="Per-request timeout (default: 120; Bedrock 300)",
    )


def add_budget_arguments(parser, *, resume: bool = False) -> None:
    """Add the "budget and pricing options" group.

    Prices are USD per million tokens. When no price is given, known models
    are priced from ``pricing.lookup_pricing``. ``--ledger`` names the
    account-level spend ledger shared by every run; ``--ledger-cap`` is stored
    in it on first use and only replaced with ``--raise-ledger-cap``.
    """
    group = parser.add_argument_group(
        "budget and pricing options",
        "Prices are USD per 1M tokens. Known models (Bedrock Kimi) are priced automatically;\n"
        "--max-cost and --ledger need prices." + _RESUME_NOTE * resume,
    )
    group.add_argument(
        "--max-cost",
        type=_non_negative_float,
        metavar="USD",
        help="Stop this build before its recorded cost passes USD",
    )
    group.add_argument("--max-input-tokens", type=_non_negative_int, metavar="N", help="Input token ceiling")
    group.add_argument("--max-output-tokens", type=_non_negative_int, metavar="N", help="Output token ceiling")
    group.add_argument(
        "--max-output-per-call",
        type=_positive_int,
        default=None if resume else 8192,
        metavar="N",
        help="Maximum output tokens requested per model call (default: 8192)",
    )
    group.add_argument("--input-price", type=_non_negative_float, metavar="USD", help="Input price per 1M tokens")
    group.add_argument("--output-price", type=_non_negative_float, metavar="USD", help="Output price per 1M tokens")
    group.add_argument(
        "--price-cache-read",
        type=_non_negative_float,
        metavar="USD",
        help="Cached-input price per 1M tokens (default: the input price)",
    )
    group.add_argument(
        "--price-cache-write",
        type=_non_negative_float,
        metavar="USD",
        help="Cache-write price per 1M tokens (default: the input price)",
    )
    group.add_argument(
        "--ledger",
        metavar="PATH",
        help="Spend ledger file shared by every run and role; keep it outside the workspace",
    )
    group.add_argument(
        "--ledger-cap",
        type=_non_negative_float,
        metavar="USD",
        help="Account-level cap stored in the ledger on first use",
    )
    group.add_argument(
        "--raise-ledger-cap",
        action="store_true",
        default=None,
        help="Allow --ledger-cap to replace a different cap already stored in the ledger",
    )
    group.add_argument(
        "--ledger-label",
        metavar="TEXT",
        help="Label for this run's ledger entries (default: the workspace folder name)",
    )


def add_runtime_arguments(parser, *, resume: bool = False) -> None:
    """Add the "runtime options" group: consent, limits, verification, retries, and command isolation."""

    def default(value: object) -> object:
        return None if resume else value

    group = parser.add_argument_group(
        "runtime options",
        "Model-requested commands run with your user privileges; path confinement is not an OS sandbox."
        + _RESUME_NOTE * resume,
    )
    group.add_argument(
        "--allow-host-commands",
        action="store_true",
        default=None,
        help="Acknowledge that model-requested commands run on this host (required)",
    )
    group.add_argument(
        "--max-steps",
        type=_positive_int,
        default=default(200),
        metavar="N",
        help="Total model steps allowed (default: 200)",
    )
    group.add_argument(
        "--max-new-steps",
        type=_non_negative_int,
        metavar="N",
        help="Stop this invocation after N more steps; resume continues",
    )
    group.add_argument(
        "--max-runtime",
        type=_duration,
        metavar="DURATION",
        help="Pause after this much wall time, e.g. 3600, 90m, 2h; resume continues",
    )
    group.add_argument(
        "--verify-command-json",
        action="append",
        default=None,
        metavar="JSON",
        help="Required verification command as a JSON argument array; repeatable"
        + (" (fixed when the build starts)" if resume else ""),
    )
    group.add_argument(
        "--command-timeout",
        type=_positive_float,
        default=default(300.0),
        metavar="SECONDS",
        help="Timeout for one model command (default: 300)",
    )
    group.add_argument(
        "--command-user",
        metavar="USER",
        help="Run model commands as this user (POSIX, with Sudarshan running as root)",
    )
    group.add_argument(
        "--pass-env",
        action="append",
        type=_env_name,
        metavar="NAME",
        help="Pass this environment variable to model commands; repeatable (provider keys are never passed)",
    )
    _flag(
        group,
        "--legacy-projection",
        resume=resume,
        help="Also mirror state into the legacy enterprise_state/ files (off by default)",
    )
    group.add_argument(
        "--retry-initial",
        type=_non_negative_float,
        default=default(5.0),
        metavar="SECONDS",
        help="First retry delay after a transient provider error (default: 5)",
    )
    group.add_argument(
        "--retry-max",
        type=_non_negative_float,
        default=default(300.0),
        metavar="SECONDS",
        help="Longest retry delay (default: 300)",
    )
    group.add_argument(
        "--max-retries",
        type=_integer,
        default=default(-1),
        metavar="N",
        help="Transient retries before failing; -1 keeps retrying within the retry window (default: -1)",
    )
    group.add_argument(
        "--retry-window-seconds",
        type=_positive_float,
        default=default(21_600.0),
        metavar="SECONDS",
        help="Longest time to keep retrying one call (default: 21600, six hours)",
    )
    _flag(group, "--retry-forever", resume=resume, help="Keep retrying transient provider failures until interrupted")


def add_connector_arguments(parser, *, resume: bool = False) -> None:
    """Add the "connector options" group: web research tools and notifications.

    The ``--notify-*`` flags map to ``Notifier.from_config`` keys; webhook
    URLs and SMTP credentials are named by environment variable, never given
    inline. ``SUDARSHAN_NOTIFY_*`` variables are honored as well.
    """
    group = parser.add_argument_group(
        "connector options",
        "Web research tools for the model, and notifications. Notification URLs and credentials\n"
        "come from environment variables named below or SUDARSHAN_NOTIFY_WEBHOOK_URL,\n"
        "SUDARSHAN_NOTIFY_SLACK_WEBHOOK, SUDARSHAN_NOTIFY_DISCORD_WEBHOOK, and SUDARSHAN_NOTIFY_NTFY_URL."
        + _RESUME_NOTE * resume,
    )
    group.add_argument(
        "--web-search",
        metavar="URL",
        help="SearXNG base URL; gives the model a search_web action",
    )
    _flag(
        group,
        "--web-fetch",
        resume=resume,
        help="Give the model a fetch_url action for public web pages (robots.txt respected)",
    )
    group.add_argument("--notify-webhook-env", type=_env_name, metavar="NAME", help="Env var holding a JSON webhook URL")
    group.add_argument("--notify-slack-env", type=_env_name, metavar="NAME", help="Env var holding a Slack incoming webhook URL")
    group.add_argument("--notify-discord-env", type=_env_name, metavar="NAME", help="Env var holding a Discord webhook URL")
    group.add_argument("--notify-ntfy-env", type=_env_name, metavar="NAME", help="Env var holding an ntfy topic URL")
    group.add_argument("--notify-email-to", action="append", metavar="ADDRESS", help="Email recipient; repeatable")
    group.add_argument("--notify-email-from", metavar="ADDRESS", help="Email sender address")
    group.add_argument("--notify-smtp-host", metavar="HOST", help="SMTP server for email notifications")
    group.add_argument("--notify-smtp-port", type=_port, metavar="PORT", help="SMTP port (default: 587)")
    group.add_argument("--notify-smtp-username-env", type=_env_name, metavar="NAME", help="Env var holding the SMTP user name")
    group.add_argument("--notify-smtp-password-env", type=_env_name, metavar="NAME", help="Env var holding the SMTP password")
    group.add_argument(
        "--notify-smtp-starttls",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Use STARTTLS (default: on; it may be off only for a loopback SMTP server)",
    )
    group.add_argument(
        "--notify-events",
        metavar="LIST",
        help="Comma-separated triggers (default: WAITING_HUMAN, FAILED, BUDGET_EXCEEDED, MAX_STEPS, "
        "COMPLETED, budget_warning, and factory signals)",
    )
    group.add_argument(
        "--notify-summary-interval",
        type=_duration,
        metavar="DURATION",
        help="Also send a progress summary this often, e.g. 1h",
    )


def add_output_arguments(parser) -> None:
    """Add the "output options" group: JSON result, progress lines, color, and inline questions."""
    group = parser.add_argument_group("output options")
    group.add_argument("--json", action="store_true", help="Print the final engine state as JSON on stdout")
    mode = group.add_mutually_exclusive_group()
    mode.add_argument(
        "--progress",
        action="store_true",
        help="Print one line per event on stderr even when stderr is not a terminal",
    )
    mode.add_argument("--quiet", action="store_true", help="Print no progress lines")
    group.add_argument("--no-color", action="store_true", help="Plain progress lines (NO_COLOR is honored too)")
    group.add_argument(
        "--no-input",
        action="store_true",
        help="Never ask the build's questions inline; exit with code 4 instead",
    )


# ---------------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------------


def _config_dir() -> str:
    """Directory that holds ``profiles.json`` (design 7.1a)."""
    explicit = os.environ.get("SUDARSHAN_CONFIG_DIR", "").strip()
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return os.path.join(os.path.abspath(os.path.expanduser(xdg)), "sudarshan")
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            return os.path.join(appdata, "sudarshan")
    return os.path.join(os.path.expanduser("~"), ".config", "sudarshan")


def _profiles_path() -> str:
    return os.path.join(_config_dir(), PROFILES_FILE)


def _check_profile_name(name: object) -> str:
    text = name.strip() if isinstance(name, str) else ""
    if not _PROFILE_NAME.match(text):
        raise ValueError("profile names use letters, digits, '.', '_' or '-' (at most 64 characters)")
    return text


def _validate_profile(name: str, data: object) -> Dict[str, object]:
    """Return a cleaned copy of one profile or raise ValueError naming the problem."""
    if not isinstance(data, dict):
        raise ValueError(f"profile {name!r} must be a JSON object")
    cleaned: Dict[str, object] = {}
    for key, value in data.items():
        if key not in _PROFILE_KEYS:
            if isinstance(key, str) and _SECRET_WORDS.search(key):
                raise ValueError(
                    f"profile {name!r} has a {key!r} entry; profiles must not hold secrets. "
                    "Keep the key in an environment variable and set api_key_env to its name"
                )
            raise ValueError(
                f"profile {name!r} has unknown key {key!r}; allowed keys: {', '.join(sorted(_PROFILE_KEYS))}"
            )
        if value is None:
            continue
        if _PROFILE_KEYS[key] is float:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError(f"profile {name!r}: {key} must be a non-negative number")
            cleaned[key] = float(value)
        else:
            if not isinstance(value, str) or not value.strip() or len(value) > 4096:
                raise ValueError(f"profile {name!r}: {key} must be non-empty text")
            cleaned[key] = value.strip()
    if "preset" in cleaned:
        resolve_preset(str(cleaned["preset"]))
    if "api_key_env" in cleaned and not _ENV_NAME.match(str(cleaned["api_key_env"])):
        raise ValueError(f"profile {name!r}: api_key_env must be an environment variable name")
    return cleaned


def _read_profiles(path: Optional[str] = None) -> Dict[str, Dict[str, object]]:
    """All profiles in the profiles file; ``{}`` when the file does not exist."""
    path = path or _profiles_path()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"cannot read profiles file {path}: {exc}") from None
    if not isinstance(data, dict) or data.get("schema_version") != PROFILES_SCHEMA_VERSION:
        raise ValueError(f"unsupported profiles file {path}; expected schema_version {PROFILES_SCHEMA_VERSION}")
    profiles = data.get("profiles")
    if not isinstance(profiles, dict):
        raise ValueError(f"profiles file {path} has no 'profiles' object")
    return {
        _check_profile_name(name): _validate_profile(str(name), profile) for name, profile in profiles.items()
    }


def _write_json_atomic(path: str, data: object, *, mode: Optional[int] = None) -> None:
    """Write pretty JSON through a temp file in the same directory, then replace."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=directory, prefix=f".{os.path.basename(path)}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None and os.name != "nt":
            os.chmod(temp_name, mode)
        for attempt in range(50):
            try:
                os.replace(temp_name, path)
                break
            except PermissionError:  # Windows: a reader holds the file open
                if attempt == 49:
                    raise
                time.sleep(0.02)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _save_profile(name: str, profile: Mapping[str, object], path: Optional[str] = None) -> str:
    """Validate and store one profile (used by ``sudarshan init``); returns the file path."""
    path = path or _profiles_path()
    name = _check_profile_name(name)
    cleaned = _validate_profile(name, dict(profile))
    profiles = _read_profiles(path)
    profiles[name] = cleaned
    _write_json_atomic(
        path,
        {"schema_version": PROFILES_SCHEMA_VERSION, "profiles": dict(sorted(profiles.items()))},
        mode=0o600,
    )
    return path


def load_profile(name: Optional[str]) -> Dict[str, object]:
    """Return the profile called ``name`` from the profiles file, or ``{}`` when ``name`` is None.

    The file is ``$SUDARSHAN_CONFIG_DIR/profiles.json``, else
    ``$XDG_CONFIG_HOME/sudarshan/profiles.json``, else
    ``~/.config/sudarshan/profiles.json`` (``%APPDATA%\\sudarshan\\`` on
    Windows). Raises ValueError when the profile or the file is missing or
    invalid, or when a profile holds something that looks like a secret.
    """
    if name is None:
        return {}
    name = _check_profile_name(name)
    path = _profiles_path()
    profiles = _read_profiles(path)
    if name not in profiles:
        if not profiles:
            raise ValueError(f"no profiles found at {path}; create one with: sudarshan init --name {name}")
        raise ValueError(f"profile {name!r} not found in {path}; available: {', '.join(sorted(profiles))}")
    return dict(profiles[name])


def apply_profile(args: argparse.Namespace, profile: Mapping[str, object]) -> None:
    """Copy profile values onto ``args`` attributes that exist and are still None.

    Flags given on the command line always win. When the command line selects
    a different preset (``--preset`` or ``--provider``) than the profile, the
    profile's provider-specific values (model, region, key variable, base
    URL, effort, tier, transport, prices) are skipped so they cannot leak into
    another provider; budget, ledger, and web settings still apply. A
    different ``--model`` likewise skips the profile's prices.
    """
    if not profile:
        return
    selected = getattr(args, "preset", None) or getattr(args, "provider", None)
    profile_preset = profile.get("preset")
    switched = (
        selected is not None
        and profile_preset is not None
        and resolve_preset(str(selected)).name != resolve_preset(str(profile_preset)).name
    )
    model = _text(getattr(args, "model", None))
    other_model = model is not None and profile.get("model") is not None and model != profile.get("model")
    for key, value in profile.items():
        if value is None:
            continue
        if key == "preset":
            if selected is None and hasattr(args, "preset"):
                args.preset = value
            continue
        if switched and key in _PROVIDER_SCOPED_KEYS:
            continue
        if other_model and key in _PRICE_KEYS:  # the profile's prices belong to its model
            continue
        if hasattr(args, key) and getattr(args, key) is None:
            setattr(args, key, value)


# ---------------------------------------------------------------------------
# Provider spec
# ---------------------------------------------------------------------------


def _text(value: object) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _selected_preset(args: argparse.Namespace) -> str:
    preset = _text(getattr(args, "preset", None))
    kind = _text(getattr(args, "provider", None))
    if preset and kind and resolve_preset(preset).name != resolve_preset(kind).name:
        raise ValueError("pass either --preset or --provider, not both")
    return preset or kind or DEFAULT_PRESET


def _parse_argv_json(raw: str, flag: str) -> List[str]:
    try:
        command = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{flag} must be a JSON argument array: {exc.msg}") from None
    if not isinstance(command, list) or not command or any(
        not isinstance(part, str) or not part or "\x00" in part for part in command
    ):
        raise ValueError(f'{flag} must be a non-empty JSON array of strings, e.g. ["python","bridge.py"]')
    return list(command)


def _parse_headers(values: Optional[Sequence[str]]) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for raw in values or ():
        try:
            spec = _header_spec(raw)
        except argparse.ArgumentTypeError as exc:
            raise ValueError(f"--header: {exc}") from None
        name, _, env = spec.partition("=")
        if name.lower() in {key.lower() for key in headers}:
            raise ValueError(f"--header {name} is given more than once")
        headers[name] = env
    return headers


def provider_spec_from_args(args: argparse.Namespace, model: str) -> Dict[str, object]:
    """Build the secret-free, JSON-serializable provider spec for ``model``.

    Keys: ``kind`` (preset or kind name), ``model``, ``api_key_env``,
    ``base_url``, ``region``, and ``options`` (``timeout_seconds``,
    ``api_version``, ``json_response``, ``reasoning_effort``,
    ``service_tier``, ``transport``, ``extra_header_envs``, ``command``,
    ``cwd``). Only options that were given are stored; preset defaults stay
    implied by ``kind``. ``base_url`` holds the effective URL for HTTP
    presets (``SUDARSHAN_BASE_URL`` is used for the generic
    openai-compatible kind only) and the endpoint override for Bedrock, whose
    region comes from ``--region``, then ``AWS_REGION``, then
    ``AWS_DEFAULT_REGION``. Attributes missing from ``args`` count as unset.
    """
    preset = resolve_preset(_selected_preset(args))
    kind = preset.kind
    model_text = model.strip() if isinstance(model, str) else ""
    if not model_text:
        raise ValueError("a model is required: pass --model ID (or set model in the profile)")
    explicit_key_env = _text(getattr(args, "api_key_env", None))
    if explicit_key_env is not None and not _ENV_NAME.match(explicit_key_env):
        raise ValueError("--api-key-env must be the NAME of the environment variable that holds the key")
    base_url = _text(getattr(args, "base_url", None))
    region = _text(getattr(args, "region", None))
    command_json = _text(getattr(args, "provider_command_json", None))
    options: Dict[str, object] = {}
    api_key_env: Optional[str]
    if kind == "command":
        if explicit_key_env or _text(getattr(args, "api_key_file", None)):
            raise ValueError("the command provider takes no API key; remove --api-key-env and --api-key-file")
        if base_url:
            raise ValueError("the command provider takes no --base-url")
        if region:
            raise ValueError("--region applies only to Bedrock presets")
        if not command_json:
            raise ValueError(
                'the command provider needs --provider-command-json, for example \'["python","bridge.py"]\''
            )
        options["command"] = _parse_argv_json(command_json, "--provider-command-json")
        cwd = _text(getattr(args, "provider_command_cwd", None))
        if cwd:
            options["cwd"] = os.path.abspath(os.path.expanduser(cwd))
        api_key_env = None
    else:
        if command_json:
            raise ValueError("--provider-command-json needs --provider command")
        api_key_env = explicit_key_env or preset.api_key_env
        if kind == "bedrock":
            region = (
                region
                or _text(os.environ.get("AWS_REGION"))
                or _text(os.environ.get("AWS_DEFAULT_REGION"))
            )
        else:
            if region:
                raise ValueError("--region applies only to Bedrock presets (bedrock, bedrock-converse)")
            if base_url is None and preset.name == DEFAULT_PRESET:
                base_url = _text(os.environ.get("SUDARSHAN_BASE_URL"))
            base_url = base_url or preset.base_url
            if not base_url:
                raise ValueError(f"preset {preset.name!r} needs --base-url ({preset.description})")
    for option, attribute in _PASSTHROUGH_OPTIONS:
        value = getattr(args, attribute, None)
        if isinstance(value, str):
            value = _text(value)
        if value is not None:
            options[option] = value
    if getattr(args, "json_response", None):
        options["json_response"] = True
    headers = _parse_headers(getattr(args, "header", None))
    if headers:
        options["extra_header_envs"] = headers
    return {
        "kind": preset.name,
        "model": model_text,
        "api_key_env": api_key_env,
        "base_url": base_url,
        "region": region,
        "options": options,
    }


def _checked_spec(spec: Mapping[str, object]) -> Dict[str, object]:
    if not isinstance(spec, Mapping):
        raise ValueError("provider spec must be an object")
    kind = spec.get("kind")
    model = spec.get("model")
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError("provider spec needs a kind")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("provider spec needs a model")
    for key in ("api_key_env", "base_url", "region"):
        if spec.get(key) is not None and not isinstance(spec.get(key), str):
            raise ValueError(f"provider spec {key} must be text")
    options = spec.get("options") or {}
    if not isinstance(options, Mapping):
        raise ValueError("provider spec options must be an object")
    forbidden = sorted(set(options) & _FORBIDDEN_SPEC_OPTIONS)
    if forbidden:
        raise ValueError(f"provider spec must not contain credentials ({', '.join(forbidden)})")
    return {
        "kind": resolve_preset(kind).name,
        "model": model.strip(),
        "api_key_env": spec.get("api_key_env"),
        "base_url": spec.get("base_url"),
        "region": spec.get("region"),
        "options": dict(options),
    }


def _is_loopback_url(url: Optional[str]) -> bool:
    try:
        host = urlparse(url or "").hostname
    except ValueError:
        return False
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _key_hint(spec: Mapping[str, object]) -> str:
    name = spec.get("api_key_env")
    if name:
        return f"set environment variable {name} or pass --api-key-file PATH"
    return "pass --api-key-env NAME or --api-key-file PATH"


def provider_from_spec(spec: Dict[str, object], *, api_key: Optional[str] = None) -> Provider:
    """Build a provider from a spec made by ``provider_spec_from_args``.

    ``extra_header_envs`` values are read from the environment now. Bedrock
    without ``api_key`` uses ``BedrockProvider.from_environment``
    (``AWS_BEARER_TOKEN_BEDROCK``, else SigV4 from ``AWS_ACCESS_KEY_ID``,
    ``AWS_SECRET_ACCESS_KEY``, and optional ``AWS_SESSION_TOKEN``). Raises
    ValueError with an actionable message when a key, region, or header
    variable is missing; the message never contains a secret.
    """
    checked = _checked_spec(spec)
    preset = resolve_preset(str(checked["kind"]))
    options = dict(checked["options"])  # type: ignore[arg-type]
    header_envs = options.pop("extra_header_envs", None)
    if header_envs:
        if not isinstance(header_envs, Mapping):
            raise ValueError("provider spec extra_header_envs must map header names to variable names")
        headers: Dict[str, str] = {}
        for name, env in header_envs.items():
            value = os.environ.get(str(env), "").strip()
            if not value:
                raise ValueError(f"header {name} reads environment variable {env}, which is not set")
            headers[str(name)] = value
        options["extra_headers"] = headers
    model = str(checked["model"])
    base_url = checked.get("base_url")
    if preset.kind == "command":
        return build_provider(preset.name, model=model, **options)
    if preset.kind == "bedrock":
        region = checked.get("region")
        if not region:
            raise ValueError("Bedrock needs a region: pass --region, set AWS_REGION, or add region to the profile")
        if api_key:
            return build_provider(
                preset.name, model=model, api_key=api_key, base_url=base_url, region=str(region), **options
            )
        unsupported = sorted(set(options) - _BEDROCK_ENV_OPTIONS)
        if unsupported:
            raise ValueError(
                f"provider {preset.name!r} (bedrock) does not support option(s): {', '.join(unsupported)}"
            )
        transport = options.pop("transport", None) or preset.defaults.get("transport", "chat")
        endpoint = str(base_url).replace("{region}", str(region)) if base_url else None
        try:
            return BedrockProvider.from_environment(
                model, region=str(region), transport=str(transport), endpoint_url=endpoint, **options
            )
        except ValueError as exc:
            if "needs an API key" in str(exc):
                name = checked.get("api_key_env") or "AWS_BEARER_TOKEN_BEDROCK"
                raise ValueError(
                    f"Bedrock credentials are missing: set {name} (a Bedrock API key), pass --api-key-file PATH, "
                    "or set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY"
                ) from None
            raise
    if not api_key:
        needs_key = preset.kind in ("anthropic", "gemini") or (
            checked.get("api_key_env") is not None and not _is_loopback_url(str(base_url or preset.base_url or ""))
        )
        if needs_key:
            raise ValueError(f"provider API key is missing; {_key_hint(checked)}")
    return build_provider(preset.name, model=model, api_key=api_key, base_url=base_url, **options)


def _read_key_file(path: str) -> str:
    resolved = os.path.abspath(os.path.expanduser(path))
    try:
        info = os.stat(resolved)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"API key file is not a regular file: {resolved}")
        if info.st_size > MAX_KEY_FILE_BYTES:
            raise ValueError(f"API key file is larger than {MAX_KEY_FILE_BYTES} bytes: {resolved}")
        with open(resolved, "r", encoding="utf-8") as handle:
            value = handle.read(MAX_KEY_FILE_BYTES + 1).strip()
    except FileNotFoundError:
        raise ValueError(f"API key file not found: {resolved}") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"cannot read API key file {resolved}: {type(exc).__name__}") from None
    if not value:
        raise ValueError(f"API key file is empty: {resolved}")
    if os.name == "posix" and info.st_mode & 0o077:
        print(
            f"WARNING: API key file {resolved} is readable by other users; restrict it with chmod 600",
            file=sys.stderr,
        )
    return value


def resolve_api_key(args: argparse.Namespace, spec: Dict[str, object]) -> Optional[str]:
    """Return the API key for ``spec``: the ``--api-key-file`` contents, else ``$api_key_env``.

    The file is read once and stripped. Returns None when no key is
    configured or the variable is unset (Bedrock then falls back to SigV4).
    The key is never stored or printed.
    """
    kind = resolve_preset(str(spec.get("kind") or DEFAULT_PRESET)).kind
    path = _text(getattr(args, "api_key_file", None))
    if kind == "command":
        if path:
            raise ValueError("the command provider takes no API key; remove --api-key-file")
        return None
    if path:
        return _read_key_file(path)
    name = spec.get("api_key_env")
    if not name:
        return None
    value = os.environ.get(str(name), "").strip()
    return value or None


def secret_env_names(spec: Dict[str, object]) -> Tuple[str, ...]:
    """Environment variables that hold provider credentials for ``spec``.

    The configured key variable, the preset's default key variable, the
    Bedrock credential variables, and every header variable. The engine never
    passes these to model commands, even when ``--pass-env`` lists them.
    """
    names: List[str] = []

    def add(name: object) -> None:
        if isinstance(name, str) and name and name not in names:
            names.append(name)

    add(spec.get("api_key_env"))
    kind = None
    try:
        preset = resolve_preset(str(spec.get("kind") or DEFAULT_PRESET))
        kind = preset.kind
        add(preset.api_key_env)
    except ValueError:
        pass
    if kind == "bedrock":
        for name in BEDROCK_CREDENTIAL_ENVS:
            add(name)
    options = spec.get("options")
    headers = options.get("extra_header_envs") if isinstance(options, Mapping) else None
    if isinstance(headers, Mapping):
        for env in headers.values():
            add(env)
    return tuple(names)


# ---------------------------------------------------------------------------
# Pricing, ledger, notifications, tools
# ---------------------------------------------------------------------------


def pricing_from_args(args: argparse.Namespace, spec: Dict[str, object]) -> Optional[Pricing]:
    """Explicit ``--input-price``/``--output-price`` (plus cache prices), else the built-in price.

    Explicit prices apply when either of them is above zero; otherwise
    ``lookup_pricing(kind, model, service_tier)`` is used, and None means the
    model has no known price. Cache prices without an input or output price
    are rejected because they would be silently ignored.
    """
    input_price = getattr(args, "input_price", None)
    output_price = getattr(args, "output_price", None)
    cache_read = getattr(args, "price_cache_read", None)
    cache_write = getattr(args, "price_cache_write", None)
    if (input_price or 0) > 0 or (output_price or 0) > 0:
        return Pricing(
            input_per_million=Decimal(str(input_price or 0)),
            output_per_million=Decimal(str(output_price or 0)),
            cache_read_per_million=None if cache_read is None else Decimal(str(cache_read)),
            cache_write_per_million=None if cache_write is None else Decimal(str(cache_write)),
        )
    if cache_read is not None or cache_write is not None:
        raise ValueError("--price-cache-read and --price-cache-write need --input-price or --output-price")
    options = spec.get("options") if isinstance(spec.get("options"), Mapping) else {}
    tier = options.get("service_tier") if isinstance(options, Mapping) else None
    return lookup_pricing(str(spec.get("kind") or ""), str(spec.get("model") or ""), tier)  # type: ignore[arg-type]


def ledger_from_args(args: argparse.Namespace) -> Optional[SpendLedger]:
    """Open (creating on first use) the ``--ledger`` file with ``--ledger-cap``; None without ``--ledger``.

    The cap is stored in the ledger the first time; a different cap later
    raises ValueError unless ``--raise-ledger-cap`` is given. The engine opens
    the same file with ``cap_usd=None`` and so always uses the stored cap.
    """
    path = _text(getattr(args, "ledger", None))
    cap = getattr(args, "ledger_cap", None)
    if not path:
        if cap is not None:
            raise ValueError("--ledger-cap needs --ledger PATH")
        return None
    resolved = os.path.abspath(os.path.expanduser(path))
    try:
        return SpendLedger(
            resolved,
            None if cap is None else Decimal(str(cap)),
            raise_cap=bool(getattr(args, "raise_ledger_cap", None)),
        )
    except ValueError as exc:
        if "without raise_cap" in str(exc):
            raise ValueError(f"{exc} (ledger {resolved}); pass --raise-ledger-cap to change it") from None
        raise


def _notify_config(args: argparse.Namespace) -> Dict[str, object]:
    """The secret-free ``Notifier.from_config`` dict for the ``--notify-*`` flags (no workspace)."""
    config: Dict[str, object] = {}
    for attribute, key in _NOTIFY_URL_FLAGS:
        value = _text(getattr(args, attribute, None))
        if value:
            config[key] = value
    email: Dict[str, object] = {}
    for attribute, key in _NOTIFY_EMAIL_FLAGS:
        value = getattr(args, attribute, None)
        if value is None or value == [] or value == "":
            continue
        email[key] = [str(item).strip() for item in value] if key == "to" else value
    if email:
        config["email"] = email
    events = _text(getattr(args, "notify_events", None))
    if events:
        config["events"] = [item.strip() for item in events.split(",") if item.strip()]
    interval = getattr(args, "notify_summary_interval", None)
    if interval:
        config["summary_interval_seconds"] = float(interval)
    return config


def _notify_env_names(config: Mapping[str, object]) -> Tuple[str, ...]:
    """Variables that hold notification URLs or credentials (hidden from model commands)."""
    names: List[str] = list(ENV_SHORTCUTS.values())
    for _attribute, key in _NOTIFY_URL_FLAGS:
        value = config.get(key)
        if isinstance(value, str) and value not in names:
            names.append(value)
    email = config.get("email")
    if isinstance(email, Mapping):
        for key in ("username_env", "password_env"):
            value = email.get(key)
            if isinstance(value, str) and value not in names:
                names.append(value)
    return tuple(names)


def notifier_from_args(args: argparse.Namespace, workspace: str) -> Optional[Notifier]:
    """Build the run notifier from ``--notify-*`` flags and ``SUDARSHAN_NOTIFY_*`` variables.

    ``Notifier.from_config`` is always called, so the environment shortcuts
    work without flags. Returns None when no sink is configured; raises
    ValueError for invalid or incomplete settings (report it before the run).
    """
    config = _notify_config(args)
    config["workspace"] = os.path.abspath(workspace)
    notifier = Notifier.from_config(config)
    return notifier if notifier.sink_names else None


def tools_from_args(args: argparse.Namespace) -> Dict[str, EngineTool]:
    """Engine plug-in tools for ``--web-search URL`` and ``--web-fetch``; ``{}`` when neither is set."""
    url = _text(getattr(args, "web_search", None))
    fetch = bool(getattr(args, "web_fetch", None))
    if not url and not fetch:
        return {}
    from web_tools import build_web_tools

    try:
        return build_web_tools(url, enable_fetch=fetch)
    except ValueError as exc:
        raise ValueError(f"--web-search: {exc}") from None
