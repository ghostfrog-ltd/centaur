from __future__ import annotations

from datetime import datetime, timedelta
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import contextlib
import sys
import unittest

import main as main_module
from app.framework.reporting.strategy_variant_research import (
    StrategyVariantDiagnosticsReport,
    StrategyVariantDrawdownRegimeAttributionReport,
    StrategyVariantForwardValidationWatchReport,
    StrategyVariantLossAttributionReport,
    StrategyVariantLossFilterSweepReport,
    StrategyVariantPullbackSeverityRegimeFilterBranchReport,
    StrategyVariantRobustnessValidationReport,
    StrategyVariantResearchReport,
    StrategyVariantResearchService,
)
from app.framework.reporting.crypto_pullback_forward_watch_status import (
    CryptoPullbackForwardWatchStatus,
)
from app.framework.reporting.candidate_paper_readiness import CandidatePaperReadinessReport
from app.framework.reporting.promotion_blocker_report import PromotionBlockerReport
from app.framework.engine.technicals import compute_volatility_breakout_context
from app.framework.runtime.settings import load_runtime_config
from app.framework.storage.usage import UsageLedger


class _FakeVariantLedger:
    backend = "sqlite"

    def __init__(self) -> None:
        self.definitions: list[dict[str, object]] = []
        self.evaluations: list[dict[str, object]] = []
        self.historical_bars: list[dict[str, object]] = []
        self.shadow_outcomes: list[dict[str, object]] = []

    def ensure_strategy_variant_definition(self, **kwargs):
        for row in self.definitions:
            if row["variant_id"] == kwargs["variant_id"]:
                return row
            if (
                row["base_strategy_id"] == kwargs["base_strategy_id"]
                and row["profile_id"] == kwargs["profile_id"]
                and row["timeframe"] == kwargs["timeframe"]
                and row["params_json"] == kwargs["params"]
            ):
                return row
        row = {
            "variant_id": kwargs["variant_id"],
            "base_strategy_id": kwargs["base_strategy_id"],
            "profile_id": kwargs["profile_id"],
            "timeframe": kwargs["timeframe"],
            "params_json": dict(kwargs["params"]),
            "created_at": kwargs["created_at"],
            "created_by": kwargs["created_by"],
            "generation_reason": kwargs["generation_reason"],
            "parent_variant_id": kwargs.get("parent_variant_id", ""),
            "enabled": kwargs.get("enabled", False),
            "evaluation_status": kwargs.get("evaluation_status", "pending"),
            "latest_evaluation_at": kwargs.get("latest_evaluation_at"),
            "notes": kwargs.get("notes", ""),
        }
        self.definitions.append(row)
        return row

    def update_strategy_variant_definition_status(self, **kwargs):
        for row in self.definitions:
            if row["variant_id"] == kwargs["variant_id"]:
                row["evaluation_status"] = kwargs["evaluation_status"]
                row["latest_evaluation_at"] = kwargs.get("latest_evaluation_at")
                if "notes" in kwargs:
                    row["notes"] = kwargs.get("notes")

    def record_strategy_variant_evaluation(self, **kwargs):
        row = dict(kwargs)
        if "raw" in row and "raw_json" not in row:
            row["raw_json"] = row["raw"]
        self.evaluations.append(row)
        self.update_strategy_variant_definition_status(
            variant_id=row["variant_id"],
            evaluation_status=row["recommended_status"],
            latest_evaluation_at=row["evaluated_at"],
        )
        return row

    def list_strategy_variant_definitions(self, **_kwargs):
        return list(self.definitions)

    def list_strategy_variant_evaluations(self, **_kwargs):
        return list(reversed(self.evaluations))

    def list_historical_bars(self, **_kwargs):
        return list(self.historical_bars)

    def summarize_historical_bar_coverage(self, **_kwargs):
        return []

    def get_strategy_promotion(self, **_kwargs):
        return {}

    def list_shadow_trade_outcomes_for_strategy(self, **kwargs):
        since = kwargs.get("since")
        rows = []
        for row in self.shadow_outcomes:
            if row.get("strategy_id") != kwargs.get("strategy_id"):
                continue
            if row.get("profile_id") != kwargs.get("profile_id"):
                continue
            proposed_at = row.get("proposed_at")
            if isinstance(since, datetime) and isinstance(proposed_at, datetime) and proposed_at <= since:
                continue
            rows.append(row)
        return rows


class StrategyVariantResearchTests(unittest.TestCase):
    def test_profile_default_uses_crypto_pullback_strategy_suffix(self) -> None:
        self.assertEqual(
            main_module._resolve_profile_arg(
                requested_profile_id="",
                strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            ),
            "extreme_drop_reversal_watch",
        )
        self.assertEqual(
            main_module._resolve_profile_arg(
                requested_profile_id="",
                strategy_id="mean_reversion.snapback",
            ),
            "snapback",
        )

    def test_cli_run_command_executes_research_only_service(self) -> None:
        original_service = main_module.StrategyVariantResearchService
        original_argv = sys.argv
        sys.argv = [
            "main.py",
            "--run-strategy-variant-research",
            "--base-strategy",
            "mean_reversion.snapback",
            "--profile-id",
            "snapback",
            "--timeframe",
            "1Hour",
            "--max-symbols",
            "3",
            "--max-variants",
            "2",
            "--max-replay-days",
            "7",
            "--max-runtime-seconds",
            "120",
            "--existing-data-only",
            "--skip-coverage-scan",
        ]
        captured: list[dict[str, object]] = []

        class _Service:
            def run_research(self, **kwargs):
                captured.append(dict(kwargs))
                return {
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "baseline_variant_id": "baseline",
                    "variants_generated": 15,
                    "variants_total_including_baseline": 16,
                    "evaluations": [{"variant_id": "baseline"}],
                }

        main_module.StrategyVariantResearchService = _Service
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.StrategyVariantResearchService = original_service
            sys.argv = original_argv

        self.assertEqual(
            captured,
            [{
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "1Hour",
                "max_symbols": 3,
                "max_variants": 2,
                "max_replay_days": 7,
                "max_runtime_seconds": 120,
                "smoke_mode": False,
                "existing_data_only": True,
                "skip_coverage_scan": True,
            }],
        )
        self.assertIn("Strategy Variant Research Run", stdout.getvalue())
        self.assertIn("Research-only. No paper or live approval has been changed.", stdout.getvalue())

    def test_cli_run_command_infers_crypto_pullback_profile_and_honors_timeframes_days(self) -> None:
        original_service = main_module.StrategyVariantResearchService
        original_argv = sys.argv
        sys.argv = [
            "main.py",
            "--run-strategy-variant-research",
            "--base-strategy",
            "crypto_pullback.extreme_drop_reversal_watch",
            "--timeframes",
            "15Min,1Hour",
            "--days",
            "365",
            "--max-variants",
            "25",
            "--existing-data-only",
        ]
        captured: list[dict[str, object]] = []

        class _Service:
            def run_research(self, **kwargs):
                captured.append(dict(kwargs))
                return {
                    "base_strategy_id": kwargs["base_strategy_id"],
                    "profile_id": kwargs["profile_id"],
                    "timeframe": kwargs["timeframe"],
                    "baseline_variant_id": "baseline",
                    "variants_generated": 1,
                    "variants_total_including_baseline": 2,
                    "evaluations": [{"variant_id": "baseline"}],
                }

        main_module.StrategyVariantResearchService = _Service
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.StrategyVariantResearchService = original_service
            sys.argv = original_argv

        self.assertEqual([item["timeframe"] for item in captured], ["15Min", "1Hour"])
        self.assertTrue(
            all(item["profile_id"] == "extreme_drop_reversal_watch" for item in captured)
        )
        self.assertTrue(all(item["max_replay_days"] == 365 for item in captured))
        self.assertTrue(all(item["max_variants"] == 25 for item in captured))
        self.assertEqual(stdout.getvalue().count("Strategy Variant Research Run"), 2)

    def test_variant_definition_persistence_and_params_immutability(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config = _sqlite_config(Path(temp_dir) / "ops.sqlite3")
            ledger = UsageLedger(config=config)
            created_at = datetime.now().astimezone()

            stored = ledger.ensure_strategy_variant_definition(
                variant_id="v1",
                base_strategy_id="mean_reversion.snapback",
                profile_id="snapback",
                timeframe="15Min",
                params={"max_movement_pct": -0.2},
                created_at=created_at,
                created_by="test",
                generation_reason="baseline",
                evaluation_status="pending",
            )
            duplicate = ledger.ensure_strategy_variant_definition(
                variant_id="v2",
                base_strategy_id="mean_reversion.snapback",
                profile_id="snapback",
                timeframe="15Min",
                params={"max_movement_pct": -0.2},
                created_at=created_at,
                created_by="test",
                generation_reason="duplicate",
                evaluation_status="pending",
            )
            ledger.update_strategy_variant_definition_status(
                variant_id="v1",
                evaluation_status="evaluated",
                latest_evaluation_at=created_at,
            )

            self.assertEqual(stored["variant_id"], "v1")
            self.assertEqual(stored["base_strategy_id"], "mean_reversion.snapback")
            self.assertEqual(stored["profile_id"], "snapback")
            self.assertEqual(stored["timeframe"], "15Min")
            self.assertEqual(stored["params_json"], {"max_movement_pct": -0.2})
            self.assertEqual(stored["evaluation_status"], "pending")
            self.assertEqual(duplicate["variant_id"], "v1")
            rows = ledger.list_strategy_variant_definitions(base_strategy_id="mean_reversion.snapback")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["params_json"], {"max_movement_pct": -0.2})
            self.assertEqual(rows[0]["evaluation_status"], "evaluated")

    def test_runtime_summary_explains_zero_symbols_with_bars_present(self) -> None:
        report = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        report.config = load_runtime_config()
        summary = report._research_runtime_summary(
            evaluations=[
                {
                    "sample_size": 0,
                    "net_return_after_costs": 0.0,
                    "win_rate": 0.0,
                    "symbols_tested": [],
                    "raw_json": {
                        "diagnostics": {
                            "bars_loaded": 4400,
                            "bars_symbols_seen": 8,
                            "eligible_symbols_after_filters": 3,
                            "data_adequacy": {"zero_decision_reason": "insufficient_crypto_history"},
                        }
                    },
                }
            ],
            base_strategy_id="crypto_research.range_breakout",
            profile_id="range_breakout",
            timeframe="15Min",
        )
        self.assertEqual(summary["symbols_processed"], 8)
        self.assertEqual(summary["bars_read"], 4400)
        self.assertEqual(summary["coverage_symbols_seen"], 8)
        self.assertEqual(summary["eligible_symbols_after_filters"], 3)
        self.assertEqual(summary["symbols_processed_for_strategy"], 0)
        self.assertEqual(
            summary["zero_sample_reason"],
            "coverage_scan_found_bars_but_history_window_was_too_thin_for_range_breakout_replay",
        )
        self.assertEqual(
            summary["history_coverage_reason"],
            "coverage_scan_loaded_bars_but_requested_history_window_remained_insufficient",
        )
        self.assertEqual(summary["no_progress_classification"], "insufficient_history")
        self.assertEqual(summary["next_required_action"], "backfill_or_resample_crypto_15Min_bars")

    def test_runtime_summary_missing_features_requests_feature_action(self) -> None:
        report = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        report.config = load_runtime_config()
        summary = report._research_runtime_summary(
            evaluations=[
                {
                    "sample_size": 0,
                    "net_return_after_costs": 0.0,
                    "win_rate": 0.0,
                    "symbols_tested": [],
                    "raw_json": {
                        "diagnostics": {
                            "bars_loaded": 4400,
                            "eligible_replay_timestamps_count": 12,
                            "observed_candidate_count": 36,
                            "feature_availability": {
                                "vwap": False,
                                "movement_pct": True,
                                "volume_ratio_20": False,
                                "atr_pct_20": False,
                            },
                            "missing_required_fields": ["vwap", "volume_ratio_20", "atr_pct_20"],
                            "data_adequacy": {"zero_decision_reason": "strategy_filters_too_strict"},
                        }
                    },
                }
            ],
            base_strategy_id="crypto_research.liquidation_wick_reclaim",
            profile_id="liquidation_wick_reclaim_confirmed",
            timeframe="15Min",
        )

        self.assertEqual(summary["no_progress_classification"], "missing_required_features")
        self.assertEqual(summary["next_required_action"], "compute_crypto_15Min_vwap_features")
        self.assertEqual(summary["missing_required_fields"], ["atr_pct_20", "volume_ratio_20", "vwap"])

    def test_missing_vwap_is_precise_feature_blocker_not_strict_filter(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = load_runtime_config()
        service.usage_ledger = _FakeVariantLedger()
        service.logger = object()
        profile = service._resolve_profile(
            base_strategy_id="crypto_research.liquidation_wick_reclaim",
            profile_id="liquidation_wick_reclaim",
            timeframe="1Hour",
        )
        required_fields = service._required_fields_for_profile(profile)
        parity = service._empty_feature_parity_check(
            profile=profile,
            timeframe="1Hour",
            required_fields=required_fields,
        )
        candidate = {
            "asset_class": "crypto",
            "symbol": "BTC/USD",
            "movement_pct": -1.2,
            "discovery_score": 4.0,
            "trade_count": 100,
            "close_price": 100.0,
            "volume": 1000,
            "open_price": 102.0,
            "high_price": 103.0,
            "low_price": 98.0,
            "technical_context_ready": True,
            "volume_ratio_20": 2.0,
            "atr_pct_20": 0.5,
        }

        service._update_feature_parity_check(
            feature_parity=parity,
            required_fields=required_fields,
            candidates=[candidate],
        )
        finalized = service._finalize_feature_parity_check(
            feature_parity=parity,
            observed_candidate_count=1,
            generated_signal_count=0,
        )
        zero_reason = service._zero_outcome_reason(
            history={
                "requested_symbols": ["BTC/USD"],
                "supported_windows": [{"checkpoint_minutes": 120}],
                "total_bars": 21,
                "eligible_timestamps": [datetime.now()],
            },
            diagnostics={
                "observed_candidate_count": 1,
                "generated_signal_count": 0,
                "missing_required_fields": finalized["missing_features"],
            },
            outcomes_recorded=0,
        )

        self.assertIn("vwap", finalized["missing_features"])
        self.assertEqual(finalized["missing_features_caused_zero_setups"], "yes")
        self.assertEqual(zero_reason, "blocked_by_missing_replay_feature:vwap")

    def test_replay_technicals_compute_session_vwap_when_store_vwap_missing(self) -> None:
        started = datetime(2026, 6, 13, 8, 0)
        rows = []
        for index in range(21):
            rows.append(
                {
                    "bar_timestamp": started + timedelta(hours=index),
                    "open_price": 100.0 + index,
                    "high_price": 101.0 + index,
                    "low_price": 99.0 + index,
                    "close_price": 100.5 + index,
                    "volume": 1000 + index,
                    "vwap": None,
                }
            )

        context = compute_volatility_breakout_context(bars=rows, lookback_periods=20)

        self.assertTrue(context["technical_context_ready"])
        self.assertIsNotNone(context["vwap"])
        self.assertEqual(context["vwap_source"], "computed_session_typical_price_volume")

    def test_liquidation_wick_reclaim_grid_includes_stage_follow_ons(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = load_runtime_config()
        service.logger = object()
        service.usage_ledger = _FakeVariantLedger()
        profile = service._resolve_profile(
            base_strategy_id="crypto_research.liquidation_wick_reclaim",
            profile_id="liquidation_wick_reclaim",
            timeframe="1Hour",
        )

        specs = service._variant_specs_for_profile(profile)
        reasons = {reason for reason, _overrides in specs}
        params = [overrides for _reason, overrides in specs]

        self.assertIn("reclaim_body_min_035", reasons)
        self.assertTrue(any(item.get("reclaim_mode") == "close_price_reclaim" for item in params))
        self.assertTrue(any(item.get("reclaim_mode") == "partial_reclaim" for item in params))
        self.assertTrue(any(item.get("reclaim_mode") == "wick_midpoint_reclaim" for item in params))
        self.assertTrue(any(item.get("reclaim_mode") == "next_bar_reclaim" for item in params))

    def test_reclaim_zero_stage_creates_follow_on_variants_before_template_rejection(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = load_runtime_config()
        service.logger = object()
        ledger = _FakeVariantLedger()
        service.usage_ledger = ledger
        created_at = datetime.now().astimezone()
        baseline = ledger.ensure_strategy_variant_definition(
            variant_id="baseline",
            base_strategy_id="crypto_research.liquidation_wick_reclaim",
            profile_id="liquidation_wick_reclaim",
            timeframe="1Hour",
            params={
                "min_body_reclaim_ratio": 0.55,
                "min_close_to_high_ratio": 0.7,
                "max_close_below_vwap_pct": 0.2,
                "min_volume_ratio": 1.5,
                "min_atr_pct": 0.35,
                "max_atr_pct": 4.0,
                "min_discovery_score": 3.2,
                "min_trade_count": 1,
                "min_volume_gbp": 50000.0,
                "max_spread_pct": 0.25,
                "stop_loss_pct": 0.02,
                "target_multiple": 2.25,
                "holding_window_minutes": 120,
            },
            created_at=created_at,
            created_by="test",
            generation_reason="baseline_profile",
            evaluation_status="evaluated",
        )
        ledger.record_strategy_variant_evaluation(
            evaluation_id="eval-1",
            variant_id=str(baseline["variant_id"]),
            base_strategy_id="crypto_research.liquidation_wick_reclaim",
            profile_id="liquidation_wick_reclaim",
            timeframe="1Hour",
            replay_id="replay-1",
            dataset_id="bars",
            asset_class="crypto",
            symbols_tested=[],
            sample_size=0,
            gross_return=0.0,
            net_return_after_costs=0.0,
            fees_cost=0.0,
            spread_cost=0.0,
            slippage_cost=0.0,
            win_rate=0.0,
            drawdown=None,
            baseline_variant_id="baseline",
            baseline_strategy_key="crypto_research.liquidation_wick_reclaim/liquidation_wick_reclaim/1Hour",
            baseline_net_return_after_costs=0.0,
            baseline_win_rate=0.0,
            beats_baseline=False,
            beats_thresholds=False,
            recommended_status="evaluated_no_samples",
            evaluated_at=created_at,
            raw={
                "generation_reason": "baseline_profile",
                "params_json": dict(baseline["params_json"]),
                "diagnostics": {
                    "signal_funnel": {
                        "first_zero_stage": "reclaim_condition",
                        "initial_wick_liquidation_condition": 62,
                        "reclaim_condition": 0,
                    },
                    "data_adequacy": {"zero_decision_reason": "strategy_filters_too_strict"},
                },
            },
        )

        plan = service.plan_next_variant_research(
            base_strategy_id="crypto_research.liquidation_wick_reclaim",
            profile_id="liquidation_wick_reclaim",
            timeframe="1Hour",
            max_new_variants=6,
        )

        self.assertEqual(plan["next_automatic_research_action"], "evaluate_new_failure_diagnosis_variants")
        self.assertIn("reclaim_condition_zero_stage", plan["best_failed_variant_failure_reasons"])
        created_params = [item["params_json"] for item in plan["next_variants_selected_or_created"]]
        self.assertTrue(any(float(item.get("min_body_reclaim_ratio", 1.0) or 1.0) < 0.55 for item in created_params))
        self.assertTrue(any(item.get("reclaim_mode") == "close_price_reclaim" for item in created_params))

    def test_reclaim_distribution_and_template_health_wait_for_follow_on_grid(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = load_runtime_config()
        service.logger = object()
        service.usage_ledger = _FakeVariantLedger()
        distribution = service._summarize_initial_condition_distribution(
            [
                {
                    "body_reclaim_ratio": 0.2,
                    "close_reclaim_ratio": 0.6,
                    "lower_wick_pct": 1.1,
                    "atr_pct_20": 0.4,
                    "volume_ratio_20": 1.8,
                    "distance_from_vwap_pct": -0.1,
                },
                {
                    "body_reclaim_ratio": 0.4,
                    "close_reclaim_ratio": 0.8,
                    "lower_wick_pct": 1.7,
                    "atr_pct_20": 0.5,
                    "volume_ratio_20": 2.0,
                    "distance_from_vwap_pct": 0.2,
                },
            ]
        )
        summary = service._filter_stage_follow_on_research_summary(
            evaluations=[
                {
                    "variant_id": "baseline",
                    "sample_size": 0,
                    "raw": {
                        "generation_reason": "baseline_profile",
                        "params_json": {},
                        "diagnostics": {},
                    },
                }
            ],
            base_strategy_id="crypto_research.liquidation_wick_reclaim",
            profile_id="liquidation_wick_reclaim",
            timeframe="1Hour",
            baseline_signal_funnel={"first_zero_stage": "reclaim_condition"},
            replay_coverage={"full_available_history_used": "yes"},
        )

        self.assertEqual(distribution["body_reclaim_ratio"]["median"], 0.3)
        self.assertEqual(distribution["relaxed_threshold_pass_counts"]["body_reclaim_ratio>=0.35"], 1)
        self.assertEqual(
            summary["template_health_result"],
            "reclaim_relaxation_grid_required_before_family_rejection",
        )
        blocker = service._specific_zero_stage_blocker(
            {
                "first_zero_stage": "reclaim_condition",
                "stage_rejection_counts": {
                    "body_reclaim_below_min": 62,
                    "flush_below_min": 149,
                },
            }
        )
        self.assertEqual(blocker, "body_reclaim_below_min")

    def test_runtime_summary_nonzero_samples_route_to_diagnosis(self) -> None:
        report = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        report.config = load_runtime_config()
        summary = report._research_runtime_summary(
            evaluations=[
                {
                    "variant_id": "baseline",
                    "sample_size": 4,
                    "net_return_after_costs": 0.2,
                    "win_rate": 0.5,
                    "drawdown": 0.4,
                    "symbols_tested": ["BTC/USD"],
                    "raw_json": {"diagnostics": {"bars_loaded": 4400, "data_adequacy": {"zero_decision_reason": ""}}},
                },
                {
                    "variant_id": "best",
                    "sample_size": 7,
                    "net_return_after_costs": 0.3,
                    "win_rate": 0.57,
                    "drawdown": 0.35,
                },
            ],
            base_strategy_id="crypto_research.liquidation_wick_reclaim",
            profile_id="liquidation_wick_reclaim_confirmed",
            timeframe="15Min",
        )

        self.assertEqual(summary["no_progress_classification"], "variant_research_not_consumed")
        self.assertEqual(summary["next_required_action"], "send_to_diagnosis")
        self.assertIn("--diagnose-next-best-strategy", summary["next_recommended_command"])

    def test_failed_variant_produces_clear_failure_reasons(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = load_runtime_config()

        reasons = service.explain_variant_failure(
            {
                "sample_size": 3,
                "net_return_after_costs": -0.4,
                "win_rate": 0.2,
                "drawdown": 0.8,
                "target_hit_count": 0,
                "stop_hit_count": 5,
                "time_exit_count": 1,
                "beats_thresholds": False,
                "raw_json": {
                    "diagnostics": {
                        "symbols_with_decisions": ["AAPL"],
                        "data_adequacy": {"zero_decision_reason": ""},
                    }
                },
            }
        )

        self.assertIn("sample_size_too_small", reasons)
        self.assertIn("net_return_below_threshold", reasons)
        self.assertIn("win_rate_below_threshold", reasons)
        self.assertIn("max_drawdown_too_high", reasons)
        self.assertIn("too_many_stop_hits", reasons)
        self.assertIn("concentration_fragility", reasons)
        self.assertIn("score_below_threshold", reasons)

    def test_failure_plan_creates_bounded_follow_on_variants(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = load_runtime_config()
        service.logger = object()
        ledger = _FakeVariantLedger()
        service.usage_ledger = ledger
        created_at = datetime.now().astimezone()
        baseline = ledger.ensure_strategy_variant_definition(
            variant_id="baseline",
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
            params={
                "max_movement_pct": -0.2,
                "min_discovery_score": 4.0,
                "min_trade_count": 5,
                "stop_loss_pct": 0.02,
                "target_multiple": 2.0,
                "holding_window_minutes": 60,
            },
            created_at=created_at,
            created_by="test",
            generation_reason="baseline_profile",
            evaluation_status="evaluated",
        )
        ledger.record_strategy_variant_evaluation(
            evaluation_id="eval-1",
            variant_id=str(baseline["variant_id"]),
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
            replay_id="replay-1",
            dataset_id="bars",
            asset_class="equity",
            symbols_tested=["AAPL"],
            sample_size=2,
            gross_return=-0.3,
            net_return_after_costs=-0.4,
            fees_cost=0.1,
            spread_cost=0.05,
            slippage_cost=0.05,
            win_rate=0.2,
            drawdown=0.7,
            baseline_variant_id="baseline",
            baseline_strategy_key="mean_reversion.snapback/snapback/15Min",
            baseline_net_return_after_costs=-0.4,
            baseline_win_rate=0.2,
            beats_baseline=False,
            beats_thresholds=False,
            recommended_status="evaluated",
            evaluated_at=created_at,
            raw={"diagnostics": {"symbols_with_decisions": ["AAPL"], "data_adequacy": {"zero_decision_reason": ""}}},
        )

        plan = service.plan_next_variant_research(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
            max_new_variants=2,
        )

        self.assertEqual(plan["next_automatic_research_action"], "evaluate_new_failure_diagnosis_variants")
        self.assertEqual(plan["best_failed_variant"]["variant_id"], "baseline")
        self.assertIn("net_return_below_threshold", plan["best_failed_variant_failure_reasons"])
        self.assertLessEqual(len(plan["next_variants_selected_or_created"]), 2)
        self.assertTrue(all(item["created"] for item in plan["next_variants_selected_or_created"]))
        self.assertGreater(len(ledger.definitions), 1)

    def test_near_miss_metadata_creates_win_rate_follow_on_variants(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = load_runtime_config()
        service.logger = object()
        ledger = _FakeVariantLedger()
        service.usage_ledger = ledger
        created_at = datetime.now().astimezone()
        candidate_id = "generated.mean_reversion.snapback.snapback_generated_equity_6ac8a2d355.1Hour.v1"
        metadata = {
            "candidate_id": candidate_id,
            "source_profile_id": "snapback",
            "status": "near_miss_research_candidate",
            "lifecycle_status": "near_miss_research_candidate",
            "research_status": "near_miss_research_candidate",
            "near_miss_diagnostics": {
                "sample_size": 1500,
                "net_return_after_costs": 0.11,
                "win_rate": 0.52,
                "full_available_history_used": "yes",
            },
            "paper_trading_allowed": "no",
            "promotion_policy_state": "unchanged",
        }
        ledger.ensure_strategy_variant_definition(
            variant_id=candidate_id,
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            timeframe="1Hour",
            params={
                "__research_candidate_metadata__": metadata,
                "min_discovery_score": 1.2,
                "min_volume_ratio": 1.3,
                "min_trade_count": 3,
                "stop_loss_pct": 0.02,
                "target_multiple": 2.0,
                "holding_window_minutes": 60,
            },
            created_at=created_at,
            created_by="research_expansion_planner",
            generation_reason="research_expansion_candidate",
            evaluation_status="evaluated",
            notes=json.dumps(metadata),
        )

        plan = service.plan_next_variant_research(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            timeframe="1Hour",
            max_new_variants=6,
        )

        self.assertEqual(plan["next_automatic_research_action"], "evaluate_new_failure_diagnosis_variants")
        self.assertIn("win_rate_below_threshold", plan["best_failed_variant_failure_reasons"])
        created = plan["next_variants_selected_or_created"]
        self.assertGreaterEqual(len(created), 1)
        self.assertTrue(all(item["created"] for item in created))
        self.assertTrue(
            any(
                str(row["generation_reason"]).startswith("win_rate_")
                for row in ledger.definitions
                if row["variant_id"] != candidate_id
            )
        )
        self.assertTrue(
            all(
                "__research_candidate_metadata__" not in dict(row["params_json"])
                for row in ledger.definitions
                if row["variant_id"] != candidate_id
            )
        )

    def test_crypto_research_dip_rebound_safe_variable_params_are_supported(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = load_runtime_config()
        service.usage_ledger = _FakeVariantLedger()
        service.logger = object()

        params = service.safe_variable_params(
            base_strategy_id="crypto_research.dip_rebound",
            profile_id="dip_rebound",
            timeframe="15Min",
        )

        names = {item["name"] for item in params}
        self.assertIn("min_pullback_pct", names)
        self.assertIn("max_pullback_pct", names)
        self.assertIn("holding_window_minutes", names)
        self.assertNotIn("min_expected_net_move_pct", names)

    def test_generated_research_candidate_profile_inherits_supported_baseline(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = load_runtime_config()
        service.logger = object()
        ledger = _FakeVariantLedger()
        service.usage_ledger = ledger
        ledger.ensure_strategy_variant_definition(
            variant_id="generated.crypto_research.range_breakout.range_breakout_wide_signal.15Min.v1",
            base_strategy_id="crypto_research.range_breakout",
            profile_id="range_breakout_wide_signal",
            timeframe="15Min",
            params={
                "min_movement_pct": 0.08,
                "min_discovery_score": 2.5,
                "min_volume_ratio": 1.1,
                "min_atr_pct": 0.18,
                "holding_window_minutes": 90,
                "__research_candidate_metadata__": {
                    "source_profile_id": "range_breakout",
                    "label": "Crypto Research Range Breakout Wide Signal",
                },
            },
            created_at=datetime.now().astimezone(),
            created_by="test",
            generation_reason="research_expansion_candidate",
            evaluation_status="pending",
        )

        profile = service._resolve_profile(
            base_strategy_id="crypto_research.range_breakout",
            profile_id="range_breakout_wide_signal",
            timeframe="15Min",
        )

        self.assertEqual(profile.profile_id, "range_breakout_wide_signal")
        self.assertEqual(profile.label, "Crypto Research Range Breakout Wide Signal")
        self.assertEqual(profile.parameters["min_movement_pct"], 0.08)
        self.assertEqual(profile.parameters["min_volume_ratio"], 1.1)
        self.assertEqual(profile.holding_window_minutes, 90)

    def test_generated_candidate_id_is_recovered_from_persisted_definition(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = load_runtime_config()
        service.logger = object()
        ledger = _FakeVariantLedger()
        service.usage_ledger = ledger
        ledger.ensure_strategy_variant_definition(
            variant_id="generated.crypto_research.range_breakout.range_breakout_wide_signal.15Min.v1",
            base_strategy_id="crypto_research.range_breakout",
            profile_id="range_breakout_wide_signal",
            timeframe="15Min",
            params={
                "__research_candidate_metadata__": {"source_profile_id": "range_breakout"},
            },
            created_at=datetime.now().astimezone(),
            created_by="test",
            generation_reason="research_expansion_candidate",
            evaluation_status="pending",
        )

        candidate_id = service._generated_candidate_id(
            base_strategy_id="crypto_research.range_breakout",
            profile_id="range_breakout_wide_signal",
            timeframe="15Min",
        )

        self.assertEqual(
            candidate_id,
            "generated.crypto_research.range_breakout.range_breakout_wide_signal.15Min.v1",
        )

    def test_generated_candidate_runtime_result_updates_definition_status(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = load_runtime_config()
        service.logger = object()
        ledger = _FakeVariantLedger()
        service.usage_ledger = ledger
        created_at = datetime.now().astimezone()
        ledger.ensure_strategy_variant_definition(
            variant_id="generated.crypto_research.range_breakout.range_breakout_compression_release.1Hour.v1",
            base_strategy_id="crypto_research.range_breakout",
            profile_id="range_breakout_compression_release",
            timeframe="1Hour",
            params={
                "__research_candidate_metadata__": {"source_profile_id": "range_breakout"},
            },
            created_at=created_at,
            created_by="test",
            generation_reason="research_expansion_candidate",
            evaluation_status="pending",
        )

        update = service._persist_generated_candidate_execution_result(
            candidate_id="generated.crypto_research.range_breakout.range_breakout_compression_release.1Hour.v1",
            runtime_summary={
                "variants_evaluated": 16,
                "baseline_sample_size": 0,
                "best_variant_sample_size": 0,
                "runtime_status": "completed",
                "runtime_blocker": "insufficient_crypto_history",
                "zero_sample_reason": "coverage_scan_found_bars_but_history_window_was_too_thin_for_range_breakout_replay",
            },
            variants_generated=15,
            evaluated_rows=[{"evaluated_at": created_at}],
            snapshot_before={"lifecycle_status": "generated_not_evaluated", "evaluation_status": "pending"},
        )

        stored = ledger.list_strategy_variant_definitions()[0]
        notes = json.loads(str(stored.get("notes", "") or "{}"))
        self.assertEqual(update["lifecycle_status_after"], "variant_research_completed")
        self.assertEqual(update["evaluation_status_after"], "evaluated_no_samples")
        self.assertEqual(update["research_status_after"], "insufficient_history_after_variant_research")
        self.assertEqual(stored["evaluation_status"], "evaluated_no_samples")
        self.assertEqual(notes["runtime_blocker"], "insufficient_crypto_history")
        self.assertEqual(notes["generated_candidate_evidence_at"], created_at.isoformat())

    def test_research_reuses_evaluated_baseline_to_consume_pending_variant_slot(self) -> None:
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=_FakeVariantLedger())
        now = datetime.now().astimezone()
        baseline = {
            "variant_id": "baseline-a",
            "base_strategy_id": "mean_reversion.snapback",
            "profile_id": "snapback",
            "timeframe": "15Min",
            "params_json": {
                "max_movement_pct": -0.2,
                "min_discovery_score": 2.0,
                "min_trade_count": 1,
                "stop_loss_pct": 0.01,
                "target_multiple": 2.0,
                "holding_window_minutes": 60,
            },
            "generation_reason": "baseline_profile",
            "created_at": now,
            "enabled": False,
        }
        pending = {
            **baseline,
            "variant_id": "pending-a",
            "params_json": {**baseline["params_json"], "min_expected_net_move_pct": 0.5},
            "generation_reason": "cost_aware_expected_move_050",
            "parent_variant_id": "baseline-a",
        }
        service.usage_ledger.definitions = [baseline, pending]
        service.usage_ledger.evaluations = [
            {
                "evaluation_id": "baseline-eval",
                "variant_id": "baseline-a",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "15Min",
                "replay_id": "baseline-replay",
                "dataset_id": "test",
                "asset_class": "equity",
                "symbols_tested": ["AAPL", "MSFT"],
                "sample_size": 20,
                "gross_return": 0.1,
                "net_return_after_costs": 0.1,
                "fees_cost": 0.0,
                "spread_cost": 0.0,
                "slippage_cost": 0.0,
                "win_rate": 0.5,
                "drawdown": 0.1,
                "beats_thresholds": False,
                "recommended_status": "evaluated",
                "evaluated_at": now,
                "raw_json": {
                    "diagnostics": {
                        "data_adequacy": {"zero_decision_reason": ""},
                        "symbols_with_decisions": ["AAPL", "MSFT"],
                        "bars_loaded": 100,
                    }
                },
            }
        ]
        service._ensure_variants = lambda **_kwargs: [baseline, pending]  # type: ignore[method-assign]
        evaluated: list[str] = []

        def _fake_evaluate_variant(**kwargs):
            variant = kwargs["variant"]
            evaluated.append(str(variant["variant_id"]))
            return {
                "raw": {
                    "variant_id": variant["variant_id"],
                    "generation_reason": variant["generation_reason"],
                    "params_json": dict(variant["params_json"]),
                    "sample_size": 12,
                    "symbols_tested": ["AAPL", "MSFT"],
                    "candidates_evaluated": 12,
                    "proposals_created": 12,
                    "target_hit_count": 6,
                    "stop_hit_count": 3,
                    "time_exit_count": 3,
                    "diagnostics": {
                        "data_adequacy": {"zero_decision_reason": ""},
                        "symbols_with_decisions": ["AAPL", "MSFT"],
                        "bars_loaded": 100,
                    },
                },
                "variant_id": variant["variant_id"],
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "15Min",
                "replay_id": "pending-replay",
                "dataset_id": "test",
                "asset_class": "equity",
                "symbols_tested": ["AAPL", "MSFT"],
                "sample_size": 12,
                "gross_return": 0.2,
                "net_return_after_costs": 0.2,
                "fees_cost": 0.0,
                "spread_cost": 0.0,
                "slippage_cost": 0.0,
                "win_rate": 0.6,
                "drawdown": 0.1,
                "target_hit_count": 6,
                "stop_hit_count": 3,
                "time_exit_count": 3,
                "candidates_evaluated": 12,
                "proposals_created": 12,
                "evaluated_at": now,
            }

        service._evaluate_variant = _fake_evaluate_variant  # type: ignore[method-assign]

        result = service.run_research(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
            max_variants=1,
        )

        self.assertEqual(evaluated, ["pending-a"])
        self.assertEqual(result["variant_selection_diagnostics"]["baseline_reused_from_latest_evaluation"], "yes")
        self.assertEqual(
            [item["variant_id"] for item in result["pending_variants_selected"]],
            ["pending-a"],
        )
        self.assertEqual(result["pending_variants_skipped"], [])
        self.assertEqual(result["pending_variants_marked_evaluated_this_run"], ["pending-a"])
        stored = next(row for row in service.usage_ledger.definitions if row["variant_id"] == "pending-a")
        self.assertEqual(stored["evaluation_status"], "evaluated")

    def test_pending_persisted_rows_ignore_terminal_definition_status_without_evaluation_row(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = _service_config()
        service.usage_ledger = _FakeVariantLedger()
        service.logger = object()
        terminal = {
            "variant_id": "generated.mean_reversion.snapback.generated.1Hour.v1",
            "evaluation_status": "evaluated",
            "latest_evaluation_at": datetime.now().astimezone(),
            "params_json": {
                "__research_candidate_metadata__": {
                    "source_profile_id": "snapback",
                }
            },
        }
        pending = {
            "variant_id": "mean_reversion.snapback:generated:1Hour:child",
            "evaluation_status": "pending",
            "latest_evaluation_at": None,
            "params_json": {},
        }

        rows = service._pending_persisted_variant_rows(
            definitions=[terminal, pending],
            latest_by_variant={},
        )

        self.assertEqual([row["variant_id"] for row in rows], [pending["variant_id"]])

    def test_pending_selection_diagnostics_separate_queued_from_attempted(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = _service_config()
        service.usage_ledger = _FakeVariantLedger()
        service.logger = object()
        pending = [
            {
                "variant_id": "pending-a",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "1Hour",
                "params_json": {},
                "generation_reason": "follow_on",
                "enabled": False,
            },
            {
                "variant_id": "pending-b",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "1Hour",
                "params_json": {},
                "generation_reason": "follow_on",
                "enabled": False,
            },
        ]

        diagnostics = service._pending_variant_selection_diagnostics(
            pending_before=pending,
            variants_selected=pending,
            pending_selected_ids={"pending-a", "pending-b"},
            pending_skip_reasons={"pending-b": "runtime_budget_exhausted_before_evaluation"},
            evaluated_this_run_ids={"pending-a"},
            marked_evaluated_ids={"pending-a"},
            baseline_reused_from_latest_evaluation="yes",
        )

        self.assertEqual(
            [item["variant_id"] for item in diagnostics["pending_variants_queued_for_this_run"]],
            ["pending-a", "pending-b"],
        )
        self.assertEqual(
            [item["variant_id"] for item in diagnostics["pending_variants_selected_for_this_run"]],
            ["pending-a"],
        )
        self.assertEqual(
            [item["variant_id"] for item in diagnostics["pending_variants_queued_but_not_evaluated"]],
            ["pending-b"],
        )
        self.assertEqual(
            diagnostics["pending_variants_queued_but_not_evaluated"][0]["skip_reason"],
            "runtime_budget_exhausted",
        )
        self.assertEqual(diagnostics["estimated_remaining_pending_count"], 1)

    def test_crypto_research_dip_rebound_variant_specs_are_supported(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = load_runtime_config()
        service.usage_ledger = _FakeVariantLedger()
        service.logger = object()
        profile = service._resolve_profile(
            base_strategy_id="crypto_research.dip_rebound",
            profile_id="dip_rebound",
            timeframe="15Min",
        )

        specs = service._variant_specs_for_profile(profile)
        spec_names = {name for name, _changes in specs}

        self.assertIn("shallower_entry_020", spec_names)
        self.assertIn("deeper_max_pullback_300", spec_names)
        self.assertIn("wider_stop_115_tp_220", spec_names)
        self.assertIn("tighter_stop_090_tp_180", spec_names)
        self.assertIn("holding_window_1440", spec_names)

    def test_crypto_pullback_extreme_variants_are_local_one_param_neighbours(self) -> None:
        service = StrategyVariantResearchService.__new__(StrategyVariantResearchService)
        service.config = load_runtime_config()
        service.usage_ledger = _FakeVariantLedger()
        service.logger = object()
        profile = service._resolve_profile(
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
        )

        specs = service._variant_specs_for_profile(profile)
        spec_by_name = {name: changes for name, changes in specs}

        self.assertTrue(all(len(changes) == 1 for changes in spec_by_name.values()))
        self.assertIn("local_max_pullback_tighter_900", spec_by_name)
        self.assertIn("local_max_pullback_tighter_800", spec_by_name)
        self.assertIn("local_max_pullback_looser_1100", spec_by_name)
        self.assertIn("local_min_pullback_looser_090", spec_by_name)
        self.assertIn("local_min_pullback_tighter_110", spec_by_name)
        self.assertNotIn("deeper_pullback_200", spec_by_name)
        self.assertNotIn("tighter_pullback_150", spec_by_name)
        self.assertGreaterEqual(
            spec_by_name["local_max_pullback_tighter_800"]["max_pullback_pct"],
            profile.parameters["min_pullback_pct"] + 0.25,
        )

    def test_evaluation_persistence_stores_separate_rows(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config = _sqlite_config(Path(temp_dir) / "ops.sqlite3")
            ledger = UsageLedger(config=config)
            created_at = datetime.now().astimezone()
            ledger.ensure_strategy_variant_definition(
                variant_id="v1",
                base_strategy_id="mean_reversion.snapback",
                profile_id="snapback",
                timeframe="15Min",
                params={"max_movement_pct": -0.2},
                created_at=created_at,
                created_by="test",
                generation_reason="baseline",
            )

            for idx in range(2):
                ledger.record_strategy_variant_evaluation(
                    evaluation_id=f"e{idx}",
                    variant_id="v1",
                    base_strategy_id="mean_reversion.snapback",
                    profile_id="snapback",
                    timeframe="15Min",
                    replay_id=f"r{idx}",
                    dataset_id="bars",
                    asset_class="equity",
                    symbols_tested=["AAPL", "MSFT"],
                    sample_size=5 + idx,
                    gross_return=1.0,
                    net_return_after_costs=0.8,
                    fees_cost=0.1,
                    spread_cost=0.05,
                    slippage_cost=0.05,
                    win_rate=0.6,
                    drawdown=0.3,
                    baseline_variant_id="v1",
                    baseline_strategy_key="mean_reversion.snapback/snapback/15Min",
                    baseline_net_return_after_costs=0.8,
                    baseline_win_rate=0.6,
                    beats_baseline=False,
                    beats_thresholds=False,
                    recommended_status="evaluated",
                    evaluated_at=created_at,
                )
            rows = ledger.list_strategy_variant_evaluations(variant_id="v1")
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["variant_id"], "v1")
            self.assertEqual(rows[0]["symbols_tested"], ["AAPL", "MSFT"])
            self.assertIn("net_return_after_costs", rows[0])
            self.assertIn("win_rate", rows[0])
            self.assertIn("sample_size", rows[0])
            self.assertIn("fees_cost", rows[0])

    def test_evaluations_are_stored_separately_by_timeframe(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config = _sqlite_config(Path(temp_dir) / "ops.sqlite3")
            ledger = UsageLedger(config=config)
            created_at = datetime.now().astimezone()
            for timeframe in ("15Min", "1Hour"):
                ledger.ensure_strategy_variant_definition(
                    variant_id=f"baseline-{timeframe}",
                    base_strategy_id="mean_reversion.snapback",
                    profile_id="snapback",
                    timeframe=timeframe,
                    params={"max_movement_pct": -0.2},
                    created_at=created_at,
                    created_by="test",
                    generation_reason="baseline_profile",
                )
                ledger.record_strategy_variant_evaluation(
                    evaluation_id=f"eval-{timeframe}",
                    variant_id=f"baseline-{timeframe}",
                    base_strategy_id="mean_reversion.snapback",
                    profile_id="snapback",
                    timeframe=timeframe,
                    replay_id=f"replay-{timeframe}",
                    dataset_id=f"historical_equity_bars:{timeframe}:5d",
                    asset_class="equity",
                    symbols_tested=["AAPL"],
                    sample_size=5,
                    gross_return=1.0,
                    net_return_after_costs=0.8 if timeframe == "15Min" else 1.1,
                    fees_cost=0.1,
                    spread_cost=0.05,
                    slippage_cost=0.05,
                    win_rate=0.6,
                    drawdown=0.3,
                    baseline_variant_id=f"baseline-{timeframe}",
                    baseline_strategy_key=f"mean_reversion.snapback/snapback/{timeframe}",
                    baseline_net_return_after_costs=0.8,
                    baseline_win_rate=0.6,
                    beats_baseline=False,
                    beats_thresholds=False,
                    recommended_status="evaluated",
                    evaluated_at=created_at,
                )
            rows_15 = ledger.list_strategy_variant_evaluations(
                base_strategy_id="mean_reversion.snapback",
                profile_id="snapback",
                timeframe="15Min",
            )
            rows_1h = ledger.list_strategy_variant_evaluations(
                base_strategy_id="mean_reversion.snapback",
                profile_id="snapback",
                timeframe="1Hour",
            )
            self.assertEqual(len(rows_15), 1)
            self.assertEqual(len(rows_1h), 1)
            self.assertEqual(rows_15[0]["timeframe"], "15Min")
            self.assertEqual(rows_1h[0]["timeframe"], "1Hour")

    def test_crypto_momentum_safe_params_and_history_source_are_strategy_aware(self) -> None:
        captured = {}

        class _Ledger(_FakeVariantLedger):
            def list_historical_bars(self, **kwargs):
                captured.update(kwargs)
                return []

        config = _service_config()
        service = StrategyVariantResearchService(config=config, usage_ledger=_Ledger())
        params = service.safe_variable_params(
            base_strategy_id="crypto_momentum.trend",
            profile_id="trend",
            timeframe="15Min",
        )
        names = {item["name"] for item in params}
        self.assertIn("min_movement_pct", names)
        self.assertNotIn("min_expected_net_move_pct", names)
        profile = service._resolve_profile(
            base_strategy_id="crypto_momentum.trend",
            profile_id="trend",
            timeframe="15Min",
        )

    def test_bounded_diagnosis_limits_symbols_from_coverage(self) -> None:
        captured: dict[str, object] = {}
        coverage_calls: list[dict[str, object]] = []

        class _Ledger(_FakeVariantLedger):
            def summarize_historical_bar_coverage(self, **kwargs):
                coverage_calls.append(dict(kwargs))
                now = datetime.now().astimezone()
                return [
                    {
                        "symbol": "MSFT",
                        "row_count": 120,
                        "earliest_bar_timestamp": now - timedelta(days=5),
                        "latest_bar_timestamp": now,
                    },
                    {
                        "symbol": "AAPL",
                        "row_count": 110,
                        "earliest_bar_timestamp": now - timedelta(days=5),
                        "latest_bar_timestamp": now - timedelta(minutes=15),
                    },
                    {
                        "symbol": "TSLA",
                        "row_count": 90,
                        "earliest_bar_timestamp": now - timedelta(days=5),
                        "latest_bar_timestamp": now - timedelta(minutes=30),
                    },
                ]

            def list_historical_bars(self, **kwargs):
                captured.update(kwargs)
                return []

        config = _service_config()
        config.diagnosis_replay_symbol_limit = 2
        service = StrategyVariantResearchService(config=config, usage_ledger=_Ledger())
        profile = service._resolve_profile(
            base_strategy_id="liquidity_probe.steady_flow",
            profile_id="steady_flow",
            timeframe="15Min",
        )

        service._load_variant_history(
            profile=profile,
            timeframe="15Min",
            bounded_diagnosis=True,
        )

        self.assertEqual(captured["symbols"], ["MSFT", "AAPL"])
        self.assertEqual(coverage_calls[0]["asset_class"], "equity")

    def test_crypto_targeted_history_uses_crypto_coverage_and_bounded_bar_limits(self) -> None:
        captured: dict[str, object] = {}
        coverage_calls: list[dict[str, object]] = []

        class _Ledger(_FakeVariantLedger):
            def summarize_historical_bar_coverage(self, **kwargs):
                coverage_calls.append(dict(kwargs))
                now = datetime.now().astimezone()
                return [
                    {
                        "symbol": "SOL/USD",
                        "row_count": 800,
                        "earliest_bar_timestamp": now - timedelta(days=5),
                        "latest_bar_timestamp": now,
                    },
                    {
                        "symbol": "BTC/USD",
                        "row_count": 900,
                        "earliest_bar_timestamp": now - timedelta(days=5),
                        "latest_bar_timestamp": now - timedelta(minutes=15),
                    },
                ]

            def list_historical_bars(self, **kwargs):
                captured.update(kwargs)
                return []

        config = _service_config()
        config.strategy_variant_research_symbol_limit = 1
        config.strategy_variant_research_max_bars_per_symbol = 50
        service = StrategyVariantResearchService(config=config, usage_ledger=_Ledger())
        profile = service._resolve_profile(
            base_strategy_id="crypto_research.range_breakout",
            profile_id="range_breakout",
            timeframe="15Min",
        )

        service._load_variant_history(profile=profile, timeframe="15Min")

        self.assertEqual(coverage_calls[0]["asset_class"], "crypto")
        self.assertEqual(captured["symbols"], ["SOL/USD"])
        self.assertGreater(int(captured["per_symbol_limit"]), 50)
        self.assertEqual(captured["limit"], captured["per_symbol_limit"])

    def test_crypto_research_history_budget_expands_to_full_1hour_replay_window(self) -> None:
        captured: dict[str, object] = {}

        class _Ledger(_FakeVariantLedger):
            def summarize_historical_bar_coverage(self, **_kwargs):
                now = datetime.now().astimezone()
                return [
                    {
                        "symbol": "BTC/USD",
                        "row_count": 9000,
                        "earliest_bar_timestamp": now - timedelta(days=365),
                        "latest_bar_timestamp": now,
                    }
                ]

            def list_historical_bars(self, **kwargs):
                captured.update(kwargs)
                return []

        config = _service_config()
        config.historical_replay_default_days = 365
        config.strategy_variant_research_symbol_limit = 1
        config.strategy_variant_research_max_bars_per_symbol = 400
        service = StrategyVariantResearchService(config=config, usage_ledger=_Ledger())
        profile = service._resolve_profile(
            base_strategy_id="crypto_research.range_breakout",
            profile_id="range_breakout",
            timeframe="1Hour",
        )

        history = service._load_variant_history(profile=profile, timeframe="1Hour")

        self.assertGreater(int(captured["per_symbol_limit"]), 400)
        self.assertEqual(captured["limit"], captured["per_symbol_limit"])
        self.assertEqual(history["required_bars_per_symbol"], int(captured["per_symbol_limit"]))
        self.assertEqual(history["configured_max_bars_per_symbol"], 400)

    def test_run_research_reuses_one_history_load_across_variants(self) -> None:
        class _Ledger(_FakeVariantLedger):
            def __init__(self) -> None:
                super().__init__()
                self.list_calls = 0

            def summarize_historical_bar_coverage(self, **_kwargs):
                now = datetime.now().astimezone()
                return [
                    {
                        "symbol": "AAPL",
                        "row_count": 100,
                        "earliest_bar_timestamp": now - timedelta(days=5),
                        "latest_bar_timestamp": now,
                    }
                ]

            def list_historical_bars(self, **_kwargs):
                self.list_calls += 1
                return []

        ledger = _Ledger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)
        result = service.run_research(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
        )

        self.assertEqual(ledger.list_calls, 1)
        self.assertEqual(result["runtime_status"], "completed")

    def test_runtime_blocked_history_returns_safe_data_adequacy(self) -> None:
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=_FakeVariantLedger())
        profile = service._resolve_profile(
            base_strategy_id="liquidity_probe.steady_flow",
            profile_id="steady_flow",
            timeframe="15Min",
        )

        history = service._runtime_blocked_history(
            profile=profile,
            timeframe="15Min",
            requested_start_at=datetime.now().astimezone() - timedelta(days=1),
            requested_end_at=datetime.now().astimezone(),
            requested_symbols=["AAPL"],
            runtime_blocker="historical_bar_read_timeout",
        )
        adequacy = service._build_data_adequacy(
            profile=profile,
            timeframe="15Min",
            history=history,
            generated_signal_count=0,
            generated_proposal_count=0,
            usable_decision_count=0,
        )

        self.assertEqual(adequacy["zero_decision_reason"], "historical_bar_read_timeout")

    def test_runtime_blocked_run_returns_specific_next_action_for_range_breakout(self) -> None:
        class _Ledger(_FakeVariantLedger):
            def summarize_historical_bar_coverage(self, **_kwargs):
                now = datetime.now().astimezone()
                return [
                    {
                        "symbol": "BTC/USD",
                        "row_count": 500,
                        "earliest_bar_timestamp": now - timedelta(days=5),
                        "latest_bar_timestamp": now,
                    }
                ]

            def list_historical_bars(self, **_kwargs):
                raise TimeoutError("canceling statement due to lock timeout")

        ledger = _Ledger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)
        result = service.run_research(
            base_strategy_id="crypto_research.range_breakout",
            profile_id="range_breakout",
            timeframe="15Min",
        )

        self.assertEqual(result["runtime_status"], "runtime_blocked")
        self.assertEqual(result["runtime_blocker"], "historical_bar_read_timeout")
        self.assertEqual(result["coverage_status"], "coverage_unproven")
        self.assertEqual(result["needs_replay_after_dataset_precompute"], "yes")
        self.assertEqual(result["next_required_action"], "precompute_specific_range_breakout_15Min_replay_cache")
        self.assertTrue(ledger.evaluations)
        self.assertTrue(
            all(row["recommended_status"] == "runtime_blocked" for row in ledger.evaluations)
        )
        first_raw = dict(ledger.evaluations[0]["raw"])
        diagnostics = dict(first_raw["diagnostics"])
        self.assertEqual(diagnostics["coverage_status"], "coverage_unproven")
        self.assertEqual(diagnostics["needs_replay_after_dataset_precompute"], "yes")

    def test_crypto_only_variant_history_filters_explicit_equity_symbols_for_all_crypto_profiles(self) -> None:
        captured_calls: list[dict[str, object]] = []

        class _Ledger(_FakeVariantLedger):
            def list_historical_bars(self, **kwargs):
                captured_calls.append(dict(kwargs))
                return []

        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=_Ledger())
        targets = [
            ("crypto_momentum.trend", "trend"),
            ("crypto_pullback.downside_reversal_watch", "downside_reversal_watch"),
            ("crypto_research.range_breakout", "range_breakout"),
            ("crypto_research.dip_rebound", "dip_rebound"),
        ]

        for base_strategy_id, profile_id in targets:
            profile = service._resolve_profile(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe="15Min",
            )
            history = service._load_variant_history(
                profile=profile,
                timeframe="15Min",
                symbols=["AAPL", "NVDA", "BTC/USD", "SOL/USD"],
                skip_coverage_scan=True,
            )
            self.assertEqual(history["asset_class_filter"], "crypto")
            self.assertTrue(history["requested_symbols"])
            self.assertTrue(all("/USD" in symbol for symbol in history["requested_symbols"]))
            self.assertNotIn("AAPL", history["requested_symbols"])
            self.assertNotIn("NVDA", history["requested_symbols"])

        self.assertEqual(len(captured_calls), 4)
        for call in captured_calls:
            self.assertEqual(call["sources"], ["alpaca_crypto_data"])
            self.assertNotIn("AAPL", call["symbols"])
            self.assertNotIn("NVDA", call["symbols"])
            self.assertTrue(call["symbols"])
            self.assertTrue(all("/USD" in symbol for symbol in call["symbols"]))

    def test_resolve_profile_accepts_1hour_for_research_only_replay(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)
        profile = service._resolve_profile(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="1Hour",
        )
        self.assertEqual(profile.strategy_id, "mean_reversion.snapback")
        self.assertEqual(profile.profile_id, "snapback")

    def test_resolve_profile_accepts_crypto_pullback_family_alias(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)
        profile = service._resolve_profile(
            base_strategy_id="crypto_pullback",
            profile_id="downside_reversal_watch",
            timeframe="1Day",
        )
        self.assertEqual(profile.family, "crypto_pullback")
        self.assertEqual(profile.strategy_id, "crypto_pullback.downside_reversal_watch")
        self.assertEqual(profile.profile_id, "downside_reversal_watch")

    def test_resolve_profile_accepts_crypto_pullback_extreme_regime(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)
        profile = service._resolve_profile(
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
        )
        self.assertEqual(profile.family, "crypto_pullback")
        self.assertEqual(profile.strategy_id, "crypto_pullback.extreme_drop_reversal_watch")
        self.assertEqual(profile.profile_id, "extreme_drop_reversal_watch")
        self.assertFalse(profile.parameters["paper_allowed"])
        self.assertTrue(profile.parameters["research_only"])

    def test_variant_generation_is_bounded_and_deduplicated(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)
        variants = service._ensure_variants(
            profile=service._resolve_profile(
                base_strategy_id="mean_reversion.snapback",
                profile_id="snapback",
                timeframe="15Min",
            ),
            persisted_base_strategy_id="mean_reversion.snapback",
            timeframe="15Min",
            created_at=datetime.now().astimezone(),
            created_by="test",
        )
        self.assertEqual(len(variants), 16)
        self.assertTrue(all(item["base_strategy_id"] == "mean_reversion.snapback" for item in variants))
        params = [str(item["params_json"]) for item in variants]
        self.assertEqual(len(params), len(set(params)))
        self.assertNotIn("min_expected_net_move_pct", variants[0]["params_json"])
        self.assertEqual(
            len(
                [
                    item
                    for item in variants
                    if float(item["params_json"].get("min_expected_net_move_pct", 0.0) or 0.0) > 0.0
                ]
            ),
            6,
        )
        self.assertEqual(
            len(
                [
                    item
                    for item in variants
                    if int(item["params_json"].get("holding_window_minutes", 0) or 0) > 0
                ]
            ),
            3,
        )

    def test_run_research_persists_baseline_variants_and_evaluations(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)

        def _fake_evaluate_variant(*, profile, variant, persisted_base_strategy_id=None, timeframe, replay_id, **_kwargs):
            _ = (profile, timeframe, replay_id)
            score = 12.5 if variant["generation_reason"] == "deeper_pullback_020" else 3.0
            win_rate = 0.58 if variant["generation_reason"] == "deeper_pullback_020" else 0.5
            sample_size = 60 if variant["generation_reason"] == "deeper_pullback_020" else 55
            return {
                "variant_id": variant["variant_id"],
                "base_strategy_id": persisted_base_strategy_id or variant["base_strategy_id"],
                "profile_id": variant["profile_id"],
                "timeframe": variant["timeframe"],
                "replay_id": replay_id,
                "dataset_id": "bars",
                "asset_class": "equity",
                "symbols_tested": ["AAPL", "MSFT"],
                "sample_size": sample_size,
                "gross_return": score + 0.2,
                "net_return_after_costs": score,
                "gross_positive_net_negative_count": 4,
                "average_winner": 1.2,
                "average_loser": -0.8,
                "fees_cost": 0.1,
                "spread_cost": 0.05,
                "slippage_cost": 0.05,
                "win_rate": win_rate,
                "drawdown": 2.0,
                "evaluated_at": datetime.now().astimezone(),
                "raw": {
                    "variant_id": variant["variant_id"],
                    "diagnostics": {
                        "params_hash": service._params_hash(dict(variant["params_json"])),
                        "generated_signal_count": sample_size,
                        "generated_proposal_count": sample_size,
                        "usable_decision_count": sample_size,
                        "rejected_by_param_filter_count": 0,
                        "decision_set_hash": f"hash-{variant['variant_id']}",
                        "symbols_with_decisions": ["AAPL", "MSFT"],
                        "first_decision_fingerprint": "first",
                    },
                    "target_hit_count": 10,
                    "stop_hit_count": 20,
                    "time_exit_count": 30,
                },
            }

        service._evaluate_variant = _fake_evaluate_variant
        result = service.run_research(base_strategy_id="mean_reversion.snapback", profile_id="snapback")

        self.assertEqual(result["baseline_variant_id"], ledger.definitions[0]["variant_id"])
        self.assertEqual(len(ledger.definitions), 16)
        self.assertEqual(len(ledger.evaluations), 16)
        self.assertEqual(ledger.definitions[0]["generation_reason"], "baseline_profile")
        self.assertIn(
            "paper_candidate_requires_manual_approval",
            {str(item["recommended_status"]) for item in ledger.evaluations},
        )
        self.assertIn("diagnostics", ledger.evaluations[0]["raw"])
        self.assertIn("params_hash", ledger.evaluations[0]["raw"]["diagnostics"])

    def test_crypto_pullback_1day_run_is_supported_and_persists_family_key(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)

        def _fake_evaluate_variant(*, profile, variant, persisted_base_strategy_id, timeframe, replay_id, **_kwargs):
            _ = (profile, timeframe, replay_id)
            return {
                "variant_id": variant["variant_id"],
                "base_strategy_id": persisted_base_strategy_id,
                "profile_id": variant["profile_id"],
                "timeframe": variant["timeframe"],
                "replay_id": replay_id,
                "dataset_id": "historical_crypto_bars:1Day:5d",
                "asset_class": "crypto",
                "symbols_tested": ["BTC/USD", "ETH/USD"],
                "sample_size": 0,
                "gross_return": 0.0,
                "net_return_after_costs": 0.0,
                "gross_positive_net_negative_count": 0,
                "average_winner": 0.0,
                "average_loser": 0.0,
                "fees_cost": 0.0,
                "spread_cost": 0.0,
                "slippage_cost": 0.0,
                "win_rate": 0.0,
                "drawdown": None,
                "evaluated_at": datetime.now().astimezone(),
                "raw": {
                    "variant_id": variant["variant_id"],
                    "diagnostics": {
                        "params_hash": service._params_hash(dict(variant["params_json"])),
                        "generated_signal_count": 0,
                        "generated_proposal_count": 0,
                        "usable_decision_count": 0,
                        "rejected_by_param_filter_count": 3,
                        "decision_set_hash": "",
                        "symbols_with_decisions": [],
                        "first_decision_fingerprint": "",
                        "data_adequacy": {
                            "dataset_id": "historical_crypto_bars:1Day:5d",
                            "timeframe": "1Day",
                            "days_covered": 2.0,
                            "symbols_covered": ["BTC/USD", "ETH/USD"],
                            "total_bars": 8,
                            "eligible_signal_count": 0,
                            "generated_proposal_count": 0,
                            "usable_decision_count": 0,
                            "zero_decision_reason": "insufficient_crypto_history",
                        },
                    },
                },
            }

        service._evaluate_variant = _fake_evaluate_variant
        result = service.run_research(
            base_strategy_id="crypto_pullback",
            profile_id="downside_reversal_watch",
            timeframe="1Day",
        )

        self.assertEqual(result["base_strategy_id"], "crypto_pullback")
        self.assertTrue(ledger.evaluations)
        self.assertTrue(all(row["base_strategy_id"] == "crypto_pullback" for row in ledger.evaluations))
        self.assertEqual(
            ledger.evaluations[0]["baseline_strategy_key"],
            "crypto_pullback/downside_reversal_watch/1Day",
        )

    def test_build_data_adequacy_populates_zero_decision_reason(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)
        profile = service._resolve_profile(
            base_strategy_id="crypto_pullback",
            profile_id="downside_reversal_watch",
            timeframe="1Day",
        )
        adequacy = service._build_data_adequacy(
            profile=profile,
            timeframe="1Day",
            history={
                "dataset_id": "historical_crypto_bars:1Day:5d",
                "requested_start_at": datetime(2026, 6, 1).astimezone(),
                "requested_end_at": datetime(2026, 6, 6).astimezone(),
                "earliest_bar_timestamp": datetime(2026, 6, 4).astimezone(),
                "latest_bar_timestamp": datetime(2026, 6, 5).astimezone(),
                "eligible_timestamps": [datetime(2026, 6, 5).astimezone()],
                "total_bars": 4,
                "symbols_covered": ["BTC/USD"],
                "requested_symbols": ["BTC/USD", "ETH/USD"],
            },
            generated_signal_count=0,
            generated_proposal_count=0,
            usable_decision_count=0,
        )
        self.assertEqual(adequacy["dataset_id"], "historical_crypto_bars:1Day:5d")
        self.assertEqual(adequacy["zero_decision_reason"], "insufficient_crypto_history")

    def test_rerun_appends_evaluations_without_overwriting_params(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)

        def _fake_evaluate_variant(*, profile, variant, persisted_base_strategy_id=None, timeframe, replay_id, **_kwargs):
            _ = (profile, timeframe, replay_id)
            return {
                "variant_id": variant["variant_id"],
                "base_strategy_id": persisted_base_strategy_id or variant["base_strategy_id"],
                "profile_id": variant["profile_id"],
                "timeframe": variant["timeframe"],
                "replay_id": replay_id,
                "dataset_id": "bars",
                "asset_class": "equity",
                "symbols_tested": ["AAPL"],
                "sample_size": 55,
                "gross_return": 3.2,
                "net_return_after_costs": 3.0,
                "gross_positive_net_negative_count": 4,
                "average_winner": 1.2,
                "average_loser": -0.8,
                "fees_cost": 0.1,
                "spread_cost": 0.05,
                "slippage_cost": 0.05,
                "win_rate": 0.5,
                "drawdown": 2.1,
                "evaluated_at": datetime.now().astimezone(),
                "raw": {"variant_id": variant["variant_id"]},
            }

        service._evaluate_variant = _fake_evaluate_variant
        service.run_research(base_strategy_id="mean_reversion.snapback", profile_id="snapback")
        first_params = {row["variant_id"]: dict(row["params_json"]) for row in ledger.definitions}
        service.run_research(base_strategy_id="mean_reversion.snapback", profile_id="snapback")

        self.assertEqual(len(ledger.definitions), 16)
        self.assertEqual(len(ledger.evaluations), 32)
        self.assertEqual(first_params, {row["variant_id"]: dict(row["params_json"]) for row in ledger.definitions})

    def test_baseline_comparison_and_safety_recommendations(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)
        baseline_variant = {
            "variant_id": "baseline",
            "base_strategy_id": "mean_reversion.snapback",
            "profile_id": "snapback",
            "timeframe": "15Min",
        }
        baseline = {
            "variant_id": "baseline",
            "net_return_after_costs": 3.2,
            "win_rate": 0.56,
        }
        worse = service._finalize_evaluation(
            evaluation={
                "variant_id": "worse",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "15Min",
                "replay_id": "r1",
                "sample_size": 80,
                "net_return_after_costs": 1.0,
                "win_rate": 0.58,
                "evaluated_at": datetime.now().astimezone(),
            },
            variant=baseline_variant | {"generation_reason": "grid"},
            baseline=baseline,
        )
        beats_threshold_only = service._finalize_evaluation(
            evaluation={
                "variant_id": "threshold_only",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "15Min",
                "replay_id": "r2",
                "sample_size": 80,
                "net_return_after_costs": 12.0,
                "win_rate": 0.60,
                "evaluated_at": datetime.now().astimezone(),
            },
            variant=baseline_variant | {"generation_reason": "grid"},
            baseline={**baseline, "net_return_after_costs": 13.0, "win_rate": 0.60},
        )
        winner = service._finalize_evaluation(
            evaluation={
                "variant_id": "winner",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "15Min",
                "replay_id": "r3",
                "sample_size": 80,
                "net_return_after_costs": 14.0,
                "win_rate": 0.61,
                "evaluated_at": datetime.now().astimezone(),
            },
            variant=baseline_variant | {"generation_reason": "grid"},
            baseline=baseline,
        )
        self.assertEqual(worse["recommended_status"], "evaluated")
        self.assertEqual(beats_threshold_only["recommended_status"], "evaluated")
        self.assertEqual(winner["recommended_status"], "paper_candidate_requires_manual_approval")
        self.assertNotEqual(winner["recommended_status"], "live_candidate")
        self.assertNotEqual(winner["recommended_status"], "approved_for_paper")

    def test_report_renders_read_only_safety_statement(self) -> None:
        ledger = _FakeVariantLedger()
        now = datetime.now().astimezone()
        ledger.definitions = [
            {
                "variant_id": "baseline",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "15Min",
                "params_json": {"max_movement_pct": -0.18},
                "generation_reason": "baseline_profile",
            },
            {
                "variant_id": "winner",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "15Min",
                "params_json": {"max_movement_pct": -0.2, "min_expected_net_move_pct": 0.5, "holding_window_minutes": 1440},
                "generation_reason": "deeper_pullback_020",
            },
        ]
        ledger.evaluations = [
            {
                "variant_id": "winner",
                "sample_size": 90,
                "gross_return": 14.4,
                "net_return_after_costs": 14.0,
                "average_winner": 1.4,
                "average_loser": -0.7,
                "win_rate": 0.61,
                "drawdown": 2.5,
                "gross_positive_net_negative_count": 2,
                "symbols_tested": ["AAPL"],
                "raw_json": {"target_hit_count": 10, "stop_hit_count": 4, "time_exit_count": 2},
                "beats_baseline": True,
                "beats_thresholds": True,
                "recommended_status": "paper_candidate_requires_manual_approval",
                "evaluated_at": now,
            },
            {
                "variant_id": "baseline",
                "sample_size": 74,
                "gross_return": 3.5,
                "net_return_after_costs": 3.168,
                "average_winner": 1.1,
                "average_loser": -0.9,
                "win_rate": 0.4583,
                "drawdown": 3.2,
                "gross_positive_net_negative_count": 8,
                "symbols_tested": ["AAPL"],
                "raw_json": {"target_hit_count": 5, "stop_hit_count": 8, "time_exit_count": 9},
                "beats_baseline": False,
                "beats_thresholds": False,
                "recommended_status": "evaluated",
                "evaluated_at": now,
            },
        ]
        report = StrategyVariantResearchReport(config=_service_config(), usage_ledger=ledger)
        rendered = report.render(base_strategy_id="mean_reversion.snapback")
        self.assertIn("Strategy Variant Research Report", rendered)
        self.assertIn("baseline_metrics=", rendered)
        self.assertIn("recommended_status=paper_candidate_requires_manual_approval", rendered)
        self.assertIn("gross_positive_net_negative=", rendered)
        self.assertIn("min_expected_net_move_pct", rendered)
        self.assertIn("holding_window_minutes", rendered)
        self.assertIn("Research-only. No paper or live approval has been changed.", rendered)

    def test_profile_from_variant_loads_expected_move_param_without_mutating_baseline(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)
        baseline = service._resolve_profile(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
        )
        variant = {
            "params_json": {
                "max_movement_pct": -0.18,
                "min_discovery_score": 4.0,
                "min_trade_count": 40,
                "min_expected_net_move_pct": 0.5,
                "stop_loss_pct": baseline.stop_loss_pct,
                "target_multiple": baseline.target_multiple,
            }
        }

        loaded = service._profile_from_variant(profile=baseline, variant=variant)

        self.assertEqual(loaded.parameters["min_expected_net_move_pct"], 0.5)
        self.assertEqual(baseline.parameters["min_expected_net_move_pct"], 0.0)

    def test_profile_from_variant_loads_holding_window_override(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)
        baseline = service._resolve_profile(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
        )
        variant = {
            "params_json": {
                "max_movement_pct": -0.18,
                "min_discovery_score": 4.0,
                "min_trade_count": 40,
                "holding_window_minutes": 1440,
                "stop_loss_pct": baseline.stop_loss_pct,
                "target_multiple": baseline.target_multiple,
            }
        }

        loaded = service._profile_from_variant(profile=baseline, variant=variant)

        self.assertEqual(loaded.holding_window_minutes, 1440)
        self.assertEqual(loaded.holding_window_code, "1d")
        self.assertEqual(baseline.holding_window_minutes, 60)

    def test_report_population_after_run_uses_persisted_rows(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)

        def _fake_evaluate_variant(*, profile, variant, persisted_base_strategy_id=None, timeframe, replay_id, **_kwargs):
            _ = (profile, timeframe, replay_id)
            return {
                "variant_id": variant["variant_id"],
                "base_strategy_id": persisted_base_strategy_id or variant["base_strategy_id"],
                "profile_id": variant["profile_id"],
                "timeframe": variant["timeframe"],
                "replay_id": replay_id,
                "dataset_id": "bars",
                "asset_class": "equity",
                "symbols_tested": ["AAPL", "MSFT"],
                "sample_size": 55,
                "gross_return": 3.2,
                "net_return_after_costs": 3.0,
                "gross_positive_net_negative_count": 4,
                "average_winner": 1.2,
                "average_loser": -0.8,
                "fees_cost": 0.1,
                "spread_cost": 0.05,
                "slippage_cost": 0.05,
                "win_rate": 0.5,
                "drawdown": 2.1,
                "evaluated_at": datetime.now().astimezone(),
                "raw": {
                    "variant_id": variant["variant_id"],
                    "target_hit_count": 10,
                    "stop_hit_count": 20,
                    "time_exit_count": 30,
                },
            }

        service._evaluate_variant = _fake_evaluate_variant
        service.run_research(base_strategy_id="mean_reversion.snapback", profile_id="snapback")

        report = StrategyVariantResearchReport(config=_service_config(), usage_ledger=ledger)
        built = report.build_report(base_strategy_id="mean_reversion.snapback", profile_id="snapback")
        self.assertTrue(built["baseline"]["variant_id"])
        self.assertGreater(built["variants_generated"], 0)
        self.assertGreater(built["variants_evaluated"], 0)
        self.assertTrue(built["variants"])
        self.assertNotIn("min_expected_net_move_pct", built["baseline"]["params_json"])
        self.assertIn("gross_positive_net_negative_count", built["variants"][0])
        self.assertTrue(
            any(
                "min_expected_net_move_pct" in item["params_json"]
                for item in built["variants"]
            )
        )
        self.assertTrue(
            any(
                "holding_window_minutes" in item["params_json"]
                for item in built["variants"]
            )
        )

    def test_holding_window_can_change_variant_hashes_and_metrics(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)
        first = service._params_hash({"holding_window_minutes": 240})
        second = service._params_hash({"holding_window_minutes": 1440})
        self.assertNotEqual(first, second)

    def test_two_different_params_produce_different_params_hash_values(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)
        first = service._params_hash({"max_movement_pct": -0.18})
        second = service._params_hash({"max_movement_pct": -0.20})
        self.assertNotEqual(first, second)

    def test_diagnostic_report_flags_matching_decision_hash_with_different_params(self) -> None:
        ledger = _FakeVariantLedger()
        now = datetime.now().astimezone()
        ledger.definitions = [
            {
                "variant_id": "baseline",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "15Min",
                "params_json": {"max_movement_pct": -0.18},
                "generation_reason": "baseline_profile",
            },
            {
                "variant_id": "variant-a",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "15Min",
                "params_json": {"max_movement_pct": -0.20},
                "generation_reason": "deeper_pullback_020",
            },
        ]
        ledger.evaluations = [
            {
                "variant_id": "variant-a",
                "sample_size": 10,
                "net_return_after_costs": 1.0,
                "win_rate": 0.5,
                "drawdown": 0.4,
                "symbols_tested": ["AAPL"],
                "recommended_status": "evaluated",
                "evaluated_at": now,
                "raw_json": {
                    "diagnostics": {
                        "params_hash": "hash-variant",
                        "generated_signal_count": 5,
                        "generated_proposal_count": 4,
                        "usable_decision_count": 10,
                        "rejected_by_param_filter_count": 7,
                        "symbols_with_decisions": ["AAPL"],
                        "first_decision_fingerprint": "first",
                        "decision_set_hash": "same-decision-hash",
                    }
                },
            },
            {
                "variant_id": "baseline",
                "sample_size": 10,
                "net_return_after_costs": 1.0,
                "win_rate": 0.5,
                "drawdown": 0.4,
                "symbols_tested": ["AAPL"],
                "recommended_status": "evaluated",
                "evaluated_at": now,
                "raw_json": {
                    "diagnostics": {
                        "params_hash": "hash-baseline",
                        "generated_signal_count": 5,
                        "generated_proposal_count": 4,
                        "usable_decision_count": 10,
                        "rejected_by_param_filter_count": 7,
                        "symbols_with_decisions": ["AAPL"],
                        "first_decision_fingerprint": "first",
                        "decision_set_hash": "same-decision-hash",
                    }
                },
            },
        ]
        report = StrategyVariantDiagnosticsReport(config=_service_config(), usage_ledger=ledger)
        built = report.build_report(base_strategy_id="mean_reversion.snapback", profile_id="snapback")
        flagged = next(item for item in built["rows"] if item["variant_id"] == "variant-a")
        self.assertEqual(flagged["warning"], "params_differ_but_decisions_and_metrics_match")
        self.assertEqual(
            built["safety_statement"],
            "Research-only diagnostic. No paper or live approval has been changed.",
        )

    def test_diagnostics_render_shows_params_counts_and_pending_state(self) -> None:
        ledger = _FakeVariantLedger()
        now = datetime.now().astimezone()
        ledger.definitions = [
            {
                "variant_id": "baseline",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.0, "max_pullback_pct": 10.0},
                "created_at": now,
                "created_by": "strategy_variant_research",
                "generation_reason": "baseline_profile",
                "enabled": False,
                "evaluation_status": "evaluated",
                "notes": "",
            },
            {
                "variant_id": "variant-local",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.0, "max_pullback_pct": 9.0},
                "created_at": now,
                "created_by": "strategy_variant_research",
                "generation_reason": "local_max_pullback_tighter_900",
                "enabled": False,
                "evaluation_status": "pending",
                "notes": "",
            },
        ]
        ledger.evaluations = [
            {
                "variant_id": "baseline",
                "sample_size": 65,
                "net_return_after_costs": 0.32,
                "win_rate": 0.53,
                "drawdown": 0.80,
                "symbols_tested": ["BTC/USD"],
                "recommended_status": "evaluated",
                "evaluated_at": now,
                "raw_json": {
                    "diagnostics": {
                        "params_hash": "hash-baseline",
                        "generated_signal_count": 70,
                        "generated_proposal_count": 65,
                        "usable_decision_count": 65,
                        "rejected_by_param_filter_count": 3106,
                        "decision_set_hash": "decision-hash",
                    }
                },
            },
        ]

        rendered = StrategyVariantDiagnosticsReport(
            config=_service_config(),
            usage_ledger=ledger,
        ).render(
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
        )

        self.assertIn("evaluation_state=pending_evaluation", rendered)
        self.assertIn('params_json={"max_pullback_pct": 9.0, "min_pullback_pct": 1.0}', rendered)
        self.assertIn("generated_signal_count=0", rendered)
        self.assertIn("rejected_by_param_filter_count=0", rendered)
        self.assertIn("pending_evaluation_no_counts_yet", rendered)

    def test_diagnostics_reports_decision_set_overlap_metrics_and_exit_distribution(self) -> None:
        ledger = _FakeVariantLedger()
        now = datetime.now().astimezone()
        ledger.definitions = [
            {
                "variant_id": "baseline",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.0, "max_pullback_pct": 10.0},
                "generation_reason": "baseline_profile",
            },
            {
                "variant_id": "variant-local",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.0, "max_pullback_pct": 9.0},
                "generation_reason": "local_max_pullback_tighter_900",
            },
        ]
        ledger.evaluations = [
            {
                "variant_id": "variant-local",
                "sample_size": 2,
                "net_return_after_costs": 0.5,
                "win_rate": 0.5,
                "drawdown": 0.4,
                "target_hit_count": 1,
                "stop_hit_count": 1,
                "time_exit_count": 0,
                "symbols_tested": ["BTC/USD"],
                "recommended_status": "evaluated",
                "evaluated_at": now,
                "raw_json": {
                    "diagnostics": {
                        "params_hash": "hash-variant",
                        "generated_signal_count": 2,
                        "generated_proposal_count": 2,
                        "usable_decision_count": 2,
                        "rejected_by_param_filter_count": 5,
                        "decision_fingerprints": ["shared", "variant-only"],
                        "decision_set_hash": "variant-set",
                        "exit_reason_distribution": {"target_hit": 1, "stop_hit": 1},
                    }
                },
            },
            {
                "variant_id": "baseline",
                "sample_size": 2,
                "net_return_after_costs": 0.4,
                "win_rate": 0.5,
                "drawdown": 0.3,
                "target_hit_count": 1,
                "stop_hit_count": 0,
                "time_exit_count": 1,
                "symbols_tested": ["BTC/USD"],
                "recommended_status": "evaluated",
                "evaluated_at": now,
                "raw_json": {
                    "diagnostics": {
                        "params_hash": "hash-baseline",
                        "generated_signal_count": 2,
                        "generated_proposal_count": 2,
                        "usable_decision_count": 2,
                        "rejected_by_param_filter_count": 4,
                        "decision_fingerprints": ["shared", "baseline-only"],
                        "decision_set_hash": "baseline-set",
                        "exit_reason_distribution": {"target_hit": 1, "time_exit": 1},
                    }
                },
            },
        ]

        report = StrategyVariantDiagnosticsReport(config=_service_config(), usage_ledger=ledger)
        built = report.build_report(
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
        )
        variant = next(item for item in built["rows"] if item["variant_id"] == "variant-local")

        self.assertTrue(variant["differs_from_baseline"])
        self.assertEqual(variant["overlapping_decision_count_with_baseline"], 1)
        self.assertEqual(variant["unique_decision_count_vs_baseline"], 1)
        self.assertEqual(variant["baseline_unique_decision_count_vs_variant"], 1)
        self.assertEqual(variant["net_return_after_costs"], 0.5)
        self.assertEqual(variant["win_rate"], 0.5)
        self.assertEqual(variant["drawdown"], 0.4)
        self.assertEqual(variant["exit_reason_distribution"], {"stop_hit": 1, "target_hit": 1})

        rendered = report.render(
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
        )
        self.assertIn("differs_from_baseline=yes", rendered)
        self.assertIn("overlapping_decision_count_with_baseline=1", rendered)
        self.assertIn("unique_decision_count_vs_baseline=1", rendered)
        self.assertIn('exit_reason_distribution={"stop_hit": 1, "target_hit": 1}', rendered)

    def test_diagnostics_delta_attribution_recommends_overlap_unique_and_removed_cases(self) -> None:
        ledger = _FakeVariantLedger()
        now = datetime.now().astimezone()
        ledger.definitions = [
            {
                "variant_id": "baseline",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.0, "max_pullback_pct": 10.0},
                "generation_reason": "baseline_profile",
            },
            {
                "variant_id": "overlap-only",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"target_multiple": 1.9},
                "generation_reason": "local_target_lower_190",
            },
            {
                "variant_id": "unique-entry",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 0.9},
                "generation_reason": "local_min_pullback_looser_090",
            },
            {
                "variant_id": "removed-entry",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.1},
                "generation_reason": "local_min_pullback_tighter_110",
            },
        ]

        def record(fingerprint: str, net: float, adverse: float = -0.2) -> dict[str, object]:
            return {
                "decision_fingerprint": fingerprint,
                "symbol": "BTC/USD",
                "proposed_at": f"2026-06-01T0{fingerprint[-1] if fingerprint[-1].isdigit() else 1}:00:00+00:00",
                "net_return_after_costs": net,
                "max_adverse_excursion_pct": adverse,
                "outcome_status": "target_hit" if net > 0 else "stop_hit",
            }

        def evaluation(variant_id: str, records: list[dict[str, object]], net_avg: float, win_rate: float) -> dict[str, object]:
            fingerprints = [str(item["decision_fingerprint"]) for item in records]
            return {
                "variant_id": variant_id,
                "sample_size": len(records),
                "net_return_after_costs": net_avg,
                "win_rate": win_rate,
                "drawdown": 0.3,
                "target_hit_count": sum(1 for item in records if float(item["net_return_after_costs"]) > 0),
                "stop_hit_count": sum(1 for item in records if float(item["net_return_after_costs"]) <= 0),
                "time_exit_count": 0,
                "symbols_tested": ["BTC/USD"],
                "recommended_status": "evaluated",
                "evaluated_at": now,
                "raw_json": {
                    "diagnostics": {
                        "params_hash": f"hash-{variant_id}",
                        "generated_signal_count": len(records),
                        "generated_proposal_count": len(records),
                        "usable_decision_count": len(records),
                        "rejected_by_param_filter_count": 0,
                        "decision_fingerprints": fingerprints,
                        "decision_outcome_records": records,
                        "decision_set_hash": variant_id,
                    }
                },
            }

        baseline_records = [record("shared-1", 0.4), record("shared-2", 0.3), record("removed-3", -1.0)]
        ledger.evaluations = [
            evaluation("baseline", baseline_records, -0.1, 0.666667),
            evaluation("overlap-only", [record("shared-1", 0.7), record("shared-2", 0.6), record("removed-3", -0.2)], 0.366667, 0.666667),
            evaluation("unique-entry", [*baseline_records, record("unique-4", 1.2), record("unique-5", 1.0), record("unique-6", 0.8)], 0.45, 0.833333),
            evaluation("removed-entry", [record("shared-1", 0.4), record("shared-2", 0.3)], 0.35, 1.0),
        ]

        built = StrategyVariantDiagnosticsReport(
            config=_service_config(),
            usage_ledger=ledger,
        ).build_report(
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
        )
        by_id = {item["variant_id"]: item["delta_attribution"] for item in built["rows"]}

        self.assertEqual(by_id["overlap-only"]["recommendation"], "exit_policy_only_change")
        self.assertEqual(by_id["overlap-only"]["overlapping_decisions_with_baseline"], 3)
        self.assertEqual(by_id["overlap-only"]["unique_decisions_vs_baseline"], 0)
        self.assertEqual(by_id["unique-entry"]["recommendation"], "entry_filter_added_good_coverage")
        self.assertEqual(by_id["unique-entry"]["unique_decisions_vs_baseline"], 3)
        self.assertEqual(by_id["unique-entry"]["net_return_from_unique_decisions"], 1.0)
        self.assertEqual(by_id["removed-entry"]["recommendation"], "entry_filter_improved_quality")
        self.assertEqual(by_id["removed-entry"]["baseline_decisions_removed_by_variant"], 1)
        self.assertEqual(by_id["removed-entry"]["net_return_from_removed_baseline_decisions"], -1.0)

    def test_variant_loss_attribution_reports_loss_clusters_and_feature_gaps(self) -> None:
        ledger = _FakeVariantLedger()
        now = datetime(2026, 6, 1, 9, 0).astimezone()
        ledger.definitions = [
            {
                "variant_id": "baseline",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.0},
                "generation_reason": "baseline_profile",
            },
            {
                "variant_id": "tighter",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.1},
                "generation_reason": "local_min_pullback_tighter_110",
            },
        ]

        def record(
            index: int,
            *,
            symbol: str,
            net: float,
            outcome: str,
            pullback: float,
            volume_ratio: float,
            spread: float,
            atr: float,
        ) -> dict[str, object]:
            return {
                "decision_fingerprint": f"{symbol}-{index}",
                "symbol": symbol,
                "source": "coinbase",
                "proposed_at": (now + timedelta(days=index, hours=index % 6)).isoformat(),
                "net_return_after_costs": net,
                "outcome_status": outcome,
                "pullback_pct": pullback,
                "movement_pct": -pullback,
                "volume_ratio_20": volume_ratio,
                "spread_pct": spread,
                "atr_pct_20": atr,
                "max_adverse_excursion_pct": -abs(net),
            }

        baseline_records = [
            record(1, symbol="BTC/USD", net=0.9, outcome="target_hit", pullback=1.2, volume_ratio=1.8, spread=0.04, atr=0.7),
            record(2, symbol="BTC/USD", net=0.7, outcome="target_hit", pullback=1.3, volume_ratio=1.7, spread=0.04, atr=0.8),
            record(3, symbol="ETH/USD", net=0.5, outcome="time_exit", pullback=1.4, volume_ratio=1.4, spread=0.06, atr=0.9),
            record(4, symbol="DOGE/USD", net=-0.8, outcome="stop_hit", pullback=1.05, volume_ratio=0.5, spread=0.3, atr=2.4),
            record(5, symbol="DOGE/USD", net=-0.7, outcome="stop_hit", pullback=1.04, volume_ratio=0.6, spread=0.35, atr=2.2),
            record(6, symbol="DOGE/USD", net=-0.6, outcome="stop_hit", pullback=1.03, volume_ratio=0.7, spread=0.28, atr=2.0),
        ]
        tighter_records = baseline_records[:3]

        def evaluation(variant_id: str, records: list[dict[str, object]]) -> dict[str, object]:
            return {
                "variant_id": variant_id,
                "sample_size": len(records),
                "net_return_after_costs": round(sum(float(item["net_return_after_costs"]) for item in records) / len(records), 6),
                "win_rate": round(sum(1 for item in records if float(item["net_return_after_costs"]) > 0) / len(records), 6),
                "drawdown": 0.4,
                "symbols_tested": sorted({str(item["symbol"]) for item in records}),
                "recommended_status": "evaluated",
                "evaluated_at": now,
                "raw_json": {
                    "diagnostics": {
                        "params_hash": f"hash-{variant_id}",
                        "generated_signal_count": len(records),
                        "generated_proposal_count": len(records),
                        "usable_decision_count": len(records),
                        "decision_fingerprints": [str(item["decision_fingerprint"]) for item in records],
                        "decision_outcome_records": records,
                        "decision_set_hash": variant_id,
                    }
                },
            }

        ledger.evaluations = [
            evaluation("baseline", baseline_records),
            evaluation("tighter", tighter_records),
        ]

        built = StrategyVariantLossAttributionReport(
            config=_service_config(),
            usage_ledger=ledger,
        ).build_report(
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
        )
        by_reason = {item["generation_reason"]: item for item in built["variants"]}
        baseline = by_reason["baseline_profile"]

        self.assertEqual(baseline["total_decisions"], 6)
        self.assertEqual(baseline["largest_10_losers"][0]["symbol"], "DOGE/USD")
        self.assertLess(baseline["return_by_symbol"]["buckets"][1]["average_net_return"], 0.0)
        self.assertTrue(
            any(
                item["dimension"] == "return_by_volume_ratio_bucket"
                and item["bucket"] == "<0.80x"
                for item in baseline["loss_cluster_summary"]
            )
        )
        self.assertEqual(
            baseline["return_by_spread_cost_bucket"]["buckets"][-1]["exit_reason_distribution"],
            {"stop_hit": 3},
        )
        self.assertIn("reclaim_strength", baseline["recommendation"]["insufficient_feature_data"])
        self.assertEqual(
            by_reason["local_min_pullback_tighter_110"]["recommendation"]["likely_noise"],
            ["no repeatable losing bucket with count>=2, loss_rate>=60pct, and negative average net return"],
        )

    def test_drawdown_regime_attribution_reports_market_regime_buckets(self) -> None:
        ledger = _FakeVariantLedger()
        now = datetime(2026, 1, 1, 0, 0).astimezone()
        variant_id = "crypto_pullback.extreme_drop_reversal_watch:extreme_drop_reversal_watch:1Hour:14996a7d95f1"
        ledger.definitions = [
            {
                "variant_id": variant_id,
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.0},
                "generation_reason": "baseline_profile",
            },
        ]

        def record(
            index: int,
            *,
            symbol: str,
            net: float,
            btc_trend: str,
            btc_volatility: float,
            btc_drawdown: float,
            basket_trend: str,
            volume_ratio: float,
            pullback: float,
        ) -> dict[str, object]:
            return {
                "decision_fingerprint": f"{symbol}-{index}",
                "symbol": symbol,
                "source": "coinbase",
                "proposed_at": (now + timedelta(days=index, hours=index % 8)).isoformat(),
                "net_return_after_costs": net,
                "outcome_status": "stop_hit" if net <= 0 else "target_hit",
                "pullback_pct": pullback,
                "movement_pct": -pullback,
                "volume_ratio_20": volume_ratio,
                "btc_trend_regime": btc_trend,
                "btc_volatility_pct": btc_volatility,
                "btc_drawdown_from_recent_high_pct": btc_drawdown,
                "broad_crypto_basket_trend": basket_trend,
                "max_adverse_excursion_pct": -abs(net),
            }

        records = [
            record(0, symbol="DOGE/USD", net=-0.9, btc_trend="down", btc_volatility=6.0, btc_drawdown=12.0, basket_trend="down", volume_ratio=0.6, pullback=2.8),
            record(1, symbol="SOL/USD", net=-0.8, btc_trend="down", btc_volatility=5.5, btc_drawdown=13.0, basket_trend="down", volume_ratio=0.7, pullback=2.7),
            record(2, symbol="ETH/USD", net=-0.7, btc_trend="down", btc_volatility=5.2, btc_drawdown=11.0, basket_trend="down", volume_ratio=0.9, pullback=2.6),
            record(35, symbol="BTC/USD", net=0.5, btc_trend="up", btc_volatility=1.2, btc_drawdown=1.0, basket_trend="up", volume_ratio=2.5, pullback=1.2),
            record(36, symbol="ETH/USD", net=0.4, btc_trend="up", btc_volatility=1.4, btc_drawdown=1.2, basket_trend="up", volume_ratio=2.8, pullback=1.3),
            record(37, symbol="SOL/USD", net=0.3, btc_trend="sideways", btc_volatility=2.0, btc_drawdown=3.0, basket_trend="sideways", volume_ratio=1.5, pullback=1.4),
        ]
        ledger.evaluations = [
            {
                "variant_id": variant_id,
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "sample_size": len(records),
                "net_return_after_costs": -0.2,
                "win_rate": 0.5,
                "drawdown": 0.77,
                "recommended_status": "evaluated",
                "evaluated_at": now,
                "raw_json": {
                    "diagnostics": {
                        "decision_outcome_records": records,
                    }
                },
            }
        ]

        built = StrategyVariantDrawdownRegimeAttributionReport(
            config=_service_config(),
            usage_ledger=ledger,
        ).build_report(
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
            variant_id="14996a7d95f1",
        )
        by_dimension = {item["dimension"]: item for item in built["dimensions"]}
        btc_down = next(
            bucket for bucket in by_dimension["btc_trend_regime"]["buckets"]
            if bucket["bucket"] == "down"
        )
        loss_cluster = next(
            bucket for bucket in by_dimension["consecutive_loss_clusters"]["buckets"]
            if str(bucket["bucket"]).startswith("loss_cluster_001_len_3")
        )

        self.assertEqual(built["available"], "yes")
        self.assertIn("calendar_month", by_dimension)
        self.assertIn("calendar_quarter", by_dimension)
        self.assertIn("btc_volatility_bucket", by_dimension)
        self.assertIn("btc_drawdown_from_recent_high", by_dimension)
        self.assertIn("broad_crypto_basket_trend", by_dimension)
        self.assertIn("symbol_contribution_during_max_drawdown_window", by_dimension)
        self.assertEqual(btc_down["sample_size"], 3)
        self.assertLess(btc_down["net_return_after_costs"], 0.0)
        self.assertEqual(btc_down["exclude_bucket_assessment"], "plausible_regime_filter")
        self.assertGreater(btc_down["contribution_to_max_drawdown"]["amount"], 0.0)
        self.assertEqual(loss_cluster["sample_size"], 3)
        self.assertEqual(loss_cluster["exclude_bucket_assessment"], "plausible_regime_filter")

    def test_drawdown_regime_attribution_derives_market_regimes_from_historical_bars(self) -> None:
        ledger = _FakeVariantLedger()
        now = datetime(2026, 1, 10, 0, 0).astimezone()
        variant_id = "crypto_pullback.extreme_drop_reversal_watch:extreme_drop_reversal_watch:1Hour:14996a7d95f1"
        ledger.definitions = [
            {
                "variant_id": variant_id,
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.0},
                "generation_reason": "baseline_profile",
            },
        ]
        records = [
            {
                "decision_fingerprint": "eth-loss-0",
                "symbol": "ETH/USD",
                "source": "alpaca_crypto_data",
                "proposed_at": now.isoformat(),
                "net_return_after_costs": -0.6,
                "outcome_status": "stop_hit",
                "pullback_pct": 1.05,
                "volume_ratio_20": 0.7,
                "max_adverse_excursion_pct": -0.6,
            },
            {
                "decision_fingerprint": "eth-loss-1",
                "symbol": "ETH/USD",
                "source": "alpaca_crypto_data",
                "proposed_at": (now + timedelta(hours=1)).isoformat(),
                "net_return_after_costs": -0.5,
                "outcome_status": "stop_hit",
                "pullback_pct": 1.08,
                "volume_ratio_20": 0.8,
                "max_adverse_excursion_pct": -0.5,
            },
        ]
        ledger.historical_bars = [
            {"symbol": "BTC/USD", "bar_timestamp": (now - timedelta(days=5)).isoformat(), "close_price": 110.0},
            {"symbol": "BTC/USD", "bar_timestamp": (now - timedelta(hours=24)).isoformat(), "close_price": 100.0},
            {"symbol": "BTC/USD", "bar_timestamp": now.isoformat(), "close_price": 97.0},
            {"symbol": "BTC/USD", "bar_timestamp": (now - timedelta(hours=23)).isoformat(), "close_price": 99.0},
            {"symbol": "BTC/USD", "bar_timestamp": (now + timedelta(hours=1)).isoformat(), "close_price": 96.0},
            {"symbol": "ETH/USD", "bar_timestamp": (now - timedelta(hours=24)).isoformat(), "close_price": 50.0},
            {"symbol": "ETH/USD", "bar_timestamp": now.isoformat(), "close_price": 47.0},
            {"symbol": "ETH/USD", "bar_timestamp": (now - timedelta(hours=23)).isoformat(), "close_price": 49.0},
            {"symbol": "ETH/USD", "bar_timestamp": (now + timedelta(hours=1)).isoformat(), "close_price": 46.0},
        ]
        ledger.evaluations = [
            {
                "variant_id": variant_id,
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "sample_size": len(records),
                "net_return_after_costs": -0.55,
                "win_rate": 0.0,
                "drawdown": 0.2,
                "recommended_status": "evaluated",
                "evaluated_at": now,
                "raw_json": {"diagnostics": {"decision_outcome_records": records}},
            }
        ]

        built = StrategyVariantDrawdownRegimeAttributionReport(
            config=_service_config(),
            usage_ledger=ledger,
        ).build_report(
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
            variant_id="14996a7d95f1",
        )
        by_dimension = {item["dimension"]: item for item in built["dimensions"]}

        self.assertEqual(built["data_quality_warnings"], [])
        self.assertEqual(by_dimension["btc_trend_regime"]["buckets"][0]["bucket"], "down")
        self.assertEqual(by_dimension["btc_drawdown_from_recent_high"]["buckets"][0]["bucket"], "10-20pct")
        self.assertEqual(by_dimension["broad_crypto_basket_trend"]["buckets"][0]["bucket"], "down")

    def test_pullback_severity_regime_filter_branch_reports_edge_preserving_drawdown_improvement(self) -> None:
        ledger = _FakeVariantLedger()
        now = datetime(2026, 1, 1, 0, 0).astimezone()
        variant_id = "crypto_pullback.extreme_drop_reversal_watch:extreme_drop_reversal_watch:1Hour:14996a7d95f1"
        ledger.definitions = [
            {
                "variant_id": variant_id,
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.0},
                "generation_reason": "baseline_profile",
            },
        ]

        records: list[dict[str, object]] = []
        symbols = ["BTC/USD", "ETH/USD", "SOL/USD", "LINK/USD", "AAVE/USD"]
        for index in range(10):
            records.append(
                {
                    "decision_fingerprint": f"shallow-{index}",
                    "symbol": symbols[index % len(symbols)],
                    "source": "coinbase",
                    "proposed_at": (now + timedelta(hours=index)).isoformat(),
                    "net_return_after_costs": -1.0,
                    "outcome_status": "stop_hit",
                    "pullback_pct": 1.05,
                    "movement_pct": -1.05,
                    "volume_ratio_20": 0.7,
                    "max_adverse_excursion_pct": -1.0,
                }
            )
        for index in range(50):
            records.append(
                {
                    "decision_fingerprint": f"kept-{index}",
                    "symbol": symbols[index % len(symbols)],
                    "source": "coinbase",
                    "proposed_at": (now + timedelta(hours=20 + index)).isoformat(),
                    "net_return_after_costs": 0.6,
                    "outcome_status": "target_hit",
                    "pullback_pct": 1.2 if index % 2 == 0 else 1.7,
                    "movement_pct": -1.2 if index % 2 == 0 else -1.7,
                    "volume_ratio_20": 1.4,
                    "max_adverse_excursion_pct": -0.1,
                }
            )
        ledger.evaluations = [
            {
                "variant_id": variant_id,
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "sample_size": len(records),
                "net_return_after_costs": round(sum(float(item["net_return_after_costs"]) for item in records) / len(records), 6),
                "win_rate": round(sum(1 for item in records if float(item["net_return_after_costs"]) > 0.0) / len(records), 6),
                "drawdown": 0.6,
                "recommended_status": "evaluated",
                "evaluated_at": now,
                "raw_json": {"diagnostics": {"decision_outcome_records": records}},
            }
        ]

        built = StrategyVariantPullbackSeverityRegimeFilterBranchReport(
            config=_service_config(),
            usage_ledger=ledger,
        ).build_report(
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
            variant_id="14996a7d95f1",
        )
        by_name = {item["variant_name"]: item for item in built["variants"]}
        primary = by_name["exclude_pullback_severity_1_00_1_10"]

        self.assertEqual(built["available"], "yes")
        self.assertEqual(primary["removed_trades"]["count"], 10)
        self.assertLess(primary["drawdown"], built["baseline"]["drawdown"])
        self.assertEqual(primary["stable_across_symbols"], "yes")
        self.assertEqual(primary["concentration_status"], "not_concentrated")
        self.assertEqual(primary["verdict"], "improves_drawdown_without_killing_edge")
        self.assertEqual(
            built["conclusion"]["pullback_filter_makes_14996a7d95f1_closer_to_paper_eligibility"],
            "yes",
        )
        self.assertEqual(built["conclusion"]["paper_trading_allowed"], "no")

    def test_persist_pullback_severity_filtered_candidate_creates_disabled_exact_research_variant(self) -> None:
        ledger = _FakeVariantLedger()
        now = datetime(2026, 1, 1, 0, 0).astimezone()
        base_variant_id = "crypto_pullback.extreme_drop_reversal_watch:extreme_drop_reversal_watch:1Hour:14996a7d95f1"
        ledger.definitions = [
            {
                "variant_id": base_variant_id,
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.0, "stop_loss_pct": 0.01, "target_multiple": 1.2, "holding_window_minutes": 60},
                "generation_reason": "baseline_profile",
                "enabled": False,
            },
        ]
        symbols = ["BTC/USD", "ETH/USD", "SOL/USD", "LINK/USD", "AAVE/USD"]
        records: list[dict[str, object]] = []
        for index in range(10):
            records.append(
                {
                    "decision_fingerprint": f"shallow-{index}",
                    "symbol": symbols[index % len(symbols)],
                    "source": "coinbase",
                    "proposed_at": (now + timedelta(hours=index)).isoformat(),
                    "net_return_after_costs": -1.0,
                    "outcome_status": "stop_hit",
                    "pullback_pct": 1.05,
                    "movement_pct": -1.05,
                    "volume_ratio_20": 0.7,
                    "max_adverse_excursion_pct": -1.0,
                }
            )
        for index in range(50):
            records.append(
                {
                    "decision_fingerprint": f"kept-{index}",
                    "symbol": symbols[index % len(symbols)],
                    "source": "coinbase",
                    "proposed_at": (now + timedelta(hours=20 + index)).isoformat(),
                    "net_return_after_costs": 0.6,
                    "outcome_status": "target_hit",
                    "pullback_pct": 1.2,
                    "movement_pct": -1.2,
                    "volume_ratio_20": 1.4,
                    "max_adverse_excursion_pct": -0.1,
                }
            )
        ledger.evaluations = [
            {
                "variant_id": base_variant_id,
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "sample_size": len(records),
                "net_return_after_costs": round(sum(float(item["net_return_after_costs"]) for item in records) / len(records), 6),
                "win_rate": round(sum(1 for item in records if float(item["net_return_after_costs"]) > 0.0) / len(records), 6),
                "drawdown": 0.6,
                "recommended_status": "evaluated",
                "evaluated_at": now,
                "raw_json": {"diagnostics": {"decision_outcome_records": records}},
            }
        ]

        persisted = StrategyVariantResearchService(
            config=_service_config(),
            usage_ledger=ledger,
        ).persist_pullback_severity_filtered_candidate(
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
            base_variant_id="14996a7d95f1",
        )
        exact_variant_id = (
            "crypto_pullback.extreme_drop_reversal_watch:extreme_drop_reversal_watch:"
            "1Hour:pullback_severity_exclude_1_00_1_10"
        )
        definition = next(row for row in ledger.definitions if row["variant_id"] == exact_variant_id)
        evaluation = next(row for row in ledger.evaluations if row["variant_id"] == exact_variant_id)

        self.assertEqual(persisted["variant_id"], exact_variant_id)
        self.assertEqual(persisted["definition_enabled"], "no")
        self.assertFalse(bool(definition["enabled"]))
        self.assertEqual(definition["generation_reason"], "pullback_severity_exclude_1_00_1_10")
        self.assertEqual(definition["parent_variant_id"], base_variant_id)
        self.assertTrue(definition["params_json"]["research_only"])
        self.assertEqual(evaluation["sample_size"], 50)
        self.assertEqual(evaluation["raw_json"]["report_type"], "symbol_subset_stability_all_symbols")
        self.assertEqual(evaluation["raw_json"]["research_report_type"], "pullback_severity_regime_filter_candidate")
        self.assertEqual(evaluation["raw_json"]["paper_trading_allowed"], "no")

        readiness = CandidatePaperReadinessReport(
            config=_service_config(),
            usage_ledger=ledger,
        ).build_report(
            strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
            variant_id=exact_variant_id,
        )
        self.assertEqual(readiness["variant_definition_loaded"], "yes")
        self.assertIn("research_only_variant_not_paper_candidate", readiness["blockers"])
        self.assertIn("enabled_exact_variant_missing", readiness["blockers"])
        self.assertEqual(readiness["paper_trading_allowed"], "no")

    def test_promotion_blocker_lists_pullback_severity_research_candidate_separately(self) -> None:
        ledger = _FakeVariantLedger()
        exact_variant_id = (
            "crypto_pullback.extreme_drop_reversal_watch:extreme_drop_reversal_watch:"
            "1Hour:pullback_severity_exclude_1_00_1_10"
        )
        ledger.definitions = [
            {
                "variant_id": exact_variant_id,
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"research_only": True},
                "generation_reason": "pullback_severity_exclude_1_00_1_10",
                "parent_variant_id": "crypto_pullback.extreme_drop_reversal_watch:extreme_drop_reversal_watch:1Hour:14996a7d95f1",
                "enabled": False,
            },
        ]
        ledger.evaluations = [
            {
                "variant_id": exact_variant_id,
                "sample_size": 2138,
                "net_return_after_costs": 0.45871,
                "win_rate": 0.642189,
                "drawdown": 0.646283,
                "evaluated_at": datetime(2026, 6, 1, 0, 0).astimezone(),
                "raw_json": {
                    "report_type": "symbol_subset_stability_all_symbols",
                    "research_report_type": "pullback_severity_regime_filter_candidate",
                    "overall_verdict": "stable_across_symbols",
                    "aggregate_summary": {"sample_size": 2138},
                    "concentration_risk": {"status": "not_concentrated"},
                    "source_branch_report": {"base_variant_id": "crypto_pullback.extreme_drop_reversal_watch:extreme_drop_reversal_watch:1Hour:14996a7d95f1"},
                    "paper_trading_allowed": "no",
                },
            },
        ]

        report = PromotionBlockerReport(config=_service_config(), usage_ledger=ledger)

        class _Planner:
            def build_report(self) -> dict[str, object]:
                return {"ranked_strategies": []}

        report.portfolio_planner = _Planner()
        built = report.build_report()

        self.assertEqual(built["tracked_exact_research_candidates"][0]["variant_id"], exact_variant_id)
        self.assertEqual(built["tracked_exact_research_candidates"][0]["enabled"], "no")
        self.assertEqual(
            built["tracked_exact_research_candidates"][0]["blocker"],
            "research_only_variant_not_enabled_for_paper",
        )

    def test_variant_loss_filter_sweep_reports_improving_and_overfit_filters(self) -> None:
        ledger = _FakeVariantLedger()
        now = datetime(2026, 6, 1, 0, 0).astimezone()
        ledger.definitions = [
            {
                "variant_id": "baseline",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.0},
                "generation_reason": "baseline_profile",
            },
            {
                "variant_id": "tighter",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.1},
                "generation_reason": "local_min_pullback_tighter_110",
            },
        ]

        def record(index: int, *, net: float, hour: int, symbol: str, volume_ratio: float) -> dict[str, object]:
            return {
                "decision_fingerprint": f"{symbol}-{index}",
                "symbol": symbol,
                "source": "coinbase",
                "proposed_at": (now + timedelta(days=index // 24, hours=hour)).isoformat(),
                "net_return_after_costs": net,
                "outcome_status": "target_hit" if net > 0 else "time_exit",
                "pullback_pct": 1.6,
                "volume_ratio_20": volume_ratio,
                "atr_pct_20": 0.8,
                "max_adverse_excursion_pct": -0.2,
            }

        good_records = [
            record(index, net=0.5, hour=index % 12, symbol="BTC/USD" if index % 2 else "UNI/USD", volume_ratio=2.5)
            for index in range(35)
        ]
        bad_time_records = [
            record(100 + index, net=-1.0, hour=16 + (index % 4), symbol="DOGE/USD", volume_ratio=1.5)
            for index in range(5)
        ]
        baseline_records = [*good_records, *bad_time_records]
        tighter_records = baseline_records[:36]

        def evaluation(variant_id: str, records: list[dict[str, object]]) -> dict[str, object]:
            return {
                "variant_id": variant_id,
                "sample_size": len(records),
                "net_return_after_costs": round(sum(float(item["net_return_after_costs"]) for item in records) / len(records), 6),
                "win_rate": round(sum(1 for item in records if float(item["net_return_after_costs"]) > 0) / len(records), 6),
                "drawdown": 0.2,
                "symbols_tested": sorted({str(item["symbol"]) for item in records}),
                "recommended_status": "evaluated",
                "evaluated_at": now,
                "raw_json": {
                    "diagnostics": {
                        "params_hash": f"hash-{variant_id}",
                        "generated_signal_count": len(records),
                        "generated_proposal_count": len(records),
                        "usable_decision_count": len(records),
                        "decision_fingerprints": [str(item["decision_fingerprint"]) for item in records],
                        "decision_outcome_records": records,
                        "decision_set_hash": variant_id,
                    }
                },
            }

        ledger.evaluations = [
            evaluation("baseline", baseline_records),
            evaluation("tighter", tighter_records),
        ]

        built = StrategyVariantLossFilterSweepReport(
            config=_service_config(),
            usage_ledger=ledger,
        ).build_report(
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
        )
        baseline = next(item for item in built["starts"] if item["generation_reason"] == "baseline_profile")
        by_filter = {item["filter_name"]: item for item in baseline["filter_variants"]}

        self.assertEqual(by_filter["exclude_entry_time_16_19"]["recommendation"], "improves_quality")
        self.assertEqual(by_filter["exclude_entry_time_16_19"]["decisions"], 35)
        self.assertEqual(
            by_filter["exclude_entry_time_16_19"]["removed_trades"]["average_net_return"],
            -1.0,
        )
        self.assertEqual(by_filter["prefer_volume_ratio_200_400"]["recommendation"], "improves_quality")
        self.assertEqual(by_filter["exclude_worst_2_3_symbols"]["recommendation"], "likely_overfit")
        self.assertEqual(by_filter["shorter_holding_window"]["recommendation"], "needs_more_data")

    def test_variant_robustness_validation_reports_oos_and_leave_one_out(self) -> None:
        ledger = _FakeVariantLedger()
        now = datetime(2026, 6, 1, 0, 0).astimezone()
        ledger.definitions = [
            {
                "variant_id": "tighter",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.1},
                "generation_reason": "local_min_pullback_tighter_110",
            },
        ]

        def record(index: int, *, net: float, hour: int, symbol: str, volume_ratio: float) -> dict[str, object]:
            return {
                "decision_fingerprint": f"{symbol}-{index}",
                "symbol": symbol,
                "source": "coinbase",
                "proposed_at": (now + timedelta(days=index)).replace(hour=hour).isoformat(),
                "net_return_after_costs": net,
                "outcome_status": "target_hit" if net > 0 else "time_exit",
                "pullback_pct": 1.6,
                "volume_ratio_20": volume_ratio,
                "atr_pct_20": 0.9,
                "max_adverse_excursion_pct": -0.2,
            }

        records: list[dict[str, object]] = []
        for index in range(20):
            records.append(record(index, net=0.5, hour=9, symbol="BTC/USD", volume_ratio=2.5))
        for index in range(20, 30):
            records.append(record(index, net=-1.0, hour=17, symbol="DOGE/USD", volume_ratio=5.0))
        for index in range(30, 50):
            records.append(record(index, net=0.4, hour=17, symbol="UNI/USD", volume_ratio=2.5))
        for index in range(50, 60):
            records.append(record(index, net=-0.3, hour=9, symbol="SOL/USD", volume_ratio=5.0))

        ledger.evaluations = [
            {
                "variant_id": "tighter",
                "sample_size": len(records),
                "net_return_after_costs": round(sum(float(item["net_return_after_costs"]) for item in records) / len(records), 6),
                "win_rate": round(sum(1 for item in records if float(item["net_return_after_costs"]) > 0) / len(records), 6),
                "drawdown": 0.2,
                "symbols_tested": sorted({str(item["symbol"]) for item in records}),
                "recommended_status": "evaluated",
                "evaluated_at": now,
                "raw_json": {
                    "diagnostics": {
                        "params_hash": "hash-tighter",
                        "generated_signal_count": len(records),
                        "generated_proposal_count": len(records),
                        "usable_decision_count": len(records),
                        "decision_fingerprints": [str(item["decision_fingerprint"]) for item in records],
                        "decision_outcome_records": records,
                        "decision_set_hash": "tighter",
                    }
                },
            }
        ]

        built = StrategyVariantRobustnessValidationReport(
            config=_service_config(),
            usage_ledger=ledger,
        ).build_report(
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
        )
        by_name = {item["variant_filter"]: item for item in built["variants"]}
        time_filter = by_name["local_min_pullback_tighter_110_plus_exclude_entry_time_16_19"]

        self.assertEqual(time_filter["walk_forward"]["derived_from_earlier_period"], "yes")
        self.assertEqual(time_filter["walk_forward"]["survives_out_of_sample"], "no")
        self.assertIn(time_filter["final_recommendation"], {"weak_candidate_needs_more_data", "overfit_likely"})
        self.assertEqual(
            by_name["local_min_pullback_tighter_110_plus_exclude_volume_ratio_ge_400"]
            ["random_no_signal_comparison"]["available"],
            "yes",
        )
        self.assertEqual(
            by_name["local_min_pullback_tighter_110_plus_exclude_volume_ratio_ge_400"]
            ["random_no_signal_comparison"]["comparison_mode"],
            "unrestricted_parent_pool_due_to_degenerate_volume_match",
        )
        self.assertEqual(
            time_filter["strongest_bucket_removal_survival"]["strongest_symbol"]
            ["edge_survives_after_removal"],
            "no",
        )
        self.assertEqual(
            by_name["local_min_pullback_tighter_110_plus_exclude_volume_ratio_ge_400"]
            ["strongest_bucket_removal_survival"]["strongest_symbol"]["edge_survives_after_removal"],
            "yes",
        )
        self.assertIn("rows", by_name["local_min_pullback_tighter_110"]["leave_one_symbol_out"])

    def test_variant_forward_validation_watch_separates_backtest_from_forward_shadow(self) -> None:
        ledger = _FakeVariantLedger()
        freeze_at = datetime(2026, 6, 1, 0, 0).astimezone()
        ledger.definitions = [
            {
                "variant_id": "tighter",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.1},
                "generation_reason": "local_min_pullback_tighter_110",
            },
        ]

        backtest_records = [
            {
                "decision_fingerprint": f"bt-{index}",
                "symbol": "BTC/USD",
                "source": "coinbase",
                "proposed_at": (freeze_at - timedelta(days=20 - index)).isoformat(),
                "net_return_after_costs": 0.5,
                "outcome_status": "target_hit",
                "movement_pct": -1.4,
                "pullback_pct": 1.4,
                "volume_ratio_20": 2.5,
                "max_adverse_excursion_pct": -0.1,
            }
            for index in range(20)
        ]
        ledger.evaluations = [
            {
                "variant_id": "tighter",
                "sample_size": len(backtest_records),
                "net_return_after_costs": 0.5,
                "win_rate": 1.0,
                "drawdown": 0.1,
                "symbols_tested": ["BTC/USD"],
                "recommended_status": "evaluated",
                "evaluated_at": freeze_at,
                "raw_json": {
                    "diagnostics": {
                        "params_hash": "hash-tighter",
                        "generated_signal_count": len(backtest_records),
                        "generated_proposal_count": len(backtest_records),
                        "usable_decision_count": len(backtest_records),
                        "decision_fingerprints": [str(item["decision_fingerprint"]) for item in backtest_records],
                        "decision_outcome_records": backtest_records,
                        "decision_set_hash": "tighter",
                    }
                },
            }
        ]

        def forward_row(index: int, *, proposed_at: datetime, volume_ratio: float, net: float = 0.4) -> dict[str, object]:
            return {
                "proposal_id": f"fw-{index}",
                "checkpoint_code": "1h",
                "checkpoint_minutes": 60,
                "strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "source": "coinbase",
                "symbol": "BTC/USD",
                "proposed_at": proposed_at,
                "evaluated_at": proposed_at + timedelta(hours=1),
                "outcome_status": "target_hit" if net > 0 else "stop_hit",
                "realized_return_pct": net,
                "max_adverse_excursion_pct": -0.1,
                "proposal_raw_json": {
                    "movement_pct": -1.35,
                    "volume_ratio": volume_ratio,
                },
                "raw_json": {},
            }

        ledger.shadow_outcomes.append(
            forward_row(999, proposed_at=freeze_at - timedelta(hours=1), volume_ratio=2.5)
        )
        for index in range(8):
            ledger.shadow_outcomes.append(
                forward_row(index, proposed_at=freeze_at + timedelta(hours=index + 1), volume_ratio=2.5)
            )
        for index in range(8, 12):
            ledger.shadow_outcomes.append(
                forward_row(index, proposed_at=freeze_at + timedelta(hours=index + 1), volume_ratio=5.0)
            )

        built = StrategyVariantForwardValidationWatchReport(
            config=_service_config(),
            usage_ledger=ledger,
        ).build_report(
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
        )
        by_name = {item["frozen_branch_name"]: item for item in built["branches"]}
        tighter = by_name["local_min_pullback_tighter_110"]
        volume_filtered = by_name["local_min_pullback_tighter_110 + exclude_volume_ratio_ge_400"]

        self.assertEqual(built["historical_source"], "strategy_variant_evaluations_backtest_before_freeze")
        self.assertEqual(built["forward_source"], "shadow_trade_outcomes_after_freeze")
        self.assertEqual(tighter["original_backtest_decisions"], 20)
        self.assertEqual(tighter["new_forward_shadow_decisions_since_freeze"], 12)
        self.assertEqual(tighter["forward_verdict"], "confirming")
        self.assertEqual(volume_filtered["new_forward_shadow_decisions_since_freeze"], 8)
        self.assertEqual(volume_filtered["forward_verdict"], "too_early")

    def test_crypto_pullback_forward_watch_status_summarizes_frozen_branches(self) -> None:
        ledger = _FakeVariantLedger()
        freeze_at = datetime(2026, 6, 1, 0, 0).astimezone()
        ledger.definitions = [
            {
                "variant_id": "tighter",
                "base_strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "timeframe": "1Hour",
                "params_json": {"min_pullback_pct": 1.1},
                "generation_reason": "local_min_pullback_tighter_110",
            },
        ]
        ledger.evaluations = [
            {
                "variant_id": "tighter",
                "sample_size": 20,
                "net_return_after_costs": 0.5,
                "win_rate": 1.0,
                "evaluated_at": freeze_at,
                "raw_json": {"diagnostics": {"params_hash": "hash-tighter"}},
            }
        ]

        def forward_row(index: int, *, volume_ratio: float, net: float = 0.4) -> dict[str, object]:
            proposed_at = freeze_at + timedelta(hours=index + 1)
            return {
                "proposal_id": f"fw-{index}",
                "checkpoint_code": "1h",
                "checkpoint_minutes": 60,
                "strategy_id": "crypto_pullback.extreme_drop_reversal_watch",
                "profile_id": "extreme_drop_reversal_watch",
                "source": "coinbase",
                "symbol": "BTC/USD",
                "proposed_at": proposed_at,
                "evaluated_at": proposed_at + timedelta(hours=1),
                "outcome_status": "target_hit" if net > 0 else "stop_hit",
                "realized_return_pct": net,
                "proposal_raw_json": {
                    "movement_pct": -1.35,
                    "volume_ratio": volume_ratio,
                },
                "raw_json": {},
            }

        for index in range(8):
            ledger.shadow_outcomes.append(forward_row(index, volume_ratio=2.5))
        for index in range(8, 12):
            ledger.shadow_outcomes.append(forward_row(index, volume_ratio=5.0))

        summary = CryptoPullbackForwardWatchStatus(
            config=_service_config(),
            usage_ledger=ledger,
        ).build_summary()

        self.assertEqual(summary["branch_count_under_forward_watch"], 4)
        self.assertEqual(summary["newest_freeze_timestamp"], freeze_at)
        self.assertEqual(summary["new_forward_decisions_since_freeze"], 40)
        self.assertEqual(summary["best_forward_verdict"], "confirming")
        self.assertEqual(summary["any_branch_confirming"], "yes")
        self.assertEqual(summary["paper_approval_reminder"], "no_branch_paper_approved; monitoring_only")

    def test_controlled_fixture_can_change_decision_set_hash(self) -> None:
        ledger = _FakeVariantLedger()
        service = StrategyVariantResearchService(config=_service_config(), usage_ledger=ledger)
        baseline_hash = service._decision_set_hash(["aaa", "bbb"])
        changed_hash = service._decision_set_hash(["aaa", "ccc"])
        self.assertNotEqual(baseline_hash, changed_hash)

    def test_diagnostics_cli_renders_read_only_report(self) -> None:
        original_reporter = main_module.StrategyVariantDiagnosticsReport
        original_argv = sys.argv
        sys.argv = [
            "main.py",
            "--strategy-variant-diagnostics",
            "--base-strategy",
            "mean_reversion.snapback",
        ]

        class _Report:
            def render(self, **_kwargs) -> str:
                return (
                    "Strategy Variant Diagnostics\n"
                    "Research-only diagnostic. No paper or live approval has been changed."
                )

        main_module.StrategyVariantDiagnosticsReport = _Report
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.StrategyVariantDiagnosticsReport = original_reporter
            sys.argv = original_argv

        self.assertIn("Strategy Variant Diagnostics", stdout.getvalue())
        self.assertIn(
            "Research-only diagnostic. No paper or live approval has been changed.",
            stdout.getvalue(),
        )

    def test_variant_loss_attribution_cli_renders_read_only_report(self) -> None:
        original_reporter = main_module.StrategyVariantLossAttributionReport
        original_argv = sys.argv
        sys.argv = [
            "main.py",
            "--strategy-variant-loss-attribution",
            "--base-strategy",
            "crypto_pullback.extreme_drop_reversal_watch",
            "--timeframe",
            "1Hour",
        ]

        class _Report:
            def render(self, **_kwargs) -> str:
                return (
                    "Strategy Variant Loss Attribution\n"
                    "Research-only loss attribution. No paper or live approval has been changed."
                )

        main_module.StrategyVariantLossAttributionReport = _Report
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.StrategyVariantLossAttributionReport = original_reporter
            sys.argv = original_argv

        self.assertIn("Strategy Variant Loss Attribution", stdout.getvalue())
        self.assertIn(
            "Research-only loss attribution. No paper or live approval has been changed.",
            stdout.getvalue(),
        )

    def test_drawdown_regime_attribution_cli_renders_read_only_report(self) -> None:
        original_reporter = main_module.StrategyVariantDrawdownRegimeAttributionReport
        original_argv = sys.argv
        sys.argv = [
            "main.py",
            "--strategy-variant-drawdown-regime-attribution",
            "--base-strategy",
            "crypto_pullback.extreme_drop_reversal_watch",
            "--timeframe",
            "1Hour",
            "--variant-id",
            "14996a7d95f1",
        ]

        class _Report:
            def render(self, **kwargs) -> str:
                return (
                    "Strategy Variant Drawdown Regime Attribution\n"
                    f"variant_id={kwargs['variant_id']}\n"
                    "Research-only drawdown regime attribution. No paper/live/alert/current-candidate/promotion setting has been changed."
                )

        main_module.StrategyVariantDrawdownRegimeAttributionReport = _Report
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.StrategyVariantDrawdownRegimeAttributionReport = original_reporter
            sys.argv = original_argv

        self.assertIn("Strategy Variant Drawdown Regime Attribution", stdout.getvalue())
        self.assertIn("variant_id=14996a7d95f1", stdout.getvalue())
        self.assertIn(
            "No paper/live/alert/current-candidate/promotion setting has been changed.",
            stdout.getvalue(),
        )

    def test_pullback_severity_regime_filter_branch_cli_renders_read_only_report(self) -> None:
        original_reporter = main_module.StrategyVariantPullbackSeverityRegimeFilterBranchReport
        original_argv = sys.argv
        sys.argv = [
            "main.py",
            "--strategy-variant-pullback-severity-regime-filter-branch",
            "--base-strategy",
            "crypto_pullback.extreme_drop_reversal_watch",
            "--timeframe",
            "1Hour",
            "--variant-id",
            "14996a7d95f1",
        ]

        class _Report:
            def render(self, **kwargs) -> str:
                return (
                    "Strategy Variant Pullback Severity Regime-Filter Branch\n"
                    f"variant_id={kwargs['variant_id']}\n"
                    "Research-only pullback severity regime-filter branch. No paper/live/alert/current-candidate/promotion setting has been changed."
                )

        main_module.StrategyVariantPullbackSeverityRegimeFilterBranchReport = _Report
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.StrategyVariantPullbackSeverityRegimeFilterBranchReport = original_reporter
            sys.argv = original_argv

        self.assertIn("Strategy Variant Pullback Severity Regime-Filter Branch", stdout.getvalue())
        self.assertIn("variant_id=14996a7d95f1", stdout.getvalue())
        self.assertIn(
            "No paper/live/alert/current-candidate/promotion setting has been changed.",
            stdout.getvalue(),
        )

    def test_persist_pullback_severity_filtered_candidate_cli_renders_safety_report(self) -> None:
        original_reporter = main_module.StrategyVariantPullbackSeverityCandidatePersistenceReport
        original_argv = sys.argv
        sys.argv = [
            "main.py",
            "--persist-pullback-severity-filtered-research-candidate",
            "--base-strategy",
            "crypto_pullback.extreme_drop_reversal_watch",
            "--timeframe",
            "1Hour",
            "--variant-id",
            "14996a7d95f1",
        ]

        class _Report:
            def render(self, **kwargs) -> str:
                return (
                    "Persist Pullback Severity Filtered Research Candidate\n"
                    f"base_variant_id={kwargs['base_variant_id']}\n"
                    "Research-only persistence. No paper/live/alert/current-candidate/promotion setting has been changed."
                )

        main_module.StrategyVariantPullbackSeverityCandidatePersistenceReport = _Report
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.StrategyVariantPullbackSeverityCandidatePersistenceReport = original_reporter
            sys.argv = original_argv

        self.assertIn("Persist Pullback Severity Filtered Research Candidate", stdout.getvalue())
        self.assertIn("base_variant_id=14996a7d95f1", stdout.getvalue())
        self.assertIn(
            "No paper/live/alert/current-candidate/promotion setting has been changed.",
            stdout.getvalue(),
        )

    def test_variant_loss_filter_sweep_cli_renders_read_only_report(self) -> None:
        original_reporter = main_module.StrategyVariantLossFilterSweepReport
        original_argv = sys.argv
        sys.argv = [
            "main.py",
            "--strategy-variant-loss-filter-sweep",
            "--base-strategy",
            "crypto_pullback.extreme_drop_reversal_watch",
            "--timeframe",
            "1Hour",
        ]

        class _Report:
            def render(self, **_kwargs) -> str:
                return (
                    "Strategy Variant Loss-Informed Filter Sweep\n"
                    "Research-only loss-informed filter sweep. No paper or live approval has been changed."
                )

        main_module.StrategyVariantLossFilterSweepReport = _Report
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.StrategyVariantLossFilterSweepReport = original_reporter
            sys.argv = original_argv

        self.assertIn("Strategy Variant Loss-Informed Filter Sweep", stdout.getvalue())
        self.assertIn(
            "Research-only loss-informed filter sweep. No paper or live approval has been changed.",
            stdout.getvalue(),
        )

    def test_variant_robustness_validation_cli_renders_read_only_report(self) -> None:
        original_reporter = main_module.StrategyVariantRobustnessValidationReport
        original_argv = sys.argv
        sys.argv = [
            "main.py",
            "--strategy-variant-robustness-validation",
            "--base-strategy",
            "crypto_pullback.extreme_drop_reversal_watch",
            "--timeframe",
            "1Hour",
        ]

        class _Report:
            def render(self, **_kwargs) -> str:
                return (
                    "Strategy Variant Robustness Validation\n"
                    "Research-only robustness validation. No paper or live approval has been changed."
                )

        main_module.StrategyVariantRobustnessValidationReport = _Report
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.StrategyVariantRobustnessValidationReport = original_reporter
            sys.argv = original_argv

        self.assertIn("Strategy Variant Robustness Validation", stdout.getvalue())
        self.assertIn(
            "Research-only robustness validation. No paper or live approval has been changed.",
            stdout.getvalue(),
        )

    def test_variant_forward_validation_watch_cli_renders_read_only_report(self) -> None:
        original_reporter = main_module.StrategyVariantForwardValidationWatchReport
        original_argv = sys.argv
        sys.argv = [
            "main.py",
            "--strategy-variant-forward-validation-watch",
            "--base-strategy",
            "crypto_pullback.extreme_drop_reversal_watch",
            "--timeframe",
            "1Hour",
        ]

        class _Report:
            def render(self, **_kwargs) -> str:
                return (
                    "Strategy Variant Forward Validation Watch\n"
                    "Research-only forward validation watch. No paper/live/alert/current-candidate/promotion setting has been changed."
                )

        main_module.StrategyVariantForwardValidationWatchReport = _Report
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.StrategyVariantForwardValidationWatchReport = original_reporter
            sys.argv = original_argv

        self.assertIn("Strategy Variant Forward Validation Watch", stdout.getvalue())
        self.assertIn(
            "Research-only forward validation watch. No paper/live/alert/current-candidate/promotion setting has been changed.",
            stdout.getvalue(),
        )


def _sqlite_config(path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        usage_ledger_db_path=path,
        operations_db_backend_preference="sqlite",
        postgres_configured=False,
        database_url="",
        database_url_source="",
        provider_pricing={},
        paper_execution_enabled=False,
        live_execution_enabled=False,
    )


def _service_config() -> SimpleNamespace:
    return SimpleNamespace(
        usage_ledger_db_path=Path("/tmp/unused.sqlite3"),
        operations_db_backend_preference="sqlite",
        postgres_configured=False,
        database_url="",
        database_url_source="",
        provider_pricing={},
        paper_execution_enabled=False,
        live_execution_enabled=False,
        shadow_stop_loss_pct=0.02,
        shadow_target_multiple=1.75,
        shadow_min_opportunity_score=55.0,
        discovery_target_count=20,
        shadow_proposal_cooldown_minutes=60,
        shadow_proposal_limit=2,
        shadow_checkpoint_windows=("1h", "1d"),
        shadow_execution_spread_bps=5.0,
        shadow_entry_slippage_bps=2.0,
        shadow_exit_slippage_bps=2.0,
        shadow_fixed_round_trip_cost_usd=0.05,
        shadow_profit_target_ladder_pct=(1.25, 2.0, 3.0),
        paper_execution_default_notional_usd=10.0,
        historical_replay_default_days=5,
        historical_replay_max_timestamps=500,
        discovery_equity_symbols=("AAPL", "MSFT"),
        discovery_crypto_symbols=("BTC/USD", "ETH/USD"),
        crypto_momentum_stop_loss_pct=0.01,
        crypto_momentum_target_multiple=2.0,
        crypto_momentum_min_signal_score=60.0,
        crypto_momentum_min_movement_pct=0.15,
        crypto_momentum_max_movement_pct=2.5,
        crypto_momentum_min_discovery_score=2.5,
        crypto_momentum_min_trade_count=2,
        research_min_proposals=50,
        research_min_net_return_pct=10.0,
        research_min_net_win_rate=0.55,
    )


if __name__ == "__main__":
    unittest.main()
