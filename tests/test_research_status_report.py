from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
import unittest
from zoneinfo import ZoneInfo

from app.framework.reporting.research_status import ResearchStatusReport


class _ResearchLedger:
    def __init__(self, rows: list[dict[str, object]], decisions: list[dict[str, object]]) -> None:
        self.rows = rows
        self.decisions = decisions

    def list_recent_tick_runs(self, *, limit: int = 24) -> list[dict[str, object]]:
        return self.rows[:limit]

    def list_research_cycle_decisions(
        self,
        *,
        cycle_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, object]]:
        _ = limit
        if cycle_id:
            return [item for item in self.decisions if item["cycle_id"] == cycle_id]
        return list(self.decisions)

    def list_latest_research_cycle_decisions(self) -> list[dict[str, object]]:
        return list(self.decisions)

    def summarize_historical_bar_coverage(
        self,
        *,
        asset_class: str | None = None,
        symbols: list[str] | None = None,
        timeframes: list[str] | None = None,
    ) -> list[dict[str, object]]:
        _ = asset_class
        requested_symbols = list(symbols or [])
        requested_timeframes = list(timeframes or [])
        rows: list[dict[str, object]] = []
        for symbol in requested_symbols:
            for timeframe in requested_timeframes:
                rows.append(
                    {
                        "symbol": symbol,
                        "timeframe": timeframe,
                        "row_count": 6000,
                        "earliest_bar_timestamp": datetime(2025, 6, 6, 0, 0, tzinfo=ZoneInfo("UTC")),
                        "latest_bar_timestamp": datetime(2026, 6, 6, 0, 0, tzinfo=ZoneInfo("UTC")),
                        "distinct_bar_days": 365,
                    }
                )
        return rows

    def get_strategy_promotion(self, *, strategy_id: str, profile_id: str) -> dict[str, object] | None:
        if strategy_id == "crypto_pullback.downside_continuation_watch" and profile_id == "downside_continuation_watch":
            return None
        return {
            "strategy_id": strategy_id,
            "profile_id": profile_id,
            "paper_approved": 1,
            "stage": "paper_approved",
            "live_approved": 0,
            "max_paper_notional_usd": 10.0,
            "max_open_trades": 1,
            "cooldown_minutes": 30,
            "paper_execution_profile": 1,
            "research_only_profile": 0,
        }


class ResearchStatusReportTests(unittest.TestCase):
    def test_render_surfaces_recommendations_blockers_and_manual_approval_state(self) -> None:
        tz = ZoneInfo("UTC")
        reporter = ResearchStatusReport(
            config=SimpleNamespace(),
            usage_ledger=_ResearchLedger(
                [
                    {
                        "tick_id": "researchcycle-1",
                        "started_at": datetime(2026, 6, 6, 10, 0, tzinfo=tz),
                        "state_snapshot_json": {
                            "run": {
                                "pipeline": "research_cycle",
                                "timeframe": "15Min",
                                "days": 5,
                            },
                            "research_cycle": {
                                "replay_windows_tested": [{}, {}, {}, {}],
                                "timeframes_used": ["15Min", "1Hour"],
                                "timeframes_skipped": [
                                    {"timeframe": "1Min", "reason": "timeframe_not_present_in_historical_store"}
                                ],
                                "allocation_guardrails": {
                                    "include_backtest_evidence_in_paper_fitness": False,
                                    "include_backtest_evidence_in_live_fitness": False,
                                },
                            },
                        },
                    }
                ],
                [
                    {
                        "cycle_id": "researchcycle-1",
                        "strategy_id": "crypto_pullback.downside_continuation_watch",
                        "profile_id": "downside_continuation_watch",
                        "timeframe": "15Min",
                        "windows_tested_count": 4,
                        "sample_size_status": "sufficient",
                        "data_integrity_status": "warn",
                        "recommendation": "paper_sim_candidate",
                        "raw_json": {
                            "available_data_start": "2025-06-06T00:00:00+00:00",
                            "available_data_end": "2026-06-06T00:00:00+00:00",
                            "available_data_days": 365,
                            "available_rows": 12000,
                            "tested_replay_days": 5,
                            "tested_replay_windows": 4,
                            "tested_symbols": ["AVAX/USD", "SOL/USD"],
                            "small_subset_test_reason": "latest_cycle_only_tested_bounded_replay_slice",
                            "evidence_status": "under_tested_not_data_missing",
                            "next_automatic_research_action": "run_wider_replay_using_available_history",
                        },
                        "gross_return_summary_json": {"avg_pct": 0.31},
                        "net_return_summary_json": {"avg_pct": 0.11},
                        "win_rate_summary_json": {"avg": 0.58},
                        "outcomes_recorded": 72,
                        "blocker_reasons_json": [
                            "research_only_strategy",
                            "manual_promotion_required",
                            "timeframe:1Min/timeframe_not_present_in_historical_store",
                        ],
                    }
                ],
            ),
        )
        reporter._crypto_pullback_forward_validation_watch = lambda: {
            "status": "ok",
            "branch_count_under_forward_watch": 4,
            "newest_freeze_timestamp": datetime(2026, 6, 21, 20, 49, tzinfo=tz),
            "new_forward_decisions_since_freeze": 12,
            "best_forward_verdict": "confirming",
            "any_branch_confirming": "yes",
            "any_branch_degrading": "no",
            "any_branch_failed": "no",
            "paper_approval_reminder": "no_branch_paper_approved; monitoring_only",
        }
        report = reporter.render()

        self.assertIn("last_research_cycle_time=2026-06-06T10:00:00+00:00", report)
        self.assertIn("timeframes_used=15Min,1Hour", report)
        self.assertIn("timeframes_skipped=1Min/timeframe_not_present_in_historical_store", report)
        self.assertIn("recommendation=paper_sim_candidate", report)
        self.assertIn("asset_class=crypto", report)
        self.assertIn("available_data_days=365", report)
        self.assertIn("tested_replay_days=5", report)
        self.assertIn("tested_symbols=AVAX/USD,SOL/USD", report)
        self.assertIn("tested_symbols_source=raw_json", report)
        self.assertIn("evidence_status=under_tested_not_data_missing", report)
        self.assertIn("next_automatic_research_action=run_wider_replay_using_available_history", report)
        self.assertIn("snapshot_predates_widened_history_fix=no", report)
        self.assertIn("data_integrity_status=warn", report)
        self.assertIn("blocker_reasons=research_only_strategy,manual_promotion_required,timeframe:1Min/timeframe_not_present_in_historical_store", report)
        self.assertIn("backtest_evidence_in_allocation=paper:no/live:no", report)
        self.assertIn("broker_paper_approved=no", report)
        self.assertIn("crypto_pullback_forward_watch=branches=4", report)
        self.assertIn("new_forward_decisions_since_freeze=12", report)
        self.assertIn("best_forward_verdict=confirming", report)
        self.assertIn("paper_approval_reminder=no_branch_paper_approved; monitoring_only", report)
        self.assertIn("current_strategy_pool_exhausted=no", report)
        self.assertIn("live_execution_status=disabled_manual_only", report)

    def test_render_falls_back_to_current_store_when_latest_cycle_predates_fix(self) -> None:
        tz = ZoneInfo("UTC")
        report = ResearchStatusReport(
            config=SimpleNamespace(
                discovery_equity_symbols=("AAPL", "MSFT"),
                discovery_crypto_symbols=(),
            ),
            usage_ledger=_ResearchLedger(
                [
                    {
                        "tick_id": "researchcycle-old",
                        "started_at": datetime(2026, 6, 12, 7, 32, 24, tzinfo=tz),
                        "state_snapshot_json": {
                            "run": {
                                "pipeline": "research_cycle",
                                "timeframe": "15Min",
                                "days": 5,
                            },
                            "research_cycle": {
                                "replay_windows_tested": [{}, {}, {}, {}],
                                "timeframes_used": ["1Hour"],
                                "timeframes_skipped": [],
                                "allocation_guardrails": {
                                    "include_backtest_evidence_in_paper_fitness": False,
                                    "include_backtest_evidence_in_live_fitness": False,
                                },
                            },
                        },
                    }
                ],
                [
                    {
                        "cycle_id": "researchcycle-old",
                        "strategy_id": "mean_reversion.snapback",
                        "profile_id": "snapback",
                        "asset_class": "equity",
                        "symbol_universe_json": [],
                        "timeframe": "1Hour",
                        "windows_tested_count": 4,
                        "replay_window_start": datetime(2026, 6, 7, 7, 32, 24, tzinfo=tz),
                        "replay_window_end": datetime(2026, 6, 12, 7, 32, 24, tzinfo=tz),
                        "sample_size_status": "insufficient",
                        "data_integrity_status": "pass",
                        "recommendation": "research_only",
                        "gross_return_summary_json": {"avg_pct": 1.048814},
                        "net_return_summary_json": {"avg_pct": 1.048814},
                        "win_rate_summary_json": {"avg": 0.707231},
                        "outcomes_recorded": 51,
                        "blocker_reasons_json": [
                            "insufficient_replay_windows",
                            "insufficient_sample_size",
                        ],
                        "raw_json": {},
                    }
                ],
            ),
        ).render()

        self.assertIn("snapshot_predates_widened_history_fix=yes", report)
        self.assertIn("new_normal_research_cycle_required=yes", report)
        self.assertIn("snapshot_predates_asset_class_fix=yes", report)
        self.assertIn("available_data_days=365", report)
        self.assertIn("available_rows=12000", report)
        self.assertIn("tested_replay_days=5", report)
        self.assertIn("tested_symbols=AAPL,MSFT", report)
        self.assertIn("tested_symbols_source=current_coverage", report)
        self.assertIn("evidence_status=under_tested_not_data_missing", report)
        self.assertIn("next_automatic_research_action=run_wider_replay_using_available_history", report)

    def test_render_reports_exhausted_strategy_pool_and_family_summary(self) -> None:
        tz = ZoneInfo("UTC")
        report = ResearchStatusReport(
            config=SimpleNamespace(
                research_min_net_return_pct=0.2,
                research_min_net_win_rate=0.55,
            ),
            usage_ledger=_ResearchLedger(
                [
                    {
                        "tick_id": "researchcycle-exhausted",
                        "started_at": datetime(2026, 6, 12, 9, 0, 0, tzinfo=tz),
                        "state_snapshot_json": {
                            "run": {"pipeline": "research_cycle", "timeframe": "15Min", "days": 30},
                            "research_cycle": {
                                "replay_windows_tested": [{}, {}, {}, {}],
                                "timeframes_used": ["15Min"],
                                "timeframes_skipped": [],
                                "allocation_guardrails": {
                                    "include_backtest_evidence_in_paper_fitness": False,
                                    "include_backtest_evidence_in_live_fitness": False,
                                },
                            },
                        },
                    }
                ],
                [
                    {
                        "cycle_id": "researchcycle-exhausted",
                        "strategy_id": "crypto_research.range_breakout",
                        "profile_id": "range_breakout",
                        "asset_class": "crypto",
                        "timeframe": "15Min",
                        "sample_size_status": "sufficient",
                        "data_integrity_status": "pass",
                        "recommendation": "rejected_research",
                        "evaluated_at": datetime.now(tz).astimezone(),
                        "raw_json": {
                            "available_data_start": "2025-06-12T00:00:00+00:00",
                            "available_data_end": "2026-06-12T00:00:00+00:00",
                            "available_data_days": 365,
                            "available_rows": 12000,
                            "tested_replay_days": 365,
                            "tested_replay_windows": 4,
                            "tested_symbols": ["BTC/USD", "SOL/USD"],
                            "small_subset_test_reason": "full_available_history_tested",
                            "evidence_status": "ready",
                            "next_automatic_research_action": "",
                        },
                        "gross_return_summary_json": {"avg_pct": -0.4},
                        "net_return_summary_json": {"avg_pct": -0.6},
                        "win_rate_summary_json": {"avg": 0.31},
                        "outcomes_recorded": 88,
                        "blocker_reasons_json": ["net_return_below_threshold", "win_rate_below_threshold"],
                    }
                ],
            ),
        ).render()

        self.assertIn("current_strategy_pool_exhausted=yes", report)
        self.assertIn("next_action=generate_new_strategy_ideas", report)
        self.assertIn("strategy_family=crypto_research.range_breakout | active=0 | under_tested=0 | rejected=0 | exhausted=1", report)

    def test_crypto_strategy_rows_do_not_backfill_equity_tested_symbols(self) -> None:
        tz = ZoneInfo("UTC")
        report = ResearchStatusReport(
            config=SimpleNamespace(
                discovery_equity_symbols=("AAPL", "NVDA", "TSLA"),
                discovery_crypto_symbols=("BTC/USD", "SOL/USD", "ETH/USD"),
            ),
            usage_ledger=_ResearchLedger(
                [
                    {
                        "tick_id": "researchcycle-crypto-fallback",
                        "started_at": datetime(2026, 6, 12, 7, 32, 24, tzinfo=tz),
                        "state_snapshot_json": {
                            "run": {"pipeline": "research_cycle", "timeframe": "15Min", "days": 5},
                            "research_cycle": {
                                "replay_windows_tested": [{}, {}, {}, {}],
                                "timeframes_used": ["15Min"],
                                "timeframes_skipped": [],
                                "allocation_guardrails": {
                                    "include_backtest_evidence_in_paper_fitness": False,
                                    "include_backtest_evidence_in_live_fitness": False,
                                },
                            },
                        },
                    }
                ],
                [
                    {
                        "cycle_id": "researchcycle-crypto-fallback",
                        "strategy_id": "crypto_momentum.trend",
                        "profile_id": "trend",
                        "timeframe": "15Min",
                        "asset_class": "",
                        "symbol_universe_json": [],
                        "windows_tested_count": 4,
                        "replay_window_start": datetime(2026, 6, 7, 7, 32, 24, tzinfo=tz),
                        "replay_window_end": datetime(2026, 6, 12, 7, 32, 24, tzinfo=tz),
                        "sample_size_status": "insufficient",
                        "data_integrity_status": "pass",
                        "recommendation": "research_only",
                        "gross_return_summary_json": {"avg_pct": 0.1},
                        "net_return_summary_json": {"avg_pct": 0.1},
                        "win_rate_summary_json": {"avg": 0.5},
                        "outcomes_recorded": 12,
                        "blocker_reasons_json": ["insufficient_sample_size"],
                        "raw_json": {},
                    }
                ],
            ),
        ).render()

        self.assertIn("asset_class=crypto", report)
        self.assertIn("tested_symbols=BTC/USD,ETH/USD,SOL/USD", report)
        self.assertIn("tested_symbols_source=current_coverage", report)
        self.assertNotIn("tested_symbols=AAPL,NVDA,TSLA", report)
        self.assertNotIn("AAPL", report)
        self.assertNotIn("NVDA", report)
        self.assertNotIn("TSLA", report)

    def test_crypto_raw_tested_symbols_are_filtered_before_rendering(self) -> None:
        tz = ZoneInfo("UTC")
        report = ResearchStatusReport(
            config=SimpleNamespace(
                discovery_equity_symbols=("AAPL", "NVDA"),
                discovery_crypto_symbols=("BTC/USD", "ETH/USD"),
            ),
            usage_ledger=_ResearchLedger(
                [
                    {
                        "tick_id": "researchcycle-crypto-bad-raw",
                        "started_at": datetime(2026, 6, 12, 10, 0, tzinfo=tz),
                        "state_snapshot_json": {
                            "run": {"pipeline": "research_cycle", "timeframe": "15Min", "days": 5},
                            "research_cycle": {
                                "replay_windows_tested": [{}],
                                "timeframes_used": ["15Min"],
                                "timeframes_skipped": [],
                                "allocation_guardrails": {
                                    "include_backtest_evidence_in_paper_fitness": False,
                                    "include_backtest_evidence_in_live_fitness": False,
                                },
                            },
                        },
                    }
                ],
                [
                    {
                        "cycle_id": "researchcycle-crypto-bad-raw",
                        "strategy_id": "crypto_research.range_breakout",
                        "profile_id": "range_breakout",
                        "asset_class": "crypto",
                        "timeframe": "15Min",
                        "windows_tested_count": 1,
                        "sample_size_status": "insufficient",
                        "data_integrity_status": "pass",
                        "recommendation": "research_only",
                        "gross_return_summary_json": {"avg_pct": 0.0},
                        "net_return_summary_json": {"avg_pct": 0.0},
                        "win_rate_summary_json": {"avg": 0.0},
                        "outcomes_recorded": 0,
                        "blocker_reasons_json": ["insufficient_sample_size"],
                        "raw_json": {
                            "tested_symbols": ["AAPL", "NVDA", "BTC/USD"],
                            "available_data_start": "2025-06-06T00:00:00+00:00",
                            "available_data_end": "2026-06-06T00:00:00+00:00",
                            "available_data_days": 365,
                            "available_rows": 12000,
                            "tested_replay_days": 5,
                            "tested_replay_windows": 1,
                            "evidence_status": "under_tested_not_data_missing",
                            "next_automatic_research_action": "run_wider_replay_using_available_history",
                        },
                    }
                ],
            ),
        ).render()

        self.assertIn("tested_symbols=BTC/USD", report)
        self.assertIn("tested_symbols_source=raw_json", report)
        self.assertNotIn("AAPL", report)
        self.assertNotIn("NVDA", report)


if __name__ == "__main__":
    unittest.main()
