from __future__ import annotations

from datetime import datetime
import unittest

from app.framework.reporting.generated_candidate_replay_coverage import (
    GeneratedCandidateReplayCoverageReport,
)


class _StubCoverageLedger:
    def __init__(self) -> None:
        self.final_report = {
            "evaluated_at": datetime.fromisoformat("2026-06-13T13:03:50+01:00"),
            "raw_json": {
                "report_type": "research_god_cycle_final_report",
                "report_artifact_path": "/tmp/research-god-cycle.md",
                "new_strategy_ideas": {
                    "processed_ideas": [
                        {
                            "candidate_id": "generated.crypto_research.range_breakout.range_breakout_native_continuation_abc.1Hour.v1",
                            "candidate": "crypto_research.range_breakout/range_breakout_native_continuation_abc/1Hour",
                            "status": "failed_replay_prep",
                            "failure_category": "missing_data",
                            "failure_reason": "variant_research_completed_but_same_generated_candidate_remains_next_action",
                        },
                        {
                            "candidate_id": "generated.crypto_research.dip_rebound.dip_rebound_intraday_retest_def.15Min.v1",
                            "candidate": "crypto_research.dip_rebound/dip_rebound_intraday_retest_def/15Min",
                            "status": "failed_replay_prep",
                            "failure_category": "missing_data",
                            "failure_reason": "variant_research_completed_but_same_generated_candidate_remains_next_action",
                        },
                    ]
                },
            },
        }
        self.evaluation = {
            "variant_id": "generated.crypto_research.range_breakout.range_breakout_native_continuation_abc.1Hour.v1",
            "asset_class": "crypto",
            "sample_size": 0,
            "net_return_after_costs": 0.0,
            "recommended_status": "rejected",
            "symbols_tested": [],
            "raw_json": {
                "diagnostics": {
                    "replay_window_start": "2026-01-03T00:00:00+00:00",
                    "replay_window_end": "2026-01-05T00:00:00+00:00",
                    "bars_loaded": 5,
                    "stored_symbols_seen": ["BTC/USD"],
                    "eligible_replay_timestamps_count": 4,
                    "usable_decision_count": 0,
                    "configured_max_bars_per_symbol": 400,
                    "effective_max_bars_per_symbol": 400,
                }
            },
        }

    def list_strategy_variant_evaluations(self, **kwargs):
        if kwargs.get("variant_id") == self.evaluation["variant_id"]:
            return [dict(self.evaluation)]
        if kwargs.get("variant_id"):
            return []
        if kwargs.get("base_strategy_id") or kwargs.get("profile_id") or kwargs.get("timeframe"):
            return []
        return [dict(self.final_report)]

    def list_strategy_variant_definitions(self, **kwargs):
        base_strategy_id = kwargs.get("base_strategy_id", "")
        profile_id = kwargs.get("profile_id", "")
        timeframe = kwargs.get("timeframe", "")
        variant_id = (
            "generated.crypto_research.range_breakout.range_breakout_native_continuation_abc.1Hour.v1"
            if base_strategy_id == "crypto_research.range_breakout"
            else "generated.crypto_research.dip_rebound.dip_rebound_intraday_retest_def.15Min.v1"
        )
        template_id = (
            "crypto_range_breakout_native_continuation_v1"
            if base_strategy_id == "crypto_research.range_breakout"
            else "crypto_dip_rebound_intraday_retest_v1"
        )
        return [
            {
                "variant_id": variant_id,
                "base_strategy_id": base_strategy_id,
                "profile_id": profile_id,
                "timeframe": timeframe,
                "params_json": {
                    "__research_candidate_metadata__": {
                        "template_id": template_id,
                        "asset_class": "crypto",
                    }
                },
            }
        ]

    def summarize_historical_bar_coverage(self, **kwargs):
        timeframe = kwargs.get("timeframes", [""])[0]
        if timeframe == "1Hour":
            return [
                {
                    "symbol": "BTC/USD",
                    "timeframe": "1Hour",
                    "row_count": 10,
                    "earliest_bar_timestamp": datetime.fromisoformat("2026-01-01T00:00:00+00:00"),
                    "latest_bar_timestamp": datetime.fromisoformat("2026-01-10T00:00:00+00:00"),
                },
                {
                    "symbol": "ETH/USD",
                    "timeframe": "1Hour",
                    "row_count": 10,
                    "earliest_bar_timestamp": datetime.fromisoformat("2026-01-01T00:00:00+00:00"),
                    "latest_bar_timestamp": datetime.fromisoformat("2026-01-10T00:00:00+00:00"),
                },
            ]
        return []


class GeneratedCandidateReplayCoverageReportTests(unittest.TestCase):
    def test_reports_bounded_replay_slice_with_exact_reasons(self) -> None:
        report = GeneratedCandidateReplayCoverageReport.__new__(GeneratedCandidateReplayCoverageReport)
        report.usage_ledger = _StubCoverageLedger()
        report.write_artifact = False
        report._coverage_cache = {}

        built = report.build_report()

        self.assertEqual(built["processed_generated_candidates"], 2)
        first = built["candidate_coverage"][0]
        self.assertEqual(first["full_available_history_used"], "no")
        self.assertIn("replay_window_start_after_available_data_start", first["if_no_why_not"])
        self.assertIn("replay_loaded_symbol_subset", first["if_no_why_not"])
        self.assertIn("replay_loaded_fewer_rows_than_available_rows", first["if_no_why_not"])
        self.assertEqual(first["available_rows"], 20)
        self.assertEqual(first["replay_rows_used"], 5)
        self.assertEqual(first["available_symbols"], ["BTC/USD", "ETH/USD"])
        self.assertEqual(first["tested_symbols"], ["BTC/USD"])
        second = built["candidate_coverage"][1]
        self.assertEqual(second["actual_variant_evaluation_recorded"], "no")
        self.assertIn(
            "no_strategy_variant_evaluation_row_recorded_for_processed_generated_idea",
            second["if_no_why_not"],
        )

    def test_registry_reports_crypto_and_equity_separately(self) -> None:
        report = GeneratedCandidateReplayCoverageReport.__new__(GeneratedCandidateReplayCoverageReport)
        registry = report._template_registry()

        self.assertGreaterEqual(registry["crypto_templates_available_count"], 3)
        self.assertGreaterEqual(registry["equity_templates_available_count"], 3)
        self.assertIn("equity_volatility_breakout_research_v1", registry["equity_templates_available"])
        self.assertIn("equity_snapback_research_v1", registry["equity_templates_available"])
        self.assertIn("equity_liquidity_probe_research_v1", registry["equity_templates_available"])
        self.assertTrue(registry["equity_generated_template_expansion_plan"])
        planned_ids = {
            item["base_strategy_id"]
            for item in registry["equity_generated_template_expansion_plan"]
        }
        self.assertIn("momentum.volatility_breakout", planned_ids)
        self.assertIn("mean_reversion.snapback", planned_ids)


if __name__ == "__main__":
    unittest.main()
