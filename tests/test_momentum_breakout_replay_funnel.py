from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
import unittest
from zoneinfo import ZoneInfo

from app.framework.reporting.momentum_breakout_replay_funnel import (
    MomentumBreakoutReplayFunnelReport,
)


class _FakeLedger:
    backend = "sqlite"

    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows
        self.definitions: list[dict[str, object]] = []
        self.evaluations: list[dict[str, object]] = []

    def list_historical_bars(
        self,
        *,
        timeframe: str,
        sources: list[str],
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        symbols: list[str] | None = None,
    ) -> list[dict[str, object]]:
        filtered = []
        for row in self.rows:
            if row.get("timeframe") != timeframe:
                continue
            if str(row.get("source", "")) not in sources:
                continue
            if start_at is not None and row["bar_timestamp"] < start_at:
                continue
            if end_at is not None and row["bar_timestamp"] > end_at:
                continue
            if symbols and str(row.get("symbol", "")).upper() not in {item.upper() for item in symbols}:
                continue
            filtered.append(dict(row))
        return filtered

    def list_shadow_proposal_events(
        self,
        *,
        start_at: datetime,
        end_at: datetime,
    ) -> list[dict[str, object]]:
        return []

    def ensure_strategy_variant_definition(self, **kwargs):
        for row in self.definitions:
            if row["variant_id"] == kwargs["variant_id"]:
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
            if row["variant_id"] != kwargs["variant_id"]:
                continue
            row["evaluation_status"] = kwargs["evaluation_status"]
            row["latest_evaluation_at"] = kwargs.get("latest_evaluation_at")
            if "notes" in kwargs:
                row["notes"] = kwargs.get("notes")

    def record_strategy_variant_evaluation(self, **kwargs):
        row = dict(kwargs)
        self.evaluations.append(row)
        self.update_strategy_variant_definition_status(
            variant_id=row["variant_id"],
            evaluation_status=row["recommended_status"],
            latest_evaluation_at=row["evaluated_at"],
        )
        return row


class MomentumBreakoutReplayFunnelReportTests(unittest.TestCase):
    def test_build_report_counts_raw_breakouts_proposals_and_outcomes_by_symbol(self) -> None:
        tz = ZoneInfo("UTC")
        start = datetime(2026, 6, 1, 13, 30, tzinfo=tz)
        rows: list[dict[str, object]] = []
        for index in range(21):
            ts = start + timedelta(minutes=15 * index)
            rows.append(self._bar(symbol="AAA", ts=ts, close=100.0, high=100.0, low=98.0, volume=1000))
        breakout_ts = start + timedelta(minutes=15 * 21)
        rows.append(self._bar(symbol="AAA", ts=breakout_ts, close=103.0, high=103.5, low=99.0, volume=5000))
        rows.append(self._bar(symbol="AAA", ts=breakout_ts + timedelta(minutes=60), close=106.0, high=107.5, low=105.0, volume=3000))
        rows.append(self._bar(symbol="BBB", ts=breakout_ts, close=50.0, high=50.0, low=49.0, volume=1000))

        report = MomentumBreakoutReplayFunnelReport(
            config=self._config(),
            usage_ledger=_FakeLedger(rows),
        ).build_report(
            days=1,
            timeframe="15Min",
            start_at=start,
            end_at=breakout_ts + timedelta(minutes=75),
            symbols=("AAA", "BBB"),
        )

        self.assertEqual(report["status"], "ok")
        self.assertGreaterEqual(report["funnel"]["available_bars"], 20)
        self.assertEqual(report["funnel"]["raw_breakout_signals"], 1)
        self.assertEqual(report["funnel"]["proposals_created"], 1)
        self.assertEqual(report["funnel"]["trades_opened"], 1)
        self.assertEqual(report["funnel"]["trades_closed"], 1)
        self.assertEqual(report["funnel"]["outcomes_recorded"], 1)
        self.assertEqual(report["outcomes_by_symbol"], [{"symbol": "AAA", "count": 1}])

    def test_sensitivity_report_keeps_baseline_and_variant_metrics_read_only(self) -> None:
        tz = ZoneInfo("UTC")
        start = datetime(2026, 6, 1, 13, 30, tzinfo=tz)
        rows: list[dict[str, object]] = []
        for index in range(21):
            ts = start + timedelta(minutes=15 * index)
            rows.append(self._bar(symbol="AAA", ts=ts, close=100.0, high=100.0, low=98.0, volume=1000))
        breakout_ts = start + timedelta(minutes=15 * 21)
        rows.append(self._bar(symbol="AAA", ts=breakout_ts, close=103.0, high=103.5, low=99.0, volume=5000))
        rows.append(self._bar(symbol="AAA", ts=breakout_ts + timedelta(minutes=60), close=106.0, high=107.5, low=105.0, volume=3000))

        report = MomentumBreakoutReplayFunnelReport(
            config=self._config(),
            usage_ledger=_FakeLedger(rows),
        ).build_sensitivity_report(
            days=1,
            timeframe="15Min",
            start_at=start,
            end_at=breakout_ts + timedelta(minutes=75),
            symbols=("AAA",),
            window_days=(1,),
        )

        self.assertEqual(report["status"], "ok")
        baseline = next(row for row in report["variants"] if row["variant_id"] == "baseline_current")
        self.assertEqual(baseline["raw_breakout_signals"], 1)
        self.assertEqual(baseline["proposals_created"], 1)
        self.assertEqual(baseline["trades_opened"], 1)
        self.assertEqual(baseline["outcomes_recorded"], 1)
        self.assertIn("net_return_avg_pct", baseline)
        self.assertEqual(baseline["symbols_traded"], [{"symbol": "AAA", "count": 1}])
        self.assertEqual(baseline["windows"]["1"]["survival_status"], "thin")

    def test_persist_sensitivity_rejection_records_exhaustion_evidence(self) -> None:
        ledger = _FakeLedger([])
        report = MomentumBreakoutReplayFunnelReport(
            config=self._config(),
            usage_ledger=ledger,
        )
        sweep = self._negative_sweep()

        persisted = report.persist_sensitivity_rejection(report=sweep)

        self.assertEqual(persisted["status"], "persisted")
        self.assertEqual(len(ledger.evaluations), 1)
        evaluation = ledger.evaluations[0]
        self.assertEqual(evaluation["base_strategy_id"], "momentum.volatility_breakout")
        self.assertEqual(evaluation["profile_id"], "volatility_breakout")
        self.assertEqual(evaluation["timeframe"], "15Min")
        self.assertEqual(evaluation["recommended_status"], "rejected")
        self.assertFalse(evaluation["beats_thresholds"])
        self.assertEqual(evaluation["raw"]["report_type"], "momentum_breakout_sensitivity_sweep")
        self.assertEqual(evaluation["raw"]["recommendation"], "rejected_research")
        self.assertEqual(evaluation["raw"]["small_subset_test_reason"], "full_available_history_tested")
        self.assertEqual(evaluation["raw"]["sample_size_status"], "sufficient")
        self.assertIn("no_variant_survived_30_90_180_365_windows", evaluation["raw"]["blocker_reasons"])
        self.assertEqual(ledger.definitions[0]["evaluation_status"], "rejected")
        self.assertIn("parked_until_new_data", str(ledger.definitions[0]["notes"]))

    def _config(self) -> SimpleNamespace:
        return SimpleNamespace(
            historical_replay_default_timeframe="15Min",
            historical_replay_default_days=1,
            historical_replay_max_timestamps=0,
            discovery_equity_symbols=("AAA", "BBB"),
            discovery_target_count=6,
            shadow_stop_loss_pct=0.02,
            shadow_target_multiple=2.0,
            shadow_min_opportunity_score=55.0,
            shadow_checkpoint_windows=("1h",),
            shadow_proposal_cooldown_minutes=60,
            shadow_proposal_limit=3,
            shadow_execution_spread_bps=0.0,
            shadow_entry_slippage_bps=0.0,
            shadow_exit_slippage_bps=0.0,
            shadow_fixed_round_trip_cost_usd=0.0,
            shadow_profit_target_ladder_pct=(),
            paper_execution_default_notional_usd=10.0,
        )

    def _bar(
        self,
        *,
        symbol: str,
        ts: datetime,
        close: float,
        high: float,
        low: float,
        volume: int,
    ) -> dict[str, object]:
        return {
            "batch_id": "batch",
            "captured_at": ts,
            "source": "alpaca_market_data",
            "asset_class": "equity",
            "symbol": symbol,
            "timeframe": "15Min",
            "canonical_instrument_id": f"{symbol}-US-EQUITY",
            "venue": "ALPACA",
            "venue_symbol": symbol,
            "bar_timestamp": ts,
            "quote_currency": "USD",
            "usd_to_gbp_rate": 0.79,
            "open_price": close,
            "high_price": high,
            "low_price": low,
            "close_price": close,
            "open_price_gbp": close * 0.79,
            "high_price_gbp": high * 0.79,
            "low_price_gbp": low * 0.79,
            "close_price_gbp": close * 0.79,
            "volume": volume,
            "trade_count": 100,
            "vwap": close,
        }

    def _negative_sweep(self) -> dict[str, object]:
        def row(variant_id: str, net: float, drawdown: float, outcomes: int = 28) -> dict[str, object]:
            return {
                "variant_id": variant_id,
                "label": variant_id,
                "parameters": {},
                "raw_breakout_signals": 100,
                "proposals_created": outcomes,
                "trades_opened": outcomes,
                "outcomes_recorded": outcomes,
                "gross_return_avg_pct": net + 0.1,
                "net_return_avg_pct": net,
                "net_return_cumulative_pct": net * outcomes,
                "win_rate": 0.35,
                "average_win_pct": 0.4,
                "average_loss_pct": -0.7,
                "max_drawdown_pct": drawdown,
                "trades_per_30_days": 8.0,
                "symbols_traded": [{"symbol": "AAA", "count": outcomes}],
                "windows": {
                    "30": {"survival_status": "fail"},
                    "90": {"survival_status": "fail"},
                    "180": {"survival_status": "fail"},
                    "365": {"survival_status": "fail"},
                },
                "survives_recent_windows": False,
            }

        variants = [
            row("baseline_current", -0.2, -1.0),
            row("volume_1_25", -0.4, -2.0, outcomes=80),
            row("atr_0_50", -0.5, -2.2, outcomes=75),
            row("mild_less_strict", -0.45, -2.1, outcomes=90),
            row("cooldown_15", -0.25, -1.2),
            row("top_n_3", -0.3, -1.5),
        ]
        return {
            "status": "ok",
            "backend": "sqlite",
            "strategy_id": "momentum.volatility_breakout",
            "profile_id": "volatility_breakout",
            "timeframe": "15Min",
            "range_start": "2025-06-13T00:00:00+00:00",
            "range_end": "2026-06-13T00:00:00+00:00",
            "available_bars": 664941,
            "eligible_replay_timestamps": 1234,
            "variant_count": len(variants),
            "window_days": [30, 90, 180, 365],
            "friction": {
                "execution_spread_bps": 5,
                "entry_slippage_bps": 2,
                "exit_slippage_bps": 2,
                "fixed_round_trip_cost_usd": 0,
                "reference_notional_usd": 10,
            },
            "variants": variants,
        }


if __name__ == "__main__":
    unittest.main()
