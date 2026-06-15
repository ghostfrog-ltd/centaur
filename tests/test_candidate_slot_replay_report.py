from __future__ import annotations

import contextlib
from datetime import datetime, timezone
from io import StringIO
from types import SimpleNamespace
import sys
import unittest

import main as main_module
from app.framework.reporting.candidate_slot_replay import CandidateSlotReplayReport


VARIANT_ID = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655"


class _Ledger:
    def __init__(self) -> None:
        self.definitions = [
            {
                "variant_id": VARIANT_ID,
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_6ac8a2d355",
                "timeframe": "1Hour",
                "enabled": 0,
                "evaluation_status": "paper_candidate_requires_manual_approval",
                "generation_reason": "research_expansion_candidate",
                "params_json": {
                    "stop_loss_pct": 0.01,
                    "target_multiple": 1.1,
                    "holding_window_minutes": 240,
                    "min_trade_count": 40,
                },
            }
        ]
        self.promotion = {"paper_approved": False, "live_approved": False, "stage": "research_only"}

    def list_strategy_variant_definitions(self, **_kwargs):
        return [dict(row) for row in self.definitions]

    def summarize_historical_bar_coverage(self, *, asset_class, symbols, timeframes):
        rows = []
        for symbol in symbols:
            for timeframe in timeframes:
                rows.append(
                    {
                        "symbol": symbol,
                        "timeframe": timeframe,
                        "row_count": 2000,
                        "earliest_bar_timestamp": datetime(2021, 1, 1, tzinfo=timezone.utc),
                        "latest_bar_timestamp": datetime(2026, 1, 1, tzinfo=timezone.utc),
                        "sources": ["alpaca_market_data"],
                        "venues": [],
                    }
                )
        return rows

    def summarize_historical_bars_range(self, **kwargs):
        return {
            "matching_rows": 6000,
            "distinct_timestamps": 2000,
            "earliest_bar_timestamp": kwargs.get("start_at"),
            "latest_bar_timestamp": kwargs.get("end_at"),
        }

    def get_strategy_promotion(self, **_kwargs):
        return dict(self.promotion)

    def record_strategy_promotion_evaluation(self, **_kwargs):
        raise AssertionError("slot replay must not write promotion evaluations")

    def approve_strategy_for_paper(self, **_kwargs):
        raise AssertionError("slot replay must not approve paper")

    def update_strategy_variant_definition_status(self, **_kwargs):
        raise AssertionError("slot replay must not update variant status")

    def set_strategy_variant_enabled(self, **_kwargs):
        raise AssertionError("slot replay must not enable variants")


class _VariantService:
    def __init__(
        self,
        outcomes=None,
        supported=None,
        current_runtime_outcomes=None,
        through_runtime_outcomes=None,
    ) -> None:
        self.outcomes = outcomes if outcomes is not None else _overlapping_outcomes()
        self.current_runtime_outcomes = current_runtime_outcomes
        self.through_runtime_outcomes = through_runtime_outcomes
        self.supported = supported or {
            "stop_loss_pct",
            "target_multiple",
            "holding_window_minutes",
            "min_trade_count",
        }
        self.collect_calls: list[dict[str, object]] = []
        self.profile_from_variant_calls: list[dict[str, object]] = []

    def _resolve_profile(self, *, base_strategy_id, profile_id, timeframe):
        return SimpleNamespace(
            strategy_id=base_strategy_id,
            profile_id=profile_id,
            family="mean_reversion",
            asset_classes=("equity",),
            stop_loss_pct=0.01,
            target_multiple=1.1,
            holding_window_minutes=240,
            parameters={},
        )

    def _profile_from_variant(self, *, profile, variant):
        self.profile_from_variant_calls.append({"profile": profile, "variant": dict(variant)})
        params = dict(variant.get("params_json", {}) or {})
        return SimpleNamespace(
            strategy_id=profile.strategy_id,
            profile_id=profile.profile_id,
            family=profile.family,
            asset_classes=profile.asset_classes,
            stop_loss_pct=float(params.get("stop_loss_pct", profile.stop_loss_pct)),
            target_multiple=float(params.get("target_multiple", profile.target_multiple)),
            holding_window_minutes=int(
                params.get("holding_window_minutes", profile.holding_window_minutes)
            ),
            parameters=params,
        )

    def safe_variable_params(self, **_kwargs):
        return [{"name": name} for name in sorted(self.supported)]

    def collect_variant_outcomes(self, **kwargs):
        self.collect_calls.append(dict(kwargs))
        exit_policy = dict(kwargs.get("exit_policy", {}) or {})
        mode = str(exit_policy.get("mode", "") or "")
        outcomes = self.outcomes
        if mode == "current_paper_runtime_replay" and self.current_runtime_outcomes is not None:
            outcomes = self.current_runtime_outcomes
        if (
            mode == "candidate_contract_through_paper_runtime_replay"
            and self.through_runtime_outcomes is not None
        ):
            outcomes = self.through_runtime_outcomes
        return {
            "outcomes": list(outcomes),
            "diagnostics": {
                "bars_loaded": 6000,
                "generated_signal_count": len(outcomes),
                "generated_proposal_count": len(outcomes),
                "usable_decision_count": len(outcomes),
            },
            "candidates_evaluated": len(outcomes),
            "proposals_count": len(outcomes),
            "symbols_tested": ["AAA"],
        }


class CandidateSlotReplayReportTests(unittest.TestCase):
    def _report(self, *, service=None, ledger=None) -> CandidateSlotReplayReport:
        return CandidateSlotReplayReport(
            config=_config(),
            usage_ledger=ledger or _Ledger(),
            variant_service=service or _VariantService(),
        )

    def _build(self, report: CandidateSlotReplayReport, **overrides):
        kwargs = {
            "base_strategy_id": "mean_reversion.snapback",
            "profile_id": "snapback_generated_equity_6ac8a2d355",
            "timeframe": "1Hour",
            "variant_id": VARIANT_ID,
            "lookback_years": 3,
            "starting_bankroll": 100,
            "slot_size": 10,
            "max_slots": 10,
        }
        kwargs.update(overrides)
        return report.build_report(**kwargs)

    def test_exact_variant_is_used_and_unknown_variant_fails_clearly(self) -> None:
        service = _VariantService()
        built = self._build(self._report(service=service))
        self.assertEqual(built["candidate_variant_id"], VARIANT_ID)
        self.assertEqual(service.collect_calls[0]["variant"]["variant_id"], VARIANT_ID)
        self.assertEqual(service.profile_from_variant_calls[0]["variant"]["variant_id"], VARIANT_ID)

        with self.assertRaisesRegex(ValueError, "unknown_variant_id=missing"):
            self._build(self._report(), variant_id="missing")

    def test_fixed_ten_slot_simulation_skips_when_full_and_calculates_dollars(self) -> None:
        built = self._build(self._report())
        self.assertEqual(built["starting_bankroll_usd"], 100)
        self.assertEqual(built["slot_size_usd"], 10)
        self.assertEqual(built["max_slots"], 10)
        self.assertEqual(built["max_open_slots_used"], 10)
        self.assertEqual(built["trades_taken"], 10)
        self.assertEqual(built["signals_skipped_no_free_slot"], 2)
        self.assertEqual(built["skipped_profit_estimate_usd"], 0.2)
        self.assertEqual(built["ending_bankroll_usd"], 101.0)
        self.assertEqual(built["net_profit_usd"], 1.0)
        self.assertEqual(built["paper_trading_allowed"], "no")
        self.assertEqual(built["live_trading_allowed"], "no")

    def test_overrides_are_report_only_and_supported_overrides_are_consumed(self) -> None:
        service = _VariantService()
        built = self._build(
            self._report(service=service),
            stop_loss_pct=0.01,
            profit_target_pct=0.0165,
        )
        self.assertEqual(built["report_only_override"], "yes")
        self.assertEqual(built["persisted_variant_changed"], "no")
        self.assertEqual(built["applied_overrides"]["profit_target_pct"], 0.0165)
        self.assertEqual(
            service.collect_calls[0]["variant"]["params_json"]["target_multiple"],
            1.65,
        )
        self.assertEqual(built["paper_trading_allowed"], "no")
        self.assertEqual(built["live_trading_allowed"], "no")

    def test_unsupported_override_fails_closed(self) -> None:
        service = _VariantService(supported={"stop_loss_pct"})
        with self.assertRaisesRegex(ValueError, "unsupported_report_only_override=profit_target_pct"):
            self._build(self._report(service=service), profit_target_pct=0.0165)

    def test_safety_state_does_not_change_approval_or_enabled_variant(self) -> None:
        built = self._build(self._report())
        self.assertEqual(built["strategy_promotions_write"], "no")
        self.assertEqual(built["enabled_variant_write"], "no")
        self.assertEqual(built["promotion_state_changed"], "no")
        self.assertEqual(built["enabled_variant_changed"], "no")
        self.assertEqual(built["paper_orders_placed"], 0)
        self.assertEqual(built["live_trades_placed"], 0)

    def test_execution_contract_separates_current_runtime_drag_from_exact_contract_readiness(self) -> None:
        service = _VariantService()
        built = self._build(self._report(service=service))
        self.assertEqual(built["variant_id"], VARIANT_ID)
        self.assertEqual(built["replay_stop_loss_pct"], 0.01)
        self.assertEqual(built["replay_target_pct"], 0.011)
        self.assertEqual(built["replay_target_multiple"], 1.1)
        self.assertEqual(built["replay_holding_window_minutes"], 240)
        self.assertEqual(built["paper_runtime_stop_loss_pct"], 0.01)
        self.assertIsNone(built["paper_runtime_target_pct"])
        self.assertIsNone(built["paper_runtime_target_multiple"])
        self.assertEqual(built["paper_runtime_profit_capture_pct"], 0.0165)
        self.assertEqual(built["paper_runtime_managed_exit_policy"], "profit_after_1h_else_1d")
        self.assertEqual(built["paper_runtime_profit_exit_window_minutes"], 60)
        self.assertEqual(built["paper_runtime_max_hold_window_minutes"], 1440)
        self.assertEqual(built["paper_would_execute_exact_same_rules"], "no")
        self.assertEqual(
            built["runtime_contract"]["paper_approval_readiness"],
            "blocked_replay_runtime_contract_mismatch",
        )
        self.assertEqual(
            built["paper_approval_readiness"],
            "ready_for_manual_paper_approval",
        )
        self.assertEqual(built["paper_approval_readiness_blockers"], [])
        self.assertIn("candidate_contract_replay", built["replay_modes"])
        self.assertIn("current_paper_runtime_replay", built["replay_modes"])
        self.assertIn("candidate_contract_through_paper_runtime_replay", built["replay_modes"])
        self.assertEqual(built["paper_runtime_uses_candidate_contract"], "yes")
        self.assertIn(
            "runtime_profit_capture_differs_from_replay_target",
            built["runtime_contract"]["paper_approval_readiness_blockers"],
        )
        self.assertNotIn(
            "runtime_equity_no_weekend_carry_not_modelled_by_shadow_replay",
            built["runtime_contract"]["paper_approval_readiness_blockers"],
        )
        current_policy = service.collect_calls[1]["exit_policy"]
        through_policy = service.collect_calls[2]["exit_policy"]
        self.assertEqual(current_policy["equity_entry_cutoff_minutes_before_close"], 15)
        self.assertEqual(current_policy["equity_flatten_minutes_before_close"], 5)
        self.assertTrue(current_policy["equity_no_overnight_carry_enabled"])
        self.assertEqual(through_policy["equity_entry_cutoff_minutes_before_close"], 15)
        self.assertEqual(through_policy["equity_flatten_minutes_before_close"], 5)
        self.assertTrue(through_policy["equity_no_overnight_carry_enabled"])

    def test_mode_comparison_reports_runtime_drag_without_collapsing_strategy_quality(self) -> None:
        service = _VariantService(
            outcomes=[
                _outcome(
                    symbol="AAA",
                    proposed_at="2024-01-03T10:00:00+00:00",
                    evaluated_at="2024-01-03T14:00:00+00:00",
                    realized_return_pct=1.0,
                )
            ],
            current_runtime_outcomes=[
                _outcome(
                    symbol="AAA",
                    proposed_at="2024-01-03T10:00:00+00:00",
                    evaluated_at="2024-01-04T10:00:00+00:00",
                    realized_return_pct=-0.5,
                )
            ],
            through_runtime_outcomes=[
                _outcome(
                    symbol="AAA",
                    proposed_at="2024-01-03T10:00:00+00:00",
                    evaluated_at="2024-01-03T14:00:00+00:00",
                    realized_return_pct=1.0,
                )
            ],
        )

        built = self._build(self._report(service=service))

        self.assertEqual(built["candidate_contract_profit_usd"], 0.1)
        self.assertEqual(built["current_runtime_profit_usd"], -0.05)
        self.assertEqual(built["candidate_contract_through_runtime_profit_usd"], 0.1)
        self.assertEqual(built["runtime_drag_usd"], 0.15)
        self.assertEqual(built["paper_runtime_uses_candidate_contract"], "yes")
        self.assertEqual(built["paper_approval_readiness"], "ready_for_manual_paper_approval")
        self.assertEqual(built["paper_approval_readiness_blockers"], [])
        self.assertIn(
            "runtime_profit_capture_differs_from_replay_target",
            built["runtime_drag_reasons"],
        )

    def test_render_includes_runtime_mismatch_and_summary_tables(self) -> None:
        text = self._report().render(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            timeframe="1Hour",
            variant_id=VARIANT_ID,
            lookback_years=3,
            starting_bankroll=100,
            slot_size=10,
            max_slots=10,
        )
        self.assertIn(f"candidate_variant_id={VARIANT_ID}", text)
        self.assertIn("coverage_status=pass", text)
        self.assertIn("sample_size=12", text)
        self.assertIn("starting_bankroll_usd=100.0", text)
        self.assertIn("ending_bankroll_usd=101.0", text)
        self.assertIn("monthly_pnl_table", text)
        self.assertIn("yearly_pnl_table", text)
        self.assertIn("symbol_pnl_table", text)
        self.assertIn("replay_vs_runtime_exit_rules_mismatch=yes", text)
        self.assertIn("variant_id=mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655", text)
        self.assertIn("paper_runtime_stop_loss_pct=0.01", text)
        self.assertIn("paper_runtime_profit_capture_pct=0.0165", text)
        self.assertIn("paper_would_execute_exact_same_rules=no", text)
        self.assertIn("current_runtime_contract_readiness=blocked_replay_runtime_contract_mismatch", text)
        self.assertIn("Replay Mode Comparison", text)
        self.assertIn("candidate_contract_profit_usd=", text)
        self.assertIn("current_runtime_profit_usd=", text)
        self.assertIn("candidate_contract_through_runtime_profit_usd=", text)
        self.assertIn("runtime_drag_usd=", text)
        self.assertIn("paper_runtime_uses_candidate_contract=yes", text)
        self.assertIn("paper_approval_readiness=ready_for_manual_paper_approval", text)
        self.assertIn("paper_approval_readiness_blockers=-", text)
        self.assertIn("current_runtime_contract_blockers=", text)
        self.assertIn("paper_trading_allowed=no", text)
        self.assertIn("live_trading_allowed=no", text)
        self.assertIn("paper_orders_placed=0", text)
        self.assertIn("live_trades_placed=0", text)

    def test_slot_count_sweep_reports_optional_what_if_rows(self) -> None:
        built = self._build(self._report(), slot_count_sweep=[1, 3, 10])
        rows = {row["slot_count"]: row for row in built["slot_count_sweep"]}
        self.assertEqual(rows[1]["trades_taken"], 1)
        self.assertEqual(rows[1]["skipped"], 11)
        self.assertEqual(rows[10]["trades_taken"], 10)

    def test_cli_wires_candidate_slot_replay_report(self) -> None:
        original_reporter = main_module.CandidateSlotReplayReport
        original_argv = sys.argv
        captured: dict[str, object] = {}

        class _Reporter:
            def render(self, **kwargs):
                captured.update(kwargs)
                return "Candidate Slot Replay Report\npaper_trading_allowed=no\nlive_trading_allowed=no"

        main_module.CandidateSlotReplayReport = _Reporter
        sys.argv = [
            "main.py",
            "--candidate-slot-replay-report",
            "--base-strategy",
            "mean_reversion.snapback",
            "--profile-id",
            "snapback_generated_equity_6ac8a2d355",
            "--timeframe",
            "1Hour",
            "--variant-id",
            VARIANT_ID,
            "--lookback-years",
            "3",
            "--starting-bankroll",
            "100",
            "--slot-size",
            "10",
            "--max-slots",
            "10",
        ]
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.CandidateSlotReplayReport = original_reporter
            sys.argv = original_argv
        self.assertIn("Candidate Slot Replay Report", stdout.getvalue())
        self.assertEqual(captured["variant_id"], VARIANT_ID)
        self.assertEqual(captured["max_slots"], 10)


def _config():
    return SimpleNamespace(
        discovery_equity_symbols=("AAA", "BBB", "CCC"),
        discovery_crypto_symbols=(),
        paper_execution_profit_capture_pct=0.0165,
        paper_execution_default_notional_usd=10.0,
        paper_execution_max_open_positions=10,
        paper_execution_equity_friday_entry_cutoff_minutes_before_close=15,
        paper_execution_equity_friday_flatten_minutes_before_close=5,
        paper_execution_equity_no_weekend_carry_enabled=True,
    )


def _overlapping_outcomes():
    return [
        _outcome(
            symbol="AAA",
            proposed_at="2024-01-03T10:00:00+00:00",
            evaluated_at="2024-01-03T14:00:00+00:00",
            realized_return_pct=1.0,
        )
        for _idx in range(12)
    ]


def _outcome(*, symbol, proposed_at, evaluated_at, realized_return_pct):
    return {
        "evaluated_at": evaluated_at,
        "checkpoint_minutes": 240,
        "outcome_status": "target_hit" if realized_return_pct > 0 else "stop_hit",
        "realized_return_pct": realized_return_pct,
        "gross_realized_return_pct": realized_return_pct,
        "max_adverse_excursion_pct": -0.25,
        "proposal_context": {
            "symbol": symbol,
            "proposed_at": proposed_at,
        },
    }


if __name__ == "__main__":
    unittest.main()
