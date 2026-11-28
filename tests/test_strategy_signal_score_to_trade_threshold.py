from __future__ import annotations

import importlib
import unittest
from datetime import datetime
from types import SimpleNamespace


class StrategySignalScoreToTradeThresholdTests(unittest.TestCase):
    def _context(self, *, environment: str) -> SimpleNamespace:
        return SimpleNamespace(
            tick_id="threshold-test",
            started_at=datetime.now().astimezone(),
            config=SimpleNamespace(
                centaur_environment=environment,
                strategy_allocation_min_checkpoints=2,
                strategy_allocation_favor_threshold=3.0,
                strategy_allocation_suppress_threshold=-8.9,
                paper_execution_enabled=True,
                paper_execution_kill_switch=False,
                live_execution_enabled=True,
                live_execution_kill_switch=False,
                paper_min_signal_score_to_trade=91.0,
                live_min_signal_score_to_trade=97.0,
                paper_execution_high_score_override_fitness_margin=0.25,
                live_execution_high_score_override_fitness_margin=0.75,
                paper_execution_allowed_strategies=("paper.strategy",),
                live_execution_allowed_strategies=("live.strategy",),
            ),
            state={
                "context_enrichment": {"candidates": [{"symbol": "AAPL"}]},
                "market_gate": {},
                "alpaca_account": {"summary": {"equity": 100000.0}},
                "strategy_fitness": {"summaries": []},
            },
            usage_ledger=SimpleNamespace(
                record_strategy_candidate_signals=lambda **_: None,
            ),
        )

    def test_paper_and_live_disable_score_override_even_when_knobs_exist(self) -> None:
        module = importlib.import_module(
            "app.heartbeat.steps.23_strategy_signals.implementation.main"
        )
        original_evaluate = module.evaluate_strategies
        original_allocate = module.allocate_strategy_signals
        original_advisor = module.ThresholdAdvisor
        original_thresholds = module._paper_allocation_suppress_thresholds
        score_to_trade_calls: list[dict[str, object]] = []

        class Signal:
            def as_dict(self, *, tick_id: str) -> dict[str, object]:
                return {
                    "tick_id": tick_id,
                    "strategy_id": "mean_reversion.snapback",
                    "symbol": "AAPL",
                    "asset_class": "equity",
                    "holding_window_code": "1h",
                    "signal_score": 92.0,
                }

        class Advisor:
            def __init__(self, **_: object) -> None:
                pass

            def effective_threshold(self, **_: object) -> dict[str, float]:
                return {"effective_threshold": -8.9}

        def evaluate_strategies(**_: object) -> SimpleNamespace:
            return SimpleNamespace(
                family_count=1,
                profile_count=1,
                signals=[Signal()],
                rejection_summary={},
            )

        def allocate_strategy_signals(**kwargs: object) -> tuple[list[dict[str, object]], dict[str, object]]:
            if "high_score_override_min_score" in kwargs:
                score_to_trade_calls.append(
                    {
                        "enabled": kwargs.get("high_score_override_enabled"),
                        "min_score": kwargs.get("high_score_override_min_score"),
                        "fitness_margin": kwargs.get(
                            "high_score_override_fitness_margin"
                        ),
                        "allowed_strategies": kwargs.get(
                            "high_score_override_allowed_strategies"
                        ),
                    }
                )
            return (
                list(kwargs["signals"]),
                {
                    "suppressed": 0,
                    "high_score_overrides": 0,
                    "favored": 0,
                    "raw_signals": [],
                    "suppressed_signals": [],
                },
            )

        try:
            module.evaluate_strategies = evaluate_strategies
            module.allocate_strategy_signals = allocate_strategy_signals
            module.ThresholdAdvisor = Advisor
            module._paper_allocation_suppress_thresholds = lambda *_, **__: {}

            module.run_implementation(self._context(environment="paper"))
            module.run_implementation(self._context(environment="live"))
        finally:
            module.evaluate_strategies = original_evaluate
            module.allocate_strategy_signals = original_allocate
            module.ThresholdAdvisor = original_advisor
            module._paper_allocation_suppress_thresholds = original_thresholds

        self.assertEqual(
            score_to_trade_calls,
            [
                {
                    "enabled": False,
                    "min_score": 91.0,
                    "fitness_margin": 0.25,
                    "allowed_strategies": set(),
                },
                {
                    "enabled": False,
                    "min_score": 97.0,
                    "fitness_margin": 0.75,
                    "allowed_strategies": set(),
                },
            ],
        )

    def test_only_paper_exact_approved_candidate_gets_suppression_bypass_identity(self) -> None:
        module = importlib.import_module(
            "app.heartbeat.steps.23_strategy_signals.implementation.main"
        )
        original_evaluate = module.evaluate_strategies
        original_allocate = module.allocate_strategy_signals
        original_thresholds = module._paper_allocation_suppress_thresholds
        bypass_calls: list[list[dict[str, str]]] = []

        class Signal:
            def as_dict(self, *, tick_id: str) -> dict[str, object]:
                return {
                    "tick_id": tick_id,
                    "strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_6ac8a2d355",
                    "variant_id": "approved-variant",
                    "symbol": "AAPL",
                    "asset_class": "equity",
                    "holding_window_code": "1h",
                    "signal_score": 40.0,
                }

        def evaluate_strategies(**_: object) -> SimpleNamespace:
            return SimpleNamespace(
                family_count=1,
                profile_count=1,
                signals=[Signal()],
                rejection_summary={},
            )

        def allocate_strategy_signals(**kwargs: object) -> tuple[list[dict[str, object]], dict[str, object]]:
            bypass_calls.append(list(kwargs.get("suppression_bypass_identities", []) or []))
            return (
                list(kwargs["signals"]),
                {
                    "suppressed": 0,
                    "high_score_overrides": 0,
                    "exact_paper_candidate_bypasses": 0,
                    "favored": 0,
                    "raw_signals": [],
                    "suppressed_signals": [],
                },
            )

        context = self._context(environment="paper")
        context.usage_ledger.list_strategy_variant_definitions = lambda: [
            {
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_6ac8a2d355",
                "timeframe": "1Hour",
                "variant_id": "approved-variant",
                "enabled": 1,
                "latest_evaluation_at": "2026-06-15T10:00:00+00:00",
            }
        ]
        context.usage_ledger.get_strategy_promotion = lambda **_: {"paper_approved": 1}
        live_context = self._context(environment="live")
        live_context.usage_ledger.list_strategy_variant_definitions = (
            context.usage_ledger.list_strategy_variant_definitions
        )
        live_context.usage_ledger.get_strategy_promotion = context.usage_ledger.get_strategy_promotion

        try:
            module.evaluate_strategies = evaluate_strategies
            module.allocate_strategy_signals = allocate_strategy_signals
            module._paper_allocation_suppress_thresholds = lambda *_, **__: {}

            module.run_implementation(context)
            module.run_implementation(live_context)
        finally:
            module.evaluate_strategies = original_evaluate
            module.allocate_strategy_signals = original_allocate
            module._paper_allocation_suppress_thresholds = original_thresholds

        self.assertEqual(bypass_calls[0], [])
        self.assertEqual(
            bypass_calls[1],
            [
                {
                    "strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_6ac8a2d355",
                    "timeframe": "1Hour",
                    "variant_id": "approved-variant",
                }
            ],
        )
        self.assertEqual(bypass_calls[2], [])
        self.assertEqual(
            bypass_calls[3],
            [
                {
                    "strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_6ac8a2d355",
                    "timeframe": "1Hour",
                    "variant_id": "approved-variant",
                }
            ],
        )

    def test_live_process_uses_paper_strategy_lane_when_only_paper_is_armed(self) -> None:
        module = importlib.import_module(
            "app.heartbeat.steps.23_strategy_signals.implementation.main"
        )
        original_evaluate = module.evaluate_strategies
        original_allocate = module.allocate_strategy_signals
        original_thresholds = module._paper_allocation_suppress_thresholds
        original_threshold_worker = module.request_threshold_advisor_update
        lanes: list[str] = []

        def evaluate_strategies(**kwargs: object) -> SimpleNamespace:
            market_context = kwargs.get("market_context", {})
            lanes.append(str(market_context.get("execution_lane", "")))
            return SimpleNamespace(
                family_count=1,
                profile_count=1,
                signals=[],
                rejection_summary={"profile_evaluations": []},
            )

        def allocate_strategy_signals(**kwargs: object) -> tuple[list[dict[str, object]], dict[str, object]]:
            return (
                list(kwargs["signals"]),
                {
                    "suppressed": 0,
                    "high_score_overrides": 0,
                    "exact_paper_candidate_bypasses": 0,
                    "favored": 0,
                    "raw_signals": [],
                    "suppressed_signals": [],
                },
            )

        paper_only = self._context(environment="live")
        paper_only.config.live_execution_enabled = False
        paper_only.config.live_execution_kill_switch = True
        live_active = self._context(environment="live")
        live_active.config.live_execution_enabled = True
        live_active.config.live_execution_kill_switch = False

        try:
            module.evaluate_strategies = evaluate_strategies
            module.allocate_strategy_signals = allocate_strategy_signals
            module._paper_allocation_suppress_thresholds = lambda *_, **__: {}
            module.request_threshold_advisor_update = lambda **_: {}

            module.run_implementation(paper_only)
            module.run_implementation(live_active)
        finally:
            module.evaluate_strategies = original_evaluate
            module.allocate_strategy_signals = original_allocate
            module._paper_allocation_suppress_thresholds = original_thresholds
            module.request_threshold_advisor_update = original_threshold_worker

        self.assertEqual(lanes, ["paper", "live"])


if __name__ == "__main__":
    unittest.main()
