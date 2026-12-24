#!/usr/bin/env python3
"""Account-level spend ledger shared by every Sudarshan run and role.

The ledger is one JSON file, normally outside any workspace. Callers reserve
a worst-case amount before each provider attempt and commit the actual cost
afterwards, so concurrent runs can never jointly pass the cap.

* Cross-process safety: every operation is a read-modify-write under an
  exclusive lock file (``<path>.lock``, ``O_EXCL`` with stale-lock recovery)
  followed by an atomic replace of the ledger file.
* The cap is stored in the file on first use. Opening the ledger later with a
  different cap raises ``ValueError`` unless ``raise_cap=True`` (only the
  operator-facing CLI passes it). ``cap_usd=None`` uses the stored cap.
* Reservations older than ``reservation_ttl_seconds`` count as spent at their
  full amount (a crashed caller never under-counts). A late commit corrects
  the expired amount to the actual cost.
* Amounts are ``Decimal`` and are stored as decimal strings.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Callable, Dict, Optional

from run_lease import ExclusiveLockFile, write_json_atomic


LEDGER_SCHEMA_VERSION = 1
_MAX_RECENT = 200
_MAX_EXPIRED = 500
_PROCESS_LOCKS: Dict[str, threading.Lock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


class BudgetExhausted(RuntimeError):
    """A reservation would take the ledger past its cap."""


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number")
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"{name} must be a number") from None
    if not result.is_finite() or result < 0:
        raise ValueError(f"{name} must be finite and non-negative")
    return result


def _stored_decimal(value: object) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("spend ledger contains an invalid amount") from None
    if not result.is_finite():
        raise ValueError("spend ledger contains an invalid amount")
    return result


def _clean_details(details: object) -> Dict[str, object]:
    if not isinstance(details, dict):
        return {}
    cleaned: Dict[str, object] = {}
    for key, value in list(details.items())[:20]:
        name = str(key)[:64]
        if isinstance(value, Decimal):
            cleaned[name] = str(value)
        elif isinstance(value, bool) or value is None or isinstance(value, int):
            cleaned[name] = value
        elif isinstance(value, float):
            cleaned[name] = value if value == value and abs(value) != float("inf") else None
        else:
            cleaned[name] = str(value)[:200]
    return cleaned


def _process_lock(path: str) -> threading.Lock:
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(path)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[path] = lock
        return lock


class SpendLedger:
    """Reserve, commit and release provider spend against one shared cap."""

    def __init__(
        self,
        path: str,
        cap_usd: Optional[Decimal] = None,
        *,
        clock: Callable[[], float] = time.time,
        reservation_ttl_seconds: float = 1800.0,
        raise_cap: bool = False,
        lock_timeout_seconds: float = 60.0,
        stale_lock_seconds: float = 30.0,
    ) -> None:
        if not path:
            raise ValueError("ledger path is required")
        self.path = os.path.abspath(path)
        self.clock = clock
        if not (float(reservation_ttl_seconds) > 0):
            raise ValueError("reservation_ttl_seconds must be positive")
        self.reservation_ttl_seconds = float(reservation_ttl_seconds)
        self.lock_timeout_seconds = float(lock_timeout_seconds)
        self.stale_lock_seconds = float(stale_lock_seconds)
        requested_cap = None if cap_usd is None else _decimal(cap_usd, "cap_usd")

        def configure(data: Dict[str, object]) -> None:
            stored = data.get("cap_usd")
            stored_cap = None if stored is None else _stored_decimal(stored)
            if requested_cap is None:
                return
            if stored_cap is None and not data.get("cap_set"):
                data["cap_usd"] = str(requested_cap)
                data["cap_set"] = True
                return
            if stored_cap != requested_cap:
                if not raise_cap:
                    raise ValueError(
                        f"spend ledger cap is ${stored_cap if stored_cap is not None else 'unlimited'}"
                        f"; refusing to change it to ${requested_cap} without raise_cap"
                    )
                data["cap_usd"] = str(requested_cap)
                data["cap_set"] = True

        self._transaction(configure)

    # -- storage -----------------------------------------------------------
    def _timestamp(self) -> str:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc).isoformat()

    def _new_data(self) -> Dict[str, object]:
        now = self._timestamp()
        return {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "cap_usd": None,
            "cap_set": False,
            "created_at": now,
            "updated_at": now,
            "spent_usd": "0",
            "calls": 0,
            "reservations": {},
            "expired": {},
            "by_run": {},
            "by_label": {},
            "recent": [],
        }

    def _load(self) -> Dict[str, object]:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                raw = handle.read()
        except FileNotFoundError:
            return self._new_data()
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            raise ValueError(f"spend ledger is corrupt: {self.path}") from None
        if not isinstance(data, dict) or data.get("schema_version") != LEDGER_SCHEMA_VERSION:
            raise ValueError(f"unsupported spend ledger format: {self.path}")
        for key, default in (
            ("reservations", {}),
            ("expired", {}),
            ("by_run", {}),
            ("by_label", {}),
            ("recent", []),
        ):
            if not isinstance(data.get(key), type(default)):
                data[key] = default
        _stored_decimal(data.get("spent_usd", "0"))
        return data

    def _transaction(self, operation: Callable[[Dict[str, object]], object]) -> object:
        with _process_lock(self.path):
            with ExclusiveLockFile(
                self.path + ".lock",
                timeout_seconds=self.lock_timeout_seconds,
                stale_seconds=self.stale_lock_seconds,
            ):
                data = self._load()
                self._expire(data)
                failure: Optional[BaseException] = None
                try:
                    result = operation(data)
                except BudgetExhausted as exc:
                    failure, result = exc, None
                data["updated_at"] = self._timestamp()
                write_json_atomic(self.path, data)
                if failure is not None:
                    raise failure
                return result

    # -- accounting helpers ---------------------------------------------------
    @staticmethod
    def _bucket_add(data: Dict[str, object], key: str, name: str, amount: Decimal, calls: int) -> None:
        buckets = data[key]
        bucket = buckets.get(name)
        if not isinstance(bucket, dict):
            bucket = {"spent_usd": "0", "calls": 0}
        bucket["spent_usd"] = str(_stored_decimal(bucket.get("spent_usd", "0")) + amount)
        bucket["calls"] = max(0, int(bucket.get("calls", 0) or 0) + calls)
        buckets[name] = bucket

    def _apply(self, data: Dict[str, object], run_id: str, label: str, amount: Decimal, calls: int) -> None:
        data["spent_usd"] = str(_stored_decimal(data.get("spent_usd", "0")) + amount)
        data["calls"] = max(0, int(data.get("calls", 0) or 0) + calls)
        self._bucket_add(data, "by_run", run_id, amount, calls)
        self._bucket_add(data, "by_label", label, amount, calls)

    def _expire(self, data: Dict[str, object]) -> None:
        now = self.clock()
        reservations = data["reservations"]
        expired = data["expired"]
        for reservation_id in list(reservations):
            reservation = reservations[reservation_id]
            try:
                expires_at = float(reservation.get("expires_at", 0))
            except (AttributeError, TypeError, ValueError):
                expires_at = 0.0
            if expires_at > now:
                continue
            reservations.pop(reservation_id)
            amount = _stored_decimal(reservation.get("amount_usd", "0"))
            run_id = str(reservation.get("run_id", "unknown"))
            label = str(reservation.get("label", ""))
            self._apply(data, run_id, label, amount, 1)
            expired[reservation_id] = {
                "amount_usd": str(amount),
                "run_id": run_id,
                "label": label,
                "expired_at": now,
            }
        if len(expired) > _MAX_EXPIRED:
            ordered = sorted(expired.items(), key=lambda item: float(item[1].get("expired_at", 0)))
            data["expired"] = dict(ordered[-_MAX_EXPIRED:])

    @staticmethod
    def _reserved(data: Dict[str, object]) -> Decimal:
        total = Decimal(0)
        for reservation in data["reservations"].values():
            total += _stored_decimal(reservation.get("amount_usd", "0"))
        return total

    def _remember(self, data: Dict[str, object], record: Dict[str, object]) -> None:
        recent = data["recent"]
        recent.append(record)
        if len(recent) > _MAX_RECENT:
            del recent[: len(recent) - _MAX_RECENT]

    # -- public API ----------------------------------------------------------
    def reserve(self, *, run_id: str, label: str, amount_usd: Decimal) -> str:
        """Reserve ``amount_usd`` or raise ``BudgetExhausted``.

        Raises when spent + live reservations + amount would exceed the cap.
        """
        amount = _decimal(amount_usd, "amount_usd")
        run_name = str(run_id or "unknown")[:200]
        label_name = str(label or "")[:200]

        def operation(data: Dict[str, object]) -> str:
            spent = _stored_decimal(data.get("spent_usd", "0"))
            reserved = self._reserved(data)
            cap_value = data.get("cap_usd")
            if cap_value is not None:
                cap = _stored_decimal(cap_value)
                if spent + reserved + amount > cap:
                    raise BudgetExhausted(
                        f"ledger cap reached: spent ${spent} + reserved ${reserved} + "
                        f"requested ${amount} > cap ${cap}"
                    )
            reservation_id = f"res_{uuid.uuid4().hex}"
            now = self.clock()
            data["reservations"][reservation_id] = {
                "run_id": run_name,
                "label": label_name,
                "amount_usd": str(amount),
                "created_at": now,
                "expires_at": now + self.reservation_ttl_seconds,
            }
            return reservation_id

        return str(self._transaction(operation))

    def commit(self, reservation_id: str, *, actual_usd: Decimal, details: Dict[str, object]) -> None:
        """Record the actual cost of a reserved call and drop the reservation.

        An unknown reservation id is recorded as new spend so a reset or
        damaged ledger never under-counts.
        """
        actual = _decimal(actual_usd, "actual_usd")
        clean = _clean_details(details)

        def operation(data: Dict[str, object]) -> None:
            reservation = data["reservations"].pop(reservation_id, None)
            expired = data["expired"].pop(reservation_id, None)
            if isinstance(reservation, dict):
                run_id = str(reservation.get("run_id", "unknown"))
                label = str(reservation.get("label", ""))
                reserved = _stored_decimal(reservation.get("amount_usd", "0"))
                self._apply(data, run_id, label, actual, 1)
            elif isinstance(expired, dict):
                run_id = str(expired.get("run_id", "unknown"))
                label = str(expired.get("label", ""))
                reserved = _stored_decimal(expired.get("amount_usd", "0"))
                self._apply(data, run_id, label, actual - reserved, 0)
            else:
                run_id = str(clean.get("run_id") or "unknown")
                label = str(clean.get("label") or "")
                reserved = Decimal(0)
                self._apply(data, run_id, label, actual, 1)
            self._remember(
                data,
                {
                    "reservation_id": str(reservation_id)[:80],
                    "run_id": run_id,
                    "label": label,
                    "reserved_usd": str(reserved),
                    "actual_usd": str(actual),
                    "at": self._timestamp(),
                    "details": clean,
                },
            )

        self._transaction(operation)

    def release(self, reservation_id: str) -> None:
        """Drop a reservation whose call never happened."""

        def operation(data: Dict[str, object]) -> None:
            if data["reservations"].pop(reservation_id, None) is not None:
                return
            expired = data["expired"].pop(reservation_id, None)
            if isinstance(expired, dict):
                amount = _stored_decimal(expired.get("amount_usd", "0"))
                self._apply(
                    data,
                    str(expired.get("run_id", "unknown")),
                    str(expired.get("label", "")),
                    -amount,
                    -1,
                )

        self._transaction(operation)

    def summary(self) -> Dict[str, object]:
        """Return totals as JSON-friendly floats.

        Keys: ``cap_usd``, ``spent_usd``, ``reserved_usd``, ``remaining_usd``,
        ``calls``, ``by_run``, ``by_label`` and ``live_reservations``.
        """

        def operation(data: Dict[str, object]) -> Dict[str, object]:
            spent = _stored_decimal(data.get("spent_usd", "0"))
            reserved = self._reserved(data)
            cap_value = data.get("cap_usd")
            cap = None if cap_value is None else _stored_decimal(cap_value)
            remaining = None if cap is None else max(Decimal(0), cap - spent - reserved)

            def buckets(key: str) -> Dict[str, Dict[str, object]]:
                result: Dict[str, Dict[str, object]] = {}
                for name, bucket in data[key].items():
                    if isinstance(bucket, dict):
                        result[name] = {
                            "spent_usd": float(_stored_decimal(bucket.get("spent_usd", "0"))),
                            "calls": int(bucket.get("calls", 0) or 0),
                        }
                return result

            return {
                "cap_usd": None if cap is None else float(cap),
                "spent_usd": float(spent),
                "reserved_usd": float(reserved),
                "remaining_usd": None if remaining is None else float(remaining),
                "calls": int(data.get("calls", 0) or 0),
                "by_run": buckets("by_run"),
                "by_label": buckets("by_label"),
                "live_reservations": len(data["reservations"]),
            }

        return dict(self._transaction(operation))  # type: ignore[arg-type]


__all__ = ["BudgetExhausted", "LEDGER_SCHEMA_VERSION", "SpendLedger"]
