from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import os
from pathlib import Path
from time import monotonic
from typing import Any

from app.framework.reporting.strategy_variant_research import StrategyVariantResearchService
from app.framework.runtime.settings import RuntimeConfig, load_runtime_config
from app.framework.storage.usage import UsageLedger
from app.framework.strategies.registry import build_strategy_registry


class VariantResearchCycleAlreadyRunningError(RuntimeError):
    """Raised when a second variant research cycle would overlap an active one."""


class VariantResearchCycleRunner:
    """Run research, refresh scores, and flip the single enabled variant when evidence wins."""

    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: UsageLedger | None = None,
        research_service: StrategyVariantResearchService | None = None,
    ) -> None:
        self.config = config or load_runtime_config()
        self.usage_ledger = usage_ledger or UsageLedger(config=self.config)
        self.research_service = research_service or StrategyVariantResearchService(
            config=self.config,
            usage_ledger=self.usage_ledger,
        )

    def run(
        self,
        *,
        base_strategy_id: str = "",
        profile_id: str = "",
        timeframe: str = "",
        max_symbols: int | None = None,
        max_variants: int | None = None,
        max_replay_days: int | None = None,
        max_runtime_seconds: int | None = None,
        smoke_mode: bool = False,
        existing_data_only: bool = False,
        skip_coverage_scan: bool = False,
    ) -> dict[str, Any]:
        lock_state = self._acquire_variant_research_cycle_singleton()
        started_at = datetime.now().astimezone()
        started_at_monotonic = monotonic()
        summaries: list[dict[str, Any]] = []
        try:
            if not self._supports_variant_research_storage():
                return {
                    "title": "Variant Research Cycle",
                    "started_at": started_at.isoformat(),
                    "identities_evaluated": 0,
                    "promotion_gate_thresholds": self._promotion_gate_thresholds(),
                    "promotion_gate_passed": "no",
                    "failed_promotion_gate_reasons": [],
                    "previous_enabled_variant": "",
                    "best_challenger_before_promotion": "",
                    "promoted_variant": "",
                    "currently_enabled_variant": "",
                    "best_failed_variant": "",
                    "best_failed_variant_failure_reasons": [],
                    "next_variants_selected_or_created": [],
                    "promotion_happened": "no",
                    "promotion_reason": "variant_research_storage_unavailable",
                    "if_no_promotion_why_not": "variant_research_storage_unavailable",
                    "next_automatic_research_action": "bootstrap_variant_research_storage",
                    "paper_execution_has_enabled_exact_variant_available": "no",
                    "paper_execution_has_enabled_exact_variant": "no",
                    "runtime_duration_seconds": round(monotonic() - started_at_monotonic, 3),
                    "variants_evaluated": 0,
                    "symbols_used": 0,
                    "data_rows_used": 0,
                    "strategy_summaries": [],
                }
            identities = self._identities(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            )
            for identity in identities:
                research = self.research_service.run_research(
                    **identity,
                    max_symbols=max_symbols,
                    max_variants=max_variants,
                    max_replay_days=max_replay_days,
                    max_runtime_seconds=max_runtime_seconds,
                    smoke_mode=smoke_mode,
                    existing_data_only=existing_data_only,
                    skip_coverage_scan=skip_coverage_scan,
                )
                summary = self._evaluate_identity(identity=identity, research=research)
                summaries.append(summary)
            promoted = [item for item in summaries if bool(item.get("promotion_happened"))]
            current_enabled = next((item for item in summaries if item.get("currently_enabled_variant")), {})
            strongest_disabled = max(
                summaries,
                key=lambda item: float(item.get("best_challenger_net_return", float("-inf")) or float("-inf")),
                default={},
            )
            pending_blockers = [
                str(item.get("pending_variant_blocker", "") or "")
                for item in summaries
                if str(item.get("pending_variant_blocker", "") or "")
            ]
            operator_hints = [
                str(item.get("pending_operator_hint", "") or "")
                for item in summaries
                if str(item.get("pending_operator_hint", "") or "")
            ]
            paper_ready = any(bool(item.get("paper_execution_available")) for item in summaries)
            strongest_gate = max(
                summaries,
                key=lambda item: float(item.get("best_challenger_net_return", float("-inf")) or float("-inf")),
                default={},
            )
            promotion_reason = (
                promoted[0].get("promotion_reason", "")
                if promoted
                else strongest_disabled.get("promotion_reason", "")
            )
            return {
                "title": "Variant Research Cycle",
                "started_at": started_at.isoformat(),
                "identities_evaluated": len(summaries),
                "promotion_gate_thresholds": promoted[0].get("promotion_gate_thresholds", {}) if promoted else strongest_gate.get("promotion_gate_thresholds", {}),
                "promotion_gate_passed": promoted[0].get("promotion_gate_passed", "no") if promoted else strongest_gate.get("promotion_gate_passed", "no"),
                "failed_promotion_gate_reasons": promoted[0].get("failed_promotion_gate_reasons", []) if promoted else strongest_gate.get("failed_promotion_gate_reasons", []),
                "previous_enabled_variant": promoted[0].get("previous_enabled_variant", "") if promoted else current_enabled.get("previous_enabled_variant", current_enabled.get("currently_enabled_variant", "")),
                "best_challenger_before_promotion": strongest_disabled.get("best_challenger_before_promotion", ""),
                "promoted_variant": promoted[0].get("promoted_variant", "") if promoted else "",
                "currently_enabled_variant": current_enabled.get("currently_enabled_variant", ""),
                "best_failed_variant": strongest_disabled.get("best_failed_variant", ""),
                "best_failed_variant_failure_reasons": strongest_disabled.get("best_failed_variant_failure_reasons", []),
                "variants_evaluated_this_run": sum(int(item.get("variants_evaluated_this_run", 0) or 0) for item in summaries),
                "evaluated_variant_ids": [
                    variant_id
                    for item in summaries
                    for variant_id in list(item.get("evaluated_variant_ids", []) or [])
                ],
                "evaluated_variant_results": [
                    result
                    for item in summaries
                    for result in list(item.get("evaluated_variant_results", []) or [])
                ],
                "pending_variants_found": [
                    variant
                    for item in summaries
                    for variant in list(item.get("pending_variants_found", []) or [])
                ],
                "pending_variants_selected": [
                    variant
                    for item in summaries
                    for variant in list(item.get("pending_variants_selected", []) or [])
                ],
                "pending_variants_queued_for_this_run": [
                    variant
                    for item in summaries
                    for variant in list(item.get("pending_variants_queued_for_this_run", []) or [])
                ],
                "pending_variants_selected_for_this_run": [
                    variant
                    for item in summaries
                    for variant in list(item.get("pending_variants_selected_for_this_run", []) or [])
                ],
                "pending_variants_skipped": [
                    variant
                    for item in summaries
                    for variant in list(item.get("pending_variants_skipped", []) or [])
                ],
                "pending_variants_queued_but_not_evaluated": [
                    variant
                    for item in summaries
                    for variant in list(item.get("pending_variants_queued_but_not_evaluated", []) or [])
                ],
                "pending_variants_remaining_after_run": [
                    variant
                    for item in summaries
                    for variant in list(item.get("pending_variants_remaining_after_run", []) or [])
                ],
                "estimated_remaining_pending_count": sum(
                    int(item.get("estimated_remaining_pending_count", 0) or 0)
                    for item in summaries
                ),
                "variants_marked_evaluated_this_run": [
                    variant_id
                    for item in summaries
                    for variant_id in list(item.get("variants_marked_evaluated_this_run", []) or [])
                ],
                "pending_variants_marked_evaluated_this_run": [
                    variant_id
                    for item in summaries
                    for variant_id in list(item.get("pending_variants_marked_evaluated_this_run", []) or [])
                ],
                "pending_variant_blockers": pending_blockers,
                "pending_variant_blocker": ";".join(pending_blockers),
                "pending_operator_hint": operator_hints[0] if operator_hints else "",
                "best_failed_variant_this_run": strongest_disabled.get("best_failed_variant_this_run", ""),
                "best_failed_variant_this_run_failure_reasons": strongest_disabled.get("best_failed_variant_this_run_failure_reasons", []),
                "next_variants_selected_or_created": strongest_disabled.get("next_variants_selected_or_created", []),
                "next_variants_selected_or_created_for_future_run": strongest_disabled.get("next_variants_selected_or_created_for_future_run", []),
                "promotion_happened": "yes" if promoted else "no",
                "promotion_reason": promotion_reason,
                "if_no_promotion_why_not": "" if promoted else promotion_reason,
                "next_automatic_research_action": (
                    "resolve_pending_persisted_variant_blocker"
                    if pending_blockers
                    else (
                        promoted[0].get("next_automatic_research_action", "rerun_variant_research_cycle")
                        if promoted
                        else strongest_disabled.get("next_automatic_research_action", "rerun_variant_research_cycle")
                    )
                ),
                "paper_execution_has_enabled_exact_variant_available": "yes" if paper_ready else "no",
                "paper_execution_has_enabled_exact_variant": "yes" if paper_ready else "no",
                "runtime_duration_seconds": round(monotonic() - started_at_monotonic, 3),
                "variants_evaluated": sum(int(item.get("research_result_variant_count", 0) or 0) for item in summaries),
                "symbols_used": sum(int(item.get("symbols_used", 0) or 0) for item in summaries),
                "data_rows_used": sum(int(item.get("data_rows_used", 0) or 0) for item in summaries),
                "strategy_summaries": summaries,
            }
        finally:
            self._release_variant_research_cycle_singleton(lock_state)

    def render(self, report: dict[str, Any]) -> str:
        lines = [
            str(report.get("title", "Variant Research Cycle")),
            f"identities_evaluated={int(report.get('identities_evaluated', 0) or 0)}",
            f"promotion_gate_thresholds={report.get('promotion_gate_thresholds', {})}",
            f"promotion_gate_passed={report.get('promotion_gate_passed', 'no') or 'no'}",
            "failed_promotion_gate_reasons="
            f"{','.join(str(item) for item in (report.get('failed_promotion_gate_reasons', []) or [])) or '-'}",
            f"previous_enabled_variant={report.get('previous_enabled_variant', '-') or '-'}",
            f"best_challenger_before_promotion={report.get('best_challenger_before_promotion', '-') or '-'}",
            f"promoted_variant={report.get('promoted_variant', '-') or '-'}",
            f"currently_enabled_variant={report.get('currently_enabled_variant', '-') or '-'}",
            f"best_failed_variant={report.get('best_failed_variant', '-') or '-'}",
            "best_failed_variant_failure_reasons="
            f"{','.join(str(item) for item in (report.get('best_failed_variant_failure_reasons', []) or [])) or '-'}",
            f"promotion_happened={report.get('promotion_happened', 'no') or 'no'}",
            f"if_no_promotion_why_not={report.get('if_no_promotion_why_not', '-') or '-'}",
            f"promotion_reason={report.get('promotion_reason', '-') or '-'}",
            f"next_automatic_research_action={report.get('next_automatic_research_action', '-') or '-'}",
            "next_variants_selected_or_created="
            f"{self._render_next_variants(report.get('next_variants_selected_or_created', []))}",
            "pending_variants_found="
            f"{self._render_next_variants(report.get('pending_variants_found', []))}",
            "pending_variants_selected="
            f"{self._render_next_variants(report.get('pending_variants_selected', []))}",
            "pending_variants_queued_for_this_run="
            f"{self._render_next_variants(report.get('pending_variants_queued_for_this_run', []))}",
            "pending_variants_selected_for_this_run="
            f"{self._render_next_variants(report.get('pending_variants_selected_for_this_run', []))}",
            "pending_variants_skipped="
            f"{self._render_skipped_variants(report.get('pending_variants_skipped', []))}",
            "pending_variants_queued_but_not_evaluated="
            f"{self._render_skipped_variants(report.get('pending_variants_queued_but_not_evaluated', []))}",
            "pending_variants_remaining_after_run="
            f"{self._render_next_variants(report.get('pending_variants_remaining_after_run', []))}",
            f"estimated_remaining_pending_count={int(report.get('estimated_remaining_pending_count', 0) or 0)}",
            "variants_evaluated_this_run="
            f"{','.join(str(item) for item in list(report.get('evaluated_variant_ids', []) or [])) or '-'}",
            "variants_marked_evaluated_this_run="
            f"{','.join(str(item) for item in list(report.get('variants_marked_evaluated_this_run', []) or [])) or '-'}",
            "pending_variants_marked_evaluated_this_run="
            f"{','.join(str(item) for item in list(report.get('pending_variants_marked_evaluated_this_run', []) or [])) or '-'}",
            f"pending_variant_blocker={report.get('pending_variant_blocker', '-') or '-'}",
            f"pending_operator_hint={report.get('pending_operator_hint', '-') or '-'}",
            "paper_execution_has_enabled_exact_variant_available="
            f"{report.get('paper_execution_has_enabled_exact_variant_available', 'no') or 'no'}",
            f"runtime_duration_seconds={float(report.get('runtime_duration_seconds', 0.0) or 0.0):.3f}",
            f"variants_evaluated={int(report.get('variants_evaluated', 0) or 0)}",
            f"symbols_used={int(report.get('symbols_used', 0) or 0)}",
            f"data_rows_used={int(report.get('data_rows_used', 0) or 0)}",
        ]
        return "\n".join(lines)

    def _identities(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
    ) -> list[dict[str, str]]:
        identities: dict[tuple[str, str, str], dict[str, str]] = {}
        definitions = getattr(self.usage_ledger, "list_strategy_variant_definitions", None)
        if callable(definitions):
            for row in definitions(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            ):
                key = (
                    str(row.get("base_strategy_id", "") or ""),
                    str(row.get("profile_id", "") or ""),
                    str(row.get("timeframe", "") or ""),
                )
                if all(key):
                    identities[key] = {
                        "base_strategy_id": key[0],
                        "profile_id": key[1],
                        "timeframe": key[2],
                    }
        if identities:
            return sorted(identities.values(), key=lambda item: (item["base_strategy_id"], item["profile_id"], item["timeframe"]))
        for strategy in build_strategy_registry():
            try:
                profiles = strategy.build_profiles(self.config)
            except Exception:
                continue
            for profile in profiles:
                key = (
                    base_strategy_id or profile.strategy_id,
                    profile_id or profile.profile_id,
                    timeframe or "15Min",
                )
                if base_strategy_id and key[0] != base_strategy_id:
                    continue
                if profile_id and key[1] != profile_id:
                    continue
                identities[key] = {
                    "base_strategy_id": key[0],
                    "profile_id": key[1],
                    "timeframe": key[2],
                }
        return sorted(identities.values(), key=lambda item: (item["base_strategy_id"], item["profile_id"], item["timeframe"]))

    def _evaluate_identity(self, *, identity: dict[str, str], research: dict[str, Any]) -> dict[str, Any]:
        definition_getter = getattr(self.usage_ledger, "list_strategy_variant_definitions", None)
        evaluation_getter = getattr(self.usage_ledger, "list_strategy_variant_evaluations", None)
        definitions = list(definition_getter(**identity)) if callable(definition_getter) else []
        evaluations = list(
            evaluation_getter(
                base_strategy_id=identity["base_strategy_id"],
                profile_id=identity["profile_id"],
                timeframe=identity["timeframe"],
                limit=500,
            )
        ) if callable(evaluation_getter) else []
        latest_by_variant: dict[str, dict[str, Any]] = {}
        for row in evaluations:
            variant_id = str(row.get("variant_id", "") or "")
            if variant_id and variant_id not in latest_by_variant:
                latest_by_variant[variant_id] = row
        enabled_definition = next((row for row in definitions if bool(row.get("enabled"))), None)
        disabled_candidates = []
        for row in definitions:
            if bool(row.get("enabled")):
                continue
            evaluation = latest_by_variant.get(str(row.get("variant_id", "") or ""), {})
            if not evaluation:
                continue
            disabled_candidates.append((row, evaluation))
        best_disabled = max(
            disabled_candidates,
            key=lambda item: (
                int(item[1].get("beats_thresholds", 0) or 0),
                float(item[1].get("net_return_after_costs", 0.0) or 0.0),
                float(item[1].get("win_rate", 0.0) or 0.0),
                int(item[1].get("sample_size", 0) or 0),
            ),
            default=(None, None),
        )
        enabled_eval = latest_by_variant.get(str((enabled_definition or {}).get("variant_id", "") or ""), {})
        previous_enabled_summary = self._variant_summary(enabled_definition, enabled_eval)
        promoted = False
        promotion_reason = "no_better_disabled_variant"
        best_failed_variant = ""
        best_failed_variant_failure_reasons: list[str] = []
        gate_thresholds = self._promotion_gate_thresholds()
        best_disabled_passed_gate = False
        best_disabled_failure_reasons: list[str] = []
        if best_disabled[1] is not None:
            best_disabled_failure_reasons = self._promotion_gate_failure_reasons(best_disabled[1])
            best_disabled_passed_gate = not best_disabled_failure_reasons
        if best_disabled[0] is not None and self._should_promote(
            best_disabled_eval=best_disabled[1],
            enabled_eval=enabled_eval,
            best_disabled_passed_gate=best_disabled_passed_gate,
        ):
            self.usage_ledger.enable_only_strategy_variant(
                variant_id=str(best_disabled[0].get("variant_id", "") or ""),
            )
            promoted = True
            if enabled_eval:
                promotion_reason = "disabled_variant_beat_enabled_and_passed_gate"
            else:
                promotion_reason = "no_existing_enabled_variant_candidate_passed_gate"
            enabled_definition = best_disabled[0]
        elif best_disabled[0] is not None and not best_disabled_passed_gate:
            if enabled_eval:
                promotion_reason = "best_disabled_variant_failed_promotion_gate"
            else:
                promotion_reason = "no_existing_enabled_variant_candidate_failed_gate"
            best_failed_variant = self._variant_summary(best_disabled[0], best_disabled[1])
            best_failed_variant_failure_reasons = list(best_disabled_failure_reasons)
        elif best_disabled[0] is not None:
            promotion_reason = "best_disabled_variant_did_not_beat_enabled_required_margin"
        next_plan_builder = getattr(self.research_service, "plan_next_variant_research", None)
        next_plan = dict(next_plan_builder(**identity) or {}) if callable(next_plan_builder) else {}
        evaluated_results = list(research.get("evaluated_variant_results", []) or [])
        evaluated_ids = [
            str(item.get("variant_id", "") or "")
            for item in evaluated_results
            if str(item.get("variant_id", "") or "")
        ]
        selection_diagnostics = dict(research.get("variant_selection_diagnostics", {}) or {})
        pending_found = list(selection_diagnostics.get("pending_variants_found", []) or [])
        pending_selected = list(selection_diagnostics.get("pending_variants_selected", []) or [])
        pending_queued = list(selection_diagnostics.get("pending_variants_queued_for_this_run", []) or [])
        pending_selected_for_this_run = list(
            selection_diagnostics.get("pending_variants_selected_for_this_run", []) or []
        )
        pending_skipped = list(selection_diagnostics.get("pending_variants_skipped", []) or [])
        pending_queued_but_not_evaluated = list(
            selection_diagnostics.get("pending_variants_queued_but_not_evaluated", []) or []
        )
        variants_marked = list(selection_diagnostics.get("variants_marked_evaluated_this_run", []) or [])
        pending_marked = list(selection_diagnostics.get("pending_variants_marked_evaluated_this_run", []) or [])
        pending_remaining_after_run = []
        for row in definitions:
            variant_id = str(row.get("variant_id", "") or "")
            if not variant_id or variant_id in latest_by_variant:
                continue
            if self._definition_has_terminal_evaluation_status(row):
                continue
            pending_remaining_after_run.append(
                {
                    "variant_id": variant_id,
                    "generation_reason": str(row.get("generation_reason", "") or ""),
                    "enabled": bool(row.get("enabled")),
                    "params_json": dict(row.get("params_json", {}) or {}),
                    "created": False,
                    "selection_reason": "persisted_variant_pending_after_run",
                }
            )
        pending_operator_hint = ""
        if pending_remaining_after_run or pending_queued_but_not_evaluated:
            pending_operator_hint = (
                ".venv-mac/bin/python main.py --variant-research-cycle "
                f"--base-strategy {identity['base_strategy_id']} "
                f"--profile-id {identity['profile_id']} "
                f"--timeframe {identity['timeframe']} "
                "--max-runtime-seconds 900 --max-variants 5"
            )
        pending_blocker = str(selection_diagnostics.get("blocker", "") or "")
        if pending_found and pending_remaining_after_run and not pending_marked and not pending_blocker:
            pending_blocker = "pending_variants_remain_after_run_without_marked_evaluation"
        baseline_variant_id = str(research.get("baseline_variant_id", "") or "")
        evaluated_challengers = [
            item for item in evaluated_results
            if str(item.get("variant_id", "") or "") != baseline_variant_id
        ]
        best_failed_this_run = ""
        best_failed_this_run_failure_reasons: list[str] = []
        if evaluated_challengers:
            best_failed_eval = max(
                evaluated_challengers,
                key=lambda item: (
                    float(item.get("score", 0.0) or 0.0),
                    float(item.get("win_rate", 0.0) or 0.0),
                    int(item.get("sample_size", 0) or 0),
                ),
            )
            best_failed_this_run = (
                f"{identity['base_strategy_id']}/"
                f"{identity['profile_id']}/"
                f"{identity['timeframe']}/"
                f"{best_failed_eval.get('variant_id', '')}"
                f" score={float(best_failed_eval.get('score', 0.0) or 0.0):.4f}"
                f" sample_size={int(best_failed_eval.get('sample_size', 0) or 0)}"
            )
            best_failed_this_run_failure_reasons = list(best_failed_eval.get("failure_reasons", []) or [])
        return {
            "base_strategy_id": identity["base_strategy_id"],
            "profile_id": identity["profile_id"],
            "timeframe": identity["timeframe"],
            "promotion_gate_thresholds": gate_thresholds,
            "promotion_gate_passed": "yes" if best_disabled_passed_gate else "no",
            "failed_promotion_gate_reasons": list(best_disabled_failure_reasons),
            "previous_enabled_variant": previous_enabled_summary,
            "best_challenger_before_promotion": self._variant_summary(best_disabled[0], best_disabled[1]),
            "promoted_variant": self._variant_summary(best_disabled[0], best_disabled[1]) if promoted else "",
            "currently_enabled_variant": self._variant_summary(enabled_definition, latest_by_variant.get(str((enabled_definition or {}).get("variant_id", "") or ""), {})),
            "best_failed_variant": best_failed_variant or self._plan_variant_summary(next_plan.get("best_failed_variant")),
            "best_failed_variant_failure_reasons": best_failed_variant_failure_reasons or list(next_plan.get("best_failed_variant_failure_reasons", []) or []),
            "variants_evaluated_this_run": len(evaluated_results),
            "evaluated_variant_ids": evaluated_ids,
            "evaluated_variant_results": evaluated_results,
            "pending_variants_found": pending_found,
            "pending_variants_selected": pending_selected,
            "pending_variants_queued_for_this_run": pending_queued,
            "pending_variants_selected_for_this_run": pending_selected_for_this_run,
            "pending_variants_skipped": pending_skipped,
            "pending_variants_queued_but_not_evaluated": pending_queued_but_not_evaluated,
            "pending_variants_remaining_after_run": pending_remaining_after_run,
            "estimated_remaining_pending_count": len(pending_remaining_after_run),
            "variants_marked_evaluated_this_run": variants_marked,
            "pending_variants_marked_evaluated_this_run": pending_marked,
            "pending_variant_blocker": pending_blocker,
            "pending_operator_hint": pending_operator_hint,
            "variant_selection_diagnostics": selection_diagnostics,
            "best_failed_variant_this_run": best_failed_this_run,
            "best_failed_variant_this_run_failure_reasons": best_failed_this_run_failure_reasons,
            "best_failed_variant_score": float(
                ((best_disabled[1] or {}).get("score", 0.0) or 0.0)
            ),
            "best_failed_variant_net_return": float(
                ((best_disabled[1] or {}).get("net_return_after_costs", 0.0) or 0.0)
            ),
            "best_failed_variant_win_rate": float(
                ((best_disabled[1] or {}).get("win_rate", 0.0) or 0.0)
            ),
            "best_failed_variant_sample_size": int(
                ((best_disabled[1] or {}).get("sample_size", 0) or 0)
            ),
            "next_variants_selected_or_created": list(next_plan.get("next_variants_selected_or_created", []) or []),
            "next_variants_selected_or_created_for_future_run": list(next_plan.get("next_variants_selected_or_created", []) or []),
            "next_automatic_research_action": str(next_plan.get("next_automatic_research_action", "") or "rerun_variant_research_cycle"),
            "best_challenger_net_return": float(((best_disabled[1] or {}).get("net_return_after_costs", 0.0) or 0.0)),
            "promotion_happened": promoted,
            "promotion_reason": promotion_reason,
            "research_result_variant_count": int(research.get("variants_evaluated", 0) or 0),
            "symbols_used": int(research.get("symbols_processed", 0) or 0),
            "data_rows_used": int(research.get("bars_read", 0) or 0),
            "paper_execution_available": bool(enabled_definition),
        }

    def _definition_has_terminal_evaluation_status(self, row: dict[str, Any]) -> bool:
        status = str(row.get("evaluation_status", "") or "").strip()
        if status in {
            "evaluated",
            "evaluated_no_samples",
            "paper_candidate_requires_manual_approval",
            "rejected",
            "rejected_generated_idea",
            "runtime_blocked",
            "failed_replay_prep",
        }:
            return True
        latest_evaluation_at = row.get("latest_evaluation_at")
        return bool(latest_evaluation_at and status not in {"", "pending", "queued_for_research", "needs_full_history_replay"})

    def _should_promote(
        self,
        *,
        best_disabled_eval: dict[str, Any] | None,
        enabled_eval: dict[str, Any] | None,
        best_disabled_passed_gate: bool,
    ) -> bool:
        if not best_disabled_eval or not best_disabled_passed_gate:
            return False
        if not enabled_eval:
            return True
        return (
            float(best_disabled_eval.get("net_return_after_costs", 0.0) or 0.0)
            > float(enabled_eval.get("net_return_after_costs", 0.0) or 0.0)
            and float(best_disabled_eval.get("win_rate", 0.0) or 0.0)
            >= float(enabled_eval.get("win_rate", 0.0) or 0.0)
            and int(best_disabled_eval.get("sample_size", 0) or 0)
            >= int(enabled_eval.get("sample_size", 0) or 0)
        )

    def _promotion_gate_thresholds(self) -> dict[str, Any]:
        return {
            "minimum_sample_size": int(getattr(self.config, "research_min_proposals", 1) or 1),
            "minimum_net_return_after_costs": float(
                getattr(self.config, "research_min_net_return_pct", 0.0) or 0.0
            ),
            "minimum_win_rate": float(
                getattr(self.config, "research_min_net_win_rate", 0.0) or 0.0
            ),
            "maximum_drawdown_rule": "drawdown_must_be_lte_abs_net_return",
            "minimum_score_rule": "beats_thresholds_must_be_true",
            "data_coverage_requirements": [
                "sample_size_must_be_positive_or_have_no_coverage_failure",
                "zero_decision_reason_must_not_be_insufficient_history_or_missing_bars",
            ],
            "concentration_fragility_rule": "symbols_with_decisions_must_be_greater_than_1_when_sample_size_positive",
            "other_gates": [
                "no_candidates_evaluated",
                "no_trades_generated",
                "no_usable_replay_decisions",
                "too_many_stop_hits",
                "too_many_time_exits",
            ],
            "challenger_flip_requirements_when_enabled_exists": [
                "candidate_must_pass_promotion_gate",
                "candidate_net_return_after_costs_must_be_greater_than_enabled",
                "candidate_win_rate_must_be_gte_enabled",
                "candidate_sample_size_must_be_gte_enabled",
            ],
        }

    def _promotion_gate_failure_reasons(self, evaluation: dict[str, Any] | None) -> list[str]:
        if not evaluation:
            return ["missing_evaluation"]
        reasons: list[str] = []
        min_proposals = int(getattr(self.config, "research_min_proposals", 1) or 1)
        min_net_return = float(getattr(self.config, "research_min_net_return_pct", 0.0) or 0.0)
        min_win_rate = float(getattr(self.config, "research_min_net_win_rate", 0.0) or 0.0)
        sample_size = int(evaluation.get("sample_size", 0) or 0)
        net_return = float(evaluation.get("net_return_after_costs", 0.0) or 0.0)
        win_rate = float(evaluation.get("win_rate", 0.0) or 0.0)
        drawdown = evaluation.get("drawdown")
        target_hits = int(evaluation.get("target_hit_count", 0) or 0)
        stop_hits = int(evaluation.get("stop_hit_count", 0) or 0)
        time_exits = int(evaluation.get("time_exit_count", 0) or 0)
        raw_payload = dict(evaluation.get("raw_json", {}) or evaluation.get("raw", {}) or {})
        diagnostics = dict(raw_payload.get("diagnostics", {}) or {})
        data_adequacy = dict(diagnostics.get("data_adequacy", {}) or {})
        symbols_with_decisions = list(
            diagnostics.get("symbols_with_decisions", []) or evaluation.get("symbols_tested", []) or []
        )
        zero_decision_reason = str(data_adequacy.get("zero_decision_reason", "") or "")
        candidates_evaluated = int(evaluation.get("candidates_evaluated", 0) or 0)
        proposals_created = int(evaluation.get("proposals_created", 0) or 0)

        if sample_size <= 0:
            if zero_decision_reason in {
                "insufficient_crypto_history",
                "insufficient_history",
                "insufficient_market_history",
                "no_bars_for_timeframe",
                "no_symbols_available",
            }:
                reasons.append("insufficient_data_coverage")
            elif candidates_evaluated <= 0:
                reasons.append("no_candidates_evaluated")
            elif proposals_created <= 0:
                reasons.append("no_trades_generated")
            else:
                reasons.append("no_usable_replay_decisions")
        if 0 < sample_size < min_proposals:
            reasons.append("sample_size_too_small")
        if net_return < min_net_return:
            reasons.append("net_return_below_threshold")
        if win_rate < min_win_rate:
            reasons.append("win_rate_below_threshold")
        if drawdown is not None and float(drawdown or 0.0) > max(0.0, abs(float(net_return or 0.0))):
            reasons.append("max_drawdown_too_high")
        if stop_hits > target_hits and stop_hits >= max(2, time_exits):
            reasons.append("too_many_stop_hits")
        if time_exits > max(target_hits, stop_hits) and time_exits >= 2:
            reasons.append("too_many_time_exits")
        if sample_size > 0 and len(symbols_with_decisions) <= 1:
            reasons.append("concentration_fragility")
        if not bool(evaluation.get("beats_thresholds")):
            reasons.append("score_below_threshold")
        return reasons

    def _variant_summary(self, definition: dict[str, Any] | None, evaluation: dict[str, Any] | None) -> str:
        if not definition:
            return ""
        return (
            f"{definition.get('base_strategy_id', '')}/"
            f"{definition.get('profile_id', '')}/"
            f"{definition.get('timeframe', '')}/"
            f"{definition.get('variant_id', '')}"
            f" score={float((evaluation or {}).get('net_return_after_costs', 0.0) or 0.0):.4f}"
            f" sample_size={int((evaluation or {}).get('sample_size', 0) or 0)}"
        )

    def _variant_research_cycle_singleton_dir(self) -> Path:
        configured = str(
            getattr(self.config, "variant_research_cycle_singleton_dir", "") or ""
        ).strip()
        if configured:
            return Path(configured)
        return Path("/tmp/ghostfrog-centaur-variant-research-cycle.lock")

    def _acquire_variant_research_cycle_singleton(self) -> dict[str, Any]:
        lock_dir = self._variant_research_cycle_singleton_dir()
        pid_file = lock_dir / "pid"
        state = {"lock_dir": lock_dir, "pid_file": pid_file, "owned": False}
        try:
            lock_dir.mkdir()
        except FileExistsError:
            metadata = self._read_lock_metadata(pid_file)
            existing_pid = str(metadata.get("pid", "") or "")
            if existing_pid and existing_pid != str(os.getpid()) and self._pid_is_running(existing_pid):
                raise VariantResearchCycleAlreadyRunningError(
                    "Another variant research cycle is already running; skipping overlap."
                )
            pid_file.unlink(missing_ok=True)
            lock_dir.rmdir()
            lock_dir.mkdir()
        self._write_lock_metadata(pid_file)
        state["owned"] = True
        return state

    def _release_variant_research_cycle_singleton(self, state: dict[str, Any]) -> None:
        if not state.get("owned"):
            return
        pid_file = state.get("pid_file")
        lock_dir = state.get("lock_dir")
        if isinstance(pid_file, Path):
            pid_file.unlink(missing_ok=True)
        if isinstance(lock_dir, Path):
            try:
                lock_dir.rmdir()
            except OSError:
                pass

    def _read_lock_metadata(self, pid_file: Path) -> dict[str, str]:
        try:
            raw = pid_file.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return {}
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        if not lines:
            return {}
        metadata: dict[str, str] = {}
        if "=" not in lines[0]:
            metadata["pid"] = lines[0]
        for line in lines:
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            metadata[key.strip()] = value.strip()
        return metadata

    def _write_lock_metadata(self, pid_file: Path) -> None:
        pid_file.write_text(f"pid={os.getpid()}\n", encoding="utf-8")

    def _pid_is_running(self, pid_text: str) -> bool:
        try:
            os.kill(int(pid_text), 0)
        except (OSError, ValueError):
            return False
        return True

    def _supports_variant_research_storage(self) -> bool:
        required_methods = (
            "ensure_strategy_variant_definition",
            "record_strategy_variant_evaluation",
            "list_strategy_variant_definitions",
            "list_strategy_variant_evaluations",
        )
        return all(callable(getattr(self.usage_ledger, name, None)) for name in required_methods)

    def _plan_variant_summary(self, item: Any) -> str:
        if not isinstance(item, dict):
            return ""
        return str(item.get("variant_id", "") or "")

    def _render_next_variants(self, rows: Any) -> str:
        items = []
        for row in list(rows or []):
            if not isinstance(row, dict):
                continue
            variant_id = str(row.get("variant_id", "") or "")
            reason = str(row.get("selection_reason", "") or "")
            if not variant_id:
                continue
            items.append(f"{variant_id}:{reason or 'selected'}")
        return ",".join(items) or "-"

    def _render_skipped_variants(self, rows: Any) -> str:
        items = []
        for row in list(rows or []):
            if not isinstance(row, dict):
                continue
            variant_id = str(row.get("variant_id", "") or "")
            reason = str(row.get("skip_reason", "") or row.get("selection_reason", "") or "")
            if not variant_id:
                continue
            items.append(f"{variant_id}:{reason or 'skipped'}")
        return ",".join(items) or "-"
