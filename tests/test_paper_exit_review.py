from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from app.framework.reporting.paper_exit_review import PaperExitReview
from app.framework.reporting.paper_expectancy_guard import (
    PAPER_TARGET_ANCHOR_FIX_DEPLOYED_AT,
    PAPER_RUNTIME_SAFETY_FIX_DEPLOYED_AT,
)


VARIANT_ID = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655"


class _Ledger:
    def __init__(self, *, orders):
        self.orders = list(orders)
        self.backend = "test"
        self.historical_bars_by_symbol: dict[str, list[dict]] = {}

    def list_recent_execution_lane_trade_orders(self, *, limit=5):
        return list(self.orders)[:limit]

    def list_historical_bars(
        self,
        *,
        timeframe,
        sources,
        start_at=None,
        end_at=None,
        symbols=None,
        limit=None,
        per_symbol_limit=None,
    ):
        _ = (timeframe, sources, limit, per_symbol_limit)
        results: list[dict] = []
        for symbol in symbols or []:
            rows = list(self.historical_bars_by_symbol.get(symbol, []))
            for row in rows:
                timestamp = row["bar_timestamp"]
                if start_at is not None and timestamp < start_at:
                    continue
                if end_at is not None and timestamp > end_at:
                    continue
                results.append(dict(row))
        results.sort(key=lambda item: item["bar_timestamp"])
        return results

    def list_strategy_variant_definitions(
        self,
        *,
        base_strategy_id="",
        profile_id="",
        timeframe="",
    ):
        rows = [
            {
                "variant_id": VARIANT_ID,
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_6ac8a2d355",
                "timeframe": "1Hour",
                "enabled": True,
                "created_at": "2026-06-16T18:00:00+00:00",
            }
        ]
        if base_strategy_id:
            rows = [row for row in rows if row["base_strategy_id"] == base_strategy_id]
        if profile_id:
            rows = [row for row in rows if row["profile_id"] == profile_id]
        if timeframe:
            rows = [row for row in rows if row["timeframe"] == timeframe]
        return [dict(row) for row in rows]

    def list_strategy_promotions(self):
        return [
            {
                "strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_6ac8a2d355",
                "paper_approved": True,
                "updated_at": "2026-06-16T18:00:00+00:00",
            }
        ]


class _PaperExitReviewHarness(PaperExitReview):
    def _load_entry_orders(self, *, strategy_id: str):
        return [
            {
                "proposal_id": "proposal-1",
                "strategy_id": strategy_id,
                "symbol": "AAPL",
                "entry_submitted_at": "2026-06-17T12:00:00+00:00",
                "entry_price": 100.0,
            }
        ]

    def _load_latest_exit_by_proposal(self):
        return {
            "proposal-1": {
                "proposal_id": "proposal-1",
                "exit_status": "filled",
                "exit_submitted_at": "2026-06-17T13:00:00+00:00",
                "exit_price": 101.0,
                "exit_reason": "profit_capture_hit",
            }
        }

    def _load_checkpoints_by_proposal(
        self,
        *,
        strategy_id: str,
    ):
        return {
            "proposal-1": {
                "15m": 0.4,
                "1h": 0.7,
                "1d": 1.1,
                "7d": 1.6,
                "profit_target_hits": {"1.1": True},
                "profit_target_statuses": {"1.1": "hit"},
            }
        }

    def _load_shadow_outcomes_for_proposals(
        self,
        *,
        proposal_ids: list[str],
    ):
        _ = proposal_ids
        return {
            "proposal-2": {
                "4h": {
                    "proposal_id": "proposal-2",
                    "checkpoint_code": "4h",
                    "outcome_status": "target_hit",
                    "raw_json": {},
                }
            },
            "proposal-3": {
                "4h": {
                    "proposal_id": "proposal-3",
                    "checkpoint_code": "4h",
                    "outcome_status": "target_hit",
                    "raw_json": {},
                }
            },
        }


def _config():
    return SimpleNamespace(
        paper_execution_enabled=True,
        paper_execution_kill_switch=False,
    )


def _managed_trade(
    *,
    index: int,
    exit_reason: str,
    exit_price: float,
    started_at: datetime,
    exit_trigger_evidence: dict | None = None,
) -> list[dict]:
    entry_time = started_at + timedelta(minutes=index * 5)
    exit_time = entry_time + timedelta(minutes=65)
    entry_price = 100.0
    order_id = f"buy-{index}"
    common_raw = {
        "variant_id": VARIANT_ID,
        "timeframe": "1Hour",
        "planned_execution_contract_policy": "exact_variant_replay_contract",
        "planned_stop_loss_price": 99.0,
        "planned_take_profit_price": 101.1,
        "planned_holding_window_minutes": 240,
        "planned_holding_window_code": "4h",
        "planned_max_hold_window_minutes": 240,
        "planned_profit_exit_window_minutes": 60,
        "planned_managed_exit_policy": "profit_after_1h_else_1d",
    }
    return [
        {
            "order_id": order_id,
            "submitted_at": entry_time.isoformat(),
            "captured_at": entry_time.isoformat(),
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
            "raw_json": dict(common_raw),
        },
        {
            "order_id": f"sell-{index}",
            "submitted_at": exit_time.isoformat(),
            "captured_at": exit_time.isoformat(),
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
                **common_raw,
                "linked_order_id": order_id,
                "exit_reason": exit_reason,
                "exit_quality_audit": {"latest_bar_close": exit_price},
                "exit_trigger_evidence": dict(exit_trigger_evidence or {}),
            },
        },
    ]


def _bars_for_trade(
    *,
    started_at: datetime,
    index: int,
    bars: list[tuple[int, float, float, float]],
    symbol: str,
) -> list[dict]:
    entry_time = started_at + timedelta(minutes=index * 5)
    rows: list[dict] = []
    for minutes_after_entry, high_price, low_price, close_price in bars:
        observed_at = entry_time + timedelta(minutes=minutes_after_entry)
        rows.append(
            {
                "symbol": symbol,
                "bar_timestamp": observed_at,
                "captured_at": observed_at,
                "high_price": high_price,
                "low_price": low_price,
                "close_price": close_price,
            }
        )
    return rows


class PaperExitReviewTests(unittest.TestCase):
    def test_build_review_adds_active_exact_candidate_post_fix_section(self) -> None:
        orders = (
            _managed_trade(
                index=1,
                exit_reason="profit_after_one_hour",
                exit_price=100.5,
                started_at=datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc),
            )
            + _managed_trade(
                index=2,
                exit_reason="stop_loss_hit",
                exit_price=98.7,
                started_at=PAPER_RUNTIME_SAFETY_FIX_DEPLOYED_AT + timedelta(minutes=5),
            )
            + _managed_trade(
                index=3,
                exit_reason="take_profit_hit",
                exit_price=101.2,
                started_at=PAPER_TARGET_ANCHOR_FIX_DEPLOYED_AT + timedelta(minutes=20),
            )
        )
        orders.sort(key=lambda item: str(item.get("submitted_at") or ""), reverse=True)
        ledger = _Ledger(orders=orders)
        ledger.historical_bars_by_symbol = {
            "SYM1": _bars_for_trade(
                started_at=datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc),
                index=1,
                symbol="SYM1",
                bars=[
                    (10, 100.2, 99.8, 100.0),
                    (65, 100.6, 99.7, 100.5),
                    (90, 101.0, 99.9, 100.9),
                ],
            ),
            "SYM2": _bars_for_trade(
                started_at=PAPER_RUNTIME_SAFETY_FIX_DEPLOYED_AT + timedelta(minutes=5),
                index=2,
                symbol="SYM2",
                bars=[
                    (15, 100.3, 99.2, 99.4),
                    (65, 99.0, 98.7, 98.8),
                    (90, 101.3, 99.1, 101.0),
                    (150, 101.4, 99.4, 101.2),
                    (240, 101.5, 99.8, 101.3),
                ],
            ),
            "SYM3": _bars_for_trade(
                started_at=PAPER_TARGET_ANCHOR_FIX_DEPLOYED_AT + timedelta(minutes=20),
                index=3,
                symbol="SYM3",
                bars=[
                    (20, 100.7, 99.8, 100.5),
                    (40, 101.2, 100.0, 101.1),
                    (65, 101.2, 100.2, 101.2),
                    (90, 101.35, 100.4, 101.3),
                    (180, 101.5, 100.6, 101.4),
                ],
            ),
        }
        review = _PaperExitReviewHarness(
            config=_config(),
            usage_ledger=ledger,
        ).build_review(strategy_id="mean_reversion.snapback")

        active = review["active_exact_candidate_post_fix_review"]
        self.assertEqual(active["status"], "ok")
        self.assertEqual(active["pre_fix_trade_count"], 1)
        self.assertEqual(active["post_fix_trade_count"], 2)
        self.assertEqual(active["after_stop_anchor_fix_trade_count"], 1)
        self.assertEqual(active["after_target_anchor_fix_trade_count"], 1)
        self.assertEqual(active["post_fix_symbols"], ["SYM2", "SYM3"])
        self.assertEqual(active["any_post_fix_stop_loss_exceeded_planned_stop_over_0_25pct"], "yes")
        self.assertEqual(active["any_post_fix_profit_exit_below_planned_target"], "no")
        self.assertEqual(active["any_post_fix_exit_not_followed_planned_metadata"], "yes")
        self.assertEqual(
            active["after_target_anchor_fix_any_stop_loss_exceeded_planned_stop_over_0_25pct"],
            "no",
        )
        self.assertEqual(
            active["after_target_anchor_fix_any_profit_exit_below_planned_target"],
            "no",
        )
        self.assertEqual(active["after_target_anchor_fix_all_followed_planned_metadata"], "yes")

        pre_fix = active["pre_fix_rows"][0]
        self.assertEqual(pre_fix["symbol"], "SYM1")
        post_fix_stop = next(item for item in active["post_fix_rows"] if item["symbol"] == "SYM2")
        self.assertEqual(post_fix_stop["followed_planned_metadata"], "no")
        self.assertTrue(post_fix_stop["stop_loss_exceeded_planned_stop_over_0_25pct"])
        self.assertEqual(post_fix_stop["path_audit"]["stop_hit_time"], "2026-06-16 20:50:00+00:00")
        self.assertEqual(post_fix_stop["path_audit"]["target_hit_time"], "-")
        self.assertEqual(post_fix_stop["path_audit"]["which_happened_first"], "stop")
        self.assertEqual(post_fix_stop["path_audit"]["stopped_out_before_later_hitting_target"], "yes")
        self.assertEqual(
            post_fix_stop["path_audit"]["replay_assumed_different_stop_target_order_than_paper_runtime"],
            "yes",
        )
        post_fix_target = next(item for item in active["post_fix_rows"] if item["symbol"] == "SYM3")
        self.assertEqual(active["after_target_anchor_fix_rows"][0]["symbol"], "SYM3")
        self.assertEqual(post_fix_target["followed_planned_metadata"], "yes")
        self.assertFalse(post_fix_target["profit_exit_below_planned_target"])
        self.assertEqual(post_fix_target["path_audit"]["which_happened_first"], "target")
        self.assertEqual(
            post_fix_target["path_audit"]["replay_assumed_different_stop_target_order_than_paper_runtime"],
            "no",
        )

    def test_render_shows_separate_pre_fix_and_post_fix_trade_lines(self) -> None:
        orders = (
            _managed_trade(
                index=1,
                exit_reason="profit_after_one_hour",
                exit_price=100.5,
                started_at=datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc),
            )
            + _managed_trade(
                index=2,
                exit_reason="profit_after_one_hour",
                exit_price=100.8,
                started_at=PAPER_RUNTIME_SAFETY_FIX_DEPLOYED_AT + timedelta(minutes=5),
            )
        )
        orders.sort(key=lambda item: str(item.get("submitted_at") or ""), reverse=True)
        ledger = _Ledger(orders=orders)
        ledger.historical_bars_by_symbol = {
            "SYM1": _bars_for_trade(
                started_at=datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc),
                index=1,
                symbol="SYM1",
                bars=[
                    (10, 100.2, 99.8, 100.0),
                    (65, 100.5, 99.7, 100.5),
                    (90, 101.2, 99.9, 101.0),
                ],
            ),
            "SYM2": _bars_for_trade(
                started_at=PAPER_RUNTIME_SAFETY_FIX_DEPLOYED_AT + timedelta(minutes=5),
                index=2,
                symbol="SYM2",
                bars=[
                    (15, 100.4, 99.9, 100.1),
                    (65, 100.8, 99.8, 100.8),
                    (90, 101.2, 100.1, 101.1),
                ],
            ),
        }
        harness = _PaperExitReviewHarness(
            config=_config(),
            usage_ledger=ledger,
        )
        rendered = harness.render(review=harness.build_review(strategy_id="mean_reversion.snapback"))

        self.assertIn("Active exact paper candidate post-fix review:", rendered)
        self.assertIn("Pre-fix exact candidate trades:", rendered)
        self.assertIn("After stop-anchor fix exact candidate trades:", rendered)
        self.assertIn("After target-anchor fix exact candidate trades:", rendered)
        self.assertIn("followed_planned_metadata=no", rendered)
        self.assertIn("profit_exit_below_planned_target=yes", rendered)
        self.assertIn("path_audit: entry_time=", rendered)
        self.assertIn("stop_hit_time=", rendered)
        self.assertIn("replay_assumed_different_stop_target_order=", rendered)

    def test_ctsh_trade_remains_historical_but_not_after_target_anchor_sample(self) -> None:
        ctsh_entry_at = datetime(2026, 6, 18, 8, 30, 37, tzinfo=timezone(timedelta(hours=-4)))
        after_target_started_at = PAPER_TARGET_ANCHOR_FIX_DEPLOYED_AT + timedelta(minutes=10)
        orders = (
            _managed_trade(
                index=0,
                exit_reason="take_profit_hit",
                exit_price=45.534,
                started_at=ctsh_entry_at,
            )
            + _managed_trade(
                index=5,
                exit_reason="take_profit_hit",
                exit_price=101.2,
                started_at=after_target_started_at,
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
        orders.sort(key=lambda item: str(item.get("submitted_at") or ""), reverse=True)
        ledger = _Ledger(orders=orders)
        ledger.historical_bars_by_symbol = {
            "CTSH": _bars_for_trade(
                started_at=ctsh_entry_at,
                index=0,
                symbol="CTSH",
                bars=[
                    (2, 45.8792, 45.4, 45.534),
                    (65, 45.88, 45.3, 45.534),
                ],
            ),
            "SYM5": _bars_for_trade(
                started_at=after_target_started_at,
                index=5,
                symbol="SYM5",
                bars=[
                    (20, 100.8, 99.8, 100.7),
                    (65, 101.2, 100.2, 101.2),
                ],
            ),
        }

        built = _PaperExitReviewHarness(
            config=_config(),
            usage_ledger=ledger,
        ).build_review(strategy_id="mean_reversion.snapback")

        active = built["active_exact_candidate_post_fix_review"]
        after_stop_symbols = [row["symbol"] for row in active["after_stop_anchor_fix_rows"]]
        after_target_symbols = [row["symbol"] for row in active["after_target_anchor_fix_rows"]]
        self.assertIn("CTSH", after_stop_symbols)
        self.assertNotIn("CTSH", after_target_symbols)
        self.assertEqual(active["after_target_anchor_fix_trade_count"], 1)
        self.assertEqual(active["after_target_anchor_fix_any_profit_exit_below_planned_target"], "no")

    def test_stop_loss_exit_without_pre_exit_bars_reports_path_unavailable(self) -> None:
        orders = _managed_trade(
            index=2,
            exit_reason="stop_loss_hit",
            exit_price=98.9,
            started_at=PAPER_RUNTIME_SAFETY_FIX_DEPLOYED_AT + timedelta(minutes=5),
        )
        orders.sort(key=lambda item: str(item.get("submitted_at") or ""), reverse=True)
        ledger = _Ledger(orders=orders)
        ledger.historical_bars_by_symbol = {
            "SYM2": _bars_for_trade(
                started_at=PAPER_RUNTIME_SAFETY_FIX_DEPLOYED_AT + timedelta(minutes=5),
                index=2,
                symbol="SYM2",
                bars=[
                    (90, 100.9, 99.6, 100.4),
                ],
            ),
        }
        built = _PaperExitReviewHarness(
            config=_config(),
            usage_ledger=ledger,
        ).build_review(strategy_id="mean_reversion.snapback")

        row = built["active_exact_candidate_post_fix_review"]["post_fix_rows"][0]
        audit = row["path_audit"]
        self.assertEqual(audit["status"], "path_data_unavailable")
        self.assertEqual(audit["which_happened_first"], "path_unavailable")
        self.assertEqual(audit["paper_path_timeframe"], "1Min")
        self.assertEqual(audit["paper_path_pre_exit_bars_count"], 0)
        self.assertEqual(
            audit["replay_assumed_different_stop_target_order_than_paper_runtime"],
            "unknown",
        )
        self.assertIn("No stored pre-exit bars were available", audit["reason"])

    def test_review_prefers_persisted_runtime_exit_trigger_evidence(self) -> None:
        trade_started_at = PAPER_RUNTIME_SAFETY_FIX_DEPLOYED_AT + timedelta(minutes=5)
        runtime_timestamp = (trade_started_at + timedelta(minutes=2 * 5 + 65)).isoformat()
        orders = _managed_trade(
            index=2,
            exit_reason="stop_loss_hit",
            exit_price=98.9,
            started_at=trade_started_at,
            exit_trigger_evidence={
                "schema_version": 1,
                "exit_trigger_reason": "stop_loss_hit",
                "trigger_source": "latest_bar_low",
                "trigger_price": 98.7,
                "latest_price_used": 98.9,
                "source_timestamp_used": runtime_timestamp,
                "entry_price": 100.0,
                "planned_stop": 99.0,
                "planned_target": 101.1,
                "stop_condition_checked": True,
                "stop_condition_met": True,
                "target_condition_checked": True,
                "target_condition_met": True,
                "profit_condition_checked": False,
                "profit_condition_met": False,
                "which_condition_won": "stop_loss_hit",
                "decision_data_basis": "latest_bar_data",
            },
        )
        orders.sort(key=lambda item: str(item.get("submitted_at") or ""), reverse=True)
        ledger = _Ledger(orders=orders)
        ledger.historical_bars_by_symbol = {
            "SYM2": _bars_for_trade(
                started_at=trade_started_at,
                index=2,
                symbol="SYM2",
                bars=[
                    (90, 100.9, 99.6, 100.4),
                ],
            ),
        }
        built = _PaperExitReviewHarness(
            config=_config(),
            usage_ledger=ledger,
        ).build_review(strategy_id="mean_reversion.snapback")

        row = built["active_exact_candidate_post_fix_review"]["post_fix_rows"][0]
        audit = row["path_audit"]
        self.assertEqual(audit["status"], "runtime_evidence_only")
        self.assertEqual(audit["stop_hit_time"], "2026-06-16 20:50:00+00:00")
        self.assertEqual(audit["target_hit_time"], "2026-06-16 20:50:00+00:00")
        self.assertEqual(audit["which_happened_first"], "stop")
        self.assertEqual(audit["paper_runtime_evidence_used"], "yes")
        self.assertEqual(audit["paper_runtime_trigger_source"], "latest_bar_low")
        self.assertEqual(audit["paper_runtime_decision_data_basis"], "latest_bar_data")
        self.assertEqual(
            audit["replay_assumed_different_stop_target_order_than_paper_runtime"],
            "yes",
        )
        self.assertIn("Persisted runtime trigger evidence was used", audit["reason"])


if __name__ == "__main__":
    unittest.main()
