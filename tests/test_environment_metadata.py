from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from app.framework.runtime.settings import load_runtime_config
from app.framework.storage.usage import UsageLedger


class EnvironmentMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_env = dict(os.environ)
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "centaur.sqlite3"
        os.environ.update(
            {
                "CENTAUR_MODE": "paper",
                "CENTAUR_ENVIRONMENT": "paper",
                "OPERATIONS_DB_BACKEND": "sqlite",
                "USAGE_LEDGER_DB_PATH": str(self.db_path),
                "DATABASE_URL": "",
                "POSTGRES_HOST": "",
                "POSTGRES_DB": "",
                "POSTGRES_USER": "",
                "POSTGRES_PASSWORD": "",
                "POSTGRES_SCHEMA": "",
                "PAPER_EXECUTION_ENABLED": "false",
                "LIVE_EXECUTION_ENABLED": "false",
            }
        )
        self.config = load_runtime_config()
        self.ledger = UsageLedger(config=self.config)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmpdir.cleanup()

    def test_order_rows_distinguish_paper_and_live_followers(self) -> None:
        self.ledger.record_paper_trade_orders(
            tick_id="test-tick",
            captured_at=datetime.now().astimezone(),
            orders=[
                {
                    "id": "paper-order",
                    "symbol": "AAPL",
                    "side": "buy",
                    "status": "filled",
                    "broker_id": "alpaca_paper",
                    "proposal_id": "proposal-1",
                    "source": "alpaca",
                },
                {
                    "id": "live-order",
                    "symbol": "AAPL",
                    "side": "buy",
                    "status": "filled",
                    "broker_id": "alpaca_live",
                    "proposal_id": "proposal-1",
                    "source": "alpaca",
                },
            ],
        )

        rows = {
            row["order_id"]: row
            for row in self.ledger.list_recent_paper_trade_orders(limit=10)
        }

        self.assertEqual(rows["paper-order"]["environment"], "paper")
        self.assertEqual(rows["paper-order"]["mode"], "paper")
        self.assertEqual(rows["paper-order"]["source_environment"], "shadow")
        self.assertEqual(rows["paper-order"]["execution_provider"], "alpaca_paper")
        self.assertEqual(rows["paper-order"]["canonical_instrument_id"], "AAPL-US-EQUITY")
        self.assertEqual(rows["paper-order"]["venue"], "alpaca")
        self.assertEqual(rows["paper-order"]["venue_symbol"], "AAPL")

        self.assertEqual(rows["live-order"]["environment"], "live")
        self.assertEqual(rows["live-order"]["mode"], "live")
        self.assertEqual(rows["live-order"]["source_environment"], "paper")
        self.assertEqual(rows["live-order"]["execution_provider"], "alpaca_live")

    def test_order_refresh_preserves_exit_quality_audit_payload(self) -> None:
        captured_at = datetime.now().astimezone()
        self.ledger.record_paper_trade_orders(
            tick_id="test-tick",
            captured_at=captured_at,
            orders=[
                {
                    "id": "exit-order-1",
                    "symbol": "AAPL",
                    "side": "sell",
                    "status": "new",
                    "broker_id": "alpaca_paper",
                    "exit_quality_audit": {
                        "schema_version": 1,
                        "affects_execution": False,
                        "target_touch_flags": {"1.75": True},
                    },
                }
            ],
        )
        self.ledger.record_paper_trade_orders(
            tick_id="test-tick-2",
            captured_at=captured_at + timedelta(minutes=1),
            orders=[
                {
                    "id": "exit-order-1",
                    "symbol": "AAPL",
                    "side": "sell",
                    "status": "filled",
                    "broker_id": "alpaca_paper",
                    "filled_avg_price": 101.0,
                }
            ],
        )

        row = self.ledger.list_recent_paper_trade_orders(limit=1)[0]

        self.assertEqual(row["status"], "filled")
        self.assertEqual(row["raw_json"]["exit_quality_audit"]["schema_version"], 1)
        self.assertTrue(row["raw_json"]["exit_quality_audit"]["target_touch_flags"]["1.75"])

    def test_order_refresh_preserves_exit_trigger_evidence_payload(self) -> None:
        captured_at = datetime.now().astimezone()
        self.ledger.record_paper_trade_orders(
            tick_id="test-tick",
            captured_at=captured_at,
            orders=[
                {
                    "id": "exit-order-2",
                    "symbol": "AAPL",
                    "side": "sell",
                    "status": "new",
                    "broker_id": "alpaca_paper",
                    "exit_trigger_evidence": {
                        "schema_version": 1,
                        "trigger_source": "latest_bar_low",
                        "trigger_price": 98.5,
                        "stop_condition_met": True,
                        "which_condition_won": "stop_loss_hit",
                    },
                }
            ],
        )
        self.ledger.record_paper_trade_orders(
            tick_id="test-tick-2",
            captured_at=captured_at + timedelta(minutes=1),
            orders=[
                {
                    "id": "exit-order-2",
                    "symbol": "AAPL",
                    "side": "sell",
                    "status": "filled",
                    "broker_id": "alpaca_paper",
                    "filled_avg_price": 99.0,
                }
            ],
        )

        row = self.ledger.list_recent_paper_trade_orders(limit=1)[0]

        self.assertEqual(row["status"], "filled")
        self.assertEqual(row["raw_json"]["exit_trigger_evidence"]["schema_version"], 1)
        self.assertEqual(row["raw_json"]["exit_trigger_evidence"]["trigger_source"], "latest_bar_low")
        self.assertTrue(row["raw_json"]["exit_trigger_evidence"]["stop_condition_met"])
        self.assertEqual(
            row["raw_json"]["exit_trigger_evidence"]["which_condition_won"],
            "stop_loss_hit",
        )

    def test_fitness_snapshots_carry_evidence_origin(self) -> None:
        self.ledger.record_strategy_fitness_snapshots(
            tick_id="test-tick",
            captured_at=datetime.now().astimezone(),
            summaries=[
                {
                    "strategy_id": "mean_reversion.snapback",
                    "strategy_family": "mean_reversion",
                    "profile_id": "snapback",
                    "asset_class": "equity",
                    "checkpoint_code": "1h",
                    "evaluated_proposals": 1,
                    "checkpoints_evaluated": 2,
                    "win_count": 1,
                    "loss_count": 1,
                }
            ],
            environment="paper",
            mode="paper",
            source_environment="shadow",
            broker_id="alpaca_paper",
            data_provider="alpaca",
            execution_provider="shadow",
        )

        row = self.ledger.list_latest_strategy_fitness_snapshots(limit=1)[0]

        self.assertEqual(row["environment"], "paper")
        self.assertEqual(row["mode"], "paper")
        self.assertEqual(row["source_environment"], "shadow")
        self.assertEqual(row["broker_id"], "alpaca_paper")
        self.assertEqual(row["data_provider"], "alpaca")
        self.assertEqual(row["execution_provider"], "shadow")

    def test_execution_router_intents_are_persisted_with_instrument_metadata(self) -> None:
        self.ledger.record_execution_router_intent(
            tick_id="test-tick",
            recorded_at=datetime.now().astimezone(),
            environment="live",
            mode="live_dry",
            lane="live",
            action="entry",
            broker_id="alpaca_live",
            status="live_dry_intent",
            strategy_id="mean_reversion.snapback",
            intended_order={"symbol": "AAPL", "side": "buy", "notional": "10"},
        )

        row = self.ledger.list_recent_execution_router_intents(limit=1)[0]

        self.assertEqual(row["environment"], "live")
        self.assertEqual(row["mode"], "live_dry")
        self.assertEqual(row["lane"], "live")
        self.assertEqual(row["action"], "entry")
        self.assertEqual(row["broker_id"], "alpaca_live")
        self.assertEqual(row["status"], "live_dry_intent")
        self.assertEqual(row["strategy_id"], "mean_reversion.snapback")
        self.assertEqual(row["canonical_instrument_id"], "AAPL-US-EQUITY")
        self.assertEqual(row["venue"], "alpaca")
        self.assertEqual(row["venue_symbol"], "AAPL")
        self.assertEqual(row["intended_order_json"]["symbol"], "AAPL")

    def test_latest_bars_carry_instrument_metadata(self) -> None:
        now = datetime.now().astimezone()
        self.ledger.record_latest_bars(
            tick_id="test-tick",
            captured_at=now,
            source="alpaca_crypto_data",
            bars_by_symbol={
                "BTC/USD": {
                    "t": now.isoformat(),
                    "o": 100.0,
                    "h": 101.0,
                    "l": 99.0,
                    "c": 100.5,
                    "v": 10,
                    "n": 2,
                    "vw": 100.2,
                }
            },
        )

        row = self.ledger.get_latest_bars_for_tick(
            tick_id="test-tick",
            sources=["alpaca_crypto_data"],
        )[0]

        self.assertEqual(row["asset_class"], "crypto")
        self.assertEqual(row["canonical_instrument_id"], "BTC-USD-SPOT")
        self.assertEqual(row["venue"], "alpaca")
        self.assertEqual(row["venue_symbol"], "BTC/USD")

    def test_latest_bars_convert_gbx_prices_to_gbp(self) -> None:
        now = datetime.now().astimezone()
        self.ledger.record_latest_bars(
            tick_id="test-tick",
            captured_at=now,
            source="trading212_market_data",
            quote_currency="GBX",
            bars_by_symbol={
                "VOD": {
                    "t": now.isoformat(),
                    "o": 72.0,
                    "h": 73.0,
                    "l": 71.0,
                    "c": 72.5,
                    "v": 10,
                    "n": 2,
                    "venue": "trading212",
                    "venue_symbol": "VODl_EQ",
                    "asset_class": "equity",
                }
            },
        )

        row = self.ledger.get_latest_bars_for_tick(
            tick_id="test-tick",
            sources=["trading212_market_data"],
        )[0]

        self.assertEqual(row["quote_currency"], "GBX")
        self.assertEqual(row["close_price_gbp"], 0.725)
        self.assertEqual(row["venue"], "trading212")
        self.assertEqual(row["venue_symbol"], "VODl_EQ")

    def test_previous_bars_use_prior_distinct_bar_not_prior_capture_of_same_bar(self) -> None:
        base = datetime.now().astimezone().replace(second=0, microsecond=0)
        same_bar_ts = base.isoformat()
        prior_bar_ts = (base - timedelta(minutes=1)).isoformat()
        for tick_id, captured_at, bar_ts, close_price in (
            ("tick-1", base - timedelta(seconds=20), prior_bar_ts, 100.0),
            ("tick-2", base - timedelta(seconds=10), same_bar_ts, 101.0),
            ("tick-3", base, same_bar_ts, 101.0),
        ):
            self.ledger.record_latest_bars(
                tick_id=tick_id,
                captured_at=captured_at,
                source="alpaca_crypto_data",
                bars_by_symbol={
                    "BTC/USD": {
                        "t": bar_ts,
                        "o": close_price,
                        "h": close_price,
                        "l": close_price,
                        "c": close_price,
                        "v": 10,
                        "n": 2,
                        "vw": close_price,
                    }
                },
            )

        previous = self.ledger.get_previous_bars(
            tick_id="tick-3",
            symbol_keys=[("alpaca_crypto_data", "BTC/USD")],
            current_rows=[
                {
                    "source": "alpaca_crypto_data",
                    "symbol": "BTC/USD",
                    "bar_timestamp": same_bar_ts,
                    "close_price": 101.0,
                }
            ],
        )

        row = previous[("alpaca_crypto_data", "BTC/USD")]
        self.assertEqual(str(row["tick_id"]), "tick-1")
        self.assertEqual(str(row["bar_timestamp"]), prior_bar_ts)
        self.assertEqual(float(row["close_price"]), 100.0)

    def test_historical_bars_carry_instrument_metadata(self) -> None:
        now = datetime.now().astimezone()
        self.ledger.record_historical_bars(
            batch_id="batch-1",
            captured_at=now,
            source="alpaca_crypto_data",
            asset_class="crypto",
            timeframe="1Min",
            bars_by_symbol={
                "BTC/USD": [
                    {
                        "t": now.isoformat(),
                        "o": 100.0,
                        "h": 101.0,
                        "l": 99.0,
                        "c": 100.5,
                        "v": 10,
                        "n": 2,
                        "vw": 100.2,
                    }
                ]
            },
        )

        row = self.ledger.list_historical_bars(
            timeframe="1Min",
            sources=["alpaca_crypto_data"],
            symbols=["BTC/USD"],
        )[0]

        self.assertEqual(row["asset_class"], "crypto")
        self.assertEqual(row["canonical_instrument_id"], "BTC-USD-SPOT")
        self.assertEqual(row["venue"], "alpaca")
        self.assertEqual(row["venue_symbol"], "BTC/USD")

    def test_candidate_signals_carry_instrument_metadata(self) -> None:
        self.ledger.record_strategy_candidate_signals(
            tick_id="test-tick",
            signals=[
                {
                    "strategy_id": "mean_reversion.snapback",
                    "strategy_family": "mean_reversion",
                    "profile_id": "snapback",
                    "source": "alpaca",
                    "symbol": "AAPL",
                    "asset_class": "equity",
                    "entry_price": 100.0,
                    "stop_loss_price": 98.0,
                    "target_price": 103.0,
                    "holding_window_code": "1h",
                    "holding_window_minutes": 60,
                }
            ],
        )

        with sqlite3.connect(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                """
                SELECT canonical_instrument_id, venue, venue_symbol
                FROM strategy_candidate_signals
                WHERE tick_id = ?
                """,
                ("test-tick",),
            ).fetchone()

        self.assertIsNotNone(row)
        self.assertEqual(row["canonical_instrument_id"], "AAPL-US-EQUITY")
        self.assertEqual(row["venue"], "alpaca")
        self.assertEqual(row["venue_symbol"], "AAPL")

    def test_shadow_proposals_and_outcomes_carry_evidence_origin(self) -> None:
        now = datetime.now().astimezone()
        self.ledger.record_shadow_trade_proposals(
            proposals=[
                {
                    "proposal_id": "proposal-1",
                    "tick_id": "test-tick",
                    "proposed_at": now.isoformat(),
                    "environment": "live",
                    "mode": "live",
                    "source_environment": "shadow",
                    "data_provider": "alpaca",
                    "execution_provider": "shadow",
                    "strategy_id": "mean_reversion.snapback",
                    "strategy_family": "mean_reversion",
                    "profile_id": "snapback",
                    "source": "alpaca",
                    "symbol": "AAPL",
                    "asset_class": "equity",
                    "entry_price": 100.0,
                    "stop_loss_price": 98.0,
                    "target_price": 103.0,
                    "holding_window_code": "1h",
                    "holding_window_minutes": 60,
                    "checkpoint_windows": [
                        {
                            "checkpoint_code": "1h",
                            "checkpoint_minutes": 60,
                            "due_at": now.isoformat(),
                        }
                    ],
                }
            ]
        )

        due = self.ledger.list_due_shadow_trade_outcomes(as_of=now, limit=1)[0]

        self.assertEqual(due["environment"], "live")
        self.assertEqual(due["mode"], "live")
        self.assertEqual(due["source_environment"], "shadow")
        self.assertEqual(due["data_provider"], "alpaca")
        self.assertEqual(due["execution_provider"], "shadow")
        self.assertEqual(due["canonical_instrument_id"], "AAPL-US-EQUITY")
        self.assertEqual(due["venue"], "alpaca")
        self.assertEqual(due["venue_symbol"], "AAPL")

    def test_daily_proposal_count_reports_group_generated_and_execution_lanes(self) -> None:
        now = datetime.now().astimezone()
        self.ledger.record_shadow_trade_proposals(
            proposals=[
                {
                    "proposal_id": "proposal-count-1",
                    "tick_id": "test-tick",
                    "proposed_at": now.isoformat(),
                    "environment": "live",
                    "mode": "live",
                    "source_environment": "shadow",
                    "data_provider": "alpaca",
                    "execution_provider": "shadow",
                    "strategy_id": "mean_reversion.snapback",
                    "strategy_family": "mean_reversion",
                    "profile_id": "snapback",
                    "source": "alpaca",
                    "symbol": "AAPL",
                    "asset_class": "equity",
                    "entry_price": 100.0,
                    "stop_loss_price": 98.0,
                    "target_price": 103.0,
                    "base_signal_score": 90.0,
                    "signal_score": 91.5,
                    "allocation_status": "weighted",
                    "fitness_composite_score": 1.25,
                    "fitness_sample_weight": 0.5,
                    "fitness_checkpoints_evaluated": 6,
                    "suppress_threshold_used": -2.0,
                    "holding_window_code": "1h",
                    "holding_window_minutes": 60,
                    "checkpoint_windows": [
                        {
                            "checkpoint_code": "1h",
                            "checkpoint_minutes": 60,
                            "due_at": now.isoformat(),
                        }
                    ],
                }
            ]
        )
        self.ledger.record_paper_trade_orders(
            tick_id="test-tick",
            captured_at=now,
            orders=[
                {
                    "id": "proposal-count-order",
                    "symbol": "AAPL",
                    "side": "buy",
                    "status": "filled",
                    "broker_id": "alpaca_live",
                    "proposal_id": "proposal-count-1",
                    "strategy_id": "mean_reversion.snapback",
                    "source": "alpaca",
                }
            ],
        )

        generated = self.ledger.list_daily_shadow_proposal_counts(days=7)
        executions = self.ledger.list_daily_proposal_execution_counts(days=7)

        self.assertEqual(generated[0]["lane"], "shadow")
        self.assertEqual(generated[0]["environment"], "live")
        self.assertEqual(generated[0]["allocation_status"], "weighted")
        self.assertEqual(generated[0]["strategy_id"], "mean_reversion.snapback")
        self.assertEqual(generated[0]["proposal_count"], 1)
        self.assertEqual(generated[0]["avg_base_signal_score"], 90.0)
        self.assertEqual(generated[0]["avg_signal_score"], 91.5)
        self.assertEqual(generated[0]["avg_fitness_composite_score"], 1.25)

        self.assertEqual(executions[0]["lane"], "alpaca_live")
        self.assertEqual(executions[0]["environment"], "live")
        self.assertEqual(executions[0]["allocation_status"], "weighted")
        self.assertEqual(executions[0]["proposal_count"], 1)
        self.assertEqual(executions[0]["order_count"], 1)
        self.assertEqual(executions[0]["avg_base_signal_score"], 90.0)
        self.assertEqual(executions[0]["avg_signal_score"], 91.5)
        self.assertEqual(executions[0]["avg_fitness_composite_score"], 1.25)

    def test_signal_score_impact_rows_are_bounded_and_bucketed(self) -> None:
        now = datetime.now().astimezone()
        self.ledger.record_shadow_trade_proposals(
            proposals=[
                {
                    "proposal_id": "score-impact-1",
                    "tick_id": "score-impact-tick-1",
                    "proposed_at": now.isoformat(),
                    "environment": "paper",
                    "mode": "paper",
                    "strategy_id": "mean_reversion.snapback",
                    "strategy_family": "mean_reversion",
                    "profile_id": "snapback",
                    "source": "alpaca",
                    "symbol": "AAPL",
                    "asset_class": "equity",
                    "entry_price": 100.0,
                    "stop_loss_price": 98.0,
                    "target_price": 103.0,
                    "base_signal_score": 90.0,
                    "signal_score": 91.46,
                    "allocation_status": "score_to_trade",
                    "holding_window_code": "1h",
                    "holding_window_minutes": 60,
                },
                {
                    "proposal_id": "score-impact-2",
                    "tick_id": "score-impact-tick-2",
                    "proposed_at": now.isoformat(),
                    "environment": "paper",
                    "mode": "paper",
                    "strategy_id": "crypto_momentum.trend",
                    "strategy_family": "crypto_momentum",
                    "profile_id": "trend",
                    "source": "alpaca",
                    "symbol": "BTC/USD",
                    "asset_class": "crypto",
                    "entry_price": 100.0,
                    "stop_loss_price": 99.0,
                    "target_price": 103.0,
                    "base_signal_score": 85.0,
                    "signal_score": 85.04,
                    "allocation_status": "weighted",
                    "holding_window_code": "2h",
                    "holding_window_minutes": 120,
                },
            ]
        )

        rows = self.ledger.list_signal_score_impact_rows(days=7, recent_limit=1)

        self.assertEqual(
            rows["buckets"],
            [
                {"score_bucket": 91.5, "proposal_count": 1},
                {"score_bucket": 85.0, "proposal_count": 1},
            ],
        )
        self.assertEqual(
            rows["base_buckets"],
            [
                {"score_bucket": 90.0, "proposal_count": 1},
                {"score_bucket": 85.0, "proposal_count": 1},
            ],
        )
        strategy_rows = {row["strategy_id"]: row for row in rows["strategies"]}
        self.assertEqual(
            strategy_rows["mean_reversion.snapback"]["score_to_trade_count"],
            1,
        )
        strategy_buckets = {
            row["strategy_id"]: row["score_bucket"] for row in rows["strategy_buckets"]
        }
        self.assertEqual(strategy_buckets["mean_reversion.snapback"], 91.5)
        strategy_base_buckets = {
            row["strategy_id"]: row["score_bucket"] for row in rows["strategy_base_buckets"]
        }
        self.assertEqual(strategy_base_buckets["mean_reversion.snapback"], 90.0)
        self.assertEqual(rows["recent"][0]["symbol"], "AAPL")

    def test_recent_daily_realized_pnl_is_bounded_by_strategy(self) -> None:
        now = datetime.now().astimezone()
        self.ledger.record_paper_trade_orders(
            tick_id="daily-pnl-tick",
            captured_at=now,
            orders=[
                {
                    "id": "daily-pnl-buy",
                    "symbol": "AAPL",
                    "side": "buy",
                    "status": "filled",
                    "broker_id": "alpaca_paper",
                    "proposal_id": "daily-pnl-proposal",
                    "strategy_id": "mean_reversion.snapback",
                    "source": "alpaca",
                    "submitted_at": (now - timedelta(minutes=20)).isoformat(),
                    "filled_qty": 1,
                    "filled_avg_price": 100.0,
                },
                {
                    "id": "daily-pnl-sell",
                    "symbol": "AAPL",
                    "side": "sell",
                    "status": "filled",
                    "broker_id": "alpaca_paper",
                    "proposal_id": "daily-pnl-proposal",
                    "strategy_id": "mean_reversion.snapback",
                    "source": "alpaca",
                    "submitted_at": now.isoformat(),
                    "filled_qty": 1,
                    "filled_avg_price": 101.5,
                },
                {
                    "id": "daily-pnl-other-buy",
                    "symbol": "MSFT",
                    "side": "buy",
                    "status": "filled",
                    "broker_id": "alpaca_paper",
                    "proposal_id": "daily-pnl-other",
                    "strategy_id": "momentum.balanced",
                    "source": "alpaca",
                    "submitted_at": (now - timedelta(minutes=10)).isoformat(),
                    "filled_qty": 1,
                    "filled_avg_price": 200.0,
                },
                {
                    "id": "daily-pnl-other-sell",
                    "symbol": "MSFT",
                    "side": "sell",
                    "status": "filled",
                    "broker_id": "alpaca_paper",
                    "proposal_id": "daily-pnl-other",
                    "strategy_id": "momentum.balanced",
                    "source": "alpaca",
                    "submitted_at": now.isoformat(),
                    "filled_qty": 1,
                    "filled_avg_price": 198.0,
                },
            ],
        )

        rows = self.ledger.list_recent_daily_realized_pnl(
            strategy_id="mean_reversion.snapback",
            lookback_days=7,
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["closed_trades"], 1)
        self.assertEqual(rows[0]["wins"], 1)
        self.assertEqual(rows[0]["non_wins"], 0)
        self.assertAlmostEqual(rows[0]["realized_pnl_usd"], 1.5)

    def test_legacy_live_activation_flags_make_runtime_label_live(self) -> None:
        os.environ.pop("CENTAUR_MODE", None)
        os.environ.pop("CENTAUR_ENVIRONMENT", None)
        os.environ["LIVE_EXECUTION_ENABLED"] = "true"
        os.environ["LIVE_EXECUTION_KILL_SWITCH"] = "false"
        os.environ["LIVE_EXECUTION_ACTIVATION_ACK"] = "LIVE_TRADING_APPROVED"

        config = load_runtime_config()

        self.assertEqual(config.centaur_mode, "live")
        self.assertEqual(config.centaur_environment, "live")

    def test_live_dry_runtime_defaults_to_live_environment(self) -> None:
        os.environ["CENTAUR_MODE"] = "live_dry"
        os.environ.pop("CENTAUR_ENVIRONMENT", None)

        config = load_runtime_config()

        self.assertEqual(config.centaur_mode, "live_dry")
        self.assertEqual(config.centaur_environment, "live")

    def test_profit_capture_controls_accept_percent_numbers(self) -> None:
        os.environ["PAPER_EXECUTION_PROFIT_CAPTURE_PCT"] = "0.5"
        os.environ["LIVE_EXECUTION_PROFIT_CAPTURE_PCT"] = "1.2"
        os.environ[
            "LIVE_EXECUTION_ALLOWED_PAPER_DIFFERENCES"
        ] = "execution_profit_capture_pct"

        config = load_runtime_config()

        self.assertEqual(config.paper_execution_profit_capture_pct, 0.005)
        self.assertEqual(config.live_execution_profit_capture_pct, 0.012)

    def test_profit_capture_controls_keep_legacy_decimal_values(self) -> None:
        os.environ["PAPER_EXECUTION_PROFIT_CAPTURE_PCT"] = "0.005"
        os.environ["LIVE_EXECUTION_PROFIT_CAPTURE_PCT"] = "0.005"

        config = load_runtime_config()

        self.assertEqual(config.paper_execution_profit_capture_pct, 0.005)
        self.assertEqual(config.live_execution_profit_capture_pct, 0.005)

    def test_stop_loss_controls_accept_percent_numbers(self) -> None:
        os.environ["SHADOW_STOP_LOSS_PCT"] = "2"
        os.environ["PAPER_CRYPTO_MOMENTUM_STOP_LOSS_PCT"] = "1"
        os.environ["LIVE_CRYPTO_MOMENTUM_STOP_LOSS_PCT"] = "1.5"
        os.environ[
            "LIVE_EXECUTION_ALLOWED_PAPER_DIFFERENCES"
        ] = "crypto_momentum_stop_loss_pct"

        config = load_runtime_config()

        self.assertEqual(config.shadow_stop_loss_pct, 0.02)
        self.assertEqual(config.paper_crypto_momentum_stop_loss_pct, 0.01)
        self.assertEqual(config.live_crypto_momentum_stop_loss_pct, 0.015)

    def test_stop_loss_controls_keep_legacy_decimal_values(self) -> None:
        os.environ["SHADOW_STOP_LOSS_PCT"] = "0.02"
        os.environ["PAPER_CRYPTO_MOMENTUM_STOP_LOSS_PCT"] = "0.01"
        os.environ["LIVE_CRYPTO_MOMENTUM_STOP_LOSS_PCT"] = "0.01"

        config = load_runtime_config()

        self.assertEqual(config.shadow_stop_loss_pct, 0.02)
        self.assertEqual(config.paper_crypto_momentum_stop_loss_pct, 0.01)
        self.assertEqual(config.live_crypto_momentum_stop_loss_pct, 0.01)

    def test_execution_ratio_controls_accept_percent_numbers(self) -> None:
        os.environ["PAPER_EXECUTION_MIN_PROJECTED_GAIN_PCT"] = "1.5"
        os.environ["PAPER_EXECUTION_CRYPTO_MIN_PROJECTED_GAIN_PCT"] = "2"
        os.environ["LIVE_EXECUTION_MIN_PROJECTED_GAIN_PCT"] = "1.5"
        os.environ["LIVE_EXECUTION_CRYPTO_MIN_PROJECTED_GAIN_PCT"] = "2"
        os.environ["TRAILING_DRAWDOWN_OBSERVER_PAPER_GIVEBACK_PCT"] = "0.75"
        os.environ["TRAILING_DRAWDOWN_OBSERVER_LIVE_GIVEBACK_PCT"] = "0.75"

        config = load_runtime_config()

        self.assertEqual(config.paper_execution_min_projected_gain_pct, 0.015)
        self.assertEqual(config.paper_execution_crypto_min_projected_gain_pct, 0.02)
        self.assertEqual(config.live_execution_min_projected_gain_pct, 0.015)
        self.assertEqual(config.live_execution_crypto_min_projected_gain_pct, 0.02)
        self.assertEqual(config.trailing_drawdown_observer_paper_giveback_pct, 0.0075)
        self.assertEqual(config.trailing_drawdown_observer_live_giveback_pct, 0.0075)

    def test_execution_ratio_controls_keep_legacy_decimal_values(self) -> None:
        os.environ["PAPER_EXECUTION_MIN_PROJECTED_GAIN_PCT"] = "0.015"
        os.environ["PAPER_EXECUTION_CRYPTO_MIN_PROJECTED_GAIN_PCT"] = "0.02"
        os.environ["LIVE_EXECUTION_MIN_PROJECTED_GAIN_PCT"] = "0.015"
        os.environ["LIVE_EXECUTION_CRYPTO_MIN_PROJECTED_GAIN_PCT"] = "0.02"
        os.environ["TRAILING_DRAWDOWN_OBSERVER_PAPER_GIVEBACK_PCT"] = "0.0075"
        os.environ["TRAILING_DRAWDOWN_OBSERVER_LIVE_GIVEBACK_PCT"] = "0.0075"

        config = load_runtime_config()

        self.assertEqual(config.paper_execution_min_projected_gain_pct, 0.015)
        self.assertEqual(config.paper_execution_crypto_min_projected_gain_pct, 0.02)
        self.assertEqual(config.live_execution_min_projected_gain_pct, 0.015)
        self.assertEqual(config.live_execution_crypto_min_projected_gain_pct, 0.02)
        self.assertEqual(config.trailing_drawdown_observer_paper_giveback_pct, 0.0075)
        self.assertEqual(config.trailing_drawdown_observer_live_giveback_pct, 0.0075)

    def test_postgres_schema_is_normalized_from_environment(self) -> None:
        os.environ["POSTGRES_SCHEMA"] = "Live Ops-2026!"

        config = load_runtime_config()

        self.assertEqual(config.postgres_schema, "liveops2026")

    def test_armed_live_config_accepts_live_risk_lever_different_from_paper(self) -> None:
        os.environ["LIVE_EXECUTION_ENABLED"] = "true"
        os.environ["LIVE_EXECUTION_ACTIVATION_ACK"] = "LIVE_TRADING_APPROVED"
        os.environ["PAPER_EXECUTION_DEFAULT_NOTIONAL_USD"] = "10.00"
        os.environ["LIVE_EXECUTION_DEFAULT_NOTIONAL_USD"] = "11.00"

        config = load_runtime_config()

        self.assertEqual(config.paper_execution_default_notional_usd, 10.0)
        self.assertEqual(config.live_execution_default_notional_usd, 11.0)

    def test_armed_live_config_can_allow_named_paper_difference(self) -> None:
        os.environ["LIVE_EXECUTION_ENABLED"] = "true"
        os.environ["LIVE_EXECUTION_ACTIVATION_ACK"] = "LIVE_TRADING_APPROVED"
        os.environ["PAPER_EXECUTION_DEFAULT_NOTIONAL_USD"] = "10.00"
        os.environ["LIVE_EXECUTION_DEFAULT_NOTIONAL_USD"] = "11.00"
        os.environ[
            "LIVE_EXECUTION_ALLOWED_PAPER_DIFFERENCES"
        ] = "execution_default_notional_usd"

        config = load_runtime_config()

        self.assertEqual(config.paper_execution_default_notional_usd, 10.0)
        self.assertEqual(config.live_execution_default_notional_usd, 11.0)

    def test_crypto_momentum_paper_settings_override_legacy_global(self) -> None:
        os.environ["CENTAUR_MODE"] = "paper"
        os.environ["CENTAUR_ENVIRONMENT"] = "paper"
        os.environ["CRYPTO_MOMENTUM_MIN_DISCOVERY_SCORE"] = "4.5"
        os.environ["PAPER_CRYPTO_MOMENTUM_MIN_DISCOVERY_SCORE"] = "2.5"

        config = load_runtime_config()

        self.assertEqual(config.paper_crypto_momentum_min_discovery_score, 2.5)
        self.assertEqual(config.live_crypto_momentum_min_discovery_score, 2.5)
        self.assertEqual(config.crypto_momentum_min_discovery_score, 2.5)

    def test_crypto_momentum_live_settings_are_selected_for_live_environment(self) -> None:
        os.environ["CENTAUR_MODE"] = "live_dry"
        os.environ.pop("CENTAUR_ENVIRONMENT", None)
        os.environ["PAPER_CRYPTO_MOMENTUM_MIN_SIGNAL_SCORE"] = "60.0"
        os.environ["LIVE_CRYPTO_MOMENTUM_MIN_SIGNAL_SCORE"] = "72.0"
        os.environ[
            "LIVE_EXECUTION_ALLOWED_PAPER_DIFFERENCES"
        ] = "crypto_momentum_min_signal_score"

        config = load_runtime_config()

        self.assertEqual(config.centaur_environment, "live")
        self.assertEqual(config.paper_crypto_momentum_min_signal_score, 60.0)
        self.assertEqual(config.live_crypto_momentum_min_signal_score, 72.0)
        self.assertEqual(config.crypto_momentum_min_signal_score, 72.0)

    def test_score_to_trade_paper_and_live_settings_are_parsed_separately(self) -> None:
        os.environ["CENTAUR_MODE"] = "paper"
        os.environ["CENTAUR_ENVIRONMENT"] = "paper"
        os.environ["PAPER_MIN_SIGNAL_SCORE_TO_TRADE"] = "91.0"
        os.environ["LIVE_MIN_SIGNAL_SCORE_TO_TRADE"] = "97.0"
        os.environ[
            "LIVE_EXECUTION_ALLOWED_PAPER_DIFFERENCES"
        ] = "min_signal_score_to_trade"

        config = load_runtime_config()

        self.assertEqual(config.paper_min_signal_score_to_trade, 91.0)
        self.assertEqual(config.live_min_signal_score_to_trade, 97.0)

    def test_observe_only_score_floor_paper_and_live_settings_are_parsed(self) -> None:
        os.environ["PAPER_OBSERVE_ONLY_SIGNAL_SCORE_FLOOR"] = "80.0"
        os.environ["LIVE_OBSERVE_ONLY_SIGNAL_SCORE_FLOOR"] = "82.5"

        config = load_runtime_config()

        self.assertEqual(config.paper_observe_only_signal_score_floor, 80.0)
        self.assertEqual(config.live_observe_only_signal_score_floor, 82.5)

    def test_armed_live_config_accepts_crypto_momentum_different_from_paper(self) -> None:
        os.environ["LIVE_EXECUTION_ENABLED"] = "true"
        os.environ["LIVE_EXECUTION_ACTIVATION_ACK"] = "LIVE_TRADING_APPROVED"
        os.environ["PAPER_CRYPTO_MOMENTUM_STOP_LOSS_PCT"] = "0.01"
        os.environ["LIVE_CRYPTO_MOMENTUM_STOP_LOSS_PCT"] = "0.02"

        config = load_runtime_config()

        self.assertEqual(config.paper_crypto_momentum_stop_loss_pct, 0.01)
        self.assertEqual(config.live_crypto_momentum_stop_loss_pct, 0.02)

    def test_armed_live_config_rejects_unknown_allowed_difference(self) -> None:
        os.environ["LIVE_EXECUTION_ENABLED"] = "true"
        os.environ["LIVE_EXECUTION_ACTIVATION_ACK"] = "LIVE_TRADING_APPROVED"
        os.environ["LIVE_EXECUTION_ALLOWED_PAPER_DIFFERENCES"] = "made_up_lever"

        with self.assertRaisesRegex(
            ValueError,
            "live_lane_unknown_allowed_difference: made_up_lever",
        ):
            load_runtime_config()


if __name__ == "__main__":
    unittest.main()
