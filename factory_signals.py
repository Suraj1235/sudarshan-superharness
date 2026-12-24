#!/usr/bin/env python3
"""Signal routing for the Sudarshan factory controller.

``SignalRouter`` finds ``[SYSTEM: <NAME>]`` signals in three places and
dispatches each one, once, to the controller method named by the host
contract's signal registry (``platform_harness.load_signal_registry``):

* worker output: the log of every factory worker (``scan_worker_log``);
* legacy output: any text produced by taskmanager-style tools (``scan_text``);
* the blackboard event log ``enterprise_state/EVENTS.jsonl`` written by
  ``TaskWorkspace.emit`` (taskmanager, heartbeat, observer and the controller
  itself), tailed by byte offset (``scan_events``).

Rules:

* Every signal becomes a ``SignalRecord`` handed to ``on_record`` (the
  controller stores it in ``controller_state.signals`` and its event log).
* Unknown or unregistered signals are recorded with ``handler: None`` and are
  never fatal. Handler exceptions are recorded as the outcome.
* Deduplication: each signal has a key built from its source and byte offset
  (plus a short hash of the line). Handled keys and per-source offsets are
  part of ``to_state()`` so a restarted controller never handles a signal
  twice.
* Trust: worker logs are produced by worker code, but model text can leak into
  them (tracebacks, provider errors). Only ``WORKER_SIGNALS`` dispatch from a
  worker log; anything else is recorded as ignored. Handlers re-check the
  controller's own state before doing anything consequential, because model
  commands can write to the shared workspace, including ``EVENTS.jsonl``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, Iterable, List, Mapping, Optional

from platform_harness import load_signal_registry, parse_signals


SIGNAL_NAME = re.compile(r"^[A-Z0-9_]{1,64}$")
MAX_HANDLED_KEYS = 5000
MAX_DETAIL_CHARS = 1000
MAX_LINE_BYTES = 1_000_000
EVENTS_SOURCE = "events"

# Signals a worker process may raise from its own log. Everything else seen in
# a worker log is recorded but not dispatched.
WORKER_SIGNALS = frozenset(
    {
        "BUDGET_WARNING",
        "JUDGE_PROBE_READY",
        "PHASE_0_SEARCH_LIMIT_HIT",
        "SEARXNG_OFFLINE",
        "SEARXNG_TIMEOUT",
    }
)


def _utc_now(clock: Callable[[], float]) -> str:
    return datetime.fromtimestamp(clock(), tz=timezone.utc).isoformat()


def _clip(text: object, limit: int = MAX_DETAIL_CHARS) -> str:
    value = "" if text is None else str(text)
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value)
    return value if len(value) <= limit else value[: limit - 3] + "..."


def neutralize(text: object) -> str:
    """Make untrusted text unable to carry a ``[SYSTEM: ...]`` marker."""
    return re.sub(r"\[\s*SYSTEM\s*:", "[SYSTEM-TEXT:", "" if text is None else str(text), flags=re.IGNORECASE)


@dataclass
class SignalRecord:
    signal: str
    detail: str
    source: str
    key: str
    at: str
    handler: Optional[str]
    outcome: Optional[str] = None
    registered: bool = True

    def to_dict(self) -> Dict[str, object]:
        return {
            "at": self.at,
            "signal": self.signal,
            "source": self.source,
            "handler": self.handler,
            "detail": self.detail,
            "outcome": self.outcome,
        }


class SignalRouter:
    """Find, deduplicate, record and dispatch ``[SYSTEM: ...]`` signals."""

    def __init__(
        self,
        handlers: object,
        *,
        events_path: Optional[str] = None,
        registry: Optional[Mapping[str, Mapping[str, object]]] = None,
        on_record: Optional[Callable[[SignalRecord], None]] = None,
        state: Optional[Mapping[str, object]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.handlers = handlers
        self.events_path = events_path
        self.registry: Dict[str, Dict[str, object]] = {
            str(name): dict(entry) for name, entry in (registry or load_signal_registry()).items()
        }
        self.on_record = on_record
        self.clock = clock
        self._offsets: Dict[str, int] = {}
        self._handled: "OrderedDict[str, None]" = OrderedDict()
        if state:
            offsets = state.get("offsets")
            if isinstance(offsets, dict):
                self._offsets = {
                    str(key): int(value)
                    for key, value in offsets.items()
                    if isinstance(value, int) and not isinstance(value, bool) and value >= 0
                }
            handled = state.get("handled")
            if isinstance(handled, list):
                for key in handled[-MAX_HANDLED_KEYS:]:
                    if isinstance(key, str):
                        self._handled[key] = None

    # -- registry -------------------------------------------------------------
    def handler_for(self, name: str) -> Optional[str]:
        entry = self.registry.get(name)
        handler = entry.get("handler") if isinstance(entry, dict) else None
        return handler if isinstance(handler, str) and handler else None

    def handler_names(self) -> List[str]:
        return sorted({handler for name in self.registry if (handler := self.handler_for(name))})

    # -- state ------------------------------------------------------------------
    def to_state(self) -> Dict[str, object]:
        return {"offsets": dict(self._offsets), "handled": list(self._handled)[-MAX_HANDLED_KEYS:]}

    def offset(self, source: str) -> int:
        return self._offsets.get(source, 0)

    def _remember(self, key: str) -> None:
        self._handled[key] = None
        while len(self._handled) > MAX_HANDLED_KEYS:
            self._handled.popitem(last=False)

    # -- dispatch ---------------------------------------------------------------
    def dispatch(
        self,
        name: str,
        detail: str = "",
        *,
        source: str,
        key: Optional[str] = None,
        trusted: bool = True,
    ) -> Optional[SignalRecord]:
        """Record and dispatch one signal; returns None when ``key`` was already handled."""
        signal = str(name or "").strip().upper()
        key = key or f"{source}:{signal}:{hashlib.sha1(str(detail).encode('utf-8', 'replace')).hexdigest()[:12]}"
        if key in self._handled:
            return None
        self._remember(key)
        handler = self.handler_for(signal) if SIGNAL_NAME.match(signal) else None
        record = SignalRecord(
            signal=_clip(signal, 64) or "?",
            detail=_clip(detail),
            source=_clip(source, 120),
            key=key,
            at=_utc_now(self.clock),
            handler=handler,
            registered=signal in self.registry,
        )
        if not record.registered:
            record.outcome = "unregistered signal: recorded only"
        elif handler is None:
            record.outcome = "registered without a handler: recorded only"
        elif not trusted:
            record.outcome = "ignored: this signal is not accepted from worker output"
        else:
            method = getattr(self.handlers, handler, None)
            if not callable(method):
                record.outcome = f"no controller method named {handler}"
            else:
                try:
                    outcome = method(record)
                    record.outcome = _clip(outcome if outcome is not None else "handled", 300)
                except Exception as exc:  # a handler problem never stops the controller
                    record.outcome = _clip(f"handler error: {type(exc).__name__}: {exc}", 300)
        if self.on_record is not None:
            try:
                self.on_record(record)
            except Exception:
                pass
        return record

    # -- sources ----------------------------------------------------------------
    def scan_text(
        self,
        text: str,
        *,
        source: str,
        base_offset: int = 0,
        trusted: bool = True,
    ) -> List[SignalRecord]:
        """Dispatch every signal found in ``text`` (lines are keyed by their byte offset)."""
        records: List[SignalRecord] = []
        offset = int(base_offset)
        for line in str(text or "").splitlines(keepends=True):
            line_offset = offset
            offset += len(line.encode("utf-8", errors="replace"))
            for index, (name, detail) in enumerate(parse_signals(line)):
                digest = hashlib.sha1(line.encode("utf-8", "replace")).hexdigest()[:10]
                key = f"{source}:{line_offset}:{index}:{digest}"
                record = self.dispatch(name, detail, source=source, key=key, trusted=trusted)
                if record is not None:
                    records.append(record)
        return records

    def scan_worker_log(self, agent_id: str, text: str, start_offset: int) -> List[SignalRecord]:
        """Dispatch signals from complete lines of a worker log chunk starting at ``start_offset``.

        Only the complete lines are consumed; the stored offset advances past
        the last newline so a half-written line is read again next time.
        """
        source = f"worker:{agent_id}"
        data = str(text or "")
        cut = data.rfind("\n")
        if cut < 0:
            return []
        complete = data[: cut + 1]
        records: List[SignalRecord] = []
        offset = int(start_offset)
        for line in complete.splitlines(keepends=True):
            line_offset = offset
            offset += len(line.encode("utf-8", errors="replace"))
            for index, (name, detail) in enumerate(parse_signals(line)):
                key = f"{source}:{line_offset}:{index}"
                record = self.dispatch(
                    name, detail, source=source, key=key, trusted=name.upper() in WORKER_SIGNALS
                )
                if record is not None:
                    records.append(record)
        self._offsets[source] = offset
        return records

    def scan_events(self) -> List[SignalRecord]:
        """Tail ``EVENTS.jsonl`` from the stored offset and dispatch new signals."""
        path = self.events_path
        if not path or not os.path.isfile(path):
            return []
        start = self._offsets.get(EVENTS_SOURCE, 0)
        try:
            size = os.path.getsize(path)
        except OSError:
            return []
        if size < start:  # truncated or replaced: start over (line hashes keep keys distinct)
            start = 0
        if size == start:
            return []
        try:
            with open(path, "rb") as handle:
                handle.seek(start)
                chunk = handle.read(size - start)
        except OSError:
            return []
        cut = chunk.rfind(b"\n")
        if cut < 0:
            return []
        records: List[SignalRecord] = []
        offset = start
        for raw in chunk[: cut + 1].splitlines(keepends=True):
            line_offset = offset
            offset += len(raw)
            if len(raw) > MAX_LINE_BYTES or not raw.strip():
                continue
            try:
                entry = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            name = entry.get("signal")
            if not isinstance(name, str) or not SIGNAL_NAME.match(name.strip()):
                continue
            origin = _clip(entry.get("source") or "unknown", 60)
            digest = hashlib.sha1(raw).hexdigest()[:12]
            record = self.dispatch(
                name.strip(),
                _clip(entry.get("detail")),
                source=f"{EVENTS_SOURCE}:{origin}",
                key=f"{EVENTS_SOURCE}:{line_offset}:{digest}",
            )
            if record is not None:
                records.append(record)
        self._offsets[EVENTS_SOURCE] = offset
        return records


def registry_handlers(registry: Optional[Mapping[str, Mapping[str, object]]] = None) -> List[str]:
    """Every handler name referenced by the signal registry."""
    names = set()
    for entry in (registry or load_signal_registry()).values():
        handler = entry.get("handler") if isinstance(entry, Mapping) else None
        if isinstance(handler, str) and handler:
            names.add(handler)
    return sorted(names)


def missing_handlers(handlers: object, names: Iterable[str]) -> List[str]:
    return sorted(name for name in names if not callable(getattr(handlers, name, None)))


__all__ = [
    "SignalRecord",
    "SignalRouter",
    "WORKER_SIGNALS",
    "missing_handlers",
    "neutralize",
    "registry_handlers",
]
