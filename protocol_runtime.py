#!/usr/bin/env python3
"""Project the standalone engine's canonical state into Sudarshan protocol files.

The projection is optional (``EngineConfig.legacy_projection``) and
best-effort: model-written files that are not JSON objects are treated as
empty, and the engine records projection failures as events instead of
stopping a run. Engine statuses are mapped to the legacy vocabulary
(``WAITING_HUMAN`` becomes ``BLOCKED_AWAITING_HUMAN``) and the budget comes
from the engine's effective limits.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict

from protocol_assets import install_required_templates, load_version


LEGACY_STATUS = {"WAITING_HUMAN": "BLOCKED_AWAITING_HUMAN"}


def _read_json(path: Path) -> Dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_json_atomic(path: Path, data: Dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            delete=False,
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
        ) as handle:
            temp_name = handle.name
            json.dump(data, handle, indent=2, ensure_ascii=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)


def _dict_field(container: Dict[str, object], key: str) -> Dict[str, object]:
    value = container.get(key)
    if not isinstance(value, dict):
        value = {}
        container[key] = value
    return value


class ProtocolStateBridge:
    """Keep legacy protocol artifacts as projections, not a second lifecycle."""

    def __init__(self, workspace_root: str) -> None:
        self.workspace = Path(workspace_root).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.enterprise = self.workspace / "enterprise_state"
        self.isolated = self.workspace / "isolated_tasks"
        self.enterprise.mkdir(parents=True, exist_ok=True)
        self.isolated.mkdir(parents=True, exist_ok=True)
        (self.workspace / "RESEARCH_CACHE").mkdir(parents=True, exist_ok=True)
        install_required_templates(str(self.workspace), overwrite=False)

    @staticmethod
    def _phase(state: Dict[str, object]) -> str:
        status = state.get("status")
        if status == "COMPLETED":
            return "completed"
        if status in {"FAILED", "BUDGET_EXCEEDED", "MAX_STEPS"}:
            return "halted"
        if state.get("verification_commands"):
            return "phase_4_integration"
        if state.get("plan"):
            return "phase_2_execution"
        return "phase_1_contract"

    def sync(self, state: Dict[str, object]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        phase = self._phase(state)
        usage = state.get("usage") if isinstance(state.get("usage"), dict) else {}
        limits = state.get("limits") if isinstance(state.get("limits"), dict) else {}
        status = str(state.get("status") or "")
        legacy_status = LEGACY_STATUS.get(status, status)
        human_request = state.get("human_request") if isinstance(state.get("human_request"), dict) else {}

        blackboard_path = self.enterprise / "BLACKBOARD_STATUS.json"
        blackboard = _read_json(blackboard_path)
        metadata = _dict_field(blackboard, "metadata")
        metadata["model"] = state.get("model")
        metadata["phase"] = phase
        metadata["engine"] = "standalone"
        metadata["engine_id"] = state.get("engine_id")
        metadata["last_updated_at"] = now
        metadata["usage"] = dict(usage)
        budget = _dict_field(metadata, "budget")
        max_cost = limits.get("max_cost_usd")
        if max_cost is not None:
            budget["max_session_token_burn_usd"] = float(max_cost)  # type: ignore[arg-type]
            budget["engine_cost_ceiling"] = True
        else:
            # Legacy readers need a number here, so an unbounded engine run
            # keeps the existing value and says so explicitly.
            budget.setdefault("max_session_token_burn_usd", 10.0)
            budget["engine_cost_ceiling"] = False
        budget.setdefault("alert_threshold_percent", 80)
        budget["hard_kill_on_exceed"] = True
        budget["source"] = "engine_state.limits"
        blackboard["blackboard_version"] = load_version()
        blackboard["status"] = legacy_status
        waiting = status == "WAITING_HUMAN"
        blackboard["blocker_type"] = "HUMAN_INPUT" if waiting else None
        blackboard["blocker_description"] = (
            human_request.get("question") if waiting else state.get("last_error")
        )
        if waiting:
            blackboard["blocked_since"] = blackboard.get("blocked_since") or human_request.get(
                "requested_at"
            )
            blackboard["awaiting"] = "human"
        else:
            blackboard["blocked_since"] = None
            blackboard["awaiting"] = None
        _write_json_atomic(blackboard_path, blackboard)

        plan = state.get("plan") if isinstance(state.get("plan"), list) else []
        if plan:
            dag = {
                "dag_version": load_version(),
                "description": "Canonical plan projected from the engine state",
                "source": "engine_state.json",
                "nodes": [
                    {
                        "id": task.get("id"),
                        "squad": "standalone-engine",
                        "description": task.get("description"),
                        "dependencies": list(task.get("depends_on") or []),
                        "status": str(task.get("status")).upper(),
                    }
                    for task in plan
                    if isinstance(task, dict)
                ],
            }
            _write_json_atomic(self.enterprise / "JIRA_DAG.json", dag)

        ledger_path = self.enterprise / "STRIKE_LEDGER.json"
        ledger = _read_json(ledger_path)
        ledger["ledger_version"] = load_version()
        ledger["total_session_cost_usd"] = float(usage.get("cost_usd", 0.0) or 0.0)
        ledger["standalone_engine_usage"] = {
            "input_tokens": int(usage.get("input_tokens", 0) or 0),
            "output_tokens": int(usage.get("output_tokens", 0) or 0),
            "cost_usd": float(usage.get("cost_usd", 0.0) or 0.0),
            "last_updated_at": now,
        }
        _write_json_atomic(ledger_path, ledger)

        live_status = {
            "timestamp": int(datetime.now(timezone.utc).timestamp()),
            "iso_timestamp": now,
            "status": legacy_status,
            "engine_status": status,
            "phase": phase,
            "message": state.get("last_error") or f"Standalone engine step {state.get('step', 0)}",
            "engine_id": state.get("engine_id"),
            "step": state.get("step", 0),
        }
        _write_json_atomic(self.isolated / "live_status.json", live_status)


__all__ = ["LEGACY_STATUS", "ProtocolStateBridge"]
