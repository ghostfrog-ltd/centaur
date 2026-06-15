from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from hashlib import sha1
import json
import shlex
from typing import Any

from app.framework.reporting.strategy_portfolio_research_planner import (
    DEFAULT_RESEARCH_EXPANSION_COMMAND,
    StrategyPortfolioResearchPlannerReport,
)
from app.framework.reporting.strategy_variant_research import StrategyVariantResearchService
from app.framework.runtime.settings import RuntimeConfig, load_runtime_config
from app.framework.storage.usage import UsageLedger


SAFETY_STATEMENT = "Research-only expansion planner. No paper trades, approvals, live settings, thresholds, or promotion policy were changed."
_CANDIDATE_METADATA_KEY = "__research_candidate_metadata__"
DEFAULT_IDEA_BATCH_SIZE = 5
DEFAULT_MAX_GENERATED_IDEAS = 25
_SUPPORTED_GENERATED_ASSET_CLASSES = {"crypto", "equity"}
_NATIVE_OR_PREPARED_RESEARCH_TIMEFRAMES = {
    "crypto": {"15Min", "1Hour", "1Day"},
    "equity": {"15Min", "1Hour", "1Day"},
}
_RESAMPLABLE_RESEARCH_TIMEFRAMES = {
    ("crypto", "15Min"),
    ("crypto", "1Day"),
}
_TERMINAL_GENERATED_STATUSES = {
    "failed_replay_prep",
    "rejected_generated_idea",
    "unexecutable",
    "no_viable_signal_after_variant_research",
    "insufficient_history_after_variant_research",
    "deprioritise_until_new_data",
    "no_viable_signal_after_precompute",
    "deprioritise",
    "retire_candidate",
    "insufficient_data_after_precompute",
    "insufficient_data",
    "insufficient_sample",
}
_FAILED_GENERATED_STATUSES = {
    "failed_replay_prep",
    "rejected_generated_idea",
    "unexecutable",
    "no_viable_signal_after_variant_research",
    "insufficient_history_after_variant_research",
    "deprioritise_until_new_data",
    "no_viable_signal_after_precompute",
    "deprioritise",
    "retire_candidate",
    "insufficient_data_after_precompute",
    "insufficient_data",
    "insufficient_sample",
}
_PENDING_GENERATED_STATUSES = {
    "pending",
    "queued_for_research",
    "needs_full_history_replay",
    "coverage_unproven",
}
_NEAR_MISS_RESEARCH_CANDIDATE_STATUS = "near_miss_research_candidate"
_NEAR_MISS_MIN_SAMPLE_SIZE = 1000
_NEAR_MISS_MIN_NET_RETURN_AFTER_COSTS = 0.10
_NEAR_MISS_MIN_WIN_RATE = 0.50
_FINAL_PROMOTION_WIN_RATE_TARGET = 0.55
_FAILED_FAMILY_PREFIXES = (
    "mean_reversion.snapback",
    "liquidity_probe.steady_flow",
    "momentum.strong",
    "momentum.balanced",
    "crypto_research.dip_rebound",
    "crypto_research.range_breakout",
    "crypto_pullback",
)
EQUITY_GENERATED_TEMPLATE_EXPANSION_PLAN = (
    {
        "template_id": "equity_volatility_breakout_research_v1",
        "base_strategy_id": "momentum.volatility_breakout",
        "implemented_profile_id": "volatility_breakout",
        "asset_class": "equity",
        "candidate_timeframes": ("15Min", "1Hour", "1Day"),
        "required_data_type": "historical_equity_bars",
        "mutable_parameters": (
            "volume_surge_multiple",
            "atr_floor_pct",
            "lookback_periods",
            "stop_atr_multiple",
            "target_atr_multiple",
        ),
        "activation_blocker": "active_research_only_template_still_requires_candidate_preflight_data_coverage",
    },
    {
        "template_id": "equity_snapback_research_v1",
        "base_strategy_id": "mean_reversion.snapback",
        "implemented_profile_id": "snapback",
        "asset_class": "equity",
        "candidate_timeframes": ("15Min", "1Hour", "1Day"),
        "required_data_type": "historical_equity_bars",
        "mutable_parameters": (
            "max_movement_pct",
            "min_expected_net_move_pct",
            "min_discovery_score",
            "min_trade_count",
        ),
        "activation_blocker": "active_research_only_template_still_requires_candidate_preflight_data_coverage",
    },
    {
        "template_id": "equity_liquidity_probe_research_v1",
        "base_strategy_id": "liquidity_probe.steady_flow",
        "implemented_profile_id": "steady_flow",
        "asset_class": "equity",
        "candidate_timeframes": ("15Min", "1Hour", "1Day"),
        "required_data_type": "historical_equity_bars",
        "mutable_parameters": (
            "min_volume",
            "min_trade_count",
            "min_discovery_score",
        ),
        "activation_blocker": "active_research_only_template_still_requires_candidate_preflight_data_coverage",
    },
)


@dataclass(frozen=True)
class GeneratedStrategyTemplate:
    """Executable research-only template used to mutate implemented strategy profiles."""

    template_id: str
    base_strategy_id: str
    executable_profile_id: str
    profile_slug: str
    label: str
    asset_class: str
    supported_timeframes: tuple[str, ...]
    required_data_type: str
    mutable_parameters: dict[str, tuple[Any, ...]]
    safe_parameter_ranges: dict[str, tuple[float, float]]
    parameter_sets: tuple[dict[str, Any], ...]
    hypothesis_template: str
    entry_logic_summary: str
    exit_logic_summary: str
    risk_assumptions: tuple[str, ...]
    expected_failure_modes: tuple[str, ...]


class ResearchExpansionPlannerReport:
    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: UsageLedger | None = None,
        idea_batch_size: int = DEFAULT_IDEA_BATCH_SIZE,
        max_generated_ideas: int = DEFAULT_MAX_GENERATED_IDEAS,
    ) -> None:
        self.config = config or load_runtime_config()
        self.idea_batch_size = max(1, int(idea_batch_size or DEFAULT_IDEA_BATCH_SIZE))
        self.max_generated_ideas = max(1, int(max_generated_ideas or DEFAULT_MAX_GENERATED_IDEAS))
        self._last_template_generation_summary: dict[str, Any] = {}
        self.usage_ledger = usage_ledger or UsageLedger(
            config=self.config,
            read_only=True,
            skip_schema_bootstrap=True,
            query_timeout_ms=15_000,
            lock_timeout_ms=None,
        )
        self.research_usage_ledger = usage_ledger or UsageLedger(
            config=self.config,
            read_only=False,
            skip_schema_bootstrap=True,
            query_timeout_ms=15_000,
            lock_timeout_ms=5_000,
        )
        self.portfolio_planner = StrategyPortfolioResearchPlannerReport(
            config=self.config,
            usage_ledger=self.usage_ledger,
            operator_mode=True,
        )
        self.variant_service = StrategyVariantResearchService(
            config=self.config,
            usage_ledger=self.research_usage_ledger,
        )

    def build_report(
        self,
        *,
        idea_batch_size: int | None = None,
        max_generated_ideas: int | None = None,
    ) -> dict[str, Any]:
        planner = self.portfolio_planner.build_report()
        generated_specs, rejected_specs = self._persist_generated_specs(
            planner=planner,
            idea_batch_size=idea_batch_size,
            max_generated_ideas=max_generated_ideas,
        )
        refreshed_planner = (
            StrategyPortfolioResearchPlannerReport(
                config=self.config,
                usage_ledger=self.usage_ledger,
                operator_mode=True,
            ).build_report()
            if generated_specs
            and hasattr(self.usage_ledger, "list_strategy_variant_definitions")
            else planner
        )
        planner = refreshed_planner
        ranked = list(planner.get("ranked_strategies", []) or [])
        selected = dict(planner.get("next_actionable_research_candidate") or {})
        expansion = dict(planner.get("research_expansion", {}) or {})
        next_action = str(expansion.get("next_research_expansion_action", "") or "")
        if not next_action:
            if selected:
                next_action = "continue_current_strategy_research"
            elif str(planner.get("research_universe_status", "") or "") == "blocked_on_data_or_runtime":
                next_action = "wait_for_new_market_data"
            else:
                next_action = "generate_new_strategy_family_research_only"
        template_summary = dict(getattr(self, "_last_template_generation_summary", {}) or {})
        return {
            "title": "Research Expansion Planner",
            "portfolio_research_status": str(planner.get("portfolio_research_status", "") or ""),
            "research_universe_status": str(planner.get("research_universe_status", "") or ""),
            "current_strategy_universe_status": str(planner.get("research_universe_status", "") or ""),
            "next_research_expansion_action": next_action,
            "next_required_operator_action": str(
                expansion.get("next_required_operator_action", "")
                or planner.get("next_required_operator_action", "")
                or "generate_new_research_candidates"
            ),
            "next_recommended_command": str(
                (generated_specs[0].get("next_recommended_command", "") if generated_specs else "")
                or expansion.get("next_recommended_command", "")
                or DEFAULT_RESEARCH_EXPANSION_COMMAND
            ),
            "next_generated_candidate": self._identity_string(generated_specs[0]) if generated_specs else "",
            "previous_generated_candidate_excluded": "yes" if generated_specs and generated_specs[0].get("excluded_candidate") else "no",
            "excluded_candidate": str(generated_specs[0].get("excluded_candidate", "") or "") if generated_specs else "",
            "exclusion_reason": str(generated_specs[0].get("exclusion_reason", "") or "") if generated_specs else "",
            "generated_candidate_specs": generated_specs,
            "rejected_generated_candidate_specs": rejected_specs,
            "ideas_generated_count": len(generated_specs) + len(rejected_specs),
            "ideas_queued_count": len(
                [item for item in generated_specs if str(item.get("status", "") or "") in _PENDING_GENERATED_STATUSES]
            ),
            "ideas_rejected_count": len(rejected_specs),
            "idea_batch_size": max(
                1,
                int(idea_batch_size or getattr(self, "idea_batch_size", DEFAULT_IDEA_BATCH_SIZE) or DEFAULT_IDEA_BATCH_SIZE),
            ),
            "max_generated_ideas": max(
                1,
                int(
                    max_generated_ideas
                    or getattr(self, "max_generated_ideas", DEFAULT_MAX_GENERATED_IDEAS)
                    or DEFAULT_MAX_GENERATED_IDEAS
                ),
            ),
            "templates_available": list(template_summary.get("templates_available", []) or []),
            "templates_available_count": int(template_summary.get("templates_available_count", 0) or 0),
            "crypto_templates_available": list(template_summary.get("crypto_templates_available", []) or []),
            "crypto_templates_available_count": int(template_summary.get("crypto_templates_available_count", 0) or 0),
            "equity_templates_available": list(template_summary.get("equity_templates_available", []) or []),
            "equity_templates_available_count": int(template_summary.get("equity_templates_available_count", 0) or 0),
            "equity_generated_template_expansion_plan": list(
                template_summary.get("equity_generated_template_expansion_plan", []) or []
            ),
            "equity_generated_templates_intentional_status": str(
                template_summary.get(
                    "equity_generated_templates_intentional_status",
                    "not_active_until_preflighted",
                )
                or "not_active_until_preflighted"
            ),
            "templates_used": list(template_summary.get("templates_used", []) or []),
            "templates_used_count": int(template_summary.get("templates_used_count", 0) or 0),
            "template_space_total": int(template_summary.get("template_space_total", 0) or 0),
            "template_space_consumed": int(template_summary.get("template_space_consumed", 0) or 0),
            "template_space_rejected_preflight": int(template_summary.get("template_space_rejected_preflight", 0) or 0),
            "remaining_generation_capacity": int(template_summary.get("remaining_generation_capacity", 0) or 0),
            "current_generation_capacity_used": int(template_summary.get("current_generation_capacity_used", 0) or 0),
            "current_generation_capacity_remaining": int(
                template_summary.get("current_generation_capacity_remaining", 0) or 0
            ),
            "template_space_remaining_after_historical": int(
                template_summary.get("template_space_remaining_after_historical", 0) or 0
            ),
            "template_space_exhausted": str(template_summary.get("template_space_exhausted", "no") or "no"),
            "exhausted_templates": list(template_summary.get("exhausted_templates", []) or []),
            "generation_failure_category_counts": dict(template_summary.get("generation_failure_category_counts", {}) or {}),
            "generation_skip_reason_counts": dict(template_summary.get("generation_skip_reason_counts", {}) or {}),
            "template_candidate_decisions": list(template_summary.get("template_candidate_decisions", []) or []),
            "command_allowlist_status": (
                "allowlisted_research_only"
                if generated_specs
                and all(str(item.get("command_execution_mode", "") or "") == "allowlisted_research_only" for item in generated_specs)
                else "not_generated"
            ),
            "recommendations": self._recommendations(
                planner=planner,
                ranked=ranked,
            ),
            "selected_next_strategy": selected,
            "paper_candidate_status": "blocked",
            "paper_trading_allowed": "no",
            "live_state": "unchanged",
            "threshold_state": "unchanged",
            "promotion_policy_state": "unchanged",
            "safety_statement": SAFETY_STATEMENT,
        }

    def template_registry_report(
        self,
        *,
        max_generated_ideas: int | None = None,
    ) -> dict[str, Any]:
        """Return registered generated-template capacity without creating candidates."""
        generated_limit = max(
            1,
            int(
                max_generated_ideas
                or getattr(self, "max_generated_ideas", DEFAULT_MAX_GENERATED_IDEAS)
                or DEFAULT_MAX_GENERATED_IDEAS
            ),
        )
        summary = self._empty_template_generation_summary(reason="registry_snapshot")
        summary["max_generated_ideas"] = generated_limit
        summary["template_registry_snapshot_only"] = "yes"
        return summary

    def _recommendations(self, *, planner: dict[str, Any], ranked: list[dict[str, Any]]) -> list[str]:
        universe = str(planner.get("research_universe_status", "") or "")
        runtime_action = dict(planner.get("next_data_runtime_action", {}) or {})
        recommendations: list[str] = []
        if universe == "exhausted_current_strategy_set":
            recommendations.extend(
                [
                    "generate new strategy family candidates from recent market behavior",
                    "test alternate crypto timeframes research-only",
                    "test alternate holding windows research-only",
                ]
            )
            if str(runtime_action.get("action", "") or "") == "adjust_signal_generation_research_only":
                recommendations.append("widen signal definitions research-only for zero-sample candidates")
        if universe in {"blocked_on_data_or_runtime", "waiting_for_new_data"}:
            recommendations.append("import or backfill more historical data if sample size remains the limiting factor")
            recommendations.append("wait_for_new_market_data if no bounded research action remains")
        if not recommendations:
            recommendations.append("continue the current bounded research path without changing paper/live state")
        return recommendations

    def render(self) -> str:
        report = self.build_report()
        lines = [
            str(report.get("title", "Research Expansion Planner")),
            f"portfolio_research_status={report.get('portfolio_research_status', '') or ''}",
            f"research_universe_status={report.get('research_universe_status', '') or ''}",
            f"next_research_expansion_action={report.get('next_research_expansion_action', '') or ''}",
            f"next_required_operator_action={report.get('next_required_operator_action', '') or ''}",
            f"next_recommended_command={report.get('next_recommended_command', '') or DEFAULT_RESEARCH_EXPANSION_COMMAND}",
            f"next_generated_candidate={report.get('next_generated_candidate', '') or ''}",
            f"previous_generated_candidate_excluded={report.get('previous_generated_candidate_excluded', '') or 'no'}",
            f"excluded_candidate={report.get('excluded_candidate', '') or ''}",
            f"exclusion_reason={report.get('exclusion_reason', '') or ''}",
            f"templates_available={','.join(report.get('templates_available', []) or [])}",
            f"crypto_templates_available={','.join(report.get('crypto_templates_available', []) or [])}",
            f"equity_templates_available={','.join(report.get('equity_templates_available', []) or [])}",
            f"equity_generated_templates_intentional_status={report.get('equity_generated_templates_intentional_status', '') or ''}",
            f"templates_used={','.join(report.get('templates_used', []) or [])}",
            f"template_space_total={report.get('template_space_total', 0) or 0}",
            f"template_space_consumed={report.get('template_space_consumed', 0) or 0}",
            f"template_space_rejected_preflight={report.get('template_space_rejected_preflight', 0) or 0}",
            f"remaining_generation_capacity={report.get('remaining_generation_capacity', 0) or 0}",
            f"current_generation_capacity_used={report.get('current_generation_capacity_used', 0) or 0}",
            f"current_generation_capacity_remaining={report.get('current_generation_capacity_remaining', 0) or 0}",
            f"template_space_remaining_after_historical={report.get('template_space_remaining_after_historical', 0) or 0}",
            f"template_space_exhausted={report.get('template_space_exhausted', 'no') or 'no'}",
            f"exhausted_templates={','.join(report.get('exhausted_templates', []) or [])}",
        ]
        for spec in list(report.get("generated_candidate_specs", []) or []):
            lines.append(
                "generated_candidate_spec="
                f"{spec.get('candidate_id', '')}|"
                f"{spec.get('base_strategy_id', '')}/"
                f"{spec.get('profile_id', '')}/"
                f"{spec.get('timeframe', '')}|"
                f"{spec.get('command_execution_mode', '')}|"
                f"template={spec.get('template_id', '')}|"
                f"params={json.dumps(spec.get('parameter_set', {}) or {}, sort_keys=True)}"
            )
        for spec in list(report.get("rejected_generated_candidate_specs", []) or []):
            lines.append(
                "rejected_generated_candidate_spec="
                f"{spec.get('candidate_id', '')}|"
                f"{spec.get('base_strategy_id', '')}/"
                f"{spec.get('profile_id', '')}/"
                f"{spec.get('timeframe', '')}|"
                f"{spec.get('failure_category', '')}|"
                f"{spec.get('failure_reason', '')}"
            )
        for plan in list(report.get("equity_generated_template_expansion_plan", []) or []):
            lines.append(
                "equity_generated_template_expansion_plan="
                f"{plan.get('template_id', '')}|"
                f"{plan.get('base_strategy_id', '')}/"
                f"{plan.get('implemented_profile_id', '')}|"
                f"timeframes={','.join(plan.get('candidate_timeframes', []) or [])}|"
                f"activation_blocker={plan.get('activation_blocker', '')}"
            )
        for recommendation in list(report.get("recommendations", []) or []):
            lines.append(f"recommendation={recommendation}")
        lines.append(str(report.get("safety_statement", "")))
        return "\n".join(lines)

    def _persist_generated_specs(
        self,
        *,
        planner: dict[str, Any],
        idea_batch_size: int | None = None,
        max_generated_ideas: int | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        specs, rejected_specs = self._build_generated_candidate_specs(
            planner=planner,
            idea_batch_size=idea_batch_size,
            max_generated_ideas=max_generated_ideas,
        )
        if (
            not specs
            and not rejected_specs
        ):
            return specs, rejected_specs
        if (
            not hasattr(self, "research_usage_ledger")
            or not hasattr(self.research_usage_ledger, "ensure_strategy_variant_definition")
        ):
            return specs, rejected_specs
        now = datetime.now().astimezone()
        persisted_rejections = [
            self._persist_rejected_generated_spec(spec=spec, created_at=now)
            for spec in rejected_specs
        ]
        if (
            not specs
            or not hasattr(self, "research_usage_ledger")
            or not hasattr(self.research_usage_ledger, "ensure_strategy_variant_definition")
        ):
            return specs, persisted_rejections
        persisted: list[dict[str, Any]] = []
        for raw_spec in specs:
            spec = self._with_queued_idea_card(spec=raw_spec, created_at=now)
            if self._is_near_miss_generated_spec(spec):
                persisted.append(self._persist_near_miss_generated_spec(spec=spec, created_at=now))
                continue
            if not str(spec.get("candidate_id", "") or "").strip():
                persisted.append(dict(spec))
                continue
            existing = self._existing_generated_definition(spec=spec)
            if existing:
                existing_status = str(existing.get("evaluation_status", "") or "")
                target_status = existing_status or str(spec.get("status", "") or "")
                latest_existing = self._latest_strategy_variant_evaluation(spec)
                existing_coverage = self._latest_replay_coverage(latest_existing) if latest_existing else {}
                should_requeue_existing = (
                    existing_status not in _PENDING_GENERATED_STATUSES
                    and not self._terminal_generated_definition_is_structural(existing)
                    and str(existing_coverage.get("full_available_history_used", "") or "") != "yes"
                )
                if should_requeue_existing:
                    target_status = "needs_full_history_replay"
                    updater = getattr(self.research_usage_ledger, "update_strategy_variant_definition_status", None)
                    if callable(updater):
                        notes = {
                            **spec,
                            "status": target_status,
                            "lifecycle_status": target_status,
                            "research_status": "coverage_unproven",
                            "coverage_status": "coverage_unproven",
                            "needs_full_history_replay": "yes",
                            "previous_evaluation_status": existing_status,
                            "generation_queue_reason": (
                                "existing_generated_candidate_lacked_full_history_replay_coverage"
                            ),
                            "full_available_history_used": str(
                                existing_coverage.get("full_available_history_used", "") or "no"
                            ),
                            "coverage_unproven_reason": str(
                                existing_coverage.get("if_no_exact_reason", "")
                                or "existing_generated_candidate_lacked_full_history_replay_coverage"
                            ),
                        }
                        updater(
                            variant_id=str(existing.get("variant_id", "") or spec.get("candidate_id", "") or ""),
                            evaluation_status=target_status,
                            latest_evaluation_at=existing.get("latest_evaluation_at"),
                            notes=json.dumps(notes, sort_keys=True),
                        )
                persisted.append(
                    {
                        **spec,
                        "persisted_variant_id": str(existing.get("variant_id", "") or spec.get("candidate_id", "") or ""),
                        "status": target_status,
                        "created_this_run": "no",
                        "generation_queue_reason": (
                            "existing_generated_candidate_lacked_full_history_replay_coverage"
                            if should_requeue_existing
                            else f"existing_generated_candidate_status:{target_status or 'unknown'}"
                        ),
                    }
                )
                continue
            params = dict(spec.get("params", {}) or {})
            params[_CANDIDATE_METADATA_KEY] = {
                "candidate_id": str(spec.get("candidate_id", "") or ""),
                "source_profile_id": str(spec.get("source_profile_id", "") or spec.get("profile_id", "") or ""),
                "label": str(spec.get("label", "") or ""),
                "hypothesis": str(spec.get("hypothesis", "") or ""),
                "strategy_family": str(spec.get("strategy_family", "") or spec.get("base_strategy_id", "") or ""),
                "strategy_name": str(spec.get("strategy_name", "") or spec.get("label", "") or spec.get("profile_id", "") or ""),
                "asset_class": str(spec.get("asset_class", "") or ""),
                "timeframe": str(spec.get("timeframe", "") or ""),
                "symbols_universe": spec.get("symbols_universe", ""),
                "entry_logic_summary": spec.get("entry_logic_summary", ""),
                "exit_logic_summary": spec.get("exit_logic_summary", ""),
                "risk_assumptions": spec.get("risk_assumptions", []),
                "expected_failure_modes": spec.get("expected_failure_modes", []),
                "research_only": True,
                "created_at": spec.get("created_at", now.isoformat()),
                "generated_at": spec.get("created_at", now.isoformat()),
                "status": "queued_for_research",
                "next_recommended_command": str(spec.get("next_recommended_command", "") or ""),
                "template_id": str(spec.get("template_id", "") or ""),
                "implemented_profile_id": str(spec.get("implemented_profile_id", "") or spec.get("source_profile_id", "") or ""),
                "executable_profile_mapping": str(spec.get("executable_profile_mapping", "") or ""),
                "required_data_type": str(spec.get("required_data_type", "") or ""),
                "parameter_set": dict(spec.get("parameter_set", {}) or {}),
                "mutable_parameters": dict(spec.get("mutable_parameters", {}) or {}),
                "safe_parameter_ranges": dict(spec.get("safe_parameter_ranges", {}) or {}),
                "replay_command_builder": str(spec.get("replay_command_builder", "") or ""),
                "actionable_generated_candidate": True,
                "preflight_status": str(spec.get("preflight_status", "") or ""),
                "preflight_data_status": str(spec.get("preflight_data_status", "") or ""),
                "preflight_diagnostics": dict(spec.get("preflight_diagnostics", {}) or {}),
                "parameter_set_valid": str(spec.get("parameter_set_valid", "") or ""),
                "strategy_logic_implemented": str(spec.get("strategy_logic_implemented", "") or ""),
                "profile_maps_to_executable_logic": str(spec.get("profile_maps_to_executable_logic", "") or ""),
                "timeframe_supported_by_replay_engine": str(spec.get("timeframe_supported_by_replay_engine", "") or ""),
                "required_bars_data_exist": str(spec.get("required_bars_data_exist", "") or ""),
                "resampling_exists_if_native_bars_missing": str(
                    spec.get("resampling_exists_if_native_bars_missing", "") or ""
                ),
                "replay_command_created": str(spec.get("replay_command_created", "") or ""),
                "candidate_can_be_picked_up_by_planner": str(spec.get("candidate_can_be_picked_up_by_planner", "") or ""),
            }
            stored = self.research_usage_ledger.ensure_strategy_variant_definition(
                variant_id=str(spec.get("candidate_id", "") or ""),
                base_strategy_id=str(spec.get("base_strategy_id", "") or ""),
                profile_id=str(spec.get("profile_id", "") or ""),
                timeframe=str(spec.get("timeframe", "") or ""),
                params=params,
                created_at=now,
                created_by="research_expansion_planner",
                generation_reason="research_expansion_candidate",
                evaluation_status="queued_for_research",
                notes=json.dumps(spec, sort_keys=True),
            )
            persisted.append({**spec, "persisted_variant_id": str(stored.get("variant_id", "") or spec.get("candidate_id", "") or "")})
            persisted[-1]["created_this_run"] = "yes"
            persisted[-1]["generation_queue_reason"] = "new_generated_candidate_preflight_passed"
        return persisted, persisted_rejections

    def _persist_rejected_generated_spec(self, *, spec: dict[str, Any], created_at: datetime) -> dict[str, Any]:
        rejected = dict(spec)
        if not rejected:
            return {}
        rejected.setdefault("created_at", created_at.isoformat())
        rejected["status"] = "rejected_generated_idea"
        rejected["lifecycle_status"] = str(rejected.get("lifecycle_status", "") or "unexecutable")
        candidate_id = str(rejected.get("candidate_id", "") or "").strip()
        if not candidate_id:
            return rejected
        params = dict(rejected.get("params", {}) or {})
        params[_CANDIDATE_METADATA_KEY] = {
            "candidate_id": candidate_id,
            "source_profile_id": str(rejected.get("source_profile_id", "") or rejected.get("profile_id", "") or ""),
            "label": str(rejected.get("label", "") or ""),
            "strategy_family": str(rejected.get("strategy_family", "") or rejected.get("base_strategy_id", "") or ""),
            "strategy_name": str(rejected.get("strategy_name", "") or rejected.get("label", "") or rejected.get("profile_id", "") or ""),
            "asset_class": str(rejected.get("asset_class", "") or ""),
            "timeframe": str(rejected.get("timeframe", "") or ""),
            "symbols_universe": rejected.get("symbols_universe", ""),
            "entry_logic_summary": rejected.get("entry_logic_summary", ""),
            "exit_logic_summary": rejected.get("exit_logic_summary", ""),
            "risk_assumptions": rejected.get("risk_assumptions", []),
            "expected_failure_modes": rejected.get("expected_failure_modes", []),
            "research_only": True,
            "created_at": rejected.get("created_at", created_at.isoformat()),
            "generated_at": rejected.get("created_at", created_at.isoformat()),
            "status": "rejected_generated_idea",
            "lifecycle_status": rejected["lifecycle_status"],
            "failure_reason": str(rejected.get("failure_reason", "") or rejected.get("preflight_failure_reason", "") or ""),
            "failure_category": str(rejected.get("failure_category", "") or "other_exact_reason"),
            "template_id": str(rejected.get("template_id", "") or ""),
            "implemented_profile_id": str(rejected.get("implemented_profile_id", "") or rejected.get("source_profile_id", "") or ""),
            "executable_profile_mapping": str(rejected.get("executable_profile_mapping", "") or ""),
            "required_data_type": str(rejected.get("required_data_type", "") or ""),
            "parameter_set": dict(rejected.get("parameter_set", {}) or {}),
            "mutable_parameters": dict(rejected.get("mutable_parameters", {}) or {}),
            "safe_parameter_ranges": dict(rejected.get("safe_parameter_ranges", {}) or {}),
            "replay_command_builder": str(rejected.get("replay_command_builder", "") or ""),
            "actionable_generated_candidate": False,
            "preflight_status": str(rejected.get("preflight_status", "") or ""),
            "preflight_data_status": str(rejected.get("preflight_data_status", "") or ""),
            "preflight_diagnostics": dict(rejected.get("preflight_diagnostics", {}) or {}),
            "parameter_set_valid": str(rejected.get("parameter_set_valid", "") or ""),
            "strategy_logic_implemented": str(rejected.get("strategy_logic_implemented", "") or ""),
            "profile_maps_to_executable_logic": str(rejected.get("profile_maps_to_executable_logic", "") or ""),
            "timeframe_supported_by_replay_engine": str(rejected.get("timeframe_supported_by_replay_engine", "") or ""),
            "required_bars_data_exist": str(rejected.get("required_bars_data_exist", "") or ""),
            "resampling_exists_if_native_bars_missing": str(
                rejected.get("resampling_exists_if_native_bars_missing", "") or ""
            ),
            "replay_command_created": str(rejected.get("replay_command_created", "") or ""),
            "candidate_can_be_picked_up_by_planner": str(rejected.get("candidate_can_be_picked_up_by_planner", "") or ""),
            "exact_gate_failed": str(rejected.get("exact_gate_failed", "") or ""),
        }
        try:
            self.research_usage_ledger.ensure_strategy_variant_definition(
                variant_id=candidate_id,
                base_strategy_id=str(rejected.get("base_strategy_id", "") or ""),
                profile_id=str(rejected.get("profile_id", "") or ""),
                timeframe=str(rejected.get("timeframe", "") or ""),
                params=params,
                created_at=created_at,
                created_by="research_expansion_planner",
                generation_reason="research_expansion_candidate",
                evaluation_status="rejected_generated_idea",
                latest_evaluation_at=created_at,
                notes=json.dumps(rejected, sort_keys=True),
            )
            updater = getattr(self.research_usage_ledger, "update_strategy_variant_definition_status", None)
            if callable(updater):
                updater(
                    variant_id=candidate_id,
                    evaluation_status="rejected_generated_idea",
                    latest_evaluation_at=created_at,
                    notes=json.dumps(rejected, sort_keys=True),
                )
        except Exception as exc:
            rejected["persistence_status"] = "failed"
            rejected["persistence_error"] = f"{type(exc).__name__}: {exc}"
        else:
            rejected["persistence_status"] = "recorded"
        return rejected

    def _is_near_miss_generated_spec(self, spec: dict[str, Any]) -> bool:
        values = {
            str(spec.get("classification", "") or ""),
            str(spec.get("status", "") or ""),
            str(spec.get("lifecycle_status", "") or ""),
            str(spec.get("research_status", "") or ""),
        }
        return _NEAR_MISS_RESEARCH_CANDIDATE_STATUS in values

    def _persist_near_miss_generated_spec(self, *, spec: dict[str, Any], created_at: datetime) -> dict[str, Any]:
        near_miss = dict(spec)
        if not near_miss:
            return {}
        near_miss.setdefault("created_at", created_at.isoformat())
        near_miss["classification"] = _NEAR_MISS_RESEARCH_CANDIDATE_STATUS
        near_miss["status"] = _NEAR_MISS_RESEARCH_CANDIDATE_STATUS
        near_miss["lifecycle_status"] = _NEAR_MISS_RESEARCH_CANDIDATE_STATUS
        near_miss["research_status"] = _NEAR_MISS_RESEARCH_CANDIDATE_STATUS
        near_miss["paper_candidate_status"] = "blocked"
        near_miss["paper_trading_allowed"] = "no"
        near_miss["promotion_policy_state"] = "unchanged"
        near_miss["failure_category"] = ""
        near_miss["failure_reason"] = ""
        candidate_id = str(near_miss.get("candidate_id", "") or "").strip()
        if not candidate_id:
            return near_miss
        diagnostics = dict(
            near_miss.get("near_miss_diagnostics")
            or near_miss.get("preflight_diagnostics")
            or {}
        )
        params = dict(near_miss.get("params", {}) or {})
        params[_CANDIDATE_METADATA_KEY] = {
            "candidate_id": candidate_id,
            "source_profile_id": str(near_miss.get("source_profile_id", "") or near_miss.get("profile_id", "") or ""),
            "label": str(near_miss.get("label", "") or ""),
            "strategy_family": str(near_miss.get("strategy_family", "") or near_miss.get("base_strategy_id", "") or ""),
            "strategy_name": str(near_miss.get("strategy_name", "") or near_miss.get("label", "") or near_miss.get("profile_id", "") or ""),
            "asset_class": str(near_miss.get("asset_class", "") or ""),
            "timeframe": str(near_miss.get("timeframe", "") or ""),
            "symbols_universe": near_miss.get("symbols_universe", ""),
            "entry_logic_summary": near_miss.get("entry_logic_summary", ""),
            "exit_logic_summary": near_miss.get("exit_logic_summary", ""),
            "risk_assumptions": near_miss.get("risk_assumptions", []),
            "expected_failure_modes": near_miss.get("expected_failure_modes", []),
            "research_only": True,
            "created_at": near_miss.get("created_at", created_at.isoformat()),
            "generated_at": near_miss.get("created_at", created_at.isoformat()),
            "evaluation_status": "evaluated",
            "classification": _NEAR_MISS_RESEARCH_CANDIDATE_STATUS,
            "status": _NEAR_MISS_RESEARCH_CANDIDATE_STATUS,
            "lifecycle_status": _NEAR_MISS_RESEARCH_CANDIDATE_STATUS,
            "research_status": _NEAR_MISS_RESEARCH_CANDIDATE_STATUS,
            "sample_size": int(near_miss.get("sample_size", diagnostics.get("sample_size", 0)) or 0),
            "net_return_after_costs": float(
                near_miss.get("net_return_after_costs", diagnostics.get("net_return_after_costs", 0.0))
                or 0.0
            ),
            "win_rate": float(near_miss.get("win_rate", diagnostics.get("win_rate", 0.0)) or 0.0),
            "full_available_history_used": str(
                near_miss.get("full_available_history_used", diagnostics.get("full_available_history_used", "yes"))
                or "yes"
            ),
            "near_miss_diagnostics": diagnostics,
            "follow_on_mutations": list(near_miss.get("follow_on_mutations", []) or []),
            "follow_on_recommended_command": str(near_miss.get("follow_on_recommended_command", "") or ""),
            "target_win_rate": float(near_miss.get("target_win_rate", _FINAL_PROMOTION_WIN_RATE_TARGET) or 0.0),
            "next_recommended_command": str(near_miss.get("next_recommended_command", "") or ""),
            "template_id": str(near_miss.get("template_id", "") or ""),
            "implemented_profile_id": str(near_miss.get("implemented_profile_id", "") or near_miss.get("source_profile_id", "") or ""),
            "executable_profile_mapping": str(near_miss.get("executable_profile_mapping", "") or ""),
            "required_data_type": str(near_miss.get("required_data_type", "") or ""),
            "parameter_set": dict(near_miss.get("parameter_set", {}) or {}),
            "mutable_parameters": dict(near_miss.get("mutable_parameters", {}) or {}),
            "safe_parameter_ranges": dict(near_miss.get("safe_parameter_ranges", {}) or {}),
            "replay_command_builder": str(near_miss.get("replay_command_builder", "") or ""),
            "actionable_generated_candidate": True,
            "preflight_status": str(near_miss.get("preflight_status", "") or ""),
            "preflight_data_status": str(near_miss.get("preflight_data_status", "") or ""),
            "preflight_diagnostics": dict(near_miss.get("preflight_diagnostics", {}) or {}),
            "candidate_can_be_picked_up_by_planner": str(
                near_miss.get("candidate_can_be_picked_up_by_planner", "yes") or "yes"
            ),
        }
        latest_evaluation_at = near_miss.get("latest_evaluation_at")
        if not isinstance(latest_evaluation_at, datetime):
            latest_evaluation_at = created_at
        try:
            stored = self.research_usage_ledger.ensure_strategy_variant_definition(
                variant_id=candidate_id,
                base_strategy_id=str(near_miss.get("base_strategy_id", "") or ""),
                profile_id=str(near_miss.get("profile_id", "") or ""),
                timeframe=str(near_miss.get("timeframe", "") or ""),
                params=params,
                created_at=created_at,
                created_by="research_expansion_planner",
                generation_reason="research_expansion_candidate",
                evaluation_status="evaluated",
                latest_evaluation_at=latest_evaluation_at,
                notes=json.dumps(near_miss, sort_keys=True, default=str),
            )
            updater = getattr(self.research_usage_ledger, "update_strategy_variant_definition_status", None)
            if callable(updater):
                updater(
                    variant_id=candidate_id,
                    evaluation_status="evaluated",
                    latest_evaluation_at=latest_evaluation_at,
                    notes=json.dumps(near_miss, sort_keys=True, default=str),
                )
        except Exception as exc:
            near_miss["persistence_status"] = "failed"
            near_miss["persistence_error"] = f"{type(exc).__name__}: {exc}"
        else:
            stored_row = dict(stored or {}) if isinstance(stored, dict) else {}
            near_miss["persisted_variant_id"] = str(stored_row.get("variant_id", "") or candidate_id)
            near_miss["created_this_run"] = "yes"
            near_miss["generation_queue_reason"] = "existing_full_history_replay_near_miss_follow_on_required"
            near_miss["persistence_status"] = "recorded"
        return near_miss

    def _with_queued_idea_card(self, *, spec: dict[str, Any], created_at: datetime) -> dict[str, Any]:
        if not spec:
            return {}
        created_at_text = created_at.isoformat()
        entry_rules = list(spec.get("entry_rules", []) or [])
        exit_rules = list(spec.get("exit_rules", []) or [])
        stop_rules = list(spec.get("stop_rules", []) or [])
        risk_notes = list(spec.get("risk_notes", []) or [])
        result = dict(spec)
        result.setdefault("created_at", created_at_text)
        if self._is_near_miss_generated_spec(result):
            result["status"] = _NEAR_MISS_RESEARCH_CANDIDATE_STATUS
        else:
            result["status"] = "queued_for_research"
        result["strategy_family"] = str(result.get("strategy_family", "") or result.get("base_strategy_id", "") or "")
        result["strategy_name"] = str(result.get("strategy_name", "") or result.get("label", "") or result.get("profile_id", "") or "")
        result["symbols_universe"] = result.get("symbols_universe") or self._default_symbols_universe(result)
        result["entry_logic_summary"] = result.get("entry_logic_summary") or self._summary_from_rules(
            primary=str(result.get("signal_definition", "") or ""),
            rules=entry_rules,
        )
        result["exit_logic_summary"] = result.get("exit_logic_summary") or self._summary_from_rules(
            primary="; ".join(exit_rules),
            rules=stop_rules,
        )
        result["risk_assumptions"] = result.get("risk_assumptions") or [
            *risk_notes,
            *stop_rules,
            "Research-only queue status; no paper/live authority is granted.",
        ]
        result["expected_failure_modes"] = result.get("expected_failure_modes") or [
            "zero usable replay samples after applying the new signal rules",
            "negative net return after realistic costs",
            "fragile edge concentrated in too few symbols or market regimes",
            "missing historical bars or required replay features",
            "signal rules prove too strict or too permissive during variant research",
        ]
        return result

    def _summary_from_rules(self, *, primary: str, rules: list[Any]) -> str:
        parts = [str(primary or "").strip()]
        parts.extend(str(rule or "").strip() for rule in rules[:4])
        return " ".join(part for part in parts if part)

    def _default_symbols_universe(self, spec: dict[str, Any]) -> str:
        asset_class = str(spec.get("asset_class", "") or "").lower()
        if asset_class == "crypto":
            return "configured crypto research universe from persisted crypto historical bars"
        if asset_class == "equity":
            return "configured equity research universe from persisted equity historical bars"
        return "configured research universe with persisted historical bars"

    def _existing_generated_definition(self, *, spec: dict[str, Any]) -> dict[str, Any]:
        if not hasattr(self.research_usage_ledger, "list_strategy_variant_definitions"):
            return {}
        rows = self.research_usage_ledger.list_strategy_variant_definitions(
            base_strategy_id=str(spec.get("base_strategy_id", "") or ""),
            profile_id=str(spec.get("profile_id", "") or ""),
            timeframe=str(spec.get("timeframe", "") or ""),
        )
        candidate_id = str(spec.get("candidate_id", "") or "")
        for row in rows:
            if str(row.get("variant_id", "") or "") == candidate_id:
                return dict(row)
            params = dict(row.get("params_json", {}) or {})
            metadata = dict(params.get(_CANDIDATE_METADATA_KEY, {}) or {})
            if str(metadata.get("candidate_id", "") or "") == candidate_id:
                return dict(row)
        return {}

    def _build_generated_candidate_specs(
        self,
        *,
        planner: dict[str, Any],
        idea_batch_size: int | None = None,
        max_generated_ideas: int | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        expansion = dict(planner.get("research_expansion", {}) or {})
        universe = str(planner.get("research_universe_status", "") or "")
        portfolio_status = str(planner.get("portfolio_research_status", "") or "")
        next_action = str(expansion.get("next_research_expansion_action", "") or "")
        no_viable_existing_candidate = self._no_viable_existing_candidate(planner=planner)
        should_generate_new_family = (
            next_action == "generate_new_strategy_family_research_only"
            or no_viable_existing_candidate
            or (
                portfolio_status == "no_actionable_candidate"
                and universe in {"exhausted_current_strategy_set", "waiting_for_new_data"}
                and next_action != "widen_range_breakout_signal_search_research_only"
            )
        )
        if not should_generate_new_family and next_action != "widen_range_breakout_signal_search_research_only":
            self._last_template_generation_summary = self._empty_template_generation_summary(
                reason="generation_not_triggered"
            )
            return [], []
        if not hasattr(self, "variant_service"):
            self._last_template_generation_summary = self._empty_template_generation_summary(
                reason="variant_service_missing"
            )
            return [], []
        batch_size = max(
            1,
            int(idea_batch_size or getattr(self, "idea_batch_size", DEFAULT_IDEA_BATCH_SIZE) or DEFAULT_IDEA_BATCH_SIZE),
        )
        generated_limit = max(
            1,
            int(
                max_generated_ideas
                or getattr(self, "max_generated_ideas", DEFAULT_MAX_GENERATED_IDEAS)
                or DEFAULT_MAX_GENERATED_IDEAS
            ),
        )
        templates = self._generation_templates()
        candidate_pool = self._template_candidate_pool(planner=planner, templates=templates)
        summary = self._template_generation_base_summary(templates=templates, candidate_pool=candidate_pool)
        rejected: list[dict[str, Any]] = []
        queueable: list[dict[str, Any]] = []
        template_decisions: list[dict[str, Any]] = []
        consumed_count = 0
        rejected_preflight_count = 0
        skip_reason_counts: dict[str, int] = {}
        failure_category_counts: dict[str, int] = {}
        seen_identities: set[tuple[str, str, str]] = set()
        for spec in candidate_pool:
            identity = (
                str(spec.get("base_strategy_id", "") or ""),
                str(spec.get("profile_id", "") or ""),
                str(spec.get("timeframe", "") or ""),
            )
            if identity in seen_identities:
                continue
            seen_identities.add(identity)
            consumed_reason = self._generated_template_candidate_consumed_reason(spec=spec)
            if consumed_reason:
                consumed_count += 1
                skip_reason_counts[consumed_reason] = skip_reason_counts.get(consumed_reason, 0) + 1
                template_decisions.append(
                    self._template_candidate_decision(
                        spec=spec,
                        decision="already_evaluated_historical",
                        reason=consumed_reason,
                    )
                )
                continue
            validated, rejection = self._preflight_generated_spec(spec=spec)
            if rejection:
                rejected.append(rejection)
                rejected_preflight_count += 1
                category = str(rejection.get("failure_category", "") or "other_exact_reason")
                failure_category_counts[category] = failure_category_counts.get(category, 0) + 1
                template_decisions.append(
                    self._template_candidate_decision(
                        spec=rejection,
                        decision="blocked_before_replay",
                        reason=str(rejection.get("failure_reason", "") or category or "preflight_rejected"),
                    )
                )
                if len(queueable) + len(rejected) >= generated_limit:
                    break
                continue
            validated["generation_decision"] = "template_parameter_mutation"
            validated["candidate_generation_status"] = "executable_template_preflight_passed"
            validated["selection_reason"] = self._generated_spec_selection_reason(validated)
            queueable.append(validated)
            template_id = str(validated.get("template_id", "") or "")
            if template_id and template_id not in summary["templates_used"]:
                summary["templates_used"].append(template_id)
            decision = (
                _NEAR_MISS_RESEARCH_CANDIDATE_STATUS
                if self._is_near_miss_generated_spec(validated)
                else "queued_for_research"
            )
            template_decisions.append(
                self._template_candidate_decision(
                    spec=validated,
                    decision=decision,
                    reason=str(validated.get("selection_reason", "") or "preflight_passed"),
                )
            )
            if len(queueable) >= batch_size:
                break
            if len(queueable) + len(rejected) >= generated_limit:
                break
        summary["template_space_consumed"] = consumed_count
        summary["template_space_rejected_preflight"] = rejected_preflight_count
        summary["generation_failure_category_counts"] = failure_category_counts
        summary["generation_skip_reason_counts"] = skip_reason_counts
        summary["templates_used_count"] = len(summary["templates_used"])
        template_space_remaining = max(
            0,
            int(summary.get("template_space_total", 0) or 0)
            - consumed_count
            - len(queueable)
            - rejected_preflight_count,
        )
        current_capacity_remaining = max(0, generated_limit - len(queueable) - len(rejected))
        summary["remaining_generation_capacity"] = current_capacity_remaining
        summary["current_generation_capacity_used"] = len(queueable) + len(rejected)
        summary["current_generation_capacity_remaining"] = current_capacity_remaining
        summary["template_space_remaining_after_historical"] = template_space_remaining
        summary["template_space_exhausted"] = "yes" if template_space_remaining <= 0 and not queueable else "no"
        summary["exhausted_templates"] = self._exhausted_generation_templates(
            templates=templates,
            candidate_pool=candidate_pool,
            queueable=queueable,
        )
        summary["template_candidate_decisions"] = template_decisions
        self._last_template_generation_summary = summary
        return queueable, rejected

    def _no_viable_existing_candidate(self, *, planner: dict[str, Any]) -> bool:
        if dict(planner.get("next_actionable_research_candidate") or {}):
            return False
        if list(planner.get("untested_strategies", []) or []):
            return False
        if list(planner.get("data_gap_strategies", []) or []):
            return False
        if list(planner.get("promising_but_failed_audit", []) or []):
            return False
        portfolio_status = str(planner.get("portfolio_research_status", "") or "")
        if portfolio_status != "no_actionable_candidate":
            return False
        if not list(planner.get("ranked_strategies", []) or []):
            return True
        return bool(list(planner.get("bad_strategies", []) or []))

    def _generation_templates(self) -> list[GeneratedStrategyTemplate]:
        crypto = self._crypto_generation_templates()
        equity = self._equity_generation_templates()
        templates: list[GeneratedStrategyTemplate] = []
        max_len = max(len(crypto), len(equity))
        for index in range(max_len):
            if index < len(crypto):
                templates.append(crypto[index])
            if index < len(equity):
                templates.append(equity[index])
        return templates

    def _crypto_generation_templates(self) -> list[GeneratedStrategyTemplate]:
        common_risk = (
            "Research-only generated variant; not approved for paper or live.",
            "Paper/live gates, broker routing, global thresholds, and promotion policy remain unchanged.",
            "All replay commands stay inside the allowlisted strategy-variant research path.",
        )
        return [
            GeneratedStrategyTemplate(
                template_id="crypto_dip_rebound_intraday_retest_v1",
                base_strategy_id="crypto_research.dip_rebound",
                executable_profile_id="dip_rebound",
                profile_slug="intraday_retest",
                label="Crypto Research Dip Rebound Intraday Retest",
                asset_class="crypto",
                supported_timeframes=("15Min",),
                required_data_type="historical_crypto_bars",
                mutable_parameters={
                    "min_pullback_pct": (0.25, 0.30, 0.35, 0.45),
                    "max_pullback_pct": (2.8, 3.0, 3.2),
                    "min_discovery_score": (3.0, 3.2, 3.4),
                    "min_trade_count": (1, 2),
                    "holding_window_minutes": (90, 120, 180),
                },
                safe_parameter_ranges={
                    "min_pullback_pct": (0.25, 1.25),
                    "max_pullback_pct": (1.5, 4.0),
                    "min_discovery_score": (3.0, 5.0),
                    "min_trade_count": (1, 5),
                    "holding_window_minutes": (45, 360),
                },
                parameter_sets=(
                    {"min_pullback_pct": 0.25, "max_pullback_pct": 2.8, "min_discovery_score": 3.0, "min_trade_count": 1, "holding_window_minutes": 90},
                    {"min_pullback_pct": 0.25, "max_pullback_pct": 3.0, "min_discovery_score": 3.0, "min_trade_count": 1, "holding_window_minutes": 120},
                    {"min_pullback_pct": 0.30, "max_pullback_pct": 3.0, "min_discovery_score": 3.0, "min_trade_count": 1, "holding_window_minutes": 90},
                    {"min_pullback_pct": 0.35, "max_pullback_pct": 3.0, "min_discovery_score": 3.0, "min_trade_count": 1, "holding_window_minutes": 120},
                    {"min_pullback_pct": 0.45, "max_pullback_pct": 3.2, "min_discovery_score": 3.0, "min_trade_count": 1, "holding_window_minutes": 90},
                    {"min_pullback_pct": 0.25, "max_pullback_pct": 3.2, "min_discovery_score": 3.2, "min_trade_count": 2, "holding_window_minutes": 180},
                    {"min_pullback_pct": 0.30, "max_pullback_pct": 2.8, "min_discovery_score": 3.2, "min_trade_count": 1, "holding_window_minutes": 180},
                    {"min_pullback_pct": 0.35, "max_pullback_pct": 3.2, "min_discovery_score": 3.4, "min_trade_count": 1, "holding_window_minutes": 90},
                ),
                hypothesis_template=(
                    "A bounded {timeframe} dip_rebound parameter mutation can test whether liquid intraday crypto "
                    "pullbacks recover better with min_pullback_pct={min_pullback_pct}, max_pullback_pct={max_pullback_pct}, "
                    "and holding_window_minutes={holding_window_minutes}."
                ),
                entry_logic_summary=(
                    "Use the implemented dip_rebound evaluator with crypto identity/liquidity/spread gates, bounded "
                    "negative pullback, discovery score, and trade-count support."
                ),
                exit_logic_summary=(
                    "Use the existing crypto research managed replay exits with the generated holding window."
                ),
                risk_assumptions=common_risk,
                expected_failure_modes=(
                    "sample remains too thin after applying the generated pullback window",
                    "net return after costs is negative",
                    "signals concentrate in one symbol or one volatility regime",
                ),
            ),
            GeneratedStrategyTemplate(
                template_id="crypto_liquidation_wick_reclaim_native_v1",
                base_strategy_id="crypto_research.liquidation_wick_reclaim",
                executable_profile_id="liquidation_wick_reclaim",
                profile_slug="native_reclaim",
                label="Crypto Research Liquidation Wick Reclaim Native",
                asset_class="crypto",
                supported_timeframes=("15Min", "1Hour"),
                required_data_type="historical_crypto_bars",
                mutable_parameters={
                    "min_flush_pct": (0.9, 1.05, 1.20),
                    "min_body_reclaim_ratio": (0.55, 0.60, 0.66),
                    "min_close_to_high_ratio": (0.70, 0.74, 0.78),
                    "max_close_below_vwap_pct": (0.20, 0.12, 0.05),
                    "min_volume_ratio": (1.5, 1.65, 1.8),
                    "min_atr_pct": (0.35, 0.42, 0.50),
                    "holding_window_minutes": (120, 180, 240),
                },
                safe_parameter_ranges={
                    "min_flush_pct": (0.75, 2.5),
                    "min_body_reclaim_ratio": (0.50, 0.85),
                    "min_close_to_high_ratio": (0.65, 0.90),
                    "max_close_below_vwap_pct": (0.0, 0.25),
                    "min_volume_ratio": (1.25, 2.5),
                    "min_atr_pct": (0.25, 1.25),
                    "holding_window_minutes": (90, 480),
                },
                parameter_sets=(
                    {"min_flush_pct": 0.90, "min_body_reclaim_ratio": 0.55, "min_close_to_high_ratio": 0.70, "max_close_below_vwap_pct": 0.20, "min_volume_ratio": 1.50, "min_atr_pct": 0.35, "holding_window_minutes": 120},
                    {"min_flush_pct": 1.05, "min_body_reclaim_ratio": 0.60, "min_close_to_high_ratio": 0.74, "max_close_below_vwap_pct": 0.12, "min_volume_ratio": 1.65, "min_atr_pct": 0.42, "holding_window_minutes": 180},
                    {"min_flush_pct": 1.20, "min_body_reclaim_ratio": 0.66, "min_close_to_high_ratio": 0.78, "max_close_below_vwap_pct": 0.05, "min_volume_ratio": 1.80, "min_atr_pct": 0.50, "holding_window_minutes": 240},
                ),
                hypothesis_template=(
                    "A {timeframe} liquidation wick reclaim mutation can test whether flush_pct >= {min_flush_pct} "
                    "with body_reclaim_ratio >= {min_body_reclaim_ratio} produces post-flush reversal evidence."
                ),
                entry_logic_summary=(
                    "Use the implemented liquidation_wick_reclaim evaluator with flush, body-reclaim, close-to-high, "
                    "VWAP proximity, volume, ATR, crypto identity, liquidity, and spread gates."
                ),
                exit_logic_summary=(
                    "Use the existing liquidation-wick research replay exits and generated holding window."
                ),
                risk_assumptions=common_risk,
                expected_failure_modes=(
                    "too few flush-and-reclaim bars satisfy the shape gates",
                    "post-flush bounce fails after realistic spread/slippage costs",
                    "VWAP or ATR inputs are missing for part of the replay window",
                ),
            ),
            GeneratedStrategyTemplate(
                template_id="crypto_range_breakout_native_continuation_v1",
                base_strategy_id="crypto_research.range_breakout",
                executable_profile_id="range_breakout",
                profile_slug="native_continuation",
                label="Crypto Research Range Breakout Native Continuation",
                asset_class="crypto",
                supported_timeframes=("15Min", "1Hour", "1Day"),
                required_data_type="historical_crypto_bars",
                mutable_parameters={
                    "min_movement_pct": (0.12, 0.16, 0.22, 0.35),
                    "min_discovery_score": (3.0, 3.2, 3.6),
                    "min_volume_ratio": (1.25, 1.4, 1.65),
                    "min_atr_pct": (0.20, 0.25, 0.35),
                    "max_atr_pct": (2.5, 3.0),
                    "holding_window_minutes": (120, 180, 360, 720),
                },
                safe_parameter_ranges={
                    "min_movement_pct": (0.12, 0.90),
                    "min_discovery_score": (3.0, 5.0),
                    "min_volume_ratio": (1.20, 2.5),
                    "min_atr_pct": (0.12, 1.25),
                    "max_atr_pct": (1.5, 4.0),
                    "holding_window_minutes": (60, 2880),
                },
                parameter_sets=(
                    {"min_movement_pct": 0.12, "min_discovery_score": 3.0, "min_volume_ratio": 1.25, "min_atr_pct": 0.20, "max_atr_pct": 3.0, "holding_window_minutes": 120},
                    {"min_movement_pct": 0.16, "min_discovery_score": 3.0, "min_volume_ratio": 1.40, "min_atr_pct": 0.20, "max_atr_pct": 3.0, "holding_window_minutes": 180},
                    {"min_movement_pct": 0.22, "min_discovery_score": 3.2, "min_volume_ratio": 1.40, "min_atr_pct": 0.25, "max_atr_pct": 2.5, "holding_window_minutes": 360},
                    {"min_movement_pct": 0.35, "min_discovery_score": 3.6, "min_volume_ratio": 1.65, "min_atr_pct": 0.35, "max_atr_pct": 3.0, "holding_window_minutes": 720},
                ),
                hypothesis_template=(
                    "A {timeframe} range_breakout mutation can test whether movement >= {min_movement_pct} with "
                    "volume_ratio >= {min_volume_ratio} has enough continuation edge after costs."
                ),
                entry_logic_summary=(
                    "Use the implemented range_breakout evaluator with technical context, price trigger, movement, "
                    "discovery, volume ratio, ATR, crypto identity, liquidity, and spread gates."
                ),
                exit_logic_summary=(
                    "Use the existing range-breakout research replay exits with the generated holding window."
                ),
                risk_assumptions=common_risk,
                expected_failure_modes=(
                    "breakout continuation is too sparse on the selected timeframe",
                    "late entries lose edge after realistic crypto execution costs",
                    "ATR or volume filters overfit a small regime",
                ),
            ),
        ]

    def _equity_generation_templates(self) -> list[GeneratedStrategyTemplate]:
        common_risk = (
            "Research-only generated equity variant; not approved for paper or live.",
            "Paper/live gates, broker routing, global thresholds, and promotion policy remain unchanged.",
            "The candidate must pass native historical-bar preflight before any replay command is queued.",
        )
        return [
            GeneratedStrategyTemplate(
                template_id="equity_volatility_breakout_research_v1",
                base_strategy_id="momentum.volatility_breakout",
                executable_profile_id="volatility_breakout",
                profile_slug="generated_equity",
                label="Equity Volatility Breakout Generated Research",
                asset_class="equity",
                supported_timeframes=("15Min", "1Hour", "1Day"),
                required_data_type="historical_equity_bars",
                mutable_parameters={
                    "volume_surge_multiple": (1.6, 1.8, 2.0),
                    "atr_floor_pct": (0.6, 0.8, 1.0),
                    "lookback_periods": (20,),
                    "holding_window_minutes": (60, 120, 240),
                },
                safe_parameter_ranges={
                    "volume_surge_multiple": (1.4, 3.0),
                    "atr_floor_pct": (0.4, 1.5),
                    "lookback_periods": (20, 20),
                    "holding_window_minutes": (30, 1440),
                },
                parameter_sets=(
                    {"volume_surge_multiple": 1.6, "atr_floor_pct": 0.6, "lookback_periods": 20, "holding_window_minutes": 60},
                    {"volume_surge_multiple": 1.8, "atr_floor_pct": 0.8, "lookback_periods": 20, "holding_window_minutes": 120},
                    {"volume_surge_multiple": 2.0, "atr_floor_pct": 1.0, "lookback_periods": 20, "holding_window_minutes": 240},
                ),
                hypothesis_template=(
                    "A {timeframe} volatility_breakout mutation can test whether equity breakouts with "
                    "volume_surge_multiple={volume_surge_multiple} and atr_floor_pct={atr_floor_pct} have enough "
                    "post-breakout continuation after costs."
                ),
                entry_logic_summary=(
                    "Use the implemented volatility_breakout evaluator with technical-context, volume-ratio, ATR, "
                    "equity identity, liquidity, and discovery gates."
                ),
                exit_logic_summary=(
                    "Use the existing managed replay exit framework with the generated holding window."
                ),
                risk_assumptions=common_risk,
                expected_failure_modes=(
                    "native equity bars are missing for the configured timeframe or universe",
                    "breakout signals remain too sparse after volume and ATR gates",
                    "net return after realistic costs is negative",
                ),
            ),
            GeneratedStrategyTemplate(
                template_id="equity_snapback_research_v1",
                base_strategy_id="mean_reversion.snapback",
                executable_profile_id="snapback",
                profile_slug="generated_equity",
                label="Equity Snapback Generated Research",
                asset_class="equity",
                supported_timeframes=("15Min", "1Hour", "1Day"),
                required_data_type="historical_equity_bars",
                mutable_parameters={
                    "max_movement_pct": (-0.12, -0.18, -0.28),
                    "min_expected_net_move_pct": (0.0, 0.05, 0.10),
                    "min_discovery_score": (3.6, 4.0, 4.4),
                    "min_trade_count": (20, 40, 80),
                    "holding_window_minutes": (60, 120, 240),
                },
                safe_parameter_ranges={
                    "max_movement_pct": (-1.5, -0.05),
                    "min_expected_net_move_pct": (0.0, 0.5),
                    "min_discovery_score": (2.5, 6.0),
                    "min_trade_count": (1, 500),
                    "holding_window_minutes": (30, 1440),
                },
                parameter_sets=(
                    {"max_movement_pct": -0.12, "min_expected_net_move_pct": 0.0, "min_discovery_score": 3.6, "min_trade_count": 20, "holding_window_minutes": 60},
                    {"max_movement_pct": -0.18, "min_expected_net_move_pct": 0.05, "min_discovery_score": 4.0, "min_trade_count": 40, "holding_window_minutes": 120},
                    {"max_movement_pct": -0.28, "min_expected_net_move_pct": 0.10, "min_discovery_score": 4.4, "min_trade_count": 80, "holding_window_minutes": 240},
                ),
                hypothesis_template=(
                    "A {timeframe} snapback mutation can test whether equity pullbacks at max_movement_pct={max_movement_pct} "
                    "with min_expected_net_move_pct={min_expected_net_move_pct} recover enough after costs."
                ),
                entry_logic_summary=(
                    "Use the implemented snapback evaluator with down-move, discovery-score, trade-count, cost-aware "
                    "expected-move, equity identity, and liquidity gates."
                ),
                exit_logic_summary=(
                    "Use the existing snapback managed replay exits with the generated holding window."
                ),
                risk_assumptions=common_risk,
                expected_failure_modes=(
                    "pullback gates are too strict and produce zero signals",
                    "future bars are missing for the generated holding window",
                    "mean reversion fails after costs on full-history replay",
                ),
            ),
            GeneratedStrategyTemplate(
                template_id="equity_liquidity_probe_research_v1",
                base_strategy_id="liquidity_probe.steady_flow",
                executable_profile_id="steady_flow",
                profile_slug="generated_equity",
                label="Equity Liquidity Probe Generated Research",
                asset_class="equity",
                supported_timeframes=("15Min", "1Hour", "1Day"),
                required_data_type="historical_equity_bars",
                mutable_parameters={
                    "min_volume": (1000, 1500, 3000),
                    "min_trade_count": (20, 40, 80),
                    "min_discovery_score": (4.0, 4.8, 5.2),
                    "holding_window_minutes": (15, 60, 120),
                },
                safe_parameter_ranges={
                    "min_volume": (100, 50_000),
                    "min_trade_count": (1, 500),
                    "min_discovery_score": (2.5, 6.0),
                    "holding_window_minutes": (15, 1440),
                },
                parameter_sets=(
                    {"min_volume": 1000, "min_trade_count": 20, "min_discovery_score": 4.0, "holding_window_minutes": 15},
                    {"min_volume": 1500, "min_trade_count": 40, "min_discovery_score": 4.8, "holding_window_minutes": 60},
                    {"min_volume": 3000, "min_trade_count": 80, "min_discovery_score": 5.2, "holding_window_minutes": 120},
                ),
                hypothesis_template=(
                    "A {timeframe} steady_flow mutation can test whether equity liquidity-flow setups with "
                    "min_volume={min_volume}, min_trade_count={min_trade_count}, and min_discovery_score={min_discovery_score} "
                    "resolve within the generated holding window."
                ),
                entry_logic_summary=(
                    "Use the implemented steady_flow evaluator with volume, trade-count, discovery-score, equity identity, "
                    "and liquidity gates."
                ),
                exit_logic_summary=(
                    "Use the existing liquidity-probe managed replay exits with the generated holding window."
                ),
                risk_assumptions=common_risk,
                expected_failure_modes=(
                    "configured equity universe lacks native bars for this timeframe",
                    "liquidity gates filter out the full replay universe",
                    "short holding windows leave too many missing or unresolved future bars",
                ),
            ),
        ]

    def _equity_generation_template_expansion_plan(self) -> list[dict[str, Any]]:
        return [
            {
                **dict(item),
                "candidate_timeframes": list(item.get("candidate_timeframes", ()) or ()),
                "mutable_parameters": list(item.get("mutable_parameters", ()) or ()),
            }
            for item in EQUITY_GENERATED_TEMPLATE_EXPANSION_PLAN
        ]

    def _template_candidate_pool(
        self,
        *,
        planner: dict[str, Any],
        templates: list[GeneratedStrategyTemplate],
    ) -> list[dict[str, Any]]:
        by_template: list[list[dict[str, Any]]] = []
        for template in templates:
            template_pool: list[dict[str, Any]] = []
            for timeframe in template.supported_timeframes:
                try:
                    baseline = self.variant_service._resolve_profile(  # noqa: SLF001
                        base_strategy_id=template.base_strategy_id,
                        profile_id=template.executable_profile_id,
                        timeframe=timeframe,
                    )
                except Exception:
                    baseline = None
                for parameter_set in template.parameter_sets:
                    if baseline is None:
                        template_pool.append(
                            self._template_unexecutable_spec(
                                template=template,
                                timeframe=timeframe,
                                parameter_set=parameter_set,
                                failure_reason="missing_strategy_implementation:template_baseline_profile_unavailable",
                            )
                        )
                        continue
                    template_pool.append(
                        self._template_candidate_spec(
                            template=template,
                            baseline=baseline,
                            timeframe=timeframe,
                            parameter_set=parameter_set,
                            planner=planner,
                        )
                    )
            by_template.append(template_pool)
        pool: list[dict[str, Any]] = []
        max_len = max((len(items) for items in by_template), default=0)
        for index in range(max_len):
            for template_pool in by_template:
                if index < len(template_pool):
                    pool.append(template_pool[index])
        return pool

    def _template_candidate_decision(self, *, spec: dict[str, Any], decision: str, reason: str) -> dict[str, Any]:
        return {
            "candidate_id": str(spec.get("candidate_id", "") or ""),
            "candidate": self._identity_string(spec),
            "base_strategy_id": str(spec.get("base_strategy_id", "") or ""),
            "profile_id": str(spec.get("profile_id", "") or ""),
            "timeframe": str(spec.get("timeframe", "") or ""),
            "asset_class": str(spec.get("asset_class", "") or ""),
            "template_id": str(spec.get("template_id", "") or ""),
            "decision": decision,
            "reason": reason,
        }

    def _generated_spec_selection_reason(self, spec: dict[str, Any]) -> str:
        existing = self._existing_generated_definition(spec=spec)
        if not existing:
            return "new_generated_candidate_preflight_passed"
        existing_status = str(existing.get("evaluation_status", "") or "")
        if existing_status in _PENDING_GENERATED_STATUSES:
            return f"existing_generated_candidate_already_pending:{existing_status}"
        latest_existing = self._latest_strategy_variant_evaluation(spec)
        existing_coverage = self._latest_replay_coverage(latest_existing) if latest_existing else {}
        if str(existing_coverage.get("full_available_history_used", "") or "") != "yes":
            return (
                "existing_generated_candidate_requeued_for_full_history_replay:"
                f"previous_status={existing_status or 'unknown'}"
            )
        return f"existing_generated_candidate_selected:{existing_status or 'unknown'}"

    def _template_candidate_spec(
        self,
        *,
        template: GeneratedStrategyTemplate,
        baseline: Any,
        timeframe: str,
        parameter_set: dict[str, Any],
        planner: dict[str, Any],
    ) -> dict[str, Any]:
        digest = self._template_parameter_digest(
            template_id=template.template_id,
            timeframe=timeframe,
            parameter_set=parameter_set,
        )
        profile_id = f"{template.executable_profile_id}_{template.profile_slug}_{digest}"
        params = dict(getattr(baseline, "parameters", {}) or {})
        params.update(parameter_set)
        next_command = self._template_replay_command(
            base_strategy_id=template.base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        hypothesis = template.hypothesis_template.format(timeframe=timeframe, **parameter_set)
        return {
            "candidate_id": f"generated.{template.base_strategy_id}.{profile_id}.{timeframe}.v1",
            "base_strategy_id": template.base_strategy_id,
            "source_profile_id": template.executable_profile_id,
            "implemented_profile_id": template.executable_profile_id,
            "profile_id": profile_id,
            "label": f"{template.label} {digest}",
            "timeframe": timeframe,
            "asset_class": template.asset_class,
            "template_id": template.template_id,
            "parameter_set": dict(parameter_set),
            "mutable_parameters": {key: list(values) for key, values in template.mutable_parameters.items()},
            "safe_parameter_ranges": dict(template.safe_parameter_ranges),
            "required_data_type": template.required_data_type,
            "replay_command_builder": "run_strategy_variant_research",
            "executable_profile_mapping": (
                f"{template.base_strategy_id}/{profile_id}/{timeframe} -> "
                f"{template.base_strategy_id}/{template.executable_profile_id}/{timeframe}"
            ),
            "hypothesis": hypothesis,
            "signal_definition": template.entry_logic_summary,
            "entry_rules": [
                template.entry_logic_summary,
                f"Generated parameter set: {json.dumps(parameter_set, sort_keys=True)}.",
                f"Template id: {template.template_id}; implemented profile: {template.executable_profile_id}.",
            ],
            "exit_rules": [template.exit_logic_summary],
            "stop_rules": [
                f"Keep stop_loss_pct at {getattr(baseline, 'stop_loss_pct', '')} from the bounded {template.asset_class} research envelope.",
                f"Keep target_multiple at {getattr(baseline, 'target_multiple', '')} from the bounded {template.asset_class} research envelope.",
            ],
            "holding_window": (
                f"{int(params.get('holding_window_minutes', getattr(baseline, 'holding_window_minutes', 60)) or 60)} minutes"
            ),
            "parameters_to_sweep": {key: list(values) for key, values in template.mutable_parameters.items()},
            "risk_notes": list(template.risk_assumptions),
            "risk_assumptions": list(template.risk_assumptions),
            "expected_failure_modes": list(template.expected_failure_modes),
            "why_this_is_different_from_failed_candidates": (
                "Generated by executable template mutation, not a free-form profile name. "
                f"Distinct failed families considered: {self._distinct_failed_family_list(planner=planner)}."
            ),
            "expected_sample_source": (
                f"Persisted {template.asset_class} {timeframe} {template.required_data_type} with the implemented "
                f"{template.executable_profile_id} feature set and sufficient forward bars."
            ),
            "next_recommended_command": next_command,
            "command_execution_mode": "allowlisted_research_only",
            "operator_review_reason": "",
            "paper_candidate_status": "blocked",
            "paper_trading_allowed": "no",
            "allowlist_status": "allowlisted_research_only",
            "generation_decision": "template_parameter_mutation",
            "params": params,
        }

    def _template_unexecutable_spec(
        self,
        *,
        template: GeneratedStrategyTemplate,
        timeframe: str,
        parameter_set: dict[str, Any],
        failure_reason: str,
    ) -> dict[str, Any]:
        digest = self._template_parameter_digest(
            template_id=template.template_id,
            timeframe=timeframe,
            parameter_set=parameter_set,
        )
        profile_id = f"{template.executable_profile_id}_{template.profile_slug}_{digest}"
        return {
            "candidate_id": f"generated.{template.base_strategy_id}.{profile_id}.{timeframe}.v1",
            "base_strategy_id": template.base_strategy_id,
            "source_profile_id": template.executable_profile_id,
            "implemented_profile_id": template.executable_profile_id,
            "profile_id": profile_id,
            "timeframe": timeframe,
            "asset_class": template.asset_class,
            "template_id": template.template_id,
            "parameter_set": dict(parameter_set),
            "mutable_parameters": {key: list(values) for key, values in template.mutable_parameters.items()},
            "safe_parameter_ranges": dict(template.safe_parameter_ranges),
            "required_data_type": template.required_data_type,
            "replay_command_builder": "run_strategy_variant_research",
            "hypothesis": template.hypothesis_template.format(timeframe=timeframe, **parameter_set),
            "next_recommended_command": self._template_replay_command(
                base_strategy_id=template.base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            ),
            "command_execution_mode": "allowlisted_research_only",
            "paper_candidate_status": "blocked",
            "paper_trading_allowed": "no",
            "allowlist_status": "allowlisted_research_only",
            "params": dict(parameter_set),
            "preflight_failure_reason": failure_reason,
            "failure_reason": failure_reason,
            "failure_category": "missing_strategy_implementation",
        }

    def _template_replay_command(self, *, base_strategy_id: str, profile_id: str, timeframe: str) -> str:
        return (
            ".venv-mac/bin/python main.py --run-strategy-variant-research "
            f"--base-strategy {base_strategy_id} --profile-id {profile_id} --timeframe {timeframe}"
        )

    def _template_parameter_digest(
        self,
        *,
        template_id: str,
        timeframe: str,
        parameter_set: dict[str, Any],
    ) -> str:
        payload = json.dumps(
            {
                "template_id": template_id,
                "timeframe": timeframe,
                "parameter_set": parameter_set,
            },
            sort_keys=True,
            default=str,
        )
        return sha1(payload.encode("utf-8")).hexdigest()[:10]

    def _template_parameter_failure_reason(self, spec: dict[str, Any]) -> str:
        template_id = str(spec.get("template_id", "") or "")
        if not template_id:
            return ""
        parameter_set = dict(spec.get("parameter_set", {}) or {})
        if not parameter_set:
            return "invalid_parameter_set:missing_parameter_set"
        mutable = dict(spec.get("mutable_parameters", {}) or {})
        ranges = dict(spec.get("safe_parameter_ranges", {}) or {})
        for key, value in parameter_set.items():
            if key not in mutable:
                return f"invalid_parameter_set:unexpected_parameter:{key}"
            if key not in ranges:
                continue
            try:
                numeric = float(value)
                lower = float(ranges[key][0])
                upper = float(ranges[key][1])
            except Exception:
                return f"invalid_parameter_set:non_numeric_parameter:{key}"
            if numeric < lower or numeric > upper:
                return f"invalid_parameter_set:outside_safe_range:{key}:{numeric}:{lower}:{upper}"
        return ""

    def _generated_template_candidate_consumed_reason(self, *, spec: dict[str, Any]) -> str:
        existing = self._existing_generated_definition(spec=spec)
        existing_status = str(existing.get("evaluation_status", "") or "")
        if existing_status in {"needs_full_history_replay", "coverage_unproven"}:
            return ""
        if existing_status in _TERMINAL_GENERATED_STATUSES:
            latest_for_terminal = self._latest_strategy_variant_evaluation(spec)
            coverage_for_terminal = self._latest_replay_coverage(latest_for_terminal) if latest_for_terminal else {}
            if latest_for_terminal and self._latest_evaluation_is_near_miss(
                sample_size=int(latest_for_terminal.get("sample_size", 0) or 0),
                net_return_after_costs=float(latest_for_terminal.get("net_return_after_costs", 0.0) or 0.0),
                win_rate=float(latest_for_terminal.get("win_rate", 0.0) or 0.0),
                coverage=coverage_for_terminal,
            ):
                return ""
            if (
                not self._terminal_generated_definition_is_structural(existing)
                and str(coverage_for_terminal.get("full_available_history_used", "") or "") != "yes"
            ):
                return ""
            return f"existing_definition_terminal:{existing_status}"
        if existing_status in {"evaluated", "evaluated_no_samples", "runtime_blocked"}:
            latest_for_status = self._latest_strategy_variant_evaluation(spec)
            coverage_for_status = self._latest_replay_coverage(latest_for_status)
            if str(coverage_for_status.get("full_available_history_used", "") or "") != "yes":
                return ""
            if latest_for_status and self._latest_evaluation_is_near_miss(
                sample_size=int(latest_for_status.get("sample_size", 0) or 0),
                net_return_after_costs=float(latest_for_status.get("net_return_after_costs", 0.0) or 0.0),
                win_rate=float(latest_for_status.get("win_rate", 0.0) or 0.0),
                coverage=coverage_for_status,
            ):
                return ""
            return f"existing_definition_evaluated:{existing_status}"
        latest = self._latest_strategy_variant_evaluation(spec)
        if latest:
            coverage = self._latest_replay_coverage(latest)
            if str(coverage.get("full_available_history_used", "") or "") != "yes":
                return ""
            sample_size = int(latest.get("sample_size", 0) or 0)
            if sample_size > 0:
                net = float(latest.get("net_return_after_costs", 0.0) or 0.0)
                win_rate = float(latest.get("win_rate", 0.0) or 0.0)
                if self._latest_evaluation_is_near_miss(
                    sample_size=sample_size,
                    net_return_after_costs=net,
                    win_rate=win_rate,
                    coverage=coverage,
                ):
                    return ""
                return "existing_replay_result:performance_bad" if net <= 0.0 else "existing_replay_result:evaluated"
            return "existing_replay_result:zero_sample"
        return ""

    def _empty_template_generation_summary(self, *, reason: str) -> dict[str, Any]:
        templates = self._generation_templates() if hasattr(self, "variant_service") else []
        return {
            **self._template_registry_summary(templates=templates),
            "templates_available": [template.template_id for template in templates],
            "templates_available_count": len(templates),
            "templates_used": [],
            "templates_used_count": 0,
            "template_space_total": sum(len(template.parameter_sets) * len(template.supported_timeframes) for template in templates),
            "template_space_consumed": 0,
            "template_space_rejected_preflight": 0,
            "remaining_generation_capacity": 0,
            "current_generation_capacity_used": 0,
            "current_generation_capacity_remaining": 0,
            "template_space_remaining_after_historical": 0,
            "template_space_exhausted": "no",
            "exhausted_templates": [],
            "generation_failure_category_counts": {},
            "generation_skip_reason_counts": {reason: 1},
            "template_candidate_decisions": [],
        }

    def _template_generation_base_summary(
        self,
        *,
        templates: list[GeneratedStrategyTemplate],
        candidate_pool: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return {
            **self._template_registry_summary(templates=templates),
            "templates_available": [template.template_id for template in templates],
            "templates_available_count": len(templates),
            "templates_used": [],
            "templates_used_count": 0,
            "template_space_total": len(candidate_pool),
            "template_space_consumed": 0,
            "template_space_rejected_preflight": 0,
            "remaining_generation_capacity": len(candidate_pool),
            "current_generation_capacity_used": 0,
            "current_generation_capacity_remaining": len(candidate_pool),
            "template_space_remaining_after_historical": len(candidate_pool),
            "template_space_exhausted": "no",
            "exhausted_templates": [],
            "generation_failure_category_counts": {},
            "generation_skip_reason_counts": {},
            "template_candidate_decisions": [],
        }

    def _template_registry_summary(self, *, templates: list[GeneratedStrategyTemplate]) -> dict[str, Any]:
        crypto_templates = [
            template.template_id
            for template in templates
            if str(template.asset_class or "").strip().lower() == "crypto"
        ]
        equity_templates = [
            template.template_id
            for template in templates
            if str(template.asset_class or "").strip().lower() == "equity"
        ]
        return {
            "crypto_templates_available": crypto_templates,
            "crypto_templates_available_count": len(crypto_templates),
            "equity_templates_available": equity_templates,
            "equity_templates_available_count": len(equity_templates),
            "equity_generated_template_expansion_plan": self._equity_generation_template_expansion_plan(),
            "equity_generated_templates_intentional_status": (
                "crypto_only_active_generation_is_intentional_until_equity_templates_pass_preflight"
                if not equity_templates
                else "equity_templates_active"
            ),
        }

    def _exhausted_generation_templates(
        self,
        *,
        templates: list[GeneratedStrategyTemplate],
        candidate_pool: list[dict[str, Any]],
        queueable: list[dict[str, Any]],
    ) -> list[str]:
        if queueable:
            return []
        exhausted: list[str] = []
        for template in templates:
            template_candidates = [
                spec for spec in candidate_pool
                if str(spec.get("template_id", "") or "") == template.template_id
            ]
            if template_candidates and all(
                bool(self._generated_template_candidate_consumed_reason(spec=spec))
                for spec in template_candidates
            ):
                exhausted.append(template.template_id)
        return exhausted

    def _liquidation_wick_reclaim_confirmed_spec(self, *, planner: dict[str, Any]) -> dict[str, Any] | None:
        baseline = self.variant_service._resolve_profile(  # noqa: SLF001
            base_strategy_id="crypto_research.liquidation_wick_reclaim",
            profile_id="liquidation_wick_reclaim",
            timeframe="15Min",
        )
        candidate_id = "generated.crypto_research.liquidation_wick_reclaim.liquidation_wick_reclaim_confirmed.15Min.v1"
        existing = self._existing_generated_definition(
            spec={
                "candidate_id": candidate_id,
                "base_strategy_id": "crypto_research.liquidation_wick_reclaim",
                "profile_id": "liquidation_wick_reclaim_confirmed",
                "timeframe": "15Min",
            }
        )
        if existing:
            return None
        params = dict(baseline.parameters)
        params.update(
            {
                "min_flush_pct": 1.15,
                "max_flush_pct": max(float(params.get("max_flush_pct", 4.0)), 5.0),
                "min_body_reclaim_ratio": 0.62,
                "min_close_to_high_ratio": 0.78,
                "max_close_below_vwap_pct": 0.1,
                "min_volume_ratio": 1.7,
                "min_atr_pct": 0.45,
                "max_atr_pct": min(float(params.get("max_atr_pct", 4.0)), 4.5),
                "holding_window_minutes": 180,
            }
        )
        next_command = (
            ".venv-mac/bin/python main.py --run-strategy-variant-research "
            "--base-strategy crypto_research.liquidation_wick_reclaim "
            "--profile-id liquidation_wick_reclaim_confirmed --timeframe 15Min"
        )
        return {
            "candidate_id": candidate_id,
            "base_strategy_id": "crypto_research.liquidation_wick_reclaim",
            "source_profile_id": "liquidation_wick_reclaim",
            "profile_id": "liquidation_wick_reclaim_confirmed",
            "label": "Crypto Research Liquidation Wick Reclaim Confirmed",
            "timeframe": "15Min",
            "asset_class": "crypto",
            "hypothesis": (
                "Recent crypto behavior has included sharp intraday flushes that fail to continue lower and instead "
                "reclaim most of the candle body quickly. A research-only liquidation-wick reclaim profile may capture "
                "that reversal shape without retrying broad dip buying or breakout continuation."
            ),
            "signal_definition": (
                "Research-only 15Min crypto reversal profile that requires a large negative flush, strong lower-wick "
                "reclaim, a close back near the bar high, elevated volume, and a close that is no more than 0.1% below VWAP."
            ),
            "entry_rules": [
                "Require technical_context_ready and crypto identity/spread/liquidity gates to remain true.",
                "Require movement_pct <= -1.15% so the setup reflects an actual liquidation-style flush, not a shallow dip.",
                "Require the close to reclaim at least 62% of the full candle range from the bar low.",
                "Require the close to finish within the top 22% of the candle range to reject failed-continuation bars.",
                "Require volume_ratio_20 >= 1.7 and atr_pct_20 >= 0.45 to focus on genuine high-volatility shakeouts.",
                "Require the close to be at or above VWAP minus 0.1% so the bar has already reclaimed intrabar value.",
            ],
            "exit_rules": [
                "Research-only replay exits keep the existing managed target framework for crypto research variants.",
                "Use a 180 minute holding window to test whether post-flush reversals resolve within the same intraday regime.",
            ],
            "stop_rules": [
                f"Keep stop_loss_pct at {baseline.stop_loss_pct} from the bounded crypto research envelope.",
                f"Keep target_multiple at {baseline.target_multiple} from the bounded crypto research envelope.",
            ],
            "holding_window": "180 minutes",
            "parameters_to_sweep": {
                "min_flush_pct": [1.15, 1.4, 1.75],
                "min_body_reclaim_ratio": [0.62, 0.68, 0.74],
                "min_close_to_high_ratio": [0.78, 0.82, 0.86],
                "min_volume_ratio": [1.7, 1.9, 2.1],
                "max_close_below_vwap_pct": [0.1, 0.05, 0.0],
                "holding_window_minutes": [120, 180, 240],
            },
            "risk_notes": [
                "Research-only candidate. Not approved for paper or live.",
                "Paper thresholds, live settings, and promotion policy remain unchanged.",
                "No paper orders or live orders may be created from this candidate.",
            ],
            "why_this_is_different_from_failed_candidates": (
                "This is a new crypto liquidation-wick reclaim family, not a retry of snapback, liquidity probe, "
                "momentum strong/balanced, dip_rebound, crypto_pullback, or range_breakout. It looks for oversold "
                "flush-and-reclaim structure with bar-shape and VWAP confirmation, rather than broad dip buying, "
                "trend continuation, or breakout expansion. Distinct failed families considered: "
                f"{self._distinct_failed_family_list(planner=planner)}."
            ),
            "expected_sample_source": (
                "Persisted crypto 15Min historical bars with open/high/low/close, vwap, movement_pct, volume_ratio_20, "
                "atr_pct_20, technical_context_ready, and sufficient forward bars for a 180 minute holding window."
            ),
            "next_recommended_command": next_command,
            "command_execution_mode": "allowlisted_research_only",
            "operator_review_reason": "",
            "paper_candidate_status": "blocked",
            "paper_trading_allowed": "no",
            "allowlist_status": "allowlisted_research_only",
            "generation_decision": "generate_distinct_candidate",
            "params": params,
        }

    def _liquidation_wick_reclaim_hourly_retest_spec(self, *, planner: dict[str, Any]) -> dict[str, Any] | None:
        baseline = self.variant_service._resolve_profile(  # noqa: SLF001
            base_strategy_id="crypto_research.liquidation_wick_reclaim",
            profile_id="liquidation_wick_reclaim",
            timeframe="1Hour",
        )
        params = dict(baseline.parameters)
        params.update(
            {
                "min_flush_pct": 0.75,
                "max_flush_pct": max(float(params.get("max_flush_pct", 4.0)), 5.5),
                "min_body_reclaim_ratio": 0.58,
                "min_close_to_high_ratio": 0.72,
                "max_close_below_vwap_pct": 0.15,
                "min_volume_ratio": 1.45,
                "min_atr_pct": 0.28,
                "holding_window_minutes": 240,
            }
        )
        next_command = (
            ".venv-mac/bin/python main.py --run-strategy-variant-research "
            "--base-strategy crypto_research.liquidation_wick_reclaim "
            "--profile-id liquidation_wick_reclaim_hourly_retest --timeframe 1Hour"
        )
        return {
            "candidate_id": "generated.crypto_research.liquidation_wick_reclaim.liquidation_wick_reclaim_hourly_retest.1Hour.v1",
            "base_strategy_id": "crypto_research.liquidation_wick_reclaim",
            "source_profile_id": "liquidation_wick_reclaim",
            "profile_id": "liquidation_wick_reclaim_hourly_retest",
            "label": "Crypto Research Liquidation Wick Reclaim Hourly Retest",
            "timeframe": "1Hour",
            "asset_class": "crypto",
            "hypothesis": (
                "A slower hourly flush-and-reclaim profile may produce usable samples where the 15Min pattern is too sparse, "
                "while still using the implemented liquidation wick reclaim logic."
            ),
            "signal_definition": (
                "Research-only 1Hour crypto liquidation-wick reclaim profile with moderate flush, body reclaim, volume, "
                "ATR, and VWAP proximity gates mapped to the existing liquidation_wick_reclaim strategy implementation."
            ),
            "entry_rules": [
                "Require crypto identity, liquidity, spread, technical_context_ready, and bar-shape inputs.",
                "Require a negative flush of at least 0.75% with body reclaim above 58% of the bar range.",
                "Require the close to finish in the top 28% of the candle range with volume_ratio_20 >= 1.45.",
            ],
            "exit_rules": [
                "Use the existing managed target framework for crypto research variants.",
                "Use a 240 minute holding window to allow hourly reversal structure to resolve.",
            ],
            "stop_rules": [
                f"Keep stop_loss_pct at {baseline.stop_loss_pct} from the bounded crypto research envelope.",
                f"Keep target_multiple at {baseline.target_multiple} from the bounded crypto research envelope.",
            ],
            "holding_window": "240 minutes",
            "parameters_to_sweep": {
                "min_flush_pct": [0.75, 0.9, 1.1],
                "min_body_reclaim_ratio": [0.58, 0.64, 0.7],
                "min_volume_ratio": [1.45, 1.65, 1.85],
                "holding_window_minutes": [180, 240, 360],
            },
            "risk_notes": [
                "Research-only candidate. Not approved for paper or live.",
                "Paper thresholds, live settings, and promotion policy remain unchanged.",
                "No paper orders or live orders may be created from this candidate.",
            ],
            "expected_sample_source": (
                "Persisted crypto 1Hour historical bars with open/high/low/close, vwap, movement_pct, volume_ratio_20, "
                "atr_pct_20, technical_context_ready, and forward bars for a 240 minute holding window."
            ),
            "next_recommended_command": next_command,
            "command_execution_mode": "allowlisted_research_only",
            "paper_candidate_status": "blocked",
            "paper_trading_allowed": "no",
            "allowlist_status": "allowlisted_research_only",
            "generation_decision": "generate_distinct_candidate",
            "params": params,
        }

    def _dip_rebound_capitulation_retest_spec(self, *, planner: dict[str, Any]) -> dict[str, Any] | None:
        baseline = self.variant_service._resolve_profile(  # noqa: SLF001
            base_strategy_id="crypto_research.dip_rebound",
            profile_id="dip_rebound",
            timeframe="1Hour",
        )
        params = dict(baseline.parameters)
        params.update(
            {
                "min_pullback_pct": 0.55,
                "max_pullback_pct": max(float(params.get("max_pullback_pct", 2.5)), 3.5),
                "min_discovery_score": max(float(params.get("min_discovery_score", 3.0)), 3.6),
                "min_trade_count": max(int(params.get("min_trade_count", 1)), 3),
                "holding_window_minutes": 240,
            }
        )
        next_command = (
            ".venv-mac/bin/python main.py --run-strategy-variant-research "
            "--base-strategy crypto_research.dip_rebound "
            "--profile-id dip_rebound_capitulation_retest --timeframe 1Hour"
        )
        return {
            "candidate_id": "generated.crypto_research.dip_rebound.dip_rebound_capitulation_retest.1Hour.v1",
            "base_strategy_id": "crypto_research.dip_rebound",
            "source_profile_id": "dip_rebound",
            "profile_id": "dip_rebound_capitulation_retest",
            "label": "Crypto Research Dip Rebound Capitulation Retest",
            "timeframe": "1Hour",
            "asset_class": "crypto",
            "hypothesis": (
                "The failed shallow dip branches may be too permissive; a higher-conviction hourly pullback retest could "
                "isolate deeper capitulation rebounds without changing the implemented dip_rebound logic."
            ),
            "signal_definition": (
                "Research-only 1Hour dip_rebound variant requiring a deeper negative movement, stronger discovery, and "
                "higher trade-count support than the base profile."
            ),
            "entry_rules": [
                "Require crypto identity, liquidity, spread, discovery, and trade-count gates to remain true.",
                "Require a negative pullback of at least 0.55% and no more than 3.5%.",
                "Require discovery_score >= 3.6 and min_trade_count >= 3.",
            ],
            "exit_rules": [
                "Use the existing crypto research managed target framework.",
                "Use a 240 minute holding window to test slower rebound resolution.",
            ],
            "stop_rules": [
                f"Keep stop_loss_pct at {baseline.stop_loss_pct} from the bounded crypto research envelope.",
                f"Keep target_multiple at {baseline.target_multiple} from the bounded crypto research envelope.",
            ],
            "holding_window": "240 minutes",
            "parameters_to_sweep": {
                "min_pullback_pct": [0.55, 0.75, 1.0],
                "max_pullback_pct": [2.5, 3.5, 4.5],
                "min_discovery_score": [3.6, 4.0, 4.4],
                "holding_window_minutes": [180, 240, 360],
            },
            "risk_notes": [
                "Research-only candidate. Not approved for paper or live.",
                "Paper thresholds, live settings, and promotion policy remain unchanged.",
                "No paper orders or live orders may be created from this candidate.",
            ],
            "expected_sample_source": (
                "Persisted crypto 1Hour historical bars with movement_pct, discovery_score, trade_count, spread, "
                "liquidity, and sufficient forward bars for the rebound holding window."
            ),
            "next_recommended_command": next_command,
            "command_execution_mode": "allowlisted_research_only",
            "paper_candidate_status": "blocked",
            "paper_trading_allowed": "no",
            "allowlist_status": "allowlisted_research_only",
            "generation_decision": "generate_distinct_candidate",
            "params": params,
        }

    def _liquidation_wick_reclaim_4hour_reversal_spec(self) -> dict[str, Any] | None:
        baseline = self.variant_service._resolve_profile(  # noqa: SLF001
            base_strategy_id="crypto_research.liquidation_wick_reclaim",
            profile_id="liquidation_wick_reclaim",
            timeframe="4Hour",
        )
        params = dict(baseline.parameters)
        params.update(
            {
                "min_flush_pct": 1.05,
                "min_body_reclaim_ratio": 0.64,
                "min_close_to_high_ratio": 0.76,
                "max_close_below_vwap_pct": 0.12,
                "min_volume_ratio": 1.55,
                "min_atr_pct": 0.32,
                "holding_window_minutes": 720,
            }
        )
        return self._mapped_crypto_research_spec(
            baseline=baseline,
            base_strategy_id="crypto_research.liquidation_wick_reclaim",
            source_profile_id="liquidation_wick_reclaim",
            profile_id="liquidation_wick_reclaim_4hour_reversal",
            timeframe="4Hour",
            label="Crypto Research Liquidation Wick Reclaim 4Hour Reversal",
            hypothesis=(
                "Higher-timeframe liquidation wicks may avoid the noise that made faster generated reclaim ideas too thin."
            ),
            signal_definition=(
                "Research-only 4Hour liquidation_wick_reclaim variant with stronger body reclaim, VWAP proximity, "
                "volume confirmation, and a longer holding window."
            ),
            params=params,
            entry_rules=[
                "Require implemented liquidation_wick_reclaim gates, crypto liquidity, spread, and technical context.",
                "Require a 4Hour flush of at least 1.05% with close reclaiming at least 64% of the bar range.",
                "Require volume_ratio_20 >= 1.55 and close no more than 0.12% below VWAP.",
            ],
            exit_rules=[
                "Use the existing managed crypto research replay exits.",
                "Use a 720 minute holding window to test slower reversal resolution.",
            ],
            parameters_to_sweep={
                "min_flush_pct": [1.05, 1.25, 1.5],
                "min_body_reclaim_ratio": [0.64, 0.7, 0.76],
                "min_volume_ratio": [1.55, 1.8, 2.05],
                "holding_window_minutes": [480, 720, 960],
            },
        )

    def _dip_rebound_vwap_reclaim_spec(self) -> dict[str, Any] | None:
        baseline = self.variant_service._resolve_profile(  # noqa: SLF001
            base_strategy_id="crypto_research.dip_rebound",
            profile_id="dip_rebound",
            timeframe="15Min",
        )
        params = dict(baseline.parameters)
        params.update(
            {
                "min_pullback_pct": 0.45,
                "max_pullback_pct": 2.8,
                "min_discovery_score": max(float(params.get("min_discovery_score", 3.0)), 3.4),
                "min_trade_count": max(int(params.get("min_trade_count", 1)), 3),
                "max_close_below_vwap_pct": 0.05,
                "holding_window_minutes": 180,
            }
        )
        return self._mapped_crypto_research_spec(
            baseline=baseline,
            base_strategy_id="crypto_research.dip_rebound",
            source_profile_id="dip_rebound",
            profile_id="dip_rebound_vwap_reclaim",
            timeframe="15Min",
            label="Crypto Research Dip Rebound VWAP Reclaim",
            hypothesis=(
                "Dip rebound setups may need immediate VWAP reclaim to separate liquid reversals from weak falling-knife dips."
            ),
            signal_definition=(
                "Research-only 15Min dip_rebound variant requiring stronger discovery, trade-count support, and near-VWAP reclaim."
            ),
            params=params,
            entry_rules=[
                "Require implemented dip_rebound crypto liquidity, spread, discovery, and trade-count gates.",
                "Require a 0.45% to 2.8% pullback with discovery_score >= 3.4 and min_trade_count >= 3.",
                "Require close no more than 0.05% below VWAP when VWAP data is available.",
            ],
            exit_rules=[
                "Use existing crypto research managed target replay exits.",
                "Use a 180 minute holding window to test same-session rebound behavior.",
            ],
            parameters_to_sweep={
                "min_pullback_pct": [0.45, 0.6, 0.8],
                "min_discovery_score": [3.4, 3.8, 4.2],
                "max_close_below_vwap_pct": [0.05, 0.0, -0.05],
                "holding_window_minutes": [120, 180, 240],
            },
        )

    def _dip_rebound_intraday_liquidity_retest_spec(self) -> dict[str, Any] | None:
        baseline = self.variant_service._resolve_profile(  # noqa: SLF001
            base_strategy_id="crypto_research.dip_rebound",
            profile_id="dip_rebound",
            timeframe="15Min",
        )
        params = dict(baseline.parameters)
        params.update(
            {
                "min_pullback_pct": 0.35,
                "max_pullback_pct": min(float(params.get("max_pullback_pct", 2.5)), 2.8),
                "min_discovery_score": float(params.get("min_discovery_score", 3.0) or 3.0),
                "min_trade_count": int(params.get("min_trade_count", 1) or 1),
                "holding_window_minutes": 120,
            }
        )
        return self._mapped_crypto_research_spec(
            baseline=baseline,
            base_strategy_id="crypto_research.dip_rebound",
            source_profile_id="dip_rebound",
            profile_id="dip_rebound_intraday_liquidity_retest",
            timeframe="15Min",
            label="Crypto Research Dip Rebound Intraday Liquidity Retest",
            hypothesis=(
                "The VWAP-reclaim dip idea produced a real but thin negative replay sample; this research-only follow-up "
                "keeps the implemented dip_rebound logic on native 15Min crypto bars and tests whether a slightly deeper "
                "intraday pullback with the existing liquidity/discovery gates can produce a broader replay sample."
            ),
            signal_definition=(
                "Research-only 15Min dip_rebound variant mapped to the implemented dip_rebound evaluator, requiring a "
                "0.35% to 2.8% negative move while keeping existing crypto liquidity, spread, discovery, and trade-count gates."
            ),
            params=params,
            entry_rules=[
                "Require implemented dip_rebound crypto identity, liquidity, spread, discovery, and trade-count gates.",
                "Require a 0.35% to 2.8% intraday pullback on native 15Min crypto bars.",
                "Do not add a VWAP requirement so the replay can execute on the currently persisted feature set.",
            ],
            exit_rules=[
                "Use existing crypto research managed target replay exits.",
                "Use a 120 minute holding window to test whether quicker intraday retests resolve better than the failed longer hold.",
            ],
            parameters_to_sweep={
                "min_pullback_pct": [0.35, 0.45, 0.6],
                "holding_window_minutes": [90, 120, 180],
            },
        )

    def _dip_rebound_4hour_capitulation_spec(self) -> dict[str, Any] | None:
        baseline = self.variant_service._resolve_profile(  # noqa: SLF001
            base_strategy_id="crypto_research.dip_rebound",
            profile_id="dip_rebound",
            timeframe="4Hour",
        )
        params = dict(baseline.parameters)
        params.update(
            {
                "min_pullback_pct": 1.1,
                "max_pullback_pct": 5.0,
                "min_discovery_score": max(float(params.get("min_discovery_score", 3.0)), 3.8),
                "min_trade_count": max(int(params.get("min_trade_count", 1)), 4),
                "holding_window_minutes": 720,
            }
        )
        return self._mapped_crypto_research_spec(
            baseline=baseline,
            base_strategy_id="crypto_research.dip_rebound",
            source_profile_id="dip_rebound",
            profile_id="dip_rebound_4hour_capitulation",
            timeframe="4Hour",
            label="Crypto Research Dip Rebound 4Hour Capitulation",
            hypothesis=(
                "Higher-timeframe capitulation rebounds may provide cleaner samples than shallow intraday dip_rebound branches."
            ),
            signal_definition=(
                "Research-only 4Hour dip_rebound variant with deeper pullback, stronger discovery, and longer holding window."
            ),
            params=params,
            entry_rules=[
                "Require implemented dip_rebound crypto liquidity, spread, discovery, and trade-count gates.",
                "Require a deeper 4Hour pullback of 1.1% to 5.0%.",
                "Require discovery_score >= 3.8 and min_trade_count >= 4.",
            ],
            exit_rules=[
                "Use existing crypto research managed target replay exits.",
                "Use a 720 minute holding window to test slower capitulation recovery.",
            ],
            parameters_to_sweep={
                "min_pullback_pct": [1.1, 1.4, 1.8],
                "max_pullback_pct": [4.0, 5.0, 6.0],
                "min_discovery_score": [3.8, 4.2, 4.6],
                "holding_window_minutes": [480, 720, 960],
            },
        )

    def _mapped_crypto_research_spec(
        self,
        *,
        baseline: Any,
        base_strategy_id: str,
        source_profile_id: str,
        profile_id: str,
        timeframe: str,
        label: str,
        hypothesis: str,
        signal_definition: str,
        params: dict[str, Any],
        entry_rules: list[str],
        exit_rules: list[str],
        parameters_to_sweep: dict[str, list[Any]],
    ) -> dict[str, Any]:
        next_command = (
            ".venv-mac/bin/python main.py --run-strategy-variant-research "
            f"--base-strategy {base_strategy_id} --profile-id {profile_id} --timeframe {timeframe}"
        )
        return {
            "candidate_id": f"generated.{base_strategy_id}.{profile_id}.{timeframe}.v1",
            "base_strategy_id": base_strategy_id,
            "source_profile_id": source_profile_id,
            "profile_id": profile_id,
            "label": label,
            "timeframe": timeframe,
            "asset_class": "crypto",
            "hypothesis": hypothesis,
            "signal_definition": signal_definition,
            "entry_rules": entry_rules,
            "exit_rules": exit_rules,
            "stop_rules": [
                f"Keep stop_loss_pct at {baseline.stop_loss_pct} from the bounded crypto research envelope.",
                f"Keep target_multiple at {baseline.target_multiple} from the bounded crypto research envelope.",
            ],
            "holding_window": f"{int(params.get('holding_window_minutes', baseline.holding_window_minutes) or baseline.holding_window_minutes)} minutes",
            "parameters_to_sweep": parameters_to_sweep,
            "risk_notes": [
                "Research-only candidate. Not approved for paper or live.",
                "Paper thresholds, live settings, and promotion policy remain unchanged.",
                "No paper orders or live orders may be created from this candidate.",
            ],
            "expected_sample_source": (
                f"Persisted crypto {timeframe} historical bars with the implemented {source_profile_id} feature set and "
                "sufficient forward bars for the generated holding window."
            ),
            "next_recommended_command": next_command,
            "command_execution_mode": "allowlisted_research_only",
            "operator_review_reason": "",
            "paper_candidate_status": "blocked",
            "paper_trading_allowed": "no",
            "allowlist_status": "allowlisted_research_only",
            "generation_decision": "generate_distinct_candidate",
            "params": params,
        }

    def _failed_generated_candidates(self, *, planner: dict[str, Any]) -> dict[tuple[str, str, str], dict[str, str]]:
        exhausted: dict[tuple[str, str, str], dict[str, str]] = {}
        for item in list(planner.get("ranked_strategies", []) or []):
            metadata = dict(item.get("generated_candidate_metadata") or {})
            if not metadata:
                continue
            status = str(item.get("research_status", "") or "")
            if status not in _FAILED_GENERATED_STATUSES:
                continue
            identity = (
                str(item.get("base_strategy_id", "") or ""),
                str(item.get("profile_id", "") or ""),
                str(item.get("timeframe", "") or ""),
            )
            exhausted[identity] = {
                "candidate": self._identity_string(item),
                "reason": str(
                    (dict(item.get("generated_candidate_zero_sample_outcome") or {}).get("reason", ""))
                    or status
                ),
            }
        return exhausted

    def _range_breakout_compression_release_spec(
        self,
        *,
        baseline: Any,
        exhausted: dict[tuple[str, str, str], dict[str, str]],
    ) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
        identity = (
            "crypto_research.range_breakout",
            "range_breakout_compression_release",
            "1Hour",
        )
        if identity in exhausted:
            return None, exhausted[identity]
        params = dict(baseline.parameters)
        params.update(
            {
                "min_movement_pct": 0.16,
                "min_discovery_score": max(2.8, float(params.get("min_discovery_score", 3.0))),
                "min_volume_ratio": 1.35,
                "min_atr_pct": 0.14,
                "max_atr_pct": min(1.8, float(params.get("max_atr_pct", 3.0))),
                "holding_window_minutes": max(180, int(baseline.holding_window_minutes)),
            }
        )
        next_command = (
            ".venv-mac/bin/python main.py --run-strategy-variant-research "
            "--base-strategy crypto_research.range_breakout "
            "--profile-id range_breakout_compression_release --timeframe 1Hour"
        )
        return {
            "candidate_id": "generated.crypto_research.range_breakout.range_breakout_compression_release.1Hour.v1",
            "base_strategy_id": "crypto_research.range_breakout",
            "source_profile_id": "range_breakout",
            "profile_id": "range_breakout_compression_release",
            "label": "Crypto Research Range Breakout Compression Release",
            "timeframe": "1Hour",
            "asset_class": "crypto",
            "hypothesis": (
                "The failed 15Min widened-breakout profile suggests intraday history is too thin for broad signal "
                "relaxation, so the next safe test is a slower 1Hour breakout that requires tighter pre-breakout "
                "compression and stronger participation before release."
            ),
            "signal_definition": (
                "Research-only 1Hour breakout profile that still requires technical_context_ready and price_trigger_20, "
                "but shifts from a permissive wide-signal gate to a compression-release gate with stronger volume, "
                "higher directional movement, and a lower ATR floor tuned for hourly bars."
            ),
            "entry_rules": [
                "Require technical_context_ready and price_trigger_20 to remain true.",
                "Shift timeframe to 1Hour because the failed 15Min candidate exhausted available history without producing samples.",
                "Raise min_movement_pct to 0.16 so only clearer breakouts enter the replay set.",
                "Raise min_volume_ratio to 1.35 to require stronger participation than the failed wide-signal profile.",
                "Lower min_atr_pct to 0.14 on 1Hour bars so compressed setups can still qualify before full expansion.",
            ],
            "exit_rules": [
                "Research-only replay exits continue to use the existing range breakout managed target logic.",
                "Extend holding window to 180 minutes to match slower post-breakout continuation on 1Hour bars.",
            ],
            "stop_rules": [
                f"Keep stop_loss_pct at {baseline.stop_loss_pct} from the existing crypto research envelope.",
                f"Keep target_multiple at {baseline.target_multiple} from the existing crypto research envelope.",
            ],
            "holding_window": "180 minutes",
            "parameters_to_sweep": {
                "min_movement_pct": [0.16, 0.20, 0.24],
                "min_volume_ratio": [1.35, 1.5, 1.65],
                "min_atr_pct": [0.14, 0.18, 0.22],
                "holding_window_minutes": [180, 240, 360],
            },
            "risk_notes": [
                "Research-only candidate. Not approved for paper or live.",
                "Paper thresholds, live settings, and promotion policy remain unchanged.",
                "Crypto identity, spread, trade-count, and discovery gates stay in force.",
            ],
            "why_this_is_different_from_failed_candidates": (
                "This excludes the failed generated candidate crypto_research.range_breakout/range_breakout_wide_signal/15Min "
                "and avoids regenerating unchanged versions of either failed generated profile "
                "crypto_research.range_breakout/range_breakout_wide_signal/15Min or "
                "crypto_research.range_breakout/range_breakout_compression_release/1Hour unless newer evidence exists. "
                "It also avoids the previously failed snapback 1Hour concentration-fragile branch, snapback 15Min no-progress "
                "branch, liquidity_probe 15Min negative branch, momentum strong/balanced negative branches, and dip_rebound "
                "15Min weak post-precompute branch by staying in a distinct crypto range_breakout family/profile with a "
                "timeframe-shifted compression-release hypothesis."
            ),
            "expected_sample_source": (
                "Persisted crypto 1Hour historical bars with technical_context_ready, price_trigger_20, "
                "volume_ratio_20, atr_pct_20, and sufficient post-trigger holding-window coverage."
            ),
            "next_recommended_command": next_command,
            "command_execution_mode": "allowlisted_research_only",
            "operator_review_reason": "",
            "paper_candidate_status": "blocked",
            "paper_trading_allowed": "no",
            "allowlist_status": "allowlisted_research_only",
            "generation_decision": "generate_distinct_candidate",
            "params": params,
        }, None

    def _range_breakout_trend_reclaim_spec(
        self,
        *,
        baseline: Any,
        exhausted: dict[tuple[str, str, str], dict[str, str]],
    ) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
        identity = (
            "crypto_research.range_breakout",
            "range_breakout_trend_reclaim",
            "4Hour",
        )
        if identity in exhausted:
            return None, exhausted[identity]
        params = dict(baseline.parameters)
        params.update(
            {
                "min_movement_pct": 0.28,
                "min_discovery_score": max(3.0, float(params.get("min_discovery_score", 3.0))),
                "min_volume_ratio": 1.45,
                "min_atr_pct": 0.18,
                "max_atr_pct": min(2.2, float(params.get("max_atr_pct", 3.0))),
                "holding_window_minutes": max(360, int(baseline.holding_window_minutes)),
            }
        )
        next_command = (
            ".venv-mac/bin/python main.py --run-strategy-variant-research "
            "--base-strategy crypto_research.range_breakout "
            "--profile-id range_breakout_trend_reclaim --timeframe 4Hour"
        )
        return {
            "candidate_id": "generated.crypto_research.range_breakout.range_breakout_trend_reclaim.4Hour.v1",
            "base_strategy_id": "crypto_research.range_breakout",
            "source_profile_id": "range_breakout",
            "profile_id": "range_breakout_trend_reclaim",
            "label": "Crypto Research Range Breakout Trend Reclaim",
            "timeframe": "4Hour",
            "asset_class": "crypto",
            "hypothesis": (
                "If both faster generated breakout candidates failed with zero usable samples, the next bounded test "
                "should shift to higher-timeframe reclaim behavior where breakouts are confirmed by sustained trend re-entry."
            ),
            "signal_definition": (
                "Research-only 4Hour breakout reclaim profile that keeps the existing breakout envelope but requires "
                "stronger movement, stronger volume confirmation, and a longer holding window aligned to higher-timeframe continuation."
            ),
            "entry_rules": [
                "Require technical_context_ready and price_trigger_20 to remain true.",
                "Shift timeframe to 4Hour to test whether higher-timeframe reclaim structures produce bounded usable samples.",
                "Raise min_movement_pct to 0.28 so only stronger reclaim moves enter the replay set.",
                "Raise min_volume_ratio to 1.45 to require stronger participation than lower-timeframe generated candidates.",
            ],
            "exit_rules": [
                "Research-only replay exits continue to use the existing range breakout managed target logic.",
                "Extend holding window to 360 minutes to fit slower continuation on 4Hour bars.",
            ],
            "stop_rules": [
                f"Keep stop_loss_pct at {baseline.stop_loss_pct} from the existing crypto research envelope.",
                f"Keep target_multiple at {baseline.target_multiple} from the existing crypto research envelope.",
            ],
            "holding_window": "360 minutes",
            "parameters_to_sweep": {
                "min_movement_pct": [0.28, 0.32, 0.36],
                "min_volume_ratio": [1.45, 1.6, 1.75],
                "min_atr_pct": [0.18, 0.22, 0.26],
                "holding_window_minutes": [360, 480, 720],
            },
            "risk_notes": [
                "Research-only candidate. Not approved for paper or live.",
                "Paper thresholds, live settings, and promotion policy remain unchanged.",
                "Crypto identity, spread, trade-count, and discovery gates stay in force.",
            ],
            "why_this_is_different_from_failed_candidates": (
                "This candidate is distinct from the failed generated wide-signal and compression-release breakout profiles "
                "because it shifts both the timeframe and the signal shape to a slower reclaim hypothesis."
            ),
            "expected_sample_source": (
                "Persisted crypto 4Hour historical bars with technical_context_ready, price_trigger_20, "
                "volume_ratio_20, atr_pct_20, and sufficient post-trigger holding-window coverage."
            ),
            "next_recommended_command": next_command,
            "command_execution_mode": "allowlisted_research_only",
            "operator_review_reason": "",
            "paper_candidate_status": "blocked",
            "paper_trading_allowed": "no",
            "allowlist_status": "allowlisted_research_only",
            "generation_decision": "generate_distinct_candidate",
            "params": params,
        }, None

    def _range_breakout_volume_continuation_spec(
        self,
        *,
        baseline: Any,
        exhausted: dict[tuple[str, str, str], dict[str, str]],
    ) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
        identity = (
            "crypto_research.range_breakout",
            "range_breakout_volume_continuation",
            "1Day",
        )
        if identity in exhausted:
            return None, exhausted[identity]
        params = dict(baseline.parameters)
        params.update(
            {
                "min_movement_pct": 0.35,
                "min_discovery_score": max(3.4, float(params.get("min_discovery_score", 3.0))),
                "min_volume_ratio": 1.6,
                "min_atr_pct": 0.25,
                "max_atr_pct": min(2.8, float(params.get("max_atr_pct", 3.0))),
                "holding_window_minutes": max(720, int(baseline.holding_window_minutes)),
            }
        )
        next_command = (
            ".venv-mac/bin/python main.py --run-strategy-variant-research "
            "--base-strategy crypto_research.range_breakout "
            "--profile-id range_breakout_volume_continuation --timeframe 1Day"
        )
        return {
            "candidate_id": "generated.crypto_research.range_breakout.range_breakout_volume_continuation.1Day.v1",
            "base_strategy_id": "crypto_research.range_breakout",
            "source_profile_id": "range_breakout",
            "profile_id": "range_breakout_volume_continuation",
            "label": "Crypto Research Range Breakout Volume Continuation",
            "timeframe": "1Day",
            "asset_class": "crypto",
            "hypothesis": (
                "If intraday breakout variants are too sparse or noisy, daily range expansion with stronger volume "
                "confirmation may provide a more durable continuation research sample."
            ),
            "signal_definition": (
                "Research-only 1Day range_breakout variant using the implemented range_breakout logic with higher "
                "movement, discovery, volume ratio, and a longer holding window."
            ),
            "entry_rules": [
                "Require technical_context_ready and price_trigger_20 to remain true.",
                "Require movement_pct >= 0.35, discovery_score >= 3.4, and volume_ratio_20 >= 1.6.",
                "Keep ATR bounded so the candidate avoids extreme late continuation entries.",
            ],
            "exit_rules": [
                "Use existing range breakout managed target logic.",
                "Use a 720 minute research-only holding window aligned to 1Day bars.",
            ],
            "stop_rules": [
                f"Keep stop_loss_pct at {baseline.stop_loss_pct} from the existing crypto research envelope.",
                f"Keep target_multiple at {baseline.target_multiple} from the existing crypto research envelope.",
            ],
            "holding_window": "720 minutes",
            "parameters_to_sweep": {
                "min_movement_pct": [0.35, 0.45, 0.6],
                "min_volume_ratio": [1.6, 1.9, 2.2],
                "min_atr_pct": [0.25, 0.35, 0.45],
                "holding_window_minutes": [720, 1440, 2160],
            },
            "risk_notes": [
                "Research-only candidate. Not approved for paper or live.",
                "Paper thresholds, live settings, and promotion policy remain unchanged.",
                "Crypto identity, spread, trade-count, and discovery gates stay in force.",
            ],
            "expected_sample_source": (
                "Persisted crypto 1Day historical bars with technical_context_ready, price_trigger_20, "
                "volume_ratio_20, atr_pct_20, and sufficient post-trigger holding-window coverage."
            ),
            "next_recommended_command": next_command,
            "command_execution_mode": "allowlisted_research_only",
            "operator_review_reason": "",
            "paper_candidate_status": "blocked",
            "paper_trading_allowed": "no",
            "allowlist_status": "allowlisted_research_only",
            "generation_decision": "generate_distinct_candidate",
            "params": params,
        }, None

    def _range_breakout_atr_expansion_spec(
        self,
        *,
        baseline: Any,
        exhausted: dict[tuple[str, str, str], dict[str, str]],
    ) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
        identity = (
            "crypto_research.range_breakout",
            "range_breakout_atr_expansion",
            "4Hour",
        )
        if identity in exhausted:
            return None, exhausted[identity]
        params = dict(baseline.parameters)
        params.update(
            {
                "min_movement_pct": 0.32,
                "min_discovery_score": max(3.2, float(params.get("min_discovery_score", 3.0))),
                "min_volume_ratio": 1.5,
                "min_atr_pct": 0.3,
                "max_atr_pct": min(2.6, float(params.get("max_atr_pct", 3.0))),
                "holding_window_minutes": max(720, int(baseline.holding_window_minutes)),
            }
        )
        return self._mapped_crypto_research_spec(
            baseline=baseline,
            base_strategy_id="crypto_research.range_breakout",
            source_profile_id="range_breakout",
            profile_id="range_breakout_atr_expansion",
            timeframe="4Hour",
            label="Crypto Research Range Breakout ATR Expansion",
            hypothesis=(
                "Breakouts that occur with fresh ATR expansion on 4Hour bars may be more executable than thin intraday triggers."
            ),
            signal_definition=(
                "Research-only 4Hour range_breakout variant requiring price trigger, higher ATR expansion, and volume confirmation."
            ),
            params=params,
            entry_rules=[
                "Require implemented range_breakout technical_context_ready and price_trigger_20 gates.",
                "Require movement_pct >= 0.32 and atr_pct_20 >= 0.30.",
                "Require volume_ratio_20 >= 1.5 so expansion has participation.",
            ],
            exit_rules=[
                "Use existing range breakout managed replay exits.",
                "Use a 720 minute holding window to test 4Hour continuation.",
            ],
            parameters_to_sweep={
                "min_movement_pct": [0.32, 0.4, 0.5],
                "min_atr_pct": [0.3, 0.4, 0.5],
                "min_volume_ratio": [1.5, 1.75, 2.0],
                "holding_window_minutes": [480, 720, 960],
            },
        ), None

    def _range_breakout_pullback_continuation_spec(
        self,
        *,
        baseline: Any,
        exhausted: dict[tuple[str, str, str], dict[str, str]],
    ) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
        identity = (
            "crypto_research.range_breakout",
            "range_breakout_pullback_continuation",
            "1Hour",
        )
        if identity in exhausted:
            return None, exhausted[identity]
        params = dict(baseline.parameters)
        params.update(
            {
                "min_movement_pct": 0.18,
                "min_discovery_score": max(3.1, float(params.get("min_discovery_score", 3.0))),
                "min_volume_ratio": 1.4,
                "min_atr_pct": 0.16,
                "max_atr_pct": min(2.0, float(params.get("max_atr_pct", 3.0))),
                "holding_window_minutes": max(240, int(baseline.holding_window_minutes)),
            }
        )
        return self._mapped_crypto_research_spec(
            baseline=baseline,
            base_strategy_id="crypto_research.range_breakout",
            source_profile_id="range_breakout",
            profile_id="range_breakout_pullback_continuation",
            timeframe="1Hour",
            label="Crypto Research Range Breakout Pullback Continuation",
            hypothesis=(
                "A one-hour breakout that holds after a shallow pullback may produce more durable continuation samples than immediate chase entries."
            ),
            signal_definition=(
                "Research-only 1Hour range_breakout variant with moderate movement, volume confirmation, and longer post-trigger hold."
            ),
            params=params,
            entry_rules=[
                "Require implemented range_breakout technical_context_ready and price_trigger_20 gates.",
                "Require movement_pct >= 0.18 with discovery_score >= 3.1.",
                "Require volume_ratio_20 >= 1.4 and bounded ATR to avoid late exhaustion moves.",
            ],
            exit_rules=[
                "Use existing range breakout managed replay exits.",
                "Use a 240 minute holding window for post-breakout continuation.",
            ],
            parameters_to_sweep={
                "min_movement_pct": [0.18, 0.24, 0.3],
                "min_volume_ratio": [1.4, 1.6, 1.8],
                "min_atr_pct": [0.16, 0.22, 0.28],
                "holding_window_minutes": [180, 240, 360],
            },
        ), None

    def _range_breakout_daily_close_followthrough_spec(
        self,
        *,
        baseline: Any,
        exhausted: dict[tuple[str, str, str], dict[str, str]],
    ) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
        identity = (
            "crypto_research.range_breakout",
            "range_breakout_daily_close_followthrough",
            "1Day",
        )
        if identity in exhausted:
            return None, exhausted[identity]
        params = dict(baseline.parameters)
        params.update(
            {
                "min_movement_pct": 0.5,
                "min_discovery_score": max(3.6, float(params.get("min_discovery_score", 3.0))),
                "min_volume_ratio": 1.75,
                "min_atr_pct": 0.3,
                "max_atr_pct": min(3.0, float(params.get("max_atr_pct", 3.0))),
                "holding_window_minutes": max(1440, int(baseline.holding_window_minutes)),
            }
        )
        return self._mapped_crypto_research_spec(
            baseline=baseline,
            base_strategy_id="crypto_research.range_breakout",
            source_profile_id="range_breakout",
            profile_id="range_breakout_daily_close_followthrough",
            timeframe="1Day",
            label="Crypto Research Range Breakout Daily Close Followthrough",
            hypothesis=(
                "Daily closes through a range with strong participation may create cleaner crypto continuation evidence than lower-timeframe noise."
            ),
            signal_definition=(
                "Research-only 1Day range_breakout variant requiring stronger movement, discovery, volume, and a multi-day holding window."
            ),
            params=params,
            entry_rules=[
                "Require implemented range_breakout technical_context_ready and price_trigger_20 gates.",
                "Require movement_pct >= 0.50 and discovery_score >= 3.6 on 1Day bars.",
                "Require volume_ratio_20 >= 1.75 with ATR bounded inside the crypto research envelope.",
            ],
            exit_rules=[
                "Use existing range breakout managed replay exits.",
                "Use a 1440 minute holding window for daily followthrough research.",
            ],
            parameters_to_sweep={
                "min_movement_pct": [0.5, 0.7, 0.9],
                "min_discovery_score": [3.6, 4.0, 4.4],
                "min_volume_ratio": [1.75, 2.0, 2.25],
                "holding_window_minutes": [1440, 2160, 2880],
            },
        ), None

    def _no_safe_generated_candidate_spec(self, *, exclusions: list[dict[str, str]]) -> dict[str, Any]:
        last = exclusions[-1] if exclusions else {"candidate": "", "reason": ""}
        return {
            "candidate_id": "",
            "base_strategy_id": "",
            "source_profile_id": "",
            "profile_id": "",
            "timeframe": "",
            "hypothesis": "",
            "signal_definition": "",
            "parameters_to_sweep": {},
            "why_this_is_different_from_failed_candidates": (
                "All currently known generated range breakout candidates are already terminally failed without newer evidence."
            ),
            "expected_sample_source": "",
            "next_recommended_command": DEFAULT_RESEARCH_EXPANSION_COMMAND,
            "command_execution_mode": "allowlisted_research_only",
            "operator_review_reason": "wait_for_new_market_data",
            "paper_candidate_status": "blocked",
            "paper_trading_allowed": "no",
            "allowlist_status": "allowlisted_research_only",
            "generation_decision": "wait_for_new_market_data",
            "params": {},
            "excluded_candidate": str(last.get("candidate", "") or ""),
            "exclusion_reason": str(last.get("reason", "") or ""),
        }

    def _preflight_generated_spec(self, *, spec: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        candidate = self._with_queued_idea_card(spec=spec, created_at=datetime.now().astimezone())
        diagnostics = self._preflight_diagnostics_template(candidate)
        existing = self._existing_generated_definition(spec=candidate)
        existing_evaluation_rejection = self._existing_replay_evidence_rejection(spec=candidate, diagnostics=diagnostics)
        if existing_evaluation_rejection:
            if self._is_near_miss_generated_spec(existing_evaluation_rejection):
                return existing_evaluation_rejection, None
            return {}, existing_evaluation_rejection
        existing_status = str(existing.get("evaluation_status", "") or "")
        if existing_status in _TERMINAL_GENERATED_STATUSES:
            latest_existing = self._latest_strategy_variant_evaluation(candidate)
            existing_coverage = self._latest_replay_coverage(latest_existing) if latest_existing else {}
            if (
                not self._terminal_generated_definition_is_structural(existing)
                and str(existing_coverage.get("full_available_history_used", "") or "") != "yes"
            ):
                existing_status = ""
            else:
                return {}, self._preflight_rejection(
                    spec=candidate,
                    failure_category="other_exact_reason",
                    failure_reason=f"candidate_already_terminal:{existing_status}",
                    diagnostics={**diagnostics, "candidate_can_be_picked_up_by_planner": "no"},
                )
        asset_class = str(candidate.get("asset_class", "") or "").strip().lower()
        if asset_class not in _SUPPORTED_GENERATED_ASSET_CLASSES:
            return {}, self._preflight_rejection(
                spec=candidate,
                failure_category="unsupported_asset_class",
                failure_reason=f"unsupported_asset_class:{asset_class or 'missing'}",
                diagnostics={**diagnostics, "asset_class_supported": "no"},
            )
        parameter_failure = self._template_parameter_failure_reason(candidate)
        if parameter_failure:
            return {}, self._preflight_rejection(
                spec=candidate,
                failure_category="invalid_parameter_set",
                failure_reason=parameter_failure,
                diagnostics={**diagnostics, "parameter_set_valid": "no"},
            )
        timeframe = str(candidate.get("timeframe", "") or "").strip()
        if not self._supported_timeframe(timeframe):
            return {}, self._preflight_rejection(
                spec=candidate,
                failure_category="unsupported_timeframe",
                failure_reason=f"unsupported_timeframe:{timeframe or 'missing'}",
                diagnostics={**diagnostics, "timeframe_supported_by_replay_engine": "no"},
            )
        source_profile_id = str(candidate.get("source_profile_id", "") or candidate.get("profile_id", "") or "")
        if not self._profile_maps_to_executable_logic(candidate):
            return {}, self._preflight_rejection(
                spec=candidate,
                failure_category="planner_cannot_map_generated_profile",
                failure_reason=(
                    "planner_cannot_map_generated_profile:"
                    f"{candidate.get('base_strategy_id', '')}/{candidate.get('profile_id', '')}"
                ),
                diagnostics={**diagnostics, "profile_maps_to_executable_logic": "no"},
            )
        try:
            self.variant_service._resolve_profile(  # noqa: SLF001
                base_strategy_id=str(candidate.get("base_strategy_id", "") or ""),
                profile_id=source_profile_id,
                timeframe=timeframe,
            )
        except Exception as exc:
            return {}, self._preflight_rejection(
                spec=candidate,
                failure_category="missing_strategy_implementation",
                failure_reason=f"missing_strategy_implementation:{type(exc).__name__}:{exc}",
                diagnostics={
                    **diagnostics,
                    "strategy_logic_implemented": "no",
                    "profile_maps_to_executable_logic": "no",
                },
            )
        command_reason = self._preflight_command_failure_reason(candidate)
        if command_reason:
            return {}, self._preflight_rejection(
                spec=candidate,
                failure_category="replay_command_failed",
                failure_reason=command_reason,
                diagnostics={**diagnostics, "replay_command_created": "no"},
            )
        diagnostics.update(
            {
                "asset_class_supported": "yes",
                "parameter_set_valid": "yes",
                "strategy_logic_implemented": "yes",
                "profile_maps_to_executable_logic": "yes",
                "timeframe_supported_by_replay_engine": "yes",
                "replay_command_created": "yes",
            }
        )
        data_diagnostics = self._preflight_data_diagnostics(candidate)
        diagnostics.update(data_diagnostics)
        if str(data_diagnostics.get("can_execute_research_replay", "") or "") == "no":
            return {}, self._preflight_rejection(
                spec=candidate,
                failure_category=str(data_diagnostics.get("failure_category", "") or "missing_data"),
                failure_reason=str(data_diagnostics.get("failure_reason", "") or "missing_data:no_replay_bars_available"),
                diagnostics=diagnostics,
            )
        candidate["preflight_status"] = "passed"
        candidate["preflight_data_status"] = str(data_diagnostics.get("preflight_data_status", "") or "historical_data_available")
        candidate["preflight_diagnostics"] = diagnostics
        self._apply_preflight_diagnostics(candidate, diagnostics=diagnostics)
        candidate["can_be_picked_up_by_planner"] = "yes"
        candidate["failure_reason"] = ""
        candidate["failure_category"] = ""
        return candidate, None

    def _preflight_rejection(
        self,
        *,
        spec: dict[str, Any],
        failure_category: str,
        failure_reason: str,
        diagnostics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        rejected = dict(spec)
        rejected["preflight_status"] = "failed"
        rejected["status"] = "rejected_generated_idea"
        rejected["lifecycle_status"] = "unexecutable"
        rejected["failure_category"] = failure_category
        rejected["failure_reason"] = failure_reason
        rejected["preflight_failure_reason"] = failure_reason
        rejected["paper_candidate_status"] = "blocked"
        rejected["paper_trading_allowed"] = "no"
        if diagnostics:
            rejected["preflight_diagnostics"] = dict(diagnostics)
            self._apply_preflight_diagnostics(rejected, diagnostics=diagnostics)
        return rejected

    def _latest_evaluation_is_near_miss(
        self,
        *,
        sample_size: int,
        net_return_after_costs: float,
        win_rate: float,
        coverage: dict[str, Any],
    ) -> bool:
        return (
            int(sample_size or 0) >= _NEAR_MISS_MIN_SAMPLE_SIZE
            and float(net_return_after_costs or 0.0) >= _NEAR_MISS_MIN_NET_RETURN_AFTER_COSTS
            and float(win_rate or 0.0) >= _NEAR_MISS_MIN_WIN_RATE
            and str(coverage.get("full_available_history_used", "") or "") == "yes"
        )

    def _near_miss_research_candidate_spec(
        self,
        *,
        spec: dict[str, Any],
        latest: dict[str, Any],
        diagnostics: dict[str, Any],
        coverage: dict[str, Any],
        sample_size: int,
        net_return_after_costs: float,
        win_rate: float,
    ) -> dict[str, Any]:
        near_miss_diagnostics = {
            **diagnostics,
            "replay_command_ran": "yes",
            "replay_prep_failure_category": "",
            "exact_gate_failed": "",
            "candidate_can_be_picked_up_by_planner": "yes",
            "sample_size": int(sample_size),
            "net_return_after_costs": float(net_return_after_costs),
            "win_rate": float(win_rate),
            "full_available_history_used": str(coverage.get("full_available_history_used", "") or "yes"),
            "near_miss_min_sample_size": _NEAR_MISS_MIN_SAMPLE_SIZE,
            "near_miss_min_net_return_after_costs": _NEAR_MISS_MIN_NET_RETURN_AFTER_COSTS,
            "near_miss_min_win_rate": _NEAR_MISS_MIN_WIN_RATE,
            "target_win_rate": _FINAL_PROMOTION_WIN_RATE_TARGET,
            "promotion_gate_note": (
                "win_rate >= 55% remains a final paper/live promotion gate; "
                "this near-miss stays research-only."
            ),
        }
        follow_on_mutations = self._near_miss_follow_on_mutations(spec=spec)
        candidate = dict(spec)
        candidate.update(
            {
                "classification": _NEAR_MISS_RESEARCH_CANDIDATE_STATUS,
                "status": _NEAR_MISS_RESEARCH_CANDIDATE_STATUS,
                "lifecycle_status": _NEAR_MISS_RESEARCH_CANDIDATE_STATUS,
                "research_status": _NEAR_MISS_RESEARCH_CANDIDATE_STATUS,
                "preflight_status": _NEAR_MISS_RESEARCH_CANDIDATE_STATUS,
                "paper_candidate_status": "blocked",
                "paper_trading_allowed": "no",
                "promotion_policy_state": "unchanged",
                "can_be_picked_up_by_planner": "yes",
                "candidate_can_be_picked_up_by_planner": "yes",
                "failure_category": "",
                "failure_reason": "",
                "sample_size": int(sample_size),
                "net_return_after_costs": float(net_return_after_costs),
                "win_rate": float(win_rate),
                "full_available_history_used": str(coverage.get("full_available_history_used", "") or "yes"),
                "latest_evaluation_at": latest.get("evaluated_at"),
                "near_miss_diagnostics": near_miss_diagnostics,
                "preflight_diagnostics": near_miss_diagnostics,
                "target_win_rate": _FINAL_PROMOTION_WIN_RATE_TARGET,
                "follow_on_mutations": follow_on_mutations,
                "follow_on_recommended_command": self._variant_research_cycle_command(spec),
                "next_required_action": "generate_win_rate_improvement_follow_on_mutations",
                "recommendations": [
                    "Create research-only follow-on mutations that tighten entry quality before changing risk or promotion thresholds.",
                    "Prioritise variants that can lift win_rate above 55% while preserving the positive full-history net return.",
                ],
                "why_this_is_different_from_failed_candidates": (
                    "Existing full-history replay has adequate sample, positive net return, and >=50% win rate; "
                    "it is a research near-miss needing win-rate-improvement mutations, not a failed generated idea."
                ),
            }
        )
        self._apply_preflight_diagnostics(candidate, diagnostics=near_miss_diagnostics)
        return candidate

    def _variant_research_cycle_command(self, spec: dict[str, Any]) -> str:
        return (
            ".venv-mac/bin/python main.py --variant-research-cycle "
            f"--base-strategy {spec.get('base_strategy_id', '')} "
            f"--profile-id {spec.get('profile_id', '')} "
            f"--timeframe {spec.get('timeframe', '')}"
        )

    def _near_miss_follow_on_mutations(self, *, spec: dict[str, Any]) -> list[dict[str, Any]]:
        params = dict(spec.get("params", {}) or {})
        params.update(dict(spec.get("parameter_set", {}) or {}))
        safe_ranges = dict(spec.get("safe_parameter_ranges", {}) or {})
        mutations: list[dict[str, Any]] = []

        def add_numeric(
            mutation_id: str,
            key: str,
            delta: float,
            *,
            cast_int: bool = False,
            expected_effect: str,
        ) -> None:
            if key not in params:
                return
            try:
                current = float(params.get(key, 0.0) or 0.0)
            except Exception:
                return
            value = current + delta
            if key in safe_ranges:
                try:
                    lower = float(safe_ranges[key][0])
                    upper = float(safe_ranges[key][1])
                    value = min(max(value, lower), upper)
                except Exception:
                    pass
            if cast_int:
                value = int(max(1, round(value)))
            else:
                value = round(value, 6)
            if value == params.get(key):
                return
            mutations.append(
                {
                    "mutation_id": mutation_id,
                    "goal": "improve_win_rate_above_55_percent_research_only",
                    "parameter_overrides": {key: value},
                    "expected_effect": expected_effect,
                }
            )

        add_numeric(
            "near_miss_stricter_discovery_score",
            "min_discovery_score",
            0.25,
            expected_effect="Raise entry-quality threshold to reduce marginal setups and improve win rate.",
        )
        add_numeric(
            "near_miss_higher_volume_confirmation",
            "min_volume_ratio",
            0.10,
            expected_effect="Require stronger participation so weaker continuation/reversal signals are filtered out.",
        )
        add_numeric(
            "near_miss_higher_trade_count",
            "min_trade_count",
            1,
            cast_int=True,
            expected_effect="Require broader trade support before accepting a signal.",
        )
        add_numeric(
            "near_miss_higher_preferred_trade_count",
            "preferred_min_trade_count",
            1,
            cast_int=True,
            expected_effect="Prefer setups with broader trade support before replay inclusion.",
        )
        add_numeric(
            "near_miss_stronger_movement_confirmation",
            "min_movement_pct",
            0.05,
            expected_effect="Filter small moves that may be noise while preserving the positive-return family.",
        )
        add_numeric(
            "near_miss_stricter_body_reclaim",
            "min_body_reclaim_ratio",
            0.05,
            expected_effect="Require cleaner reclaim geometry to improve winner frequency.",
        )
        add_numeric(
            "near_miss_stricter_close_to_high",
            "min_close_to_high_ratio",
            0.03,
            expected_effect="Prefer closes nearer the bar high to improve follow-through odds.",
        )
        add_numeric(
            "near_miss_tighter_vwap_reclaim",
            "max_close_below_vwap_pct",
            -0.05,
            expected_effect="Reject weaker VWAP reclaims that may be dragging win rate below promotion quality.",
        )
        add_numeric(
            "near_miss_narrower_pullback_ceiling",
            "max_pullback_pct",
            -0.20,
            expected_effect="Avoid deeper pullbacks that may be lower-quality reversals.",
        )
        if not mutations:
            mutations.append(
                {
                    "mutation_id": "near_miss_stricter_entry_quality_grid",
                    "goal": "improve_win_rate_above_55_percent_research_only",
                    "parameter_overrides": {},
                    "expected_effect": (
                        "Create a stricter-entry follow-on grid for this profile; do not relax risk, "
                        "paper, live, or promotion thresholds."
                    ),
                }
            )
        return mutations[:5]

    def _existing_replay_evidence_rejection(
        self,
        *,
        spec: dict[str, Any],
        diagnostics: dict[str, Any],
    ) -> dict[str, Any]:
        latest = self._latest_strategy_variant_evaluation(spec)
        if not latest:
            return {}
        coverage = self._latest_replay_coverage(latest)
        if str(coverage.get("full_available_history_used", "") or "") != "yes":
            return {}
        sample_size = int(latest.get("sample_size", 0) or 0)
        net_return = float(latest.get("net_return_after_costs", 0.0) or 0.0)
        win_rate = float(latest.get("win_rate", 0.0) or 0.0)
        if sample_size > 0:
            if self._latest_evaluation_is_near_miss(
                sample_size=sample_size,
                net_return_after_costs=net_return,
                win_rate=win_rate,
                coverage=coverage,
            ):
                return self._near_miss_research_candidate_spec(
                    spec=spec,
                    latest=latest,
                    diagnostics=diagnostics,
                    coverage=coverage,
                    sample_size=sample_size,
                    net_return_after_costs=net_return,
                    win_rate=win_rate,
                )
            return self._preflight_rejection(
                spec=spec,
                failure_category="performance_bad",
                failure_reason=(
                    "performance_bad:existing_replay_result_rejected:"
                    f"sample_size={sample_size}:net_return_after_costs={net_return}:win_rate={win_rate}"
                ),
                diagnostics={
                    **diagnostics,
                    "replay_command_ran": "yes",
                    "replay_prep_failure_category": "performance_bad",
                    "exact_gate_failed": "performance_bad",
                    "candidate_can_be_picked_up_by_planner": "no",
                },
            )
        raw = dict(latest.get("raw_json", {}) or {})
        runtime_summary = dict(raw.get("runtime_summary", {}) or {})
        zero_sample_reason = str(
            runtime_summary.get("zero_sample_reason")
            or raw.get("zero_sample_reason")
            or latest.get("notes", "")
            or "zero_sample_replay_result"
        )
        lower_reason = zero_sample_reason.lower()
        category = "missing_data" if any(token in lower_reason for token in ("history", "no_bars", "missing")) else "insufficient_signals"
        return self._preflight_rejection(
            spec=spec,
            failure_category=category,
            failure_reason=f"{category}:existing_zero_sample_replay_result:{zero_sample_reason}",
            diagnostics={
                **diagnostics,
                "replay_command_ran": "yes",
                "replay_prep_failure_category": category,
                "exact_gate_failed": zero_sample_reason,
                "candidate_can_be_picked_up_by_planner": "no",
            },
        )

    def _latest_strategy_variant_evaluation(self, spec: dict[str, Any]) -> dict[str, Any]:
        getter = getattr(self.usage_ledger, "list_strategy_variant_evaluations", None)
        if not callable(getter):
            return {}
        try:
            rows = getter(
                base_strategy_id=str(spec.get("base_strategy_id", "") or ""),
                profile_id=str(spec.get("profile_id", "") or ""),
                timeframe=str(spec.get("timeframe", "") or ""),
                limit=25,
            )
        except Exception:
            return {}
        for row in list(rows or []):
            candidate = dict(row)
            raw = dict(candidate.get("raw_json", {}) or {})
            if str(candidate.get("variant_id", "") or "") == "research-autopilot":
                continue
            if str(candidate.get("dataset_id", "") or "") == "research_autopilot_step_summary":
                continue
            if str(raw.get("report_type", "") or "") == "research_autopilot_step_summary":
                continue
            return candidate
        return {}

    def _terminal_generated_definition_is_structural(self, definition: dict[str, Any]) -> bool:
        if not definition:
            return False
        status = str(definition.get("evaluation_status", "") or "")
        try:
            notes = json.loads(str(definition.get("notes", "") or "{}"))
        except Exception:
            notes = {}
        if not isinstance(notes, dict):
            notes = {}
        params = dict(definition.get("params_json", {}) or {})
        metadata = dict(params.get(_CANDIDATE_METADATA_KEY, {}) or {})
        category = str(
            notes.get("failure_category")
            or metadata.get("failure_category")
            or notes.get("exact_gate_failed")
            or metadata.get("exact_gate_failed")
            or ""
        )
        reason = str(
            notes.get("failure_reason")
            or metadata.get("failure_reason")
            or ""
        )
        structural_categories = {
            "missing_strategy_implementation",
            "planner_cannot_map_generated_profile",
            "unsupported_timeframe",
            "unsupported_asset_class",
            "invalid_parameter_set",
            "replay_command_failed",
        }
        if status == "unexecutable":
            return True
        if category in structural_categories:
            return True
        if category in {"missing_data", "no_data"} and any(
            token in reason
            for token in (
                "no_native_bars",
                "no_available_data",
                "no_replay_bars",
                "no_bars_for_timeframe",
                "universe_empty",
            )
        ):
            return True
        return any(
            token in reason
            for token in (
                "missing_strategy_implementation",
                "planner_cannot_map_generated_profile",
                "unsupported_timeframe",
                "unsupported_asset_class",
                "invalid_parameter_set",
                "no_native_bars",
                "no_available_data",
                "universe_empty",
            )
        )

    def _latest_replay_coverage(self, evaluation: dict[str, Any]) -> dict[str, Any]:
        raw = dict(evaluation.get("raw_json", {}) or evaluation.get("raw", {}) or {})
        diagnostics = dict(raw.get("diagnostics", {}) or {})
        return dict(diagnostics.get("replay_coverage", {}) or {})

    def _preflight_command_failure_reason(self, spec: dict[str, Any]) -> str:
        command_text = str(spec.get("next_recommended_command", "") or "").strip()
        if not command_text:
            return "replay_command_failed:missing_next_recommended_command"
        if any(token in command_text for token in ("&&", "||", ";", "|", "$(", "`", ">", "<")):
            return "replay_command_failed:unsafe_shell_chaining"
        try:
            argv = shlex.split(command_text)
        except ValueError as exc:
            return f"replay_command_failed:unparseable_command:{exc}"
        if len(argv) < 3 or argv[0] not in {".venv-mac/bin/python", "./.venv-mac/bin/python"} or argv[1] != "main.py":
            return "replay_command_failed:unexpected_replay_command_entrypoint"
        if "--run-strategy-variant-research" not in argv:
            return "replay_command_failed:missing_run_strategy_variant_research_flag"
        for flag, key in (
            ("--base-strategy", "base_strategy_id"),
            ("--profile-id", "profile_id"),
            ("--timeframe", "timeframe"),
        ):
            if flag not in argv:
                return f"replay_command_failed:missing_{flag}"
            index = argv.index(flag)
            if index + 1 >= len(argv):
                return f"replay_command_failed:missing_{flag}_value"
            if str(argv[index + 1] or "") != str(spec.get(key, "") or ""):
                return f"replay_command_failed:mismatched_{flag}"
        return ""

    def _preflight_diagnostics_template(self, spec: dict[str, Any]) -> dict[str, Any]:
        asset_class = str(spec.get("asset_class", "") or "").strip().lower()
        timeframe = str(spec.get("timeframe", "") or "").strip()
        return {
            "strategy_logic_implemented": "unknown",
            "profile_maps_to_executable_logic": "unknown",
            "timeframe_supported_by_replay_engine": "unknown",
            "asset_class_supported": "unknown",
            "parameter_set_valid": "unknown",
            "required_bars_data_exist": "unknown",
            "resampling_exists_if_native_bars_missing": (
                "yes" if (asset_class, timeframe) in _RESAMPLABLE_RESEARCH_TIMEFRAMES else "no"
            ),
            "replay_command_created": "unknown",
            "replay_command_ran": "no",
            "replay_prep_failure_category": "",
            "exact_gate_failed": "",
            "candidate_can_be_picked_up_by_planner": "unknown",
        }

    def _profile_maps_to_executable_logic(self, spec: dict[str, Any]) -> bool:
        base_strategy_id = str(spec.get("base_strategy_id", "") or "")
        profile_id = str(spec.get("profile_id", "") or "")
        source_profile_id = str(spec.get("source_profile_id", "") or profile_id)
        executable_prefixes = {
            "crypto_research.dip_rebound": "dip_rebound",
            "crypto_research.range_breakout": "range_breakout",
            "crypto_research.liquidation_wick_reclaim": "liquidation_wick_reclaim",
            "crypto_momentum.trend": "trend",
            "momentum.volatility_breakout": "volatility_breakout",
            "mean_reversion.snapback": "snapback",
            "liquidity_probe.steady_flow": "steady_flow",
        }
        expected = executable_prefixes.get(base_strategy_id)
        if not expected:
            return source_profile_id == profile_id
        return source_profile_id == expected and (
            profile_id == expected or profile_id.startswith(f"{expected}_")
        )

    def _preflight_data_diagnostics(self, spec: dict[str, Any]) -> dict[str, Any]:
        asset_class = str(spec.get("asset_class", "") or "").strip().lower()
        timeframe = str(spec.get("timeframe", "") or "").strip()
        diagnostics = {
            "preflight_data_status": "unknown_can_prepare",
            "required_bars_data_exist": "unknown",
            "resampling_exists_if_native_bars_missing": (
                "yes" if (asset_class, timeframe) in _RESAMPLABLE_RESEARCH_TIMEFRAMES else "no"
            ),
            "can_execute_research_replay": "yes",
            "failure_category": "",
            "failure_reason": "",
            "exact_gate_failed": "",
        }
        lister = getattr(self.usage_ledger, "list_historical_bars", None)
        if not callable(lister):
            return diagnostics
        sources = ["alpaca_crypto_data"] if asset_class == "crypto" else ["alpaca_market_data"]
        default_symbols = (
            list(getattr(self.config, "discovery_crypto_symbols", []) or [])
            if asset_class == "crypto"
            else list(getattr(self.config, "discovery_equity_symbols", []) or [])
        )
        end_at = datetime.now().astimezone()
        start_at = end_at - timedelta(
            days=max(1, int(getattr(self.config, "historical_replay_default_days", 30) or 30))
        )
        try:
            rows = list(
                lister(
                    timeframe=timeframe,
                    sources=sources,
                    start_at=start_at,
                    end_at=end_at,
                    symbols=[str(symbol).upper() for symbol in default_symbols[:12] if str(symbol or "").strip()],
                    limit=1,
                )
            )
        except Exception as exc:
            diagnostics.update(
                {
                    "preflight_data_status": f"coverage_check_failed:{type(exc).__name__}",
                    "required_bars_data_exist": "unknown",
                    "can_execute_research_replay": "no",
                    "failure_category": "missing_data",
                    "failure_reason": f"missing_data:preflight_historical_bar_check_failed:{type(exc).__name__}:{exc}",
                    "exact_gate_failed": "preflight_historical_bar_check",
                }
            )
            return diagnostics
        if rows:
            diagnostics.update(
                {
                    "preflight_data_status": "historical_data_available",
                    "required_bars_data_exist": "yes",
                    "can_execute_research_replay": "yes",
                }
            )
            return diagnostics
        diagnostics.update(
            {
                "preflight_data_status": "no_native_historical_bars_available",
                "required_bars_data_exist": "no",
                "can_execute_research_replay": "no",
                "failure_category": "missing_data",
                "failure_reason": f"missing_data:no_native_bars_for_timeframe:{asset_class}:{timeframe}",
                "exact_gate_failed": "preflight_required_bars_data_exist",
            }
        )
        if (asset_class, timeframe) not in _RESAMPLABLE_RESEARCH_TIMEFRAMES:
            diagnostics["failure_reason"] = (
                f"missing_data:no_native_bars_and_no_safe_resampling_support:{asset_class}:{timeframe}"
            )
            diagnostics["exact_gate_failed"] = "preflight_no_native_bars_no_resampling"
        return diagnostics

    def _apply_preflight_diagnostics(self, spec: dict[str, Any], *, diagnostics: dict[str, Any]) -> None:
        for key, value in diagnostics.items():
            if key in {"failure_category", "failure_reason"}:
                continue
            spec[key] = value
        if diagnostics.get("exact_gate_failed"):
            spec["exact_gate_failed"] = diagnostics["exact_gate_failed"]

    def _preflight_data_status(self, spec: dict[str, Any]) -> str:
        summarize = getattr(self.usage_ledger, "summarize_historical_bar_coverage", None)
        if not callable(summarize):
            return "unknown_can_prepare"
        try:
            rows = list(
                summarize(
                    asset_class=str(spec.get("asset_class", "") or "") or None,
                    symbols=None,
                    timeframes=[str(spec.get("timeframe", "") or "")],
                )
            )
        except Exception as exc:
            return f"can_prepare_after_coverage_check_failed:{type(exc).__name__}"
        if any(int(row.get("row_count", 0) or 0) > 0 for row in rows):
            return "historical_data_available"
        return "can_prepare_data_research_only"

    def _supported_timeframe(self, timeframe: str) -> bool:
        text = str(timeframe or "").strip().lower()
        if text.endswith("min"):
            value = text[:-3]
        elif text.endswith("hour"):
            value = text[:-4]
        elif text.endswith("day"):
            value = text[:-3]
        else:
            return False
        try:
            return int(value) > 0
        except ValueError:
            return False

    def _identity_string(self, item: dict[str, Any]) -> str:
        return (
            f"{str(item.get('base_strategy_id', '') or '')}/"
            f"{str(item.get('profile_id', '') or '')}/"
            f"{str(item.get('timeframe', '') or '')}"
        ).strip("/")

    def _distinct_failed_family_list(self, *, planner: dict[str, Any]) -> str:
        seen: list[str] = []
        for item in list(planner.get("ranked_strategies", []) or []):
            strategy_id = str(item.get("base_strategy_id", "") or "")
            if any(strategy_id.startswith(prefix) for prefix in _FAILED_FAMILY_PREFIXES) and strategy_id not in seen:
                seen.append(strategy_id)
        return ", ".join(seen or list(_FAILED_FAMILY_PREFIXES))
