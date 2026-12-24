#!/usr/bin/env python3
"""
SUDARSHAN — Observer Node (L0.5 structural monitor)

Each observation cycle (``run_once``), while a ``.swarm_lock`` exists:

1. Detects real changes in ``enterprise_state/`` using SHA-256 hashes kept in
   ``enterprise_state/.observer_state.json`` between runs.
2. Appends one bullet per cycle to the "Known Issues & Event Log" section of
   ``ARCHITECTURE_STATE.md`` (under that file's lock, atomically).
3. Handles ``BLOCKED_AWAITING_HUMAN`` (HaaS) blocks:
   - ``12_strike`` / ``pm_rejections``: emits ``L1_ESCALATION`` once, never
     resets anything;
   - ``cli_failure`` whose description matches a known brittle CLI pattern:
     resets the consecutive strike counters, sets the baton to
     ``RELAY_PENDING``, emits ``RELAY_BATON`` and touches ``.swarm_lock``;
   - anything else: emits ``L1_ESCALATION`` once.
4. Reports zombie locks; with a host (``HostHooks``) it prunes them the same
   way the heartbeat does.

Usage:
    python3 observer.py --workspace /path/to/workspace
    python3 observer.py --workspace /path/to/workspace --interval 30
    python3 observer.py --once   # single check, then exit (for cron)

Dependencies: Python 3.9+ stdlib only (zero external packages).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from heartbeat_daemon import HeartbeatDaemon, HostHooks
from protocol_assets import load_template_text
from taskmanager import StateManager, TaskWorkspace, locked_path

DEFAULT_POLL_INTERVAL = 30  # seconds
OBSERVER_OWNED_FILES = frozenset({"ARCHITECTURE_STATE.md", "EVENTS.jsonl"})
TRANSIENT_SUFFIXES = (".tmp", ".lock")
STATE_FILENAME = ".observer_state.json"
EVENT_SECTION = re.compile(r"^##\s+Known Issues", re.IGNORECASE)
MAX_ENTRY_CHARS = 1200

# Brittle CLI failures the Observer may clear without a human.  Every pattern
# is word-bounded so "client", "declined" or "incline" never match "cli".
BRITTLE_CLI_PATTERNS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r"\bcommand not found\b",
    r"\bis not recognized as an internal or external command\b",
    r"\bENOENT\b",
    r"\bEACCES\b",
    r"\bpermission denied\b",
    r"\bexec format error\b",
    r"\b(?:unknown|unrecognized|invalid) (?:option|flag|argument|command|subcommand)s?\b",
    r"\bexit(?:ed)?(?: with)? (?:code|status) 127\b",
    r"\bcli\b",
))


def matches_brittle_cli(description: object) -> bool:
    """True when the text matches one of :data:`BRITTLE_CLI_PATTERNS`."""
    return isinstance(description, str) and any(p.search(description) for p in BRITTLE_CLI_PATTERNS)


def insert_event_entry(content: str, entry: str) -> str:
    """Insert ``entry`` at the end of the "## Known Issues & Event Log" section.

    The section ends at the next ``## `` heading or a ``---`` rule (the footer).
    Without the section, a new one is added before the footer rule or at the end.
    """
    newline = "\r\n" if "\r\n" in content else "\n"
    lines = content.split(newline)
    start = next((i for i, line in enumerate(lines) if EVENT_SECTION.match(line.strip())), None)
    if start is None:
        section = ["## Known Issues & Event Log", "", entry, ""]
        footer = None
        for index in range(len(lines) - 1, -1, -1):
            if lines[index].strip() == "---":
                footer = index
                break
        if footer is not None:
            lines[footer:footer] = section
        else:
            while lines and not lines[-1].strip():
                lines.pop()
            lines += ["", *section]
        return newline.join(lines)

    end = len(lines)
    for index in range(start + 1, len(lines)):
        stripped = lines[index].strip()
        if stripped.startswith("## ") or stripped == "---":
            end = index
            break
    insert_at = end
    while insert_at > start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    previous = lines[insert_at - 1].strip()
    block = [entry] if previous.startswith("- ") else ["", entry]
    lines[insert_at:insert_at] = block
    after = insert_at + len(block)
    if after < len(lines) and lines[after].strip():
        lines.insert(after, "")
    return newline.join(lines)


class ObserverNode:
    """The L0.5 escalation tier: observes state and maintains the global map."""

    def __init__(self, workspace_root: str, host: Optional[HostHooks] = None, *,
                 poll_interval: int = DEFAULT_POLL_INTERVAL,
                 echo: Optional[Callable[[str], None]] = print,
                 clock: Callable[[], float] = time.time) -> None:
        if isinstance(host, (int, float)) and not isinstance(host, bool):
            poll_interval, host = int(host), None  # legacy ObserverNode(root, poll_interval)
        self.workspace = os.path.abspath(workspace_root)
        self.host = host
        self.poll_interval = poll_interval
        self._echo = echo
        self._clock = clock
        self.enterprise_state = os.path.join(self.workspace, "enterprise_state")
        self.isolated_tasks = os.path.join(self.workspace, "isolated_tasks")
        self.architecture_state = os.path.join(self.enterprise_state, "ARCHITECTURE_STATE.md")
        self.strike_ledger = os.path.join(self.enterprise_state, "STRIKE_LEDGER.json")
        self.baton_state = os.path.join(self.enterprise_state, "BATON_STATE.json")
        self.blackboard = os.path.join(self.enterprise_state, "BLACKBOARD_STATUS.json")
        self.jira_dag = os.path.join(self.enterprise_state, "JIRA_DAG.json")
        self.swarm_lock = os.path.join(self.workspace, ".swarm_lock")
        self.live_status = os.path.join(self.isolated_tasks, "live_status.json")
        self.state_path = os.path.join(self.enterprise_state, STATE_FILENAME)
        self._file_hashes: Dict[str, str] = {}
        self._hashes_loaded = False
        self._observation_log: List[str] = []

    # ── utility ──────────────────────────────────────────────────
    def _workspace(self) -> TaskWorkspace:
        return TaskWorkspace(self.workspace, clock=self._clock, echo=None)

    def _iso_now(self) -> str:
        return datetime.fromtimestamp(self._clock(), timezone.utc).isoformat()

    def _say(self, text: str) -> None:
        if self._echo is None:
            return
        try:
            self._echo(text)
        except UnicodeEncodeError:
            self._echo(text.encode("ascii", errors="replace").decode("ascii"))

    def _log(self, message: str) -> None:
        entry = f"[{self._iso_now()}] [OBSERVER] {message}"
        self._say(entry)
        self._observation_log.append(entry)

    def _signal(self, ws: TaskWorkspace, signal: str, detail: str) -> None:
        ws.emit(signal, detail, source="observer", quiet=True)
        self._say(f"[SYSTEM: {signal}] {detail}")

    @staticmethod
    def _read_json(path: str) -> Dict[str, Any]:
        data = StateManager.read_json(path, default={})
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _file_hash(path: str) -> Optional[str]:
        digest = hashlib.sha256()
        try:
            with open(path, "rb") as handle:
                for block in iter(lambda: handle.read(65536), b""):
                    digest.update(block)
        except OSError:
            return None
        return digest.hexdigest()

    # ── change detection ─────────────────────────────────────────
    def _load_hashes(self) -> None:
        if self._hashes_loaded:
            return
        self._hashes_loaded = True
        state = self._read_json(self.state_path)
        hashes = state.get("hashes")
        if isinstance(hashes, dict):
            self._file_hashes = {str(k): str(v) for k, v in hashes.items() if isinstance(v, str)}

    def save_hashes(self) -> None:
        """Persist the current file hashes so the next run reports only real changes."""
        StateManager.write_json(self.state_path, {
            "version": 1,
            "updated_at": self._iso_now(),
            "hashes": dict(sorted(self._file_hashes.items())),
        })

    def detect_changes(self) -> List[Dict[str, Optional[str]]]:
        """Compare enterprise_state/ with the remembered hashes (created, modified, deleted)."""
        self._load_hashes()
        changes: List[Dict[str, Optional[str]]] = []
        if not os.path.isdir(self.enterprise_state):
            return changes
        seen = set()
        for root, dirs, files in os.walk(self.enterprise_state):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not d.endswith(".guard"))
            for fname in sorted(files):
                if (fname in OBSERVER_OWNED_FILES or fname.startswith(".")
                        or fname.endswith(TRANSIENT_SUFFIXES)):
                    continue
                fpath = os.path.join(root, fname)
                relative = os.path.relpath(fpath, self.enterprise_state).replace(os.sep, "/")
                new_hash = self._file_hash(fpath)
                if new_hash is None:
                    continue
                seen.add(relative)
                old_hash = self._file_hashes.get(relative)
                if new_hash != old_hash:
                    changes.append({"file": fpath, "basename": fname,
                                    "type": "modified" if old_hash else "created", "hash": new_hash})
                    self._file_hashes[relative] = new_hash
        for relative in sorted(set(self._file_hashes) - seen):
            changes.append({"file": os.path.join(self.enterprise_state, *relative.split("/")),
                            "basename": os.path.basename(relative), "type": "deleted", "hash": None})
            del self._file_hashes[relative]
        return changes

    # ── architecture state ───────────────────────────────────────
    def _describe(self, change: Dict[str, Optional[str]]) -> str:
        name = change["basename"]
        kind = change["type"]
        if kind == "deleted":
            return f"{name} deleted"
        if name == "JIRA_DAG.json":
            dag = self._read_json(self.jira_dag)
            nodes = dag.get("nodes", dag.get("tasks", []))
            if isinstance(nodes, list):
                statuses: Dict[str, int] = {}
                for node in nodes:
                    status = str(node.get("status", "UNKNOWN")) if isinstance(node, dict) else "INVALID"
                    statuses[status] = statuses.get(status, 0) + 1
                breakdown = ", ".join(f"{key} {value}" for key, value in sorted(statuses.items()))
                return f"{name} {kind} ({len(nodes)} nodes; {breakdown or 'no statuses'})"
            if isinstance(nodes, dict):
                return f"{name} {kind} ({len(nodes)} nodes)"
        if name == "STRIKE_LEDGER.json":
            ledger = self._read_json(self.strike_ledger)
            return (f"{name} {kind} ({ledger.get('total_strikes', 0)} strikes, "
                    f"{ledger.get('total_staff_engineer_interventions', 0)} staff interventions)")
        if name == "BATON_STATE.json":
            baton = self._read_json(self.baton_state)
            return f"{name} {kind} ({baton.get('status', 'UNKNOWN')}, relay #{baton.get('relay_count', 0)})"
        if name == "BLACKBOARD_STATUS.json":
            board = self._read_json(self.blackboard)
            return f"{name} {kind} (status {board.get('status', 'UNKNOWN')})"
        return f"{name} {kind}"

    def update_architecture_state(self, changes: List[Dict[str, Optional[str]]]) -> bool:
        """Add one Event Log bullet for ``changes``; returns True when the file was written."""
        if not changes:
            return False
        summary = "; ".join(self._describe(change) for change in changes)
        entry = f"- [{self._iso_now()}] Observer: {summary}"
        if len(entry) > MAX_ENTRY_CHARS:
            entry = entry[: MAX_ENTRY_CHARS - 3] + "..."
        os.makedirs(self.enterprise_state, exist_ok=True)
        with locked_path(self.architecture_state):
            try:
                with open(self.architecture_state, "rb") as handle:
                    raw = handle.read()
            except FileNotFoundError:
                raw = load_template_text("enterprise_state/ARCHITECTURE_STATE.md").encode("utf-8")
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError:
                self._log("ARCHITECTURE_STATE.md is not valid UTF-8; left untouched (fix it by hand)")
                return False
            updated = insert_event_entry(content, entry)
            fd, temp_path = tempfile.mkstemp(dir=self.enterprise_state, prefix=".ARCHITECTURE_STATE.", suffix=".md.tmp")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(updated.encode("utf-8"))
                os.replace(temp_path, self.architecture_state)
            finally:
                try:
                    os.remove(temp_path)
                except FileNotFoundError:
                    pass
        self._log(f"Architecture state updated with {len(changes)} change(s)")
        return True

    # ── HaaS interception ────────────────────────────────────────
    def check_haas_request(self) -> Dict[str, object]:
        """React to BLOCKED_AWAITING_HUMAN; see the module docstring for the branches."""
        board = self._read_json(self.blackboard)
        if board.get("status") != "BLOCKED_AWAITING_HUMAN":
            return {"triggered": False, "action": "none"}
        blocker = board.get("blocker_type")
        description = board.get("blocker_description") or ""
        attempts = board.get("observer_attempts")
        attempts = attempts if isinstance(attempts, int) and not isinstance(attempts, bool) and attempts >= 0 else 0
        ws = self._workspace()
        self._log(f"HaaS block intercepted ({blocker}): {str(description)[:200]}")

        if blocker == "cli_failure" and matches_brittle_cli(description):
            reset = ws.reset_consecutive_strikes(f"brittle CLI failure: {str(description)[:200]}", source="observer")
            now = int(self._clock())

            def relay(baton: Dict[str, Any]) -> None:
                baton["status"] = "RELAY_PENDING"
                baton["metadata"]["relay_pending_since"] = now
                baton["metadata"]["relay_requested_by"] = "observer"
                baton["metadata"].pop("relay_watchdog_at", None)
                baton["metadata"].pop("relay_watchdog_attempts", None)
            ws._update_baton(relay)
            ws.merge_blackboard({
                "resolution": f"Observer cleared a brittle CLI failure after {attempts + 1} attempt(s)",
                "observer_attempts": attempts + 1,
                "escalated_to_l1": False,
                "last_blocker": {"type": blocker, "description": description,
                                 "blocked_since": board.get("blocked_since"), "resolved_at": self._iso_now()},
                "blocker_type": None,
                "blocker_description": None,
                "blocked_since": None,
                "awaiting": None,
            }, status="RESOLVED_BY_OBSERVER", event="[SYSTEM: RELAY_BATON]", force=True)
            ws.touch()
            detail = ("Observer cleared a brittle CLI failure; consecutive strikes reset for "
                      + (", ".join(reset) if reset else "no workers"))
            self._signal(ws, "RELAY_BATON", detail)
            return {"triggered": True, "action": "relay_baton", "blocker_type": blocker, "workers_reset": reset}

        if board.get("escalated_to_l1"):
            return {"triggered": True, "action": "awaiting_human", "blocker_type": blocker}
        if blocker in ("12_strike", "pm_rejections"):
            reason = "macro-breaker blocks are never auto-reset"
        elif blocker == "cli_failure":
            reason = "description matches no known brittle CLI pattern"
        else:
            reason = "this blocker needs a human"
        ws.merge_blackboard({"observer_attempts": attempts + 1, "escalated_to_l1": True,
                             "escalated_at": self._iso_now()},
                            status="BLOCKED_AWAITING_HUMAN", event="[SYSTEM: L1_ESCALATION]", force=True)
        self._signal(ws, "L1_ESCALATION", f"{blocker}: {str(description)[:300]} ({reason})")
        return {"triggered": True, "action": "l1_escalation", "blocker_type": blocker, "reason": reason}

    # ── zombie detection ─────────────────────────────────────────
    def check_zombie_lock(self) -> Dict[str, object]:
        ws = self._workspace()
        lock = ws._read_lock()
        if lock is None:
            return {"zombie": False, "action": "none", "detail": "no .swarm_lock"}
        now = int(self._clock())
        age = ws.lock_age(lock, now)
        phase = lock.get("phase", "phase_0_research")
        grace = ws.phase_grace(phase)
        if age <= grace:
            return {"zombie": False, "action": "none", "detail": f"lock age {int(age)}s"}
        if self.host is None:
            self._log(f"🧟 Zombie lock detected (age: {int(age) if age != float('inf') else '?'}s, "
                      f"phase: {phase}). Flagging for cleanup.")
            return {"zombie": True, "action": "reported", "detail": f"no host; lock older than {grace}s"}
        result = HeartbeatDaemon(self.workspace, self.host, echo=self._echo).check_zombie_prune(now)
        return {"zombie": True, "action": result["action"], "detail": result["detail"]}

    # ── main loop ────────────────────────────────────────────────
    def run_once(self) -> Dict[str, object]:
        """Execute a single observation cycle."""
        if not os.path.exists(self.swarm_lock):
            return {"active": False, "changes": [], "architecture_updated": False, "haas": None, "zombie": None}
        changes = self.detect_changes()
        updated = self.update_architecture_state(changes) if changes else False
        self.save_hashes()
        haas = self.check_haas_request()
        zombie = self.check_zombie_lock()
        return {"active": True, "changes": changes, "architecture_updated": updated, "haas": haas,
                "zombie": zombie}

    def run(self) -> None:
        """Run the observer daemon continuously."""
        self._log(f"Observer Node (L0.5) starting. Polling every {self.poll_interval}s")
        self._log(f"Workspace: {self.workspace}")
        try:
            while True:
                self.run_once()
                time.sleep(self.poll_interval)
        except KeyboardInterrupt:
            self._log("Observer Node stopped by user.")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SUDARSHAN — Observer Node (L0.5 Daemon)")
    parser.add_argument("--workspace", default=os.getcwd(), help="Workspace root directory")
    parser.add_argument("--interval", type=int, default=DEFAULT_POLL_INTERVAL,
                        help=f"Poll interval in seconds (default: {DEFAULT_POLL_INTERVAL})")
    parser.add_argument("--once", action="store_true", help="Run a single observation cycle and exit")
    parser.add_argument("--json", action="store_true", help="With --once, print the cycle result as JSON")
    args = parser.parse_args(argv)
    observer = ObserverNode(os.path.abspath(args.workspace), poll_interval=args.interval)
    if args.once:
        result = observer.run_once()
        if args.json:
            print(json.dumps(result, indent=2, default=str))
        return 0
    observer.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
