#!/usr/bin/env python3
"""Lifecycle watchdog for Sudarshan workspaces (the six HEARTBEAT.md checks).

Library use::

    daemon = HeartbeatDaemon(workspace, host=my_host)   # host implements HostHooks
    for result in daemon.run_once():                    # one cycle, all six checks
        print(result["check"], result["action"], result["detail"])

Checks, in order: ``zombie_prune``, ``heartbeat_touch``, ``relay_baton``,
``budget``, ``hourly_status``, ``phase_timeout``.  Each returns
``{"check", "action", "detail"}``; a failing check reports ``action: "error"``
and never stops the others.  Signals go to ``enterprise_state/EVENTS.jsonl``
and are echoed as ``[SYSTEM: <NAME>]`` lines.  Blackboard updates are merged under
its lock and never replace a higher-priority status (see
``taskmanager.STATUS_RANK``).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Protocol

from taskmanager import (
    MAX_PHASE_0_DURATION_SECONDS,
    Phase,
    ResumeLockBusy,
    StateManager,
    TaskWorkspace,
    locked_path,
)

DEFAULT_POLL_INTERVAL = 30
RELAY_WAIT_SECONDS = 30
RELAY_MAX_ATTEMPTS = 3
HOURLY_INTERVAL_SECONDS = 3600
STATE_FILENAME = ".heartbeat_state.json"
TERMINAL_AGENT_STATES = frozenset(
    {"done", "failed", "killed", "exited", "stopped", "completed", "dead", "finished", "error"}
)


class HostHooks(Protocol):
    """Host capabilities used by the heartbeat and the observer.

    ``respawn_orchestrator(payload: str) -> bool`` is optional; hosts without
    it get a ``RELAY_BATON`` event instead of an automatic respawn.
    """

    def list_subagents(self) -> List[Dict[str, object]]: ...

    def kill_subagent(self, agent_id: str) -> bool: ...

    def kill_all_subagents(self) -> int: ...


def is_active_orchestrator(agent: object) -> bool:
    """An agent whose role/kind/name mentions 'orchestrator' or 'controller' and is not finished."""
    if not isinstance(agent, dict):
        return False
    label = " ".join(str(agent.get(key) or "") for key in ("role", "kind", "type", "name")).lower()
    if "orchestrator" not in label and "controller" not in label:
        return False
    return str(agent.get("status") or "running").strip().lower() not in TERMINAL_AGENT_STATES


def active_orchestrators(host: Optional[HostHooks]) -> Optional[List[Dict[str, object]]]:
    """Active orchestrators listed by the host, or None without a usable host."""
    if host is None:
        return None
    try:
        agents = host.list_subagents()
    except Exception:  # host hooks are untrusted
        return None
    if not isinstance(agents, list):
        return None
    return [agent for agent in agents if is_active_orchestrator(agent)]


def _result(check: str, action: str, detail: str) -> Dict[str, object]:
    return {"check": check, "action": action, "detail": detail}


class HeartbeatDaemon:
    CHECKS = ("zombie_prune", "heartbeat_touch", "relay_baton", "budget", "hourly_status", "phase_timeout")

    def __init__(self, workspace_root: str, host: Optional[HostHooks] = None, *,
                 poll_interval: int = DEFAULT_POLL_INTERVAL,
                 echo: Optional[Callable[[str], None]] = print) -> None:
        if isinstance(host, (int, float)) and not isinstance(host, bool):
            poll_interval, host = int(host), None  # legacy HeartbeatDaemon(root, poll_interval)
        self.workspace_root = os.path.abspath(workspace_root)
        self.host = host
        self.poll_interval = poll_interval
        self._echo = echo
        self.enterprise_state = os.path.join(self.workspace_root, "enterprise_state")
        self.swarm_lock = os.path.join(self.workspace_root, ".swarm_lock")
        self.blackboard = os.path.join(self.enterprise_state, "BLACKBOARD_STATUS.json")
        self.strike_ledger = os.path.join(self.enterprise_state, "STRIKE_LEDGER.json")
        self.baton_state = os.path.join(self.enterprise_state, "BATON_STATE.json")
        self.state_path = os.path.join(self.enterprise_state, STATE_FILENAME)

    # ── helpers ──────────────────────────────────────────────────
    def _say(self, text: str) -> None:
        if self._echo is None:
            return
        try:
            self._echo(text)
        except UnicodeEncodeError:
            self._echo(text.encode("ascii", errors="replace").decode("ascii"))

    def _workspace(self, now: int) -> TaskWorkspace:
        return TaskWorkspace(self.workspace_root, clock=lambda: float(now), echo=None)

    def _signal(self, ws: TaskWorkspace, signal: str, detail: str) -> None:
        ws.emit(signal, detail, source="heartbeat", quiet=True)
        self._say(f"[SYSTEM: {signal}] {detail}")

    def _state(self) -> Dict[str, Any]:
        data = StateManager.read_json(self.state_path, default={})
        return data if isinstance(data, dict) else {}

    def _save_state(self, **updates: Any) -> None:
        if not os.path.isdir(self.enterprise_state):
            return  # not a workspace: keep throttles in memory only

        def mutate(state: Dict[str, Any]) -> Dict[str, Any]:
            state = state if isinstance(state, dict) else {}
            state.update(updates)
            return state
        StateManager.update_json(self.state_path, mutate, default={})

    @staticmethod
    def _now(now: Optional[int]) -> int:
        return int(time.time()) if now is None else int(now)

    # ── Check 1: zombie prune ────────────────────────────────────
    def check_zombie_prune(self, now: Optional[int] = None) -> Dict[str, object]:
        now = self._now(now)
        ws = self._workspace(now)
        lock = ws._read_lock()
        if lock is None:
            return _result("zombie_prune", "none", "no .swarm_lock")
        phase = lock.get("phase")
        age = ws.lock_age(lock, now)
        grace = ws.phase_grace(phase)
        if age <= grace:
            return _result("zombie_prune", "none", f"lock age {int(age)}s within the {grace}s grace for {phase}")
        if active_orchestrators(self.host):
            return _result("zombie_prune", "skipped",
                           f"lock is {int(age)}s old but the host lists an active orchestrator")
        killed: Optional[int] = None
        if self.host is not None:
            try:
                killed = int(self.host.kill_all_subagents())
            except Exception as error:  # host hooks are untrusted
                return _result("zombie_prune", "kill_failed",
                               f"kill_all_subagents failed ({error}); .swarm_lock kept for the next cycle")
        removed = False
        with locked_path(self.swarm_lock):
            current = ws._read_lock()
            if current is not None and ws.lock_age(current, now) > ws.phase_grace(current.get("phase")):
                os.remove(self.swarm_lock)
                removed = True
        if not removed:
            return _result("zombie_prune", "none", "lock was refreshed while pruning")
        age_text = "unknown" if age == float("inf") else f"{int(age)}s"
        killed_text = "no host: nothing killed" if killed is None else f"killed {killed} agent(s)"
        detail = f"Zombie swarm pruned after {age_text} inactivity (phase: {phase}); {killed_text}"
        ws.emit("ZOMBIE_PRUNED", detail, source="heartbeat", quiet=True)
        self._say(f"[HEARTBEAT] {detail}")
        return _result("zombie_prune", "pruned", detail)

    # ── Check 2: heartbeat touch ─────────────────────────────────
    def check_heartbeat_touch(self, now: Optional[int] = None) -> Dict[str, object]:
        now = self._now(now)
        ws = self._workspace(now)
        if ws._read_lock() is None:
            return _result("heartbeat_touch", "none", "no .swarm_lock")
        orchestrators = active_orchestrators(self.host)
        if orchestrators is None:
            return _result("heartbeat_touch", "skipped", "no host to list agents")
        if not orchestrators:
            return _result("heartbeat_touch", "none", "no active orchestrator listed")
        ws.touch()
        ids = ", ".join(str(agent.get("agent_id") or agent.get("id") or "?") for agent in orchestrators)
        return _result("heartbeat_touch", "touched", f"active orchestrator(s): {ids}")

    # ── Check 3: relay-baton watchdog ────────────────────────────
    def check_relay_baton(self, now: Optional[int] = None) -> Dict[str, object]:
        now = self._now(now)
        ws = self._workspace(now)
        if ws._read_lock() is None:
            return _result("relay_baton", "none", "no .swarm_lock")
        baton = StateManager.read_json(self.baton_state, default={})
        baton = baton if isinstance(baton, dict) else {}
        if baton.get("status") != "RELAY_PENDING":
            return _result("relay_baton", "none", f"baton {baton.get('status', 'IDLE')}")
        meta = baton.get("metadata") if isinstance(baton.get("metadata"), dict) else {}
        since = meta.get("relay_pending_since")
        if not isinstance(since, (int, float)) or isinstance(since, bool):
            try:
                since = os.path.getmtime(self.baton_state)
            except OSError:
                since = now
        last_attempt = meta.get("relay_watchdog_at")
        reference = max(float(since), float(last_attempt) if isinstance(last_attempt, (int, float)) else 0.0)
        waited = int(now - reference)
        if waited <= RELAY_WAIT_SECONDS:
            return _result("relay_baton", "waiting", f"RELAY_PENDING for {waited}s (watchdog fires after {RELAY_WAIT_SECONDS}s)")
        attempts = meta.get("relay_watchdog_attempts")
        attempts = attempts if isinstance(attempts, int) and attempts >= 0 else 0
        if attempts >= RELAY_MAX_ATTEMPTS:
            return _result("relay_baton", "exhausted",
                           f"{attempts} relay attempts made; waiting for a host or L1 to run --resume")
        if active_orchestrators(self.host):
            return _result("relay_baton", "none", "an orchestrator is active; the relay is in progress")
        board = StateManager.read_json(self.blackboard, default={})
        if isinstance(board, dict) and board.get("status") == "BLOCKED_AWAITING_HUMAN":
            return _result("relay_baton", "blocked", "baton is pending but the swarm awaits human input")

        def record_attempt(state: Dict[str, Any]) -> None:
            state["metadata"]["relay_watchdog_at"] = now
            state["metadata"]["relay_watchdog_attempts"] = attempts + 1
        ws._update_baton(record_attempt)
        self._signal(ws, "RELAY_BATON",
                     f"Relay-Baton dropped: RELAY_PENDING for {waited}s with no active orchestrator")
        respawn = getattr(self.host, "respawn_orchestrator", None) if self.host is not None else None
        if not callable(respawn):
            return _result("relay_baton", "signaled", "emitted RELAY_BATON; the host has no respawn_orchestrator")
        try:
            outcome = ws.resume(respawn=respawn, consume_human_input=False)
        except ResumeLockBusy:
            return _result("relay_baton", "busy", "another --resume holds .resume_lock")
        if outcome["status"] == "resumed":
            self._say(f"[HEARTBEAT] Relay-Baton dropped. Respawned Orchestrator (relay #{outcome['relay_count']}).")
            return _result("relay_baton", "respawned", f"orchestrator respawned (relay #{outcome['relay_count']})")
        return _result("relay_baton", "respawn_failed", f"resume returned {outcome['status']}")

    # ── Check 4: budget watchdog ─────────────────────────────────
    def check_budget(self, now: Optional[int] = None) -> Dict[str, object]:
        now = self._now(now)
        ws = self._workspace(now)
        previous = self._state().get("budget_state")
        try:
            budget = ws.check_budget(emit=False)
        except Exception as error:  # fail-safe: warn instead of silently skipping enforcement
            detail = f"Budget enforcement unavailable: {error}"
            if previous != "ERROR":
                self._signal(ws, "BUDGET_WARNING", detail)
                self._save_state(budget_state="ERROR")
            return _result("budget", "error", detail)
        spend = f"${budget['spend_usd']:.2f} of ${budget['max_session_usd']:.2f}"
        if budget["status"] == "EXCEEDED":
            killed = None
            if self.host is not None:
                try:
                    killed = int(self.host.kill_all_subagents())
                except Exception as error:  # host hooks are untrusted
                    killed = f"failed ({error})"
            lock = ws._read_lock()
            halted_now = False
            if lock is not None and lock.get("phase") != Phase.HALTED.value:
                ws.update_phase(Phase.HALTED.value)
                halted_now = True
            if previous == "EXCEEDED" and not halted_now:
                return _result("budget", "already_halted", f"budget still exceeded ({spend}); killed {killed}")
            ws.merge_blackboard({"blocker_type": "budget", "blocker_description": "Session budget exceeded"},
                                status="BUDGET_EXCEEDED", event="[SYSTEM: BUDGET_EXCEEDED]")
            if os.path.exists(self.baton_state) or lock is not None:
                ws.serialize_baton("HALTED", "budget_exceeded")
            self._signal(ws, "BUDGET_EXCEEDED", f"{spend}; hard kill: workers killed {killed}; swarm halted")
            self._save_state(budget_state="EXCEEDED")
            return _result("budget", "halted", f"budget exceeded ({spend}); killed {killed}")
        if budget["status"] == "WARNING":
            if previous == "WARNING":
                return _result("budget", "warning_active", f"{budget['percent']}% used ({spend})")
            reason = ("exceeded; hard_kill_on_exceed is false" if budget["exceeded"]
                      else f"{budget['percent']}% of budget used")
            ws.merge_blackboard({"blocker_type": "budget", "blocker_description": "Session budget approaching limit"},
                                status="BUDGET_WARNING", event="[SYSTEM: BUDGET_WARNING]")
            self._signal(ws, "BUDGET_WARNING", f"{reason} ({spend})")
            self._save_state(budget_state="WARNING")
            return _result("budget", "warned", f"{reason} ({spend})")
        if previous != "OK":
            self._save_state(budget_state="OK")
        return _result("budget", "ok", f"{budget['percent']}% used ({spend})")

    # ── Check 5: hourly status ───────────────────────────────────
    def check_hourly_status(self, now: Optional[int] = None) -> Dict[str, object]:
        now = self._now(now)
        ws = self._workspace(now)
        lock = ws._read_lock()
        if lock is None:
            return _result("hourly_status", "none", "no .swarm_lock")
        state = self._state()
        last = state.get("last_hourly_update")
        if not isinstance(last, (int, float)) or isinstance(last, bool):
            created = lock.get("created_at")
            last = created if isinstance(created, int) and not isinstance(created, bool) else now
        elapsed = now - int(last)
        if elapsed < HOURLY_INTERVAL_SECONDS:
            return _result("hourly_status", "not_due", f"next update in {HOURLY_INTERVAL_SECONDS - elapsed}s")
        snapshot = ws.status()
        dag = snapshot["dag"]
        parts = [
            f"phase={(snapshot['lock'] or {}).get('phase')}",
            f"blackboard={snapshot['blackboard_status']}",
            f"dag={dag['done']}/{dag['total']} done",
            f"strikes={snapshot['strikes']}",
            f"staff={snapshot['active_staff_interventions']}",
            f"cost=${snapshot['session_cost_usd']}",
        ]
        live = StateManager.read_json(ws.live_status, default={})
        stamp = live.get("timestamp") if isinstance(live, dict) else None
        if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
            parts.append("live_status timestamp missing or malformed")
        elif now - stamp > HOURLY_INTERVAL_SECONDS:
            parts.append(f"WARN: no swarm status update for {int(now - stamp)}s (may be stalled)")
        detail = " ".join(parts)
        self._signal(ws, "HOURLY_UPDATE", detail)
        self._save_state(last_hourly_update=now)
        return _result("hourly_status", "emitted", detail)

    # ── Check 6: Phase 0 timeout ─────────────────────────────────
    def check_phase_timeout(self, now: Optional[int] = None) -> Dict[str, object]:
        now = self._now(now)
        ws = self._workspace(now)
        lock = ws._read_lock()
        if lock is None:
            return _result("phase_timeout", "none", "no .swarm_lock")
        if lock.get("phase") != Phase.PHASE_0_RESEARCH.value:
            return _result("phase_timeout", "none", f"phase {lock.get('phase')}")
        created = lock.get("created_at")
        if not isinstance(created, (int, float)) or isinstance(created, bool):
            created = lock.get("last_active_timestamp")
        if not isinstance(created, (int, float)) or isinstance(created, bool):
            return _result("phase_timeout", "none", "lock has no created_at")
        elapsed = int(now - created)
        if elapsed < MAX_PHASE_0_DURATION_SECONDS:
            return _result("phase_timeout", "none", f"Phase 0 running for {elapsed}s")
        key = f"{lock.get('session_id')}:{created}"
        if self._state().get("phase_timeout_signaled") == key:
            return _result("phase_timeout", "already_signaled", f"Phase 0 running for {elapsed}s")
        ws.merge_blackboard({"blocker_type": "phase_timeout", "blocker_description": "Phase 0 exceeded time limit"},
                            status="PHASE_TIMEOUT", event="[SYSTEM: PHASE_TIMEOUT]")
        detail = f"Phase 0 exceeded {MAX_PHASE_0_DURATION_SECONDS}s ({elapsed}s); run --check-gate 0 now"
        self._signal(ws, "PHASE_TIMEOUT", detail)
        self._save_state(phase_timeout_signaled=key)
        return _result("phase_timeout", "timeout", detail)

    # ── loop ─────────────────────────────────────────────────────
    def run_once(self, current_epoch: Optional[int] = None) -> List[Dict[str, object]]:
        """Run all six checks once; a failing check reports ``action: error``."""
        now = self._now(current_epoch)
        results = []
        for name in self.CHECKS:
            try:
                results.append(getattr(self, f"check_{name}")(now))
            except Exception as error:  # one broken check must not stop the others
                results.append(_result(name, "error", f"{type(error).__name__}: {error}"))
        return results

    def run(self) -> None:
        while True:
            self.run_once()
            time.sleep(self.poll_interval)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Sudarshan heartbeat lifecycle daemon")
    parser.add_argument("--workspace", default=os.getcwd(), help="Workspace root")
    parser.add_argument("--interval", type=int, default=DEFAULT_POLL_INTERVAL, help="Poll interval in seconds")
    parser.add_argument("--once", action="store_true", help="Run a single heartbeat cycle and exit")
    parser.add_argument("--json", action="store_true", help="With --once, print the check results as JSON")
    args = parser.parse_args(argv)

    daemon = HeartbeatDaemon(args.workspace, poll_interval=args.interval)
    if args.once:
        results = daemon.run_once()
        if args.json:
            print(json.dumps(results, indent=2))
        return 0
    try:
        daemon.run()
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
