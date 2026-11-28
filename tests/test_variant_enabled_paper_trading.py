from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest

import main as main_module
from app.framework.runtime.models import TickContext
from app.framework.strategies.base import StrategyProfile
from app.framework.strategies.registry import evaluate_strategies
from app.framework.reporting.variant_research_cycle import (
    VariantResearchCycleAlreadyRunningError,
    VariantResearchCycleRunner,
)
from app.framework.reporting.strategy_variant_research import StrategyVariantResearchService
from app.framework.runtime.settings import load_runtime_config
from app.heartbeat import support as support_module

_ = main_module


class _FakeAdapter:
    def validate_entry_constraints(self, **_kwargs):
        return None

    def build_entry_order_request(self, **kwargs):
        return {
            "symbol": kwargs["proposal"]["symbol"],
            "side": "buy",
            "client_order_id": kwargs["client_order_id"],
            "notional": kwargs["notional_usd"],
        }


class _Ledger:
    def __init__(self, definitions=None, evaluations=None, recent_orders=None, promotions=None):
        self.definitions = []
        for row in list(definitions or []):
            normalized = dict(row)
            normalized.setdefault("generation_reason", "grid")
            normalized.setdefault("params_json", {})
            normalized.setdefault("enabled", False)
            self.definitions.append(normalized)
        self.evaluations = list(evaluations or [])
        self.recent_orders = list(recent_orders or [])
        self.promotions = {
            (str(item.get("strategy_id", "")), str(item.get("profile_id", ""))): dict(item)
            for item in list(promotions or [])
        }

    def ensure_strategy_variant_definition(self, **kwargs):
        row = {
            "variant_id": kwargs["variant_id"],
            "base_strategy_id": kwargs["base_strategy_id"],
            "profile_id": kwargs["profile_id"],
            "timeframe": kwargs["timeframe"],
            "params_json": dict(kwargs.get("params", {})),
            "generation_reason": kwargs.get("generation_reason", ""),
            "parent_variant_id": kwargs.get("parent_variant_id", ""),
            "enabled": bool(kwargs.get("enabled", False)),
            "evaluation_status": kwargs.get("evaluation_status", "pending"),
            "notes": kwargs.get("notes", ""),
        }
        existing = next((item for item in self.definitions if item["variant_id"] == row["variant_id"]), None)
        if existing is not None:
            return dict(existing)
        self.definitions.append(row)
        return dict(row)

    def record_strategy_variant_evaluation(self, **kwargs):
        row = dict(kwargs)
        self.evaluations.insert(0, row)
        return row

    def list_strategy_variant_definitions(self, *, base_strategy_id="", profile_id="", timeframe=""):
        rows = self.definitions
        if base_strategy_id:
            rows = [row for row in rows if str(row.get("base_strategy_id", "")) == base_strategy_id]
        if profile_id:
            rows = [row for row in rows if str(row.get("profile_id", "")) == profile_id]
        if timeframe:
            rows = [row for row in rows if str(row.get("timeframe", "")) == timeframe]
        return [dict(row) for row in rows]

    def list_strategy_variant_evaluations(self, *, base_strategy_id="", profile_id="", timeframe="", limit=500, **_kwargs):
        rows = self.evaluations
        if base_strategy_id:
            rows = [row for row in rows if str(row.get("base_strategy_id", "")) == base_strategy_id]
        if profile_id:
            rows = [row for row in rows if str(row.get("profile_id", "")) == profile_id]
        if timeframe:
            rows = [row for row in rows if str(row.get("timeframe", "")) == timeframe]
        return [dict(row) for row in rows][:limit]

    def enable_only_strategy_variant(self, *, variant_id: str):
        target = next(row for row in self.definitions if row["variant_id"] == variant_id)
        for row in self.definitions:
            if (
                row["base_strategy_id"],
                row["profile_id"],
                row["timeframe"],
            ) == (
                target["base_strategy_id"],
                target["profile_id"],
                target["timeframe"],
            ):
                row["enabled"] = row["variant_id"] == variant_id

    def list_recent_paper_trade_orders(self, *, limit=250):
        return list(self.recent_orders)[:limit]

    def get_strategy_promotion(self, *, strategy_id: str, profile_id: str):
        row = self.promotions.get((str(strategy_id), str(profile_id)))
        return dict(row) if row is not None else None

    def list_historical_bars(self, **_kwargs):
        return []

    def summarize_historical_bar_coverage(self, **_kwargs):
        return []


def _generated_snapback_variant(variant_id: str) -> dict[str, object]:
    return {
        "variant_id": variant_id,
        "base_strategy_id": "mean_reversion.snapback",
        "profile_id": "snapback_generated_equity_6ac8a2d355",
        "timeframe": "1Hour",
        "enabled": True,
        "params_json": {
            "__research_candidate_metadata__": {
                "source_profile_id": "snapback",
                "label": "Generated Snapback Equity",
            },
            "holding_window_minutes": 60,
            "stop_loss_pct": 0.01,
            "target_multiple": 2.0,
            "max_movement_pct": -0.98,
            "min_discovery_score": 1.0,
            "min_trade_count": 1,
            "min_signal_score": 0.5,
        },
    }


class _ResearchService:
    def run_research(self, **_kwargs):
        return {"variants_evaluated": 1}

    def explain_variant_failure(self, evaluation):
        if evaluation and bool(evaluation.get("beats_thresholds")):
            return []
        return ["score_below_threshold"]


class VariantEnabledPaperTradingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.original_get_execution_adapter = support_module.get_execution_adapter
        support_module.get_execution_adapter = lambda *_args, **_kwargs: _FakeAdapter()

    def tearDown(self) -> None:
        support_module.get_execution_adapter = self.original_get_execution_adapter

    def _config(self):
        return SimpleNamespace(
            paper_execution_equity_only=False,
            paper_execution_require_market_open=False,
            paper_execution_min_projected_gain_pct=0.01,
            paper_execution_crypto_min_projected_gain_pct=0.02,
            paper_execution_limit_buffer_bps=5.0,
            paper_execution_crypto_limit_buffer_bps=25.0,
            paper_execution_default_notional_usd=10.0,
            paper_execution_equity_broker_id="alpaca_paper",
            paper_execution_crypto_broker_id="alpaca_paper",
            trading212_paper_execution_enabled=False,
            trading212_paper_api_configured=False,
        )

    def _proposal(self, *, variant_id=""):
        return {
            "proposal_id": "proposal-1",
            "strategy_id": "mean_reversion.snapback",
            "strategy_family": "mean_reversion",
            "profile_id": "snapback",
            "variant_id": variant_id,
            "symbol": "AAPL",
            "asset_class": "equity",
            "direction": "long",
            "entry_price": 100.0,
            "stop_loss_price": 99.0,
            "target_price": 102.0,
            "source": "alpaca",
            "timeframe": "15Min",
        }

    def _contract_params(self, *, holding_window_minutes: int = 60):
        return {
            "stop_loss_pct": 0.01,
            "target_multiple": 2.0,
            "holding_window_minutes": holding_window_minutes,
        }

    def _context(self, ledger):
        return TickContext(
            tick_id="tick-1",
            started_at=datetime.now().astimezone(),
            config=self._config(),
            usage_ledger=ledger,
            state={"fx_gbp_reference": {}},
        )

    def test_paper_trader_ignores_disabled_variant(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "v-disabled",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": False,
                }
            ],
            promotions=[
                {
                    "strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "paper_approved": 1,
                    "max_paper_notional_usd": 10.0,
                    "max_open_trades": 1,
                    "cooldown_minutes": 0,
                }
            ],
        )
        approval, rejection = support_module._build_paper_trade_approval(
            context=self._context(ledger),
            proposal=self._proposal(variant_id="v-disabled"),
            tick_id="tick-1",
            config=self._config(),
            market_gate={"can_scan": True, "account_trade_ready": True, "equity_scan_ready": True, "crypto_scan_ready": True},
            position_symbols=set(),
            open_order_symbols=set(),
            broker_id="alpaca_paper",
        )
        self.assertIsNone(approval)
        self.assertEqual(rejection["reason"], "paper_variant_not_enabled")

    def test_paper_trader_allows_enabled_variant(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "v-enabled",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": self._contract_params(),
                    "enabled": True,
                }
            ],
            promotions=[
                {
                    "strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "paper_approved": 1,
                    "max_paper_notional_usd": 10.0,
                    "max_open_trades": 1,
                    "cooldown_minutes": 0,
                }
            ],
        )
        approval, rejection = support_module._build_paper_trade_approval(
            context=self._context(ledger),
            proposal=self._proposal(variant_id="v-enabled"),
            tick_id="tick-1",
            config=self._config(),
            market_gate={"can_scan": True, "account_trade_ready": True, "equity_scan_ready": True, "crypto_scan_ready": True},
            position_symbols=set(),
            open_order_symbols=set(),
            broker_id="alpaca_paper",
        )
        self.assertIsNone(rejection)
        self.assertEqual(approval["variant_id"], "v-enabled")
        self.assertEqual(approval["execution_mode"], "paper")
        self.assertEqual(approval["execution_contract_policy"], "exact_variant_replay_contract")
        self.assertEqual(approval["paper_stop_loss_pct"], 0.01)
        self.assertEqual(approval["paper_target_pct"], 0.02)
        self.assertEqual(approval["managed_exit_policy"], "time_exit")
        self.assertEqual(approval["max_hold_window_minutes"], 60)
        self.assertIsNone(approval["profit_capture_pct"])

    def test_enabling_strategy_family_without_exact_variant_is_not_enough(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "family-enabled",
                    "base_strategy_id": "mean_reversion",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": True,
                }
            ],
            promotions=[
                {
                    "strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "paper_approved": 1,
                    "max_paper_notional_usd": 10.0,
                    "max_open_trades": 1,
                    "cooldown_minutes": 0,
                }
            ],
        )
        approval, rejection = support_module._build_paper_trade_approval(
            context=self._context(ledger),
            proposal=self._proposal(variant_id="family-enabled"),
            tick_id="tick-1",
            config=self._config(),
            market_gate={"can_scan": True, "account_trade_ready": True, "equity_scan_ready": True, "crypto_scan_ready": True},
            position_symbols=set(),
            open_order_symbols=set(),
            broker_id="alpaca_paper",
        )
        self.assertIsNone(approval)
        self.assertEqual(rejection["reason"], "paper_variant_not_enabled")

    def test_paper_trader_requires_manual_promotion_before_enabled_variant_can_trade(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "v-enabled",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": self._contract_params(),
                    "enabled": True,
                }
            ]
        )
        approval, rejection = support_module._build_paper_trade_approval(
            context=self._context(ledger),
            proposal=self._proposal(variant_id="v-enabled"),
            tick_id="tick-1",
            config=self._config(),
            market_gate={"can_scan": True, "account_trade_ready": True, "equity_scan_ready": True, "crypto_scan_ready": True},
            position_symbols=set(),
            open_order_symbols=set(),
            broker_id="alpaca_paper",
        )
        self.assertIsNone(approval)
        self.assertEqual(rejection["reason"], "paper_promotion_required")

    def test_enabled_variant_without_resolved_contract_fails_closed_after_manual_promotion(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "v-enabled",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": True,
                }
            ],
            promotions=[
                {
                    "strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "paper_approved": 1,
                    "max_paper_notional_usd": 10.0,
                    "max_open_trades": 1,
                    "cooldown_minutes": 0,
                }
            ],
        )

        approval, rejection = support_module._build_paper_trade_approval(
            context=self._context(ledger),
            proposal=self._proposal(variant_id="v-enabled"),
            tick_id="tick-1",
            config=self._config(),
            market_gate={"can_scan": True, "account_trade_ready": True, "equity_scan_ready": True, "crypto_scan_ready": True},
            position_symbols=set(),
            open_order_symbols=set(),
            broker_id="alpaca_paper",
        )

        self.assertIsNone(approval)
        self.assertEqual(rejection["reason"], "paper_execution_contract_unresolved")
        self.assertIn("replay_stop_loss_pct_unresolved", rejection["contract_blockers"])

    def test_exact_contract_overrides_generic_profit_capture_and_hold_policy(self) -> None:
        config = self._config()
        config.paper_execution_min_projected_gain_pct = 0.015
        config.paper_execution_profit_capture_pct = 0.0165
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "v-enabled",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {
                        "stop_loss_pct": 0.01,
                        "target_multiple": 1.1,
                        "holding_window_minutes": 240,
                    },
                    "enabled": True,
                }
            ],
            promotions=[
                {
                    "strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "paper_approved": 1,
                    "max_paper_notional_usd": 10.0,
                    "max_open_trades": 1,
                    "cooldown_minutes": 0,
                }
            ],
        )
        proposal = self._proposal(variant_id="v-enabled")
        proposal["target_price"] = 101.1

        approval, rejection = support_module._build_paper_trade_approval(
            context=self._context(ledger),
            proposal=proposal,
            tick_id="tick-1",
            config=config,
            market_gate={"can_scan": True, "account_trade_ready": True, "equity_scan_ready": True, "crypto_scan_ready": True},
            position_symbols=set(),
            open_order_symbols=set(),
            broker_id="alpaca_paper",
        )

        self.assertIsNone(rejection)
        self.assertEqual(approval["target_price"], 101.1)
        self.assertEqual(approval["projected_gain_pct"], 0.011)
        self.assertEqual(approval["paper_target_pct"], 0.011)
        self.assertIsNone(approval["profit_capture_pct"])
        self.assertEqual(approval["managed_exit_policy"], "time_exit")
        self.assertEqual(approval["holding_window_minutes"], 240)
        self.assertEqual(approval["max_hold_window_minutes"], 240)

    def test_paper_signal_uses_enabled_variant_parameters(self) -> None:
        profile = StrategyProfile(
            strategy_id="mean_reversion.snapback",
            family="mean_reversion",
            profile_id="snapback",
            label="Snapback",
            asset_classes=("equity",),
            holding_window_code="15m",
            holding_window_minutes=15,
            stop_loss_pct=0.01,
            target_multiple=2.0,
            max_signals_per_tick=1,
            min_signal_score=0.5,
            parameters={"min_discovery_score": 0.5},
        )

        class _Strategy:
            def build_profiles(self, _config):
                return [profile]

            def evaluate_profile(self, *, profile, candidates, market_context):
                return []

        original_registry = support_module.evaluate_strategies.__globals__["build_strategy_registry"]
        support_module.evaluate_strategies.__globals__["build_strategy_registry"] = lambda: [_Strategy()]
        try:
            batch = evaluate_strategies(
                tick_id="tick-1",
                candidates=[{"symbol": "AAPL"}],
                config=SimpleNamespace(),
                usage_ledger=_Ledger(
                    definitions=[
                        {
                            "variant_id": "v-enabled",
                            "base_strategy_id": "mean_reversion.snapback",
                            "profile_id": "snapback",
                            "timeframe": "15Min",
                            "params_json": {
                                "holding_window_minutes": 30,
                                "stop_loss_pct": 0.02,
                                "target_multiple": 3.0,
                            },
                            "enabled": True,
                        }
                    ]
                ),
                market_context={"execution_lane": "paper"},
            )
            self.assertEqual(batch.profile_count, 1)
        finally:
            support_module.evaluate_strategies.__globals__["build_strategy_registry"] = original_registry

    def test_enabled_generated_paper_variant_emits_exact_identity_signal(self) -> None:
        variant_id = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655"
        batch = evaluate_strategies(
            tick_id="tick-1",
            candidates=[
                {
                    "source": "alpaca_equity_data",
                    "symbol": "AAPL",
                    "asset_class": "equity",
                    "canonical_instrument_id": "AAPL-US-EQUITY",
                    "close_price": 100.0,
                    "movement_pct": -1.2,
                    "discovery_score": 5.0,
                    "trade_count": 100,
                    "volume": 10_000,
                }
            ],
            config=load_runtime_config(),
            usage_ledger=_Ledger(definitions=[_generated_snapback_variant(variant_id)]),
            market_context={"execution_lane": "paper"},
        )

        exact_signals = [
            signal for signal in batch.signals if signal.variant_id == variant_id
        ]
        self.assertEqual(len(exact_signals), 1)
        signal = exact_signals[0]
        self.assertEqual(signal.strategy_id, "mean_reversion.snapback")
        self.assertEqual(signal.profile_id, "snapback_generated_equity_6ac8a2d355")
        self.assertEqual(signal.holding_window_minutes, 60)
        payload = signal.as_dict(tick_id="tick-1")
        self.assertEqual(payload["timeframe"], "1Hour")
        self.assertEqual(payload["variant_id"], variant_id)

    def test_enabled_generated_paper_variant_reports_evaluated_but_no_signal(self) -> None:
        variant_id = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655"
        batch = evaluate_strategies(
            tick_id="tick-1",
            candidates=[
                {
                    "source": "alpaca_equity_data",
                    "symbol": "AAPL",
                    "asset_class": "equity",
                    "canonical_instrument_id": "AAPL-US-EQUITY",
                    "close_price": 100.0,
                    "movement_pct": -0.2,
                    "discovery_score": 5.0,
                    "trade_count": 100,
                    "volume": 10_000,
                }
            ],
            config=load_runtime_config(),
            usage_ledger=_Ledger(definitions=[_generated_snapback_variant(variant_id)]),
            market_context={"execution_lane": "paper"},
        )

        diagnostics = batch.rejection_summary.get("profile_evaluations", [])
        exact = [
            item
            for item in diagnostics
            if item.get("variant_id") == variant_id
        ]
        self.assertEqual(len(exact), 1)
        self.assertEqual(exact[0]["profile_id"], "snapback_generated_equity_6ac8a2d355")
        self.assertEqual(exact[0]["profile_source"], "enabled_generated_variant")
        self.assertEqual(exact[0]["candidates_evaluated"], 1)
        self.assertEqual(exact[0]["signals_emitted"], 0)
        self.assertEqual(
            exact[0]["top_rejection_reasons"][0]["reason"],
            "movement_above_snapback_max",
        )

    def test_enabled_generated_paper_variant_reports_crypto_only_runtime_batch(self) -> None:
        variant_id = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655"
        batch = evaluate_strategies(
            tick_id="tick-1",
            candidates=[
                {
                    "source": "alpaca_crypto_data",
                    "symbol": "BTC/USD",
                    "asset_class": "crypto",
                    "canonical_instrument_id": "BTC-USD-CRYPTO",
                    "close_price": 100.0,
                    "movement_pct": -1.2,
                    "discovery_score": 5.0,
                    "trade_count": 100,
                    "volume": 10_000,
                },
                {
                    "source": "alpaca_crypto_data",
                    "symbol": "ETH/USD",
                    "asset_class": "crypto",
                    "canonical_instrument_id": "ETH-USD-CRYPTO",
                    "close_price": 50.0,
                    "movement_pct": -0.8,
                    "discovery_score": 5.0,
                    "trade_count": 100,
                    "volume": 10_000,
                },
            ],
            config=load_runtime_config(),
            usage_ledger=_Ledger(definitions=[_generated_snapback_variant(variant_id)]),
            market_context={
                "execution_lane": "paper",
                "market_gate": {
                    "reason": "crypto_only_window",
                    "equity_scan_ready": False,
                    "crypto_scan_ready": True,
                },
            },
        )

        diagnostics = batch.rejection_summary.get("profile_evaluations", [])
        exact = [item for item in diagnostics if item.get("variant_id") == variant_id]
        self.assertEqual(len(exact), 1)
        self.assertEqual(exact[0]["asset_classes"], ["equity"])
        self.assertEqual(exact[0]["runtime_candidate_asset_classes"], {"crypto": 2})
        self.assertEqual(exact[0]["market_window"]["reason"], "crypto_only_window")
        self.assertFalse(exact[0]["market_window"]["equity_ready"])
        self.assertTrue(exact[0]["market_window"]["crypto_ready"])
        self.assertEqual(exact[0]["signals_emitted"], 0)
        self.assertEqual(
            exact[0]["top_rejection_reasons"][0]["reason"],
            "asset_class_not_allowed",
        )

    def test_paper_signal_does_not_use_family_level_variant_override(self) -> None:
        captured_profiles = []
        profile = StrategyProfile(
            strategy_id="mean_reversion.snapback",
            family="mean_reversion",
            profile_id="snapback",
            label="Snapback",
            asset_classes=("equity",),
            holding_window_code="15m",
            holding_window_minutes=15,
            stop_loss_pct=0.01,
            target_multiple=2.0,
            max_signals_per_tick=1,
            min_signal_score=0.5,
            parameters={"min_discovery_score": 0.5},
        )

        class _Strategy:
            def build_profiles(self, _config):
                return [profile]

            def evaluate_profile(self, *, profile, candidates, market_context):
                captured_profiles.append(profile)
                return []

        original_registry = support_module.evaluate_strategies.__globals__["build_strategy_registry"]
        support_module.evaluate_strategies.__globals__["build_strategy_registry"] = lambda: [_Strategy()]
        try:
            evaluate_strategies(
                tick_id="tick-1",
                candidates=[{"symbol": "AAPL"}],
                config=SimpleNamespace(),
                usage_ledger=_Ledger(
                    definitions=[
                        {
                            "variant_id": "family-enabled",
                            "base_strategy_id": "mean_reversion",
                            "profile_id": "snapback",
                            "timeframe": "15Min",
                            "params_json": {
                                "holding_window_minutes": 30,
                            },
                            "enabled": True,
                        }
                    ]
                ),
                market_context={"execution_lane": "paper"},
            )
        finally:
            support_module.evaluate_strategies.__globals__["build_strategy_registry"] = original_registry
        self.assertEqual(len(captured_profiles), 1)
        captured = captured_profiles[0]
        self.assertEqual(captured.variant_id, "")
        self.assertEqual(captured.holding_window_minutes, 15)


class VariantResearchCycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._lock_temp_dir = TemporaryDirectory()
        self.variant_research_cycle_singleton_dir = str(
            Path(self._lock_temp_dir.name) / "variant-research-cycle.lock"
        )

    def tearDown(self) -> None:
        self._lock_temp_dir.cleanup()

    def _config(self):
        return SimpleNamespace(
            variant_research_cycle_singleton_dir=self.variant_research_cycle_singleton_dir
        )

    def _runtime_config(self):
        config = load_runtime_config()

        class _ConfigProxy:
            variant_research_cycle_singleton_dir = self.variant_research_cycle_singleton_dir

            def __getattr__(self, name):
                return getattr(config, name)

        return _ConfigProxy()

    def test_research_can_promote_better_disabled_variant(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "baseline-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": True,
                },
                {
                    "variant_id": "challenger-b",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": False,
                },
                {
                    "variant_id": "other-timeframe",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "1Hour",
                    "params_json": {},
                    "enabled": True,
                },
            ],
            evaluations=[
                {
                    "variant_id": "baseline-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "net_return_after_costs": 0.8,
                    "win_rate": 0.55,
                    "sample_size": 40,
                    "beats_thresholds": True,
                    "raw_json": {"diagnostics": {"symbols_with_decisions": ["AAPL", "MSFT"], "data_adequacy": {"zero_decision_reason": ""}}},
                },
                {
                    "variant_id": "challenger-b",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "net_return_after_costs": 1.4,
                    "win_rate": 0.6,
                    "sample_size": 45,
                    "beats_thresholds": True,
                    "raw_json": {"diagnostics": {"symbols_with_decisions": ["AAPL", "MSFT"], "data_adequacy": {"zero_decision_reason": ""}}},
                },
            ],
        )

        runner = VariantResearchCycleRunner(
            config=self._config(),
            usage_ledger=ledger,
            research_service=_ResearchService(),
        )
        report = runner.run(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
        )
        self.assertEqual(report["promotion_happened"], "yes")
        self.assertEqual(
            report["previous_enabled_variant"].split(" ")[0],
            "mean_reversion.snapback/snapback/15Min/baseline-a",
        )
        self.assertEqual(
            report["promoted_variant"].split(" ")[0],
            "mean_reversion.snapback/snapback/15Min/challenger-b",
        )
        enabled_15 = [row for row in ledger.definitions if row["timeframe"] == "15Min" and row["enabled"]]
        self.assertEqual([row["variant_id"] for row in enabled_15], ["challenger-b"])
        enabled_1h = [row for row in ledger.definitions if row["timeframe"] == "1Hour" and row["enabled"]]
        self.assertEqual([row["variant_id"] for row in enabled_1h], ["other-timeframe"])
        self.assertEqual(report["paper_execution_has_enabled_exact_variant"], "yes")

    def test_research_keeps_disabled_variants_available(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "v-disabled",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": False,
                }
            ],
            evaluations=[
                {
                    "variant_id": "v-disabled",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "net_return_after_costs": 0.3,
                    "win_rate": 0.51,
                    "sample_size": 20,
                    "beats_thresholds": False,
                }
            ],
        )

        class _TrackingResearchService(_ResearchService):
            def __init__(self):
                self.calls = []

            def run_research(self, **kwargs):
                self.calls.append(kwargs)
                return super().run_research(**kwargs)

        service = _TrackingResearchService()
        runner = VariantResearchCycleRunner(
            config=self._config(),
            usage_ledger=ledger,
            research_service=service,
        )
        runner.run(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
        )
        self.assertEqual(len(service.calls), 1)
        self.assertFalse(ledger.definitions[0]["enabled"])

    def test_no_enabled_variant_passing_candidate_becomes_enabled(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "bootstrap-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": False,
                }
            ],
            evaluations=[
                {
                    "variant_id": "bootstrap-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "net_return_after_costs": 0.8,
                    "win_rate": 0.6,
                    "sample_size": 60,
                    "beats_thresholds": True,
                    "drawdown": 0.2,
                    "raw_json": {"diagnostics": {"symbols_with_decisions": ["AAPL", "MSFT"], "data_adequacy": {"zero_decision_reason": ""}}},
                }
            ],
        )
        config = self._runtime_config()
        service = StrategyVariantResearchService(
            config=config,
            usage_ledger=ledger,
        )
        service.run_research = lambda **_kwargs: {"variants_evaluated": 1}  # type: ignore[method-assign]
        runner = VariantResearchCycleRunner(
            config=config,
            usage_ledger=ledger,
            research_service=service,
        )
        report = runner.run(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
        )
        self.assertEqual(report["promotion_happened"], "yes")
        self.assertEqual(report["promotion_reason"], "no_existing_enabled_variant_candidate_passed_gate")
        self.assertEqual(report["promoted_variant"].split(" ")[0], "mean_reversion.snapback/snapback/15Min/bootstrap-a")
        self.assertEqual(report["paper_execution_has_enabled_exact_variant_available"], "yes")
        self.assertTrue(ledger.definitions[0]["enabled"])

    def test_no_enabled_variant_failing_candidate_stays_disabled(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "bootstrap-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": False,
                }
            ],
            evaluations=[
                {
                    "variant_id": "bootstrap-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "net_return_after_costs": 0.05,
                    "win_rate": 0.51,
                    "sample_size": 20,
                    "beats_thresholds": False,
                    "drawdown": 0.3,
                    "raw_json": {"diagnostics": {"symbols_with_decisions": ["AAPL"], "data_adequacy": {"zero_decision_reason": ""}}},
                }
            ],
        )
        config = self._runtime_config()
        service = StrategyVariantResearchService(
            config=config,
            usage_ledger=ledger,
        )
        service.run_research = lambda **_kwargs: {"variants_evaluated": 1}  # type: ignore[method-assign]
        runner = VariantResearchCycleRunner(
            config=config,
            usage_ledger=ledger,
            research_service=service,
        )
        report = runner.run(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
        )
        self.assertEqual(report["promotion_happened"], "no")
        self.assertEqual(report["promotion_reason"], "no_existing_enabled_variant_candidate_failed_gate")
        self.assertEqual(report["paper_execution_has_enabled_exact_variant_available"], "no")
        self.assertIn("sample_size_too_small", report["failed_promotion_gate_reasons"])
        self.assertIn("net_return_below_threshold", report["failed_promotion_gate_reasons"])
        self.assertIn("concentration_fragility", report["failed_promotion_gate_reasons"])
        self.assertFalse(any(row["enabled"] for row in ledger.definitions))

    def test_disabled_variants_remain_researchable_when_another_exact_variant_is_enabled(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "baseline-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": True,
                },
                {
                    "variant_id": "challenger-b",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": False,
                },
            ],
            evaluations=[
                {
                    "variant_id": "baseline-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "net_return_after_costs": 0.8,
                    "win_rate": 0.55,
                    "sample_size": 40,
                    "beats_thresholds": True,
                    "raw_json": {"diagnostics": {"symbols_with_decisions": ["AAPL", "MSFT"], "data_adequacy": {"zero_decision_reason": ""}}},
                },
                {
                    "variant_id": "challenger-b",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "net_return_after_costs": 0.7,
                    "win_rate": 0.52,
                    "sample_size": 41,
                    "beats_thresholds": True,
                    "raw_json": {"diagnostics": {"symbols_with_decisions": ["AAPL", "MSFT"], "data_adequacy": {"zero_decision_reason": ""}}},
                },
            ],
        )
        runner = VariantResearchCycleRunner(
            config=self._config(),
            usage_ledger=ledger,
            research_service=_ResearchService(),
        )
        report = runner.run(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
        )
        self.assertEqual(report["promotion_happened"], "no")
        self.assertEqual(report["best_challenger_before_promotion"].split(" ")[0], "mean_reversion.snapback/snapback/15Min/challenger-b")
        self.assertEqual(report["if_no_promotion_why_not"], "best_disabled_variant_did_not_beat_enabled_required_margin")

    def test_failed_best_variant_reports_failure_reasons_and_next_action(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "baseline-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {
                        "max_movement_pct": -0.2,
                        "min_discovery_score": 4.0,
                        "min_trade_count": 5,
                        "stop_loss_pct": 0.02,
                        "target_multiple": 2.0,
                        "holding_window_minutes": 60,
                    },
                    "generation_reason": "baseline_profile",
                    "enabled": True,
                },
                {
                    "variant_id": "challenger-b",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {
                        "max_movement_pct": -0.2,
                        "min_discovery_score": 4.0,
                        "min_trade_count": 5,
                        "stop_loss_pct": 0.02,
                        "target_multiple": 2.0,
                        "holding_window_minutes": 60,
                    },
                    "generation_reason": "grid",
                    "enabled": False,
                },
            ],
            evaluations=[
                {
                    "variant_id": "baseline-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "net_return_after_costs": 0.8,
                    "win_rate": 0.55,
                    "sample_size": 40,
                    "beats_thresholds": True,
                    "raw_json": {"diagnostics": {"symbols_with_decisions": ["AAPL", "MSFT"], "data_adequacy": {"zero_decision_reason": ""}}},
                },
                {
                    "variant_id": "challenger-b",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "net_return_after_costs": -0.2,
                    "win_rate": 0.3,
                    "sample_size": 2,
                    "stop_hit_count": 4,
                    "target_hit_count": 0,
                    "time_exit_count": 1,
                    "beats_thresholds": False,
                    "raw_json": {"diagnostics": {"symbols_with_decisions": ["AAPL"], "data_adequacy": {"zero_decision_reason": ""}}},
                },
            ],
        )
        service = StrategyVariantResearchService(
            config=self._runtime_config(),
            usage_ledger=ledger,
        )
        service.run_research = lambda **_kwargs: {"variants_evaluated": 2}  # type: ignore[method-assign]
        runner = VariantResearchCycleRunner(
            config=self._runtime_config(),
            usage_ledger=ledger,
            research_service=service,
        )

        report = runner.run(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
        )

        self.assertEqual(report["promotion_happened"], "no")
        self.assertEqual(report["if_no_promotion_why_not"], "best_disabled_variant_failed_promotion_gate")
        self.assertIn("challenger-b", report["best_failed_variant"])
        self.assertIn("net_return_below_threshold", report["best_failed_variant_failure_reasons"])
        self.assertIn("sample_size_too_small", report["best_failed_variant_failure_reasons"])
        self.assertEqual(report["next_automatic_research_action"], "evaluate_new_failure_diagnosis_variants")
        self.assertTrue(report["next_variants_selected_or_created"])
        self.assertTrue(any(not row["enabled"] for row in ledger.definitions if row["variant_id"] == "challenger-b"))

    def test_existing_enabled_variant_better_passing_challenger_flips(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "baseline-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": True,
                },
                {
                    "variant_id": "challenger-b",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": False,
                },
            ],
            evaluations=[
                {
                    "variant_id": "baseline-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "net_return_after_costs": 0.6,
                    "win_rate": 0.55,
                    "sample_size": 50,
                    "beats_thresholds": True,
                    "drawdown": 0.2,
                    "raw_json": {"diagnostics": {"symbols_with_decisions": ["AAPL", "MSFT"], "data_adequacy": {"zero_decision_reason": ""}}},
                },
                {
                    "variant_id": "challenger-b",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "net_return_after_costs": 0.9,
                    "win_rate": 0.57,
                    "sample_size": 55,
                    "beats_thresholds": True,
                    "drawdown": 0.3,
                    "raw_json": {"diagnostics": {"symbols_with_decisions": ["AAPL", "MSFT"], "data_adequacy": {"zero_decision_reason": ""}}},
                },
            ],
        )
        config = self._runtime_config()
        service = StrategyVariantResearchService(
            config=config,
            usage_ledger=ledger,
        )
        service.run_research = lambda **_kwargs: {"variants_evaluated": 2}  # type: ignore[method-assign]
        runner = VariantResearchCycleRunner(
            config=config,
            usage_ledger=ledger,
            research_service=service,
        )
        report = runner.run(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
        )
        self.assertEqual(report["promotion_happened"], "yes")
        self.assertEqual(report["promotion_reason"], "disabled_variant_beat_enabled_and_passed_gate")
        enabled_variants = [row["variant_id"] for row in ledger.definitions if row["enabled"]]
        self.assertEqual(enabled_variants, ["challenger-b"])

    def test_failing_best_available_variant_is_never_enabled_just_because_none_active(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "bootstrap-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": False,
                },
                {
                    "variant_id": "bootstrap-b",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": False,
                },
            ],
            evaluations=[
                {
                    "variant_id": "bootstrap-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "net_return_after_costs": 0.09,
                    "win_rate": 0.7,
                    "sample_size": 49,
                    "beats_thresholds": False,
                    "drawdown": 0.05,
                    "raw_json": {"diagnostics": {"symbols_with_decisions": ["AAPL", "MSFT"], "data_adequacy": {"zero_decision_reason": ""}}},
                },
                {
                    "variant_id": "bootstrap-b",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "net_return_after_costs": 0.08,
                    "win_rate": 0.6,
                    "sample_size": 60,
                    "beats_thresholds": False,
                    "drawdown": 0.3,
                    "raw_json": {"diagnostics": {"symbols_with_decisions": ["AAPL", "MSFT"], "data_adequacy": {"zero_decision_reason": ""}}},
                },
            ],
        )
        config = self._runtime_config()
        service = StrategyVariantResearchService(
            config=config,
            usage_ledger=ledger,
        )
        service.run_research = lambda **_kwargs: {"variants_evaluated": 2}  # type: ignore[method-assign]
        runner = VariantResearchCycleRunner(
            config=config,
            usage_ledger=ledger,
            research_service=service,
        )
        report = runner.run(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            timeframe="15Min",
        )
        self.assertEqual(report["promotion_happened"], "no")
        self.assertEqual(report["paper_execution_has_enabled_exact_variant_available"], "no")
        self.assertFalse(any(row["enabled"] for row in ledger.definitions))

    def test_render_reports_requested_operator_fields(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "baseline-a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback",
                    "timeframe": "15Min",
                    "params_json": {},
                    "enabled": True,
                }
            ],
            evaluations=[],
        )
        runner = VariantResearchCycleRunner(
            config=self._config(),
            usage_ledger=ledger,
            research_service=_ResearchService(),
        )
        rendered = runner.render(
            runner.run(
                base_strategy_id="mean_reversion.snapback",
                profile_id="snapback",
                timeframe="15Min",
            )
        )
        self.assertIn("currently_enabled_variant=", rendered)
        self.assertIn("promotion_gate_thresholds=", rendered)
        self.assertIn("promotion_gate_passed=", rendered)
        self.assertIn("failed_promotion_gate_reasons=", rendered)
        self.assertIn("best_challenger_before_promotion=", rendered)
        self.assertIn("previous_enabled_variant=", rendered)
        self.assertIn("promoted_variant=", rendered)
        self.assertIn("promotion_happened=", rendered)
        self.assertIn("if_no_promotion_why_not=", rendered)
        self.assertIn("best_failed_variant=", rendered)
        self.assertIn("best_failed_variant_failure_reasons=", rendered)
        self.assertIn("next_variants_selected_or_created=", rendered)
        self.assertIn("next_automatic_research_action=", rendered)
        self.assertIn("pending_variants_found=", rendered)
        self.assertIn("pending_variants_selected=", rendered)
        self.assertIn("pending_variants_queued_for_this_run=", rendered)
        self.assertIn("pending_variants_selected_for_this_run=", rendered)
        self.assertIn("pending_variants_skipped=", rendered)
        self.assertIn("pending_variants_queued_but_not_evaluated=", rendered)
        self.assertIn("pending_variants_remaining_after_run=", rendered)
        self.assertIn("estimated_remaining_pending_count=", rendered)
        self.assertIn("variants_evaluated_this_run=", rendered)
        self.assertIn("variants_marked_evaluated_this_run=", rendered)
        self.assertIn("pending_variants_marked_evaluated_this_run=", rendered)
        self.assertIn("pending_variant_blocker=", rendered)
        self.assertIn("pending_operator_hint=", rendered)
        self.assertIn("paper_execution_has_enabled_exact_variant_available=", rendered)

    def test_pending_remaining_after_run_ignores_terminal_definition_status(self) -> None:
        ledger = _Ledger(
            definitions=[
                {
                    "variant_id": "generated.mean_reversion.snapback.snapback_generated_equity_78b30e3303.1Hour.v1",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_78b30e3303",
                    "timeframe": "1Hour",
                    "params_json": {},
                    "enabled": False,
                    "evaluation_status": "evaluated",
                    "latest_evaluation_at": datetime.now().astimezone(),
                },
                {
                    "variant_id": "pending-child",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_78b30e3303",
                    "timeframe": "1Hour",
                    "params_json": {},
                    "enabled": False,
                    "evaluation_status": "pending",
                    "latest_evaluation_at": None,
                },
            ],
            evaluations=[],
        )
        runner = VariantResearchCycleRunner(
            config=self._config(),
            usage_ledger=ledger,
            research_service=_ResearchService(),
        )

        summary = runner._evaluate_identity(
            identity={
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_78b30e3303",
                "timeframe": "1Hour",
            },
            research={
                "variant_selection_diagnostics": {
                    "pending_variants_found": [
                        {"variant_id": "pending-child", "selection_reason": "persisted_variant_pending_evaluation"}
                    ],
                    "pending_variants_queued_for_this_run": [
                        {"variant_id": "pending-child", "selection_reason": "persisted_variant_queued_for_this_run"}
                    ],
                    "pending_variants_selected_for_this_run": [],
                    "pending_variants_skipped": [
                        {"variant_id": "pending-child", "skip_reason": "runtime_budget_exhausted"}
                    ],
                    "pending_variants_queued_but_not_evaluated": [
                        {"variant_id": "pending-child", "skip_reason": "runtime_budget_exhausted"}
                    ],
                    "variants_marked_evaluated_this_run": [],
                    "pending_variants_marked_evaluated_this_run": [],
                },
                "evaluated_variant_results": [],
                "variants_evaluated": 0,
            },
        )

        self.assertEqual(
            [item["variant_id"] for item in summary["pending_variants_remaining_after_run"]],
            ["pending-child"],
        )
        self.assertEqual(summary["estimated_remaining_pending_count"], 1)
        self.assertIn("--max-runtime-seconds 900 --max-variants 5", summary["pending_operator_hint"])
        self.assertIn("--base-strategy mean_reversion.snapback", summary["pending_operator_hint"])

    def test_variant_cycle_skips_when_another_process_holds_lock(self) -> None:
        with TemporaryDirectory() as temp_dir:
            lock_dir = Path(temp_dir) / "variant-research.lock"
            lock_dir.mkdir()
            (lock_dir / "pid").write_text("pid=999999\n", encoding="utf-8")
            runner = VariantResearchCycleRunner(
                config=SimpleNamespace(variant_research_cycle_singleton_dir=str(lock_dir)),
                usage_ledger=_Ledger(),
                research_service=_ResearchService(),
            )
            runner._pid_is_running = lambda pid_text: pid_text == "999999"  # type: ignore[method-assign]

            with self.assertRaises(VariantResearchCycleAlreadyRunningError):
                runner.run(
                    base_strategy_id="mean_reversion.snapback",
                    profile_id="snapback",
                    timeframe="15Min",
                )
