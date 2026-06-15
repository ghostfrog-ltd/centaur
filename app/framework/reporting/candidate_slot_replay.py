from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from datetime import datetime, timedelta
from statistics import mean, median
from typing import Any

from app.framework.reporting.strategy_variant_research import StrategyVariantResearchService
from app.framework.runtime.settings import RuntimeConfig, load_runtime_config
from app.framework.storage.usage import UsageLedger


SAFETY_STATEMENT = (
    "Research-only candidate slot replay. No paper orders, live trades, approvals, "
    "enabled variants, broker routes, or manual approval records were changed."
)


class CandidateSlotReplayReport:
    """Replay one frozen strategy variant and simulate a fixed slot account model.

    This report intentionally calls the lower-level variant outcome collector instead
    of the top-level variant-research runner, because the runner persists evaluations
    and can update variant status. The slot replay must remain research-only.
    """

    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: UsageLedger | None = None,
        variant_service: StrategyVariantResearchService | None = None,
    ) -> None:
        self.config = config or load_runtime_config()
        self.usage_ledger = usage_ledger or UsageLedger(
            config=self.config,
            read_only=True,
            skip_schema_bootstrap=True,
            query_timeout_ms=180_000,
            lock_timeout_ms=None,
        )
        self.variant_service = variant_service or StrategyVariantResearchService(
            config=self.config,
            usage_ledger=self.usage_ledger,
        )

    def build_report(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
        variant_id: str,
        lookback_years: int = 3,
        starting_bankroll: float = 100.0,
        slot_size: float = 10.0,
        max_slots: int = 10,
        slot_count_sweep: list[int] | None = None,
        compound_slots: bool = False,
        max_compound_slots: int = 100,
        stop_loss_pct: float | None = None,
        profit_target_pct: float | None = None,
        target_multiple: float | None = None,
        holding_window_minutes: int | None = None,
    ) -> dict[str, Any]:
        normalized_variant_id = str(variant_id or "").strip()
        if not normalized_variant_id:
            raise ValueError("candidate_slot_replay_requires_exact_variant_id")
        lookback_years = max(1, int(lookback_years or 3))
        starting_bankroll = float(starting_bankroll)
        slot_size = float(slot_size)
        max_slots = max(1, int(max_slots or 1))
        max_compound_slots = max(max_slots, int(max_compound_slots or max_slots))
        if starting_bankroll <= 0:
            raise ValueError("starting_bankroll_must_be_positive")
        if slot_size <= 0:
            raise ValueError("slot_size_must_be_positive")

        definitions_before = self._list_definitions(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        candidate_definition = self._find_exact_variant(
            definitions=definitions_before,
            variant_id=normalized_variant_id,
        )
        if not candidate_definition:
            raise ValueError(f"unknown_variant_id={normalized_variant_id}")

        promotion_before = self._promotion_snapshot(
            strategy_id=base_strategy_id,
            profile_id=profile_id,
        )
        enabled_before = bool(candidate_definition.get("enabled"))
        profile = self.variant_service._resolve_profile(  # noqa: SLF001
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        asset_class = self._asset_class_for_profile(profile)
        symbols = self._configured_symbols(asset_class=asset_class)
        coverage_end = self._coverage_end_at(
            asset_class=asset_class,
            timeframe=timeframe,
            symbols=symbols,
        )
        replay_end_at = coverage_end or datetime.now().astimezone()
        replay_start_at = replay_end_at - timedelta(days=365 * lookback_years)
        coverage = [
            self._coverage_for_timeframe(
                asset_class=asset_class,
                timeframe=timeframe,
                symbols=symbols,
                expected_start_at=replay_start_at,
                expected_end_at=replay_end_at,
            )
        ]
        if asset_class == "equity" and timeframe != "15Min":
            coverage.append(
                self._coverage_for_timeframe(
                    asset_class=asset_class,
                    timeframe="15Min",
                    symbols=symbols,
                    expected_start_at=replay_start_at,
                    expected_end_at=replay_end_at,
                )
            )

        baseline_params = self._resolved_candidate_params(
            profile=profile,
            candidate_definition=candidate_definition,
        )
        variant_for_replay = deepcopy(candidate_definition)
        applied_overrides = self._apply_report_only_overrides(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
            profile=profile,
            variant=variant_for_replay,
            stop_loss_pct=stop_loss_pct,
            profit_target_pct=profit_target_pct,
            target_multiple=target_multiple,
            holding_window_minutes=holding_window_minutes,
        )
        replay_profile = self.variant_service._profile_from_variant(  # noqa: SLF001
            profile=profile,
            variant=variant_for_replay,
        )
        replay_params = self._resolved_candidate_params(
            profile=replay_profile,
            candidate_definition=variant_for_replay,
        )
        collected = self.variant_service.collect_variant_outcomes(
            profile=replay_profile,
            variant=variant_for_replay,
            timeframe=timeframe,
            replay_id=f"candidate-slot-replay:{normalized_variant_id}",
            start_at=replay_start_at,
            end_at=replay_end_at,
            symbols=symbols,
            bounded_diagnosis=False,
            skip_coverage_scan=True,
            force_full_history_replay=True,
            max_replay_timestamps=0,
        )
        outcomes = self._chronological_outcomes(list(collected.get("outcomes", []) or []))
        replay_metrics = self._replay_metrics(
            outcomes=outcomes,
            diagnostics=dict(collected.get("diagnostics", {}) or {}),
        )
        replay_metrics["full_available_history_used"] = (
            "yes" if str(coverage[0].get("coverage_status", "") or "") in {"pass", "warn"} else "no"
        )
        runtime_contract = self._runtime_contract(
            variant_id=normalized_variant_id,
            base_strategy_id=base_strategy_id,
            replay_params=replay_params,
        )
        candidate_contract_replay = self._build_mode_summary(
            mode_id="candidate_contract_replay",
            outcomes=outcomes,
            diagnostics=dict(collected.get("diagnostics", {}) or {}),
            starting_bankroll=starting_bankroll,
            slot_size=slot_size,
            max_slots=max_slots,
            compound_slots=compound_slots,
            max_compound_slots=max_compound_slots,
            rules_applied=[
                "exact_variant_id",
                "candidate_stop_loss_pct",
                "candidate_target_pct_or_target_multiple",
                "candidate_holding_window_minutes",
                "existing_replay_costs_slippage",
                "no_generic_paper_runtime_override",
            ],
            paper_runtime_uses_candidate_contract="not_applicable",
        )
        current_runtime_policy = self._current_paper_runtime_exit_policy(
            base_strategy_id=base_strategy_id,
            replay_params=replay_params,
            asset_class=asset_class,
        )
        current_runtime_variant = self._variant_for_exit_policy(
            variant=variant_for_replay,
            replay_params=replay_params,
            exit_policy=current_runtime_policy,
        )
        current_runtime_profile = self.variant_service._profile_from_variant(  # noqa: SLF001
            profile=profile,
            variant=current_runtime_variant,
        )
        current_runtime_collected = self.variant_service.collect_variant_outcomes(
            profile=current_runtime_profile,
            variant=current_runtime_variant,
            timeframe=timeframe,
            replay_id=f"candidate-slot-replay-current-runtime:{normalized_variant_id}",
            start_at=replay_start_at,
            end_at=replay_end_at,
            symbols=symbols,
            bounded_diagnosis=False,
            skip_coverage_scan=True,
            force_full_history_replay=True,
            max_replay_timestamps=0,
            exit_policy=current_runtime_policy,
        )
        current_paper_runtime_replay = self._build_mode_summary(
            mode_id="current_paper_runtime_replay",
            outcomes=self._chronological_outcomes(list(current_runtime_collected.get("outcomes", []) or [])),
            diagnostics=dict(current_runtime_collected.get("diagnostics", {}) or {}),
            starting_bankroll=starting_bankroll,
            slot_size=slot_size,
            max_slots=self._runtime_max_open_positions(fallback=max_slots),
            compound_slots=False,
            max_compound_slots=self._runtime_max_open_positions(fallback=max_slots),
            max_orders_per_tick=self._runtime_max_orders_per_tick(),
            max_daily_drawdown_usd=self._runtime_max_daily_drawdown_usd(),
            min_projected_gain_pct=self._runtime_min_projected_gain_pct(asset_class=asset_class),
            rules_applied=[
                "current_paper_runtime_profit_capture_pct",
                "current_paper_runtime_managed_exit_policy",
                "current_paper_runtime_max_hold",
                "current_paper_runtime_projected_gain_floor",
                "current_paper_runtime_max_open_positions",
                "current_paper_runtime_max_orders_per_tick",
                "current_paper_runtime_max_daily_drawdown",
                "current_paper_runtime_no_overnight_and_market_close_applied",
            ],
            paper_runtime_uses_candidate_contract="no",
            exit_policy=current_runtime_policy,
        )
        through_runtime_policy = self._candidate_contract_runtime_exit_policy(
            replay_params=replay_params,
            asset_class=asset_class,
        )
        through_runtime_variant = self._variant_for_exit_policy(
            variant=variant_for_replay,
            replay_params=replay_params,
            exit_policy=through_runtime_policy,
        )
        through_runtime_profile = self.variant_service._profile_from_variant(  # noqa: SLF001
            profile=profile,
            variant=through_runtime_variant,
        )
        through_runtime_collected = self.variant_service.collect_variant_outcomes(
            profile=through_runtime_profile,
            variant=through_runtime_variant,
            timeframe=timeframe,
            replay_id=f"candidate-slot-replay-contract-runtime:{normalized_variant_id}",
            start_at=replay_start_at,
            end_at=replay_end_at,
            symbols=symbols,
            bounded_diagnosis=False,
            skip_coverage_scan=True,
            force_full_history_replay=True,
            max_replay_timestamps=0,
            exit_policy=through_runtime_policy,
        )
        candidate_contract_through_runtime = self._build_mode_summary(
            mode_id="candidate_contract_through_paper_runtime_replay",
            outcomes=self._chronological_outcomes(list(through_runtime_collected.get("outcomes", []) or [])),
            diagnostics=dict(through_runtime_collected.get("diagnostics", {}) or {}),
            starting_bankroll=starting_bankroll,
            slot_size=slot_size,
            max_slots=self._runtime_max_open_positions(fallback=max_slots),
            compound_slots=False,
            max_compound_slots=self._runtime_max_open_positions(fallback=max_slots),
            max_orders_per_tick=self._runtime_max_orders_per_tick(),
            max_daily_drawdown_usd=self._runtime_max_daily_drawdown_usd(),
            rules_applied=[
                "paper_runtime_signal_path",
                "candidate_contract_stop_loss_pct",
                "candidate_contract_target_pct",
                "candidate_contract_holding_window_minutes",
                "paper_runtime_max_open_positions",
                "paper_runtime_max_orders_per_tick",
                "paper_runtime_max_daily_drawdown",
                "paper_runtime_no_overnight_and_market_close_applied",
                "broker_calls_disabled_in_replay",
            ],
            paper_runtime_uses_candidate_contract="yes",
            exit_policy=through_runtime_policy,
        )
        replay_modes = {
            "candidate_contract_replay": candidate_contract_replay,
            "current_paper_runtime_replay": current_paper_runtime_replay,
            "candidate_contract_through_paper_runtime_replay": candidate_contract_through_runtime,
        }
        mode_comparison = self._mode_comparison(
            candidate_mode=candidate_contract_replay,
            current_runtime_mode=current_paper_runtime_replay,
            through_runtime_mode=candidate_contract_through_runtime,
            runtime_contract=runtime_contract,
        )
        slot_model = candidate_contract_replay["slot_model"]
        sweep = []
        for slot_count in self._normalize_slot_sweep(slot_count_sweep):
            simulated = self._simulate_slot_account(
                outcomes=outcomes,
                starting_bankroll=starting_bankroll,
                slot_size=slot_size,
                max_slots=slot_count,
                compound_slots=False,
                max_compound_slots=slot_count,
            )
            sweep.append(
                {
                    "slot_count": slot_count,
                    "trades_taken": simulated["trades_taken"],
                    "skipped": simulated["signals_skipped_no_free_slot"],
                    "ending_bankroll": simulated["ending_bankroll_usd"],
                    "net_profit": simulated["net_profit_usd"],
                    "max_drawdown": simulated["max_drawdown_usd"],
                    "utilisation": simulated["slot_utilisation_pct"],
                }
            )
        insight = self._insight_section(
            coverage=coverage[0],
            replay_metrics=replay_metrics,
            slot_model=candidate_contract_through_runtime["slot_model"],
            runtime_contract=runtime_contract,
        )

        definitions_after = self._list_definitions(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        candidate_after = self._find_exact_variant(
            definitions=definitions_after,
            variant_id=normalized_variant_id,
        )
        promotion_after = self._promotion_snapshot(
            strategy_id=base_strategy_id,
            profile_id=profile_id,
        )
        enabled_after = bool((candidate_after or {}).get("enabled"))

        return {
            "title": "Candidate Slot Replay Report",
            "research_only": "yes",
            "variant_id": normalized_variant_id,
            "candidate_variant_id": normalized_variant_id,
            "base_strategy_id": base_strategy_id,
            "profile_id": profile_id,
            "timeframe": timeframe,
            "lookback_years": lookback_years,
            "expected_lookback_start": replay_start_at,
            "expected_lookback_end": replay_end_at,
            "asset_class": asset_class,
            "candidate_definition": {
                "variant_id": normalized_variant_id,
                "generation_reason": str(candidate_definition.get("generation_reason", "") or ""),
                "enabled": enabled_before,
                "evaluation_status": str(candidate_definition.get("evaluation_status", "") or ""),
                "params_json": dict(candidate_definition.get("params_json", {}) or {}),
            },
            "baseline_candidate_params": baseline_params,
            "replay_candidate_params": replay_params,
            "applied_overrides": applied_overrides,
            "report_only_override": "yes" if applied_overrides else "no",
            "persisted_variant_changed": "no",
            "coverage": coverage,
            "primary_coverage": coverage[0],
            "replay_metrics": replay_metrics,
            **replay_metrics,
            "slot_model": slot_model,
            **slot_model,
            "slot_count_sweep": sweep,
            "replay_modes": replay_modes,
            "mode_comparison": mode_comparison,
            **mode_comparison,
            "runtime_contract": runtime_contract,
            **runtime_contract,
            "paper_approval_readiness": mode_comparison["paper_approval_readiness"],
            "paper_approval_readiness_blockers": mode_comparison["paper_approval_readiness_blockers"],
            "insight": insight,
            "paper_trading_allowed": "no",
            "live_trading_allowed": "no",
            "paper_orders_placed": 0,
            "live_trades_placed": 0,
            "live_trades_mutated": 0,
            "broker_routes_called": 0,
            "strategy_promotions_write": "no",
            "enabled_variant_write": "no",
            "manual_approval_changed": "no",
            "promotion_state_changed": "no",
            "enabled_variant_changed": "no",
            "promotion_snapshot_changed": "no" if promotion_before == promotion_after else "yes",
            "enabled_variant_snapshot_changed": "no" if enabled_before == enabled_after else "yes",
            "paper_approved_before": self._yes_no(bool(promotion_before.get("paper_approved"))),
            "paper_approved_after": self._yes_no(bool(promotion_after.get("paper_approved"))),
            "enabled_before": self._yes_no(enabled_before),
            "enabled_after": self._yes_no(enabled_after),
            "safety_statement": SAFETY_STATEMENT,
        }

    def render(self, **kwargs: Any) -> str:
        report = self.build_report(**kwargs)
        replay = report["replay_metrics"]
        slots = report["slot_model"]
        runtime = report["runtime_contract"]
        comparison = report["mode_comparison"]
        insight = report["insight"]
        lines = [
            str(report["title"]),
            (
                f"research_only={report['research_only']}"
                f" | candidate_variant_id={report['candidate_variant_id']}"
                f" | lookback_years={report['lookback_years']}"
            ),
            (
                f"base_strategy={report['base_strategy_id']}"
                f" | profile={report['profile_id']}"
                f" | timeframe={report['timeframe']}"
                f" | asset_class={report['asset_class']}"
            ),
            (
                "replay_window="
                f"{self._format_dt(report['expected_lookback_start'])}"
                f" -> {self._format_dt(report['expected_lookback_end'])}"
            ),
            "Coverage",
        ]
        for row in report["coverage"]:
            lines.extend(
                [
                    (
                        f"- asset_class={row.get('asset_class', '-')}"
                        f" | timeframe={row.get('timeframe', '-')}"
                        f" | row_count={row.get('row_count', 0)}"
                        f" | symbol_count={row.get('symbol_count', 0)}"
                    ),
                    (
                        f"  first_bar={self._format_dt(row.get('first_bar'))}"
                        f" | last_bar={self._format_dt(row.get('last_bar'))}"
                        f" | expected_lookback_start={self._format_dt(row.get('expected_lookback_start'))}"
                        f" | coverage_status={row.get('coverage_status', '-')}"
                    ),
                    (
                        f"  symbols_missing_coverage={','.join(row.get('symbols_missing_coverage', []) or []) or '-'}"
                        f" | symbols_with_short_history={','.join(row.get('symbols_with_short_history', []) or []) or '-'}"
                    ),
                ]
            )
        lines.extend(
            [
                "Replay Metrics",
                (
                    f"total_bars_scanned={replay['total_bars_scanned']}"
                    f" | generated_signals={replay['generated_signals']}"
                    f" | generated_proposals={replay['generated_proposals']}"
                    f" | usable_decisions={replay['usable_decisions']}"
                ),
                (
                    f"sample_size={replay['sample_size']}"
                    f" | symbols_with_decisions={','.join(replay['symbols_with_decisions']) or '-'}"
                    f" | full_available_history_used={replay['full_available_history_used']}"
                ),
                (
                    f"net_return_after_costs={replay['net_return_after_costs']}"
                    f" | win_rate={replay['win_rate']}"
                    f" | max_drawdown={replay['max_drawdown']}"
                    f" | drawdown_gate_gap={replay['drawdown_gate_gap']}"
                ),
                (
                    f"target_hit_count={replay['target_hit_count']}"
                    f" | stop_hit_count={replay['stop_hit_count']}"
                    f" | time_exit_count={replay['time_exit_count']}"
                    f" | ambiguous_exit_count={replay['ambiguous_exit_count']}"
                ),
                (
                    f"average_return_per_trade={replay['average_return_per_trade']}"
                    f" | median_return_per_trade={replay['median_return_per_trade']}"
                    f" | average_holding_minutes={replay['average_holding_minutes']}"
                    f" | max_holding_minutes={replay['max_holding_minutes']}"
                ),
                (
                    f"first_decision_at={self._format_dt(replay['first_decision_at'])}"
                    f" | last_decision_at={self._format_dt(replay['last_decision_at'])}"
                ),
                "Slot Account Model",
                (
                    f"starting_bankroll_usd={slots['starting_bankroll_usd']}"
                    f" | slot_size_usd={slots['slot_size_usd']}"
                    f" | max_slots={slots['max_slots']}"
                    f" | compound_slots={slots['compound_slots']}"
                ),
                (
                    f"ending_bankroll_usd={slots['ending_bankroll_usd']}"
                    f" | net_profit_usd={slots['net_profit_usd']}"
                    f" | net_profit_pct={slots['net_profit_pct']}"
                    f" | trades_taken={slots['trades_taken']}"
                ),
                (
                    f"total_signals={slots['total_signals']}"
                    f" | signals_skipped_no_free_slot={slots['signals_skipped_no_free_slot']}"
                    f" | skipped_profit_estimate_usd={slots['skipped_profit_estimate_usd']}"
                ),
                (
                    f"max_open_slots_used={slots['max_open_slots_used']}"
                    f" | average_open_slots_used={slots['average_open_slots_used']}"
                    f" | slot_utilisation_pct={slots['slot_utilisation_pct']}"
                ),
                (
                    f"max_drawdown_usd={slots['max_drawdown_usd']}"
                    f" | max_drawdown_pct_of_bankroll={slots['max_drawdown_pct_of_bankroll']}"
                    f" | worst_equity_value={slots['worst_equity_value']}"
                    f" | best_equity_value={slots['best_equity_value']}"
                ),
                (
                    f"longest_drawdown_period={slots['longest_drawdown_period']}"
                    f" | average_win_usd={slots['average_win_usd']}"
                    f" | average_loss_usd={slots['average_loss_usd']}"
                    f" | best_trade_usd={slots['best_trade_usd']}"
                    f" | worst_trade_usd={slots['worst_trade_usd']}"
                    f" | win_rate_taken_trades={slots['win_rate_taken_trades']}"
                ),
                "Replay Mode Comparison",
                (
                    f"candidate_contract_profit_usd={comparison['candidate_contract_profit_usd']}"
                    f" | current_runtime_profit_usd={comparison['current_runtime_profit_usd']}"
                    f" | candidate_contract_through_runtime_profit_usd={comparison['candidate_contract_through_runtime_profit_usd']}"
                ),
                (
                    f"runtime_drag_usd={comparison['runtime_drag_usd']}"
                    f" | paper_runtime_uses_candidate_contract={comparison['paper_runtime_uses_candidate_contract']}"
                    f" | paper_approval_readiness={comparison['paper_approval_readiness']}"
                ),
                f"paper_approval_readiness_blockers={','.join(comparison['paper_approval_readiness_blockers']) or '-'}",
                f"runtime_drag_reasons={','.join(comparison['runtime_drag_reasons']) or '-'}",
                f"rules_causing_performance_difference={','.join(comparison['rules_causing_performance_difference']) or '-'}",
                "mode_summary_table",
                "mode | ending_bankroll_usd | net_profit_usd | trades_taken | skipped_trades | win_rate | max_drawdown_usd | uses_candidate_contract",
            ]
        )
        for row in comparison["mode_summary_table"]:
            lines.append(
                f"{row['mode']} | {row['ending_bankroll_usd']} | {row['net_profit_usd']} | "
                f"{row['trades_taken']} | {row['skipped_trades']} | {row['win_rate']} | "
                f"{row['max_drawdown_usd']} | {row['paper_runtime_uses_candidate_contract']}"
            )
        for mode_id in (
            "candidate_contract_replay",
            "current_paper_runtime_replay",
            "candidate_contract_through_paper_runtime_replay",
        ):
            mode = report["replay_modes"][mode_id]
            slot = mode["slot_model"]
            lines.extend(
                [
                    f"{mode_id}_rules_applied={','.join(mode['rules_applied'])}",
                    f"{mode_id}_entry_gate_skips={mode['entry_gate_skips']}",
                    f"{mode_id}_monthly_pnl_table",
                    *self._render_table(slot["monthly_pnl_table"], ("month", "trades", "pnl_usd")),
                    f"{mode_id}_symbol_pnl_table",
                    *self._render_table(slot["symbol_pnl_table"], ("symbol", "trades", "pnl_usd")),
                ]
            )
        lines.extend(
            [
                "monthly_pnl_table",
                *self._render_table(slots["monthly_pnl_table"], ("month", "trades", "pnl_usd")),
                "yearly_pnl_table",
                *self._render_table(slots["yearly_pnl_table"], ("year", "trades", "pnl_usd")),
                "symbol_pnl_table",
                *self._render_table(slots["symbol_pnl_table"], ("symbol", "trades", "pnl_usd")),
                (
                    f"worst_symbols={','.join(item['symbol'] for item in slots['worst_symbols']) or '-'}"
                    f" | best_symbols={','.join(item['symbol'] for item in slots['best_symbols']) or '-'}"
                    f" | worst_month={slots['worst_month'] or '-'}"
                    f" | best_month={slots['best_month'] or '-'}"
                ),
                "Missed Opportunity",
                (
                    f"skipped_signals_count={slots['signals_skipped_no_free_slot']}"
                    f" | estimated_skipped_net_return_usd={slots['skipped_profit_estimate_usd']}"
                    f" | increasing_slots_likely_help={slots['increasing_slots_likely_help']}"
                ),
                (
                    f"symbols_most_often_skipped={','.join(slots['symbols_most_often_skipped']) or '-'}"
                    f" | months_with_most_skipped_trades={','.join(slots['months_with_most_skipped_trades']) or '-'}"
                ),
                "Candidate Execution Contract",
                (
                    f"variant_id={runtime['variant_id']}"
                    f" | paper_would_execute_exact_same_rules={runtime['paper_would_execute_exact_same_rules']}"
                    f" | current_runtime_contract_readiness={runtime['paper_approval_readiness']}"
                ),
                (
                    f"replay_stop_loss_pct={runtime['replay_stop_loss_pct']}"
                    f" | replay_target_multiple={runtime['replay_target_multiple']}"
                    f" | replay_target_pct={runtime['replay_target_pct']}"
                    f" | replay_holding_window_minutes={runtime['replay_holding_window_minutes']}"
                ),
                (
                    f"paper_runtime_stop_loss_pct={runtime['paper_runtime_stop_loss_pct']}"
                    f" | paper_runtime_target_multiple={runtime['paper_runtime_target_multiple']}"
                    f" | paper_runtime_target_pct={runtime['paper_runtime_target_pct']}"
                    f" | paper_runtime_profit_capture_pct={runtime['paper_runtime_profit_capture_pct']}"
                ),
                (
                    f"paper_runtime_managed_exit_policy={runtime['paper_runtime_managed_exit_policy']}"
                    f" | paper_runtime_profit_exit_window_minutes={runtime['paper_runtime_profit_exit_window_minutes']}"
                    f" | paper_runtime_max_hold_window_minutes={runtime['paper_runtime_max_hold_window_minutes']}"
                    f" | paper_runtime_legacy_target_fallback_active={runtime['paper_runtime_legacy_target_fallback_active']}"
                ),
                (
                    f"runtime_profit_capture_pct={runtime['runtime_profit_capture_pct']}"
                    f" | runtime_default_notional_usd={runtime['runtime_default_notional_usd']}"
                    f" | runtime_max_open_positions={runtime['runtime_max_open_positions']}"
                ),
                (
                    f"runtime_market_close_entry_cutoff={runtime['runtime_market_close_entry_cutoff']}"
                    f" | runtime_flatten_before_close={runtime['runtime_flatten_before_close']}"
                    f" | runtime_no_weekend_carry={runtime['runtime_no_weekend_carry']}"
                    f" | replay_vs_runtime_exit_rules_mismatch={runtime['replay_vs_runtime_exit_rules_mismatch']}"
                ),
                f"mismatch_warnings={','.join(runtime['mismatch_warnings']) or '-'}",
                f"current_runtime_contract_blockers={','.join(runtime['paper_approval_readiness_blockers']) or '-'}",
                "Overrides",
                f"baseline_candidate_params={report['baseline_candidate_params']}",
                f"replay_candidate_params={report['replay_candidate_params']}",
                (
                    f"applied_overrides={report['applied_overrides'] or {}}"
                    f" | report_only_override={report['report_only_override']}"
                    f" | persisted_variant_changed={report['persisted_variant_changed']}"
                ),
            ]
        )
        if report["slot_count_sweep"]:
            lines.append("slot_count_sweep")
            lines.append("slot_count | trades_taken | skipped | ending_bankroll | net_profit | max_drawdown | utilisation")
            for row in report["slot_count_sweep"]:
                lines.append(
                    f"{row['slot_count']} | {row['trades_taken']} | {row['skipped']} | "
                    f"{row['ending_bankroll']} | {row['net_profit']} | {row['max_drawdown']} | {row['utilisation']}"
                )
        if slots["unlocked_slots_over_time"]:
            lines.append("unlocked_slots_over_time")
            for row in slots["unlocked_slots_over_time"][:25]:
                lines.append(
                    f"- at={self._format_dt(row.get('at'))} | slots={row.get('slots')} | bankroll={row.get('bankroll')}"
                )
        lines.extend(
            [
                "Insight",
                (
                    f"did_exact_candidate_survive_3_years={insight['did_exact_candidate_survive_3_years']}"
                    f" | did_10_slot_model_make_money={insight['did_10_slot_model_make_money']}"
                    f" | were_slots_usually_full={insight['were_slots_usually_full']}"
                    f" | would_more_slots_help={insight['would_more_slots_help']}"
                ),
                (
                    f"profit_concentration={insight['profit_concentration']}"
                    f" | period_dominance={insight['period_dominance']}"
                    f" | loss_clustering={insight['loss_clustering']}"
                    f" | stop_profit_fragility={insight['stop_profit_fragility']}"
                    f" | recommended_next_step={insight['recommended_next_step']}"
                ),
                "Safety",
                (
                    f"paper_trading_allowed={report['paper_trading_allowed']}"
                    f" | live_trading_allowed={report['live_trading_allowed']}"
                    f" | paper_orders_placed={report['paper_orders_placed']}"
                    f" | live_trades_placed={report['live_trades_placed']}"
                ),
                (
                    f"strategy_promotions_write={report['strategy_promotions_write']}"
                    f" | enabled_variant_write={report['enabled_variant_write']}"
                    f" | promotion_state_changed={report['promotion_state_changed']}"
                    f" | enabled_variant_changed={report['enabled_variant_changed']}"
                ),
                (
                    f"promotion_snapshot_changed={report['promotion_snapshot_changed']}"
                    f" | enabled_variant_snapshot_changed={report['enabled_variant_snapshot_changed']}"
                ),
                report["safety_statement"],
            ]
        )
        return "\n".join(lines)

    def _list_definitions(self, *, base_strategy_id: str, profile_id: str, timeframe: str) -> list[dict[str, Any]]:
        return list(
            self.usage_ledger.list_strategy_variant_definitions(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            )
        )

    def _find_exact_variant(self, *, definitions: list[dict[str, Any]], variant_id: str) -> dict[str, Any]:
        for row in definitions:
            if str(row.get("variant_id", "") or "") == variant_id:
                return dict(row)
        return {}

    def _promotion_snapshot(self, *, strategy_id: str, profile_id: str) -> dict[str, Any]:
        getter = getattr(self.usage_ledger, "get_strategy_promotion", None)
        if not callable(getter):
            return {}
        record = getter(strategy_id=strategy_id, profile_id=profile_id)
        return dict(record or {})

    def _asset_class_for_profile(self, profile: Any) -> str:
        asset_classes = set(getattr(profile, "asset_classes", ()) or ())
        return "crypto" if "crypto" in asset_classes and "equity" not in asset_classes else "equity"

    def _configured_symbols(self, *, asset_class: str) -> list[str]:
        values = (
            getattr(self.config, "discovery_crypto_symbols", ())
            if asset_class == "crypto"
            else getattr(self.config, "discovery_equity_symbols", ())
        )
        return sorted(
            {
                str(symbol or "").strip().upper()
                for symbol in list(values or [])
                if str(symbol or "").strip()
            }
        )

    def _sources_for_asset_class(self, *, asset_class: str) -> list[str]:
        return ["alpaca_crypto_data"] if asset_class == "crypto" else ["alpaca_market_data"]

    def _coverage_end_at(self, *, asset_class: str, timeframe: str, symbols: list[str]) -> datetime | None:
        rows = list(
            self.usage_ledger.summarize_historical_bar_coverage(
                asset_class=asset_class,
                symbols=symbols,
                timeframes=[timeframe],
            )
        )
        dates = [
            row.get("latest_bar_timestamp")
            for row in rows
            if isinstance(row.get("latest_bar_timestamp"), datetime)
        ]
        return max(dates) if dates else None

    def _coverage_for_timeframe(
        self,
        *,
        asset_class: str,
        timeframe: str,
        symbols: list[str],
        expected_start_at: datetime,
        expected_end_at: datetime,
    ) -> dict[str, Any]:
        coverage_rows = list(
            self.usage_ledger.summarize_historical_bar_coverage(
                asset_class=asset_class,
                symbols=symbols,
                timeframes=[timeframe],
            )
        )
        by_symbol = {
            str(row.get("symbol", "") or "").upper(): dict(row)
            for row in coverage_rows
            if str(row.get("symbol", "") or "").strip()
        }
        range_summary = self.usage_ledger.summarize_historical_bars_range(
            timeframe=timeframe,
            sources=self._sources_for_asset_class(asset_class=asset_class),
            start_at=expected_start_at,
            end_at=expected_end_at,
            symbols=symbols,
        )
        missing: list[str] = []
        short: list[str] = []
        covered_symbols: set[str] = set()
        for symbol in symbols:
            row = by_symbol.get(symbol)
            first = row.get("earliest_bar_timestamp") if row else None
            last = row.get("latest_bar_timestamp") if row else None
            if not isinstance(first, datetime) or not isinstance(last, datetime) or last < expected_start_at:
                missing.append(symbol)
                continue
            if first > expected_start_at:
                short.append(symbol)
            if last >= expected_start_at and first <= expected_end_at:
                covered_symbols.add(symbol)
        row_count = int(range_summary.get("matching_rows", 0) or 0)
        first_bar = range_summary.get("earliest_bar_timestamp")
        last_bar = range_summary.get("latest_bar_timestamp")
        if row_count <= 0 or not covered_symbols:
            status = "fail"
        elif missing or short:
            status = "warn"
        else:
            status = "pass"
        return {
            "asset_class": asset_class,
            "timeframe": timeframe,
            "row_count": row_count,
            "symbol_count": len(covered_symbols),
            "first_bar": first_bar,
            "last_bar": last_bar,
            "expected_lookback_start": expected_start_at,
            "expected_lookback_end": expected_end_at,
            "symbols_missing_coverage": missing,
            "symbols_with_short_history": short,
            "coverage_status": status,
        }

    def _resolved_candidate_params(self, *, profile: Any, candidate_definition: dict[str, Any]) -> dict[str, Any]:
        params = dict(candidate_definition.get("params_json", {}) or {})
        stop_loss_pct = self._float_or_none(params.get("stop_loss_pct"))
        if stop_loss_pct is None:
            stop_loss_pct = self._float_or_none(getattr(profile, "stop_loss_pct", None))
        target_multiple = self._float_or_none(params.get("target_multiple"))
        if target_multiple is None:
            target_multiple = self._float_or_none(getattr(profile, "target_multiple", None))
        holding_window = self._int_or_none(params.get("holding_window_minutes"))
        if holding_window is None:
            holding_window = self._int_or_none(getattr(profile, "holding_window_minutes", None))
        target_pct = (
            round(stop_loss_pct * target_multiple, 10)
            if stop_loss_pct is not None and target_multiple is not None
            else None
        )
        unknown = [
            key
            for key, value in (
                ("stop_loss_pct", stop_loss_pct),
                ("target_multiple", target_multiple),
                ("target_pct", target_pct),
                ("holding_window_minutes", holding_window),
            )
            if value is None
        ]
        return {
            "stop_loss_pct": stop_loss_pct,
            "target_multiple": target_multiple,
            "target_pct": target_pct,
            "holding_window_minutes": holding_window,
            "unknown_fields": unknown,
        }

    def _apply_report_only_overrides(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
        profile: Any,
        variant: dict[str, Any],
        stop_loss_pct: float | None,
        profit_target_pct: float | None,
        target_multiple: float | None,
        holding_window_minutes: int | None,
    ) -> dict[str, Any]:
        requested = {
            key: value
            for key, value in {
                "stop_loss_pct": stop_loss_pct,
                "profit_target_pct": profit_target_pct,
                "target_multiple": target_multiple,
                "holding_window_minutes": holding_window_minutes,
            }.items()
            if value is not None
        }
        if not requested:
            return {}
        supported = {
            str(item.get("name", "") or "")
            for item in self.variant_service.safe_variable_params(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            )
        }
        required_consumers = {
            "stop_loss_pct": "stop_loss_pct",
            "target_multiple": "target_multiple",
            "holding_window_minutes": "holding_window_minutes",
            "profit_target_pct": "target_multiple",
        }
        unsupported = [
            key
            for key in requested
            if required_consumers.get(key, key) not in supported
        ]
        if unsupported:
            raise ValueError("unsupported_report_only_override=" + ",".join(sorted(unsupported)))
        params = dict(variant.get("params_json", {}) or {})
        applied: dict[str, Any] = {}
        if stop_loss_pct is not None:
            stop_loss_pct = self._validate_ratio(name="stop_loss_pct", value=stop_loss_pct)
            params["stop_loss_pct"] = stop_loss_pct
            applied["stop_loss_pct"] = stop_loss_pct
        if target_multiple is not None:
            target_multiple = self._validate_positive(name="target_multiple", value=target_multiple)
            params["target_multiple"] = target_multiple
            applied["target_multiple"] = target_multiple
        if profit_target_pct is not None:
            profit_target_pct = self._validate_ratio(name="profit_target_pct", value=profit_target_pct)
            effective_stop = self._float_or_none(params.get("stop_loss_pct"))
            if effective_stop is None:
                effective_stop = self._float_or_none(getattr(profile, "stop_loss_pct", None))
            if effective_stop is None or effective_stop <= 0:
                raise ValueError("profit_target_pct_requires_known_positive_stop_loss_pct")
            derived_target_multiple = round(profit_target_pct / effective_stop, 10)
            if target_multiple is not None and abs(float(target_multiple) - derived_target_multiple) > 0.000001:
                raise ValueError("profit_target_pct_conflicts_with_target_multiple")
            params["target_multiple"] = derived_target_multiple
            applied["profit_target_pct"] = profit_target_pct
            applied["derived_target_multiple"] = derived_target_multiple
        if holding_window_minutes is not None:
            holding_window_minutes = max(1, int(holding_window_minutes))
            params["holding_window_minutes"] = holding_window_minutes
            applied["holding_window_minutes"] = holding_window_minutes
        variant["params_json"] = params
        return applied

    def _replay_metrics(self, *, outcomes: list[dict[str, Any]], diagnostics: dict[str, Any]) -> dict[str, Any]:
        returns = [float(item.get("realized_return_pct", 0.0) or 0.0) for item in outcomes]
        target_hits = sum(1 for item in outcomes if str(item.get("outcome_status", "")) == "target_hit")
        stop_hits = sum(1 for item in outcomes if str(item.get("outcome_status", "")) in {"stop_hit", "break_even_stop"})
        time_exits = sum(1 for item in outcomes if str(item.get("outcome_status", "")) == "time_exit")
        ambiguous = sum(1 for item in outcomes if str(item.get("outcome_status", "")) == "ambiguous_range")
        adverse = [
            abs(float(item.get("max_adverse_excursion_pct", 0.0) or 0.0))
            for item in outcomes
            if item.get("max_adverse_excursion_pct") is not None
        ]
        holding_minutes = [
            int(item.get("checkpoint_minutes", 0) or 0)
            for item in outcomes
            if int(item.get("checkpoint_minutes", 0) or 0) > 0
        ]
        first_decision_at = self._min_datetime(self._entry_time(item) for item in outcomes)
        last_decision_at = self._max_datetime(self._entry_time(item) for item in outcomes)
        net_return = round(mean(returns), 6) if returns else 0.0
        max_drawdown = round(max(adverse), 6) if adverse else None
        return {
            "total_bars_scanned": int(diagnostics.get("bars_loaded", 0) or 0),
            "generated_signals": int(diagnostics.get("generated_signal_count", 0) or 0),
            "generated_proposals": int(diagnostics.get("generated_proposal_count", 0) or 0),
            "usable_decisions": int(diagnostics.get("usable_decision_count", len(outcomes)) or len(outcomes)),
            "sample_size": len(outcomes),
            "symbols_with_decisions": sorted(
                {
                    self._symbol_for_outcome(item)
                    for item in outcomes
                    if self._symbol_for_outcome(item)
                }
            ),
            "net_return_after_costs": net_return,
            "win_rate": round(sum(1 for value in returns if value > 0) / len(returns), 6) if returns else 0.0,
            "max_drawdown": max_drawdown,
            "drawdown_gate_gap": round(float(max_drawdown or 0.0) - abs(net_return), 6) if max_drawdown is not None else None,
            "target_hit_count": target_hits,
            "stop_hit_count": stop_hits,
            "time_exit_count": time_exits,
            "ambiguous_exit_count": ambiguous,
            "average_return_per_trade": net_return,
            "median_return_per_trade": round(median(returns), 6) if returns else 0.0,
            "average_holding_minutes": round(mean(holding_minutes), 3) if holding_minutes else 0.0,
            "max_holding_minutes": max(holding_minutes) if holding_minutes else 0,
            "first_decision_at": first_decision_at,
            "last_decision_at": last_decision_at,
            "full_available_history_used": "yes",
        }

    def _simulate_slot_account(
        self,
        *,
        outcomes: list[dict[str, Any]],
        starting_bankroll: float,
        slot_size: float,
        max_slots: int,
        compound_slots: bool,
        max_compound_slots: int,
        max_orders_per_tick: int | None = None,
        max_daily_drawdown_usd: float | None = None,
    ) -> dict[str, Any]:
        bankroll = float(starting_bankroll)
        peak = bankroll
        worst_equity = bankroll
        best_equity = bankroll
        max_drawdown = 0.0
        open_positions: list[dict[str, Any]] = []
        taken: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        open_slot_samples: list[int] = []
        monthly_pnl: dict[str, float] = defaultdict(float)
        monthly_trades: Counter[str] = Counter()
        yearly_pnl: dict[str, float] = defaultdict(float)
        yearly_trades: Counter[str] = Counter()
        symbol_pnl: dict[str, float] = defaultdict(float)
        symbol_trades: Counter[str] = Counter()
        skipped_symbols: Counter[str] = Counter()
        skipped_months: Counter[str] = Counter()
        skipped_no_free_slot = 0
        skipped_max_orders_per_tick = 0
        skipped_daily_drawdown = 0
        orders_by_tick: Counter[str] = Counter()
        daily_realized_pnl: dict[str, float] = defaultdict(float)
        win_pnls: list[float] = []
        loss_pnls: list[float] = []
        all_pnls: list[float] = []
        max_open_slots_used = 0
        unlocked_slots_over_time: list[dict[str, Any]] = []
        current_allowed_slots = max_slots
        drawdown_started_at: datetime | None = None
        longest_drawdown_seconds = 0.0

        def allowed_slots() -> int:
            if not compound_slots:
                return max_slots
            unlocked = int(max(0.0, bankroll - starting_bankroll) // slot_size)
            return min(max_compound_slots, max_slots + unlocked)

        def release_until(as_of: datetime) -> None:
            nonlocal bankroll, peak, worst_equity, best_equity, max_drawdown
            nonlocal current_allowed_slots, drawdown_started_at, longest_drawdown_seconds
            still_open: list[dict[str, Any]] = []
            for position in sorted(open_positions, key=lambda item: item["exit_at"]):
                if position["exit_at"] > as_of:
                    still_open.append(position)
                    continue
                pnl = float(position["pnl_usd"])
                bankroll = round(bankroll + pnl, 10)
                all_pnls.append(pnl)
                if pnl > 0:
                    win_pnls.append(pnl)
                elif pnl < 0:
                    loss_pnls.append(pnl)
                month = position["exit_at"].strftime("%Y-%m")
                year = position["exit_at"].strftime("%Y")
                day = position["exit_at"].strftime("%Y-%m-%d")
                symbol = str(position.get("symbol", "") or "-")
                daily_realized_pnl[day] += pnl
                monthly_pnl[month] += pnl
                monthly_trades[month] += 1
                yearly_pnl[year] += pnl
                yearly_trades[year] += 1
                symbol_pnl[symbol] += pnl
                symbol_trades[symbol] += 1
                best_equity = max(best_equity, bankroll)
                worst_equity = min(worst_equity, bankroll)
                if bankroll > peak:
                    if drawdown_started_at is not None:
                        longest_drawdown_seconds = max(
                            longest_drawdown_seconds,
                            (position["exit_at"] - drawdown_started_at).total_seconds(),
                        )
                        drawdown_started_at = None
                    peak = bankroll
                else:
                    if drawdown_started_at is None and bankroll < peak:
                        drawdown_started_at = position["exit_at"]
                max_drawdown = max(max_drawdown, peak - bankroll)
                new_allowed = allowed_slots()
                if new_allowed != current_allowed_slots:
                    current_allowed_slots = new_allowed
                    unlocked_slots_over_time.append(
                        {
                            "at": position["exit_at"],
                            "slots": current_allowed_slots,
                            "bankroll": round(bankroll, 6),
                        }
                    )
            open_positions[:] = still_open

        for outcome in outcomes:
            entry_at = self._entry_time(outcome)
            exit_at = self._exit_time(outcome)
            if entry_at is None or exit_at is None:
                continue
            release_until(entry_at)
            current_allowed_slots = allowed_slots()
            open_slot_samples.append(len(open_positions))
            tick_key = entry_at.isoformat()
            if max_orders_per_tick is not None and max_orders_per_tick > 0:
                if orders_by_tick[tick_key] >= max_orders_per_tick:
                    skipped_max_orders_per_tick += 1
                    pnl = round(slot_size * float(outcome.get("realized_return_pct", 0.0) or 0.0) / 100.0, 6)
                    skipped.append({"outcome": outcome, "pnl_usd": pnl})
                    symbol = self._symbol_for_outcome(outcome)
                    month = entry_at.strftime("%Y-%m")
                    if symbol:
                        skipped_symbols[symbol] += 1
                    skipped_months[month] += 1
                    continue
            if max_daily_drawdown_usd is not None and max_daily_drawdown_usd > 0:
                day = entry_at.strftime("%Y-%m-%d")
                if daily_realized_pnl.get(day, 0.0) <= -abs(float(max_daily_drawdown_usd)):
                    skipped_daily_drawdown += 1
                    pnl = round(slot_size * float(outcome.get("realized_return_pct", 0.0) or 0.0) / 100.0, 6)
                    skipped.append({"outcome": outcome, "pnl_usd": pnl})
                    symbol = self._symbol_for_outcome(outcome)
                    month = entry_at.strftime("%Y-%m")
                    if symbol:
                        skipped_symbols[symbol] += 1
                    skipped_months[month] += 1
                    continue
            if len(open_positions) >= current_allowed_slots:
                skipped_no_free_slot += 1
                pnl = round(slot_size * float(outcome.get("realized_return_pct", 0.0) or 0.0) / 100.0, 6)
                skipped.append({"outcome": outcome, "pnl_usd": pnl})
                symbol = self._symbol_for_outcome(outcome)
                month = entry_at.strftime("%Y-%m")
                if symbol:
                    skipped_symbols[symbol] += 1
                skipped_months[month] += 1
                continue
            pnl = round(slot_size * float(outcome.get("realized_return_pct", 0.0) or 0.0) / 100.0, 6)
            position = {
                "entry_at": entry_at,
                "exit_at": exit_at,
                "pnl_usd": pnl,
                "symbol": self._symbol_for_outcome(outcome),
            }
            open_positions.append(position)
            taken.append(position)
            orders_by_tick[tick_key] += 1
            max_open_slots_used = max(max_open_slots_used, len(open_positions))
            open_slot_samples.append(len(open_positions))
        if outcomes:
            final_time = max((self._exit_time(item) for item in outcomes if self._exit_time(item) is not None), default=None)
            if final_time is not None:
                release_until(final_time + timedelta(microseconds=1))
        if drawdown_started_at is not None and taken:
            last_exit = max(item["exit_at"] for item in taken)
            longest_drawdown_seconds = max(
                longest_drawdown_seconds,
                (last_exit - drawdown_started_at).total_seconds(),
            )
        monthly_rows = self._pnl_rows(
            pnl_by_key=monthly_pnl,
            trades_by_key=monthly_trades,
            key_name="month",
        )
        yearly_rows = self._pnl_rows(
            pnl_by_key=yearly_pnl,
            trades_by_key=yearly_trades,
            key_name="year",
        )
        symbol_rows = self._pnl_rows(
            pnl_by_key=symbol_pnl,
            trades_by_key=symbol_trades,
            key_name="symbol",
            sort_by_pnl=True,
        )
        skipped_pnl = round(sum(float(item["pnl_usd"]) for item in skipped), 6)
        average_open_slots = round(mean(open_slot_samples), 3) if open_slot_samples else 0.0
        utilisation = round((average_open_slots / max(1, max_slots)) * 100.0, 3)
        ending_bankroll = round(bankroll, 6)
        return {
            "starting_bankroll_usd": round(starting_bankroll, 6),
            "ending_bankroll_usd": ending_bankroll,
            "net_profit_usd": round(ending_bankroll - starting_bankroll, 6),
            "net_profit_pct": round(((ending_bankroll - starting_bankroll) / starting_bankroll) * 100.0, 6),
            "slot_size_usd": round(slot_size, 6),
            "max_slots": max_slots,
            "max_open_positions": max_slots,
            "compound_slots": "yes" if compound_slots else "no",
            "max_compound_slots": max_compound_slots,
            "trades_taken": len(taken),
            "total_signals": len(outcomes),
            "signals_skipped_no_free_slot": skipped_no_free_slot,
            "signals_skipped_max_orders_per_tick": skipped_max_orders_per_tick,
            "signals_skipped_daily_drawdown": skipped_daily_drawdown,
            "skipped_trades": len(skipped),
            "skipped_profit_estimate_usd": skipped_pnl,
            "max_open_slots_used": max_open_slots_used,
            "average_open_slots_used": average_open_slots,
            "slot_utilisation_pct": utilisation,
            "max_drawdown_usd": round(max_drawdown, 6),
            "max_drawdown_pct_of_bankroll": round((max_drawdown / starting_bankroll) * 100.0, 6),
            "worst_equity_value": round(worst_equity, 6),
            "best_equity_value": round(best_equity, 6),
            "longest_drawdown_period": self._format_duration(longest_drawdown_seconds),
            "average_win_usd": round(mean(win_pnls), 6) if win_pnls else 0.0,
            "average_loss_usd": round(mean(loss_pnls), 6) if loss_pnls else 0.0,
            "best_trade_usd": round(max(all_pnls), 6) if all_pnls else 0.0,
            "worst_trade_usd": round(min(all_pnls), 6) if all_pnls else 0.0,
            "win_rate_taken_trades": round(len(win_pnls) / len(taken), 6) if taken else 0.0,
            "monthly_pnl_table": monthly_rows,
            "yearly_pnl_table": yearly_rows,
            "symbol_pnl_table": symbol_rows,
            "worst_symbols": symbol_rows[:5],
            "best_symbols": list(reversed(symbol_rows[-5:])),
            "worst_month": monthly_rows[0]["month"] if monthly_rows else "",
            "best_month": max(monthly_rows, key=lambda row: row["pnl_usd"])["month"] if monthly_rows else "",
            "symbols_most_often_skipped": [symbol for symbol, _count in skipped_symbols.most_common(5)],
            "months_with_most_skipped_trades": [month for month, _count in skipped_months.most_common(5)],
            "increasing_slots_likely_help": (
                "yes" if skipped and skipped_pnl > 0 else "no" if not skipped else "unclear"
            ),
            "unlocked_slots_over_time": unlocked_slots_over_time,
        }

    def _build_mode_summary(
        self,
        *,
        mode_id: str,
        outcomes: list[dict[str, Any]],
        diagnostics: dict[str, Any],
        starting_bankroll: float,
        slot_size: float,
        max_slots: int,
        compound_slots: bool,
        max_compound_slots: int,
        rules_applied: list[str],
        paper_runtime_uses_candidate_contract: str,
        max_orders_per_tick: int | None = None,
        max_daily_drawdown_usd: float | None = None,
        min_projected_gain_pct: float | None = None,
        exit_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        accepted_outcomes, entry_skips = self._apply_projected_gain_gate(
            outcomes=outcomes,
            min_projected_gain_pct=min_projected_gain_pct,
        )
        entry_skips = dict(entry_skips)
        market_close_skips = int(diagnostics.get("runtime_entry_cutoff_skip_count", 0) or 0)
        if market_close_skips > 0:
            entry_skips["skipped_market_close_entry_cutoff"] = market_close_skips
        replay_metrics = self._replay_metrics(
            outcomes=accepted_outcomes,
            diagnostics=diagnostics,
        )
        slot_model = self._simulate_slot_account(
            outcomes=accepted_outcomes,
            starting_bankroll=starting_bankroll,
            slot_size=slot_size,
            max_slots=max_slots,
            compound_slots=compound_slots,
            max_compound_slots=max_compound_slots,
            max_orders_per_tick=max_orders_per_tick,
            max_daily_drawdown_usd=max_daily_drawdown_usd,
        )
        skipped_entry_rule = (
            int(entry_skips.get("skipped_projected_gain_floor", 0) or 0)
            + market_close_skips
        )
        slot_model["signals_skipped_entry_rule"] = skipped_entry_rule
        slot_model["signals_skipped_market_close_entry_cutoff"] = market_close_skips
        slot_model["skipped_trades"] = int(slot_model.get("skipped_trades", 0) or 0) + skipped_entry_rule
        slot_model["total_signals"] = int(slot_model.get("total_signals", 0) or 0) + skipped_entry_rule
        return {
            "mode_id": mode_id,
            "model_status": "ok",
            "rules_applied": list(rules_applied),
            "exit_policy": dict(exit_policy or {}),
            "paper_runtime_uses_candidate_contract": paper_runtime_uses_candidate_contract,
            "entry_gate_skips": entry_skips,
            "replay_metrics": replay_metrics,
            "slot_model": slot_model,
            "ending_bankroll_usd": slot_model["ending_bankroll_usd"],
            "net_profit_usd": slot_model["net_profit_usd"],
            "trades_taken": slot_model["trades_taken"],
            "skipped_trades": slot_model["skipped_trades"],
            "win_rate": slot_model["win_rate_taken_trades"],
            "max_drawdown_usd": slot_model["max_drawdown_usd"],
            "monthly_pnl": slot_model["monthly_pnl_table"],
            "symbol_pnl": slot_model["symbol_pnl_table"],
        }

    def _apply_projected_gain_gate(
        self,
        *,
        outcomes: list[dict[str, Any]],
        min_projected_gain_pct: float | None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if min_projected_gain_pct is None or min_projected_gain_pct <= 0:
            return list(outcomes), {"skipped_projected_gain_floor": 0}
        accepted: list[dict[str, Any]] = []
        skipped = 0
        for outcome in outcomes:
            context = dict(outcome.get("proposal_context", {}) or {})
            entry_price = self._float_or_none(context.get("entry_price"))
            target_price = self._float_or_none(context.get("target_price"))
            if entry_price is None or entry_price <= 0 or target_price is None:
                skipped += 1
                continue
            projected_gain = (target_price - entry_price) / entry_price
            if projected_gain + 0.000000001 < float(min_projected_gain_pct):
                skipped += 1
                continue
            accepted.append(outcome)
        return accepted, {
            "skipped_projected_gain_floor": skipped,
            "min_projected_gain_pct": min_projected_gain_pct,
        }

    def _current_paper_runtime_exit_policy(
        self,
        *,
        base_strategy_id: str,
        replay_params: dict[str, Any],
        asset_class: str,
    ) -> dict[str, Any]:
        stop_loss_pct = self._float_or_none(replay_params.get("stop_loss_pct"))
        runtime_profit = self._float_or_none(getattr(self.config, "paper_execution_profit_capture_pct", None))
        replay_target = self._float_or_none(replay_params.get("target_pct"))
        target_pct = runtime_profit if runtime_profit is not None and runtime_profit > 0 else replay_target
        max_hold = self._paper_max_hold_window_minutes(
            strategy_id=base_strategy_id,
            replay_holding_window_minutes=self._int_or_none(replay_params.get("holding_window_minutes")),
        )
        return {
            "mode": "current_paper_runtime_replay",
            "stop_loss_pct": stop_loss_pct,
            "target_pct": target_pct,
            "target_multiple": (
                round(target_pct / stop_loss_pct, 10)
                if target_pct is not None and stop_loss_pct is not None and stop_loss_pct > 0
                else None
            ),
            "profit_capture_pct": runtime_profit,
            "holding_window_minutes": max_hold,
            "managed_exit_policy": self._paper_managed_exit_policy(strategy_id=base_strategy_id),
            "profit_exit_window_minutes": self._paper_profit_exit_window_minutes(strategy_id=base_strategy_id),
            "max_hold_window_minutes": max_hold,
            **self._runtime_equity_session_policy(asset_class=asset_class),
        }

    def _candidate_contract_runtime_exit_policy(
        self,
        *,
        replay_params: dict[str, Any],
        asset_class: str,
    ) -> dict[str, Any]:
        return {
            "mode": "candidate_contract_through_paper_runtime_replay",
            "stop_loss_pct": self._float_or_none(replay_params.get("stop_loss_pct")),
            "target_pct": self._float_or_none(replay_params.get("target_pct")),
            "target_multiple": self._float_or_none(replay_params.get("target_multiple")),
            "profit_capture_pct": None,
            "holding_window_minutes": self._int_or_none(replay_params.get("holding_window_minutes")),
            "managed_exit_policy": "time_exit",
            "profit_exit_window_minutes": 0,
            "max_hold_window_minutes": self._int_or_none(replay_params.get("holding_window_minutes")),
            **self._runtime_equity_session_policy(asset_class=asset_class),
        }

    def _runtime_equity_session_policy(self, *, asset_class: str) -> dict[str, Any]:
        enabled = (
            str(asset_class or "").strip().lower() == "equity"
            and bool(getattr(self.config, "paper_execution_equity_no_weekend_carry_enabled", False))
        )
        return {
            "equity_no_overnight_carry_enabled": enabled,
            "equity_entry_cutoff_minutes_before_close": (
                self._int_or_none(
                    getattr(
                        self.config,
                        "paper_execution_equity_friday_entry_cutoff_minutes_before_close",
                        None,
                    )
                )
                if enabled
                else 0
            ),
            "equity_flatten_minutes_before_close": (
                self._int_or_none(
                    getattr(
                        self.config,
                        "paper_execution_equity_friday_flatten_minutes_before_close",
                        None,
                    )
                )
                if enabled
                else 0
            ),
        }

    def _variant_for_exit_policy(
        self,
        *,
        variant: dict[str, Any],
        replay_params: dict[str, Any],
        exit_policy: dict[str, Any],
    ) -> dict[str, Any]:
        cloned = deepcopy(variant)
        params = dict(cloned.get("params_json", {}) or {})
        stop_loss_pct = self._float_or_none(exit_policy.get("stop_loss_pct")) or self._float_or_none(
            replay_params.get("stop_loss_pct")
        )
        target_multiple = self._float_or_none(exit_policy.get("target_multiple")) or self._float_or_none(
            replay_params.get("target_multiple")
        )
        holding_window = self._int_or_none(exit_policy.get("max_hold_window_minutes")) or self._int_or_none(
            exit_policy.get("holding_window_minutes")
        ) or self._int_or_none(replay_params.get("holding_window_minutes"))
        if stop_loss_pct is not None:
            params["stop_loss_pct"] = stop_loss_pct
        if target_multiple is not None:
            params["target_multiple"] = target_multiple
        if holding_window is not None:
            params["holding_window_minutes"] = holding_window
        cloned["params_json"] = params
        return cloned

    def _mode_comparison(
        self,
        *,
        candidate_mode: dict[str, Any],
        current_runtime_mode: dict[str, Any],
        through_runtime_mode: dict[str, Any],
        runtime_contract: dict[str, Any],
    ) -> dict[str, Any]:
        candidate_profit = float(candidate_mode.get("net_profit_usd", 0.0) or 0.0)
        current_profit = float(current_runtime_mode.get("net_profit_usd", 0.0) or 0.0)
        through_profit = float(through_runtime_mode.get("net_profit_usd", 0.0) or 0.0)
        drag_reasons = self._runtime_drag_reasons(
            current_runtime_mode=current_runtime_mode,
            runtime_contract=runtime_contract,
        )
        through_uses_contract = str(
            through_runtime_mode.get("paper_runtime_uses_candidate_contract", "no")
        ) == "yes"
        readiness_blockers: list[str] = []
        if not through_uses_contract:
            readiness_blockers.append("paper_runtime_did_not_use_candidate_contract")
        if str(through_runtime_mode.get("model_status", "") or "") != "ok":
            readiness_blockers.append("candidate_contract_through_paper_runtime_replay_not_modelled")
        if through_profit <= 0:
            readiness_blockers.append("candidate_contract_through_paper_runtime_replay_failed_profit_gate")
        if str(getattr(self.config, "live_execution_enabled", False)).lower() in {"true", "1", "yes"}:
            readiness_blockers.append("live_execution_enabled_must_remain_disabled")
        readiness = (
            "ready_for_manual_paper_approval"
            if not readiness_blockers
            else "blocked_candidate_contract_through_paper_runtime_replay"
        )
        return {
            "candidate_contract_profit_usd": round(candidate_profit, 6),
            "current_runtime_profit_usd": round(current_profit, 6),
            "candidate_contract_through_runtime_profit_usd": round(through_profit, 6),
            "runtime_drag_usd": round(candidate_profit - current_profit, 6),
            "runtime_drag_reasons": drag_reasons,
            "rules_causing_performance_difference": drag_reasons,
            "paper_runtime_uses_candidate_contract": "yes" if through_uses_contract else "no",
            "paper_approval_readiness": readiness,
            "paper_approval_readiness_blockers": readiness_blockers,
            "mode_summary_table": [
                self._mode_table_row(candidate_mode),
                self._mode_table_row(current_runtime_mode),
                self._mode_table_row(through_runtime_mode),
            ],
        }

    def _mode_table_row(self, mode: dict[str, Any]) -> dict[str, Any]:
        return {
            "mode": mode["mode_id"],
            "ending_bankroll_usd": mode["ending_bankroll_usd"],
            "net_profit_usd": mode["net_profit_usd"],
            "trades_taken": mode["trades_taken"],
            "skipped_trades": mode["skipped_trades"],
            "win_rate": mode["win_rate"],
            "max_drawdown_usd": mode["max_drawdown_usd"],
            "paper_runtime_uses_candidate_contract": mode["paper_runtime_uses_candidate_contract"],
        }

    def _runtime_drag_reasons(
        self,
        *,
        current_runtime_mode: dict[str, Any],
        runtime_contract: dict[str, Any],
    ) -> list[str]:
        reasons = list(runtime_contract.get("mismatch_warnings", []) or [])
        entry_skips = dict(current_runtime_mode.get("entry_gate_skips", {}) or {})
        projected_skips = int(entry_skips.get("skipped_projected_gain_floor", 0) or 0)
        if projected_skips > 0:
            reasons.append(f"current_runtime_projected_gain_floor_skipped_{projected_skips}_signals")
        market_close_skips = int(entry_skips.get("skipped_market_close_entry_cutoff", 0) or 0)
        if market_close_skips > 0:
            reasons.append(f"current_runtime_market_close_entry_cutoff_skipped_{market_close_skips}_signals")
        slot_model = dict(current_runtime_mode.get("slot_model", {}) or {})
        if int(slot_model.get("signals_skipped_max_orders_per_tick", 0) or 0) > 0:
            reasons.append("current_runtime_max_orders_per_tick_skipped_signals")
        if int(slot_model.get("signals_skipped_daily_drawdown", 0) or 0) > 0:
            reasons.append("current_runtime_daily_drawdown_skipped_signals")
        if int(slot_model.get("signals_skipped_no_free_slot", 0) or 0) > 0:
            reasons.append("current_runtime_max_open_positions_skipped_signals")
        return list(dict.fromkeys(reasons))

    def _runtime_max_open_positions(self, *, fallback: int) -> int:
        return max(1, self._int_or_none(getattr(self.config, "paper_execution_max_open_positions", None)) or fallback)

    def _runtime_max_orders_per_tick(self) -> int | None:
        return self._int_or_none(getattr(self.config, "paper_execution_max_orders_per_tick", None))

    def _runtime_max_daily_drawdown_usd(self) -> float | None:
        return self._float_or_none(getattr(self.config, "paper_execution_max_daily_drawdown_usd", None))

    def _runtime_min_projected_gain_pct(self, *, asset_class: str) -> float | None:
        if asset_class == "crypto":
            return self._float_or_none(getattr(self.config, "paper_execution_crypto_min_projected_gain_pct", None))
        return self._float_or_none(getattr(self.config, "paper_execution_min_projected_gain_pct", None))

    def _runtime_contract(
        self,
        *,
        variant_id: str,
        base_strategy_id: str,
        replay_params: dict[str, Any],
    ) -> dict[str, Any]:
        replay_stop = replay_params.get("stop_loss_pct")
        replay_multiple = replay_params.get("target_multiple")
        replay_target = replay_params.get("target_pct")
        runtime_profit = self._float_or_none(getattr(self.config, "paper_execution_profit_capture_pct", None))
        paper_managed_exit_policy = self._paper_managed_exit_policy(strategy_id=base_strategy_id)
        paper_profit_exit_window_minutes = self._paper_profit_exit_window_minutes(
            strategy_id=base_strategy_id,
        )
        paper_max_hold_window_minutes = self._paper_max_hold_window_minutes(
            strategy_id=base_strategy_id,
            replay_holding_window_minutes=self._int_or_none(replay_params.get("holding_window_minutes")),
        )
        paper_legacy_target_fallback_active = (
            runtime_profit is None or runtime_profit <= 0.0
        )
        paper_runtime_target = replay_target if paper_legacy_target_fallback_active else None
        paper_runtime_target_multiple = replay_multiple if paper_legacy_target_fallback_active else None
        warnings: list[str] = []
        if replay_target is None:
            warnings.append("replay_target_pct_unknown")
        if replay_stop is None:
            warnings.append("replay_stop_loss_pct_unknown")
        if runtime_profit is not None and runtime_profit > 0.0:
            if replay_target is None:
                warnings.append("runtime_profit_capture_active_but_replay_target_unknown")
            elif abs(float(runtime_profit) - float(replay_target)) > 0.000001:
                warnings.append("runtime_profit_capture_differs_from_replay_target")
            warnings.append("runtime_profit_capture_takes_precedence_over_replay_target")
        elif replay_target is None:
            warnings.append("runtime_legacy_target_fallback_target_unknown")
        replay_holding_window = self._int_or_none(replay_params.get("holding_window_minutes"))
        if paper_managed_exit_policy != "time_exit":
            warnings.append(f"paper_managed_exit_policy_differs_from_replay_time_exit:{paper_managed_exit_policy}")
        if (
            replay_holding_window is not None
            and paper_max_hold_window_minutes is not None
            and int(paper_max_hold_window_minutes) != int(replay_holding_window)
        ):
            warnings.append("paper_max_hold_window_differs_from_replay_holding_window")
        if bool(getattr(self.config, "paper_execution_equity_no_weekend_carry_enabled", False)):
            warnings.append("runtime_equity_no_overnight_safety_overlay_applied_in_runtime_modes")
        if int(getattr(self.config, "paper_execution_equity_friday_entry_cutoff_minutes_before_close", 0) or 0) > 0:
            warnings.append("runtime_market_close_entry_cutoff_applied_in_runtime_modes")
        if int(getattr(self.config, "paper_execution_equity_friday_flatten_minutes_before_close", 0) or 0) > 0:
            warnings.append("runtime_market_close_flatten_safety_overlay_applied_in_runtime_modes")
        warnings = list(dict.fromkeys(warnings))
        exact_same = "no" if warnings else "yes"
        readiness = (
            "blocked_replay_runtime_contract_mismatch"
            if warnings
            else "manual_review_still_required"
        )
        return {
            "variant_id": variant_id,
            "replay_stop_loss_pct": replay_stop,
            "replay_target_multiple": replay_multiple,
            "replay_target_pct": replay_target,
            "replay_holding_window_minutes": replay_holding_window,
            "paper_runtime_stop_loss_pct": replay_stop,
            "paper_runtime_target_multiple": paper_runtime_target_multiple,
            "paper_runtime_target_pct": paper_runtime_target,
            "paper_runtime_profit_capture_pct": runtime_profit,
            "paper_runtime_managed_exit_policy": paper_managed_exit_policy,
            "paper_runtime_profit_exit_window_minutes": paper_profit_exit_window_minutes,
            "paper_runtime_max_hold_window_minutes": paper_max_hold_window_minutes,
            "paper_runtime_legacy_target_fallback_active": self._yes_no(
                paper_legacy_target_fallback_active
            ),
            "runtime_profit_capture_pct": runtime_profit,
            "runtime_default_notional_usd": self._float_or_none(getattr(self.config, "paper_execution_default_notional_usd", None)),
            "runtime_max_open_positions": self._int_or_none(getattr(self.config, "paper_execution_max_open_positions", None)),
            "runtime_market_close_entry_cutoff": self._int_or_none(
                getattr(self.config, "paper_execution_equity_friday_entry_cutoff_minutes_before_close", None)
            ),
            "runtime_flatten_before_close": self._int_or_none(
                getattr(self.config, "paper_execution_equity_friday_flatten_minutes_before_close", None)
            ),
            "runtime_no_weekend_carry": self._yes_no(
                bool(getattr(self.config, "paper_execution_equity_no_weekend_carry_enabled", False))
            ),
            "mismatch_warnings": warnings,
            "replay_vs_runtime_exit_rules_mismatch": "yes" if warnings else "no",
            "paper_would_execute_exact_same_rules": exact_same,
            "paper_approval_readiness": readiness,
            "paper_approval_readiness_blockers": warnings,
        }

    def _paper_managed_exit_policy(self, *, strategy_id: str) -> str:
        if strategy_id == "mean_reversion.snapback":
            return "profit_after_1h_else_1d"
        if strategy_id == "crypto_momentum.trend":
            return "profit_capture_else_1d"
        return "time_exit"

    def _paper_profit_exit_window_minutes(self, *, strategy_id: str) -> int:
        if strategy_id == "mean_reversion.snapback":
            return 60
        return 0

    def _paper_max_hold_window_minutes(
        self,
        *,
        strategy_id: str,
        replay_holding_window_minutes: int | None,
    ) -> int | None:
        if strategy_id in {"mean_reversion.snapback", "crypto_momentum.trend"}:
            return 1440
        return replay_holding_window_minutes

    def _insight_section(
        self,
        *,
        coverage: dict[str, Any],
        replay_metrics: dict[str, Any],
        slot_model: dict[str, Any],
        runtime_contract: dict[str, Any],
    ) -> dict[str, str]:
        sample_size = int(replay_metrics.get("sample_size", 0) or 0)
        account_profit = float(slot_model.get("net_profit_usd", 0.0) or 0.0)
        coverage_status = str(coverage.get("coverage_status", "") or "")
        concentration = self._profit_concentration(slot_model)
        period_dominance = self._period_dominance(slot_model)
        loss_clustering = self._loss_clustering(slot_model)
        if sample_size <= 0 or coverage_status == "fail":
            next_step = "gather_more_data"
        elif account_profit <= 0:
            next_step = "reject_candidate"
        elif str(runtime_contract.get("replay_vs_runtime_exit_rules_mismatch", "no")) == "yes":
            next_step = "audit_further"
        elif concentration == "high" or period_dominance == "high":
            next_step = "audit_further"
        else:
            next_step = "run_shadow"
        return {
            "did_exact_candidate_survive_3_years": "yes" if sample_size > 0 and float(replay_metrics.get("net_return_after_costs", 0.0) or 0.0) > 0 else "no",
            "did_10_slot_model_make_money": "yes" if account_profit > 0 else "no",
            "were_slots_usually_full": "yes" if float(slot_model.get("slot_utilisation_pct", 0.0) or 0.0) >= 90.0 or int(slot_model.get("signals_skipped_no_free_slot", 0) or 0) > 0 else "no",
            "would_more_slots_help": str(slot_model.get("increasing_slots_likely_help", "unknown") or "unknown"),
            "profit_concentration": concentration,
            "period_dominance": period_dominance,
            "loss_clustering": loss_clustering,
            "stop_profit_fragility": (
                "audit_required"
                if str(runtime_contract.get("replay_vs_runtime_exit_rules_mismatch", "no")) == "yes"
                else "fragile"
                if int(replay_metrics.get("stop_hit_count", 0) or 0) > int(replay_metrics.get("target_hit_count", 0) or 0)
                else "not_obviously_fragile"
            ),
            "recommended_next_step": next_step,
        }

    def _profit_concentration(self, slot_model: dict[str, Any]) -> str:
        rows = list(slot_model.get("symbol_pnl_table", []) or [])
        total_positive = sum(float(row.get("pnl_usd", 0.0) or 0.0) for row in rows if float(row.get("pnl_usd", 0.0) or 0.0) > 0)
        if total_positive <= 0 or not rows:
            return "unknown"
        best = max(float(row.get("pnl_usd", 0.0) or 0.0) for row in rows)
        return "high" if best / total_positive >= 0.50 else "mixed"

    def _period_dominance(self, slot_model: dict[str, Any]) -> str:
        rows = list(slot_model.get("monthly_pnl_table", []) or [])
        total_positive = sum(float(row.get("pnl_usd", 0.0) or 0.0) for row in rows if float(row.get("pnl_usd", 0.0) or 0.0) > 0)
        if total_positive <= 0 or not rows:
            return "unknown"
        best = max(float(row.get("pnl_usd", 0.0) or 0.0) for row in rows)
        return "high" if best / total_positive >= 0.50 else "mixed"

    def _loss_clustering(self, slot_model: dict[str, Any]) -> str:
        rows = list(slot_model.get("monthly_pnl_table", []) or [])
        total_losses = abs(sum(float(row.get("pnl_usd", 0.0) or 0.0) for row in rows if float(row.get("pnl_usd", 0.0) or 0.0) < 0))
        if total_losses <= 0:
            return "none_observed"
        worst = abs(min(float(row.get("pnl_usd", 0.0) or 0.0) for row in rows))
        return "clustered" if worst / total_losses >= 0.50 else "distributed"

    def _chronological_outcomes(self, outcomes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            outcomes,
            key=lambda item: (
                self._datetime_sort_key(self._entry_time(item)),
                self._datetime_sort_key(self._exit_time(item), missing_last=True),
                self._symbol_for_outcome(item),
            ),
        )

    def _entry_time(self, outcome: dict[str, Any]) -> datetime | None:
        context = dict(outcome.get("proposal_context", {}) or {})
        return (
            self._parse_datetime(context.get("proposed_at"))
            or self._parse_datetime(outcome.get("replay_timestamp"))
            or self._parse_datetime(outcome.get("proposed_at"))
        )

    def _exit_time(self, outcome: dict[str, Any]) -> datetime | None:
        return self._parse_datetime(outcome.get("evaluated_at")) or self._parse_datetime(outcome.get("due_at"))

    def _symbol_for_outcome(self, outcome: dict[str, Any]) -> str:
        context = dict(outcome.get("proposal_context", {}) or {})
        return str(context.get("symbol", "") or outcome.get("symbol", "") or "").upper()

    def _pnl_rows(
        self,
        *,
        pnl_by_key: dict[str, float],
        trades_by_key: Counter[str],
        key_name: str,
        sort_by_pnl: bool = False,
    ) -> list[dict[str, Any]]:
        rows = [
            {
                key_name: key,
                "trades": int(trades_by_key.get(key, 0)),
                "pnl_usd": round(float(value), 6),
            }
            for key, value in pnl_by_key.items()
        ]
        if sort_by_pnl:
            return sorted(rows, key=lambda row: (float(row["pnl_usd"]), str(row[key_name])))
        return sorted(rows, key=lambda row: str(row[key_name]))

    def _normalize_slot_sweep(self, values: list[int] | None) -> list[int]:
        if not values:
            return []
        normalized = sorted({max(1, int(value)) for value in values})
        return normalized

    def _render_table(self, rows: list[dict[str, Any]], columns: tuple[str, ...]) -> list[str]:
        if not rows:
            return ["- none"]
        lines = [" | ".join(columns)]
        for row in rows:
            lines.append(" | ".join(str(row.get(column, "")) for column in columns))
        return lines

    def _min_datetime(self, values: Any) -> datetime | None:
        dates = [value for value in values if isinstance(value, datetime)]
        return min(dates) if dates else None

    def _max_datetime(self, values: Any) -> datetime | None:
        dates = [value for value in values if isinstance(value, datetime)]
        return max(dates) if dates else None

    def _parse_datetime(self, value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value
        text = str(value or "").strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None

    def _format_dt(self, value: Any) -> str:
        if isinstance(value, datetime):
            return value.isoformat()
        return str(value or "-")

    def _format_duration(self, seconds: float) -> str:
        total = max(0, int(seconds or 0))
        days, remainder = divmod(total, 86400)
        hours, remainder = divmod(remainder, 3600)
        minutes, _secs = divmod(remainder, 60)
        return f"{days}d{hours}h{minutes}m"

    def _datetime_sort_key(self, value: datetime | None, *, missing_last: bool = False) -> tuple[int, str]:
        if value is None:
            return (1 if missing_last else -1, "")
        return (0, value.isoformat())

    def _float_or_none(self, value: Any) -> float | None:
        try:
            if value in (None, ""):
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    def _int_or_none(self, value: Any) -> int | None:
        try:
            if value in (None, ""):
                return None
            return int(value)
        except (TypeError, ValueError):
            return None

    def _validate_ratio(self, *, name: str, value: float) -> float:
        numeric = float(value)
        if numeric <= 0 or numeric >= 1:
            raise ValueError(f"{name}_must_be_decimal_ratio_between_0_and_1")
        return numeric

    def _validate_positive(self, *, name: str, value: float) -> float:
        numeric = float(value)
        if numeric <= 0:
            raise ValueError(f"{name}_must_be_positive")
        return numeric

    def _yes_no(self, value: bool) -> str:
        return "yes" if bool(value) else "no"
