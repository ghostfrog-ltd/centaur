from __future__ import annotations

from datetime import UTC
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from hashlib import sha1
from typing import Any

from app.framework.engine.research_cycle import (
    ResearchCycleAlreadyRunningError,
    ResearchCycleRunner,
    ResearchCycleRuntimeBlockedError,
)
from app.framework.reporting.strategy_portfolio_research_planner import (
    StrategyPortfolioResearchPlannerReport,
)
from app.framework.reporting.research_god_cycle import ResearchGodCycleRunner
from app.framework.reporting.variant_research_cycle import VariantResearchCycleRunner
from app.framework.reporting.variant_research_cycle import (
    VariantResearchCycleAlreadyRunningError,
)
from app.framework.runtime.attention_alerts import (
    approval_request_id,
    build_event_id,
    create_attention_alert,
)
from app.framework.runtime.settings import PROJECT_ROOT, RuntimeConfig
from app.framework.strategies.registry import build_strategy_registry


def run_autonomous_learning_cycle(context: Any) -> dict[str, Any]:
    """Run the safe autonomous learning lane without enabling execution.

    This hook is intentionally limited to replay research and evidence
    generation. It must never approve broker paper, enable live trading, or
    place orders on its own.
    """

    diagnostics = _base_diagnostics(context=context)
    _update_autonomous_worker_progress(
        context=context,
        phase_name="initialise",
        action="checking_research_cycle_configuration",
        current_command="run_autonomous_learning_cycle(context)",
    )
    diagnostics["autonomous_learning_called"] = True
    diagnostics["research_cycle_enabled"] = bool(
        getattr(context.config, "research_cycle_enabled", False)
    )
    diagnostics["research_cycle_enabled_raw_value"] = str(
        getattr(context.config, "research_cycle_enabled_raw_value", "") or ""
    )
    diagnostics["research_cycle_enabled_env_file_value"] = str(
        getattr(context.config, "research_cycle_enabled_env_file_value", "") or ""
    )
    diagnostics["research_cycle_enabled_value_source"] = str(
        getattr(context.config, "research_cycle_enabled_value_source", "") or ""
    )
    diagnostics["research_cycle_env_path"] = str(
        getattr(context.config, "research_cycle_env_path", "") or ""
    )
    diagnostics["forced_research_cycle"] = _force_research_cycle_requested(context=context)
    diagnostics["parent_process_mode"] = str(
        getattr(context, "metadata", {}).get("process_mode", "") or "unknown"
    )
    diagnostics["command_source"] = str(
        getattr(context, "metadata", {}).get("command_source", "") or "unknown"
    )
    diagnostics["cycle_origin"] = _cycle_origin(context=context)
    diagnostics.update(_autonomous_research_mode_diagnostics(context=context))
    if not diagnostics["research_cycle_enabled"]:
        diagnostics["research_cycle_skipped_reason"] = "research_disabled"
        _update_autonomous_worker_progress(
            context=context,
            phase_name="finalising",
            action="research_cycle_disabled",
            current_command="_store_runtime_snapshot(context, result)",
        )
        result = {
            "status": "disabled",
            "triggered": False,
            "reason": "research_cycle_disabled",
            "broker_orders_created": 0,
            "live_orders_created": 0,
            "auto_paper_approved": 0,
            "auto_live_approved": 0,
            **diagnostics,
        }
        _store_runtime_snapshot(context=context, result=result)
        return result

    _update_autonomous_worker_progress(
        context=context,
        phase_name="due_check",
        action="checking_research_cycle_due_state",
        current_command="_research_cycle_due_state(context)",
    )
    due_state = _research_cycle_due_state(context=context)
    diagnostics["research_cycle_due"] = bool(due_state.get("due"))
    diagnostics["research_cycle_skipped_reason"] = str(due_state.get("reason", "") or "")
    diagnostics["research_cycle_last_started_at"] = str(due_state.get("last_started_at", "") or "")
    diagnostics["research_cycle_min_interval_minutes"] = int(
        due_state.get("min_interval_minutes", 0) or 0
    )
    if not diagnostics["research_cycle_due"]:
        _update_autonomous_worker_progress(
            context=context,
            phase_name="finalising",
            action="research_cycle_not_due",
            current_command="_store_runtime_snapshot(context, result)",
        )
        result = {
            "status": "skipped",
            "triggered": False,
            "reason": diagnostics["research_cycle_skipped_reason"] or "not_due_yet",
            "broker_orders_created": 0,
            "live_orders_created": 0,
            "auto_paper_approved": 0,
            "auto_live_approved": 0,
            **diagnostics,
        }
        _store_runtime_snapshot(context=context, result=result)
        return result

    if _should_handoff_autonomous_learning(context=context):
        _update_autonomous_worker_progress(
            context=context,
            phase_name="worker_handoff",
            action="starting_or_skipping_detached_autonomous_learning_worker",
            current_command="start_autonomous_learning_worker_if_idle(...)",
        )
        worker = start_autonomous_learning_worker_if_idle(
            parent_tick_id=str(getattr(context, "tick_id", "") or ""),
            cycle_origin=str(diagnostics.get("cycle_origin", "") or "manual_cli"),
            force_research_cycle=bool(diagnostics.get("forced_research_cycle", False)),
        )
        diagnostics.update(_autonomous_learning_worker_snapshot(worker))
        diagnostics["research_cycle_started"] = False
        diagnostics["research_cycle_completed"] = False
        worker_status = str(worker.get("worker_status", "") or "")
        if worker_status == "started":
            status = "handoff"
            triggered = True
            reason = "autonomous_learning_worker_started"
            diagnostics["research_cycle_skipped_reason"] = "spawned_as_async_worker"
        elif worker_status == "already_running":
            status = "skipped"
            triggered = False
            reason = "autonomous_learning_worker_already_running"
            diagnostics["research_cycle_skipped_reason"] = "autonomous_learning_worker_already_running"
        else:
            status = "error"
            triggered = False
            reason = "autonomous_learning_worker_spawn_error"
            diagnostics["research_cycle_skipped_reason"] = "autonomous_learning_worker_spawn_error"
        result = {
            "status": status,
            "triggered": triggered,
            "reason": reason,
            "broker_orders_created": 0,
            "live_orders_created": 0,
            "auto_paper_approved": 0,
            "auto_live_approved": 0,
            **diagnostics,
            "autonomous_learning_worker": worker,
        }
        _store_runtime_snapshot(context=context, result=result)
        return result

    try:
        diagnostics["research_cycle_started"] = True
        _update_autonomous_worker_progress(
            context=context,
            phase_name="basic_research_cycle",
            action="running_historical_windows_coverage_replay_and_research_decisions",
            current_command="ResearchCycleRunner.run()",
        )
        report = _build_research_cycle_runner(context=context).run()
    except ResearchCycleAlreadyRunningError as exc:
        diagnostics["research_cycle_started"] = False
        diagnostics["research_cycle_skipped_reason"] = "research_cycle_already_running"
        _update_autonomous_worker_progress(
            context=context,
            phase_name="finalising",
            action="basic_research_cycle_already_running",
            current_command="_store_runtime_snapshot(context, result)",
        )
        diagnostics.update(
            _normalize_lock_owner_metadata(getattr(exc, "owner_metadata", {}) or {})
        )
        result = {
            "status": "skipped",
            "triggered": False,
            "reason": str(exc),
            "broker_orders_created": 0,
            "live_orders_created": 0,
            "auto_paper_approved": 0,
            "auto_live_approved": 0,
            **diagnostics,
        }
        _store_runtime_snapshot(context=context, result=result)
        return result
    except Exception as exc:
        _update_autonomous_worker_progress(
            context=context,
            phase_name="finalising",
            action="basic_research_cycle_failed_or_blocked",
            current_command="_persist_blocked_autonomous_runtime_result(...)",
        )
        now = getattr(context, "started_at", None)
        if not isinstance(now, datetime):
            now = datetime.now().astimezone()
        blocked_result = _persist_blocked_autonomous_runtime_result(
            context=context,
            exc=exc,
            now=now,
        )
        diagnostics["research_cycle_skipped_reason"] = str(
            blocked_result.get(
                "classification_reason",
                "cycle_failed_before_persistence",
            )
        )
        diagnostics["research_cycle_id"] = str(
            blocked_result.get("research_cycle_id", "") or diagnostics.get("research_cycle_id", "")
        )
        result = {
            "status": "blocked"
            if blocked_result.get("classification_reason")
            == "autonomous_runtime_blocked_before_variant_handoff"
            else "error",
            "triggered": True,
            "reason": f"{type(exc).__name__}: {exc}",
            "broker_orders_created": 0,
            "live_orders_created": 0,
            "auto_paper_approved": 0,
            "auto_live_approved": 0,
            **diagnostics,
            **blocked_result,
        }
        _store_runtime_snapshot(context=context, result=result)
        try:
            create_attention_alert(
                usage_ledger=context.usage_ledger,
                now=now,
                event_id=build_event_id(event_type="research_cycle_failure"),
                severity="critical",
                event_type="research_cycle_failure",
                title="Autonomous research cycle failed",
                message=(
                    "Autopilot could not complete the safe research cycle. "
                    "Broker paper and live remain blocked."
                ),
                evidence_summary=blocked_result,
                recommended_action=str(
                    blocked_result.get(
                        "next_operator_action",
                        "Inspect research-cycle logs and historical data readiness.",
                    )
                ),
                requires_attention=True,
                source="real_heartbeat",
            )
        except Exception as alert_exc:
            result["attention_alert_error"] = f"{type(alert_exc).__name__}: {alert_exc}"
        else:
            result["attention_alerts_created"] = 1
        _store_runtime_snapshot(context=context, result=result)
        return result

    research_state = dict((report.state_snapshot or {}).get("research_cycle", {}) or {})
    decision_rows = list(research_state.get("decisions", []) or [])
    _update_autonomous_worker_progress(
        context=context,
        phase_name="basic_research_cycle",
        action="completed_basic_research_cycle",
        current_command="ResearchCycleRunner.run()",
        rows_processed=len(decision_rows),
        profiles_processed=int(research_state.get("strategy_profiles_evaluated", 0) or len(decision_rows)),
    )
    diagnostics.update(_research_cycle_blocker_summary(research_state))
    diagnostics["research_cycle_completed"] = True
    diagnostics["research_cycle_source"] = str(
        ((report.state_snapshot or {}).get("run", {}) or {}).get("source", "real_heartbeat")
        or "real_heartbeat"
    )
    diagnostics["research_cycle_id"] = str(report.tick_id or "")
    diagnostics["research_decisions_written"] = int(
        research_state.get("research_decisions_written", 0) or 0
    )
    diagnostics["usable_decisions_count"] = len(decision_rows)
    if getattr(report, "persistence_error", None):
        diagnostics["research_cycle_skipped_reason"] = "storage_write_failed"
    elif diagnostics["research_cycle_source"] != "real_heartbeat":
        diagnostics["research_cycle_skipped_reason"] = "wrong_source_tag"
    elif not decision_rows:
        diagnostics["research_cycle_skipped_reason"] = "no_usable_decisions"
    decision_index = {
        (
            str(item.get("strategy_id", "")),
            str(item.get("profile_id", "")),
        ): item
        for item in decision_rows
    }
    _update_autonomous_worker_progress(
        context=context,
        phase_name="portfolio_planner",
        action="selecting_initial_variant_research_target",
        current_command="StrategyPortfolioResearchPlannerReport.build_report()",
        rows_processed=len(decision_rows),
    )
    initial_variant_target = _initial_variant_research_target(context=context)
    target_status = str(initial_variant_target.get("status", "") or "")
    if target_status == "no_actionable_research_candidate":
        _update_autonomous_worker_progress(
            context=context,
            phase_name="god_cycle",
            action="attaching_god_cycle_after_no_actionable_variant_target",
            current_command="_attach_research_god_cycle_result(context, result)",
            rows_processed=len(decision_rows),
        )
        result = {
            "status": "ok",
            "triggered": True,
            "reason": "no_actionable_research_candidate",
            "broker_orders_created": 0,
            "live_orders_created": 0,
            "auto_paper_approved": 0,
            "auto_live_approved": 0,
            "variant_research_cycle": initial_variant_target,
            "variant_research_next_identity_selected": str(
                initial_variant_target.get("next_identity_selected", "") or ""
            ),
            "variant_research_next_identity_ran": "no",
            "variant_research_previous_identity_exhausted": str(
                initial_variant_target.get("previous_identity_exhausted", "") or ""
            ),
            "variant_research_cycle_completed": False,
            "variant_research_cycle_promotion_happened": "no",
            "variant_research_cycle_paper_execution_has_enabled_exact_variant": "no",
            **diagnostics,
            **initial_variant_target,
        }
        _attach_research_god_cycle_result(context=context, result=result)
        _update_autonomous_worker_progress(
            context=context,
            phase_name="finalising",
            action="storing_no_actionable_research_candidate_result",
            current_command="_store_runtime_snapshot(context, result)",
            rows_processed=len(decision_rows),
        )
        _store_runtime_snapshot(context=context, result=result)
        return result
    try:
        if target_status == "selected":
            _update_autonomous_worker_progress(
                context=context,
                phase_name="variant_research_cycle",
                action="running_selected_variant_research_target",
                current_command="_run_variant_research_cycle(context, selected_target)",
                rows_processed=len(decision_rows),
            )
            variant_cycle_report = _run_variant_research_cycle(
                context=context,
                base_strategy_id=str(initial_variant_target.get("base_strategy_id", "") or ""),
                profile_id=str(initial_variant_target.get("profile_id", "") or ""),
                timeframe=str(initial_variant_target.get("timeframe", "") or ""),
            )
        else:
            _update_autonomous_worker_progress(
                context=context,
                phase_name="variant_research_cycle",
                action="running_global_variant_research_cycle",
                current_command="_run_variant_research_cycle(context)",
                rows_processed=len(decision_rows),
            )
            variant_cycle_report = _run_variant_research_cycle(
                context=context,
            )
    except VariantResearchCycleAlreadyRunningError as exc:
        diagnostics["variant_research_cycle_completed"] = False
        diagnostics["research_cycle_skipped_reason"] = "variant_research_cycle_already_running"
        _update_autonomous_worker_progress(
            context=context,
            phase_name="finalising",
            action="variant_research_cycle_already_running",
            current_command="_store_runtime_snapshot(context, result)",
            rows_processed=len(decision_rows),
        )
        result = {
            "status": "skipped",
            "triggered": False,
            "reason": str(exc),
            "broker_orders_created": 0,
            "live_orders_created": 0,
            "auto_paper_approved": 0,
            "auto_live_approved": 0,
            **diagnostics,
        }
        _store_runtime_snapshot(context=context, result=result)
        return result
    except Exception as exc:
        diagnostics["variant_research_cycle_completed"] = False
        _update_autonomous_worker_progress(
            context=context,
            phase_name="finalising",
            action="variant_research_cycle_failed_or_blocked",
            current_command="_persist_blocked_autonomous_runtime_result(...)",
            rows_processed=len(decision_rows),
        )
        now = getattr(context, "started_at", None)
        if not isinstance(now, datetime):
            now = datetime.now().astimezone()
        blocked_result = _persist_blocked_autonomous_runtime_result(
            context=context,
            exc=exc,
            now=now,
        )
        diagnostics["research_cycle_skipped_reason"] = str(
            blocked_result.get(
                "classification_reason",
                "variant_research_cycle_failed_before_persistence",
            )
        )
        result = {
            "status": "blocked"
            if blocked_result.get("classification_reason")
            == "autonomous_runtime_blocked_before_variant_handoff"
            else "error",
            "triggered": True,
            "reason": f"{type(exc).__name__}: {exc}",
            "broker_orders_created": 0,
            "live_orders_created": 0,
            "auto_paper_approved": 0,
            "auto_live_approved": 0,
            **diagnostics,
            **blocked_result,
        }
        _store_runtime_snapshot(context=context, result=result)
        return result
    diagnostics["variant_research_cycle_completed"] = True
    variant_summary = _variant_research_activity_summary(variant_cycle_report)
    _update_autonomous_worker_progress(
        context=context,
        phase_name="variant_research_cycle",
        action="completed_variant_research_cycle",
        current_command="_run_variant_research_cycle(...)",
        rows_processed=len(decision_rows),
        variants_processed=variant_summary["variant_evaluations_count"],
    )
    if target_status == "selected":
        diagnostics["variant_research_next_identity_selected"] = (
            f"{str(initial_variant_target.get('base_strategy_id', '') or '')}/"
            f"{str(initial_variant_target.get('profile_id', '') or '')}/"
            f"{str(initial_variant_target.get('timeframe', '') or '')}"
        )
        diagnostics["variant_research_next_identity_ran"] = "yes"
    diagnostics["variant_research_cycle_promotion_happened"] = str(
        variant_cycle_report.get("promotion_happened", "no") or "no"
    )
    diagnostics["variant_research_cycle_paper_execution_has_enabled_exact_variant"] = str(
        variant_cycle_report.get("paper_execution_has_enabled_exact_variant_available", "no") or "no"
    )
    _update_autonomous_worker_progress(
        context=context,
        phase_name="variant_research_follow_up",
        action="checking_follow_up_research_identity",
        current_command="_run_variant_research_autonomy_follow_up(...)",
        rows_processed=len(decision_rows),
        variants_processed=variant_summary["variant_evaluations_count"],
    )
    autonomous_follow_up = _run_variant_research_autonomy_follow_up(
        context=context,
        variant_cycle_report=variant_cycle_report,
    )
    if autonomous_follow_up:
        variant_cycle_report = {
            **variant_cycle_report,
            "autonomous_research_follow_up": autonomous_follow_up,
        }
        diagnostics["variant_research_previous_identity_exhausted"] = str(
            autonomous_follow_up.get("previous_identity_exhausted", "") or ""
        )
        diagnostics["variant_research_next_identity_selected"] = str(
            autonomous_follow_up.get("next_identity_selected", "") or ""
        )
        diagnostics["variant_research_next_identity_ran"] = str(
            autonomous_follow_up.get("next_identity_ran", "no") or "no"
        )
        diagnostics["variant_research_follow_up_promotion_happened"] = str(
            autonomous_follow_up.get("promotion_happened", "no") or "no"
        )
        diagnostics["variant_research_follow_up_paper_execution_has_enabled_exact_variant"] = str(
            autonomous_follow_up.get(
                "paper_execution_has_enabled_exact_variant_available",
                "no",
            )
            or "no"
        )
    handoff_result = {
        "status": "ok",
        "triggered": True,
        "research_cycle_id": report.tick_id,
        "decisions_recorded": len(decision_rows),
        "timeframes_used": list(research_state.get("timeframes_used", []) or []),
        "timeframes_skipped": list(research_state.get("timeframes_skipped", []) or []),
        "broker_orders_created": 0,
        "live_orders_created": 0,
        "auto_paper_approved": 0,
        "auto_paper_removed": 0,
        "auto_live_approved": 0,
        "auto_live_removed": 0,
        "live_execution_remains_disabled": bool(
            research_state.get("live_execution_remains_disabled", True)
        ),
        "research_cycle_persisted": bool(getattr(report, "persisted_tick_run", False)),
        "research_cycle_persistence_error": str(getattr(report, "persistence_error", "") or ""),
        "variant_research_cycle": variant_cycle_report,
        "promotion_changes": [],
        "manual_approval_required": False,
        "strategy_profiles": [],
        "strategy_profiles_discovered": 0,
        "strategy_profiles_evaluated": 0,
        "strategy_profiles_skipped": 0,
        "internal_stage_changes": 0,
        "paper_candidates_created": 0,
        "paper_removal_candidates_created": 0,
        "slack_attention_alerts_created": 0,
        "optional_post_handoff_status": "pending",
        "optional_post_handoff_reason": "",
        **diagnostics,
    }
    _update_autonomous_worker_progress(
        context=context,
        phase_name="post_handoff_status",
        action="storing_intermediate_handoff_result",
        current_command="_store_runtime_snapshot(context, handoff_result)",
        rows_processed=len(decision_rows),
        variants_processed=variant_summary["variant_evaluations_count"],
    )
    _store_runtime_snapshot(context=context, result=handoff_result)
    profile_catalog: list[dict[str, Any]] = []
    strategy_profiles: list[dict[str, Any]] = []
    internal_stage_changes = 0
    paper_candidates_created = 0
    paper_removal_candidates_created = 0
    slack_attention_alerts_created = 0
    optional_post_handoff_error = ""
    try:
        _update_autonomous_worker_progress(
            context=context,
            phase_name="profile_status_reporting",
            action="discovering_strategy_profiles",
            current_command="_discover_strategy_profiles(config=context.config)",
            rows_processed=len(decision_rows),
            variants_processed=variant_summary["variant_evaluations_count"],
        )
        profile_catalog = _discover_strategy_profiles(config=context.config)
        _update_autonomous_worker_progress(
            context=context,
            phase_name="profile_status_reporting",
            action="building_profile_promotion_and_alert_status",
            current_command="profile_catalog loop",
            rows_processed=len(decision_rows),
            variants_processed=variant_summary["variant_evaluations_count"],
            profiles_processed=len(profile_catalog),
        )
        for profile_row in profile_catalog:
            strategy_id = str(profile_row.get("strategy_id", ""))
            profile_id = str(profile_row.get("profile_id", ""))
            decision = decision_index.get((strategy_id, profile_id), {})
            current_record = {}
            promotion_getter = getattr(context.usage_ledger, "get_strategy_promotion", None)
            if callable(promotion_getter):
                current_record = dict(
                    promotion_getter(strategy_id=strategy_id, profile_id=profile_id) or {}
                )
            current_stage = _derive_internal_stage(decision=decision, promotion=current_record)
            execution_permission = "none"
            if bool(current_record.get("live_approved")):
                execution_permission = "live_approved"
            elif bool(current_record.get("paper_approved")):
                execution_permission = "paper_approved"
            alert_count = _create_manual_review_alerts(
                context=context,
                strategy_id=strategy_id,
                profile_id=profile_id,
                stage=current_stage,
            )
            paper_candidate_alert_open = _is_attention_alert_open(
                context=context,
                event_type="paper_candidate",
                strategy_id=strategy_id,
                profile_id=profile_id,
            )
            paper_removal_candidate_alert_open = _is_attention_alert_open(
                context=context,
                event_type="paper_removal_candidate",
                strategy_id=strategy_id,
                profile_id=profile_id,
            )
            research_evaluated = bool(decision)
            paper_sim_evaluated = bool(int(decision.get("outcomes_recorded", 0) or 0) > 0)
            skipped_reasons = list(decision.get("blocker_reasons", []) or [])
            if not research_evaluated:
                skipped_reasons.append("no_research_cycle_decision_recorded")
            if not paper_sim_evaluated:
                skipped_reasons.append("no_paper_sim_evidence_recorded")
            if current_stage != "research_only":
                internal_stage_changes += 1
            if current_stage == "paper_candidate":
                paper_candidates_created += 1
            if current_stage == "paper_removal_candidate":
                paper_removal_candidates_created += 1
            slack_attention_alerts_created += alert_count
            strategy_profiles.append(
                {
                    **profile_row,
                    "research_evaluated": research_evaluated,
                    "paper_sim_evaluated": paper_sim_evaluated,
                    "skipped_reasons": skipped_reasons,
                    "internal_stage": current_stage,
                    "execution_permission": execution_permission,
                    "paper_candidate_alert_open": paper_candidate_alert_open,
                    "paper_removal_candidate_alert_open": paper_removal_candidate_alert_open,
                }
            )
    except Exception as exc:
        optional_post_handoff_error = f"{type(exc).__name__}: {exc}"
    promotion_changes = [
        {
            "strategy_id": str(item.get("strategy_id", "")),
            "profile_id": str(item.get("profile_id", "")),
            "recommendation": str(item.get("internal_stage", "research_only")),
            "stage": str(item.get("internal_stage", "research_only")),
        }
        for item in strategy_profiles
    ]
    result = {
        "status": "ok",
        "triggered": True,
        "research_cycle_id": report.tick_id,
        "decisions_recorded": len(decision_rows),
        "timeframes_used": list(research_state.get("timeframes_used", []) or []),
        "timeframes_skipped": list(research_state.get("timeframes_skipped", []) or []),
        "promotion_changes": promotion_changes,
        "manual_approval_required": any(
            str(item.get("stage", "")) in {"paper_candidate", "live_candidate"}
            for item in promotion_changes
        ),
        "strategy_profiles": strategy_profiles,
        "strategy_profiles_discovered": len(strategy_profiles),
        "strategy_profiles_evaluated": sum(
            1 for item in strategy_profiles if bool(item.get("research_evaluated"))
        ),
        "strategy_profiles_skipped": sum(
            1 for item in strategy_profiles if not bool(item.get("research_evaluated"))
        ),
        "internal_stage_changes": internal_stage_changes,
        "paper_candidates_created": paper_candidates_created,
        "paper_removal_candidates_created": paper_removal_candidates_created,
        "slack_attention_alerts_created": slack_attention_alerts_created,
        "broker_orders_created": 0,
        "live_orders_created": 0,
        "auto_paper_approved": 0,
        "auto_paper_removed": 0,
        "auto_live_approved": 0,
        "auto_live_removed": 0,
        "live_execution_remains_disabled": bool(
            research_state.get("live_execution_remains_disabled", True)
        ),
        "research_cycle_persisted": bool(getattr(report, "persisted_tick_run", False)),
        "research_cycle_persistence_error": str(getattr(report, "persistence_error", "") or ""),
        "variant_research_cycle": variant_cycle_report,
        "optional_post_handoff_status": "failed" if optional_post_handoff_error else "completed",
        "optional_post_handoff_reason": optional_post_handoff_error,
        **diagnostics,
    }
    result["paper_candidates_created"] = paper_candidates_created
    result["paper_removal_candidates_created"] = paper_removal_candidates_created
    result["attention_alerts_created"] = max(
        int(result.get("attention_alerts_created", 0) or 0),
        slack_attention_alerts_created,
    )
    result["attention_alerts_resolved"] = 1 if decision_rows else 0
    _update_autonomous_worker_progress(
        context=context,
        phase_name="god_cycle",
        action="attaching_or_running_research_god_cycle",
        current_command="_attach_research_god_cycle_result(context, result)",
        rows_processed=len(decision_rows),
        variants_processed=variant_summary["variant_evaluations_count"],
        profiles_processed=len(strategy_profiles),
    )
    _attach_research_god_cycle_result(context=context, result=result)
    _update_autonomous_worker_progress(
        context=context,
        phase_name="finalising",
        action="storing_final_autonomous_learning_result",
        current_command="_store_runtime_snapshot(context, result)",
        rows_processed=len(decision_rows),
        variants_processed=variant_summary["variant_evaluations_count"],
        profiles_processed=len(strategy_profiles),
    )
    _store_runtime_snapshot(context=context, result=result)
    return result


def _base_diagnostics(*, context: Any) -> dict[str, Any]:
    return {
        "autonomous_learning_called": False,
        "research_cycle_enabled": False,
        "research_cycle_due": False,
        "research_cycle_skipped_reason": "",
        "research_cycle_started": False,
        "research_cycle_completed": False,
        "research_cycle_source": "real_heartbeat",
        "research_cycle_id": "",
        "research_decisions_written": 0,
        "usable_decisions_count": 0,
        "variant_research_cycle_completed": False,
        "variant_research_cycle_promotion_happened": "no",
        "variant_research_cycle_paper_execution_has_enabled_exact_variant": "no",
        "variant_research_previous_identity_exhausted": "",
        "variant_research_next_identity_selected": "",
        "variant_research_next_identity_ran": "no",
        "variant_research_follow_up_promotion_happened": "no",
        "variant_research_follow_up_paper_execution_has_enabled_exact_variant": "no",
        "research_god_cycle_status": "",
        "research_god_cycle_not_run_reason": "",
        "research_god_cycle_final_verdict": "",
        "research_god_cycle_steps_run": 0,
        "research_god_cycle_stop_reason": "",
        "research_god_cycle_report_artifact_path": "",
        "research_god_cycle_report_artifact_path_reason": "",
        "research_god_cycle_async": "no",
        "research_god_cycle_worker_status": "",
        "research_god_cycle_worker_started": False,
        "research_god_cycle_worker_pid": "",
        "research_god_cycle_worker_log_path": "",
        "research_god_cycle_max_runtime_minutes": 0,
        "research_god_cycle_enabled_for_autonomous": "unknown",
        "research_god_cycle_enabled_reason": "",
        "scheduled_research_action_type": "not_started",
        "scheduled_research_basic_cycle": "not_run",
        "scheduled_research_variant_cycle": "not_run",
        "scheduled_research_autopilot": "not_run",
        "scheduled_research_god_cycle": "not_run",
        "scheduled_variant_evaluations_count": 0,
        "scheduled_generated_candidates_count": 0,
        "scheduled_generated_candidates_replayed_count": 0,
        "scheduled_pending_variants_consumed_count": 0,
        "scheduled_worker_skip_reason": "",
        "paper_candidates_created": 0,
        "paper_removal_candidates_created": 0,
        "attention_alerts_resolved": 0,
        "attention_alerts_created": 0,
        "heartbeat_tick_id": str(getattr(context, "tick_id", "") or ""),
        "research_cycle_enabled_raw_value": "",
        "research_cycle_enabled_env_file_value": "",
        "research_cycle_enabled_value_source": "",
        "research_cycle_env_path": "",
        "research_cycle_last_started_at": "",
        "research_cycle_min_interval_minutes": 0,
        "forced_research_cycle": False,
        "parent_process_mode": "unknown",
        "command_source": "unknown",
        "cycle_origin": "unknown",
        "autonomous_learning_async": "no",
        "autonomous_learning_worker_status": "",
        "autonomous_learning_worker_process_status": "",
        "autonomous_learning_worker_job_status": "",
        "autonomous_learning_worker_job_status_reason": "",
        "autonomous_learning_worker_research_cycle_status": "",
        "autonomous_learning_worker_research_cycle_status_reason": "",
        "autonomous_learning_worker_research_god_cycle_status": "",
        "autonomous_learning_worker_research_god_cycle_not_run_reason": "",
        "autonomous_learning_worker_started": False,
        "autonomous_learning_worker_pid": "",
        "autonomous_learning_worker_started_at": "",
        "autonomous_learning_worker_log_path": "",
        "autonomous_learning_worker_latest_report_path": "",
        "autonomous_learning_worker_latest_report_path_reason": "",
        "autonomous_learning_worker_stale_recovered": "no",
        "autonomous_learning_worker_stale_pid": "",
        "top_blocker": "",
        "blockers": [],
        "lock_owner_pid": "",
        "lock_owner_command": "",
        "lock_owner_research_cycle_id": "",
        "lock_owner_started_at": "",
        "lock_owner_elapsed_seconds": 0.0,
        "lock_owner_runtime_phase": "",
        "lock_owner_db_operation": "",
        "lock_owner_last_progress_at": "",
        "lock_owner_status": "",
        "lock_owner_reached_replay_execution": "no",
        "lock_owner_reached_variant_research_handoff": "no",
        "lock_owner_making_progress": "unknown",
        "lock_owner_persisted_result_hint": "",
    }


def _update_autonomous_worker_progress(
    *,
    context: Any,
    phase_name: str,
    action: str,
    current_command: str,
    rows_processed: int | None = None,
    variants_processed: int | None = None,
    profiles_processed: int | None = None,
) -> None:
    """Best-effort status update for detached research-only workers.

    This writes only operator diagnostics into the worker status file. It never
    changes research decisions, paper/live gates, alerts, broker routes, or
    promotion state.
    """

    metadata = getattr(context, "metadata", {}) if context is not None else {}
    status_path_text = str(metadata.get("autonomous_worker_status_path", "") or "").strip()
    if not status_path_text:
        return
    status_path = Path(status_path_text)
    now = datetime.now().astimezone()
    phase_state = context.state.setdefault("_autonomous_worker_phase_progress", {})
    phase_started_by_name = phase_state.setdefault("phase_started_at", {})
    if not isinstance(phase_started_by_name, dict):
        phase_started_by_name = {}
        phase_state["phase_started_at"] = phase_started_by_name
    phase_started_at = str(phase_started_by_name.get(phase_name, "") or "")
    if not phase_started_at:
        phase_started_at = now.isoformat()
        phase_started_by_name[phase_name] = phase_started_at
    phase_started_dt = _coerce_datetime(phase_started_at) or now

    existing = _read_worker_status_payload(status_path)
    worker_started_at = (
        _coerce_datetime(str(existing.get("started_at", "") or ""))
        or _coerce_datetime(str(metadata.get("autonomous_worker_started_at", "") or ""))
        or getattr(context, "started_at", None)
        or now
    )
    if not isinstance(worker_started_at, datetime):
        worker_started_at = now
    command = str(current_command or metadata.get("autonomous_worker_command", "") or "")
    payload = {
        **existing,
        "status": "running",
        "worker_status": "running",
        "worker_process_status": "running",
        "worker_job_status": str(existing.get("worker_job_status", "") or "noop"),
        "worker_job_status_reason": "worker_process_running",
        "pid": int(existing.get("pid", 0) or os.getpid()),
        "started_at": worker_started_at.isoformat(),
        "log_path": str(
            existing.get("log_path", "")
            or metadata.get("autonomous_worker_log_path", "")
            or status_path.parent / "worker.log"
        ),
        "latest_report_path": _status_path_value(existing.get("latest_report_path", "-")),
        "latest_report_path_reason": str(
            existing.get("latest_report_path_reason", "") or "worker_process_running"
        ),
        "current_step": "run_autonomous_learning_cycle",
        "current_phase": phase_name,
        "current_phase_started_at": phase_started_at,
        "current_phase_elapsed_seconds": round(max(0.0, (now - phase_started_dt).total_seconds()), 3),
        "current_action": f"{phase_name}:{action}",
        "current_command": command,
        "elapsed_seconds": round(max(0.0, (now - worker_started_at).total_seconds()), 3),
        "last_progress_at": now.isoformat(),
        "status_updated_at": now.isoformat(),
        "safety_statement": "Research-only autonomous-learning worker; paper/live gates remain unchanged.",
        **_autonomous_worker_runtime_budget_summary(context=context),
    }
    if rows_processed is not None:
        payload["rows_processed"] = int(rows_processed)
    if variants_processed is not None:
        payload["variants_processed"] = int(variants_processed)
    if profiles_processed is not None:
        payload["profiles_processed"] = int(profiles_processed)
    try:
        _write_json(status_path, payload)
    except OSError:
        return


def _read_worker_status_payload(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        decoded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _autonomous_worker_runtime_budget_summary(*, context: Any) -> dict[str, Any]:
    variant_kwargs = _variant_research_run_kwargs(context=context)
    variant_seconds = int(variant_kwargs.get("max_runtime_seconds", 0) or 0)
    _max_steps, god_minutes, _idea_batch_size, _max_generated_ideas = (
        _research_god_cycle_runtime_options(context=context)
    )
    return {
        "whole_worker_runtime_cap": "none",
        "basic_research_cycle_budget": "none",
        "variant_research_budget": f"{variant_seconds}s" if variant_seconds > 0 else "none",
        "god_cycle_budget": f"{god_minutes}m",
    }


def _should_handoff_autonomous_learning(*, context: Any) -> bool:
    process_mode = str(getattr(context, "metadata", {}).get("process_mode", "") or "")
    return process_mode in {"heartbeat_service", "control_heartbeat_once"}


def _status_path_value(value: Any) -> str:
    text = str(value or "").strip()
    return text if text and text != "-" else "-"


def _autonomous_learning_worker_process_status(worker_status: str) -> str:
    normalized = str(worker_status or "").strip().lower()
    if normalized in {"started", "running"}:
        return "running"
    if normalized in {"completed", "complete"}:
        return "completed"
    if normalized in {"failed", "error"}:
        return "failed"
    if normalized in {"stale", "stale_lock_recovered"}:
        return "stale"
    if normalized == "already_running":
        return "already_running"
    return normalized or "failed"


def _research_cycle_blocker_summary(research_state: dict[str, Any]) -> dict[str, Any]:
    blockers: list[str] = []
    raw_blockers = research_state.get("blockers", [])
    if isinstance(raw_blockers, list):
        blockers.extend(str(item).strip() for item in raw_blockers if str(item).strip())
    for decision in list(research_state.get("decisions", []) or []):
        if not isinstance(decision, dict):
            continue
        blockers.extend(
            str(reason).strip()
            for reason in list(decision.get("blocker_reasons", []) or [])
            if str(reason).strip()
        )
    deduped = sorted(set(blockers))
    return {
        "top_blocker": deduped[0] if deduped else "",
        "blockers": deduped,
    }


class AutonomousLearningWorkerPaths:
    def __init__(self, *, root: Path) -> None:
        self.root = root

    @classmethod
    def default(cls) -> "AutonomousLearningWorkerPaths":
        return cls(root=PROJECT_ROOT / ".runtime" / "autonomous_learning_worker")

    @property
    def worker_lock_path(self) -> Path:
        return self.root / "worker.lock.json"

    @property
    def worker_log_path(self) -> Path:
        return self.root / "worker.log"

    @property
    def worker_status_path(self) -> Path:
        return self.root / "latest_status.json"


def start_autonomous_learning_worker_if_idle(
    *,
    parent_tick_id: str,
    cycle_origin: str,
    force_research_cycle: bool,
    paths: AutonomousLearningWorkerPaths | None = None,
) -> dict[str, Any]:
    """Launch the full autonomous-learning job outside the heartbeat tick.

    This is the safety boundary that keeps `control.heartbeat` fast. The worker
    may run historical replay, variant research, and the God Cycle, but the
    heartbeat only records pid/log/status metadata and never waits for that work.
    """

    worker_paths = paths or AutonomousLearningWorkerPaths.default()
    worker_paths.root.mkdir(parents=True, exist_ok=True)
    previous_status = _read_worker_lock(worker_paths.worker_status_path)
    existing = _read_worker_lock(worker_paths.worker_lock_path)
    existing_pid_text = str(existing.get("pid", "") or "")
    existing_pid = _to_int(existing.get("pid")) if existing else None
    if existing_pid and _pid_is_running(existing_pid):
        return _autonomous_learning_worker_result(
            worker_status="already_running",
            worker_started=False,
            worker_pid=existing_pid,
            worker_started_at=str(existing.get("started_at", "") or ""),
            worker_log_path=worker_paths.worker_log_path,
            worker_status_path=worker_paths.worker_status_path,
            latest_report_path=str(previous_status.get("latest_report_path", "") or ""),
            latest_report_path_reason=str(
                previous_status.get("latest_report_path_reason", "") or ""
            ),
            stale_recovered=False,
            stale_pid="",
            previous_status=previous_status,
        )

    stale_pid = existing_pid_text
    stale_recovered = bool(existing)
    if stale_recovered:
        _write_json(
            worker_paths.worker_status_path,
            {
                **previous_status,
                "status": "stale",
                "worker_status": "stale",
                "worker_process_status": "stale",
                "worker_job_status": str(
                    previous_status.get("worker_job_status", "") or "failed"
                ),
                "worker_job_status_reason": str(
                    previous_status.get("worker_job_status_reason", "")
                    or "stale_lock_recovered"
                ),
                "stale_pid": stale_pid,
                "recovered_at": datetime.now().astimezone().isoformat(),
                "log_path": str(worker_paths.worker_log_path),
                "latest_report_path": _status_path_value(
                    previous_status.get("latest_report_path", "")
                ),
                "latest_report_path_reason": str(
                    previous_status.get("latest_report_path_reason", "")
                    or "stale_lock_recovered_before_report"
                ),
            },
        )
        _safe_unlink(worker_paths.worker_lock_path)

    started_at = datetime.now().astimezone()
    command = [
        sys.executable,
        "-m",
        "app.framework.runtime.autonomous_learning_worker",
        "--lock-path",
        str(worker_paths.worker_lock_path),
        "--status-path",
        str(worker_paths.worker_status_path),
        "--parent-tick-id",
        str(parent_tick_id or ""),
        "--cycle-origin",
        str(cycle_origin or "manual_cli"),
    ]
    if force_research_cycle:
        command.append("--force-research-cycle")

    try:
        log_handle = worker_paths.worker_log_path.open("a", encoding="utf-8")
        process = subprocess.Popen(
            command,
            cwd=str(PROJECT_ROOT),
            stdout=log_handle,
            stderr=log_handle,
            start_new_session=True,
        )
    except Exception as exc:
        return {
            "worker_status": "error",
            "worker_process_status": "failed",
            "worker_job_status": "failed",
            "worker_job_status_reason": "worker_spawn_error",
            "worker_started": False,
            "worker_pid": "",
            "started_at": "",
            "log_path": str(worker_paths.worker_log_path),
            "status_path": str(worker_paths.worker_status_path),
            "latest_report_path": _status_path_value(previous_status.get("latest_report_path", "")),
            "latest_report_path_reason": str(
                previous_status.get("latest_report_path_reason", "")
                or "worker_spawn_error_before_report"
            ),
            "stale_recovered": "yes" if stale_recovered else "no",
            "stale_pid": stale_pid,
            "error": f"{type(exc).__name__}: {exc}",
            "safety_statement": "Research-only autonomous-learning worker failed to start; paper/live gates remain unchanged.",
        }
    finally:
        try:
            log_handle.close()
        except UnboundLocalError:
            pass

    lock_payload = {
        "pid": process.pid,
        "started_at": started_at.isoformat(),
        "status": "started_by_heartbeat",
        "parent_tick_id": str(parent_tick_id or ""),
        "cycle_origin": str(cycle_origin or "manual_cli"),
        "force_research_cycle": bool(force_research_cycle),
        "command": command,
        "log_path": str(worker_paths.worker_log_path),
        "latest_report_path": _status_path_value(previous_status.get("latest_report_path", "")),
        "latest_report_path_reason": str(
            previous_status.get("latest_report_path_reason", "")
            or "no_completed_worker_report_available"
        ),
        "stale_recovered": "yes" if stale_recovered else "no",
        "stale_pid": stale_pid,
        "safety_statement": "Research-only autonomous-learning worker; paper/live gates remain unchanged.",
    }
    _write_json(worker_paths.worker_lock_path, lock_payload)
    _write_json(
        worker_paths.worker_status_path,
        {
            **lock_payload,
            "worker_status": "started",
            "worker_process_status": "running",
            "worker_job_status": "noop",
            "worker_job_status_reason": "worker_process_running",
            "worker_started": True,
            "status_path": str(worker_paths.worker_status_path),
        },
    )
    return _autonomous_learning_worker_result(
        worker_status="started",
        worker_started=True,
        worker_pid=process.pid,
        worker_started_at=started_at.isoformat(),
        worker_log_path=worker_paths.worker_log_path,
        worker_status_path=worker_paths.worker_status_path,
        latest_report_path=str(previous_status.get("latest_report_path", "") or ""),
        latest_report_path_reason=str(previous_status.get("latest_report_path_reason", "") or ""),
        stale_recovered=stale_recovered,
        stale_pid=stale_pid,
        previous_status=previous_status,
    )


def _autonomous_learning_worker_result(
    *,
    worker_status: str,
    worker_started: bool,
    worker_pid: int | str,
    worker_started_at: str,
    worker_log_path: Path,
    worker_status_path: Path,
    latest_report_path: str,
    latest_report_path_reason: str,
    stale_recovered: bool,
    stale_pid: str,
    previous_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    previous_status = previous_status or {}
    process_status = _autonomous_learning_worker_process_status(worker_status)
    report_path = _status_path_value(latest_report_path)
    report_path_reason = str(
        latest_report_path_reason
        or previous_status.get("latest_report_path_reason", "")
        or ("worker_process_running" if process_status == "running" else "")
        or "no_completed_worker_report_available"
    )
    return {
        "worker_status": str(worker_status or ""),
        "worker_process_status": process_status,
        "worker_job_status": str(
            previous_status.get("worker_job_status", "")
            or ("noop" if process_status in {"running", "already_running", "stale"} else "failed")
        ),
        "worker_job_status_reason": str(
            previous_status.get("worker_job_status_reason", "")
            or ("worker_process_running" if process_status == "running" else process_status)
        ),
        "worker_started": bool(worker_started),
        "worker_pid": str(worker_pid or ""),
        "started_at": str(worker_started_at or ""),
        "log_path": str(worker_log_path),
        "status_path": str(worker_status_path),
        "latest_report_path": report_path,
        "latest_report_path_reason": report_path_reason,
        "stale_recovered": "yes" if stale_recovered else "no",
        "stale_pid": str(stale_pid or ""),
        "safety_statement": "Research-only autonomous-learning worker; paper/live gates remain unchanged.",
    }


def _autonomous_learning_worker_snapshot(worker: dict[str, Any]) -> dict[str, Any]:
    return {
        "autonomous_learning_async": "yes",
        "autonomous_learning_worker_status": str(worker.get("worker_status", "") or ""),
        "autonomous_learning_worker_process_status": str(
            worker.get("worker_process_status", "")
            or _autonomous_learning_worker_process_status(str(worker.get("worker_status", "") or ""))
        ),
        "autonomous_learning_worker_job_status": str(worker.get("worker_job_status", "") or ""),
        "autonomous_learning_worker_job_status_reason": str(
            worker.get("worker_job_status_reason", "") or ""
        ),
        "autonomous_learning_worker_research_cycle_status": str(
            worker.get("research_cycle_status", "") or ""
        ),
        "autonomous_learning_worker_research_cycle_status_reason": str(
            worker.get("research_cycle_status_reason", "") or ""
        ),
        "autonomous_learning_worker_research_god_cycle_status": str(
            worker.get("research_god_cycle_status", "") or ""
        ),
        "autonomous_learning_worker_research_god_cycle_not_run_reason": str(
            worker.get("research_god_cycle_not_run_reason", "") or ""
        ),
        "autonomous_learning_worker_started": bool(worker.get("worker_started", False)),
        "autonomous_learning_worker_pid": str(worker.get("worker_pid", "") or ""),
        "autonomous_learning_worker_started_at": str(worker.get("started_at", "") or ""),
        "autonomous_learning_worker_log_path": str(worker.get("log_path", "") or ""),
        "autonomous_learning_worker_latest_report_path": _status_path_value(
            worker.get("latest_report_path", "")
        ),
        "autonomous_learning_worker_latest_report_path_reason": str(
            worker.get("latest_report_path_reason", "") or ""
        ),
        "autonomous_learning_worker_stale_recovered": str(
            worker.get("stale_recovered", "no") or "no"
        ),
        "autonomous_learning_worker_stale_pid": str(worker.get("stale_pid", "") or ""),
    }


def _attach_research_god_cycle_result(*, context: Any, result: dict[str, Any]) -> None:
    """Start the shared God Cycle engine from heartbeat/autopilot context.

    The real heartbeat starts the long God Cycle in its own process and records
    a pid/log handoff. This keeps the control heartbeat responsive while the
    worker remains research-only and unable to approve broker paper/live.
    """

    real_god_cycle_runner = ResearchGodCycleRunner.__module__ == "app.framework.reporting.research_god_cycle"
    config = getattr(context, "config", None)
    if real_god_cycle_runner and not _research_god_cycle_enabled(config=config):
        god_cycle = {
            "research_god_cycle_status": "skipped",
            "final_verdict": "Skipped",
            "steps_run": 0,
            "stop_reason": "research_god_cycle_disabled_by_config",
            "report_artifact_path": "-",
            "paper_trading_allowed": "no",
            "safety_statement": "Research-only God Cycle is disabled by config; paper/live gates remain unchanged.",
        }
        result["research_god_cycle"] = god_cycle
        result["research_god_cycle_status"] = "skipped"
        result["research_god_cycle_not_run_reason"] = "research_god_cycle_disabled_by_config"
        result["research_god_cycle_final_verdict"] = "Skipped"
        result["research_god_cycle_steps_run"] = 0
        result["research_god_cycle_stop_reason"] = "research_god_cycle_disabled_by_config"
        result["research_god_cycle_report_artifact_path"] = "-"
        result["research_god_cycle_report_artifact_path_reason"] = "research_god_cycle_disabled_by_config"
        result["research_god_cycle_max_runtime_minutes"] = 0
        result["research_god_cycle_enabled_for_autonomous"] = "no"
        result["research_god_cycle_enabled_reason"] = "research_god_cycle_disabled_by_config"
        return
    if real_god_cycle_runner and not _automatic_god_cycle_operations_store_available(config=config):
        god_cycle = {
            "research_god_cycle_status": "skipped",
            "final_verdict": "Skipped",
            "steps_run": 0,
            "stop_reason": "postgres_operations_store_required_for_automatic_god_cycle",
            "report_artifact_path": "-",
        }
        result["research_god_cycle"] = god_cycle
        result["research_god_cycle_status"] = "skipped"
        result["research_god_cycle_not_run_reason"] = "postgres_operations_store_required_for_automatic_god_cycle"
        result["research_god_cycle_final_verdict"] = "Skipped"
        result["research_god_cycle_steps_run"] = 0
        result["research_god_cycle_stop_reason"] = "postgres_operations_store_required_for_automatic_god_cycle"
        result["research_god_cycle_report_artifact_path"] = "-"
        result["research_god_cycle_report_artifact_path_reason"] = (
            "postgres_operations_store_required_for_automatic_god_cycle"
        )
        return

    max_steps, max_runtime_minutes, idea_batch_size, max_generated_ideas = (
        _research_god_cycle_runtime_options(context=context)
    )
    if real_god_cycle_runner and _should_handoff_autonomous_learning(context=context):
        god_cycle = start_research_god_cycle_worker_if_idle(
            max_steps=max_steps,
            max_runtime_minutes=max_runtime_minutes,
            idea_batch_size=idea_batch_size,
            max_generated_ideas=max_generated_ideas,
            no_notify=not bool(getattr(context.config, "research_god_cycle_notify_enabled", True)),
        )
        result["research_god_cycle"] = god_cycle
        result["research_god_cycle_status"] = str(
            god_cycle.get("research_god_cycle_status", "") or ""
        )
        result["research_god_cycle_final_verdict"] = str(
            god_cycle.get("final_verdict", "") or ""
        )
        result["research_god_cycle_steps_run"] = int(god_cycle.get("steps_run", 0) or 0)
        result["research_god_cycle_stop_reason"] = str(god_cycle.get("stop_reason", "") or "")
        result["research_god_cycle_report_artifact_path"] = str(
            god_cycle.get("report_artifact_path", "") or "-"
        )
        if result["research_god_cycle_report_artifact_path"] == "-":
            result["research_god_cycle_report_artifact_path_reason"] = str(
                result.get("research_god_cycle_stop_reason", "")
                or "research_god_cycle_still_running"
            )
        result["research_god_cycle_async"] = "yes"
        result["research_god_cycle_worker_status"] = str(god_cycle.get("worker_status", "") or "")
        result["research_god_cycle_worker_started"] = bool(god_cycle.get("worker_started", False))
        result["research_god_cycle_worker_pid"] = str(god_cycle.get("worker_pid", "") or "")
        result["research_god_cycle_worker_log_path"] = str(god_cycle.get("worker_log_path", "") or "")
        result["research_god_cycle_max_runtime_minutes"] = max_runtime_minutes
        return

    try:
        runner = ResearchGodCycleRunner(
            config=context.config,
            usage_ledger=context.usage_ledger,
        )
        god_cycle = runner.run(
            max_steps=max(1, max_steps),
            max_runtime_minutes=max(1, max_runtime_minutes),
            dry_run=False,
            no_notify=not bool(getattr(context.config, "research_god_cycle_notify_enabled", True)),
            notify_test=False,
            automatic=True,
            persist_final_checkpoint=False,
            idea_batch_size=idea_batch_size,
            max_generated_ideas=max_generated_ideas,
        )
    except Exception as exc:
        god_cycle = {
            "research_god_cycle_status": "error",
            "final_verdict": "Blocked/Error",
            "steps_run": 0,
            "stop_reason": "research_god_cycle_error",
            "error": f"{type(exc).__name__}: {exc}",
            "paper_trading_allowed": "no",
            "safety_statement": "Research-only God Cycle failed before completion; paper/live gates remain unchanged.",
        }
    result["research_god_cycle"] = god_cycle
    result["research_god_cycle_status"] = str(
        god_cycle.get("research_god_cycle_status", "") or ""
    )
    result["research_god_cycle_final_verdict"] = str(
        god_cycle.get("final_verdict", "") or ""
    )
    result["research_god_cycle_steps_run"] = int(god_cycle.get("steps_run", 0) or 0)
    result["research_god_cycle_stop_reason"] = str(god_cycle.get("stop_reason", "") or "")
    result["research_god_cycle_report_artifact_path"] = str(
        god_cycle.get("report_artifact_path", "") or "-"
    )
    if result["research_god_cycle_report_artifact_path"] == "-":
        result["research_god_cycle_report_artifact_path_reason"] = str(
            result.get("research_god_cycle_stop_reason", "")
            or "research_god_cycle_report_not_found"
        )
    result["research_god_cycle_max_runtime_minutes"] = max_runtime_minutes


def _automatic_god_cycle_operations_store_available(*, config: Any) -> bool:
    return (
        isinstance(config, RuntimeConfig)
        and bool(str(getattr(config, "database_url", "") or "").strip())
        and str(getattr(config, "operations_db_backend_preference", "") or "").strip() == "postgres"
    )


def _research_god_cycle_enabled(*, config: Any) -> bool:
    return bool(getattr(config, "research_god_cycle_enabled", True))


def _research_god_cycle_runtime_options(*, context: Any) -> tuple[int, int, int, int]:
    config = context.config
    max_steps = int(
        getattr(config, "research_god_cycle_max_steps", 0)
        or getattr(config, "autonomous_runtime_phase_max_iterations", 0)
        or 5
    )
    forced_seconds = int(getattr(config, "forced_one_shot_research_max_runtime_seconds", 0) or 0)
    max_runtime_minutes = int(
        getattr(config, "research_god_cycle_max_runtime_minutes", 0)
        or (max(1, forced_seconds // 60) if forced_seconds > 0 else 30)
    )
    idea_batch_size = int(getattr(config, "research_god_cycle_idea_batch_size", 0) or 5)
    max_generated_ideas = int(
        getattr(config, "research_god_cycle_max_generated_ideas", 0) or 25
    )
    return (
        max(1, max_steps),
        max(1, max_runtime_minutes),
        max(1, idea_batch_size),
        max(1, max_generated_ideas),
    )


def _autonomous_research_mode_diagnostics(*, context: Any) -> dict[str, Any]:
    _max_steps, max_runtime_minutes, _idea_batch_size, _max_generated_ideas = (
        _research_god_cycle_runtime_options(context=context)
    )
    real_god_cycle_runner = (
        ResearchGodCycleRunner.__module__
        == "app.framework.reporting.research_god_cycle"
    )
    operations_store_available = _automatic_god_cycle_operations_store_available(
        config=getattr(context, "config", None)
    )
    raw_runtime = int(
        getattr(context.config, "research_god_cycle_max_runtime_minutes", 0) or 0
    )
    forced_seconds = int(
        getattr(context.config, "forced_one_shot_research_max_runtime_seconds", 0) or 0
    )
    if real_god_cycle_runner and not _research_god_cycle_enabled(config=getattr(context, "config", None)):
        enabled = "no"
        reason = "research_god_cycle_disabled_by_config"
    elif real_god_cycle_runner and not operations_store_available:
        enabled = "no"
        reason = "postgres_operations_store_required_for_automatic_god_cycle"
    elif raw_runtime <= 0 and forced_seconds <= 0:
        enabled = "yes"
        reason = "enabled_with_default_runtime"
    elif raw_runtime <= 0:
        enabled = "yes"
        reason = "enabled_from_forced_one_shot_runtime"
    else:
        enabled = "yes"
        reason = "enabled_from_research_god_cycle_max_runtime_minutes"
    return {
        "research_god_cycle_enabled_for_autonomous": enabled,
        "research_god_cycle_enabled_reason": reason,
        "research_god_cycle_max_runtime_minutes": max_runtime_minutes,
    }


class ResearchGodCycleWorkerPaths:
    def __init__(self, *, root: Path) -> None:
        self.root = root

    @classmethod
    def default(cls) -> "ResearchGodCycleWorkerPaths":
        return cls(root=PROJECT_ROOT / ".runtime" / "research_god_cycle_worker")

    @property
    def worker_lock_path(self) -> Path:
        return self.root / "worker.lock.json"

    @property
    def worker_log_path(self) -> Path:
        return self.root / "worker.log"


def start_research_god_cycle_worker_if_idle(
    *,
    max_steps: int,
    max_runtime_minutes: int,
    idea_batch_size: int,
    max_generated_ideas: int,
    no_notify: bool,
    paths: ResearchGodCycleWorkerPaths | None = None,
) -> dict[str, Any]:
    """Launch the automatic God Cycle outside the heartbeat tick.

    The pid lock is deliberately process-based and fail-safe: if a worker pid
    is still alive, the heartbeat records a skip instead of overlapping another
    long research run.
    """

    worker_paths = paths or ResearchGodCycleWorkerPaths.default()
    worker_paths.root.mkdir(parents=True, exist_ok=True)
    existing = _read_worker_lock(worker_paths.worker_lock_path)
    existing_pid = _to_int(existing.get("pid")) if existing else None
    if existing_pid and _pid_is_running(existing_pid):
        return _research_god_cycle_worker_result(
            worker_status="already_running",
            worker_started=False,
            worker_pid=existing_pid,
            worker_log_path=worker_paths.worker_log_path,
            max_steps=max_steps,
            max_runtime_minutes=max_runtime_minutes,
            idea_batch_size=idea_batch_size,
            max_generated_ideas=max_generated_ideas,
        )
    if existing_pid:
        _safe_unlink(worker_paths.worker_lock_path)

    command = [
        sys.executable,
        "-m",
        "app.framework.runtime.research_god_cycle_worker",
        "--max-steps",
        str(max(1, int(max_steps))),
        "--max-runtime-minutes",
        str(max(1, int(max_runtime_minutes))),
        "--idea-batch-size",
        str(max(1, int(idea_batch_size))),
        "--max-generated-ideas",
        str(max(1, int(max_generated_ideas))),
        "--lock-path",
        str(worker_paths.worker_lock_path),
    ]
    if no_notify:
        command.append("--no-notify")

    try:
        log_handle = worker_paths.worker_log_path.open("a", encoding="utf-8")
        process = subprocess.Popen(
            command,
            cwd=str(PROJECT_ROOT),
            stdout=log_handle,
            stderr=log_handle,
            start_new_session=True,
        )
    except Exception as exc:
        return {
            "research_god_cycle_status": "error",
            "final_verdict": "Blocked/Error",
            "steps_run": 0,
            "stop_reason": "research_god_cycle_worker_spawn_error",
            "report_artifact_path": "-",
            "error": f"{type(exc).__name__}: {exc}",
            "paper_trading_allowed": "no",
            "safety_statement": "Research-only God Cycle worker failed to start; paper/live gates remain unchanged.",
            "async_process": "yes",
            "worker_status": "error",
            "worker_started": False,
            "worker_pid": "",
            "worker_log_path": str(worker_paths.worker_log_path),
            "max_steps": max(1, int(max_steps)),
            "max_runtime_minutes": max(1, int(max_runtime_minutes)),
            "idea_batch_size": max(1, int(idea_batch_size)),
            "max_generated_ideas": max(1, int(max_generated_ideas)),
        }
    finally:
        try:
            log_handle.close()
        except UnboundLocalError:
            pass

    _write_json(
        worker_paths.worker_lock_path,
        {
            "pid": process.pid,
            "started_at": datetime.now().astimezone().isoformat(),
            "status": "started_by_heartbeat",
            "command": command,
            "max_steps": max(1, int(max_steps)),
            "max_runtime_minutes": max(1, int(max_runtime_minutes)),
            "idea_batch_size": max(1, int(idea_batch_size)),
            "max_generated_ideas": max(1, int(max_generated_ideas)),
        },
    )
    return _research_god_cycle_worker_result(
        worker_status="started",
        worker_started=True,
        worker_pid=process.pid,
        worker_log_path=worker_paths.worker_log_path,
        max_steps=max_steps,
        max_runtime_minutes=max_runtime_minutes,
        idea_batch_size=idea_batch_size,
        max_generated_ideas=max_generated_ideas,
    )


def _research_god_cycle_worker_result(
    *,
    worker_status: str,
    worker_started: bool,
    worker_pid: int,
    worker_log_path: Path,
    max_steps: int,
    max_runtime_minutes: int,
    idea_batch_size: int,
    max_generated_ideas: int,
) -> dict[str, Any]:
    if worker_status == "started":
        status = "started_async"
        verdict = "Spawned"
        stop_reason = "spawned_as_background_process"
    else:
        status = "already_running"
        verdict = "Already Running"
        stop_reason = "research_god_cycle_already_running"
    return {
        "research_god_cycle_status": status,
        "final_verdict": verdict,
        "steps_run": 0,
        "stop_reason": stop_reason,
        "report_artifact_path": "-",
        "paper_trading_allowed": "no",
        "safety_statement": "Research-only God Cycle is detached from the heartbeat; paper/live gates remain unchanged.",
        "async_process": "yes",
        "worker_status": worker_status,
        "worker_started": bool(worker_started),
        "worker_pid": int(worker_pid),
        "worker_log_path": str(worker_log_path),
        "max_steps": max(1, int(max_steps)),
        "max_runtime_minutes": max(1, int(max_runtime_minutes)),
        "idea_batch_size": max(1, int(idea_batch_size)),
        "max_generated_ideas": max(1, int(max_generated_ideas)),
    }


def _read_worker_lock(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, sort_keys=True, default=str), encoding="utf-8")


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return


def _pid_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _to_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _research_cycle_due_state(*, context: Any) -> dict[str, Any]:
    if _force_research_cycle_requested(context=context):
        latest = {}
        getter = getattr(context.usage_ledger, "latest_real_heartbeat_research_cycle_summary", None)
        if callable(getter):
            latest = dict(getter() or {})
        return {
            "due": True,
            "reason": "forced_interval_bypass",
            "last_started_at": str(latest.get("latest_real_research_cycle_started_at", "") or ""),
            "min_interval_minutes": max(
                0,
                int(getattr(context.config, "research_cycle_min_interval_minutes", 0) or 0),
            ),
        }
    min_interval_minutes = max(
        0,
        int(getattr(context.config, "research_cycle_min_interval_minutes", 0) or 0),
    )
    getter = getattr(context.usage_ledger, "latest_real_heartbeat_research_cycle_summary", None)
    latest = dict(getter() or {}) if callable(getter) else {}
    if min_interval_minutes <= 0 or not latest:
        return {
            "due": True,
            "reason": "",
            "last_started_at": str(latest.get("latest_real_research_cycle_started_at", "") or ""),
            "min_interval_minutes": min_interval_minutes,
        }
    last_started_at = _coerce_datetime(latest.get("latest_real_research_cycle_started_at"))
    now = getattr(context, "started_at", None)
    if not isinstance(now, datetime):
        now = datetime.now().astimezone()
    if last_started_at is None:
        return {
            "due": True,
            "reason": "",
            "last_started_at": str(latest.get("latest_real_research_cycle_started_at", "") or ""),
            "min_interval_minutes": min_interval_minutes,
        }
    elapsed_seconds = (now - last_started_at).total_seconds()
    if elapsed_seconds < float(min_interval_minutes * 60):
        return {
            "due": False,
            "reason": "not_due_yet",
            "last_started_at": last_started_at.isoformat(),
            "min_interval_minutes": min_interval_minutes,
        }
    return {
        "due": True,
        "reason": "",
        "last_started_at": last_started_at.isoformat(),
        "min_interval_minutes": min_interval_minutes,
    }


def _coerce_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _store_runtime_snapshot(*, context: Any, result: dict[str, Any]) -> None:
    result.update(_scheduled_research_summary(result))
    context.state["autonomous_learning"] = result
    heartbeat = dict(context.state.get("heartbeat", {}) or {})
    heartbeat["autonomous_learning"] = {
        key: result.get(key)
        for key in (
            "status",
            "reason",
            "autonomous_learning_called",
            "research_cycle_enabled",
            "research_cycle_enabled_raw_value",
            "research_cycle_enabled_env_file_value",
            "research_cycle_enabled_value_source",
            "research_cycle_env_path",
            "cycle_origin",
            "parent_process_mode",
            "command_source",
            "forced_research_cycle",
            "autonomous_learning_async",
            "autonomous_learning_worker_status",
            "autonomous_learning_worker_process_status",
            "autonomous_learning_worker_job_status",
            "autonomous_learning_worker_job_status_reason",
            "autonomous_learning_worker_research_cycle_status",
            "autonomous_learning_worker_research_cycle_status_reason",
            "autonomous_learning_worker_research_god_cycle_status",
            "autonomous_learning_worker_research_god_cycle_not_run_reason",
            "autonomous_learning_worker_started",
            "autonomous_learning_worker_pid",
            "autonomous_learning_worker_started_at",
            "autonomous_learning_worker_log_path",
            "autonomous_learning_worker_latest_report_path",
            "autonomous_learning_worker_latest_report_path_reason",
            "autonomous_learning_worker_stale_recovered",
            "autonomous_learning_worker_stale_pid",
            "research_cycle_due",
            "research_cycle_skipped_reason",
            "research_cycle_last_started_at",
            "research_cycle_min_interval_minutes",
            "research_cycle_started",
            "research_cycle_completed",
            "research_cycle_source",
            "research_cycle_id",
            "research_decisions_written",
            "usable_decisions_count",
            "paper_candidates_created",
            "paper_removal_candidates_created",
            "attention_alerts_resolved",
            "attention_alerts_created",
            "research_cycle_persisted",
            "research_cycle_persistence_error",
            "variant_research_cycle_completed",
            "variant_research_cycle_promotion_happened",
            "variant_research_cycle_paper_execution_has_enabled_exact_variant",
            "variant_research_previous_identity_exhausted",
            "variant_research_next_identity_selected",
            "variant_research_next_identity_ran",
            "variant_research_follow_up_promotion_happened",
            "variant_research_follow_up_paper_execution_has_enabled_exact_variant",
            "research_god_cycle_status",
            "research_god_cycle_not_run_reason",
            "research_god_cycle_final_verdict",
            "research_god_cycle_steps_run",
            "research_god_cycle_stop_reason",
            "research_god_cycle_report_artifact_path",
            "research_god_cycle_report_artifact_path_reason",
            "research_god_cycle_async",
            "research_god_cycle_worker_status",
            "research_god_cycle_worker_started",
            "research_god_cycle_worker_pid",
            "research_god_cycle_worker_log_path",
            "research_god_cycle_max_runtime_minutes",
            "research_god_cycle_enabled_for_autonomous",
            "research_god_cycle_enabled_reason",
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
            "top_blocker",
            "blockers",
            "lock_owner_pid",
            "lock_owner_command",
            "lock_owner_research_cycle_id",
            "lock_owner_started_at",
            "lock_owner_elapsed_seconds",
            "lock_owner_runtime_phase",
            "lock_owner_db_operation",
            "lock_owner_last_progress_at",
            "lock_owner_status",
            "lock_owner_reached_replay_execution",
            "lock_owner_reached_variant_research_handoff",
            "lock_owner_making_progress",
            "lock_owner_persisted_result_hint",
        )
    }
    context.state["heartbeat"] = heartbeat


def _scheduled_research_summary(result: dict[str, Any]) -> dict[str, Any]:
    research_completed = bool(result.get("research_cycle_completed"))
    research_started = bool(result.get("research_cycle_started"))
    skipped_reason = str(result.get("research_cycle_skipped_reason", "") or "")
    worker_async = str(result.get("autonomous_learning_async", "") or "") == "yes"
    worker_status = str(result.get("autonomous_learning_worker_status", "") or "")
    variant_report = dict(result.get("variant_research_cycle", {}) or {})
    variant_summary = _variant_research_activity_summary(variant_report)
    variant_completed = bool(result.get("variant_research_cycle_completed"))
    if variant_summary["variant_evaluations_count"] > 0:
        variant_completed = True
    god_cycle = dict(result.get("research_god_cycle", {}) or {})
    god_status = str(result.get("research_god_cycle_status", "") or "").strip()
    if not god_status and god_cycle:
        god_status = str(god_cycle.get("research_god_cycle_status", "") or "").strip()
    normalized_god = _scheduled_god_cycle_status(god_status)
    generated_created, generated_replayed = _generated_candidate_counts(god_cycle)
    if str(result.get("status", "") or "") == "disabled":
        action_type = "research_disabled"
    elif worker_async and worker_status == "started":
        action_type = "heartbeat_spawned_autonomous_learning_worker"
    elif worker_async and worker_status == "already_running":
        action_type = "heartbeat_skipped_autonomous_learning_worker_overlap"
    elif skipped_reason == "not_due_yet":
        action_type = "not_due_yet"
    elif skipped_reason == "variant_research_cycle_already_running":
        action_type = "research_cycle_then_variant_research_overlap_skip"
    elif research_completed and variant_completed and normalized_god not in {"", "-", "not_run"}:
        action_type = "research_cycle_variant_research_god_cycle"
    elif research_completed and variant_completed:
        action_type = "research_cycle_variant_research"
    elif research_completed or research_started:
        action_type = "research_cycle_only"
    else:
        action_type = str(result.get("reason", "") or "not_started")
    if skipped_reason == "variant_research_cycle_already_running":
        variant_cycle = "skipped_overlap"
    elif variant_completed:
        variant_cycle = "completed"
    elif variant_report:
        variant_cycle = "attempted"
    else:
        variant_cycle = "not_run"
    if normalized_god in {"completed", "running", "blocked", "failed"}:
        autopilot = "via_research_god_cycle"
    else:
        autopilot = "not_run"
    worker_skip_reason = ""
    if skipped_reason in {
        "variant_research_cycle_already_running",
        "autonomous_learning_worker_already_running",
        "research_cycle_already_running",
    }:
        worker_skip_reason = skipped_reason
    return {
        "scheduled_research_action_type": action_type,
        "scheduled_research_basic_cycle": "completed"
        if research_completed
        else ("started" if research_started else "not_run"),
        "scheduled_research_variant_cycle": variant_cycle,
        "scheduled_research_autopilot": autopilot,
        "scheduled_research_god_cycle": normalized_god or "not_run",
        "scheduled_variant_evaluations_count": variant_summary["variant_evaluations_count"],
        "scheduled_pending_variants_consumed_count": variant_summary["pending_variants_consumed_count"],
        "scheduled_generated_candidates_count": generated_created,
        "scheduled_generated_candidates_replayed_count": generated_replayed,
        "scheduled_worker_skip_reason": worker_skip_reason,
    }


def _scheduled_god_cycle_status(status: str) -> str:
    normalized = str(status or "").strip().lower()
    if normalized in {"started", "started_async", "running", "already_running"}:
        return "running"
    if normalized in {"skipped", "not_run", ""}:
        return "not_run"
    if normalized in {"completed", "blocked", "failed"}:
        return normalized
    if normalized == "error":
        return "failed"
    return normalized or "not_run"


def _variant_research_activity_summary(report: dict[str, Any]) -> dict[str, int]:
    evaluations = int(report.get("variants_evaluated_this_run", 0) or 0)
    if evaluations <= 0:
        evaluations = len(list(report.get("evaluated_variant_ids", []) or []))
    pending_consumed = len(list(report.get("pending_variants_marked_evaluated_this_run", []) or []))
    follow_up = dict(report.get("autonomous_research_follow_up", {}) or {})
    follow_up_report = dict(follow_up.get("follow_up_variant_research_cycle", {}) or {})
    if follow_up_report:
        follow_up_summary = _variant_research_activity_summary(follow_up_report)
        evaluations += follow_up_summary["variant_evaluations_count"]
        pending_consumed += follow_up_summary["pending_variants_consumed_count"]
    return {
        "variant_evaluations_count": max(0, evaluations),
        "pending_variants_consumed_count": max(0, pending_consumed),
    }


def _generated_candidate_counts(god_cycle: dict[str, Any]) -> tuple[int, int]:
    ideas = dict(god_cycle.get("new_strategy_ideas", {}) or {})
    created = int(
        ideas.get("generated_candidates_created_count", 0)
        or ideas.get("ideas_queued_count", 0)
        or 0
    )
    replayed = int(ideas.get("generated_candidates_replayed_count", 0) or 0)
    return max(0, created), max(0, replayed)


def _force_research_cycle_requested(*, context: Any) -> bool:
    """Diagnostic-only override for the heartbeat interval gate.

    This flag must only bypass `RESEARCH_CYCLE_MIN_INTERVAL_MINUTES`. It must
    not alter broker/live safety checks, execution permissions, or manual
    approval requirements anywhere else in the control heartbeat.
    """

    diagnostics = dict(context.state.get("diagnostics", {}) or {})
    return bool(diagnostics.get("force_research_cycle"))


def _discover_strategy_profiles(*, config: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for strategy in build_strategy_registry():
        try:
            profiles = strategy.build_profiles(config)
        except Exception:
            continue
        for profile in profiles:
            parameters = dict(getattr(profile, "parameters", {}) or {})
            rows.append(
                {
                    "strategy_id": str(profile.strategy_id),
                    "profile_id": str(profile.profile_id),
                    "asset_classes": list(getattr(profile, "asset_classes", ()) or ()),
                    "research_only_profile": bool(parameters.get("research_only")),
                    "paper_allowed": bool(parameters.get("paper_allowed")),
                    "live_allowed": bool(parameters.get("live_allowed")),
                }
            )
    return rows


def _build_research_cycle_runner(*, context: Any) -> ResearchCycleRunner:
    kwargs = {
        "config": context.config,
        "usage_ledger": context.usage_ledger,
        "source": "real_heartbeat",
        "parent_tick_id": str(getattr(context, "tick_id", "") or ""),
        "cycle_origin": _cycle_origin(context=context),
        "parent_process_mode": str(
            getattr(context, "metadata", {}).get("process_mode", "") or "unknown"
        ),
        "command_source": str(
            getattr(context, "metadata", {}).get("command_source", "") or "unknown"
        ),
        "force_mode": _force_research_cycle_requested(context=context),
    }
    try:
        return ResearchCycleRunner(**kwargs)
    except TypeError as exc:
        message = str(exc)
        if "unexpected keyword argument 'source'" not in message and "unexpected keyword argument 'parent_tick_id'" not in message:
            raise
        return ResearchCycleRunner(
            config=context.config,
            usage_ledger=context.usage_ledger,
        )


def _build_variant_research_cycle_runner(*, context: Any) -> VariantResearchCycleRunner:
    return VariantResearchCycleRunner(
        config=context.config,
        usage_ledger=context.usage_ledger,
    )


def _run_variant_research_cycle(
    *,
    context: Any,
    **overrides: Any,
) -> dict[str, Any]:
    runner = _build_variant_research_cycle_runner(context=context)
    kwargs = {
        **_variant_research_run_kwargs(context=context),
        **overrides,
    }
    if not kwargs:
        return runner.run()
    try:
        return runner.run(**kwargs)
    except TypeError as exc:
        if "unexpected keyword argument" not in str(exc):
            raise
        return runner.run()


def _initial_variant_research_target(*, context: Any) -> dict[str, Any]:
    list_definitions = getattr(context.usage_ledger, "list_strategy_variant_definitions", None)
    if not callable(list_definitions):
        return {"status": "fallback_run_global_variant_cycle"}
    planner = StrategyPortfolioResearchPlannerReport(
        config=context.config,
        usage_ledger=context.usage_ledger,
        operator_mode=True,
    )
    report = planner.build_report()
    current_known_best = dict(report.get("current_known_best_candidate") or {})
    next_actionable = dict(report.get("next_actionable_research_candidate") or {})
    target = current_known_best or next_actionable
    if target and all(
        str(target.get(key, "") or "").strip()
        for key in ("base_strategy_id", "profile_id", "timeframe")
    ):
        return {
            "status": "selected",
            "base_strategy_id": str(target.get("base_strategy_id", "") or ""),
            "profile_id": str(target.get("profile_id", "") or ""),
            "timeframe": str(target.get("timeframe", "") or ""),
            "planner_reason": str(report.get("reason", "") or ""),
        }
    return {
        "status": "no_actionable_research_candidate",
        "why_not": str(report.get("no_actionable_reason", "") or report.get("reason", "") or "planner_returned_no_safe_candidate"),
        "more_data_needed": "yes"
        if str(report.get("minimum_new_data_required", "") or "").strip()
        else "no",
        "operator_action_needed": "yes"
        if str(report.get("next_safe_operator_action", "") or "").strip()
        else "no",
        "previous_identity_exhausted": "",
        "next_identity_selected": "",
        "next_identity_ran": "no",
        "promotion_happened": "no",
        "paper_execution_has_enabled_exact_variant_available": "no",
        "planner_reason": str(report.get("reason", "") or ""),
        "planner_no_actionable_reason": str(report.get("no_actionable_reason", "") or ""),
        "next_safe_operator_action": str(report.get("next_safe_operator_action", "") or ""),
    }


def _variant_research_run_kwargs(*, context: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if not _force_research_cycle_requested(context=context):
        return kwargs
    kwargs["existing_data_only"] = True
    kwargs["skip_coverage_scan"] = True
    max_symbols = getattr(context.config, "strategy_variant_research_symbol_limit", None)
    if max_symbols is not None:
        kwargs["max_symbols"] = int(max_symbols)
    max_variants = getattr(context.config, "strategy_variant_research_max_variants", None)
    if max_variants is not None:
        kwargs["max_variants"] = int(max_variants)
    max_runtime_seconds = getattr(
        context.config,
        "forced_one_shot_research_max_runtime_seconds",
        None,
    )
    if max_runtime_seconds is not None:
        kwargs["max_runtime_seconds"] = int(max_runtime_seconds)
    return kwargs


def _persist_blocked_autonomous_runtime_result(
    *,
    context: Any,
    exc: Exception,
    now: datetime,
) -> dict[str, Any]:
    latest_runtime = {}
    latest_runtime_getter = getattr(context.usage_ledger, "latest_runtime_db_diagnostic", None)
    if callable(latest_runtime_getter):
        latest_runtime = dict(latest_runtime_getter() or {})
    classification_reason = "autonomous_runtime_blocked_before_variant_handoff"
    research_cycle_id = str(
        getattr(exc, "research_cycle_id", "") or latest_runtime.get("research_cycle_id_if_known", "")
    )
    runtime_phase = str(
        getattr(exc, "runtime_phase", "") or latest_runtime.get("runtime_phase", "")
    )
    db_operation = str(
        getattr(exc, "db_operation", "") or latest_runtime.get("db_operation", "")
    )
    retry_count = int(
        getattr(exc, "retry_count", latest_runtime.get("retry_count", 0)) or 0
    )
    elapsed_seconds = float(getattr(exc, "elapsed_seconds", 0.0) or 0.0)
    lock_details = str(
        getattr(exc, "details", "")
        or latest_runtime.get("error", "")
        or ""
    )
    blocked = {
        "classification_reason": classification_reason,
        "research_cycle_id": research_cycle_id,
        "top_blocker": "blocked_before_god_cycle",
        "blockers": ["blocked_before_god_cycle"],
        "runtime_phase": runtime_phase,
        "db_operation": db_operation,
        "elapsed_seconds": round(elapsed_seconds, 3),
        "retry_count": retry_count,
        "lock_owner_pid": str(os.getpid()),
        "lock_deadlock_details": lock_details,
        "next_operator_action": "Inspect historical bar diagnostics, DB lock contention, and forced one-shot runtime bounds before retrying.",
    }
    recorder = getattr(context.usage_ledger, "record_strategy_variant_evaluation", None)
    if callable(recorder):
        digest = sha1(json.dumps(blocked, sort_keys=True).encode("utf-8")).hexdigest()[:12]
        recorder(
            evaluation_id=f"autonomous-runtime-blocked:{research_cycle_id or context.tick_id}:{digest}",
            variant_id="research-autopilot",
            base_strategy_id="portfolio",
            profile_id="autonomous_runtime",
            timeframe="research",
            replay_id=f"autonomous-runtime-blocked-{now.strftime('%Y%m%d-%H%M%S')}",
            dataset_id="autonomous_runtime_blocked_before_variant_handoff",
            asset_class="mixed",
            symbols_tested=[],
            sample_size=0,
            gross_return=0.0,
            net_return_after_costs=0.0,
            fees_cost=0.0,
            spread_cost=0.0,
            slippage_cost=0.0,
            win_rate=0.0,
            drawdown=None,
            baseline_variant_id="",
            baseline_strategy_key="portfolio/autonomous_runtime/research",
            baseline_net_return_after_costs=0.0,
            baseline_win_rate=0.0,
            beats_baseline=False,
            beats_thresholds=False,
            recommended_status="evaluated",
            evaluated_at=now,
            notes="Autonomous runtime blocked before variant handoff.",
            raw=blocked,
        )
    return blocked


def _normalize_lock_owner_metadata(owner_metadata: dict[str, Any]) -> dict[str, Any]:
    return {
        "lock_owner_pid": str(owner_metadata.get("owner_pid", "") or ""),
        "lock_owner_command": str(owner_metadata.get("owner_command", "") or ""),
        "lock_owner_research_cycle_id": str(
            owner_metadata.get("owner_research_cycle_id", "") or ""
        ),
        "lock_owner_started_at": str(owner_metadata.get("owner_started_at", "") or ""),
        "lock_owner_elapsed_seconds": float(
            owner_metadata.get("owner_elapsed_seconds", 0.0) or 0.0
        ),
        "lock_owner_runtime_phase": str(owner_metadata.get("owner_runtime_phase", "") or ""),
        "lock_owner_db_operation": str(owner_metadata.get("owner_db_operation", "") or ""),
        "lock_owner_last_progress_at": str(
            owner_metadata.get("owner_last_progress_at", "") or ""
        ),
        "lock_owner_status": str(owner_metadata.get("owner_status", "") or ""),
        "lock_owner_reached_replay_execution": str(
            owner_metadata.get("owner_reached_replay_execution", "no") or "no"
        ),
        "lock_owner_reached_variant_research_handoff": str(
            owner_metadata.get("owner_reached_variant_research_handoff", "no") or "no"
        ),
        "lock_owner_making_progress": str(
            owner_metadata.get("owner_making_progress", "unknown") or "unknown"
        ),
        "lock_owner_persisted_result_hint": str(
            owner_metadata.get("owner_persisted_result_hint", "") or ""
        ),
    }


def _run_variant_research_autonomy_follow_up(
    *,
    context: Any,
    variant_cycle_report: dict[str, Any],
) -> dict[str, Any]:
    next_action = str(
        variant_cycle_report.get("next_automatic_research_action", "") or ""
    )
    if next_action != "move_to_another_strategy_profile_timeframe":
        return {}
    exhausted_summary = _select_exhausted_variant_identity(variant_cycle_report)
    if not exhausted_summary:
        return {
            "status": "no_actionable_research_candidate",
            "why_not": "variant_cycle_did_not_expose_an_exhausted_identity",
            "more_data_needed": "unknown",
            "operator_action_needed": "yes",
            "previous_identity_exhausted": "",
            "next_identity_selected": "",
            "next_identity_ran": "no",
            "promotion_happened": "no",
            "paper_execution_has_enabled_exact_variant_available": "no",
        }
    exhausted_identity = _identity_key(exhausted_summary)
    planner = StrategyPortfolioResearchPlannerReport(
        config=context.config,
        usage_ledger=context.usage_ledger,
        operator_mode=True,
    )
    current_plan = planner.build_report()
    _persist_exhausted_variant_identity(
        context=context,
        planner=planner,
        planner_report=current_plan,
        exhausted_summary=exhausted_summary,
    )
    planner = StrategyPortfolioResearchPlannerReport(
        config=context.config,
        usage_ledger=context.usage_ledger,
        operator_mode=True,
    )
    replanned = planner.build_report(parked_candidate_keys_this_run=[exhausted_identity])
    next_candidate = dict(replanned.get("next_actionable_research_candidate") or {})
    next_identity = _identity_key(next_candidate)
    if not next_candidate or not next_identity or next_identity == exhausted_identity:
        return {
            "status": "no_actionable_research_candidate",
            "why_not": str(
                replanned.get("no_actionable_reason", "")
                or replanned.get("reason", "")
                or "planner_returned_no_safe_alternative"
            ),
            "more_data_needed": "yes"
            if str(replanned.get("minimum_new_data_required", "") or "").strip()
            else "no",
            "operator_action_needed": "yes"
            if str(replanned.get("next_safe_operator_action", "") or "").strip()
            else "no",
            "previous_identity_exhausted": exhausted_identity,
            "next_identity_selected": next_identity,
            "next_identity_ran": "no",
            "promotion_happened": "no",
            "paper_execution_has_enabled_exact_variant_available": "no",
            "planner_reason": str(replanned.get("reason", "") or ""),
            "planner_no_actionable_reason": str(
                replanned.get("no_actionable_reason", "") or ""
            ),
            "next_safe_operator_action": str(
                replanned.get("next_safe_operator_action", "") or ""
            ),
        }
    follow_up_report = _run_variant_research_cycle(
        context=context,
        base_strategy_id=str(next_candidate.get("base_strategy_id", "") or ""),
        profile_id=str(next_candidate.get("profile_id", "") or ""),
        timeframe=str(next_candidate.get("timeframe", "") or ""),
    )
    return {
        "status": "ran_next_strategy_profile_timeframe",
        "why_not": "",
        "more_data_needed": "no",
        "operator_action_needed": "no",
        "previous_identity_exhausted": exhausted_identity,
        "next_identity_selected": next_identity,
        "next_identity_ran": "yes",
        "promotion_happened": str(
            follow_up_report.get("promotion_happened", "no") or "no"
        ),
        "paper_execution_has_enabled_exact_variant_available": str(
            follow_up_report.get(
                "paper_execution_has_enabled_exact_variant_available",
                "no",
            )
            or "no"
        ),
        "planner_reason": str(replanned.get("reason", "") or ""),
        "follow_up_variant_research_cycle": follow_up_report,
    }


def _select_exhausted_variant_identity(
    variant_cycle_report: dict[str, Any],
) -> dict[str, Any]:
    summaries = list(variant_cycle_report.get("strategy_summaries", []) or [])
    matching = [
        item
        for item in summaries
        if str(item.get("next_automatic_research_action", "") or "")
        == "move_to_another_strategy_profile_timeframe"
    ]
    if not matching:
        return {}
    return max(
        matching,
        key=lambda item: (
            float(item.get("best_challenger_net_return", float("-inf")) or float("-inf")),
            float(item.get("best_failed_variant_net_return", float("-inf")) or float("-inf")),
            float(item.get("best_failed_variant_win_rate", 0.0) or 0.0),
            int(item.get("best_failed_variant_sample_size", 0) or 0),
        ),
    )


def _persist_exhausted_variant_identity(
    *,
    context: Any,
    planner: StrategyPortfolioResearchPlannerReport,
    planner_report: dict[str, Any],
    exhausted_summary: dict[str, Any],
) -> None:
    recorder = getattr(context.usage_ledger, "record_strategy_variant_evaluation", None)
    if not callable(recorder):
        return
    identity = _identity_key(exhausted_summary)
    ranked = list(planner_report.get("ranked_strategies", []) or [])
    planner_item = next(
        (
            item for item in ranked
            if _identity_key(item) == identity
        ),
        {},
    )
    command_text = planner._proposed_next_command(planner_item, ranked) if planner_item else ""
    action_type = planner._next_portfolio_action(planner_item, ranked) if planner_item else "run_bounded_variant_research_cycle"
    action_identity = {
        "base_strategy_id": str(exhausted_summary.get("base_strategy_id", "") or ""),
        "profile_id": str(exhausted_summary.get("profile_id", "") or ""),
        "timeframe": str(exhausted_summary.get("timeframe", "") or ""),
        "variant_id": planner._command_flag_value(command_text, "--variant-id") if command_text else "",
        "action_type": str(action_type or "run_bounded_variant_research_cycle"),
        "command_type": planner._command_type(command_text) if command_text else "variant-research-cycle",
    }
    recorded_at = datetime.now(UTC).astimezone()
    payload = {
        "report_type": "research_autopilot_step_summary",
        "classification_applied": "deprioritise_until_new_data",
        "classification_reason": "variant_research_identity_exhausted_after_failed_promotion_gate",
        "candidate": identity,
        "before_candidate": identity,
        "after_candidate": identity,
        "before_action": action_identity["action_type"],
        "after_action": action_identity["action_type"],
        "before_command": command_text,
        "after_command": command_text,
        "before_action_identity": action_identity,
        "after_action_identity": action_identity,
        "step_advanced": "no",
        "evidence_changed": "no",
        "candidate_status_changed": "yes",
        "result_status": "strategy_profile_timeframe_exhausted",
        "recorded_at": recorded_at.isoformat(),
        "failed_promotion_gate_reasons": list(
            exhausted_summary.get("failed_promotion_gate_reasons", []) or []
        ),
        "best_failed_variant": str(
            exhausted_summary.get("best_failed_variant", "") or ""
        ),
        "best_score": float(
            exhausted_summary.get("best_failed_variant_score", 0.0) or 0.0
        ),
        "net_return_after_costs": float(
            exhausted_summary.get("best_failed_variant_net_return", 0.0) or 0.0
        ),
        "win_rate": float(
            exhausted_summary.get("best_failed_variant_win_rate", 0.0) or 0.0
        ),
        "sample_size": int(
            exhausted_summary.get("best_failed_variant_sample_size", 0) or 0
        ),
        "timestamp": recorded_at.isoformat(),
    }
    digest = sha1(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    recorder(
        evaluation_id=f"variant-exhausted:{identity}:{digest}",
        variant_id="research-autopilot",
        base_strategy_id=str(exhausted_summary.get("base_strategy_id", "") or "portfolio"),
        profile_id=str(exhausted_summary.get("profile_id", "") or "autopilot"),
        timeframe=str(exhausted_summary.get("timeframe", "") or "research"),
        replay_id=f"variant-exhausted-{recorded_at.strftime('%Y%m%d-%H%M%S')}",
        dataset_id="variant_research_identity_exhaustion",
        asset_class="mixed",
        symbols_tested=[],
        sample_size=0,
        gross_return=0.0,
        net_return_after_costs=0.0,
        fees_cost=0.0,
        spread_cost=0.0,
        slippage_cost=0.0,
        win_rate=0.0,
        drawdown=None,
        baseline_variant_id="",
        baseline_strategy_key=identity,
        baseline_net_return_after_costs=0.0,
        baseline_win_rate=0.0,
        beats_baseline=False,
        beats_thresholds=False,
        recommended_status="evaluated",
        evaluated_at=recorded_at,
        notes="Autonomous variant research parked this identity until newer evidence arrives.",
        raw=payload,
    )


def _identity_key(item: dict[str, Any]) -> str:
    return (
        f"{str(item.get('base_strategy_id', '') or '')}/"
        f"{str(item.get('profile_id', '') or '')}/"
        f"{str(item.get('timeframe', '') or '')}"
    )


def _derive_internal_stage(
    *,
    decision: dict[str, Any],
    promotion: dict[str, Any],
) -> str:
    if bool(promotion.get("live_approved")):
        return "live_approved"
    recommendation = str(decision.get("recommendation", "research_only"))
    data_integrity_status = str(decision.get("data_integrity_status", "unknown"))
    if bool(promotion.get("paper_approved")):
        if recommendation in {"research_only", "rejected_research"} or data_integrity_status == "fail":
            return "paper_removal_candidate"
        return "paper_approved"
    if bool(promotion.get("rejected")):
        return "rejected"
    if recommendation == "paper_candidate":
        return "paper_candidate"
    if recommendation == "paper_sim_active":
        return "paper_sim_active"
    if recommendation == "paper_sim_candidate":
        if int(decision.get("outcomes_recorded", 0) or 0) > 0 and data_integrity_status == "pass":
            return "paper_candidate"
        return "paper_sim_candidate"
    if recommendation == "promising_research":
        return "promising_research"
    if recommendation in {
        "research_only",
        "rejected",
        "paper_removal_candidate",
        "live_candidate",
    }:
        return recommendation
    if recommendation == "rejected_research":
        return "rejected"
    return str(promotion.get("stage", "research_only") or "research_only")


def _create_manual_review_alerts(
    *,
    context: Any,
    strategy_id: str,
    profile_id: str,
    stage: str,
) -> int:
    now = getattr(context, "started_at", None)
    if not isinstance(now, datetime):
        now = datetime.now().astimezone()
    approval_id = approval_request_id(strategy_id=strategy_id, profile_id=profile_id)
    if stage == "paper_removal_candidate":
        create_attention_alert(
            usage_ledger=context.usage_ledger,
            now=now,
            event_id=build_event_id(
                event_type="paper_removal_candidate",
                strategy_id=strategy_id,
                profile_id=profile_id,
                approval_id=approval_id,
            ),
            severity="warning",
            event_type="paper_removal_candidate",
            title="Broker paper removal review required",
            message=(
                f"{strategy_id}/{profile_id} needs manual review before any broker paper removal "
                "or unapproval is applied."
            ),
            evidence_summary={"stage": "paper_removal_candidate"},
            recommended_action="Approve or reject the broker paper removal request.",
            requires_attention=True,
            strategy_id=strategy_id,
            profile_id=profile_id,
            approval_request_id_value=approval_id,
            source="real_heartbeat",
        )
        return 1
    if stage == "live_candidate":
        create_attention_alert(
            usage_ledger=context.usage_ledger,
            now=now,
            event_id=build_event_id(
                event_type="live_candidate",
                strategy_id=strategy_id,
                profile_id=profile_id,
                approval_id=approval_id,
            ),
            severity="warning",
            event_type="live_candidate",
            title="Live approval review required",
            message=(
                f"{strategy_id}/{profile_id} reached live_candidate. "
                "Live execution remains blocked until Gary approves it."
            ),
            evidence_summary={"stage": "live_candidate"},
            recommended_action="Approve or reject the live approval request.",
            requires_attention=True,
            strategy_id=strategy_id,
            profile_id=profile_id,
            approval_request_id_value=approval_id,
            source="real_heartbeat",
        )
        return 1
    return 0


def _is_attention_alert_open(
    *,
    context: Any,
    event_type: str,
    strategy_id: str,
    profile_id: str,
) -> bool:
    getter = getattr(context.usage_ledger, "get_attention_alert", None)
    if not callable(getter):
        return False
    approval_id = approval_request_id(strategy_id=strategy_id, profile_id=profile_id)
    row = getter(
        event_id=build_event_id(
            event_type=event_type,
            strategy_id=strategy_id,
            profile_id=profile_id,
            approval_id=approval_id,
        )
    )
    return bool(row) and str((row or {}).get("attention_status", "")) == "open"


def _cycle_origin(*, context: Any) -> str:
    if _force_research_cycle_requested(context=context):
        return "forced_one_shot"
    process_mode = str(getattr(context, "metadata", {}).get("process_mode", "") or "")
    tick_id = str(getattr(context, "tick_id", "") or "")
    command_source = str(getattr(context, "metadata", {}).get("command_source", "") or "")
    explicit_origin = str(getattr(context, "metadata", {}).get("cycle_origin", "") or "")
    if explicit_origin:
        return explicit_origin
    if process_mode == "heartbeat_service":
        return "launchd_scheduled"
    if tick_id.startswith("sim-") or "simulated" in command_source:
        return "simulated_natural"
    if process_mode in {"control_heartbeat_once", "one_shot"}:
        return "manual_cli"
    return "manual_cli"
