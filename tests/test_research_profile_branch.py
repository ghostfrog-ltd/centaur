from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
import contextlib
from io import StringIO
import sys
import unittest

import main as main_module
from app.framework.reporting.research_profile_branch import (
    ResearchProfileBranchOptions,
    ResearchProfileBranchRunner,
)
from app.framework.reporting.strategy_variant_research import StrategyVariantResearchService
from app.framework.strategies.base import StrategyProfile


class _BranchLedger:
    backend = "sqlite"

    def __init__(self) -> None:
        self.definitions: list[dict[str, Any]] = []
        self.evaluations: list[dict[str, Any]] = []
        self.enabled_calls: list[str] = []

    def ensure_strategy_variant_definition(self, **kwargs: Any) -> dict[str, Any]:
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
            "enabled": bool(kwargs.get("enabled", False)),
            "evaluation_status": kwargs.get("evaluation_status", "pending"),
            "latest_evaluation_at": kwargs.get("latest_evaluation_at"),
            "notes": kwargs.get("notes", ""),
        }
        self.definitions.append(row)
        return row

    def update_strategy_variant_definition_status(self, **kwargs: Any) -> None:
        for row in self.definitions:
            if row["variant_id"] == kwargs["variant_id"]:
                row["evaluation_status"] = kwargs["evaluation_status"]
                row["latest_evaluation_at"] = kwargs.get("latest_evaluation_at")
                if "notes" in kwargs:
                    row["notes"] = kwargs.get("notes")

    def record_strategy_variant_evaluation(self, **kwargs: Any) -> dict[str, Any]:
        row = dict(kwargs)
        raw = dict(row.get("raw", {}) or row.get("raw_json", {}) or {})
        row["raw_json"] = raw
        self.evaluations.append(row)
        self.update_strategy_variant_definition_status(
            variant_id=row["variant_id"],
            evaluation_status=row["recommended_status"],
            latest_evaluation_at=row["evaluated_at"],
        )
        return row

    def list_strategy_variant_definitions(self, **kwargs: Any) -> list[dict[str, Any]]:
        rows = list(self.definitions)
        for key in ("base_strategy_id", "profile_id", "timeframe"):
            if kwargs.get(key):
                rows = [row for row in rows if row.get(key) == kwargs[key]]
        return list(rows)

    def list_strategy_variant_evaluations(self, **kwargs: Any) -> list[dict[str, Any]]:
        rows = list(self.evaluations)
        for key in ("base_strategy_id", "profile_id", "timeframe", "variant_id"):
            if kwargs.get(key):
                rows = [row for row in rows if row.get(key) == kwargs[key]]
        return list(reversed(rows))

    def enable_only_strategy_variant(self, *, variant_id: str) -> None:
        self.enabled_calls.append(variant_id)


class _BranchService(StrategyVariantResearchService):
    def __init__(self, *, config: SimpleNamespace, usage_ledger: _BranchLedger) -> None:
        self.config = config
        self.usage_ledger = usage_ledger
        self.logger = object()
        self.evaluate_calls: list[str] = []
        self.evaluate_kwargs: list[dict[str, Any]] = []
        self.metrics_by_variant: dict[str, dict[str, Any]] = {}

    def _resolve_profile(self, *, base_strategy_id: str, profile_id: str, timeframe: str) -> StrategyProfile:
        if str(base_strategy_id or "").startswith("crypto_pullback."):
            return StrategyProfile(
                strategy_id=base_strategy_id,
                family="crypto_pullback",
                profile_id=profile_id,
                label=profile_id,
                asset_classes=("crypto",),
                holding_window_code="1h",
                holding_window_minutes=60,
                stop_loss_pct=0.01,
                target_multiple=2.0,
                max_signals_per_tick=2,
                min_signal_score=58.0,
                parameters={
                    "min_pullback_pct": 1.0,
                    "max_pullback_pct": 10.0,
                    "min_discovery_score": 2.5,
                    "preferred_min_trade_count": 2,
                    "preferred_min_volume_gbp": 50_000.0,
                    "max_spread_pct": 0.25,
                },
            )
        if base_strategy_id == "crypto_research.dip_rebound":
            return StrategyProfile(
                strategy_id=base_strategy_id,
                family="crypto_research",
                profile_id=profile_id,
                label=profile_id,
                asset_classes=("crypto",),
                holding_window_code="1h",
                holding_window_minutes=60,
                stop_loss_pct=0.01,
                target_multiple=2.0,
                max_signals_per_tick=2,
                min_signal_score=58.0,
                parameters={
                    "min_pullback_pct": 0.25,
                    "max_pullback_pct": 2.5,
                    "min_discovery_score": 2.5,
                    "min_trade_count": 2,
                    "min_volume_gbp": 50_000.0,
                    "max_spread_pct": 0.25,
                },
            )
        return StrategyProfile(
            strategy_id=base_strategy_id,
            family=base_strategy_id,
            profile_id=profile_id,
            label=profile_id,
            asset_classes=("equity",),
            holding_window_code="1h",
            holding_window_minutes=60,
            stop_loss_pct=0.02,
            target_multiple=1.8,
            max_signals_per_tick=1,
            min_signal_score=55.0,
            parameters={
                "max_movement_pct": -0.18,
                "min_discovery_score": 4.0,
                "min_trade_count": 25,
                "min_expected_net_move_pct": 0.25,
                "estimated_round_trip_cost_pct": 0.38,
                "diagnostic_unconsumed_param": 7.0,
            },
        )

    def _generated_candidate_full_replay_scope(self, *, profile: StrategyProfile, timeframe: str) -> dict[str, Any]:
        now = datetime.now().astimezone()
        if str(profile.strategy_id or "") == "crypto_research.dip_rebound":
            symbols = ["BTC/USD", "ETH/USD", "SOL/USD"]
            return {
                "asset_class": "crypto",
                "timeframe": timeframe,
                "full_replay_possible": True,
                "start_at": now - timedelta(days=30),
                "end_at": now,
                "configured_universe_symbols": symbols,
                "available_coverage": {
                    "available_data_start": now - timedelta(days=30),
                    "available_data_end": now,
                    "available_symbols": symbols,
                    "available_rows": 664_938,
                },
                "reason": "full_configured_universe_available",
            }
        return {
            "asset_class": "equity",
            "timeframe": timeframe,
            "full_replay_possible": True,
            "start_at": now - timedelta(days=30),
            "end_at": now,
            "configured_universe_symbols": ["AAPL", "MSFT"],
            "available_coverage": {
                "available_data_start": now - timedelta(days=30),
                "available_data_end": now,
                "available_symbols": ["AAPL", "MSFT"],
                "available_rows": 10_000,
            },
            "reason": "full_configured_universe_available",
        }

    def _evaluate_variant(self, **kwargs: Any) -> dict[str, Any]:
        self.evaluate_kwargs.append(dict(kwargs))
        variant = dict(kwargs["variant"])
        profile = kwargs.get("profile")
        variant_id = str(variant["variant_id"])
        is_dip = (
            str(variant.get("base_strategy_id", "") or "") == "crypto_research.dip_rebound"
            or str(getattr(profile, "strategy_id", "") or "") == "crypto_research.dip_rebound"
        )
        is_crypto_pullback = str(variant.get("base_strategy_id", "") or "").startswith("crypto_pullback.")
        default_symbols = ["BTC/USD", "ETH/USD", "SOL/USD"] if (is_dip or is_crypto_pullback) else ["AAPL", "MSFT"]
        self.evaluate_calls.append(variant_id)
        metrics = dict(
            self.metrics_by_variant.get(
                variant_id,
                {
                    "sample_size": 1200,
                    "net_return_after_costs": 0.09,
                    "win_rate": 0.52,
                    "drawdown": 0.04,
                    "target_hit_count": 500,
                    "stop_hit_count": 400,
                    "time_exit_count": 300,
                    "symbols_tested": default_symbols,
                },
            )
        )
        symbols_tested = list(metrics.get("symbols_tested", default_symbols))
        return {
            "raw": {
                "variant_id": variant_id,
                "generation_reason": variant.get("generation_reason", ""),
                "params_json": dict(variant.get("params_json", {}) or {}),
                "diagnostics": {
                    "symbols_with_decisions": symbols_tested,
                    "replay_coverage": {
                        "full_available_history_used": "yes",
                        "outcomes_recorded": int(metrics.get("sample_size", 0) or 0),
                    },
                },
            },
            "variant_id": variant_id,
            "base_strategy_id": variant.get("base_strategy_id", "mean_reversion.snapback"),
            "profile_id": variant.get("profile_id", "snapback_generated_equity_6ac8a2d355"),
            "timeframe": variant.get("timeframe", "1Hour"),
            "replay_id": kwargs.get("replay_id", "replay"),
            "dataset_id": "dataset",
            "asset_class": "crypto" if (is_dip or is_crypto_pullback) else "equity",
            "symbols_tested": symbols_tested,
            "sample_size": int(metrics.get("sample_size", 0) or 0),
            "gross_return": float(metrics.get("net_return_after_costs", 0.0) or 0.0),
            "net_return_after_costs": float(metrics.get("net_return_after_costs", 0.0) or 0.0),
            "fees_cost": 0.0,
            "spread_cost": 0.0,
            "slippage_cost": 0.0,
            "win_rate": float(metrics.get("win_rate", 0.0) or 0.0),
            "drawdown": metrics.get("drawdown"),
            "target_hit_count": int(metrics.get("target_hit_count", 0) or 0),
            "stop_hit_count": int(metrics.get("stop_hit_count", 0) or 0),
            "time_exit_count": int(metrics.get("time_exit_count", 0) or 0),
            "candidates_evaluated": int(metrics.get("sample_size", 0) or 0),
            "proposals_created": int(metrics.get("sample_size", 0) or 0),
            "evaluated_at": datetime.now().astimezone(),
        }


def _config() -> SimpleNamespace:
    return SimpleNamespace(
        research_min_proposals=1000,
        research_min_net_return_pct=0.10,
        research_min_net_win_rate=0.55,
    )


def _options(**overrides: Any) -> ResearchProfileBranchOptions:
    payload = {
        "base_strategy_id": "mean_reversion.snapback",
        "profile_id": "snapback_generated_equity_6ac8a2d355",
        "timeframe": "1Hour",
        "max_generations": 2,
        "children_per_generation": 2,
        "patience_generations": 1,
        "min_improvement_score": 0.01,
        "max_runtime_minutes": 5,
    }
    payload.update(overrides)
    return ResearchProfileBranchOptions(**payload)


def _seed_definition(
    ledger: _BranchLedger,
    *,
    variant_id: str,
    parent_variant_id: str = "",
    generation_reason: str = "baseline_profile",
    evaluation_status: str = "pending",
    enabled: bool = False,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return ledger.ensure_strategy_variant_definition(
        variant_id=variant_id,
        base_strategy_id="mean_reversion.snapback",
        profile_id="snapback_generated_equity_6ac8a2d355",
        timeframe="1Hour",
        params=params or {
            "max_movement_pct": -0.18,
            "min_discovery_score": 4.0,
            "min_trade_count": 25,
            "stop_loss_pct": 0.02,
            "target_multiple": 1.8,
        },
        created_at=datetime.now().astimezone(),
        created_by="test",
        generation_reason=generation_reason,
        parent_variant_id=parent_variant_id,
        enabled=enabled,
        evaluation_status=evaluation_status,
    )


def _seed_eval(
    ledger: _BranchLedger,
    *,
    variant_id: str,
    sample_size: int = 1200,
    net_return: float = 0.11,
    win_rate: float = 0.52,
    drawdown: float | None = 0.03,
    beats_thresholds: bool = False,
    coverage: str = "yes",
) -> None:
    ledger.record_strategy_variant_evaluation(
        evaluation_id=f"eval-{variant_id}",
        variant_id=variant_id,
        base_strategy_id="mean_reversion.snapback",
        profile_id="snapback_generated_equity_6ac8a2d355",
        timeframe="1Hour",
        replay_id="replay",
        dataset_id="dataset",
        asset_class="equity",
        symbols_tested=["AAPL", "MSFT"],
        sample_size=sample_size,
        gross_return=net_return,
        net_return_after_costs=net_return,
        fees_cost=0.0,
        spread_cost=0.0,
        slippage_cost=0.0,
        win_rate=win_rate,
        drawdown=drawdown,
        target_hit_count=500,
        stop_hit_count=300,
        time_exit_count=400,
        candidates_evaluated=sample_size,
        proposals_created=sample_size,
        baseline_variant_id="baseline",
        baseline_strategy_key="mean_reversion.snapback/snapback_generated_equity_6ac8a2d355/1Hour",
        baseline_net_return_after_costs=0.0,
        baseline_win_rate=0.0,
        beats_baseline=False,
        beats_thresholds=beats_thresholds,
        recommended_status="evaluated",
        evaluated_at=datetime.now().astimezone(),
        raw={
            "diagnostics": {
                "symbols_with_decisions": ["AAPL", "MSFT"],
                "replay_coverage": {"full_available_history_used": coverage},
            }
        },
    )


def _dip_params(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {
        "min_pullback_pct": 0.25,
        "max_pullback_pct": 2.5,
        "min_discovery_score": 2.5,
        "min_trade_count": 2,
        "min_volume_gbp": 50_000.0,
        "max_spread_pct": 0.25,
        "stop_loss_pct": 0.01,
        "target_multiple": 2.0,
        "holding_window_minutes": 60,
    }
    params.update(overrides or {})
    return params


def _seed_dip_definition(
    ledger: _BranchLedger,
    *,
    variant_id: str,
    parent_variant_id: str = "",
    generation_reason: str = "baseline_profile",
    evaluation_status: str = "pending",
    enabled: bool = False,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return ledger.ensure_strategy_variant_definition(
        variant_id=variant_id,
        base_strategy_id="crypto_research.dip_rebound",
        profile_id="dip_rebound",
        timeframe="15Min",
        params=params or _dip_params(),
        created_at=datetime.now().astimezone(),
        created_by="test",
        generation_reason=generation_reason,
        parent_variant_id=parent_variant_id,
        enabled=enabled,
        evaluation_status=evaluation_status,
    )


def _seed_dip_eval(
    ledger: _BranchLedger,
    *,
    variant_id: str,
    sample_size: int = 4,
    net_return: float = -0.20,
    win_rate: float = 0.25,
    drawdown: float | None = 0.80,
    beats_thresholds: bool = False,
    coverage: str = "yes",
    symbols_tested: list[str] | None = None,
) -> None:
    symbols = symbols_tested or ["BTC/USD"]
    ledger.record_strategy_variant_evaluation(
        evaluation_id=f"eval-{variant_id}",
        variant_id=variant_id,
        base_strategy_id="crypto_research.dip_rebound",
        profile_id="dip_rebound",
        timeframe="15Min",
        replay_id="replay",
        dataset_id="dataset",
        asset_class="crypto",
        symbols_tested=symbols,
        sample_size=sample_size,
        gross_return=net_return,
        net_return_after_costs=net_return,
        fees_cost=0.0,
        spread_cost=0.0,
        slippage_cost=0.0,
        win_rate=win_rate,
        drawdown=drawdown,
        target_hit_count=1,
        stop_hit_count=2,
        time_exit_count=1,
        candidates_evaluated=sample_size,
        proposals_created=sample_size,
        baseline_variant_id="baseline",
        baseline_strategy_key="crypto_research.dip_rebound/dip_rebound/15Min",
        baseline_net_return_after_costs=0.0,
        baseline_win_rate=0.0,
        beats_baseline=False,
        beats_thresholds=beats_thresholds,
        recommended_status="evaluated",
        evaluated_at=datetime.now().astimezone(),
        raw={
            "diagnostics": {
                "symbols_with_decisions": symbols,
                "replay_coverage": {"full_available_history_used": coverage},
            }
        },
    )


def _crypto_pullback_params(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {
        "min_pullback_pct": 1.0,
        "max_pullback_pct": 10.0,
        "min_discovery_score": 2.5,
        "preferred_min_trade_count": 2,
        "preferred_min_volume_gbp": 50_000.0,
        "max_spread_pct": 0.25,
        "stop_loss_pct": 0.01,
        "target_multiple": 2.0,
        "holding_window_minutes": 60,
    }
    params.update(overrides or {})
    return params


def _seed_crypto_pullback_definition(
    ledger: _BranchLedger,
    *,
    variant_id: str,
    parent_variant_id: str = "",
    generation_reason: str = "baseline_profile",
    evaluation_status: str = "pending",
    enabled: bool = False,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return ledger.ensure_strategy_variant_definition(
        variant_id=variant_id,
        base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
        profile_id="extreme_drop_reversal_watch",
        timeframe="1Hour",
        params=params or _crypto_pullback_params(),
        created_at=datetime.now().astimezone(),
        created_by="test",
        generation_reason=generation_reason,
        parent_variant_id=parent_variant_id,
        enabled=enabled,
        evaluation_status=evaluation_status,
    )


def _seed_crypto_pullback_eval(
    ledger: _BranchLedger,
    *,
    variant_id: str,
    sample_size: int = 2547,
    net_return: float = 0.347575,
    win_rate: float = 0.595603,
    drawdown: float | None = 0.7717,
    beats_thresholds: bool = True,
    symbols_tested: list[str] | None = None,
    overall_verdict: str = "stable_across_symbols",
    concentration_status: str = "not_concentrated",
) -> None:
    symbols = symbols_tested or ["BTC/USD", "ETH/USD", "SOL/USD"]
    per_symbol_rows = [
        {
            "symbol": symbol,
            "sample_size": 800,
            "net_return_after_costs": 0.10,
            "win_rate": 0.58,
            "drawdown": 0.20,
            "stability_verdict": "symbol_promising_and_stable",
        }
        for symbol in symbols
    ]
    ledger.record_strategy_variant_evaluation(
        evaluation_id=f"eval-{variant_id}",
        variant_id=variant_id,
        base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
        profile_id="extreme_drop_reversal_watch",
        timeframe="1Hour",
        replay_id="symbol-stability-wide-ALL-SYMBOLS-test",
        dataset_id="historical_crypto_bars:1Hour:wide_all_symbol_subset",
        asset_class="crypto",
        symbols_tested=symbols,
        sample_size=sample_size,
        gross_return=net_return,
        net_return_after_costs=net_return,
        fees_cost=0.0,
        spread_cost=0.0,
        slippage_cost=0.0,
        win_rate=win_rate,
        drawdown=drawdown,
        target_hit_count=500,
        stop_hit_count=900,
        time_exit_count=1147,
        candidates_evaluated=sample_size,
        proposals_created=sample_size,
        baseline_variant_id="baseline",
        baseline_strategy_key="crypto_pullback.extreme_drop_reversal_watch/extreme_drop_reversal_watch/1Hour",
        baseline_net_return_after_costs=0.0,
        baseline_win_rate=0.0,
        beats_baseline=True,
        beats_thresholds=beats_thresholds,
        recommended_status="evaluated",
        evaluated_at=datetime.now().astimezone(),
        raw={
            "report_type": "symbol_subset_stability_all_symbols",
            "wider_period": True,
            "overall_verdict": overall_verdict,
            "aggregate_summary": {
                "sample_size": sample_size,
                "net_return_after_costs": net_return,
                "win_rate": win_rate,
                "drawdown": drawdown,
            },
            "symbols_tested": symbols,
            "symbols_profitable": symbols,
            "symbols_unprofitable": [],
            "per_symbol_rows": per_symbol_rows,
            "concentration_risk": {"status": concentration_status},
            "diagnostics": {
                "symbols_with_decisions": symbols,
                "replay_coverage": {"full_available_history_used": "yes"},
            },
        },
    )


class ResearchProfileBranchTests(unittest.TestCase):
    def _runner(self) -> tuple[_BranchLedger, _BranchService, ResearchProfileBranchRunner]:
        ledger = _BranchLedger()
        service = _BranchService(config=_config(), usage_ledger=ledger)
        return ledger, service, ResearchProfileBranchRunner(
            config=_config(),
            usage_ledger=ledger,
            research_service=service,
        )

    def test_near_miss_root_accepted_despite_stale_rejected_generated_idea(self) -> None:
        ledger, _service, runner = self._runner()
        candidate_id = "generated.mean_reversion.snapback.snapback_generated_equity_6ac8a2d355.1Hour.v1"
        _seed_definition(
            ledger,
            variant_id=candidate_id,
            generation_reason="research_expansion_candidate",
            evaluation_status="rejected_generated_idea",
            params={
                "__research_candidate_metadata__": {
                    "candidate_id": candidate_id,
                    "status": "queued_for_research",
                    "source_profile_id": "snapback",
                },
                "max_movement_pct": -0.18,
                "min_discovery_score": 4.0,
                "min_trade_count": 25,
                "stop_loss_pct": 0.02,
                "target_multiple": 1.8,
            },
        )
        _seed_eval(ledger, variant_id="near-miss", sample_size=2146, net_return=0.121416, win_rate=0.515377)

        report = runner.run(_options(children_per_generation=0))

        self.assertEqual(report["root_status"]["reason"], "near_miss_research_candidate")
        self.assertEqual(report["paper_trading_allowed"], "no")

    def test_unrelated_deferred_generated_candidates_do_not_block_branch(self) -> None:
        ledger, service, runner = self._runner()
        _seed_definition(ledger, variant_id="baseline")
        _seed_eval(ledger, variant_id="baseline", net_return=0.08, win_rate=0.51)
        ledger.ensure_strategy_variant_definition(
            variant_id="unrelated",
            base_strategy_id="crypto_research.range_breakout",
            profile_id="range_breakout_generated",
            timeframe="15Min",
            params={"x": 1},
            created_at=datetime.now().astimezone(),
            created_by="test",
            generation_reason="research_expansion_candidate",
            evaluation_status="deprioritise_until_new_data",
        )

        report = runner.run(_options(max_generations=1, children_per_generation=1))

        self.assertGreaterEqual(report["children_generated"], 1)
        self.assertTrue(all("range_breakout" not in call for call in service.evaluate_calls))

    def test_variants_are_scored_and_reported_best_first(self) -> None:
        ledger, _service, runner = self._runner()
        _seed_definition(ledger, variant_id="weak")
        _seed_definition(ledger, variant_id="strong", generation_reason="follow_on")
        _seed_eval(ledger, variant_id="weak", sample_size=1200, net_return=0.08, win_rate=0.50)
        _seed_eval(ledger, variant_id="strong", sample_size=1300, net_return=0.12, win_rate=0.56, beats_thresholds=True)

        report = runner.run(_options(children_per_generation=0))

        self.assertEqual(report["ranked_table"][0]["variant_id"], "strong")
        self.assertTrue(report["ranked_table"][0]["promotion_gate_passed"])

    def test_same_exact_best_variant_is_not_replayed_pointlessly(self) -> None:
        ledger, service, runner = self._runner()
        _seed_definition(ledger, variant_id="best")
        _seed_eval(ledger, variant_id="best", sample_size=1200, net_return=0.11, win_rate=0.52)

        runner.run(_options(children_per_generation=0))

        self.assertEqual(service.evaluate_calls, [])

    def test_children_are_generated_from_best_current_parent(self) -> None:
        ledger, _service, runner = self._runner()
        _seed_definition(ledger, variant_id="weak", params={"min_discovery_score": 3.0, "min_trade_count": 10, "stop_loss_pct": 0.02, "target_multiple": 1.8})
        _seed_definition(ledger, variant_id="best", params={"min_discovery_score": 4.0, "min_trade_count": 25, "stop_loss_pct": 0.02, "target_multiple": 1.8})
        _seed_eval(ledger, variant_id="weak", net_return=0.05, win_rate=0.49)
        _seed_eval(ledger, variant_id="best", net_return=0.12, win_rate=0.52)

        report = runner.run(_options(max_generations=1, children_per_generation=1))
        created = [row for row in ledger.definitions if row.get("parent_variant_id") == "best"]

        self.assertEqual(report["children_generated"], 1)
        self.assertEqual(len(created), 1)

    def test_generation_falls_back_to_next_ranked_parent_when_best_is_exhausted(self) -> None:
        ledger, service, runner = self._runner()
        _seed_definition(ledger, variant_id="weak", params={"min_discovery_score": 3.0, "min_trade_count": 10, "stop_loss_pct": 0.02, "target_multiple": 1.8})
        _seed_definition(ledger, variant_id="best", params={"min_discovery_score": 4.0, "min_trade_count": 25, "stop_loss_pct": 0.02, "target_multiple": 1.8})
        _seed_definition(
            ledger,
            variant_id="duplicate-best-child",
            params={
                "max_movement_pct": -0.18,
                "min_discovery_score": 4.5,
                "min_trade_count": 25,
                "min_expected_net_move_pct": 0.25,
                "estimated_round_trip_cost_pct": 0.38,
                "stop_loss_pct": 0.02,
                "target_multiple": 1.8,
                "holding_window_minutes": 60,
                "diagnostic_unconsumed_param": 7.0,
            },
        )
        _seed_eval(ledger, variant_id="weak", net_return=0.08, win_rate=0.50)
        _seed_eval(ledger, variant_id="best", net_return=0.12, win_rate=0.52)
        _seed_eval(ledger, variant_id="duplicate-best-child", net_return=-0.20, win_rate=0.20)

        def _specs(*, parent_params: dict[str, Any], **_kwargs: Any) -> list[tuple[str, dict[str, Any]]]:
            if float(parent_params.get("min_discovery_score", 0.0) or 0.0) == 4.0:
                return [("best_duplicate", {"min_discovery_score": 4.5})]
            return [("alternative_new", {"min_discovery_score": 3.5})]

        service._follow_on_variant_specs = _specs  # type: ignore[method-assign]

        report = runner.run(_options(max_generations=1, children_per_generation=1))
        created = [row for row in ledger.definitions if row.get("parent_variant_id") == "weak"]

        self.assertEqual(report["children_generated"], 1)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["generation_reason"], "alternative_new")
        self.assertEqual(report["parent_branches_used"][0]["variant_id"], "best")
        self.assertEqual(report["parent_branches_used"][0]["created_children"], 0)
        self.assertTrue(
            any(
                row["variant_id"] == "weak" and row["created_children"] == 1
                for row in report["parent_branches_used"]
            )
        )

    def test_branch_stops_after_patience_generations_with_no_improvement(self) -> None:
        ledger, service, runner = self._runner()
        _seed_definition(ledger, variant_id="parent")
        _seed_eval(ledger, variant_id="parent", net_return=0.12, win_rate=0.52)
        service.metrics_by_variant = {}

        report = runner.run(_options(max_generations=3, children_per_generation=1, patience_generations=1))

        self.assertEqual(report["stop_reason"], "patience_generations_without_improvement")

    def test_branch_resumes_from_persisted_pending_state(self) -> None:
        ledger, service, runner = self._runner()
        _seed_definition(ledger, variant_id="parent")
        _seed_definition(
            ledger,
            variant_id="pending-child",
            parent_variant_id="parent",
            generation_reason="win_rate_stricter_entry",
            params={
                "min_discovery_score": 4.5,
                "min_trade_count": 25,
                "stop_loss_pct": 0.02,
                "target_multiple": 1.8,
            },
        )
        _seed_eval(ledger, variant_id="parent", net_return=0.10, win_rate=0.51)

        report = runner.run(_options(max_generations=1, children_per_generation=2))

        self.assertEqual(report["children_generated"], 0)
        self.assertIn("pending-child", service.evaluate_calls)
        self.assertEqual(report["children_replayed"], 1)

    def test_paper_live_state_remains_unchanged_and_gates_remain_intact(self) -> None:
        ledger, _service, runner = self._runner()
        _seed_definition(ledger, variant_id="parent", enabled=True)
        _seed_eval(ledger, variant_id="parent", sample_size=1200, net_return=0.12, win_rate=0.52)

        report = runner.run(_options(children_per_generation=0))

        self.assertEqual(ledger.enabled_calls, [])
        self.assertEqual(report["paper_execution_has_enabled_exact_variant_available"], "yes")
        self.assertEqual(report["paper_trading_allowed"], "no")
        self.assertEqual(report["ranked_table"][0]["enabled"], True)
        self.assertIn("win_rate_below_threshold", report["ranked_table"][0]["failed_promotion_gate_reasons"])

    def test_child_mutation_changes_resolved_executable_parameters(self) -> None:
        ledger, service, runner = self._runner()
        _seed_definition(
            ledger,
            variant_id="parent",
            params={
                "max_movement_pct": -0.18,
                "min_discovery_score": 4.0,
                "min_trade_count": 25,
                "min_expected_net_move_pct": 0.25,
                "stop_loss_pct": 0.02,
                "target_multiple": 1.8,
                "holding_window_minutes": 60,
            },
        )
        child = _seed_definition(
            ledger,
            variant_id="child",
            parent_variant_id="parent",
            generation_reason="win_rate_deeper_snapback_pullback",
            params={
                "max_movement_pct": -0.25,
                "min_discovery_score": 4.75,
                "min_trade_count": 35,
                "min_expected_net_move_pct": 0.5,
                "stop_loss_pct": 0.017,
                "target_multiple": 2.0,
                "holding_window_minutes": 120,
            },
        )
        _seed_eval(ledger, variant_id="child", sample_size=1200, net_return=0.12, win_rate=0.52)

        base_profile = service._resolve_profile(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            timeframe="1Hour",
        )
        executable = service._profile_from_variant(profile=base_profile, variant=child)
        ranked = runner._ranked_rows(_options(children_per_generation=0))
        child_row = next(row for row in ranked if row["variant_id"] == "child")

        self.assertEqual(executable.parameters["max_movement_pct"], -0.25)
        self.assertEqual(executable.parameters["min_discovery_score"], 4.75)
        self.assertEqual(executable.parameters["min_trade_count"], 35)
        self.assertEqual(executable.parameters["min_expected_net_move_pct"], 0.5)
        self.assertEqual(executable.stop_loss_pct, 0.017)
        self.assertEqual(executable.target_multiple, 2.0)
        self.assertEqual(executable.holding_window_minutes, 120)
        self.assertEqual(
            set(child_row["changed_params"]),
            {
                "max_movement_pct",
                "min_discovery_score",
                "min_trade_count",
                "min_expected_net_move_pct",
                "stop_loss_pct",
                "target_multiple",
                "holding_window_minutes",
            },
        )
        self.assertTrue(
            all(
                item["consumed"] is True
                for item in child_row["changed_params_consumed_by_evaluator"].values()
            )
        )

    def test_param_report_lists_accepted_cli_args_and_discovered_params(self) -> None:
        ledger, _service, runner = self._runner()
        _seed_definition(ledger, variant_id="parent")
        report = runner.build_param_report(_options(children_per_generation=0))

        args = {row["arg"] for row in report["accepted_cli_args"]}
        params = {row["param"]: row for row in report["supported_snapback_branch_params"]}

        self.assertIn("--research-profile-branch", args)
        self.assertIn("--research-profile-branch-param-report", args)
        self.assertIn("--show-params-only", args)
        self.assertIn("--set-param", args)
        self.assertIn("--param-json", args)
        self.assertEqual(params["max_movement_pct"]["current_value"], -0.18)
        self.assertEqual(params["estimated_round_trip_cost_pct"]["current_value"], 0.38)
        self.assertIn("diagnostic_unconsumed_param", params)
        self.assertEqual(params["diagnostic_unconsumed_param"]["mutable_now"], "no")
        self.assertIn("max_movement_pct", report["supported_mutation_params"])

    def test_unknown_mutation_params_are_skipped_with_reason(self) -> None:
        ledger, service, runner = self._runner()
        parent = _seed_definition(ledger, variant_id="parent")
        service._follow_on_variant_specs = lambda **_kwargs: [  # type: ignore[method-assign]
            ("bad_unknown_param", {"imaginary_param": 1.0}),
            ("good_supported_param", {"min_discovery_score": 4.5}),
        ]
        report = runner.build_param_report(_options(children_per_generation=0))

        creation = runner._create_supported_follow_on_variants(
            options=_options(children_per_generation=2),
            parent_definition=parent,
            failure_reasons=["win_rate_below_threshold"],
            max_new_variants=2,
            param_report=report,
        )

        self.assertEqual(len(creation["created"]), 1)
        self.assertEqual(creation["created"][0]["generation_reason"], "good_supported_param")
        self.assertEqual(creation["skipped"][0]["param"], "imaginary_param")
        self.assertEqual(creation["skipped"][0]["reason"], "unsupported_or_not_consumed")

    def test_explicit_param_override_persists_supported_research_variant(self) -> None:
        ledger, _service, runner = self._runner()
        _seed_definition(ledger, variant_id="parent")
        _seed_eval(ledger, variant_id="parent", net_return=0.10, win_rate=0.51)

        report = runner.run(
            _options(
                max_generations=1,
                children_per_generation=0,
                param_overrides={"stop_loss_pct": 0.006, "holding_window_minutes": 120},
            )
        )
        override_rows = [
            row for row in ledger.definitions
            if row["generation_reason"] == "explicit_param_override"
        ]

        self.assertEqual(report["paper_trading_allowed"], "no")
        self.assertEqual(len(override_rows), 1)
        self.assertEqual(override_rows[0]["params_json"]["stop_loss_pct"], 0.006)
        self.assertEqual(override_rows[0]["params_json"]["holding_window_minutes"], 120)
        self.assertEqual(report["applied_param_overrides"][0]["params"]["stop_loss_pct"], 0.006)

    def test_unsupported_param_override_fails_safely(self) -> None:
        _ledger, _service, runner = self._runner()

        with self.assertRaisesRegex(ValueError, "Unsupported branch param override"):
            runner.run(
                _options(
                    max_generations=1,
                    children_per_generation=0,
                    param_overrides={"imaginary_param": 1.0},
                )
            )

    def test_snapback_failure_mutations_target_win_rate_drawdown_and_score(self) -> None:
        ledger, service, _runner = self._runner()
        parent = _seed_definition(
            ledger,
            variant_id="parent",
            params={
                "max_movement_pct": -0.18,
                "min_discovery_score": 4.0,
                "min_trade_count": 25,
                "min_expected_net_move_pct": 0.25,
                "stop_loss_pct": 0.02,
                "target_multiple": 1.8,
                "holding_window_minutes": 60,
            },
        )

        created = service._create_follow_on_variants(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            timeframe="1Hour",
            parent_definition=parent,
            failure_reasons=[
                "win_rate_below_threshold",
                "max_drawdown_too_high",
                "score_below_threshold",
            ],
            max_new_variants=20,
        )
        reasons = {str(item["generation_reason"]) for item in created}
        params = [dict(item["params_json"]) for item in created]

        self.assertIn("win_rate_deeper_snapback_pullback", reasons)
        self.assertIn("drawdown_tighter_stop", reasons)
        self.assertIn("score_higher_target_multiple", reasons)
        self.assertTrue(any(float(item.get("max_movement_pct", 0.0) or 0.0) < -0.18 for item in params))
        self.assertTrue(any(float(item.get("stop_loss_pct", 1.0) or 1.0) < 0.02 for item in params))
        self.assertTrue(any(float(item.get("target_multiple", 0.0) or 0.0) > 1.8 for item in params))

    def test_drawdown_only_focus_prioritizes_supported_drawdown_params(self) -> None:
        ledger, _service, runner = self._runner()
        parent = _seed_definition(
            ledger,
            variant_id="parent",
            params={
                "max_movement_pct": -0.18,
                "min_discovery_score": 4.0,
                "min_trade_count": 25,
                "min_expected_net_move_pct": 0.25,
                "stop_loss_pct": 0.02,
                "target_multiple": 1.8,
                "holding_window_minutes": 240,
            },
        )
        report = runner.build_param_report(_options(children_per_generation=0))

        creation = runner._create_supported_follow_on_variants(
            options=_options(children_per_generation=3),
            parent_definition=parent,
            failure_reasons=["max_drawdown_too_high"],
            max_new_variants=3,
            param_report=report,
        )
        reasons = [row["generation_reason"] for row in creation["created"]]

        self.assertTrue(reasons)
        self.assertTrue(all(str(reason).startswith("drawdown_") for reason in reasons))
        self.assertFalse(creation["skipped"])

    def test_drawdown_focus_keeps_best_score_and_best_gap_parent_branches(self) -> None:
        ledger, _service, runner = self._runner()
        _seed_definition(
            ledger,
            variant_id="best-score",
            params={
                "max_movement_pct": -0.18,
                "min_discovery_score": 4.0,
                "min_trade_count": 25,
                "min_expected_net_move_pct": 0.25,
                "stop_loss_pct": 0.02,
                "target_multiple": 1.8,
                "holding_window_minutes": 240,
            },
        )
        _seed_definition(
            ledger,
            variant_id="best-gap",
            params={
                "max_movement_pct": -0.28,
                "min_discovery_score": 4.5,
                "min_trade_count": 35,
                "min_expected_net_move_pct": 0.25,
                "stop_loss_pct": 0.018,
                "target_multiple": 1.5,
                "holding_window_minutes": 240,
            },
        )
        _seed_eval(
            ledger,
            variant_id="best-score",
            net_return=0.40,
            win_rate=0.80,
            drawdown=0.60,
            beats_thresholds=True,
        )
        _seed_eval(
            ledger,
            variant_id="best-gap",
            net_return=0.25,
            win_rate=0.75,
            drawdown=0.30,
            beats_thresholds=True,
        )

        report = runner.run(_options(max_generations=1, children_per_generation=4, patience_generations=1))
        parents = {
            str(row.get("parent_variant_id", "") or "")
            for row in ledger.definitions
            if str(row.get("generation_reason", "") or "").startswith("drawdown_")
        }
        rendered = runner.render(report)

        self.assertEqual(report["current_best_by_score"]["variant_id"], "best-score")
        self.assertEqual(report["closest_to_drawdown_pass"]["variant_id"], "best-gap")
        self.assertEqual(report["current_best_by_score"]["drawdown_gate_gap"], 0.20)
        self.assertEqual(report["closest_to_drawdown_pass"]["drawdown_gate_gap"], 0.05)
        self.assertIn("best-score", parents)
        self.assertIn("best-gap", parents)
        self.assertIn("drawdown_gate_gap", rendered)
        self.assertIn('"role": "best_score"', rendered)
        self.assertIn('"role": "best_drawdown_gap"', rendered)

    def test_crypto_pullback_drawdown_branch_anchors_base_and_reports_all_symbol_policy(self) -> None:
        ledger, service, runner = self._runner()
        base_variant = (
            "crypto_pullback.extreme_drop_reversal_watch:"
            "extreme_drop_reversal_watch:1Hour:14996a7d95f1"
        )
        other_variant = (
            "crypto_pullback.extreme_drop_reversal_watch:"
            "extreme_drop_reversal_watch:1Hour:other"
        )
        _seed_crypto_pullback_definition(ledger, variant_id=base_variant)
        _seed_crypto_pullback_definition(
            ledger,
            variant_id=other_variant,
            params=_crypto_pullback_params({"stop_loss_pct": 0.009}),
        )
        _seed_crypto_pullback_definition(
            ledger,
            variant_id="crypto_pullback.extreme_drop_reversal_watch:extreme_drop_reversal_watch:1Hour:pending-unrelated",
            params=_crypto_pullback_params({"target_multiple": 1.9}),
            evaluation_status="pending",
        )
        _seed_crypto_pullback_eval(ledger, variant_id=base_variant)
        ledger.record_strategy_variant_evaluation(
            evaluation_id=f"eval-latest-{base_variant}",
            variant_id=base_variant,
            base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
            profile_id="extreme_drop_reversal_watch",
            timeframe="1Hour",
            replay_id="profile-branch-latest",
            dataset_id="historical_crypto_bars:1Hour:30d",
            asset_class="crypto",
            symbols_tested=["BTC/USD", "ETH/USD", "SOL/USD"],
            sample_size=2547,
            gross_return=0.347575,
            net_return_after_costs=0.347575,
            fees_cost=0.0,
            spread_cost=0.0,
            slippage_cost=0.0,
            win_rate=0.595603,
            drawdown=0.7717,
            target_hit_count=500,
            stop_hit_count=900,
            time_exit_count=1147,
            candidates_evaluated=2547,
            proposals_created=2547,
            baseline_variant_id="baseline",
            baseline_strategy_key="crypto_pullback.extreme_drop_reversal_watch/extreme_drop_reversal_watch/1Hour",
            baseline_net_return_after_costs=0.0,
            baseline_win_rate=0.0,
            beats_baseline=True,
            beats_thresholds=True,
            recommended_status="evaluated",
            evaluated_at=datetime.now().astimezone(),
            raw={
                "diagnostics": {
                    "symbols_with_decisions": ["BTC/USD", "ETH/USD", "SOL/USD"],
                    "replay_coverage": {"full_available_history_used": "yes"},
                }
            },
        )
        _seed_crypto_pullback_eval(
            ledger,
            variant_id=other_variant,
            net_return=0.60,
            win_rate=0.61,
            drawdown=0.90,
        )

        report = runner.run(
            _options(
                base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
                profile_id="extreme_drop_reversal_watch",
                timeframe="1Hour",
                base_variant_id="14996a7d95f1",
                max_generations=1,
                children_per_generation=4,
                patience_generations=1,
            )
        )
        rendered = runner.render(report)
        child_rows = [row for row in ledger.definitions if row.get("parent_variant_id") == base_variant]
        allowed_params = {"stop_loss_pct", "target_multiple", "holding_window_minutes"}

        self.assertEqual(report["current_best_before_run"]["variant_id"], base_variant)
        self.assertTrue(child_rows)
        self.assertNotIn(
            "crypto_pullback.extreme_drop_reversal_watch:extreme_drop_reversal_watch:1Hour:pending-unrelated",
            service.evaluate_calls,
        )
        self.assertTrue(
            all(
                set((runner._changed_params(parent_params=_crypto_pullback_params(), params=row["params_json"]))).issubset(allowed_params)
                for row in child_rows
            )
        )
        self.assertIn("drawdown_to_abs_net_return", rendered)
        self.assertIn("symbols_profitable_count", rendered)
        self.assertIn("stable_across_symbols", rendered)
        self.assertIn("drawdown_policy_pass", rendered)
        self.assertEqual(report["current_best_before_run"]["stable_across_symbols"], "yes")
        self.assertEqual(report["current_best_before_run"]["concentration_status"], "not_concentrated")
        self.assertEqual(report["current_best_before_run"]["symbols_profitable_count"], 3)
        self.assertEqual(report["current_best_before_run"]["drawdown_policy_pass"], "no")
        self.assertEqual(report["drawdown_reduction_conclusion"]["realistic_paper_candidate"], "no")
        self.assertEqual(report["paper_trading_allowed"], "no")

    def test_crypto_pullback_base_variant_missing_fails_closed(self) -> None:
        ledger, _service, runner = self._runner()
        _seed_crypto_pullback_definition(
            ledger,
            variant_id="crypto_pullback.extreme_drop_reversal_watch:extreme_drop_reversal_watch:1Hour:known",
        )

        report = runner.run(
            _options(
                base_strategy_id="crypto_pullback.extreme_drop_reversal_watch",
                profile_id="extreme_drop_reversal_watch",
                timeframe="1Hour",
                base_variant_id="14996a7d95f1",
            )
        )

        self.assertFalse(report["root_status"]["accepted"])
        self.assertIn("base_variant_not_found", report["root_status"]["reason"])
        self.assertEqual(report["paper_trading_allowed"], "no")

    def test_dip_rebound_branch_generates_children_from_real_dip_params(self) -> None:
        ledger, service, runner = self._runner()
        _seed_dip_definition(ledger, variant_id="dip-parent")
        _seed_dip_eval(
            ledger,
            variant_id="dip-parent",
            sample_size=4,
            net_return=-0.20,
            win_rate=0.25,
            drawdown=0.80,
        )

        report = runner.run(
            _options(
                base_strategy_id="crypto_research.dip_rebound",
                profile_id="dip_rebound",
                timeframe="15Min",
                max_generations=1,
                children_per_generation=3,
                patience_generations=1,
            )
        )
        created = [row for row in ledger.definitions if row.get("parent_variant_id") == "dip-parent"]
        supported = {str(name) for name in report["supported_mutation_params"]}
        consumed_by = {
            str(row["param"]): str(row.get("consumed_by", ""))
            for row in report["supported_branch_params"]
            if str(row.get("mutable_now", "no")) == "yes"
        }
        rendered = runner.render(report)

        self.assertGreater(report["children_generated"], 0)
        self.assertEqual(len(created), report["children_generated"])
        self.assertTrue(
            {
                "min_pullback_pct",
                "max_pullback_pct",
                "min_discovery_score",
                "min_trade_count",
                "min_volume_gbp",
                "max_spread_pct",
                "stop_loss_pct",
                "target_multiple",
                "holding_window_minutes",
            }.issubset(supported)
        )
        self.assertNotIn("max_movement_pct", supported)
        self.assertTrue(any("dip" in str(row.get("generation_reason", "")) for row in created))
        self.assertTrue(all("snapback" not in value.lower() for value in consumed_by.values()))
        self.assertNotIn("non_snapback_strategy_not_mapped_by_branch_report", rendered)
        self.assertNotIn("changed_params_consumed_by_snapback_evaluator", rendered)
        self.assertEqual(report["branch_replay_scope"]["scope_status"], "full_configured_universe")
        self.assertEqual(report["branch_replay_scope"]["configured_universe_symbols_count"], 3)
        self.assertEqual(report["branch_replay_scope"]["max_symbols_requested"], 3)
        self.assertTrue(service.evaluate_kwargs)
        self.assertTrue(all(item.get("max_symbols") == 3 for item in service.evaluate_kwargs))

    def test_precompute_diagnostic_rows_are_not_ranked_as_best_variants(self) -> None:
        ledger, _service, runner = self._runner()
        _seed_dip_definition(ledger, variant_id="dip-parent")
        _seed_dip_eval(
            ledger,
            variant_id="dip-parent",
            sample_size=4,
            net_return=-0.20,
            win_rate=0.25,
            drawdown=0.80,
        )
        ledger.record_strategy_variant_evaluation(
            evaluation_id="eval-precompute",
            variant_id="precompute-bounded-dip-rebound-15min-outcomes",
            base_strategy_id="crypto_research.dip_rebound",
            profile_id="dip_rebound",
            timeframe="15Min",
            replay_id="precompute",
            dataset_id="replay_dataset_preparation_summary",
            asset_class="crypto",
            symbols_tested=["BTC/USD"],
            sample_size=4,
            gross_return=10.0,
            net_return_after_costs=10.0,
            fees_cost=0.0,
            spread_cost=0.0,
            slippage_cost=0.0,
            win_rate=1.0,
            drawdown=0.0,
            target_hit_count=4,
            stop_hit_count=0,
            time_exit_count=0,
            candidates_evaluated=4,
            proposals_created=4,
            baseline_variant_id="baseline",
            baseline_strategy_key="crypto_research.dip_rebound/dip_rebound/15Min",
            baseline_net_return_after_costs=0.0,
            baseline_win_rate=0.0,
            beats_baseline=True,
            beats_thresholds=True,
            recommended_status="evaluated",
            evaluated_at=datetime.now().astimezone(),
            raw={
                "report_type": "replay_dataset_preparation",
                "prep_action": "precompute_bounded_dip_rebound_15Min_outcomes",
                "symbols_processed": 1,
                "usable_symbols": ["BTC/USD"],
                "bars_read": 664_938,
                "outcomes_generated": 4,
                "runtime_status": "precomputed",
                "cache_status": "fresh",
            },
        )

        report = runner.run(
            _options(
                base_strategy_id="crypto_research.dip_rebound",
                profile_id="dip_rebound",
                timeframe="15Min",
                max_generations=1,
                children_per_generation=0,
            )
        )

        self.assertEqual(report["current_best_after_run"]["variant_id"], "dip-parent")
        self.assertFalse(
            any(str(row["variant_id"]).startswith("precompute-") for row in report["ranked_table"])
        )
        self.assertEqual(report["precompute_diagnostics"]["latest_precompute_found"], "yes")
        self.assertEqual(report["precompute_diagnostics"]["symbols_processed"], 1)
        self.assertEqual(report["precompute_diagnostics"]["diagnostic_rank_eligible"], "no")

    def test_dip_rebound_no_eligible_mutations_reports_skipped_params(self) -> None:
        ledger, service, runner = self._runner()
        _seed_dip_definition(ledger, variant_id="dip-parent")
        _seed_dip_eval(
            ledger,
            variant_id="dip-parent",
            sample_size=4,
            net_return=-0.20,
            win_rate=0.25,
            drawdown=0.80,
        )
        service._follow_on_variant_specs = lambda **_kwargs: [  # type: ignore[method-assign]
            ("unsupported_dip_probe", {"imaginary_param": 1.0})
        ]

        report = runner.run(
            _options(
                base_strategy_id="crypto_research.dip_rebound",
                profile_id="dip_rebound",
                timeframe="15Min",
                max_generations=1,
                children_per_generation=2,
            )
        )

        self.assertEqual(report["stop_reason"], "no_eligible_mutations_remain")
        self.assertEqual(report["children_generated"], 0)
        self.assertEqual(report["skipped_unsupported_params"][0]["param"], "imaginary_param")
        self.assertEqual(report["skipped_unsupported_params"][0]["reason"], "unsupported_or_not_consumed")

    def test_cli_research_profile_branch_passes_requested_options(self) -> None:
        original_runner = main_module.ResearchProfileBranchRunner
        original_argv = sys.argv
        captured: list[ResearchProfileBranchOptions] = []

        class _Runner:
            def run(self, options: ResearchProfileBranchOptions) -> dict[str, Any]:
                captured.append(options)
                return {
                    "title": "Research Profile Branch",
                    "branch_root": "mean_reversion.snapback/snapback_generated_equity_6ac8a2d355/1Hour",
                    "ranked_table": [],
                    "paper_trading_allowed": "no",
                }

            def render(self, report: dict[str, Any]) -> str:
                return f"branch_root={report['branch_root']}\npaper_trading_allowed={report['paper_trading_allowed']}"

        main_module.ResearchProfileBranchRunner = _Runner
        sys.argv = [
            "main.py",
            "--research-profile-branch",
            "--base-strategy",
            "mean_reversion.snapback",
            "--profile-id",
            "snapback_generated_equity_6ac8a2d355",
            "--timeframe",
            "1Hour",
            "--base-variant-id",
            "14996a7d95f1",
            "--max-generations",
            "3",
            "--children-per-generation",
            "5",
            "--patience-generations",
            "2",
            "--max-runtime-minutes",
            "60",
            "--set-param",
            "stop_loss_pct=0.006",
            "--param-json",
            "{\"target_multiple\":1.2}",
        ]
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.ResearchProfileBranchRunner = original_runner
            sys.argv = original_argv

        self.assertEqual(captured[0].max_generations, 3)
        self.assertEqual(captured[0].children_per_generation, 5)
        self.assertEqual(captured[0].patience_generations, 2)
        self.assertEqual(captured[0].max_runtime_minutes, 60)
        self.assertEqual(captured[0].base_variant_id, "14996a7d95f1")
        self.assertEqual(captured[0].param_overrides["stop_loss_pct"], 0.006)
        self.assertEqual(captured[0].param_overrides["target_multiple"], 1.2)
        self.assertIn("branch_root=mean_reversion.snapback/snapback_generated_equity_6ac8a2d355/1Hour", stdout.getvalue())

    def test_cli_param_report_lists_accepted_args(self) -> None:
        original_runner = main_module.ResearchProfileBranchRunner
        original_argv = sys.argv

        class _Runner:
            def build_param_report(self, options: ResearchProfileBranchOptions) -> dict[str, Any]:
                return {
                    "title": "Research Profile Branch Param Report",
                    "branch_root": f"{options.base_strategy_id}/{options.profile_id}/{options.timeframe}",
                    "current_parent_variant_id": "parent",
                    "accepted_cli_args": [
                        {
                            "arg": "--research-profile-branch",
                            "required": "yes",
                            "default": "false",
                            "type": "flag",
                            "description": "Run branch",
                            "consumed_by": "main.py",
                        }
                    ],
                    "supported_snapback_branch_params": [],
                    "resolved_root_profile_params": {},
                    "supported_mutation_params": [],
                    "ignored_or_not_consumed_params": [],
                    "current_mutation_ranges": {},
                    "skipped_unsupported_params": [],
                    "paper_trading_allowed": "no",
                    "safety_statement": "Research-only param inspection.",
                }

            def render_param_report(self, report: dict[str, Any]) -> str:
                return (
                    "Accepted CLI args for --research-profile-branch:\n"
                    "arg | required | default | type | description | consumed_by\n"
                    "--research-profile-branch | yes | false | flag | Run branch | main.py"
                )

        main_module.ResearchProfileBranchRunner = _Runner
        sys.argv = [
            "main.py",
            "--research-profile-branch-param-report",
            "--base-strategy",
            "mean_reversion.snapback",
            "--profile-id",
            "snapback_generated_equity_6ac8a2d355",
            "--timeframe",
            "1Hour",
        ]
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.ResearchProfileBranchRunner = original_runner
            sys.argv = original_argv

        self.assertIn("Accepted CLI args for --research-profile-branch", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
