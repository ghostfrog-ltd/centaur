from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

import main as main_module
from app.framework.reporting.paper_expectancy_guard import (
    PAPER_RUNTIME_SAFETY_FIX_DEPLOYED_AT,
    PAPER_TARGET_ANCHOR_FIX_DEPLOYED_AT,
    PaperExpectancyGuardReport,
)

_ = main_module
from app.framework.reporting.paper_candidate_decision_report import (  # noqa: E402
    PaperCandidateDecisionReport,
)

VARIANT_ID = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655"


class _StubPortfolioPlanner:
    def build_report(self):
        return {
            "ranked_strategies": [
                {
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_6ac8a2d355",
                    "timeframe": "1Hour",
                    "selected_variant_id": VARIANT_ID,
                }
            ],
            "current_known_best_candidate": {
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_6ac8a2d355",
                "timeframe": "1Hour",
            },
            "portfolio_research_status": "ok",
            "research_universe_status": "ok",
            "next_portfolio_action": "monitor_exact_paper_candidate",
            "next_required_operator_action": "monitor_exact_paper_candidate",
        }


class _Ledger:
    def __init__(self, *, orders):
        self.orders = list(orders)
        self.definitions = [
            {
                "variant_id": VARIANT_ID,
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_6ac8a2d355",
                "timeframe": "1Hour",
                "enabled": True,
                "params_json": {
                    "stop_loss_pct": 0.01,
                    "target_multiple": 1.1,
                    "holding_window_minutes": 240,
                },
            }
        ]

    def list_recent_execution_lane_trade_orders(self, *, limit=5):
        return list(self.orders)[:limit]

    def list_strategy_variant_definitions(
        self,
        *,
        base_strategy_id="",
        profile_id="",
        timeframe="",
    ):
        rows = list(self.definitions)
        if base_strategy_id:
            rows = [row for row in rows if row["base_strategy_id"] == base_strategy_id]
        if profile_id:
            rows = [row for row in rows if row["profile_id"] == profile_id]
        if timeframe:
            rows = [row for row in rows if row["timeframe"] == timeframe]
        return [dict(row) for row in rows]

    def get_strategy_promotion(self, *, strategy_id: str, profile_id: str):
        if (
            strategy_id == "mean_reversion.snapback"
            and profile_id == "snapback_generated_equity_6ac8a2d355"
        ):
            return {"paper_approved": True, "live_approved": False}
        return None

    def list_strategy_promotions(self):
        return [
            {
                "strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_6ac8a2d355",
                "paper_approved": True,
                "updated_at": "2026-06-16T18:00:00+00:00",
            }
        ]

    def list_strategy_variant_evaluations(self, **_kwargs):
        return []


def _config():
    return SimpleNamespace(
        paper_execution_enabled=True,
        paper_execution_kill_switch=False,
        paper_execution_default_notional_usd=10.0,
        paper_execution_max_open_positions=10,
        paper_execution_max_orders_per_tick=1,
        slack_alerts_enabled=False,
        smtp_host="",
        smtp_to=(),
        live_execution_enabled=False,
        live_execution_kill_switch=True,
    )


def _trade_orders(
    *,
    pnl_pcts: list[float],
    exit_reason: str,
    start_index: int,
    planned_target_pct: float = 1.1,
    started_at: datetime | None = None,
) -> list[dict]:
    rows: list[dict] = []
    started_at = started_at or datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)
    for offset, pnl_pct in enumerate(pnl_pcts):
        index = start_index + offset
        entry_time = started_at + timedelta(minutes=index * 5)
        exit_time = entry_time + timedelta(minutes=65)
        entry_price = 100.0
        exit_price = entry_price * (1.0 + (pnl_pct / 100.0))
        order_id = f"buy-{index}"
        rows.append(
            {
                "order_id": order_id,
                "submitted_at": entry_time.isoformat(),
                "captured_at": entry_time.isoformat(),
                "broker_id": "alpaca_paper",
                "proposal_id": f"proposal-{index}",
                "strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_6ac8a2d355",
                "symbol": f"SYM{index}",
                "side": "buy",
                "status": "filled",
                "filled_qty": 0.1,
                "qty": 0.1,
                "notional_usd": 10.0,
                "filled_avg_price": entry_price,
                "raw_json": {
                    "variant_id": VARIANT_ID,
                    "timeframe": "1Hour",
                    "planned_execution_contract_policy": "exact_variant_replay_contract",
                    "planned_stop_loss_price": 99.0,
                    "planned_take_profit_price": entry_price * (1.0 + (planned_target_pct / 100.0)),
                    "planned_profit_capture_pct": None,
                },
            }
        )
        rows.append(
            {
                "order_id": f"sell-{index}",
                "submitted_at": exit_time.isoformat(),
                "captured_at": exit_time.isoformat(),
                "broker_id": "alpaca_paper",
                "proposal_id": f"proposal-{index}",
                "strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_6ac8a2d355",
                "symbol": f"SYM{index}",
                "side": "sell",
                "status": "filled",
                "filled_qty": 0.1,
                "qty": 0.1,
                "notional_usd": 10.0,
                "filled_avg_price": exit_price,
                "raw_json": {
                    "variant_id": VARIANT_ID,
                    "linked_order_id": order_id,
                    "exit_reason": exit_reason,
                    "planned_stop_loss_price": 99.0,
                    "planned_take_profit_price": entry_price * (1.0 + (planned_target_pct / 100.0)),
                    "planned_profit_capture_pct": None,
                    "planned_execution_contract_policy": "exact_variant_replay_contract",
                    "exit_quality_audit": {
                        "latest_bar_close": exit_price,
                    },
                },
            }
        )
    rows.sort(
        key=lambda item: str(item.get("submitted_at") or ""),
        reverse=True,
    )
    return rows


class PaperExpectancyGuardTests(unittest.TestCase):
    def test_pre_fix_negative_expectancy_does_not_block_post_fix_paper_entries(self) -> None:
        orders = _trade_orders(
            pnl_pcts=[-1.0] * 20 + [0.5] * 10,
            exit_reason="stop_loss_hit",
            start_index=0,
            started_at=datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc),
        )
        ledger = _Ledger(orders=orders)

        report = PaperExpectancyGuardReport(
            config=_config(),
            usage_ledger=ledger,
        ).build_report(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            timeframe="1Hour",
            variant_id=VARIANT_ID,
        )

        self.assertEqual(report["paper_expectancy_guard_mode"], "report_only")
        self.assertEqual(report["guard_blocked"], "no")
        self.assertEqual(report["pre_fix_expectancy_negative"], "yes")
        self.assertEqual(report["post_fix_sample_pending"], "yes")
        self.assertEqual(report["current_candidate_new_entries_allowed"], "yes")

        candidate_report = PaperCandidateDecisionReport(
            config=_config(),
            usage_ledger=ledger,
        )
        candidate_report.portfolio_planner = _StubPortfolioPlanner()
        built = candidate_report.build_report()
        self.assertEqual(built["paper_trading_allowed"], "yes")
        self.assertEqual(built["current_candidate_new_entries_allowed"], "yes")
        self.assertEqual(built["paper_expectancy_guard_mode"], "report_only")
        self.assertEqual(built["pre_fix_expectancy_negative"], "yes")
        self.assertEqual(built["post_fix_sample_pending"], "yes")

    def test_profitable_expectancy_does_not_block(self) -> None:
        orders = _trade_orders(
            pnl_pcts=[1.2] * 18 + [-0.8] * 12,
            exit_reason="profit_capture_hit",
            start_index=0,
        )
        ledger = _Ledger(orders=orders)
        report = PaperExpectancyGuardReport(
            config=_config(),
            usage_ledger=ledger,
        ).build_report(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            timeframe="1Hour",
            variant_id=VARIANT_ID,
        )
        self.assertEqual(report["guard_blocked"], "no")
        self.assertGreater(report["realised_expectancy_usd"], 0.0)
        self.assertEqual(report["paper_expectancy_guard_mode"], "report_only")

    def test_report_only_expectancy_mode_does_not_block_entries(self) -> None:
        orders = (
            _trade_orders(
                pnl_pcts=[0.4] * 14,
                exit_reason="profit_after_one_hour",
                start_index=0,
                started_at=datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc),
            )
            + _trade_orders(
                pnl_pcts=[-0.9] * 16,
                exit_reason="stop_loss_hit",
                start_index=100,
                started_at=datetime(2026, 6, 17, 14, 0, tzinfo=timezone.utc),
            )
        )
        ledger = _Ledger(orders=orders)
        report = PaperExpectancyGuardReport(
            config=_config(),
            usage_ledger=ledger,
        ).build_report(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            timeframe="1Hour",
            variant_id=VARIANT_ID,
        )
        self.assertEqual(report["paper_expectancy_guard_mode"], "report_only")
        self.assertEqual(report["guard_blocked"], "no")
        self.assertEqual(report["current_candidate_new_entries_allowed"], "yes")
        self.assertEqual(report["post_fix_sample_pending"], "yes")

    def test_post_fix_negative_expectancy_after_30_trades_can_block(self) -> None:
        orders = _trade_orders(
            pnl_pcts=[-1.0] * 20 + [0.5] * 10,
            exit_reason="stop_loss_hit",
            start_index=0,
            started_at=PAPER_RUNTIME_SAFETY_FIX_DEPLOYED_AT + timedelta(minutes=5),
        )
        ledger = _Ledger(orders=orders)
        report = PaperExpectancyGuardReport(
            config=_config(),
            usage_ledger=ledger,
        ).build_report(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            timeframe="1Hour",
            variant_id=VARIANT_ID,
        )
        self.assertEqual(report["guard_blocked"], "yes")
        self.assertEqual(report["paper_expectancy_guard_mode"], "blocking_post_fix")
        self.assertEqual(report["post_fix_expectancy_negative"], "yes")
        self.assertEqual(report["current_candidate_new_entries_allowed"], "no")
        self.assertIn("post_fix_negative_expectancy_after_min_sample", report["guard_reasons"])

    def test_after_target_anchor_fix_sample_excludes_historical_ctsh_trade(self) -> None:
        ctsh_entry_seed = datetime(2026, 6, 18, 12, 30, 37, tzinfo=timezone.utc)
        orders = (
            _trade_orders(
                pnl_pcts=[0.295],
                exit_reason="take_profit_hit",
                start_index=0,
                planned_target_pct=1.0555066079295154,
                started_at=ctsh_entry_seed,
            )
            + _trade_orders(
                pnl_pcts=[1.2],
                exit_reason="take_profit_hit",
                start_index=1,
                planned_target_pct=1.1,
                started_at=PAPER_TARGET_ANCHOR_FIX_DEPLOYED_AT + timedelta(minutes=5),
            )
        )
        for row in orders:
            if str(row.get("symbol")) == "SYM0":
                row["symbol"] = "CTSH"
                row["filled_avg_price"] = 45.4 if row["side"] == "buy" else 45.534
                raw = dict(row.get("raw_json", {}) or {})
                raw["planned_stop_loss_price"] = 44.946
                raw["planned_take_profit_price"] = 45.8792
                row["raw_json"] = raw
        orders.sort(
            key=lambda item: str(item.get("submitted_at") or ""),
            reverse=True,
        )
        ledger = _Ledger(orders=orders)

        report = PaperExpectancyGuardReport(
            config=_config(),
            usage_ledger=ledger,
        ).build_report(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            timeframe="1Hour",
            variant_id=VARIANT_ID,
        )

        self.assertEqual(report["after_stop_anchor_fix_completed_trade_count"], 1)
        self.assertEqual(report["after_target_anchor_fix_trade_count"], 1)
        self.assertEqual(
            report["completed_trade_count_by_fix_phase"]["after_stop_anchor_fix"],
            1,
        )
        self.assertEqual(
            report["completed_trade_count_by_fix_phase"]["after_target_anchor_fix"],
            1,
        )
        self.assertAlmostEqual(report["after_target_anchor_fix_expectancy"], 0.12)
        self.assertEqual(
            report["after_target_anchor_fix_any_profit_exit_below_planned_target"],
            "no",
        )
        self.assertEqual(
            report["after_target_anchor_fix_any_stop_loss_exceeded_planned_stop_over_0_25pct"],
            "no",
        )
        self.assertEqual(report["after_target_anchor_fix_all_followed_planned_metadata"], "yes")
        ctsh = next(item for item in report["recent_completed_trades"] if item["symbol"] == "CTSH")
        self.assertEqual(ctsh["fix_phase"], "after_stop_anchor_fix")


if __name__ == "__main__":
    unittest.main()
