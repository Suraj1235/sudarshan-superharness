#!/usr/bin/env python3
"""Terminal surfaces for Sudarshan builds: event lines, follow mode, status views.

Engine state, events, ledgers, and factory files are treated as untrusted
input. Every string is stripped of terminal control sequences and
secret-looking values before it is printed, and file contents or full
command output are never printed.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import sys
import time
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union


STATE_FILE = "engine_state.json"
EVENTS_FILE = "events.jsonl"
FACTORY_STATE_FILE = "controller_state.json"
DEFAULT_STATE_DIR = ".sudarshan"
FACTORY_DIR = "factory"

TERMINAL_STATUSES = frozenset({"COMPLETED", "FAILED", "BUDGET_EXCEEDED", "MAX_STEPS", "HALTED"})
WAITING_STATUSES = frozenset({"WAITING_HUMAN", "PAUSED"})
FOLLOW_STOP_STATUSES = TERMINAL_STATUSES | WAITING_STATUSES

FACTORY_PHASES = (
    "phase_0_research",
    "phase_1_contract",
    "phase_2_execution",
    "phase_3_cicd",
    "phase_4_integration",
    "phase_5_delivery",
)

LABEL_WIDTH = 11
TARGET_PAD = 24
DEFAULT_ERROR_CHARS = 160
DEFAULT_TARGET_CHARS = 60
MAX_LINE_BYTES = 16 * 1024 * 1024
READ_CHUNK_BYTES = 1024 * 1024

PathLike = Union[str, "os.PathLike[str]"]


# ---------------------------------------------------------------------------
# Sanitizing untrusted text
# ---------------------------------------------------------------------------

_ESCAPE_SEQUENCE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"  # CSI (7-bit and 8-bit)
    r"|(?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c|\Z)"  # OSC strings
    r"|(?:\x1b[PX^_]|[\x90\x98\x9e\x9f]).*?(?:\x1b\\|\x9c|\Z)"  # DCS, SOS, PM, APC
    r"|\x1b[ -/]*[0-~]"  # other escape sequences
    r"|\x1b",  # lone ESC
    re.DOTALL,
)
_LINE_BREAKS = re.compile(r"[\t\n\r\x0b\x0c\x85\u2028\u2029]+")
_INVISIBLE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
_SPACES = re.compile(r" {2,}")

_REDACTED = "[REDACTED]"
_SECRET_NAMES = (
    r"(?:proxy-)?authorization|x-api-key|api[-_]?key|x-goog-api-key|"
    r"(?:access|refresh|id|auth|session|bearer|security)[-_]?token|"
    r"client[-_]secret|(?:aws[-_])?secret[-_]access[-_]key|secret[-_]?key|"
    r"password|passwd|x-sudarshan-token|token|secret"
)
_SECRET_KEY_RE = re.compile(r"(?i)^(?:" + _SECRET_NAMES + r")$")
_REDACTIONS: Tuple[Tuple["re.Pattern[str]", str], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL),
        "[REDACTED PRIVATE KEY]",
    ),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^\s/:@]+:[^\s/@]+@"), r"\1" + _REDACTED + "@"),
    (
        re.compile(
            r"(?i)(?<![\w-])(" + _SECRET_NAMES + r")([\"']?\s*[:=]\s*[\"']?)"
            r"((?:bearer|basic|token|digest|aws4-hmac-sha256)\s+)?(?!\[REDACTED\])([^\s\"',;&}\]]+)"
        ),
        r"\1\2\3" + _REDACTED,
    ),
    (re.compile(r"(?i)\b(bearer|basic)\s+(?!\[REDACTED\])[A-Za-z0-9\-._~+/]{8,}=*"), r"\1 " + _REDACTED),
    (
        re.compile(r"(?i)\b(signature|credential|x-amz-security-token|x-amz-signature)=(?!\[REDACTED\])[^\s,&\"']+"),
        r"\1=" + _REDACTED,
    ),
    (
        re.compile(
            r"\b(?:sk-[A-Za-z0-9_\-]{16,}"
            r"|gh[pousr]_[A-Za-z0-9]{20,}"
            r"|github_pat_[A-Za-z0-9_]{20,}"
            r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
            r"|xox[abposr]-[A-Za-z0-9\-]{10,}"
            r"|AIza[0-9A-Za-z_\-]{35}"
            r"|ABSK[A-Za-z0-9+/=]{20,}"
            r"|eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,})"
        ),
        _REDACTED,
    ),
)


def strip_control(text: str) -> str:
    """Remove terminal escape sequences and invisible or bidi control characters."""
    text = _ESCAPE_SEQUENCE.sub("", text)
    text = _LINE_BREAKS.sub(" ", text)
    return _INVISIBLE.sub("", text)


def redact(text: str) -> str:
    """Mask values that look like credentials (auth headers, API keys, tokens)."""
    if not text:
        return text
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def redact_obj(value: Any, *, _depth: int = 0) -> Any:
    """Return a copy of a JSON-like value with secret-looking strings masked."""
    if _depth > 64:
        return None
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if isinstance(key, str) and isinstance(item, str) and item and _SECRET_KEY_RE.match(key):
                result[key] = _REDACTED
            else:
                result[key] = redact_obj(item, _depth=_depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [redact_obj(item, _depth=_depth + 1) for item in value]
    return value


def clean_text(value: Any, max_chars: Optional[int] = None) -> str:
    """One printable line: control sequences stripped, secrets redacted, bounded."""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    if max_chars is not None and len(value) > max_chars * 8 + 4096:
        value = value[: max_chars * 8 + 4096]
    text = redact(strip_control(value))
    text = _SPACES.sub(" ", text).strip()
    if max_chars is not None:
        text = truncate_end(text, max_chars)
    return text


def _char_width(char: str) -> int:
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def display_width(text: str) -> int:
    return sum(_char_width(char) for char in text)


def truncate_end(text: str, width: int, ellipsis: str = "\u2026") -> str:
    """Keep the start of ``text`` within ``width`` columns."""
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    budget = width - display_width(ellipsis)
    if budget <= 0:
        return ellipsis[:width]
    out, used = [], 0
    for char in text:
        size = _char_width(char)
        if used + size > budget:
            break
        out.append(char)
        used += size
    return "".join(out).rstrip() + ellipsis


def truncate_start(text: str, width: int, ellipsis: str = "\u2026") -> str:
    """Keep the end of ``text`` (for example a file name) within ``width`` columns."""
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    budget = width - display_width(ellipsis)
    if budget <= 0:
        return ellipsis[:width]
    out, used = [], 0
    for char in reversed(text):
        size = _char_width(char)
        if used + size > budget:
            break
        out.append(char)
        used += size
    return ellipsis + "".join(reversed(out)).lstrip()


# ---------------------------------------------------------------------------
# Number and time formatting
# ---------------------------------------------------------------------------


def _to_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, ArithmeticError):
        return None
    return number if math.isfinite(number) else None


def _to_int(value: Any) -> Optional[int]:
    number = _to_float(value)
    return None if number is None else int(number)


def format_tokens(count: Any) -> str:
    number = _to_float(count)
    if number is None:
        return "?"
    number = max(0.0, number)
    if number < 100:
        return str(int(number))
    if number < 1_000_000:
        return f"{number / 1000:.1f}k"
    return f"{number / 1_000_000:.2f}M"


def format_usd(value: Any, *, precise: bool = False) -> str:
    number = _to_float(value)
    if number is None:
        return "$?"
    if precise or (0 < abs(number) < 0.01):
        return f"${number:.4f}"
    return f"${number:,.2f}"


def format_duration(seconds: Any) -> str:
    number = _to_float(seconds)
    if number is None:
        return "?"
    number = max(0.0, number)
    if number < 10:
        text = f"{number:.1f}s"
        return text.replace(".0s", "s") if number >= 1 or number == 0 else text
    total = int(round(number))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours}h {minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours:02d}h"


def parse_timestamp(value: Any) -> Optional[float]:
    """Epoch seconds for an ISO-8601 string or a number; None when unparsable."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def format_timestamp(value: Any, *, with_date: bool = True) -> str:
    epoch = parse_timestamp(value)
    if epoch is None:
        return clean_text(value, 40) if value else "-"
    moment = datetime.fromtimestamp(epoch, tz=timezone.utc)
    return moment.strftime("%Y-%m-%d %H:%M:%S UTC" if with_date else "%H:%M:%S")


def _short_argv(argv: Any, max_chars: int = DEFAULT_TARGET_CHARS) -> str:
    if isinstance(argv, str):
        return clean_text(argv, max_chars)
    if not isinstance(argv, (list, tuple)) or not argv:
        return ""
    items = [str(item) for item in argv]
    head = items[0].replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or items[0]
    lowered = head.lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if lowered.endswith(suffix):
            head = head[: -len(suffix)]
            break
    parts = [head] + [item if item and " " not in item else json.dumps(item) for item in items[1:]]
    return clean_text(" ".join(parts), max_chars)


def _excerpt(result: Mapping[str, Any]) -> str:
    """Last meaningful line of a failed command's output (never the full output)."""
    for key in ("stderr", "stdout"):
        text = result.get(key)
        if not isinstance(text, str) or not text.strip():
            continue
        for line in reversed(text.strip().splitlines()[-40:]):
            stripped = strip_control(line).strip()
            if stripped and set(stripped) - set("-=_*~. "):
                return clean_text(stripped, 120)
    return ""


# ---------------------------------------------------------------------------
# Line layout
# ---------------------------------------------------------------------------

_STYLES = {
    "dim": "2",
    "bold": "1",
    "ok": "32",
    "error": "31",
    "warn": "33",
    "info": "36",
    "human": "35",
    "status": "1;34",
    "stop": "1;31",
    "done": "1;32",
}


class _Symbols:
    __slots__ = ("arrow", "dot", "ellipsis")

    def __init__(self, arrow: str, dot: str, ellipsis: str) -> None:
        self.arrow = arrow
        self.dot = dot
        self.ellipsis = ellipsis


UNICODE_SYMBOLS = _Symbols("\u2192", "\u00b7", "\u2026")
ASCII_SYMBOLS = _Symbols("->", "-", "...")


class _Part:
    """One column of a line. ``drop`` orders optional columns (lowest goes first);
    ``floor`` is how far other text is squeezed before this column is dropped."""

    __slots__ = ("text", "style", "shrink", "min_width", "drop", "floor", "pad", "sep")

    def __init__(
        self,
        text: str,
        style: str = "",
        *,
        shrink: Optional[str] = None,
        min_width: int = 10,
        drop: Optional[int] = None,
        floor: int = 24,
        pad: int = 0,
        sep: str = "  ",
    ) -> None:
        self.text = text
        self.style = style
        self.shrink = shrink
        self.min_width = min_width
        self.drop = drop
        self.floor = floor
        self.pad = pad
        self.sep = sep


def _layout(parts: List[_Part], width: Optional[int], symbols: _Symbols) -> List[Tuple[str, str]]:
    """Fit parts into ``width`` columns: drop padding, shrink, then drop parts."""
    parts = [part for part in parts if part.text]

    def measure(padded: bool) -> int:
        total = 0
        for index, part in enumerate(parts):
            if index:
                total += len(part.sep)
            size = display_width(part.text)
            total += max(size, part.pad) if padded and index < len(parts) - 1 else size
        return total

    def shrink(floor: int) -> None:
        for part in [p for p in parts if p.shrink]:
            overflow = measure(False) - width
            if overflow <= 0:
                return
            size = display_width(part.text)
            room = size - max(part.min_width, floor)
            if room <= 0:
                continue
            cut = truncate_start if part.shrink == "start" else truncate_end
            part.text = cut(part.text, size - min(room, overflow), symbols.ellipsis)

    padded = True
    if width is not None and measure(True) > width:
        padded = False
    if width is not None and not padded:
        # Squeeze text down to each optional column's floor before dropping that column.
        originals = [(part, part.text) for part in parts if part.shrink]

        def restore() -> None:
            for part, text in originals:
                part.text = text

        fitted = False
        for part in sorted((p for p in parts if p.drop is not None), key=lambda p: p.drop):
            restore()
            shrink(part.floor)
            if measure(False) <= width:
                fitted = True
                break
            parts.remove(part)
        if not fitted:
            restore()
            shrink(0)
    pieces: List[Tuple[str, str]] = []
    for index, part in enumerate(parts):
        text = part.text
        if padded and index < len(parts) - 1 and part.pad:
            text = text + " " * max(0, part.pad - display_width(text))
        if index:
            pieces.append((part.sep, ""))
        pieces.append((text, part.style))
    if width is not None:
        plain = "".join(text for text, _ in pieces)
        if display_width(plain) > width:
            return [(truncate_end(plain, width, symbols.ellipsis), "")]
    return pieces


def _render(pieces: List[Tuple[str, str]], color: bool) -> str:
    if not color:
        return "".join(text for text, _ in pieces).rstrip()
    out = []
    for text, style in pieces:
        code = _STYLES.get(style)
        out.append(f"\x1b[{code}m{text}\x1b[0m" if code and text.strip() else text)
    return "".join(out).rstrip()


# ---------------------------------------------------------------------------
# Event formatting
# ---------------------------------------------------------------------------


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _prefix(event: Mapping[str, Any]) -> str:
    step = _to_int(event.get("step"))
    if step is not None:
        return f"[{step:03d}]"
    event_id = _to_int(event.get("event_id"))
    if event_id is not None:
        return f"#{event_id:<4d}"
    return "     "


def _usage_parts(event: Mapping[str, Any], budget_cap: Optional[float]) -> List[_Part]:
    parts: List[_Part] = []
    delta = _mapping(event.get("usage_delta"))
    if delta:
        tokens = f"{format_tokens(delta.get('input_tokens', 0))}/{format_tokens(delta.get('output_tokens', 0))} tok"
        parts.append(_Part(tokens, "dim", drop=1))
        cost = _to_float(delta.get("cost_usd"))
        if cost is not None:
            parts.append(_Part(format_usd(cost, precise=True), "dim", drop=2))
    total = _mapping(event.get("usage_total"))
    if total:
        cost = _to_float(total.get("cost_usd"))
        cap = _to_float(budget_cap)
        if cap is not None or (cost or 0) > 0:
            text = f"total {format_usd(cost or 0.0)}"
            if cap is not None:
                text += f" / {format_usd(cap)}"
        else:
            used = (_to_float(total.get("input_tokens")) or 0) + (_to_float(total.get("output_tokens")) or 0)
            text = f"total {format_tokens(used)} tok"
        parts.append(_Part(text, "", drop=3, floor=12))
    return parts


def _base_parts(event: Mapping[str, Any], label: str, style: str) -> List[_Part]:
    return [
        _Part(_prefix(event), "dim", sep=""),
        _Part(clean_text(label, 24), style, pad=LABEL_WIDTH, sep=" "),
    ]


def _error_text(observation: Mapping[str, Any], fallback: str = "error") -> str:
    for key in ("error", "reason", "message"):
        value = observation.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return fallback


def _plan_summary(tasks: Any) -> str:
    if not isinstance(tasks, list):
        return ""
    counts: Dict[str, int] = {}
    for task in tasks:
        status = str(_mapping(task).get("status", "?"))
        counts[status] = counts.get(status, 0) + 1
    order = ("done", "in_progress", "pending", "blocked")
    details = [f"{counts[key]} {key.replace('_', ' ')}" for key in order if counts.get(key)]
    details += [f"{value} {key}" for key, value in counts.items() if key not in order]
    noun = "task" if len(tasks) == 1 else "tasks"
    return f"{len(tasks)} {noun}" + (f" ({', '.join(details)})" if details else "")


def _action_target(action: Mapping[str, Any], name: str) -> Tuple[str, str]:
    """Return (target text, shrink direction) for an action without its contents."""
    if name == "run_command":
        return _short_argv(action.get("argv"), 200), "end"
    if name == "set_plan":
        return _plan_summary(action.get("tasks")), "end"
    if name == "set_verification":
        commands = action.get("commands")
        if isinstance(commands, list):
            shown = "; ".join(_short_argv(command, 60) for command in commands[:3])
            more = f" (+{len(commands) - 3})" if len(commands) > 3 else ""
            noun = "command" if len(commands) == 1 else "commands"
            return f"{len(commands)} {noun}: {shown}{more}", "end"
        return "", "end"
    for key in ("path", "url", "query", "note", "name", "target"):
        value = action.get(key)
        if isinstance(value, str) and value.strip():
            return clean_text(value, 400), ("start" if key == "path" else "end")
    if name == "list_files":
        return ".", "start"
    return "", "end"


def _verification_lines(
    event: Mapping[str, Any], results: Sequence[Any], width: Optional[int], color: bool, symbols: _Symbols
) -> List[str]:
    lines = []
    for result in results:
        result = _mapping(result)
        if not result:
            continue
        returncode = _to_int(result.get("returncode"))
        timed_out = bool(result.get("timed_out"))
        passed = result.get("passed")
        ok = bool(passed) if isinstance(passed, bool) else (returncode == 0 and not timed_out)
        detail = format_duration(result.get("duration_seconds")) if result.get("duration_seconds") is not None else ""
        if not ok:
            reason = "timed out" if timed_out else (f"exit {returncode}" if returncode is not None else "failed")
            excerpt = _excerpt(result)
            detail = reason + (f" {symbols.dot} {excerpt}" if excerpt else "") + (f" ({detail})" if detail else "")
        parts = _base_parts(event, "verify", "info") + [
            _Part("PASS" if ok else "FAIL", "ok" if ok else "error", pad=4, sep=" "),
            _Part(_short_argv(result.get("argv"), 200) or "command", "", shrink="end", min_width=12),
            _Part(detail, "dim" if ok else "error", shrink="end", min_width=8, drop=1),
        ]
        lines.append(_render(_layout(parts, width, symbols), color))
    return lines


def _format_model_action(
    event: Mapping[str, Any], width: Optional[int], color: bool, budget_cap: Optional[float], symbols: _Symbols
) -> Optional[str]:
    action = _mapping(event.get("action"))
    observation = _mapping(event.get("observation"))
    ok = observation.get("ok") is True
    name = action.get("action") if isinstance(action.get("action"), str) else None
    usage = _usage_parts(event, budget_cap)
    max_error = DEFAULT_ERROR_CHARS if width is None else max(width, 20)

    if name is None:
        error = clean_text(_error_text(observation, "invalid model action"), max_error)
        parts = _base_parts(event, "invalid", "error") + [
            _Part(error, "error", shrink="end", min_width=12, sep=" ")
        ]
        return _render(_layout(parts + usage, width, symbols), color)

    if name == "request_human":
        question = clean_text(action.get("question") or _mapping(observation.get("result")).get("question"), 2000)
        text = question if ok else f"{question} {symbols.dot} {clean_text(_error_text(observation), max_error)}"
        parts = _base_parts(event, "question", "human") + [
            _Part(text, "human" if ok else "error", shrink="end", min_width=16, sep=" ")
        ]
        return _render(_layout(parts + usage, width, symbols), color)

    if name == "finish":
        result = _mapping(observation.get("result"))
        lines: List[str] = []
        verification = None
        for source in (result, observation, event):
            candidate = source.get("verification")
            if isinstance(candidate, list):
                verification = candidate
                break
        if verification is None and not ok and result.get("argv") is not None:
            verification = [result]
        if verification:
            lines.extend(_verification_lines(event, verification, width, color, symbols))
        if ok:
            summary = clean_text(action.get("summary"), 2000)
            report = clean_text(result.get("report"), 200)
            text = summary + (f" {symbols.dot} report {report}" if report else "")
            parts = _base_parts(event, "completed", "done") + [
                _Part(text or "build completed", "", shrink="end", min_width=12, sep=" ")
            ]
        else:
            error = clean_text(_error_text(observation, "finish rejected"), max_error)
            parts = _base_parts(event, "finish", "error") + [
                _Part("FAIL", "error", pad=4, sep=" "),
                _Part(error, "error", shrink="end", min_width=12),
            ]
        lines.append(_render(_layout(parts + usage, width, symbols), color))
        return "\n".join(lines)

    target, shrink = _action_target(action, name)
    result = _mapping(observation.get("result"))
    if ok:
        status_text, status_style, detail = "ok", "ok", ""
        if name == "run_command" and result.get("duration_seconds") is not None:
            detail = format_duration(result.get("duration_seconds"))
        elif name == "list_files" and result.get("total_files") is not None:
            detail = f"{_to_int(result.get('total_files'))} files"
    elif name == "run_command" and result:
        returncode = _to_int(result.get("returncode"))
        status_style = "error"
        status_text = "timeout" if result.get("timed_out") else (f"exit {returncode}" if returncode is not None else "failed")
        excerpt = _excerpt(result)
        detail = clean_text(excerpt or _error_text(observation, ""), max_error)
    else:
        status_text, status_style = "error", "error"
        detail = clean_text(_error_text(observation), max_error)
    parts = _base_parts(event, name, "info")
    if target:
        parts.append(
            _Part(truncate_start(target, DEFAULT_TARGET_CHARS) if shrink == "start" else truncate_end(target, DEFAULT_TARGET_CHARS),
                  "", shrink=shrink, min_width=12, pad=TARGET_PAD, sep=" ")
        )
    parts.append(_Part(status_text, status_style, pad=4, sep=" "))
    if detail:
        parts.append(
            _Part(detail, "dim" if ok else "error", shrink="end", min_width=12, sep=" " if ok else f" {symbols.dot} ")
        )
    return _render(_layout(parts + usage, width, symbols), color)


def _budget_fields(event: Mapping[str, Any], budget_cap: Optional[float]) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    sources = [_mapping(event.get("observation")), _mapping(event.get("detail")), event]
    spent = cap = fraction = None
    for source in sources:
        if spent is None:
            spent = next((_to_float(source.get(k)) for k in ("cost_usd", "spent_usd", "spent") if _to_float(source.get(k)) is not None), None)
        if cap is None:
            cap = next((_to_float(source.get(k)) for k in ("max_cost_usd", "cap_usd", "cap", "limit_usd") if _to_float(source.get(k)) is not None), None)
        if fraction is None:
            fraction = next((_to_float(source.get(k)) for k in ("fraction", "ratio", "threshold") if _to_float(source.get(k)) is not None), None)
            if fraction is None and _to_float(source.get("percent")) is not None:
                fraction = (_to_float(source.get("percent")) or 0) / 100.0
    if spent is None:
        spent = _to_float(_mapping(event.get("usage_total")).get("cost_usd"))
    if cap is None:
        cap = _to_float(budget_cap)
    if fraction is None and spent is not None and cap:
        fraction = spent / cap
    return spent, cap, fraction


def _format_budget(
    event: Mapping[str, Any], kind: str, width: Optional[int], color: bool, budget_cap: Optional[float], symbols: _Symbols
) -> str:
    observation = _mapping(event.get("observation"))
    spent, cap, fraction = _budget_fields(event, budget_cap)
    max_error = DEFAULT_ERROR_CHARS if width is None else max(width, 20)
    if kind == "budget_warning":
        bits = ["warning"]
        if fraction is not None:
            bits.append(f"{fraction * 100:.0f}% used")
        if spent is not None:
            bits.append(format_usd(spent) + (f" of {format_usd(cap)}" if cap is not None else ""))
        message = _error_text(observation, "")
        text = f" {symbols.dot} ".join(bits) + (f" {symbols.dot} {clean_text(message, max_error)}" if message else "")
        parts = _base_parts(event, "budget", "warn") + [_Part(text, "warn", shrink="end", min_width=12, sep=" ")]
    else:
        reason = clean_text(_error_text(observation, "budget ceiling reached"), max_error)
        parts = _base_parts(event, "budget", "stop") + [
            _Part("STOP", "stop", pad=4, sep=" "),
            _Part(reason, "error", shrink="end", min_width=12),
        ]
    return _render(_layout(parts + _usage_parts(event, budget_cap), width, symbols), color)


def _format_retry(
    event: Mapping[str, Any], kind: str, width: Optional[int], color: bool, budget_cap: Optional[float], symbols: _Symbols
) -> str:
    observation = _mapping(event.get("observation"))
    status_code = _to_int(observation.get("status_code"))
    head = f"HTTP {status_code}" if status_code is not None else "network error"
    max_error = DEFAULT_ERROR_CHARS if width is None else max(width, 20)
    error = clean_text(_error_text(observation, ""), max_error)
    if kind == "provider_retry":
        bits = [head]
        if observation.get("wait_seconds") is not None:
            bits.append(f"waiting {format_duration(observation.get('wait_seconds'))}")
        attempt = _to_int(observation.get("attempt"))
        text = f" {symbols.dot} ".join(bits) + (f" (attempt {attempt})" if attempt is not None else "")
        if error:
            text += f" {symbols.dot} {error}"
        parts = _base_parts(event, "retry", "warn") + [_Part(text, "warn", shrink="end", min_width=16, sep=" ")]
    else:
        text = head + (f" {symbols.dot} {error}" if error else "")
        parts = _base_parts(event, "failure", "error") + [_Part(text, "error", shrink="end", min_width=16, sep=" ")]
    return _render(_layout(parts + _usage_parts(event, budget_cap), width, symbols), color)


def _format_status(event: Mapping[str, Any], width: Optional[int], color: bool, symbols: _Symbols) -> Optional[str]:
    old = event.get("from", event.get("from_status", event.get("old")))
    new = event.get("to", event.get("to_status", event.get("new")))
    if new is None and isinstance(event.get("status"), str):
        new = event.get("status")
    if new is None or old == new:
        return None
    if {old, new} == {"RUNNING", "WAITING_RETRY"}:
        return None  # the retry line already says this
    old_text = clean_text(old, 32) if old is not None else "?"
    new_text = clean_text(new, 32)
    style = "done" if new == "COMPLETED" else ("stop" if new in TERMINAL_STATUSES else "status")
    parts = _base_parts(event, "status", "status") + [
        _Part(f"{old_text} {symbols.arrow} {new_text}", style, shrink="end", min_width=12, sep=" ")
    ]
    reason = _error_text(_mapping(event.get("observation")), "") or (event.get("reason") if isinstance(event.get("reason"), str) else "")
    if reason:
        parts.append(_Part(clean_text(reason, DEFAULT_ERROR_CHARS), "dim", shrink="end", min_width=8, drop=1))
    return _render(_layout(parts, width, symbols), color)


def _describe_detail(detail: Mapping[str, Any], max_chars: int) -> str:
    for key in ("error", "reason", "message", "summary", "question", "text", "description"):
        value = detail.get(key)
        if isinstance(value, str) and value.strip():
            return clean_text(value, max_chars)
    bits = []
    for key, value in [(k, v) for k, v in detail.items() if k != "ok"][:6]:
        if isinstance(value, (str, int, float, bool)):
            bits.append(f"{clean_text(key, 24)}={clean_text(value, 40)}")
    return clean_text(" ".join(bits), max_chars)


def _format_factory_or_generic(
    event: Mapping[str, Any], kind: str, width: Optional[int], color: bool, budget_cap: Optional[float], symbols: _Symbols
) -> Optional[str]:
    detail = _mapping(event.get("detail")) or _mapping(event.get("observation"))
    max_chars = DEFAULT_ERROR_CHARS if width is None else max(width, 20)
    phase = clean_text(event.get("phase") or detail.get("phase"), 40)
    agent = clean_text(event.get("agent_id") or detail.get("agent_id"), 24)
    role = clean_text(event.get("role") or detail.get("role"), 32)
    who = " ".join(bit for bit in (agent, role) if bit)
    label, style, text = kind, "info", ""
    if kind in ("phase_started", "phase_completed"):
        label = "phase"
        text = f"{phase or '?'} {'started' if kind == 'phase_started' else 'completed'}"
        style = "status"
    elif kind == "gate_checked":
        gate = clean_text(detail.get("gate", event.get("gate")), 16)
        passed = detail.get("passed")
        verdict = "PASS" if passed is True else ("FAIL" if passed is False else "?")
        exit_code = _to_int(detail.get("exit_code"))
        text = f"gate {gate or '?'} {verdict}" + (f" (exit {exit_code})" if exit_code is not None else "")
        label, style = "gate", ("ok" if passed is True else "error")
    elif kind in ("agent_spawned", "agent_finished"):
        label = "agent"
        task = clean_text(detail.get("task"), max_chars)
        if kind == "agent_spawned":
            text = f"{who or 'agent'} spawned" + (f" {symbols.dot} {task}" if task else "")
        else:
            status = clean_text(detail.get("status"), 16) or "finished"
            cost = _to_float(detail.get("cost_usd"))
            text = f"{who or 'agent'} {status}" + (f" {symbols.dot} {format_usd(cost)}" if cost is not None else "")
            style = "ok" if status in ("done", "finished", "completed") else ("error" if status in ("failed", "killed") else "info")
    elif kind == "signal":
        signal = clean_text(detail.get("signal"), 40) or "signal"
        source = clean_text(detail.get("source"), 32)
        handler = clean_text(detail.get("handler"), 40)
        text = signal + (f" from {source}" if source else "") + (f" {symbols.arrow} {handler}" if handler else "")
        label, style = "signal", "warn"
    elif kind == "strike_recorded":
        worker = clean_text(detail.get("worker_id") or detail.get("worker") or agent, 24)
        count = _to_int(detail.get("count", detail.get("strikes")))
        text = f"{worker or '?'}" + (f" strike {count}" if count is not None else " strike")
        description = clean_text(detail.get("description"), max_chars)
        if description:
            text += f" {symbols.dot} {description}"
        label, style = "strike", "error"
    elif kind in ("human_request",):
        label, style = "question", "human"
        text = clean_text(detail.get("question"), 2000) or _describe_detail(detail, max_chars)
    elif kind in ("human_answer", "human_input"):
        label, style = "answer", "human"
        text = clean_text(detail.get("input") or detail.get("text") or detail.get("answer"), max_chars)
    elif kind == "halted":
        label, style = "halted", "stop"
        text = _describe_detail(detail, max_chars) or "factory halted"
    elif kind == "completed":
        label, style = "completed", "done"
        text = _describe_detail(detail, max_chars) or "factory run completed"
    elif kind == "paused":
        label, style = "paused", "warn"
        text = _describe_detail(detail, max_chars) or "paused"
    elif kind == "stop_requested":
        label, style = "stop", "warn"
        text = _describe_detail(detail, max_chars) or "stop requested; pausing before the next model call"
    elif kind == "reopened":
        label, style = "reopened", "status"
        limits = _mapping(detail.get("limits")) or _mapping(event.get("limits"))
        bits = []
        for key, value in limits.items():
            if value is None:
                continue
            shown = format_usd(value) if "cost" in str(key) else clean_text(value, 20)
            bits.append(f"{clean_text(key, 30)} {shown}")
        reason = clean_text(detail.get("reason"), max_chars)
        old, new = detail.get("from"), detail.get("to")
        text = (f"{clean_text(old, 24)} {symbols.arrow} {clean_text(new, 24)}" if old and new else "reopened")
        if bits:
            text += f" {symbols.dot} " + ", ".join(bits)
        if reason:
            text += f" {symbols.dot} {reason}"
    elif kind == "max_steps":
        label, style = "max_steps", "stop"
        text = _describe_detail(detail, max_chars) or "maximum step count reached"
    else:
        text = _describe_detail(detail, max_chars)
    if phase and kind not in ("phase_started", "phase_completed") and kind in (
        "gate_checked", "agent_spawned", "agent_finished", "signal", "strike_recorded"
    ):
        text = f"{text} {symbols.dot} {phase}"
    parts = _base_parts(event, label, style)
    if text:
        parts.append(_Part(text, style if style not in ("info",) else "", shrink="end", min_width=12, sep=" "))
    return _render(_layout(parts + _usage_parts(event, budget_cap), width, symbols), color)


def _format_event(
    event: Any,
    *,
    color: bool = False,
    width: Optional[int] = None,
    budget_cap: Optional[float] = None,
    symbols: _Symbols = UNICODE_SYMBOLS,
) -> Optional[str]:
    if not isinstance(event, Mapping):
        return None
    kind = event.get("kind")
    if not isinstance(kind, str) or not kind:
        return None
    if width is not None:
        width = max(20, int(width))
    if kind == "model_action":
        return _format_model_action(event, width, color, budget_cap, symbols)
    if kind in ("provider_retry", "provider_failure"):
        return _format_retry(event, kind, width, color, budget_cap, symbols)
    if kind in ("budget_stop", "budget_warning"):
        return _format_budget(event, kind, width, color, budget_cap, symbols)
    if kind == "status":
        return _format_status(event, width, color, symbols)
    if kind == "human_input":
        observation = _mapping(event.get("observation"))
        answer = clean_text(observation.get("input") or observation.get("text"), 2000)
        parts = _base_parts(event, "answer", "human") + [_Part(answer or "(answered)", "", shrink="end", min_width=12, sep=" ")]
        return _render(_layout(parts, width, symbols), color)
    return _format_factory_or_generic(event, kind, width, color, budget_cap, symbols)


def format_event(
    event: Mapping[str, Any],
    *,
    color: bool = False,
    width: Optional[int] = None,
    budget_cap: Optional[float] = None,
) -> Optional[str]:
    """Format one engine or factory event as a terminal line.

    Returns ``None`` when the event is not worth a line. A ``finish`` event
    can produce several lines (one per verification command plus the
    completion line), joined with newlines.
    """
    return _format_event(event, color=color, width=width, budget_cap=budget_cap)


# ---------------------------------------------------------------------------
# Streams and the live printer
# ---------------------------------------------------------------------------


def _stream_supports(stream: Any, text: str) -> bool:
    encoding = getattr(stream, "encoding", None)
    if not encoding:
        return True
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def _enable_windows_vt(stream: Any) -> bool:
    """Turn on ANSI processing for a Windows console; False when unavailable."""
    if os.name != "nt":
        return True
    try:  # pragma: no cover - exercised only on Windows consoles
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(stream.fileno())
        kernel32 = ctypes.windll.kernel32
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:  # pragma: no cover
        return False


def should_color(stream: Any, env: Optional[Mapping[str, str]] = None) -> bool:
    """Color when the stream is a TTY, ``NO_COLOR`` is unset or empty, and TERM is not dumb."""
    env = os.environ if env is None else env
    if env.get("NO_COLOR"):
        return False
    if env.get("TERM") == "dumb":
        return False
    try:
        if not stream.isatty():
            return False
    except (AttributeError, ValueError, OSError):
        return False
    return _enable_windows_vt(stream)


def _terminal_width(stream: Any) -> Optional[int]:
    try:
        if not stream.isatty():
            return None
    except (AttributeError, ValueError, OSError):
        return None
    try:
        columns = shutil.get_terminal_size(fallback=(100, 24)).columns
    except (OSError, ValueError):
        return 100
    return max(40, columns - 1)


def _write_line(stream: Any, text: str) -> None:
    encoding = getattr(stream, "encoding", None)
    if encoding:
        try:
            text.encode(encoding)
        except LookupError:
            pass
        except UnicodeEncodeError:
            text = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
    try:
        stream.write(text + "\n")
        stream.flush()
    except (OSError, ValueError):
        pass  # a closed or broken stream must never stop a run


class EventPrinter:
    """Print one line per engine event; usable as ``AutonomousEngine(on_event=...)``."""

    def __init__(
        self,
        stream: Any = None,
        *,
        color: Optional[bool] = None,
        budget_cap: Optional[float] = None,
        width: Optional[int] = None,
    ) -> None:
        self.stream = sys.stderr if stream is None else stream
        self.color = should_color(self.stream) if color is None else bool(color)
        self.budget_cap = budget_cap
        self.width = width
        self.symbols = (
            UNICODE_SYMBOLS
            if _stream_supports(self.stream, UNICODE_SYMBOLS.arrow + UNICODE_SYMBOLS.dot + UNICODE_SYMBOLS.ellipsis)
            else ASCII_SYMBOLS
        )
        self.lines_written = 0

    def format(self, event: Mapping[str, Any]) -> Optional[str]:
        width = self.width if self.width is not None else _terminal_width(self.stream)
        return _format_event(event, color=self.color, width=width, budget_cap=self.budget_cap, symbols=self.symbols)

    def __call__(self, event: Mapping[str, Any]) -> None:
        try:
            line = self.format(event)
        except Exception:  # untrusted data must never break the caller
            line = None
        if line is None:
            return
        _write_line(self.stream, line)
        self.lines_written += 1


# ---------------------------------------------------------------------------
# Reading state and events
# ---------------------------------------------------------------------------


def resolve_state_dir(workspace: PathLike, state_dir: Optional[PathLike] = None) -> Path:
    """``state_dir`` may be absolute or relative to the workspace."""
    root = Path(os.path.abspath(os.fspath(workspace)))
    if state_dir is None:
        return root / DEFAULT_STATE_DIR
    candidate = Path(os.fspath(state_dir))
    return candidate if candidate.is_absolute() else root / candidate


def factory_dir(workspace: PathLike) -> Path:
    return Path(os.path.abspath(os.fspath(workspace))) / DEFAULT_STATE_DIR / FACTORY_DIR


def _read_json_file(path: Path, attempts: int = 3) -> Optional[Dict[str, Any]]:
    for attempt in range(attempts):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                value = json.load(handle)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            # Windows can briefly deny reads during an atomic replace.
            if attempt + 1 < attempts:
                time.sleep(0.02)
                continue
            return None
        return value if isinstance(value, dict) else None
    return None


def load_state(workspace: PathLike, state_dir: Optional[PathLike] = None) -> Optional[Dict[str, Any]]:
    """Engine state dict, or ``None`` when missing or unreadable."""
    return _read_json_file(resolve_state_dir(workspace, state_dir) / STATE_FILE)


def load_factory_state(workspace: PathLike) -> Optional[Dict[str, Any]]:
    """Factory controller state (design section 9.1), or ``None`` when missing."""
    return _read_json_file(factory_dir(workspace) / FACTORY_STATE_FILE)


_EVENT_ID_PREFIX = re.compile(rb'^\s*\{\s*"event_id"\s*:\s*(\d+)\s*[,}]')


def _parse_line(raw: bytes) -> Optional[Dict[str, Any]]:
    raw = raw.strip()
    if not raw:
        return None
    try:
        value = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _event_id(event: Mapping[str, Any]) -> Optional[int]:
    value = event.get("event_id")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def read_events(
    workspace: PathLike,
    state_dir: Optional[PathLike] = None,
    after: int = 0,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Events with ``event_id > after`` (at most ``limit``); ``[]`` when the log is missing.

    Malformed lines are skipped; an unterminated last line is used only when it
    is a complete JSON object.
    """
    return read_events_file(resolve_state_dir(workspace, state_dir) / EVENTS_FILE, after=after, limit=limit)


def read_events_file(path: PathLike, *, after: int = 0, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    if limit is not None and limit <= 0:
        return events
    try:
        handle = open(os.fspath(path), "rb")
    except OSError:
        return events
    with handle:
        for raw in handle:
            if len(raw) > MAX_LINE_BYTES:
                continue
            if after:
                match = _EVENT_ID_PREFIX.match(raw)
                if match and int(match.group(1)) <= after:
                    continue
            event = _parse_line(raw)
            if event is None:
                continue
            event_id = _event_id(event)
            if after and event_id is not None and event_id <= after:
                continue
            events.append(event)
            if limit is not None and len(events) >= limit:
                break
    return events


class EventTailer:
    """Incrementally read new complete lines from an append-only JSONL log.

    Handles a log that does not exist yet, partial trailing lines, and a log
    that is truncated or replaced (reading restarts from the top).
    """

    def __init__(self, path: PathLike, *, after: int = 0, from_end: bool = False) -> None:
        self.path = os.fspath(path)
        self.after = max(0, int(after or 0))
        self.offset = 0
        self.identity: Optional[Tuple[int, int]] = None
        self.buffer = b""
        self.skipping_long_line = False
        self.last_event_id = self.after
        self.resets = 0
        self.malformed = 0
        self.pending: List[Dict[str, Any]] = []
        if from_end:
            try:
                info = os.stat(self.path)
            except OSError:
                pass
            else:
                self.identity = (info.st_dev, info.st_ino)
                self.offset = info.st_size
                self._skip_partial_tail()

    def _skip_partial_tail(self) -> None:
        """When starting at the end, ignore a half-written last line."""
        if self.offset == 0:
            return
        try:
            with open(self.path, "rb") as handle:
                handle.seek(self.offset - 1)
                if handle.read(1) == b"\n":
                    return
                handle.seek(max(0, self.offset - 65536))
                tail = handle.read(65536)
        except OSError:
            return
        cut = tail.rfind(b"\n")
        self.offset -= len(tail) - (cut + 1)

    def _reset(self) -> None:
        self.offset = 0
        self.buffer = b""
        self.pending = []
        self.skipping_long_line = False
        self.after = 0
        self.last_event_id = 0
        self.resets += 1

    def poll(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """New complete events, oldest first; at most ``limit`` (the rest wait for the next call)."""
        try:
            info = os.stat(self.path)
        except OSError:
            info = None
        if info is not None:
            identity = (info.st_dev, info.st_ino)
            if self.identity is not None and (identity != self.identity or info.st_size < self.offset):
                self._reset()
            self.identity = identity
            if info.st_size > self.offset:
                try:
                    with open(self.path, "rb") as handle:
                        handle.seek(self.offset)
                        while limit is None or len(self.pending) < limit:
                            chunk = handle.read(READ_CHUNK_BYTES)
                            if not chunk:
                                break
                            self.offset += len(chunk)
                            self.pending.extend(self._consume(chunk))
                except OSError:
                    pass
        if limit is None or len(self.pending) <= limit:
            events, self.pending = self.pending, []
        else:
            events, self.pending = self.pending[:limit], self.pending[limit:]
        return events

    def _consume(self, chunk: bytes) -> List[Dict[str, Any]]:
        events = []
        data = self.buffer + chunk
        lines = data.split(b"\n")
        self.buffer = lines.pop()
        if len(self.buffer) > MAX_LINE_BYTES:
            self.buffer = b""
            self.skipping_long_line = True
        for raw in lines:
            if self.skipping_long_line:
                self.skipping_long_line = False
                continue
            event = _parse_line(raw)
            if event is None:
                if raw.strip():
                    self.malformed += 1
                continue
            event_id = _event_id(event)
            if event_id is not None:
                if event_id <= self.after:
                    continue
                self.last_event_id = max(self.last_event_id, event_id)
            events.append(event)
        return events


def _follow_state(directory: Path) -> Optional[Dict[str, Any]]:
    state = _read_json_file(directory / STATE_FILE)
    if state is None:
        state = _read_json_file(directory / FACTORY_STATE_FILE)
    return state


def follow(
    workspace: PathLike,
    *,
    state_dir: Optional[PathLike] = None,
    stream: Any = None,
    poll_interval: float = 0.5,
    from_start: bool = False,
    stop_when_terminal: bool = True,
    timeout: Optional[float] = None,
    json_lines: bool = False,
    printer: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Optional[Dict[str, Any]]:
    """Tail ``events.jsonl`` and print each new event until the build stops.

    Stops when the state reaches a terminal or waiting status (when
    ``stop_when_terminal``) or after ``timeout`` seconds. Status changes seen
    in the state file are reported as ``status`` events unless the log
    already records them. Returns the last state read (``None`` if none).
    ``state_dir`` may point at ``.sudarshan/factory`` to follow a factory run.
    """
    stream = sys.stdout if stream is None else stream
    directory = resolve_state_dir(workspace, state_dir)
    events_path = directory / EVENTS_FILE
    own_printer: Optional[EventPrinter] = None
    if printer is not None:
        emit = printer
    elif json_lines:

        def emit(event: Dict[str, Any]) -> None:
            _write_line(stream, json.dumps(redact_obj(event), ensure_ascii=True, separators=(",", ":"), default=str))

    else:
        own_printer = EventPrinter(stream)
        emit = own_printer

    def deliver(event: Dict[str, Any]) -> None:
        try:
            emit(event)
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:
            pass

    state = _follow_state(directory)
    tailer = EventTailer(events_path, from_end=not from_start and events_path.exists())
    last_status = state.get("status") if state else None
    log_has_status = False
    started = time.monotonic()
    interval = max(0.01, float(poll_interval))

    def update_cap(current: Optional[Dict[str, Any]]) -> None:
        if own_printer is not None and current:
            cap = _to_float(_mapping(current.get("limits")).get("max_cost_usd"))
            if cap is not None:
                own_printer.budget_cap = cap

    update_cap(state)
    while True:
        new_events = tailer.poll()
        if new_events:
            fresh = _follow_state(directory)
            if fresh is not None:
                state = fresh
                update_cap(state)
        for event in new_events:
            if event.get("kind") == "status":
                log_has_status = True
            if event.get("kind") == "model_action" and _mapping(event.get("action")).get("action") == "finish":
                event = _with_completion_details(event, directory, state)
            deliver(event)
        current = _follow_state(directory)
        if current is not None:
            state = current
            update_cap(state)
            status = state.get("status")
            if status != last_status and last_status is not None and not log_has_status:
                deliver({"kind": "status", "from": last_status, "to": status, "step": state.get("step")})
            last_status = status
            if stop_when_terminal and status in FOLLOW_STOP_STATUSES:
                for event in tailer.poll():
                    deliver(event)
                return state
        if timeout is not None and time.monotonic() - started >= timeout:
            return state
        time.sleep(interval)


def _with_completion_details(
    event: Dict[str, Any], directory: Path, state: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """Attach per-command verification results from the state to a finish event."""
    observation = _mapping(event.get("observation"))
    result = _mapping(observation.get("result"))
    if observation.get("ok") is not True or isinstance(result.get("verification"), list):
        return event
    for attempt in range(5):
        completion = _mapping((state or {}).get("completion"))
        if isinstance(completion.get("verification"), list):
            enriched = dict(event)
            enriched_observation = dict(observation)
            enriched_observation["result"] = dict(result, verification=completion["verification"])
            enriched["observation"] = enriched_observation
            return enriched
        time.sleep(0.05)
        state = _follow_state(directory)
    return event


# ---------------------------------------------------------------------------
# Spend ledger
# ---------------------------------------------------------------------------


def _jsonable(value: Any, *, _depth: int = 0) -> Any:
    """Convert Decimals, tuples, and non-finite floats into plain JSON values."""
    if _depth > 64:
        return None
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item, _depth=_depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item, _depth=_depth + 1) for item in value]
    return str(value)


def _ledger_from_file(path: Path) -> Optional[Dict[str, Any]]:
    data = _read_json_file(path)
    if data is None:
        return None
    summary: Dict[str, Any] = {"source": "file"}
    for key in ("cap_usd", "spent_usd", "reserved_usd", "remaining_usd"):
        number = _to_float(data.get(key))
        if number is not None:
            summary[key] = number
    entries = data.get("entries")
    entries = [entry for entry in entries if isinstance(entry, Mapping)] if isinstance(entries, list) else []
    if "spent_usd" not in summary and entries:
        summary["spent_usd"] = sum(_to_float(entry.get("actual_usd")) or 0.0 for entry in entries)
    if entries:
        summary.setdefault("calls", len(entries))
        by_run: Dict[str, float] = {}
        by_label: Dict[str, float] = {}
        for entry in entries:
            amount = _to_float(entry.get("actual_usd")) or 0.0
            run_id, label = entry.get("run_id"), entry.get("label")
            if isinstance(run_id, str):
                by_run[run_id] = by_run.get(run_id, 0.0) + amount
            if isinstance(label, str):
                by_label[label] = by_label.get(label, 0.0) + amount
        if by_run:
            summary["by_run"] = by_run
        if by_label:
            summary["by_label"] = by_label
    cap = summary.get("cap_usd")
    if "remaining_usd" not in summary and cap is not None:
        summary["remaining_usd"] = max(0.0, cap - summary.get("spent_usd", 0.0) - summary.get("reserved_usd", 0.0))
    return summary


def load_ledger_summary(path: Optional[PathLike]) -> Optional[Dict[str, Any]]:
    """Ledger summary via ``spend_ledger.SpendLedger(path).summary()`` when importable,
    otherwise a tolerant parse of the JSON file. ``None`` when the file is missing."""
    if not path:
        return None
    ledger_path = Path(os.fspath(path))
    if not ledger_path.is_file():
        return None
    try:
        import spend_ledger  # type: ignore
    except Exception:
        spend_ledger = None
    if spend_ledger is not None:
        try:
            summary = spend_ledger.SpendLedger(str(ledger_path)).summary()
            if isinstance(summary, Mapping):
                result = _jsonable(summary)
                result.setdefault("source", "spend_ledger")
                return result
        except Exception:
            pass  # fall back to reading the file directly
    return _ledger_from_file(ledger_path)


def render_ledger(summary: Optional[Mapping[str, Any]]) -> str:
    if not summary:
        return "No spend ledger found."
    lines = ["Spend ledger"]
    cap = _to_float(summary.get("cap_usd"))
    spent = _to_float(summary.get("spent_usd")) or 0.0
    reserved = _to_float(summary.get("reserved_usd"))
    remaining = _to_float(summary.get("remaining_usd"))
    line = f"  Spent      {format_usd(spent)}"
    if cap:
        line += f" of {format_usd(cap)} ({spent / cap * 100:.0f}%)"
    lines.append(line)
    if reserved:
        lines.append(f"  Reserved   {format_usd(reserved)}")
    if remaining is not None:
        lines.append(f"  Remaining  {format_usd(remaining)}")
    calls = _to_int(summary.get("calls"))
    if calls is not None:
        lines.append(f"  Calls      {calls}")
    for key, title in (("by_run", "By run"), ("by_label", "By label")):
        breakdown = summary.get(key)
        if isinstance(breakdown, Mapping) and breakdown:
            items = sorted(
                ((clean_text(name, 40), _to_float(_mapping(v).get("spent_usd")) if isinstance(v, Mapping) else _to_float(v))
                 for name, v in breakdown.items()),
                key=lambda item: -(item[1] or 0.0),
            )
            lines.append(f"  {title}")
            for name, amount in items[:10]:
                lines.append(f"    {name:<28} {format_usd(amount or 0.0)}")
            if len(items) > 10:
                lines.append(f"    ... and {len(items) - 10} more")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Status views
# ---------------------------------------------------------------------------

_TASK_MARKS = {"done": "[x]", "in_progress": "[~]", "pending": "[ ]", "blocked": "[!]"}


def _command_text(command: Any) -> str:
    return _short_argv(command, 100) or "?"


def _automatic_commands(state: Mapping[str, Any], workspace: Optional[PathLike]) -> Tuple[List[Any], str]:
    explicit = state.get("automatic_verification_commands")
    if isinstance(explicit, list):
        return explicit, ""
    if workspace is not None and os.path.isdir(os.fspath(workspace)):
        try:
            from quality_gate import detect_verification_commands

            return detect_verification_commands(os.fspath(workspace)), "detected now"
        except Exception:
            pass
    completion = _mapping(state.get("completion"))
    ran = completion.get("verification")
    if isinstance(ran, list):
        known = {tuple(c) for c in (state.get("required_verification_commands") or []) if isinstance(c, list)}
        known |= {tuple(c) for c in (state.get("verification_commands") or []) if isinstance(c, list)}
        derived = [
            _mapping(r).get("argv") for r in ran
            if isinstance(_mapping(r).get("argv"), list) and tuple(_mapping(r)["argv"]) not in known
        ]
        return derived, "ran at finish"
    return [], ""


def _elapsed_seconds(state: Mapping[str, Any], now: Optional[float] = None) -> Optional[float]:
    created = parse_timestamp(state.get("created_at"))
    if created is None:
        return None
    status = state.get("status")
    if status in TERMINAL_STATUSES or status in WAITING_STATUSES:
        end = parse_timestamp(_mapping(state.get("completion")).get("completed_at")) or parse_timestamp(state.get("updated_at"))
    else:
        end = time.time() if now is None else now
    return None if end is None else max(0.0, end - created)


def render_status(
    state: Optional[Mapping[str, Any]],
    *,
    ledger: Optional[Union[Mapping[str, Any], PathLike]] = None,
    factory: Optional[Mapping[str, Any]] = None,
    workspace: Optional[PathLike] = None,
) -> str:
    """Multi-line human summary of an engine state (plus ledger and factory views)."""
    if isinstance(ledger, (str, os.PathLike)):
        ledger = load_ledger_summary(ledger)
    if not state:
        text = "No Sudarshan build state found."
        if factory:
            text += "\n\n" + render_factory(factory)
        if ledger:
            text += "\n\n" + render_ledger(ledger)
        return text
    lines: List[str] = []
    status = clean_text(state.get("status"), 32) or "UNKNOWN"
    lines.append(f"Sudarshan build  {status}")
    model = clean_text(state.get("model"), 80)
    engine_id = clean_text(state.get("engine_id"), 40)
    lines.append(f"  Model      {model or '?'}" + (f"  ({engine_id})" if engine_id else ""))
    limits = _mapping(state.get("limits"))
    step = _to_int(state.get("step")) or 0
    max_steps = _to_int(limits.get("max_steps"))
    lines.append(f"  Step       {step}" + (f" / {max_steps}" if max_steps else ""))
    elapsed = _elapsed_seconds(state)
    if elapsed is not None:
        lines.append(
            f"  Elapsed    {format_duration(elapsed)}  (started {format_timestamp(state.get('created_at'))},"
            f" updated {format_timestamp(state.get('updated_at'))})"
        )
    directive = state.get("directive")
    if isinstance(directive, str) and directive.strip():
        first = next((line.strip("# ").strip() for line in directive.splitlines() if line.strip()), "")
        lines.append(f"  Directive  {clean_text(first, 100)}")
    if workspace is not None:
        lines.append(f"  Workspace  {clean_text(os.path.abspath(os.fspath(workspace)), 200)}")

    retry = _mapping(state.get("retry"))
    if status == "WAITING_RETRY" or retry.get("consecutive_retries"):
        next_at = _to_float(retry.get("next_retry_at"))
        wait = f", next attempt in {format_duration(next_at - time.time())}" if next_at else ""
        lines.append(
            f"  Retrying   attempt {_to_int(retry.get('consecutive_retries')) or 0}"
            f" ({_to_int(retry.get('total_retries')) or 0} total){wait}"
        )
        if retry.get("last_error"):
            lines.append(f"             {clean_text(retry.get('last_error'), 160)}")

    plan = state.get("plan") if isinstance(state.get("plan"), list) else []
    lines.append("")
    done = sum(1 for task in plan if _mapping(task).get("status") == "done")
    lines.append(f"Plan ({done}/{len(plan)} done)" if plan else "Plan (not set yet)")
    for task in plan[:200]:
        task = _mapping(task)
        mark = _TASK_MARKS.get(str(task.get("status")), "[?]")
        depends = [clean_text(dep, 24) for dep in task.get("depends_on") or [] if isinstance(dep, str)]
        suffix = f"  (after {', '.join(depends)})" if depends else ""
        lines.append(f"  {mark} {clean_text(task.get('id'), 16):<5} {clean_text(task.get('description'), 90)}{suffix}")
    if len(plan) > 200:
        lines.append(f"  ... and {len(plan) - 200} more tasks")

    usage = _mapping(state.get("usage"))
    lines.append("")
    lines.append("Usage")
    input_tokens = _to_int(usage.get("input_tokens")) or 0
    output_tokens = _to_int(usage.get("output_tokens")) or 0
    token_line = f"  Tokens     {format_tokens(input_tokens)} in"
    cached = _to_int(usage.get("cached_input_tokens"))
    cache_write = _to_int(usage.get("cache_write_input_tokens"))
    extras = []
    if cached:
        extras.append(f"{format_tokens(cached)} cached")
    if cache_write:
        extras.append(f"{format_tokens(cache_write)} cache write")
    if extras:
        token_line += f" ({', '.join(extras)})"
    token_line += f" / {format_tokens(output_tokens)} out"
    reasoning = _to_int(usage.get("reasoning_tokens"))
    if reasoning:
        token_line += f" ({format_tokens(reasoning)} reasoning)"
    lines.append(token_line)
    token_limits = []
    if _to_int(limits.get("max_input_tokens")) is not None:
        token_limits.append(f"in {format_tokens(limits.get('max_input_tokens'))}")
    if _to_int(limits.get("max_output_tokens")) is not None:
        token_limits.append(f"out {format_tokens(limits.get('max_output_tokens'))}")
    if token_limits:
        lines.append(f"  Limits     {', '.join(token_limits)}")
    cost = _to_float(usage.get("cost_usd")) or 0.0
    cap = _to_float(limits.get("max_cost_usd"))
    cost_line = f"  Cost       {format_usd(cost, precise=cost < 1)}"
    if cap is not None:
        cost_line += f" of {format_usd(cap)}" + (f" ({cost / cap * 100:.0f}%)" if cap > 0 else "")
    lines.append(cost_line)
    if ledger:
        lspent = _to_float(ledger.get("spent_usd")) or 0.0
        lcap = _to_float(ledger.get("cap_usd"))
        text = f"  Ledger     {format_usd(lspent)} spent"
        if _to_float(ledger.get("reserved_usd")):
            text += f", {format_usd(ledger.get('reserved_usd'))} reserved"
        if lcap is not None:
            text += f" of {format_usd(lcap)}"
        if _to_float(ledger.get("remaining_usd")) is not None:
            text += f" ({format_usd(ledger.get('remaining_usd'))} left)"
        lines.append(text)

    lines.append("")
    lines.append("Verification")
    required = state.get("required_verification_commands") or []
    model_commands = state.get("verification_commands") or []
    automatic, note = _automatic_commands(state, workspace)
    for title, commands, extra in (
        ("Required", required, ""),
        ("Automatic", automatic, note),
        ("Model", model_commands, ""),
    ):
        commands = [command for command in commands if command] if isinstance(commands, list) else []
        if not commands:
            lines.append(f"  {title:<10} (none)" + (f"  [{extra}]" if extra else ""))
            continue
        for index, command in enumerate(commands[:20]):
            head = f"  {title:<10}" if index == 0 else " " * 12
            lines.append(f"{head} {_command_text(command)}" + (f"  [{extra}]" if extra and index == 0 else ""))
    completion = _mapping(state.get("completion"))
    results = completion.get("verification") if isinstance(completion.get("verification"), list) else []
    for index, result in enumerate(results[:40]):
        result = _mapping(result)
        ok = _to_int(result.get("returncode")) == 0 and not result.get("timed_out")
        head = "  Results   " if index == 0 else " " * 12
        duration = result.get("duration_seconds")
        lines.append(
            f"{head} {'PASS' if ok else 'FAIL'} {_command_text(result.get('argv'))}"
            + (f"  ({format_duration(duration)})" if duration is not None else "")
        )

    if completion:
        lines.append("")
        lines.append("Completion")
        lines.append(f"  Summary    {clean_text(completion.get('summary'), 300)}")
        report = completion.get("report") or "COMPLETION_REPORT.md"
        if workspace is not None and not os.path.isabs(str(report)):
            report = os.path.join(os.path.abspath(os.fspath(workspace)), str(report))
        lines.append(f"  Report     {clean_text(report, 200)}")
        if completion.get("completed_at"):
            lines.append(f"  At         {format_timestamp(completion.get('completed_at'))}")

    if state.get("last_error"):
        lines.append("")
        lines.append(f"Last error   {clean_text(state.get('last_error'), 300)}")
    request = _mapping(state.get("human_request"))
    if request:
        lines.append("")
        lines.append("Waiting for human input")
        lines.append(f"  Question   {clean_text(request.get('question'), 1000)}")
        asked = request.get("requested_at") or request.get("asked_at")
        if asked:
            lines.append(f"  Asked at   {format_timestamp(asked)}")
    if factory:
        lines.append("")
        lines.append(render_factory(factory))
    return "\n".join(lines)


def _gate_sort_key(name: str) -> Tuple[int, int, str]:
    match = re.match(r"(\d+)(.*)", name)
    if match:
        return (0, int(match.group(1)), match.group(2))
    return (1, 0, name)


def _phase_label(phase: str) -> str:
    match = re.match(r"phase_(\d+)_(.+)", phase)
    if match:
        return f"Phase {match.group(1)} {match.group(2).replace('_', ' ')}"
    return phase.replace("_", " ")


def _table(rows: List[List[str]], headers: List[str], indent: str = "  ") -> List[str]:
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], display_width(cell))
    def fmt(row: List[str]) -> str:
        cells = [cell + " " * (widths[i] - display_width(cell)) for i, cell in enumerate(row)]
        return (indent + "  ".join(cells)).rstrip()
    return [fmt(headers)] + [fmt(row) for row in rows]


def render_factory(controller_state: Optional[Mapping[str, Any]]) -> str:
    """Phase timeline, gates, agents, strikes, signals, and the human question."""
    if not controller_state:
        return "No factory run found."
    state = controller_state
    lines: List[str] = []
    status = clean_text(state.get("status"), 32) or "UNKNOWN"
    phase = clean_text(state.get("phase"), 40)
    run_id = clean_text(state.get("run_id"), 40)
    lines.append(f"Factory {run_id or '?'}  {status}" + (f"  {phase}" if phase else ""))
    if state.get("updated_at"):
        lines.append(f"  Updated {format_timestamp(state.get('updated_at'))}")

    history: Dict[str, Mapping[str, Any]] = {}
    for entry in state.get("phase_history") or []:
        entry = _mapping(entry)
        if isinstance(entry.get("phase"), str):
            history[entry["phase"]] = entry
    current = state.get("phase")
    lines.append("")
    lines.append("Phases")
    order = list(FACTORY_PHASES) + [name for name in history if name not in FACTORY_PHASES]
    for name in order:
        entry = history.get(name)
        started = parse_timestamp(entry.get("started_at")) if entry else None
        ended = parse_timestamp(entry.get("ended_at")) if entry else None
        if name == current and status not in ("COMPLETED",) and not ended:
            mark = "[>]"
        elif entry and ended:
            mark = "[x]"
        elif entry:
            mark = "[>]" if name == current else "[~]"
        else:
            mark = "[ ]"
        detail = ""
        if started is not None:
            detail = format_timestamp(entry.get("started_at"))
            if ended is not None:
                detail += f" ({format_duration(ended - started)})"
            elif name == current:
                detail += " (running)"
        lines.append(f"  {mark} {_phase_label(name):<24} {detail}".rstrip())
    if current in ("halted",) or status == "HALTED":
        lines.append("  [!] halted")

    gates = _mapping(state.get("gates"))
    lines.append("")
    if gates:
        rows = []
        for name in sorted(gates, key=lambda key: _gate_sort_key(str(key))):
            gate = _mapping(gates[name])
            passed = gate.get("passed")
            verdict = "PASS" if passed is True else ("FAIL" if passed is False else "?")
            failed = [
                clean_text(check[0], 40) + (f": {clean_text(check[2], 60)}" if len(check) > 2 and check[2] else "")
                for check in gate.get("checks") or []
                if isinstance(check, (list, tuple)) and len(check) >= 2 and check[1] is False
            ]
            rows.append([
                clean_text(name, 12), verdict, clean_text(gate.get("exit_code"), 4),
                format_timestamp(gate.get("checked_at")) if gate.get("checked_at") else "-",
                "; ".join(failed[:3]) + (f" (+{len(failed) - 3})" if len(failed) > 3 else ""),
            ])
        lines.append("Gates")
        lines.extend(_table(rows, ["Gate", "Result", "Exit", "Checked", "Failed checks"]))
    else:
        lines.append("Gates (none checked yet)")

    agents = [_mapping(agent) for agent in state.get("agents") or [] if isinstance(agent, Mapping)]
    lines.append("")
    if agents:
        counts: Dict[str, int] = {}
        for agent in agents:
            key = str(agent.get("status") or "?")
            counts[key] = counts.get(key, 0) + 1
        summary = ", ".join(f"{count} {name}" for name, count in sorted(counts.items()))
        total_cost = sum(_to_float(agent.get("cost_usd")) or 0.0 for agent in agents)
        lines.append(f"Agents ({summary}; {format_usd(total_cost)} total)")
        shown = agents[-25:]
        rows = [
            [
                clean_text(agent.get("agent_id"), 12), clean_text(agent.get("role"), 20),
                clean_text(agent.get("status"), 10), format_usd(agent.get("cost_usd") or 0.0),
                clean_text(agent.get("steps"), 6) or "-", clean_text(agent.get("task"), 60),
            ]
            for agent in shown
        ]
        lines.extend(_table(rows, ["ID", "Role", "Status", "Cost", "Steps", "Task"]))
        if len(agents) > len(shown):
            lines.append(f"  ... {len(agents) - len(shown)} earlier agents not shown")
    else:
        lines.append("Agents (none yet)")

    strikes = _mapping(state.get("strikes"))
    by_worker = _mapping(strikes.get("by_worker"))
    lines.append("")
    worker_text = ", ".join(f"{clean_text(k, 16)}={clean_text(v, 4)}" for k, v in sorted(by_worker.items())) or "none"
    lines.append(
        f"Strikes  {worker_text}  |  staff interventions {_to_int(strikes.get('staff_interventions')) or 0}"
        f"  |  PM rejections {_to_int(strikes.get('pm_rejections')) or 0}"
    )
    budget = _mapping(state.get("budget"))
    if budget:
        cap = _to_float(budget.get("cap_usd"))
        spent = _to_float(budget.get("spent_usd")) or 0.0
        text = f"Budget   {format_usd(spent)}" + (f" of {format_usd(cap)}" if cap else "")
        by_phase = _mapping(budget.get("by_phase"))
        if by_phase:
            text += "  |  " + ", ".join(
                f"{_phase_label(str(k))} {format_usd(v)}" for k, v in by_phase.items() if _to_float(v) is not None
            )
        lines.append(text)

    signals = [_mapping(signal) for signal in state.get("signals") or [] if isinstance(signal, Mapping)]
    if signals:
        lines.append("")
        lines.append("Recent signals")
        for signal in signals[-8:]:
            at = format_timestamp(signal.get("at")) if signal.get("at") else "-"
            text = clean_text(signal.get("signal"), 40)
            source = clean_text(signal.get("source"), 24)
            handler = clean_text(signal.get("handler"), 32)
            detail = clean_text(signal.get("detail"), 80)
            line = f"  {at}  {text}"
            if source:
                line += f" from {source}"
            if handler:
                line += f" -> {handler}"
            if detail:
                line += f"  {detail}"
            lines.append(line)

    request = _mapping(state.get("human_request"))
    if request:
        lines.append("")
        asked_by = clean_text(request.get("asked_by"), 32)
        asked_at = request.get("asked_at")
        lines.append(
            "Waiting for human input" + (f" (asked by {asked_by}" if asked_by else "")
            + (f" at {format_timestamp(asked_at)}" if asked_at else "") + (")" if asked_by else "")
        )
        lines.append(f"  Question  {clean_text(request.get('question'), 1000)}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Inline human input
# ---------------------------------------------------------------------------


def prompt_human(
    question: Any,
    *,
    input_fn: Callable[..., str] = input,
    stream: Any = None,
) -> Optional[str]:
    """Ask the build's question on ``stream`` and read one answer line.

    The prompt is written to ``stream`` (stderr by default) so stdout stays
    clean for ``--json``. Returns ``None`` on EOF or an empty answer.
    """
    stream = sys.stderr if stream is None else stream
    text = clean_text(question, 4000) or "(no question text)"
    _write_line(stream, "")
    _write_line(stream, "Sudarshan needs your input:")
    _write_line(stream, f"  {text}")
    try:
        stream.write("answer> ")
        stream.flush()
    except (OSError, ValueError):
        pass
    try:
        answer = input_fn("")
    except EOFError:
        return None
    if answer is None:
        return None
    answer = str(answer).strip()
    return answer or None


__all__ = [
    "EventPrinter",
    "EventTailer",
    "FOLLOW_STOP_STATUSES",
    "TERMINAL_STATUSES",
    "clean_text",
    "factory_dir",
    "follow",
    "format_event",
    "load_factory_state",
    "load_ledger_summary",
    "load_state",
    "prompt_human",
    "read_events",
    "read_events_file",
    "redact",
    "redact_obj",
    "render_factory",
    "render_ledger",
    "render_status",
    "resolve_state_dir",
    "should_color",
    "strip_control",
]
