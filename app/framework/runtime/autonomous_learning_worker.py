from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from app.framework.runtime.models import TickContext
from app.framework.runtime.settings import load_runtime_config
from app.framework.storage.usage import UsageLedger


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the full research-only autonomous-learning job outside heartbeat."
    )
    parser.add_argument("--lock-path", type=str, required=True)
    parser.add_argument("--status-path", type=str, required=True)
    parser.add_argument("--parent-tick-id", type=str, default="")
    parser.add_argument("--cycle-origin", type=str, default="manual_cli")
    parser.add_argument("--force-research-cycle", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    lock_path = Path(args.lock_path)
    status_path = Path(args.status_path)
    log_path = status_path.parent / "worker.log"
    started_at = datetime.now().astimezone()
    tick_id = f"autonomous-worker-{started_at.strftime('%Y%m%d-%H%M%S-%f')}"
    command_parts = [
        sys.executable,
        "-m",
        "app.framework.runtime.autonomous_learning_worker",
        "--lock-path",
        str(lock_path),
        "--status-path",
        str(status_path),
        "--parent-tick-id",
        str(args.parent_tick_id or ""),
        "--cycle-origin",
        str(args.cycle_origin or "manual_cli"),
    ]
    if args.force_research_cycle:
        command_parts.append("--force-research-cycle")
    command_text = " ".join(command_parts)
    _write_status(
        status_path,
        _running_status_payload(
            pid=os.getpid(),
            started_at=started_at,
            parent_tick_id=str(args.parent_tick_id or ""),
            cycle_origin=str(args.cycle_origin or "manual_cli"),
            log_path=log_path,
            current_step="worker_started",
            current_action="initializing_autonomous_learning_worker",
            current_command=command_text,
        ),
    )
    try:
        from app.framework.runtime.autonomous_learning import run_autonomous_learning_cycle

        _write_status(
            status_path,
            _running_status_payload(
                pid=os.getpid(),
                started_at=started_at,
                parent_tick_id=str(args.parent_tick_id or ""),
                cycle_origin=str(args.cycle_origin or "manual_cli"),
                log_path=log_path,
                current_step="load_runtime_config",
                current_action="loading_runtime_config",
                current_command="load_runtime_config()",
            ),
        )
        config = load_runtime_config()
        _write_status(
            status_path,
            _running_status_payload(
                pid=os.getpid(),
                started_at=started_at,
                parent_tick_id=str(args.parent_tick_id or ""),
                cycle_origin=str(args.cycle_origin or "manual_cli"),
                log_path=log_path,
                current_step="initialize_usage_ledger",
                current_action="opening_usage_ledger",
                current_command="UsageLedger(config=config)",
            ),
        )
        usage_ledger = UsageLedger(config=config)
        context = TickContext(
            tick_id=tick_id,
            started_at=started_at,
            config=config,
            usage_ledger=usage_ledger,
            state={
                "diagnostics": {
                    "force_research_cycle": bool(args.force_research_cycle),
                }
            },
            metadata={
                "process_mode": "autonomous_learning_worker",
                "command_source": "app.framework.runtime.autonomous_learning_worker",
                "cycle_origin": str(args.cycle_origin or "manual_cli"),
                "parent_tick_id": str(args.parent_tick_id or ""),
                "autonomous_worker_status_path": str(status_path),
                "autonomous_worker_log_path": str(log_path),
                "autonomous_worker_started_at": started_at.isoformat(),
                "autonomous_worker_command": command_text,
            },
        )
        _write_status(
            status_path,
            _running_status_payload(
                pid=os.getpid(),
                started_at=started_at,
                parent_tick_id=str(args.parent_tick_id or ""),
                cycle_origin=str(args.cycle_origin or "manual_cli"),
                log_path=log_path,
                current_step="run_autonomous_learning_cycle",
                current_action="running_research_cycle_variant_research_or_god_cycle",
                current_command="run_autonomous_learning_cycle(context)",
            ),
        )
        result = run_autonomous_learning_cycle(context)
        completed_payload = _completed_status_payload(
            result=result,
            pid=os.getpid(),
            started_at=started_at,
            completed_at=datetime.now().astimezone(),
            parent_tick_id=str(args.parent_tick_id or ""),
            worker_tick_id=tick_id,
            cycle_origin=str(args.cycle_origin or "manual_cli"),
            log_path=log_path,
        )
        _write_status(status_path, completed_payload)
        print(json.dumps(completed_payload, sort_keys=True, default=str), flush=True)
        return 0
    except Exception as exc:  # pragma: no cover - process boundary
        error_payload = {
            "status": "failed",
            "worker_status": "failed",
            "worker_process_status": "failed",
            "worker_job_status": "failed",
            "worker_job_status_reason": "worker_process_exception",
            "pid": os.getpid(),
            "started_at": started_at.isoformat(),
            "errored_at": datetime.now().astimezone().isoformat(),
            "parent_tick_id": str(args.parent_tick_id or ""),
            "cycle_origin": str(args.cycle_origin or "manual_cli"),
            "log_path": str(log_path),
            "error": f"{type(exc).__name__}: {exc}",
            "research_cycle_status": "failed",
            "research_cycle_status_reason": "worker_process_exception",
            "research_god_cycle_status": "not_run",
            "research_god_cycle_not_run_reason": "worker_failed_before_god_cycle",
            "latest_report_path": "-",
            "latest_report_path_reason": "worker_failed_before_report",
            "current_step": "failed",
            "current_action": "worker_process_exception",
            "current_command": command_text,
            "elapsed_seconds": _elapsed_seconds(started_at, datetime.now().astimezone()),
            "last_log_timestamp": _file_mtime_iso(log_path),
            "status_updated_at": datetime.now().astimezone().isoformat(),
            "safety_statement": "Research-only autonomous-learning worker failed; paper/live gates remain unchanged.",
        }
        _write_status(status_path, error_payload)
        print(json.dumps(error_payload, sort_keys=True), flush=True)
        return 1
    finally:
        lock_path.unlink(missing_ok=True)


def _completed_status_payload(
    *,
    result: dict[str, Any],
    pid: int,
    started_at: datetime,
    completed_at: datetime,
    parent_tick_id: str,
    worker_tick_id: str,
    cycle_origin: str,
    log_path: Path,
) -> dict[str, Any]:
    research_cycle_status = _research_cycle_status(result)
    god_cycle_status, god_cycle_not_run_reason = _research_god_cycle_status(
        result=result,
        research_cycle_status=research_cycle_status,
    )
    worker_job_status = _worker_job_status(
        result=result,
        research_god_cycle_status=god_cycle_status,
    )
    latest_report_path = _latest_report_path(result)
    latest_report_path_reason = _latest_report_path_reason(
        result=result,
        latest_report_path=latest_report_path,
        research_god_cycle_status=god_cycle_status,
        research_god_cycle_not_run_reason=god_cycle_not_run_reason,
    )
    blocker_summary = _blocker_summary(
        result=result,
        research_cycle_status=research_cycle_status,
        research_god_cycle_status=god_cycle_status,
    )
    payload = {
        "status": "completed",
        "worker_status": "completed",
        "worker_process_status": "completed",
        "worker_job_status": worker_job_status,
        "worker_job_status_reason": _worker_job_status_reason(
            result=result,
            worker_job_status=worker_job_status,
            research_god_cycle_status=god_cycle_status,
        ),
        "pid": pid,
        "started_at": started_at.isoformat(),
        "completed_at": completed_at.isoformat(),
        "parent_tick_id": parent_tick_id,
        "worker_tick_id": worker_tick_id,
        "cycle_origin": cycle_origin,
        "log_path": str(log_path),
        "research_cycle_id": str(result.get("research_cycle_id", "") or "-"),
        "research_cycle_status": research_cycle_status,
        "research_cycle_status_reason": _research_cycle_status_reason(
            result=result,
            research_cycle_status=research_cycle_status,
        ),
        "research_god_cycle_status": god_cycle_status,
        "research_god_cycle_stop_reason": str(
            result.get("research_god_cycle_stop_reason", "") or "-"
        ),
        "latest_report_path": latest_report_path,
        "current_step": "completed",
        "current_phase": "completed",
        "current_phase_started_at": completed_at.isoformat(),
        "current_phase_elapsed_seconds": 0.0,
        "current_action": "worker_completed",
        "current_command": "run_autonomous_learning_cycle(context)",
        "elapsed_seconds": _elapsed_seconds(started_at, completed_at),
        "last_progress_at": completed_at.isoformat(),
        "last_log_timestamp": _file_mtime_iso(log_path),
        "status_updated_at": completed_at.isoformat(),
        "safety_statement": "Research-only autonomous-learning worker completed; paper/live gates remain unchanged.",
    }
    payload.update(_scheduled_research_summary(result))
    payload["rows_processed"] = int(
        result.get("decisions_recorded", 0)
        or result.get("usable_decisions_count", 0)
        or result.get("research_decisions_written", 0)
        or 0
    )
    payload["variants_processed"] = int(
        payload.get("scheduled_variant_evaluations_count", 0)
        or result.get("variants_evaluated_this_run", 0)
        or 0
    )
    payload["profiles_processed"] = int(
        result.get("strategy_profiles_discovered", 0)
        or result.get("strategy_profiles_evaluated", 0)
        or 0
    )
    if god_cycle_status == "not_run":
        payload["research_god_cycle_not_run_reason"] = god_cycle_not_run_reason
    if latest_report_path == "-":
        payload["latest_report_path_reason"] = latest_report_path_reason
    payload.update(blocker_summary)
    return payload


def _running_status_payload(
    *,
    pid: int,
    started_at: datetime,
    parent_tick_id: str,
    cycle_origin: str,
    log_path: Path,
    current_step: str,
    current_action: str,
    current_command: str,
) -> dict[str, Any]:
    now = datetime.now().astimezone()
    return {
        "status": "running",
        "worker_status": "running",
        "worker_process_status": "running",
        "worker_job_status": "noop",
        "worker_job_status_reason": "worker_process_running",
        "pid": pid,
        "started_at": started_at.isoformat(),
        "parent_tick_id": parent_tick_id,
        "cycle_origin": cycle_origin,
        "log_path": str(log_path),
        "latest_report_path": "-",
        "latest_report_path_reason": "worker_process_running",
        "current_step": current_step,
        "current_action": current_action,
        "current_command": current_command,
        "elapsed_seconds": _elapsed_seconds(started_at, now),
        "last_log_timestamp": _file_mtime_iso(log_path),
        "status_updated_at": now.isoformat(),
        "safety_statement": "Research-only autonomous-learning worker; paper/live gates remain unchanged.",
    }


def _scheduled_research_summary(result: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "scheduled_research_action_type",
        "scheduled_research_basic_cycle",
        "scheduled_research_variant_cycle",
        "scheduled_research_autopilot",
        "scheduled_research_god_cycle",
        "scheduled_variant_evaluations_count",
        "scheduled_generated_candidates_count",
        "scheduled_generated_candidates_replayed_count",
        "scheduled_pending_variants_consumed_count",
        "scheduled_worker_skip_reason",
        "research_god_cycle_enabled_for_autonomous",
        "research_god_cycle_enabled_reason",
        "research_god_cycle_max_runtime_minutes",
    )
    return {key: result.get(key) for key in keys if key in result}


def _worker_job_status(
    *,
    result: dict[str, Any],
    research_god_cycle_status: str,
) -> str:
    status = str(result.get("status", "") or "").strip().lower()
    if status == "blocked":
        return "blocked"
    if status in {"error", "failed"}:
        return "failed"
    if status in {"disabled", "skipped", "handoff"} or not bool(result.get("triggered", True)):
        return "noop"
    if research_god_cycle_status == "blocked":
        return "blocked"
    if research_god_cycle_status == "failed":
        return "failed"
    return "completed"


def _worker_job_status_reason(
    *,
    result: dict[str, Any],
    worker_job_status: str,
    research_god_cycle_status: str,
) -> str:
    if worker_job_status == "completed":
        return "-"
    if worker_job_status == "blocked":
        return str(
            result.get("classification_reason", "")
            or result.get("research_god_cycle_stop_reason", "")
            or ("research_god_cycle_blocked" if research_god_cycle_status == "blocked" else "")
            or result.get("reason", "")
            or "blocked"
        )
    if worker_job_status == "failed":
        return str(
            result.get("research_cycle_persistence_error", "")
            or result.get("error", "")
            or result.get("reason", "")
            or "failed"
        )
    return str(result.get("reason", "") or result.get("research_cycle_skipped_reason", "") or "noop")


def _research_cycle_status(result: dict[str, Any]) -> str:
    status = str(result.get("status", "") or "").strip().lower()
    skipped_reason = str(result.get("research_cycle_skipped_reason", "") or "")
    if status == "blocked":
        return "blocked"
    if status in {"error", "failed"}:
        return "failed"
    if str(result.get("research_cycle_persistence_error", "") or "").strip():
        return "failed"
    if skipped_reason == "storage_write_failed":
        return "failed"
    if bool(result.get("research_cycle_completed")):
        return "completed"
    if status in {"ok", "completed"} and str(result.get("research_cycle_id", "") or "").strip():
        return "completed"
    return "skipped"


def _research_cycle_status_reason(
    *,
    result: dict[str, Any],
    research_cycle_status: str,
) -> str:
    if research_cycle_status == "completed":
        return "-"
    if research_cycle_status == "blocked":
        return str(
            result.get("classification_reason", "")
            or result.get("reason", "")
            or "blocked_before_god_cycle"
        )
    if research_cycle_status == "failed":
        return str(
            result.get("research_cycle_persistence_error", "")
            or result.get("reason", "")
            or "research_cycle_failed"
        )
    return str(
        result.get("research_cycle_skipped_reason", "")
        or result.get("reason", "")
        or "research_cycle_not_started"
    )


def _research_god_cycle_status(
    *,
    result: dict[str, Any],
    research_cycle_status: str,
) -> tuple[str, str]:
    raw_status = str(result.get("research_god_cycle_status", "") or "").strip().lower()
    stop_reason = str(result.get("research_god_cycle_stop_reason", "") or "")
    final_verdict = str(result.get("research_god_cycle_final_verdict", "") or "")
    god_cycle = result.get("research_god_cycle")
    if isinstance(god_cycle, dict):
        raw_status = raw_status or str(god_cycle.get("research_god_cycle_status", "") or "").strip().lower()
        stop_reason = stop_reason or str(god_cycle.get("stop_reason", "") or "")
        final_verdict = final_verdict or str(god_cycle.get("final_verdict", "") or "")

    if not raw_status:
        if research_cycle_status == "blocked":
            return "not_run", "blocked_before_god_cycle"
        if research_cycle_status == "failed":
            return "not_run", "research_cycle_failed_before_god_cycle"
        if research_cycle_status == "skipped":
            return "not_run", "research_cycle_skipped"
        return "not_run", "research_god_cycle_not_started"
    if raw_status in {"started", "started_async", "running", "already_running"}:
        return "running", "-"
    if raw_status in {"skipped", "not_run"}:
        return "not_run", stop_reason or raw_status or "research_god_cycle_not_started"
    if raw_status in {"error", "failed"}:
        return "failed", "-"
    if raw_status == "blocked":
        return "blocked", "-"
    if raw_status in {"completed", "dry_run"}:
        blocked_or_error = str(result.get("blocker_or_error", "") or "").lower() == "yes"
        if isinstance(god_cycle, dict):
            blocked_or_error = blocked_or_error or (
                str(god_cycle.get("blocker_or_error", "") or "").lower() == "yes"
            )
        verdict_text = final_verdict.lower()
        if blocked_or_error or "blocked/error" in verdict_text or "blocked due" in verdict_text:
            return "blocked", "-"
        return "completed", "-"
    return "failed", "-"


def _latest_report_path(result: dict[str, Any]) -> str:
    direct = str(result.get("research_god_cycle_report_artifact_path", "") or "")
    if direct:
        return direct
    god_cycle = result.get("research_god_cycle")
    if isinstance(god_cycle, dict):
        direct = str(god_cycle.get("report_artifact_path", "") or "")
        if direct:
            return direct
    return "-"


def _latest_report_path_reason(
    *,
    result: dict[str, Any],
    latest_report_path: str,
    research_god_cycle_status: str,
    research_god_cycle_not_run_reason: str,
) -> str:
    if latest_report_path != "-":
        return "-"
    if research_god_cycle_status == "not_run":
        return research_god_cycle_not_run_reason or "research_god_cycle_not_run"
    if research_god_cycle_status == "running":
        return "research_god_cycle_still_running"
    if research_god_cycle_status == "blocked":
        return str(result.get("research_god_cycle_stop_reason", "") or "research_god_cycle_blocked_before_report")
    if research_god_cycle_status == "failed":
        return str(result.get("research_god_cycle_stop_reason", "") or result.get("reason", "") or "research_god_cycle_failed_before_report")
    return "research_god_cycle_report_not_found"


def _blocker_summary(
    *,
    result: dict[str, Any],
    research_cycle_status: str,
    research_god_cycle_status: str,
) -> dict[str, Any]:
    raw_blockers = result.get("blockers", [])
    blockers = [
        str(item).strip()
        for item in (raw_blockers if isinstance(raw_blockers, list) else [raw_blockers])
        if str(item).strip()
    ]
    top_blocker = str(
        result.get("top_blocker", "")
        or result.get("top_fitness_blocker", "")
        or ""
    ).strip()
    if research_cycle_status == "blocked" and not blockers and not top_blocker:
        blockers = ["blocked_before_god_cycle"]
        top_blocker = "blocked_before_god_cycle"
    if research_god_cycle_status == "blocked" and not top_blocker:
        top_blocker = str(result.get("research_god_cycle_stop_reason", "") or "research_god_cycle_blocked")
    summary: dict[str, Any] = {}
    if top_blocker:
        summary["top_blocker"] = top_blocker
    if blockers:
        summary["blockers"] = blockers
    return summary


def _elapsed_seconds(started_at: datetime, now: datetime) -> float:
    return round(max(0.0, (now - started_at).total_seconds()), 3)


def _file_mtime_iso(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat()
    except OSError:
        return "-"


def _write_status(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, sort_keys=True, default=str), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
